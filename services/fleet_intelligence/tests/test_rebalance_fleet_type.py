# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Which fleets have rebalancing: the fleet record's ``fleetType``, one source of truth.

Issue 2026-10-21-fi-rebalance-fleets-by-type. The FI Lambda used to decide from a fixed id
list (``REBALANCE_FLEET_IDS``) while the CMS page decides from each fleet record's
``fleetType`` (``fiApiSources.ts`` ``UTILIZATION_FLEET_TYPES``). Now both read the record:

- a fleet whose CMS fleet record has a string ``fleetType`` equal to ``rental`` (trimmed,
  case-folded) is a rental fleet: ``/utilization``, ``/demand``, ``/gaps`` load its views,
  ``/locations`` says ``rebalancing: true``, and the daily refresh builds its views;
- anything else fails closed to depot: another type, an unknown type, a non-string, no
  ``fleetType``, no record at all;
- a fleet record that can't be read is never treated as rental: the cache routes answer
  ``unavailable`` (``read_failed``), ``/locations`` keeps the locations with
  ``rebalancing: null``, and the refresh fails; any read failure counts, not only a
  ``ClientError`` (a timeout, a refused connection, an unset table name);
- the refresh with no rental fleet runs no Athena query and says so;
- the type read happens only after the caller is authorized for the requested fleet, so
  another tenant's fleet is neither reachable nor probed;
- ``REBALANCE_FLEET_IDS`` is no longer read.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import pathlib
import re
import sys
from unittest.mock import patch

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from botocore.exceptions import (  # noqa: E402
    ClientError, EndpointConnectionError, ParamValidationError, ReadTimeoutError,
)

from services.fleet_intelligence import (  # noqa: E402
    adp_source, index, lifecycle_cache, rebalance_refresh, rebalance_source,
)
from services.fleet_intelligence.tests._views import FakeS3  # noqa: E402

FLEETS_TABLE = "cms-test-storage-fleets"

# The CMS fleets table, as records (resource shape). Staging's four demo fleets carry
# rental / delivery / field / public; the rest are the fail-closed cases.
FLEETS = {
    "flt-rental": {"fleetId": "flt-rental", "fleetType": "rental"},
    "flt-rental-2": {"fleetId": "flt-rental-2", "fleetType": "  Rental "},
    "flt-delivery": {"fleetId": "flt-delivery", "fleetType": "delivery"},
    "flt-field": {"fleetId": "flt-field", "fleetType": "field"},
    "flt-public": {"fleetId": "flt-public", "fleetType": "public"},
    "flt-untyped": {"fleetId": "flt-untyped"},
    "flt-unknown": {"fleetId": "flt-unknown", "fleetType": "car share"},
    "flt-number": {"fleetId": "flt-number", "fleetType": 7},
    "flt-empty": {"fleetId": "flt-empty", "fleetType": ""},
}
DEPOT_LIKE = ["flt-delivery", "flt-field", "flt-public", "flt-untyped", "flt-unknown",
              "flt-number", "flt-empty", "flt-missing"]

CACHE_ROUTES = ("utilization", "demand", "gaps")
_ADMIN = {"cognito:groups": "platform-admin"}

# G9-D4: depot-typed fleets (delivery/field/public) load their view on /utilization;
# "neither"-kind fleets (everything else) get a depot response on all three routes.
_DEPOT_TYPED = frozenset({"flt-delivery", "flt-field", "flt-public"})
_NEITHER_LIKE = [f for f in DEPOT_LIKE if f not in _DEPOT_TYPED]  # untyped/unknown/number/empty/missing

_DEMAND_MESSAGE = "Demand forecasts and moves apply to rental and car-share fleets."
_UTIL_NEITHER_MESSAGE = "Fleet utilization applies to rental, car-share and depot fleets."


def _depot_body(fleet_id: str, route: str = "demand") -> dict:
    """Expected depot response body for the given route (G9-D4, G9-D7)."""
    msg = _UTIL_NEITHER_MESSAGE if route == "utilization" else _DEMAND_MESSAGE
    body: dict = {
        "fleetId": fleet_id, "unavailable": True,
        "depot_message": msg,
        "data": None, "rows": None, "summary": None,
    }
    # G9-D7: /utilization adds fleetKind on every 200 answer for neither-kind fleets.
    if route == "utilization":
        body["fleetKind"] = "neither"
    return body


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class _FleetsTable:
    """The fleets table (resource Table): GetItem only, every call recorded."""

    def __init__(self, records: dict, *, fail: bool | BaseException = False):
        self.records = records
        self.fail = fail
        self.calls: list[dict] = []

    def get_item(self, **kw):
        self.calls.append(kw)
        if isinstance(self.fail, BaseException):
            raise self.fail
        if self.fail:
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException",
                                         "Message": "slow down"}}, "GetItem")
        key = kw.get("Key")
        if not (isinstance(key, dict) and set(key) == {"fleetId"}):
            raise AssertionError(f"fleets GetItem with an unexpected key: {key!r}")
        rec = self.records.get(key["fleetId"])
        if rec is None:
            return {}
        proj = kw.get("ProjectionExpression")
        if proj:
            wanted = {p.strip() for p in proj.split(",")}
            rec = {k: v for k, v in rec.items() if k in wanted}
        return {"Item": dict(rec)}

    def __getattr__(self, name):
        raise AssertionError(f"fleets table: unexpected {name} call (GetItem only)")


