#!/usr/bin/env python3
"""
Build one model's FWE DecoderManifest protobuf, upload it content-addressed to S3 and publish its pointer.

What this produces
------------------
A FleetWise `DecoderManifest` protobuf, serialized to bytes, containing:

1. All CAN signals in the `DECODER#<name>#1` partition of the `cms-<stage>-decoder-manifest` DDB table
   (the authoritative source). These use
   `interface_id="1"` (the CAN network interface defined in FWE's
   static config).

2. 9 `CustomDecodingSignal` entries for `Vehicle.ECU1.DTC_INFO` through
   `Vehicle.ECU9.DTC_INFO`, each:
     - `interface_id="UDS_DTC"` (matches the exampleUDSInterface entry
       that `simulation_stack.py` / `simulation_lambda.py` inject into
       FWE's static config in CP6)
     - `custom_decoding_id="ECU<N>"` (the ECU name — FWE passes this
       to the UDS interface when it fires a DTC_QUERY for this signal)
     - `primitive_type=STRING` (DTC responses come back as a JSON
       envelope string that `FWTelemetryProcessor` parses in CP5)
     - Signal IDs 901-909 — above the CAN signal range (IDs up to 323
       since the frame-457 fault/status signals) so there's no collision risk.

3. The custom-decoding rows seeded in the same DDB table other than the
   9 DTC_INFO signals (`load_custom_signals_from_ddb`), for example
   `Vehicle.MultiRisingEdgeTrigger` (324, interface `NAMED_SIGNAL`, seeded by
   `deployment/scripts/seed_diag_fault_signals.py`).

Every manifest is named with ``--manifest <name>`` (required; there is no default or baseline manifest, spec
2026-12-07-retire-cms-fleet-model D4) and built from the ``DECODER#<name>#1`` rows. The binary is uploaded
content-addressed to
`s3://cms-<stage>-flink-flinkjarbucketd8dc3634-<suffix>/fwe-manifests/<name>/<hash12>.bin`
(``content_key``), and the ``DECODER#<name>#1`` / ``CURRENT_BUILD`` pointer (``syncId``, ``s3Key``) names it.
The `CampaignSyncProcessor` Flink app resolves a car's model to its manifest's pointer, reads the object the
pointer's ``s3Key`` names and publishes it via MQTT to each FWE agent on checkin (topic
`cms/fleetwise/vehicles/{vin}/decoder_manifests`).

Usage (system python3: the Homebrew protoc emits protobuf 6 gencode)
-----
    python3 deployment/scripts/generate_decoder_manifest.py --stage staging --region us-west-2 --manifest <name> --dry-run
    python3 deployment/scripts/generate_decoder_manifest.py --stage staging --region us-west-2 --manifest <name> --check <file.bin>
    python3 deployment/scripts/generate_decoder_manifest.py --stage staging --region us-west-2 --manifest <name> --snapshot-only
    python3 deployment/scripts/generate_decoder_manifest.py --stage staging --region us-west-2 --manifest <name> --publish-pointer
    python3 deployment/scripts/generate_decoder_manifest.py --stage staging --region us-west-2 --manifest <name> --unpublish

The binary's sync_id is ``<name>@<12 hex of SHA-256 of the manifest without sync_id, then the name snapshot>``
(spec 2026-12-01-fwe-campaign-sync-correctness D6; the name snapshot is in the hash since spec
2026-12-07-vss-6-1-signal-alignment D6, so a rename always gets a new sync ID). ``--snapshot-only`` writes the
version's DDB snapshot and the content-addressed object and leaves the pointer alone; ``--publish-pointer`` also runs
the move guard and moves the pointer; ``--rollback`` points it at an earlier snapshot; ``--unpublish`` deletes it,
refused while any ACTIVE model in ``cms-<stage>-model-manifest`` names the manifest (spec D6).

Environment variables
---------------------
    DEPLOYMENT_STAGE    used as --stage when set; there is no default stage
    AWS_PROFILE         defaults to 'default'
    AWS_REGION          used as --region when set; there is no default region
    DRY_RUN             if set ('1'/'true'), writes output to
                        ./DecoderManifest.bin locally but does not upload
                        to S3. Useful for diffing.

Rollback
--------
``--rollback <syncId>`` moves the pointer back to an earlier version whose MANIFEST snapshot and
``fwe-manifests/`` object still exist (both are kept: objects are content-addressed and never overwritten).
Remove or restore the decoder rows the change seeded, so the next build doesn't publish the change again.
"""

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time


# Matches the decoderManifestVersion the CMS seeders write (the "#1" in DECODER#<name>#1).
DECODER_VERSION = "1"

# UDS-DTC interface — must match the interfaceId we put into FWE's static
# config in CP6 (deployment/stacks/simulation_stack.py) and the one our
# UDS responder binds to in CP2 (services/simulation/uds_dtc_responder.py).
UDS_INTERFACE_ID = "UDS_DTC"

# 9 virtual ECUs. These names match the ECU groupings in the handoff
# (ECU_BRAKE, ECU_ENGINE, ECU_POWERTRAIN, ECU_PCM, ECU_COMM,
# ECU_BATTERY_HV, ECU_BATTERY_12V, ECU_EVAP, ECU_BODY). We use ECU1..ECU9
# as generic slots; the mapping from DTC prefix → ECU is done at runtime
# in CP8 (simulation_lambda.py) when it builds UDS_DTC_MAP.
UDS_ECU_FQNS = [f"Vehicle.ECU{i}.DTC_INFO" for i in range(1, 10)]

# Signal IDs for the 9 DTC_INFO signals. Chosen as 901..909 — well above
# the CAN signal ID range (up to 323) so there's no collision now
# or after future CAN signal additions.
UDS_SIGNAL_IDS = list(range(901, 910))

# Decoder-row types in cms-<stage>-decoder-manifest. Only CAN rows carry a compressed
# CAN payload; custom-decoding rows (e.g. Vehicle.MultiRisingEdgeTrigger, seeded by
# seed_diag_fault_signals.py) are read by load_custom_signals_from_ddb().
CAN_DECODER_TYPE = "CAN_SIGNAL_DECODER"
CUSTOM_DECODER_TYPE = "CUSTOM_DECODING_SIGNAL"

# PrimitiveType enum value for STRING — matches decoder_manifest.proto:
#   enum PrimitiveType { ... STRING = 12; }
# Used in write_version_snapshot to identify STRING-typed signals without
# importing decoder_manifest_pb2 at module level.
_PTYPE_STRING = 12

# T3.1: Mapping from SOME/IP dataType strings (as stored in DDB by seed_edge_interface_signals)
# to PrimitiveType enum integer values (decoder_manifest.proto enum PrimitiveType).
_SOMEIP_PTYPE_MAP: dict = {
    "BOOLEAN": 1,   # BOOL
    "INT32":   8,   # INT32
    "INT64":   9,   # INT64
    "FLOAT":   10,  # FLOAT32
    "DOUBLE":  11,  # FLOAT64
    "STRING":  12,  # STRING
}


# ---------------------------------------------------------------------------
# 2c stubs: exception classes and generator pointer functions (T1.4b-2)
# ---------------------------------------------------------------------------

class GuardRefused(Exception):
    """Raised when the move guard returns STOP and a pointer write is attempted."""


class PointerRaced(Exception):
    """Raised when a conditional pointer write fails due to a concurrent update."""


class _NotProvided:
    """Sentinel distinguishing 'caller did not supply expected_sync_id' from 'caller passed None'."""


_NOT_PROVIDED = _NotProvided()


class ObjectConflict(Exception):
    """Raised when content-addressed upload finds a different object at the same key."""


def content_key(sync_id: str) -> str:
    """Return the S3 key for a sync_id: fwe-manifests/{base}/{hash12}.bin (no @).

    Splits at the LAST '@'; raises ValueError if there is no '@', the base is
    empty or contains '/', or the hash part is not exactly 12 lower-case hex
    characters.
    """
    import re as _re
    if "@" not in sync_id:
        raise ValueError(f"sync_id has no '@': {sync_id!r}")
    base, hash12 = sync_id.rsplit("@", 1)
    if not base:
        raise ValueError(f"sync_id has empty base: {sync_id!r}")
    if "/" in base:
        raise ValueError(f"sync_id base contains '/': {sync_id!r}")
    # Manifest base names are [A-Za-z0-9._-] and never a dot-only segment (security review g2 Suggestion).
    if not _re.fullmatch(r"[A-Za-z0-9._-]+", base) or set(base) <= {"."}:
        raise ValueError(f"sync_id base has characters outside [A-Za-z0-9._-]: {sync_id!r}")
    if not _re.fullmatch(r"[0-9a-f]{12}", hash12):
        raise ValueError(f"hash part is not 12 lower-case hex chars: {hash12!r}")
    return f"fwe-manifests/{base}/{hash12}.bin"


