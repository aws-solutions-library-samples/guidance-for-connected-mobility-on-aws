# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""9.2 depot fleets and routes: DEPOT_FLEET_TYPES, is_depot_fleet_type, depot_response
messages per route, and route behaviour per fleet kind.

Design: G9-D4 (group9-notes.md).

RED-phase: these tests must fail before item 1 is implemented because:
  - rebalance_source.DEPOT_FLEET_TYPES does not exist yet
  - rebalance_source.is_depot_fleet_type does not exist yet
  - rebalance_source.DEPOT_MESSAGE still exists (test checks it is gone)
  - depot_response still carries "Unavailable until trip history arrives"
  - /utilization for a depot fleet still returns the old depot response
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import patch

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from services.fleet_intelligence import index, lifecycle_cache, rebalance_source  # noqa: E402

_ADMIN = {"cognito:groups": "platform-admin"}
_RENTAL = "flt-rental"
_DELIVERY = "flt-delivery"   # depot type: delivery
_FIELD = "flt-field"         # depot type: field
_PUBLIC = "flt-public"       # depot type: public
_UNKNOWN = "flt-unknown"     # neither: fleetType="car share"
_UNTYPED = "flt-untyped"     # neither: no fleetType key
_MISSING = "flt-missing"     # neither: no record in table

FLEETS = {
    _RENTAL:    {"fleetId": _RENTAL,    "fleetType": "rental"},
    _DELIVERY:  {"fleetId": _DELIVERY,  "fleetType": "delivery"},
    _FIELD:     {"fleetId": _FIELD,     "fleetType": "field"},
    _PUBLIC:    {"fleetId": _PUBLIC,    "fleetType": "public"},
    _UNKNOWN:   {"fleetId": _UNKNOWN,   "fleetType": "car share"},
    _UNTYPED:   {"fleetId": _UNTYPED},
    # _MISSING has no entry → get_item returns {}
}

_DEMAND_MESSAGE = "Demand forecasts and moves apply to rental and car-share fleets."
_UTIL_NEITHER_MESSAGE = "Fleet utilization applies to rental, car-share and depot fleets."

_DEPOT_UTIL_VIEW = {
    "computed_at": "2026-10-22T06:40:00+00:00", "data_as_of": "2026-10-21",
    "basis": "trips",
    "location": {"7": []}, "vehicle": {"7": []}, "metro": {"7": []},
    "district": {"7": []}, "summary": {"7": {}},
}
_RENTAL_UTIL_VIEW = {
    "computed_at": "2026-10-22T06:40:00+00:00", "data_as_of": "2026-10-21",
    "basis": "on_rent",
    "location": {"7": []}, "vehicle": {"7": []}, "metro": {"7": []},
    "district": {"7": []}, "summary": {"7": {}},
}
_DEMAND_VIEW = {
    "computed_at": "2026-10-22T06:40:00+00:00", "data_as_of": "2026-10-21",
    "run_date": "2026-10-22", "rows": [],
}
_GAPS_VIEW = {
    "computed_at": "2026-10-22T06:40:00+00:00", "data_as_of": "2026-10-21",
    "materialised_on": "2026-10-22",
    "horizons": {"7": {"summary": {}, "rows": []}, "30": {"summary": {}, "rows": []}},
}


def _make_table(records):
    """Resource-style Table for the fleets table."""
    class _T:
        def get_item(self, **kw):
            fid = (kw.get("Key") or {}).get("fleetId")
            rec = records.get(fid)
            if rec is None:
                return {}
            proj = kw.get("ProjectionExpression")
            if proj:
                wanted = {p.strip() for p in proj.split(",")}
                rec = {k: v for k, v in rec.items() if k in wanted}
            return {"Item": dict(rec)}
    return _T()


def _event(route, fleet_id, claims=_ADMIN):
    return {
        "httpMethod": "GET",
        "resource": f"/api/v1/fleet-intelligence/{route}",
        "pathParameters": {},
        "queryStringParameters": {"fleetId": fleet_id},
        "requestContext": {"authorizer": {"claims": claims}},
    }


