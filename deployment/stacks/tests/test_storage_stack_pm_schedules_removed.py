# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for removing cms-{stage}-storage-pm-schedules (2026-10-26).

AVX spec `.kiro/specs/2026-10-05-fi-fleet-health-stage-d`, task 7.8. The table's rows
were migrated to pm-plans on 2026-10-23; nothing reads or writes it since.

What this file pins
-------------------
* The table and its fleetId-nextDueDate-index are gone from cms-{stage}-storage, and
  no resource of the stack names the table, so cms-{stage}-flink's grant loop over
  ``StorageStack.tables`` no longer sees it.
* The one export cms-{stage}-flink still imports is kept, under its exact
  auto-generated name and output logical ID, with the table's ARN as a literal.
  CloudFormation refuses to delete an imported export or change its value, so a
  different name, logical ID or value would fail the storage deploy. Remove the
  shim and this pin after the next cms-{stage}-flink deploy from main (see the
  comment in storage_stack.py).
* The named exports the per-table loop made, cms-{stage}-storage-pm-schedules-table-name
  and -table-arn, go with the table: `aws cloudformation list-imports` answered "not
  imported by any stack" for both on 2026-10-26 (staging), so the storage update can
  delete them.
* The warranty-claims and location-snapshots shims beside it are unchanged (each
  also has its own pin file).

Mutations (each fails its own test): change the value; change the export name;
change the output logical ID; put the table back.

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_storage_stack_pm_schedules_removed.py -v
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

# The live export (read 2026-10-26 with `aws cloudformation list-exports`): name
# cms-staging-storage:ExportsOutputFnGetAttPmSchedulesTable5C187E32ArnA0C81774,
# imported by cms-staging-flink only.
_KEPT_LOGICAL_ID = "ExportsOutputFnGetAttPmSchedulesTable5C187E32ArnA0C81774"
_KEPT_EXPORT_NAME = f"{_STORAGE_STACK}:{_KEPT_LOGICAL_ID}"
_KEPT_VALUE = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_STORAGE_STACK}-pm-schedules"


@pytest.fixture(scope="module")
def stack_and_template():
    from aws_cdk import App, Environment
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "AWS_REGION")}
    os.environ.update({"DEPLOYMENT_STAGE": _STAGE, "AWS_REGION": _REGION})
    try:
        app = App()
        stack = StorageStack(app, _STORAGE_STACK,
                             env=Environment(account=_ACCOUNT, region=_REGION))
        template = json.loads(json.dumps(app.synth().get_stack_by_name(_STORAGE_STACK).template))
        return stack, template
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.fixture(scope="module")
def template(stack_and_template) -> dict:
    return stack_and_template[1]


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


def test_table_and_index_are_gone(template):
    for logical_id, res in template["Resources"].items():
        assert "PmSchedules" not in logical_id, f"{logical_id} is back in the stack"
        if res.get("Type") == "AWS::DynamoDB::Table":
            assert "pm-schedules" not in json.dumps(res["Properties"].get("TableName", "")), (
                "cms-{stage}-storage-pm-schedules is back in the stack"
            )
    # Only the shim's literal ARN may still name the table anywhere in the template.
    blob = json.dumps({k: v for k, v in template.get("Outputs", {}).items() if k != _KEPT_LOGICAL_ID})
    assert "pm-schedules" not in blob
    assert "pm-schedules" not in json.dumps(template["Resources"])
    assert "fleetId-nextDueDate-index" not in json.dumps(template["Resources"])


def test_not_shared_with_flink(stack_and_template):
    """flink_stack.py grants read/write on every StorageStack.tables entry."""
    stack, _ = stack_and_template
    assert "pm_schedules" not in stack.tables
    for name, table in stack.tables.items():
        # Not every entry is a Table (e.g. `datalake_bucket_name` is a str).
        value = table.table_name if hasattr(table, "table_name") else table
        assert "pm-schedules" not in str(stack.resolve(value)), name


def test_sibling_shims_unchanged(template):
    outputs = template.get("Outputs", {})
    for logical_id, table in (
        ("ExportsOutputFnGetAttWarrantyClaimsTableD12250A7Arn21E06E9B", "warranty-claims"),
        ("ExportsOutputFnGetAttLocationSnapshotsTable33720068ArnA5373206", "location-snapshots"),
    ):
        assert outputs.get(logical_id, {}).get("Value") == (
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_STORAGE_STACK}-{table}"
        ), logical_id
