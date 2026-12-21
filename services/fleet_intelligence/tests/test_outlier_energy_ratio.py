"""Test: /cpm/outliers forwards the energy cohort ratio (ratioCohortEnergy).

The UI picks the per-flag ratio (`flag === "energy"` → ratioCohortEnergy). The
ADP view carries `energy_ratio_cohort` alongside `ratio_cohort`; before this fix
the handler dropped it, and the UI showed the total-cost cohort ratio for energy
outliers (reading ×0.92 next to a warning indicator).

Issue: issues/2026-10-09-fi-cost-screen-defects/
"""
from __future__ import annotations

from services.fleet_intelligence.index import _build_cpm_outlier_result


def _snapshot_with_outlier(**outlier_fields):
    """Build a minimal snapshot carrying one monthly row and one outlier row.

    The outlier row's fields are merged over the defaults; the monthly row
    (`total_cost`, `miles`) exists so the fleetMeanCpm > 0 check passes.
    """
    outlier = {
        "vehicle_id": "VEH-E1",
        "fleet_id": "flt-x",
        "year_month": "2026-09",
        "cost_per_mile": 0.9,
        "ratio_cohort": 0.95,
        # Default: an energy outlier the ADP view would emit.
        "flag": "energy",
        "severity": "attention",
        "energy_ratio_cohort": 1.42,
        "energy_excess_usd": 50.0,
        "energy_method": "own",
    }
    outlier.update(outlier_fields)
    return {
        "dataMonth": "2026-09",
        "monthly": [
            {
                "vehicle_id": "VEH-E1",
                "fleet_id": "flt-x",
                "year_month": "2026-09",
                "total_cost": 900.0,
                "miles": 1000.0,
                "provenance": "simulated",
            }
        ],
        "outliers": [outlier],
    }


def test_handler_forwards_energy_ratio_cohort_as_ratioCohortEnergy():
    snap = _snapshot_with_outlier()
    result = _build_cpm_outlier_result(snap, "flt-x", snap["monthly"], snap["outliers"])
    assert result is not None
    rows = result["data"]
    assert len(rows) == 1
    row = rows[0]
    # The UI consumes `ratioCohortEnergy` for `flag === "energy"` rows.
    assert row.get("ratioCohortEnergy") == 1.42, (
        f"energy_ratio_cohort → ratioCohortEnergy passthrough missing: {row!r}"
    )
    # The total-cost cohort ratio is still carried under its own key.
    assert row.get("ratioCohort") == 0.95


def test_mutation_dropping_the_energy_ratio_breaks_the_contract():
    """Mutation guard: if someone deletes the energy_ratio_cohort pair from the
    handler's translation loop (the exact mistake that produced this bug), this
    test must fail. We verify by reading the key the UI consumes; the mutation
    is "remove the field from the output" and the detection is "the field is
    absent or wrong".
    """
    snap = _snapshot_with_outlier(energy_ratio_cohort=2.5)
    result = _build_cpm_outlier_result(snap, "flt-x", snap["monthly"], snap["outliers"])
    row = result["data"][0]
    # Positive control first: field present + correct value.
    assert "ratioCohortEnergy" in row
    assert row["ratioCohortEnergy"] == 2.5

    # Negative control: with the ADP row missing the field, the handler emits
    # None (never silently 0 or the total ratio).
    snap_missing = _snapshot_with_outlier()
    snap_missing["outliers"][0].pop("energy_ratio_cohort")
    result_missing = _build_cpm_outlier_result(
        snap_missing, "flt-x", snap_missing["monthly"], snap_missing["outliers"]
    )
    row_missing = result_missing["data"][0]
    # The handler should either omit the key or emit None — both read as
    # "no energy ratio" in the UI; it must NOT silently inherit ratioCohort.
    assert row_missing.get("ratioCohortEnergy") is None
    assert row_missing.get("ratioCohort") == 0.95
