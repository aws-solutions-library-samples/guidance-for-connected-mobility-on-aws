"""The return-to-service route and the simulated fleet operator share one gate.

Spec `2026-11-02-fi-ground-book-return` (AVX repo `.kiro/specs/`) D5: the HTTP route
`POST /groundings/{vehicleId}/return-to-service` and `sim_operator` both close groundings
through `index.return_to_service_core`. Architect, Group 2: a route that kept its own copy of the
gate would pass every route test, so this pins that the route goes through the core, and that a
person's return records `returnedByKind == "operator"` and the gate's own evidence.
"""
from __future__ import annotations

from unittest.mock import patch

from services.fleet_intelligence.tests.test_groundings import _NOW, _VIN, _clock_ctx, _fake_recall_cache
from services.fleet_intelligence.tests.test_groundings_fault_form import (
    _FAULT_CODE_A,
    _GT,
    _OPEN_FAULT_GROUNDING,
    _VT,
    _fake_vehicles_and_groundings,
    _fault_rts_event,
    _fresh_health_view,
    _import_handler,
    _table_se,
)


def _rts(monkeypatch, core_spy=None):
    import services.fleet_intelligence.health_source as hs

    handler = _import_handler()
    monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
    monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
    _clock_ctx(monkeypatch)
    monkeypatch.setattr(hs, "_utcnow", lambda: _NOW, raising=False)
    gfake, vfake = _fake_vehicles_and_groundings(existing_item=_OPEN_FAULT_GROUNDING)
    view = _fresh_health_view(repaired=True)
    real_core = handler.return_to_service_core
    calls = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return real_core(*args, **kwargs)

    with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)), \
         patch.object(handler, "return_to_service_core", core_spy or spy), \
         patch("services.fleet_intelligence.index._load_recall_cache",
               return_value=_fake_recall_cache(), create=True), \
         patch("services.fleet_intelligence.recall_source.blocking_recalls",
               return_value=[], create=True), \
         patch("services.fleet_intelligence.index._health_views",
               return_value=(view, None), create=True):
        resp = handler.handler(_fault_rts_event(), None)
    return resp, gfake, calls, view


def test_route_closes_through_the_core_as_an_operator(monkeypatch):
    resp, gfake, calls, _ = _rts(monkeypatch)
    assert resp["statusCode"] == 200, resp
    assert len(calls) == 1
    args, _kw = calls[0]
    row, sub, kind = args
    assert row["vin"] == _VIN and row["vehicleId"] and row["fleetId"]
    assert isinstance(sub, str) and sub and sub != "simulated-fleet-operator"
    assert kind == "operator"


def test_route_answers_from_the_core(monkeypatch):
    """A route with its own copy of the gate ignores the core's answer: this core refuses."""
    refused = {"statusCode": 409, "body": '{"reason": "fault_not_repaired"}'}
    resp, gfake, _calls, _ = _rts(monkeypatch, core_spy=lambda *a, **k: dict(refused))
    assert resp["statusCode"] == 409
    assert not gfake.update_item.called


def test_person_return_records_kind_and_the_gates_evidence(monkeypatch):
    resp, gfake, _calls, view = _rts(monkeypatch)
    assert resp["statusCode"] == 200, resp
    _, kw = gfake.update_item.call_args
    values = kw["ExpressionAttributeValues"]
    assert values[":kind"] == "operator"
    accepted = [r for r in view["items"] if r.get("vin") == _VIN and r.get("code") == _FAULT_CODE_A]
    assert accepted, "fixture: the view must hold the grounded code"
    evid = values[":evid"]["codes"][_FAULT_CODE_A]
    assert evid == {k: accepted[0][k] for k in ("repairRef", "repairedOn", "lastSeen")}
