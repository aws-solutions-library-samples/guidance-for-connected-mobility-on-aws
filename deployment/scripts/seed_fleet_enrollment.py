"""
Reconcile the fleet-enrollment table with the vehicles table's `fleetId`.

`cms-{stage}-storage-fleet-enrollment` (PK `FLEET#<fleetId>`, SK `VEHICLE#<vehicleId>`) is what
`main_api`'s `get_allowed_vehicle_ids()` and `_lib/fleet_membership.resolve_vins_to_fleets()`
read to decide what a fleet-scoped caller may see and change. Its domain invariant is ONE fleet
per vehicleId, matching the vehicle row's `fleetId` (`resolve_vins_to_fleets` reads one GSI item
with `Limit=1`; `main_api`'s fleet-move route deletes the old row when it writes the new one).

This script makes the table satisfy that invariant:

* **add**: a vehicle with `fleetId` F and no `(F, vehicleId)` row gets one (conditional put, so an
  existing row's `enrolledAt` is never overwritten);
* **remove**: a row `(F', vehicleId)` for a vehicle whose `fleetId` is now F != F' is deleted. Such
  a row is a stale grant: it lets an operator of F' act on a vehicle no longer in F', and when F
  also has a row, `Limit=1` resolves the vehicle to whichever fleet sorts first;
* **report only**: rows whose vehicle has no row or no `fleetId`. Nothing to reconcile against.

Until 2026-09-30 this script only added rows (and overwrote `enrolledAt`). The 2026-09-18 demo-fleet
reshape (`reshape_demo_fleets.py`) moved 99 vehicles to new fleets without touching this table, so
the new fleets had no rows and 21 old rows pointed at vehicles that had moved.
See `issues/2026-09-30-meridian-fleets-have-no-fleet-enrollment-rows/`.

Usage (env as before: DEPLOYMENT_STAGE, AWS_PROFILE, AWS_REGION):

    python3 seed_fleet_enrollment.py              # apply (what `make seed-fleet-enrollment` runs)
    python3 seed_fleet_enrollment.py --dry-run    # print the plan, write nothing
    python3 seed_fleet_enrollment.py --check      # exit 1 if the table drifts from vehicles

Every removed row is written to `--backup-dir` (default `scripts/reports/`) as JSON before it is
deleted. To reverse, put those items back.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone


def _scan_all(table, **kwargs) -> list[dict]:
    items: list[dict] = []
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get('Items', []))
        if 'LastEvaluatedKey' not in resp:
            return items
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']


def build_plan(vehicles: list[dict], enrollment_rows: list[dict]) -> dict:
    """Pure: what to add, remove and report so the table has one row per vehicle, at its fleetId."""
    want = {
        v['vehicleId']: v['fleetId']
        for v in vehicles
        if v.get('vehicleId') and v.get('fleetId')
    }
    have = {(r.get('fleetId'), r.get('vehicleId')) for r in enrollment_rows}
    to_add = sorted(
        (fleet_id, vehicle_id)
        for vehicle_id, fleet_id in want.items()
        if (fleet_id, vehicle_id) not in have
    )
    to_remove = sorted(
        (r for r in enrollment_rows
         if r.get('vehicleId') in want and r.get('fleetId') != want[r['vehicleId']]),
        key=lambda r: (r.get('fleetId') or '', r.get('vehicleId') or ''),
    )
    unmatched = sorted(
        (r for r in enrollment_rows if r.get('vehicleId') not in want),
        key=lambda r: (r.get('fleetId') or '', r.get('vehicleId') or ''),
    )
    return {'to_add': to_add, 'to_remove': to_remove, 'unmatched': unmatched}


def apply_plan(plan: dict, enrollment_table, *, now_iso: str, backup_path: str | None) -> dict:
    """Write the plan. Adds first, then removals, so no vehicle is ever left with zero rows."""
    added = 0
    for fleet_id, vehicle_id in plan['to_add']:
        try:
            enrollment_table.put_item(
                Item={
                    'PK': f'FLEET#{fleet_id}',
                    'SK': f'VEHICLE#{vehicle_id}',
                    'fleetId': fleet_id,
                    'vehicleId': vehicle_id,
                    'enrolledAt': now_iso,
                },
                ConditionExpression='attribute_not_exists(PK)',
            )
            added += 1
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ != 'ConditionalCheckFailedException':
                raise
            # Written concurrently since the scan — the row exists, which is the goal.
    removed = 0
    if plan['to_remove']:
        if backup_path:
            os.makedirs(os.path.dirname(backup_path) or '.', exist_ok=True)
            with open(backup_path, 'w', encoding='utf-8') as fh:
                json.dump(plan['to_remove'], fh, indent=2, default=str)
        for row in plan['to_remove']:
            enrollment_table.delete_item(Key={'PK': row['PK'], 'SK': row['SK']})
            removed += 1
    return {'added': added, 'removed': removed}


def _print_plan(plan: dict) -> None:
    print(f"  add:       {len(plan['to_add'])}")
    for fleet_id, vehicle_id in plan['to_add']:
        print(f"    + {vehicle_id} -> {fleet_id}")
    print(f"  remove:    {len(plan['to_remove'])} (vehicle is now in another fleet)")
    for row in plan['to_remove']:
        print(f"    - {row.get('vehicleId')} from {row.get('fleetId')}")
    print(f"  unmatched: {len(plan['unmatched'])} (no vehicle row or no fleetId; left alone)")
    for row in plan['unmatched']:
        print(f"    ? {row.get('vehicleId')} in {row.get('fleetId')}")


def reconcile(dynamodb, stage: str, *, mode: str, backup_dir: str) -> dict:
    """Scan, plan and (in `apply` mode) write. `mode` is `apply`, `dry-run` or `check`.

    `dynamodb` is a boto3 DynamoDB *resource*. Shared by this script's CLI and by any script that
    reassigns `vehicles.fleetId` (`reshape_demo_fleets.py`), so a fleet move and its enrollment
    rows cannot drift apart again. Returns `{'plan', 'drift', 'result'}`.
    """
    if mode not in ('apply', 'dry-run', 'check'):
        raise ValueError(f'unknown mode {mode!r}')
    vehicles_table = dynamodb.Table(f'cms-{stage}-storage-vehicles')
    enrollment_table = dynamodb.Table(f'cms-{stage}-storage-fleet-enrollment')
    vehicles = _scan_all(vehicles_table, ProjectionExpression='vehicleId, fleetId')
    rows = _scan_all(enrollment_table)
    plan = build_plan(vehicles, rows)
    print(f"  vehicles: {len(vehicles)}, enrollment rows: {len(rows)}")
    _print_plan(plan)
    drift = bool(plan['to_add'] or plan['to_remove'])
    result = None
    if mode == 'apply':
        now = datetime.now(timezone.utc)
        backup = os.path.join(
            backup_dir,
            f"fleet-enrollment-removed-{stage}-{now.strftime('%Y%m%dT%H%M%SZ')}.json",
        )
        result = apply_plan(plan, enrollment_table, now_iso=now.isoformat(), backup_path=backup)
        print(f"🎉 added {result['added']}, removed {result['removed']}")
        if result['removed']:
            print(f"   removed rows backed up to {backup}")
    return {'plan': plan, 'drift': drift, 'result': result}


DEFAULT_BACKUP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'reports')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='print the plan, write nothing')
    mode.add_argument('--check', action='store_true', help='exit 1 if anything needs adding or removing')
    parser.add_argument('--backup-dir', default=DEFAULT_BACKUP_DIR)
    args = parser.parse_args(argv)

    import boto3  # imported here so build_plan is testable without AWS

    stage = os.environ.get('DEPLOYMENT_STAGE', 'dev')
    profile = os.environ.get('AWS_PROFILE', 'default')
    region = os.environ.get('AWS_REGION') or os.environ.get('AWS_DEFAULT_REGION') or 'us-east-1'
    session = boto3.Session(profile_name=profile, region_name=region)

    print(f"📋 Reconciling fleet enrollment with vehicles.fleetId (stage={stage}, region={region})")
    run_mode = 'check' if args.check else ('dry-run' if args.dry_run else 'apply')
    out = reconcile(session.resource('dynamodb'), stage, mode=run_mode, backup_dir=args.backup_dir)

    if args.check:
        print('❌ drift' if out['drift'] else '✅ in sync')
        return 1 if out['drift'] else 0
    if args.dry_run:
        print('[DRY-RUN — no writes made]')
    return 0


if __name__ == '__main__':
    sys.exit(main())
