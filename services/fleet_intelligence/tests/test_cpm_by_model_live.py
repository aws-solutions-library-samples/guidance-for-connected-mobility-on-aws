"""Live, read-only check of the CPM-by-model read (issues/2026-10-28-cpm-by-oem-shows-one-bar/).

Opt-in: ``LIVE_TESTS=1`` plus the FI Lambda's settings, e.g.::

    LIVE_TESTS=1 ADP_STAGE=staging ADP_REGION=us-east-1 AWS_DEFAULT_REGION=us-west-2 \
    ATHENA_WORKGROUP=cms-staging-analytics \
    ATHENA_OUTPUT_LOC=s3://cms-staging-athena-results-<acct>-us-east-1/fleet-intelligence/ \
    VEHICLES_TABLE_NAME=cms-staging-storage-vehicles ADP_DATA_PROVENANCE=simulated \
    python -m pytest services/fleet_intelligence/tests/test_cpm_by_model_live.py -q -s

Runs the changed monthly reader SQL against real Athena as the caller (usually the
operator, an LF admin), so it proves the SQL and the data, not the FI role's grants:
those are proven by the FI Lambda's first refresh after deploy. Reads Athena (the
12-month window) and Scans the vehicles table; writes nothing but Athena's own
result files.
"""
from __future__ import annotations

import os

import pytest

from services.fleet_intelligence import adp_source, cost_views, index, lifecycle_cache

pytestmark = pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1", reason="LIVE_TESTS=1 not set")

_FLEET = os.environ.get("CPM_LIVE_FLEET", "demo-rental-carshare")


def test_live_rows_carry_a_model_and_the_fleet_has_more_than_one_bar():
    window = int(os.environ.get("FI_WINDOW_MONTHS", "12"))
    monthly = adp_source.fetch_vehicle_cost_monthly(None, window_months=window)
    assert monthly, "the view returned no managed vin-months"
    assert all(isinstance(r.get("model"), str) and r["model"] for r in monthly)
    assert {r["make"] for r in monthly} != set(), "no make read"

    snapshot = {
        "schemaVersion": cost_views.SCHEMA_VERSION, "readAt": "2026-10-28T00:00:00+00:00",
        "windowMonths": window, "dataMonth": max(r["year_month"] for r in monthly),
        "monthly": monthly, "outliers": [], "energy": [],
    }
    assert cost_views.monthly_rows_carry_model(snapshot)
    views = {name: body["results"] for _k, name, _s, body in index._cpm_views_from_snapshot(snapshot)}
    scope = views[lifecycle_cache.scope_name(_FLEET)]
    by_model = scope["model"]["data"]
    scope_vehicles = {r["vehicle_id"] for r in monthly if r["fleet_id"] == _FLEET}
    assert len(by_model) > 1, f"{_FLEET} has one model only: {by_model}"
    assert sum(row["vehicleCount"] for row in by_model) == len(scope_vehicles)
    assert sum(row["totalCost"] for row in by_model) == pytest.approx(
        sum(row["totalCost"] for row in scope["oem"]["data"]))
    print(f"\nLIVE {_FLEET}: rows={sum(r['fleet_id'] == _FLEET for r in monthly)} "
          f"vehicles={len(scope_vehicles)} makes={sorted({r['make'] for r in monthly})}")
    for row in sorted(by_model, key=lambda r: -r["cpm"]):
        print(f"  {row['group']:<12} cpm=${row['cpm']:.3f}/mi vehicles={row['vehicleCount']} "
              f"miles={row['totalMiles']:.0f}")
