#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Seed fleet-wide PM plans into cms-{stage}-storage-pm-plans.

Design: AVX spec 2026-10-05-fi-fleet-health-stage-d group7-notes.md G7-D4, G7-D9.

Dry run (default): installs readonly_guard process guard and prints what would be written.
--apply: puts each plan with ConditionExpression=attribute_not_exists(planId).

Usage:
    python3 deployment/scripts/seed_pm_plans.py --stage staging
    python3 deployment/scripts/seed_pm_plans.py --stage staging --apply
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import os
import sys
from typing import Any

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, _REPO)
import readonly_guard  # noqa: E402

# Tasks by powertrain (G7-D9).
_EV_TASKS = ("TIRE_ROTATION", "BRAKE_INSPECTION", "SCHEDULED_MAINTENANCE",
              "HV_BATTERY_CHECK", "CABIN_FILTER")
_HYBRID_TASKS = _EV_TASKS + ("OIL_CHANGE",)
_ICE_TASKS = ("TIRE_ROTATION", "BRAKE_INSPECTION", "SCHEDULED_MAINTENANCE",
               "CABIN_FILTER", "OIL_CHANGE")

TASKS_BY_POWERTRAIN: dict[str, tuple[str, ...]] = {
    "ev": _EV_TASKS,
    "hybrid": _HYBRID_TASKS,
    "ice": _ICE_TASKS,
}

# Interval config: {fleetType: {taskCode: (basis, interval_value)}}.
# Delivery fleets get shorter intervals; all others use "default".
_INTERVAL_CFG: dict[str, dict[str, tuple[str, int]]] = {
    "rental":   {"TIRE_ROTATION": ("mileage", 7500),  "OIL_CHANGE": ("mileage", 5000),
                 "BRAKE_INSPECTION": ("calendar", 180), "SCHEDULED_MAINTENANCE": ("calendar", 365),
                 "HV_BATTERY_CHECK": ("calendar", 365), "CABIN_FILTER": ("calendar", 365)},
    "delivery": {"TIRE_ROTATION": ("mileage", 5000),  "OIL_CHANGE": ("mileage", 3000),
                 "BRAKE_INSPECTION": ("calendar", 90),  "SCHEDULED_MAINTENANCE": ("calendar", 180),
                 "HV_BATTERY_CHECK": ("calendar", 180), "CABIN_FILTER": ("calendar", 180)},
    "field":    {"TIRE_ROTATION": ("mileage", 7500),  "OIL_CHANGE": ("mileage", 5000),
                 "BRAKE_INSPECTION": ("calendar", 180), "SCHEDULED_MAINTENANCE": ("calendar", 365),
                 "HV_BATTERY_CHECK": ("calendar", 365), "CABIN_FILTER": ("calendar", 365)},
    "public":   {"TIRE_ROTATION": ("mileage", 6000),  "OIL_CHANGE": ("mileage", 4000),
                 "BRAKE_INSPECTION": ("calendar", 120), "SCHEDULED_MAINTENANCE": ("calendar", 270),
                 "HV_BATTERY_CHECK": ("calendar", 270), "CABIN_FILTER": ("calendar", 270)},
    "default":  {"TIRE_ROTATION": ("mileage", 7500),  "OIL_CHANGE": ("mileage", 5000),
                 "BRAKE_INSPECTION": ("calendar", 180), "SCHEDULED_MAINTENANCE": ("calendar", 365),
                 "HV_BATTERY_CHECK": ("calendar", 365), "CABIN_FILTER": ("calendar", 365)},
}

# Fuel type -> powertrain normalisation (case-insensitive keys).
# Synonyms aligned with services/simulation/realtime_telemetry_simulator.py:247-262.
_FUEL_PT: dict[str, str] = {
    "electric": "ev", "ev": "ev", "bev": "ev",
    "battery-electric": "ev", "battery_electric": "ev",
    "hybrid": "hybrid",
    "gasoline": "ice", "diesel": "ice", "petrol": "ice",
}


def _plan_id(fleet_id: str, task_code: str, powertrain: str) -> str:
    digest = hashlib.sha256(f"{fleet_id}|{task_code}|{powertrain}".encode()).hexdigest()
    return f"plan-{digest[:16]}"


def _interval(fleet_type: str, task_code: str) -> tuple[str, int]:
    cfg = _INTERVAL_CFG.get(fleet_type) or _INTERVAL_CFG["default"]
    return cfg.get(task_code) or _INTERVAL_CFG["default"][task_code]


def _build_clients(stage: str, region: str) -> tuple[Any, Any]:
    """Return (fleets_table, vehicles_table, plans_table) as boto3 Table resources.

    All access goes through this function so tests can inject fakes.
    """
    import boto3  # deferred so dry-run guard is already installed
    res = boto3.resource("dynamodb", region_name=region)
    return (
        res.Table(f"cms-{stage}-storage-fleets"),
        res.Table(f"cms-{stage}-storage-vehicles"),
        res.Table(f"cms-{stage}-storage-pm-plans"),
    )



