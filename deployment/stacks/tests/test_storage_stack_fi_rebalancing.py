# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for the two new FI Rebalancing tables on cms-{stage}-storage.

Spec: `.kiro/specs/2026-10-06-fi-rebalancing-stage-e` § D2, decisions.md
2026-10-06 "GSI key for vehicle-moves: option (c)".

What this file pins
-------------------
Two DynamoDB tables added to storage_stack.py for task 2.1:

* ``cms-{stage}-storage-fleet-locations``
  PK fleetId (S), SK locationId (S).  Stream NEW_AND_OLD_IMAGES.  PITR.
  RemovalPolicy RETAIN.  No GSI.  Keyed by fleet so fleet-locations are
  fleet-scoped by construction.

* ``cms-{stage}-storage-vehicle-moves``
  PK fleetId (S), SK moveId (S).  Stream NEW_AND_OLD_IMAGES.  PITR.
  RemovalPolicy RETAIN.  **No GSI** — decisions.md 2026-10-06 option (c):
  a GSI cannot be built on a list-typed vins item.  The Vehicle page
  queries the move log with a FilterExpression on the fleetId partition.

Mutation targets (each must fail its own assertion, not a sibling's):
  1. Drop PITR on fleet-locations        → test_fleet_locations_has_pitr
  2. Drop PITR on vehicle-moves          → test_vehicle_moves_has_pitr
  3. RETAIN→DESTROY on fleet-locations   → test_fleet_locations_is_retained
  4. RETAIN→DESTROY on vehicle-moves     → test_vehicle_moves_is_retained
  5. Remove stream on fleet-locations    → test_fleet_locations_has_stream
  6. Remove stream on vehicle-moves      → test_vehicle_moves_has_stream
  7. Add any GSI to vehicle-moves        → test_vehicle_moves_has_no_gsi
  8. Drop encryption=AWS_MANAGED (either) → test_table_uses_aws_managed_kms_key

Assertions are against the synthesized CloudFormation template.  All
identifiers are synthetic (AWS-documentation account placeholder).

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_storage_stack_fi_rebalancing.py -v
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
_ACCOUNT = "123456789012"   # AWS-documentation placeholder — never a real account
_REGION = "us-west-2"
_STORAGE_STACK = f"cms-{_STAGE}-storage"

_FLEET_LOCATIONS_TABLE = f"{_STORAGE_STACK}-fleet-locations"
_VEHICLE_MOVES_TABLE = f"{_STORAGE_STACK}-vehicle-moves"


# ---------------------------------------------------------------------------
# Synth helpers
# ---------------------------------------------------------------------------

def _synth_storage() -> dict:
    from aws_cdk import App, Environment
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    saved = {}
    overrides = {"DEPLOYMENT_STAGE": _STAGE, "AWS_REGION": _REGION}
    for k, v in overrides.items():
        saved[k] = os.environ.get(k)
        os.environ[k] = v
    try:
        app = App()
        StorageStack(
            app,
            _STORAGE_STACK,
            env=Environment(account=_ACCOUNT, region=_REGION),
        )
        return json.loads(json.dumps(app.synth().get_stack_by_name(_STORAGE_STACK).template))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _ddb_tables(template: dict) -> dict[str, dict]:
    """Map TableName → CloudFormation resource properties for all DynamoDB tables."""
    result: dict[str, dict] = {}
    for resource in template["Resources"].values():
        if resource.get("Type") != "AWS::DynamoDB::Table":
            continue
        props = resource["Properties"]
        name = props.get("TableName", "")
        if isinstance(name, str):
            result[name] = resource
    return result


@pytest.fixture(scope="module")
def template() -> dict:
    return _synth_storage()


@pytest.fixture(scope="module")
def tables(template) -> dict[str, dict]:
    return _ddb_tables(template)


def _require_table(tables: dict[str, dict], table_name: str) -> dict:
    """Return the CFN resource for *table_name*, failing with a useful message."""
    resource = tables.get(table_name)
    assert resource is not None, (
        f"Table {table_name!r} was not found in the synthesized storage stack. "
        f"Tables present: {sorted(tables)}"
    )
    return resource


# ---------------------------------------------------------------------------
# Presence and key shape
# ---------------------------------------------------------------------------

class TestTablePresence:
    def test_fleet_locations_table_exists(self, tables) -> None:
        """cms-{stage}-storage-fleet-locations must be synthesized.

        Mutation: remove the fleet_locations table from storage_stack.py →
        this test fails before any property assertion reaches it.
        """
        _require_table(tables, _FLEET_LOCATIONS_TABLE)

    def test_vehicle_moves_table_exists(self, tables) -> None:
        """cms-{stage}-storage-vehicle-moves must be synthesized."""
        _require_table(tables, _VEHICLE_MOVES_TABLE)

    def test_fleet_locations_key_schema(self, tables) -> None:
        """PK fleetId (S), SK locationId (S) — spec D2."""
        resource = _require_table(tables, _FLEET_LOCATIONS_TABLE)
        props = resource["Properties"]
        schema = {k["AttributeName"]: k["KeyType"] for k in props["KeySchema"]}
        assert schema == {"fleetId": "HASH", "locationId": "RANGE"}, (
            f"fleet-locations key schema is {schema!r}; "
            "expected fleetId (HASH) and locationId (RANGE)"
        )
        attr_types = {a["AttributeName"]: a["AttributeType"] for a in props["AttributeDefinitions"]}
        assert attr_types.get("fleetId") == "S", "fleetId must be type S"
        assert attr_types.get("locationId") == "S", "locationId must be type S"

    def test_vehicle_moves_key_schema(self, tables) -> None:
        """PK fleetId (S), SK moveId (S) — spec D2."""
        resource = _require_table(tables, _VEHICLE_MOVES_TABLE)
        props = resource["Properties"]
        schema = {k["AttributeName"]: k["KeyType"] for k in props["KeySchema"]}
        assert schema == {"fleetId": "HASH", "moveId": "RANGE"}, (
            f"vehicle-moves key schema is {schema!r}; "
            "expected fleetId (HASH) and moveId (RANGE)"
        )
        attr_types = {a["AttributeName"]: a["AttributeType"] for a in props["AttributeDefinitions"]}
        assert attr_types.get("fleetId") == "S", "fleetId must be type S"
        assert attr_types.get("moveId") == "S", "moveId must be type S"


# ---------------------------------------------------------------------------
# Stream
# ---------------------------------------------------------------------------

class TestTableStream:
    def test_fleet_locations_has_stream(self, tables) -> None:
        """NEW_AND_OLD_IMAGES stream on fleet-locations (spec D2).

        Mutation: remove the stream kwarg → StreamSpecification absent →
        this test fails.
        """
        resource = _require_table(tables, _FLEET_LOCATIONS_TABLE)
        stream = resource["Properties"].get("StreamSpecification", {})
        assert stream.get("StreamViewType") == "NEW_AND_OLD_IMAGES", (
            f"fleet-locations StreamViewType is {stream.get('StreamViewType')!r}; "
            "expected NEW_AND_OLD_IMAGES (ADP cms_ingest reads this stream)"
        )

    def test_vehicle_moves_has_stream(self, tables) -> None:
        """NEW_AND_OLD_IMAGES stream on vehicle-moves (spec D2).

        Mutation: remove the stream kwarg → StreamSpecification absent →
        this test fails.
        """
        resource = _require_table(tables, _VEHICLE_MOVES_TABLE)
        stream = resource["Properties"].get("StreamSpecification", {})
        assert stream.get("StreamViewType") == "NEW_AND_OLD_IMAGES", (
            f"vehicle-moves StreamViewType is {stream.get('StreamViewType')!r}; "
            "expected NEW_AND_OLD_IMAGES"
        )


# ---------------------------------------------------------------------------
# PITR
# ---------------------------------------------------------------------------

class TestTablePitr:
    def test_fleet_locations_has_pitr(self, tables) -> None:
        """PITR enabled on fleet-locations (spec D2).

        Mutation: set point_in_time_recovery_enabled=False (or omit) →
        PointInTimeRecoveryEnabled becomes False/absent → this test fails.
        """
        resource = _require_table(tables, _FLEET_LOCATIONS_TABLE)
        pitr = resource["Properties"].get("PointInTimeRecoverySpecification", {})
        assert pitr.get("PointInTimeRecoveryEnabled") is True, (
            f"fleet-locations PointInTimeRecoveryEnabled is "
            f"{pitr.get('PointInTimeRecoveryEnabled')!r}; expected True"
        )

    def test_vehicle_moves_has_pitr(self, tables) -> None:
        """PITR enabled on vehicle-moves (spec D2).

        Mutation: set point_in_time_recovery_enabled=False (or omit) →
        PointInTimeRecoveryEnabled becomes False/absent → this test fails.
        """
        resource = _require_table(tables, _VEHICLE_MOVES_TABLE)
        pitr = resource["Properties"].get("PointInTimeRecoverySpecification", {})
        assert pitr.get("PointInTimeRecoveryEnabled") is True, (
            f"vehicle-moves PointInTimeRecoveryEnabled is "
            f"{pitr.get('PointInTimeRecoveryEnabled')!r}; expected True"
        )


# ---------------------------------------------------------------------------
# Encryption (TableEncryption.AWS_MANAGED) — security review G2 cycle 1 W1
# ---------------------------------------------------------------------------

class TestTableEncryption:
    """Both tables use the AWS-managed KMS key, like the other storage tables.

    Mutation: drop ``encryption=dynamodb.TableEncryption.AWS_MANAGED`` (DynamoDB
    falls back to an AWS-owned key and CloudFormation emits no
    ``SSESpecification``) → the matching test fails on ``SSEEnabled``.
    """

    @pytest.mark.parametrize("table_name", [_FLEET_LOCATIONS_TABLE, _VEHICLE_MOVES_TABLE])
    def test_table_uses_aws_managed_kms_key(self, tables, table_name) -> None:
        resource = _require_table(tables, table_name)
        sse = resource["Properties"].get("SSESpecification", {})
        assert sse.get("SSEEnabled") is True, (
            f"{table_name} SSESpecification is {sse!r}; expected SSEEnabled True "
            "(TableEncryption.AWS_MANAGED)"
        )
        assert sse.get("SSEType", "KMS") == "KMS", f"{table_name} SSEType is {sse.get('SSEType')!r}"
        assert "KMSMasterKeyId" not in sse, (
            f"{table_name} names a KMS key ({sse.get('KMSMasterKeyId')!r}); the spec uses the "
            "AWS-managed key, so a customer key here is an unreviewed change"
        )


# ---------------------------------------------------------------------------
# Retention (RemovalPolicy.RETAIN)
# ---------------------------------------------------------------------------

class TestTableRetention:
    def test_fleet_locations_is_retained(self, tables) -> None:
        """DeletionPolicy=Retain on fleet-locations (spec D2).

        Mutation: change RemovalPolicy to DESTROY →
        DeletionPolicy becomes 'Delete' → this test fails.
        """
        resource = _require_table(tables, _FLEET_LOCATIONS_TABLE)
        assert resource.get("DeletionPolicy") == "Retain", (
            f"fleet-locations DeletionPolicy is {resource.get('DeletionPolicy')!r}; "
            "expected 'Retain' (globally-namespaced table; BucketRetainAspect pattern)"
        )
        assert resource.get("UpdateReplacePolicy") == "Retain", (
            f"fleet-locations UpdateReplacePolicy is {resource.get('UpdateReplacePolicy')!r}; "
            "expected 'Retain'"
        )

    def test_vehicle_moves_is_retained(self, tables) -> None:
        """DeletionPolicy=Retain on vehicle-moves (spec D2).

        Mutation: change RemovalPolicy to DESTROY →
        DeletionPolicy becomes 'Delete' → this test fails.
        """
        resource = _require_table(tables, _VEHICLE_MOVES_TABLE)
        assert resource.get("DeletionPolicy") == "Retain", (
            f"vehicle-moves DeletionPolicy is {resource.get('DeletionPolicy')!r}; "
            "expected 'Retain'"
        )
        assert resource.get("UpdateReplacePolicy") == "Retain", (
            f"vehicle-moves UpdateReplacePolicy is {resource.get('UpdateReplacePolicy')!r}; "
            "expected 'Retain'"
        )


# ---------------------------------------------------------------------------
# No GSI on vehicle-moves  (decisions.md 2026-10-06 option (c))
# ---------------------------------------------------------------------------

class TestVehicleMovesNoGsi:
    def test_vehicle_moves_has_no_gsi(self, tables) -> None:
        """vehicle-moves has NO global secondary index — decisions.md 2026-10-06.

        DynamoDB cannot index a list-typed attribute (vins is type L).
        The per-vehicle query is a FilterExpression on the fleetId partition.

        Mutation: add any GSI to the vehicle-moves table → either
        GlobalSecondaryIndexes appears in the template with one entry, OR an
        AttributeDefinition for a non-key attribute is added → this test
        fails.
        """
        resource = _require_table(tables, _VEHICLE_MOVES_TABLE)
        gsis = resource["Properties"].get("GlobalSecondaryIndexes", [])
        assert gsis == [], (
            f"vehicle-moves has GlobalSecondaryIndexes={gsis!r}; expected none. "
            "decisions.md 2026-10-06 option (c): no per-vehicle index. "
            "A GSI on list-typed vins is not possible in DynamoDB."
        )
        # AttributeDefinitions should contain exactly the two key attributes.
        attrs = {a["AttributeName"] for a in resource["Properties"]["AttributeDefinitions"]}
        assert attrs == {"fleetId", "moveId"}, (
            f"vehicle-moves AttributeDefinitions name {sorted(attrs)!r}; "
            "expected only the key attributes {{fleetId, moveId}}. "
            "An extra attribute definition signals a GSI was added."
        )

    def test_fleet_locations_may_have_no_gsi(self, tables) -> None:
        """fleet-locations also has no GSI (spec D2 does not prescribe one).

        Presence-only assertion: if a GSI is intentionally added later it
        must update this test explicitly, so the change is reviewed.
        """
        resource = _require_table(tables, _FLEET_LOCATIONS_TABLE)
        gsis = resource["Properties"].get("GlobalSecondaryIndexes", [])
        assert gsis == [], (
            f"fleet-locations has unexpected GlobalSecondaryIndexes={gsis!r}. "
            "spec D2 does not prescribe a GSI. Update this test if one is "
            "intentionally added (requires spec review)."
        )
