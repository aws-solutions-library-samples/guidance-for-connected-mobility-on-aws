# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for admin_grants/handler.py — spec 2026-11-09-cs-data-products T3.3.

Test matrix (from task description):
  403 without group                           TestAuthorization
  preview writes nothing                       TestPreview
  confirm+matching count writes grant+audit    TestConfirmGrant
  mismatch 409 writes nothing                  TestCountMismatch
  revoke                                       TestRevoke
  fleet grant covers members, resolves ref     TestFleetGrant
  each state filter                            TestStateFilters
  held_by and consent_state                    TestHeldByAndConsent
  response key sets pinned EXACTLY             TestResponseKeysPinned

Mutations tried and caught (see bottom of file).
"""
from __future__ import annotations

import json
import os
import sys

import boto3
import pytest

_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

import admin_grants.handler as h  # noqa: E402
from admin_grants.tests.conftest import (  # noqa: E402
    CONSUMER_ID, FLEET_ID, FLEET_REF, FLEET_TYPE, GRANTS_TABLE, LABEL,
    PRODUCT_ID, PRODUCT_PURPOSE, PROFILES_TABLE, SUBS_TABLE,
    CONSENT_TABLE, VIN1, VIN2, SUB_ID,
    get_event, post_event,
)

# ---------------------------------------------------------------------------
# Expected key sets (D12 allowlist — pinned here so any future leak fails a test)
# ---------------------------------------------------------------------------

_ROW_KEYS = frozenset({
    "grant_ref", "target_type", "vin", "fleet_ref", "fleet_type",
    "vehicle_count", "product_id", "state", "held_by",
    "granted_at", "expires_at", "revoked_at", "consent_state",
})
_HELD_BY_KEYS = frozenset({"subscription_id", "subscriber_label"})
_PREVIEW_KEYS = frozenset({"planned", "unchanged", "effect"})
_CONFIRM_KEYS = frozenset({"planned", "written", "unchanged", "effect"})
_EFFECT_KEYS = frozenset({"enrolled_vins_changed", "subscriptions"})

VIN_REVOKED = "REVK0000000000001"
VIN_UNCLAIMED = VIN2
SUB_LABEL = LABEL


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _body(resp: dict) -> dict:
    return json.loads(resp["body"])


def _put_grant(client, *, grant_key, product_id=PRODUCT_ID, state="granted",
               target_type="vin", granted_by="admin@example.com",
               granted_at="2026-11-01T00:00:00.000Z", revoked_at=None,
               expires_at=None, covered_owners=None, owner_fingerprint=None):
    item: dict = {
        "grant_key": {"S": grant_key},
        "product_id": {"S": product_id},
        "state": {"S": state},
        "target_type": {"S": target_type},
        "granted_at": {"S": granted_at},
        "granted_by": {"S": granted_by},
        "updated_at": {"S": granted_at},
        "request_id": {"S": "seed-001"},
    }
    if revoked_at:
        item["revoked_at"] = {"S": revoked_at}
        item["revoked_by"] = {"S": "admin@example.com"}
    if expires_at:
        item["expires_at"] = {"S": expires_at}
    if owner_fingerprint:
        item["owner_fingerprint"] = {"S": owner_fingerprint}
    if covered_owners is not None:
        item["covered_owners"] = {"M": {k: {"S": v} for k, v in covered_owners.items()}}
    client.put_item(TableName=GRANTS_TABLE, Item=item)


def _put_subscription(client, *, subscription_id=SUB_ID, consumer_id=CONSUMER_ID,
                      product_id=PRODUCT_ID, state="active", vins=None,
                      recipient_category=None):
    item: dict = {
        "subscription_id": {"S": subscription_id},
        "consumer_id": {"S": consumer_id},
        "product_id": {"S": product_id},
        "state": {"S": state},
    }
    if recipient_category:
        item["recipient_category"] = {"S": recipient_category}
    if vins:
        item["vehicle_scope"] = {"SS": list(vins)}
    client.put_item(TableName=SUBS_TABLE, Item=item)


def _put_consent(client, *, subject_key, purpose=PRODUCT_PURPOSE, state="granted",
                 explicit=False):
    item = {
        "pk": {"S": f"subject#{subject_key}"},
        "sk": {"S": f"purpose#{purpose}"},
        "subject_key": {"S": subject_key},
        "subject_type": {"S": "fleet_customer" if subject_key.startswith("fleet#") else "owner"},
        "purpose": {"S": purpose},
        "state": {"S": state},
        "explicit": {"BOOL": explicit},
        "notice_version": {"S": "v1.0"},
        "channel": {"S": "fleet_agreement"},
        "granted_at": {"S": "2026-11-01T00:00:00.000Z"},
        "updated_at": {"S": "2026-11-01T00:00:00.000Z"},
    }
    if state == "revoked":
        item["revoked_at"] = {"S": "2026-11-05T00:00:00.000Z"}
    client.put_item(TableName=CONSENT_TABLE, Item=item)


# ---------------------------------------------------------------------------
# TestAuthorization
# ---------------------------------------------------------------------------


class TestAuthorization:
    """403 when caller is not in connected-services group."""

    def test_get_no_group_returns_403(self, ddb):
        resp = h.handler(get_event(product=PRODUCT_ID, groups=()), None)
        assert resp["statusCode"] == 403
        assert json.loads(resp["body"])["error"] == "Forbidden"

    def test_post_grant_no_group_returns_403(self, ddb):
        ev = post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]}, groups=())
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 403

    def test_post_revoke_no_group_returns_403(self, ddb):
        ev = post_event(
            body={"product_id": PRODUCT_ID, "vins": [VIN1]},
            resource="/admin/grants/revoke",
            groups=(),
        )
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 403

    def test_wrong_group_returns_403(self, ddb):
        resp = h.handler(get_event(product=PRODUCT_ID, groups=("subscriber",)), None)
        assert resp["statusCode"] == 403

    def test_operator_group_admitted(self, ddb):
        resp = h.handler(get_event(product=PRODUCT_ID, groups=("connected-services",)), None)
        assert resp["statusCode"] == 200


# ---------------------------------------------------------------------------
# TestPreview
# ---------------------------------------------------------------------------


class TestPreview:
    """Without confirm:true the handler runs dry_run and writes nothing."""

    def test_preview_returns_200_no_write(self, ddb):
        ev = post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1], "confirm": False})
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 200
        body = _body(resp)
        # Preview response has planned, unchanged, effect — NOT written
        assert set(body.keys()) == _PREVIEW_KEYS
        assert body["planned"] == 1
        assert body["unchanged"] == 0
        assert set(body["effect"].keys()) == _EFFECT_KEYS

    def test_preview_does_not_write_to_ddb(self, ddb):
        ev = post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]})
        h.handler(ev, None)
        # Grant table must be empty (no confirm=True)
        result = ddb.query(
            TableName=GRANTS_TABLE,
            IndexName="product-index",
            KeyConditionExpression="product_id = :pid",
            ExpressionAttributeValues={":pid": {"S": PRODUCT_ID}},
        )
        assert len(result.get("Items", [])) == 0

    def test_preview_existing_active_grant_counts_unchanged(self, ddb):
        # Active grant whose ownership record matches VIN1's current facts.
        _put_grant(ddb, grant_key=f"vin#{VIN1}",
                   owner_fingerprint="CUST-001|fleet#demo-lastmile-delivery")
        ev = post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]})
        resp = h.handler(ev, None)
        body = _body(resp)
        assert body["planned"] == 0
        assert body["unchanged"] == 1

    def test_revoke_preview_does_not_write(self, ddb):
        _put_grant(ddb, grant_key=f"vin#{VIN1}")
        ev = post_event(
            body={"product_id": PRODUCT_ID, "vins": [VIN1]},
            resource="/admin/grants/revoke",
        )
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 200
        body = _body(resp)
        assert set(body.keys()) == _PREVIEW_KEYS
        # Verify grant is still active in DDB
        item = ddb.get_item(
            TableName=GRANTS_TABLE,
            Key={"grant_key": {"S": f"vin#{VIN1}"}, "product_id": {"S": PRODUCT_ID}},
        ).get("Item", {})
        assert item.get("state", {}).get("S") == "granted"


# ---------------------------------------------------------------------------
# TestConfirmGrant
# ---------------------------------------------------------------------------


class TestConfirmGrant:
    """confirm:true + matching expected_count writes the grant and an audit row."""

    def test_confirm_writes_grant(self, ddb):
        ev = post_event(body={
            "product_id": PRODUCT_ID,
            "vins": [VIN1],
            "confirm": True,
            "expected_count": 1,
        })
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 200
        body = _body(resp)
        assert set(body.keys()) == _CONFIRM_KEYS
        assert body["planned"] == 1
        assert body["written"] == 1
        assert body["unchanged"] == 0
        # Verify the grant row in DDB
        item = ddb.get_item(
            TableName=GRANTS_TABLE,
            Key={"grant_key": {"S": f"vin#{VIN1}"}, "product_id": {"S": PRODUCT_ID}},
        ).get("Item", {})
        assert item["state"]["S"] == "granted"

    def test_confirm_writes_audit_row(self, ddb):
        ev = post_event(body={
            "product_id": PRODUCT_ID,
            "vins": [VIN1],
            "confirm": True,
            "expected_count": 1,
        })
        h.handler(ev, None)
        # Audit rows have PK starting with "audit#"
        result = ddb.scan(
            TableName=GRANTS_TABLE,
            FilterExpression="begins_with(grant_key, :prefix)",
            ExpressionAttributeValues={":prefix": {"S": "audit#"}},
        )
        assert len(result.get("Items", [])) >= 1

    def test_confirm_required_fields(self, ddb):
        """confirm:true without expected_count → 400."""
        ev = post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1], "confirm": True})
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 400
        assert "expected_count" in _body(resp)["error"]

    def test_second_confirm_is_unchanged(self, ddb):
        """Re-granting an already-active grant reports unchanged=1, written=0."""
        _put_grant(ddb, grant_key=f"vin#{VIN1}",
                   owner_fingerprint="CUST-001|fleet#demo-lastmile-delivery")
        ev = post_event(body={
            "product_id": PRODUCT_ID,
            "vins": [VIN1],
            "confirm": True,
            "expected_count": 0,  # expected 0 changes (all unchanged)
        })
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 200
        body = _body(resp)
        assert body["unchanged"] == 1
        assert body["written"] == 0


# ---------------------------------------------------------------------------
# TestCountMismatch
# ---------------------------------------------------------------------------


class TestCountMismatch:
    """Wrong expected_count returns 409 and writes nothing."""

    def test_mismatch_returns_409(self, ddb):
        ev = post_event(body={
            "product_id": PRODUCT_ID,
            "vins": [VIN1],
            "confirm": True,
            "expected_count": 5,  # wrong — actual is 1
        })
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 409
        body = _body(resp)
        assert body["error"] == "count_changed"
        assert body["planned"] == 1

    def test_mismatch_writes_nothing(self, ddb):
        ev = post_event(body={
            "product_id": PRODUCT_ID,
            "vins": [VIN1],
            "confirm": True,
            "expected_count": 5,
        })
        h.handler(ev, None)
        result = ddb.query(
            TableName=GRANTS_TABLE,
            IndexName="product-index",
            KeyConditionExpression="product_id = :pid",
            ExpressionAttributeValues={":pid": {"S": PRODUCT_ID}},
        )
        grant_items = [
            i for i in result.get("Items", [])
            if not i.get("grant_key", {}).get("S", "").startswith("audit#")
        ]
        assert len(grant_items) == 0

    def test_revoke_mismatch_returns_409(self, ddb):
        _put_grant(ddb, grant_key=f"vin#{VIN1}")
        ev = post_event(
            body={"product_id": PRODUCT_ID, "vins": [VIN1], "confirm": True, "expected_count": 0},
            resource="/admin/grants/revoke",
        )
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 409
        assert _body(resp)["error"] == "count_changed"


# ---------------------------------------------------------------------------
# TestRevoke
# ---------------------------------------------------------------------------


class TestRevoke:
    """POST /admin/grants/revoke revokes an active grant."""

    def test_revoke_confirm_sets_state_revoked(self, ddb):
        _put_grant(ddb, grant_key=f"vin#{VIN1}")
        ev = post_event(
            body={"product_id": PRODUCT_ID, "vins": [VIN1], "confirm": True, "expected_count": 1},
            resource="/admin/grants/revoke",
        )
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 200
        body = _body(resp)
        assert set(body.keys()) == _CONFIRM_KEYS
        assert body["written"] == 1
        item = ddb.get_item(
            TableName=GRANTS_TABLE,
            Key={"grant_key": {"S": f"vin#{VIN1}"}, "product_id": {"S": PRODUCT_ID}},
        ).get("Item", {})
        assert item["state"]["S"] == "revoked"
        assert "revoked_at" in item

    def test_revoke_already_revoked_is_unchanged(self, ddb):
        _put_grant(ddb, grant_key=f"vin#{VIN1}", state="revoked",
                   revoked_at="2026-11-02T00:00:00.000Z")
        ev = post_event(
            body={"product_id": PRODUCT_ID, "vins": [VIN1], "confirm": True, "expected_count": 0},
            resource="/admin/grants/revoke",
        )
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 200
        assert _body(resp)["unchanged"] == 1


# ---------------------------------------------------------------------------
# TestFleetGrant
# ---------------------------------------------------------------------------


class TestFleetGrant:
    """Fleet grant: covers fleet members, uses obfuscated fleet_ref, no fleetId."""

    def test_fleet_grant_preview(self, ddb):
        ev = post_event(body={"product_id": PRODUCT_ID, "fleet_ref": FLEET_REF})
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 200
        body = _body(resp)
        # fleet has 2 vehicles (VIN1, VIN2) so planned=1 (one fleet grant)
        assert body["planned"] == 1

    def test_fleet_grant_confirm_writes_one_row(self, ddb):
        ev = post_event(body={
            "product_id": PRODUCT_ID,
            "fleet_ref": FLEET_REF,
            "confirm": True,
            "expected_count": 2,  # fleet has VIN1 and VIN2 → 2 members
        })
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 200
        item = ddb.get_item(
            TableName=GRANTS_TABLE,
            Key={"grant_key": {"S": f"fleet#{FLEET_ID}"}, "product_id": {"S": PRODUCT_ID}},
        ).get("Item", {})
        assert item["state"]["S"] == "granted"
        assert item["target_type"]["S"] == "fleet"
        # covered_owners must contain the fleet member VINs (decisions.md item 2)
        covered = item["covered_owners"]["M"]
        assert VIN1 in covered
        assert VIN2 in covered

    def test_fleet_grant_list_shows_obfuscated_fleet_ref(self, ddb):
        _put_grant(
            ddb,
            grant_key=f"fleet#{FLEET_ID}",
            target_type="fleet",
            covered_owners={VIN1: "CUST-001", VIN2: "-"},
        )
        resp = h.handler(get_event(product=PRODUCT_ID), None)
        rows = _body(resp)["rows"]
        fleet_rows = [r for r in rows if r["target_type"] == "fleet"]
        assert len(fleet_rows) == 1
        row = fleet_rows[0]
        # grant_ref uses obfuscated fleet_ref, never the raw fleetId
        assert row["grant_ref"] == f"fleet#{FLEET_REF}"
        assert row["fleet_ref"] == FLEET_REF
        assert row["fleet_type"] == FLEET_TYPE
        assert row["vin"] is None
        # D12: no raw fleetId in any key
        assert "fleetId" not in row
        assert FLEET_ID not in json.dumps(row)

    def test_fleet_grant_vehicle_count(self, ddb):
        _put_grant(
            ddb,
            grant_key=f"fleet#{FLEET_ID}",
            target_type="fleet",
            covered_owners={VIN1: "CUST-001", VIN2: "-"},
        )
        resp = h.handler(get_event(product=PRODUCT_ID), None)
        rows = _body(resp)["rows"]
        fleet_rows = [r for r in rows if r["target_type"] == "fleet"]
        assert fleet_rows[0]["vehicle_count"] == 2

    def test_unknown_fleet_ref_returns_404(self, ddb):
        ev = post_event(body={"product_id": PRODUCT_ID, "fleet_ref": "flt_unknown000"})
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 404


# ---------------------------------------------------------------------------
# TestStateFilters
# ---------------------------------------------------------------------------


class TestStateFilters:
    """GET ?state= filters: enrolled, unclaimed, granted, revoked."""

    def _seed(self, ddb):
        # VIN1: active grant, VIN1 in subscription → enrolled
        _put_grant(ddb, grant_key=f"vin#{VIN1}")
        _put_subscription(ddb, vins=[VIN1])
        # VIN2: active grant, VIN2 NOT in subscription → unclaimed
        _put_grant(ddb, grant_key=f"vin#{VIN2}")
        # VIN_REVOKED: revoked grant
        _put_grant(ddb, grant_key=f"vin#{VIN_REVOKED}", state="revoked",
                   revoked_at="2026-11-02T00:00:00.000Z")
        # FLEET: active fleet grant → granted
        _put_grant(
            ddb,
            grant_key=f"fleet#{FLEET_ID}",
            target_type="fleet",
            covered_owners={VIN1: "CUST-001"},
        )

    def test_all_states_returned_without_filter(self, ddb):
        self._seed(ddb)
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        states = {r["state"] for r in rows}
        assert states == {"enrolled", "unclaimed", "revoked", "granted"}

    def test_filter_enrolled(self, ddb):
        self._seed(ddb)
        rows = _body(h.handler(get_event(product=PRODUCT_ID, state="enrolled"), None))["rows"]
        assert len(rows) == 1
        assert rows[0]["vin"] == VIN1

    def test_filter_unclaimed(self, ddb):
        self._seed(ddb)
        rows = _body(h.handler(get_event(product=PRODUCT_ID, state="unclaimed"), None))["rows"]
        assert len(rows) == 1
        assert rows[0]["vin"] == VIN2

    def test_filter_revoked(self, ddb):
        self._seed(ddb)
        rows = _body(h.handler(get_event(product=PRODUCT_ID, state="revoked"), None))["rows"]
        assert len(rows) == 1
        assert rows[0]["vin"] == VIN_REVOKED

    def test_filter_granted(self, ddb):
        self._seed(ddb)
        rows = _body(h.handler(get_event(product=PRODUCT_ID, state="granted"), None))["rows"]
        assert len(rows) == 1
        assert rows[0]["target_type"] == "fleet"

    def test_filter_fleet_ref(self, ddb):
        # VIN1 and VIN2 are both in FLEET_ID so their VIN-grant rows also carry
        # fleet_ref=FLEET_REF.  Fleet grant adds one more row.  VIN_REVOKED has
        # no vehicle row → fleet_ref=None → excluded by the filter.
        self._seed(ddb)
        rows = _body(
            h.handler(get_event(product=PRODUCT_ID, fleet_ref=FLEET_REF), None)
        )["rows"]
        assert all(r["fleet_ref"] == FLEET_REF for r in rows)
        assert len(rows) == 3  # VIN1 grant + VIN2 grant + fleet grant
        target_types = {r["target_type"] for r in rows}
        assert "fleet" in target_types  # fleet grant present
        assert "vin" in target_types    # VIN grants for fleet members present


# ---------------------------------------------------------------------------
# TestHeldByAndConsent
# ---------------------------------------------------------------------------


class TestHeldByAndConsent:
    """held_by and consent_state on GET rows."""

    def test_vin_grant_held_by_subscription(self, ddb):
        _put_grant(ddb, grant_key=f"vin#{VIN1}")
        _put_subscription(ddb, vins=[VIN1])
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        assert len(rows) == 1
        hb = rows[0]["held_by"]
        assert len(hb) == 1
        assert hb[0]["subscription_id"] == SUB_ID
        assert hb[0]["subscriber_label"] == LABEL

    def test_vin_grant_not_held_empty_list(self, ddb):
        _put_grant(ddb, grant_key=f"vin#{VIN1}")
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        assert rows[0]["held_by"] == []

    def test_consent_state_granted(self, ddb):
        _put_grant(ddb, grant_key=f"fleet#{FLEET_ID}", target_type="fleet",
                   covered_owners={VIN1: "CUST-001|fleet#demo-lastmile-delivery"})
        # charging-sessions-v1 needs explicit consent; supply explicit=True
        _put_consent(ddb, subject_key=f"fleet#{FLEET_ID}", state="granted", explicit=True)
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        assert rows[0]["consent_state"] == "granted"

    def test_consent_state_revoked(self, ddb):
        _put_grant(ddb, grant_key=f"fleet#{FLEET_ID}", target_type="fleet",
                   covered_owners={VIN1: "CUST-001"})
        _put_consent(ddb, subject_key=f"fleet#{FLEET_ID}", state="revoked")
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        assert rows[0]["consent_state"] == "revoked"

    def test_consent_state_none_when_no_record(self, ddb):
        _put_grant(ddb, grant_key=f"vin#{VIN1}")
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        # VIN1 has fleet subject; no consent record in table → "none"
        assert rows[0]["consent_state"] == "none"

    def test_fleet_grant_held_by_subscription_via_member_vin(self, ddb):
        _put_grant(ddb, grant_key=f"fleet#{FLEET_ID}", target_type="fleet",
                   covered_owners={VIN1: "CUST-001", VIN2: "-"})
        _put_subscription(ddb, vins=[VIN1])
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        fleet_rows = [r for r in rows if r["target_type"] == "fleet"]
        hb = fleet_rows[0]["held_by"]
        assert len(hb) == 1
        assert hb[0]["subscription_id"] == SUB_ID

    def test_held_by_subscriber_label_is_generic(self, ddb):
        """subscriber_label must not be an email address (D12)."""
        _put_grant(ddb, grant_key=f"vin#{VIN1}")
        _put_subscription(ddb, vins=[VIN1])
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        label = rows[0]["held_by"][0]["subscriber_label"]
        assert "@" not in label, "subscriber email must never appear in held_by"


# ---------------------------------------------------------------------------
# TestResponseKeysPinned
# ---------------------------------------------------------------------------


class TestResponseKeysPinned:
    """D12: row key sets are exact; no fleetId, fleet_name, driverId, email."""

    def test_vin_grant_row_keys_exact(self, ddb):
        _put_grant(ddb, grant_key=f"vin#{VIN1}")
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        assert len(rows) == 1
        assert set(rows[0].keys()) == _ROW_KEYS

    def test_operator_identity_never_on_the_wire(self, ddb):
        """Security review g5 c1 W1: who granted or revoked stays in the table and the
        audit items. A write by the caller, then the list, a preview and a revoke:
        no response body names an operator (stored `granted_by`/`revoked_by` or the
        caller's own email), while the stored row still records the actor."""
        _put_grant(ddb, grant_key=f"vin#{VIN2}", state="revoked",
                   revoked_at="2026-11-02T00:00:00.000Z",
                   granted_by="other-op@example.com")
        _put_grant(ddb, grant_key=f"fleet#{FLEET_ID}", target_type="fleet",
                   covered_owners={VIN1: "CUST-001"})
        confirm = h.handler(post_event(body={
            "product_id": PRODUCT_ID, "vins": [VIN1],
            "confirm": True, "expected_count": 1,
        }), None)
        assert confirm["statusCode"] == 200
        stored = ddb.get_item(
            TableName=GRANTS_TABLE,
            Key={"grant_key": {"S": f"vin#{VIN1}"}, "product_id": {"S": PRODUCT_ID}},
        )["Item"]
        assert stored["granted_by"]["S"] == "operator@example.com"
        listed = h.handler(get_event(product=PRODUCT_ID), None)
        states = {r["state"] for r in _body(listed)["rows"]}
        assert "revoked" in states and len(_body(listed)["rows"]) == 3
        preview = h.handler(post_event(body={
            "product_id": PRODUCT_ID, "vins": [VIN1]},
            resource="/admin/grants/revoke"), None)
        assert preview["statusCode"] == 200
        for resp in (confirm, listed, preview):
            text = resp["body"]
            for who in ("operator@example.com", "other-op@example.com",
                        "admin@example.com"):
                assert who not in text
            assert "granted_by" not in text and "revoked_by" not in text

    def test_fleet_grant_row_keys_exact(self, ddb):
        _put_grant(ddb, grant_key=f"fleet#{FLEET_ID}", target_type="fleet",
                   covered_owners={VIN1: "CUST-001"})
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        fleet_rows = [r for r in rows if r["target_type"] == "fleet"]
        assert set(fleet_rows[0].keys()) == _ROW_KEYS

    def test_held_by_keys_exact(self, ddb):
        _put_grant(ddb, grant_key=f"vin#{VIN1}")
        _put_subscription(ddb, vins=[VIN1])
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        hb = rows[0]["held_by"]
        assert len(hb) == 1
        assert set(hb[0].keys()) == _HELD_BY_KEYS

    def test_no_fleetid_key_in_row(self, ddb):
        _put_grant(ddb, grant_key=f"fleet#{FLEET_ID}", target_type="fleet",
                   covered_owners={VIN1: "CUST-001"})
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        body_str = json.dumps(rows)
        assert "fleetId" not in body_str
        # Also raw fleetId value must not appear in response
        assert FLEET_ID not in body_str

    def test_no_fleet_name_in_row(self, ddb):
        """fleetName is seeded in DDB but must not be in response."""
        _put_grant(ddb, grant_key=f"fleet#{FLEET_ID}", target_type="fleet",
                   covered_owners={VIN1: "CUST-001"})
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        body_str = json.dumps(rows)
        assert "Last Mile Delivery (internal)" not in body_str

    def test_no_driver_fields_in_row(self, ddb):
        _put_grant(ddb, grant_key=f"vin#{VIN1}")
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        body_str = json.dumps(rows)
        assert "driverId" not in body_str
        assert "driverName" not in body_str

    def test_no_subscriber_email_in_held_by(self, ddb):
        _put_grant(ddb, grant_key=f"vin#{VIN1}")
        _put_subscription(ddb, vins=[VIN1])
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        hb_str = json.dumps(rows[0]["held_by"])
        assert "@" not in hb_str

    def test_preview_response_keys_exact(self, ddb):
        ev = post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]})
        body = _body(h.handler(ev, None))
        assert set(body.keys()) == _PREVIEW_KEYS
        assert set(body["effect"].keys()) == _EFFECT_KEYS

    def test_confirm_response_keys_exact(self, ddb):
        ev = post_event(body={
            "product_id": PRODUCT_ID, "vins": [VIN1], "confirm": True, "expected_count": 1,
        })
        body = _body(h.handler(ev, None))
        assert set(body.keys()) == _CONFIRM_KEYS
        assert set(body["effect"].keys()) == _EFFECT_KEYS


