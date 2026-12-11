# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for _lib/grants.py.

All DDB tests use moto mock_aws with a real table + GSI (no MagicMock for DDB).

MUST coverage (Fix Group 1):
  F2-1. revoke(vins=…): active VIN grant → revoked; no row / expired → exclusion row
        (state=revoked, no owner_fingerprint, target_type=vin); already-revoked → unchanged.
        planned counts both kinds. Fleet revoke unchanged.
  F2-2. Fleet grant takes fleet_members: Mapping[str, VehicleFacts] and writes
        covered_owners (VIN → fingerprint); no covered_sold_to anywhere.
  F2-3. grant()/revoke() raise ValueError unless exactly one of vins/fleet_id is given;
        fleet grant without fleet_members raises.
  F2-4. Every audit item carries before and after: lists of {target, state} (state "none"
        for missing row), same order as targets.
  F2-5. Partial multi-chunk failure: GrantConflict.written == count already committed.

Pre-existing MUST coverage (unchanged):
  1. VIN grant writes owner_fingerprint; fleet grant writes covered_owners.
  2. Active grant is unchanged; revoked/expired rows are re-granted (granted_at reset).
  3. Revoke changes only active grants; sets revoked_at/revoked_by.
  4. Every change writes an audit item naming targets; >99 targets chunk into multiple txns.
  5. expected_count mismatch raises CountMismatch(planned) and writes nothing; dry_run writes nothing.
  6. Concurrent change between plan and write raises GrantConflict.
  7. load_grants returns aware datetimes, loops UnprocessedKeys; list_grants pages by cursor.
  8. grants_table_name() raises when DATA_GRANTS_TABLE_NAME is unset.
"""
from __future__ import annotations

import os
import unittest.mock as mock
from datetime import datetime, timezone, timedelta

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from _lib.entitlement import VehicleFacts, ownership_fingerprint
from _lib.grants import (
    CountMismatch,
    GrantConflict,
    GrantResult,
    grant,
    grants_table_name,
    list_grants,
    load_grants,
    revoke,
    row_to_grant,
)

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

TABLE = "test-grants"
PRODUCT = "charging-sessions-v1"
VIN1 = "MRDN0000001000003"
VIN2 = "MRDN0000001000004"
SOLD_TO = "CUST-004000DA"
FLEET = "demo-lastmile-delivery"
ACTOR = "admin@example.com"
REQ = "req-001"
NOW = datetime(2026, 11, 9, 12, 0, 0, tzinfo=timezone.utc)
NOW_TS = "2026-11-09T12:00:00.000Z"


def _v(vin: str = VIN1, sold_to: str = SOLD_TO, fleet_id: str | None = None) -> VehicleFacts:
    return VehicleFacts(
        vin=vin, sold_to=sold_to, fleet_id=fleet_id,
        subject_key=f"owner#{vin}",
    )


def _gk(**extra) -> dict:
    """Base kwargs for grant/revoke calls.  Callers may override any key."""
    base = {"table_name": TABLE, "product_id": PRODUCT, "actor": ACTOR, "now": NOW, "request_id": REQ}
    base.update(extra)
    return base


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def ddb():
    """Moto-mocked DDB client with the grants table + product-index GSI."""
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(
            TableName=TABLE,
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
        yield client


def _get_item(ddb, grant_key: str) -> dict | None:
    resp = ddb.get_item(
        TableName=TABLE,
        Key={"grant_key": {"S": grant_key}, "product_id": {"S": PRODUCT}},
    )
    item = resp.get("Item")
    if item is None:
        return None
    return {k: list(v.values())[0] for k, v in item.items()}


def _audit_items(ddb) -> list[dict]:
    """Scan for all audit# items in the table."""
    resp = ddb.scan(
        TableName=TABLE,
        FilterExpression="begins_with(grant_key, :a)",
        ExpressionAttributeValues={":a": {"S": "audit#"}},
    )
    return resp.get("Items", [])


def _deser_audit(raw: dict) -> dict:
    from boto3.dynamodb.types import TypeDeserializer
    return {k: TypeDeserializer().deserialize(v) for k, v in raw.items()}


# ---------------------------------------------------------------------------
# MUST 1 (pre-existing) — writes correct fields for VIN and fleet grants
# ---------------------------------------------------------------------------

class TestGrantWrites:
    def test_vin_grant_writes_one_row_per_vin_with_fingerprint(self, ddb):
        result = grant(client=ddb, **_gk(vins=[_v(VIN1), _v(VIN2)]))
        assert result.planned == 2
        assert result.written == 2
        assert result.unchanged == 0

        for vin in (VIN1, VIN2):
            row = _get_item(ddb, f"vin#{vin}")
            assert row is not None, f"missing row for vin#{vin}"
            assert row["state"] == "granted"
            assert row["target_type"] == "vin"
            assert "owner_fingerprint" in row
            expected_fp = ownership_fingerprint(sold_to=SOLD_TO, subject_key=f"owner#{vin}")
            assert row["owner_fingerprint"] == expected_fp

    def test_fleet_grant_writes_covered_owners_with_fingerprints(self, ddb):
        """F2-2: fleet grant stores covered_owners (VIN → fingerprint), not covered_sold_to."""
        members = {VIN1: _v(VIN1), VIN2: _v(VIN2)}
        result = grant(client=ddb, **_gk(fleet_id=FLEET, fleet_members=members))
        assert result.planned == 1
        assert result.written == 1

        resp = ddb.get_item(
            TableName=TABLE,
            Key={"grant_key": {"S": f"fleet#{FLEET}"}, "product_id": {"S": PRODUCT}},
        )
        from boto3.dynamodb.types import TypeDeserializer
        full = {k: TypeDeserializer().deserialize(v) for k, v in resp["Item"].items()}

        # No covered_sold_to anywhere (F2-2 mutant: fleet map stores sold_to only)
        assert "covered_sold_to" not in full, "covered_sold_to must not exist in fleet grant"
        assert "covered_owners" in full

        expected_fp1 = ownership_fingerprint(sold_to=SOLD_TO, subject_key=f"owner#{VIN1}")
        expected_fp2 = ownership_fingerprint(sold_to=SOLD_TO, subject_key=f"owner#{VIN2}")
        assert full["covered_owners"][VIN1] == expected_fp1
        assert full["covered_owners"][VIN2] == expected_fp2
        assert full["state"] == "granted"
        assert full["target_type"] == "fleet"


