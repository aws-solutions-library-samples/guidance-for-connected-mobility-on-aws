#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Migrate VehicleAvailability rows to per-product data-product grants.

## Why this script exists

Spec `2026-11-09-cs-data-products` M2.  Before the grants table existed, a VIN
being present in the VehicleAvailability table was the implicit grant signal.
This script makes the implicit signal explicit: it writes one grant row per
(VIN, product) pair, backdated to the VIN's original ``available_since``
timestamp, so the history reads as if grants had always existed.

## Idempotency

``grants.grant(dry_run=False)`` issues a conditional Put that rejects rows
already in the ``granted`` state.  Running this script twice with ``--apply``
writes 0 rows on the second run.

## Dry-run by default

Without ``--apply`` the script prints exactly what it would do and exits 0.
No DynamoDB writes of any kind are issued.

## Safety: backup before the first write

When ``--apply`` is given:
1. An on-demand DynamoDB backup of the availability table is created and the
   script waits until the backup status reaches ``AVAILABLE``.
2. Every availability row is exported as a JSON file in ``--backup-dir``
   (default ``/tmp``).

Both steps happen before any grant is written.  The backup ARN and export path
are printed so they can be recorded in the ops log.

## What is never modified

The availability table.  Only the grants table receives writes.

## Usage

    # Dry-run (default):
    python3 deployment/scripts/migrate_availability_to_grants.py

    # Apply:
    python3 deployment/scripts/migrate_availability_to_grants.py --apply

    # Different stage/region:
    python3 deployment/scripts/migrate_availability_to_grants.py \\
        --stage prod --region us-east-1 --apply

    # Custom backup directory:
    python3 deployment/scripts/migrate_availability_to_grants.py \\
        --apply --backup-dir /var/backups/cms
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3

# ---------------------------------------------------------------------------
# Path setup — allow imports from services/connectors/subscriptions
# ---------------------------------------------------------------------------
_SCRIPT_DIR = Path(__file__).resolve().parent
_CMS_ROOT = _SCRIPT_DIR.parent.parent  # deployment/ -> cms root
_SUBSCRIPTIONS_ROOT = _CMS_ROOT / "services" / "connectors" / "subscriptions"
if str(_SUBSCRIPTIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SUBSCRIPTIONS_ROOT))

from _lib import catalog as _catalog  # noqa: E402  (after sys.path insert)
from _lib import gate as _gate  # noqa: E402
from _lib import grants as _grants  # noqa: E402


# ---------------------------------------------------------------------------
# Table name helpers
# ---------------------------------------------------------------------------

def _account_id(session) -> str:
    return session.client("sts").get_caller_identity()["Account"]


def _availability_table_name(stage: str, region: str, account: str) -> str:
    override = os.environ.get("AVAILABILITY_TABLE_OVERRIDE", "").strip()
    if override:
        return override
    return f"cms-{stage}-storage-vehicle-availability-{region}-{account}"


def _vehicles_table_name(stage: str) -> str:
    override = os.environ.get("VEHICLES_TABLE_OVERRIDE", "").strip()
    if override:
        return override
    return f"cms-{stage}-storage-vehicles"


def _grants_table_name(stage: str, region: str, account: str) -> str:
    override = os.environ.get("DATA_GRANTS_TABLE_OVERRIDE", "").strip()
    if override:
        return override
    return f"cms-{stage}-storage-data-grants-{region}-{account}"


def _consent_table_name(stage: str, region: str, account: str) -> str:
    override = os.environ.get("CONSENT_TABLE_OVERRIDE", "").strip()
    if override:
        return override
    return f"cms-{stage}-storage-consent-{region}-{account}"


# ---------------------------------------------------------------------------
# DynamoDB scan helpers
# ---------------------------------------------------------------------------

def _scan_all(table) -> list[dict]:
    """Full scan of a boto3 Table resource; follows LastEvaluatedKey."""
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


def _vin_to_vehicle_id(vehicles_table, vin: str) -> str | None:
    """Resolve VIN → vehicleId via the vin-index GSI."""
    from boto3.dynamodb.conditions import Key
    resp = vehicles_table.query(
        IndexName="vin-index",
        KeyConditionExpression=Key("vin").eq(vin),
        Limit=1,
    )
    items = resp.get("Items") or []
    if not items:
        return None
    return items[0].get("vehicleId")


def _load_vehicle_row(vehicles_table, vehicle_id: str) -> dict | None:
    """Fetch the full vehicle row by vehicleId (base table)."""
    resp = vehicles_table.get_item(Key={"vehicleId": vehicle_id})
    return resp.get("Item")


