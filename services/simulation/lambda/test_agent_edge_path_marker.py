"""The sim Lambda records `edgePath` on agent start and clears it on a confirmed stop.

spec 2026-12-10-one-cloud-connection-per-car D12 "Per-car routing during P2-P4": the
commands Lambda sends protobuf only when the vehicle row's `edgePath == "fwe-only"`.
`_agent_start` reads `CMS_EDGE_PATH` from the fwe-agent container of the revision
`run_task` actually started; `_agent_stop` removes `edgePath` once the stop is confirmed.

Run from the worktree root:
    python -m pytest services/simulation/lambda/test_agent_edge_path_marker.py -q
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import test_cert_delivery as tcd
from test_agent_stop_confirmed import TASK, VIN, OTHER_VIN, world  # noqa: F401  (fixture)

sl = tcd.sl

START = {"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}
STARTED_TD = "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:61"


def _task_def(edge_value=None, container="fwe-agent"):
    """A revision whose `container` carries CMS_EDGE_PATH=edge_value (None: no entry)."""
    env = [{"name": "OTHER", "value": "x"}]
    if edge_value is not None:
        env.append({"name": "CMS_EDGE_PATH", "value": edge_value})
    plain = [{"name": "OTHER", "value": "x"}]
    containers = [
        {"name": "cert-init", "environment": env if container == "cert-init" else plain},
        {"name": "fwe-agent", "environment": env if container == "fwe-agent" else plain},
        {"name": "vehicle-ecu", "environment": plain},
    ]
    return {"taskDefinition": {"taskDefinitionArn": STARTED_TD,
                               "containerDefinitions": containers}}


@pytest.fixture
def start_world(monkeypatch):
    """`_agent_start` wired as in test_agent_start_marker; events records ECS + vehicles writes."""
    monkeypatch.setattr(sl, "SIM_TABLE", MagicMock())
    mock_ecs = MagicMock()
    tcd._wire_agent_start(monkeypatch, mock_ecs, tcd._MIGRATED_ROW)
    events = []
    mock_ecs.run_task.side_effect = lambda **kw: (events.append(("run_task",)), {
        "tasks": [{"taskArn": "arn:aws:ecs:us-west-2:111:task/cl/agent-bbb",
                   "taskDefinitionArn": STARTED_TD}]})[1]
    mock_ecs.describe_task_definition.return_value = _task_def("fwe-only")
    vehicles_name = f"cms-{sl.STAGE}-storage-vehicles"
    vehicles = tcd.located_vehicle_table(vehicles_name)
    vehicles.update_item.side_effect = lambda **kw: events.append(("update_item", kw))
    original_table = sl.ddb.Table

    def _table(name):
        return vehicles if name == vehicles_name else original_table(name)

    monkeypatch.setattr(sl.ddb, "Table", _table)
    return {"ecs": mock_ecs, "events": events}


def _edge_writes(events):
    return [e[1] for e in events
            if e[0] == "update_item" and "edgePath" in e[1].get("UpdateExpression", "")]


def _set_fwe_only():
    return {"Key": {"vehicleId": START["vehicleId"]},
            "UpdateExpression": "SET edgePath = :v",
            "ExpressionAttributeValues": {":v": "fwe-only"},
            "ConditionExpression": "attribute_exists(vehicleId)"}


def _remove():
    return {"Key": {"vehicleId": START["vehicleId"]}, "UpdateExpression": "REMOVE edgePath",
            "ConditionExpression": "attribute_exists(vehicleId)"}


# ── Start ─────────────────────────────────────────────────────────────────────

def test_fwe_only_marker_sets_edge_path_after_run_task(start_world):
    """Mutant: writing before run_task (the order check fails)."""
    assert sl._agent_start(dict(START))["statusCode"] == 200
    assert _edge_writes(start_world["events"]) == [_set_fwe_only()]
    names = [e[0] for e in start_world["events"]]
    assert names.index("run_task") < names.index("update_item"), names


def test_reads_the_revision_run_task_started(start_world):
    """F4.1: the revision is described once, before run_task, and run_task is pinned to it."""
    sl._agent_start(dict(START))
    assert start_world["ecs"].describe_task_definition.call_args_list == [
        ((), {"taskDefinition": sl._task_family(sl.os.environ.get("FWE_TASK_DEF", sl.TASK_DEF))})]
    assert [c.kwargs["taskDefinition"] for c in start_world["ecs"].run_task.call_args_list] == [
        STARTED_TD]


@pytest.mark.parametrize("value", [None, "FWE-ONLY", "Fwe-Only", " fwe-only", "fwe-only ",
                                   "", "dual", "fwe"])
def test_absent_or_other_value_removes_edge_path(start_world, value):
    """Mutants: SET when absent; case-insensitive compare (FWE-ONLY); strip (' fwe-only')."""
    start_world["ecs"].describe_task_definition.return_value = _task_def(value)
    assert sl._agent_start(dict(START))["statusCode"] == 200
    assert _edge_writes(start_world["events"]) == [_remove()]


def test_marker_on_another_container_does_not_count(start_world):
    """Only the fwe-agent container's environment is the marker."""
    start_world["ecs"].describe_task_definition.return_value = _task_def("fwe-only", "cert-init")
    sl._agent_start(dict(START))
    assert _edge_writes(start_world["events"]) == [_remove()]


