"""A `vin` sent next to an authorized `vehicleId` must be that car's VIN.

Issue issues/2026-12-11-sim-start-vin-only-entry-skips-fleet-check/ (the "related, not fixed
here" part, backlog row `Sim start vin field authz`). `/start` and `/agent/start` authorize
the `vehicleId`, but `_start` / `_agent_start` then use the separate `vin` field for the
running-agent lookup (and its stop_task), campaign coverage and the simulator config. A
fleet-scoped caller could pair its own vehicleId with another fleet's VIN.

Run from the worktree root:
    python -m pytest services/simulation/lambda/test_start_vin_field_authz.py -q
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

import test_cert_delivery as tcd

sl = tcd.sl

OWN, OWN_VIN = "veh-own-0001", "MRDNOWNVIN000001"
OTHER, OTHER_VIN = "veh-other-0002", "MRDNOTHERVIN0002"
NOVIN = "veh-novin-0003"  # in fleet f1, registry row has no vin
FLEET_TO = {OWN: "fleet-f1", NOVIN: "fleet-f1", OTHER: "fleet-f2"}
REGISTRY = {OWN: {"vehicleId": OWN, "vin": OWN_VIN}, NOVIN: {"vehicleId": NOVIN},
            OTHER: {"vehicleId": OTHER, "vin": OTHER_VIN}}
DRIVERS = {"drv-own": {"driverId": "drv-own", "fleetId": "fleet-f1"},
           "drv-other": {"driverId": "drv-other", "fleetId": "fleet-f2"},
           "drv-nofleet": {"driverId": "drv-nofleet"}}


class _Vehicles:
    def __init__(self, fail=False):
        self.fail = fail

    def get_item(self, Key, **_kw):
        if self.fail:
            raise RuntimeError("throttled")
        row = DRIVERS.get(Key["driverId"]) if "driverId" in Key else REGISTRY.get(Key["vehicleId"])
        return {"Item": dict(row)} if row else {}


def _event(path, body, groups="fleet-operator", fleet_ids="fleet-f1"):
    claims = {"email": "op@test.com", "cognito:groups": groups, "custom:fleetIds": fleet_ids}
    return {"httpMethod": "POST", "path": path, "pathParameters": {},
            "requestContext": {"authorizer": {"claims": claims}},
            "body": json.dumps(body), "queryStringParameters": None, "headers": {}}


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(sl, "resolve_vins_to_fleets",
                        lambda ids, *a, **k: {v: FLEET_TO[v] for v in ids if v in FLEET_TO})
    ran = []
    monkeypatch.setattr(sl, "_start", lambda config, **kw: (ran.append(("start", config)), sl._resp(200, {}))[1])
    monkeypatch.setattr(sl, "_agent_start",
                        lambda config, **kw: (ran.append(("agent", config)), sl._resp(200, {}))[1])
    monkeypatch.setattr(sl, "_vehicle_is_onboard", lambda vid: True)
    ecs = MagicMock()
    monkeypatch.setattr(sl, "ecs", ecs)
    vehicles = _Vehicles()
    monkeypatch.setattr(sl.ddb, "Table", lambda name: vehicles)
    return {"ran": ran, "ecs": ecs, "vehicles": vehicles}


def _nothing_ran(world):
    assert world["ran"] == []
    assert world["ecs"].run_task.call_count == 0
    assert world["ecs"].stop_task.call_count == 0


START = "/api/simulation/start"
AGENT = "/api/simulation/agent/start"


# ── the probe: own vehicleId + another fleet's VIN ───────────────────────────

def test_start_own_vehicle_id_with_other_fleets_vin_is_refused(world):
    """Mutant: drop the /start loop → 200 and _start runs with OTHER_VIN."""
    resp = sl._handle(_event(START, {"vehicles": [{"vehicleId": OWN, "vin": OTHER_VIN}]}))
    assert resp["statusCode"] == 403, resp
    _nothing_ran(world)


def test_start_checks_every_entry_not_just_the_first(world):
    """MQTT Direct passes every entry's vin to the simulator."""
    body = {"vehicles": [{"vehicleId": OWN, "vin": OWN_VIN}, {"vehicleId": NOVIN, "vin": OTHER_VIN}]}
    resp = sl._handle(_event(START, body))
    assert resp["statusCode"] == 403, resp
    _nothing_ran(world)


def test_agent_start_own_vehicle_id_with_other_fleets_vin_is_refused(world):
    """Mutant: drop the /agent/start call → 200 and _agent_start stops OTHER_VIN's agent."""
    resp = sl._handle(_event(AGENT, {"vehicleId": OWN, "vin": OTHER_VIN}))
    assert resp["statusCode"] == 403, resp
    _nothing_ran(world)


# ── what the UI sends still works ────────────────────────────────────────────

