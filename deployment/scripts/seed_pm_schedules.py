#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Seed calendar-based PM schedules so the PM Compliance page has data.

issues/2026-10-01-cms-ig-capture-defects/ — staging held one PM schedule, on
a mileage basis, so the compliance panel (a date window) had nothing to count.

Writes calendar schedules for the Meridian (VEH-MRDN-*) vehicles, each under
the fleetId stored on its vehicle row, built with `services/fleet_intelligence/pm.create_pm_schedule` so the
row shape matches what the API writes. Due dates are placed relative to the
run date so every compliance outcome appears in the trailing 30 days:

  completed on time, completed late, overdue (no completion), due soon (≤7 d),
  and upcoming.

Idempotent: scheduleId = "sched-calendar-seed-<vehicleId>-<task>", so a re-run
overwrites the same rows (with dates re-anchored to the new run date). Dry run
by default; `--apply` writes. Refuses any stage but staging unless
`--allow-stage <stage>` names it.

Usage:
    python3 deployment/scripts/seed_pm_schedules.py --stage staging --region us-west-2
    python3 deployment/scripts/seed_pm_schedules.py --stage staging --region us-west-2 --apply
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, _REPO)
from services.fleet_intelligence import pm  # noqa: E402

VEHICLE_PREFIX = "VEH-MRDN-"  # retired prefix (pre-2026-10 migration); no new rows should use this
MAX_VEHICLES = 12

# (taskCode, description, interval days)
TASKS = [
    ("OIL_CHANGE", "Oil and filter change", 90),
    ("TIRE_ROTATION", "Tire rotation", 180),
    ("BRAKE_INSPECTION", "Brake inspection", 365),
]

# Outcome cycle: (days from today to the due date, days from today to the
# completion or None). Spread so each outcome shows up across the fleet.
OUTCOMES = [
    (-20, -22),   # completed on time
    (-12, -4),    # completed late → non-compliant
    (-6, None),   # overdue
    (-27, -27),   # completed on the due date (on time)
    (4, None),    # due soon
    (45, None),   # upcoming
    (-15, -16),   # completed on time
]


def build_schedules(vehicles: list[dict], today: date) -> list[dict]:
    """Deterministic schedule rows for *vehicles* as of *today*."""
    rows: list[dict] = []
    k = 0
    for v in vehicles:
        for code, desc, interval in TASKS:
            due_off, done_off = OUTCOMES[k % len(OUTCOMES)]
            k += 1
            due = today + timedelta(days=due_off)
            last = (due - timedelta(days=interval)).isoformat()
            s = pm.create_pm_schedule(
                vehicle_id=v["vehicleId"], fleet_id=v["fleetId"], basis="calendar",
                interval_value=interval, task_code=code, last_performed_at=last,
            )
            s["scheduleId"] = f"sched-calendar-seed-{v['vehicleId']}-{code}"
            s["taskDescription"] = desc
            s["lastPerformedAt"] = last
            if done_off is not None:
                s["completions"] = [{
                    "scheduleId": s["scheduleId"],
                    "completedDate": (today + timedelta(days=done_off)).isoformat(),
                    "provenance": "simulated",
                }]
            rows.append({key: val for key, val in s.items() if val is not None})
    return rows


def _to_ddb(o: Any) -> Any:
    if isinstance(o, float):
        return Decimal(str(o))
    if isinstance(o, dict):
        return {k: _to_ddb(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_to_ddb(v) for v in o]
    return o


def load_vehicles(table: Any) -> list[dict]:
    kwargs: dict[str, Any] = {
        "FilterExpression": "begins_with(vehicleId, :p) AND attribute_exists(fleetId)",
        "ExpressionAttributeValues": {":p": VEHICLE_PREFIX},
        "ProjectionExpression": "vehicleId, fleetId",
    }
    items: list[dict] = []
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        if not resp.get("LastEvaluatedKey"):
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return sorted(items, key=lambda v: v["vehicleId"])[:MAX_VEHICLES]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--stage", default=os.environ.get("DEPLOYMENT_STAGE", "staging"))
    p.add_argument("--region", default=os.environ.get("AWS_REGION", "us-west-2"))
    p.add_argument("--apply", action="store_true")
    p.add_argument("--allow-stage", default="staging")
    a = p.parse_args()
    if a.stage != a.allow_stage:
        print(f"refusing stage {a.stage!r}; pass --allow-stage {a.stage} to confirm", file=sys.stderr)
        return 2

    import boto3

    ddb = boto3.resource("dynamodb", region_name=a.region)
    vehicles = load_vehicles(ddb.Table(f"cms-{a.stage}-storage-vehicles"))
    rows = build_schedules(vehicles, date.today())
    print(f"{len(vehicles)} vehicles, {len(rows)} schedules")
    if not a.apply:
        print("dry run: nothing written. Re-run with --apply.")
        return 0
    table = ddb.Table(f"cms-{a.stage}-storage-pm-schedules")
    with table.batch_writer(overwrite_by_pkeys=["vehicleId", "scheduleId"]) as batch:
        for r in rows:
            batch.put_item(Item=_to_ddb(r))
    print(f"wrote {len(rows)} schedules")
    return 0


if __name__ == "__main__":
    sys.exit(main())
