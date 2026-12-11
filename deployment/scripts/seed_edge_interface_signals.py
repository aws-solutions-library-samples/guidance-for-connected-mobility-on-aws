#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Seed decoder rows into cms-{stage}-decoder-manifest and catalog rows into
cms-{stage}-signal-catalog for four FWE edge-interface signal groups (spec
.kiro/specs/2026-12-02-fwe-edge-interfaces/, D3, D7 and D6):

  1. 10 OBD PIDs (IDs 1000+PID, interfaceId "0", OBD_SIGNAL): the simulated ECU's 9
     (services/simulation/obd_pids.py) plus 04 engine load, which real cars answer, from
     services/simulation/tests/fixtures/fwe_obd_decoders_subset.json
     (source: aws/aws-iot-fleetwise-edge v1.3.5, Apache-2.0).
  2. 31 SOME/IP sensors (IDs 1300-1330, interfaceId "SOMEIP",
     CUSTOM_DECODING_SIGNAL): FWE's example sensors in custom-decoders-someip.json order, with
     custom-nodes-someip.json's data types, pinned by tests/fixtures/fwe_edge_nodes_subset.json.
  3. Vehicle.Cms.StoredDataUploadRequest (ID 1350, CAN, frame 458,
     signal "StoredDataUploadRequest" from cms-fleet.dbc).
  4. 7 SOME/IP actuators (IDs 1331-1337, interfaceId "SOMEIP",
     CUSTOM_DECODING_SIGNAL): FWE's example actuators from custom-decoders-someip.json /
     custom-nodes-someip.json, catalog rows carrying actuator command metadata.

Dry run by default; pass --apply to write to DDB.  Writes only absent rows,
leaves identical rows alone, and refuses (writing nothing) if any existing
row differs.  generate_decoder_manifest.py builds the next manifest version
from these rows alongside the existing CAN rows.

--apply also refuses until the generator can carry every planned row
(check_generator_carries): today's generator rejects non-STRING custom-decoding
rows and has no OBD reader, so rows applied early would stop every later
manifest build. Task T3.1 adds both (``obd_rows_from_items``).

Usage:
    python3 deployment/scripts/seed_edge_interface_signals.py --stage staging --region us-west-2
    python3 deployment/scripts/seed_edge_interface_signals.py --stage staging --region us-west-2 --apply
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys

DECODER_NAME = "cms-fleet-v3"
DECODER_VERSION = "1"

# ── OBD PID rows (D3) ─────────────────────────────────────────────────────
# Loaded from the committed fixture (services/simulation/tests/fixtures/fwe_obd_decoders_subset.json)
# which carries a source attribution line; use that file, not /tmp/fwe, for portability.
_FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "../../services/simulation/tests/fixtures/fwe_obd_decoders_subset.json",
)

# PIDs we seed: what real cars answer (spec D3). The simulated ECU answers all of them except
# REAL_CAR_ONLY_PIDS, whose source the simulator doesn't produce (user, 2026-12-03: keep them in
# the catalog and the manifests; only the simulated ECU leaves them out).
# Key: pid integer → (fqn, signal_id)
REAL_CAR_ONLY_PIDS = frozenset({0x04})
_OBD_PIDS: dict = {
    0x04: ("Vehicle.OBD.EngineLoad",           1004),
    0x05: ("Vehicle.OBD.CoolantTemperature",    1005),
    0x0C: ("Vehicle.OBD.EngineSpeed",           1012),
    0x0D: ("Vehicle.OBD.Speed",                 1013),
    0x0F: ("Vehicle.OBD.IntakeTemp",            1015),
    0x11: ("Vehicle.OBD.ThrottlePosition",      1017),
    0x2F: ("Vehicle.OBD.FuelLevel",             1047),
    0x42: ("Vehicle.OBD.ControlModuleVoltage",  1066),
    0x46: ("Vehicle.OBD.AmbientAirTemperature", 1070),
    0x5B: ("Vehicle.OBD.HybridBatteryRemaining", 1091),
}


