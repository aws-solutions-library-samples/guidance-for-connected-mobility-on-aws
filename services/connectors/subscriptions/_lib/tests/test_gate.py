# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for _lib/gate.py — vehicle facts loading and entitlement evaluation.

All DDB calls use moto mock_aws with real tables (no MagicMock for DDB).

MUST coverage:
  1. load_vehicle_facts: fleet, sold_to, subject_key (registry owner beats fleet);
     VIN absent from vehicles table is absent from result;
     >100 VINs batch correctly.
  2. entitlements_for: one entry per resolved VIN; table-backed case for each of
     deliver / not_granted / ownership_changed / consent_revoked / no_consent;
     fleet grant covers fleet member; consent loaded for product's purpose only.

Mutants tried:
  M1. registry ignored in load_vehicle_facts → test_registry_owner_beats_fleet FAILS
  M2. load consents for every purpose → test_consent_loaded_for_product_purpose_only FAILS
"""
from __future__ import annotations

import os
import unittest.mock as mock
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from boto3.dynamodb.types import TypeSerializer
from moto import mock_aws

from _lib.entitlement import (
    REASON_CONSENT_REVOKED,
    REASON_NOT_GRANTED,
    REASON_NO_CONSENT,
    REASON_OWNERSHIP_CHANGED,
    ownership_fingerprint,
)
from _lib.gate import GateTables, entitlements_for, load_vehicle_facts

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

VEH_TABLE = "test-vehicles"
GRANTS_TABLE = "test-grants"
CONSENT_TABLE = "test-consent"

VIN1 = "MRDN0000001000001"
VIN2 = "MRDN0000001000002"
VID1 = "vid-0001"
VID2 = "vid-0002"

FLEET_ID = "demo-fleet-001"
FLEET_SUBJECT = f"fleet#{FLEET_ID}"
OWNER_ID = "DRV-MRDN-0001"
OWNER_SUBJECT = f"owner#{OWNER_ID}"
SOLD_TO = "CUST-004000DA"

PRODUCT = {
    "product_id": "charging-sessions-v1",
    "status": "active",
    "purpose": "energy_and_charging",
    "personal_data": True,
    "data_categories": ["charging_sessions"],
    "consent_requirement": "standard",
}

BEFORE = datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 11, 9, 12, 0, 0, tzinfo=timezone.utc)

_SER = TypeSerializer()


def _sub(**kw) -> dict:
    row = {
        "subscription_id": "sub-001",
        "product_id": PRODUCT["product_id"],
        "state": "active",
        "vehicle_scope": {VIN1, VIN2},
    }
    row.update(kw)
    return row


def _tables() -> GateTables:
    return GateTables(vehicles=VEH_TABLE, grants=GRANTS_TABLE, consent=CONSENT_TABLE)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _create_tables(client) -> None:
    """Create vehicles, grants, and consent tables."""
    client.create_table(
        TableName=VEH_TABLE,
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "vin", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[
            {
                "IndexName": "vin-index",
                "KeySchema": [{"AttributeName": "vin", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            }
        ],
    )
    client.create_table(
        TableName=GRANTS_TABLE,
        KeySchema=[
            {"AttributeName": "grant_key", "KeyType": "HASH"},
            {"AttributeName": "product_id", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "grant_key", "AttributeType": "S"},
            {"AttributeName": "product_id", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[
            {
                "IndexName": "product-index",
                "KeySchema": [
                    {"AttributeName": "product_id", "KeyType": "HASH"},
                    {"AttributeName": "grant_key", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
    )
    client.create_table(
        TableName=CONSENT_TABLE,
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "purpose", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[
            {
                "IndexName": "purpose-index",
                "KeySchema": [
                    {"AttributeName": "purpose", "KeyType": "HASH"},
                    {"AttributeName": "pk", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
    )


@pytest.fixture
def ddb():
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        _create_tables(client)
        yield client


# ---------------------------------------------------------------------------
# Table helpers
# ---------------------------------------------------------------------------

def _put_vehicle(client, vehicle_id: str, vin: str, fleet_id: str | None = None,
                 sold_to: str | None = None) -> None:
    item: dict = {"vehicleId": vehicle_id, "vin": vin}
    if fleet_id:
        item["fleetId"] = fleet_id
    if sold_to:
        item["sold_to"] = sold_to
    client.put_item(TableName=VEH_TABLE,
                    Item={k: _SER.serialize(v) for k, v in item.items()})


def _put_vin_grant(client, vin: str, product_id: str, owner_fp: str,
                   state: str = "granted", granted_at: datetime = BEFORE,
                   revoked_at: datetime | None = None) -> None:
    ts = granted_at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    item: dict = {
        "grant_key": f"vin#{vin}",
        "product_id": product_id,
        "state": state,
        "granted_at": ts,
        "owner_fingerprint": owner_fp,
        "target_type": "vin",
        "granted_by": "test",
        "updated_at": ts,
        "request_id": "req-test",
    }
    if revoked_at:
        item["revoked_at"] = revoked_at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        item["revoked_by"] = "test"
    client.put_item(TableName=GRANTS_TABLE,
                    Item={k: _SER.serialize(v) for k, v in item.items()})


def _put_fleet_grant(client, fleet_id: str, product_id: str,
                     covered_owners: dict[str, str] | None = None,
                     granted_at: datetime = BEFORE) -> None:
    """Write a fleet grant row with covered_owners (VIN → ownership_fingerprint).

    Uses covered_owners per decisions.md 2026-11-09 item 2; covered_sold_to is gone.
    """
    ts = granted_at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    item: dict = {
        "grant_key": f"fleet#{fleet_id}",
        "product_id": product_id,
        "state": "granted",
        "granted_at": ts,
        "covered_owners": covered_owners or {},
        "target_type": "fleet",
        "granted_by": "test",
        "updated_at": ts,
        "request_id": "req-test",
    }
    client.put_item(TableName=GRANTS_TABLE,
                    Item={k: _SER.serialize(v) for k, v in item.items()})


def _put_consent(client, subject_key: str, purpose: str, state: str = "granted",
                 explicit: bool = True, granted_at: datetime = BEFORE,
                 revoked_at: datetime | None = None) -> None:
    ts = granted_at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    item: dict = {
        "pk": f"subject#{subject_key}",
        "sk": f"purpose#{purpose}",
        "subject_key": subject_key,
        "subject_type": "owner" if subject_key.startswith("owner#") else "fleet_customer",
        "purpose": purpose,
        "state": state,
        "explicit": explicit,
        "notice_version": "v1.0",
        "channel": "companion_app",
        "granted_at": ts,
        "updated_at": ts,
    }
    if revoked_at:
        item["revoked_at"] = revoked_at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    client.put_item(TableName=CONSENT_TABLE,
                    Item={k: _SER.serialize(v) for k, v in item.items()})


def _put_registry(client, vin: str, owner_id: str) -> None:
    item = {"pk": f"vin#{vin}", "sk": "subject", "owner_id": owner_id}
    client.put_item(TableName=CONSENT_TABLE,
                    Item={k: _SER.serialize(v) for k, v in item.items()})


# ---------------------------------------------------------------------------
# MUST 1 — load_vehicle_facts
# ---------------------------------------------------------------------------

class TestLoadVehicleFacts:
    def test_loads_fleet_and_sold_to(self, ddb):
        _put_vehicle(ddb, VID1, VIN1, fleet_id=FLEET_ID, sold_to=SOLD_TO)
        facts = load_vehicle_facts(client=ddb, tables=_tables(), resolved={VIN1: VID1})
        assert VIN1 in facts
        v = facts[VIN1]
        assert v.vin == VIN1
        assert v.fleet_id == FLEET_ID
        assert v.sold_to == SOLD_TO
        # No registry → subject = fleet#FLEET_ID
        assert v.subject_key == FLEET_SUBJECT

    def test_registry_owner_beats_fleet(self, ddb):
        """Mutation M1: if registry is ignored subject_key == FLEET_SUBJECT, not OWNER_SUBJECT."""
        _put_vehicle(ddb, VID1, VIN1, fleet_id=FLEET_ID, sold_to=SOLD_TO)
        _put_registry(ddb, VIN1, OWNER_ID)
        facts = load_vehicle_facts(client=ddb, tables=_tables(), resolved={VIN1: VID1})
        assert facts[VIN1].subject_key == OWNER_SUBJECT   # M1 caught: must be owner#
        assert "fleet" not in facts[VIN1].subject_key

    def test_absent_vehicle_row_absent_from_result(self, ddb):
        """VID with no vehicle item → VIN not in result."""
        facts = load_vehicle_facts(client=ddb, tables=_tables(), resolved={VIN1: VID1})
        assert VIN1 not in facts

    def test_vehicle_without_fleet_or_sold_to(self, ddb):
        """Bare vehicle, no fleet, no registry → subject_key = None."""
        _put_vehicle(ddb, VID1, VIN1)
        facts = load_vehicle_facts(client=ddb, tables=_tables(), resolved={VIN1: VID1})
        assert facts[VIN1].fleet_id is None
        assert facts[VIN1].sold_to is None
        assert facts[VIN1].subject_key is None

    def test_batch_over_100_vins(self, ddb):
        """105 VINs trigger 2 BatchGet chunks (100 + 5); all 105 returned."""
        resolved = {}
        for i in range(105):
            vin = f"MRDN{i:013d}"
            vid = f"vid-{i:04d}"
            _put_vehicle(ddb, vid, vin)
            resolved[vin] = vid
        facts = load_vehicle_facts(client=ddb, tables=_tables(), resolved=resolved)
        assert len(facts) == 105

    def test_empty_resolved_returns_empty(self, ddb):
        facts = load_vehicle_facts(client=ddb, tables=_tables(), resolved={})
        assert facts == {}


# ---------------------------------------------------------------------------
# MUST 2 — entitlements_for
# ---------------------------------------------------------------------------

class TestEntitlementsFor:
    def test_delivers_when_all_conditions_met(self, ddb):
        _put_vehicle(ddb, VID1, VIN1, fleet_id=FLEET_ID, sold_to=SOLD_TO)
        fp = ownership_fingerprint(sold_to=SOLD_TO, subject_key=FLEET_SUBJECT)
        _put_vin_grant(ddb, VIN1, PRODUCT["product_id"], fp)
        _put_consent(ddb, FLEET_SUBJECT, PRODUCT["purpose"])

        result = entitlements_for(
            client=ddb, tables=_tables(), product=PRODUCT, subscription=_sub(),
            resolved={VIN1: VID1}, restrictions={}, now=NOW,
        )
        assert result[VIN1].decide(BEFORE).deliver is True

    def test_every_resolved_vin_gets_entry(self, ddb):
        """VINs with no vehicle row or no grant still appear in result."""
        _put_vehicle(ddb, VID1, VIN1, sold_to=SOLD_TO)  # vehicle but no grant
        # VIN2 has no vehicle at all
        result = entitlements_for(
            client=ddb, tables=_tables(), product=PRODUCT, subscription=_sub(),
            resolved={VIN1: VID1, VIN2: VID2}, restrictions={}, now=NOW,
        )
        assert VIN1 in result
        assert VIN2 in result

    def test_not_granted_when_no_grant_row(self, ddb):
        _put_vehicle(ddb, VID1, VIN1, fleet_id=FLEET_ID, sold_to=SOLD_TO)
        _put_consent(ddb, FLEET_SUBJECT, PRODUCT["purpose"])

        result = entitlements_for(
            client=ddb, tables=_tables(), product=PRODUCT, subscription=_sub(),
            resolved={VIN1: VID1}, restrictions={}, now=NOW,
        )
        assert result[VIN1].decide(BEFORE).reason == REASON_NOT_GRANTED

    def test_not_granted_when_vin_absent_from_vehicles(self, ddb):
        """VIN in resolved but no vehicle row → vehicle=None → not_granted."""
        result = entitlements_for(
            client=ddb, tables=_tables(), product=PRODUCT, subscription=_sub(),
            resolved={VIN1: VID1}, restrictions={}, now=NOW,
        )
        assert VIN1 in result  # every resolved VIN gets an entry
        assert result[VIN1].decide(BEFORE).reason == REASON_NOT_GRANTED

    def test_ownership_changed(self, ddb):
        """Grant fingerprint was for SOLD_TO; vehicle now shows CUST-OTHER."""
        _put_vehicle(ddb, VID1, VIN1, sold_to="CUST-OTHER")
        # Grant fingerprint used old sold_to
        fp = ownership_fingerprint(sold_to=SOLD_TO, subject_key=None)
        _put_vin_grant(ddb, VIN1, PRODUCT["product_id"], fp)
        # No registry, no fleet → subject_key = None → consent lookup gets None
        # ownership check fires before consent check

        result = entitlements_for(
            client=ddb, tables=_tables(), product=PRODUCT, subscription=_sub(),
            resolved={VIN1: VID1}, restrictions={}, now=NOW,
        )
        assert result[VIN1].decide(BEFORE).reason == REASON_OWNERSHIP_CHANGED

    def test_consent_revoked(self, ddb):
        _put_vehicle(ddb, VID1, VIN1, fleet_id=FLEET_ID, sold_to=SOLD_TO)
        fp = ownership_fingerprint(sold_to=SOLD_TO, subject_key=FLEET_SUBJECT)
        _put_vin_grant(ddb, VIN1, PRODUCT["product_id"], fp)
        revoked_at = BEFORE + timedelta(days=2)
        _put_consent(ddb, FLEET_SUBJECT, PRODUCT["purpose"], state="revoked",
                     revoked_at=revoked_at)

        result = entitlements_for(
            client=ddb, tables=_tables(), product=PRODUCT, subscription=_sub(),
            resolved={VIN1: VID1}, restrictions={}, now=NOW,
        )
        assert result[VIN1].decide(BEFORE).reason == REASON_CONSENT_REVOKED

    def test_no_consent(self, ddb):
        _put_vehicle(ddb, VID1, VIN1, fleet_id=FLEET_ID, sold_to=SOLD_TO)
        fp = ownership_fingerprint(sold_to=SOLD_TO, subject_key=FLEET_SUBJECT)
        _put_vin_grant(ddb, VIN1, PRODUCT["product_id"], fp)
        # No consent record at all

        result = entitlements_for(
            client=ddb, tables=_tables(), product=PRODUCT, subscription=_sub(),
            resolved={VIN1: VID1}, restrictions={}, now=NOW,
        )
        assert result[VIN1].decide(BEFORE).reason == REASON_NO_CONSENT

    def test_fleet_grant_covers_fleet_member(self, ddb):
        """Fleet grant (not VIN grant) → member VIN is covered."""
        _put_vehicle(ddb, VID1, VIN1, fleet_id=FLEET_ID, sold_to=SOLD_TO)
        fp = ownership_fingerprint(sold_to=SOLD_TO, subject_key=FLEET_SUBJECT)
        _put_fleet_grant(ddb, FLEET_ID, PRODUCT["product_id"],
                         covered_owners={VIN1: fp})
        _put_consent(ddb, FLEET_SUBJECT, PRODUCT["purpose"])

        result = entitlements_for(
            client=ddb, tables=_tables(), product=PRODUCT, subscription=_sub(),
            resolved={VIN1: VID1}, restrictions={}, now=NOW,
        )
        assert result[VIN1].decide(BEFORE).deliver is True

    def test_consent_loaded_for_product_purpose_only(self, ddb):
        """Mutation M2: load_consents must be called with product's purpose.

        If the mutation passes a wrong purpose (or all purposes), spy catches it.
        """
        _put_vehicle(ddb, VID1, VIN1, fleet_id=FLEET_ID, sold_to=SOLD_TO)
        from _lib import consent as _consent_mod

        with mock.patch(
            "_lib.gate._consent_mod.load_consents",
            wraps=_consent_mod.load_consents,
        ) as spy:
            entitlements_for(
                client=ddb, tables=_tables(), product=PRODUCT, subscription=_sub(),
                resolved={VIN1: VID1}, restrictions={}, now=NOW,
            )

        spy.assert_called_once()
        assert spy.call_args.kwargs["purpose"] == PRODUCT["purpose"]  # M2 caught
