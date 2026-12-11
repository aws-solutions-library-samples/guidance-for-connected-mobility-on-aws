"""rebalance_refresh — SQL, parsers, fleet_locations, build_views, refresh_rebalance_cache.

Spec: AVX `.kiro/specs/2026-10-06-fi-rebalancing-stage-e/` G7E-D7, D11.

No real AWS: adp_source.run_query is monkeypatched; DynamoDB is a fake that
honours ExclusiveStartKey; publish is a recording stub.

5 mutants verified at close (see group7-notes.md):
  M1: fleet-location filter dropped → caught by test_build_views_drops_other_fleet_location
  M2: wrong database name in SQL → caught by test_sql_uses_correct_database_names
  M3: NULL treated as 0 in non-nullable column → caught by test_null_in_nonnullable_raises
  M4: failed dataset published → caught by test_failed_dataset_not_published
  M5: utilizationPct 0 when avail=0 → caught by test_utilization_pct_null_when_zero_avail
"""
from __future__ import annotations

import datetime
import math

import pytest

from services.fleet_intelligence import adp_source, rebalance_refresh


# ---------------------------------------------------------------------------
# Shared env fixture
# ---------------------------------------------------------------------------
@pytest.fixture
def env_vars(monkeypatch):
    monkeypatch.setenv("ADP_STAGE", "staging")
    monkeypatch.setenv("ATHENA_WORKGROUP", "fi-wg")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://b/fi/")


# ---------------------------------------------------------------------------
# SQL checks: qualified table names and no Spark-only functions
# ---------------------------------------------------------------------------
class TestSqlConstants:
    def test_sql_uses_correct_database_names(self):
        """Every SQL constant must use adp_{stage}_fleet_rebalance, not any other DB."""
        for sql in (
            rebalance_refresh._SQL_UTILIZATION,
            rebalance_refresh._SQL_DEMAND,
            rebalance_refresh._SQL_GAPS,
            rebalance_refresh._SQL_OUTCOMES,
        ):
            formatted = sql.format(stage="staging")
            assert "adp_staging_fleet_rebalance." in formatted, (
                f"SQL missing correct database prefix:\n{formatted[:200]}")
            # Must not reference any other product database by accident
            assert "adp_staging_fleet_health." not in formatted
            assert "adp_staging_cms_ingest." not in formatted

    def test_sql_no_spark_only_functions(self):
        """Trino does not have unix_timestamp or 2-arg date_add."""
        for sql in (
            rebalance_refresh._SQL_UTILIZATION,
            rebalance_refresh._SQL_DEMAND,
            rebalance_refresh._SQL_GAPS,
            rebalance_refresh._SQL_OUTCOMES,
        ):
            lower = sql.lower()
            assert "unix_timestamp" not in lower, "unix_timestamp is Spark-only"
            # date_add with 2 args: catch 'date_add(' followed only by two args (no 3rd)
            # Trino requires 3 args: date_add('unit', n, expr)
            # A 2-arg call looks like date_add(col, N) — no leading string literal
            import re
            two_arg = re.findall(r"date_add\s*\(\s*[^'(]", sql, re.IGNORECASE)
            assert not two_arg, f"2-arg date_add found (Spark-only): {two_arg}"

    def test_utilization_sql_has_qualified_table(self):
        sql = rebalance_refresh._SQL_UTILIZATION.format(stage="staging")
        assert "adp_staging_fleet_rebalance.vehicle_utilization_daily" in sql

    def test_demand_sql_references_forecast_table(self):
        sql = rebalance_refresh._SQL_DEMAND.format(stage="staging")
        assert "adp_staging_fleet_rebalance.fleet_bookings_forecast" in sql

    def test_gaps_sql_references_snapshot_table(self):
        sql = rebalance_refresh._SQL_GAPS.format(stage="staging")
        assert "adp_staging_fleet_rebalance.supply_demand_gaps_snapshot" in sql

    def test_outcomes_sql_references_move_outcomes(self):
        sql = rebalance_refresh._SQL_OUTCOMES.format(stage="staging")
        assert "adp_staging_fleet_rebalance.move_outcomes" in sql


# ---------------------------------------------------------------------------
# Parser tests — Athena returns strings; NULL in non-nullable raises
# ---------------------------------------------------------------------------

