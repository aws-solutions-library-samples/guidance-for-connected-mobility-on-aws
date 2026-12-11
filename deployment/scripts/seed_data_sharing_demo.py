#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Seed the data-sharing demo fixtures for Connected Services.

Writes the demo consent, authorization, grant, and DSR data used by the CS portal.
All writes go through ``_lib/consent.py`` and ``_lib/grants.py``; no direct
DynamoDB ``put_item`` calls.

## What is seeded

Step 1  Owner registry: ``MRDN0000000000015`` → ``owner#DRV-MRDN-0015``.

Step 2  Fleet authorizations (channel ``fleet_agreement``, explicit True, ``v1.0``)
        for all four managed fleets.  ``demo-field-service`` receives only
        ``fleet_operations`` and ``service_and_repair``; the others receive those two
        plus ``insurance`` and ``energy_and_charging``.

Step 3  Owner consent for ``owner#DRV-MRDN-0015`` (channel ``companion_app``):
        ``fleet_operations``, ``service_and_repair``, ``energy_and_charging`` granted;
        ``insurance`` granted then revoked (leaves a history trail).

Step 4  Fleet-level grants (actor ``seed:data-sharing-demo``):
        ``telemetry-hifi-v1`` and ``diagnostics-v1`` for all four fleets;
        ``charging-sessions-v1`` for ``demo-lastmile-delivery`` and
        ``demo-city-public``; ``driving-behavior-v1`` for
        ``demo-rental-carshare`` and ``demo-city-public``.

Step 5  Five DSR entries in different states/regimes (one is overdue).

## Idempotency

Running with ``--apply`` twice is safe, and a re-run never undoes a revoke
someone made after the first run.  Seeded consents (steps 2-3) are written only
when the subject has no record for that purpose; an existing record, granted or
revoked, is kept and printed as kept (review c3 W2).  Grants (step 4) use
``grant(only_missing=True)``, so a revoked or expired grant is listed as skipped,
not re-granted.  The ``insurance`` grant-then-revoke uses a pre-read too.

## Usage

    # Dry-run (default) — prints plan, writes nothing:
    python3 deployment/scripts/seed_data_sharing_demo.py

    # Apply:
    python3 deployment/scripts/seed_data_sharing_demo.py --apply

    # Different stage/region:
    python3 deployment/scripts/seed_data_sharing_demo.py \\
        --stage prod --region us-east-1 --apply
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Attr

_SCRIPT_DIR = Path(__file__).resolve().parent
_CMS_ROOT = _SCRIPT_DIR.parent.parent
_SUBSCRIPTIONS_ROOT = _CMS_ROOT / "services" / "connectors" / "subscriptions"
if str(_SUBSCRIPTIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SUBSCRIPTIONS_ROOT))

from _lib import consent as _consent  # noqa: E402
from _lib import gate as _gate        # noqa: E402
from _lib import grants as _grants    # noqa: E402
from _lib.entitlement import VehicleFacts  # noqa: E402

# ---------------------------------------------------------------------------
# Seed definitions
# ---------------------------------------------------------------------------

OWNER_VIN = "MRDN0000000000015"
OWNER_ID  = "DRV-MRDN-0015"

# decisions.md 2026-11-09 ~23:10Z item 5: fleet agreements and grants predate
# collection; back-date to 2025-01-01 so every record collected after that
# date is eligible for delivery.
FLEET_EFFECTIVE_AT = datetime(2025, 1, 1, tzinfo=timezone.utc)

FLEETS = [
    "demo-rental-carshare",
    "demo-lastmile-delivery",
    "demo-field-service",
    "demo-city-public",
]

# Fleet authorization purposes (channel fleet_agreement, explicit, v1.0).
# Spec: demo-field-service gets fleet_operations + service_and_repair only;
# the three others get those two plus insurance and energy_and_charging.
_ALL_FLEET_PURPOSES = [
    "fleet_operations",
    "insurance",
    "energy_and_charging",
    "service_and_repair",
]
_FIELD_SVC_PURPOSES = ["fleet_operations", "service_and_repair"]