# ---------------------------------------------------------------------------
# MUST 2 (pre-existing) — active grant is unchanged; revoked/expired are re-granted
# ---------------------------------------------------------------------------

class TestGrantIdempotency:
    def test_active_grant_is_unchanged(self, ddb):
        grant(client=ddb, **_gk(vins=[_v()]))
        result = grant(client=ddb, **_gk(vins=[_v()]))
        assert result.planned == 0
        assert result.written == 0
        assert result.unchanged == 1

    def test_revoked_row_is_regranted_with_reset_granted_at(self, ddb):
        later = NOW + timedelta(hours=1)
        later_ts = later.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        grant(client=ddb, **_gk(vins=[_v()]))
        revoke(client=ddb, **_gk(vins=[VIN1]))
        result = grant(client=ddb, **_gk(vins=[_v()], now=later, request_id="req-002"))
        assert result.written == 1

        row = _get_item(ddb, f"vin#{VIN1}")
        assert row["state"] == "granted"
        assert row["granted_at"] == later_ts
        assert "revoked_at" not in row
        assert "revoked_by" not in row

    def test_expired_row_is_regranted(self, ddb):
        past_exp = NOW - timedelta(days=1)
        grant(client=ddb, **_gk(vins=[_v()], expires_at=past_exp))
        result = grant(client=ddb, **_gk(vins=[_v()], request_id="req-002"))
        assert result.planned == 1
        assert result.written == 1


# ---------------------------------------------------------------------------
# MUST 3 (pre-existing) — revoke changes only active grants; sets revoked_at/revoked_by
# ---------------------------------------------------------------------------

class TestRevoke:
    def test_revoke_active_grant_sets_fields(self, ddb):
        grant(client=ddb, **_gk(vins=[_v()]))
        result = revoke(client=ddb, **_gk(vins=[VIN1]))
        assert result.planned == 1
        assert result.written == 1

        row = _get_item(ddb, f"vin#{VIN1}")
        assert row["state"] == "revoked"
        assert row["revoked_at"] == NOW_TS
        assert row["revoked_by"] == ACTOR

    def test_revoke_already_revoked_is_unchanged(self, ddb):
        grant(client=ddb, **_gk(vins=[_v()]))
        revoke(client=ddb, **_gk(vins=[VIN1]))
        result = revoke(client=ddb, **_gk(vins=[VIN1], request_id="req-002"))
        assert result.planned == 0
        assert result.written == 0
        assert result.unchanged == 1

    def test_revoke_missing_row_creates_exclusion_row(self, ddb):
        """F2-1: no row → exclusion row (state=revoked, no fingerprint). planned counts it."""
        result = revoke(client=ddb, **_gk(vins=[VIN1]))
        assert result.planned == 1
        assert result.written == 1
        assert result.unchanged == 0

        row = _get_item(ddb, f"vin#{VIN1}")
        assert row is not None
        assert row["state"] == "revoked"
        assert row["revoked_at"] == NOW_TS
        assert row["revoked_by"] == ACTOR
        assert "owner_fingerprint" not in row
        assert row["target_type"] == "vin"

    def test_revoke_expired_row_creates_exclusion_row(self, ddb):
        """F2-1: expired row → exclusion row. planned counts it."""
        past_exp = NOW - timedelta(days=1)
        grant(client=ddb, **_gk(vins=[_v()], expires_at=past_exp))
        result = revoke(client=ddb, **_gk(vins=[VIN1], request_id="req-002"))
        assert result.planned == 1
        assert result.written == 1

        row = _get_item(ddb, f"vin#{VIN1}")
        assert row["state"] == "revoked"
        # Exclusion row: no owner_fingerprint
        assert "owner_fingerprint" not in row

    def test_revoke_planned_counts_both_active_and_exclusion(self, ddb):
        """F2-1: VIN1 active grant revoked; VIN2 no row → exclusion. planned==2."""
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        result = revoke(client=ddb, **_gk(vins=[VIN1, VIN2]))
        assert result.planned == 2
        assert result.written == 2
        assert result.unchanged == 0

        r1 = _get_item(ddb, f"vin#{VIN1}")
        r2 = _get_item(ddb, f"vin#{VIN2}")
        assert r1["state"] == "revoked"
        assert r2["state"] == "revoked"
        # VIN1 came from an active grant → preserves owner_fingerprint
        assert "owner_fingerprint" in r1
        # VIN2 came from no row → exclusion, no owner_fingerprint
        assert "owner_fingerprint" not in r2

    def test_revoke_exclusion_row_then_regrant_succeeds(self, ddb):
        """Exclusion row can be cleared by granting again."""
        revoke(client=ddb, **_gk(vins=[VIN1]))          # creates exclusion
        result = grant(client=ddb, **_gk(vins=[_v()], request_id="req-002"))
        assert result.written == 1
        row = _get_item(ddb, f"vin#{VIN1}")
        assert row["state"] == "granted"

    def test_fleet_revoke_unchanged(self, ddb):
        """Fleet revoke behavior is unchanged: missing/already-revoked → unchanged."""
        result = revoke(client=ddb, **_gk(fleet_id=FLEET))
        assert result.planned == 0
        assert result.unchanged == 1


# ---------------------------------------------------------------------------
# F2-3 — ValueError on invalid vins/fleet_id combinations
# ---------------------------------------------------------------------------

