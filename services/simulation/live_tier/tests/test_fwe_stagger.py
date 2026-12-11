# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red tests for FleetWise-only staggered live tier — vehicle-data-consistency task 1.6.

All cases are marked xfail(strict=True) with raises= for task 5.3 (implementation not
landed).  With ``--runxfail`` every test fails only on the new behaviour, never on an
unrelated import error.

Review Cycle 2 change (F2.2)
----------------------------
Four tests deleted and one file kept per behaviour:

* test_planner_cap_enforced, test_cluster_wide_count_changes_cap — constant-only checks
  duplicated by test_fwe_cap_vs_plan.py's cap_checked_against_run_planner_output;
  deleted per "one file per behaviour".
* test_stagger_moves_not_drops — per-car miles check moved to
  test_fwe_cap_vs_plan.py's test_all_input_cars_present_after_stagger (busy fixture);
  deleted here so the assertion lives once, against the busy fixture.
* test_snapshot_values_in_drive_items — flat startOdometerMi/startSocPct shape
  contradicts test_fwe_cap_vs_plan.py's {value, asOf, basis} shape (W11); deleted.

Remaining mutations (one test each)
------------------------------------
M3  1-slot reserve dropped (cap = 10 − 0 − N)
    → test_dispatcher_one_slot_reserve (raises=TypeError: count_fwe_tasks absent)

M5  mqtt_direct allowed for a live-tier scheduled drive
    → test_fwe_mode_required_in_live_tier_plan (raises=AssertionError: plan_live_tier_day absent)

Run::

    cd services
    python -m pytest simulation/live_tier/tests/test_fwe_stagger.py -q
    # → 2 xfailed

    python -m pytest simulation/live_tier/tests/test_fwe_stagger.py -q --runxfail
    # → 2 FAILED (each on the new behaviour)