_UTIL_ROW = {
    "vin": "1HGCM82633A004352", "location_id": "loc-a", "last_day": "2026-10-10",
    "on_rent_h_1": "2.0", "avail_h_1": "8.0",
    "on_rent_h_7": "12.0", "avail_h_7": "56.0",
    "on_rent_h_30": "50.0", "avail_h_30": "240.0",
    "on_rent_last": "2.0", "avail_last": "8.0",
}
_DEMAND_ROW = {
    "location_id": "loc-a", "forecast_date": "2026-10-17", "run_date": "2026-10-10",
    "data_as_of": "2026-10-09",
    "forecast_hours": "14.5", "pickup_hours": "3.2",
    "method": "8-week same-weekday mean", "mape_28d": "0.12",
}
_GAP_ROW = {
    "location_id": "loc-a", "horizon_days": "7",
    "forecast_hours": "100.0", "supply_vehicles": "5.0", "supply_hours": "170.0",
    "forecast_utilization_pct": "0.588",
    "status": "balanced", "vehicles_short": "0", "vehicles_spare": "2",
    "data_as_of": "2026-10-09", "materialised_on": "2026-10-10", "snapshot_date": "2026-10-09",
}
_OUTCOME_ROW = {
    "move_id": "AVX-ACT-abc123", "fleet_id": "flt-rental",
    "from_location_id": "loc-a", "to_location_id": "loc-b",
    "effective_date": "2026-10-05", "review_available_on": "2026-10-12",
    "predicted_on_rent_hours_gain": "10.0", "predicted_turnaways_avoided": "2.0",
    "actual_on_rent_hours_gain": "9.5", "actual_turnaways_at_destination": "1.0",
    "source_actual_turnaways": "0.5", "ratio_hours": "0.95", "method": "8-week mean",
}


class TestParserNulls:
    @pytest.mark.parametrize("col", ["vin", "location_id", "last_day",
                                      "on_rent_h_1", "avail_h_1"])
    def test_null_in_nonnullable_raises(self, col):
        with pytest.raises(ValueError):
            rebalance_refresh.parse_utilization_row({**_UTIL_ROW, col: None})

    @pytest.mark.parametrize("col", ["location_id", "forecast_date", "run_date",
                                      "data_as_of", "forecast_hours", "pickup_hours", "method"])
    def test_null_demand_nonnullable_raises(self, col):
        with pytest.raises(ValueError):
            rebalance_refresh.parse_demand_row({**_DEMAND_ROW, col: None})

    @pytest.mark.parametrize("col", ["location_id", "horizon_days", "forecast_hours",
                                      "supply_vehicles", "supply_hours", "status",
                                      "vehicles_short", "vehicles_spare",
                                      "data_as_of", "materialised_on"])
    def test_null_gap_nonnullable_raises(self, col):
        with pytest.raises(ValueError):
            rebalance_refresh.parse_gap_row({**_GAP_ROW, col: None})

    @pytest.mark.parametrize("col", ["move_id", "fleet_id", "from_location_id",
                                      "to_location_id", "effective_date", "review_available_on"])
    def test_null_outcome_nonnullable_raises(self, col):
        with pytest.raises(ValueError):
            rebalance_refresh.parse_outcome_row({**_OUTCOME_ROW, col: None})


class TestParserTypes:
    def test_utilization_floats_are_floats(self):
        r = rebalance_refresh.parse_utilization_row(_UTIL_ROW)
        assert isinstance(r["on_rent_h_7"], float)
        assert isinstance(r["avail_h_7"], float)

    def test_utilization_on_rent_last_day_flag(self):
        r = rebalance_refresh.parse_utilization_row(_UTIL_ROW)
        assert r["on_rent_last_day"] is True
        r2 = rebalance_refresh.parse_utilization_row({**_UTIL_ROW, "on_rent_last": "0.0"})
        assert r2["on_rent_last_day"] is False

    def test_demand_mape_nan_becomes_none(self):
        r = rebalance_refresh.parse_demand_row({**_DEMAND_ROW, "mape_28d": "NaN"})
        assert r["mape_28d"] is None

    def test_demand_mape_valid_float(self):
        r = rebalance_refresh.parse_demand_row(_DEMAND_ROW)
        assert abs(r["mape_28d"] - 0.12) < 1e-9

    def test_outcome_null_ratio_stays_none(self):
        r = rebalance_refresh.parse_outcome_row({**_OUTCOME_ROW, "ratio_hours": None})
        assert r["ratio_hours"] is None


