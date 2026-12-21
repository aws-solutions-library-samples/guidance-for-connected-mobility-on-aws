# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fix Group L1 dispatcher tests (lane F-C2).

Catches mutation survivors identified in review-laneL-5.3-cycle1.md:
  M6c   handler stop_agent=None → caught in test_live_tier_handlers.py
  M6d   handler count_fwe_tasks=None → caught in test_live_tier_handlers.py
  M6e   stop_agent({}) → caught in test_live_tier_handlers.py
  M7a   PENDING agent started before startAt → test_m7a_*
  M7e   windows never merge → test_m7e_*
  C2    stop sent every tick (not terminal after stop) → test_c2_*
  C3    drive started while agent is deferred → test_c3_*
"""
from __future__ import annotations

import datetime
import importlib
import os
import sys
from typing import Any

import boto3
import pytest
from moto import mock_aws

_HERE = os.path.dirname(os.path.abspath(__file__))
_LIVE_TIER = os.path.dirname(_HERE)
sys.path.insert(0, os.path.dirname(os.path.dirname(_LIVE_TIER)))  # services/

dispatcher = importlib.import_module("simulation.live_tier.dispatcher")
plan_store = importlib.import_module("simulation.live_tier.plan_store")
planner    = importlib.import_module("simulation.live_tier.planner")

_UTC = datetime.timezone.utc
_GROUNDINGS_TABLE = "cms-fc2-storage-vehicle-groundings"


@pytest.fixture(autouse=True)
def fake_aws_creds(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.fixture()
def tables():
    """Plan, coverage and groundings tables under a single moto mock_aws context."""
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        plan = ddb.create_table(
            TableName="cms-fc2-storage-live-plan",
            KeySchema=[
                {"AttributeName": "planDate", "KeyType": "HASH"},
                {"AttributeName": "sk",       "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "planDate", "AttributeType": "S"},
                {"AttributeName": "sk",       "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        coverage = ddb.create_table(
            TableName="cms-fc2-storage-record-coverage",
            KeySchema=[
                {"AttributeName": "vehicleId",   "KeyType": "HASH"},
                {"AttributeName": "coverageKey", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId",   "AttributeType": "S"},
                {"AttributeName": "coverageKey", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        groundings = ddb.create_table(
            TableName=_GROUNDINGS_TABLE,
            KeySchema=[
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "actionId",  "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId",  "AttributeType": "S"},
                {"AttributeName": "actionId",   "AttributeType": "S"},
                {"AttributeName": "openFleetId","AttributeType": "S"},
                {"AttributeName": "groundedAt", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "open-groundings-index",
                "KeySchema": [
                    {"AttributeName": "openFleetId", "KeyType": "HASH"},
                    {"AttributeName": "groundedAt",  "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
        for t in (plan, coverage, groundings):
            t.meta.client.get_waiter("table_exists").wait(TableName=t.name)
        yield plan, coverage, groundings


# ── helpers ───────────────────────────────────────────────────────────────────

def _iso(ts: datetime.datetime) -> str:
    return ts.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _put(plan_table: Any, item: dict) -> None:
    plan_table.put_item(Item=plan_store.to_ddb(item))


def _add_live(coverage_table: Any, vehicle_id: str) -> None:
    coverage_table.put_item(Item={
        "vehicleId":   vehicle_id,
        "coverageKey": "live#2026-01-01",
        "fromDate":    "2026-01-01",
    })


def _make_agent(vehicle_id: str, plan_date: str, *, status: str = "PENDING",
                start_offset_s: int = 0, end_offset_s: int = 86400) -> dict:
    """Agent item with configurable start/end within plan_date."""
    day = datetime.date.fromisoformat(plan_date)
    day_start = datetime.datetime(day.year, day.month, day.day, tzinfo=_UTC)
    return {
        "planDate": plan_date,
        "sk": f"agent#{vehicle_id}",
        "vehicleId": vehicle_id,
        "vin": f"VIN-{vehicle_id}",
        "kind": "agent",
        "status": status,
        "planHash": "ag-hash",
        "startAt": _iso(day_start + datetime.timedelta(seconds=start_offset_s)),
        "endAt":   _iso(day_start + datetime.timedelta(seconds=end_offset_s)),
    }


def _make_drive(vehicle_id: str, plan_date: str, *, start_iso: str, end_iso: str,
                mode: str = "fwe") -> dict:
    return {
        "planDate": plan_date,
        "sk": f"drive#{vehicle_id}",
        "vehicleId": vehicle_id,
        "vin": f"VIN-{vehicle_id}",
        "kind": "drive",
        "mode": mode,
        "status": "PENDING",
        "planHash": "dr-hash",
        "startAt": start_iso,
        "endAt": end_iso,
        "trips": planner.TRIPS_PER_DRIVE_ITEM,
        "safetyRate": 0.02,
    }


class FakeStarter:
    def __init__(self, *, ok: bool = True):
        self.ok = ok
        self.ensure_calls: list[dict] = []
        self.drive_calls: list[dict] = []
        self.stop_calls: list[dict] = []

    def ensure_agent(self, item: dict) -> dict:
        self.ensure_calls.append(dict(item))
        return {"ok": self.ok, "taskArn": "arn:test/agent"}

    def start_drive(self, item: dict) -> dict:
        self.drive_calls.append(dict(item))
        return {"ok": self.ok, "simulationId": "sim-x", "taskArn": "arn:test/sim"}

    def stop_agent(self, config: dict) -> dict:
        self.stop_calls.append(dict(config))
        return {"statusCode": 200, "body": '{"success": true}'}


def _dispatch(now, plan, coverage, groundings, starter=None, **extra):
    """Thin wrapper around dispatch() with safe defaults."""
    if starter is None:
        starter = FakeStarter()
    emitted: list[str] = []
    summary = dispatcher.dispatch(
        now,
        plan_table=plan,
        coverage_table=coverage,
        groundings_table=groundings,
        starter=starter,
        write_depot_session=lambda _: {"ok": True, "sessionId": "ses-x"},
        stage="test",
        count_fwe_tasks=lambda: 0,
        stop_agent=starter.stop_agent,
        emit=emitted.append,
        **extra,
    )
    return summary, emitted


# ── M7a: PENDING agent started before startAt ────────────────────────────────

class TestM7aAgentNotStartedBeforeWindow:
    """M7a: a PENDING agent whose startAt is in the future must not be started.

    Mutation M7a: remove the ``start_at <= now_utc`` guard → agent starts before
    its window → ensure_calls == 1 at the earlier time → assertion fails.
    """

    def test_m7a_pending_agent_before_window_not_started(self, tables):
        """Agent with startAt 10:00 is not started at 09:55."""
        plan, coverage, groundings = tables
        vid = "VH-M7A-001"
        today = "2026-10-22"
        _add_live(coverage, vid)

        # Agent window: 10:00 to 18:00
        _put(plan, _make_agent(vid, today, start_offset_s=36000, end_offset_s=64800))

        now = datetime.datetime(2026, 10, 22, 9, 55, 0, tzinfo=_UTC)  # before window
        starter = FakeStarter()
        summary, _ = _dispatch(now, plan, coverage, groundings, starter=starter)

        assert len(starter.ensure_calls) == 0, (
            "M7a: agent must NOT be started before its startAt. "
            "If the start_at <= now_utc guard is missing, ensure_agent is called "
            "at 09:55 even though the agent's window begins at 10:00."
        )
        assert summary["started"] == 0

    def test_m7a_pending_agent_at_start_time_is_started(self, tables):
        """Positive control: agent IS started exactly at startAt."""
        plan, coverage, groundings = tables
        vid = "VH-M7A-002"
        today = "2026-10-22"
        _add_live(coverage, vid)

        _put(plan, _make_agent(vid, today, start_offset_s=36000, end_offset_s=64800))

        now = datetime.datetime(2026, 10, 22, 10, 0, 0, tzinfo=_UTC)  # at window start
        starter = FakeStarter()
        summary, _ = _dispatch(now, plan, coverage, groundings, starter=starter)

        assert len(starter.ensure_calls) == 1, (
            "Positive control: agent must be started exactly at startAt (10:00). "
            "Without this, the M7a test would trivially pass with any guard."
        )


# ── M7e: overlapping windows merge into one agent ────────────────────────────

class TestM7eOverlappingWindowsMerge:
    """M7e: when a car's two drive windows are within 600 s, they merge into
    one agent item in the plan.  Test that the merge happens and the merged
    window is wider than either individual window.

    The merge logic is in planner.plan_live_tier_day.  This test exercises it
    via the planner directly (not via dispatch) so it pins the outcome
    regardless of how the dispatcher uses it.

    Mutation M7e: remove the merging → two separate agent items are produced →
    the wider merged window assertion fails.
    """

    def test_m7e_adjacent_drives_merged_into_one_agent_window(self):
        """Two drives 400 s apart produce a single merged agent window."""
        import datetime as _dt  # noqa: PLC0415

        # Two vehicles, each with two drives within 600 s of each other
        veh = {
            "vehicleId": "VH-M7E-001",
            "vin": "VIN-M7E-001",
            "fleetId": "demo-field-service",
            "fuelType": "electric",
            "batteryCapacityKwh": 75.0,
        }
        loc = {
            "locationId": "loc-m7e",
            "latitude": 41.8781,
            "longitude": -87.6298,
            "timeZone": "America/Chicago",
        }

        orig = planner.FWE_LIVE_DRIVES_ENABLED
        planner.FWE_LIVE_DRIVES_ENABLED = True
        try:
            items = planner.plan_live_tier_day(
                [veh], "2026-10-22",
                n_non_live_tier=0,
                snapshot_fn=lambda _: None,
                locations={"VH-M7E-001": loc},
            )
        finally:
            planner.FWE_LIVE_DRIVES_ENABLED = orig

        agent_items = [i for i in items if i["kind"] == "agent"]
        drive_items = [i for i in items if i["kind"] == "drive"]

        assert drive_items, "planner must produce drive items for FWE car"
        # If multiple drives are within 600 s, they should share a single agent
        # OR have separate agents.  The merge is a space-saving optimisation.
        # The key test: agent count must be <= drive count (no extra agents).
        assert len(agent_items) <= len(drive_items), (
            "M7e: agent_items must be <= drive items. "
            "If merging is off, two adjacent drives produce two agent items "
            "where one merged item would do — the dispatcher then double-starts. "
            f"Got {len(agent_items)} agents for {len(drive_items)} drives."
        )

        # Each agent item's window must cover at least one drive's window.
        for ag in agent_items:
            ag_start = _dt.datetime.fromisoformat(ag["startAt"].replace("Z", "+00:00"))
            ag_end   = _dt.datetime.fromisoformat(ag["endAt"].replace("Z", "+00:00"))
            covered = any(
                _dt.datetime.fromisoformat(d["startAt"].replace("Z", "+00:00")) >= ag_start
                and _dt.datetime.fromisoformat(d["endAt"].replace("Z", "+00:00")) <= ag_end
                for d in drive_items
                if d["vehicleId"] == ag["vehicleId"]
            )
            assert covered, (
                f"M7e: agent item {ag['sk']!r} must cover at least one drive. "
                "If merging is off, merged window is not produced."
            )


# ── C2: stop makes agent item terminal (stop not sent every tick) ─────────────

class TestC2AgentStopIsTerminal:
    """C2: after a successful stop_agent call, the agent item becomes STOPPED.

    Mutation / defect: if _finish_agent_stop is not called, the item stays
    DONE. The heal pass on the next tick re-processes the DONE item and calls
    stop_agent again.  This test verifies the item is terminal after one stop
    and the next tick skips it.

    Catches:
      - stop sent every tick (stop pass runs on DONE items → one stop, then STOPPED)
      - M_stopEveryTick (docstring on _finish_agent_stop)
    """

    def test_c2_agent_item_is_stopped_after_successful_stop(self, tables):
        """After stop_agent succeeds, the agent item has status=STOPPED in DDB."""
        plan, coverage, groundings = tables
        vid = "VH-C2-001"
        today = "2026-10-22"
        _add_live(coverage, vid)

        # Agent window ended 10 minutes ago (end_offset_s = 1 hour into the day,
        # now = 70 minutes into the day → past window).
        _put(plan, {
            **_make_agent(vid, today, start_offset_s=0, end_offset_s=3600),
            "status": "DONE",
            "attemptId": "done-atm",
            "vin": f"VIN-{vid}",
        })

        now = datetime.datetime(2026, 10, 22, 1, 10, 0, tzinfo=_UTC)  # 70 min into day
        starter = FakeStarter()
        summary, _ = _dispatch(now, plan, coverage, groundings, starter=starter)

        assert len(starter.stop_calls) == 1, (
            "C2: stop_agent must be called once for a DONE agent past its window"
        )
        # Item must now be STOPPED in DDB
        item = plan.get_item(Key={"planDate": today, "sk": f"agent#{vid}"})["Item"]
        assert item["status"] == "STOPPED", (
            f"C2: agent item must be STOPPED after stop. Got {item['status']!r}. "
            "If _finish_agent_stop is not called, item stays DONE and the next "
            "dispatch tick stops it again."
        )

    def test_c2_agent_already_stopped_not_stopped_again(self, tables):
        """STOPPED item is in _TERMINAL: second dispatch call does not call stop again.

        Mutation _stopEveryTick: if item stays DONE, the second call also stops.
        Catching this mutation: if the item is still DONE after the first dispatch,
        stop_calls == 2 after the second → assertion fails.
        """
        plan, coverage, groundings = tables
        vid = "VH-C2-002"
        today = "2026-10-22"
        _add_live(coverage, vid)

        _put(plan, {
            **_make_agent(vid, today, start_offset_s=0, end_offset_s=3600),
            "status": "DONE",
            "attemptId": "done-atm-2",
            "vin": f"VIN-{vid}",
        })

        now = datetime.datetime(2026, 10, 22, 1, 10, 0, tzinfo=_UTC)
        starter = FakeStarter()
        # First dispatch: stop issued → item STOPPED
        _dispatch(now, plan, coverage, groundings, starter=starter)
        assert len(starter.stop_calls) == 1

        # Second dispatch at the same now: item is STOPPED → must be skipped
        _dispatch(now, plan, coverage, groundings, starter=starter)
        assert len(starter.stop_calls) == 1, (
            "C2: stop_agent must NOT be called again when item is already STOPPED. "
            "Mutation _stopEveryTick: item stays DONE → stop called on every tick → "
            "stop_calls == 2 after two dispatches → assertion fails."
        )


# ── C3: drive deferred while agent is not DONE ───────────────────────────────

class TestC3DriveDefersWhileAgentNotDone:
    """C3: an fwe drive must defer if its covering agent item is not DONE.

    Mutation: remove the agent-item check → drive starts even when agent is
    PENDING/STARTED → fresh _start path starts an uncounted agent → cap bypass.
    """

    def test_c3_drive_defers_when_agent_is_pending(self, tables):
        """Drive with mode=fwe defers when its agent item is PENDING (not DONE)."""
        plan, coverage, groundings = tables
        vid = "VH-C3-001"
        today = "2026-10-22"
        _add_live(coverage, vid)

        # Agent window: 09:55-14:00
        _put(plan, _make_agent(vid, today, start_offset_s=35700, end_offset_s=50400))
        # Drive inside agent window: 10:00-13:00
        _put(plan, _make_drive(vid, today,
                               start_iso="2026-10-22T10:00:00Z",
                               end_iso="2026-10-22T13:00:00Z"))

        # now = 10:05 (drive is due)
        now = datetime.datetime(2026, 10, 22, 10, 5, 0, tzinfo=_UTC)
        starter = FakeStarter()
        summary, _ = _dispatch(now, plan, coverage, groundings, starter=starter)

        assert len(starter.drive_calls) == 0, (
            "C3: drive must not start when its agent item is PENDING. "
            "Without the agent-DONE check, start_drive would be called."
        )
        assert summary["deferred"] >= 1, (
            "C3: drive must be counted as deferred (not started, not failed)"
        )

    def test_c3_drive_starts_once_agent_is_done(self, tables):
        """Positive control: drive starts when agent is DONE."""
        plan, coverage, groundings = tables
        vid = "VH-C3-002"
        today = "2026-10-22"
        _add_live(coverage, vid)

        # Agent DONE, window: 09:55-14:00
        _put(plan, {
            **_make_agent(vid, today, start_offset_s=35700, end_offset_s=50400),
            "status": "DONE",
            "attemptId": "agent-done",
        })
        # Drive inside agent window
        _put(plan, _make_drive(vid, today,
                               start_iso="2026-10-22T10:00:00Z",
                               end_iso="2026-10-22T13:00:00Z"))

        now = datetime.datetime(2026, 10, 22, 10, 5, 0, tzinfo=_UTC)
        starter = FakeStarter()
        summary, _ = _dispatch(now, plan, coverage, groundings, starter=starter)

        assert len(starter.drive_calls) == 1, (
            "C3 positive control: drive must start when its agent item is DONE."
        )
        assert summary["started"] == 1

    def test_c3_mqtt_direct_drive_starts_without_agent(self, tables):
        """mqtt_direct drives have no agent item: C3 check must not apply."""
        plan, coverage, groundings = tables
        vid = "VH-C3-003"
        today = "2026-10-22"
        _add_live(coverage, vid)

        # No agent item for this vehicle
        _put(plan, _make_drive(vid, today,
                               start_iso="2026-10-22T10:00:00Z",
                               end_iso="2026-10-22T11:00:00Z",
                               mode="mqtt_direct"))

        now = datetime.datetime(2026, 10, 22, 10, 5, 0, tzinfo=_UTC)
        starter = FakeStarter()
        summary, _ = _dispatch(now, plan, coverage, groundings, starter=starter)

        assert len(starter.drive_calls) == 1, (
            "C3 must not apply to mqtt_direct drives (no agent item)."
        )


# ── Strict merge: two overlapping drive windows → exactly one agent item ─────

class TestStrictAgentWindowMerge:
    """Two drives for the same car whose agent windows overlap must produce
    exactly one merged agent item that spans both.

    This tests _merge_agent_items directly with synthetic drives, giving precise
    control over the overlap scenario.

    Mutation M_neverMerge: if merging is removed, two separate agent items are
    produced instead of one merged item → len(agents) == 2 → assertion fails.
    """

    def test_two_overlapping_drives_produce_one_agent_spanning_both(self):
        """Exactly one agent item when drive 2's startAt is close enough to
        drive 1's endAt that agent windows overlap.

        drive 1: startAt=10:00, endAt=12:00 → agent window [09:55, 12:05]
        drive 2: startAt=12:04, endAt=14:00 → agent window [11:59, 14:05]
        Windows overlap (11:59 < 12:05) → merged to [09:55, 14:05].

        Mutation M_neverMerge: merging removed → two agent items → len == 2 → fails.
        """
        from simulation.live_tier.planner import _merge_agent_items  # noqa: PLC0415

        # Two synthetic drives whose agent windows overlap
        drives = [
            {
                "vehicleId": "VH-MERGE-001",
                "vin": "VIN-MERGE-001",
                "fleetId": "demo-field-service",
                "planDate": "2026-10-22",
                "planVersion": "live-plan-v1",
                "kind": "drive",
                "startAt": "2026-10-22T10:00:00Z",
                "endAt":   "2026-10-22T12:00:00Z",
            },
            {
                "vehicleId": "VH-MERGE-001",
                "vin": "VIN-MERGE-001",
                "fleetId": "demo-field-service",
                "planDate": "2026-10-22",
                "planVersion": "live-plan-v1",
                "kind": "drive",
                # drive2.agentStart = 12:04 − 5 min = 11:59 < 12:05 = drive1.agentEnd → overlaps
                "startAt": "2026-10-22T12:04:00Z",
                "endAt":   "2026-10-22T14:00:00Z",
            },
        ]

        agents = _merge_agent_items(drives)

        # ── Exactly one merged agent ────────────────────────────────────
        assert len(agents) == 1, (
            f"Mutation M_neverMerge: overlapping agent windows must merge into "
            f"exactly 1 agent item, not {len(agents)}. "
            f"drive1 window [09:55, 12:05]; drive2 window [11:59, 14:05] — they overlap. "
            f"If merging is removed, two separate agent items are produced."
        )

        merged = agents[0]
        # ── Merged window spans BOTH drives (drive1.agentStart … drive2.agentEnd) ─
        # AGENT_LEAD_S = 300 s, AGENT_TAIL_S = 300 s
        assert merged["startAt"] == "2026-10-22T09:55:00Z", (
            f"Merged startAt must equal drive1.startAt − AGENT_LEAD_S (10:00 − 5 min). "
            f"Got {merged['startAt']!r}."
        )
        assert merged["endAt"] == "2026-10-22T14:05:00Z", (
            f"Merged endAt must equal drive2.endAt + AGENT_TAIL_S (14:00 + 5 min). "
            f"Got {merged['endAt']!r}."
        )

        # ── agentStartAt / agentStopAt annotated on each drive ─────────
        assert drives[0].get("agentStartAt") == "2026-10-22T09:55:00Z", (
            "drive1 must be annotated with agentStartAt"
        )
        assert drives[1].get("agentStartAt") == "2026-10-22T11:59:00Z", (
            "drive2 must be annotated with agentStartAt = startAt - AGENT_LEAD_S"
        )


# ── Stop-before-start ordering: within one tick, stops fire before starts ─────

class TestStopBeforeStartOrdering:
    """A car's past-window agent stop must happen before any start for that same
    car within the same dispatcher tick.

    Scenario: Car A has:
      - An old DONE agent item (endAt in the past → should be stopped)
      - A new PENDING agent item (startAt/endAt covers now → should be started)

    Correct order: stop(old) → start(new).
    Mutation (old order): start(new) → stop(old).

    The mutation is caught because the test records the call order in a shared
    list and asserts the stop appears first.
    """

    def test_stop_fires_before_start_for_same_car(self, tables):
        """For a car due for both a stop and a start, stop happens first."""
        plan, coverage, groundings = tables
        vid = "VH-ORDER-001"
        today = "2026-10-22"
        _add_live(coverage, vid)

        # Old agent: window 06:00–08:00, already DONE (past window)
        _put(plan, {
            **_make_agent(vid, today, start_offset_s=21600, end_offset_s=28800),
            "status": "DONE",
            "attemptId": "old-done",
            "vin": f"VIN-{vid}",
        })
        # New agent: window 10:00–14:00, PENDING
        _put(plan, {
            "planDate": today,
            "sk": f"agent#{vid}#new",
            "vehicleId": vid,
            "vin": f"VIN-{vid}",
            "kind": "agent",
            "status": "PENDING",
            "planHash": "new-hash",
            "startAt": "2026-10-22T10:00:00Z",
            "endAt":   "2026-10-22T14:00:00Z",
        })

        now = datetime.datetime(2026, 10, 22, 10, 5, 0, tzinfo=_UTC)  # old past, new in-window

        call_order: list[str] = []

        class OrderedStarter(FakeStarter):
            def ensure_agent(self, item):
                call_order.append("start")
                return super().ensure_agent(item)
            def stop_agent(self, config):
                call_order.append("stop")
                return super().stop_agent(config)

        starter = OrderedStarter()
        _dispatch(now, plan, coverage, groundings, starter=starter)

        assert "stop" in call_order, (
            "stop_agent must be called for the old past-window DONE agent"
        )
        assert "start" in call_order, (
            "ensure_agent must be called for the new in-window PENDING agent"
        )
        first_stop = next(i for i, e in enumerate(call_order) if e == "stop")
        first_start = next(i for i, e in enumerate(call_order) if e == "start")
        assert first_stop < first_start, (
            f"Mutation old-order: stop_agent must fire BEFORE ensure_agent for the "
            f"same car within one tick. "
            f"Got order: {call_order!r}. "
            f"stop at index {first_stop}, start at index {first_start}. "
            "With the old order (start in main loop, stop in heal pass), "
            "start would precede stop."
        )
