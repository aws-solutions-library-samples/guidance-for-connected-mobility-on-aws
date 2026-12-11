"""An agent stop reports success only when the agent is gone, and the live-tier
dispatcher closes an agent item only on that success.

issues/2026-11-07-orphan-live-tier-agents-hold-cap/: on 2026-11-06 ~22:50Z-23:58Z ECS
answered StopTask, ListTasks and DescribeTasks with 503 Service Unavailable. Before this
fix `_agent_stop` answered 200 `success: True` both when `stop_task` raised (it only
printed) and when its task lookup raised (the non-strict lookup returns None, which reads
as "nothing running"); the dispatcher ignored the answer anyway and marked the item
STOPPED, a terminal state. Four agents ran on all night and the 08:00Z host refresh
relaunched them as orphans.

Run from services/simulation:
    python -m pytest lambda/test_agent_stop_confirmed.py -q
"""
from __future__ import annotations

import datetime
import json
import os
import sys
from unittest.mock import MagicMock

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(HERE)
for _p in (HERE, _SIM_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("ECS_CLUSTER", "test-cluster")
os.environ.setdefault(
    "WORKER_TASK_DEF",
    "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1",
)
os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-zzz")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")
os.environ.setdefault("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator")

import simulation_lambda as sl  # noqa: E402
import live_tier_handlers as lth  # noqa: E402
from live_tier import dispatcher, plan_store  # noqa: E402

_UTC = datetime.timezone.utc
STAGE = "test"
VIN = "MRDTEST0STOP00001"           # vehicleId == VIN, as on staging since 2026-11-07
OTHER_VIN = "MRDTEST0STOP00002"
TASK = "arn:aws:ecs:us-west-2:111111111111:task/test-cluster/agent-stop-0001"
OTHER_TASK = "arn:aws:ecs:us-west-2:111111111111:task/test-cluster/agent-stop-0002"


def _ecs_503(op: str) -> ClientError:
    """The error ECS returned on 2026-11-06 ('An error occurred (503) ... Service Unavailable')."""
    return ClientError({"Error": {"Code": "503", "Message": "Service Unavailable"},
                        "ResponseMetadata": {"HTTPStatusCode": 503}}, op)


def _agent_task(arn: str, vin: str) -> dict:
    return {
        "taskArn": arn,
        "taskDefinitionArn": "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-fwe-agent:60",
        "lastStatus": "RUNNING",
        "desiredStatus": "RUNNING",
        "overrides": {"containerOverrides": [
            {"name": "fwe-agent", "environment": [{"name": "VEHICLE_NAME", "value": vin}]},
        ]},
    }


class FakeEcs:
    """ListTasks/DescribeTasks over a task list; StopTask removes a task unless told to fail."""

    def __init__(self, tasks):
        self.tasks = list(tasks)
        self.stop_calls: list[str] = []
        self.fail_stop: dict[str, int] = {}      # arn -> remaining StopTask failures
        self.fail_list = 0                       # remaining ListTasks failures
        self.mock = MagicMock()
        self.mock.list_tasks.side_effect = self._list
        self.mock.describe_tasks.side_effect = self._describe
        self.mock.stop_task.side_effect = self._stop

    def _list(self, **kw):
        if self.fail_list:
            self.fail_list -= 1
            raise _ecs_503("ListTasks")
        return {"taskArns": [t["taskArn"] for t in self.tasks]}

    def _describe(self, cluster, tasks):
        by = {t["taskArn"]: t for t in self.tasks}
        return {"tasks": [by[a] for a in tasks if a in by]}

    def _stop(self, cluster, task, **kw):
        self.stop_calls.append(task)
        if self.fail_stop.get(task):
            self.fail_stop[task] -= 1
            raise _ecs_503("StopTask")
        self.tasks = [t for t in self.tasks if t["taskArn"] != task]
        return {}