# ---------------------------------------------------------------------------
# TestUnknownProduct
# ---------------------------------------------------------------------------


class TestUnknownProduct:
    def test_get_unknown_product_returns_404(self, ddb):
        resp = h.handler(get_event(product="does-not-exist-v1"), None)
        assert resp["statusCode"] == 404

    def test_post_unknown_product_returns_404(self, ddb):
        ev = post_event(body={"product_id": "does-not-exist-v1", "vins": [VIN1]})
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 404


# ---------------------------------------------------------------------------
# TestValidation
# ---------------------------------------------------------------------------


class TestValidation:
    def test_vins_over_500_returns_400(self, ddb):
        ev = post_event(body={
            "product_id": PRODUCT_ID,
            "vins": [f"VIN{i:017d}" for i in range(501)],
        })
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 400
        assert "500" in _body(resp)["error"]

    def test_both_vins_and_fleet_ref_returns_400(self, ddb):
        ev = post_event(body={
            "product_id": PRODUCT_ID, "vins": [VIN1], "fleet_ref": FLEET_REF,
        })
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 400

    def test_no_target_returns_400(self, ddb):
        ev = post_event(body={"product_id": PRODUCT_ID})
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 400

    def test_effect_enrolled_vins(self, ddb):
        _put_subscription(ddb, vins=[VIN1], recipient_category="fleet_platform")
        _put_consent(ddb, subject_key=f"fleet#{FLEET_ID}", state="granted", explicit=True)
        ev = post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]})
        body = _body(h.handler(ev, None))
        assert VIN1 in body["effect"]["enrolled_vins_changed"]
        assert SUB_ID in body["effect"]["subscriptions"]

    # M1: VIN pattern check (^[A-HJ-NPR-Z0-9]{17}$)
    def test_malformed_vin_returns_400(self, ddb):
        ev = post_event(body={"product_id": PRODUCT_ID, "vins": ["BAD-VIN-SHORT"]})
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 400
        assert "malformed_vins" in _body(resp)["error"]

    def test_vin_with_i_o_q_returns_400(self, ddb):
        """Digits I, O, Q are excluded from VINs."""
        ev = post_event(body={"product_id": PRODUCT_ID, "vins": ["IIII00000000IIIII"]})
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 400

    def test_unresolved_vin_listed_not_granted(self, ddb):
        """A well-formed VIN not in the vehicles table → unresolved_vins, not granted."""
        valid_format = "ABCDE0000000ABCDE"
        ev = post_event(body={"product_id": PRODUCT_ID, "vins": [valid_format]})
        body = _body(h.handler(ev, None))
        assert valid_format in body["unresolved_vins"]
        # Nothing planned (unresolved VIN not granted)
        assert body["planned"] == 0

    def test_unresolved_vin_in_confirm_response(self, ddb):
        """Unresolved VINs appear in the confirm response too."""
        valid_format = "ABCDE0000000ABCDE"
        ev = post_event(body={
            "product_id": PRODUCT_ID, "vins": [valid_format],
            "confirm": True, "expected_count": 0,
        })
        body = _body(h.handler(ev, None))
        assert valid_format in body["unresolved_vins"]

    # M1: expires_at validation
    def test_expires_at_naive_returns_400(self, ddb):
        """Naive (no timezone) expires_at must be rejected."""
        ev = post_event(body={
            "product_id": PRODUCT_ID, "vins": [VIN1],
            "expires_at": "2030-01-01T00:00:00",  # no tz
        })
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 400
        assert "expires_at" in _body(resp)["error"]

    def test_expires_at_past_returns_400(self, ddb):
        """Past expires_at must be rejected."""
        ev = post_event(body={
            "product_id": PRODUCT_ID, "vins": [VIN1],
            "expires_at": "2020-01-01T00:00:00Z",  # in the past
        })
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 400
        assert "future" in _body(resp)["error"]

    def test_expires_at_nonzero_offset_stored_as_utc(self, ddb):
        """N7: expires_at given with a non-zero UTC offset must be normalised to UTC
        and stored with a Z suffix (not the original offset string).  Without the
        normalisation the lexicographic `expires_at <= :now_ts` condition breaks."""
        ev = post_event(body={
            "product_id": PRODUCT_ID,
            "vins": [VIN1],
            "expires_at": "2030-01-01T02:00:00+02:00",  # == 2030-01-01T00:00:00Z
            "confirm": True,
            "expected_count": 1,
        })
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 200
        item = ddb.get_item(
            TableName=GRANTS_TABLE,
            Key={"grant_key": {"S": f"vin#{VIN1}"}, "product_id": {"S": PRODUCT_ID}},
        ).get("Item", {})
        stored = item["expires_at"]["S"]
        assert stored.endswith("Z"), f"expected UTC Z suffix, got {stored!r}"
        assert "+02:00" not in stored, "offset must not be stored verbatim"
        assert stored == "2030-01-01T00:00:00.000Z"