class _OtherTable:
    """Every other table the routes touch (locations Query, vehicles Scan)."""

    def __init__(self):
        self.calls: list[tuple] = []

    def query(self, **kw):
        self.calls.append(("query", kw))
        return {"Items": [{"fleetId": kw.get("ExpressionAttributeValues", {}).get(":fid"),
                           "locationId": "loc-1", "name": "Loc 1"}]}

    def scan(self, **kw):
        self.calls.append(("scan", kw))
        return {"Items": []}

    def get_item(self, **kw):
        self.calls.append(("get_item", kw))
        return {}


@pytest.fixture
def tables(monkeypatch):
    monkeypatch.setenv("FLEETS_TABLE_NAME", FLEETS_TABLE)
    fleets = _FleetsTable(FLEETS)
    other = _OtherTable()

    def _table(name):
        return fleets if name == FLEETS_TABLE else other

    with patch.object(index, "_table", side_effect=_table):
        yield fleets, other


def _event(route: str, fleet_id: str, claims: dict = _ADMIN) -> dict:
    return {
        "httpMethod": "GET",
        "resource": f"/api/v1/fleet-intelligence/{route}",
        "pathParameters": {},
        "queryStringParameters": {"fleetId": fleet_id},
        "requestContext": {"authorizer": {"claims": claims}},
    }


def _call(route: str, fleet_id: str, claims: dict = _ADMIN):
    resp = index.handler(_event(route, fleet_id, claims), None)
    body = json.loads(resp["body"]) if isinstance(resp.get("body"), str) else resp.get("body")
    return resp["statusCode"], body


_VIEWS = {
    "utilization": {"computed_at": "2026-10-21T06:40:00+00:00", "data_as_of": "2026-10-20",
                    "location": {"7": []}, "vehicle": {"7": []}, "metro": {"7": []},
                    "district": {"7": []}, "summary": {"7": {}}},
    "demand": {"computed_at": "2026-10-21T06:40:00+00:00", "data_as_of": "2026-10-20",
               "run_date": "2026-10-21", "rows": []},
    "gaps": {"computed_at": "2026-10-21T06:40:00+00:00", "data_as_of": "2026-10-20",
             "materialised_on": "2026-10-21", "horizons": {"7": {"summary": {}, "rows": []}}},
}


def _fake_load(dataset, fleet_id):
    view = dict(_VIEWS[dataset])
    # S1: depot fleet IDs need basis='trips' in their utilization view so
    # the basis-kind check in index.py's /utilization handler doesn't wrongly
    # return unavailable for depot fleets.
    if dataset == "utilization" and fleet_id in _DEPOT_TYPED:
        view["basis"] = "trips"
    return view


# ---------------------------------------------------------------------------
# 1 — The type rule itself
# ---------------------------------------------------------------------------

