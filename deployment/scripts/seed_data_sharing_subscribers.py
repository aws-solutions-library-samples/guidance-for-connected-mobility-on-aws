#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Seed the data-sharing subscriber profiles and archetypes for Connected Services.

All writes go through the API's own code:
  * ``_lib/profiles.put_profile``
  * ``admin_provision_subscriber.handler.provision_handler`` (operator event)
  * ``subscription_crud.handler.create_handler``           (subscriber event)
  * ``subscription_scope.handler.add_handler``             (subscriber event)

## What is seeded

Step 1  Profile for the existing CMS subscriber
        (``cms-staging-subscriber@example.com``): resolve its ``sub`` from the
        Cognito pool ``cms-{stage}-ui-users``, then write a profile via
        ``_lib/profiles.put_profile``.  Label ``Fleet platform (CMS)``,
        category ``fleet_platform``.  Idempotent: put_item always overwrites
        with the same values.

Step 2  Backfill every existing subscription row that is missing any of the
        five fields added by spec 2026-11-09-cs-data-products T3.2:
        ``recipient_category`` (from the row owner's profile),
        ``schema_version`` and ``terms_version`` (from the catalog for the
        row's product_id), ``terms_accepted_at`` (= ``created_at``),
        ``tier`` (= ``"Default"``).
        Each field is written only if absent (DynamoDB ``if_not_exists``);
        no other field is touched.  Rows whose owner has no profile are
        listed and skipped.

Step 3  Three subscriber archetypes, provisioned if missing:
        - ``insurance-partner@example.com``  label ``Insurance partner``
          category ``insurer``     product ``driving-behavior-v1``
          VINs from ``demo-rental-carshare`` and ``demo-city-public``
        - ``energy-partner@example.com``     label ``Energy and charging partner``
          category ``energy_partner``  product ``charging-sessions-v1``
          VINs from ``demo-lastmile-delivery`` and ``demo-city-public``
        - ``repair-network@example.com``     label ``Repair network``
          category ``repair_network``  product ``diagnostics-v1``
          VINs from all four managed fleets
        Each archetype gets one subscription (if it has none) and 5 VINs
        enrolled, picked deterministically (lexicographic sort, first 5),
        never ``MRDN0000000000015``.

## Idempotency

Running ``--apply`` twice is safe:
- Step 1: ``put_profile`` overwrites with identical values.
- Step 2: DynamoDB ``if_not_exists`` is a no-op when the field is present.
- Step 3: the provision handler returns 409 if the user already exists
  (sub is read from the 409 body); subscription creation is skipped if the
  consumer already holds a subscription for that product; VIN scope add is
  idempotent (DynamoDB set ADD).

## Usage

    # Dry-run (default) — prints plan, writes nothing:
    python3 deployment/scripts/seed_data_sharing_subscribers.py

    # Apply:
    python3 deployment/scripts/seed_data_sharing_subscribers.py --apply

    # Different stage/region:
    python3 deployment/scripts/seed_data_sharing_subscribers.py \\
        --stage prod --region us-east-1 --apply
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Attr, Key

# ---------------------------------------------------------------------------
# sys.path — make the subscriptions package importable
# ---------------------------------------------------------------------------
_SCRIPT_DIR = Path(__file__).resolve().parent
_CMS_ROOT = _SCRIPT_DIR.parent.parent
_SUBSCRIPTIONS_ROOT = _CMS_ROOT / "services" / "connectors" / "subscriptions"
if str(_SUBSCRIPTIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SUBSCRIPTIONS_ROOT))

from _lib import catalog as _catalog  # noqa: E402
from _lib import profiles as _profiles  # noqa: E402

# ---------------------------------------------------------------------------
# Seed definitions
# ---------------------------------------------------------------------------

CMS_SUBSCRIBER_EMAIL = "cms-staging-subscriber@example.com"
EXCLUDED_VIN = "MRDN0000000000015"
ARCHETYPE_VIN_COUNT = 5
ACTOR = "seed:data-sharing-demo"

#: CMS subscriber profile written in Step 1.
CMS_PROFILE = {
    "label":              "Fleet platform (CMS)",
    "recipient_category": "fleet_platform",
}

#: Three subscriber archetypes for Step 3.
ARCHETYPES = [
    {
        "email":              "insurance-partner@example.com",
        "label":              "Insurance partner",
        "recipient_category": "insurer",
        "product_id":         "driving-behavior-v1",
        "fleet_ids":          ["demo-rental-carshare", "demo-city-public"],
    },
    {
        "email":              "energy-partner@example.com",
        "label":              "Energy and charging partner",
        "recipient_category": "energy_partner",
        "product_id":         "charging-sessions-v1",
        "fleet_ids":          ["demo-lastmile-delivery", "demo-city-public"],
    },
    {
        "email":              "repair-network@example.com",
        "label":              "Repair network",
        "recipient_category": "repair_network",
        "product_id":         "diagnostics-v1",
        "fleet_ids":          [
            "demo-rental-carshare",
            "demo-lastmile-delivery",
            "demo-field-service",
            "demo-city-public",
        ],
    },
]


# ---------------------------------------------------------------------------
# Table / pool name helpers (env-override pattern from part A)
# ---------------------------------------------------------------------------

def _account_id(session) -> str:
    return session.client("sts").get_caller_identity()["Account"]


def _subscription_table_name(stage: str, region: str, account: str) -> str:
    override = os.environ.get("SUBSCRIPTION_TABLE_OVERRIDE", "").strip()
    if override:
        return override
    return f"cms-{stage}-storage-subscriptions-{region}-{account}"


def _profiles_table_name(stage: str, region: str, account: str) -> str:
    override = os.environ.get("SUBSCRIBER_PROFILES_TABLE_OVERRIDE", "").strip()
    if override:
        return override
    return f"cms-{stage}-storage-subscriber-profiles-{region}-{account}"


def _vehicles_table_name(stage: str) -> str:
    override = os.environ.get("VEHICLES_TABLE_OVERRIDE", "").strip()
    if override:
        return override
    return f"cms-{stage}-storage-vehicles"


def _pool_id(session, stage: str, region: str) -> str:
    """Resolve the Cognito user pool ID.

    Reads ``USER_POOL_ID`` env var directly (same convention as the provision
    handler) so that operators who already set it for CDK imports do not need
    a second variable.  Falls back to listing pools by the conventional name
    ``cms-{stage}-ui-users`` when the var is absent.
    """
    pid = os.environ.get("USER_POOL_ID", "").strip()
    if pid:
        return pid
    cog = session.client("cognito-idp", region_name=region)
    target = f"cms-{stage}-ui-users"
    paginator = cog.get_paginator("list_user_pools")
    for page in paginator.paginate(MaxResults=60):
        for pool in page.get("UserPools", []):
            if pool["Name"] == target:
                return pool["Id"]
    raise RuntimeError(
        f"USER_POOL_ID env var is not set and Cognito pool '{target}' "
        f"was not found in {region}"
    )


# ---------------------------------------------------------------------------
# Scan helpers
# ---------------------------------------------------------------------------

def _scan_all(table) -> list[dict]:
    """Full scan of a boto3 Table resource, following LastEvaluatedKey."""
    items: list[dict] = []
    kwargs: dict = {}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items") or [])
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return items


def _select_vins(
    ddb_resource,
    vehicles_table_name: str,
    fleet_ids: list[str],
    count: int,
) -> list[str]:
    """Return up to *count* VINs from *fleet_ids*, deterministically.

    Scans the vehicles table for members of each fleet; de-duplicates, excludes
    ``EXCLUDED_VIN``, sorts lexicographically, returns the first *count*.
    """
    table = ddb_resource.Table(vehicles_table_name)
    vins: set[str] = set()
    for fleet_id in fleet_ids:
        kwargs: dict = {"FilterExpression": Attr("fleetId").eq(fleet_id)}
        while True:
            resp = table.scan(**kwargs)
            for item in resp.get("Items", []):
                v = item.get("vin")
                if v and v != EXCLUDED_VIN:
                    vins.add(v)
            last = resp.get("LastEvaluatedKey")
            if not last:
                break
            kwargs["ExclusiveStartKey"] = last
    return sorted(vins)[:count]


# ---------------------------------------------------------------------------
# Cognito helpers
# ---------------------------------------------------------------------------

def _resolve_sub(cognito_client, pool_id: str, email: str) -> str | None:
    """Return the Cognito ``sub`` for *email*, or ``None`` if not found."""
    try:
        resp = cognito_client.admin_get_user(UserPoolId=pool_id, Username=email)
    except cognito_client.exceptions.UserNotFoundException:
        return None
    for attr in resp.get("UserAttributes", []):
        if attr["Name"] == "sub":
            return attr["Value"]
    return None


# ---------------------------------------------------------------------------
# Subscription helpers
# ---------------------------------------------------------------------------

def _find_subscription(
    ddb_resource,
    subs_table: str,
    consumer_id: str,
    product_id: str,
) -> dict | None:
    """Query ``ConsumerIdIndex`` and return a subscription row for this
    consumer + product, or ``None``."""
    table = ddb_resource.Table(subs_table)
    resp = table.query(
        IndexName="ConsumerIdIndex",
        KeyConditionExpression=Key("consumer_id").eq(consumer_id),
    )
    for item in resp.get("Items", []):
        if item.get("product_id") == product_id:
            return item
    return None


# ---------------------------------------------------------------------------
# In-process event builders
# ---------------------------------------------------------------------------

#: The provision handler honours ``connected-services`` only for the CS portal client's ID token (prompt 302).
#: This script calls the handler in-process with the operator's own AWS credentials, so there is no token to
#: present: ``_handler_env`` sets the handler's ``CS_PORTAL_CLIENT_ID`` to this value and ``_op_event`` uses it.
_IN_PROCESS_CLIENT_ID = "seed-data-sharing-in-process"


def _op_event(body: dict) -> dict:
    """API-Gateway event with operator (``connected-services``) claims."""
    return {
        "body": json.dumps(body),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "sub": ACTOR,
                    "cognito:groups": "connected-services",
                    "aud": _IN_PROCESS_CLIENT_ID,
                    "token_use": "id",
                }
            }
        },
    }


