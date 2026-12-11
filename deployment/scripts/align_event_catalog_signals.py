#!/usr/bin/env python3
"""Idempotent, dry-run-DEFAULT updater for cms-staging-event-catalog.

Aligns json_fields / threshold_operator / threshold_value for every
non-canonical safety.* and maintenance.* event per the contract table
at docs/event-signal-contract.md.

Usage (dry-run by default — no writes):
    python3 deployment/scripts/align_event_catalog_signals.py
    python3 deployment/scripts/align_event_catalog_signals.py --category safety
    python3 deployment/scripts/align_event_catalog_signals.py --apply

Environment / args:
    --table   TABLE_NAME   (or env EVENT_CATALOG_TABLE; default cms-staging-event-catalog)
    --region  REGION       (or env AWS_REGION; default us-west-2)
    --stage   STAGE        (unused for table selection if --table is explicit; guards vs prod)
    --category safety|maintenance|all
    --event    EVENT_ID    only this event (repeatable). The live table has drifted from
                           DESIRED on many rows; scope an --apply to the rows you mean.
    --apply                write (default: dry-run)
    --profile PROFILE      AWS credentials profile
"""
import argparse
import copy
import json
import os
import sys
import time
from decimal import Decimal
from pathlib import Path

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

# ---------------------------------------------------------------------------
# Contract table: desired state per event_id
# Keys:
#   "simple"    → top-level json_fields list
#   "composite" → list of {"idx": N, "json_fields": [...]} patches (index into
#                 composite_condition.conditions[])
#   "op"        → threshold_operator (None = leave as-is)
#   "val"       → threshold_value as Decimal (None = leave as-is)
#   "set"       → {attr: value} written unconditionally (threshold_operator,
#                 threshold_value, condition_type). "op"/"val" only fill a missing
#                 value, so a row whose threshold is in the wrong unit needs "set".
# DO NOT list canonical events here.
# ---------------------------------------------------------------------------

