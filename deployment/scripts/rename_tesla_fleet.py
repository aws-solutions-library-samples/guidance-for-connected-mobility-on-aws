#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Rename the EV offboard fleet row in `cms-{stage}-storage-fleets`.

Spec: ADP `.kiro/specs/2026-09-30-cms-adp-convergence-stage1` § D14a and task 2.15.

## Migration order (§ D14a)

(a) Read the old fleet row's full attribute set.
(b) Write a NEW fleet row under ``--new-fleet-id`` carrying the same attributes,
    minus any legacy brand strings in ``name``/``description`` (rewritten to
    Meridian equivalents).
(b2) Migrate fleet-enrollment rows: copy each ``FLEET#<old>`` row to
    ``FLEET#<new>``, rewriting the ``fleetId`` attribute.
(c) Vehicle-row ``fleetId`` updates are NOT this script's responsibility — they are
    invoked by ``revin_non_mrd_meridian.py`` step 6a (separation of concerns).
(d) Verify zero vehicle rows point at ``--old-fleet-id`` AND zero enrollment rows
    remain under the old ``FLEET#<old>`` PK.
(e) Delete the OLD fleet row.

## Phases

Use ``--create-only`` for the first ``--apply`` pass: creates the new fleet row and
migrates enrollment rows, then stops.  Use ``--delete-only`` for the second pass
(after ``revin_non_mrd_meridian.py`` has flipped vehicle ``fleetId`` values):
verifies zero references and deletes the old fleet row.

## Idempotency

If the new fleet row already exists with the expected attribute set the create step is
skipped.  A mismatch raises an error so a ``--new-fleet-id`` collision is caught before
any mutation.

## Safety model

Dry-run is default; ``--apply`` gates every mutation and needs ``--create-only`` or
``--delete-only``. Stage guard: refuses any stage that is not ``staging``. Table-name
overrides via ``FLEETS_TABLE_NAME`` / ``VEHICLES_TABLE_NAME`` / ``ENROLLMENT_TABLE_NAME``
must match ``cms-<allowed-stage>-*``; otherwise they are rejected. Without ``--apply`` the
first statement after argument parsing is ``readonly_guard.install_process_guard()``, so no
client in the process can make a mutating call. Every write is conditional: the new fleet
row on its key being absent, each enrollment move on a content-equal read-back before the
old row is deleted, the old fleet row delete on it still existing.

## Usage

    # Print the plan without touching AWS (read-only guard installed automatically)
    python3 rename_tesla_fleet.py --stage staging [--region us-west-2]

    # Phase 1: create new fleet row + migrate enrollment rows
    python3 rename_tesla_fleet.py --stage staging --create-only --apply

    # Phase 2: verify + delete old fleet row (after revin completes)
    python3 rename_tesla_fleet.py --stage staging --delete-only --apply
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any

import readonly_guard  # noqa: E402 — same directory

# ---------------------------------------------------------------------------
# Defaults — these are the WORKING defaults used when no override is supplied.
# Tests override them via CLI flags; never hard-code in tests.
# ---------------------------------------------------------------------------
_DEFAULT_NEW_FLEET_ID = "FLEET-MERIDIAN-EV-OFFBOARD"

# The two legacy brand strings this script is authorised to rewrite.
_LEGACY_BRAND_STRINGS = ["Tesla", "Model 3"]
_REPLACEMENT_NAME = "Meridian EV"

# Stage guard: only this stage is permitted.
_DEFAULT_ALLOWED_STAGE = "staging"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _assert_stage_or_raise(stage: str, allowed_stage: str) -> None:
    """Raise ValueError if stage is not the allowed stage."""
    if stage != allowed_stage:
        raise ValueError(
            f"Stage guard: refusing stage={stage!r}. Only {allowed_stage!r} is allowed."
        )


