"""A fresh FWE run has one position writer: the new agent's own sidecar.

issues/2026-11-11-trip-end-two-position-writers/

`POST /api/simulation/start` in FWE mode on a car with no running agent used to start
the agent (its `vehicle-ecu` sidecar idles at the car's location) AND a separate
`fwe-simulator` trip task on the same vcan, whose presence loop then idled at the trip's
end until the run was stopped. Two processes put GPS frames on the bus, so live state
flipped between the car's location and the trip's end, and the last write won after the
stop. Rule (user, 2026-11-11): the car stays where the trip ended, and one process
writes its position.

Now a single-car fresh run starts the agent only and writes the trip intent for that
new agent, the path a running agent already takes: the sidecar drives the trip and then
idles at the route's last point (PresenceLoop.idle_emit; pinned on the simulator side by
services/simulation/tests/test_can_signals_and_start_values.py S-W2). The separate trip
task stays only for what an intent can't carry (more than one car, an argv-only force
option).

Run from services/simulation/lambda:
    ../../../deployment/.venv/bin/python -m pytest -q test_fresh_start_single_writer.py
"""
from __future__ import annotations

import json

import pytest

import test_start_home_location as hl

sl = hl.sl
RUN = hl.RUN
VEHICLE_ID = hl.VEHICLE_ID
AGENT = "arn:aws:ecs:us-west-2:111:task/cl/agent-aaa"  # tcd._wire_start_fwe's run_task ARN


def _wire(monkeypatch, *, driver=None, running=None):
    ecs, vehicles, locs, writes = hl._wire(monkeypatch, vehicle=hl._vehicle(), running=running)
    monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vehicle_id: driver)
    suspended = []
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sim", lambda sim_id: suspended.append(sim_id))
    return ecs, writes, suspended


def _intents(writes):
    return [kw for kind, kw in writes if kind == "intent"]


def _calls(ecs):
    return [c.kwargs for c in ecs.run_task.call_args_list]


def _containers(kwargs):
    return {o["name"]: o for o in kwargs["overrides"]["containerOverrides"]}


def _simulator_processes(ecs):
    """Every container across the run's RunTask calls that runs the telemetry simulator
    (each one is a process that puts this car's GPS on the bus)."""
    out = []
    for kw in _calls(ecs):
        for name, o in _containers(kw).items():
            if "realtime_telemetry_simulator.py" in (o.get("command") or []):
                out.append(name)
    return out


def _sim_row(monkeypatch):
    rows = [c.kwargs["Item"] for c in sl.SIM_TABLE.put_item.call_args_list]
    assert len(rows) == 1, rows
    return rows[0]


# ── One writer ───────────────────────────────────────────────────────────────

def test_a_fresh_run_starts_one_process_that_writes_the_cars_position(monkeypatch):
    ecs, writes, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 200, resp
    assert _simulator_processes(ecs) == ["vehicle-ecu"], _calls(ecs)
    assert len(_calls(ecs)) == 1


def test_the_trip_is_an_intent_for_the_agent_just_started(monkeypatch):
    ecs, writes, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN))
    body = json.loads(resp["body"])
    (intent,) = _intents(writes)
    assert intent["vehicle_id"] == VEHICLE_ID
    assert intent["agent_task_arn"] == AGENT
    assert intent["sim_id"] == body["simulation_id"]
    assert intent["trips_count"] == 1
    assert body["task_arn"] == AGENT


def test_the_run_is_recorded_like_a_running_agents_run(monkeypatch):
    """intent_pending until the sidecar picks it up; /stop stops the agent (taskArn)."""
    _wire(monkeypatch)
    resp = sl._start(dict(RUN))
    row = _sim_row(monkeypatch)
    assert row["simulationId"] == json.loads(resp["body"])["simulation_id"]
    assert row["status"] == "intent_pending"
    assert row["taskArn"] == AGENT
    assert row["agentTaskArn"] == AGENT
    assert json.loads(row["config"])["_agent_task_arn"] == AGENT


def test_the_agent_carries_the_start_agent_marker(monkeypatch):
    """The row completes with the trip and the agent stays on: without the marker the
    agent counter pages it as an orphan ~10 min later."""
    ecs, _, _ = _wire(monkeypatch)
    sl._start(dict(RUN))
    (agent,) = _calls(ecs)
    assert agent.get("startedBy") == "cms-start-agent"


def test_a_running_agent_run_starts_nothing_and_writes_the_intent_as_before(monkeypatch):
    ecs, writes, _ = _wire(monkeypatch, running=hl.AGENT)
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 200, resp
    assert _calls(ecs) == []
    (intent,) = _intents(writes)
    assert intent["agent_task_arn"] == hl.AGENT
    # The running agent's run keeps the request's config as it was (no fresh-run mapping).
    assert "progressiveDegradation" not in intent["config"]


# ── The same request drives the same trip as the old trip task ───────────────

