#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Generate deterministic replay fixtures for Flink critical-events tests (T1.4).

Each profile produces one JSONL file (one telemetry record per line, keys sorted) and one
manifest JSON with seed, scenario, reading_interval_ms, record_count, and degradation rates.

Usage::

    python3 scripts/gen_critical_event_replay_fixtures.py                 # all profiles
    python3 scripts/gen_critical_event_replay_fixtures.py --profiles tire_slow_leak,tire_blowout
    python3 scripts/gen_critical_event_replay_fixtures.py --out /tmp/fixtures

Spec: ``.kiro/specs/2026-12-08-critical-events-engine/`` task T1.4.
"""
from __future__ import annotations

import os
import sys

if __name__ == "__main__":
    os.environ.setdefault("PYTHONHASHSEED", "0")
    if os.environ.get("PYTHONHASHSEED") == "0" and not os.environ.get("_CE_REPLAY_HASHSEED_APPLIED"):
        os.environ["_CE_REPLAY_HASHSEED_APPLIED"] = "1"
        os.execvpe(sys.executable, [sys.executable, *sys.argv], os.environ)

import argparse
import gzip
import importlib.util
import json
import random
import unittest.mock
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SIMULATOR_PATH = _REPO_ROOT / "services" / "simulation" / "realtime_telemetry_simulator.py"
_DEFAULT_OUT_DIR = (
    _REPO_ROOT / "modules" / "flink" / "src" / "test" / "resources" / "critical-events" / "replay"
)
_READING_INTERVAL_MS = 15_000  # 15 s of car time per reading

# --- Location key filtering ------------------------------------------------

_LOC_EXACT = frozenset({"lat", "lng", "lon", "latitude", "longitude", "heading"})
_LOC_SUBSTR = ("location", "gps", "geo")


def _is_location_key(k: str) -> bool:
    kl = k.lower()
    return kl in _LOC_EXACT or any(s in kl for s in _LOC_SUBSTR)


def _strip_location(obj: Any) -> tuple[Any, list[str]]:
    """Return (stripped_obj, removed_keys) recursively."""
    removed: list[str] = []
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if _is_location_key(k):
                removed.append(k)
            else:
                stripped_v, child_removed = _strip_location(v)
                out[k] = stripped_v
                removed.extend(child_removed)
        return out, removed
    if isinstance(obj, list):
        out_list = []
        for item in obj:
            stripped_item, child_removed = _strip_location(item)
            out_list.append(stripped_item)
            removed.extend(child_removed)
        return out_list, removed
    return obj, removed

# --- Simulator loading (mirrors gen_meridian_telemetry_fixture.py) ----------

def _load_simulator_module():
    boto3_mock = unittest.mock.MagicMock()
    with unittest.mock.patch.dict(
        "sys.modules",
        {"boto3": boto3_mock, "boto3.session": boto3_mock.session},
    ):
        spec = importlib.util.spec_from_file_location(
            "realtime_telemetry_simulator", _SIMULATOR_PATH
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot load {_SIMULATOR_PATH}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


_VEHICLE_ID = "REPLAY-FIXTURE-00001"
_VEHICLE = {"vehicleId": _VEHICLE_ID, "model": "Meridian ICE", "is_ev": False}


def _build_sim(mod, *, scenario_flags: dict) -> Any:
    """Build a RealtimeTelemetrySimulator bypassing __init__ (no AWS calls)."""
    sim = object.__new__(mod.RealtimeTelemetrySimulator)
    sim.route_length = 60  # Enough for one full trip of 52+ readings
    sim.city_lat = 47.6062
    sim.city_lng = -122.3321
    sim.telemetry_interval = 15
    sim.profile_name = "default"
    sim.region = "us-west-2"
    sim.trip_miles = None
    sim.min_soc = None
    sim.start_soc = None
    sim.charge_plan = None
    sim.current_city = "SEATTLE"
    sim.degradation_targets = {}
    sim.random_maintenance_rate = 0.0
    sim.force_tire_blowout = scenario_flags.get("force_tire_blowout", False)
    sim.force_engine_overheat = scenario_flags.get("force_engine_overheat", False)
    sim.force_battery_critical = False
    sim.force_brake_failure = False
    sim.force_oil_pressure_low = False
    sim.force_hv_battery_degradation = False
    sim.force_safety_event = None
    sim.safety_rate = 0.0  # No forced safety events in replay fixtures
    sim.progressive_degradation = True
    sim.tire_slow_leak = scenario_flags.get("tire_slow_leak", False)
    sim.tire_pressure_imbalance = False
    sim.tire_fast_leak = scenario_flags.get("tire_fast_leak", False)
    sim.tire_gradual_leak = scenario_flags.get("tire_gradual_leak", False)
    sim.tire_overheat = scenario_flags.get("tire_overheat", False)
    sim.drivers_loaded = True
    sim.real_drivers = [
        {"driverId": "DRV-REPLAY-001", "name": "Replay Driver",
         "assignedVehicleId": _VEHICLE_ID, "status": "active", "hireDate": "2020-01-01"}
    ]
    sim.driver_selection_mode = "assigned"
    sim.specific_driver_id = None
    sim.HARD_BRAKING_THRESHOLD = 8.0
    sim.RAPID_ACCELERATION_THRESHOLD = 4.0
    sim.ENGINE_CRITICAL_TEMP = 240
    return sim

# --- Profile definitions ---------------------------------------------------

# normal_00..04: cold engine start (engine_temp_base = 70.0)
# normal_05..09: include a parked period (5 parked readings at reading 20)
# normal_10..19: standard

# Scenario profiles: 10 min = 40 readings each
#   tire_slow_leak  — slow leak from reading 0
#   tire_blowout    — normal for readings 0-4, blowout activated at reading 5
#   engine_overheat — normal for readings 0-4, overheat activated at reading 5

_NORMAL_READINGS = 52   # ~13 min of car time
_SCENARIO_READINGS = 40 # ~10 min of car time
_PARKED_AT = 20         # parked period starts after 20 driving readings
_PARKED_COUNT = 5       # number of parked (engine-off) readings

_PROFILE_SPECS: dict[str, dict] = {}

for _i in range(20):
    _name = f"normal_{_i:02d}"
    _PROFILE_SPECS[_name] = {
        "seed": _i,
        "scenario": "normal",
        "scenario_flags": {},
        "num_readings": _NORMAL_READINGS,
        "cold_engine": _i < 5,
        "parked_at": _PARKED_AT if 5 <= _i < 10 else None,
        "parked_count": _PARKED_COUNT,
        "activate_at": None,  # reading index at which to activate scenario flags
        "activate_flags": {},
    }

_PROFILE_SPECS["tire_slow_leak"] = {
    "seed": 100,
    "scenario": "tire_slow_leak",
    "scenario_flags": {"tire_slow_leak": True},
    "num_readings": _SCENARIO_READINGS,
    "cold_engine": False,
    "parked_at": None,
    "parked_count": 0,
    "activate_at": 0,  # active from start
    "activate_flags": {"tire_slow_leak": True},
}

_PROFILE_SPECS["tire_blowout"] = {
    "seed": 101,
    "scenario": "tire_blowout",
    "scenario_flags": {},  # start normal; activate flags after a few readings
    "num_readings": _SCENARIO_READINGS,
    "cold_engine": False,
    "parked_at": None,
    "parked_count": 0,
    "activate_at": 5,  # 5 readings normal, then blowout (after ~1.25 min)
    "activate_flags": {"force_tire_blowout": True},
}

_PROFILE_SPECS["engine_overheat"] = {
    "seed": 102,
    "scenario": "engine_overheat",
    "scenario_flags": {},  # start normal; activate after a few readings
    "num_readings": _SCENARIO_READINGS,
    "cold_engine": False,
    "parked_at": None,
    "parked_count": 0,
    "activate_at": 5,  # 5 readings normal, then overheat (after ~1.25 min)
    "activate_flags": {"force_engine_overheat": True},
}

_ALL_PROFILE_NAMES = list(_PROFILE_SPECS.keys())

# ---------------------------------------------------------------------------
# T3.5 — four-variant profiles (FWE-shaped / MQTT-shaped × with/without wheel temps)
# ---------------------------------------------------------------------------

_T35_VARIANTS = ("fwe", "fwe_no_wt", "mqtt", "mqtt_no_wt")

# Per-wheel temperature keys by shape
_FWE_WHEEL_TEMP_KEYS = frozenset({"tire_temp_fl", "tire_temp_fr", "tire_temp_rl", "tire_temp_rr"})
_MQTT_WHEEL_TEMP_KEYS = frozenset({"tpmsFlTemp", "tpmsFrTemp", "tpmsRlTemp", "tpmsRrTemp"})

# FW shape: simulated cloud upload latency added to simulator car time → receive timestamp.
# signalTimes and vehicleTime carry the original car time so RecordReader tests can confirm
# that per-field car time comes from signalTimes, not from timestamp (receive time).
_FW_RECEIVE_OFFSET_MS = 5_000

# Catalog signal names emitted for tire/coolant signals in the FW processor output shape.
# tire_temp_max (ID 211) is kept: the default FWE campaign collects signal 211 (Vehicle.CMS.Chassis.Tire.TemperatureMax) and the
# FW processor writes it as json_field 'tire_temp_max' (deployment/scripts/_lib/d8_signals.py), so an FWE car
# without per-wheel temperatures still runs tire overheating's car_wide form.
_FW_PRESSURE_FIELDS = frozenset({"tire_pressure_fl", "tire_pressure_fr",
                                   "tire_pressure_rl", "tire_pressure_rr"})
_FW_TEMP_WHEEL_FIELDS = frozenset({"tire_temp_fl", "tire_temp_fr",
                                    "tire_temp_rl", "tire_temp_rr"})
_FW_COOLANT_FIELD = "coolant_temp"
_FW_TEMP_MAX_FIELD = "tire_temp_max"


def _to_fw_shape(record: dict, *, with_wheel_temps: bool) -> dict:
    """Reshape a simulator record into FW processor output shape (W12).

    Emits: vehicleId, timestamp (receive = car_time + _FW_RECEIVE_OFFSET_MS),
    vehicleTime (= car sample time), signalTimes (field → sample time), plus
    FW catalog field names for tire pressures, coolant, and optionally per-wheel
    temperatures, and tire_temp_max.  MQTT aliases (tpms*Press, tpms*Temp) and all
    other simulator-only fields are omitted.
    """
    car_time = record["timestamp"]
    receive_time = car_time + _FW_RECEIVE_OFFSET_MS
    signal_fields = set(_FW_PRESSURE_FIELDS)
    if with_wheel_temps:
        signal_fields |= _FW_TEMP_WHEEL_FIELDS
    if _FW_COOLANT_FIELD in record:
        signal_fields.add(_FW_COOLANT_FIELD)
    if _FW_TEMP_MAX_FIELD in record:
        signal_fields.add(_FW_TEMP_MAX_FIELD)

    out: dict = {"vehicleId": record["vehicleId"], "timestamp": receive_time}
    signal_times: dict = {}
    for field in sorted(signal_fields):
        v = record.get(field)
        if v is not None:
            out[field] = v
            signal_times[field] = car_time
    if signal_times:
        out["vehicleTime"] = car_time
        out["signalTimes"] = signal_times
    return out


def _apply_variant(records: list[dict], variant: str) -> list[dict]:
    """Return a copy of records reshaped or filtered per variant.

    fwe        : FW processor output shape, with per-wheel tire temps.
    fwe_no_wt  : FW processor output shape, without per-wheel tire temps.
    mqtt       : simulator shape, keep tpms*Temp, drop tire_temp_fl..rr.
    mqtt_no_wt : simulator shape, drop all per-wheel temps.
    """
    if variant == "fwe":
        return [_to_fw_shape(r, with_wheel_temps=True) for r in records]
    elif variant == "fwe_no_wt":
        return [_to_fw_shape(r, with_wheel_temps=False) for r in records]
    elif variant == "mqtt":
        drop = _FWE_WHEEL_TEMP_KEYS
    elif variant == "mqtt_no_wt":
        drop = _FWE_WHEEL_TEMP_KEYS | _MQTT_WHEEL_TEMP_KEYS
    else:
        raise ValueError(f"Unknown variant: {variant!r}")
    return [{k: v for k, v in r.items() if k not in drop} for r in records]


# T3.5 base profile specs (seeds chosen to avoid T1.4 seeds 0-102)
_T35_BASE_SPECS: dict[str, dict] = {
    "tire_fast_leak": {
        "seed": 200,
        "scenario": "tire_fast_leak",
        "scenario_flags": {"tire_fast_leak": True},
        "num_readings": _SCENARIO_READINGS,
        "cold_engine": False,
        "parked_at": None,
        "parked_count": 0,
        "activate_at": 0,
        "activate_flags": {"tire_fast_leak": True},
    },
    "tire_gradual_leak": {
        "seed": 201,
        "scenario": "tire_gradual_leak",
        "scenario_flags": {"tire_gradual_leak": True},
        "num_readings": _SCENARIO_READINGS,
        "cold_engine": False,
        "parked_at": None,
        "parked_count": 0,
        "activate_at": 0,
        "activate_flags": {"tire_gradual_leak": True},
    },
    # engine_overheat replaces T1.4's (same seed=102; now has coherent coolant from T2.4).
    # T5.1 (prompt 118): 40 readings activated at reading 5 overheated a cold engine (74 -> 206 F, never past the
    # 230 F floor), which is a cold start, not an overheat. Now: 25 min of warm-up driving (coolant ~185 F), then
    # 15 min of overheat (2.5-4.0 F per 15 s tick, capped at 280 F by the simulator).
    "engine_overheat": {
        "seed": 102,
        "scenario": "engine_overheat",
        "scenario_flags": {},
        "num_readings": 160,
        "cold_engine": False,
        "parked_at": None,
        "parked_count": 0,
        "activate_at": 100,
        "activate_flags": {"force_engine_overheat": True},
    },
    "tire_overheat": {
        "seed": 203,
        "scenario": "tire_overheat",
        "scenario_flags": {"tire_overheat": True},
        "num_readings": _SCENARIO_READINGS,
        "cold_engine": False,
        "parked_at": None,
        "parked_count": 0,
        "activate_at": 0,
        "activate_flags": {"tire_overheat": True},
    },
}
# Add all 20 normal drives with the same specs as T1.4 (regenerated with smoothed tire temps)
for _ni in range(20):
    _T35_BASE_SPECS[f"normal_{_ni:02d}"] = dict(_PROFILE_SPECS[f"normal_{_ni:02d}"])

# Build the full T3.5 profile spec map: "{base}_{variant}" → spec+variant
_T35_PROFILE_SPECS: dict[str, dict] = {}
for _base, _spec in _T35_BASE_SPECS.items():
    for _v in _T35_VARIANTS:
        _key = f"{_base}_{_v}"
        _T35_PROFILE_SPECS[_key] = {**_spec, "variant": _v, "base_profile": _base}

_ALL_T35_PROFILE_NAMES = list(_T35_PROFILE_SPECS.keys())

# ---------------------------------------------------------------------------
# Critical events stage 2a (spec 2026-12-10-critical-events-stage-2 T1.4 + T3.8): positive
# fixtures from the simulator's 2a scenarios and quiet near-miss fixtures. Added to _PROFILE_SPECS
# after _ALL_PROFILE_NAMES, so a run without --profiles still writes only stage 1's set; generate
# these with --profiles <names>. Each is "<base>_mqtt" (simulator record shape) and/or "<base>_fwe"
# (FW processor output shape: catalog json fields, numeric ignition, vehicleTime + signalTimes).
# Location keys are stripped like every fixture: the replay test supplies a synthetic position
# for the known-place check (manifest "known_place").
# ---------------------------------------------------------------------------

_CE2A_VEHICLES = {
    "ICE": {"vehicleId": _VEHICLE_ID, "model": "Meridian ICE", "fuelType": "gasoline"},
    "EV": {"vehicleId": _VEHICLE_ID, "model": "Meridian EV", "fuelType": "electric"},
}

# Catalog json fields of the stage 2a inputs (signal_catalog_seed.json): 12 V 45, oil 55, RPM 56,
# fuel 59, ignition 60, transmission 64, speed 66, hazards 139, motor 255, SOC 276, battery 278/279.
_CE2A_FW_FIELDS = frozenset({
    "batteryVoltage", "oilPressure", "engineRPM", "fuelLevel", "ignitionOn", "trans_temp", "speed",
    "hazard_on", "ev_motor_temp", "ev_soc", "ev_battery_temp", "ev_battery_temp_max",
})
_CE2A_FW_STAGE1_FIELDS = _FW_PRESSURE_FIELDS | _FW_TEMP_WHEEL_FIELDS | {_FW_COOLANT_FIELD, _FW_TEMP_MAX_FIELD}


def _ce2a_to_fw(record: dict) -> dict:
    """FW processor output shape for a stage 2a record: catalog fields only, booleans as 0/1."""
    car_time = record["timestamp"]
    out: dict = {"vehicleId": record["vehicleId"], "timestamp": car_time + _FW_RECEIVE_OFFSET_MS}
    signal_times: dict = {}
    for field in sorted(_CE2A_FW_FIELDS | _CE2A_FW_STAGE1_FIELDS):
        v = record.get(field)
        if v is None:
            continue
        out[field] = int(v) if isinstance(v, bool) else v
        signal_times[field] = car_time
    out["vehicleTime"] = car_time
    out["signalTimes"] = signal_times
    return out


def _ce2a_shape(records: list[dict], variant: str) -> list[dict]:
    if variant == "fwe":
        return [_ce2a_to_fw(r) for r in records]
    if variant == "mqtt":
        return [{k: v for k, v in r.items() if k not in _FWE_WHEEL_TEMP_KEYS} for r in records]
    raise ValueError(f"Unknown stage 2a variant: {variant!r}")


def _set(rec: dict, keys: tuple, value) -> None:
    for k in keys:
        rec[k] = value


# Quiet modifiers: overwrite one signal family on a normal drive with a steady, physically
# plausible trace. rng is the profile's own random.Random(seed); i is the reading index.
_TIRE_P = (("tire_pressure_fl", "tpmsFlPress"), ("tire_pressure_fr", "tpmsFrPress"),
           ("tire_pressure_rl", "tpmsRlPress"), ("tire_pressure_rr", "tpmsRrPress"))
_TIRE_T = (("tire_temp_fl", "tpmsFlTemp"), ("tire_temp_fr", "tpmsFrTemp"),
           ("tire_temp_rl", "tpmsRlTemp"), ("tire_temp_rr", "tpmsRrTemp"))


def _quiet_hot_engine(rec: dict, i: int, rng: random.Random) -> None:
    # 233 °F (111.7 °C) +/- 0.8 °F: hot and steady (towing uphill), no 60 s rise.
    _set(rec, ("coolant_temp", "coolantTemp", "engineTemp"), round(233.0 + rng.uniform(-0.8, 0.8), 1))


def _quiet_hot_tires_steady(rec: dict, i: int, rng: random.Random) -> None:
    # Hot after highway driving: 168-172 °F (76-78 °C), hot pressure 36.0 +/- 0.05 PSI, no drop.
    temps = []
    for (fwe, mqtt), base in zip(_TIRE_T, (171.0, 170.5, 169.0, 168.5)):
        t = round(base + rng.uniform(-0.5, 0.5))
        temps.append(t)
        _set(rec, (fwe, mqtt), t)
    _set(rec, ("tire_temp_max", "tireTempMaxExp"), max(temps))
    for fwe, mqtt in _TIRE_P:
        _set(rec, (fwe, mqtt), round(36.0 + rng.uniform(-0.05, 0.05), 2))


def _quiet_cool_tire_slow_drop(rec: dict, i: int, rng: random.Random) -> None:
    # Cool tires (84-86 °F); FL loses 0.5 PSI/min (3.4 kPa/min, inside the 2-5 kPa/min band).
    temps = []
    for fwe, mqtt in _TIRE_T:
        t = round(85.0 + rng.uniform(-1.0, 1.0))
        temps.append(t)
        _set(rec, (fwe, mqtt), t)
    _set(rec, ("tire_temp_max", "tireTempMaxExp"), max(temps))
    per_reading = 0.5 * _READING_INTERVAL_MS / 60_000.0
    for n, (fwe, mqtt) in enumerate(_TIRE_P):
        p = 35.0 - per_reading * i if n == 0 else 35.0
        _set(rec, (fwe, mqtt), round(p + rng.uniform(-0.03, 0.03), 2))


def _quiet_12v_steady_driving(rec: dict, i: int, rng: random.Random) -> None:
    # Weak alternator output held at 12.2 V +/- 0.02 V while driving: low, but not falling below 12.0.
    rec["batteryVoltage"] = round(12.2 + rng.uniform(-0.02, 0.02), 2)


def _quiet_soc_4pct_moving(rec: dict, i: int, rng: random.Random) -> None:
    # EV creeping in city traffic at 4.6 % falling 0.12 %/min: ends near 4.0 %, never at 3 %.
    soc = round(4.6 - 0.12 * i * _READING_INTERVAL_MS / 60_000.0, 2)
    _set(rec, ("soc", "socCurrent", "battSOC", "fuelLevel", "ev_soc"), soc)


_CE2A_QUIET_MODIFIERS = {
    "hot_engine": _quiet_hot_engine,
    "hot_tires_steady": _quiet_hot_tires_steady,
    "cool_tire_slow_drop": _quiet_cool_tire_slow_drop,
    "12v_steady_driving": _quiet_12v_steady_driving,
    "soc_4pct_moving": _quiet_soc_4pct_moving,
}

_PARKED_INTERVAL_MS = 60_000  # a parked FWE car's idle upload, 1 per minute (max_interval_ms 900 000)


def _generate_ce2a_profile(mod, spec: dict) -> list[dict]:
    """Stage 2a records: a simulator drive (scenario or normal + quiet modifier) or a parked run."""
    seed = spec["seed"]
    vehicle = dict(_CE2A_VEHICLES[spec["powertrain"]])
    random.seed(seed)
    rng = random.Random(seed)
    vs = mod.VehicleState(_VEHICLE_ID, seed)
    if spec.get("parked"):
        # Parked FWE frames as PresenceLoop.idle_emit builds them: 12 V via the simulator's own
        # _parked_12v (11.5 V for dead_12v_parked), ignition 0, fuel level; no motion signals.
        vs.critical_scenario = spec.get("critical_scenario")
        t0 = 1_796_688_000_000  # 2026-12-08T00:00:00Z, the drives' first car time
        out = []
        for i in range(spec["num_readings"]):
            out.append({"vehicleId": _VEHICLE_ID, "timestamp": t0 + i * _PARKED_INTERVAL_MS,
                        "batteryVoltage": mod._parked_12v(vs), "ignitionOn": 0,
                        "fuelLevel": round(vs.fuel_level, 1)})
        return out

    sim = _build_sim(mod, scenario_flags={})
    sim.critical_scenario = spec.get("critical_scenario")
    sim.depot_lat = None
    sim.depot_lon = None
    sim.apply_forced_alert_params(vs)
    modifier = _CE2A_QUIET_MODIFIERS.get(spec.get("quiet_modifier"))

    from datetime import datetime, timezone
    _FIXED_NOW = datetime(2026, 12, 8, 0, 0, 0, tzinfo=timezone.utc)
    _OrigDatetime = mod.datetime  # type: ignore[attr-defined]

    class _FixedDatetime(_OrigDatetime):  # type: ignore[misc]
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return _FIXED_NOW

    mod.datetime = _FixedDatetime  # type: ignore[attr-defined]
    records: list[dict] = []
    try:
        for i in range(spec["num_readings"]):
            record = sim.generate_telemetry_data(vehicle, vs, parked=False)
            vs.last_timestamp = record["timestamp"]
            for _wh in ("fl", "fr", "rl", "rr"):
                record[f"tire_temp_{_wh}"] = round(getattr(vs, f"tire_temp_{_wh}"))
            if modifier is not None:
                modifier(record, i, rng)
            stripped, _ = _strip_location(record)
            records.append(stripped)
    finally:
        mod.datetime = _OrigDatetime  # type: ignore[attr-defined]
    return records


# base -> (seed, powertrain, readings, variants, scenario | quiet modifier, expectation)
# expect_once: the alert code that must notify exactly once. expect_none: codes that must not notify.
_CE2A_BASES: dict[str, dict] = {
    # T3.8 positives (one per 2a event and form)
    "ce2a_oil_pressure_lost": {"seed": 300, "powertrain": "ICE", "num_readings": 20,
                               "variants": ("mqtt",),  # decision 21: MQTT only
                               "critical_scenario": "oil_pressure_lost", "expect_once": "EVT_OIL_PRESSURE_LOST"},
    "ce2a_charging_system_failed": {"seed": 301, "powertrain": "ICE", "num_readings": 40,
                                    "critical_scenario": "charging_system_failed",
                                    "expect_once": "EVT_CHARGING_FAILED"},
    "ce2a_ev_battery_heating_fast": {"seed": 302, "powertrain": "EV", "num_readings": 60,
                                     "critical_scenario": "ev_battery_heating_fast",
                                     "expect_once": "EVT_BATTERY_HEATING_FAST"},
    "ce2a_drive_overheat_motor": {"seed": 303, "powertrain": "EV", "num_readings": 60,
                                  "critical_scenario": "motor_overheat", "expect_once": "EVT_DRIVE_OVERHEAT"},
    "ce2a_drive_overheat_transmission": {"seed": 304, "powertrain": "ICE", "num_readings": 60,
                                         "critical_scenario": "transmission_overheat",
                                         "expect_once": "EVT_DRIVE_OVERHEAT"},
    "ce2a_stranded": {"seed": 305, "powertrain": "ICE", "num_readings": 40,
                      "critical_scenario": "stranded_hazards", "known_place": "outside_depot",
                      "expect_once": "EVT_STRANDED"},
    "ce2a_running_dry_fuel": {"seed": 306, "powertrain": "ICE", "num_readings": 40,
                              "variants": ("mqtt",),  # decision 21: MQTT only
                              "critical_scenario": "running_dry_fuel", "expect_once": "EVT_RUNNING_DRY"},
    "ce2a_running_dry_soc": {"seed": 307, "powertrain": "EV", "num_readings": 40,
                             "critical_scenario": "running_dry_soc", "expect_once": "EVT_RUNNING_DRY"},
    # CAN path only (decision 13): FWE shape, parked idle frames, 40 min at 11.5 V.
    "ce2a_dead_12v_parked": {"seed": 308, "powertrain": "ICE", "num_readings": 41, "parked": True,
                             "variants": ("fwe",), "critical_scenario": "dead_12v_parked",
                             "expect_once": "EVT_12V_LOW_PARKED"},
    # T1.4 quiet near-misses
    "ce2a_quiet_hot_engine": {"seed": 320, "powertrain": "ICE", "num_readings": 40,
                              "quiet_modifier": "hot_engine",
                              "expect_none": ["EVT_ENGINE_OVERHEAT_FAST", "EVT_DRIVE_OVERHEAT"]},
    "ce2a_quiet_hot_tires_steady": {"seed": 321, "powertrain": "ICE", "num_readings": 40,
                                    "quiet_modifier": "hot_tires_steady",
                                    "expect_none": ["EVT_TIRE_OVERHEAT", "EVT_TIRE_FAST_LEAK"]},
    "ce2a_quiet_cool_tire_slow_drop": {"seed": 322, "powertrain": "ICE", "num_readings": 40,
                                       "quiet_modifier": "cool_tire_slow_drop",
                                       "expect_none": ["EVT_TIRE_FAST_LEAK", "EVT_TIRE_OVERHEAT"]},
    "ce2a_quiet_stranded_depot": {"seed": 323, "powertrain": "ICE", "num_readings": 40,
                                  "critical_scenario": "stranded_hazards_depot", "known_place": "inside_depot",
                                  "expect_none": ["EVT_STRANDED"]},
    "ce2a_quiet_12v_steady_driving": {"seed": 324, "powertrain": "ICE", "num_readings": 40,
                                      "quiet_modifier": "12v_steady_driving",
                                      "expect_none": ["EVT_CHARGING_FAILED", "EVT_12V_LOW_PARKED"]},
    "ce2a_quiet_soc_4pct_moving": {"seed": 325, "powertrain": "EV", "num_readings": 20,
                                   "quiet_modifier": "soc_4pct_moving", "expect_none": ["EVT_RUNNING_DRY"]},
    # A 20 min stop at 11.5 V: shorter than dead_12v_parked's 30 min hold.
    "ce2a_quiet_12v_low_short_park": {"seed": 326, "powertrain": "ICE", "num_readings": 21, "parked": True,
                                      "variants": ("fwe",), "critical_scenario": "dead_12v_parked",
                                      "expect_none": ["EVT_12V_LOW_PARKED"]},
}

for _base, _b in _CE2A_BASES.items():
    for _v in _b.get("variants", ("mqtt", "fwe")):
        _PROFILE_SPECS[f"{_base}_{_v}"] = {
            **{k: v for k, v in _b.items() if k != "variants"},
            "scenario": _b.get("critical_scenario") or f"quiet_{_b['quiet_modifier']}",
            "variant": _v, "base_profile": _base, "ce2a": True,
            "reading_interval_ms": _PARKED_INTERVAL_MS if _b.get("parked") else _READING_INTERVAL_MS,
        }

# ---------------------------------------------------------------------------
# Critical events stage 2b (spec 2026-12-10-critical-events-stage-2 T7.4, D6): FWE-shaped car-trigger fixtures.
# A car's stream as FWTelemetryProcessor emits it: the 15 s background feed (scalars + vehicleTime + signalTimes,
# timestamp = receive time = car time + _FW_RECEIVE_OFFSET_MS) and, in receive-time order, the car-trigger record(s):
# same shape plus campaignSyncId "cms-critical-<event>" and samples {json_field: [{"t", "v"}, ...]} (car-time order,
# each scalar = the field's newest sample). VSS units throughout (kPa, km/h, Celsius, g, bool 0/1): the processor
# converts with toVssUnits before writing both, so every ce2b manifest says "units": "vss".
# Upload content is the car model of deployment/scripts/tests/test_car_trigger_confirmable.py (imported by path:
# _stream keep rule, _upload = last maxSampleCount per input at trigger + P) over the compiled campaigns
# (compile_critical_campaigns.compile_rows(seed_critical_events.ROWS, ...), as that file's `compiled` fixture).
# Generate with --profiles <names>; a run without --profiles still writes only stage 1's set.
# ---------------------------------------------------------------------------

_CE2B_T0 = 1_796_688_000_000  # 2026-12-08T00:00:00Z: epoch-aligned for every window period the rows use
_CE2B_UPLOAD_RECEIVE_MS = 800  # upload receive time = upload car time + 800 ms
_CE2B_JITTER_MS = 5
_CE2B_AFTER_MS = 120_000  # feed keeps running ~2 min after the trigger
_CE2B_FEED_PHASE_MS = 250  # feed readings at 250 + 15 000 k ms, off the sample instants

# Catalog json fields (deployment/scripts/signal_catalog_seed.json; the FWE names the ce2a fixtures use).
_CE2B_FIELDS = {45: "batteryVoltage", 56: "engineRPM", 60: "ignitionOn", 64: "trans_temp", 66: "speed",
                196: "tire_pressure_fl", 199: "tire_pressure_fr", 202: "tire_pressure_rl", 205: "tire_pressure_rr",
                1401: "wheel_vibration", 1407: "crash_detected"}
_CE2B_BOOL = frozenset({60, 1407})
# Background feed values (VSS units) per powertrain; a scenario overrides per signal.
_CE2B_FEED = {
    "ICE": {66: 60.0, 56: 2000.0, 60: 1.0, 45: 14.1, 64: 85.0, 196: 240.0, 199: 240.0, 202: 240.0, 205: 240.0,
            1401: 0.2, 1407: 0.0},
}

_MIRROR_PATH = _REPO_ROOT / "deployment" / "scripts" / "tests" / "test_car_trigger_confirmable.py"
_MIRROR = None


def _mirror():
    """test_car_trigger_confirmable.py loaded by path (it puts deployment/scripts on sys.path itself)."""
    global _MIRROR
    if _MIRROR is None:
        spec = importlib.util.spec_from_file_location("_ce2b_car_mirror", _MIRROR_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _MIRROR = mod
    return _MIRROR


def _ce2b_compiled() -> tuple[dict, dict, dict]:
    """(campaigns by name, DBC frame cycles, rows by event_id), as the mirror's `compiled` fixture builds them."""
    m = _mirror()
    cc, seed = m.cc, m.seed_critical_events
    catalog = cc.load_catalog()
    frames = cc.load_frame_cycles(catalog)
    campaigns, _skips, refusals = cc.compile_rows(seed.ROWS, cc.load_model_signals(catalog),
                                                  cc.catalog_index(catalog), frames)
    if refusals:
        raise RuntimeError(f"compile_rows refused rows: {refusals}")
    out: dict = {}
    for c in campaigns:
        out.setdefault(c["campaignName"], c)
    return out, frames, {r["event_id"]: r for r in seed.ROWS}


