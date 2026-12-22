# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for dispatcher.py — task 6.3.

Mutation log (recorded in /tmp/2026-10-04-cms-adp-convergence-stage2-g6-b2mut/mutants.md):
  M1 skip claim (start without it)          → test_duplicate_invocation_starts_drive_once
  M2 drop refresh-window check (agent)      → test_no_fwe_start_inside_refresh_window
  M3 drop live-interval check               → test_no_live_interval_skipped_starter_not_called
  M4 MISSED threshold 300 min               → test_missed_after_30_minutes_counted
"""
from __future__ import annotations

import datetime
import importlib
import json
import os
import sys
from typing import Any

import boto3
import pytest
from moto import mock_aws

# ── path setup ────────────────────────────────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_LIVE_TIER = os.path.dirname(_HERE)
sys.path.insert(0, os.path.dirname(os.path.dirname(_LIVE_TIER)))  # services/

dispatcher = importlib.import_module("simulation.live_tier.dispatcher")
plan_store = importlib.import_module("simulation.live_tier.plan_store")

_UTC = datetime.timezone.utc


_GROUNDINGS_TABLE = "cms-test-storage-vehicle-groundings"


def _make_groundings_table(ddb: Any, name: str) -> Any:
    """The vehicle-groundings table with storage_stack.py's key schema and open index."""
    table = ddb.create_table(
        TableName=name,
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
    table.meta.client.get_waiter("table_exists").wait(TableName=name)
    return table


def _groundings() -> Any:
    return boto3.resource("dynamodb", region_name="us-east-1").Table(_GROUNDINGS_TABLE)


# ── fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def fake_aws_creds(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.fixture()
def tables():
    """Plan table and coverage table under a single moto mock_aws context."""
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
        plan.meta.client.get_waiter("table_exists").wait(
            TableName="cms-test-storage-live-plan"
        )
        coverage.meta.client.get_waiter("table_exists").wait(
            TableName="cms-test-storage-record-coverage"
        )
        # Every dispatch() reads groundings; an empty table means "no vehicle grounded".
        _make_groundings_table(ddb, _GROUNDINGS_TABLE)
        yield plan, coverage


# ── helpers ───────────────────────────────────────────────────────────────────

def _iso(ts: datetime.datetime) -> str:
    return ts.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _add_live_interval(coverage_table: Any, vehicle_id: str, from_date: str) -> None:
    coverage_table.put_item(Item={
        "vehicleId": vehicle_id,
        "coverageKey": f"live#{from_date}",
        "fromDate": from_date,
    })


def _put(plan_table: Any, item: dict) -> None:
    plan_table.put_item(Item=plan_store.to_ddb(item))


def _make_drive(
    vehicle_id: str,
    now: datetime.datetime,
    *,
    offset_min: int = 0,
    mode: str = "mqtt_direct",
    status: str = "PENDING",
    attempt_id: str | None = None,
    started_at: str | None = None,
    simulation_id: str | None = None,
    trips: int | None = None,
    safety_rate: float | None = None,
) -> dict:
    from simulation.live_tier.planner import TRIPS_PER_DRIVE_ITEM  # noqa: PLC0415
    plan_date = now.astimezone(_UTC).date().isoformat()
    start = now + datetime.timedelta(minutes=offset_min)
    end = start + datetime.timedelta(hours=1)
    item: dict = {
        "planDate": plan_date,
        "sk": f"{vehicle_id}#001",
        "vehicleId": vehicle_id,
        "kind": "drive",
        "mode": mode,
        "status": status,
        "planHash": "testhash",
        "startAt": _iso(start),
        "endAt": _iso(end),
        # B3: planner always writes these; tests use real-shape items.
        "trips": TRIPS_PER_DRIVE_ITEM if trips is None else trips,
        "safetyRate": 0.02 if safety_rate is None else safety_rate,
    }
    if attempt_id:
        item["attemptId"] = attempt_id
    if started_at:
        item["startedAt"] = started_at
    if simulation_id:
        item["simulationId"] = simulation_id
    return item


def _make_agent(vehicle_id: str, plan_date: str) -> dict:
    d = datetime.date.fromisoformat(plan_date)
    day_start = datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC)
    day_end = day_start + datetime.timedelta(days=1)
    return {
        "planDate": plan_date,
        "sk": f"{vehicle_id}#000",
        "vehicleId": vehicle_id,
        "kind": "agent",
        "status": "PENDING",
        "planHash": "agenthash",
        "startAt": _iso(day_start),
        "endAt": _iso(day_end),
    }


def _make_depot(vehicle_id: str, now: datetime.datetime, *, offset_min: int = 0) -> dict:
    """Create a depot_session item whose endAt = now + offset_min minutes."""
    plan_date = now.astimezone(_UTC).date().isoformat()
    end = now + datetime.timedelta(minutes=offset_min)
    start = end - datetime.timedelta(hours=1)
    return {
        "planDate": plan_date,
        "sk": f"{vehicle_id}#002",
        "vehicleId": vehicle_id,
        "kind": "depot_session",
        "status": "PENDING",
        "planHash": "depothash",
        "startAt": _iso(start),
        "endAt": _iso(end),
    }


class FakeStarter:
    def __init__(
        self,
        *,
        ok: bool = True,
        sim_id: str = "sim-001",
        task_arn: str = "arn:aws:ecs:us-east-1:123456789012:task/sim-001",
    ):
        self.ok = ok
        self.sim_id = sim_id
        self.task_arn = task_arn
        self.ensure_calls: list[dict] = []
        self.drive_calls: list[dict] = []

    def ensure_agent(self, item: dict) -> dict:
        self.ensure_calls.append(dict(item))
        if self.ok:
            return {"ok": True, "taskArn": self.task_arn}
        return {"ok": False, "reason": "ecs error"}

    def start_drive(self, item: dict) -> dict:
        self.drive_calls.append(dict(item))
        if self.ok:
            return {"ok": True, "simulationId": self.sim_id, "taskArn": self.task_arn}
        return {"ok": False, "reason": "start failed"}


def _run(
    now: datetime.datetime,
    plan_table: Any,
    coverage_table: Any,
    *,
    starter: Any | None = None,
    depot_fn=None,
    stage: str = "test",
    groundings_table: Any | None = None,
) -> tuple[dict, list[str]]:
    """Thin wrapper: returns (summary, emitted_lines)."""
    emitted: list[str] = []
    if groundings_table is None:
        groundings_table = _groundings()
    if starter is None:
        starter = FakeStarter()
    if depot_fn is None:
        def depot_fn(_item):
            return {"ok": True, "sessionId": "ses-default"}
    summary = dispatcher.dispatch(
        now,
        plan_table=plan_table,
        coverage_table=coverage_table,
        groundings_table=groundings_table,
        starter=starter,
        write_depot_session=depot_fn,
        stage=stage,
        count_fwe_tasks=lambda: 0,
        emit=emitted.append,
    )
    return summary, emitted


# ── tests ─────────────────────────────────────────────────────────────────────