def test_unreadable_task_definition_refuses_the_start(start_world, capsys):
    """F4.1: the vehicle-ecu command depends on the revision, so an unreadable one
    starts nothing (a wrong command on either revision is a dead car)."""
    start_world["ecs"].describe_task_definition.side_effect = RuntimeError("ECS 503")
    resp = sl._agent_start(dict(START))
    assert resp["statusCode"] == 503, resp
    start_world["ecs"].run_task.assert_not_called()
    start_world["ecs"].stop_task.assert_not_called()
    assert _edge_writes(start_world["events"]) == []
    assert "launch refused" in capsys.readouterr().out


def test_failed_run_task_writes_nothing(start_world):
    start_world["ecs"].run_task.side_effect = RuntimeError("RunTask boom")
    assert sl._agent_start(dict(START))["statusCode"] == 500
    assert [e[0] for e in start_world["events"]] == []
    assert start_world["ecs"].describe_task_definition.call_count == 1


def test_run_task_with_no_task_writes_nothing(start_world):
    start_world["ecs"].run_task.side_effect = lambda **kw: {"tasks": [], "failures": ["x"]}
    assert sl._agent_start(dict(START))["statusCode"] == 500
    assert [e[0] for e in start_world["events"]] == []


# ── Stop ──────────────────────────────────────────────────────────────────────

def _edge(world, vid):
    item = world["vehicles"].get_item(Key={"vehicleId": vid}, ConsistentRead=True)["Item"]
    return {k: v for k, v in item.items() if k in ("edgePath", "connectionStatus")}


def _seed_edge(world):
    for v in (VIN, OTHER_VIN):
        world["vehicles"].update_item(Key={"vehicleId": v}, UpdateExpression="SET edgePath = :v",
                                      ExpressionAttributeValues={":v": "fwe-only"})


def test_confirmed_stop_removes_edge_path_from_that_car_only(world):  # noqa: F811
    """Mutant: skipping the REMOVE on stop."""
    _seed_edge(world)
    assert sl._agent_stop({"vin": VIN, "vehicleId": VIN})["statusCode"] == 200
    assert _edge(world, VIN) == {"connectionStatus": "disconnected"}
    assert _edge(world, OTHER_VIN) == {"connectionStatus": "connected", "edgePath": "fwe-only"}


def test_unconfirmed_stop_leaves_edge_path(world):  # noqa: F811
    _seed_edge(world)
    world["ecs"].fail_stop[TASK] = 1
    assert sl._agent_stop({"vin": VIN, "vehicleId": VIN})["statusCode"] == 503
    assert _edge(world, VIN) == {"connectionStatus": "connected", "edgePath": "fwe-only"}


