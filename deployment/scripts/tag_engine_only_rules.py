#!/usr/bin/env python3
"""Tag the event catalog's combustion-only maintenance rules with ``requires_engine: true``.

The Flink maintenance processor (``EventCatalogEvaluator``) skips a rule carrying that BOOL for
any car whose registry ``fuelType`` is electric. Without the tag an EV's turbo boost of 0 raised
P0299 after every drive (CMS issue ``2026-11-11-flink-engine-rules-on-electric-cars``).

``seed_event_catalog.py``, ``seed_vsa_demo_events.py`` and ``seed_signal_catalog.py`` (each
replaces whole rows) carry the same tag, so a re-seed keeps it. This script sets only that one
attribute on the live rows, so it changes nothing else a later script may have aligned.

Dry run by default: reads each row (consistent read) and prints what would change. ``--apply``
takes an on-demand backup of the table first, waits for it to be AVAILABLE, then sets the tag on
each row with a condition that the row exists and is a ``maintenance`` rule, and reads every row
back. Exit codes: 0 ok, 2 a row is missing or not a maintenance rule (nothing written), 3 a
write failed or a read-back after the write does not show the tag.

Usage (from ``deployment/``)::

    .venv/bin/python scripts/tag_engine_only_rules.py --stage staging --region us-west-2
    .venv/bin/python scripts/tag_engine_only_rules.py --stage staging --region us-west-2 --apply
"""
import argparse
import datetime
import json
import os
import sys
import time

# Combustion-only by meaning (turbo, fuel, emissions, oil, engine speed and temperature).
# Kept equal to the rows tagged in seed_event_catalog.py (tests/test_tag_engine_only_rules.py).
ENGINE_ONLY_EVENT_IDS = (
    "maintenance.turbo_underboost",
    "maintenance.catalyst_efficiency_low",
    "maintenance.lean_fuel_mixture",
    "maintenance.def_level_low",
    "maintenance.engine_misfire_severe",
    "maintenance.camshaft_sensor_fault",
    "maintenance.small_evap_leak",
    "maintenance.water_in_fuel",
    "maintenance.engine_overspeed",
    "maintenance.high_engine_temp",
    "maintenance.low_oil_pressure",
    "maintenance.oil_life_low",
    "maintenance.low_fuel",
)

BACKUP_WAIT_S = 300


def table_name(stage):
    return f"cms-{stage}-event-catalog"


def read_rows(ddb, table):
    """event_id -> item (None when absent), consistent reads."""
    rows = {}
    for eid in ENGINE_ONLY_EVENT_IDS:
        resp = ddb.get_item(TableName=table, Key={"event_id": {"S": eid}}, ConsistentRead=True)
        rows[eid] = resp.get("Item")
    return rows


def problems(rows):
    out = []
    for eid, item in rows.items():
        if item is None:
            out.append(f"{eid}: no row")
        elif item.get("category", {}).get("S") != "maintenance":
            out.append(f"{eid}: category {item.get('category')} is not maintenance")
    return out


def is_tagged(item):
    return item is not None and item.get("requires_engine", {}).get("BOOL") is True


def take_backup(ddb, table, stamp, sleep=time.sleep):
    name = f"event-catalog-engine-only-{stamp}"
    arn = ddb.create_backup(TableName=table, BackupName=name)["BackupDetails"]["BackupArn"]
    waited = 0
    while True:
        status = ddb.describe_backup(BackupArn=arn)["BackupDescription"]["BackupDetails"]["BackupStatus"]
        if status == "AVAILABLE":
            return name, arn
        if waited >= BACKUP_WAIT_S:
            raise RuntimeError(f"backup {name} still {status} after {BACKUP_WAIT_S}s")
        sleep(5)
        waited += 5


def tag(ddb, table, eid):
    ddb.update_item(
        TableName=table,
        Key={"event_id": {"S": eid}},
        UpdateExpression="SET requires_engine = :t",
        ConditionExpression="attribute_exists(event_id) AND category = :m",
        ExpressionAttributeValues={":t": {"BOOL": True}, ":m": {"S": "maintenance"}},
    )


def run(ddb, stage, apply, out_dir, stamp, sleep=time.sleep, log=print):
    table = table_name(stage)
    before = read_rows(ddb, table)
    bad = problems(before)
    if bad:
        for b in bad:
            log(f"REFUSE {b}")
        return 2
    todo = [eid for eid, item in before.items() if not is_tagged(item)]
    for eid in ENGINE_ONLY_EVENT_IDS:
        log(f"{'tag' if eid in todo else 'already tagged'}: {eid}")
    if not apply:
        log(f"DRY RUN: {len(todo)} of {len(ENGINE_ONLY_EVENT_IDS)} rows would be tagged in {table}")
        return 0
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, f"before-{stamp}.json"), "w") as f:
            json.dump(before, f, indent=1, sort_keys=True)
    if todo:
        name, arn = take_backup(ddb, table, stamp, sleep=sleep)
        log(f"backup {name} AVAILABLE ({arn.rsplit('/', 1)[-1]})")
    for eid in todo:
        try:
            tag(ddb, table, eid)
        except Exception as e:  # e.g. ConditionalCheckFailed or throttling: the read-back decides
            log(f"WRITE FAILED {eid}: {e}")
    after = read_rows(ddb, table)
    if out_dir:
        with open(os.path.join(out_dir, f"after-{stamp}.json"), "w") as f:
            json.dump(after, f, indent=1, sort_keys=True)
    missing = [eid for eid, item in after.items() if not is_tagged(item)]
    if missing:
        for eid in missing:
            log(f"READ-BACK FAILED {eid}")
        return 3
    log(f"tagged {len(todo)} rows; all {len(ENGINE_ONLY_EVENT_IDS)} read back with requires_engine true")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--stage", required=True)
    ap.add_argument("--region", required=True)
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    ap.add_argument("--out", help="directory for before/after JSON (with --apply)")
    args = ap.parse_args(argv)
    import boto3
    ddb = boto3.client("dynamodb", region_name=args.region)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return run(ddb, args.stage, args.apply, args.out, stamp)


if __name__ == "__main__":
    sys.exit(main())
