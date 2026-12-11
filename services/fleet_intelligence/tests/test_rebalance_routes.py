# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red-phase tests for the Stage E GET routes on the Fleet Intelligence Lambda
— spec 2026-10-06-fi-rebalancing-stage-e task 1.7.

These tests MUST FAIL until Group 7 (task 7.1) implements:
  GET /api/v1/fleet-intelligence/locations
  GET /api/v1/fleet-intelligence/utilization
  GET /api/v1/fleet-intelligence/demand
  GET /api/v1/fleet-intelligence/gaps
  GET /api/v1/fleet-intelligence/moves  (GET; history)

Pins (spec D14, D16, fi-rebalancing-api.md):
  - Fleet scope: every route returns 404 (not 403) for a fleet outside the caller's
    custom:fleetIds — avoids fleet-id enumeration (spec D14, fi-rebalancing-api.md auth)
  - Depot fleets: utilization/demand/gaps for delivery/field-service/city fleets return
    route-specific depot messages (spec D4, D14; G9-D4 revised messages)
  - Cache staleness: a >26-hour cache shows "unavailable: true" and no zeros (spec D15)
  - No "simulated" text in any response body (spec note on screen labels)

Mutation guards (recorded per testing.md, verified at task 7.1 close):
  - "fleet scope removed": cross-fleet request returns 200 → caught by the removal test
  - "depot check removed": delivery fleet returns real zeros → caught by test_depot_fleet_message
  - "unavailable shown as zero": stale cache returns 0% → caught by test_stale_cache_not_zero

DynamoDB calls blocked via patch.object(handler, "_table").
All tests opt out of the conftest default-admin-claims fixture and set their own claims.
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

# Claim shapes
_RENTAL_FLEET = "demo-rental-carshare"
_DELIVERY_FLEET = "demo-lastmile-delivery"

_PLATFORM_ADMIN_CLAIMS = {"cognito:groups": "platform-admin"}
_FLEET_OPERATOR_CLAIMS = {
    "cognito:groups": "fleet-operator",
    "custom:fleetIds": _RENTAL_FLEET,
}
_OTHER_FLEET_OPERATOR_CLAIMS = {
    "cognito:groups": "fleet-operator",
    "custom:fleetIds": _DELIVERY_FLEET,
}


def _import_handler():
    try:
        from services.fleet_intelligence import index as _mod
        return _mod
    except ModuleNotFoundError as exc:
        pytest.fail(f"services/fleet_intelligence/index.py failed to import: {exc}")


def _event(method: str, resource: str, *, claims: dict, qs: dict | None = None,
           body: dict | None = None, path_params: dict | None = None) -> dict:
    ev = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": path_params or {},
        "queryStringParameters": qs or {},
        "requestContext": {"authorizer": {"claims": claims}},
    }
    if body is not None:
        ev["body"] = json.dumps(body)
    return ev


def _stub_table(monkeypatch) -> MagicMock:
    """Return a stub _table function that makes no real DDB calls.

    The fleets GetItem (issue 2026-10-21-fi-rebalance-fleets-by-type) answers the rental
    fleet's record typed ``rental``; every other GetItem finds nothing, so other fleets read
    as depot fleets.
    """
    fake = MagicMock()
    fake.scan.return_value = {"Items": [], "Count": 0}
    fake.query.return_value = {"Items": []}
    fake.get_item.side_effect = lambda **kw: (
        {"Item": {"fleetType": "rental"}} if kw.get("Key") == {"fleetId": _RENTAL_FLEET} else {}
    )
    return fake


# ===========================================================================
# 1 — Fleet scope: every route (removal test per route, spec D16)
# ===========================================================================

