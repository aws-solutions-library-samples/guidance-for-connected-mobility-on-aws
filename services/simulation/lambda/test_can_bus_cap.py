"""A start refuses when every simulated-car CAN bus is taken (issue 2026-11-11-fwe-agent-cap-not-enforced).

Every FWE host creates vcan0..vcan9 and buses are handed out cluster-wide, so at most
FWE_CAN_BUS_COUNT agents can run. Before this fix an 11th agent was given vcan10, which no
host has, and started with no CAN bus; a failed ECS read handed out vcan0 while another car
held it; and the scan read one ListTasks page and one DescribeTasks call.

These tests pin:
- the bus count matches the live tier's CLUSTER_FWE_SLOTS and both interface loops in
  deployment/stacks/simulation_stack.py;
- `_pick_can_bus` gives the lowest free bus, refuses (503, retryable) when none is free or
  the read fails, reads every page and chunk, and counts PENDING/PROVISIONING tasks and
  tasks told to stop that haven't stopped;
- buses this process handed out, which ListTasks doesn't show yet, stay taken until ECS
  describes the task or two minutes pass;
- a replaced agent's own bus goes to its replacement only when no other is free;
- `_agent_start` refuses before it stops the car's running agent or calls RunTask;
- the fresh FWE path of `_start` refuses before any campaign write or RunTask;
- the live tier reads the refusal as retryable (a deferral, not FAILED).

The mutant battery is issues/2026-11-11-fwe-agent-cap-not-enforced/mutation/mutants.py.
"""
from __future__ import annotations

import json
import os
import re
import sys
from unittest.mock import MagicMock

import pytest

import test_cert_delivery as tcd

sl = tcd.sl

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.normpath(os.path.join(_HERE, "..", "..", ".."))
_AGENT_TD = "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:63"
_SIM_TD = "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-simulator:61"
_WORKER_TD = "arn:aws:ecs:us-west-2:111:task-definition/cms-test-sim-worker:59"
_VIN = "VINTEST0001"
_VID = "MRDN0000000000014"


# ─── Fake cluster ─────────────────────────────────────────────────────────────

def _task(n, vin=None, bus=None, *, td=_AGENT_TD, status="RUNNING", desired="RUNNING"):
    env_ecu = [{"name": "VEHICLE_NAME", "value": vin or f"VIN{n:014d}"}]
    if bus is not None:
        env_ecu.append({"name": "CAN_BUS0", "value": bus})
    return {
        "taskArn": f"arn:aws:ecs:us-west-2:111:task/cl/t{n:04d}",
        "taskDefinitionArn": td,
        "lastStatus": status,
        "desiredStatus": desired,
        "overrides": {"containerOverrides": [
            {"name": "fwe-agent", "environment": [
                {"name": "VEHICLE_NAME", "value": vin or f"VIN{n:014d}"}]},
            {"name": "vehicle-ecu", "environment": env_ecu},
        ]},
    }


def _family(td_arn):
    return td_arn.rsplit("/", 1)[-1].split(":", 1)[0]


class FakeCluster:
    """list_tasks pages (`page` ARNs each), honouring `desiredStatus` (default RUNNING, as
    ECS) and `family`; describe_tasks (≤ 100 ARNs, enforced)."""

    def __init__(self, tasks, page=100):
        self.tasks = list(tasks)
        self.page = page
        self.list_calls = []
        self.describe_sizes = []

    def list_tasks(self, **kw):
        self.list_calls.append(kw)
        desired = kw.get("desiredStatus", "RUNNING")
        arns = [t["taskArn"] for t in self.tasks
                if t.get("desiredStatus", "RUNNING") == desired
                and ("family" not in kw or _family(t["taskDefinitionArn"]) == kw["family"])]
        start = int(kw.get("nextToken") or 0)
        out = {"taskArns": arns[start:start + self.page]}
        if start + self.page < len(arns):
            out["nextToken"] = str(start + self.page)
        return out

    def describe_tasks(self, cluster, tasks):
        assert len(tasks) <= 100, "DescribeTasks takes at most 100 tasks"
        self.describe_sizes.append(len(tasks))
        wanted = set(tasks)
        return {"tasks": [t for t in self.tasks if t["taskArn"] in wanted], "failures": []}


