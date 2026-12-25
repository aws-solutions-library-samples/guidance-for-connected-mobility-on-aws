"""Start agent launches carry the `cms-start-agent` marker, as does a sidecar-driven run's agent.

issues/2026-10-23-orphan-alarm-fires-on-start-agent/

`cms-{stage}-fwe-agent-counter` counts a running FWE agent as an orphan unless a
`running` simulations row names it. The `/agent/start` route writes no row, so it
marks its agent with RunTask `startedBy="cms-start-agent"` and the counter skips
agents carrying exactly that value. These tests pin who may set the marker:
- the route sets it, for every kind of caller it admits;
- `_start` sets it on the agent it launches for a single-car run whose trip that
  agent's sidecar drives: the run's row completes with the trip and the agent stays
  on as the car's agent (issues/2026-11-11-trip-end-two-position-writers/);
- a direct `_agent_start` call (the host refresh's default, the cert-rotation
  script, whose own call is pinned in
  deployment/scripts/tests/test_rotate_vehicle_certs.py), `_start`'s own agent for
  a run that still starts a separate trip task (a force option, or more than one
  car), and the live tier do not, so an agent started any other way without a row
  is still an orphan;
- any other value is refused before any AWS call;
- the host refresh passes the marker on only for an agent that already had it.

The literal is written out here rather than read from the module, so changing the
constant fails these tests.
"""
from __future__ import annotations

import ast
import json
import os
import re
from unittest.mock import MagicMock

import pytest

import test_cert_delivery as tcd
import test_simulation_lambda as tsl

sl = tcd.sl