#: Catalog units, from FWE's obd-nodes.json units (percent, celsius, rpm, km/h, V) in the
#: catalog's own notation (signal_catalog_seed.json uses "%", "°C", "V").
OBD_UNITS: dict = {
    "Vehicle.OBD.EngineLoad":            "%",
    "Vehicle.OBD.CoolantTemperature":    "°C",
    "Vehicle.OBD.EngineSpeed":           "rpm",
    "Vehicle.OBD.Speed":                 "km/h",
    "Vehicle.OBD.IntakeTemp":            "°C",
    "Vehicle.OBD.ThrottlePosition":      "%",
    "Vehicle.OBD.FuelLevel":             "%",
    "Vehicle.OBD.ControlModuleVoltage":  "V",
    "Vehicle.OBD.AmbientAirTemperature": "°C",
    "Vehicle.OBD.HybridBatteryRemaining": "%",
}

#: FleetWise data types → the catalog's data_type vocabulary (boolean, float, integer, string).
CATALOG_DATA_TYPE: dict = {
    "INT32": "integer", "INT64": "integer", "BOOLEAN": "boolean",
    "FLOAT": "float", "DOUBLE": "float", "STRING": "string",
}


def _load_obd_decoder_map() -> dict:
    """Return {fqn: obdSignal_dict} from the committed fixture."""
    data = json.load(open(_FIXTURE_PATH))
    return {row["fullyQualifiedName"]: row["obdSignal"] for row in data["rows"]}


