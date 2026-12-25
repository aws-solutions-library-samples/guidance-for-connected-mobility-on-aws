"""The vehicle-ecu command that actually runs follows the revision being started.

spec 2026-12-10-one-cloud-connection-per-car, Group 4 review cycle 1, Critical 1 (fix F4.1):
every agent launch sends a vehicle-ecu `containerOverrides.command`, and ECS replaces the
task definition's command with it. So the override has to match the revision: on the
FWE-only revision (`CMS_EDGE_PATH == "fwe-only"`) the car runs `--presence-local
--body-cmd-responder --sovd-socket …` and no `--commands-mqtt`; on the old revision it runs
exactly today's command.

These tests compose the EFFECTIVE command (task-definition command replaced by the
override, as ECS does) on every launch path: `_start` with a fresh agent, `_agent_start`,
and the host refresh, which restarts through `_agent_start`.

Run from services/simulation/lambda:
    python -m pytest test_vehicle_ecu_effective_command.py -q
"""
from __future__ import annotations

import ast
import inspect
import json
from unittest.mock import MagicMock

import pytest

import test_cert_delivery as tcd
import test_start_home_location as hl
from test_fwe_host_refresh import fhr  # its module sets the env fwe_host_refresh reads at import

sl = tcd.sl

OLD_TD = "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:60"
NEW_TD = "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:61"

# The vehicle-ecu task-definition commands of the two revisions.
OLD_TD_COMMAND = ["python3", "realtime_telemetry_simulator.py", "--mode", "can", "--skip-mqtt",
                  "--commands-mqtt", "--trips", "0", "--vehicles", "1"]
NEW_TD_COMMAND = ["python3", "realtime_telemetry_simulator.py", "--mode", "can", "--skip-mqtt",
                  "--presence-local", "--body-cmd-responder",
                  "--sovd-socket", "/run/cms-car-local/sovd.sock", "--trips", "0", "--vehicles", "1"]

OLD_HEAD = ["python3", "realtime_telemetry_simulator.py",
            "--mode", "can", "--skip-mqtt", "--commands-mqtt"]
NEW_HEAD = ["python3", "realtime_telemetry_simulator.py",
            "--mode", "can", "--skip-mqtt", "--presence-local", "--body-cmd-responder",
            "--sovd-socket", "/run/cms-car-local/sovd.sock"]

REVISIONS = {"old": (OLD_TD, None, OLD_TD_COMMAND, OLD_HEAD),
             "fwe-only": (NEW_TD, "fwe-only", NEW_TD_COMMAND, NEW_HEAD)}


def _describe(revision):
    arn, edge, ecu_command, _ = REVISIONS[revision]
    agent_env = [{"name": "OTHER", "value": "x"}]
    if edge is not None:
        agent_env.append({"name": "CMS_EDGE_PATH", "value": edge})
    return {"taskDefinition": {"taskDefinitionArn": arn, "containerDefinitions": [
        {"name": "cert-init", "environment": []},
        {"name": "fwe-agent", "environment": agent_env},
        {"name": "vehicle-ecu", "command": list(ecu_command), "environment": []},
    ]}}


def _effective_ecu_command(ecs):
    """The vehicle-ecu command of the single agent launch, as ECS composes it: the
    override's command replaces the task definition's when the override carries one."""
    launches = [c.kwargs for c in ecs.run_task.call_args_list
                if any(o.get("name") == "vehicle-ecu"
                       for o in c.kwargs["overrides"]["containerOverrides"])]
    assert len(launches) == 1, ecs.run_task.call_args_list
    td_arn = launches[0]["taskDefinition"]
    td = {r[0]: _describe(n)["taskDefinition"] for n, r in REVISIONS.items()}[td_arn]
    td_cmd = [c for c in td["containerDefinitions"] if c["name"] == "vehicle-ecu"][0]["command"]
    ecu = [o for o in launches[0]["overrides"]["containerOverrides"]
           if o["name"] == "vehicle-ecu"]
    assert len(ecu) == 1
    return ecu[0].get("command", td_cmd)


