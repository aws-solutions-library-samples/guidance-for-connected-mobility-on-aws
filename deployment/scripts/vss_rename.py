# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""VSS 6.1 signal-name alignment tool.

Modes (one per run):
  --check             Read-only. Scans the signal catalog, decoder-manifest, model-manifest and vehicles tables
                      and reports spec D4's decoder-row check and D8's precondition: every in-scope base
                      partition's signalId -> fullyQualifiedName equals the catalog's signal_id -> vss_path, every
                      snapshot holds all old or all new names for the IDs that change, the catalog is not half
                      renamed. Also reports the decoder-manifest table's resource policy.
                      IAM: dynamodb:Scan on cms-<s>-signal-catalog, cms-<s>-decoder-manifest,
                      cms-<s>-model-manifest and cms-<s>-storage-vehicles; dynamodb:DescribeTable and
                      dynamodb:GetResourcePolicy on cms-<s>-decoder-manifest. Nothing else.
  --apply             D7 step 3: bring each catalog row to signal_catalog_seed.json for D10_ATTRS (path, D10's
                      merges, IDs, units, ranges, emit field; one UpdateItem per row, each changed attribute
                      conditional on its before-value), PutItem the seed rows the table lacks (default OBD block,
                      D9; attribute_not_exists(signal_name)), then replace each in-scope decoder
                      partition's renamed SIGNAL_DECODER# items (plan_decoder) in TransactWriteItems of at
                      most 100 actions, each batch whole target groups so the partition is consistent after
                      it; batches run in order, the transcript records each one's status, a failed batch
                      stops the run (exit 1):
                      old-FQN items deleted on condition they are as scanned, one item per new FQN put on
                      attribute_not_exists(sk) with signalId = the canonical ID (D10: a retired item merged
                      into its canonical's decoder, dropped when the partition has no item of the canonical,
                      or its decoder taken per cleanup-6.1.json decoder_from); refused (exit 2) where two
                      items would share a key or an ID two FQNs.
                      D11: each partition's CAN items whose canonical ID has a conversion
                      (conversions-6.1.json) and whose scaling is the DBC's are written with the converted
                      factor/offset (only those two change; an item not renamed is Put over itself on condition
                      it is as scanned); items already converted are left as they are; refused (exit 2) where a
                      partition would not end fully converted (generate_decoder_manifest.vss_units_marker).
                      Other attributes that differ from the seed are listed, never written.
                      Dry run by default; pass --yes to execute writes.
                      Requires an AVAILABLE on-demand backup of cms-<s>-decoder-manifest before any write, and
                      writes a before-image transcript, created exclusively with mode 0600 (an existing file at
                      the path is refused), default /tmp/vss-rename-apply-<stage>-<ISO>.json. Its sha256 covers
                      catalog_before, decoder_before, decoder_after, stage, region and backup_arn; record it
                      (decisions.md): --undo --yes requires it as --expect-sha256.
                      IAM: dynamodb:Scan on cms-<s>-signal-catalog, cms-<s>-decoder-manifest,
                      cms-<s>-model-manifest and cms-<s>-storage-vehicles;
                      dynamodb:GetResourcePolicy + DescribeTable on cms-<s>-decoder-manifest;
                      dynamodb:CreateBackup + DescribeBackup on cms-<s>-decoder-manifest;
                      dynamodb:UpdateItem + PutItem on cms-<s>-signal-catalog;
                      dynamodb:TransactWriteItems + PutItem + DeleteItem on cms-<s>-decoder-manifest (a
                      transaction's Put and Delete actions are authorized as PutItem and DeleteItem on the
                      table: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis-iam.html);
                      sts:GetCallerIdentity.
  --undo <path>       Reverse --apply from its before-image: each changed catalog attribute back to its
                      before-value where it still holds what --apply wrote, created rows deleted while unchanged,
                      decoder items --apply wrote deleted while exactly as written and every item it deleted put
                      back from the transcript's full image (decoder_before / decoder_after). Any write it skips
                      (a conditional check that failed, a cancelled or unsent decoder batch) is reported and
                      makes the run exit 1 after it finishes.
                      Refuses (exit 2, before any write client or call): a changed SHA-256; a transcript whose
                      stage or region differs from --stage/--region, or whose account (principal, backup_arn)
                      differs from sts:GetCallerIdentity's; a catalog attribute outside D10_ATTRS; a decoder
                      entry whose sk is not SIGNAL_DECODER# or whose partition the transcript's plan does not
                      name. With --yes, --expect-sha256 <hex> (the digest recorded at --apply) is required and
                      must equal the recomputed one. The dry run prints the transcript's stage, region, account.
                      IAM: dynamodb:Scan on cms-<s>-signal-catalog (pre-D10 transcripts only);
                      dynamodb:UpdateItem + DeleteItem on cms-<s>-signal-catalog;
                      dynamodb:TransactWriteItems + PutItem + DeleteItem on cms-<s>-decoder-manifest (same AWS
                      doc as --apply); sts:GetCallerIdentity.
  --block-api-writes  (planned, Group 3B) Put a resource policy on cms-<s>-decoder-manifest denying the
                      data-processing API role's writes (D7 "Guards on the bans").
  --unblock-api-writes
                      (planned, Group 3B) Remove that policy.
  --rewrite-stores    (planned, Group 3E, T3.3) One-time rewrite of stored names, IDs and units: lake tables,
                      LKS items, the telemetry table.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment spec D7 step 1,