class TestTypeRule:
    @pytest.mark.parametrize("value", ["rental", "Rental", " RENTAL ", "\trental\n"])
    def test_rental_after_trim_and_case_fold(self, value):
        assert rebalance_source.is_rebalance_fleet_type(value) is True

    @pytest.mark.parametrize("value", [
        "delivery", "field", "public", "depot", "demo", "cs-demo", "car share",
        "rental carshare", "rentals", "", "   ", None, 7, True, ["rental"], {"S": "rental"},
    ])
    def test_everything_else_fails_closed(self, value):
        assert rebalance_source.is_rebalance_fleet_type(value) is False

    def test_rental_fleet_types_exported_and_pinned(self):
        # S-c3-2: fiApiSources.ts must export RENTAL_FLEET_TYPES as a TS Set literal exactly
        # containing "rental". This pins the set the rentalEntries filter uses, so a future
        # type added to the backend but not to this export slips through the parity check below.
        ts = (pathlib.Path(_REPO_ROOT) / "modules/cms_ui/source/frontend/src/components"
              / "fleet-intelligence/overview/fiApiSources.ts").read_text()
        m = re.findall(
            r"export const RENTAL_FLEET_TYPES: ReadonlySet<string> = new Set\((\[[^\]]*\])\);", ts)
        assert len(m) == 1, "fiApiSources.ts must export RENTAL_FLEET_TYPES exactly once"
        parsed = frozenset(re.findall(r'"([^"]+)"', m[0]))
        assert parsed == frozenset({"rental"}), (
            f"RENTAL_FLEET_TYPES must be exactly {{'rental'}}; got {parsed!r}"
        )

    def test_the_backend_set_matches_the_page(self):
        # G9-D5: the frontend's fleet-type set equals the backend's rental + depot sets combined.
        # Parse tolerant of a trailing comma in the TS set literal (C1).
        ts = (pathlib.Path(_REPO_ROOT) / "modules/cms_ui/source/frontend/src/components"
              / "fleet-intelligence/overview/fiApiSources.ts").read_text()
        m = re.findall(
            r"const UTILIZATION_FLEET_TYPES: ReadonlySet<string> = new Set\((\[[^\]]*\])\);", ts)
        assert len(m) == 1, "fiApiSources.ts must declare UTILIZATION_FLEET_TYPES exactly once"
        # re.findall on quoted strings is tolerant of trailing commas.
        page = frozenset(re.findall(r'"([^"]+)"', m[0]))
        assert page, "the page's set must not be empty"
        # G9-D5: frontend's set == rental + depot sets; a type added on one side only fails here.
        assert page == rebalance_source.REBALANCE_FLEET_TYPES | rebalance_source.DEPOT_FLEET_TYPES, (
            f"frontend UTILIZATION_FLEET_TYPES {page!r} must equal "
            f"REBALANCE_FLEET_TYPES | DEPOT_FLEET_TYPES "
            f"{(rebalance_source.REBALANCE_FLEET_TYPES | rebalance_source.DEPOT_FLEET_TYPES)!r}"
        )
        # Pins: the two sets must be disjoint and each exactly the right values.
        assert rebalance_source.REBALANCE_FLEET_TYPES.isdisjoint(
            rebalance_source.DEPOT_FLEET_TYPES
        ), "REBALANCE_FLEET_TYPES and DEPOT_FLEET_TYPES must be disjoint"
        assert rebalance_source.REBALANCE_FLEET_TYPES == frozenset({"rental"}), (
            f"REBALANCE_FLEET_TYPES must be exactly {{'rental'}}; "
            f"got {rebalance_source.REBALANCE_FLEET_TYPES!r}"
        )
        assert rebalance_source.DEPOT_FLEET_TYPES == frozenset({"delivery", "field", "public"}), (
            f"DEPOT_FLEET_TYPES must be exactly {{'delivery','field','public'}}; "
            f"got {rebalance_source.DEPOT_FLEET_TYPES!r}"
        )


# ---------------------------------------------------------------------------
# 2 — The three cache routes
# ---------------------------------------------------------------------------