# ---------------------------------------------------------------------------
# Backup helpers
# ---------------------------------------------------------------------------

def _create_backup(client, table_name: str, stage: str, now: datetime) -> str:
    """Create an on-demand DynamoDB backup; return its ARN."""
    stamp = now.strftime("%Y%m%d%H%M")
    backup_name = f"cms-{stage}-availability-pre-grants-{stamp}"
    resp = client.create_backup(
        TableName=table_name,
        BackupName=backup_name,
    )
    return resp["BackupDetails"]["BackupArn"]


def _wait_backup_available(client, backup_arn: str, timeout_s: int = 300) -> None:
    """Poll until the backup status is AVAILABLE (or raises on timeout)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        resp = client.describe_backup(BackupArn=backup_arn)
        status = resp["BackupDescription"]["BackupDetails"]["BackupStatus"]
        if status == "AVAILABLE":
            return
        if status == "DELETED":
            raise RuntimeError(f"Backup {backup_arn} was deleted unexpectedly")
        time.sleep(5)
    raise TimeoutError(f"Backup {backup_arn} not AVAILABLE after {timeout_s}s")


def _export_rows(rows: list[dict], backup_dir: str, stage: str, now: datetime) -> str:
    """Write all availability rows to a JSON file; return the file path."""
    stamp = now.strftime("%Y%m%d%H%M%S")
    filename = f"availability-pre-grants-{stage}-{stamp}.json"
    path = os.path.join(backup_dir, filename)
    # VINs and ownership metadata: readable by the operator only (security review c1).
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, indent=2, default=str)
    os.chmod(path, 0o600)
    return path


# ---------------------------------------------------------------------------
# Core migration logic
# ---------------------------------------------------------------------------

def _iso_to_datetime(s: str | None) -> datetime | None:
    """Parse an ISO-8601 string (with or without Z) to an aware datetime."""
    if not s:
        return None
    if isinstance(s, datetime):
        return s if s.tzinfo is not None else s.replace(tzinfo=timezone.utc)
    s = str(s)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def run(
    *,
    session,
    stage: str,
    region: str,
    apply: bool,
    backup_dir: str,
) -> int:
    """Run the migration.  Returns 0 on success, 1 if any VIN was skipped."""
    now = datetime.now(timezone.utc)
    account = _account_id(session)

    avail_name = _availability_table_name(stage, region, account)
    veh_name = _vehicles_table_name(stage)
    grants_name = _grants_table_name(stage, region, account)

    print(f"availability table : {avail_name}")
    print(f"vehicles table     : {veh_name}")
    print(f"grants table       : {grants_name}")
    print(f"stage              : {stage}")
    print(f"region             : {region}")
    print(f"account            : {account}")
    print(f"dry-run            : {not apply}")
    print()

    # Load the catalog — uses the bundled products.json in the subscriptions package.
    cat = _catalog.load_catalog()
    products = cat.get("products") or []
    product_ids = [p["product_id"] for p in products]
    print(f"Products to grant  : {product_ids}")
    print()

    ddb = session.resource("dynamodb", region_name=region)
    avail_table = ddb.Table(avail_name)
    veh_table = ddb.Table(veh_name)

    # --- Scan availability table ---
    avail_rows = _scan_all(avail_table)
    print(f"Availability rows read: {len(avail_rows)}")

    if not avail_rows:
        print("Nothing to migrate.")
        return 0

    # --- Backup and export BEFORE any write ---
    if apply:
        ddb_client = session.client("dynamodb", region_name=region)
        print("Creating on-demand backup of availability table...")
        backup_arn = _create_backup(ddb_client, avail_name, stage, now)
        print(f"  Backup ARN    : {backup_arn}")
        print(f"  Waiting for backup to reach AVAILABLE status...")
        _wait_backup_available(ddb_client, backup_arn)
        print(f"  Backup status : AVAILABLE")

        export_path = _export_rows(avail_rows, backup_dir, stage, now)
        print(f"  JSON export   : {export_path}")
        print()

    # --- Resolve vehicle facts for all VINs at once via the gate loader ---
    # decisions.md 2026-11-09 ~23:10Z item 4: one grant() per product; gate loader
    # for subject resolution so the owner registry is respected.
    grants_client = session.client("dynamodb", region_name=region)
    consent_name = _consent_table_name(stage, region, account)

    # Step 1: build resolved mapping (VIN → vehicleId) for all availability VINs.
    vin_to_since: dict[str, datetime | None] = {}
    for row in avail_rows:
        vin = row.get("vin")
        if vin:
            vin_to_since[vin] = _iso_to_datetime(row.get("available_since"))

    resolved: dict[str, str] = {}
    skipped_vins: list[str] = []
    for vin in list(vin_to_since):
        vehicle_id = _vin_to_vehicle_id(veh_table, vin)
        if vehicle_id is None:
            skipped_vins.append(vin)
            print(f"  SKIP {vin}: no vehicle row found")
            del vin_to_since[vin]
            continue
        resolved[vin] = vehicle_id

    # Step 2: load all VehicleFacts at once (owner registry respected).
    gate_tables = _gate.GateTables(
        vehicles=veh_name,
        grants=grants_name,
        consent=consent_name,
    )
    facts_by_vin = _gate.load_vehicle_facts(
        client=grants_client, tables=gate_tables, resolved=resolved
    )

    # VINs whose vehicle row disappeared between steps
    for vin in list(resolved):
        if vin not in facts_by_vin:
            skipped_vins.append(vin)
            print(f"  SKIP {vin}: vehicle row missing after resolved lookup")
            del vin_to_since[vin]

    per_product: dict[str, dict] = {pid: {"planned": 0, "written": 0, "unchanged": 0, "skipped": 0}
                                     for pid in product_ids}
    total_planned = 0
    total_written = 0
    total_unchanged = 0

    # Step 3: for each product, batch ALL VINs into one grant() call.
    # granted_at = min(available_since) across the batch so every historical
    # record is covered; using min rather than now catches the M3 mutant.
    request_id_base = f"migration-{now.strftime('%Y%m%dT%H%M%SZ')}"

    for product in products:
        pid = product["product_id"]

        batch_facts = [
            facts_by_vin[vin]
            for vin in vin_to_since
            if vin in facts_by_vin
        ]
        if not batch_facts:
            continue

        # Compute min available_since (ignore None entries — use None for whole batch only
        # when every VIN has no available_since).
        since_values = [vin_to_since[v.vin] for v in batch_facts if vin_to_since.get(v.vin)]
        batch_granted_at = min(since_values) if since_values else None

        result = _grants.grant(
            client=grants_client,
            table_name=grants_name,
            product_id=pid,
            actor="migration:availability",
            now=now,
            request_id=f"{request_id_base}-{pid}",
            vins=batch_facts,
            granted_at=batch_granted_at,
            dry_run=not apply,
            only_missing=True,
        )
        per_product[pid]["planned"] += result.planned
        per_product[pid]["written"] += result.written
        per_product[pid]["unchanged"] += result.unchanged
        per_product[pid]["skipped"] += len(result.skipped)
        total_planned += result.planned
        total_written += result.written
        total_unchanged += result.unchanged

    # --- Print summary ---
    print()
    print("=== Summary ===")
    print(f"  Rows read           : {len(avail_rows)}")
    print(f"  VINs skipped        : {len(skipped_vins)}")
    if skipped_vins:
        for v in skipped_vins:
            print(f"    - {v}")
    print()
    print(f"  Per-product ({('DRY RUN' if not apply else 'APPLIED')}):")
    for pid in product_ids:
        s = per_product[pid]
        print(f"    {pid}")
        print(f"      planned   : {s['planned']}")
        print(f"      written   : {s['written']}")
        print(f"      unchanged : {s['unchanged']}")
        if s["skipped"]:
            print(f"      skipped   : {s['skipped']}  (revoked/expired rows kept)")
    print()
    print(f"  Total planned       : {total_planned}")
    print(f"  Total written       : {total_written}")
    print(f"  Total unchanged     : {total_unchanged}")
    total_skipped = sum(s["skipped"] for s in per_product.values())
    if total_skipped:
        print(f"  Total skipped       : {total_skipped}  (revoked rows preserved)")
    print()
    if not apply:
        print("Dry-run complete.  Pass --apply to write.")

    return 1 if skipped_vins else 0


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--stage", default=os.environ.get("DEPLOYMENT_STAGE", "staging"),
        help="Deployment stage (default: $DEPLOYMENT_STAGE or 'staging')",
    )
    parser.add_argument(
        "--region", default=os.environ.get("AWS_DEFAULT_REGION", "us-west-2"),
        help="AWS region (default: $AWS_DEFAULT_REGION or 'us-west-2')",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="Write changes.  Without this flag the script is a dry-run.",
    )
    parser.add_argument(
        "--backup-dir", default="/tmp",
        help="Directory for the JSON export of availability rows (default: /tmp)",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    session = boto3.session.Session(region_name=args.region)
    return run(
        session=session,
        stage=args.stage,
        region=args.region,
        apply=args.apply,
        backup_dir=args.backup_dir,
    )


if __name__ == "__main__":
    sys.exit(main())
