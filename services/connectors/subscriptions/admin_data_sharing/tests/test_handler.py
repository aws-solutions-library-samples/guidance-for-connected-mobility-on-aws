# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for admin_data_sharing/handler.py.

Spec 2026-11-09-cs-data-products, task 3.4.

Mutants verified (break → test fails → restore):
  M1: count consented without consent check
      → removed _GRANT_BLOCKING_REASONS filter, all granted VINs counted as consented
      → test_coverage_funnel_consent_revoke FAILED ✓ (consented still 1 when consent revoked)
  M2: return fleetId in consent coverage
      → added "fleet_id": fleet_id to purposes_out entry
      → test_consent_coverage_no_fleetid FAILED ✓
  M3: skip group check
      → removed _require_operator(event) call from _handle_product_coverage
      → test_coverage_403_no_group FAILED ✓
  M4: drop missing days from delivery
      → in read_window stub: removed zero-fill (only returned found days)
      → test_delivery_missing_days_filled FAILED ✓
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

import admin_data_sharing.handler as handler_mod
from admin_data_sharing.tests.conftest import (
    FLEET_ID,
    LABEL,
    PRODUCT_ID,
    PRODUCT_PURPOSE,
    SUB_ID,
    SUBS_TABLE,
    VIN1,
    VIN2,
    consent_coverage_event,
    consent_requests_event,
    consent_vehicle_event,
    coverage_event,
    delivery_event,
    seed_fleet_consent,
    seed_fleet_grant,
    seed_stats,
    seed_subscription,
    seed_vin_grant,
)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _body(resp):
    return json.loads(resp["body"])


def _assert_no_forbidden_keys(obj, forbidden=None):
    """Recursively assert that no forbidden key appears anywhere in obj."""
    if forbidden is None:
        forbidden = {
            "fleetId", "fleet_id", "fleet_name", "fleetName",
            "owner_id", "ownerId", "subject_key", "subjectKey",
            "driverId", "driver_id", "email", "password", "token",
        }
    if isinstance(obj, dict):
        for key in obj:
            assert key not in forbidden, f"Forbidden key '{key}' found in response"
        for v in obj.values():
            _assert_no_forbidden_keys(v, forbidden)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_forbidden_keys(item, forbidden)


# ---------------------------------------------------------------------------
# Route 1: coverage — happy path
# ---------------------------------------------------------------------------


def test_coverage_happy_path(ddb):
    seed_subscription(ddb)
    seed_fleet_grant(ddb)
    seed_fleet_consent(ddb)

    resp = handler_mod.handler(coverage_event(), None)

    assert resp["statusCode"] == 200
    body = _body(resp)
    funnel = body["funnel"]
    assert funnel["enrolled"] == 2
    assert funnel["granted"] == 2   # both VINs have fleet grant
    assert funnel["consented"] == 2  # fleet consent covers both
    assert "window" in body
    assert "start" in body["window"]
    assert "end" in body["window"]
    assert "withheld" in body


def test_coverage_withheld_no_consent(ddb):
    """VIN1 has grant but no consent → withheld[no_consent] from stats."""
    seed_subscription(ddb, vins=(VIN1,))
    seed_vin_grant(ddb, vin=VIN1, sold_to="CUST-001")
    # No consent seeded
    # Seed a stats row reflecting the withheld count (coverage reads from stats)
    today = datetime.now(timezone.utc).date()
    seed_stats(ddb, day=today, delivered=0,
               withheld={"no_consent": 1},
               vins_withheld={"no_consent": [VIN1]})
    resp = handler_mod.handler(coverage_event(), None)
    body = _body(resp)
    funnel = body["funnel"]
    assert funnel["enrolled"] == 1
    assert funnel["granted"] == 1   # VIN1 has a valid VIN grant
    assert funnel["consented"] == 0  # no consent → no_consent
    reasons = {w["reason"] for w in body["withheld"]}
    assert "no_consent" in reasons


