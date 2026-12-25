# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Tests for T4.2b-A: stringSignalIds in write_version_snapshot. (--backfill-string-ids was removed by
retire spec 2026-12-07-retire-cms-fleet-model T7.8: it only ever ran on the retired baseline partition.)

Spec: .kiro/specs/2026-12-02-fwe-campaign-expressiveness

All tests run with fakes only (no AWS calls, no credentials required, system python3).

MUST 1 coverage — write_version_snapshot adds stringSignalIds to MANIFEST:
  1. Only STRING-typed signals appear in stringSignalIds (not FLOAT64 CAN signals)
  2. stringSignalIds is a sorted Python list (not a set) — DDB List type
  3. stringSignalIds is empty [] when no signal has primitive_type STRING
  4. Committed binary (cms-fleet-v3@2f4af75e458c) → stringSignalIds == [324, 901..909, 1317, 1336]
     (historical binary parity (v0.5.x cms-fleet-v3 data); retire spec D9)

"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile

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

# The last committed fleet binary (cms-fleet-v3@2f4af75e458c), kept as a fixture: retire spec T7.11 deleted
# deployment/fwe-config/DecoderManifest.bin.
# historical binary parity (v0.5.x cms-fleet-v3 data); retire spec D9
_BIN_PATH = os.path.join(_HERE, "fixtures", "DecoderManifest_v2_2f4af75e458c.bin")

# ── import functions under test ───────────────────────────────────────────
_NAME = "meridian-azimuth-v1"  # any manifest name; the hash part doesn't depend on it

from generate_decoder_manifest import (  # noqa: E402
    _PTYPE_STRING,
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

    def put_item(self, Item, **_condition_kwargs):
        # The SIGNAL_NAME# condition (vss-6.1 D6) is exercised in test_generate_decoder_manifest_d6.py.
        key = (Item["pk"], Item["sk"])
        self.items[key] = dict(Item)
        self.call_log.append(dict(Item))

    def get_item(self, Key):
        it = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": it} if it else {}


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


# ══════════════════════════════════════════════════════════════════════════
# MUST 1 — write_version_snapshot adds stringSignalIds
# ══════════════════════════════════════════════════════════════════════════

def test_string_signal_ids_only_string_typed():
    """stringSignalIds contains only signal IDs whose primitive_type == STRING.

    CAN signals get FLOAT64 (11); only the 9 DTC_INFO custom-decoding signals get STRING (12).
    """
    can_rows = _make_can_rows(5)
    m = build_manifest(dm_pb2, can_rows, (), _NAME)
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
    m = build_manifest(dm_pb2, can_rows, (), _NAME)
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
    m.sync_id = "meridian-azimuth-v1@empty"
    s = m.can_signals.add()
    s.signal_id = 42
    s.primitive_type = dm_pb2.FLOAT64

    table = FakeTable()
    write_version_snapshot(table, m, [])

    ids = table.items[("DECODER#meridian-azimuth-v1@empty#1", "MANIFEST")]["stringSignalIds"]
    assert isinstance(ids, list), "stringSignalIds must be a list even when empty"
    assert ids == [], f"Expected [], got {ids}"


def test_string_signal_ids_from_committed_binary():
    """The committed DecoderManifest.bin (cms-fleet-v3@2f4af75e458c, prompt 108 step 9) → stringSignalIds == [324, 901..909, 1317, 1336].

    T6.1 (spec 2a Group 6): 324 is Vehicle.MultiRisingEdgeTrigger, the custom-decoding STRING signal on the agent's
    NAMED_SIGNAL interface that multi_rising_edge_trigger writes its trigger names to; the API must treat it as STRING
    (CONDITION_SIGNAL_STRING if used in a comparison). Was [901..909] against the version 1 binary; added 1317
    (Vehicle.ExampleSomeipInterface.A1.S, SOMEIP STRING) in the stage-4 edge baseline (cms-fleet-v3@d76f627b24d4), and
    1336 (Vehicle.actuator9, the SOME/IP STRING actuator, T12.1) in the step 9 baseline (cms-fleet-v3@2f4af75e458c).
    Historical binary parity (v0.5.x cms-fleet-v3 data); retire spec D9."""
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