class TestEmptyRowsNullSummary:
    def test_empty_util_rows_gives_null_summary(self):
        """a-W2/W3: no utilization rows → every summary figure must be null, not 0."""
        views = rebalance_refresh.build_views(
            fleet_id="flt-rental", locations=_LOCATIONS,
            util_rows=[], demand_rows=[], gap_rows=[], outcome_rows=[],
            vehicle_ids={}, computed_iso=_COMPUTED,
        )
        util_body = next(b for _, s, b in views if s["dataset"] == "utilization")
        _EXPECTED_UTIL_SUMMARY_KEYS = {
            "onRentHours", "availableHours", "vehiclesOnRentLastDay",
            "vehiclesIdleLastDay", "lastDay",
        }
        for window in ("1", "7", "30"):
            s = util_body["summary"][window]
            assert set(s.keys()) == _EXPECTED_UTIL_SUMMARY_KEYS, (
                f"window {window}: unexpected summary keys {set(s.keys())!r}"
            )
            assert s["onRentHours"] is None, (
                f"window {window}: onRentHours must be null, got {s['onRentHours']!r}"
            )
            assert s["availableHours"] is None, (
                f"window {window}: availableHours must be null, got {s['availableHours']!r}"
            )
            assert s["vehiclesOnRentLastDay"] is None, (
                f"window {window}: vehiclesOnRentLastDay must be null, got {s['vehiclesOnRentLastDay']!r}"
            )
            assert s["vehiclesIdleLastDay"] is None, (
                f"window {window}: vehiclesIdleLastDay must be null, got {s['vehiclesIdleLastDay']!r}"
            )
            assert s["lastDay"] is None, (
                f"window {window}: lastDay must be null, got {s['lastDay']!r}"
            )

    def test_empty_gap_rows_gives_null_summary(self):
        """a-W2/W3: no gap rows for a horizon → every summary figure must be null, not 0."""
        views = rebalance_refresh.build_views(
            fleet_id="flt-rental", locations=_LOCATIONS,
            util_rows=[], demand_rows=[], gap_rows=[], outcome_rows=[],
            vehicle_ids={}, computed_iso=_COMPUTED,
        )
        gaps_body = next(b for _, s, b in views if s["dataset"] == "gaps")
        _EXPECTED_GAP_SUMMARY_KEYS = {
            "deficitLocations", "surplusLocations", "balancedLocations", "vehiclesShort",
        }
        for h in ("7", "30"):
            s = gaps_body["horizons"][h]["summary"]
            assert set(s.keys()) == _EXPECTED_GAP_SUMMARY_KEYS, (
                f"horizon {h}: unexpected summary keys {set(s.keys())!r}"
            )
            assert s["deficitLocations"] is None, (
                f"horizon {h}: deficitLocations must be null, got {s['deficitLocations']!r}"
            )
            assert s["surplusLocations"] is None, (
                f"horizon {h}: surplusLocations must be null, got {s['surplusLocations']!r}"
            )
            assert s["balancedLocations"] is None, (
                f"horizon {h}: balancedLocations must be null, got {s['balancedLocations']!r}"
            )
            assert s["vehiclesShort"] is None, (
                f"horizon {h}: vehiclesShort must be null, got {s['vehiclesShort']!r}"
            )

    def test_forecast_utilization_pct_empty_string_gives_null(self):
        """a-W3: ADP writes '' for NULL forecast_utilization_pct (supply_hours=0); must be null not 0.0%."""
        gap = rebalance_refresh.parse_gap_row({**_GAP_ROW, "forecast_utilization_pct": ""})
        views = rebalance_refresh.build_views(
            fleet_id="flt-rental", locations=_LOCATIONS,
            util_rows=[], demand_rows=[], gap_rows=[gap], outcome_rows=[],
            vehicle_ids={}, computed_iso=_COMPUTED,
        )
        gaps_body = next(b for _, s, b in views if s["dataset"] == "gaps")
        row = gaps_body["horizons"]["7"]["rows"][0]
        assert row["forecastUtilizationPct"] is None, (
            f"expected None for empty forecast_utilization_pct, got {row['forecastUtilizationPct']!r}"
        )



    def test_forecast_utilization_pct_is_percentage_not_fraction(self):
        """a-W1: ADP stores forecast_utilization_pct as a ratio (0-1); API contract is 0-100."""
        gap = rebalance_refresh.parse_gap_row({**_GAP_ROW, "forecast_utilization_pct": "0.962"})
        views = rebalance_refresh.build_views(
            fleet_id="flt-rental", locations=_LOCATIONS,
            util_rows=[], demand_rows=[], gap_rows=[gap], outcome_rows=[],
            vehicle_ids={}, computed_iso=_COMPUTED,
        )
        gaps_body = next(b for _, s, b in views if s["dataset"] == "gaps")
        loc_row = gaps_body["horizons"]["7"]["rows"][0]
        assert loc_row["forecastUtilizationPct"] == 96.2, (
            f"expected 96.2 (percentage), got {loc_row['forecastUtilizationPct']} (fraction?)"
        )



    def test_supply_vehicles_parsed_as_float_from_double_column(self):
        """a-C3: ADP's supply_vehicles is DOUBLE; Athena returns '5.0', not '5'."""
        row = {**_GAP_ROW, "supply_vehicles": "5.0"}
        parsed = rebalance_refresh.parse_gap_row(row)
        assert isinstance(parsed["supply_vehicles"], float)
        assert parsed["supply_vehicles"] == 5.0



    def test_utilization_pct_null_when_zero_avail(self):
        """M5 guard: utilizationPct must be None, never 0, when availableHours = 0."""
        r = rebalance_refresh.parse_utilization_row(
            {**_UTIL_ROW, "avail_h_7": "0.0", "on_rent_h_7": "5.0"})
        # The parser itself doesn't produce utilizationPct; build_views does.
        # But we can test _util_pct directly.
        assert rebalance_refresh._util_pct(5.0, 0.0) is None
        assert rebalance_refresh._util_pct(0.0, 0.0) is None

    def test_utilization_pct_computed_when_avail_nonzero(self):
        result = rebalance_refresh._util_pct(8.0, 16.0)
        assert result == 50.0