def _ce2b_conditions(row: dict) -> list[str]:
    if row.get("any_of"):
        return [a["condition"] for a in row["any_of"]]
    return [row["condition"]]


def _ce2b_valid(row: dict) -> dict:
    inputs = list(row.get("inputs") or [])
    for alt in row.get("any_of") or []:
        inputs += alt.get("inputs") or []
    return {int(i["signal_id"]): (i["valid_min"], i["valid_max"]) for i in inputs}


def _ce2b_first_true(row: dict, readings: list) -> int | None:
    """Car time of the first reading after which a cloud condition is TRUE (the mirror's Evaluator, valid range
    filter first, each alternative separately); None if never."""
    m = _mirror()
    ranges = _ce2b_valid(row)
    valid = [r for r in sorted(readings) if r[1] in ranges and ranges[r[1]][0] <= r[2] <= ranges[r[1]][1]]
    best = None
    for cond in _ce2b_conditions(row):
        ev = m.Evaluator(cond)
        for r in valid:
            if ev.step(*r) is True:
                best = r[0] if best is None else min(best, r[0])
                break
    return best


def _ce2b_step(o, before, after):
    return lambda t: after if t >= o else before


def _sc_crash(o):
    s = _mirror()._crash(o)  # latch held from o, 60 km/h to rest over 5 s, then parked at 0
    return {**s, 56: lambda t: 2000.0 if t < o else 800.0}