class TestInputValidation:
    def test_grant_both_vins_and_fleet_raises(self, ddb):
        """F2-3 mutant: both targets accepted → ValueError must fire."""
        with pytest.raises(ValueError, match="Exactly one"):
            grant(client=ddb, **_gk(vins=[_v()], fleet_id=FLEET, fleet_members={VIN1: _v()}))

    def test_grant_neither_vins_nor_fleet_raises(self, ddb):
        with pytest.raises(ValueError, match="Exactly one"):
            grant(client=ddb, **_gk())  # no vins=, no fleet_id=

    def test_fleet_grant_without_fleet_members_raises(self, ddb):
        with pytest.raises(ValueError, match="fleet_members"):
            grant(client=ddb, **_gk(fleet_id=FLEET))  # fleet_members defaults to None

    def test_revoke_both_vins_and_fleet_raises(self, ddb):
        with pytest.raises(ValueError, match="Exactly one"):
            revoke(client=ddb, **_gk(vins=[VIN1], fleet_id=FLEET))

    def test_revoke_neither_vins_nor_fleet_raises(self, ddb):
        with pytest.raises(ValueError, match="Exactly one"):
            revoke(client=ddb, **_gk())  # no vins=, no fleet_id=


# ---------------------------------------------------------------------------
# MUST 4 (pre-existing) — every change writes an audit item; >99 targets → 2 chunks
# ---------------------------------------------------------------------------

def _make_vins(n: int) -> list[VehicleFacts]:
    return [_v(vin=f"MRDN{i:013d}", sold_to=SOLD_TO) for i in range(n)]


class TestAuditItem:
    def test_grant_writes_audit_item_with_targets(self, ddb):
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        audits = _audit_items(ddb)
        assert len(audits) == 1
        a = _deser_audit(audits[0])
        assert a["action"] == "grant"
        assert f"vin#{VIN1}" in a["targets"]
        assert a["count"] == 1

    def test_revoke_writes_audit_item_with_targets(self, ddb):
        grant(client=ddb, **_gk(vins=[_v(VIN1)], request_id="req-grant"))
        revoke(client=ddb, **_gk(vins=[VIN1], request_id="req-revoke"))
        audits = _audit_items(ddb)
        assert len(audits) == 2  # one for grant, one for revoke
        deserialized = [_deser_audit(a) for a in audits]
        revoke_audits = [a for a in deserialized if a.get("action") == "revoke"]
        assert len(revoke_audits) == 1
        assert f"vin#{VIN1}" in revoke_audits[0]["targets"]

    def test_150_vins_produce_2_transactions_and_2_audit_items(self, ddb):
        vins_150 = _make_vins(150)
        result = grant(client=ddb, **_gk(vins=vins_150))
        assert result.written == 150
        audits = _audit_items(ddb)
        assert len(audits) == 2, f"expected 2 audit items, got {len(audits)}"
        all_covered: list[str] = []
        for a in audits:
            item = _deser_audit(a)
            all_covered.extend(item["targets"])
        assert len(all_covered) == 150


# ---------------------------------------------------------------------------
# F2-4 — audit items carry before and after (decisions.md item 8)
# ---------------------------------------------------------------------------

class TestAuditBeforeAfter:
    def test_grant_new_row_audit_before_none_after_granted(self, ddb):
        """F2-4 mutant: audit without before → assert fails."""
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        audits = _audit_items(ddb)
        a = _deser_audit(audits[0])
        assert "before" in a, "audit item must carry 'before'"
        assert "after" in a, "audit item must carry 'after'"
        assert a["before"] == [{"target": f"vin#{VIN1}", "state": "none"}]
        assert a["after"] == [{"target": f"vin#{VIN1}", "state": "granted"}]

    def test_grant_existing_revoked_row_before_revoked(self, ddb):
        """Re-grant: before.state == revoked (the state before the re-grant)."""
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        revoke(client=ddb, **_gk(vins=[VIN1], request_id="req-rev"))
        grant(client=ddb, **_gk(vins=[_v(VIN1)], request_id="req-regrant"))
        audits = [_deser_audit(a) for a in _audit_items(ddb)]
        regrant = [a for a in audits if a["action"] == "grant" and a["request_id"] == "req-regrant"]
        assert len(regrant) == 1
        assert regrant[0]["before"] == [{"target": f"vin#{VIN1}", "state": "revoked"}]
        assert regrant[0]["after"] == [{"target": f"vin#{VIN1}", "state": "granted"}]

    def test_revoke_active_grant_before_granted_after_revoked(self, ddb):
        grant(client=ddb, **_gk(vins=[_v(VIN1)], request_id="req-grant"))
        revoke(client=ddb, **_gk(vins=[VIN1], request_id="req-revoke"))
        audits = [_deser_audit(a) for a in _audit_items(ddb)]
        rev = [a for a in audits if a["action"] == "revoke"]
        assert len(rev) == 1
        assert rev[0]["before"] == [{"target": f"vin#{VIN1}", "state": "granted"}]
        assert rev[0]["after"] == [{"target": f"vin#{VIN1}", "state": "revoked"}]

    def test_revoke_exclusion_row_before_none_after_revoked(self, ddb):
        """Exclusion row (no prior grant): before.state == 'none'."""
        revoke(client=ddb, **_gk(vins=[VIN1]))
        audits = _audit_items(ddb)
        a = _deser_audit(audits[0])
        assert a["before"] == [{"target": f"vin#{VIN1}", "state": "none"}]
        assert a["after"] == [{"target": f"vin#{VIN1}", "state": "revoked"}]

    def test_audit_before_after_same_order_as_targets(self, ddb):
        """before/after lists are in the same order as targets."""
        grant(client=ddb, **_gk(vins=[_v(VIN1), _v(VIN2)]))
        audits = _audit_items(ddb)
        a = _deser_audit(audits[0])
        assert len(a["before"]) == 2
        assert len(a["after"]) == 2
        for i, entry in enumerate(a["before"]):
            assert entry["target"] == a["targets"][i]
        for i, entry in enumerate(a["after"]):
            assert entry["target"] == a["targets"][i]

    def test_fleet_grant_audit_has_before_after(self, ddb):
        members = {VIN1: _v(VIN1)}
        grant(client=ddb, **_gk(fleet_id=FLEET, fleet_members=members))
        audits = _audit_items(ddb)
        a = _deser_audit(audits[0])
        assert a["before"] == [{"target": f"fleet#{FLEET}", "state": "none"}]
        assert a["after"] == [{"target": f"fleet#{FLEET}", "state": "granted"}]