def test_the_trip_task_argv_defaults_carry_over(monkeypatch):
    _, writes, _ = _wire(monkeypatch)
    sl._start({"mode": "fwe", "trips": 2, "route_length": 12, "safety_rate": 0.15,
               "safety_scenarios": ["hard_braking"], "maintenance_scenarios": ["brake_wear"],
               "vehicles": [{"vehicleId": VEHICLE_ID, "vin": hl.VIN}]})
    (intent,) = _intents(writes)
    cfg = intent["config"]
    assert intent["trips_count"] == 2
    assert cfg["route_length"] == 12
    assert cfg["safetyRate"] == 0.15           # argv took safety_rate; the intent reads safetyRate
    # No city asked for: the trip drives from the car's assigned location (prompt 303),
    # not the argv's fallback city.
    assert not cfg.get("city")
    assert (cfg["cityLat"], cfg["cityLng"]) == (45.49, -122.66)
    assert cfg["progressiveDegradation"] is True   # the simulator's argv default
    assert cfg["safety_scenarios"] == ["hard_braking"]
    assert cfg["maintenance_scenarios"] == ["brake_wear"]


def test_caller_given_intent_values_win(monkeypatch):
    _, writes, _ = _wire(monkeypatch)
    sl._start(dict(RUN, safety_rate=0.9, safetyRate=0, progressiveDegradation=False,
                   city="", cityLat=45.5, cityLng=-122.6))
    (intent,) = _intents(writes)
    cfg = intent["config"]
    assert cfg["safetyRate"] == 0
    assert cfg["progressiveDegradation"] is False
    assert cfg["city"] == ""                   # coordinates given: no default city
    assert (cfg["cityLat"], cfg["cityLng"]) == (45.5, -122.6)


def test_no_safety_rate_leaves_the_sidecar_default(monkeypatch):
    _, writes, _ = _wire(monkeypatch)
    sl._start(dict(RUN))
    (intent,) = _intents(writes)
    assert intent["config"].get("safetyRate") is None


def test_the_run_uds_map_reaches_the_intent(monkeypatch):
    _, writes, _ = _wire(monkeypatch)
    uds = {"ECU1": {"req": "0x7E0", "resp": "0x7E8", "dtcs": ["C1234"]}}
    monkeypatch.setattr(sl, "_build_uds_dtc_map", lambda scenarios: (uds, [], set()))
    sl._start(dict(RUN, maintenance_scenarios=["brake_fault"]))
    (intent,) = _intents(writes)
    assert json.loads(intent["uds_dtc_map_json"]) == uds


def test_the_sidecar_drives_as_the_cars_assigned_driver(monkeypatch):
    ecs, _, _ = _wire(monkeypatch, driver="DRV-0042")
    sl._start(dict(RUN, driver_selection="random"))
    cmd = hl._sidecar_command(ecs)
    assert cmd[-4:] == ["--driver-id", "DRV-0042", "--driver-selection", "specific"]
    assert cmd.count("--driver-id") == 1


def test_an_explicit_driver_reaches_the_sidecar(monkeypatch):
    ecs, _, _ = _wire(monkeypatch, driver="DRV-0042")
    sl._start(dict(RUN, driver_id="DRV-0007", driver_selection="specific"))
    cmd = hl._sidecar_command(ecs)
    assert cmd[cmd.index("--driver-id") + 1] == "DRV-0007"
    assert "DRV-0042" not in cmd


def test_no_assigned_driver_passes_the_callers_selection(monkeypatch):
    ecs, _, _ = _wire(monkeypatch, driver=None)
    sl._start(dict(RUN, driver_selection="random"))
    cmd = hl._sidecar_command(ecs)
    assert cmd[-2:] == ["--driver-selection", "random"]
    assert "--driver-id" not in cmd


def test_the_sidecar_still_idles_at_the_cars_location_before_the_drive(monkeypatch):
    """432's fix stays: the lead-in position is the car's assigned location."""
    ecs, _, _ = _wire(monkeypatch, driver="DRV-0042")
    sl._start(dict(RUN))
    assert hl._city(hl._sidecar_command(ecs)) == ("45.49", "-122.66")


# ── What still takes the separate trip task ──────────────────────────────────

@pytest.mark.parametrize("extra", [
    {"force_tire_blowout": True}, {"force_engine_overheat": True},
    {"force_battery_critical": True}, {"force_brake_failure": True},
    {"force_oil_pressure_low": True}, {"force_maintenance_alert": True},
    {"force_safety_event": "hard_braking"},
])
def test_an_argv_only_option_keeps_the_trip_task(monkeypatch, extra):
    ecs, writes, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, **extra))
    assert resp["statusCode"] == 200, resp
    assert sorted(_simulator_processes(ecs)) == ["fwe-simulator", "vehicle-ecu"]
    assert _intents(writes) == []
    agent = [kw for kw in _calls(ecs) if "vehicle-ecu" in _containers(kw)]
    assert "startedBy" not in agent[0]


def _env(container):
    return {e["name"]: e["value"] for e in container.get("environment") or []}