def _call(route, fleet_id, view_map=None, claims=_ADMIN):
    """Call the handler with a fleets-table stub and optional S3-view stubs.

    view_map: {(dataset, fleet_id): view_body} — present keys return the view;
    absent keys raise ViewUnavailable(REASON_STALE).
    """
    fleets_table = _make_table(FLEETS)

    def _table_fn(name):
        return fleets_table

    views = view_map or {}

    def _load(dataset, fid):
        key = (dataset, fid)
        if key not in views:
            raise lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_STALE, None)
        return dict(views[key])

    with patch.object(index, "_table", side_effect=_table_fn), \
         patch.object(rebalance_source, "load", side_effect=_load) as load_spy:
        resp = index.handler(_event(route, fleet_id, claims), None)
    body = (
        json.loads(resp["body"])
        if isinstance(resp.get("body"), str)
        else resp.get("body", {})
    )
    return resp["statusCode"], body, load_spy


# ---------------------------------------------------------------------------
# 1 — DEPOT_FLEET_TYPES constant and is_depot_fleet_type predicate
# ---------------------------------------------------------------------------

class TestDepotFleetTypesConstant:
    def test_depot_fleet_types_exists(self):
        assert hasattr(rebalance_source, "DEPOT_FLEET_TYPES"), \
            "rebalance_source must define DEPOT_FLEET_TYPES"

    def test_depot_fleet_types_value(self):
        assert rebalance_source.DEPOT_FLEET_TYPES == frozenset({"delivery", "field", "public"}), \
            (f"DEPOT_FLEET_TYPES must be {{'delivery','field','public'}}; "
             f"got {getattr(rebalance_source, 'DEPOT_FLEET_TYPES', '<missing>')!r}")

    def test_old_depot_message_constant_is_gone(self):
        """'Unavailable until trip history arrives' must not be exported from backend.

        Mutation guard: re-adding the constant makes this fail.
        """
        assert not hasattr(rebalance_source, "DEPOT_MESSAGE"), (
            "DEPOT_MESSAGE ('Unavailable until trip history arrives') must be removed "
            "from rebalance_source (G9-D4: old message is gone)"
        )

    @pytest.mark.parametrize("value", ["delivery", "Delivery", " DELIVERY ", "\tdelivery\n"])
    def test_is_depot_fleet_type_delivery(self, value):
        assert rebalance_source.is_depot_fleet_type(value) is True

    @pytest.mark.parametrize("value", ["field", "Field", " FIELD "])
    def test_is_depot_fleet_type_field(self, value):
        assert rebalance_source.is_depot_fleet_type(value) is True

    @pytest.mark.parametrize("value", ["public", "Public", " PUBLIC "])
    def test_is_depot_fleet_type_public(self, value):
        assert rebalance_source.is_depot_fleet_type(value) is True

    @pytest.mark.parametrize("value", [
        "rental", "car share", "depot", "", "   ", None, 7, True, ["delivery"],
        {"S": "delivery"},
    ])
    def test_is_depot_fleet_type_rejects_non_depot(self, value):
        assert rebalance_source.is_depot_fleet_type(value) is False

    def test_depot_and_rental_sets_are_disjoint(self):
        """No type can be both rental and depot (fail-closed: exactly one kind or neither)."""
        overlap = rebalance_source.REBALANCE_FLEET_TYPES & rebalance_source.DEPOT_FLEET_TYPES
        assert overlap == frozenset(), \
            f"rental and depot sets must be disjoint; overlap: {overlap!r}"


# ---------------------------------------------------------------------------
# 2 — depot_response messages are route-specific (G9-D4)
# ---------------------------------------------------------------------------

