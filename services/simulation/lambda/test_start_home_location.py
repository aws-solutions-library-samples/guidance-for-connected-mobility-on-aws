"""A trip started with no agent running idles at the car's own location, not New York.

issues/2026-11-11-trip-start-agent-idles-in-new-york

`POST /api/simulation/start` in FWE mode on a car with no running agent starts one
(`_start`'s fresh-agent branch). Its vehicle-ecu sidecar got no `--city-lat/--city-lng`,
so it idled at the argparse default `--city nyc` (40.7128, -74.006) during the lead-in and
after the drive, and that became the car's live position. The 2026-11-04 fix
(test_agent_start_home_location.py) covered `_agent_start` only.

Now the sidecar's coordinates are a required argument of `_build_fwe_container_overrides`,
and `_start` resolves them with `_vehicle_location_coords` (the vehicle row's own
`fleetId` + `locationId`), refusing the run before any write when there is none.

Run from services/simulation/lambda:
    ../../../deployment/.venv/bin/python -m pytest -q test_start_home_location.py
"""
from __future__ import annotations

import ast
import json
import os
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

import test_cert_delivery as tcd

sl = tcd.sl

# The campaign stub in tcd._wire_start_fwe covers this VIN.
VIN = "VINTEST0001"
VEHICLE_ID = "VEH-TEST-LOC-002"
# Not demo-city-public: the own-fleet test uses that real fleet id as the decoy, so a
# lookup with a hardcoded fleet fails (mutant M10).
FLEET = "fleet-loc-test"
LOCATION = "loc-city-pdx-south"
PORTLAND = {"latitude": Decimal("45.49"), "longitude": Decimal("-122.66")}
NEW_YORK = ("40.7128", "-74.006")
AGENT = "arn:aws:ecs:us-west-2:111:task/cl/agent-running"
RUN = {"mode": "fwe", "trips": 1, "city": "seattle",
       "vehicles": [{"vehicleId": VEHICLE_ID, "vin": VIN}]}


class _Table:
    """A DynamoDB Table with boto3's keyword-only get_item and an exact key schema."""

    def __init__(self, key_names, items=None, error=None):
        self.key_names = tuple(key_names)
        self.items = dict(items or {})
        self.error = error
        self.calls = []

    def get_item(self, *, Key, **kwargs):
        assert set(Key) == set(self.key_names), f"key {sorted(Key)} != {sorted(self.key_names)}"
        self.calls.append(dict(Key))
        if self.error is not None:
            raise self.error
        item = self.items.get(tuple(Key[k] for k in self.key_names))
        return {"Item": dict(item)} if item is not None else {}


def _vehicle(**overrides):
    # lastLatitude/lastLongitude are a valid position elsewhere (Seattle): the start must
    # use the assigned location, never these (same rule as _agent_start).
    row = {"vehicleId": VEHICLE_ID, "vin": VIN, "fleetId": FLEET, "locationId": LOCATION,
           "fuelType": "electric", "lastLatitude": Decimal("47.61"),
           "lastLongitude": Decimal("-122.33")}
    row.update(overrides)
    return {k: v for k, v in row.items() if v is not None}


def _wire(monkeypatch, *, vehicle=None, locations=None, locations_error=None, running=None):
    """_start in FWE mode with the given vehicle and location rows.

    `running` is the car's running agent ARN (None: a fresh agent is started).
    Returns (ecs mock, vehicles table, locations table, writes).
    """
    ecs = MagicMock()
    tcd._wire_start_fwe(monkeypatch, ecs, tcd._MIGRATED_ROW)
    # The revision the fresh agent launches on: the old one (no CMS_EDGE_PATH), whose
    # vehicle-ecu override these tests pin (Group 4 fix F4.1 reads it before run_task).
    ecs.describe_task_definition.return_value = {"taskDefinition": {
        "taskDefinitionArn": "arn:aws:ecs:us-west-2:111:task-definition/cms-test-fwe-agent:60",
        "containerDefinitions": [{"name": "fwe-agent", "environment": []}]}}
    other_tables = sl.ddb.Table
    vehicles = _Table(("vehicleId",), {(VEHICLE_ID,): vehicle} if vehicle is not None else {})
    loc_items = {(FLEET, LOCATION): PORTLAND} if locations is None else locations
    locs = _Table(("fleetId", "locationId"), loc_items, error=locations_error)

    def _table(name):
        if name == f"cms-{sl.STAGE}-storage-vehicles":
            return vehicles
        if name == f"cms-{sl.STAGE}-storage-fleet-locations":
            return locs
        return other_tables(name)

    monkeypatch.setattr(sl.ddb, "Table", _table)
    monkeypatch.setattr(sl, "_check_running_tasks", lambda vin, strict=False: running)
    monkeypatch.setattr(sl, "_pick_can_bus", lambda replacing_task_arn=None: ("vcan3", None))
    monkeypatch.setattr(sl, "_resolve_agent_vcan", lambda arn: "vcan3")
    monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vehicle_id: None)
    writes = []
    monkeypatch.setattr(sl, "_ensure_telemetry_campaign",
                        lambda vin: writes.append(("telemetry", vin)) or ({"id": "c"}, False))
    monkeypatch.setattr(sl, "_ensure_uds_campaign", lambda *a, **k: writes.append(("uds", a)))
    monkeypatch.setattr(sl, "_suspend_stale_uds_campaigns_for_vin",
                        lambda vin: writes.append(("suspend", vin)))
    monkeypatch.setattr(sl, "_write_trip_intent", lambda **kw: writes.append(("intent", kw)))
    return ecs, vehicles, locs, writes


