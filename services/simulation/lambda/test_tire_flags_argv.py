"""W4: tire scenario flags reach the fwe-simulator task argv (spec 2026-12-08-critical-events-engine).

The three flags ``tire_fast_leak``, ``tire_gradual_leak``, ``tire_overheat`` are listed in
``_ARGV_ONLY_START_FLAGS``, which routes a fresh single-car run away from the new agent sidecar
and onto the old two-task launch (a separate fwe-simulator ECS task whose command vector is the
``args`` list built by _start).  After W4 the argv builder maps them like the five ``force_*``
flags: ``flag.replace('_', '-')`` → ``--tire-fast-leak`` / ``--tire-gradual-leak`` /
``--tire-overheat``.  These flags do NOT travel via the sidecar path and do NOT use a trip
intent; they ride the argv of the separate simulator task.  That is what ``_ARGV_ONLY_START_FLAGS``
is designed for: flags a trip intent cannot carry.

Mutation M-W4: drop one mapping (e.g. remove ``"tire_fast_leak"`` from the builder loop) →
``test_tire_fast_leak_in_argv`` fails because ``--tire-fast-leak`` is absent from the simulator
command.

Run from services/simulation/lambda:
    ../../../deployment/.venv/bin/python -m pytest -q test_tire_flags_argv.py
"""
from __future__ import annotations

import pytest
import test_start_home_location as hl

sl = hl.sl
RUN = hl.RUN
VEHICLE_ID = hl.VEHICLE_ID


def _wire(monkeypatch):
    ecs, vehicles, locs, writes = hl._wire(monkeypatch, vehicle=hl._vehicle())
    monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vehicle_id: None)
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sim", lambda sid: None)
    return ecs, writes


def _sim_argv(ecs) -> list[str]:
    """Command of the fwe-simulator container from the last run_task call that has one."""
    for call in reversed(ecs.run_task.call_args_list):
        for override in call.kwargs["overrides"]["containerOverrides"]:
            if override.get("name") == "fwe-simulator":
                return list(override["command"])
    raise AssertionError(f"No fwe-simulator task in run_task calls: {ecs.run_task.call_args_list}")


@pytest.mark.parametrize("flag,cli_arg", [
    ("tire_fast_leak",    "--tire-fast-leak"),
    ("tire_gradual_leak", "--tire-gradual-leak"),
    ("tire_overheat",     "--tire-overheat"),
])
def test_tire_flag_builds_argv_with_cli_flag(monkeypatch, flag, cli_arg):
    """A /start with one of the three tire scenario flags includes the matching CLI flag
    in the fwe-simulator task command (W4).

    Mutation M-W4: remove ``flag`` from the builder loop in _start →
    ``cli_arg`` is absent from the simulator argv → this test fails.
    """
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, **{flag: True}))
    assert resp["statusCode"] == 200, resp
    argv = _sim_argv(ecs)
    assert cli_arg in argv, (
        f"W4: /start with {flag}=True must build argv containing {cli_arg!r}; "
        f"got argv={argv}"
    )


# ── Critical events stage 2a scenarios (spec 2026-12-10-critical-events-stage-2 T2.3) ──
# Names are literals here. Mutation M4: drop one from _CRITICAL_SCENARIOS →
# test_lambda_allowlist_matches_simulator_presets and that name's argv test fail.
_STAGE2A = (
    "oil_pressure_lost", "charging_system_failed", "ev_battery_heating_fast", "motor_overheat",
    "transmission_overheat", "stranded_hazards", "stranded_hazards_depot", "running_dry_fuel",
    "running_dry_soc", "dead_12v_parked",
)
# Geofencing (spec 2026-12-12-geofencing T4.4, review g4 sim W1). Mutation: drop one from the
# Lambda allowlist -> the allowlist test and that name's argv test fail; drop the radius bound
# -> test_bad_fence_param_is_refused[fence_radius_m-*] fails.
_GEOFENCE = ("fence_route", "fence_dwell", "fence_speeding", "towed", "missed_arrival")
# Stage 2b crash (spec 2026-12-10-critical-events-stage-2 D10, T6.1b).
_STAGE2B = ("crash", "tire_blowout", "wheel_vibration_severe", "engine_stalled_moving", "tire_sensor_fault")


def test_lambda_allowlist_matches_simulator_presets():
    import os
    import sys
    sim_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if sim_dir not in sys.path:
        sys.path.insert(0, sim_dir)
    import realtime_telemetry_simulator as rts
    assert set(sl._CRITICAL_SCENARIOS) == set(_STAGE2A) | set(_STAGE2B) | set(_GEOFENCE)
    for name in _STAGE2A + _STAGE2B + _GEOFENCE:
        assert rts._SCENARIOS[name]["critical_scenario"] == name
    assert set(sl._GEOFENCE_CRITICAL_SCENARIOS) == set(rts.GEOFENCE_SCENARIO_NAMES) == set(_GEOFENCE)