def _sub_event(consumer_sub: str, body: dict) -> dict:
    """API-Gateway event with subscriber claims (``cognito:groups: subscriber``)."""
    return {
        "body": json.dumps(body),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "sub": consumer_sub,
                    "cognito:groups": "subscriber",
                }
            }
        },
    }


def _scope_event(consumer_sub: str, subscription_id: str, vins: list[str]) -> dict:
    """API-Gateway event for ``POST /subscriptions/{id}/scope``."""
    return {
        "body": json.dumps({"vins": vins}),
        "pathParameters": {"id": subscription_id},
        "requestContext": {
            "authorizer": {
                "claims": {
                    "sub": consumer_sub,
                    "cognito:groups": "subscriber",
                }
            }
        },
    }


# ---------------------------------------------------------------------------
# Handler env context — sets vars handlers read, resets on exit
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def _handler_env(subs_table: str, profiles_table: str, pool_id: str, region: str):
    """Temporarily set the env vars that the three handlers read.

    Uses a try/finally to restore the original values even on exception,
    so the script does not permanently mutate the caller's environment.
    """
    keys = [
        ("SUBSCRIPTION_PLANE_TABLE_NAME", subs_table),
        ("SUBSCRIBER_PROFILES_TABLE_NAME", profiles_table),
        ("USER_POOL_ID", pool_id),
        ("AWS_DEFAULT_REGION", region),
        ("CS_PORTAL_CLIENT_ID", _IN_PROCESS_CLIENT_ID),
    ]
    old: dict[str, str | None] = {k: os.environ.get(k) for k, _ in keys}
    for k, v in keys:
        os.environ[k] = v
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _reset_handler_singletons() -> None:
    """Reset module-level boto3 singletons in the three handler modules.

    Forces each handler to re-create its client/resource on the next call,
    picking up the env vars just set by ``_handler_env``.
    """
    # Late imports so that the subscriptions package is on sys.path first.
    from admin_provision_subscriber import handler as _prov_h  # noqa: PLC0415
    from subscription_crud import handler as _crud_h  # noqa: PLC0415
    from subscription_scope import handler as _scope_h  # noqa: PLC0415

    _prov_h._cognito_client = None  # type: ignore[attr-defined]
    _prov_h._ddb_client = None  # type: ignore[attr-defined]
    _crud_h._ddb_resource = None  # type: ignore[attr-defined]
    _crud_h._ddb_client = None  # type: ignore[attr-defined]
    _scope_h._ddb_resource = None  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Plan output
