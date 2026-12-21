# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for _lib/consent.py — all 7 MUSTs, mutant-safe.

Spec: `.kiro/specs/2026-11-09-cs-data-products/interfaces.md` § `_lib/consent.py`

Uses moto mock_aws with a real DynamoDB table + purpose-index GSI (not MagicMock).

Mutants tried (each MUST be caught by an existing test — see inline comments):
  M1. skip history item write
  M2. revoke clears granted_at
  M3. accept an unknown channel
  M4. gdpr due = +30 days instead of +1 calendar month
  M5. registry_owner_id ignored in resolve_subject
  R4. drop the audit Put from record_consent's transaction
  MA. effective_at ignored (granted_at/revoked_at/history.at use now instead)
  MB. register_owner audit omits the vin field
  MC. re-register same owner rewrites (no-op check removed)
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

import boto3
import pytest
from boto3.dynamodb.types import TypeDeserializer
from moto import mock_aws

from _lib.consent import (
    ConsentConflict,
    InvalidConsentInput,
    consent_history,
    consent_table_name,
    create_dsr,
    due_date,
    list_dsr,
    load_consents,
    load_registry,
    record_consent,
    register_owner,
    resolve_subject,
)
from _lib.entitlement import ConsentState

# ---------------------------------------------------------------------------
# Shared fixtures / constants
# ---------------------------------------------------------------------------

TABLE_NAME = "consent-test"
NOW = datetime(2026, 11, 9, 12, 0, 0, tzinfo=timezone.utc)
ACTOR = "test-actor"
REQ = "req-001"

_BASE_GRANT = dict(
    table_name=TABLE_NAME,
    subject_key="owner#DRV-001",
    purpose="insurance",
    state="granted",
    explicit=True,
    notice_version="v1.0",
    channel="companion_app",
    actor=ACTOR,
    now=NOW,
    request_id=REQ,
)

_DES = TypeDeserializer()


def _query_audit(client, date_str: str) -> list[dict]:
    """Return all audit items for a date, deserialised to plain Python."""
    resp = client.query(
        TableName=TABLE_NAME,
        KeyConditionExpression="pk = :pk",
        ExpressionAttributeValues={":pk": {"S": f"audit#{date_str}"}},
    )
    return [{k: _DES.deserialize(v) for k, v in raw.items()} for raw in resp.get("Items", [])]


@pytest.fixture()
def client():
    """Live moto DynamoDB client with the consent table pre-created."""
    with mock_aws():
        c = boto3.client("dynamodb", region_name="us-east-1")
        c.create_table(
            TableName=TABLE_NAME,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
                {"AttributeName": "purpose", "AttributeType": "S"},
            ],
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
            BillingMode="PAY_PER_REQUEST",
        )
        yield c


# ---------------------------------------------------------------------------
# MUST 1: resolve_subject
# ---------------------------------------------------------------------------


def test_resolve_subject_owner_wins_over_fleet():
    """Registry owner present → owner#<id>, fleet_id is ignored.
    Mutant M5: if registry is ignored, result would be fleet#fleet-1."""
    result = resolve_subject(
        vin="V1", fleet_id="fleet-1", registry_owner_id="DRV-001"
    )
    assert result == "owner#DRV-001"
    assert "fleet" not in result  # M5 caught here


def test_resolve_subject_fleet_when_no_owner():
    assert resolve_subject(vin="V1", fleet_id="my-fleet", registry_owner_id=None) == "fleet#my-fleet"


def test_resolve_subject_none_when_neither():
    assert resolve_subject(vin="V1", fleet_id=None, registry_owner_id=None) is None


def test_resolve_subject_owner_id_none_falls_through_to_fleet():
    """Explicitly passing None for registry_owner_id uses fleet."""
    assert resolve_subject(vin="V1", fleet_id="fl", registry_owner_id=None) == "fleet#fl"


# ---------------------------------------------------------------------------
# MUST 2: record_consent grant / revoke semantics
# ---------------------------------------------------------------------------


def test_record_consent_grant_writes_and_returns_true(client):
    result = record_consent(client=client, **_BASE_GRANT)
    assert result is True


