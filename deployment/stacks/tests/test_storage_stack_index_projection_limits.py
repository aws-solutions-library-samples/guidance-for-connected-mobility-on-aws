# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""DynamoDB's INCLUDE projection limit, checked at synth for every CMS storage table.

DynamoDB rejects a secondary index whose ``Projection.NonKeyAttributes`` lists more
than 20 names (API reference, ``Projection``: "Maximum number of 20 items").
Nothing before the DynamoDB API checks it: ``cdk synth``, the change-set
``cdk diff`` and the other synth tests all passed for the trips
``fleetId-startTime-index`` with 24, and its first deploy failed and rolled back
(CMS issue ``2026-10-08-trips-fleet-index-include-over-20-attributes``; ADP spec
``2026-10-04-cms-adp-convergence-stage2`` S6.8). This test fails any INCLUDE
global or local secondary index over 20 non-key attributes on any table in
``cms-{stage}-storage``.

Mutation targets (each fails its own assertion):
  1. An existing INCLUDE index (oem1-enrollment-requests ClientRequestIdIndex)
     grown to 21 attributes        -> test_no_storage_index_includes_more_than_20_attributes
  2. The trips fleet index back to INCLUDE with the route's 24
                                    -> test_no_storage_index_includes_more_than_20_attributes
The checker itself is pinned by test_checker_flags_21_and_passes_20 (a synthetic
template), and the synth by an anti-vacuity count, so a broken walk can't pass.
The 100-per-table sum (INCLUDE lists across a table's indexes) is not checked here:
CDK already refuses to synthesize past it (RangeError; S6 projection review S3).

Run (from deployment/):
    ../.venv/bin/python -m pytest stacks/tests/test_storage_stack_index_projection_limits.py -q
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
MAX_INCLUDE_NON_KEY_ATTRIBUTES = 20


def over_limit(template: dict) -> list[str]:
    """``table/index (n)`` for every INCLUDE index listing more than 20 non-key attributes."""
    found = []
    for logical_id, resource in template.get("Resources", {}).items():
        if resource.get("Type") != "AWS::DynamoDB::Table":
            continue
        props = resource.get("Properties", {})
        table = props.get("TableName", logical_id)
        for kind in ("GlobalSecondaryIndexes", "LocalSecondaryIndexes"):
            for index in props.get(kind, []):
                projection = index.get("Projection", {})
                if projection.get("ProjectionType") != "INCLUDE":
                    continue
                n = len(projection.get("NonKeyAttributes", []))
                if n > MAX_INCLUDE_NON_KEY_ATTRIBUTES:
                    found.append(f"{table}/{index.get('IndexName')} ({n})")
    return found


@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "AWS_REGION")}
    os.environ.update(DEPLOYMENT_STAGE=_STAGE, AWS_REGION=_REGION)
    try:
        app = App()
        StorageStack(app, _STORAGE_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_STORAGE_STACK).template))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _include(n: int) -> dict:
    return {"IndexName": f"i{n}", "Projection": {"ProjectionType": "INCLUDE",
                                                 "NonKeyAttributes": [f"a{i}" for i in range(n)]}}


def test_checker_flags_21_and_passes_20() -> None:
    synthetic = {"Resources": {
        "T1": {"Type": "AWS::DynamoDB::Table",
               "Properties": {"TableName": "t1", "GlobalSecondaryIndexes": [_include(20), _include(21)]}},
        "T2": {"Type": "AWS::DynamoDB::Table",
               "Properties": {"TableName": "t2", "LocalSecondaryIndexes": [_include(25)]}},
        "T3": {"Type": "AWS::DynamoDB::Table",
               "Properties": {"TableName": "t3", "GlobalSecondaryIndexes": [
                   {"IndexName": "all", "Projection": {"ProjectionType": "ALL"}}]}},
    }}
    assert over_limit(synthetic) == ["t1/i21 (21)", "t2/i25 (25)"]


def test_no_storage_index_includes_more_than_20_attributes(template) -> None:
    tables = [r for r in template["Resources"].values() if r.get("Type") == "AWS::DynamoDB::Table"]
    indexes = [i for t in tables for k in ("GlobalSecondaryIndexes", "LocalSecondaryIndexes")
               for i in t.get("Properties", {}).get(k, [])]
    # The walk saw the real stack (2026-10-08: 33 tables, 33 indexes), not an empty template.
    assert len(tables) >= 20 and len(indexes) >= 20, (len(tables), len(indexes))
    assert over_limit(template) == []
