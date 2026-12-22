"""One simulator process on FWE runs (spec 2026-12-10-one-cloud-connection-per-car D8).

- `_write_trip_intent` carries `forceSafetyEvent`, so a warm agent's run no longer drops
  `force_safety_event` (research R5 (a)); an unknown value is a 400 before any write.
- The trip task's argv `--force-safety-event X` and the intent's `forceSafetyEvent` reach
  the same simulator setting (VehicleState.force_safety_event, read by the generator).
- `FWE_SINGLE_SIM_PROCESS` (default off): on, a fresh FWE run never starts a
  `fwe-simulator` task; what only that task can carry is a 400 with nothing started.
  Off, today's launch is unchanged. MQTT Direct is unchanged either way (Q1).

Run from the worktree root:
    .../deployment/.venv/bin/python -m pytest -q services/simulation/lambda/test_force_safety_event_parity.py
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import sys
from unittest.mock import MagicMock

import pytest

import test_fresh_start_single_writer as fs

sl = fs.sl
hl = fs.hl
RUN = fs.RUN
VEHICLE_ID = fs.VEHICLE_ID

_SIM_DIR = os.path.join(os.path.dirname(os.path.abspath(sl.__file__)), "..")
_SIM_SRC = os.path.join(_SIM_DIR, "realtime_telemetry_simulator.py")
_TESTS_DIR = os.path.join(_SIM_DIR, "tests")

CHOICES = ["hard_braking", "collision_avoidance", "seatbelt_violation", "phone_usage",
           "harsh_cornering"]
UNSET = [None, "None", "none", "", False]
# Taken at import: fs._wire replaces sl._write_trip_intent with a recorder.
_REAL_WRITE = sl._write_trip_intent


@pytest.fixture(autouse=True)
def _warm_agent_is_current(monkeypatch):
    """The warm agent passes the revision check a set force_safety_event now runs (fix
    F3.2); the refusal itself is pinned in test_agent_edge_path_marker.py."""
    monkeypatch.setattr(sl, "_check_agent_revision_for_scenario", lambda arn: None)


def _argparse_kwargs(flag: str) -> dict:
    """The literal keyword arguments of main()'s add_argument(flag, ...)."""
    for node in ast.walk(ast.parse(open(_SIM_SRC).read())):
        if (isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument"
                and node.args and getattr(node.args[0], "value", None) == flag):
            out = {}
            for k in node.keywords:
                try:
                    out[k.arg] = ast.literal_eval(k.value)
                except ValueError:
                    pass
            return out
    raise AssertionError(f"{flag} not found in realtime_telemetry_simulator.py")


def _sim_modules():
    for p in (_SIM_DIR, _TESTS_DIR):
        if p not in sys.path:
            sys.path.insert(0, p)
    import realtime_telemetry_simulator as rts  # noqa: PLC0415
    import test_trip_intent_overrides as tio  # noqa: PLC0415
    return rts, tio


def _real_intent(config, sim_id="sim-x"):
    """The intent map the real _write_trip_intent writes for `config`."""
    table = MagicMock()
    orig = sl.ddb.Table
    sl.ddb.Table = lambda name: table
    try:
        _REAL_WRITE(vehicle_id=VEHICLE_ID, sim_id=sim_id, trips_count=1,
                              agent_task_arn="arn:agent", config=config)
    finally:
        sl.ddb.Table = orig
    return table.update_item.call_args.kwargs["ExpressionAttributeValues"][":i"]


def _containers_started(ecs) -> set:
    return {o["name"] for c in ecs.run_task.call_args_list
            for o in c.kwargs["overrides"]["containerOverrides"]}


def _trip_task_argv(ecs) -> list:
    (cmd,) = [o["command"] for c in ecs.run_task.call_args_list
              for o in c.kwargs["overrides"]["containerOverrides"] if o["name"] == "fwe-simulator"]
    return cmd