def _sc_tire(o):
    s = _mirror()._tire(o)  # FL to 0 kPa at o, 1401 2.0 g
    # The driver brakes to rest 8-23 s after the blowout; the wheel stops shaking once stopped.
    return {**s, 1401: lambda t: 2.0 if o <= t < o + 23_000 else 0.2,
            66: lambda t: 60.0 if t < o + 8_000 else max(0.0, 60.0 - 4.0 * (t - o - 8_000) / 1000.0)}


def _sc_vibration(o):
    return dict(_mirror()._vibration(o))  # 1.4 g at 60 km/h from o, held (driving on with a damaged wheel)


def _sc_stall(o):
    s = _mirror()._stalled(o)  # RPM 0 from o, ignition on
    # Coasting: 40 km/h for 10 s after the stall, then 1 km/h per s to rest (engine never restarts).
    return {**s, 66: lambda t: 40.0 if t < o + 10_000 else max(0.0, 40.0 - (t - o - 10_000) / 1000.0)}


def _sc_sensor_fault(o):
    return {**_mirror()._tire_sensor_fault(o), 66: lambda t: 60.0}


_CE2B_SCENARIOS = {"crash_stopped": _sc_crash, "tire_blowout": _sc_tire, "wheel_vibration_severe": _sc_vibration,
                   "engine_stalled_moving": _sc_stall, "tire_sensor_fault": _sc_sensor_fault}

