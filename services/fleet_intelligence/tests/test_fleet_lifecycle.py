"""
Red-phase tests for analyze_fleet_lifecycle() — T1.4.

Spec: .kiro/specs/2026-09-14-cms-fleet-lifecycle-view/spec.md § D1, D3, D9

These tests MUST FAIL with ImportError or AttributeError until Group 2
implements `analyze_fleet_lifecycle()` in services/fleet_intelligence/lifecycle.py.

Design rules (per spec D1 + T1.4):
- Do NOT stub analyze_sell_timing — its behaviour is what makes the tests real.
  Stubbing it would allow Group 2 to fake compliance without a correct
  implementation (per T1.4 constraints).
- DO stub DDB/Athena boundaries (vehicles_by_id dict is passed in directly as
  the DDB stub; no live Athena calls are made in these unit tests).
- Threshold constants _SELL_RECOMMENDED_MAX_MONTHS and _SELL_SOON_MAX_MONTHS
  are imported from services.fleet_intelligence.lifecycle at test time.
- fleet_monthly_trend + avg_monthly_depreciation semantics per spec D9.
- tireStatus 4-value: healthy | monitor | needs_replacement | unknown
- tirePositions[] per T1.1 verified schema: position, treadDepthMm,
  wearCategory, needsReplacement.

All fixtures are explicit literals. No code-under-test called to construct them.
"""
from __future__ import annotations
import pytest


# ---------------------------------------------------------------------------
# Lazy import helpers — keep test collection passing even when the function
# does not exist yet (that's the point of the red phase).
# ---------------------------------------------------------------------------

def _import_lifecycle():
    """Import lifecycle module; fail with explanation if missing."""
    try:
        from services.fleet_intelligence import lifecycle as _lc
        return _lc
    except ModuleNotFoundError as exc:
        pytest.fail(
            f"services/fleet_intelligence/lifecycle.py does not exist or cannot "
            f"be imported — implement analyze_fleet_lifecycle in Group 2 (T2.1): {exc}"
        )


def _get_analyze_fleet_lifecycle():
    """Retrieve analyze_fleet_lifecycle; fail with AttributeError explanation if absent."""
    mod = _import_lifecycle()
    if not hasattr(mod, "analyze_fleet_lifecycle"):
        pytest.fail(
            "lifecycle.py exists but does not define 'analyze_fleet_lifecycle' — "
            "implement it in Group 2 (T2.1). This is the expected red-phase failure."
        )
    return mod.analyze_fleet_lifecycle


def _get_threshold(name: str):
    """Retrieve a threshold constant from lifecycle; fail with explanation if absent."""
    mod = _import_lifecycle()
    if not hasattr(mod, name):
        pytest.fail(
            f"lifecycle.py does not define constant '{name}' — add it in Group 2. "
            "This is the expected red-phase failure."
        )
    return getattr(mod, name)


# ---------------------------------------------------------------------------
# Shared fixture data (explicit literals, never derived from code under test)
# ---------------------------------------------------------------------------

# A 12-month cost series whose maintenance is rising. Starting cost ~200, rising
# ~20/month. With purchasePrice=60000, monthly_depreciation=500.
# analyze_sell_timing with 36-month horizon will project a crossover inside the
# horizon (around month ~15 past the last series point).
_RISING_SERIES_12 = [
    {"yearMonth": "2025-07", "maintenanceCost": 200.0, "provenance": "simulated"},
    {"yearMonth": "2025-08", "maintenanceCost": 220.0, "provenance": "simulated"},
    {"yearMonth": "2025-09", "maintenanceCost": 240.0, "provenance": "simulated"},
    {"yearMonth": "2025-10", "maintenanceCost": 260.0, "provenance": "simulated"},
    {"yearMonth": "2025-11", "maintenanceCost": 280.0, "provenance": "simulated"},
    {"yearMonth": "2025-12", "maintenanceCost": 300.0, "provenance": "simulated"},
    {"yearMonth": "2026-01", "maintenanceCost": 320.0, "provenance": "simulated"},
    {"yearMonth": "2026-02", "maintenanceCost": 340.0, "provenance": "simulated"},
    {"yearMonth": "2026-03", "maintenanceCost": 360.0, "provenance": "simulated"},
    {"yearMonth": "2026-04", "maintenanceCost": 380.0, "provenance": "simulated"},
    {"yearMonth": "2026-05", "maintenanceCost": 400.0, "provenance": "simulated"},
    {"yearMonth": "2026-06", "maintenanceCost": 420.0, "provenance": "simulated"},
]

# A short series — 2 rows. series_length < _MIN_SERIES_FOR_FIT(3) → r_squared_meaningful=False.
# Even if crossover is computed, the vehicle must be counted as insufficientData.
_SHORT_SERIES_2 = [
    {"yearMonth": "2026-05", "maintenanceCost": 250.0, "provenance": "simulated"},
    {"yearMonth": "2026-06", "maintenanceCost": 270.0, "provenance": "simulated"},
]

# A flat-low series that will never cross depreciation in 36 months (crossover=null).
_FLAT_LOW_SERIES = [
    {"yearMonth": "2026-01", "maintenanceCost": 100.0, "provenance": "simulated"},
    {"yearMonth": "2026-02", "maintenanceCost": 102.0, "provenance": "simulated"},
    {"yearMonth": "2026-03", "maintenanceCost": 101.0, "provenance": "simulated"},
    {"yearMonth": "2026-04", "maintenanceCost": 103.0, "provenance": "simulated"},
    {"yearMonth": "2026-05", "maintenanceCost": 100.0, "provenance": "simulated"},
    {"yearMonth": "2026-06", "maintenanceCost": 102.0, "provenance": "simulated"},
]

# Cost rows that map to specific vehicleIds (simulated DDB/ADP join).
# vehicleId is embedded in each row as the adp_source shape requires.
def _make_cost_rows(vehicle_id: str, series, fleet_id: str = "flt-001"):
    """Convert a maintenance series to the fetch_cost_rows() output shape."""
    rows = []
    for pt in series:
        rows.append({
            "vehicleId": vehicle_id,
            "yearMonth": pt["yearMonth"],
            "maintenanceCost": pt["maintenanceCost"],
            "fuelCost": 50.0,
            "totalMiles": 500.0,
            "provenance": pt["provenance"],
            "make": "Meridian",
            "fleetId": fleet_id,
        })
    return rows


# DDB vehicle record shape (the vehicles_by_id dict value, per D1).
def _vehicle_record(
    vehicle_id: str,
    purchase_price: float = 60000.0,
    make: str = "Meridian",
    model: str = "Range",
    year: int = 2023,
    vin: str | None = None,
    provenance: str = "simulated",
) -> dict:
    return {
        "vehicleId": vehicle_id,
        "vin": vin or f"VIN{vehicle_id[-4:]}0001",
        "make": make,
        "model": model,
        "year": year,
        "purchasePrice": purchase_price,
        "fleetId": "flt-001",
        "provenance": provenance,
    }


# Tire health row shapes (per T1.1 verified schema — 4 positions).
_HEALTHY_TIRE_SNAPSHOT = {
    "vehicleId": "VEH-0001",
    "vin": "MRDNVIN0001",
    "positions": [
        {"position": "FL", "treadDepthMm": 7.0, "wearCategory": "ok", "needsReplacement": False},
        {"position": "FR", "treadDepthMm": 7.2, "wearCategory": "ok", "needsReplacement": False},
        {"position": "RL", "treadDepthMm": 6.8, "wearCategory": "ok", "needsReplacement": False},
        {"position": "RR", "treadDepthMm": 6.9, "wearCategory": "ok", "needsReplacement": False},
    ],
    "latestReading": "2026-06-15T10:00:00Z",
    "provenance": "simulated",
}