def _scan_all(table: Any, projection: str) -> list[dict]:
    """Page through a full Scan and return all items."""
    kwargs: dict[str, Any] = {"ProjectionExpression": projection}
    items: list[dict] = []
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return items


def _collect_fleets(fleets_table: Any) -> dict[str, str]:
    """Return {fleetId: fleetType} for all fleets."""
    rows = _scan_all(fleets_table, "fleetId, fleetType")
    return {r["fleetId"]: r.get("fleetType", "default") for r in rows if "fleetId" in r}


def _collect_vehicles(vehicles_table: Any) -> tuple[dict[str, list[str]], dict[str, int]]:
    """Return ({fleetId: [powertrain, ...]}, {fleetId: unknown_count}).

    Unknown: fuelType missing or not in _FUEL_PT.  Caller prints the count so
    the dry-run shows the right vehicle total, not a silent zero.
    """
    rows = _scan_all(vehicles_table, "fleetId, fuelType")
    by_fleet: dict[str, list[str]] = {}
    unknown: dict[str, int] = {}
    for r in rows:
        fid = r.get("fleetId")
        if not fid:
            continue
        pt = _FUEL_PT.get((r.get("fuelType") or "").lower())
        if pt is None:
            unknown[fid] = unknown.get(fid, 0) + 1
        else:
            by_fleet.setdefault(fid, []).append(pt)
    return by_fleet, unknown


def build_plans(
    fleet_id: str,
    fleet_type: str,
    powertrains: list[str],
    today: datetime.date,
) -> list[dict]:
    """Return the list of plan items to write for one fleet.

    No AWS calls; pure data transformation — safe to call in tests.
    """
    seen_pts = set(powertrains)
    now_iso = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    today_str = today.isoformat()
    plans: list[dict] = []
    for pt in sorted(seen_pts):  # deterministic order
        for task_code in TASKS_BY_POWERTRAIN[pt]:
            basis, interval_val = _interval(fleet_type, task_code)
            plan_id = _plan_id(fleet_id, task_code, pt)
            plans.append({
                "fleetId": fleet_id,
                "planId": plan_id,
                "taskCode": task_code,
                "basis": basis,
                "interval": interval_val,
                "appliesTo": {
                    "powertrains": [pt],
                    "models": None,
                    "modelYearMin": None,
                    "modelYearMax": None,
                },
                "completions": [],
                "createdBySub": "seed:pm-plans",
                "updatedAt": now_iso,
                "startDate": today_str,
            })
    return plans


def _write_plan(plans_table: Any, item: dict) -> str:
    """Put a single plan.  Returns 'written' | 'present' | raises."""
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
    _today: datetime.date | None = None,
) -> int:
    """Execute the seed.  Returns 0 on success, 1 on any unexpected error."""
    if not apply:
        readonly_guard.install_process_guard()

    build_fn = _build_clients_fn or _build_clients
    fleets_tbl, vehicles_tbl, plans_tbl = build_fn(stage, region)

    today = _today if _today is not None else datetime.datetime.now(datetime.timezone.utc).date()
    fleets = _collect_fleets(fleets_tbl)
    vehicles_by_fleet, unknown_by_fleet = _collect_vehicles(vehicles_tbl)

    total_planned = total_written = total_present = 0
    errors = 0

    for fleet_id, fleet_type in sorted(fleets.items()):
        pts = vehicles_by_fleet.get(fleet_id, [])
        pt_counts: dict[str, int] = {}
        for pt in pts:
            pt_counts[pt] = pt_counts.get(pt, 0) + 1
        unk = unknown_by_fleet.get(fleet_id, 0)
        if not pt_counts:
            if unk:
                print(f"  {fleet_id}: {unk} vehicles, powertrain unknown — no plans")
            else:
                print(f"  {fleet_id}: 0 vehicles — skipped")
            continue

        plans = build_plans(fleet_id, fleet_type, list(pt_counts.keys()), today)
        planned = len(plans)
        written = present = 0

        if apply:
            for item in plans:
                try:
                    result = _write_plan(plans_tbl, item)
                except Exception as exc:  # noqa: BLE001
                    print(f"  ERROR {fleet_id}/{item['planId']}: {exc}", file=sys.stderr)
                    errors += 1
                    continue
                if result == "written":
                    written += 1
                else:
                    present += 1
        else:
            written = 0
            states = [_dry_run_state(plans_tbl, item) for item in plans]
            present = states.count("present")
            if "table_missing" in states:
                print(f"  {fleet_id}: pm-plans table not deployed yet; every plan would be new")

        # Per-fleet summary line
        pt_summary = ", ".join(f"{k}={v}" for k, v in sorted(pt_counts.items()))
        if unk:
            # Vehicles with no recognised powertrain get no plans; say so on the fleet's line
            # rather than leaving them out of its count (review cycle 2 B-W1).
            pt_summary += f", unknown={unk} (no plans)"
        print(
            f"  {fleet_id} [{fleet_type}]  vehicles({pt_summary})"
            f"  plans planned={planned} written={written} present={present}"
        )
        total_planned += planned
        total_written += written
        total_present += present

    print(
        f"\nTotals: planned={total_planned}"
        f"  written={total_written}  present={total_present}"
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
