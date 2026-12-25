# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for seed_data_sharing_demo.py.

All DynamoDB calls go through moto; no real AWS calls are made.

Test matrix:
  T1  Dry run: consent and grants tables remain empty.
  T2  Apply: owner registry entry written.
  T3  Apply: fleet authorizations — field-service has exactly 2 purposes;
      other fleets have 4.
  T4  Apply: owner insurance consent is in 'revoked' state.
  T5  Apply: insurance history has exactly 2 items (grant + revoke).
  T6  Apply: fleet grants written with covered_sold_to; products correct per fleet.
  T7  Apply: exactly 5 DSR items in the consent table.
  T8  Apply: every consent change and every grant writes an audit item.
  T9  Second apply: insurance history count unchanged (idempotent).
  T10 Second apply: non-audit grant count unchanged (idempotent).

Mutation verification (testing.md § "Mutation testing at the green boundary"):
  M1  Write-in-dry-run: remove ``if not apply: return`` → T1 fails.
  M2  Field-service gets every purpose: give 4 purposes instead of 2 → T3 fails.
  M3  Insurance left granted: skip the revoke call → T4 fails.
  M4  Second apply duplicates history: remove _ensure_revoked_consent pre-read
      and always call grant+revoke → T9 fails.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest
from moto import mock_aws
from boto3.dynamodb.types import TypeDeserializer

# ---------------------------------------------------------------------------
# sys.path: make the subscriptions package and the seed module importable
# ---------------------------------------------------------------------------
_SCRIPT_DIR = Path(__file__).resolve().parent          # deployment/scripts/
_CMS_ROOT   = _SCRIPT_DIR.parent.parent                # repo root
_SUBS_ROOT  = _CMS_ROOT / "services" / "connectors" / "subscriptions"
if str(_SUBS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SUBS_ROOT))

import seed_data_sharing_demo as _mod  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
STAGE  = "test"
REGION = "us-east-1"

CONSENT_TABLE  = "test-consent"
GRANTS_TABLE   = "test-grants"
VEHICLES_TABLE = "test-vehicles"

# A handful of vehicles per fleet (enough to populate covered_sold_to)
_RC_VINS = ["VRC0000000000001", "VRC0000000000002", "VRC0000000000003"]
_LM_VINS = ["VLM0000000000001", "VLM0000000000002"]
_FS_VINS = ["VFS0000000000001", "VFS0000000000002"]
# OWNER_VIN is in demo-city-public (spec "Persona cars")
_CP_VINS = [_mod.OWNER_VIN, "VCP0000000000002"]

_RC_SOLD_TO = "CUST-0001"  # only VRC3 has sold_to

NOW = datetime(2026, 11, 9, 12, 0, 0, tzinfo=timezone.utc)

# decisions.md 2026-11-09 ~23:10Z item 5: fleet agreements backdated, owner
# consents effective at purchaseDate.
FLEET_EFFECTIVE_TS = "2025-01-01T00:00:00.000Z"
PURCHASE_DATE_STR  = "2025-06-15T00:00:00Z"
PURCHASE_DATE_TS   = "2025-06-15T00:00:00.000Z"  # _ts() output

_DES = TypeDeserializer()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _d(item: dict) -> dict:
    """Deserialise a typed DDB item to plain Python."""
    return {k: _DES.deserialize(v) for k, v in item.items()}


def _query_consent(client, pk: str, sk_prefix: str) -> list[dict]:
    """Query consent table rows whose PK matches and SK begins_with prefix.

    When sk_prefix is empty, returns all items under that PK (no SK condition).
    """
    if sk_prefix:
        resp = client.query(
            TableName=CONSENT_TABLE,
            KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
            ExpressionAttributeValues={
                ":pk":     {"S": pk},
                ":prefix": {"S": sk_prefix},
            },
        )
    else:
        resp = client.query(
            TableName=CONSENT_TABLE,
            KeyConditionExpression="pk = :pk",
            ExpressionAttributeValues={":pk": {"S": pk}},
        )
    return [_d(item) for item in resp.get("Items", [])]


def _scan_consent_audit(client) -> list[dict]:
    """Scan consent table for all audit#... items."""
    resp = client.scan(
        TableName=CONSENT_TABLE,
        FilterExpression="begins_with(pk, :a)",
        ExpressionAttributeValues={":a": {"S": "audit#"}},
    )
    return [_d(item) for item in resp.get("Items", [])]


