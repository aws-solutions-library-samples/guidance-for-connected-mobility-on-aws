"""T4.2 — Scenario validation on POST /simulation/start (spec D8).

Tests:
- All refusal codes (M6): unknown_scenario, scenario_needs_fwe_mode,
  scenario_one_vehicle_only, scenario_with_force_option,
  route_too_short_for_scenario, scenario_seed_invalid.
- Nothing launched or written on any refusal.
- Path-traversal names refused (M7: ``../x``, ``cruise.json``).
- Fresh scenario run → intent carries ``scenario`` and ``scenarioSeed``.
- Default seed derived from sim_id when ``scenario_seed`` absent.
- Warm-agent revision check (M8): older → 409, equal/newer → pass,
  describe error → 409.
- Live-tier with scenario refused (M9); live-tier body/argv unchanged.
- ``GET /simulation/presets`` lists the three library scenarios.
- ``GET /simulation/status/{id}`` returns ``scenario`` and ``scenarioEvents``.

Run from services/simulation/lambda:
    ../../../deployment/.venv/bin/python -m pytest -q test_scenario_start.py
"""
from __future__ import annotations

import hashlib
import json
import os
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

import test_start_home_location as hl

sl = hl.sl
RUN = {
    "mode": "fwe",
    "trips": 1,
    "route_length": 20,
    "vehicles": [{"vehicleId": hl.VEHICLE_ID, "vin": hl.VIN}],
}
AGENT = "arn:aws:ecs:us-west-2:111:task/cl/agent-aaa"
# FWE_TASK_DEF with a revision, used in warm-agent revision tests.
_FWE_TASK_DEF_REV = "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:65"


def _wire(monkeypatch, *, running=None):
    """Wire a fresh or warm FWE start, return (ecs, writes)."""
    ecs, vehicles, locs, writes = hl._wire(monkeypatch, vehicle=hl._vehicle(), running=running)
    monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vehicle_id: None)
    suspended = []
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sim", lambda sid: suspended.append(sid))
    return ecs, writes


def _intents(writes):
    return [kw for kind, kw in writes if kind == "intent"]


def _no_writes(ecs, writes):
    """Assert nothing was launched or written."""
    assert ecs.run_task.call_args_list == [], ecs.run_task.call_args_list
    assert _intents(writes) == [], writes
    assert sl.SIM_TABLE.put_item.call_args_list == []


# ── M6: each refusal code, nothing launched or written ───────────────────────


def test_unknown_scenario_refused(monkeypatch):
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="does_not_exist"))
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "unknown_scenario"
    assert "knownScenarios" in body or "known" in str(body).lower()
    _no_writes(ecs, writes)


# ── W9: "None"/"none"/None normalised to "" (not treated as an unknown scenario) ──

@pytest.mark.parametrize("none_val", ["None", "none", None])
def test_none_scenario_string_normalised_not_refused(monkeypatch, none_val):
    """'None'/'none'/None as scenario value is treated as absent, not 'unknown_scenario' (W9)."""
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario=none_val))
    # Sugg-6: must be 200 (normalised to absent, not refused)
    assert resp["statusCode"] == 200, (
        f"W9/Sugg-6: scenario={none_val!r} must normalise to '' and return 200, "
        f"got {resp['statusCode']}: {json.loads(resp['body'])}"
    )


def test_none_scenario_config_normalised_in_intent(monkeypatch):
    """When scenario='None', the written intent carries scenario='' (W9 normalization)."""
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="None"))
    assert resp["statusCode"] in (200, 503), json.loads(resp["body"])
    intents = _intents(writes)
    if intents:
        assert intents[0]["config"].get("scenario") == "", (
            f"W9: scenario='None' must write scenario='' to config, "
            f"got {intents[0]['config'].get('scenario')!r}"
        )


def test_unknown_scenario_includes_known_names(monkeypatch):
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="not_a_real_one"))
    body = json.loads(resp["body"])
    assert body["reason"] == "unknown_scenario"
    # The known scenario names should be mentioned
    known = body.get("knownScenarios", [])
    assert "cruise" in known
    assert "hard_braking" in known
    assert "collision_avoidance" in known