D8 "Precondition", task T3.1.
"""
from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import json
import os
import re
import sys
import time
from decimal import Decimal

import boto3
import botocore.exceptions
from boto3.dynamodb.types import Binary, TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

# ---------------------------------------------------------------------------
# sys.path: ensure deployment/scripts/ is importable (for _lib + readonly_guard)
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from _lib import vss_paths as _vss_paths  # noqa: E402
from _lib import vss_precondition as _vss_precondition_mod  # noqa: E402

import readonly_guard  # noqa: E402  pylint: disable=wrong-import-position

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_BY_ID_PATH = os.path.normpath(
    os.path.join(_SCRIPTS_DIR, "..", "config", "vss", "renames-by-id-6.1.json")
)
_MAX_FINDINGS = 50

# Sid used by --block-api-writes; matched literally by --unblock-api-writes.
_BLOCK_SID = "VssRenameBlockDataProcessingApiWrites"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _convert_decimals(obj):
    """Recursively replace Decimal with int (exact) or float (fractional)."""
    if isinstance(obj, Decimal):
        return int(obj) if obj == int(obj) else float(obj)
    if isinstance(obj, dict):
        return {k: _convert_decimals(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_convert_decimals(x) for x in obj]
    if isinstance(obj, set):
        return {_convert_decimals(x) for x in obj}
    return obj


def _scan_all(ddb, table_name: str, **extra) -> list[dict]:
    """Paginated DynamoDB Scan; deserialise items and strip Decimals."""
    td = TypeDeserializer()
    raw: list[dict] = []
    kw: dict = dict(extra)
    while True:
        resp = ddb.scan(TableName=table_name, **kw)
        raw.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kw["ExclusiveStartKey"] = lek
    return [
        _convert_decimals({k: td.deserialize(v) for k, v in item.items()})
        for item in raw
    ]


def _get_policy_summary(ddb, stage: str) -> str:
    """Describe the decoder-manifest ARN then fetch its resource policy.

    Returns a formatted summary string; ``"none"`` if no policy exists.
    ``ClientError`` codes other than ``PolicyNotFoundException`` re-raise.
    """
    table_name = f"cms-{stage}-decoder-manifest"
    resp = ddb.describe_table(TableName=table_name)
    arn: str = resp["Table"]["TableArn"]
    try:
        pol_resp = ddb.get_resource_policy(ResourceArn=arn)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "PolicyNotFoundException":
            return "none"
        raise
    policy = json.loads(pol_resp["Policy"])
    stmts = policy.get("Statement", [])
    if not stmts:
        return "none"
    lines = [
        f"  {s.get('Effect', '?')} "
        f"principal={s.get('Principal', '?')!r} "
        f"action={s.get('Action', '?')!r}"
        for s in stmts
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Public read layer (testable independently)
# ---------------------------------------------------------------------------

def read_inputs(clients: dict, stage: str) -> dict:
    """Scan the four DynamoDB tables and read the decoder-manifest policy.

    Parameters
    ----------
    clients
        Dict containing key ``"dynamodb"`` → a boto3-compatible DynamoDB client.
    stage
        Deployment stage (e.g. ``"staging"``).

    Returns
    -------
    dict
        Keys: ``decoder_items``, ``model_rows``, ``vehicle_rows``,
        ``catalog_rows`` (each ``list[dict]``), ``policy_summary`` (``str``).
    """
    ddb = clients["dynamodb"]
    return {
        "decoder_items": _scan_all(ddb, f"cms-{stage}-decoder-manifest"),
        "model_rows": _scan_all(ddb, f"cms-{stage}-model-manifest"),
        "vehicle_rows": _scan_all(
            ddb,
            f"cms-{stage}-storage-vehicles",
            ProjectionExpression="#v, decoderManifestRef",
            ExpressionAttributeNames={"#v": "vehicleId"},
        ),
        "catalog_rows": _scan_all(ddb, f"cms-{stage}-signal-catalog"),
        "policy_summary": _get_policy_summary(ddb, stage),
    }


# ---------------------------------------------------------------------------
# Output formatting
# ---------------------------------------------------------------------------

def _print_check_output(report, policy_summary: str) -> None:
    """Print the --check summary (without the final PASS/FAIL line)."""
    print(f"catalog state: {report.state}")
    if report.counts:
        for k, v in sorted(report.counts.items()):
            print(f"  {k}: {v}")
    scope = report.scope
    print(f"bases in scope:     {len(scope.bases_in_scope)} {sorted(scope.bases_in_scope)}")
    print(f"bases out of scope: {len(scope.bases_out_of_scope)} {sorted(scope.bases_out_of_scope)}")
    print(f"named but missing:  {len(scope.named_missing)} {sorted(scope.named_missing)}")
    print(f"snapshots:          {len(scope.snapshots)}")
    print("decoder-manifest table policy:")
    print(f"  {policy_summary}")
    findings = report.findings
    n = len(findings)
    for f in findings[:_MAX_FINDINGS]:
        print(str(f))
    if n > _MAX_FINDINGS:
        print(f"... and {n - _MAX_FINDINGS} more")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(argv=None, session=None, **_apply_kwargs) -> int:
    """Parse *argv* and run the requested mode; returns an int exit code."""
    parser = argparse.ArgumentParser(
        prog="vss_rename.py",
        description="VSS 6.1 signal-name alignment tool",
    )
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--check", action="store_true",
        help="scan four DynamoDB tables and report the D8 precondition",
    )
    mode_group.add_argument(
        "--apply", action="store_true",
        help="apply VSS 6.1 renames (planned, Group 3B)",
    )
    mode_group.add_argument(
        "--undo", metavar="BACKUP_PATH",
        help="roll back a previous --apply (planned, Group 3B)",
    )
    mode_group.add_argument(
        "--block-api-writes", dest="block_api_writes", action="store_true",
        help="block FleetWise write-API calls (planned, Group 3B)",
    )
    mode_group.add_argument(
        "--unblock-api-writes", dest="unblock_api_writes", action="store_true",
        help="unblock FleetWise write-API calls (planned, Group 3B)",
    )
    mode_group.add_argument(
        "--rewrite-stores", dest="rewrite_stores", action="store_true",
        help="rewrite signal names in Flink/S3 (planned, Group 3B)",
    )
    parser.add_argument("--stage", metavar="STAGE",
                        help="deployment stage (required for --check/--apply)")
    parser.add_argument("--region", metavar="REGION",
                        help="AWS region (required for --check/--apply)")
    parser.add_argument("--profile", metavar="PROFILE",
                        help="AWS CLI named profile (optional)")
    parser.add_argument("--json", dest="json_out", metavar="OUTPATH",
                        help="write JSON output to this path")
    parser.add_argument("--yes", action="store_true",
                        help="execute writes (--apply/--block/--unblock default is dry run)")
    parser.add_argument("--transcript", metavar="PATH",
                        help="path for --apply before-image, created exclusively "
                             "(default /tmp/vss-rename-apply-<stage>-<ISO>.json)")
    parser.add_argument("--expect-sha256", dest="expect_sha256", metavar="HEX",
                        help="--undo --yes: the transcript sha256 recorded at --apply (required with --yes)")
    parser.add_argument("--audit", metavar="PATH",
                        help="audit JSON path for --block/--unblock (default auto-generated)")

    args = parser.parse_args(argv)

    # ------------------------------------------------------------------ #
    # Unbuilt modes – exit 2 before creating any client                   #
    # ------------------------------------------------------------------ #
    if args.rewrite_stores:
        print("not built yet (VSS 6.1 Group 3E)", file=sys.stderr)
        return 2

    # ------------------------------------------------------------------ #
    # --block-api-writes                                                   #
    # ------------------------------------------------------------------ #
    if args.block_api_writes:
        if not args.stage:
            print("error: --block-api-writes requires --stage", file=sys.stderr)
            return 2
        if not args.region:
            print("error: --block-api-writes requires --region", file=sys.stderr)
            return 2
        return _block_api_writes_mode(args, session=session)

    # ------------------------------------------------------------------ #
    # --unblock-api-writes                                                 #
    # ------------------------------------------------------------------ #
    if args.unblock_api_writes:
        if not args.stage:
            print("error: --unblock-api-writes requires --stage", file=sys.stderr)
            return 2
        if not args.region:
            print("error: --unblock-api-writes requires --region", file=sys.stderr)
            return 2
        return _unblock_api_writes_mode(args, session=session)

    # ------------------------------------------------------------------ #
    # --undo                                                               #
    # ------------------------------------------------------------------ #
    if args.undo is not None:
        if not args.stage:
            print("error: --undo requires --stage", file=sys.stderr)
            return 2
        if not args.region:
            print("error: --undo requires --region", file=sys.stderr)
            return 2
        return _undo_mode(args, session=session)

    # ------------------------------------------------------------------ #
    # --apply                                                              #
    # ------------------------------------------------------------------ #
    if args.apply:
        if not args.stage:
            print("error: --apply requires --stage", file=sys.stderr)
            return 2
        if not args.region:
            print("error: --apply requires --region", file=sys.stderr)
            return 2
        return _apply_mode(args, session=session, **_apply_kwargs)

    # ------------------------------------------------------------------ #
    # --check                                                              #
    # ------------------------------------------------------------------ #
    if not args.stage:
        parser.error("--check requires --stage")
    if not args.region:
        parser.error("--check requires --region")

    try:
        # Install the read-only guard BEFORE any boto3 session or client exists
        readonly_guard.install_process_guard()
        if session is None:
            session = boto3.Session(
                region_name=args.region,
                profile_name=args.profile or None,
            )
        ddb = session.client("dynamodb")
        inputs = read_inputs({"dynamodb": ddb}, args.stage)
        by_id = _vss_paths.load_renames_by_id(_BY_ID_PATH)
        report = _vss_precondition_mod.run_all(
            inputs["decoder_items"],
            inputs["model_rows"],
            inputs["vehicle_rows"],
            inputs["catalog_rows"],
            by_id,
        )
    except Exception as exc:  # noqa: BLE001  fail closed: 2, never 0 or 1, on any error
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if args.json_out:
        try:
            _write_json(args.json_out, report, inputs["policy_summary"])
        except OSError as exc:
            print(f"error: cannot write --json: {exc}", file=sys.stderr)
            return 2

    _print_check_output(report, inputs["policy_summary"])
    print("PASS" if report.ok else "FAIL")
    return 0 if report.ok else 1


def _write_json(out_path: str, report, policy_summary: str) -> None:
    """Write the --check result as JSON (before PASS/FAIL is printed, so a write error can't follow a PASS)."""
    with open(out_path, "w") as fh:
        json.dump(
            {
                "ok": report.ok,
                "state": report.state,
                "counts": report.counts,
                "bases_in_scope": sorted(report.scope.bases_in_scope),
                "bases_out_of_scope": sorted(report.scope.bases_out_of_scope),
                "named_missing": sorted(report.scope.named_missing),
                "snapshots": len(report.scope.snapshots),
                "policy": policy_summary,
                "findings": [str(f) for f in report.findings],
            },
            fh,
        )



# ---------------------------------------------------------------------------
# --apply helpers
# ---------------------------------------------------------------------------

def _create_backup_and_wait(
    ddb,
    table_name: str,
    backup_name: str,
    *,
    timeout: int = 300,
    sleep_interval: int = 5,
) -> str | None:
    """Create an on-demand DynamoDB backup and poll until AVAILABLE.

    Returns the BackupArn on success, or ``None`` if the timeout expires.
    Raises on any ClientError.

    Mutation proof: deleting the AVAILABLE poll and returning immediately after
    CreateBackup (before the status is confirmed) causes
    ``test_apply_backup_timeout_exits_2`` to fail — the backup stays CREATING
    but the function returns an ARN, so --apply proceeds past the backup gate.
    """
    resp = ddb.create_backup(TableName=table_name, BackupName=backup_name)
    backup_arn = resp["BackupDetails"]["BackupArn"]
    status = resp["BackupDetails"].get("BackupStatus", "CREATING")
    if status == "AVAILABLE":
        return backup_arn

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(sleep_interval)
        poll = ddb.describe_backup(BackupArn=backup_arn)
        status = poll["BackupDescription"]["BackupDetails"]["BackupStatus"]
        if status == "AVAILABLE":
            return backup_arn
        if status not in ("CREATING",):
            raise RuntimeError(f"backup reached unexpected status {status!r}")
    return None


# ---------------------------------------------------------------------------
# Catalog plan: bring each live row to signal_catalog_seed.json for D10/D9's attributes
# ---------------------------------------------------------------------------

_SEED_PATH = os.path.join(_SCRIPTS_DIR, "signal_catalog_seed.json")

#: The catalog attributes D7 step 3 writes (spec D10 merges, units, ranges, new IDs, emit field; D2 paths).
#: Any other attribute where a live row differs from the seed is reported, never written.
D10_ATTRS = (
    "vss_path",
    "signal_id",
    "alias_of_signal_id",
    "data_type",
    "unit",
    "min_value",
    "max_value",
    "emit_json_field",
    "alternate_json_fields",
)

_ABSENT = object()


def _seed_module():
    """Import seed_signal_catalog without its import-time boto3 session (it opens one unless --dry-run is in argv)."""
    if "seed_signal_catalog" not in sys.modules:
        saved = sys.argv
        sys.argv = [*saved, "--dry-run"]
        try:
            import seed_signal_catalog  # noqa: F401, PLC0415
        finally:
            sys.argv = saved
    return sys.modules["seed_signal_catalog"]


def _load_seed_items(path: str = _SEED_PATH) -> list[dict]:
    """The seed's rows as the table holds them (``seed_signal_catalog.snapshot_item``: Number fields are Decimal).

    Raises ValueError when the seed fails seed_signal_catalog's D10 check (retired ID, unit, emit field), so
    --apply never writes a catalog the clean-deploy writer would refuse.
    """
    ssc = _seed_module()
    with open(path) as fh:
        rows = json.load(fh)
    problems = ssc.check_seed_rows(rows, *ssc._load_check_inputs())
    if problems:
        raise ValueError(
            f"seed {path} fails the D10 catalog check ({len(problems)}): " + "; ".join(problems[:10])
        )
    return [ssc.snapshot_item(r) for r in rows]


def _seed_sha256(path: str = _SEED_PATH) -> str | None:
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None


def _scan_raw(ddb, table_name: str) -> list[dict]:
    """Paginated Scan returning items in wire format (exact Number strings, for before-images)."""
    raw: list[dict] = []
    kw: dict = {}
    while True:
        resp = ddb.scan(TableName=table_name, **kw)
        raw.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return raw
        kw["ExclusiveStartKey"] = lek


def _id_str(value) -> str | None:
    if value is None:
        return None
    try:
        return str(int(value))
    except (ValueError, TypeError):
        return None


def plan_catalog(raw_rows: list[dict], seed_items: list[dict], by_id: dict) -> dict:
    """Per-row catalog writes for D7 step 3. Pure.

    raw_rows: the live catalog in wire format. seed_items: ``_load_seed_items()`` output ([] = no seed target:
    renames only). by_id: renames-by-id-6.1.json.

    Returns a dict:
    - ``updates``: one entry per live row with at least one changed attribute: ``signal_group``,
      ``signal_name``, ``signal_id`` (live, str or None), ``old_path``, ``new_path``, and ``attrs``:
      ``{attr: {"before": wire, "after": wire}}`` where a missing ``before``/``after`` means the attribute is
      absent before/after. A live row in the seed takes the seed's value for each D10_ATTRS attribute; a live
      row not in the seed gets only the rename of its signal ID's path (by_id), as before D10.
    - ``creates``: seed rows with no live row: ``signal_group``, ``signal_name``, ``signal_id``, ``source``,
      ``item`` (wire).
    - ``unwritten``: live rows that differ from the seed in an attribute outside D10_ATTRS (operator edits,
      kept): one string per row and attribute.
    - ``conflicts``: rows where the seed's path disagrees with by_id's rename of the row's live ID.
    - ``findings``: live rows outside the seed whose ``signal_id`` is retired (by_id ``retired_to``): D10 says no
      row reuses a retired ID; such a row keeps it and is reported (review g3d2 S4).
    """
    td, ts = TypeDeserializer(), TypeSerializer()
    seed_by_key = {(s["signal_group"], s["signal_name"]): s for s in seed_items}
    live_keys: set = set()
    updates: list[dict] = []
    unwritten: list[str] = []
    conflicts: list[str] = []
    findings: list[str] = []

    for raw in raw_rows:
        group = raw.get("signal_group", {}).get("S", "")
        name = raw.get("signal_name", {}).get("S", "")
        key = (group, name)
        live_keys.add(key)
        live = {k: td.deserialize(v) for k, v in raw.items()}
        sid = _id_str(live.get("signal_id"))
        rename = by_id.get(sid) if sid is not None else None
        if rename is not None and rename.get("old") == rename.get("new"):
            rename = None
        old_path = live.get("vss_path")
        seed = seed_by_key.get(key)
        attrs: dict = {}

        if seed is None:
            retired_to = (by_id.get(sid) or {}).get("retired_to") if sid is not None else None
            if retired_to is not None:
                findings.append(
                    f"catalog: {group}/{name} signal_id={sid}: a row outside the seed on retired ID {sid} "
                    f"(retired to {retired_to}); kept"
                )
            if rename is None:
                continue
            # Pre-D10 behaviour: the condition is by_id's old path, whatever the row holds.
            attrs["vss_path"] = {"before": {"S": rename["old"]}, "after": {"S": rename["new"]}}
            old_path = rename["old"]
        else:
            if (rename is not None and old_path == rename["old"]
                    and seed.get("vss_path") != rename["new"]):
                conflicts.append(
                    f"catalog: {group}/{name} signal_id={sid}: renames map {rename['old']!r} -> "
                    f"{rename['new']!r} but the seed has vss_path={seed.get('vss_path')!r}"
                )
            for attr in D10_ATTRS:
                before = live.get(attr, _ABSENT)
                after = seed.get(attr, _ABSENT)
                if before == after:
                    continue
                change: dict = {}
                if before is not _ABSENT:
                    change["before"] = raw[attr]
                if after is not _ABSENT:
                    change["after"] = ts.serialize(after)
                attrs[attr] = change
            for attr in sorted((set(live) | set(seed)) - set(D10_ATTRS)):
                lv, sv = live.get(attr, _ABSENT), seed.get(attr, _ABSENT)
                if lv != sv:
                    unwritten.append(
                        f"catalog: {group}/{name}: {attr} differs from the seed "
                        f"(live {'absent' if lv is _ABSENT else repr(lv)}, seed "
                        f"{'absent' if sv is _ABSENT else repr(sv)}); not written"
                    )
        if not attrs:
            continue
        new_path_wire = attrs.get("vss_path", {}).get("after")
        updates.append(
            {
                "signal_id": sid,
                "old_path": old_path,
                "new_path": new_path_wire["S"] if new_path_wire else old_path,
                "signal_group": group,
                "signal_name": name,
                "attrs": attrs,
            }
        )

    creates = [
        {
            "signal_group": k[0],
            "signal_name": k[1],
            "signal_id": _id_str(s.get("signal_id")),
            "source": s.get("source"),
            "item": {a: ts.serialize(v) for a, v in s.items()},
        }
        for k, s in sorted(seed_by_key.items())
        if k not in live_keys
    ]
    return {"updates": updates, "creates": creates, "unwritten": unwritten, "conflicts": conflicts,
            "findings": findings}


def update_args(attrs: dict, *, undo: bool = False) -> dict:
    """UpdateItem expression kwargs for one row's ``attrs`` (plan_catalog's format).

    Apply (undo=False): SET each attribute to ``after`` (REMOVE where absent after), on condition each changed
    attribute still holds ``before`` (``attribute_not_exists`` where absent before). Undo: the mirror (SET to
    ``before``, condition = ``after``). vss_path keeps the pre-D10 tokens (apply ``SET vss_path = :new`` /
    ``vss_path = :old``; undo ``SET vss_path = :old`` / ``vss_path = :new``).
    """
    to_key, from_key = ("before", "after") if undo else ("after", "before")
    sets: list[str] = []
    removes: list[str] = []
    conds: list[str] = []
    names: dict = {}
    values: dict = {}
    for attr in sorted(attrs, key=lambda a: (a != "vss_path", a)):
        change = attrs[attr]
        if attr == "vss_path":
            ref = "vss_path"
            set_tok, cond_tok = (":old", ":new") if undo else (":new", ":old")
        else:
            ref = f"#{attr}"
            names[ref] = attr
            set_tok, cond_tok = f":to_{attr}", f":from_{attr}"
        if to_key in change:
            sets.append(f"{ref} = {set_tok}")
            values[set_tok] = change[to_key]
        else:
            removes.append(ref)
        if from_key in change:
            conds.append(f"{ref} = {cond_tok}")
            values[cond_tok] = change[from_key]
        else:
            conds.append(f"attribute_not_exists({ref})")
    expr = " ".join(
        part for part in (
            ("SET " + ", ".join(sets)) if sets else "",
            ("REMOVE " + ", ".join(removes)) if removes else "",
        ) if part
    )
    kwargs: dict = {"UpdateExpression": expr, "ConditionExpression": " AND ".join(conds)}
    if names:
        kwargs["ExpressionAttributeNames"] = names
    if values:
        kwargs["ExpressionAttributeValues"] = values
    return kwargs


def _attr_counts(updates: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for u in updates:
        for attr in u["attrs"]:
            counts[attr] = counts.get(attr, 0) + 1
    return counts


def _describe_change(attr: str, change: dict) -> str:
    td = TypeDeserializer()

    def fmt(side):
        return "absent" if side not in change else repr(_convert_decimals(td.deserialize(change[side])))

    return f"{attr}: {fmt('before')} -> {fmt('after')}"


# ---------------------------------------------------------------------------
# Decoder plan: per partition, rename old-FQN items and merge D10's retired items into their canonical
# ---------------------------------------------------------------------------

_DECODER_PREFIX = "SIGNAL_DECODER#"
_CLEANUP_PATH = os.path.normpath(os.path.join(_SCRIPTS_DIR, "..", "config", "vss", "cleanup-6.1.json"))


def _load_decoder_from(path: str = _CLEANUP_PATH) -> dict[str, str]:
    """cleanup-6.1.json ``decoder_from``: canonical ID -> the retired ID whose decoding attributes it takes (D10)."""
    with open(path) as fh:
        data = json.load(fh).get("decoder_from") or {}
    return {str(k): str(v) for k, v in data.items()}


def _wire_to_json(wire):
    """A wire-format value with Binary (``B``/``BS``) as base64 text, so a transcript holds it exactly."""
    if isinstance(wire, dict) and len(wire) == 1:
        (t, v), = wire.items()
        if t == "B":
            return {"B": base64.b64encode(bytes(v)).decode()}
        if t == "BS":
            return {"BS": [base64.b64encode(bytes(x)).decode() for x in v]}
        if t == "M":
            return {"M": {k: _wire_to_json(x) for k, x in v.items()}}
        if t == "L":
            return {"L": [_wire_to_json(x) for x in v]}
    return wire


def _wire_from_json(wire):
    """Inverse of _wire_to_json."""
    if isinstance(wire, dict) and len(wire) == 1:
        (t, v), = wire.items()
        if t == "B":
            return {"B": base64.b64decode(v)}
        if t == "BS":
            return {"BS": [base64.b64decode(x) for x in v]}
        if t == "M":
            return {"M": {k: _wire_from_json(x) for k, x in v.items()}}
        if t == "L":
            return {"L": [_wire_from_json(x) for x in v]}
    return wire


def _jsonable(obj):
    """Deserialised item -> JSON-safe (Binary/bytes as base64 text, sets as sorted lists). Display only."""
    if isinstance(obj, Binary):
        obj = obj.value
    if isinstance(obj, (bytes, bytearray)):
        return base64.b64encode(bytes(obj)).decode()
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(x) for x in obj]
    if isinstance(obj, set):
        return sorted((_jsonable(x) for x in obj), key=str)
    return obj


def _item_from_json(item: dict) -> dict:
    return {k: _wire_from_json(v) for k, v in item.items()}


def _item_equals_condition(item: dict) -> dict:
    """Condition kwargs: the item exists and every attribute holds the value in ``item`` (wire, JSON form)."""
    names: dict = {}
    values: dict = {}
    clauses = ["attribute_exists(sk)"]
    for i, attr in enumerate(sorted(item)):
        names[f"#c{i}"] = attr
        values[f":c{i}"] = _wire_from_json(item[attr])
        clauses.append(f"#c{i} = :c{i}")
    return {
        "ConditionExpression": " AND ".join(clauses),
        "ExpressionAttributeNames": names,
        "ExpressionAttributeValues": values,
    }


def _wire_id(raw: dict) -> str | None:
    sid = raw.get("signalId")
    if not isinstance(sid, dict):
        return None
    return _id_str(sid.get("N", sid.get("S")))


# ---------------------------------------------------------------------------
# D11 units: CONVERT rows written with the converted factor/offset (task T3.5b (a); the rules of
# live-check/p258/convert_decoder_rows.py)
# ---------------------------------------------------------------------------

_CAN_DECODER = "CAN_SIGNAL_DECODER"


def _decoder_rows_mod():
    from _lib import decoder_rows  # noqa: PLC0415  (imports cantools/zstandard lazily)

    return decoder_rows


def _load_units() -> dict:
    """plan_decoder's ``units`` from the checked-in files: ``conversions`` ``{id: (a, b)}`` (conversions-6.1.json),
    ``retired`` ``{retired_id: canonical_id}`` (retired-ids-6.1.json), ``dbc_scaling`` ``{(frame, start_bit,
    length): (factor, offset)}`` (cms-fleet.dbc). The same inputs as generate_decoder_manifest.vss_units_marker."""
    dr = _decoder_rows_mod()
    return {"conversions": dr.load_conversions(), "retired": dr.load_retired(),
            "dbc_scaling": dr.dbc_scaling_by_location()}


def _close(x, y, tol: float) -> bool:
    import math  # noqa: PLC0415

    return math.isclose(float(x), float(y), rel_tol=tol, abs_tol=1e-12)


def _d11_state(raw: dict, units: dict | None) -> tuple:
    """``(state, payload, conv)`` of a decoder item (wire) under D11, judged by its ``signalId``'s canonical ID.

    state: None (not a CAN item, or its canonical ID has no conversion); else, as
    generate_decoder_manifest.vss_units_marker classifies it (rel tol 1e-9): ``converted``; ``dbc`` (the DBC's
    scaling at its messageId/startBit/length: the marker's DBC units, the one state that is converted);
    ``unconverted`` (bits the DBC lacks: DBC units to the marker); ``unknown`` (neither, or no readable
    payload)."""
    if units is None:
        return None, None, None
    dtype = raw.get("signalDecoderType")
    if (dtype.get("S") if isinstance(dtype, dict) else _CAN_DECODER) != _CAN_DECODER:
        return None, None, None
    sid = _wire_id(raw)
    try:
        sid_int = int(sid)
    except (TypeError, ValueError):
        return None, None, None
    conv = units["conversions"].get(units["retired"].get(sid_int, sid_int))
    if conv is None:
        return None, None, None
    wire = raw.get("signalDecoderPayload")
    value = wire.get("S", wire.get("B")) if isinstance(wire, dict) else None
    try:
        payload = _decoder_rows_mod()._decode({"signalDecoderPayload": value})
        loc = (int(payload["messageId"]), int(payload["startBit"]), int(payload["length"]))
        factor, offset = float(payload["factor"]), float(payload["offset"])
    except Exception:  # noqa: BLE001  (undecodable or missing fields: its units can't be told)
        return "unknown", None, conv
    dbc = units["dbc_scaling"].get(loc)
    if dbc is None:
        return "unconverted", payload, conv
    a, b = conv
    if _close(factor, dbc[0] * a, 1e-9) and _close(offset, dbc[1] * a + b, 1e-9):
        return "converted", payload, conv
    if _close(factor, dbc[0], 1e-9) and _close(offset, dbc[1], 1e-9):
        return "dbc", payload, conv
    return "unknown", payload, conv


def _d11_convert(raw: dict, units: dict) -> tuple:
    """``(item, note, problem)``: ``raw`` (wire) with its payload's factor/offset converted, for a ``dbc`` item.

    p258's rules: only factor/offset change; the live scaling is the DBC's (rel tol 1e-12). ``item`` None with
    ``problem`` set when the item is at DBC scaling to 1e-9 but not to 1e-12."""
    state, payload, conv = _d11_state(raw, units)
    if state != "dbc":
        raise ValueError(f"_d11_convert on a {state!r} item")
    dr = _decoder_rows_mod()
    dbc = units["dbc_scaling"][(int(payload["messageId"]), int(payload["startBit"]), int(payload["length"]))]
    if not (_close(payload["factor"], dbc[0], 1e-12) and _close(payload["offset"], dbc[1], 1e-12)):
        return None, None, (f"scaling {payload['factor']},{payload['offset']} is not the DBC's {dbc[0]},{dbc[1]} "
                            f"to 1e-12")
    factor, offset = dr.converted_scaling(float(payload["factor"]), float(payload["offset"]), *conv)
    new_payload = dict(payload, factor=factor, offset=offset)
    encoded = dr._encode(new_payload)
    wire = raw["signalDecoderPayload"]
    out = dict(raw)
    out["signalDecoderPayload"] = {"S": encoded} if "S" in wire else {"B": base64.b64decode(encoded)}
    note = f"factor/offset {payload['factor']},{payload['offset']} -> {factor},{offset}"
    return out, note, None


def plan_decoder(
    raw_items: list[dict],
    bases_in_scope: set,
    by_id: dict,
    decoder_from: dict,
    partition_name,
    *,
    units: dict | None = None,
) -> dict:
    """Per in-scope partition decoder writes for D7 step 3 with D10's merges. Pure.

    raw_items: the decoder-manifest table in wire format. by_id: renames-by-id-6.1.json (``retired_to`` gives
    retired -> canonical). decoder_from: canonical ID -> retired ID whose decoding attributes it takes.

    Every SIGNAL_DECODER# item whose FQN is an old path is deleted (on condition it is as scanned). Items landing
    on one new FQN (a retired ID's old path renames to its canonical's new path) give one written item, with
    ``signalId`` = the canonical ID and ``sk``/``fullyQualifiedName`` = the new path:
    - the canonical's own item's decoding attributes win; the retired items are merged away (deleted);
    - with retired items and no canonical item, they are all merged away (deleted) and nothing is written for the
      canonical: every merged group has both DBC signals and the decoder seed keeps the canonical's, so this is a
      model partition whose model the writers (``signal_set``, primary row's group) don't give the canonical;
    - for a canonical in ``decoder_from``, the named retired item's attributes win and the canonical's own item
      is deleted too (``decoder_from`` swap); with the canonical's item absent, that retired item is renumbered
      to the canonical the same way (the other retired items are merged away).
    An item already at the new FQN (a canonical whose path doesn't change) is kept when it wins, else replaced
    by one Put conditional on it being as scanned. New items are Put on ``attribute_not_exists(sk)``.

    D11 (``units``, from :func:`_load_units`; None skips this, as before T3.5b): every CAN item the partition
    ends with whose canonical ID has a conversion is judged as generate_decoder_manifest.vss_units_marker judges
    it (:func:`_d11_state`). One at the DBC's scaling is written with ``converted_scaling`` in its payload, only
    factor/offset changed: a group's written item, or (an item no group touches) a Put over itself conditional on
    it being as scanned (``deleted`` role ``converted``, ``target`` its own sk, ``written`` ``replaces``), so
    --undo puts the DBC payload back. One already converted is left as it is. A partition that would end with
    any such item not converted (DBC-less bits, unknown scaling, beside converted ones or not) is refused, as
    p258's convert_decoder_rows.py refused it. "Fully converted or nothing" holds for the plan: --apply sends a
    partition in several transactions (in-place conversions are one-operation groups), so a run stopped
    between batches leaves its units mixed in the table until --undo; publish refuses a mixed partition
    (vss_units_marker raises), so this fails closed (review p263 t35b c1 S1). In-place conversions also add
    their IDs to the "one ID on two FQNs" check, so a partition already holding a conversion ID on two FQNs is
    now refused where it was let through before T3.5b (D4; c1 S6).

    Returns ``{"partitions": {name: {...}}, "deleted": [...], "written": [...], "refusals": [...]}``.
    ``deleted`` entries: ``partition``, ``pk``, ``sk``, ``role`` (renamed | merged_away |
    decoder_from_source | decoder_from_replaced | converted; transcripts written before review g3d2 F3 may carry
    renumbered), ``target`` (the new-FQN sk its target group lands on: the
    deletes and the write on one new FQN are one group, never split across transactions), ``wire`` (the item
    as scanned, JSON form), ``item`` (deserialised; pre-merge transcripts carried only this).
    ``written``: ``partition``, ``pk``, ``sk`` (= its group's target),
    ``replaces`` (an item at that key is overwritten; it is in ``deleted``), ``wire``. ``refusals`` non-empty
    means nothing may be written: a partition would write two items on one key or one ID on two FQNs.
    ``findings``: partitions that decode a ``decoder_from`` canonical (243, 257) only from its own item, with no
    item of the named retired ID: the canonical's own decoder (the one decoder_from exists to avoid) is kept, and
    reported (review g3d2 S3).
    """
    td = TypeDeserializer()
    renames = {e["old"]: e["new"] for e in by_id.values() if e["old"] != e["new"]}
    id_by_old = {e["old"]: sid for sid, e in by_id.items() if e["old"] != e["new"]}
    retired = {sid: str(e["retired_to"]) for sid, e in by_id.items() if "retired_to" in e}

    by_pk: dict[str, dict[str, dict]] = {}
    for raw in raw_items:
        sk = raw.get("sk", {}).get("S", "")
        pk = raw.get("pk", {}).get("S", "")
        if not sk.startswith(_DECODER_PREFIX) or not pk:
            continue
        if partition_name(pk) not in bases_in_scope:
            continue
        by_pk.setdefault(pk, {})[sk] = raw

    partitions: dict[str, dict] = {}
    deleted: list[dict] = []
    written: list[dict] = []
    refusals: list[str] = []
    findings: list[str] = []

    def entry(part, pk, sk, role, raw, target):
        return {
            "partition": part, "pk": pk, "sk": sk, "role": role, "target": target,
            "wire": {k: _wire_to_json(v) for k, v in raw.items()},
            "item": _jsonable(_convert_decimals({k: td.deserialize(v) for k, v in raw.items()})),
        }

    for pk, items in sorted(by_pk.items()):
        part = partition_name(pk)
        summary = partitions.setdefault(
            part, {"renamed": [], "merged_away": [], "renumbered": [], "decoder_from": [], "converted": []}
        )
        by_wire_id: dict[str, list[str]] = {}
        for sk, raw in items.items():
            by_wire_id.setdefault(_wire_id(raw) or id_by_old.get(sk[len(_DECODER_PREFIX):]), []).append(sk)
        no_src: set[str] = set()  # decoder_from canonicals this partition decodes only from their own item
        for canon_id, src_id in sorted(decoder_from.items()):
            if canon_id in by_wire_id and src_id not in by_wire_id:
                no_src.add(str(canon_id))
                fqns = sorted(x[len(_DECODER_PREFIX):] for x in by_wire_id[canon_id])
                findings.append(
                    f"decoder: {pk}: decodes {canon_id} only from its own item {', '.join(map(repr, fqns))} "
                    f"(no {src_id} item, which decoder_from names): {canon_id}'s own decoder kept"
                )
        targets: dict[str, list[dict]] = {}
        for sk, raw in sorted(items.items()):
            fqn = sk[len(_DECODER_PREFIX):]
            if fqn not in renames:
                continue
            sid = _wire_id(raw) or id_by_old.get(fqn)
            targets.setdefault(_DECODER_PREFIX + renames[fqn], []).append(
                {"sk": sk, "fqn": fqn, "id": sid, "raw": raw, "moves": True}
            )

        pk_deleted: list[dict] = []
        pk_written: list[dict] = []
        pk_refusals: list[str] = []
        for new_sk, cands in sorted(targets.items()):
            new_fqn = new_sk[len(_DECODER_PREFIX):]
            existing = items.get(new_sk)
            if existing is not None:
                cands = cands + [{"sk": new_sk, "fqn": new_fqn, "id": _wire_id(existing), "raw": existing,
                                  "moves": False}]
            canon_ids = {retired.get(c["id"], c["id"]) for c in cands}
            ids_txt = ", ".join(f"{c['fqn']!r} (signalId {c['id']})" for c in cands)
            if len(canon_ids) != 1 or None in canon_ids:
                pk_refusals.append(
                    f"decoder: {pk}: {ids_txt} land on {new_fqn!r} with different canonical IDs "
                    f"{sorted(str(x) for x in canon_ids)}"
                )
                continue
            canon = canon_ids.pop()
            own = [c for c in cands if c["id"] == canon]
            ret = [c for c in cands if c["id"] != canon]
            if len(own) > 1:
                pk_refusals.append(f"decoder: {pk}: {ids_txt}: two items of ID {canon} land on {new_fqn!r}")
                continue
            winner = None
            swap = False
            src = decoder_from.get(canon)
            if src is not None:
                if retired.get(src) != canon:
                    pk_refusals.append(
                        f"decoder: {pk}: decoder_from names {src} for {canon}, but {src} is not retired to {canon}"
                    )
                    continue
                srcs = [c for c in ret if c["id"] == src]
                if len(srcs) > 1:
                    pk_refusals.append(f"decoder: {pk}: {ids_txt}: two items of ID {src} land on {new_fqn!r}")
                    continue
                if srcs:
                    winner, swap = srcs[0], True
            if winner is None and not own:
                # Retired items of C and no item of C (nor of decoder_from[C]): merged away, nothing written for C.
                # The model writers don't give this partition's model C (signal_set, primary row's group).
                for c in cands:
                    pk_deleted.append(entry(part, pk, c["sk"], "merged_away", c["raw"], new_sk))
                    summary["merged_away"].append(
                        f"{c['fqn']!r} (signalId {c['id']}, retired to {canon}): no item of {canon} in this "
                        f"partition; dropped"
                    )
                continue
            if winner is None:
                winner = own[0]

            new_item = dict(winner["raw"])
            new_item["sk"] = {"S": new_sk}
            new_item["fullyQualifiedName"] = {"S": new_fqn}
            id_type = "S" if "S" in (winner["raw"].get("signalId") or {}) else "N"
            new_item["signalId"] = {id_type: canon}
            if _d11_state(new_item, units)[0] == "dbc":
                converted_item, note, problem = _d11_convert(new_item, units)
                if problem:
                    pk_refusals.append(f"decoder: {pk}: {new_fqn!r} (signalId {canon}): {problem}")
                    continue
                new_item = converted_item
                summary["converted"].append(f"{new_fqn!r} (signalId {canon}): {note}")

            renumbered = winner["id"] != canon and not swap
            for c in cands:
                if c is winner:
                    role = ("decoder_from_source" if swap else "renumbered" if renumbered else "renamed")
                elif c["id"] == canon:
                    role = "decoder_from_replaced"
                else:
                    role = "merged_away"
                kept_in_place = not c["moves"] and c is winner and new_item == existing
                if not kept_in_place:
                    # a moving item is deleted; the item at new_sk (if not kept) is overwritten by the Put
                    pk_deleted.append(entry(part, pk, c["sk"], role, c["raw"], new_sk))
                if role == "merged_away":
                    summary["merged_away"].append(
                        f"{c['fqn']!r} (signalId {c['id']}, retired to {canon}): dropped, {canon}'s decoder "
                        f"kept at {new_fqn!r}"
                    )
            if existing is None or new_item != existing:
                pk_written.append({
                    "partition": part, "pk": pk, "sk": new_sk, "replaces": existing is not None,
                    "wire": {k: _wire_to_json(v) for k, v in new_item.items()},
                })

            if swap:
                replaced = [c["fqn"] for c in own]
                summary["decoder_from"].append(
                    f"{new_fqn!r} as {canon} takes {winner['id']}'s decoder from {winner['fqn']!r}"
                    + (f"; {canon}'s own item {replaced[0]!r} deleted" if replaced else "")
                )
            elif renumbered:
                summary["renumbered"].append(
                    f"{winner['fqn']!r} (signalId {winner['id']}) -> {new_fqn!r} as {canon}"
                )
            elif winner["moves"]:
                summary["renamed"].append(f"{winner['fqn']!r} -> {new_fqn!r}")

        # D11: items no group touches are converted in place (a Put over the item as scanned).
        touched = {d["sk"] for d in pk_deleted} | {w["sk"] for w in pk_written}
        for sk, raw in sorted(items.items()):
            if sk in touched or not sk.startswith(_DECODER_PREFIX) or _d11_state(raw, units)[0] != "dbc":
                continue
            converted_item, note, problem = _d11_convert(raw, units)
            label = f"{sk[len(_DECODER_PREFIX):]!r} (signalId {_wire_id(raw)})"
            if problem:
                pk_refusals.append(f"decoder: {pk}: {label}: {problem}")
                continue
            pk_deleted.append(entry(part, pk, sk, "converted", raw, sk))
            pk_written.append({
                "partition": part, "pk": pk, "sk": sk, "replaces": True,
                "wire": {k: _wire_to_json(v) for k, v in converted_item.items()},
            })
            summary["converted"].append(f"{label} in place: {note}")

        # One operation per key (a transaction can't touch one item twice) and one item per written ID.
        ops: dict[str, int] = {}
        for d in pk_deleted:
            ops[d["sk"]] = ops.get(d["sk"], 0) + 1
        for w in pk_written:
            ops[w["sk"]] = ops.get(w["sk"], 0) + (0 if w["replaces"] else 1)
        for key, n in sorted(ops.items()):
            if n > 1:
                pk_refusals.append(f"decoder: {pk}: {n} writes on one key {key!r}")
        gone = {d["sk"] for d in pk_deleted}
        final: dict[str, str | None] = {sk: _wire_id(raw) for sk, raw in items.items() if sk not in gone}
        for w in pk_written:
            final[w["sk"]] = _wire_id(w["wire"])
        written_ids = {_wire_id(w["wire"]) for w in pk_written}
        by_final_id: dict[str, list[str]] = {}
        for sk, sid in final.items():
            if sid in written_ids:
                by_final_id.setdefault(sid, []).append(sk[len(_DECODER_PREFIX):])
        for sid, fqns in sorted(by_final_id.items()):
            if len(fqns) > 1:
                pk_refusals.append(f"decoder: {pk}: ID {sid} would be on {len(fqns)} FQNs {sorted(fqns)}")

        # D11: the partition ends fully converted (as vss_units_marker classifies it) or is refused.
        if units is not None:
            end_items = [raw for sk, raw in items.items() if sk not in gone]
            end_items += [_item_from_json(w["wire"]) for w in pk_written]
            by_state: dict[str, list[str]] = {}
            for raw in end_items:
                state = _d11_state(raw, units)[0]
                if state is not None:
                    by_state.setdefault(state, []).append(str(_wire_id(raw)))
            not_converted = {s: sorted(v, key=lambda x: (len(x), x)) for s, v in by_state.items()
                             if s != "converted"}
            if not_converted:
                # Name the cause (review p263 t35b c1 S2): ``unconverted`` items sit at bits the DBC lacks, so
                # the remedy is the DBC or the partition's decoder_from source, not this tool.
                parts = []
                for s, v in sorted(not_converted.items()):
                    parts.append(f"{s} {v}" + (" at bits the DBC lacks" if s == "unconverted" else ""))
                msg = (
                    f"decoder: {pk}: would end {'mixed' if by_state.get('converted') else 'not converted'} "
                    f"(D11): converted {len(by_state.get('converted', []))}, not converted " + ", ".join(parts)
                )
                missing = sorted(no_src & set(not_converted.get("unconverted", [])), key=lambda x: (len(x), x))
                if missing:
                    msg += (
                        f"; the partition has no decoder_from source item for {', '.join(missing)} (finding "
                        f"above), so their own items stay: add the source item, or the DBC signal at these bits "
                        f"(T3.11)"
                    )
                pk_refusals.append(msg)

        refusals.extend(pk_refusals)
        deleted.extend(pk_deleted)
        written.extend(pk_written)

    partitions = {
        k: v for k, v in partitions.items()
        if any(v.values()) or any(d["partition"] == k for d in deleted)
    }
    return {"partitions": partitions, "deleted": deleted, "written": written, "refusals": refusals,
            "findings": findings}


#: Transcript fields bound into the sha256 since security review g3d2 (W): the transcript records
#: ``"sha256_version": 2`` and its digest covers these too. Older transcripts (no sha256_version) hash without
#: them, and --undo refuses those unless the fields match the CLI.
_SHA256_BOUND_FIELDS = ("stage", "region", "backup_arn")
_SHA256_VERSION = 2


def _transcript_sha256(catalog_before: list, decoder_before: list, decoder_after: list | None,
                       binding: dict | None = None) -> str:
    """sha256 of the before-image. ``decoder_after`` (what --apply wrote, since D10's merges) joins the payload
    when the transcript has it; pre-merge transcripts hash as before. ``binding`` (``stage``, ``region``,
    ``backup_arn``; sha256_version 2 transcripts) joins it when given."""
    payload: dict = {"catalog_before": catalog_before, "decoder_before": decoder_before}
    if decoder_after is not None:
        payload["decoder_after"] = decoder_after
    if binding is not None:
        for k in _SHA256_BOUND_FIELDS:
            payload[k] = binding.get(k)
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _transcript_digest(transcript: dict) -> str:
    """The digest --undo recomputes for *transcript*, by its sha256_version."""
    binding = transcript if transcript.get("sha256_version") == _SHA256_VERSION else None
    return _transcript_sha256(transcript.get("catalog_before", []), transcript.get("decoder_before", []),
                              transcript.get("decoder_after"), binding)


#: TransactWriteItems takes 1 to 100 actions per call: "TransactItems ... Array Members: Minimum number of 1
#: item. Maximum number of 100 items." (DynamoDB API Reference, TransactWriteItems, Request Parameters,
#: https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_TransactWriteItems.html, read 2026-12-10).
#: The 4 MB aggregate request size is far above a batch of decoder items (each well under 4 KB).
_TRANSACT_MAX_ITEMS = 100


def _pack_batches(groups: list[tuple], limit: int = _TRANSACT_MAX_ITEMS) -> list[list[tuple]]:
    """Pack ``(target, ops)`` groups, in order, into batches of at most ``limit`` operations, never splitting a
    group: each batch leaves its partition consistent (every target group whole, so no FQN with zero or two
    items and no ID on two FQNs). Raises ValueError for a group larger than ``limit``."""
    batches: list[list[tuple]] = []
    size = 0
    for target, ops in groups:
        if len(ops) > limit:
            raise ValueError(f"target group {target!r} has {len(ops)} operations, over the {limit} limit")
        if not batches or size + len(ops) > limit:
            batches.append([])
            size = 0
        batches[-1].append((target, ops))
        size += len(ops)
    return batches


def _apply_decoder_groups(dm_table: str, decoder_deleted: list[dict], decoder_written: list[dict]) -> dict:
    """--apply's TransactWriteItems operations, ``{partition: {target: [op, ...]}}``.

    Deletes of old-FQN (and merged-away / decoder_from-replaced) items on condition each is as scanned; Puts of
    new-FQN items on attribute_not_exists(sk), or over the item scanned at that key on condition it is
    unchanged (that item's delete entry gives no op of its own)."""
    groups: dict[str, dict] = {}
    replaced_keys = {(w["pk"], w["sk"]) for w in decoder_written if w["replaces"]}
    before_by_key = {(d["pk"], d["sk"]): d for d in decoder_deleted}
    for d in decoder_deleted:
        if (d["pk"], d["sk"]) in replaced_keys:
            continue
        groups.setdefault(d["partition"], {}).setdefault(d["target"], []).append({
            "Delete": {
                "TableName": dm_table,
                "Key": {"pk": {"S": d["pk"]}, "sk": {"S": d["sk"]}},
                **_item_equals_condition(d["wire"]),
            }
        })
    for w in decoder_written:
        put: dict = {"TableName": dm_table, "Item": _item_from_json(w["wire"])}
        if w["replaces"]:
            put.update(_item_equals_condition(before_by_key[(w["pk"], w["sk"])]["wire"]))
        else:
            put["ConditionExpression"] = "attribute_not_exists(sk)"
        groups.setdefault(w["partition"], {}).setdefault(w["sk"], []).append({"Put": put})
    return groups


def _undo_decoder_groups(dm_table: str, decoder_before: list[dict], decoder_after: list[dict]) -> dict:
    """--undo's mirrored operations, ``{partition: {target: [op, ...]}}``: every item --apply wrote deleted on
    condition it is exactly as written (or, where it overwrote an item, that item put back over it on the same
    condition); every other item --apply deleted put back exactly on condition its key is absent.

    Transcripts written before batching carry no ``target``: their partition is one group (one transaction, as
    --apply wrote it)."""
    legacy = any("target" not in d for d in decoder_before)

    def target(entry_target):
        return None if legacy else entry_target

    groups: dict[str, dict] = {}
    before_by_key = {(d["pk"], d["sk"]): d for d in decoder_before}
    written_keys = {(w["pk"], w["sk"]) for w in decoder_after}
    for w in decoder_after:
        cond = _item_equals_condition(w["wire"])
        if w.get("replaces"):
            op = {"Put": {"TableName": dm_table,
                          "Item": _item_from_json(before_by_key[(w["pk"], w["sk"])]["wire"]), **cond}}
        else:
            op = {"Delete": {"TableName": dm_table, "Key": {"pk": {"S": w["pk"]}, "sk": {"S": w["sk"]}}, **cond}}
        groups.setdefault(w["partition"], {}).setdefault(target(w["sk"]), []).append(op)
    for d in decoder_before:
        if (d["pk"], d["sk"]) in written_keys:
            continue
        groups.setdefault(d["partition"], {}).setdefault(target(d.get("target")), []).append({
            "Put": {"TableName": dm_table, "Item": _item_from_json(d["wire"]),
                    "ConditionExpression": "attribute_not_exists(sk)"}
        })
    return groups


def _batch_plan(groups: dict) -> list[dict]:
    """Per partition (sorted), its groups (sorted by target) packed into batches: ``[{"partition", "batch"
    (1-based within the partition), "of", "targets", "ops"}]`` (``ops`` the operations, not in the transcript)."""
    plan: list[dict] = []
    for partition, by_target in sorted(groups.items()):
        batches = _pack_batches(sorted(by_target.items(), key=lambda kv: (kv[0] is None, kv[0] or "")))
        for i, batch in enumerate(batches, 1):
            plan.append({
                "partition": partition, "batch": i, "of": len(batches),
                "targets": [t for t, _ in batch],
                "ops": [op for _, ops in batch for op in ops],
            })
    return plan


#: Directory of the default --apply transcript (``/tmp/vss-rename-apply-<stage>-<ISO>.json``).
_TRANSCRIPT_DIR = "/tmp"


def _default_transcript_path(stage: str, started_at: str) -> str:
    return os.path.join(_TRANSCRIPT_DIR, f"vss-rename-apply-{stage}-{started_at}.json")


class _TranscriptFile:
    """The --apply transcript at *path*: created exclusively (``O_CREAT|O_EXCL``, mode 0600, so an existing file
    or symlink at the path is refused), then rewritten in place for batch status, only while the path still
    names the file this run created (same device and inode, not a symlink). Review g3d2 S2."""

    def __init__(self, path: str):
        self.path = path
        self._ident: tuple[int, int] | None = None

    def create(self, transcript: dict) -> None:
        fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        st = os.fstat(fd)
        self._ident = (st.st_dev, st.st_ino)
        with os.fdopen(fd, "w") as fh:
            json.dump(transcript, fh, indent=2, default=str)

    def update(self, transcript: dict) -> None:
        if self._ident is None:
            raise OSError(f"transcript {self.path} was not created by this run")
        fd = os.open(self.path, os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != self._ident:
                raise OSError(f"transcript {self.path} is no longer the file this run created")
            os.ftruncate(fd, 0)
        except BaseException:
            os.close(fd)
            raise
        with os.fdopen(fd, "w") as fh:
            json.dump(transcript, fh, indent=2, default=str)


def _apply_mode(
    args,
    *,
    session=None,
    _backup_timeout: int = 300,
    _backup_sleep: int = 5,
) -> int:
    """D7 step 3: catalog rows to the seed for D10_ATTRS (conditional UpdateItem; PutItem for new rows),
    decoder partition replace.

    Required IAM grants:
    - dynamodb:Scan on cms-<stage>-signal-catalog, cms-<stage>-decoder-manifest,
      cms-<stage>-model-manifest, cms-<stage>-storage-vehicles
    - dynamodb:GetResourcePolicy + DescribeTable on cms-<stage>-decoder-manifest
    - dynamodb:CreateBackup + DescribeBackup on cms-<stage>-decoder-manifest
    - dynamodb:UpdateItem + PutItem on cms-<stage>-signal-catalog
    - dynamodb:TransactWriteItems + PutItem + DeleteItem on cms-<stage>-decoder-manifest (a transaction's Put and
      Delete actions are authorized as PutItem/DeleteItem on the table:
      https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis-iam.html)
    - sts:GetCallerIdentity
    """
    stage = args.stage

    if session is None:
        session = boto3.Session(
            region_name=args.region,
            profile_name=args.profile or None,
        )

    ddb = session.client("dynamodb")

    # --- Precondition check (read phase) ---
    try:
        inputs = read_inputs({"dynamodb": ddb}, stage)
        by_id = _vss_paths.load_renames_by_id(_BY_ID_PATH)
        report = _vss_precondition_mod.run_all(
            inputs["decoder_items"],
            inputs["model_rows"],
            inputs["vehicle_rows"],
            inputs["catalog_rows"],
            by_id,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if not report.ok:
        print("precondition FAIL (--apply refused):", file=sys.stderr)
        for f in report.findings[:_MAX_FINDINGS]:
            print(str(f), file=sys.stderr)
        return 2

    # --- Build change plan ---
    # Catalog: each live row is brought to the seed for D10_ATTRS (plan_catalog); rows absent from the live
    # table are created; a live row outside the seed gets only its ID's rename (pre-D10 behaviour).
    try:
        raw_catalog = _scan_raw(ddb, f"cms-{stage}-signal-catalog")
        seed_items = _load_seed_items()
        plan = plan_catalog(raw_catalog, seed_items, by_id)
    except Exception as exc:  # noqa: BLE001
        print(f"error: catalog plan: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    catalog_changes: list[dict] = plan["updates"]
    catalog_creates: list[dict] = plan["creates"]
    if plan["conflicts"]:
        print("catalog plan conflicts (--apply refused):", file=sys.stderr)
        for f in plan["conflicts"][:_MAX_FINDINGS]:
            print(f, file=sys.stderr)
        return 2

    # decoder: per in-scope partition, old-FQN items deleted and new-FQN items written, D10's retired items
    # merged into their canonical (plan_decoder). Wire-format scan so deletes are conditional on the exact
    # item and the transcript restores it byte for byte.
    scope = report.scope
    try:
        raw_decoder = _scan_raw(ddb, f"cms-{stage}-decoder-manifest")
        decoder_plan = plan_decoder(
            raw_decoder, scope.bases_in_scope, by_id, _load_decoder_from(),
            _vss_precondition_mod.partition_name, units=_load_units(),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"error: decoder plan: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if decoder_plan["refusals"]:
        print("decoder plan refused (--apply writes nothing):", file=sys.stderr)
        for f in decoder_plan["refusals"][:_MAX_FINDINGS]:
            print(f, file=sys.stderr)
        return 2
    decoder_deleted: list[dict] = decoder_plan["deleted"]
    decoder_written: list[dict] = decoder_plan["written"]

    # One transaction per batch: each partition's target groups packed into batches of at most
    # _TRANSACT_MAX_ITEMS operations, a group never split (so every batch leaves its partition consistent).
    dm_table = f"cms-{stage}-decoder-manifest"
    try:
        batch_plan = _batch_plan(_apply_decoder_groups(dm_table, decoder_deleted, decoder_written))
    except ValueError as exc:
        print(f"decoder plan refused (--apply writes nothing): {exc}", file=sys.stderr)
        return 2
    batches_by_part: dict[str, int] = {}
    for b in batch_plan:
        batches_by_part[b["partition"]] = b["of"]

    # --- Dry run ---
    if not args.yes:
        catalog_table = f"cms-{stage}-signal-catalog"
        dm_table = f"cms-{stage}-decoder-manifest"
        print(f"DRY RUN --apply  stage={stage!r}")
        print(f"  catalog table: {catalog_table}")
        print(f"  decoder table: {dm_table}")
        print(f"  catalog changes ({len(catalog_changes)} row(s)):")
        for attr, n in sorted(_attr_counts(catalog_changes).items()):
            print(f"    {attr}: {n} row(s)")
        for c in catalog_changes:
            print(f"    {c['signal_group']}/{c['signal_name']} signal_id={c['signal_id']}:")
            for attr in sorted(c["attrs"], key=lambda a: (a != "vss_path", a)):
                print(f"      {_describe_change(attr, c['attrs'][attr])}")
        by_source: dict[str, int] = {}
        for c in catalog_creates:
            by_source[str(c["source"])] = by_source.get(str(c["source"]), 0) + 1
        print(f"  catalog rows created ({len(catalog_creates)} row(s)): "
              + ", ".join(f"source={s}: {n}" for s, n in sorted(by_source.items())))
        for c in catalog_creates:
            print(f"    {c['signal_group']}/{c['signal_name']} signal_id={c['signal_id']}")
        print(f"  catalog differences not written ({len(plan['unwritten'])}):")
        for f in plan["unwritten"]:
            print(f"    FINDING (not written): {f}")
        for f in plan["findings"] + decoder_plan["findings"]:
            print(f"    FINDING: {f}")
        print(
            f"  decoder changes ({len(decoder_deleted)} item(s) deleted, {len(decoder_written)} written, "
            f"across {len(decoder_plan['partitions'])} partition(s)):"
        )
        for partition, s in sorted(decoder_plan["partitions"].items()):
            print(
                f"    {partition}: renamed {len(s['renamed'])}, merged-away {len(s['merged_away'])}, "
                f"renumbered {len(s['renumbered'])}, decoder_from swaps {len(s['decoder_from'])}, "
                f"D11 converted {len(s['converted'])}, "
                f"{batches_by_part.get(partition, 0)} transaction(s) of at most {_TRANSACT_MAX_ITEMS}"
            )
            for kind, label in (("renamed", "renamed"), ("merged_away", "merged-away"),
                                ("renumbered", "renumbered"), ("decoder_from", "decoder_from"),
                                ("converted", "D11 converted")):
                for line in s[kind]:
                    print(f"      {label}: {line}")
        print("pass --yes to execute")
        return 0

    # ================================================================== #
    # WRITE PATH                                                           #
    # ================================================================== #

    dm_table = f"cms-{stage}-decoder-manifest"
    catalog_table = f"cms-{stage}-signal-catalog"
    started_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Get principal
    try:
        sts = session.client("sts")
        caller = sts.get_caller_identity()
        principal = caller.get("Arn") or caller.get("UserId") or "unknown"
    except Exception as exc:  # noqa: BLE001
        print(f"error: cannot get caller identity: {exc}", file=sys.stderr)
        return 2

    # Create on-demand backup + wait for AVAILABLE
    # DynamoDB BackupName allows only [a-zA-Z0-9_.-] (3-255 chars): the ISO stamp's ':' made CreateBackup refuse the
    # live staging run (T3.5 step 3, 2026-12-13 18:48Z; nothing written).
    backup_name = re.sub(r"[^a-zA-Z0-9_.-]", "-", f"vss-6.1-rename-{started_at}")
    try:
        backup_arn = _create_backup_and_wait(
            ddb,
            dm_table,
            backup_name,
            timeout=_backup_timeout,
            sleep_interval=_backup_sleep,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"error: backup failed: {exc}", file=sys.stderr)
        return 2

    if backup_arn is None:
        print(
            f"error: backup {backup_name!r} did not reach AVAILABLE "
            f"within {_backup_timeout}s",
            file=sys.stderr,
        )
        return 2

    # Build before-image: every changed attribute's before- and after-value (wire format, exact), and each
    # row --apply creates (undo deletes it only while every attribute is still as written).
    catalog_before = [
        {
            "signal_id": c["signal_id"],
            "old_path": c["old_path"],
            "signal_group": c["signal_group"],
            "signal_name": c["signal_name"],
            "attrs": c["attrs"],
        }
        for c in catalog_changes
    ] + [
        {
            "op": "create",
            "signal_id": c["signal_id"],
            "signal_group": c["signal_group"],
            "signal_name": c["signal_name"],
            "item": c["item"],
        }
        for c in catalog_creates
    ]
    # Every decoder item --apply deletes or overwrites, in full (wire, JSON form), and every item it writes.
    decoder_before = decoder_deleted
    decoder_after = decoder_written

    sha256_digest = _transcript_sha256(
        catalog_before, decoder_before, decoder_after,
        {"stage": stage, "region": args.region, "backup_arn": backup_arn},
    )

    # Write transcript
    transcript_path = (
        getattr(args, "transcript", None)
        or _default_transcript_path(stage, started_at)
    )
    transcript = {
        "started_at": started_at,
        "principal": principal,
        "stage": stage,
        "region": args.region,
        "backup_arn": backup_arn,
        "seed_sha256": _seed_sha256() if seed_items else None,
        "catalog_before": catalog_before,
        "decoder_before": decoder_before,
        "decoder_after": decoder_after,
        "sha256_version": _SHA256_VERSION,   # sha256 also covers stage, region, backup_arn (review g3d2 W)
        "sha256": sha256_digest,
        "findings": plan["findings"] + decoder_plan["findings"],     # review g3d2 S3/S4; outside the sha256
        # Batch progress (outside the sha256: it changes during the run). status: pending | sending |
        # committed | failed (cancelled: nothing written) | unknown (error: may have committed). --undo
        # reverses committed, sending and unknown batches; its conditions make an uncommitted one a no-op.
        "decoder_batches": [
            {k: b[k] for k in ("partition", "batch", "of", "targets")} | {"ops": len(b["ops"]), "status": "pending"}
            for b in batch_plan
        ],
    }
    tfile = _TranscriptFile(transcript_path)
    try:
        tfile.create(transcript)
        print(f"transcript written: {transcript_path}")
        print(f"transcript sha256: {sha256_digest} (record it; --undo --yes needs --expect-sha256 {sha256_digest})")
    except FileExistsError:
        print(f"error: transcript {transcript_path} already exists (refused; pick a new --transcript path)",
              file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: cannot write transcript: {exc}", file=sys.stderr)
        return 2

    # --- Catalog UpdateItem: SET/REMOVE every changed D10 attribute, each conditional on its before-value ---
    # NEVER a whole-row PutItem on an existing row: operator edits to other attributes must be preserved.
    findings: list[str] = []
    for change in catalog_changes:
        try:
            ddb.update_item(
                TableName=catalog_table,
                Key={
                    "signal_group": {"S": change["signal_group"]},
                    "signal_name": {"S": change["signal_name"]},
                },
                **update_args(change["attrs"]),
            )
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code == "ConditionalCheckFailedException":
                if set(change["attrs"]) == {"vss_path"}:
                    findings.append(
                        f"catalog: signal_id={change['signal_id']!r} "
                        f"vss_path is not {change['old_path']!r} (conditional check failed)"
                    )
                else:
                    findings.append(
                        f"catalog: {change['signal_group']}/{change['signal_name']} "
                        f"signal_id={change['signal_id']!r}: one of "
                        f"{sorted(change['attrs'])} changed since the before-image "
                        f"(conditional check failed; row not written)"
                    )
            else:
                print(f"error: UpdateItem failed: {exc}", file=sys.stderr)
                return 2
        except Exception as exc:  # noqa: BLE001
            print(f"error: UpdateItem failed: {exc}", file=sys.stderr)
            return 2

    # --- Catalog PutItem for rows the table lacks (default OBD block, D9), never over an existing row ---
    for create in catalog_creates:
        try:
            ddb.put_item(
                TableName=catalog_table,
                Item=create["item"],
                ConditionExpression="attribute_not_exists(signal_name)",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                findings.append(
                    f"catalog: {create['signal_group']}/{create['signal_name']} exists since the "
                    f"before-image (conditional check failed; not created)"
                )
            else:
                print(f"error: PutItem failed: {exc}", file=sys.stderr)
                return 2
        except Exception as exc:  # noqa: BLE001
            print(f"error: PutItem failed: {exc}", file=sys.stderr)
            return 2

    for f in plan["unwritten"]:
        print(f"FINDING (not written): {f}")
    for f in plan["findings"] + decoder_plan["findings"]:
        print(f"FINDING: {f}")

    # --- Decoder TransactWriteItems, one per batch (batch_plan above), in order ---
    # A batch is whole target groups, so a partition is never left with two items on one FQN, or none, or one
    # ID on two FQNs, between batches. D11 in-place conversions are one-operation groups, so between batches a
    # partition's units may be mixed: publish refuses a mixed partition (vss_units_marker raises) and --undo
    # restores it (review p263 t35b c1 S1). The transcript records each batch's status before and after its call;
    # a failed batch stops the run: later batches (in any partition) are not sent.
    for i, b in enumerate(batch_plan):
        label = f"partition={b['partition']!r} batch {b['batch']}/{b['of']}"
        record = transcript["decoder_batches"][i]
        try:
            record["status"] = "sending"
            tfile.update(transcript)
        except OSError as exc:
            print(f"error: cannot update transcript before decoder {label}: {exc}", file=sys.stderr)
            return 2
        failure: tuple[int, str] | None = None
        try:
            ddb.transact_write_items(TransactItems=b["ops"])
            record["status"] = "committed"
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "TransactionCanceledException":
                record["status"] = "failed"
                failure = (1, f"decoder: partition={b['partition']!r} TransactWriteItems cancelled at batch "
                              f"{b['batch']}/{b['of']}: {exc.response['Error']['Message']}")
            else:
                record["status"] = "unknown"
                failure = (2, f"error: TransactWriteItems failed for {label}: {exc}")
        except Exception as exc:  # noqa: BLE001
            record["status"] = "unknown"
            failure = (2, f"error: TransactWriteItems failed for {label}: {exc}")
        try:
            tfile.update(transcript)
        except OSError as exc:
            print(f"error: cannot update transcript after decoder {label} ({record['status']}): {exc}",
                  file=sys.stderr)
            return 2
        if failure is not None:
            rc, msg = failure
            not_sent = len(batch_plan) - i - 1
            msg += f"; run stopped, {not_sent} later batch(es) not sent"
            if decoder_plan["partitions"].get(b["partition"], {}).get("converted"):
                msg += (f"; partition {b['partition']!r} may be left with mixed D11 units: publish refuses it "
                        f"until --undo <this transcript> restores it")
            if rc == 2:
                print(msg, file=sys.stderr)
                return 2
            findings.append(msg)
            break

    # --- Result ---
    if findings:
        for f in findings:
            print(f"FINDING: {f}")
        return 1

    print(
        f"DONE: {len(catalog_changes)} catalog row(s) updated, {len(catalog_creates)} created, and "
        f"{len(decoder_deleted)} decoder item(s) deleted, {len(decoder_written)} written"
    )
    return 0


_ARN_RE = re.compile(
    r"^arn:aws[a-z-]*:(?P<svc>[a-z0-9-]+):(?P<region>[a-z0-9-]*):(?P<account>\d{12}):(?P<res>.+)$"
)


def _arn_parts(arn) -> dict | None:
    m = _ARN_RE.match(arn) if isinstance(arn, str) else None
    return m.groupdict() if m else None


def _transcript_account(transcript: dict) -> tuple[str | None, list[str]]:
    """The account --apply ran in, from ``backup_arn`` (required: a DynamoDB backup ARN of
    cms-<stage>-decoder-manifest in the transcript's region) and ``principal`` (when it is an ARN). Returns
    ``(account, problems)``; any problem refuses the undo."""
    problems: list[str] = []
    stage, region = transcript.get("stage"), transcript.get("region")
    backup = _arn_parts(transcript.get("backup_arn"))
    accounts: set[str] = set()
    if backup is None or backup["svc"] != "dynamodb":
        problems.append(f"transcript backup_arn {transcript.get('backup_arn')!r} is not a DynamoDB ARN")
    else:
        accounts.add(backup["account"])
        if backup["region"] != region:
            problems.append(f"transcript backup_arn region {backup['region']!r} differs from its region {region!r}")
        if not backup["res"].startswith(f"table/cms-{stage}-decoder-manifest/backup/"):
            problems.append(f"transcript backup_arn is not a backup of cms-{stage}-decoder-manifest")
    principal = _arn_parts(transcript.get("principal"))
    if principal is not None:
        accounts.add(principal["account"])
    if len(accounts) > 1:
        problems.append(f"transcript principal and backup_arn name different accounts {sorted(accounts)}")
    return (next(iter(accounts)) if len(accounts) == 1 else None), problems


def _check_transcript_binding(transcript: dict, stage: str, region: str) -> list[str]:
    """Review g3d2 W: the transcript's stage and region must be the CLI's (every transcript version; for
    transcripts before sha256_version 2 this is the only binding, since their digest doesn't cover them)."""
    problems: list[str] = []
    if transcript.get("stage") != stage:
        problems.append(f"transcript stage {transcript.get('stage')!r} differs from --stage {stage!r}")
    if transcript.get("region") != region:
        problems.append(f"transcript region {transcript.get('region')!r} differs from --region {region!r}")
    return problems


def _check_transcript_shape(transcript: dict, partition_name) -> list[str]:
    """Review g3d2 S2: refuse a transcript --apply could not have written. Every ``catalog_before[].attrs`` key is
    in D10_ATTRS (they are interpolated as ``#<attr>`` into UpdateExpression); every decoder entry's sk starts
    with SIGNAL_DECODER#, its pk is in the partition it names, its stored item has that pk and sk, and (when the
    transcript records decoder_batches) that partition is one the plan named."""
    problems: list[str] = []
    for c in transcript.get("catalog_before", []):
        if not isinstance(c, dict):
            problems.append("catalog_before entry is not an object")
            continue
        if "attrs" in c:
            attrs = c["attrs"]
            if not isinstance(attrs, dict):
                problems.append(f"catalog_before {c.get('signal_group')}/{c.get('signal_name')}: attrs not an object")
                continue
            bad = sorted(str(a) for a in attrs if a not in D10_ATTRS)
            if bad:
                problems.append(
                    f"catalog_before {c.get('signal_group')}/{c.get('signal_name')}: attributes {bad} are not "
                    f"D10_ATTRS"
                )
    batches = transcript.get("decoder_batches")
    planned = {b.get("partition") for b in batches if isinstance(b, dict)} if isinstance(batches, list) else None
    entries = [("decoder_before", d) for d in transcript.get("decoder_before", [])] + [
        ("decoder_after", w) for w in (transcript.get("decoder_after") or [])]
    for where, d in entries:
        if not isinstance(d, dict):
            problems.append(f"{where} entry is not an object")
            continue
        image = d.get("wire") if "wire" in d else d.get("item")
        image = image if isinstance(image, dict) else {}
        sk = d.get("sk")
        if "wire" in d:
            pk = d.get("pk")
            stored_pk, stored_sk = image.get("pk"), image.get("sk")
            want_pk, want_sk = {"S": pk}, {"S": sk}
        else:   # pre-merge transcripts: deserialised item, pk only inside it
            pk = d.get("pk", image.get("pk"))
            stored_pk, stored_sk = image.get("pk"), image.get("sk")
            want_pk, want_sk = pk, sk
        label = f"{where} {d.get('partition')!r} sk {sk!r}"
        if not isinstance(sk, str) or not sk.startswith(_DECODER_PREFIX):
            problems.append(f"{label}: not a {_DECODER_PREFIX} item")
            continue
        if not isinstance(pk, str) or stored_pk != want_pk or stored_sk != want_sk:
            problems.append(f"{label}: stored item's pk/sk differ from the entry's")
            continue
        try:
            part = partition_name(pk)
        except Exception:  # noqa: BLE001
            part = None
        if part != d.get("partition"):
            problems.append(f"{label}: pk {pk!r} is not in partition {d.get('partition')!r}")
        elif planned is not None and part not in planned:
            problems.append(f"{label}: partition {part!r} is not one the transcript's decoder_batches name")
    return problems


def _undo_mode(args, *, session=None) -> int:
    """Reverse a previous --apply from its before-image transcript.

    Required IAM grants:
    - dynamodb:Scan on cms-<stage>-signal-catalog (pre-D10 transcripts only)
    - dynamodb:UpdateItem + DeleteItem on cms-<stage>-signal-catalog
    - dynamodb:TransactWriteItems + PutItem + DeleteItem on cms-<stage>-decoder-manifest (a transaction's Put and
      Delete actions are authorized as PutItem/DeleteItem on the table:
      https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis-iam.html)
    - sts:GetCallerIdentity

    Refusals (exit 2) before any write client or call, review security-review-g3d2 W + S2: see
    ``_check_transcript_binding``, ``_check_transcript_shape``, ``--expect-sha256`` and the account check below.
    """
    transcript_path = args.undo
    stage = args.stage

    # --- Read transcript ---
    try:
        with open(transcript_path) as fh:
            transcript = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"error: cannot read transcript: {exc}", file=sys.stderr)
        return 2

    # --- Bind the transcript to the CLI's stage and region (review g3d2 W) ---
    # Mutation proof: drop this comparison -> test_undo_refuses_transcript_of_another_stage fails.
    if not isinstance(transcript, dict):
        print("error: transcript is not a JSON object", file=sys.stderr)
        return 2
    binding_problems = _check_transcript_binding(transcript, stage, args.region)
    if binding_problems:
        for p in binding_problems:
            print(f"error: {p} (--undo refused)", file=sys.stderr)
        return 2
    transcript_account, account_problems = _transcript_account(transcript)
    if account_problems:
        for p in account_problems:
            print(f"error: {p} (--undo refused)", file=sys.stderr)
        return 2

    # --- Verify sha256 (identical serialisation as --apply) ---
    # Mutation proof: skip this block → test_undo_tampered_transcript_sha256_mismatch_exits_2 fails.
    catalog_before: list = transcript.get("catalog_before", [])
    decoder_before: list = transcript.get("decoder_before", [])
    decoder_after: list | None = transcript.get("decoder_after")

    recomputed = _transcript_digest(transcript)
    recorded: str = transcript.get("sha256", "")

    if recomputed != recorded:
        print(
            f"error: transcript sha256 mismatch: the file's content does not match its embedded digest "
            f"(got {recomputed} expected {recorded})",
            file=sys.stderr,
        )
        return 2

    # --- Shape: only what --apply could have written (review g3d2 S2) ---
    shape_problems = _check_transcript_shape(transcript, _vss_precondition_mod.partition_name)
    if shape_problems:
        for p in shape_problems[:_MAX_FINDINGS]:
            print(f"error: {p} (--undo refused)", file=sys.stderr)
        return 2

    # --- The digest recorded at --apply (spec D7 step 3 rollback: "refuses a before-image whose SHA-256
    # differs from the recorded one"); required with --yes. An edited file with a recomputed embedded hash
    # passes the check above but not this one. ---
    expect = (args.expect_sha256 or "").strip().lower()
    if args.yes and not expect:
        print("error: --undo --yes requires --expect-sha256 <hex> (the sha256 recorded at --apply)",
              file=sys.stderr)
        return 2
    if expect and expect != recomputed:
        print(f"error: transcript sha256 {recomputed} differs from --expect-sha256 {expect} (--undo refused)",
              file=sys.stderr)
        return 2

    # --- Build dry-run plan ---
    catalog_table = f"cms-{stage}-signal-catalog"
    dm_table = f"cms-{stage}-decoder-manifest"

    if not args.yes:
        print(f"DRY RUN --undo  stage={stage!r}")
        print(f"  transcript: {transcript_path}")
        print(f"  transcript stage={transcript.get('stage')!r} region={transcript.get('region')!r} "
              f"account={transcript_account!r} sha256={recomputed}")
        print(f"  catalog table: {catalog_table}")
        print(f"  decoder table: {dm_table}")
        print(f"  catalog restore ({len(catalog_before)} row(s)):")
        for c in catalog_before:
            label = f"{c.get('signal_group', '?')}/{c.get('signal_name', '?')} signal_id={c.get('signal_id')!r}"
            if c.get("op") == "create":
                print(f"    {label}: delete (created by --apply)")
            elif "attrs" in c:
                print(f"    {label}: restore {sorted(c['attrs'])}")
            else:
                print(f"    signal_id={c['signal_id']!r}: restore vss_path -> {c['old_path']!r}")
        print(f"  decoder restore ({len(decoder_before)} item(s)):")
        for d in decoder_before[:20]:
            print(f"    {d['partition']}: restore sk {d['sk']!r}" + (f" ({d['role']})" if "role" in d else ""))
        if decoder_after is not None:
            print(f"  decoder items --apply wrote, deleted while unchanged ({len(decoder_after)} item(s)):")
            for w in decoder_after[:20]:
                verb = "put the before-image back over" if w.get("replaces") else "delete"
                print(f"    {w['partition']}: {verb} sk {w['sk']!r}")
        print("pass --yes to execute")
        return 0

    # ================================================================== #
    # WRITE PATH                                                           #
    # ================================================================== #

    if session is None:
        session = boto3.Session(
            region_name=args.region,
            profile_name=args.profile or None,
        )

    # Get principal; the caller's account must be the transcript's (review g3d2 W), checked before the
    # DynamoDB client exists.
    try:
        sts = session.client("sts")
        caller = sts.get_caller_identity()
        principal = caller.get("Arn") or caller.get("UserId") or "unknown"
    except Exception as exc:  # noqa: BLE001
        print(f"error: cannot get caller identity: {exc}", file=sys.stderr)
        return 2
    caller_account = caller.get("Account") or (_arn_parts(caller.get("Arn")) or {}).get("account")
    if caller_account != transcript_account:
        print(f"error: caller account {caller_account!r} differs from the transcript's {transcript_account!r} "
              f"(--undo refused)", file=sys.stderr)
        return 2

    ddb = session.client("dynamodb")

    # Load rename map (old_fqn -> new_fqn) to know which new sk to Delete
    try:
        by_id = _vss_paths.load_renames_by_id(_BY_ID_PATH)
    except Exception as exc:  # noqa: BLE001
        print(f"error: cannot load renames: {exc}", file=sys.stderr)
        return 2

    renames_set: dict[str, str] = {
        entry["old"]: entry["new"]
        for entry in by_id.values()
        if entry["old"] != entry["new"]
    }

    # --- Catalog restore, attribute before-images (transcripts written since D10) ---
    # Each changed attribute goes back to its before-value (REMOVE where it was absent), on condition each
    # still holds the value --apply wrote (the mirror of apply's condition), so a row edited since --apply is
    # kept and reported. Rows --apply created are deleted only while every written attribute is unchanged.
    items_restored = 0
    undo_findings: list[str] = []
    legacy_before = [c for c in catalog_before if "attrs" not in c and c.get("op") != "create"]
    for c in catalog_before:
        if "attrs" not in c and c.get("op") != "create":
            continue
        key = {"signal_group": {"S": c["signal_group"]}, "signal_name": {"S": c["signal_name"]}}
        label = f"{c['signal_group']}/{c['signal_name']} signal_id={c.get('signal_id')!r}"
        try:
            if c.get("op") == "create":
                item = c["item"]
                names = {f"#a{i}": a for i, a in enumerate(sorted(item))}
                ddb.delete_item(
                    TableName=catalog_table,
                    Key=key,
                    ConditionExpression=" AND ".join(f"{n} = :v{n[2:]}" for n in names),
                    ExpressionAttributeNames=names,
                    ExpressionAttributeValues={f":v{n[2:]}": item[a] for n, a in names.items()},
                )
            else:
                ddb.update_item(TableName=catalog_table, Key=key, **update_args(c["attrs"], undo=True))
            items_restored += 1
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                what = "row" if c.get("op") == "create" else f"one of {sorted(c['attrs'])}"
                undo_findings.append(
                    f"catalog: {label}: {what} changed since --apply (conditional check failed; kept)"
                )
            else:
                print(f"error: catalog restore failed: {exc}", file=sys.stderr)
                return 2
        except Exception as exc:  # noqa: BLE001
            print(f"error: catalog restore failed: {exc}", file=sys.stderr)
            return 2
    for f in undo_findings:
        print(f"FINDING: {f}")
    # Review g3d2 W2 (T3.1 Accept): every write --undo skips (a catalog conditional failure, a cancelled or
    # stopped decoder batch, and the pre-D10 path's warnings) makes the run exit 1 after it finishes.
    skipped: list[str] = list(undo_findings)

    # Scan catalog to build signal_id -> {signal_group, signal_name} key map (pre-D10 transcripts only)
    try:
        catalog_rows = _scan_all(ddb, catalog_table) if legacy_before else []
    except Exception as exc:  # noqa: BLE001
        print(f"error: cannot scan catalog: {exc}", file=sys.stderr)
        return 2

    catalog_key_by_id: dict[str, dict] = {}
    for row in catalog_rows:
        raw_id = row.get("signal_id")
        if raw_id is None:
            continue
        try:
            id_str = str(int(raw_id))
        except (ValueError, TypeError):
            continue
        catalog_key_by_id[id_str] = {
            "signal_group": row["signal_group"],
            "signal_name": row["signal_name"],
        }

    # --- Catalog restore: conditional UpdateItem (NEVER PutItem) ---
    # Spec D7 rollback step 3: condition is vss_path = :new, so an operator
    # edit via update_signal AFTER --apply (that moved vss_path to a third
    # value) is kept — not clobbered back to old_path. The weaker
    # attribute_exists condition would make --undo an "always overwrite"
    # which is the behaviour the spec rules out. new_path is recovered from
    # by_id via the transcript's signal_id (no transcript schema change).
    # Mutation proofs:
    #   - replace with PutItem → test_undo_catalog_uses_conditional_update fails.
    #   - weaken condition to attribute_exists → test_undo_catalog_refuses_operator_edited_row fails.
    for c in legacy_before:
        id_str = str(c["signal_id"])
        old_path = c["old_path"]
        key_info = catalog_key_by_id.get(id_str)
        if key_info is None:
            print(
                f"warning: signal_id={id_str!r} not found in current catalog; skipping",
                file=sys.stderr,
            )
            skipped.append(f"catalog: signal_id={id_str!r} not found")
            continue
        by_id_entry = by_id.get(id_str)
        if by_id_entry is None or by_id_entry.get("new") == by_id_entry.get("old"):
            print(
                f"warning: signal_id={id_str!r} has no rename in by_id; skipping",
                file=sys.stderr,
            )
            skipped.append(f"catalog: signal_id={id_str!r} has no rename")
            continue
        new_path = by_id_entry["new"]
        try:
            ddb.update_item(
                TableName=catalog_table,
                Key={
                    "signal_group": {"S": key_info["signal_group"]},
                    "signal_name": {"S": key_info["signal_name"]},
                },
                UpdateExpression="SET vss_path = :old",
                ConditionExpression="vss_path = :new",
                ExpressionAttributeValues={
                    ":old": {"S": old_path},
                    ":new": {"S": new_path},
                },
            )
            items_restored += 1
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code == "ConditionalCheckFailedException":
                print(
                    f"warning: signal_id={id_str!r} vss_path is not {new_path!r} "
                    f"(operator edit since --apply, or already undone); skipping",
                    file=sys.stderr,
                )
                skipped.append(f"catalog: signal_id={id_str!r} vss_path changed")
            else:
                print(f"error: UpdateItem failed: {exc}", file=sys.stderr)
                return 2
        except Exception as exc:  # noqa: BLE001
            print(f"error: UpdateItem failed: {exc}", file=sys.stderr)
            return 2

    # --- Decoder restore: TransactWriteItems per partition ---
    # For each stored item (old sk): Delete new-fqn sk + Put old-fqn sk back.
    # Mutation proof: Put only (no Delete) → test_undo_decoder_transact_is_delete_plus_put fails.
    ts = TypeSerializer()

    decoder_restored = 0
    undo_batches: list[dict] = []
    if decoder_after is not None:
        # Transcripts since D10's merges, mirrored per target group (_undo_decoder_groups). Since batching, the
        # transcript's decoder_batches names each --apply batch and its status: each batch that committed (or
        # may have: sending / unknown) is reversed by one transaction over the same target groups, newest
        # first; pending and failed (cancelled) batches wrote nothing and are skipped. Older transcripts have
        # no decoder_batches: every group, packed into batches of at most _TRANSACT_MAX_ITEMS.
        groups = _undo_decoder_groups(dm_table, decoder_before, decoder_after)
        recorded_batches = transcript.get("decoder_batches")
        try:
            if recorded_batches is None:
                undo_batches = _batch_plan(groups)
            else:
                for b in reversed(recorded_batches):
                    if b.get("status") not in ("committed", "sending", "unknown"):
                        continue
                    part = groups.get(b["partition"], {})
                    ops = [op for t in b["targets"] for op in part.get(t, [])]
                    if ops:
                        undo_batches.append({"partition": b["partition"], "batch": b["batch"],
                                             "of": b["of"], "ops": ops})
        except ValueError as exc:
            print(f"error: decoder undo plan: {exc}", file=sys.stderr)
            return 2
        decoder_by_partition: dict[str, list[dict]] = {}
    else:
        decoder_by_partition = {}
        for d in decoder_before:
            decoder_by_partition.setdefault(d["partition"], []).append(d)

    # A cancelled batch (an item changed since --apply) keeps its groups and stops that partition's remaining
    # undo batches; other partitions continue, as before batching.
    stopped: set[str] = set()
    for b in undo_batches:
        partition = b["partition"]
        if partition in stopped:
            skipped.append(f"decoder: partition={partition!r} batch {b['batch']}/{b['of']} not sent")
            continue
        label = f"partition={partition!r} batch {b['batch']}/{b['of']}"
        try:
            ddb.transact_write_items(TransactItems=b["ops"])
            decoder_restored += sum(1 for op in b["ops"] if "Put" in op)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "TransactionCanceledException":
                print(
                    f"warning: decoder partition={partition!r} TransactWriteItems cancelled at batch "
                    f"{b['batch']}/{b['of']} (an item changed since --apply; kept, and this partition's "
                    f"remaining undo batches not sent): {exc.response['Error']['Message']}",
                    file=sys.stderr,
                )
                stopped.add(partition)
                skipped.append(f"decoder: {label} cancelled")
            else:
                print(f"error: TransactWriteItems failed for {label}: {exc}", file=sys.stderr)
                return 2
        except Exception as exc:  # noqa: BLE001
            print(f"error: TransactWriteItems failed for {label}: {exc}", file=sys.stderr)
            return 2

    # Pre-merge transcripts: for each stored item (old sk), Delete new-fqn sk + Put old-fqn sk back.
    for partition, items in sorted(decoder_by_partition.items()):
        transact_items: list[dict] = []
        for d in items:
            old_sk: str = d["sk"]
            old_fqn = old_sk.split("#", 1)[1]
            new_fqn = renames_set.get(old_fqn)
            if new_fqn is None:
                print(
                    f"warning: no rename found for fqn={old_fqn!r} in {partition!r}; skipping",
                    file=sys.stderr,
                )
                skipped.append(f"decoder: {partition!r} fqn={old_fqn!r} has no rename")
                continue

            new_sk = f"SIGNAL_DECODER#{new_fqn}"
            old_item: dict = d["item"]

            # Delete the new-fqn sk that --apply created.
            # Spec D7 rollback step 3: "deleted on condition they are as step 3 wrote them".
            # Condition: the item exists AND its fullyQualifiedName is new_fqn (the attribute
            # --apply set along with the sk). If something else wrote to the new_sk between
            # --apply and --undo, fail the transaction (routed to the findings list).
            transact_items.append(
                {
                    "Delete": {
                        "TableName": dm_table,
                        "Key": {
                            "pk": {"S": old_item["pk"]},
                            "sk": {"S": new_sk},
                        },
                        "ConditionExpression": "attribute_exists(sk) AND fullyQualifiedName = :new_fqn",
                        "ExpressionAttributeValues": {
                            ":new_fqn": {"S": new_fqn},
                        },
                    }
                }
            )
            # Put the original item back (restores old sk and all original attributes).
            # Spec D7 rollback step 3: "the old-FQN items are put back exactly from the
            # before-image on condition they are absent." If anything already wrote to the
            # old_sk, refuse the Put (the transaction fails and a finding is logged).
            transact_items.append(
                {
                    "Put": {
                        "TableName": dm_table,
                        "Item": {
                            k: ts.serialize(v)
                            for k, v in old_item.items()
                            if v is not None
                        },
                        "ConditionExpression": "attribute_not_exists(sk)",
                    }
                }
            )
            decoder_restored += 1

        if not transact_items:
            continue

        try:
            ddb.transact_write_items(TransactItems=transact_items)
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code == "TransactionCanceledException":
                print(
                    f"warning: decoder partition={partition!r} TransactWriteItems cancelled: "
                    f"{exc.response['Error']['Message']}",
                    file=sys.stderr,
                )
                skipped.append(f"decoder: partition={partition!r} cancelled")
            else:
                print(
                    f"error: TransactWriteItems failed for {partition!r}: {exc}",
                    file=sys.stderr,
                )
                return 2
        except Exception as exc:  # noqa: BLE001
            print(
                f"error: TransactWriteItems failed for {partition!r}: {exc}",
                file=sys.stderr,
            )
            return 2

    # --- Write undo audit JSON (next to transcript) ---
    # Mutation proof: skip writing → test_undo_writes_audit_json fails.
    undo_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    audit = {
        "undo_at": undo_at,
        "principal": principal,
        "stage": stage,
        "region": args.region,
        "items_restored_count": items_restored + decoder_restored,
        "catalog_restored": items_restored,
        "decoder_restored": decoder_restored,
        "skipped": skipped,
    }
    audit_path = f"{transcript_path}.undo-{undo_at}.json"
    try:
        with open(audit_path, "w") as fh:
            json.dump(audit, fh, indent=2)
        print(f"undo audit written: {audit_path}")
    except OSError as exc:
        print(f"error: cannot write undo audit: {exc}", file=sys.stderr)
        return 2

    print(
        f"DONE: {items_restored} catalog row(s) and {decoder_restored} decoder item(s) restored"
    )
    if skipped:
        print(f"error: --undo skipped {len(skipped)} write(s) (see the findings and warnings above); exit 1",
              file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------------------
# --block-api-writes
# ---------------------------------------------------------------------------

def _block_api_writes_mode(args, *, session=None) -> int:
    """Put a resource policy on cms-<stage>-decoder-manifest denying the
    data-processing API role's writes (D7 "Guards on the bans").

    Dry run by default; pass --yes to execute.

    Required IAM grants:
    - lambda:GetFunctionConfiguration on cms-<stage>-data-processing-api
    - dynamodb:DescribeTable + GetResourcePolicy + PutResourcePolicy on
      cms-<stage>-decoder-manifest
    - sts:GetCallerIdentity
    """
    stage = args.stage

    if session is None:
        session = boto3.Session(
            region_name=args.region,
            profile_name=args.profile or None,
        )

    # --- Get caller identity (for audit) ---
    try:
        sts = session.client("sts")
        caller = sts.get_caller_identity()
        principal = caller.get("Arn") or caller.get("UserId") or "unknown"
    except Exception as exc:  # noqa: BLE001
        print(f"error: cannot get caller identity: {exc}", file=sys.stderr)
        return 2

    # --- Discover role ARN from Lambda (fail-closed) ---
    fn_name = f"cms-{stage}-data-processing-api"
    try:
        lam = session.client("lambda")
        fn_config = lam.get_function_configuration(FunctionName=fn_name)
        role_arn = fn_config.get("Role")
        if not role_arn:
            print(
                f"error: Lambda {fn_name!r} has no Role field",
                file=sys.stderr,
            )
            return 2
    except ClientError as exc:
        print(
            f"error: cannot get Lambda configuration for {fn_name!r}: {exc}",
            file=sys.stderr,
        )
        return 2
    except Exception as exc:  # noqa: BLE001
        print(
            f"error: cannot get Lambda configuration: {exc}",
            file=sys.stderr,
        )
        return 2

    # --- Discover table ARN ---
    table_name = f"cms-{stage}-decoder-manifest"
    try:
        ddb = session.client("dynamodb")
        resp = ddb.describe_table(TableName=table_name)
        table_arn: str = resp["Table"]["TableArn"]
    except Exception as exc:  # noqa: BLE001
        print(f"error: cannot describe table {table_name!r}: {exc}", file=sys.stderr)
        return 2

    # --- Capture existing policy (for audit policy_before) ---
    policy_before = None
    try:
        pol_resp = ddb.get_resource_policy(ResourceArn=table_arn)
        policy_before = json.loads(pol_resp["Policy"])
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "PolicyNotFoundException":
            policy_before = None
        else:
            print(f"error: GetResourcePolicy failed: {exc}", file=sys.stderr)
            return 2
    except Exception as exc:  # noqa: BLE001
        print(f"error: GetResourcePolicy failed: {exc}", file=sys.stderr)
        return 2

    # --- Build policy document ---
    # Principal MUST be the specific role ARN; a wildcard would deny the operator too.
    # Mutation: Principal = {"AWS": "*"} → test_block_principal_is_specific_role_arn_not_wildcard fails.
    # Mutation: drop any Action entry  → test_block_policy_denies_all_four_write_actions fails.
    policy_doc: dict = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": _BLOCK_SID,
                "Effect": "Deny",
                "Principal": {"AWS": role_arn},
                "Action": [
                    "dynamodb:PutItem",
                    "dynamodb:UpdateItem",
                    "dynamodb:DeleteItem",
                    "dynamodb:BatchWriteItem",
                    # No dynamodb:TransactWriteItems: it is not an IAM action, and PutResourcePolicy rejects it
                    # (live staging 2026-12-13 17:22Z). A transaction's writes are authorized as PutItem,
                    # UpdateItem and DeleteItem, which this statement already denies
                    # (https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis-iam.html).
                ],
                "Resource": table_arn,
            }
        ],
    }

    # --- Dry run ---
    if not args.yes:
        print(f"DRY RUN --block-api-writes  stage={stage!r}")
        print(f"  Lambda: {fn_name}")
        print(f"  role_arn: {role_arn}")
        print(f"  table: {table_name}")
        print(f"  policy to write:")
        print(json.dumps(policy_doc, indent=2))
        print("pass --yes to execute")
        return 0

    # ================================================================== #
    # WRITE PATH                                                           #
    # ================================================================== #

    at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # --- PutResourcePolicy (creates or replaces) ---
    try:
        ddb.put_resource_policy(
            ResourceArn=table_arn,
            Policy=json.dumps(policy_doc),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"error: PutResourcePolicy failed: {exc}", file=sys.stderr)
        return 2

    # --- Write audit JSON ---
    # Mutation: skip this block → test_block_writes_audit_json fails.
    audit_path = args.audit or f"/tmp/vss-rename-block-{at}.json"
    audit: dict = {
        "at": at,
        "principal": principal,
        "stage": stage,
        "region": args.region,
        "role_arn": role_arn,
        "table_arn": table_arn,
        "mode": "block",
        "policy_before": policy_before,
        "policy_after": policy_doc,
    }
    try:
        with open(audit_path, "w") as fh:
            json.dump(audit, fh, indent=2, default=str)
        print(f"audit written: {audit_path}")
    except OSError as exc:
        print(f"error: cannot write audit: {exc}", file=sys.stderr)
        return 2

    print(f"DONE: resource policy set on {table_name}")
    return 0


# ---------------------------------------------------------------------------
# --unblock-api-writes
# ---------------------------------------------------------------------------

def _unblock_api_writes_mode(args, *, session=None) -> int:
    """Remove the VssRenameBlockDataProcessingApiWrites statement from the
    decoder-manifest resource policy.  Idempotent if no policy exists.

    Dry run by default; pass --yes to execute.

    Required IAM grants:
    - lambda:GetFunctionConfiguration on cms-<stage>-data-processing-api
    - dynamodb:DescribeTable + GetResourcePolicy + PutResourcePolicy +
      DeleteResourcePolicy on cms-<stage>-decoder-manifest
    - sts:GetCallerIdentity
    """
    stage = args.stage

    if session is None:
        session = boto3.Session(
            region_name=args.region,
            profile_name=args.profile or None,
        )

    # --- Get caller identity (for audit) ---
    try:
        sts = session.client("sts")
        caller = sts.get_caller_identity()
        principal = caller.get("Arn") or caller.get("UserId") or "unknown"
    except Exception as exc:  # noqa: BLE001
        print(f"error: cannot get caller identity: {exc}", file=sys.stderr)
        return 2

    # --- Discover role ARN from Lambda (fail-closed, for audit record) ---
    fn_name = f"cms-{stage}-data-processing-api"
    try:
        lam = session.client("lambda")
        fn_config = lam.get_function_configuration(FunctionName=fn_name)
        role_arn = fn_config.get("Role")
        if not role_arn:
            print(
                f"error: Lambda {fn_name!r} has no Role field",
                file=sys.stderr,
            )
            return 2
    except ClientError as exc:
        print(
            f"error: cannot get Lambda configuration for {fn_name!r}: {exc}",
            file=sys.stderr,
        )
        return 2
    except Exception as exc:  # noqa: BLE001
        print(
            f"error: cannot get Lambda configuration: {exc}",
            file=sys.stderr,
        )
        return 2

    # --- Discover table ARN ---
    table_name = f"cms-{stage}-decoder-manifest"
    try:
        ddb = session.client("dynamodb")
        resp = ddb.describe_table(TableName=table_name)
        table_arn: str = resp["Table"]["TableArn"]
    except Exception as exc:  # noqa: BLE001
        print(f"error: cannot describe table {table_name!r}: {exc}", file=sys.stderr)
        return 2

    # --- Fetch existing policy ---
    try:
        pol_resp = ddb.get_resource_policy(ResourceArn=table_arn)
        policy_before: dict | None = json.loads(pol_resp["Policy"])
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "PolicyNotFoundException":
            # No policy at all — already unblocked; idempotent exit.
            print(
                f"warning: no resource policy on {table_name!r}; nothing to remove",
                file=sys.stderr,
            )
            return 0
        print(f"error: GetResourcePolicy failed: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"error: GetResourcePolicy failed: {exc}", file=sys.stderr)
        return 2

    # --- Filter out our statement ---
    # Mutation: delete the whole policy without filtering → test_unblock_preserves_other_sids fails.
    all_stmts: list = policy_before.get("Statement", [])  # type: ignore[union-attr]
    remaining: list = [s for s in all_stmts if s.get("Sid") != _BLOCK_SID]

    if remaining:
        policy_after: dict | None = dict(policy_before)
        policy_after["Statement"] = remaining
        action_label = f"PutResourcePolicy ({len(remaining)} statement(s) remain)"
    else:
        policy_after = None
        action_label = "DeleteResourcePolicy (no statements remain)"

    # --- Dry run ---
    if not args.yes:
        print(f"DRY RUN --unblock-api-writes  stage={stage!r}")
        print(f"  table: {table_name}")
        print(f"  action: {action_label}")
        if policy_after is not None:
            print(f"  policy_after:")
            print(json.dumps(policy_after, indent=2))
        else:
            print("  policy_after: (deleted)")
        print("pass --yes to execute")
        return 0

    # ================================================================== #
    # WRITE PATH                                                           #
    # ================================================================== #

    at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        if policy_after is not None:
            ddb.put_resource_policy(
                ResourceArn=table_arn,
                Policy=json.dumps(policy_after),
            )
        else:
            ddb.delete_resource_policy(ResourceArn=table_arn)
    except Exception as exc:  # noqa: BLE001
        print(f"error: policy write failed: {exc}", file=sys.stderr)
        return 2

    # --- Write audit JSON ---
    audit_path = args.audit or f"/tmp/vss-rename-unblock-{at}.json"
    audit: dict = {
        "at": at,
        "principal": principal,
        "stage": stage,
        "region": args.region,
        "role_arn": role_arn,
        "table_arn": table_arn,
        "mode": "unblock",
        "policy_before": policy_before,
        "policy_after": policy_after,
    }
    try:
        with open(audit_path, "w") as fh:
            json.dump(audit, fh, indent=2, default=str)
        print(f"audit written: {audit_path}")
    except OSError as exc:
        print(f"error: cannot write audit: {exc}", file=sys.stderr)
        return 2

    print(f"DONE: resource policy updated on {table_name} ({action_label})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
