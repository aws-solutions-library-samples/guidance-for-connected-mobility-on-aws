# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fix Group L2 (lane B2) dispatcher tests.

Findings addressed:
  C-N4 (first bullet) — stop path refuses empty vin/vehicleId
  W-N7               — yesterday stop pass; same-tick start counter
  W-N1               — heal pass checks reserve before ensure
  W-N2               — failed stop of earlier window must not kill later window
  W-N3               — agent not stopped while a covered drive is still running
"""
from __future__ import annotations

import datetime
import importlib
import os
import sys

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
_PLAN_TN = "cms-fl2-storage-live-plan"
_COV_TN  = "cms-fl2-storage-record-coverage"
_GRD_TN  = "cms-fl2-storage-vehicle-groundings"

CLUSTER_FWE_SLOTS      = planner.CLUSTER_FWE_SLOTS       # 10
LIVE_TIER_RESERVE_SLOTS = planner.LIVE_TIER_RESERVE_SLOTS  # 1
AGENT_TAIL_S           = planner.AGENT_TAIL_S              # 300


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
            TableName=_PLAN_TN,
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
        cov = ddb.create_table(
            TableName=_COV_TN,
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
        grd = ddb.create_table(
            TableName=_GRD_TN,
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
        for t in (plan, cov, grd):
            t.meta.client.get_waiter("table_exists").wait(TableName=t.name)
        yield plan, cov, grd


# ── helpers ────────────────────────────────────────────────────────────────────

def _iso(ts: datetime.datetime) -> str:
    return ts.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _live(cov, vid: str) -> None:
    cov.put_item(Item={
        "vehicleId": vid, "coverageKey": "live#2026-01-01", "fromDate": "2026-01-01",
    })


def _agent(plan, vid: str, plan_date: str, start: datetime.datetime,
           end: datetime.datetime, status: str = "PENDING",
           seq: int = 0, **extra) -> None:
    item = {
        "planDate": plan_date,
        "sk": f"agent#{vid}#{seq}",
        "vehicleId": vid,
        "vin": f"VIN-{vid}",
        "kind": "agent",
        "status": status,
        "planHash": "h",
        "startAt": _iso(start),
        "endAt":   _iso(end),
    }
    item.update(extra)
    plan.put_item(Item=plan_store.to_ddb(item))


def _drive(plan, vid: str, plan_date: str, start: datetime.datetime,
           end: datetime.datetime, status: str = "PENDING",
           seq: int = 0, **extra) -> None:
    item = {
        "planDate": plan_date,
        "sk": f"drive#{vid}#{seq}",
        "vehicleId": vid,
        "vin": f"VIN-{vid}",
        "kind": "drive",
        "mode": "fwe",
        "status": status,
        "planHash": "h",
        "startAt": _iso(start),
        "endAt":   _iso(end),
        "trips": planner.TRIPS_PER_DRIVE_ITEM,
        "safetyRate": 0.02,
    }
    item.update(extra)
    plan.put_item(Item=plan_store.to_ddb(item))


class _LogStarter:
    def __init__(self) -> None:
        self.ensure_calls: list[dict] = []
        self.drive_calls:  list[dict] = []

    def ensure_agent(self, item: dict) -> dict:
        self.ensure_calls.append(dict(item))
        return {"ok": True, "taskArn": "arn:test/agent"}

    def start_drive(self, item: dict) -> dict:
        self.drive_calls.append(dict(item))
        return {"ok": True, "simulationId": "sim", "taskArn": "arn:test/sim"}


def _run(now, plan, cov, grd, *, stop_ok=True, stop_raise=False,
         count=lambda: 0, starter=None):
    if starter is None:
        starter = _LogStarter()
    stop_calls: list[dict] = []

    def _stop(cfg):
        stop_calls.append(dict(cfg))
        if stop_raise:
            raise RuntimeError("throttled")

    emitted: list[str] = []
    summary = dispatcher.dispatch(
        now,
        plan_table=plan,
        coverage_table=cov,
        groundings_table=grd,
        starter=starter,
        write_depot_session=lambda _: {"ok": True, "sessionId": "s"},
        stage="test",
        count_fwe_tasks=count,
        stop_agent=_stop,
        emit=emitted.append,
        write_agent_session=lambda _: None,
    )
    return summary, stop_calls, emitted, starter


# ── C-N4 (first bullet): stop path refuses empty vin or vehicleId ─────────────

class TestCN4EmptyVinStopRefused:
    """R2-x1 mutant: remove the empty-id guard → stop_agent called with empty ids.

    Without the guard, _agent_stop receives {vin: "", vehicleId: ""} which the
    lane notes say is treated as a cluster-wide stop.  The test asserts that
    stop_agent is NOT called when vin or vehicleId is empty, and an error is
    emitted.  Removing the guard (mutant) calls stop_agent → assertion fails.
    """

    def test_empty_vin_stop_refused(self, tables):
        plan, cov, grd = tables
        vid = "VH-CN4-A"
        _live(cov, vid)
        d = datetime.datetime(2026, 10, 22, tzinfo=_UTC)
        # Agent is DONE, past its window, but has no vin (empty string)
        _agent(plan, vid, "2026-10-22",
               d.replace(hour=9), d.replace(hour=10),
               status="DONE", vin="")
        now = d.replace(hour=10, minute=5)
        _, stop_calls, emitted, _ = _run(now, plan, cov, grd)
        assert stop_calls == [], (
            "C-N4: stop_agent must NOT be called when vin is empty. "
            "Mutant R2-x1 removes the guard → stop_agent called → fails."
        )
        assert any("empty vin or vehicleId" in e for e in emitted), (
            "C-N4: an error must be emitted when stop is refused due to empty vin."
        )

    def test_empty_vehicle_id_stop_refused(self, tables):
        plan, cov, grd = tables
        vid = "VH-CN4-B"
        _live(cov, vid)
        d = datetime.datetime(2026, 10, 22, tzinfo=_UTC)
        # Agent is DONE, past window; vehicleId set empty via extra override
        item = {
            "planDate": "2026-10-22",
            "sk": f"agent#{vid}#0",
            "vehicleId": "",          # empty
            "vin": f"VIN-{vid}",
            "kind": "agent",
            "status": "DONE",
            "planHash": "h",
            "startAt": _iso(d.replace(hour=9)),
            "endAt":   _iso(d.replace(hour=10)),
        }
        plan.put_item(Item=plan_store.to_ddb(item))
        now = d.replace(hour=10, minute=5)
        _, stop_calls, emitted, _ = _run(now, plan, cov, grd)
        assert stop_calls == [], (
            "C-N4: stop_agent must NOT be called when vehicleId is empty."
        )
        assert any("empty vin or vehicleId" in e for e in emitted), (
            "C-N4: error must be emitted when stop is refused due to empty vehicleId."
        )

    def test_valid_vin_vehicle_id_stop_called(self, tables):
        """Positive control: valid vin+vehicleId → stop IS called."""
        plan, cov, grd = tables
        vid = "VH-CN4-C"
        _live(cov, vid)
        d = datetime.datetime(2026, 10, 22, tzinfo=_UTC)
        _agent(plan, vid, "2026-10-22",
               d.replace(hour=9), d.replace(hour=10), status="DONE")
        now = d.replace(hour=10, minute=5)
        _, stop_calls, _, _ = _run(now, plan, cov, grd)
        assert len(stop_calls) == 1, "Positive control: stop must be called for valid vin+vehicleId."
        assert stop_calls[0]["vin"] == f"VIN-{vid}"


# ── W-N7 (yesterday stop pass): W4-stop-today-only ────────────────────────────

class TestWN7YesterdayStopPass:
    """W4 mutant: if the stop pass only checks today's planDate, a DONE agent from
    yesterday that is past its window is never stopped.

    Mutant W4-stop-today-only: changes ``in (today, yesterday)`` to ``== today``.
    Test asserts that a yesterday DONE agent past its window IS stopped.
    Mutant → stop_calls == 0 → assertion fails.
    """

    def test_yesterday_done_agent_past_window_is_stopped(self, tables):
        plan, cov, grd = tables
        vid = "VH-WN7-Y"
        _live(cov, vid)
        # Yesterday's date
        yesterday = "2026-10-21"
        d = datetime.datetime(2026, 10, 21, tzinfo=_UTC)
        # Agent window: 22:55 yesterday → 00:05 today (past 00:00Z)
        _agent(plan, vid, yesterday,
               d.replace(hour=22, minute=55), d.replace(hour=23, minute=59),
               status="DONE")
        # Dispatch today at 00:30 (agent's endAt = 23:59 yesterday is in the past)
        now = datetime.datetime(2026, 10, 22, 0, 30, tzinfo=_UTC)
        _, stop_calls, _, _ = _run(now, plan, cov, grd)
        assert len(stop_calls) == 1, (
            "W-N7 (yesterday stop): a DONE agent from yesterday that is past its "
            "window must be stopped today.  Mutant W4-stop-today-only removes "
            "yesterday from the planDate check → stop_calls == 0 → fails."
        )
        assert stop_calls[0]["vin"] == f"VIN-{vid}"


# ── W-N7 (same-tick start counter): W5-no-tick-counter ───────────────────────

class TestWN7SameTickCounter:
    """W5 mutant: remove _tick_starts[0] += 1 (or ignore _tick_starts in the check).

    Scenario: count_fwe_tasks returns CLUSTER_FWE_SLOTS - LIVE_TIER_RESERVE_SLOTS - 1
    (= 8).  Two agents try to start on the same tick.  With the counter:
    - Agent 1: running=8 + tick=0 + 1 = 9 ≤ 9 → starts, tick becomes 1.
    - Agent 2: running=8 + tick=1 + 1 = 10 > 9 → deferred.
    Without the counter (mutant):
    - Agent 1: 8 + 0 + 1 = 9 ≤ 9 → starts.
    - Agent 2: 8 + 0 + 1 = 9 ≤ 9 → starts (both start) → cap breached.
    Test asserts ensure_calls == 1 and deferred == 1.
    """

    def test_second_agent_on_same_tick_deferred(self, tables):
        plan, cov, grd = tables
        vid1 = "VH-WN7-T1"
        vid2 = "VH-WN7-T2"
        _live(cov, vid1)
        _live(cov, vid2)
        d = datetime.datetime(2026, 10, 22, 10, 0, tzinfo=_UTC)
        # Both agents start at the same time
        for vid in (vid1, vid2):
            _agent(plan, vid, "2026-10-22",
                   d, d.replace(hour=14))

        # cap = 10 - 1 = 9; running = 8 → room for exactly 1 more
        cap_minus_reserve = CLUSTER_FWE_SLOTS - LIVE_TIER_RESERVE_SLOTS  # 9
        running = cap_minus_reserve - 1                                    # 8

        starter = _LogStarter()
        summary, _, _, _ = _run(d, plan, cov, grd,
                                count=lambda: running,
                                starter=starter)
        assert len(starter.ensure_calls) == 1, (
            "W-N7 (tick counter): with running=8 and 2 agents starting on the same "
            "tick, exactly 1 must start (ensure_calls==1).  Mutant W5-no-tick-counter "
            "removes the counter → both start → ensure_calls==2 → assertion fails."
        )
        assert summary["deferred"] >= 1, (
            "W-N7 (tick counter): the second agent must be deferred, not started."
        )


# ── W-N1: heal pass checks reserve before calling ensure_agent ────────────────

class TestWN1HealPassReservesCheck:
    """W-N1: the heal (ensure) pass must not call ensure_agent when doing so
    would leave fewer than LIVE_TIER_RESERVE_SLOTS free.

    Currently the heal pass has NO reserve check, so with 8 running agents it
    still calls ensure_agent → test fails red on current code.
    Fix: add the reserve check to the ensure pass loop.
    """

    def test_heal_pass_defers_when_at_reserve_limit(self, tables):
        plan, cov, grd = tables
        vid = "VH-WN1-H"
        _live(cov, vid)
        d = datetime.datetime(2026, 10, 22, 10, 0, tzinfo=_UTC)
        # Agent is DONE, within its window (not yet stopped)
        _agent(plan, vid, "2026-10-22",
               d.replace(hour=9, minute=55), d.replace(hour=14),
               status="DONE", attemptId="a")

        # running = CLUSTER_FWE_SLOTS - LIVE_TIER_RESERVE_SLOTS = 9
        # Adding 1 would go to 10 > 9 → should defer, not call ensure_agent
        at_cap = CLUSTER_FWE_SLOTS - LIVE_TIER_RESERVE_SLOTS  # 9

        starter = _LogStarter()
        summary, _, _, _ = _run(
            d, plan, cov, grd,
            count=lambda: at_cap,
            starter=starter,
        )
        assert len(starter.ensure_calls) == 0, (
            "W-N1: heal pass must NOT call ensure_agent when "
            f"running ({at_cap}) + 1 > CLUSTER_FWE_SLOTS - LIVE_TIER_RESERVE_SLOTS "
            f"({CLUSTER_FWE_SLOTS - LIVE_TIER_RESERVE_SLOTS}).  "
            "Without the reserve check, ensure_agent is called → assertion fails."
        )
        assert summary["deferred"] >= 1, (
            "W-N1: a deferred heal must be counted in the deferred metric."
        )

    def test_heal_pass_runs_below_reserve_limit(self, tables):
        """Positive control: below cap, the heal pass calls ensure_agent."""
        plan, cov, grd = tables
        vid = "VH-WN1-OK"
        _live(cov, vid)
        d = datetime.datetime(2026, 10, 22, 10, 0, tzinfo=_UTC)
        _agent(plan, vid, "2026-10-22",
               d.replace(hour=9, minute=55), d.replace(hour=14),
               status="DONE", attemptId="a")
        below_cap = CLUSTER_FWE_SLOTS - LIVE_TIER_RESERVE_SLOTS - 1  # 8
        starter = _LogStarter()
        _run(d, plan, cov, grd, count=lambda: below_cap, starter=starter)
        assert len(starter.ensure_calls) == 1, (
            "Positive control: ensure_agent must be called when running=8 (below cap=9)."
        )


# ── W-N2: failed stop of earlier window must not kill later running window ─────

class TestWN2FailedStopNotKillsLaterWindow:
    """W-N2: when a DONE agent from an earlier window cannot be stopped (it failed
    on a previous tick), and a later agent window for the same vehicle is now DONE
    and active, the earlier item must be marked STOPPED without calling stop_agent.

    Without the fix, the stop pass calls stop_agent({vin, vehicleId}) which is a
    vehicle-scoped stop — it kills the later window's running agent.

    Reproduces probe test_P1b.
    """

    def test_earlier_window_stopped_without_stop_call_when_later_active(self, tables):
        plan, cov, grd = tables
        vid = "VH-WN2"
        _live(cov, vid)
        d = datetime.datetime(2026, 10, 22, tzinfo=_UTC)
        # Earlier window (900): DONE, endAt=10:58, not yet STOPPED (previous stop failed)
        _agent(plan, vid, "2026-10-22",
               d.replace(hour=9), d.replace(hour=10, minute=58),
               status="DONE", seq=900, attemptId="w1")
        # Later window (901): DONE, startAt=11:00 (its window has started by 11:05)
        _agent(plan, vid, "2026-10-22",
               d.replace(hour=11), d.replace(hour=11, minute=40),
               status="DONE", seq=901, attemptId="w2")

        now = d.replace(hour=11, minute=5)
        _, stop_calls, _, _ = _run(now, plan, cov, grd)

        assert stop_calls == [], (
            "W-N2: stop_agent must NOT be called when the earlier window's agent "
            "was already superseded by a later active window.  Without the fix, "
            "the stop pass calls stop_agent({vin, vehicleId}) → kills window 901 "
            "→ assertion fails."
        )
        # The earlier item must now be STOPPED in DDB (marked without calling stop)
        item900 = plan.get_item(
            Key={"planDate": "2026-10-22", "sk": f"agent#{vid}#900"}
        )["Item"]
        assert item900["status"] == "STOPPED", (
            "W-N2: the earlier window item must be marked STOPPED in DDB "
            "even though stop_agent was not called."
        )

    def test_earlier_window_stop_called_when_no_later_window(self, tables):
        """Positive control: no later window → stop_agent IS called normally."""
        plan, cov, grd = tables
        vid = "VH-WN2-PC"
        _live(cov, vid)
        d = datetime.datetime(2026, 10, 22, tzinfo=_UTC)
        _agent(plan, vid, "2026-10-22",
               d.replace(hour=9), d.replace(hour=10, minute=58),
               status="DONE", seq=900, attemptId="w1")
        now = d.replace(hour=11, minute=5)
        _, stop_calls, _, _ = _run(now, plan, cov, grd)
        assert len(stop_calls) == 1, (
            "Positive control: stop_agent must be called when there is no later "
            "active window."
        )


# ── W-N3: agent not stopped while a covered drive is still running ─────────────

class TestWN3NoStopDuringActiveDrive:
    """W-N3: if a drive for the same vehicle is STARTED and its estimated end
    (startedAt + planned_duration + AGENT_TAIL_S) is after now, the agent must
    not be stopped even if its agentStopAt (endAt) has passed.

    Without the fix, the stop pass fires at agentStopAt regardless of whether
    the drive that started late is still running.
    """

    def test_agent_not_stopped_while_drive_still_running(self, tables):
        plan, cov, grd = tables
        vid = "VH-WN3"
        _live(cov, vid)
        d = datetime.datetime(2026, 10, 22, tzinfo=_UTC)
        # Drive planned 10:00-13:00; agent window 09:55-13:05 (tail 300s)
        drive_start = d.replace(hour=10)
        drive_end   = d.replace(hour=13)
        agent_end   = drive_end + datetime.timedelta(seconds=AGENT_TAIL_S)  # 13:05
        _agent(plan, vid, "2026-10-22",
               d.replace(hour=9, minute=55), agent_end,
               status="DONE", seq=0, attemptId="a")
        # Drive started 13 min late: actual end = 10:13 + 3h + 5min = 13:18
        started_at = drive_start + datetime.timedelta(minutes=13)
        _drive(plan, vid, "2026-10-22",
               drive_start, drive_end,
               status="STARTED", seq=0,
               startedAt=_iso(started_at))
        # now = 13:07 (> agent_end=13:05, < drive estimated_end=13:18)
        now = agent_end + datetime.timedelta(minutes=2)  # 13:07
        _, stop_calls, _, _ = _run(now, plan, cov, grd)
        assert stop_calls == [], (
            "W-N3: stop_agent must NOT be called while a drive is STARTED and "
            "its estimated end (startedAt + duration + AGENT_TAIL_S) is after now.  "
            "Without the fix, the agent is stopped at agentStopAt (13:05) even "
            "though the drive ends at 13:18 → assertion fails."
        )

    def test_agent_stopped_after_drive_finishes(self, tables):
        """Positive control: stop IS called once the drive's estimated end has passed."""
        plan, cov, grd = tables
        vid = "VH-WN3-PC"
        _live(cov, vid)
        d = datetime.datetime(2026, 10, 22, tzinfo=_UTC)
        drive_start = d.replace(hour=10)
        drive_end   = d.replace(hour=13)
        agent_end   = drive_end + datetime.timedelta(seconds=AGENT_TAIL_S)
        _agent(plan, vid, "2026-10-22",
               d.replace(hour=9, minute=55), agent_end,
               status="DONE", seq=0, attemptId="a")
        started_at = drive_start + datetime.timedelta(minutes=13)
        _drive(plan, vid, "2026-10-22",
               drive_start, drive_end,
               status="STARTED", seq=0,
               startedAt=_iso(started_at))
        # now = 13:20 (> estimated_end 13:18) → stop IS due
        drive_estimated_end = (
            started_at + (drive_end - drive_start)
            + datetime.timedelta(seconds=AGENT_TAIL_S)
        )  # 13:18
        now = drive_estimated_end + datetime.timedelta(minutes=2)  # 13:20
        _, stop_calls, _, _ = _run(now, plan, cov, grd)
        assert len(stop_calls) == 1, (
            "Positive control: stop_agent must be called once the drive's "
            "estimated end (13:18) has passed (now=13:20)."
        )


