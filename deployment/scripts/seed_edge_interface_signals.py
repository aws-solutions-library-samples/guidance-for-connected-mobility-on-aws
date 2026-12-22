#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Seed decoder rows into cms-{stage}-decoder-manifest and catalog rows into
cms-{stage}-signal-catalog for four FWE edge-interface signal groups (spec
.kiro/specs/2026-12-02-fwe-edge-interfaces/, D3, D7 and D6):

  1. The default OBD block's 238 signals (deployment/config/obd/obd_default_block.json, spec
     .kiro/specs/2026-12-07-vss-6-1-signal-alignment/ D9): OBD_SIGNAL on the block's interface "0",
     IDs 1000 + PID (one decoder for the PID) or 2000 + 16*PID + k (several), so 1000-1255 and
     2000-6095. Decoder payloads, units and ranges come from the block (source: FWE v1.3.5's
     obd-decoders.json, Apache-2.0).
  2. 31 SOME/IP sensors (IDs 1300-1330, interfaceId "SOMEIP",
     CUSTOM_DECODING_SIGNAL): FWE's example sensors in custom-decoders-someip.json order, with
     custom-nodes-someip.json's data types, pinned by tests/fixtures/fwe_edge_nodes_subset.json.
  3. Vehicle.CMS.StoredDataUploadRequest (ID 1350, CAN, frame 458,
     signal "StoredDataUploadRequest" from cms-fleet.dbc).
  4. 7 SOME/IP actuators (IDs 1331-1337, interfaceId "SOMEIP",
     CUSTOM_DECODING_SIGNAL): FWE's example actuators from custom-decoders-someip.json /
     custom-nodes-someip.json, catalog rows carrying actuator command metadata.
  5. 14 body commands (IDs 1500-1513, interfaceId "CMS_BODY_CMD", CUSTOM_DECODING_SIGNAL,
     customDecodingId = FQN), read from services/_shared/body_command_map.json (spec
     .kiro/specs/2026-12-10-one-cloud-connection-per-car/ § "Command map (D3)", task T6.0).
     Opt-in with --body-commands: the Makefile's seed target runs this script with --apply on
     every deploy, and these rows must reach staging only through T6.1 (user go, move guard,
     one car first). Their catalog rows carry the command under ``bodyCommand``, not
     ``actuator``: the sensor rows (156, 158, ...) already hold ``actuator.commandName`` for
     the same names, and commands_lambda's generic path picks the first catalog row whose
     ``actuator.commandName`` matches, and the catalog API lists every ``actuator`` row.

--model <name> limits decoder writes to that model's partition; catalog rows are still
planned once per run.

Dry run by default; pass --apply to write to DDB.  Writes only absent rows,
leaves identical rows alone, and refuses (writing nothing) if any existing
row differs.  One difference is allowed: a catalog row that matches except
that it has neither min_value nor max_value (stage 4's ten OBD rows) gets
the range added by a conditional update ("range added"), never a whole-row
put.  generate_decoder_manifest.py builds the next manifest version from
these rows alongside the existing CAN rows.

--apply also refuses until the generator can carry every planned row
(check_generator_carries): today's generator rejects non-STRING custom-decoding
rows and has no OBD reader, so rows applied early would stop every later
manifest build. Task T3.1 adds both (``obd_rows_from_items``).

Usage:
    python3 deployment/scripts/seed_edge_interface_signals.py --stage staging --region us-west-2
    python3 deployment/scripts/seed_edge_interface_signals.py --stage staging --region us-west-2 --apply
    python3 deployment/scripts/seed_edge_interface_signals.py --stage staging --region us-west-2 \\
        --body-commands --model MERIDIAN-WINDROSE
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from decimal import Decimal

# spec T2.4 / D4: canonical row carrier; the actual write partitions are
# per-model Meridian decoder manifests (seed() iterates fwe_model_manifests.yaml).
DECODER_NAME = "cms-fleet-v3"
DECODER_VERSION = "1"

# ── OBD rows (VSS 6.1 D9) ─────────────────────────────────────────────────
# Every signal of the default OBD block. The block is the one source of OBD IDs, names,
# payloads, units and ranges; _lib/obd_block.load_block validates its D9 rules.
_LIB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)
import obd_block  # noqa: E402