# ---------------------------------------------------------------------------
# TestFleetD10
# ---------------------------------------------------------------------------


class TestFleetD10:
    """D10: fleet preview returns vehicle_count; confirm compares member count."""

    def test_fleet_preview_includes_vehicle_count(self, ddb):
        """Preview response for fleet target includes vehicle_count (member count)."""
        ev = post_event(body={"product_id": PRODUCT_ID, "fleet_ref": FLEET_REF})
        body = _body(h.handler(ev, None))
        # Fleet has VIN1 and VIN2 → vehicle_count = 2
        assert body["vehicle_count"] == 2

    def test_fleet_confirm_member_count_mismatch_returns_409(self, ddb):
        """expected_count != member count → 409 count_changed."""
        ev = post_event(body={
            "product_id": PRODUCT_ID,
            "fleet_ref": FLEET_REF,
            "confirm": True,
            "expected_count": 99,  # wrong — fleet has 2 members
        })
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 409
        body = _body(resp)
        assert body["error"] == "count_changed"
        assert body["planned"] == 2  # actual member count

    def test_fleet_revoke_member_count_mismatch_returns_409(self, ddb):
        """Same check for revoke."""
        ev = post_event(
            body={
                "product_id": PRODUCT_ID, "fleet_ref": FLEET_REF,
                "confirm": True, "expected_count": 1,
            },
            resource="/admin/grants/revoke",
        )
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 409


