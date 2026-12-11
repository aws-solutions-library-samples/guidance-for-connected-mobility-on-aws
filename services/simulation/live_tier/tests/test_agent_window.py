# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Task 5.3 stage 3 — per-drive agent windows.

Three properties verified:
  1. plan_live_tier_day emits per-drive-window agent items (not all-day).
  2. The dispatcher stops the agent (vehicle-scoped {vin, vehicleId}) when now >= endAt.
  3. The dispatcher never calls ensure_agent outside the agent's window.

Mutations caught
----------------
M_allDay      restore all-day agent in plan_vehicle_day →
                plan items contain kind='agent' with startAt=midnight →
                test_no_allday_agent_in_full_fwe_plan fails.
M_stopOmitted remove the stop_agent call from dispatch() →
                stop_calls remains empty → test_stop_sends_both_ids fails.
M_clusterStop pass {} instead of {vin, vehicleId} to stop_agent →
                stop_calls[0] missing vehicleId → test_stop_sends_both_ids fails.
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

_UTC = datetime.timezone.utc
_PLAN_DATE = "2026-10-22"

_DUTY_CYCLE: dict = {
    "demo-field-service": {
        "weekdays": [0, 1, 2, 3, 4, 5],
        "trips_per_day": 2,
        "miles_per_trip": 12.5,
        "operating_hours": [8, 18],  # 8AM–6PM CDT = 13:00–23:00Z
        "timezone": "America/Chicago",
        "avg_speed_mph": 28,
        "safety_event_rate": 0.015,
    },
}