def test_record_consent_grant_idempotent_same_explicit_and_nv(client):
    """Same explicit + notice_version → unchanged (False, no new history item).
    Verifies idempotency contract."""
    record_consent(client=client, **_BASE_GRANT)
    result = record_consent(client=client, **{**_BASE_GRANT, "request_id": "req-002"})
    assert result is False


def test_record_consent_grant_different_notice_version_writes(client):
    """Different notice_version → not idempotent → writes."""
    record_consent(client=client, **_BASE_GRANT)
    result = record_consent(
        client=client, **{**_BASE_GRANT, "notice_version": "v1.1", "request_id": "req-002"}
    )
    assert result is True


def test_record_consent_grant_different_explicit_writes(client):
    record_consent(client=client, **_BASE_GRANT)
    result = record_consent(
        client=client, **{**_BASE_GRANT, "explicit": False, "request_id": "req-002"}
    )
    assert result is True


def test_record_consent_revoke_keeps_granted_at(client):
    """Revoke must preserve granted_at and set revoked_at.
    Mutant M2: if revoke clears granted_at, cs.granted_at.date() ≠ t1.date()."""
    t1 = datetime(2026, 11, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 11, 9, tzinfo=timezone.utc)
    record_consent(client=client, **{**_BASE_GRANT, "now": t1, "request_id": "r1"})
    record_consent(
        client=client,
        **{
            **_BASE_GRANT,
            "state": "revoked",
            "now": t2,
            "request_id": "r2",
        },
    )
    states = load_consents(
        client=client,
        table_name=TABLE_NAME,
        subject_keys=["owner#DRV-001"],
        purpose="insurance",
    )
    cs = states["owner#DRV-001"]
    assert cs.state == "revoked"
    assert cs.granted_at.date() == t1.date()         # M2 caught: granted_at preserved
    assert cs.revoked_at is not None
    assert cs.revoked_at.date() == t2.date()


def test_record_consent_revoke_on_missing_returns_false(client):
    result = record_consent(
        client=client,
        **{**_BASE_GRANT, "subject_key": "owner#DRV-NEVER", "state": "revoked"},
    )
    assert result is False


def test_record_consent_revoke_on_already_revoked_returns_false(client):
    record_consent(client=client, **{**_BASE_GRANT, "request_id": "r1"})
    record_consent(
        client=client, **{**_BASE_GRANT, "state": "revoked", "request_id": "r2"}
    )
    result = record_consent(
        client=client, **{**_BASE_GRANT, "state": "revoked", "request_id": "r3"}
    )
    assert result is False


def test_record_consent_grant_writes_history_item(client):
    """Each write creates a history item.
    Mutant M1: if history Put is skipped, len(history) == 0."""
    record_consent(client=client, **_BASE_GRANT)
    history = consent_history(
        client=client, table_name=TABLE_NAME,
        subject_key="owner#DRV-001", purpose="insurance",
    )
    assert len(history) >= 1        # M1 caught
    assert history[0]["event"] == "granted"


def test_record_consent_revoke_also_writes_history_item(client):
    record_consent(client=client, **{**_BASE_GRANT, "request_id": "r1"})
    record_consent(
        client=client, **{**_BASE_GRANT, "state": "revoked", "request_id": "r2"}
    )
    history = consent_history(
        client=client, table_name=TABLE_NAME,
        subject_key="owner#DRV-001", purpose="insurance",
    )
    events = [h["event"] for h in history]
    assert "granted" in events
    assert "revoked" in events


# ---------------------------------------------------------------------------
# MUST 3: InvalidConsentInput raised before any write
# ---------------------------------------------------------------------------


def test_invalid_purpose_raises(client):
    with pytest.raises(InvalidConsentInput):
        record_consent(client=client, **{**_BASE_GRANT, "purpose": "unknown_purpose"})


def test_invalid_channel_raises(client):
    """Unknown channel raises before write.
    Mutant M3: if validation is skipped, no exception → test fails."""
    with pytest.raises(InvalidConsentInput):
        record_consent(client=client, **{**_BASE_GRANT, "channel": "pigeon_post"})


def test_invalid_state_raises(client):
    with pytest.raises(InvalidConsentInput):
        record_consent(client=client, **{**_BASE_GRANT, "state": "pending"})