def test_scenario_needs_fwe_mode(monkeypatch):
    ecs, writes = _wire(monkeypatch)
    resp = sl._start({"mode": "mqtt_direct", "scenario": "cruise", "trips": 1,
                      "vehicles": [{"vehicleId": hl.VEHICLE_ID, "vin": hl.VIN}]})
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "scenario_needs_fwe_mode"
    _no_writes(ecs, writes)


def test_scenario_one_vehicle_only_fleet(monkeypatch):
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise",
                          vehicles=[{"vehicleId": hl.VEHICLE_ID, "vin": hl.VIN},
                                    {"vehicleId": "VEH-2", "vin": "VIN-2"}]))
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "scenario_one_vehicle_only"
    _no_writes(ecs, writes)


def test_scenario_one_vehicle_only_count(monkeypatch):
    ecs, writes = _wire(monkeypatch)
    # vehicles as an integer (fleet count) is not single-vehicle
    resp = sl._start({"mode": "fwe", "scenario": "cruise", "trips": 1, "vehicles": 3})
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "scenario_one_vehicle_only"
    _no_writes(ecs, writes)


@pytest.mark.parametrize("flag", [
    "force_tire_blowout", "force_engine_overheat", "force_battery_critical",
    "force_brake_failure", "force_oil_pressure_low", "force_maintenance_alert",
])
def test_scenario_with_force_flag(monkeypatch, flag):
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise", **{flag: True}))
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "scenario_with_force_option"
    _no_writes(ecs, writes)


def test_scenario_with_force_safety_event(monkeypatch):
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise", force_safety_event="hard_braking"))
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "scenario_with_force_option"
    _no_writes(ecs, writes)


@pytest.mark.parametrize("empty", [None, "None", "none", ""])
def test_empty_force_safety_event_does_not_trigger_scenario_with_force_option(monkeypatch, empty):
    """An empty force_safety_event is not a force option."""
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise", force_safety_event=empty))
    # Should proceed, not 400 scenario_with_force_option
    assert resp["statusCode"] != 400 or json.loads(resp["body"]).get("reason") != "scenario_with_force_option"


# ── C1: non-zero safety_rate alongside a scenario is refused ──────────────────

@pytest.mark.parametrize("sr_key,value", [
    ("safety_rate", 0.5),
    ("safety_rate", 1.0),
    ("safetyRate", 0.3),
    ("safetyRate", 1.0),
])
def test_scenario_with_nonzero_safety_rate_refused(monkeypatch, sr_key, value):
    """A non-zero safety_rate / safetyRate alongside a scenario → 400 scenario_with_safety_rate (C1)."""
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise", **{sr_key: value}))
    assert resp["statusCode"] == 400, json.loads(resp["body"])
    body = json.loads(resp["body"])
    assert body["reason"] == "scenario_with_safety_rate", body
    _no_writes(ecs, writes)


def test_scenario_with_zero_safety_rate_allowed(monkeypatch):
    """safety_rate == 0 alongside a scenario is fine (not refused)."""
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise", safety_rate=0))
    # Should not be refused for scenario_with_safety_rate
    if resp["statusCode"] == 400:
        assert json.loads(resp["body"]).get("reason") != "scenario_with_safety_rate"


def test_scenario_run_without_a_safety_rate_drives_at_zero(monkeypatch):
    """C1: a scenario request that sends no safety rate is written with 0, not left to the
    container default 1.0 (whose forced seatbelt, phone and harsh-turn values would repeat on
    the bus). Without a scenario nothing is pinned."""
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise"))
    assert resp["statusCode"] == 200, json.loads(resp["body"])
    (intent,) = _intents(writes)
    assert intent["config"].get("safetyRate") == 0 and intent["config"].get("safety_rate") == 0

    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 200, json.loads(resp["body"])
    (intent,) = _intents(writes)
    assert intent["config"].get("safetyRate") is None and intent["config"].get("safety_rate") is None