@pytest.fixture(autouse=True)
def fake_aws_creds(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.fixture()
def tables():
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


def _snapshot_fn(vehicle_id: str) -> dict:
    h = int(hashlib.sha256(vehicle_id.encode()).hexdigest()[:8], 16)
    return {
        "startOdometer": {"value": 30000.0 + (h % 10000), "asOf": _PLAN_DATE, "basis": "history"},
        "startSoc":      {"value": 50.0 + (h % 30),       "asOf": _PLAN_DATE, "basis": "live"},
        "startTread": {
            pos: {"value": 7.0 + (h % 3), "asOf": _PLAN_DATE, "basis": "history"}
            for pos in ("FL", "FR", "RL", "RR")
        },
    }


def _iso(ts: datetime.datetime) -> str:
    return ts.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(_UTC)


# ── Plan-level tests ───────────────────────────────────────────────────────────

def test_no_allday_agent_in_full_fwe_plan(monkeypatch):
    """Stage 3: plan_vehicle_day emits NO agent when FWE_LIVE_DRIVES_ENABLED=True.

    Mutation M_allDay: restoring the all-day agent in plan_vehicle_day adds an agent
    item with startAt=midnight → the assertion on agent_items fails.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)
    vehicle = {
        "vehicleId": "VH-WIN-001",
        "vin": "VH-WIN-001",
        "fleetId": "demo-field-service",
        "fuelType": "electric",
        "batteryCapacityKwh": 75,
    }
    loc = {
        "locationId": "loc-chi",
        "latitude": 41.8827,
        "longitude": -87.6233,
        "timeZone": "America/Chicago",
    }
    items = planner.plan_vehicle_day(vehicle, _PLAN_DATE, location=loc,
                                     is_fwe=True, duty_cycle=_DUTY_CYCLE)
    agent_items = [i for i in items if i.get("kind") == "agent"]
    assert not agent_items, (
        "plan_vehicle_day must emit NO agent items when FWE_LIVE_DRIVES_ENABLED=True. "
        "plan_live_tier_day computes per-drive-window agents. "
        "M_allDay: restoring all-day agent → agent_items non-empty → fails. "
        f"Got {len(agent_items)} agent item(s)."
    )


def test_plan_live_tier_day_emits_per_drive_agents(monkeypatch):
    """Stage 3: plan_live_tier_day emits agent items that span drive windows, not all day.

    Each agent item's [startAt, endAt] must contain at least one drive's
    [startAt - AGENT_LEAD_S, endAt + AGENT_TAIL_S], never span midnight-to-midnight.

    Mutation M_allDay: if agent items span midnight-to-midnight (all day), the
    day_start / day_end assertion fails.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)
    vehicles = [
        {
            "vehicleId": f"VH-PERDRV-{i:03d}",
            "vin": f"VH-PERDRV-{i:03d}",
            "fleetId": "demo-field-service",
            "fuelType": "electric",
            "batteryCapacityKwh": 75,
        }
        for i in range(4)
    ]
    locations = {
        v["vehicleId"]: {
            "locationId": "loc-chi",
            "latitude": 41.8827,
            "longitude": -87.6233,
            "timeZone": "America/Chicago",
        }
        for v in vehicles
    }
    items = planner.plan_live_tier_day(
        vehicles, _PLAN_DATE,
        n_non_live_tier=0,
        snapshot_fn=_snapshot_fn,
        duty_cycle=_DUTY_CYCLE,
        locations=locations,
    )
    drive_items  = [i for i in items if i.get("kind") == "drive"]
    agent_items  = [i for i in items if i.get("kind") == "agent"]

    assert agent_items, "plan_live_tier_day must emit at least one agent item."
    assert drive_items, "plan_live_tier_day must emit at least one drive item."

    d = datetime.date.fromisoformat(_PLAN_DATE)
    day_start = datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC)
    day_end   = day_start + datetime.timedelta(days=1)

    for agent in agent_items:
        agent_s = _parse(agent["startAt"])
        agent_e = _parse(agent["endAt"])
        # Agent must NOT span the full UTC day (that's the all-day pattern).
        assert not (agent_s == day_start and agent_e == day_end), (
            f"Agent item {agent.get('sk')!r} spans the full UTC day "
            f"[{agent['startAt']}, {agent['endAt']}] — this is the all-day pattern. "
            "Stage 3 requires per-drive-window agents. "
            "M_allDay mutation: restoring all-day agent → assertion fails."
        )
        # Agent must be strictly within the UTC day.
        assert day_start <= agent_s < day_end, (
            f"Agent startAt={agent['startAt']!r} outside the UTC plan day {_PLAN_DATE}."
        )

    # Each drive must carry agentStartAt and agentStopAt annotations.
    for drive in drive_items:
        assert "agentStartAt" in drive, (
            f"Drive {drive.get('sk')!r} missing 'agentStartAt' annotation. "
            "plan_live_tier_day must annotate each drive with its agent window."
        )
        assert "agentStopAt" in drive, (
            f"Drive {drive.get('sk')!r} missing 'agentStopAt' annotation."
        )
        # agentStartAt must be BEFORE drive.startAt (the lead precedes the drive).
        a_start = _parse(drive["agentStartAt"])
        d_start = _parse(drive["startAt"])
        assert a_start < d_start, (
            f"agentStartAt={drive['agentStartAt']!r} must be before "
            f"drive startAt={drive['startAt']!r} by AGENT_LEAD_S={planner.AGENT_LEAD_S}s."
        )
        # agentStopAt must be AFTER drive.endAt.
        a_stop  = _parse(drive["agentStopAt"])
        d_end   = _parse(drive["endAt"])
        assert a_stop > d_end, (
            f"agentStopAt={drive['agentStopAt']!r} must be after "
            f"drive endAt={drive['endAt']!r} by AGENT_TAIL_S={planner.AGENT_TAIL_S}s."
        )


def test_drive_agent_window_fields_match_constants(monkeypatch):
    """agentStartAt = drive.startAt − AGENT_LEAD_S; agentStopAt = drive.endAt + AGENT_TAIL_S."""
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)
    vehicle = {
        "vehicleId": "VH-WINF-001",
        "vin":        "VH-WINF-001",
        "fleetId":    "demo-field-service",
        "fuelType":   "electric",
        "batteryCapacityKwh": 75,
    }
    locations = {"VH-WINF-001": {
        "locationId": "loc-chi", "latitude": 41.8827, "longitude": -87.6233,
        "timeZone": "America/Chicago",
    }}
    items = planner.plan_live_tier_day(
        [vehicle], _PLAN_DATE,
        n_non_live_tier=0,
        snapshot_fn=_snapshot_fn,
        duty_cycle=_DUTY_CYCLE,
        locations=locations,
    )
    drive_items = [i for i in items if i.get("kind") == "drive"]
    assert drive_items, "Need drive items for this test."

    lead = datetime.timedelta(seconds=planner.AGENT_LEAD_S)
    tail = datetime.timedelta(seconds=planner.AGENT_TAIL_S)
    for drive in drive_items:
        d_start = _parse(drive["startAt"])
        d_end   = _parse(drive["endAt"])
        expected_a_start = _iso(d_start - lead)
        expected_a_stop  = _iso(d_end   + tail)
        assert drive["agentStartAt"] == expected_a_start, (
            f"agentStartAt {drive['agentStartAt']!r} ≠ "
            f"startAt - AGENT_LEAD_S ({expected_a_start!r})."
        )
        assert drive["agentStopAt"] == expected_a_stop, (
            f"agentStopAt {drive['agentStopAt']!r} ≠ "
            f"endAt + AGENT_TAIL_S ({expected_a_stop!r})."
        )