def test_invalid_notice_version_no_v_prefix(client):
    with pytest.raises(InvalidConsentInput):
        record_consent(client=client, **{**_BASE_GRANT, "notice_version": "1.0"})


def test_invalid_notice_version_empty(client):
    with pytest.raises(InvalidConsentInput):
        record_consent(client=client, **{**_BASE_GRANT, "notice_version": ""})


def test_invalid_subject_key_bad_prefix(client):
    with pytest.raises(InvalidConsentInput):
        record_consent(client=client, **{**_BASE_GRANT, "subject_key": "user#DRV-001"})


def test_invalid_subject_key_id_has_spaces(client):
    with pytest.raises(InvalidConsentInput):
        record_consent(client=client, **{**_BASE_GRANT, "subject_key": "owner#has spaces"})


def test_invalid_subject_key_empty_prefix(client):
    with pytest.raises(InvalidConsentInput):
        record_consent(client=client, **{**_BASE_GRANT, "subject_key": "owner#"})


def test_current_item_exact_key_set_after_grant(client):
    """No free-text fields: current item has exactly the spec key set (no extras)."""
    record_consent(client=client, **_BASE_GRANT)
    raw = client.get_item(
        TableName=TABLE_NAME,
        Key={"pk": {"S": "subject#owner#DRV-001"}, "sk": {"S": "purpose#insurance"}},
    )["Item"]
    actual = set(raw.keys())
    expected = {
        "pk", "sk", "subject_key", "subject_type", "purpose", "state",
        "explicit", "notice_version", "channel", "granted_at", "updated_at",
    }
    assert actual == expected


def test_current_item_exact_key_set_after_revoke(client):
    """Revoked item has exactly the spec key set including revoked_at."""
    record_consent(client=client, **{**_BASE_GRANT, "request_id": "r1"})
    record_consent(
        client=client, **{**_BASE_GRANT, "state": "revoked", "request_id": "r2"}
    )
    raw = client.get_item(
        TableName=TABLE_NAME,
        Key={"pk": {"S": "subject#owner#DRV-001"}, "sk": {"S": "purpose#insurance"}},
    )["Item"]
    actual = set(raw.keys())
    expected = {
        "pk", "sk", "subject_key", "subject_type", "purpose", "state",
        "explicit", "notice_version", "channel", "granted_at", "revoked_at", "updated_at",
    }
    assert actual == expected


# ---------------------------------------------------------------------------
# MUST 4: load_consents (BatchGet + UnprocessedKeys loop) and consent_history
# ---------------------------------------------------------------------------


def test_load_consents_returns_consent_state_with_aware_datetime(client):
    record_consent(client=client, **_BASE_GRANT)
    result = load_consents(
        client=client, table_name=TABLE_NAME,
        subject_keys=["owner#DRV-001"], purpose="insurance",
    )
    assert "owner#DRV-001" in result
    cs = result["owner#DRV-001"]
    assert isinstance(cs, ConsentState)
    assert cs.state == "granted"
    assert cs.explicit is True
    assert cs.granted_at.tzinfo is not None        # aware datetime required


def test_load_consents_missing_key_absent(client):
    result = load_consents(
        client=client, table_name=TABLE_NAME,
        subject_keys=["owner#NO-SUCH"], purpose="insurance",
    )
    assert result == {}


def test_load_consents_multiple_subjects(client):
    """Exercise the batch path with > 1 key (covers UnprocessedKeys loop structure)."""
    for i in range(5):
        record_consent(
            client=client,
            **{
                **_BASE_GRANT,
                "subject_key": f"owner#DRV-{i:03d}",
                "purpose": "fleet_operations",
                "explicit": False,
                "channel": "fleet_agreement",
                "request_id": f"r-{i}",
            },
        )
    result = load_consents(
        client=client, table_name=TABLE_NAME,
        subject_keys=[f"owner#DRV-{i:03d}" for i in range(5)],
        purpose="fleet_operations",
    )
    assert len(result) == 5


