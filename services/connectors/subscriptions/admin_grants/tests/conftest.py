# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Path shim + env-var defaults and moto table fixtures for admin_grants tests.

All tables are created with `mock_aws()` so every test runs against a real
moto DDB implementation — no stubbed clients, no MagicMock for DDB.

Table structure mirrors spec 2026-11-09-cs-data-products D13 and
interfaces.md § Group 3.
"""
import hashlib
import os
import sys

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
# Table-name constants (used by both conftest and test_handler)
# ---------------------------------------------------------------------------

GRANTS_TABLE = "test-data-grants"
CONSENT_TABLE = "test-consent"
VEHICLES_TABLE = "test-vehicles"
FLEETS_TABLE = "test-fleets"
SUBS_TABLE = "test-subs"
PROFILES_TABLE = "test-profiles"

# ---------------------------------------------------------------------------
# Test data constants
# ---------------------------------------------------------------------------

PRODUCT_ID = "charging-sessions-v1"
PRODUCT_PURPOSE = "energy_and_charging"
VIN1 = "MRDN0000001000003"
VIN2 = "MRDN0000001000004"
FLEET_ID = "demo-lastmile-delivery"
FLEET_TYPE = "commercial"
FLEET_REF = "flt_" + hashlib.sha256(FLEET_ID.encode()).hexdigest()[:10]
VEHICLE_ID1 = "veh-00001"
VEHICLE_ID2 = "veh-00002"
CONSUMER_ID = "sub-operator-test"
SUB_ID = "sub-00001"
LABEL = "Acme Fleet Platform"

# ---------------------------------------------------------------------------
# AWS credential stubs (moto requires them to be set)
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
    """Moto-mocked DDB client with all six tables created and env vars set."""
    env_patch = {
        "DATA_GRANTS_TABLE_NAME": GRANTS_TABLE,
        "CONSENT_TABLE_NAME": CONSENT_TABLE,
        "VEHICLES_TABLE_NAME": VEHICLES_TABLE,
        "FLEETS_TABLE_NAME": FLEETS_TABLE,
        "SUBSCRIPTION_PLANE_TABLE_NAME": SUBS_TABLE,
        "SUBSCRIBER_PROFILES_TABLE_NAME": PROFILES_TABLE,
        # Ensure the handler creates its client in the same region as the tables
        # (tables are created with region_name="us-east-1" below).
        "AWS_DEFAULT_REGION": "us-east-1",
    }
    with mock_aws():
        import admin_grants.handler as h  # noqa: F401 — resets the cached client

        # Reset the module-level client cache so each test gets a fresh moto client
        import admin_grants.handler as _h_mod
        _h_mod._ddb_client = None

        client = boto3.client("dynamodb", region_name="us-east-1")

        # 1. Grants table (PK grant_key, SK product_id; GSI product-index)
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

        # 2. Consent table (PK pk, SK sk)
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
            KeySchema=[
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
            ],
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

        # 4. Fleets table (PK fleetId)
        client.create_table(
            TableName=FLEETS_TABLE,
            KeySchema=[{"AttributeName": "fleetId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "fleetId", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # 5. Subscription plane table (PK subscription_id; GSI ConsumerIdIndex)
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

        # 6. Subscriber profiles table (PK subscriber_id)
        client.create_table(
            TableName=PROFILES_TABLE,
            KeySchema=[{"AttributeName": "subscriber_id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "subscriber_id", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # Seed the fleet row
        client.put_item(
            TableName=FLEETS_TABLE,
            Item={
                "fleetId": {"S": FLEET_ID},
                "fleetType": {"S": FLEET_TYPE},
                "fleetName": {"S": "Last Mile Delivery (internal)"},  # must NOT leak in responses
            },
        )

        # Seed vehicles
        client.put_item(
            TableName=VEHICLES_TABLE,
            Item={
                "vehicleId": {"S": VEHICLE_ID1},
                "vin": {"S": VIN1},
                "fleetId": {"S": FLEET_ID},
                "sold_to": {"S": "CUST-001"},
            },
        )
        client.put_item(
            TableName=VEHICLES_TABLE,
            Item={
                "vehicleId": {"S": VEHICLE_ID2},
                "vin": {"S": VIN2},
                "fleetId": {"S": FLEET_ID},
            },
        )

        # Seed a subscriber profile
        client.put_item(
            TableName=PROFILES_TABLE,
            Item={
                "subscriber_id": {"S": CONSUMER_ID},
                "label": {"S": LABEL},
                "recipient_category": {"S": "fleet_platform"},
                "created_at": {"S": "2026-11-01T00:00:00.000Z"},
                "updated_at": {"S": "2026-11-01T00:00:00.000Z"},
            },
        )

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
# Event builder helpers
# ---------------------------------------------------------------------------


def _operator_event(*, groups=("connected-services",), email="operator@example.com",
                    sub="op-sub-uuid"):
    """Return base Cognito authorizer claims for an operator."""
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


def get_event(*, product, fleet_ref=None, state=None, cursor=None,
              groups=("connected-services",)):
    """Build a GET /admin/grants event."""
    params: dict = {"product": product}
    if fleet_ref:
        params["fleet_ref"] = fleet_ref
    if state:
        params["state"] = state
    if cursor:
        params["cursor"] = cursor
    ev = _operator_event(groups=groups)
    ev["httpMethod"] = "GET"
    ev["resource"] = "/admin/grants"
    ev["queryStringParameters"] = params
    return ev


def post_event(*, body: dict, resource="/admin/grants",
               groups=("connected-services",)):
    """Build a POST event for grant or revoke."""
    ev = _operator_event(groups=groups)
    ev["httpMethod"] = "POST"
    ev["resource"] = resource
    ev["body"] = __import__("json").dumps(body)
    return ev


@pytest.fixture(autouse=True)
def _cs_portal_client_id_env(monkeypatch):
    """Prompt 302: operator grants need ``aud`` == env ``CS_PORTAL_CLIENT_ID``."""
    monkeypatch.setenv("CS_PORTAL_CLIENT_ID", "cs-portal-test-client")