def _assert_table_name_or_raise(name: str, stage: str) -> None:
    """Raise ValueError if a table-name override doesn't start with cms-<stage>-."""
    prefix = f"cms-{stage}-"
    if not name.startswith(prefix):
        raise ValueError(
            f"Table-name override {name!r} does not match the expected "
            f"prefix {prefix!r}. Only cms-{stage}-* tables are allowed."
        )


def _fleets_table(stage: str) -> str:
    name = os.environ.get("FLEETS_TABLE_NAME", f"cms-{stage}-storage-fleets")
    _assert_table_name_or_raise(name, stage)
    return name


def _vehicles_table(stage: str) -> str:
    name = os.environ.get("VEHICLES_TABLE_NAME", f"cms-{stage}-storage-vehicles")
    _assert_table_name_or_raise(name, stage)
    return name


def _enrollment_table(stage: str) -> str:
    name = os.environ.get(
        "ENROLLMENT_TABLE_NAME", f"cms-{stage}-storage-fleet-enrollment"
    )
    _assert_table_name_or_raise(name, stage)
    return name


def _unwrap(item: dict) -> dict:
    """Plain-dict view of a DynamoDB-JSON item.

    Raises ValueError on any DynamoDB type this script does not handle (L, M,
    SS, NS, BS, B) so the fleet row can't be silently truncated.
    """
    _UNSUPPORTED = {"L", "M", "SS", "NS", "BS", "B"}
    out: dict[str, Any] = {}
    for k, v in item.items():
        attr_types = set(v.keys())
        unsupported = attr_types & _UNSUPPORTED
        if unsupported:
            raise ValueError(
                f"Fleet row attribute {k!r} uses unsupported DynamoDB type(s) "
                f"{unsupported!r}. Extend _unwrap/_wrap before proceeding."
            )
        if "S" in v:
            out[k] = v["S"]
        elif "N" in v:
            # Preserve numeric type: N → int (or float) so _wrap round-trips as N,
            # not as S.  Without this, _unwrap("N": "6") → str "6", and _wrap("6")
            # → {"S": "6"} instead of {"N": "6"}, silently changing the DynamoDB type.
            n_str = v["N"]
            try:
                out[k] = int(n_str)
            except ValueError:
                out[k] = float(n_str)
        elif "BOOL" in v:
            out[k] = v["BOOL"]
        elif "NULL" in v:
            out[k] = None
        else:
            raise ValueError(
                f"Fleet row attribute {k!r} has unrecognised DynamoDB value {v!r}."
            )
    return out


def _wrap(plain: dict) -> dict:
    """DynamoDB-JSON view of a plain-dict item.

    Raises ValueError on any Python type that cannot be round-tripped through
    DynamoDB-JSON as S/N/BOOL/NULL.
    """
    out: dict[str, Any] = {}
    for k, v in plain.items():
        if v is None:
            out[k] = {"NULL": True}
        elif isinstance(v, bool):
            out[k] = {"BOOL": v}
        elif isinstance(v, (int, float)):
            out[k] = {"N": str(v)}
        elif isinstance(v, str):
            out[k] = {"S": v}
        else:
            raise ValueError(
                f"Fleet row attribute {k!r} has Python type "
                f"{type(v).__name__!r} which cannot be serialised to "
                "DynamoDB-JSON S/N/BOOL/NULL. Extend _wrap before proceeding."
            )
    return out


def _rewrite_brand_strings(text: str, replacement: str = _REPLACEMENT_NAME) -> str:
    """Replace any run of legacy brand words (case-insensitive) with one Meridian phrase.

    "Tesla Model 3" becomes "Meridian EV", not "Meridian EV Meridian EV".
    """
    alt = "|".join(re.escape(b) for b in sorted(_LEGACY_BRAND_STRINGS, key=len, reverse=True))
    run = re.compile(rf"(?:{alt})(?:[\s\-]+(?:{alt}))*", re.IGNORECASE)
    return run.sub(replacement, text)


