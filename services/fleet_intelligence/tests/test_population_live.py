"""Live check: the Lifecycle population block built from the real ADP rollup.

Task 2.14 of ADP spec 2026-09-30-cms-adp-convergence-stage1. Every other
population test serves the rollup from a fake S3; this one reads the real
artifact the hourly refresh-adp-rollup task writes, through the same
``_load_population`` the handler calls, so a shape the fixtures don't model
fails here instead of in production. Read-only (one S3 GetObject).

Skipped unless LIVE_TESTS=1. Runs as whoever holds the credentials, not as the
FI Lambda's role, so it proves the shape, not the role's S3 grant (the Lambda
already reads this object on every Lifecycle call).

    LIVE_TESTS=1 ADP_REGION=us-east-1 \\
    ATHENA_OUTPUT_LOC="s3://cms-staging-athena-results-$(aws sts get-caller-identity --query Account --output text)-us-east-1/fleet-intelligence/" \\
    python3 -m pytest services/fleet_intelligence/tests/test_population_live.py -v
"""
from __future__ import annotations

import json
import os
import re

import pytest

from services.fleet_intelligence import index

pytestmark = pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1", reason="LIVE_TESTS=1 not set")

_POPULATION_KEYS = {
    "computedAt", "windowMonths", "horizonMonths", "provenance",
    "assumptions", "summary", "monthlyTrend", "cohorts",
}
_VIN = re.compile(r"[A-HJ-NPR-Z0-9]{17}")


def _keys(obj) -> set:
    if isinstance(obj, dict):
        return set(obj) | set().union(*(_keys(v) for v in obj.values()))
    if isinstance(obj, list):
        return set().union(*(_keys(v) for v in obj)) if obj else set()
    return set()


def test_real_rollup_builds_a_population_block():
    assert os.environ.get("ATHENA_OUTPUT_LOC", "").startswith("s3://"), "set ATHENA_OUTPUT_LOC"
    population, unavailable = index._load_population()
    assert unavailable is None, f"population unavailable: {unavailable}"
    assert set(population) == _POPULATION_KEYS
    assert population["summary"]["totalVehicles"] > 1_000_000
    assert population["cohorts"], "no cohorts"
    # The trend can carry one partial month beyond the window (37 seen for 36 on 2026-09-25).
    assert 0 < len(population["monthlyTrend"]) <= population["windowMonths"] + 1


def test_real_population_block_carries_no_per_vehicle_data():
    population, _ = index._load_population()
    assert population is not None
    lowered = {k.replace("_", "").lower() for k in _keys(population)}
    assert not lowered & {"vin", "vins", "vehicleid", "fleetid", "owneremail", "series",
                          "topcrossovers", "evidence", "scope"}
    text = json.dumps(population)
    assert not any(_VIN.fullmatch(tok) for tok in re.findall(r"[A-Za-z0-9]+", text.upper()))