@pytest.mark.parametrize("entry", [
    {"vehicleId": OWN, "vin": OWN_VIN},     # FleetSimulationPanel shape
    {"vehicleId": OWN},                     # no vin
    {"vehicleId": OWN, "vin": ""},          # empty vin: _start falls back to the vehicleId
    {"vehicleId": NOVIN, "vin": NOVIN},     # row has no vin: the vehicleId is the VIN
    {"vin": OWN},                           # vin-only: authorized as the key itself
])
def test_start_matching_or_absent_vin_is_admitted(world, entry):
    resp = sl._handle(_event(START, {"vehicles": [entry]}))
    assert resp["statusCode"] == 200, resp
    assert world["ran"] == [("start", {"vehicles": [entry]})]


def test_start_bare_string_entries_unchanged(world):
    resp = sl._handle(_event(START, {"vehicles": [OWN]}))
    assert resp["statusCode"] == 200, resp


def test_agent_start_matching_vin_is_admitted(world):
    resp = sl._handle(_event(AGENT, {"vehicleId": OWN, "vin": OWN_VIN}))
    assert resp["statusCode"] == 200, resp
    assert world["ran"] == [("agent", {"vehicleId": OWN, "vin": OWN_VIN})]


# ── fail closed ──────────────────────────────────────────────────────────────

def test_row_without_vin_refuses_any_vin_but_the_vehicle_id(world):
    resp = sl._handle(_event(START, {"vehicles": [{"vehicleId": NOVIN, "vin": OTHER_VIN}]}))
    assert resp["statusCode"] == 403, resp
    _nothing_ran(world)


def test_registry_read_failure_refuses_a_vin_that_differs_from_the_vehicle_id(world):
    """Mutant: treat a failed read as "no check" → admitted."""
    world["vehicles"].fail = True
    resp = sl._handle(_event(AGENT, {"vehicleId": OWN, "vin": OTHER_VIN}))
    assert resp["statusCode"] == 403, resp
    _nothing_ran(world)


@pytest.mark.parametrize("bad_vin", [7, ["x"], {"v": 1}])
def test_non_string_vin_is_400(world, bad_vin):
    resp = sl._handle(_event(START, {"vehicles": [{"vehicleId": OWN, "vin": bad_vin}]}))
    assert resp["statusCode"] == 400, resp
    _nothing_ran(world)


def test_vin_comparison_is_exact(world):
    """Case or whitespace variants are other strings: the gate compares exactly (the running-agent
    lookup matches VEHICLE_NAME by prefix, so the gate must not be looser than equality)."""
    for vin in (OWN_VIN.lower(), f" {OWN_VIN}", f"{OWN_VIN} "):
        resp = sl._handle(_event(AGENT, {"vehicleId": OWN, "vin": vin}))
        assert resp["statusCode"] == 403, (vin, resp)
    _nothing_ran(world)


# ── callers the check does not apply to ──────────────────────────────────────

def test_platform_admin_unchanged(world):
    body = {"vehicles": [{"vehicleId": OWN, "vin": OTHER_VIN}]}
    resp = sl._handle(_event(START, body, groups="platform-admin", fleet_ids=""))
    assert resp["statusCode"] == 200, resp


def test_other_fleet_vehicle_id_still_refused_by_the_fleet_check(world):
    resp = sl._handle(_event(START, {"vehicles": [{"vehicleId": OTHER, "vin": OTHER_VIN}]}))
    assert resp["statusCode"] == 403, resp
    _nothing_ran(world)


# ── an admitted empty or null vin never reaches another car's agent (review p225 cycle 1 W1, W2) ──

class _Stop(Exception):
    pass


@pytest.mark.parametrize("vin", ["", None])
def test_real_start_fwe_looks_up_the_vehicle_id_when_vin_is_empty(monkeypatch, vin):
    """Runs the real _start FWE path up to the running-agent lookup.

    Mutant: `v.get("vin", v.get("vehicleId", ...))` → the lookup key is "" (or None), and with ""
    every running agent's VEHICLE_NAME matches.
    """
    seen = []
    table = MagicMock()
    table.get_item.return_value = {"Item": {"vehicleId": OWN, "fleetId": "fleet-f1"}}
    monkeypatch.setattr(sl.ddb, "Table", lambda name: table)
    monkeypatch.setattr(sl, "_get_cert_launch_override", lambda vid, tbl: {"cert_init_override": {}, "vin": None})
    import _lib.campaign_coverage as cc
    monkeypatch.setattr(cc, "covers_vin", lambda **kw: True)
    monkeypatch.setattr(sl, "iot", MagicMock())

    def lookup(v, **kw):
        seen.append(v)
        raise _Stop()

    monkeypatch.setattr(sl, "_check_running_tasks", lookup)
    caller = {"is_admin": False, "is_operator": True, "is_viewer": False,
              "user_groups": ["fleet-operator"], "user_fleet_ids": ["fleet-f1"]}
    with pytest.raises(_Stop):
        sl._start({"mode": "fwe", "vehicles": [{"vehicleId": OWN, "vin": vin}]}, caller=caller)
    assert seen == [OWN]