class TestDepotResponseMessages:
    def test_demand_route_message(self):
        body = rebalance_source.depot_response("demand", "flt-x")
        assert body["depot_message"] == _DEMAND_MESSAGE, (
            f"demand depot_message must be '{_DEMAND_MESSAGE}'; "
            f"got {body['depot_message']!r}"
        )

    def test_gaps_route_message(self):
        body = rebalance_source.depot_response("gaps", "flt-x")
        assert body["depot_message"] == _DEMAND_MESSAGE, (
            f"gaps depot_message must be '{_DEMAND_MESSAGE}'; "
            f"got {body['depot_message']!r}"
        )

    def test_utilization_route_message_for_neither_kind(self):
        """The 'neither' kind message on /utilization (G9-D4 second sentence)."""
        body = rebalance_source.depot_response("utilization", "flt-x")
        assert body["depot_message"] == _UTIL_NEITHER_MESSAGE, (
            f"utilization depot_message must be '{_UTIL_NEITHER_MESSAGE}'; "
            f"got {body['depot_message']!r}"
        )

    def test_old_message_absent_from_every_route(self):
        """Mutation guard: re-adding the old string makes this fail for at least one route."""
        old = "Unavailable until trip history arrives"
        for route in ("utilization", "demand", "gaps"):
            body = rebalance_source.depot_response(route, "flt-x")
            msg = body.get("depot_message", "")
            assert old not in msg, (
                f"Old message must be gone from depot_response('{route}', ...); "
                f"got {msg!r}"
            )


# ---------------------------------------------------------------------------
# 3 — /utilization per fleet kind
# ---------------------------------------------------------------------------

@pytest.mark.no_default_admin_claims
class TestUtilizationPerKind:
    def test_rental_fleet_loads_view_with_basis_on_rent(self):
        code, body, load_spy = _call(
            "utilization", _RENTAL,
            view_map={("utilization", _RENTAL): _RENTAL_UTIL_VIEW},
        )
        assert code == 200, body
        assert body.get("depot_message") is None, f"rental fleet must not have depot_message: {body!r}"
        assert body.get("unavailable") is not True
        assert body.get("basis") == "on_rent", f"rental must have basis='on_rent'; got {body.get('basis')!r}"
        assert load_spy.call_count == 1

    @pytest.mark.parametrize("fleet_id", [_DELIVERY, _FIELD, _PUBLIC])
    def test_depot_fleet_loads_view_with_basis_trips(self, fleet_id):
        """A depot-typed fleet on /utilization loads the depot view and gets basis='trips'.

        Mutation guard (fail-closed kind check): if the gate still returns the old depot
        response for depot fleets, this fails because depot_message appears.
        """
        code, body, load_spy = _call(
            "utilization", fleet_id,
            view_map={("utilization", fleet_id): _DEPOT_UTIL_VIEW},
        )
        assert code == 200, body
        assert body.get("depot_message") is None, (
            f"depot fleet on /utilization must not carry depot_message; got {body!r}"
        )
        assert body.get("unavailable") is not True
        assert body.get("basis") == "trips", (
            f"depot fleet on /utilization must have basis='trips'; got {body.get('basis')!r}"
        )
        assert load_spy.call_count == 1

    @pytest.mark.parametrize("fleet_id", [_UNKNOWN, _UNTYPED, _MISSING])
    def test_neither_fleet_gets_utilization_applies_message(self, fleet_id):
        """A 'neither'-kind fleet on /utilization gets the 'applies to…' depot message.

        Mutation guard: if neither fleets are let through to load views, this fails
        because body has no depot_message.
        """
        code, body, load_spy = _call("utilization", fleet_id)
        assert code == 200, body
        assert body.get("depot_message") == _UTIL_NEITHER_MESSAGE, (
            f"'neither' fleet on /utilization must have '{_UTIL_NEITHER_MESSAGE}'; "
            f"got {body.get('depot_message')!r}"
        )
        assert body.get("unavailable") is True
        assert load_spy.call_count == 0

    def test_unreadable_fleet_record_is_unavailable_not_depot(self):
        """An unreadable fleet record must result in unavailable, never a kind guess."""
        from botocore.exceptions import ClientError

        class _FailTable:
            def get_item(self, **kw):
                raise ClientError({"Error": {"Code": "InternalServerError", "Message": "boom"}},
                                  "GetItem")

        with patch.object(index, "_table", return_value=_FailTable()), \
             patch.object(rebalance_source, "load") as load_spy:
            resp = index.handler(_event("utilization", _RENTAL), None)
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body.get("unavailable") is True
        assert body.get("reason") == lifecycle_cache.REASON_READ_FAILED
        assert "depot_message" not in body
        assert load_spy.call_count == 0

    def test_depot_fleet_unavailable_when_view_missing(self):
        """A depot fleet on /utilization gets unavailable (not depot_message) when no view exists."""
        # view_map is empty → load raises ViewUnavailable(REASON_STALE)
        code, body, load_spy = _call("utilization", _DELIVERY, view_map={})
        assert code == 200, body
        assert body.get("unavailable") is True
        # Must not carry depot_message (that's for neither-kind fleets)
        assert body.get("depot_message") is None, (
            f"depot fleet with missing view must not carry depot_message; got {body!r}"
        )
        # load was called (the route tried to fetch the view)
        assert load_spy.call_count == 1