def _trip_and_ecu(ecs):
    trip = [_containers(kw)["fwe-simulator"] for kw in _calls(ecs) if "fwe-simulator" in _containers(kw)]
    ecu = [_containers(kw)["vehicle-ecu"] for kw in _calls(ecs) if "vehicle-ecu" in _containers(kw)]
    assert len(trip) == 1 and len(ecu) == 1, _calls(ecs)
    return trip[0], ecu[0]


# issues/2026-12-14-fwe-scenario-drive-reads-parked: with a separate trip task the sidecar's
# 9 s parked frame (ignition 0, speed 0, the car's location) masked the drive at FWE.

@pytest.mark.parametrize("extra", [
    {"critical_scenario": "charging_system_failed"}, {"force_brake_failure": True},
    {"force_safety_event": "hard_braking"},
])
def test_a_separate_trip_task_tells_the_sidecar_it_owns_the_bus(monkeypatch, extra):
    ecs, _, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, **extra))
    assert resp["statusCode"] == 200, resp
    trip, ecu = _trip_and_ecu(ecs)
    assert _env(ecu).get("CMS_TRIP_TASK_OWNS_BUS") == "1"
    assert "CMS_TRIP_TASK_OWNS_BUS" not in _env(trip)


def test_a_sidecar_that_drives_the_trip_itself_keeps_the_bus(monkeypatch):
    ecs, _, _ = _wire(monkeypatch)
    sl._start(dict(RUN))
    (agent,) = _calls(ecs)
    assert "CMS_TRIP_TASK_OWNS_BUS" not in _env(_containers(agent)["vehicle-ecu"])


def test_a_no_city_run_starts_at_the_cars_location_on_either_fresh_path(monkeypatch):
    """Same request, same start: when the request names no city, the trip task's
    --city-lat/--city-lng and the sidecar intent's cityLat/cityLng are both the car's
    assigned location (Portland here), not Seattle (prompt 303, from p292 Q1)."""
    no_city = {k: v for k, v in RUN.items() if k != "city"}
    ecs, writes, _ = _wire(monkeypatch)
    sl._start(dict(no_city))
    (intent,) = _intents(writes)
    ecs, _, _ = _wire(monkeypatch)
    sl._start(dict(no_city, critical_scenario="charging_system_failed"))
    trip, ecu = _trip_and_ecu(ecs)
    assert hl._city(trip["command"]) == ("45.49", "-122.66") == hl._city(ecu["command"])
    assert (str(intent["config"]["cityLat"]), str(intent["config"]["cityLng"])) == ("45.49", "-122.66")
    assert not intent["config"].get("city")


@pytest.mark.parametrize("failure", ["raises", "no_task"])
def test_a_trip_task_that_does_not_start_releases_the_fresh_agent(monkeypatch, failure):
    """Otherwise the agent stays on with CMS_TRIP_TASK_OWNS_BUS=1 and later runs reuse it."""
    ecs, _, suspended = _wire(monkeypatch)
    agent_resp = {"tasks": [{"taskArn": AGENT, "taskDefinitionArn": "td:60"}], "failures": []}

    def run_task(**kw):
        if "fwe-simulator" in _containers(kw):
            if failure == "raises":
                raise RuntimeError("placement")
            return {"tasks": [], "failures": [{"reason": "RESOURCE:MEMORY"}]}
        return agent_resp
    ecs.run_task.side_effect = run_task
    resp = sl._start(dict(RUN, critical_scenario="charging_system_failed"))
    assert resp["statusCode"] == 500, resp
    ecs.stop_task.assert_called_once()
    assert ecs.stop_task.call_args.kwargs["task"] == AGENT
    assert len(suspended) >= 1
    assert sl.SIM_TABLE.put_item.call_args_list == []


def test_a_two_car_trip_task_owns_the_bus_too(monkeypatch):
    ecs, _, _ = _wire(monkeypatch)
    sl._start(dict(RUN, vehicles=[{"vehicleId": VEHICLE_ID, "vin": hl.VIN},
                                  {"vehicleId": "VEH-OTHER", "vin": "VINOTHER"}]))
    _trip, ecu = _trip_and_ecu(ecs)
    assert _env(ecu).get("CMS_TRIP_TASK_OWNS_BUS") == "1"


@pytest.mark.parametrize("value", [None, "None", "none", "", False])
def test_an_empty_force_option_still_runs_on_the_sidecar(monkeypatch, value):
    ecs, writes, _ = _wire(monkeypatch)
    sl._start(dict(RUN, force_safety_event=value, force_brake_failure=False))
    assert _simulator_processes(ecs) == ["vehicle-ecu"]
    assert len(_intents(writes)) == 1


def test_a_two_car_run_keeps_the_trip_task(monkeypatch):
    ecs, writes, _ = _wire(monkeypatch)
    sl._start(dict(RUN, vehicles=[{"vehicleId": VEHICLE_ID, "vin": hl.VIN},
                                  {"vehicleId": "VEH-OTHER", "vin": "VINOTHER"}]))
    assert "fwe-simulator" in _simulator_processes(ecs)
    assert _intents(writes) == []


