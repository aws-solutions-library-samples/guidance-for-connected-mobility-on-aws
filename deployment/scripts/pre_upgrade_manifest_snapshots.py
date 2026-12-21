# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pre-upgrade manifest snapshots: record a ``--rollback`` target for every model's decoder manifest.

A v0.5.x deployment has no ``CURRENT_BUILD`` pointer for the Meridian manifests, so the upgrade's first
per-model publish has nothing to roll back to. Run this at upgrade step 1, before steps 3-4 rewrite the decoder
rows. For each ``decoderManifestRef`` in ``config/fwe_model_manifests.yaml`` (as ``publish_guard.load_refs``):

  pointer present  record its ``syncId`` as the rollback target (refused if its MANIFEST is already in VSS
                   units); nothing is written
  no pointer       ``generate_decoder_manifest.py --snapshot-only`` builds and stores a snapshot of the
                   current (old-units) decoder rows; its sync ID is the rollback target
  no pointer and   (every Meridian ref on a v0.5.x deployment: its deploy-all seeds no Meridian rows) recorded with
  no decoder rows  ``"rollback_sync_id": null, "source": "none"``: its cars decode the baseline by fallback, and
                   a snapshot of the empty partition would carry no old-unit signal; nothing is written

CLI::

    pre_upgrade_manifest_snapshots.py --stage <s> --region <r> --out <file> [--profile <p>]
                                      [--models-yaml <path>] [--dry-run]

``--out`` gets ``{"stage", "region", "written_at", "models": [{"ref", "rollback_sync_id", "source"}]}``, written
only on success and never overwritten. ``--dry-run`` reads the pointers and each pointer's MANIFEST, and writes
nothing.

Exit codes:
  0  record written (or dry run done)
  1  a snapshot build failed, or its MANIFEST item is missing or has no s3Key
  2  fail closed: --out already exists, a bin whose sync ID belongs to another ref, a MANIFEST already in VSS
     units (not a pre-upgrade build), a read error in the script's own DynamoDB reads (one inside the snapshot
     build is exit 1), an empty ref list, a bad argument, no --profile and no AWS_PROFILE