# ---------------------------------------------------------------------------
# 4 — /demand and /gaps per fleet kind
# ---------------------------------------------------------------------------

@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("route", ["demand", "gaps"])
class TestDemandGapsPerKind:
    def _view_for(self, route):
        return _DEMAND_VIEW if route == "demand" else _GAPS_VIEW

    def test_rental_fleet_loads_view(self, route):
        code, body, load_spy = _call(
            route, _RENTAL,
            view_map={(route, _RENTAL): self._view_for(route)},
        )
        assert code == 200, body
        assert body.get("depot_message") is None
        assert body.get("unavailable") is not True
        assert load_spy.call_count == 1

    @pytest.mark.parametrize("fleet_id", [_DELIVERY, _FIELD, _PUBLIC])
    def test_depot_fleet_gets_demand_message(self, route, fleet_id):
        code, body, load_spy = _call(route, fleet_id)
        assert code == 200, body
        assert body.get("depot_message") == _DEMAND_MESSAGE, (
            f"depot fleet on /{route} must carry '{_DEMAND_MESSAGE}'; "
            f"got {body.get('depot_message')!r}"
        )
        assert body.get("unavailable") is True

    @pytest.mark.parametrize("fleet_id", [_DELIVERY, _FIELD, _PUBLIC])
    def test_depot_fleet_never_loads_a_view(self, route, fleet_id):
        """A depot fleet on /demand or /gaps must never trigger a cache read (G9-D4).

        Mutation guard: if the depot gate is removed for demand/gaps, load is called
        and this assertion fails.
        """
        code, body, load_spy = _call(route, fleet_id)
        assert load_spy.call_count == 0, (
            f"depot fleet on /{route} must not load any view; "
            f"load was called {load_spy.call_count} time(s)"
        )

    @pytest.mark.parametrize("fleet_id", [_UNKNOWN, _UNTYPED, _MISSING])
    def test_neither_fleet_gets_demand_message(self, route, fleet_id):
        code, body, load_spy = _call(route, fleet_id)
        assert code == 200, body
        assert body.get("depot_message") == _DEMAND_MESSAGE, (
            f"'neither' fleet on /{route} must carry '{_DEMAND_MESSAGE}'; "
            f"got {body.get('depot_message')!r}"
        )

    def test_unreadable_fleet_record_is_unavailable_on_demand_gaps(self, route):
        """An unreadable record on /demand or /gaps is unavailable, never a depot guess."""
        from botocore.exceptions import ClientError

        class _FailTable:
            def get_item(self, **kw):
                raise ClientError({"Error": {"Code": "InternalServerError", "Message": "x"}},
                                  "GetItem")

        with patch.object(index, "_table", return_value=_FailTable()), \
             patch.object(rebalance_source, "load") as load_spy:
            resp = index.handler(_event(route, _RENTAL), None)
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body.get("unavailable") is True
        assert body.get("reason") == lifecycle_cache.REASON_READ_FAILED
        assert "depot_message" not in body
        assert load_spy.call_count == 0