def _flag(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("FWE_SINGLE_SIM_PROCESS", raising=False)
    else:
        monkeypatch.setenv("FWE_SINGLE_SIM_PROCESS", value)


# ── The allowed values are the simulator's own ───────────────────────────────

def test_the_choices_match_the_simulators_argparse_and_the_reader():
    rts, _ = _sim_modules()
    argv_choices = _argparse_kwargs("--force-safety-event")["choices"]
    assert list(argv_choices) == CHOICES
    assert list(sl._FORCE_SAFETY_EVENT_CHOICES) == CHOICES
    assert list(rts.PresenceLoop._FORCE_SAFETY_EVENT_CHOICES) == CHOICES


# ── MUST 1: the intent carries it ────────────────────────────────────────────

@pytest.mark.parametrize("value", CHOICES)
def test_the_intent_writes_force_safety_event(value):
    assert _real_intent({"force_safety_event": value})["forceSafetyEvent"] == value


@pytest.mark.parametrize("value", UNSET)
def test_an_unset_value_omits_the_key(value):
    # Omitted, not "": a run without one writes the same intent as before (golden pins).
    assert "forceSafetyEvent" not in _real_intent({"force_safety_event": value})


def test_a_config_without_it_omits_the_key():
    assert "forceSafetyEvent" not in _real_intent({})


@pytest.mark.parametrize("value", ["emergency_braking", "HARD_BRAKING", "hard_braking "])
def test_an_unknown_value_raises_before_the_write(value):
    table = MagicMock()
    orig = sl.ddb.Table
    sl.ddb.Table = lambda name: table
    try:
        with pytest.raises(ValueError, match="force_safety_event"):
            _REAL_WRITE(vehicle_id=VEHICLE_ID, sim_id="s", trips_count=1,
                                  agent_task_arn="a", config={"force_safety_event": value})
    finally:
        sl.ddb.Table = orig
    assert table.update_item.call_args_list == []


@pytest.mark.parametrize("flag", [None, "1"])
def test_a_warm_agent_run_carries_it_to_the_intent(monkeypatch, flag):
    """R5 (a): the warm path used to drop it silently."""
    _flag(monkeypatch, flag)
    ecs, writes, _ = fs._wire(monkeypatch, running=hl.AGENT)
    resp = sl._start(dict(RUN, force_safety_event="phone_usage"))
    assert resp["statusCode"] == 200, resp
    assert ecs.run_task.call_args_list == []
    (intent,) = fs._intents(writes)
    assert _real_intent(intent["config"])["forceSafetyEvent"] == "phone_usage"


@pytest.mark.parametrize("running", [None, hl.AGENT])
@pytest.mark.parametrize("flag", [None, "1"])
def test_an_unknown_value_is_a_400_before_any_write(monkeypatch, running, flag):
    _flag(monkeypatch, flag)
    ecs, writes, _ = fs._wire(monkeypatch, running=running)
    resp = sl._start(dict(RUN, force_safety_event="emergency_braking"))
    assert resp["statusCode"] == 400, resp
    assert json.loads(resp["body"])["reason"] == "force_safety_event_invalid"
    fs._no_writes(ecs, writes)


# ── MUST 2/3: argv and intent reach the same simulator setting ───────────────

def _argv_setting(argv: list):
    """What a trip task launched with `argv` drives with: main()'s argparse →
    _alert_params → simulator → _new_vehicle_state (apply_forced_alert_params)."""
    rts, tio = _sim_modules()
    p = argparse.ArgumentParser()
    p.add_argument("--force-safety-event", **_argparse_kwargs("--force-safety-event"))
    known, _ = p.parse_known_args(argv)
    ns = argparse.Namespace(
        force_tire_blowout=False, force_engine_overheat=False, force_battery_critical=False,
        force_brake_failure=False, force_oil_pressure_low=False,
        force_hv_battery_degradation=False, force_safety_event=known.force_safety_event,
        safety_rate=1.0, no_progressive_degradation=False, tire_slow_leak=False,
        tire_pressure_imbalance=False)
    sim = tio._make_simulator()
    sim.force_safety_event = rts._alert_params(ns, {})["force_safety_event"]
    return sim._new_vehicle_state().force_safety_event


def _intent_setting(intent: dict):
    """What a sidecar drives with for `intent`: resolve + apply onto its VehicleState."""
    _, tio = _sim_modules()
    pl, _ = tio._make_presence()
    overrides, _ = pl._resolve_trip_overrides(intent)
    pl._apply_trip_overrides(overrides)
    return pl.vehicle_state.force_safety_event


@pytest.mark.parametrize("value", CHOICES)
def test_the_trip_tasks_argv_and_the_warm_intent_reach_the_same_setting(monkeypatch, value):
    cfg = dict(RUN, force_safety_event=value, safety_scenarios=["hard_braking"])
    _flag(monkeypatch, None)
    ecs, writes, _ = fs._wire(monkeypatch)
    assert sl._start(dict(cfg))["statusCode"] == 200
    argv = _trip_task_argv(ecs)
    assert argv[argv.index("--force-safety-event") + 1] == value

    ecs2, writes2, _ = fs._wire(monkeypatch, running=hl.AGENT)
    assert sl._start(dict(cfg))["statusCode"] == 200
    (intent,) = fs._intents(writes2)
    real = _real_intent(intent["config"])

    assert _argv_setting(argv) == value
    assert _intent_setting(real) == value
    # safetyScenarios parity still holds: argv --events and the intent's list.
    assert argv[argv.index("--events") + 1].split(",") == real["safetyScenarios"] == ["hard_braking"]


def test_the_flag_on_fresh_intent_reaches_the_same_setting(monkeypatch):
    _flag(monkeypatch, "1")
    _, writes, _ = fs._wire(monkeypatch)
    assert sl._start(dict(RUN, force_safety_event="seatbelt_violation"))["statusCode"] == 200
    (intent,) = fs._intents(writes)
    assert _intent_setting(_real_intent(intent["config"])) == "seatbelt_violation"


# ── MUST 4: FWE_SINGLE_SIM_PROCESS ───────────────────────────────────────────

def _agent_only_containers(monkeypatch):
    """The containers a plain fresh run (no force option) starts: the agent task's."""
    ecs, _, _ = fs._wire(monkeypatch)
    assert sl._start(dict(RUN))["statusCode"] == 200
    return _containers_started(ecs)


@pytest.mark.parametrize("on", ["1", "true", "TRUE", "on", "yes"])
def test_flag_on_a_force_safety_event_run_goes_to_the_sidecar(monkeypatch, on):
    _flag(monkeypatch, on)
    agent_only = _agent_only_containers(monkeypatch)
    ecs, writes, _ = fs._wire(monkeypatch)
    resp = sl._start(dict(RUN, force_safety_event="hard_braking"))
    assert resp["statusCode"] == 200, resp
    assert _containers_started(ecs) == agent_only
    assert agent_only == {"cert-init", "fwe-agent", "vehicle-ecu"}
    assert len(ecs.run_task.call_args_list) == 1
    (intent,) = fs._intents(writes)
    assert intent["config"]["force_safety_event"] == "hard_braking"


@pytest.mark.parametrize("off", [None, "", "0", "false", "off"])
def test_flag_off_a_force_safety_event_run_keeps_todays_trip_task(monkeypatch, off):
    _flag(monkeypatch, off)
    ecs, writes, _ = fs._wire(monkeypatch)
    resp = sl._start(dict(RUN, force_safety_event="hard_braking"))
    assert resp["statusCode"] == 200, resp
    assert _containers_started(ecs) == {"cert-init", "fwe-agent", "vehicle-ecu", "fwe-simulator"}
    assert fs._intents(writes) == []


def _on_value(flag_name: str):
    """A value that asks for the option. ``critical_scenario`` takes a scenario name
    (an unknown one is refused with 400 before this test's check); the rest are booleans."""
    return sl._CRITICAL_SCENARIOS[0] if flag_name == "critical_scenario" else True


@pytest.mark.parametrize("flag_name", sl._ARGV_ONLY_START_FLAGS)
def test_flag_on_an_argv_only_option_is_a_400_with_nothing_started(monkeypatch, flag_name):
    _flag(monkeypatch, "1")
    ecs, writes, _ = fs._wire(monkeypatch)
    resp = sl._start(dict(RUN, **{flag_name: _on_value(flag_name)}))
    assert resp["statusCode"] == 400, resp
    body = json.loads(resp["body"])
    assert body["reason"] == "needs_separate_trip_task"
    assert body["argvOnlyOptions"] == [flag_name]
    assert flag_name in body["error"]
    fs._no_writes(ecs, writes)


@pytest.mark.parametrize("vehicles", [
    [{"vehicleId": VEHICLE_ID, "vin": hl.VIN}, {"vehicleId": "VEH-OTHER", "vin": "VINOTHER"}],
    3,
])
def test_flag_on_more_than_one_car_is_a_400_with_nothing_started(monkeypatch, vehicles):
    _flag(monkeypatch, "1")
    ecs, writes, _ = fs._wire(monkeypatch)
    resp = sl._start(dict(RUN, vehicles=vehicles))
    assert resp["statusCode"] == 400, resp
    assert json.loads(resp["body"])["reason"] == "needs_separate_trip_task"
    fs._no_writes(ecs, writes)


@pytest.mark.parametrize("flag_name", sl._ARGV_ONLY_START_FLAGS)
def test_flag_off_an_argv_only_option_keeps_the_trip_task(monkeypatch, flag_name):
    _flag(monkeypatch, None)
    ecs, writes, _ = fs._wire(monkeypatch)
    resp = sl._start(dict(RUN, **{flag_name: _on_value(flag_name)}))
    assert resp["statusCode"] == 200, resp
    assert _containers_started(ecs) == {"cert-init", "fwe-agent", "vehicle-ecu", "fwe-simulator"}


def test_flag_off_two_cars_keep_the_trip_task(monkeypatch):
    _flag(monkeypatch, None)
    ecs, writes, _ = fs._wire(monkeypatch)
    resp = sl._start(dict(RUN, vehicles=[{"vehicleId": VEHICLE_ID, "vin": hl.VIN},
                                         {"vehicleId": "VEH-OTHER", "vin": "VINOTHER"}]))
    assert resp["statusCode"] == 200, resp
    assert _containers_started(ecs) == {"cert-init", "fwe-agent", "vehicle-ecu", "fwe-simulator"}


def test_the_flag_is_read_per_call(monkeypatch):
    cfg = {"vehicles": [{"vehicleId": "A"}], "force_safety_event": "hard_braking"}
    _flag(monkeypatch, None)
    assert sl._fresh_trip_on_sidecar(cfg) is False
    _flag(monkeypatch, "1")
    assert sl._fresh_trip_on_sidecar(cfg) is True
    _flag(monkeypatch, "0")
    assert sl._fresh_trip_on_sidecar(cfg) is False


# ── MUST 5: MQTT Direct unchanged ────────────────────────────────────────────

@pytest.mark.parametrize("flag", [None, "1"])
def test_mqtt_direct_keeps_its_worker_task_and_argv(monkeypatch, flag):
    _flag(monkeypatch, flag)
    ecs, writes, _ = fs._wire(monkeypatch)
    # hl's vehicles fake has no update_item; the edgePath removal is pinned elsewhere.
    monkeypatch.setattr(sl, "_clear_edge_path", lambda key, caller: True)
    resp = sl._start({"mode": "mqtt_direct", "trips": 1, "force_safety_event": "hard_braking",
                      "force_tire_blowout": True,
                      "vehicles": [{"vehicleId": VEHICLE_ID, "vin": hl.VIN},
                                   {"vehicleId": "VEH-OTHER", "vin": "VINOTHER"}]})
    assert resp["statusCode"] == 200, resp
    assert _containers_started(ecs) == {"worker"}
    (cmd,) = [o["command"] for c in ecs.run_task.call_args_list
              for o in c.kwargs["overrides"]["containerOverrides"]]
    assert cmd[cmd.index("--force-safety-event") + 1] == "hard_braking"
    assert "--force-tire-blowout" in cmd
    assert fs._intents(writes) == []