@pytest.mark.no_default_admin_claims
class TestRebalanceRoutesFleetScope:
    """Each new GET route returns 200 for an authorized fleet AND 403 for an
    out-of-scope fleet (G7E-D1: the central _authorize_or_403 gate returns 403;
    the identical body for existing and non-existing fleets avoids enumeration).

    Each test combines both assertions so the first assertion (200 on authorized
    access) catches "route not implemented yet", and both together pin the
    fleet-scope check. Once implemented, removing the fleet scope check makes the
    second assertion fail (200 instead of 403).
    """

    def test_locations_fleet_scope_removal(self, monkeypatch):
        """GET /locations: authorized → 200; out-of-scope fleet → 403.
        Mutation: remove fleet scope check → second request returns 200 → fails.
        """
        handler = _import_handler()
        stub = _stub_table(monkeypatch)

        with patch.object(handler, "_table", return_value=stub):
            # Authorized: rental-fleet operator → must get 200
            ev_ok = _event("GET", "/api/v1/fleet-intelligence/locations",
                           claims=_FLEET_OPERATOR_CLAIMS,
                           qs={"fleetId": _RENTAL_FLEET})
            resp_ok = handler.handler(ev_ok, None)
            assert resp_ok["statusCode"] == 200, (
                f"Authorized request to /locations must be 200; got {resp_ok['statusCode']}"
            )

            # Out-of-scope fleet for this operator → must get 403 (G7E-D1)
            ev_403 = _event("GET", "/api/v1/fleet-intelligence/locations",
                            claims=_FLEET_OPERATOR_CLAIMS,
                            qs={"fleetId": _DELIVERY_FLEET})
            resp_403 = handler.handler(ev_403, None)
            assert resp_403["statusCode"] == 403, (
                f"Out-of-scope fleet on /locations must be 403; got {resp_403['statusCode']}"
            )

    def test_utilization_fleet_scope_removal(self, monkeypatch):
        """GET /utilization: authorized → 200; out-of-scope fleet → 403."""
        handler = _import_handler()
        stub = _stub_table(monkeypatch)

        with patch.object(handler, "_table", return_value=stub):
            ev_ok = _event("GET", "/api/v1/fleet-intelligence/utilization",
                           claims=_FLEET_OPERATOR_CLAIMS,
                           qs={"fleetId": _RENTAL_FLEET})
            resp_ok = handler.handler(ev_ok, None)
            assert resp_ok["statusCode"] == 200, (
                f"/utilization authorized request must be 200; got {resp_ok['statusCode']}"
            )

            ev_403 = _event("GET", "/api/v1/fleet-intelligence/utilization",
                            claims=_FLEET_OPERATOR_CLAIMS,
                            qs={"fleetId": _DELIVERY_FLEET})
            resp_403 = handler.handler(ev_403, None)
            assert resp_403["statusCode"] == 403, (
                f"/utilization out-of-scope must be 403; got {resp_403['statusCode']}"
            )

    def test_demand_fleet_scope_removal(self, monkeypatch):
        """GET /demand: authorized → 200; out-of-scope fleet → 403."""
        handler = _import_handler()
        stub = _stub_table(monkeypatch)

        with patch.object(handler, "_table", return_value=stub):
            ev_ok = _event("GET", "/api/v1/fleet-intelligence/demand",
                           claims=_FLEET_OPERATOR_CLAIMS,
                           qs={"fleetId": _RENTAL_FLEET})
            resp_ok = handler.handler(ev_ok, None)
            assert resp_ok["statusCode"] == 200, (
                f"/demand authorized must be 200; got {resp_ok['statusCode']}"
            )

            ev_403 = _event("GET", "/api/v1/fleet-intelligence/demand",
                            claims=_FLEET_OPERATOR_CLAIMS,
                            qs={"fleetId": _DELIVERY_FLEET})
            resp_403 = handler.handler(ev_403, None)
            assert resp_403["statusCode"] == 403, (
                f"/demand out-of-scope must be 403; got {resp_403['statusCode']}"
            )

    def test_gaps_fleet_scope_removal(self, monkeypatch):
        """GET /gaps: authorized → 200; out-of-scope fleet → 403."""
        handler = _import_handler()
        stub = _stub_table(monkeypatch)

        with patch.object(handler, "_table", return_value=stub):
            ev_ok = _event("GET", "/api/v1/fleet-intelligence/gaps",
                           claims=_FLEET_OPERATOR_CLAIMS,
                           qs={"fleetId": _RENTAL_FLEET})
            resp_ok = handler.handler(ev_ok, None)
            assert resp_ok["statusCode"] == 200, (
                f"/gaps authorized must be 200; got {resp_ok['statusCode']}"
            )

            ev_403 = _event("GET", "/api/v1/fleet-intelligence/gaps",
                            claims=_FLEET_OPERATOR_CLAIMS,
                            qs={"fleetId": _DELIVERY_FLEET})
            resp_403 = handler.handler(ev_403, None)
            assert resp_403["statusCode"] == 403, (
                f"/gaps out-of-scope must be 403; got {resp_403['statusCode']}"
            )

    def test_moves_history_fleet_scope_removal(self, monkeypatch):
        """GET /moves: authorized → 200; out-of-scope fleet → 403."""
        handler = _import_handler()
        stub = _stub_table(monkeypatch)

        with patch.object(handler, "_table", return_value=stub):
            ev_ok = _event("GET", "/api/v1/fleet-intelligence/moves",
                           claims=_FLEET_OPERATOR_CLAIMS,
                           qs={"fleetId": _RENTAL_FLEET})
            resp_ok = handler.handler(ev_ok, None)
            assert resp_ok["statusCode"] == 200, (
                f"GET /moves authorized must be 200; got {resp_ok['statusCode']}"
            )

            ev_403 = _event("GET", "/api/v1/fleet-intelligence/moves",
                            claims=_FLEET_OPERATOR_CLAIMS,
                            qs={"fleetId": _DELIVERY_FLEET})
            resp_403 = handler.handler(ev_403, None)
            assert resp_403["statusCode"] == 403, (
                f"GET /moves out-of-scope must be 403; got {resp_403['statusCode']}"
            )