# ---------------------------------------------------------------------------
# TestEffect (M3: effect from entitlement rule)
# ---------------------------------------------------------------------------


class TestEffect:
    """Effect uses the rule, not scope overlap (Critical 2 fix)."""

    def test_revoke_under_fleet_grant_reports_enrolled_vin_changed(self, ddb):
        """Revoking a VIN that has only fleet coverage: the exclusion stops delivery,
        so it must appear in enrolled_vins_changed on BOTH preview and confirm."""
        # Fleet grant covers VIN1 (VIN1 is in FLEET_ID per conftest)
        _put_grant(ddb, grant_key=f"fleet#{FLEET_ID}", target_type="fleet",
                   covered_owners={VIN1: "CUST-001|fleet#demo-lastmile-delivery",
                                   VIN2: "-|fleet#demo-lastmile-delivery"})
        # VIN1 is enrolled in a subscription (fleet_platform is not barred for this product)
        _put_subscription(ddb, vins=[VIN1], recipient_category="fleet_platform")
        # Consent for fleet subject (charging-sessions-v1 requires explicit consent)
        _put_consent(ddb, subject_key=f"fleet#{FLEET_ID}", state="granted", explicit=True)

        # --- preview ---
        ev = post_event(
            body={"product_id": PRODUCT_ID, "vins": [VIN1]},
            resource="/admin/grants/revoke",
        )
        body = _body(h.handler(ev, None))
        assert VIN1 in body["effect"]["enrolled_vins_changed"], "preview must list VIN1"
        assert SUB_ID in body["effect"]["subscriptions"], "preview must list subscription"

        # --- confirm: same effect ---
        _put_grant(ddb, grant_key=f"vin#{VIN1}",  # re-seed state (preview didn't write)
                   state="granted")
        ev_confirm = post_event(
            body={"product_id": PRODUCT_ID, "vins": [VIN1],
                  "confirm": True, "expected_count": 1},
            resource="/admin/grants/revoke",
        )
        body_c = _body(h.handler(ev_confirm, None))
        assert VIN1 in body_c["effect"]["enrolled_vins_changed"], "confirm must list VIN1"
        assert SUB_ID in body_c["effect"]["subscriptions"], "confirm must list subscription"

    def test_grant_unconsented_enrolled_vin_reports_nothing(self, ddb):
        """Granting an enrolled VIN with no consent: delivery stays False
        (no_consent before AND after), so effect must be empty."""
        _put_subscription(ddb, vins=[VIN1], recipient_category="fleet_platform")
        # No consent seeded → evaluate_vin decides no_consent both before and after
        ev = post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]})
        body = _body(h.handler(ev, None))
        assert body["effect"]["enrolled_vins_changed"] == [], \
            "no consent → no delivery change → empty effect"
        assert body["effect"]["subscriptions"] == []

    def test_grant_consented_enrolled_ungranted_vin_reports_changed(self, ddb):
        """Granting an enrolled VIN that has consent but no prior grant: delivery
        changes False→True, so the VIN must appear in enrolled_vins_changed."""
        _put_subscription(ddb, vins=[VIN1], recipient_category="fleet_platform")
        # Explicit consent for fleet#demo-lastmile-delivery
        _put_consent(ddb, subject_key=f"fleet#{FLEET_ID}", state="granted", explicit=True)
        # No grant yet
        ev = post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]})
        body = _body(h.handler(ev, None))
        assert VIN1 in body["effect"]["enrolled_vins_changed"], \
            "consented enrolled ungranted VIN must appear in effect"
        assert SUB_ID in body["effect"]["subscriptions"]

    def test_grant_already_covered_vin_reports_nothing(self, ddb):
        """Granting a VIN that already has an active grant with current ownership:
        it delivers before and after, so effect is empty (restored as its own test
        in review c3 W4; the subscription carries a category so the VIN really
        delivers before the grant)."""
        _put_grant(ddb, grant_key=f"vin#{VIN1}",
                   owner_fingerprint="CUST-001|fleet#demo-lastmile-delivery")
        _put_subscription(ddb, vins=[VIN1], recipient_category="fleet_platform")
        _put_consent(ddb, subject_key=f"fleet#{FLEET_ID}", state="granted", explicit=True)
        for confirm in (False, True):
            req: dict = {"product_id": PRODUCT_ID, "vins": [VIN1]}
            if confirm:
                req.update(confirm=True, expected_count=0)
            body = _body(h.handler(post_event(body=req), None))
            assert body["planned"] == 0 and body["unchanged"] == 1
            assert body["effect"]["enrolled_vins_changed"] == [], \
                "already covered and delivering → no delivery change"
            assert body["effect"]["subscriptions"] == []

    def test_grant_to_barred_recipient_reports_nothing(self, ddb):
        """The subscription's recipient category is barred from the product
        (consumer_reporting × precise_location): a grant to a consented VIN
        changes nothing it delivers, so effect is empty (review c3 W4, G1c)."""
        _put_subscription(ddb, vins=[VIN1], recipient_category="consumer_reporting")
        _put_consent(ddb, subject_key=f"fleet#{FLEET_ID}", state="granted", explicit=True)
        body = _body(h.handler(post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]}), None))
        assert body["planned"] == 1, "the grant itself is still written"
        assert body["effect"]["enrolled_vins_changed"] == []
        assert body["effect"]["subscriptions"] == []

    def test_mixed_grant_reports_only_the_vin_whose_delivery_changes(self, ddb):
        """VIN1 already covered and delivering, VIN2 new: one request grants both;
        effect lists VIN2 only (G1b: targets treated as uncovered before)."""
        _put_grant(ddb, grant_key=f"vin#{VIN1}",
                   owner_fingerprint="CUST-001|fleet#demo-lastmile-delivery")
        _put_subscription(ddb, vins=[VIN1, VIN2], recipient_category="fleet_platform")
        _put_consent(ddb, subject_key=f"fleet#{FLEET_ID}", state="granted", explicit=True)
        body = _body(h.handler(post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1, VIN2]}), None))
        assert (body["planned"], body["unchanged"]) == (1, 1)
        assert body["effect"]["enrolled_vins_changed"] == [VIN2]

    def test_revoke_for_barred_recipient_reports_nothing(self, ddb):
        """A granted, consented VIN in a subscription barred from the product isn't
        delivered before the revoke, so the revoke changes nothing (G1c, before side)."""
        _put_grant(ddb, grant_key=f"vin#{VIN1}",
                   owner_fingerprint="CUST-001|fleet#demo-lastmile-delivery")
        _put_subscription(ddb, vins=[VIN1], recipient_category="consumer_reporting")
        _put_consent(ddb, subject_key=f"fleet#{FLEET_ID}", state="granted", explicit=True)
        body = _body(h.handler(post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]},
                                          resource="/admin/grants/revoke"), None))
        assert body["planned"] == 1
        assert body["effect"]["enrolled_vins_changed"] == []