# ---------------------------------------------------------------------------
# fleet_locations — paged Query honours ExclusiveStartKey
# ---------------------------------------------------------------------------

class _FakeDdbClient:
    """Low-level DynamoDB client fake for fleet_locations tests."""

    def __init__(self, pages: list[list[dict]]):
        self._pages = pages
        self.call_count = 0

    def query(self, **kwargs):
        idx = 0
        lek = kwargs.get("ExclusiveStartKey")
        if lek is not None:
            idx = int(lek.get("_page", {}).get("N", "0"))
        self.call_count += 1
        page = self._pages[idx] if idx < len(self._pages) else []
        resp: dict = {"Items": page}
        if idx + 1 < len(self._pages):
            resp["LastEvaluatedKey"] = {"_page": {"N": str(idx + 1)}}
        return resp


def _loc_item(loc_id: str) -> dict:
    return {
        "fleetId": {"S": "flt-a"},
        "locationId": {"S": loc_id},
        "locationName": {"S": f"Location {loc_id}"},
        "metro": {"S": "Metro A"},
    }


class TestFleetLocations:
    def test_single_page_returns_all(self):
        client = _FakeDdbClient([[_loc_item("loc-1"), _loc_item("loc-2")]])
        locs = rebalance_refresh.fleet_locations(client, "tbl", "flt-a")
        assert len(locs) == 2
        assert {l["locationId"] for l in locs} == {"loc-1", "loc-2"}

    def test_paged_query_honours_exclusive_start_key(self):
        """M6: stopping after page 1 would return only one item."""
        page1 = [_loc_item("loc-1")]
        page2 = [_loc_item("loc-2")]
        client = _FakeDdbClient([page1, page2])
        locs = rebalance_refresh.fleet_locations(client, "tbl", "flt-a")
        assert len(locs) == 2
        assert client.call_count == 2

    def test_empty_fleet_returns_empty_list(self):
        client = _FakeDdbClient([[]])
        locs = rebalance_refresh.fleet_locations(client, "tbl", "flt-unknown")
        assert locs == []


# ---------------------------------------------------------------------------
# build_views — location filter and shape
# ---------------------------------------------------------------------------

_LOCATIONS = [
    {"locationId": "loc-a", "locationName": "Alpha", "metro": "Metro A",
     "district": "district-west", "locationType": "airport"},
]
_VID_MAP: dict = {"1HGCM82633A004352": "VEH-0001"}
_COMPUTED = "2026-10-14T06:40:00+00:00"

