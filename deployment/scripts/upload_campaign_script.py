#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Upload a campaign Python script for FWE's MicroPython custom functions.

Spec 2026-12-23-fwe-python-custom-functions D7. Writes ``scripts/<name>/<module>.py`` to the stage's campaign
scripts bucket, where a campaign names it as
``custom_function('python', 'scripts/<name>/', '<module>', <args>...)``.

    deployment/.venv/bin/python deployment/scripts/upload_campaign_script.py \\
        --stage staging --name door-count --file rising_edge_count.py [--region us-west-2] [--dry-run]

The module name is the file's stem. Checks before any write: the name and module match the API's rules, the
file is at most 64 KiB of UTF-8, and it parses as Python (CPython syntax; MicroPython is a subset, so a
script that parses here can still fail on the car). Scripts are write-once: the bucket refuses an upload to an
existing key, and only the principals in CAMPAIGN_SCRIPTS_UPLOADER_ARNS (deployment/config/<stage>.env) may write.
To change a script, upload it under a new --name and point a new campaign version at it.
To pull a script, retire the campaigns that name it, or delete every version of its key (the bucket is versioned:
a plain delete leaves older versions that a delete-marker removal brings back, and a car that already holds a
version's ID can still read that version by ID).

FWE passes None for a signal that has no value yet, and after invoke() raises it stops calling the function for
that campaign version, so a script must handle None arguments (e.g. ``return speed is not None and speed > 5``).

Every car's certificate can read every script in the bucket, and every campaign author can name any of them:
don't put secrets, credentials or tenant-confidential logic in a script.
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
MODULE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
MAX_BYTES = 64 * 1024
PREFIX = "scripts/"
UPLOADERS_SETTING = "CAMPAIGN_SCRIPTS_UPLOADER_ARNS"


def bucket_name(stage: str, region: str, account: str) -> str:
    """Same as ``deployment/stacks/campaign_scripts.py::bucket_name`` (pinned by test)."""
    return f"cms-{stage}-campaign-scripts-{region}-{account}"


def check_script(name: str, path: Path) -> tuple[str, bytes]:
    """Return ``(key, body)`` or raise ``ValueError`` naming what is wrong."""
    if not NAME_RE.fullmatch(name):
        raise ValueError(f"--name {name!r} must be 1-63 lower-case letters, digits or '-', starting with a letter or digit")
    module = path.stem
    if path.suffix != ".py" or not MODULE_RE.fullmatch(module):
        raise ValueError(f"{path.name!r}: the file must be <module>.py with a Python identifier as the module name")
    body = path.read_bytes()
    if len(body) > MAX_BYTES:
        raise ValueError(f"{path.name}: {len(body)} bytes; the limit is {MAX_BYTES}")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path.name}: not UTF-8 ({exc})") from exc
    try:
        tree = ast.parse(text, filename=path.name)
    except SyntaxError as exc:
        raise ValueError(f"{path.name}: syntax error at line {exc.lineno}: {exc.msg}") from exc
    if not any(isinstance(n, ast.FunctionDef) and n.name == "invoke" for n in tree.body):
        raise ValueError(f"{path.name}: FWE calls a top-level function named invoke(); the script has none")
    return f"{PREFIX}{name}/{module}.py", body


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--stage", required=True)
    ap.add_argument("--name", required=True, help="script directory under scripts/ (the campaign's s3Prefix)")
    ap.add_argument("--file", required=True, type=Path, help="<module>.py")
    ap.add_argument("--region", default=None, help="default: the session's region")
    ap.add_argument("--profile", default=None)
    ap.add_argument("--dry-run", action="store_true", help="check the script and print the target; no write")
    a = ap.parse_args(argv)

    try:
        key, body = check_script(a.name, a.file)
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    import boto3  # after the local checks, so a bad file fails without credentials

    session = boto3.Session(profile_name=a.profile, region_name=a.region)
    region = session.region_name
    if not region:
        print("ERROR: no region; pass --region", file=sys.stderr)
        return 2
    account = session.client("sts").get_caller_identity()["Account"]
    bucket = bucket_name(a.stage, region, account)
    prefix = f"{PREFIX}{a.name}/"
    module = a.file.stem
    print(f"s3://{bucket}/{key}  ({len(body)} bytes)")
    print(f"campaign expression: custom_function('python', '{prefix}', '{module}', <args>...)")
    if a.dry_run:
        print("dry run: nothing written")
        return 0
    from botocore.exceptions import ClientError

    try:
        # Write-once (the bucket refuses a PutObject without If-None-Match): a script under a live campaign can't
        # be replaced. A changed script needs a new --name and a new campaign version.
        session.client("s3").put_object(
            Bucket=bucket, Key=key, Body=body, ContentType="text/x-python", ExpectedBucketOwner=account,
            IfNoneMatch="*",
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("PreconditionFailed", "412", "ConditionalRequestConflict"):
            print(f"ERROR: {key} already exists; scripts are write-once. Upload under a new --name and point "
                  "a new campaign version at it.", file=sys.stderr)
            return 1
        if code in ("AccessDenied", "403"):
            print(f"ERROR: access denied writing {key}. Only the principals in {UPLOADERS_SETTING} "
                  "(deployment/config/<stage>.env) may upload.", file=sys.stderr)
            return 1
        raise
    print("uploaded")
    return 0


if __name__ == "__main__":
    sys.exit(main())
