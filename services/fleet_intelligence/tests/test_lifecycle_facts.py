"""The precomputed lifecycle facts answer exactly what the per-request analysis did.

Issue 2026-10-06-fi-lifecycle-cache-fleet-scale. The scheduled refresh now runs
``lifecycle.lifecycle_facts`` once (crossover at the 600-month maximum horizon) and
each request runs ``lifecycle.summarize_fleet_lifecycle`` for its own horizon.
``_reference_analyze_fleet_lifecycle`` below is a frozen copy of
``analyze_fleet_lifecycle`` as it was on main ``f22ca737``, before the split, amended
once on 2026-10-07 to state the past-crossover rule (issue
2026-10-07-lifecycle-crossed-shown-as-one-month; the amended lines say so). For
random fleets and every horizon class, the split must give the same response.
"""
from __future__ import annotations

import random

import pytest

from services.fleet_intelligence import lifecycle
from services.fleet_intelligence.provenance import weakest_provenance


# --- frozen copy of the pre-split implementation (main f22ca737) -------------
def _reference_analyze_fleet_lifecycle(
    cost_rows: list[dict],
    vehicles_by_id: dict[str, dict],
    tire_health_by_vehicle_id: dict[str, dict],
    horizon_months: int = 36,
) -> dict:
    """Aggregate per-vehicle sell-timing analysis into a fleet-level summary.

    Composition function: groups *cost_rows* by vehicleId, sorts each group
    by yearMonth, calls ``lifecycle.analyze_sell_timing()`` once per vehicle, and
    constructs the D3-shape response (summary, fleetMonthlyTrend, rows,
    provenance).

    Parameters
    ----------
    cost_rows:
        List of cost records in the shape ``fetch_cost_rows()`` returns.
        Each record has at least ``vehicleId``, ``yearMonth``,
        ``maintenanceCost``, and ``provenance``.
    vehicles_by_id:
        Dict keyed by vehicleId containing DDB vehicle records.  Used as the
        authoritative source for make/model/year/purchasePrice/vin.
    tire_health_by_vehicle_id:
        Dict keyed by vehicleId containing the per-vehicle latest tire
        snapshot from ``fetch_tire_health()``.  Missing key → tireStatus
        'unknown', not an error.
    horizon_months:
        Maximum months ahead to project the crossover.

    Returns a dict matching spec D3 / D9.
    """
    # --- Group cost rows by vehicleId -----------------------------------
    series_by_vehicle: dict[str, list[dict]] = {}
    for row in cost_rows:
        vid = row["vehicleId"]
        series_by_vehicle.setdefault(vid, []).append(row)

    # Sort each vehicle's series by yearMonth (ascending)
    for vid in series_by_vehicle:
        series_by_vehicle[vid].sort(key=lambda r: r["yearMonth"])

    # --- Per-vehicle analysis -------------------------------------------
    output_rows: list[dict] = []
    all_provenances: list[str] = []

    for vid, series in series_by_vehicle.items():
        vehicle_params = vehicles_by_id.get(vid) or {}

        # analyze_sell_timing requires purchasePrice; if DDB record is
        # missing, fall back to cost-row shape.  In practice the handler
        # will always pass the DDB dict.
        effective_params = {
            "purchasePrice": vehicle_params.get("purchasePrice", 60000.0),
            "provenance": vehicle_params.get("provenance", "simulated"),
        }

        timing = lifecycle.analyze_sell_timing(effective_params, series, horizon_months)

        # Amended 2026-10-07 (issue 2026-10-07-lifecycle-crossed-shown-as-one-month): a
        # vehicle whose fitted maintenance at the series end (index n - 1) is already >=
        # monthly depreciation is past its crossover. Restated here from the fit, not by
        # calling the code under test.
        _fit = timing["maintenance_fit"]
        _dep = timing["depreciation_params"]["monthly_depreciation"]
        passed = bool(timing["r_squared_meaningful"]) and (
            _fit["intercept"] + _fit["slope"] * (len(series) - 1) >= _dep)

        # monthsUntilCrossover: integer offset from series end to crossover
        months_until: int | None = None
        if timing["crossover_month"] is not None and not passed:
            n = len(series)
            series_end = series[-1]["yearMonth"]
            # Walk forward month-by-month from series end until we hit the crossover
            k = 1
            while k <= horizon_months:
                if lifecycle._add_months(series_end, k) == timing["crossover_month"]:
                    months_until = k
                    break
                k += 1

        # currentMonthlyMaintenance: last observed value in the series
        current_maint = float(series[-1]["maintenanceCost"]) if series else None

        # Tire health
        tire_snapshot = tire_health_by_vehicle_id.get(vid)
        tire_status, tire_positions = lifecycle._derive_tire_status(tire_snapshot)

        # Provenance for this row (weakest across all inputs)
        row_provenances = [effective_params["provenance"]] + [
            r.get("provenance", "simulated") for r in series
        ]
        if tire_snapshot and tire_snapshot.get("provenance"):
            row_provenances.append(tire_snapshot["provenance"])

        row_provenance = weakest_provenance(row_provenances)
        all_provenances.append(row_provenance)

        output_rows.append({
            "vehicleId": vid,
            "vin": vehicle_params.get("vin"),
            "fleetId": vehicle_params.get("fleetId") or (series[0].get("fleetId") if series else None),
            "make": vehicle_params.get("make"),
            "model": vehicle_params.get("model"),
            "year": vehicle_params.get("year"),
            "purchasePrice": vehicle_params.get("purchasePrice"),
            "seriesLengthMonths": timing["series_length"],
            "crossoverMonth": None if passed else timing["crossover_month"],
            "monthsUntilCrossover": months_until,
            "crossoverPassed": passed,
            "rSquared": timing["r_squared"],
            "rSquaredMeaningful": timing["r_squared_meaningful"],
            "currentMonthlyMaintenance": current_maint,
            "monthlyDepreciation": timing["depreciation_params"]["monthly_depreciation"],
            "tireStatus": tire_status,
            "tirePositions": tire_positions,
            "provenance": row_provenance,
        })

    # --- Summary counts -------------------------------------------------
    total_vehicles = len(output_rows)
    sell_recommended = 0
    sell_soon = 0
    healthy = 0
    insufficient_data = 0
    past_crossover = 0
    tires_need_replacement = 0
    crossover_months_list: list[int] = []

    for row in output_rows:
        # Tire KPI count
        if row["tireStatus"] == "needs_replacement":
            tires_need_replacement += 1

        # Sell-timing bucket — insufficientData excluded from sell counts
        if not row["rSquaredMeaningful"]:
            insufficient_data += 1
        elif row["crossoverPassed"]:
            # Amended 2026-10-07: past crossover = sell recommended, no months.
            sell_recommended += 1
            past_crossover += 1
        elif row["monthsUntilCrossover"] is not None:
            m = row["monthsUntilCrossover"]
            if m <= lifecycle._SELL_RECOMMENDED_MAX_MONTHS:
                sell_recommended += 1
            elif m <= lifecycle._SELL_SOON_MAX_MONTHS:
                sell_soon += 1
            else:
                healthy += 1
            crossover_months_list.append(m)
        else:
            # crossoverMonth is None (no crossover in horizon) → healthy
            healthy += 1

    avg_months_to_crossover: float | None = (
        sum(crossover_months_list) / len(crossover_months_list)
        if crossover_months_list
        else None
    )

    # avgMonthlyDepreciation: fleet mean across ALL rows (D9 invariant #4)
    avg_monthly_depreciation: float | None = None
    if output_rows:
        depreciation_values = [
            r["monthlyDepreciation"]
            for r in output_rows
            if r["monthlyDepreciation"] is not None
        ]
        if depreciation_values:
            avg_monthly_depreciation = sum(depreciation_values) / len(depreciation_values)

    # --- Fleet monthly trend (D9) ---------------------------------------
    # Group cost_rows by yearMonth; average maintenanceCost and count distinct vehicleIds.
    trend_buckets: dict[str, dict] = {}
    for row in cost_rows:
        ym = row["yearMonth"]
        if ym not in trend_buckets:
            trend_buckets[ym] = {"total": 0.0, "vehicle_ids": set()}
        trend_buckets[ym]["total"] += float(row["maintenanceCost"])
        trend_buckets[ym]["vehicle_ids"].add(row["vehicleId"])

    # Only emit months with at least one reporter (D9 invariant #3)
    fleet_monthly_trend: list[dict] = []
    for ym in sorted(trend_buckets):
        bucket = trend_buckets[ym]
        count = len(bucket["vehicle_ids"])
        if count >= 1:
            fleet_monthly_trend.append({
                "yearMonth": ym,
                "avgMaintenance": bucket["total"] / count,
                "vehicleCount": count,
            })

    # --- Top-level provenance -------------------------------------------
    # Weakest across all row provenances; if no rows, default to 'simulated'
    # (no real data was processed — the label is honest)
    if all_provenances:
        top_provenance = weakest_provenance(all_provenances)
    else:
        top_provenance = "simulated"

    return {
        "summary": {
            "totalVehicles": total_vehicles,
            "sellRecommendedCount": sell_recommended,
            "sellSoonCount": sell_soon,
            "healthyCount": healthy,
            "insufficientDataCount": insufficient_data,
            "pastCrossoverCount": past_crossover,
            "tiresNeedReplacementCount": tires_need_replacement,
            "avgMonthsToCrossover": avg_months_to_crossover,
            "avgMonthlyDepreciation": avg_monthly_depreciation,
            "horizonMonths": horizon_months,
        },
        "fleetMonthlyTrend": fleet_monthly_trend,
        "rows": output_rows,
        "provenance": top_provenance,
    }


