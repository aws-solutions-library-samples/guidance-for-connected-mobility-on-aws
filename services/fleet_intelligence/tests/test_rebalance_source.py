"""Tests for services/fleet_intelligence/rebalance_source.py — task 7.1.

Spec: AVX `.kiro/specs/2026-10-06-fi-rebalancing-stage-e/` G7E-D2, D3, D6.

No real AWS: lifecycle_cache.load_manifest / load_view are monkeypatched; DynamoDB
tables are boto3-free fakes that honour ExclusiveStartKey and raise after 100 calls.

4 mutants verified at close (recorded in group7-notes.md):
  M1: stale manifest served → caught by test_load_raises_when_manifest_stale
  M2: depot check removed → caught by test_depot_response_shape
  M3: availableHours 0 → utilizationPct 0 → caught by test_utilization_util_pct_null_when_no_hours
  M4: Scan stops after page 1 → caught by test_locations_multi_page_scan_counted
"""
from __future__ import annotations

import os
import sys
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from services.fleet_intelligence import lifecycle_cache, rebalance_source

# ---------------------------------------------------------------------------
# Constants used across tests
# ---------------------------------------------------------------------------

_FLEET = "demo-rental-carshare"
_DEPOT_FLEET = "demo-lastmile-delivery"
_DATASET = "utilization"
_FRESH_AT = "2026-10-14T10:00:00+00:00"
_STALE_AT = "2026-10-13T07:00:00+00:00"   # > 26 h before a "now" of 2026-10-14T10:00


# ---------------------------------------------------------------------------
# Fake DynamoDB table: honours ExclusiveStartKey, raises after 100 calls
# ---------------------------------------------------------------------------

class _FakeDDBTable:
    """Fake resource Table. Supports query() and scan() with ExclusiveStartKey paging.

    ``query_pages`` and ``scan_pages`` are lists-of-lists.  Call i returns page i's
    Items, with a LastEvaluatedKey pointing to page i+1 unless it is the last page.
    """

    MAX_CALLS = 100

    def __init__(
        self,
        query_pages: list[list[dict]] | None = None,
        scan_pages: list[list[dict]] | None = None,
    ):
        self._query_pages: list[list[dict]] = query_pages or [[]]
        self._scan_pages: list[list[dict]] = scan_pages or [[]]
        self._calls = 0

    # The fleets table's GetItem (issue 2026-10-21-fi-rebalance-fleets-by-type): the rental
    # fleet's record is typed rental, every other fleet has no record.
    def get_item(self, **kw):
        self._bump()
        if kw.get("Key") == {"fleetId": _FLEET}:
            return {"Item": {"fleetType": "rental"}}
        return {}

    def _bump(self) -> None:
        self._calls += 1
        if self._calls > self.MAX_CALLS:
            raise RuntimeError("_FakeDDBTable safety limit: >100 calls (infinite loop?)")

    def _page_response(self, pages: list[list[dict]], lek: dict | None) -> dict:
        # Determine which page by the ExclusiveStartKey index stored in the LEK.
        idx = (lek or {}).get("_page_idx", 0)
        items = list(pages[idx])
        next_idx = idx + 1
        resp: dict = {"Items": items, "Count": len(items)}
        if next_idx < len(pages):
            resp["LastEvaluatedKey"] = {"_page_idx": next_idx}
        return resp

    def query(self, **kwargs: Any) -> dict:
        self._bump()
        lek = kwargs.get("ExclusiveStartKey")
        return self._page_response(self._query_pages, lek)

    def scan(self, **kwargs: Any) -> dict:
        self._bump()
        lek = kwargs.get("ExclusiveStartKey")
        return self._page_response(self._scan_pages, lek)


def _table_fn(query_pages: list[list[dict]], scan_pages: list[list[dict]]):
    """Returns a table_fn that always gives the same fake table."""
    tbl = _FakeDDBTable(query_pages, scan_pages)

    def _fn(name: str) -> _FakeDDBTable:
        return tbl

    return _fn


