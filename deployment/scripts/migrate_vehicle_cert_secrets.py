#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Migrate vehicle certificate key material from DynamoDB rows to Secrets Manager.

Spec: `.kiro/specs/2026-10-03-cms-iot-key-delivery/spec.md` § D5.

Three phases (run in order):

  copy    For each row carrying plaintext (certificatePem/privateKey) and no
          pending* fields, create or update the secret and write certSecretArn +
          certSecretCertificateId back to the row.  Safe to run before the new
          code is deployed; old code ignores the new fields.

  scrub   For each row that has certSecretArn, read the secret and check that
          its certificateId matches the row's.  If so, remove certificatePem
          and privateKey from the row.  Skips rows with pending* or mismatched
          secret.

  verify  Count rows with: plaintext fields, missing certSecretArn, out-of-sync
          certSecretCertificateId, and pending* fields.  Exit 0 only when the
          first three counts are zero.

All three phases are idempotent and safe to re-run.

Usage:
    python3 migrate_vehicle_cert_secrets.py \\
        --stage staging \\
        --phase copy|scrub|verify \\
        [--apply --account-id <ACCOUNT_ID>]

Exit codes:
    0  — success (or verify: all non-pending counts zero)
    1  — verify: one or more of the first three counts non-zero
    2  — argument error or account-id mismatch
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

import boto3
from botocore.exceptions import ClientError

# ── Path bootstrap: import from the main_api handler directory ──────────────
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_HANDLER_DIR = os.path.join(
    _REPO_ROOT, "modules", "cms_ui", "source", "handlers", "main_api"
)
if _HANDLER_DIR not in sys.path:
    sys.path.insert(0, _HANDLER_DIR)

from vehicle_cert_store import store_material as _vc_store_material  # noqa: E402

# ── Configuration ──────────────────────────────────────────────────────────

_REGION = "us-west-2"

# Fields that hold key material and must be removed by scrub.
_PLAINTEXT_FIELDS = ("certificatePem", "privateKey")

# Fields that signal a re-mint is in progress; never touch these rows.
_PENDING_FIELDS = ("pendingCertificatePem", "pendingPrivateKey")

# The secret name template, matching vehicle_cert_store.SECRET_NAME_TEMPLATE.
_SECRET_NAME_TEMPLATE = "cms/{stage}/vehicle-cert/{vehicle_id}"


# ── Helpers ────────────────────────────────────────────────────────────────

def _secret_name(stage: str, vehicle_id: str) -> str:
    return _SECRET_NAME_TEMPLATE.format(stage=stage, vehicle_id=vehicle_id)


def _has_plaintext(row: dict) -> bool:
    return any(row.get(f) for f in _PLAINTEXT_FIELDS)


def _has_pending(row: dict) -> bool:
    return any(row.get(f) for f in _PENDING_FIELDS)


def _ddb_str(val: Any) -> str:
    """Extract a string from a DynamoDB-typed value {"S": "..."} or return as-is."""
    if isinstance(val, dict) and "S" in val:
        return val["S"]
    return str(val) if val is not None else ""


def _row_from_ddb(item: dict) -> dict:
    """Convert a DynamoDB-typed item to a plain dict."""
    return {k: _ddb_str(v) for k, v in item.items()}


def _scan_all(ddb, table_name: str) -> list[dict]:
    """Scan the certificate table to completion; return plain-dict rows."""
    rows = []
    kw: dict = {"TableName": table_name}
    while True:
        resp = ddb.scan(**kw)
        for item in resp.get("Items", []):
            rows.append(_row_from_ddb(item))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kw["ExclusiveStartKey"] = lek
    return rows


def _store_secret(sm, *, stage: str, vehicle_id: str, certificate_id: str,
                  certificate_pem: str, private_key: str) -> str:
    """Create or update the secret; return the ARN. Never logs key material."""
    name = _secret_name(stage, vehicle_id)
    secret_string = json.dumps({
        "certificateId": certificate_id,
        "certificatePem": certificate_pem,
        "privateKey": private_key,
    }, separators=(",", ":"))
    tags = [
        {"Key": "cms:stage", "Value": stage},
        {"Key": "cms:purpose", "Value": "vehicle-cert"},
    ]
    try:
        resp = sm.create_secret(Name=name, SecretString=secret_string, Tags=tags)
        return resp["ARN"]
    except sm.exceptions.ResourceExistsException:
        pass
    desc = sm.describe_secret(SecretId=name)
    arn = desc["ARN"]
    sm.put_secret_value(SecretId=arn, SecretString=secret_string)
    sm.tag_resource(SecretId=arn, Tags=tags)
    return arn


def _read_secret_cert_id(sm, secret_arn: str) -> str | None:
    """Return the certificateId stored in the secret, or None on any error."""
    try:
        resp = sm.get_secret_value(SecretId=secret_arn)
        data = json.loads(resp["SecretString"])
        return data.get("certificateId")
    except Exception:
        return None


# ── Phase implementations ──────────────────────────────────────────────────

