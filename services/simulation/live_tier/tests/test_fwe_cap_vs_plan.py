# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""F1.6 fix — C6, W10, W11 and 1.6 suggestions for the staggered live tier.

test_fwe_stagger.py (task 1.6) is kept **unchanged** per the
"existing live-tier/roster suites unchanged" rule.  This file adds the
assertions identified as missing in review Cycle 1.

Gap addressed         | Reviewer finding
--------------------- | ----------------
C6                    | The planner cap is never checked against the plan's actual
                      | agent windows.  _overlap_count is defined but never called
                      | on the plan table output of run_planner.
W10 (positive)        | "7 running → start" case absent; "always defer" or reserve=3
                      | both survive the existing test.
W10 (deferred status) | The deferred drive's plan table row is never inspected
                      | ("counted, never silently dropped", decisions.md).
W10 (ECS counter)     | count_fwe_tasks=lambda: 8 fakes the real ECS list_tasks call.
W11 (tread)           | Tread from the snapshot not asserted.
W11 (snapshot shape)  | Snapshot shape {startOdometerMi/startSocPct/startTreadMm}
                      | doesn't match derive's {value, asOf, basis}.
W11 (simulations row) | No test that each agent start writes a simulations row with
                      | agentTaskArn (spec Accept, D8 item 2).
1.6 suggestion        | live_tier_cap floor at 0; dry-run peak report; Marcus ID.

Fixture
-------
25-car 7/6/5+7 fleet split (no rental — avoids bookings dependency):
  • 7 lastmile-delivery  operating [8,20] CDT = [13,01]Z  (peak contributor)
  • 6 field-service      operating [8,18] CDT = [13,23]Z  (peak contributor)
  • 5 field-service      same duty cycle, distinct location (scaled to 5 cars)
  • 7 depot-delivery     operating [9,19] CDT = [14,00]Z  (peak contributor)
Total drives (unstaggered): 50 drives across 25 cars (25 cars × 2 trips_per_day).
D8 uses ~125 drives (18 cars × ~7 trips); 50 is deliberate for test tractability —
the cap and duty-window checks scale correctly to smaller fixtures.
Unstaggered peak (with ±5 min margin): **18** concurrent at ~15:30Z UTC.
N = 1 (Marcus MRDN0000000000015, non-live-tier FWE agent).
live_tier_cap(N=1) = 10 − 2 − 1 = **7**.
Stagger must reduce 18 → ≤7.

All tests are xfail(strict=True) for task 5.3.  Run with --runxfail to see
each fail only on the new behaviour, not on an unrelated import error.

    cd services
    python -m pytest simulation/live_tier/tests/test_fwe_cap_vs_plan.py -q
    # → 10 xfailed

    python -m pytest simulation/live_tier/tests/test_fwe_cap_vs_plan.py -q \\
        --runxfail
    # → 10 FAILED (each on the named new behaviour)
"""
from __future__ import annotations

import datetime
import hashlib
import os
import sys
import zoneinfo
from typing import Any, Callable

import boto3
import pytest
from botocore.stub import Stubber
from moto import mock_aws

# ── path setup ────────────────────────────────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_LIVE_TIER = os.path.dirname(_HERE)
_SIM = os.path.dirname(_LIVE_TIER)
_SERVICES = os.path.dirname(_SIM)
_REPO_ROOT = os.path.dirname(_SERVICES)

for _p in (_SERVICES, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from simulation.live_tier import planner        # noqa: E402
from simulation.live_tier import dispatcher     # noqa: E402
from simulation.live_tier import plan_store     # noqa: E402
from simulation.live_tier.planner_run import run_planner  # noqa: E402

_UTC = datetime.timezone.utc
_PLAN_DATE = "2026-10-22"

# Marcus's canonical vehicleId (spec § "The cars checked live" and task 1.4).
# test_fwe_stagger.py uses MRDN0000000000015 — this file uses the canonical form
# from 1.4 so a later fix can consolidate (1.6 suggestion).
_MARCUS_VID = "MRDN0000000000015"
_N_NON_LIVE_TIER = 1   # Marcus's all-day agent
_EXPECTED_CAP = 8      # 10 − 1 − 1  (LIVE_TIER_RESERVE_SLOTS=1 as of F25.3)

# ── Duty cycles (real 2026-10-22 operating windows, America/Chicago CDT=UTC-5) ──

_DUTY_CYCLE: dict[str, Any] = {
    "demo-lastmile-delivery": {
        "weekdays": [0, 1, 2, 3, 4, 5],
        "trips_per_day": 2,
        "miles_per_trip": 8.5,
        "operating_hours": [8, 20],   # 8AM–8PM CDT = 13:00–01:00Z
        "timezone": "America/Chicago",
        "avg_speed_mph": 18,
        "safety_event_rate": 0.02,
    },
    "demo-field-service": {
        "weekdays": [0, 1, 2, 3, 4, 5],
        "trips_per_day": 2,
        "miles_per_trip": 12.5,
        "operating_hours": [8, 18],   # 8AM–6PM CDT = 13:00–23:00Z
        "timezone": "America/Chicago",
        "avg_speed_mph": 28,
        "safety_event_rate": 0.015,
    },
    "demo-depot-delivery": {
        "weekdays": [0, 1, 2, 3, 4, 5, 6],
        "trips_per_day": 2,
        "miles_per_trip": 10.0,
        "operating_hours": [9, 19],   # 9AM–7PM CDT = 14:00–00:00Z
        "timezone": "America/Chicago",
        "avg_speed_mph": 22,
        "safety_event_rate": 0.02,
    },
}

# ── Fleet groups: (fleet_id, n_cars, lat, lon) ────────────────────────────────
# 7 + 6 + 5 + 7 = 25 cars.  No rental fleet to avoid bookings dependency.
_FLEET_GROUPS: list[tuple[str, int, float, float]] = [
    ("demo-lastmile-delivery", 7, 30.2672, -97.7431),   # Austin
    ("demo-field-service",     6, 41.8827, -87.6233),   # Chicago
    ("demo-field-service",     5, 41.8827, -87.6233),   # Chicago (scaled sub-group)
    ("demo-depot-delivery",    7, 41.8827, -87.6233),   # Chicago
]

# ── Helpers ───────────────────────────────────────────────────────────────────

def _iso(ts: datetime.datetime) -> str:
    return ts.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _plan_hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()[:16]


def _drive_overlap_count(items: list[dict], margin_s: int = 5 * 60) -> int:
    """Peak concurrent drive-window count across the plan day.

    Each drive item's window expands by ±margin_s (5 min default) to capture
    the FWE agent's warm-up and wind-down time.  Sampled every 5 minutes.
    """
    windows: list[tuple[datetime.datetime, datetime.datetime]] = []
    for it in items:
        if it.get("kind") != "drive":
            continue
        s = datetime.datetime.fromisoformat(it["startAt"].replace("Z", "+00:00"))
        e = datetime.datetime.fromisoformat(it["endAt"].replace("Z", "+00:00"))
        windows.append((s - datetime.timedelta(seconds=margin_s),
                        e + datetime.timedelta(seconds=margin_s)))
    if not windows:
        return 0
    d = datetime.date.fromisoformat(_PLAN_DATE)
    t = datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC)
    end = t + datetime.timedelta(hours=24)
    peak = 0
    while t < end:
        c = sum(1 for s, e in windows if s <= t < e)
        if c > peak:
            peak = c
        t += datetime.timedelta(minutes=5)
    return peak


def _snapshot_fn(vehicle_id: str) -> dict:
    """Snapshot with {value, asOf, basis} shape per derive's contract (W11)."""
    h = int(hashlib.sha256(vehicle_id.encode()).hexdigest()[:8], 16)
    # D2: basis is one of 'live', 'feed', 'history'.
    # startOdometer comes from CMS trip history → 'history'
    # startSoc comes from the latest FWE telemetry reading → 'live'
    # startTread comes from ADP tire health (ADP-generated history product) → 'history'
    return {
        "startOdometer": {
            "value": 30000.0 + (h % 10000),
            "asOf": _PLAN_DATE,
            "basis": "history",
        },
        "startSoc": {
            "value": 50.0 + (h % 30),
            "asOf": _PLAN_DATE,
            "basis": "live",
        },
        "startTread": {
            "FL": {"value": 7.0 + (h % 3), "asOf": _PLAN_DATE, "basis": "history"},
            "FR": {"value": 7.0 + (h % 3), "asOf": _PLAN_DATE, "basis": "history"},
            "RL": {"value": 7.5 + (h % 2), "asOf": _PLAN_DATE, "basis": "history"},
            "RR": {"value": 7.5 + (h % 2), "asOf": _PLAN_DATE, "basis": "history"},
        },
    }


