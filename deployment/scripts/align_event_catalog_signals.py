#!/usr/bin/env python3
"""Idempotent, dry-run-DEFAULT updater for cms-staging-event-catalog.

Aligns json_fields / threshold_operator / threshold_value for every
non-canonical safety.* and maintenance.* event per the contract table
at docs/event-signal-contract.md.

Usage (dry-run by default — no writes):
    python3 deployment/scripts/align_event_catalog_signals.py
    python3 deployment/scripts/align_event_catalog_signals.py --category safety
    python3 deployment/scripts/align_event_catalog_signals.py --apply
    python3 deployment/scripts/align_event_catalog_signals.py --check-units vss   # read-only units preflight

    python3 deployment/scripts/align_event_catalog_signals.py --undo BACKUP --expect-sha256 HEX [--apply]

Environment / args:
    --table   TABLE_NAME   (or env EVENT_CATALOG_TABLE; default cms-<stage>-event-catalog)
    --region  REGION       (or env AWS_REGION; default us-west-2)
    --stage   STAGE        ^[a-z0-9][a-z0-9-]{0,31}$ (default staging). With --table it must name the same table
                           (cms-<stage>-event-catalog); without, it is inferred from a table of that shape.
    --confirm-prod ACCOUNT 12-digit account id; required for --apply (align or undo) on prod (stage prod or prd, or a
                           table containing "prod" or "prd"), compared with sts get-caller-identity. Read-only modes need none.
    --undo PATH            restore a v2 backup (--apply writes; default prints the plan). Needs --expect-sha256 (the
                           hash --apply printed) and the backup's table and region. Only the attributes the align
                           changed are written back, and only while each still holds its aligned value; a row whose
                           changed attribute was edited since is skipped (exit 1). Other attributes are not touched.
    --category safety|maintenance|all
    --event    EVENT_ID    only this event (repeatable). The live table has drifted from
                           DESIRED on many rows; scope an --apply to the rows you mean.
    --apply                write (default: dry-run)
    --check-units old|vss  read-only (scan only, any other client call raises): exit 0 iff every threshold VSS 6.1
                           D11 converts is in that state (old = pre-switch units, vss = converted); otherwise exit 1
                           listing "event_id field found expected". A missing row or an edited value fails, except
                           maintenance.flat_tire's row, which only seed_vsa_demo_events.py seeds: absent, it is n/a.
                           Old accepts each released pre-switch value (tire_pressure: 25, or v0.5.x's 28). Run it
                           before deploying the converting readers (old while no threshold writer has run, vss after).
    --profile PROFILE      AWS credentials profile
"""
import argparse
import copy
import hashlib
import json
import os
import re
import sys
import time
from decimal import Decimal
from pathlib import Path

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import BotoCoreError, ClientError

from _lib.event_gate_holds import GATE_HELD_CLOSED

# ---------------------------------------------------------------------------
# Contract table: desired state per event_id
# Keys:
#   "simple"    → top-level json_fields list
#   "composite" → list of {"idx": N, "json_fields": [...], "value": Decimal (optional),
#                 "operator": str (optional)} patches (index into composite_condition.conditions[];
#                 "value" and "operator", when given, are written unconditionally, like "set"); the row's top-level json_fields
#                 is then set to the union of every condition's fields (review g3d3a W1)
#   "op"        → threshold_operator (None = leave as-is)
#   "val"       → threshold_value as Decimal (None = leave as-is)
#   "set"       → {attr: value} written unconditionally (threshold_operator,
#                 threshold_value, condition_type). "op"/"val" only fill a missing
#                 value, so a row whose threshold is in the wrong unit needs "set".
#   "old_threshold" / a patch's "old" / "old_operator" → the value before VSS 6.1 D11 (3D.4) converted it. Read only
#                 by --check-units (never written); the converted value is the entry's own "set" / "value" /
#                 "operator". tests/test_align_event_catalog_check_units.py pins both against the seeds.
#   "old_release_thresholds" → other pre-switch values a released tag shipped for the same threshold (old units),
#                 also read as OLD by --check-units and by the other writers' guard (old_unit_rules_in).
#   "optional_row" → True: the row is seeded only by seed_vsa_demo_events.py (not by `make deploy-all`), so a table
#                 without it has nothing to convert: --check-units reports it n/a instead of failing.
# DO NOT list canonical events here.
# ---------------------------------------------------------------------------