# ── SOME/IP sensor rows (D7) ──────────────────────────────────────────────
# 31 sensors from custom-decoders-someip.json (file order, non-actuator entries only)
# paired with dataType from custom-nodes-someip.json.
# IDs 1300-1330 in this order.
# Source: aws/aws-iot-fleetwise-edge v1.3.5, Apache-2.0.
_SOMEIP_SENSORS: list = [
    # (fqn, custom_decoding_id, data_type)  — IDs assigned 1300+index below
    ("Vehicle.ExampleSomeipInterface.X",        "Vehicle.ExampleSomeipInterface.X",        "INT32"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.A",  "Vehicle.ExampleSomeipInterface.A1.A2.A",  "INT32"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.B",  "Vehicle.ExampleSomeipInterface.A1.A2.B",  "BOOLEAN"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.D",  "Vehicle.ExampleSomeipInterface.A1.A2.D",  "DOUBLE"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.E",  "Vehicle.ExampleSomeipInterface.A1.A2.E",  "INT64"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.F",  "Vehicle.ExampleSomeipInterface.A1.A2.F",  "INT32"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.G",  "Vehicle.ExampleSomeipInterface.A1.A2.G",  "BOOLEAN"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.H",  "Vehicle.ExampleSomeipInterface.A1.A2.H",  "DOUBLE"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.I",  "Vehicle.ExampleSomeipInterface.A1.A2.I",  "INT64"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.J",  "Vehicle.ExampleSomeipInterface.A1.A2.J",  "INT32"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.K",  "Vehicle.ExampleSomeipInterface.A1.A2.K",  "BOOLEAN"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.L",  "Vehicle.ExampleSomeipInterface.A1.A2.L",  "DOUBLE"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.M",  "Vehicle.ExampleSomeipInterface.A1.A2.M",  "INT64"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.N",  "Vehicle.ExampleSomeipInterface.A1.A2.N",  "INT32"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.O",  "Vehicle.ExampleSomeipInterface.A1.A2.O",  "BOOLEAN"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.P",  "Vehicle.ExampleSomeipInterface.A1.A2.P",  "DOUBLE"),
    ("Vehicle.ExampleSomeipInterface.A1.A2.Q",  "Vehicle.ExampleSomeipInterface.A1.A2.Q",  "INT64"),
    ("Vehicle.ExampleSomeipInterface.A1.S",      "Vehicle.ExampleSomeipInterface.A1.S",      "STRING"),
    ("Vehicle.ExampleSomeipInterface.A1.A",      "Vehicle.ExampleSomeipInterface.A1.A",      "BOOLEAN"),
    ("Vehicle.ExampleSomeipInterface.A1.B",      "Vehicle.ExampleSomeipInterface.A1.B",      "INT32"),
    ("Vehicle.ExampleSomeipInterface.A1.C",      "Vehicle.ExampleSomeipInterface.A1.C",      "DOUBLE"),
    ("Vehicle.ExampleSomeipInterface.A1.D",      "Vehicle.ExampleSomeipInterface.A1.D",      "INT64"),
    ("Vehicle.ExampleSomeipInterface.A1.E",      "Vehicle.ExampleSomeipInterface.A1.E",      "BOOLEAN"),
    ("Vehicle.ExampleSomeipInterface.A1.F",      "Vehicle.ExampleSomeipInterface.A1.F",      "INT32"),
    ("Vehicle.ExampleSomeipInterface.A1.G",      "Vehicle.ExampleSomeipInterface.A1.G",      "DOUBLE"),
    ("Vehicle.ExampleSomeipInterface.A1.H",      "Vehicle.ExampleSomeipInterface.A1.H",      "INT64"),
    ("Vehicle.ExampleSomeipInterface.A1.I",      "Vehicle.ExampleSomeipInterface.A1.I",      "BOOLEAN"),
    ("Vehicle.ExampleSomeipInterface.A1.J",      "Vehicle.ExampleSomeipInterface.A1.J",      "INT32"),
    ("Vehicle.ExampleSomeipInterface.A1.K",      "Vehicle.ExampleSomeipInterface.A1.K",      "DOUBLE"),
    ("Vehicle.ExampleSomeipInterface.A1.L",      "Vehicle.ExampleSomeipInterface.A1.L",      "INT64"),
    ("Vehicle.ExampleSomeipInterface.Temperature", "Vehicle.ExampleSomeipInterface.Temperature", "INT32"),
]
_SOMEIP_BASE_ID = 1300  # IDs 1300-1330

# ── SOME/IP actuator rows (D10, group 4) ──────────────────────────────────
# 7 actuators from custom-decoders-someip.json / custom-nodes-someip.json
# (aws/aws-iot-fleetwise-edge v1.3.5, Apache-2.0).
# IDs 1331-1337 in table order.
# Tuple: (fqn, signal_id, data_type, command_name, method_name, response_timeout, min_val, max_val)
# min_val/max_val are strings for integer types, None otherwise.
_SOMEIP_ACTUATORS: list = [
    ("Vehicle.actuator1",  1331, "INT32",   "someip_set_int32",             "setInt32",            "10000", "-2147483648",          "2147483647"),
    ("Vehicle.actuator2",  1332, "INT64",   "someip_set_int64",             "setInt64",            "10000", "-9223372036854775808", "9223372036854775807"),
    ("Vehicle.actuator3",  1333, "BOOLEAN", "someip_set_boolean",           "setBoolean",          "10000", None,                  None),
    ("Vehicle.actuator4",  1334, "FLOAT",   "someip_set_float",             "setFloat",            "10000", None,                  None),
    ("Vehicle.actuator5",  1335, "DOUBLE",  "someip_set_double",            "setDouble",           "10000", None,                  None),
    ("Vehicle.actuator9",  1336, "STRING",  "someip_set_string",            "setString",           "10000", None,                  None),
    ("Vehicle.actuator20", 1337, "INT32",   "someip_set_int32_long_running","setInt32LongRunning", "30000", "-2147483648",          "2147483647"),
]

# ── StoredDataUploadRequest CAN row (D6) ──────────────────────────────────
REQUEST_FQN = "Vehicle.Cms.StoredDataUploadRequest"
REQUEST_SIGNAL_ID = 1350
REQUEST_FRAME_ID = 458
REQUEST_DBC_SIGNAL = "StoredDataUploadRequest"

_DBC_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "../../services/simulation/can/cms-fleet.dbc",
)