@pytest.fixture
def world(monkeypatch):
    """moto vehicles + plan/coverage/groundings tables; sl.ecs is a FakeEcs."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-west-2")

        def table(name, keys, attrs=None, **kw):
            t = ddb.create_table(
                TableName=name,
                KeySchema=[{"AttributeName": k, "KeyType": kt} for k, kt in keys],
                AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"}
                                      for k in (attrs or [k for k, _ in keys])],
                BillingMode="PAY_PER_REQUEST", **kw)
            t.meta.client.get_waiter("table_exists").wait(TableName=name)
            return t

        vehicles = table(f"cms-{STAGE}-storage-vehicles", [("vehicleId", "HASH")])
        for v in (VIN, OTHER_VIN):
            vehicles.put_item(Item={"vehicleId": v, "vin": v, "connectionStatus": "connected"})
        plan = table(f"cms-{STAGE}-storage-live-plan", [("planDate", "HASH"), ("sk", "RANGE")])
        coverage = table(f"cms-{STAGE}-storage-record-coverage",
                         [("vehicleId", "HASH"), ("coverageKey", "RANGE")])
        groundings = table(
            f"cms-{STAGE}-storage-vehicle-groundings", [("vehicleId", "HASH"), ("actionId", "RANGE")],
            attrs=["vehicleId", "actionId", "openFleetId", "groundedAt"],
            GlobalSecondaryIndexes=[{
                "IndexName": "open-groundings-index",
                "KeySchema": [{"AttributeName": "openFleetId", "KeyType": "HASH"},
                              {"AttributeName": "groundedAt", "KeyType": "RANGE"}],
                "Projection": {"ProjectionType": "ALL"}}])
        ecs = FakeEcs([_agent_task(TASK, VIN), _agent_task(OTHER_TASK, OTHER_VIN)])
        monkeypatch.setattr(sl, "ecs", ecs.mock)
        monkeypatch.setattr(sl, "ddb", ddb)
        monkeypatch.setattr(sl, "STAGE", STAGE)
        yield {"ecs": ecs, "vehicles": vehicles, "plan": plan, "coverage": coverage,
               "groundings": groundings}


def _conn(world, vid):
    return world["vehicles"].get_item(Key={"vehicleId": vid}, ConsistentRead=True)["Item"].get(
        "connectionStatus")


def _body(resp):
    return json.loads(resp["body"])


# ── _agent_stop ───────────────────────────────────────────────────────────────

class TestAgentStopAnswers:
    def test_a_stop_task_failure_is_503_not_success(self, world):
        """Mutations: dropping `failed += 1`, or answering 200 when a stop failed."""
        world["ecs"].fail_stop[TASK] = 1
        resp = sl._agent_stop({"vin": VIN, "vehicleId": VIN})
        assert resp["statusCode"] == 503, resp
        body = _body(resp)
        assert body["success"] is False and body["retryable"] is True
        assert (body["stopped"], body["failed"]) == (0, 1)
        assert body["vehicleId"] == VIN and body["scope"] == "vehicle"
        assert world["ecs"].stop_calls == [TASK]

    def test_a_failed_stop_does_not_mark_the_car_disconnected(self, world):
        """Mutation: adding the VIN to the disconnect set before stop_task succeeds."""
        world["ecs"].fail_stop[TASK] = 1
        sl._agent_stop({"vin": VIN, "vehicleId": VIN})
        assert _conn(world, VIN) == "connected"

    def test_a_failed_task_lookup_is_503_and_stops_nothing(self, world):
        """The lookup must be strict: a ListTasks error is not "no agent running".

        Mutation: `_check_running_tasks(target_vin)` (non-strict) answers 200 stopped 0,
        which is how the 11-06 23:17Z (ACSX) and 00:17Z (DLUC) stops were lost.
        """
        world["ecs"].fail_list = 1
        resp = sl._agent_stop({"vin": VIN, "vehicleId": VIN})
        assert resp["statusCode"] == 503, resp
        body = _body(resp)
        assert body["success"] is False and body["retryable"] is True and body["stopped"] == 0
        assert world["ecs"].stop_calls == []
        assert _conn(world, VIN) == "connected"

    def test_a_stop_that_works_is_200_and_marks_only_that_car(self, world):
        resp = sl._agent_stop({"vin": VIN, "vehicleId": VIN})
        assert resp["statusCode"] == 200, resp
        assert _body(resp) == {"success": True, "stopped": 1, "scope": "vehicle", "vehicleId": VIN}
        assert world["ecs"].stop_calls == [TASK]
        assert _conn(world, VIN) == "disconnected"
        assert _conn(world, OTHER_VIN) == "connected"

    def test_nothing_running_is_still_200(self, world):
        world["ecs"].tasks = [t for t in world["ecs"].tasks if t["taskArn"] != TASK]
        resp = sl._agent_stop({"vin": VIN, "vehicleId": VIN})
        assert resp["statusCode"] == 200
        assert _body(resp)["stopped"] == 0 and _body(resp)["success"] is True
        assert world["ecs"].stop_calls == []

    def test_cluster_scope_partial_failure_is_503_and_marks_only_the_stopped_car(self, world):
        """Mutation: marking every described VIN disconnected whatever its stop did."""
        world["ecs"].fail_stop[OTHER_TASK] = 1
        resp = sl._agent_stop({})
        assert resp["statusCode"] == 503, resp
        body = _body(resp)
        assert (body["stopped"], body["failed"], body["scope"]) == (1, 1, "cluster")
        assert "vehicleId" not in body
        assert _conn(world, VIN) == "disconnected"
        assert _conn(world, OTHER_VIN) == "connected"

    def test_cluster_scope_stops_a_listed_task_describe_did_not_return(self, world):
        """As before the fix: every listed task is stopped, described or not.

        Mutation: iterating describe_tasks' answer instead of list_tasks' ARNs.
        """
        ecs = world["ecs"]
        ecs.mock.describe_tasks.side_effect = lambda cluster, tasks: {
            "tasks": [t for t in ecs.tasks if t["taskArn"] == TASK]}
        resp = sl._agent_stop({})
        assert resp["statusCode"] == 200, resp
        assert sorted(ecs.stop_calls) == sorted([TASK, OTHER_TASK])


# ── LiveTierStarter.stop_agent ────────────────────────────────────────────────

class TestStarterStopAgent:
    @pytest.mark.parametrize("status,body", [
        (503, {"success": False, "stopped": 0, "failed": 1, "retryable": True}),
        (404, {"error": "Unknown vehicle X, or it has no VIN."}),
        (500, {"error": "boom"}),
        (200, {"success": False}),
        (200, {}),
        (200, "not json"),
        (200, ["a", "list"]),
    ])
    def test_raises_unless_200_with_success(self, monkeypatch, status, body):
        """Mutations: returning `_agent_stop`'s answer unchecked; checking only 5xx;
        treating a missing `success` as success (review cycle 1 survivor)."""
        raw = body if isinstance(body, str) else json.dumps(body)
        monkeypatch.setattr(sl, "_agent_stop", lambda cfg: {"statusCode": status, "body": raw})
        with pytest.raises(lth.AgentStopFailed) as ei:
            lth.LiveTierStarter().stop_agent({"vin": VIN, "vehicleId": VIN})
        assert ei.value.status == status

    @pytest.mark.parametrize("stopped", [0, 1])
    def test_returns_on_200_success(self, monkeypatch, stopped):
        resp = {"statusCode": 200, "body": json.dumps({"success": True, "stopped": stopped})}
        monkeypatch.setattr(sl, "_agent_stop", lambda cfg: resp)
        assert lth.LiveTierStarter().stop_agent({"vin": VIN, "vehicleId": VIN}) is resp

    def test_the_error_carries_no_response_text(self, monkeypatch):
        monkeypatch.setattr(sl, "_agent_stop", lambda cfg: {
            "statusCode": 503, "body": json.dumps({"success": False, "error": "ECS-DETAIL-TEXT"})})
        with pytest.raises(lth.AgentStopFailed) as ei:
            lth.LiveTierStarter().stop_agent({"vin": VIN, "vehicleId": VIN})
        assert "ECS-DETAIL-TEXT" not in str(ei.value)


# ── The dispatcher's stop pass, end to end ────────────────────────────────────

# Replays 2026-11-06: G2FW's last agent window ended 22:46:53Z and the 22:52:37Z tick's
# StopTask got a 503.
PLAN_DATE = "2026-11-06"
TICK_1 = datetime.datetime(2026, 11, 6, 22, 52, 37, tzinfo=_UTC)
TICK_2 = TICK_1 + datetime.timedelta(minutes=5)
SK = f"{VIN}#903"


class _NoStarts:
    def ensure_agent(self, item):
        raise AssertionError("no agent item is in its window")

    def start_drive(self, item):
        raise AssertionError("no drive item is due")


def _put_agent_item(world):
    world["plan"].put_item(Item=plan_store.to_ddb({
        "planDate": PLAN_DATE, "sk": SK, "kind": "agent", "status": "DONE",
        "vehicleId": VIN, "vin": VIN, "fleetId": "demo-field-service", "planHash": "h",
        "startAt": "2026-11-06T22:10:06Z", "endAt": "2026-11-06T22:46:53Z",
        "startedAt": "2026-11-06T22:12:37Z", "taskArn": TASK}))


def _tick(world, now):
    emitted: list[str] = []
    summary = dispatcher.dispatch(
        now, plan_table=world["plan"], coverage_table=world["coverage"],
        groundings_table=world["groundings"], starter=_NoStarts(),
        write_depot_session=lambda _: {"ok": True}, stage=STAGE, count_fwe_tasks=lambda: 0,
        stop_agent=lth.LiveTierStarter().stop_agent, emit=emitted.append)
    item = world["plan"].get_item(Key={"planDate": PLAN_DATE, "sk": SK}, ConsistentRead=True)["Item"]
    return summary, emitted, item


def _stop_errors(emitted):
    out = []
    for line in emitted:
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if "liveTierStopError" in j:
            out.append(j)
    return out


class TestDispatcherStopsAgainAfterAFailedStop:
    def test_a_503_on_stop_task_leaves_the_item_done_and_the_next_tick_stops_it(self, world):
        """Mutations: the starter returning `_agent_stop`'s answer unchecked;
        `_agent_stop` answering 200 when a stop failed; the dispatcher closing the
        item in its except path."""
        _put_agent_item(world)
        world["ecs"].fail_stop[TASK] = 1

        summary, emitted, item = _tick(world, TICK_1)
        assert item["status"] == "DONE", "a failed stop must not close the item"
        assert summary["failed"] == 1
        assert _stop_errors(emitted) == [
            {"liveTierStopError": SK, "error": "AgentStopFailed", "status": 503}]
        assert any(t["taskArn"] == TASK for t in world["ecs"].tasks), "the agent is still running"
        assert _conn(world, VIN) == "connected"

        summary, emitted, item = _tick(world, TICK_2)
        assert item["status"] == "STOPPED"
        assert summary["failed"] == 0 and _stop_errors(emitted) == []
        assert world["ecs"].stop_calls == [TASK, TASK]
        assert not any(t["taskArn"] == TASK for t in world["ecs"].tasks)
        assert _conn(world, VIN) == "disconnected"

    def test_a_503_on_the_task_lookup_leaves_the_item_done_and_the_next_tick_stops_it(self, world):
        """Mutation: a non-strict lookup inside `_agent_stop` (a ListTasks 503 read as
        "no agent running", item closed, agent left running)."""
        _put_agent_item(world)
        world["ecs"].fail_list = 1

        summary, emitted, item = _tick(world, TICK_1)
        assert item["status"] == "DONE"
        assert world["ecs"].stop_calls == []
        assert [e["status"] for e in _stop_errors(emitted)] == [503]

        summary, emitted, item = _tick(world, TICK_2)
        assert item["status"] == "STOPPED"
        assert world["ecs"].stop_calls == [TASK]

    def test_an_agent_already_gone_closes_the_item(self, world):
        """Positive control: "nothing running" is the desired end state."""
        _put_agent_item(world)
        world["ecs"].tasks = [t for t in world["ecs"].tasks if t["taskArn"] != TASK]
        summary, emitted, item = _tick(world, TICK_1)
        assert item["status"] == "STOPPED"
        assert world["ecs"].stop_calls == [] and _stop_errors(emitted) == []