MARKER = "cms-start-agent"
START = {"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}


@pytest.fixture(autouse=True)
def _no_real_simulations_table(monkeypatch):
    """Every test here gets a fake simulations table.

    Without it, a mutant that lets a live-tier start run on reached the real
    `cms-test-simulations` table through boto3 and "failed" on
    ResourceNotFoundException, which is a call to AWS, not a check of the rule.
    """
    monkeypatch.setattr(sl, "SIM_TABLE", MagicMock())
    # prompt 302: connected-services needs the CS-portal ID token tsl._make_claims carries.
    monkeypatch.setenv("CS_PORTAL_CLIENT_ID", "cs-portal-client-test")


def _run_task_kwargs(mock_ecs):
    assert mock_ecs.run_task.call_count == 1, mock_ecs.run_task.call_args_list
    return mock_ecs.run_task.call_args.kwargs


# ─── The route ────────────────────────────────────────────────────────────────

def _stub_route(monkeypatch, mock_ecs, fleet="fleet-a"):
    """Enough of the world for an admitted caller's /agent/start to reach run_task."""
    monkeypatch.setattr(sl, "_vehicle_vin", {START["vehicleId"]: START["vin"]}.get)  # the body's vin is this car's registry VIN (issues/2026-12-11-sim-start-vin-only-entry-skips-fleet-check/)
    monkeypatch.setattr(sl, "ecs", mock_ecs)
    mock_ecs.list_container_instances.return_value = {"containerInstanceArns": ["arn:ci"]}
    mock_ecs.describe_container_instances.return_value = {
        "containerInstances": [{"agentConnected": True, "ec2InstanceId": "i-test"}]}
    mock_ecs.list_tasks.return_value = {"taskArns": []}
    mock_ecs.describe_tasks.return_value = {"tasks": []}
    mock_ecs.run_task.return_value = {
        "tasks": [{"taskArn": "arn:aws:ecs:us-west-2:111:task/cl/agent-new"}], "failures": []}
    iot_mock = MagicMock()
    iot_mock.describe_endpoint.return_value = {"endpointAddress": "ep.iot.test"}
    monkeypatch.setattr(sl, "iot", iot_mock)
    vehicles_table = f"cms-{sl.STAGE}-storage-vehicles"

    def _table(name):
        table = MagicMock()
        if name == vehicles_table:
            # fleetId/locationId: the agent's idle position
            # (issues/2026-11-04-hand-started-agent-idles-in-new-york/).
            table.get_item.return_value = {"Item": {"dataSource": "vehicle-telemetry",
                                                    **tcd.LOCATED_VEHICLE}}
        elif name.endswith("-storage-fleet-locations"):
            table.get_item.return_value = {"Item": dict(tcd.TEST_LOCATION)}
        else:
            table.get_item.return_value = {"Item": dict(tcd._MIGRATED_ROW)}
        return table

    monkeypatch.setattr(sl.ddb, "Table", _table)
    tsl._mock_resolve(monkeypatch, {START["vehicleId"]: fleet})


# The three kinds of caller the route admits: an admin (the vehicle page), a
# fleet operator on their own fleet (the vehicle page and Simulation tab), and a
# connected-services caller on an allowlisted fleet (the CS portal).
_ROUTE_CALLERS = [
    pytest.param("fleet-a", dict(groups="platform-admin", fleet_ids=""), id="platform-admin"),
    pytest.param("fleet-a", dict(groups="fleet-operator", fleet_ids="fleet-a"), id="fleet-operator"),
    pytest.param("demo-city-public", dict(groups="connected-services", fleet_ids=None),
                 id="connected-services"),
]


@pytest.mark.parametrize("fleet,claim_args", _ROUTE_CALLERS)
def test_the_start_agent_route_marks_its_agent(monkeypatch, fleet, claim_args):
    mock_ecs = MagicMock()
    _stub_route(monkeypatch, mock_ecs, fleet)
    claims = tsl._make_claims(**claim_args)
    resp = sl._handle(tsl._make_event("POST", "/api/simulation/agent/start", claims, dict(START)))
    assert resp["statusCode"] == 200, resp
    assert _run_task_kwargs(mock_ecs).get("startedBy") == MARKER


def test_the_route_writes_no_simulations_row(monkeypatch):
    """The marker replaces a row; a row would be a second, drifting record."""
    mock_ecs = MagicMock()
    _stub_route(monkeypatch, mock_ecs)
    sim_table = MagicMock()
    monkeypatch.setattr(sl, "SIM_TABLE", sim_table)
    claims = tsl._make_claims(groups="platform-admin", fleet_ids="")
    resp = sl._handle(tsl._make_event("POST", "/api/simulation/agent/start", claims, dict(START)))
    assert resp["statusCode"] == 200, resp
    sim_table.put_item.assert_not_called()


# ─── Direct callers ───────────────────────────────────────────────────────────

def test_a_direct_agent_start_carries_no_marker(monkeypatch):
    """`_agent_start`'s default, as the host refresh (for an unmarked agent) and
    rotate_vehicle_certs.py call it. Their agents must not be exempt from the
    orphan count by default."""
    mock_ecs = MagicMock()
    tcd._wire_agent_start(monkeypatch, mock_ecs, tcd._MIGRATED_ROW)
    assert sl._agent_start(dict(START))["statusCode"] == 200
    assert "startedBy" not in _run_task_kwargs(mock_ecs)


def test_a_live_tier_agent_carries_live_tier_marker(monkeypatch):
    """Live-tier agents carry LIVE_TIER_STARTED_BY so the planner's n_non_live_tier
    count excludes them: live-tier agents left running overnight must not eat the
    next day's cluster quota. Distinct from START_AGENT_STARTED_BY (which skips
    the orphan alarm rather than the plan count).
    Fix Group L1 / S-C1 (2026-10-24): _agent_start sets startedBy when live_tier set."""
    mock_ecs = MagicMock()
    tcd._wire_agent_start(monkeypatch, mock_ecs, tcd._MIGRATED_ROW)
    monkeypatch.setattr(sl, "SIM_TABLE", MagicMock())
    resp = sl._agent_start(dict(START), live_tier={"plan_item": "2026-10-23#MRDN0000000000014#001",
                                                   "extra_args": []})
    assert resp["statusCode"] == 200, resp
    kwargs = _run_task_kwargs(mock_ecs)
    assert kwargs.get("startedBy") == sl.LIVE_TIER_STARTED_BY, (
        f"Expected startedBy={sl.LIVE_TIER_STARTED_BY!r}, got {kwargs.get('startedBy')!r}"
    )
    assert {"key": "cms:tier", "value": "live"} in kwargs.get("tags", [])


def _start_calls(monkeypatch, **extra):
    mock_ecs = MagicMock()
    tcd._wire_start_fwe(monkeypatch, mock_ecs, tcd._MIGRATED_ROW)
    resp = sl._start(dict({"mode": "fwe",
                           "vehicles": [{"vin": START["vin"], "vehicleId": START["vehicleId"]}]},
                          **extra),
                     live_tier=None)
    assert resp["statusCode"] == 200, resp
    calls = [c.kwargs for c in mock_ecs.run_task.call_args_list]
    agent_calls = [
        kw for kw in calls
        if any(o.get("name") == "fwe-agent"
               for o in (kw.get("overrides") or {}).get("containerOverrides", []))
    ]
    assert len(agent_calls) == 1, calls  # the agent was really launched here
    return calls, agent_calls[0]


def test_a_sidecar_driven_runs_own_agent_carries_the_marker(monkeypatch):
    """`_start` in FWE mode with no agent running (manual run, no live_tier) launches
    the agent and hands it the trip. Once the trip completes the run's row is
    `completed`, so without the marker the counter would page the agent, which stays
    on parked where the trip ended (issues/2026-11-11-trip-end-two-position-writers/)."""
    calls, agent = _start_calls(monkeypatch)
    assert len(calls) == 1, calls  # no separate trip task
    assert agent.get("startedBy") == "cms-start-agent"


def test_a_trip_task_runs_own_agent_carries_no_marker(monkeypatch):
    """A run that still starts a separate trip task (a force option) keeps its agent
    tied to its `running` row: no marker, so the counter still sees a leaked one."""
    calls, _ = _start_calls(monkeypatch, force_engine_overheat=True)
    assert len(calls) == 2, calls
    for kw in calls:
        assert "startedBy" not in kw, kw.get("startedBy")


def test_live_tier_start_with_no_running_agent_returns_503(monkeypatch):
    """`_start` in FWE mode with live_tier set and NO running agent must return
    503 retryable, not 200 with a fresh agent launch.

    The dispatcher calls ensure_agent 5 minutes before the drive; if no agent
    is RUNNING at drive time, the drive is retried (the agent is starting up),
    not a new uncounted agent is spawned.

    Fix Group L1 / S-C1 (2026-10-24).
    """
    mock_ecs = MagicMock()
    tcd._wire_start_fwe(monkeypatch, mock_ecs, tcd._MIGRATED_ROW)
    live_tier = {"plan_item": "2026-10-23#MRDN0000000000014#001",
                 "extra_args": ["--no-progressive-degradation", "--exit-after-trips"]}
    resp = sl._start({"mode": "fwe",
                      "vehicles": [{"vin": START["vin"], "vehicleId": START["vehicleId"]}]},
                     live_tier=live_tier)
    assert resp["statusCode"] == 503, resp
    import json
    body = json.loads(resp["body"])
    assert body.get("reason") == "live_tier_fwe_agent_not_running"
    assert body.get("retryable") is True
    # No agent must have been launched
    assert mock_ecs.run_task.call_count == 0, mock_ecs.run_task.call_args_list


def test_an_explicit_marker_is_passed_to_run_task(monkeypatch):
    mock_ecs = MagicMock()
    tcd._wire_agent_start(monkeypatch, mock_ecs, tcd._MIGRATED_ROW)
    assert sl._agent_start(dict(START), started_by=MARKER)["statusCode"] == 200
    assert _run_task_kwargs(mock_ecs).get("startedBy") == MARKER


@pytest.mark.parametrize("value", ["", "cms-start-agent-x", "CMS-START-AGENT", "ecs-svc/1", "other"])
def test_any_other_started_by_is_refused_before_any_aws_call(monkeypatch, value):
    mock_ecs = MagicMock()
    tcd._wire_agent_start(monkeypatch, mock_ecs, tcd._MIGRATED_ROW)
    monkeypatch.setattr(sl, "_check_running_tasks",
                        lambda vin: "arn:aws:ecs:us-west-2:111:task/cl/agent-running")
    with pytest.raises(ValueError) as ei:
        sl._agent_start(dict(START), started_by=value)
    assert type(ei.value) is ValueError and "started_by" in str(ei.value)
    assert mock_ecs.mock_calls == [], mock_ecs.mock_calls


def test_a_marker_with_live_tier_is_refused(monkeypatch):
    """A live-tier agent is accounted for by its row; marking it too would let it
    outlive that row unnoticed."""
    mock_ecs = MagicMock()
    tcd._wire_agent_start(monkeypatch, mock_ecs, tcd._MIGRATED_ROW)
    with pytest.raises(ValueError) as ei:
        sl._agent_start(dict(START), started_by=MARKER,
                        live_tier={"plan_item": "2026-10-23#MRDN0000000000014#001", "extra_args": []})
    assert "live_tier" in str(ei.value)
    assert mock_ecs.mock_calls == [], mock_ecs.mock_calls


# ─── The constant ─────────────────────────────────────────────────────────────

def test_the_marker_is_a_value_ecs_accepts():
    """RunTask `startedBy`: up to 128 letters, numbers, hyphens, `/` and `_` (current
    API reference); older SDK docs say 36 and no `/`. Fakes accept anything, so pin
    the narrower rule here."""
    assert sl.START_AGENT_STARTED_BY == MARKER
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,36}", sl.START_AGENT_STARTED_BY)