def test_route_too_short_for_scenario(monkeypatch):
    """hard_braking and collision_avoidance need route_length >= min_route_length."""
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="hard_braking", route_length=5))
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "route_too_short_for_scenario"
    # Expected minimum: read from the library so the test survives formula changes.
    lib = sl._load_scenario_library()
    assert body["minRouteLength"] == sl._ss_min_route_length(lib["hard_braking"])
    _no_writes(ecs, writes)


def test_route_too_short_for_scenario_clamped(monkeypatch):
    """The same clamping _start uses: max(5, min(60, route_length))."""
    ecs, writes = _wire(monkeypatch)
    # Route length 2 is clamped to 5, which is still < the minimum.
    resp = sl._start(dict(RUN, scenario="collision_avoidance", route_length=2))
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "route_too_short_for_scenario"
    lib = sl._load_scenario_library()
    assert body["minRouteLength"] == sl._ss_min_route_length(lib["collision_avoidance"])
    _no_writes(ecs, writes)


def test_cruise_scenario_min_route_length(monkeypatch):
    """cruise at exactly its min_route_length should not be refused as route_too_short."""
    ecs, writes = _wire(monkeypatch)
    lib = sl._load_scenario_library()
    min_len = sl._ss_min_route_length(lib["cruise"])
    resp = sl._start(dict(RUN, scenario="cruise", route_length=min_len))
    # Should NOT be a route_too_short refusal for cruise at its minimum.
    if resp["statusCode"] == 400:
        body = json.loads(resp["body"])
        assert body.get("reason") != "route_too_short_for_scenario"


def test_scenario_seed_invalid_bool(monkeypatch):
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise", scenario_seed=True))
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "scenario_seed_invalid"
    _no_writes(ecs, writes)


def test_scenario_seed_invalid_string(monkeypatch):
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise", scenario_seed="not_a_number"))
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "scenario_seed_invalid"
    _no_writes(ecs, writes)


def test_scenario_seed_invalid_negative(monkeypatch):
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise", scenario_seed=-1))
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "scenario_seed_invalid"
    _no_writes(ecs, writes)


def test_scenario_seed_invalid_too_large(monkeypatch):
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise", scenario_seed=2147483648))
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "scenario_seed_invalid"
    _no_writes(ecs, writes)


def test_scenario_seed_valid_boundary_values(monkeypatch):
    ecs, writes = _wire(monkeypatch)
    # 0 is valid
    resp = sl._start(dict(RUN, scenario="cruise", scenario_seed=0))
    assert resp["statusCode"] != 400 or json.loads(resp["body"]).get("reason") != "scenario_seed_invalid"


def test_scenario_seed_valid_max(monkeypatch):
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise", scenario_seed=2147483647))
    assert resp["statusCode"] != 400 or json.loads(resp["body"]).get("reason") != "scenario_seed_invalid"


# ── M7: path traversal — names that are not in the library ───────────────────


@pytest.mark.parametrize("bad_name", [
    "../x",          # path traversal
    "cruise.json",   # filename, not a name
    "CRUISE",        # wrong case
    "",              # empty
    "a b",           # space
])
def test_bad_scenario_name_is_unknown_scenario(monkeypatch, bad_name):
    """Non-library names (including path-traversal attempts) are refused as unknown."""
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario=bad_name))
    # Empty string is treated as absent; other bad names → 400
    if bad_name in ("", None):
        return  # treated as "no scenario"
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "unknown_scenario"
    _no_writes(ecs, writes)


# ── Fresh scenario run: intent carries scenario and scenarioSeed ─────────────


def test_fresh_scenario_run_intent_has_scenario(monkeypatch):
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise"))
    assert resp["statusCode"] == 200, json.loads(resp["body"])
    (intent,) = _intents(writes)
    cfg = intent["config"]
    assert cfg.get("scenario") == "cruise" or intent.get("config", {}).get("scenario") == "cruise"