def test_duplicate_invocation_starts_drive_once(tables):
    """Two dispatch calls at the same `now` start a drive item exactly once.

    Mutation guard M1: if claim() is skipped, the item stays PENDING after the
    first call so start_drive is invoked again on the second call → len == 2.
    """
    plan, coverage = tables
    vid = "VH-DEDUP-01"
    now = datetime.datetime(2026, 10, 4, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    _put(plan, _make_drive(vid, now, offset_min=0))

    starter = FakeStarter()
    _run(now, plan, coverage, starter=starter)
    _run(now, plan, coverage, starter=starter)

    assert len(starter.drive_calls) == 1


def test_no_fwe_start_inside_refresh_window(tables):
    """No FWE start (agent or fwe drive) inside 07:45-08:30 UTC; both start at 08:31.

    Mutation guard M2: if the refresh-window check is dropped, the agent is
    claimed at 08:20 and ensure_calls == 1 after the first dispatch, failing
    the ``assert len(starter.ensure_calls) == 0`` assertion.
    """
    plan, coverage = tables
    vid_agent = "VH-FWE-AGENT"
    vid_drive = "VH-FWE-DRIVE"
    today = "2026-10-04"

    _add_live_interval(coverage, vid_agent, "2026-10-01")
    _add_live_interval(coverage, vid_drive, "2026-10-01")

    _put(plan, _make_agent(vid_agent, today))
    # Drive startAt inside the window; at 08:20 it is active and not yet MISSED.
    _put(plan, {
        "planDate": today,
        "sk": f"{vid_drive}#001",
        "vehicleId": vid_drive,
        "kind": "drive",
        "mode": "fwe",
        "status": "PENDING",
        "planHash": "fwehash",
        "startAt": "2026-10-04T08:20:00Z",
        "endAt": "2026-10-04T09:20:00Z",
        "trips": 1,
        "safetyRate": 0.02,
    })

    # ── inside window: 08:20 UTC ──────────────────────────────────────────────
    inside = datetime.datetime(2026, 10, 4, 8, 20, 0, tzinfo=_UTC)
    starter = FakeStarter()
    summary_in, _ = _run(inside, plan, coverage, starter=starter)
    assert len(starter.ensure_calls) == 0, "agent must NOT start inside refresh window"
    assert len(starter.drive_calls) == 0, "fwe drive must NOT start inside refresh window"
    assert summary_in["deferred"] == 1

    # ── outside window: 08:31 UTC ─────────────────────────────────────────────
    outside = datetime.datetime(2026, 10, 4, 8, 31, 0, tzinfo=_UTC)
    summary_out, _ = _run(outside, plan, coverage, starter=starter)
    assert len(starter.ensure_calls) == 1, "agent must start after refresh window"
    assert len(starter.drive_calls) == 1, "fwe drive must start after refresh window"


def test_missed_after_30_minutes_counted(tables):
    """Drive PENDING 30+ min past startAt → MISSED with plannedNotStarted counted.

    Mutation guard M4: if the threshold is 300 min, a 31-min-late item is not
    MISSED → summary["missed"] == 0, failing the assertion.
    """
    plan, coverage = tables
    vid = "VH-MISS-01"
    now = datetime.datetime(2026, 10, 4, 12, 0, 0, tzinfo=_UTC)
    start = now - datetime.timedelta(minutes=31)
    plan_date = now.date().isoformat()

    _add_live_interval(coverage, vid, "2026-10-01")
    _put(plan, {
        "planDate": plan_date,
        "sk": f"{vid}#001",
        "vehicleId": vid,
        "kind": "drive",
        "mode": "mqtt_direct",
        "status": "PENDING",
        "planHash": "misshash",
        "startAt": _iso(start),
        "endAt": _iso(start + datetime.timedelta(hours=1)),
    })

    starter = FakeStarter()
    summary, _ = _run(now, plan, coverage, starter=starter)

    assert summary["missed"] == 1
    assert summary["plannedNotStarted"] == 1
    assert len(starter.drive_calls) == 0

    row = plan.get_item(Key={"planDate": plan_date, "sk": f"{vid}#001"})["Item"]
    assert row["status"] == "MISSED"


def test_no_live_interval_skipped_starter_not_called(tables):
    """Vehicle with no open live interval → SKIPPED; starter never called.

    Mutation guard M3: if the live-interval check is dropped, start_drive is
    called → len(drive_calls) == 1, failing the assertion.
    """
    plan, coverage = tables
    vid = "VH-NOLIV-01"
    now = datetime.datetime(2026, 10, 4, 10, 0, 0, tzinfo=_UTC)
    # No live interval added for this vehicle.

    item = _make_drive(vid, now, offset_min=0)
    _put(plan, item)

    starter = FakeStarter()
    _run(now, plan, coverage, starter=starter)

    assert len(starter.drive_calls) == 0

    row = plan.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert row["status"] == "SKIPPED"
    assert row["markReason"] == "no open live interval"


def test_failed_start_sets_failed_with_reason(tables):
    """starter.start_drive returning ok=False → item FAILED with failureReason."""
    plan, coverage = tables
    vid = "VH-FAIL-01"
    now = datetime.datetime(2026, 10, 4, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    item = _make_drive(vid, now, offset_min=0)
    _put(plan, item)

    starter = FakeStarter(ok=False)
    _run(now, plan, coverage, starter=starter)

    row = plan.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert row["status"] == "FAILED"
    assert "start failed" in row.get("failureReason", "")


def test_depot_session_written_once_at_end_at(tables):
    """depot_session fires once when now >= endAt; second dispatch is a no-op."""
    plan, coverage = tables
    vid = "VH-DEPOT-01"
    now = datetime.datetime(2026, 10, 4, 23, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")

    depot_calls: list[dict] = []

    def depot_fn(item: dict) -> dict:
        depot_calls.append(dict(item))
        return {"ok": True, "sessionId": "ses-depot-001"}

    item = _make_depot(vid, now, offset_min=0)  # endAt == now
    _put(plan, item)

    _run(now, plan, coverage, depot_fn=depot_fn)
    _run(now, plan, coverage, depot_fn=depot_fn)

    assert len(depot_calls) == 1

    row = plan.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert row["status"] == "DONE"
    assert row.get("sessionId") == "ses-depot-001"


def test_emf_line_parses_and_timestamp_matches(tables):
    """Emitted line is valid JSON; Timestamp equals now in milliseconds."""
    plan, coverage = tables
    now = datetime.datetime(2026, 10, 4, 10, 0, 0, tzinfo=_UTC)

    emitted: list[str] = []
    dispatcher.dispatch(
        now,
        plan_table=plan,
        coverage_table=coverage,
        groundings_table=_groundings(),
        starter=FakeStarter(),
        write_depot_session=lambda _: {"ok": True, "sessionId": "x"},
        stage="staging",
        count_fwe_tasks=lambda: 0,
        emit=emitted.append,
    )

    assert len(emitted) == 1
    parsed = json.loads(emitted[0])

    expected_ms = int(now.timestamp() * 1000)
    assert parsed["Timestamp"] == expected_ms
    assert parsed["_aws"]["Timestamp"] == expected_ms
    assert parsed["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "CMS/LiveTier"
    assert parsed["_aws"]["CloudWatchMetrics"][0]["Dimensions"] == [["Stage"]]
    assert parsed["Stage"] == "staging"
    assert parsed["Runs"] == 1



# ── architect additions (2026-10-10): isolation, retryable release, values hygiene ──

class _ExplodingThenOkStarter(FakeStarter):
    """Raises on the first vehicle's drive, succeeds on every other."""

    def start_drive(self, item: dict) -> dict:
        self.drive_calls.append(dict(item))
        if item["vehicleId"] == "VEH-BOOM":
            raise RuntimeError("simulated start crash")
        return {"ok": True, "simulationId": "sim-ok", "taskArn": self.task_arn}


def test_one_failing_item_does_not_stop_the_others(tables):
    """An exception on one item is counted and logged; later items still start."""
    plan_table, coverage_table = tables
    now = datetime.datetime(2026, 10, 12, 15, 0, tzinfo=_UTC)
    for vid in ("VEH-BOOM", "VEH-OK"):
        _add_live_interval(coverage_table, vid, "2026-10-01")
        item = _make_drive(vid, now, offset_min=-1)
        item["sk"] = f"{vid}#001"
        _put(plan_table, item)
    starter = _ExplodingThenOkStarter()
    summary, emitted = _run(now, plan_table, coverage_table, starter=starter)
    assert [c["vehicleId"] for c in starter.drive_calls] == ["VEH-BOOM", "VEH-OK"]
    ok_row = plan_store.query_items(plan_table, "2026-10-12")
    ok_row = next(r for r in ok_row if r["vehicleId"] == "VEH-OK")
    assert ok_row["status"] == "STARTED" and ok_row["simulationId"] == "sim-ok"
    assert summary["failed"] >= 1
    assert any('"liveTierItemError"' in line and "VEH-BOOM" in line for line in emitted)


class _RetryableOnceStarter(FakeStarter):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def start_drive(self, item: dict) -> dict:
        self.calls += 1
        self.drive_calls.append(dict(item))
        if self.calls == 1:
            return {"ok": False, "retryable": True, "reason": "No ECS instances available"}
        return {"ok": True, "simulationId": "sim-2", "taskArn": self.task_arn}


def test_retryable_start_failure_returns_to_pending_and_starts_next_run(tables):
    """A 503-style retryable failure releases the claim; the next run starts it once."""
    plan_table, coverage_table = tables
    now = datetime.datetime(2026, 10, 12, 15, 0, tzinfo=_UTC)
    _add_live_interval(coverage_table, "VEH-R", "2026-10-01")
    _put(plan_table, _make_drive("VEH-R", now, offset_min=-1))
    starter = _RetryableOnceStarter()
    _run(now, plan_table, coverage_table, starter=starter)
    row = plan_store.query_items(plan_table, "2026-10-12")[0]
    assert row["status"] == "PENDING" and "attemptId" not in row
    _run(now + datetime.timedelta(minutes=5), plan_table, coverage_table, starter=starter)
    row = plan_store.query_items(plan_table, "2026-10-12")[0]
    assert row["status"] == "STARTED" and row["simulationId"] == "sim-2"
    assert starter.calls == 2


def test_started_fields_update_uses_every_expression_value():
    """DynamoDB rejects unused ExpressionAttributeValues; moto does not, so check the call."""
    calls = []

    class _Tbl:
        class meta:
            class client:
                class exceptions:
                    ConditionalCheckFailedException = RuntimeError

        def update_item(self, **kw):
            calls.append(kw)

    dispatcher._update_started_fields(_Tbl(), {"planDate": "2026-10-12", "sk": "V#001"},
                                      attempt_id="a-1", simulation_id="s-1", task_arn="arn:x")
    kw = calls[0]
    import re
    for placeholder in kw["ExpressionAttributeValues"]:
        # Whole-token match: ":a" must not count as used because ":arn" is.
        used = re.search(re.escape(placeholder) + r"(?![A-Za-z0-9_])", kw["UpdateExpression"])
        assert used, (
            f"{placeholder} is never used in {kw['UpdateExpression']!r}; DynamoDB refuses the call")



# ── W2: heal pass takes a conditional lease; two concurrent invocations call
# ensure_agent at most once ──────────────────────────────────────────────────

def test_w2_heal_pass_calls_ensure_agent_once_for_concurrent_dispatch(tables):
    """Two dispatch invocations at the same now call ensure_agent exactly once.

    W2 fix test: before the fix the heal pass had no conditional write, so
    two concurrent Lambda invocations (async retry, duplicate Scheduler
    delivery) each called ensure_agent, risking double-start or agent
    replacement.  After the fix, the second invocation loses the
    conditional SET healAt write and skips ensure_agent.

    Without the fix, ensure_calls == 2 after two dispatch calls at the
    same now, failing the ``assert len(starter.ensure_calls) == 1`` assertion.
    """
    plan_table, coverage_table = tables
    today = "2026-10-12"
    vid = "VH-HEAL-01"
    _add_live_interval(coverage_table, vid, "2026-10-01")

    # Write an agent item that is already DONE (heal-pass precondition).
    agent = _make_agent(vid, today)
    agent["status"] = "DONE"
    agent["attemptId"] = "heal-attempt-1"
    _put(plan_table, agent)

    # now is within the agent's window (midnight-to-midnight UTC on today).
    now = datetime.datetime(2026, 10, 12, 14, 0, 0, tzinfo=_UTC)

    starter = FakeStarter()

    # First invocation: wins the conditional lease → ensure_agent called.
    _run(now, plan_table, coverage_table, starter=starter)
    assert len(starter.ensure_calls) == 1, (
        "first dispatch invocation must call ensure_agent once"
    )

    # Second invocation at the same now: healAt < cutoff is False (healAt==now,
    # cutoff is now-4min), so condition fails → ensure_agent NOT called again.
    _run(now, plan_table, coverage_table, starter=starter)
    assert len(starter.ensure_calls) == 1, (
        "[W2] second concurrent invocation must NOT call ensure_agent again "
        "(conditional lease prevents double-start)"
    )



# ── W5: 30-minute miss boundary pinned at the second level ───────────────────

def test_w5_miss_boundary_pinned_29s59_starts_30m00_missed(tables):
    """Drive 29m59s late is NOT missed; drive exactly 30m00s late IS missed.

    W5 fix test: the existing test only asserts 31 minutes late.  Any
    threshold in [12, 31] minutes would pass it.  This test pins the
    boundary at the second level.

    Without the boundary at exactly 30 minutes:
    - A threshold of 29m: the 29m59s item would be MISSED, failing
      assert status == 'STARTED' (or 'PENDING').
    - A threshold of 31m: the 30m00s item would NOT be MISSED, failing
      assert status == 'MISSED'.
    """
    plan_table, coverage_table = tables
    now = datetime.datetime(2026, 10, 12, 12, 0, 0, tzinfo=_UTC)
    plan_date = now.date().isoformat()

    vid_late = "VH-NEAR-MISS"    # 29 min 59 s late — must NOT be missed
    vid_miss = "VH-EXACT-MISS"   # exactly 30 min late — must be MISSED

    for vid in (vid_late, vid_miss):
        _add_live_interval(coverage_table, vid, "2026-10-01")

    # 29 min 59 s past startAt
    start_near = now - datetime.timedelta(minutes=29, seconds=59)
    _put(plan_table, {
        "planDate": plan_date,
        "sk": f"{vid_late}#001",
        "vehicleId": vid_late,
        "kind": "drive",
        "mode": "mqtt_direct",
        "status": "PENDING",
        "planHash": "near",
        "startAt": _iso(start_near),
        "endAt": _iso(start_near + datetime.timedelta(hours=1)),
    })

    # Exactly 30 min past startAt
    start_exact = now - datetime.timedelta(minutes=30)
    _put(plan_table, {
        "planDate": plan_date,
        "sk": f"{vid_miss}#001",
        "vehicleId": vid_miss,
        "kind": "drive",
        "mode": "mqtt_direct",
        "status": "PENDING",
        "planHash": "exact",
        "startAt": _iso(start_exact),
        "endAt": _iso(start_exact + datetime.timedelta(hours=1)),
    })

    starter = FakeStarter()
    summary, _ = _run(now, plan_table, coverage_table, starter=starter)

    near_row = plan_table.get_item(Key={"planDate": plan_date, "sk": f"{vid_late}#001"})["Item"]
    miss_row = plan_table.get_item(Key={"planDate": plan_date, "sk": f"{vid_miss}#001"})["Item"]

    assert near_row["status"] != "MISSED", (
        f"[W5] drive 29m59s late must NOT be MISSED (got {near_row['status']!r}); "
        "boundary should be >= 30 min"
    )
    assert miss_row["status"] == "MISSED", (
        f"[W5] drive exactly 30m00s late must be MISSED (got {miss_row['status']!r})"
    )
    assert summary["missed"] == 1



# ── Item 1: depot session gate — do not write session when a drive did not run ─

def test_depot_session_skipped_if_drive_did_not_run(tables):
    """PENDING depot_session SKIPPED when any same-vehicle drive did not run.

    Gate: scan raw_items for the vehicle's drives on the same planDate.
    FAILED or MISSED → SKIPPED('a planned drive did not run'), no depot write.
    DONE or STARTED+simulationId → depot proceeds normally.
    """
    plan_table, coverage_table = tables
    now = datetime.datetime(2026, 10, 12, 23, 0, 0, tzinfo=_UTC)
    plan_date = "2026-10-12"

    def _add_pair(vid: str, drive_status: str, sim_id: str | None = None) -> None:
        _add_live_interval(coverage_table, vid, "2026-10-01")
        drive: dict = {
            "planDate": plan_date,
            "sk": f"{vid}#001",
            "vehicleId": vid,
            "kind": "drive",
            "mode": "mqtt_direct",
            "status": drive_status,
            "planHash": "ph",
            "startAt": "2026-10-12T10:00:00Z",
            "endAt": "2026-10-12T11:00:00Z",
        }
        if drive_status == "STARTED":
            drive["attemptId"] = "att-1"
            drive["startedAt"] = "2026-10-12T10:00:00Z"
        if sim_id:
            drive["simulationId"] = sim_id
        _put(plan_table, drive)
        _put(plan_table, {
            "planDate": plan_date,
            "sk": f"{vid}#002",
            "vehicleId": vid,
            "kind": "depot_session",
            "status": "PENDING",
            "planHash": "ph",
            "startAt": "2026-10-12T22:00:00Z",
            "endAt": "2026-10-12T22:30:00Z",
        })

    vid_failed = "VH-DPGATE-FAIL"
    vid_missed = "VH-DPGATE-MISS"
    vid_done   = "VH-DPGATE-DONE"
    vid_strt   = "VH-DPGATE-STRT"  # STARTED with simulationId counts as run
    vid_nosim  = "VH-DPGATE-NOSIM"  # STARTED with no simulationId: never started (review c2)

    _add_pair(vid_failed, "FAILED")
    _add_pair(vid_missed, "MISSED")
    _add_pair(vid_done,   "DONE")
    _add_pair(vid_strt,   "STARTED", sim_id="sim-001")
    _add_pair(vid_nosim,  "STARTED")

    depot_calls: list[str] = []

    def depot_fn(item: dict) -> dict:
        depot_calls.append(item["vehicleId"])
        return {"ok": True, "sessionId": "ses-ok"}

    _run(now, plan_table, coverage_table, depot_fn=depot_fn)

    def _depot_status(vid: str) -> str:
        return plan_table.get_item(
            Key={"planDate": plan_date, "sk": f"{vid}#002"}
        )["Item"]["status"]

    # Drives that did not run → depot SKIPPED, no depot_fn call
    for vid in (vid_failed, vid_missed, vid_nosim):
        s = _depot_status(vid)
        assert s == "SKIPPED", f"{vid}: expected SKIPPED, got {s!r}"
        row = plan_table.get_item(
            Key={"planDate": plan_date, "sk": f"{vid}#002"}
        )["Item"]
        assert row.get("markReason") == "a planned drive did not run"
        assert vid not in depot_calls, f"{vid}: depot_fn must not be called"

    # Drives that ran → depot DONE, depot_fn called
    for vid in (vid_done, vid_strt):
        s = _depot_status(vid)
        assert s == "DONE", f"{vid}: expected DONE, got {s!r}"
        assert vid in depot_calls, f"{vid}: depot_fn must be called"



# ── Item 2: B2-W2 — heal step catches any exception; EMF always emitted ───────

class _ThrottlingOnFirstHealTable:
    """Wraps a moto DynamoDB table; raises ThrottlingException on the first
    heal-lease update_item (identified by 'healAt' in UpdateExpression)."""

    def __init__(self, real_table: Any) -> None:
        self._t = real_table
        self._heal_calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._t, name)

    def update_item(self, **kwargs: Any) -> Any:
        if "healAt" in kwargs.get("UpdateExpression", ""):
            self._heal_calls += 1
            if self._heal_calls == 1:
                import botocore.exceptions
                raise botocore.exceptions.ClientError(
                    {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}},
                    "UpdateItem",
                )
        return self._t.update_item(**kwargs)


def test_w2_heal_non_ccf_error_emits_emf_and_heals_next_agent(tables):
    """ThrottlingException on the first heal lease: EMF still emitted, second agent healed.

    B2-W2 fix: the per-agent heal step (lease + ensure_agent) must catch any
    Exception, not only ConditionalCheckFailedException.  A non-CCF error must
    emit liveTierHealError, count in Failed, continue to the next agent, and
    not prevent the final EMF line from being printed.

    On the OLD code a ThrottlingException escapes dispatch(), so no EMF is
    emitted at all — the outer 'CMS/LiveTier' assertion fails.
    """
    plan_table, coverage_table = tables
    today = "2026-10-12"
    vid1 = "VH-HEAL-THRTLE-01"
    vid2 = "VH-HEAL-THRTLE-02"

    for vid in (vid1, vid2):
        _add_live_interval(coverage_table, vid, "2026-10-01")
        agent = _make_agent(vid, today)
        agent["status"] = "DONE"
        agent["attemptId"] = f"att-{vid}"
        _put(plan_table, agent)

    now = datetime.datetime(2026, 10, 12, 14, 0, 0, tzinfo=_UTC)
    wrapped = _ThrottlingOnFirstHealTable(plan_table)

    starter = FakeStarter()
    emitted: list[str] = []
    summary = dispatcher.dispatch(
        now,
        plan_table=wrapped,
        coverage_table=coverage_table,
        groundings_table=_groundings(),
        starter=starter,
        write_depot_session=lambda _: {"ok": True, "sessionId": "x"},
        stage="test",
        count_fwe_tasks=lambda: 0,
        emit=emitted.append,
    )

    # EMF line must always be emitted even after a heal exception
    emf_lines = [l for l in emitted if '"CMS/LiveTier"' in l]
    assert len(emf_lines) == 1, "EMF line must be emitted regardless of heal errors"

    # The throttled first agent counted in Failed
    assert summary["failed"] >= 1

    # The second agent was still healed
    assert len(starter.ensure_calls) >= 1, "second agent must still be healed"
    healed_vids = [c["vehicleId"] for c in starter.ensure_calls]
    assert vid2 in healed_vids, f"vid2 must be healed; healed={healed_vids}"

    # A liveTierHealError line was emitted for the throttled agent
    assert any(
        "liveTierHealError" in l and vid1 in l for l in emitted
    ), "liveTierHealError must be logged for the throttled agent"



# ── Item 3: B2-W3 — STARTED drive boundary tests + raised start_drive ─────────

def test_w3_started_drive_with_sim_id_boundary(tables):
    """STARTED+simulationId: stays STARTED at endAt+14m59s, DONE at endAt+15m00s.

    B2-W3: neither transition out of STARTED was exercised.
    Without the fix (e.g. threshold changed to 1500 min) the endAt+15m case
    would not advance to DONE, failing the 'DONE' assertion.
    """
    plan_table, coverage_table = tables
    plan_date = "2026-10-12"
    vid = "VH-W3-SIMID"
    _add_live_interval(coverage_table, vid, "2026-10-01")

    end_at = datetime.datetime(2026, 10, 12, 12, 0, 0, tzinfo=_UTC)
    start_at = end_at - datetime.timedelta(hours=1)
    attempt_id = "att-w3"

    drive = {
        "planDate": plan_date,
        "sk": f"{vid}#001",
        "vehicleId": vid,
        "kind": "drive",
        "mode": "mqtt_direct",
        "status": "STARTED",
        "planHash": "ph",
        "attemptId": attempt_id,
        "startedAt": _iso(start_at),
        "simulationId": "sim-w3",
        "startAt": _iso(start_at),
        "endAt": _iso(end_at),
    }

    # ── endAt + 14m59s: item must stay STARTED ────────────────────────────────
    _put(plan_table, drive)
    just_before = end_at + datetime.timedelta(minutes=14, seconds=59)
    _run(just_before, plan_table, coverage_table)
    row = plan_table.get_item(Key={"planDate": plan_date, "sk": f"{vid}#001"})["Item"]
    assert row["status"] == "STARTED", (
        f"[W3] at endAt+14m59s expected STARTED, got {row['status']!r}"
    )

    # ── endAt + 15m00s: item must be DONE ─────────────────────────────────────
    at_15 = end_at + datetime.timedelta(minutes=15)
    _run(at_15, plan_table, coverage_table)
    row = plan_table.get_item(Key={"planDate": plan_date, "sk": f"{vid}#001"})["Item"]
    assert row["status"] == "DONE", (
        f"[W3] at endAt+15m00s expected DONE, got {row['status']!r}"
    )


def test_w3_started_drive_no_sim_id_failed_at_10min(tables):
    """STARTED without simulationId → FAILED 'claimed but no start recorded' at startedAt+10m.

    B2-W3: tests the other exit from STARTED.  Without this path exercised,
    B2-m4 (threshold 1500 min) could survive undetected.
    """
    plan_table, coverage_table = tables
    plan_date = "2026-10-12"
    vid = "VH-W3-NOSIM"
    _add_live_interval(coverage_table, vid, "2026-10-01")

    started_at = datetime.datetime(2026, 10, 12, 10, 0, 0, tzinfo=_UTC)
    attempt_id = "att-nosim"
    drive = {
        "planDate": plan_date,
        "sk": f"{vid}#001",
        "vehicleId": vid,
        "kind": "drive",
        "mode": "mqtt_direct",
        "status": "STARTED",
        "planHash": "ph",
        "attemptId": attempt_id,
        "startedAt": _iso(started_at),
        "startAt": _iso(started_at),
        "endAt": _iso(started_at + datetime.timedelta(hours=1)),
    }
    _put(plan_table, drive)

    at_10 = started_at + datetime.timedelta(minutes=10)
    summary, _ = _run(at_10, plan_table, coverage_table)

    row = plan_table.get_item(Key={"planDate": plan_date, "sk": f"{vid}#001"})["Item"]
    assert row["status"] == "FAILED", (
        f"[W3] at startedAt+10m expected FAILED, got {row['status']!r}"
    )
    assert row.get("failureReason") == "claimed but no start recorded"
    assert summary["failed"] == 1


def test_w3_raised_start_drive_counted_once(tables):
    """start_drive raises → item finished FAILED; counted once; second run is a no-op.

    B2-W3: before the fix, a raised start_drive leaves the item STARTED (claimed
    but not finished).  The outer exception handler counts it Failed once.  Ten
    minutes later the STARTED-no-simulationId path fires and counts it again.
    After the fix: start_drive raising finishes the item FAILED immediately, so
    the second run sees a terminal item and counts 0.
    """
    plan_table, coverage_table = tables
    now = datetime.datetime(2026, 10, 12, 10, 0, 0, tzinfo=_UTC)
    plan_date = "2026-10-12"
    vid = "VH-W3-RAISE"
    _add_live_interval(coverage_table, vid, "2026-10-01")
    _put(plan_table, _make_drive(vid, now, offset_min=-1))

    class _RaisingStarter(FakeStarter):
        def start_drive(self, item: dict) -> dict:
            self.drive_calls.append(dict(item))
            raise RuntimeError("ECS refused")

    starter = _RaisingStarter()
    summary1, _ = _run(now, plan_table, coverage_table, starter=starter)

    row = plan_table.get_item(
        Key={"planDate": plan_date, "sk": f"{vid}#001"}
    )["Item"]
    # After the fix: item is FAILED (finished inside _process_item)
    assert row["status"] == "FAILED", (
        f"[W3] item must be FAILED after raised start_drive, got {row['status']!r}"
    )
    assert row.get("failureReason") == "RuntimeError"
    assert summary1["failed"] == 1

    # Second run 15 min later: terminal item, nothing counted
    summary2, _ = _run(
        now + datetime.timedelta(minutes=15), plan_table, coverage_table, starter=starter
    )
    assert summary2["failed"] == 0, (
        f"[W3] second run must not re-count the already-FAILED item, got failed={summary2['failed']}"
    )
    assert len(starter.drive_calls) == 1, "start_drive called only once"



# ── B-M5: PENDING agent item dispatched twice calls ensure_agent exactly once ─

def test_m5_pending_agent_concurrent_reads_ensure_agent_once(tables, monkeypatch):
    """Two dispatcher invocations that both READ the agent item as PENDING (a Lambda
    async retry or a duplicate Scheduler delivery overlapping the first run) call
    ensure_agent exactly once: the conditional claim lets only one of them through.

    Review c2 (architect): the previous version ran the second dispatch after the
    first had already written DONE, so the item loop skipped it as terminal and the
    claim was never contended; mutant `claim(...) or True` survived it. Here the
    second run is given the stale PENDING snapshot, as a concurrent reader would be.
    """
    plan_table, coverage_table = tables
    today = "2026-10-12"
    vid = "VH-M5-AGENT"
    _add_live_interval(coverage_table, vid, "2026-10-01")
    _put(plan_table, _make_agent(vid, today))
    now = datetime.datetime(2026, 10, 12, 10, 0, 0, tzinfo=_UTC)
    stale = {d: plan_store.query_items(plan_table, d) for d in (today, "2026-10-11")}
    starter = FakeStarter()

    _run(now, plan_table, coverage_table, starter=starter)
    assert len(starter.ensure_calls) == 1
    # The heal pass is a different gate (the healAt lease); keep it out of this test.
    monkeypatch.setattr(dispatcher, "query_items", lambda tbl, day: [dict(i) for i in stale[day]])
    plan_table.update_item(
        Key={"planDate": today, "sk": f"{vid}#000"},
        UpdateExpression="SET healAt = :h",
        ExpressionAttributeValues={":h": _iso(now)},
    )
    _run(now, plan_table, coverage_table, starter=starter)
    assert len(starter.ensure_calls) == 1, (
        "[B-M5] a second invocation that read the item as PENDING must lose the claim "
        f"and not call ensure_agent; calls={len(starter.ensure_calls)}"
    )


class _AgentRaisesStarter(FakeStarter):
    """ensure_agent raises for one vehicle (not a start_drive failure)."""

    def ensure_agent(self, item: dict) -> dict:
        self.ensure_calls.append(dict(item))
        if item["vehicleId"] == "VH-AGENT-BOOM":
            raise RuntimeError("simulated ensure_agent crash")
        return {"ok": True, "taskArn": self.task_arn}


def test_one_failing_agent_item_does_not_stop_the_others(tables):
    """Per-item isolation for a failure outside start_drive: an exception from
    ensure_agent on one item is logged and counted, and the next item still runs.
    Review c2 (architect): start_drive's own try/except (B2-W3) meant the only
    isolation test no longer reached the outer handler (mutant B-fx-iso-removed survived)."""
    plan_table, coverage_table = tables
    today = "2026-10-12"
    for vid in ("VH-AGENT-BOOM", "VH-AGENT-OK"):
        _add_live_interval(coverage_table, vid, "2026-10-01")
        _put(plan_table, _make_agent(vid, today))
    now = datetime.datetime(2026, 10, 12, 10, 0, 0, tzinfo=_UTC)
    starter = _AgentRaisesStarter()
    summary, emitted = _run(now, plan_table, coverage_table, starter=starter)
    assert sorted(c["vehicleId"] for c in starter.ensure_calls[:2]) == ["VH-AGENT-BOOM", "VH-AGENT-OK"]
    rows = {r["vehicleId"]: r for r in plan_store.query_items(plan_table, today)}
    assert rows["VH-AGENT-OK"]["status"] == "DONE"
    assert summary["failed"] >= 1
    assert any('"liveTierItemError"' in line and "VH-AGENT-BOOM" in line for line in emitted)



def test_heal_lease_blocks_for_four_minutes_then_renews(tables):
    """The heal lease is 4 minutes, measured from the last heal: a run 3 minutes later
    does not heal, a run 5 minutes later heals again (a dead agent is restarted).
    Review c2 (architect): mutants B2-m1 (lease never renews) and B2-m2 (zero-minute
    lease) both survived, because the only lease test reran at the same instant."""
    plan_table, coverage_table = tables
    today = "2026-10-12"
    vid = "VH-HEAL-LEASE"
    _add_live_interval(coverage_table, vid, "2026-10-01")
    agent = _make_agent(vid, today)
    agent["status"] = "DONE"
    agent["attemptId"] = "heal-attempt-1"
    _put(plan_table, agent)
    t0 = datetime.datetime(2026, 10, 12, 14, 0, 0, tzinfo=_UTC)
    starter = FakeStarter()

    _run(t0, plan_table, coverage_table, starter=starter)
    assert len(starter.ensure_calls) == 1
    _run(t0 + datetime.timedelta(minutes=3), plan_table, coverage_table, starter=starter)
    assert len(starter.ensure_calls) == 1, "a run inside the 4-minute lease must not heal again"
    _run(t0 + datetime.timedelta(minutes=5), plan_table, coverage_table, starter=starter)
    assert len(starter.ensure_calls) == 2, "the lease must renew: a run 5 minutes later heals again"


def test_failed_heal_is_counted(tables):
    """A heal whose ensure_agent returns ok False is logged and counted in Failed,
    so an agent that died and cannot restart pages (review c2 B2-W2; the
    `failed += 1` on that branch was unpinned, mutant X-heal-notok-uncounted)."""
    plan_table, coverage_table = tables
    today = "2026-10-12"
    vid = "VH-HEAL-FAIL"
    _add_live_interval(coverage_table, vid, "2026-10-01")
    agent = _make_agent(vid, today)
    agent["status"] = "DONE"
    agent["attemptId"] = "heal-attempt-1"
    _put(plan_table, agent)
    now = datetime.datetime(2026, 10, 12, 14, 0, 0, tzinfo=_UTC)
    summary, emitted = _run(now, plan_table, coverage_table, starter=FakeStarter(ok=False))
    assert summary["failed"] == 1, summary
    emf = json.loads(next(line for line in emitted if '"CloudWatchMetrics"' in line))
    assert emf["Failed"] == 1
    assert any('"liveTierHealError"' in line and vid in line for line in emitted)



# ── B3-W1: depot-gate quantifier and date-filter pinned ─────────────────────

def test_b3_w1_depot_gate_quantifier_and_date_filter_pinned(tables):
    """B3-W1: depot gate – any/all quantifier and planDate filter are both pinned.

    Single dispatch at now=2026-10-05T01:00Z (today=D=2026-10-05,
    yesterday=D-1=2026-10-04, which is within the dispatcher's two-day window).

    Scenario A – any vs all (B3-m1):
      Vehicle A has three drives on D: DONE, MISSED, DONE.
      Its D depot must be SKIPPED (one drive did not run).
      Under B3-m1 (any→all): all(not ran) is False (two of three ran) so the gate
      does NOT skip → depot DONE.  The "SKIPPED" assertion fails.

    Scenario B – planDate filter, today's depot (B3-m2):
      Vehicle B has one FAILED drive on D-1 and one DONE drive on D.
      Its D depot must be DONE (D-1's FAILED drive must not contaminate D's gate).
      Under B3-m2 (drop planDate line): vehicle_drives includes D-1 FAILED →
      any(not ran) True → SKIPPED.  The "DONE" assertion fails.

    Scenario C – planDate filter, yesterday's depot (B3-m2):
      Vehicle C has one DONE drive on D-1 and one PENDING drive on D (startAt
      in the future, so it is neither started nor MISSED).
      Its D-1 depot (planDate=D-1, endAt falls on D before now) must be DONE.
      Under B3-m2: vehicle_drives includes D PENDING → any(not ran) True → SKIPPED.
      The "DONE" assertion fails.
    """
    plan_table, coverage_table = tables
    now = datetime.datetime(2026, 10, 5, 1, 0, 0, tzinfo=_UTC)
    D = "2026-10-05"
    D1 = "2026-10-04"

    # ── Scenario A: three drives on D ────────────────────────────────────────
    vid_a = "VH-B3W1-A"
    _add_live_interval(coverage_table, vid_a, "2026-10-01")
    for sk_sfx, st in (("#001", "DONE"), ("#003", "MISSED"), ("#004", "DONE")):
        _put(plan_table, {
            "planDate": D, "sk": f"{vid_a}{sk_sfx}",
            "vehicleId": vid_a, "kind": "drive", "mode": "mqtt_direct",
            "status": st, "planHash": "ph-a",
            "startAt": "2026-10-05T00:05:00Z",
            "endAt": "2026-10-05T00:35:00Z",
        })
    _put(plan_table, {
        "planDate": D, "sk": f"{vid_a}#002",
        "vehicleId": vid_a, "kind": "depot_session",
        "status": "PENDING", "planHash": "ph-a",
        "startAt": "2026-10-05T00:40:00Z",
        "endAt": "2026-10-05T00:45:00Z",
    })

    # ── Scenario B: D-1 FAILED, D DONE, D depot ──────────────────────────────
    vid_b = "VH-B3W1-B"
    _add_live_interval(coverage_table, vid_b, "2026-10-01")
    _put(plan_table, {
        "planDate": D1, "sk": f"{vid_b}#001",
        "vehicleId": vid_b, "kind": "drive", "mode": "mqtt_direct",
        "status": "FAILED", "planHash": "ph-b",
        "startAt": "2026-10-04T22:00:00Z",
        "endAt": "2026-10-04T23:00:00Z",
    })
    _put(plan_table, {
        "planDate": D, "sk": f"{vid_b}#001",
        "vehicleId": vid_b, "kind": "drive", "mode": "mqtt_direct",
        "status": "DONE", "planHash": "ph-b",
        "startAt": "2026-10-05T00:10:00Z",
        "endAt": "2026-10-05T00:40:00Z",
    })
    _put(plan_table, {
        "planDate": D, "sk": f"{vid_b}#002",
        "vehicleId": vid_b, "kind": "depot_session",
        "status": "PENDING", "planHash": "ph-b",
        "startAt": "2026-10-05T00:42:00Z",
        "endAt": "2026-10-05T00:55:00Z",
    })

    # ── Scenario C: D-1 DONE, D PENDING (future startAt), D-1 depot on D ─────
    vid_c = "VH-B3W1-C"
    _add_live_interval(coverage_table, vid_c, "2026-10-01")
    _put(plan_table, {
        "planDate": D1, "sk": f"{vid_c}#001",
        "vehicleId": vid_c, "kind": "drive", "mode": "mqtt_direct",
        "status": "DONE", "planHash": "ph-c",
        "startAt": "2026-10-04T22:00:00Z",
        "endAt": "2026-10-04T23:00:00Z",
    })
    _put(plan_table, {
        "planDate": D, "sk": f"{vid_c}#001",
        "vehicleId": vid_c, "kind": "drive", "mode": "mqtt_direct",
        "status": "PENDING", "planHash": "ph-c",
        "startAt": "2026-10-05T08:00:00Z",  # future → no start/miss trigger
        "endAt": "2026-10-05T09:00:00Z",
    })
    # D-1 depot: planDate=D-1 but endAt on D (before now=01:00Z) → due now
    _put(plan_table, {
        "planDate": D1, "sk": f"{vid_c}#002",
        "vehicleId": vid_c, "kind": "depot_session",
        "status": "PENDING", "planHash": "ph-c",
        "startAt": "2026-10-04T23:30:00Z",
        "endAt": "2026-10-05T00:30:00Z",
    })

    depot_calls: list[str] = []

    def depot_fn(item: dict) -> dict:
        depot_calls.append(item["vehicleId"])
        return {"ok": True, "sessionId": "ses-b3w1"}

    _run(now, plan_table, coverage_table, depot_fn=depot_fn)

    def _depot_row(vid: str, plan_date: str) -> dict:
        return plan_table.get_item(
            Key={"planDate": plan_date, "sk": f"{vid}#002"}
        )["Item"]

    # A: SKIPPED because one drive is MISSED (pins B3-m1 any→all)
    row_a = _depot_row(vid_a, D)
    assert row_a["status"] == "SKIPPED", (
        f"[B3-W1/m1] Vehicle A depot: expected SKIPPED (MISSED drive), got {row_a['status']!r}"
    )
    assert vid_a not in depot_calls, "[B3-W1/m1] depot_fn must not be called for Vehicle A"

    # B: DONE because only D's DONE drive is in scope (pins B3-m2 date filter)
    row_b = _depot_row(vid_b, D)
    assert row_b["status"] == "DONE", (
        f"[B3-W1/m2] Vehicle B D-depot: expected DONE (D-1 FAILED is a different planDate), "
        f"got {row_b['status']!r}"
    )
    assert vid_b in depot_calls, "[B3-W1/m2] depot_fn must be called for Vehicle B"

    # C: DONE because only D-1's DONE drive is in scope (pins B3-m2 date filter)
    row_c = _depot_row(vid_c, D1)
    assert row_c["status"] == "DONE", (
        f"[B3-W1/m2] Vehicle C D-1 depot: expected DONE (D PENDING is a different planDate), "
        f"got {row_c['status']!r}"
    )
    assert vid_c in depot_calls, "[B3-W1/m2] depot_fn must be called for Vehicle C"


# ── B3-W2: heal ensure_agent raise counted in Failed ─────────────────────────

class _EnsureRaisesStarter(FakeStarter):
    """ensure_agent always raises; exercises the heal-pass inner except branch."""

    def ensure_agent(self, item: dict) -> dict:
        self.ensure_calls.append(dict(item))
        raise RuntimeError("heal: ECS timeout")


def test_b3_w2_heal_ensure_agent_raise_counted_failed(tables):
    """B3-W2: ensure_agent raising in the heal pass is counted in Failed.

    The heal loop wraps ensure_agent in a try/except; a raise must emit
    liveTierHealError, increment failed by 1, and not prevent the EMF line.

    B3-m3: `failed += 1` → `pass` in the ensure_agent except block.
    Under the mutant, summary["failed"] == 0 → the Failed assertion fails. ✓
    """
    plan_table, coverage_table = tables
    today = "2026-10-12"
    vid = "VH-B3W2-RAISE"
    _add_live_interval(coverage_table, vid, "2026-10-01")

    agent = _make_agent(vid, today)
    agent["status"] = "DONE"
    agent["attemptId"] = "att-b3w2"
    _put(plan_table, agent)

    now = datetime.datetime(2026, 10, 12, 14, 0, 0, tzinfo=_UTC)
    starter = _EnsureRaisesStarter()
    summary, emitted = _run(now, plan_table, coverage_table, starter=starter)

    assert summary["failed"] == 1, (
        f"[B3-W2] ensure_agent raise must count in Failed; got failed={summary['failed']}"
    )
    emf = json.loads(next(line for line in emitted if '"CloudWatchMetrics"' in line))
    assert emf["Failed"] == 1, (
        f"[B3-W2] EMF Failed must be 1; got {emf['Failed']}"
    )
    assert any(
        '"liveTierHealError"' in line and vid in line for line in emitted
    ), "[B3-W2] liveTierHealError must be emitted naming the vehicle"



# ── Fix B3: dispatcher re-validation ─────────────────────────────────────────

def test_b3_trips_mismatch_refused_and_not_started(tables):
    """Drive item with trips != TRIPS_PER_DRIVE_ITEM → SKIPPED, counted in refused
    AND plannedNotStarted, start_drive never called.

    Mutation M-B3-trips: remove the trips check → refused==0, item starts → fails.
    """
    from simulation.live_tier.planner import TRIPS_PER_DRIVE_ITEM  # noqa: PLC0415
    plan, coverage = tables
    vid = "VH-B3-TRIPS"
    now = datetime.datetime(2026, 10, 4, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    item = _make_drive(vid, now, trips=TRIPS_PER_DRIVE_ITEM + 1)
    _put(plan, item)
    starter = FakeStarter()
    summary, emitted = _run(now, plan, coverage, starter=starter)
    assert summary["refused"] == 1, f"refused must be 1; got {summary['refused']}"
    assert summary["plannedNotStarted"] == 1, (
        f"plannedNotStarted must be 1; got {summary['plannedNotStarted']}"
    )
    assert len(starter.drive_calls) == 0, "start_drive must not be called for refused item"
    # Item must be SKIPPED in the table
    row = plan.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert row["status"] == "SKIPPED", f"status must be SKIPPED; got {row['status']!r}"
    assert "out of envelope" in row.get("markReason", ""), (
        f"markReason must contain 'out of envelope'; got {row.get('markReason')!r}"
    )
    # liveTierItemRefused must be emitted
    refused_lines = [l for l in emitted if '"liveTierItemRefused"' in l]
    assert len(refused_lines) == 1, "exactly one liveTierItemRefused line expected"
    log = json.loads(refused_lines[0])
    assert log["field"] == "trips", f"field must be 'trips'; got {log.get('field')!r}"
    # EMF counts
    emf = json.loads(next(l for l in emitted if '"CloudWatchMetrics"' in l))
    assert emf.get("PlannedNotStarted") == 1
    assert emf.get("Refused") == 1


def test_b3_safety_rate_too_high_refused(tables):
    """Drive item with safetyRate above the duty-cycle ceiling → SKIPPED.

    Mutation M-B3-ceiling: raise ceiling to 1.0 → item is no longer refused → fails.
    Uses a hardcoded value (0.04) that is above the real ceiling (0.03) but below 1.0,
    so a ceiling raised to 1.0 would fail to refuse the item and the test catches it.
    """
    plan, coverage = tables
    vid = "VH-B3-SAFETY-HIGH"
    now = datetime.datetime(2026, 10, 4, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    # 0.04 is above the real ceiling (0.03) but below 1.0 — so a ceiling raised
    # to 1.0 would admit this item and the test would fail.
    item = _make_drive(vid, now, safety_rate=0.04)
    _put(plan, item)
    starter = FakeStarter()
    summary, emitted = _run(now, plan, coverage, starter=starter)
    assert summary["refused"] == 1, (
        f"safetyRate above ceiling must be refused; got refused={summary['refused']}"
    )
    assert summary["plannedNotStarted"] == 1
    assert len(starter.drive_calls) == 0
    row = plan.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert row["status"] == "SKIPPED"
    refused_lines = [l for l in emitted if '"liveTierItemRefused"' in l]
    assert len(refused_lines) == 1
    log = json.loads(refused_lines[0])
    assert log["field"] == "safetyRate"


def test_b3_safety_rate_at_ceiling_accepted(tables):
    """Drive item with safetyRate exactly at ceiling must start normally.

    Mutation M-B3-ceiling-first-row (M2): safety_rate_ceiling() returns rates[0]=0.02
    instead of max(rates)=0.03.  The dispatcher uses the mutated (low) ceiling;
    this item carries the independently computed true max (0.03), which exceeds 0.02
    → refused.  Test expects started=1 → FAILS, catching M2.

    Mutation M-B3-ceiling-off-by-one: use strict < instead of <= → at-ceiling refused
    → fails.
    """
    from simulation.live_tier.planner import load_duty_cycle, DEFAULT_SAFETY_RATE  # noqa: PLC0415
    plan, coverage = tables
    vid = "VH-B3-SAFETY-AT"
    now = datetime.datetime(2026, 10, 4, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    # Independently compute the ceiling without calling safety_rate_ceiling() so
    # a mutation that corrupts that function (e.g. rates[0] instead of max(rates))
    # cannot make the test self-consistent.
    dc = load_duty_cycle()
    expected_ceiling = max(
        (float(row["safety_event_rate"]) for row in dc.values()
         if isinstance(row, dict) and "safety_event_rate" in row),
        default=DEFAULT_SAFETY_RATE,
    )
    item = _make_drive(vid, now, safety_rate=expected_ceiling)
    _put(plan, item)
    starter = FakeStarter()
    summary, emitted = _run(now, plan, coverage, starter=starter)
    assert summary["refused"] == 0, (
        f"safetyRate at ceiling must be accepted; got refused={summary['refused']}"
    )
    assert summary["started"] == 1


def test_b3_refused_item_not_started(tables):
    """A refused item must never reach start_drive.

    Mutation M-B3-dispatcher-role-dropped: remove the dispatcher check so refused
    items still start → drive_calls == 1 → fails the assertion below.
    """
    from simulation.live_tier.planner import TRIPS_PER_DRIVE_ITEM  # noqa: PLC0415
    plan, coverage = tables
    vid = "VH-B3-NO-START"
    now = datetime.datetime(2026, 10, 4, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    # trips is wrong; the item must not start
    item = _make_drive(vid, now, trips=TRIPS_PER_DRIVE_ITEM + 5)
    _put(plan, item)
    starter = FakeStarter()
    summary, _ = _run(now, plan, coverage, starter=starter)
    assert len(starter.drive_calls) == 0, (
        "start_drive must never be called for an out-of-envelope item"
    )
    row = plan.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert row["status"] == "SKIPPED"


def test_b3_refused_counted_in_planned_not_started(tables):
    """Refused items contribute to plannedNotStarted so the existing alarm fires.

    Mutation: count refused in refused only, not plannedNotStarted → alarm blind.
    """
    from simulation.live_tier.planner import TRIPS_PER_DRIVE_ITEM  # noqa: PLC0415
    plan, coverage = tables
    vid = "VH-B3-PNS"
    now = datetime.datetime(2026, 10, 4, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    item = _make_drive(vid, now, trips=TRIPS_PER_DRIVE_ITEM - 1)
    _put(plan, item)
    summary, _ = _run(now, plan, coverage)
    assert summary["plannedNotStarted"] >= 1, (
        "refused item must increment plannedNotStarted"
    )
    assert summary["refused"] >= 1


def test_b3_valid_item_passes_validation_and_starts(tables):
    """A drive item with correct trips and safetyRate passes validation and starts.

    This is the anti-regression: after B3, valid items must still start.
    Mutation M-B3-safety-check-removed: remove the safetyRate check →
    does not affect this test (no false refusal), but test_b3_safety_rate_too_high
    would also pass, so we rely on that test for the mutation guard.
    """
    plan, coverage = tables
    vid = "VH-B3-VALID"
    now = datetime.datetime(2026, 10, 4, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    item = _make_drive(vid, now)  # defaults: trips=1, safetyRate=0.02
    _put(plan, item)
    starter = FakeStarter()
    summary, _ = _run(now, plan, coverage, starter=starter)
    assert summary["started"] == 1, (
        f"valid item must start; got started={summary['started']}"
    )
    assert summary["refused"] == 0



# ── W3-M2: ceiling pinned against independently computed duty-cycle max ───────

def test_b3_safety_rate_ceiling_equals_duty_cycle_max():
    """safety_rate_ceiling() must equal the independent max of load_duty_cycle().

    Mutation M2 (ceiling = rates[0] = 0.02 instead of max = 0.03):
    safety_rate_ceiling() returns 0.02; independent max is 0.03 → assert fails.
    """
    from simulation.live_tier.planner import (  # noqa: PLC0415
        load_duty_cycle, safety_rate_ceiling, DEFAULT_SAFETY_RATE,
    )
    dc = load_duty_cycle()
    expected = max(
        (float(row["safety_event_rate"]) for row in dc.values()
         if isinstance(row, dict) and "safety_event_rate" in row),
        default=DEFAULT_SAFETY_RATE,
    )
    got = safety_rate_ceiling()
    assert got == expected, (
        f"safety_rate_ceiling() must equal the duty-cycle max; "
        f"expected {expected}, got {got}"
    )


# ── W3-M1: negative safetyRate ────────────────────────────────────────────────

@pytest.mark.usefixtures("tables")
def test_b3_negative_safety_rate_refused(tables):
    """Drive item with safetyRate < 0 must be refused.

    Mutation M1: remove the < 0.0 guard → negative safetyRate accepted → item
    starts → test fails (refused==0, started==1 instead of refused==1).
    """
    plan, coverage = tables
    vid = "VH-B3-NEG-RATE"
    now = datetime.datetime(2026, 10, 4, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    item = _make_drive(vid, now, safety_rate=-0.01)
    _put(plan, item)
    starter = FakeStarter()
    summary, emitted = _run(now, plan, coverage, starter=starter)
    assert summary["refused"] == 1, (
        f"negative safetyRate must be refused; got refused={summary['refused']}"
    )
    assert summary["plannedNotStarted"] == 1
    assert len(starter.drive_calls) == 0
    row = plan.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert row["status"] == "SKIPPED", f"status must be SKIPPED; got {row['status']!r}"
    refused_lines = [ln for ln in emitted if '"liveTierItemRefused"' in ln]
    assert len(refused_lines) == 1
    log = json.loads(refused_lines[0])
    assert log["field"] == "safetyRate"


# ── W3-M8: missing / non-numeric safetyRate ───────────────────────────────────

@pytest.mark.usefixtures("tables")
def test_b3_missing_safety_rate_skipped_not_failed(tables):
    """Drive item with no safetyRate field must be SKIPPED (refused), not FAILED.

    Mutation M8: remove the isinstance check → float(None) raises TypeError →
    outer except catches it → item stays PENDING, failed increments → assertion
    on status=='SKIPPED' fails, catching M8.
    """
    plan, coverage = tables
    vid = "VH-B3-MISSING-RATE"
    now = datetime.datetime(2026, 10, 4, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    item = _make_drive(vid, now)
    item.pop("safetyRate")  # simulate a planner that omits the field
    _put(plan, item)
    starter = FakeStarter()
    summary, emitted = _run(now, plan, coverage, starter=starter)
    assert summary["refused"] == 1, (
        f"missing safetyRate must be refused (not silently failed); got refused={summary['refused']}"
    )
    assert summary["failed"] == 0, f"failed must be 0; got {summary['failed']}"
    row = plan.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert row["status"] == "SKIPPED", (
        f"item must be SKIPPED (not PENDING or FAILED); got {row['status']!r}"
    )


@pytest.mark.usefixtures("tables")
def test_b3_string_safety_rate_refused(tables):
    """Drive item with a string safetyRate must be SKIPPED, not FAILED.

    Also catches M8: if the isinstance guard is absent, float('fast') raises
    ValueError → outer except → failed, not refused.
    """
    plan, coverage = tables
    vid = "VH-B3-STR-RATE"
    now = datetime.datetime(2026, 10, 4, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    item = _make_drive(vid, now)
    item["safetyRate"] = "fast"  # non-numeric
    _put(plan, item)
    starter = FakeStarter()
    summary, emitted = _run(now, plan, coverage, starter=starter)
    assert summary["refused"] == 1, (
        f"string safetyRate must be refused; got refused={summary['refused']}"
    )
    assert summary["failed"] == 0
    row = plan.get_item(Key={"planDate": item["planDate"], "sk": item["sk"]})["Item"]
    assert row["status"] == "SKIPPED", f"status must be SKIPPED; got {row['status']!r}"


# ── W3 round trip: planner → dispatcher per fleet type ───────────────────────

@mock_aws
def test_b3_round_trip_planner_to_dispatcher_non_fwe_fleets():
    """Planner output for each non-fwe fleet type must pass dispatcher validation.

    plan_vehicle_day() → write_plan_items() → dispatch():
    every drive item starts (refused == 0).

    This round trip catches:
    - M2 (ceiling = first row = 0.02): demo-rental-carshare safetyRate is 0.03,
      which exceeds the mutated ceiling → refused → started < expected → FAILS.
    - Any future planner/dispatcher drift on trips or safetyRate.
    """
    from zoneinfo import ZoneInfo  # noqa: PLC0415
    from simulation.live_tier import plan_store  # noqa: PLC0415
    from simulation.live_tier.planner import plan_vehicle_day  # noqa: PLC0415

    # Monday 2026-10-06 — all non-rental weekday fleets operate on Mondays.
    plan_date = "2026-10-06"
    _LOCS = {
        "demo-lastmile-delivery": {"locationId": "loc-chi-lm", "latitude": 41.88, "longitude": -87.63, "timeZone": "America/Chicago"},
        "demo-field-service":     {"locationId": "loc-chi-fs", "latitude": 41.85, "longitude": -87.65, "timeZone": "America/Chicago"},
        "demo-city-public":       {"locationId": "loc-la-cp",  "latitude": 34.05, "longitude": -118.24, "timeZone": "America/Los_Angeles"},
        "demo-rental-carshare":   {"locationId": "loc-chi-rs", "latitude": 41.88, "longitude": -87.64, "timeZone": "America/Chicago"},
    }

    def _fulfilled(plan_date: str, vid: str) -> dict:
        tz = ZoneInfo("America/Chicago")
        d = datetime.date.fromisoformat(plan_date)
        s = datetime.datetime(d.year, d.month, d.day, 10, tzinfo=tz).astimezone(_UTC)
        e = datetime.datetime(d.year, d.month, d.day, 18, tzinfo=tz).astimezone(_UTC)
        return {"start_at": s.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end_at":   e.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "outcome": "fulfilled", "vehicle_id": vid}

    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    plan_table = ddb.create_table(
        TableName="cms-rt-live-plan",
        KeySchema=[{"AttributeName": "planDate", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "planDate", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    coverage_table = ddb.create_table(
        TableName="cms-rt-coverage",
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}, {"AttributeName": "coverageKey", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}, {"AttributeName": "coverageKey", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    plan_table.meta.client.get_waiter("table_exists").wait(TableName="cms-rt-live-plan")
    coverage_table.meta.client.get_waiter("table_exists").wait(TableName="cms-rt-coverage")
    groundings_table = _make_groundings_table(ddb, "cms-rt-vehicle-groundings")

    all_started = 0
    for fleet in ("demo-lastmile-delivery", "demo-field-service", "demo-city-public", "demo-rental-carshare"):
        vid = f"veh-rt-{fleet[:6]}"
        vehicle = {"vehicleId": vid, "vin": f"VIN{fleet[:6].upper()}", "fleetId": fleet,
                   "fuelType": "electric", "batteryCapacityKwh": 75.0}
        loc = _LOCS[fleet]
        bookings = [_fulfilled(plan_date, vid)] if fleet == "demo-rental-carshare" else None
        items = plan_vehicle_day(vehicle, plan_date, location=loc, is_fwe=False,
                                 bookings=bookings)
        drives = [it for it in items if it.get("kind") == "drive"]
        if not drives:
            continue  # fleet has no drives on this date — skip, not a failure
        plan_store.write_plan_items(plan_table, items)
        _add_live_interval(coverage_table, vid, plan_date)
        # Run dispatcher at the drive's startAt (exact) for each drive
        for drive in drives:
            now = dispatcher._parse_iso(drive["startAt"])
            starter = FakeStarter()
            emitted: list[str] = []
            summary = dispatcher.dispatch(
                now,
                plan_table=plan_table,
                coverage_table=coverage_table,
                groundings_table=groundings_table,
                starter=starter,
                write_depot_session=lambda _: {"ok": True, "sessionId": "ses"},
                stage="rt-test",
                count_fwe_tasks=lambda: 0,
                emit=emitted.append,
            )
            refused = summary["refused"]
            assert refused == 0, (
                f"fleet={fleet}: drive {drive['sk']} refused with "
                f"safetyRate={drive.get('safetyRate')!r} — "
                f"check if ceiling is wrong: refused={refused}"
            )
            all_started += summary["started"]

    assert all_started >= 1, "at least one drive must start across all fleet types"



# ── Live tier honours groundings (2026-10-16) ─────────────────────────────────
#
# Rows are the shapes services/fleet_intelligence/groundings.py writes: an open
# grounding (create_grounding) and one returned to service (return_to_service sets
# returnedAt and returnedBySub and removes openFleetId).

def _open_grounding(vehicle_id: str, action_id: str, **extra) -> dict:
    row = {
        "vehicleId": vehicle_id, "actionId": action_id, "vin": f"VIN-{vehicle_id}",
        "fleetId": "demo-field-service", "openFleetId": "demo-field-service",
        "campaignId": "MRD-2026-004", "findingId": "FIND-test", "approverSub": "sub-test",
        "groundedAt": "2026-10-16T09:00:00+00:00",
    }
    row.update(extra)
    return row


def _returned_grounding(vehicle_id: str, action_id: str) -> dict:
    row = _open_grounding(vehicle_id, action_id)
    del row["openFleetId"]
    row.update(returnedAt="2026-10-16T09:30:00+00:00", returnedBySub="sub-test")
    return row


def _emf(emitted: list[str]) -> dict:
    lines = [json.loads(e) for e in emitted if '"CMS/LiveTier"' in e]
    assert len(lines) == 1, emitted
    return lines[0]


def test_grounded_vehicle_drive_is_skipped_with_its_reason_and_counted(tables):
    """A due drive of a vehicle with an open grounding is not started: SKIPPED, the reason
    names the grounding, Grounded counts it, and nothing counts it as a failure. Control
    in the same run: a vehicle whose grounding was returned to service drives."""
    plan, coverage = tables
    now = datetime.datetime(2026, 10, 16, 10, 0, 0, tzinfo=_UTC)
    grounded, returned = "VH-GRND-01", "VH-GRND-02"
    for vid in (grounded, returned):
        _add_live_interval(coverage, vid, "2026-10-01")
        _put(plan, _make_drive(vid, now))
    _groundings().put_item(Item=_open_grounding(grounded, "act-ground-1"))
    _groundings().put_item(Item=_returned_grounding(returned, "act-ground-0"))

    starter = FakeStarter()
    summary, emitted = _run(now, plan, coverage, starter=starter)

    assert [c["vehicleId"] for c in starter.drive_calls] == [returned]
    row = plan.get_item(Key={"planDate": "2026-10-16", "sk": f"{grounded}#001"})["Item"]
    assert row["status"] == "SKIPPED", row
    assert row["markReason"] == "vehicle grounded: open grounding act-ground-1", row
    ok = plan.get_item(Key={"planDate": "2026-10-16", "sk": f"{returned}#001"})["Item"]
    assert ok["status"] == "STARTED", ok
    assert summary["grounded"] == 1, summary
    assert summary["started"] == 1, summary
    for key in ("failed", "refused", "plannedNotStarted", "missed", "deferred"):
        assert summary[key] == 0, (key, summary)
    emf = _emf(emitted)
    assert emf["Grounded"] == 1 and emf["Failed"] == 0 and emf["PlannedNotStarted"] == 0, emf
    names = [m["Name"] for m in emf["_aws"]["CloudWatchMetrics"][0]["Metrics"]]
    assert "Grounded" in names, names
    lines = [json.loads(e) for e in emitted if "liveTierItemGrounded" in e]
    assert lines == [{"liveTierItemGrounded": f"{grounded}#001", "planDate": "2026-10-16",
                      "actionIds": ["act-ground-1"]}], emitted


def test_grounding_opened_while_live_stops_the_next_drive(tables):
    """A grounding written after the vehicle's first drive started stops its next one at
    the next dispatcher run, without waiting for a roster run."""
    plan, coverage = tables
    vid = "VH-GRND-LATE"
    t0 = datetime.datetime(2026, 10, 16, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    first = _make_drive(vid, t0)
    second = _make_drive(vid, t0, offset_min=120)
    second["sk"] = f"{vid}#002"
    _put(plan, first)
    _put(plan, second)

    starter = FakeStarter()
    _run(t0, plan, coverage, starter=starter)
    assert [c["sk"] for c in starter.drive_calls] == [f"{vid}#001"]

    _groundings().put_item(Item=_open_grounding(vid, "act-late"))
    summary, _ = _run(t0 + datetime.timedelta(minutes=120), plan, coverage, starter=starter)
    assert [c["sk"] for c in starter.drive_calls] == [f"{vid}#001"], starter.drive_calls
    row = plan.get_item(Key={"planDate": "2026-10-16", "sk": f"{vid}#002"})["Item"]
    assert row["status"] == "SKIPPED" and "act-late" in row["markReason"], row
    assert summary["grounded"] == 1, summary


@pytest.mark.parametrize("row_kind", ["no_return_no_open_fleet", "open_fleet_and_returned"])
def test_a_half_written_grounding_counts_as_open(tables, row_kind):
    """Fail closed: a row with either sign of being open keeps the vehicle off the road."""
    plan, coverage = tables
    vid = f"VH-GRND-HALF-{row_kind[:4]}"
    now = datetime.datetime(2026, 10, 16, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    _put(plan, _make_drive(vid, now))
    row = _open_grounding(vid, "act-half")
    if row_kind == "no_return_no_open_fleet":
        del row["openFleetId"]
    else:
        row["returnedAt"] = "2026-10-16T09:30:00+00:00"
    _groundings().put_item(Item=row)

    starter = FakeStarter()
    summary, _ = _run(now, plan, coverage, starter=starter)
    assert starter.drive_calls == [], starter.drive_calls
    assert summary["grounded"] == 1, summary


class _RecordingTable:
    """Delegates to a real (moto) table and records each query's kwargs; ``page_size``
    forces paging, ``fail`` makes every query raise a botocore ClientError."""

    def __init__(self, table: Any, *, page_size: int | None = None, fail: bool = False):
        self._t = table
        self.page_size = page_size
        self.fail = fail
        self.calls: list[dict] = []

    def query(self, **kwargs):
        import botocore.exceptions  # noqa: PLC0415
        self.calls.append(dict(kwargs))
        if len(self.calls) > 100:
            raise AssertionError("query loop does not advance")
        if self.fail:
            raise botocore.exceptions.ClientError(
                {"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "Query")
        if self.page_size:
            kwargs["Limit"] = self.page_size
        return self._t.query(**kwargs)


def test_grounding_on_a_later_page_is_found(tables):
    """The reader follows LastEvaluatedKey: an open grounding behind returned ones on a
    later page still stops the drive. The read is strongly consistent."""
    plan, coverage = tables
    vid = "VH-GRND-PAGE"
    now = datetime.datetime(2026, 10, 16, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    _put(plan, _make_drive(vid, now))
    for i in range(3):
        _groundings().put_item(Item=_returned_grounding(vid, f"act-a{i}"))
    _groundings().put_item(Item=_open_grounding(vid, "act-z-open"))   # sorts last

    rec = _RecordingTable(_groundings(), page_size=1)
    starter = FakeStarter()
    summary, _ = _run(now, plan, coverage, starter=starter, groundings_table=rec)
    assert starter.drive_calls == [], starter.drive_calls
    assert summary["grounded"] == 1, summary
    assert len(rec.calls) >= 4, rec.calls
    assert all(c.get("ConsistentRead") is True for c in rec.calls), rec.calls


def test_grounding_read_failure_defers_the_drive_and_never_starts_it(tables):
    """A failed grounding read leaves the drive PENDING (counted deferred), emits the
    error, and does not start it; it is not counted a failure."""
    plan, coverage = tables
    vid = "VH-GRND-FAIL"
    now = datetime.datetime(2026, 10, 16, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    _put(plan, _make_drive(vid, now))

    starter = FakeStarter()
    summary, emitted = _run(now, plan, coverage, starter=starter,
                            groundings_table=_RecordingTable(_groundings(), fail=True))
    assert starter.drive_calls == [], starter.drive_calls
    row = plan.get_item(Key={"planDate": "2026-10-16", "sk": f"{vid}#001"})["Item"]
    assert row["status"] == "PENDING", row
    assert summary["deferred"] == 1 and summary["failed"] == 0 and summary["grounded"] == 0, summary
    errs = [json.loads(e) for e in emitted if "liveTierGroundingReadError" in e]
    assert errs == [{"liveTierGroundingReadError": f"{vid}#001", "planDate": "2026-10-16",
                     "error": "ClientError"}], emitted


def test_grounded_days_depot_session_is_not_written(tables):
    """A grounded vehicle's skipped drive means its planned charging did not happen: the
    day's depot session is skipped, not written."""
    plan, coverage = tables
    vid = "VH-GRND-DEPOT"
    now = datetime.datetime(2026, 10, 16, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    _put(plan, _make_drive(vid, now))
    _put(plan, _make_depot(vid, now, offset_min=180))
    _groundings().put_item(Item=_open_grounding(vid, "act-depot"))

    depot_calls: list[dict] = []

    def depot_fn(item):
        depot_calls.append(item)
        return {"ok": True, "sessionId": "ses"}

    _run(now, plan, coverage, depot_fn=depot_fn)
    _run(now + datetime.timedelta(minutes=181), plan, coverage, depot_fn=depot_fn)
    assert depot_calls == [], depot_calls
    row = plan.get_item(Key={"planDate": "2026-10-16", "sk": f"{vid}#002"})["Item"]
    assert row["status"] == "SKIPPED" and row["markReason"] == "a planned drive did not run", row


def test_a_failed_grounding_read_defers_every_due_drive_of_that_vehicle(tables):
    """Review A-W2: the failed read is cached for the run, so a second due drive of the
    same vehicle (a deferred drive and the next, or two whole trips planned less than
    30 minutes apart) is deferred too, never started unchecked. Two legs of one booking
    can't both be due: LEG_GAP_S is longer than the start window."""
    plan, coverage = tables
    vid = "VH-GRND-FAIL2"
    now = datetime.datetime(2026, 10, 16, 10, 0, 0, tzinfo=_UTC)
    _add_live_interval(coverage, vid, "2026-10-01")
    first = _make_drive(vid, now, offset_min=-20)       # due 20 min ago, still inside 30
    second = _make_drive(vid, now)
    second["sk"] = f"{vid}#002"
    _put(plan, first)
    _put(plan, second)

    starter = FakeStarter()
    rec = _RecordingTable(_groundings(), fail=True)
    summary, emitted = _run(now, plan, coverage, starter=starter, groundings_table=rec)
    assert starter.drive_calls == [], starter.drive_calls
    assert summary["deferred"] == 2 and summary["failed"] == 0, summary
    assert len(rec.calls) == 1, rec.calls                # one read per vehicle per run
    errs = [json.loads(e)["liveTierGroundingReadError"] for e in emitted
            if "liveTierGroundingReadError" in e]
    assert sorted(errs) == [f"{vid}#001", f"{vid}#002"], emitted
