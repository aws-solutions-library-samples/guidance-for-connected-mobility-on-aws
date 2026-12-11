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
EVENTS = [
    # Safety events
    ("safety.speeding", "safety", 2, "Vehicle exceeding speed limit", "VehicleSpeed", ">", 65, None),
    ("safety.harsh_braking", "safety", 1, "Harsh braking detected", "HarshBraking", ">", 0.3, None),
    ("safety.harsh_acceleration", "safety", 1, "Rapid acceleration detected", "HarshAcceleration", ">", 0.3, None),
    ("safety.harsh_cornering", "safety", 1, "Harsh cornering detected", "HarshTurn", ">", 40, None),
    ("safety.seatbelt_unfastened", "safety", 1, "Seatbelt unfastened while driving", "SeatbeltViolation", "=", 1, None),
    ("safety.phone_usage", "safety", 2, "Phone usage while driving", "PhoneUsage", "=", 1, None),
    ("safety.lane_departure", "safety", 2, "Lane departure detected", "LateralG", ">", 0.5, None),
    ("safety.tailgating", "safety", 2, "Following distance too close", "FollowingDistance", "<", 2.0, None),
    ("safety.aeb_activation", "safety", 3, "Automatic emergency braking activated", "AEBActivation", "=", 1, None),
    ("safety.esc_activation", "safety", 2, "Electronic stability control activated", "ESCActivation", "=", 1, None),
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
    ("maintenance.low_oil_pressure", "maintenance", 2, "Oil pressure below safe threshold", "OilPressure", "<", 15, "P0520"),
    ("maintenance.high_engine_temp", "maintenance", 3, "Engine temperature critically high", "EngineTemp", ">", 230, None),
    ("maintenance.low_battery", "maintenance", 2, "Battery voltage low", "BatteryVoltage", "<", 11.5, None),
    ("maintenance.engine_overspeed", "maintenance", 3, "Engine RPM exceeds safe limit", "EngineRPM", ">", 6000, "P0219"),
    ("maintenance.low_fuel", "maintenance", 1, "Fuel level critically low", "FuelLevel", "<", 5, "P0461"),
    ("maintenance.brake_wear", "maintenance", 2, "Brake pads worn below threshold", "BrakeWear", "<", 20, "P0301"),
    ("maintenance.tire_pressure", "maintenance", 2, "Tire pressure below safe level", "TirePressureFL", "<", 25, None),
    ("maintenance.oil_life_low", "maintenance", 1, "Oil life remaining is low", "OilLife", "<", 10, "P0524"),
    ("maintenance.filter_replacement", "maintenance", 1, "Air filter needs replacement", "FilterLife", "<", 15, "P0102"),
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
    ("AirbagSystemStatus",         300, "safety",      "Airbag system status/warning indicator (0=OK, 1=warning)",                         "airbag_warn",                 "boolean", None,  "Vehicle.Safety.Airbag.SystemStatus"),
    ("ABSFaultStatus",             301, "safety",      "ABS fault status (0=no fault, 1=fault)",                                               "abs_fault",                   "boolean", None,  "Vehicle.ADAS.ABS.FaultStatus"),
    ("LightingSystemStatus",       302, "body",        "Lighting system fault flag (0=OK, 1=fault)",                                        "lighting_system_fault",       "boolean", None,  "Vehicle.Body.Lights.SystemFault"),
    ("SteeringSystemStatus",       303, "chassis",     "Steering system fault flag (0=OK, 1=fault)",                                        "steering_fault",              "boolean", None,  "Vehicle.Chassis.Steering.FaultStatus"),
    ("MILStatus",                  304, "diagnostics", "Malfunction indicator lamp / DTC active status (0=off, 1=on)",                      "dtc_codes_active",            "boolean", None,  "Vehicle.Diagnostics.MIL.Status"),
    ("MisfireCount",               305, "powertrain",  "Engine misfire event count",                                                        "misfire_count",               "integer", None,  "Vehicle.Powertrain.Engine.MisfireCount"),
    ("FuelMixtureBank1",           306, "powertrain",  "Fuel mixture ratio bank 1 (lambda/short-term fuel trim)",                           "fuel_mixture_bank1",          "float",   None,  "Vehicle.Powertrain.Engine.FuelMixtureBank1"),
    ("PCMStatus",                  307, "diagnostics", "Powertrain control module fault active (0=OK, 1=fault)",                            "pcm_fault_active",            "boolean", None,  "Vehicle.Diagnostics.PCM.FaultStatus"),
    ("TransmissionStatus",         308, "powertrain",  "Transmission fault active flag (0=OK, 1=fault)",                                    "transmission_fault_active",   "boolean", None,  "Vehicle.Powertrain.Transmission.FaultStatus"),
    ("BrakeSystemStatus",          309, "chassis",     "Brake system fault flag (0=OK, 1=fault)",                                           "brake_system_fault",          "boolean", None,  "Vehicle.Chassis.Brake.SystemFault"),
    ("TractionControlStatus",      310, "safety",      "Traction control fault status (0=no fault, 1=fault)",                                  "traction_control_fault",      "boolean", None,  "Vehicle.ADAS.TractionControl.FaultStatus"),
    ("EvapLeakDetected",           311, "emissions",   "EVAP system leak detected (0=no leak, 1=leak detected)",                            "evap_leak_detected",          "boolean", None,  "Vehicle.Powertrain.Emissions.EVAP.LeakDetected"),
    ("CatalystEfficiency",         312, "emissions",   "Catalyst efficiency percentage (below threshold = failing)",                         "catalyst_efficiency",         "float",   "%",   "Vehicle.Powertrain.Emissions.CatalystEfficiency"),
    ("PCMCommStatus",              313, "diagnostics", "PCM communication fault/lost-comm status (0=OK, 1=lost)",                           "pcm_comm_status",             "boolean", None,  "Vehicle.Diagnostics.PCM.CommStatus"),
    ("ECMDataValid",               314, "diagnostics", "ECM data valid flag (0=invalid/fault, 1=valid)",                                     "ecm_data_valid",              "boolean", None,  "Vehicle.Diagnostics.ECM.DataValid"),
    ("ECUInternalStatus",          315, "diagnostics", "ECU internal fault flag (0=OK, 1=internal fault)",                                   "ecu_internal_flag",           "boolean", None,  "Vehicle.Diagnostics.ECU.InternalFault"),
    ("PowertrainMalfunctionStatus",316, "powertrain",  "Powertrain system malfunction flag (0=OK, 1=malfunction)",                           "powertrain_malfunction",      "boolean", None,  "Vehicle.Powertrain.MalfunctionStatus"),
    ("ChargeSystemStatus",         317, "ev_charging", "Charging system fault flag (0=OK, 1=fault)",                                        "charge_system_fault",         "boolean", None,  "Vehicle.Powertrain.TractionBattery.Charging.FaultStatus"),
    ("WheelSpeedSensorLF",         318, "chassis",     "Left-front wheel speed sensor fault (0=OK, 1=fault)",                               "wheel_speed_sensor_lf_fault", "boolean", None,  "Vehicle.Chassis.Axle.Row1.Wheel.Left.WheelSpeedSensor.Fault"),
    ("WheelSpeedSensorRF",         319, "chassis",     "Right-front wheel speed sensor fault (0=OK, 1=fault)",                              "wheel_speed_sensor_rf_fault", "boolean", None,  "Vehicle.Chassis.Axle.Row1.Wheel.Right.WheelSpeedSensor.Fault"),
    ("WaterInFuelStatus",          320, "maintenance", "Water-in-fuel sensor status (0=clear, 1=water detected)",                           "water_in_fuel",               "boolean", None,  "Vehicle.Powertrain.FuelSystem.WaterInFuel"),
    ("CamshaftSensorStatus",       321, "powertrain",  "Camshaft position sensor fault (0=OK, 1=fault)",                                    "camshaft_sensor_fault",       "boolean", None,  "Vehicle.Powertrain.Engine.CamshaftSensor.Fault"),
    ("TrailerBrakeStatus",         322, "chassis",     "Trailer brake connected status (0=disconnected/fault, 1=connected OK)",            "trailer_brake_fault",         "boolean", None,  "Vehicle.Chassis.Trailer.Brake.FaultStatus"),
    ("BrakeFluidLevel",            323, "chassis",     "Brake fluid level percentage (below threshold = low)",                              "brake_fluid_level",           "float",   "%",   "Vehicle.Chassis.Brake.FluidLevel"),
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
    items = []
    for row in rows:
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
        items.append(item)
    return items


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


def contract_items():
    """Signal catalog rows for ``EVENT_CONTRACT_SIGNALS`` (create-only; the snapshot carries them too)."""
    items = []
    for signal_name, signal_id, group, description, json_field, data_type, unit, vss_path in EVENT_CONTRACT_SIGNALS:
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
        items.append(item)
    return items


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