# --- comparisons --------------------------------------------------------------
def _random_fleet(seed: int) -> tuple[list[dict], dict, dict]:
    rng = random.Random(seed)
    rows: list[dict] = []
    vehicles: dict = {}
    tires: dict = {}
    for v in range(rng.randint(0, 40)):
        vid = f"VEH-{seed}-{v}"
        months = rng.choice([1, 2, 3, 5, 12, 24, 36])
        start = rng.uniform(0, 600)
        slope = rng.choice([0.0, rng.uniform(-20, 20), rng.uniform(0, 3), 1e-9])
        first = rng.randint(0, 12)
        series_months = sorted(rng.sample(range(first, first + 48), months))
        for i, m in enumerate(series_months):
            rows.append({
                "vehicleId": vid, "yearMonth": f"{2022 + m // 12}-{m % 12 + 1:02d}",
                "maintenanceCost": max(0.0, start + slope * i + rng.uniform(-30, 30)),
                "provenance": rng.choice(["simulated", "simulated", "derived"]),
                "fleetId": rng.choice(["flt-a", "flt-b"]),
            })
        if rng.random() < 0.8:
            vehicles[vid] = {
                "vehicleId": vid, "vin": f"VIN{seed}{v}", "fleetId": rng.choice(["flt-a", None]),
                "make": "Meridian", "model": "Range", "year": 2020 + v % 5,
                "purchasePrice": rng.choice([12000.0, 30000.0, 60000.0, 90000]),
                "provenance": rng.choice(["simulated", "derived"]),
            }
        if rng.random() < 0.5:
            tires[vid] = {"vehicleId": vid, "provenance": "simulated", "positions": [
                {"position": "FL", "treadDepthMm": rng.uniform(1, 9),
                 "wearCategory": rng.choice(["ok", "monitor", "replace"]),
                 "needsReplacement": rng.random() < 0.2}]}
    rng.shuffle(rows)
    return rows, vehicles, tires