# ---------------------------------------------------------------------------
# Helpers for view / manifest fakes
# ---------------------------------------------------------------------------

def _fake_manifest(computed_at: str = _FRESH_AT) -> dict:
    return {
        "generation": "20261014T100000000000Z-aabbccdd",
        "computedAt": computed_at,
        "windowMonths": 0,
        "fleets": [_FLEET],
        "bucket": "test-bucket",
        "prefix": "_cache/fi-rebalance-v1/",
    }


def _fake_util_view(
    *,
    computed_at: str = _FRESH_AT,
    available_hours: float = 100.0,
    on_rent_hours: float = 60.0,
) -> dict:
    return {
        "computed_at": computed_at,
        "data_as_of": "2026-10-14",
        "location": {
            "1": [{"locationId": "LOC-A", "onRentHours": on_rent_hours,
                   "availableHours": available_hours}],
            "7": [],
            "30": [],
        },
        "vehicle": {"1": [], "7": [], "30": []},
        "metro": {"1": [], "7": [], "30": []},
        "district": {"1": [], "7": [], "30": []},
        "summary": {
            "1": {
                "onRentHours": on_rent_hours,
                "availableHours": available_hours,
                "vehiclesOnRentLastDay": 3,
                "vehiclesIdleLastDay": 1,
                "lastDay": "2026-10-14",
            },
            "7": {},
            "30": {},
        },
    }


def _fake_demand_view(*, computed_at: str = _FRESH_AT) -> dict:
    return {
        "computed_at": computed_at,
        "data_as_of": "2026-10-14",
        "run_date": "2026-10-14",
        "rows": [
            {"locationId": "LOC-A", "locationName": "Depot A",
             "forecastDate": "2026-10-15", "forecastHours": 12.0,
             "pickupHours": 10.0, "method": "prophet", "mape28d": 0.08,
             "horizonDays": 1},
            {"locationId": "LOC-A", "locationName": "Depot A",
             "forecastDate": "2026-10-21", "forecastHours": 10.0,
             "pickupHours": 8.0, "method": "prophet", "mape28d": None,
             "horizonDays": 7},
        ],
    }


def _fake_gaps_view(*, computed_at: str = _FRESH_AT) -> dict:
    # D11 shape: horizons keyed by "7" and "30", each with {summary, rows}
    _rows_7 = [
        {"locationId": "LOC-A", "locationName": "Depot A", "metro": "M1",
         "status": "deficit", "forecastHours": 20.0, "supplyVehicles": 3,
         "forecastUtilizationPct": 0.85, "vehiclesShort": 2, "vehiclesSpare": 0},
        {"locationId": "LOC-B", "locationName": "Depot B", "metro": "M1",
         "status": "surplus", "forecastHours": 15.0, "supplyVehicles": 5,
         "forecastUtilizationPct": 0.60, "vehiclesShort": 0, "vehiclesSpare": 1},
    ]
    _sum_7 = {"deficitLocations": 1, "surplusLocations": 1, "balancedLocations": 0, "vehiclesShort": 2}
    _rows_30 = [
        {"locationId": "LOC-A", "locationName": "Depot A", "metro": "M1",
         "status": "balanced", "forecastHours": 22.0, "supplyVehicles": 4,
         "forecastUtilizationPct": 0.75, "vehiclesShort": 0, "vehiclesSpare": 0},
    ]
    _sum_30 = {"deficitLocations": 0, "surplusLocations": 0, "balancedLocations": 1, "vehiclesShort": 0}
    return {
        "computed_at": computed_at,
        "data_as_of": "2026-10-14",
        "materialised_on": "2026-10-14",
        "horizons": {
            "7":  {"summary": _sum_7,  "rows": _rows_7},
            "30": {"summary": _sum_30, "rows": _rows_30},
        },
    }


# ---------------------------------------------------------------------------
# 1 — Constants
# ---------------------------------------------------------------------------