_PARSED_UTIL = [rebalance_refresh.parse_utilization_row(_UTIL_ROW)]  # loc-a
_PARSED_UTIL_OTHER = [rebalance_refresh.parse_utilization_row(
    {**_UTIL_ROW, "location_id": "loc-OTHER"})]  # belongs to another fleet

_PARSED_DEMAND = [rebalance_refresh.parse_demand_row(_DEMAND_ROW)]
_PARSED_GAPS = [rebalance_refresh.parse_gap_row(_GAP_ROW)]
_PARSED_OUTCOMES = [rebalance_refresh.parse_outcome_row(_OUTCOME_ROW)]


class TestBuildViews:
    def _call(self, util_rows=None, outcome_rows=None, fleet_id="flt-rental"):
        return rebalance_refresh.build_views(
            fleet_id=fleet_id,
            locations=_LOCATIONS,
            util_rows=util_rows if util_rows is not None else _PARSED_UTIL,
            demand_rows=_PARSED_DEMAND,
            gap_rows=_PARSED_GAPS,
            outcome_rows=outcome_rows if outcome_rows is not None else _PARSED_OUTCOMES,
            vehicle_ids=_VID_MAP,
            computed_iso=_COMPUTED,
        )

    def test_returns_four_views(self):
        views = self._call()
        assert len(views) == 4
        datasets = {scope["dataset"] for _, scope, _ in views}
        assert datasets == {"utilization", "demand", "gaps", "outcomes"}

    def test_all_views_carry_computed_at(self):
        views = self._call()
        for _, _, body in views:
            assert body["computed_at"] == _COMPUTED

    def test_build_views_drops_other_fleet_location(self):
        """M1: removing the location filter would include rows for loc-OTHER."""
        views = self._call(util_rows=_PARSED_UTIL_OTHER)
        util_body = next(b for _, s, b in views if s["dataset"] == "utilization")
        # No rows from loc-OTHER should appear in location dimension
        for window_rows in util_body["location"].values():
            assert all(r["locationId"] != "loc-OTHER" for r in window_rows)

    def test_utilization_pct_null_when_summary_avail_zero(self):
        """utilizationPct in summary must be null when availableHours = 0."""
        zero_row = rebalance_refresh.parse_utilization_row(
            {**_UTIL_ROW, "avail_h_1": "0.0", "on_rent_h_1": "5.0"})
        views = rebalance_refresh.build_views(
            fleet_id="flt-rental", locations=_LOCATIONS,
            util_rows=[zero_row], demand_rows=[], gap_rows=[], outcome_rows=[],
            vehicle_ids=_VID_MAP, computed_iso=_COMPUTED,
        )
        util_body = next(b for _, s, b in views if s["dataset"] == "utilization")
        loc_rows_1 = util_body["location"]["1"]
        assert len(loc_rows_1) == 1
        assert loc_rows_1[0]["utilizationPct"] is None

    def test_outcome_rows_filtered_by_fleet_id(self):
        other_outcome = rebalance_refresh.parse_outcome_row(
            {**_OUTCOME_ROW, "fleet_id": "flt-other"})
        views = self._call(outcome_rows=[other_outcome])
        outcomes_body = next(b for _, s, b in views if s["dataset"] == "outcomes")
        assert outcomes_body["rows"] == []

    def test_gaps_summary_counts_statuses(self):
        gap_deficit = rebalance_refresh.parse_gap_row({**_GAP_ROW, "status": "deficit", "vehicles_short": "3"})
        gap_surplus = rebalance_refresh.parse_gap_row({**_GAP_ROW, "status": "surplus", "vehicles_spare": "1"})
        views = rebalance_refresh.build_views(
            fleet_id="flt-rental", locations=_LOCATIONS,
            util_rows=[], demand_rows=[],
            gap_rows=[gap_deficit, gap_surplus],
            outcome_rows=[], vehicle_ids={}, computed_iso=_COMPUTED,
        )
        gaps_body = next(b for _, s, b in views if s["dataset"] == "gaps")
        h7 = gaps_body["horizons"]["7"]
        assert h7["summary"]["deficitLocations"] == 1
        assert h7["summary"]["surplusLocations"] == 1
        assert h7["summary"]["vehiclesShort"] == 3

    def test_build_views_drops_other_fleet_location_from_demand(self):
        """a-W7 demand filter: rows for locations not in this fleet must be absent."""
        other_demand = rebalance_refresh.parse_demand_row(
            {**_DEMAND_ROW, "location_id": "loc-OTHER"})
        views = rebalance_refresh.build_views(
            fleet_id="flt-rental", locations=_LOCATIONS,
            util_rows=[], demand_rows=[other_demand], gap_rows=[], outcome_rows=[],
            vehicle_ids={}, computed_iso=_COMPUTED,
        )
        demand_body = next(b for _, s, b in views if s["dataset"] == "demand")
        assert all(r["locationId"] != "loc-OTHER" for r in demand_body["rows"]), (
            "demand rows for loc-OTHER (not in this fleet) must be filtered out"
        )

    def test_build_views_drops_other_fleet_location_from_gaps(self):
        """a-W7 gaps filter (M5): rows for locations not in this fleet must be absent."""
        other_gap = rebalance_refresh.parse_gap_row(
            {**_GAP_ROW, "location_id": "loc-OTHER"})
        views = rebalance_refresh.build_views(
            fleet_id="flt-rental", locations=_LOCATIONS,
            util_rows=[], demand_rows=[], gap_rows=[other_gap], outcome_rows=[],
            vehicle_ids={}, computed_iso=_COMPUTED,
        )
        gaps_body = next(b for _, s, b in views if s["dataset"] == "gaps")
        for h in ("7", "30"):
            assert all(r["locationId"] != "loc-OTHER"
                       for r in gaps_body["horizons"][h]["rows"]), (
                f"horizon {h}: gap rows for loc-OTHER must be filtered out"
            )


        views = self._call()
        demand_body = next(b for _, s, b in views if s["dataset"] == "demand")
        rows = demand_body["rows"]
        assert len(rows) == 1
        # forecast_date=2026-10-17, run_date=2026-10-10 → 7 days
        assert rows[0]["horizonDays"] == 7