def test_consent_history_filters_by_purpose(client):
    record_consent(
        client=client, **{**_BASE_GRANT, "purpose": "insurance", "request_id": "r1"}
    )
    record_consent(
        client=client,
        **{
            **_BASE_GRANT,
            "purpose": "fleet_operations",
            "explicit": False,
            "channel": "fleet_agreement",
            "request_id": "r2",
        },
    )
    insurance_hist = consent_history(
        client=client, table_name=TABLE_NAME,
        subject_key="owner#DRV-001", purpose="insurance",
    )
    assert len(insurance_hist) == 1
    assert insurance_hist[0]["event"] == "granted"
    # SK should contain insurance
    assert "insurance" in insurance_hist[0]["sk"]


def test_consent_history_no_purpose_returns_all(client):
    for purpose in ("insurance", "fleet_operations"):
        record_consent(
            client=client,
            **{
                **_BASE_GRANT,
                "purpose": purpose,
                "explicit": False if purpose == "fleet_operations" else True,
                "channel": "fleet_agreement" if purpose == "fleet_operations" else "companion_app",
                "request_id": f"r-{purpose}",
            },
        )
    all_hist = consent_history(
        client=client, table_name=TABLE_NAME,
        subject_key="owner#DRV-001", purpose=None,
    )
    assert len(all_hist) == 2


# ---------------------------------------------------------------------------
# MUST 5: register_owner + load_registry round-trip; audit item present
# ---------------------------------------------------------------------------


def test_register_owner_load_registry_round_trip(client):
    register_owner(
        client=client, table_name=TABLE_NAME,
        vin="VIN0000001", owner_id="DRV-001", actor=ACTOR, now=NOW, request_id=REQ,
    )
    result = load_registry(client=client, table_name=TABLE_NAME, vins=["VIN0000001"])
    assert result == {"VIN0000001": "DRV-001"}


def test_load_registry_missing_vin_absent(client):
    result = load_registry(client=client, table_name=TABLE_NAME, vins=["VIN-NOT-THERE"])
    assert result == {}


def test_load_registry_multiple_vins(client):
    for i in range(3):
        register_owner(
            client=client, table_name=TABLE_NAME,
            vin=f"VIN000000{i}", owner_id=f"DRV-{i:03d}",
            actor=ACTOR, now=NOW, request_id=f"r-{i}",
        )
    result = load_registry(
        client=client, table_name=TABLE_NAME,
        vins=[f"VIN000000{i}" for i in range(3)],
    )
    assert len(result) == 3
    assert result["VIN0000001"] == "DRV-001"


def test_register_owner_writes_audit_item(client):
    """Registry write must include an audit item in the same transaction."""
    register_owner(
        client=client, table_name=TABLE_NAME,
        vin="VIN0000001", owner_id="DRV-001", actor=ACTOR, now=NOW, request_id=REQ,
    )
    date = NOW.strftime("%Y-%m-%d")
    items = _query_audit(client, date)
    audit = next((i for i in items if i.get("action") == "register_owner"), None)
    assert audit is not None
    assert audit["actor"] == ACTOR
    assert audit["request_id"] == REQ


# ---------------------------------------------------------------------------
# MUST 3 (new): register_owner — VIN in audit, previous_owner_id, no-op, re-reg
# ---------------------------------------------------------------------------


def test_register_owner_audit_names_vin(client):
    """Audit item must carry the VIN.
    Mutant MB: if vin field is omitted, audit['vin'] is missing → KeyError."""
    register_owner(
        client=client, table_name=TABLE_NAME,
        vin="VIN0000002", owner_id="DRV-002", actor=ACTOR, now=NOW, request_id="r-vin",
    )
    date = NOW.strftime("%Y-%m-%d")
    items = _query_audit(client, date)
    audit = next((i for i in items if i.get("action") == "register_owner"), None)
    assert audit is not None
    assert audit["vin"] == "VIN0000002"          # MB caught


def test_register_owner_first_registration_no_previous_owner(client):
    """First registration: previous_owner_id is absent from the audit item."""
    register_owner(
        client=client, table_name=TABLE_NAME,
        vin="VIN0000003", owner_id="DRV-003", actor=ACTOR, now=NOW, request_id="r-first",
    )
    date = NOW.strftime("%Y-%m-%d")
    items = _query_audit(client, date)
    audit = next((i for i in items if i.get("action") == "register_owner"), None)
    assert audit is not None
    # previous_owner_id absent (dropped by _ser_item because None)
    assert audit.get("previous_owner_id") is None