class TestConstants:
    def test_max_age_seconds_is_26_hours(self):
        assert rebalance_source.REBALANCE_MAX_AGE_SECONDS == 26 * 3600

    # DEPOT_MESSAGE ("Unavailable until trip history arrives") removed in G9-D4.
    # New per-route depot messages are tested in test_rebalance_depot_routes.py.

    # rebalance_fleet_ids() (the REBALANCE_FLEET_IDS list) is gone: which fleets have
    # rebalancing is the fleet record's fleetType, tested in test_rebalance_fleet_type.py
    # (issue 2026-10-21-fi-rebalance-fleets-by-type).


# ---------------------------------------------------------------------------
# 2 — view_name
# ---------------------------------------------------------------------------

class TestViewName:
    def test_view_name_uses_scope_name(self):
        name = rebalance_source.view_name("utilization", _FLEET)
        assert "utilization" in name
        # lifecycle_cache.scope_name produces a deterministic hash prefix
        expected = f"utilization-{lifecycle_cache.scope_name(_FLEET)}"
        assert name == expected

    def test_view_name_different_datasets(self):
        assert rebalance_source.view_name("demand", _FLEET) != rebalance_source.view_name("gaps", _FLEET)


# ---------------------------------------------------------------------------
# 3 — load()
# ---------------------------------------------------------------------------

class TestLoad:
    def test_load_returns_view_when_manifest_fresh(self, monkeypatch):
        m = _fake_manifest()
        v = _fake_util_view()
        monkeypatch.setattr(lifecycle_cache, "load_manifest", lambda *a, **kw: m)
        monkeypatch.setattr(lifecycle_cache, "load_view", lambda *a, **kw: v)
        result = rebalance_source.load(_DATASET, _FLEET)
        assert result is v

    def test_load_raises_when_manifest_stale(self, monkeypatch):
        """M1 mutant guard: a stale manifest must raise, never be served."""
        def _stale_manifest(*a, **kw):
            raise lifecycle_cache.ViewUnavailable(
                lifecycle_cache.REASON_STALE, _STALE_AT
            )
        monkeypatch.setattr(lifecycle_cache, "load_manifest", _stale_manifest)
        with pytest.raises(lifecycle_cache.ViewUnavailable) as exc_info:
            rebalance_source.load(_DATASET, _FLEET)
        assert exc_info.value.reason == lifecycle_cache.REASON_STALE

    def test_load_raises_when_no_manifest(self, monkeypatch):
        def _not_computed(*a, **kw):
            raise lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_NOT_COMPUTED)
        monkeypatch.setattr(lifecycle_cache, "load_manifest", _not_computed)
        with pytest.raises(lifecycle_cache.ViewUnavailable):
            rebalance_source.load(_DATASET, _FLEET)

    def test_load_passes_max_age_and_kind_to_load_manifest(self, monkeypatch):
        captured: dict = {}
        def _capture(*a, **kw):
            captured.update(kw)
            return _fake_manifest()
        monkeypatch.setattr(lifecycle_cache, "load_manifest", _capture)
        monkeypatch.setattr(lifecycle_cache, "load_view", lambda *a, **kw: _fake_util_view())
        rebalance_source.load(_DATASET, _FLEET)
        assert captured.get("max_age_seconds") == rebalance_source.REBALANCE_MAX_AGE_SECONDS
        assert captured.get("kind") == lifecycle_cache.KIND_REBALANCE


# ---------------------------------------------------------------------------
# 4 — unavailable_response / depot_response
# ---------------------------------------------------------------------------

class TestUnavailableResponse:
    def test_shape_with_reason_and_timestamp(self):
        r = rebalance_source.unavailable_response("stale", "2026-10-13T07:00:00+00:00")
        assert r["unavailable"] is True
        assert r["reason"] == "stale"
        assert r["lastComputedAt"] == "2026-10-13T07:00:00+00:00"

    def test_shape_without_timestamp(self):
        r = rebalance_source.unavailable_response("not_computed")
        assert r["unavailable"] is True
        assert r["lastComputedAt"] is None


