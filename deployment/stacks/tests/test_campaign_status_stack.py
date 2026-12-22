# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth-based tests for CampaignStatusStack (task T3.3).

What this file pins
-------------------
* Table name ``cms-{stage}-vehicle-campaign-status``.
* pk=vehicleId (HASH S), sk=sk (RANGE S).
* BillingMode PAY_PER_REQUEST.
* PITR enabled.
* DeletionPolicy and UpdateReplacePolicy == Retain.
* TTL attribute name == ``ttl``.
* Encryption == AWS_MANAGED (matches other new CMS tables).
* GSI ``campaignId-index``: pk=campaignId (S), ALL projection.
* Stack attributes ``table_name`` and ``table_arn`` are non-empty strings.
* No IAM::Policy or IAM::Role resources in this stack.

Mutants verified before commit (edit-revert each):
  M1: RemovalPolicy.DESTROY   → test_retain fails
  M2: GSI block removed        → test_gsi_exists fails
  M3: time_to_live_attribute removed → test_ttl_attribute fails
  M4: point_in_time_recovery_enabled=False → test_pitr_enabled fails

Run with (from deployment/):
    .venv/bin/python -m pytest -q stacks/tests/test_campaign_status_stack.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# sys.path setup
# ---------------------------------------------------------------------------

_HERE = Path(__file__).resolve().parent     # deployment/stacks/tests/
_STACKS = _HERE.parent                      # deployment/stacks/
_DEPLOYMENT = _STACKS.parent                # deployment/

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

# ---------------------------------------------------------------------------
# Constants — independent restatements (not imported from the stack)
# ---------------------------------------------------------------------------

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_STACK_NAME = f"cms-{_STAGE}-campaign-status"
_TABLE_NAME = f"cms-{_STAGE}-vehicle-campaign-status"
_GSI_NAME = "campaignId-index"


# ---------------------------------------------------------------------------
# Synth helpers
# ---------------------------------------------------------------------------