def test_coverage_funnel_consent_revoke(ddb):
    """Consent revoke moves VIN from consented to granted-only (live evaluation).

    Coverage's granted/consented funnel uses live entitlement evaluation, not stats.
    Mutant M1 target: if we counted consented without the consent check,
    consented would still be 1 after revoke.
    """
    seed_subscription(ddb, vins=(VIN1,))
    seed_vin_grant(ddb, vin=VIN1)
    seed_fleet_consent(ddb, state="granted")

    resp1 = handler_mod.handler(coverage_event(), None)
    body1 = _body(resp1)
    assert body1["funnel"]["consented"] == 1, "VIN1 should be consented before revoke"
    assert body1["funnel"]["granted"] == 1

    # Revoke consent
    seed_fleet_consent(ddb, state="revoked")

    resp2 = handler_mod.handler(coverage_event(), None)
    body2 = _body(resp2)
    # After consent revoke: VIN1 is still granted (has grant) but NOT consented
    assert body2["funnel"]["granted"] == 1, "VIN1 still has valid grant after consent revoke"
    assert body2["funnel"]["consented"] == 0, "VIN1 must leave consented after consent revoke"


def test_coverage_reconciles_with_stats(ddb):
    """delivered = distinct VINs in vins_delivered; records_delivered = sum of delivered.

    Mutant: records_delivered counted as VINs → assert fails because len(VINs) ≠ sum(records).
    """
    seed_subscription(ddb)
    seed_fleet_grant(ddb)
    seed_fleet_consent(ddb)
    today = datetime.now(timezone.utc).date()
    # Day 1: 5 records for VIN1 + VIN2; day 2: 3 records for VIN1
    seed_stats(ddb, day=today, delivered=5,
               vins_delivered=[VIN1, VIN2])
    seed_stats(ddb, day=today - timedelta(days=1), delivered=3,
               vins_delivered=[VIN1])

    resp = handler_mod.handler(coverage_event(days=7), None)
    body = _body(resp)
    funnel = body["funnel"]
    # delivered = distinct VINs across the window = {VIN1, VIN2} = 2
    assert funnel["delivered"] == 2, (
        "delivered must be distinct VIN count from vins_delivered, not record count"
    )
    # records_delivered = 5 + 3 = 8
    assert funnel["records_delivered"] == 8


def test_coverage_stats_window_exact(ddb):
    """Coverage funnel equals exact sums/unions from stats rows; window boundary enforced.

    Mutants tried:
      - Coverage withheld from live evaluation instead of stats → withheld reasons differ
      - records_delivered counted as VINs → assertion on delivered (2) vs records (8) fails
      - Window off by one day → day outside window is included, records_delivered would be 11

    3-day window; 4 stat rows (3 inside, 1 outside).
    """
    seed_subscription(ddb)
    seed_fleet_grant(ddb)
    seed_fleet_consent(ddb)

    today = datetime.now(timezone.utc).date()
    # Day 1 (today): 5 records, VIN1+VIN2 delivered, 1 no_consent withheld
    seed_stats(ddb, day=today, delivered=5,
               vins_delivered=[VIN1, VIN2],
               withheld={"no_consent": 1},
               vins_withheld={"no_consent": [VIN1]})
    # Day 2 (yesterday): 2 records, VIN1 delivered, 2 not_granted withheld
    seed_stats(ddb, day=today - timedelta(days=1), delivered=2,
               vins_delivered=[VIN1],
               withheld={"not_granted": 2},
               vins_withheld={"not_granted": [VIN2]})
    # Day 3 (2 days ago): 1 record, VIN2 delivered, no withheld
    seed_stats(ddb, day=today - timedelta(days=2), delivered=1,
               vins_delivered=[VIN2])
    # Day 4 (3 days ago): OUTSIDE the 3-day window — must be excluded
    seed_stats(ddb, day=today - timedelta(days=3), delivered=3,
               vins_delivered=["ZZZZZZ00000000000"])

    resp = handler_mod.handler(coverage_event(days=3), None)
    body = _body(resp)
    funnel = body["funnel"]

    # delivered = distinct VINs in vins_delivered over days 1-3: {VIN1, VIN2}
    assert funnel["delivered"] == 2, (
        "mutant: records_delivered as VINs would give 8 not 2"
    )
    # records_delivered = 5 + 2 + 1 = 8 (day 4 excluded)
    assert funnel["records_delivered"] == 8, (
        "mutant: window off-by-one would include day 4 → 11"
    )

    # withheld from stats: no_consent count=1 vins=[VIN1]; not_granted count=2 vins=[VIN2]
    withheld_map = {w["reason"]: w for w in body["withheld"]}
    assert "no_consent" in withheld_map
    assert withheld_map["no_consent"]["count"] == 1
    assert VIN1 in withheld_map["no_consent"]["vins"]
    assert "not_granted" in withheld_map
    assert withheld_map["not_granted"]["count"] == 2
    assert VIN2 in withheld_map["not_granted"]["vins"]

    # Window dates
    assert body["window"]["start"] == (today - timedelta(days=2)).isoformat()
    assert body["window"]["end"] == today.isoformat()