# ---------------------------------------------------------------------------
# refresh_rebalance_cache — integration-level (stubbed Athena + DynamoDB)
# ---------------------------------------------------------------------------

def _make_run_query_stub(by_table: dict):
    """adp_source.run_query stub: dispatches on SQL substring."""
    def _stub(sql, **_kw):
        for key, rows in by_table.items():
            if key in sql:
                return rows
        return []
    return _stub


class _GenerationTrackingPublish:
    """Simulates lifecycle_cache's generation-replacement.

    Per-fleet string calls each replace the live set (the bug); a single call
    with all fleet IDs keeps all fleets live (the fix).
    """
    def __init__(self):
        self.live: set = set()
        self.call_count = 0

    def __call__(self, fleet_ids, views: list) -> None:
        self.call_count += 1
        if isinstance(fleet_ids, str):
            self.live = {fleet_ids}          # per-fleet call: clobbers earlier ones
        else:
            self.live = set(fleet_ids)       # single call with all IDs: all survive


class _RecordingPublish:
    def __init__(self):
        self.calls: list[tuple] = []

    def __call__(self, fleet_ids, views: list) -> None:
        self.calls.append((fleet_ids, views))


class _SimpleDdbClient:
    """DynamoDB client returning a single page with one location."""

    def query(self, **kwargs):
        loc_id = "loc-a"
        return {
            "Items": [{
                "fleetId": {"S": "flt-rental"},
                "locationId": {"S": loc_id},
                "locationName": {"S": "Alpha"},
                "metro": {"S": "Metro A"},
                "district": {"S": "district-west"},
                "locationType": {"S": "airport"},
            }]
        }


_UTIL_ATHENA_ROW = dict(_UTIL_ROW)  # already string-valued
_DEMAND_ATHENA_ROW = dict(_DEMAND_ROW)
_GAP_ATHENA_ROW = dict(_GAP_ROW)
_OUTCOME_ATHENA_ROW = dict(_OUTCOME_ROW)