@pytest.mark.parametrize("vin", ["", None, 7])
def test_running_agent_lookup_matches_nothing_for_an_empty_or_non_string_vin(monkeypatch, vin):
    """Mutant: drop the guard → "" matches the other fleet's agent (prefix match)."""
    ecs = MagicMock()
    ecs.list_tasks.return_value = {"taskArns": ["arn:task/other"]}
    ecs.describe_tasks.return_value = {"tasks": [{
        "taskArn": "arn:task/other", "taskDefinitionArn": "arn:td/cms-staging-fwe-agent:9",
        "lastStatus": "RUNNING",
        "overrides": {"containerOverrides": [{"environment": [{"name": "VEHICLE_NAME", "value": OTHER_VIN}]}]},
    }]}
    monkeypatch.setattr(sl, "ecs", ecs)
    assert sl._check_running_tasks(vin) is None
    assert sl._check_running_tasks(OTHER_VIN) == "arn:task/other"


# ── request fields that are internal or another fleet's (security review p225 cycle 1 W1, W2) ──

@pytest.mark.parametrize("path,body", [
    (START, {"vehicles": [{"vehicleId": OWN, "vin": OWN_VIN}], "_agent_task_arn": "arn:task/other", "_vin": OTHER_VIN}),
    (AGENT, {"vehicleId": OWN, "vin": OWN_VIN, "_agent_task_arn": "arn:task/other", "_vin": OTHER_VIN}),
])
@pytest.mark.parametrize("groups,fleet_ids", [("fleet-operator", "fleet-f1"), ("platform-admin", "")])
def test_underscore_keys_never_reach_start(world, path, body, groups, fleet_ids):
    """_start persisted a body `_agent_task_arn` as the sim row's agentTaskArn, which /stop then
    stopped. Mutant: drop _strip_internal_keys at either route → the key reaches _start/_agent_start."""
    resp = sl._handle(_event(path, body, groups=groups, fleet_ids=fleet_ids))
    assert resp["statusCode"] == 200, resp
    [(_, config)] = world["ran"]
    assert not [k for k in config if k.startswith("_")], config
    assert {k: v for k, v in body.items() if not k.startswith("_")} == config


@pytest.mark.parametrize("path,body", [
    (START, {"vehicles": [{"vehicleId": OWN, "vin": OWN_VIN}], "driver_id": "drv-other"}),
    (AGENT, {"vehicleId": OWN, "vin": OWN_VIN, "driver_id": "drv-other"}),
    (START, {"vehicles": [{"vehicleId": OWN, "vin": OWN_VIN}], "driver_id": "drv-nofleet"}),
    (START, {"vehicles": [{"vehicleId": OWN, "vin": OWN_VIN}], "driver_id": "drv-missing"}),
])
def test_another_fleets_or_unknown_driver_is_refused(world, path, body):
    """Mutant: drop _driver_fleet_refusal at a route → 200 with another fleet's driver."""
    resp = sl._handle(_event(path, body))
    assert resp["statusCode"] == 403, resp
    _nothing_ran(world)


@pytest.mark.parametrize("driver_id", ["drv-own", None, "", "None", "none"])
@pytest.mark.parametrize("path", [START, AGENT])
def test_own_fleets_driver_or_no_driver_is_admitted(world, path, driver_id):
    body = ({"vehicles": [{"vehicleId": OWN, "vin": OWN_VIN}]} if path == START
            else {"vehicleId": OWN, "vin": OWN_VIN})
    if driver_id is not None:
        body["driver_id"] = driver_id
    resp = sl._handle(_event(path, body))
    assert resp["statusCode"] == 200, resp


@pytest.mark.parametrize("bad", [7, ["drv-own"], {"d": 1}])
def test_non_string_driver_id_is_400(world, bad):
    resp = sl._handle(_event(START, {"vehicles": [{"vehicleId": OWN, "vin": OWN_VIN}], "driver_id": bad}))
    assert resp["statusCode"] == 400, resp
    _nothing_ran(world)


def test_driver_read_failure_fails_closed(world, monkeypatch):
    """Mutant: treat a failed driver read as "no check" → admitted."""
    real = world["vehicles"].get_item

    def get_item(Key, **kw):
        if "driverId" in Key:
            raise RuntimeError("throttled")
        return real(Key, **kw)

    monkeypatch.setattr(world["vehicles"], "get_item", get_item)
    resp = sl._handle(_event(AGENT, {"vehicleId": OWN, "vin": OWN_VIN, "driver_id": "drv-own"}))
    assert resp["statusCode"] == 503, resp
    _nothing_ran(world)


def test_admin_may_name_any_driver(world):
    body = {"vehicles": [{"vehicleId": OWN, "vin": OWN_VIN}], "driver_id": "drv-other"}
    resp = sl._handle(_event(START, body, groups="platform-admin", fleet_ids=""))
    assert resp["statusCode"] == 200, resp