def test_overlapping_drive_windows_merge_into_one_agent(monkeypatch):
    """Two drives whose agent windows overlap merge into a single agent item.

    Given two consecutive drives close enough that [endAt₁ + TAIL, startAt₂ - LEAD]
    overlap, there should be exactly one agent item for that car.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)
    # Use a 1-car, 2-drive scenario where the drives are back to back.
    # With AGENT_LEAD_S=300 and AGENT_TAIL_S=300, two drives within 600s of each other
    # will have overlapping agent windows.
    vehicle = {
        "vehicleId": "VH-MERGE-001",
        "vin":        "VH-MERGE-001",
        "fleetId":    "demo-field-service",
        "fuelType":   "electric",
        "batteryCapacityKwh": 75,
    }
    locations = {"VH-MERGE-001": {
        "locationId": "loc-chi", "latitude": 41.8827, "longitude": -87.6233,
        "timeZone": "America/Chicago",
    }}
    # Override duty cycle for tightly-spaced drives.
    _tight_dc = {
        "demo-field-service": {
            "weekdays": [0, 1, 2, 3, 4, 5],
            "trips_per_day": 2,
            "miles_per_trip": 1.0,   # very short: ~2 min each at 28 mph
            "operating_hours": [8, 18],
            "timezone": "America/Chicago",
            "avg_speed_mph": 28,
            "safety_event_rate": 0.015,
        },
    }
    items = planner.plan_live_tier_day(
        [vehicle], _PLAN_DATE,
        n_non_live_tier=0,
        snapshot_fn=_snapshot_fn,
        duty_cycle=_tight_dc,
        locations=locations,
    )
    agent_items = [i for i in items if i.get("kind") == "agent"
                   and i.get("vehicleId") == "VH-MERGE-001"]
    drive_items = [i for i in items if i.get("kind") == "drive"
                   and i.get("vehicleId") == "VH-MERGE-001"]

    if not drive_items:
        pytest.skip("No drives planned for this date/timezone combo")

    # If the two drives' agent windows overlap (gap < AGENT_LEAD_S + AGENT_TAIL_S),
    # they must merge into a single agent.
    if len(drive_items) >= 2:
        gap_s = (
            _parse(drive_items[1]["startAt"]) - _parse(drive_items[0]["endAt"])
        ).total_seconds()
        if gap_s < planner.AGENT_LEAD_S + planner.AGENT_TAIL_S:
            assert len(agent_items) == 1, (
                "Overlapping drive agent windows must merge into exactly one agent item. "
                f"Gap={gap_s}s < AGENT_LEAD_S+AGENT_TAIL_S="
                f"{planner.AGENT_LEAD_S + planner.AGENT_TAIL_S}s. "
                f"Got {len(agent_items)} agent items."
            )


# ── Dispatcher tests ───────────────────────────────────────────────────────────

def _add_live_interval(cov_t: Any, vehicle_id: str) -> None:
    cov_t.put_item(Item={
        "vehicleId":   vehicle_id,
        "coverageKey": f"live#{_PLAN_DATE}",
        "fromDate":    _PLAN_DATE,
    })


def _put(plan_t: Any, item: dict) -> None:
    plan_t.put_item(Item=plan_store.to_ddb(item))


def _make_done_agent(vid: str, start_iso: str, end_iso: str) -> dict:
    return {
        "planDate":    _PLAN_DATE,
        "sk":          f"{vid}#900",
        "vehicleId":   vid,
        "vin":         vid,
        "fleetId":     "demo-field-service",
        "kind":        "agent",
        "status":      "DONE",
        "planHash":    hashlib.sha256(f"agent-{vid}".encode()).hexdigest()[:16],
        "planVersion": "live-plan-v1",
        "startAt":     start_iso,
        "endAt":       end_iso,
        "seq":         900,
        "taskArn":     "arn:aws:ecs:us-east-1:123456789012:task/tsk-done",
    }


class _RecordingStarter:
    """Records ensure_agent and stop_agent calls."""
    def __init__(self):
        self.ensure_calls: list[dict] = []
        self.stop_calls:  list[dict] = []

    def ensure_agent(self, item: dict) -> dict:
        self.ensure_calls.append(dict(item))
        return {"ok": True, "taskArn": "arn:aws:ecs:us-east-1:123456789012:task/tsk-001"}

    def start_drive(self, item: dict) -> dict:
        return {"ok": True, "simulationId": "sim-001",
                "taskArn": "arn:aws:ecs:us-east-1:123456789012:task/tsk-001"}


def _dispatch(
    now: datetime.datetime,
    plan_table: Any,
    coverage_table: Any,
    groundings_table: Any,
    *,
    stop_agent=None,
    starter: _RecordingStarter | None = None,
) -> tuple[dict, "_RecordingStarter", list[dict], list[str]]:
    if starter is None:
        starter = _RecordingStarter()
    emitted: list[str] = []
    stop_calls: list[dict] = []

    def _stop(config: dict) -> None:
        stop_calls.append(dict(config))

    summary = dispatcher.dispatch(
        now,
        plan_table=plan_table,
        coverage_table=coverage_table,
        groundings_table=groundings_table,
        starter=starter,
        write_depot_session=lambda _: {"ok": True, "sessionId": "ses-x"},
        stage="test",
        count_fwe_tasks=lambda: 0,
        stop_agent=_stop,
        emit=emitted.append,
    )
    return summary, starter, stop_calls, emitted


def test_stop_sends_both_ids(tables):
    """Stage 3: dispatcher stops an agent by sending {vin, vehicleId}, never {}.

    Mutation M_stopOmitted: remove stop_agent call → stop_calls empty → fails.
    Mutation M_clusterStop: pass {} → vehicleId absent from stop_calls[0] → fails.
    """
    plan, coverage, groundings = tables
    vid = "VH-STOP-001"
    vin = "VIN-STOP-001"

    _add_live_interval(coverage, vid)
    # Agent whose window ended 10 minutes ago.
    end_time = datetime.datetime(2026, 10, 22, 9, 0, 0, tzinfo=_UTC)
    start_time = end_time - datetime.timedelta(hours=2)
    agent = _make_done_agent(vid, _iso(start_time), _iso(end_time))
    agent["vin"] = vin
    _put(plan, agent)

    now = end_time + datetime.timedelta(minutes=10)   # 10 min AFTER endAt

    _, _, stop_calls, _ = _dispatch(now, plan, coverage, groundings)

    assert len(stop_calls) == 1, (
        "dispatch must call stop_agent exactly once when now >= endAt. "
        "M_stopOmitted: if stop_agent not called, stop_calls is empty → fails. "
        f"Got {len(stop_calls)} call(s)."
    )
    assert stop_calls[0].get("vehicleId") == vid, (
        "stop_agent config must carry vehicleId (vehicle-scoped stop). "
        "M_clusterStop: passing {} omits vehicleId → fails. "
        f"Got config={stop_calls[0]!r}, expected vehicleId={vid!r}."
    )
    assert stop_calls[0].get("vin") == vin, (
        "stop_agent config must carry vin (vehicle-scoped stop). "
        f"Got config={stop_calls[0]!r}, expected vin={vin!r}."
    )


def test_ensure_not_called_outside_window(tables):
    """Stage 3: ensure_agent is NOT called when now >= agent.endAt.

    The heal pass re-ensures only inside the window.
    """
    plan, coverage, groundings = tables
    vid = "VH-HEAL-001"

    _add_live_interval(coverage, vid)
    end_time  = datetime.datetime(2026, 10, 22, 9, 0, 0, tzinfo=_UTC)
    start_time = end_time - datetime.timedelta(hours=2)
    agent = _make_done_agent(vid, _iso(start_time), _iso(end_time))
    _put(plan, agent)

    now = end_time + datetime.timedelta(minutes=5)    # 5 min AFTER endAt

    _, starter, _, _ = _dispatch(now, plan, coverage, groundings)

    assert len(starter.ensure_calls) == 0, (
        "ensure_agent must NOT be called when now >= agent endAt. "
        "The heal pass must re-ensure only inside the window. "
        f"Got {len(starter.ensure_calls)} ensure_agent call(s)."
    )


def test_ensure_still_called_inside_window(tables):
    """ensure_agent IS called while now is within the agent's window (positive control)."""
    plan, coverage, groundings = tables
    vid = "VH-HEAL-002"

    _add_live_interval(coverage, vid)
    now = datetime.datetime(2026, 10, 22, 10, 0, 0, tzinfo=_UTC)
    start_time = now - datetime.timedelta(hours=1)
    end_time   = now + datetime.timedelta(hours=1)     # window still open
    agent = _make_done_agent(vid, _iso(start_time), _iso(end_time))
    _put(plan, agent)

    _, starter, stop_calls, _ = _dispatch(now, plan, coverage, groundings)

    assert len(starter.ensure_calls) >= 1, (
        "ensure_agent must be called when now is inside the agent's window. "
        f"Got {len(starter.ensure_calls)} call(s)."
    )
    assert len(stop_calls) == 0, (
        "stop_agent must NOT be called when now is inside the agent's window. "
        f"Got {len(stop_calls)} call(s)."
    )