# ── W-N3 (multi-tick): late drive keeps its agent until the drive ends ────────

class TestWN3LatedriveAgentStopsAfterDriveEnd:
    """W-N3 (multi-tick): when a drive starts late the dispatcher must not stop
    the agent before the drive's real end (startedAt + planned_duration).

    The old DONE threshold was endAt + 15 min from the *planned* endAt.  For a
    drive delayed > 15 min the drive item is marked DONE before the real end,
    which lifts the stop hold prematurely and stops the agent mid-drive.

    Fix: mark the drive DONE at startedAt + (endAt − startAt) + 15 min when
    startedAt > startAt, so the hold stays active until the drive actually
    finishes.

    Mutant R3-x7: revert _done_after to end_at + 15 min → agent stops before
    drive_end for delays > 15 min → assertion fails.
    """

    @pytest.mark.parametrize("delay_min", [5, 13, 20, 25, 29])
    def test_late_drive_agent_stops_after_drive_end(self, tables, delay_min):
        """Drive 12:00–13:00, agent 11:55–13:05.  Drive starts delay_min late.
        Tick every minute from 13:05; agent must not stop before started+60 min."""
        plan, cov, grd = tables
        vid = f"VH-WN3-MT{delay_min}"
        _live(cov, vid)
        d = datetime.datetime(2026, 10, 22, tzinfo=_UTC)
        S = d.replace(hour=12)
        E = d.replace(hour=13)
        _agent(plan, vid, "2026-10-22",
               S - datetime.timedelta(minutes=5),
               E + datetime.timedelta(minutes=5),
               status="DONE", seq=900, attemptId="a1")
        started_at = S + datetime.timedelta(minutes=delay_min)
        _drive(plan, vid, "2026-10-22", S, E,
               status="STARTED", seq=0,
               startedAt=_iso(started_at),
               simulationId="sim-1", attemptId="d1")

        first_stop: list[datetime.datetime] = []
        t = E + datetime.timedelta(minutes=5)   # 13:05
        while t <= E + datetime.timedelta(minutes=60) and not first_stop:
            tick_now = t
            dispatcher.dispatch(
                tick_now,
                plan_table=plan, coverage_table=cov, groundings_table=grd,
                starter=_LogStarter(),
                write_depot_session=lambda _: {"ok": True, "sessionId": "s"},
                stage="test",
                count_fwe_tasks=lambda: 0,
                stop_agent=lambda cfg, _t=tick_now: first_stop.append(_t),
                emit=lambda _: None,
                write_agent_session=lambda _: None,
            )
            t += datetime.timedelta(minutes=1)

        # The agent keeps its 5-minute tail after the late drive's real end, as a
        # drive on time keeps it after endAt (R3-x7, cycle 3).
        from simulation.live_tier.planner import AGENT_TAIL_S as _TAIL
        drive_end = started_at + (E - S) + datetime.timedelta(seconds=_TAIL)
        assert first_stop, (
            f"W-N3 delay={delay_min}min: agent was never stopped (loop ran to 14:00)."
        )
        assert first_stop[0] >= drive_end, (
            f"W-N3 delay={delay_min}min: agent stopped at {first_stop[0]:%H:%M}, "
            f"which is before the late drive's real end {drive_end:%H:%M}.  "
            "Without the fix the drive is marked DONE at endAt+15min (13:15), "
            "lifting the stop hold before the drive finishes."
        )