def test_the_gate_reads_only_list_runs_of_one_car():
    assert sl._fresh_trip_on_sidecar({"vehicles": [{"vehicleId": "A"}]}) is True
    assert sl._fresh_trip_on_sidecar({"vehicles": []}) is False
    assert sl._fresh_trip_on_sidecar({"vehicles": 1}) is False
    assert sl._fresh_trip_on_sidecar({}) is False


# ── Failures leave no agent and no row behind ────────────────────────────────

def test_an_agent_that_fails_to_start_is_a_500_with_no_intent_or_row(monkeypatch):
    ecs, writes, suspended = _wire(monkeypatch)
    ecs.run_task.side_effect = RuntimeError("capacity")
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 500, resp
    assert _intents(writes) == []
    assert sl.SIM_TABLE.put_item.call_args_list == []
    assert len(_calls(ecs)) == 1  # no trip task fallback
    assert len(suspended) == 1
    ecs.stop_task.assert_not_called()


def test_an_agent_run_task_with_no_task_is_a_500(monkeypatch):
    ecs, writes, _ = _wire(monkeypatch)
    ecs.run_task.return_value = {"tasks": [], "failures": [{"reason": "RESOURCE:MEMORY"}]}
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 500, resp
    assert _intents(writes) == []
    assert len(_calls(ecs)) == 1


def test_an_invalid_intent_field_is_a_400_and_releases_the_new_agent(monkeypatch):
    ecs, _, suspended = _wire(monkeypatch)
    monkeypatch.setattr(sl, "_write_trip_intent",
                        lambda **kw: (_ for _ in ()).throw(ValueError("safetyRate: 5.0 must be <= 1.0")))
    resp = sl._start(dict(RUN, safety_rate=5))
    assert resp["statusCode"] == 400, resp
    assert sl.SIM_TABLE.put_item.call_args_list == []
    ecs.stop_task.assert_called_once()
    assert ecs.stop_task.call_args.kwargs["task"] == AGENT
    assert len(suspended) == 1


def test_a_failed_intent_write_is_a_500_and_releases_the_new_agent(monkeypatch):
    ecs, _, suspended = _wire(monkeypatch)
    monkeypatch.setattr(sl, "_write_trip_intent",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError("throttled")))
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 500, resp
    assert sl.SIM_TABLE.put_item.call_args_list == []
    assert ecs.stop_task.call_args.kwargs["task"] == AGENT
    assert len(suspended) == 1


def test_a_running_agents_failed_intent_stops_nothing(monkeypatch):
    """The release is for the agent _start just launched, never the car's own agent."""
    ecs, _, suspended = _wire(monkeypatch, running=hl.AGENT)
    monkeypatch.setattr(sl, "_write_trip_intent",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError("throttled")))
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 500, resp
    ecs.stop_task.assert_not_called()
    assert suspended == []


def test_a_failed_row_write_removes_the_intent_and_releases_the_new_agent(monkeypatch):
    """Review c1 S1: an intent with no row would drive an unrecorded trip."""
    ecs, writes, suspended = _wire(monkeypatch)
    sl.SIM_TABLE.put_item.side_effect = RuntimeError("throttled")
    removed = []
    monkeypatch.setattr(sl, "_remove_trip_intent", lambda vid, sid: removed.append((vid, sid)))
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 500, resp
    (intent,) = _intents(writes)
    assert removed == [(VEHICLE_ID, intent["sim_id"])]
    assert ecs.stop_task.call_args.kwargs["task"] == AGENT
    assert len(suspended) == 1


def test_remove_trip_intent_is_conditional_on_this_run():
    from unittest.mock import MagicMock
    table = MagicMock()
    orig = sl.ddb.Table
    sl.ddb.Table = lambda name: table
    try:
        sl._remove_trip_intent("VEH-1", "sim-abc")
    finally:
        sl.ddb.Table = orig
    kw = table.update_item.call_args.kwargs
    assert kw["Key"] == {"vehicleId": "VEH-1"}
    assert kw["UpdateExpression"] == "REMOVE tripIntent"
    assert "tripIntent.simulationId = :sid" in kw["ConditionExpression"]
    assert kw["ExpressionAttributeValues"] == {":sid": "sim-abc"}


# ── Refused before any write: what would leave the sidecar unable to drive ───

def _no_writes(ecs, writes):
    assert _calls(ecs) == [], _calls(ecs)
    assert writes == [], writes
    assert sl.SIM_TABLE.put_item.call_args_list == []


@pytest.mark.parametrize("extra", [
    {"driver_selection": "assigned"},          # configure_driver_selection's default, not an argparse choice
    {"driver_selection": "--trips"},
    {"driver_id": "-x", "driver_selection": "specific"},
    {"driver_id": "a b", "driver_selection": "specific"},
])
def test_a_driver_value_the_sidecar_cant_parse_is_a_400_before_any_write(monkeypatch, extra):
    ecs, writes, _ = _wire(monkeypatch, driver=None)
    resp = sl._start(dict(RUN, **extra))
    assert resp["statusCode"] == 400, resp
    _no_writes(ecs, writes)


