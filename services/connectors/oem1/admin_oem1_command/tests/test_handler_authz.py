"""Authorization tests for POST /admin/oem1/command
(issues/2026-12-15-remote-command-authz-gaps/ gap 1).

Before the fix the handler read no claim: any signed-in token could command any VIN.
Every refusal here also asserts that Ford Pro was never called and no token was fetched,
so a test can't pass on a 403 produced after the command went out.

Mutants (run by ../../../../../issues/2026-12-15-remote-command-authz-gaps/mutants.py):
  M1a  _authorize_caller admits every token         -> the role-refusal tests fail
  M1b  _vin_in_fleets admits a car in no fleet      -> test_operator_fleetless_car_refused fails
  M1d  vin-index read stops at page 1               -> test_vin_on_two_rows_needs_every_row_in_fleet fails
  M1c  fleet check skipped for fleet-operator       -> the off-fleet / unknown-VIN tests fail
"""
import importlib.util
import json
import os
import sys
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ["VEHICLES_TABLE_NAME"] = "cms-test-storage-vehicles"
os.environ["FLEET_ENROLLMENT_TABLE_NAME"] = "cms-test-storage-fleet-enrollment"

_HERE = os.path.dirname(os.path.abspath(__file__))
_OEM1_DIR = os.path.abspath(os.path.join(_HERE, "..", ".."))
if _OEM1_DIR not in sys.path:
    sys.path.insert(0, _OEM1_DIR)


