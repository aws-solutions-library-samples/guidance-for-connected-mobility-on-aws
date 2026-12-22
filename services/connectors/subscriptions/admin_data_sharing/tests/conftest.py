# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Path shim + env-var defaults and moto table fixtures for admin_data_sharing tests.

All tables are created with mock_aws() so every test runs against a real
moto DDB implementation.  Structure mirrors spec 2026-11-09-cs-data-products
D13 and interfaces.md § Group 3.
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from moto import mock_aws

# ---------------------------------------------------------------------------
# sys.path — make `_lib` importable as `_lib.grants` etc.
# ---------------------------------------------------------------------------

_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

# ---------------------------------------------------------------------------
# Table-name constants
# ---------------------------------------------------------------------------

GRANTS_TABLE = "test-data-grants"
CONSENT_TABLE = "test-consent"
VEHICLES_TABLE = "test-vehicles"
FLEETS_TABLE = "test-fleets"
SUBS_TABLE = "test-subs"
PROFILES_TABLE = "test-profiles"
STATS_TABLE = "test-delivery-stats"

# ---------------------------------------------------------------------------
# Test data constants
# ---------------------------------------------------------------------------

PRODUCT_ID = "charging-sessions-v1"
PRODUCT_PURPOSE = "energy_and_charging"
VIN1 = "MRDN0000001000003"
VIN2 = "MRDN0000001000004"
FLEET_ID = "demo-lastmile-delivery"
FLEET_TYPE = "commercial"
VEHICLE_ID1 = "veh-00001"
VEHICLE_ID2 = "veh-00002"
CONSUMER_ID = "sub-operator-test"
SUB_ID = "sub-00001"
LABEL = "Acme Fleet Platform"

# Subject keys (never in responses; only for seeding)
_FLEET_SUBJECT = f"fleet#{FLEET_ID}"

# ---------------------------------------------------------------------------
# AWS credential stubs
# ---------------------------------------------------------------------------

os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("DEPLOYMENT_STAGE", "staging")