#: Key order of an OBD payload's JSON: FWE obd-decoders.json's, which stage 4 serialised, so staging's ten rows
#: keep their bytes (decoder_rows.candidate_rows and the retire parity capture compare bytes). Other keys
#: (``isSigned``) follow in the block's order.
_OBD_PAYLOAD_KEY_ORDER = (
    "byteLength", "offset", "pid", "pidResponseLength", "scaling", "serviceMode", "startByte",
    "bitMaskLength", "bitRightShift",
)


def _obd_payload_json(obd_signal: dict) -> str:
    """The block row's obdSignal as JSON, keys in _OBD_PAYLOAD_KEY_ORDER then the rest."""
    ordered = {k: obd_signal[k] for k in _OBD_PAYLOAD_KEY_ORDER if k in obd_signal}
    ordered.update({k: v for k, v in obd_signal.items() if k not in ordered})
    return json.dumps(ordered)


#: Catalog attributes the seeder may add to an existing row that lacks both (conditional update).
RANGE_FIELDS = ("min_value", "max_value")

#: FleetWise data types → the catalog's data_type vocabulary (boolean, float, integer, string).
CATALOG_DATA_TYPE: dict = {
    "INT32": "integer", "INT64": "integer", "BOOLEAN": "boolean",
    "FLOAT": "float", "DOUBLE": "float", "STRING": "string",
}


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
REQUEST_FQN = "Vehicle.CMS.StoredDataUploadRequest"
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


# ── body-command rows (spec 2026-12-10-one-cloud-connection-per-car D3, group 5) ──
# Read from services/_shared/body_command_map.json through its reader; this file holds no copy.
BODY_COMMAND_INTERFACE_ID = "CMS_BODY_CMD"
BODY_COMMAND_ID_RANGE = (1500, 1531)  # inclusive; research/command-map.md § Map
BODY_COMMAND_SIGNAL_GROUP = "Command"
BODY_COMMAND_SOURCE = "fwe-body-command"

_SERVICES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../services")


def _body_command_map():
    """The services/_shared/body_command_map module (the map's only reader)."""
    services = os.path.abspath(_SERVICES_DIR)
    if services not in sys.path:
        sys.path.insert(0, services)
    from _shared import body_command_map  # noqa: PLC0415
    return body_command_map


def _body_command_rows() -> list:
    """(map row, interfaceId) for every body command; refuses a map whose interface or IDs this seeder can't place."""
    bcm = _body_command_map()
    doc = bcm.load_file(bcm.MAP_PATH)
    if doc["interfaceId"] != BODY_COMMAND_INTERFACE_ID:
        raise ValueError(f"body command map interfaceId {doc['interfaceId']!r}, expected {BODY_COMMAND_INTERFACE_ID!r}")
    lo, hi = BODY_COMMAND_ID_RANGE
    for row in doc["rows"]:
        if not lo <= row.signal_id <= hi:
            raise ValueError(f"body command {row.name}: signal ID {row.signal_id} outside {lo}-{hi}")
        if row.custom_decoder != row.fqn:
            raise ValueError(f"body command {row.name}: customDecoder {row.custom_decoder!r} is not its FQN")
    return list(doc["rows"])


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
    """Normalise DDB Decimal values for comparison (a planned Decimal and a stored Decimal compare by value)."""
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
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


def _only_range_missing(existing: dict, wanted: dict) -> bool:
    """True iff ``existing`` is ``wanted`` without both RANGE_FIELDS (a row seeded before ranges existed)."""
    if not all(f in wanted for f in RANGE_FIELDS) or any(f in existing for f in RANGE_FIELDS):
        return False
    return _same(existing, {k: v for k, v in wanted.items() if k not in RANGE_FIELDS})


# ── plan ──────────────────────────────────────────────────────────────────