def test_register_owner_same_owner_is_no_op(client):
    """Re-registering the same VIN to the same owner: no write, no second audit item.
    Mutant MC: if no-op check is removed, a second registry item + audit is written
    → audit item count > 1 → test fails."""
    register_owner(
        client=client, table_name=TABLE_NAME,
        vin="VIN0000004", owner_id="DRV-004", actor=ACTOR, now=NOW, request_id="r-noop-1",
    )
    register_owner(
        client=client, table_name=TABLE_NAME,
        vin="VIN0000004", owner_id="DRV-004", actor=ACTOR, now=NOW, request_id="r-noop-2",
    )
    date = NOW.strftime("%Y-%m-%d")
    items = _query_audit(client, date)
    # Only the first call should have written an audit item; second is a no-op
    reg_audits = [i for i in items if i.get("action") == "register_owner"]
    assert len(reg_audits) == 1                  # MC caught


def test_register_owner_different_owner_writes_and_audits_previous(client):
    """Re-registering to a different owner: writes and audit carries previous_owner_id."""
    t1 = datetime(2026, 11, 9, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 11, 9, 11, 0, 0, tzinfo=timezone.utc)
    register_owner(
        client=client, table_name=TABLE_NAME,
        vin="VIN0000005", owner_id="DRV-005", actor=ACTOR, now=t1, request_id="r-orig",
    )
    register_owner(
        client=client, table_name=TABLE_NAME,
        vin="VIN0000005", owner_id="DRV-006", actor=ACTOR, now=t2, request_id="r-new",
    )
    # Registry should now point to DRV-006
    result = load_registry(client=client, table_name=TABLE_NAME, vins=["VIN0000005"])
    assert result["VIN0000005"] == "DRV-006"
    # Second audit item carries previous_owner_id = DRV-005
    date = t2.strftime("%Y-%m-%d")
    items = _query_audit(client, date)
    second_audit = next(
        (i for i in items if i.get("action") == "register_owner" and i.get("subject_key") == "owner#DRV-006"),
        None,
    )
    assert second_audit is not None
    assert second_audit["previous_owner_id"] == "DRV-005"


# ---------------------------------------------------------------------------
# MUST 2 (new): consent audit item — before/after; R4 mutant
# ---------------------------------------------------------------------------


def test_record_consent_audit_item_exists_for_grant(client):
    """record_consent writes an audit item.
    Mutant R4: drop the audit Put → no audit item found → test fails."""
    record_consent(client=client, **_BASE_GRANT)
    date = NOW.strftime("%Y-%m-%d")
    items = _query_audit(client, date)
    audit = next((i for i in items if i.get("action") == "granted"), None)
    assert audit is not None, "consent audit item missing (R4 caught)"  # R4 caught


def test_record_consent_audit_before_none_state_on_new_grant(client):
    """Grant on a new record: before.state == 'none'.
    Mutant R4: no audit item → KeyError on before access → also caught."""
    record_consent(client=client, **_BASE_GRANT)
    date = NOW.strftime("%Y-%m-%d")
    items = _query_audit(client, date)
    audit = next((i for i in items if i.get("action") == "granted"), None)
    assert audit is not None
    assert audit["before"]["state"] == "none"    # R4 caught: no item means no before


def test_record_consent_audit_after_granted_state_on_new_grant(client):
    """Grant: after.state == 'granted' with correct explicit and notice_version."""
    record_consent(client=client, **_BASE_GRANT)
    date = NOW.strftime("%Y-%m-%d")
    items = _query_audit(client, date)
    audit = next((i for i in items if i.get("action") == "granted"), None)
    assert audit is not None
    after = audit["after"]
    assert after["state"] == "granted"
    assert after["explicit"] is True
    assert after["notice_version"] == "v1.0"


def test_record_consent_audit_before_granted_and_after_revoked(client):
    """Revoke: before.state == 'granted', after.state == 'revoked'."""
    t1 = datetime(2026, 11, 9, 11, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 11, 9, 12, 0, 0, tzinfo=timezone.utc)
    record_consent(client=client, **{**_BASE_GRANT, "now": t1, "request_id": "ra-g"})
    record_consent(
        client=client,
        **{**_BASE_GRANT, "state": "revoked", "now": t2, "request_id": "ra-r"},
    )
    date = t2.strftime("%Y-%m-%d")
    items = _query_audit(client, date)
    revoke_audit = next((i for i in items if i.get("action") == "revoked"), None)
    assert revoke_audit is not None
    assert revoke_audit["before"]["state"] == "granted"
    assert revoke_audit["after"]["state"] == "revoked"