# Driver-behaviour rows (issue 2026-10-20-safety-rules-without-json-fields). Each names
# one field that BOTH telemetry paths carry, in the unit both carry it, with a threshold
# in that unit: the FWE record (FWTelemetryProcessor) and the MQTT-direct frame
# (realtime_telemetry_simulator). Read from live staging telemetry 2026-10-20:
#   deceleration  m/s², NEGATIVE (FWE harsh_brk is the same negative number; MQTT
#                 harsh_brk is its magnitude, so harsh_brk means different things)
#   acceleration  m/s², positive (harsh_acc equals it on both paths)
#   harsh_turn    yaw rate in deg/s (signal 120), same on both paths (lateral acceleration until 2026-12-15)
# The old aliases (harsh_acc/harsh_brk and the performance* g signals, clamped at
# 1.02) fired on ordinary braking; aebIsActive / stabControlActive are "feature
# enabled" flags that are 1 on every frame. Thresholds follow the simulator's own
# forced-event comments (hard braking > 3.9 m/s², harsh accel > 3.5); cornering is a yaw rate, > 45 deg/s.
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
    # harsh_turn is signal 120 HarshTurn, a yaw rate in deg/s (issue 2026-12-15-harsh-cornering-threshold-unit): the
    # 4.4 was the simulator's old m/s^2 number on a deg/s signal. 45 deg/s = the 4.4 m/s^2 harsh line at 12.5 mph
    # (a = v * omega); an ordinary junction turn is ~25 deg/s, a lane change 2-5. Written ("set"), so a live row
    # left at 4.4 is moved. Guard: tests/test_harsh_cornering_threshold_unit.py.
    "safety.harsh_cornering": {
        "simple": ["harsh_turn"],
        "set": {"threshold_operator": ">", "threshold_value": Decimal("45"),
                "condition_type": "simple"},
    },
    # tailgating composite: conditions[0] reads 1406's field, the time gap in ms since VSS 6.1 D11 (< 2000 ms, the
    # two-second rule; seconds before 3D.4); conditions[1] speed in km/h (> 30 mph). The values are written, not
    # filled: a live row still in s / mph would never fire. VSS 6.1 T3.11: followingDistance is metres (112) on both
    # paths, so it can't carry the two-second rule. Guard: tests/test_vss_thresholds_units.py.
    "safety.tailgating": {
        "composite": [
            {"idx": 0, "json_fields": ["following_distance"], "value": Decimal("2000"), "old": Decimal("2")},
            {"idx": 1, "json_fields": ["speed"], "value": Decimal("48.29"), "old": Decimal("30")},
        ],
        "set": {"threshold_operator": "<", "threshold_value": Decimal("2000")},
        "old_threshold": Decimal("2"),
    },
    # phone_usage: simple, not composite. The live row has no composite_condition, and
    # the driver's composite injection would also drive `speed` to 5.75 (its second
    # condition's target), slowing the car for the length of the scenario.
    "safety.phone_usage": {
        "simple": ["phone_use"],
        "set": {"threshold_operator": "=", "threshold_value": Decimal("1"),
                "condition_type": "simple"},
    },
    # seatbelt_unfastened composite: violation polarity only (1 = unbelted). Never `seatbelt`, seatbeltStatus or
    # driverFastened: they are 1 when FASTENED on MQTT, so the row would fire on every belted car above 5 mph
    # (issue 2026-12-11-seatbelt-violation-polarity).
    "safety.seatbelt_unfastened": {
        "composite": [
            {"idx": 0, "json_fields": ["seatbelt_violation", "SeatbeltViolation"]},
            {"idx": 1, "json_fields": ["speed"], "value": Decimal("8.05"), "old": Decimal("5")},  # km/h (66, D11): 5 mph
        ],
        # Staging's row was written by seed_signal_catalog.py as a bare simple row (no condition_type, json_fields or
        # composite_condition), which the composite patch above skips and the create-only seeder never replaces. "set"
        # writes the seed row's rule whole (p474 item 2 review cycle 1 W3); a test pins it equal to the seed row.
        "set": {
            "condition_type": "composite",
            "json_fields": ["seatbelt_violation", "SeatbeltViolation", "speed"],
            "composite_condition": {
                "conditions": [
                    {"json_fields": ["seatbelt_violation", "SeatbeltViolation"], "signal": "seatbelt_violation",
                     "value": Decimal("1"), "operator": "="},
                    {"json_fields": ["speed"], "signal": "speed", "value": Decimal("8.05"), "operator": ">"},
                ],
                "logic": "AND",
            },
        },
    },
    # speeding: `speed` as both paths report it, km/h since VSS 6.1 D11 (65 mph; the simulator tops out at 65 mph).
    "safety.speeding": {
        "simple": ["speed"],
        "set": {"threshold_operator": ">", "threshold_value": Decimal("104.61"),
                "condition_type": "simple"},
        "old_threshold": Decimal("65"),
    },
    # lane_departure: the lane-departure warning flag (FWE lane_departure_warn, MQTT
    # laneDepartureWarning). Lateral g measured cornering, not lane position.
    "safety.lane_departure": {
        "simple": ["lane_departure_warn", "laneDepartureWarning"],
        "set": {"threshold_operator": "=", "threshold_value": Decimal("1"),
                "condition_type": "simple"},
    },
    # unsafe_lane_change composite: conditions[0] reads lateralG only (signal 127's emitted field, m/s^2; the seed
    # states > 3 m/s^2). lateral_g / LateralG had no producer; lateralAcceleration is the MQTT lateral
    # acceleration (m/s^2, no rule reads it), not 127. turn_signal → turn_signal + turn_signal_active (spec 2026-12-07-vss-6-1-signal-alignment T3.11)
    # lateralG is signed, so conditions[0] is `abs>` (|lateralG| > 3), which SafetyProcessor.evalOp reads (3D.4 U4c);
    # an older JAR evaluates it as false, so the row is inert until the processor deploys.
    "safety.unsafe_lane_change": {
        "composite": [
            {"idx": 0, "json_fields": ["lateralG"], "operator": "abs>", "old_operator": ">"},
            {"idx": 1, "json_fields": ["turn_signal", "turn_signal_active", "lightsTurnSignal"]},
            {"idx": 2, "json_fields": ["speed"], "value": Decimal("64.38"), "old": Decimal("40")},  # km/h: 40 mph
        ],
    },
    # drowsy_driving composite: conditions[0] reads lateralG only (127, m/s^2; the seed states > 1 m/s^2), as above
    "safety.drowsy_driving": {
        "composite": [
            {"idx": 0, "json_fields": ["lateralG"]},
            {"idx": 1, "json_fields": ["speed"], "value": Decimal("96.57"), "old": Decimal("60")},  # km/h: 60 mph
        ],
    },
    # collision_detected: a forward-collision WARNING is not a collision. This row
    # carries dtc_code U3000_CRASH (AVX P0, the 911 directive), so fcw_warning /
    # fcwWarning (1 on many ordinary frames) must never raise it. Held closed
    # (GATE_HELD_CLOSED): the aligner removes its json_fields, so no field arms it.
    "safety.collision_detected": {},
    # aeb_activation: aeb_act only. aebIsActive / aebIsEngaged on the MQTT frame mean
    # the feature is ON (1 on every frame), not that it braked.
    "safety.aeb_activation": {
        "simple": ["aeb_act"],
        "set": {"threshold_operator": "=", "threshold_value": Decimal("1"),
                "condition_type": "simple"},
    },
    # esc_activation: deliberately NOT in DESIRED, so no --apply (scoped or not) can write
    # it (review 2026-10-26 of cdecae1c5; issue 2026-10-20-safety-rules-without-json-fields).
    # stabControlActive and FWE's ID 4 (emitted as esc_act since VSS 6.1 D10) are 1 on every
    # frame, and the simulator raises esc_act at random (0.3% of frames) regardless of safety rate, so any
    # field this row could read fires on healthy drives. Add it back only with a field the
    # simulator sets from the safety rate. The healthy-frame test checks every DESIRED safety
    # row against healthy frames and against copies carrying each of the simulator's random
    # flags (abs_act, esc_act, airbag_warn); airbag_warning is the one deliberate exception.
    # airbag_warning: Class A null + MUST-ADD signal → use decoded airbag_warn field
    "safety.airbag_warning": {
        "simple": ["airbag_warn", "safetyAirbag"],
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
    # high_engine_temp: Class A null → engineTemp. Engine temperature only. Don't list
    # coolant_temp: the MQTT simulator and the meridian-ev manifest send it, EVs included, so
    # an engine-off ICE frame (engineTemp 70, coolant_temp ~200) would raise this P1
    # (seed_event_catalog.py says the same; review g3d2c cycle 1 W1). FWE sends engineTemp
    # (ID 57) from the cms-fleet.dbc 100 ms campaigns; the D8 live tier collects coolant
    # (ID 257) but not ID 57, so on that tier an FWE car gives this rule no reading.
    # tests/test_align_event_catalog_signals.py TestHighEngineTempFields.
    # Threshold in °F, 57's unit (not converted by VSS 6.1 D11): 230 °F. It was "val" 110, which only
    # fills a missing value; 110 was meant as °C (= 230 °F) and as °F fires on every running engine
    # (190-210 °F), so it is written ("set"), as seed_event_catalog.py and seed_signal_catalog.py have it.
    "maintenance.high_engine_temp": {
        "simple": ["engineTemp", "eng_temp"],
        "set": {"threshold_operator": ">", "threshold_value": Decimal("230")},
    },
    # low_oil_pressure: Class A null → oilPressure. kPa since VSS 6.1 D11 (20 PSI); written ("set"), not
    # filled: a live row left at 20 would read 20 kPa and never fire. Guard: tests/test_vss_thresholds_units.py.
    "maintenance.low_oil_pressure": {
        "simple": ["oilPressure", "oil_press"],
        "set": {"threshold_operator": "<", "threshold_value": Decimal("137.89")},
        "old_threshold": Decimal("20"),
    },
    # tire_pressure: all four wheels on every ingestion path (same key sets as
    # seed_vsa_demo_events.py maintenance.flat_tire): tire_pressure_* simulator/MQTT and
    # FWE (the D8 campaign's IDs 196-205 emit tire_pressure_*; spec 2026-12-07-vss-6-1 D10
    # retired tiresXXPressure), tire_* OEM1. Until 2026-12-09 this listed
    # tire_pressure_fl, tire_pressure_fr and tpmsFlPress: front wheels only, and nothing
    # an FWE car sends. tpmsFlPress was dropped: only the simulator emits it, next to
    # tire_pressure_fl (unrounded vs rounded to 0.1), and no catalog or manifest names it;
    # can_encoder.py maps it to the CAN TirePressure signal, which FWE decodes as
    # tire_pressure_fl, so the rule still sees that wheel.
    # tests/test_tire_pressure_p2_rule_offline.py (issue 2026-12-09-flat-tire-follow-ons).
    "maintenance.tire_pressure": {
        "simple": [
            "tire_pressure_fl", "tire_pressure_fr", "tire_pressure_rl", "tire_pressure_rr",
            "tire_fl", "tire_fr", "tire_rl", "tire_rr",
        ],
        # kPa since VSS 6.1 D11 (25 PSI = 172.3689, rounded outward for "<"; user decision 2026-12-10, main 0ec826556);
        # written ("set"), not filled, as low_oil_pressure.
        "set": {"threshold_operator": "<", "threshold_value": Decimal("172.36")},
        "old_threshold": Decimal("25"),
        # v0.5.0 and v0.5.1 shipped 28 PSI (seed_event_catalog.py and this aligner); 25 since 0ec826556
        # (2026-12-12). A v0.5.x table holds 28: still old units (v0.6.0 upgrade rehearsal, prompt 358).
        "old_release_thresholds": (Decimal("28"),),
    },
    # flat_tire (P0, C2206): seed_vsa_demo_events.py seeds it; the aligner converts it so its --apply alone switches
    # every rule at D7 step 4 (security review g3d4a cycle 2 W2). Same wheel keys as the seed row. kPa since VSS 6.1
    # D11 (15 PSI), written: a live row left at 15 would read kPa (~220) and never fire.
    "maintenance.flat_tire": {
        "simple": [
            "tire_pressure_fl", "tire_pressure_fr", "tire_pressure_rl", "tire_pressure_rr",
            "tire_fl", "tire_fr", "tire_rl", "tire_rr",
        ],
        "set": {"threshold_operator": "<", "threshold_value": Decimal("103.42")},
        "old_threshold": Decimal("15"),
        # Seeded only by seed_vsa_demo_events.py: a v0.5.x `make deploy-all` table has no such row (prompt 358).
        "optional_row": True,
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
        "simple": ["dtc_codes_active", "diagDTCActive"],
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
    # coolant_critical_overheat: ✅ ["coolant_temp"] correct. °C since VSS 6.1 D11 (257 °F); written, not
    # filled: a live row left at 257 would never fire on a °C reading (P0 stop-driving).
    "maintenance.coolant_critical_overheat": {
        "simple": ["coolant_temp"],
        "set": {"threshold_operator": ">", "threshold_value": Decimal("125")},
        "old_threshold": Decimal("257"),
    },
    # thermal_runaway: has both variants; normalize to just coolant_temp. °C since VSS 6.1 D11 (280 °F), written.
    "maintenance.thermal_runaway": {
        "simple": ["coolant_temp"],
        "set": {"threshold_operator": ">", "threshold_value": Decimal("137.78")},
        "old_threshold": Decimal("280"),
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


# Composite rows whose top-level json_fields the aligner REMOVES instead of setting, so SafetyProcessor's top-level
# gate keeps them from firing: GATE_HELD_CLOSED, imported at the top from _lib/event_gate_holds.py (dated reasons
# there) and shared with seed_event_catalog.py, which writes those rows without top-level json_fields
# (security review g3d3a cycle 1 W).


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
                if patch.get("value") is not None:
                    conditions[idx]["value"] = patch["value"]
                if patch.get("operator") is not None:
                    conditions[idx]["operator"] = patch["operator"]
        cc["conditions"] = conditions
        desired["composite_condition"] = cc
        # SafetyProcessor.evaluateRule returns false unless one top-level json_fields entry is in the record, before
        # it reads composite_condition, so a composite row carries every condition's fields at the top level too, in
        # condition order (review g3d3a W1). A spec's own "simple" list is not overridden.
        if item.get("event_id") in GATE_HELD_CLOSED:
            desired.pop("json_fields", None)
        elif "simple" not in spec:
            union: list = []
            for cond in conditions:
                for field in cond.get("json_fields") or []:
                    if field not in union:
                        union.append(field)
            if union:
                desired["json_fields"] = union

    if spec.get("op") is not None and item.get("threshold_operator") is None:
        desired["threshold_operator"] = spec["op"]

    if spec.get("val") is not None and item.get("threshold_value") is None:
        desired["threshold_value"] = spec["val"]

    for attr, value in (spec.get("set") or {}).items():
        desired[attr] = value

    # A held row has no top-level json_fields, simple rows included (collision_detected): SafetyProcessor loads no
    # simple rule without them, and its composite gate stays closed. Last, so no spec entry above can re-add them.
    if item.get("event_id") in GATE_HELD_CLOSED:
        desired.pop("json_fields", None)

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
# --check-units: read-only preflight of the rule table's units (security review g3d4a W1 (c))
# ---------------------------------------------------------------------------

def unit_switch_pairs() -> list[tuple[str, str, object, object]]:
    """(event_id, field, old, new) for every threshold VSS 6.1 D11 converts, from DESIRED's "old*" keys (the new
    value is the entry's own written value). field is "threshold_value" or "conditions[i].value" /
    "conditions[i].operator" (in composite_condition)."""
    out = []
    for eid, spec in DESIRED.items():
        if "old_threshold" in spec:
            out.append((eid, "threshold_value", spec["old_threshold"], spec["set"]["threshold_value"]))
        for p in spec.get("composite") or []:
            if "old" in p:
                out.append((eid, f"conditions[{p['idx']}].value", p["old"], p["value"]))
            if "old_operator" in p:
                out.append((eid, f"conditions[{p['idx']}].operator", p["old_operator"], p["operator"]))
    return out


_MISSING = "<missing>"


def _read_field(item: dict, field: str):
    if field == "threshold_value":
        return item.get("threshold_value", _MISSING)
    idx, key = field[len("conditions["):].split("].")
    conds = (item.get("composite_condition") or {}).get("conditions") or []
    i = int(idx)
    if i >= len(conds) or not isinstance(conds[i], dict):
        return _MISSING
    return conds[i].get(key, _MISSING)


def _same(found, want) -> bool:
    """Exact: a number equal by value (the table stores some as strings), an operator equal as a string."""
    if found is _MISSING:
        return False
    if isinstance(want, str):
        return found == want
    n = _norm(found)
    return isinstance(n, Decimal) and n == Decimal(str(want))


def classify(found, old, new, also_old=()) -> str:
    """OLD (equals the pre-switch value, or one of ``also_old``: other released pre-switch values), VSS (equals the
    converted one) or OTHER."""
    if _same(found, old) or any(_same(found, a) for a in also_old):
        return "OLD"
    if _same(found, new):
        return "VSS"
    return "OTHER"


def also_old(eid: str, field: str) -> tuple:
    """Other released pre-switch values of ``eid``'s ``field`` (DESIRED's "old_release_thresholds"), else ()."""
    if field != "threshold_value":
        return ()
    return tuple(DESIRED.get(eid, {}).get("old_release_thresholds") or ())


def optional_row(eid: str) -> bool:
    """True when ``eid``'s row is seeded outside `make deploy-all` (DESIRED's "optional_row"): absent, nothing to
    convert."""
    return DESIRED.get(eid, {}).get("optional_row") is True


class _ReadOnlyDdb:
    """Wraps a DynamoDB client so --check-units can only scan: any other call (put_item, update_item, ...) raises."""

    def __init__(self, client):
        self._client = client

    def scan(self, **kwargs):
        return self._client.scan(**kwargs)

    def __getattr__(self, name):
        raise PermissionError(f"--check-units is read-only: {name} refused")


def check_units(ddb_client, table: str, expect: str) -> int:
    """Classify every converted threshold of the live rows; 0 iff each is in ``expect`` ("old" or "vss").

    A missing row, a missing condition on a composite row and an operator-edited value (OTHER) fail. A condition
    pair on a row whose condition_type isn't "composite" is reported n/a and doesn't fail. Reads with scan only.
    old_unit_rules_in (the other writers' guard) doesn't make that exception: it still lists OLD conditions on such a
    row, so a writer may refuse after a passing --check-units vss (the safe direction; no staging row has the shape).
    """
    want_state = {"old": "OLD", "vss": "VSS"}[expect]
    rows = {i.get("event_id"): i for i in _scan_all(_ReadOnlyDdb(ddb_client), table)}
    bad = []
    na = []
    pairs = unit_switch_pairs()
    for eid, field, old, new in pairs:
        expected = old if expect == "old" else new
        item = rows.get(eid)
        if item is None:
            if optional_row(eid):
                na.append((eid, field, "no row; seeded only by seed_vsa_demo_events.py, nothing to convert"))
                continue
            bad.append((eid, field, "<no row>", expected))
            continue
        if field.startswith("conditions[") and item.get("condition_type") != "composite":
            # Not a composite row: no evaluator reads its conditions (EventCatalogEvaluator and SafetyProcessor parse
            # composite_condition only when condition_type is "composite") and _compute_desired doesn't write them,
            # so there is no unit to check. Staging 2026-12-12: tailgating and seatbelt_unfastened are such rows.
            na.append((eid, field, "row not composite"))
            continue
        found = _read_field(item, field)
        if classify(found, old, new, also_old(eid, field)) != want_state:
            bad.append((eid, field, found, expected))
    print(f"check-units {expect}: table={table} thresholds={len(pairs)} rows={len({p[0] for p in pairs})}")
    for eid, field, why in na:
        print(f"n/a ({why}): {eid} {field}")
    if not bad:
        print(f"OK: every converted threshold is {want_state}")
        return 0
    print("event_id field found expected")
    for eid, field, found, expected in bad:
        print(f"{eid} {field} {found} {expected}")
    print(f"FAIL: {len(bad)} threshold(s) not {want_state}")
    return 1


# ---------------------------------------------------------------------------
# Units-switch guard for the other threshold writers (security review g3d4a cycle 2 W1, W2)
# ---------------------------------------------------------------------------

UNITS_SWITCH_FIRST = "run the D7 step 4 units switch first"


def old_unit_rules_in(items) -> list[tuple[str, str, object, object]]:
    """(event_id, field, found, vss value) for every converted threshold of ``items`` still in pre-switch units (OLD).

    A missing row or condition, a VSS value and an OTHER value are not listed: only OLD means the readers may still
    deliver old units under rules a VSS writer is about to overwrite."""
    rows = {i.get("event_id"): i for i in items}
    out = []
    for eid, field, old, new in unit_switch_pairs():
        item = rows.get(eid)
        if item is None:
            continue
        found = _read_field(item, field)
        if classify(found, old, new, also_old(eid, field)) == "OLD":
            out.append((eid, field, found, new))
    return out


def old_unit_rules(ddb_client, table: str) -> list[tuple[str, str, object, object]]:
    """old_unit_rules_in over a full scan of ``table`` through a low-level client; scan only (_ReadOnlyDdb)."""
    return old_unit_rules_in(_scan_all(_ReadOnlyDdb(ddb_client), table))


def old_unit_rules_on_table(table) -> list[tuple[str, str, object, object]]:
    """old_unit_rules_in over a full scan of a boto3 resource ``Table`` (items already deserialized); scan only."""
    items: list[dict] = []
    kwargs: dict = {}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return old_unit_rules_in(items)


def refuse_old_units_message(writer: str, table: str, old: list) -> str:
    lines = [f"[REFUSED] {writer}: {len(old)} threshold(s) in {table} are still in pre-VSS 6.1 units; this writer "
             f"puts VSS-unit thresholds, so the readers would evaluate them against old units. "
             f"{UNITS_SWITCH_FIRST} (align_event_catalog_signals.py --check-units old, readers, --apply, "
             f"--check-units vss).",
             "event_id field found vss"]
    lines += [f"{eid} {field} {found} {new}" for eid, field, found, new in old]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Backup + write
# ---------------------------------------------------------------------------

BACKUP_FORMAT = "event-catalog-align-backup-v2"
STAGE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
TABLE_RE = re.compile(r"^cms-(?P<stage>[a-z0-9-]+)-event-catalog$")
ACCOUNT_RE = re.compile(r"^[0-9]{12}$")


class Refused(Exception):
    """A precondition failed: the run exits 2 and makes no write."""


class BackupError(Exception):
    """The backup could not be written: the run exits 1 and makes no write."""


def _wire(item: dict) -> dict:
    return {k: _ser.serialize(v) for k, v in item.items()}


def _scan_wire(ddb_client, table_name: str, consistent: bool = False) -> list[dict]:
    """Every item of ``table_name`` as DynamoDB wire JSON (type-exact, not deserialized)."""
    items: list[dict] = []
    kwargs: dict = {"TableName": table_name}
    if consistent:
        kwargs["ConsistentRead"] = True
    while True:
        resp = ddb_client.scan(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return items


def _write_backup(entries: list[dict], backup_dir: Path, table: str, region: str, kind: str) -> tuple[Path, str]:
    """Write a v2 backup (wire items, so a restore is type-exact); return (path, sha256 of the file bytes).

    Raises BackupError and leaves no file when anything fails (an unserializable value included)."""
    doc = {
        "format": BACKUP_FORMAT,
        "table": table,
        "region": region,
        "written_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "entries": entries,
    }
    path = None
    try:
        data = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
        backup_dir.mkdir(parents=True, exist_ok=True)
        stem = f"event-catalog-{kind}-{int(time.time())}"
        path = backup_dir / f"{stem}.json"
        n = 1
        while path.exists():
            path = backup_dir / f"{stem}-{n}.json"
            n += 1
        with path.open("xb") as f:
            f.write(data)
    except (OSError, TypeError, ValueError) as exc:
        if path is not None and path.exists():
            try:
                path.unlink()
            except OSError:
                pass
        raise BackupError(f"backup not written ({exc}); nothing written to {table}") from exc
    return path, hashlib.sha256(data).hexdigest()


def _put_item(ddb_client, table_name: str, item: dict) -> None:
    ddb_client.put_item(TableName=table_name, Item=_wire(item))


# ---------------------------------------------------------------------------
# Target resolution and the prod gate
# ---------------------------------------------------------------------------

def resolve_target(table_arg: "str | None", stage_arg: "str | None",
                   env_table: "str | None") -> tuple[str, "str | None", bool]:
    """(table, stage, prod) from --table / --stage / env EVENT_CATALOG_TABLE; raises Refused.

    No table: cms-<stage>-event-catalog (stage default staging). A table and a stage must agree. A table alone of the
    shape cms-<stage>-event-catalog gives its stage; any other table has no stage and must not contain "prod".
    Prod: stage "prod" or a table containing "prod"."""
    if stage_arg is not None and not STAGE_RE.match(stage_arg):
        raise Refused(f"--stage {stage_arg!r} must match {STAGE_RE.pattern}")
    explicit = table_arg or env_table or None
    if not explicit:
        stage = stage_arg or "staging"
        table = f"cms-{stage}-event-catalog"
    else:
        table = explicit
        if stage_arg is not None:
            if table != f"cms-{stage_arg}-event-catalog":
                raise Refused(f"table {table} is not the table of --stage {stage_arg} "
                              f"(cms-{stage_arg}-event-catalog)")
            stage = stage_arg
        else:
            m = TABLE_RE.match(table)
            if m:
                stage = m.group("stage")
                if not STAGE_RE.match(stage):
                    raise Refused(f"table {table}: stage {stage!r} must match {STAGE_RE.pattern}")
            else:
                stage = None
                if "prod" in table.lower():
                    raise Refused(f"Refusing to run against prod table {table} without --stage prod "
                                  f"(a prod table is cms-prod-event-catalog)")
    prod = stage in ("prod", "prd") or "prod" in table.lower() or "prd" in table.lower()
    return table, stage, prod


def confirm_prod_account(session, confirm: "str | None") -> str:
    """Refused unless ``confirm`` is 12 digits equal to the session's caller account (no default account)."""
    if confirm is None or not ACCOUNT_RE.match(confirm):
        raise Refused("--apply on prod needs --confirm-prod <12-digit account id of these credentials>")
    try:
        account = session.client("sts").get_caller_identity()["Account"]
    except (ClientError, BotoCoreError) as exc:
        raise Refused(f"--confirm-prod: could not read the caller account ({exc})") from exc
    if account != confirm:
        raise Refused(f"--confirm-prod {confirm} is not the caller account {account}; nothing written")
    return account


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
    prod: bool = False,
    confirm_prod: "str | None" = None,
) -> int:
    """Diff (and with dry_run False, write) the catalog rows DESIRED covers.

    ``events``: when non-empty, only these event ids are in scope (each must be a DESIRED
    key); an id with no row in the table is reported and the run returns 1.
    ``prod``: an apply needs ``confirm_prod`` equal to the session's account (checked before the scan); else 2.
    """
    only = set(events or ())
    unknown = sorted(only - set(DESIRED))
    if unknown:
        print(f"[ERROR] --event not in DESIRED: {', '.join(unknown)}", file=sys.stderr)
        return 2
    session = boto3.Session(profile_name=profile, region_name=region)
    if prod and not dry_run:
        try:
            account = confirm_prod_account(session, confirm_prod)
        except Refused as exc:
            print(f"[REFUSED] {exc}", file=sys.stderr)
            return 2
        print(f"Prod  : account {account} confirmed")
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

    # --- APPLY --- (the backup is written before any put)
    entries = [{"event_id": old["event_id"], "before": _wire(old), "after": _wire(new), "changed": sorted(d)}
               for old, new, d in changes]
    try:
        backup_path, sha = _write_backup(entries, backup_dir, table, region, "pre-align")
    except BackupError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print(f"\nBackup saved: {backup_path}")
    print(f"Backup sha256: {sha}")
    print(f"Undo: --undo {backup_path} --expect-sha256 {sha}")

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


# ---------------------------------------------------------------------------
# --undo: restore a v2 backup
# ---------------------------------------------------------------------------

def load_backup(path: "str | Path", expect_sha256: "str | None", table: str, region: "str | None" = None) -> dict:
    """The v2 backup at ``path``; Refused on a missing or wrong sha256, a non-v2 file or another table."""
    if not expect_sha256:
        raise Refused("--undo needs --expect-sha256 (the sha256 the --apply printed)")
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise Refused(f"--undo: cannot read {path} ({exc})") from exc
    got = hashlib.sha256(data).hexdigest()
    if got != expect_sha256.strip().lower():
        raise Refused(f"--undo: sha256 of {path} is {got}, not {expect_sha256}; nothing written")
    try:
        doc = json.loads(data)
    except ValueError as exc:
        raise Refused(f"--undo: {path} is not JSON ({exc})") from exc
    if isinstance(doc, list):
        raise Refused(f"--undo: {path} is a legacy backup, restore by hand (its numbers were saved as strings)")
    if not isinstance(doc, dict) or doc.get("format") != BACKUP_FORMAT:
        raise Refused(f"--undo: {path} is not a {BACKUP_FORMAT} file")
    if doc.get("table") != table:
        raise Refused(f"--undo: backup is of table {doc.get('table')}, not {table}")
    # Same stage in two regions = same table name (review p286 c1 W2): the region must match too.
    if region is not None and doc.get("region") != region:
        raise Refused(f"--undo: backup is of region {doc.get('region')}, not {region}")
    entries = doc.get("entries")
    if not isinstance(entries, list):
        raise Refused(f"--undo: {path} has no entries list")
    for e in entries:
        ok = (isinstance(e, dict) and isinstance(e.get("event_id"), str)
              and isinstance(e.get("before"), dict) and isinstance(e.get("after"), dict)
              and e["before"].get("event_id") == {"S": e["event_id"]}
              and isinstance(e.get("changed"), list) and all(isinstance(a, str) for a in e["changed"]))
        if not ok:
            raise Refused(f"--undo: malformed entry in {path}: {str(e)[:200]}")
    return doc


def restore_condition(entry: dict) -> dict:
    """update_item kwargs: restore only the ``changed`` attributes (SET to the ``before`` value, REMOVE where
    ``before`` lacks it), and only if the row exists and every changed attribute still holds its aligned (``after``)
    value (attribute_not_exists where ``after`` lacks it). Attributes the align didn't change are never written, so an
    edit made to them after the align (an operator's ``enabled = false``) survives the undo (review p286 c1 W1)."""
    names = {"#k": "event_id"}
    values: dict = {}
    parts = ["attribute_exists(#k)"]
    for i, attr in enumerate(entry["changed"]):
        names[f"#a{i}"] = attr
        if attr in entry["after"]:
            values[f":v{i}"] = entry["after"][attr]
            parts.append(f"#a{i} = :v{i}")
        else:
            parts.append(f"attribute_not_exists(#a{i})")
    sets, removes = [], []
    for i, attr in enumerate(entry["changed"]):
        if attr in entry["before"]:
            values[f":b{i}"] = entry["before"][attr]
            sets.append(f"#a{i} = :b{i}")
        else:
            removes.append(f"#a{i}")
    update = " ".join(([f"SET {', '.join(sets)}"] if sets else []) + ([f"REMOVE {', '.join(removes)}"] if removes else []))
    kw = {"Key": {"event_id": entry["before"]["event_id"]}, "UpdateExpression": update,
          "ConditionExpression": " AND ".join(parts), "ExpressionAttributeNames": names}
    if values:
        kw["ExpressionAttributeValues"] = values
    return kw


def undo(
    table: str,
    region: str,
    profile: str | None,
    backup_path: "str | Path",
    expect_sha256: "str | None",
    dry_run: bool,
    backup_dir: Path,
    prod: bool = False,
    confirm_prod: "str | None" = None,
) -> int:
    """Restore the ``before`` items of a v2 backup. 0 clean, 1 a row skipped (changed since the align) or the
    pre-undo backup failed, 2 refused, 3 another write error."""
    try:
        doc = load_backup(backup_path, expect_sha256, table, region)
    except Refused as exc:
        print(f"[REFUSED] {exc}", file=sys.stderr)
        return 2
    session = boto3.Session(profile_name=profile, region_name=region)
    if prod and not dry_run:
        try:
            account = confirm_prod_account(session, confirm_prod)
        except Refused as exc:
            print(f"[REFUSED] {exc}", file=sys.stderr)
            return 2
        print(f"Prod  : account {account} confirmed")
    ddb = session.client("dynamodb")
    entries = doc["entries"]

    print(f"Table : {table}")
    print(f"Region: {region}")
    print(f"Mode  : {'UNDO DRY-RUN (no writes)' if dry_run else 'UNDO APPLY'}")
    print(f"Backup: {backup_path} (written {doc.get('written_at')}, {len(entries)} row(s))")
    print()

    try:
        current = {i.get("event_id", {}).get("S"): i for i in _scan_wire(ddb, table, consistent=True)}
    except (ClientError, BotoCoreError) as exc:
        print(f"[REFUSED] --undo: cannot read {table} ({exc}); nothing written", file=sys.stderr)
        return 2
    for e in entries:
        cur = current.get(e["event_id"])
        drift = cur is None or any(cur.get(a) != e["after"].get(a) for a in e["changed"])
        note = "  (now differs from the aligned value: would be skipped)" if drift else ""
        print(f"  restore [{e['event_id']}] {', '.join(e['changed']) or '(no attribute)'}{note}")
        for a in e["changed"]:
            print(f"    {a}: {e['after'].get(a)} -> {e['before'].get(a)}")
    print()

    if dry_run:
        print("[DRY-RUN] No writes performed.")
        return 0

    # Back up what is there now, so this undo can itself be undone (before the first restore write).
    undo_entries = [{"event_id": e["event_id"], "before": current[e["event_id"]], "after": e["before"],
                     "changed": list(e["changed"])}
                    for e in entries if e["event_id"] in current]
    try:
        path, sha = _write_backup(undo_entries, backup_dir, table, region, "pre-undo")
    except BackupError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print(f"Backup saved: {path}")
    print(f"Backup sha256: {sha}")

    restored = skipped = errors = 0
    for e in entries:
        if not e["changed"]:
            print(f"  = {e['event_id']}: no attribute to restore")
            continue
        try:
            ddb.update_item(TableName=table, **restore_condition(e))
            restored += 1
            print(f"  ✓ {e['event_id']}")
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                skipped += 1
                print(f"  - {e['event_id']}: changed since the align; skipped")
            else:
                errors += 1
                print(f"  ✗ {e['event_id']}: {exc}", file=sys.stderr)
        except BotoCoreError as exc:
            errors += 1
            print(f"  ✗ {e['event_id']}: {exc}", file=sys.stderr)

    print(f"\n[DONE] restored={restored}  skipped={skipped}  errors={errors}")
    if errors:
        return 3
    if skipped:
        return 1
    print("next: --check-units old")
    return 0


def _stage_type(value: str) -> str:
    if not STAGE_RE.match(value):
        raise argparse.ArgumentTypeError(f"must match {STAGE_RE.pattern}")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Align event-catalog json_fields/operator/threshold per signal-contract doc.",
    )
    parser.add_argument(
        "--table",
        default=None,
        metavar="TABLE",
        help="DynamoDB table name (default: env EVENT_CATALOG_TABLE, else cms-<stage>-event-catalog)",
    )
    parser.add_argument(
        "--region",
        default=os.environ.get("AWS_REGION", "us-west-2"),
        metavar="REGION",
    )
    parser.add_argument("--profile", default=None, metavar="PROFILE")
    parser.add_argument(
        "--stage",
        default=None,
        type=_stage_type,
        help="stage name (default staging); with --table it must name the same table",
    )
    parser.add_argument(
        "--confirm-prod",
        dest="confirm_prod",
        default=None,
        metavar="ACCOUNT",
        help="12-digit account id; required for --apply on prod, compared with sts get-caller-identity",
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
    parser.add_argument("--undo", default=None, metavar="PATH",
                        help="restore a v2 backup (dry run unless --apply); needs --expect-sha256")
    parser.add_argument("--expect-sha256", dest="expect_sha256", default=None, metavar="HEX")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    mode.add_argument("--apply", dest="dry_run", action="store_false")
    mode.add_argument(
        "--check-units",
        dest="check_units",
        choices=["old", "vss"],
        default=None,
        help="read-only: exit 0 iff every converted threshold is in the old (pre-VSS 6.1) or vss units; "
             "ignores --category / --event",
    )

    args = parser.parse_args()

    if args.undo and args.check_units:
        print("[REFUSED] --undo and --check-units are separate runs", file=sys.stderr)
        sys.exit(2)
    if args.undo and (args.events or args.category != "all"):
        print("[REFUSED] --undo restores every row in the backup; --event / --category don't apply", file=sys.stderr)
        sys.exit(2)
    try:
        table, _stage, prod = resolve_target(args.table, args.stage, os.environ.get("EVENT_CATALOG_TABLE"))
    except Refused as exc:
        print(f"[REFUSED] {exc}", file=sys.stderr)
        sys.exit(2)
    prod_kw = {"prod": True, "confirm_prod": args.confirm_prod} if prod else {}

    if args.check_units:  # read-only: no --confirm-prod needed on prod
        session = boto3.Session(profile_name=args.profile, region_name=args.region)
        sys.exit(check_units(session.client("dynamodb"), table, args.check_units))

    backup_dir = Path(__file__).parent / "backups"
    if args.undo:
        sys.exit(undo(
            table=table,
            region=args.region,
            profile=args.profile,
            backup_path=args.undo,
            expect_sha256=args.expect_sha256,
            dry_run=args.dry_run,
            backup_dir=backup_dir,
            **prod_kw,
        ))
    sys.exit(run(
        table=table,
        region=args.region,
        profile=args.profile,
        category=args.category,
        dry_run=args.dry_run,
        backup_dir=backup_dir,
        events=args.events,
        **prod_kw,
    ))


if __name__ == "__main__":
    main()