class TestDepotResponse:
    def test_depot_response_demand_message(self):
        """Depot/neither fleet on /demand gets the demand-forecasts message (G9-D4)."""
        r = rebalance_source.depot_response("demand", _DEPOT_FLEET)
        assert r["unavailable"] is True
        assert r["depot_message"] == "Demand forecasts and moves apply to rental and car-share fleets."

    def test_depot_response_gaps_message(self):
        r = rebalance_source.depot_response("gaps", _DEPOT_FLEET)
        assert r["depot_message"] == "Demand forecasts and moves apply to rental and car-share fleets."

    def test_depot_response_utilization_neither_message(self):
        """A 'neither'-kind fleet on /utilization gets the 'applies to...' message (G9-D4)."""
        r = rebalance_source.depot_response("utilization", _DEPOT_FLEET)
        assert r["depot_message"] == "Fleet utilization applies to rental, car-share and depot fleets."

    def test_depot_response_data_fields_are_null(self):
        r = rebalance_source.depot_response("demand", _DEPOT_FLEET)
        assert r["data"] is None
        assert r["rows"] is None
        assert r["summary"] is None

    def test_depot_response_includes_fleet_id(self):
        r = rebalance_source.depot_response("gaps", _DEPOT_FLEET)
        assert r["fleetId"] == _DEPOT_FLEET


# ---------------------------------------------------------------------------
# 5 — utilization_response
# ---------------------------------------------------------------------------

class TestUtilizationResponse:
    def _call(self, qs: dict, available: float = 100.0, on_rent: float = 60.0) -> dict:
        view = _fake_util_view(available_hours=available, on_rent_hours=on_rent)
        return rebalance_source.utilization_response(_FLEET, qs, view)

    def test_valid_request_returns_response(self):
        r = self._call({"dimension": "location", "days": "1"})
        assert r["fleetId"] == _FLEET
        assert r["dimension"] == "location"
        assert r["days"] == 1

    def test_utilization_pct_computed_correctly(self):
        # D11: utilizationPct is a percentage (0–100, 1 decimal)
        r = self._call({"dimension": "location", "days": "1"}, available=200.0, on_rent=50.0)
        assert abs(r["summary"]["utilizationPct"] - 25.0) < 0.05, (
            "utilizationPct must be a percentage (50/200 = 25.0), not a fraction (0.25)"
        )

    def test_utilization_pct_null_when_no_hours(self):
        """M3 mutant guard: utilizationPct must be null (not 0) when availableHours=0."""
        r = self._call({"dimension": "location", "days": "1"}, available=0.0, on_rent=0.0)
        assert r["summary"]["utilizationPct"] is None, (
            "utilizationPct must be null when availableHours is 0"
        )

    def test_bad_dimension_raises_value_error(self):
        with pytest.raises(ValueError, match="dimension"):
            rebalance_source.utilization_response(_FLEET, {"dimension": "BAD", "days": "7"},
                                                  _fake_util_view())

    def test_bad_days_raises_value_error(self):
        with pytest.raises(ValueError, match="days"):
            rebalance_source.utilization_response(_FLEET, {"dimension": "location", "days": "999"},
                                                  _fake_util_view())

    def test_days_defaults_to_7_when_absent(self):
        """Mutant guard: default dimension dropped → raises ValueError on absent dimension."""
        r = self._call({"dimension": "location"})  # days absent → default 7
        assert r["days"] == 7

    def test_dimension_defaults_to_location_when_absent(self):
        """Mutant guard: default dimension dropped → absent dimension raises instead of using 'location'."""
        r = self._call({})  # dimension absent → default "location", days absent → default 7
        assert r["dimension"] == "location"
        assert r["days"] == 7

    def test_location_filter_applied(self):
        view = _fake_util_view()
        # Add a second location row to the day-1 location data
        view["location"]["1"].append(
            {"locationId": "LOC-B", "onRentHours": 5.0, "availableHours": 24.0}
        )
        r = rebalance_source.utilization_response(
            _FLEET, {"dimension": "location", "days": "1", "locationId": "LOC-A"}, view
        )
        assert all(row["locationId"] == "LOC-A" for row in r["rows"])

    def test_response_carries_data_as_of_and_computed_at(self):
        r = self._call({"dimension": "vehicle", "days": "7"})
        assert r["dataAsOf"] is not None
        assert r["computedAt"] == _FRESH_AT

    def test_missing_summary_for_window_gives_null_not_zero(self):
        """Mutant guard: missing summary summed as 0 → onRentHours would be 0.0 not None."""
        view = _fake_util_view()
        # Replace summary["7"] with None to simulate absent window data (no rows either)
        view["summary"]["7"] = None
        view["location"]["7"] = []
        r = rebalance_source.utilization_response(_FLEET, {"dimension": "location", "days": "7"}, view)
        assert r["summary"]["onRentHours"] is None, (
            "onRentHours must be null when no summary for the window, not 0.0"
        )
        assert r["summary"]["availableHours"] is None
        assert r["summary"]["utilizationPct"] is None


