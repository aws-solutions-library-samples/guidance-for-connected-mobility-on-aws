# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Tests for T4.2b-A: stringSignalIds in write_version_snapshot and --backfill-string-ids mode.

Spec: .kiro/specs/2026-12-02-fwe-campaign-expressiveness

All tests run with fakes only (no AWS calls, no credentials required, system python3).

MUST 1 coverage — write_version_snapshot adds stringSignalIds to MANIFEST:
  1. Only STRING-typed signals appear in stringSignalIds (not FLOAT64 CAN signals)
  2. stringSignalIds is a sorted Python list (not a set) — DDB List type
  3. stringSignalIds is empty [] when no signal has primitive_type STRING
  4. Committed binary (cms-fleet-v3@2f4af75e458c) → stringSignalIds == [324, 901..909, 1317, 1336]

MUST 2 coverage — --backfill-string-ids mode:
  5. Uses update_item, never put_item (fake table raises on put_item)
  6. Exits 3 when S3 binary sync_id != CURRENT_BUILD syncId
  7. Exactly one update_item call on pk=DECODER#{sync_id}#1 / sk=MANIFEST
  8. ConditionExpression is present in the update_item call
  9. Exits 4 when update_item raises ConditionalCheckFailedException
  10. Exits 0 on successful update (idempotent re-run)
  11. --dry-run prints ids and calls no update_item
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
from unittest.mock import MagicMock, patch

import pytest

# ── add deployment/scripts to sys.path ───────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "../../.."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

# ── compile proto once; reuse if already imported (e.g. when run with _versioned) ─
_PROTO_SRC = os.path.join(
    _REPO_ROOT, "modules", "fwe-decode", "src", "main", "proto", "decoder_manifest.proto"
)
if "decoder_manifest_pb2" not in sys.modules:
    _PROTO_TMPDIR = tempfile.mkdtemp(prefix="t42b_decoder_manifest_pb2_")
    subprocess.check_call([
        "protoc",
        f"--python_out={_PROTO_TMPDIR}",
        f"--proto_path={os.path.dirname(_PROTO_SRC)}",
        _PROTO_SRC,
    ])
    if _PROTO_TMPDIR not in sys.path:
        sys.path.insert(0, _PROTO_TMPDIR)
import decoder_manifest_pb2 as dm_pb2  # noqa: E402

_BIN_PATH = os.path.join(_REPO_ROOT, "deployment", "fwe-config", "DecoderManifest.bin")

# ── import functions under test ───────────────────────────────────────────
from generate_decoder_manifest import (  # noqa: E402
    DECODER_NAME,
    _PTYPE_STRING,
    _run_backfill,
    build_manifest,
    write_version_snapshot,
)


# ══════════════════════════════════════════════════════════════════════════
# Shared fakes
# ══════════════════════════════════════════════════════════════════════════

class FakeTable:
    """Minimal DDB table fake that records put_item calls (re-used from versioned tests)."""

    def __init__(self):
        self.items: dict = {}
        self.call_log: list = []

    def put_item(self, Item):
        key = (Item["pk"], Item["sk"])
        self.items[key] = dict(Item)
        self.call_log.append(dict(Item))

    def get_item(self, Key):
        it = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": it} if it else {}


class BackfillFakeTable:
    """DDB table fake for --backfill-string-ids tests.

    Raises AssertionError on put_item (backfill must never call it).
    Records update_item calls.  Optionally raises ConditionalCheckFailedException.
    """

    def __init__(self, pointer_sync_id: str, raise_conditional_check: bool = False):
        self.pointer_sync_id = pointer_sync_id
        self.raise_conditional_check = raise_conditional_check
        self.update_item_calls: list[dict] = []

    def put_item(self, **kwargs):  # noqa: ANN001 — intentionally broad
        raise AssertionError("put_item must not be called during --backfill-string-ids")

    def get_item(self, Key):
        if Key.get("pk") == f"DECODER#{DECODER_NAME}#1" and Key.get("sk") == "CURRENT_BUILD":
            return {"Item": {"pk": Key["pk"], "sk": "CURRENT_BUILD",
                              "syncId": self.pointer_sync_id, "builtAt": 0}}
        return {}

    def update_item(self, **kwargs):
        self.update_item_calls.append(dict(kwargs))
        if self.raise_conditional_check:
            from botocore.exceptions import ClientError
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException",
                            "Message": "The conditional request failed"}},
                "UpdateItem",
            )