# Driver-behaviour rows (issue 2026-10-20-safety-rules-without-json-fields). Each names
# one field that BOTH telemetry paths carry, in the unit both carry it, with a threshold
# in that unit: the FWE record (FWTelemetryProcessor) and the MQTT-direct frame
# (realtime_telemetry_simulator). Read from live staging telemetry 2026-10-20:
#   deceleration  m/s², NEGATIVE (FWE harsh_brk is the same negative number; MQTT
#                 harsh_brk is its magnitude, so harsh_brk means different things)
#   acceleration  m/s², positive (harsh_acc equals it on both paths)
#   harsh_turn    lateral acceleration, same on both paths
# The old aliases (harsh_acc/harsh_brk and the performance* g signals, clamped at
# 1.02) fired on ordinary braking; aebIsActive / stabControlActive are "feature
# enabled" flags that are 1 on every frame. Thresholds follow the simulator's own
# forced-event comments (hard braking > 3.9 m/s², harsh accel > 3.5, cornering > 4.4).
DESIRED: dict[str, dict] = {
    # ── SAFETY ──────────────────────────────────────────────────────────────
    "safety.harsh_acceleration": {
        "simple": ["acceleration"],
        "set": {"threshold_operator": ">", "threshold_value": Decimal("3.5"),
                "condition_type": "simple"},
    },
    "safety.harsh_braking": {
        "simple": ["deceleration"],
        "set": {"threshold_operator": "<", "threshold_value": Decimal("-3.9"),
                "condition_type": "simple"},
    },
    "safety.harsh_cornering": {
        "simple": ["harsh_turn"],
        "set": {"threshold_operator": ">", "threshold_value": Decimal("4.4"),
                "condition_type": "simple"},
    },
    # tailgating composite: conditions[0] following-distance field fix
    # FWE decoded field = followingDistance (camelCase); MQTT has following_distance + FollowingDistance
    "safety.tailgating": {
        "composite": [
            {"idx": 0, "json_fields": ["followingDistance", "following_distance", "FollowingDistance"]},
        ],
    },
    # phone_usage: simple, not composite. The live row has no composite_condition, and
    # the driver's composite injection would also drive `speed` to 5.75 (its second
    # condition's target), slowing the car for the length of the scenario.
    "safety.phone_usage": {
        "simple": ["phone_use", "driverPhoneUsage"],
        "set": {"threshold_operator": "=", "threshold_value": Decimal("1"),
                "condition_type": "simple"},
    },
    # seatbelt_unfastened composite: catalog uses seatbelt_violation/SeatbeltViolation → fix to seatbelt
    "safety.seatbelt_unfastened": {
        "composite": [
            {"idx": 0, "json_fields": ["seatbelt", "seatbelt_violation", "SeatbeltViolation", "seatbeltStatus", "driverSeatbelt", "driverFastened"]},
        ],
    },
    # speeding: `speed` as both paths report it (the simulator tops out at 65).
    "safety.speeding": {
        "simple": ["speed"],
        "set": {"threshold_operator": ">", "threshold_value": Decimal("65"),
                "condition_type": "simple"},
    },
    # lane_departure: the lane-departure warning flag (FWE lane_departure_warn, MQTT
    # laneDepartureWarning). Lateral g measured cornering, not lane position.
    "safety.lane_departure": {
        "simple": ["lane_departure_warn", "laneDepartureWarning"],
        "set": {"threshold_operator": "=", "threshold_value": Decimal("1"),
                "condition_type": "simple"},
    },
    # unsafe_lane_change composite: lateral_g/LateralG → lateralG; turn_signal → turn_signal + turn_signal_active
    "safety.unsafe_lane_change": {
        "composite": [
            {"idx": 0, "json_fields": ["lateralG", "lateral_g", "LateralG", "lateralAcceleration"]},
            {"idx": 1, "json_fields": ["turn_signal", "turn_signal_active", "lightsTurnSignal"]},
        ],
    },
    # drowsy_driving composite: lateral_g/LateralG → lateralG union
    "safety.drowsy_driving": {
        "composite": [
            {"idx": 0, "json_fields": ["lateralG", "lateral_g", "LateralG", "lateralAcceleration"]},
        ],
    },
    # collision_detected: a forward-collision WARNING is not a collision. This row
    # carries dtc_code U3000_CRASH (AVX P0, the 911 directive), so fcw_warning /
    # fcwWarning (1 on many ordinary frames) must never raise it. Its existing fields
    # only; nothing produces them today.
    "safety.collision_detected": {
        "simple": ["forward_collision_warning", "ForwardCollisionWarning"],
    },
    # aeb_activation: aeb_act only. aebIsActive / aebIsEngaged on the MQTT frame mean
    # the feature is ON (1 on every frame), not that it braked.
    "safety.aeb_activation": {
        "simple": ["aeb_act"],
        "set": {"threshold_operator": "=", "threshold_value": Decimal("1"),
                "condition_type": "simple"},
    },
    # esc_activation: deliberately NOT in DESIRED, so no --apply (scoped or not) can write
    # it (review 2026-10-26 of cdecae1c5; issue 2026-10-20-safety-rules-without-json-fields).
    # stabControlActive / chassisStabilityControlActive are 1 on every frame, and the
    # simulator raises esc_act at random (0.3% of frames) regardless of safety rate, so any
    # field this row could read fires on healthy drives. Add it back only with a field the
    # simulator sets from the safety rate. The healthy-frame test checks every DESIRED safety
    # row against healthy frames and against copies carrying each of the simulator's random
    # flags (abs_act, esc_act, airbag_warn); airbag_warning is the one deliberate exception.
    # airbag_warning: Class A null + MUST-ADD signal → use decoded airbag_warn field
    "safety.airbag_warning": {
        "simple": ["airbag_warn", "safetyAirbag", "driverAirbagWarning"],
        "op": "=",
        "val": Decimal("1"),
    },
    # antilock_brake_fault: no ABS-fault signal is produced. Its dedicated field only:
    # abs_act / absActive mean ABS is ENGAGED (a normal hard stop, 0.5% of frames), which
    # wrote an "ABS fault" safety event on healthy drives (issue
    # 2026-10-16-event-catalog-ordinary-field-faults).
    "safety.antilock_brake_fault": {
        "simple": ["abs_fault"],
        "op": "=",
        "val": Decimal("1"),
    },
    # lighting_system_failure: LightingSystemStatus has no producer. Its dedicated field
    # only: frontLightsOn / headlights mean the lights are ON, which wrote a "lighting
    # system failure" on every running frame (same issue).
    "safety.lighting_system_failure": {
        "simple": ["lighting_system_fault"],
        "op": "=",
        "val": Decimal("1"),
    },
    # service_steering: SteeringSystemStatus has no producer. Its dedicated field only:
    # stability_control is the stability-control SETTING (1 on every frame), so mapping it
    # raised C0460 on every live frame (issue 2026-10-16-event-catalog-ordinary-field-faults).
    "safety.service_steering": {
        "simple": ["steering_fault"],
        "op": "=",
        "val": Decimal("1"),
    },

    # ── MAINTENANCE ─────────────────────────────────────────────────────────
    # high_engine_temp: Class A null → engineTemp. Both fields carry °F (engineTemp is signal
    # 57, DBC EngineTemp "degF"; eng_temp is simulator only), so the threshold is 230 °F
    # (= 110 °C). Until 2026-12-09 "val" said 110, the °C number; "val" only fills a missing
    # threshold. powertrainEngineCoolantTemp was dropped the same day: it is the FWE form of
    # coolant_temp, which EVs send (seed_event_catalog.py's row comment). If a field changes
    # unit (VSS 6.1 spec keeps 57 in °F), restate the threshold in that unit.
    # issues/2026-12-09-high-engine-temp-rule-units/
    "maintenance.high_engine_temp": {
        "simple": ["engineTemp", "eng_temp"],
        "op": ">",
        "val": Decimal("230"),
    },
    # low_oil_pressure: Class A null → oilPressure
    "maintenance.low_oil_pressure": {
        "simple": ["oilPressure", "oil_press"],
        "op": "<",
        "val": Decimal("20"),
    },
    # tire_pressure: all four wheels on every ingestion path (same key sets as
    # seed_vsa_demo_events.py maintenance.flat_tire): tire_pressure_* simulator/MQTT,
    # tiresXXPressure FWE (D8 campaign), tire_* OEM1. Until 2026-12-09 this listed
    # tire_pressure_fl, tire_pressure_fr and tpmsFlPress: front wheels only, and nothing
    # an FWE car sends. tpmsFlPress was dropped: only the simulator emits it, next to
    # tire_pressure_fl (unrounded vs rounded to 0.1), and no catalog or manifest names it;
    # can_encoder.py maps it to the CAN TirePressure signal, which FWE decodes as
    # tire_pressure_fl, so the rule still sees that wheel.
    # tests/test_tire_pressure_p2_rule_offline.py (issue 2026-12-09-flat-tire-follow-ons).
    "maintenance.tire_pressure": {
        "simple": [
            "tire_pressure_fl", "tire_pressure_fr", "tire_pressure_rl", "tire_pressure_rr",
            "tiresFLPressure", "tiresFRPressure", "tiresRLPressure", "tiresRRPressure",
            "tire_fl", "tire_fr", "tire_rl", "tire_rr",
        ],
        "op": "<",
        "val": Decimal("28"),
    },
    # low_battery: Class A null → batteryVoltage (12V)
    "maintenance.low_battery": {
        "simple": ["batteryVoltage", "volt"],
        "op": "<",
        "val": Decimal("12"),
    },
    # oil_life_low: Class A null → oil_life
    "maintenance.oil_life_low": {
        "simple": ["oil_life"],
        "op": "<",
        "val": Decimal("10"),
    },
    # filter_replacement: Class A null → filter_life
    "maintenance.filter_replacement": {
        "simple": ["filter_life"],
        "op": "<",
        "val": Decimal("10"),
    },
    # check_engine_light: Class A null + MUST-ADD → dtc_codes_active
    "maintenance.check_engine_light": {
        "simple": ["dtc_codes_active", "diagDTCActive", "diagnosticsDTCActive"],
        "op": ">",
        "val": Decimal("0"),
    },
    # brake_wear: Class A null → brake_wear
    "maintenance.brake_wear": {
        "simple": ["brake_wear"],
        "op": ">",
        "val": Decimal("80"),
    },
    # tire_tread_low: Class A null → tire_tread_fl
    "maintenance.tire_tread_low": {
        "simple": ["tire_tread_fl", "ltTireTread", "rtTireTread"],
        "op": "<",
        "val": Decimal("3"),
    },
    # low_brake_fluid: has ["brake_fluid_level"] but signal MUST-ADD; keep field + add alias
    "maintenance.low_brake_fluid": {
        "simple": ["brake_fluid_level", "brakeHydPress"],
        "op": "<",
        "val": Decimal("20"),
    },
    # coolant_critical_overheat: ✅ ["coolant_temp"] correct
    "maintenance.coolant_critical_overheat": {
        "simple": ["coolant_temp"],
    },
    # thermal_runaway: has both variants; normalize to just coolant_temp
    "maintenance.thermal_runaway": {
        "simple": ["coolant_temp"],
    },
    # low_fuel: Class A null → fuelLevel
    "maintenance.low_fuel": {
        "simple": ["fuelLevel", "fuel_level"],
        "op": "<",
        "val": Decimal("5"),
    },
    # engine_overspeed: Class A null → engineRPM
    "maintenance.engine_overspeed": {
        "simple": ["engineRPM"],
        "op": ">",
        "val": Decimal("6500"),
    },
    # engine_misfire_severe: has ["misfire_count"] MUST-ADD; keep existing field name
    "maintenance.engine_misfire_severe": {
        "simple": ["misfire_count"],
    },
    # lean_fuel_mixture: has ["fuel_mixture_bank1"] MUST-ADD; keep
    "maintenance.lean_fuel_mixture": {
        "simple": ["fuel_mixture_bank1"],
    },
    # pcm_processor_fault: has ["pcm_fault_active"] MUST-ADD; keep
    "maintenance.pcm_processor_fault": {
        "simple": ["pcm_fault_active"],
    },
    # transmission_failure: has ["transmission_fault_active"] MUST-ADD; keep
    "maintenance.transmission_failure": {
        "simple": ["transmission_fault_active", "transDriveMode"],
    },
    # brake_system_fault: has ["brake_system_fault","brake_fault_active"] MUST-ADD; keep
    "maintenance.brake_system_fault": {
        "simple": ["brake_system_fault", "brake_fault_active", "brakeAirPress"],
    },
    # traction_control_fault: signal 310's own key (issue 2026-12-05-fwe-shared-fault-json-fields); never
    # traction_control, which is 1 (enabled) on every frame.
    "maintenance.traction_control_fault": {
        "simple": ["traction_control_fault"],
    },
    # system_voltage_low_minor: ✅ ["batteryVoltage"] correct
    "maintenance.system_voltage_low_minor": {
        "simple": ["batteryVoltage", "volt"],
    },
    # ev_battery_thermal_event: has ["battery_temp_max"] → fix to ev_battery_temp_max + MQTT alias
    "maintenance.ev_battery_thermal_event": {
        "simple": ["ev_battery_temp_max", "battTempMax", "battery_temp_max"],
    },
    # small_evap_leak: has ["evap_leak_detected"] MUST-ADD; keep
    "maintenance.small_evap_leak": {
        "simple": ["evap_leak_detected"],
    },
    # turbo_underboost: has ["turbo_boost","TurboBoost"]; FWE=turbo_boost, MQTT=turboBoost
    "maintenance.turbo_underboost": {
        "simple": ["turbo_boost", "turboBoost"],
        "op": "<",
        "val": Decimal("5"),
    },
    # catalyst_efficiency_low: has ["catalyst_efficiency"] MUST-ADD; keep
    "maintenance.catalyst_efficiency_low": {
        "simple": ["catalyst_efficiency", "catalyst_temp"],
    },
    # lost_comm_pcm: has ["pcm_comm_status"] MUST-ADD; keep
    "maintenance.lost_comm_pcm": {
        "simple": ["pcm_comm_status"],
    },
    # invalid_data_from_ecm: has ["ecm_data_valid"] MUST-ADD; keep
    "maintenance.invalid_data_from_ecm": {
        "simple": ["ecm_data_valid"],
    },
    # ecu_internal_flag: has ["ecu_internal_flag"] MUST-ADD; keep
    "maintenance.ecu_internal_flag": {
        "simple": ["ecu_internal_flag"],
    },
    # powertrain_malfunction: PowertrainMalfunctionStatus has no producer. Its dedicated
    # field only: esc_act is stability control ACTIVE (0.3% of frames), which raised P0607
    # on healthy drives (issue 2026-10-16-event-catalog-ordinary-field-faults).
    "maintenance.powertrain_malfunction": {
        "simple": ["powertrain_malfunction"],
        "op": "=",
        "val": Decimal("1"),
    },
    # charge_system_fault: ChargeSystemStatus has no producer. Its dedicated field only:
    # isCharging/chargeRate describe a vehicle that is charging, so every charge stop
    # raised P0620 (same issue). A fault is the field set to 1, as the seeded row has it.
    "maintenance.charge_system_fault": {
        "simple": ["charge_system_fault"],
        "op": "=",
        "val": Decimal("1"),
    },
    # wheel_speed_sensor_lf: has ["wheel_speed_sensor_lf_fault"] MUST-ADD; keep
    "maintenance.wheel_speed_sensor_lf": {
        "simple": ["wheel_speed_sensor_lf_fault"],
    },
    # wheel_speed_sensor_rf: has ["wheel_speed_sensor_rf_fault"] MUST-ADD; keep
    "maintenance.wheel_speed_sensor_rf": {
        "simple": ["wheel_speed_sensor_rf_fault"],
    },
    # water_in_fuel: Class A null + MUST-ADD (incomplete signal entry)
    "maintenance.water_in_fuel": {
        "simple": ["water_in_fuel"],
        "op": "=",
        "val": Decimal("1"),
    },
    # def_level_low: Class A null; diesel-only signal — set field, note sim limitation
    "maintenance.def_level_low": {
        "simple": ["def_level"],
        "op": "<",
        "val": Decimal("10"),
    },
    # washer_fluid_low: Class A null → washer_fluid_level (FWE) + washerFluid (MQTT)
    "maintenance.washer_fluid_low": {
        "simple": ["washer_fluid_level", "washerFluid"],
        "op": "<",
        "val": Decimal("10"),
    },
    # camshaft_sensor_fault: has ["camshaft_sensor_fault"] MUST-ADD; keep
    "maintenance.camshaft_sensor_fault": {
        "simple": ["camshaft_sensor_fault"],
    },
    # trailer_brake_disconnected: Class A null + MUST-ADD
    "maintenance.trailer_brake_disconnected": {
        "simple": ["trailer_brake_fault"],
        "op": "=",
        "val": Decimal("0"),
    },
}