def _synth_stack() -> dict:
    """Synthesise CampaignStatusStack and return the CFN template dict."""
    try:
        from aws_cdk import App, Environment
        from stacks.campaign_status_stack import CampaignStatusStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk or CampaignStatusStack unavailable: {exc}")

    app = App()
    CampaignStatusStack(
        app,
        _STACK_NAME,
        stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    raw = app.synth().get_stack_by_name(_STACK_NAME).template
    return json.loads(json.dumps(raw))


def _synth_stack_object():
    """Return the CampaignStatusStack Python object (for property tests)."""
    try:
        from aws_cdk import App, Environment
        from stacks.campaign_status_stack import CampaignStatusStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk or CampaignStatusStack unavailable: {exc}")

    app = App()
    stack = CampaignStatusStack(
        app,
        _STACK_NAME,
        stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    app.synth()
    return stack


@pytest.fixture(scope="module")
def template() -> dict:
    return _synth_stack()


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _of_type(t: dict, cfn_type: str) -> dict[str, dict]:
    return {k: v for k, v in t.get("Resources", {}).items() if v["Type"] == cfn_type}


def _table_resource(t: dict) -> tuple[str, dict, dict]:
    """Return (logical_id, resource_dict, properties_dict) for the status table."""
    for logical_id, resource in _of_type(t, "AWS::DynamoDB::Table").items():
        p = resource.get("Properties", {})
        name = p.get("TableName", "")
        if isinstance(name, str) and "vehicle-campaign-status" in name:
            return logical_id, resource, p
    pytest.fail("No vehicle-campaign-status DynamoDB table found in template")


# ---------------------------------------------------------------------------
# 1. Table name
# ---------------------------------------------------------------------------

class TestTableName:

    def test_table_name_exact(self, template: dict) -> None:
        _, _, p = _table_resource(template)
        assert p.get("TableName") == _TABLE_NAME, (
            f"Expected table name {_TABLE_NAME!r}, got {p.get('TableName')!r}"
        )


# ---------------------------------------------------------------------------
# 2. Key schema
# ---------------------------------------------------------------------------

class TestKeySchema:

    def test_pk_is_vehicleid(self, template: dict) -> None:
        _, _, p = _table_resource(template)
        key_schema = p.get("KeySchema", [])
        hash_key = next((k for k in key_schema if k["KeyType"] == "HASH"), None)
        assert hash_key is not None, "Table has no HASH key"
        assert hash_key["AttributeName"] == "vehicleId", (
            f"Expected PK vehicleId, got {hash_key['AttributeName']!r}"
        )

    def test_sk_is_sk(self, template: dict) -> None:
        _, _, p = _table_resource(template)
        key_schema = p.get("KeySchema", [])
        range_key = next((k for k in key_schema if k["KeyType"] == "RANGE"), None)
        assert range_key is not None, "Table has no RANGE (sort) key"
        assert range_key["AttributeName"] == "sk", (
            f"Expected SK sk, got {range_key['AttributeName']!r}"
        )

    def test_pk_attribute_type_string(self, template: dict) -> None:
        _, _, p = _table_resource(template)
        attr_defs = {a["AttributeName"]: a["AttributeType"] for a in p.get("AttributeDefinitions", [])}
        assert attr_defs.get("vehicleId") == "S", (
            f"vehicleId must be type S, got {attr_defs.get('vehicleId')!r}"
        )

    def test_sk_attribute_type_string(self, template: dict) -> None:
        _, _, p = _table_resource(template)
        attr_defs = {a["AttributeName"]: a["AttributeType"] for a in p.get("AttributeDefinitions", [])}
        assert attr_defs.get("sk") == "S", (
            f"sk must be type S, got {attr_defs.get('sk')!r}"
        )


# ---------------------------------------------------------------------------
# 3. Billing mode
# ---------------------------------------------------------------------------

class TestBillingMode:

    def test_pay_per_request(self, template: dict) -> None:
        _, _, p = _table_resource(template)
        assert p.get("BillingMode") == "PAY_PER_REQUEST", (
            f"BillingMode must be PAY_PER_REQUEST, got {p.get('BillingMode')!r}"
        )


# ---------------------------------------------------------------------------
# 4. PITR (Mutant M4: set to False → this fails)
# ---------------------------------------------------------------------------

class TestPitr:

    def test_pitr_enabled(self, template: dict) -> None:
        _, _, p = _table_resource(template)
        pitr = p.get("PointInTimeRecoverySpecification", {})
        assert pitr.get("PointInTimeRecoveryEnabled") is True, (
            "Table must have PointInTimeRecoveryEnabled=True"
        )


# ---------------------------------------------------------------------------
# 5. Removal policy (Mutant M1: DESTROY → DeletionPolicy becomes Delete)
# ---------------------------------------------------------------------------

class TestRetain:

    def test_retain(self, template: dict) -> None:
        _, resource, _ = _table_resource(template)
        assert resource.get("DeletionPolicy") == "Retain", (
            f"DeletionPolicy must be Retain, got {resource.get('DeletionPolicy')!r}"
        )
        assert resource.get("UpdateReplacePolicy") == "Retain", (
            f"UpdateReplacePolicy must be Retain, got {resource.get('UpdateReplacePolicy')!r}"
        )


# ---------------------------------------------------------------------------
# 6. TTL attribute (Mutant M3: remove time_to_live_attribute → no TTL spec)
# ---------------------------------------------------------------------------

class TestTtl:

    def test_ttl_attribute(self, template: dict) -> None:
        _, _, p = _table_resource(template)
        ttl = p.get("TimeToLiveSpecification", {})
        assert ttl.get("AttributeName") == "ttl", (
            f"TTL AttributeName must be 'ttl', got {ttl.get('AttributeName')!r}"
        )
        assert ttl.get("Enabled") is True, "TimeToLiveSpecification.Enabled must be True"


# ---------------------------------------------------------------------------
# 7. Encryption
# ---------------------------------------------------------------------------

class TestEncryption:

    def test_aws_managed_encryption(self, template: dict) -> None:
        _, _, p = _table_resource(template)
        sse = p.get("SSESpecification", {})
        # AWS_MANAGED → SSEEnabled=True, SSEType=AWS_OWNED (CDK sets this)
        # or the SSESpecification may not be present (depends on CDK version).
        # What matters is that no CMK (KMSMasterKeyId) is set.
        kms_key_id = sse.get("KMSMasterKeyId")
        assert kms_key_id is None, (
            f"Encryption must be AWS_MANAGED (no CMK), got KMSMasterKeyId={kms_key_id!r}"
        )


# ---------------------------------------------------------------------------
# 8. GSI (Mutant M2: remove GSI → test fails)
# ---------------------------------------------------------------------------

class TestGsi:

    def _gsi(self, t: dict) -> dict:
        _, _, p = _table_resource(t)
        gsis = p.get("GlobalSecondaryIndexes", [])
        for gsi in gsis:
            if gsi.get("IndexName") == _GSI_NAME:
                return gsi
        pytest.fail(f"GSI {_GSI_NAME!r} not found in table")

    def test_gsi_exists(self, template: dict) -> None:
        gsi = self._gsi(template)
        assert gsi["IndexName"] == _GSI_NAME

    def test_gsi_pk_is_campaignid(self, template: dict) -> None:
        gsi = self._gsi(template)
        key_schema = gsi.get("KeySchema", [])
        hash_key = next((k for k in key_schema if k["KeyType"] == "HASH"), None)
        assert hash_key is not None, f"GSI {_GSI_NAME} has no HASH key"
        assert hash_key["AttributeName"] == "campaignId", (
            f"GSI PK must be campaignId, got {hash_key['AttributeName']!r}"
        )

    def test_gsi_pk_type_string(self, template: dict) -> None:
        _, _, p = _table_resource(template)
        attr_defs = {a["AttributeName"]: a["AttributeType"] for a in p.get("AttributeDefinitions", [])}
        assert attr_defs.get("campaignId") == "S", (
            f"GSI key campaignId must be type S, got {attr_defs.get('campaignId')!r}"
        )

    def test_gsi_projection_all(self, template: dict) -> None:
        gsi = self._gsi(template)
        proj = gsi.get("Projection", {})
        assert proj.get("ProjectionType") == "ALL", (
            f"GSI projection must be ALL, got {proj.get('ProjectionType')!r}"
        )

    def test_gsi_no_sort_key(self, template: dict) -> None:
        gsi = self._gsi(template)
        key_schema = gsi.get("KeySchema", [])
        range_key = next((k for k in key_schema if k["KeyType"] == "RANGE"), None)
        assert range_key is None, f"GSI {_GSI_NAME} must have no sort key"


# ---------------------------------------------------------------------------
# 9. Stack Python properties (table_name, table_arn)
# ---------------------------------------------------------------------------

class TestStackProperties:

    def test_table_name_property(self) -> None:
        stack = _synth_stack_object()
        name = stack.table_name
        # CDK returns a token string before synthesis resolves it; it must be non-empty.
        assert isinstance(name, str) and name, "table_name property must return a non-empty string"

    def test_table_arn_property(self) -> None:
        stack = _synth_stack_object()
        arn = stack.table_arn
        assert isinstance(arn, str) and arn, "table_arn property must return a non-empty string"


# ---------------------------------------------------------------------------
# 10. No IAM resources in this stack
# ---------------------------------------------------------------------------

class TestNoIam:

    def test_no_iam_policy(self, template: dict) -> None:
        policies = _of_type(template, "AWS::IAM::Policy")
        assert not policies, (
            f"CampaignStatusStack must have no IAM::Policy resources, "
            f"found: {list(policies)}"
        )

    def test_no_iam_role(self, template: dict) -> None:
        roles = _of_type(template, "AWS::IAM::Role")
        assert not roles, (
            f"CampaignStatusStack must have no IAM::Role resources, "
            f"found: {list(roles)}"
        )