def _agent_calls(ecs):
    return [c.kwargs for c in ecs.run_task.call_args_list
            if any(o.get("name") == "vehicle-ecu"
                   for o in c.kwargs["overrides"]["containerOverrides"])]


def _sidecar_command(ecs) -> list[str]:
    calls = _agent_calls(ecs)
    assert len(calls) == 1, ecs.run_task.call_args_list
    ecu = [o for o in calls[0]["overrides"]["containerOverrides"] if o["name"] == "vehicle-ecu"]
    assert len(ecu) == 1
    return ecu[0]["command"]


def _city(cmd: list[str]) -> tuple[str, str] | None:
    """The single --city-lat/--city-lng pair on the command, or None if neither is there."""
    lats = [i for i, a in enumerate(cmd) if a == "--city-lat"]
    lngs = [i for i, a in enumerate(cmd) if a == "--city-lng"]
    if not lats and not lngs:
        return None
    assert len(lats) == 1 and len(lngs) == 1, cmd
    return cmd[lats[0] + 1], cmd[lngs[0] + 1]


def _body(resp):
    return json.loads(resp["body"])


# ── Fresh agent: the car's own location ──────────────────────────────────────

def test_a_fresh_run_starts_the_sidecar_at_the_vehicles_location(monkeypatch):
    ecs, _, locs, writes = _wire(monkeypatch, vehicle=_vehicle())
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 200, resp
    assert _city(_sidecar_command(ecs)) == ("45.49", "-122.66")
    assert locs.calls == [{"fleetId": FLEET, "locationId": LOCATION}]
    assert ("telemetry", VIN) in writes


def test_a_fresh_run_never_idles_at_the_new_york_default(monkeypatch):
    ecs, _, _, _ = _wire(monkeypatch, vehicle=_vehicle())
    assert sl._start(dict(RUN))["statusCode"] == 200
    assert _city(_sidecar_command(ecs)) not in (None, NEW_YORK)


def test_the_location_is_the_one_in_the_vehicles_own_fleet(monkeypatch):
    """Location ids repeat across fleets; the row's fleetId picks which one."""
    ecs, _, _, _ = _wire(monkeypatch, vehicle=_vehicle(), locations={
        ("demo-city-public", LOCATION): {"latitude": Decimal("30.27"), "longitude": Decimal("-97.74")},
        (FLEET, LOCATION): PORTLAND,
    })
    assert sl._start(dict(RUN))["statusCode"] == 200
    assert _city(_sidecar_command(ecs)) == ("45.49", "-122.66")


def test_the_trip_keeps_the_requested_city(monkeypatch):
    """Only the sidecar's idle position changes; the trip still drives the request's city.

    Since issues/2026-11-11-trip-end-two-position-writers/ a single-car fresh run's trip
    is a trip intent for the new agent's sidecar (no fwe-simulator task), so the city
    travels in the intent; the separate trip task keeps --city for the runs that still
    use it (a force option here).
    """
    ecs, _, _, writes = _wire(monkeypatch, vehicle=_vehicle())
    assert sl._start(dict(RUN))["statusCode"] == 200
    intents = [kw for kind, kw in writes if kind == "intent"]
    assert len(intents) == 1, writes
    assert intents[0]["config"]["city"] == "seattle"
    assert intents[0]["config"].get("cityLat") is None
    assert not [c for c in ecs.run_task.call_args_list
                if any(o.get("name") == "fwe-simulator"
                       for o in c.kwargs["overrides"]["containerOverrides"])]

    ecs, _, _, _ = _wire(monkeypatch, vehicle=_vehicle())
    assert sl._start(dict(RUN, force_brake_failure=True))["statusCode"] == 200
    sim = [c.kwargs for c in ecs.run_task.call_args_list
           if any(o.get("name") == "fwe-simulator"
                  for o in c.kwargs["overrides"]["containerOverrides"])]
    assert len(sim) == 1
    args = sim[0]["overrides"]["containerOverrides"][0]["command"]
    assert args[args.index("--city") + 1] == "seattle"
    assert "--city-lat" not in args