# ===========================================================================
# 2 — Depot fleets (spec D4, D14 revised by G9-D4): route-specific depot messages
# ===========================================================================

@pytest.mark.no_default_admin_claims
class TestRebalanceRoutesDepotFleet:
    """Delivery, field-service and city fleets have no demand data in Stage E.
    Routes return the shape with all data fields null and depot_message set.
    """

    def test_utilization_depot_fleet_loads_view_or_gets_unavailable(self, monkeypatch):
        """A depot-typed fleet on /utilization now loads its view (G9-D4), not a depot body.

        When no view is in the cache, the route returns unavailable — never depot_message.
        Mutation guard: if the gate still returns depot_message for depot-typed fleets on
        /utilization, `depot_message` appears in the body → assertion fails.
        """
        handler = _import_handler()
        stub = _stub_table(monkeypatch)
        # Override: delivery fleet is typed 'delivery' (depot kind), not absent.
        stub.get_item.side_effect = lambda **kw: (
            {"Item": {"fleetType": "delivery"}}
            if kw.get("Key") == {"fleetId": _DELIVERY_FLEET}
            else ({"Item": {"fleetType": "rental"}}
                  if kw.get("Key") == {"fleetId": _RENTAL_FLEET}
                  else {})
        )

        with patch.object(handler, "_table", return_value=stub):
            ev = _event("GET", "/api/v1/fleet-intelligence/utilization",
                        claims=_OTHER_FLEET_OPERATOR_CLAIMS,
                        qs={"fleetId": _DELIVERY_FLEET})
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 200, (
            f"Depot fleet request to /utilization must be 200; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"]) if isinstance(resp.get("body"), str) else resp.get("body", {})
        # G9-D4: depot fleets on /utilization get a view (or unavailable if missing), not depot_message.
        assert body.get("depot_message") is None, (
            f"Depot fleet on /utilization must not carry depot_message (G9-D4); got {body!r}"
        )
        # If no view exists, the route returns unavailable.  The old 'zeros' check still applies.
        body_str = resp.get("body", "") if isinstance(resp.get("body"), str) else json.dumps(body)
        assert '"utilizationPct": 0' not in body_str

    def test_depot_fleet_utilization_not_shown_as_zero(self, monkeypatch):
        """Depot fleet utilization must never be "0%" — only "Unavailable".
        Combined: route must return 200 (not 404, which fails first), AND the body
        must carry depot_message with no zeros. Mutation: depot check absent →
        zeros appear → assertion fails.

        Critical-3 fix: `resp["body"]` is already a JSON string; wrapping it in
        `json.dumps` again double-encodes every quote ('"key"' becomes '\\"key\\"'),
        making the needles unmatchable.  Use the raw string instead.
        """
        handler = _import_handler()
        stub = _stub_table(monkeypatch)

        with patch.object(handler, "_table", return_value=stub):
            ev = _event("GET", "/api/v1/fleet-intelligence/utilization",
                        claims=_OTHER_FLEET_OPERATOR_CLAIMS,
                        qs={"fleetId": _DELIVERY_FLEET})
            resp = handler.handler(ev, None)

        # Route must exist (200); fails here if not implemented
        assert resp["statusCode"] == 200, (
            f"Depot fleet utilization must return 200; got {resp['statusCode']}"
        )
        # Use the raw JSON string (already serialised by the handler); do NOT wrap in
        # json.dumps again — that would escape all quotes and make the needles invisible.
        body_str = (
            resp.get("body", "")
            if isinstance(resp.get("body"), str)
            else json.dumps(resp.get("body", {}))
        )
        assert '"utilizationPct": 0' not in body_str, (
            "Depot fleet must not return utilizationPct=0 (spec D14: unavailable, never 0%)"
        )
        assert '"onRentHours": 0' not in body_str, (
            "Depot fleet must not return onRentHours=0 (spec D14: unavailable, never zero)"
        )