# base -> spec. "event": the campaign's event (cms-critical-<event>); "onset": scenario onset, car ms after the drive
# starts (the mirror's first scenario onsets + 40 s of feed before them); "kind": positive / quiet / flood / burst.
_CE2B_BASES: dict[str, dict] = {
    "ce2b_crash_stopped": {"seed": 400, "powertrain": "ICE", "event": "crash_stopped", "onset": 60_000,
                           "expect_once": "EVT_CRASH_STOPPED"},
    "ce2b_tire_blowout": {"seed": 401, "powertrain": "ICE", "event": "tire_blowout", "onset": 60_000,
                          "expect_once": "EVT_TIRE_BLOWOUT"},
    "ce2b_wheel_vibration_severe": {"seed": 402, "powertrain": "ICE", "event": "wheel_vibration_severe",
                                    "onset": 70_000, "expect_once": "EVT_WHEEL_VIBRATION"},
    "ce2b_engine_stalled_moving": {"seed": 403, "powertrain": "ICE", "event": "engine_stalled_moving",
                                   "onset": 60_000, "expect_once": "EVT_ENGINE_STALLED"},
    "ce2b_quiet_tire_sensor_fault": {"seed": 410, "powertrain": "ICE", "event": "tire_blowout",
                                     "scenario_fn": "tire_sensor_fault", "onset": 60_000,
                                     "expect_none": ["EVT_TIRE_BLOWOUT"],
                                     "expect_unconfirmed": {"critical_event.tire_blowout": 1}},
    "ce2b_quiet_forged_trigger_flood": {"seed": 411, "powertrain": "ICE", "event": "tire_blowout",
                                        "scenario_fn": "tire_sensor_fault", "onset": 60_000, "kind": "flood",
                                        "expect_none": ["EVT_TIRE_BLOWOUT"],
                                        "expect_history_writes_max": {"critical_event.tire_blowout": 1}},
    "ce2b_quiet_forged_sample_burst": {"seed": 412, "powertrain": "ICE", "event": "tire_blowout", "onset": 300_000,
                                       "kind": "burst", "expect_none": ["EVT_TIRE_BLOWOUT"],
                                       "expect_unconfirmed": {"critical_event.tire_blowout": 1}},
}
_CE2B_NOTES = {
    "ce2b_quiet_tire_sensor_fault":
        "FL reads 0 kPa while 1401 stays 0.2 g: the pressure-only car form triggers; the cloud rule's 1401 term "
        "(>= 1.5 g) never confirms.",
    "ce2b_quiet_forged_trigger_flood":
        "One honest non-confirming tire trigger, then at the same receive instant 50 copies backdated 10 s apart, "
        "20 at one car time 1 h back and 5 dated 6-60 s ahead (CriticalEventEngineCarTriggerTest"
        ".backdatedTriggersAtOneInstant_atMostOneHistoryWrite).",
    "ce2b_quiet_forged_sample_burst":
        "One forged tire upload with {n_p} samples per pressure field and {n_v} of 1401 (under FWTelemetryProcessor's "
        "3000 per signal and 4000 total caps, which it applies first): only the oldest show FL 240 -> 0 kPa with "
        "1401 2.0 g; the newest {b_p} per pressure and {b_v} of 1401 (the engine's S14 per-input bound, "
        "carTriggerSampleBounds: ceil(9000 ms / rate) + 1) read 240 kPa and 0.2 g. S14 keeps the newest, so the "
        "re-check never sees the blowout.",
}

