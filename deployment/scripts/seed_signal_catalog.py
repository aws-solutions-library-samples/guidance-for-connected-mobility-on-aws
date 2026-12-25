#!/usr/bin/env python3
"""Seed the signal catalog and event catalog tables (cms-<stage>-signal-catalog, cms-<stage>-event-catalog).

What a run writes, and what it never touches (issues/2026-12-09-signal-catalog-seed-strips-live-fields/):

* Signal catalog rows from ``signal_catalog_seed.json`` (the snapshot that matches the deployed
  ``DecoderManifest.bin``): a missing row is created; an existing row gets an UpdateItem SET of only
  the snapshot keys whose live value differs. Attributes the snapshot doesn't carry are kept.
* Signal catalog rows from ``OEM1_SIGNALS`` and ``EVENT_CONTRACT_SIGNALS`` below: created when
  missing, never changed.
* Event catalog rows from ``EVENTS`` below: created when missing, never changed. Other tools refine
  these rows after the first seed (``align_event_catalog_signals.py`` sets ``json_fields`` and the
  safety thresholds, ``tag_engine_only_rules.py``, ``seed_event_model_links.py``,
  ``dedup_dtc_catalog.py``), so an existing row keeps every live value and the dry run lists where
  this seed differs ("live kept"). Change an existing event row with ``align_event_catalog_signals.py``.

Nothing is ever removed. ``--stage`` and ``--region`` are required (environment variables never fill
them). Dry run is the default and installs the process read-only guard before any AWS client exists;
``--apply`` writes, then reads every written row back. Exit 0 = ok, 2 = refused (bad flags),
3 = a read, write or read-back failed.

Usage (from the repo root)::

    # Dry run (default, no writes):
    deployment/.venv/bin/python deployment/scripts/seed_signal_catalog.py --stage staging --region us-west-2

    # Apply:
    deployment/.venv/bin/python deployment/scripts/seed_signal_catalog.py --stage staging --region us-west-2 --apply

``make data-processing`` and ``make seed-signal-catalog`` run it with ``--apply``.
"""
import argparse
import json
import os
import re
import sys
from decimal import Decimal, InvalidOperation

import boto3
from botocore.exceptions import BotoCoreError, ClientError

SNAPSHOT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'signal_catalog_seed.json')
SIGNAL_KEY = ('signal_group', 'signal_name')
EVENT_KEY = ('event_id',)
# The snapshot stores these DynamoDB Number fields as JSON strings; they are written as numbers.
_NUMBER_STRING_KEYS = frozenset({'signal_id', 'min_value', 'max_value', 'cycle_ms'})
_STAGE_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,31}$')
_REGION_RE = re.compile(r'^[a-z]{2}(-[a-z]+)+-\d$')


def table_names(stage):
    """(signal catalog, event catalog) table names for a stage."""
    return f'cms-{stage}-signal-catalog', f'cms-{stage}-event-catalog'


# ── OEM1 catalog additions (A2.2 of spec 2026-06-01-cms-oem1-transform-manifest-staging-e2e) ──
# These signals are added to the CMS BASE catalog (not OEM1-only) so future OEMs inherit them.
# WaterInFuelStatus is now defined in EVENT_CONTRACT_SIGNALS below (with json_field); excluded here.
OEM1_SIGNALS = [
    # (signal_name, group, description, unit)
    ('EngineOilTemp',                'core_telemetry', 'Engine oil temperature in Fahrenheit', 'fahrenheit'),
    ('TractionControlActive',        'safety',         'Traction control system active (0=inactive, 1=active)', None),
    ('PowerTakeOffStatus',           'powertrain',     'Power take-off (PTO) engagement status (0=disengaged, 1=engaged)', None),
    ('ImpactStatus',                 'safety',         'Impact/collision detection status (0=none, 1=detected)', None),
    ('TotalEngineTimeIdle',          'core_telemetry', 'Total engine idle time in seconds', 'seconds'),
    ('YawRate',                      'core_telemetry', 'Vehicle yaw rate in degrees per second', 'deg/s'),
    ('HarshCorneringMaxLateralAccel','driving',        'Maximum lateral acceleration during harsh cornering event in g', 'g'),
    ('HarshMaxLongitudinalAccel',    'driving',        'Maximum longitudinal acceleration during harsh acceleration/braking event in g', 'g'),
]