# ---------------------------------------------------------------------------
# F2-5 — GrantConflict.written carries already-committed count
# ---------------------------------------------------------------------------

class TestGrantConflictWritten:
    def test_conflict_on_chunk2_carries_written_count(self, ddb):
        """150 VINs → chunk 1 (99) commits; conflict on chunk 2 → written == 99."""
        vins_150 = _make_vins(150)
        original_txn = ddb.transact_write_items
        call_n = {"n": 0}

        def _inject(**kwargs):
            call_n["n"] += 1
            if call_n["n"] == 2:
                raise ClientError(
                    {"Error": {"Code": "TransactionCanceledException", "Message": "sim"}},
                    "TransactWriteItems",
                )
            return original_txn(**kwargs)

        with mock.patch.object(ddb, "transact_write_items", side_effect=_inject):
            with pytest.raises(GrantConflict) as exc_info:
                grant(client=ddb, **_gk(vins=vins_150))

        assert exc_info.value.written == 99, (
            f"GrantConflict.written should be 99 (first chunk committed), got {exc_info.value.written}"
        )

    def test_conflict_on_chunk1_carries_zero_written(self, ddb):
        """Conflict on the first chunk → written == 0 (nothing committed yet)."""
        vins_150 = _make_vins(150)
        original_txn = ddb.transact_write_items
        call_n = {"n": 0}

        def _inject(**kwargs):
            call_n["n"] += 1
            if call_n["n"] == 1:
                raise ClientError(
                    {"Error": {"Code": "TransactionCanceledException", "Message": "sim"}},
                    "TransactWriteItems",
                )
            return original_txn(**kwargs)

        with mock.patch.object(ddb, "transact_write_items", side_effect=_inject):
            with pytest.raises(GrantConflict) as exc_info:
                grant(client=ddb, **_gk(vins=vins_150))

        assert exc_info.value.written == 0


# ---------------------------------------------------------------------------
# MUST 5 (pre-existing) — expected_count mismatch raises CountMismatch; dry_run writes nothing
# ---------------------------------------------------------------------------

class TestExpectedCountAndDryRun:
    def test_expected_count_mismatch_raises_and_writes_nothing(self, ddb):
        with pytest.raises(CountMismatch) as exc_info:
            grant(client=ddb, **_gk(vins=[_v(VIN1), _v(VIN2)], expected_count=5))
        assert exc_info.value.planned == 2
        # Nothing should be in the table
        assert _get_item(ddb, f"vin#{VIN1}") is None
        assert _get_item(ddb, f"vin#{VIN2}") is None

    def test_expected_count_match_succeeds(self, ddb):
        result = grant(client=ddb, **_gk(vins=[_v(VIN1), _v(VIN2)], expected_count=2))
        assert result.written == 2

    def test_dry_run_returns_plan_without_writing(self, ddb):
        result = grant(client=ddb, **_gk(vins=[_v(VIN1)], dry_run=True))
        assert result.planned == 1
        assert result.written == 0
        assert _get_item(ddb, f"vin#{VIN1}") is None
        assert _audit_items(ddb) == []

    def test_dry_run_revoke_writes_nothing(self, ddb):
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        before = len(_audit_items(ddb))
        result = revoke(client=ddb, **_gk(vins=[VIN1], dry_run=True))
        assert result.planned == 1
        assert result.written == 0
        assert len(_audit_items(ddb)) == before

    def test_dry_run_exclusion_row_writes_nothing(self, ddb):
        """No row case: dry_run still returns planned=1 but writes nothing."""
        result = revoke(client=ddb, **_gk(vins=[VIN1], dry_run=True))
        assert result.planned == 1
        assert result.written == 0
        assert _get_item(ddb, f"vin#{VIN1}") is None


# ---------------------------------------------------------------------------
# MUST 6 (pre-existing) — concurrent change raises GrantConflict
# ---------------------------------------------------------------------------

class TestGrantConflict:
    def test_concurrent_change_on_grant_raises_conflict(self, ddb):
        """Row exists after plan but before write → attribute_not_exists fails."""
        # Create a row directly so the conditional Put "attribute_not_exists" fails.
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        # Now mock load_grants to return empty (plan thinks no row exists),
        # but the DDB table already has the row → condition fails → GrantConflict.
        with mock.patch("_lib.grants.load_grants", return_value=[]):
            with pytest.raises(GrantConflict):
                grant(client=ddb, **_gk(vins=[_v(VIN1)]))

    def test_concurrent_change_on_revoke_raises_conflict(self, ddb):
        """Row is revoked between plan and write → condition #st=:granted fails."""
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        revoke(client=ddb, **_gk(vins=[VIN1]))  # row is now revoked in DDB

        # Mock _fetch_raw_items to return the row as "granted" (stale plan).
        # The real DDB row is "revoked", so the conditional Put fails → GrantConflict.
        stale_raw = {
            "grant_key": f"vin#{VIN1}",
            "product_id": PRODUCT,
            "state": "granted",
            "granted_at": NOW_TS,
            "granted_by": ACTOR,
            "target_type": "vin",
            "owner_fingerprint": ownership_fingerprint(sold_to=SOLD_TO, subject_key=f"owner#{VIN1}"),
            "updated_at": NOW_TS,
            "request_id": REQ,
        }
        with mock.patch("_lib.grants._fetch_raw_items", return_value={f"vin#{VIN1}": stale_raw}):
            with pytest.raises(GrantConflict):
                revoke(client=ddb, **_gk(vins=[VIN1]))