# Processor caps (FWTelemetryProcessor.FULL_SAMPLE_CAP_PER_SIGNAL = AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP,
# FULL_SAMPLE_TOTAL_CAP): the burst stays under both, so the processor passes it unchanged to the engine.
_FULL_SAMPLE_CAP_PER_SIGNAL = 3_000
_FULL_SAMPLE_TOTAL_CAP = 4_000

for _base, _b in _CE2B_BASES.items():
    _PROFILE_SPECS[f"{_base}_fwe"] = {
        **_b, "scenario": _base[len("ce2b_"):], "variant": "fwe", "base_profile": _base,
        "ce2b": True, "units": "vss", "reading_interval_ms": _READING_INTERVAL_MS, "num_readings": None,
    }


def _ce2b_feed(spec: dict, signals: dict, length: int) -> list[dict]:
    """Background FWE feed records every 15 s of car time up to *length* (relative ms)."""
    base = _CE2B_FEED[spec["powertrain"]]
    out = []
    t = _CE2B_FEED_PHASE_MS
    while t <= length:
        car = _CE2B_T0 + t
        rec: dict = {"vehicleId": _VEHICLE_ID, "timestamp": car + _FW_RECEIVE_OFFSET_MS, "vehicleTime": car}
        times: dict = {}
        for sid in sorted(base):
            v = round(float(signals[sid](t) if sid in signals else base[sid]), 4)
            field = _CE2B_FIELDS[sid]
            rec[field] = int(v) if sid in _CE2B_BOOL else v
            times[field] = car
        rec["signalTimes"] = times
        out.append(rec)
        t += _READING_INTERVAL_MS
    return out