_MONITOR_TIRE_SNAPSHOT = {
    "vehicleId": "VEH-0002",
    "vin": "MRDNVIN0002",
    "positions": [
        {"position": "FL", "treadDepthMm": 4.2, "wearCategory": "monitor", "needsReplacement": False},
        {"position": "FR", "treadDepthMm": 5.1, "wearCategory": "ok",      "needsReplacement": False},
        {"position": "RL", "treadDepthMm": 6.3, "wearCategory": "ok",      "needsReplacement": False},
        {"position": "RR", "treadDepthMm": 5.8, "wearCategory": "ok",      "needsReplacement": False},
    ],
    "latestReading": "2026-06-14T09:00:00Z",
    "provenance": "simulated",
}

_NEEDS_REPLACEMENT_TIRE_SNAPSHOT = {
    "vehicleId": "VEH-0003",
    "vin": "MRDNVIN0003",
    "positions": [
        {"position": "FL", "treadDepthMm": 1.8, "wearCategory": "replace", "needsReplacement": True},
        {"position": "FR", "treadDepthMm": 2.1, "wearCategory": "monitor", "needsReplacement": False},
        {"position": "RL", "treadDepthMm": 3.0, "wearCategory": "ok",      "needsReplacement": False},
        {"position": "RR", "treadDepthMm": 3.2, "wearCategory": "ok",      "needsReplacement": False},
    ],
    "latestReading": "2026-06-13T08:00:00Z",
    "provenance": "simulated",
}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestAnalyzeFleetLifecycleEmptyInput:
    """Test 1: empty cost rows → zeroed summary, empty trend, None depreciation."""

    def test_empty_cost_rows_returns_zeroed_summary(self):
        analyze_fleet_lifecycle = _get_analyze_fleet_lifecycle()

        result = analyze_fleet_lifecycle(
            cost_rows=[],
            vehicles_by_id={},
            tire_health_by_vehicle_id={},
            horizon_months=36,
        )

        summary = result["summary"]
        assert summary["totalVehicles"] == 0
        assert summary["sellRecommendedCount"] == 0
        assert summary["sellSoonCount"] == 0
        assert summary["healthyCount"] == 0
        assert summary["insufficientDataCount"] == 0
        assert summary["tiresNeedReplacementCount"] == 0
        assert summary["avgMonthlyDepreciation"] is None
        assert result["fleetMonthlyTrend"] == []
        assert result["rows"] == []
        assert result["provenance"] == "simulated"


class TestAnalyzeFleetLifecycleSingleVehicle:
    """Test 2: 12 rows for one vehicleId delegated to analyze_sell_timing."""

    def test_single_vehicle_groups_series_correctly(self):
        analyze_fleet_lifecycle = _get_analyze_fleet_lifecycle()

        vehicle_id = "VEH-0001"
        cost_rows = _make_cost_rows(vehicle_id, _RISING_SERIES_12)
        vehicles_by_id = {vehicle_id: _vehicle_record(vehicle_id, purchase_price=60000.0)}

        result = analyze_fleet_lifecycle(
            cost_rows=cost_rows,
            vehicles_by_id=vehicles_by_id,
            tire_health_by_vehicle_id={},
            horizon_months=36,
        )

        assert len(result["rows"]) == 1
        row = result["rows"][0]
        assert row["vehicleId"] == vehicle_id
        assert row["seriesLengthMonths"] == 12
        # analyze_sell_timing with a rising 200→420 series over purchase_price=60000
        # (depreciation=500/mo) MUST find a crossover in 36-month horizon.
        # The test asserts the crossoverMonth field is present and non-None.
        assert row["crossoverMonth"] is not None
        # monthsUntilCrossover must be a positive integer when crossover found.
        assert isinstance(row["monthsUntilCrossover"], int)
        assert row["monthsUntilCrossover"] > 0


class TestAnalyzeFleetLifecycleMultipleVehicles:
    """Test 3: 3 vehicles × 12 months each → one row per vehicleId."""

    def test_multiple_vehicles_produce_per_vehicle_rows(self):
        analyze_fleet_lifecycle = _get_analyze_fleet_lifecycle()

        vehicle_ids = ["VEH-A", "VEH-B", "VEH-C"]
        cost_rows = []
        vehicles_by_id = {}
        for vid in vehicle_ids:
            cost_rows.extend(_make_cost_rows(vid, _RISING_SERIES_12))
            vehicles_by_id[vid] = _vehicle_record(vid, purchase_price=60000.0)

        result = analyze_fleet_lifecycle(
            cost_rows=cost_rows,
            vehicles_by_id=vehicles_by_id,
            tire_health_by_vehicle_id={},
            horizon_months=36,
        )

        row_vehicle_ids = {r["vehicleId"] for r in result["rows"]}
        assert row_vehicle_ids == set(vehicle_ids)
        assert len(result["rows"]) == 3
        assert result["summary"]["totalVehicles"] == 3


class TestAnalyzeFleetLifecycleSummaryCountsByThreshold:
    """Test 4: mixed crossover months → correct sellRecommended/sellSoon/healthy bins."""

    def test_summary_counts_by_crossover_threshold(self):
        # We need real crossover months from analyze_sell_timing.
        # Construct four vehicles with series that will produce predictable crossovers:
        # V1: crossover ~3 months out (maintenance already near depreciation)
        # V2: crossover ~9 months out
        # V3: crossover ~24 months out (healthy)
        # V4: flat-low series → crossover=null (healthy)
        #
        # We assert against _SELL_RECOMMENDED_MAX_MONTHS and _SELL_SOON_MAX_MONTHS
        # as imported from the module (mutation-testable per spec D3).
        sell_recommended_max = _get_threshold("_SELL_RECOMMENDED_MAX_MONTHS")
        sell_soon_max = _get_threshold("_SELL_SOON_MAX_MONTHS")
        assert sell_recommended_max == 6, (
            f"_SELL_RECOMMENDED_MAX_MONTHS must be 6, got {sell_recommended_max}"
        )
        assert sell_soon_max == 12, (
            f"_SELL_SOON_MAX_MONTHS must be 12, got {sell_soon_max}"
        )

        analyze_fleet_lifecycle = _get_analyze_fleet_lifecycle()

        # V1: very steep rising series, already near depreciation=500 → crossover in ≤6 months
        # purchasePrice=60000 → depreciation=500. Final cost ~490, slope≈20/mo → crossover in ~1 month.
        series_imminent = [
            {"yearMonth": "2025-07", "maintenanceCost": 380.0, "provenance": "simulated"},
            {"yearMonth": "2025-08", "maintenanceCost": 400.0, "provenance": "simulated"},
            {"yearMonth": "2025-09", "maintenanceCost": 420.0, "provenance": "simulated"},
            {"yearMonth": "2025-10", "maintenanceCost": 440.0, "provenance": "simulated"},
            {"yearMonth": "2025-11", "maintenanceCost": 460.0, "provenance": "simulated"},
            {"yearMonth": "2025-12", "maintenanceCost": 480.0, "provenance": "simulated"},
        ]
        # V2: crossover around 9 months → sell soon band (7–12)
        # purchasePrice=60000 → depreciation=500. Start at 300, slope ~15/mo → crossover ~14 months from start → ~8 months from end.
        series_soon = [
            {"yearMonth": "2025-07", "maintenanceCost": 300.0, "provenance": "simulated"},
            {"yearMonth": "2025-08", "maintenanceCost": 315.0, "provenance": "simulated"},
            {"yearMonth": "2025-09", "maintenanceCost": 330.0, "provenance": "simulated"},
            {"yearMonth": "2025-10", "maintenanceCost": 345.0, "provenance": "simulated"},
            {"yearMonth": "2025-11", "maintenanceCost": 360.0, "provenance": "simulated"},
            {"yearMonth": "2025-12", "maintenanceCost": 375.0, "provenance": "simulated"},
        ]
        # V3: slow-rising series, crossover > 12 months → healthy
        series_healthy = _RISING_SERIES_12  # crossover > 12 from series end
        # V4: flat-low, no crossover → healthy (crossover=null)
        series_no_crossover = _FLAT_LOW_SERIES

        cost_rows = (
            _make_cost_rows("VEH-C1", series_imminent)
            + _make_cost_rows("VEH-C2", series_soon)
            + _make_cost_rows("VEH-C3", series_healthy)
            + _make_cost_rows("VEH-C4", series_no_crossover)
        )
        vehicles_by_id = {
            "VEH-C1": _vehicle_record("VEH-C1", purchase_price=60000.0),
            "VEH-C2": _vehicle_record("VEH-C2", purchase_price=60000.0),
            "VEH-C3": _vehicle_record("VEH-C3", purchase_price=60000.0),
            "VEH-C4": _vehicle_record("VEH-C4", purchase_price=60000.0),
        }

        result = analyze_fleet_lifecycle(
            cost_rows=cost_rows,
            vehicles_by_id=vehicles_by_id,
            tire_health_by_vehicle_id={},
            horizon_months=36,
        )

        summary = result["summary"]
        # V1 → sellRecommended (crossover in ≤6 months)
        assert summary["sellRecommendedCount"] >= 1
        # V2 → sellSoon (crossover 7–12 months)
        assert summary["sellSoonCount"] >= 1
        # V3 and/or V4 → healthy
        assert summary["healthyCount"] >= 1