# ---------------------------------------------------------------------------
# DDB helpers
# ---------------------------------------------------------------------------

_deser = TypeDeserializer()
_ser = TypeSerializer()


def _from_ddb(item: dict) -> dict:
    return {k: _deser.deserialize(v) for k, v in item.items()}


def _scan_all(ddb_client, table_name: str) -> list[dict]:
    items: list[dict] = []
    kwargs: dict = {"TableName": table_name}
    while True:
        resp = ddb_client.scan(**kwargs)
        items.extend(_from_ddb(raw) for raw in resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return items


# ---------------------------------------------------------------------------
# Desired-state computation
# ---------------------------------------------------------------------------

def _compute_desired(item: dict, spec: dict) -> dict:
    """Return a NEW item dict with desired values applied; preserves all other attrs."""
    desired = copy.deepcopy(item)
    cond_type = item.get("condition_type", "")

    if "simple" in spec:
        desired["json_fields"] = spec["simple"]

    if "composite" in spec and cond_type == "composite":
        cc = copy.deepcopy(item.get("composite_condition", {}))
        conditions = cc.get("conditions", [])
        for patch in spec["composite"]:
            idx = patch["idx"]
            if idx < len(conditions):
                conditions[idx] = dict(conditions[idx])
                conditions[idx]["json_fields"] = patch["json_fields"]
        cc["conditions"] = conditions
        desired["composite_condition"] = cc

    if spec.get("op") is not None and item.get("threshold_operator") is None:
        desired["threshold_operator"] = spec["op"]

    if spec.get("val") is not None and item.get("threshold_value") is None:
        desired["threshold_value"] = spec["val"]

    for attr, value in (spec.get("set") or {}).items():
        desired[attr] = value

    return desired


def _diff(old: dict, new: dict) -> dict:
    """Return dict of {field: (old_val, new_val)} for changed fields only."""
    changes: dict = {}
    for key in ("json_fields", "composite_condition", "threshold_operator", "threshold_value",
                "condition_type"):
        if _norm(old.get(key)) != _norm(new.get(key)):
            changes[key] = (old.get(key), new.get(key))
    return changes


def _norm(value):
    """Compare thresholds by number: the live table stores some as strings ("0.3")."""
    if isinstance(value, (str, Decimal, int, float)) and not isinstance(value, bool):
        try:
            return Decimal(str(value))
        except Exception:  # noqa: BLE001 - not a number: compare as is
            return value
    return value


# ---------------------------------------------------------------------------
# Backup + write
# ---------------------------------------------------------------------------

def _save_backup(items: list[dict], backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    epoch = int(time.time())
    path = backup_dir / f"event-catalog-pre-align-{epoch}.json"
    with path.open("w") as f:
        json.dump(items, f, indent=2, default=str)
    return path


def _put_item(ddb_client, table_name: str, item: dict) -> None:
    wire = {k: _ser.serialize(v) for k, v in item.items()}
    ddb_client.put_item(TableName=table_name, Item=wire)


# ---------------------------------------------------------------------------
# Main run
# ---------------------------------------------------------------------------

def run(
    table: str,
    region: str,
    profile: str | None,
    category: str,
    dry_run: bool,
    backup_dir: Path,
    events: "list[str] | None" = None,
) -> int:
    """Diff (and with dry_run False, write) the catalog rows DESIRED covers.

    ``events``: when non-empty, only these event ids are in scope (each must be a DESIRED
    key); an id with no row in the table is reported and the run returns 1.
    """
    only = set(events or ())
    unknown = sorted(only - set(DESIRED))
    if unknown:
        print(f"[ERROR] --event not in DESIRED: {', '.join(unknown)}", file=sys.stderr)
        return 2
    session = boto3.Session(profile_name=profile, region_name=region)
    ddb = session.client("dynamodb")

    print(f"Table : {table}")
    print(f"Region: {region}")
    print(f"Mode  : {'DRY-RUN (no writes)' if dry_run else 'APPLY'}")
    print(f"Cat   : {category}")
    if only:
        print(f"Events: {', '.join(sorted(only))}")
    print()

    items = _scan_all(ddb, table)

    # Filter to non-canonical events in the requested category
    def _in_scope(item: dict) -> bool:
        if item.get("condition_type") == "canonical":
            return False
        cat = item.get("category", "")
        if category != "all" and cat != category:
            return False
        if only and item.get("event_id", "") not in only:
            return False
        return item.get("event_id", "") in DESIRED

    scoped = [i for i in items if _in_scope(i)]
    missing = sorted(only - {i.get("event_id", "") for i in scoped})
    if missing:
        print(f"[!] not in the table (or not in --category): {', '.join(missing)}")

    changes: list[tuple[dict, dict, dict]] = []  # (old, new, diff)
    for item in scoped:
        event_id = item["event_id"]
        spec = DESIRED[event_id]
        new_item = _compute_desired(item, spec)
        d = _diff(item, new_item)
        if d:
            changes.append((item, new_item, d))

    # Stats
    safety_changes = sum(1 for old, _, _ in changes if old["event_id"].startswith("safety."))
    maint_changes = sum(1 for old, _, _ in changes if old["event_id"].startswith("maintenance."))

    if not changes:
        print("✅ No changes needed — catalog already matches desired state.")
        print(f"   scanned={len(items)}  in-scope={len(scoped)}  changed=0")
        return 1 if missing else 0

    # Print per-event diff
    for old, _, d in changes:
        event_id = old["event_id"]
        print(f"  [{event_id}]")
        for field, (ov, nv) in d.items():
            print(f"    {field}:")
            print(f"      old: {ov}")
            print(f"      new: {nv}")

    print()
    print(f"Summary: safety={safety_changes}  maintenance={maint_changes}  total={len(changes)}")

    if dry_run:
        print("\n[DRY-RUN] No writes performed.")
        return 1 if missing else 0

    # --- APPLY ---
    touched = [old for old, _, _ in changes]
    backup_path = _save_backup(touched, backup_dir)
    print(f"\nBackup saved: {backup_path}")

    errors = 0
    for old, new, _ in changes:
        try:
            _put_item(ddb, table, new)
            print(f"  ✓ {old['event_id']}")
        except ClientError as exc:
            print(f"  ✗ {old['event_id']}: {exc}", file=sys.stderr)
            errors += 1

    print(f"\n[DONE] written={len(changes) - errors}  errors={errors}")
    return 1 if (errors or missing) else 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Align event-catalog json_fields/operator/threshold per signal-contract doc.",
    )
    parser.add_argument(
        "--table",
        default=os.environ.get("EVENT_CATALOG_TABLE", "cms-staging-event-catalog"),
        metavar="TABLE",
        help="DynamoDB table name (default: cms-staging-event-catalog)",
    )
    parser.add_argument(
        "--region",
        default=os.environ.get("AWS_REGION", "us-west-2"),
        metavar="REGION",
    )
    parser.add_argument("--profile", default=None, metavar="PROFILE")
    parser.add_argument(
        "--stage",
        default="staging",
        choices=["staging"],
        help="Only 'staging' accepted — use --table for explicit overrides",
    )
    parser.add_argument(
        "--category",
        default="all",
        choices=["all", "safety", "maintenance"],
    )
    parser.add_argument(
        "--event",
        dest="events",
        action="append",
        default=[],
        metavar="EVENT_ID",
        help="only this event id (repeatable); a DESIRED key",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    mode.add_argument("--apply", dest="dry_run", action="store_false")

    args = parser.parse_args()

    # Hard guard: refuse to touch a prod table
    if "prod" in args.table.lower():
        print(f"[ERROR] Refusing to run against prod table: {args.table}", file=sys.stderr)
        sys.exit(2)

    backup_dir = Path(__file__).parent / "backups"
    sys.exit(run(
        table=args.table,
        region=args.region,
        profile=args.profile,
        category=args.category,
        dry_run=args.dry_run,
        backup_dir=backup_dir,
        events=args.events,
    ))


if __name__ == "__main__":
    main()