@pytest.mark.parametrize("name", _STAGE2A + _STAGE2B + _GEOFENCE)
def test_critical_scenario_builds_scenario_argv(monkeypatch, name):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario=name))
    assert resp["statusCode"] == 200, resp
    argv = _sim_argv(ecs)
    i = argv.index("--scenario")
    assert argv[i + 1] == name, argv


_FENCE_OK = {"fence_lat": 47.61, "fence_lon": -122.2, "fence_radius_m": 300,
             "fence_dwell_min": 5, "fence_speed_limit_mph": 25.5, "fence_deadline_min": 30,
             "gps_jump": True}
_FENCE_CLI = {"fence_lat": "--fence-lat", "fence_lon": "--fence-lon",
              "fence_radius_m": "--fence-radius-m", "fence_dwell_min": "--fence-dwell-min",
              "fence_speed_limit_mph": "--fence-speed-limit-mph",
              "fence_deadline_min": "--fence-deadline-min", "gps_jump": "--fence-gps-jump"}


def test_fence_params_match_the_simulator_cli():
    import ast
    import os
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "realtime_telemetry_simulator.py")
    flags = {node.args[0].value for node in ast.walk(ast.parse(open(src).read()))
             if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument"
             and node.args and isinstance(node.args[0], ast.Constant)}
    assert {k: f for k, f, _ in sl._GEOFENCE_START_PARAMS} == _FENCE_CLI
    assert set(_FENCE_CLI.values()) <= flags


@pytest.mark.parametrize("name", _GEOFENCE)
def test_fence_params_reach_the_simulator_argv(monkeypatch, name):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario=name, **_FENCE_OK))
    assert resp["statusCode"] == 200, resp
    argv = _sim_argv(ecs)
    for key, flag in _FENCE_CLI.items():
        i = argv.index(flag)
        if key == "gps_jump":
            assert i + 1 == len(argv) or argv[i + 1].startswith("--"), argv
        else:
            assert float(argv[i + 1]) == float(_FENCE_OK[key]), (flag, argv)


def test_gps_jump_false_and_absent_params_add_no_flag(monkeypatch):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="fence_route", gps_jump=False))
    assert resp["statusCode"] == 200, resp
    argv = _sim_argv(ecs)
    assert not [a for a in argv if a.startswith("--fence-")], argv


def test_fence_params_without_a_fence_scenario_add_no_flag(monkeypatch):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="oil_pressure_lost", **_FENCE_OK))
    assert resp["statusCode"] == 200, resp
    assert not [a for a in _sim_argv(ecs) if a.startswith("--fence-")]


@pytest.mark.parametrize("key,bad", [
    ("fence_lat", 90.5), ("fence_lat", -91), ("fence_lat", "north"), ("fence_lat", float("nan")),
    ("fence_lon", 180.5), ("fence_lon", float("inf")), ("fence_lon", [1]),
    ("fence_radius_m", 49), ("fence_radius_m", 5001), ("fence_radius_m", float("nan")),
    ("fence_radius_m", True), ("fence_lat", True), ("fence_radius_m", 10 ** 400),
    ("fence_dwell_min", 0.5), ("fence_dwell_min", 121),
    ("fence_speed_limit_mph", 4), ("fence_speed_limit_mph", 101),
    ("fence_deadline_min", 0), ("fence_deadline_min", 241),
    ("gps_jump", "yes"), ("gps_jump", 1),
])
def test_bad_fence_param_is_refused(monkeypatch, key, bad):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="fence_route", **{key: bad}))
    assert resp["statusCode"] == 400, resp
    body = __import__("json").loads(resp["body"])
    assert body["reason"] == "invalid_geofence_param"
    assert key in body["error"]
    assert len(body["error"]) <= 120
    # the value is not echoed: the message is one of the fixed shapes, the bounds only
    assert __import__("re").fullmatch(
        rf"{key} must be (a number|true or false|in \[-?[0-9.]+, -?[0-9.]+\])", body["error"]), body["error"]
    assert not ecs.run_task.call_args_list


@pytest.mark.parametrize("half", [{"fence_lat": 47.6}, {"fence_lon": -122.3}])
def test_half_fence_position_is_refused(monkeypatch, half):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="fence_route", **half))
    assert resp["statusCode"] == 400, resp
    body = __import__("json").loads(resp["body"])
    assert body["reason"] == "invalid_geofence_param"
    assert "together" in body["error"]
    assert not ecs.run_task.call_args_list


def test_unknown_critical_scenario_is_refused(monkeypatch):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="not_a_scenario"))
    assert resp["statusCode"] == 400, resp
    assert "unknown_critical_scenario" in resp["body"]
    assert not ecs.run_task.call_args_list


