"""/simulation/list lists every running sim, newest first, past one scan page.

Issue: issues/2026-12-23-sim-list-misses-running-runs/ (`_list` was an unsorted
`scan(Limit=50)`, so a running run outside the first 50 rows DynamoDB returned had no
Stop button on the vehicle tab or the Simulation page).

The fake table pages like DynamoDB: it honours `Limit` and `ExclusiveStartKey`, and
returns `LastEvaluatedKey` while rows remain (page size 40 without a Limit, standing in
for the 1 MB page). The old code read only the first 50 rows of that order.

Run:
    pytest services/simulation/lambda/test_sim_list_pagination.py -v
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

PAGE = 40


class PagingTable:
    """Scan in insertion order, paged like DynamoDB."""

    def __init__(self, rows):
        self.rows = rows
        self.scan_calls = []
        self.update_item = MagicMock(return_value={})

    def scan(self, **kwargs):
        self.scan_calls.append(kwargs)
        start = 0
        esk = kwargs.get("ExclusiveStartKey")
        if esk:
            start = next(i for i, r in enumerate(self.rows)
                         if r["simulationId"] == esk["simulationId"]) + 1
        size = kwargs.get("Limit", PAGE)
        page = self.rows[start:start + size]
        out = {"Items": [dict(r) for r in page]}
        if start + size < len(self.rows):
            out["LastEvaluatedKey"] = {"simulationId": page[-1]["simulationId"]}
        return out


def _row(i, status="completed", vehicle="v-other", start=None):
    return {
        "simulationId": f"sim-{i:04d}",
        "status": status,
        "taskArn": f"arn:aws:ecs:us-west-2:111:task/cl/t{i:04d}",
        "startTime": start or f"2026-12-20T{i // 60 % 24:02d}:{i % 60:02d}:00+00:00",
        "config": json.dumps({"vehicles": [{"vehicleId": vehicle}]}),
    }


@pytest.fixture
def fake_ecs(monkeypatch):
    mock = MagicMock()

    def _describe(cluster, tasks):
        return {"tasks": [{"taskArn": a, "lastStatus": "RUNNING"} for a in tasks],
                "failures": []}
    mock.describe_tasks.side_effect = _describe
    monkeypatch.setattr(sl, "ecs", mock)
    return mock


@pytest.fixture(autouse=True)
def _no_side_reads(monkeypatch):
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sims", lambda sids: None)


def _install(monkeypatch, rows):
    table = PagingTable(rows)
    monkeypatch.setattr(sl, "SIM_TABLE", table)
    return table


def _ids(resp):
    return [s["id"] for s in json.loads(resp["body"])["simulations"]]


def test_running_row_after_first_50_is_listed(monkeypatch, fake_ecs):
    rows = [_row(i) for i in range(120)]
    rows.append(_row(999, status="running", start="2026-12-19T00:00:00+00:00"))
    table = _install(monkeypatch, rows)

    ids = _ids(sl._list())

    assert "sim-0999" in ids, "a running run past the first scan page must be listed"
    assert len(table.scan_calls) > 1, "the scan must follow LastEvaluatedKey"


def test_newest_first_and_history_capped_but_running_kept(monkeypatch, fake_ecs):
    rows = [_row(i) for i in range(120)]
    # Oldest row in the table, still running: never dropped by the history cap.
    rows.append(_row(999, status="running", start="2026-01-01T00:00:00+00:00"))
    _install(monkeypatch, rows)

    sims = json.loads(sl._list()["body"])["simulations"]
    starts = [s["start_time"] for s in sims]

    assert starts == sorted(starts, reverse=True), "newest first"
    assert sum(1 for s in sims if s["status"] != "running") == sl._LIST_HISTORY_LIMIT
    assert sims[-1]["id"] == "sim-0999"
    newest_other = max(r["startTime"] for r in rows if r["status"] != "running")
    assert sims[0]["start_time"] == newest_other


def test_describe_tasks_batched_at_100(monkeypatch, fake_ecs):
    rows = [_row(i, status="running") for i in range(230)]
    _install(monkeypatch, rows)

    ids = _ids(sl._list())

    assert len(ids) == 230
    sizes = [len(c.kwargs["tasks"]) for c in fake_ecs.describe_tasks.call_args_list]
    assert sizes == [100, 100, 30]


def test_fleet_operator_history_capped_after_fleet_filter(monkeypatch, fake_ecs):
    """Through the route: other fleets' newer runs must not push the caller's out."""
    rows = [_row(i, start=f"2026-12-21T00:{i % 60:02d}:{i // 60:02d}+00:00") for i in range(80)]
    rows += [_row(500 + i, vehicle="v-mine", start=f"2026-12-20T00:00:0{i}+00:00")
             for i in range(5)]
    _install(monkeypatch, rows)
    monkeypatch.setattr(
        sl, "_filter_to_caller_fleets",
        lambda caller, items, key: [s for s in items if key(s) == ["v-mine"]])
    claims = {"email": "op@example.com", "cognito:groups": "fleet-operator",
              "custom:fleetIds": "fleet-mine"}
    event = {"httpMethod": "GET", "path": "/api/simulation/list", "pathParameters": {},
             "requestContext": {"authorizer": {"claims": claims}}, "body": None,
             "queryStringParameters": None, "headers": {}}

    resp = sl._handle(event)

    assert resp["statusCode"] == 200, resp
    assert sorted(_ids(resp)) == [f"sim-{500 + i:04d}" for i in range(5)]


def test_intent_pending_is_never_capped(monkeypatch, fake_ecs):
    rows = [_row(i) for i in range(120)]
    rows.append(_row(998, status="intent_pending", start="2026-01-01T00:00:00+00:00"))
    _install(monkeypatch, rows)
    assert "sim-0998" in _ids(sl._list())


def test_fleet_filter_resolves_each_car_once(monkeypatch):
    calls = []

    def fake_resolve(vids, *a, **k):
        calls.append(list(vids))
        return {v: ("fleet-mine" if v.startswith("mine") else "fleet-other") for v in vids if v != "ghost"}
    monkeypatch.setattr(sl, "resolve_vins_to_fleets", fake_resolve)
    rows = [{"id": i, "v": v} for i, v in enumerate(
        [["mine-1"], ["mine-1"], ["other-1"], ["mine-1", "other-1"], ["ghost"], ["mine-1", "ghost"], []])]
    caller = {"is_admin": False, "user_fleet_ids": ["fleet-mine"]}

    kept = sl._filter_to_caller_fleets(caller, rows, lambda r: r["v"])

    assert len(calls) == 1 and sorted(calls[0]) == ["ghost", "mine-1", "other-1"]
    # Same verdicts as one resolve per row: mixed-fleet and unresolvable-only rows are dropped;
    # a row's unresolved ids are ignored, as before.
    assert [r["id"] for r in kept] == [0, 1, 5]