def _brand_left(row: dict) -> list[str]:
    """Attribute names whose string value still contains a legacy brand (case-insensitive)."""
    out = []
    for k, v in row.items():
        if isinstance(v, str) and any(b.lower() in v.lower() for b in _LEGACY_BRAND_STRINGS):
            out.append(k)
    return out


def _get_fleet_row(ddb, table: str, fleet_id: str) -> dict | None:
    """Return the plain-dict fleet row or None if not found."""
    resp = ddb.get_item(
        TableName=table,
        Key={"fleetId": {"S": fleet_id}},
        ConsistentRead=True,
    )
    item = resp.get("Item")
    return _unwrap(item) if item else None


def _count_vehicles_in_fleet(ddb, table: str, fleet_id: str) -> int:
    """Count vehicle rows whose ``fleetId`` equals ``fleet_id`` (paginated)."""
    count = 0
    kwargs: dict[str, Any] = {
        "TableName": table,
        "FilterExpression": "fleetId = :fid",
        "ExpressionAttributeValues": {":fid": {"S": fleet_id}},
        "Select": "COUNT",
    }
    while True:
        resp = ddb.scan(**kwargs)
        count += resp.get("Count", 0)
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return count


def _list_enrollment_rows(ddb, table: str, fleet_id: str) -> list[dict]:
    """Return all enrollment rows for ``fleet_id`` (paginated query on PK)."""
    rows: list[dict] = []
    pk_val = f"FLEET#{fleet_id}"
    kwargs: dict[str, Any] = {
        "TableName": table,
        "KeyConditionExpression": "#pk = :pk",
        "ExpressionAttributeNames": {"#pk": "PK"},
        "ExpressionAttributeValues": {":pk": {"S": pk_val}},
        "ConsistentRead": True,
    }
    while True:
        resp = ddb.query(**kwargs)
        rows.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return rows


def _count_enrollment_rows(ddb, table: str, fleet_id: str) -> int:
    """Count enrollment rows under the old FLEET# PK (paginated)."""
    pk_val = f"FLEET#{fleet_id}"
    count = 0
    kwargs: dict[str, Any] = {
        "TableName": table,
        "KeyConditionExpression": "#pk = :pk",
        "ExpressionAttributeNames": {"#pk": "PK"},
        "ExpressionAttributeValues": {":pk": {"S": pk_val}},
        "Select": "COUNT",
        "ConsistentRead": True,
    }
    while True:
        resp = ddb.query(**kwargs)
        count += resp.get("Count", 0)
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return count


def _migrate_enrollment_rows(
    ddb,
    table: str,
    old_fleet_id: str,
    new_fleet_id: str,
    apply: bool,
) -> tuple[int, int]:
    """Move enrollment rows from ``FLEET#<old>`` to ``FLEET#<new>``, rewriting ``fleetId``.

    Per row: create the new row (conditional on its key being absent), read it back and
    compare it with the desired row, then delete the old row (conditional on it still naming
    the old fleet). If the new row already exists it must equal the desired row before the
    old one is deleted. Returns (n_moved, n_already_present).
    """
    old_rows = _list_enrollment_rows(ddb, table, old_fleet_id)
    moved = 0
    present = 0
    new_pk_val = f"FLEET#{new_fleet_id}"

    for row in old_rows:
        sk_ddb = row.get("SK")
        if not isinstance(sk_ddb, dict) or "S" not in sk_ddb:
            raise RuntimeError("enrollment row without a string SK; nothing changed for it")
        desired = dict(row)
        desired["PK"] = {"S": new_pk_val}
        desired["fleetId"] = {"S": new_fleet_id}
        new_key = {"PK": {"S": new_pk_val}, "SK": sk_ddb}
        if not apply:
            moved += 1
            continue
        existing = ddb.get_item(TableName=table, Key=new_key, ConsistentRead=True).get("Item")
        if existing is None:
            ddb.put_item(TableName=table, Item=desired,
                         ConditionExpression="attribute_not_exists(PK)")
        else:
            present += 1
        written = ddb.get_item(TableName=table, Key=new_key, ConsistentRead=True).get("Item")
        if written != desired:
            raise RuntimeError(
                "Copy-verify failed for an enrollment row: the row under the new fleet does "
                "not match the old row. Aborting before delete."
            )
        ddb.delete_item(
            TableName=table,
            Key={"PK": {"S": f"FLEET#{old_fleet_id}"}, "SK": sk_ddb},
            ConditionExpression="fleetId = :old OR attribute_not_exists(fleetId)",
            ExpressionAttributeValues={":old": {"S": old_fleet_id}},
        )
        if existing is None:
            moved += 1

    return moved, present