@pytest.mark.no_default_admin_claims
class TestCacheRoutes:
    @pytest.mark.parametrize("route", CACHE_ROUTES)
    @pytest.mark.parametrize("fleet_id", ["flt-rental", "flt-rental-2"])
    def test_a_rental_typed_fleet_loads_its_own_view(self, tables, route, fleet_id):
        fleets, _ = tables
        with patch.object(rebalance_source, "load", side_effect=_fake_load) as load:
            code, body = _call(route, fleet_id)
        assert code == 200, body
        assert "depot_message" not in body and body.get("unavailable") is not True, body
        assert body["fleetId"] == fleet_id
        assert [c.args for c in load.call_args_list] == [(route, fleet_id)]
        assert fleets.calls == [{"Key": {"fleetId": fleet_id}, "ProjectionExpression": "fleetType"}]

    @pytest.mark.parametrize("route", CACHE_ROUTES)
    @pytest.mark.parametrize("fleet_id", _NEITHER_LIKE)
    def test_neither_fleet_stays_depot_and_loads_nothing(self, tables, route, fleet_id):
        """'Neither'-kind fleets (unknown type, absent type, absent record) get the depot
        response on all three routes and never trigger a view load (fail-closed).

        Mutation guard: removing the kind check lets these fleets through → load is called
        → assertion fails.
        """
        fleets, _ = tables
        with patch.object(rebalance_source, "load", side_effect=_fake_load) as load:
            code, body = _call(route, fleet_id)
        assert code == 200
        assert body == _depot_body(fleet_id, route), (
            f"fleet {fleet_id!r} on /{route}: expected neither-depot body, got {body!r}"
        )
        assert load.call_count == 0
        assert [c["Key"] for c in fleets.calls] == [{"fleetId": fleet_id}]

    @pytest.mark.parametrize("fleet_id", list(_DEPOT_TYPED))
    @pytest.mark.parametrize("route", ["demand", "gaps"])
    def test_depot_typed_fleet_gets_demand_message_and_loads_nothing(self, tables, route, fleet_id):
        """Depot-typed fleets (delivery/field/public) on /demand and /gaps: depot response,
        no view load (G9-D4: no demand or moves for depot fleets).

        Mutation guard: removing the gate for demand/gaps → load is called → assertion fails.
        """
        fleets, _ = tables
        with patch.object(rebalance_source, "load", side_effect=_fake_load) as load:
            code, body = _call(route, fleet_id)
        assert code == 200
        assert body == _depot_body(fleet_id, route), (
            f"fleet {fleet_id!r} on /{route}: expected demand-depot body, got {body!r}"
        )
        assert load.call_count == 0

    @pytest.mark.parametrize("fleet_id", list(_DEPOT_TYPED))
    def test_depot_typed_fleet_loads_utilization_view(self, tables, fleet_id):
        """Depot-typed fleets (delivery/field/public) load their view on /utilization (G9-D4).

        Mutation guard: if the gate still blocks depot-typed fleets on /utilization, load is
        not called and the body carries depot_message → assertion fails.
        """
        fleets, _ = tables
        with patch.object(rebalance_source, "load", side_effect=_fake_load) as load:
            code, body = _call("utilization", fleet_id)
        assert code == 200, body
        assert "depot_message" not in body, (
            f"depot-typed fleet on /utilization must not carry depot_message; got {body!r}"
        )
        assert body.get("unavailable") is not True
        assert load.call_count == 1

    @pytest.mark.parametrize("route", CACHE_ROUTES)
    def test_an_unreadable_fleet_record_is_unavailable_never_rental_or_depot(self, tables, route):
        fleets, _ = tables
        fleets.fail = True
        with patch.object(rebalance_source, "load", side_effect=_fake_load) as load:
            code, body = _call(route, "flt-rental")
        assert code == 200
        assert body == {"unavailable": True, "reason": "read_failed", "lastComputedAt": None}
        assert load.call_count == 0

    @pytest.mark.parametrize("route", ["demand", "gaps"])
    def test_rebalance_fleet_ids_is_no_longer_read_demand_gaps(self, tables, monkeypatch, route):
        # The old list named the delivery fleet but not the rental one; env var is ignored.
        monkeypatch.setenv("REBALANCE_FLEET_IDS", "flt-delivery")
        with patch.object(rebalance_source, "load", side_effect=_fake_load):
            _, depot = _call(route, "flt-delivery")
            _, rental = _call(route, "flt-rental")
        assert depot == _depot_body("flt-delivery", route)
        assert rental.get("unavailable") is not True and rental["fleetId"] == "flt-rental"

    def test_rebalance_fleet_ids_is_no_longer_read_utilization(self, tables, monkeypatch):
        # On /utilization, the delivery fleet loads its view (not a depot body).
        monkeypatch.setenv("REBALANCE_FLEET_IDS", "flt-delivery")
        with patch.object(rebalance_source, "load", side_effect=_fake_load) as load:
            _, depot = _call("utilization", "flt-delivery")
            _, rental = _call("utilization", "flt-rental")
        # Delivery is a depot-typed fleet → loads view (no depot_message).
        assert "depot_message" not in depot
        assert depot.get("unavailable") is not True
        assert rental.get("unavailable") is not True and rental["fleetId"] == "flt-rental"
        assert load.call_count == 2  # both loaded their views


# ---------------------------------------------------------------------------
# 3 — /locations
# ---------------------------------------------------------------------------

@pytest.mark.no_default_admin_claims
class TestLocationsFlag:
    @pytest.mark.parametrize("fleet_id,expected", [
        ("flt-rental", True), ("flt-rental-2", True),
        *[(f, False) for f in DEPOT_LIKE],
    ])
    def test_rebalancing_flag_follows_the_fleet_type(self, tables, fleet_id, expected):
        code, body = _call("locations", fleet_id)
        assert code == 200, body
        assert body["rebalancing"] is expected
        assert body["fleetId"] == fleet_id

    def test_an_unreadable_fleet_record_keeps_the_locations_and_says_nothing_about_rebalancing(
            self, tables, caplog):
        # The vehicle page's Location section and header read this route for every fleet;
        # a fleets-table failure must not hide the assigned location (review S1). null is
        # neither answer: the page reads anything but true as "no move history".
        fleets, _ = tables
        fleets.fail = True
        with caplog.at_level(logging.INFO):
            code, body = _call("locations", "flt-rental")
        assert code == 200, body
        assert body["rebalancing"] is None
        assert [loc["locationId"] for loc in body["locations"]] == ["loc-1"]
        assert body["locations"][0]["assignedVehicles"] == 0
        assert "rebalancing fleet type unreadable on /locations: ClientError" in caplog.text
        assert "slow down" not in caplog.text, "the exception's message must not be logged"


