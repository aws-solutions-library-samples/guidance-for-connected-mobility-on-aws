#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Restamp every safety event's ``fleetId`` from its vehicle row.

ADP spec ``2026-10-04-cms-adp-convergence-stage2`` task 7F.3. Mirror of S6.6's
``restamp_trip_fleet_ids.py``: the fleet-wide ``GET /api/v1/safety-events``
reads the safety-events table's ``fleetId-timestamp-index``, which holds only
stamped events. Events written before the Flink writers stamped them
(SafetyProcessor and GeofenceProcessor, 7F.1) carry no ``fleetId``, and a
fleet move that skipped the PUT restamp (7F.6) leaves a stale one. This
script makes every event's stamp match its vehicle row, by the writers' rule
(``trip_fleet.py``): the row's non-empty ``fleetId``, or no attribute.

Plan, from full paged scans of ``safety_events`` and ``vehicles``, one entry
per event:

- ``set``: unstamped, the vehicle row has a fleet;
- ``change``: stamped with another fleet than the row's;
- ``remove``: stamped, the row has no fleet;
- ``unchanged``: already matches;
- ``no_vehicle_row``: the event's vehicle has no row. Reported, never written:
  whether such an event should lose its stamp is the operator's call, not a
  side effect.

Dry run by default: ``readonly_guard.install_process_guard()`` is the first
statement after argument parsing, so no AWS write can happen. ``--apply``
needs ``--account-id`` (checked against ``sts:GetCallerIdentity``) and
``--backup-name`` naming an AVAILABLE on-demand backup of the safety-events
table. Each write is conditional on the event's ``fleetId`` still being what
the plan read; an event changed since is counted ``conflict`` and left
alone. Re-running after ``--apply`` plans 0 writes.

Usage::

    python3 deployment/scripts/restamp_safety_event_fleet_ids.py --stage staging \\
        --out /tmp/2026-10-04-cms-adp-convergence-stage2-sefleet-restamp/plan.json
    python3 deployment/scripts/restamp_safety_event_fleet_ids.py --stage staging --apply \\
        --account-id <account> --backup-name <on-demand backup name>
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import readonly_guard  # noqa: E402 — same directory
import trip_fleet  # noqa: E402

KINDS = ('set', 'change', 'remove', 'unchanged', 'no_vehicle_row')
WRITE_KINDS = ('set', 'change', 'remove')


def scan_all(table, projection, names=None):
    """Every item of ``table``, following LastEvaluatedKey."""
    kwargs = {'ProjectionExpression': projection}
    if names:
        kwargs['ExpressionAttributeNames'] = names
    items = []
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get('Items', []))
        if 'LastEvaluatedKey' not in resp:
            return items
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']


def build_plan(events, vehicles):
    """One ``{'kind', 'eventId', 'vehicleId', 'old', 'new'}`` per event with an eventId."""
    fleet_by_vehicle = {v['vehicleId']: trip_fleet.fleet_of(v) for v in vehicles if 'vehicleId' in v}
    plan = []
    for event in events:
        event_id = event.get('eventId')
        if not event_id:
            continue
        vehicle_id = event.get('vehicleId')
        old = event.get('fleetId')  # None when unstamped
        if vehicle_id not in fleet_by_vehicle:
            kind, new = 'no_vehicle_row', old
        else:
            new = fleet_by_vehicle[vehicle_id]
            if old == new:
                kind = 'unchanged'
            elif new is None:
                kind = 'remove'
            elif old is None:
                kind = 'set'
            else:
                kind = 'change'
        plan.append({'kind': kind, 'eventId': event_id, 'vehicleId': vehicle_id,
                     'old': old, 'new': new})
    return plan


def _is_condition_failure(error):
    response = getattr(error, 'response', None)
    return isinstance(response, dict) and (response.get('Error') or {}).get('Code') == 'ConditionalCheckFailedException'