def _request_can_params() -> dict:
    """Read frame-458 StoredDataUploadRequest layout from cms-fleet.dbc."""
    import cantools
    db = cantools.database.load_file(_DBC_PATH)
    msg = db.get_message_by_frame_id(REQUEST_FRAME_ID)
    sigs = {s.name: s for s in msg.signals}
    if REQUEST_DBC_SIGNAL not in sigs:
        raise ValueError(f"{REQUEST_DBC_SIGNAL!r} not found in frame {REQUEST_FRAME_ID} of {_DBC_PATH}")
    s = sigs[REQUEST_DBC_SIGNAL]
    return {
        "messageId":   REQUEST_FRAME_ID,
        "startBit":    s.start,
        "length":      s.length,
        "factor":      float(s.scale),
        "offset":      float(s.offset),
        "isSigned":    s.is_signed,
        "isBigEndian": s.byte_order == "big_endian",
    }


# ── catalog key helpers ───────────────────────────────────────────────────

def _obd_catalog_key(fqn: str) -> tuple:
    """(signal_group, signal_name) for an OBD catalog row: the path after "Vehicle.", as for
    SOME/IP rows. A bare name such as "FuelLevel" would match a DBC signal in
    signal_attribution's name tier and be credited to that CAN node."""
    return ("OBD", fqn[len("Vehicle."):])


def _someip_catalog_key(fqn: str) -> tuple:
    """(signal_group, signal_name) — name is the full path after 'Vehicle.'."""
    return ("SOMEIP", fqn[len("Vehicle."):])


# ── utility ───────────────────────────────────────────────────────────────

def _norm(v):
    """Normalise DDB Decimal values for comparison."""
    try:
        from decimal import Decimal
        if isinstance(v, Decimal):
            return int(v) if v == v.to_integral_value() else float(v)
    except ImportError:
        pass
    return v


def _obd_params(item: dict):
    """Decode the obdSignal payload from a DDB item (COMPRESSED_ZSTD)."""
    import zstandard
    raw = item.get("signalDecoderPayload")
    if raw is None:
        return None
    data = base64.b64decode(raw) if isinstance(raw, str) else bytes(raw)
    return json.loads(zstandard.ZstdDecompressor().decompress(data))


def _can_params(item: dict):
    """Decode the CAN payload from a DDB item (COMPRESSED_ZSTD)."""
    return _obd_params(item)  # same encoding


def _same(existing: dict, wanted: dict) -> bool:
    """True iff an existing DDB item holds exactly the same content as the wanted one.

    For rows with a signalDecoderPayload the compressed bytes are compared decoded.
    """
    if set(existing) != set(wanted):
        return False
    for k, v in wanted.items():
        if k == "signalDecoderPayload":
            if _obd_params(existing) != _obd_params(wanted):
                return False
        elif _norm(existing[k]) != _norm(v):
            return False
    return True


# ── plan ──────────────────────────────────────────────────────────────────