# ── moto DynamoDB fixtures ────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _fake_creds(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("DEPLOYMENT_STAGE", "test")


@pytest.fixture()
def plan_tables():
    """Four DynamoDB tables for run_planner (roster + coverage + vehicles + locations)."""
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")

        plan_t = ddb.create_table(
            TableName="cms-test-live-plan",
            KeySchema=[
                {"AttributeName": "planDate", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "planDate", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        cov_t = ddb.create_table(
            TableName="cms-test-coverage",
            KeySchema=[
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "coverageKey", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "coverageKey", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        veh_t = ddb.create_table(
            TableName="cms-test-vehicles",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        loc_t = ddb.create_table(
            TableName="cms-test-locations",
            KeySchema=[
                {"AttributeName": "fleetId", "KeyType": "HASH"},
                {"AttributeName": "locationId", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "fleetId", "AttributeType": "S"},
                {"AttributeName": "locationId", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        for tbl in (plan_t, cov_t, veh_t, loc_t):
            tbl.meta.client.get_waiter("table_exists").wait(TableName=tbl.name)
        yield plan_t, cov_t, veh_t, loc_t


@pytest.fixture()
def dispatcher_tables():
    """Plan + coverage + groundings tables for dispatcher tests."""
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")

        plan = ddb.create_table(
            TableName="cms-test-storage-live-plan",
            KeySchema=[
                {"AttributeName": "planDate", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "planDate", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        coverage = ddb.create_table(
            TableName="cms-test-storage-record-coverage",
            KeySchema=[
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "coverageKey", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "coverageKey", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        groundings = ddb.create_table(
            TableName="cms-test-storage-vehicle-groundings",
            KeySchema=[
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "actionId", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "actionId", "AttributeType": "S"},
                {"AttributeName": "openFleetId", "AttributeType": "S"},
                {"AttributeName": "groundedAt", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "open-groundings-index",
                "KeySchema": [
                    {"AttributeName": "openFleetId", "KeyType": "HASH"},
                    {"AttributeName": "groundedAt", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
        for tbl in (plan, coverage, groundings):
            tbl.meta.client.get_waiter("table_exists").wait(TableName=tbl.name)
        yield plan, coverage, groundings


# ── Table-populating helpers ───────────────────────────────────────────────────

class _StubBookings:
    def prefetch(self, fleet_id, plan_date):
        pass
    def bookings_for(self, vin, plan_date):
        return None


def _populate_tables_for_run_planner(plan_t, cov_t, veh_t, loc_t,
                                     monkeypatch) -> list[dict]:
    """Populate the 4 tables with the 25-car 7/6/5+7 fixture.

    Sets FWE_LIVE_DRIVES_ENABLED=True so FWE vehicles produce drive items
    (with the current plan_vehicle_day).  Task 5.3 will replace this with
    plan_live_tier_day's staggered output.

    Returns the list of vehicle dicts for use in assertions.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)

    vehicles = []
    vid_index = 0
    for fleet_id, n, lat, lon in _FLEET_GROUPS:
        loc_id = f"loc-{fleet_id.replace('-', '_')}-{vid_index}"
        loc_t.put_item(Item={
            "fleetId": fleet_id,
            "locationId": loc_id,
            "latitude": str(lat),
            "longitude": str(lon),
            "timeZone": "America/Chicago",
        })
        for j in range(n):
            vid = f"VH{vid_index:04d}"
            vin = f"VIN{vid_index:04d}"
            # Use non-default batteryCapacityKwh (not 75 kWh default that D1 removes)
            from decimal import Decimal
            veh_t.put_item(Item={
                "vehicleId": vid,
                "vin": vin,
                "fleetId": fleet_id,
                "locationId": loc_id,
                "fuelType": "electric",
                "batteryCapacityKwh": Decimal("65"),   # D1 replaces 75-kWh default
            })
            cov_t.put_item(Item={
                "vehicleId": vid,
                "coverageKey": f"live#2026-10-01",
                "fromDate": "2026-10-01",
            })
            # Roster row (planDate='roster', sk=vehicleId)
            plan_t.put_item(Item={
                "planDate": "roster",
                "sk": vid,
                "vehicleId": vid,
                "vin": vin,
                "fleetId": fleet_id,
                "mode": "fwe",
            })
            vehicles.append({
                "vehicleId": vid,
                "vin": vin,
                "fleetId": fleet_id,
                "fuelType": "electric",
                "batteryCapacityKwh": 65,
            })
            vid_index += 1
    return vehicles


def _add_live_interval(cov_t, vehicle_id):
    cov_t.put_item(Item={
        "vehicleId": vehicle_id,
        "coverageKey": "live#2026-10-22",
        "fromDate": "2026-10-22",
    })


def _put_pending_agent(plan_t, vehicle_id, start_iso, end_iso):
    plan_t.put_item(Item={
        "planDate": _PLAN_DATE,
        "sk": f"{vehicle_id}#000",
        "vehicleId": vehicle_id,
        "vin": vehicle_id,
        "fleetId": "demo-field-service",
        "kind": "agent",
        "status": "PENDING",
        "planHash": _plan_hash(f"agent-{vehicle_id}"),
        "planVersion": "live-plan-v1",
        "startAt": start_iso,
        "endAt": end_iso,
        "seq": 0,
    })


# ── Dispatcher helpers ────────────────────────────────────────────────────────

class _Recorder:
    """Captures calls and simulations-table writes."""
    def __init__(self):
        self.ensure_calls: list[dict] = []
        self.sessions_written: list[dict] = []

    def ensure_agent(self, item: dict) -> dict:
        self.ensure_calls.append(dict(item))
        return {
            "ok": True,
            "taskArn": "arn:aws:ecs:us-east-1:123456789012:task/tsk-001",
        }

    def start_drive(self, item: dict) -> dict:
        return {"ok": True, "simulationId": "sim-001",
                "taskArn": "arn:aws:ecs:us-east-1:123456789012:task/tsk-001"}


def _dispatch_extended(
    now: datetime.datetime,
    plan_table: Any,
    coverage_table: Any,
    groundings_table: Any,
    *,
    count_fwe_tasks: Callable,
    recorder: _Recorder | None = None,
    stage: str = "test",
) -> tuple[dict, list[str]]:
    """Call dispatch() with the new count_fwe_tasks parameter.

    Expected extended signature for task 5.3::

        dispatch(now, *, plan_table, coverage_table, groundings_table,
                 starter, write_depot_session, stage,
                 count_fwe_tasks, emit=print) -> dict

    If count_fwe_tasks is rejected (TypeError), the xfail catches it.
    """
    emitted: list[str] = []
    if recorder is None:
        recorder = _Recorder()
    summary = dispatcher.dispatch(
        now,
        plan_table=plan_table,
        coverage_table=coverage_table,
        groundings_table=groundings_table,
        starter=recorder,
        write_depot_session=lambda _: {"ok": True, "sessionId": "ses-x"},
        stage=stage,
        count_fwe_tasks=count_fwe_tasks,    # NEW: task 5.3
        emit=emitted.append,
    )
    return summary, emitted


# ═══════════════════════════════════════════════════════════════════════════════
# C6 — cap checked against run_planner output
# ═══════════════════════════════════════════════════════════════════════════════

def test_cap_checked_against_run_planner_output(plan_tables, monkeypatch):
    """C6: _overlap_count on actual run_planner drive items must satisfy the cap.

    The 25-car busy fixture produces an unstaggered peak of 18 concurrent
    drive windows (±5 min) at ~15:30Z UTC.  After task 5.3's plan_live_tier_day
    stagger, run_planner writes drive items whose overlap must be ≤ 7.

    Reviewer demonstration (C6)
    ---------------------------
    The existing test_planner_cap_enforced checks constants only and never calls
    _overlap_count on plan items written to the table.  A plan_live_tier_day
    that puts all 25 cars at 09:00Z (peak = 25) would pass every existing test.
    This test fails that mutation because:
        _drive_overlap_count(drive_items, 5*60) == 25 > 7 → AssertionError
    (or AttributeError when live_tier_cap is absent, which is the pre-5.3 state).

    Mutations caught
    ----------------
    M_noStagger: plan_live_tier_day places all drives at 09:00Z →
        _drive_overlap_count returns 25 (> live_tier_cap(1)=7) → fails.
    M_cap10:     live_tier_cap(n) always returns 10 (reserve ignored) →
        overlap 18 ≤ 10 passes, but 10 ≠ 7 is caught by constant tests.
    """
    plan_t, cov_t, veh_t, loc_t = plan_tables
    _populate_tables_for_run_planner(plan_t, cov_t, veh_t, loc_t, monkeypatch)

    run_planner(
        _PLAN_DATE,
        plan_table=plan_t,
        coverage_table=cov_t,
        vehicles_table=veh_t,
        locations_table=loc_t,
        bookings_source=_StubBookings(),
        duty_cycle=_DUTY_CYCLE,
        emit=lambda _: None,
    )

    # Collect all drive items written to the plan table.
    from boto3.dynamodb.conditions import Key
    items = plan_t.query(
        KeyConditionExpression=Key("planDate").eq(_PLAN_DATE),
    )["Items"]
    drive_items = [it for it in items if it.get("kind") == "drive"]

    # The stagger must exist for drive items to exist in significant numbers.
    assert len(drive_items) > 0, (
        "run_planner must write drive items for FWE cars when "
        "FWE_LIVE_DRIVES_ENABLED=True (task 5.3 sets this True). "
        "C6: if drive_items is empty, there is nothing to check the stagger against."
    )

    # This call raises AttributeError pre-5.3 because live_tier_cap is absent.
    # Post-5.3 it returns 7 (10 − 2 − 1 with Marcus's agent).
    cap = planner.live_tier_cap(n_non_live_tier=_N_NON_LIVE_TIER)   # AttributeError

    overlap = _drive_overlap_count(drive_items, margin_s=5 * 60)
    assert overlap <= cap, (
        f"run_planner wrote drive items with peak overlap {overlap} > cap {cap}. "
        f"Fixture unstaggered peak is 18; stagger must reduce to ≤{cap}. "
        "C6 mutation M_noStagger: plan_live_tier_day puts all 25 cars at 09:00Z "
        "(peak=25) → this assertion fails.  overlap={overlap}"
    )

    # C6 (F3.3 fix): count moves against the unstaggered (natural) start times.
    # Without staggering every fleet's drives start at the duty-window open in UTC:
    #   demo-lastmile-delivery: [8,20] CDT → 13:00Z
    #   demo-field-service:     [8,18] CDT → 13:00Z
    #   demo-depot-delivery:    [9,19] CDT → 14:00Z
    # A stagger that moves no drives still produces distinct starts across fleets
    # (13:00Z vs 14:00Z), so len(distinct_starts) > 1 is satisfied without staggering.
    # The fix: compare each drive's actual startAt against its fleet's natural startAt.
    def _natural_start_utc(fleet_id: str) -> str:
        dc = _DUTY_CYCLE.get(fleet_id, {})
        tz = zoneinfo.ZoneInfo(dc.get("timezone", "UTC"))
        op_open = dc.get("operating_hours", [0, 24])[0]
        d = datetime.date.fromisoformat(_PLAN_DATE)
        local_open = datetime.datetime(d.year, d.month, d.day, op_open, 0, 0, tzinfo=tz)
        return local_open.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    fleet_natural: dict[str, str] = {
        fid: _natural_start_utc(fid) for fid in _DUTY_CYCLE
    }
    moved = sum(
        1 for it in drive_items
        if it["startAt"] != fleet_natural.get(it.get("fleetId", ""), "UNKNOWN")
    )
    assert moved > 0, (
        f"No drives were moved from their natural (unstaggered) start times. "
        f"Natural starts by fleet: {fleet_natural}. "
        "C6 M_noStagger: plan_live_tier_day returns all drives at natural start → "
        "moved==0 → assertion fails.  Unstaggered peak 18 > cap 7 requires redistribution."
    )


def test_all_input_cars_present_after_stagger(monkeypatch):
    """C6: every input car must have ≥1 drive in the staggered plan.

    Reviewer demonstration (C6)
    ---------------------------
    The existing test_stagger_moves_not_drops builds per_vehicle only from cars
    that have drives, so a plan_live_tier_day that drops 18 of 25 cars still
    passes (total_miles > 0).  This test checks every car is present.

    Mutations caught
    ----------------
    M_dropCars: plan_live_tier_day drops 18 of 25 cars → fewer than 25 vehicleIds
        in drive items → assertion fails.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)

    # Build vehicle list for the 25-car fixture.
    vehicles: list[dict] = []
    vid_index = 0
    for fleet_id, n, lat, lon in _FLEET_GROUPS:
        for j in range(n):
            vehicles.append({
                "vehicleId": f"VH{vid_index:04d}",
                "vin": f"VIN{vid_index:04d}",
                "fleetId": fleet_id,
                "fuelType": "electric",
                "batteryCapacityKwh": 65,  # D1 removes 75-kWh default
            })
            vid_index += 1

    locations = {
        v["vehicleId"]: {
            "locationId": f"loc-{i}",
            "latitude": lat,
            "longitude": lon,
            "timeZone": "America/Chicago",
        }
        for i, ((fleet_id, n, lat, lon), v) in enumerate(
            zip(_FLEET_GROUPS, vehicles)
        )
        for v in [v]
    }
    # rebuild per-vehicle location map
    locations = {}
    vid_index = 0
    for fleet_id, n, lat, lon in _FLEET_GROUPS:
        for j in range(n):
            vid = f"VH{vid_index:04d}"
            locations[vid] = {
                "locationId": f"loc-g{vid_index}",
                "latitude": lat,
                "longitude": lon,
                "timeZone": "America/Chicago",
            }
            vid_index += 1

    # AttributeError raised here: plan_live_tier_day doesn't exist in task 1.6.
    items = planner.plan_live_tier_day(   # AttributeError
        vehicles,
        _PLAN_DATE,
        n_non_live_tier=_N_NON_LIVE_TIER,
        snapshot_fn=_snapshot_fn,
        duty_cycle=_DUTY_CYCLE,
        locations=locations,
    )

    drive_items = [it for it in items if it.get("kind") == "drive"]
    vids_with_drives = {it["vehicleId"] for it in drive_items}
    expected_vids = {v["vehicleId"] for v in vehicles}
    missing = expected_vids - vids_with_drives
    assert not missing, (
        f"plan_live_tier_day dropped {len(missing)} cars from the plan: "
        f"{sorted(missing)[:5]}{'...' if len(missing)>5 else ''}. "
        "Every input car must have ≥1 drive (moved, not dropped). "
        "C6 mutation M_dropCars: dropping 18 cars leaves per-vehicle check empty → fails."
    )

    # C6 (F2.2 addition): per-car plannedMiles equal the unstaggered plan.
    # Each car's total plannedMiles must equal trips_per_day × miles_per_trip.
    # A mutation that drops one drive per car would cut miles in half.
    per_vehicle: dict[str, float] = {}
    for it in drive_items:
        vid = it["vehicleId"]
        per_vehicle[vid] = per_vehicle.get(vid, 0.0) + float(it.get("plannedMiles", 0))
    for veh in vehicles:
        vid = veh["vehicleId"]
        fleet = veh["fleetId"]
        dc = _DUTY_CYCLE.get(fleet, {})
        expected_mi = float(dc.get("trips_per_day", 2)) * float(dc.get("miles_per_trip", 10.0))
        actual_mi = per_vehicle.get(vid, 0.0)
        assert abs(actual_mi - expected_mi) <= 1.0, (
            f"Car {vid} ({fleet}): plannedMiles {actual_mi:.1f} should be "
            f"~{expected_mi:.1f} (trips_per_day × miles_per_trip = "
            f"{dc.get('trips_per_day')} × {dc.get('miles_per_trip')}). "
            "C6: stagger moves drives, never drops them. "
            "M_dropDrive: if one drive per car is dropped, miles per car falls "
            "to half the target → assertion fails."
        )


def test_planner_dry_run_reports_peak_and_moved_drives(monkeypatch):
    """1.6 suggestion: dry-run output includes unstaggered peak and moved-drive count.

    decisions.md 2026-10-22: "the planner's dry run must report the peak and the
    moved drives before any switch."  A dry run returns a summary dict with
    'unstaggered_peak' and 'moved_drives' (or equivalent keys) without writing
    to the plan table.

    Mutations caught
    ----------------
    M_noPeak: dry-run omits peak from summary → 'unstaggered_peak' key absent →
        KeyError propagates (or AssertionError on presence check).
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)

    vehicles = [
        {
            "vehicleId": f"VH{i:04d}",
            "vin": f"VIN{i:04d}",
            "fleetId": "demo-lastmile-delivery",
            "fuelType": "electric",
            "batteryCapacityKwh": 65,
        }
        for i in range(9)   # 9 cars → unstaggered peak > 8 (new cap with reserve=1)
    ]
    locations = {
        v["vehicleId"]: {
            "locationId": "loc-lm",
            "latitude": 30.2672,
            "longitude": -97.7431,
            "timeZone": "America/Chicago",
        }
        for v in vehicles
    }

    # AttributeError here (plan_live_tier_day absent).
    result = planner.plan_live_tier_day(   # AttributeError
        vehicles,
        _PLAN_DATE,
        n_non_live_tier=_N_NON_LIVE_TIER,
        snapshot_fn=_snapshot_fn,
        duty_cycle=_DUTY_CYCLE,
        locations=locations,
        dry_run=True,                      # new parameter (task 5.3)
    )
    # A dry-run result is a dict, not a list of plan items.
    assert isinstance(result, dict), (
        "plan_live_tier_day(dry_run=True) must return a summary dict, not a list. "
        "The dry-run path is the planner's tool for operators to verify the "
        "stagger plan before committing (decisions.md 2026-10-22)."
    )
    assert "unstaggered_peak" in result, (
        "'unstaggered_peak' key missing from dry-run result. "
        "Operators need to see the peak before approving the stagger. "
        "M_noPeak: if key absent, operators cannot validate the schedule."
    )
    assert "moved_drives" in result, (
        "'moved_drives' key missing from dry-run result. "
        "Operators need to know how many drives were rescheduled."
    )
    # Unstaggered peak for 9 cars must be > cap (8) to show stagger is needed.
    assert result["unstaggered_peak"] > _EXPECTED_CAP, (
        f"unstaggered_peak should be > {_EXPECTED_CAP} for 9 cars on the same day. "
        f"Got {result.get('unstaggered_peak')!r}."
    )


# ═══════════════════════════════════════════════════════════════════════════════
# C6 — duty window (F2.2 addition)
# ═══════════════════════════════════════════════════════════════════════════════

def test_stagger_keeps_drives_inside_duty_window(monkeypatch):
    """C6 (F3.3): every staggered drive starts AND ends within its fleet's duty hours.

    Reviewer demonstration (C6 Cycle 3)
    ------------------------------------
    The F2.2 version checked all drives against a single global floor (_UTC_OPEN_MIN=12)
    rather than each fleet's own window.  Three cases it got wrong:

    1. lastmile at 00:15Z (19:15 CDT) — inside [8,20] → PASS correctly.
    2. field-service at 23:30Z (18:30 CDT, after 18:00 CDT close) → old test PASSES
       (23 ≥ 12); corrected test FAILS (18.5 > 18.0 CDT close).
    3. any drive at 12:10Z (07:10 CDT, before every window) → old test PASSES
       (12 ≥ 12); corrected test FAILS (7.17 < 8.0 CDT open).

    Also: the old check never asserted end_h, so M_lateEnd was untested.
    Also (F3.3): the "moved count" check (moved > 0) now compares against the
    natural (unstaggered) start times — see test_cap_checked_against_run_planner_output.

    Operating hours in America/Chicago (CDT = UTC−5 on 2026-10-22):
      demo-lastmile-delivery:  [8,20] CDT = 13:00–01:00Z+1 (crosses midnight UTC)
      demo-field-service:      [8,18] CDT = 13:00–23:00Z
      demo-depot-delivery:     [9,19] CDT = 14:00–00:00Z+1

    Mutations caught
    ----------------
    M_earlyStart:  drive at 03:00Z (08:00 CDT) — all three fleets open at 08:00+;
                   but 03:00Z = 22:00 CDT previous day → start_h=22 > op_close → FAILS.
                   OR: 12:10Z = 07:10 CDT → start_h=7.17 < op_open=8 → FAILS.
    M_lateEnd:     drive ending at 23:30Z for field-service (18:30 CDT) →
                   end_h=18.5 > op_close=18 → FAILS.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)

    vehicles: list[dict] = []
    locations: dict = {}
    vid_index = 0
    for fleet_id, n, lat, lon in _FLEET_GROUPS:
        for j in range(n):
            vid = f"VH{vid_index:04d}"
            vehicles.append({
                "vehicleId": vid, "vin": f"VIN{vid_index:04d}",
                "fleetId": fleet_id, "fuelType": "electric",
                "batteryCapacityKwh": 65,
            })
            locations[vid] = {
                "locationId": f"loc-g{vid_index}",
                "latitude": lat, "longitude": lon,
                "timeZone": "America/Chicago",
            }
            vid_index += 1

    # AttributeError here: plan_live_tier_day doesn't exist in task 1.6.
    items = planner.plan_live_tier_day(  # AttributeError
        vehicles,
        _PLAN_DATE,
        n_non_live_tier=_N_NON_LIVE_TIER,
        snapshot_fn=_snapshot_fn,
        duty_cycle=_DUTY_CYCLE,
        locations=locations,
    )

    drive_items = [it for it in items if it.get("kind") == "drive"]
    assert drive_items, "plan_live_tier_day must produce drive items."

    # Per-fleet timezone-aware check (F3.3 fix).
    # Convert each drive's startAt and endAt to the fleet's local timezone, then
    # assert both hours fall within the fleet's operating_hours window.
    # local_midnight-based hours handle midnight-crossing drives correctly.
    for it in drive_items:
        fleet = it.get("fleetId", "?")
        dc = _DUTY_CYCLE.get(fleet, {})
        tz = zoneinfo.ZoneInfo(dc.get("timezone", "UTC"))
        op_open, op_close = dc.get("operating_hours", [0, 24])

        start_utc = datetime.datetime.fromisoformat(it["startAt"].replace("Z", "+00:00"))
        end_utc = datetime.datetime.fromisoformat(it["endAt"].replace("Z", "+00:00"))
        start_local = start_utc.astimezone(tz)
        end_local = end_utc.astimezone(tz)

        # Hours since local midnight (handles drives that cross midnight locally).
        local_midnight = start_local.replace(hour=0, minute=0, second=0, microsecond=0)
        start_h = (start_local - local_midnight).total_seconds() / 3600.0
        end_h = (end_local - local_midnight).total_seconds() / 3600.0

        assert op_open <= start_h <= op_close, (
            f"Drive {it.get('sk')!r} (fleet {fleet}) starts at local "
            f"{start_local.strftime('%H:%M %Z')} (h={start_h:.2f}), "
            f"outside operating window [{op_open}:00–{op_close}:00]. "
            f"UTC: {it['startAt']}. "
            "C6 M_earlyStart: stagger places drive outside window → fails. "
            "Reviewer Case 3: 12:10Z = 07:10 CDT → start_h=7.17 < op_open=8."
        )
        assert op_open <= end_h <= op_close, (
            f"Drive {it.get('sk')!r} (fleet {fleet}) ends at local "
            f"{end_local.strftime('%H:%M %Z')} (h={end_h:.2f}), "
            f"outside operating window [{op_open}:00–{op_close}:00]. "
            f"UTC: {it['endAt']}. "
            "C6 M_lateEnd: stagger places drive past window close → fails. "
            "Reviewer Case 2: 23:30Z = 18:30 CDT → end_h=18.5 > field op_close=18."
        )


# ═══════════════════════════════════════════════════════════════════════════════
# W11 — missing snapshot value (F3.3 addition)
# ═══════════════════════════════════════════════════════════════════════════════

def test_missing_snapshot_value_uses_null_not_zero(monkeypatch):
    """W11 (F3.3): when snapshot_fn returns None the planner must use null, not 0.

    Reviewer Cycle 3 finding (duty-window section, W11 sub-item)
    ------------------------------------------------------------
    "a missing snapshot value (W11) is still untested."
    D2: "A missing input gives null, never 0 or 100."
    Spec rules: "Never write 0, 100, || 0 or ?? 0 as a stand-in for a missing value."

    A vehicle whose snapshot is unavailable (fleet just enrolled, no history yet)
    must not get startOdometer=0 or startSoc=0.  The drive item must carry null
    values or omit the fields, not zero-fill them.

    Mutations caught
    ----------------
    M_zeroFill: plan_live_tier_day sets startOdometer = snapshot_value or 0 →
        drive item has startOdometer with value=0 → assertion fails.
    M_100Fill:  plan_live_tier_day defaults startSoc to 100 when snapshot absent →
        drive item has startSoc.value == 100 → assertion fails.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)

    def _null_snapshot_fn(_vehicle_id: str) -> None:
        """Simulate a car with no snapshot yet (just enrolled)."""
        return None

    vehicles = [{
        "vehicleId": "VH-W11-NULL",
        "vin": "VIN-W11-NULL",
        "fleetId": "demo-lastmile-delivery",
        "fuelType": "electric",
        "batteryCapacityKwh": 65,
    }]
    locations = {
        "VH-W11-NULL": {
            "locationId": "loc-null",
            "latitude": 30.2672,
            "longitude": -97.7431,
            "timeZone": "America/Chicago",
        }
    }

    items = planner.plan_live_tier_day(   # AttributeError pre-5.3
        vehicles,
        _PLAN_DATE,
        n_non_live_tier=0,
        snapshot_fn=_null_snapshot_fn,
        duty_cycle=_DUTY_CYCLE,
        locations=locations,
    )

    drive_items = [it for it in items if it.get("kind") == "drive"]
    assert drive_items, "plan_live_tier_day must produce drive items even with null snapshot."

    for it in drive_items:
        # startOdometer: must be absent or null — never 0.
        odo = it.get("startOdometer")
        if odo is not None:
            odo_val = odo.get("value") if isinstance(odo, dict) else odo
            assert odo_val is None, (
                f"Drive item {it.get('sk')!r}: startOdometer.value = {odo_val!r} "
                "must be null (not 0) when snapshot is absent. "
                "D2: missing inputs give null, never 0. "
                "W11 M_zeroFill: defaulting to 0 violates the spec rule."
            )
        # startSoc: must be absent or null — never 0 or 100.
        soc = it.get("startSoc")
        if soc is not None:
            soc_val = soc.get("value") if isinstance(soc, dict) else soc
            assert soc_val is None, (
                f"Drive item {it.get('sk')!r}: startSoc.value = {soc_val!r} "
                "must be null (not 0 or 100) when snapshot is absent. "
                "W11 M_100Fill: defaulting to 100 violates the spec rule."
            )


# ═══════════════════════════════════════════════════════════════════════════════
# W10 — dispatcher positive control and deferred-drive accounting
# (The canonical 2-slot-reserve test — M3 mutation — is in
#  test_fwe_stagger.py::test_dispatcher_two_slot_reserve.
#  The tests here exercise W10 concerns: positive control and deferred-item status.)
# ═══════════════════════════════════════════════════════════════════════════════

def test_dispatcher_starts_when_eight_running(dispatcher_tables):
    """W10 (positive control): 8 FWE tasks running → dispatch starts the agent.

    F25.3: LIVE_TIER_RESERVE_SLOTS changed from 2 to 1.  New boundary:
    With cap = 10 − 1 − 0 = 9 (N=0 for this test, agent-only plan):
      8 running + 1 new = 9 ≤ cap → start.

    Reviewer finding (W10)
    ----------------------
    Only "9 running → defer" is tested in test_fwe_stagger.py.  "8 running → start"
    is absent, so an implementation that uses reserve=2 (the old value) would
    defer here (8+1=9 > 10−2=8) and pass the defer test while failing this one.

    Mutations caught
    ----------------
    M_alwaysDefer:    dispatch always defers → started==0, fails.
    M_reserve2:       reserve=2 → cap=8 → 8+1=9 > 8 → defer (started==0), fails.
    M_noCap:          no cap at all → deferred==0, started==1, but
                      test_dispatcher_one_slot_reserve (existing) catches this.
    """
    plan, coverage, groundings = dispatcher_tables
    vid = "VH-W10-START"
    now = datetime.datetime(2026, 10, 22, 9, 0, 0, tzinfo=_UTC)

    _add_live_interval(coverage, vid)
    _put_pending_agent(plan, vid, "2026-10-22T00:00:00Z", "2026-10-22T23:59:59Z")

    # 8 running + this agent = 9 = cap (N=0, reserve=1: 10−1−0=9).  Must start.
    summary, _ = _dispatch_extended(   # TypeError: count_fwe_tasks not accepted
        now, plan, coverage, groundings,
        count_fwe_tasks=lambda: 8,
    )
    assert summary.get("started", 0) == 1, (
        "dispatch must start the agent when 8 FWE tasks are already running "
        "(8 + 1 = 9 = CLUSTER_FWE_SLOTS − LIVE_TIER_RESERVE_SLOTS = 10−1). "
        "W10 positive control: 'always defer' or reserve=2 both fail here. "
        f"Got summary={summary}"
    )
    assert summary.get("deferred", -1) == 0, (
        f"deferred must be 0 when 8 running (cap not exceeded). Got {summary}."
    )


def test_deferred_agent_item_stays_in_plan_table(dispatcher_tables):
    """W10 (deferred status): when a drive is deferred, its plan row is retained.

    decisions.md 2026-10-22: deferred drives are "counted, never silently dropped".
    The plan table row must still exist after the dispatch run that deferred it.

    Reviewer finding (W10)
    ----------------------
    The deferred item's status is never checked in test_dispatcher_two_slot_reserve.
    A silent delete (or a status update to CANCELLED) would pass the existing test.

    Mutations caught
    ----------------
    M_silentDrop: dispatcher deletes the deferred agent row →
        plan_t.get_item() returns no Item → assertion fails.
    M_cancelDeferred: dispatcher marks deferred items FAILED/CANCELLED →
        item still present but wrong status → a tighter check (optional) would
        catch this; at minimum, item-absent check fires.
    """
    plan, coverage, groundings = dispatcher_tables
    vid = "VH-W10-DEFER"
    now = datetime.datetime(2026, 10, 22, 9, 0, 0, tzinfo=_UTC)

    _add_live_interval(coverage, vid)
    _put_pending_agent(plan, vid, "2026-10-22T00:00:00Z", "2026-10-22T23:59:59Z")

    # 9 running → starting would leave 10−10=0 free < LIVE_TIER_RESERVE_SLOTS=1.
    # F25.3: boundary moved from 8→9 (reserve changed from 2→1).
    summary, _ = _dispatch_extended(   # TypeError
        now, plan, coverage, groundings,
        count_fwe_tasks=lambda: 9,
    )
    assert summary.get("deferred", 0) == 1, (
        f"dispatcher must count the agent as deferred when 9 tasks running (F25.3: reserve=1). "
        f"Got summary={summary}"
    )

    # The plan row must still be there — not silently deleted.
    item = plan.get_item(Key={
        "planDate": _PLAN_DATE, "sk": f"{vid}#000",
    }).get("Item")
    assert item is not None, (
        "The deferred agent's plan row must remain in the plan table after "
        "dispatch (decisions.md: 'counted, never silently dropped'). "
        "W10 mutation M_silentDrop: if dispatcher deletes the row → "
        "item is None → assertion fails."
    )
    # The row must not have been put into a terminal state (FAILED / CANCELLED).
    terminal_statuses = {"FAILED", "CANCELLED", "SKIPPED", "DONE"}
    row_status = item.get("status", "PENDING")
    assert row_status not in terminal_statuses, (
        f"Deferred agent row has terminal status {row_status!r}; "
        "a deferred item stays PENDING (or gets 'DEFERRED') so the next "
        "dispatch cycle can retry it. "
        f"item={item}"
    )


def test_ecs_counter_uses_real_cluster_and_pages(dispatcher_tables):
    """W10 (ECS counter): real counter uses correct cluster, pages to completion,
    and counts non-live-tier tasks.

    Reviewer finding (W10 / Cycle 2 fix)
    -------------------------------------
    The previous test defined count_fn locally and used an invented cluster name
    'cms-{stage}-fwe-cluster'.  The real ECS cluster is '{prefix}-simulation'
    (simulation_stack.py:365: cluster_name=f"{prefix}-simulation", where
    prefix=f"cms-{stage}").  The local count_fn exercised the test's own logic,
    not the code task 5.3 will export.

    Two-page scenario (F25.3: 8+1=9 total):
    page 1 = 8 live-tier ARNs, page 2 = 1 non-live-tier Marcus ARN.
    Total = 9. With LIVE_TIER_RESERVE_SLOTS=1, running 9 would leave
    10−9=1 free < 2 isn't the check; the check is 9+1=10 > 10−1=9 → DEFER.

    Mutations caught
    ----------------
    M_wrongCluster: counter uses 'cms-{stage}-fwe-cluster' → Stubber rejects the
        unexpected cluster → botocore ClientError / assert fails.
    M_noPage:       counter ignores nextToken → misses page 2 (count=8) → dispatch
        starts (8+1=9 ≤ 9 → start) → deferred==0 → assertion fails ✓.
    M_liveOnly:     counter skips non-live-tier task → count=8 → same as M_noPage ✓.
    """
    plan, coverage, groundings = dispatcher_tables
    vid = "VH-W10-ECS"
    now = datetime.datetime(2026, 10, 22, 9, 0, 0, tzinfo=_UTC)

    _add_live_interval(coverage, vid)
    _put_pending_agent(plan, vid, "2026-10-22T00:00:00Z", "2026-10-22T23:59:59Z")

    stage = "test"
    # Real cluster name (simulation_stack.py:365):
    # cluster_name = f"{prefix}-simulation" where prefix = f"cms-{stage}"
    real_cluster = f"cms-{stage}-simulation"
    real_family  = f"cms-{stage}-fwe-agent"

    # Page 1: 8 live-tier agents.
    # Page 2: 1 non-live-tier agent (Marcus's all-day demo-city-public agent).
    # Total = 9. Dispatch must DEFER (starting = 10 > 10−1=9).
    # F25.3: count moved from 8→9 (reserve changed from 2→1).
    # M_noPage: misses page 2 → count=8 → 8+1=9 ≤ 9 → start, not defer ✓.
    # M_liveOnly: skips Marcus → count=8 → same → start, not defer ✓.
    arns_p1 = [f"arn:aws:ecs:us-east-1:123:task/live{i:03d}" for i in range(8)]
    arns_p2 = ["arn:aws:ecs:us-east-1:123:task/nonlive-marcus"]

    ecs_client = boto3.client("ecs", region_name="us-east-1")
    stubber = Stubber(ecs_client)
    stubber.add_response(
        "list_tasks",
        {"taskArns": arns_p1, "nextToken": "tok2",
         "ResponseMetadata": {"RequestId": "r1"}},
        {"cluster": real_cluster, "family": real_family, "desiredStatus": "RUNNING"},
    )
    stubber.add_response(
        "list_tasks",
        {"taskArns": arns_p2, "ResponseMetadata": {"RequestId": "r2"}},
        {"cluster": real_cluster, "family": real_family,
         "desiredStatus": "RUNNING", "nextToken": "tok2"},
    )
    stubber.activate()

    # Task 5.3 exports dispatcher.make_count_fwe_tasks(stage, ecs_client) → callable.
    # AttributeError raised here pre-5.3.
    count_fn = dispatcher.make_count_fwe_tasks(stage, ecs_client)  # AttributeError pre-5.3

    try:
        # 9 running cluster-wide (8 live + 1 Marcus) → starting = 10 > 9 → defer.
        # F25.3: count moved from 8→9 (reserve=1, not 2).
        summary, _ = _dispatch_extended(   # TypeError pre-5.3 (count_fwe_tasks absent)
            now, plan, coverage, groundings,
            count_fwe_tasks=count_fn,
        )
        assert summary.get("deferred", 0) == 1, (
            "With 9 tasks running cluster-wide (8 live-tier + 1 non-live-tier Marcus), "
            "dispatch must defer the agent (9+1=10 > 10−1=9, reserve=1). "
            "W10 M_noPage / M_liveOnly: if non-live-tier task is missed, count=8 → "
            "dispatch starts (8+1=9 ≤ 9 → start) → deferred==0 → assertion fails. "
            f"Got summary={summary}"
        )
        assert summary.get("started", -1) == 0, (
            f"started must be 0 when cap exceeded. Got {summary}"
        )
    finally:
        stubber.deactivate()

    # Both pages must have been fetched (paging was followed).
    # If stubber still has pending responses, make_count_fwe_tasks didn't page.
    try:
        stubber.assert_no_pending_responses()
    except Exception as exc:
        raise AssertionError(
            "make_count_fwe_tasks must page to completion (both ECS pages fetched). "
            "W10 M_noPage: if nextToken is ignored, page 2 is never fetched, "
            "pending responses remain → assertion fails. "
            f"Stubber error: {exc}"
        ) from exc


# ═══════════════════════════════════════════════════════════════════════════════
# W11 — snapshot shape and simulations-row write
# ═══════════════════════════════════════════════════════════════════════════════

def test_snapshot_tread_included_in_drive_items(monkeypatch):
    """W11 (tread): drive items must include tread-per-position from the snapshot.

    D4 lists odometer, charge *and* tread as snapshot start values for each
    drive.  The existing test_snapshot_values_in_drive_items (test_fwe_stagger.py)
    checks startOdometerMi and startSocPct but not tread.

    Mutations caught
    ----------------
    M_noTread: plan_live_tier_day omits startTread from drive items →
        key absent → AssertionError.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)
    vehicles = [
        {
            "vehicleId": "VH-W11-TREAD",
            "vin": "VIN-W11-TREAD",
            "fleetId": "demo-lastmile-delivery",
            "fuelType": "electric",
            "batteryCapacityKwh": 65,
        }
    ]
    locations = {
        "VH-W11-TREAD": {
            "locationId": "loc-w11",
            "latitude": 30.2672,
            "longitude": -97.7431,
            "timeZone": "America/Chicago",
        }
    }

    items = planner.plan_live_tier_day(   # AttributeError
        vehicles,
        _PLAN_DATE,
        n_non_live_tier=0,
        snapshot_fn=_snapshot_fn,
        duty_cycle=_DUTY_CYCLE,
        locations=locations,
    )
    drive_items = [it for it in items if it.get("kind") == "drive"]
    assert drive_items, "plan_live_tier_day must produce drive items."
    expected_snap = _snapshot_fn("VH-W11-TREAD")

    for it in drive_items:
        assert "startTread" in it, (
            f"Drive item {it.get('sk')!r} missing 'startTread'. "
            "D4: tread per position must come from the snapshot so wear "
            "is tracked across planned drives. "
            "W11 mutation M_noTread: omit startTread → key absent → fails."
        )
        for pos in ("FL", "FR", "RL", "RR"):
            assert pos in it["startTread"], (
                f"Drive item startTread missing position '{pos}'. "
                f"Expected all four positions: FL FR RL RR."
            )
            # Each position is {value, asOf, basis} shape (W11).
            snap_pos = expected_snap["startTread"][pos]
            drive_pos = it["startTread"][pos]
            assert "value" in drive_pos, (
                f"startTread[{pos!r}] must use {{value, asOf, basis}} shape. "
                "W11: snapshot shape must match derive's contract."
            )
            assert abs(float(drive_pos["value"]) - float(snap_pos["value"])) < 0.1, (
                f"startTread[{pos!r}].value = {drive_pos.get('value')!r} != "
                f"snapshot {snap_pos['value']!r}. "
                "Tread must come from snapshot_fn, not a hardcoded value."
            )


def test_snapshot_shape_uses_value_asof_basis(monkeypatch):
    """W11 (snapshot shape): drive items use {value, asOf, basis} for each start field.

    The existing test (test_fwe_stagger.py test_snapshot_values_in_drive_items)
    checks the flat startOdometerMi / startSocPct shape, which doesn't match
    derive's {value, asOf, basis} contract (spec § D3, test_derive.py).

    The correct shape example::

        startOdometer: {value: 32541.0, asOf: "2026-10-22", basis: "cms-storage"}
        startSoc:      {value: 72.3,    asOf: "2026-10-22", basis: "fwe-telemetry"}
        startTread:    {FL: {value: 8.5, asOf: ..., basis: ...}, ...}

    Mutations caught
    ----------------
    M_flatShape: plan_live_tier_day uses startOdometerMi (flat) →
        "value" key absent in startOdometer field → AssertionError.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)
    vehicles = [{
        "vehicleId": "VH-W11-SHAPE",
        "vin": "VIN-W11-SHAPE",
        "fleetId": "demo-lastmile-delivery",
        "fuelType": "electric",
        "batteryCapacityKwh": 65,
    }]
    locations = {
        "VH-W11-SHAPE": {
            "locationId": "loc-sh",
            "latitude": 30.2672,
            "longitude": -97.7431,
            "timeZone": "America/Chicago",
        }
    }

    items = planner.plan_live_tier_day(   # AttributeError
        vehicles,
        _PLAN_DATE,
        n_non_live_tier=0,
        snapshot_fn=_snapshot_fn,
        duty_cycle=_DUTY_CYCLE,
        locations=locations,
    )
    drive_items = [it for it in items if it.get("kind") == "drive"]
    assert drive_items, "Need at least one drive item."
    for it in drive_items:
        # Odometer: must use {value, asOf, basis}, not flat startOdometerMi.
        odometer = it.get("startOdometer")
        assert odometer is not None, (
            f"Drive item {it.get('sk')!r}: 'startOdometer' absent. "
            "W11 M_flatShape: flat 'startOdometerMi' key should be 'startOdometer' "
            "with {value, asOf, basis} sub-keys."
        )
        for sub in ("value", "asOf", "basis"):
            assert sub in odometer, (
                f"startOdometer missing '{sub}'. "
                f"Expected shape: {{value: float, asOf: date, basis: str}}. "
                "W11: snapshot shape must match derive's contract."
            )

        # SoC: must use {value, asOf, basis}, not flat startSocPct.
        soc = it.get("startSoc")
        assert soc is not None, (
            f"Drive item {it.get('sk')!r}: 'startSoc' absent. "
            "W11 M_flatShape: flat 'startSocPct' → 'startSoc' + sub-keys."
        )
        for sub in ("value", "asOf", "basis"):
            assert sub in soc, f"startSoc missing '{sub}'."


def test_agent_start_writes_simulations_row(dispatcher_tables):
    """W11 (simulations row): starting an agent writes a row with agentTaskArn.

    Spec Accept (task 1.6) and D8 item 2: "each agent start writes a simulations
    row with agentTaskArn".  The existing dispatcher writes taskArn to the plan
    item via finish(), but no simulations-table write is made.

    Task 5.3 must add a write_agent_session callback (analogous to
    write_depot_session for depot_session items).

    Mutations caught
    ----------------
    M_noAgentRow: task 5.3 starts the agent but omits the write_agent_session call →
        written_sessions remains empty → assertion fails.
    """
    plan, coverage, groundings = dispatcher_tables
    vid = "VH-W11-ARN"
    now = datetime.datetime(2026, 10, 22, 9, 0, 0, tzinfo=_UTC)

    _add_live_interval(coverage, vid)
    _put_pending_agent(plan, vid, "2026-10-22T00:00:00Z", "2026-10-22T23:59:59Z")

    written_sessions: list[dict] = []

    def write_agent_session(item: dict) -> dict:
        written_sessions.append(dict(item))
        return {"ok": True, "sessionId": "agt-ses-001"}

    emitted: list[str] = []
    recorder = _Recorder()

    # TypeError: write_agent_session is the new parameter (task 5.3).
    summary = dispatcher.dispatch(
        now,
        plan_table=plan,
        coverage_table=coverage,
        groundings_table=groundings,
        starter=recorder,
        write_depot_session=lambda _: {"ok": True, "sessionId": "ses-x"},
        write_agent_session=write_agent_session,   # NEW: task 5.3
        stage="test",
        count_fwe_tasks=lambda: 0,                 # 0 running → always start
        emit=emitted.append,
    )

    assert summary.get("started", 0) == 1, (
        f"dispatcher must start the agent (0 running, cap not exceeded). "
        f"Got summary={summary}"
    )
    assert len(written_sessions) == 1, (
        "write_agent_session must be called exactly once when an agent starts. "
        "W11 mutation M_noAgentRow: if write_agent_session not called → "
        "written_sessions is empty → assertion fails."
    )
    assert "agentTaskArn" in written_sessions[0], (
        f"write_agent_session session dict missing 'agentTaskArn'. "
        f"Got keys: {list(written_sessions[0].keys())}. "
        "The session row must carry the ECS task ARN for the FWE agent "
        "so operators can correlate the live-tier run with its ECS task."
    )


# ═══════════════════════════════════════════════════════════════════════════════
# 1.6 suggestions
# ═══════════════════════════════════════════════════════════════════════════════

def test_live_tier_cap_floored_at_zero():
    """live_tier_cap(N) returns 0, not negative, when N ≥ 9 (F25.3: reserve=1).

    F25.3 changed LIVE_TIER_RESERVE_SLOTS from 2 to 1.  Now:
      live_tier_cap(N) = max(0, 10 − 1 − N) = max(0, 9 − N).

    With N=9 (9 non-live-tier agents):
        10 − 1 − 9 = 0  → cap is 0, no live-tier agent can start.
    With N=10:
        10 − 1 − 10 = −1  → must be clamped to 0.

    Mutations caught
    ----------------
    M_negCap: live_tier_cap returns −1 for N=10 → dispatcher compares running ≥ −1
        (always true) → cap treated as exceeded always.
        The floor ensures this edge is explicit.
    """
    # Direct attribute access raises AttributeError pre-5.3 (no getattr sentinel).
    cap9 = planner.live_tier_cap(n_non_live_tier=9)   # AttributeError pre-5.3

    assert cap9 == 0, (
        "live_tier_cap(9) must be max(0, 10−1−9) = 0 (F25.3: reserve=1). "
        f"Got {cap9}."
    )
    cap10 = planner.live_tier_cap(n_non_live_tier=10)
    assert cap10 == 0, (
        "live_tier_cap(10) must be 0 (floored), not −1. "
        "M_negCap: if cap = −1, a > check would behave unexpectedly."
    )
    assert planner.live_tier_cap(n_non_live_tier=1) == _EXPECTED_CAP, (
        f"live_tier_cap(1) must still be {_EXPECTED_CAP} (10−1−1=8, F25.3). "
        "Floor must not affect normal values."
    )