# ---------------------------------------------------------------------------
# MUST 1 (new): effective_at on record_consent
# ---------------------------------------------------------------------------


def test_effective_at_grant_stored_in_granted_at(client):
    """effective_at given → stored granted_at uses effective_at, not now.
    Mutant MA: if effective_at is ignored, granted_at == _ts(now) ≠ effective_ts."""
    eff = datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    record_consent(client=client, **{**_BASE_GRANT, "effective_at": eff})
    raw = client.get_item(
        TableName=TABLE_NAME,
        Key={"pk": {"S": "subject#owner#DRV-001"}, "sk": {"S": "purpose#insurance"}},
    )["Item"]
    from boto3.dynamodb.types import TypeDeserializer as _TD
    item = {k: _TD().deserialize(v) for k, v in raw.items()}
    assert item["granted_at"].startswith("2025-01-01")   # MA caught


def test_effective_at_revoke_stored_in_revoked_at(client):
    """effective_at given on revoke → stored revoked_at uses effective_at."""
    eff_grant = datetime(2025, 1, 1, tzinfo=timezone.utc)
    eff_revoke = datetime(2025, 6, 1, tzinfo=timezone.utc)
    record_consent(
        client=client,
        **{**_BASE_GRANT, "request_id": "r-eg", "effective_at": eff_grant},
    )
    record_consent(
        client=client,
        **{
            **_BASE_GRANT,
            "state": "revoked",
            "request_id": "r-er",
            "effective_at": eff_revoke,
        },
    )
    states = load_consents(
        client=client, table_name=TABLE_NAME,
        subject_keys=["owner#DRV-001"], purpose="insurance",
    )
    cs = states["owner#DRV-001"]
    assert cs.revoked_at is not None
    assert cs.revoked_at.year == 2025 and cs.revoked_at.month == 6   # MA caught


def test_effective_at_history_at_uses_effective_at(client):
    """History item's at field uses effective_at when provided."""
    eff = datetime(2025, 3, 15, tzinfo=timezone.utc)
    record_consent(client=client, **{**_BASE_GRANT, "effective_at": eff})
    history = consent_history(
        client=client, table_name=TABLE_NAME,
        subject_key="owner#DRV-001", purpose="insurance",
    )
    assert len(history) == 1
    assert history[0]["at"].startswith("2025-03-15")     # MA: at uses effective_at


def test_effective_at_audit_at_uses_real_now(client):
    """Audit item's at field is real now, not effective_at."""
    eff = datetime(2025, 3, 15, tzinfo=timezone.utc)
    record_consent(client=client, **{**_BASE_GRANT, "effective_at": eff})
    date = NOW.strftime("%Y-%m-%d")
    items = _query_audit(client, date)
    audit = next((i for i in items if i.get("action") == "granted"), None)
    assert audit is not None
    assert audit["at"].startswith("2026-11-09")          # audit keeps real now


def test_effective_at_naive_raises(client):
    """Naive effective_at must raise InvalidConsentInput before any I/O."""
    naive = datetime(2025, 1, 1, 0, 0, 0)  # no tzinfo
    with pytest.raises(InvalidConsentInput, match="timezone-aware"):
        record_consent(client=client, **{**_BASE_GRANT, "effective_at": naive})