# ---------------------------------------------------------------------------
# 6 — demand_response
# ---------------------------------------------------------------------------

class TestDemandResponse:
    def test_valid_request_returns_response(self):
        v = _fake_demand_view()
        r = rebalance_source.demand_response(_FLEET, {"days": "7"}, v)
        assert r["fleetId"] == _FLEET
        assert r["days"] == 7

    def test_bad_days_raises_value_error(self):
        with pytest.raises(ValueError, match="days"):
            rebalance_source.demand_response(_FLEET, {"days": "1"}, _fake_demand_view())

    def test_days_defaults_to_7_when_absent(self):
        v = _fake_demand_view()
        r = rebalance_source.demand_response(_FLEET, {}, v)  # days absent → default 7
        assert r["days"] == 7

    def test_rows_present_in_response(self):
        v = _fake_demand_view()
        r = rebalance_source.demand_response(_FLEET, {"days": "30"}, v)
        # All rows (horizonDays <= 30) should appear
        assert isinstance(r["rows"], list)
        assert len(r["rows"]) == len(v["rows"])

    def test_run_date_passed_through(self):
        v = _fake_demand_view()
        r = rebalance_source.demand_response(_FLEET, {"days": "7"}, v)
        assert r["runDate"] == "2026-10-14"


# ---------------------------------------------------------------------------
# 7 — gaps_response
# ---------------------------------------------------------------------------

class TestGapsResponse:
    def test_valid_request_returns_response(self):
        v = _fake_gaps_view()
        r = rebalance_source.gaps_response(_FLEET, {"horizon": "7"}, v)
        assert r["fleetId"] == _FLEET
        assert r["horizon"] == 7

    def test_bad_horizon_raises_value_error(self):
        with pytest.raises(ValueError, match="horizon"):
            rebalance_source.gaps_response(_FLEET, {"horizon": "3"}, _fake_gaps_view())

    def test_horizon_defaults_to_7_when_absent(self):
        v = _fake_gaps_view()
        r = rebalance_source.gaps_response(_FLEET, {}, v)  # horizon absent → default 7
        assert r["horizon"] == 7

    def test_summary_and_rows_present(self):
        v = _fake_gaps_view()
        r = rebalance_source.gaps_response(_FLEET, {"horizon": "7"}, v)
        assert isinstance(r["rows"], list)
        assert r["summary"]["deficitLocations"] == 1
        assert r["summary"]["vehiclesShort"] == 2

    def test_horizon_selects_correct_data(self):
        """Mutant guard: horizon ignored (always reads '7') → horizon=30 gets wrong summary."""
        v = _fake_gaps_view()
        r = rebalance_source.gaps_response(_FLEET, {"horizon": "30"}, v)
        # horizon=30 data has 0 deficit locations; if horizon is ignored it returns 1
        assert r["summary"]["deficitLocations"] == 0, (
            "horizon=30 summary must differ from horizon=7; "
            "if horizon is ignored, deficitLocations would be 1 not 0"
        )
        assert r["horizon"] == 30

    def test_materialised_on_passed_through(self):
        v = _fake_gaps_view()
        r = rebalance_source.gaps_response(_FLEET, {"horizon": "30"}, v)
        assert r["materialisedOn"] == "2026-10-14"


