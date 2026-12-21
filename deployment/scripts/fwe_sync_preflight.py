#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
FWE sync preflight check — spec 2026-12-01-fwe-campaign-sync-correctness, Design F step 0.

Read-only: validates every RUNNING and template row in cms-{stage}-campaigns
against the decoder manifests of every ACTIVE model (each read from the object
its CURRENT_BUILD pointer names, ``fwe-manifests/<base>/<hash>.bin``) and the
CMS signal catalog.  A row's signals must be decodable on at least one in-use
model; per-car routing is the processor's.  Prints refused rows and
undecodable-signal warnings.  Never writes.

Exit codes:
  0  no refusals; undecodable-signal warnings are listed but do not block
  2  one or more RUNNING rows or templates would be refused (NOT_SENT), or
     an --expect-snapshot check failed (missing item/object, or sync_id mismatch), or
     an ACTIVE model has no usable pointer (spec 2026-12-07-retire-cms-fleet-model:
     a CURRENT_BUILD syncId whose base is the model's ref, and a non-blank s3Key),
     or a usable pointer's object is missing, unparseable, or parses to another sync ID

If --out-dir is given, writes six files for the Java side of the check:
  rows.json                 full DDB scan in wire format              (LIVE_ROWS_FILE)
  manifest_ids.txt          first in-use sync ID, then the UNION of
                            every in-use base's signal IDs            (LIVE_MANIFEST_IDS_FILE)
  manifest_ids_by_base.json {base: [signal IDs]} for reviewers
  string_ids.txt            STRING-type signal IDs (union)            (LIVE_STRING_IDS_FILE)
  features.json             features + S&F caps snapshot              (LIVE_FEATURES_FILE)
  car_manifests.json        each in-use base's sync ID + signal IDs, each car's
                            resolved sync ID, and every earlier build
                            still published (drift check)             (LIVE_CAR_MANIFESTS_FILE)
  Prints the mvn command to run CampaignSchemeValidatorLiveRowsTest.

Usage:
    python3 deployment/scripts/fwe_sync_preflight.py \\
        --stage staging --region us-west-2 [--out-dir live-check/] \\
        [--expect-snapshot meridian-azimuth-v1=meridian-azimuth-v1@abc123def456 ...]

    --expect-snapshot REF=SYNCID (repeatable)
        For refs that have no CURRENT_BUILD pointer (e.g., after a
        --snapshot-only deployment step), provide the expected syncId directly.
        The preflight reads the MANIFEST item at DECODER#<SYNCID>#1/MANIFEST,
        checks the s3Key object exists, and parses the object to verify the
        sync_id matches.  Missing item, missing object, or a mismatch exits 2
        with a PREFLIGHT FAIL line naming the ref.

Environment:
    DEPLOYMENT_STAGE   alternative to --stage
    AWS_REGION         alternative to --region
    AWS_PROFILE        profile (default: 'default')
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from decimal import Decimal

# ---------------------------------------------------------------------------
# sys.path: add lambda/ so campaign_validation is importable without
# the 'lambda' keyword (which is a Python reserved word as a directory).
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
_LAMBDA_DIR = os.path.join(_REPO_ROOT, "services", "data_processing", "lambda")
if _LAMBDA_DIR not in sys.path:
    sys.path.insert(0, _LAMBDA_DIR)

from campaign_validation import validate_campaign_content  # noqa: E402
from campaign_validation import _tree_has_custom_functions as _has_custom_fn_in_tree  # noqa: E402
from campaign_validation import _ids_named_outside_collect  # noqa: E402
from condition_grammar import parse_condition_tree as _parse_cond_tree  # noqa: E402


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_FLINK_BUCKET_OUTPUT_KEY = "FlinkJarBucketOutput"

# VSS 6.1 spec D10: retired signal ID -> canonical ID. The campaign-sync processor converts a
# retired ID the car's manifest can't decode to its canonical (CampaignSchemeValidator,
# prompt 263); the preflight passes the same map so its verdicts match the processor's.
_RETIRED_IDS_PATH = os.path.join(_REPO_ROOT, "deployment", "config", "vss", "retired-ids-6.1.json")


def _load_retired_ids(path: str = _RETIRED_IDS_PATH) -> dict:
    """Return ``{retired_id: canonical_id}`` from ``retired-ids-6.1.json``; raises if unreadable."""
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    return {int(k): int(v) for k, v in doc["retired"].items()}


# ---------------------------------------------------------------------------
# Sync-ID helpers (mirror Java SyncIds.baseName)
# ---------------------------------------------------------------------------

def _base_name(sync_id: str) -> str:
    """Return text before the last '@', or the whole string if no '@'.

    Mirrors ``SyncIds.baseName`` in the Java processor.  A versioned ID like
    ``meridian-azimuth-v1@d709385d19c5`` returns ``meridian-azimuth-v1``.  An unversioned
    name like ``meridian-azimuth-v1`` returns it unchanged.
    """
    idx = sync_id.rfind('@')
    return sync_id[:idx] if idx >= 0 else sync_id


# ---------------------------------------------------------------------------
# Per-model manifest constants and D2 resolution helper
# ---------------------------------------------------------------------------

def _resolve_car_d2(
    model_name: str | None,
    active_refs: dict,
    pointer_items: dict,
) -> tuple:
    """Resolve (resolved_sync_id, unresolved_reason) for one car per spec D2, with no baseline.

    Args:
        model_name: modelManifestName from the vehicles table, or None.
        active_refs: {model_name: decoderManifestRef|None} from active_model_refs().
        pointer_items: {base: {"syncId": ..., "s3Key": ...}|None} from pointer_item().

    Returns:
        (resolved_sync_id, unresolved_reason).  resolved_sync_id is None and the reason is one of
        "no model", "unknown model <m>", "model has no decoderManifestRef", "<ref> not published"
        when the car resolves to no manifest (spec 2026-12-07-retire-cms-fleet-model: no fallback).
    """
    if not model_name:
        return (None, "no model")
    if model_name not in active_refs:
        return (None, f"unknown model {model_name}")
    ref = active_refs[model_name]
    if not ref:
        return (None, "model has no decoderManifestRef")
    item = pointer_items.get(ref)
    if not item or not item.get("syncId"):
        return (None, f"{ref} not published")
    return (item.get("syncId"), None)


# ---------------------------------------------------------------------------
# AWS helpers — read-only
# ---------------------------------------------------------------------------

def _flink_bucket(cfn_client, stage: str) -> str:
    """Return the flink-jar bucket name from the cms-{stage}-flink stack output."""
    resp = cfn_client.describe_stacks(StackName=f"cms-{stage}-flink")
    return next(
        o["OutputValue"]
        for o in resp["Stacks"][0]["Outputs"]
        if o["OutputKey"] == _FLINK_BUCKET_OUTPUT_KEY
    )


# ---------------------------------------------------------------------------
# Preflight resolver adapter (wraps fwe_manifest_move_guard_clients._Clients)
# ---------------------------------------------------------------------------

class _PreflightResolverAdapter:
    """Adapter from fwe_manifest_move_guard_clients._Clients to run_preflight's resolver.

    Exposes the five methods run_preflight uses:
      vehicle_model_names(vins)   {vin: modelManifestName|None}
      active_model_refs()         [(model_name, decoderManifestRef|None)]
      pointer_item(ref)           {syncId[, s3Key]}|None from DECODER#{ref}#1/CURRENT_BUILD
      s3_head(key)                True if object exists; False on 404; raises on other errors
      running_vins()              set of VINs from running ECS tasks | live-tier roster
    """

    def __init__(self, clients, s3_client, cfn_client, stage: str, dm_pb2=None):
        self._clients = clients
        self._s3 = s3_client
        self._cfn = cfn_client
        self._stage = stage
        self._dm_pb2 = dm_pb2
        self._bucket: str | None = None  # lazy — requires a CFN DescribeStacks call

    def _get_bucket(self) -> str:
        if self._bucket is None:
            self._bucket = _flink_bucket(self._cfn, self._stage)
        return self._bucket

    def vehicle_model_names(self, vins) -> dict:
        """Return {vin: modelManifestName|None} for the requested VINs."""
        all_vehicles = self._clients._get_all_vehicle_vins()
        return {vin: (all_vehicles.get(vin) or {}).get("modelManifestName") for vin in vins}

    def active_model_refs(self) -> list:
        """Delegate to _Clients.active_model_refs()."""
        return self._clients.active_model_refs()

    def pointer_item(self, ref: str) -> dict | None:
        """Return {syncId[, s3Key]} from DECODER#{ref}#1 / CURRENT_BUILD, or None."""
        dm_table = self._clients._ddb.Table(f"cms-{self._stage}-decoder-manifest")
        item = dm_table.get_item(
            Key={"pk": f"DECODER#{ref}#1", "sk": "CURRENT_BUILD"}
        ).get("Item")
        if not item:
            return None
        result = {k: item[k] for k in ("syncId", "s3Key") if k in item}
        return result or None

    def s3_head(self, key: str) -> bool:
        """head_object on the flink bucket; 404 → False, any other error raises."""
        from botocore.exceptions import ClientError
        try:
            self._s3.head_object(Bucket=self._get_bucket(), Key=key)
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey"):
                return False
            raise

    def manifest_item_for_sync_id(self, sync_id: str) -> dict | None:
        """Return the MANIFEST DDB item for *sync_id*, or None if absent.

        The MANIFEST item lives at pk=DECODER#{sync_id}#1, sk=MANIFEST and
        carries s3Key (and signalIds).  For unpublished refs (no CURRENT_BUILD
        pointer), pass the expected syncId via ``--expect-snapshot ref=syncId``;
        the preflight then looks up ``DECODER#{syncId}#1/MANIFEST`` directly.
        """
        dm_table = self._clients._ddb.Table(f"cms-{self._stage}-decoder-manifest")
        item = dm_table.get_item(
            Key={"pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST"}
        ).get("Item")
        if not item:
            return None
        return {k: item[k] for k in ("syncId", "s3Key") if k in item} or None

    def all_manifest_builds(self) -> list:
        """Return ``[(sync_id, s3Key)]`` for every MANIFEST item (sk=MANIFEST) in the decoder-manifest table.

        Read-only scan (paginated).  Used for ``car_manifests.json``'s ``history``: the Java drift check re-plans a
        row whose stored ID differs on earlier builds, to tell a car that hasn't synced since its model moved from a
        JAR-caused change (prompt 242).
        """
        dm_table = self._clients._ddb.Table(f"cms-{self._stage}-decoder-manifest")
        out, kwargs = [], {
            "FilterExpression": "sk = :s",
            "ExpressionAttributeValues": {":s": "MANIFEST"},
            "ProjectionExpression": "syncId, s3Key",
        }
        while True:
            page = dm_table.scan(**kwargs)
            out.extend((i["syncId"], i["s3Key"]) for i in page.get("Items", []) if i.get("syncId") and i.get("s3Key"))
            if not page.get("LastEvaluatedKey"):
                return out
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def _pb2(self):
        """Return the compiled decoder_manifest_pb2 module, or None if unavailable."""
        if self._dm_pb2 is not None:
            return self._dm_pb2
        try:
            import decoder_manifest_pb2 as _dm_pb2  # compiled at runtime by main()
        except ImportError:
            return None
        return _dm_pb2

    def s3_get_sync_id(self, key: str) -> str | None:
        """Read S3 object at *key* and return the DecoderManifest.sync_id.

        Returns None if the module cannot be parsed (e.g., proto not compiled).
        """
        info = self.s3_get_manifest(key)
        return (info or {}).get("syncId") or None

    def s3_get_manifest(self, key: str) -> dict | None:
        """Read and parse the manifest object at *key* (``fwe-manifests/<base>/<hash>.bin``).

        Returns ``{"syncId", "signal_ids", "string_ids"}`` (see ``_parse_manifest``), or None
        when the proto module is unavailable.
        """
        dm_pb2 = self._pb2()
        if dm_pb2 is None:
            return None
        body = self._s3.get_object(Bucket=self._get_bucket(), Key=key)["Body"].read()
        return _parse_manifest(body, dm_pb2)

    def running_vins(self) -> set:
        """Return _get_running_vins() | _get_live_vins() (ECS tasks + live-tier roster)."""
        return self._clients._get_running_vins() | self._clients._get_live_vins()


def _parse_manifest(body: bytes, dm_pb2) -> dict:
    """Parse CAN + OBD + custom-decoding signal IDs from one model's manifest object.

    Returns ``{"syncId": str|None, "signal_ids": frozenset, "string_ids": frozenset}``.
    string_ids: every signal whose ``primitive_type`` is STRING (enum value 12).
    Mirrors the counting rule in ``generate_decoder_manifest.write_version_snapshot``.
    """
    _STRING_PRIMITIVE_TYPE = 12  # PrimitiveType.STRING
    m = dm_pb2.DecoderManifest()
    m.ParseFromString(body)
    ids: set = set()
    string_ids: set = set()
    for group in (m.can_signals, m.obd_pid_signals, m.custom_decoding_signals):
        for s in group:
            ids.add(s.signal_id)
            if s.primitive_type == _STRING_PRIMITIVE_TYPE:
                string_ids.add(s.signal_id)
    return {"syncId": m.sync_id or None, "signal_ids": frozenset(ids), "string_ids": frozenset(string_ids)}


def _load_catalog_signal_ids(ddb_client, stage: str) -> frozenset:
    """Scan cms-{stage}-signal-catalog and return all numeric signal IDs."""
    ids: set = set()
    kwargs: dict = {
        "TableName": f"cms-{stage}-signal-catalog",
        "ProjectionExpression": "signal_id",
    }
    while True:
        resp = ddb_client.scan(**kwargs)
        for item in resp.get("Items", []):
            raw = item.get("signal_id")
            if raw is None:
                continue
            # DDB client returns {"N": "271"}; resource API returns Decimal.
            if isinstance(raw, dict) and "N" in raw:
                ids.add(int(raw["N"]))
            elif isinstance(raw, (int, Decimal)):
                ids.add(int(raw))
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return frozenset(ids)


def _scan_campaigns(ddb_client, stage: str) -> list:
    """Scan cms-{stage}-campaigns; return list of items in DDB wire format."""
    items: list = []
    kwargs: dict = {"TableName": f"cms-{stage}-campaigns"}
    while True:
        resp = ddb_client.scan(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return items


def _ddb_item_to_python(item: dict) -> dict:
    """Convert a DDB wire-format item to Python native types via TypeDeserializer."""
    from boto3.dynamodb.types import TypeDeserializer
    d = TypeDeserializer()
    return {k: d.deserialize(v) for k, v in item.items()}


def _str_from_wire(item: dict, key: str) -> str:
    """Extract a string value from a DDB wire-format item."""
    raw = item.get(key, {})
    if isinstance(raw, dict):
        return raw.get("S", "")
    return str(raw) if raw else ""


def _load_fwe_agent_caps() -> dict:
    """Return ``features`` and ``store_and_forward`` sections from fwe_agent.json."""
    from campaign_validation import _agent_config  # cached after first call
    cfg = _agent_config()
    return {
        "features": dict(cfg.get("features", {})),
        "store_and_forward": dict(cfg.get("store_and_forward", {})),
    }


def _scheme_uses_custom_functions(scheme: dict) -> bool:
    """Return True if the scheme has custom functions in condition or upload exprs.

    Parses with an empty manifest set (the grammar then skips manifest membership), so a row that also names a
    signal outside the manifest still shows its custom function in the advisory report.
    """
    # conditionExpression
    expr = scheme.get("conditionExpression")
    if isinstance(expr, str) and expr:
        try:
            tree, _, _, _ = _parse_cond_tree(
                expr, manifest_signal_ids=frozenset(), string_signal_ids=frozenset()
            )
            if _has_custom_fn_in_tree(tree):
                return True
        except Exception:
            pass
    # dataPartitions uploadOptions.expression
    for part in scheme.get("dataPartitions") or []:
        if not isinstance(part, dict):
            continue
        upload = part.get("uploadOptions")
        if not isinstance(upload, dict):
            continue
        u_expr = upload.get("expression")
        if isinstance(u_expr, str) and u_expr:
            try:
                tree, _, _, _ = _parse_cond_tree(
                    u_expr, manifest_signal_ids=frozenset(), string_signal_ids=frozenset()
                )
                if _has_custom_fn_in_tree(tree):
                    return True
            except Exception:
                pass
    return False


def _detect_gated_features(row_python: dict) -> list:
    """Return feature names this row uses; listing is advisory (no exit-code change).

    Detects:
      store_and_forward       — collectionScheme has dataPartitions, or signalOptions
                                references a partition ID.
      custom_function_examples — conditionExpression or uploadOptions.expression
                                uses custom functions.
    named_signal_interface is not yet represented by a stable content key; deferred.
    """
    used: list = []
    scheme = row_python.get("collectionScheme")
    if not isinstance(scheme, dict):
        return used

    # store_and_forward: dataPartitions present, or signalOptions with a dataPartitionId
    if "dataPartitions" in scheme:
        used.append("store_and_forward")
    elif isinstance(scheme.get("signalOptions"), dict):
        for opts in scheme["signalOptions"].values():
            if isinstance(opts, dict) and "dataPartitionId" in opts:
                used.append("store_and_forward")
                break

    # custom_function_examples: custom functions in condition or upload expressions
    if _scheme_uses_custom_functions(scheme):
        used.append("custom_function_examples")

    # named_signal_interface: not yet detected (no stable content key).

    return used


# ---------------------------------------------------------------------------
# DUPLICATE detection (mirrors planForCar's dedup phase)
# ---------------------------------------------------------------------------

def _find_duplicate_losers(running_rows_wire: list) -> list:
    """Return (item_wire, reason_string) for RUNNING rows that would be DUPLICATE.

    Groups RUNNING rows by (campaignName, targetArn).  Within each group of
    more than one row, the row with the lower campaignId wins and the rest are
    losers (DUPLICATE).  Also handles the case where a ``vehicle:{vin}`` row
    and an ``all`` row share a campaignName: the ``all`` row loses for every
    VIN that has a direct vehicle row (mirroring the Java winner rule).
    """
    losers: list = []
    already_loser: set = set()   # id(row)

    # Phase 1: exact same (name, targetArn) → lower campaignId wins.
    by_key: dict = {}
    for row in running_rows_wire:
        name = _str_from_wire(row, "campaignName")
        target = _str_from_wire(row, "targetArn")
        by_key.setdefault((name, target), []).append(row)

    for (name, target), group in by_key.items():
        if len(group) <= 1:
            continue
        sorted_group = sorted(group, key=lambda r: _str_from_wire(r, "campaignId"))
        winner_cid = _str_from_wire(sorted_group[0], "campaignId")
        for r in sorted_group[1:]:
            losers.append((r, f"DUPLICATE: superseded by {winner_cid}"))
            already_loser.add(id(r))

    # Phase 2: vehicle:{vin} row + all row with same name → all loses for that VIN.
    by_name_vins: dict = {}   # name → set of VINs that have a vehicle:{vin} row
    by_name_all: dict = {}    # name → list of surviving all-rows

    for row in running_rows_wire:
        if id(row) in already_loser:
            continue
        name = _str_from_wire(row, "campaignName")
        target = _str_from_wire(row, "targetArn")
        if target.startswith("vehicle:"):
            vin = target[len("vehicle:"):]
            by_name_vins.setdefault(name, set()).add(vin)
        elif target == "all":
            by_name_all.setdefault(name, []).append(row)

    for name, all_row_list in by_name_all.items():
        vins = by_name_vins.get(name, set())
        if not vins:
            continue
        for all_row in all_row_list:
            if id(all_row) not in already_loser:
                losers.append((
                    all_row,
                    "DUPLICATE: superseded by vehicle:{} row for vin(s) {}".format(
                        name, ", ".join(sorted(vins))
                    ),
                ))
                already_loser.add(id(all_row))

    return losers


def run_preflight(
    *,
    stage: str,
    region: str,
    ddb_client,
    s3_client=None,
    cfn_client=None,
    dm_pb2=None,
    manifest_signal_ids: frozenset = None,
    string_signal_ids: frozenset = None,
    out_dir: str = None,
    resolver=None,
    expect_snapshots: list = None,
) -> int:
    """Core preflight logic; injectable for testing.

    Manifest signal IDs come from every ACTIVE model's published object: for each model with a
    usable CURRENT_BUILD pointer (step 4e), the object at its ``s3Key`` is parsed through
    ``resolver.s3_get_manifest`` and its sync ID must equal the pointer's (else the model is
    broken and the run exits 2).  Rows validate against the UNION of every in-use base's IDs.

    If ``manifest_signal_ids`` is provided, no manifest object is parsed for IDs (pass it in
    unit tests to skip proto parsing); ``--out-dir`` then exits 2, since no in-use sync ID is
    known.  ``s3_client``, ``cfn_client`` and ``dm_pb2`` are unused (the resolver reads S3);
    they are accepted for call compatibility.

    ``string_signal_ids`` is the set of STRING-typed signal IDs; it defaults to the union of
    the parsed manifests' STRING IDs, or ``frozenset()`` when ``manifest_signal_ids`` is given.

    ``expect_snapshots`` is a list of ``"REF=SYNCID"`` strings provided via
    ``--expect-snapshot``.  For each entry, the MANIFEST item at
    ``DECODER#<SYNCID>#1/MANIFEST`` is read via ``resolver.manifest_item_for_sync_id``,
    the S3 object is checked via ``resolver.s3_head``, and the parsed sync_id
    is verified via ``resolver.s3_get_sync_id``.  Any missing item, missing
    object, or sync_id mismatch exits 2 with a ``PREFLIGHT FAIL`` line naming
    the ref.

    Returns 0 (clean / warnings only) or 2 (refusals found).
    """
    # ── 1. ACTIVE model snapshot checks + per-model manifest signal IDs ──
    # Check every ACTIVE model's pointer (spec 2026-12-07-retire-cms-fleet-model; no baseline).
    # A usable pointer has a syncId whose base is the ref and a non-blank s3Key; any ACTIVE
    # model without one is listed in no_pointer_models and exits 2 (M22c).
    # Reports: pointer present/missing; MANIFEST item with/without s3Key;
    # object exists; parsed sync_id matches the pointer's.
    # When manifest_signal_ids is not injected, each usable pointer's object is parsed for its
    # signal IDs (spec D3/D4: no legacy single-binary read); an object that is unparseable or
    # parses to another sync ID marks the model broken (exit 2) and contributes no IDs.
    load_manifests = manifest_signal_ids is None
    if load_manifests and resolver is None:
        print("ERROR: no resolver; cannot read ACTIVE models' manifests.", file=sys.stderr)
        return 2
    meridian_ref_checks: list = []  # (model_name, ref, ptr_ok, manifest_found, s3_status, sid_ok)
    no_pointer_models: list = []    # (model_name, ref|None, reason)
    manifests_by_base: dict = {}    # base → {"syncId", "signal_ids", "string_ids"}
    if resolver is not None:
        refs_to_check: list = []
        for model_name, ref in resolver.active_model_refs():
            if ref:
                refs_to_check.append((model_name, ref))
            else:
                no_pointer_models.append((model_name, None, "no decoderManifestRef"))
        for model_name, ref in refs_to_check:
            pi = resolver.pointer_item(ref)
            if pi is None or not pi.get("syncId"):
                meridian_ref_checks.append((model_name, ref, False, None, None, None))
                no_pointer_models.append((model_name, ref, "no CURRENT_BUILD pointer"))
                continue
            sync_id_str = pi.get("syncId", "")
            if _base_name(sync_id_str) != ref:
                meridian_ref_checks.append((model_name, ref, False, None, None, None))
                no_pointer_models.append(
                    (model_name, ref, f"pointer syncId {sync_id_str!r} is not a build of {ref!r}"))
                continue
            # Read the MANIFEST item using the pointer's syncId.
            manifest_item = None
            if sync_id_str and hasattr(resolver, "manifest_item_for_sync_id"):
                manifest_item = resolver.manifest_item_for_sync_id(sync_id_str)
            manifest_found = manifest_item is not None
            # Prefer MANIFEST's s3Key; fall back to pointer's s3Key for legacy pointers.
            s3_key = (manifest_item or {}).get("s3Key") or pi.get("s3Key")
            if not s3_key or not str(s3_key).strip():
                # No s3Key: the pointer is unusable (no legacy path any more).
                meridian_ref_checks.append((model_name, ref, True, manifest_found, None, None))
                no_pointer_models.append((model_name, ref, "no s3Key"))
                continue
            exists = resolver.s3_head(s3_key)
            if not exists:
                meridian_ref_checks.append((model_name, ref, True, manifest_found, "missing", None))
                continue
            sid_ok: bool | None = None
            if load_manifests:
                # Parse the model's object for its signal IDs; its sync ID must equal the pointer's.
                info = resolver.s3_get_manifest(s3_key) if hasattr(resolver, "s3_get_manifest") else None
                if not info or not info.get("syncId"):
                    meridian_ref_checks.append(
                        (model_name, ref, True, manifest_found, "unparseable", None))
                    continue
                sid_ok = info["syncId"] == sync_id_str
                if sid_ok:
                    manifests_by_base[ref] = info
            elif sync_id_str and hasattr(resolver, "s3_get_sync_id"):
                parsed_sid = resolver.s3_get_sync_id(s3_key)
                if parsed_sid is not None:
                    sid_ok = parsed_sid == sync_id_str
            meridian_ref_checks.append((model_name, ref, True, manifest_found, "present", sid_ok))

    _string_signal_ids: frozenset = string_signal_ids if string_signal_ids is not None else frozenset()
    if load_manifests:
        # A row is decodable if its signals are on at least one in-use model (union).
        manifest_signal_ids = frozenset().union(*(m["signal_ids"] for m in manifests_by_base.values()))
        if string_signal_ids is None:
            _string_signal_ids = frozenset().union(
                *(m["string_ids"] for m in manifests_by_base.values()))
    in_use_sync_ids = [manifests_by_base[b]["syncId"] for b in sorted(manifests_by_base)]
    print(f"Preflight: stage={stage} region={region} "
          f"manifests={in_use_sync_ids} manifest_ids={len(manifest_signal_ids)} "
          f"string_ids={len(_string_signal_ids)}")

    # ── 2. Signal catalog ───────────────────────────────────────────────
    catalog_signal_ids = _load_catalog_signal_ids(ddb_client, stage)
    print(f"  Catalog signal IDs: {len(catalog_signal_ids)}")

    retired_ids = _load_retired_ids()
    converted_rows: list = []   # (campaign_id, {retired: canonical}) for RUNNING/template rows

    # ── 3. Campaign rows ────────────────────────────────────────────────
    all_rows_wire = _scan_campaigns(ddb_client, stage)
    print(f"  Campaign rows scanned: {len(all_rows_wire)}")

    # ── 4. Validate each row ────────────────────────────────────────────
    refused: list = []        # (campaign_id, status, target, reasons)
    warnings: list = []       # (campaign_id, status, target, undecodable)
    summary: dict = {}        # key → count
    gated_feature_rows: list = []  # (campaign_id, [feature_names])

    # RUNNING rows that passed content validation — fed into D5 refuse check and DUPLICATE.
    valid_running_rows: list = []
    # Template rows that passed content validation — fed into D5 refuse check.
    valid_template_rows: list = []
    # All RUNNING and template rows — for D5 count totals (spec S7: include every row).
    all_d5_rows: list = []

    for item_wire in all_rows_wire:
        status = _str_from_wire(item_wire, "status")
        target_arn = _str_from_wire(item_wire, "targetArn")
        campaign_id = _str_from_wire(item_wire, "campaignId")
        campaign_name = _str_from_wire(item_wire, "campaignName")
        target = target_arn.split(":")[0]

        # Skip rows that are neither RUNNING nor template.
        is_running = status == "RUNNING"
        is_template = target == "template"

        # Track every RUNNING/template row for D5 count totals.
        if is_running or is_template:
            all_d5_rows.append(item_wire)

        try:
            row_python = _ddb_item_to_python(item_wire)
        except Exception as exc:
            key = f"{status} {target} DESERIALIZE_ERROR"
            summary[key] = summary.get(key, 0) + 1
            if is_running or is_template:
                refused.append((campaign_id or campaign_name, status, target,
                                 [f"DESERIALIZE_ERROR: {exc}"]))
            continue

        # Build the content dict the validator expects.
        content: dict = {}
        for field in ("collectionScheme", "signalsToCollect", "signalsToFetch"):
            if field in row_python:
                content[field] = row_python[field]

        # campaign_name= for S&F name validation: template rows use campaignId as name.
        _name_for_validation = campaign_id if is_template else campaign_name

        result = validate_campaign_content(
            content,
            catalog_signal_ids=catalog_signal_ids,
            manifest_signal_ids=manifest_signal_ids,
            string_signal_ids=_string_signal_ids,
            campaign_name=_name_for_validation,
            retired_signal_ids=retired_ids,
        )
        if is_running or is_template:
            _pinned = _ids_named_outside_collect(content)
            _conv = {
                int(x): retired_ids[int(x)]
                for x in (row_python.get("signalsToCollect") or [])
                if isinstance(x, (int, Decimal)) and int(x) in retired_ids
                and int(x) not in _pinned
                and int(x) not in manifest_signal_ids and retired_ids[int(x)] in manifest_signal_ids
            }
            if _conv:
                converted_rows.append((campaign_id or campaign_name, _conv))

        # Gated-feature detection (advisory — does not change exit code).
        gated = _detect_gated_features(row_python)
        if gated:
            gated_feature_rows.append((campaign_id or campaign_name, gated))

        error_codes = [code for code, _ in result.errors]
        undec = result.undecodable_signals
        dups = result.duplicate_signals

        key = (f"{status} {target} "
               + ("REFUSED " + " ".join(sorted(error_codes)) if error_codes else "ok")
               + f" undec={len(undec)} dup={len(dups)}")
        summary[key] = summary.get(key, 0) + 1

        if error_codes and (is_running or is_template):
            reasons = [f"{code}: {msg}" for code, msg in result.errors]
            refused.append((campaign_id or campaign_name, status, target, reasons))
        elif undec and (is_running or is_template):
            warnings.append((campaign_id or campaign_name, status, target, undec))

        # Track RUNNING/template rows that passed content validation for later checks.
        if is_running and not error_codes:
            valid_running_rows.append(item_wire)
        elif is_template and not error_codes:
            valid_template_rows.append(item_wire)

    # ── 4b. D5 legacy decoderManifestId check (replaces stage-1 MANIFEST_MISMATCH) ──
    # Spec D2/D5: decoderManifestId absent → cross-model, sent (no baseline value is exempt).
    # Any other value without restrictToDecoderManifest → LEGACY_MANIFEST_ID.
    # Count across ALL RUNNING and template rows (not only content-valid ones).
    # Refuse only content-valid rows to avoid double-refusing rows already refused in 4a.
    legacy_id_counts: dict = {}   # {value: {"sent": n, "pinned": n, "LEGACY_MANIFEST_ID": n}}

    def _d5_verdict(iw: dict) -> tuple:
        dm = _str_from_wire(iw, "decoderManifestId")
        restr = _str_from_wire(iw, "restrictToDecoderManifest")
        v = dm or "(absent)"
        if not dm:
            verd = "sent"
        elif restr:
            verd = "pinned"
        else:
            verd = "LEGACY_MANIFEST_ID"
        return dm, v, verd

    for item_wire in all_d5_rows:
        _, value, verdict = _d5_verdict(item_wire)
        legacy_id_counts.setdefault(value, {})
        legacy_id_counts[value][verdict] = legacy_id_counts[value].get(verdict, 0) + 1

    mm_ok_running: list = []
    for item_wire in valid_running_rows + valid_template_rows:
        dm_id, value, verdict = _d5_verdict(item_wire)
        row_is_running = _str_from_wire(item_wire, "status") == "RUNNING"
        # Templates with a legacy ID are refused like RUNNING rows; they would be refused
        # when launched (the docstring's exit code 2 covers templates).
        row_is_template = _str_from_wire(item_wire, "targetArn").startswith("template:")
        if verdict == "LEGACY_MANIFEST_ID" and (row_is_running or row_is_template):
            cid = (_str_from_wire(item_wire, "campaignId")
                   or _str_from_wire(item_wire, "campaignName"))
            st = _str_from_wire(item_wire, "status")
            tgt = _str_from_wire(item_wire, "targetArn").split(":")[0]
            refused.append((cid, st, tgt,
                            [f"LEGACY_MANIFEST_ID: {dm_id!r}; remove it, or set restrictToDecoderManifest"]))
            key = f"{st} {tgt} LEGACY_MANIFEST_ID"
            summary[key] = summary.get(key, 0) + 1
        elif row_is_running:
            mm_ok_running.append(item_wire)

    # ── 4c. DUPLICATE (RUNNING rows that passed both content and manifest) ──
    for item_wire, reason in _find_duplicate_losers(mm_ok_running):
        cid = (_str_from_wire(item_wire, "campaignId")
               or _str_from_wire(item_wire, "campaignName"))
        status = _str_from_wire(item_wire, "status")
        target = _str_from_wire(item_wire, "targetArn").split(":")[0]
        refused.append((cid, status, target, [reason]))
        key = f"{status} {target} DUPLICATE"
        summary[key] = summary.get(key, 0) + 1

    # ── 4d. Per-car D2 resolution (spec D2; requires resolver) ─────────
    car_resolutions: list = []
    if resolver is not None:
        # VINs from vehicle:{VIN} RUNNING rows.
        _campaign_vins = {
            arn[len("vehicle:"):]
            for item_wire in all_rows_wire
            for arn in [_str_from_wire(item_wire, "targetArn")]
            if _str_from_wire(item_wire, "status") == "RUNNING"
               and arn.startswith("vehicle:") and arn[len("vehicle:"):]
        }
        # Union with VINs from running ECS tasks + live tier (covers all-row targets).
        running_vins = sorted(_campaign_vins | set(resolver.running_vins()))
        if running_vins:
            vehicle_models = resolver.vehicle_model_names(running_vins)
            active_refs = dict(resolver.active_model_refs())
            # Fetch pointer items for every unique ACTIVE ref
            unique_refs = {ref for ref in active_refs.values() if ref}
            pointer_items = {ref: resolver.pointer_item(ref) for ref in unique_refs}
            for vin in running_vins:
                model_name = vehicle_models.get(vin)
                ref_for_vin = active_refs.get(model_name) if model_name else None
                resolved_sync_id, unresolved_reason = _resolve_car_d2(
                    model_name, active_refs, pointer_items
                )
                car_resolutions.append({
                    "vin": vin,
                    "modelManifestName": model_name or "",
                    "targetRef": ref_for_vin or "",
                    "resolvedSyncId": resolved_sync_id or "",
                    "unresolvedReason": unresolved_reason or "",
                })

    # ── 4e. ACTIVE model snapshot checks run in step 1 (they supply the manifest signal IDs) ──

    # ── 4f. Explicit snapshot checks (--expect-snapshot ref=syncId) ──────
    # For refs that have no CURRENT_BUILD pointer (e.g., after --snapshot-only),
    # the caller provides the expected syncId directly.  For each entry:
    #   1. manifest_item_for_sync_id(syncId) → MANIFEST item present?
    #   2. s3_head(s3Key) → object present?
    #   3. s3_get_sync_id(s3Key) == syncId → sync_id matches?
    # Any failure → collected in explicit_snapshot_fails → exit 2.
    explicit_snapshot_results: list = []  # (ref, sync_id, s3_key_or_none, s3_status, sid_ok_or_none)
    if expect_snapshots and resolver is not None:
        for entry in expect_snapshots:
            ref_name, sep, sync_id_exp = entry.partition("=")
            if not sep or not ref_name or not sync_id_exp:
                # malformed: no "=", empty REF side, or empty SYNCID side
                explicit_snapshot_results.append((ref_name or entry, sync_id_exp, None, "malformed", None))
                continue
            if _base_name(sync_id_exp) != ref_name:
                # S1: sync_id's base name must equal REF
                explicit_snapshot_results.append((ref_name, sync_id_exp, None, "base-mismatch", None))
                continue
            manifest_item = None
            if hasattr(resolver, "manifest_item_for_sync_id"):
                manifest_item = resolver.manifest_item_for_sync_id(sync_id_exp)
            if manifest_item is None:
                explicit_snapshot_results.append((ref_name, sync_id_exp, None, "no-manifest", None))
                continue
            s3_key_exp = manifest_item.get("s3Key")
            if not s3_key_exp:
                explicit_snapshot_results.append((ref_name, sync_id_exp, None, "no-s3key", None))
                continue
            exists_exp = resolver.s3_head(s3_key_exp) if hasattr(resolver, "s3_head") else None
            if not exists_exp:
                explicit_snapshot_results.append((ref_name, sync_id_exp, s3_key_exp, "missing", None))
                continue
            sid_ok_exp: bool | None = None
            if hasattr(resolver, "s3_get_sync_id"):
                parsed_exp = resolver.s3_get_sync_id(s3_key_exp)
                if parsed_exp is not None:
                    sid_ok_exp = parsed_exp == sync_id_exp
            explicit_snapshot_results.append((ref_name, sync_id_exp, s3_key_exp, "present", sid_ok_exp))

    # ── 5. Print summary ────────────────────────────────────────────────
    print()
    print("Summary (count status target verdict undec dup):")
    for key in sorted(summary):
        print(f"  {summary[key]:3d}  {key}")

    print(f"\nRetired signal IDs converted to canonicals (VSS D10): "
          f"{len(converted_rows)} RUNNING row(s) or template(s)")
    for cid, conv in converted_rows[:20]:
        pairs = ", ".join(f"{k}->{v}" for k, v in sorted(conv.items()))
        print(f"  {cid}: {pairs}")
    if len(converted_rows) > 20:
        print(f"  ... {len(converted_rows) - 20} more")

    if legacy_id_counts:
        print(f"\nLegacy decoderManifestId values (D5):")
        for value in sorted(legacy_id_counts):
            verdicts = legacy_id_counts[value]
            verdict_str = " | ".join(f"{v}={n}" for v, n in sorted(verdicts.items()))
            print(f"  {value!r}: {verdict_str}")

    if car_resolutions:
        n_unresolved = sum(1 for r in car_resolutions if not r["resolvedSyncId"])
        n_resolved = len(car_resolutions) - n_unresolved
        print(f"\nPer-car D2 resolution ({len(car_resolutions)} car(s)):")
        for r in car_resolutions:
            ur = f"  unresolved={r['unresolvedReason']}" if r["unresolvedReason"] else ""
            print(f"  {r['vin']}  model={r['modelManifestName'] or '(none)'}  "
                  f"ref={r['targetRef'] or '(none)'}  sync={r['resolvedSyncId'] or '(unresolved)'}{ur}")
        parts = [f"{len(car_resolutions)} cars", f"{n_resolved} on a model manifest"]
        if n_unresolved:
            parts.append(f"{n_unresolved} unresolved")
        print(f"  resolution: {', '.join(parts)}")

    if meridian_ref_checks:
        print(f"\nACTIVE model snapshot checks ({len(meridian_ref_checks)} ref(s)):")
        for model_name, ref, ptr_ok, manifest_found, s3_status, sid_ok in meridian_ref_checks:
            if not ptr_ok:
                print(f"  {model_name} ref={ref}: pointer MISSING")
            elif s3_status is None:
                mf = "MANIFEST found" if manifest_found else "no MANIFEST"
                print(f"  {model_name} ref={ref}: pointer OK  {mf}  no s3Key — UNUSABLE")
            elif s3_status == "missing":
                mf = "MANIFEST found" if manifest_found else "no MANIFEST"
                print(f"  {model_name} ref={ref}: pointer OK  {mf}  object=missing")
            elif s3_status == "unparseable":
                mf = "MANIFEST found" if manifest_found else "no MANIFEST"
                print(f"  {model_name} ref={ref}: pointer OK  {mf}  object=present  sync_id=UNPARSEABLE")
            elif s3_status == "present":
                mf = "MANIFEST found" if manifest_found else "no MANIFEST"
                if sid_ok is None:
                    print(f"  {model_name} ref={ref}: pointer OK  {mf}  object=present  sync_id=unchecked")
                elif sid_ok:
                    print(f"  {model_name} ref={ref}: pointer OK  {mf}  object=present  sync_id=matches")
                else:
                    print(f"  {model_name} ref={ref}: pointer OK  {mf}  object=present  sync_id=MISMATCH")

    if explicit_snapshot_results:
        print(f"\n--expect-snapshot checks ({len(explicit_snapshot_results)} ref(s)):")
        for ref_name, sync_id_e, s3_key_e, s3_st, sid_ok_e in explicit_snapshot_results:
            if s3_st == "no-manifest":
                print(f"  ref={ref_name} syncId={sync_id_e}: MANIFEST absent")
            elif s3_st == "no-s3key":
                print(f"  ref={ref_name} syncId={sync_id_e}: MANIFEST found, no s3Key")
            elif s3_st == "missing":
                print(f"  ref={ref_name} syncId={sync_id_e}: MANIFEST found  object=missing")
            elif s3_st == "malformed":
                print(f"  entry={ref_name!r}: malformed (no '=' or empty side)")
            elif s3_st == "base-mismatch":
                print(f"  ref={ref_name} syncId={sync_id_e}: base name {_base_name(sync_id_e)!r} != ref")
            elif s3_st == "present":
                if sid_ok_e is None:
                    print(f"  ref={ref_name} syncId={sync_id_e}: MANIFEST found  object=present  sync_id=unchecked")
                elif sid_ok_e:
                    print(f"  ref={ref_name} syncId={sync_id_e}: MANIFEST found  object=present  sync_id=matches")
                else:
                    print(f"  ref={ref_name} syncId={sync_id_e}: MANIFEST found  object=present  sync_id=MISMATCH")

    if gated_feature_rows:
        print(f"\nGated-feature usage ({len(gated_feature_rows)} row(s)):")
        for cid, feat_list in gated_feature_rows:
            print(f"  {cid}: {', '.join(sorted(feat_list))}")

    if warnings:
        print(f"\nUndecodable-signal warnings ({len(warnings)} RUNNING/template rows):")
        for cid, st, tgt, undec in warnings:
            print(f"  {st} {tgt} {cid}: {len(undec)} undecodable signal(s) {undec[:5]}"
                  + (" ..." if len(undec) > 5 else ""))

    if refused:
        print(f"\nREFUSED rows ({len(refused)} RUNNING rows or templates would be NOT_SENT):")
        for cid, st, tgt, reasons in refused:
            print(f"  {st} {tgt} {cid}:")
            for r in reasons:
                print(f"    {r}")

    # ── 6. Write Java-side artifacts ────────────────────────────────────
    if out_dir:
        # Without a parsed in-use manifest there is no sync ID for the Java drift check's first
        # token.  Exit non-zero before creating any file so the caller knows the out-dir
        # artefacts are absent.
        if not manifests_by_base:
            print(
                "ERROR: no in-use manifest sync ID (no ACTIVE model's object was parsed);"
                " cannot write manifest_ids.txt with a sync-ID prefix.",
                file=sys.stderr,
            )
            return 2

        os.makedirs(out_dir, exist_ok=True)
        rows_path = os.path.join(out_dir, "rows.json")
        ids_path = os.path.join(out_dir, "manifest_ids.txt")
        by_base_path = os.path.join(out_dir, "manifest_ids_by_base.json")
        sids_path = os.path.join(out_dir, "string_ids.txt")
        features_path = os.path.join(out_dir, "features.json")

        with open(rows_path, "w") as f:
            json.dump({"Items": all_rows_wire}, f, indent=2, cls=_JsonEncoder)
        print(f"\nWrote {rows_path}")

        # First token: a sync ID, which the Java drift check requires (it fails without it); the
        # Java test reads one sync ID only, so it is the first in-use base's.  The rest is the
        # UNION of every in-use base's signal IDs (per-base sets in manifest_ids_by_base.json).
        ids_line = in_use_sync_ids[0] + " " + " ".join(str(i) for i in sorted(manifest_signal_ids))
        with open(ids_path, "w") as f:
            f.write(ids_line + "\n")
        print(f"Wrote {ids_path}")

        with open(by_base_path, "w") as f:
            json.dump({b: sorted(manifests_by_base[b]["signal_ids"]) for b in sorted(manifests_by_base)},
                      f, indent=2)
        print(f"Wrote {by_base_path}")

        sids_str = " ".join(str(i) for i in sorted(_string_signal_ids))
        with open(sids_path, "w") as f:
            f.write(sids_str + "\n")
        print(f"Wrote {sids_path}")

        with open(features_path, "w") as f:
            json.dump(_load_fwe_agent_caps(), f, indent=2)
        print(f"Wrote {features_path}")

        # Per-car manifests for the Java drift check (prompt 242): each car syncs against its own model's
        # manifest, and the scheme sync ID hashes that manifest's sync ID, so the check must plan each car
        # with its own base, never one shared manifest.  cars: {vin: resolved sync ID, or null if unresolved}.
        # history: every published build the table still has (any base), parsed from its object; a build whose
        # object is gone or unparseable is left out (the Java check then reports the row as drift, fail closed).
        history: dict = {}
        h_total = 0
        if hasattr(resolver, "all_manifest_builds"):
            for h_sync_id, h_key in resolver.all_manifest_builds():
                h_total += 1
                if not resolver.s3_head(h_key):
                    continue
                h_info = resolver.s3_get_manifest(h_key)
                if h_info and h_info.get("syncId") == h_sync_id:
                    history[h_sync_id] = {"signal_ids": sorted(h_info["signal_ids"]),
                                          "string_ids": sorted(h_info["string_ids"])}
        car_manifests_path = os.path.join(out_dir, "car_manifests.json")
        with open(car_manifests_path, "w") as f:
            json.dump({
                "manifests": {
                    b: {
                        "syncId": manifests_by_base[b]["syncId"],
                        "signal_ids": sorted(manifests_by_base[b]["signal_ids"]),
                        "string_ids": sorted(manifests_by_base[b]["string_ids"]),
                    }
                    for b in sorted(manifests_by_base)
                },
                "cars": {r["vin"]: (r["resolvedSyncId"] or None) for r in car_resolutions},
                "history": {k: history[k] for k in sorted(history)},
            }, f, indent=2)
        print(f"Wrote {car_manifests_path} (history: {len(history)} of {h_total} MANIFEST items;"
              f" {h_total - len(history)} skipped: object gone or sync ID mismatch)")

        abs_rows = os.path.abspath(rows_path)
        abs_ids = os.path.abspath(ids_path)
        abs_sids = os.path.abspath(sids_path)
        abs_feat = os.path.abspath(features_path)
        abs_cars = os.path.abspath(car_manifests_path)
        print(f"\nJava check command (from repo root):")
        print(
            f"  cd modules/flink && "
            f"LIVE_ROWS_FILE={abs_rows} "
            f"LIVE_MANIFEST_IDS_FILE={abs_ids} "
            f"LIVE_STRING_IDS_FILE={abs_sids} "
            f"LIVE_FEATURES_FILE={abs_feat} "
            f"LIVE_CAR_MANIFESTS_FILE={abs_cars} \\"
        )
        print(f"    mvn -o -q test "
              f"-Dtest=CampaignSchemeValidatorLiveRowsTest -DfailIfNoTests=false")
        print("  Add LIVE_APP_PROPERTIES_FILE=<aws kinesisanalyticsv2 describe-application --output json> to take the"
              " features from the deployed processor's property map instead of fwe_agent.json.")

    # ── 7. Exit code ────────────────────────────────────────────────────
    if no_pointer_models:
        print(f"\nPREFLIGHT FAIL: {len(no_pointer_models)} ACTIVE model(s) without a usable pointer: "
              + ", ".join(f"{m} ({r or '(no ref)'}: {why})" for m, r, why in no_pointer_models))
        return 2
    # A published pointer whose object is missing, unparseable, or parses to another sync_id is a broken build: every
    # car on that ref SKIPs its sync (spec D2), so the preflight refuses rather than advising.
    broken = [(m, r) for m, r, ptr_ok, _mf, s3_status, sid_ok in meridian_ref_checks
              if ptr_ok and (s3_status in ("missing", "unparseable") or sid_ok is False)]
    if broken:
        print(f"\nPREFLIGHT FAIL: {len(broken)} published pointer(s) name a missing or mismatched object: "
              + ", ".join(f"{m} ({r})" for m, r in broken))
        return 2
    # --expect-snapshot: missing MANIFEST item, missing object, sync_id mismatch,
    # no s3Key, malformed entry, base name mismatch, or unparseable sync_id.
    explicit_snap_fails = [
        (r, s, st, sok) for r, s, _, st, sok in explicit_snapshot_results
        if st in ("no-manifest", "missing", "no-s3key", "malformed", "base-mismatch")
        or (st == "present" and sok is not True)
    ]
    if explicit_snap_fails:
        for ref_name, sync_id_e, st_e, sok_e in explicit_snap_fails:
            if st_e == "no-manifest":
                reason_e = f"MANIFEST item absent for syncId {sync_id_e!r}"
            elif st_e == "no-s3key":
                reason_e = "MANIFEST item has no s3Key"
            elif st_e == "missing":
                reason_e = "object not found"
            elif st_e == "malformed":
                reason_e = "malformed entry (no '=' or empty side)"
            elif st_e == "base-mismatch":
                reason_e = f"sync_id base name {_base_name(sync_id_e)!r} does not equal ref {ref_name!r}"
            elif sok_e is None:
                reason_e = "sync_id could not be parsed"
            else:
                reason_e = "sync_id mismatch"
            print(f"\nPREFLIGHT FAIL: --expect-snapshot ref={ref_name}: {reason_e}")
        return 2
    if refused:
        print(f"\nPREFLIGHT FAIL: {len(refused)} RUNNING row(s) or template(s) would be refused.")
        return 2
    if warnings:
        print(f"\nPREFLIGHT PASS (with {len(warnings)} undecodable-signal warning(s)).")
    else:
        print("\nPREFLIGHT PASS: 0 refused, 0 undecodable warnings.")
    return 0


# ---------------------------------------------------------------------------
# JSON encoder (handles Decimal from DDB wire format)
# ---------------------------------------------------------------------------

class _JsonEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, Decimal):
            return str(obj)
        return super().default(obj)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--profile", default=os.environ.get("AWS_PROFILE", "default"))
    p.add_argument(
        "--stage",
        default=os.environ.get("DEPLOYMENT_STAGE") or None,
        help="Deployment stage (e.g. staging). Required; no silent default.",
    )
    p.add_argument(
        "--region",
        default=os.environ.get("AWS_REGION") or None,
        help="AWS region. Required; no silent default.",
    )
    p.add_argument(
        "--out-dir",
        default=None,
        metavar="DIR",
        help="Write rows.json and manifest_ids.txt here for the Java validator.",
    )
    p.add_argument(
        "--expect-snapshot",
        dest="expect_snapshot",
        action="append",
        metavar="REF=SYNCID",
        default=None,
        help=(
            "Check that the MANIFEST item and S3 object for SYNCID are present and "
            "match.  Use for refs that have no CURRENT_BUILD pointer (e.g., after a "
            "--snapshot-only step).  Repeatable.  "
            "Format: REF=SYNCID e.g. meridian-azimuth-v1=meridian-azimuth-v1@abc123def456.  "
            "Missing item, missing object, or sync_id mismatch exits 2."
        ),
    )
    args = p.parse_args(argv)

    if not args.stage:
        p.error("--stage is required (no silent default); e.g. --stage staging")
    if not args.region:
        p.error("--region is required (no silent default); e.g. --region us-west-2")

    import boto3
    import readonly_guard as _rg  # noqa: E402  (lazy — only needed in main)
    import fwe_manifest_move_guard_clients as _guard_mods  # noqa: E402

    # Build guard clients (installs session-scoped read-only guard on the guard session;
    # never calls install_process_guard() so the preflight session remains independent).
    guard_clients = _guard_mods.build_clients(args)

    # Create the preflight's own boto3 session and install a read-only guard on it.
    session = boto3.Session(profile_name=args.profile)
    _rg.install(session)
    ddb_client = session.client("dynamodb", region_name=args.region)
    s3_client = session.client("s3", region_name=args.region)
    cfn_client = session.client("cloudformation", region_name=args.region)

    # Build the per-car D2 resolver adapter
    resolver = _PreflightResolverAdapter(guard_clients, s3_client, cfn_client, args.stage)

    # Compile proto at runtime; tempdir is kept for the process lifetime.
    proto_src = os.path.join(
        _REPO_ROOT, "modules", "fwe-decode", "src", "main", "proto", "decoder_manifest.proto"
    )
    if not os.path.exists(proto_src):
        print(f"ERROR: proto source not found: {proto_src}", file=sys.stderr)
        return 1
    _tmpdir = tempfile.mkdtemp(prefix="fwe_preflight_pb2_")
    proto_dir = os.path.dirname(proto_src)
    subprocess.check_call([
        "protoc",
        f"--python_out={_tmpdir}",
        f"--proto_path={proto_dir}",
        proto_src,
    ])
    sys.path.insert(0, _tmpdir)
    import decoder_manifest_pb2 as dm_pb2  # noqa: E402
    resolver._dm_pb2 = dm_pb2  # parses each ACTIVE model's manifest object

    return run_preflight(
        stage=args.stage,
        region=args.region,
        ddb_client=ddb_client,
        s3_client=s3_client,
        cfn_client=cfn_client,
        dm_pb2=dm_pb2,
        out_dir=args.out_dir,
        resolver=resolver,
        expect_snapshots=args.expect_snapshot,
    )


if __name__ == "__main__":
    sys.exit(main())