# ---------------------------------------------------------------------------
# MUST 7 (pre-existing) — load_grants aware datetimes + UnprocessedKeys; list_grants pagination
# ---------------------------------------------------------------------------

class TestLoadAndList:
    def test_load_grants_returns_aware_datetimes(self, ddb):
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        rows = load_grants(
            client=ddb, table_name=TABLE, product_id=PRODUCT,
            vins=[VIN1], fleet_ids=[],
        )
        assert len(rows) == 1
        row = rows[0]
        assert row.granted_at.tzinfo is not None
        assert row.granted_at.utcoffset().total_seconds() == 0

    def test_load_grants_empty_inputs_returns_empty(self, ddb):
        assert load_grants(client=ddb, table_name=TABLE, product_id=PRODUCT,
                           vins=[], fleet_ids=[]) == []

    def test_load_grants_loops_unprocessed_keys(self, ddb):
        """UnprocessedKeys on first call → retry loop picks them up."""
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        key = {"grant_key": {"S": f"vin#{VIN1}"}, "product_id": {"S": PRODUCT}}

        real_batch_get = ddb.batch_get_item
        call_count = {"n": 0}

        def _patched(RequestItems):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return {
                    "Responses": {TABLE: []},
                    "UnprocessedKeys": {TABLE: {"Keys": [key]}},
                }
            return real_batch_get(RequestItems=RequestItems)

        with mock.patch.object(ddb, "batch_get_item", side_effect=_patched):
            rows = load_grants(
                client=ddb, table_name=TABLE, product_id=PRODUCT,
                vins=[VIN1], fleet_ids=[],
            )
        assert len(rows) == 1
        assert call_count["n"] == 2

    def test_list_grants_pages_by_cursor(self, ddb):
        vins_3 = [_v(f"MRDN{i:013d}") for i in range(3)]
        grant(client=ddb, **_gk(vins=vins_3))

        page1, cursor = list_grants(client=ddb, table_name=TABLE, product_id=PRODUCT, limit=2)
        assert len(page1) == 2
        assert cursor is not None

        page2, cursor2 = list_grants(client=ddb, table_name=TABLE, product_id=PRODUCT,
                                     limit=2, cursor=cursor)
        assert len(page2) == 1
        assert cursor2 is None

        all_keys = {r["grant_key"] for r in page1 + page2}
        assert len(all_keys) == 3

    def test_list_grants_no_cursor_when_single_page(self, ddb):
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        items, cursor = list_grants(client=ddb, table_name=TABLE, product_id=PRODUCT, limit=100)
        assert len(items) >= 1
        assert cursor is None


# ---------------------------------------------------------------------------
# MUST 8 (pre-existing) — grants_table_name() raises when env is unset
# ---------------------------------------------------------------------------

class TestGrantsTableName:
    def test_raises_when_env_unset(self):
        env = os.environ.copy()
        env.pop("DATA_GRANTS_TABLE_NAME", None)
        with mock.patch.dict(os.environ, env, clear=True):
            with pytest.raises(RuntimeError, match="DATA_GRANTS_TABLE_NAME"):
                grants_table_name()

    def test_returns_env_value_when_set(self):
        with mock.patch.dict(os.environ, {"DATA_GRANTS_TABLE_NAME": "my-grants-table"}):
            assert grants_table_name() == "my-grants-table"


# ---------------------------------------------------------------------------
# row_to_grant unit tests
# ---------------------------------------------------------------------------

class TestRowToGrant:
    def test_converts_basic_item(self):
        item = {
            "grant_key": f"vin#{VIN1}",
            "product_id": PRODUCT,
            "state": "granted",
            "granted_at": NOW_TS,
        }
        row = row_to_grant(item)
        assert row.target == f"vin#{VIN1}"
        assert row.state == "granted"
        assert row.granted_at.tzinfo is not None

    def test_converts_optional_fields(self):
        item = {
            "grant_key": f"vin#{VIN1}",
            "product_id": PRODUCT,
            "state": "revoked",
            "granted_at": NOW_TS,
            "revoked_at": NOW_TS,
            "expires_at": NOW_TS,
        }
        row = row_to_grant(item)
        assert row.revoked_at is not None
        assert row.revoked_at.tzinfo is not None
        assert row.expires_at is not None

    def test_none_optional_fields(self):
        item = {
            "grant_key": f"fleet#{FLEET}",
            "product_id": PRODUCT,
            "state": "granted",
            "granted_at": NOW_TS,
        }
        row = row_to_grant(item)
        assert row.revoked_at is None
        assert row.expires_at is None
        assert row.owner_fingerprint is None

    def test_covered_owners_deserialized(self, ddb):
        """row_to_grant reads covered_owners (not covered_sold_to) from fleet grant."""
        members = {VIN1: _v(VIN1)}
        grant(client=ddb, **_gk(fleet_id=FLEET, fleet_members=members))
        rows = load_grants(client=ddb, table_name=TABLE, product_id=PRODUCT,
                           vins=[], fleet_ids=[FLEET])
        assert len(rows) == 1
        assert rows[0].covered_owners is not None
        assert VIN1 in rows[0].covered_owners
        expected_fp = ownership_fingerprint(sold_to=SOLD_TO, subject_key=f"owner#{VIN1}")
        assert rows[0].covered_owners[VIN1] == expected_fp


# ---------------------------------------------------------------------------
# granted_at override — new parameter (spec 2026-11-09-cs-data-products M2)
# ---------------------------------------------------------------------------