def apply_plan(events_table, plan):
    """Write the plan's set/change/remove entries, each conditional on what the plan read."""
    counts = Counter()
    for entry in plan:
        kind = entry['kind']
        if kind not in WRITE_KINDS:
            continue
        kwargs = {'Key': {'eventId': entry['eventId']}}
        if kind == 'set':
            kwargs.update(UpdateExpression='SET fleetId = :new',
                          ConditionExpression='attribute_exists(eventId) AND attribute_not_exists(fleetId)',
                          ExpressionAttributeValues={':new': entry['new']})
        elif kind == 'change':
            kwargs.update(UpdateExpression='SET fleetId = :new',
                          ConditionExpression='fleetId = :old',
                          ExpressionAttributeValues={':new': entry['new'], ':old': entry['old']})
        else:  # remove
            kwargs.update(UpdateExpression='REMOVE fleetId',
                          ConditionExpression='fleetId = :old',
                          ExpressionAttributeValues={':old': entry['old']})
        try:
            events_table.update_item(**kwargs)
        except Exception as e:  # noqa: BLE001 — only the condition failure is tolerated
            if _is_condition_failure(e):
                counts['conflict'] += 1
                continue
            raise
        counts[f'written_{kind}'] += 1
    return dict(counts)


def check_backup(ddb_client, table_name, backup_name):
    """None when ``backup_name`` is an AVAILABLE on-demand backup of ``table_name``, else the reason."""
    kwargs = {'TableName': table_name, 'BackupType': 'USER'}
    while True:
        resp = ddb_client.list_backups(**kwargs)
        for b in resp.get('BackupSummaries', []):
            if b.get('BackupName') == backup_name and b.get('TableName') == table_name:
                if b.get('BackupStatus') == 'AVAILABLE':
                    return None
                return f'backup {backup_name!r} is {b.get("BackupStatus")}, not AVAILABLE'
        if not resp.get('LastEvaluatedBackupArn'):
            return f'no on-demand backup named {backup_name!r} of {table_name}'
        kwargs['ExclusiveStartBackupArn'] = resp['LastEvaluatedBackupArn']


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Restamp safety-events' fleetId from their vehicle rows (Fix Group 7)")
    parser.add_argument('--stage', required=True)
    parser.add_argument('--region', default='us-west-2')
    parser.add_argument('--account-id', default=None,
                        help='Required with --apply; checked against sts:GetCallerIdentity')
    parser.add_argument('--backup-name', default=None,
                        help='Required with --apply: an AVAILABLE on-demand backup of '
                             'the safety-events table')
    parser.add_argument('--apply', action='store_true', help='Write (default: dry run)')
    parser.add_argument('--out', default=None, help='Write the plan and counts as JSON here')
    args = parser.parse_args(argv)
    if not args.apply:
        # First statement after parsing: nothing below can write to AWS.
        readonly_guard.install_process_guard()
    if args.apply and not (args.account_id and args.backup_name):
        print('ERROR: --apply needs --account-id and --backup-name', file=sys.stderr)
        return 1

    import boto3

    session = boto3.Session(region_name=args.region)
    if not args.apply:
        readonly_guard.install(session)
    if args.account_id and session.client('sts').get_caller_identity()['Account'] != args.account_id:
        print('ERROR: the credentials are for a different account than --account-id', file=sys.stderr)
        return 1
    events_name = f'cms-{args.stage}-storage-safety-events'
    if args.apply:
        reason = check_backup(session.client('dynamodb'), events_name, args.backup_name)
        if reason:
            print(f'ERROR: {reason}', file=sys.stderr)
            return 1

    ddb = session.resource('dynamodb')
    events_table = ddb.Table(events_name)
    # Scan projection includes fleetId: dropping it would read every row as
    # unstamped and plan a world full of ``set`` entries.
    events = scan_all(events_table, 'eventId, vehicleId, fleetId')
    vehicles = scan_all(ddb.Table(f'cms-{args.stage}-storage-vehicles'),
                        'vehicleId, fleetId')
    plan = build_plan(events, vehicles)
    counts = {k: sum(1 for e in plan if e['kind'] == k) for k in KINDS}
    result = {'stage': args.stage, 'mode': 'apply' if args.apply else 'dry-run',
              'events_scanned': len(events), 'vehicles_scanned': len(vehicles),
              'plan': counts}
    if args.apply:
        result['applied'] = apply_plan(events_table, plan)
    print(json.dumps(result, indent=2))
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, 'w', encoding='utf-8') as f:
            json.dump({**result, 'entries': [e for e in plan if e['kind'] != 'unchanged']},
                      f, indent=2, default=str)
    return 0


if __name__ == '__main__':
    sys.exit(main())