def _install(monkeypatch, cluster, mock_ecs=None):
    mock_ecs = mock_ecs or MagicMock()
    mock_ecs.list_tasks.side_effect = cluster.list_tasks
    mock_ecs.describe_tasks.side_effect = cluster.describe_tasks
    monkeypatch.setattr(sl, "ecs", mock_ecs)
    return mock_ecs


def _full(n=10, start=1):
    return [_task(start + i, bus=f"vcan{i}") for i in range(n)]


def _body(resp):
    return json.loads(resp["body"])


def _bus_of(run_task_kwargs):
    for c in run_task_kwargs["overrides"]["containerOverrides"]:
        for e in c.get("environment", []):
            if e["name"] == "CAN_BUS0":
                return e["value"]
    raise AssertionError("no CAN_BUS0 in run_task overrides")


@pytest.fixture(autouse=True)
def _no_real_simulations_table(monkeypatch):
    monkeypatch.setattr(sl, "SIM_TABLE", MagicMock())


# ─── The count ───────────────────────────────────────────────────────────────

def test_bus_count_matches_the_live_tier_and_the_host_interfaces():
    """10, the live tier's CLUSTER_FWE_SLOTS, and both vcan loops in the stack."""
    sys.path.insert(0, os.path.join(_HERE, "..", "live_tier"))
    try:
        import planner as _planner
    finally:
        sys.path.pop(0)
    src = open(os.path.join(_REPO, "deployment", "stacks", "simulation_stack.py")).read()
    seq = re.findall(r"for i in \$\(seq 0 (\d+)\); do ip link add dev vcan\$i", src)
    unit = re.findall(r"for i in ((?:\d+ )+\d+); do ip link add dev vcan\$i", src)
    assert len(seq) == 1 and len(unit) == 1, (seq, unit)
    assert unit[0].split() == [str(i) for i in range(len(unit[0].split()))], unit
    assert sl.FWE_CAN_BUS_COUNT == 10
    assert sl.FWE_CAN_BUS_COUNT == _planner.CLUSTER_FWE_SLOTS
    assert sl.FWE_CAN_BUS_COUNT == int(seq[0]) + 1 == len(unit[0].split())


# ─── _pick_can_bus ───────────────────────────────────────────────────────────

def test_ten_buses_taken_refuses_with_a_retryable_503(monkeypatch):
    _install(monkeypatch, FakeCluster(_full()))
    bus, refusal = sl._pick_can_bus()
    assert bus is None
    assert refusal["statusCode"] == 503
    body = _body(refusal)
    assert body["reason"] == "no_free_can_bus"
    assert body["retryable"] is True and body["success"] is False
    assert body["busesInUse"] == 10 and body["busCount"] == 10
    assert "All 10 simulated-car slots are in use" in body["error"]
    assert "vcan0-vcan9" in body["error"]


def test_nine_taken_gives_the_tenth(monkeypatch):
    _install(monkeypatch, FakeCluster(_full(9)))
    assert sl._pick_can_bus() == ("vcan9", None)


def test_the_lowest_free_bus_is_given(monkeypatch):
    _install(monkeypatch, FakeCluster([_task(1, bus="vcan0"), _task(2, bus="vcan2")]))
    assert sl._pick_can_bus() == ("vcan1", None)


def test_an_empty_cluster_gives_vcan0(monkeypatch):
    _install(monkeypatch, FakeCluster([]))
    assert sl._pick_can_bus() == ("vcan0", None)


def test_a_bus_out_of_range_takes_no_slot(monkeypatch):
    """A task left on vcan10 by the old code holds no real bus."""
    _install(monkeypatch, FakeCluster(_full(9) + [_task(50, bus="vcan10")]))
    assert sl._pick_can_bus() == ("vcan9", None)


@pytest.mark.parametrize("which", ["list_tasks", "describe_tasks"])
def test_a_failed_read_refuses_instead_of_giving_vcan0(monkeypatch, which):
    mock_ecs = _install(monkeypatch, FakeCluster(_full(3)))
    getattr(mock_ecs, which).side_effect = RuntimeError("ThrottlingException")
    bus, refusal = sl._pick_can_bus()
    assert bus is None
    assert refusal["statusCode"] == 503
    assert _body(refusal)["reason"] == "can_bus_lookup_failed"
    assert _body(refusal)["retryable"] is True