def plan(decoder_rows: list, catalog_ids: dict) -> list:
    """Return [(table_kind, key, item)]: one decoder and one catalog row per signal (98 items).

    decoder_rows: existing rows from cms-{stage}-decoder-manifest (conflict check).
    catalog_ids:  existing {vss_path: signal_id} from cms-{stage}-signal-catalog.

    Raises ValueError if any of our signal IDs or FQNs already belong to another signal.
    All IDs fall in [1000, 1399] plus 1350.
    """
    import zstandard

    pk = f"DECODER#{DECODER_NAME}#{DECODER_VERSION}"
    compressor = zstandard.ZstdCompressor()

    items: list = []

    # 1. OBD rows
    obd_map = _load_obd_decoder_map()
    for pid, (fqn, signal_id) in _OBD_PIDS.items():
        obd_signal = obd_map[fqn]
        payload_b64 = base64.b64encode(
            compressor.compress(json.dumps(obd_signal).encode())
        ).decode()
        g, n = _obd_catalog_key(fqn)
        decoder_item = {
            "pk":                     pk,
            "sk":                     f"SIGNAL_DECODER#{fqn}",
            "decoderManifestName":    DECODER_NAME,
            "decoderManifestVersion": DECODER_VERSION,
            "fullyQualifiedName":     fqn,
            "signalId":               signal_id,
            "interfaceId":            "0",
            "signalDecoderType":      "OBD_SIGNAL",
            "signalDecoderPayloadType": "COMPRESSED_ZSTD",
            "signalDecoderPayload":   payload_b64,
        }
        catalog_item = {
            "signal_group": g,
            "signal_name":  n,
            "signal_id":    signal_id,
            "vss_path":     fqn,
            "data_type":    "float",
            "unit":         OBD_UNITS[fqn],
            "status":       "active",
            "source":       "fwe-obd",
        }
        items.append(("decoder", {"pk": pk, "sk": f"SIGNAL_DECODER#{fqn}"}, decoder_item))
        items.append(("catalog", {"signal_group": g, "signal_name": n}, catalog_item))

    # 2. SOME/IP rows
    for idx, (fqn, custom_decoding_id, data_type) in enumerate(_SOMEIP_SENSORS):
        signal_id = _SOMEIP_BASE_ID + idx
        g, n = _someip_catalog_key(fqn)
        decoder_item = {
            "pk":                     pk,
            "sk":                     f"SIGNAL_DECODER#{fqn}",
            "decoderManifestName":    DECODER_NAME,
            "decoderManifestVersion": DECODER_VERSION,
            "fullyQualifiedName":     fqn,
            "signalId":               signal_id,
            "interfaceId":            "SOMEIP",
            "signalDecoderType":      "CUSTOM_DECODING_SIGNAL",
            "dataType":               data_type,
            "customDecodingId":       custom_decoding_id,
        }
        catalog_item = {
            "signal_group": g,
            "signal_name":  n,
            "signal_id":    signal_id,
            "vss_path":     fqn,
            "data_type":    CATALOG_DATA_TYPE[data_type],
            "unit":         "",
            "status":       "active",
            "source":       "fwe-someip",
        }
        items.append(("decoder", {"pk": pk, "sk": f"SIGNAL_DECODER#{fqn}"}, decoder_item))
        items.append(("catalog", {"signal_group": g, "signal_name": n}, catalog_item))

    # 3. StoredDataUploadRequest CAN row
    can_params = _request_can_params()
    payload_b64 = base64.b64encode(
        compressor.compress(json.dumps(can_params).encode())
    ).decode()
    request_decoder_item = {
        "pk":                     pk,
        "sk":                     f"SIGNAL_DECODER#{REQUEST_FQN}",
        "decoderManifestName":    DECODER_NAME,
        "decoderManifestVersion": DECODER_VERSION,
        "fullyQualifiedName":     REQUEST_FQN,
        "signalId":               REQUEST_SIGNAL_ID,
        "interfaceId":            "1",
        "signalDecoderType":      "CAN_SIGNAL_DECODER",
        "signalDecoderPayloadType": "COMPRESSED_ZSTD",
        "signalDecoderPayload":   payload_b64,
    }
    request_catalog_item = {
        "signal_group": "Cms",
        "signal_name":  "StoredDataUploadRequest",
        "signal_id":    REQUEST_SIGNAL_ID,
        "vss_path":     REQUEST_FQN,
        "data_type":    "integer",
        "unit":         "",
        "status":       "active",
        "source":       "can-dbc",
        "actuator":     {"commandName": "request_stored_data_upload", "label": "Request stored data upload", "category": "diagnostics", "valueType": "integer", "min": "1", "max": "1"},
    }
    items.append(("decoder", {"pk": pk, "sk": f"SIGNAL_DECODER#{REQUEST_FQN}"}, request_decoder_item))
    items.append(("catalog", {"signal_group": "Cms", "signal_name": "StoredDataUploadRequest"}, request_catalog_item))

    # 4. SOME/IP actuator rows
    for fqn, signal_id, data_type, command_name, method_name, response_timeout, min_val, max_val in _SOMEIP_ACTUATORS:
        g, n = _someip_catalog_key(fqn)
        value_type = CATALOG_DATA_TYPE[data_type]
        label = f"SOME/IP example: {n} ({method_name})"
        act: dict = {
            "commandName":     command_name,
            "label":           label,
            "category":        "someip",
            "valueType":       value_type,
            "responseTimeout": response_timeout,
            "interface":       "SOMEIP",
            "signalType":      data_type,
        }
        if min_val is not None:
            act["min"] = min_val
        if max_val is not None:
            act["max"] = max_val
        decoder_item = {
            "pk":                     pk,
            "sk":                     f"SIGNAL_DECODER#{fqn}",
            "decoderManifestName":    DECODER_NAME,
            "decoderManifestVersion": DECODER_VERSION,
            "fullyQualifiedName":     fqn,
            "signalId":               signal_id,
            "interfaceId":            "SOMEIP",
            "signalDecoderType":      "CUSTOM_DECODING_SIGNAL",
            "dataType":               data_type,
            "customDecodingId":       fqn,
        }
        catalog_item = {
            "signal_group": g,
            "signal_name":  n,
            "signal_id":    signal_id,
            "vss_path":     fqn,
            "data_type":    value_type,
            "unit":         "",
            "status":       "active",
            "source":       "fwe-someip",
            "actuator":     act,
        }
        items.append(("decoder", {"pk": pk, "sk": f"SIGNAL_DECODER#{fqn}"}, decoder_item))
        items.append(("catalog", {"signal_group": g, "signal_name": n}, catalog_item))

    # Conflict check: no existing decoder row may already use one of our IDs under a different name.
    wanted_ids = {
        it["signalId"]: it["fullyQualifiedName"]
        for kind, _k, it in items
        if kind == "decoder"
    }
    for row in decoder_rows:
        rid = row.get("signalId")
        if rid is None:
            continue
        rid = int(rid)
        if rid in wanted_ids and row.get("fullyQualifiedName") != wanted_ids[rid]:
            raise ValueError(
                f"decoder row {row.get('fullyQualifiedName')!r} already uses signal ID {rid}"
            )

    # Conflict check: no other catalog path may already own one of our IDs (as
    # seed_diag_fault_signals.py refuses for MRET): the generator and both validators
    # resolve signal IDs from the catalog, so one ID would get two meanings.
    for path, cid in catalog_ids.items():
        if cid is None:   # catalog rows give this path different IDs (catalog_ids_from_rows); can't check, refuse
            raise ValueError(f"catalog rows give {path!r} different signal IDs; fix the catalog before seeding")
        cid = int(cid)
        if cid in wanted_ids and path != wanted_ids[cid]:
            raise ValueError(f"catalog signal_id {cid} already belongs to {path!r}, not {wanted_ids[cid]!r}")

    # Conflict check: catalog must not map our FQNs to different IDs.
    wanted_fqns = {it["fullyQualifiedName"]: it["signalId"]
                   for kind, _k, it in items if kind == "decoder"}  # fqn → signal_id
    for fqn, sid in wanted_fqns.items():
        if fqn in catalog_ids and catalog_ids[fqn] != sid:
            raise ValueError(
                f"catalog already has {fqn!r} as signal_id {catalog_ids[fqn]}, not {sid}"
            )

    return items


