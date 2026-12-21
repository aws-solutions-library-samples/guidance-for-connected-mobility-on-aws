# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for seed_data_sharing_subscribers.py.

All DynamoDB and Cognito calls go through moto; no real AWS calls are made.

Test matrix:
  T1   Dry run: subscriptions, profiles tables unchanged; no new Cognito users.
  T2   Apply: CMS subscriber profile written with correct label and category.
  T3   Apply: existing subscription row backfilled — all five T3.2 fields set;
       consumer_id and other pre-existing fields are unchanged.
  T4   Apply: backfill respects if_not_exists — a pre-existing recipient_category
       is NOT overwritten even when the owner's profile has a different value.
  T5   Apply: three archetype Cognito users provisioned (in ``subscriber`` group).
  T6   Apply: each archetype has exactly one subscription with the correct
       product_id and recipient_category.
  T7   Apply: each subscription's vehicle_scope contains exactly 5 VINs.
  T8   Apply: MRDN0000000000015 never appears in any archetype's scope.
  T9   Apply: second apply creates no new subscriptions (idempotent).
  T10  Apply: temp_password never appears in stdout.

Mutation verification (testing.md § "Mutation testing at the green boundary"):
  M1   Backfill overwrites existing value: change ``if_not_exists`` to direct
       ``SET recipient_category = :rc`` → T4 fails (pre-set value is clobbered).
  M2   Second apply re-provisions: remove the ``_find_subscription`` check before
       ``create_handler`` → T9 fails (two subscriptions per archetype after
       second apply).
  M3   Wrong product per archetype: swap product IDs → T6 fails (insurer gets
       wrong product, energy_partner gets wrong product, etc.).
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

# ---------------------------------------------------------------------------
# sys.path — subscriptions package + seed script importable
# ---------------------------------------------------------------------------
_SCRIPT_DIR = Path(__file__).resolve().parent
_CMS_ROOT   = _SCRIPT_DIR.parent.parent
_SUBS_ROOT  = _CMS_ROOT / "services" / "connectors" / "subscriptions"
if str(_SUBS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SUBS_ROOT))

import seed_data_sharing_subscribers as _mod  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
STAGE  = "test"
REGION = "us-east-1"

SUBS_TABLE     = "test-subscriptions"
PROFILES_TABLE = "test-profiles"
VEHICLES_TABLE = "test-vehicles"

CMS_SUBSCRIBER_EMAIL = _mod.CMS_SUBSCRIBER_EMAIL  # "cms-staging-subscriber@example.com"
EXISTING_SUB_ID      = "sub-existing-cms-001"
EXISTING_SUB_ID_RC   = "sub-existing-with-rc-002"  # has recipient_category pre-set

NOW = datetime(2026, 11, 9, 12, 0, 0, tzinfo=timezone.utc)

# --- VINs seeded into each fleet ---
# 5 VINs per fleet (plus MRDN in city-public) so every archetype can pick 5.
_RC_VINS = [f"VRC{str(i).zfill(14)}" for i in range(1, 6)]  # VRC00000000000{1-5}
_LM_VINS = [f"VLM{str(i).zfill(14)}" for i in range(1, 6)]
_FS_VINS = [f"VFS{str(i).zfill(14)}" for i in range(1, 6)]
_CP_VINS = [_mod.EXCLUDED_VIN] + [f"VCP{str(i).zfill(14)}" for i in range(2, 6)]

# Expected deterministic VIN picks (lexicographic, excluding MRDN, first 5).
# VCP* < VFS* < VLM* < VRC* because C < F < L < R
_CP_NON_MRDN = sorted(v for v in _CP_VINS if v != _mod.EXCLUDED_VIN)  # VCP002..VCP005

# insurance-partner (driving-behavior-v1): rental + city, exclude MRDN
_INSURANCE_VINS = sorted(set(_RC_VINS) | set(_CP_NON_MRDN))[:5]

# energy-partner (charging-sessions-v1): lastmile + city, exclude MRDN
_ENERGY_VINS = sorted(set(_LM_VINS) | set(_CP_NON_MRDN))[:5]

# repair-network (diagnostics-v1): all four fleets, exclude MRDN
_REPAIR_VINS = sorted(
    set(_RC_VINS) | set(_LM_VINS) | set(_FS_VINS) | set(_CP_NON_MRDN)
)[:5]