# ---------------------------------------------------------------------------
# 3b — Any read failure counts, not only a ClientError (review S3)
# ---------------------------------------------------------------------------

_NON_CLIENT_ERRORS = [
    pytest.param(EndpointConnectionError(endpoint_url="https://dynamodb.x"), id="connection"),
    pytest.param(ReadTimeoutError(endpoint_url="https://dynamodb.x"), id="read-timeout"),
    pytest.param(ParamValidationError(report="Invalid length for parameter TableName"), id="param"),
    pytest.param(RuntimeError("boom"), id="other"),
]


@pytest.mark.no_default_admin_claims
class TestNonClientErrorReads:
    @pytest.mark.parametrize("route", CACHE_ROUTES)
    @pytest.mark.parametrize("exc", _NON_CLIENT_ERRORS)
    def test_cache_routes_answer_read_failed(self, tables, route, exc):
        fleets, _ = tables
        fleets.fail = exc
        with patch.object(rebalance_source, "load", side_effect=_fake_load) as load:
            code, body = _call(route, "flt-rental")
        assert (code, body) == (200, {"unavailable": True, "reason": "read_failed",
                                      "lastComputedAt": None})
        assert load.call_count == 0

    @pytest.mark.parametrize("exc", _NON_CLIENT_ERRORS)
    def test_locations_says_nothing_about_rebalancing(self, tables, exc):
        fleets, _ = tables
        fleets.fail = exc
        code, body = _call("locations", "flt-rental")
        assert code == 200, body
        assert body["rebalancing"] is None
        assert body["locations"]

    @pytest.mark.parametrize("exc", _NON_CLIENT_ERRORS)
    def test_the_refresh_fails_before_any_athena_read(self, refresh_env, exc):
        result, spy, _ = _refresh(_LowLevelDdb(FLEETS, fail=exc))
        assert isinstance(result, RuntimeError)
        assert str(result) == "rebalance cache refresh failed: FleetTypeUnavailable"
        assert spy.call_count == 0


@pytest.mark.no_default_admin_claims
class TestUnsetFleetsTableName:
    """FLEETS_TABLE_NAME unset: the real boto3 Table("") fails its GetItem, which is a read
    failure (read_failed / null), never depot. Offline: the endpoint is a refused local port,
    and the GetItem fails parameter validation before any request."""

    @pytest.fixture
    def unset(self, monkeypatch):
        monkeypatch.delenv("FLEETS_TABLE_NAME", raising=False)
        monkeypatch.setattr(index, "_FLEETS_TABLE", "")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
        monkeypatch.setenv("AWS_ENDPOINT_URL_DYNAMODB", "http://127.0.0.1:9")
        monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
        # Only the fleets table name is unset; the route's other tables are fakes.
        monkeypatch.setenv("FLEET_LOCATIONS_TABLE_NAME", "cms-test-locs")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-test-vehicles")
        real_table = index._table
        other = _OtherTable()

        def _table(name):
            return real_table(name) if name == "" else other

        with patch.object(index, "_table", side_effect=_table):
            yield

    @pytest.mark.parametrize("route", CACHE_ROUTES)
    def test_cache_routes_answer_read_failed_not_depot(self, unset, route):
        with patch.object(rebalance_source, "load", side_effect=_fake_load) as load:
            code, body = _call(route, "flt-delivery")
        assert (code, body) == (200, {"unavailable": True, "reason": "read_failed",
                                      "lastComputedAt": None})
        assert load.call_count == 0

    def test_locations_says_nothing_about_rebalancing(self, unset):
        code, body = _call("locations", "flt-delivery")
        assert code == 200, body
        assert body["rebalancing"] is None


# ---------------------------------------------------------------------------
# 4 — Another tenant's fleet: unreachable, and not probed
# ---------------------------------------------------------------------------