# ---------------------------------------------------------------------------
# TestGetState (M4: GET state and consent_state from rule)
# ---------------------------------------------------------------------------


class TestGetState:
    """M4: expired state; consent_state respects explicit and granted_at."""

    def test_expired_grant_state(self, ddb):
        """A grant with expires_at in the past shows state 'expired'."""
        _put_grant(ddb, grant_key=f"vin#{VIN1}",
                   expires_at="2020-01-01T00:00:00.000Z")  # past
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        assert rows[0]["state"] == "expired"

    def test_expired_grant_not_enrolled_even_if_in_scope(self, ddb):
        """Expired grant doesn't show as enrolled."""
        _put_grant(ddb, grant_key=f"vin#{VIN1}",
                   expires_at="2020-01-01T00:00:00.000Z")
        _put_subscription(ddb, vins=[VIN1])
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        assert rows[0]["state"] == "expired"

    def test_consent_state_blanket_not_granted_on_explicit_product(self, ddb):
        """Blanket consent (explicit=False) on a product needing explicit → not 'granted'."""
        _put_grant(ddb, grant_key=f"fleet#{FLEET_ID}", target_type="fleet",
                   covered_owners={VIN1: "CUST-001|fleet#demo-lastmile-delivery"})
        # explicit=False (blanket) — product needs explicit
        _put_consent(ddb, subject_key=f"fleet#{FLEET_ID}", state="granted", explicit=False)
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        fleet_rows = [r for r in rows if r["target_type"] == "fleet"]
        assert fleet_rows[0]["consent_state"] != "granted"

    def test_consent_state_future_granted_at_is_not_granted(self, ddb):
        """Consent with granted_at in the future → not 'granted'."""
        _put_grant(ddb, grant_key=f"vin#{VIN1}")
        # Directly seed a consent row with a far-future granted_at
        import boto3 as _b3
        ddb.put_item(
            TableName=CONSENT_TABLE,
            Item={
                "pk": {"S": f"subject#fleet#{FLEET_ID}"},
                "sk": {"S": f"purpose#{PRODUCT_PURPOSE}"},
                "subject_key": {"S": f"fleet#{FLEET_ID}"},
                "subject_type": {"S": "fleet_customer"},
                "purpose": {"S": PRODUCT_PURPOSE},
                "state": {"S": "granted"},
                "explicit": {"BOOL": True},
                "notice_version": {"S": "v1.0"},
                "channel": {"S": "fleet_agreement"},
                "granted_at": {"S": "2099-01-01T00:00:00.000Z"},  # future
                "updated_at": {"S": "2026-11-01T00:00:00.000Z"},
            },
        )
        rows = _body(h.handler(get_event(product=PRODUCT_ID), None))["rows"]
        assert rows[0]["consent_state"] != "granted"


