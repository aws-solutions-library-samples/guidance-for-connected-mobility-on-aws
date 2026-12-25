# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
D6 (spec 2026-12-07-vss-6-1-signal-alignment): the decoder sync ID covers the name snapshot, and published
snapshots' SIGNAL_NAME# items are never overwritten.

Fakes only, no AWS calls. Old VSS paths come from deployment/config/vss/renames-6.1.json, never literals.

Mutants these tests catch (C2.4):
  - names left out of the hash                      -> test_rename_only_change_gives_new_id
  - OBD or custom names dropped in build_manifest   -> test_build_manifest_hashes_can_obd_and_custom_names,
                                                       test_build_manifest_obd_rename_changes_id,
                                                       test_build_manifest_custom_rename_changes_id
  - unconditional SIGNAL_NAME# put_item             -> test_snapshot_refuses_a_different_fqn_under_existing_sync_id
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "../../.."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

_PROTO_SRC = os.path.join(_REPO_ROOT, "modules", "fwe-decode", "src", "main", "proto", "decoder_manifest.proto")
_PROTO_TMPDIR = tempfile.mkdtemp(prefix="d6_decoder_manifest_pb2_")
subprocess.check_call([
    "protoc", f"--python_out={_PROTO_TMPDIR}", f"--proto_path={os.path.dirname(_PROTO_SRC)}", _PROTO_SRC,
])
if _PROTO_TMPDIR not in sys.path:
    sys.path.insert(0, _PROTO_TMPDIR)
import decoder_manifest_pb2 as dm_pb2  # noqa: E402

from generate_decoder_manifest import (  # noqa: E402
    build_manifest,
    versioned_sync_id,
    write_version_snapshot,
)

_BASE = "meridian-azimuth-v1"  # no baseline name since the retire spec's T7.8
_RENAMES_PATH = os.path.join(_REPO_ROOT, "deployment", "config", "vss", "renames-6.1.json")


def _renames() -> list:
    with open(_RENAMES_PATH, encoding="utf-8") as fh:
        return list(json.load(fh).items())


def _can_params(i: int) -> dict:
    return {"messageId": 100 + i, "isBigEndian": False, "isSigned": False, "startBit": 0,
            "offset": 0.0, "factor": 1.0, "length": 8}


_OBD_PARAMS = {"pidResponseLength": 1, "serviceMode": 1, "pid": 13, "scaling": 1.0, "offset": 0.0,
               "startByte": 0, "byteLength": 1, "bitRightShift": 0, "bitMaskLength": 8}


def _rows(can_fqn: str, obd_fqn: str, custom_fqn: str):
    """One CAN, one OBD, one custom row. The FQNs are not in the manifest bytes for any of the three."""
    can_rows = [(can_fqn, 1, "1", _can_params(1)), ("Vehicle.Speed", 2, "1", _can_params(2))]
    obd_rows = [(obd_fqn, 50, "0", dict(_OBD_PARAMS))]
    custom_rows = [(custom_fqn, 700, "10", "custom-decoder-700", dm_pb2.FLOAT64)]
    return can_rows, obd_rows, custom_rows


def _build(can_fqn, obd_fqn, custom_fqn):
    can_rows, obd_rows, custom_rows = _rows(can_fqn, obd_fqn, custom_fqn)
    return build_manifest(dm_pb2, can_rows, custom_rows, _BASE, obd_rows=obd_rows)


def _bytes_without_sync_id(m) -> bytes:
    c = dm_pb2.DecoderManifest()
    c.CopyFrom(m)
    c.sync_id = ""
    return c.SerializeToString(deterministic=True)


# ── versioned_sync_id ─────────────────────────────────────────────────────

def test_same_bytes_and_names_give_same_id():
    old, _new = _renames()[0]
    a = _build(old, "Vehicle.OBD.Speed", "Vehicle.Custom.A")
    b = _build(old, "Vehicle.OBD.Speed", "Vehicle.Custom.A")
    assert a.sync_id == b.sync_id
    assert a.sync_id.startswith(f"{_BASE}@") and len(a.sync_id.rsplit("@", 1)[1]) == 12
    names = [(1, old), (2, "Vehicle.Speed")]
    assert versioned_sync_id(a, _BASE, names=names) == versioned_sync_id(a, _BASE, names=list(reversed(names)))


def test_rename_only_change_gives_new_id():
    """Same signal IDs and decoders, one FQN renamed per the renames file: same bytes, new sync ID."""
    old, new = _renames()[0]
    before = _build(old, "Vehicle.OBD.Speed", "Vehicle.Custom.A")
    after = _build(new, "Vehicle.OBD.Speed", "Vehicle.Custom.A")
    assert _bytes_without_sync_id(before) == _bytes_without_sync_id(after)  # rename-only
    assert before.sync_id != after.sync_id


def test_names_is_a_required_keyword():
    m = _build("Vehicle.Speed.A", "Vehicle.OBD.Speed", "Vehicle.Custom.A")
    with pytest.raises(TypeError):
        versioned_sync_id(m)  # noqa
    with pytest.raises(TypeError):
        versioned_sync_id(m, "meridian-azimuth-v1")  # noqa
    with pytest.raises(TypeError):
        versioned_sync_id(m, "meridian-azimuth-v1", [(1, "Vehicle.Speed")])  # noqa: names is keyword-only