# ---------------------------------------------------------------------------
# 5 — basis field on /utilization response
# ---------------------------------------------------------------------------

@pytest.mark.no_default_admin_claims
class TestBasisField:
    def test_rental_view_with_basis_on_rent_in_view(self):
        code, body, _ = _call(
            "utilization", _RENTAL,
            view_map={("utilization", _RENTAL): {**_RENTAL_UTIL_VIEW, "basis": "on_rent"}},
        )
        assert code == 200, body
        assert body.get("basis") == "on_rent"

    def test_depot_view_with_basis_trips_in_view(self):
        code, body, _ = _call(
            "utilization", _DELIVERY,
            view_map={("utilization", _DELIVERY): {**_DEPOT_UTIL_VIEW, "basis": "trips"}},
        )
        assert code == 200, body
        assert body.get("basis") == "trips", \
            f"depot utilization response must have basis='trips'; got {body.get('basis')!r}"

    def test_view_without_basis_defaults_to_on_rent(self):
        """Backward compat: existing rental views that lack the 'basis' key default to 'on_rent'."""
        view_no_basis = {k: v for k, v in _RENTAL_UTIL_VIEW.items() if k != "basis"}
        code, body, _ = _call(
            "utilization", _RENTAL,
            view_map={("utilization", _RENTAL): view_no_basis},
        )
        assert code == 200, body
        assert body.get("basis") == "on_rent", \
            f"missing basis in view must default to 'on_rent'; got {body.get('basis')!r}"


# ---------------------------------------------------------------------------
# 6 — fleetKind on every /utilization 200 answer (G9-D7)
# ---------------------------------------------------------------------------

@pytest.mark.no_default_admin_claims
class TestFleetKindOnUtilization:
    """G9-D7: every 200 /utilization answer carries fleetKind when kind is known.

    Mutation guard: removing fleetKind from any branch makes the assertion fail.
    """

    def test_rental_data_body_has_fleet_kind_rental(self):
        code, body, _ = _call(
            "utilization", _RENTAL,
            view_map={("utilization", _RENTAL): _RENTAL_UTIL_VIEW},
        )
        assert code == 200, body
        assert body.get("fleetKind") == "rental", (
            f"rental data body must carry fleetKind='rental'; got {body.get('fleetKind')!r}"
        )

    @pytest.mark.parametrize("fleet_id", [_DELIVERY, _FIELD, _PUBLIC])
    def test_depot_data_body_has_fleet_kind_depot(self, fleet_id):
        code, body, _ = _call(
            "utilization", fleet_id,
            view_map={("utilization", fleet_id): _DEPOT_UTIL_VIEW},
        )
        assert code == 200, body
        assert body.get("fleetKind") == "depot", (
            f"depot data body must carry fleetKind='depot'; got {body.get('fleetKind')!r}"
        )

    @pytest.mark.parametrize("fleet_id", [_UNKNOWN, _UNTYPED, _MISSING])
    def test_neither_depot_message_body_has_fleet_kind_neither(self, fleet_id):
        code, body, _ = _call("utilization", fleet_id)
        assert code == 200, body
        assert body.get("fleetKind") == "neither", (
            f"'neither' body must carry fleetKind='neither'; got {body.get('fleetKind')!r}"
        )

    def test_rental_unavailable_body_has_fleet_kind_rental(self):
        """Unavailable body for rental fleet (stale view) still carries fleetKind='rental'."""
        code, body, _ = _call("utilization", _RENTAL, view_map={})
        assert code == 200, body
        assert body.get("unavailable") is True
        assert body.get("fleetKind") == "rental", (
            f"rental unavailable body must carry fleetKind='rental'; got {body.get('fleetKind')!r}"
        )

    @pytest.mark.parametrize("fleet_id", [_DELIVERY, _FIELD, _PUBLIC])
    def test_depot_unavailable_body_has_fleet_kind_depot(self, fleet_id):
        """Unavailable body for depot fleet (stale view) still carries fleetKind='depot'."""
        code, body, _ = _call("utilization", fleet_id, view_map={})
        assert code == 200, body
        assert body.get("unavailable") is True
        assert body.get("fleetKind") == "depot", (
            f"depot unavailable body must carry fleetKind='depot'; got {body.get('fleetKind')!r}"
        )

    def test_unreadable_fleet_record_has_no_fleet_kind(self):
        """FleetTypeUnavailable → unavailable with NO fleetKind (kind is not known)."""
        from botocore.exceptions import ClientError

        class _FailTable:
            def get_item(self, **kw):
                raise ClientError(
                    {"Error": {"Code": "InternalServerError", "Message": "boom"}}, "GetItem"
                )

        with patch.object(index, "_table", return_value=_FailTable()), \
             patch.object(rebalance_source, "load") as load_spy:
            resp = index.handler(_event("utilization", _RENTAL), None)
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body.get("unavailable") is True
        assert "fleetKind" not in body, (
            f"unreadable fleet record must not carry fleetKind; got {body.get('fleetKind')!r}"
        )