def test_the_agent_counter_uses_the_same_marker():
    """The counter's Lambda asset is its own directory and can't import this module,
    so it holds its own copy. Read it from the source, not by import (the counter
    reads required env vars at import time)."""
    path = os.path.join(os.path.dirname(__file__), "..", "agent_counter", "agent_counter.py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    values = [
        node.value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "START_AGENT_STARTED_BY" for t in node.targets)
        and isinstance(node.value, ast.Constant)
    ]
    assert values == [MARKER], values


# ─── The host refresh ─────────────────────────────────────────────────────────

import test_fwe_host_refresh as tfr  # noqa: E402  (after sl: shares its env defaults)

fhr = tfr.fhr


def _marked(task, value=MARKER):
    task = dict(task)
    task["startedBy"] = value
    return task


def test_the_snapshot_records_only_the_exact_marker(monkeypatch):
    tasks = [
        _marked(tfr._agent_task("VEH-A", "VINA")),
        tfr._agent_task("VEH-B", "VINB"),
        _marked(tfr._agent_task("VEH-C", "VINC"), "cms-start-agent-x"),
        _marked(tfr._agent_task("VEH-D", "VIND"), "ecs-svc/123"),
    ]
    cluster = tfr.FakeCluster([tfr._old_host()], tasks)
    monkeypatch.setattr(fhr, "ecs", cluster.ecs)
    assert fhr.snapshot_agents() == [
        {"vehicleId": "VEH-A", "vin": "VINA", "started_by": MARKER},
        {"vehicleId": "VEH-B", "vin": "VINB", "started_by": None},
        {"vehicleId": "VEH-C", "vin": "VINC", "started_by": None},
        {"vehicleId": "VEH-D", "vin": "VIND", "started_by": None},
    ]


