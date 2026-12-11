#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Seed the 24 frame-457 DIAG_FAULT_STATUS CAN signals (IDs 300-323) and
Vehicle.MultiRisingEdgeTrigger (ID 324, custom-decoding, NAMED_SIGNAL interface)
into cms-{stage}-decoder-manifest, and MRET's row into cms-{stage}-signal-catalog.

Dry run by default; pass --apply to write to DDB. Writes only absent rows, leaves
identical rows alone, and refuses (writing nothing) if an existing row differs.
generate_decoder_manifest.py then builds manifest version 2 from these rows.

Usage:
    python3 deployment/scripts/seed_diag_fault_signals.py --stage staging --region us-west-2
    python3 deployment/scripts/seed_diag_fault_signals.py --stage staging --region us-west-2 --apply
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys

DECODER_NAME = "cms-fleet-v3"
DECODER_VERSION = "1"

# --- Vehicle.MultiRisingEdgeTrigger (ID 324) ---
# decisions.md 2026-12-02: NAMED_SIGNAL supersedes the D10 addendum's UDS_DTC placeholder.
# FWE v1.3.5 looks up the name under the named-signal interface (spec 2e F9).
# 2a window owns the producer and may update the custom_decoding_id if the interface changes.
MRET_FQN = "Vehicle.MultiRisingEdgeTrigger"
MRET_SIGNAL_ID = 324
MRET_INTERFACE_ID = "NAMED_SIGNAL"

# Map DBC signal names → VSS FQNs for the 24 frame-457 signals.
# FQNs come from the DBC SignalLongName attributes (cms-fleet.dbc) and must equal
# the catalog VSS paths for IDs 300-323 (d10-investigation.md §5).
DIAG_SIGNAL_FQN: dict = {
    "AirbagSystemFault":            "Vehicle.Safety.Airbag.SystemStatus",
    "ABSFaultStatus":               "Vehicle.ADAS.ABS.FaultStatus",
    "LightingSystemFault":          "Vehicle.Body.Lights.SystemFault",
    "SteeringSystemFault":          "Vehicle.Chassis.Steering.FaultStatus",
    "MILFaultStatus":               "Vehicle.Diagnostics.MIL.Status",
    "PCMFaultStatus":               "Vehicle.Diagnostics.PCM.FaultStatus",
    "TransmissionFaultStatus":      "Vehicle.Powertrain.Transmission.FaultStatus",
    "BrakeSystemFault":             "Vehicle.Chassis.Brake.SystemFault",
    "TractionControlFaultStatus":   "Vehicle.ADAS.TractionControl.FaultStatus",
    "EvapLeakDetected":             "Vehicle.Powertrain.Emissions.EVAP.LeakDetected",
    "PCMCommStatus":                "Vehicle.Diagnostics.PCM.CommStatus",
    "ECMDataValid":                 "Vehicle.Diagnostics.ECM.DataValid",
    "ECUInternalFault":             "Vehicle.Diagnostics.ECU.InternalFault",
    "PowertrainMalfunctionStatus":  "Vehicle.Powertrain.MalfunctionStatus",
    "ChargeSystemFault":            "Vehicle.Powertrain.TractionBattery.Charging.FaultStatus",
    "WheelSpeedSensorLFFault":      "Vehicle.Chassis.Axle.Row1.Wheel.Left.WheelSpeedSensor.Fault",
    "WheelSpeedSensorRFFault":      "Vehicle.Chassis.Axle.Row1.Wheel.Right.WheelSpeedSensor.Fault",
    "WaterInFuelStatus":            "Vehicle.Powertrain.FuelSystem.WaterInFuel",
    "CamshaftSensorFault":          "Vehicle.Powertrain.Engine.CamshaftSensor.Fault",
    "TrailerBrakeDisconnected":     "Vehicle.Chassis.Trailer.Brake.FaultStatus",
    "MisfireCount":                 "Vehicle.Powertrain.Engine.MisfireCount",
    "FuelMixtureBank1":             "Vehicle.Powertrain.Engine.FuelMixtureBank1",
    "CatalystEfficiency":           "Vehicle.Powertrain.Emissions.CatalystEfficiency",
    "BrakeFluidLevel":              "Vehicle.Chassis.Brake.FluidLevel",
}