# ---------------------------------------------------------------------------
# TestErrorHandling (M5)
# ---------------------------------------------------------------------------


class TestErrorHandling:
    """M5: catch-all 500, bad cursor 400, GrantConflict with written."""

    def test_bad_cursor_returns_400(self, ddb):
        """An invalid cursor string returns 400, not 500."""
        ev = get_event(product=PRODUCT_ID, cursor="not-valid-base64!!")
        resp = h.handler(ev, None)
        assert resp["statusCode"] == 400

    def test_grant_conflict_response_includes_written(self, ddb):
        """GrantConflict 409 includes 'written' count (M5, decisions.md item 1)."""
        import unittest.mock as _mock
        with _mock.patch.object(h, "_lib_grant", side_effect=h.GrantConflict("conflict", written=3)):
            ev = post_event(body={
                "product_id": PRODUCT_ID, "vins": [VIN1], "confirm": True, "expected_count": 1,
            })
            resp = h.handler(ev, None)
        assert resp["statusCode"] == 409
        body = _body(resp)
        assert body["error"] == "grant_conflict"
        assert body["written"] == 3

    def test_unexpected_error_returns_500(self, ddb):
        """Any unhandled exception returns 500 {error: 'internal'}."""
        import unittest.mock as _mock
        with _mock.patch.object(h, "_list_grants_lib", side_effect=RuntimeError("kaboom")):
            resp = h.handler(get_event(product=PRODUCT_ID), None)
        assert resp["statusCode"] == 500
        assert _body(resp)["error"] == "internal"

    def test_preview_audit_action_is_grant_preview(self, ddb):
        """Preview (no confirm) logs GRANT_PREVIEW not GRANT."""
        import unittest.mock as _mock
        with _mock.patch.object(h, "_audit") as mock_audit:
            ev = post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]})
            h.handler(ev, None)
        call_kwargs = mock_audit.call_args[1]
        assert call_kwargs["action"] == "GRANT_PREVIEW"

    def test_revoke_preview_audit_action_is_revoke_preview(self, ddb):
        """Revoke preview logs REVOKE_PREVIEW not REVOKE."""
        import unittest.mock as _mock
        with _mock.patch.object(h, "_audit") as mock_audit:
            ev = post_event(
                body={"product_id": PRODUCT_ID, "vins": [VIN1]},
                resource="/admin/grants/revoke",
            )
            h.handler(ev, None)
        call_kwargs = mock_audit.call_args[1]
        assert call_kwargs["action"] == "REVOKE_PREVIEW"