def test_every_list_page_is_read(monkeypatch):
    cluster = FakeCluster(_full(), page=5)
    _install(monkeypatch, cluster)
    bus, refusal = sl._pick_can_bus()
    assert bus is None and _body(refusal)["reason"] == "no_free_can_bus"
    running = [c for c in cluster.list_calls if c.get("desiredStatus") == "RUNNING"]
    assert len(running) == 2
    assert {c.get("desiredStatus") for c in cluster.list_calls} == {"RUNNING", "STOPPED"}


def test_every_describe_chunk_is_read(monkeypatch):
    """140 MQTT workers (no CAN bus) listed first, then 10 agents: 2 chunks."""
    workers = [_task(1000 + i, td=_WORKER_TD) for i in range(140)]
    cluster = FakeCluster(workers + _full(), page=100)
    _install(monkeypatch, cluster)
    bus, refusal = sl._pick_can_bus()
    assert bus is None and _body(refusal)["reason"] == "no_free_can_bus"
    assert cluster.describe_sizes == [100, 50]


@pytest.mark.parametrize("status", ["PENDING", "PROVISIONING", "ACTIVATING"])
def test_a_starting_task_holds_its_bus(monkeypatch, status):
    tasks = _full(9) + [_task(60, bus="vcan9", status=status)]
    _install(monkeypatch, FakeCluster(tasks))
    assert _body(sl._pick_can_bus()[1])["reason"] == "no_free_can_bus"


@pytest.mark.parametrize("status", ["STOPPED", "DEPROVISIONING", "DELETED"])
def test_a_stopped_task_frees_its_bus(monkeypatch, status):
    tasks = _full(9) + [_task(60, bus="vcan9", status=status, desired="STOPPED")]
    _install(monkeypatch, FakeCluster(tasks))
    assert sl._pick_can_bus() == ("vcan9", None)


@pytest.mark.parametrize("status", ["RUNNING", "DEACTIVATING", "STOPPING"])
def test_a_task_told_to_stop_holds_its_bus_until_it_has(monkeypatch, status):
    """desiredStatus STOPPED: its containers (and its bus) live up to the stop timeout."""
    tasks = _full(9) + [_task(60, bus="vcan9", status=status, desired="STOPPED")]
    _install(monkeypatch, FakeCluster(tasks))
    assert _body(sl._pick_can_bus()[1])["reason"] == "no_free_can_bus"


@pytest.mark.parametrize("value", ["vcanX", "vcan", "can0", "", "vcan-1", "vcan\u00b2"])
def test_a_malformed_bus_value_is_ignored(monkeypatch, value):
    """One odd CAN_BUS0 must not hold a bus, nor make every start fail."""
    _install(monkeypatch, FakeCluster(_full(9) + [_task(61, bus=value)]))
    assert sl._pick_can_bus() == ("vcan9", None)


def test_buses_in_use_counts_only_real_buses(monkeypatch):
    _install(monkeypatch, FakeCluster(_full() + [_task(50, bus="vcan10")]))
    assert _body(sl._pick_can_bus()[1])["busesInUse"] == 10


def test_replacing_an_agent_left_on_vcan10_at_the_cap_refuses(monkeypatch):
    """Its own bus doesn't exist: never hand vcan10 out again."""
    leftover = _task(50, bus="vcan10")
    _install(monkeypatch, FakeCluster(_full() + [leftover]))
    bus, refusal = sl._pick_can_bus(replacing_task_arn=leftover["taskArn"])
    assert bus is None and _body(refusal)["reason"] == "no_free_can_bus"


def test_a_replacement_prefers_another_free_bus(monkeypatch):
    tasks = _full(9)  # vcan0..vcan8; the replaced agent is the one on vcan3
    _install(monkeypatch, FakeCluster(tasks))
    assert sl._pick_can_bus(replacing_task_arn=tasks[3]["taskArn"]) == ("vcan9", None)


