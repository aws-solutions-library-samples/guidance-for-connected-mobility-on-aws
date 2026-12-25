# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for the trips table's thin ``vehicleId-tripTotals-index``.

Spec ``2026-12-19-cost-defects-f1-f2`` (F1). The dashboard aggregates refresher
read trip totals by scanning the trips table every 15 minutes: a Scan bills the
whole ~3 KB row (route lists included) whatever the projection, about 523K read
units a run and 350M a week on staging. It now runs one Query per vehicle on this
index, which carries only the fields ``trip_units.trip_miles`` reads. The index is
only cheap while it stays thin, so the projection is pinned exactly.

Mutation targets (each fails its own assertion):
  1. Projection ALL (the cost comes back)          -> test_totals_index_projection_is_thin
  2. A field trip_miles reads dropped from INCLUDE -> test_totals_index_projection_is_thin
  3. Partition key other than vehicleId, or a sort key added
                                                   -> test_totals_index_keys
  4. Index name drifts from the shared constant    -> test_totals_index_name_is_the_shared_constant
(The reader's projection is matched to the INCLUDE list in test_ui_stack_dashboard_aggregates.py.)

Run (from deployment/):
    ../.venv/bin/python -m pytest stacks/tests/test_storage_stack_trips_totals_index.py -q
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent      # deployment/stacks/tests/
_STACKS = _HERE.parent                       # deployment/stacks/
_DEPLOYMENT = _STACKS.parent                 # deployment/

for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"   # AWS-documentation placeholder
_REGION = "us-west-2"
_STORAGE_STACK = f"cms-{_STAGE}-storage"
_TRIPS_TABLE = f"{_STORAGE_STACK}-trips"
_INDEX = "vehicleId-tripTotals-index"


@pytest.fixture(scope="module")
def trips() -> dict:
    from aws_cdk import App, Environment
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "AWS_REGION")}
    os.environ.update(DEPLOYMENT_STAGE=_STAGE, AWS_REGION=_REGION)
    try:
        app = App()
        StorageStack(app, _STORAGE_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        template = json.loads(json.dumps(app.synth().get_stack_by_name(_STORAGE_STACK).template))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    for resource in template["Resources"].values():
        props = resource.get("Properties", {})
        if resource.get("Type") == "AWS::DynamoDB::Table" and props.get("TableName") == _TRIPS_TABLE:
            return props
    raise AssertionError(f"{_TRIPS_TABLE} not in the synthesized storage stack")


def _gsi(trips):
    found = [g for g in trips.get("GlobalSecondaryIndexes", []) if g["IndexName"] == _INDEX]
    assert len(found) == 1, [g["IndexName"] for g in trips.get("GlobalSecondaryIndexes", [])]
    return found[0]


def test_totals_index_keys(trips) -> None:
    gsi = _gsi(trips)
    assert gsi["KeySchema"] == [{"AttributeName": "vehicleId", "KeyType": "HASH"}]
    types = {a["AttributeName"]: a["AttributeType"] for a in trips["AttributeDefinitions"]}
    assert types["vehicleId"] == "S"


def test_totals_index_projection_is_thin(trips) -> None:
    proj = _gsi(trips)["Projection"]
    assert proj["ProjectionType"] == "INCLUDE"
    assert sorted(proj["NonKeyAttributes"]) == ["distance", "durationMs", "totalDistance"]


def test_totals_index_name_is_the_shared_constant() -> None:
    from stacks._trips_indexes import TRIPS_TOTALS_ATTRIBUTES, TRIPS_TOTALS_INDEX  # noqa: PLC0415

    assert TRIPS_TOTALS_INDEX == _INDEX
    assert sorted(TRIPS_TOTALS_ATTRIBUTES) == ["distance", "durationMs", "totalDistance"]