# ---------------------------------------------------------------------------
# moto DDB client fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def ddb():
    """Moto-mocked DDB client with all seven tables created and env vars set."""
    env_patch = {
        "DATA_GRANTS_TABLE_NAME": GRANTS_TABLE,
        "CONSENT_TABLE_NAME": CONSENT_TABLE,
        "VEHICLES_TABLE_NAME": VEHICLES_TABLE,
        "FLEETS_TABLE_NAME": FLEETS_TABLE,
        "SUBSCRIPTION_PLANE_TABLE_NAME": SUBS_TABLE,
        "SUBSCRIBER_PROFILES_TABLE_NAME": PROFILES_TABLE,
        "DELIVERY_STATS_TABLE_NAME": STATS_TABLE,
        # Pin the region so the handler's _get_client() connects to the same
        # moto backend as the fixture's explicit region_name="us-east-1".
        # Without this, running with AWS_DEFAULT_REGION=us-west-2 (the fence
        # command) causes ResourceNotFoundException on every Scan.
        "AWS_DEFAULT_REGION": "us-east-1",
    }
    with mock_aws():
        import admin_data_sharing.handler as _h_mod  # noqa: F401
        _h_mod._ddb_client = None

        client = boto3.client("dynamodb", region_name="us-east-1")

        # 1. Grants table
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
            GlobalSecondaryIndexes=[{
                "IndexName": "product-index",
                "KeySchema": [
                    {"AttributeName": "product_id", "KeyType": "HASH"},
                    {"AttributeName": "grant_key", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }],
        )

        # 2. Consent table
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
            GlobalSecondaryIndexes=[{
                "IndexName": "purpose-index",
                "KeySchema": [
                    {"AttributeName": "purpose", "KeyType": "HASH"},
                    {"AttributeName": "pk", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }],
        )

        # 3. Vehicles table (PK vehicleId; GSI vin-index KEYS_ONLY)
        client.create_table(
            TableName=VEHICLES_TABLE,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "vin", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
            GlobalSecondaryIndexes=[{
                "IndexName": "vin-index",
                "KeySchema": [{"AttributeName": "vin", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            }],
        )

        # 4. Fleets table
        client.create_table(
            TableName=FLEETS_TABLE,
            KeySchema=[{"AttributeName": "fleetId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "fleetId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )

        # 5. Subscription plane table
        client.create_table(
            TableName=SUBS_TABLE,
            KeySchema=[{"AttributeName": "subscription_id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "subscription_id", "AttributeType": "S"},
                {"AttributeName": "consumer_id", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
            GlobalSecondaryIndexes=[{
                "IndexName": "ConsumerIdIndex",
                "KeySchema": [{"AttributeName": "consumer_id", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            }],
        )

        # 6. Subscriber profiles table
        client.create_table(
            TableName=PROFILES_TABLE,
            KeySchema=[{"AttributeName": "subscriber_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "subscriber_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )

        # 7. Delivery stats table
        client.create_table(
            TableName=STATS_TABLE,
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

        # --- Seed standard rows ---

        # Fleet
        client.put_item(TableName=FLEETS_TABLE, Item={
            "fleetId": {"S": FLEET_ID},
            "fleetType": {"S": FLEET_TYPE},
            "fleetName": {"S": "Last Mile Delivery (internal)"},  # must NEVER appear in responses
        })

        # Vehicles
        client.put_item(TableName=VEHICLES_TABLE, Item={
            "vehicleId": {"S": VEHICLE_ID1},
            "vin": {"S": VIN1},
            "fleetId": {"S": FLEET_ID},
            "sold_to": {"S": "CUST-001"},
        })
        client.put_item(TableName=VEHICLES_TABLE, Item={
            "vehicleId": {"S": VEHICLE_ID2},
            "vin": {"S": VIN2},
            "fleetId": {"S": FLEET_ID},
        })

        # Subscriber profile
        client.put_item(TableName=PROFILES_TABLE, Item={
            "subscriber_id": {"S": CONSUMER_ID},
            "label": {"S": LABEL},
            "recipient_category": {"S": "fleet_platform"},
            "created_at": {"S": "2026-11-01T00:00:00.000Z"},
            "updated_at": {"S": "2026-11-01T00:00:00.000Z"},
        })

        old_env = {k: os.environ.get(k) for k in env_patch}
        for k, v in env_patch.items():
            os.environ[k] = v

        yield client

        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _h_mod._ddb_client = None


# ---------------------------------------------------------------------------
# Seeding helpers (called from individual tests)
# ---------------------------------------------------------------------------


def seed_subscription(client, *, sub_id=SUB_ID, consumer_id=CONSUMER_ID,
                      product_id=PRODUCT_ID, vins=(VIN1, VIN2)):
    """Seed an active subscription with VIN scope."""
    client.put_item(TableName=SUBS_TABLE, Item={
        "subscription_id": {"S": sub_id},
        "consumer_id": {"S": consumer_id},
        "product_id": {"S": product_id},
        "state": {"S": "active"},
        "vehicle_scope": {"SS": list(vins)},
        "recipient_category": {"S": "fleet_platform"},
        "created_at": {"S": "2026-11-01T00:00:00.000Z"},
    })


def seed_vin_grant(client, *, vin, product_id=PRODUCT_ID,
                   sold_to="CUST-001", fleet_id=FLEET_ID):
    """Seed an active VIN grant with correct owner_fingerprint."""
    from _lib.entitlement import ownership_fingerprint
    subject_key = f"fleet#{fleet_id}"
    fp = ownership_fingerprint(sold_to=sold_to, subject_key=subject_key)
    ts = "2026-11-01T00:00:00.000Z"
    client.put_item(TableName=GRANTS_TABLE, Item={
        "grant_key": {"S": f"vin#{vin}"},
        "product_id": {"S": product_id},
        "target_type": {"S": "vin"},
        "state": {"S": "granted"},
        "granted_at": {"S": ts},
        "granted_by": {"S": "test"},
        "owner_fingerprint": {"S": fp},
        "updated_at": {"S": ts},
        "request_id": {"S": "req-seed-001"},
    })


from _lib.entitlement import ownership_fingerprint  # noqa: E402


def seed_fleet_grant(client, *, fleet_id=FLEET_ID, product_id=PRODUCT_ID,
                     covered_sold_to=None):
    """Seed an active fleet grant."""
    if covered_sold_to is None:
        covered_sold_to = {VIN1: "CUST-001", VIN2: "-"}
    ts = "2026-11-01T00:00:00.000Z"
    client.put_item(TableName=GRANTS_TABLE, Item={
        "grant_key": {"S": f"fleet#{fleet_id}"},
        "product_id": {"S": product_id},
        "target_type": {"S": "fleet"},
        "state": {"S": "granted"},
        "granted_at": {"S": ts},
        "granted_by": {"S": "test"},
        # Rows carry each member's ownership fingerprint (review c1 W1); the
        # helper still takes VIN -> sold_to for readability.
        "covered_owners": {"M": {
            k: {"S": ownership_fingerprint(sold_to=None if v == "-" else v,
                                           subject_key=f"fleet#{fleet_id}")}
            for k, v in covered_sold_to.items()}},
        "updated_at": {"S": ts},
        "request_id": {"S": "req-seed-002"},
    })


def seed_fleet_consent(client, *, fleet_id=FLEET_ID, purpose=PRODUCT_PURPOSE,
                       state="granted", explicit=True):
    """Seed a fleet consent record (state=granted or revoked)."""
    subject_key = f"fleet#{fleet_id}"
    ts_granted = "2026-11-01T00:00:00.000Z"
    item = {
        "pk": {"S": f"subject#{subject_key}"},
        "sk": {"S": f"purpose#{purpose}"},
        "subject_key": {"S": subject_key},
        "subject_type": {"S": "fleet_customer"},
        "purpose": {"S": purpose},
        "state": {"S": state},
        "explicit": {"BOOL": explicit},
        "notice_version": {"S": "v1.0"},
        "channel": {"S": "fleet_agreement"},
        "granted_at": {"S": ts_granted},
        "updated_at": {"S": ts_granted},
    }
    if state == "revoked":
        item["revoked_at"] = {"S": "2026-11-05T00:00:00.000Z"}
    client.put_item(TableName=CONSENT_TABLE, Item=item)


def seed_stats(client, *, sub_id=SUB_ID, day=None, delivered=0,
               withheld=None, last_pull_at=None,
               vins_delivered=None, vins_withheld=None):
    """Seed one delivery-stats row for sub_id and day.

    vins_delivered: list/set of VINs delivered (seeds vins_delivered SS attr).
    vins_withheld: dict of reason → [VINs] (seeds vins_<reason> SS attrs).
    """
    if day is None:
        day = datetime.now(timezone.utc).date()
    day_str = day.isoformat()
    ts = last_pull_at or datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    item: dict = {
        "subscription_id": {"S": sub_id},
        "sk": {"S": f"day#{day_str}"},
        "delivered": {"N": str(delivered)},
        "last_pull_at": {"S": ts},
        "product_id": {"S": PRODUCT_ID},
    }
    for reason, count in (withheld or {}).items():
        item[f"withheld_{reason}"] = {"N": str(count)}

    if vins_delivered:
        item["vins_delivered"] = {"SS": list(vins_delivered)}

    for reason, vins in (vins_withheld or {}).items():
        if vins:
            item[f"vins_{reason}"] = {"SS": list(vins)}

    client.put_item(TableName=STATS_TABLE, Item=item)


# ---------------------------------------------------------------------------
# Event builder helpers
# ---------------------------------------------------------------------------


def _operator_event(*, groups=("connected-services",), email="operator@example.com",
                    sub="op-sub-uuid"):
    return {
        "requestContext": {
            "requestId": "test-req-001",
            "authorizer": {
                "claims": {
                    "sub": sub,
                    "email": email,
                    "cognito:groups": ",".join(groups) if groups else "",
                    "aud": "cs-portal-test-client",
                    "token_use": "id",
                }
            },
        },
    }


def coverage_event(product_id=PRODUCT_ID, days=7, groups=("connected-services",)):
    ev = _operator_event(groups=groups)
    ev["httpMethod"] = "GET"
    ev["resource"] = "/admin/products/{productId}/coverage"
    ev["pathParameters"] = {"productId": product_id}
    ev["queryStringParameters"] = {"days": str(days)}
    return ev


def delivery_event(product_id=PRODUCT_ID, days=7, groups=("connected-services",)):
    ev = _operator_event(groups=groups)
    ev["httpMethod"] = "GET"
    ev["resource"] = "/admin/products/{productId}/delivery"
    ev["pathParameters"] = {"productId": product_id}
    ev["queryStringParameters"] = {"days": str(days)}
    return ev


def consent_coverage_event(groups=("connected-services",)):
    ev = _operator_event(groups=groups)
    ev["httpMethod"] = "GET"
    ev["resource"] = "/admin/consent/coverage"
    ev["pathParameters"] = {}
    ev["queryStringParameters"] = {}
    return ev


def consent_vehicle_event(vin=VIN1, groups=("connected-services",)):
    ev = _operator_event(groups=groups)
    ev["httpMethod"] = "GET"
    ev["resource"] = "/admin/consent/vehicles/{vin}"
    ev["pathParameters"] = {"vin": vin}
    ev["queryStringParameters"] = {}
    return ev


def consent_requests_event(groups=("connected-services",)):
    ev = _operator_event(groups=groups)
    ev["httpMethod"] = "GET"
    ev["resource"] = "/admin/consent/requests"
    ev["pathParameters"] = {}
    ev["queryStringParameters"] = {}
    return ev


@pytest.fixture(autouse=True)
def _cs_portal_client_id_env(monkeypatch):
    """Prompt 302: operator grants need ``aud`` == env ``CS_PORTAL_CLIENT_ID``."""
    monkeypatch.setenv("CS_PORTAL_CLIENT_ID", "cs-portal-test-client")