def test_a_replacement_at_the_cap_takes_its_own_bus(monkeypatch):
    tasks = _full()
    _install(monkeypatch, FakeCluster(tasks))
    assert sl._pick_can_bus(replacing_task_arn=tasks[3]["taskArn"]) == ("vcan3", None)


def test_a_replacement_never_takes_a_bus_another_task_shares(monkeypatch):
    """The replaced agent's trip task (fwe-simulator) sits on the same bus."""
    tasks = _full() + [_task(70, bus="vcan3", td=_SIM_TD)]
    _install(monkeypatch, FakeCluster(tasks))
    bus, refusal = sl._pick_can_bus(replacing_task_arn=tasks[3]["taskArn"])
    assert bus is None and _body(refusal)["reason"] == "no_free_can_bus"


# ─── _agent_start ────────────────────────────────────────────────────────────

def _agent_start_world(monkeypatch, tasks):
    mock_ecs = MagicMock()
    tcd._wire_agent_start(monkeypatch, mock_ecs, tcd._MIGRATED_ROW)
    _install(monkeypatch, FakeCluster(tasks), mock_ecs)
    return mock_ecs


def test_agent_start_at_the_cap_refuses_and_starts_nothing(monkeypatch):
    mock_ecs = _agent_start_world(monkeypatch, _full())
    resp = sl._agent_start({"vin": _VIN, "vehicleId": _VID})
    assert resp["statusCode"] == 503
    assert _body(resp)["reason"] == "no_free_can_bus"
    mock_ecs.run_task.assert_not_called()
    mock_ecs.stop_task.assert_not_called()


def test_agent_start_below_the_cap_starts_on_the_free_bus(monkeypatch):
    mock_ecs = _agent_start_world(monkeypatch, _full(9))
    resp = sl._agent_start({"vin": _VIN, "vehicleId": _VID})
    assert resp["statusCode"] == 200, resp
    assert _bus_of(mock_ecs.run_task.call_args.kwargs) == "vcan9"


def test_a_refused_replacement_leaves_the_running_agent_alone(monkeypatch):
    """The car's agent is on vcan3 and so is its trip task; the other 9 buses are taken."""
    own = _task(4, vin=_VIN, bus="vcan3")
    tasks = [t for t in _full() if t["taskArn"] != _full()[3]["taskArn"]] + [
        own, _task(70, vin=_VIN, bus="vcan3", td=_SIM_TD)]
    mock_ecs = _agent_start_world(monkeypatch, tasks)
    resp = sl._agent_start({"vin": _VIN, "vehicleId": _VID})
    assert resp["statusCode"] == 503 and _body(resp)["reason"] == "no_free_can_bus"
    mock_ecs.stop_task.assert_not_called()
    mock_ecs.run_task.assert_not_called()


def test_a_replacement_at_the_cap_reuses_its_own_bus(monkeypatch):
    own = _task(4, vin=_VIN, bus="vcan3")
    tasks = [t for t in _full() if t["taskArn"] != _full()[3]["taskArn"]] + [own]
    mock_ecs = _agent_start_world(monkeypatch, tasks)
    resp = sl._agent_start({"vin": _VIN, "vehicleId": _VID})
    assert resp["statusCode"] == 200, resp
    mock_ecs.stop_task.assert_called_once()
    assert mock_ecs.stop_task.call_args.kwargs["task"] == own["taskArn"]
    assert _bus_of(mock_ecs.run_task.call_args.kwargs) == "vcan3"


def test_agent_start_with_a_failed_read_refuses(monkeypatch):
    mock_ecs = _agent_start_world(monkeypatch, _full(2))
    mock_ecs.describe_tasks.side_effect = RuntimeError("ServerException")
    resp = sl._agent_start({"vin": _VIN, "vehicleId": _VID})
    assert resp["statusCode"] == 503
    assert _body(resp)["reason"] == "can_bus_lookup_failed"
    mock_ecs.run_task.assert_not_called()


# ─── _start, fresh FWE path ──────────────────────────────────────────────────

