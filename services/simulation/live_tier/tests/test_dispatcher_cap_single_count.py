"""The dispatcher counts each FleetWise agent once against the cluster cap.

Issue ``issues/2026-11-03-dispatcher-agent-cap-double-count``: the deployed dispatcher re-read
``count_fwe_tasks()`` (ECS ``ListTasks``) for every agent item and added ``_tick_starts`` to it.
ECS lists a task as soon as ``RunTask`` returns, so every agent started earlier in the same tick was
counted twice, and on 2026-11-03 a tick with 2 agents running started 4 of 7 due agents instead of 7.

Every older dispatcher test fakes the count with a constant (``lambda: 8``), which can't grow when the
fake starter starts a task, so none of them could see this. These tests use ``FakeEcs``, whose count
reflects the tasks the fake starter has started and the agents the stop pass has stopped, in two modes:

* ``lists_new_tasks=True``: a task started this tick is listed straight away (what ECS did on 11-03).
* ``lists_new_tasks=False``: it is not listed until the next tick (the lag the W5 counter guards).

With ``CLUSTER_FWE_SLOTS`` 10 and ``LIVE_TIER_RESERVE_SLOTS`` 1 the cap is 9 tasks, whichever mode ECS
is in. An ``ensure_agent`` that finds the vehicle's agent already running returns
``alreadyRunning: True`` (``LiveTierStarter.ensure_agent``); that agent is already in the count and
takes no second slot.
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
planner = importlib.import_module("simulation.live_tier.planner")

_UTC = datetime.timezone.utc
_NOW = datetime.datetime(2026, 11, 3, 14, 42, 37, tzinfo=_UTC)   # the 11-03 tick that started 4 of 7
_PLAN_DATE = "2026-11-03"
_CAP = planner.CLUSTER_FWE_SLOTS - planner.LIVE_TIER_RESERVE_SLOTS
_GROUNDINGS = "cms-test-storage-vehicle-groundings"


def test_cap_is_nine_tasks():
    """The numbers below assume a 9-task cap; fail loudly if the constants change."""
    assert _CAP == 9


# ── fakes ─────────────────────────────────────────────────────────────────────

class FakeEcs:
    """RUNNING ``fwe-agent`` tasks in the cluster.

    ``base`` tasks belong to nobody the dispatcher knows (Marcus's all-day agent, demo agents);
    ``running_vehicles`` already have an agent task.
    """

    def __init__(self, base: int, *, running_vehicles: tuple = (), lists_new_tasks: bool = True):
        self.tasks: dict[str, str | None] = {f"task-base-{i}": None for i in range(base)}
        for vid in running_vehicles:
            self.tasks[f"task-{vid}-0"] = vid
        self.lists_new_tasks = lists_new_tasks
        self._unlisted: set[str] = set()
        self.started: list[str] = []
        self.count_calls = 0

    def count(self) -> int:
        self.count_calls += 1
        return sum(1 for t in self.tasks if t not in self._unlisted)

    def task_for(self, vehicle_id: str) -> str | None:
        return next((t for t, v in self.tasks.items() if v == vehicle_id), None)

    def run_task(self, vehicle_id: str) -> str:
        arn = f"task-{vehicle_id}-{len(self.tasks)}"
        self.tasks[arn] = vehicle_id
        self.started.append(vehicle_id)
        if not self.lists_new_tasks:
            self._unlisted.add(arn)
        return arn

    def stop_vehicle(self, vehicle_id: str) -> None:
        for arn in [t for t, v in self.tasks.items() if v == vehicle_id]:
            del self.tasks[arn]
            self._unlisted.discard(arn)


class EcsStarter:
    """``ensure_agent`` with LiveTierStarter's contract, against ``FakeEcs``."""

    def __init__(self, ecs: FakeEcs):
        self.ecs = ecs
        self.ensure_calls: list[str] = []

    def ensure_agent(self, item: dict) -> dict:
        self.ensure_calls.append(item["vehicleId"])
        arn = self.ecs.task_for(item["vehicleId"])
        if arn:
            return {"ok": True, "taskArn": arn, "alreadyRunning": True}
        return {"ok": True, "taskArn": self.ecs.run_task(item["vehicleId"])}

    def start_drive(self, item: dict) -> dict:  # pragma: no cover - no drives here
        raise AssertionError("no drive items in these tests")


# ── fixtures and helpers ──────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _fake_aws_creds(monkeypatch):
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SECURITY_TOKEN", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(k, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.fixture()
def tables():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        plan = ddb.create_table(
            TableName="cms-test-storage-live-plan",
            KeySchema=[{"AttributeName": "planDate", "KeyType": "HASH"},
                       {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "planDate", "AttributeType": "S"},
                                  {"AttributeName": "sk", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        coverage = ddb.create_table(
            TableName="cms-test-storage-record-coverage",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"},
                       {"AttributeName": "coverageKey", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"},
                                  {"AttributeName": "coverageKey", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        groundings = ddb.create_table(
            TableName=_GROUNDINGS,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"},
                       {"AttributeName": "actionId", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"},
                                  {"AttributeName": "actionId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield plan, coverage, groundings


def _iso(ts: datetime.datetime) -> str:
    return ts.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _agent(plan, coverage, vehicle_id: str, *, status: str = "PENDING",
           start_min: int = -2, end_min: int = 48) -> dict:
    """Put one agent item (and its vehicle's live interval); window relative to _NOW."""
    coverage.put_item(Item={"vehicleId": vehicle_id, "coverageKey": "live#2026-11-02",
                            "fromDate": "2026-11-02"})
    item = {
        "planDate": _PLAN_DATE,
        "sk": f"{vehicle_id}#agent",
        "vehicleId": vehicle_id,
        "vin": f"VIN-{vehicle_id}",
        "kind": "agent",
        "status": status,
        "planHash": "h",
        "startAt": _iso(_NOW + datetime.timedelta(minutes=start_min)),
        "endAt": _iso(_NOW + datetime.timedelta(minutes=end_min)),
    }
    if status == "DONE":
        item["taskArn"] = f"task-{vehicle_id}-0"
    plan.put_item(Item=plan_store.to_ddb(item))
    return item


def _dispatch(tables, ecs: FakeEcs, *, starter=None, count=None) -> dict:
    plan, coverage, groundings = tables
    starter = starter or EcsStarter(ecs)
    emitted: list[str] = []
    summary = dispatcher.dispatch(
        _NOW,
        plan_table=plan,
        coverage_table=coverage,
        groundings_table=groundings,
        starter=starter,
        write_depot_session=lambda _i: {"ok": True, "sessionId": "s"},
        stage="test",
        count_fwe_tasks=count or ecs.count,
        stop_agent=lambda cfg: ecs.stop_vehicle(cfg["vehicleId"]),
        emit=emitted.append,
    )
    summary["_emitted"] = emitted
    return summary


def _status(plan, vehicle_id: str) -> str:
    return plan.get_item(Key={"planDate": _PLAN_DATE, "sk": f"{vehicle_id}#agent"})["Item"]["status"]


# ── main loop: new starts ─────────────────────────────────────────────────────

def test_starts_every_due_agent_up_to_the_cap_when_ecs_lists_new_tasks(tables):
    """2 running + 7 due = 9 tasks, the cap: all 7 start in one tick.

    Deployed (double count): 4 started, 3 deferred, the 11-03 14:42:37Z tick.
    Mutant X1 (per-item ListTasks plus _tick_starts again) fails here.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(2)
    vids = [f"VEH-{i}" for i in range(7)]
    for v in vids:
        _agent(plan, coverage, v)

    s = _dispatch(tables, ecs)

    assert s["started"] == 7, s
    assert s["deferred"] == 0, s
    assert len(ecs.tasks) == 9
    assert all(_status(plan, v) == "DONE" for v in vids)
    assert ecs.count_calls == 1, "the cluster count is read once per tick"


def test_holds_the_cap_when_ecs_lists_new_tasks(tables):
    """2 running + 8 due: 7 start, the 8th waits; the cluster ends at the 9-task cap, not above it.

    Mutant X3 (the tick's starts dropped from the sum) starts all 8 and fails here.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(2)
    for i in range(8):
        _agent(plan, coverage, f"VEH-{i}")

    s = _dispatch(tables, ecs)

    assert s["started"] == 7, s
    assert s["deferred"] == 1, s
    assert len(ecs.tasks) == _CAP
    assert _status(plan, "VEH-7") == "PENDING"


def test_holds_the_cap_when_ecs_has_not_listed_new_tasks_yet(tables):
    """Same, with ListTasks not yet showing this tick's starts: still 7 started and 1 deferred.

    Guards the other fix shape (keep the per-item read, drop _tick_starts), which over-starts when
    ECS lags: mutant X3b fails here.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(2, lists_new_tasks=False)
    for i in range(8):
        _agent(plan, coverage, f"VEH-{i}")

    s = _dispatch(tables, ecs)

    assert s["started"] == 7, s
    assert s["deferred"] == 1, s
    assert len(ecs.tasks) == _CAP


def test_an_agent_already_running_takes_no_extra_slot(tables):
    """A due item whose vehicle's agent is still running (an earlier window) adds no task.

    7 running incl. VEH-A's agent; due VEH-A (later window), VEH-B, VEH-C: B and C both start (9 tasks).
    Deployed: C deferred. Mutant X5 (count alreadyRunning as a start) defers C and fails here.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(6, running_vehicles=("VEH-A",))
    for v in ("VEH-A", "VEH-B", "VEH-C"):
        _agent(plan, coverage, v)

    s = _dispatch(tables, ecs)

    assert ecs.started == ["VEH-B", "VEH-C"]
    assert s["deferred"] == 0, s
    assert len(ecs.tasks) == _CAP
    assert all(_status(plan, v) == "DONE" for v in ("VEH-A", "VEH-B", "VEH-C"))


# ── heal pass ─────────────────────────────────────────────────────────────────

def test_heal_checks_healthy_agents_without_counting_them_twice(tables):
    """4 healthy in-window agents + 1 other task; 2 new agents start, then every healthy agent is healed.

    After the main loop 7 tasks run, 2 below the cap. Deployed: the heal sum is 7 + 2 + 1 > 9 for every
    healthy agent, so all 4 are Deferred. Mutants X2 (heal re-reads ListTasks and adds _tick_starts) and
    X6 (heal counts an alreadyRunning agent as a start) fail here.
    """
    plan, coverage, _ = tables
    healthy = [f"VEH-H{i}" for i in range(4)]
    ecs = FakeEcs(1, running_vehicles=tuple(healthy))
    for v in healthy:
        _agent(plan, coverage, v, status="DONE", start_min=-30)
    for v in ("VEH-E", "VEH-F"):
        _agent(plan, coverage, v)

    starter = EcsStarter(ecs)
    s = _dispatch(tables, ecs, starter=starter)

    assert ecs.started == ["VEH-E", "VEH-F"]
    assert sorted(starter.ensure_calls[2:]) == sorted(healthy), starter.ensure_calls
    assert s["deferred"] == 0, s
    assert s["failed"] == 0, s
    assert len(ecs.tasks) == 7


def test_heal_restarts_dead_agents_up_to_the_cap_counting_each_once(tables):
    """7 other tasks, 3 in-window agents whose tasks died: 2 restart (9 tasks), the 3rd waits.

    Deployed: 1 restart, 2 deferred. Mutant X6b (a heal restart not counted) restarts all
    3 (10 tasks) and fails here.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(7)
    dead = [f"VEH-D{i}" for i in range(3)]
    for v in dead:
        _agent(plan, coverage, v, status="DONE", start_min=-30)

    s = _dispatch(tables, ecs)

    assert len(ecs.started) == 2, ecs.started
    assert s["deferred"] == 1, s
    assert len(ecs.tasks) == _CAP


# ── order and failure ─────────────────────────────────────────────────────────

def test_an_agent_stopped_this_tick_frees_its_slot_for_a_start_this_tick(tables):
    """At the cap, the stop pass stops VEH-S's past-window agent, and VEH-N starts in the same tick.

    The count is read after the stop pass (D8). Mutant X7 (count read before the stop pass) defers
    VEH-N and fails here.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(8, running_vehicles=("VEH-S",))
    _agent(plan, coverage, "VEH-S", status="DONE", start_min=-60, end_min=-1)
    _agent(plan, coverage, "VEH-N")

    s = _dispatch(tables, ecs)

    assert ecs.task_for("VEH-S") is None
    assert ecs.started == ["VEH-N"]
    assert s["started"] == 1, s
    assert len(ecs.tasks) == _CAP


def test_a_failed_ecs_count_starts_nothing(tables):
    """ListTasks failing: no agent starts, each due agent item is counted failed, none is left claimed.

    Mutant X8 (a failed count read as 0) starts agents and fails here.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(0)
    for i in range(3):
        _agent(plan, coverage, f"VEH-{i}")

    def _boom() -> int:
        raise RuntimeError("ListTasks throttled")

    starter = EcsStarter(ecs)
    s = _dispatch(tables, ecs, starter=starter, count=_boom)

    assert starter.ensure_calls == []
    assert s["started"] == 0, s
    assert s["failed"] == 3, s
    assert all(_status(plan, f"VEH-{i}") == "PENDING" for i in range(3))


# ── a start that fails after RunTask still holds its slot (review cycle 1 W1) ──

class _RunsThenRaisesStarter(EcsStarter):
    """Starts the task, then raises: ``_agent_start``'s SIM_TABLE write throttled after RunTask."""

    def __init__(self, ecs: FakeEcs, raise_for: str):
        super().__init__(ecs)
        self.raise_for = raise_for

    def ensure_agent(self, item: dict) -> dict:
        result = super().ensure_agent(item)
        if item["vehicleId"] == self.raise_for:
            raise RuntimeError("ThrottlingException after RunTask")
        return result


def test_a_start_that_raises_after_run_task_still_counts(tables):
    """7 other tasks, 3 due; the first start raises after RunTask: the cluster still ends at 9, not 10.

    Mutant X11 (count the start only after a clean result) starts all 3 and fails here.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(7)
    for v in ("VEH-0", "VEH-1", "VEH-2"):
        _agent(plan, coverage, v)

    s = _dispatch(tables, ecs, starter=_RunsThenRaisesStarter(ecs, "VEH-0"))

    assert ecs.started == ["VEH-0", "VEH-1"], ecs.started
    assert len(ecs.tasks) == _CAP
    assert s["failed"] == 1, s
    assert s["deferred"] == 1, s


def test_a_start_whose_finish_raises_still_counts(tables, monkeypatch):
    """The plan write after a good start raises (not a conditional failure): still 9 tasks, not 10.

    Mutant X11 fails here too.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(7)
    for v in ("VEH-0", "VEH-1", "VEH-2"):
        _agent(plan, coverage, v)
    real_finish = dispatcher.finish
    calls: list[str] = []

    def _finish_raises_once(table, item, **kw):
        calls.append(item["vehicleId"])
        if len(calls) == 1:
            raise RuntimeError("ProvisionedThroughputExceededException")
        return real_finish(table, item, **kw)

    monkeypatch.setattr(dispatcher, "finish", _finish_raises_once)
    s = _dispatch(tables, ecs)

    assert ecs.started == ["VEH-0", "VEH-1"], ecs.started
    assert len(ecs.tasks) == _CAP
    assert s["failed"] == 1, s
    assert s["deferred"] == 1, s


def test_a_heal_restart_that_raises_after_run_task_still_counts(tables):
    """7 other tasks, 3 dead in-window agents; the first restart raises after RunTask: 9 tasks, not 10.

    Mutant X11h (count a heal restart only after a clean result) restarts all 3 and fails here.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(7)
    for v in ("VEH-D0", "VEH-D1", "VEH-D2"):
        _agent(plan, coverage, v, status="DONE", start_min=-30)

    s = _dispatch(tables, ecs, starter=_RunsThenRaisesStarter(ecs, "VEH-D0"))

    assert ecs.started == ["VEH-D0", "VEH-D1"], ecs.started
    assert len(ecs.tasks) == _CAP
    assert s["failed"] == 1, s
    assert s["deferred"] == 1, s


# ── review cycle 2: a non-ok result after RunTask, a lost claim, and the accepted one-tick holds ──

class _RunsThenNotOkStarter(EcsStarter):
    """RunTask created the task, then the client saw an error: ``_agent_start`` answers 500 (non-ok)."""

    def __init__(self, ecs: FakeEcs, fail_for: str, *, retryable: bool = False):
        super().__init__(ecs)
        self.fail_for, self.retryable = fail_for, retryable

    def ensure_agent(self, item: dict) -> dict:
        result = super().ensure_agent(item)
        if item["vehicleId"] == self.fail_for:
            return {"ok": False, "retryable": self.retryable, "reason": "RunTask: read timeout"}
        return result


class _RefusesBeforeRunTaskStarter(EcsStarter):
    """A refusal before RunTask (e.g. ``_agent_start``'s certificate 409): no task started."""

    def __init__(self, ecs: FakeEcs, refuse_for: str):
        super().__init__(ecs)
        self.refuse_for = refuse_for

    def ensure_agent(self, item: dict) -> dict:
        if item["vehicleId"] == self.refuse_for:
            self.ensure_calls.append(item["vehicleId"])
            return {"ok": False, "retryable": False, "reason": "certificate store out of sync"}
        return super().ensure_agent(item)


class _AdoptThenRaisesStarter(EcsStarter):
    """Agent already running, then the simulations-row ``put_item`` raises (``ensure_agent``'s adopt path)."""

    def __init__(self, ecs: FakeEcs, raise_for: str):
        super().__init__(ecs)
        self.raise_for = raise_for

    def ensure_agent(self, item: dict) -> dict:
        result = super().ensure_agent(item)
        if item["vehicleId"] == self.raise_for:
            assert result.get("alreadyRunning") is True
            raise RuntimeError("ThrottlingException on SIM_TABLE.put_item")
        return result


def test_a_start_that_returns_non_ok_after_run_task_still_counts(tables):
    """7 other tasks, 3 due; the first start's task exists but the result is non-ok: 9 tasks, not 10.

    Mutant M2 (give the slot back on a non-ok result) starts all 3 and fails here.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(7)
    for v in ("VEH-0", "VEH-1", "VEH-2"):
        _agent(plan, coverage, v)

    s = _dispatch(tables, ecs, starter=_RunsThenNotOkStarter(ecs, "VEH-0"))

    assert ecs.started == ["VEH-0", "VEH-1"], (ecs.started, s)
    assert len(ecs.tasks) == _CAP
    assert s["failed"] == 1, s
    assert s["deferred"] == 1, s


def test_a_start_that_returns_retryable_after_run_task_still_counts(tables):
    """As above with a retryable non-ok result (the 503 shape): still 9 tasks. Mutant M2 fails here."""
    plan, coverage, _ = tables
    ecs = FakeEcs(7)
    for v in ("VEH-0", "VEH-1", "VEH-2"):
        _agent(plan, coverage, v)

    s = _dispatch(tables, ecs, starter=_RunsThenNotOkStarter(ecs, "VEH-0", retryable=True))

    assert ecs.started == ["VEH-0", "VEH-1"], (ecs.started, s)
    assert len(ecs.tasks) == _CAP


def test_a_heal_restart_that_returns_non_ok_after_run_task_still_counts(tables):
    """7 other tasks, 3 dead in-window agents; the first restart's task exists but the result is non-ok:
    9 tasks, not 10. Mutant M3 (heal gives the slot back on a non-ok result) restarts all 3 and fails here.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(7)
    for v in ("VEH-D0", "VEH-D1", "VEH-D2"):
        _agent(plan, coverage, v, status="DONE", start_min=-30)

    s = _dispatch(tables, ecs, starter=_RunsThenNotOkStarter(ecs, "VEH-D0"))

    assert ecs.started == ["VEH-D0", "VEH-D1"], (ecs.started, s)
    assert len(ecs.tasks) == _CAP


def test_a_lost_claim_takes_no_slot(tables, monkeypatch):
    """8 other tasks (1 free slot); VEH-A's claim is lost (the planner rewrote planHash), so VEH-B starts
    on this tick. Mutant M1 (take the slot before the claim) defers VEH-B and fails here.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(8)
    _agent(plan, coverage, "VEH-A")
    _agent(plan, coverage, "VEH-B")
    real_query = dispatcher.query_items

    def _stale(table, day):
        out = real_query(table, day)
        for it in out:
            if it.get("vehicleId") == "VEH-A":
                it["planHash"] = "stale"
        return out

    monkeypatch.setattr(dispatcher, "query_items", _stale)
    s = _dispatch(tables, ecs)

    assert _status(plan, "VEH-A") == "PENDING"
    assert ecs.started == ["VEH-B"], (ecs.started, s)
    assert s["deferred"] == 0, s
    assert len(ecs.tasks) == _CAP


def test_a_refusal_before_run_task_holds_the_slot_for_the_tick(tables):
    """The accepted trade-off (fail closed): VEH-0 is refused before RunTask, its slot stays taken for the
    tick, VEH-2 waits one tick and the cluster ends at 8.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(7)
    for v in ("VEH-0", "VEH-1", "VEH-2"):
        _agent(plan, coverage, v)

    s = _dispatch(tables, ecs, starter=_RefusesBeforeRunTaskStarter(ecs, "VEH-0"))

    assert ecs.started == ["VEH-1"], (ecs.started, s)
    assert len(ecs.tasks) == 8
    assert s["failed"] == 1, s
    assert s["deferred"] == 1, s
    assert _status(plan, "VEH-2") == "PENDING"


def test_an_adopt_whose_row_write_raises_holds_the_slot_for_the_tick(tables):
    """The accepted trade-off (fail closed): VEH-A's agent is already running and its simulations-row write
    raises; its slot stays taken for the tick, VEH-C waits one tick. Mutant M5 starts VEH-C and fails here.
    """
    plan, coverage, _ = tables
    ecs = FakeEcs(6, running_vehicles=("VEH-A",))
    for v in ("VEH-A", "VEH-B", "VEH-C"):
        _agent(plan, coverage, v)

    s = _dispatch(tables, ecs, starter=_AdoptThenRaisesStarter(ecs, "VEH-A"))

    assert ecs.started == ["VEH-B"], (ecs.started, s)
    assert len(ecs.tasks) == 8
    assert s["deferred"] == 1, s