# ---------------------------------------------------------------------------
# 8 — locations_response (live DynamoDB fakes)
# ---------------------------------------------------------------------------

class TestLocationsResponse:
    def _locations(
        self,
        loc_rows: list[dict] | None = None,
        veh_rows: list[dict] | None = None,
        fleet_id: str = _FLEET,
    ) -> dict:
        loc_rows = loc_rows or [{"locationId": "LOC-A", "fleetId": fleet_id}]
        veh_rows = veh_rows or []
        fn = _table_fn(
            query_pages=[loc_rows],
            scan_pages=[veh_rows],
        )
        return rebalance_source.locations_response(
            fleet_id, fn, "fleet-locations", "vehicles", "fleets"
        )

    def test_basic_response_shape(self):
        r = self._locations()
        assert r["fleetId"] == _FLEET
        assert isinstance(r["locations"], list)
        assert r["cachedAt"] is None

    def test_rebalancing_true_for_rental_fleet(self):
        r = self._locations(fleet_id=_FLEET)
        assert r["rebalancing"] is True

    def test_rebalancing_false_for_depot_fleet(self):
        r = self._locations(
            loc_rows=[{"locationId": "LOC-D", "fleetId": _DEPOT_FLEET}],
            fleet_id=_DEPOT_FLEET,
        )
        assert r["rebalancing"] is False

    def test_assigned_vehicles_counted(self):
        veh_rows = [
            {"locationId": "LOC-A"},
            {"locationId": "LOC-A"},
            {"locationId": "LOC-B"},
        ]
        r = self._locations(
            loc_rows=[
                {"locationId": "LOC-A", "fleetId": _FLEET},
                {"locationId": "LOC-B", "fleetId": _FLEET},
            ],
            veh_rows=veh_rows,
        )
        counts = {loc["locationId"]: loc["assignedVehicles"] for loc in r["locations"]}
        assert counts["LOC-A"] == 2
        assert counts["LOC-B"] == 1

    def test_locations_multi_page_query_all_collected(self):
        """Query pagination: all pages are concatenated."""
        page1 = [{"locationId": f"LOC-{i}", "fleetId": _FLEET} for i in range(3)]
        page2 = [{"locationId": f"LOC-{i}", "fleetId": _FLEET} for i in range(3, 6)]
        fn = _table_fn(query_pages=[page1, page2], scan_pages=[[]])
        r = rebalance_source.locations_response(_FLEET, fn, "fleet-locations", "vehicles", "fleets")
        assert len(r["locations"]) == 6

    def test_locations_multi_page_scan_counted(self):
        """M4 mutant guard: Scan must follow all pages to count all vehicles.

        If the Scan stops after page 1, only page-1 vehicles are counted, and
        LOC-A gets 1 instead of 3.
        """
        scan_p1 = [{"locationId": "LOC-A"}]
        scan_p2 = [{"locationId": "LOC-A"}, {"locationId": "LOC-A"}]
        fn = _table_fn(
            query_pages=[[{"locationId": "LOC-A", "fleetId": _FLEET}]],
            scan_pages=[scan_p1, scan_p2],
        )
        r = rebalance_source.locations_response(_FLEET, fn, "fleet-locations", "vehicles", "fleets")
        loc_a = next(loc for loc in r["locations"] if loc["locationId"] == "LOC-A")
        assert loc_a["assignedVehicles"] == 3, (
            "Scan must follow all pages; if it stops after page 1, count is 1 not 3"
        )

    def test_fake_table_raises_after_100_calls(self):
        """Safety valve: the fake must raise if paging loops infinitely."""
        # A scan_pages with only one page never gives a LastEvaluatedKey, so
        # the real paging loop exits after 1 scan call (well within 100).  This
        # test just verifies the _FakeDDBTable limit itself.
        tbl = _FakeDDBTable(query_pages=[[]], scan_pages=[[]])
        tbl._calls = _FakeDDBTable.MAX_CALLS
        with pytest.raises(RuntimeError, match="safety limit"):
            tbl.scan()