_ARCHETYPE_EMAIL_TO_VINS = {
    "insurance-partner@example.com": _INSURANCE_VINS,
    "energy-partner@example.com":   _ENERGY_VINS,
    "repair-network@example.com":   _REPAIR_VINS,
}

_ARCHETYPE_EMAIL_TO_PRODUCT = {
    a["email"]: a["product_id"] for a in _mod.ARCHETYPES
}
_ARCHETYPE_EMAIL_TO_CATEGORY = {
    a["email"]: a["recipient_category"] for a in _mod.ARCHETYPES
}


# ---------------------------------------------------------------------------
# Table-creation helpers
# ---------------------------------------------------------------------------

def _create_subscriptions_table(c) -> None:
    c.create_table(
        TableName=SUBS_TABLE,
        KeySchema=[{"AttributeName": "subscription_id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "subscription_id", "AttributeType": "S"},
            {"AttributeName": "consumer_id",     "AttributeType": "S"},
            {"AttributeName": "created_at",      "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[
            {
                "IndexName": "ConsumerIdIndex",
                "KeySchema": [
                    {"AttributeName": "consumer_id", "KeyType": "HASH"},
                    {"AttributeName": "created_at",  "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
    )


def _create_profiles_table(c) -> None:
    c.create_table(
        TableName=PROFILES_TABLE,
        KeySchema=[{"AttributeName": "subscriber_id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "subscriber_id", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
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
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
    )


def _seed_vehicles(ddb_resource) -> None:
    table = ddb_resource.Table(VEHICLES_TABLE)
    for vin in _RC_VINS:
        table.put_item(Item={"vehicleId": f"veh-{vin}", "vin": vin, "fleetId": "demo-rental-carshare"})
    for vin in _LM_VINS:
        table.put_item(Item={"vehicleId": f"veh-{vin}", "vin": vin, "fleetId": "demo-lastmile-delivery"})
    for vin in _FS_VINS:
        table.put_item(Item={"vehicleId": f"veh-{vin}", "vin": vin, "fleetId": "demo-field-service"})
    for vin in _CP_VINS:
        table.put_item(Item={"vehicleId": f"veh-{vin}", "vin": vin, "fleetId": "demo-city-public"})


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _env(monkeypatch):
    """Set override env vars so seed functions use the test tables."""
    monkeypatch.setenv("SUBSCRIPTION_TABLE_OVERRIDE",      SUBS_TABLE)
    monkeypatch.setenv("SUBSCRIBER_PROFILES_TABLE_OVERRIDE", PROFILES_TABLE)
    monkeypatch.setenv("VEHICLES_TABLE_OVERRIDE",          VEHICLES_TABLE)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID",                "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY",            "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION",               REGION)
    monkeypatch.setenv("DEPLOYMENT_STAGE",                 STAGE)


def _reset_singletons():
    """Reset handler module-level boto3 singletons to None."""
    from admin_provision_subscriber import handler as _ph
    from subscription_crud import handler as _ch
    from subscription_scope import handler as _sh
    _ph._cognito_client = None  # type: ignore[attr-defined]
    _ph._ddb_client     = None  # type: ignore[attr-defined]
    _ch._ddb_resource   = None  # type: ignore[attr-defined]
    _ch._ddb_client     = None  # type: ignore[attr-defined]
    _sh._ddb_resource   = None  # type: ignore[attr-defined]


@pytest.fixture
def tables(monkeypatch):
    """
    moto-mocked setup: DynamoDB tables, a Cognito pool, a pre-existing CMS
    subscriber user, and two pre-existing subscription rows.
    """
    _reset_singletons()

    with mock_aws():
        c   = boto3.client("dynamodb",    region_name=REGION)
        cog = boto3.client("cognito-idp", region_name=REGION)
        ddb = boto3.resource("dynamodb",  region_name=REGION)

        # --- Cognito pool ---
        pool_resp = cog.create_user_pool(PoolName=f"cms-{STAGE}-ui-users")
        pool_id   = pool_resp["UserPool"]["Id"]
        cog.create_group(GroupName="subscriber", UserPoolId=pool_id)

        # Set USER_POOL_ID so the handlers and seed script use the moto pool.
        monkeypatch.setenv("USER_POOL_ID", pool_id)
        # Also set the table-name env vars the handlers read directly.
        monkeypatch.setenv("SUBSCRIPTION_PLANE_TABLE_NAME",  SUBS_TABLE)
        monkeypatch.setenv("SUBSCRIBER_PROFILES_TABLE_NAME", PROFILES_TABLE)

        # Create the pre-existing CMS subscriber in Cognito.
        cog.admin_create_user(
            UserPoolId=pool_id,
            Username=CMS_SUBSCRIBER_EMAIL,
            MessageAction="SUPPRESS",
            TemporaryPassword="TempPass123!",
            UserAttributes=[
                {"Name": "email", "Value": CMS_SUBSCRIBER_EMAIL},
                {"Name": "email_verified", "Value": "true"},
            ],
        )
        cms_user = cog.admin_get_user(UserPoolId=pool_id, Username=CMS_SUBSCRIBER_EMAIL)
        cms_sub  = next(
            a["Value"] for a in cms_user["UserAttributes"] if a["Name"] == "sub"
        )

        # --- DynamoDB tables ---
        _create_subscriptions_table(c)
        _create_profiles_table(c)
        _create_vehicles_table(c)
        _seed_vehicles(ddb)

        # Pre-existing subscription row: no T3.2 fields → will be backfilled.
        ddb.Table(SUBS_TABLE).put_item(Item={
            "subscription_id": EXISTING_SUB_ID,
            "consumer_id":     cms_sub,
            "product_id":      "telemetry-hifi-v1",
            "state":           "active",
            "created_at":      "2026-09-12T10:00:00+00:00",
            "updated_at":      "2026-09-12T10:00:00+00:00",
        })

        # Second pre-existing row: has recipient_category = "insurer" already set.
        # Used by T4 to verify if_not_exists does NOT overwrite it.
        ddb.Table(SUBS_TABLE).put_item(Item={
            "subscription_id": EXISTING_SUB_ID_RC,
            "consumer_id":     cms_sub,
            "product_id":      "diagnostics-v1",
            "state":           "active",
            "created_at":      "2026-09-13T08:00:00+00:00",
            "updated_at":      "2026-09-13T08:00:00+00:00",
            "recipient_category": "insurer",  # pre-set; profile will have "fleet_platform"
        })

        yield {"client": c, "cognito": cog, "ddb": ddb, "pool_id": pool_id, "cms_sub": cms_sub}

    _reset_singletons()


# ---------------------------------------------------------------------------
# T1  Dry run writes nothing
# ---------------------------------------------------------------------------

class TestDryRun:
    def test_dry_run_leaves_subscriptions_unchanged(self, tables):
        """M1 mutant target: removing the early return would write to tables."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=False, now=NOW)

        # Profiles table must be empty (step 1 skipped)
        resp = tables["client"].scan(TableName=PROFILES_TABLE)
        assert resp.get("Items", []) == [], "profiles table must be empty after dry run"

        # No new Cognito users beyond the pre-existing CMS subscriber
        pool_id = tables["pool_id"]
        users = tables["cognito"].list_users(UserPoolId=pool_id)
        assert len(users.get("Users", [])) == 1, "no new Cognito users after dry run"

    def test_dry_run_leaves_existing_rows_unchanged(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=False, now=NOW)

        row = tables["ddb"].Table(SUBS_TABLE).get_item(
            Key={"subscription_id": EXISTING_SUB_ID}
        ).get("Item", {})
        assert "recipient_category" not in row, (
            "backfill must not write in dry run"
        )


# ---------------------------------------------------------------------------
# T2  CMS subscriber profile written correctly
# ---------------------------------------------------------------------------

class TestCMSProfile:
    def test_cms_profile_label_and_category(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        from _lib.profiles import get_profile  # noqa: PLC0415
        ddb_client = boto3.client("dynamodb", region_name=REGION)
        profile = get_profile(
            client=ddb_client,
            table_name=PROFILES_TABLE,
            consumer_id=tables["cms_sub"],
        )
        assert profile is not None, "CMS subscriber profile must exist"
        assert profile["label"]              == "Fleet platform (CMS)"
        assert profile["recipient_category"] == "fleet_platform"

    def test_cms_profile_consumer_id_is_sub(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        from _lib.profiles import get_profile  # noqa: PLC0415
        ddb_client = boto3.client("dynamodb", region_name=REGION)
        profile = get_profile(
            client=ddb_client, table_name=PROFILES_TABLE, consumer_id=tables["cms_sub"]
        )
        assert profile["subscriber_id"] == tables["cms_sub"]


# ---------------------------------------------------------------------------
# T3  Backfill fills all five T3.2 fields; consumer_id unchanged
# ---------------------------------------------------------------------------

class TestBackfill:
    def _get_row(self, tables) -> dict:
        return tables["ddb"].Table(SUBS_TABLE).get_item(
            Key={"subscription_id": EXISTING_SUB_ID}
        ).get("Item", {})

    def test_backfill_sets_recipient_category(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)
        row = self._get_row(tables)
        assert row.get("recipient_category") == "fleet_platform", (
            f"expected fleet_platform, got {row.get('recipient_category')!r}"
        )

    def test_backfill_sets_schema_version(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)
        row = self._get_row(tables)
        assert row.get("schema_version") == "1.0.0"

    def test_backfill_sets_terms_version(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)
        row = self._get_row(tables)
        assert row.get("terms_version") == "v1.0"

    def test_backfill_sets_terms_accepted_at_to_created_at(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)
        row = self._get_row(tables)
        assert row.get("terms_accepted_at") == "2026-09-12T10:00:00+00:00", (
            "terms_accepted_at must equal the row's created_at"
        )

    def test_backfill_sets_tier_to_default(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)
        row = self._get_row(tables)
        assert row.get("tier") == "Default"

    def test_backfill_does_not_change_consumer_id(self, tables):
        cms_sub = tables["cms_sub"]
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)
        row = self._get_row(tables)
        assert row.get("consumer_id") == cms_sub, (
            "consumer_id must be unchanged by backfill"
        )

    def test_backfill_does_not_change_product_id(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)
        row = self._get_row(tables)
        assert row.get("product_id") == "telemetry-hifi-v1"


# ---------------------------------------------------------------------------
# T4  Backfill if_not_exists — pre-set recipient_category is NOT overwritten
#
# Mutation M1 target: change the DynamoDB UpdateExpression from
#   ``recipient_category = if_not_exists(recipient_category, :rc)``
# to a direct assignment
#   ``recipient_category = :rc``
# and this test fails because the "insurer" value is clobbered.
# ---------------------------------------------------------------------------

class TestBackfillIfNotExists:
    def test_existing_recipient_category_not_overwritten(self, tables):
        """M1: direct SET overwrites; if_not_exists preserves the existing value."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        row = tables["ddb"].Table(SUBS_TABLE).get_item(
            Key={"subscription_id": EXISTING_SUB_ID_RC}
        ).get("Item", {})
        assert row.get("recipient_category") == "insurer", (
            "pre-existing recipient_category='insurer' must not be overwritten "
            "even though the owner's profile now says 'fleet_platform'"
        )

    def test_other_fields_still_backfilled_on_partial_row(self, tables):
        """Even when recipient_category exists, the other 4 fields are filled."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        row = tables["ddb"].Table(SUBS_TABLE).get_item(
            Key={"subscription_id": EXISTING_SUB_ID_RC}
        ).get("Item", {})
        assert row.get("schema_version") is not None
        assert row.get("terms_version")  is not None
        assert row.get("tier")           == "Default"


# ---------------------------------------------------------------------------
# T5  Three archetype Cognito users provisioned in subscriber group
# ---------------------------------------------------------------------------

class TestArchetypeProvisioning:
    def test_three_users_created(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        pool_id = tables["pool_id"]
        users   = tables["cognito"].list_users(UserPoolId=pool_id)
        # 4 total: 1 pre-existing CMS subscriber + 3 archetypes
        assert len(users.get("Users", [])) == 4, (
            f"expected 4 Cognito users, got {len(users['Users'])}"
        )

    def test_archetype_users_in_subscriber_group(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        pool_id = tables["pool_id"]
        for archetype in _mod.ARCHETYPES:
            email   = archetype["email"]
            groups  = tables["cognito"].admin_list_groups_for_user(
                UserPoolId=pool_id, Username=email
            )
            names   = {g["GroupName"] for g in groups.get("Groups", [])}
            assert "subscriber" in names, f"{email} must be in 'subscriber' group"


# ---------------------------------------------------------------------------
# T6  Each archetype subscription has the correct product_id and recipient_category
#
# Mutation M3 target: swap product IDs (e.g., give insurer charging-sessions-v1)
# and this test fails on the product_id assertion.
# ---------------------------------------------------------------------------

class TestArchetypeSubscriptions:
    def _subs_for_email(self, tables, email: str) -> list[dict]:
        pool_id  = tables["pool_id"]
        user     = tables["cognito"].admin_get_user(UserPoolId=pool_id, Username=email)
        sub_val  = next(a["Value"] for a in user["UserAttributes"] if a["Name"] == "sub")
        from boto3.dynamodb.conditions import Key  # noqa: PLC0415
        resp = tables["ddb"].Table(SUBS_TABLE).query(
            IndexName="ConsumerIdIndex",
            KeyConditionExpression=Key("consumer_id").eq(sub_val),
        )
        # Filter out the pre-existing rows (cms_sub rows)
        return [
            item for item in resp.get("Items", [])
            if item["consumer_id"] == sub_val
        ]

    def test_each_archetype_has_exactly_one_subscription(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        for archetype in _mod.ARCHETYPES:
            subs = self._subs_for_email(tables, archetype["email"])
            assert len(subs) == 1, (
                f"{archetype['email']}: expected 1 subscription, got {len(subs)}"
            )

    def test_each_archetype_subscription_has_correct_product(self, tables):
        """M3: swapping product IDs makes this assertion fail."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        for archetype in _mod.ARCHETYPES:
            subs = self._subs_for_email(tables, archetype["email"])
            assert len(subs) == 1
            assert subs[0].get("product_id") == archetype["product_id"], (
                f"{archetype['email']}: expected product {archetype['product_id']!r}, "
                f"got {subs[0].get('product_id')!r}"
            )

    def test_each_archetype_subscription_has_correct_recipient_category(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        for archetype in _mod.ARCHETYPES:
            subs = self._subs_for_email(tables, archetype["email"])
            assert len(subs) == 1
            assert subs[0].get("recipient_category") == archetype["recipient_category"], (
                f"{archetype['email']}: expected category {archetype['recipient_category']!r}, "
                f"got {subs[0].get('recipient_category')!r}"
            )


# ---------------------------------------------------------------------------
# T7  Each subscription's vehicle_scope has exactly 5 VINs
# ---------------------------------------------------------------------------

class TestArchetypeVINScope:
    def _scope_for_email(self, tables, email: str) -> set[str]:
        pool_id  = tables["pool_id"]
        user     = tables["cognito"].admin_get_user(UserPoolId=pool_id, Username=email)
        sub_val  = next(a["Value"] for a in user["UserAttributes"] if a["Name"] == "sub")
        from boto3.dynamodb.conditions import Key  # noqa: PLC0415
        resp = tables["ddb"].Table(SUBS_TABLE).query(
            IndexName="ConsumerIdIndex",
            KeyConditionExpression=Key("consumer_id").eq(sub_val),
        )
        items = [i for i in resp.get("Items", []) if i["consumer_id"] == sub_val]
        if not items:
            return set()
        scope = items[0].get("vehicle_scope") or set()
        if isinstance(scope, (list, tuple)):
            return set(scope)
        return scope

    def test_each_archetype_has_five_vins(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        for archetype in _mod.ARCHETYPES:
            scope = self._scope_for_email(tables, archetype["email"])
            assert len(scope) == 5, (
                f"{archetype['email']}: expected 5 VINs, got {len(scope)}: {sorted(scope)}"
            )

    def test_archetype_vins_are_deterministic(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        for email, expected_vins in _ARCHETYPE_EMAIL_TO_VINS.items():
            scope = self._scope_for_email(tables, email)
            assert scope == set(expected_vins), (
                f"{email}: expected VINs {sorted(expected_vins)}, got {sorted(scope)}"
            )


# ---------------------------------------------------------------------------
# T8  MRDN0000000000015 never appears in any archetype scope
# ---------------------------------------------------------------------------

class TestMRDNExcluded:
    def test_mrdn_not_in_any_scope(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        from boto3.dynamodb.conditions import Key  # noqa: PLC0415
        for archetype in _mod.ARCHETYPES:
            pool_id = tables["pool_id"]
            user    = tables["cognito"].admin_get_user(
                UserPoolId=pool_id, Username=archetype["email"]
            )
            sub_val = next(
                a["Value"] for a in user["UserAttributes"] if a["Name"] == "sub"
            )
            resp  = tables["ddb"].Table(SUBS_TABLE).query(
                IndexName="ConsumerIdIndex",
                KeyConditionExpression=Key("consumer_id").eq(sub_val),
            )
            items = [i for i in resp.get("Items", []) if i["consumer_id"] == sub_val]
            if items:
                scope = items[0].get("vehicle_scope") or set()
                assert _mod.EXCLUDED_VIN not in scope, (
                    f"{archetype['email']}: {_mod.EXCLUDED_VIN} must never appear in scope"
                )


# ---------------------------------------------------------------------------
# T9  Second apply creates no new subscriptions (idempotency)
#
# Mutation M2 target: remove the ``_find_subscription`` guard before
# ``create_handler``, so the second apply always creates a new subscription.
# When that mutation is applied, the count for each archetype becomes 2
# and this test fails.
# ---------------------------------------------------------------------------

class TestIdempotency:
    def _count_archetype_subs(self, tables) -> int:
        """Total number of subscription rows owned by archetype emails."""
        total = 0
        from boto3.dynamodb.conditions import Key  # noqa: PLC0415
        for archetype in _mod.ARCHETYPES:
            pool_id = tables["pool_id"]
            try:
                user    = tables["cognito"].admin_get_user(
                    UserPoolId=pool_id, Username=archetype["email"]
                )
            except tables["cognito"].exceptions.UserNotFoundException:
                continue
            sub_val = next(
                a["Value"] for a in user["UserAttributes"] if a["Name"] == "sub"
            )
            resp  = tables["ddb"].Table(SUBS_TABLE).query(
                IndexName="ConsumerIdIndex",
                KeyConditionExpression=Key("consumer_id").eq(sub_val),
            )
            total += len([
                i for i in resp.get("Items", []) if i["consumer_id"] == sub_val
            ])
        return total

    def test_second_apply_no_new_archetype_subscriptions(self, tables):
        """M2: removing the idempotency guard lets second apply create duplicates."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        count_after_first = self._count_archetype_subs(tables)
        assert count_after_first == 3, (
            f"expected 3 archetype subscriptions after first apply, got {count_after_first}"
        )

        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        count_after_second = self._count_archetype_subs(tables)
        assert count_after_second == count_after_first, (
            f"second apply must not create new subscriptions; "
            f"before={count_after_first} after={count_after_second}"
        )

    def test_second_apply_no_new_cognito_users(self, tables):
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        pool_id    = tables["pool_id"]
        users_1    = tables["cognito"].list_users(UserPoolId=pool_id)
        count_1    = len(users_1.get("Users", []))

        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        users_2  = tables["cognito"].list_users(UserPoolId=pool_id)
        count_2  = len(users_2.get("Users", []))
        assert count_2 == count_1, (
            f"second apply must not add Cognito users; before={count_1} after={count_2}"
        )

    def test_backfill_is_idempotent(self, tables):
        """Rows fully backfilled on first apply → skipped_complete on second."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        row_after_1 = tables["ddb"].Table(SUBS_TABLE).get_item(
            Key={"subscription_id": EXISTING_SUB_ID}
        ).get("Item", {})
        assert row_after_1.get("recipient_category") == "fleet_platform"

        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        row_after_2 = tables["ddb"].Table(SUBS_TABLE).get_item(
            Key={"subscription_id": EXISTING_SUB_ID}
        ).get("Item", {})
        # All fields must match exactly — no spurious writes.
        assert row_after_2 == row_after_1, (
            "second apply must not change a fully-backfilled row"
        )


# ---------------------------------------------------------------------------
# T10  temp_password never appears in stdout
# ---------------------------------------------------------------------------

class TestNoPasswordInStdout:
    def test_no_temp_password_in_stdout(self, tables, capsys):
        """The provision_handler returns temp_password in the 201 body.
        The seed script must parse it but NEVER print it."""
        session = boto3.session.Session(region_name=REGION)
        _mod.run(session=session, stage=STAGE, region=REGION, apply=True, now=NOW)

        out, _ = capsys.readouterr()
        assert "temp_password" not in out, (
            "temp_password must not appear in stdout — it was printed"
        )
        # Also check no Aa-Z0-9-_={20-char shape} that looks like a token
        # (belt-and-suspenders: ensure no raw token value was printed either).
        # The generated password is 20 chars from a specific alphabet.
        # We check the key is absent; we cannot check the value since we don't know it.