def test_coverage_withheld_stats_no_live_eval(ddb):
    """withheld in coverage comes from stats, NOT from live entitlement evaluation.

    Mutant: if withheld came from live eval, the no_consent reason would appear
    even without a stats row (from the entitlement check on the enrolled VINs).
    With stats-only: no stats → withheld is empty, even though VIN is not consented.
    """
    seed_subscription(ddb, vins=(VIN1,))
    seed_vin_grant(ddb, vin=VIN1)
    # No consent, no stats seeded → withheld must be empty (no stats data)
    resp = handler_mod.handler(coverage_event(), None)
    body = _body(resp)
    # funnel.consented should be 0 (live eval still used for consented count)
    assert body["funnel"]["consented"] == 0
    # withheld must be empty because no stats exist
    assert body["withheld"] == [], (
        "mutant: live eval withheld would show no_consent even with no stats row"
    )


# ---------------------------------------------------------------------------
# Route 1: coverage — error cases
# ---------------------------------------------------------------------------


def test_coverage_403_no_group(ddb):
    """Mutant M3: if group check skipped, this would return 200."""
    resp = handler_mod.handler(coverage_event(groups=()), None)
    assert resp["statusCode"] == 403


def test_coverage_404_unknown_product(ddb):
    resp = handler_mod.handler(coverage_event(product_id="no-such-product-v1"), None)
    assert resp["statusCode"] == 404


def test_coverage_bad_days_400(ddb):
    """Non-integer or out-of-range days → 400."""
    ev = coverage_event()
    ev["queryStringParameters"]["days"] = "abc"
    resp = handler_mod.handler(ev, None)
    assert resp["statusCode"] == 400
    assert "days" in _body(resp)["error"].lower()


def test_coverage_days_out_of_range_400(ddb):
    """days=0 and days=32 → 400; days=1 and days=31 → 200."""
    for bad in ("0", "32", "-1", "100"):
        ev = coverage_event()
        ev["queryStringParameters"]["days"] = bad
        resp = handler_mod.handler(ev, None)
        assert resp["statusCode"] == 400, f"days={bad!r} should be 400"
    for good in ("1", "7", "31"):
        seed_subscription(ddb)
        ev = coverage_event()
        ev["queryStringParameters"]["days"] = good
        resp = handler_mod.handler(ev, None)
        assert resp["statusCode"] == 200, f"days={good!r} should be 200"


def test_handler_catch_all_500(ddb, monkeypatch):
    """Unexpected exception in a route → 500 {error: 'internal'}.

    Mutant: no catch-all → exception propagates (Lambda 502).
    """
    import admin_data_sharing.handler as h

    def _boom(event, path_params):
        raise RuntimeError("injected fault")

    monkeypatch.setattr(h, "_handle_product_coverage", _boom)
    resp = h.handler(coverage_event(), None)
    assert resp["statusCode"] == 500
    assert _body(resp)["error"] == "internal"


def test_coverage_key_set_pinned(ddb):
    seed_subscription(ddb)
    resp = handler_mod.handler(coverage_event(), None)
    body = _body(resp)
    assert set(body.keys()) == {"product_id", "funnel", "withheld", "window"}
    assert set(body["funnel"].keys()) == {
        "enrolled", "granted", "consented", "delivered", "records_delivered"
    }
    assert set(body["window"].keys()) == {"start", "end"}
    _assert_no_forbidden_keys(body)


# ---------------------------------------------------------------------------
# Route 2: delivery — happy path
# ---------------------------------------------------------------------------