# ── S-R3-b: heal restart increments _tick_starts, like a regular start ────────

class TestSR3bHealIncrementsTickStarts:
    """S-R3-b: a heal (ensure_agent) restart must increment _tick_starts, just
    as a new agent start does, so two heals in the same tick cannot both pass
    the ECS-cap reserve check against a stale ECS count.

    Without the increment the second heal sees running + 0 + 1 instead of
    running + 1 + 1, bypassing the reserve when only one slot is free.

    Mutant R3-x6: remove the _tick_starts[0] += 1 from the heal path → both
    agents call ensure_agent on a tick with one free slot → assertion fails.
    """

    def test_second_heal_deferred_when_first_used_last_slot(self, tables):
        """Two in-window DONE agents need healing; ECS has one free slot (cap-1).
        First heal must fire; second must be deferred."""
        plan, cov, grd = tables
        d = datetime.datetime(2026, 10, 22, 10, 0, tzinfo=_UTC)
        for i, vid in enumerate(["VH-SR3B-1", "VH-SR3B-2"]):
            _live(cov, vid)
            _agent(plan, vid, "2026-10-22",
                   d.replace(hour=9, minute=55), d.replace(hour=14),
                   status="DONE", seq=i, attemptId=f"a{i}")

        # running = cap - reserve - 1 = 8; one slot free
        one_free = CLUSTER_FWE_SLOTS - LIVE_TIER_RESERVE_SLOTS - 1  # 8
        starter = _LogStarter()
        summary, _, _, _ = _run(d, plan, cov, grd,
                                count=lambda: one_free, starter=starter)

        assert len(starter.ensure_calls) == 1, (
            "S-R3-b: with one free slot only the first heal must fire.  "
            "Without the tick-starts increment both see 7+0+1=8<=8 and both "
            "call ensure_agent."
        )
        assert summary["deferred"] >= 1, (
            "S-R3-b: the second heal must appear in the deferred counter."
        )

    def test_both_heals_fire_when_two_slots_free(self, tables):
        """Positive control: two free slots → both heals must fire."""
        plan, cov, grd = tables
        d = datetime.datetime(2026, 10, 22, 10, 0, tzinfo=_UTC)
        for i, vid in enumerate(["VH-SR3B-PC1", "VH-SR3B-PC2"]):
            _live(cov, vid)
            _agent(plan, vid, "2026-10-22",
                   d.replace(hour=9, minute=55), d.replace(hour=14),
                   status="DONE", seq=i, attemptId=f"b{i}")

        # running = cap - reserve - 2 = 7; two slots free
        two_free = CLUSTER_FWE_SLOTS - LIVE_TIER_RESERVE_SLOTS - 2  # 7
        starter = _LogStarter()
        _run(d, plan, cov, grd, count=lambda: two_free, starter=starter)

        assert len(starter.ensure_calls) == 2, (
            "Positive control: two free slots → both agents must be healed."
        )


