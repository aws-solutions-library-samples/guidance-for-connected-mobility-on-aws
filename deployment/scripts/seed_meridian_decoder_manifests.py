#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Seed one decoder manifest per Meridian vehicle model.

Companion to `seed_model_manifests.py`. Each Meridian model manifest declares
a distinct `decoderManifestRef` (`meridian-<line>-v1`). This script writes the
six-field metadata row that `/decoder-manifests` projects, and optionally seeds
SIGNAL_DECODER# rows from the in-memory candidate rows built by
`_lib/decoder_rows.candidate_rows`.

Spec: .kiro/specs/2026-12-07-retire-cms-fleet-model § D4 / T2.1
      (baseline copy path removed; rows now come from decoder_rows, not from
       the DECODER#cms-fleet-v3#1 partition)

The seven manifests are sized in parallel to the model manifests'
`signalCount` to keep the cross-reference honest:

    meridian-windrose-v1   EV       252 signals
    meridian-trailwind-v1  EV       245 signals
    meridian-crestwind-v1  EV       240 signals
    meridian-zephyr-v1     EV       248 signals
    meridian-azimuth-v1    EV       232 signals
    meridian-sirocco-v1    Diesel   215 signals
    meridian-mistral-v1    Gasoline 210 signals

Idempotent: PutItem with a stable pk/sk overwrites; a second run is a no-op.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Dict, List, Set, Tuple

import boto3
from botocore.exceptions import ClientError

# ---------------------------------------------------------------------------
# Path fix for sibling modules (fwe_model_manifest_content, readonly_guard)
# ---------------------------------------------------------------------------
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

# decoder_rows lives in the _lib sub-directory.
_LIB_DIR = os.path.join(os.path.dirname(__file__), "_lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)
import decoder_rows  # noqa: E402

STAGE = os.environ.get("DEPLOYMENT_STAGE", "staging")
REGION = os.environ.get("AWS_REGION", "us-west-2")
PROFILE = os.environ.get("AWS_PROFILE")

session = (
    boto3.Session(profile_name=PROFILE, region_name=REGION)
    if PROFILE
    else boto3.Session(region_name=REGION)
)
dynamodb = session.resource("dynamodb")

DECODER_TABLE = f"cms-{STAGE}-decoder-manifest"

# One row per Meridian model. `decoderManifestName` values match the
# `decoderManifestRef` values declared in seed_model_manifests.py.
MERIDIAN_DECODER_MANIFESTS = [
    {
        "decoderManifestName": "meridian-windrose-v1",
        "modelName": "MERIDIAN-WINDROSE",
        "signalCount": 252,
        "powertrain": "EV",
        "description": "Meridian Windrose EV decoder manifest (252 signals). Full-EV SUV; no ECM.",
    },
    {
        "decoderManifestName": "meridian-trailwind-v1",
        "modelName": "MERIDIAN-TRAILWIND",
        "signalCount": 245,
        "powertrain": "EV",
        "description": "Meridian Trailwind EV decoder manifest (245 signals). Full-EV SUV; no ECM. 2023 is the CES demo vehicle.",
    },
    {
        "decoderManifestName": "meridian-crestwind-v1",
        "modelName": "MERIDIAN-CRESTWIND",
        "signalCount": 240,
        "powertrain": "EV",
        "description": "Meridian Crestwind EV decoder manifest (240 signals). Full-EV Sedan; no ECM.",
    },
    {
        "decoderManifestName": "meridian-zephyr-v1",
        "modelName": "MERIDIAN-ZEPHYR",
        "signalCount": 248,
        "powertrain": "EV",
        "description": "Meridian Zephyr EV decoder manifest (248 signals). Full-EV Van; no ECM.",
    },
    {
        "decoderManifestName": "meridian-azimuth-v1",
        "modelName": "MERIDIAN-AZIMUTH",
        "signalCount": 232,
        "powertrain": "EV",  # was HYBRID; all-electric per spec 2026-10-22 Q2 (critical events stage 2 T5.1)
        "description": "Meridian Azimuth EV decoder manifest (232 signals). All-electric since spec 2026-10-22 Q2.",
    },
    {
        "decoderManifestName": "meridian-sirocco-v1",
        "modelName": "MERIDIAN-SIROCCO",
        "signalCount": 215,
        "powertrain": "ICE_DIESEL",
        "description": "Meridian Sirocco ICE-diesel decoder manifest (215 signals). ECM present; ECU_EVAP absent (diesel).",
    },
    {
        "decoderManifestName": "meridian-mistral-v1",
        "modelName": "MERIDIAN-MISTRAL",
        "signalCount": 210,
        "powertrain": "ICE_GASOLINE",
        "description": "Meridian Mistral ICE-gasoline decoder manifest (210 signals). ECM present with EVAP.",
    },
]


# ---------------------------------------------------------------------------
# --with-signal-rows: copy SIGNAL_DECODER# rows from the baseline to each
# Meridian model manifest.
# ---------------------------------------------------------------------------

def _query_signal_decoder_rows(table, pk: str) -> List[dict]:
    """Paginated Query of SIGNAL_DECODER# rows from a decoder pk."""
    resp = table.query(
        KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
        ExpressionAttributeValues={":pk": pk, ":prefix": "SIGNAL_DECODER#"},
    )
    rows: List[dict] = list(resp["Items"])
    while "LastEvaluatedKey" in resp:
        resp = table.query(
            KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
            ExpressionAttributeValues={":pk": pk, ":prefix": "SIGNAL_DECODER#"},
            ExclusiveStartKey=resp["LastEvaluatedKey"],
        )
        rows.extend(resp["Items"])
    return rows


def _query_existing_sks(table, pk: str) -> Set[str]:
    """Query existing SIGNAL_DECODER# sk values in a target pk (for dry-run counts)."""
    resp = table.query(
        KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
        ExpressionAttributeValues={":pk": pk, ":prefix": "SIGNAL_DECODER#"},
        ProjectionExpression="sk",
    )
    sks: Set[str] = {item["sk"] for item in resp["Items"]}
    while "LastEvaluatedKey" in resp:
        resp = table.query(
            KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
            ExpressionAttributeValues={":pk": pk, ":prefix": "SIGNAL_DECODER#"},
            ProjectionExpression="sk",
            ExclusiveStartKey=resp["LastEvaluatedKey"],
        )
        sks.update(item["sk"] for item in resp["Items"])
    return sks


def _scan_catalog(catalog_table) -> List[dict]:
    """Paginated Scan of the signal catalog."""
    resp = catalog_table.scan()
    rows: List[dict] = list(resp["Items"])
    while "LastEvaluatedKey" in resp:
        resp = catalog_table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
        rows.extend(resp["Items"])
    return rows


def _copy_row(row: dict, target_pk: str, dm_name: str) -> dict:
    """Copy a SIGNAL_DECODER# row, changing ONLY pk and decoderManifestName.

    Every other attribute — including signalDecoderPayload — is byte-identical
    to the baseline row.  Callers must NOT rebuild fields from catalog data.
    """
    new_row = dict(row)
    new_row["pk"] = target_pk
    new_row["decoderManifestName"] = dm_name
    return new_row


def seed_signal_rows(
    *,
    dm_table,
    catalog_table,
    config: dict,
    apply: bool = False,
) -> int:
    """Seed SIGNAL_DECODER# rows for each Meridian model from candidate rows.

    Candidate rows are built in memory by ``_lib/decoder_rows.candidate_rows``
    from the checked-in DBC, fault-signal definitions, and edge-interface
    signal definitions — no read of the DECODER#cms-fleet-v3#1 partition.

    Dry run (apply=False, the default): prints per-manifest counts (kept, dropped,
    already present) and writes nothing.  The readonly_guard must be installed by
    the caller before this function is invoked.

    Apply (apply=True): writes each kept row with
    ``ConditionExpression="attribute_not_exists(pk)"``.  An existing row that
    ``decoder_rows.same_content`` reports as equal (payloads compared decoded) is
    counted as already_present and skipped.  A row present but different causes
    the function to return 2 immediately (no further writes).

    Orphan refusal (spec D12): before any write, and in dry run, returns 2 and
    prints the signal IDs when a candidate row is kept by no model's
    ``signal_set``.

    The model metadata row (sk = DECODER#...) is never written; only
    SIGNAL_DECODER# rows returned by signal_set are copied.

    Returns 0 on success, 2 on orphan or row conflict.
    """
    # Import here (not at module top) so the module can be imported without the
    # full deployment venv; tests import and pass fakes for dm_table/catalog_table.
    from fwe_model_manifest_content import signal_set  # noqa: PLC0415

    # Build candidate rows from decoder_rows (no DECODER#cms-fleet-v3#1 read).
    catalog = decoder_rows.scan_catalog(catalog_table)
    rows = decoder_rows.candidate_rows(decoder_rows.catalog_ids(catalog))

    models = config.get("models", {})

    # ------------------------------------------------------------------
    # Orphan refusal (spec D12): every candidate row must be kept by at
    # least one model's signal_set.  Runs in dry run and apply alike.
    # ------------------------------------------------------------------
    all_kept_ids: set = set()
    for model_name in models:
        mk, _ = signal_set(model_name, catalog, rows, config)
        all_kept_ids.update(int(r["signalId"]) for r in mk if "signalId" in r)
    orphans = [r for r in rows if r.get("signalId") not in all_kept_ids]
    if orphans:
        print(
            f"ERROR: {len(orphans)} candidate row(s) are kept by no model:",
            file=sys.stderr,
        )
        for r in orphans:
            print(
                f"  signal_id={r.get('signalId')!r}"
                f" fqn={r.get('fullyQualifiedName')!r}",
                file=sys.stderr,
            )
        return 2

    for model_name, spec in models.items():
        dm_name: str = spec["decoderManifestRef"]
        target_pk = f"DECODER#{dm_name}#1"

        kept_rows, drops = signal_set(model_name, catalog, rows, config)

        if not apply:
            # Dry run: check for would-conflict rows (read-only query allowed by guard).
            existing_sks = _query_existing_sks(dm_table, target_pk)
            already_present = 0
            would_conflict: list = []
            for r in kept_rows:
                if r["sk"] not in existing_sks:
                    continue
                new_row = _copy_row(r, target_pk, dm_name)
                existing = dm_table.get_item(
                    Key={"pk": new_row["pk"], "sk": new_row["sk"]},
                    ConsistentRead=True,
                ).get("Item")
                if decoder_rows.same_content(existing, new_row):
                    already_present += 1
                else:
                    would_conflict.append(new_row["sk"])
            print(
                f"  {dm_name}: kept={len(kept_rows)}"
                f" dropped={len(drops)}"
                f" already_present={already_present}"
                + (f" would_conflict={would_conflict}" if would_conflict else "")
            )
        else:
            written = 0
            already_present = 0
            for row in kept_rows:
                new_row = _copy_row(row, target_pk, dm_name)
                # Safety invariant: metadata rows (sk = DECODER#...) are never written.
                # signal_set filters them already; this guard makes the invariant testable.
                if not new_row["sk"].startswith("SIGNAL_DECODER#"):
                    continue
                try:
                    dm_table.put_item(
                        Item=new_row,
                        ConditionExpression="attribute_not_exists(pk)",
                    )
                    written += 1
                except ClientError as exc:
                    if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                        raise
                    # Row exists: compare payloads decoded (ConsistentRead avoids stale data).
                    existing = dm_table.get_item(
                        Key={"pk": new_row["pk"], "sk": new_row["sk"]},
                        ConsistentRead=True,
                    ).get("Item")
                    if decoder_rows.same_content(existing, new_row):
                        already_present += 1
                    else:
                        print(
                            f"ERROR: conflict for {dm_name} {new_row['sk']!r}:"
                            " existing row differs from new; stopping.",
                            file=sys.stderr,
                        )
                        return 2
            print(
                f"  {dm_name}: written={written}"
                f" dropped={len(drops)}"
                f" already_present={already_present}"
            )
    return 0


def seed_one(row: dict) -> None:
    table = dynamodb.Table(DECODER_TABLE)
    name = row["decoderManifestName"]
    version = "1"
    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00")

    # Metadata row — this is the shape /decoder-manifests projects (six fields:
    # decoderManifestName, decoderManifestVersion, description, modelName,
    # status, createTimestamp). Keep the field set aligned with the CMS
    # baseline seeded by seed_decoder_and_campaign.py::seed_decoder_manifest.
    table.put_item(
        Item={
            "pk": f"DECODER#{name}#{version}",
            "sk": f"DECODER#{name}",
            "decoderManifestName": name,
            "decoderManifestVersion": version,
            "status": "ACTIVE",
            "modelName": row["modelName"],
            "description": row["description"],
            "signalCount": row["signalCount"],
            "powertrain": row["powertrain"],
            "createTimestamp": now,
            "updateTimestamp": now,
        }
    )
    print(f"  ✅ {name} ({row['signalCount']} signals, {row['powertrain']})")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(
        description="Seed Meridian decoder manifest rows.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--with-signal-rows",
        action="store_true",
        help=(
            "Seed SIGNAL_DECODER# rows for each Meridian model from candidate"
            " rows built in memory from the checked-in DBC and seeders."
            " Dry run by default; use --apply to write."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write rows.  Without this flag the script prints counts and writes nothing.",
    )
    args = parser.parse_args(argv)

    if args.with_signal_rows:
        if not args.apply:
            # Dry run: install the process guard before any client is created.
            import readonly_guard  # noqa: PLC0415
            readonly_guard.install_process_guard()

        session = (
            boto3.Session(profile_name=PROFILE, region_name=REGION)
            if PROFILE
            else boto3.Session(region_name=REGION)
        )
        ddb = session.resource("dynamodb")
        dm_table = ddb.Table(DECODER_TABLE)
        catalog_table = ddb.Table(f"cms-{STAGE}-signal-catalog")

        from fwe_model_manifest_content import load_config  # noqa: PLC0415
        config = load_config()

        rc = seed_signal_rows(
            dm_table=dm_table,
            catalog_table=catalog_table,
            config=config,
            apply=args.apply,
        )
        sys.exit(rc)

    # Original behaviour: seed manifest metadata rows (no --with-signal-rows).
    print(f"Seeding {DECODER_TABLE} with Meridian decoder manifests...")
    for row in MERIDIAN_DECODER_MANIFESTS:
        seed_one(row)
    print(f"Done — {len(MERIDIAN_DECODER_MANIFESTS)} decoder manifests seeded.")


if __name__ == "__main__":
    main()