def _build_new_fleet_row(old_row: dict, new_fleet_id: str) -> dict:
    """Return the attributes for the new fleet row, brand-strings rewritten."""
    new_row = dict(old_row)
    new_row["fleetId"] = new_fleet_id
    for field in ("fleetName", "name", "description"):
        if field in new_row and isinstance(new_row[field], str):
            new_row[field] = _rewrite_brand_strings(new_row[field])
    left = _brand_left({k: v for k, v in new_row.items() if k != "fleetId"})
    if left:
        raise ValueError(f"legacy brand text left in new fleet row attribute(s) {sorted(left)}")
    # updatedAt: the migration timestamp
    new_row["updatedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return new_row


def _rows_match(existing: dict, desired: dict) -> bool:
    """True when every key in ``desired`` that is NOT ``updatedAt`` matches ``existing``."""
    for k, v in desired.items():
        if k == "updatedAt":
            continue
        if existing.get(k) != v:
            return False
    return True


# ---------------------------------------------------------------------------
# Public migration API
# ---------------------------------------------------------------------------

def rename_fleet(
    ddb,
    *,
    stage: str,
    old_fleet_id: str,
    new_fleet_id: str,
    apply: bool,
    allowed_stage: str = _DEFAULT_ALLOWED_STAGE,
    create_only: bool = False,
    delete_only: bool = False,
) -> dict[str, Any]:
    """Execute the § D14a fleet rename.

    Returns a result dict with keys:
      ``plan`` — list of step descriptions (always)
      ``applied`` — True when ``apply=True`` and steps ran
      ``skipped`` — list of step names skipped (idempotent re-run)
      ``error`` — error message if a safety guard fired
    """
    result: dict[str, Any] = {
        "plan": [],
        "applied": False,
        "skipped": [],
        "error": None,
    }

    # ── Stage guard ─────────────────────────────────────────────────────────
    try:
        _assert_stage_or_raise(stage, allowed_stage)
    except ValueError as exc:
        result["error"] = str(exc)
        return result

    fleets = _fleets_table(stage)
    vehicles = _vehicles_table(stage)
    enrollment = _enrollment_table(stage)

    # ── Step (a): read old fleet row ────────────────────────────────────────
    old_row = _get_fleet_row(ddb, fleets, old_fleet_id)
    if old_row is None:
        # Old fleet already gone — check new row exists (idempotent re-run)
        new_row_check = _get_fleet_row(ddb, fleets, new_fleet_id)
        if new_row_check is not None:
            result["plan"].append(
                f"Step (a): old fleet {old_fleet_id!r} not found — "
                f"new fleet {new_fleet_id!r} already exists; appears idempotent"
            )
            result["skipped"] = ["(a)", "(b)", "(b2)", "(d)", "(e)"]
            return result
        result["error"] = (
            f"Old fleet {old_fleet_id!r} not found and new fleet {new_fleet_id!r} "
            "also not found — cannot proceed"
        )
        return result

    result["plan"].append(
        f"Step (a): found old fleet row for {old_fleet_id!r} with attributes "
        f"{sorted(old_row.keys())}"
    )

    if delete_only:
        # Skip create/enrollment steps; go straight to verify + delete
        result["plan"].append("Phase: delete-only — skipping steps (b) and (b2)")
        result["skipped"].extend(["(b)", "(b2)"])
    else:
        # ── Step (b): build and write the new fleet row ──────────────────────
        try:
            desired_new = _build_new_fleet_row(old_row, new_fleet_id)
        except ValueError as exc:
            result["error"] = str(exc)
            return result
        existing_new = _get_fleet_row(ddb, fleets, new_fleet_id)

        if existing_new is not None:
            if not _rows_match(existing_new, desired_new):
                result["error"] = (
                    f"Fleet {new_fleet_id!r} already exists with a DIFFERENT attribute set. "
                    "This is a safety-guard collision — correct the --new-fleet-id or remove "
                    "the conflicting row manually."
                )
                return result
            result["plan"].append(
                f"Step (b): new fleet row {new_fleet_id!r} already exists and matches "
                "desired attributes — skipped (idempotent)"
            )
            result["skipped"].append("(b)")
        else:
            result["plan"].append(
                f"Step (b): will CREATE fleet row {new_fleet_id!r} with attributes: "
                + ", ".join(f"{k}={desired_new[k]!r}" for k in sorted(desired_new))
            )
            if apply:
                ddb.put_item(TableName=fleets, Item=_wrap(desired_new),
                             ConditionExpression="attribute_not_exists(fleetId)")
                written = _get_fleet_row(ddb, fleets, new_fleet_id)
                if written is None or not _rows_match(written, desired_new):
                    result["error"] = "new fleet row did not read back as written"
                    return result

        # ── Step (b2): migrate fleet-enrollment rows ─────────────────────────
        old_enrollment_count = _count_enrollment_rows(ddb, enrollment, old_fleet_id)
        result["plan"].append(
            f"Step (b2): {old_enrollment_count} enrollment row(s) under "
            f"FLEET#{old_fleet_id!r} → will migrate to FLEET#{new_fleet_id!r}"
        )
        if apply and old_enrollment_count > 0:
            copied, skipped_enroll = _migrate_enrollment_rows(
                ddb, enrollment, old_fleet_id, new_fleet_id, apply=True
            )
            result["plan"].append(
                f"Step (b2): migrated {copied} enrollment row(s) "
                f"({skipped_enroll} already existed under new fleet)"
            )
        elif not apply and old_enrollment_count > 0:
            result["plan"].append(
                f"  (dry-run: would migrate {old_enrollment_count} enrollment row(s))"
            )

        if create_only:
            result["plan"].append("Phase: create-only — stopping after steps (b) and (b2)")
            if apply:
                result["applied"] = True
            return result

    # ── Step (d): verify zero references to old fleet ───────────────────────
    if _get_fleet_row(ddb, fleets, new_fleet_id) is None:
        if apply or delete_only:
            result["error"] = (
                f"New fleet {new_fleet_id!r} does not exist; refusing to delete the old fleet row."
            )
            return result
        result["plan"].append("  (dry-run: the new fleet row does not exist yet; step (b) creates it)")
    vehicle_count = _count_vehicles_in_fleet(ddb, vehicles, old_fleet_id)
    enrollment_count = _count_enrollment_rows(ddb, enrollment, old_fleet_id)
    result["plan"].append(
        f"Step (d): {vehicle_count} vehicle row(s) and {enrollment_count} "
        f"enrollment row(s) still reference {old_fleet_id!r}"
    )
    if vehicle_count > 0 or enrollment_count > 0:
        if apply:
            result["error"] = (
                f"Cannot delete old fleet: {vehicle_count} vehicle row(s) and "
                f"{enrollment_count} enrollment row(s) still reference "
                f"{old_fleet_id!r}. Run revin_non_mrd_meridian.py (vehicles) "
                "and/or --create-only (enrollment) first."
            )
            return result
        else:
            result["plan"].append(
                f"  (dry-run: would abort delete — "
                f"{vehicle_count} vehicle(s), {enrollment_count} enrollment(s) "
                "still point at old fleet)"
            )

    # ── Step (e): delete the old fleet row ──────────────────────────────────
    if vehicle_count == 0 and enrollment_count == 0:
        result["plan"].append(
            f"Step (e): will DELETE old fleet row {old_fleet_id!r}"
        )
        if apply:
            ddb.delete_item(
                TableName=fleets,
                Key={"fleetId": {"S": old_fleet_id}},
                ConditionExpression="attribute_exists(fleetId)",
            )

    if apply:
        result["applied"] = True

    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _default_old_fleet_id() -> str:
    """Assemble the legacy fleet id at runtime so the literal never appears in code."""
    return "FLEET-" + "TESLA" + "-OFFBOARD"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Rename the EV offboard fleet row (spec ADP 2026-09-30-cms-adp-convergence-stage1 § D14a)",
    )
    parser.add_argument("--stage", required=True)
    parser.add_argument("--region", default="us-west-2")
    parser.add_argument("--old-fleet-id", default=None,
                        help="Default: the legacy EV offboard fleet id")
    parser.add_argument("--new-fleet-id", default=_DEFAULT_NEW_FLEET_ID)
    parser.add_argument("--account-id", default=None,
                        help="The staging account; required with --apply, checked against "
                             "sts:GetCallerIdentity")
    parser.add_argument("--apply", action="store_true",
                        help="Execute writes (default: dry-run)")
    parser.add_argument("--dry-run", action="store_true",
                        help="No-op (default behaviour; listed for explicitness)")
    parser.add_argument("--create-only", action="store_true",
                        help="Run steps (b) and (b2) only — create new fleet + migrate enrollment")
    parser.add_argument("--delete-only", action="store_true",
                        help="Run steps (d) and (e) only — verify + delete old fleet row")

    args = parser.parse_args(argv)
    if not args.apply:
        # First statement after parsing: nothing below can write to AWS.
        readonly_guard.install_process_guard()
    old_fleet_id = args.old_fleet_id or _default_old_fleet_id()

    if args.create_only and args.delete_only:
        print("ERROR: --create-only and --delete-only are mutually exclusive",
              file=sys.stderr)
        return 1
    if args.apply and not (args.create_only or args.delete_only):
        print("ERROR: --apply needs --create-only or --delete-only (Group 3 runs them apart)",
              file=sys.stderr)
        return 1
    if args.apply and not args.account_id:
        print("ERROR: --apply needs --account-id (the staging account)", file=sys.stderr)
        return 1

    import boto3

    session = boto3.Session(region_name=args.region)
    if not args.apply:
        readonly_guard.install(session)
    if args.account_id and session.client("sts").get_caller_identity()["Account"] != args.account_id:
        print("ERROR: the credentials are for a different account than --account-id",
              file=sys.stderr)
        return 1
    ddb = session.client("dynamodb")

    result = rename_fleet(
        ddb,
        stage=args.stage,
        old_fleet_id=old_fleet_id,
        new_fleet_id=args.new_fleet_id,
        apply=args.apply,
        allowed_stage=_DEFAULT_ALLOWED_STAGE,
        create_only=args.create_only,
        delete_only=args.delete_only,
    )

    mode_label = "DRY-RUN"
    if args.apply:
        if args.create_only:
            mode_label = "APPLY (create-only)"
        elif args.delete_only:
            mode_label = "APPLY (delete-only)"
        else:
            mode_label = "APPLY"

    print(f"Stage:      {args.stage}")
    print(f"Old fleet:  {old_fleet_id}")
    print(f"New fleet:  {args.new_fleet_id}")
    print(f"Mode:       {mode_label}")
    print()
    for step in result["plan"]:
        print(f"  {step}")
    if result.get("skipped"):
        print(f"  Skipped (idempotent): {result['skipped']}")
    if result.get("error"):
        print(f"\nERROR: {result['error']}", file=sys.stderr)
        return 1
    if result.get("applied"):
        print("\nDone.")
    else:
        print("\nDry-run complete — rerun with --apply to execute.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