# ── Event Catalog ───────────────────────────────────────────────────────────
# Combustion-only rules among EVENTS: event_items() writes requires_engine True on them, as
# seed_event_catalog.py and tag_engine_only_rules.py do (tests/test_tag_engine_only_rules.py).
ENGINE_ONLY_EVENT_IDS = frozenset({
    "maintenance.low_oil_pressure",
    "maintenance.high_engine_temp",
    "maintenance.engine_overspeed",
    "maintenance.low_fuel",
    "maintenance.oil_life_low",
})

# (event_id, category, severity, description, trigger_signal, threshold_op, threshold_val, dtc)
# These rows are created on a table that lacks them and never changed afterwards (see the module
# docstring): on staging the safety thresholds and json_fields are align_event_catalog_signals.py's.
# Every row here is also a seed_event_catalog.py row, which is the source. Each threshold_op / threshold_val equals
# that seeder's (VSS 6.1 3D.4 U4a: speed km/h, 1406 ms, 55 and 196-205 kPa; 57 stays °F). Guard:
# tests/test_vss_thresholds_units.py. The rows here carry no json_fields or composite_condition.
EVENTS = [
    # Safety events
    ("safety.speeding", "safety", 2, "Vehicle exceeding speed limit", "VehicleSpeed", ">", 104.61, None),
    ("safety.harsh_braking", "safety", 1, "Harsh braking detected", "HarshBraking", "<", -3.9, None),
    ("safety.harsh_acceleration", "safety", 1, "Rapid acceleration detected", "HarshAcceleration", ">", 3.5, None),
    ("safety.harsh_cornering", "safety", 1, "Harsh cornering detected", "HarshTurn", ">", 45, None),  # deg/s (signal 120)
    ("safety.seatbelt_unfastened", "safety", 1, "Seatbelt unfastened while driving", "SeatbeltViolation", "=", 1, None),
    ("safety.phone_usage", "safety", 2, "Phone usage while driving", "PhoneUsage", "=", 1, None),
    ("safety.lane_departure", "safety", 2, "Lane departure detected", "LateralG", "=", 1, None),
    ("safety.tailgating", "safety", 2, "Following distance too close", "FollowingDistance", "<", 2000, None),
    ("safety.aeb_activation", "safety", 3, "Automatic emergency braking activated", "AEBActivation", "=", 1, None),
    ("safety.esc_activation", "safety", 2, "Electronic stability control activated", "ESCActivation", ">", 0, None),
    # Maintenance alerts
    #
    # dtc_code is None for high_engine_temp, low_battery and tire_pressure ON PURPOSE.
    # Each previously carried a code that ANOTHER catalog entry legitimately owns, which
    # made the verdict lookup non-deterministic — see
    # issues/2026-09-02-event-catalog-duplicate-dtc-codes-conflicting-verdicts/.
    # P0217 belongs to maintenance.coolant_critical_overheat (P0 "stop driving, let
    # engine cool"), C1234 to maintenance.brake_system_fault (P0 "stop driving, do not
    # operate vehicle"), and P0562 to maintenance.system_voltage_low_minor. This seed
    # creates these rows on a fresh table, so restoring a code here re-creates the
    # duplicate on every new deployment and can downgrade a P0 stop-driving verdict
    # to a routine notice. These conditions still fire on their trigger signals; they are
    # simply not UDS-injectable (simulation_lambda.py:2139) until assigned a code they own.
    # Do not re-add a code without first confirming no other entry claims it.
    ("maintenance.low_oil_pressure", "maintenance", 2, "Oil pressure below safe threshold", "OilPressure", "<", 137.89, "P0520"),
    ("maintenance.high_engine_temp", "maintenance", 3, "Engine temperature critically high", "EngineTemp", ">", 230, None),
    ("maintenance.low_battery", "maintenance", 2, "Battery voltage low", "BatteryVoltage", "<", 12, None),
    ("maintenance.engine_overspeed", "maintenance", 3, "Engine RPM exceeds safe limit", "EngineRPM", ">", 6500, "P0219"),
    ("maintenance.low_fuel", "maintenance", 1, "Fuel level critically low", "FuelLevel", "<", 5, "P0461"),
    ("maintenance.brake_wear", "maintenance", 2, "Brake pads worn below threshold", "BrakeWear", ">", 80, "P0301"),
    ("maintenance.tire_pressure", "maintenance", 2, "Tire pressure below safe level", "TirePressureFL", "<", 172.36, None),
    ("maintenance.oil_life_low", "maintenance", 1, "Oil life remaining is low", "OilLife", "<", 10, "P0524"),
    ("maintenance.filter_replacement", "maintenance", 1, "Air filter needs replacement", "FilterLife", "<", 10, "P0102"),
    ("maintenance.tire_tread_low", "maintenance", 2, "Tire tread depth below safe level", "TireTreadFL", "<", 3, "C1235"),
]


