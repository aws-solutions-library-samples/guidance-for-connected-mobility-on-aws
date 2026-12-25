# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for removing cms-{stage}-storage-vehicle-costs (2026-10-08).

AVX spec `.kiro/specs/2026-10-02-fi-cost-stage-b`, task 7.2 (decision U6), option 2.

What this file pins
-------------------
* The table and its two named exports (``-vehicle-costs-table-name`` /
  ``-vehicle-costs-table-arn``) are gone from cms-{stage}-storage.
* The literal-ARN export shim kept for cms-{stage}-flink is gone too (removed
  2026-10-26, AVX spec 2026-10-06-fi-rebalancing-stage-e follow-on: `list-imports`
  showed no stack imports it after the 2026-10-13 cms-staging-flink deploy). No
  output may carry its logical ID, its export name, or the old table's name.

Mutations (each fails its own test): put the shim back (any value); put the
table back.

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_storage_stack_vehicle_costs_removed.py -v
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

_SHIM_LOGICAL_ID = "ExportsOutputFnGetAttVehicleCostsTable358CF660Arn3A1E8DC9"
_SHIM_EXPORT_NAME = f"{_STORAGE_STACK}:{_SHIM_LOGICAL_ID}"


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


def test_the_flink_export_shim_is_gone(template):
    outputs = template.get("Outputs", {})
    assert _SHIM_LOGICAL_ID not in outputs, (
        f"output {_SHIM_LOGICAL_ID} is back; nothing imports it (list-imports, 2026-10-26)"
    )
    names = [o.get("Export", {}).get("Name") for o in outputs.values()]
    assert _SHIM_EXPORT_NAME not in names


def test_no_output_names_the_old_table(template):
    # Substring, not the literal ARN: an Fn::Sub re-export of the same ARN must fail too.
    assert "vehicle-costs" not in json.dumps(template.get("Outputs", {}))


def test_table_and_named_exports_are_gone(template):
    for res in template["Resources"].values():
        if res.get("Type") == "AWS::DynamoDB::Table":
            assert "vehicle-costs" not in json.dumps(res["Properties"].get("TableName", "")), (
                "cms-{stage}-storage-vehicle-costs is back in the stack"
            )
    export_names = {o.get("Export", {}).get("Name") for o in template.get("Outputs", {}).values()}
    assert f"{_STORAGE_STACK}-vehicle-costs-table-name" not in export_names
    assert f"{_STORAGE_STACK}-vehicle-costs-table-arn" not in export_names