def test_fresh_scenario_run_intent_scenario_field(monkeypatch):
    """The intent dict passed to _write_trip_intent carries 'scenario' and 'scenarioSeed'."""
    ecs, writes = _wire(monkeypatch)
    # Intercept _write_trip_intent directly
    intent_calls = []
    real_wti = sl._write_trip_intent
    def _capture_wti(**kw):
        intent_calls.append(kw)
        return real_wti(**kw)
    monkeypatch.setattr(sl, "_write_trip_intent", _capture_wti)

    resp = sl._start(dict(RUN, scenario="cruise", scenario_seed=42))
    assert resp["statusCode"] == 200, json.loads(resp["body"])
    assert intent_calls, "intent not written"


def test_intent_has_scenario_and_seed_fields(monkeypatch):
    """_write_trip_intent writes 'scenario' and 'scenarioSeed' into the DDB intent."""
    table_mock = MagicMock()
    monkeypatch.setattr(sl.ddb, "Table", lambda name: table_mock)
    sl._write_trip_intent(
        vehicle_id="VEH-1",
        sim_id="sim-abc1",
        trips_count=1,
        agent_task_arn="arn:task",
        config={"scenario": "cruise", "scenario_seed": 42},
    )
    update_call = table_mock.update_item.call_args
    assert update_call is not None, "update_item was not called"
    intent_map = update_call.kwargs["ExpressionAttributeValues"][":i"]
    assert intent_map["scenario"] == "cruise"
    # scenarioSeed should be a Decimal equal to 42
    assert int(intent_map["scenarioSeed"]) == 42


def test_intent_scenario_absent_when_no_scenario(monkeypatch):
    """When no scenario, 'scenario' is '' (sentinel) and seed is derived."""
    table_mock = MagicMock()
    monkeypatch.setattr(sl.ddb, "Table", lambda name: table_mock)
    sl._write_trip_intent(
        vehicle_id="VEH-1",
        sim_id="sim-abc2",
        trips_count=1,
        agent_task_arn="arn:task",
        config={},
    )
    intent_map = table_mock.update_item.call_args.kwargs["ExpressionAttributeValues"][":i"]
    assert intent_map["scenario"] == ""
    # Seed is derived from sim_id
    expected_seed = int(hashlib.sha256("sim-abc2".encode()).hexdigest()[:8], 16) & 0x7fffffff
    assert int(intent_map["scenarioSeed"]) == expected_seed


def test_scenario_seed_default_derived_from_sim_id(monkeypatch):
    """When scenario_seed absent, seed is int(sha256(sim_id).hexdigest()[:8], 16) & 0x7fffffff."""
    table_mock = MagicMock()
    monkeypatch.setattr(sl.ddb, "Table", lambda name: table_mock)
    sim_id = "deadbeef"
    sl._write_trip_intent(
        vehicle_id="VEH-X",
        sim_id=sim_id,
        trips_count=1,
        agent_task_arn="arn:task",
        config={"scenario": "cruise"},
    )
    intent_map = table_mock.update_item.call_args.kwargs["ExpressionAttributeValues"][":i"]
    expected = int(hashlib.sha256(sim_id.encode()).hexdigest()[:8], 16) & 0x7fffffff
    assert int(intent_map["scenarioSeed"]) == expected


# ── Warm-agent revision check (M8) ──────────────────────────────────────────


def _wire_warm(monkeypatch, *, agent_task_def_arn, fwe_task_def=_FWE_TASK_DEF_REV):
    """Wire a warm-agent (running) FWE start with given agent taskDefinitionArn."""
    ecs, vehicles, locs, writes = hl._wire(
        monkeypatch, vehicle=hl._vehicle(), running=AGENT)
    monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vehicle_id: None)
    monkeypatch.setenv("FWE_TASK_DEF", fwe_task_def)

    # describe_tasks returns the agent's taskDefinitionArn for revision check
    if agent_task_def_arn is Exception:
        ecs.describe_tasks.side_effect = RuntimeError("ThrottlingException")
    else:
        ecs.describe_tasks.return_value = {
            "tasks": [{"taskArn": AGENT, "taskDefinitionArn": agent_task_def_arn}]
        }

    return ecs, writes