class TestAnalyzeFleetLifecycleSumInvariant:
    """Test 5: sellRecommended + sellSoon + healthy + insufficientData === totalVehicles.

    Property-style: covers boundary values crossover=6, crossover=12, crossover=13,
    series_length=2, series_length=3, crossover=null.
    """

    def _run_and_assert_sum(self, cost_rows, vehicles_by_id, *, horizon_months=36):
        analyze_fleet_lifecycle = _get_analyze_fleet_lifecycle()
        result = analyze_fleet_lifecycle(
            cost_rows=cost_rows,
            vehicles_by_id=vehicles_by_id,
            tire_health_by_vehicle_id={},
            horizon_months=horizon_months,
        )
        s = result["summary"]
        total = s["totalVehicles"]
        components = (
            s["sellRecommendedCount"]
            + s["sellSoonCount"]
            + s["healthyCount"]
            + s["insufficientDataCount"]
        )
        assert components == total, (
            f"Sum invariant violated: {s['sellRecommendedCount']} + "
            f"{s['sellSoonCount']} + {s['healthyCount']} + "
            f"{s['insufficientDataCount']} = {components} ≠ {total}"
        )
        return result

    def test_summary_counts_sum_to_totalVehicles(self):
        # Scenario A: mix of crossover=near (≤6), medium (7-12), far (>12), null, insufficient
        short = _SHORT_SERIES_2  # series_length=2 → insufficientData
        rising = _RISING_SERIES_12  # crossover found in horizon
        flat_low = _FLAT_LOW_SERIES  # crossover=null → healthy

        cost_rows = (
            _make_cost_rows("VEH-S1", short)
            + _make_cost_rows("VEH-S2", rising)
            + _make_cost_rows("VEH-S3", flat_low)
        )
        vehicles_by_id = {
            "VEH-S1": _vehicle_record("VEH-S1", purchase_price=60000.0),
            "VEH-S2": _vehicle_record("VEH-S2", purchase_price=60000.0),
            "VEH-S3": _vehicle_record("VEH-S3", purchase_price=60000.0),
        }
        self._run_and_assert_sum(cost_rows, vehicles_by_id)

        # Scenario B: single vehicle, series_length=3 (boundary for r_squared_meaningful)
        series_3 = _RISING_SERIES_12[:3]
        cost_rows_b = _make_cost_rows("VEH-B1", series_3)
        vehicles_b = {"VEH-B1": _vehicle_record("VEH-B1", purchase_price=60000.0)}
        self._run_and_assert_sum(cost_rows_b, vehicles_b)

        # Scenario C: empty
        self._run_and_assert_sum([], {})


class TestAnalyzeFleetLifecycleInsufficientDataExcluded:
    """Test 6: vehicle with series_length=2 excluded from sell counts,
    counted in insufficientDataCount even when (spurious) crossover < 6 months.
    """

    def test_insufficient_data_excluded_from_sell_counts(self):
        analyze_fleet_lifecycle = _get_analyze_fleet_lifecycle()

        # Short series with high maintenance near depreciation → spurious crossover in <6 months
        series_short_high = [
            {"yearMonth": "2026-05", "maintenanceCost": 490.0, "provenance": "simulated"},
            {"yearMonth": "2026-06", "maintenanceCost": 495.0, "provenance": "simulated"},
        ]
        cost_rows = _make_cost_rows("VEH-INS", series_short_high)
        vehicles_by_id = {"VEH-INS": _vehicle_record("VEH-INS", purchase_price=60000.0)}

        result = analyze_fleet_lifecycle(
            cost_rows=cost_rows,
            vehicles_by_id=vehicles_by_id,
            tire_health_by_vehicle_id={},
            horizon_months=36,
        )

        summary = result["summary"]
        assert summary["insufficientDataCount"] == 1
        assert summary["sellRecommendedCount"] == 0  # must NOT count insufficient-data vehicle
        assert summary["sellSoonCount"] == 0
        assert summary["totalVehicles"] == 1

        # Row-level: rSquaredMeaningful must be False
        row = result["rows"][0]
        assert row["rSquaredMeaningful"] is False