def test_cluster_stop_removes_edge_path_from_every_stopped_car(world):  # noqa: F811
    _seed_edge(world)
    assert sl._agent_stop({})["statusCode"] == 200
    assert _edge(world, VIN) == {"connectionStatus": "disconnected"}
    assert _edge(world, OTHER_VIN) == {"connectionStatus": "disconnected"}


# ── Fix F3.2: every agent launch and stop path (Group 3 review cycle 1, Warning 2) ────

import json  # noqa: E402

import test_start_home_location as hl  # noqa: E402

FRESH_AGENT = "arn:aws:ecs:us-west-2:111:task/cl/agent-aaa"


def _clear(vid):
    return {"Key": {"vehicleId": vid}, "UpdateExpression": "REMOVE edgePath",
            "ConditionExpression": "attribute_exists(edgePath)"}


def _set(vid):
    return {"Key": {"vehicleId": vid}, "UpdateExpression": "SET edgePath = :v",
            "ExpressionAttributeValues": {":v": "fwe-only"},
            "ConditionExpression": "attribute_exists(vehicleId)"}


@pytest.fixture
def fresh_world(monkeypatch):
    """`_start` in FWE mode with no running agent; events records run_task/stop_task and
    the vehicles-table writes in order."""
    ecs, vehicles, _, writes = hl._wire(monkeypatch, vehicle=hl._vehicle())
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sim", lambda sim_id: None)
    events = []
    ecs.run_task.side_effect = lambda **kw: (events.append(("run_task",)), {
        "tasks": [{"taskArn": FRESH_AGENT, "taskDefinitionArn": STARTED_TD}], "failures": []})[1]
    ecs.stop_task.side_effect = lambda **kw: events.append(("stop_task", kw["task"]))
    ecs.describe_task_definition.return_value = _task_def("fwe-only")
    vehicles.update_item = lambda **kw: events.append(("update_item", kw))
    return {"ecs": ecs, "events": events}


def test_a_fresh_start_records_edge_path_after_its_agent_run_task(fresh_world):
    """Mutant: skip _record_edge_path in _start."""
    assert sl._start(dict(hl.RUN))["statusCode"] == 200
    assert _edge_writes(fresh_world["events"]) == [_set(hl.VEHICLE_ID)]
    names = [e[0] for e in fresh_world["events"]]
    assert names.index("run_task") < names.index("update_item"), names
    assert fresh_world["ecs"].describe_task_definition.call_count == 1
    assert [c.kwargs["taskDefinition"] for c in fresh_world["ecs"].run_task.call_args_list
            if any(o.get("name") == "vehicle-ecu"
                   for o in c.kwargs["overrides"]["containerOverrides"])] == [STARTED_TD]


def test_a_fresh_start_whose_agent_fails_writes_no_edge_path(fresh_world):
    fresh_world["ecs"].run_task.side_effect = RuntimeError("capacity")
    assert sl._start(dict(hl.RUN))["statusCode"] == 500
    assert _edge_writes(fresh_world["events"]) == []


def test_a_released_fresh_agent_clears_edge_path_after_the_stop(fresh_world, monkeypatch):
    """Mutant: skip the clear in _release_fresh_agent."""
    monkeypatch.setattr(sl, "_write_trip_intent",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError("throttled")))
    assert sl._start(dict(hl.RUN))["statusCode"] == 500
    assert _edge_writes(fresh_world["events"]) == [_set(hl.VEHICLE_ID), _clear(hl.VEHICLE_ID)]
    names = [e[0] for e in fresh_world["events"]]
    assert names.index("stop_task") < len(names) - 1 - names[::-1].index("update_item"), names


def test_a_release_whose_stop_fails_leaves_edge_path(fresh_world, monkeypatch):
    monkeypatch.setattr(sl, "_write_trip_intent",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError("throttled")))
    fresh_world["ecs"].stop_task.side_effect = RuntimeError("ECS 503")
    assert sl._start(dict(hl.RUN))["statusCode"] == 500
    assert _edge_writes(fresh_world["events"]) == [_set(hl.VEHICLE_ID)]