@pytest.mark.no_default_admin_claims
class TestTenantIsolation:
    _OPERATOR = {"cognito:groups": "fleet-operator", "custom:fleetIds": "flt-delivery"}

    @pytest.mark.parametrize("route", (*CACHE_ROUTES, "locations"))
    def test_another_fleet_is_403_whatever_its_type_and_its_record_is_not_read(self, tables, route):
        fleets, other = tables
        with patch.object(rebalance_source, "load", side_effect=_fake_load) as load:
            rental = _call(route, "flt-rental", self._OPERATOR)
            missing = _call(route, "flt-missing", self._OPERATOR)
            depot = _call(route, "flt-field", self._OPERATOR)
        assert rental[0] == 403
        assert rental == missing == depot, "the answer must not say whether the fleet exists or is rental"
        assert fleets.calls == []
        assert other.calls == []
        assert load.call_count == 0

    @pytest.mark.parametrize("route", ["demand", "gaps"])
    def test_the_operator_still_reads_its_own_fleet_demand_gaps(self, tables, route):
        fleets, _ = tables
        with patch.object(rebalance_source, "load", side_effect=_fake_load):
            code, body = _call(route, "flt-delivery", self._OPERATOR)
        assert (code, body) == (200, _depot_body("flt-delivery", route))
        assert [c["Key"] for c in fleets.calls] == [{"fleetId": "flt-delivery"}]

    def test_the_operator_reads_own_depot_typed_fleet_on_utilization(self, tables):
        """On /utilization a depot-typed fleet loads its view, not a depot body."""
        fleets, _ = tables
        with patch.object(rebalance_source, "load", side_effect=_fake_load) as load:
            code, body = _call("utilization", "flt-delivery", self._OPERATOR)
        assert code == 200, body
        assert "depot_message" not in body
        assert body.get("unavailable") is not True
        assert load.call_count == 1


# ---------------------------------------------------------------------------
# 5 — The daily refresh builds views only for rental-typed fleets
# ---------------------------------------------------------------------------

_NOW = datetime.datetime(2026, 10, 21, 6, 40, tzinfo=datetime.timezone.utc)


def _run_query(sql, **_kw):
    return []


class _LowLevelDdb:
    """dynamodb client: GetItem on the fleets table (low-level shape), Query on locations."""

    def __init__(self, records: dict, *, fail: bool | BaseException = False):
        self.records = records
        self.fail = fail
        self.get_calls: list[dict] = []

    def get_item(self, **kw):
        self.get_calls.append(kw)
        if isinstance(self.fail, BaseException):
            raise self.fail
        if self.fail:
            raise ClientError({"Error": {"Code": "InternalServerError", "Message": "x"}}, "GetItem")
        if kw.get("TableName") != FLEETS_TABLE:
            raise AssertionError(f"GetItem on an unexpected table: {kw.get('TableName')!r}")
        fid = kw["Key"]["fleetId"]["S"]
        rec = self.records.get(fid)
        if rec is None:
            return {}
        item = {"fleetId": {"S": fid}}
        ft = rec.get("fleetType")
        if isinstance(ft, str):
            item["fleetType"] = {"S": ft}
        elif isinstance(ft, int):
            item["fleetType"] = {"N": str(ft)}
        return {"Item": item}

    def query(self, **kw):
        fid = kw["ExpressionAttributeValues"][":fid"]["S"]
        return {"Items": [{"fleetId": {"S": fid}, "locationId": {"S": "loc-a"},
                           "locationName": {"S": f"Loc {fid}"}, "metro": {"S": "M"},
                           "district": {"S": "d"}, "locationType": {"S": "airport"}}]}


class _Session:
    def __init__(self, ddb):
        self.ddb = ddb

    def client(self, svc, **_kw):
        return self.ddb


# vin -> (vehicleId, fleetId), as _scan_vehicles_dedup_map returns it.
_VEHICLES = {
    "VIN01": ("v1", "flt-rental"), "VIN02": ("v2", "flt-rental"),
    "VIN03": ("v3", "flt-delivery"), "VIN04": ("v4", "flt-untyped"),
    "VIN05": ("v5", "flt-unknown"), "VIN06": ("v6", "flt-missing"),
    "VIN07": ("v7", ""), "VIN08": (None, "flt-field"),
}


@pytest.fixture
def refresh_env(monkeypatch):
    monkeypatch.setenv("ADP_STAGE", "stg-ft")
    monkeypatch.setenv("ATHENA_WORKGROUP", "fi-wg")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://b/fi/")
    monkeypatch.setenv("ADP_REGION", "us-east-1")
    monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-test-vehicles")
    monkeypatch.setenv("FLEET_LOCATIONS_TABLE_NAME", "cms-test-locs")
    monkeypatch.setenv("FLEETS_TABLE_NAME", FLEETS_TABLE)