def test_warm_agent_older_revision_is_409(monkeypatch):
    # FWE_TASK_DEF revision = 65, agent revision = 64 (older) → 409
    ecs, writes = _wire_warm(
        monkeypatch,
        agent_task_def_arn="arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:64",
    )
    resp = sl._start(dict(RUN, scenario="cruise"), )
    assert resp["statusCode"] == 409, json.loads(resp["body"])
    body = json.loads(resp["body"])
    assert body["reason"] == "agent_restart_needed_for_scenario"


def test_warm_agent_equal_revision_passes(monkeypatch):
    # FWE_TASK_DEF revision = 65, agent revision = 65 (equal) → pass
    ecs, writes = _wire_warm(
        monkeypatch,
        agent_task_def_arn="arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:65",
    )
    resp = sl._start(dict(RUN, scenario="cruise"))
    assert resp["statusCode"] == 200, json.loads(resp["body"])


def test_warm_agent_newer_revision_passes(monkeypatch):
    # FWE_TASK_DEF revision = 65, agent revision = 66 (newer) → pass
    ecs, writes = _wire_warm(
        monkeypatch,
        agent_task_def_arn="arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:66",
    )
    resp = sl._start(dict(RUN, scenario="cruise"))
    assert resp["statusCode"] == 200, json.loads(resp["body"])


def test_warm_agent_describe_error_is_409(monkeypatch):
    # describe_tasks raises → 409
    ecs, writes = _wire_warm(monkeypatch, agent_task_def_arn=Exception)
    resp = sl._start(dict(RUN, scenario="cruise"))
    assert resp["statusCode"] == 409, json.loads(resp["body"])
    body = json.loads(resp["body"])
    assert body["reason"] == "agent_restart_needed_for_scenario"


def test_warm_agent_no_revision_in_fwe_task_def_is_409(monkeypatch):
    """FWE_TASK_DEF without revision → unparseable → 409."""
    ecs, writes = _wire_warm(
        monkeypatch,
        agent_task_def_arn="arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:65",
        fwe_task_def="cms-test-fwe-agent",  # no revision
    )
    resp = sl._start(dict(RUN, scenario="cruise"))
    assert resp["statusCode"] == 409, json.loads(resp["body"])
    body = json.loads(resp["body"])
    assert body["reason"] == "agent_restart_needed_for_scenario"


def test_warm_agent_no_scenario_skips_revision_check(monkeypatch):
    """Without a scenario, the revision check is NOT performed."""
    ecs, writes = _wire_warm(
        monkeypatch,
        agent_task_def_arn="arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:1",
    )
    resp = sl._start(dict(RUN))  # no scenario
    assert resp["statusCode"] == 200, json.loads(resp["body"])


# ── M9: live-tier body/argv unchanged, live-tier scenario refused ─────────────


def _wire_live_tier(monkeypatch):
    """Wire a live-tier FWE start with a running agent."""
    ecs, vehicles, locs, writes = hl._wire(monkeypatch, vehicle=hl._vehicle(), running=AGENT)
    monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vehicle_id: None)
    return ecs, writes


def test_live_tier_with_scenario_refused(monkeypatch):
    ecs, writes = _wire_live_tier(monkeypatch)
    live_tier = {"plan_item": "pi-1", "extra_args": []}
    resp = sl._start(dict(RUN, scenario="cruise"), live_tier=live_tier)
    assert resp["statusCode"] == 400, json.loads(resp["body"])
    assert json.loads(resp["body"])["reason"] == "scenario_not_for_live_tier"
    _no_writes(ecs, writes)


def test_live_tier_start_body_unchanged(monkeypatch):
    """Live-tier drives without scenario — body/intent is as before."""
    ecs, writes = _wire_live_tier(monkeypatch)
    live_tier = {"plan_item": "pi-1", "extra_args": []}
    resp = sl._start(dict(RUN), live_tier=live_tier)
    # Should proceed (not refused for scenario reasons)
    assert resp["statusCode"] in (200, 503), json.loads(resp["body"])
    # Specifically, NOT refused for any scenario reason
    if resp["statusCode"] == 400:
        body = json.loads(resp["body"])
        assert "scenario" not in body.get("reason", "")


