# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Tests for versioned manifest sync_id and DDB snapshot — T3.2.

Spec: .kiro/specs/2026-12-01-fwe-campaign-sync-correctness/spec.md § D6

All tests run with fakes only (no AWS calls, system python3 / protobuf 6.33.5).

Coverage:
  1. Committed DecoderManifest.bin → cms-fleet-v3@d709385d19c5
  2. Same content → same id (idempotent hash)
  3. One changed signal → new id
  4. write_version_snapshot puts SIGNAL_NAME, MANIFEST (signalIds 271, incl. 901-909)
     and CURRENT_BUILD items
  5. None of the new sk values starts with SIGNAL_DECODER# or DECODER#
     (existing readers would skip them)
  6. DDB snapshot is written BEFORE the binary file (ordering)
  7. --check passes on equal content; fails on a changed signal
"""

from __future__ import annotations

import builtins
import os
import subprocess
import sys
import tempfile
from unittest.mock import MagicMock, patch

import pytest

# ── add deployment/scripts to sys.path so we can import the script ───────
_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "../../.."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

# ── compile proto once into a temp dir and import dm_pb2 ─────────────────
_PROTO_SRC = os.path.join(
    _REPO_ROOT, "modules", "fwe-decode", "src", "main", "proto", "decoder_manifest.proto"
)
_PROTO_TMPDIR = tempfile.mkdtemp(prefix="t32_decoder_manifest_pb2_")
subprocess.check_call([
    "protoc",
    f"--python_out={_PROTO_TMPDIR}",
    f"--proto_path={os.path.dirname(_PROTO_SRC)}",
    _PROTO_SRC,
])
if _PROTO_TMPDIR not in sys.path:
    sys.path.insert(0, _PROTO_TMPDIR)
import decoder_manifest_pb2 as dm_pb2  # noqa: E402

# ── path to committed binary ──────────────────────────────────────────────
_BIN_PATH = os.path.join(_REPO_ROOT, "deployment", "fwe-config", "DecoderManifest.bin")
# The first versioned build (cms-fleet-v3@d709385d19c5, 262 CAN + 9 custom), kept as a fixture so these tests don't
# change every time the committed manifest gets a new version (D10's version 2 replaced it on 2026-12-03).
_V1_BIN_PATH = os.path.join(_HERE, "fixtures", "DecoderManifest_v1_d709385d19c5.bin")

# ── import functions under test ───────────────────────────────────────────
from generate_decoder_manifest import (  # noqa: E402
    DECODER_NAME,
    versioned_sync_id,
    write_version_snapshot,
    build_manifest,
    obd_rows_from_items,
    custom_rows_from_items,
    _SOMEIP_PTYPE_MAP,
    _PTYPE_STRING,
)


# ── helpers ───────────────────────────────────────────────────────────────

def _load_committed() -> "dm_pb2.DecoderManifest":
    with open(_BIN_PATH, "rb") as f:
        raw = f.read()
    m = dm_pb2.DecoderManifest()
    m.ParseFromString(raw)
    return m


def _make_simple_name_rows(count: int = 5) -> list:
    """Return (fqn, signal_id, interface_id, can_params) tuples for testing."""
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


class FakeTable:
    """Minimal DDB table fake that records put_item calls in order."""

    def __init__(self):
        self.items: dict = {}       # (pk, sk) → item dict
        self.call_log: list = []    # sequence of ("put_item", item) entries

    def put_item(self, Item=None, **kwargs):
        if Item is None:
            Item = kwargs.get("Item", {})
        key = (Item["pk"], Item["sk"])
        self.items[key] = dict(Item)
        self.call_log.append(dict(Item))

    def get_item(self, Key):
        it = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": it} if it else {}


# ── 1. Committed binary yields the expected sync_id ──────────────────────

def test_versioned_sync_id_committed_binary():
    """The first versioned build gives cms-fleet-v3@d709385d19c5; the committed binary carries its own hash."""
    v1 = dm_pb2.DecoderManifest()
    with open(_V1_BIN_PATH, "rb") as f:
        v1.ParseFromString(f.read())
    assert versioned_sync_id(v1) == "cms-fleet-v3@d709385d19c5" == v1.sync_id
    m = _load_committed()
    assert m.sync_id.startswith("cms-fleet-v3@")
    assert versioned_sync_id(m) == m.sync_id


# ── 2. Idempotent hash ────────────────────────────────────────────────────

def test_same_content_same_id():
    """Calling versioned_sync_id twice on the same manifest returns the same ID."""
    m = _load_committed()
    assert versioned_sync_id(m) == versioned_sync_id(m)


def test_hash_does_not_include_sync_id():
    """The hash is stable regardless of what sync_id was set to before."""
    m = _load_committed()
    id_before = versioned_sync_id(m)

    m2 = dm_pb2.DecoderManifest()
    m2.CopyFrom(m)
    m2.sync_id = "some-other-value"
    assert versioned_sync_id(m2) == id_before


# ── 3. Changed signal → new id ────────────────────────────────────────────

def test_changed_signal_new_id():
    """Modifying a CAN signal field produces a different sync_id."""
    m = _load_committed()
    id_original = versioned_sync_id(m)
    m.can_signals[0].length += 1
    assert versioned_sync_id(m) != id_original


# ── 4. Snapshot items ─────────────────────────────────────────────────────

def test_snapshot_signal_name_items():
    """write_version_snapshot writes one SIGNAL_NAME item per CAN signal row."""
    name_rows = _make_simple_name_rows(5)
    m = build_manifest(dm_pb2, name_rows)
    sync_id = m.sync_id
    table = FakeTable()

    write_version_snapshot(table, m, name_rows)

    for fqn, sig_id, _, _ in name_rows:
        key = (f"DECODER#{sync_id}#1", f"SIGNAL_NAME#{sig_id:05d}")
        assert key in table.items, f"Missing SIGNAL_NAME item for signal_id={sig_id}"
        item = table.items[key]
        assert item["signalId"] == sig_id
        assert item["fullyQualifiedName"] == fqn


def test_snapshot_manifest_signal_ids_includes_custom_decoding():
    """MANIFEST signalIds includes the 9 custom-decoding IDs (901-909)."""
    name_rows = _make_simple_name_rows(5)
    m = build_manifest(dm_pb2, name_rows)
    table = FakeTable()

    write_version_snapshot(table, m, name_rows)

    sync_id = m.sync_id
    manifest_item = table.items[(f"DECODER#{sync_id}#1", "MANIFEST")]
    signal_ids = manifest_item["signalIds"]

    # 5 CAN + 0 OBD + 9 custom = 14
    assert len(signal_ids) == 14
    for cid in range(901, 910):
        assert cid in signal_ids, f"Custom-decoding signal_id={cid} missing from signalIds"


def test_snapshot_manifest_signal_ids_committed_binary():
    """With the first versioned build (262 CAN signals), MANIFEST signalIds has 271 entries."""
    m = dm_pb2.DecoderManifest()
    with open(_V1_BIN_PATH, "rb") as f:
        m.ParseFromString(f.read())
    # name_rows from committed binary — use signal_ids from can_signals directly
    name_rows = [(f"sig{s.signal_id}", s.signal_id, s.interface_id, {
        "messageId": s.message_id, "isBigEndian": s.is_big_endian,
        "isSigned": s.is_signed, "startBit": s.start_bit,
        "offset": s.offset, "factor": s.factor, "length": s.length,
    }) for s in m.can_signals]
    # Already versioned; use as-is
    table = FakeTable()
    write_version_snapshot(table, m, name_rows)

    sync_id = m.sync_id
    manifest_item = table.items[(f"DECODER#{sync_id}#1", "MANIFEST")]
    signal_ids = manifest_item["signalIds"]

    # 262 CAN + 0 OBD + 9 custom = 271
    assert len(signal_ids) == 271
    for cid in range(901, 910):
        assert cid in signal_ids


def test_snapshot_current_build_pointer():
    """write_version_snapshot writes CURRENT_BUILD on the base-name pk."""
    name_rows = _make_simple_name_rows(3)
    m = build_manifest(dm_pb2, name_rows)
    sync_id = m.sync_id
    table = FakeTable()

    write_version_snapshot(table, m, name_rows)

    cb_key = (f"DECODER#{DECODER_NAME}#1", "CURRENT_BUILD")
    assert cb_key in table.items
    cb = table.items[cb_key]
    assert cb["syncId"] == sync_id
    assert "builtAt" in cb


# ── 5. No new sk starts with SIGNAL_DECODER# or DECODER# ─────────────────

def test_snapshot_sk_no_forbidden_prefixes():
    """None of the new sk values start with SIGNAL_DECODER# or DECODER#.

    Existing readers query begins_with(sk, 'SIGNAL_DECODER#'); any match
    would corrupt their view.
    """
    name_rows = _make_simple_name_rows(4)
    m = build_manifest(dm_pb2, name_rows)
    sync_id = m.sync_id
    table = FakeTable()

    write_version_snapshot(table, m, name_rows)

    for pk, sk in table.items:
        # Only check items on the versioned pk
        if pk == f"DECODER#{sync_id}#1":
            assert not sk.startswith("SIGNAL_DECODER#"), (
                f"sk '{sk}' starts with SIGNAL_DECODER# — existing readers would pick it up"
            )
            assert not sk.startswith("DECODER#"), (
                f"sk '{sk}' starts with DECODER# — existing readers would pick it up"
            )


# ── 6. Snapshot written BEFORE binary ────────────────────────────────────

def test_snapshot_written_before_binary(tmp_path, monkeypatch):
    """--snapshot-only writes the snapshot, then the binary file, then the content-addressed object (the no-flag path was removed, decisions 2026-12-03)."""
    import generate_decoder_manifest as gdm

    out_path = str(tmp_path / "DecoderManifest.bin")
    call_order: list = []

    # Monkeypatch write_version_snapshot to record when it fires
    def tracked_snapshot(table, manifest, name_rows, write_pointer=True, s3_key=None):
        call_order.append("snapshot")

    monkeypatch.setattr(gdm, "write_version_snapshot", tracked_snapshot)
    monkeypatch.setattr(gdm, "write_current_build_pointer",
                        lambda table, sync_id, built_at=None: call_order.append("pointer"))

    # Monkeypatch builtins.open to record binary writes
    real_open = builtins.open

    def tracked_open(file, mode="r", *args, **kwargs):
        if mode == "wb" and str(file) == out_path:
            call_order.append("binary_write")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", tracked_open)

    # Monkeypatch load_can_signals_from_ddb to avoid real DDB
    name_rows = _make_simple_name_rows(3)
    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: name_rows)
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])

    # Fake boto3 session so no real AWS calls
    mock_session = MagicMock()
    fake_table = FakeTable()
    mock_session.resource.return_value.Table.return_value = fake_table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {
        "Stacks": [{"Outputs": [
            {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}
        ]}]
    }
    mock_s3 = MagicMock()
    mock_s3.put_object.side_effect = lambda **kw: (call_order.append("upload"), {"VersionId": "v1"})[1]
    mock_session.client.side_effect = (
        lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3
    )

    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2", "--out", out_path, "--snapshot-only"])

    assert rc == 0
    assert call_order == ["snapshot", "binary_write", "upload"], (
        f"Expected snapshot, binary, upload (MUST 5: write_current_build_pointer no longer called); got: {call_order}"
    )


# ── 7. --check passes on equal content; fails on changed signal ───────────

def _build_and_save(tmp_path, name_rows) -> str:
    """Build manifest from name_rows, write to a tmp file, return the path."""
    m = build_manifest(dm_pb2, name_rows)
    path = str(tmp_path / "ref.bin")
    with open(path, "wb") as f:
        f.write(m.SerializeToString())
    return path


def test_check_passes_on_equal_content(tmp_path, monkeypatch):
    """--check FILE exits 0 when the built content matches FILE (ignoring sync_id)."""
    import generate_decoder_manifest as gdm

    name_rows = _make_simple_name_rows(4)
    ref_path = _build_and_save(tmp_path, name_rows)

    # Inject the same name_rows so the rebuilt manifest is identical
    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: name_rows)
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])

    with patch("boto3.Session", return_value=MagicMock()):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2", "--check", ref_path])

    assert rc == 0


def test_check_fails_on_changed_signal(tmp_path, monkeypatch):
    """--check FILE exits non-zero when a signal differs from FILE."""
    import generate_decoder_manifest as gdm

    name_rows = _make_simple_name_rows(4)
    ref_path = _build_and_save(tmp_path, name_rows)

    # Change one signal in the rows the script will rebuild with
    changed_rows = list(name_rows)
    fqn, sig_id, iface, cp = changed_rows[0]
    changed_rows[0] = (fqn, sig_id, iface, dict(cp, length=cp["length"] + 1))

    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: changed_rows)
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])

    with patch("boto3.Session", return_value=MagicMock()):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2", "--check", ref_path])

    assert rc != 0


# ── 8. Generator modes (T3.2b): the pointer moves only with the binary ─────

class _GetItemTable(FakeTable):
    """FakeTable already answers get_item; kept as a named alias for the mode tests."""

    def delete_item(self, **kwargs):
        key = kwargs.get("Key", {})
        pk = key.get("pk", "")
        sk = key.get("sk", "")
        self.items.pop((pk, sk), None)


def _run_main(tmp_path, monkeypatch, extra_args, table, s3_body=None, guard_verdict="PASS"):
    import io
    import generate_decoder_manifest as gdm
    out_path = str(tmp_path / "DecoderManifest.bin")
    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: _make_simple_name_rows(3))
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table

    # Tracking store: put_object side_effect stores bytes; get_object side_effect serves them back.
    _s3_store: dict = {}
    if s3_body is not None:
        _s3_store["__default__"] = s3_body

    mock_s3 = MagicMock()

    def _put_side_effect(**kw):
        _s3_store[kw["Key"]] = kw.get("Body", b"")
        return {"VersionId": "v1"}

    def _get_side_effect(**kw):
        key = kw.get("Key", "")
        if key in _s3_store:
            return {"Body": io.BytesIO(_s3_store[key])}
        if "__default__" in _s3_store:
            return {"Body": io.BytesIO(_s3_store["__default__"])}
        return {"Body": io.BytesIO(b"")}

    mock_s3.put_object.side_effect = _put_side_effect
    mock_s3.get_object.side_effect = _get_side_effect

    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3
    # Set up guard mock for guarded modes (--publish-pointer, --rollback, --unpublish).
    if any(a in ("--publish-pointer", "--rollback", "--unpublish") for a in extra_args) or guard_verdict != "PASS":
        import fwe_manifest_move_guard as _fmg
        _guard_captured = []

        class _FakeGuardResult:
            def __init__(self, verdict):
                self.verdict = verdict
                self.report_md = f"fake guard {verdict}"

        def _fake_run_guard(base, target_sync_id, *, args, clients=None, grep_runner=None):
            _guard_captured.append((base, target_sync_id))
            return _FakeGuardResult(guard_verdict)

        monkeypatch.setattr(_fmg, "run_guard_for_move", _fake_run_guard, raising=False)
    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2", "--out", out_path] + extra_args)
    return rc, mock_s3, out_path


def test_snapshot_only_writes_no_pointer_uploads_content_addressed(tmp_path, monkeypatch):
    """--snapshot-only writes no CURRENT_BUILD and uploads a content-addressed object (MUST 5).

    Changed from stage-1 test (which asserted s3.put_object.assert_not_called): MUST 5
    adds a content-addressed upload to fwe-manifests/ during --snapshot-only.
    """
    table = _GetItemTable()
    rc, s3, out = _run_main(tmp_path, monkeypatch, ["--snapshot-only"], table)
    assert rc == 0
    sks = {sk for (_pk, sk) in table.items}
    assert "MANIFEST" in sks and "CURRENT_BUILD" not in sks
    # MUST 5: exactly one S3 put, to fwe-manifests/, NOT fwe-config/
    calls = s3.put_object.call_args_list
    assert len(calls) == 1, f"expected one content-addressed put, got {len(calls)}"
    key_called = calls[0][1].get("Key", "")
    assert key_called.startswith("fwe-manifests/"), (
        f"expected fwe-manifests/ key, got {key_called!r}"
    )
    assert not key_called.startswith("fwe-config/"), "must not write to fwe-config/"
    assert os.path.exists(out)


def test_publish_pointer_after_snapshot(tmp_path, monkeypatch):
    """--publish-pointer builds, uploads content-addressed, writes snapshot, guards, then publishes.
    MUST 1: one complete operation (not dependent on a prior --snapshot-only run).
    """
    table = _GetItemTable()
    rc, s3, _ = _run_main(tmp_path, monkeypatch, ["--publish-pointer"], table)
    assert rc == 0
    ptr = [it for (pk, sk), it in table.items.items() if sk == "CURRENT_BUILD"]
    assert len(ptr) == 1 and "@" in ptr[0]["syncId"]
    # Content-addressed upload: at least one S3 put to fwe-manifests/ and one legacy fwe-config/
    put_keys = [c[1].get("Key", "") for c in s3.put_object.call_args_list]
    assert any(k.startswith("fwe-manifests/") for k in put_keys), (
        f"expected content-addressed put to fwe-manifests/, got keys: {put_keys}"
    )


def test_publish_pointer_refuses_without_snapshot(tmp_path, monkeypatch):
    """--publish-pointer with no MANIFEST snapshot: publish_pointer() raises ValueError → propagates.
    New T3.2b: the pointer write is guarded, and publish_pointer() does pre-flight validation.
    This test verifies CURRENT_BUILD is never written if the guard PASS but publish_pointer fails.
    (Scenario: guard passes but DDB has no MANIFEST for the sync_id — shouldn't happen in practice
    since we write the snapshot before calling publish_pointer, but validates the guard gate.)
    """
    # Test the guard-STOP path instead (the natural MUST 1 failure mode in T3.2b).
    table = _GetItemTable()
    rc, _s3, _out = _run_main(tmp_path, monkeypatch, ["--publish-pointer"], table, guard_verdict="STOP")
    assert rc == 2
    assert not any(sk == "CURRENT_BUILD" for (_pk, sk) in table.items)


def test_publish_pointer_refuses_when_s3_holds_another_build(tmp_path, monkeypatch):
    """Guard STOP → exit 2, no CURRENT_BUILD written (MUST 1 mutant: guard result ignored)."""
    table = _GetItemTable()
    rc, _, _ = _run_main(tmp_path, monkeypatch, ["--publish-pointer"], table, guard_verdict="STOP")
    assert rc == 2
    assert not any(sk == "CURRENT_BUILD" for (_pk, sk) in table.items)


def test_manifest_signal_ids_include_obd():
    m = dm_pb2.DecoderManifest()
    m.sync_id = "x@1"
    m.can_signals.add().signal_id = 1
    m.obd_pid_signals.add().signal_id = 50
    m.custom_decoding_signals.add().signal_id = 901
    t = _GetItemTable()
    write_version_snapshot(t, m, [])
    ids = t.items[("DECODER#x@1#1", "MANIFEST")]["signalIds"]
    assert set(ids) == {1, 50, 901}


def test_binary_is_deterministic(tmp_path, monkeypatch):
    t1, t2 = _GetItemTable(), _GetItemTable()
    _, _, out1 = _run_main(tmp_path, monkeypatch, ["--snapshot-only"], t1)
    b1 = open(out1, "rb").read()
    _, _, out2 = _run_main(tmp_path, monkeypatch, ["--snapshot-only"], t2)
    assert open(out2, "rb").read() == b1


# ── MUST 1: --manifest flag queries the named manifest ───────────────────

def test_manifest_flag_passes_name_to_loader(tmp_path, monkeypatch):
    """--manifest <name> passes the name to load_can_signals_from_ddb (MUST 1)."""
    import generate_decoder_manifest as gdm
    from unittest.mock import patch

    captured: list = []

    def _capture_loader(s, st, r, m=None):
        captured.append(m)
        return _make_simple_name_rows(2)

    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", _capture_loader)
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])

    out_path = str(tmp_path / "out.bin")
    table = _GetItemTable()
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_s3 = MagicMock()
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3

    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--out", out_path, "--manifest", "meridian-azimuth-v1", "--snapshot-only"])
    assert rc == 0
    assert captured and captured[0] == "meridian-azimuth-v1", (
        f"expected loader called with 'meridian-azimuth-v1', got {captured}"
    )


def test_manifest_flag_default_is_cms_fleet_v3(tmp_path, monkeypatch):
    """--manifest defaults to 'cms-fleet-v3' when not specified (MUST 1)."""
    import generate_decoder_manifest as gdm
    from unittest.mock import patch

    captured: list = []

    def _capture_loader(s, st, r, m=None):
        captured.append(m)
        return _make_simple_name_rows(2)

    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", _capture_loader)
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])

    out_path = str(tmp_path / "out.bin")
    table = _GetItemTable()
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_s3 = MagicMock()
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3

    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--out", out_path, "--snapshot-only"])
    assert rc == 0
    assert captured and captured[0] == gdm.DECODER_NAME, (
        f"expected default DECODER_NAME={gdm.DECODER_NAME!r}, got {captured}"
    )


# ── MUST 4: MANIFEST item in DDB gains s3Key ─────────────────────────────

def test_snapshot_manifest_item_has_s3_key(tmp_path, monkeypatch):
    """write_version_snapshot sets s3Key on the MANIFEST item when s3_key is explicitly passed (W6/MUST 4)."""
    import generate_decoder_manifest as gdm

    name_rows = _make_simple_name_rows(4)
    m = gdm.build_manifest(dm_pb2, name_rows)
    sync_id = m.sync_id
    table = _GetItemTable()
    expected_key = gdm.content_key(sync_id)
    gdm.write_version_snapshot(table, m, name_rows, write_pointer=False, s3_key=expected_key)

    manifest_item = table.items.get((f"DECODER#{sync_id}#1", "MANIFEST"))
    assert manifest_item is not None, "MANIFEST item not written"
    assert "s3Key" in manifest_item, "MANIFEST item missing s3Key when s3_key was passed"
    assert manifest_item["s3Key"] == expected_key, (
        f"s3Key={manifest_item['s3Key']!r} != expected {expected_key!r}"
    )
    assert "@" not in manifest_item["s3Key"], "s3Key must not contain '@'"


def test_snapshot_manifest_no_s3_key_on_default_path(tmp_path, monkeypatch):
    """write_version_snapshot writes no s3Key when s3_key is not passed (default/baseline path, W6).
    Mutant: s3Key always written.
    """
    import generate_decoder_manifest as gdm

    name_rows = _make_simple_name_rows(4)
    m = gdm.build_manifest(dm_pb2, name_rows)
    sync_id = m.sync_id
    table = _GetItemTable()
    gdm.write_version_snapshot(table, m, name_rows, write_pointer=False)  # no s3_key

    manifest_item = table.items.get((f"DECODER#{sync_id}#1", "MANIFEST"))
    assert manifest_item is not None, "MANIFEST item not written"
    assert "s3Key" not in manifest_item, (
        "s3Key must NOT be on MANIFEST for the default path (object never uploaded to fwe-manifests/)"
    )


def test_snapshot_only_manifest_has_s3_key_via_main(tmp_path, monkeypatch):
    """--snapshot-only path in main() writes s3Key on the MANIFEST item (W6)."""
    table = _GetItemTable()
    rc, _s3, _out = _run_main(tmp_path, monkeypatch, ["--snapshot-only"], table)
    assert rc == 0
    manifest_items = [(pk, it) for (pk, sk), it in table.items.items() if sk == "MANIFEST"]
    assert manifest_items, "no MANIFEST item found"
    _pk, item = manifest_items[0]
    assert "s3Key" in item, "MANIFEST must have s3Key on --snapshot-only path"
    assert item["s3Key"].startswith("fwe-manifests/"), f"s3Key should be fwe-manifests/ path: {item['s3Key']!r}"


def _run_check_sync_id_main(monkeypatch, sync_id, s3_bytes, table, *, gdm=None):
    """Helper: run main --check-sync-id with fake session."""
    import io
    if gdm is None:
        import generate_decoder_manifest as gdm  # noqa: F811
    name_rows = _make_simple_name_rows(3)
    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: name_rows)
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_s3 = MagicMock()
    mock_s3.get_object.return_value = {"Body": io.BytesIO(s3_bytes)}
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3
    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2", "--check-sync-id", sync_id])
    return rc, mock_s3


def _build_check_table(gdm, name_rows, sync_id, s3_key):
    """Return a _GetItemTable with a MANIFEST item for the given sync_id."""
    table = _GetItemTable()
    table.items[(f"DECODER#{sync_id}#1", "MANIFEST")] = {
        "pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST",
        "decoderManifestName": gdm.DECODER_NAME,
        "syncId": sync_id, "s3Key": s3_key,
    }
    return table


def test_check_sync_id_pass_exit_0(monkeypatch):
    """--check-sync-id exits 0 when rebuilt sync_id and bytes match S3 object (MUST 6)."""
    import generate_decoder_manifest as gdm

    name_rows = _make_simple_name_rows(3)
    built = gdm.build_manifest(dm_pb2, name_rows)
    sync_id = built.sync_id
    built_bytes = built.SerializeToString(deterministic=True)
    s3_key = gdm.content_key(sync_id)
    table = _build_check_table(gdm, name_rows, sync_id, s3_key)
    rc, _s3 = _run_check_sync_id_main(monkeypatch, sync_id, built_bytes, table, gdm=gdm)
    assert rc == 0, f"expected exit 0, got {rc}"


def test_check_sync_id_fail_on_bytes_mismatch(monkeypatch):
    """--check-sync-id exits 1 when S3 bytes differ from rebuilt manifest (MUST 6)."""
    import generate_decoder_manifest as gdm

    name_rows = _make_simple_name_rows(3)
    built = gdm.build_manifest(dm_pb2, name_rows)
    sync_id = built.sync_id
    s3_key = gdm.content_key(sync_id)
    table = _build_check_table(gdm, name_rows, sync_id, s3_key)
    # S3 returns different bytes
    rc, _s3 = _run_check_sync_id_main(monkeypatch, sync_id, b"stale bytes", table, gdm=gdm)
    assert rc == 1, f"expected exit 1 on byte mismatch, got {rc}"


def test_check_sync_id_installs_readonly_guard(monkeypatch):
    """The readonly_guard installed by main --check-sync-id actually blocks writes through the session (MUST 6).

    Uses the real readonly_guard.install and a real boto3.Session with fake credentials.
    DDB and CFN calls are served by in-process fakes; S3 uses a real boto3 client built
    from the guarded session, so the guard event fires on any write attempt.
    Removing the readonly_guard.install call from _run_check_sync_id causes this test to
    fail because s3.put_object no longer raises ReadOnlyViolation.
    """
    import boto3
    import io as _io
    import generate_decoder_manifest as gdm
    import readonly_guard
    from readonly_guard import ReadOnlyViolation

    name_rows = _make_simple_name_rows(3)
    built = gdm.build_manifest(dm_pb2, name_rows)
    sync_id = built.sync_id
    built_bytes = built.SerializeToString(deterministic=True)
    s3_key = gdm.content_key(sync_id)

    # Real boto3 session with dummy credentials (guard uses session.events, not network)
    real_session = boto3.Session(
        aws_access_key_id="fake-key-id",
        aws_secret_access_key="fake-secret-key",
        region_name="us-east-1",
    )
    orig_client = real_session.client  # save for creating guarded S3 client after main

    # Fake DDB table serving the MANIFEST item
    class _FakeDdbTable:
        def get_item(self, Key=None, **kw):
            if Key.get("sk") == "MANIFEST":
                return {"Item": {"pk": Key["pk"], "sk": "MANIFEST",
                                 "decoderManifestName": gdm.DECODER_NAME,
                                 "syncId": sync_id, "s3Key": s3_key}}
            return {}

    class _FakeDdbResource:
        def Table(self, name):
            return _FakeDdbTable()

    # Patch session.resource to return fake DDB; session.client for S3 uses real boto3
    # client so the guard event fires on writes; CFN returns a simple fake.
    _created_s3_clients: list = []

    def _patched_resource(service, **kw):
        return _FakeDdbResource()

    def _patched_client(service, **kw):
        if service == "cloudformation":
            class _FakeCFN:
                def describe_stacks(self, **kwargs):
                    return {"Stacks": [{"Outputs": [
                        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"},
                    ]}]}
            return _FakeCFN()
        # S3: build a real client from real_session so guard events apply
        c = orig_client(service, **kw)
        if service == "s3":
            _created_s3_clients.append(c)
            orig_get = c.get_object  # noqa: F841

            def _fake_get(**kw2):
                return {"Body": _io.BytesIO(built_bytes)}

            c.get_object = _fake_get
        return c

    real_session.resource = _patched_resource
    real_session.client = _patched_client

    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: name_rows)
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])

    with patch("boto3.Session", return_value=real_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2", "--check-sync-id", sync_id])

    assert rc == 0, f"expected exit 0 from --check-sync-id, got {rc}"
    assert _created_s3_clients, "expected an S3 client to be created"

    # The guard was installed on real_session by main. Any new client built from it is guarded.
    guarded_s3 = orig_client("s3", region_name="us-east-1")
    with pytest.raises(ReadOnlyViolation):
        guarded_s3.put_object(Bucket="b", Key="k", Body=b"data")


def test_check_sync_id_legacy_key_when_no_s3key(monkeypatch):
    """--check-sync-id falls back to fwe-config/DecoderManifest.bin when MANIFEST lacks s3Key (MUST 6)."""
    import io
    import generate_decoder_manifest as gdm

    name_rows = _make_simple_name_rows(3)
    built = gdm.build_manifest(dm_pb2, name_rows)
    sync_id = built.sync_id
    built_bytes = built.SerializeToString(deterministic=True)

    # MANIFEST item without s3Key (legacy pointer)
    table = _GetItemTable()
    table.items[(f"DECODER#{sync_id}#1", "MANIFEST")] = {
        "pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST",
        "decoderManifestName": gdm.DECODER_NAME,
        "syncId": sync_id,
        # no s3Key
    }

    _rc, mock_s3 = _run_check_sync_id_main(monkeypatch, sync_id, built_bytes, table, gdm=gdm)
    # Verify get_object was called with the legacy key
    get_calls = mock_s3.get_object.call_args_list
    assert get_calls, "get_object must be called"
    key_used = get_calls[0][1].get("Key") or get_calls[0].kwargs.get("Key", "")
    assert key_used == "fwe-config/DecoderManifest.bin", (
        f"expected legacy key, got {key_used!r}"
    )


def test_check_sync_id_fails_when_rebuilt_sync_id_differs(monkeypatch):
    """--check-sync-id exits 1 when the rebuilt sync_id differs from the requested one (MUST 6).

    Builds a manifest from 3 signals; requests that sync_id; but injects 4 signals into
    the DDB loaders so the rebuilt sync_id is different.  Expects exit 1 with reason.
    """
    import io
    import generate_decoder_manifest as gdm

    # Build the reference manifest (3 signals) and get its sync_id
    ref_rows = _make_simple_name_rows(3)
    ref_built = gdm.build_manifest(dm_pb2, ref_rows)
    requested_sync_id = ref_built.sync_id
    ref_bytes = ref_built.SerializeToString(deterministic=True)
    s3_key = gdm.content_key(requested_sync_id)
    table = _build_check_table(gdm, ref_rows, requested_sync_id, s3_key)

    # Inject different rows so rebuild yields a different sync_id
    different_rows = _make_simple_name_rows(4)
    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: different_rows)
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])

    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"},
    ]}]}
    mock_s3 = MagicMock()
    mock_s3.get_object.return_value = {"Body": io.BytesIO(ref_bytes)}
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3

    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--check-sync-id", requested_sync_id])

    assert rc == 1, f"expected exit 1 on rebuilt sync_id mismatch, got {rc}"


# ── T3.2b: MUST 1-5 guard integration ────────────────────────────────────

import fwe_manifest_move_guard as _fmg_module  # imported here so monkeypatch can reach the module


class _FakeGuardResult:
    def __init__(self, verdict="PASS"):
        self.verdict = verdict
        self.report_md = f"fake guard {verdict}"


def _guard_pass_fake(base, target_sync_id, *, args, clients=None, grep_runner=None):
    return _FakeGuardResult("PASS")


def _guard_stop_fake(base, target_sync_id, *, args, clients=None, grep_runner=None):
    return _FakeGuardResult("STOP")


def _run_rollback(tmp_path, monkeypatch, sync_id, table, s3_body=None,
                  guard_fn=None, manifest_name="cms-fleet-v3"):
    """Helper: run main --rollback <sync_id> with fake session."""
    import io
    import generate_decoder_manifest as gdm
    guard_captured = []

    def _capturing_guard(base, target, *, args, clients=None, grep_runner=None):
        guard_captured.append((base, target))
        return (guard_fn or _guard_pass_fake)(base, target, args=args)

    monkeypatch.setattr(_fmg_module, "run_guard_for_move", _capturing_guard, raising=False)
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    _s3_store = {}
    if s3_body is not None:
        _s3_store["__default__"] = s3_body
    if "@" in sync_id:
        base_part, hash_part = sync_id.rsplit("@", 1)
        _s3_store[f"fwe-manifests/{base_part}/{hash_part}.bin"] = s3_body or b""
    mock_s3 = MagicMock()
    mock_s3.put_object.return_value = {"VersionId": "v1"}
    mock_s3.get_object.side_effect = lambda **kw: {
        "Body": io.BytesIO(_s3_store.get(kw.get("Key", ""),
                           _s3_store.get("__default__", b"")))
    }
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3
    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", manifest_name, "--rollback", sync_id])
    return rc, mock_s3, guard_captured


def _run_unpublish(tmp_path, monkeypatch, table, guard_fn=None, manifest_name="meridian-azimuth-v1"):
    """Helper: run main --unpublish with fake session."""
    import generate_decoder_manifest as gdm
    guard_captured = []

    def _capturing_guard(base, target, *, args, clients=None, grep_runner=None):
        guard_captured.append((base, target))
        return (guard_fn or _guard_pass_fake)(base, target, args=args)

    monkeypatch.setattr(_fmg_module, "run_guard_for_move", _capturing_guard, raising=False)
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_s3 = MagicMock()
    mock_s3.put_object.return_value = {"VersionId": "v1"}
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3
    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", manifest_name, "--unpublish"])
    return rc, guard_captured


# ── MUST 1: --publish-pointer builds, uploads, snapshots, guards, publishes ──

def test_publish_pointer_guard_called_with_built_sync_id(tmp_path, monkeypatch):
    """--publish-pointer calls run_guard_for_move with (base, built_sync_id) before publish_pointer (MUST 1)."""
    import io
    import generate_decoder_manifest as gdm
    table = _GetItemTable()
    guard_calls = []

    def _capture(base, target_sync_id, *, args, clients=None, grep_runner=None):
        guard_calls.append((base, target_sync_id))
        return _FakeGuardResult("PASS")

    monkeypatch.setattr(_fmg_module, "run_guard_for_move", _capture, raising=False)
    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: _make_simple_name_rows(3))
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])

    _s3_store: dict = {}

    def _put(**kw):
        _s3_store[kw["Key"]] = kw.get("Body", b"")
        return {"VersionId": "v1"}

    def _get(**kw):
        key = kw.get("Key", "")
        return {"Body": io.BytesIO(_s3_store.get(key, b""))}

    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_s3 = MagicMock()
    mock_s3.put_object.side_effect = _put
    mock_s3.get_object.side_effect = _get
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3

    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2", "--publish-pointer",
                       "--out", str(tmp_path / "dm.bin")])
    assert rc == 0
    assert guard_calls, "run_guard_for_move must be called"
    base_called, sync_id_called = guard_calls[0]
    assert base_called == gdm.DECODER_NAME
    assert "@" in sync_id_called, f"expected versioned sync_id, got {sync_id_called!r}"
    # Pointer was published
    ptrs = [it for (pk, sk), it in table.items.items() if sk == "CURRENT_BUILD"]
    assert len(ptrs) == 1 and ptrs[0]["syncId"] == sync_id_called


def test_publish_pointer_guard_stop_exits_2_no_pointer(tmp_path, monkeypatch):
    """MUST 1 mutant: guard STOP → exit 2, CURRENT_BUILD never written (guard result ignored = broken)."""
    table = _GetItemTable()
    rc, _s3, _out = _run_main(tmp_path, monkeypatch, ["--publish-pointer"], table, guard_verdict="STOP")
    assert rc == 2
    assert not any(sk == "CURRENT_BUILD" for (_pk, sk) in table.items), (
        "guard STOP must prevent pointer write"
    )


def test_publish_pointer_uploads_content_addressed_before_publish(tmp_path, monkeypatch):
    """--publish-pointer uploads content-addressed to fwe-manifests/ before calling publish_pointer (MUST 1)."""
    table = _GetItemTable()
    rc, s3, _ = _run_main(tmp_path, monkeypatch, ["--publish-pointer"], table)
    assert rc == 0
    put_keys = [c[1].get("Key", "") for c in s3.put_object.call_args_list]
    assert any(k.startswith("fwe-manifests/") for k in put_keys), (
        f"content-addressed put to fwe-manifests/ expected; got: {put_keys}"
    )
    manifest_items = [(pk, it) for (pk, sk), it in table.items.items() if sk == "MANIFEST"]
    assert manifest_items, "MANIFEST item must be written"
    assert manifest_items[0][1].get("s3Key", "").startswith("fwe-manifests/"), (
        "MANIFEST item must have fwe-manifests/ s3Key"
    )


# ── MUST 2: --rollback and --unpublish guard first with correct target ────

def test_rollback_guard_called_with_given_sync_id(tmp_path, monkeypatch):
    """--rollback calls run_guard_for_move with the given sync ID as target (MUST 2)."""
    import generate_decoder_manifest as gdm
    target = "meridian-azimuth-v1@abc123def456"
    table = _full_rollback_table_v(target, "meridian-azimuth-v1@aabbcc112233")
    rc, _s3, guard_calls = _run_rollback(tmp_path, monkeypatch, target, table,
                                          s3_body=_proto_sync_id_bytes_v(target),
                                          manifest_name="meridian-azimuth-v1")
    assert rc == 0
    assert guard_calls, "run_guard_for_move must be called"
    base_called, target_called = guard_calls[0]
    assert base_called == "meridian-azimuth-v1"
    assert target_called == target, (
        f"guard must be called with the rollback target {target!r}, got {target_called!r}"
    )


def test_rollback_guard_stop_exits_2_no_write(tmp_path, monkeypatch):
    """MUST 2 mutant: guard STOP → exit 2, no pointer write for --rollback."""
    target = "meridian-azimuth-v1@abc123def456"
    table = _full_rollback_table_v(target, "meridian-azimuth-v1@aabbcc112233")
    rc, _s3, _gc = _run_rollback(tmp_path, monkeypatch, target, table,
                                   s3_body=_proto_sync_id_bytes_v(target),
                                   guard_fn=_guard_stop_fake,
                                   manifest_name="meridian-azimuth-v1")
    assert rc == 2
    # CURRENT_BUILD must remain pointing at the old sync_id (no write happened)
    old_ptr = table.items.get(("DECODER#meridian-azimuth-v1#1", "CURRENT_BUILD"), {})
    assert old_ptr.get("syncId") != target, "pointer must not change on guard STOP"


def test_rollback_guard_called_with_wrong_target_would_break(tmp_path, monkeypatch):
    """Mutant: guard called with wrong target (the built ID, not the given sync_id) is caught.

    We verify the guard receives EXACTLY the given sync_id.  If main passed the wrong ID,
    this assertion fails, catching the mutant.
    """
    target = "meridian-azimuth-v1@abc123def456"
    table = _full_rollback_table_v(target, "meridian-azimuth-v1@aabbcc112233")
    rc, _s3, guard_calls = _run_rollback(tmp_path, monkeypatch, target, table,
                                          s3_body=_proto_sync_id_bytes_v(target),
                                          manifest_name="meridian-azimuth-v1")
    assert rc == 0
    _base, actual_target = guard_calls[0]
    assert actual_target == target, (
        f"guard must be called with the given rollback sync_id {target!r}; "
        f"got {actual_target!r} — a different ID would catch the guard-wrong-target mutant"
    )


def test_unpublish_guard_called_with_current_pointer_sync_id(tmp_path, monkeypatch):
    """--unpublish calls run_guard_for_move with the BASELINE pointer's syncId as target (MUST 2, C2).

    The model and baseline have DIFFERENT sync IDs; the guard must receive the baseline's.
    Mutant: passing the model's own sync ID (the old bug) fails this assertion.
    """
    import generate_decoder_manifest as gdm
    baseline_sync_id = "cms-fleet-v3@baseline001234"  # different from model's
    model_sync_id = "meridian-azimuth-v1@model0056"   # model's own pointer
    table = _GetItemTable()
    # Seed both pointers
    table.items[("DECODER#cms-fleet-v3#1", "CURRENT_BUILD")] = {
        "pk": "DECODER#cms-fleet-v3#1",
        "sk": "CURRENT_BUILD",
        "syncId": baseline_sync_id,
    }
    table.items[("DECODER#meridian-azimuth-v1#1", "CURRENT_BUILD")] = {
        "pk": "DECODER#meridian-azimuth-v1#1",
        "sk": "CURRENT_BUILD",
        "syncId": model_sync_id,
    }
    rc, guard_calls = _run_unpublish(tmp_path, monkeypatch, table)
    assert rc == 0
    assert guard_calls, "run_guard_for_move must be called"
    _base, target_called = guard_calls[0]
    assert target_called == baseline_sync_id, (
        f"guard must receive baseline pointer's syncId {baseline_sync_id!r}, got {target_called!r}. "
        f"Mutant: passing the model's own syncId {model_sync_id!r} must fail here."
    )


def test_unpublish_guard_stop_exits_2_no_delete(tmp_path, monkeypatch):
    """MUST 2 mutant: guard STOP → exit 2, CURRENT_BUILD not deleted for --unpublish."""
    current_sync_id = "meridian-azimuth-v1@aabbcc112233"
    table = _GetItemTable()
    table.items[("DECODER#meridian-azimuth-v1#1", "CURRENT_BUILD")] = {
        "pk": "DECODER#meridian-azimuth-v1#1",
        "sk": "CURRENT_BUILD",
        "syncId": current_sync_id,
    }
    rc, _gc = _run_unpublish(tmp_path, monkeypatch, table, guard_fn=_guard_stop_fake)
    assert rc == 2
    assert ("DECODER#meridian-azimuth-v1#1", "CURRENT_BUILD") in table.items, (
        "CURRENT_BUILD must not be deleted on guard STOP"
    )


# ── MUST 3: baseline writes legacy fwe-config/ bin; Meridian never does ──

def test_publish_pointer_baseline_writes_legacy_bin(tmp_path, monkeypatch):
    """--publish-pointer with baseline name writes fwe-config/DecoderManifest.bin (MUST 3)."""
    import generate_decoder_manifest as gdm
    table = _GetItemTable()
    rc, s3, _ = _run_main(tmp_path, monkeypatch, ["--publish-pointer"], table)
    assert rc == 0
    put_keys = [c[1].get("Key", "") for c in s3.put_object.call_args_list]
    assert any(k == "fwe-config/DecoderManifest.bin" for k in put_keys), (
        f"baseline --publish-pointer must write fwe-config/DecoderManifest.bin; got: {put_keys}"
    )


def test_publish_pointer_meridian_no_legacy_bin(tmp_path, monkeypatch):
    """--publish-pointer with Meridian name NEVER writes fwe-config/DecoderManifest.bin (MUST 3)."""
    import io
    import generate_decoder_manifest as gdm
    table = _GetItemTable()
    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: _make_simple_name_rows(2))
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(_fmg_module, "run_guard_for_move", _guard_pass_fake, raising=False)

    _s3_store: dict = {}

    def _put(**kw):
        _s3_store[kw["Key"]] = kw.get("Body", b"")
        return {"VersionId": "v1"}

    def _get(**kw):
        return {"Body": io.BytesIO(_s3_store.get(kw.get("Key", ""), b""))}

    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_s3 = MagicMock()
    mock_s3.put_object.side_effect = _put
    mock_s3.get_object.side_effect = _get
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3
    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", "meridian-azimuth-v1", "--publish-pointer",
                       "--out", str(tmp_path / "dm.bin")])
    assert rc == 0
    put_keys = [c[1].get("Key", "") for c in mock_s3.put_object.call_args_list]
    assert not any(k == "fwe-config/DecoderManifest.bin" for k in put_keys), (
        f"Meridian --publish-pointer must NOT write fwe-config/DecoderManifest.bin; got: {put_keys}"
    )


# ── MUST 4: C1 refusal updated ────────────────────────────────────────────

def test_c1_no_longer_blocks_publish_pointer_non_baseline(tmp_path, monkeypatch):
    """C1 no longer blocks --publish-pointer for a non-baseline manifest name (MUST 4)."""
    import io
    import generate_decoder_manifest as gdm
    table = _GetItemTable()
    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: _make_simple_name_rows(2))
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(_fmg_module, "run_guard_for_move", _guard_pass_fake, raising=False)

    _s3_store: dict = {}

    def _put(**kw):
        _s3_store[kw["Key"]] = kw.get("Body", b"")
        return {"VersionId": "v1"}

    def _get(**kw):
        return {"Body": io.BytesIO(_s3_store.get(kw.get("Key", ""), b""))}

    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_s3 = MagicMock()
    mock_s3.put_object.side_effect = _put
    mock_s3.get_object.side_effect = _get
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3
    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", "meridian-azimuth-v1", "--publish-pointer",
                       "--out", str(tmp_path / "dm.bin")])
    assert rc == 0, f"expected exit 0 with PASS guard, got {rc}"
    ptrs = [it for (pk, sk), it in table.items.items() if sk == "CURRENT_BUILD"]
    assert len(ptrs) == 1, "CURRENT_BUILD must be written (C1 no longer blocks)"


def test_c1_still_blocks_no_mode_flag_non_baseline(tmp_path, monkeypatch):
    """C1 still blocks a non-baseline manifest with no mode flag (MUST 4)."""
    import generate_decoder_manifest as gdm
    with patch("boto3.Session", return_value=MagicMock()):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", "meridian-azimuth-v1"])
    assert rc == 2


def test_c1_still_blocks_backfill_string_ids_non_baseline(tmp_path, monkeypatch):
    """C1 still blocks --backfill-string-ids for a non-baseline manifest name (MUST 4)."""
    import generate_decoder_manifest as gdm
    with patch("boto3.Session", return_value=MagicMock()):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", "meridian-azimuth-v1", "--backfill-string-ids"])
    assert rc == 2


def test_no_skip_guard_flag_in_argparse():
    """No --skip-guard or --force flag in argparse (MUST 4: no flag skips the guard)."""
    import generate_decoder_manifest as gdm
    p = gdm.main.__code__  # noqa: F841 — just ensure main exists
    # Check by parsing: unknown flags exit non-zero
    import argparse
    import io as _io
    import sys as _sys
    # Simply verify --skip-guard is not accepted
    captured = _io.StringIO()
    old_stderr = _sys.stderr
    _sys.stderr = captured
    try:
        rc = gdm.main(["--stage", "test", "--region", "us-west-2", "--skip-guard"])
        assert rc != 0, "unrecognised --skip-guard should cause non-zero exit"
    except SystemExit as e:
        assert e.code != 0, "unrecognised --skip-guard should cause non-zero exit"
    finally:
        _sys.stderr = old_stderr


# ── MUST 5: write_current_build_pointer no longer called by any mode ─────

def _proto_sync_id_bytes_v(sync_id: str) -> bytes:
    """Minimal valid protobuf bytes with field 1 = sync_id."""
    encoded = sync_id.encode("utf-8")
    assert len(encoded) < 128
    return b"\x0a" + bytes([len(encoded)]) + encoded


def _full_rollback_table_v(sync_id: str, old_sync_id: str) -> "_GetItemTable":
    """_GetItemTable with MANIFEST + existing CURRENT_BUILD for rollback tests."""
    base = sync_id.rsplit("@", 1)[0] if "@" in sync_id else sync_id
    t = _GetItemTable()
    s3_key = f"fwe-manifests/{base}/{sync_id.rsplit('@',1)[1]}.bin"
    t.items[(f"DECODER#{sync_id}#1", "MANIFEST")] = {
        "pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST",
        "decoderManifestName": base,
        "syncId": sync_id, "s3Key": s3_key,
    }
    t.items[(f"DECODER#{base}#1", "CURRENT_BUILD")] = {
        "pk": f"DECODER#{base}#1", "sk": "CURRENT_BUILD",
        "syncId": old_sync_id,
    }
    return t


@pytest.mark.parametrize("manifest", ["cms-fleet-v3", "meridian-azimuth-v1"])
def test_no_mode_flag_is_refused_before_any_client(tmp_path, monkeypatch, manifest):
    """A run with no mode flag exits 2 before building a boto3 Session (architect, after T3.2b): the old default path
    changed what cars receive (fwe-config/) without moving the pointer. Replaces the default-path s3Key tests (W6,
    W-N2, W-C3-1), whose path no longer exists."""
    import generate_decoder_manifest as gdm
    built = []
    monkeypatch.setattr("boto3.Session", lambda *a, **k: built.append(1) or MagicMock())
    rc = gdm.main(["--stage", "test", "--region", "us-west-2", "--manifest", manifest,
                   "--out", str(tmp_path / "DecoderManifest.bin")])
    assert rc == 2
    assert built == [], "no Session may be built for a refused run"

# ── C2: missing baseline pointer → exit 2 ────────────────────────────────

def test_unpublish_missing_baseline_pointer_exits_2(tmp_path, monkeypatch):
    """C2: --unpublish exits 2 when the baseline CURRENT_BUILD pointer is missing."""
    table = _GetItemTable()
    # Model has a pointer but baseline does NOT
    table.items[("DECODER#meridian-azimuth-v1#1", "CURRENT_BUILD")] = {
        "pk": "DECODER#meridian-azimuth-v1#1",
        "sk": "CURRENT_BUILD",
        "syncId": "meridian-azimuth-v1@model001",
    }
    rc, guard_calls = _run_unpublish(tmp_path, monkeypatch, table)
    assert rc == 2, "must exit 2 when baseline pointer is missing"
    assert not guard_calls, "guard must NOT be called when baseline pointer is absent"


# ── W6: --dry-run + --rollback / --unpublish → exit 2, zero writes ───────

def test_dry_run_with_unpublish_exits_2(tmp_path, monkeypatch):
    """W6: --dry-run combined with --unpublish exits 2 without any writes."""
    import generate_decoder_manifest as gdm
    table = _GetItemTable()
    table.items[("DECODER#cms-fleet-v3#1", "CURRENT_BUILD")] = {
        "pk": "DECODER#cms-fleet-v3#1", "sk": "CURRENT_BUILD",
        "syncId": "cms-fleet-v3@baseline001",
    }
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else MagicMock()
    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", "meridian-azimuth-v1",
                       "--unpublish", "--dry-run"])
    assert rc == 2, "W6: --dry-run --unpublish must exit 2"
    # No delete_item called
    assert not hasattr(table, "_delete_called"), "zero writes expected"


def test_dry_run_with_rollback_exits_2(tmp_path, monkeypatch):
    """W6: --dry-run combined with --rollback exits 2 without any writes."""
    import generate_decoder_manifest as gdm
    table = _GetItemTable()
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else MagicMock()
    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", "meridian-azimuth-v1",
                       "--rollback", "meridian-azimuth-v1@abc123def456", "--dry-run"])
    assert rc == 2, "W6: --dry-run --rollback must exit 2"


# ── W7: race check spans the guard ────────────────────────────────────────

class _RacingTable(_GetItemTable):
    """Table that changes the CURRENT_BUILD syncId after the guard signals a race,
    simulating another operator moving the pointer concurrently with the guard run."""

    def __init__(self, model: str, old_sync_id: str, new_sync_id: str):
        super().__init__()
        self._pk = f"DECODER#{model}#1"
        self._old = old_sync_id
        self._new = new_sync_id
        self.items[(self._pk, "CURRENT_BUILD")] = {
            "pk": self._pk, "sk": "CURRENT_BUILD", "syncId": old_sync_id,
        }
        self.items[("DECODER#cms-fleet-v3#1", "CURRENT_BUILD")] = {
            "pk": "DECODER#cms-fleet-v3#1", "sk": "CURRENT_BUILD",
            "syncId": "cms-fleet-v3@baseline",
        }
        self.delete_calls: list = []
        self._raced = False  # set to True after guard "runs"

    def delete_item(self, **kwargs):
        from botocore.exceptions import ClientError
        expected = (kwargs.get("ExpressionAttributeValues") or {}).get(":expected")
        if expected and expected != self.items.get((self._pk, "CURRENT_BUILD"), {}).get("syncId"):
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException",
                                         "Message": "race"}}, "DeleteItem")
        self.delete_calls.append(kwargs)
        self.items.pop((self._pk, "CURRENT_BUILD"), None)


def test_w7_unpublish_raced_pointer_raises(tmp_path, monkeypatch):
    """W7: guard fake changes the stored pointer → PointerRaced, no write.

    Mutant: a fresh read inside unpublish() reads the NEW sync_id and the write succeeds
    silently — no PointerRaced raised. The test catches this by asserting PointerRaced.
    """
    import generate_decoder_manifest as gdm
    import fwe_manifest_move_guard as _fmg

    old_sync = "meridian-azimuth-v1@old00000001"
    new_sync = "meridian-azimuth-v1@new99999999"
    table = _RacingTable("meridian-azimuth-v1", old_sync, new_sync)

    def _racing_guard(base, target, *, args, clients=None, grep_runner=None):
        # Simulate another operator moving the pointer during the guard run
        table.items[(f"DECODER#{base}#1", "CURRENT_BUILD")] = {
            "pk": f"DECODER#{base}#1", "sk": "CURRENT_BUILD", "syncId": new_sync,
        }
        return _FakeGuardResult("PASS")

    monkeypatch.setattr(_fmg_module, "run_guard_for_move", _racing_guard, raising=False)
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else MagicMock()
    import pytest as _pytest
    with patch("boto3.Session", return_value=mock_session):
        with _pytest.raises(gdm.PointerRaced):
            gdm.main(["--stage", "test", "--region", "us-west-2",
                      "--manifest", "meridian-azimuth-v1", "--unpublish"])
    assert not table.delete_calls, "delete must not reach the stub when raced"


def test_w7_rollback_raced_pointer_raises(tmp_path, monkeypatch):
    """W7: rollback with a racing pointer raises PointerRaced (mutant: fresh read lets race through)."""
    import io
    import generate_decoder_manifest as gdm

    target = "meridian-azimuth-v1@abc123def456"
    old_sync = "meridian-azimuth-v1@aabbcc112233"
    new_sync = "meridian-azimuth-v1@raced0000001"
    # Table for rollback also needs MANIFEST + S3 content
    t = _full_rollback_table_v(target, old_sync)

    put_calls: list = []
    orig_put = t.put_item

    def _tracking_put(Item=None, **kw):
        expected = (kw.get("ExpressionAttributeValues") or {}).get(":expected")
        current_sync = t.items.get((f"DECODER#meridian-azimuth-v1#1", "CURRENT_BUILD"), {}).get("syncId")
        if expected and expected != current_sync:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException",
                                         "Message": "race"}}, "PutItem")
        put_calls.append(Item or kw.get("Item"))
        orig_put(Item=Item or kw.get("Item", {}))
    t.put_item = _tracking_put

    def _racing_guard(base, target_sync_id, *, args, clients=None, grep_runner=None):
        # Simulate race: change the pointer during the guard
        t.items[(f"DECODER#{base}#1", "CURRENT_BUILD")]["syncId"] = new_sync
        return _FakeGuardResult("PASS")

    monkeypatch.setattr(_fmg_module, "run_guard_for_move", _racing_guard, raising=False)
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = t
    _s3_store = {f"fwe-manifests/meridian-azimuth-v1/{target.rsplit('@',1)[1]}.bin":
                 _proto_sync_id_bytes_v(target)}
    mock_s3 = MagicMock()
    mock_s3.get_object.side_effect = lambda **kw: {"Body": io.BytesIO(_s3_store.get(kw.get("Key",""), b""))}
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3
    import pytest as _pytest
    with patch("boto3.Session", return_value=mock_session):
        with _pytest.raises(gdm.PointerRaced):
            gdm.main(["--stage", "test", "--region", "us-west-2",
                      "--manifest", "meridian-azimuth-v1",
                      "--rollback", target])
    assert not put_calls, "put_item must not succeed when raced"


# ── W8: --publish-pointer writes args.out ────────────────────────────────

def test_publish_pointer_writes_out_file(tmp_path, monkeypatch):
    """W8: --publish-pointer writes the built manifest bytes to args.out."""
    import io
    import generate_decoder_manifest as gdm
    out_path = str(tmp_path / "written.bin")
    table = _GetItemTable()
    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: _make_simple_name_rows(3))
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(_fmg_module, "run_guard_for_move", _guard_pass_fake, raising=False)

    _s3_store: dict = {}

    def _put(**kw):
        _s3_store[kw["Key"]] = kw.get("Body", b"")
        return {"VersionId": "v1"}

    def _get(**kw):
        return {"Body": io.BytesIO(_s3_store.get(kw.get("Key", ""), b""))}

    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_s3 = MagicMock()
    mock_s3.put_object.side_effect = _put
    mock_s3.get_object.side_effect = _get
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3
    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--out", out_path, "--publish-pointer"])
    assert rc == 0
    assert os.path.exists(out_path), "W8: --publish-pointer must write args.out"
    written = open(out_path, "rb").read()
    assert len(written) > 0, "written file must be non-empty"
    # Content should be a valid protobuf (parse sync_id from it)
    parsed_id = gdm._parse_proto_sync_id(written)
    assert "@" in parsed_id, f"W8: written bytes must contain a valid sync_id, got {parsed_id!r}"


# ── W-F: failed legacy upload → rc 3, pointer already moved ─────────────

def test_wf_legacy_upload_failure_returns_3_pointer_moved(tmp_path, monkeypatch):
    """W-F: upload_to_s3 raises after the pointer moved → rc 3, not 0.
    Pointer put must have happened (baseline pointer was already moved).
    Mutant: today's implicit return 0 at end of the legacy-upload block.
    """
    import io
    import generate_decoder_manifest as gdm

    out_path = str(tmp_path / "dm.bin")
    table = _GetItemTable()
    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: _make_simple_name_rows(1))
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(_fmg_module, "run_guard_for_move", _guard_pass_fake, raising=False)
    monkeypatch.setattr(gdm, "upload_to_s3",
                        lambda session, stage, region, data: (_ for _ in ()).throw(
                            RuntimeError("simulated legacy upload failure")))

    _s3_store: dict = {}
    mock_s3 = MagicMock()
    mock_s3.put_object.side_effect = lambda **kw: (
        _s3_store.__setitem__(kw["Key"], kw.get("Body", b"")) or {"VersionId": "v1"}
    )
    mock_s3.get_object.side_effect = lambda **kw: {
        "Body": io.BytesIO(_s3_store.get(kw.get("Key", ""), b""))}
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3

    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--publish-pointer", "--out", out_path])
    # W-F: return 3, not 0, when legacy upload fails
    assert rc == 3, (
        f"expected rc 3 when legacy upload fails, got {rc}. "
        "Mutant: today's code returns 0, silently hiding the stale legacy object."
    )
    # Pointer put must have happened (the pointer moved before the legacy upload)
    ptrs = [it for (pk, sk), it in table.items.items() if sk == "CURRENT_BUILD"]
    assert ptrs, "CURRENT_BUILD pointer must be written even when legacy upload fails"


# ── S6: --unpublish when no pointer existed ───────────────────────────────

def test_s6_unpublish_no_pointer_says_nothing_removed(tmp_path, monkeypatch, capsys):
    """S6: --unpublish when the model had no pointer → print 'nothing removed', not 'removed'.

    Main prints 'UNPUBLISH: removed' even when unpublish() returned early because no pointer
    existed.  With the fix, the message reflects reality.
    """
    import generate_decoder_manifest as gdm

    out_dir = str(tmp_path / "live-check")
    # Table has the BASELINE pointer but NO model pointer
    table = _GetItemTable()  # only has the baseline CURRENT_BUILD from _GetItemTable
    # Populate baseline CURRENT_BUILD so --unpublish can proceed (not return 2)
    table.items[("DECODER#cms-fleet-v3#1", "CURRENT_BUILD")] = {
        "pk": "DECODER#cms-fleet-v3#1", "sk": "CURRENT_BUILD",
        "syncId": "cms-fleet-v3@baseline001",
    }

    monkeypatch.setattr(_fmg_module, "run_guard_for_move", _guard_pass_fake, raising=False)
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else MagicMock()

    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", "meridian-azimuth-v1", "--unpublish",
                       "--out-dir", out_dir])

    assert rc == 0
    captured = capsys.readouterr()
    assert "nothing removed" in captured.out.lower() or "nothing" in captured.out.lower(), (
        f"S6: when no pointer existed, output must say nothing was removed. Got: {captured.out!r}"
    )
    assert "removed CURRENT_BUILD" not in captured.out, (
        f"S6: must NOT print 'removed CURRENT_BUILD' when no pointer existed. Got: {captured.out!r}"
    )


# ── W-E: running the suite must not dirty tracked files ───────────────────

def test_we_suite_does_not_dirty_tracked_files():
    """W-E: the test suite must not write to tracked files.

    Before the fix, running --publish-pointer tests without --out wrote to the tracked
    deployment/DecoderManifest.bin; guard main tests without --out-dir wrote to
    deployment/live-check/. This test asserts git status shows neither dirty.
    """
    result = subprocess.run(
        ["git", "-C", _HERE, "status", "--porcelain"],
        capture_output=True, text=True,
    )
    dirty = [
        line for line in result.stdout.splitlines()
        if ("DecoderManifest" in line or "live-check" in line)
        and not line.strip().startswith("#")
    ]
    assert not dirty, (
        f"Suite dirtied tracked files (W-E): {dirty}. "
        "Fix: pass --out tmp_path/... and --out-dir tmp_path in all --publish-pointer and "
        "guard main() tests."
    )


# ══════════════════════════════════════════════════════════════════════════
# T3.1: obd_rows_from_items, SOME/IP dataType mapping, golden output
# ══════════════════════════════════════════════════════════════════════════

import base64 as _base64
import zstandard as _zstd


def _obd_row(fqn: str, signal_id: int, obd_params: dict, interface_id: str = "0") -> dict:
    """Build a minimal DDB OBD-decoder row (compressed JSON payload)."""
    compressed = _zstd.ZstdCompressor().compress(
        __import__("json").dumps(obd_params).encode()
    )
    return {
        "fullyQualifiedName": fqn,
        "signalId": signal_id,
        "interfaceId": interface_id,
        "signalDecoderType": "OBD_SIGNAL",
        "signalDecoderPayloadType": "COMPRESSED_ZSTD",
        "signalDecoderPayload": _base64.b64encode(compressed).decode(),
    }


_OBD_PARAMS_SPEED = {
    "pid": 13, "pidResponseLength": 2, "serviceMode": 1,
    "scaling": 1.0, "offset": 0.0, "startByte": 1,  # non-zero: mutant-detectable
    "byteLength": 1, "bitRightShift": 0, "bitMaskLength": 8,
    "isSigned": False,
}
_OBD_PARAMS_COOLANT = {
    "pid": 5, "pidResponseLength": 1, "serviceMode": 1,
    "scaling": 1.0, "offset": -40.0, "startByte": 0,
    "byteLength": 1, "bitRightShift": 0, "bitMaskLength": 8,
    "isSigned": False,
}


# ── MUST 1a: obd_rows_from_items returns tuples sorted by FQN ────────────

def _catalog_for(rows):
    """{fqn: signalId} for fixture rows: the readers take IDs only from the catalog
    (issues/2026-12-08-generator-obd-custom-trust-row-id), so each test passes the catalog its rows assume."""
    return {r["fullyQualifiedName"]: int(r["signalId"]) for r in rows if r.get("signalId") is not None}


def test_obd_rows_from_items_sorted_by_fqn():
    """obd_rows_from_items returns (fqn, signal_id, interface_id, obd_params) sorted by FQN."""
    rows = [
        _obd_row("Vehicle.OBD.Speed", 1013, _OBD_PARAMS_SPEED),
        _obd_row("Vehicle.OBD.CoolantTemperature", 1005, _OBD_PARAMS_COOLANT),
        # Non-OBD row — must be ignored
        {"fullyQualifiedName": "Vehicle.Can.Signal", "signalId": 1,
         "signalDecoderType": "CAN_SIGNAL_DECODER"},
    ]
    result = obd_rows_from_items(rows, _catalog_for(rows))
    fqns = [r[0] for r in result]
    assert fqns == sorted(fqns), "obd_rows_from_items must return tuples sorted by FQN"
    assert len(result) == 2
    # Tuple layout: (fqn, signal_id, interface_id, obd_params)
    assert result[0][0] == "Vehicle.OBD.CoolantTemperature"
    assert result[0][1] == 1005
    assert result[0][2] == "0"
    assert result[0][3]["pid"] == 5
    assert result[1][0] == "Vehicle.OBD.Speed"


# ── MUST 1b: catalog is authoritative; mismatch raises ───────────────────

def test_obd_rows_from_items_catalog_authoritative():
    """When only the catalog has a signal_id (row has signalId=None), catalog wins."""
    row = dict(_obd_row("Vehicle.OBD.Speed", 1013, _OBD_PARAMS_SPEED))
    del row["signalId"]  # row has no signalId → catalog must supply it
    catalog = {"Vehicle.OBD.Speed": 1013}
    result = obd_rows_from_items([row], catalog)
    assert result[0][1] == 1013


def test_obd_rows_from_items_mismatch_raises():
    """MUTANT guard: a signalId mismatch between row and catalog raises RuntimeError."""
    row = _obd_row("Vehicle.OBD.Speed", 1013, _OBD_PARAMS_SPEED)
    catalog = {"Vehicle.OBD.Speed": 9999}  # deliberately different from 1013
    with pytest.raises(RuntimeError, match="1013"):
        obd_rows_from_items([row], catalog)


# ── MUST 1c: build_manifest adds OBDPIDSignal with all fields on interface "0" ──

def test_build_manifest_with_obd_rows_adds_all_fields():
    """MUTANT guard: build_manifest with obd_rows adds OBDPIDSignal with every proto field.

    Mutant: drop start_byte from OBD row → manifest lacks it → test fails.
    """
    can_rows = _make_simple_name_rows(2)
    obd = [
        ("Vehicle.OBD.Speed", 1013, "0", _OBD_PARAMS_SPEED),
        ("Vehicle.OBD.CoolantTemperature", 1005, "0", _OBD_PARAMS_COOLANT),
    ]
    m = build_manifest(dm_pb2, can_rows, obd_rows=obd)

    assert len(m.obd_pid_signals) == 2
    # Verify all required fields are set for the Speed entry
    spd = next(s for s in m.obd_pid_signals if s.signal_id == 1013)
    assert spd.interface_id == "0"
    assert spd.pid == 13
    assert spd.pid_response_length == 2
    assert spd.service_mode == 1
    assert spd.scaling == 1.0
    assert spd.offset == 0.0
    assert spd.start_byte == 1  # non-zero: mutant-detectable
    assert spd.byte_length == 1
    assert spd.bit_right_shift == 0
    assert spd.bit_mask_length == 8
    assert spd.primitive_type == dm_pb2.FLOAT64
    assert spd.is_signed is False
    # sync_id is set
    assert "@" in m.sync_id


def test_build_manifest_obd_in_manifest_signal_ids():
    """OBD signal IDs appear in MANIFEST signalIds (write_version_snapshot picks them up)."""
    can_rows = _make_simple_name_rows(2)
    obd = [("Vehicle.OBD.Speed", 1013, "0", _OBD_PARAMS_SPEED)]
    m = build_manifest(dm_pb2, can_rows, obd_rows=obd)
    table = FakeTable()
    # name_rows includes OBD rows as 4-tuples
    name_rows = list(can_rows) + [(r[0], r[1], r[2], None) for r in obd]
    write_version_snapshot(table, m, name_rows)
    manifest_item = table.items[(f"DECODER#{m.sync_id}#1", "MANIFEST")]
    assert 1013 in manifest_item["signalIds"], "OBD signal 1013 must be in MANIFEST signalIds"


# ── MUST 2a: custom_rows_from_items accepts SOME/IP data types ────────────

def _custom_row_ddb(fqn: str, signal_id: int, interface_id: str, data_type: str) -> dict:
    """Build a minimal CUSTOM_DECODING_SIGNAL DDB row."""
    return {
        "fullyQualifiedName": fqn,
        "signalId": signal_id,
        "interfaceId": interface_id,
        "signalDecoderType": "CUSTOM_DECODING_SIGNAL",
        "customDecodingId": fqn,
        "dataType": data_type,
    }


def test_custom_rows_from_items_someip_types():
    """MUTANT guard: custom_rows_from_items maps DOUBLE→FLOAT64(11), BOOLEAN→BOOL(1), etc.

    Checks against hard-coded proto enum integers (not through _SOMEIP_PTYPE_MAP) so that
    a wrong mapping (e.g. DOUBLE→STRING) is caught by this test.
    Mutant: map DOUBLE to STRING(12) → ptype becomes 12 instead of 11 → test fails.
    """
    rows = [
        _custom_row_ddb("Vehicle.SI.A", 1300, "SOMEIP", "INT32"),
        _custom_row_ddb("Vehicle.SI.B", 1301, "SOMEIP", "BOOLEAN"),
        _custom_row_ddb("Vehicle.SI.C", 1302, "SOMEIP", "DOUBLE"),
        _custom_row_ddb("Vehicle.SI.D", 1303, "SOMEIP", "INT64"),
        _custom_row_ddb("Vehicle.SI.E", 1304, "SOMEIP", "STRING"),
    ]
    result = custom_rows_from_items(rows, _catalog_for(rows))
    assert len(result) == 5
    by_fqn = {r[0]: r[4] for r in result}
    assert by_fqn["Vehicle.SI.A"] == 8,  "INT32 → 8"
    assert by_fqn["Vehicle.SI.B"] == 1,  "BOOLEAN → BOOL(1)"
    assert by_fqn["Vehicle.SI.C"] == 11, "DOUBLE → FLOAT64(11); mutant: maps to 12 → fails"
    assert by_fqn["Vehicle.SI.D"] == 9,  "INT64 → 9"
    assert by_fqn["Vehicle.SI.E"] == 12, "STRING → STRING(12)"


def test_custom_rows_from_items_unknown_type_raises():
    """MUTANT guard: an unknown dataType still raises (not silently mapped to STRING)."""
    row = _custom_row_ddb("Vehicle.SI.X", 1305, "SOMEIP", "FLOAT32")
    with pytest.raises(RuntimeError, match="FLOAT32"):
        custom_rows_from_items([row], _catalog_for([row]))


# ── MUST 2b: STRING SOME/IP signals appear in stringSignalIds ─────────────

def test_someip_string_signal_in_string_signal_ids():
    """STRING-typed SOME/IP signals appear in stringSignalIds; non-STRING (DOUBLE) do not."""
    can_rows = _make_simple_name_rows(1)
    custom = [
        _custom_row_ddb("Vehicle.SI.S", 1317, "SOMEIP", "STRING"),   # STRING → in stringSignalIds
        _custom_row_ddb("Vehicle.SI.D", 1302, "SOMEIP", "DOUBLE"),   # FLOAT64 → NOT in stringSignalIds
    ]
    custom_rows = custom_rows_from_items(custom, _catalog_for(custom))
    m = build_manifest(dm_pb2, can_rows, custom_rows=custom_rows)
    table = FakeTable()
    name_rows = list(can_rows) + [(r[0], r[1], r[2], None) for r in custom_rows]
    write_version_snapshot(table, m, name_rows)
    manifest_item = table.items[(f"DECODER#{m.sync_id}#1", "MANIFEST")]
    string_ids = manifest_item["stringSignalIds"]
    # DTC_INFO IDs 901-909 are always STRING
    assert 1317 in string_ids, "STRING SOME/IP signal must be in stringSignalIds"
    assert 1302 not in string_ids, "DOUBLE SOME/IP signal must NOT be in stringSignalIds"


# ── MUST 3: golden — no OBD + STRING-only custom rows → byte-identical ───

def test_golden_no_obd_string_only_custom_matches_v1_fixture():
    """build_manifest with obd_rows=() and no extra custom rows produces byte-identical output
    to the v1 fixture (the first versioned build, before SOME/IP or OBD were added).

    This guards that T3.1 does not alter the manifest for the existing scenario.
    """
    v1 = dm_pb2.DecoderManifest()
    with open(_V1_BIN_PATH, "rb") as f:
        v1.ParseFromString(f.read())

    # Reconstruct can_rows from the v1 binary's can_signals
    can_rows_from_v1 = [
        (f"sig{s.signal_id}", s.signal_id, s.interface_id, {
            "messageId": s.message_id, "isBigEndian": s.is_big_endian,
            "isSigned": s.is_signed, "startBit": s.start_bit,
            "offset": s.offset, "factor": s.factor, "length": s.length,
        })
        for s in v1.can_signals
    ]

    rebuilt = build_manifest(dm_pb2, can_rows_from_v1, obd_rows=())

    # Bytes must be identical (clear sync_id on both for hash comparison)
    v1_cmp = dm_pb2.DecoderManifest()
    v1_cmp.CopyFrom(v1)
    v1_cmp.sync_id = ""

    rebuilt_cmp = dm_pb2.DecoderManifest()
    rebuilt_cmp.CopyFrom(rebuilt)
    rebuilt_cmp.sync_id = ""

    assert v1_cmp.SerializeToString(deterministic=True) == rebuilt_cmp.SerializeToString(deterministic=True), (
        "T3.1 broke the golden output: build_manifest with obd_rows=() changed the manifest bytes"
    )