# _stop(sim_id)

def _stop_world(monkeypatch, row, *, fail_stop=()):
    sim_table = MagicMock()
    sim_table.get_item.return_value = {"Item": row}
    monkeypatch.setattr(sl, "SIM_TABLE", sim_table)
    ecs = MagicMock()
    events = []

    def _stop_task(**kw):
        if kw["task"] in fail_stop:
            raise RuntimeError("ECS 503")
        events.append(("stop_task", kw["task"]))
    ecs.stop_task.side_effect = _stop_task
    monkeypatch.setattr(sl, "ecs", ecs)
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sim", lambda sid: None)
    monkeypatch.setattr(sl, "_remove_trip_intent", lambda vid, sid: events.append(("intent", vid)))
    vehicles = MagicMock()
    vehicles.update_item.side_effect = lambda **kw: events.append(("update_item", kw))
    monkeypatch.setattr(sl.ddb, "Table", lambda name: vehicles)
    assert sl._stop(row["simulationId"])["statusCode"] == 200
    return events


_TRIP_TASK = "arn:aws:ecs:us-west-2:111:task/cl/trip-ttt"
_CFG = json.dumps({"vehicles": [{"vehicleId": hl.VEHICLE_ID, "vin": hl.VIN}]})


def test_stop_clears_edge_path_after_the_agent_stop(monkeypatch):
    """Mutant: skip the clear in _stop."""
    events = _stop_world(monkeypatch, {"simulationId": "s1", "taskArn": _TRIP_TASK,
                                       "agentTaskArn": FRESH_AGENT, "config": _CFG})
    assert _edge_writes(events) == [_clear(hl.VEHICLE_ID)]
    names = [e[0] for e in events]
    assert names == ["stop_task", "stop_task", "update_item", "intent"], names


def test_stop_whose_agent_stop_fails_leaves_edge_path(monkeypatch):
    events = _stop_world(monkeypatch, {"simulationId": "s2", "taskArn": _TRIP_TASK,
                                       "agentTaskArn": FRESH_AGENT, "config": _CFG},
                         fail_stop={FRESH_AGENT})
    assert _edge_writes(events) == []


