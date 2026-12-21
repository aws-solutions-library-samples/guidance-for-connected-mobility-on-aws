#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Migrate cms-{stage}-storage-pm-schedules rows to single-vehicle pm-plans.

Design: group7-notes.md G7-D4, G7-D9.

Dry run (default): installs readonly_guard process guard and prints what
would be written.  --apply writes each plan with
ConditionExpression=attribute_not_exists(planId).

Usage:
    python3 deployment/scripts/migrate_pm_schedules_to_plans.py --stage staging
    python3 deployment/scripts/migrate_pm_schedules_to_plans.py --stage staging --apply
"""
from __future__ import annotations

import argparse
import datetime
import os
import sys
from typing import Any

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, _REPO)
import readonly_guard  # noqa: E402

_VALID_BASIS = {"calendar", "mileage"}
_EV_FUEL_TYPES = frozenset({"electric", "ev", "bev", "battery-electric", "battery_electric"})


def _build_clients(stage: str, region: str) -> tuple[Any, Any, Any]:
    """Return (schedules_table, vehicles_table, plans_table) as boto3 resources."""
    import boto3  # deferred so dry-run guard is already installed
    res = boto3.resource("dynamodb", region_name=region)
    return (
        res.Table(f"cms-{stage}-storage-pm-schedules"),
        res.Table(f"cms-{stage}-storage-vehicles"),
        res.Table(f"cms-{stage}-storage-pm-plans"),
    )


def _scan_all_schedules(table: Any) -> list[dict]:
    """Paged Scan through pm-schedules; returns all items."""
    kwargs: dict[str, Any] = {}
    items: list[dict] = []
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return items


def _get_vehicle(vehicles_table: Any, vehicle_id: str) -> tuple[str | None, str | None, str | None]:
    """GetItem on the vehicles table: ``(vin, fleetId, fuelType)``, or ``(None, None, None)`` if missing.

    The plan goes under the vehicle's CURRENT fleet: a live dry run (2026-10-09) found all
    37 schedules' vehicles moved since into the demo fleets, so the schedule's own
    fleetId would put each plan in a fleet the vehicle no longer belongs to.
    """
    item = vehicles_table.get_item(Key={"vehicleId": vehicle_id}).get("Item")
    if not item:
        return None, None, None
    return item.get("vin"), item.get("fleetId"), item.get("fuelType")


def _build_completions(
    schedule_row: dict,
    vehicle_id: str,
    vin: str | None,
    now_iso: str,
) -> list[dict]:
    """Map old completions + lastPerformedAt into plan entries (deduped by date)."""
    seen: set[str] = set()
    result: list[dict] = []

    def _entry(date: str) -> dict:
        c: dict = {
            "vehicleId": vehicle_id,
            "completedOn": date,
            "operatorSub": "migration",
            "source": "migrated",
            "recordedAt": now_iso,
        }
        if vin is not None:
            c["vin"] = vin
        return c

    for old in schedule_row.get("completions") or []:
        cd = old.get("completedDate")
        if cd and cd not in seen:
            seen.add(cd)
            result.append(_entry(cd))

    last = schedule_row.get("lastPerformedAt")
    if last and last not in seen:
        seen.add(last)
        result.append(_entry(last))

    return result



def build_plan(
    schedule_row: dict,
    vin: str | None,
    today: datetime.date,
    now_iso: str,
) -> dict:
    """Build a single-vehicle plan dict from one schedule row.  No AWS calls."""
    vid = schedule_row["vehicleId"]
    last = schedule_row.get("lastPerformedAt")
    return {
        "fleetId": schedule_row["_planFleetId"],
        "planId": f"plan-mig-{schedule_row['scheduleId']}",
        "taskCode": schedule_row["taskCode"],
        "basis": schedule_row["basis"],
        "interval": schedule_row["intervalValue"],
        "vehicleId": vid,
        "startDate": last if last else today.isoformat(),
        "completions": _build_completions(schedule_row, vid, vin, now_iso),
        "createdBySub": "migration:pm-schedules",
        "updatedAt": now_iso,
    }


def _write_plan(plans_table: Any, item: dict) -> str:
    """Put a plan item.  Returns 'written' | 'present' | raises."""
    from boto3.dynamodb.conditions import Attr
    from botocore.exceptions import ClientError
    try:
        plans_table.put_item(
            Item=item,
            ConditionExpression=Attr("planId").not_exists(),
        )
        return "written"
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return "present"
        raise


def _dry_run_state(plans_table: Any, item: dict) -> str:
    """Dry run: 'present' if the plan exists, 'new' if not, 'table_missing' before the
    pm-plans table is deployed. A GetItem only (the read-only guard admits it)."""
    from botocore.exceptions import ClientError
    try:
        resp = plans_table.get_item(Key={"fleetId": item["fleetId"], "planId": item["planId"]})
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ResourceNotFoundException":
            return "table_missing"
        raise
    return "present" if resp.get("Item") else "new"


def run(
    stage: str,
    region: str,
    apply: bool,
    _build_clients_fn=None,
) -> int:
    """Execute the migration.  Returns 0 on success, 1 on unexpected errors."""
    if not apply:
        readonly_guard.install_process_guard()

    build_fn = _build_clients_fn or _build_clients
    schedules_tbl, vehicles_tbl, plans_tbl = build_fn(stage, region)

    today = datetime.datetime.now(datetime.timezone.utc).date()
    now_iso = (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    rows = _scan_all_schedules(schedules_tbl)

    skip_fleet = skip_basis = missing_veh = moved = errors = 0
    by_fleet: dict[str, dict] = {}  # {plan fleetId: {s, p, w, pr, c}}

    for row in rows:
        if not row.get("fleetId"):
            skip_fleet += 1
            continue
        if row.get("basis") not in _VALID_BASIS:
            skip_basis += 1
            continue
        vid = row.get("vehicleId", "")
        vin, fid, fuel_type = _get_vehicle(vehicles_tbl, vid) if vid else (None, None, None)
        if not vin or not fid:
            # A plan belongs to the vehicle's fleet; without the vehicle it has none.
            missing_veh += 1
            continue
        if fid != row["fleetId"]:
            moved += 1
        slot = by_fleet.setdefault(fid, {"s": 0, "p": 0, "w": 0, "pr": 0, "c": 0, "ev": 0})
        slot["s"] += 1
        if row.get("taskCode") == "OIL_CHANGE" and (fuel_type or "").lower() in _EV_FUEL_TYPES:
            slot["ev"] += 1
            continue
        slot["p"] += 1
        plan = build_plan({**row, "_planFleetId": fid}, vin, today, now_iso)
        slot["c"] += len(plan["completions"])
        if apply:
            try:
                res = _write_plan(plans_tbl, plan)
            except Exception as exc:  # noqa: BLE001
                print(f"  ERROR {fid}/{plan['planId']}: {exc}", file=sys.stderr)
                errors += 1
                continue
            slot["w" if res == "written" else "pr"] += 1
        elif _dry_run_state(plans_tbl, plan) == "present":
            slot["pr"] += 1

    for fid, v in sorted(by_fleet.items()):
        print(
            f"  {fid}  schedules={v['s']}  planned={v['p']}"
            f"  written={v['w']}  present={v['pr']}  completions={v['c']}"
            f"  skipped_ev_oil_change={v['ev']}"
        )
    tot_s = sum(v["s"] for v in by_fleet.values())
    tot_p = sum(v["p"] for v in by_fleet.values())
    tot_w = sum(v["w"] for v in by_fleet.values())
    tot_pr = sum(v["pr"] for v in by_fleet.values())
    tot_c = sum(v["c"] for v in by_fleet.values())
    tot_ev = sum(v["ev"] for v in by_fleet.values())
    print(
        f"\nTotals: schedules={tot_s}  planned={tot_p}"
        f"  written={tot_w}  present={tot_pr}"
        f"  completions={tot_c}"
        f"  skipped_basis={skip_basis}"
        f"  skipped_fleet={skip_fleet}"
        f"  missing_vehicle={missing_veh}  moved_fleet={moved}"
        f"  skipped_ev_oil_change={tot_ev}"
    )
    if not apply:
        print("(dry run — pass --apply to write)")
    return 1 if errors else 0


def _parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--stage", default="staging")
    p.add_argument("--region", default="us-west-2")
    p.add_argument("--apply", action="store_true",
                   help="Write to DynamoDB (default: dry run)")
    return p.parse_args(argv)


def main(argv=None) -> None:
    args = _parse_args(argv)
    sys.exit(run(args.stage, args.region, args.apply))


if __name__ == "__main__":
    main()