# ── Event-contract gap signals (spec 2026-06-15-cms-event-signal-contract-alignment) ─────
# 24 signals required by the per-event signal contract table (MUST-ADD from Phase 1).
# These are diagnostic/fault-status signals without DBC CAN encoding.
# They appear in the signal catalog for catalog-driven event evaluation;
# they are NOT added to the binary decoder manifest (no CAN frame to decode).
# json_field values are chosen to match the decoded telemetry field names in the contract table.
#
# 2026-07-16: `signal_id` field added (300..323). The original 7-tuple omitted it,
# and the mirror-of-truth `signal_catalog_seed.json` snapshot also omitted it for
# these 24 rows — see issues/2026-07-16-signal-catalog-missing-signal-id/. IDs
# land in the free 288-899 gap between regular telemetry (0-287) and reserved
# UDS-DTC polling signals (901-909). Order MUST match the JSON snapshot for
# operator legibility (both writers assign the same signal_id per name).
EVENT_CONTRACT_SIGNALS = [
    # (signal_name, signal_id, signal_group, description, json_field, data_type, unit, vss_path)
    # 300 and 304 are retired (spec D10, retired-ids-6.1.json): their rows are alias rows of 285 and 222.
    ("AirbagSystemStatus",         285, "safety",      "Airbag system status/warning indicator (0=OK, 1=warning)",                         "airbag_warn",                 "boolean", "bool", "Vehicle.CMS.Safety.Airbag.Warning"),
    ("ABSFaultStatus",             301, "safety",      "ABS fault status (0=no fault, 1=fault)",                                               "abs_fault",                   "boolean", None,  "Vehicle.ADAS.ABS.IsError"),
    ("LightingSystemStatus",       302, "body",        "Lighting system fault flag (0=OK, 1=fault)",                                        "lighting_system_fault",       "boolean", None,  "Vehicle.CMS.Body.Lights.SystemFault"),
    ("SteeringSystemStatus",       303, "chassis",     "Steering system fault flag (0=OK, 1=fault)",                                        "steering_fault",              "boolean", None,  "Vehicle.CMS.Chassis.Steering.FaultStatus"),
    ("MILStatus",                  222, "diagnostics", "Malfunction indicator lamp / DTC active status (0=off, 1=on)",                      "dtc_codes_active",            "boolean", "bool", "Vehicle.CMS.Diagnostics.DTCActive"),
    ("MisfireCount",               305, "powertrain",  "Engine misfire event count",                                                        "misfire_count",               "integer", None,  "Vehicle.CMS.Powertrain.Engine.MisfireCount"),
    ("FuelMixtureBank1",           306, "powertrain",  "Fuel mixture ratio bank 1 (lambda/short-term fuel trim)",                           "fuel_mixture_bank1",          "float",   None,  "Vehicle.CMS.Powertrain.Engine.FuelMixtureBank1"),
    ("PCMStatus",                  307, "diagnostics", "Powertrain control module fault active (0=OK, 1=fault)",                            "pcm_fault_active",            "boolean", None,  "Vehicle.CMS.Diagnostics.PCM.FaultStatus"),
    ("TransmissionStatus",         308, "powertrain",  "Transmission fault active flag (0=OK, 1=fault)",                                    "transmission_fault_active",   "boolean", None,  "Vehicle.CMS.Powertrain.Transmission.FaultStatus"),
    ("BrakeSystemStatus",          309, "chassis",     "Brake system fault flag (0=OK, 1=fault)",                                           "brake_system_fault",          "boolean", None,  "Vehicle.CMS.Chassis.Brake.SystemFault"),
    ("TractionControlStatus",      310, "safety",      "Traction control fault status (0=no fault, 1=fault)",                                  "traction_control_fault",      "boolean", None,  "Vehicle.ADAS.TCS.IsError"),
    ("EvapLeakDetected",           311, "emissions",   "EVAP system leak detected (0=no leak, 1=leak detected)",                            "evap_leak_detected",          "boolean", None,  "Vehicle.CMS.Powertrain.Emissions.EVAP.LeakDetected"),
    ("CatalystEfficiency",         312, "emissions",   "Catalyst efficiency percentage (below threshold = failing)",                         "catalyst_efficiency",         "float",   "%",   "Vehicle.CMS.Powertrain.Emissions.CatalystEfficiency"),
    ("PCMCommStatus",              313, "diagnostics", "PCM communication fault/lost-comm status (0=OK, 1=lost)",                           "pcm_comm_status",             "boolean", None,  "Vehicle.CMS.Diagnostics.PCM.CommStatus"),
    ("ECMDataValid",               314, "diagnostics", "ECM data valid flag (0=invalid/fault, 1=valid)",                                     "ecm_data_valid",              "boolean", None,  "Vehicle.CMS.Diagnostics.ECM.DataValid"),
    ("ECUInternalStatus",          315, "diagnostics", "ECU internal fault flag (0=OK, 1=internal fault)",                                   "ecu_internal_flag",           "boolean", None,  "Vehicle.CMS.Diagnostics.ECU.InternalFault"),
    ("PowertrainMalfunctionStatus",316, "powertrain",  "Powertrain system malfunction flag (0=OK, 1=malfunction)",                           "powertrain_malfunction",      "boolean", None,  "Vehicle.CMS.Powertrain.MalfunctionStatus"),
    ("ChargeSystemStatus",         317, "ev_charging", "Charging system fault flag (0=OK, 1=fault)",                                        "charge_system_fault",         "boolean", None,  "Vehicle.CMS.Powertrain.TractionBattery.Charging.FaultStatus"),
    ("WheelSpeedSensorLF",         318, "chassis",     "Left-front wheel speed sensor fault (0=OK, 1=fault)",                               "wheel_speed_sensor_lf_fault", "boolean", None,  "Vehicle.CMS.Chassis.Axle.Row1.Wheel.Left.WheelSpeedSensor.Fault"),
    ("WheelSpeedSensorRF",         319, "chassis",     "Right-front wheel speed sensor fault (0=OK, 1=fault)",                              "wheel_speed_sensor_rf_fault", "boolean", None,  "Vehicle.CMS.Chassis.Axle.Row1.Wheel.Right.WheelSpeedSensor.Fault"),
    ("WaterInFuelStatus",          320, "maintenance", "Water-in-fuel sensor status (0=clear, 1=water detected)",                           "water_in_fuel",               "boolean", None,  "Vehicle.CMS.Powertrain.FuelSystem.WaterInFuel"),
    ("CamshaftSensorStatus",       321, "powertrain",  "Camshaft position sensor fault (0=OK, 1=fault)",                                    "camshaft_sensor_fault",       "boolean", None,  "Vehicle.CMS.Powertrain.Engine.CamshaftSensor.Fault"),
    ("TrailerBrakeStatus",         322, "chassis",     "Trailer brake connected status (0=disconnected/fault, 1=connected OK)",            "trailer_brake_fault",         "boolean", None,  "Vehicle.CMS.Chassis.Trailer.Brake.FaultStatus"),
    ("BrakeFluidLevel",            323, "chassis",     "Brake fluid level percentage (below threshold = low)",                              "brake_fluid_level",           "float",   "%",   "Vehicle.CMS.Chassis.Brake.FluidLevel"),
]