def test_stop_of_a_sidecar_run_clears_when_its_task_stop_was_the_agent(monkeypatch):
    """A sidecar run's taskArn is its agent; the first stop is the one that counts."""
    row = {"simulationId": "s3", "taskArn": FRESH_AGENT, "agentTaskArn": FRESH_AGENT,
           "vehicleIdForTrips": hl.VEHICLE_ID}
    calls = {"n": 0}
    sim_table = MagicMock()
    sim_table.get_item.return_value = {"Item": row}
    monkeypatch.setattr(sl, "SIM_TABLE", sim_table)
    ecs = MagicMock()

    def _stop_task(**kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("already stopping")
    ecs.stop_task.side_effect = _stop_task
    monkeypatch.setattr(sl, "ecs", ecs)
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sim", lambda sid: None)
    monkeypatch.setattr(sl, "_remove_trip_intent", lambda vid, sid: None)
    vehicles = MagicMock()
    monkeypatch.setattr(sl.ddb, "Table", lambda name: vehicles)
    assert sl._stop("s3")["statusCode"] == 200
    assert [c.kwargs for c in vehicles.update_item.call_args_list] == [_clear(hl.VEHICLE_ID)]


def test_stop_of_an_mqtt_direct_run_writes_no_edge_path(monkeypatch):
    events = _stop_world(monkeypatch, {"simulationId": "s4", "taskArn": _TRIP_TASK,
                                       "config": _CFG})
    assert _edge_writes(events) == []


# _agent_start replacing a running agent

def test_agent_start_replacing_an_agent_clears_then_records(start_world, monkeypatch):
    old = "arn:aws:ecs:us-west-2:111:task/cl/agent-old"
    monkeypatch.setattr(sl, "_check_running_tasks", lambda vin, strict=False: old)
    start_world["ecs"].stop_task.side_effect = lambda **kw: start_world["events"].append(
        ("stop_task",))
    assert sl._agent_start(dict(START))["statusCode"] == 200
    assert _edge_writes(start_world["events"]) == [_clear(START["vehicleId"]), _set_fwe_only()]
    names = [e[0] for e in start_world["events"]]
    assert names[:2] == ["stop_task", "update_item"], names


# MQTT Direct /start

_MQTT = {"mode": "mqtt_direct", "trips": 1,
         "vehicles": [{"vehicleId": "VEH-A", "vin": "VINA"}, {"vin": "VINB"}]}


@pytest.fixture
def mqtt_world(monkeypatch):
    monkeypatch.setattr(sl, "SIM_TABLE", MagicMock())
    ecs = MagicMock()
    events = []
    ecs.run_task.side_effect = lambda **kw: (events.append(("run_task",)), {
        "tasks": [{"taskArn": "arn:aws:ecs:us-west-2:111:task/cl/worker"}], "failures": []})[1]
    monkeypatch.setattr(sl, "ecs", ecs)
    vehicles = MagicMock()
    vehicles.get_item.return_value = {"Item": {}}
    vehicles.update_item.side_effect = lambda **kw: events.append(("update_item", kw))
    monkeypatch.setattr(sl.ddb, "Table", lambda name: vehicles)
    return {"ecs": ecs, "events": events, "vehicles": vehicles}


def test_mqtt_direct_start_removes_edge_path_for_each_car_before_launch(mqtt_world):
    """Mutant: MQTT Direct start without the REMOVE."""
    assert sl._start(dict(_MQTT))["statusCode"] == 200
    assert _edge_writes(mqtt_world["events"]) == [_clear("VEH-A"), _clear("VINB")]
    assert [e[0] for e in mqtt_world["events"]] == ["update_item", "update_item", "run_task"]


def test_mqtt_direct_start_with_no_marker_proceeds(mqtt_world):
    from botocore.exceptions import ClientError
    mqtt_world["vehicles"].update_item.side_effect = ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "failed"}}, "UpdateItem")
    assert sl._start(dict(_MQTT))["statusCode"] == 200
    assert mqtt_world["ecs"].run_task.call_count == 1


def test_mqtt_direct_start_refuses_when_the_removal_fails(mqtt_world):
    mqtt_world["vehicles"].update_item.side_effect = RuntimeError("throttled")
    resp = sl._start(dict(_MQTT))
    assert resp["statusCode"] == 503, resp
    assert json.loads(resp["body"])["reason"] == "edge_path_not_cleared"
    mqtt_world["ecs"].run_task.assert_not_called()


# Suggestion 2: a warm agent too old for forceSafetyEvent

def _warm_fse(monkeypatch, agent_rev):
    ecs, _, _, writes = hl._wire(monkeypatch, vehicle=hl._vehicle(), running=hl.AGENT)
    monkeypatch.setenv("FWE_TASK_DEF",
                       "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:62")
    ecs.describe_tasks.return_value = {"tasks": [{
        "taskArn": hl.AGENT,
        "taskDefinitionArn": f"arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:{agent_rev}"}]}
    resp = sl._start(dict(hl.RUN, force_safety_event="phone_usage"))
    return resp, [kw for kind, kw in writes if kind == "intent"]


def test_a_warm_agent_older_than_the_deployed_revision_refuses_force_safety_event(monkeypatch):
    resp, intents = _warm_fse(monkeypatch, 61)
    assert resp["statusCode"] == 409, resp
    assert json.loads(resp["body"])["reason"] == "agent_restart_needed_for_scenario"
    assert intents == []


def test_a_current_warm_agent_carries_force_safety_event(monkeypatch):
    resp, intents = _warm_fse(monkeypatch, 62)
    assert resp["statusCode"] == 200, resp
    assert len(intents) == 1