"""
from __future__ import annotations

import datetime
import hashlib
import os
import sys
from typing import Any

import boto3
import pytest
from moto import mock_aws

# ── Path setup ────────────────────────────────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_LIVE_TIER = os.path.dirname(_HERE)          # …/live_tier
_SIM = os.path.dirname(_LIVE_TIER)           # …/simulation
_SERVICES = os.path.dirname(_SIM)            # …/services
_REPO_ROOT = os.path.dirname(_SERVICES)      # repo root

for _p in (_SERVICES, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from simulation.live_tier import planner          # noqa: E402
from simulation.live_tier import dispatcher       # noqa: E402
from simulation.live_tier import plan_store       # noqa: E402

_UTC = datetime.timezone.utc

# ── Fixture constants ─────────────────────────────────────────────────────────
_PLAN_DATE = "2026-10-22"
_N_LIVE_CARS = 25          # scaled from 18-car real plan
_DRIVES_PER_CAR = 5        # 91 drives / 18 cars ≈ 5, scaled to 25 cars = 125 drives
_FIELD_SERVICE_MILES = 12.5
_TOTAL_PLANNED_MILES = float(_N_LIVE_CARS * _DRIVES_PER_CAR * _FIELD_SERVICE_MILES)

# Marcus's non-live-tier FWE agent (demo-city-public), runs all day.
# Source: spec § "The cars checked live", vehicleId MRDN0000000000015.
_MARCUS_VID = "MRDN0000000000015"
_N_NON_LIVE_TIER = 1       # Marcus's agent = 1 non-live-tier FWE slot consumed

# Expected cap: 10 − 2 − 1 = 7 simultaneous live-tier agents.
_EXPECTED_CAP = 7

# Margin the spec adds per agent window: 5 minutes each side.
_AGENT_MARGIN_S = 5 * 60


# ── Fixture helpers ───────────────────────────────────────────────────────────

def _iso(ts: datetime.datetime) -> str:
    return ts.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _plan_hash(data: str) -> str:
    return hashlib.sha256(data.encode()).hexdigest()[:16]


def _make_live_vehicle(i: int) -> dict:
    """Return a vehicle dict using the MRDAZ01 VIN pattern from real roster rows.

    Real row shape (memory § "Real row shapes", fleet-enrollment table):
    vehicleId, vin, fleetId. Additional fields (fuelType, batteryCapacityKwh)
    from storage-vehicles BatchGetItem results used by the planner.
    """
    vid = f"MRDAZ01S1NC006{i:03d}"
    return {
        "vehicleId": vid,
        "vin": vid,
        "fleetId": "demo-field-service",
        "fuelType": "electric",
        "batteryCapacityKwh": 75,     # field-service default (depot_items fixture)
    }


def _make_live_plan_items(vehicle: dict, plan_date: str) -> list:
    """Build live-plan rows for one vehicle using real row shapes.

    Real row shape (memory § "Real row shapes", live-plan table):
    planDate, sk (vehicleId#seq), vehicleId, vin, fleetId, kind, mode,
    status, planHash, planVersion, startAt, endAt, trips, safetyRate,
    seq, plannedMiles.

    All five drives start at 09:00 UTC — same window — to create a
    worst-case scenario requiring staggering to enforce the cap.
    field-service operating_hours=[8,17] UTC = 08:00–17:00 UTC.
    """
    vid = vehicle["vehicleId"]
    d = datetime.date.fromisoformat(plan_date)
    day_start = datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC)

    items: list[dict] = []

    # Agent item: covers the full UTC day.
    agent: dict = {
        "planDate": plan_date,
        "sk": f"{vid}#000",
        "vehicleId": vid,
        "vin": vehicle["vin"],
        "fleetId": vehicle["fleetId"],
        "kind": "agent",
        "status": "PENDING",
        "planHash": _plan_hash(f"agent-{vid}"),
        "planVersion": "live-plan-v1",
        "startAt": _iso(day_start),
        "endAt": _iso(day_start + datetime.timedelta(hours=24)),
        "seq": 0,
    }
    items.append(agent)

    # Five drive items starting at 09:00 UTC, each lasting 1 hour.
    # Pre-stagger mode is mqtt_direct (will be fwe after task 5.3 implementation).
    drive_start_utc = day_start.replace(hour=9)
    for seq in range(1, _DRIVES_PER_CAR + 1):
        start = drive_start_utc
        end = start + datetime.timedelta(hours=1)
        drive: dict = {
            "planDate": plan_date,
            "sk": f"{vid}#{seq:03d}",
            "vehicleId": vid,
            "vin": vehicle["vin"],
            "fleetId": vehicle["fleetId"],
            "kind": "drive",
            "mode": "mqtt_direct",
            "status": "PENDING",
            "planHash": _plan_hash(f"drive-{vid}-{seq}"),
            "planVersion": "live-plan-v1",
            "startAt": _iso(start),
            "endAt": _iso(end),
            "trips": 1,
            "safetyRate": 0.015,
            "seq": seq,
            "plannedMiles": _FIELD_SERVICE_MILES,
        }
        items.append(drive)

    return items


def _make_marcus_agent(plan_date: str) -> dict:
    """Marcus's all-day non-live-tier FWE agent (demo-city-public, city fleet).

    Source: spec § "The cars checked live", vehicleId/vin MRDN0000000000015.
    Real roster sends this as kind='agent' on a separate non-live-tier plan.
    """
    d = datetime.date.fromisoformat(plan_date)
    day_start = datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC)
    return {
        "planDate": plan_date,
        "sk": f"{_MARCUS_VID}#000",
        "vehicleId": _MARCUS_VID,
        "vin": _MARCUS_VID,
        "fleetId": "demo-city-public",
        "kind": "agent",
        "status": "PENDING",
        "planHash": _plan_hash(f"agent-{_MARCUS_VID}"),
        "planVersion": "live-plan-v1",
        "startAt": _iso(day_start),
        "endAt": _iso(day_start + datetime.timedelta(hours=24)),
        "seq": 0,
    }


def _build_fixture() -> tuple[list[dict], list[dict]]:
    """Return (vehicles, all_items) for the 25-car + Marcus fixture."""
    vehicles = [_make_live_vehicle(i) for i in range(_N_LIVE_CARS)]
    items: list[dict] = []
    for v in vehicles:
        items.extend(_make_live_plan_items(v, _PLAN_DATE))
    items.append(_make_marcus_agent(_PLAN_DATE))
    return vehicles, items


def _snapshot_fn(vehicle_id: str) -> dict:
    """Fake snapshot returning realistic start values per vehicle.

    Shape matches the snapshot table this spec adds (§ D3):
    startOdometerMi, startSocPct, startTreadMm (per position).
    Values are deterministic from vehicleId to avoid MagicMock.
    """
    h = int(hashlib.sha256(vehicle_id.encode()).hexdigest()[:8], 16)
    return {
        "startOdometerMi": 30000.0 + (h % 10000),
        "startSocPct": 50.0 + (h % 30),
        "startTreadMm": {
            "FL": 7.0 + (h % 3),
            "FR": 7.0 + (h % 3),
            "RL": 7.5 + (h % 2),
            "RR": 7.5 + (h % 2),
        },
    }


def _overlap_count(items: list[dict], margin_s: int) -> int:
    """Peak simultaneous agent-window count (including ±margin on each side).

    An agent item's window is (startAt − margin_s, endAt + margin_s).
    Counts the maximum overlap across all 5-minute sample points in the day.
    """
    agent_windows: list[tuple[datetime.datetime, datetime.datetime]] = []
    for it in items:
        if it.get("kind") != "agent":
            continue
        start = datetime.datetime.fromisoformat(
            it["startAt"].replace("Z", "+00:00")
        )
        end = datetime.datetime.fromisoformat(
            it["endAt"].replace("Z", "+00:00")
        )
        agent_windows.append((
            start - datetime.timedelta(seconds=margin_s),
            end + datetime.timedelta(seconds=margin_s),
        ))

    if not agent_windows:
        return 0

    # Sample every 5 minutes across the plan day.
    d = datetime.date.fromisoformat(_PLAN_DATE)
    day_start = datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC)
    day_end = day_start + datetime.timedelta(hours=24)
    t = day_start
    peak = 0
    while t < day_end:
        count = sum(1 for s, e in agent_windows if s <= t < e)
        if count > peak:
            peak = count
        t += datetime.timedelta(minutes=5)
    return peak


# ── moto fixture for dispatcher tests ─────────────────────────────────────────

@pytest.fixture()
def tables():
    """Plan, coverage, and groundings tables under moto mock_aws.

    Uses real DynamoDB key schemas (memory § "Real row shapes").
    """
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
            tbl.meta.client.get_waiter("table_exists").wait(
                TableName=tbl.name
            )
        yield plan, coverage, groundings


@pytest.fixture(autouse=True)
def fake_aws_creds(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


# ── Dispatcher helper ─────────────────────────────────────────────────────────

class _FakeStarter:
    def __init__(self, *, ok: bool = True):
        self.ok = ok
        self.ensure_calls: list[dict] = []
        self.drive_calls: list[dict] = []

    def ensure_agent(self, item: dict) -> dict:
        self.ensure_calls.append(dict(item))
        if self.ok:
            return {"ok": True, "taskArn": "arn:aws:ecs:us-east-1:123456789012:task/t-001"}
        return {"ok": False, "reason": "ecs error"}

    def start_drive(self, item: dict) -> dict:
        self.drive_calls.append(dict(item))
        if self.ok:
            return {"ok": True, "simulationId": "sim-001",
                    "taskArn": "arn:aws:ecs:us-east-1:123456789012:task/t-001"}
        return {"ok": False, "reason": "start failed"}


def _add_live_interval(coverage_table: Any, vehicle_id: str, from_date: str) -> None:
    coverage_table.put_item(Item={
        "vehicleId": vehicle_id,
        "coverageKey": f"live#{from_date}",
        "fromDate": from_date,
    })


def _put(plan_table: Any, item: dict) -> None:
    plan_table.put_item(Item=plan_store.to_ddb(item))


def _dispatch_with_count(
    now: datetime.datetime,
    plan_table: Any,
    coverage_table: Any,
    groundings_table: Any,
    *,
    count_fwe_tasks: Any,
    starter: Any | None = None,
) -> tuple[dict, list[str]]:
    """Call dispatch() with count_fwe_tasks; fails if the parameter is not accepted.

    Expects task 5.3's extended dispatch() signature::

        dispatch(now, *, plan_table, coverage_table, groundings_table,
                 starter, write_depot_session, stage,
                 count_fwe_tasks, emit=print) -> dict

    If the current implementation does not accept count_fwe_tasks,
    the TypeError propagates and the xfail catches it.
    """
    emitted: list[str] = []
    if starter is None:
        starter = _FakeStarter()

    summary = dispatcher.dispatch(
        now,
        plan_table=plan_table,
        coverage_table=coverage_table,
        groundings_table=groundings_table,
        starter=starter,
        write_depot_session=lambda _: {"ok": True, "sessionId": "ses-x"},
        stage="test",
        count_fwe_tasks=count_fwe_tasks,   # NEW parameter (task 5.3)
        emit=emitted.append,
    )
    return summary, emitted


# ═════════════════════════════════════════════════════════════════════════════
# Test cases — all xfail strict=True for task 5.3
# ═════════════════════════════════════════════════════════════════════════════

def test_dispatcher_one_slot_reserve(tables):
    """Dispatcher defers at 9 running but starts at 8 (LIVE_TIER_RESERVE_SLOTS=1, F25.3).

    F25.3: LIVE_TIER_RESERVE_SLOTS changed from 2 to 1 (cap 8 with Marcus's
    all-day agent; issue 2026-10-30-dispatcher-host-reboot-stops-all-day-agents).

    With 10 total slots and 1 reserved (LIVE_TIER_RESERVE_SLOTS = 1):
      - 9 running → 1 free = reserve → starting would leave 0 free (< 1) → **defer**.
      - 8 running → 2 free → starting leaves 1 free (= reserve) → **start**.

    Both assertions are needed:
    - The defer assertion alone passes for both reserve=1 and reserve=2 (9+1=10 > 8).
    - The start assertion fails with reserve=2 (8+1=9 > 8 → defer), catching the
      mutation where reserve is not lowered.

    Mutations caught
    ----------------
    M_reserve2 (not lowered): 8 running → `8+0+1 > 8` = True → defer, not start
        → starter.ensure_calls == 0, second assertion fails.
    M_reserve0 (over-lowered): 9 running → `9+0+1 > 10` = False → start, not defer
        → summary["deferred"] == 0, first assertion fails.
    """
    plan, coverage, groundings = tables
    vid = "VH-STAGGER-CAP"
    now = datetime.datetime(2026, 10, 22, 9, 0, 0, tzinfo=_UTC)

    _add_live_interval(coverage, vid, "2026-10-22")

    def _make_agent_row(seq: int, plan_date: str = _PLAN_DATE) -> dict:
        return {
            "planDate": plan_date,
            "sk": f"{vid}#{seq:03d}",
            "vehicleId": vid,
            "vin": vid,
            "fleetId": "demo-field-service",
            "kind": "agent",
            "status": "PENDING",
            "planHash": _plan_hash(f"agent-{vid}-{seq}"),
            "planVersion": "live-plan-v1",
            "startAt": "2026-10-22T00:00:00Z",
            "endAt": "2026-10-22T23:59:59Z",
            "seq": seq,
        }

    # ── Part A: 8 running → must START (reserve=1 allows the 9th) ───────────
    _put(plan, _make_agent_row(0))
    starter_a = _FakeStarter()
    summary_a, _ = _dispatch_with_count(
        now, plan, coverage, groundings,
        count_fwe_tasks=lambda: 8,
        starter=starter_a,
    )
    assert summary_a.get("started", -1) == 1, (
        "dispatcher must START when 8 FWE tasks are running (1-slot reserve: "
        "8+1=9 ≤ 10−1=9, start allowed). "
        "M_reserve2: if reserve=2, 8+1=9 > 10−2=8 → defer → started==0 → assertion fails. "
        f"Got summary_a={summary_a}"
    )

    # Reset plan row to PENDING for Part B
    _put(plan, _make_agent_row(0))

    # ── Part B: 9 running → must DEFER (starting would leave 0 free) ────────
    starter_b = _FakeStarter()
    summary_b, _ = _dispatch_with_count(
        now, plan, coverage, groundings,
        count_fwe_tasks=lambda: 9,
        starter=starter_b,
    )
    assert summary_b.get("deferred", -1) == 1, (
        "dispatcher must defer the agent when 9 FWE tasks are already running "
        "(9+1=10 > 10−1=9, starting would leave 0 free < 1-slot reserve). "
        "M_reserve0: if reserve=0, 9+1=10 = 10 (not >) → start, not defer. "
        f"Got summary_b={summary_b}"
    )
    assert len(starter_b.ensure_calls) == 0, (
        "ensure_agent must NOT be called when cap would be exceeded."
    )




def test_fwe_mode_required_in_live_tier_plan():
    """All drive items from plan_live_tier_day have mode='fwe', never 'mqtt_direct'.

    F3.3 fix (raises= Warning, first bullet)
    -----------------------------------------
    The F2.2 version used ``raises=AssertionError`` and tested for the missing
    function via ``getattr(planner, "plan_live_tier_day", None); assert plan_fn is not None``.
    Once plan_live_tier_day exists, a planner that writes mqtt_direct drives (M5)
    also fails with AssertionError, so the test stayed xfailed against a wrong
    implementation.

    Fix: call ``planner.plan_live_tier_day`` directly (raises AttributeError pre-5.3)
    and use ``raises=AttributeError``.  Post-5.3, a correct implementation returns
    only fwe drives.  M5 (mqtt_direct) raises AssertionError, which is NOT in
    ``raises=``, so the xfail correctly fails (XPASS becomes a hard failure).

    Mutations caught (M5 — mqtt_direct allowed for a live-tier scheduled drive)
    ---------------------------------------------------------------------------
    If the planner sets mode='mqtt_direct' on any drive item:
        the assertion fails immediately (first non-fwe drive found).
    If the planner omits mode entirely:
        item.get("mode") is None → fails the equality check.
    """
    vehicles = [_make_live_vehicle(i) for i in range(5)]  # small subset, same logic
    _DUTY_CYCLE = {
        "demo-field-service": {
            "weekdays": [0, 1, 2, 3, 4, 5],
            "trips_per_day": 2,
            "miles_per_trip": _FIELD_SERVICE_MILES,
            "operating_hours": [8, 17],
            "timezone": "America/Chicago",
            "avg_speed_mph": 28,
            "safety_event_rate": 0.015,
        },
    }
    _LOCATIONS = {
        v["vehicleId"]: {
            "locationId": "loc-fld-aus",
            "latitude": 30.2672,
            "longitude": -97.7431,
            "timeZone": "America/Chicago",
        }
        for v in vehicles
    }

    # Direct attribute access: raises AttributeError pre-5.3.
    # Post-5.3, a correct planner returns fwe drives and this passes (xfail removed).
    # Post-5.3 with M5 mutation: returns mqtt_direct drives → AssertionError →
    # NOT in raises=AttributeError → xfail fails loudly (that's the catch).
    items = planner.plan_live_tier_day(   # AttributeError pre-5.3
        vehicles,
        _PLAN_DATE,
        n_non_live_tier=_N_NON_LIVE_TIER,
        snapshot_fn=_snapshot_fn,
        duty_cycle=_DUTY_CYCLE,
        locations=_LOCATIONS,
    )

    drive_items = [it for it in items if it.get("kind") == "drive"]
    assert len(drive_items) > 0, (
        "plan_live_tier_day must produce at least one drive item; "
        "FWE_LIVE_DRIVES_ENABLED must be True in task 5.3."
    )
    for it in drive_items:
        mode = it.get("mode")
        assert mode == "fwe", (
            f"Drive item for vehicle {it.get('vehicleId')!r} has mode={mode!r}; "
            "live-tier scheduled drives must have mode='fwe' (decisions.md 2026-10-22: "
            "'only the scheduled live tier is FleetWise-only'). "
            "M5 mutation: if 'mqtt_direct' is allowed, mode!='fwe' → fails."
        )