# ── helpers ───────────────────────────────────────────────────────────────

def _make_can_rows(count: int = 5) -> list:
    """Return (fqn, signal_id, interface_id, can_params) tuples — CAN / FLOAT64."""
    return [
        (f"Vehicle.Signal.{i}", i, "1", {
            "messageId": i * 10,
            "isBigEndian": False,
            "isSigned": False,
            "startBit": 0,
            "offset": 0.0,
            "factor": 1.0,
            "length": 8,
        })
        for i in range(1, count + 1)
    ]


def _build_binary(can_rows) -> tuple[bytes, str]:
    """Build manifest, return (serialized bytes, sync_id)."""
    m = build_manifest(dm_pb2, can_rows)
    return m.SerializeToString(deterministic=True), m.sync_id


def _run_backfill_main(monkeypatch, table: BackfillFakeTable, s3_body: bytes,
                       extra_args: list | None = None) -> int:
    """Run main() with --backfill-string-ids using the given fake table and S3 body."""
    import generate_decoder_manifest as gdm

    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table

    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"},
    ]}]}
    mock_s3 = MagicMock()
    mock_s3.get_object.return_value = {"Body": io.BytesIO(s3_body)}
    mock_session.client.side_effect = (
        lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3
    )

    argv = ["--stage", "test", "--region", "us-west-2", "--backfill-string-ids"]
    if extra_args:
        argv.extend(extra_args)

    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(argv)
    return rc


# ══════════════════════════════════════════════════════════════════════════
# MUST 1 — write_version_snapshot adds stringSignalIds
# ══════════════════════════════════════════════════════════════════════════

def test_string_signal_ids_only_string_typed():
    """stringSignalIds contains only signal IDs whose primitive_type == STRING.

    CAN signals get FLOAT64 (11); only the 9 DTC_INFO custom-decoding signals get STRING (12).
    """
    can_rows = _make_can_rows(5)
    m = build_manifest(dm_pb2, can_rows)
    table = FakeTable()
    write_version_snapshot(table, m, can_rows)

    sync_id = m.sync_id
    manifest_item = table.items[(f"DECODER#{sync_id}#1", "MANIFEST")]
    ids = manifest_item["stringSignalIds"]

    # CAN signals are FLOAT64 → must NOT appear
    can_ids = {r[1] for r in can_rows}
    for cid in can_ids:
        assert cid not in ids, f"CAN signal_id={cid} (FLOAT64) should not be in stringSignalIds"

    # 9 DTC_INFO signals (901-909) are STRING → must appear
    for sig_id in range(901, 910):
        assert sig_id in ids, f"DTC_INFO signal_id={sig_id} (STRING) must be in stringSignalIds"


def test_string_signal_ids_is_sorted_list_not_set():
    """stringSignalIds is a sorted Python list — DDB List type, never a set.

    data_processing_api.py:723 refuses a non-list; a set would cause a 400.
    """
    can_rows = _make_can_rows(3)
    m = build_manifest(dm_pb2, can_rows)
    table = FakeTable()
    write_version_snapshot(table, m, can_rows)

    sync_id = m.sync_id
    ids = table.items[(f"DECODER#{sync_id}#1", "MANIFEST")]["stringSignalIds"]

    assert isinstance(ids, list), f"stringSignalIds must be a list, got {type(ids)}"
    assert ids == sorted(ids), "stringSignalIds must be sorted"