FLEET_AUTH_PURPOSES: dict[str, list[str]] = {
    "demo-rental-carshare":   _ALL_FLEET_PURPOSES,
    "demo-lastmile-delivery": _ALL_FLEET_PURPOSES,
    "demo-field-service":     _FIELD_SVC_PURPOSES,
    "demo-city-public":       _ALL_FLEET_PURPOSES,
}

# Owner purposes: these three are granted; insurance is granted then revoked.
OWNER_GRANTED_PURPOSES = [
    "fleet_operations",
    "service_and_repair",
    "energy_and_charging",
]
OWNER_REVOKED_PURPOSES = ["insurance"]  # grant → revoke (leaves history)

# Fleet-level product grants.
# telemetry-hifi-v1 + diagnostics-v1 → all four.
# charging-sessions-v1 → lastmile + city-public.
# driving-behavior-v1 → rental-carshare + city-public.
FLEET_PRODUCTS: dict[str, list[str]] = {
    "demo-rental-carshare":   ["telemetry-hifi-v1", "diagnostics-v1",
                               "driving-behavior-v1"],
    "demo-lastmile-delivery": ["telemetry-hifi-v1", "diagnostics-v1",
                               "charging-sessions-v1"],
    "demo-field-service":     ["telemetry-hifi-v1", "diagnostics-v1"],
    "demo-city-public":       ["telemetry-hifi-v1", "diagnostics-v1",
                               "charging-sessions-v1", "driving-behavior-v1"],
}

ACTOR          = "seed:data-sharing-demo"
NOTICE_VERSION = "v1.0"


# ---------------------------------------------------------------------------
# DSR spec — five fixed entries (received_at derived from now for stability)
# ---------------------------------------------------------------------------

def _dsr_entries(now: datetime) -> list[dict]:
    """Five deterministic DSR entries; received_at offsets from *now*."""
    return [
        {
            "id":           "dsr-seed-001",
            "request_type": "access",
            "regime":       "ccpa",
            "subject_key":  f"owner#{OWNER_ID}",
            "received_at":  now - timedelta(days=5),
            "state":        "in_progress",
        },
        {
            "id":           "dsr-seed-002",
            "request_type": "deletion",
            "regime":       "gdpr",
            "subject_key":  "fleet#demo-rental-carshare",
            "received_at":  now - timedelta(days=2),
            "state":        "received",
        },
        {
            "id":           "dsr-seed-003",
            "request_type": "opt_out_of_sharing",
            "regime":       "ccpa",
            "subject_key":  "fleet#demo-lastmile-delivery",
            "received_at":  now - timedelta(days=30),
            "state":        "completed",
        },
        {
            "id":           "dsr-seed-004",
            "request_type": "access",
            "regime":       "gdpr",
            "subject_key":  "fleet#demo-field-service",
            "received_at":  now - timedelta(days=40),
            "state":        "received",
            # GDPR due = ~1 month; 40 days ago is overdue
        },
        {
            "id":           "dsr-seed-005",
            "request_type": "deletion",
            "regime":       "ccpa",
            "subject_key":  "fleet#demo-city-public",
            "received_at":  now - timedelta(days=10),
            "state":        "rejected",
        },
    ]


# ---------------------------------------------------------------------------
# Table-name helpers (env-override pattern from migrate_availability_to_grants)
# ---------------------------------------------------------------------------

def _account_id(session) -> str:
    return session.client("sts").get_caller_identity()["Account"]


def _consent_table_name(stage: str, region: str, account: str) -> str:
    override = os.environ.get("CONSENT_TABLE_OVERRIDE", "").strip()
    if override:
        return override
    return f"cms-{stage}-storage-consent-{region}-{account}"


def _grants_table_name(stage: str, region: str, account: str) -> str:
    override = os.environ.get("DATA_GRANTS_TABLE_OVERRIDE", "").strip()
    if override:
        return override
    return f"cms-{stage}-storage-data-grants-{region}-{account}"


def _vehicles_table_name(stage: str) -> str:
    override = os.environ.get("VEHICLES_TABLE_OVERRIDE", "").strip()
    if override:
        return override
    return f"cms-{stage}-storage-vehicles"