# Frame-457 signal layout from the DBC DIAG_FAULT_STATUS message.
# Columns: (signal_name, start_bit, length, factor, offset, is_signed)
DIAG_FAULT_SIGNALS_457: list = [
    # 20 × 1-bit boolean fault flags
    ("AirbagSystemFault",           0,   1,  1.0,   0.0,   False),
    ("ABSFaultStatus",              1,   1,  1.0,   0.0,   False),
    ("LightingSystemFault",         2,   1,  1.0,   0.0,   False),
    ("SteeringSystemFault",         3,   1,  1.0,   0.0,   False),
    ("MILFaultStatus",              4,   1,  1.0,   0.0,   False),
    ("PCMFaultStatus",              5,   1,  1.0,   0.0,   False),
    ("TransmissionFaultStatus",     6,   1,  1.0,   0.0,   False),
    ("BrakeSystemFault",            7,   1,  1.0,   0.0,   False),
    ("TractionControlFaultStatus",  8,   1,  1.0,   0.0,   False),
    ("EvapLeakDetected",            9,   1,  1.0,   0.0,   False),
    ("PCMCommStatus",               10,  1,  1.0,   0.0,   False),
    ("ECMDataValid",                11,  1,  1.0,   0.0,   False),
    ("ECUInternalFault",            12,  1,  1.0,   0.0,   False),
    ("PowertrainMalfunctionStatus", 13,  1,  1.0,   0.0,   False),
    ("ChargeSystemFault",           14,  1,  1.0,   0.0,   False),
    ("WheelSpeedSensorLFFault",     15,  1,  1.0,   0.0,   False),
    ("WheelSpeedSensorRFFault",     16,  1,  1.0,   0.0,   False),
    ("WaterInFuelStatus",           17,  1,  1.0,   0.0,   False),
    ("CamshaftSensorFault",         18,  1,  1.0,   0.0,   False),
    ("TrailerBrakeDisconnected",    19,  1,  1.0,   0.0,   False),
    # Multi-bit signals (d10-investigation.md §5)
    ("MisfireCount",                20,  12, 1.0,   0.0,   False),
    ("FuelMixtureBank1",            32,  12, 0.01,  0.0,   False),  # air-fuel ratio 0-40.95 (FG6.1)
    ("CatalystEfficiency",          44,  10, 0.1,   0.0,   False),
    ("BrakeFluidLevel",             54,  10, 0.1,   0.0,   False),
]

MESSAGE_ID = 457


def diag_fault_rows(catalog_ids: dict) -> list:
    """
    Return 24 (fqn, signal_id, can_params) tuples for the DIAG_FAULT_STATUS frame.

    catalog_ids: dict mapping vss_path → signal_id (from the signal catalog table).
    Raises ValueError if any of the 24 FQNs is absent from catalog_ids or maps to None (catalog rows that give the
    path different IDs, issues/2026-12-08-generator-obd-custom-trust-row-id).
    """
    missing = [
        DIAG_SIGNAL_FQN[sn]
        for sn, *_ in DIAG_FAULT_SIGNALS_457
        if catalog_ids.get(DIAG_SIGNAL_FQN[sn]) is None   # absent, or ambiguous (None from catalog_ids_from_rows)
    ]
    if missing:
        raise ValueError(
            f"Missing catalog IDs for {len(missing)} signals: {missing[:5]}"
        )

    rows = []
    for sig_name, start_bit, length, factor, offset, is_signed in DIAG_FAULT_SIGNALS_457:
        fqn = DIAG_SIGNAL_FQN[sig_name]
        rows.append((
            fqn,
            catalog_ids[fqn],
            {
                "messageId":    MESSAGE_ID,
                "startBit":     start_bit,
                "length":       length,
                "factor":       factor,
                "offset":       offset,
                "isSigned":     is_signed,
                "isBigEndian":  False,
            },
        ))
    return rows


MRET_CATALOG_ITEM = {
    # Same row as the Vehicle.MultiRisingEdgeTrigger entry in signal_catalog_seed.json.
    "signal_group": "diagnostics",
    "signal_name": "MultiRisingEdgeTrigger",
    "signal_id": MRET_SIGNAL_ID,
    "vss_path": MRET_FQN,
    "data_type": "string",
    "unit": "",
    "status": "active",
    "source": "fwe-named-signal",
    "description": (
        "Names of the conditions whose rising edge fired a MULTI_RISING_EDGE_TRIGGER campaign condition "
        "(JSON array string). Custom-decoding signal on the agent's NAMED_SIGNAL interface; not on the CAN bus."
    ),
}


def _norm(v):
    """Normalise DDB values (Decimal) for comparison."""
    try:
        from decimal import Decimal
        if isinstance(v, Decimal):
            return int(v) if v == v.to_integral_value() else float(v)
    except ImportError:  # pragma: no cover
        pass
    return v


def _can_params(item: dict):
    import zstandard
    raw = item.get("signalDecoderPayload")
    if raw is None:
        return None
    data = base64.b64decode(raw) if isinstance(raw, str) else bytes(raw)
    return json.loads(zstandard.ZstdDecompressor().decompress(data))


def _same(existing: dict, wanted: dict) -> bool:
    """True if an existing DDB item holds the same content as the wanted one (CAN payloads compared decoded)."""
    if set(existing) != set(wanted):
        return False
    for k, v in wanted.items():
        if k == "signalDecoderPayload":
            if _can_params(existing) != _can_params(wanted):
                return False
        elif _norm(existing[k]) != _norm(v):
            return False
    return True