def test_delivery_happy_path(ddb):
    seed_subscription(ddb)
    today = datetime.now(timezone.utc).date()
    seed_stats(ddb, day=today, delivered=3, withheld={"no_consent": 1})

    resp = handler_mod.handler(delivery_event(), None)
    assert resp["statusCode"] == 200
    body = _body(resp)
    assert "subscriptions" in body
    subs = body["subscriptions"]
    assert len(subs) == 1
    s = subs[0]
    assert s["subscription_id"] == SUB_ID
    assert s["subscriber_label"] == LABEL
    assert len(s["days"]) == 7   # 7-day window always has 7 entries


def test_delivery_missing_days_filled(ddb):
    """Missing days in the window must be filled with delivered=0.

    Mutant M4: if we dropped missing days, len(days) < 7.
    """
    seed_subscription(ddb)
    today = datetime.now(timezone.utc).date()
    # Only seed one day (3 days ago) in a 7-day window
    seed_stats(ddb, day=today - timedelta(days=3), delivered=2)

    resp = handler_mod.handler(delivery_event(days=7), None)
    body = _body(resp)
    subs = body["subscriptions"]
    assert len(subs) == 1
    days_list = subs[0]["days"]
    assert len(days_list) == 7, "All 7 days must be present (zeros for missing)"
    zero_days = [d for d in days_list if d["delivered"] == 0]
    assert len(zero_days) == 6  # 6 days have no stats


def test_delivery_reconciles_with_stats(ddb):
    """sum(days[i].delivered) == total from stats records."""
    seed_subscription(ddb)
    today = datetime.now(timezone.utc).date()
    seed_stats(ddb, day=today, delivered=4, withheld={"no_consent": 2})
    seed_stats(ddb, day=today - timedelta(days=1), delivered=6)

    resp = handler_mod.handler(delivery_event(days=7), None)
    body = _body(resp)
    subs = body["subscriptions"]
    total = sum(d["delivered"] for d in subs[0]["days"])
    assert total == 10

    # Withheld per-reason count from stats must appear on the right day
    today_entry = next(d for d in subs[0]["days"] if d["date"] == today.isoformat())
    assert today_entry["withheld"].get("no_consent") == 2


def test_delivery_403_no_group(ddb):
    resp = handler_mod.handler(delivery_event(groups=()), None)
    assert resp["statusCode"] == 403


def test_delivery_404_unknown_product(ddb):
    resp = handler_mod.handler(delivery_event(product_id="no-such-product-v1"), None)
    assert resp["statusCode"] == 404


def test_delivery_key_set_pinned(ddb):
    seed_subscription(ddb)
    resp = handler_mod.handler(delivery_event(), None)
    body = _body(resp)
    assert "subscriptions" in body
    for s in body["subscriptions"]:
        assert set(s.keys()) == {
            "subscription_id", "subscriber_label", "recipient_category", "tier",
            "schema_version", "terms_version", "terms_accepted_at",
            "vehicle_scope_count", "days", "last_pull_at",
        }
        for d in s["days"]:
            assert set(d.keys()) == {"date", "delivered", "withheld"}
    _assert_no_forbidden_keys(body)


def test_delivery_carries_subscription_terms(ddb):
    """The Subscribers tab reads each subscription's terms from this route (Group 5, S3).

    Terms are copied from the row as stored; a row without them reads null, never a
    default, so an old row is not shown as on the current version.
    """
    seed_subscription(ddb)  # carries recipient_category only, two VINs
    ddb.put_item(TableName=SUBS_TABLE, Item={
        "subscription_id": {"S": "sub-terms-2"},
        "consumer_id": {"S": "consumer-terms-2"},
        "product_id": {"S": PRODUCT_ID},
        "state": {"S": "active"},
        "vehicle_scope": {"SS": [VIN1, VIN2, "VINTERMS000000003"]},
        "recipient_category": {"S": "insurer"},
        "tier": {"S": "Default"},
        "schema_version": {"S": "0.9.0"},
        "terms_version": {"S": "v1.0"},
        "terms_accepted_at": {"S": "2026-11-02T10:00:00.000Z"},
        "created_at": {"S": "2026-11-02T10:00:00.000Z"},
    })
    body = _body(handler_mod.handler(delivery_event(), None))
    by_id = {s["subscription_id"]: s for s in body["subscriptions"]}
    assert by_id["sub-terms-2"]["recipient_category"] == "insurer"
    assert by_id["sub-terms-2"]["tier"] == "Default"
    assert by_id["sub-terms-2"]["schema_version"] == "0.9.0"
    assert by_id["sub-terms-2"]["terms_version"] == "v1.0"
    assert by_id["sub-terms-2"]["terms_accepted_at"] == "2026-11-02T10:00:00.000Z"
    assert by_id["sub-terms-2"]["vehicle_scope_count"] == 3
    old = by_id[SUB_ID]
    assert old["recipient_category"] == "fleet_platform"
    assert old["tier"] is None
    assert old["schema_version"] is None
    assert old["terms_version"] is None
    assert old["terms_accepted_at"] is None
    assert old["vehicle_scope_count"] == 2
    assert "consumer_id" not in old