# ---------------------------------------------------------------------------
# Scan helpers
# ---------------------------------------------------------------------------

def _scan_fleet_vins(vehicles_table, fleet_id: str) -> dict[str, None]:
    """Scan the vehicles table for a fleet; return ``{vin: None}`` for plan display."""
    result: dict[str, None] = {}
    kwargs: dict = {"FilterExpression": Attr("fleetId").eq(fleet_id)}
    while True:
        resp = vehicles_table.scan(**kwargs)
        for item in resp.get("Items", []):
            vin = item.get("vin")
            if vin:
                result[vin] = None
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return result


def _load_fleet_facts(
    *,
    ddb_resource,
    client,
    vehicles_table_name: str,
    consent_table_name: str,
    grants_table_name: str,
    fleet_id: str,
) -> dict[str, VehicleFacts]:
    """Load ``VehicleFacts`` for all members of *fleet_id* using the gate loader.

    Respects the owner registry (consent table) so fleet members whose VIN is
    registered to an individual owner get the correct ``subject_key``.

    Returns ``{vin: VehicleFacts}``; VINs without a vehicle row are omitted.
    """
    vehicles_table = ddb_resource.Table(vehicles_table_name)
    resolved: dict[str, str] = {}
    kwargs: dict = {"FilterExpression": Attr("fleetId").eq(fleet_id)}
    while True:
        resp = vehicles_table.scan(**kwargs)
        for item in resp.get("Items", []):
            vin = item.get("vin")
            vehicle_id = item.get("vehicleId")
            if vin and vehicle_id:
                resolved[vin] = vehicle_id
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last

    if not resolved:
        return {}

    tables = _gate.GateTables(
        vehicles=vehicles_table_name,
        grants=grants_table_name,
        consent=consent_table_name,
    )
    return _gate.load_vehicle_facts(client=client, tables=tables, resolved=resolved)


# ---------------------------------------------------------------------------
# Idempotent grant-then-revoke helper
# ---------------------------------------------------------------------------

def _ensure_revoked_consent(
    *,
    client,
    table_name: str,
    subject_key: str,
    purpose: str,
    channel: str,
    actor: str,
    now: datetime,
    grant_req_id: str,
    revoke_req_id: str,
    grant_effective_at: datetime | None = None,
) -> int:
    """Ensure a consent ends in *revoked* state with a grant history entry.

    Idempotent:
    - Not existing → grant then revoke (2 ops, history gains 2 items).
    - Currently granted → revoke only (1 op, history gains 1 item).
    - Currently revoked → no-op, 0 ops.

    *grant_effective_at* is passed to record_consent for the grant op when given
    (revoke always uses real now per decisions.md item 5).

    Returns the number of ``record_consent`` calls made.
    """
    existing = _consent.load_consents(
        client=client,
        table_name=table_name,
        subject_keys=[subject_key],
        purpose=purpose,
    )
    current = existing.get(subject_key)

    ops = 0

    if current is None:
        # Create the grant so that there is history of the consent being given.
        _consent.record_consent(
            client=client,
            table_name=table_name,
            subject_key=subject_key,
            purpose=purpose,
            state="granted",
            explicit=True,
            notice_version=NOTICE_VERSION,
            channel=channel,
            actor=actor,
            now=now,
            request_id=grant_req_id,
            effective_at=grant_effective_at,
        )
        ops += 1

    if current is None or current.state == "granted":
        _consent.record_consent(
            client=client,
            table_name=table_name,
            subject_key=subject_key,
            purpose=purpose,
            state="revoked",
            explicit=True,
            notice_version=NOTICE_VERSION,
            channel=channel,
            actor=actor,
            now=now,
            request_id=revoke_req_id,
            # Revoke uses real now (no effective_at) per decisions.md item 5.
        )
        ops += 1

    return ops


