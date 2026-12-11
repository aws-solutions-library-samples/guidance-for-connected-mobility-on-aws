# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for the PM-plans table on cms-{stage}-storage.

Spec: 2026-10-05-fi-fleet-health-stage-d § G7-D5.

What this file pins
-------------------
* ``cms-{stage}-storage-pm-plans``
  PK fleetId (S), SK planId (S).  PAY_PER_REQUEST.  PITR on.
  RemovalPolicy RETAIN.  Encryption AWS_MANAGED.
  StreamViewType NEW_AND_OLD_IMAGES.  No GSIs.
* NOT in ``self.tables``: no Output exports its name or ARN.
* ``PmPlansTableStreamArn`` output exists with no Export field.

Mutation targets:
  1. Drop PITR              → test_pm_plans_table_has_pitr
  2. RETAIN→DESTROY         → test_pm_plans_table_is_retained
  3. Drop AWS_MANAGED enc   → test_pm_plans_table_is_encrypted
  4. Remove stream          → test_pm_plans_table_has_stream
  5. Rename PK              → test_pm_plans_table_key_schema
  6. Add to self.tables     → test_pm_plans_table_name_not_exported

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_storage_stack_pm_plans.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

import pytest

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_STORAGE_STACK = f"cms-{_STAGE}-storage"
_PM_PLANS_TABLE = f"{_STORAGE_STACK}-pm-plans"


@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    saved = {}
    for k, v in {"DEPLOYMENT_STAGE": _STAGE, "AWS_REGION": _REGION}.items():
        saved[k] = os.environ.get(k)
        os.environ[k] = v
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


def _require_table(template: dict, table_name: str) -> dict:
    for r in template["Resources"].values():
        if r.get("Type") == "AWS::DynamoDB::Table":
            if r["Properties"].get("TableName") == table_name:
                return r
    tables = [
        r["Properties"].get("TableName")
        for r in template["Resources"].values()
        if r.get("Type") == "AWS::DynamoDB::Table"
    ]
    assert False, (
        f"Table {table_name!r} not found. Present: "
        f"{sorted(t for t in tables if isinstance(t, str))}"
    )



def test_pm_plans_table_exists(template) -> None:
    """Mutation: remove PmPlansTable from storage_stack.py → fails here."""
    _require_table(template, _PM_PLANS_TABLE)


def test_pm_plans_table_key_schema(template) -> None:
    """PK fleetId (S), SK planId (S) — § G7-D5.

    Mutation: rename pk to fleetId2 → schema assertion fails.
    """
    props = _require_table(template, _PM_PLANS_TABLE)["Properties"]
    schema = {k["AttributeName"]: k["KeyType"] for k in props["KeySchema"]}
    assert schema == {"fleetId": "HASH", "planId": "RANGE"}, (
        f"key schema is {schema!r}; expected fleetId HASH, planId RANGE"
    )
    attr_types = {a["AttributeName"]: a["AttributeType"] for a in props["AttributeDefinitions"]}
    assert attr_types.get("fleetId") == "S", "fleetId must be type S"
    assert attr_types.get("planId") == "S", "planId must be type S"


def test_pm_plans_table_billing_mode(template) -> None:
    """PAY_PER_REQUEST — no provisioned throughput."""
    props = _require_table(template, _PM_PLANS_TABLE)["Properties"]
    assert props.get("BillingMode") == "PAY_PER_REQUEST", (
        f"BillingMode is {props.get('BillingMode')!r}; expected PAY_PER_REQUEST"
    )
    assert "ProvisionedThroughput" not in props, "PAY_PER_REQUEST must not set ProvisionedThroughput"


def test_pm_plans_table_has_pitr(template) -> None:
    """Mutation: disable PITR → PointInTimeRecoveryEnabled becomes False."""
    props = _require_table(template, _PM_PLANS_TABLE)["Properties"]
    pitr = props.get("PointInTimeRecoverySpecification", {})
    assert pitr.get("PointInTimeRecoveryEnabled") is True, (
        f"PointInTimeRecoveryEnabled is {pitr.get('PointInTimeRecoveryEnabled')!r}; expected True"
    )


def test_pm_plans_table_is_retained(template) -> None:
    """Mutation: RemovalPolicy=DESTROY → DeletionPolicy becomes 'Delete'."""
    resource = _require_table(template, _PM_PLANS_TABLE)
    assert resource.get("DeletionPolicy") == "Retain", (
        f"DeletionPolicy is {resource.get('DeletionPolicy')!r}; expected 'Retain'"
    )
    assert resource.get("UpdateReplacePolicy") == "Retain"


def test_pm_plans_table_is_encrypted(template) -> None:
    """Mutation: drop encryption=AWS_MANAGED → SSEEnabled absent/False."""
    props = _require_table(template, _PM_PLANS_TABLE)["Properties"]
    sse = props.get("SSESpecification", {})
    assert sse.get("SSEEnabled") is True, (
        f"SSESpecification is {sse!r}; expected SSEEnabled True (TableEncryption.AWS_MANAGED)"
    )
    assert sse.get("SSEType", "KMS") == "KMS"
    assert "KMSMasterKeyId" not in sse, "spec uses AWS-managed key, not a customer key"


def test_pm_plans_table_has_stream(template) -> None:
    """StreamViewType must be NEW_AND_OLD_IMAGES — ADP consumes the stream."""
    props = _require_table(template, _PM_PLANS_TABLE)["Properties"]
    assert props.get("StreamSpecification", {}).get("StreamViewType") == "NEW_AND_OLD_IMAGES", (
        f"StreamViewType is {props.get('StreamSpecification')!r}; expected NEW_AND_OLD_IMAGES"
    )


def test_pm_plans_table_has_no_gsis(template) -> None:
    """Table has no GSIs — plans are accessed by fleet partition only."""
    props = _require_table(template, _PM_PLANS_TABLE)["Properties"]
    assert "GlobalSecondaryIndexes" not in props, (
        f"PmPlansTable must have no GSIs; found {props['GlobalSecondaryIndexes']}"
    )


def test_pm_plans_table_name_not_exported(template) -> None:
    """Table is NOT in self.tables: no CfnOutput exports its name or ARN.

    Mutation: add pm_plans to self.tables → a TableName/TableArn output appears.
    """
    outputs = template.get("Outputs", {})
    for key, val in outputs.items():
        if "pm" in key.lower() and "plans" in key.lower():
            exp = val.get("Export", {})
            assert exp == {} or exp is None, (
                f"Output {key!r} has an Export: {exp!r}; pm-plans table must not be exported"
            )
    exported_values = [
        v.get("Value") for v in outputs.values()
        if isinstance(v.get("Export", {}).get("Name"), str)
        and "pm" in (v.get("Export", {}).get("Name") or "").lower()
        and "plans" in (v.get("Export", {}).get("Name") or "").lower()
    ]
    assert not exported_values, (
        f"Found pm-plans related exports: {exported_values!r}; table must not be in self.tables"
    )


def test_pm_plans_stream_arn_output_exists_without_export(template) -> None:
    """PmPlansTableStreamArn output exists but carries no Export field."""
    outputs = template.get("Outputs", {})
    stream_outputs = {k: v for k, v in outputs.items() if k == "PmPlansTableStreamArn"}
    assert stream_outputs, (
        "PmPlansTableStreamArn output not found; "
        f"present outputs: {sorted(outputs)}"
    )
    for key, val in stream_outputs.items():
        assert "Export" not in val, (
            f"Output {key!r} must have no Export (it has {val.get('Export')!r}); "
            "ADP takes the ARN as a deploy-time context value"
        )