def test_delivery_row_without_category_profile_or_scope_reads_null(ddb):
    """Review g5 cycle 1 A-W1, A-W2, A-S2: a row created before Group 3 (no
    recipient_category), whose subscriber has no profile and whose scope is empty
    (DynamoDB stores no empty set), reads null, null and 0, never a default."""
    ddb.put_item(TableName=SUBS_TABLE, Item={
        "subscription_id": {"S": "sub-bare-3"},
        "consumer_id": {"S": "consumer-without-profile"},
        "product_id": {"S": PRODUCT_ID},
        "state": {"S": "active"},
        "created_at": {"S": "2026-10-01T10:00:00.000Z"},
    })
    body = _body(handler_mod.handler(delivery_event(), None))
    bare = {s["subscription_id"]: s for s in body["subscriptions"]}["sub-bare-3"]
    assert bare["recipient_category"] is None
    assert bare["subscriber_label"] is None
    assert bare["vehicle_scope_count"] == 0
    assert bare["tier"] is None and bare["schema_version"] is None


# ---------------------------------------------------------------------------
# Route 3: consent/coverage — happy path
# ---------------------------------------------------------------------------


def test_consent_coverage_happy_path(ddb):
    seed_fleet_consent(ddb, state="granted")

    resp = handler_mod.handler(consent_coverage_event(), None)
    assert resp["statusCode"] == 200
    body = _body(resp)
    assert "purposes" in body
    purposes = body["purposes"]
    # Should have entries for all 5 purposes
    from _lib.consent import PURPOSES
    assert len(purposes) == len(PURPOSES)
    energy_entry = next(p for p in purposes if p["purpose"] == PRODUCT_PURPOSE)
    assert energy_entry["valid"] == 2      # 2 VINs, both covered by fleet consent
    assert energy_entry["revoked"] == 0
    assert energy_entry["never_asked"] == 0


def test_consent_coverage_no_consent(ddb):
    """With no consent records, all vehicles are never_asked."""
    resp = handler_mod.handler(consent_coverage_event(), None)
    body = _body(resp)
    for entry in body["purposes"]:
        assert entry["valid"] == 0
        assert entry["revoked"] == 0
        assert entry["never_asked"] == 2


def test_consent_coverage_no_fleetid(ddb):
    """Mutant M2: if fleetId were returned in coverage, this test fails."""
    seed_fleet_consent(ddb, state="granted")
    resp = handler_mod.handler(consent_coverage_event(), None)
    body = _body(resp)
    raw = json.dumps(body)
    assert "fleetId" not in raw
    assert FLEET_ID not in raw  # the actual fleet ID value must not appear
    _assert_no_forbidden_keys(body)


def test_consent_coverage_403_no_group(ddb):
    resp = handler_mod.handler(consent_coverage_event(groups=()), None)
    assert resp["statusCode"] == 403


def test_consent_coverage_key_set_pinned(ddb):
    resp = handler_mod.handler(consent_coverage_event(), None)
    body = _body(resp)
    assert set(body.keys()) == {"purposes"}
    for entry in body["purposes"]:
        assert set(entry.keys()) == {"purpose", "valid", "revoked", "never_asked"}
    _assert_no_forbidden_keys(body)


# ---------------------------------------------------------------------------
# Route 4: consent/vehicles/{vin} — happy path
# ---------------------------------------------------------------------------


def test_consent_vehicle_happy_path(ddb):
    seed_fleet_consent(ddb, state="granted", purpose=PRODUCT_PURPOSE)

    resp = handler_mod.handler(consent_vehicle_event(vin=VIN1), None)
    assert resp["statusCode"] == 200
    body = _body(resp)
    assert body["vin"] == VIN1
    assert body["subject_type"] == "fleet_customer"
    assert len(body["records"]) == 1
    rec = body["records"][0]
    assert rec["purpose"] == PRODUCT_PURPOSE
    assert rec["state"] == "granted"