def test_a_resolved_driver_id_is_checked_too(monkeypatch):
    ecs, writes, _ = _wire(monkeypatch, driver="-rogue")
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 400, resp
    _no_writes(ecs, writes)


@pytest.mark.parametrize("sel", ["random", "consistent", "specific"])
def test_every_argparse_choice_is_accepted(monkeypatch, sel):
    ecs, writes, _ = _wire(monkeypatch, driver=None)
    assert sl._start(dict(RUN, driver_selection=sel))["statusCode"] == 200


def test_the_driver_choices_match_the_simulators_argparse():
    import ast
    import os
    src = open(os.path.join(os.path.dirname(sl.__file__), "..", "realtime_telemetry_simulator.py")).read()
    choices = None
    for node in ast.walk(ast.parse(src)):
        if (isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument"
                and node.args and getattr(node.args[0], "value", None) == "--driver-selection"):
            choices = next(ast.literal_eval(k.value) for k in node.keywords if k.arg == "choices")
    assert choices is not None
    assert tuple(choices) == sl._SIDECAR_DRIVER_SELECTIONS


def test_a_bad_driver_on_a_trip_task_run_is_not_this_checks_business(monkeypatch):
    """The force-option path keeps its old behaviour (the trip task parses it)."""
    ecs, writes, _ = _wire(monkeypatch, driver=None)
    resp = sl._start(dict(RUN, driver_selection="assigned", force_brake_failure=True))
    assert resp["statusCode"] == 200, resp


def _ecs_listings(ecs, listings):
    """list_tasks answers by (family, desiredStatus); describe_tasks by ARN.

    `listings` maps ("fwe-agent" | "fwe-simulator", "RUNNING" | "STOPPED") to tasks;
    the family is matched on its suffix, so the real family name reaches list_tasks.
    """
    by_arn = {t["taskArn"]: t for ts in listings.values() for t in ts}

    def list_tasks(**kw):
        fam = kw.get("family", "")
        for (suffix, status), ts in listings.items():
            if fam.endswith(suffix) and kw.get("desiredStatus") == status:
                return {"taskArns": [t["taskArn"] for t in ts]}
        return {"taskArns": []}
    ecs.list_tasks.side_effect = list_tasks
    ecs.describe_tasks.side_effect = lambda **kw: {"tasks": [by_arn[a] for a in kw["tasks"] if a in by_arn]}


def _stopping_tasks(ecs, tasks):
    _ecs_listings(ecs, {("fwe-agent", "STOPPED"): tasks})


def _agent_task(vin, last_status, n=0):
    return {"taskArn": f"arn:aws:ecs:us-west-2:111:task/cl/old-{vin}-{n}",
            "taskDefinitionArn": "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:65",
            "lastStatus": last_status, "desiredStatus": "STOPPED",
            "overrides": {"containerOverrides": [
                {"name": "fwe-agent", "environment": [{"name": "VEHICLE_NAME", "value": vin}]}]}}


def _trip_task(cars, last_status="RUNNING", desired="RUNNING", sim_id="oldsim01"):
    return {"taskArn": f"arn:aws:ecs:us-west-2:111:task/cl/trip-{sim_id}-{last_status}",
            "taskDefinitionArn": "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-simulator:9",
            "lastStatus": last_status, "desiredStatus": desired,
            "overrides": {"containerOverrides": [
                {"name": "fwe-simulator",
                 "command": ["python3", "realtime_telemetry_simulator.py", "--vehicle-config",
                             json.dumps([{"vehicleId": vid, "vin": vin} for vid, vin in cars])],
                 "environment": [{"name": "SIM_ID", "value": sim_id}]}]}}


@pytest.mark.parametrize("last", ["RUNNING", "DEACTIVATING", "STOPPING", "DEPROVISIONING"])
def test_a_previous_agent_still_stopping_is_a_retryable_409_before_any_write(monkeypatch, last):
    ecs, writes, _ = _wire(monkeypatch)
    _stopping_tasks(ecs, [_agent_task(hl.VIN, last)])
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 409, resp
    body = json.loads(resp["body"])
    assert body["reason"] == "previous_agent_stopping" and body["retryable"] is True
    _no_writes(ecs, writes)


def test_the_listing_uses_the_bare_family_name_of_the_pinned_arn(monkeypatch):
    """FWE_TASK_DEF is a revisioned ARN in staging; ListTasks wants the family name."""
    ecs, writes, _ = _wire(monkeypatch)
    monkeypatch.setenv("FWE_TASK_DEF", "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:65")
    monkeypatch.setenv("FWE_SIM_TASK_DEF", "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-simulator:9")
    _stopping_tasks(ecs, [])
    assert sl._start(dict(RUN))["statusCode"] == 200
    fams = {(c.kwargs.get("family"), c.kwargs.get("desiredStatus"))
            for c in ecs.list_tasks.call_args_list if c.kwargs.get("family")}
    assert ("cms-test-fwe-agent", "STOPPED") in fams
    assert ("cms-test-fwe-simulator", "RUNNING") in fams
    assert ("cms-test-fwe-simulator", "STOPPED") in fams


