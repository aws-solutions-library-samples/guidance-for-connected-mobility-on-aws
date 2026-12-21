#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""One-time conversion of seeded trip rows from miles to km.

issues/2026-10-01-cms-ig-capture-defects/

Trips store km and km/h (the Flink TripProcessor's units). Two seed scripts
wrote miles and mph instead: `seed_meridian_owner_data.py` (createdBy
MeridianDemoSeeder) and `seed_trip_history.py` (createdBy HistoricalSeeder).
Both now write km. This converts the rows they already wrote.

Converted fields: distance, totalDistance (mi → km); averageSpeed, avgSpeed,
maxSpeed, currentSpeed (mph → km/h). Odometer fields stay in miles.

Safety:
- Dry run by default. `--apply` writes.
- Before writing, every matched row is backed up as JSON to --backup-dir; the
  run aborts if the backup can't be written.
- Each update is conditional on `distanceUnit` being absent and stamps
  `distanceUnit = "km"`, so a re-run converts nothing twice.
- Counts are printed before and after.

Usage:
    python3 deployment/scripts/convert_seeded_trip_miles_to_km.py --stage staging --region us-west-2
    python3 deployment/scripts/convert_seeded_trip_miles_to_km.py --stage staging --region us-west-2 --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from decimal import Decimal
from typing import Any, Iterable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from trip_units import DISTANCE_UNIT_ATTR, DISTANCE_UNIT_KM, KM_PER_MILE  # noqa: E402

SEEDERS = ("MeridianDemoSeeder", "HistoricalSeeder")
DISTANCE_FIELDS = ("distance", "totalDistance")
SPEED_FIELDS = ("averageSpeed", "avgSpeed", "maxSpeed", "currentSpeed")
_K = Decimal(str(KM_PER_MILE))


def scan_seeded(table: Any, consistent: bool = False) -> list[dict]:
    """Every trip row written by a miles-writing seeder (all pages)."""
    kwargs: dict[str, Any] = {
        "FilterExpression": "createdBy IN (:a, :b)",
        "ExpressionAttributeValues": {":a": SEEDERS[0], ":b": SEEDERS[1]},
        # The after-count must see this run's writes.
        "ConsistentRead": consistent,
    }
    items: list[dict] = []
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        if not resp.get("LastEvaluatedKey"):
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def is_converted(item: dict) -> bool:
    return item.get(DISTANCE_UNIT_ATTR) == DISTANCE_UNIT_KM


def converted_values(item: dict) -> dict[str, Decimal]:
    """The km / km/h values for one miles row. Absent fields are skipped."""
    out: dict[str, Decimal] = {}
    for f in DISTANCE_FIELDS:
        if item.get(f) is not None:
            out[f] = (Decimal(str(item[f])) * _K).quantize(Decimal("0.01"))
    for f in SPEED_FIELDS:
        if item.get(f) is not None:
            out[f] = (Decimal(str(item[f])) * _K).quantize(Decimal("0.1"))
    return out


def counts(items: Iterable[dict]) -> dict[str, int]:
    items = list(items)
    done = sum(1 for i in items if is_converted(i))
    return {"matched": len(items), "km": done, "miles": len(items) - done}


def write_backup(items: list[dict], backup_dir: str, stage: str) -> str:
    os.makedirs(backup_dir, exist_ok=True)
    path = os.path.join(backup_dir, f"cms-{stage}-trips-seeded-miles-{int(time.time())}.json")
    with open(path, "w") as fh:
        json.dump(items, fh, default=str, indent=1)
    # Read it back: a backup that can't be parsed is not a backup.
    with open(path) as fh:
        if len(json.load(fh)) != len(items):
            raise RuntimeError(f"backup {path} does not hold {len(items)} rows")
    return path


def convert(table: Any, items: list[dict]) -> tuple[int, int]:
    """Convert unconverted rows. Returns (converted, skipped)."""
    from botocore.exceptions import ClientError

    converted = skipped = 0
    for item in items:
        if is_converted(item):
            skipped += 1
            continue
        vals = converted_values(item)
        names = {f"#f{i}": f for i, f in enumerate(vals)}
        values = {f":v{i}": v for i, v in enumerate(vals.values())}
        sets = [f"#f{i} = :v{i}" for i in range(len(vals))]
        names["#u"] = DISTANCE_UNIT_ATTR
        values[":km"] = DISTANCE_UNIT_KM
        sets.append("#u = :km")
        try:
            table.update_item(
                Key={"tripId": item["tripId"]},
                UpdateExpression="SET " + ", ".join(sets),
                ConditionExpression="attribute_not_exists(#u)",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
            converted += 1
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                skipped += 1
            else:
                raise
    return converted, skipped


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--stage", default=os.environ.get("DEPLOYMENT_STAGE", "staging"))
    p.add_argument("--region", default=os.environ.get("AWS_REGION", "us-west-2"))
    p.add_argument("--apply", action="store_true", help="write (default: dry run)")
    p.add_argument("--backup-dir", default=os.path.expanduser("~/cms-backups"))
    p.add_argument("--allow-stage", default="staging",
                   help="the stage this run may touch (default staging)")
    a = p.parse_args()
    if a.stage != a.allow_stage:
        print(f"refusing stage {a.stage!r}; pass --allow-stage {a.stage} to confirm", file=sys.stderr)
        return 2

    import boto3

    table = boto3.resource("dynamodb", region_name=a.region).Table(f"cms-{a.stage}-storage-trips")
    items = scan_seeded(table)
    before = counts(items)
    print(f"before: {before}")
    if not a.apply:
        print("dry run: no backup, no writes. Re-run with --apply.")
        return 0
    if before["miles"] == 0:
        print("nothing to convert")
        return 0
    path = write_backup(items, a.backup_dir, a.stage)
    print(f"backup: {path} ({len(items)} rows)")
    done, skipped = convert(table, items)
    print(f"converted: {done}, skipped: {skipped}")
    after = counts(scan_seeded(table, consistent=True))
    print(f"after: {after}")
    return 0 if after["miles"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
