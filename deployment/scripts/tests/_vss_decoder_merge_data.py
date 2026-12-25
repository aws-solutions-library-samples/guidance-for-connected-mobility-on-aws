# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Decoder-manifest fixtures for vss_rename.py --apply/--undo with D10's decoder merges (spec
2026-12-07-vss-6-1-signal-alignment D7 step 3, D10 "What follows a retired ID or field", ``decoder_from``;
Group 3D.2b). IDs and paths are the real ones (renames-by-id-6.1.json, cleanup-6.1.json); payloads are labels.

- ``cms-fleet-v3`` holds 196 (path unchanged) and retired 67 (renames onto 196's path): merge, 196's decoder kept;
  243 and retired 61 (both rename to Vehicle.TraveledDistance, decoder_from 243 <- 61): 61's decoder as 243, 243's
  own item deleted; 42 a plain rename; an untouched item and the CURRENT_BUILD row.
- ``cms-fleet-v4`` holds only retired 67 (no item of 196): merged away, nothing written for 196 (review g3d2 F3);
  with ``decoder_from`` 196 <- 67 it is renumbered to 196 at 196's path, its own decoding attributes kept.
"""
from __future__ import annotations

import copy
import json
import os
import types

STAGE = "staging"
REGION = "us-west-2"
V3 = "cms-fleet-v3"
V4 = "cms-fleet-v4"
PK3 = f"DECODER#{V3}#1"
PK4 = f"DECODER#{V4}#1"

P_FL_OLD = "Vehicle.Tires.FL.Pressure"
P_196 = "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure"
P_243_OLD = "Vehicle.Odometer"
P_61_OLD = "Vehicle.Powertrain.Odometer"
P_ODO_NEW = "Vehicle.TraveledDistance"
P_SPEED_OLD = "Vehicle.Speed"
P_SPEED_NEW = "Vehicle.CMS.Speed"
P_7_OLD = "Vehicle.Body.HazardLights.Active"
P_27_OLD = "Vehicle.Lighting.Hazard.Active"
P_139 = "Vehicle.Body.Lights.Hazard.IsSignaling"

BY_ID = {
    "67": {"old": P_FL_OLD, "new": P_196, "retired_to": "196"},
    "243": {"old": P_243_OLD, "new": P_ODO_NEW},
    "61": {"old": P_61_OLD, "new": P_ODO_NEW, "retired_to": "243"},
    "42": {"old": P_SPEED_OLD, "new": P_SPEED_NEW},
    "7": {"old": P_7_OLD, "new": P_139, "retired_to": "139"},
    "27": {"old": P_27_OLD, "new": P_139, "retired_to": "139"},
}
DECODER_FROM = {"243": "61", "257": "50"}


def item(pk: str, fqn: str, sid: int, payload: str, *, message_id: int = 100, raw: bytes | None = None) -> dict:
    out = {
        "pk": {"S": pk},
        "sk": {"S": f"SIGNAL_DECODER#{fqn}"},
        "fullyQualifiedName": {"S": fqn},
        "signalId": {"N": str(sid)},
        "decoderManifestVersion": {"N": "1"},
        "interfaceId": {"S": "1"},
        "signalDecoderType": {"S": "CAN_SIGNAL_DECODER"},
        "signalDecoderPayloadType": {"S": "COMPRESSED_ZSTD"},
        "signalDecoderPayload": {"S": payload},
        "messageId": {"N": str(message_id)},
    }
    if raw is not None:
        out["rawFrame"] = {"B": raw}
    return out


def decoder_items() -> list[dict]:
    return [
        {"pk": {"S": PK3}, "sk": {"S": "CURRENT_BUILD"}, "version": {"N": "1"}},
        item(PK3, P_196, 196, "canon196", message_id=600),
        item(PK3, P_FL_OLD, 67, "ret67", message_id=601, raw=b"\x00\x01\xff"),
        item(PK3, P_243_OLD, 243, "own243-frame424", message_id=424),
        item(PK3, P_61_OLD, 61, "ret61-frame258", message_id=258),
        item(PK3, P_SPEED_OLD, 42, "speed", message_id=10),
        item(PK3, "Vehicle.Untouched", 5, "untouched", message_id=11),
        item(PK4, P_FL_OLD, 67, "v4-ret67", message_id=701),
    ]


class FakeScope:
    def __init__(self, bases):
        self.bases_in_scope = set(bases)
        self.bases_out_of_scope: set = set()
        self.named_missing: dict = {}
        self.snapshots: set = set()


def precondition_mod(bases=(V3, V4)):
    report = types.SimpleNamespace(ok=True, findings=[], state="pre-rename", counts={}, scope=FakeScope(bases))
    return types.SimpleNamespace(run_all=lambda *a, **kw: report, partition_name=lambda pk: pk.split("#", 2)[1])


def patch(monkeypatch, vss_rename, *, by_id=None, decoder_from=None, bases=(V3, V4), units=None):
    """``units`` (plan_decoder's D11 inputs) defaults to no conversions: these fixtures' payloads are labels, so
    D11 can't judge them; the D11 tests pass real ones."""
    monkeypatch.setattr(vss_rename, "_vss_precondition_mod", precondition_mod(bases))
    monkeypatch.setattr(vss_rename._vss_paths, "load_renames_by_id", lambda *a, **kw: copy.deepcopy(by_id or BY_ID))
    monkeypatch.setattr(vss_rename, "_load_seed_items", lambda *a, **kw: [])
    monkeypatch.setattr(vss_rename, "_load_decoder_from",
                        lambda *a, **kw: dict(DECODER_FROM if decoder_from is None else decoder_from))
    no_units = {"conversions": {}, "retired": {}, "dbc_scaling": {}}
    monkeypatch.setattr(vss_rename, "_load_units", lambda: no_units if units is None else units)


def other_tables() -> dict:
    return {f"cms-{STAGE}-model-manifest": [], f"cms-{STAGE}-storage-vehicles": []}


# --- D11 (T3.5b (a)): the staging Meridian partitions as captured 2026-12-09, before the rename and before p258
# converted their CONVERT rows (every CAN row at DBC scaling; azimuth also holds the stale 64 outside its set).
CAPTURE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures",
                            "retire_meridian_rows_2026-12-09.json")


def _capture_wire(row: dict, pk: str) -> dict:
    out = {"pk": {"S": pk}}
    for k, v in row.items():
        out[k] = {"N": str(v)} if isinstance(v, int) else {"S": v}
    return out


def meridian_capture_items() -> tuple[list[dict], tuple[str, ...]]:
    """(wire items of the 7 Meridian partitions as captured, their manifest refs)."""
    with open(CAPTURE_PATH) as fh:
        fx = json.load(fh)
    items: list[dict] = []
    refs: list[str] = []
    for _name, entry in sorted(fx["models"].items()):
        pk = f"DECODER#{entry['ref']}#1"
        sks = set(entry["sks"])
        items += [_capture_wire(r, pk) for r in fx["baseline_rows"] if r["sk"] in sks]
        refs.append(entry["ref"])
    return items, tuple(refs)


# --- A large partition (Group 3D.2b, TransactWriteItems limit): 150 plain renames plus one merge group ----------
# The merge group (canonical 2000 and retired 2001 landing on one new FQN: 3 operations) sorts first, so the
# packing is 3 + 48*2 = 99 | 50*2 | 50*2 | 2*2 and a split at a flat 100-operation boundary lands inside a group.
LARGE_N = 150
P_MERGE_NEW = "Vehicle.SynNew.A-merged"


def large_by_id() -> dict:
    out = {str(1000 + i): {"old": f"Vehicle.SynOld.P{i:03d}", "new": f"Vehicle.SynNew.P{i:03d}"}
           for i in range(LARGE_N)}
    out["2000"] = {"old": "Vehicle.SynOld.Canon", "new": P_MERGE_NEW}
    out["2001"] = {"old": "Vehicle.SynOld.Ret", "new": P_MERGE_NEW, "retired_to": "2000"}
    return out


def large_items() -> list[dict]:
    return (
        [{"pk": {"S": PK3}, "sk": {"S": "CURRENT_BUILD"}, "version": {"N": "1"}}]
        + [item(PK3, f"Vehicle.SynOld.P{i:03d}", 1000 + i, f"p{i}", message_id=1000 + i) for i in range(LARGE_N)]
        + [item(PK3, "Vehicle.SynOld.Canon", 2000, "canon2000"), item(PK3, "Vehicle.SynOld.Ret", 2001, "ret2001")]
    )


def op_target(op: dict, by_id: dict) -> str:
    """The new-FQN sk an --apply operation's target group lands on."""
    (kind, body), = op.items()
    if kind == "Put":
        return body["Item"]["sk"]["S"]
    old = body["Key"]["sk"]["S"].split("#", 1)[1]
    return "SIGNAL_DECODER#" + {e["old"]: e["new"] for e in by_id.values()}[old]