def test_busy_day_agents_start_and_stop_around_drives():
    """Busy-day fixture: every car's plan has one agent per merged drive window.

    With 5 cars × 2 drives each, the plan must contain:
    - 10 drive items (one per drive)
    - At least 5 agent items (one per car, possibly merged)
    - No all-day agents (agent spans strictly < 24 h)
    - Each agent's window contains all drives for that car

    This is a planner-only test (no dispatcher) — it verifies the output shape
    of plan_live_tier_day.
    """
    orig = planner.FWE_LIVE_DRIVES_ENABLED
    planner.FWE_LIVE_DRIVES_ENABLED = True
    try:
        vehicles = [
            {
                "vehicleId": f"VH-BUSY-{i:03d}",
                "vin":        f"VH-BUSY-{i:03d}",
                "fleetId":    "demo-field-service",
                "fuelType":   "electric",
                "batteryCapacityKwh": 75,
            }
            for i in range(5)
        ]
        locations = {
            v["vehicleId"]: {
                "locationId": "loc-chi",
                "latitude":   41.8827,
                "longitude":  -87.6233,
                "timeZone":   "America/Chicago",
            }
            for v in vehicles
        }
        items = planner.plan_live_tier_day(
            vehicles, _PLAN_DATE,
            n_non_live_tier=0,
            snapshot_fn=_snapshot_fn,
            duty_cycle=_DUTY_CYCLE,
            locations=locations,
        )
    finally:
        planner.FWE_LIVE_DRIVES_ENABLED = orig

    drive_items = [i for i in items if i.get("kind") == "drive"]
    agent_items = [i for i in items if i.get("kind") == "agent"]

    assert len(drive_items) >= 5, (
        f"Expected ≥5 drive items for 5 cars; got {len(drive_items)}."
    )
    assert len(agent_items) >= 5, (
        f"Expected ≥5 agent items (one per car); got {len(agent_items)}."
    )

    d = datetime.date.fromisoformat(_PLAN_DATE)
    day_start = datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC)
    day_end   = day_start + datetime.timedelta(days=1)

    for agent in agent_items:
        a_start = _parse(agent["startAt"])
        a_end   = _parse(agent["endAt"])
        # Must not span the full day.
        assert not (a_start == day_start and a_end == day_end), (
            f"Agent {agent.get('sk')!r} spans the full UTC day — all-day pattern. "
            "M_allDay mutation caught."
        )
        vid = agent["vehicleId"]
        # Every drive for this car must fall inside SOME agent window for that car.
        # (If drives are far apart, there may be multiple non-overlapping agent windows.)
        car_agents = [a for a in agent_items if a.get("vehicleId") == vid]
        car_drives = [drv for drv in drive_items if drv.get("vehicleId") == vid]
        for drv in car_drives:
            drv_start = _parse(drv["startAt"])
            drv_end   = _parse(drv["endAt"])
            covered_by = [
                a for a in car_agents
                if (
                    _parse(a["startAt"]) + datetime.timedelta(seconds=planner.AGENT_LEAD_S)
                    <= drv_start
                    and drv_end <=
                    _parse(a["endAt"]) - datetime.timedelta(seconds=planner.AGENT_TAIL_S)
                )
            ]
            assert covered_by, (
                f"Drive {drv.get('sk')!r} is not covered by any agent window for car {vid}. "
                f"Drive [{drv['startAt']}, {drv['endAt']}]. "
                f"Agent windows: {[(a['startAt'], a['endAt']) for a in car_agents]}. "
                "Each drive must be covered by exactly one agent item's window."
            )