def test_a_stopping_agent_on_the_second_page_is_found(monkeypatch):
    ecs, writes, _ = _wire(monkeypatch)
    other = [_agent_task("OTHERVIN0001", "STOPPED", n) for n in range(3)]
    mine = _agent_task(hl.VIN, "RUNNING", 9)
    by_arn = {t["taskArn"]: t for t in other + [mine]}

    def list_tasks(**kw):
        if kw.get("family", "").endswith("fwe-agent") and kw.get("desiredStatus") == "STOPPED":
            if kw.get("nextToken") == "p2":
                return {"taskArns": [mine["taskArn"]]}
            return {"taskArns": [t["taskArn"] for t in other], "nextToken": "p2"}
        return {"taskArns": []}
    ecs.list_tasks.side_effect = list_tasks
    ecs.describe_tasks.side_effect = lambda **kw: {"tasks": [by_arn[a] for a in kw["tasks"]]}
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 409, resp
    _no_writes(ecs, writes)


def test_a_stopped_agent_or_another_cars_does_not_block(monkeypatch):
    ecs, writes, _ = _wire(monkeypatch)
    _stopping_tasks(ecs, [_agent_task(hl.VIN, "STOPPED"), _agent_task("OTHERVIN0001", "RUNNING")])
    assert sl._start(dict(RUN))["statusCode"] == 200
    assert len(_intents(writes)) == 1


@pytest.mark.parametrize("cars", [
    [(VEHICLE_ID, hl.VIN)],
    [("VEH-FIRST", "VINFIRST"), (VEHICLE_ID, hl.VIN)],     # a multi-car run naming this car second
    [(VEHICLE_ID, "SOMEOTHERVIN")],                          # matched by vehicleId
    [("VEH-ALIAS", hl.VIN)],                                 # matched by VIN
])
def test_a_running_trip_task_on_this_car_is_a_409_naming_its_run(monkeypatch, cars):
    """Review c2 W5: its presence loop would take the intent and drive on the old bus."""
    ecs, writes, _ = _wire(monkeypatch)
    _ecs_listings(ecs, {("fwe-simulator", "RUNNING"): [_trip_task(cars, sim_id="oldsim01")]})
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 409, resp
    body = json.loads(resp["body"])
    assert body["reason"] == "trip_task_running" and body["retryable"] is False
    assert body["simulation_id"] == "oldsim01" and "oldsim01" in body["error"]
    assert body["task_id"] == "trip-oldsim01-RUNNING"
    assert body["task_id"] in body["error"]
    assert "arn:aws" not in json.dumps(body)   # no account id in what the UIs show
    _no_writes(ecs, writes)


def test_a_stopping_trip_task_is_a_retryable_409(monkeypatch):
    ecs, writes, _ = _wire(monkeypatch)
    _ecs_listings(ecs, {("fwe-simulator", "STOPPED"): [
        _trip_task([(VEHICLE_ID, hl.VIN)], last_status="RUNNING", desired="STOPPED")]})
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 409, resp
    body = json.loads(resp["body"])
    assert body["reason"] == "trip_task_stopping" and body["retryable"] is True
    assert body["simulation_id"] == "oldsim01"
    assert body["task_id"] == "trip-oldsim01-RUNNING"
    _no_writes(ecs, writes)


def test_a_stopped_or_other_cars_trip_task_does_not_block(monkeypatch):
    ecs, writes, _ = _wire(monkeypatch)
    _ecs_listings(ecs, {
        ("fwe-simulator", "STOPPED"): [_trip_task([(VEHICLE_ID, hl.VIN)], last_status="STOPPED",
                                                  desired="STOPPED")],
        ("fwe-simulator", "RUNNING"): [_trip_task([("VEH-OTHER", "VINOTHER")], sim_id="other01")],
    })
    assert sl._start(dict(RUN))["statusCode"] == 200
    assert len(_intents(writes)) == 1


def test_a_trip_task_with_an_unreadable_vehicle_config_does_not_block(monkeypatch):
    """Not refused on purpose: such a task would drive the database's active vehicles,
    so it could be any car, and refusing would block every car's fresh run on one task.
    _start always writes valid JSON, so it can't create one (review c3 S3)."""
    ecs, writes, _ = _wire(monkeypatch)
    t = _trip_task([(VEHICLE_ID, hl.VIN)])
    t["overrides"]["containerOverrides"][0]["command"][-1] = "not json"
    _ecs_listings(ecs, {("fwe-simulator", "RUNNING"): [t]})
    assert sl._start(dict(RUN))["statusCode"] == 200


