# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for the trips table's ``fleetId-startTime-index``.

ADP spec ``2026-10-04-cms-adp-convergence-stage2`` task S6.2 (decisions.md
"2026-10-08 — S6 started", "S6.8 stopped"). The fleet-wide ``GET /api/v1/trips``
queries this index. It projects ALL attributes, like the table's other three
indexes: the route lists 24 non-key attributes and DynamoDB caps an INCLUDE list
at 20, so the first INCLUDE design was rejected at deploy (CMS issue
``2026-10-08-trips-fleet-index-include-over-20-attributes``). With ALL, any
attribute the route projects is in the index, so the old route-vs-index
projection test is retired.

Mutation targets (each fails its own assertion):
  1. Index removed or renamed            -> test_fleet_index_keys
  2. startTime typed S                   -> test_fleet_index_keys (CDK rejects the synth)
  3. Projection INCLUDE or KEYS_ONLY     -> test_fleet_index_projects_all
  4. A second new GSI in the same deploy -> test_trips_has_exactly_five_indexes

Run (from deployment/):
    ../.venv/bin/python -m pytest stacks/tests/test_storage_stack_trips_fleet_index.py -q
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
_INDEX = "fleetId-startTime-index"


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


def _gsi(trips, name):
    found = [g for g in trips.get("GlobalSecondaryIndexes", []) if g["IndexName"] == name]
    assert len(found) == 1, f"{name}: {[g['IndexName'] for g in trips.get('GlobalSecondaryIndexes', [])]}"
    return found[0]


def test_fleet_index_keys(trips) -> None:
    gsi = _gsi(trips, _INDEX)
    assert {k["AttributeName"]: k["KeyType"] for k in gsi["KeySchema"]} == {"fleetId": "HASH", "startTime": "RANGE"}
    types = {a["AttributeName"]: a["AttributeType"] for a in trips["AttributeDefinitions"]}
    assert (types["fleetId"], types["startTime"]) == ("S", "N")


def test_fleet_index_projects_all(trips) -> None:
    # Exactly ALL, with no attribute list: the route reads 24 non-key attributes
    # through this index, more than an INCLUDE list may hold.
    assert _gsi(trips, _INDEX)["Projection"] == {"ProjectionType": "ALL"}


def test_trips_has_exactly_five_indexes(trips) -> None:
    # One GSI create per CloudFormation update on an existing table: S6.8 deployed
    # this index alone, and spec 2026-12-19-cost-defects-f1-f2 adds the thin
    # vehicleId-tripTotals-index alone (pinned in test_storage_stack_trips_totals_index.py),
    # so the other four must be unchanged.
    names = sorted(g["IndexName"] for g in trips["GlobalSecondaryIndexes"])
    assert names == ["driverId-index", _INDEX, "vehicleId-index", "vehicleId-startTime-index",
                     "vehicleId-tripTotals-index"]
    keys = {"driverId-index": {"driverId": "HASH", "startTime": "RANGE"},
            "vehicleId-index": {"vehicleId": "HASH"},
            "vehicleId-startTime-index": {"vehicleId": "HASH", "startTime": "RANGE"}}
    for other, schema in keys.items():
        gsi = _gsi(trips, other)
        assert gsi["Projection"] == {"ProjectionType": "ALL"}
        assert {k["AttributeName"]: k["KeyType"] for k in gsi["KeySchema"]} == schema, other