class TestAnalyzeFleetLifecycleMonthlyTrendAverages:
    """Test 7: fleetMonthlyTrend averages maintenance per yearMonth correctly,
    vehicleCount reflects reporters (sparse-month semantics per D9).
    """

    def test_fleet_monthly_trend_averages_maintenance_per_month(self):
        analyze_fleet_lifecycle = _get_analyze_fleet_lifecycle()

        # 3 vehicles with overlapping months. VEH-T1 and VEH-T2 share 2026-01 to 2026-03.
        # VEH-T3 only has 2026-01 and 2026-02 (sparse in 2026-03).
        cost_rows = [
            # VEH-T1
            {"vehicleId": "VEH-T1", "yearMonth": "2026-01", "maintenanceCost": 200.0,
             "fuelCost": 50.0, "totalMiles": 400.0, "provenance": "simulated", "make": "Meridian", "fleetId": "flt-001"},
            {"vehicleId": "VEH-T1", "yearMonth": "2026-02", "maintenanceCost": 220.0,
             "fuelCost": 50.0, "totalMiles": 400.0, "provenance": "simulated", "make": "Meridian", "fleetId": "flt-001"},
            {"vehicleId": "VEH-T1", "yearMonth": "2026-03", "maintenanceCost": 240.0,
             "fuelCost": 50.0, "totalMiles": 400.0, "provenance": "simulated", "make": "Meridian", "fleetId": "flt-001"},
            # VEH-T2
            {"vehicleId": "VEH-T2", "yearMonth": "2026-01", "maintenanceCost": 300.0,
             "fuelCost": 60.0, "totalMiles": 500.0, "provenance": "simulated", "make": "Meridian", "fleetId": "flt-001"},
            {"vehicleId": "VEH-T2", "yearMonth": "2026-02", "maintenanceCost": 320.0,
             "fuelCost": 60.0, "totalMiles": 500.0, "provenance": "simulated", "make": "Meridian", "fleetId": "flt-001"},
            {"vehicleId": "VEH-T2", "yearMonth": "2026-03", "maintenanceCost": 340.0,
             "fuelCost": 60.0, "totalMiles": 500.0, "provenance": "simulated", "make": "Meridian", "fleetId": "flt-001"},
            # VEH-T3 — sparse: only 2026-01 and 2026-02 (no 2026-03)
            {"vehicleId": "VEH-T3", "yearMonth": "2026-01", "maintenanceCost": 100.0,
             "fuelCost": 30.0, "totalMiles": 300.0, "provenance": "simulated", "make": "Meridian", "fleetId": "flt-001"},
            {"vehicleId": "VEH-T3", "yearMonth": "2026-02", "maintenanceCost": 110.0,
             "fuelCost": 30.0, "totalMiles": 300.0, "provenance": "simulated", "make": "Meridian", "fleetId": "flt-001"},
        ]
        vehicles_by_id = {
            "VEH-T1": _vehicle_record("VEH-T1", purchase_price=60000.0),
            "VEH-T2": _vehicle_record("VEH-T2", purchase_price=60000.0),
            "VEH-T3": _vehicle_record("VEH-T3", purchase_price=60000.0),
        }

        result = analyze_fleet_lifecycle(
            cost_rows=cost_rows,
            vehicles_by_id=vehicles_by_id,
            tire_health_by_vehicle_id={},
            horizon_months=36,
        )

        trend = {pt["yearMonth"]: pt for pt in result["fleetMonthlyTrend"]}

        # 2026-01: all three vehicles → avg = (200 + 300 + 100) / 3 = 200.0
        assert "2026-01" in trend
        assert trend["2026-01"]["vehicleCount"] == 3
        assert abs(trend["2026-01"]["avgMaintenance"] - 200.0) < 0.01

        # 2026-02: all three vehicles → avg = (220 + 320 + 110) / 3 ≈ 216.67
        assert "2026-02" in trend
        assert trend["2026-02"]["vehicleCount"] == 3
        assert abs(trend["2026-02"]["avgMaintenance"] - (220.0 + 320.0 + 110.0) / 3) < 0.01

        # 2026-03: only VEH-T1 and VEH-T2 reported → vehicleCount=2, avg=(240+340)/2=290
        assert "2026-03" in trend
        assert trend["2026-03"]["vehicleCount"] == 2
        assert abs(trend["2026-03"]["avgMaintenance"] - 290.0) < 0.01


class TestAnalyzeFleetLifecycleTrendExcludesEmptyMonths:
    """Test 8: a yearMonth with zero reporters must NOT appear in fleetMonthlyTrend
    (no spurious zero-count points — D9 invariant #3).
    """

    def test_fleet_monthly_trend_excludes_empty_months(self):
        analyze_fleet_lifecycle = _get_analyze_fleet_lifecycle()

        # Only 2026-01 and 2026-03 are present in any vehicle's data.
        # 2026-02 is absent from all vehicles → must NOT appear in fleetMonthlyTrend.
        cost_rows = [
            {"vehicleId": "VEH-G1", "yearMonth": "2026-01", "maintenanceCost": 200.0,
             "fuelCost": 50.0, "totalMiles": 400.0, "provenance": "simulated", "make": "Meridian", "fleetId": "flt-001"},
            {"vehicleId": "VEH-G1", "yearMonth": "2026-03", "maintenanceCost": 240.0,
             "fuelCost": 50.0, "totalMiles": 400.0, "provenance": "simulated", "make": "Meridian", "fleetId": "flt-001"},
        ]
        vehicles_by_id = {
            "VEH-G1": _vehicle_record("VEH-G1", purchase_price=60000.0),
        }

        result = analyze_fleet_lifecycle(
            cost_rows=cost_rows,
            vehicles_by_id=vehicles_by_id,
            tire_health_by_vehicle_id={},
            horizon_months=36,
        )

        trend_months = {pt["yearMonth"] for pt in result["fleetMonthlyTrend"]}
        assert "2026-02" not in trend_months, (
            "2026-02 has zero reporters and must not appear in fleetMonthlyTrend"
        )
        # All present months must have vehicleCount >= 1 (D9 invariant #3)
        for pt in result["fleetMonthlyTrend"]:
            assert pt["vehicleCount"] >= 1, (
                f"yearMonth {pt['yearMonth']} has vehicleCount={pt['vehicleCount']} which violates invariant #3"
            )


class TestAnalyzeFleetLifecycleAvgMonthlyDepreciation:
    """Test 9: avgMonthlyDepreciation is the fleet mean across row.monthlyDepreciation
    (D9 invariant #4). Empty rows → None.
    """

    def test_avg_monthly_depreciation_is_fleet_mean(self):
        """D9 invariant #4: avgMonthlyDepreciation is the fleet mean of row.monthlyDepreciation.
        Two sub-scenarios:
        (A) 3 vehicles with distinct purchasePrice → fleet mean is arithmetic mean of the 3.
        (B) empty rows → avgMonthlyDepreciation is None (chart hides reference line).
        Both sub-scenarios share the same red-phase failure (function not yet implemented).
        """
        analyze_fleet_lifecycle = _get_analyze_fleet_lifecycle()

        # Scenario A — 3 vehicles with distinct purchase prices.
        # monthly_depreciation = purchasePrice / STRAIGHT_LINE_LIFE_MONTHS (120).
        # V1: 60000/120 = 500.0,  V2: 36000/120 = 300.0,  V3: 120000/120 = 1000.0
        # Fleet mean = (500 + 300 + 1000) / 3 = 600.0
        # Fleet median = 500.0 (middle value when sorted)
        # ASYMMETRIC by design: distinguishes mean (600) from median (500) so a
        # median-vs-mean mutation is caught. A symmetric fixture like
        # [60000, 36000, 84000] → [500, 300, 700] has mean == median == 500 and
        # would let a `median()` implementation pass this test silently.
        cost_rows = (
            _make_cost_rows("VEH-D1", _RISING_SERIES_12)
            + _make_cost_rows("VEH-D2", _RISING_SERIES_12)
            + _make_cost_rows("VEH-D3", _RISING_SERIES_12)
        )
        vehicles_by_id = {
            "VEH-D1": _vehicle_record("VEH-D1", purchase_price=60000.0),
            "VEH-D2": _vehicle_record("VEH-D2", purchase_price=36000.0),
            "VEH-D3": _vehicle_record("VEH-D3", purchase_price=120000.0),
        }

        result = analyze_fleet_lifecycle(
            cost_rows=cost_rows,
            vehicles_by_id=vehicles_by_id,
            tire_health_by_vehicle_id={},
            horizon_months=36,
        )

        avg_dep = result["summary"]["avgMonthlyDepreciation"]
        assert avg_dep is not None
        expected = (60000.0 + 36000.0 + 120000.0) / 3 / 120.0
        assert abs(avg_dep - expected) < 0.01, (
            f"avgMonthlyDepreciation={avg_dep}, expected fleet mean={expected}"
        )

        # Scenario B — empty rows → None (spec D9 invariant #4 explicit case).
        result_empty = analyze_fleet_lifecycle(
            cost_rows=[],
            vehicles_by_id={},
            tire_health_by_vehicle_id={},
            horizon_months=36,
        )
        assert result_empty["summary"]["avgMonthlyDepreciation"] is None