def _per_car(vehicle_id, vin, fuel_type, lat, lng, driver_id=None):
    entry = {"vehicleId": vehicle_id, "vin": vin, "fuelType": fuel_type}
    if driver_id:
        # Only the FWE-only revision carries the car's driver (fix F4.2, spec D10).
        entry["driverId"] = driver_id
    return ["--trips", "0", "--vehicles", "1",
            "--vehicle-config", json.dumps([entry]),
            "--city-lat", lat, "--city-lng", lng]


# ── _agent_start (and the host refresh, which restarts through it) ─────────────

START = {"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}


@pytest.fixture
def agent_world(monkeypatch):
    monkeypatch.setattr(sl, "SIM_TABLE", MagicMock())
    ecs = MagicMock()
    tcd._wire_agent_start(monkeypatch, ecs, tcd._MIGRATED_ROW)
    original_table = sl.ddb.Table
    vehicles_name = f"cms-{sl.STAGE}-storage-vehicles"

    def _table(name):
        if name == vehicles_name or name.endswith("-storage-fleet-locations"):
            return tcd.located_vehicle_table(name)
        return original_table(name)

    monkeypatch.setattr(sl.ddb, "Table", _table)
    # The car's assigned driver, which the FWE-only idle car carries in --vehicle-config.
    monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vehicle_id: "DRV-AGT-1")
    return ecs


def _launch_agent_start(ecs):
    return sl._agent_start(dict(START))


def _launch_host_refresh(ecs, monkeypatch):
    monkeypatch.setattr(fhr, "_wait_for_task_visible", lambda vin: True)
    return {"statusCode": fhr._restart([dict(START)])[0]["status"]}


@pytest.mark.parametrize("path", ["agent_start", "host_refresh"])
@pytest.mark.parametrize("revision", ["old", "fwe-only"])
def test_agent_start_paths_run_the_revisions_command(agent_world, monkeypatch, path, revision):
    """Mutant: re-add --commands-mqtt on the fwe-only branch (fails the fwe-only cases)."""
    agent_world.describe_task_definition.return_value = _describe(revision)
    if path == "agent_start":
        resp = _launch_agent_start(agent_world)
    else:
        resp = _launch_host_refresh(agent_world, monkeypatch)
    assert resp["statusCode"] == 200, resp
    expected = REVISIONS[revision][3] + _per_car(
        START["vehicleId"], START["vin"], "", "45.49", "-122.66",
        driver_id="DRV-AGT-1" if revision == "fwe-only" else None)
    assert _effective_ecu_command(agent_world) == expected


@pytest.mark.parametrize("path", ["agent_start", "host_refresh"])
def test_agent_start_paths_refuse_when_the_revision_is_unreadable(agent_world, monkeypatch, path):
    agent_world.describe_task_definition.side_effect = RuntimeError("ECS 503")
    if path == "agent_start":
        resp = _launch_agent_start(agent_world)
    else:
        resp = _launch_host_refresh(agent_world, monkeypatch)
    assert resp["statusCode"] == 503, resp
    assert agent_world.run_task.call_count == 0
    assert agent_world.stop_task.call_count == 0


def test_agent_start_launches_the_revision_it_described(agent_world):
    """run_task is pinned to the described ARN, not the family (which ECS would resolve
    again, possibly to a revision registered in between)."""
    agent_world.describe_task_definition.return_value = _describe("fwe-only")
    assert sl._agent_start(dict(START))["statusCode"] == 200
    assert agent_world.describe_task_definition.call_count == 1
    assert [c.kwargs["taskDefinition"] for c in agent_world.run_task.call_args_list] == [NEW_TD]


# ── _start with a fresh agent ─────────────────────────────────────────────────

@pytest.fixture
def fresh_world(monkeypatch):
    ecs, _, _, _ = hl._wire(monkeypatch, vehicle=hl._vehicle())
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sim", lambda sim_id: None)
    # The car's assigned driver, which the sidecar trip carries on its command.
    monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vehicle_id: "DRV-EFF-1")
    ecs.run_task.return_value = {
        "tasks": [{"taskArn": "arn:aws:ecs:us-west-2:111:task/cl/agent-aaa"}], "failures": []}
    return ecs


