"""Live, read-only check of the Energy tab's ADP read (spec 2026-10-27-fi-energy-tab task 3.2).

Opt-in: ``LIVE_TESTS=1`` plus the FI Lambda's settings, e.g.::

    LIVE_TESTS=1 ADP_STAGE=staging ADP_REGION=us-east-1 AWS_DEFAULT_REGION=us-west-2 \
    ATHENA_WORKGROUP=cms-staging-analytics \
    ATHENA_OUTPUT_LOC=s3://cms-staging-athena-results-<acct>-us-east-1/fleet-intelligence/ \
    VEHICLES_TABLE_NAME=cms-staging-storage-vehicles ADP_DATA_PROVENANCE=simulated \
    python -m pytest tests/test_energy_live.py -q

Runs as the caller (usually the operator, an LF admin), so it proves the SQL and the
data, not the FI role's grants: those are proven by the FI Lambda's first refresh after
deploy. Reads Athena (12-month window) and Scans the vehicles table; writes nothing but
Athena's own result files.
"""
from __future__ import annotations

import math
import os

import pytest

from services.fleet_intelligence import adp_source, index

pytestmark = pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1", reason="LIVE_TESTS=1 not set")

_FLEET = os.environ.get("ENERGY_LIVE_FLEET", "demo-rental-carshare")


def test_energy_rows_agree_with_the_cost_rows_and_build_a_body():
    window = int(os.environ.get("FI_WINDOW_MONTHS", "12"))
    energy = adp_source.fetch_vehicle_energy_monthly(None, window_months=window)
    monthly = adp_source.fetch_vehicle_cost_monthly(None, window_months=window)
    assert energy, "the view returned no managed vin-months"
    for r in energy:
        for col in adp_source._ENERGY_AMOUNT_COLUMNS:
            assert math.isfinite(r[col]) and r[col] >= 0, (col, r["vehicle_id"])
        assert abs(r["depot_kwh"] + r["public_kwh"] - r["kwh"]) < 1e-6
        assert abs(r["depot_cost"] + r["public_cost"] - r["energy_cost"]) < 1e-6

    # Same (vehicle, month) rows and energy cost as the cost read, through both readers.
    e_by_key = {(r["vehicle_id"], r["year_month"]): r["energy_cost"] for r in energy}
    m_by_key = {(r["vehicle_id"], r["year_month"]): r["energy_cost"] for r in monthly}
    assert e_by_key.keys() == m_by_key.keys()
    assert all(e_by_key[k] == m_by_key[k] for k in e_by_key)

    scope = [r for r in energy if r["fleet_id"] == _FLEET]
    assert scope, f"no energy rows for {_FLEET}"
    data_month = max(r["year_month"] for r in energy)
    body = index._build_energy_result({"dataMonth": data_month}, scope, [])
    s = body["summary"]
    month_rows = [r for r in scope if r["year_month"] == s["yearMonth"]]
    assert s["vehicleCount"] == len({r["vehicle_id"] for r in month_rows}) == len(body["vehicles"])
    assert s["energyCost"] == pytest.approx(sum(r["energy_cost"] for r in month_rows))
    assert [f["fleetId"] for f in body["fleets"]] == [_FLEET]
    print(
        f"\nLIVE energy {_FLEET} {s['yearMonth']}: vehicles={s['vehicleCount']} "
        f"kwh={s['kwh']:.1f} cost={s['energyCost']:.2f} perKwh={s['costPerKwh']:.4f} "
        f"depotShare={s['depotKwhShare']:.3f} rows={len(energy)}"
    )