def _phase_copy(ddb, sm, table: str, stage: str, apply: bool) -> int:
    """Copy plaintext from DynamoDB rows into Secrets Manager secrets."""
    rows = _scan_all(ddb, table)
    planned = [
        r for r in rows
        if _has_plaintext(r) and not _has_pending(r)
        # Already copied and in sync -> nothing to write (idempotent re-run). A row the
        # ADP re-mint rewrote has a new certificateId, so it differs from
        # certSecretCertificateId and is planned again (spec "ADP stage 1 Group 3").
        and not (r.get("certSecretArn")
                 and r.get("certSecretCertificateId") == r.get("certificateId"))
    ]
    print(f"copy: {len(planned)} planned, {len(rows)} total rows scanned")
    if not apply:
        return 0

    copied = 0
    skipped = 0
    for row in planned:
        vid = row.get("vehicleId", "")
        cert_id = row.get("certificateId", "")
        cert_pem = row.get("certificatePem", "")
        private_key = row.get("privateKey", "")

        try:
            secret_arn = _vc_store_material(
                sm,
                stage=stage,
                vehicle_id=vid,
                certificate_id=cert_id,
                certificate_pem=cert_pem,
                private_key=private_key,
            )
        except Exception as exc:
            print(f"  copy: SKIP {vid}: secret write failed: {exc}", file=sys.stderr)
            skipped += 1
            continue

        # Write certSecretArn and certSecretCertificateId back to the row,
        # conditional on certificateId unchanged (§ D5).
        try:
            ddb.update_item(
                TableName=table,
                Key={"vehicleId": {"S": vid}},
                UpdateExpression="SET certSecretArn = :arn, certSecretCertificateId = :cid",
                ExpressionAttributeValues={
                    ":arn": {"S": secret_arn},
                    ":cid": {"S": cert_id},
                    ":expected_cert_id": {"S": cert_id},
                },
                ConditionExpression="certificateId = :expected_cert_id",
            )
            copied += 1
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code == "ConditionalCheckFailedException":
                print(f"  copy: SKIP {vid}: certificateId changed during run", file=sys.stderr)
            else:
                print(f"  copy: SKIP {vid}: {exc}", file=sys.stderr)
            skipped += 1

    print(f"copy: {copied} written, {skipped} skipped")
    return 0


def _phase_scrub(ddb, sm, table: str, apply: bool) -> int:
    """Remove plaintext from rows whose secret holds the matching certificateId."""
    rows = _scan_all(ddb, table)
    scrubbed = 0
    skipped = 0
    for row in rows:
        vid = row.get("vehicleId", "")
        secret_arn = row.get("certSecretArn", "")
        if not secret_arn:
            continue
        if _has_pending(row):
            print(f"  scrub: SKIP {vid}: pending* fields present")
            skipped += 1
            continue
        # Only scrub if the secret's certificateId matches the row's
        secret_cert_id = _read_secret_cert_id(sm, secret_arn)
        if secret_cert_id != row.get("certificateId"):
            print(f"  scrub: SKIP {vid}: secret certificateId mismatch")
            skipped += 1
            continue
        if not apply:
            scrubbed += 1
            continue
        try:
            ddb.update_item(
                TableName=table,
                Key={"vehicleId": {"S": vid}},
                UpdateExpression="REMOVE certificatePem, privateKey",
                ExpressionAttributeValues={
                    ":expected": {"S": row.get("certificateId", "")},
                },
                ConditionExpression="certificateId = :expected",
            )
            scrubbed += 1
        except ClientError as exc:
            print(f"  scrub: SKIP {vid}: {exc}", file=sys.stderr)
            skipped += 1

    print(f"scrub: {scrubbed} {'scrubbed' if apply else 'planned'}, {skipped} skipped")
    return 0


def _phase_verify(ddb, sm, table: str) -> int:
    """Count anomalies; exit non-zero if any of the first three are non-zero."""
    rows = _scan_all(ddb, table)
    n_plaintext = sum(1 for r in rows if _has_plaintext(r))
    n_missing_arn = sum(1 for r in rows if not r.get("certSecretArn") and not _has_plaintext(r))
    n_out_of_sync = sum(
        1 for r in rows
        if r.get("certSecretArn")
        and r.get("certSecretCertificateId")
        and r.get("certSecretCertificateId") != r.get("certificateId")
    )
    n_pending = sum(1 for r in rows if _has_pending(r))

    print(f"verify: total={len(rows)} plaintext={n_plaintext} "
          f"missing_arn={n_missing_arn} out_of_sync={n_out_of_sync} pending={n_pending}")

    if n_plaintext or n_missing_arn or n_out_of_sync:
        return 1
    return 0


# ── Main ───────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Migrate vehicle certificate secrets from DynamoDB to Secrets Manager.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--stage", default="staging", help="Deployment stage (default: staging)")
    parser.add_argument(
        "--phase", required=True, choices=("copy", "scrub", "verify"),
        help="Migration phase to run",
    )
    parser.add_argument(
        "--apply", action="store_true", default=False,
        help="Write changes. Without this flag the script is a dry-run.",
    )
    parser.add_argument(
        "--account-id", dest="account_id", default=None,
        help="Expected AWS account ID; required with --apply and checked against STS.",
    )
    parser.add_argument(
        "--region", default=_REGION,
        help=f"AWS region (default: {_REGION})",
    )
    args = parser.parse_args()

    # Safety guard: --apply needs --account-id (re-VIN scripts' pattern).
    if args.apply and not args.account_id:
        print("REFUSED: --apply needs --account-id (the staging account)", file=sys.stderr)
        return 2

    session = boto3.Session(region_name=args.region)
    sts = session.client("sts")
    account = sts.get_caller_identity()["Account"]
    if args.account_id and account != args.account_id:
        print(
            f"REFUSED: the credentials are for account {account}, "
            f"but --account-id is {args.account_id}",
            file=sys.stderr,
        )
        return 2

    ddb = session.client("dynamodb")
    sm = session.client("secretsmanager")
    table = f"cms-{args.stage}-storage-vehicle-certificates"

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"{mode} stage={args.stage} phase={args.phase} region={args.region}")

    if args.phase == "copy":
        return _phase_copy(ddb, sm, table, args.stage, args.apply)
    elif args.phase == "scrub":
        return _phase_scrub(ddb, sm, table, args.apply)
    elif args.phase == "verify":
        return _phase_verify(ddb, sm, table)
    else:
        print(f"Unknown phase: {args.phase}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main() or 0)