# ---------------------------------------------------------------------------
# 7 — S1: basis mismatch → unavailable (view kind doesn't match fleet kind)
# ---------------------------------------------------------------------------

@pytest.mark.no_default_admin_claims
class TestBasisKindMismatch:
    """S1: /utilization returns unavailable when view basis does not match fleet kind.

    After a fleet type change, the view may carry the old basis until the next refresh.
    Returning the mismatched view would give a rental fleet the depot layout (or vice versa).
    A view without 'basis' counts as 'on_rent' (backward compat — pre-9.2 rental views).
    """

    def test_rental_fleet_with_trips_basis_view_gets_unavailable(self):
        """Rental fleet (expected basis 'on_rent') + trips view → unavailable (S1)."""
        code, body, _ = _call(
            "utilization", _RENTAL,
            view_map={("utilization", _RENTAL): {**_DEPOT_UTIL_VIEW, "basis": "trips"}},
        )
        assert code == 200, body
        assert body.get("unavailable") is True, (
            f"rental fleet with basis='trips' view must be unavailable; got {body!r}"
        )
        assert body.get("fleetKind") == "rental", (
            "unavailable body must still carry fleetKind (G9-D7)"
        )

    @pytest.mark.parametrize("fleet_id", [_DELIVERY, _FIELD, _PUBLIC])
    def test_depot_fleet_with_on_rent_basis_view_gets_unavailable(self, fleet_id):
        """Depot fleet (expected basis 'trips') + on_rent view → unavailable (S1)."""
        code, body, _ = _call(
            "utilization", fleet_id,
            view_map={("utilization", fleet_id): {**_RENTAL_UTIL_VIEW, "basis": "on_rent"}},
        )
        assert code == 200, body
        assert body.get("unavailable") is True, (
            f"depot fleet with basis='on_rent' view must be unavailable; got {body!r}"
        )
        assert body.get("fleetKind") == "depot", (
            "unavailable body must still carry fleetKind (G9-D7)"
        )

    @pytest.mark.parametrize("fleet_id", [_DELIVERY, _FIELD, _PUBLIC])
    def test_depot_fleet_with_missing_basis_view_gets_unavailable(self, fleet_id):
        """Depot fleet + view without 'basis' key → unavailable (missing basis = 'on_rent').

        A pre-9.2 rental view loaded for a depot fleet must not render as a depot view.
        """
        view_no_basis = {k: v for k, v in _RENTAL_UTIL_VIEW.items() if k != "basis"}
        code, body, _ = _call(
            "utilization", fleet_id,
            view_map={("utilization", fleet_id): view_no_basis},
        )
        assert code == 200, body
        assert body.get("unavailable") is True, (
            f"depot fleet with missing basis view must be unavailable (counts as 'on_rent'); "
            f"got {body!r}"
        )

    def test_matching_basis_returns_data(self):
        """Rental fleet + on_rent view → data (no change: matching basis must not trigger S1)."""
        code, body, _ = _call(
            "utilization", _RENTAL,
            view_map={("utilization", _RENTAL): _RENTAL_UTIL_VIEW},
        )
        assert code == 200, body
        assert body.get("unavailable") is not True, (
            f"rental fleet with matching 'on_rent' view must return data; got {body!r}"
        )

    def test_mismatch_answer_has_reason_unexpected_shape(self):
        """S-c2-2: mismatch response carries reason='unexpected_shape' (S1-mismatch-reason guard).

        Candidate S1-mismatch-reason-changed survives if no test reads the reason.
        """
        code, body, _ = _call(
            "utilization", _RENTAL,
            view_map={("utilization", _RENTAL): {**_DEPOT_UTIL_VIEW, "basis": "trips"}},
        )
        assert code == 200, body
        assert body.get("reason") == lifecycle_cache.REASON_UNEXPECTED_SHAPE, (
            f"mismatch response must have reason='unexpected_shape'; got {body.get('reason')!r}"
        )

    def test_mismatch_answer_carries_last_computed_at_from_view(self):
        """S-c2-2: mismatch response must include lastComputedAt from the view's computed_at.

        The view is loaded (its computed_at is known) before the mismatch is detected.
        Discarding computed_at prevents the UI from showing 'as of <date>' on the error.
        """
        code, body, _ = _call(
            "utilization", _RENTAL,
            view_map={("utilization", _RENTAL): {**_DEPOT_UTIL_VIEW, "basis": "trips"}},
        )
        assert code == 200, body
        assert body.get("lastComputedAt") == _DEPOT_UTIL_VIEW["computed_at"], (
            f"mismatch response must carry lastComputedAt={_DEPOT_UTIL_VIEW['computed_at']!r}; "
            f"got {body.get('lastComputedAt')!r}"
        )