# ── Fresh agent, no location: refuse before any write ────────────────────────

@pytest.mark.parametrize("vehicle,locations,why", [
    (None, None, "no vehicle row"),
    (_vehicle(locationId=None), None, "no locationId (lastLatitude set)"),
    (_vehicle(fleetId=None), None, "no fleetId (lastLatitude set)"),
    (_vehicle(locationId=""), None, "empty locationId"),
    (_vehicle(), {}, "location row missing"),
    (_vehicle(), {(FLEET, LOCATION): {"latitude": Decimal("45.49")}}, "no longitude"),
    (_vehicle(), {(FLEET, LOCATION): {"latitude": Decimal("0"), "longitude": Decimal("0")}},
     "zero-zero"),
    (_vehicle(), {(FLEET, LOCATION): {"latitude": Decimal("145.49"), "longitude": Decimal("-122.66")}},
     "out of range"),
], ids=lambda v: v if isinstance(v, str) else "")
def test_no_location_refuses_before_any_write(monkeypatch, vehicle, locations, why):
    ecs, _, _, writes = _wire(monkeypatch, vehicle=vehicle, locations=locations)
    resp = sl._start(dict(RUN))
    body = _body(resp)
    assert resp["statusCode"] == 409, (why, resp)
    assert body["reason"] == "vehicle_location_unknown", body
    assert VEHICLE_ID in body["error"], body["error"]
    # A trip start accepts no coordinates, so the refusal doesn't offer them.
    assert "cityLat" not in body["error"], body["error"]
    assert writes == []
    ecs.run_task.assert_not_called()
    sl.SIM_TABLE.put_item.assert_not_called()


def test_no_location_refuses_before_the_bus_is_picked(monkeypatch):
    ecs, _, _, _ = _wire(monkeypatch, vehicle=_vehicle(locationId=None))
    picks = []
    monkeypatch.setattr(sl, "_pick_can_bus",
                        lambda replacing_task_arn=None: picks.append(1) or ("vcan3", None))
    assert sl._start(dict(RUN))["statusCode"] == 409
    assert picks == []


def _client_error(code, message="arn:aws:sts::111:assumed-role/r is not authorized"):
    return ClientError({"Error": {"Code": code, "Message": message}}, "GetItem")


@pytest.mark.parametrize("error,status,retryable", [
    (_client_error("AccessDeniedException"), 500, False),
    (_client_error("ResourceNotFoundException"), 500, False),
    (_client_error("ThrottlingException"), 503, True),
    (_client_error("InternalServerError"), 503, True),
    (ConnectionError("endpoint unreachable arn:aws:x"), 503, True),
], ids=["access-denied", "not-found", "throttled", "5xx", "no-connection"])
def test_an_unreadable_location_refuses_without_leaking_the_error(monkeypatch, error, status,
                                                                 retryable):
    ecs, _, _, writes = _wire(monkeypatch, vehicle=_vehicle(), locations_error=error)
    resp = sl._start(dict(RUN))
    body = _body(resp)
    assert resp["statusCode"] == status, resp
    assert body["reason"] == "vehicle_location_unreadable", body
    assert body.get("retryable", False) is retryable, body
    assert "arn:" not in resp["body"] and "assumed-role" not in resp["body"]
    assert writes == []
    ecs.run_task.assert_not_called()


def test_an_fwe_run_naming_no_vehicle_is_refused_before_any_write(monkeypatch):
    """`vehicles` as a count names no car, so no location: refused (before, the agent start
    raised NameError inside its try and the trip task ran with no agent; review c1)."""
    ecs, _, locs, writes = _wire(monkeypatch, vehicle=_vehicle())
    resp = sl._start({**RUN, "vehicles": 1})
    assert resp["statusCode"] == 409, resp
    assert _body(resp)["reason"] == "vehicle_location_unknown"
    assert "cityLat" not in _body(resp)["error"]
    assert locs.calls == [] and writes == []
    ecs.run_task.assert_not_called()
    sl.SIM_TABLE.put_item.assert_not_called()