def _fresh_start_world(monkeypatch, tasks):
    mock_ecs = MagicMock()
    tcd._wire_start_fwe(monkeypatch, mock_ecs, tcd._MIGRATED_ROW)
    _install(monkeypatch, FakeCluster(tasks), mock_ecs)
    writes = []
    monkeypatch.setattr(sl, "_ensure_telemetry_campaign",
                        lambda vin: writes.append(("telemetry", vin)) or ({"id": "c"}, False))
    monkeypatch.setattr(sl, "_ensure_uds_campaign",
                        lambda *a, **k: writes.append(("uds", a)))
    monkeypatch.setattr(sl, "_suspend_stale_uds_campaigns_for_vin",
                        lambda vin: writes.append(("suspend", vin)))
    return mock_ecs, writes


_FRESH = {"mode": "fwe", "trips": 1, "vehicles": [{"vin": _VIN, "vehicleId": _VID}]}


def test_a_fresh_fwe_run_at_the_cap_refuses_before_any_write(monkeypatch):
    mock_ecs, writes = _fresh_start_world(monkeypatch, _full())
    resp = sl._start(dict(_FRESH))
    assert resp["statusCode"] == 503
    assert _body(resp)["reason"] == "no_free_can_bus"
    assert writes == []
    mock_ecs.run_task.assert_not_called()


def test_a_fresh_fwe_run_below_the_cap_starts_its_agent_on_the_free_bus(monkeypatch):
    mock_ecs, writes = _fresh_start_world(monkeypatch, _full(9))
    resp = sl._start(dict(_FRESH))
    assert resp["statusCode"] == 200, resp
    agent_calls = [c.kwargs for c in mock_ecs.run_task.call_args_list
                   if any(o["name"] == "vehicle-ecu"
                          for o in c.kwargs["overrides"]["containerOverrides"])]
    assert len(agent_calls) == 1
    assert _bus_of(agent_calls[0]) == "vcan9"
    assert ("telemetry", _VIN) in writes


def test_a_run_on_a_car_whose_agent_runs_is_not_refused_at_the_cap(monkeypatch):
    """The car's own agent is one of the 10: the run goes to it as a trip intent."""
    tasks = _full()
    tasks[3] = _task(4, vin=_VIN, bus="vcan3")
    mock_ecs, writes = _fresh_start_world(monkeypatch, tasks)
    resp = sl._start(dict(_FRESH))
    assert resp["statusCode"] == 200, resp
    assert _body(resp)["task_arn"] == tasks[3]["taskArn"]
    mock_ecs.run_task.assert_not_called()


def test_a_fresh_fwe_run_with_a_failed_read_refuses_before_any_write(monkeypatch):
    mock_ecs, writes = _fresh_start_world(monkeypatch, _full(2))
    real_list = mock_ecs.list_tasks.side_effect

    def _list(**kw):  # _check_running_tasks's read works; the bus read's STOPPED list fails
        if kw.get("desiredStatus") == "STOPPED":
            raise RuntimeError("ThrottlingException")
        return real_list(**kw)
    mock_ecs.list_tasks.side_effect = _list
    resp = sl._start(dict(_FRESH))
    assert resp["statusCode"] == 503
    assert _body(resp)["reason"] == "can_bus_lookup_failed"
    assert writes == []
    mock_ecs.run_task.assert_not_called()


def test_a_live_tier_drive_with_no_agent_at_the_cap_keeps_its_own_answer(monkeypatch):
    """A live-tier drive never starts an agent, so no bus is picked for it."""
    mock_ecs, writes = _fresh_start_world(monkeypatch, _full())
    resp = sl._start(dict(_FRESH), live_tier={"plan_item": "2026-11-11#drive#x",
                                               "extra_args": []})
    assert resp["statusCode"] == 503
    assert _body(resp)["reason"] == "live_tier_fwe_agent_not_running"
    mock_ecs.run_task.assert_not_called()


# ─── Starts in a row, before ListTasks shows them ────────────────────────────

def _lagging_agent_start_world(monkeypatch, tasks):
    """RunTask answers with a new ARN; ListTasks never shows it (it lags)."""
    mock_ecs = _agent_start_world(monkeypatch, tasks)
    started = iter(f"arn:aws:ecs:us-west-2:111:task/cl/new{i}" for i in range(10))
    mock_ecs.run_task.side_effect = lambda **kw: {"tasks": [{"taskArn": next(started)}]}
    return mock_ecs