def _refresh(ddb, vehicles=_VEHICLES, run_query=_run_query):
    s3 = FakeS3()
    with patch("boto3.session.Session", return_value=_Session(ddb)), \
         patch.object(index, "_scan_vehicles_dedup_map", return_value=dict(vehicles)), \
         patch.object(adp_source, "_require_stage", return_value="stg-ft"), \
         patch.object(adp_source, "run_query", side_effect=run_query), \
         patch.object(lifecycle_cache, "_client", lambda _c: s3), \
         patch.object(lifecycle_cache, "utcnow", lambda: _NOW), \
         patch.object(index, "_utcnow", lambda: _NOW), \
         patch.object(rebalance_refresh, "refresh_rebalance_cache",
                      wraps=rebalance_refresh.refresh_rebalance_cache) as spy:
        try:
            result = index._refresh_rebalance_cache()
        except RuntimeError as exc:
            result = exc
    return result, spy, s3


class TestRefreshFleets:
    def test_views_are_built_for_rental_and_depot_typed_fleets(self, refresh_env):
        """Rental fleets get all 4 views; depot fleets get only utilization (G9-D4)."""
        ddb = _LowLevelDdb(FLEETS)
        result, spy, _ = _refresh(ddb)
        assert not isinstance(result, Exception), result
        assert spy.call_args.kwargs["fleet_ids"] == ["flt-rental"]
        assert spy.call_args.kwargs["depot_fleet_ids"] == ["flt-delivery", "flt-field"]
        # The result names all built fleets (rental + depot).
        assert sorted(result["fleets"]) == sorted(["flt-rental", "flt-delivery", "flt-field"])

    def test_depot_only_vehicles_builds_depot_views_not_no_rebalance_fleets(self, refresh_env):
        """W-c2-5 / B16 guard: with vehicles only in depot fleets, the refresh builds their
        views and returns status='refreshed', not 'no_rebalance_fleets'.

        B16 mutant: ``if not fleet_ids and not depot_fleet_ids:`` → ``if not fleet_ids:``.
        With fleet_ids=[] (no rental fleet) the mutant returns no_rebalance_fleets and
        never calls refresh_rebalance_cache.  The spy call_count check catches it.
        """
        # Only VIN03 (flt-delivery) and VIN08 (flt-field) have depot-kind fleet IDs.
        vehicles = {"VIN03": ("v3", "flt-delivery"), "VIN08": (None, "flt-field")}
        athena_reads: list[str] = []
        result, spy, _ = _refresh(
            _LowLevelDdb(FLEETS),
            vehicles,
            run_query=lambda sql, **_kw: athena_reads.append(sql) or [],
        )
        assert not isinstance(result, Exception), result
        # spy was called (depot views built, not short-circuited)
        assert spy.call_count == 1, (
            f"_refresh_rebalance_cache must call refresh_rebalance_cache once; "
            f"got {spy.call_count} (B16: mutant returns no_rebalance_fleets)"
        )
        assert spy.call_args.kwargs["fleet_ids"] == [], (
            "no rental fleet: fleet_ids must be []"
        )
        assert sorted(spy.call_args.kwargs["depot_fleet_ids"]) == ["flt-delivery", "flt-field"], (
            f"both depot fleet IDs must be passed; "
            f"got {spy.call_args.kwargs['depot_fleet_ids']!r}"
        )
        # Exactly one Athena read: the depot utilization read (no rental reads with S2).
        assert len(athena_reads) == 1, (
            f"depot-only run must make exactly 1 Athena read; made {len(athena_reads)}: {athena_reads!r}"
        )
        assert "depot_utilization_daily" in athena_reads[0], (
            "the one read must be the depot utilization read"
        )
        assert result.get("status") == "refreshed", (
            f"depot-only run with a successful depot read must return 'refreshed'; "
            f"got {result.get('status')!r}"
        )
        assert sorted(result.get("fleets", [])) == ["flt-delivery", "flt-field"], (
            f"result fleets must list both depot IDs; got {result.get('fleets')!r}"
        )

    def test_two_rental_fleets_both_get_views_in_a_stable_order(self, refresh_env):
        ddb = _LowLevelDdb(FLEETS)
        vehicles = {**_VEHICLES, "VIN09": ("v9", "flt-rental-2")}
        result, spy, _ = _refresh(ddb, vehicles)
        assert not isinstance(result, Exception), result
        assert spy.call_args.kwargs["fleet_ids"] == ["flt-rental", "flt-rental-2"]

    def test_each_fleet_with_vehicles_is_looked_up_once_by_its_own_key(self, refresh_env):
        ddb = _LowLevelDdb(FLEETS)
        _refresh(ddb)
        keys = sorted(c["Key"]["fleetId"]["S"] for c in ddb.get_calls)
        assert keys == sorted({"flt-rental", "flt-delivery", "flt-untyped", "flt-unknown",
                               "flt-missing", "flt-field"})
        assert all(c["TableName"] == FLEETS_TABLE for c in ddb.get_calls)
        assert all(c["ProjectionExpression"] == "fleetType" for c in ddb.get_calls)

    def test_rebalance_fleet_ids_is_no_longer_read(self, refresh_env, monkeypatch):
        monkeypatch.setenv("REBALANCE_FLEET_IDS", "flt-delivery,flt-field")
        result, spy, _ = _refresh(_LowLevelDdb(FLEETS))
        assert not isinstance(result, Exception), result
        assert spy.call_args.kwargs["fleet_ids"] == ["flt-rental"]

    def test_the_chosen_fleets_are_logged(self, refresh_env, caplog):
        with caplog.at_level(logging.INFO):
            _refresh(_LowLevelDdb(FLEETS))
        # G9-D4: log message includes rental count, depot count, and total with vehicles.
        assert "rebalance refresh fleets: 1 rental, 2 depot of 6 with vehicles" in caplog.text

    def test_no_rebalance_fleets_runs_no_athena_query_when_only_neither_kind(
            self, refresh_env, capsys, caplog):
        """Only 'neither'-kind vehicles (no rental, no depot): no athena query, status no_rebalance_fleets.

        G9-D4: 'no_rebalance_fleets' only when NEITHER rental NOR depot fleet has vehicles.
        """
        _DEPOT_FLEET_IDS = frozenset({"flt-delivery", "flt-field", "flt-public"})
        vehicles = {k: v for k, v in _VEHICLES.items()
                    if v[1] != "flt-rental" and v[1] not in _DEPOT_FLEET_IDS}
        athena_reads: list[str] = []
        with caplog.at_level(logging.INFO):
            result, spy, s3 = _refresh(_LowLevelDdb(FLEETS), vehicles,
                                       run_query=lambda sql, **_kw: athena_reads.append(sql) or [])
        assert result == {"status": "no_rebalance_fleets", "computedAt": _NOW.isoformat(),
                          "fleets": []}
        assert spy.call_count == 0 and athena_reads == []
        # Nothing to build is a complete refresh: the stale alarm stays quiet.
        recs = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if "CloudWatchMetrics" in ln]
        assert len(recs) == 1
        assert recs[0][rebalance_refresh.METRIC_REBALANCE_REFRESH_SUCCEEDED] == 1
        assert recs[0][rebalance_refresh.METRIC_REBALANCE_REFRESH_FAILED] == 0

    def test_an_unreadable_fleet_record_fails_the_refresh_before_any_athena_read(self, refresh_env, capsys):
        ddb = _LowLevelDdb(FLEETS, fail=True)
        result, spy, s3 = _refresh(ddb)
        assert isinstance(result, RuntimeError)
        assert str(result) == "rebalance cache refresh failed: FleetTypeUnavailable"
        assert spy.call_count == 0, "no views may be built on a guessed fleet list"
        recs = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if "CloudWatchMetrics" in ln]
        assert len(recs) == 1
        assert recs[0][rebalance_refresh.METRIC_REBALANCE_REFRESH_SUCCEEDED] == 0
        assert recs[0][rebalance_refresh.METRIC_REBALANCE_REFRESH_FAILED] == 1