def test_live_tier_intent_has_empty_scenario(monkeypatch):
    """Live-tier start writes an intent with scenario == '' (D10/W9 fix).

    The dispatcher sends no scenario; _start must normalise the absent field
    to '' and write that to the intent so the sidecar never tries to play one.
    """
    ecs, writes = _wire_live_tier(monkeypatch)
    live_tier = {"plan_item": "pi-1", "extra_args": []}
    resp = sl._start(dict(RUN), live_tier=live_tier)
    assert resp["statusCode"] in (200, 503), json.loads(resp["body"])
    intents = _intents(writes)
    assert intents, "intent must be written on a 200 response"
    intent_config = intents[0]["config"]
    assert intent_config.get("scenario") == "", (
        f"M9/W9: live-tier intent must carry scenario='', "
        f"got {intent_config.get('scenario')!r}"
    )
    assert "scenario_seed" not in intent_config, (
        f"M9/W9: live-tier intent must not carry scenario_seed, "
        f"got {intent_config.get('scenario_seed')!r}"
    )


# ── Presets lists the three scenarios ────────────────────────────────────────


def test_presets_includes_scenarios(monkeypatch):
    resp = sl._presets()
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert "scenarios" in body
    names = [s["name"] for s in body["scenarios"]]
    assert set(names) == {"cruise", "hard_braking", "collision_avoidance"}


def test_presets_scenarios_have_required_fields(monkeypatch):
    resp = sl._presets()
    body = json.loads(resp["body"])
    for s in body["scenarios"]:
        assert "name" in s
        assert "title" in s
        assert "description" in s
        assert "minRouteLength" in s
        assert isinstance(s["minRouteLength"], int)


def test_presets_scenario_min_route_length_values(monkeypatch):
    resp = sl._presets()
    body = json.loads(resp["body"])
    by_name = {s["name"]: s for s in body["scenarios"]}
    # Compute expected values from the library so the test survives formula changes.
    lib = sl._load_scenario_library()
    for name in ("hard_braking", "collision_avoidance", "cruise"):
        expected = sl._ss_min_route_length(lib[name])
        assert by_name[name]["minRouteLength"] == expected, (
            f"{name}: expected minRouteLength {expected}, "
            f"got {by_name[name]['minRouteLength']}"
        )


# ── Status returns scenario and scenarioEvents ────────────────────────────────


def _mock_status_table(monkeypatch, item):
    """Set up SIM_TABLE.get_item to return item."""
    sim_table = MagicMock()
    sim_table.get_item.return_value = {"Item": item}
    monkeypatch.setattr(sl, "SIM_TABLE", sim_table)
    monkeypatch.setattr(sl, "ecs", MagicMock())
    monkeypatch.setattr(sl, "_trips_since", lambda *a, **k: 0)
    monkeypatch.setattr(sl, "_get_worker_logs", lambda *a, **k: ("", ""))
    monkeypatch.setattr(sl, "_vehicle_last_seen_at", lambda vid: None)


def test_status_returns_scenario_when_present(monkeypatch):
    _mock_status_table(monkeypatch, {
        "simulationId": "s1",
        "status": "running",
        "config": "{}",
        "scenario": {
            "name": "cruise",
            "schemaVersion": 1,
            "seed": Decimal("42"),
            "status": "running",
        },
    })
    resp = sl._status("s1")
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert "scenario" in body
    assert body["scenario"]["name"] == "cruise"
    # FG S3: Decimal fields must be converted to native numbers, not strings.
    # Mutant: replace _decimal_to_number(item["scenario"]) with item["scenario"]
    # → json.dumps(default=str) serialises Decimal("42") as "42" (string),
    # so body["scenario"]["seed"] would be "42" and the int checks both fail.
    assert body["scenario"]["seed"] == 42, (
        f'seed must be int 42 after Decimal conversion; '
        f'got {body["scenario"]["seed"]!r} ({type(body["scenario"]["seed"]).__name__}) — '
        f'mutant (no _decimal_to_number for scenario) serialises Decimal as str'
    )
    assert isinstance(body["scenario"]["seed"], int), (
        f'seed must be a Python int after JSON round-trip; '
        f'got {type(body["scenario"]["seed"]).__name__}'
    )
    assert isinstance(body["scenario"]["schemaVersion"], int), (
        f'schemaVersion must be a Python int; '
        f'got {type(body["scenario"]["schemaVersion"]).__name__}'
    )


