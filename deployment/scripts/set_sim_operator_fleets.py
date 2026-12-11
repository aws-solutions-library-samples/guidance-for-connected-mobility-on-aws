#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Set or clear the simOperatorReturnToService flag on the four staging demo fleets.

Spec: .kiro/specs/2026-11-02-fi-ground-book-return D5 (task 3.2).

PURPOSE
-------
The Fleet Intelligence simulated-fleet-operator stand-in
(``services/fleet_intelligence/sim_operator.run``) calls ``return_to_service_core``
on eligible vehicles only in fleets whose ``simOperatorReturnToService`` attribute is
the **boolean** ``True``. This script sets or clears that flag on the four staging
demo fleets listed in ``DEMO_FLEET_IDS``.

SAFETY
------
Dry-run by default: ``readonly_guard.install_process_guard()`` is called BEFORE any
boto3 Session or client is built, so any write attempt raises ``ReadOnlyViolation``
immediately rather than being silently skipped.

``--apply`` and ``--off`` call ``update_item`` with
``ConditionExpression="attribute_exists(fleetId)"`` so the write only lands if the
fleet row already exists — phantom rows can never be created by this script.

IDEMPOTENCY
-----------
Re-running ``--apply`` sets the boolean to ``True`` again (DynamoDB UpdateItem is
idempotent when the value doesn't change). Re-running ``--off`` removes the attribute
again (REMOVE on an absent attribute is a no-op).

Usage::

    # Dry run (default) — reads each fleet and prints current value; no writes.
    python3 set_sim_operator_fleets.py --stage staging

    # Apply: set simOperatorReturnToService = True on each fleet.
    python3 set_sim_operator_fleets.py --stage staging --apply

    # Off: remove simOperatorReturnToService from each fleet.
    python3 set_sim_operator_fleets.py --stage staging --off
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Optional

import boto3
from botocore.exceptions import ClientError

# ---------------------------------------------------------------------------
# Import readonly_guard from the same scripts/ directory
# ---------------------------------------------------------------------------

sys.path.insert(0, str(Path(__file__).parent))
import readonly_guard  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: The four staging demo fleet IDs the stand-in processes (spec D5 § Setting).
DEMO_FLEET_IDS: list[str] = [
    "demo-lastmile-delivery",
    "demo-field-service",
    "demo-city-public",
    "demo-rental-carshare",
]

#: DynamoDB attribute name (boolean) the sim-operator job reads.
SETTING_KEY = "simOperatorReturnToService"


def _fleets_table_name(stage: str) -> str:
    return f"cms-{stage}-storage-fleets"


# ---------------------------------------------------------------------------
# DynamoDB helpers
# ---------------------------------------------------------------------------


def _build_session(profile: Optional[str], region: str) -> boto3.Session:
    return boto3.Session(profile_name=profile, region_name=region)


def _get_fleet(ddb_client, table_name: str, fleet_id: str) -> Optional[dict]:
    """Return the raw DynamoDB item for fleet_id, or None if not found."""
    resp = ddb_client.get_item(
        TableName=table_name,
        Key={"fleetId": {"S": fleet_id}},
        ConsistentRead=True,
    )
    return resp.get("Item")


def _current_setting_str(item: Optional[dict]) -> str:
    """Human-readable current value of SETTING_KEY."""
    if item is None:
        return "NOT FOUND"
    val = item.get(SETTING_KEY)
    if val is None:
        return "absent (off)"
    if isinstance(val, dict):
        # Low-level DynamoDB notation: {"BOOL": True}
        b = val.get("BOOL")
        return str(b) if b is not None else repr(val)
    return repr(val)


def _set_setting(ddb_client, table_name: str, fleet_id: str) -> None:
    """Set simOperatorReturnToService = True with row-exists condition."""
    ddb_client.update_item(
        TableName=table_name,
        Key={"fleetId": {"S": fleet_id}},
        UpdateExpression="SET #k = :v",
        ExpressionAttributeNames={"#k": SETTING_KEY},
        ExpressionAttributeValues={":v": {"BOOL": True}},
        ConditionExpression="attribute_exists(fleetId)",
    )


def _remove_setting(ddb_client, table_name: str, fleet_id: str) -> None:
    """REMOVE simOperatorReturnToService with row-exists condition."""
    ddb_client.update_item(
        TableName=table_name,
        Key={"fleetId": {"S": fleet_id}},
        UpdateExpression="REMOVE #k",
        ExpressionAttributeNames={"#k": SETTING_KEY},
        ConditionExpression="attribute_exists(fleetId)",
    )


# ---------------------------------------------------------------------------
# Core run logic
# ---------------------------------------------------------------------------


def run(
    stage: str,
    dry_run: bool,
    region: str = "us-west-2",
    profile: Optional[str] = None,
    apply_on: Optional[bool] = None,  # True = --apply, False = --off, None = dry_run
) -> int:
    """Execute the setting script.

    Returns 0 on success, 1 on any error.

    ``dry_run=True`` overrides ``apply_on``; the process guard is installed before
    any client is built.
    """
    # ── Guard: install BEFORE any boto3.Session or client ─────────────────
    if dry_run:
        readonly_guard.install_process_guard()

    session = _build_session(profile, region)
    ddb = session.client("dynamodb")
    table_name = _fleets_table_name(stage)

    mode = "DRY-RUN (pass --apply to write)" if dry_run else ("APPLY" if apply_on else "OFF")
    print("=" * 70)
    print(f"Stage : {stage}")
    print(f"Table : {table_name}")
    print(f"Mode  : {mode}")
    print(f"Key   : {SETTING_KEY}")
    print("=" * 70)

    errors = 0
    for fleet_id in DEMO_FLEET_IDS:
        print(f"\n  Fleet: {fleet_id}")
        try:
            before_item = _get_fleet(ddb, table_name, fleet_id)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "?")
            print(f"    [ERROR] get_item failed ({code}): {exc}", file=sys.stderr)
            errors += 1
            continue

        before_val = _current_setting_str(before_item)
        print(f"    BEFORE: {SETTING_KEY} = {before_val}")

        if dry_run:
            if apply_on:
                print(f"    WOULD SET  : {SETTING_KEY} = True")
            elif apply_on is False:
                print(f"    WOULD REMOVE: {SETTING_KEY}")
            else:
                print(f"    (no write — dry run)")
            continue

        # ── Write ─────────────────────────────────────────────────────────
        if before_item is None:
            print(f"    [SKIP] fleet row not found — cannot write without a row", file=sys.stderr)
            errors += 1
            continue

        try:
            if apply_on:
                _set_setting(ddb, table_name, fleet_id)
            else:
                _remove_setting(ddb, table_name, fleet_id)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "?")
            if code == "ConditionalCheckFailedException":
                print(
                    f"    [REFUSED] row-exists condition failed — fleet row disappeared "
                    f"between read and write (race condition); retry.",
                    file=sys.stderr,
                )
            else:
                print(f"    [ERROR] update_item failed ({code}): {exc}", file=sys.stderr)
            errors += 1
            continue

        # ── Read back and show after ───────────────────────────────────────
        try:
            after_item = _get_fleet(ddb, table_name, fleet_id)
        except ClientError:
            after_item = None

        after_val = _current_setting_str(after_item)
        verb = "SET" if apply_on else "REMOVED"
        print(f"    [{verb}] AFTER: {SETTING_KEY} = {after_val}")

    print("\n" + "=" * 70)
    if errors:
        print(f"ERRORS: {errors}", file=sys.stderr)
        return 1
    print("Done.")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Set or clear simOperatorReturnToService on the four staging demo fleets. "
            "Dry-run by default."
        )
    )
    parser.add_argument(
        "--stage",
        required=True,
        metavar="<stage>",
        help="Deployment stage, e.g. staging.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Set simOperatorReturnToService = True on each fleet.",
    )
    mode.add_argument(
        "--off",
        action="store_true",
        default=False,
        help="Remove simOperatorReturnToService from each fleet.",
    )
    parser.add_argument(
        "--region",
        default="us-west-2",
        metavar="<region>",
    )
    parser.add_argument(
        "--profile",
        default=None,
        metavar="<profile>",
        help="AWS CLI profile.",
    )
    args = parser.parse_args(argv)

    dry_run = not (args.apply or args.off)
    apply_on: Optional[bool]
    if args.apply:
        apply_on = True
    elif args.off:
        apply_on = False
    else:
        apply_on = None

    sys.exit(run(
        stage=args.stage,
        dry_run=dry_run,
        apply_on=apply_on,
        region=args.region,
        profile=args.profile,
    ))


if __name__ == "__main__":
    main()