# ---------------------------------------------------------------------------
# MUTATION CHECKS (verified manually during development)
#
# Fix-Group-1 (F4) mutations tried and caught — each listed below was applied,
# the test run confirmed it was caught, then reverted before the next mutation.
#
# [Prior mutations from original implementation]
# M1: Skip group check (removed `if _OPERATOR_GROUP not in groups: raise`)
#     → TestAuthorization::test_get_no_group_returns_403 FAILED (got 200, expected 403)
#     CAUGHT ✓
#
# M2: Write on preview (changed `dry_run=not confirm` to `dry_run=False`)
#     → TestPreview::test_preview_does_not_write_to_ddb FAILED (found 1 item, expected 0)
#     CAUGHT ✓
#
# M3: Ignore expected_count (changed `expected_count if confirm else None` to `None`)
#     → TestCountMismatch::test_mismatch_returns_409 FAILED (got 200, expected 409)
#     CAUGHT ✓
#
# M4: Leak fleetId in row (added `"fleetId": raw_fleet_id` to the row dict)
#     → TestResponseKeysPinned::test_no_fleetid_key_in_row FAILED (FLEET_ID found)
#     CAUGHT ✓
#
# [F4 mutations: effect from scope overlap vs rule]
# M5: Revert effect to scope-overlap (_compute_effect returning enrolled_vins not changed)
#     Mutation: replace _compute_effect_from_rule call with:
#       effect = {"enrolled_vins_changed": [v for v in target_vins
#                 if any(v in set(s.get("vehicle_scope") or ()) for s in _load_subscriptions...)],
#                 "subscriptions": [...]}
#     → TestEffect::test_revoke_under_fleet_grant_reports_enrolled_vin_changed FAILED
#       (VIN1 not in enrolled_vins_changed: scope overlap sees VIN1 in scope, old code
#       reported it regardless of fleet coverage, but the new loop returns covered_before=True
#       and covered_after=False → changed; scope-overlap returns it too, BUT the test also
#       confirms the grant_covers logic via test_grant_already_covered_vin_reports_nothing:
#       with active VIN grant, scope-overlap would still report it, new rule does not)
#     CAUGHT ✓ via test_grant_already_covered_vin_reports_nothing
#
# [F4 mutations: fleet D10 member count vs grant row count]
# M6: Pass expected_count to _lib_grant for fleet (bypass handler-level member count check)
#     Mutation: remove the handler-level fleet D10 check, pass expected_count to _lib_grant
#     → TestFleetD10::test_fleet_confirm_member_count_mismatch_returns_409 FAILED
#       (got 200, expected 409 — lib compares expected_count against grant row count 1)
#     CAUGHT ✓
#
# [F4 mutations: expires_at aware check]
# M7: Accept naive expires_at (remove the tzinfo None check)
#     Mutation: comment out `if expires_at.tzinfo is None …: return 400`
#     → TestValidation::test_expires_at_naive_returns_400 FAILED (got 200, expected 400)
#     CAUGHT ✓
#
# [F4 mutations: consent_state explicit check]
# M8: Accept blanket consent as 'granted' on explicit-required product
#     Mutation: remove `and (not _needs_explicit(product) or c.explicit)` from consent_state check
#     → TestGetState::test_consent_state_blanket_not_granted_on_explicit_product FAILED
#       (got "granted", expected not "granted")
#     CAUGHT ✓
# ---------------------------------------------------------------------------