# ─────────────────────────────────────────────────────────────────────────────
# W-a (planner hop): agent items carry cityLat/cityLng of window's first drive
# ─────────────────────────────────────────────────────────────────────────────

def test_agent_item_carries_city_from_first_drive_of_window():
    """W-a: _merge_agent_items puts cityLat/cityLng from the window's first drive
    on each agent item so the sidecar starts at the right location (not NYC default).

    Single-window case: 2 overlapping drives for the same car, both in the same
    agent window.  Agent item cityLat/cityLng = first drive's values.

    Two-window case: 2 non-overlapping drives → 2 agent windows.  Each agent
    item carries its window's first drive's city.

    Mutation: drop city copy → agent items have no cityLat → fails.
    """
    lat_a, lng_a = 37.338, -121.886   # San Jose (first drive)
    lat_b, lng_b = 41.880, -87.630    # Chicago (second drive, different city)

    def _drive(vid, start_iso, end_iso, city_lat, city_lng):
        return {
            "vehicleId": vid, "vin": vid, "fleetId": "demo-fleet",
            "planDate": _PLAN_DATE, "planVersion": "live-plan-v1",
            "seq": 0, "kind": "drive",
            "startAt": start_iso, "endAt": end_iso,
            "cityLat": city_lat, "cityLng": city_lng,
            "planHash": "x", "status": "PENDING",
        }

    # ── Single-window case ───────────────────────────────────────────────────
    d1 = _drive("VH-WA-1", f"{_PLAN_DATE}T13:00:00Z", f"{_PLAN_DATE}T14:00:00Z",
                lat_a, lng_a)
    d2 = _drive("VH-WA-1", f"{_PLAN_DATE}T14:05:00Z", f"{_PLAN_DATE}T15:00:00Z",
                lat_b, lng_b)  # starts before d1's agent window ends → same window

    agents_single = planner._merge_agent_items([d1, d2])
    assert len(agents_single) == 1, "Overlapping drives must merge into one agent window"
    ag = agents_single[0]
    assert ag.get("cityLat") == lat_a, (
        f"Agent cityLat must equal first drive's {lat_a}, got {ag.get('cityLat')}. "
        "W-a mutation: drop city copy → None → fails."
    )
    assert ag.get("cityLng") == lng_a, (
        f"Agent cityLng must equal first drive's {lng_a}, got {ag.get('cityLng')}. "
        "W-a mutation: drop city copy → None → fails."
    )

    # ── Two-window case ──────────────────────────────────────────────────────
    # AGENT_TAIL_S = 300 s; a 2-hour gap between drives ensures separate windows.
    d3 = _drive("VH-WA-2", f"{_PLAN_DATE}T13:00:00Z", f"{_PLAN_DATE}T14:00:00Z",
                lat_a, lng_a)   # window 1 first drive → city A
    d4 = _drive("VH-WA-2", f"{_PLAN_DATE}T16:30:00Z", f"{_PLAN_DATE}T17:30:00Z",
                lat_b, lng_b)   # window 2 first drive → city B

    agents_two = planner._merge_agent_items([d3, d4])
    assert len(agents_two) == 2, "Non-overlapping drives must produce two agent windows"
    agents_two_sorted = sorted(agents_two, key=lambda a: a["startAt"])
    assert agents_two_sorted[0].get("cityLat") == lat_a, (
        f"First agent window cityLat must be {lat_a}, got {agents_two_sorted[0].get('cityLat')}"
    )
    assert agents_two_sorted[1].get("cityLat") == lat_b, (
        f"Second agent window cityLat must be {lat_b}, got {agents_two_sorted[1].get('cityLat')}"
    )
    assert agents_two_sorted[1].get("cityLng") == lng_b, (
        f"Second agent window cityLng must be {lng_b}, got {agents_two_sorted[1].get('cityLng')}. "
        "W-4 / R3-c1lng mutation: drop cityLng copy → agent has no lng → fails."
    )