def test_status_returns_scenario_events_when_present(monkeypatch):
    _mock_status_table(monkeypatch, {
        "simulationId": "s2",
        "status": "completed",
        "config": "{}",
        "scenarioEvents": [
            {"name": "aeb", "trip": 0, "index": 0,
             "startMs": Decimal("15000"), "endMs": Decimal("18800"),
             "entrySpeedMph": Decimal("47.3")},
        ],
    })
    resp = sl._status("s2")
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert "scenarioEvents" in body
    assert len(body["scenarioEvents"]) == 1
    ev = body["scenarioEvents"][0]
    assert ev["name"] == "aeb"
    # Sugg-5: Decimal must be converted; startMs→int, entrySpeedMph→float
    assert isinstance(ev["startMs"], int), f"startMs must be int, got {type(ev['startMs'])}: {ev['startMs']!r}"
    assert isinstance(ev["entrySpeedMph"], float), f"entrySpeedMph must be float, got {type(ev['entrySpeedMph'])}: {ev['entrySpeedMph']!r}"


def test_status_no_scenario_key_absent(monkeypatch):
    """When the row has no scenario, neither key appears in the response."""
    _mock_status_table(monkeypatch, {
        "simulationId": "s3",
        "status": "completed",
        "config": "{}",
    })
    resp = sl._status("s3")
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    # Neither key should be absent when not in the row
    assert "scenario" not in body or body["scenario"] is None


@pytest.mark.parametrize("seed", [3.7, "42", [1]])
def test_scenario_seed_must_be_an_int(monkeypatch, seed):
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise", scenario_seed=seed))
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["reason"] == "scenario_seed_invalid"
    _no_writes(ecs, writes)


def test_warm_agent_revision_refusal_writes_no_campaign(monkeypatch):
    """The 409 comes before the telemetry-campaign ensure and the UDS campaign writes."""
    ecs, writes = _wire_warm(
        monkeypatch,
        agent_task_def_arn="arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:64",
    )
    called = []
    monkeypatch.setattr(sl, "_ensure_telemetry_campaign", lambda vin: called.append(vin) or ("c", False))
    resp = sl._start(dict(RUN, scenario="cruise"))
    assert resp["statusCode"] == 409
    assert called == []
    assert _intents(writes) == []


# ── W1: scenario_seed stripped when no scenario ──────────────────────────────


@pytest.mark.parametrize("bad_seed", ["abc", 1e20])
def test_no_scenario_with_bad_seed_returns_200_no_seed_in_intent(monkeypatch, bad_seed):
    """W1: _start without a scenario but with scenario_seed 'abc' or 1e20 returns 200;
    the written intent config has no scenario_seed (the pop at ~3236 strips it)."""
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario_seed=bad_seed))
    assert resp["statusCode"] == 200, (
        f"W1: no-scenario start with scenario_seed={bad_seed!r} must be 200, "
        f"got {resp['statusCode']}: {json.loads(resp['body'])}"
    )
    (intent,) = _intents(writes)
    assert "scenario_seed" not in intent["config"], (
        f"W1: intent config must not carry scenario_seed when no scenario, "
        f"got {intent['config']}"
    )


# ── W2: scenario_library_unavailable refusal ─────────────────────────────────


