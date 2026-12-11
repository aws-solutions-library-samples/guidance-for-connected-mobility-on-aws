"""A vehicle already past its cost crossover is reported as past crossover, not "1 month out".

Issue 2026-10-07-lifecycle-crossed-shown-as-one-month. ``crossover_offset`` searches
k = 1..H, so a vehicle whose fitted maintenance at the series end is already at or
above monthly depreciation came back as k = 1 (or None when its cost is falling).
AVX's sell timing (spec 2026-10-02-fi-cost-stage-b, option (b)) skips those vehicles
with the rule "fitted maintenance at index n - 1 >= monthly depreciation"; the
Lifecycle response now applies the same rule.

Every case runs the real request path: ``lifecycle_facts`` (the scheduled refresh)
then ``summarize_fleet_lifecycle`` (the route).
"""
from __future__ import annotations

from services.fleet_intelligence import lifecycle

PRICE = 60000.0
DEP = PRICE / lifecycle.STRAIGHT_LINE_LIFE_MONTHS  # monthly straight-line depreciation


def _summary(costs, *, price=PRICE, horizon=36, drop_new_field=False):
    rows = [{"vehicleId": "VEH-X", "yearMonth": f"2026-{i + 1:02d}", "maintenanceCost": c,
             "provenance": "simulated", "fleetId": "flt-a"} for i, c in enumerate(costs)]
    facts = lifecycle.lifecycle_facts(rows, {"VEH-X": {"purchasePrice": price}}, {})
    if drop_new_field:
        for f in facts:
            f.pop("crossedByDataMonth")
    trend = lifecycle.fleet_monthly_trend(rows)
    out = lifecycle.summarize_fleet_lifecycle(facts, trend, horizon)
    return out["rows"][0], out["summary"]


def test_a_crossed_vehicle_is_past_crossover_not_one_month_out():
    # Flat maintenance 50 above depreciation: crossed. crossover_offset alone says k = 1.
    row, s = _summary([DEP + 50] * 6)
    assert row["crossoverPassed"] is True
    assert row["monthsUntilCrossover"] is None
    assert row["crossoverMonth"] is None
    assert s["pastCrossoverCount"] == 1
    assert s["sellRecommendedCount"] == 1
    assert s["healthyCount"] == 0
    # It has no months to crossover, so it does not pull the average to 1.
    assert s["avgMonthsToCrossover"] is None


def test_the_k1_artifact_is_what_crossover_offset_still_returns():
    # crossover_offset is unchanged (pinned identical to the ADP SQL and AVX's port).
    facts = lifecycle.lifecycle_facts(
        [{"vehicleId": "V", "yearMonth": f"2026-0{m}", "maintenanceCost": DEP + 50,
          "provenance": "simulated"} for m in range(1, 7)],
        {"V": {"purchasePrice": PRICE}}, {})
    assert facts[0]["crossoverOffset"] == 1
    assert facts[0]["crossedByDataMonth"] is True


def test_equality_at_the_data_month_counts_as_crossed():
    row, s = _summary([DEP] * 4)
    assert row["crossoverPassed"] is True
    assert s["pastCrossoverCount"] == 1


def test_just_below_is_not_crossed():
    row, s = _summary([DEP - 1] * 4)
    assert row["crossoverPassed"] is False
    assert s["pastCrossoverCount"] == 0
    assert row["monthsUntilCrossover"] is None  # flat below: never crosses
    assert s["healthyCount"] == 1


def test_a_falling_cost_still_above_depreciation_is_past_crossover():
    # Was "None in horizon" (healthy): no k >= 1 reaches depreciation on a falling line.
    row, s = _summary([DEP + 300, DEP + 155, DEP + 10])
    assert row["crossoverPassed"] is True
    assert s["pastCrossoverCount"] == 1 and s["healthyCount"] == 0


def test_a_future_crossover_keeps_its_months():
    # Rising from well below: crosses ahead, so it keeps a month count.
    row, s = _summary([DEP - 200, DEP - 150, DEP - 100, DEP - 50])
    assert row["crossoverPassed"] is False
    assert row["monthsUntilCrossover"] == 1
    assert s["pastCrossoverCount"] == 0
    assert s["avgMonthsToCrossover"] == 1.0


def test_too_little_history_stays_not_enough_history():
    row, s = _summary([DEP + 50, DEP + 60])
    assert row["rSquaredMeaningful"] is False
    assert row["crossoverPassed"] is False
    assert s["insufficientDataCount"] == 1 and s["pastCrossoverCount"] == 0


def test_facts_published_before_the_field_existed_keep_the_old_answer():
    # A cached view written before this deploy lacks crossedByDataMonth; until the next
    # refresh the route must still answer (old behaviour), not fail.
    row, s = _summary([DEP + 50] * 6, drop_new_field=True)
    assert row["crossoverPassed"] is False
    assert row["monthsUntilCrossover"] == 1


def test_the_per_vehicle_analysis_reports_the_same_rule():
    def series(cost):
        return [{"yearMonth": f"2026-0{m}", "maintenanceCost": cost, "provenance": "simulated"}
                for m in (1, 2, 3)]
    params = {"purchasePrice": PRICE, "provenance": "simulated"}
    assert lifecycle.analyze_sell_timing(params, series(DEP + 1), 36)["crossed_by_data_month"] is True
    assert lifecycle.analyze_sell_timing(params, series(DEP - 1), 36)["crossed_by_data_month"] is False