class TestWN2LastWindowStillStopped:
    """R3-x5 (cycle 3): only a LATER window supersedes an earlier one. When both of a
    car's windows have ended, the last one must still send its stop, or the agent is
    left running with every item STOPPED (an orphan the alarm then has to find)."""

    def test_last_ended_window_sends_its_stop(self, tables):
        plan, cov, grd = tables
        vid = "VH-WN2-LAST"
        _live(cov, vid)
        d = datetime.datetime(2026, 10, 22, tzinfo=_UTC)
        _agent(plan, vid, "2026-10-22", d.replace(hour=9), d.replace(hour=10, minute=58),
               status="DONE", seq=900, attemptId="w1")
        _agent(plan, vid, "2026-10-22", d.replace(hour=11), d.replace(hour=11, minute=40),
               status="DONE", seq=901, attemptId="w2")
        now = d.replace(hour=12)
        _, stop_calls, _, _ = _run(now, plan, cov, grd)
        assert len(stop_calls) == 1, (
            f"the car's last ended window must send exactly one stop, got {stop_calls}")
        for seq in (900, 901):
            item = plan.get_item(Key={"planDate": "2026-10-22",
                                      "sk": f"agent#{vid}#{seq}"})["Item"]
            assert item["status"] == "STOPPED", item
