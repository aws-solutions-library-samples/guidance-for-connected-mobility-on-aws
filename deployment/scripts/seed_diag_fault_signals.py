#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Seed the 22 decoded frame-457 DIAG_FAULT_STATUS CAN signals (IDs 301-323 less 304; 300 and 304 merged, D10) and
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

# spec T2.4 / D4: placeholder pk / decoderManifestName for plan()'s rows (DECODER#plan#1). seed() replaces both with
# each Meridian model's DECODER#<ref>#1 (it iterates fwe_model_manifests.yaml) and candidate_rows() strips them, so
# nothing is ever written under it.
_PLAN_PARTITION = "plan"
DECODER_VERSION = "1"

# --- Vehicle.MultiRisingEdgeTrigger (ID 324) ---
# decisions.md 2026-12-02: NAMED_SIGNAL supersedes the D10 addendum's UDS_DTC placeholder.
# FWE v1.3.5 looks up the name under the named-signal interface (spec 2e F9).
# 2a window owns the producer and may update the custom_decoding_id if the interface changes.
MRET_FQN = "Vehicle.MultiRisingEdgeTrigger"
MRET_SIGNAL_ID = 324
MRET_INTERFACE_ID = "NAMED_SIGNAL"

# Frame-457 signals that get no decoder row (spec 2026-12-07-vss-6-1-signal-alignment D10, T3.9): 300 merged into 285
# (decoded from SafetyAirbagWarning, frame 447) and 304 into 222 (DiagnosticsDTCActive, frame 424). They stay in the DBC
# and on the simulator's bus; seed_decoder_and_campaign._NOT_DECODED lists them too.
DIAG_NOT_DECODED: frozenset = frozenset({"AirbagSystemFault", "MILFaultStatus"})