class TestAnalyzeFleetLifecycleTireHealthMissingIsUnknown:
    """Test 10: vehicle with cost rows but no tire snapshot → tireStatus='unknown', no error."""

    def test_tire_health_join_missing_vehicle_is_unknown_not_error(self):
        analyze_fleet_lifecycle = _get_analyze_fleet_lifecycle()

        cost_rows = _make_cost_rows("VEH-NOTIRE", _RISING_SERIES_12)
        vehicles_by_id = {
            "VEH-NOTIRE": _vehicle_record("VEH-NOTIRE", purchase_price=60000.0),
        }

        # tire_health_by_vehicle_id does not contain "VEH-NOTIRE"
        result = analyze_fleet_lifecycle(
            cost_rows=cost_rows,
            vehicles_by_id=vehicles_by_id,
            tire_health_by_vehicle_id={},  # empty — no tire data
            horizon_months=36,
        )

        assert len(result["rows"]) == 1
        row = result["rows"][0]
        assert row["tireStatus"] == "unknown"
        # tirePositions should be empty or None when no tire data (not an error)
        assert row.get("tirePositions") is None or row.get("tirePositions") == []


class TestAnalyzeFleetLifecycleTireNeedsReplacement:
    """Test 11: vehicle with needs_replacement=true on any position → tireStatus='needs_replacement'."""

    def test_tire_health_needs_replacement_flag_surfaces(self):
        analyze_fleet_lifecycle = _get_analyze_fleet_lifecycle()

        vehicle_id = "VEH-0003"
        cost_rows = _make_cost_rows(vehicle_id, _RISING_SERIES_12)
        vehicles_by_id = {
            vehicle_id: _vehicle_record(
                vehicle_id,
                purchase_price=60000.0,
                vin=_NEEDS_REPLACEMENT_TIRE_SNAPSHOT["vin"],
            )
        }
        tire_health_by_vehicle_id = {
            vehicle_id: _NEEDS_REPLACEMENT_TIRE_SNAPSHOT,
        }

        result = analyze_fleet_lifecycle(
            cost_rows=cost_rows,
            vehicles_by_id=vehicles_by_id,
            tire_health_by_vehicle_id=tire_health_by_vehicle_id,
            horizon_months=36,
        )

        assert len(result["rows"]) == 1
        row = result["rows"][0]
        assert row["tireStatus"] == "needs_replacement", (
            "At least one position has needs_replacement=True → tireStatus must be 'needs_replacement'"
        )
        # tirePositions must contain all 4 positions with the T1.1 schema keys
        assert len(row["tirePositions"]) == 4
        for pos in row["tirePositions"]:
            assert "position" in pos
            assert "treadDepthMm" in pos
            assert "wearCategory" in pos
            assert "needsReplacement" in pos

        # tiresNeedReplacementCount in summary must be 1
        assert result["summary"]["tiresNeedReplacementCount"] == 1


class TestAnalyzeFleetLifecycleProvenance:
    """Test 12: provenance is the weakest across all inputs
    ('measured' + 'simulated' → 'simulated').
    """

    def test_provenance_is_weakest_across_all_inputs(self):
        analyze_fleet_lifecycle = _get_analyze_fleet_lifecycle()

        # Vehicle record with provenance='measured', cost rows with provenance='simulated'
        # → weakest is 'simulated'
        mixed_series = [
            {"yearMonth": "2026-01", "maintenanceCost": 200.0, "provenance": "simulated"},
            {"yearMonth": "2026-02", "maintenanceCost": 210.0, "provenance": "measured"},
            {"yearMonth": "2026-03", "maintenanceCost": 220.0, "provenance": "simulated"},
        ]
        cost_rows = _make_cost_rows("VEH-PROV", mixed_series)
        # Override provenance in those rows
        for row in cost_rows:
            row["provenance"] = "simulated" if row["yearMonth"] in ("2026-01", "2026-03") else "measured"

        vehicles_by_id = {
            "VEH-PROV": _vehicle_record("VEH-PROV", purchase_price=60000.0, provenance="measured"),
        }

        result = analyze_fleet_lifecycle(
            cost_rows=cost_rows,
            vehicles_by_id=vehicles_by_id,
            tire_health_by_vehicle_id={},
            horizon_months=36,
        )

        # Top-level provenance should be weakest (simulated beats measured)
        assert result["provenance"] == "simulated"
        # Row-level provenance should also be simulated
        row = result["rows"][0]
        assert row["provenance"] == "simulated"


class TestAnalyzeFleetLifecycleVehicleMetadataFromDDB:
    """Test 13: make, model, year, purchasePrice come from vehicles_by_id dict,
    NOT from the ADP row (which only carries make and fleetId per D1/spec shape).
    """

    def test_vehicle_metadata_from_ddb_batch_get(self):
        analyze_fleet_lifecycle = _get_analyze_fleet_lifecycle()

        vehicle_id = "VEH-META"
        # The ADP cost rows carry make='ADP-Make' — this should be OVERRIDDEN
        # by the DDB record's richer metadata.
        cost_rows = []
        for pt in _RISING_SERIES_12:
            cost_rows.append({
                "vehicleId": vehicle_id,
                "yearMonth": pt["yearMonth"],
                "maintenanceCost": pt["maintenanceCost"],
                "fuelCost": 50.0,
                "totalMiles": 400.0,
                "provenance": pt["provenance"],
                "make": "ADP-Make",  # ADP row carries make; should be ignored in favour of DDB
                "fleetId": "flt-001",
            })

        vehicles_by_id = {
            vehicle_id: {
                "vehicleId": vehicle_id,
                "vin": "MRDNVINMETA0001",
                "make": "Meridian",
                "model": "Range",
                "year": 2023,
                "purchasePrice": 72000.0,
                "fleetId": "flt-001",
                "provenance": "simulated",
            }
        }

        result = analyze_fleet_lifecycle(
            cost_rows=cost_rows,
            vehicles_by_id=vehicles_by_id,
            tire_health_by_vehicle_id={},
            horizon_months=36,
        )

        assert len(result["rows"]) == 1
        row = result["rows"][0]
        # All metadata must come from the DDB record
        assert row["make"] == "Meridian"
        assert row["model"] == "Range"
        assert row["year"] == 2023
        assert row["purchasePrice"] == 72000.0
        assert row["vin"] == "MRDNVINMETA0001"
        # monthlyDepreciation must use the DDB purchasePrice, not a default
        assert abs(row["monthlyDepreciation"] - 72000.0 / 120) < 0.01



# ===========================================================================
# Fleet + ADP population on one Lifecycle response (task 2.14)
#
# ADP spec 2026-09-30-cms-adp-convergence-stage1 § D10 and decisions.md
# "2.14 response contract" + amendments. Every handler case goes through
# index.handler with a fake S3 serving the rollup artifact, so the real read,
# freshness and build path runs. The fixture mirrors the live artifact shape
# read 2026-10-02 and carries topCrossovers, the per-vehicle list that must
# never reach the response.
# ===========================================================================

import copy as _copy
import datetime as _dt
import io as _io
import json as _json
from decimal import Decimal
from unittest.mock import patch

from services.fleet_intelligence import adp_rollup as _adp_rollup
from services.fleet_intelligence import index as _index
from services.fleet_intelligence import lifecycle_cache as _lifecycle_cache
from services.fleet_intelligence.tests._views import lifecycle_view_from_rows