def plan(catalog_ids: dict, decoder_rows: list) -> list:
    """Return [(table_kind, key, item)] for the 24 frame-457 rows, the MRET decoder row and the MRET catalog row.

    Raises ValueError if catalog IDs 300-323 are missing, or if another decoder row already uses one of the
    signal IDs 300-324 under a different name.
    """
    import zstandard

    pk = f"DECODER#{DECODER_NAME}#{DECODER_VERSION}"
    compressor = zstandard.ZstdCompressor()
    items = []
    for fqn, signal_id, can_params in diag_fault_rows(catalog_ids):
        payload_b64 = base64.b64encode(compressor.compress(json.dumps(can_params).encode())).decode()
        items.append(("decoder", {"pk": pk, "sk": f"SIGNAL_DECODER#{fqn}"}, {
            "pk": pk,
            "sk": f"SIGNAL_DECODER#{fqn}",
            "decoderManifestName":        DECODER_NAME,
            "decoderManifestVersion":     DECODER_VERSION,
            "fullyQualifiedName":         fqn,
            "signalId":                   signal_id,
            "interfaceId":                "1",
            "signalDecoderType":          "CAN_SIGNAL_DECODER",
            "signalDecoderPayloadType":   "COMPRESSED_ZSTD",
            "signalDecoderPayload":       payload_b64,
        }))
    if catalog_ids.get(MRET_FQN, MRET_SIGNAL_ID) != MRET_SIGNAL_ID:
        raise ValueError(f"catalog already has {MRET_FQN} as signal_id {catalog_ids[MRET_FQN]}, not {MRET_SIGNAL_ID}")
    taken = [p for p, i in catalog_ids.items() if i == MRET_SIGNAL_ID and p != MRET_FQN]
    if taken:
        raise ValueError(f"catalog signal_id {MRET_SIGNAL_ID} already belongs to {taken}")
    items.append(("decoder", {"pk": pk, "sk": f"SIGNAL_DECODER#{MRET_FQN}"}, {
        "pk": pk,
        "sk": f"SIGNAL_DECODER#{MRET_FQN}",
        "decoderManifestName":        DECODER_NAME,
        "decoderManifestVersion":     DECODER_VERSION,
        "fullyQualifiedName":         MRET_FQN,
        "signalId":                   MRET_SIGNAL_ID,
        "interfaceId":                MRET_INTERFACE_ID,
        "signalDecoderType":          "CUSTOM_DECODING_SIGNAL",
        "dataType":                   "STRING",
        "customDecodingId":           MRET_FQN,
    }))
    items.append(("catalog", {"signal_group": MRET_CATALOG_ITEM["signal_group"],
                              "signal_name": MRET_CATALOG_ITEM["signal_name"]}, dict(MRET_CATALOG_ITEM)))

    # No existing decoder row may already use one of these IDs under another name.
    wanted_ids = {it["signalId"]: it["fullyQualifiedName"] for kind, _k, it in items if kind == "decoder"}
    for row in decoder_rows:
        rid = row.get("signalId")
        if rid is None:
            continue
        rid = int(rid)
        if rid in wanted_ids and row.get("fullyQualifiedName") != wanted_ids[rid]:
            raise ValueError(f"decoder row {row.get('fullyQualifiedName')} already uses signal ID {rid}")
    return items


def seed(session, stage: str, region: str, dry_run: bool = True) -> dict:
    """Write the planned rows that are absent. Identical existing rows are left alone.

    Refuses (RuntimeError, nothing written) if any existing row differs from the planned one.
    Returns {'write': n, 'same': n, 'dry_run': dry_run}.
    """
    from generate_decoder_manifest import _decoder_rows_and_catalog_ids

    decoder_rows, catalog_ids = _decoder_rows_and_catalog_ids(session, stage, region)
    items = plan(catalog_ids, decoder_rows)

    ddb = session.resource("dynamodb", region_name=region)
    tables = {"decoder": ddb.Table(f"cms-{stage}-decoder-manifest"),
              "catalog": ddb.Table(f"cms-{stage}-signal-catalog")}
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
        raise RuntimeError(f"existing rows differ from the planned ones, nothing written: {differ}")

    for kind, key, item in to_write:
        name = item.get("sk", item.get("signal_name"))
        if dry_run:
            print(f"  [DRY RUN] would write {kind} {name}")
            continue
        first_key = next(iter(key))
        tables[kind].put_item(Item=item, ConditionExpression=f"attribute_not_exists({first_key})")
        print(f"  wrote {kind} {name}")
    return {"write": len(to_write), "same": same, "dry_run": dry_run}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--stage",   required=True, help="Deployment stage, e.g. 'staging'")
    p.add_argument("--region",  required=True, help="AWS region, e.g. 'us-west-2'")
    p.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    p.add_argument("--apply", action="store_true",
                   help="Write to DDB (default: dry run, prints what would be written)")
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