# ---------------------------------------------------------------------------
# 8 — S-c2-3: ViewUnavailable from utilization_response → 200 unavailable + fleetKind
# ---------------------------------------------------------------------------

class TestMalformedViewUnavailable:
    """S-c2-3: a malformed view (missing required keys) raises ViewUnavailable inside
    utilization_response.  The handler must catch it and return 200 unavailable with
    fleetKind rather than letting the exception reach the outer handler (503, no kind).
    """

    @pytest.mark.parametrize("fleet_id,kind,basis", [
        (_RENTAL, "rental", "on_rent"),
        (_DELIVERY, "depot", "trips"),
    ])
    def test_malformed_view_returns_200_unavailable_with_fleet_kind(
        self, fleet_id, kind, basis
    ):
        """S-c2-3: a view with the right basis but missing keys returns 200 + fleetKind
        (not 503).

        Before the fix: ViewUnavailable escapes the ValueError handler → 503, no fleetKind.
        """
        malformed = {
            k: v for k, v in {**_RENTAL_UTIL_VIEW, "basis": basis}.items()
            if k != "location"   # drop 'location' → _check_view_shape raises ViewUnavailable
        }
        code, body, _ = _call(
            "utilization", fleet_id,
            view_map={(("utilization", fleet_id)): malformed},
        )
        assert code == 200, (
            f"malformed view must return 200, not {code}; body={body!r}"
        )
        assert body.get("unavailable") is True, (
            f"malformed view must set unavailable=True; got {body!r}"
        )
        assert body.get("fleetKind") == kind, (
            f"malformed view response must carry fleetKind={kind!r}; got {body.get('fleetKind')!r}"
        )