def test_string_signal_ids_empty_when_no_strings():
    """stringSignalIds is [] (empty list) when no signal has primitive_type STRING.

    Build a manifest directly (not via build_manifest) so no STRING signals exist.
    """
    m = dm_pb2.DecoderManifest()
    m.sync_id = "cms-fleet-v3@empty"
    s = m.can_signals.add()
    s.signal_id = 42
    s.primitive_type = dm_pb2.FLOAT64

    table = FakeTable()
    write_version_snapshot(table, m, [])

    ids = table.items[("DECODER#cms-fleet-v3@empty#1", "MANIFEST")]["stringSignalIds"]
    assert isinstance(ids, list), "stringSignalIds must be a list even when empty"
    assert ids == [], f"Expected [], got {ids}"


def test_string_signal_ids_from_committed_binary():
    """The committed DecoderManifest.bin (cms-fleet-v3@2f4af75e458c, prompt 108 step 9) → stringSignalIds == [324, 901..909, 1317, 1336].

    T6.1 (spec 2a Group 6): 324 is Vehicle.MultiRisingEdgeTrigger, the custom-decoding STRING signal on the agent's
    NAMED_SIGNAL interface that multi_rising_edge_trigger writes its trigger names to; the API must treat it as STRING
    (CONDITION_SIGNAL_STRING if used in a comparison). Was [901..909] against the version 1 binary; added 1317
    (Vehicle.ExampleSomeipInterface.A1.S, SOMEIP STRING) in the stage-4 edge baseline (cms-fleet-v3@d76f627b24d4), and
    1336 (Vehicle.actuator9, the SOME/IP STRING actuator, T12.1) in the step 9 baseline (cms-fleet-v3@2f4af75e458c)."""
    with open(_BIN_PATH, "rb") as f:
        m = dm_pb2.DecoderManifest()
        m.ParseFromString(f.read())

    # Reconstruct name_rows from the binary's CAN signals
    name_rows = [
        (f"sig{s.signal_id}", s.signal_id, s.interface_id, {
            "messageId": s.message_id, "isBigEndian": s.is_big_endian,
            "isSigned": s.is_signed, "startBit": s.start_bit,
            "offset": s.offset, "factor": s.factor, "length": s.length,
        })
        for s in m.can_signals
    ]
    table = FakeTable()
    write_version_snapshot(table, m, name_rows)

    ids = table.items[(f"DECODER#{m.sync_id}#1", "MANIFEST")]["stringSignalIds"]
    assert isinstance(ids, list)
    assert ids == [324] + list(range(901, 910)) + [1317, 1336], f"Expected 324, 901-909, 1317 and 1336, got {ids}"
    mret = [c for c in m.custom_decoding_signals if c.signal_id == 324]
    assert len(mret) == 1
    assert (mret[0].interface_id, mret[0].custom_decoding_id, mret[0].primitive_type) == (
        "NAMED_SIGNAL", "Vehicle.MultiRisingEdgeTrigger", dm_pb2.STRING)


def test_ptype_string_constant_matches_proto():
    """_PTYPE_STRING == dm_pb2.STRING (12) — guards against proto enum changes."""
    assert _PTYPE_STRING == dm_pb2.STRING


# ══════════════════════════════════════════════════════════════════════════
# MUST 2 — --backfill-string-ids mode
# ══════════════════════════════════════════════════════════════════════════

def test_backfill_uses_update_item_not_put_item(monkeypatch):
    """Backfill calls update_item; put_item raises if called (mutant-a guard)."""
    s3_body, sync_id = _build_binary(_make_can_rows(3))
    table = BackfillFakeTable(pointer_sync_id=sync_id)

    rc = _run_backfill_main(monkeypatch, table, s3_body)

    assert rc == 0
    assert len(table.update_item_calls) >= 1, "update_item must have been called"


def test_backfill_exit_3_on_sync_id_mismatch(monkeypatch):
    """Exits 3 when S3 binary sync_id != CURRENT_BUILD syncId (mutant-c guard)."""
    s3_body, _sync_id = _build_binary(_make_can_rows(3))
    # Pointer points at a DIFFERENT sync_id
    table = BackfillFakeTable(pointer_sync_id="cms-fleet-v3@000000000000")

    rc = _run_backfill_main(monkeypatch, table, s3_body)

    assert rc == 3, f"Expected exit 3 on sync_id mismatch, got {rc}"
    assert table.update_item_calls == [], "update_item must not be called on sync_id mismatch"