def _load_handler():
    spec = importlib.util.spec_from_file_location(
        "oem1_admin_command_handler_under_test", os.path.join(_HERE, "..", "handler.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


VIN_F1 = "1FTVW1EL0NWG00001"       # vehicle V-F1, enrolled in fleet F1
VIN_F2 = "1FTVW1EL0NWG00002"       # vehicle V-F2, enrolled in fleet F2
VIN_NOFLEET = "1FTVW1EL0NWG00003"  # vehicle V-NF, in the vehicles table, enrolled nowhere
VIN_UNKNOWN = "1FTVW1EL0NWG00009"  # no vehicles row
VIN_TWO_ROWS = "1FTVW1EL0NWG00004"  # two vehicle rows (migration): V-F1B in F1, V-NF2 in no fleet
VIN_TWO_ROWS_OK = "1FTVW1EL0NWG00005"  # two vehicle rows, both in F1

_VIN_TO_VEHICLE = {VIN_F1: ["V-F1"], VIN_F2: ["V-F2"], VIN_NOFLEET: ["V-NF"],
                   VIN_TWO_ROWS: ["V-F1B", "V-NF2"], VIN_TWO_ROWS_OK: ["V-F1", "V-F1C"]}
_VEHICLE_TO_FLEET = {"V-F1": "F1", "V-F2": "F2", "V-F1B": "F1", "V-F1C": "F1"}


class _FakeDdb:
    """Answers the two index queries the handler makes; optionally raises."""

    def __init__(self, raise_on=None):
        self.raise_on = raise_on
        self.calls = []

    def query(self, **kw):
        self.calls.append(kw)
        index = kw["IndexName"]
        if self.raise_on == index:
            raise RuntimeError("throttled")
        key = kw["ExpressionAttributeValues"][":v"]["S"]
        if index == "vin-index":
            assert kw["TableName"] == "cms-test-storage-vehicles"
            vids = _VIN_TO_VEHICLE.get(key, [])
            items = [{"vin": {"S": key}, "vehicleId": {"S": v}} for v in vids]
            # One row per page, so a reader that stops at page 1 sees only the first row.
            start = int((kw.get("ExclusiveStartKey") or {}).get("i", 0))
            out = {"Items": items[start:start + 1]}
            if start + 1 < len(items):
                out["LastEvaluatedKey"] = {"i": start + 1}
            return out
        if index == "vehicleId-index":
            assert kw["TableName"] == "cms-test-storage-fleet-enrollment"
            fid = _VEHICLE_TO_FLEET.get(key)
            return {"Items": [{"vehicleId": {"S": key}, "fleetId": {"S": fid}}] if fid else []}
        raise AssertionError(f"unexpected index {index}")


@pytest.fixture
def h(monkeypatch):
    mod = _load_handler()
    fake = _FakeDdb()
    monkeypatch.setattr(mod, "_get_ddb_client", lambda: fake)
    supplier = MagicMock()
    supplier.get_token.return_value = "tok"
    monkeypatch.setattr(mod, "_get_token_supplier", lambda: supplier)
    put = MagicMock()
    put.return_value.status_code = 200
    put.return_value.json.return_value = {"ok": True}
    monkeypatch.setattr(mod.requests, "put", put)
    mod._fake_ddb, mod._supplier, mod._put = fake, supplier, put
    return mod


def _event(vin=VIN_F1, command="UNLOCK", groups=None, fleet_ids=None, driver_id=None, dealer_ids=None):
    claims = {"sub": "u-1", "email": "u@example.com"}
    if groups is not None:
        claims["cognito:groups"] = groups
    if fleet_ids is not None:
        claims["custom:fleetIds"] = fleet_ids
    if driver_id is not None:
        claims["custom:driverId"] = driver_id
    if dealer_ids is not None:
        claims["custom:dealerIds"] = dealer_ids
    return {
        "body": json.dumps({"vin": vin, "command": command}),
        "requestContext": {"authorizer": {"claims": claims}},
    }


def _assert_refused_before_ford_pro(h, resp, status=403):
    assert resp["statusCode"] == status, resp
    h._put.assert_not_called()
    h._supplier.get_token.assert_not_called()


# ── Roles that may not call the route at all ────────────────────────────────

@pytest.mark.parametrize("label,kwargs", [
    ("groupless", {}),
    ("driver-self", {"driver_id": "DRV-1"}),
    ("fleet-viewer", {"groups": "fleet-viewer", "fleet_ids": "F1"}),
    ("fleet-guest", {"groups": "fleet-guest", "fleet_ids": "F1"}),
    ("dms-technician", {"groups": "dms-technician", "dealer_ids": "D1"}),
    ("empty groups claim", {"groups": "", "fleet_ids": "F1"}),
])
@pytest.mark.parametrize("command", ["UNLOCK", "START", "LOCK", "STOP"])
def test_non_operator_roles_refused(h, label, kwargs, command):
    resp = h.lambda_handler(_event(command=command, **kwargs), None)
    _assert_refused_before_ford_pro(h, resp)
    assert h._fake_ddb.calls == [], f"{label}: refused before any lookup"


def test_no_authorizer_context_refused(h):
    resp = h.lambda_handler({"body": json.dumps({"vin": VIN_F1, "command": "UNLOCK"})}, None)
    _assert_refused_before_ford_pro(h, resp)


def test_operator_without_fleet_claim_refused(h):
    for fleet_ids in (None, "", " , "):
        resp = h.lambda_handler(_event(groups="fleet-operator", fleet_ids=fleet_ids), None)
        _assert_refused_before_ford_pro(h, resp)
        assert "custom:fleetIds" in json.loads(resp["body"])["error"]


# ── fleet-operator fleet scope ──────────────────────────────────────────────

def test_operator_in_fleet_allowed(h):
    resp = h.lambda_handler(_event(vin=VIN_F1, groups="fleet-operator", fleet_ids="F1"), None)
    assert resp["statusCode"] == 200, resp
    h._put.assert_called_once()
    assert h._put.call_args.kwargs["json"]["vins"] == [VIN_F1]


def test_operator_off_fleet_refused(h):
    resp = h.lambda_handler(_event(vin=VIN_F2, groups="fleet-operator", fleet_ids="F1"), None)
    _assert_refused_before_ford_pro(h, resp)


def test_operator_fleetless_car_refused(h):
    resp = h.lambda_handler(_event(vin=VIN_NOFLEET, groups="fleet-operator", fleet_ids="F1"), None)
    _assert_refused_before_ford_pro(h, resp)


def test_operator_unknown_vin_refused_same_message(h):
    unknown = h.lambda_handler(_event(vin=VIN_UNKNOWN, groups="fleet-operator", fleet_ids="F1"), None)
    off = h.lambda_handler(_event(vin=VIN_F2, groups="fleet-operator", fleet_ids="F1"), None)
    _assert_refused_before_ford_pro(h, unknown)
    assert json.loads(unknown["body"]) == json.loads(off["body"]), "no VIN-existence oracle"


@pytest.mark.parametrize("index", ["vin-index", "vehicleId-index"])
def test_operator_lookup_error_refused(h, index):
    h._fake_ddb.raise_on = index
    resp = h.lambda_handler(_event(vin=VIN_F1, groups="fleet-operator", fleet_ids="F1"), None)
    _assert_refused_before_ford_pro(h, resp)


def test_vin_on_two_rows_needs_every_row_in_fleet(h):
    """Second row's vehicle is in no fleet: refused, even though the first row is in F1."""
    resp = h.lambda_handler(_event(vin=VIN_TWO_ROWS, groups="fleet-operator", fleet_ids="F1"), None)
    _assert_refused_before_ford_pro(h, resp)


def test_vin_on_two_rows_both_in_fleet_allowed(h):
    resp = h.lambda_handler(_event(vin=VIN_TWO_ROWS_OK, groups="fleet-operator", fleet_ids="F1"), None)
    assert resp["statusCode"] == 200, resp


def test_viewer_plus_operator_is_operator(h):
    """fleet-operator in the groups wins; scope still applies."""
    ok = h.lambda_handler(_event(vin=VIN_F1, groups="fleet-viewer,fleet-operator", fleet_ids="F1"), None)
    assert ok["statusCode"] == 200


# ── platform-admin ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("groups", ["platform-admin", "[platform-admin]", "fleet-viewer,platform-admin"])
def test_platform_admin_any_vin(h, groups):
    resp = h.lambda_handler(_event(vin=VIN_NOFLEET, groups=groups), None)
    assert resp["statusCode"] == 200, resp
    assert h._fake_ddb.calls == [], "admin is unscoped: no fleet lookup"


def test_bad_body_still_400_for_admin(h):
    resp = h.lambda_handler(_event(command="HONK", groups="platform-admin"), None)
    _assert_refused_before_ford_pro(h, resp, status=400)