def test_the_stopping_check_failing_is_a_retryable_503_before_any_write(monkeypatch):
    """Only the presence check's own listings fail (they name a family; the bus pick's
    don't), so the 503 is this check's, not the bus pick's can_bus_lookup_failed."""
    ecs, writes, _ = _wire(monkeypatch)

    def list_tasks(**kw):
        if kw.get("family") and kw.get("desiredStatus") == "STOPPED":
            raise RuntimeError("ThrottlingException")
        return {"taskArns": []}
    ecs.list_tasks.side_effect = list_tasks
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 503, resp
    body = json.loads(resp["body"])
    assert body["retryable"] is True and body["reason"] == "agent_state_unknown"
    _no_writes(ecs, writes)


def test_a_running_agent_run_does_not_run_the_stopping_check(monkeypatch):
    ecs, writes, _ = _wire(monkeypatch, running=hl.AGENT)
    _stopping_tasks(ecs, [_agent_task(hl.VIN, "RUNNING")])
    assert sl._start(dict(RUN))["statusCode"] == 200
    assert not [c for c in ecs.list_tasks.call_args_list if c.kwargs.get("desiredStatus") == "STOPPED"]


def test_a_trip_task_runs_sidecar_carries_no_driver_args(monkeypatch):
    """Review c1 L1: the driver goes on the sidecar only when the sidecar drives."""
    ecs, _, _ = _wire(monkeypatch, driver="DRV-0042")
    sl._start(dict(RUN, force_brake_failure=True))
    cmd = hl._sidecar_command(ecs)
    assert "--driver-id" not in cmd and "--driver-selection" not in cmd


def test_more_than_100_trip_tasks_are_described_in_chunks_of_100(monkeypatch):
    """DescribeTasks takes at most 100 ARNs (review c3 S1); the match is the 101st."""
    ecs, writes, _ = _wire(monkeypatch)
    others = [_trip_task([("VEH-OTHER", "VINOTHER")], sim_id=f"o{n:03d}") for n in range(100)]
    mine = _trip_task([(VEHICLE_ID, hl.VIN)], sim_id="mine0001")
    _ecs_listings(ecs, {("fwe-simulator", "RUNNING"): others + [mine]})
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 409, resp
    assert json.loads(resp["body"])["simulation_id"] == "mine0001"
    sizes = [len(c.kwargs["tasks"]) for c in ecs.describe_tasks.call_args_list]
    assert max(sizes) <= 100 and sum(sizes) >= 101, sizes


def test_a_task_in_both_listings_is_described_once(monkeypatch):
    ecs, writes, _ = _wire(monkeypatch)
    t = _trip_task([("VEH-OTHER", "VINOTHER")], sim_id="both01")
    _ecs_listings(ecs, {("fwe-simulator", "RUNNING"): [t], ("fwe-simulator", "STOPPED"): [t]})
    assert sl._start(dict(RUN))["statusCode"] == 200
    described = [a for c in ecs.describe_tasks.call_args_list for a in c.kwargs["tasks"]]
    assert described.count(t["taskArn"]) == 1


# ── /stop removes the run's unconsumed intent ────────────────────────────────

def _stop_with_row(monkeypatch, row):
    from unittest.mock import MagicMock
    sim_table = MagicMock()
    sim_table.get_item.return_value = {"Item": row}
    monkeypatch.setattr(sl, "SIM_TABLE", sim_table)
    monkeypatch.setattr(sl, "ecs", MagicMock())
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sim", lambda sid: None)
    removed = []
    monkeypatch.setattr(sl, "_remove_trip_intent", lambda vid, sid: removed.append((vid, sid)))
    assert sl._stop(row["simulationId"])["statusCode"] == 200
    return removed


def test_stop_removes_a_fresh_runs_intent_by_its_vehicle(monkeypatch):
    """Stopped before the new sidecar took it, the intent would wait on the vehicle row
    for the car's next agent start (e.g. the video kit's restore) and drive a trip."""
    removed = _stop_with_row(monkeypatch, {
        "simulationId": "s1", "taskArn": AGENT, "agentTaskArn": AGENT,
        "status": "intent_pending", "vehicleIdForTrips": VEHICLE_ID,
        "config": json.dumps({"vehicles": [{"vehicleId": "IGNORED", "vin": hl.VIN}]})})
    assert removed == [(VEHICLE_ID, "s1")]


def test_stop_finds_the_vehicle_in_the_config_without_a_baseline(monkeypatch):
    removed = _stop_with_row(monkeypatch, {
        "simulationId": "s2", "taskArn": AGENT, "agentTaskArn": AGENT, "status": "intent_pending",
        "config": json.dumps({"vehicles": [{"vehicleId": VEHICLE_ID, "vin": hl.VIN}]})})
    assert removed == [(VEHICLE_ID, "s2")]


