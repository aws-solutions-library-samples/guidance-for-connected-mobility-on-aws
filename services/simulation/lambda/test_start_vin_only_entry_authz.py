"""`POST /start` authorizes the key `_start` uses for every entry, and `_record_edge_path`
never creates a vehicle row.

Group 3 security review cycle 1, Warning 1 + last Suggestion (spec
2026-12-10-one-cloud-connection-per-car); issue
issues/2026-12-11-sim-start-vin-only-entry-skips-fleet-check/.

`_start` keys a dict entry on `vehicleId`, else `vin`. The fleet check used to read only
`vehicleId` and drop the Nones, so a vin-only entry for another fleet's car rode along
with one in-fleet entry.

Run from the worktree root:
    python -m pytest services/simulation/lambda/test_start_vin_only_entry_authz.py -q
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

import test_cert_delivery as tcd

sl = tcd.sl

PATH = "/api/simulation/start"
OWN = "MRDN-OWN-0001"
OTHER = "MRDN-OTHER-0002"
FLEET_TO = {OWN: "fleet-f1", OTHER: "fleet-f2"}


def _event(body, groups="fleet-operator", fleet_ids="fleet-f1"):
    claims = {"email": "op@test.com", "cognito:groups": groups, "custom:fleetIds": fleet_ids}
    return {"httpMethod": "POST", "path": PATH, "pathParameters": {},
            "requestContext": {"authorizer": {"claims": claims}},
            "body": json.dumps(body), "queryStringParameters": None, "headers": {}}


@pytest.fixture
def world(monkeypatch):
    """Fleet lookup faked; `_start`, ECS and the vehicles table record what reaches them."""
    monkeypatch.setattr(sl, "resolve_vins_to_fleets",
                        lambda ids, *a, **k: {v: FLEET_TO[v] for v in ids if v in FLEET_TO})
    started = []
    monkeypatch.setattr(sl, "_start",
                        lambda config, **kw: (started.append(config), sl._resp(200, {}))[1])
    ecs = MagicMock()
    monkeypatch.setattr(sl, "ecs", ecs)
    table = MagicMock()
    monkeypatch.setattr(sl.ddb, "Table", lambda name: table)
    return {"started": started, "ecs": ecs, "table": table}


def _nothing_ran(world):
    assert world["started"] == []
    assert world["ecs"].run_task.call_count == 0
    assert world["table"].update_item.call_count == 0


# ── MUST 1: the fleet check covers the key _start uses ───────────────────────

def test_vin_only_entry_for_other_fleet_is_refused(world):
    """The reviewer's probe body. Mutant: revert to `v.get("vehicleId")` → admitted."""
    resp = sl._handle(_event({"vehicles": [{"vin": OTHER}, {"vehicleId": OWN}]}))
    assert resp["statusCode"] == 403, resp
    assert OTHER in resp["body"]
    _nothing_ran(world)


def test_vin_only_entry_for_own_fleet_is_allowed(world):
    resp = sl._handle(_event({"vehicles": [{"vin": OWN}]}))
    assert resp["statusCode"] == 200, resp
    assert world["started"] == [{"vehicles": [{"vin": OWN}]}]


def test_empty_vehicle_id_falls_back_to_vin_for_the_check(world):
    """`_start` uses `vehicleId or vin`; an empty vehicleId must not hide the vin."""
    resp = sl._handle(_event({"vehicles": [{"vehicleId": "", "vin": OTHER}, {"vehicleId": OWN}]}))
    assert resp["statusCode"] == 403, resp
    _nothing_ran(world)


@pytest.mark.parametrize("entry", [{}, {"vehicleId": None}, {"vin": ""}, {"vehicleId": 7},
                                   {"fuelType": "EV"}, 7, None, ["x"]])
def test_entry_without_a_usable_key_is_400(world, entry):
    """An entry with no key used to be dropped and the rest admitted."""
    resp = sl._handle(_event({"vehicles": [entry, {"vehicleId": OWN}]}))
    assert resp["statusCode"] == 400, resp
    _nothing_ran(world)


def test_string_entries_are_checked_as_keys(world):
    resp = sl._handle(_event({"vehicles": [OWN, OTHER]}))
    assert resp["statusCode"] == 403, resp
    _nothing_ran(world)


def test_platform_admin_unchanged(world):
    body = {"vehicles": [{"vin": OTHER}, {}, {"vehicleId": OWN}]}
    resp = sl._handle(_event(body, groups="platform-admin", fleet_ids=""))
    assert resp["statusCode"] == 200, resp
    assert world["started"] == [body]


@pytest.mark.parametrize("entry,key", [
    ({"vehicleId": OWN, "vin": OTHER}, OWN),
    ({"vin": OTHER}, OTHER),
    ({"vehicleId": "", "vin": OTHER}, OTHER),
    (OWN, OWN),
    ({}, None), ({"vehicleId": 7}, None), (7, None), ("", None),
])
def test_authz_key_matches_start_key(entry, key):
    assert sl._start_entry_authz_key(entry) == key


# ── MUST 2: _record_edge_path never creates a row ────────────────────────────

class _FakeTable:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def update_item(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException",
                                         "Message": "The conditional request failed"}},
                              "UpdateItem")
        return {}


@pytest.mark.parametrize("edge_value,expression", [
    ("fwe-only", "SET edgePath = :v"), (None, "REMOVE edgePath")])
def test_record_edge_path_is_conditional_on_the_row(monkeypatch, edge_value, expression):
    """Mutant: drop the condition → the kwargs set differs."""
    table = _FakeTable()
    monkeypatch.setattr(sl.ddb, "Table", lambda name: table)
    monkeypatch.setattr(sl, "_task_def_edge_path", lambda arn: edge_value)
    sl._record_edge_path(OWN, "arn:td")
    assert len(table.calls) == 1
    kw = table.calls[0]
    assert set(kw) >= {"Key", "UpdateExpression", "ConditionExpression"}
    assert {kw["UpdateExpression"], kw["ConditionExpression"]} == {
        expression, "attribute_exists(vehicleId)"}
    assert kw["Key"] == {"vehicleId": OWN}


@pytest.mark.parametrize("edge_value", ["fwe-only", None])
def test_record_edge_path_missing_row_is_logged_not_raised(monkeypatch, capsys, edge_value):
    table = _FakeTable(fail=True)
    monkeypatch.setattr(sl.ddb, "Table", lambda name: table)
    monkeypatch.setattr(sl, "_task_def_edge_path", lambda arn: edge_value)
    assert sl._record_edge_path(OTHER, "arn:td") is None
    assert len(table.calls) == 1
    assert f"no vehicle row for {OTHER!r}" in capsys.readouterr().out