def _get_grant(client, fleet_id: str, product_id: str) -> dict | None:
    resp = client.get_item(
        TableName=GRANTS_TABLE,
        Key={
            "grant_key":  {"S": f"fleet#{fleet_id}"},
            "product_id": {"S": product_id},
        },
    )
    item = resp.get("Item")
    return _d(item) if item else None


def _count_non_audit_grants(client) -> int:
    """Count grant rows that are NOT audit items."""
    resp = client.scan(TableName=GRANTS_TABLE)
    return sum(
        1 for item in resp.get("Items", [])
        if not item.get("grant_key", {}).get("S", "").startswith("audit#")
    )


# ---------------------------------------------------------------------------
# Table creation helpers
# ---------------------------------------------------------------------------

def _create_consent_table(c) -> None:
    c.create_table(
        TableName=CONSENT_TABLE,
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


def _create_grants_table(c) -> None:
    c.create_table(
        TableName=GRANTS_TABLE,
        KeySchema=[
            {"AttributeName": "grant_key",  "KeyType": "HASH"},
            {"AttributeName": "product_id", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "grant_key",  "AttributeType": "S"},
            {"AttributeName": "product_id", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[
            {
                "IndexName": "product-index",
                "KeySchema": [
                    {"AttributeName": "product_id", "KeyType": "HASH"},
                    {"AttributeName": "grant_key",  "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
    )


def _create_vehicles_table(c) -> None:
    c.create_table(
        TableName=VEHICLES_TABLE,
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "vin",       "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[
            {
                "IndexName": "vin-index",
                "KeySchema": [{"AttributeName": "vin", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"}  # as on the real table (issues/2026-11-10-seed-purchase-date-keys-only-index),
            }
        ],
    )


def _seed_vehicles(ddb_resource) -> None:
    table = ddb_resource.Table(VEHICLES_TABLE)
    for vin in _RC_VINS:
        item: dict = {
            "vehicleId": f"veh-{vin}",
            "vin":       vin,
            "fleetId":   "demo-rental-carshare",
        }
        if vin == _RC_VINS[2]:
            item["sold_to"] = _RC_SOLD_TO
        table.put_item(Item=item)
    for vin in _LM_VINS:
        table.put_item(Item={
            "vehicleId": f"veh-{vin}", "vin": vin, "fleetId": "demo-lastmile-delivery",
        })
    for vin in _FS_VINS:
        table.put_item(Item={
            "vehicleId": f"veh-{vin}", "vin": vin, "fleetId": "demo-field-service",
        })
    for vin in _CP_VINS:
        item = {
            "vehicleId": f"veh-{vin}", "vin": vin, "fleetId": "demo-city-public",
        }
        if vin == _mod.OWNER_VIN:
            # Required for Marcus's consent effective_at (decisions.md item 5)
            item["purchaseDate"] = PURCHASE_DATE_STR
        table.put_item(Item=item)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CONSENT_TABLE_OVERRIDE",    CONSENT_TABLE)
    monkeypatch.setenv("DATA_GRANTS_TABLE_OVERRIDE", GRANTS_TABLE)
    monkeypatch.setenv("VEHICLES_TABLE_OVERRIDE",   VEHICLES_TABLE)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID",         "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY",     "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION",        REGION)


@pytest.fixture
def tables():
    """moto-mocked DDB client with all three tables and seeded vehicles."""
    with mock_aws():
        c   = boto3.client("dynamodb", region_name=REGION)
        ddb = boto3.resource("dynamodb",  region_name=REGION)
        _create_consent_table(c)
        _create_grants_table(c)
        _create_vehicles_table(c)
        _seed_vehicles(ddb)
        yield c


# ---------------------------------------------------------------------------
# T1  Dry run writes nothing
# ---------------------------------------------------------------------------

class TestDryRun:
    def test_dry_run_writes_nothing(self, tables):
        """M1 mutant target: removing the early-return writes to the tables."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=False, now=NOW)

        consent_resp = tables.scan(TableName=CONSENT_TABLE)
        assert consent_resp.get("Items", []) == [], "consent table must stay empty"

        grants_resp = tables.scan(TableName=GRANTS_TABLE)
        assert grants_resp.get("Items", []) == [], "grants table must stay empty"


# ---------------------------------------------------------------------------
# T2  Owner registry
# ---------------------------------------------------------------------------

class TestOwnerRegistry:
    def test_registry_entry_exists_after_apply(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        resp = tables.get_item(
            TableName=CONSENT_TABLE,
            Key={
                "pk": {"S": f"vin#{_mod.OWNER_VIN}"},
                "sk": {"S": "subject"},
            },
        )
        item = resp.get("Item")
        assert item is not None, "owner registry item missing"
        assert _d(item)["owner_id"] == _mod.OWNER_ID

    def test_registry_has_audit_item(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        audit_items = _scan_consent_audit(tables)
        assert len(audit_items) > 0, "no consent audit items found"
        actions = {a["action"] for a in audit_items}
        assert "register_owner" in actions, f"register_owner audit missing; got {actions}"


# ---------------------------------------------------------------------------
# T3  Fleet authorizations — purposes per fleet
# ---------------------------------------------------------------------------

class TestFleetAuthorizations:
    def test_field_service_has_exactly_two_purposes(self, tables):
        """M2 mutant target: giving field-service all 4 purposes breaks this."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        items = _query_consent(tables, "subject#fleet#demo-field-service", "purpose#")
        assert len(items) == 2, (
            f"demo-field-service should have 2 purposes, got {len(items)}: "
            f"{[i['purpose'] for i in items]}"
        )
        purposes = {i["purpose"] for i in items}
        assert purposes == {"fleet_operations", "service_and_repair"}

    def test_other_fleets_have_four_purposes(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        for fleet in ["demo-rental-carshare", "demo-lastmile-delivery", "demo-city-public"]:
            items = _query_consent(tables, f"subject#fleet#{fleet}", "purpose#")
            assert len(items) == 4, (
                f"{fleet} should have 4 purposes, got {len(items)}"
            )

    def test_fleet_auth_consent_is_granted_and_explicit(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        items = _query_consent(tables, "subject#fleet#demo-rental-carshare", "purpose#")
        for item in items:
            assert item["state"] == "granted"
            assert item["explicit"] is True
            assert item["channel"] == "fleet_agreement"
            assert item["notice_version"] == "v1.0"

    def test_fleet_auth_consents_are_backdated(self, tables):
        """Fleet authorizations must carry granted_at = FLEET_EFFECTIVE_TS (decisions.md item 5).

        Mutant: omitting effective_at uses NOW ≠ FLEET_EFFECTIVE_TS → test fails.
        """
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        for fleet in _mod.FLEETS:
            items = _query_consent(tables, f"subject#fleet#{fleet}", "purpose#")
            for item in items:
                assert item.get("granted_at") == FLEET_EFFECTIVE_TS, (
                    f"fleet={fleet} purpose={item.get('purpose')!r} "
                    f"granted_at={item.get('granted_at')!r} want {FLEET_EFFECTIVE_TS!r}"
                )


# ---------------------------------------------------------------------------
# T4b  Owner consents are effective at purchaseDate (decisions.md item 5)
# ---------------------------------------------------------------------------

class TestOwnerConsentTiming:
    def test_owner_granted_consents_use_purchase_date(self, tables):
        """Marcus's granted consents must have granted_at = PURCHASE_DATE_TS.

        Mutant: omitting effective_at (using now) → granted_at = NOW ≠ PURCHASE_DATE_TS.
        """
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        for purpose in _mod.OWNER_GRANTED_PURPOSES:
            resp = tables.get_item(
                TableName=CONSENT_TABLE,
                Key={
                    "pk": {"S": f"subject#owner#{_mod.OWNER_ID}"},
                    "sk": {"S": f"purpose#{purpose}"},
                },
            )
            item = resp.get("Item")
            assert item is not None, f"consent row missing for purpose={purpose!r}"
            row = _d(item)
            assert row.get("granted_at") == PURCHASE_DATE_TS, (
                f"purpose={purpose!r} granted_at={row.get('granted_at')!r} "
                f"want {PURCHASE_DATE_TS!r}"
            )

    def test_insurance_revoke_uses_real_now(self, tables):
        """Insurance revoke uses real now (not purchaseDate) per decisions.md item 5."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        resp = tables.get_item(
            TableName=CONSENT_TABLE,
            Key={
                "pk": {"S": f"subject#owner#{_mod.OWNER_ID}"},
                "sk": {"S": "purpose#insurance"},
            },
        )
        item = resp.get("Item")
        assert item is not None, "insurance consent row missing"
        row = _d(item)
        # revoked_at must equal NOW (not purchaseDate)
        from _lib.consent import _ts as _consent_ts  # type: ignore[attr-defined]
        expected_revoked_at = _consent_ts(NOW)
        assert row.get("revoked_at") == expected_revoked_at, (
            f"revoked_at={row.get('revoked_at')!r} want {expected_revoked_at!r} (now)"
        )


# ---------------------------------------------------------------------------
# T4  Owner insurance is revoked
# ---------------------------------------------------------------------------

class TestOwnerInsurance:
    def test_insurance_state_is_revoked(self, tables):
        """M3 mutant target: skipping the revoke leaves state='granted'."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        resp = tables.get_item(
            TableName=CONSENT_TABLE,
            Key={
                "pk": {"S": f"subject#owner#{_mod.OWNER_ID}"},
                "sk": {"S": "purpose#insurance"},
            },
        )
        item = resp.get("Item")
        assert item is not None, "insurance consent item missing"
        assert _d(item)["state"] == "revoked", (
            f"insurance should be revoked; got state={_d(item)['state']!r}"
        )


# ---------------------------------------------------------------------------
# T5  Insurance history has exactly 2 items (grant + revoke)
# ---------------------------------------------------------------------------

class TestInsuranceHistory:
    def test_insurance_history_has_two_items(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        history = _query_consent(
            tables,
            f"subject#owner#{_mod.OWNER_ID}",
            "hist#insurance#",
        )
        assert len(history) == 2, (
            f"insurance history should have 2 items (grant+revoke); got {len(history)}"
        )
        events = {h["event"] for h in history}
        assert events == {"granted", "revoked"}


# ---------------------------------------------------------------------------
# T6  Fleet grants written with covered_sold_to; product assignments correct
# ---------------------------------------------------------------------------

class TestFleetGrants:
    def test_all_fleets_have_telemetry_and_diagnostics(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        for fleet in _mod.FLEETS:
            for pid in ["telemetry-hifi-v1", "diagnostics-v1"]:
                g = _get_grant(tables, fleet, pid)
                assert g is not None, f"missing grant: {fleet}/{pid}"
                assert g["state"] == "granted"

    def test_charging_sessions_only_for_lastmile_and_city(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        assert _get_grant(tables, "demo-lastmile-delivery", "charging-sessions-v1") is not None
        assert _get_grant(tables, "demo-city-public", "charging-sessions-v1") is not None
        assert _get_grant(tables, "demo-rental-carshare", "charging-sessions-v1") is None
        assert _get_grant(tables, "demo-field-service",   "charging-sessions-v1") is None

    def test_driving_behavior_only_for_rental_and_city(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        assert _get_grant(tables, "demo-rental-carshare", "driving-behavior-v1") is not None
        assert _get_grant(tables, "demo-city-public",     "driving-behavior-v1") is not None
        assert _get_grant(tables, "demo-lastmile-delivery", "driving-behavior-v1") is None
        assert _get_grant(tables, "demo-field-service",     "driving-behavior-v1") is None

    def test_fleet_grants_have_covered_owners(self, tables):
        """covered_owners replaces covered_sold_to (decisions.md item 2).

        Fingerprint format: ``{sold_to}|{subject_key}`` where sold_to is ``-``
        when absent.
        """
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        # rental-carshare: 3 VINs; none are owner-registered → subject=fleet#…
        g = _get_grant(tables, "demo-rental-carshare", "telemetry-hifi-v1")
        assert g is not None
        cown = g["covered_owners"]
        assert isinstance(cown, dict)
        assert len(cown) == len(_RC_VINS)
        fleet_subj = "fleet#demo-rental-carshare"
        # VRC0 and VRC1 have no sold_to → fingerprint = "-|fleet#…"
        assert cown[_RC_VINS[0]] == f"-|{fleet_subj}", (
            f"no-sold_to VIN fingerprint wrong: {cown[_RC_VINS[0]]!r}"
        )
        # VRC2 has sold_to = CUST-0001 → fingerprint = "CUST-0001|fleet#…"
        assert cown[_RC_VINS[2]] == f"{_RC_SOLD_TO}|{fleet_subj}", (
            f"sold_to VIN fingerprint wrong: {cown[_RC_VINS[2]]!r}"
        )

    def test_fleet_grants_are_backdated(self, tables):
        """Fleet grants must carry granted_at = FLEET_EFFECTIVE_AT (decisions.md item 5).

        Mutant: passing granted_at=None (now) would set granted_at=NOW ≠ FLEET_EFFECTIVE_TS.
        """
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        for fleet in _mod.FLEETS:
            for pid in _mod.FLEET_PRODUCTS[fleet]:
                g = _get_grant(tables, fleet, pid)
                assert g is not None
                assert g["granted_at"] == FLEET_EFFECTIVE_TS, (
                    f"{fleet}/{pid} granted_at={g['granted_at']!r} "
                    f"want {FLEET_EFFECTIVE_TS!r}"
                )

    def test_grants_have_audit_item(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        grants_audit = [
            item for item in tables.scan(TableName=GRANTS_TABLE).get("Items", [])
            if item.get("grant_key", {}).get("S", "").startswith("audit#")
        ]
        assert len(grants_audit) > 0, "no grant audit items found"
        actions = {_d(a)["action"] for a in grants_audit}
        assert "grant" in actions


# ---------------------------------------------------------------------------
# T7  Exactly 5 DSR entries
# ---------------------------------------------------------------------------

class TestDsrEntries:
    def test_five_dsr_items_written(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        resp = tables.query(
            TableName=CONSENT_TABLE,
            KeyConditionExpression="pk = :pk",
            ExpressionAttributeValues={":pk": {"S": "dsr"}},
        )
        assert len(resp.get("Items", [])) == 5

    def test_dsr_states_are_correct(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        resp = tables.query(
            TableName=CONSENT_TABLE,
            KeyConditionExpression="pk = :pk",
            ExpressionAttributeValues={":pk": {"S": "dsr"}},
        )
        items = [_d(i) for i in resp.get("Items", [])]
        by_id = {i["dsr_id"]: i for i in items}

        assert by_id["dsr-seed-001"]["state"] == "in_progress"
        assert by_id["dsr-seed-001"]["regime"] == "ccpa"
        assert by_id["dsr-seed-002"]["state"] == "received"
        assert by_id["dsr-seed-002"]["regime"] == "gdpr"
        assert by_id["dsr-seed-003"]["state"] == "completed"
        assert by_id["dsr-seed-004"]["state"] == "received"
        assert by_id["dsr-seed-004"]["regime"] == "gdpr"
        assert by_id["dsr-seed-005"]["state"] == "rejected"

    def test_dsr_004_is_overdue(self, tables):
        """dsr-seed-004 was received 40 days ago under GDPR (1-month deadline)."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        resp = tables.query(
            TableName=CONSENT_TABLE,
            KeyConditionExpression="pk = :pk",
            ExpressionAttributeValues={":pk": {"S": "dsr"}},
        )
        items = {_d(i)["dsr_id"]: _d(i) for i in resp.get("Items", [])}
        overdue = items["dsr-seed-004"]
        # due_at < NOW (40 days ago + ~30 days < NOW)
        from _lib.consent import _parse_dt  # type: ignore[attr-defined]
        due_dt = _parse_dt(overdue["due_at"])
        assert due_dt < NOW, (
            f"dsr-seed-004 should be overdue: due_at={overdue['due_at']!r}"
        )


# ---------------------------------------------------------------------------
# T8  Consent audit items exist after apply
# ---------------------------------------------------------------------------

class TestAuditItems:
    def test_consent_audit_items_present(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        audit_items = _scan_consent_audit(tables)
        # At minimum: 1 (registry) + 14 consent writes (fleet auths + owner)
        assert len(audit_items) >= 5, (
            f"expected ≥5 consent audit items, got {len(audit_items)}"
        )


# ---------------------------------------------------------------------------
# T9  Second apply: insurance history is unchanged (idempotency)
# ---------------------------------------------------------------------------

class TestIdempotency:
    def test_second_apply_no_new_insurance_history(self, tables):
        """M4 mutant target: always calling grant+revoke adds 2 more history items."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        hist_before = _query_consent(
            tables, f"subject#owner#{_mod.OWNER_ID}", "hist#insurance#"
        )
        assert len(hist_before) == 2, "precondition: 2 history items after first apply"

        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        hist_after = _query_consent(
            tables, f"subject#owner#{_mod.OWNER_ID}", "hist#insurance#"
        )
        assert len(hist_after) == 2, (
            f"second apply must not add history; "
            f"before={len(hist_before)} after={len(hist_after)}"
        )

    def test_second_apply_no_new_grants(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        count_before = _count_non_audit_grants(tables)

        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        count_after = _count_non_audit_grants(tables)
        assert count_after == count_before, (
            f"second apply must not add grant rows; "
            f"before={count_before} after={count_after}"
        )

    def test_second_apply_no_new_fleet_consent_history(self, tables):
        """Fleet authorizations are idempotent (same state+params → False returned)."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        hist_before = _query_consent(
            tables, "subject#fleet#demo-rental-carshare", "hist#"
        )

        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        hist_after = _query_consent(
            tables, "subject#fleet#demo-rental-carshare", "hist#"
        )
        assert len(hist_after) == len(hist_before), (
            "second apply must not write new fleet consent history"
        )


# ---------------------------------------------------------------------------
# T11 — Re-run after a fleet grant revoke keeps the revoke (only_missing=True)
# ---------------------------------------------------------------------------

class TestFleetRevokeSurvivesRerun:
    """Cycle-2 Warning 2: re-running the seed must not undo an operator's revoke.

    Step 4 fleet grants now use only_missing=True so revoked fleet grants are
    skipped, not re-granted.
    """

    def test_revoked_fleet_grant_survives_reapply(self, tables):
        """apply → revoke one fleet grant → apply again → still revoked."""
        from _lib import grants as _grants_lib  # noqa: E402

        _DES = TypeDeserializer()

        session = boto3.session.Session(region_name=REGION)

        # First apply — fleet grants are written.
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        # Pick a fleet and product to revoke.
        # demo-rental-carshare has telemetry-hifi-v1 per FLEET_PRODUCTS.
        revoke_fleet = "demo-rental-carshare"
        revoke_product = "telemetry-hifi-v1"

        # Verify it was granted.
        item_before = tables.get_item(
            TableName=GRANTS_TABLE,
            Key={
                "grant_key":  {"S": f"fleet#{revoke_fleet}"},
                "product_id": {"S": revoke_product},
            },
        ).get("Item", {})
        assert item_before, "fleet grant must exist after first apply"
        assert _DES.deserialize(item_before["state"]) == "granted"

        # Operator revokes it.
        _grants_lib.revoke(
            client=tables,
            table_name=GRANTS_TABLE,
            product_id=revoke_product,
            actor="operator@example.com",
            now=NOW,
            request_id="test-fleet-revoke",
            fleet_id=revoke_fleet,
        )

        item_after_revoke = tables.get_item(
            TableName=GRANTS_TABLE,
            Key={
                "grant_key":  {"S": f"fleet#{revoke_fleet}"},
                "product_id": {"S": revoke_product},
            },
        ).get("Item", {})
        assert _DES.deserialize(item_after_revoke["state"]) == "revoked"

        # Second apply — must not re-grant the fleet.
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        item_final = tables.get_item(
            TableName=GRANTS_TABLE,
            Key={
                "grant_key":  {"S": f"fleet#{revoke_fleet}"},
                "product_id": {"S": revoke_product},
            },
        ).get("Item", {})
        assert item_final, "row must still exist after re-run"
        state = _DES.deserialize(item_final["state"])
        assert state == "revoked", (
            f"only_missing=True must preserve the fleet revoke; "
            f"fleet#{revoke_fleet}/{revoke_product} state={state!r} after re-run"
        )


# ---------------------------------------------------------------------------
# T12 — Re-run after a consent revoke keeps the revoke (review c3 W2)
# ---------------------------------------------------------------------------

class TestConsentRevokeSurvivesRerun:
    """Steps 2-3 write a seeded consent only when no record exists. Re-granting a
    revoked one would back-date it to 2025-01-01 / the purchase date and cover
    records collected while it was revoked.

    Mutant W2a (steps 2-3 call record_consent(state="granted") unconditionally
    again, the cycle-3 shape): both tests fail.
    """

    @pytest.mark.parametrize("subject_key,purpose", [
        ("fleet#demo-lastmile-delivery", "energy_and_charging"),
        (f"owner#{_mod.OWNER_ID}", "fleet_operations"),
    ])
    def test_revoked_consent_survives_reapply(self, tables, subject_key, purpose, capsys):
        from _lib import consent as _consent_lib  # noqa: E402

        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        _consent_lib.record_consent(
            client=tables, table_name=CONSENT_TABLE, subject_key=subject_key,
            purpose=purpose, state="revoked", explicit=True,
            notice_version=_mod.NOTICE_VERSION, channel="companion_app",
            actor="owner-or-operator", now=NOW, request_id="test-consent-revoke",
        )
        capsys.readouterr()

        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        state = _consent_lib.load_consents(
            client=tables, table_name=CONSENT_TABLE,
            subject_keys=[subject_key], purpose=purpose,
        )[subject_key]
        assert state.state == "revoked", (
            f"re-run must keep the revoke of {subject_key}/{purpose}; got {state.state!r}"
        )
        assert f"kept revoked (not re-granted): {purpose}" in capsys.readouterr().out