# ── Items ────────────────────────────────────────────────────────────────────

def _ddb_value(v):
    """A JSON value as DynamoDB stores it: numbers (nested too) as Decimal, booleans kept."""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return Decimal(str(v))
    if isinstance(v, dict):
        return {k: _ddb_value(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_ddb_value(x) for x in v]
    return v


#: Snapshot fields that are DynamoDB Numbers in the table but JSON strings in signal_catalog_seed.json.
SNAPSHOT_NUMBER_FIELDS = _NUMBER_STRING_KEYS


def snapshot_item(row: dict) -> dict:
    """The DDB item written for one signal_catalog_seed.json row (vss_rename.py writes the same).

    Drops None values; SNAPSHOT_NUMBER_FIELDS strings that parse become Decimal; other values as
    ``_ddb_value`` (numbers, nested too, as Decimal; booleans kept).
    """
    item = {}
    for k, v in row.items():
        if v is None:
            continue
        if isinstance(v, str) and k in _NUMBER_STRING_KEYS:
            try:
                item[k] = Decimal(v)
            except InvalidOperation:
                item[k] = v
        else:
            item[k] = _ddb_value(v)
    return item


#: data_type values that are numbers (spec folder classify.py CMS_NUMBER).
NUMERIC_DATA_TYPES = frozenset({'float', 'FLOAT64', 'integer', 'int'})

#: FWE's example SOME/IP actuators added after the D10 overlay; numeric, no quantity, so exempt by ID like the
#: overlay's unit_exempt rows (spec 2026-12-07-vss-6-1-signal-alignment decisions.md, the 1331-1337 entry).
UNIT_EXEMPT_IDS = frozenset({'1331', '1332', '1334', '1335', '1337'})

VSS_CONFIG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'config', 'vss')