# ── generator readiness ───────────────────────────────────────────────────

def _generator():
    import generate_decoder_manifest
    return generate_decoder_manifest


def check_generator_carries(items: list, catalog_ids: dict, gen=None) -> None:
    """Raise RuntimeError unless the decoder-manifest generator carries every planned row.

    Uses the generator's own row readers on the planned decoder rows: its custom-decoding
    reader must accept all SOME/IP rows, and it must have an OBD reader
    (``obd_rows_from_items(all_rows, catalog_ids)``, added by T3.1) that returns all OBD rows.
    """
    gen = gen or _generator()
    decoder_items = [it for kind, _k, it in items if kind == "decoder"]
    ids = dict(catalog_ids)
    ids.update({it["vss_path"]: it["signal_id"] for kind, _k, it in items if kind == "catalog"})
    someip = {it["fullyQualifiedName"] for it in decoder_items if it.get("interfaceId") == "SOMEIP"}
    obd = {it["fullyQualifiedName"] for it in decoder_items if it.get("signalDecoderType") == "OBD_SIGNAL"}
    problems = []
    try:
        carried = {r[0] for r in gen.custom_rows_from_items(decoder_items, ids)}
        if not someip <= carried:
            problems.append(f"{len(someip - carried)} SOME/IP rows not carried")
    except Exception as e:  # the reader refuses a row type it doesn't support
        problems.append(f"custom-decoding reader refuses the SOME/IP rows ({e})")
    reader = getattr(gen, "obd_rows_from_items", None)
    if reader is None:
        problems.append("no OBD row reader (obd_rows_from_items)")
    else:
        carried = {r[0] for r in reader(decoder_items, ids)}
        if not obd <= carried:
            problems.append(f"{len(obd - carried)} OBD rows not carried")
    if problems:
        raise RuntimeError(
            "the decoder-manifest generator can't build these rows yet (T3.1); nothing written: "
            + "; ".join(problems)
        )