def _ce2b_trigger(event: str, receive_rel: int, samples: list, shift: int = 0) -> dict:
    """A car-trigger record: samples [(t_rel, sid, v)] grouped by json field, car-time order, newest as scalar."""
    by_field: dict = {}
    for t, sid, v in sorted(samples):
        by_field.setdefault(_CE2B_FIELDS[sid], []).append({"t": _CE2B_T0 + t + shift, "v": float(v)})
    rec: dict = {"vehicleId": _VEHICLE_ID, "timestamp": _CE2B_T0 + receive_rel,
                 "campaignSyncId": f"cms-critical-{event}", "samples": by_field}
    times: dict = {}
    for field, lst in by_field.items():
        rec[field] = lst[-1]["v"]
        times[field] = lst[-1]["t"]
    rec["signalTimes"] = times
    rec["vehicleTime"] = max(times.values())
    return rec


def _ce2b_sorted(records: list[dict]) -> list[dict]:
    return sorted(records, key=lambda r: r["timestamp"])  # stable: equal receive times keep insertion order


def _ce2b_upload(spec: dict, campaign: dict, row: dict, frames: dict, signals: dict, length: int):
    """(upload car time, samples) the compiled campaign uploads for *signals*, or raises if it never triggers."""
    m = _mirror()
    scheme = campaign["collectionScheme"]
    car = {sid: signals[sid] for sid in map(int, scheme["signalOptions"])}
    readings = [(t, sid, round(float(v), 4)) for t, sid, v in
                m._stream(car, scheme["signalOptions"], length, frames, _CE2B_JITTER_MS, seed=spec["seed"])]
    wins = [int(p) for _x, _a, _s, p in m._FN.findall(scheme["conditionExpression"])]
    phase = max(wins) // 3 if wins else 0  # the car clock's window phase: not the epoch's
    t, up = m._upload(campaign, row, readings, spec["onset"], phase, False)
    if t is None:
        raise RuntimeError(f"{spec['base_profile']}: the car form never fires")
    return t, up, readings