class TestGrantedAtOverride:
    """grant() with granted_at= backdates the row but not the audit item."""

    BACKDATED = datetime(2026, 1, 15, 8, 0, 0, tzinfo=timezone.utc)
    BACKDATED_TS = "2026-01-15T08:00:00.000Z"

    def test_granted_at_sets_row_granted_at(self, ddb):
        grant(client=ddb, **_gk(vins=[_v(VIN1)], granted_at=self.BACKDATED))
        row = _get_item(ddb, f"vin#{VIN1}")
        assert row is not None
        assert row["granted_at"] == self.BACKDATED_TS, (
            f"row granted_at should be backdated; got {row['granted_at']!r}"
        )

    def test_granted_at_does_not_affect_audit_at(self, ddb):
        """Audit item always records the real now, not the backdated granted_at."""
        grant(client=ddb, **_gk(vins=[_v(VIN1)], granted_at=self.BACKDATED))
        audits = _audit_items(ddb)
        assert len(audits) == 1
        a = _deser_audit(audits[0])
        assert a["at"] == NOW_TS, (
            f"audit 'at' should be real now ({NOW_TS!r}), got {a['at']!r}"
        )

    def test_granted_at_updated_at_is_now_not_backdated(self, ddb):
        """updated_at on the grant row is real now, not granted_at."""
        grant(client=ddb, **_gk(vins=[_v(VIN1)], granted_at=self.BACKDATED))
        row = _get_item(ddb, f"vin#{VIN1}")
        assert row["updated_at"] == NOW_TS, (
            f"updated_at should be real now; got {row['updated_at']!r}"
        )

    def test_granted_at_none_uses_now(self, ddb):
        """Omitting granted_at (None) gives granted_at == now — default behaviour unchanged."""
        grant(client=ddb, **_gk(vins=[_v(VIN1)], granted_at=None))
        row = _get_item(ddb, f"vin#{VIN1}")
        assert row["granted_at"] == NOW_TS

    def test_granted_at_fleet_grant(self, ddb):
        """Fleet grants also honour the backdated granted_at."""
        members = {VIN1: _v(VIN1)}
        grant(client=ddb, **_gk(fleet_id=FLEET, fleet_members=members,
                                 granted_at=self.BACKDATED))
        row = _get_item(ddb, f"fleet#{FLEET}")
        assert row is not None
        assert row["granted_at"] == self.BACKDATED_TS
        assert row["updated_at"] == NOW_TS


# ---------------------------------------------------------------------------
# only_missing=True — revoked/expired rows are skipped, not re-granted (Warning 2)
# ---------------------------------------------------------------------------

class TestOnlyMissing:
    """grant(only_missing=True): only targets with NO row are planned.
    Revoked, excluded and expired rows go to GrantResult.skipped.
    """

    def test_only_missing_no_row_is_planned(self, ddb):
        """No existing row → still planned (the 'only missing' case)."""
        result = grant(client=ddb, **_gk(vins=[_v(VIN1)], only_missing=True))
        assert result.planned == 1
        assert result.written == 1
        assert result.unchanged == 0
        assert result.skipped == ()
        row = _get_item(ddb, f"vin#{VIN1}")
        assert row is not None
        assert row["state"] == "granted"

    def test_only_missing_active_grant_is_unchanged(self, ddb):
        """Active grant → unchanged (not skipped)."""
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        result = grant(client=ddb, **_gk(vins=[_v(VIN1)], only_missing=True))
        assert result.unchanged == 1
        assert result.planned == 0
        assert result.skipped == ()

    def test_only_missing_revoked_row_is_skipped_not_regranted(self, ddb):
        """Revoked row → skipped; row state must remain revoked after re-run."""
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        revoke(client=ddb, **_gk(vins=[VIN1], request_id="req-rev"))
        result = grant(client=ddb, **_gk(vins=[_v(VIN1)], only_missing=True, request_id="req-rerun"))
        assert result.planned == 0
        assert result.written == 0
        assert result.unchanged == 0
        assert f"vin#{VIN1}" in result.skipped
        # Row must still be revoked — not re-granted.
        row = _get_item(ddb, f"vin#{VIN1}")
        assert row["state"] == "revoked", (
            f"only_missing=True must not re-grant a revoked row; got state={row['state']!r}"
        )

    def test_only_missing_exclusion_row_is_skipped(self, ddb):
        """Exclusion row (revoked, no fingerprint, no prior grant) → skipped."""
        revoke(client=ddb, **_gk(vins=[VIN1], request_id="req-excl"))
        row = _get_item(ddb, f"vin#{VIN1}")
        assert row["state"] == "revoked"

        result = grant(client=ddb, **_gk(vins=[_v(VIN1)], only_missing=True, request_id="req-rerun"))
        assert result.planned == 0
        assert f"vin#{VIN1}" in result.skipped
        # Exclusion row must remain.
        row_after = _get_item(ddb, f"vin#{VIN1}")
        assert row_after["state"] == "revoked"

    def test_only_missing_expired_row_is_skipped(self, ddb):
        """Expired grant → skipped, not re-granted."""
        past_exp = NOW - timedelta(days=1)
        grant(client=ddb, **_gk(vins=[_v(VIN1)], expires_at=past_exp))
        result = grant(client=ddb, **_gk(vins=[_v(VIN1)], only_missing=True, request_id="req-rerun"))
        assert result.planned == 0
        assert f"vin#{VIN1}" in result.skipped
        # Row should still be the original (not overwritten).
        row = _get_item(ddb, f"vin#{VIN1}")
        assert row["state"] == "granted"

    def test_only_missing_fleet_revoked_is_skipped(self, ddb):
        """Fleet revoked row → skipped, not re-granted."""
        members = {VIN1: _v(VIN1)}
        grant(client=ddb, **_gk(fleet_id=FLEET, fleet_members=members))
        revoke(client=ddb, **_gk(fleet_id=FLEET, request_id="req-rev"))
        result = grant(
            client=ddb, **_gk(fleet_id=FLEET, fleet_members=members,
                               only_missing=True, request_id="req-rerun")
        )
        assert result.planned == 0
        assert f"fleet#{FLEET}" in result.skipped
        row = _get_item(ddb, f"fleet#{FLEET}")
        assert row["state"] == "revoked"

    def test_only_missing_mixed_vins(self, ddb):
        """VIN1 revoked → skipped; VIN2 no row → planned."""
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        revoke(client=ddb, **_gk(vins=[VIN1], request_id="req-rev"))
        result = grant(
            client=ddb, **_gk(vins=[_v(VIN1), _v(VIN2)],
                               only_missing=True, request_id="req-rerun")
        )
        assert result.planned == 1
        assert result.written == 1
        assert f"vin#{VIN1}" in result.skipped
        assert f"vin#{VIN2}" not in result.skipped
        # VIN1 still revoked.
        assert _get_item(ddb, f"vin#{VIN1}")["state"] == "revoked"
        # VIN2 now granted.
        assert _get_item(ddb, f"vin#{VIN2}")["state"] == "granted"

    def test_only_missing_false_regrantes_revoked_row(self, ddb):
        """Confirm: without only_missing, a revoked row IS re-granted (baseline)."""
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        revoke(client=ddb, **_gk(vins=[VIN1], request_id="req-rev"))
        result = grant(client=ddb, **_gk(vins=[_v(VIN1)], only_missing=False,
                                          request_id="req-rerun"))
        assert result.planned == 1
        assert result.written == 1
        assert result.skipped == ()
        assert _get_item(ddb, f"vin#{VIN1}")["state"] == "granted"