def _start_car(n):
    return sl._agent_start({"vin": f"VINLAG{n:05d}", "vehicleId": _VID})


def test_starts_in_a_row_get_different_buses_and_the_cap_holds(monkeypatch):
    mock_ecs = _lagging_agent_start_world(monkeypatch, _full(8))
    assert _start_car(1)["statusCode"] == 200
    assert _start_car(2)["statusCode"] == 200
    buses = [_bus_of(c.kwargs) for c in mock_ecs.run_task.call_args_list]
    assert buses == ["vcan8", "vcan9"]
    third = _start_car(3)
    assert third["statusCode"] == 503 and _body(third)["reason"] == "no_free_can_bus"
    assert mock_ecs.run_task.call_count == 2


def test_a_remembered_start_expires(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(sl, "_bus_clock", lambda: clock[0])
    mock_ecs = _lagging_agent_start_world(monkeypatch, _full(9))
    assert _start_car(1)["statusCode"] == 200
    assert _body(_start_car(2))["reason"] == "no_free_can_bus"
    clock[0] += sl._RECENT_BUS_TTL_S + 1
    assert _start_car(3)["statusCode"] == 200
    assert _bus_of(mock_ecs.run_task.call_args.kwargs) == "vcan9"


def test_the_memory_outlasts_listtasks_lag():
    """Long enough to cover ListTasks lag, short enough to forget a failed start soon."""
    assert 60 <= sl._RECENT_BUS_TTL_S <= 300


def test_a_remembered_start_listed_but_not_described_keeps_its_bus(monkeypatch):
    """List/describe lag: ECS lists the ARN but DescribeTasks doesn't return it yet."""
    cluster = FakeCluster(_full(9))
    mock_ecs = _agent_start_world(monkeypatch, [])
    _install(monkeypatch, cluster, mock_ecs)
    mock_ecs.run_task.side_effect = lambda **kw: {"tasks": [{"taskArn": "arn:x/new0"}]}
    assert _start_car(1)["statusCode"] == 200
    real_list = cluster.list_tasks

    def _list(**kw):
        out = real_list(**kw)
        if kw.get("desiredStatus", "RUNNING") == "RUNNING" and not kw.get("nextToken"):
            out = {**out, "taskArns": out["taskArns"] + ["arn:x/new0"]}
        return out
    mock_ecs.list_tasks.side_effect = _list
    assert _body(sl._pick_can_bus()[1])["reason"] == "no_free_can_bus"


def test_a_remembered_start_that_ecs_lists_as_stopped_frees_its_bus(monkeypatch):
    """Once ECS lists the task, ECS is the record, even before the TTL."""
    cluster = FakeCluster(_full(9))
    mock_ecs = _agent_start_world(monkeypatch, [])
    _install(monkeypatch, cluster, mock_ecs)
    mock_ecs.run_task.side_effect = lambda **kw: {"tasks": [{"taskArn": "arn:x/new0"}]}
    assert _start_car(1)["statusCode"] == 200
    cluster.tasks.append({**_task(99, bus="vcan9", status="STOPPED", desired="STOPPED"),
                          "taskArn": "arn:x/new0"})
    assert sl._pick_can_bus() == ("vcan9", None)


def test_a_fresh_fwe_run_remembers_its_agents_bus(monkeypatch):
    mock_ecs, _ = _fresh_start_world(monkeypatch, _full(9))
    mock_ecs.run_task.side_effect = lambda **kw: {"tasks": [{"taskArn": "arn:x/fresh"}]}
    assert sl._start(dict(_FRESH))["statusCode"] == 200
    assert _body(sl._pick_can_bus()[1])["reason"] == "no_free_can_bus"


# ─── The live tier reads the refusal as a deferral ───────────────────────────

def test_the_live_tier_reads_the_refusal_as_retryable(monkeypatch):
    import live_tier_handlers as lth
    _install(monkeypatch, FakeCluster(_full()))
    _, refusal = sl._pick_can_bus()
    parsed = lth._parse_agent_resp(refusal)
    assert parsed["ok"] is False
    assert parsed["retryable"] is True
    assert "All 10 simulated-car slots are in use" in parsed["reason"]
