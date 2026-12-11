# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""End-to-end tests for the pull route against the real entitlement gate.

Task 3.1, spec 2026-11-09-cs-data-products.
pytestmark opts the whole module out of conftest.py's gate stub.
"""
import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

_SUBSCRIPTIONS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..")
)
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

# Credentials before any boto3 import
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

pytestmark = pytest.mark.real_gate

from subscription_records import handler  # noqa: E402
from _lib import consent as _consent  # noqa: E402
from _lib import grants as _grants  # noqa: E402
from _lib.entitlement import VehicleFacts  # noqa: E402


# ---------------------------------------------------------------------------
# Moto 5.0.10 workaround: boto3.resource().meta.client applies DynamoDB type
# transforms; gate.py passes raw typed-format keys to batch_get_item.
# Wrap the resource so .meta.client returns a plain boto3.client instead.
# ---------------------------------------------------------------------------

class _MetaProxy:
    def __init__(self, client):
        self.client = client


class _ResourceProxy:
    """Thin wrapper: Table() delegates to the real resource; meta.client
    returns a plain boto3.client so batch_get_item receives typed keys."""

    def __init__(self, real_resource, low_level_client):
        self._res = real_resource
        self.meta = _MetaProxy(low_level_client)

    def Table(self, name):
        return self._res.Table(name)

# ---------------------------------------------------------------------------
# Table name constants (distinct from legacy test names to avoid conflicts)
# ---------------------------------------------------------------------------
_T_SUBS   = "rg-subs"
_T_VEH    = "rg-veh"
_T_TELEM  = "rg-telem"
_T_CHRG   = "rg-chrg"
_T_SAFETY = "rg-safety"
_T_GRANTS = "rg-grants"
_T_CONS   = "rg-cons"
_T_STATS  = "rg-stats"

_REGION   = "us-east-1"
_VIN      = "1HGBH41JXMN109186"
_VID      = "vid-divergent-001"   # vehicleId ≠ VIN (mandatory divergent pair)
_FLEET    = "fleet-corp-01"
_OWNER    = "owner-jones-001"
_CALLER   = "sub-gate-caller-001"
_SUB_ID   = "GATE-SUB-0001"
_NOW      = datetime(2026, 11, 9, 12, 0, 0, tzinfo=timezone.utc)
_TS_MS    = 1794229200000   # 2026-11-09T13:00:00Z — after _NOW so grant covers the record
_START    = "2026-11-09T13:05:00.000Z"

_P_HIFI  = "telemetry-hifi-v1"
_P_CHRG  = "charging-sessions-v1"
_P_DRIVE = "driving-behavior-v1"

# ---------------------------------------------------------------------------
# Autouse fixture: env vars (override legacy setdefaults) + cache reset
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _env_cache(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_STAGE", "staging")
    monkeypatch.setenv("SUBSCRIPTION_PLANE_TABLE_NAME", _T_SUBS)
    monkeypatch.setenv("VEHICLES_TABLE_NAME", _T_VEH)
    monkeypatch.setenv("TELEMETRY_TABLE_NAME", _T_TELEM)
    monkeypatch.setenv("CHARGING_SESSIONS_TABLE_NAME", _T_CHRG)
    monkeypatch.setenv("SAFETY_EVENTS_TABLE_NAME", _T_SAFETY)
    monkeypatch.setenv("DATA_GRANTS_TABLE_NAME", _T_GRANTS)
    monkeypatch.setenv("CONSENT_TABLE_NAME", _T_CONS)
    monkeypatch.setenv("DELIVERY_STATS_TABLE_NAME", _T_STATS)
    handler._ddb_resource = None
    handler._ddb_client = None
    handler._load_catalog.cache_clear()
    handler._catalog_restrictions.cache_clear()
    yield
    handler._ddb_resource = None
    handler._ddb_client = None

# ---------------------------------------------------------------------------
# Table creation
# ---------------------------------------------------------------------------

def _create_tables(c):
    c.create_table(
        TableName=_T_SUBS,
        KeySchema=[{"AttributeName": "subscription_id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "subscription_id", "AttributeType": "S"}
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    c.create_table(
        TableName=_T_VEH,
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "vin", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": "vin-index",
            "KeySchema": [{"AttributeName": "vin", "KeyType": "HASH"}],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )
    c.create_table(
        TableName=_T_TELEM,
        KeySchema=[
            {"AttributeName": "vehicleId", "KeyType": "HASH"},
            {"AttributeName": "timestamp", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "timestamp", "AttributeType": "N"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    c.create_table(
        TableName=_T_CHRG,
        KeySchema=[
            {"AttributeName": "vehicleId", "KeyType": "HASH"},
            {"AttributeName": "sessionStartTime", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "sessionStartTime", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    c.create_table(
        TableName=_T_SAFETY,
        KeySchema=[
            {"AttributeName": "eventId", "KeyType": "HASH"},
            {"AttributeName": "timestamp", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "eventId", "AttributeType": "S"},
            {"AttributeName": "timestamp", "AttributeType": "N"},
            {"AttributeName": "vehicleId", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": "vehicleId-timestamp-index",
            "KeySchema": [
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "timestamp", "KeyType": "RANGE"},
            ],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )
    c.create_table(
        TableName=_T_GRANTS,
        KeySchema=[
            {"AttributeName": "grant_key", "KeyType": "HASH"},
            {"AttributeName": "product_id", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "grant_key", "AttributeType": "S"},
            {"AttributeName": "product_id", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": "product-index",
            "KeySchema": [{"AttributeName": "product_id", "KeyType": "HASH"}],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )
    c.create_table(
        TableName=_T_CONS,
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
    c.create_table(
        TableName=_T_STATS,
        KeySchema=[
            {"AttributeName": "subscription_id", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "subscription_id", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )

# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------

def _setup(region=_REGION):
    """Create all tables; return (low_client, resource, resource_proxy).

    The proxy wraps the real resource but exposes a plain low-level client
    via .meta.client, working around a moto 5.0.10 bug where
    boto3.resource().meta.client applies DynamoDB type transforms and breaks
    batch_get_item calls that pass typed-format keys (as gate.py does).
    """
    c = boto3.client("dynamodb", region_name=region)
    r = boto3.resource("dynamodb", region_name=region)
    _create_tables(c)
    proxy = _ResourceProxy(r, c)
    handler._ddb_resource = proxy
    handler._ddb_client = c
    return c, r, proxy


def _seed_vehicle(r, sold_to=None):
    item = {"vehicleId": _VID, "vin": _VIN, "fleetId": _FLEET}
    if sold_to is not None:
        item["sold_to"] = sold_to
    r.Table(_T_VEH).put_item(Item=item)


def _seed_sub(r, pid=_P_HIFI, cat="fleet_platform"):
    item = {
        "subscription_id": _SUB_ID,
        "consumer_id": _CALLER,
        "product_id": pid,
        "state": "active",
        "vehicle_scope": {_VIN},
        "quota": {"requests_in_window": Decimal(0), "limit": Decimal(1000)},
    }
    if cat:
        item["recipient_category"] = cat
    r.Table(_T_SUBS).put_item(Item=item)


def _seed_telem(r, conforming=True):
    item = {"vehicleId": _VID, "timestamp": Decimal(_TS_MS)}
    if conforming:
        item["signals"] = {"speed": Decimal(60)}
        item["fleetId"] = _FLEET   # stored; hifi keeps all_stored_fields
    else:
        # No reading at all: can't be put in the product's format even by the
        # flat-row wrap (spec 4b), so it is withheld.
        item["messageType"] = "HEARTBEAT"
    r.Table(_T_TELEM).put_item(Item=item)


def _seed_charging(r):
    r.Table(_T_CHRG).put_item(Item={
        "vehicleId": _VID, "sessionStartTime": _START,
        "sessionId": "sess-001", "kwhDelivered": Decimal(25),
        "fleetId": _FLEET, "driverId": "drv-001",
    })


def _seed_safety(r):
    r.Table(_T_SAFETY).put_item(Item={
        "eventId": "evt-001", "vehicleId": _VID,
        "timestamp": Decimal(_TS_MS), "eventType": "harsh_braking",
        "fleetId": _FLEET, "driverId": "drv-001",
    })


# ---------------------------------------------------------------------------
# Grant / consent helpers
# ---------------------------------------------------------------------------

def _do_grant(c, pid=_P_HIFI, sold_to=None, subject_key=None, owner_id=None):
    if owner_id:
        _consent.register_owner(
            client=c, table_name=_T_CONS, vin=_VIN, owner_id=owner_id,
            actor="test", now=_NOW, request_id="req-reg",
        )
        subject_key = f"owner#{owner_id}"
    elif subject_key is None:
        subject_key = f"fleet#{_FLEET}"
    facts = VehicleFacts(vin=_VIN, fleet_id=_FLEET, sold_to=sold_to,
                         subject_key=subject_key)
    _grants.grant(
        client=c, table_name=_T_GRANTS, product_id=pid,
        actor="admin", now=_NOW, request_id="req-grant", vins=[facts],
    )
    return subject_key


_PURPOSE = {_P_HIFI: "fleet_operations", _P_CHRG: "energy_and_charging",
            _P_DRIVE: "insurance"}


def _do_consent(c, subject_key, pid=_P_HIFI, state="granted"):
    _consent.record_consent(
        client=c, table_name=_T_CONS, subject_key=subject_key,
        purpose=_PURPOSE[pid], state=state, explicit=True,
        notice_version="v1.0", channel="fleet_agreement",
        actor="test", now=_NOW, request_id="req-cons",
    )


def _grant_and_consent(c, pid=_P_HIFI, sold_to=None, owner_id=None):
    sk = _do_grant(c, pid=pid, sold_to=sold_to, owner_id=owner_id)
    _do_consent(c, sk, pid=pid)


# ---------------------------------------------------------------------------
# Call helpers
# ---------------------------------------------------------------------------

def _ev():
    return {
        "requestContext": {"authorizer": {"claims": {
            "sub": _CALLER, "cognito:groups": "subscriber",
        }}},
        "pathParameters": {"id": _SUB_ID},
    }


def _call():
    return handler.records_handler(_ev(), None)


def _body(resp):
    return json.loads(resp["body"])


def _stats_row(r):
    items = r.Table(_T_STATS).query(
        KeyConditionExpression=boto3.dynamodb.conditions.Key(
            "subscription_id").eq(_SUB_ID)
    )["Items"]
    return items[0] if items else None


# ==========================================================================
# T1: deliver
# ==========================================================================

class TestDeliver:
    def test_deliver_and_stats(self):
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r); _seed_sub(r); _seed_telem(r)
            _grant_and_consent(c)

            resp = _call()
            b = _body(resp)

            assert resp["statusCode"] == 200
            assert len(b["records"]) == 1
            assert b["records"][0]["vin"] == _VIN
            assert b["withheld"] == []

            row = _stats_row(r)
            assert row is not None, "stats row must be written"
            assert int(row["delivered"]) >= 1
            # The route passes the VINs it served (review c2 N9): Coverage's
            # `delivered` funnel stage reads this set.
            assert set(row.get("vins_delivered") or ()) == {_VIN}


# ==========================================================================
# T2: one test per withhold reason
# ==========================================================================

class TestWithheldReasons:
    def _assert_withheld(self, b, reason, r=None):
        assert b["records"] == [], f"expected no records for {reason}"
        assert len(b["withheld"]) == 1
        w = b["withheld"][0]
        assert w["reason"] == reason, f"got {w['reason']}"
        assert w["vin"] == _VIN
        assert "vehicleId" in w
        assert w["count"] >= 1
        if r is not None:
            row = _stats_row(r)
            assert row is not None
            assert f"withheld_{reason}" in row
            assert f"vins_{reason}" in row

    def test_not_granted(self):
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r); _seed_sub(r); _seed_telem(r)
            # consent only, no grant
            _do_consent(c, f"fleet#{_FLEET}")

            self._assert_withheld(_body(_call()), "not_granted", r)

    def test_ownership_changed(self):
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r, sold_to=None); _seed_sub(r); _seed_telem(r)
            _grant_and_consent(c, sold_to=None)
            # change sold_to after grant → fingerprint mismatch
            r.Table(_T_VEH).update_item(
                Key={"vehicleId": _VID},
                UpdateExpression="SET sold_to = :s",
                ExpressionAttributeValues={":s": "buyer-999"},
            )

            self._assert_withheld(_body(_call()), "ownership_changed")

    def test_consent_revoked(self):
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r); _seed_sub(r); _seed_telem(r)
            _grant_and_consent(c)
            _do_consent(c, f"fleet#{_FLEET}", state="revoked")

            self._assert_withheld(_body(_call()), "consent_revoked")

    def test_no_consent(self):
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r); _seed_sub(r); _seed_telem(r)
            _do_grant(c)  # grant but NO consent

            self._assert_withheld(_body(_call()), "no_consent")

    def test_not_in_product_format(self):
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r); _seed_sub(r)
            _seed_telem(r, conforming=False)  # envelope only — no reading, can't be put in format
            _grant_and_consent(c)

            self._assert_withheld(_body(_call()), "not_in_product_format")

    def test_recipient_barred_driving_behavior_consumer_reporting(self):
        """consumer_reporting sub for driving-behavior-v1 → recipient_barred."""
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r)
            _seed_sub(r, pid=_P_DRIVE, cat="consumer_reporting")
            _seed_safety(r)
            _grant_and_consent(c, pid=_P_DRIVE)

            self._assert_withheld(_body(_call()), "recipient_barred")


# ==========================================================================
# T3: revoke between pulls
# ==========================================================================

class TestRevokeBetweenPulls:
    def test_consent_revoke_then_grant_revoke(self):
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r); _seed_sub(r); _seed_telem(r)
            _grant_and_consent(c)

            # Pull 1: must deliver
            b1 = _body(_call())
            assert len(b1["records"]) == 1, "pull 1 must deliver"

            # Revoke consent → pull 2: consent_revoked
            _do_consent(c, f"fleet#{_FLEET}", state="revoked")
            b2 = _body(_call())
            assert b2["records"] == []
            assert b2["withheld"][0]["reason"] == "consent_revoked"

            # Revoke grant → pull 3: not_granted
            _grants.revoke(
                client=c, table_name=_T_GRANTS, product_id=_P_HIFI,
                actor="admin", now=_NOW, request_id="req-revoke-grant",
                vins=[_VIN],
            )
            b3 = _body(_call())
            assert b3["records"] == []
            assert b3["withheld"][0]["reason"] == "not_granted"


# ==========================================================================
# T4: projection
# ==========================================================================

class TestProjection:
    def test_charging_sessions_strips_fleet_and_driver(self):
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r); _seed_sub(r, pid=_P_CHRG); _seed_charging(r)
            _grant_and_consent(c, pid=_P_CHRG)

            b = _body(_call())
            assert len(b["records"]) == 1, b
            rec = b["records"][0]
            assert "fleetId" not in rec
            assert "driverId" not in rec

    def test_driving_behavior_strips_fleet_and_driver(self):
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r)
            _seed_sub(r, pid=_P_DRIVE, cat="fleet_platform")
            _seed_safety(r)
            _grant_and_consent(c, pid=_P_DRIVE)

            b = _body(_call())
            assert len(b["records"]) == 1, b
            rec = b["records"][0]
            assert "fleetId" not in rec
            assert "driverId" not in rec

    def test_telemetry_hifi_keeps_all_stored_fields(self):
        """telemetry-hifi-v1 with all_stored_fields: extra attrs kept, fleetId stripped."""
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r); _seed_sub(r)
            r.Table(_T_TELEM).put_item(Item={
                "vehicleId": _VID, "timestamp": Decimal(_TS_MS),
                "signals": {"speed": Decimal(42)},
                "exotic_attr": "keep-me",
                "fleetId": _FLEET,       # stripped by defence-in-depth
            })
            _grant_and_consent(c)

            b = _body(_call())
            assert len(b["records"]) == 1, b
            rec = b["records"][0]
            assert "exotic_attr" in rec   # all_stored_fields keeps it
            assert "fleetId" not in rec   # defence-in-depth strips it

    def test_flat_row_wrapped_and_delivered_under_the_real_gate(self):
        """Spec 4b (review c4b-1 W1, S2): a flat live-tier row passes the real gate once wrapped;
        `fleetId`/`driverId` are served neither at the top level nor inside `signals`."""
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r); _seed_sub(r)
            r.Table(_T_TELEM).put_item(Item={
                "vehicleId": _VID, "timestamp": Decimal(_TS_MS), "source": "fleetwise",
                "lat": Decimal("33.43"), "lng": Decimal("-111.89"), "speed": Decimal(42),
                "fleetId": _FLEET, "driverId": "DRV-0004",
            })
            _grant_and_consent(c)

            b = _body(_call())
            assert b["withheld"] == [], b
            rec = b["records"][0]
            assert set(rec["signals"]) == {"lat", "lng", "speed"} and rec["source"] == "fleetwise"
            for field in ("fleetId", "driverId"):
                assert field not in rec and field not in rec["signals"], field


# ==========================================================================
# T5: owner-registry car
# ==========================================================================

class TestOwnerRegistry:
    def test_owner_consent_delivers(self):
        """VIN registered to owner; owner consent → delivered."""
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r); _seed_sub(r); _seed_telem(r)
            _grant_and_consent(c, owner_id=_OWNER)

            b = _body(_call())
            assert len(b["records"]) == 1, b
            assert b["withheld"] == []

    def test_fleet_consent_alone_insufficient_for_owner_registered_vin(self):
        """VIN registered to owner; fleet consent only → no_consent."""
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r); _seed_sub(r); _seed_telem(r)

            # Register owner so subject_key becomes owner#<id>
            _consent.register_owner(
                client=c, table_name=_T_CONS, vin=_VIN, owner_id=_OWNER,
                actor="test", now=_NOW, request_id="req-reg2",
            )
            # Grant with owner subject (correct ownership fingerprint)
            _do_grant(c, subject_key=f"owner#{_OWNER}")
            # Record consent under fleet only — owner subject key gets nothing
            _do_consent(c, f"fleet#{_FLEET}")

            b = _body(_call())
            assert b["records"] == []
            assert b["withheld"][0]["reason"] == "no_consent"


# ==========================================================================
# T6: stats write failure still returns 200
# ==========================================================================

class TestStatsWriteFailure:
    def test_missing_stats_table_returns_200_with_records(self):
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            # Delete stats table to force the write to fail
            c.delete_table(TableName=_T_STATS)
            _seed_vehicle(r); _seed_sub(r); _seed_telem(r)
            _grant_and_consent(c)

            resp = _call()
            b = _body(resp)

            assert resp["statusCode"] == 200
            assert len(b["records"]) == 1   # records still served



# Timestamps for collection-time tests
# _T_EARLY: far enough in the past to back-date grants that cover both records
_T_EARLY = datetime(2026, 11, 8, 0, 0, 0, tzinfo=timezone.utc)
# _T_OLD_MS: 2026-11-09T11:00:00Z — one hour BEFORE _NOW (grant/consent time)
_T_OLD_MS = int(_T_EARLY.timestamp() * 1000) + (35 * 3600000)  # T_EARLY + 35h ≈ 11:00Z Nov9
# _T_NEW_MS: _TS_MS = 2026-11-09T13:00:00Z — one hour AFTER _NOW
_T_NEW_MS = _TS_MS


# ==========================================================================
# T7: collection-time wiring (kills mutant R1)
# ==========================================================================

class TestCollectionTime:
    """D2: a grant or consent made after collection doesn't cover that record.

    Kills mutant R1: `decide(now, …)` instead of `decide(_collected_at(…), …)`.

    Setup: one old record (timestamp before the grant/consent) and one new record
    (timestamp after).  Correct: old → withheld, new → served.
    Mutant R1: both served (decide uses pull time, which is after both grant/consent).
    """

    def test_grant_between_records_older_withheld_not_granted(self):
        """Grant issued at _NOW; old record (before _NOW) → not_granted; new → served."""
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r)
            _seed_sub(r)
            # Old record: collected before the grant
            r.Table(_T_TELEM).put_item(Item={
                "vehicleId": _VID, "timestamp": Decimal(_T_OLD_MS),
                "signals": {"speed": Decimal(30)}, "fleetId": _FLEET,
            })
            # New record: collected after the grant
            r.Table(_T_TELEM).put_item(Item={
                "vehicleId": _VID, "timestamp": Decimal(_T_NEW_MS),
                "signals": {"speed": Decimal(60)}, "fleetId": _FLEET,
            })
            # Grant AND consent at _NOW — between old and new record
            _grant_and_consent(c)  # granted_at = _NOW; consent at _NOW

            b = _body(_call())

            # Mutant R1: decide(now, …) sees now >> grant time → both served → len==2
            # Correct: decide(T_old, …) sees T_old < grant → not_granted for old
            assert len(b["records"]) == 1, (
                "only the record collected AFTER the grant must be served; "
                "R1 (decide at pull time) would deliver both"
            )
            assert b["records"][0]["vin"] == _VIN
            assert len(b["withheld"]) == 1
            assert b["withheld"][0]["reason"] == "not_granted"

    def test_consent_between_records_older_withheld_no_consent(self):
        """Grant before both records; consent at _NOW → old no_consent; new served."""
        with mock_aws():
            handler._ddb_resource = None
            handler._ddb_client = None
            c, r, _ = _setup()
            _seed_vehicle(r)
            _seed_sub(r)
            # Old record: collected before consent
            r.Table(_T_TELEM).put_item(Item={
                "vehicleId": _VID, "timestamp": Decimal(_T_OLD_MS),
                "signals": {"speed": Decimal(30)}, "fleetId": _FLEET,
            })
            # New record: collected after consent
            r.Table(_T_TELEM).put_item(Item={
                "vehicleId": _VID, "timestamp": Decimal(_T_NEW_MS),
                "signals": {"speed": Decimal(60)}, "fleetId": _FLEET,
            })
            # Grant issued BEFORE the old record (covers both)
            from _lib.entitlement import VehicleFacts as _VF
            _grants.grant(
                client=c, table_name=_T_GRANTS, product_id=_P_HIFI,
                actor="admin", now=_T_EARLY, request_id="req-grant-early",
                vins=[_VF(vin=_VIN, fleet_id=_FLEET, sold_to=None,
                          subject_key=f"fleet#{_FLEET}")],
            )
            # Consent issued at _NOW (after old record, before new record)
            _do_consent(c, f"fleet#{_FLEET}")  # uses _NOW

            b = _body(_call())

            # Mutant R1: decide(now, …) → consent valid at pull time → both served
            # Correct: decide(T_old, …) → no consent at T_old → no_consent
            assert len(b["records"]) == 1, (
                "only the record collected AFTER consent must be served; "
                "R1 (decide at pull time) would deliver both"
            )
            assert b["withheld"][0]["reason"] == "no_consent"


def test_gate_uses_a_plain_client():
    """The gate's client must be a plain boto3 client, not a resource's meta.client.

    A DynamoDB resource's client carries boto3's high-level transforms, which
    re-serialise the typed keys the gate builds (see handler._get_ddb_client).
    """
    import inspect

    import boto3

    handler._ddb_client = None
    client = handler._get_ddb_client()
    resource_client = boto3.resource("dynamodb", region_name="us-east-1").meta.client

    def transform_handlers(c):
        return list(c.meta.events._emitter._handlers.prefix_search("before-parameter-build.dynamodb"))

    assert transform_handlers(client) != transform_handlers(resource_client)
    assert ".meta.client" not in inspect.getsource(handler.records_handler)
    handler._ddb_client = None