# ---------------------------------------------------------------------------
# 9 — ViewUnavailable on missing view keys (G7E-D11 commit 5)
# ---------------------------------------------------------------------------

class TestViewShape:
    """Missing expected keys raise ViewUnavailable(REASON_UNEXPECTED_SHAPE)."""

    def test_util_view_missing_location_key_raises(self):
        view = _fake_util_view()
        del view["location"]
        with pytest.raises(lifecycle_cache.ViewUnavailable) as exc_info:
            rebalance_source.utilization_response(_FLEET, {"dimension": "location", "days": "1"}, view)
        assert exc_info.value.reason == lifecycle_cache.REASON_UNEXPECTED_SHAPE

    def test_util_view_missing_summary_key_raises(self):
        view = _fake_util_view()
        del view["summary"]
        with pytest.raises(lifecycle_cache.ViewUnavailable) as exc_info:
            rebalance_source.utilization_response(_FLEET, {}, view)
        assert exc_info.value.reason == lifecycle_cache.REASON_UNEXPECTED_SHAPE

    def test_demand_view_missing_rows_raises(self):
        view = _fake_demand_view()
        del view["rows"]
        with pytest.raises(lifecycle_cache.ViewUnavailable) as exc_info:
            rebalance_source.demand_response(_FLEET, {}, view)
        assert exc_info.value.reason == lifecycle_cache.REASON_UNEXPECTED_SHAPE

    def test_demand_view_missing_run_date_raises(self):
        view = _fake_demand_view()
        del view["run_date"]
        with pytest.raises(lifecycle_cache.ViewUnavailable) as exc_info:
            rebalance_source.demand_response(_FLEET, {}, view)
        assert exc_info.value.reason == lifecycle_cache.REASON_UNEXPECTED_SHAPE

    def test_gaps_view_missing_horizons_raises(self):
        view = _fake_gaps_view()
        del view["horizons"]
        with pytest.raises(lifecycle_cache.ViewUnavailable) as exc_info:
            rebalance_source.gaps_response(_FLEET, {}, view)
        assert exc_info.value.reason == lifecycle_cache.REASON_UNEXPECTED_SHAPE


# ---------------------------------------------------------------------------
# 10 — Round-trip tests: build_views output → response builders (D6/D11)
# ---------------------------------------------------------------------------

