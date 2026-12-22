# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for removing cms-{stage}-storage-location-snapshots (2026-10-26).

AVX spec `.kiro/specs/2026-10-06-fi-rebalancing-stage-e`, task 7.6 (decision U2).

What this file pins
-------------------
* The table, its snapshotDate-index and its two named exports
  (``-location-snapshots-table-name`` / ``-location-snapshots-table-arn``) are gone
  from cms-{stage}-storage, and no resource of the stack names the table.
* The one export cms-{stage}-flink still imports is kept, under its exact
  auto-generated name and output logical ID, with the table's ARN as a literal.
  CloudFormation refuses to delete an imported export or change its value, so a
  different name, logical ID or value would fail the storage deploy. Remove the
  shim and this pin after the next cms-{stage}-flink deploy from main (see the
  comment in storage_stack.py).
* The warranty-claims shim beside it is unchanged (its own pin is in
  test_storage_stack_warranty_claims_removed.py).

Mutations (each fails its own test): change the value; change the export name;
change the output logical ID; put the table back.

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_storage_stack_location_snapshots_removed.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"   # AWS-documentation placeholder, never a real account
_REGION = "us-west-2"
_STORAGE_STACK = f"cms-{_STAGE}-storage"

_KEPT_LOGICAL_ID = "ExportsOutputFnGetAttLocationSnapshotsTable33720068ArnA5373206"
_KEPT_EXPORT_NAME = f"{_STORAGE_STACK}:{_KEPT_LOGICAL_ID}"
_KEPT_VALUE = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_STORAGE_STACK}-location-snapshots"


@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "AWS_REGION")}
    os.environ.update({"DEPLOYMENT_STAGE": _STAGE, "AWS_REGION": _REGION})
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


def test_kept_export_name_and_literal_value(template):
    outputs = template.get("Outputs", {})
    assert _KEPT_LOGICAL_ID in outputs, (
        f"the export cms-{_STAGE}-flink imports must keep output logical ID {_KEPT_LOGICAL_ID}"
    )
    out = outputs[_KEPT_LOGICAL_ID]
    assert out.get("Export", {}).get("Name") == _KEPT_EXPORT_NAME
    # A literal string, byte-identical to what the table's GetAtt resolved to.
    assert out.get("Value") == _KEPT_VALUE, out.get("Value")


def test_the_export_name_appears_exactly_once(template):
    names = [o.get("Export", {}).get("Name") for o in template.get("Outputs", {}).values()]
    assert names.count(_KEPT_EXPORT_NAME) == 1


def test_table_and_named_exports_are_gone(template):
    for logical_id, res in template["Resources"].items():
        assert "LocationSnapshots" not in logical_id, f"{logical_id} is back in the stack"
        if res.get("Type") == "AWS::DynamoDB::Table":
            assert "location-snapshots" not in json.dumps(res["Properties"].get("TableName", "")), (
                "cms-{stage}-storage-location-snapshots is back in the stack"
            )
    export_names = {o.get("Export", {}).get("Name") for o in template.get("Outputs", {}).values()}
    assert f"{_STORAGE_STACK}-location-snapshots-table-name" not in export_names
    assert f"{_STORAGE_STACK}-location-snapshots-table-arn" not in export_names
    # Only the shim's literal ARN may still name the table anywhere in the template.
    blob = json.dumps({k: v for k, v in template.get("Outputs", {}).items() if k != _KEPT_LOGICAL_ID})
    assert "location-snapshots" not in blob
    assert "location-snapshots" not in json.dumps(template["Resources"])
