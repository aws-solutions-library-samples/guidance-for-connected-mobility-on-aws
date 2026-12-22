#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Seed critical-event-rules rows into cms-{stage}-critical-event-rules.

Rows are on VSS 6.1 signal IDs and units (``ROWS``; the v0.5.x rows they convert from are ``PRE_VSS_ROWS``).
Rows are seeded disabled; each turns enabled only after its replay and live check pass and the user gives the
go-ahead.

Usage (dry-run — prints diff, writes nothing):
    python3 seed_critical_events.py --stage staging

Usage (apply, staging):
    python3 seed_critical_events.py --apply --stage staging

Usage (apply, prod — also requires account confirmation):
    python3 seed_critical_events.py --apply --stage prod \\
        --confirm-prod 123456789012

Usage (export rows as JSON, no AWS calls):
    python3 seed_critical_events.py --export /path/to/seed-rows.json

Usage (enable specific events — requires T5.1 replay passed and user go-ahead):
    python3 seed_critical_events.py --apply --stage staging \\
        --enable critical_event.tire_fast_leak [--enable critical_event.engine_overheat_fast ...]

Usage (enable all stage-1 events at once — requires T5.1 passed and user's go):
    python3 seed_critical_events.py --apply --stage staging --enable-all

Usage (disable specific events — e.g. after a failed live check; repeatable):
    python3 seed_critical_events.py --apply --stage staging \\
        --disable critical_event.stranded [--disable critical_event.oil_pressure_lost ...]

--enable-all enables only the stage 1 rows (ROW_STAGES[event_id] == "1"). It never
enables a stage 2a row: those are enabled one by one with --enable <event_id>, after
their own replay and live check and the user's go-ahead.

--disable writes the named row with enabled=false and rule_version = stored + 1 when the
stored row is enabled and otherwise identical (a plain --apply can't, since the S10 guard
skips a same-version change). An id named by both --disable and --enable/--enable-all is
refused before any AWS call. A --disable run writes ONLY the rows named by --disable/--enable
(every other row is left as stored, not rewritten; --enable-all is refused with --disable), then
re-reads each --disable row with a consistent read and exits 1 if any still reads enabled (a
drifted stored row the S10 guard skipped).
"""
import argparse
import json
import os
import sys
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

# ---------------------------------------------------------------------------
# Unit notation table (mirrors Java UnitNotation, spec D2).
# Both the rule unit and the catalog unit go through unit_normalise before
# comparing, so "%" == "percent" and "°C" == "Celsius" while "psi" ≠ "PSI".
# ---------------------------------------------------------------------------
_UNIT_NO_UNIT = frozenset(["bool", "enum", "count", "level"])
_UNIT_TABLE: dict = {
    "%":       "percent",
    "°C":      "Celsius",
    "deg":     "degrees",
    "deg/s":   "degrees/s",
    "m/s²":    "m/s^2",
    "seconds": "s",
    "hrs":     "h",
    "L/h":     "l/h",
}


def unit_normalise(unit):
    """Return normalised unit token or None for 'no unit', mirroring Java UnitNotation."""
    if unit is None:
        return None
    t = unit.strip()
    if not t or t in _UNIT_NO_UNIT:
        return None
    mapped = _UNIT_TABLE.get(t)
    return mapped if mapped is not None else t

# ---------------------------------------------------------------------------
# Module flag, printed in every run header. False since VSS spec T3.10 (prompt 286): ROWS are on VSS 6.1 IDs and
# units, so a fresh deploy (VSS catalog from the start) and --enable/--disable against the converted stored rows
# pass the unit check.
# ---------------------------------------------------------------------------
PROVISIONAL_PENDING_T2_6 = False

_DEFAULT_REGION = "us-west-2"
_PROD_STAGES = ("prod", "prd")  # --apply needs --confirm-prod; same names as align_event_catalog_signals (security p286 S3)
_RULES_TABLE_FMT = "cms-{stage}-critical-event-rules"
_CATALOG_TABLE_FMT = "cms-{stage}-signal-catalog"
_SEEDER_ROLE_FMT = (
    "arn:aws:iam::{account}:role/"
    "cms-{stage}-critical-event-rules-seeder-{region}"
)

# ---------------------------------------------------------------------------
# PRE_VSS_ROWS: the v0.5.x rows (spec D10 and stage 2a), on the staging signal IDs and imperial units the catalog
# had before VSS 6.1 (prompt 125, 2026-12-09): pressures 67/69/72/74 PSI, coolant 50 °F; per-wheel tire temperatures
# 197/200/203/206 and car-wide 211 unchanged; thresholds converted from VSS kPa/Celsius to PSI/°F. tire_overheat's
# per_wheel form pairs 197-206 with 196/199/202/205 (PSI then), the fields an MQTT car sends with per-wheel
# temperatures; car_wide pairs 211 with 67-74, the FWE fields (review g5 cycle 2 W1). 211's valid range stays
# -40..300 °F (it is not converted). Not seeded: kept as the input ROWS is converted from (pinned by
# tests/test_seed_critical_events_vss.py) and for the tests that pin the pre-VSS rows. enabled=False throughout.
# ---------------------------------------------------------------------------
PRE_VSS_ROWS = [
    {
        "event_id": "critical_event.tire_fast_leak",
        "kind": "event",
        "rule_version": 2,  # 2: alert_group added (prompt 240; the seed skips a changed row at the stored version)
        "alert_code": "EVT_TIRE_FAST_LEAK",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "alert_group": "tire:{label}",
        "any_of": [
            {"label": "FL", "condition": "prev_last_window_avg(signal(67), 60000) - last_window_avg(signal(67), 60000) >= 2.03"},
            {"label": "FR", "condition": "prev_last_window_avg(signal(69), 60000) - last_window_avg(signal(69), 60000) >= 2.03"},
            {"label": "RL", "condition": "prev_last_window_avg(signal(72), 60000) - last_window_avg(signal(72), 60000) >= 2.03"},
            {"label": "RR", "condition": "prev_last_window_avg(signal(74), 60000) - last_window_avg(signal(74), 60000) >= 2.03"},
        ],
        "clear": {
            "condition": "signal(67) >= 28 AND signal(69) >= 28 AND signal(72) >= 28 AND signal(74) >= 28",
            "hold_ms": 120000,
            "max_open_ms": 86400000,
        },
        "inputs": [
            {"signal_id": 67, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
            {"signal_id": 69, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
            {"signal_id": 72, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
            {"signal_id": 74, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
        ],
    },
    {
        "event_id": "critical_event.engine_overheat_fast",
        "kind": "event",
        "rule_version": 2,  # 2: alert_group added (prompt 240; the seed skips a changed row at the stored version)
        "alert_code": "EVT_ENGINE_OVERHEAT_FAST",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "alert_group": "engine_temp",
        "condition": (
            "last_window_avg(signal(50), 60000) - prev_last_window_avg(signal(50), 60000) >= 7.2"
            " AND last_window_avg(signal(50), 60000) >= 230"
        ),
        "clear": {
            "condition": "signal(50) < 220",
            "hold_ms": 300000,
            "max_open_ms": 43200000,
        },
        "inputs": [
            {"signal_id": 50, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 302},
        ],
        "requires_engine": True,
    },
    {
        "event_id": "critical_event.tire_overheat",
        "kind": "event",
        "rule_version": 2,  # 2: alert_group added (prompt 240; the seed skips a changed row at the stored version)
        "alert_code": "EVT_TIRE_OVERHEAT",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "alert_group": "tire:{label}",
        "forms": [
            {
                "name": "per_wheel",
                "any_of": [
                    {"label": "FL", "condition": "last_window_avg(signal(197), 60000) - prev_last_window_avg(signal(197), 60000) >= 9.9 AND last_window_avg(signal(197), 60000) >= 160 AND prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= 0.87"},
                    {"label": "FR", "condition": "last_window_avg(signal(200), 60000) - prev_last_window_avg(signal(200), 60000) >= 9.9 AND last_window_avg(signal(200), 60000) >= 160 AND prev_last_window_avg(signal(199), 60000) - last_window_avg(signal(199), 60000) >= 0.87"},
                    {"label": "RL", "condition": "last_window_avg(signal(203), 60000) - prev_last_window_avg(signal(203), 60000) >= 9.9 AND last_window_avg(signal(203), 60000) >= 160 AND prev_last_window_avg(signal(202), 60000) - last_window_avg(signal(202), 60000) >= 0.87"},
                    {"label": "RR", "condition": "last_window_avg(signal(206), 60000) - prev_last_window_avg(signal(206), 60000) >= 9.9 AND last_window_avg(signal(206), 60000) >= 160 AND prev_last_window_avg(signal(205), 60000) - last_window_avg(signal(205), 60000) >= 0.87"},
                ],
                "clear": {
                    "condition": "signal(197) < 140 AND signal(200) < 140 AND signal(203) < 140 AND signal(206) < 140",
                    "hold_ms": 300000,
                    "max_open_ms": 43200000,
                },
                "inputs": [
                    {"signal_id": 197, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 302},
                    {"signal_id": 200, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 302},
                    {"signal_id": 203, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 302},
                    {"signal_id": 206, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 302},
                    {"signal_id": 196, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                    {"signal_id": 199, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                    {"signal_id": 202, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                    {"signal_id": 205, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                ],
            },
            {
                "name": "car_wide",
                "any_of": [
                    {"label": "FL", "condition": "last_window_avg(signal(211), 60000) - prev_last_window_avg(signal(211), 60000) >= 10 AND last_window_avg(signal(211), 60000) >= 160 AND prev_last_window_avg(signal(67), 60000) - last_window_avg(signal(67), 60000) >= 0.87"},
                    {"label": "FR", "condition": "last_window_avg(signal(211), 60000) - prev_last_window_avg(signal(211), 60000) >= 10 AND last_window_avg(signal(211), 60000) >= 160 AND prev_last_window_avg(signal(69), 60000) - last_window_avg(signal(69), 60000) >= 0.87"},
                    {"label": "RL", "condition": "last_window_avg(signal(211), 60000) - prev_last_window_avg(signal(211), 60000) >= 10 AND last_window_avg(signal(211), 60000) >= 160 AND prev_last_window_avg(signal(72), 60000) - last_window_avg(signal(72), 60000) >= 0.87"},
                    {"label": "RR", "condition": "last_window_avg(signal(211), 60000) - prev_last_window_avg(signal(211), 60000) >= 10 AND last_window_avg(signal(211), 60000) >= 160 AND prev_last_window_avg(signal(74), 60000) - last_window_avg(signal(74), 60000) >= 0.87"},
                ],
                "clear": {
                    "condition": "signal(211) < 140",
                    "hold_ms": 300000,
                    "max_open_ms": 43200000,
                },
                "inputs": [
                    {"signal_id": 211, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 300},
                    {"signal_id": 67, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                    {"signal_id": 69, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                    {"signal_id": 72, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                    {"signal_id": 74, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                ],
            },
        ],
    },
    # -----------------------------------------------------------------------
    # Stage 2a rows (spec 2026-12-10-critical-events-stage-2 D2; arch doc § "Stage 2a events").
    # Units are the staging catalog's current units (VSS 6.1 copy: stage2-rules.vss.json):
    #   55 oil pressure PSI, 56 engine speed rpm, 59 fuel level %, 64 transmission temp °F,
    #   66 speed mph, 255 motor temp °C, 276 traction SOC %, 278/279 battery temp avg/max °C.
    # valid_min/valid_max are physical plausibility bounds, not thresholds:
    #   oil 0..150 PSI (0 is a real reading: pressure lost); rpm 0..10000; fuel/SOC 0..100 %;
    #   speed 0..160 mph; transmission -40..400 °F; motor -40..200 °C; battery cells -40..100 °C.
    # Thresholds: oil 7.25 PSI = 50 kPa (spec's canonical number); clear 14.5 PSI = 100 kPa.
    # Rise/floor rows copy engine_overheat_fast's shape: +4 °C (7.2 °F) per 60 s window, floor 110 °C
    # (230 °F), clear < 104.4 °C (220 °F); battery uses the spec's +3 °C and 55 °C, clear < 50 °C.
    # "Moving" is speed > 5 mph (8 km/h).
    # Boolean-input rows (prompt 199) come last: charging_system_failed, stranded, dead_12v_parked read
    # ignition 60 (catalog unit "bool") and hazards 139 (catalog unit ""). EventRuleValidator step 7 takes
    # them only as unit "bool" with valid range 0..1, compared as signal(N) == 1 / == 0.
    # -----------------------------------------------------------------------
    {
        "event_id": "critical_event.oil_pressure_lost",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_OIL_PRESSURE_LOST",
        "severity_hint": "P0",
        "rule_type": "hold",
        "enabled": False,
        "powertrains": ["ICE", "HYBRID"],
        "alert_group": "engine_oil",
        "hold_ms": 5000,
        "condition": "signal(55) < 7.25 AND signal(56) > 500",
        "clear": {
            "condition": "signal(55) >= 14.5",
            "hold_ms": 60000,
            "max_open_ms": 43200000,
        },
        "inputs": [
            {"signal_id": 55, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 150},
            {"signal_id": 56, "unit": "rpm", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 10000},
        ],
    },
    {
        "event_id": "critical_event.ev_battery_heating_fast",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_BATTERY_HEATING_FAST",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "powertrains": ["EV", "HYBRID"],
        "alert_group": "battery_thermal",
        "forms": [
            {
                "name": "max",
                "condition": "last_window_avg(signal(279), 60000) - prev_last_window_avg(signal(279), 60000) >= 3 AND last_window_avg(signal(279), 60000) >= 55",
                "clear": {"condition": "signal(279) < 50", "hold_ms": 300000, "max_open_ms": 43200000},
                "inputs": [
                    {"signal_id": 279, "unit": "°C", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 100},
                ],
            },
            {
                "name": "average",
                "condition": "last_window_avg(signal(278), 60000) - prev_last_window_avg(signal(278), 60000) >= 3 AND last_window_avg(signal(278), 60000) >= 55",
                "clear": {"condition": "signal(278) < 50", "hold_ms": 300000, "max_open_ms": 43200000},
                "inputs": [
                    {"signal_id": 278, "unit": "°C", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 100},
                ],
            },
        ],
    },
    {
        "event_id": "critical_event.drive_overheat_motor",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_DRIVE_OVERHEAT",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "powertrains": ["EV", "HYBRID"],
        "forms": [
            {
                "name": "motor",
                "condition": "last_window_avg(signal(255), 60000) - prev_last_window_avg(signal(255), 60000) >= 4 AND last_window_avg(signal(255), 60000) >= 110",
                "clear": {"condition": "signal(255) < 104.4", "hold_ms": 300000, "max_open_ms": 43200000},
                "inputs": [
                    {"signal_id": 255, "unit": "°C", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 200},
                ],
            },
        ],
    },
    {
        "event_id": "critical_event.drive_overheat_transmission",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_DRIVE_OVERHEAT",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "powertrains": ["ICE", "HYBRID"],
        "forms": [
            {
                "name": "transmission",
                "condition": "last_window_avg(signal(64), 60000) - prev_last_window_avg(signal(64), 60000) >= 7.2 AND last_window_avg(signal(64), 60000) >= 230",
                "clear": {"condition": "signal(64) < 220", "hold_ms": 300000, "max_open_ms": 43200000},
                "inputs": [
                    {"signal_id": 64, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 400},
                ],
            },
        ],
    },
    {
        "event_id": "critical_event.running_dry_fuel",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_RUNNING_DRY",
        "severity_hint": "NOTICE",
        "rule_type": "condition",
        "enabled": False,
        "powertrains": ["ICE", "HYBRID"],
        "forms": [
            {
                "name": "fuel",
                "condition": "signal(59) <= 3 AND signal(66) > 5",
                "clear": {"condition": "signal(59) >= 10", "hold_ms": 60000, "max_open_ms": 86400000},
                "inputs": [
                    {"signal_id": 59, "unit": "%", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 100},
                    {"signal_id": 66, "unit": "mph", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 160},
                ],
            },
        ],
    },
    {
        "event_id": "critical_event.running_dry_soc",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_RUNNING_DRY",
        "severity_hint": "NOTICE",
        "rule_type": "condition",
        "enabled": False,
        "powertrains": ["EV", "HYBRID"],
        "forms": [
            {
                "name": "soc",
                "condition": "signal(276) <= 3 AND signal(66) > 5",
                "clear": {"condition": "signal(276) >= 10", "hold_ms": 60000, "max_open_ms": 86400000},
                "inputs": [
                    {"signal_id": 276, "unit": "%", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 100},
                    {"signal_id": 66, "unit": "mph", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 160},
                ],
            },
        ],
    },
    # 12 V 45 bounds 0..20 V (catalog max 20.5). Clear and hold numbers are the arch doc's.
    {
        "event_id": "critical_event.charging_system_failed",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_CHARGING_FAILED",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "condition": (
            "signal(60) == 1 AND signal(66) > 5"
            " AND last_window_avg(signal(45), 60000) < 12.0"
            " AND prev_last_window_avg(signal(45), 60000) > last_window_avg(signal(45), 60000)"
        ),
        "clear": {"condition": "signal(45) >= 12.6", "hold_ms": 120000, "max_open_ms": 43200000},
        "inputs": [
            {"signal_id": 45, "unit": "V", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 20},
            {"signal_id": 60, "unit": "bool", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 1},
            {"signal_id": 66, "unit": "mph", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 160},
        ],
    },
    # Ignition 60 is left OUT of stranded: a car that broke down usually has the engine off and the flashers on,
    # and that is the case this event is for; requiring ignition on would miss it. Parked-with-flashers inside a
    # known place is handled by outside_known_places. Not certain either way, so out (arch doc: "speed 0 and
    # hazards on"). Leaving 60 out of inputs too keeps the form runnable when the car stops sending ignition.
    # Clear: speed > 10 mph or hazards off, held 60 s (one OR condition; the hold runs on the OR as a whole).
    {
        "event_id": "critical_event.stranded",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_STRANDED",
        "severity_hint": "NOTICE",
        "rule_type": "hold",
        "enabled": False,
        "outside_known_places": True,
        "hold_ms": 180000,
        "condition": "signal(66) < 1 AND signal(139) == 1",
        "clear": {"condition": "signal(66) > 10 OR signal(139) == 0", "hold_ms": 60000, "max_open_ms": 86400000},
        "inputs": [
            {"signal_id": 66, "unit": "mph", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 160},
            {"signal_id": 139, "unit": "bool", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 1},
        ],
    },
    # Parked send rate (simulator, services/simulation/realtime_telemetry_simulator.py): after a trip the car sends
    # its ignition-off frame (MQTT once; CAN 3 frames 3 s apart), then PresenceLoop.idle_emit every 9 s carries only
    # doors, charge door and GPS: no 12 V 45 and no ignition 60. Only a charge stop sends parked frames (every
    # telemetry_interval, 15 s). So the simulator can't complete this hold today. max_interval_ms 900000 (15 min)
    # lets a parked car that wakes and reports every <= 15 min hold for 30 min (HoldTracker resets on a gap above the
    # largest max_interval_ms; runnable needs median interval <= it); the 15 s driving feed is well inside it.
    {
        "event_id": "critical_event.dead_12v_parked",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_12V_LOW_PARKED",
        "severity_hint": "NOTICE",
        "rule_type": "hold",
        "enabled": False,
        "hold_ms": 1800000,
        "condition": "signal(60) == 0 AND signal(45) < 11.8",
        "clear": {"condition": "signal(45) >= 12.4", "hold_ms": 300000, "max_open_ms": 86400000},
        "inputs": [
            {"signal_id": 45, "unit": "V", "max_interval_ms": 900000, "valid_min": 0, "valid_max": 20},
            {"signal_id": 60, "unit": "bool", "max_interval_ms": 900000, "valid_min": 0, "valid_max": 1},
        ],
    },
    # -----------------------------------------------------------------------
    # Geofence rows (spec 2026-12-12-geofencing D3, D7, D8). `family: "geofence"` marks them; the engine
    # evaluates them against fences (fence_rule = the D3 rule type; None for vehicle_moved, which needs no
    # fence). `param_bounds` are the bounds the commands API checks a fence's rule parameters against.
    # `texts` are the D8 texts the user signed 2026-12-12T20:57Z; they ship word for word. Slots are
    # engine-computed fields only: {fence_name} {limit} {minutes} {when} {time}. None is P0.
    # -----------------------------------------------------------------------
    *[
        {
            "event_id": event_id,
            "kind": "event",
            "rule_version": 1,
            "family": "geofence",
            "alert_code": alert_code,
            "severity": severity,
            "delivery": delivery,
            "addressee": addressee,
            "fence_rule": fence_rule,
            "param_bounds": param_bounds,
            "texts": texts,
            "enabled": False,
        }
        for event_id, alert_code, severity, delivery, addressee, fence_rule, param_bounds, texts in [
            ("critical_event.geofence_enter", "EVT_GEOFENCE_ENTER", "info", "record", "fleet", "enter", {},
             {"fleet_event": "Entered {fence_name}"}),
            ("critical_event.geofence_exit", "EVT_GEOFENCE_EXIT", "info", "record", "fleet", "exit", {},
             {"fleet_event": "Left {fence_name}",
              "fleet_event_active_hours": "Left {fence_name} outside {when}"}),
            ("critical_event.geofence_dwell", "EVT_GEOFENCE_DWELL", "info", "record", "fleet", "dwell",
             {"minutes": {"min": 5, "max": 1440}},
             {"fleet_event": "In {fence_name} for over {minutes} min"}),
            ("critical_event.geofence_speed", "EVT_GEOFENCE_SPEEDING", "high", "notice", "driver", "speed",
             {"limit_kph": {"min": 5, "max": 130}},
             {"driver_card_title": "Slow down in {fence_name}",
              "driver_card_body": "You're above the {limit} limit set for {fence_name}.",
              "fleet_event": "Over the {limit} limit in {fence_name}"}),
            ("critical_event.geofence_missed_arrival", "EVT_GEOFENCE_MISSED_ARRIVAL", "info", "record", "fleet",
             "arrival", {"window_minutes": {"min": 1, "max": 720}},
             {"fleet_event": "Not at {fence_name} by {time}",
              "fleet_event_location_stale": "No recent location; not seen at {fence_name} by {time}"}),
            ("critical_event.vehicle_moved", "EVT_VEHICLE_MOVED", "high", "notice", "owner_or_fleet", None, {},
             {"owner_card_title": "Your car is moving",
              "owner_card_body": ("Your car is moving while it's switched off. "
                                  "If you didn't expect this, check where it is in the app."),
              "owner_assistant": ("Your car started moving at {time} with the ignition off. "
                                  "I can show you where it is now."),
              "fleet_event": "Moving with the ignition off",
              "fleet_event_left_home": "Left its home area with the ignition off"}),
        ]
    ],
]


# ---------------------------------------------------------------------------
# ROWS: the seeded rows. Exactly PRE_VSS_ROWS converted by vss_convert_critical_rules.convert_row against the
# VSS 6.1 catalog seed (retired IDs re-keyed, thresholds and valid ranges converted, rule_version + 1 where a row
# changed; the geofence rows carry no signal and are unchanged), so they equal the rows that converter wrote on
# staging at D7 step 4.7 (2026-12-14). Pinned by tests/test_seed_critical_events_vss.py; regenerate from
# PRE_VSS_ROWS with that converter, never by hand (spec 2026-12-07-vss-6-1-signal-alignment T3.10, prompt 286).
# enabled=False throughout.
# ---------------------------------------------------------------------------
ROWS = [
    {
        "event_id": "critical_event.tire_fast_leak",
        "kind": "event",
        "rule_version": 3,
        "alert_code": "EVT_TIRE_FAST_LEAK",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "alert_group": "tire:{label}",
        "any_of": [
            {
                "label": "FL",
                "condition": "prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= 14",
            },
            {
                "label": "FR",
                "condition": "prev_last_window_avg(signal(199), 60000) - last_window_avg(signal(199), 60000) >= 14",
            },
            {
                "label": "RL",
                "condition": "prev_last_window_avg(signal(202), 60000) - last_window_avg(signal(202), 60000) >= 14",
            },
            {
                "label": "RR",
                "condition": "prev_last_window_avg(signal(205), 60000) - last_window_avg(signal(205), 60000) >= 14",
            },
        ],
        "clear": {
            "condition": "signal(196) >= 193.05 AND signal(199) >= 193.05 AND signal(202) >= 193.05 AND signal(205) >= 193.05",
            "hold_ms": 120000,
            "max_open_ms": 86400000,
        },
        "inputs": [
            {"signal_id": 196, "unit": "kPa", "max_interval_ms": 32000, "valid_min": 6.89, "valid_max": 551.58},
            {"signal_id": 199, "unit": "kPa", "max_interval_ms": 32000, "valid_min": 6.89, "valid_max": 551.58},
            {"signal_id": 202, "unit": "kPa", "max_interval_ms": 32000, "valid_min": 6.89, "valid_max": 551.58},
            {"signal_id": 205, "unit": "kPa", "max_interval_ms": 32000, "valid_min": 6.89, "valid_max": 551.58},
        ],
    },
    {
        "event_id": "critical_event.engine_overheat_fast",
        "kind": "event",
        "rule_version": 3,
        "alert_code": "EVT_ENGINE_OVERHEAT_FAST",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "alert_group": "engine_temp",
        "condition": "last_window_avg(signal(257), 60000) - prev_last_window_avg(signal(257), 60000) >= 4 AND last_window_avg(signal(257), 60000) >= 110",
        "clear": {"condition": "signal(257) < 104.44", "hold_ms": 300000, "max_open_ms": 43200000},
        "inputs": [
            {"signal_id": 257, "unit": "Celsius", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 150},
        ],
        "requires_engine": True,
    },
    {
        "event_id": "critical_event.tire_overheat",
        "kind": "event",
        "rule_version": 3,
        "alert_code": "EVT_TIRE_OVERHEAT",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "alert_group": "tire:{label}",
        "forms": [
            {
                "name": "per_wheel",
                "any_of": [
                    {
                        "label": "FL",
                        "condition": "last_window_avg(signal(197), 60000) - prev_last_window_avg(signal(197), 60000) >= 5.5 AND last_window_avg(signal(197), 60000) >= 71.11 AND prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= 6",
                    },
                    {
                        "label": "FR",
                        "condition": "last_window_avg(signal(200), 60000) - prev_last_window_avg(signal(200), 60000) >= 5.5 AND last_window_avg(signal(200), 60000) >= 71.11 AND prev_last_window_avg(signal(199), 60000) - last_window_avg(signal(199), 60000) >= 6",
                    },
                    {
                        "label": "RL",
                        "condition": "last_window_avg(signal(203), 60000) - prev_last_window_avg(signal(203), 60000) >= 5.5 AND last_window_avg(signal(203), 60000) >= 71.11 AND prev_last_window_avg(signal(202), 60000) - last_window_avg(signal(202), 60000) >= 6",
                    },
                    {
                        "label": "RR",
                        "condition": "last_window_avg(signal(206), 60000) - prev_last_window_avg(signal(206), 60000) >= 5.5 AND last_window_avg(signal(206), 60000) >= 71.11 AND prev_last_window_avg(signal(205), 60000) - last_window_avg(signal(205), 60000) >= 6",
                    },
                ],
                "clear": {
                    "condition": "signal(197) < 60 AND signal(200) < 60 AND signal(203) < 60 AND signal(206) < 60",
                    "hold_ms": 300000,
                    "max_open_ms": 43200000,
                },
                "inputs": [
                    {
                        "signal_id": 197,
                        "unit": "Celsius",
                        "max_interval_ms": 32000,
                        "valid_min": -40,
                        "valid_max": 150,
                    },
                    {
                        "signal_id": 200,
                        "unit": "Celsius",
                        "max_interval_ms": 32000,
                        "valid_min": -40,
                        "valid_max": 150,
                    },
                    {
                        "signal_id": 203,
                        "unit": "Celsius",
                        "max_interval_ms": 32000,
                        "valid_min": -40,
                        "valid_max": 150,
                    },
                    {
                        "signal_id": 206,
                        "unit": "Celsius",
                        "max_interval_ms": 32000,
                        "valid_min": -40,
                        "valid_max": 150,
                    },
                    {
                        "signal_id": 196,
                        "unit": "kPa",
                        "max_interval_ms": 32000,
                        "valid_min": 6.89,
                        "valid_max": 551.58,
                    },
                    {
                        "signal_id": 199,
                        "unit": "kPa",
                        "max_interval_ms": 32000,
                        "valid_min": 6.89,
                        "valid_max": 551.58,
                    },
                    {
                        "signal_id": 202,
                        "unit": "kPa",
                        "max_interval_ms": 32000,
                        "valid_min": 6.89,
                        "valid_max": 551.58,
                    },
                    {
                        "signal_id": 205,
                        "unit": "kPa",
                        "max_interval_ms": 32000,
                        "valid_min": 6.89,
                        "valid_max": 551.58,
                    },
                ],
            },
            {
                "name": "car_wide",
                "any_of": [
                    {
                        "label": "FL",
                        "condition": "last_window_avg(signal(211), 60000) - prev_last_window_avg(signal(211), 60000) >= 10 AND last_window_avg(signal(211), 60000) >= 160 AND prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= 6",
                    },
                    {
                        "label": "FR",
                        "condition": "last_window_avg(signal(211), 60000) - prev_last_window_avg(signal(211), 60000) >= 10 AND last_window_avg(signal(211), 60000) >= 160 AND prev_last_window_avg(signal(199), 60000) - last_window_avg(signal(199), 60000) >= 6",
                    },
                    {
                        "label": "RL",
                        "condition": "last_window_avg(signal(211), 60000) - prev_last_window_avg(signal(211), 60000) >= 10 AND last_window_avg(signal(211), 60000) >= 160 AND prev_last_window_avg(signal(202), 60000) - last_window_avg(signal(202), 60000) >= 6",
                    },
                    {
                        "label": "RR",
                        "condition": "last_window_avg(signal(211), 60000) - prev_last_window_avg(signal(211), 60000) >= 10 AND last_window_avg(signal(211), 60000) >= 160 AND prev_last_window_avg(signal(205), 60000) - last_window_avg(signal(205), 60000) >= 6",
                    },
                ],
                "clear": {"condition": "signal(211) < 140", "hold_ms": 300000, "max_open_ms": 43200000},
                "inputs": [
                    {"signal_id": 211, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 300},
                    {
                        "signal_id": 196,
                        "unit": "kPa",
                        "max_interval_ms": 32000,
                        "valid_min": 6.89,
                        "valid_max": 551.58,
                    },
                    {
                        "signal_id": 199,
                        "unit": "kPa",
                        "max_interval_ms": 32000,
                        "valid_min": 6.89,
                        "valid_max": 551.58,
                    },
                    {
                        "signal_id": 202,
                        "unit": "kPa",
                        "max_interval_ms": 32000,
                        "valid_min": 6.89,
                        "valid_max": 551.58,
                    },
                    {
                        "signal_id": 205,
                        "unit": "kPa",
                        "max_interval_ms": 32000,
                        "valid_min": 6.89,
                        "valid_max": 551.58,
                    },
                ],
            },
        ],
    },
    {
        "event_id": "critical_event.oil_pressure_lost",
        "kind": "event",
        "rule_version": 2,
        "alert_code": "EVT_OIL_PRESSURE_LOST",
        "severity_hint": "P0",
        "rule_type": "hold",
        "enabled": False,
        "powertrains": ["ICE", "HYBRID"],
        "alert_group": "engine_oil",
        "hold_ms": 5000,
        "condition": "signal(55) < 49.99 AND signal(56) > 500",
        "clear": {"condition": "signal(55) >= 99.97", "hold_ms": 60000, "max_open_ms": 43200000},
        "inputs": [
            {"signal_id": 55, "unit": "kPa", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 1034.21},
            {"signal_id": 56, "unit": "rpm", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 10000},
        ],
    },
    {
        "event_id": "critical_event.ev_battery_heating_fast",
        "kind": "event",
        "rule_version": 3,  # 2: car_form added (2b T6.5b); 3: car_form removed (2b T7.5d, never confirms)
        "alert_code": "EVT_BATTERY_HEATING_FAST",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "powertrains": ["EV", "HYBRID"],
        "alert_group": "battery_thermal",
        "forms": [
            {
                "name": "max",
                "condition": "last_window_avg(signal(279), 60000) - prev_last_window_avg(signal(279), 60000) >= 3 AND last_window_avg(signal(279), 60000) >= 55",
                "clear": {"condition": "signal(279) < 50", "hold_ms": 300000, "max_open_ms": 43200000},
                "inputs": [
                    {"signal_id": 279, "unit": "°C", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 100},
                ],
            },
            {
                "name": "average",
                "condition": "last_window_avg(signal(278), 60000) - prev_last_window_avg(signal(278), 60000) >= 3 AND last_window_avg(signal(278), 60000) >= 55",
                "clear": {"condition": "signal(278) < 50", "hold_ms": 300000, "max_open_ms": 43200000},
                "inputs": [
                    {"signal_id": 278, "unit": "°C", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 100},
                ],
            },
        ],
    },
    {
        "event_id": "critical_event.drive_overheat_motor",
        "kind": "event",
        "rule_version": 3,  # 2: car_form added (2b T6.5b); 3: car_form removed (2b T7.5d, never confirms)
        "alert_code": "EVT_DRIVE_OVERHEAT",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "powertrains": ["EV", "HYBRID"],
        "forms": [
            {
                "name": "motor",
                "condition": "last_window_avg(signal(255), 60000) - prev_last_window_avg(signal(255), 60000) >= 4 AND last_window_avg(signal(255), 60000) >= 110",
                "clear": {"condition": "signal(255) < 104.4", "hold_ms": 300000, "max_open_ms": 43200000},
                "inputs": [
                    {"signal_id": 255, "unit": "°C", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 200},
                ],
            },
        ],
    },
    {
        "event_id": "critical_event.drive_overheat_transmission",
        "kind": "event",
        "rule_version": 4,  # 3: car_form added (2b T6.5b); 4: car_form removed (2b T7.5d, never confirms)
        "alert_code": "EVT_DRIVE_OVERHEAT",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "powertrains": ["ICE", "HYBRID"],
        "forms": [
            {
                "name": "transmission",
                "condition": "last_window_avg(signal(64), 60000) - prev_last_window_avg(signal(64), 60000) >= 4 AND last_window_avg(signal(64), 60000) >= 110",
                "clear": {"condition": "signal(64) < 104.44", "hold_ms": 300000, "max_open_ms": 43200000},
                "inputs": [
                    {
                        "signal_id": 64,
                        "unit": "Celsius",
                        "max_interval_ms": 32000,
                        "valid_min": -40,
                        "valid_max": 204.44,
                    },
                ],
            },
        ],
    },
    {
        "event_id": "critical_event.running_dry_fuel",
        "kind": "event",
        "rule_version": 2,
        "alert_code": "EVT_RUNNING_DRY",
        "severity_hint": "NOTICE",
        "rule_type": "condition",
        "enabled": False,
        "powertrains": ["ICE", "HYBRID"],
        "forms": [
            {
                "name": "fuel",
                "condition": "signal(59) <= 3 AND signal(66) > 8.05",
                "clear": {"condition": "signal(59) >= 10", "hold_ms": 60000, "max_open_ms": 86400000},
                "inputs": [
                    {"signal_id": 59, "unit": "%", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 100},
                    {"signal_id": 66, "unit": "km/h", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 257.5},
                ],
            },
        ],
    },
    {
        "event_id": "critical_event.running_dry_soc",
        "kind": "event",
        "rule_version": 2,
        "alert_code": "EVT_RUNNING_DRY",
        "severity_hint": "NOTICE",
        "rule_type": "condition",
        "enabled": False,
        "powertrains": ["EV", "HYBRID"],
        "forms": [
            {
                "name": "soc",
                "condition": "signal(276) <= 3 AND signal(66) > 8.05",
                "clear": {"condition": "signal(276) >= 10", "hold_ms": 60000, "max_open_ms": 86400000},
                "inputs": [
                    {"signal_id": 276, "unit": "%", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 100},
                    {"signal_id": 66, "unit": "km/h", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 257.5},
                ],
            },
        ],
    },
    {
        "event_id": "critical_event.charging_system_failed",
        "kind": "event",
        "rule_version": 4,  # 3: car_form added (2b T6.5b); 4: car_form removed (2b T7.5d, never confirms)
        "alert_code": "EVT_CHARGING_FAILED",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "condition": "signal(60) == 1 AND signal(66) > 8.05 AND last_window_avg(signal(45), 60000) < 12.0 AND prev_last_window_avg(signal(45), 60000) > last_window_avg(signal(45), 60000)",
        "clear": {"condition": "signal(45) >= 12.6", "hold_ms": 120000, "max_open_ms": 43200000},
        "inputs": [
            {"signal_id": 45, "unit": "V", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 20},
            {"signal_id": 60, "unit": "bool", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 1},
            {"signal_id": 66, "unit": "km/h", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 257.5},
        ],
    },
    {
        "event_id": "critical_event.stranded",
        "kind": "event",
        "rule_version": 2,
        "alert_code": "EVT_STRANDED",
        "severity_hint": "NOTICE",
        "rule_type": "hold",
        "enabled": False,
        "outside_known_places": True,
        "hold_ms": 180000,
        "condition": "signal(66) < 1.61 AND signal(139) == 1",
        "clear": {"condition": "signal(66) > 16.09 OR signal(139) == 0", "hold_ms": 60000, "max_open_ms": 86400000},
        "inputs": [
            {"signal_id": 66, "unit": "km/h", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 257.5},
            {"signal_id": 139, "unit": "bool", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 1},
        ],
    },
    {
        "event_id": "critical_event.dead_12v_parked",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_12V_LOW_PARKED",
        "severity_hint": "NOTICE",
        "rule_type": "hold",
        "enabled": False,
        "hold_ms": 1800000,
        "condition": "signal(60) == 0 AND signal(45) < 11.8",
        "clear": {"condition": "signal(45) >= 12.4", "hold_ms": 300000, "max_open_ms": 86400000},
        "inputs": [
            {"signal_id": 45, "unit": "V", "max_interval_ms": 900000, "valid_min": 0, "valid_max": 20},
            {"signal_id": 60, "unit": "bool", "max_interval_ms": 900000, "valid_min": 0, "valid_max": 1},
        ],
    },
    # Stage 2b rows (spec 2026-12-10-critical-events-stage-2 D2, T6.5b; decisions 141-142). Written in VSS IDs and
    # units directly: they have no PRE_VSS_ROWS form (crash 1407 and vibration 1401 are VSS-only), and the converter
    # refuses car_form. Thresholds are D2's starting numbers, tuned later in replay. Every car_form is a level that
    # stays true while the problem lasts (T6.5 Constraints).
    {
        "event_id": "critical_event.crash_stopped",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_CRASH_STOPPED",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "alert_group": "crash",
        "once_per_onset_of": 1407,  # one alert per crash onset; rows sharing it must match severity/max_open_ms (sec g6 c2 W1)
        "condition": "signal(1407) == 1 AND signal(66) < 3.2",
        "clear": {"condition": "signal(1407) == 0", "hold_ms": 60000, "max_open_ms": 43200000},
        "inputs": [
            {"signal_id": 1407, "unit": "bool", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 1},
            {"signal_id": 66, "unit": "km/h", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 257.5},
        ],
        "car_form": {"condition": "signal(1407) == 1 AND signal(66) < 3.2"},  # fires at rest (review g6a c2 S1)
    },
    {
        "event_id": "critical_event.crash_silent",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_CRASH_STOPPED",
        "severity_hint": "P0",
        "rule_type": "absence",
        "enabled": False,
        "alert_group": "crash",
        "once_per_onset_of": 1407,  # one alert per crash onset; rows sharing it must match severity/max_open_ms (sec g6 c2 W1)
        "condition": "signal(1407) == 1",
        "absence_ms": 30000,
        "clear": {"condition": "signal(1407) == 0", "hold_ms": 60000, "max_open_ms": 43200000},
        "inputs": [
            {"signal_id": 1407, "unit": "bool", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 1},
        ],
    },
    {
        "event_id": "critical_event.tire_blowout",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_TIRE_BLOWOUT",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "alert_group": "tire:{label}",
        "any_of": [
            {
                "label": "FL",
                "condition": "prev_last_window_avg(signal(196), 2000) - last_window_avg(signal(196), 2000) >= 70 AND last_window_max(signal(1401), 2000) >= 1.5",
            },
            {
                "label": "FR",
                "condition": "prev_last_window_avg(signal(199), 2000) - last_window_avg(signal(199), 2000) >= 70 AND last_window_max(signal(1401), 2000) >= 1.5",
            },
            {
                "label": "RL",
                "condition": "prev_last_window_avg(signal(202), 2000) - last_window_avg(signal(202), 2000) >= 70 AND last_window_max(signal(1401), 2000) >= 1.5",
            },
            {
                "label": "RR",
                "condition": "prev_last_window_avg(signal(205), 2000) - last_window_avg(signal(205), 2000) >= 70 AND last_window_max(signal(1401), 2000) >= 1.5",
            },
        ],
        "clear": {
            "condition": "signal(196) >= 193.05 AND signal(199) >= 193.05 AND signal(202) >= 193.05 AND signal(205) >= 193.05",
            "hold_ms": 120000,
            "max_open_ms": 86400000,
        },
        "inputs": [
            # valid_min 0 (review g6a cycle 3 W2): a fully deflated tire reads 0 kPa and the engine ignores readings
            # below valid_min, so 6.89 would leave the post-blowout window empty. A 0 reading from a faulty sensor
            # can't alert alone: the row also needs 1401 >= 1.5 g in the same window.
            {"signal_id": 196, "unit": "kPa", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 551.58},
            {"signal_id": 199, "unit": "kPa", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 551.58},
            {"signal_id": 202, "unit": "kPa", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 551.58},
            {"signal_id": 205, "unit": "kPa", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 551.58},
            {"signal_id": 1401, "unit": "g", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 20},
        ],
        # Review g6a cycle 2 W1 / cycle 3 W1: frame 449 arrives every 1000 ms; a 500 ms sampling interval keeps every
        # frame even when it arrives early (FWE keeps one only >= the interval after the last), so each 2 s window
        # holds two readings. The car form waits for a whole 3 s car window of low pressure, so the upload reaches past the
        # epoch-aligned window in which the cloud's drop closes, whatever the car clock's phase
        # (tests/test_car_trigger_confirmable.py).
        "car_form": {
            "condition": "last_window_max(signal(196), 3000) < 100 OR last_window_max(signal(199), 3000) < 100 OR last_window_max(signal(202), 3000) < 100 OR last_window_max(signal(205), 3000) < 100",
            "sample_interval_ms": {"196": 500, "199": 500, "202": 500, "205": 500},
        },
    },
    {
        "event_id": "critical_event.wheel_vibration_severe",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_WHEEL_VIBRATION",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "condition": "last_window_min(signal(1401), 10000) >= 1.0 AND last_window_min(signal(66), 10000) > 30",
        "clear": {"condition": "signal(1401) < 0.5", "hold_ms": 60000, "max_open_ms": 43200000},
        "inputs": [
            {"signal_id": 1401, "unit": "g", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 20},
            {"signal_id": 66, "unit": "km/h", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 257.5},
        ],
        # T7.1d (decision 166 Q2): a car window equal to the cloud's, and 10 s of post-trigger collection so the upload
        # reaches past the epoch-aligned 10 s window the car's own window straddled (2b review g6a c2 W2 had 2W car
        # windows: floor 40 s, latency to 38 s). Smaller P misses phases (tests/test_car_trigger_confirmable.py).
        "car_form": {"condition": "last_window_min(signal(1401), 10000) >= 1.0 AND last_window_min(signal(66), 10000) > 30",
                     "postTriggerCollectionDuration": 10000},
    },
    {
        "event_id": "critical_event.engine_stalled_moving",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_ENGINE_STALLED",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "powertrains": ["ICE"],
        "condition": "last_window_max(signal(56), 3000) < 100 AND last_window_min(signal(66), 3000) > 25 AND signal(60) == 1",
        "clear": {"condition": "signal(56) >= 500", "hold_ms": 60000, "max_open_ms": 43200000},
        "inputs": [
            {"signal_id": 56, "unit": "rpm", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 10000},
            {"signal_id": 66, "unit": "km/h", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 257.5},
            {"signal_id": 60, "unit": "bool", "max_interval_ms": 32000, "valid_min": 0, "valid_max": 1},
        ],
        # T7.1d: car window = the cloud's 3 s, post-trigger 3 s (see wheel_vibration_severe).
        "car_form": {"condition": "last_window_max(signal(56), 3000) < 100 AND last_window_min(signal(66), 3000) > 25 AND signal(60) == 1",
                     "postTriggerCollectionDuration": 3000},
    },
    {
        "event_id": "critical_event.geofence_enter",
        "kind": "event",
        "rule_version": 1,
        "family": "geofence",
        "alert_code": "EVT_GEOFENCE_ENTER",
        "severity": "info",
        "delivery": "record",
        "addressee": "fleet",
        "fence_rule": "enter",
        "param_bounds": {},
        "texts": {"fleet_event": "Entered {fence_name}"},
        "enabled": False,
    },
    {
        "event_id": "critical_event.geofence_exit",
        "kind": "event",
        "rule_version": 1,
        "family": "geofence",
        "alert_code": "EVT_GEOFENCE_EXIT",
        "severity": "info",
        "delivery": "record",
        "addressee": "fleet",
        "fence_rule": "exit",
        "param_bounds": {},
        "texts": {"fleet_event": "Left {fence_name}", "fleet_event_active_hours": "Left {fence_name} outside {when}"},
        "enabled": False,
    },
    {
        "event_id": "critical_event.geofence_dwell",
        "kind": "event",
        "rule_version": 1,
        "family": "geofence",
        "alert_code": "EVT_GEOFENCE_DWELL",
        "severity": "info",
        "delivery": "record",
        "addressee": "fleet",
        "fence_rule": "dwell",
        "param_bounds": {"minutes": {"min": 5, "max": 1440}},
        "texts": {"fleet_event": "In {fence_name} for over {minutes} min"},
        "enabled": False,
    },
    {
        "event_id": "critical_event.geofence_speed",
        "kind": "event",
        "rule_version": 1,
        "family": "geofence",
        "alert_code": "EVT_GEOFENCE_SPEEDING",
        "severity": "high",
        "delivery": "notice",
        "addressee": "driver",
        "fence_rule": "speed",
        "param_bounds": {"limit_kph": {"min": 5, "max": 130}},
        "texts": {
            "driver_card_title": "Slow down in {fence_name}",
            "driver_card_body": "You're above the {limit} limit set for {fence_name}.",
            "fleet_event": "Over the {limit} limit in {fence_name}",
        },
        "enabled": False,
    },
    {
        "event_id": "critical_event.geofence_missed_arrival",
        "kind": "event",
        "rule_version": 1,
        "family": "geofence",
        "alert_code": "EVT_GEOFENCE_MISSED_ARRIVAL",
        "severity": "info",
        "delivery": "record",
        "addressee": "fleet",
        "fence_rule": "arrival",
        "param_bounds": {"window_minutes": {"min": 1, "max": 720}},
        "texts": {
            "fleet_event": "Not at {fence_name} by {time}",
            "fleet_event_location_stale": "No recent location; not seen at {fence_name} by {time}",
        },
        "enabled": False,
    },
    {
        "event_id": "critical_event.vehicle_moved",
        "kind": "event",
        # 19: live checks' enable/disable each bump the stored version (decision 77), so a content change must be
        # above the stored version or the conditional put skips it. 12 shipped the car trigger (staging held 11);
        # 19 the 1 s car trigger interval (staging held 18; prompt 453).
        "rule_version": 19,
        "family": "geofence",
        "alert_code": "EVT_VEHICLE_MOVED",
        "severity": "high",
        "delivery": "notice",
        "addressee": "owner_or_fleet",
        "fence_rule": None,
        "param_bounds": {},
        # Geofencing T7.2 (spec D7, car trigger; VSS units, so not in PRE_VSS_ROWS, which keeps rule_version 1):
        # the inputs the car trigger collects and the car condition that makes a parked FWE car upload when it
        # moves with the ignition off. 66 > 8.05 km/h is the cloud's 5 mph, so the upload starts where the
        # engine's hold can start. The engine's VehicleMovedEvaluator decides on the samples; the 62 s
        # post-trigger collection holds its 60 s hold in one upload (compile_critical_campaigns
        # MOVED_MIN_POST_TRIGGER_MS). The interval is 1 s (prompt 453): FWE starts every condition's interval when it
        # loads its campaign list (CollectionInspectionEngine.cpp:279, v1.3.5), at agent start and at every campaign
        # change, so a 90 s interval held a tow that began within 90 s of that until after the feed had opened the
        # episode. FWE doesn't re-trigger while an upload is still collecting, so uploads can't overlap anyway.
        "inputs": [
            {"signal_id": 60, "unit": "bool", "max_interval_ms": 60000, "valid_min": 0, "valid_max": 1},
            {"signal_id": 66, "unit": "km/h", "max_interval_ms": 60000, "valid_min": 0, "valid_max": 400},
        ],
        "car_form": {
            "condition": "signal(60) == 0 AND signal(66) > 8.05",
            "minimumIntervalMs": 1000,
            "postTriggerCollectionDuration": 62000,
        },
        "texts": {
            "owner_card_title": "Your car is moving",
            "owner_card_body": "Your car is moving while it's switched off. If you didn't expect this, check where it is in the app.",
            "owner_assistant": "Your car started moving at {time} with the ignition off. I can show you where it is now.",
            "fleet_event": "Moving with the ignition off",
            "fleet_event_left_home": "Left its home area with the ignition off",
        },
        "enabled": False,
    },
]

# Stage that each row ships in. --enable-all enables only ENABLE_ALL_STAGE rows; a row with
# any other stage, or with no entry here, is enabled only when named with --enable (fail
# closed). Kept outside ROWS so the stored row shape is unchanged.
ENABLE_ALL_STAGE = "1"
ROW_STAGES = {
    "critical_event.tire_fast_leak": "1",
    "critical_event.engine_overheat_fast": "1",
    "critical_event.tire_overheat": "1",
    "critical_event.oil_pressure_lost": "2a",
    "critical_event.ev_battery_heating_fast": "2a",
    "critical_event.drive_overheat_motor": "2a",
    "critical_event.drive_overheat_transmission": "2a",
    "critical_event.running_dry_fuel": "2a",
    "critical_event.running_dry_soc": "2a",
    "critical_event.charging_system_failed": "2a",
    "critical_event.stranded": "2a",
    "critical_event.dead_12v_parked": "2a",
    # Stage 2b rows (T6.5b): VSS-only, no PRE_VSS_ROWS form; enabled only when named with --enable.
    "critical_event.crash_stopped": "2b",
    "critical_event.crash_silent": "2b",
    "critical_event.tire_blowout": "2b",
    "critical_event.wheel_vibration_severe": "2b",
    "critical_event.engine_stalled_moving": "2b",
    # Geofence rows (spec 2026-12-12-geofencing): never enabled by --enable-all; tagged with the
    # non-stage-1 tag the stage test allows, so each is enabled only when named with --enable.
    "critical_event.geofence_enter": "2a",
    "critical_event.geofence_exit": "2a",
    "critical_event.geofence_dwell": "2a",
    "critical_event.geofence_speed": "2a",
    "critical_event.geofence_missed_arrival": "2a",
    "critical_event.vehicle_moved": "2a",
}


def enable_all_ids(rows) -> frozenset:
    """Return the event_ids --enable-all enables: rows tagged ENABLE_ALL_STAGE only."""
    return frozenset(
        r["event_id"] for r in rows if ROW_STAGES.get(r["event_id"]) == ENABLE_ALL_STAGE
    )


def build_seeder_role_arn(account_id: str, stage: str, region: str) -> str:
    return _SEEDER_ROLE_FMT.format(account=account_id, stage=stage, region=region)


def export_rows(path: str, rows=None) -> None:
    """Write rows as sorted-key JSON (indent 2, UTF-8) to path."""
    if rows is None:
        rows = ROWS
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, sort_keys=True, indent=2, ensure_ascii=False)
        fh.write("\n")


def _all_inputs(row: dict) -> list:
    """Return all unique input dicts across a row's forms[] or top-level inputs."""
    if "forms" in row:
        seen: dict = {}
        for form in row["forms"]:
            for inp in form.get("inputs", []):
                seen[inp["signal_id"]] = inp
        return list(seen.values())
    return list(row.get("inputs", []))


def _scan_table(table) -> list:
    """Scan all items from a DynamoDB resource Table (follows LastEvaluatedKey)."""
    items: list = []
    kwargs: dict = {}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return items


def _to_native(v):
    """Convert Decimal (from DynamoDB resource API) to int or float."""
    if isinstance(v, Decimal):
        return int(v) if v == int(v) else float(v)
    if isinstance(v, dict):
        return {k: _to_native(vv) for k, vv in v.items()}
    if isinstance(v, list):
        return [_to_native(i) for i in v]
    return v


def _to_ddb(v):
    """Floats to Decimal (via str, so 6.89 stays 6.89) for the resource API, which refuses floats. ROWS carry
    float thresholds and valid ranges since the VSS 6.1 conversion (e.g. 6.89 kPa)."""
    if isinstance(v, bool):
        return v
    if isinstance(v, float):
        return Decimal(str(v))
    if isinstance(v, dict):
        return {k: _to_ddb(vv) for k, vv in v.items()}
    if isinstance(v, list):
        return [_to_ddb(i) for i in v]
    return v


def load_catalog_units(catalog_table) -> dict:
    """Return {signal_id (int): unit (str)} from the signal catalog Table."""
    result: dict = {}
    for item in _scan_table(catalog_table):
        sid = item.get("signal_id")
        unit = item.get("unit")
        if sid is not None and unit is not None:
            result[int(_to_native(sid))] = str(unit)
    return result


_BOOL_UNIT = "bool"


def _bool_range_ok(inp: dict) -> bool:
    """Java EventRuleValidator: a bool input must bound the reading to [0, 1]."""
    lo, hi = inp.get("valid_min"), inp.get("valid_max")
    return isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and lo >= 0 and hi <= 1


def check_units(rows: list, catalog_units: dict) -> list:
    """Return error strings for inputs whose unit doesn't match the catalog.
    Uses unit_normalise (Java UnitNotation rules) so % == percent, psi ≠ PSI.
    """
    errors: list = []
    for row in rows:
        event_id = row["event_id"]
        for inp in _all_inputs(row):
            sid = int(inp["signal_id"])
            rule_unit = inp.get("unit")
            cat_unit = catalog_units.get(sid)
            if cat_unit is None:
                errors.append(f"{event_id}: signal {sid} not in catalog")
            elif unit_normalise(cat_unit) is None and rule_unit == _BOOL_UNIT and _bool_range_ok(inp):
                # Java EventRuleValidator step 7 (BOOL_UNIT): a boolean input, unit "bool" exactly, range in [0, 1]
                continue
            elif unit_normalise(cat_unit) is None:
                # Java EventRuleValidator: EVENT_RULE_UNIT_MISSING (bool/enum/count/level or blank)
                errors.append(f"{event_id}: signal {sid} has no measurable unit in catalog ({cat_unit!r})")
            elif unit_normalise(rule_unit) is None or unit_normalise(cat_unit) != unit_normalise(rule_unit):
                errors.append(
                    f"{event_id}: signal {sid} unit mismatch "
                    f"(catalog={cat_unit!r}, row={rule_unit!r})"
                )
    return errors


def _diff_label(row: dict, existing) -> str:
    """'new', 'unchanged', or 'changed:<fields>'."""
    if existing is None:
        return "new"
    native = _to_native(dict(existing))
    changed = [k for k, v in row.items() if native.get(k) != v]
    extra = [f"-{k}" for k in native if k not in row]
    all_changed = changed + extra
    return f"changed:{','.join(all_changed)}" if all_changed else "unchanged"


def _only_enabled_differs(seed_row: dict, existing) -> bool:
    """Return True when the stored item and the seed row are identical apart from
    'enabled' (and 'rule_version').  Used to decide whether to bump rule_version
    so that an enable-only write clears the conditional put.
    """
    native = _to_native(dict(existing))
    skip = {"enabled", "rule_version"}
    for k, v in seed_row.items():
        if k in skip:
            continue
        if native.get(k) != v:
            return False
    for k in native:
        if k in skip:
            continue
        if k not in seed_row:
            return False
    return True


# CMS byte copy of AVX agents/supervisor/evt_codes.json (T4.3; parity checked by
# scripts/check-p0-sentence-copies.sh). A row whose alert_code is not in it is refused.
EVT_CODES_PATH = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..",
    "modules", "flink", "src", "main", "resources", "critical-events", "evt_codes.json",
))