# ── Depot position (spec 2026-12-10-critical-events-stage-2 decision 104, prompt 284) ──────────────
_DEPOT_OK = {"depot_lat": 45.523, "depot_lon": -122.676}
_DEPOT_CLI = {"depot_lat": "--depot-lat", "depot_lon": "--depot-lon"}


def test_depot_params_match_the_simulator_cli():
    import ast
    import os
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "realtime_telemetry_simulator.py")
    flags = {node.args[0].value for node in ast.walk(ast.parse(open(src).read()))
             if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument"
             and node.args and isinstance(node.args[0], ast.Constant)}
    assert {k: f for k, f, _ in sl._DEPOT_START_PARAMS} == _DEPOT_CLI
    assert set(_DEPOT_CLI.values()) <= flags
    assert sl._DEPOT_SCENARIO in sl._CRITICAL_SCENARIOS


def test_depot_params_reach_the_depot_scenario_argv(monkeypatch):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="stranded_hazards_depot", **_DEPOT_OK))
    assert resp["statusCode"] == 200, resp
    argv = _sim_argv(ecs)
    assert argv[argv.index("--scenario") + 1] == "stranded_hazards_depot", argv
    for key, flag in _DEPOT_CLI.items():
        i = argv.index(flag)
        assert float(argv[i + 1]) == _DEPOT_OK[key], (flag, argv)


def test_depot_scenario_without_params_adds_no_depot_flag(monkeypatch):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="stranded_hazards_depot"))
    assert resp["statusCode"] == 200, resp
    assert not [a for a in _sim_argv(ecs) if a.startswith("--depot-")]


@pytest.mark.parametrize("name", ["stranded_hazards", "oil_pressure_lost", "fence_route"])
def test_depot_params_without_the_depot_scenario_add_no_flag(monkeypatch, name):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario=name, **_DEPOT_OK))
    assert resp["statusCode"] == 200, resp
    assert not [a for a in _sim_argv(ecs) if a.startswith("--depot-")]


@pytest.mark.parametrize("key,bad", [
    ("depot_lat", 90.5), ("depot_lat", -91), ("depot_lat", "north"), ("depot_lat", float("nan")),
    ("depot_lat", True), ("depot_lon", 180.5), ("depot_lon", float("inf")), ("depot_lon", [1]),
    ("depot_lon", 10 ** 400),
])
def test_bad_depot_param_is_refused(monkeypatch, key, bad):
    ecs, _ = _wire(monkeypatch)
    other = "depot_lon" if key == "depot_lat" else "depot_lat"
    resp = sl._start(dict(RUN, critical_scenario="stranded_hazards_depot", **{key: bad, other: 0.0}))
    assert resp["statusCode"] == 400, resp
    body = __import__("json").loads(resp["body"])
    assert body["reason"] == "invalid_depot_param"
    assert __import__("re").fullmatch(
        rf"{key} must be (a number|in \[-?[0-9.]+, -?[0-9.]+\])", body["error"]), body["error"]
    assert not ecs.run_task.call_args_list


@pytest.mark.parametrize("half", [{"depot_lat": 45.5}, {"depot_lon": -122.6}])
def test_half_depot_position_is_refused(monkeypatch, half):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="stranded_hazards_depot", **half))
    assert resp["statusCode"] == 400, resp
    body = __import__("json").loads(resp["body"])
    assert body["reason"] == "invalid_depot_param" and "together" in body["error"]
    assert not ecs.run_task.call_args_list


# ── Crash silence (spec 2026-12-10-critical-events-stage-2 D10, T6.1b) ──────────────────────────────
def test_crash_silence_param_matches_the_simulator_cli():
    import ast
    import os
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "realtime_telemetry_simulator.py")
    flags = {node.args[0].value for node in ast.walk(ast.parse(open(src).read()))
             if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument"
             and node.args and isinstance(node.args[0], ast.Constant)}
    assert {k: (f, b) for k, f, b in sl._CRASH_START_PARAMS} == {
        "crash_silence_s": ("--crash-silence-s", (0.0, 600.0))}
    assert "--crash-silence-s" in flags
    assert "crash" in sl._CRITICAL_SCENARIOS


@pytest.mark.parametrize("val", [0, 45, 600])
def test_crash_silence_reaches_the_crash_scenario_argv(monkeypatch, val):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="crash", crash_silence_s=val))
    assert resp["statusCode"] == 200, resp
    argv = _sim_argv(ecs)
    assert argv[argv.index("--scenario") + 1] == "crash", argv
    assert float(argv[argv.index("--crash-silence-s") + 1]) == val, argv