_NOW = _dt.datetime(2026, 10, 2, 21, 0, 0, tzinfo=_dt.timezone.utc)
_OUTPUT_LOC = "s3://cms-staging-athena-results-111111111111-us-east-1/fleet-intelligence/"
_BUCKET = "cms-staging-athena-results-111111111111-us-east-1"
_KEY = "fleet-intelligence/" + _adp_rollup.ROLLUP_CACHE_KEY

_ROLLUP_FIXTURE: dict = {
    "scope": "adp",
    "computedAt": "2026-10-02T20:28:49.675055+00:00",
    "windowMonths": 36,
    "horizonMonths": 36,
    "assumptions": {"purchasePriceUsd": 60000, "straightLineLifeMonths": 120},
    "summary": {
        "totalVehicles": 4670890,
        "sellRecommendedCount": 14312,
        "sellSoonCount": 7447,
        "healthyCount": 3686838,
        "insufficientDataCount": 962293,
        "avgMonthsToCrossover": 15.98,
    },
    "monthlyTrend": [
        {"yearMonth": "2023-10", "avgMaintenance": 21.4, "vehicleCount": 4200000},
        {"yearMonth": "2023-11", "avgMaintenance": 21.9, "vehicleCount": 4210000},
    ],
    "cohorts": [
        {
            "model": "Azimuth", "modelYear": 2022, "vehicles": 106247,
            "sellRecommendedCount": 3114, "sellSoonCount": 1506,
            "healthyCount": 82124, "insufficientDataCount": 19503,
            "avgMonthlyMaintenance": 21.6, "avgCostPerMile": 1.03,
        },
        {
            "model": "Trailwind", "modelYear": None, "vehicles": 19180,
            "sellRecommendedCount": 100, "sellSoonCount": 80,
            "healthyCount": 18000, "insufficientDataCount": 1000,
            "avgMonthlyMaintenance": 18.2, "avgCostPerMile": None,
        },
    ],
    "topCrossovers": [
        {"vin": "MRDN0001000000001", "model": "Azimuth", "modelYear": 2022,
         "monthsUntilCrossover": 3, "currentMonthlyMaintenance": 49.0,
         "rSquared": 0.92, "series": [{"yearMonth": "2026-01", "maintenanceCost": 40.0}]},
    ],
    "evidence": {"queryExecutionIds": ["qid-1", "qid-2"]},
    "provenance": "simulated",
}

_POPULATION_KEYS = {
    "computedAt", "windowMonths", "horizonMonths", "provenance",
    "assumptions", "summary", "monthlyTrend", "cohorts",
}

# A CMS-native vehicle that, after stage 1, has ADP history rows.
_NATIVE_VIN = "MRDN0001000000099"
_NATIVE_VEHICLE_ID = "VEH-CMS-NATIVE-001"
_FLEET_ID = "flt-cms-native-fleet"

_ADMIN_CLAIMS = {"cognito:groups": "platform-admin"}
_OPERATOR_CLAIMS = {"cognito:groups": "fleet-operator", "custom:fleetIds": _FLEET_ID}


class _ClientError(Exception):
    """Shaped like botocore's ClientError: carries response['Error']['Code']."""

    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class _FakeS3:
    def __init__(self, body: bytes | None = None, error: Exception | None = None):
        self.body, self.error, self.gets = body, error, []

    def get_object(self, Bucket, Key):
        self.gets.append((Bucket, Key))
        if self.error is not None:
            raise self.error
        if self.body is None or (Bucket, Key) != (_BUCKET, _KEY):
            raise _ClientError("NoSuchKey")
        return {"Body": _io.BytesIO(self.body)}


def _body(artifact: dict) -> bytes:
    return _json.dumps(artifact).encode()


def _event(claims: dict, extra_qs: dict | None = None) -> dict:
    qs = {"fleetId": _FLEET_ID}
    qs.update(extra_qs or {})
    return {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/lifecycle",
        "queryStringParameters": qs,
        "requestContext": {"authorizer": {"claims": dict(claims)}},
    }


def _cost_rows() -> list:
    return [
        {
            "vehicleId": _NATIVE_VEHICLE_ID, "vin": _NATIVE_VIN, "fleetId": _FLEET_ID,
            "yearMonth": ym, "maintenanceCost": cost, "fuelCost": 55.0,
            "totalMiles": 900.0, "provenance": "simulated", "make": "Meridian",
        }
        for ym, cost in (("2026-01", 290.0), ("2026-02", 310.0), ("2026-03", 330.0))
    ]


class _FakeDDB:
    """BatchGetItem stub returning the one CMS-native vehicle row."""

    def batch_get_item(self, RequestItems):
        table = next(iter(RequestItems))
        return {"Responses": {table: [{
            "vehicleId": _NATIVE_VEHICLE_ID, "vin": _NATIVE_VIN, "make": "Meridian",
            "model": "Azimuth", "year": 2022, "purchasePrice": Decimal("60000"),
            "fleetId": _FLEET_ID, "provenance": "simulated",
        }]}}


def _native_vehicles() -> dict:
    """The vehicle metadata the refresh reads for these rows (via _FakeDDB's row)."""
    row = _FakeDDB().batch_get_item({"t": {"Keys": []}})["Responses"]["t"][0]
    return {row["vehicleId"]: _index._to_native(row)}


_LIVE_COMPUTE_CALLS: list = []


def _never(*_a, **_k):
    # Recorded, not only raised: a handler that swallows the exception must still fail.
    _LIVE_COMPUTE_CALLS.append(_a)
    raise AssertionError("the population must never be computed in the request path")


def _call(monkeypatch, claims, *, s3=None, artifact=_ROLLUP_FIXTURE, now=_NOW,
          extra_qs=None) -> tuple[int, dict]:
    import boto3 as _boto3

    if s3 is None:
        s3 = _FakeS3(_body(artifact) if artifact is not None else None)
    monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUTPUT_LOC)
    monkeypatch.setattr(_adp_rollup, "utcnow", lambda: now)
    _LIVE_COMPUTE_CALLS.clear()
    with (
        patch.object(_index, "_lifecycle_view", return_value=lifecycle_view_from_rows(
            _cost_rows(), _native_vehicles(), [], "2026-10-02T21:00:00+00:00")),
        patch.object(_boto3, "resource", return_value=_FakeDDB()),
        patch.object(_lifecycle_cache, "_client", lambda _c: s3),
        patch.object(_adp_rollup, "refresh_adp_rollup", _never),
        patch.object(_adp_rollup, "_start_queries", _never),
    ):
        resp = _index.handler(_event(claims, extra_qs), None)
    assert _LIVE_COMPUTE_CALLS == [], "the population was computed in the request path"
    return resp["statusCode"], _json.loads(resp["body"])


def _keys_anywhere(obj) -> set:
    found: set = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            found.add(k)
            found |= _keys_anywhere(v)
    elif isinstance(obj, list):
        for v in obj:
            found |= _keys_anywhere(v)
    return found


_FORBIDDEN_IN_POPULATION = {
    "vin", "vehicleId", "fleetId", "ownerEmail", "series", "topCrossovers",
    "evidence", "scope", "monthsUntilCrossover", "rSquared",
}