def upload_content_addressed(s3, bucket: str, key: str, data: bytes) -> str:
    """Write data at key with IfNoneMatch='*'; return 'written' or 'exists-equal'.

    412 PreconditionFailed: read the object; equal bytes → 'exists-equal', else
    raise ObjectConflict.  409 ConditionalRequestConflict: retry once through
    the same 412 branch (both attempts carry IfNoneMatch='*').
    """
    from botocore.exceptions import ClientError
    for _attempt in range(2):
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=data, IfNoneMatch="*")
            return "written"
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code == "ConditionalRequestConflict" and _attempt == 0:
                # 409: retry once through the same loop iteration (412 handled next)
                continue
            if code == "PreconditionFailed":
                # 412: object already exists; compare bytes
                existing = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
                if existing == data:
                    return "exists-equal"
                raise ObjectConflict(
                    f"content mismatch at {key!r}: existing bytes differ from new data"
                ) from exc
            raise
    # Unreachable: loop always returns or raises
    raise RuntimeError("unexpected loop exit in upload_content_addressed")  # pragma: no cover


def _parse_proto_sync_id(data: bytes) -> "str | None":
    """Extract sync_id (field 1, wire type 2) from a serialized DecoderManifest protobuf.

    Handles single-byte tag and length varints only — sufficient for real sync_ids
    (< 128 chars) and for all test fixtures.  Returns None if field 1 is not found.
    """
    i = 0
    while i < len(data):
        b = data[i]
        i += 1
        field_num = b >> 3
        wire_type = b & 0x7
        if field_num == 1 and wire_type == 2:
            # sync_id: length-delimited string
            if i >= len(data):
                return None
            length = data[i]
            i += 1
            if i + length > len(data):
                return None
            return data[i:i + length].decode("utf-8", errors="replace")
        # Skip remaining wire types so we can keep scanning
        if wire_type == 2:          # length-delimited
            if i >= len(data):
                break
            length = data[i]
            i += 1 + length
        elif wire_type == 0:        # varint
            while i < len(data) and data[i] & 0x80:
                i += 1
            i += 1
        elif wire_type == 1:        # 64-bit
            i += 8
        elif wire_type == 5:        # 32-bit
            i += 4
        else:
            break
    return None


def publish_pointer(table, base: str, sync_id: str, s3_key: str, guard, updated_by: str = "publish", *,
                    s3, bucket: str, expected_sync_id=_NOT_PROVIDED):
    """Publish CURRENT_BUILD pointer; raises GuardRefused when guard.verdict != 'PASS'.

    Pre-flight validation (each raises ValueError, zero writes):
    - MANIFEST item must exist for sync_id
    - sync_id base (before last '@') must equal base
    - MANIFEST's decoderManifestName must equal base
    - s3_key must equal MANIFEST's s3Key
    - S3 object at s3_key must exist (403 treated as missing)
    - Parsed sync_id of that object must equal sync_id

    W7: pass expected_sync_id (read before the guard) to detect pointer races spanning the guard.
    First publish uses attribute_not_exists(pk); subsequent publishes use syncId = :expected.
    A lost race raises PointerRaced.
    """
    from botocore.exceptions import ClientError
    if guard.verdict != "PASS":
        raise GuardRefused(f"guard verdict is {guard.verdict!r}; refusing pointer move")

    # W7: pre-flight validation — apply rollback's checks before any write
    manifest_item = table.get_item(Key={"pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST"}).get("Item")
    if not manifest_item:
        raise ValueError(f"no MANIFEST snapshot for sync_id {sync_id!r}; cannot publish_pointer")

    sync_base = sync_id.rsplit("@", 1)[0] if "@" in sync_id else sync_id
    if sync_base != base:
        raise ValueError(
            f"sync_id {sync_id!r} has base {sync_base!r}, not {base!r}"
        )

    stored_base = manifest_item.get("decoderManifestName")
    if stored_base != base:
        raise ValueError(
            f"MANIFEST for {sync_id!r} names base {stored_base!r}, not {base!r}"
        )

    manifest_s3_key = manifest_item.get("s3Key")
    if manifest_s3_key is None or s3_key != manifest_s3_key:
        raise ValueError(
            f"s3_key {s3_key!r} != MANIFEST s3Key {manifest_s3_key!r}"
        )

    try:
        body_resp = s3.get_object(Bucket=bucket, Key=s3_key)
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code in ("NoSuchKey", "AccessDenied", "403"):
            raise ValueError(f"S3 object {s3_key!r} not found or inaccessible") from exc
        raise
    data = body_resp["Body"].read()
    parsed = _parse_proto_sync_id(data)
    if parsed != sync_id:
        raise ValueError(
            f"S3 object at {s3_key!r} has sync_id {parsed!r}, expected {sync_id!r}"
        )

    pk = f"DECODER#{base}#1"
    # W7: use the caller-supplied expected_sync_id (read before the guard) when provided;
    # fall back to a fresh DDB read for backward compatibility with callers that omit it.
    if isinstance(expected_sync_id, _NotProvided):
        current = table.get_item(Key={"pk": pk, "sk": "CURRENT_BUILD"}).get("Item")
        old_sync_id = current.get("syncId") if current else None
    else:
        old_sync_id = expected_sync_id

    if old_sync_id is None:
        # First publish: no existing pointer
        item = {
            "pk": pk,
            "sk": "CURRENT_BUILD",
            "syncId": sync_id,
            "s3Key": s3_key,
            "updatedAt": int(time.time()),
            "updatedBy": updated_by,
        }
        put_kwargs = {
            "Item": item,
            "ConditionExpression": "attribute_not_exists(pk)",
        }
    else:
        item = {
            "pk": pk,
            "sk": "CURRENT_BUILD",
            "syncId": sync_id,
            "s3Key": s3_key,
            "previousSyncId": old_sync_id,
            "updatedAt": int(time.time()),
            "updatedBy": updated_by,
        }
        put_kwargs = {
            "Item": item,
            "ConditionExpression": "syncId = :expected",
            "ExpressionAttributeValues": {":expected": old_sync_id},
        }

    try:
        table.put_item(**put_kwargs)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise PointerRaced("lost race writing CURRENT_BUILD pointer") from exc
        raise


def rollback(table, s3, bucket: str, base: str, sync_id: str, guard, *,
             expected_sync_id=_NOT_PROVIDED):
    """Point CURRENT_BUILD at an earlier sync_id; raises GuardRefused on STOP.

    Validation (each raises ValueError on failure, before any write):
    - MANIFEST item must exist for sync_id
    - MANIFEST's decoderManifestName must equal base
    - S3 object at the MANIFEST's s3Key must exist
    - Parsed sync_id of that object must equal sync_id

    W7: pass expected_sync_id (read before the guard) to detect pointer races spanning the guard.
    A lost race raises PointerRaced.
    """
    from botocore.exceptions import ClientError
    if guard.verdict != "PASS":
        raise GuardRefused(f"guard verdict is {guard.verdict!r}; refusing rollback")

    # Validate MANIFEST item
    manifest_item = table.get_item(
        Key={"pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST"}
    ).get("Item")
    if not manifest_item:
        raise ValueError(f"no MANIFEST snapshot for sync_id {sync_id!r}; cannot rollback")

    # Validate base matches (both the MANIFEST's stored name AND the sync_id's own prefix)
    sync_base = sync_id.rsplit("@", 1)[0] if "@" in sync_id else sync_id
    if sync_base != base:
        raise ValueError(
            f"sync_id {sync_id!r} has base {sync_base!r}, not {base!r}"
        )
    stored_base = manifest_item.get("decoderManifestName")
    if stored_base != base:
        raise ValueError(
            f"MANIFEST for {sync_id!r} names base {stored_base!r}, not {base!r}"
        )

    # Determine S3 key
    s3_key = manifest_item.get("s3Key") or content_key(sync_id)

    # Validate S3 object exists
    try:
        body_resp = s3.get_object(Bucket=bucket, Key=s3_key)
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code in ("NoSuchKey", "AccessDenied", "403"):
            raise ValueError(f"S3 object {s3_key!r} not found for sync_id {sync_id!r}") from exc
        raise

    # Validate parsed sync_id matches
    data = body_resp["Body"].read()
    parsed = _parse_proto_sync_id(data)
    if parsed != sync_id:
        raise ValueError(
            f"S3 object at {s3_key!r} has sync_id {parsed!r}, expected {sync_id!r}"
        )

    # Read current pointer for the conditional write
    # W7: use the caller-supplied expected_sync_id (read before the guard) when provided.
    pk = f"DECODER#{base}#1"
    if isinstance(expected_sync_id, _NotProvided):
        current = table.get_item(Key={"pk": pk, "sk": "CURRENT_BUILD"}).get("Item")
        old_sync_id = current.get("syncId") if current else None
    else:
        old_sync_id = expected_sync_id

    item = {
        "pk": pk,
        "sk": "CURRENT_BUILD",
        "syncId": sync_id,
        "s3Key": s3_key,
        "updatedAt": int(time.time()),
        "updatedBy": "rollback",
    }
    if old_sync_id is not None:
        item["previousSyncId"] = old_sync_id
        put_kwargs = {
            "Item": item,
            "ConditionExpression": "syncId = :expected",
            "ExpressionAttributeValues": {":expected": old_sync_id},
        }
    else:
        put_kwargs = {
            "Item": item,
            "ConditionExpression": "attribute_not_exists(pk)",
        }

    try:
        table.put_item(**put_kwargs)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise PointerRaced("lost race writing CURRENT_BUILD pointer during rollback") from exc
        raise