def _grant_consent_if_absent(
    *,
    client,
    table_name: str,
    subject_key: str,
    purpose: str,
    channel: str,
    actor: str,
    now: datetime,
    request_id: str,
    effective_at: datetime,
) -> str:
    """Seed a granted consent only when the subject has no record for *purpose*.

    Returns ``"written"``, ``"granted"`` (already granted, kept) or ``"revoked"``
    (revoked since the last run, kept). Re-granting a revoked row here would
    back-date it to *effective_at* and cover records collected while it was
    revoked (review c3 W2).
    """
    current = _consent.load_consents(
        client=client, table_name=table_name, subject_keys=[subject_key], purpose=purpose,
    ).get(subject_key)
    if current is not None:
        return str(current.state)
    _consent.record_consent(
        client=client,
        table_name=table_name,
        subject_key=subject_key,
        purpose=purpose,
        state="granted",
        explicit=True,
        notice_version=NOTICE_VERSION,
        channel=channel,
        actor=actor,
        now=now,
        request_id=request_id,
        effective_at=effective_at,
    )
    return "written"


# ---------------------------------------------------------------------------
# Plan output
# ---------------------------------------------------------------------------

def _print_plan(fleet_vins: dict[str, dict], now: datetime) -> None:
    """Print a human-readable plan; VIN lists capped at 5."""
    print("=== Data-sharing demo seed plan ===")
    print()

    print("Step 1  Owner registry")
    print(f"  {OWNER_VIN} → owner#{OWNER_ID}   [1 entry]")
    print()

    print("Step 2  Fleet authorizations  (fleet_agreement, explicit=True, v1.0)")
    print(f"         effective_at={FLEET_EFFECTIVE_AT.isoformat()}")
    for fleet in FLEETS:
        purposes = FLEET_AUTH_PURPOSES[fleet]
        print(f"  {fleet}: {len(purposes)} purposes  {purposes}")
    print()

    print("Step 3  Owner consent  (companion_app, explicit=True, v1.0)")
    print(f"  subject: owner#{OWNER_ID}")
    print(f"  granted  ({len(OWNER_GRANTED_PURPOSES)}): {OWNER_GRANTED_PURPOSES}")
    for p in OWNER_REVOKED_PURPOSES:
        print(f"  revoked  (1): {p}  [grant → revoke, leaves history]")
    print()

    print("Step 4  Fleet-level grants  actor=seed:data-sharing-demo")
    print(f"         granted_at={FLEET_EFFECTIVE_AT.isoformat()}")
    for fleet in FLEETS:
        members = fleet_vins.get(fleet, {})
        products = FLEET_PRODUCTS[fleet]
        total = len(members)
        sample = list(members.keys())[:5]
        suffix = f" +{total - 5} more" if total > 5 else ""
        print(f"  {fleet}")
        print(f"    vehicles ({total}): {sample}{suffix}")
        for pid in products:
            print(f"    → {pid}")
    print()

    print("Step 5  DSR entries  [5 total]")
    for dsr in _dsr_entries(now):
        due = _consent.due_date(dsr["regime"], dsr["received_at"])
        flag = "  ***OVERDUE***" if now > due else ""
        print(
            f"  {dsr['id']}: {dsr['request_type']} / {dsr['regime']} / "
            f"{dsr['state']} / {dsr['subject_key']}{flag}"
        )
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

    account      = _account_id(session)
    consent_name = _consent_table_name(stage, region, account)
    grants_name  = _grants_table_name(stage, region, account)
    vehicles_name = _vehicles_table_name(stage)

    print(f"consent table  : {consent_name}")
    print(f"grants table   : {grants_name}")
    print(f"vehicles table : {vehicles_name}")
    print(f"stage          : {stage}")
    print(f"region         : {region}")
    print(f"dry-run        : {not apply}")
    print()

    # Scan fleet VIN counts for plan display (read-only, no gate needed).
    ddb = session.resource("dynamodb", region_name=region)
    vehicles_table = ddb.Table(vehicles_name)
    plan_vins: dict[str, dict] = {
        fleet: _scan_fleet_vins(vehicles_table, fleet)
        for fleet in FLEETS
    }

    _print_plan(plan_vins, now)

    if not apply:
        print("Dry-run complete — pass --apply to write.")
        return

    consent_client = session.client("dynamodb", region_name=region)
    grants_client  = session.client("dynamodb", region_name=region)

    # -------------------------------------------------------------------------
    # Step 1: Owner registry
    # -------------------------------------------------------------------------
    print("=== Step 1 / Owner registry ===")
    _consent.register_owner(
        client=consent_client,
        table_name=consent_name,
        vin=OWNER_VIN,
        owner_id=OWNER_ID,
        actor=ACTOR,
        now=now,
        request_id="seed-owner-registry",
    )
    print(f"  registered {OWNER_VIN} → owner#{OWNER_ID}")
    print()

    # -------------------------------------------------------------------------
    # Read OWNER_VIN purchaseDate (required for Marcus's consent effective_at).
    # decisions.md 2026-11-09 ~23:10Z item 5: owner consents are effective at the
    # car's purchaseDate so records collected after purchase are eligible.
    # -------------------------------------------------------------------------
    from boto3.dynamodb.conditions import Key as _Key  # noqa: PLC0415
    _veh_resp = vehicles_table.query(
        IndexName="vin-index",
        KeyConditionExpression=_Key("vin").eq(OWNER_VIN),
        Limit=1,
    )
    _veh_items = _veh_resp.get("Items") or []
    if not _veh_items:
        raise RuntimeError(
            f"OWNER_VIN {OWNER_VIN!r} has no vehicle row — cannot determine purchaseDate"
        )
    # vin-index projects KEYS_ONLY on the real table: read the item itself
    # (issues/2026-11-10-seed-purchase-date-keys-only-index).
    _veh_item = vehicles_table.get_item(
        Key={"vehicleId": _veh_items[0]["vehicleId"]},
        ProjectionExpression="purchaseDate",
    ).get("Item") or {}
    _purchase_date_raw = _veh_item.get("purchaseDate")
    if not _purchase_date_raw:
        raise RuntimeError(
            f"Vehicle row for {OWNER_VIN!r} has no purchaseDate field — "
            "required for Marcus's consent effective_at"
        )
    # Parse purchaseDate (ISO-8601, possibly with trailing Z)
    _pd = str(_purchase_date_raw)
    if _pd.endswith("Z"):
        _pd = _pd[:-1] + "+00:00"
    from datetime import datetime as _dt_cls  # noqa: PLC0415
    owner_purchase_date = _dt_cls.fromisoformat(_pd)
    if owner_purchase_date.tzinfo is None:
        owner_purchase_date = owner_purchase_date.replace(tzinfo=timezone.utc)
    print(f"  OWNER_VIN purchaseDate: {owner_purchase_date.isoformat()}")
    print()

    # -------------------------------------------------------------------------
    # Load fleet members via gate loader (AFTER owner registry is written so
    # OWNER_VIN's subject_key reflects owner#DRV-MRDN-0015, not fleet#…).
    # decisions.md 2026-11-09 ~23:10Z item 4+5: use gate loader, owner registry respected.
    # -------------------------------------------------------------------------
    fleet_members: dict[str, dict[str, VehicleFacts]] = {
        fleet: _load_fleet_facts(
            ddb_resource=ddb,
            client=consent_client,
            vehicles_table_name=vehicles_name,
            consent_table_name=consent_name,
            grants_table_name=grants_name,
            fleet_id=fleet,
        )
        for fleet in FLEETS
    }

    # -------------------------------------------------------------------------
    # Step 2: Fleet authorizations
    # -------------------------------------------------------------------------
    print("=== Step 2 / Fleet authorizations ===")
    for fleet in FLEETS:
        purposes = FLEET_AUTH_PURPOSES[fleet]
        n_new = 0
        kept_revoked: list[str] = []
        for purpose in purposes:
            outcome = _grant_consent_if_absent(
                client=consent_client,
                table_name=consent_name,
                subject_key=f"fleet#{fleet}",
                purpose=purpose,
                channel="fleet_agreement",
                actor=ACTOR,
                now=now,
                request_id=f"seed-fleet-auth-{fleet}-{purpose}",
                effective_at=FLEET_EFFECTIVE_AT,
            )
            if outcome == "written":
                n_new += 1
            elif outcome == "revoked":
                kept_revoked.append(purpose)
        print(f"  {fleet}: {n_new} new / {len(purposes)} total")
        if kept_revoked:
            print(f"    kept revoked (not re-granted): {', '.join(kept_revoked)}")
    print()

    # -------------------------------------------------------------------------
    # Step 3: Owner consent
    # -------------------------------------------------------------------------
    print("=== Step 3 / Owner consent ===")
    subject_key = f"owner#{OWNER_ID}"
    n_granted = 0
    owner_kept_revoked: list[str] = []
    for purpose in OWNER_GRANTED_PURPOSES:
        outcome = _grant_consent_if_absent(
            client=consent_client,
            table_name=consent_name,
            subject_key=subject_key,
            purpose=purpose,
            channel="companion_app",
            actor=ACTOR,
            now=now,
            request_id=f"seed-owner-consent-{purpose}",
            effective_at=owner_purchase_date,
        )
        if outcome == "written":
            n_granted += 1
        elif outcome == "revoked":
            owner_kept_revoked.append(purpose)
    print(f"  {subject_key}: {n_granted} new granted records")
    if owner_kept_revoked:
        print(f"    kept revoked (not re-granted): {', '.join(owner_kept_revoked)}")

    n_ops = 0
    for purpose in OWNER_REVOKED_PURPOSES:
        n_ops += _ensure_revoked_consent(
            client=consent_client,
            table_name=consent_name,
            subject_key=subject_key,
            purpose=purpose,
            channel="companion_app",
            actor=ACTOR,
            now=now,
            grant_req_id=f"seed-owner-revoke-{purpose}-grant",
            revoke_req_id=f"seed-owner-revoke-{purpose}-revoke",
            # Grant uses purchaseDate; revoke uses real now (decisions.md item 5)
            grant_effective_at=owner_purchase_date,
        )
    print(f"  {subject_key}: {n_ops} consent ops for revoked purposes (0 = already revoked)")
    print()

    # -------------------------------------------------------------------------
    # Step 4: Fleet-level grants
    # -------------------------------------------------------------------------
    print("=== Step 4 / Fleet-level grants ===")
    for fleet in FLEETS:
        members  = fleet_members[fleet]
        products = FLEET_PRODUCTS[fleet]
        for product_id in products:
            result = _grants.grant(
                client=grants_client,
                table_name=grants_name,
                product_id=product_id,
                actor=ACTOR,
                now=now,
                request_id=f"seed-fleet-grant-{fleet}-{product_id}",
                fleet_id=fleet,
                fleet_members=members,
                granted_at=FLEET_EFFECTIVE_AT,
                only_missing=True,
            )
            skipped_msg = (
                f" skipped={len(result.skipped)}" if result.skipped else ""
            )
            print(
                f"  {fleet}/{product_id}: "
                f"planned={result.planned} written={result.written} "
                f"unchanged={result.unchanged}{skipped_msg}"
            )
            if result.skipped:
                for gk in result.skipped:
                    print(f"    skipped (revoked/expired): {gk}")
    print()

    # -------------------------------------------------------------------------
    # Step 5: DSR entries
    # -------------------------------------------------------------------------
    print("=== Step 5 / DSR entries ===")
    for dsr in _dsr_entries(now):
        _consent.create_dsr(
            client=consent_client,
            table_name=consent_name,
            request_type=dsr["request_type"],
            regime=dsr["regime"],
            subject_key=dsr["subject_key"],
            received_at=dsr["received_at"],
            state=dsr["state"],
            actor=ACTOR,
            now=now,
            request_id=dsr["id"],
        )
        print(
            f"  {dsr['id']}: {dsr['request_type']} / {dsr['regime']} / "
            f"{dsr['state']} / {dsr['subject_key']}"
        )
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
        "--stage", default=os.environ.get("DEPLOYMENT_STAGE", "staging"),
        help="Deployment stage (default: $DEPLOYMENT_STAGE or 'staging')",
    )
    p.add_argument(
        "--region", default=os.environ.get("AWS_DEFAULT_REGION", "us-west-2"),
        help="AWS region (default: $AWS_DEFAULT_REGION or 'us-west-2')",
    )
    p.add_argument(
        "--apply", action="store_true",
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
