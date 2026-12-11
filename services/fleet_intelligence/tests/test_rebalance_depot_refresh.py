# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""9.2 depot fleet refresh: _SQL_DEPOT_UTILIZATION, partition_fleet_kinds,
build_depot_util_view, and refresh_rebalance_cache with depot fleets.

Design: G9-D4 (group9-notes.md).

RED-phase: these tests fail before item 2 is implemented because:
  - rebalance_refresh._SQL_DEPOT_UTILIZATION does not exist
  - rebalance_refresh.build_depot_util_view does not exist
  - rebalance_source.partition_fleet_kinds does not exist
  - build_views does not add 'basis' to the utilization view body
  - refresh_rebalance_cache has no depot_fleet_ids parameter
"""
from __future__ import annotations

import datetime
import re
from unittest.mock import patch

import pytest

from services.fleet_intelligence import adp_source, rebalance_refresh, rebalance_source

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

_COMPUTED = "2026-10-22T06:40:00+00:00"

_LOCATIONS_RENTAL = [
    {"locationId": "loc-r", "locationName": "Rental Hub", "metro": "Metro-R",
     "district": "D-R", "locationType": "airport"},
]
_LOCATIONS_DEPOT = [
    {"locationId": "loc-d", "locationName": "Depot Hub", "metro": "Metro-D",
     "district": "D-D", "locationType": "depot"},
]

# A utilization row that belongs to the rental fleet's location.
_RENTAL_UTIL_ROW_RAW = {
    "vin": "REN001", "location_id": "loc-r", "last_day": "2026-10-21",
    "on_rent_h_1": "2.0", "avail_h_1": "8.0",
    "on_rent_h_7": "14.0", "avail_h_7": "56.0",
    "on_rent_h_30": "60.0", "avail_h_30": "240.0",
    "on_rent_last": "2.0", "avail_last": "8.0",
}
# A utilization row that belongs to the depot fleet's location.
# W3: depot SQL selects fleet_id so build_depot_util_view can isolate rows per fleet.
_DEPOT_UTIL_ROW_RAW = {
    "vin": "DEP001", "location_id": "loc-d", "fleet_id": "flt-delivery",
    "last_day": "2026-10-21",
    "on_rent_h_1": "3.0", "avail_h_1": "6.0",
    "on_rent_h_7": "21.0", "avail_h_7": "42.0",
    "on_rent_h_30": "90.0", "avail_h_30": "180.0",
    "on_rent_last": "3.0", "avail_last": "6.0",
}

_RENTAL_ROW = rebalance_refresh.parse_utilization_row(_RENTAL_UTIL_ROW_RAW)
_DEPOT_ROW = rebalance_refresh.parse_utilization_row(_DEPOT_UTIL_ROW_RAW)


# ---------------------------------------------------------------------------
# 1 — _SQL_DEPOT_UTILIZATION constant (G9-D4 fifth Athena read)
# ---------------------------------------------------------------------------

class TestDepotSql:
    def test_depot_utilization_sql_exists(self):
        assert hasattr(rebalance_refresh, "_SQL_DEPOT_UTILIZATION"), (
            "rebalance_refresh must define _SQL_DEPOT_UTILIZATION"
        )

    def test_depot_sql_reads_from_depot_utilization_daily(self):
        sql = rebalance_refresh._SQL_DEPOT_UTILIZATION.format(stage="staging")
        assert "adp_staging_fleet_rebalance.depot_utilization_daily" in sql, (
            "_SQL_DEPOT_UTILIZATION must read from adp_{stage}_fleet_rebalance.depot_utilization_daily; "
            f"got:\n{sql[:300]}"
        )

    def test_depot_sql_selects_trip_hours_as_on_rent_hours(self):
        """G9-D4: depot SQL must alias trip_hours so the same parser works for both views."""
        sql = rebalance_refresh._SQL_DEPOT_UTILIZATION.lower()
        assert "trip_hours" in sql, "_SQL_DEPOT_UTILIZATION must reference trip_hours"
        assert "on_rent_hours" in sql, "_SQL_DEPOT_UTILIZATION must alias to on_rent_hours"
        assert "trip_hours as on_rent_hours" in sql or "trip_hours  as on_rent_hours" in sql or \
               "trip_hours\nas on_rent_hours" in sql, (
            "_SQL_DEPOT_UTILIZATION must alias trip_hours AS on_rent_hours"
        )

    def test_depot_sql_no_spark_only_functions(self):
        sql = rebalance_refresh._SQL_DEPOT_UTILIZATION
        lower = sql.lower()
        assert "unix_timestamp" not in lower, "unix_timestamp is Spark-only"
        two_arg = re.findall(r"date_add\s*\(\s*[^'(]", sql, re.IGNORECASE)
        assert not two_arg, f"2-arg date_add found (Spark-only): {two_arg}"

    def test_depot_sql_uses_correct_database(self):
        sql = rebalance_refresh._SQL_DEPOT_UTILIZATION.format(stage="staging")
        assert "adp_staging_fleet_rebalance." in sql, "Must use adp_{stage}_fleet_rebalance"
        assert "adp_staging_vehicle_utilization_daily" not in sql, (
            "Must NOT read vehicle_utilization_daily (rental-only view)"
        )

    def test_depot_sql_equals_rental_sql_after_intended_substitutions(self):
        """W8a: _SQL_DEPOT_UTILIZATION must equal _SQL_UTILIZATION after exactly the five
        intended substitutions. Any accidental divergence (wrong window, missing alias,
        extra table) is caught here.

        Mutation guard for B1: if the depot SQL reads vehicle_utilization_daily instead of
        depot_utilization_daily, the equality fails (catches the B1 survival case).
        Mutation guard for B2: if the 30-day window changes to 7 days, the equality fails.
        """
        sql_u = rebalance_refresh._SQL_UTILIZATION
        sql_d = rebalance_refresh._SQL_DEPOT_UTILIZATION
        # The five intended substitutions from the rental SQL to the depot SQL:
        expected = (
            sql_u
            # 1. table name (appears in both last_day CTE and base CTE FROM)
            .replace("adp_{stage}_fleet_rebalance.vehicle_utilization_daily",
                     "adp_{stage}_fleet_rebalance.depot_utilization_daily")
            # 2. on_rent_hours alias: u.on_rent_hours → u.trip_hours AS on_rent_hours
            .replace("u.on_rent_hours, u.available_hours",
                     "u.trip_hours AS on_rent_hours, u.available_hours")
            # 3. fleet_id added to base CTE SELECT (W3: location_id isolation)
            .replace("u.vin, u.location_id, u.snapshot_date,",
                     "u.vin, u.fleet_id, u.location_id, u.snapshot_date,")
            # 4. fleet_id added to outer SELECT
            .replace("SELECT vin, location_id, last_day,",
                     "SELECT vin, location_id, fleet_id, last_day,")
            # 5. fleet_id added to GROUP BY
            .replace("GROUP BY vin, location_id, last_day",
                     "GROUP BY vin, location_id, fleet_id, last_day")
        )
        assert sql_d == expected, (
            "_SQL_DEPOT_UTILIZATION must equal _SQL_UTILIZATION after exactly the five "
            "intended substitutions (table name, trip_hours alias, fleet_id in base "
            "SELECT/outer SELECT/GROUP BY)"
        )
        assert "vehicle_utilization_daily" not in sql_d, (
            "_SQL_DEPOT_UTILIZATION must NOT reference vehicle_utilization_daily anywhere "
            "(guards B1: last_day CTE reading from the wrong view)"
        )


# ---------------------------------------------------------------------------
# 2 — partition_fleet_kinds in rebalance_source (one DDB call per fleet)
# ---------------------------------------------------------------------------

class _LowLevelDdbPartition:
    _RECORDS = {
        "flt-rental":   {"fleetType": {"S": "rental"}},
        "flt-delivery": {"fleetType": {"S": "delivery"}},
        "flt-field":    {"fleetType": {"S": "field"}},
        "flt-public":   {"fleetType": {"S": "public"}},
        "flt-untyped":  {},
        "flt-unknown":  {"fleetType": {"S": "car share"}},
    }

    def __init__(self):
        self.calls = []

    def get_item(self, **kw):
        self.calls.append(kw)
        fid = kw["Key"]["fleetId"]["S"]
        rec = self._RECORDS.get(fid)
        if rec is None:
            return {}
        return {"Item": rec}


class TestPartitionFleetKinds:
    def test_partition_fleet_kinds_exists(self):
        assert hasattr(rebalance_source, "partition_fleet_kinds"), (
            "rebalance_source must define partition_fleet_kinds"
        )

    def test_returns_rental_and_depot_lists(self):
        ddb = _LowLevelDdbPartition()
        fleet_ids = ["flt-rental", "flt-delivery", "flt-field", "flt-public",
                     "flt-untyped", "flt-unknown"]
        rental, depot = rebalance_source.partition_fleet_kinds(ddb, "fleets-t", fleet_ids)
        assert rental == ["flt-rental"]
        assert sorted(depot) == ["flt-delivery", "flt-field", "flt-public"]

    def test_one_call_per_fleet(self):
        ddb = _LowLevelDdbPartition()
        fleet_ids = ["flt-rental", "flt-delivery", "flt-untyped"]
        rebalance_source.partition_fleet_kinds(ddb, "fleets-t", fleet_ids)
        assert len(ddb.calls) == 3

    def test_neither_kind_excluded_from_both_lists(self):
        ddb = _LowLevelDdbPartition()
        rental, depot = rebalance_source.partition_fleet_kinds(
            ddb, "fleets-t", ["flt-untyped", "flt-unknown"])
        assert rental == [] and depot == []

    def test_raises_fleet_type_unavailable_on_error(self):
        class _FailDdb:
            def get_item(self, **kw):
                raise RuntimeError("boom")

        with pytest.raises(rebalance_source.FleetTypeUnavailable):
            rebalance_source.partition_fleet_kinds(_FailDdb(), "t", ["flt-x"])


# ---------------------------------------------------------------------------
# 3 — build_views adds basis="on_rent" to rental utilization view
# ---------------------------------------------------------------------------

class TestBuildViewsRentalBasis:
    def test_rental_utilization_view_has_basis_on_rent(self):
        """build_views must include 'basis': 'on_rent' in the utilization view body (G9-D4)."""
        views = rebalance_refresh.build_views(
            fleet_id="flt-rental",
            locations=_LOCATIONS_RENTAL,
            util_rows=[_RENTAL_ROW],
            demand_rows=[],
            gap_rows=[],
            outcome_rows=[],
            vehicle_ids={},
            computed_iso=_COMPUTED,
        )
        util_body = next(b for _, s, b in views if s["dataset"] == "utilization")
        assert "basis" in util_body, (
            "rental utilization view must carry 'basis' field (G9-D4)"
        )
        assert util_body["basis"] == "on_rent", (
            f"rental utilization view basis must be 'on_rent'; got {util_body['basis']!r}"
        )


# ---------------------------------------------------------------------------
# 4 — build_depot_util_view: exactly one view, basis="trips", no demand/gaps/outcomes
# ---------------------------------------------------------------------------

class TestBuildDepotUtilView:
    def test_build_depot_util_view_exists(self):
        assert hasattr(rebalance_refresh, "build_depot_util_view"), (
            "rebalance_refresh must define build_depot_util_view"
        )

    def test_returns_exactly_one_view(self):
        """A depot fleet gets exactly one view (utilization), not 4 (G9-D4)."""
        result = rebalance_refresh.build_depot_util_view(
            fleet_id="flt-delivery",
            locations=_LOCATIONS_DEPOT,
            util_rows=[_DEPOT_ROW],
            vehicle_ids={},
            computed_iso=_COMPUTED,
        )
        # result may be a list with 1 item, or a single (name, scope, body) tuple
        if isinstance(result, list):
            assert len(result) == 1, f"depot view must be exactly 1, got {len(result)}"
            name, scope, body = result[0]
        else:
            name, scope, body = result
        assert scope["dataset"] == "utilization", (
            f"depot view dataset must be 'utilization'; got {scope['dataset']!r}"
        )

    def test_depot_view_has_basis_trips(self):
        result = rebalance_refresh.build_depot_util_view(
            fleet_id="flt-delivery",
            locations=_LOCATIONS_DEPOT,
            util_rows=[_DEPOT_ROW],
            vehicle_ids={},
            computed_iso=_COMPUTED,
        )
        if isinstance(result, list):
            _, _, body = result[0]
        else:
            _, _, body = result
        assert body.get("basis") == "trips", (
            f"depot utilization view must have basis='trips'; got {body.get('basis')!r}"
        )

    def test_no_demand_gaps_outcomes_for_depot(self):
        """Mutation guard: if demand/gaps/outcomes views are added for depot, this fails."""
        result = rebalance_refresh.build_depot_util_view(
            fleet_id="flt-delivery",
            locations=_LOCATIONS_DEPOT,
            util_rows=[_DEPOT_ROW],
            vehicle_ids={},
            computed_iso=_COMPUTED,
        )
        views = result if isinstance(result, list) else [result]
        datasets = {scope["dataset"] for _, scope, _ in views}
        assert datasets == {"utilization"}, (
            f"depot fleet must have ONLY the utilization view; got datasets={datasets!r}"
        )

    def test_depot_row_appears_in_depot_view(self):
        result = rebalance_refresh.build_depot_util_view(
            fleet_id="flt-delivery",
            locations=_LOCATIONS_DEPOT,
            util_rows=[_DEPOT_ROW],
            vehicle_ids={},
            computed_iso=_COMPUTED,
        )
        _, _, body = result[0] if isinstance(result, list) else result
        loc_7 = body.get("location", {}).get("7", [])
        assert any(r.get("locationId") == "loc-d" for r in loc_7), (
            "depot fleet's utilization view must include the depot's location row"
        )


# ---------------------------------------------------------------------------
# 5 — Cross-fleet isolation: depot rows never enter rental views and vice versa
# ---------------------------------------------------------------------------

class TestCrossFleetIsolation:
    def test_depot_row_does_not_enter_rental_view(self):
        """A depot-location row must be invisible in the rental fleet's utilization view.

        Mutation guard: removing the location filter in build_views would include loc-d
        in the rental view → assertion fails.
        """
        views = rebalance_refresh.build_views(
            fleet_id="flt-rental",
            locations=_LOCATIONS_RENTAL,         # only loc-r
            util_rows=[_RENTAL_ROW, _DEPOT_ROW], # both rows, but loc-d is not in _LOCATIONS_RENTAL
            demand_rows=[],
            gap_rows=[],
            outcome_rows=[],
            vehicle_ids={},
            computed_iso=_COMPUTED,
        )
        util_body = next(b for _, s, b in views if s["dataset"] == "utilization")
        for window_rows in util_body["location"].values():
            assert all(r.get("locationId") != "loc-d" for r in window_rows), (
                "depot row (loc-d) must NOT appear in rental fleet's location dimension"
            )
        for window_rows in util_body["vehicle"].values():
            assert all(r.get("vin") != "DEP001" for r in window_rows), (
                "depot VIN must NOT appear in rental fleet's vehicle dimension"
            )

    def test_rental_row_does_not_enter_depot_view(self):
        """A rental-location row must be invisible in the depot fleet's utilization view.

        S-c2-1 / B4r-depot-location-filter-dropped mutation guard: the rental row is given
        the depot fleet's fleet_id so it passes the fleet filter; only the location filter
        (loc-r is not in the depot's location set) keeps it out.  Without the location
        filter, the rental row would enter the view and both assertions below would fail.
        """
        # Give the rental row the depot fleet's fleet_id so the fleet filter alone
        # does not exclude it; the location filter (loc-r ∉ {loc-d}) must do so.
        rental_row_with_depot_fleet_id = rebalance_refresh.parse_utilization_row(
            {**_RENTAL_UTIL_ROW_RAW, "fleet_id": "flt-delivery"}
        )
        result = rebalance_refresh.build_depot_util_view(
            fleet_id="flt-delivery",
            locations=_LOCATIONS_DEPOT,          # only loc-d
            util_rows=[rental_row_with_depot_fleet_id, _DEPOT_ROW],
            vehicle_ids={},
            computed_iso=_COMPUTED,
        )
        _, _, body = result[0] if isinstance(result, list) else result
        for window_rows in body.get("location", {}).values():
            assert all(r.get("locationId") != "loc-r" for r in window_rows), (
                "rental row (loc-r) must NOT appear in depot fleet's location dimension"
            )
        for window_rows in body.get("vehicle", {}).values():
            assert all(r.get("vin") != "REN001" for r in window_rows), (
                "rental VIN must NOT appear in depot fleet's vehicle dimension"
            )


# ---------------------------------------------------------------------------
# 6 — refresh_rebalance_cache: depot_fleet_ids, partial status, depot-only run
# ---------------------------------------------------------------------------

@pytest.fixture
def env_vars(monkeypatch):
    monkeypatch.setenv("ADP_STAGE", "staging")
    monkeypatch.setenv("ATHENA_WORKGROUP", "fi-wg")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://b/fi/")


def _no_rows(sql, **_kw):
    return []


class _RecordingPublish:
    def __init__(self):
        self.calls = []

    def __call__(self, fleet_ids, views):
        self.calls.append((list(fleet_ids), list(views)))


class TestRefreshWithDepot:
    def test_refresh_accepts_depot_fleet_ids(self, env_vars):
        """refresh_rebalance_cache must accept depot_fleet_ids, publish the depot view,
        and return status='refreshed' when all reads succeed (G9-D4 / S-c2-4).

        W8c: previously swallowed all non-TypeError exceptions, so it passed even when the
        function ran completely wrong.  Now asserts the result status and that the depot
        fleet's utilization view with basis='trips' was published.
        """
        # _run patches adp_source.run_query to return [], so all reads succeed with empty results.
        result, pub = self._run(
            fleet_ids=["flt-rental"],
            depot_fleet_ids=["flt-delivery"],
        )
        assert isinstance(result, dict), (
            f"refresh_rebalance_cache must return a dict when depot_fleet_ids is passed; "
            f"got {result!r}"
        )
        assert result.get("status") == "refreshed", (
            f"status must be 'refreshed' when all reads succeed; got {result.get('status')!r}"
        )
        # The depot fleet must have exactly one view published (utilization, basis=trips).
        all_views = [v for _fids, views in pub.calls for v in views]
        depot_util = next(
            (body for _, scope, body in all_views
             if scope.get("fleetId") == "flt-delivery" and scope.get("dataset") == "utilization"),
            None,
        )
        assert depot_util is not None, (
            "refresh must publish a utilization view for the depot fleet"
        )
        assert depot_util.get("basis") == "trips", (
            f"depot utilization view must have basis='trips'; got {depot_util.get('basis')!r}"
        )

    def _run(self, *, fleet_ids=None, depot_fleet_ids=None, run_query=_no_rows,
             ddb_query=None, env_vars_fixture=None):
        """Helper: call refresh_rebalance_cache and return (result, publish)."""
        from services.fleet_intelligence.tests._views import FakeS3
        from unittest.mock import patch

        pub = _RecordingPublish()
        now = datetime.datetime(2026, 10, 22, 6, 40, tzinfo=datetime.timezone.utc)

        class _FakeAthenaDdb:
            def query(self, **kw):
                fid = kw["ExpressionAttributeValues"][":fid"]["S"]
                return {"Items": [
                    {"fleetId": {"S": fid}, "locationId": {"S": f"loc-{fid}"},
                     "locationName": {"S": fid}, "metro": {"S": "M"},
                     "district": {"S": "D"}, "locationType": {"S": "depot"}},
                ]}

        ddb = _FakeAthenaDdb()
        with patch.object(adp_source, "_require_stage", return_value="staging"), \
             patch.object(adp_source, "run_query", side_effect=run_query):
            result = rebalance_refresh.refresh_rebalance_cache(
                athena_client=object(),
                ddb_client=ddb,
                fleet_ids=list(fleet_ids or []),
                depot_fleet_ids=list(depot_fleet_ids or []),
                locations_table="locs-t",
                vehicles_map={},
                now=now,
                publish=pub,
            )
        return result, pub

    def test_depot_fleet_gets_only_utilization_view_in_publish(self, env_vars):
        """A depot fleet with vehicles publishes exactly one view (utilization)."""
        result, pub = self._run(
            fleet_ids=[],
            depot_fleet_ids=["flt-delivery"],
        )
        assert pub.calls, "publish must have been called for a depot fleet"
        all_views = [v for _fids, views in pub.calls for v in views]
        depot_datasets = {scope["dataset"] for _, scope, _ in all_views
                          if scope.get("fleetId") == "flt-delivery"}
        assert depot_datasets == {"utilization"}, (
            f"depot fleet must publish only utilization; got {depot_datasets!r}"
        )

    def test_depot_view_has_basis_trips_in_publish(self, env_vars):
        """The published depot utilization view must carry basis='trips'."""
        _, pub = self._run(fleet_ids=[], depot_fleet_ids=["flt-delivery"])
        all_views = [v for _fids, views in pub.calls for v in views]
        depot_util = next(
            (body for _, scope, body in all_views
             if scope.get("fleetId") == "flt-delivery" and scope.get("dataset") == "utilization"),
            None,
        )
        assert depot_util is not None, "depot utilization view must be published"
        assert depot_util.get("basis") == "trips", (
            f"depot utilization view must have basis='trips'; got {depot_util.get('basis')!r}"
        )

    def test_depot_read_failing_leaves_rental_views_published_partial_status(self, env_vars):
        """The depot Athena read failing independently must not prevent rental views
        from being published; the overall status is 'partial' (G9-D4).

        Mutation guard: if depot failure cascades to rental, rental views are absent →
        pub.calls is empty → assertion fails.
        """
        calls = []

        def _run_query(sql, **_kw):
            calls.append(sql)
            # Fail the depot utilization read, pass the others.
            if "depot_utilization_daily" in sql:
                raise RuntimeError("depot Athena failure")
            return []

        result, pub = self._run(
            fleet_ids=["flt-rental"],
            depot_fleet_ids=["flt-delivery"],
            run_query=_run_query,
        )
        assert result["status"] == "partial", (
            f"depot read failure with rental success must give 'partial' status; "
            f"got {result['status']!r}"
        )
        # Rental views must still be published.
        all_views = [v for _fids, views in pub.calls for v in views]
        rental_fleet_ids = {scope.get("fleetId") for _, scope, _ in all_views}
        assert "flt-rental" in rental_fleet_ids, (
            "rental views must be published even when the depot read fails"
        )

    def test_only_depot_fleets_still_builds_views(self, env_vars):
        """A refresh with only depot fleets (no rental fleet) still publishes depot views
        (G9-D4: 'a refresh with only depot fleets still builds them').
        """
        result, pub = self._run(fleet_ids=[], depot_fleet_ids=["flt-delivery"])
        assert not isinstance(result, Exception), f"only-depot refresh must not raise: {result}"
        all_views = [v for _fids, views in pub.calls for v in views]
        assert any(scope.get("fleetId") == "flt-delivery" for _, scope, _ in all_views), (
            "a depot-only refresh must publish depot views"
        )

    def test_published_fleets_list_covers_both_rental_and_depot(self, env_vars):
        """The publish call covers both rental and depot fleet IDs (G9-D4).

        W-c2-4 / B7 mutation guard: the rental loop must iterate over rental IDs only.
        If it iterated over rental+depot IDs, the depot fleet would receive demand/gaps/
        outcomes views in addition to its trips-utilization view.  Rental reads succeed
        (empty rows via _no_rows) so the 'ok' flags are True and the rental-loop views
        for flt-delivery would be included.
        """
        result, pub = self._run(
            fleet_ids=["flt-rental"],
            depot_fleet_ids=["flt-delivery"],
        )
        assert pub.calls, "publish must have been called"
        # The fleet_ids passed to publish should include both rental and depot.
        published_fleet_ids = set()
        for fleet_ids_arg, _ in pub.calls:
            published_fleet_ids.update(fleet_ids_arg)
        assert "flt-rental" in published_fleet_ids and "flt-delivery" in published_fleet_ids, (
            f"publish must receive both rental and depot fleet IDs; got {published_fleet_ids!r}"
        )
        # W-c2-4: the depot fleet must publish exactly one view (utilization, basis=trips).
        all_views = [v for _fids, views in pub.calls for v in views]
        depot_views = [(name, scope, body) for name, scope, body in all_views
                       if scope.get("fleetId") == "flt-delivery"]
        depot_datasets = {scope["dataset"] for _, scope, _ in depot_views}
        assert depot_datasets == {"utilization"}, (
            f"depot fleet must publish only utilization; got {depot_datasets!r}\n"
            f"(B7: rental loop iterating over depot IDs adds demand/gaps/outcomes)"
        )
        assert len(depot_views) == 1, (
            f"depot fleet must have exactly one published view; got {len(depot_views)}\n"
            f"(two utilization views → rental loop also built one with basis='on_rent')"
        )
        assert depot_views[0][2].get("basis") == "trips", (
            f"depot fleet's utilization view must have basis='trips'; "
            f"got {depot_views[0][2].get('basis')!r}"
        )


# ---------------------------------------------------------------------------
# 7 — W2/S2: rental-all-fail raises; depot-only skips rental reads (G9-D9)
# ---------------------------------------------------------------------------

class TestRentalFailDepotOkRaises:
    """G9-D9/W2: when rental fleets exist and every rental read fails, raise before publish."""

    def _make_ddb(self):
        """Low-level DDB that returns a location row for any fleet id."""
        class _D:
            def query(self, **kw):
                fid = kw["ExpressionAttributeValues"][":fid"]["S"]
                return {"Items": [{"fleetId": {"S": fid}, "locationId": {"S": "loc-1"},
                                   "locationName": {"S": fid}, "metro": {"S": "M"},
                                   "district": {"S": "D"}, "locationType": {"S": "depot"}}]}
        return _D()

    def test_rental_all_fail_depot_ok_raises_publish_not_called(self, env_vars):
        """W2: all four rental reads fail + depot ok → RuntimeError; publish must not be called."""
        pub = _RecordingPublish()
        now = datetime.datetime(2026, 10, 22, 6, 40, tzinfo=datetime.timezone.utc)

        def _run_query(sql, **_kw):
            if "depot_utilization_daily" not in sql:
                raise RuntimeError("simulated rental read failure")
            return []  # depot read succeeds (empty result)

        with pytest.raises(RuntimeError), \
             patch.object(adp_source, "_require_stage", return_value="staging"), \
             patch.object(adp_source, "run_query", side_effect=_run_query):
            rebalance_refresh.refresh_rebalance_cache(
                athena_client=object(),
                ddb_client=self._make_ddb(),
                fleet_ids=["flt-rental"],
                depot_fleet_ids=["flt-delivery"],
                locations_table="locs-t",
                vehicles_map={},
                now=now,
                publish=pub,
            )

        assert not pub.calls, (
            "W2: when every rental read fails, publish must NOT be called "
            "(whatever the depot read did, the previous generation keeps serving)"
        )

    def test_depot_only_makes_exactly_one_athena_read_and_publishes(self, env_vars):
        """S2: no rental fleet → 0 rental reads; depot fleet → exactly 1 Athena read,
        views published, status 'refreshed' (G9-D4)."""
        reads = []

        def _run_query(sql, **_kw):
            reads.append(sql)
            return []

        pub = _RecordingPublish()
        now = datetime.datetime(2026, 10, 22, 6, 40, tzinfo=datetime.timezone.utc)

        with patch.object(adp_source, "_require_stage", return_value="staging"), \
             patch.object(adp_source, "run_query", side_effect=_run_query):
            result = rebalance_refresh.refresh_rebalance_cache(
                athena_client=object(),
                ddb_client=self._make_ddb(),
                fleet_ids=[],                    # no rental fleet
                depot_fleet_ids=["flt-delivery"],
                locations_table="locs-t",
                vehicles_map={},
                now=now,
                publish=pub,
            )

        assert len(reads) == 1, (
            f"depot-only run must make exactly 1 Athena read (the depot read); "
            f"made {len(reads)}: {reads!r}"
        )
        assert "depot_utilization_daily" in reads[0], (
            "the one read must be the depot utilization read"
        )
        assert pub.calls, "depot-only run must call publish"
        assert result.get("status") == "refreshed", (
            f"depot-only run with an ok read must have status='refreshed'; "
            f"got {result.get('status')!r}"
        )


# ---------------------------------------------------------------------------
# 8 — W3: fleet_id isolation across depot fleets sharing a location_id
# ---------------------------------------------------------------------------

class TestDepotFleetIsolationByFleetId:
    """W3: location_ids are only unique within a fleet; fleet_id must be used to isolate rows.

    Two depot fleets may share the same locationId (storage_stack.py keyed on (fleetId,locationId)).
    The depot SQL must select + group by fleet_id; build_depot_util_view must filter by both.

    Mutation guard B4 (already exists) catches location-filter removal; this test catches
    the case where the location filter exists but fleet_id is absent so rows from another
    fleet with the same location_id bleed through.
    """

    def test_two_depot_fleets_sharing_location_id_get_only_their_own_rows(self):
        """Two depot fleets both have 'shared-loc'; each view must contain only its own rows."""
        # Rows with fleet_id set directly (post-W3, parse_utilization_row returns fleet_id).
        row_a = {
            "vin": "VIN-A", "location_id": "shared-loc", "fleet_id": "flt-delivery",
            "last_day": "2026-10-21",
            "on_rent_h_1": 1.0, "avail_h_1": 8.0,
            "on_rent_h_7": 7.0, "avail_h_7": 56.0,
            "on_rent_h_30": 30.0, "avail_h_30": 240.0,
            "on_rent_last_day": True, "idle_last_day": False,
        }
        row_b = {
            "vin": "VIN-B", "location_id": "shared-loc", "fleet_id": "flt-field",
            "last_day": "2026-10-21",
            "on_rent_h_1": 2.0, "avail_h_1": 8.0,
            "on_rent_h_7": 14.0, "avail_h_7": 56.0,
            "on_rent_h_30": 60.0, "avail_h_30": 240.0,
            "on_rent_last_day": True, "idle_last_day": False,
        }
        shared_locs = [{"locationId": "shared-loc", "locationName": "Shared Depot",
                        "locationType": "depot", "metro": "M", "district": "D"}]

        # Fleet A (flt-delivery) view: must only see VIN-A.
        result_a = rebalance_refresh.build_depot_util_view(
            fleet_id="flt-delivery",
            locations=shared_locs,
            util_rows=[row_a, row_b],
            vehicle_ids={},
            computed_iso=_COMPUTED,
        )
        _, _, body_a = result_a[0] if isinstance(result_a, list) else result_a
        for window, rows in body_a.get("vehicle", {}).items():
            vins = {r["vin"] for r in rows}
            assert "VIN-B" not in vins, (
                f"flt-delivery view (window {window}) must not contain VIN-B "
                f"(belongs to flt-field); location filter alone is insufficient"
            )

        # Fleet B (flt-field) view: must only see VIN-B.
        result_b = rebalance_refresh.build_depot_util_view(
            fleet_id="flt-field",
            locations=shared_locs,
            util_rows=[row_a, row_b],
            vehicle_ids={},
            computed_iso=_COMPUTED,
        )
        _, _, body_b = result_b[0] if isinstance(result_b, list) else result_b
        for window, rows in body_b.get("vehicle", {}).items():
            vins = {r["vin"] for r in rows}
            assert "VIN-A" not in vins, (
                f"flt-field view (window {window}) must not contain VIN-A "
                f"(belongs to flt-delivery); location filter alone is insufficient"
            )