@pytest.mark.parametrize("config,expected", [
    # _start writes a multi-car run's intent for the first car when its agent runs.
    (json.dumps({"vehicles": [{"vehicleId": "A"}, {"vehicleId": "B"}]}), "A"),
    (json.dumps({"vehicles": [{"vin": "VINONLY"}]}), "VINONLY"),
])
def test_stop_picks_the_vehicle_the_way_start_did(monkeypatch, config, expected):
    row = {"simulationId": "s4", "taskArn": "t", "status": "running", "config": config}
    assert _stop_with_row(monkeypatch, row) == [(expected, "s4")]


def test_stop_survives_the_condition_failing(monkeypatch):
    """Most stops find no intent of theirs (a sidecar took it, or an old-path run): the
    conditional remove fails and /stop must still answer 200 and mark the row stopped."""
    from unittest.mock import MagicMock
    from botocore.exceptions import ClientError
    sim_table = MagicMock()
    sim_table.get_item.return_value = {"Item": {
        "simulationId": "s5", "taskArn": AGENT, "agentTaskArn": AGENT, "status": "running",
        "vehicleIdForTrips": VEHICLE_ID}}
    monkeypatch.setattr(sl, "SIM_TABLE", sim_table)
    monkeypatch.setattr(sl, "ecs", MagicMock())
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sim", lambda sid: None)
    vehicles = MagicMock()
    vehicles.update_item.side_effect = ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "The conditional request failed"}},
        "UpdateItem")
    monkeypatch.setattr(sl.ddb, "Table", lambda name: vehicles)
    resp = sl._stop("s5")
    assert resp["statusCode"] == 200, resp
    assert vehicles.update_item.call_args.kwargs["ExpressionAttributeValues"] == {":sid": "s5"}
    upd = sim_table.update_item.call_args.kwargs
    assert upd["ExpressionAttributeValues"][":s"] == "stopped"


@pytest.mark.parametrize("config", [json.dumps({"vehicles": 3}), json.dumps({"vehicles": []}),
                                    "not json", "[1]", None])
def test_stop_without_a_vehicle_removes_nothing(monkeypatch, config):
    row = {"simulationId": "s3", "taskArn": "t", "status": "running"}
    if config is not None:
        row["config"] = config
    assert _stop_with_row(monkeypatch, row) == []


# ── The trip task gets the driver id the fleet check checked ─────────────────
# issues/2026-12-11-sim-start-vin-only-entry-skips-fleet-check/ (security p225 cycle 2):
# _driver_fleet_refusal checks the stripped id; the trip argv used to carry the raw one.

def _trip_command(ecs) -> list[str]:
    cmds = [o["command"] for kw in _calls(ecs) for name, o in _containers(kw).items()
            if name == "fwe-simulator"]
    assert len(cmds) == 1, cmds
    return cmds[0]


def test_the_trip_task_gets_the_normalized_driver_id(monkeypatch):
    ecs, _, _ = _wire(monkeypatch, driver="DRV-0042")
    sl._start(dict(RUN, driver_id="  DRV-0007 ", driver_selection="specific",
                   force_brake_failure=True))
    cmd = _trip_command(ecs)
    assert cmd.count("--driver-id") == 1
    assert cmd[cmd.index("--driver-id") + 1] == "DRV-0007"
    assert "DRV-0042" not in cmd


@pytest.mark.parametrize("blank", ["   ", "None", ""])
def test_a_blank_driver_id_on_the_trip_task_resolves_the_assigned_driver(monkeypatch, blank):
    ecs, _, _ = _wire(monkeypatch, driver="DRV-0042")
    sl._start(dict(RUN, driver_id=blank, driver_selection="random", force_brake_failure=True))
    cmd = _trip_command(ecs)
    assert cmd[cmd.index("--driver-id") + 1] == "DRV-0042"
    assert cmd.count("--driver-id") == 1


@pytest.mark.parametrize("mode", ["random", "consistent", None])
def test_an_explicit_driver_id_pins_specific_mode_on_the_trip_task(monkeypatch, mode):
    """The simulator reads --driver-id only in "specific" mode (security p225 cycle 3 S1)."""
    ecs, _, _ = _wire(monkeypatch, driver="DRV-0042")
    sl._start(dict(RUN, driver_id="DRV-0007", driver_selection=mode, force_brake_failure=True))
    cmd = _trip_command(ecs)
    assert cmd.count("--driver-selection") == 1
    assert cmd[cmd.index("--driver-selection") + 1] == "specific"
    assert cmd[cmd.index("--driver-id") + 1] == "DRV-0007"


def test_a_multi_car_run_without_a_driver_keeps_the_callers_mode(monkeypatch):
    ecs, _, _ = _wire(monkeypatch)
    sl._start(dict(RUN, driver_selection="random",
                   vehicles=[{"vehicleId": VEHICLE_ID, "vin": hl.VIN},
                             {"vehicleId": "VEH-OTHER", "vin": "VINOTHER"}]))
    cmd = _trip_command(ecs)
    assert "--driver-id" not in cmd
    assert cmd[cmd.index("--driver-selection") + 1] == "random"