# Map DBC signal names → VSS FQNs for the 22 decoded frame-457 signals.
# FQNs equal the catalog VSS paths for IDs 301-323 less 304 (d10-investigation.md §5).
DIAG_SIGNAL_FQN: dict = {
    "ABSFaultStatus":               "Vehicle.ADAS.ABS.IsError",
    "LightingSystemFault":          "Vehicle.CMS.Body.Lights.SystemFault",
    "SteeringSystemFault":          "Vehicle.CMS.Chassis.Steering.FaultStatus",
    "PCMFaultStatus":               "Vehicle.CMS.Diagnostics.PCM.FaultStatus",
    "TransmissionFaultStatus":      "Vehicle.CMS.Powertrain.Transmission.FaultStatus",
    "BrakeSystemFault":             "Vehicle.CMS.Chassis.Brake.SystemFault",
    "TractionControlFaultStatus":   "Vehicle.ADAS.TCS.IsError",
    "EvapLeakDetected":             "Vehicle.CMS.Powertrain.Emissions.EVAP.LeakDetected",
    "PCMCommStatus":                "Vehicle.CMS.Diagnostics.PCM.CommStatus",
    "ECMDataValid":                 "Vehicle.CMS.Diagnostics.ECM.DataValid",
    "ECUInternalFault":             "Vehicle.CMS.Diagnostics.ECU.InternalFault",
    "PowertrainMalfunctionStatus":  "Vehicle.CMS.Powertrain.MalfunctionStatus",
    "ChargeSystemFault":            "Vehicle.CMS.Powertrain.TractionBattery.Charging.FaultStatus",
    "WheelSpeedSensorLFFault":      "Vehicle.CMS.Chassis.Axle.Row1.Wheel.Left.WheelSpeedSensor.Fault",
    "WheelSpeedSensorRFFault":      "Vehicle.CMS.Chassis.Axle.Row1.Wheel.Right.WheelSpeedSensor.Fault",
    "WaterInFuelStatus":            "Vehicle.CMS.Powertrain.FuelSystem.WaterInFuel",
    "CamshaftSensorFault":          "Vehicle.CMS.Powertrain.Engine.CamshaftSensor.Fault",
    "TrailerBrakeDisconnected":     "Vehicle.CMS.Chassis.Trailer.Brake.FaultStatus",
    "MisfireCount":                 "Vehicle.CMS.Powertrain.Engine.MisfireCount",
    "FuelMixtureBank1":             "Vehicle.CMS.Powertrain.Engine.FuelMixtureBank1",
    "CatalystEfficiency":           "Vehicle.CMS.Powertrain.Emissions.CatalystEfficiency",
    "BrakeFluidLevel":              "Vehicle.CMS.Chassis.Brake.FluidLevel",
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
    Return 22 (fqn, signal_id, can_params) tuples for the DIAG_FAULT_STATUS frame (DIAG_NOT_DECODED left out).

    catalog_ids: dict mapping vss_path → signal_id (from the signal catalog table).
    Raises ValueError if any of the 22 FQNs is absent from catalog_ids or maps to None (catalog rows that give the
    path different IDs, issues/2026-12-08-generator-obd-custom-trust-row-id).
    """
    missing = [
        DIAG_SIGNAL_FQN[sn]
        for sn, *_ in DIAG_FAULT_SIGNALS_457
        if sn not in DIAG_NOT_DECODED
        and catalog_ids.get(DIAG_SIGNAL_FQN[sn]) is None   # absent, or ambiguous (None from catalog_ids_from_rows)
    ]
    if missing:
        raise ValueError(
            f"Missing catalog IDs for {len(missing)} signals: {missing[:5]}"
        )

    rows = []
    for sig_name, start_bit, length, factor, offset, is_signed in DIAG_FAULT_SIGNALS_457:
        if sig_name in DIAG_NOT_DECODED:
            continue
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
    """Return [(table_kind, key, item)] for the 22 frame-457 rows, the MRET decoder row and the MRET catalog row.

    Raises ValueError if catalog IDs 301-323 (less 304) are missing, or if another decoder row already uses one of
    those signal IDs or 324 under a different name.
    """
    import zstandard

    pk = f"DECODER#{_PLAN_PARTITION}#{DECODER_VERSION}"
    compressor = zstandard.ZstdCompressor()
    items = []
    for fqn, signal_id, can_params in diag_fault_rows(catalog_ids):
        payload_b64 = base64.b64encode(compressor.compress(json.dumps(can_params).encode())).decode()
        items.append(("decoder", {"pk": pk, "sk": f"SIGNAL_DECODER#{fqn}"}, {
            "pk": pk,
            "sk": f"SIGNAL_DECODER#{fqn}",
            "decoderManifestName":        _PLAN_PARTITION,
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
        "decoderManifestName":        _PLAN_PARTITION,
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

    Writes catalog rows once per run (not per model). For each Meridian model in
    fwe_model_manifests.yaml, computes the signal_set subset and writes the per-model
    DECODER#<ref>#1 partition rows.

    Refuses (RuntimeError, nothing written) if any existing row differs from the planned one.
    Returns {'write': n, 'same': n, 'dry_run': dry_run, 'models': [...]}.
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

    config = fmmc.load_config()

    ddb = session.resource("dynamodb", region_name=region)
    tables = {
        "decoder": ddb.Table(f"cms-{stage}-decoder-manifest"),
        "catalog": ddb.Table(f"cms-{stage}-signal-catalog"),
    }

    # Load catalog once: full items for signal_set, plus IDs dict for plan().
    catalog = dr.scan_catalog(tables["catalog"])
    catalog_ids_map = dr.catalog_ids(catalog)

    # Existing decoder rows of every configured model partition (retire spec D4): plan()'s conflict check reads all of
    # them, and they head signal_set()'s candidates. The retired baseline partition is never read.
    existing_decoder_rows = dr.model_partition_rows(session, stage, region, config)

    # Build plan once under the _PLAN_PARTITION placeholder pk (replaced per model below).
    items = plan(catalog_ids_map, existing_decoder_rows)

    # Catalog items are per-run (not per model).
    catalog_plan_items = [(kind, key, item) for kind, key, item in items if kind == "catalog"]

    # Plan's decoder items indexed by sk (what this seeder writes, in canonical form).
    plan_items_by_sk = {
        item["sk"]: {k: v for k, v in item.items() if k not in ("pk", "decoderManifestName")}
        for kind, _, item in items if kind == "decoder"
    }

    # signal_set()'s candidates: the model partitions' rows (first wins by sk), then this run's plan rows, then the DBC rows built
    # from code, each only where the set lacks its sk. signal_set() checks keepSignals/dropSignals IDs against the set
    # and decides each row on its own, so extra rows can't change which plan rows a model keeps. On a fresh deploy the
    # model partitions are empty and only the code-built DBC rows supply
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

    for kind, key, item in catalog_plan_items:
        existing = tables[kind].get_item(Key=key).get("Item")
        if existing is None:
            to_write.append((None, kind, key, item))
        elif _same(existing, item):
            n_same += 1
        else:
            differ.append((None, item.get("signal_name", str(key))))

    models_config = config.get("models", {})
    for model_name, model_spec in models_config.items():
        decoder_manifest_ref = model_spec["decoderManifestRef"]
        target_pk = f"DECODER#{decoder_manifest_ref}#{DECODER_VERSION}"

        # signal_set filters the full candidate set; we then match by SIGNAL_DECODER sk
        # to find which plan rows belong to this model.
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

    if differ:
        raise RuntimeError(
            f"existing rows differ from the planned ones, nothing written: {differ}"
        )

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

    return {
        "write": len(to_write),
        "same": n_same,
        "dry_run": dry_run,
        "models": list(models_config.keys()),
    }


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