def test_the_refresh_relaunches_a_start_agent_agent_marked_and_any_other_unmarked(monkeypatch):
    """End to end through the handler: the refresh must neither drop the marker
    (the deliberate agent would alarm every morning) nor add it (a real orphan
    would be laundered by the refresh)."""
    tasks = [_marked(tfr._agent_task("VEH-A", "VINA")), tfr._agent_task("VEH-B", "VINB")]
    cluster = tfr.FakeCluster([tfr._old_host()], tasks)
    starts = []

    def fake_agent_start(config, *, live_tier=None, started_by=None):
        starts.append((config["vehicleId"], live_tier, started_by))
        cluster.launch(config["vehicleId"], config["vin"])
        return {"statusCode": 200, "body": json.dumps({"success": True})}

    monkeypatch.setattr(fhr, "ecs", cluster.ecs)
    monkeypatch.setattr(fhr, "autoscaling", cluster.autoscaling)
    monkeypatch.setattr(fhr.sl, "ecs", cluster.ecs)
    monkeypatch.setattr(fhr.sl, "_agent_start", fake_agent_start)
    clock = {"t": 0.0}
    monkeypatch.setattr(fhr, "_sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    monkeypatch.setattr(fhr, "_monotonic", lambda: clock["t"])
    monkeypatch.setattr(fhr, "_utcnow", lambda: tfr.NOW)

    result = fhr.handler({}, None)

    assert result["result"] == "refreshed", result
    assert starts == [("VEH-A", None, MARKER), ("VEH-B", None, None)]


def test_the_refresh_summary_still_lists_only_vehicle_ids(monkeypatch):
    """The snapshot's new field must not widen what the refresh reports beyond
    the vehicle id it already reports."""
    tasks = [_marked(tfr._agent_task("VEH-A", "VINA"))]
    cluster = tfr.FakeCluster([tfr._old_host()], tasks)
    monkeypatch.setattr(fhr, "ecs", cluster.ecs)
    monkeypatch.setattr(fhr, "autoscaling", cluster.autoscaling)
    monkeypatch.setattr(fhr, "_utcnow", lambda: tfr.NOW)
    result = fhr.handler({"dryRun": True}, None)
    assert result["agents"] == [{"vehicleId": "VEH-A"}]


# ─── The host refresh leaves live-tier agents to the dispatcher ───────────────
# issues/2026-11-07-orphan-live-tier-agents-hold-cap/: the refresh relaunched four
# live-tier agents still running at 08:00Z with no `startedBy`; no plan item owned
# them, the planner counted them as non-live-tier and every later refresh renewed them.

LIVE = sl.LIVE_TIER_STARTED_BY


def _wire_refresh(monkeypatch, cluster, starts):
    def fake_agent_start(config, *, live_tier=None, started_by=None):
        starts.append((config["vehicleId"], live_tier, started_by))
        cluster.launch(config["vehicleId"], config["vin"])
        return {"statusCode": 200, "body": json.dumps({"success": True})}

    monkeypatch.setattr(fhr, "ecs", cluster.ecs)
    monkeypatch.setattr(fhr, "autoscaling", cluster.autoscaling)
    monkeypatch.setattr(fhr.sl, "ecs", cluster.ecs)
    monkeypatch.setattr(fhr.sl, "_agent_start", fake_agent_start)
    clock = {"t": 0.0}
    monkeypatch.setattr(fhr, "_sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    monkeypatch.setattr(fhr, "_monotonic", lambda: clock["t"])
    monkeypatch.setattr(fhr, "_utcnow", lambda: tfr.NOW)


def test_the_snapshot_records_the_live_tier_marker_exactly(monkeypatch):
    tasks = [_marked(tfr._agent_task("VEH-L", "VINL"), LIVE),
             _marked(tfr._agent_task("VEH-X", "VINX"), LIVE + "-x")]
    cluster = tfr.FakeCluster([tfr._old_host()], tasks)
    monkeypatch.setattr(fhr, "ecs", cluster.ecs)
    assert fhr.snapshot_agents() == [
        {"vehicleId": "VEH-L", "vin": "VINL", "started_by": LIVE},
        {"vehicleId": "VEH-X", "vin": "VINX", "started_by": None},
    ]


def test_the_refresh_does_not_relaunch_a_live_tier_agent(monkeypatch):
    """Mutations: relaunching every snapshotted agent; mapping the live-tier marker
    to None in the snapshot (the 11-07 behaviour); either relaunches VEH-L."""
    tasks = [_marked(tfr._agent_task("VEH-A", "VINA")),
             _marked(tfr._agent_task("VEH-L", "VINL"), LIVE),
             tfr._agent_task("VEH-B", "VINB")]
    cluster = tfr.FakeCluster([tfr._old_host()], tasks)
    starts = []
    _wire_refresh(monkeypatch, cluster, starts)

    result = fhr.handler({}, None)

    assert result["result"] == "refreshed", result
    assert starts == [("VEH-A", None, MARKER), ("VEH-B", None, None)]
    assert [a["vehicleId"] for a in result["agents"]] == ["VEH-A", "VEH-B"]
    assert result["liveTierNotRelaunched"] == [{"vehicleId": "VEH-L"}]
    assert ("terminate", "i-old", False) in cluster.calls


def test_a_refresh_with_only_live_tier_agents_still_replaces_the_host(monkeypatch):
    """Not relaunching is not a failure: the refresh neither raises nor starts anything."""
    tasks = [_marked(tfr._agent_task("VEH-L", "VINL"), LIVE),
             _marked(tfr._agent_task("VEH-M", "VINM"), LIVE)]
    cluster = tfr.FakeCluster([tfr._old_host()], tasks)
    starts = []
    _wire_refresh(monkeypatch, cluster, starts)

    result = fhr.handler({}, None)

    assert result["result"] == "refreshed"
    assert starts == [] and result["agents"] == []
    assert result["liveTierNotRelaunched"] == [{"vehicleId": "VEH-L"}, {"vehicleId": "VEH-M"}]
    assert ("terminate", "i-old", False) in cluster.calls


def test_the_dry_run_reports_the_split(monkeypatch):
    tasks = [_marked(tfr._agent_task("VEH-A", "VINA")),
             _marked(tfr._agent_task("VEH-L", "VINL"), LIVE)]
    cluster = tfr.FakeCluster([tfr._old_host()], tasks)
    starts = []
    _wire_refresh(monkeypatch, cluster, starts)

    result = fhr.handler({"dryRun": True}, None)

    assert result["result"] == "dry-run"
    assert result["agents"] == [{"vehicleId": "VEH-A"}]
    assert result["liveTierNotRelaunched"] == [{"vehicleId": "VEH-L"}]
    assert starts == [] and cluster.calls == []