def test_effective_at_after_now_raises(client):
    """effective_at after now must raise InvalidConsentInput."""
    future = datetime(2027, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(InvalidConsentInput):
        record_consent(client=client, **{**_BASE_GRANT, "effective_at": future})


# ---------------------------------------------------------------------------
# MUST 4 (new): create_dsr writes audit item in same transaction
# ---------------------------------------------------------------------------


def test_create_dsr_writes_audit_item_in_same_transaction(client):
    """create_dsr must write an audit item atomically with the DSR.
    Verified: if the audit Put is removed, the query returns 0 audit items."""
    r = datetime(2026, 11, 1, tzinfo=timezone.utc)
    create_dsr(
        client=client, table_name=TABLE_NAME,
        request_type="access", regime="ccpa",
        subject_key="owner#DRV-001", received_at=r, state="received",
        actor=ACTOR, now=NOW, request_id="dsr-audit-chk",
    )
    date = NOW.strftime("%Y-%m-%d")
    items = _query_audit(client, date)
    dsr_audit = next((i for i in items if i.get("action") == "create_dsr"), None)
    assert dsr_audit is not None
    assert dsr_audit["dsr_id"] == "dsr-audit-chk"
    assert dsr_audit["subject_key"] == "owner#DRV-001"
    assert dsr_audit["actor"] == ACTOR


# ---------------------------------------------------------------------------
# MUST 6: DSR due_date + create_dsr / list_dsr round-trip
# ---------------------------------------------------------------------------


def test_due_date_ccpa_is_45_days():
    """Jan 1 + 45 days = Feb 15."""
    d = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert due_date("ccpa", d) == datetime(2026, 2, 15, tzinfo=timezone.utc)


def test_due_date_gdpr_clamps_to_month_end():
    """Jan 31 + 1 calendar month = Feb 28 (non-leap).
    Mutant M4: +30 days → Mar 2, not Feb 28 → test fails."""
    d = datetime(2026, 1, 31, tzinfo=timezone.utc)
    assert due_date("gdpr", d) == datetime(2026, 2, 28, tzinfo=timezone.utc)


def test_due_date_gdpr_non_clamped():
    d = datetime(2026, 1, 15, tzinfo=timezone.utc)
    assert due_date("gdpr", d) == datetime(2026, 2, 15, tzinfo=timezone.utc)


def test_due_date_gdpr_year_rollover():
    d = datetime(2026, 12, 15, tzinfo=timezone.utc)
    assert due_date("gdpr", d) == datetime(2027, 1, 15, tzinfo=timezone.utc)


def test_due_date_unknown_regime_raises():
    with pytest.raises(InvalidConsentInput):
        due_date("unknown", datetime(2026, 1, 1, tzinfo=timezone.utc))


def test_create_dsr_list_dsr_round_trip_newest_first(client):
    r1 = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
    r2 = datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc)
    create_dsr(
        client=client, table_name=TABLE_NAME,
        request_type="access", regime="ccpa",
        subject_key="owner#DRV-001", received_at=r1, state="received",
        actor=ACTOR, now=NOW, request_id="dsr-001",
    )
    create_dsr(
        client=client, table_name=TABLE_NAME,
        request_type="deletion", regime="gdpr",
        subject_key="fleet#my-fleet", received_at=r2, state="received",
        actor=ACTOR, now=NOW, request_id="dsr-002",
    )
    rows = list_dsr(client=client, table_name=TABLE_NAME)
    assert len(rows) == 2
    assert rows[0]["dsr_id"] == "dsr-002"   # newest r2 first
    assert rows[1]["dsr_id"] == "dsr-001"


def test_create_dsr_return_has_expected_fields(client):
    r = datetime(2026, 11, 1, tzinfo=timezone.utc)
    item = create_dsr(
        client=client, table_name=TABLE_NAME,
        request_type="opt_out_of_sharing", regime="ccpa",
        subject_key="owner#DRV-001", received_at=r, state="received",
        actor=ACTOR, now=NOW, request_id="dsr-x",
    )
    assert item["dsr_id"] == "dsr-x"
    assert item["regime"] == "ccpa"
    assert item["request_type"] == "opt_out_of_sharing"
    assert "due_at" in item


# ---------------------------------------------------------------------------
# MUST 7: consent_table_name raises when CONSENT_TABLE_NAME unset
# ---------------------------------------------------------------------------


def test_consent_table_name_raises_when_unset():
    backup = os.environ.pop("CONSENT_TABLE_NAME", None)
    try:
        with pytest.raises(RuntimeError):
            consent_table_name()
    finally:
        if backup is not None:
            os.environ["CONSENT_TABLE_NAME"] = backup


def test_consent_table_name_returns_env_value():
    os.environ["CONSENT_TABLE_NAME"] = "my-table"
    try:
        assert consent_table_name() == "my-table"
    finally:
        del os.environ["CONSENT_TABLE_NAME"]