def load_evt_codes(path=None) -> frozenset:
    """Load the CMS evt_codes.json copy as a set of codes. Raises if missing or malformed."""
    with open(path or EVT_CODES_PATH) as f:
        codes = json.load(f)
    if not isinstance(codes, list) or not all(isinstance(c, str) for c in codes):
        raise ValueError(f"{path or EVT_CODES_PATH}: expected a JSON list of strings")
    return frozenset(codes)


def check_alert_codes(rows: list, evt_codes: frozenset) -> list:
    """Return one error per row whose alert_code is absent or not in evt_codes."""
    return [
        f"{row.get('event_id')}: alert_code {row.get('alert_code')!r} is not in evt_codes.json"
        for row in rows
        if row.get("alert_code") not in evt_codes
    ]


def run(
    stage=None,
    region=_DEFAULT_REGION,
    apply=False,
    confirm_prod=None,
    base_session=None,
    rows=None,
    enable_ids=None,
    enable_all=False,
    disable_ids=None,
) -> int:
    """Run the seeder. Returns 0 on success, non-zero on error."""
    if rows is None:
        rows = ROWS
    if enable_ids is None:
        enable_ids = frozenset()
    if disable_ids is None:
        disable_ids = frozenset()

    print(
        f"=== seed_critical_events  PROVISIONAL_PENDING_T2_6={PROVISIONAL_PENDING_T2_6} ==="
    )
    print(f"    stage={stage}  region={region}  apply={apply}")
    print()

    # ── arg validation (before any AWS calls) ──
    if apply and not stage:
        print("ERROR: --apply requires --stage", file=sys.stderr)
        return 1
    if not stage:
        stage = "staging"
    if apply and stage in _PROD_STAGES and not confirm_prod:
        print("ERROR: --stage prod requires --confirm-prod <account-id>", file=sys.stderr)
        return 1

    rules_table_name = _RULES_TABLE_FMT.format(stage=stage)
    catalog_table_name = _CATALOG_TABLE_FMT.format(stage=stage)

    # ── enable validation (before any AWS calls) ──
    known_ids = frozenset(r["event_id"] for r in rows)
    unknown = (frozenset(enable_ids) | frozenset(disable_ids)) - known_ids
    if unknown:
        for uid in sorted(unknown):
            print(f"ERROR: unknown event_id: {uid!r}", file=sys.stderr)
        return 1
    conflict = frozenset(disable_ids) & (
        frozenset(enable_ids) | (enable_all_ids(rows) if enable_all else frozenset())
    )
    if conflict:
        for cid in sorted(conflict):
            print(f"ERROR: {cid!r} is named by both --disable and --enable/--enable-all",
                  file=sys.stderr)
        return 1
    if disable_ids and enable_all:
        # A --disable run writes only the rows it names; --enable-all names none.
        print("ERROR: --disable writes only the named rows; name rows to enable with --enable, "
              "not --enable-all", file=sys.stderr)
        return 1

    # ── alert_code check against the CMS evt_codes.json copy (before any AWS calls) ──
    # A --disable run writes only the named rows (W4), so the check covers only those: the emergency-off
    # path must not fail on an unrelated row's drifted code (security review t54 cycle 1 S2).
    try:
        evt_codes = load_evt_codes()
    except (OSError, ValueError) as exc:
        print(f"ERROR: evt_codes.json: {exc}", file=sys.stderr)
        return 1
    code_check_ids = (frozenset(disable_ids) | frozenset(enable_ids)) if disable_ids else None
    code_errors = check_alert_codes(
        [r for r in rows if code_check_ids is None or r["event_id"] in code_check_ids], evt_codes)
    if code_errors:
        print("ERROR: alert_code check failed — no rows written:", file=sys.stderr)
        for e in code_errors:
            print(f"  {e}", file=sys.stderr)
        return 1

    if base_session is None:
        base_session = boto3.Session(region_name=region)

    if apply:
        sts = base_session.client("sts", region_name=region)
        try:
            account_id = sts.get_caller_identity()["Account"]
        except Exception as exc:
            print(f"ERROR: get_caller_identity: {exc}", file=sys.stderr)
            return 1
        if stage in _PROD_STAGES and account_id != confirm_prod:
            print(
                f"ERROR: --confirm-prod {confirm_prod!r} != caller account {account_id!r}",
                file=sys.stderr,
            )
            return 1
        role_arn = build_seeder_role_arn(account_id, stage, region)
        try:
            creds = sts.assume_role(
                RoleArn=role_arn, RoleSessionName="seed-critical-events"
            )["Credentials"]
        except Exception as exc:
            print(f"ERROR: assume_role {role_arn}: {exc}", file=sys.stderr)
            return 1
        ddb_session = boto3.Session(
            aws_access_key_id=creds["AccessKeyId"],
            aws_secret_access_key=creds["SecretAccessKey"],
            aws_session_token=creds["SessionToken"],
            region_name=region,
        )
    else:
        ddb_session = base_session

    ddb = ddb_session.resource("dynamodb", region_name=region)
    rules_table = ddb.Table(rules_table_name)

    # ── scan existing rows ──
    try:
        existing_items = _scan_table(rules_table)
    except Exception as exc:
        print(f"ERROR: scan {rules_table_name}: {exc}", file=sys.stderr)
        return 1
    existing_by_id = {item["event_id"]: item for item in existing_items}

    # ── apply enable flags and version bumps ──
    # --enable-all is stage 1 only; stage 2a rows need --enable <event_id>.
    target_ids = frozenset(enable_ids) | (enable_all_ids(rows) if enable_all else frozenset())
    rows_by_id = {r["event_id"]: r for r in rows}
    # A --disable run writes ONLY the rows named on the command line (W4): an unnamed row with a
    # pending version bump would otherwise be written with its seed enabled=False.
    named_ids = (frozenset(disable_ids) | frozenset(enable_ids)) if disable_ids else None
    write_rows = []
    for row in rows:
        if named_ids is not None and row["event_id"] not in named_ids:
            continue
        r = dict(row)
        if row["event_id"] in target_ids:
            r["enabled"] = True
            existing_item = existing_by_id.get(row["event_id"])
            if existing_item is not None:
                stored_enabled = bool(_to_native(existing_item.get("enabled", False)))
                only_en = _only_enabled_differs(row, existing_item)
                if not stored_enabled and only_en:
                    # Enable-only write: bump version so conditional put clears
                    stored_ver = int(_to_native(existing_item.get("rule_version", 0)))
                    r["rule_version"] = stored_ver + 1
                elif stored_enabled and only_en:
                    # Row already enabled and otherwise identical: treat as unchanged
                    r["rule_version"] = int(_to_native(existing_item.get("rule_version", 0)))
        elif row["event_id"] in disable_ids:
            r["enabled"] = False
            existing_item = existing_by_id.get(row["event_id"])
            if existing_item is not None and _only_enabled_differs(row, existing_item):
                stored_enabled = bool(_to_native(existing_item.get("enabled", False)))
                stored_ver = int(_to_native(existing_item.get("rule_version", 0)))
                # Enabled stored row: bump so the conditional put clears. Already disabled:
                # keep the stored version so the row reads unchanged.
                r["rule_version"] = stored_ver + 1 if stored_enabled else stored_ver
        write_rows.append(r)

    for wr in write_rows:
        label = _diff_label(wr, existing_by_id.get(wr["event_id"]))
        # S10: for a changed row, refuse unless rule_version is strictly higher
        if label.startswith("changed:"):
            existing_item = existing_by_id.get(wr["event_id"])
            if existing_item is not None:
                stored_ver = int(_to_native(existing_item.get("rule_version", 0)))
                new_ver = int(wr.get("rule_version", 0))
                if new_ver <= stored_ver:
                    label = f"{label} [SKIP: rule_version={new_ver} not higher than stored={stored_ver}]"
        # Enable annotation for dry-run output
        orig_enabled = rows_by_id[wr["event_id"]].get("enabled", False)
        is_skip = "[SKIP:" in label
        enable_note = ""
        if wr.get("enabled") and not orig_enabled and not is_skip and label != "unchanged":
            enable_note = f"  enabled false->true  rule_version={wr['rule_version']}"
        elif not wr.get("enabled") and not is_skip:
            _ex = existing_by_id.get(wr["event_id"])
            if _ex is not None and bool(_to_native(_ex.get("enabled", False))):
                enable_note = "  WARN: enabled true->false"
        print(f"  [{label}] {wr['event_id']}{enable_note}")

    # Security review g6 cycle 2 W1: a write that would turn a stored enabled row off is refused unless that row is
    # named with --disable. Every seed row reads enabled=False, so an unnamed row whose seed version is above the
    # stored one would otherwise be written disabled (e.g. stage 1's P0 rows after a version bump).
    would_disable = []
    for wr in write_rows:
        _ex = existing_by_id.get(wr["event_id"])
        if (_ex is not None and bool(_to_native(_ex.get("enabled", False))) and not wr.get("enabled")
                and wr["event_id"] not in disable_ids
                and int(wr.get("rule_version", 0)) > int(_to_native(_ex.get("rule_version", 0)))):
            would_disable.append(wr["event_id"])

    if not apply:
        if would_disable:
            print()
            print("REFUSE on --apply: these stored enabled rows would be written disabled and are not named with "
                  "--disable: " + ", ".join(sorted(would_disable))
                  + ". Keep them on with --enable <id> (or --enable-all for stage 1).")
        print()
        print("Dry-run complete. Use --apply --stage STAGE to write.")
        return 0

    if would_disable:
        print("ERROR: refusing --apply, nothing written: these stored enabled rows would be written disabled and "
              "are not named with --disable: " + ", ".join(sorted(would_disable))
              + ". Keep them on with --enable <id> (or --enable-all for stage 1), or name them with --disable.",
              file=sys.stderr)
        return 1

    # ── unit check before any write ──
    catalog_table = ddb.Table(catalog_table_name)
    try:
        catalog_units = load_catalog_units(catalog_table)
    except Exception as exc:
        print(f"ERROR: scan {catalog_table_name}: {exc}", file=sys.stderr)
        return 1
    errors = check_units(write_rows, catalog_units)
    if errors:
        print("ERROR: unit check failed — no rows written:", file=sys.stderr)
        for e in errors:
            print(f"  {e}", file=sys.stderr)
        return 1

    # ── write rows ──
    written, skipped = 0, 0
    for row in write_rows:
        cond = Attr("event_id").not_exists() | Attr("rule_version").lt(row["rule_version"])
        try:
            rules_table.put_item(Item=_to_ddb(row), ConditionExpression=cond)
            print(f"  wrote {row['event_id']}")
            written += 1
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                print(f"  skipped {row['event_id']} (stored version is newer)")
                skipped += 1
            else:
                print(f"ERROR: put_item {row['event_id']}: {exc}", file=sys.stderr)
                return 1
    print(f"\nDone: {written} written, {skipped} skipped.")

    # ── --disable read-back (W3): a drifted stored row (differs from the seed at a version >= the
    # seed's) is skipped by S10 and the conditional put, so confirm every named row reads disabled ──
    still_enabled = []
    for eid in sorted(disable_ids):
        try:
            item = rules_table.get_item(Key={"event_id": eid}, ConsistentRead=True).get("Item")
        except Exception as exc:
            print(f"ERROR: --disable read-back get_item {eid}: {exc}", file=sys.stderr)
            return 1
        if item is not None and bool(_to_native(item.get("enabled", False))):
            still_enabled.append((eid, int(_to_native(item.get("rule_version", 0)))))
    if still_enabled:
        for eid, ver in still_enabled:
            print(
                f"ERROR: --disable {eid}: stored row is still enabled (rule_version={ver}). It differs "
                "from the seed at a version not below the seed's, so it was not overwritten; "
                "disable it by hand or bump the seed rule_version above the stored one.",
                file=sys.stderr,
            )
        return 1
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--stage", default=None)
    p.add_argument("--region", default=_DEFAULT_REGION)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--confirm-prod", metavar="ACCOUNT_ID", dest="confirm_prod")
    p.add_argument("--export", metavar="PATH")
    p.add_argument(
        "--enable", action="append", metavar="EVENT_ID", dest="enable_ids", default=None,
        help="enable a specific event (repeatable)",
    )
    p.add_argument(
        "--enable-all", action="store_true", dest="enable_all",
        help="enable the stage 1 events only (stage 2a events need --enable EVENT_ID)",
    )
    p.add_argument(
        "--disable", action="append", metavar="EVENT_ID", dest="disable_ids", default=None,
        help="disable a specific event (repeatable)",
    )
    args = p.parse_args(argv)

    if args.export:
        if args.enable_ids or args.enable_all or args.disable_ids:
            print(
                "ERROR: --export cannot be combined with --enable, --enable-all or --disable",
                file=sys.stderr,
            )
            return 1
        export_rows(args.export)
        print(f"Exported {len(ROWS)} rows to {args.export}")
        return 0

    return run(
        stage=args.stage,
        region=args.region,
        apply=args.apply,
        confirm_prod=args.confirm_prod,
        enable_ids=frozenset(args.enable_ids) if args.enable_ids else frozenset(),
        enable_all=args.enable_all,
        disable_ids=frozenset(args.disable_ids) if args.disable_ids else frozenset(),
    )


if __name__ == "__main__":
    sys.exit(main())