def test_backfill_exact_one_update_item_on_manifest(monkeypatch):
    """Exactly ONE update_item call, targeting pk=DECODER#{sync_id}#1 / sk=MANIFEST."""
    s3_body, sync_id = _build_binary(_make_can_rows(4))
    table = BackfillFakeTable(pointer_sync_id=sync_id)

    rc = _run_backfill_main(monkeypatch, table, s3_body)

    assert rc == 0
    assert len(table.update_item_calls) == 1, (
        f"Expected exactly 1 update_item call, got {len(table.update_item_calls)}"
    )
    call = table.update_item_calls[0]
    assert call["Key"] == {"pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST"}, (
        f"Wrong Key: {call['Key']}"
    )


def test_backfill_update_expression_sets_string_signal_ids(monkeypatch):
    """UpdateExpression sets stringSignalIds via :ids."""
    s3_body, sync_id = _build_binary(_make_can_rows(2))
    table = BackfillFakeTable(pointer_sync_id=sync_id)

    _run_backfill_main(monkeypatch, table, s3_body)

    call = table.update_item_calls[0]
    assert "SET stringSignalIds = :ids" in call["UpdateExpression"], (
        f"Wrong UpdateExpression: {call['UpdateExpression']!r}"
    )
    ids = call["ExpressionAttributeValues"][":ids"]
    assert isinstance(ids, list), "ExpressionAttributeValues ':ids' must be a list"
    assert ids == list(range(901, 910)), f"Expected 901-909, got {ids}"


def test_backfill_condition_expression_present(monkeypatch):
    """ConditionExpression is present and non-empty in the update_item call (mutant-d guard).

    If the condition is dropped, a conflicting existing value would be silently overwritten
    instead of returning exit 4.
    """
    s3_body, sync_id = _build_binary(_make_can_rows(2))
    table = BackfillFakeTable(pointer_sync_id=sync_id)

    _run_backfill_main(monkeypatch, table, s3_body)

    call = table.update_item_calls[0]
    cond = call.get("ConditionExpression", "")
    assert cond, "ConditionExpression must be present and non-empty"
    # Must guard both the existence check and the idempotency check
    assert "attribute_exists(pk)" in cond, f"Missing attribute_exists(pk): {cond!r}"
    assert "attribute_not_exists(stringSignalIds)" in cond, (
        f"Missing attribute_not_exists(stringSignalIds): {cond!r}"
    )
    assert "stringSignalIds = :ids" in cond, (
        f"Missing idempotency guard 'stringSignalIds = :ids': {cond!r}"
    )


def test_backfill_exit_4_on_conditional_check_failed(monkeypatch):
    """Exits 4 when update_item raises ConditionalCheckFailedException (mutant-d guard).

    Simulates the case where a different stringSignalIds already exists in DDB.
    """
    s3_body, sync_id = _build_binary(_make_can_rows(3))
    table = BackfillFakeTable(pointer_sync_id=sync_id, raise_conditional_check=True)

    rc = _run_backfill_main(monkeypatch, table, s3_body)

    assert rc == 4, f"Expected exit 4 on ConditionalCheckFailedException, got {rc}"


def test_backfill_success_exit_0(monkeypatch):
    """Exits 0 and calls update_item when sync_ids match and no conflict."""
    s3_body, sync_id = _build_binary(_make_can_rows(2))
    table = BackfillFakeTable(pointer_sync_id=sync_id)

    rc = _run_backfill_main(monkeypatch, table, s3_body)

    assert rc == 0
    assert len(table.update_item_calls) == 1


def test_backfill_dry_run_no_update_item(monkeypatch):
    """With --dry-run, no update_item is called; exits 0."""
    s3_body, sync_id = _build_binary(_make_can_rows(2))
    table = BackfillFakeTable(pointer_sync_id=sync_id)

    rc = _run_backfill_main(monkeypatch, table, s3_body, extra_args=["--dry-run"])

    assert rc == 0
    assert table.update_item_calls == [], "update_item must not be called under --dry-run"
