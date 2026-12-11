"""A STOPPED sim task is `completed` only when it exited 0.

Issue: issues/2026-10-07-fleet-map-locations-route-times-out/ (sim 44f5fc0e failed every
MQTT client and was recorded `completed`, because _status and _list mapped every
STOPPED task to `completed` without reading exit codes).

Run:
    pytest services/simulation/lambda/test_sim_stopped_outcome.py -v
"""
import json
import os
import sys
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("ECS_CLUSTER", "test-cluster")
os.environ.setdefault(
    "WORKER_TASK_DEF",
    "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1",
)
os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa,subnet-bbb")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-zzz")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")
os.environ.setdefault("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import simulation_lambda as sl  # noqa: E402

ARN = "arn:aws:ecs:us-west-2:111:task/cl/sim-outcome"


@pytest.fixture
def fake_ecs(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(sl, "ecs", mock)
    return mock


@pytest.fixture
def fake_sim_table(monkeypatch):
    table = MagicMock()
    monkeypatch.setattr(sl, "SIM_TABLE", table)
    return table


@pytest.fixture(autouse=True)
def _no_side_reads(monkeypatch):
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sim", lambda sid: None)
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sims", lambda sids: None)
    monkeypatch.setattr(sl, "_trips_since", lambda *a: None)
    monkeypatch.setattr(sl, "_get_worker_logs", lambda *a, **k: ([], []))
    monkeypatch.setattr(sl, "_vehicle_last_seen_at", lambda *a: None)


def _stopped(*exit_codes, stop_code="EssentialContainerExited"):
    return {"taskArn": ARN, "lastStatus": "STOPPED", "stopCode": stop_code,
            "containers": [{"name": "worker", **({"exitCode": c} if c is not None else {})}
                           for c in exit_codes]}


def _written(table):
    kw = table.update_item.call_args.kwargs
    return kw["ExpressionAttributeValues"], kw["UpdateExpression"]


class TestOutcome:
    @pytest.mark.parametrize("task,expected", [
        (_stopped(0), ("completed", None)),
        (_stopped(2), ("failed", "container worker exited 2")),
        (_stopped(137), ("failed", "container worker exited 137")),
        (_stopped(None, stop_code="TaskFailedToStart"), ("failed", "task failed to start")),
        (_stopped(None), ("completed", None)),
        (None, ("completed", None)),
    ])
    def test_outcome(self, task, expected):
        assert sl._stopped_task_outcome(task) == expected


class TestStatusRoute:
    def _row(self):
        return {"Item": {"simulationId": "sim-outcome", "taskArn": ARN,
                         "status": "running", "config": "{}"}}

    def test_nonzero_exit_is_recorded_failed_with_reason(self, fake_ecs, fake_sim_table):
        fake_sim_table.get_item.return_value = self._row()
        fake_ecs.describe_tasks.return_value = {"tasks": [_stopped(2)], "failures": []}
        resp = sl._status("sim-outcome")
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body["status"] == "failed"
        assert body["error"] == "Simulation failed: container worker exited 2."
        values, expr = _written(fake_sim_table)
        assert values[":s"] == "failed"
        assert values[":r"] == "container worker exited 2"
        assert "failureReason = :r" in expr

    def test_zero_exit_is_completed_and_writes_what_it_always_wrote(self, fake_ecs, fake_sim_table):
        fake_sim_table.get_item.return_value = self._row()
        fake_ecs.describe_tasks.return_value = {"tasks": [_stopped(0)], "failures": []}
        resp = sl._status("sim-outcome")
        body = json.loads(resp["body"])
        assert body["status"] == "completed"
        assert "error" not in body
        values, expr = _written(fake_sim_table)
        assert expr == "SET #s = :s, endTime = :t"
        assert set(values) == {":s", ":t"} and values[":s"] == "completed"


class TestListRoute:
    def test_list_reconciles_each_task_by_its_own_exit(self, fake_ecs, fake_sim_table):
        arns = {f"arn:aws:ecs:us-west-2:111:task/cl/{s}": s for s in ("ok", "bad", "gone")}
        fake_sim_table.scan.return_value = {"Items": [
            {"simulationId": sid, "taskArn": arn, "status": "running", "config": "{}",
             "startTime": "2026-10-07T15:34:38+00:00"}
            for arn, sid in arns.items()]}
        ok, bad = (dict(_stopped(code), taskArn=arn) for code, arn in zip((0, 2), list(arns)[:2]))
        fake_ecs.describe_tasks.return_value = {
            "tasks": [ok, bad], "failures": [{"arn": list(arns)[2], "reason": "MISSING"}]}
        resp = sl._list()
        assert resp["statusCode"] == 200
        written = {c.kwargs["Key"]["simulationId"]: c.kwargs["ExpressionAttributeValues"]
                   for c in fake_sim_table.update_item.call_args_list}
        assert written["ok"][":s"] == "completed" and ":r" not in written["ok"]
        assert written["bad"][":s"] == "failed"
        assert written["bad"][":r"] == "container worker exited 2"
        # GONE carries no exit codes: unchanged behaviour.
        assert written["gone"][":s"] == "completed" and ":r" not in written["gone"]
