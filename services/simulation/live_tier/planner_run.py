# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live-tier planner runner: orchestrates a full plan_date pass.

Reads the roster, prefetches rental bookings once, calls plan_vehicle_day per
vehicle, writes items, and emits one EMF line.
"""
from __future__ import annotations

import json
import os
import time as _time
from typing import Any

from .coverage_reader import open_live_interval
from .plan_store import read_roster, write_plan_items
from . import planner as _planner_mod
from .planner import (
    BookingsUnavailable,
    FWE_N_NON_LIVE_TIER_DEFAULT,
    PlanInputError,
    PlanSafetyError,
    plan_live_tier_day,
    plan_vehicle_day,
)

_RENTAL_FLEET = "demo-rental-carshare"
#: DynamoDB table name pattern for the vehicle-snapshot table (task 5.3, D2).
_SNAPSHOT_TABLE_PATTERN = "cms-{stage}-storage-vehicle-snapshot"


def _make_snapshot_fn(ddb_resource: "Any", stage: str, emit=None) -> "Any":
    """Return a ``snapshot_fn(vehicleId) → {startOdometer, startSoc, startTread} | None``.

    Reads the vehicle-snapshot table written by group-4 lane S.  Item shape (pinned
    from lane S's notes, read 2026-10-23):

        pk: vehicleId
        odometer {value, asOf, basis}  (miles)
        batteryCharge {value, asOf, basis}  (percent)
        tires {asOf, basis, positions: {FL: {treadDepthMm, ...}, ...}}

    Maps to the shape plan_live_tier_day expects:
        startOdometer {value, asOf, basis}   (from odometer — NOT from batteryCharge)
        startSoc      {value, asOf, basis}   (from batteryCharge)
        startTread    {FL, FR, RL, RR: {value, asOf, basis}} (from tires.positions)

    A missing item or any missing value → null, never 0 (D2 / test
    test_missing_snapshot_value_uses_null_not_zero).

    Mutations caught (L3-C8)
    ------------------------
    M13  wrong table name → GetItem returns empty → null startOdometer.value → fails.
    M14  odometer from batteryCharge → value is charge% not miles → fails.
    M11c ``odo_raw.get("value") or 0`` → None becomes 0 → fails.
    M11d ``soc_raw.get("value") or 0`` → None becomes 0 → fails.
    M11e ``tread_mm or 0``            → None becomes 0 → fails.
    M11f read error returns zeros     → null snap → assertion on null → fails.
    """
    # L3-C8 M13: correct table name is cms-{stage}-storage-vehicle-snapshot
    table = ddb_resource.Table(_SNAPSHOT_TABLE_PATTERN.format(stage=stage))

    def _get(vehicle_id: str) -> "dict | None":
        try:
            item = table.get_item(Key={"vehicleId": vehicle_id}).get("Item")
        except Exception as exc:  # noqa: BLE001 — table absent or read error
            # W-N5: log the error and RAISE so plan_live_tier_day skips this car
            if emit is not None:
                emit(json.dumps({"livePlannerSnapshotReadError": type(exc).__name__,
                                 "vehicleId": vehicle_id}))
            raise
        if item is None:
            return None

        # L3-C8 M14: odometer → startOdometer (NOT batteryCharge)
        odo_raw = item.get("odometer") or {}
        start_odo = {
            "value": odo_raw.get("value"),  # None if absent — never default to 0 (M11c)
            "asOf":  odo_raw.get("asOf"),
            "basis": odo_raw.get("basis"),
        }

        # batteryCharge → startSoc
        soc_raw = item.get("batteryCharge") or {}
        start_soc = {
            "value": soc_raw.get("value"),  # None if absent — never default to 0 (M11d)
            "asOf":  soc_raw.get("asOf"),
            "basis": soc_raw.get("basis"),
        }

        # tires.positions → startTread (only positions present in the snapshot)
        tires_raw = item.get("tires") or {}
        positions = tires_raw.get("positions") or {}
        tires_asof  = tires_raw.get("asOf")
        tires_basis = tires_raw.get("basis")
        start_tread: "dict | None" = None
        if positions:
            start_tread = {}
            for pos in ("FL", "FR", "RL", "RR"):
                pos_data = positions.get(pos) or {}
                tread_mm = pos_data.get("treadDepthMm")  # None if absent — never 0 (M11e)
                if tread_mm is not None:
                    start_tread[pos] = {
                        "value": tread_mm,
                        "asOf":  pos_data.get("asOf", tires_asof),
                        "basis": tires_basis,
                    }
            if not start_tread:
                start_tread = None

        return {
            "startOdometer": start_odo,
            "startSoc":      start_soc,
            "startTread":    start_tread,
        }

    return _get


def _make_done_miles_fn(plan_table: "Any", plan_date: str, emit=None) -> "Any":
    """Return callable ``(vehicle_id, asof_date) → total DONE drive plannedMiles``.

    Reads the plan table for DONE drives on plan days AFTER ``asof_date`` and
    BEFORE ``plan_date`` (the current planning day).  Bridges the gap between the
    snapshot job (07:30Z) and the planner (05:30Z): yesterday's live drives are not
    yet reflected in the snapshot when the planner runs.

    Mutations caught (L3-C4 two-drive test)
    ----------------------------------------
    Skipping DONE drives → odometer drops back to snapshot value on day 2 →
    test_odometer_non_decreasing_including_done_drives_from_plan_table fails.
    """
    from boto3.dynamodb.conditions import Key, Attr  # noqa: PLC0415
    import datetime as _dt2  # noqa: PLC0415

    try:
        _end = _dt2.date.fromisoformat(plan_date)
    except (ValueError, TypeError):
        _end = _dt2.date.today()

    def _get(vehicle_id: str, asof_date: "str | None") -> float:
        if asof_date is None:
            return 0.0
        try:
            asof = _dt2.date.fromisoformat(str(asof_date))
        except (ValueError, TypeError):
            return 0.0
        total = 0.0
        # Count drives strictly AFTER asOf: the snapshot's odometer.value already
        # includes asOf-day's miles (lane S: dataThrough = asOf, value covers that day).
        # Starting from asOf itself would double-count those miles (C-N2).
        check_date = asof + _dt2.timedelta(days=1)
        while check_date < _end:
            sk_prefix = f"{vehicle_id}#"
            try:
                resp = plan_table.query(
                    KeyConditionExpression=(
                        Key("planDate").eq(check_date.isoformat())
                        & Key("sk").begins_with(sk_prefix)
                    ),
                    FilterExpression=Attr("kind").eq("drive") & Attr("status").eq("DONE"),
                )
                for item in resp.get("Items", []):
                    total += float(item.get("plannedMiles") or 0)
            except Exception as exc:  # noqa: BLE001 — W-N5: emit, then re-raise so caller skips
                if emit is not None:
                    emit(json.dumps({"livePlannerDoneMilesReadError": type(exc).__name__,
                                     "vehicleId": vehicle_id}))
                raise
            check_date += _dt2.timedelta(days=1)
        return total

    return _get


def _make_count_non_live_tier(stage: str, ecs_client: "Any", emit=None) -> "Any":
    """Return callable counting RUNNING fwe-agent tasks NOT started by the live tier.

    Decision (group5-lane-notes § "Cap accounting", L3-W7): the plan-time count
    is of *non-live-tier* agents only.  Live-tier agents left over from a previous
    day may still be RUNNING (stopped later by the heal pass); they don't count
    against the next day's cap.

    Uses ``describe_tasks`` to read the ``startedBy`` field on each task ARN returned
    by ``list_tasks``.  Lists all pages before describing.

    Mutations caught
    ----------------
    M2a  count all tasks (no startedBy filter) → includes live-tier leftovers →
         overestimates n_non_live_tier → fewer live-tier slots → test fails.
    M2b  wrong cluster / family → Stubber rejects → propagates.
    M10  nextToken ignored → page 2 missed → count under-reported → test fails.
    """
    from .planner import LIVE_TIER_STARTED_BY  # noqa: PLC0415
    cluster = f"cms-{stage}-simulation"
    family = f"cms-{stage}-fwe-agent"

    def _count() -> int:
        arns: list = []
        kwargs: dict = {
            "cluster": cluster,
            "family": family,
            "desiredStatus": "RUNNING",
        }
        while True:
            resp = ecs_client.list_tasks(**kwargs)
            arns.extend(resp.get("taskArns", []))
            token = resp.get("nextToken")
            if not token:
                break
            kwargs["nextToken"] = token

        if not arns:
            return 0

        # describe_tasks to inspect startedBy; batch in ≤100 at a time
        n = 0
        for i in range(0, len(arns), 100):
            batch = arns[i:i + 100]
            desc = ecs_client.describe_tasks(cluster=cluster, tasks=batch)
            for task in desc.get("tasks", []):
                if task.get("startedBy", "") != LIVE_TIER_STARTED_BY:
                    n += 1
        return n

    return _count


def run_planner(
    plan_date: str,
    *,
    plan_table: Any,
    coverage_table: Any,
    vehicles_table: Any,
    locations_table: Any,
    bookings_source: Any,
    duty_cycle: dict | None = None,
    n_non_live_tier: int | None = None,
    snapshot_fn: Any | None = None,
    ecs_client: Any | None = None,
    emit=print,
) -> dict:
    """Plan all live vehicles for *plan_date*.

    Args:
        plan_date:        ISO-8601 date string.
        plan_table:       DynamoDB Table resource (roster + plan items).
        coverage_table:   DynamoDB Table resource (record coverage).
        vehicles_table:   DynamoDB Table resource (vehicle properties).
        locations_table:  DynamoDB Table resource (location data, key fleetId+locationId).
        bookings_source:  AthenaBookingSource instance (prefetch called here, once).
        duty_cycle:       Duty-cycle dict; ``None`` loads from the default path.
        n_non_live_tier:  Override for the non-live-tier FWE agent count.  When ``None``
                          and ``ecs_client`` is provided, counted from ECS RUNNING tasks.
                          Falls back to ``FWE_N_NON_LIVE_TIER_DEFAULT`` when both are
                          absent (e.g. in unit tests that do not inject ECS).
        snapshot_fn:      Override for the snapshot lookup; ``None`` builds an adapter
                          from ``ecs_client``'s region / stage env var.  Pass a stub in
                          tests to avoid real DynamoDB reads.
        ecs_client:       Boto3 ECS client used to count RUNNING fwe-agent tasks when
                          ``n_non_live_tier`` is ``None``.  Injected by planner_handler.
        emit:             Callable for the EMF line (default ``print``).

    Returns:
        Summary dict with keys: vehicles_planned, items, drift, plan_errors,
        not_live, no_location, bookings_unavailable, plan_input_error,
        plan_safety_error, error.
    """
    roster = read_roster(plan_table)

    # ── Prefetch rental bookings once, by fleet ──────────────────────────────
    bookings_read_errors = 0
    if any(e.get("fleetId") == _RENTAL_FLEET for e in roster):
        try:
            bookings_source.prefetch(_RENTAL_FLEET, plan_date)
        except Exception as exc:  # review c1 A-W7: rental's read must not cost the depot fleets their day
            bookings_read_errors = 1
            emit(json.dumps({"livePlannerBookingsReadError": type(exc).__name__,
                             "planDate": plan_date}))

    # ── Per-vehicle planning loop ─────────────────────────────────────────────
    counts: dict[str, int] = dict(
        vehicles_planned=0,
        not_live=0,
        no_location=0,
        bookings_unavailable=0,
        plan_input_error=0,
        plan_safety_error=0,
        error=0,
    )
    total_items = 0
    total_drift = 0

    # When FWE_LIVE_DRIVES_ENABLED, collect all FWE vehicles together so
    # plan_live_tier_day can stagger their drives across the cap.
    fwe_vehicles: list = []
    fwe_locations: dict = {}

    for entry in roster:
        vehicle_id: str | None = entry.get("vehicleId")
        vin: str = entry.get("vin") or vehicle_id or ""
        fleet_id: str | None = entry.get("fleetId")
        mode: str = entry.get("mode") or "mqtt_direct"

        try:
            # Skip vehicles with no live-tier coverage interval on this date.
            if not open_live_interval(coverage_table, vehicle_id, plan_date):
                counts["not_live"] += 1
                continue

            # Fetch vehicle properties from the vehicles table.
            veh = vehicles_table.get_item(Key={"vehicleId": vehicle_id}).get("Item")
            if not veh or not veh.get("locationId"):
                counts["no_location"] += 1
                continue
            location_id: str = str(veh["locationId"])

            # Fetch location from the locations table (key: fleetId + locationId).
            loc = locations_table.get_item(
                Key={"fleetId": fleet_id, "locationId": location_id}
            ).get("Item")
            if not loc:
                counts["no_location"] += 1
                continue

            vehicle: dict = {
                "vehicleId": vehicle_id,
                "vin": vin,
                "fleetId": fleet_id,
                "fuelType": veh.get("fuelType"),
                "batteryCapacityKwh": veh.get("batteryCapacityKwh"),
            }

            if mode == "fwe" and _planner_mod.FWE_LIVE_DRIVES_ENABLED:
                # Accumulate for a single staggered plan_live_tier_day call below.
                fwe_vehicles.append(vehicle)
                fwe_locations[vehicle_id] = loc
                # W-N4: do NOT count here — plan_live_tier_day may skip some cars internally.
                # VehiclesPlanned is set after the batch based on cars that got drives.
                continue

            # Non-FWE or FWE-disabled: plan individually.
            bookings: list | None = None
            if fleet_id == _RENTAL_FLEET:
                bookings = bookings_source.bookings_for(vin, plan_date)

            other_locations: dict = {}
            for bk in bookings or []:
                lid = str(bk.get("location_id") or "")
                if lid and lid != loc.get("locationId") and lid not in other_locations:
                    row = locations_table.get_item(
                        Key={"fleetId": fleet_id, "locationId": lid}).get("Item")
                    if row:
                        other_locations[lid] = row

            items = plan_vehicle_day(
                vehicle,
                plan_date,
                location=loc,
                is_fwe=(mode == "fwe"),
                bookings=bookings,
                duty_cycle=duty_cycle,
                locations=other_locations,
            )
            result = write_plan_items(plan_table, items)
            total_items += result.get("written", 0)
            total_drift += len(result.get("drift", []))
            counts["vehicles_planned"] += 1

        except BookingsUnavailable:
            counts["bookings_unavailable"] += 1
        except PlanInputError:
            counts["plan_input_error"] += 1
        except PlanSafetyError:
            counts["plan_safety_error"] += 1
        except Exception:  # noqa: BLE001
            counts["error"] += 1

    # ── Staggered FWE batch (task 5.3) ───────────────────────────────────────
    fwe_unplaceable = 0  # L3-W3: drives kept at natural start due to cap overflow
    if fwe_vehicles:
        # n_non_live_tier: use provided value, or count from ECS, or fall back to default.
        if n_non_live_tier is not None:
            _n_non = n_non_live_tier
        elif ecs_client is not None and _planner_mod.FWE_LIVE_DRIVES_ENABLED:
            # L3-W7: count only non-live-tier agents so yesterday's live-tier
            # leftovers don't inflate the count and steal tomorrow's slots.
            stage_env = os.environ.get("DEPLOYMENT_STAGE", "staging")
            _count_fn = _make_count_non_live_tier(stage_env, ecs_client, emit)
            try:
                _n_non = _count_fn()
            except Exception as _ecs_exc:  # noqa: BLE001
                # L3-W7: log ECS read errors instead of silently falling back
                emit(json.dumps({"livePlannerEcsReadError": type(_ecs_exc).__name__,
                                 "planDate": plan_date}))
                _n_non = FWE_N_NON_LIVE_TIER_DEFAULT
        else:
            _n_non = FWE_N_NON_LIVE_TIER_DEFAULT

        # snapshot_fn: use provided value, or build adapter from the snapshot table.
        if snapshot_fn is not None:
            _snap_fn = snapshot_fn
        elif ecs_client is not None:
            # ecs_client is a proxy for "we have real AWS credentials"; build adapter.
            import boto3 as _boto3  # noqa: PLC0415
            _ddb = _boto3.resource("dynamodb")
            stage_env = os.environ.get("DEPLOYMENT_STAGE", "staging")
            # L3-W7: pass emit so read errors are logged (not silently swallowed)
            _snap_fn = _make_snapshot_fn(_ddb, stage_env, emit=emit)
        else:
            _snap_fn = None  # tests that do not inject ecs_client supply snapshot_fn directly

        try:
            _fwe_error_vids: set = set()  # W-R3-1: only actually-skipped vids count as errors
            fwe_items = plan_live_tier_day(
                fwe_vehicles,
                plan_date,
                n_non_live_tier=_n_non,
                snapshot_fn=_snap_fn,
                done_miles_fn=_make_done_miles_fn(plan_table, plan_date, emit=emit),
                duty_cycle=duty_cycle,
                locations=fwe_locations,
                error_collector=_fwe_error_vids,
            )
            result = write_plan_items(plan_table, fwe_items)
            total_items += result.get("written", 0)
            total_drift += len(result.get("drift", []))
            # L3-W3: count unplaceable drives (drives kept at natural start due to cap overflow)
            fwe_unplaceable += sum(1 for it in fwe_items if it.get("capOverflow"))
            # W-R3-1: a car with no duty day (zero drives) still counts as planned;
            # only cars plan_live_tier_day actually skipped (read error, PlanInputError,
            # PlanSafetyError, no location) count as errors.
            n_fwe_error = len(_fwe_error_vids)
            counts["vehicles_planned"] += len(fwe_vehicles) - n_fwe_error
            counts["plan_safety_error"] += n_fwe_error
        except (PlanInputError, PlanSafetyError):
            counts["plan_safety_error"] += len(fwe_vehicles)
        except Exception:  # noqa: BLE001
            counts["error"] += len(fwe_vehicles)

    plan_errors = (
        counts["bookings_unavailable"]
        + counts["plan_input_error"]
        + counts["plan_safety_error"]
        + counts["error"]
    )
    stage = os.environ.get("DEPLOYMENT_STAGE", "unknown")

    emf = {
        "_aws": {
            "Timestamp": int(_time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": "CMS/LiveTier",
                    "Dimensions": [["Stage"]],
                    "Metrics": [
                        {"Name": "PlannerRuns", "Unit": "Count"},
                        {"Name": "VehiclesPlanned", "Unit": "Count"},
                        {"Name": "Items", "Unit": "Count"},
                        {"Name": "Drift", "Unit": "Count"},
                        {"Name": "PlanErrors", "Unit": "Count"},
                        {"Name": "BookingsReadErrors", "Unit": "Count"},
                        {"Name": "Unplaceable", "Unit": "Count"},
                    ],
                }
            ],
        },
        "Stage": stage,
        "PlannerRuns": 1,
        "VehiclesPlanned": counts["vehicles_planned"],
        "Items": total_items,
        "Drift": total_drift,
        "PlanErrors": plan_errors,
        "BookingsReadErrors": bookings_read_errors,
        "Unplaceable": fwe_unplaceable,  # L3-W3
    }
    emit(json.dumps(emf, separators=(",", ":")))

    return {
        **counts,
        "items": total_items,
        "drift": total_drift,
        "plan_errors": plan_errors,
        "unplaceable": fwe_unplaceable,
    }