_HORIZONS = [1, 2, 6, 7, 12, 13, 24, 36, 60, 120, 240, 599, 600]


@pytest.mark.parametrize("seed", range(40))
def test_split_matches_the_pre_split_analysis_for_every_horizon(seed):
    rows, vehicles, tires = _random_fleet(seed)
    facts = lifecycle.lifecycle_facts(rows, vehicles, tires)
    trend = lifecycle.fleet_monthly_trend(rows)
    for horizon in _HORIZONS:
        expected = _reference_analyze_fleet_lifecycle(rows, vehicles, tires, horizon)
        assert lifecycle.summarize_fleet_lifecycle(facts, trend, horizon) == expected, horizon
        assert lifecycle.analyze_fleet_lifecycle(rows, vehicles, tires, horizon) == expected, horizon


def test_random_fleets_cover_every_bucket():
    """Guard against a vacuous comparison: the cases must hit every sell bucket."""
    seen = {"sell": 0, "soon": 0, "healthy": 0, "insufficient": 0, "past": 0,
            "within36": 0, "beyond36": 0, "never": 0}
    for seed in range(40):
        rows, vehicles, tires = _random_fleet(seed)
        s = _reference_analyze_fleet_lifecycle(rows, vehicles, tires, 600)["summary"]
        seen["sell"] += s["sellRecommendedCount"] - s["pastCrossoverCount"]
        seen["past"] += s["pastCrossoverCount"]
        seen["soon"] += s["sellSoonCount"]
        seen["healthy"] += s["healthyCount"]
        seen["insufficient"] += s["insufficientDataCount"]
        # Crossovers on both sides of the default horizon, and none at all: the
        # horizon cut in summarize_fleet_lifecycle is exercised in both directions.
        for fact in lifecycle.lifecycle_facts(rows, vehicles, tires):
            k = fact["crossoverOffset"]
            seen["never" if k is None else "within36" if k <= 36 else "beyond36"] += 1
    assert all(v > 0 for v in seen.values()), seen


def test_a_crossover_beyond_the_horizon_is_none_and_within_it_is_the_offset():
    rows = [{"vehicleId": "V", "yearMonth": f"2025-{m:02d}", "maintenanceCost": 100.0 + 10 * m,
             "provenance": "simulated"} for m in range(1, 7)]
    facts = lifecycle.lifecycle_facts(rows, {"V": {"purchasePrice": 60000.0}}, {})
    k = facts[0]["crossoverOffset"]
    assert k is not None and k > 1
    trend = lifecycle.fleet_monthly_trend(rows)
    assert lifecycle.summarize_fleet_lifecycle(facts, trend, k)["rows"][0]["monthsUntilCrossover"] == k
    assert lifecycle.summarize_fleet_lifecycle(facts, trend, k - 1)["rows"][0]["monthsUntilCrossover"] is None


def test_summary_refuses_a_horizon_beyond_the_facts():
    with pytest.raises(ValueError):
        lifecycle.summarize_fleet_lifecycle([], [], lifecycle.MAX_HORIZON_MONTHS + 1)