class TestRefreshRebalanceCache:
    def test_all_ok_returns_refreshed(self, monkeypatch, env_vars):
        monkeypatch.setattr(adp_source, "run_query", _make_run_query_stub({
            "vehicle_utilization_daily": [_UTIL_ATHENA_ROW],
            "fleet_bookings_forecast": [_DEMAND_ATHENA_ROW],
            "supply_demand_gaps_snapshot": [_GAP_ATHENA_ROW],
            "move_outcomes": [_OUTCOME_ATHENA_ROW],
        }))
        pub = _RecordingPublish()
        result = rebalance_refresh.refresh_rebalance_cache(
            None, _SimpleDdbClient(),
            fleet_ids=["flt-rental"],
            locations_table="tbl-locs",
            vehicles_map=_VID_MAP,
            now=datetime.datetime(2026, 10, 14, 6, 40, tzinfo=datetime.timezone.utc),
            publish=pub,
        )
        assert result["status"] == "refreshed"
        assert result["datasets"]["utilization"] == "ok"
        assert result["datasets"]["demand"] == "ok"
        assert len(pub.calls) == 1
        assert pub.calls[0][0] == ["flt-rental"]

    def test_failed_dataset_not_published(self, monkeypatch, env_vars):
        """M4: a failed dataset must not appear in the published views."""
        call_count = {"n": 0}

        def _failing_query(sql, **_kw):
            call_count["n"] += 1
            if "fleet_bookings_forecast" in sql:
                raise RuntimeError("Athena exploded")
            if "vehicle_utilization_daily" in sql:
                return [_UTIL_ATHENA_ROW]
            if "supply_demand_gaps_snapshot" in sql:
                return [_GAP_ATHENA_ROW]
            if "move_outcomes" in sql:
                return [_OUTCOME_ATHENA_ROW]
            return []

        monkeypatch.setattr(adp_source, "run_query", _failing_query)
        pub = _RecordingPublish()
        result = rebalance_refresh.refresh_rebalance_cache(
            None, _SimpleDdbClient(),
            fleet_ids=["flt-rental"],
            locations_table="tbl-locs",
            vehicles_map=_VID_MAP,
            now=datetime.datetime(2026, 10, 14, 6, 40, tzinfo=datetime.timezone.utc),
            publish=pub,
        )
        assert result["status"] == "partial"
        assert result["datasets"]["demand"] == "failed"
        assert result["datasets"]["utilization"] == "ok"
        # The published views must not include a demand view.
        if pub.calls:
            published_datasets = {scope["dataset"] for _, scope, _ in pub.calls[0][1]}
            assert "demand" not in published_datasets

    def test_all_datasets_fail_raises(self, monkeypatch, env_vars):
        def _always_fail(sql, **_kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(adp_source, "run_query", _always_fail)
        with pytest.raises(RuntimeError, match="rebalance cache refresh failed"):
            rebalance_refresh.refresh_rebalance_cache(
                None, _SimpleDdbClient(),
                fleet_ids=["flt-rental"],
                locations_table="tbl-locs",
                vehicles_map=_VID_MAP,
                now=datetime.datetime(2026, 10, 14, 6, 40, tzinfo=datetime.timezone.utc),
                publish=_RecordingPublish(),
            )

    def test_error_message_contains_only_type_names(self, monkeypatch, env_vars):
        """Exception TYPE names only — never Athena SQL or query literals."""
        def _failing_query(sql, **_kw):
            raise ValueError("SECRET SQL CONTENT: SELECT * FROM secret_table")

        monkeypatch.setattr(adp_source, "run_query", _failing_query)
        with pytest.raises(RuntimeError) as exc_info:
            rebalance_refresh.refresh_rebalance_cache(
                None, _SimpleDdbClient(),
                fleet_ids=["flt-rental"],
                locations_table="tbl-locs",
                vehicles_map=_VID_MAP,
                now=datetime.datetime(2026, 10, 14, 6, 40, tzinfo=datetime.timezone.utc),
                publish=_RecordingPublish(),
            )
        msg = str(exc_info.value)
        assert "SECRET SQL CONTENT" not in msg
        assert "ValueError" in msg

    def test_multiple_fleets_published_once_with_all_fleet_ids(self, monkeypatch, env_vars):
        """a-W3: all fleets must be passed in one publish call so no generation clobbers another."""
        monkeypatch.setattr(adp_source, "run_query", _make_run_query_stub({
            "vehicle_utilization_daily": [_UTIL_ATHENA_ROW],
            "fleet_bookings_forecast": [_DEMAND_ATHENA_ROW],
            "supply_demand_gaps_snapshot": [_GAP_ATHENA_ROW],
            "move_outcomes": [_OUTCOME_ATHENA_ROW],
        }))
        gen = _GenerationTrackingPublish()
        rebalance_refresh.refresh_rebalance_cache(
            None, _SimpleDdbClient(),
            fleet_ids=["flt-a", "flt-b"],
            locations_table="tbl-locs",
            vehicles_map={},
            now=datetime.datetime(2026, 10, 14, 6, 40, tzinfo=datetime.timezone.utc),
            publish=gen,
        )
        assert "flt-a" in gen.live, (
            "fleet-a was clobbered; publish all fleets in one call with fleet_ids=list"
        )
        assert "flt-b" in gen.live
        assert gen.call_count == 1, f"expected 1 publish call, got {gen.call_count}"

    def test_multiple_fleets_each_published(self, monkeypatch, env_vars):
        monkeypatch.setattr(adp_source, "run_query", _make_run_query_stub({
            "vehicle_utilization_daily": [_UTIL_ATHENA_ROW],
            "fleet_bookings_forecast": [_DEMAND_ATHENA_ROW],
            "supply_demand_gaps_snapshot": [_GAP_ATHENA_ROW],
            "move_outcomes": [_OUTCOME_ATHENA_ROW],
        }))
        pub = _RecordingPublish()
        rebalance_refresh.refresh_rebalance_cache(
            None, _SimpleDdbClient(),
            fleet_ids=["flt-a", "flt-b"],
            locations_table="tbl-locs",
            vehicles_map={},
            now=datetime.datetime(2026, 10, 14, 6, 40, tzinfo=datetime.timezone.utc),
            publish=pub,
        )
        assert len(pub.calls) == 1
        assert set(pub.calls[0][0]) == {"flt-a", "flt-b"}


    def test_each_fleet_views_loadable_after_refresh(self, monkeypatch, env_vars):
        """a-W1: every fleet's four views must be loadable after refresh.

        Pins the property that mutant a-W3-lastfleet breaks: ``all_successful =
        list(successful_views)`` inside the fleet loop resets the accumulator, so
        only the last fleet's views are published.  Loading ``flt-a``'s views then
        raises ViewUnavailable because its S3 objects are absent.

        Uses the real ``lifecycle_cache.publish`` writing into an in-memory FakeS3
        (matching how ``index._pub`` does it), then loads each fleet's four datasets
        through ``rebalance_source.load`` and asserts ``scope["fleetId"]``.
        """
        from unittest.mock import patch

        from services.fleet_intelligence import lifecycle_cache, rebalance_source
        from services.fleet_intelligence.tests._views import FakeS3

        monkeypatch.setattr(adp_source, "run_query", _make_run_query_stub({
            "vehicle_utilization_daily": [_UTIL_ATHENA_ROW],
            "fleet_bookings_forecast": [_DEMAND_ATHENA_ROW],
            "supply_demand_gaps_snapshot": [_GAP_ATHENA_ROW],
            "move_outcomes": [_OUTCOME_ATHENA_ROW],
        }))

        s3 = FakeS3()
        now = datetime.datetime(2026, 10, 14, 6, 40, tzinfo=datetime.timezone.utc)

        def _pub(fleet_ids: list, views: list) -> None:
            root = lifecycle_cache.rebalance_views_root()
            lifecycle_cache.publish(
                0,
                [(lifecycle_cache.KIND_REBALANCE, name, scope, body)
                 for name, scope, body in views],
                computed_at=now,
                kinds=[lifecycle_cache.KIND_REBALANCE],
                fleets=list(fleet_ids),
                root=root,
                s3_client=s3,
            )

        with patch.object(lifecycle_cache, "_client", lambda _c: s3), \
             patch.object(lifecycle_cache, "utcnow", lambda: now):
            rebalance_refresh.refresh_rebalance_cache(
                None, _SimpleDdbClient(),
                fleet_ids=["flt-a", "flt-b"],
                locations_table="tbl-locs",
                vehicles_map={},
                now=now,
                publish=_pub,
            )

            for fleet_id in ("flt-a", "flt-b"):
                for dataset in ("utilization", "demand", "gaps", "outcomes"):
                    view = rebalance_source.load(dataset, fleet_id)
                    assert view["scope"]["fleetId"] == fleet_id, (
                        f"fleet {fleet_id!r} dataset {dataset!r}: "
                        f"scope.fleetId={view['scope'].get('fleetId')!r}"
                    )