def plan(decoder_rows: list, catalog_ids: dict, body_commands: bool = False) -> list:
    """Return [(table_kind, key, item)]: one decoder and one catalog row per signal
    (238 OBD + 31 SOME/IP sensors + 7 actuators + the request signal = 277 signals, 554 items;
    group 5's 14 body commands add 28 with ``body_commands``).

    decoder_rows: existing rows from cms-{stage}-decoder-manifest (conflict check).
    catalog_ids:  existing {vss_path: signal_id} from cms-{stage}-signal-catalog.
    body_commands: add group 5, the body-command rows from body_command_map.json.

    Raises ValueError if any of our signal IDs or FQNs already belong to another signal.
    OBD IDs fall in 1000-1255 and 2000-6095 (obd_block.OBD_ID_RANGES); the others in 1300-1350, and group 5's in
    BODY_COMMAND_ID_RANGE (1500-1531).
    """
    import zstandard

    pk = f"DECODER#{DECODER_NAME}#{DECODER_VERSION}"
    compressor = zstandard.ZstdCompressor()

    items: list = []

    # 1. OBD rows: every default-block signal
    block = obd_block.load_block()
    for sig in block["signals"]:
        fqn, signal_id = sig["fullyQualifiedName"], sig["signalId"]
        payload_b64 = base64.b64encode(
            compressor.compress(_obd_payload_json(sig["obdSignal"]).encode())
        ).decode()
        g, n = _obd_catalog_key(fqn)
        decoder_item = {
            "pk":                     pk,
            "sk":                     f"SIGNAL_DECODER#{fqn}",
            "decoderManifestName":    DECODER_NAME,
            "decoderManifestVersion": DECODER_VERSION,
            "fullyQualifiedName":     fqn,
            "signalId":               signal_id,
            "interfaceId":            sig["interfaceId"],
            "signalDecoderType":      "OBD_SIGNAL",
            "signalDecoderPayloadType": "COMPRESSED_ZSTD",
            "signalDecoderPayload":   payload_b64,
        }
        # As classify.obd_block_row (spec folder): no json_field; signal_id an int like the other rows here.
        # min_value/max_value are DDB Numbers, as seed_signal_catalog.snapshot_item writes them (review g3d1 C1).
        catalog_item = {
            "signal_group": g,
            "signal_name":  n,
            "signal_id":    signal_id,
            "vss_path":     fqn,
            "data_type":    sig["dataType"],
            "unit":         sig["unit"],
            "status":       "active",
            "source":       "fwe-obd",
            "min_value":    Decimal(sig["min"]),
            "max_value":    Decimal(sig["max"]),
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

    # 5. Body-command rows (opt-in; see the module docstring)
    if body_commands:
        for row in _body_command_rows():
            fqn = row.fqn
            n = fqn[len("Vehicle."):]
            cmd: dict = {
                "commandName": row.name,
                "interface":   BODY_COMMAND_INTERFACE_ID,
                "signalType":  row.fwe_type,
                "kind":        row.kind,
            }
            if row.arg_min is not None:
                cmd["min"] = str(row.arg_min)
                cmd["max"] = str(row.arg_max)
            decoder_item = {
                "pk":                     pk,
                "sk":                     f"SIGNAL_DECODER#{fqn}",
                "decoderManifestName":    DECODER_NAME,
                "decoderManifestVersion": DECODER_VERSION,
                "fullyQualifiedName":     fqn,
                "signalId":               row.signal_id,
                "interfaceId":            BODY_COMMAND_INTERFACE_ID,
                "signalDecoderType":      "CUSTOM_DECODING_SIGNAL",
                "dataType":               row.fwe_type,
                "customDecodingId":       fqn,
            }
            catalog_item = {
                "signal_group": BODY_COMMAND_SIGNAL_GROUP,
                "signal_name":  n,
                "signal_id":    row.signal_id,
                "vss_path":     fqn,
                "data_type":    CATALOG_DATA_TYPE[row.fwe_type],
                "unit":         "",
                "status":       "active",
                "source":       BODY_COMMAND_SOURCE,
                "bodyCommand":  cmd,
            }
            items.append(("decoder", {"pk": pk, "sk": f"SIGNAL_DECODER#{fqn}"}, decoder_item))
            items.append(("catalog", {"signal_group": BODY_COMMAND_SIGNAL_GROUP, "signal_name": n}, catalog_item))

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
    body = {it["fullyQualifiedName"]: it for it in decoder_items
            if it.get("interfaceId") == BODY_COMMAND_INTERFACE_ID}
    obd = {it["fullyQualifiedName"] for it in decoder_items if it.get("signalDecoderType") == "OBD_SIGNAL"}
    problems = []
    try:
        carried_rows = gen.custom_rows_from_items(decoder_items, ids)
        carried = {r[0] for r in carried_rows}
        if not someip <= carried:
            problems.append(f"{len(someip - carried)} SOME/IP rows not carried")
        if body:
            ptypes = getattr(gen, "_SOMEIP_PTYPE_MAP", None)
            by_fqn = {r[0]: r for r in carried_rows}
            for fqn, it in sorted(body.items()):
                r = by_fqn.get(fqn)
                if r is None:
                    problems.append(f"body command {fqn} not carried")
                elif len(r) < 5 or ptypes is None or r[2] != BODY_COMMAND_INTERFACE_ID or r[3] != fqn \
                        or r[4] != ptypes.get(it["dataType"]):
                    problems.append(f"body command {fqn} carried as {r!r}, not as a {it['dataType']} custom "
                                    f"decoder {fqn!r} on {BODY_COMMAND_INTERFACE_ID}")
    except Exception as e:  # the reader refuses a row type it doesn't support
        problems.append(f"custom-decoding reader refuses the custom-decoding rows ({e})")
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

def _partition_rows(table, pk: str) -> list:
    """Every SIGNAL_DECODER# row under ``pk`` (paginated)."""
    kwargs = {
        "KeyConditionExpression": "pk = :pk AND begins_with(sk, :prefix)",
        "ExpressionAttributeValues": {":pk": pk, ":prefix": "SIGNAL_DECODER#"},
    }
    resp = table.query(**kwargs)
    rows = list(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        resp = table.query(ExclusiveStartKey=resp["LastEvaluatedKey"], **kwargs)
        rows.extend(resp.get("Items", []))
    return rows


def seed(session, stage: str, region: str, dry_run: bool = True, model=None, body_commands: bool = False) -> dict:
    """Write planned rows that are absent; skip identical ones; refuse on diffs.

    Writes catalog rows once per run. For each Meridian model in
    fwe_model_manifests.yaml (only ``model`` if given), computes the signal_set subset and
    writes the per-model DECODER#<ref>#1 partition rows. ``body_commands`` adds group 5.

    A catalog row that lacks only the planned min_value/max_value gets them by a conditional
    update (``range``); any other difference refuses.

    Returns {'write': n, 'same': n, 'range': n, 'dry_run': dry_run, 'models': [...], 'by_partition': {...}}.
    Raises RuntimeError (nothing written) if any existing row differs, if a target partition
    already uses a planned signal ID for another FQN, or if the generator can't carry the
    planned rows (--apply only). Raises ValueError for an unknown ``model``.
    """
    import os as _os
    import sys as _sys
    _scripts = _os.path.dirname(_os.path.abspath(__file__))
    _lib = _os.path.join(_scripts, "_lib")
    if _scripts not in _sys.path:
        _sys.path.insert(0, _scripts)
    if _lib not in _sys.path:
        _sys.path.insert(0, _lib)
    import decoder_rows as dr  # noqa: PLC0415
    import fwe_model_manifest_content as fmmc  # noqa: PLC0415
    from generate_decoder_manifest import _decoder_rows_and_catalog_ids  # noqa: PLC0415

    config = fmmc.load_config()
    models_config = config.get("models", {})
    if model is not None and model not in models_config:
        raise ValueError(f"unknown model {model!r}; known: {sorted(models_config)}")
    target_models = {m: s for m, s in models_config.items() if model is None or m == model}

    ddb = session.resource("dynamodb", region_name=region)
    tables = {
        "decoder": ddb.Table(f"cms-{stage}-decoder-manifest"),
        "catalog": ddb.Table(f"cms-{stage}-signal-catalog"),
    }

    # Load catalog once: full items for signal_set, plus IDs dict for plan().
    catalog = dr.scan_catalog(tables["catalog"])
    catalog_ids_map = dr.catalog_ids(catalog)

    # Load existing decoder rows from the cms-fleet-v3 partition (for plan()'s conflict check).
    # reads the retired baseline partition's rows; retire spec T7.10 decides
    existing_decoder_rows, _ = _decoder_rows_and_catalog_ids(session, stage, region, manifest_name="cms-fleet-v3")

    # Build plan once using the canonical DECODER_NAME partition.
    items = plan(existing_decoder_rows, catalog_ids_map, body_commands=body_commands)

    # Catalog items are per-run (not per model).
    catalog_plan_items = [(kind, key, item) for kind, key, item in items if kind == "catalog"]

    # Plan's decoder items indexed by sk (what this seeder writes, in canonical form).
    plan_items_by_sk = {
        item["sk"]: {k: v for k, v in item.items() if k not in ("pk", "decoderManifestName")}
        for kind, _, item in items if kind == "decoder"
    }

    if plan_items_by_sk:
        try:
            check_generator_carries(items, catalog_ids_map)
        except RuntimeError as e:
            if not dry_run:
                raise
            print(f"  [DRY RUN] --apply would refuse: {e}")

    # signal_set()'s candidates: the cms-fleet-v3 partition's rows, then this run's plan rows, then the DBC rows built
    # from code, each only where the set lacks its sk. signal_set() checks keepSignals/dropSignals IDs against the set
    # and decides each row on its own, so extra rows can't change which plan rows a model keeps. The retire spec
    # (D4/T2.4) stopped writing the partition, so on a fresh deploy it is empty and only the code-built DBC rows supply
    # IDs such as 282 (issue 2026-12-15-fresh-deploy-diag-edge-seeders-read-retired-v3-partition).
    candidate_rows_for_set = [
        {k: v for k, v in r.items() if k not in ("pk", "decoderManifestName")}
        for r in existing_decoder_rows
    ]
    candidate_sks = {r.get("sk") for r in candidate_rows_for_set}
    for row in list(plan_items_by_sk.values()) + dr.dbc_rows(catalog_ids_map):
        if row["sk"] not in candidate_sks:
            candidate_rows_for_set.append(row)
            candidate_sks.add(row["sk"])

    # Collect writes and differences across catalog + all models.
    to_write = []   # (model_or_None, kind, key, item)
    n_same = 0
    differ = []     # (model_or_None, sk_or_name)

    range_adds = [] # (key, item): existing catalog rows that only lack the planned range
    for kind, key, item in catalog_plan_items:
        existing = tables[kind].get_item(Key=key).get("Item")
        if existing is None:
            to_write.append((None, kind, key, item))
        elif _same(existing, item):
            n_same += 1
        elif _only_range_missing(existing, item):
            range_adds.append((key, item))
        else:
            differ.append((None, item.get("signal_name", str(key))))

    planned_ids = {int(row["signalId"]): row["fullyQualifiedName"] for row in plan_items_by_sk.values()}
    id_conflicts = []   # (model, existing FQN, signal ID, planned FQN)
    by_partition: dict = {"catalog": 0}

    for model_name, model_spec in target_models.items():
        decoder_manifest_ref = model_spec["decoderManifestRef"]
        target_pk = f"DECODER#{decoder_manifest_ref}#{DECODER_VERSION}"
        by_partition[target_pk] = 0

        # plan() checks IDs against the baseline partition's rows only; the rows land in this partition, so check it too.
        for row in _partition_rows(tables["decoder"], target_pk):
            rid = row.get("signalId")
            if rid is not None and int(rid) in planned_ids and row.get("fullyQualifiedName") != planned_ids[int(rid)]:
                id_conflicts.append((model_name, row.get("fullyQualifiedName"), int(rid), planned_ids[int(rid)]))

        # signal_set filters the full candidate set; match by sk to find this seeder's rows.
        kept_rows, _drops = fmmc.signal_set(
            model_name, catalog, candidate_rows_for_set, config
        )
        kept_sks = {row["sk"] for row in kept_rows}

        for sk, plan_row in plan_items_by_sk.items():
            if sk not in kept_sks:
                continue   # signal_set filtered this row out for this model
            item = dict(plan_row)
            item["pk"] = target_pk
            item["decoderManifestName"] = decoder_manifest_ref
            key = {"pk": target_pk, "sk": sk}
            existing = tables["decoder"].get_item(Key=key).get("Item")
            if existing is None:
                to_write.append((model_name, "decoder", key, item))
            elif _same(existing, item):
                n_same += 1
            else:
                differ.append((model_name, sk))

    if id_conflicts:
        raise RuntimeError(f"target partitions already use planned signal IDs for other FQNs, nothing written: "
                           f"{id_conflicts}")
    if differ:
        raise RuntimeError(
            f"existing rows differ from planned ones, nothing written: {differ}"
        )

    for model_name, kind, key, item in to_write:
        by_partition["catalog" if kind == "catalog" else key["pk"]] += 1

    for model_name, kind, key, item in to_write:
        name = item.get("sk", item.get("signal_name"))
        if dry_run:
            if model_name is None:
                print(f"  [DRY RUN] would write {kind} {name}")
            else:
                print(f"  [DRY RUN] would write {model_name} {kind} {name}")
            continue
        first_key = next(iter(key))
        tables[kind].put_item(Item=item, ConditionExpression=f"attribute_not_exists({first_key})")
        print(f"  wrote {kind} {name}")

    for key, item in range_adds:
        name = item["signal_name"]
        if dry_run:
            print(f"  [DRY RUN] would add range to catalog {name}: range added")
            continue
        # SET only while both range attributes are absent: a range another writer added is never overwritten.
        tables["catalog"].update_item(
            Key=key,
            UpdateExpression="SET min_value = :lo, max_value = :hi",
            ConditionExpression="attribute_not_exists(min_value) AND attribute_not_exists(max_value)",
            ExpressionAttributeValues={":lo": item["min_value"], ":hi": item["max_value"]},
        )
        print(f"  range added to catalog {name}")

    return {
        "write": len(to_write),
        "same": n_same,
        "range": len(range_adds),
        "dry_run": dry_run,
        "models": list(target_models.keys()),
        "by_partition": by_partition,
    }


# ── main ──────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--stage",   required=True, help="Deployment stage, e.g. 'staging'")
    p.add_argument("--region",  required=True, help="AWS region, e.g. 'us-west-2'")
    p.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    p.add_argument("--apply", action="store_true",
                   help="Write to DDB (default: dry run)")
    p.add_argument("--model", default=None,
                   help="Only this model's decoder partition (a key of fwe_model_manifests.yaml models); "
                        "catalog rows are still planned once")
    p.add_argument("--body-commands", action="store_true",
                   help="Add the body-command rows from services/_shared/body_command_map.json (T6.1 only)")
    args = p.parse_args(argv)

    dry_run = not args.apply
    if dry_run:
        print(f"DRY RUN (pass --apply to write): stage={args.stage} region={args.region}")
    print(f"model={args.model or 'all'} body_commands={args.body_commands}")

    import boto3
    session = boto3.Session(profile_name=args.profile) if args.profile else boto3.Session()
    result = seed(session, args.stage, args.region, dry_run=dry_run, model=args.model,
                  body_commands=args.body_commands)
    verb = "Would write" if dry_run else "Wrote"
    for partition, n in result["by_partition"].items():
        print(f"  {verb.lower()} {n} rows to {partition}")
    print(f"{verb} {result['write']} rows; range added to {result['range']}; {result['same']} already identical")
    return 0


if __name__ == "__main__":
    sys.exit(main())