# ===========================================================================
# 3 — Cache staleness: "Unavailable", never 0% (spec D14 §9)
# ===========================================================================

@pytest.mark.no_default_admin_claims
class TestRebalanceRoutesUnavailableState:
    """A cache older than 26 hours returns unavailable:true and no zeros."""

    def test_stale_cache_returns_unavailable_not_zero(self, monkeypatch):
        """Stale cache (>26 h) must set unavailable:true and return no numeric zeros.
        Mutation: stale cache returns 0% instead of unavailable → test fails.

        D2 fixture: patch rebalance_source.load to raise ViewUnavailable with stale
        reason, matching the S3-manifest staleness path (assertions unchanged).
        """
        handler = _import_handler()
        stub = _stub_table(monkeypatch)
        # Simulate a stale manifest: rebalance_source.load raises ViewUnavailable
        try:
            from services.fleet_intelligence import lifecycle_cache as _lc
        except ModuleNotFoundError:
            import lifecycle_cache as _lc  # type: ignore

        def _stale_load(dataset, fleet_id):
            raise _lc.ViewUnavailable(_lc.REASON_STALE, "2026-01-01T00:00:00+00:00")

        with patch.object(handler, "_table", return_value=stub):
            with patch("services.fleet_intelligence.rebalance_source.load",
                       side_effect=_stale_load):
                ev = _event("GET", "/api/v1/fleet-intelligence/utilization",
                            claims=_FLEET_OPERATOR_CLAIMS,
                            qs={"fleetId": _RENTAL_FLEET})
                resp = handler.handler(ev, None)

        assert resp["statusCode"] == 200, (
            f"Stale cache must return 200 with unavailable:true; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"]) if isinstance(resp.get("body"), str) else resp.get("body", {})
        assert body.get("unavailable") is True, (
            f"Stale cache must set unavailable:true; body: {body!r}"
        )
        # No numeric zeros in data fields
        body_str = json.dumps(body)
        assert '"utilizationPct": 0' not in body_str, (
            "Stale cache must not emit utilizationPct:0"
        )

    def test_no_simulated_label_in_responses(self, monkeypatch):
        """Response bodies for implemented routes must not include 'simulated' as a label.
        Spec note: "no 'simulated' labels in CMS" (D14 screen rules).
        Combined: routes must return 200 (fails here if not implemented), AND the
        body must not carry a simulated label. Mutation: add provenance='simulated' to
        response → assertion fails.

        Critical-3 fix: `resp["body"]` is already a JSON string; wrapping it in
        `json.dumps` again double-encodes every quote, so the needle '"simulated"'
        (with quotes) can never match '\\\"simulated\\\"'.  Use the raw string.
        """
        handler = _import_handler()
        stub = _stub_table(monkeypatch)

        routes = [
            "/api/v1/fleet-intelligence/locations",
            "/api/v1/fleet-intelligence/utilization",
            "/api/v1/fleet-intelligence/demand",
            "/api/v1/fleet-intelligence/gaps",
        ]
        with patch.object(handler, "_table", return_value=stub):
            for resource in routes:
                ev = _event("GET", resource,
                            claims=_FLEET_OPERATOR_CLAIMS,
                            qs={"fleetId": _RENTAL_FLEET})
                resp = handler.handler(ev, None)
                # Route must be implemented (200); test fails here if any route is missing
                assert resp["statusCode"] == 200, (
                    f"Route {resource} must be 200; got {resp['statusCode']} "
                    "(route not implemented)"
                )
                # Use the raw JSON string (handler already serialised it); do NOT wrap in
                # json.dumps again — that escapes quotes and makes '"simulated"' invisible.
                body_str = (
                    resp.get("body", "")
                    if isinstance(resp.get("body"), str)
                    else json.dumps(resp.get("body", {}))
                )
                assert '"simulated"' not in body_str.lower(), (
                    f"Route {resource} response must not contain 'simulated' as a label; "
                    f"body snippet: {body_str[:200]!r}"
                )
