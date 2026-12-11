"""Security review cycle 1 (Group 6, area B1) fixes.

W1: a blank ``?fleetId=`` on ``/vehicles/{vin}/{recalls,coverage}`` answered 400 for an
enrolled VIN and 403 for an unknown one, so a caller with no standing on the vehicle's
fleet could tell which VINs exist. The format check now runs before any registry read:
the answer is the same for both, and the registry is never queried.

W2: on a VIN-only lookup, ``resolve_vehicle`` took the ``vin-index`` hit's vehicleId and
authorised on that base row's fleet without checking the row still holds the VIN.
``vin-index`` is eventually consistent, so after a VIN reassignment a stale hit could
authorise on another vehicle's fleet and answer for the requested VIN. A base row whose
``vin`` differs from the requested VIN is now refused with the generic 403.

Every refusal has a must-succeed control leg first.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

import services.fleet_intelligence.recall_source as rs
from services.fleet_intelligence import lifecycle_cache as _lc
from services.fleet_intelligence.tests.test_groundings import (
    _FLEET_ID,
    _VIN,
    _VEHICLE_ID,
    _CAMPAIGN_ID,
    _FINDING_ID,
    _ACTION_ID,
    _OPERATOR_CLAIMS,
    _OPERATOR_OTHER_FLEET_CLAIMS,
    _NOW,
    _event,
    _import_handler,
    _make_table_side_effect,
    _fake_groundings_table,
    _get_item_by_key,
    _clock_ctx,
)
from services.fleet_intelligence.tests.test_recall_routes import (
    _rc,
    _wc,
    _set_tables,
    _empty_groundings,
)

_OTHER_VIN = "MRDNAZ2024009999"
_ROUTES = ["/api/v1/fleet-intelligence/vehicles/{vin}/recalls",
           "/api/v1/fleet-intelligence/vehicles/{vin}/coverage"]


def _vehicles(index_hit: bool = True, base_vin: str = _VIN, fleet_id: str = _FLEET_ID) -> MagicMock:
    """vin-index (KEYS_ONLY) answers only for _VIN; the base row holds ``base_vin``."""
    t = MagicMock()

    def _query(**kw):
        cond = kw["KeyConditionExpression"]
        asked = cond.get_expression()["values"][1]
        if index_hit and asked == _VIN:
            return {"Items": [{"vehicleId": _VEHICLE_ID, "vin": _VIN}]}
        return {"Items": []}

    t.query.side_effect = _query
    t.get_item.side_effect = _get_item_by_key(
        {"vehicleId": _VEHICLE_ID, "vin": base_vin, "fleetId": fleet_id})
    return t


def _slice(kind, *, fleet_id=None, vin=None, s3_client=None):
    return _wc() if kind == _lc.KIND_WARRANTY else _rc()


def _get(path: str, vin: str, qs: dict, claims: dict, vehicles: MagicMock, monkeypatch):
    monkeypatch.setattr(rs, "_utcnow", lambda: _NOW)
    _set_tables(monkeypatch)
    handler = _import_handler()
    ev = _event("GET", path, claims=claims, path_params={"vin": vin})
    ev["queryStringParameters"] = qs
    slice_fn = MagicMock(side_effect=_slice)
    with patch.object(handler, "_recall_slice", slice_fn), \
         patch.object(handler, "_table",
                      side_effect=_make_table_side_effect(_empty_groundings(), vehicles)), \
         patch("services.fleet_intelligence.groundings.open_groundings_for_vehicle",
               return_value=[]):
        r = handler.handler(ev)
    return r["statusCode"], json.loads(r["body"]), slice_fn


# ---------------------------------------------------------------------------
# W1: no VIN-existence oracle through a blank fleetId
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", _ROUTES, ids=["recalls", "coverage"])
@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
def test_blank_fleet_id_answers_the_same_for_known_and_unknown_vins(path, blank, monkeypatch):
    # Control: the vehicle's own operator reads it with a matching fleetId.
    status, body, _ = _get(path, _VIN, {"fleetId": _FLEET_ID}, _OPERATOR_CLAIMS,
                           _vehicles(), monkeypatch)
    assert status == 200, body

    known_veh, unknown_veh = _vehicles(), _vehicles(index_hit=False)
    known = _get(path, _VIN, {"fleetId": blank}, _OPERATOR_OTHER_FLEET_CLAIMS,
                 known_veh, monkeypatch)
    unknown = _get(path, _OTHER_VIN, {"fleetId": blank}, _OPERATOR_OTHER_FLEET_CLAIMS,
                   unknown_veh, monkeypatch)
    assert known[:2] == unknown[:2], f"enrolled {known[:2]} vs unknown {unknown[:2]}"
    assert known[0] == 400
    known_veh.query.assert_not_called()
    known_veh.get_item.assert_not_called()


# ---------------------------------------------------------------------------
# W2: a stale vin-index hit can't authorise on another vehicle's fleet
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", _ROUTES, ids=["recalls", "coverage"])
def test_get_refuses_when_base_row_no_longer_holds_the_vin(path, monkeypatch):
    status, body, _ = _get(path, _VIN, {}, _OPERATOR_CLAIMS, _vehicles(), monkeypatch)
    assert status == 200, body                                            # control
    status, body, slice_fn = _get(path, _VIN, {}, _OPERATOR_CLAIMS,
                                  _vehicles(base_vin=_OTHER_VIN), monkeypatch)
    assert status == 403, f"stale vin-index hit must be refused, got {status}: {body}"
    assert body == {"error": "Not authorized for the requested fleet scope"}
    slice_fn.assert_not_called()


def test_post_grounding_refuses_when_base_row_no_longer_holds_the_vin(monkeypatch):
    handler = _import_handler()
    _clock_ctx(monkeypatch)
    _set_tables(monkeypatch)

    def _post(vehicles):
        gt = _fake_groundings_table()
        ev = _event("POST", "/api/v1/fleet-intelligence/groundings",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["body"] = json.dumps({"vin": _VIN, "campaignId": _CAMPAIGN_ID,
                                 "findingId": _FINDING_ID, "actionId": _ACTION_ID})
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(gt, vehicles)):
            return handler.handler(ev), gt

    ok, _ = _post(_vehicles())
    assert ok["statusCode"] == 201, ok                                    # control
    resp, gt = _post(_vehicles(base_vin=_OTHER_VIN))
    assert resp["statusCode"] == 403, resp
    assert json.loads(resp["body"]) == {"error": "Not authorized for the requested fleet scope"}
    gt.put_item.assert_not_called()