def is_json_alias_pair(id_rows) -> bool:
    """True when an ID's rows are one primary and one ``<primary name>_JsonAlias`` alias row with another
    json_field: the pre-D10 camelCase pairs (130, 156, 158, 162, 166, 170), where the processor emits the alias's
    field by its "alias row wins" rule, deterministically, since there is one alias row."""
    prim = [r for r in id_rows if not r.get('alias_of_signal_id')]
    alias = [r for r in id_rows if r.get('alias_of_signal_id')]
    return (len(prim) == 1 and len(alias) == 1
            and alias[0].get('signal_name') == f"{prim[0].get('signal_name')}_JsonAlias")


def check_seed_rows(rows, retired_ids, overlay) -> list:
    """Problems that make a signal_catalog_seed.json unfit to write (spec D10); [] when it is fit.

    - a row's ``signal_id`` is a retired ID (``retired_ids``: retired-ids-6.1.json's ``retired`` map);
    - a numeric primary row (data_type numeric, no ``alias_of_signal_id``) has no unit, unless its
      ``signal_group|signal_name`` is in ``overlay['unit_exempt']``, its ID is in ``UNIT_EXEMPT_IDS``, or it is a
      default OBD block row (``source == 'fwe-obd'``; spec D9: the block owns its units, and the block's support
      bits and bit-encoded values carry none);
    - an ``emit_json_field`` is not the ``json_field`` of one of its ID's rows, or sits on an alias row;
    - an ID whose rows carry more than one distinct ``json_field`` has no ``emit_json_field`` on its primary row
      (otherwise the processor's "alias row wins" scan picks the emitted field; review g3d2 C1, ID 305). Exempt: a
      pre-D10 JSON alias pair (``is_json_alias_pair``), whose one ``<name>_JsonAlias`` row wins by design.

    ``overlay`` is cleanup-6.1.json. Pure: reads nothing, writes nothing.
    """
    exempt = set(overlay.get('unit_exempt', []))
    retired = {str(k) for k in retired_ids}
    fields_by_id = {}
    for r in rows:
        sid = r.get('signal_id')
        if sid is not None and r.get('json_field'):
            fields_by_id.setdefault(str(sid), set()).add(r['json_field'])
    problems = []
    for r in rows:
        key = f"{r.get('signal_group')}|{r.get('signal_name')}"
        sid = None if r.get('signal_id') is None else str(r['signal_id'])
        if sid in retired:
            problems.append(f"{key}: signal_id {sid} is retired (-> {retired_ids[sid] if sid in retired_ids else '?'})")
        if (r.get('data_type') in NUMERIC_DATA_TYPES and not r.get('alias_of_signal_id') and not r.get('unit')
                and key not in exempt and sid not in UNIT_EXEMPT_IDS and r.get('source') != 'fwe-obd'):
            problems.append(f"{key}: numeric row without a unit")
        emit = r.get('emit_json_field')
        if emit is not None:
            if r.get('alias_of_signal_id'):
                problems.append(f"{key}: emit_json_field on an alias row")
            if emit not in fields_by_id.get(sid, ()):
                problems.append(f"{key}: emit_json_field {emit!r} is not a json_field of signal_id {sid}")
    emitted = {str(r['signal_id']) for r in rows if r.get('signal_id') is not None
               and not r.get('alias_of_signal_id') and r.get('emit_json_field') is not None}
    rows_by_id = {}
    for r in rows:
        if r.get('signal_id') is not None:
            rows_by_id.setdefault(str(r['signal_id']), []).append(r)
    for sid, fields in sorted(fields_by_id.items()):
        if len(fields) > 1 and sid not in emitted and not is_json_alias_pair(rows_by_id[sid]):
            problems.append(f"signal_id {sid}: rows carry json_fields {sorted(fields)} but its primary row has "
                            "no emit_json_field")
    return problems