def test_consent_vehicle_no_consent(ddb):
    """Vehicle exists but no consent record → records = []."""
    resp = handler_mod.handler(consent_vehicle_event(vin=VIN1), None)
    assert resp["statusCode"] == 200
    body = _body(resp)
    assert body["vin"] == VIN1
    assert body["records"] == []


def test_consent_vehicle_400_bad_vin(ddb):
    resp = handler_mod.handler(consent_vehicle_event(vin="!INVALID!"), None)
    assert resp["statusCode"] == 400


def test_consent_vehicle_404_unknown_vin(ddb):
    resp = handler_mod.handler(consent_vehicle_event(vin="UNKNOWN00000000000"), None)
    assert resp["statusCode"] == 404


def test_consent_vehicle_key_set_pinned(ddb):
    seed_fleet_consent(ddb, state="granted", purpose=PRODUCT_PURPOSE)
    resp = handler_mod.handler(consent_vehicle_event(vin=VIN1), None)
    body = _body(resp)
    assert set(body.keys()) == {"vin", "subject_type", "records", "history"}
    for rec in body["records"]:
        assert "subject_key" not in rec
        assert "pk" not in rec
        assert "sk" not in rec
    _assert_no_forbidden_keys(body)


def test_consent_vehicle_403_no_group(ddb):
    resp = handler_mod.handler(consent_vehicle_event(groups=()), None)
    assert resp["statusCode"] == 403


# ---------------------------------------------------------------------------
# Route 5: consent/requests — happy path
# ---------------------------------------------------------------------------


def test_consent_requests_happy_path(ddb):
    from _lib import consent as c_mod
    now = datetime.now(timezone.utc)
    c_mod.create_dsr(
        client=ddb,
        table_name="test-consent",
        request_type="access",
        regime="ccpa",
        subject_key=f"fleet#{FLEET_ID}",
        received_at=now - timedelta(days=50),
        state="received",
        actor="test-actor",
        now=now,
        request_id="dsr-001",
    )

    resp = handler_mod.handler(consent_requests_event(), None)
    assert resp["statusCode"] == 200
    body = _body(resp)
    assert "requests" in body
    dsrs = body["requests"]
    assert len(dsrs) == 1
    dsr = dsrs[0]
    assert dsr["dsr_id"] == "dsr-001"
    assert dsr["request_type"] == "access"
    assert dsr["regime"] == "ccpa"
    assert dsr["overdue"] is True  # 50 days > 45 day CCPA deadline


def test_consent_requests_not_overdue(ddb):
    from _lib import consent as c_mod
    now = datetime.now(timezone.utc)
    c_mod.create_dsr(
        client=ddb,
        table_name="test-consent",
        request_type="deletion",
        regime="gdpr",
        subject_key=f"fleet#{FLEET_ID}",
        received_at=now - timedelta(days=3),
        state="in_progress",
        actor="test-actor",
        now=now,
        request_id="dsr-002",
    )

    resp = handler_mod.handler(consent_requests_event(), None)
    body = _body(resp)
    dsrs = body["requests"]
    assert len(dsrs) == 1
    assert dsrs[0]["overdue"] is False


def test_consent_requests_403_no_group(ddb):
    resp = handler_mod.handler(consent_requests_event(groups=()), None)
    assert resp["statusCode"] == 403


def test_consent_requests_key_set_pinned(ddb):
    from _lib import consent as c_mod
    now = datetime.now(timezone.utc)
    c_mod.create_dsr(
        client=ddb,
        table_name="test-consent",
        request_type="access",
        regime="ccpa",
        subject_key=f"fleet#{FLEET_ID}",
        received_at=now,
        state="received",
        actor="test-actor",
        now=now,
        request_id="dsr-003",
    )
    resp = handler_mod.handler(consent_requests_event(), None)
    body = _body(resp)
    for dsr in body["requests"]:
        assert set(dsr.keys()) == {
            "dsr_id", "request_type", "regime",
            "received_at", "due_at", "state", "overdue",
        }
        assert "subject_key" not in dsr
    _assert_no_forbidden_keys(body)