# ---------------------------------------------------------------------------
# N4 — exclusion Put carries attribute_not_exists condition (Warning 4 / N4)
# ---------------------------------------------------------------------------

class TestExclusionPutCondition:
    """N4: revoke of a no-row VIN uses attribute_not_exists condition.

    A concurrent grant written between plan (BatchGetItem sees no row) and write
    (TransactWriteItems) must raise GrantConflict, not silently overwrite the
    new grant with a revoke.
    """

    def test_concurrent_grant_during_exclusion_put_raises_conflict(self, ddb):
        """No row in plan, row appears before write → attribute_not_exists fails → GrantConflict.

        N4 mutant: drop the ConditionExpression on the exclusion Put.
        Without it, the Put silently overwrites the concurrent grant (test passes
        with GrantConflict → test fails with the mutant).
        """
        # Pre-condition: no row for VIN1.
        assert _get_item(ddb, f"vin#{VIN1}") is None

        # Mock _fetch_raw_items to return empty dict → plan sees no row → exclusion planned.
        # Meanwhile, the REAL DDB table has an active grant (written by a concurrent process).
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))  # concurrent grant lands in DDB

        with mock.patch("_lib.grants._fetch_raw_items", return_value={}):
            with pytest.raises(GrantConflict):
                revoke(client=ddb, **_gk(vins=[VIN1]))

        # The existing grant row must be intact (not overwritten by revoke).
        row = _get_item(ddb, f"vin#{VIN1}")
        assert row is not None
        assert row["state"] == "granted", (
            "concurrent grant must not be overwritten by the revoke — "
            "the exclusion Put's attribute_not_exists condition must have fired"
        )


# ---------------------------------------------------------------------------
# Review c3 W1 / decisions.md 2026-11-10 ~14:58Z — a re-grant refreshes a stale
# ownership record; planned_rows are what is written
# ---------------------------------------------------------------------------

def _resold(vin: str = VIN1) -> VehicleFacts:
    return _v(vin, sold_to="CUST-NEWOWNER")