def _load_check_inputs():
    """``(retired, overlay)`` for ``check_seed_rows``: ``retired-ids-6.1.json``'s ``retired`` map and
    ``cleanup-6.1.json``. Raises ValueError when ``retired`` is missing, not an object or empty, like
    ``services/lks_ingest/retired_ids.load``: falling back to the whole document would make the retired-ID check
    pass vacuously (security review g3d2 S3)."""
    path = os.path.join(VSS_CONFIG_DIR, 'retired-ids-6.1.json')
    with open(path) as f:
        data = json.load(f)
    raw = data.get('retired') if isinstance(data, dict) else None
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f'{path}: no non-empty "retired" object')
    retired = {str(k): str(v) for k, v in raw.items()}
    with open(os.path.join(VSS_CONFIG_DIR, 'cleanup-6.1.json')) as f:
        overlay = json.load(f)
    return retired, overlay


def snapshot_items(path=SNAPSHOT_PATH):
    """The signal catalog rows in ``signal_catalog_seed.json``, as written.

    The snapshot is a frozen copy of the known-good signal state that matches the
    ``DecoderManifest.bin`` deployed to S3 (which the FWE container reads at runtime). Signal IDs in
    it MUST match the IDs in that binary; otherwise the Flink ``FWTelemetryProcessor`` emits raw
    ``signal_<id>`` names instead of VSS names like ``Vehicle.Speed``. To regenerate it, export the
    signal-catalog table from a known-good region (clean-deploy runbook).
    """
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"Signal catalog snapshot missing: {path}\n"
            "This file is required. Re-export it from a working region's "
            "cms-<stage>-signal-catalog DDB table and commit to the repo."
        )
    with open(path) as f:
        rows = json.load(f)
    if not rows:
        raise ValueError(f"Snapshot {path} is empty")
    problems = check_seed_rows(rows, *_load_check_inputs())
    if problems:
        raise ValueError(f"Snapshot {path} fails the D10 catalog check ({len(problems)}): "
                         + "; ".join(problems[:10]))
    return [snapshot_item(row) for row in rows]


def oem1_items():
    """Signal catalog rows for ``OEM1_SIGNALS`` (create-only)."""
    items = []
    for signal_name, group, description, unit in OEM1_SIGNALS:
        item = {
            'signal_name': signal_name,
            'signal_group': group,
            'description': description,
            'source': 'oem1-catalog-gap-analysis-a2.2',
        }
        if unit:
            item['unit'] = unit
        items.append(item)
    return items


#: Contract rows that are alias rows of their own signal_id in the seed (spec D10: 300 and 304 merged into 285 and
#: 222, whose primaries are other rows). seed_contract_signals writes them with ``alias_of_signal_id`` (a string, as
#: ``snapshot_item`` writes the seed's), so a fallback write never adds a second primary row (review g3d2 S1).
CONTRACT_ALIAS_ROWS = frozenset({'AirbagSystemStatus', 'MILStatus'})


def contract_signal_item(signal_name, signal_id, group, description, json_field, data_type, unit, vss_path) -> dict:
    """The DDB item seed_contract_signals writes for one EVENT_CONTRACT_SIGNALS tuple."""
    item = {
        'signal_name': signal_name,
        'signal_id': Decimal(str(signal_id)),
        'signal_group': group,
        'description': description,
        'json_field': json_field,
        'data_type': data_type,
        'source': 'event-contract-gap',
        'status': 'active',
        'vss_path': vss_path,
    }
    if unit:
        item['unit'] = unit
    if signal_name in CONTRACT_ALIAS_ROWS:
        item['alias_of_signal_id'] = str(signal_id)
    return item


def contract_items():
    """Signal catalog rows for ``EVENT_CONTRACT_SIGNALS`` (create-only; the snapshot carries them too)."""
    return [contract_signal_item(*row) for row in EVENT_CONTRACT_SIGNALS]


def event_items():
    """Event catalog rows for ``EVENTS`` (create-only).

    Rows in ``ENGINE_ONLY_EVENT_IDS`` carry ``requires_engine: True``, which keeps the Flink
    evaluator's electric-car scope on a fresh table (issues/2026-11-11-flink-engine-rules-on-electric-cars/).
    """
    items = []
    for eid, cat, sev, desc, sig, op, val, dtc in EVENTS:
        item = {
            'event_id': eid,
            'category': cat,
            'severity': Decimal(str(sev)),
            'description': desc,
            'trigger_signal': sig,
            'threshold_operator': op,
            'threshold_value': Decimal(str(val)),
        }
        if dtc:
            item['dtc_code'] = dtc
        if eid in ENGINE_ONLY_EVENT_IDS:
            item['requires_engine'] = True
        items.append(item)
    return items


