# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""VSS seed guard: refuse a seed run from this tree while the signal catalog is still on pre-rename paths.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment spec D5 (the catalog rename is a conditional SET; seeds
never rewrite whole rows over it) and D7 step 3 (vss_rename.py --apply). Review g3c1 cycle 1 Warning 3.

The seed writers in this tree carry VSS 6.1 paths (``_lib.vss_paths.load_renames()`` values). Run against a
catalog whose rows still carry the old paths, they would rewrite rows whole and add new-FQN decoder rows beside
the old ones. This guard scans ``cms-<stage>-signal-catalog`` and blocks when any row's ``vss_path`` is an old
path of a kept rename.

CLI::

    vss_seed_guard.py --stage <s> --region <r> [--profile <p>]

Exit codes:
  0  no row carries an old path (fresh empty table, or the rename has run), or the table doesn't exist yet
  1  one or more rows carry an old path: run vss_rename.py --apply first
  2  any other error: AWS/botocore, ReadOnlyViolation, a bad profile (fail closed)

IAM (read-only, nothing else): dynamodb:Scan on
arn:aws:dynamodb:<region>:<account>:table/cms-<stage>-signal-catalog. The process-wide read-only guard refuses
any other call.
"""
from __future__ import annotations

import argparse
import os
import sys

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import boto3  # noqa: E402
import botocore.exceptions  # noqa: E402
import readonly_guard  # noqa: E402
from _lib import vss_paths  # noqa: E402

_MAX_EXAMPLES = 5


def find_old_paths(client: object, table: str, old_paths: set[str]) -> list[str]:
    """Scan *table* (every page) and return the ``vss_path`` values that are in *old_paths*."""
    found: list[str] = []
    kwargs: dict = {"TableName": table, "ProjectionExpression": "vss_path"}
    while True:
        resp = client.scan(**kwargs)
        for item in resp.get("Items", []):
            path = item.get("vss_path", {}).get("S")
            if path in old_paths:
                found.append(path)
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key
    return found


def main(argv: list[str] | None = None, session: object | None = None) -> int:
    """Entry point. *session* is injected by tests; None → build a boto3.Session from the args."""
    # First statement: the process is read-only before any boto3 client exists. A failure here (e.g. an empty
    # AWS_PROFILE in the environment) is an error, exit 2, never the "old paths found" exit 1.
    try:
        readonly_guard.install_process_guard()
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(
        description="Block seeding while the signal catalog still carries pre-rename VSS paths."
    )
    parser.add_argument("--stage", required=True, help="Deployment stage, e.g. staging")
    parser.add_argument("--region", required=True, help="AWS region, e.g. us-west-2")
    parser.add_argument("--profile", default="", help="AWS profile (empty string = no profile)")
    args = parser.parse_args(argv)

    table = f"cms-{args.stage}-signal-catalog"
    try:
        old_paths = set(vss_paths.load_renames())
        if session is None:
            session = boto3.Session(region_name=args.region, profile_name=args.profile or None)
        client = session.client("dynamodb", region_name=args.region)
        found = find_old_paths(client, table, old_paths)
    except botocore.exceptions.ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            print(f"{table} does not exist yet in {args.region}; nothing to guard — ok to seed.")
            return 0
        print(f"ERROR AWS ClientError: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001  fail closed (ReadOnlyViolation, ProfileNotFound, ...)
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if found:
        examples = sorted(set(found))[:_MAX_EXAMPLES]
        print(f"BLOCKED: {len(found)} row(s) in {table} still carry a pre-rename vss_path, e.g.:")
        for path in examples:
            print(f"  {path}")
        print("run vss_rename.py --apply (spec D7 step 3) before seeding from this tree")
        return 1

    print(f"{table} ({args.region}): no pre-rename vss_path rows — ok to seed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