class TestOwnershipRefresh:
    def test_vin_regrant_after_resale_refreshes_fingerprint_and_restarts_grant(self, ddb):
        """review c4 W1: a VIN refresh restarts granted_at (D2), keeps expires_at."""
        exp = datetime(2030, 1, 1, tzinfo=timezone.utc)
        grant(client=ddb, **_gk(vins=[_v(VIN1)], expires_at=exp))
        before = _get_item(ddb, f"vin#{VIN1}")
        later = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)
        result = grant(client=ddb, **_gk(vins=[_resold(VIN1)], now=later, actor="op2"))
        assert (result.planned, result.written, result.unchanged) == (1, 1, 0)
        assert result.refreshed == (f"vin#{VIN1}",)
        after = _get_item(ddb, f"vin#{VIN1}")
        assert after["owner_fingerprint"] == ownership_fingerprint(
            sold_to="CUST-NEWOWNER", subject_key=f"owner#{VIN1}")
        for keep in ("expires_at", "state"):
            assert after[keep] == before[keep], keep
        assert after["granted_at"] == "2026-11-10T12:00:00.000Z" != before["granted_at"]
        assert after["granted_by"] == "op2"
        assert after["ownership_refreshed_by"] == "op2"

    def _fleet_row(self, ddb) -> dict:
        from boto3.dynamodb.types import TypeDeserializer
        resp = ddb.get_item(TableName=TABLE, Key={
            "grant_key": {"S": f"fleet#{FLEET}"}, "product_id": {"S": PRODUCT}})
        return {k: TypeDeserializer().deserialize(v) for k, v in resp["Item"].items()}

    def test_fleet_member_resold_starts_its_own_coverage(self, ddb):
        """Security review c1 W1: the resold member starts at the refresh (covered_since);
        the fleet's granted_at and the other members' coverage stay."""
        grant(client=ddb, **_gk(fleet_id=FLEET, fleet_members={VIN1: _v(VIN1), VIN2: _v(VIN2)}))
        later = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)
        grant(client=ddb, **_gk(fleet_id=FLEET, now=later,
                                fleet_members={VIN1: _resold(VIN1), VIN2: _v(VIN2)}))
        row = self._fleet_row(ddb)
        assert row["granted_at"] == NOW_TS
        assert row["covered_since"] == {VIN1: "2026-11-10T12:00:00.000Z"}
        g = row_to_grant(row)
        assert g.covered_since == {VIN1: later}

    def test_fleet_refresh_keeps_earlier_member_starts(self, ddb):
        grant(client=ddb, **_gk(fleet_id=FLEET, fleet_members={VIN1: _v(VIN1)}))
        t1 = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)
        grant(client=ddb, **_gk(fleet_id=FLEET, now=t1,
                                fleet_members={VIN1: _v(VIN1), VIN2: _v(VIN2)}))
        t2 = datetime(2026, 11, 11, 12, 0, 0, tzinfo=timezone.utc)
        grant(client=ddb, **_gk(fleet_id=FLEET, now=t2,
                                fleet_members={VIN1: _resold(VIN1), VIN2: _v(VIN2)}))
        assert self._fleet_row(ddb)["covered_since"] == {
            VIN1: "2026-11-11T12:00:00.000Z", VIN2: "2026-11-10T12:00:00.000Z"}

    def test_fleet_member_added_only_keeps_grant_start(self, ddb):
        """A member that only joined (or left) doesn't restart the fleet's grant."""
        grant(client=ddb, **_gk(fleet_id=FLEET, fleet_members={VIN1: _v(VIN1)}))
        later = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)
        r = grant(client=ddb, **_gk(fleet_id=FLEET, now=later,
                                    fleet_members={VIN1: _v(VIN1), VIN2: _v(VIN2)}))
        assert r.refreshed == (f"fleet#{FLEET}",)
        row = self._fleet_row(ddb)
        assert row["granted_at"] == NOW_TS
        assert set(row["covered_owners"]) == {VIN1, VIN2}
        assert row["covered_since"] == {VIN2: "2026-11-10T12:00:00.000Z"}

    def test_fleet_row_without_map_restarts_grant(self, ddb):
        ddb.put_item(TableName=TABLE, Item={
            "grant_key": {"S": f"fleet#{FLEET}"}, "product_id": {"S": PRODUCT},
            "target_type": {"S": "fleet"}, "state": {"S": "granted"},
            "granted_at": {"S": NOW_TS}, "updated_at": {"S": NOW_TS}})
        later = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)
        grant(client=ddb, **_gk(fleet_id=FLEET, now=later, fleet_members={VIN1: _v(VIN1)}))
        assert self._fleet_row(ddb)["granted_at"] == "2026-11-10T12:00:00.000Z"

    def test_fleet_regrant_refreshes_covered_owners(self, ddb):
        grant(client=ddb, **_gk(fleet_id=FLEET, fleet_members={VIN1: _v(VIN1)}))
        members = {VIN1: _resold(VIN1), VIN2: _v(VIN2)}
        result = grant(client=ddb, **_gk(fleet_id=FLEET, fleet_members=members))
        assert result.refreshed == (f"fleet#{FLEET}",) and result.written == 1
        resp = ddb.get_item(TableName=TABLE, Key={
            "grant_key": {"S": f"fleet#{FLEET}"}, "product_id": {"S": PRODUCT}})
        from boto3.dynamodb.types import TypeDeserializer
        full = {k: TypeDeserializer().deserialize(v) for k, v in resp["Item"].items()}
        assert full["covered_owners"] == {
            vin: ownership_fingerprint(sold_to=f.sold_to, subject_key=f.subject_key)
            for vin, f in members.items()}

    def test_current_ownership_is_unchanged_not_refreshed(self, ddb):
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        result = grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        assert (result.planned, result.unchanged, result.refreshed) == (0, 1, ())

    def test_only_missing_never_refreshes(self, ddb):
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        fp = _get_item(ddb, f"vin#{VIN1}")["owner_fingerprint"]
        result = grant(client=ddb, **_gk(vins=[_resold(VIN1)], only_missing=True))
        assert (result.planned, result.unchanged, result.refreshed) == (0, 1, ())
        assert _get_item(ddb, f"vin#{VIN1}")["owner_fingerprint"] == fp

    def test_refresh_put_is_conditional_on_updated_at(self, ddb):
        """The row changes after the second read: the conditional Put cancels."""
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        from boto3.dynamodb.types import TypeDeserializer
        raw = {k: TypeDeserializer().deserialize(v) for k, v in ddb.get_item(
            TableName=TABLE,
            Key={"grant_key": {"S": f"vin#{VIN1}"}, "product_id": {"S": PRODUCT}})["Item"].items()}
        stale = {**raw, "updated_at": "2026-01-01T00:00:00.000Z"}
        with mock.patch("_lib.grants._fetch_raw_items", return_value={f"vin#{VIN1}": stale}):
            with pytest.raises(GrantConflict):
                grant(client=ddb, **_gk(vins=[_resold(VIN1)]))

    def test_refresh_target_revoked_between_reads_is_a_conflict(self, ddb):
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        with mock.patch("_lib.grants._fetch_raw_items", return_value={}):
            with pytest.raises(GrantConflict):
                grant(client=ddb, **_gk(vins=[_resold(VIN1)]))

    def test_dry_run_planned_rows_equal_what_is_written(self, ddb):
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        plan = grant(client=ddb, **_gk(vins=[_resold(VIN1), _v(VIN2)], dry_run=True))
        assert {r.target for r in plan.planned_rows} == {f"vin#{VIN1}", f"vin#{VIN2}"}
        grant(client=ddb, **_gk(vins=[_resold(VIN1), _v(VIN2)]))
        for r in plan.planned_rows:
            stored = _get_item(ddb, r.target)
            assert stored["owner_fingerprint"] == r.owner_fingerprint
            assert stored["state"] == r.state

    def test_revoke_planned_rows_are_the_revoked_rows(self, ddb):
        grant(client=ddb, **_gk(vins=[_v(VIN1)]))
        plan = revoke(client=ddb, **_gk(vins=[VIN1, VIN2], dry_run=True))
        assert {(r.target, r.state) for r in plan.planned_rows} == {
            (f"vin#{VIN1}", "revoked"), (f"vin#{VIN2}", "revoked")}