def signal_plan():
    """[(item, update_existing)] for the signal catalog: the snapshot (kept in step), then the
    create-only lists for any key the snapshot lacks. Each composite key appears once."""
    plan, seen = [], set()
    for items, update_existing in ((snapshot_items(), True), (oem1_items(), False), (contract_items(), False)):
        for item in items:
            key = tuple(item[k] for k in SIGNAL_KEY)
            if key in seen:
                continue
            seen.add(key)
            plan.append((item, update_existing))
    return plan


def event_plan():
    """[(item, update_existing)] for the event catalog: create-only."""
    return [(item, False) for item in event_items()]


# ── Reads and writes ─────────────────────────────────────────────────────────

class _ReadError(RuntimeError):
    """A scan or get_item failure, so the caller can label it 'read failed'."""


def _key_of(item, key_names):
    return tuple(item[k] for k in key_names)


def _read_all(table, key_names):
    """Every live row, keyed by its primary key (consistent scan, all pages)."""
    rows, kwargs = {}, {'ConsistentRead': True}
    try:
        while True:
            resp = table.scan(**kwargs)
            for item in resp.get('Items', []):
                rows[_key_of(item, key_names)] = item
            if 'LastEvaluatedKey' not in resp:
                return rows
            kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
    except (ClientError, BotoCoreError) as exc:
        raise _ReadError(exc) from exc


def _get(table, item, key_names):
    try:
        resp = table.get_item(Key={k: item[k] for k in key_names}, ConsistentRead=True)
    except (ClientError, BotoCoreError) as exc:
        raise _ReadError(exc) from exc
    return resp.get('Item')


def _decide(item, live, key_names, update_existing):
    """(action, keys): 'create', 'unchanged', 'update' (SET these keys) or 'differs' (live kept)."""
    if live is None:
        return 'create', []
    drifted = [k for k in item if k not in key_names and live.get(k) != item[k]]
    if not drifted:
        return 'unchanged', []
    return ('update' if update_existing else 'differs'), drifted


def _create(table, item, key_names):
    """Put a missing row; refused (ConditionalCheckFailedException) if the row exists by now."""
    table.put_item(
        Item=item,
        ConditionExpression='attribute_not_exists(#pk)',
        ExpressionAttributeNames={'#pk': key_names[0]},
    )


def _update(table, item, key_names, keys):
    """SET only ``keys`` on an existing row; every name goes through a placeholder (reserved words)."""
    names = {'#pk': key_names[0]}
    names.update({f'#k{i}': k for i, k in enumerate(keys)})
    table.update_item(
        Key={k: item[k] for k in key_names},
        UpdateExpression='SET ' + ', '.join(f'#k{i} = :s{i}' for i in range(len(keys))),
        ConditionExpression='attribute_exists(#pk)',
        ExpressionAttributeNames=names,
        ExpressionAttributeValues={f':s{i}': item[k] for i, k in enumerate(keys)},
    )


def _is_conditional_failure(exc):
    return isinstance(exc, ClientError) and exc.response.get('Error', {}).get('Code') == 'ConditionalCheckFailedException'


def _show(item, key_names):
    return '/'.join(str(item[k]) for k in key_names)