def test_duplicate_signal_id_with_two_fqns_is_refused():
    old, new = _renames()[0]
    m = _build(old, "Vehicle.OBD.Speed", "Vehicle.Custom.A")
    with pytest.raises(ValueError, match="signal ID 1"):
        versioned_sync_id(m, _BASE, names=[(1, old), (1, new)])
    # The same pair twice is not a conflict.
    assert versioned_sync_id(m, _BASE, names=[(1, old), (1, old)]) == versioned_sync_id(m, _BASE, names=[(1, old)])


# ── build_manifest passes CAN + OBD + custom names ────────────────────────

def test_build_manifest_hashes_can_obd_and_custom_names():
    m = _build("Vehicle.Speed.A", "Vehicle.OBD.Speed", "Vehicle.Custom.A")
    expected = versioned_sync_id(m, "meridian-azimuth-v1", names=[
        (1, "Vehicle.Speed.A"), (2, "Vehicle.Speed"), (50, "Vehicle.OBD.Speed"), (700, "Vehicle.Custom.A"),
    ])
    assert m.sync_id == expected


def test_build_manifest_obd_rename_changes_id():
    a = _build("Vehicle.Speed.A", "Vehicle.OBD.Speed", "Vehicle.Custom.A")
    b = _build("Vehicle.Speed.A", "Vehicle.OBD.VehicleSpeed", "Vehicle.Custom.A")
    assert _bytes_without_sync_id(a) == _bytes_without_sync_id(b)
    assert a.sync_id != b.sync_id


def test_build_manifest_custom_rename_changes_id():
    a = _build("Vehicle.Speed.A", "Vehicle.OBD.Speed", "Vehicle.Custom.A")
    b = _build("Vehicle.Speed.A", "Vehicle.OBD.Speed", "Vehicle.Custom.B")
    assert _bytes_without_sync_id(a) == _bytes_without_sync_id(b)
    assert a.sync_id != b.sync_id


# ── write_version_snapshot never overwrites a published name ──────────────

class ConditionalFakeTable:
    """DDB fake that evaluates the SIGNAL_NAME# condition and refuses a failing put like DynamoDB.

    A put without a ConditionExpression overwrites, as DynamoDB does.
    """

    def __init__(self):
        self.items: dict = {}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeValues=None):
        key = (Item["pk"], Item["sk"])
        existing = self.items.get(key)
        if ConditionExpression is not None:
            if ConditionExpression != "attribute_not_exists(pk) OR fullyQualifiedName = :fqn":
                raise ValueError(f"unrecognised condition {ConditionExpression!r}")
            ok = existing is None or existing.get("fullyQualifiedName") == ExpressionAttributeValues[":fqn"]
            if not ok:
                from botocore.exceptions import ClientError
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "failed"}},
                                  "PutItem")
        self.items[key] = dict(Item)

    def get_item(self, Key):
        it = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": it} if it else {}


def _name_rows(can_rows, obd_rows, custom_rows):
    """The rows main() passes to write_version_snapshot."""
    return (list(can_rows)
            + [(r[0], r[1], r[2], None) for r in obd_rows]
            + [(r[0], r[1], r[2], None) for r in custom_rows])


def test_rewriting_the_same_snapshot_succeeds():
    old, _new = _renames()[0]
    rows = _rows(old, "Vehicle.OBD.Speed", "Vehicle.Custom.A")
    m = build_manifest(dm_pb2, rows[0], rows[2], _BASE, obd_rows=rows[1])
    table = ConditionalFakeTable()
    write_version_snapshot(table, m, _name_rows(*rows))
    first = {k: v for k, v in table.items.items() if k[1].startswith("SIGNAL_NAME#")}
    write_version_snapshot(table, m, _name_rows(*rows))
    again = {k: v for k, v in table.items.items() if k[1].startswith("SIGNAL_NAME#")}
    assert first == again and len(first) == 4
    assert again[(f"DECODER#{m.sync_id}#1", "SIGNAL_NAME#00001")]["fullyQualifiedName"] == old


def test_snapshot_refuses_a_different_fqn_under_existing_sync_id():
    old, new = _renames()[0]
    rows = _rows(old, "Vehicle.OBD.Speed", "Vehicle.Custom.A")
    m = build_manifest(dm_pb2, rows[0], rows[2], _BASE, obd_rows=rows[1])
    table = ConditionalFakeTable()
    write_version_snapshot(table, m, _name_rows(*rows))

    renamed = _rows(new, "Vehicle.OBD.Speed", "Vehicle.Custom.A")
    with pytest.raises(RuntimeError) as exc:
        write_version_snapshot(table, m, _name_rows(*renamed))  # same sync ID, new name
    msg = str(exc.value)
    assert m.sync_id in msg and "signal 1" in msg and new in msg and "never overwritten" in msg
    # The published name is untouched.
    assert table.items[(f"DECODER#{m.sync_id}#1", "SIGNAL_NAME#00001")]["fullyQualifiedName"] == old
