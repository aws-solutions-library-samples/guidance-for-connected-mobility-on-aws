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
# tire_temp_max (ID 211) is kept: the default FWE campaign collects Vehicle.Chassis.Tire.TemperatureMax and the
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
                   spec: dict, *, force_gz: bool = False) -> Path:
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
    rates = _compute_rates(records)
    manifest: dict = {
        "profile": profile_name,
        "seed": spec["seed"],
        "scenario": spec["scenario"],
        "reading_interval_ms": _READING_INTERVAL_MS,
        "record_count": len(records),
        "compressed": use_gz,
        "rates": rates,
    }
    if variant:
        manifest["variant"] = variant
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
            records = _generate_profile(mod, spec)
            jsonl_path = _write_profile(out_dir, profile_name, records, spec)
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