This script never moves, writes or deletes a ``CURRENT_BUILD`` pointer. Its own reads go through a session with
``readonly_guard`` installed; the only writes are those of ``generate_decoder_manifest.main --snapshot-only``
(SIGNAL_NAME#/MANIFEST items and a content-addressed S3 object, no pointer).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import boto3  # noqa: E402
from boto3.dynamodb.conditions import Key  # noqa: E402
import readonly_guard  # noqa: E402
from generate_decoder_manifest import _parse_proto_sync_id  # noqa: E402
from publish_guard import _DEFAULT_YAML, load_refs  # noqa: E402


class SnapshotFailed(Exception):
    """Exit 1: the snapshot build or its stored record is incomplete."""


class Refused(Exception):
    """Exit 2: fail closed."""


def pointer_sync_id(table, ref: str) -> str | None:
    """syncId of ``DECODER#<ref>#1`` / ``CURRENT_BUILD``, or None when there is no pointer."""
    item = table.get_item(Key={"pk": f"DECODER#{ref}#1", "sk": "CURRENT_BUILD"}, ConsistentRead=True).get("Item")
    if item is None:
        return None
    sync_id = item.get("syncId")
    if not sync_id:
        raise Refused(f"{ref}: CURRENT_BUILD pointer has no syncId")
    return sync_id


def bin_sync_id(path: str, ref: str) -> str:
    """Sync ID parsed from the built bin; its base must equal *ref*."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        raise SnapshotFailed(f"{ref}: cannot read {path}: {exc}") from exc
    sync_id = _parse_proto_sync_id(data)
    if not sync_id or "@" not in sync_id:
        raise Refused(f"{ref}: no parsable sync ID in {path}")
    base = sync_id.rsplit("@", 1)[0]
    if base != ref:
        raise Refused(f"{ref}: {path} carries sync ID {sync_id!r} for {base!r}, not {ref!r}")
    return sync_id


def check_manifest(table, ref: str, sync_id: str) -> None:
    """The snapshot's MANIFEST item exists, has an s3Key, and is not already in VSS units."""
    item = table.get_item(Key={"pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST"}, ConsistentRead=True).get("Item")
    if item is None:
        raise SnapshotFailed(f"{ref}: no MANIFEST item for {sync_id}")
    if not item.get("s3Key"):
        raise SnapshotFailed(f"{ref}: MANIFEST item for {sync_id} has no s3Key")
    if "vssUnits" in item:
        raise Refused(f"{ref}: {sync_id}: decoder rows already in VSS units: not a pre-upgrade build; "
                      "run this at step 1, before step 3")


def has_decoder_rows(table, ref: str) -> bool:
    """True when ``DECODER#<ref>#1`` holds at least one ``SIGNAL_DECODER#`` row (consistent read).

    A v0.5.x deployment has none for the Meridian manifests (its `make deploy-all` seeds only the legacy base), so
    there the cars on those models decode the baseline (``cms-fleet-v3``) by fallback, and a snapshot of the empty
    partition is no rollback target: it would carry only the DTC decoders and no old-unit signal (prompt 358)."""
    resp = table.query(
        KeyConditionExpression=Key("pk").eq(f"DECODER#{ref}#1") & Key("sk").begins_with("SIGNAL_DECODER#"),
        ConsistentRead=True,
        Limit=1,
    )
    return bool(resp.get("Items"))


NO_TARGET_REASON = ("no decoder rows and no pointer: before the upgrade, cars on this model decode the baseline "
                    "by fallback; there is no old-unit rollback target (fix forward)")


def snapshot(table, ref: str, args, tmp_dir: str, gdm_main) -> str:
    """Build the snapshot with generate_decoder_manifest.main --snapshot-only; return its sync ID."""
    out_bin = os.path.join(tmp_dir, f"{ref}.bin")
    argv = ["--stage", args.stage, "--region", args.region]
    if args.profile:
        argv += ["--profile", args.profile]
    argv += ["--manifest", ref, "--snapshot-only", "--out", out_bin]
    try:
        rc = gdm_main(argv)
    except Exception as exc:  # noqa: BLE001  a failed build is exit 1 (review p286 c2 S1)
        raise SnapshotFailed(f"{ref}: generate_decoder_manifest --snapshot-only raised {type(exc).__name__}: {exc}") from exc
    if rc != 0:
        raise SnapshotFailed(f"{ref}: generate_decoder_manifest --snapshot-only exited {rc}")
    sync_id = bin_sync_id(out_bin, ref)
    check_manifest(table, ref, sync_id)
    return sync_id


def main(argv: list[str] | None = None, session: object | None = None, gdm_main=None) -> int:
    """Entry point. *session* and *gdm_main* are injected by tests."""
    parser = argparse.ArgumentParser(description="Record a pre-upgrade rollback target per decoder manifest.")
    parser.add_argument("--stage", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--profile", default="", help="AWS profile (empty string = no profile)")
    parser.add_argument("--models-yaml", default=_DEFAULT_YAML)
    parser.add_argument("--dry-run", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2

    # One profile for the script's reads and generate_decoder_manifest's snapshot writes (review p286 c2 W1):
    # generate_decoder_manifest.main always names a profile (AWS_PROFILE, else "default"), so the default credential
    # chain here could read one account while the snapshots are written to another.
    profile = args.profile or os.environ.get("AWS_PROFILE") or ""
    if not profile and session is None:
        print("ERROR: pass --profile or set AWS_PROFILE: the snapshot writes run under a named profile, and the "
              "reads must use the same credentials", file=sys.stderr)
        return 2
    args.profile = profile

    if os.path.exists(args.out):
        print(f"ERROR: {args.out} already exists; refusing to overwrite the rollback record", file=sys.stderr)
        return 2

    table_name = f"cms-{args.stage}-decoder-manifest"
    try:
        refs = load_refs(args.models_yaml)
        if not refs:
            raise Refused(f"no decoderManifestRef in {args.models_yaml}")
        if session is None:
            session = boto3.Session(region_name=args.region, profile_name=args.profile or None)
        readonly_guard.install(session)
        table = session.resource("dynamodb", region_name=args.region).Table(table_name)
        pointers = {ref: pointer_sync_id(table, ref) for ref in refs}
        # A no-pointer ref with an empty partition gets no snapshot (has_decoder_rows); read before any write.
        empty = {ref for ref in refs if pointers[ref] is None and not has_decoder_rows(table, ref)}

        if args.dry_run:
            for ref in refs:
                if ref in empty:
                    print(f"  {ref}: {NO_TARGET_REASON}")
                elif pointers[ref] is None:
                    print(f"  {ref}: no pointer: would snapshot")
                else:
                    check_manifest(table, ref, pointers[ref])   # read-only; a VSS pointer is refused here too
                    print(f"  {ref}: pointer {pointers[ref]}: rollback target, no snapshot")
            print("--dry-run: nothing written")
            return 0

        if gdm_main is None:
            from generate_decoder_manifest import main as gdm_main
        models = []
        with tempfile.TemporaryDirectory(prefix="pre-upgrade-snapshots-") as tmp_dir:
            for ref in refs:
                if ref in empty:
                    models.append({"ref": ref, "rollback_sync_id": None, "source": "none",
                                   "reason": NO_TARGET_REASON})
                elif pointers[ref] is not None:
                    # A pointer already on a VSS build (re-run after step 4.9) is no pre-upgrade target.
                    check_manifest(table, ref, pointers[ref])
                    models.append({"ref": ref, "rollback_sync_id": pointers[ref], "source": "pointer"})
                else:
                    sync_id = snapshot(table, ref, args, tmp_dir, gdm_main)
                    models.append({"ref": ref, "rollback_sync_id": sync_id, "source": "snapshot"})
    except SnapshotFailed as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001  fail closed
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    record = {
        "stage": args.stage,
        "region": args.region,
        "written_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "models": models,
    }
    payload = (json.dumps(record, indent=2) + "\n").encode()
    try:
        with open(args.out, "xb") as fh:   # x: never overwrite, even if created since the first check
            fh.write(payload)
    except FileExistsError:
        print(f"ERROR: {args.out} appeared during the run; refusing to overwrite it", file=sys.stderr)
        return 2
    print(f"Wrote {args.out} sha256={hashlib.sha256(payload).hexdigest()}")
    for m in models:
        if m["rollback_sync_id"] is None:
            print(f"  {m['ref']}: no rollback target ({m['reason']})")
            continue
        prof = f"--profile {args.profile} " if args.profile else ""
        print(f"  generate_decoder_manifest.py {prof}--stage {args.stage} --region {args.region} "
              f"--manifest {m['ref']} --rollback {m['rollback_sync_id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