# ---------------------------------------------------------------------------

def _print_plan(
    cms_sub: str | None,
    backfill_rows: list[dict],
    profiles: dict[str, dict],
    catalog_products: dict[str, dict],
    ddb: object,
    vehicles_table: str,
    now_iso: str,
) -> None:
    print("=== Data-sharing subscribers seed plan ===")
    print()

    print("Step 1  CMS subscriber profile")
    if cms_sub:
        print(f"  {CMS_SUBSCRIBER_EMAIL} → sub={cms_sub}")
        print(f"  label={CMS_PROFILE['label']!r}  category={CMS_PROFILE['recipient_category']!r}")
    else:
        print(f"  WARNING: {CMS_SUBSCRIBER_EMAIL} not found in pool — step 1 will be skipped")
    print()

    print("Step 2  Backfill existing subscription rows")
    for row in backfill_rows:
        cid = row.get("consumer_id", "")
        sid = row.get("subscription_id", "")
        pid = row.get("product_id", "")
        profile = profiles.get(cid)
        if profile:
            print(f"  would backfill: {sid}  owner={cid}  product={pid}  rc={profile.get('recipient_category')}")
        else:
            print(f"  SKIP: {sid}  owner={cid}  (no profile)")
    if not backfill_rows:
        print("  (no rows need backfill)")
    print()

    print(f"Step 3  Three archetype subscribers  (dry-run)")
    for archetype in ARCHETYPES:
        vins = _select_vins(ddb, vehicles_table, archetype["fleet_ids"], ARCHETYPE_VIN_COUNT)
        print(
            f"  {archetype['email']}: {archetype['label']} / "
            f"{archetype['recipient_category']} / {archetype['product_id']}"
        )
        print(f"    vins ({len(vins)}): {vins}")
    print()