# ── seed ──────────────────────────────────────────────────────────────────

def seed(session, stage: str, region: str, dry_run: bool = True) -> dict:
    """Write planned rows that are absent; skip identical ones; refuse on diffs.

    Returns {'write': n, 'same': n, 'dry_run': dry_run}.
    Raises RuntimeError (nothing written) if any existing row differs.
    """
    from generate_decoder_manifest import _decoder_rows_and_catalog_ids

    decoder_rows, catalog_ids = _decoder_rows_and_catalog_ids(session, stage, region)
    items = plan(decoder_rows, catalog_ids)

    ddb = session.resource("dynamodb", region_name=region)
    tables = {
        "decoder": ddb.Table(f"cms-{stage}-decoder-manifest"),
        "catalog": ddb.Table(f"cms-{stage}-signal-catalog"),
    }

    to_write, same, differ = [], 0, []
    for kind, key, item in items:
        existing = tables[kind].get_item(Key=key).get("Item")
        if existing is None:
            to_write.append((kind, key, item))
        elif _same(existing, item):
            same += 1
        else:
            differ.append(f"{kind} {key}")

    if differ:
        raise RuntimeError(
            f"existing rows differ from planned ones, nothing written: {differ}"
        )

    if to_write:
        try:
            check_generator_carries(items, catalog_ids)
        except RuntimeError as e:
            if not dry_run:
                raise
            print(f"  [DRY RUN] --apply would refuse: {e}")

    for kind, key, item in to_write:
        name = item.get("sk", item.get("signal_name"))
        if dry_run:
            print(f"  [DRY RUN] would write {kind} {name}")
            continue
        first_key = next(iter(key))
        tables[kind].put_item(Item=item, ConditionExpression=f"attribute_not_exists({first_key})")
        print(f"  wrote {kind} {name}")

    return {"write": len(to_write), "same": same, "dry_run": dry_run}


# ── main ──────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--stage",   required=True, help="Deployment stage, e.g. 'staging'")
    p.add_argument("--region",  required=True, help="AWS region, e.g. 'us-west-2'")
    p.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    p.add_argument("--apply", action="store_true",
                   help="Write to DDB (default: dry run)")
    args = p.parse_args(argv)

    dry_run = not args.apply
    if dry_run:
        print(f"DRY RUN (pass --apply to write): stage={args.stage} region={args.region}")

    import boto3
    session = boto3.Session(profile_name=args.profile) if args.profile else boto3.Session()
    result = seed(session, args.stage, args.region, dry_run=dry_run)
    verb = "Would write" if dry_run else "Wrote"
    print(f"{verb} {result['write']} rows; {result['same']} already identical")
    return 0


if __name__ == "__main__":
    sys.exit(main())