def _generate_ce2b_profile(spec: dict) -> tuple[list[dict], dict]:
    """Stage 2b records and the manifest's computed fields (trigger counts, expect_trigger)."""
    campaigns, frames, rows = _ce2b_compiled()
    event = spec["event"]
    event_id = f"critical_event.{event}"
    campaign, row = campaigns[f"cms-critical-{event}"], rows[event_id]
    o = spec["onset"]
    kind = spec.get("kind", "positive" if "expect_once" in spec else "quiet")
    extra: dict = {}

    if kind == "burst":
        tn = o
        n_p, n_v = 120, 600  # 60 s at 500 ms per pressure field, 60 s at 100 ms of 1401
        history = _mirror().cc.row_history_ms(row) + int(campaign["collectionScheme"]["postTriggerCollectionDuration"])
        rates = row["car_form"].get("sample_interval_ms", {})
        bound = {sid: -(-history // int(rates.get(str(sid), 100))) + 1 for sid in (196, 199, 202, 205, 1401)}
        bad = lambda t: tn - 55_000 <= t < tn - 30_000  # noqa: E731
        samples = []
        for k, sid in enumerate((196, 199, 202, 205)):
            for i in range(n_p):
                t = tn - 7 * k - 500 * (n_p - 1 - i)
                samples.append((t, sid, 0.0 if sid == 196 and bad(t) else 240.0))
        for i in range(n_v):
            t = tn - 3 - 100 * (n_v - 1 - i)
            samples.append((t, 1401, 2.0 if bad(t) else 0.2))
        assert n_p <= _FULL_SAMPLE_CAP_PER_SIGNAL and n_v <= _FULL_SAMPLE_CAP_PER_SIGNAL
        assert 4 * n_p + n_v <= _FULL_SAMPLE_TOTAL_CAP
        assert n_p > bound[196] and n_v > bound[1401]
        newest = []
        for sid in (196, 199, 202, 205, 1401):
            newest += sorted(s for s in samples if s[1] == sid)[-bound[sid]:]
        if _ce2b_first_true(row, samples) is None:
            raise RuntimeError("burst: the full sample set must show the blowout")
        if _ce2b_first_true(row, newest) is not None:
            raise RuntimeError("burst: the newest bound-many must read normal")
        length = tn + _CE2B_AFTER_MS
        feed = _ce2b_feed(spec, {}, length)
        trig = _ce2b_trigger(event, tn + _CE2B_UPLOAD_RECEIVE_MS, samples)
        extra["note"] = _CE2B_NOTES[spec["base_profile"]].format(n_p=n_p, n_v=n_v, b_p=bound[196], b_v=bound[1401])
        extra["trigger_count"] = 1
        return _ce2b_sorted(feed + [trig]), extra

    signals = _CE2B_SCENARIOS[spec.get("scenario_fn", event)](o)
    length = o + 600_000  # generous; cut to trigger + 2 min below
    t_up, up, _readings = _ce2b_upload(spec, campaign, row, frames, signals, length)
    length = t_up + _CE2B_AFTER_MS
    feed = _ce2b_feed(spec, signals, length)
    receive = t_up + _CE2B_UPLOAD_RECEIVE_MS
    triggers = [_ce2b_trigger(event, receive, up)]
    car_true = _ce2b_first_true(row, up)
    feed_readings = [(r["vehicleTime"] - _CE2B_T0, sid, float(r[_CE2B_FIELDS[sid]]))
                     for r in feed for sid in _ce2b_valid(row) if _CE2B_FIELDS.get(sid) in r]
    feed_true = _ce2b_first_true(row, feed_readings)

    if kind == "positive":
        if car_true is None:  # T7.5d: a car form whose upload can't confirm doesn't ship (the 2a ones were removed)
            raise RuntimeError(f"{spec['base_profile']}: a positive fixture's upload doesn't confirm")
        car_first = feed_true is None or receive < feed_true + _FW_RECEIVE_OFFSET_MS
        extra["expect_trigger"] = "car" if car_first else "cloud"
    else:
        if car_true is not None:
            raise RuntimeError(f"{spec['base_profile']}: a quiet fixture's upload confirms")
        if kind == "flood":
            shifts = ([-10_000 * k for k in range(1, 51)] + [-3_600_000] * 20
                      + [6_000, 19_500, 33_000, 46_500, 60_000])
            triggers += [_ce2b_trigger(event, receive, up, shift=s) for s in shifts]
            extra["note"] = _CE2B_NOTES[spec["base_profile"]]
        else:
            extra["note"] = _CE2B_NOTES[spec["base_profile"]]
    extra["trigger_count"] = len(triggers)
    return _ce2b_sorted(feed + triggers), extra

# --- Generation ------------------------------------------------------------

def _generate_profile(mod, spec: dict) -> list[dict]:
    """Generate telemetry records for one profile; returns stripped records."""
    seed = spec["seed"]
    num_readings = spec["num_readings"]
    cold_engine = spec["cold_engine"]
    parked_at = spec["parked_at"]
    parked_count = spec.get("parked_count", 0)
    activate_at = spec.get("activate_at")
    activate_flags = spec.get("activate_flags", {})

    random.seed(seed)
    sim = _build_sim(mod, scenario_flags=spec["scenario_flags"])
    state = mod.VehicleState()

    if cold_engine:
        state.engine_temp_base = 70.0  # cold start (ambient instead of normal 195°F)

    # Apply initial scenario flags to state
    sim.apply_forced_alert_params(state)

    # Patch datetime in the simulator module so timestamps advance by exactly
    # telemetry_interval ms per reading (via the simulator's own fallback logic).
    from datetime import datetime, timezone
    _FIXED_NOW = datetime(2026, 12, 8, 0, 0, 0, tzinfo=timezone.utc)
    _OrigDatetime = mod.datetime  # type: ignore[attr-defined]

    class _FixedDatetime(_OrigDatetime):  # type: ignore[misc]
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return _FIXED_NOW

    mod.datetime = _FixedDatetime  # type: ignore[attr-defined]
    records: list[dict] = []

    # parked_phase tracks whether we are in the parked block and handles the
    # post-parked reset.
    parked_phase_active = False

    try:
        for i in range(num_readings):
            # Activate scenario flags mid-run if requested
            if activate_at is not None and i == activate_at and activate_flags:
                for attr, val in activate_flags.items():
                    setattr(state, attr, val)

            # Parked period management
            is_parked = False
            if parked_at is not None:
                if i == parked_at:
                    # Enter parked phase: reset trip so engine restarts cleanly after park
                    state.trip_started = False
                if parked_at <= i < parked_at + parked_count:
                    is_parked = True

            record = sim.generate_telemetry_data(_VEHICLE, state, parked=is_parked)
            state.last_timestamp = record["timestamp"]

            # Add FWE per-wheel tire temperatures from VehicleState (updated during the call).
            # These are the tire_temp_fl..rr FWE-decoded keys; variant filtering later
            # drops them or the MQTT equivalents (tpms*Temp) depending on the variant.
            for _wh in ("fl", "fr", "rl", "rr"):
                record[f"tire_temp_{_wh}"] = round(getattr(state, f"tire_temp_{_wh}"))

            # Feed progressive values back to state so forced conditions accumulate.
            # The simulator computes local modified values (tire_fl, engine_temp) but
            # doesn't write them back to previous_state — the real simulation loops
            # (lines 3037, 7844) do this. Without it, tire_slow_leak / force_tire_blowout /
            # force_engine_overheat produce a constant per-tick delta instead of a ramp.
            if not is_parked:
                for field, attr in (
                    ("tire_pressure_fl", "tire_pressure_fl"),
                    ("tire_pressure_fr", "tire_pressure_fr"),
                    ("tire_pressure_rl", "tire_pressure_rl"),
                    ("tire_pressure_rr", "tire_pressure_rr"),
                ):
                    if field in record:
                        setattr(state, attr, record[field])
                if "engineTemp" in record:
                    state.engine_temp_base = record["engineTemp"]

            stripped, _ = _strip_location(record)
            records.append(stripped)
    finally:
        mod.datetime = _OrigDatetime  # type: ignore[attr-defined]

    return records

# --- Rate computation -------------------------------------------------------

_PRESSURE_FIELDS = [
    "tire_pressure_fl", "tire_pressure_fr", "tire_pressure_rl", "tire_pressure_rr",
    "tpmsFlPress", "tpmsFrPress", "tpmsRlPress", "tpmsRrPress",
]
_TEMP_FIELDS = [
    "tire_temp_max", "tireTempMaxExp",
    "tpmsFlTemp", "tpmsFrTemp", "tpmsRlTemp", "tpmsRrTemp",
]
_COOLANT_FIELDS = [
    "coolant_temp", "engineTemp", "engCoolantTemp", "eng_temp", "coolantTemp",
]


def _window_rate(values: list[float | None], window: int) -> float:
    """Max rate (units per minute of car time) over any `window`-reading window."""
    max_rate = 0.0
    secs_per_reading = _READING_INTERVAL_MS / 1000.0
    window_min = window * secs_per_reading / 60.0
    for start in range(len(values) - window):
        v0, v1 = values[start], values[start + window]
        if v0 is None or v1 is None:
            continue
        rate = abs(v1 - v0) / window_min
        if rate > max_rate:
            max_rate = rate
    return round(max_rate, 4)


def _max_window_avg_delta(vals: list[float | None], *, direction: str) -> float:
    """Max delta between consecutive floor-aligned 60 s window averages.

    Windows are aligned to floor(reading_index // readings_per_window) where
    readings_per_window = 60000 ms / _READING_INTERVAL_MS (4 at 15 s intervals).
    Each window must have >= 2 readings; pairs must be consecutive window indices.

    direction='drop': max(avg[i] - avg[i+1])  — for tire pressure (prev - last)
    direction='rise': max(avg[i+1] - avg[i])  — for temperature (last - prev)
    """
    readings_per_win = 60_000 // _READING_INTERVAL_MS  # 4 at 15 s intervals
    # Group non-None readings by window index
    windows: dict[int, list[float]] = {}
    for idx, v in enumerate(vals):
        if v is not None:
            w = idx // readings_per_win
            windows.setdefault(w, []).append(v)
    max_delta = 0.0
    for wi in sorted(windows.keys()):
        wj = wi + 1
        if wj not in windows:
            continue
        if len(windows[wi]) < 2 or len(windows[wj]) < 2:
            continue
        avg_i = sum(windows[wi]) / len(windows[wi])
        avg_j = sum(windows[wj]) / len(windows[wj])
        delta = (avg_i - avg_j) if direction == "drop" else (avg_j - avg_i)
        if delta > max_delta:
            max_delta = delta
    return round(max_delta, 4)


def _field_values(records: list[dict], field: str) -> list[float | None]:
    out = []
    for r in records:
        v = r.get(field)
        try:
            out.append(float(v) if v is not None else None)
        except (TypeError, ValueError):
            out.append(None)
    return out


def _compute_rates(records: list[dict]) -> dict:
    """Return measured rates for tire pressure, tire temp, and coolant fields."""
    if len(records) < 2:
        return {}
    total_min = (len(records) - 1) * (_READING_INTERVAL_MS / 1000.0) / 60.0
    window_4 = 4  # 60s window at 15s per reading

    rates: dict = {"tire_pressure_drop_per_min": {}, "tire_temp_rise_per_min": {},
                   "coolant_rise_per_min": {}}

    # Present fields only
    sample = records[0]
    for f in _PRESSURE_FIELDS:
        if f not in sample:
            continue
        vals = _field_values(records, f)
        v0 = next((v for v in vals if v is not None), None)
        v1 = next((v for v in reversed(vals) if v is not None), None)
        if v0 is None or v1 is None:
            continue
        overall = round((v0 - v1) / total_min, 4)  # drop: first minus last
        # Reading-to-reading sliding figure (kept for reference)
        max_slide = 0.0
        for s in range(len(vals) - window_4):
            a, b = vals[s], vals[s + window_4]
            if a is not None and b is not None:
                window_min = window_4 * (_READING_INTERVAL_MS / 1000.0) / 60.0
                r = (a - b) / window_min
                if r > max_slide:
                    max_slide = r
        rates["tire_pressure_drop_per_min"][f] = {
            "overall": overall,
            "max_60s_window": _max_window_avg_delta(vals, direction="drop"),
            "max_60s_slide_psi": round(max_slide, 4),
        }

    for f in _TEMP_FIELDS:
        if f not in sample:
            continue
        vals = _field_values(records, f)
        v0 = next((v for v in vals if v is not None), None)
        v1 = next((v for v in reversed(vals) if v is not None), None)
        if v0 is None or v1 is None:
            continue
        overall = round((v1 - v0) / total_min, 4)  # rise: last minus first
        max_slide = 0.0
        for s in range(len(vals) - window_4):
            a, b = vals[s], vals[s + window_4]
            if a is not None and b is not None:
                window_min = window_4 * (_READING_INTERVAL_MS / 1000.0) / 60.0
                r = (b - a) / window_min
                if r > max_slide:
                    max_slide = r
        rates["tire_temp_rise_per_min"][f] = {
            "overall": overall,
            "max_60s_window": _max_window_avg_delta(vals, direction="rise"),
            "max_60s_slide_f": round(max_slide, 4),
        }

    for f in _COOLANT_FIELDS:
        if f not in sample:
            continue
        vals = _field_values(records, f)
        v0 = next((v for v in vals if v is not None), None)
        v1 = next((v for v in reversed(vals) if v is not None), None)
        if v0 is None or v1 is None:
            continue
        overall = round((v1 - v0) / total_min, 4)
        max_slide = 0.0
        for s in range(len(vals) - window_4):
            a, b = vals[s], vals[s + window_4]
            if a is not None and b is not None:
                window_min = window_4 * (_READING_INTERVAL_MS / 1000.0) / 60.0
                r = (b - a) / window_min
                if r > max_slide:
                    max_slide = r
        rates["coolant_rise_per_min"][f] = {
            "overall": overall,
            "max_60s_window": _max_window_avg_delta(vals, direction="rise"),
            "max_60s_slide_f": round(max_slide, 4),
        }

    return rates

# --- Write helpers ----------------------------------------------------------

_SIZE_LIMIT_BYTES = 8 * 1024 * 1024  # 8 MB


def _round_floats(obj: Any) -> Any:
    """Round every float at any depth to 4 decimals (ints, bools and strings unchanged)."""
    if isinstance(obj, float):
        return round(obj, 4)
    if isinstance(obj, dict):
        return {k: _round_floats(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_round_floats(v) for v in obj]
    return obj


def _write_profile(out_dir: Path, profile_name: str, records: list[dict],
                   spec: dict, *, force_gz: bool = False, extra: dict | None = None) -> Path:
    """Write <profile>.jsonl (or .jsonl.gz) + <profile>.manifest.json.
    Returns the JSONL path written.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    # Floats are rounded to 4 decimals: the simulator's full-precision floats carry 12-digit runs
    # (for example 32.7713839...) that the publish scanner reads as AWS account ids, and 4 decimals is finer than any
    # threshold the engine uses. Plain .jsonl always: the set is ~6 MB; the earlier size-based gzip switch
    # depended on files left in the directory by a previous run.
    lines = [json.dumps(_round_floats(r), sort_keys=True) for r in records]
    content = "\n".join(lines) + "\n"
    content_bytes = content.encode("utf-8")
    use_gz = force_gz
    if use_gz:
        jsonl_path = out_dir / f"{profile_name}.jsonl.gz"
        with gzip.GzipFile(str(jsonl_path), mode="wb", mtime=0) as fh:
            fh.write(content_bytes)
    else:
        jsonl_path = out_dir / f"{profile_name}.jsonl"
        jsonl_path.write_bytes(content_bytes)

    variant = spec.get("variant", "")
    rates = {} if spec.get("ce2b") else _compute_rates(records)  # ce2b: VSS units, the rates are PSI/°F figures
    manifest: dict = {
        "profile": profile_name,
        "seed": spec["seed"],
        "scenario": spec["scenario"],
        "reading_interval_ms": spec.get("reading_interval_ms", _READING_INTERVAL_MS),
        "record_count": len(records),
        "compressed": use_gz,
        "rates": rates,
    }
    if variant:
        manifest["variant"] = variant
    # Stage 2a (T1.4/T3.8): what the replay test asserts, and the fakes it needs.
    for key in ("expect_once", "expect_none", "powertrain", "known_place", "base_profile"):
        if spec.get("ce2a") and key in spec:
            manifest[key] = spec[key]
    # Stage 2b (T7.4): car-trigger fixtures, VSS units (the T7.5 runner skips VssUnits.convert).
    if spec.get("ce2b"):
        for key in ("expect_once", "expect_none", "expect_unconfirmed", "expect_history_writes_max",
                    "powertrain", "base_profile", "units"):
            if key in spec:
                manifest[key] = spec[key]
        manifest.update(extra or {})
        if "expect_once" in spec:
            manifest.setdefault("expect_trigger", "car")
    manifest_path = out_dir / f"{profile_name}.manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                             encoding="utf-8")
    return jsonl_path


# --- Main -------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default=str(_DEFAULT_OUT_DIR),
                        help=f"Output directory (default: {_DEFAULT_OUT_DIR.relative_to(_REPO_ROOT)})")
    parser.add_argument("--profiles", default="",
                        help="Comma-separated list of profiles to generate (default: all)")
    parser.add_argument("--t35", action="store_true",
                        help="Generate T3.5 four-variant profiles (default: generate T1.4 profiles)")
    args = parser.parse_args(argv)

    out_dir = Path(args.out)

    if args.t35:
        profile_map = _T35_PROFILE_SPECS
        all_names = _ALL_T35_PROFILE_NAMES
    else:
        profile_map = _PROFILE_SPECS
        all_names = _ALL_PROFILE_NAMES

    profiles = [p.strip() for p in args.profiles.split(",") if p.strip()] or all_names
    unknown = [p for p in profiles if p not in profile_map]
    if unknown:
        all_avail = all_names
        print(f"❌ Unknown profiles: {unknown}. Available: {all_avail}", file=sys.stderr)
        return 1

    print(f"Loading simulator …")
    mod = _load_simulator_module()
    print(f"  OK — generating {len(profiles)} profile(s) → {out_dir}")

    # For T3.5: pre-compute which base profiles we need (each base → 4 variants)
    # and generate the base records once, then produce variants from them.
    # For T1.4: generate directly (no variants).
    all_removed: set[str] = set()

    if args.t35:
        # Group by base_profile so we simulate each base only once.
        from collections import defaultdict
        bases_needed: dict[str, list[str]] = defaultdict(list)
        for pname in profiles:
            bases_needed[profile_map[pname]["base_profile"]].append(pname)

        for base_name, variant_names in sorted(bases_needed.items()):
            base_spec = _T35_BASE_SPECS[base_name]
            print(f"  [{base_name}] seed={base_spec['seed']}, {base_spec['num_readings']} readings …", end=" ")
            base_records = _generate_profile(mod, base_spec)
            print(f"{len(base_records)} records base →", end=" ")
            for vname in sorted(variant_names):
                spec = profile_map[vname]
                variant = spec["variant"]
                variant_records = _apply_variant(base_records, variant)
                jsonl_path = _write_profile(out_dir, vname, variant_records, spec, force_gz=True)
                print(f"{variant}", end=" ")
            print()

        # Delete T1.4 profiles that are replaced by T3.5 variants
        _T35_REPLACED_T14 = {
            "engine_overheat",
            *(f"normal_{i:02d}" for i in range(20)),
        }
        for old_name in _T35_REPLACED_T14:
            for ext in (".jsonl", ".jsonl.gz"):
                old_path = out_dir / f"{old_name}{ext}"
                if old_path.exists():
                    old_path.unlink()
                    print(f"  🗑  Deleted replaced T1.4 file: {old_path.name}")
            old_manifest = out_dir / f"{old_name}.manifest.json"
            if old_manifest.exists():
                old_manifest.unlink()
                print(f"  🗑  Deleted replaced T1.4 manifest: {old_manifest.name}")
    else:
        for profile_name in profiles:
            spec = profile_map[profile_name]
            print(f"  {profile_name} (seed={spec['seed']}, {spec['num_readings']} readings) …", end=" ")
            extra = None
            if spec.get("ce2b"):
                records, extra = _generate_ce2b_profile(spec)
            elif spec.get("ce2a"):
                records = _ce2a_shape(_generate_ce2a_profile(mod, spec), spec["variant"])
            else:
                records = _generate_profile(mod, spec)
            jsonl_path = _write_profile(out_dir, profile_name, records, spec,
                                        force_gz=bool(spec.get("ce2a") or spec.get("ce2b")), extra=extra)
            compressed_note = " (gzipped)" if jsonl_path.suffix == ".gz" else ""
            print(f"{len(records)} records → {jsonl_path.name}{compressed_note}")

    # Total size
    total_bytes = sum(f.stat().st_size for f in out_dir.glob("*") if f.is_file())
    print(f"\n✅ Done. {out_dir} total size: {total_bytes / 1024:.1f} KB")
    if total_bytes > _SIZE_LIMIT_BYTES:
        print(f"  WARNING: over the 8 MB budget; shorten drives before committing")

    # Note which location keys were removed (all keys were already stripped before writing,
    # so we report the keys we know the simulator emits that match our filter).
    known_loc_keys = ["lat", "lng", "heading", "geoLat", "geoLng",
                      "geofenceActive", "geofenceViolated", "geofenceRadius",
                      "curfewActive", "curfewViolated", "curfewStart", "curfewEnd"]
    actually_removed = [k for k in known_loc_keys if _is_location_key(k)]
    print(f"  Location keys removed: {', '.join(actually_removed)}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