# ---------------------------------------------------------------------------
# 6 — The old list is gone from the Lambda and its stack
# ---------------------------------------------------------------------------

def test_rebalance_fleet_ids_is_gone_from_the_lambda_and_the_stack():
    import pathlib
    root = pathlib.Path(_REPO_ROOT)
    sources = [p for p in (root / "services" / "fleet_intelligence").glob("*.py")]
    sources.append(root / "deployment" / "stacks" / "ui_stack.py")
    assert len(sources) > 10
    hits = [str(p.relative_to(root)) for p in sources
            if "REBALANCE_FLEET_IDS" in p.read_text() or "rebalanceFleetIds" in p.read_text()]
    assert hits == []


class TestRentalOnlyRead:
    def test_rental_only_run_makes_exactly_four_athena_reads(self, refresh_env):
        """S2 index-level: a rental-only run makes exactly four Athena reads, no depot read.

        Covers W8b's 'skipped when no depot fleet' rule: reverting the S2 guard to always
        run the depot read would make len(reads) == 5 → assertion fails.
        """
        athena_reads: list[str] = []
        vehicles = {"VIN01": ("v1", "flt-rental")}  # only rental vehicle, no depot
        result, spy, _ = _refresh(
            _LowLevelDdb(FLEETS), vehicles,
            run_query=lambda sql, **_kw: athena_reads.append(sql) or [],
        )
        assert not isinstance(result, Exception), result
        assert len(athena_reads) == 4, (
            f"rental-only run must make exactly 4 Athena reads; "
            f"made {len(athena_reads)}: {athena_reads!r}"
        )
        assert all("depot_utilization_daily" not in sql for sql in athena_reads), (
            "rental-only run must not read the depot view"
        )