def unpublish(table, base: str, *, expected_sync_id=_NOT_PROVIDED):
    """Delete the CURRENT_BUILD pointer of ``base``.

    The caller refuses first while an ACTIVE model names ``base`` (``main`` via
    ``model_check.active_models_naming``, spec D6); no manifest is special.

    W7: pass expected_sync_id (read before the model check) to detect pointer races.
    Reads the stored syncId and deletes with ConditionExpression syncId = :expected.
    A lost race raises PointerRaced.  If no pointer exists, returns without error.
    """
    from botocore.exceptions import ClientError

    pk = f"DECODER#{base}#1"
    # W7: use the caller-supplied expected_sync_id (read before the guard) when provided.
    if isinstance(expected_sync_id, _NotProvided):
        current = table.get_item(Key={"pk": pk, "sk": "CURRENT_BUILD"}).get("Item")
        if current is None:
            return  # Nothing to delete
        stored_sync_id = current.get("syncId")
    else:
        if expected_sync_id is None:
            return  # No pointer existed before the guard ran
        stored_sync_id = expected_sync_id

    try:
        table.delete_item(
            Key={"pk": pk, "sk": "CURRENT_BUILD"},
            ConditionExpression="syncId = :expected",
            ExpressionAttributeValues={":expected": stored_sync_id},
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise PointerRaced("lost race deleting CURRENT_BUILD pointer") from exc
        raise


def compile_proto_if_needed(proto_src: str, out_dir: str) -> None:
    """Compile decoder_manifest.proto → decoder_manifest_pb2.py into out_dir."""
    pb2_file = os.path.join(out_dir, "decoder_manifest_pb2.py")
    if os.path.exists(pb2_file):
        return
    os.makedirs(out_dir, exist_ok=True)
    proto_dir = os.path.dirname(proto_src)
    subprocess.check_call([
        "protoc",
        f"--python_out={out_dir}",
        f"--proto_path={proto_dir}",
        proto_src,
    ])


def _decoder_rows_and_catalog_ids(session, stage: str, region: str, manifest_name: str):
    """Return (all SIGNAL_DECODER# rows under DECODER#{manifest_name}#1, {vss_path: signal_id} from the catalog)."""
    _mname = manifest_name
    ddb = session.resource("dynamodb", region_name=region)
    dm_table = ddb.Table(f"cms-{stage}-decoder-manifest")
    cat_table = ddb.Table(f"cms-{stage}-signal-catalog")

    # Query all SIGNAL_DECODER#... rows under our decoder pk.
    pk = f"DECODER#{_mname}#{DECODER_VERSION}"
    resp = dm_table.query(
        KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
        ExpressionAttributeValues={":pk": pk, ":prefix": "SIGNAL_DECODER#"},
    )
    rows = resp["Items"]
    # Handle pagination if we ever exceed 1MB of DDB results.
    while "LastEvaluatedKey" in resp:
        resp = dm_table.query(
            KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
            ExpressionAttributeValues={":pk": pk, ":prefix": "SIGNAL_DECODER#"},
            ExclusiveStartKey=resp["LastEvaluatedKey"],
        )
        rows.extend(resp["Items"])

    # Signal catalog is the authoritative signal_id source.
    cat_scan = cat_table.scan(ProjectionExpression="vss_path, signal_id")
    cat_rows = cat_scan.get("Items", [])
    while "LastEvaluatedKey" in cat_scan:
        cat_scan = cat_table.scan(
            ProjectionExpression="vss_path, signal_id",
            ExclusiveStartKey=cat_scan["LastEvaluatedKey"],
        )
        cat_rows.extend(cat_scan.get("Items", []))
    return rows, catalog_ids_from_rows(cat_rows)


def catalog_ids_from_rows(cat_rows: list) -> dict:
    """{vss_path: signal_id} from signal-catalog rows; a path two rows give different IDs maps to None.

    Only a non-negative integer ``signal_id`` counts (the rule ``POST /decoder-manifests`` and the Flink loader use);
    rows without one are left out. The readers refuse an FQN that is missing or maps to None
    (issues/2026-12-08-generator-obd-custom-trust-row-id).
    """
    ids: dict = {}
    for r in cat_rows:
        path, raw = r.get("vss_path"), r.get("signal_id")
        if not isinstance(path, str) or not path or raw is None or isinstance(raw, bool):
            continue
        try:
            sid = _row_signal_id(path, raw)
        except RuntimeError:
            continue
        if path not in ids:
            ids[path] = sid
        elif ids[path] != sid:
            ids[path] = None
    return ids


def _catalog_signal_id(fqn: str, row: dict, catalog_ids: dict, kind: str) -> int:
    """The catalog's signal ID for ``fqn``. RuntimeError naming the FQN when the catalog has none, has rows with
    different IDs for it, or the decoder row's own ``signalId`` disagrees. A row's own ID is never used: two writers
    set it to a position in FQN order (issues/2026-12-07-signal-catalog-positional-id-collision)."""
    if fqn not in catalog_ids:
        raise RuntimeError(f"{fqn}: no signal_id in the signal catalog ({kind} IDs come only from the catalog)")
    signal_id = catalog_ids[fqn]
    if signal_id is None:
        raise RuntimeError(f"{fqn}: signal catalog rows give this vss_path different signal IDs; fix the catalog first")
    if row.get("signalId") is not None and _row_signal_id(fqn, row["signalId"]) != signal_id:
        prefix = "OBD " if kind == "OBD" else ""   # the messages each reader gave before
        raise RuntimeError(f"{fqn}: {prefix}decoder row signalId {row['signalId']} != catalog signal_id {signal_id}")
    return signal_id


def load_can_signals_from_ddb(session, stage: str, region: str, manifest_name: str) -> list:
    """Fetch CAN signal rows from cms-<stage>-decoder-manifest.

    Returns list of (fqn, signal_id, interface_id, can_params_dict) tuples
    sorted by fqn for stable output.

    Also pulls signal_ids from cms-<stage>-signal-catalog so they match
    what CampaignSyncProcessor and FWTelemetryProcessor expect.
    ``manifest_name`` selects the DECODER#{manifest_name}#1 partition (required).
    """
    all_rows, catalog_ids = _decoder_rows_and_catalog_ids(session, stage, region, manifest_name)
    return can_rows_from_items(all_rows, catalog_ids)


def _normalize_decimals(d: dict) -> dict:
    """Return a copy of *d* with Decimal values converted to int (integral) or float (non-integral).

    Booleans are left as-is (bool is a subclass of int in Python, so the isinstance check for
    Decimal never fires for them, but we guard anyway so the semantics are explicit).
    """
    from decimal import Decimal

    out = {}
    for k, v in d.items():
        if isinstance(v, bool):
            out[k] = v
        elif isinstance(v, Decimal):
            out[k] = int(v) if (v.is_finite() and v == v.to_integral_value()) else float(v)
        else:
            out[k] = v
    return out


def _decoder_payload_params(row: dict) -> dict:
    """Extract signal decoder parameters from a DDB row as a plain Python dict.

    Dispatch rules (checked in order):
    - ``signalDecoderPayload`` is a dict/Mapping (API JSON rows stored as a DDB map):
      normalize Decimals (integral → int, other → float) and return.
    - ``signalDecoderPayload`` is a str AND ``signalDecoderPayloadType == 'JSON'``:
      parse the string as JSON and return.
    - ``signalDecoderPayload`` is a str (signalDecoderPayloadType is not 'JSON'):
      base64-zstd decode — today's seed-row path.
    - ``signalDecoderPayload`` is a ``boto3.dynamodb.types.Binary``: read ``.value`` then
      zstd-decompress.
    - ``signalDecoderPayload`` is ``bytes`` or ``bytearray``: zstd-decompress.
    - Anything else (None, missing, list, …): raise RuntimeError naming the FQN.
    """
    import zstandard
    from collections.abc import Mapping

    fqn = row.get("fullyQualifiedName", "<unknown>")
    payload = row.get("signalDecoderPayload")
    payload_type = row.get("signalDecoderPayloadType", "")

    if isinstance(payload, Mapping):
        return _normalize_decimals(dict(payload))

    if isinstance(payload, str):
        if payload_type == "JSON":
            params = json.loads(payload)
            if not isinstance(params, dict):
                raise RuntimeError(f"{fqn}: JSON signalDecoderPayload is not an object")
            return params
        compressed = base64.b64decode(payload)
        return json.loads(zstandard.ZstdDecompressor().decompress(compressed))

    # boto3.dynamodb.types.Binary wraps bytes; .value gives the raw bytes.
    try:
        from boto3.dynamodb.types import Binary
        if isinstance(payload, Binary):
            payload = payload.value
    except ImportError:
        pass

    if isinstance(payload, (bytes, bytearray)):
        return json.loads(zstandard.ZstdDecompressor().decompress(payload))

    raise RuntimeError(
        f"{fqn}: unsupported signalDecoderPayload type {type(payload).__name__!r}"
        f" (expected a dict/Mapping, a JSON string, or compressed bytes)"
    )


def can_rows_from_items(all_rows: list, catalog_ids: dict) -> list:
    """Pure part of load_can_signals_from_ddb (see there).

    A CAN signal's ID comes only from the catalog. A row whose FQN has no catalog ID raises
    RuntimeError, and so does a row whose own ``signalId`` disagrees with the catalog (as the custom
    and OBD paths do). The old fallback, the row's 1-based position in FQN order, could equal another
    signal's catalog ID, so a car would upload one signal under another's ID; the decoder rows' own
    ``signalId`` is no safer, because two writers set it to a position
    (issues/2026-12-07-signal-catalog-positional-id-collision).
    """
    # Only CAN rows carry a CAN payload. Rows without a type are today's CAN rows.
    rows = [r for r in all_rows if r.get("signalDecoderType", CAN_DECODER_TYPE) == CAN_DECODER_TYPE]

    out = []
    for row in sorted(rows, key=lambda r: r.get("fullyQualifiedName", "")):
        fqn = row.get("fullyQualifiedName", "")
        signal_id = _catalog_signal_id(fqn, row, catalog_ids, "CAN")
        can_params = _decoder_payload_params(row)
        interface_id = row.get("interfaceId", "1")
        out.append((fqn, signal_id, interface_id, can_params))

    return out


def _row_signal_id(fqn: str, value) -> int:
    """A decoder row's ``signalId`` as an int; RuntimeError naming the FQN unless it is a non-negative integer."""
    from decimal import Decimal, InvalidOperation

    try:
        d = Decimal(str(value).strip())
    except InvalidOperation:
        raise RuntimeError(f"{fqn}: decoder row signalId {value!r} is not a number") from None
    if not d.is_finite() or d != d.to_integral_value() or d < 0:
        raise RuntimeError(f"{fqn}: decoder row signalId {value!r} is not a non-negative integer")
    return int(d)


def load_custom_signals_from_ddb(session, stage: str, region: str, manifest_name: str) -> list:
    """Fetch custom-decoding signal rows (other than the 9 DTC_INFO constants) from DDB.

    Returns (fqn, signal_id, interface_id, custom_decoding_id) tuples sorted by signal_id.
    The 9 Vehicle.ECUx.DTC_INFO signals come from UDS_ECU_FQNS/UDS_SIGNAL_IDS; rows for
    them are skipped so they are never added twice.
    Signal IDs come from the catalog; a row's own signalId must agree with it.
    ``manifest_name`` selects the DECODER#{manifest_name}#1 partition (required).
    """
    all_rows, catalog_ids = _decoder_rows_and_catalog_ids(session, stage, region, manifest_name)
    return custom_rows_from_items(all_rows, catalog_ids)


def custom_rows_from_items(all_rows: list, catalog_ids: dict) -> list:
    """Pure part of load_custom_signals_from_ddb (see there)."""
    out = []
    for row in all_rows:
        if row.get("signalDecoderType") != CUSTOM_DECODER_TYPE:
            continue
        fqn = row["fullyQualifiedName"]
        if fqn in UDS_ECU_FQNS:
            continue   # the 9 DTC_INFO signals come from UDS_ECU_FQNS/UDS_SIGNAL_IDS, never from rows
        signal_id = _catalog_signal_id(fqn, row, catalog_ids, "custom-decoding")
        if signal_id in UDS_SIGNAL_IDS:
            continue
        # T3.1: accept SOME/IP data types; map each to its PrimitiveType int value.
        # Unknown types still raise so they are caught early rather than silently emitting
        # a wrong type in the binary.
        data_type = row.get("dataType", "STRING")
        if data_type not in _SOMEIP_PTYPE_MAP:
            raise RuntimeError(
                f"{fqn}: custom-decoding dataType {data_type!r} not supported "
                f"(known: {sorted(_SOMEIP_PTYPE_MAP)})"
            )
        primitive_type = _SOMEIP_PTYPE_MAP[data_type]
        out.append((fqn, signal_id, row["interfaceId"], row.get("customDecodingId") or fqn, primitive_type))
    return sorted(out, key=lambda r: r[1])


def obd_rows_from_items(all_rows: list, catalog_ids: dict) -> list:
    """Pure part of load_obd_signals_from_ddb — no AWS calls.

    Returns (fqn, signal_id, interface_id, obd_params_dict) tuples sorted by FQN,
    matching the tuple layout of custom_rows_from_items (FQN first).

    Signal IDs come only from the catalog (``_catalog_signal_id``): a row whose FQN has no catalog ID, or whose own
    signalId disagrees with it, raises RuntimeError, same as the CAN and custom readers.
    """
    out = []
    for row in all_rows:
        if row.get("signalDecoderType") != "OBD_SIGNAL":
            continue
        fqn = row["fullyQualifiedName"]
        signal_id = _catalog_signal_id(fqn, row, catalog_ids, "OBD")
        obd_params = _decoder_payload_params(row)
        interface_id = row.get("interfaceId", "0")
        out.append((fqn, signal_id, interface_id, obd_params))
    return sorted(out, key=lambda r: r[0])  # sort by FQN


def load_obd_signals_from_ddb(session, stage: str, region: str, manifest_name: str) -> list:
    """Fetch OBD-PID signal rows (signalDecoderType==OBD_SIGNAL) from DDB.

    Returns (fqn, signal_id, interface_id, obd_params_dict) tuples sorted by FQN.
    ``manifest_name`` selects the DECODER#{manifest_name}#1 partition (required).
    """
    all_rows, catalog_ids = _decoder_rows_and_catalog_ids(session, stage, region, manifest_name)
    return obd_rows_from_items(all_rows, catalog_ids)


def versioned_sync_id(manifest, name: str, *, names) -> str:
    """Return '{name}@{first12hex}' over the manifest (sync_id cleared) and its name snapshot.

    The hash is SHA-256 over the deterministic manifest bytes with sync_id cleared, then a 0x00
    separator byte, then the name snapshot: UTF-8 lines ``f"{signal_id}\t{fqn}"`` sorted by
    ``(int(signal_id), fqn)`` and joined by ``\n``. ``names`` is a required keyword, an iterable of
    ``(signal_id, fqn)``: FWE's CAN decoders carry signal IDs, so a rename can leave the bytes
    unchanged, and a published snapshot's names must never change under its sync ID (spec
    2026-12-07-vss-6-1-signal-alignment D6). Same bytes and same names give the same ID regardless
    of any prior sync_id value; any rename gives a new one. Raises ValueError if one signal ID
    appears with two different FQNs. ``name`` is required (there is no baseline manifest name).
    """
    _name = name
    fqn_by_id: dict = {}
    for signal_id, fqn in names:
        sid = int(signal_id)
        prev = fqn_by_id.get(sid)
        if prev is not None and prev != fqn:
            raise ValueError(f"signal ID {sid} has two FQNs in the name snapshot: {prev!r} and {fqn!r}")
        fqn_by_id[sid] = fqn
    tmp = type(manifest)()
    tmp.CopyFrom(manifest)
    tmp.sync_id = ""
    raw = tmp.SerializeToString(deterministic=True)
    snapshot = "\n".join(f"{sid}\t{fqn}" for sid, fqn in sorted(fqn_by_id.items())).encode("utf-8")
    h = hashlib.sha256(raw + b"\x00" + snapshot).hexdigest()[:12]
    return f"{_name}@{h}"


VSS_UNITS = "6.1"   # MANIFEST `vssUnits` marker value (spec 2026-12-07-vss-6-1-signal-alignment D11, T3.10)


def vss_units_marker(manifest, *, conversions=None, dbc_scaling=None, retired=None) -> bool:
    """Whether this manifest's MANIFEST item carries ``vssUnits`` (see write_version_snapshot for the rule).

    ``conversions`` is ``{signal_id: (a, b)}`` and ``dbc_scaling`` ``{(frame_id, start_bit, length): (factor,
    offset)}`` and ``retired`` ``{retired_id: canonical_id}``; all default to the checked-in files
    (``_lib/decoder_rows``). A signal is judged by its canonical ID's conversion, as the readers convert (a retired 50
    at DBC scaling is unconverted 257, review g3d4a W3). A conversion-ID CAN signal at bits the
    DBC lacks can't be shown converted and counts as DBC units. Raises ValueError on a mix, and on a conversion-ID
    CAN signal whose scaling is neither the DBC's nor the converted one (its units can't be told).
    """
    import math  # noqa: PLC0415

    if conversions is None or dbc_scaling is None or retired is None:
        _lib = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_lib")
        if _lib not in sys.path:
            sys.path.insert(0, _lib)
        import decoder_rows  # noqa: PLC0415
        conversions = decoder_rows.load_conversions() if conversions is None else conversions
        dbc_scaling = decoder_rows.dbc_scaling_by_location() if dbc_scaling is None else dbc_scaling
        retired = decoder_rows.load_retired() if retired is None else retired

    def _close(x, y):
        return math.isclose(x, y, rel_tol=1e-9, abs_tol=1e-12)

    converted, unconverted, unknown = [], [], []
    for s in manifest.can_signals:
        conv = conversions.get(retired.get(s.signal_id, s.signal_id))   # canonical ID, as the readers convert
        if conv is None:
            continue
        raw = dbc_scaling.get((s.message_id, s.start_bit, s.length))
        if raw is None:
            # Bits the DBC no longer has (e.g. frames 424/425 before T3.11): can't be shown converted, so it counts
            # as DBC units (no marker alone, a refusal beside converted signals).
            unconverted.append(s.signal_id)
            continue
        a, b = conv
        want = (raw[0] * a, raw[1] * a + b)
        if _close(s.factor, want[0]) and _close(s.offset, want[1]):
            converted.append(s.signal_id)
        elif _close(s.factor, raw[0]) and _close(s.offset, raw[1]):
            unconverted.append(s.signal_id)
        else:
            unknown.append(f"{s.signal_id} (factor {s.factor}, offset {s.offset})")
    if unknown:
        raise ValueError(f"{manifest.sync_id}: CAN signal units can't be told for {', '.join(unknown)}; "
                         "refusing to write the snapshot")
    if converted and unconverted:
        raise ValueError(f"{manifest.sync_id}: mixed units: converted {sorted(converted)}, DBC units "
                         f"{sorted(unconverted)}; a mixed snapshot can't be read correctly, refusing to write it")
    return not unconverted


def write_version_snapshot(table, manifest, name_rows, s3_key: str = None, *, conversions=None,
                           dbc_scaling=None, retired=None) -> None:
    """Write a name snapshot for this manifest version to DDB. Idempotent.

    Writes two kinds of items under pk 'DECODER#{sync_id}#1' (the manifest name is the sync_id's base):
      - One SIGNAL_NAME#{id:05d} item per row in name_rows, carrying signalId (N)
        and fullyQualifiedName (S): the CAN signals plus the DDB-sourced custom-decoding
        signals (main() passes both). No items for the 9 DTC_INFO constants (901-909),
        matching today's cloud-decoder fallback behaviour.
      - One MANIFEST item with decoderManifestName, syncId, signalIds (a Number Set
        covering CAN + OBD + custom-decoding signal IDs), and builtAt.
    It never moves the CURRENT_BUILD pointer; only publish_pointer and rollback do (after the move guard).

    ``vssUnits`` (spec 2026-12-07-vss-6-1-signal-alignment D11): the MANIFEST item carries ``vssUnits = "6.1"`` iff
    every CAN signal whose canonical signal ID (a retired ID maps through ``retired-ids-6.1.json``) has an entry in
    ``conversions-6.1.json`` carries the converted factor/offset
    (DBC factor*a, DBC offset*a + b, relative tolerance 1e-9; the DBC signal is found by frame, start bit and
    length). A manifest with no such signal gets the marker (nothing to convert). If none is converted there is no
    marker (readers treat the snapshot as pre-switch units). If some are and some aren't, or one's scaling is
    neither, ValueError is raised before any write: a mixed snapshot can't be read correctly. ``conversions``,
    ``dbc_scaling`` and ``retired`` are for tests (see vss_units_marker).

    None of these sk values starts with 'SIGNAL_DECODER#' or 'DECODER#', so the
    existing readers that filter on those prefixes are unaffected.
    """
    sync_id = manifest.sync_id
    built_at = int(time.time())
    vss_units = vss_units_marker(manifest, conversions=conversions, dbc_scaling=dbc_scaling,
                                 retired=retired)   # before any write

    # CAN signal name items — one per row in name_rows, keyed by signal_id. Conditional: a published
    # snapshot's names are never overwritten (spec 2026-12-07-vss-6-1-signal-alignment D6); re-writing
    # the same name is idempotent.
    from botocore.exceptions import ClientError
    for fqn, signal_id, _interface_id, _can_params in name_rows:
        try:
            table.put_item(
                Item={
                    "pk": f"DECODER#{sync_id}#1",
                    "sk": f"SIGNAL_NAME#{signal_id:05d}",
                    "signalId": signal_id,
                    "fullyQualifiedName": fqn,
                },
                ConditionExpression="attribute_not_exists(pk) OR fullyQualifiedName = :fqn",
                ExpressionAttributeValues={":fqn": fqn},
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise RuntimeError(
                    f"snapshot {sync_id} already names signal {signal_id} differently; refusing to write "
                    f"{fqn!r} (published snapshots are never overwritten; spec D6)"
                ) from exc
            raise

    # All signal IDs in the binary: CAN + OBD + custom-decoding
    signal_ids = set()
    for s in manifest.can_signals:
        signal_ids.add(s.signal_id)
    for s in manifest.obd_pid_signals:
        signal_ids.add(s.signal_id)
    for s in manifest.custom_decoding_signals:
        signal_ids.add(s.signal_id)

    # STRING-typed signal IDs (sorted list — DDB List, not Set; data_processing_api.py:723
    # refuses a non-list).  Covers can_signals, obd_pid_signals, and custom_decoding_signals.
    string_signal_ids = sorted(
        s.signal_id
        for grp in (manifest.can_signals, manifest.obd_pid_signals, manifest.custom_decoding_signals)
        for s in grp
        if s.primitive_type == _PTYPE_STRING
    )

    # C2: derive decoderManifestName from the sync_id's own base.
    # W6: s3Key is only written when the caller explicitly passes s3_key (the object was uploaded).
    _dm_name = sync_id.rsplit("@", 1)[0] if "@" in sync_id else sync_id

    # MANIFEST summary item
    _manifest_item: dict = {
        "pk": f"DECODER#{sync_id}#1",
        "sk": "MANIFEST",
        "decoderManifestName": _dm_name,
        "syncId": sync_id,
        "signalIds": signal_ids,
        "stringSignalIds": string_signal_ids,
        "builtAt": built_at,
    }
    if s3_key is not None:
        _manifest_item["s3Key"] = s3_key
    if vss_units:
        _manifest_item["vssUnits"] = VSS_UNITS
    table.put_item(Item=_manifest_item)


def build_manifest(dm_pb2, can_rows: list, custom_rows: list, manifest_name: str,
                   *, obd_rows: list = ()):
    """Construct a DecoderManifest protobuf object ready to serialize.

    sync_id is computed as '{manifest_name}@{first12hex}' where the hash covers
    the manifest with sync_id cleared (deterministic serialisation).  The same
    content therefore always produces the same ID.
    ``manifest_name`` is required (there is no baseline manifest name).

    T3.1: ``obd_rows`` is a list of (fqn, signal_id, interface_id, obd_params_dict) tuples
    as returned by obd_rows_from_items().  Each entry adds an OBDPIDSignal with all fields.
    Defaults to () so callers that have no OBD rows yet produce byte-identical output.
    """
    _manifest_name = manifest_name
    m = dm_pb2.DecoderManifest()
    # Leave sync_id empty until after all signals are added, so the hash is stable.

    for fqn, signal_id, interface_id, can_params in can_rows:
        s = m.can_signals.add()
        s.signal_id = signal_id
        s.interface_id = interface_id
        s.message_id = can_params["messageId"]
        s.is_big_endian = can_params.get("isBigEndian", False)
        s.is_signed = can_params.get("isSigned", False)
        s.start_bit = can_params["startBit"]
        s.offset = can_params.get("offset", 0.0)
        s.factor = can_params.get("factor", 1.0)
        s.length = can_params["length"]
        s.primitive_type = dm_pb2.FLOAT64

    # T3.1: OBD-PID signals, interface "0".  Added after CAN signals; sorted by FQN
    # (obd_rows_from_items returns them in FQN order).
    for fqn, sig_id, interface_id, obd_params in sorted(obd_rows, key=lambda r: r[0]):
        obs = m.obd_pid_signals.add()
        obs.signal_id = sig_id
        obs.interface_id = interface_id
        obs.pid_response_length = obd_params["pidResponseLength"]
        obs.service_mode = obd_params["serviceMode"]
        obs.pid = obd_params["pid"]
        obs.scaling = obd_params["scaling"]
        obs.offset = obd_params["offset"]
        obs.start_byte = obd_params["startByte"]
        obs.byte_length = obd_params["byteLength"]
        obs.bit_right_shift = obd_params["bitRightShift"]
        obs.bit_mask_length = obd_params["bitMaskLength"]
        obs.primitive_type = dm_pb2.FLOAT64
        obs.is_signed = obd_params.get("isSigned", False)

    # Append the 9 DTC_INFO CustomDecodingSignal entries. These are the
    # UDS-DTC injection point — FWE's ExampleUDSInterface will fire DTC
    # queries for these signals when a campaign's signalsToFetch
    # references them with the DTC_QUERY custom function.
    for ecu_fqn, sig_id in zip(UDS_ECU_FQNS, UDS_SIGNAL_IDS):
        cds = m.custom_decoding_signals.add()
        cds.signal_id = sig_id
        cds.interface_id = UDS_INTERFACE_ID
        # See UDS_ECU_FQNS comment above: custom_decoding_id must be the
        # FQN string, not just "ECU1" etc.
        cds.custom_decoding_id = ecu_fqn
        cds.primitive_type = dm_pb2.STRING

    # Then the custom-decoding signals seeded in DDB (load_custom_signals_from_ddb), in
    # signal-ID order. None today (pre-T3.1), so today's rows still build the committed binary.
    # T3.1: custom_rows are now 5-tuples (fqn, sig_id, interface_id, custom_decoding_id, ptype_int).
    # 4-tuple rows (backward compat) are treated as STRING.
    can_ids = {s.signal_id for s in m.can_signals}
    obd_ids = {s.signal_id for s in m.obd_pid_signals}
    for row in sorted(custom_rows, key=lambda r: r[1]):
        fqn, sig_id, interface_id, custom_decoding_id = row[:4]
        ptype_int = row[4] if len(row) > 4 else _PTYPE_STRING
        if sig_id in can_ids or sig_id in UDS_SIGNAL_IDS or sig_id in obd_ids:
            raise ValueError(f"custom-decoding signal {fqn} reuses signal ID {sig_id}")
        cds = m.custom_decoding_signals.add()
        cds.signal_id = sig_id
        cds.interface_id = interface_id
        cds.custom_decoding_id = custom_decoding_id
        cds.primitive_type = ptype_int

    # Compute versioned sync_id after all signals are set (sync_id still "").
    m.sync_id = versioned_sync_id(m, _manifest_name, names=[(r[1], r[0]) for r in [*can_rows, *obd_rows, *custom_rows]])
    return m


def _flink_bucket(session, stage: str, region: str) -> str:
    cfn = session.client("cloudformation", region_name=region)
    resp = cfn.describe_stacks(StackName=f"cms-{stage}-flink")
    return next(
        o["OutputValue"] for o in resp["Stacks"][0]["Outputs"]
        if o["OutputKey"] == "FlinkJarBucketOutput"
    )


def dump_signal_names_from_seed(seed_path: str, out_path: str) -> int:
    """Write a text file listing all signal_names from the signal catalog seed JSON.

    This runs fully locally — no AWS calls required.  Use it to verify that
    every MUST-ADD signal from the contract table is present in the seed before
    applying changes to live AWS:

        python3 deployment/scripts/generate_decoder_manifest.py --dump-signal-names \\
            --out /tmp/signal_names.txt
        grep AirbagSystemStatus /tmp/signal_names.txt

    Each line is: ``<signal_name>  json_field=<json_field>  source=<source>``
    """
    import json as _json

    if not os.path.exists(seed_path):
        print(f"ERROR: seed file not found: {seed_path}", file=sys.stderr)
        return 2

    with open(seed_path) as f:
        rows = _json.load(f)

    lines = []
    for r in sorted(rows, key=lambda x: x.get("signal_name", "")):
        name = r.get("signal_name", "")
        jf = r.get("json_field", "")
        src = r.get("source", "")
        lines.append(f"{name}  json_field={jf}  source={src}")

    content = "\n".join(lines) + "\n"
    with open(out_path, "w") as f:
        f.write(content)

    print(f"Wrote {len(rows)} signal names to {out_path}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--profile", default=os.environ.get("AWS_PROFILE", "default"))
    p.add_argument(
        "--stage",
        default=os.environ.get("DEPLOYMENT_STAGE") or None,
        help="Deployment stage, e.g. 'staging' or 'prod'.  Required for any AWS operation; "
             "no silent 'prod' default.",
    )
    p.add_argument(
        "--region",
        default=os.environ.get("AWS_REGION"),
        help="AWS region.  Required for any AWS operation; no silent 'us-east-1' default.  "
             "Falls back to the AWS_REGION environment variable if set.",
    )
    p.add_argument("--dry-run", action="store_true",
                   default=os.environ.get("DRY_RUN", "").lower() in ("1", "true"),
                   help="Build but do not upload to S3 or write DDB; write locally as "
                        "--out path")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--snapshot-only", action="store_true",
                      help="Write this version's SIGNAL_NAME#/MANIFEST items to DDB, upload the "
                           "binary content-addressed to fwe-manifests/, and write to --out; "
                           "no CURRENT_BUILD pointer (spec Design F step 2)")
    mode.add_argument("--publish-pointer", action="store_true",
                      help="Build, upload content-addressed, write snapshot with s3Key, guard, then "
                           "publish_pointer (T3.2b). STOP → exit 2.")
    mode.add_argument("--rollback", metavar="SYNC_ID", default=None,
                      help="Guard with the given sync ID as target, then rollback CURRENT_BUILD "
                           "to that sync ID (T3.2b). STOP → exit 2.")
    mode.add_argument("--unpublish", action="store_true",
                      help="Delete the manifest's CURRENT_BUILD pointer; refused (exit 2, nothing written) while "
                           "any ACTIVE row in cms-<stage>-model-manifest names the manifest (spec D6).")
    mode.add_argument(
        "--check-sync-id",
        metavar="SYNC_ID",
        default=None,
        help="Read-only check: rebuild from DDB and compare bytes/sync_id against the S3 object "
             "named by the MANIFEST item's s3Key (no s3Key: exit 1). "
             "Exit 0 on match, 1 on mismatch. Installs readonly_guard on the session.",
    )
    p.add_argument("--out", default="./DecoderManifest.bin",
                   help="Local output path (default: ./DecoderManifest.bin)")
    p.add_argument("--out-dir", default="live-check",
                   help="Directory for guard reports (default: live-check/). "
                        "Passed to run_guard_for_move.")
    p.add_argument("--dump-signal-names", action="store_true",
                   help="Write a text list of all signal names from the seed JSON "
                        "to --out (no AWS calls, no protobuf). Use with grep to "
                        "verify MUST-ADD signals are present before live apply.")
    p.add_argument(
        "--check",
        metavar="FILE",
        default=None,
        help="Build from DDB and exit 0 if the content matches FILE (ignoring sync_id). "
             "Print a diff and exit 1 on mismatch.  Writes nothing.",
    )
    p.add_argument(
        "--manifest",
        required=True,
        metavar="NAME",
        help="Manifest name to build from (DECODER#<NAME>#1 rows). Required: there is no default manifest.",
    )
    args = p.parse_args(argv)

    if args.dump_signal_names:
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        seed_path = os.path.join(repo_root, "deployment", "scripts", "signal_catalog_seed.json")
        return dump_signal_names_from_seed(seed_path, args.out)

    # Stage and region are required for all AWS operations.
    if not args.stage:
        p.error("--stage is required (no silent 'prod' default); pass e.g. --stage staging")
    if not args.region:
        p.error("--region is required (no silent 'us-east-1' default); pass e.g. --region us-west-2")

    # No mode flag: refused. Spec D3 lists only the modes below; every pointer move runs the move guard.
    _any_mode = (
        getattr(args, "snapshot_only", False)
        or getattr(args, "publish_pointer", False)
        or getattr(args, "rollback", None) is not None
        or getattr(args, "unpublish", False)
        or getattr(args, "check", None) is not None
        or getattr(args, "check_sync_id", None) is not None
        or getattr(args, "dry_run", False)
    )
    if not _any_mode:
        print(
            "ERROR: choose a mode: --snapshot-only, --publish-pointer, --rollback <syncId>, --unpublish, "
            "--check <path>, --check-sync-id <syncId> or --dry-run. "
            "The no-flag upload was removed (spec D3; every pointer move runs the move guard).",
            file=sys.stderr,
        )
        return 2

    # W6: --dry-run is incompatible with --rollback and --unpublish (they write; dry-run must not).
    if args.dry_run and (args.rollback is not None or args.unpublish):
        print("ERROR: --dry-run cannot be combined with --rollback or --unpublish "
              "(these modes always write; use the guard's --dry-run to preview only)",
              file=sys.stderr)
        return 2

    import boto3
    session = boto3.Session(profile_name=args.profile)

    # Compile the proto at runtime — no manual setup required.
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    proto_src = os.path.join(repo_root, "modules", "fwe-decode", "src", "main", "proto",
                              "decoder_manifest.proto")
    if not os.path.exists(proto_src):
        print(f"ERROR: proto source not found at {proto_src}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory() as tmpdir:
        compile_proto_if_needed(proto_src, tmpdir)
        sys.path.insert(0, tmpdir)
        import decoder_manifest_pb2 as dm_pb2  # noqa: E402

        # --check-sync-id: read-only rebuild-and-compare; readonly guard installed first.
        if args.check_sync_id:
            import readonly_guard as _rg
            _rg.install(session)
            return _run_check_sync_id(session, args, dm_pb2)

        # --unpublish (spec D6): refused while any ACTIVE model names the manifest; no move guard (no car keeps a
        # pointer it no longer resolves to: every car resolves its manifest through an ACTIVE model).
        if args.unpublish:
            from _lib.model_check import active_models_naming  # noqa: PLC0415
            ddb = session.resource("dynamodb", region_name=args.region)
            model_table = ddb.Table(f"cms-{args.stage}-model-manifest")
            naming = active_models_naming(model_table, args.manifest)
            if naming:
                names = ", ".join(sorted(f"{r.get('modelManifestName')} v{r.get('modelManifestVersion')}"
                                         for r in naming))
                print(f"ERROR: refusing to unpublish {args.manifest!r}: ACTIVE model(s) name it ({names}); "
                      "retire them or move them to another manifest first", file=sys.stderr)
                return 2
            table = ddb.Table(f"cms-{args.stage}-decoder-manifest")
            _up_cb = table.get_item(Key={"pk": f"DECODER#{args.manifest}#1", "sk": "CURRENT_BUILD"}).get("Item")
            _pre_up_sync_id = _up_cb.get("syncId") if _up_cb else None
            unpublish(table, args.manifest, expected_sync_id=_pre_up_sync_id)
            if _pre_up_sync_id is None:
                print(f"  UNPUBLISH: no pointer existed for {args.manifest!r}; nothing removed")
            else:
                print(f"  UNPUBLISH: removed CURRENT_BUILD for {args.manifest!r}")
            return 0

        # --rollback: guard then operate; no manifest build needed.
        if args.rollback is not None:
            ddb = session.resource("dynamodb", region_name=args.region)
            table = ddb.Table(f"cms-{args.stage}-decoder-manifest")
            s3_client = session.client("s3", region_name=args.region)
            bucket = _flink_bucket(session, args.stage, args.region)
            import fwe_manifest_move_guard as _fmg

            # Suggestion: refuse empty sync ID before the guard
            if args.rollback == "":
                print("ERROR: --rollback requires a non-empty sync ID", file=sys.stderr)
                return 2
            target_sync_id = args.rollback
            # W7: read current pointer BEFORE the guard to detect races spanning the guard
            _rb_pk = f"DECODER#{args.manifest}#1"
            _rb_cb = table.get_item(Key={"pk": _rb_pk, "sk": "CURRENT_BUILD"}).get("Item")
            _pre_guard_rb_sync_id = _rb_cb.get("syncId") if _rb_cb else None
            guard = _fmg.run_guard_for_move(args.manifest, target_sync_id, args=args)
            if guard.verdict != "PASS":
                print(f"ERROR: guard STOP for rollback to {target_sync_id!r}: {guard.report_md}",
                      file=sys.stderr)
                return 2
            rollback(table, s3_client, bucket, args.manifest, target_sync_id, guard,
                     expected_sync_id=_pre_guard_rb_sync_id)
            print(f"  ROLLBACK: CURRENT_BUILD for {args.manifest!r} → {target_sync_id}")
            return 0

        print(f"Building decoder manifest for stage={args.stage} region={args.region} manifest={args.manifest}")
        can_rows = load_can_signals_from_ddb(session, args.stage, args.region, args.manifest)
        print(f"  CAN signals from DDB: {len(can_rows)}")
        obd_rows = load_obd_signals_from_ddb(session, args.stage, args.region, args.manifest)
        print(f"  OBD-PID signals from DDB: {len(obd_rows)}")
        custom_rows = load_custom_signals_from_ddb(session, args.stage, args.region, args.manifest)
        print(f"  Custom-decoding signals from DDB (besides the 9 DTC_INFO): {len(custom_rows)}")

        manifest = build_manifest(dm_pb2, can_rows, custom_rows, args.manifest, obd_rows=obd_rows)
        print(f"  sync_id: {manifest.sync_id}")
        print(f"  CAN signals in manifest: {len(manifest.can_signals)}")
        print(f"  Custom decoding signals: {len(manifest.custom_decoding_signals)}")
        for cds in manifest.custom_decoding_signals:
            print(f"    signal_id={cds.signal_id} interface_id={cds.interface_id!r} "
                  f"custom_decoding_id={cds.custom_decoding_id!r} "
                  f"primitive_type={dm_pb2.PrimitiveType.Name(cds.primitive_type)}")

        # --check: compare built manifest to reference FILE (ignoring sync_id); no writes.
        if args.check:
            if not os.path.exists(args.check):
                print(f"ERROR: reference file not found: {args.check}", file=sys.stderr)
                return 2
            with open(args.check, "rb") as f:
                ref_bytes = f.read()
            ref = dm_pb2.DecoderManifest()
            ref.ParseFromString(ref_bytes)

            # Compare with sync_id cleared on both sides.
            built_cmp = dm_pb2.DecoderManifest()
            built_cmp.CopyFrom(manifest)
            built_cmp.sync_id = ""

            ref_cmp = dm_pb2.DecoderManifest()
            ref_cmp.CopyFrom(ref)
            ref_cmp.sync_id = ""

            built_bytes = built_cmp.SerializeToString(deterministic=True)
            ref_cmp_bytes = ref_cmp.SerializeToString(deterministic=True)

            if built_bytes == ref_cmp_bytes:
                print(f"  CHECK PASS: built content matches {args.check} (ignoring sync_id)")
                return 0
            else:
                print(f"  CHECK FAIL: built content differs from {args.check}")
                # Print field-level diff summary
                _print_manifest_diff(built_cmp, ref_cmp)
                return 1

        manifest_bytes = manifest.SerializeToString(deterministic=True)
        print(f"  Serialized: {len(manifest_bytes)} bytes")

        if args.dry_run:
            with open(args.out, "wb") as f:
                f.write(manifest_bytes)
            print(f"  Wrote: {args.out}")
            print("  DRY RUN — skipping DDB snapshot and S3 upload.")
            return 0

        ddb = session.resource("dynamodb", region_name=args.region)
        table = ddb.Table(f"cms-{args.stage}-decoder-manifest")

        if args.publish_pointer:
            # T3.2b: build, upload content-addressed, write snapshot with s3Key,
            # guard, publish_pointer.
            s3_client = session.client("s3", region_name=args.region)
            bucket = _flink_bucket(session, args.stage, args.region)
            ca_key = content_key(manifest.sync_id)
            upload_content_addressed(s3_client, bucket, ca_key, manifest_bytes)
            name_rows = (list(can_rows)
                         + [(r[0], r[1], r[2], None) for r in obd_rows]
                         + [(r[0], r[1], r[2], None) for r in custom_rows])
            write_version_snapshot(table, manifest, name_rows, s3_key=ca_key)
            import fwe_manifest_move_guard as _fmg
            # W7: read current pointer BEFORE the guard to detect races spanning the guard
            _pp_pk = f"DECODER#{args.manifest}#1"
            _pp_cb = table.get_item(Key={"pk": _pp_pk, "sk": "CURRENT_BUILD"}).get("Item")
            _pre_guard_pp_sync_id = _pp_cb.get("syncId") if _pp_cb else None
            guard = _fmg.run_guard_for_move(args.manifest, manifest.sync_id, args=args)
            if guard.verdict != "PASS":
                print(f"ERROR: guard STOP — {guard.report_md}", file=sys.stderr)
                return 2
            publish_pointer(table, args.manifest, manifest.sync_id, ca_key, guard,
                            s3=s3_client, bucket=bucket, expected_sync_id=_pre_guard_pp_sync_id)
            # W8: write args.out with the built bytes.
            with open(args.out, "wb") as f:
                f.write(manifest_bytes)
            print(f"  Wrote: {args.out}")
            print(f"  CURRENT_BUILD → {manifest.sync_id}")
            return 0

        # Write DDB snapshot BEFORE the binary so a Flink restart can resolve
        # names for the new sync_id even if the S3 upload is interrupted.
        # T3.1: Names for CAN, OBD, and DDB-sourced custom-decoding signals (not 901-909).
        name_rows = (list(can_rows)
                     + [(r[0], r[1], r[2], None) for r in obd_rows]
                     + [(r[0], r[1], r[2], None) for r in custom_rows])

        # W6: for --snapshot-only, we know the content-addressed key up front; pass it so
        # the MANIFEST item records s3Key.  For the default path, preserve any existing s3Key
        # that --snapshot-only wrote earlier (W-N2: put_item replaces the whole item, so we
        # must read and thread the value through rather than leaving it as None).
        if args.snapshot_only:
            _snap_s3_key = content_key(manifest.sync_id)
        else:
            _existing_manifest = table.get_item(
                Key={"pk": f"DECODER#{manifest.sync_id}#1", "sk": "MANIFEST"}
            ).get("Item")
            _snap_s3_key = _existing_manifest.get("s3Key") if _existing_manifest else None

        write_version_snapshot(table, manifest, name_rows, s3_key=_snap_s3_key)
        print(f"  Wrote DDB snapshot for {manifest.sync_id}"
              + (" (no CURRENT_BUILD pointer)" if args.snapshot_only else ""))

        with open(args.out, "wb") as f:
            f.write(manifest_bytes)
        print(f"  Wrote: {args.out}")

        if args.snapshot_only:
            # Upload content-addressed object; no pointer (spec D3 / MUST 5).
            s3_client = session.client("s3", region_name=args.region)
            bucket = _flink_bucket(session, args.stage, args.region)
            ca_key = content_key(manifest.sync_id)
            result = upload_content_addressed(s3_client, bucket, ca_key, manifest_bytes)
            print(f"  --snapshot-only: content-addressed upload → {ca_key} ({result})")
            return 0

        raise AssertionError("unreachable: main refuses a run without a mode flag before building a session")


def _run_check_sync_id(session, args, dm_pb2) -> int:
    """Read-only: rebuild from DDB, compare sync_id and bytes against S3. Exit 0 on match, 1 otherwise.

    Clients are built AFTER readonly_guard.install(session) so any accidental write raises.
    """
    from botocore.exceptions import ClientError

    sync_id = args.check_sync_id
    ddb = session.resource("dynamodb", region_name=args.region)
    table = ddb.Table(f"cms-{args.stage}-decoder-manifest")

    # Read MANIFEST item to find the s3Key. Without one there is no object to compare (no fallback key).
    manifest_item = table.get_item(Key={"pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST"}).get("Item")
    if not manifest_item or not manifest_item.get("s3Key"):
        print(f"  CHECK-SYNC-ID FAIL: pointer has no s3Key (MANIFEST item for {sync_id!r})", file=sys.stderr)
        return 1
    s3_key = manifest_item["s3Key"]

    # Read S3 object.
    try:
        bucket = _flink_bucket(session, args.stage, args.region)
        s3 = session.client("s3", region_name=args.region)
        s3_data = s3.get_object(Bucket=bucket, Key=s3_key)["Body"].read()
    except ClientError as exc:
        print(f"  CHECK-SYNC-ID FAIL: S3 error for {s3_key}: {exc.response['Error']['Code']}",
              file=sys.stderr)
        return 1

    # Rebuild from DDB.
    manifest_base = sync_id.rsplit("@", 1)[0] if "@" in sync_id else args.manifest
    can_rows = load_can_signals_from_ddb(session, args.stage, args.region, manifest_base)
    obd_rows = load_obd_signals_from_ddb(session, args.stage, args.region, manifest_base)
    custom_rows = load_custom_signals_from_ddb(session, args.stage, args.region, manifest_base)
    rebuilt = build_manifest(dm_pb2, can_rows, custom_rows, manifest_base, obd_rows=obd_rows)
    rebuilt_bytes = rebuilt.SerializeToString(deterministic=True)

    # Compare sync_id.
    if rebuilt.sync_id != sync_id:
        print(f"  CHECK-SYNC-ID FAIL: rebuilt sync_id {rebuilt.sync_id!r} != expected {sync_id!r}",
              file=sys.stderr)
        return 1

    # Compare bytes.
    if rebuilt_bytes != s3_data:
        print(f"  CHECK-SYNC-ID FAIL: rebuilt bytes ({len(rebuilt_bytes)} B) differ from "
              f"S3 object at {s3_key} ({len(s3_data)} B)", file=sys.stderr)
        return 1

    print(f"  CHECK-SYNC-ID PASS: {sync_id}")
    return 0


def _print_manifest_diff(built, ref) -> None:
    """Print a human-readable summary of differences between two DecoderManifest protos."""
    b_can = {s.signal_id: s for s in built.can_signals}
    r_can = {s.signal_id: s for s in ref.can_signals}
    added = sorted(set(b_can) - set(r_can))
    removed = sorted(set(r_can) - set(b_can))
    if added:
        print(f"  + {len(added)} CAN signal(s) in built but not in FILE: {added[:5]}{'…' if len(added)>5 else ''}")
    if removed:
        print(f"  - {len(removed)} CAN signal(s) in FILE but not in built: {removed[:5]}{'…' if len(removed)>5 else ''}")
    for sid in sorted(set(b_can) & set(r_can)):
        bs, rs = b_can[sid], r_can[sid]
        if bs.SerializeToString() != rs.SerializeToString():
            print(f"  ~ signal_id={sid} differs (e.g. length built={bs.length} ref={rs.length})")
            break  # one example is enough


if __name__ == "__main__":
    sys.exit(main())