# ---------------------------------------------------------------------------
# Core run function
# ---------------------------------------------------------------------------

def run(
    *,
    session,
    stage: str,
    region: str,
    apply: bool,
    now: datetime | None = None,
) -> None:
    """Execute the seed.  Prints a plan always; writes only when *apply* is True."""
    if now is None:
        now = datetime.now(timezone.utc)
    now_iso = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    account       = _account_id(session)
    subs_table    = _subscription_table_name(stage, region, account)
    profiles_tbl  = _profiles_table_name(stage, region, account)
    vehicles_tbl  = _vehicles_table_name(stage)
    pool          = _pool_id(session, stage, region)

    print(f"subscriptions table  : {subs_table}")
    print(f"profiles table       : {profiles_tbl}")
    print(f"vehicles table       : {vehicles_tbl}")
    print(f"pool id              : {pool}")
    print(f"stage                : {stage}")
    print(f"region               : {region}")
    print(f"dry-run              : {not apply}")
    print()

    # Shared AWS clients (seed script level — separate from handler singletons).
    ddb_client = session.client("dynamodb", region_name=region)
    ddb        = session.resource("dynamodb", region_name=region)
    cognito    = session.client("cognito-idp", region_name=region)

    # Load catalog once for backfill
    catalog_doc      = _catalog.load_catalog()
    catalog_products = {p["product_id"]: p for p in catalog_doc.get("products", [])}

    # Resolve CMS subscriber sub
    cms_sub = _resolve_sub(cognito, pool, CMS_SUBSCRIBER_EMAIL)

    # Gather backfill candidates (rows missing any T3.2 field)
    subs_table_res  = ddb.Table(subs_table)
    all_rows        = _scan_all(subs_table_res)
    backfill_rows   = [
        row for row in all_rows
        if any(f not in row for f in (
            "recipient_category", "schema_version",
            "terms_version", "terms_accepted_at", "tier",
        ))
    ]

    # Batch-load profiles for consumer_ids that appear in backfill candidates
    consumer_ids = list({r.get("consumer_id", "") for r in backfill_rows if r.get("consumer_id")})
    # Include the CMS subscriber so the dry-run plan is accurate even before apply.
    if cms_sub and cms_sub not in consumer_ids:
        consumer_ids.append(cms_sub)
    profiles_map = _profiles.get_profiles(
        client=ddb_client,
        table_name=profiles_tbl,
        consumer_ids=consumer_ids,
    ) if consumer_ids else {}

    _print_plan(cms_sub, backfill_rows, profiles_map, catalog_products, ddb, vehicles_tbl, now_iso)

    if not apply:
        print("Dry-run complete — pass --apply to write.")
        return

    # -------------------------------------------------------------------------
    # Step 1: Profile for existing CMS subscriber
    # -------------------------------------------------------------------------
    print("=== Step 1 / CMS subscriber profile ===")
    if cms_sub:
        _profiles.put_profile(
            client=ddb_client,
            table_name=profiles_tbl,
            consumer_id=cms_sub,
            label=CMS_PROFILE["label"],
            recipient_category=CMS_PROFILE["recipient_category"],
            now=now_iso,
        )
        print(f"  wrote profile for {CMS_SUBSCRIBER_EMAIL}  sub={cms_sub}")
        # Refresh the profiles map so Step 2 sees the newly written profile.
        profiles_map = _profiles.get_profiles(
            client=ddb_client,
            table_name=profiles_tbl,
            consumer_ids=consumer_ids,
        )
    else:
        print(f"  WARNING: {CMS_SUBSCRIBER_EMAIL} not found in pool — skipping")
    print()

    # -------------------------------------------------------------------------
    # Step 2: Backfill existing subscription rows
    # -------------------------------------------------------------------------
    print("=== Step 2 / Backfill existing subscription rows ===")
    backfilled         = 0
    skipped_complete   = len(all_rows) - len(backfill_rows)
    skipped_no_profile = 0

    for row in backfill_rows:
        cid     = row.get("consumer_id", "")
        profile = profiles_map.get(cid)
        if not profile:
            print(f"  SKIP {row.get('subscription_id')}  owner={cid}  (no profile)")
            skipped_no_profile += 1
            continue

        product  = catalog_products.get(row.get("product_id", ""), {})
        sv       = product.get("schema_version", "")
        tv       = product.get("terms_version", "")
        taa      = row.get("created_at", now_iso)
        rc       = profile["recipient_category"]

        subs_table_res.update_item(
            Key={"subscription_id": row["subscription_id"]},
            UpdateExpression=(
                "SET recipient_category    = if_not_exists(recipient_category,    :rc), "
                "    schema_version        = if_not_exists(schema_version,        :sv), "
                "    terms_version         = if_not_exists(terms_version,         :tv), "
                "    terms_accepted_at     = if_not_exists(terms_accepted_at,     :taa), "
                "    #tier                 = if_not_exists(#tier,                 :tr)"
            ),
            ExpressionAttributeNames={"#tier": "tier"},
            ExpressionAttributeValues={
                ":rc":  rc,
                ":sv":  sv,
                ":tv":  tv,
                ":taa": taa,
                ":tr":  "Default",
            },
        )
        backfilled += 1

    print(
        f"  backfilled={backfilled}  "
        f"skipped_complete={skipped_complete}  "
        f"skipped_no_profile={skipped_no_profile}"
    )
    print()

    # -------------------------------------------------------------------------
    # Step 3: Provision archetype subscribers
    # -------------------------------------------------------------------------
    print("=== Step 3 / Archetype subscribers ===")

    with _handler_env(subs_table, profiles_tbl, pool, region):
        _reset_handler_singletons()

        # Late imports after sys.path is set and env vars are in place.
        from admin_provision_subscriber import handler as _prov_h  # noqa: PLC0415
        from subscription_crud import handler as _crud_h  # noqa: PLC0415
        from subscription_scope import handler as _scope_h  # noqa: PLC0415

        for archetype in ARCHETYPES:
            email    = archetype["email"]
            label    = archetype["label"]
            category = archetype["recipient_category"]
            pid      = archetype["product_id"]
            fleet_ids = archetype["fleet_ids"]

            # --- 3a: Provision subscriber ---
            prov_resp = _prov_h.provision_handler(
                _op_event({
                    "email":              email,
                    "label":             label,
                    "recipient_category": category,
                }),
                None,
            )
            prov_status = prov_resp["statusCode"]
            prov_body   = json.loads(prov_resp["body"])

            if prov_status == 201:
                consumer_sub = prov_body["sub"]
                print(f"  provisioned: {email}  sub={consumer_sub}")
            elif prov_status == 409:
                consumer_sub = prov_body["sub"]
                print(f"  exists:      {email}  sub={consumer_sub}")
            else:
                raise RuntimeError(
                    f"provision_handler returned {prov_status} for {email}: "
                    f"{prov_body.get('error')}"
                )

            # --- 3b: Subscription (idempotent — skip if already exists) ---
            existing = _find_subscription(ddb, subs_table, consumer_sub, pid)
            if existing:
                subscription_id = existing["subscription_id"]
                print(f"    subscription exists: {subscription_id}  ({pid})")
            else:
                sub_resp = _crud_h.create_handler(
                    _sub_event(consumer_sub, {"product_id": pid}),
                    None,
                )
                if sub_resp["statusCode"] != 201:
                    raise RuntimeError(
                        f"create_handler returned {sub_resp['statusCode']} "
                        f"for {email}/{pid}"
                    )
                sub_body        = json.loads(sub_resp["body"])
                subscription_id = sub_body["subscription_id"]
                print(f"    created subscription: {subscription_id}  ({pid})")

            # --- 3c: VIN scope (idempotent — ADD to string set) ---
            vins = _select_vins(ddb, vehicles_tbl, fleet_ids, ARCHETYPE_VIN_COUNT)
            scope_resp = _scope_h.add_handler(
                _scope_event(consumer_sub, subscription_id, vins),
                None,
            )
            if scope_resp["statusCode"] != 200:
                raise RuntimeError(
                    f"add_handler returned {scope_resp['statusCode']} "
                    f"for {email}: {json.loads(scope_resp['body']).get('error')}"
                )
            scope_body = json.loads(scope_resp["body"])
            added     = scope_body.get("added", [])
            already   = scope_body.get("already_present", [])
            total     = scope_body.get("scope_size", 0)
            print(f"    vins: added={len(added)}  already_present={len(already)}  total={total}")

    print()
    print("Seed complete.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--stage",
        default=os.environ.get("DEPLOYMENT_STAGE", "staging"),
        help="Deployment stage (default: $DEPLOYMENT_STAGE or 'staging')",
    )
    p.add_argument(
        "--region",
        default=os.environ.get("AWS_DEFAULT_REGION", "us-west-2"),
        help="AWS region (default: $AWS_DEFAULT_REGION or 'us-west-2')",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="Write changes. Without this flag the script is a dry-run.",
    )
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    session = boto3.session.Session(region_name=args.region)
    run(session=session, stage=args.stage, region=args.region, apply=args.apply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