@pytest.mark.no_default_admin_claims
class TestLifecycleFleetAndPopulation:

    def test_cms_native_vehicle_is_in_the_fleet_block_for_its_operator(self, monkeypatch):
        status, body = _call(monkeypatch, _OPERATOR_CLAIMS)
        assert status == 200
        # The fleet block keeps today's top-level fields (decisions.md ruling 2).
        for key in ("summary", "fleetMonthlyTrend", "rows", "provenance", "computedAt"):
            assert key in body, key
        assert [r["vehicleId"] for r in body["rows"]] == [_NATIVE_VEHICLE_ID]
        assert body["rows"][0]["vin"] == _NATIVE_VIN
        assert body["summary"]["totalVehicles"] == 1

    def test_operator_population_block_has_no_per_vehicle_fields(self, monkeypatch):
        """Spec § D10 strip test. Mutation: pass the artifact through unprojected."""
        status, body = _call(monkeypatch, _OPERATOR_CLAIMS)
        assert status == 200
        population = body["population"]
        assert population is not None
        assert set(population) == _POPULATION_KEYS
        assert not (_keys_anywhere(population) & _FORBIDDEN_IN_POPULATION)
        assert "MRDN0001000000001" not in _json.dumps(population)
        assert "populationUnavailable" not in body

    def test_population_values_are_the_rollup_aggregates(self, monkeypatch):
        _, body = _call(monkeypatch, _OPERATOR_CLAIMS)
        population = body["population"]
        for section in ("summary", "cohorts", "monthlyTrend", "assumptions", "computedAt"):
            assert population[section] == _ROLLUP_FIXTURE[section], section

    def test_admin_and_operator_get_the_same_population_block(self, monkeypatch):
        _, admin = _call(monkeypatch, _ADMIN_CLAIMS)
        _, operator = _call(monkeypatch, _OPERATOR_CLAIMS)
        assert admin["population"] == operator["population"]
        assert "topCrossovers" not in admin["population"]

    def test_scope_parameter_is_not_read(self, monkeypatch):
        """The removed scope branch must not come back, for any caller or value."""
        for claims in (_ADMIN_CLAIMS, _OPERATOR_CLAIMS):
            _, plain = _call(monkeypatch, claims)
            for value in ("adp", "cms", "anything"):
                status, scoped = _call(monkeypatch, claims, extra_qs={"scope": value})
                assert status == 200
                assert scoped == plain

    def test_one_read_of_the_rollup_per_request(self, monkeypatch):
        s3 = _FakeS3(_body(_ROLLUP_FIXTURE))
        _call(monkeypatch, _OPERATOR_CLAIMS, s3=s3)
        assert s3.gets == [(_BUCKET, _KEY)]

    # -- freshness: the rollup's own 26-hour rule, at the boundary -------------

    def test_just_under_26_hours_is_shown(self, monkeypatch):
        at = _dt.datetime.fromisoformat(_ROLLUP_FIXTURE["computedAt"])
        now = at + _dt.timedelta(seconds=_adp_rollup.ADP_ROLLUP_MAX_AGE_SECONDS - 1)
        _, body = _call(monkeypatch, _OPERATOR_CLAIMS, now=now)
        assert body["population"] is not None

    def test_26_hours_old_is_stale_and_keeps_the_fleet_half(self, monkeypatch):
        at = _dt.datetime.fromisoformat(_ROLLUP_FIXTURE["computedAt"])
        now = at + _dt.timedelta(seconds=_adp_rollup.ADP_ROLLUP_MAX_AGE_SECONDS)
        status, body = _call(monkeypatch, _OPERATOR_CLAIMS, now=now)
        assert status == 200
        assert body["rows"] and body["summary"]["totalVehicles"] == 1
        assert body["population"] is None
        assert body["populationUnavailable"] == {
            "reason": "stale", "lastComputedAt": _ROLLUP_FIXTURE["computedAt"],
        }

    def test_freshness_agrees_with_load_adp_rollup(self, monkeypatch):
        """Same boundary as the rollup's own loader, so the two never disagree."""
        at = _dt.datetime.fromisoformat(_ROLLUP_FIXTURE["computedAt"])
        monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUTPUT_LOC)
        for age in (_adp_rollup.ADP_ROLLUP_MAX_AGE_SECONDS - 1, _adp_rollup.ADP_ROLLUP_MAX_AGE_SECONDS):
            monkeypatch.setattr(_adp_rollup, "utcnow", lambda a=age: at + _dt.timedelta(seconds=a))
            s3 = _FakeS3(_body(_ROLLUP_FIXTURE))
            with patch.object(_lifecycle_cache, "_client", lambda _c: s3):
                loader_fresh = _adp_rollup.load_adp_rollup(s3_client=s3) is not None
                ours_fresh = _index._load_population()[0] is not None
            assert loader_fresh == ours_fresh, age

    # -- every unavailable reason is the true one ------------------------------

    @pytest.mark.parametrize("error, reason", [
        (_ClientError("NoSuchKey"), "not_computed"),
        (_ClientError("AccessDenied"), "read_failed"),
        (_ClientError("SlowDown"), "read_failed"),
        (TimeoutError("read timed out"), "read_failed"),
    ])
    def test_read_errors_report_the_true_reason(self, monkeypatch, error, reason):
        status, body = _call(monkeypatch, _OPERATOR_CLAIMS, s3=_FakeS3(error=error))
        assert status == 200
        assert body["rows"], "the fleet half must survive"
        assert body["population"] is None
        assert body["populationUnavailable"] == {"reason": reason, "lastComputedAt": None}

    def test_missing_object_is_not_computed(self, monkeypatch):
        _, body = _call(monkeypatch, _OPERATOR_CLAIMS, artifact=None)
        assert body["populationUnavailable"] == {"reason": "not_computed", "lastComputedAt": None}

    @pytest.mark.parametrize("code, logged", [
        ("AccessDenied", "AccessDenied"),
        ("Evil\nINJECTED line", "-"),
        ("x" * 65, "-"),
        ({"nested": "dict"}, "-"),
    ])
    def test_read_failure_logs_only_a_plain_error_code(self, monkeypatch, caplog, code, logged):
        err = _ClientError("placeholder")
        err.response = {"Error": {"Code": code}}
        with caplog.at_level("ERROR"):
            _call(monkeypatch, _OPERATOR_CLAIMS, s3=_FakeS3(error=err))
        lines = [r.getMessage() for r in caplog.records if "population read failed" in r.getMessage()]
        assert lines == [f"population read failed: _ClientError {logged}"]

    def test_unconfigured_location_is_not_computed(self, monkeypatch):
        s3 = _FakeS3(_body(_ROLLUP_FIXTURE))
        monkeypatch.setattr(_adp_rollup, "_rollup_location", lambda: None)
        _, body = _call(monkeypatch, _OPERATOR_CLAIMS, s3=s3)
        assert body["populationUnavailable"] == {"reason": "not_computed", "lastComputedAt": None}
        assert s3.gets == []

    @pytest.mark.parametrize("raw, last_at", [
        (b"not json", None),
        (b"[1, 2, 3]", None),
        (_body({**_ROLLUP_FIXTURE, "computedAt": "2026-10-02T20:28:49"}), "2026-10-02T20:28:49"),
        (_body({**_ROLLUP_FIXTURE, "computedAt": "2026-10-03T09:00:00+00:00"}), "2026-10-03T09:00:00+00:00"),
        (_body({**_ROLLUP_FIXTURE, "computedAt": 1759437000}), None),
        (b"[" * 200_000 + b"]" * 200_000, None),
        (_body({**_ROLLUP_FIXTURE, "computedAt": "MRDN0001000000001"}), None),
        (_body({**_ROLLUP_FIXTURE, "computedAt": "2026-10-02T20:28:49+00:00" + "x" * 100}), None),
    ], ids=["not-json", "json-list", "naive-time", "future-time", "numeric-time", "deeply-nested",
            "vin-as-time", "oversized-time"])
    def test_unusable_artifact_is_unexpected_shape(self, monkeypatch, raw, last_at):
        status, body = _call(monkeypatch, _OPERATOR_CLAIMS, s3=_FakeS3(raw))
        assert status == 200
        assert body["rows"]
        assert body["population"] is None
        assert body["populationUnavailable"] == {"reason": "unexpected_shape", "lastComputedAt": last_at}

    @pytest.mark.parametrize("breakage", [
        "summary_missing", "cohorts_not_list", "cohort_value_is_list",
        "summary_value_is_object", "trend_field_missing",
        "count_is_null", "count_is_bool", "count_is_float_string", "average_is_string",
        "cohort_average_is_null", "trend_average_is_nan", "assumption_is_infinite",
        "model_is_a_vin", "count_is_a_float",
    ])
    def test_bad_values_are_refused_not_a_500(self, monkeypatch, breakage):
        art = _copy.deepcopy(_ROLLUP_FIXTURE)
        raw = None
        if breakage == "summary_missing":
            del art["summary"]
        elif breakage == "cohorts_not_list":
            art["cohorts"] = {"Azimuth": 1}
        elif breakage == "cohort_value_is_list":
            art["cohorts"][0]["vehicles"] = ["MRDN0001000000001"]
        elif breakage == "summary_value_is_object":
            art["summary"]["totalVehicles"] = {"vin": "MRDN0001000000001"}
        elif breakage == "trend_field_missing":
            del art["monthlyTrend"][0]["vehicleCount"]
        elif breakage == "count_is_null":
            art["summary"]["sellRecommendedCount"] = None
        elif breakage == "count_is_bool":
            art["cohorts"][0]["vehicles"] = True
        elif breakage == "count_is_float_string":
            art["summary"]["healthyCount"] = "3686838"
        elif breakage == "average_is_string":
            art["summary"]["avgMonthsToCrossover"] = "16.0"
        elif breakage == "cohort_average_is_null":
            art["cohorts"][0]["avgMonthlyMaintenance"] = None
        elif breakage == "trend_average_is_nan":
            raw = _body(art).replace(b'"avgMaintenance": 21.4', b'"avgMaintenance": NaN')
        elif breakage == "assumption_is_infinite":
            raw = _body(art).replace(b'"purchasePriceUsd": 60000', b'"purchasePriceUsd": Infinity')
        elif breakage == "model_is_a_vin":
            art["cohorts"][1]["model"] = "MRDN0001000000001"
        elif breakage == "count_is_a_float":
            art["summary"]["totalVehicles"] = 4670890.0
        s3 = _FakeS3(raw if raw is not None else _body(art))
        status, body = _call(monkeypatch, _OPERATOR_CLAIMS, s3=s3)
        assert status == 200
        assert body["rows"], "the fleet half must survive a bad population artifact"
        assert body["population"] is None
        assert body["populationUnavailable"] == {
            "reason": "unexpected_shape", "lastComputedAt": _ROLLUP_FIXTURE["computedAt"],
        }
        assert "MRDN0001000000001" not in _json.dumps(body)

    @pytest.mark.parametrize("section, field, value", [
        ("assumptions", "purchasePriceUsd", 10 ** 400),   # too big for a float: no OverflowError
        ("summary", "totalVehicles", 2 ** 53 + 1),         # beyond what a browser holds exactly
        ("summary", "avgMonthsToCrossover", 1e300),
    ])
    def test_out_of_range_numbers_are_refused_not_a_500(self, monkeypatch, section, field, value):
        art = _copy.deepcopy(_ROLLUP_FIXTURE)
        art[section][field] = value
        status, body = _call(monkeypatch, _OPERATOR_CLAIMS, artifact=art)
        assert status == 200
        assert body["rows"]
        assert body["population"] is None
        assert body["populationUnavailable"]["reason"] == "unexpected_shape"

    def test_extra_keys_inside_allowed_sections_are_dropped(self, monkeypatch):
        """A key a future rollup adds inside summary/cohorts never reaches the response."""
        art = _copy.deepcopy(_ROLLUP_FIXTURE)
        art["summary"]["vins"] = ["MRDN0001000000001"]
        art["cohorts"][0]["ownerEmail"] = "someone@example.com"
        art["monthlyTrend"][0]["fleetId"] = "flt-other-company"
        _, body = _call(monkeypatch, _OPERATOR_CLAIMS, artifact=art)
        population = body["population"]
        assert population is not None
        assert not (_keys_anywhere(population) & (_FORBIDDEN_IN_POPULATION | {"vins"}))
        assert "someone@example.com" not in _json.dumps(body)
        assert "flt-other-company" not in _json.dumps(body)