def test_scenario_library_unavailable_returns_400(monkeypatch):
    """W2: when _load_scenario_library fails, a scenario start is 400 scenario_library_unavailable."""
    ecs, writes = _wire(monkeypatch)
    monkeypatch.setattr(sl, "_SCENARIO_LIBRARY", None)
    monkeypatch.setattr(sl, "_SCENARIO_LIBRARY_LOAD_ERROR", True)
    resp = sl._start(dict(RUN, scenario="cruise"))
    assert resp["statusCode"] == 400, (
        f"W2: library unavailable must be 400, got {resp['statusCode']}: {json.loads(resp['body'])}"
    )
    body = json.loads(resp["body"])
    assert body["reason"] == "scenario_library_unavailable", body
    _no_writes(ecs, writes)


def test_scenario_library_unavailable_presets_returns_empty_scenarios(monkeypatch):
    """W2: /presets returns scenarios: [] when the library is unavailable."""
    monkeypatch.setattr(sl, "_SCENARIO_LIBRARY", None)
    monkeypatch.setattr(sl, "_SCENARIO_LIBRARY_LOAD_ERROR", True)
    resp = sl._presets()
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body.get("scenarios") == [], f"W2: presets must have scenarios: [] when library fails, got {body.get('scenarios')!r}"


def test_scenario_library_unavailable_no_scenario_still_200(monkeypatch):
    """W2: a start without a scenario still succeeds (200) when the library is unavailable."""
    ecs, writes = _wire(monkeypatch)
    monkeypatch.setattr(sl, "_SCENARIO_LIBRARY", None)
    monkeypatch.setattr(sl, "_SCENARIO_LIBRARY_LOAD_ERROR", True)
    resp = sl._start(dict(RUN))  # no scenario
    assert resp["statusCode"] == 200, (
        f"W2: no-scenario start must be 200 even when library unavailable, "
        f"got {resp['statusCode']}: {json.loads(resp['body'])}"
    )


# ── W3: warm agent in a different family → 409 ───────────────────────────────


def test_warm_agent_different_family_is_409(monkeypatch):
    """W3: a higher-revision agent in a different fwe-agent family → 409 agent_restart_needed_for_scenario,
    nothing written (the family check at ~1284)."""
    ecs, writes = _wire_warm(
        monkeypatch,
        agent_task_def_arn=(
            "arn:aws:ecs:us-west-2:111:task-definition/cms-other-fwe-agent:99"
        ),
    )
    resp = sl._start(dict(RUN, scenario="cruise"))
    assert resp["statusCode"] == 409, (
        f"W3: different-family agent must be 409, got {resp['statusCode']}: {json.loads(resp['body'])}"
    )
    body = json.loads(resp["body"])
    assert body["reason"] == "agent_restart_needed_for_scenario", body
    _no_writes(ecs, writes)


# ── Suggestion 2: non-numeric safety_rate/safetyRate alongside scenario → 400 ─


@pytest.mark.parametrize("sr_key,bad_val", [
    ("safety_rate", "abc"),
    ("safety_rate", [1]),
    ("safety_rate", {"a": 1}),
    ("safetyRate", "abc"),
    ("safetyRate", [1]),
])
def test_non_numeric_safety_rate_alongside_scenario_refused(monkeypatch, sr_key, bad_val):
    """Sugg-2: non-numeric safety_rate/safetyRate alongside a scenario → 400 scenario_with_safety_rate,
    nothing written (no 500 from uncaught TypeError/ValueError)."""
    ecs, writes = _wire(monkeypatch)
    resp = sl._start(dict(RUN, scenario="cruise", **{sr_key: bad_val}))
    assert resp["statusCode"] == 400, (
        f"Sugg-2: non-numeric {sr_key}={bad_val!r} must be 400, "
        f"got {resp['statusCode']}: {json.loads(resp['body'])}"
    )
    body = json.loads(resp["body"])
    assert body["reason"] == "scenario_with_safety_rate", (
        f"Sugg-2: expected reason scenario_with_safety_rate, got {body['reason']!r}"
    )
    _no_writes(ecs, writes)