def test_crash_without_silence_adds_no_flag(monkeypatch):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="crash"))
    assert resp["statusCode"] == 200, resp
    assert "--crash-silence-s" not in _sim_argv(ecs)


def test_crash_silence_without_the_crash_scenario_adds_no_flag(monkeypatch):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="stranded_hazards", crash_silence_s=30))
    assert resp["statusCode"] == 200, resp
    assert "--crash-silence-s" not in _sim_argv(ecs)


@pytest.mark.parametrize("bad", [-1, 600.5, 10 ** 400, "soon", float("nan"), float("inf"), True, [5]])
def test_bad_crash_silence_is_refused(monkeypatch, bad):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="crash", crash_silence_s=bad))
    assert resp["statusCode"] == 400, resp
    body = __import__("json").loads(resp["body"])
    assert body["reason"] == "invalid_crash_param"
    assert body["error"] in ("crash_silence_s must be a number", "crash_silence_s must be in [0, 600]")
    assert not ecs.run_task.call_args_list


# ── Fault onset (prompt 460, spec 2026-12-21-car-trigger-post-load-hold) ──────────────────────────────
_ONSET_PRESETS = ("crash", "tire_blowout", "wheel_vibration_severe", "engine_stalled_moving", "tire_sensor_fault")


def test_onset_param_matches_the_simulator_cli():
    import ast
    import os
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "realtime_telemetry_simulator.py")
    tree = ast.parse(open(src).read())
    flags = {node.args[0].value for node in ast.walk(tree)
             if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument"
             and node.args and isinstance(node.args[0], ast.Constant)}
    assert {k: (f, b) for k, f, b in sl._ONSET_START_PARAMS} == {"ce_onset_s": ("--ce-onset-s", (0.0, 300.0))}
    assert "--ce-onset-s" in flags
    assert sl._ONSET_SCENARIOS == _ONSET_PRESETS
    # The simulator's CE_ONSET_SCENARIO_NAMES = ('crash',) + CE2B_SCENARIO_NAMES, read from its source (review c1 S1).
    ce2b = next(ast.literal_eval(n.value) for n in ast.walk(tree) if isinstance(n, ast.Assign)
                and any(getattr(t, "id", "") == "CE2B_SCENARIO_NAMES" for t in n.targets))
    assert sl._ONSET_SCENARIOS == ("crash",) + tuple(ce2b)
    hi = next(ast.literal_eval(n.value) for n in ast.walk(tree) if isinstance(n, ast.Assign)
              and any(getattr(t, "id", "") == "CE_ONSET_MAX_S" for t in n.targets))
    assert sl._ONSET_START_PARAMS[0][2] == (0.0, hi)
    assert all(s in sl._CRITICAL_SCENARIOS for s in _ONSET_PRESETS)


@pytest.mark.parametrize("scen", _ONSET_PRESETS)
@pytest.mark.parametrize("val", [0, 2, 300])
def test_onset_reaches_the_preset_argv(monkeypatch, scen, val):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario=scen, ce_onset_s=val))
    assert resp["statusCode"] == 200, resp
    argv = _sim_argv(ecs)
    assert argv[argv.index("--scenario") + 1] == scen, argv
    assert float(argv[argv.index("--ce-onset-s") + 1]) == val, argv


def test_onset_without_the_param_adds_no_flag(monkeypatch):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="tire_blowout"))
    assert resp["statusCode"] == 200, resp
    assert "--ce-onset-s" not in _sim_argv(ecs)


def test_onset_with_another_preset_adds_no_flag(monkeypatch):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="stranded_hazards", ce_onset_s=0))
    assert resp["statusCode"] == 200, resp
    assert "--ce-onset-s" not in _sim_argv(ecs)


@pytest.mark.parametrize("bad", [-1, 300.5, 10 ** 400, "soon", float("nan"), float("inf"), True, [5]])
def test_bad_onset_is_refused(monkeypatch, bad):
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="tire_blowout", ce_onset_s=bad))
    assert resp["statusCode"] == 400, resp
    body = __import__("json").loads(resp["body"])
    assert body["reason"] == "invalid_onset_param"
    assert body["error"] in ("ce_onset_s must be a number", "ce_onset_s must be in [0, 300]")
    assert not ecs.run_task.call_args_list


@pytest.mark.parametrize("raw,want", [(" 7 ", "7.0"), ("1_0", "10.0"), (25, "25.0"), (0, "0.0")])
def test_onset_reaches_argv_canonicalised(monkeypatch, raw, want):
    """Security p460 c1 S1: the value reaches argv as repr(float(v)), never the caller's string."""
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, critical_scenario="tire_blowout", ce_onset_s=raw))
    assert resp["statusCode"] == 200, resp
    argv = _sim_argv(ecs)
    assert argv[argv.index("--ce-onset-s") + 1] == want, argv