def seed_table(table, table_name, plan, key_names, dry_run):
    """Bring one table in line with ``plan``. Returns (exit code, {action: [row ids]})."""
    mode = 'dry-run' if dry_run else 'apply'
    print(f"→ {table_name} ({mode}): {len(plan)} seed rows")
    try:
        live_rows = _read_all(table, key_names)
    except _ReadError as exc:
        print(f"  FAILED {table_name}: read failed: {exc}", file=sys.stderr)
        return 3, {}
    outcome = {'create': [], 'update': [], 'differs': [], 'unchanged': []}
    written, errors = [], []
    for item, update_existing in plan:
        row = _show(item, key_names)
        live = live_rows.get(_key_of(item, key_names))
        action, keys = _decide(item, live, key_names, update_existing)
        try:
            if action == 'create' and not dry_run:
                try:
                    _create(table, item, key_names)
                except ClientError as exc:
                    if not _is_conditional_failure(exc):
                        raise
                    # Created by someone else since the scan: decide again on the row as it is now.
                    live = _get(table, item, key_names)
                    if live is None:
                        raise RuntimeError('create refused (row exists) but a re-read found none')
                    action, keys = _decide(item, live, key_names, update_existing)
            if action == 'update' and not dry_run:
                _update(table, item, key_names, keys)
        except _ReadError as exc:
            errors.append(f"{row}: read failed: {exc}")
            print(f"  FAILED {row}: read failed: {exc}", file=sys.stderr)
            continue
        except (ClientError, BotoCoreError, RuntimeError) as exc:
            errors.append(f"{row}: write failed: {exc}")
            print(f"  FAILED {row}: write failed: {exc}", file=sys.stderr)
            continue
        outcome[action].append(row)
        live_only = sorted(k for k in (live or {}) if k not in item)
        kept = f"  (keeping live-only: {', '.join(live_only)})" if live_only else ''
        if action == 'create':
            written.append((item, None))
            print(f"  create {row}")
        elif action == 'update':
            written.append((item, live))
            print(f"  update {row} keys={keys}{kept}")
            for k in keys:
                print(f"    {k}: {repr(live.get(k))[:80]} -> {repr(item[k])[:80]}")
        elif action == 'differs':
            print(f"  differs {row} keys={keys} (live kept){kept}")
            for k in keys:
                print(f"    {k}: live {repr(live.get(k))[:80]}, seed {repr(item[k])[:80]}")
        elif live_only:
            print(f"  unchanged {row}{kept}")

    if not dry_run:
        # Every written row: the seed's keys equal the seed, and every other attribute is as it was.
        for item, before in written:
            row = _show(item, key_names)
            try:
                after = _get(table, item, key_names)
            except _ReadError as exc:
                errors.append(f"{row}: read-back failed: {exc}")
                continue
            if after is None:
                errors.append(f"{row}: read-back failed: row missing after write")
                continue
            for k, want in item.items():
                if after.get(k) != want:
                    errors.append(f"{row}.{k}: read-back expected {want!r}, got {after.get(k)!r}")
            for k, was in (before or {}).items():
                if k not in item and after.get(k) != was:
                    errors.append(f"{row}.{k}: live-only field changed: {was!r} -> {after.get(k)!r}")

    counts = ', '.join(f"{len(v)} {k}" for k, v in outcome.items())
    if dry_run:
        print(f"  DRY RUN {table_name}: {counts}; to write: {len(outcome['create']) + len(outcome['update'])}; no writes performed")
    else:
        print(f"  {table_name}: {counts}")
    for e in errors:
        print(f"FAILED: {e}", file=sys.stderr)
    return (3 if errors else 0), outcome


def seed(stage, region, profile=None, dry_run=True, _resource=None):
    """Seed both catalog tables. ``_resource`` is for tests (a boto3 DynamoDB resource, e.g. moto's)."""
    signal_table, event_table = table_names(stage)
    if _resource is None:
        _resource = boto3.Session(profile_name=profile, region_name=region).resource('dynamodb')
    print(f"→ Stage {stage}, region {region}, profile {profile or '(default)'}, {'dry run' if dry_run else 'apply'}")
    rc_signals, _ = seed_table(_resource.Table(signal_table), signal_table, signal_plan(), SIGNAL_KEY, dry_run)
    rc_events, _ = seed_table(_resource.Table(event_table), event_table, event_plan(), EVENT_KEY, dry_run)
    return max(rc_signals, rc_events)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Seed the CMS signal and event catalogs (dry run by default).')
    parser.add_argument('--stage', help='Deployment stage, e.g. staging (required)')
    parser.add_argument('--region', help='AWS region, e.g. us-west-2 (required)')
    parser.add_argument('--profile', default=os.environ.get('AWS_PROFILE'),
                        help='AWS profile (default: AWS_PROFILE env var or none)')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='Show what would change; write nothing (the default)')
    mode.add_argument('--apply', action='store_true', help='Write to DynamoDB')
    args = parser.parse_args(argv)

    # Checked before any boto3 session, client or resource exists.
    missing = [flag for flag, value in (('--stage', args.stage), ('--region', args.region)) if not value]
    if missing:
        print(f"error: --stage and --region are required (missing: {' '.join(missing)})", file=sys.stderr)
        return 2
    if not _STAGE_RE.match(args.stage):
        print(f"error: --stage {args.stage!r} is not a stage name (lowercase letters, digits, '-')", file=sys.stderr)
        return 2
    if not _REGION_RE.match(args.region):
        print(f"error: --region {args.region!r} is not an AWS region name", file=sys.stderr)
        return 2

    dry_run = not args.apply
    if dry_run:
        # Imported here so importing this module (tests load it by file path) needs no sibling module.
        import readonly_guard  # noqa: PLC0415
        readonly_guard.install_process_guard()
    return seed(args.stage, args.region, profile=args.profile, dry_run=dry_run)


if __name__ == '__main__':
    sys.exit(main())