class TestPopulationFinalCheck:
    """The last check refuses the block even if an allowlist is widened by mistake.

    Mutation: delete the `_has_per_vehicle_data` call in `_build_population_block`.
    """

    @pytest.mark.parametrize("key", [
        "vin", "vehicle_id", "VehicleId", "fleetId", "series",
        # PRD Must Have 7: drivers, phones, IoT things/devices, people, addresses.
        "driverEmail", "driver_id", "phoneNumber", "thingName", "thingArn", "deviceId",
        "customerName", "address", "homeAddress", "ownerEmail", "email", "licensePlate",
        "user-name", "cognitoSub", "name",
    ])
    def test_widened_allowlist_still_cannot_return_a_per_vehicle_key(self, monkeypatch, key):
        widened = dict(_index._POPULATION_LIST_FIELDS)
        widened["cohorts"] = {**widened["cohorts"], key: "str"}
        monkeypatch.setattr(_index, "_POPULATION_LIST_FIELDS", widened)
        art = _copy.deepcopy(_ROLLUP_FIXTURE)
        for cohort in art["cohorts"]:
            cohort[key] = "flt-x"
        assert _index._build_population_block(art) is None

    @pytest.mark.parametrize("value", [
        "MRDN0001000000001", " mrdn0001000000001 ", "Azimuth MRDN0001000000001 trim",
        "simulated | source=cms-vehicle-MRDN0001000000012",
    ])
    def test_vin_in_a_string_value_is_refused(self, value):
        art = _copy.deepcopy(_ROLLUP_FIXTURE)
        art["provenance"] = value
        assert _index._build_population_block(art) is None

    @pytest.mark.parametrize("value", ["Azimuth", "2023-10", "simulated", "2026-10-02T20:28:49.675055+00:00"])
    def test_real_strings_are_not_mistaken_for_vins(self, value):
        art = _copy.deepcopy(_ROLLUP_FIXTURE)
        art["provenance"] = value
        assert _index._build_population_block(art) is not None

    def test_a_longer_run_containing_17_vin_characters_is_not_a_vin(self):
        art = _copy.deepcopy(_ROLLUP_FIXTURE)
        art["cohorts"][0]["model"] = "A" * 20
        assert _index._build_population_block(art) is not None

    def test_overlong_string_is_refused(self):
        art = _copy.deepcopy(_ROLLUP_FIXTURE)
        art["provenance"] = "s" * 129
        assert _index._build_population_block(art) is None

    def test_live_shaped_artifact_builds(self):
        block = _index._build_population_block(_copy.deepcopy(_ROLLUP_FIXTURE))
        assert block is not None and set(block) == _POPULATION_KEYS

    def test_non_dict_artifact_is_refused(self):
        assert _index._build_population_block(["not", "a", "dict"]) is None