# ── Paths that start no agent read no location ───────────────────────────────

def test_a_run_on_a_car_whose_agent_runs_reads_no_location(monkeypatch):
    """The trip goes to the running agent as an intent; its sidecar keeps its own position,
    so a car with no location is not refused."""
    ecs, _, locs, writes = _wire(monkeypatch, vehicle=_vehicle(locationId=None), running=AGENT)
    resp = sl._start(dict(RUN))
    assert resp["statusCode"] == 200, resp
    assert _body(resp)["task_arn"] == AGENT
    assert locs.calls == []
    assert [w[0] for w in writes if w[0] == "intent"] == ["intent"]
    ecs.run_task.assert_not_called()


def test_a_live_tier_drive_reads_no_location(monkeypatch):
    """A live-tier drive never starts its own agent (503), so it reads no location."""
    ecs, _, locs, _ = _wire(monkeypatch, vehicle=_vehicle(locationId=None))
    resp = sl._start(dict(RUN), live_tier={"plan_item": "2026-11-11#drive#x", "extra_args": []})
    assert resp["statusCode"] == 503, resp
    assert _body(resp)["reason"] == "live_tier_fwe_agent_not_running"
    assert locs.calls == []
    ecs.run_task.assert_not_called()


def test_an_mqtt_direct_run_reads_no_location(monkeypatch):
    """MQTT Direct runs a Fargate worker, no sidecar."""
    ecs, _, locs, _ = _wire(monkeypatch, vehicle=_vehicle(locationId=None))
    cleared = []
    # The fake vehicles table has no update_item; the edgePath clear is pinned by
    # test_agent_edge_path_marker.py, here we only record that it ran.
    monkeypatch.setattr(sl, "_clear_edge_path", lambda key, *, caller: cleared.append(key) or True)
    resp = sl._start({**RUN, "mode": "mqtt_direct"})
    assert resp["statusCode"] == 200, resp
    assert cleared != []
    assert locs.calls == []
    assert _agent_calls(ecs) == []


# ── The builder requires the coordinates ─────────────────────────────────────

def test_the_builder_puts_the_coordinates_on_the_sidecar_once():
    _, ecu = sl._build_fwe_container_overrides("V", "VIN", "vcan1", idle_coords=(45.49, -122.66))
    assert _city(ecu["command"]) == ("45.49", "-122.66")


def test_the_builder_has_no_default_coordinates():
    with pytest.raises(TypeError):
        sl._build_fwe_container_overrides("V", "VIN", "vcan1")


@pytest.mark.parametrize("coords", [
    None, (), (45.49,), (None, None), ("nan", -122.66), (95.0, -122.66), (0, 0), (True, True),
    "45.49,-122.66",
], ids=["none", "empty", "one", "nulls", "nan", "range", "zero-zero", "bools", "string"])
def test_the_builder_refuses_unusable_coordinates(coords):
    with pytest.raises(ValueError):
        sl._build_fwe_container_overrides("V", "VIN", "vcan1", idle_coords=coords)


def _module_tree():
    path = os.path.join(os.path.dirname(os.path.abspath(sl.__file__)), "simulation_lambda.py")
    with open(path) as f:
        return ast.parse(f.read())


def test_only_the_builder_names_the_vehicle_ecu_container():
    """Every agent start gets its sidecar from the builder, so none can skip the coordinates."""
    owners = []
    for fn in ast.walk(_module_tree()):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.Dict) and any(
                    isinstance(k, ast.Constant) and k.value == "name"
                    and isinstance(v, ast.Constant) and v.value == "vehicle-ecu"
                    for k, v in zip(node.keys, node.values)):
                owners.append(fn.name)
    assert owners == ["_build_fwe_container_overrides"], owners


def test_every_builder_call_passes_its_coordinates():
    calls = [n for n in ast.walk(_module_tree())
             if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_build_fwe_container_overrides"]
    assert len(calls) == 2, len(calls)  # _start's fresh-agent branch and _agent_start
    for c in calls:
        kw = {k.arg: k.value for k in c.keywords}
        assert "idle_coords" in kw, ast.dump(c)
        assert not (isinstance(kw["idle_coords"], ast.Constant) and kw["idle_coords"].value is None)