def _fresh_driver_args(ecs):
    """The trip argv's driver pair, which a fresh sidecar trip carries on its command."""
    return ["--driver-id", "DRV-EFF-1", "--driver-selection", "specific"]


@pytest.mark.parametrize("revision", ["old", "fwe-only"])
def test_fresh_start_runs_the_revisions_command(fresh_world, revision):
    """Mutant: re-add --commands-mqtt on the fwe-only branch (fails the fwe-only case)."""
    fresh_world.describe_task_definition.return_value = _describe(revision)
    resp = sl._start(dict(hl.RUN))
    assert resp["statusCode"] == 200, resp
    expected = (REVISIONS[revision][3]
                + _per_car(hl.VEHICLE_ID, hl.VIN, "electric", "45.49", "-122.66",
                           driver_id="DRV-EFF-1" if revision == "fwe-only" else None)
                + _fresh_driver_args(fresh_world))
    assert _effective_ecu_command(fresh_world) == expected


def test_fresh_start_refuses_when_the_revision_is_unreadable(fresh_world):
    fresh_world.describe_task_definition.side_effect = RuntimeError("ECS 503")
    resp = sl._start(dict(hl.RUN))
    assert resp["statusCode"] == 503, resp
    assert fresh_world.run_task.call_count == 0


# ── Every launch site passes the revision's edge path ─────────────────────────

def test_every_override_build_passes_the_launch_revisions_edge_path():
    """A launch site that forgets `edge_path=` builds the old command on the new revision."""
    tree = ast.parse(inspect.getsource(sl))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and getattr(n.func, "id", None) == "_build_fwe_container_overrides"]
    assert [sorted(kw.arg for kw in c.keywords) for c in calls] == [
        ["driver_id", "edge_path", "fuel_type", "idle_coords"]] * 2


# ── The run's driver reaches the car with no drivers Scan (fix F4.2, spec D10) ────

def _intent_for(config):
    """The tripIntent map the real _write_trip_intent writes for `config`."""
    table = MagicMock()
    original = sl.ddb.Table
    sl.ddb.Table = lambda name: table
    try:
        sl._write_trip_intent(vehicle_id="VEH-D", sim_id="sim-d", trips_count=1,
                              agent_task_arn="arn:task", config=dict(config))
    finally:
        sl.ddb.Table = original
    return table.update_item.call_args.kwargs["ExpressionAttributeValues"][":i"]


def test_trip_intent_carries_the_runs_driver():
    """Mutant: drop driverId from the intent (fails here)."""
    assert _intent_for({"driver_id": "DRV-9"})["driverId"] == "DRV-9"


@pytest.mark.parametrize("unset", [None, "", "None", "none"])
def test_trip_intent_without_a_driver_is_unchanged(unset):
    with_unset = _intent_for({"driver_id": unset})
    without = _intent_for({})
    with_driver = _intent_for({"driver_id": "DRV-9"})
    for m in (with_unset, without, with_driver):
        m.pop("requestedAt")
    assert set(with_unset) == set(without) == set(with_driver) - {"driverId"}
    assert with_unset == without


def test_vehicle_config_driver_only_on_the_fwe_only_revision():
    def _cfg(edge_path, driver_id):
        _, ecu = sl._build_fwe_container_overrides(
            "VEH-D", "VIN-D", "vcan1", idle_coords=(45.49, -122.66),
            edge_path=edge_path, driver_id=driver_id)
        cmd = ecu["command"]
        return json.loads(cmd[cmd.index("--vehicle-config") + 1])[0]

    assert set(_cfg("fwe-only", "DRV-9")) == {"vehicleId", "vin", "fuelType", "driverId"}
    assert _cfg("fwe-only", "DRV-9")["driverId"] == "DRV-9"
    assert set(_cfg("fwe-only", None)) == {"vehicleId", "vin", "fuelType"}
    assert set(_cfg(None, "DRV-9")) == {"vehicleId", "vin", "fuelType"}