class TestRoundTrip:
    """Feed rebalance_refresh.build_views output directly into each builder.

    Verifies D6 response fields with correct values from end to end.
    """

    _FLEET_ID = "rt-fleet"
    _COMPUTED = "2026-10-14T06:40:00+00:00"
    _LOC = {"locationId": "LOC-RT", "locationName": "Round Trip Hub",
             "metro": "Metro-RT", "district": "District-RT", "locationType": "hub",
             "parkingSpaces": 20}

    @classmethod
    def _views(cls) -> dict[str, dict]:
        """Build views from minimal synthetic rows and return by dataset name."""
        from services.fleet_intelligence.rebalance_refresh import build_views  # noqa: PLC0415
        util_rows = [{
            "vin": "1HGCM82633A004352",
            "location_id": "LOC-RT",
            "last_day": "2026-10-14",
            "on_rent_h_1": 4.0,  "avail_h_1": 8.0,
            "on_rent_h_7": 28.0, "avail_h_7": 56.0,
            "on_rent_h_30": 80.0, "avail_h_30": 200.0,
            "on_rent_last_day": True, "idle_last_day": False,
        }]
        demand_rows = [{
            "location_id": "LOC-RT", "forecast_date": "2026-10-21",
            "run_date": "2026-10-14", "data_as_of": "2026-10-14",
            "forecast_hours": 12.0, "pickup_hours": 10.0,
            "method": "prophet", "mape_28d": 0.05,
        }]
        gap_rows = [
            {"location_id": "LOC-RT", "horizon_days": 7, "forecast_hours": 20.0,
             "supply_vehicles": 5, "supply_hours": 40.0, "forecast_utilization_pct": 0.75,
             "status": "deficit", "vehicles_short": 2, "vehicles_spare": 0,
             "data_as_of": "2026-10-14", "materialised_on": "2026-10-14", "snapshot_date": None},
            {"location_id": "LOC-RT", "horizon_days": 30, "forecast_hours": 25.0,
             "supply_vehicles": 5, "supply_hours": 40.0, "forecast_utilization_pct": 0.85,
             "status": "surplus", "vehicles_short": 0, "vehicles_spare": 1,
             "data_as_of": "2026-10-14", "materialised_on": "2026-10-14", "snapshot_date": None},
        ]
        triples = build_views(
            fleet_id=cls._FLEET_ID,
            locations=[cls._LOC],
            util_rows=util_rows,
            demand_rows=demand_rows,
            gap_rows=gap_rows,
            outcome_rows=[],
            vehicle_ids={"1HGCM82633A004352": "VEH-RT-001"},
            computed_iso=cls._COMPUTED,
        )
        return {scope["dataset"]: body for _, scope, body in triples}

    def test_utilization_round_trip_d6_fields(self):
        views = self._views()
        r = rebalance_source.utilization_response(
            self._FLEET_ID, {"dimension": "location", "days": "7"}, views["utilization"]
        )
        assert r["fleetId"] == self._FLEET_ID
        assert r["dimension"] == "location"
        assert r["days"] == 7
        assert r["computedAt"] == self._COMPUTED
        assert r["dataAsOf"] == "2026-10-14"
        assert isinstance(r["rows"], list) and len(r["rows"]) == 1
        assert r["rows"][0]["locationId"] == "LOC-RT"
        s = r["summary"]
        assert s["onRentHours"] == 28.0
        assert s["availableHours"] == 56.0
        assert s["utilizationPct"] == 50.0  # 28/56 * 100, percentage
        assert s["vehiclesOnRentLastDay"] == 1
        assert s["vehiclesIdleLastDay"] == 0

    def test_utilization_pct_is_percentage_not_fraction(self):
        """D11: utilizationPct must be 0-100, not 0-1."""
        views = self._views()
        r = rebalance_source.utilization_response(
            self._FLEET_ID, {"dimension": "location", "days": "1"}, views["utilization"]
        )
        # 4.0/8.0 = 0.5 as fraction → 50.0 as percentage
        assert r["summary"]["utilizationPct"] == 50.0
        assert 0 <= r["summary"]["utilizationPct"] <= 100

    def test_demand_round_trip_d6_fields(self):
        views = self._views()
        r = rebalance_source.demand_response(
            self._FLEET_ID, {"days": "7"}, views["demand"]
        )
        assert r["fleetId"] == self._FLEET_ID
        assert r["days"] == 7
        assert r["runDate"] == "2026-10-14"
        assert isinstance(r["rows"], list) and len(r["rows"]) == 1
        row = r["rows"][0]
        assert row["locationId"] == "LOC-RT"
        assert row["horizonDays"] == 7
        assert row["method"] == "prophet"

    def test_gaps_round_trip_d6_fields(self):
        views = self._views()
        r = rebalance_source.gaps_response(
            self._FLEET_ID, {"horizon": "7"}, views["gaps"]
        )
        assert r["fleetId"] == self._FLEET_ID
        assert r["horizon"] == 7
        assert r["materialisedOn"] == "2026-10-14"
        assert r["summary"]["deficitLocations"] == 1
        assert r["summary"]["vehiclesShort"] == 2
        assert isinstance(r["rows"], list) and len(r["rows"]) == 1

    def test_gaps_round_trip_horizon_30(self):
        views = self._views()
        r = rebalance_source.gaps_response(
            self._FLEET_ID, {"horizon": "30"}, views["gaps"]
        )
        assert r["horizon"] == 30
        assert r["summary"]["deficitLocations"] == 0
        assert r["summary"]["surplusLocations"] == 1
