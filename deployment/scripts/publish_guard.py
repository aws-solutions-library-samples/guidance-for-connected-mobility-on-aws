# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Publish guard: refuse a publish-model-manifests run that would move a published decoder manifest pointer.

Runs between the snapshot-only loop and the publish-pointer loop of ``make publish-model-manifests``. For each
model's ``decoderManifestRef`` in ``config/fwe_model_manifests.yaml`` it compares the sync ID of the just-built
``<bin-dir>/<ref>.bin`` with the ``syncId`` of the ``DECODER#<ref>#1`` / ``CURRENT_BUILD`` pointer in
``cms-<stage>-decoder-manifest``:

  FIRST  no pointer yet (fresh environment): publishing creates it
  SAME   pointer already names the built sync ID: publishing is a content no-op
  MOVE   pointer names a different sync ID: publishing would move it

CLI::

    publish_guard.py --stage <s> --region <r> --bin-dir <dir> [--profile <p>] [--models-yaml <path>]

Exit codes:
  0  no ref is MOVE
  1  one or more refs are MOVE; a deliberate re-publish runs with SKIP_PUBLISH_GUARD=1 (the move guard in
     generate_decoder_manifest.py still checks every car)
  2  fail closed: missing/unparsable bin, a bin whose sync ID belongs to another ref, any DynamoDB read error,
     an empty ref list, a missing required argument

IAM (read-only): dynamodb:GetItem on arn:aws:dynamodb:<region>:<account>:table/cms-<stage>-decoder-manifest.
"""
from __future__ import annotations

import argparse
import os
import sys

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import boto3  # noqa: E402
import yaml  # noqa: E402
import readonly_guard  # noqa: E402
from generate_decoder_manifest import _parse_proto_sync_id  # noqa: E402

_DEFAULT_YAML = os.path.join(os.path.dirname(_SCRIPTS_DIR), "config", "fwe_model_manifests.yaml")

FIRST, SAME, MOVE = "FIRST", "SAME", "MOVE"


class GuardError(Exception):
    """Any condition the guard cannot decide on; always exit 2."""


def load_refs(path: str) -> list[str]:
    """Each model's decoderManifestRef, the same expression the Makefile loops use."""
    with open(path) as fh:
        doc = yaml.safe_load(fh)
    return [m["decoderManifestRef"] for m in doc["models"].values()]


def built_sync_id(bin_dir: str, ref: str) -> str:
    """Sync ID of ``<bin_dir>/<ref>.bin``; raises GuardError unless it parses and its base equals *ref*."""
    path = os.path.join(bin_dir, f"{ref}.bin")
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        raise GuardError(f"{ref}: cannot read {path}: {exc}") from exc
    sync_id = _parse_proto_sync_id(data)
    if not sync_id or "@" not in sync_id:
        raise GuardError(f"{ref}: no parsable sync ID in {path}")
    base = sync_id.rsplit("@", 1)[0]
    if base != ref:
        raise GuardError(f"{ref}: {path} carries sync ID {sync_id!r} for {base!r}, not {ref!r}")
    return sync_id


def verdict(table: object, ref: str, built: str) -> tuple[str, str | None]:
    """(verdict, published syncId or None). A read error propagates (the caller exits 2)."""
    resp = table.get_item(Key={"pk": f"DECODER#{ref}#1", "sk": "CURRENT_BUILD"}, ConsistentRead=True)
    item = resp.get("Item")
    if item is None:
        return FIRST, None
    published = item.get("syncId")
    if not published:
        raise GuardError(f"{ref}: CURRENT_BUILD pointer has no syncId")
    return (SAME if published == built else MOVE), published


def main(argv: list[str] | None = None, session: object | None = None) -> int:
    """Entry point. *session* is injected by tests; None → a boto3.Session from the args."""
    parser = argparse.ArgumentParser(description="Refuse a publish that would move a decoder manifest pointer.")
    parser.add_argument("--stage", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--bin-dir", required=True)
    parser.add_argument("--profile", default="", help="AWS profile (empty string = no profile)")
    parser.add_argument("--models-yaml", default=_DEFAULT_YAML)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2

    table_name = f"cms-{args.stage}-decoder-manifest"
    try:
        refs = load_refs(args.models_yaml)
        if not refs:
            raise GuardError(f"no decoderManifestRef in {args.models_yaml}")
        built = {ref: built_sync_id(args.bin_dir, ref) for ref in refs}
        if session is None:
            session = boto3.Session(region_name=args.region, profile_name=args.profile or None)
        readonly_guard.install(session)
        table = session.resource("dynamodb", region_name=args.region).Table(table_name)
        results = [(ref, *verdict(table, ref, built[ref])) for ref in refs]
    except Exception as exc:  # noqa: BLE001  fail closed: never treat an error as FIRST
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    moves = []
    for ref, v, published in results:
        if v == MOVE:
            moves.append(f"{ref}: {published} -> {built[ref]}")
            print(f"  {ref}: MOVE {published} -> {built[ref]}")
        elif v == SAME:
            print(f"  {ref}: SAME {built[ref]}")
        else:
            print(f"  {ref}: FIRST (no pointer yet) -> {built[ref]}")

    if moves:
        print(f"BLOCKED: publishing would move {len(moves)} pointer(s) in {table_name}:")
        for line in moves:
            print(f"  {line}")
        print("A re-publish that moves pointers needs SKIP_PUBLISH_GUARD=1 on purpose "
              "(the move guard still checks every car).")
        return 1
    print(f"{table_name} ({args.region}): no pointer would move — ok to publish.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
