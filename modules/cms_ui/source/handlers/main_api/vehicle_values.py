# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pure precedence module for the vehicle-detail snapshot reading.

No I/O. Called from GET /api/v1/vehicles/{id} after the Redis overlay.

Spec: cms/.kiro/specs/2026-10-22-vehicle-data-consistency/
Decisions: "2026-10-23 ~23:20Z — 5.1 build choices"

## Precedence (per decisions.md)

For each value (odometer, batteryCharge, batteryHealth, batteryAge):

1. ``snapshot_status == 'error'`` → null value, ``snapshotStatus: 'error'``.
2. Live/feed reading **newer** than the history value's ``asOf``
   (YYYY-MM-DD treated as end of that UTC day) → live/feed value,
   ``basis 'live'`` (onboard) or ``'feed'`` (cloud).
3. Snapshot value (may be null) → snapshot value.
4. No snapshot item → vehicle-row undated fields, ``basis 'record'``.
5. null → null.

The vehicle-row undated fields (``odometer``, ``fuelLevel``, ``batterySoh``)
count ONLY when there is no snapshot item. A snapshot item with a null value
stays null even if the row has a value.

## Field sources verified

- ``live_state['odometer']``   : index.py `_build_live_vehicle_state`; unit = miles
  (converted there from the live 243 sample, which is metres after VSS 6.1)
- ``live_state['liveSignals']`` odometer/odo : live 243 sample, metres (VSS 6.1,
  3D.4 U6); converted to miles by ``live_odometer_miles``
- ``live_state['fuelLevel']``  : index.py:1304, aliases index.py:1310;
  unit = percent (0-100)
- ``live_state['metaLastSeenAt']``: index.py `_build_live_vehicle_state`; meta lastSeenAt, epoch ms or ISO (str)
- ``live_state['telemetrySource']``: index.py:1271; from Redis meta.get("source")
- ``latest_telemetry['odometer']``  : index.py:8415 (Redis signal path, or the
  telemetry DynamoDB row); metres after VSS 6.1, converted to miles
- ``latest_telemetry['fuelLevel']`` : index.py:8415
- ``latest_telemetry['timestamp']`` : index.py:8422-8432; epoch ms
- ``latest_telemetry['source']``    : DDB telemetry row field (simulation_lambda.py:2763)
- Snapshot fields ``odometer/batteryCharge/batteryHealth/batteryAge``:
  each a ``{value, asOf, basis}`` dict; ``value`` is DynamoDB Decimal;
  unit = miles / percent / percent / days respectively (brief § "snapshot item")
"""
from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from connection_status import parse_timestamp_ms as _cs_parse_ts


def _parse_ts_ms(v: Any) -> int:
    """Parse any timestamp value (epoch ms or ISO-8601) to epoch ms, or 0."""
    result = _cs_parse_ts(v)
    return result if result is not None else 0


# ---------------------------------------------------------------------------
# Decimal → Python numeric
# ---------------------------------------------------------------------------

def _dec(v: Any) -> "int | float | None":
    """Convert a DynamoDB Decimal (or plain numeric) to int or float.

    Real 0 and 100 pass through unchanged. None stays None.
    """
    if v is None:
        return None
    if isinstance(v, Decimal):
        return int(v) if v % 1 == 0 else float(v)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    return None


# ---------------------------------------------------------------------------
# Timestamp helpers
# ---------------------------------------------------------------------------

def _asof_to_end_epoch_ms(asof_str: str) -> int:
    """Convert an asOf string to the epoch-ms of the end of that UTC day.

    ``YYYY-MM-DD``    → 23:59:59.999 UTC of that date.
    ISO datetime      → exact epoch-ms (best-effort parse).
    Invalid / empty   → 0.
    """
    if not asof_str:
        return 0
    s = str(asof_str).strip()
    if len(s) == 10 and s[4] == '-' and s[7] == '-':
        # YYYY-MM-DD
        try:
            dt = datetime.strptime(s, '%Y-%m-%d')
            day_start = datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc)
            # End of day = next midnight - 1 ms
            return int((day_start + timedelta(days=1)).timestamp() * 1000) - 1
        except ValueError:
            return 0
    # ISO datetime
    for fmt in (
        '%Y-%m-%dT%H:%M:%S.%f%z',
        '%Y-%m-%dT%H:%M:%S%z',
        '%Y-%m-%dT%H:%M:%SZ',
        '%Y-%m-%dT%H:%M:%S.%fZ',
    ):
        try:
            dt = datetime.strptime(s, fmt)
            return int(dt.astimezone(timezone.utc).timestamp() * 1000)
        except (ValueError, OverflowError):
            continue
    # Last resort: try as plain epoch-ms integer
    try:
        return int(float(s))
    except (ValueError, TypeError):
        return 0


def _live_ts_ms(live_state: dict, latest_telemetry: "dict | None") -> int:
    """Best available live-reading timestamp in epoch ms.

    Tries ``live_state['metaLastSeenAt']`` first (Redis meta ``lastSeenAt``,
    the last telemetry message), then ``latest_telemetry['timestamp']``
    (index.py's row: DDB, or Redis-built and stamped with the same message
    time). Never ``lastUpdated``: that is meta ``lastConnectedAt``, an FWE
    agent's check-in, which says nothing about how old a reading is (F13 S2).
    Both epoch-ms and ISO-8601 are accepted via ``_parse_ts_ms``
    (connection_status.parse_timestamp_ms).
    """
    ts_raw = live_state.get('metaLastSeenAt')
    if ts_raw is not None:
        v = _parse_ts_ms(ts_raw)
        if v > 0:
            return v
    if latest_telemetry:
        ts = latest_telemetry.get('timestamp')
        if ts is not None:
            v = _parse_ts_ms(ts)
            if v > 0:
                return v
    return 0


def _epoch_ms_to_iso(ts_ms: int) -> "str | None":
    """Convert epoch ms to ISO 8601 UTC string, or None if zero."""
    if not ts_ms:
        return None
    try:
        dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
        return dt.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'
    except (OSError, OverflowError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Live-value extractors
# ---------------------------------------------------------------------------

# VSS 6.1 (3D.2c, D-2): FleetWise records carry the catalog's emitted names
# (ev_soc, odometer). 'soc' stays because the MQTT simulator still sends it.
# These names also read flat live_state and latest_telemetry, which can be a
# stored telemetry DynamoDB row, so the retired FleetWise name follows (D-4).
_CHARGE_SIGNAL_NAMES = (
    'ev_soc', 'soc', 'battSOC', 'socCurrent',
    'powertrainEVStateOfCharge',  # history until vss_rename --rewrite-stores (T3.3)
    'fuelLevel',
)
_ODOMETER_SIGNAL_NAMES = ('odometer', 'odo')
_KM_TO_MI = 0.621371  # odometer_km → miles (B0.2)

# VSS 6.1 (3D.4 U6, spec D11): a live 243 sample (Vehicle.TraveledDistance) is in
# metres, while ``values.odometer`` and the vehicle response ``odometer`` stay miles
# by contract. The factor is conversions-6.1.json "243" (miles → m); a test pins it.
METRES_PER_MILE = 1609.344


def live_odometer_miles(metres: Any) -> float:
    """A live 243 sample (metres, VSS 6.1) as miles. Raises like ``float()``."""
    return float(metres) / METRES_PER_MILE


# ---------------------------------------------------------------------------
# VSS 6.1 switch time: stored pre-switch values are old units (3D.4b W4)
# ---------------------------------------------------------------------------
# Redis signals (7-day TTL), LKS items and telemetry-table rows written before the
# units switch hold old (CMS) units. Every reader here assumes VSS 6.1 units, so a
# value written before ``VSS_UNITS_SWITCH_MS`` is converted old -> VSS at read
# (``to_vss_units``), before any other logic sees it. User decision 2026-12-11.
#
# The time compared is the time the value was WRITTEN where the store records one
# (Redis legacy path: Flink processing time; LKS ``receivedAt``; row ``timestamp``,
# IoT arrival), because the processors convert at write by the decoder snapshot,
# not by car time. Redis FWE-path signals record only the car sample time.
#
# Tables: conversions-6.1.json (x -> a*x + b) and value-maps-6.1.json, keyed by
# canonical ID, plus the retired IDs (retired-ids-6.1.json) whose canonical is in
# either. main_api's asset is this folder, so the JSON files are not shipped; these
# copies are pinned to the files by test_vss_units_switch.TestTablesMatchConfig.

VSS_UNITS_SWITCH_ENV = 'VSS_UNITS_SWITCH_MS'

_PSI_TO_KPA = 0.45359237 * 9.80665 / (0.0254 ** 2) / 1000  # lbf/in² in kPa (exact definition)
_F_TO_C = (5 / 9, -160 / 9)
_MI_TO_M = (METRES_PER_MILE, 0.0)
_MPH_TO_KMH = (1.609344, 0.0)

#: canonical signal ID -> (factor, offset): conversions-6.1.json
_VSS_LINEAR: "dict[int, tuple[float, float]]" = {
    55: (_PSI_TO_KPA, 0.0), 64: _F_TO_C, 66: _MPH_TO_KMH, 108: _MPH_TO_KMH,
    115: (0.01, 0.0), 117: (0.01, 0.0),
    175: _F_TO_C, 182: _F_TO_C, 183: _F_TO_C,
    196: (_PSI_TO_KPA, 0.0), 197: _F_TO_C, 199: (_PSI_TO_KPA, 0.0), 200: _F_TO_C,
    202: (_PSI_TO_KPA, 0.0), 203: _F_TO_C, 205: (_PSI_TO_KPA, 0.0), 206: _F_TO_C,
    223: _F_TO_C, 243: _MI_TO_M, 257: _F_TO_C,
    267: (1000.0, 0.0), 272: (60.0, 0.0), 275: _MI_TO_M, 1406: (1000.0, 0.0),
}
_SEAT_HEAT = {'0': 0, '1': 33, '2': 67, '3': 100}
#: canonical signal ID -> {CMS integer (str) -> VSS value}: value-maps-6.1.json
_VSS_VALUE_MAPS: "dict[int, dict[str, Any]]" = {
    140: {'0': 'OFF', '1': 'AUTO', '2': 'BEAM'},
    181: {'0': 0, '1': 14, '2': 29, '3': 43, '4': 57, '5': 71, '6': 86, '7': 100},
    189: _SEAT_HEAT, 192: _SEAT_HEAT, 194: _SEAT_HEAT,
    271: {'0': 'STOP', '1': 'START'},
}
#: retired ID -> canonical, for the canonicals above (retired-ids-6.1.json)
_RETIRED_TO_CANONICAL: "dict[int, int]" = {
    67: 196, 69: 199, 72: 202, 74: 205, 23: 175, 174: 175, 50: 257, 61: 243,
    8: 140, 28: 140, 25: 189, 190: 189,
}
#: telemetry-table row field name -> canonical ID: the catalog names of the IDs
#: above (signal_catalog_seed.json json_field, and the Redis catalog names in
#: tests/live_signals_*.json), plus ``odo``, which this module reads for 243.
_ROW_FIELD_TO_ID: "dict[str, int]" = {
    'oilPressure': 55, 'trans_temp': 64, 'speed': 66, 'cruise_set_speed': 108,
    'park_dist_front': 115, 'park_dist_rear': 117,
    'bodyHeadlightsMode': 140, 'headlight_mode': 140, 'lightingHeadlightsMode': 140,  # history until vss_rename --rewrite-stores (T3.3)
    'cabin_temp_actual': 175, 'cabin_temp': 175, 'hvacCabinTemp': 175,  # history until vss_rename --rewrite-stores (T3.3)
    'hvac_fan_speed': 181, 'hvac_target_temp_driver': 182, 'hvac_target_temp_passenger': 183,
    'seat_heat_driver_level': 189, 'hvacSeatHeatDriver': 189, 'seat_heat_driver': 189,  # history until vss_rename --rewrite-stores (T3.3)
    'seat_heat_passenger_level': 192, 'steering_wheel_heat': 194,
    'tiresFLPressure': 196, 'tire_pressure_fl': 196, 'tire_temp_fl': 197,  # history until vss_rename --rewrite-stores (T3.3)
    'tiresFRPressure': 199, 'tire_pressure_fr': 199, 'tire_temp_fr': 200,  # history until vss_rename --rewrite-stores (T3.3)
    'tiresRLPressure': 202, 'tire_pressure_rl': 202, 'tire_temp_rl': 203,  # history until vss_rename --rewrite-stores (T3.3)
    'tiresRRPressure': 205, 'tire_pressure_rr': 205, 'tire_temp_rr': 206,  # history until vss_rename --rewrite-stores (T3.3)
    'ambient_temp': 223, 'odometer': 243, 'odo': 243, 'powertrainOdometer': 243,  # history until vss_rename --rewrite-stores (T3.3)
    'coolant_temp': 257, 'powertrainEngineCoolantTemp': 257,  # history until vss_rename --rewrite-stores (T3.3)
    'ev_charge_rate': 267, 'ev_start_charging': 271, 'ev_time_to_full': 272,
    'ev_range': 275, 'following_distance': 1406,
}

_switch_env_error_logged = False

#: ``units_switch_ms`` result for a set but unusable env var: every value is old.
SWITCH_UNPARSEABLE = math.inf


def units_switch_ms(environ: "Any | None" = None) -> "int | float | None":
    """The VSS units switch time in epoch ms, from ``VSS_UNITS_SWITCH_MS``.

    - absent or empty -> ``None``: every value is VSS units (a fresh deployment has no
      old data; the behaviour before this rule).
    - a positive integer -> that time.
    - anything else -> ``SWITCH_UNPARSEABLE`` (+inf): every value is old units, the
      units the pre-switch data used; logs an error once per container.
    """
    global _switch_env_error_logged
    env = os.environ if environ is None else environ
    raw = env.get(VSS_UNITS_SWITCH_ENV)
    if raw is None or not str(raw).strip():
        return None
    s = str(raw).strip()
    if s.isascii() and s.isdigit() and int(s) > 0:
        return int(s)
    if not _switch_env_error_logged:
        _switch_env_error_logged = True
        print(f"ERROR {VSS_UNITS_SWITCH_ENV}={s[:40]!r} is not a positive integer (epoch ms); "
              "treating every stored value of a converted signal as old units")
    return SWITCH_UNPARSEABLE


def _is_old_units(written_ms: Any, switch_ms: "int | float | None") -> bool:
    """True when a value written at *written_ms* predates the switch (old units).

    No switch time -> never old. A missing, zero or unparseable time with a switch
    time set -> old (it cannot be shown to postdate the switch).
    """
    if switch_ms is None:
        return False
    try:
        ts = _parse_ts_ms(written_ms) if written_ms is not None else 0
    except (TypeError, ValueError, OverflowError):
        ts = 0
    if ts <= 0:
        return True
    return ts < switch_ms


def to_vss_units(signal_id: Any, value: Any, written_ms: Any,
                 switch_ms: "int | float | None") -> Any:
    """*value* of *signal_id* in VSS 6.1 units: converted when written before the switch.

    A string stays a string (Redis form), a number stays a number. A value that is not
    a finite number, or not in the ID's value map, is returned unchanged; so is any
    value of an ID with no conversion and no value map.
    """
    try:
        sid = int(signal_id)
    except (TypeError, ValueError):
        return value
    sid = _RETIRED_TO_CANONICAL.get(sid, sid)
    linear = _VSS_LINEAR.get(sid)
    vmap = _VSS_VALUE_MAPS.get(sid)
    if (linear is None and vmap is None) or value is None or isinstance(value, bool):
        return value
    if not _is_old_units(written_ms, switch_ms):
        return value
    try:
        x = float(value)
    except (TypeError, ValueError):
        return value
    if not math.isfinite(x):
        return value
    if linear is not None:
        out: Any = linear[0] * x + linear[1]
    else:
        if x != int(x) or str(int(x)) not in vmap:
            return value
        out = vmap[str(int(x))]
    return str(out) if isinstance(value, str) else out


def row_to_vss_units(row: "dict | None", switch_ms: "int | float | None") -> "dict | None":
    """A telemetry-table row with its converted fields in VSS units, by the row's ``timestamp``.

    The row's ``timestamp`` is the IoT arrival time (the table's range key), close to
    when Flink wrote it. Returns a new dict; *row* is not changed.
    """
    if not row or switch_ms is None:
        return row
    written = row.get('timestamp')
    out = dict(row)
    for field, sid in _ROW_FIELD_TO_ID.items():
        if field in out:
            out[field] = to_vss_units(sid, out[field], written, switch_ms)
    return out

# latestTelemetry API keys filled from an emitted catalog name — for each pair
# (api_key, emitted_field). VSS 6.1 (3D.2c, D-1): the reverse map now returns
# the emitted names (ev_soc, trunk_lock), so the API keys ``soc`` and
# ``trunk_locked`` are kept and filled from them: the emitted value wins unless
# a reading under the API key itself is strictly newer. Tire pressure/tread,
# odometer and coolant_temp need no pair: their emitted names are the API keys.
_LATEST_TELEMETRY_ALIAS_PAIRS: "tuple[tuple[str, str], ...]" = (
    ('soc', 'ev_soc'),
    ('trunk_locked', 'trunk_lock'),
)
_DOOR_LOCK_KEYS: "tuple[str, ...]" = (
    'doorLFLocked', 'doorRFLocked', 'doorLRLocked', 'doorRRLocked',
)


# ---------------------------------------------------------------------------
# W1: combined value + timestamp extractors
# ---------------------------------------------------------------------------
# Each extractor returns (value, ts_ms) so the timestamp always comes from
# the SAME source as the value:
#   • liveSignals hit  → the signal's own timestamp
#   • flat live_state  → the meta message time (metaLastSeenAt), never the check-in
#   • latest_telemetry → the row's own 'timestamp' field
# This prevents a stale-signal value from getting a fresh meta timestamp
# (probe Q1 failure mode: telemetry row from 2026-10-20, meta check-in 2026-10-24,
# snapshot 2026-10-21 → with bug meta ts beats snapshot; with fix row ts loses).

def _live_odometer_ts(
    live_state: dict,
    latest_telemetry: "dict | None",
    meta_ts_ms: int,
) -> "tuple[float | None, int]":
    """Odometer value and its timestamp as a (float|None, int) pair.

    F25.1: among all _ODOMETER_SIGNAL_NAMES present in liveSignals, the one
    with the newest per-signal timestamp wins. Ties keep list order (earlier
    name in _ODOMETER_SIGNAL_NAMES wins).  An older alias (e.g. `odo` at ts
    T-1) does not shadow a newer one (e.g. `odometer` at ts T).

    Priority: liveSignals (newest-ts wins) → flat live_state →
    latest_telemetry flat → latest_telemetry['signals']['odometer_km'] × km-to-mi.
    """
    # 1. liveSignals — collect all candidates, pick newest timestamp
    sig_by_name: "dict[str, dict]" = {}
    for sig in live_state.get('liveSignals') or []:
        name = sig.get('name')
        if name and name not in sig_by_name:
            sig_by_name[name] = sig

    best_val: "float | None" = None
    best_ts: int = -1
    best_order: int = len(_ODOMETER_SIGNAL_NAMES)
    for i, name in enumerate(_ODOMETER_SIGNAL_NAMES):
        if name in sig_by_name:
            sig = sig_by_name[name]
            try:
                # A live 243 sample: metres (VSS 6.1) → miles (the API contract).
                v = live_odometer_miles(sig['value'])
                raw = sig.get('timestamp')
                ts = (_parse_ts_ms(raw) if raw is not None else 0) or meta_ts_ms
                # Newer wins; equal ts: lower list-index wins (tie-break)
                if ts > best_ts or (ts == best_ts and i < best_order):
                    best_val = v
                    best_ts = ts
                    best_order = i
            except (TypeError, ValueError, KeyError):
                pass
    if best_val is not None:
        return best_val, best_ts
    # 2. flat live_state (redis-flat values — use meta time). Already miles:
    #    index.py _build_live_vehicle_state converts the 243 sample it copies here.
    v = live_state.get('odometer')
    if v is not None:
        try:
            return float(v), meta_ts_ms
        except (TypeError, ValueError):
            pass
    # 3 + 4. latest_telemetry — use the row's own timestamp
    if latest_telemetry:
        row_ts = _parse_ts_ms(latest_telemetry.get('timestamp')) or 0
        # Reached only with no live 243 sample, i.e. the telemetry DynamoDB row
        # (index.py "Fallback: if no Redis data"); the processor writes 243 there
        # in metres (VSS 6.1), so it converts like a live sample.
        v = latest_telemetry.get('odometer')
        if v is not None:
            try:
                return live_odometer_miles(v), row_ts
            except (TypeError, ValueError):
                pass
        signals = latest_telemetry.get('signals')
        if isinstance(signals, dict):
            v_km = signals.get('odometer_km')
            if v_km is not None:
                try:
                    return float(v_km) * _KM_TO_MI, row_ts
                except (TypeError, ValueError):
                    pass
    return None, 0


def _live_charge_ts(
    live_state: dict,
    latest_telemetry: "dict | None",
    meta_ts_ms: int,
) -> "tuple[float | None, int]":
    """Battery-charge value and its timestamp as a (float|None, int) pair.

    F25.1: among the SoC-family signals in Tier 1 (ev_soc, soc, battSOC,
    socCurrent), the one with the newest per-signal timestamp
    wins. Ties keep list order (earlier name wins). ``fuelLevel`` is Tier 2:
    it wins only when NO Tier 1 signal is present in liveSignals, preserving
    the W1 requirement that value and timestamp always come from the same signal.

    Sources: liveSignals (Tier 1 newest-ts, Tier 2 fallback) → flat live_state
    → latest_telemetry flat → latest_telemetry['signals']['battery_soc'].
    """
    # Tier 1: state-of-charge signals (newest timestamp wins among those present).
    # Tier 2: fuelLevel (fallback when no Tier 1 signal exists).
    _CHARGE_TIER1 = ('ev_soc', 'soc', 'battSOC', 'socCurrent')
    _CHARGE_TIER2 = ('fuelLevel',)

    # 1. liveSignals — collect all candidates
    sig_by_name: "dict[str, dict]" = {}
    for sig in live_state.get('liveSignals') or []:
        name = sig.get('name')
        if name and name not in sig_by_name:
            sig_by_name[name] = sig

    # Try Tier 1 first (newest ts wins; tie: list order)
    best_val: "float | None" = None
    best_ts: int = -1
    best_order: int = len(_CHARGE_TIER1)
    for i, name in enumerate(_CHARGE_TIER1):
        if name in sig_by_name:
            sig = sig_by_name[name]
            try:
                v = float(sig['value'])
                raw = sig.get('timestamp')
                ts = (_parse_ts_ms(raw) if raw is not None else 0) or meta_ts_ms
                if ts > best_ts or (ts == best_ts and i < best_order):
                    best_val = v
                    best_ts = ts
                    best_order = i
            except (TypeError, ValueError, KeyError):
                pass
    if best_val is not None:
        return best_val, best_ts

    # Tier 2: fuelLevel only when no Tier 1 signal present
    for name in _CHARGE_TIER2:
        if name in sig_by_name:
            sig = sig_by_name[name]
            try:
                v = float(sig['value'])
                raw = sig.get('timestamp')
                ts = (_parse_ts_ms(raw) if raw is not None else 0) or meta_ts_ms
                return v, ts
            except (TypeError, ValueError, KeyError):
                pass
    # 2. flat live_state (redis-flat)
    for name in _CHARGE_SIGNAL_NAMES:
        v = live_state.get(name)
        if v is not None:
            try:
                return float(v), meta_ts_ms
            except (TypeError, ValueError):
                pass
    # 3. latest_telemetry flat + nested
    if latest_telemetry:
        row_ts = _parse_ts_ms(latest_telemetry.get('timestamp')) or 0
        for name in _CHARGE_SIGNAL_NAMES:
            v = latest_telemetry.get(name)
            if v is not None:
                try:
                    return float(v), row_ts
                except (TypeError, ValueError):
                    pass
        signals = latest_telemetry.get('signals')
        if isinstance(signals, dict):
            v = signals.get('battery_soc')
            if v is not None:
                try:
                    return float(v), row_ts
                except (TypeError, ValueError):
                    pass
    return None, 0


# ---------------------------------------------------------------------------
# W3: non-electric fuelLevel helpers
# ---------------------------------------------------------------------------

def _is_electric(vehicle_row: dict) -> bool:
    """True when the car is a battery-electric vehicle (BEV).

    Checks ``startingFacts.powertrain`` first (set by the starting-facts
    job), then falls back to the row-level ``fuelType`` field.
    Decisions: "2026-10-24 ~02:40Z — CMS W3 non-electric fuelLevel rule".
    """
    sf = vehicle_row.get('startingFacts')
    if isinstance(sf, dict):
        pt = sf.get('powertrain')
        if pt is not None:
            return pt == 'electric'
    return vehicle_row.get('fuelType') == 'electric'


def _live_fuel_level_direct_ts(
    live_state: dict,
    latest_telemetry: "dict | None",
    meta_ts_ms: int,
) -> "tuple[float | None, int]":
    """Fuel level for non-electric cars: fuelLevel signal only, not soc chain.

    Returns (value, ts_ms).  Sources: liveSignals fuelLevel → flat
    live_state fuelLevel → latest_telemetry fuelLevel.
    """
    for sig in live_state.get('liveSignals') or []:
        if sig.get('name') == 'fuelLevel':
            try:
                v = float(sig['value'])
                raw = sig.get('timestamp')
                ts = (_parse_ts_ms(raw) if raw is not None else 0) or meta_ts_ms
                return v, ts
            except (TypeError, ValueError, KeyError):
                pass
    v = live_state.get('fuelLevel')
    if v is not None:
        try:
            return float(v), meta_ts_ms
        except (TypeError, ValueError):
            pass
    if latest_telemetry:
        row_ts = _parse_ts_ms(latest_telemetry.get('timestamp')) or 0
        v = latest_telemetry.get('fuelLevel')
        if v is not None:
            try:
                return float(v), row_ts
            except (TypeError, ValueError):
                pass
    return None, 0


# ---------------------------------------------------------------------------
# Precedence core
# ---------------------------------------------------------------------------

def _apply_precedence(
    snapshot_field: "dict | None",
    live_value: "float | int | None",
    live_ts_ms: int,
    live_basis: str,
) -> dict:
    """Apply the live-vs-snapshot precedence rule to a single numeric field.

    Returns ``{value, asOf, basis}`` where *value* may be None.
    *snapshot_field* is a ``{value, asOf, basis}`` dict from the DDB item
    (values may be Decimal); pass ``None`` when the snapshot has no such field.
    """
    snap_val: "int | float | None" = None
    snap_asof: "str | None" = None
    snap_basis: "str | None" = None
    if snapshot_field and isinstance(snapshot_field, dict):
        snap_val = _dec(snapshot_field.get('value'))
        snap_asof = snapshot_field.get('asOf')
        snap_basis = snapshot_field.get('basis')

    # Live wins when it is strictly newer than end of snapshot asOf day
    if live_value is not None and live_ts_ms > 0:
        snap_end_ms = _asof_to_end_epoch_ms(str(snap_asof)) if snap_asof else 0
        if live_ts_ms > snap_end_ms:
            return {
                'value': live_value,
                'asOf': _epoch_ms_to_iso(live_ts_ms),
                'basis': live_basis,
            }

    # Snapshot value (may be null — that null is intentional)
    if snapshot_field is not None:
        return {'value': snap_val, 'asOf': snap_asof, 'basis': snap_basis}

    return {'value': None, 'asOf': None, 'basis': None}


# ---------------------------------------------------------------------------
# Tires / service / faults Decimal converters
# ---------------------------------------------------------------------------

def _convert_tires(raw: Any) -> "dict | None":
    """Recursively convert Decimal values inside the tires structure.

    C5: ``bool`` values (e.g. ``needsReplacement``) must not be passed to
    ``_dec`` — ``bool`` is a subclass of ``int``, so ``isinstance(True,
    (Decimal, int, float))`` is True, and ``_dec`` returns ``None`` for bools.
    Booleans are passed through unchanged; only Decimal/int/float are converted.
    """
    if not isinstance(raw, dict):
        return None
    positions_raw = raw.get('positions')
    positions: dict = {}
    if isinstance(positions_raw, dict):
        for pos, data in positions_raw.items():
            if isinstance(data, dict):
                positions[pos] = {
                    k: (_dec(v) if isinstance(v, (Decimal, int, float)) and not isinstance(v, bool)
                        else v)
                    for k, v in data.items()
                }
            else:
                positions[pos] = data
    return {
        'asOf': raw.get('asOf'),
        'basis': raw.get('basis'),
        'positions': positions,
    }


def _convert_service(raw: Any) -> "dict | None":
    """Convert Decimal values in the service structure.

    Allowlist: only the contracted keys pass through — ADP cost and customer
    fields (total_cost_usd, customer_id, etc.) are never forwarded to the API
    (decisions.md 2026-10-26 ~19:55Z, FG24 contract).
    W5 (cycle 2): each openItems and recent item is rebuilt from contract keys only,
    so a stored item with a forbidden key cannot reach the API.
    S9 (cycle 2): openItemsTotal passed through _dec for Decimal consistency.
    """
    if not isinstance(raw, dict):
        return None

    def _filter_open_item(item: Any) -> "dict | None":
        if not isinstance(item, dict):
            return None
        return {
            "source": item.get("source"),
            "task": item.get("task"),
            "status": item.get("status"),
            "dueDate": item.get("dueDate"),
            "dueMiles": _dec(item.get("dueMiles")),
            "lastDone": item.get("lastDone"),
        }

    def _filter_recent_item(item: Any) -> "dict | None":
        if not isinstance(item, dict):
            return None
        return {
            "source": item.get("source"),
            "date": item.get("date"),
            "type": item.get("type"),
            "outcome": item.get("outcome"),
            "parts": item.get("parts"),
            "codes": item.get("codes"),
            "id": item.get("id"),
        }

    _open_items_raw = raw.get("openItems")
    _open_items = (
        None if _open_items_raw is None
        else [_filter_open_item(i) for i in _open_items_raw]
    )
    _recent_raw = raw.get("recent")
    _recent = (
        None if _recent_raw is None
        else [_filter_recent_item(i) for i in _recent_raw]
    )

    return {
        "open": _dec(raw.get("open")),
        "openAsOf": raw.get("openAsOf"),
        "openItems": _open_items,
        "openItemsTotal": _dec(raw.get("openItemsTotal")),
        "completed": _dec(raw.get("completed")),
        "completedAsOf": raw.get("completedAsOf"),
        "recent": _recent,
        "basis": raw.get("basis"),
    }


def _convert_faults(raw: Any) -> "dict | None":
    """Convert Decimal values in the faults structure."""
    if not isinstance(raw, dict):
        return None
    return {
        'open': _dec(raw.get('open')),
        'history': _dec(raw.get('history')),
        'asOf': raw.get('asOf'),
        'basis': raw.get('basis'),
    }


# ---------------------------------------------------------------------------
# F25.1: latestTelemetry builder with alias resolution
# ---------------------------------------------------------------------------

def _coerce_bool_num(v: Any) -> "bool | None":
    """Convert a telemetry value to bool for allDoorsLocked derivation.

    Returns ``None`` for unknown, non-finite, or unrecognised inputs —
    matching the frontend's ``coerceBool`` contract that renders "—" rather
    than falsely displaying a state the backend does not know.  This ensures
    a door reading of 'nan'/'inf'/garbage does not silently count as Locked.

    Accepted inputs:
      - ``bool``              → pass through
      - finite ``int/float``  → ``bool(v)``
      - non-finite number     → ``None``
      - str '1'/'true'/'yes'  → ``True``
      - str '0'/'false'/'no'  → ``False``
      - numeric str           → ``bool(float)`` if finite, else ``None``
      - anything else         → ``None``
    """
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v) if math.isfinite(v) else None
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ('1', 'true', 'yes'):
            return True
        if s in ('0', 'false', 'no'):
            return False
        try:
            f = float(s)
            return bool(f) if math.isfinite(f) else None
        except (ValueError, TypeError):
            pass
    return None


def build_latest_telemetry(live_state: dict) -> "dict | None":
    """Build the flat latestTelemetry dict from ``live_state['liveSignals']``.

    After building the flat signal dict, fills the API keys that differ from
    the emitted catalog names (VSS 6.1 D-1):

    - ``soc``          ← ``ev_soc`` (unless ``soc`` itself is strictly newer)
    - ``trunk_locked`` ← ``trunk_lock`` (unless ``trunk_locked`` itself is strictly newer),
                         returned as a number: 1.0 / 0.0, or None when unknown
    - ``allDoorsLocked``               ← derived from the four door-lock signals when all four
                                         are present AND their minimum timestamp strictly exceeds
                                         ``allDoorsLocked``'s own timestamp (or ``allDoorsLocked``
                                         is absent). Ties keep the original value unchanged.

    The emitted names are also left under their own key, so the frontend can
    read either name.

    Returns ``None`` when ``live_state`` has no ``liveSignals`` or the list
    is empty.
    """
    signals: "list | None" = live_state.get('liveSignals') or []
    if not signals:
        return None

    latest: dict = {}
    sig_ts: "dict[str, int]" = {}

    for s in signals:
        name = s.get('name')
        if not name:
            continue
        dt = s.get('dataType', '')
        try:
            val: Any = (float(s['value'])
                        if dt in ('float', 'integer', 'FLOAT64')
                        else s['value'])
        except (ValueError, TypeError, KeyError):
            val = s.get('value')
        latest[name] = val
        raw_ts = s.get('timestamp')
        sig_ts[name] = _parse_ts_ms(raw_ts) if raw_ts is not None else 0

    # Fill API keys from the emitted name: emitted wins unless the API key's
    # own reading is strictly newer (D-1: filled from the emitted field first).
    for api_key, emitted in _LATEST_TELEMETRY_ALIAS_PAIRS:
        if emitted not in latest:
            continue
        if api_key in latest and sig_ts.get(api_key, 0) > sig_ts.get(emitted, 0):
            continue
        latest[api_key] = latest[emitted]
        sig_ts[api_key] = sig_ts.get(emitted, 0)

    # trunk_locked stays a number on both paths (user, 2026-12-11): FWE's boolean
    # trunk_lock arrives as '1.0', MQTT's as '1'. Unknown values become None.
    # The emitted trunk_lock and the other boolean fields are left as they are.
    if 'trunk_locked' in latest:
        trunk = _coerce_bool_num(latest['trunk_locked'])
        latest['trunk_locked'] = None if trunk is None else float(trunk)

    # allDoorsLocked: run the timestamp check first (W1 fix).
    # When all four door-lock signals are present AND their minimum timestamp
    # strictly exceeds allDoorsLocked's own timestamp (or allDoorsLocked is
    # absent), we update the composite:
    #   • all four known (finite bool) → derive: 1.0 if all locked, 0.0 if any unlocked
    #   • at least one known-False (unlocked) → 0.0 (can't be all-locked)
    #   • otherwise (all unknown, or mixed with no known-False) → pop the key so
    #     the page's fallback shows "—" rather than a stale composite
    # Ties (door_ts_min == allDoorsLocked ts) keep the original value unchanged.
    if all(k in latest for k in _DOOR_LOCK_KEYS):
        door_bools = [_coerce_bool_num(latest[k]) for k in _DOOR_LOCK_KEYS]
        door_ts_min = min(sig_ts.get(k, 0) for k in _DOOR_LOCK_KEYS)
        all_doors_ts = sig_ts.get('allDoorsLocked', 0)
        if door_ts_min > all_doors_ts:
            if all(b is not None for b in door_bools):
                # All four doors have known finite values — derive normally.
                latest['allDoorsLocked'] = 1.0 if all(door_bools) else 0.0
                sig_ts['allDoorsLocked'] = door_ts_min
            elif any(b is False for b in door_bools):
                # At least one door is known-unlocked — composite must be unlocked.
                latest['allDoorsLocked'] = 0.0
                sig_ts['allDoorsLocked'] = door_ts_min
            else:
                # All doors unknown (NaN/null/garbage) or mixed (some unknown, none
                # known-False) — cannot assert locked; remove stale composite.
                latest.pop('allDoorsLocked', None)
                sig_ts.pop('allDoorsLocked', None)

    # Stamp with metaLastSeenAt (per-message time) or newest per-signal ts.
    ts_meta = _parse_ts_ms(live_state.get('metaLastSeenAt')) or 0
    latest['timestamp'] = ts_meta if ts_meta else max(sig_ts.values(), default=0)
    latest['source'] = live_state.get('telemetrySource')
    return latest


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def build_values(
    snapshot_item: "dict | None",
    snapshot_status: str,
    live_state: dict,
    latest_telemetry: "dict | None",
    vehicle_row: dict,
    now_ms: int,
) -> dict:
    """Build the ``values`` block and top-level precedence fields.

    Parameters
    ----------
    snapshot_item
        DDB snapshot item with Decimal values, or None (not found / error).
    snapshot_status
        ``'ok'`` | ``'none'`` | ``'error'``
    live_state
        Dict from ``_build_live_vehicle_state`` (or ``{}`` for cloud/no-Redis
        cars).  Keys used:

        - ``'odometer'`` (miles, float)  → index.py:1304
        - ``'fuelLevel'`` (percent, float) → index.py:1304, 1310
        - ``'lastUpdated'`` (epoch ms)  → index.py:1313

    latest_telemetry
        Raw telemetry dict (signal-name → float/str) plus ``'timestamp'``
        (epoch ms, index.py:8422) and ``'source'`` (DDB row attribute,
        simulation_lambda.py:2763), or None.
    vehicle_row
        Vehicle DDB record; the undated fields ``'odometer'``, ``'fuelLevel'``,
        ``'batterySoh'`` are used only when ``snapshot_item is None``.
    now_ms
        Current epoch ms.

    Returns
    -------
    dict
        Keys: ``odometer``, ``fuelLevel``, ``batterySoh`` (top-level
        precedence scalars), ``values`` (per-field detail), ``snapshot``
        (metadata from item or None), ``snapshotStatus``.
    """
    # ── Error path: snapshot read failed ──────────────────────────────────
    if snapshot_status == 'error':
        null_field = {'value': None, 'asOf': None, 'basis': None}
        # W2: non-electric cars keep live → record fuelLevel even on snapshot error.
        # For electric cars the snapshot is the fuelLevel source, so None is correct.
        if not _is_electric(vehicle_row):
            _err_meta_ts = _live_ts_ms(live_state, latest_telemetry)
            _err_live_fl, _ = _live_fuel_level_direct_ts(
                live_state, latest_telemetry, _err_meta_ts
            )
            if _err_live_fl is not None:
                _fuel_err: "float | None" = _err_live_fl
            else:
                _row_fl = vehicle_row.get('fuelLevel')
                _fuel_err = None
                if _row_fl is not None and not isinstance(_row_fl, bool):
                    try:
                        _fuel_err = float(_row_fl)
                    except (TypeError, ValueError):
                        pass
        else:
            _fuel_err = None
        return {
            'odometer': None,
            'fuelLevel': _fuel_err,
            'batterySoh': None,
            'values': {
                'odometer': dict(null_field),
                'batteryCharge': dict(null_field),
                'batteryHealth': dict(null_field),
                'batteryAge': dict(null_field),
                'tires': None,
                'service': None,
                'faults': None,
            },
            'snapshot': None,
            'snapshotStatus': 'error',
        }

    # ── Determine live-reading basis ──────────────────────────────────────
    data_source = vehicle_row.get('dataSource', 'vehicle-telemetry')
    is_cloud = data_source in ('cloud-telemetry', 'cloud-oem1')
    live_basis = 'feed' if is_cloud else 'live'

    # ── Best available meta timestamp (epoch ms) ──────────────────────────
    # Used as fallback when a signal has no per-signal timestamp.
    meta_ts_ms = _live_ts_ms(live_state, latest_telemetry)

    # ── Extract live scalar values + per-signal timestamps ────────────────
    # W1: combined extractors so value and timestamp always come from the same
    # source.  When the value comes from latest_telemetry, use the row's own
    # 'timestamp' field, not the meta time.
    live_odo, odo_ts = _live_odometer_ts(live_state, latest_telemetry, meta_ts_ms)
    live_fuel, charge_ts = _live_charge_ts(live_state, latest_telemetry, meta_ts_ms)
    # batteryHealth and batteryAge have no live signal in the current stack
    live_health: "float | None" = None
    live_age: "float | None" = None
    health_ts = meta_ts_ms   # no per-signal health in current stack
    age_ts = meta_ts_ms

    # ── No snapshot item: row undated fields + live ───────────────────────
    if snapshot_item is None:
        def _row_or_live(
            row_val: Any,
            live_val: "float | None",
            ts: int,
        ) -> dict:
            # Live wins over row regardless of timestamp when live has a value
            if live_val is not None:
                return {
                    'value': live_val,
                    'asOf': _epoch_ms_to_iso(ts) if ts else None,
                    'basis': live_basis,
                }
            if row_val is not None:
                try:
                    fv = float(row_val) if not isinstance(row_val, bool) else None
                    if fv is not None:
                        return {'value': fv, 'asOf': None, 'basis': 'record'}
                except (TypeError, ValueError):
                    pass
            return {'value': None, 'asOf': None, 'basis': None}

        odo_r = _row_or_live(vehicle_row.get('odometer'), live_odo, odo_ts)
        # W3: fuelLevel from the snapshot's batteryCharge only for electric cars.
        # Non-electric: direct fuelLevel signal → row fuelLevel.
        if _is_electric(vehicle_row):
            chrg_r = _row_or_live(vehicle_row.get('fuelLevel'), live_fuel, charge_ts)
        else:
            live_fl_direct, fl_ts = _live_fuel_level_direct_ts(
                live_state, latest_telemetry, meta_ts_ms
            )
            chrg_r = _row_or_live(vehicle_row.get('fuelLevel'), live_fl_direct, fl_ts)
        # batteryCharge (values block) always uses the charge signal chain
        chrg_snap_r = _row_or_live(vehicle_row.get('fuelLevel'), live_fuel, charge_ts)
        health_r: dict
        row_soh = vehicle_row.get('batterySoh')
        if row_soh is not None:
            try:
                health_r = {'value': float(row_soh), 'asOf': None, 'basis': 'record'}
            except (TypeError, ValueError):
                health_r = {'value': None, 'asOf': None, 'basis': None}
        else:
            health_r = {'value': None, 'asOf': None, 'basis': None}
        age_r: dict = {'value': None, 'asOf': None, 'basis': None}

        return {
            'odometer': odo_r['value'],
            'fuelLevel': chrg_r['value'],
            'batterySoh': health_r['value'],
            'values': {
                'odometer': odo_r,
                'batteryCharge': chrg_snap_r,  # W3: always charge signal chain
                'batteryHealth': health_r,
                'batteryAge': age_r,
                'tires': None,
                'service': None,
                'faults': None,
            },
            'snapshot': None,
            'snapshotStatus': 'none',
        }

    # ── Snapshot item exists: apply precedence per field ─────────────────
    odo_r = _apply_precedence(snapshot_item.get('odometer'), live_odo, odo_ts, live_basis)
    chrg_r = _apply_precedence(snapshot_item.get('batteryCharge'), live_fuel, charge_ts, live_basis)
    # W3: fuelLevel from snapshot batteryCharge only for electric cars.
    # Non-electric: live fuelLevel signal → row fuelLevel (not snapshot charge).
    if _is_electric(vehicle_row):
        fuel_level_r = chrg_r  # electric: fuelLevel = batteryCharge (snapshot/live)
    else:
        live_fl_direct, fl_ts = _live_fuel_level_direct_ts(
            live_state, latest_telemetry, meta_ts_ms
        )
        # For non-electric there is no snapshot fuelLevel; treat as snapshot_field=None
        # so live wins if present, else row value, else null.
        fuel_level_r = _apply_precedence(None, live_fl_direct, fl_ts, live_basis)
        if fuel_level_r['value'] is None:
            row_fl = vehicle_row.get('fuelLevel')
            if row_fl is not None and not isinstance(row_fl, bool):
                try:
                    fuel_level_r = {'value': float(row_fl), 'asOf': None, 'basis': 'record'}
                except (TypeError, ValueError):
                    pass
    health_r = _apply_precedence(snapshot_item.get('batteryHealth'), live_health, health_ts, live_basis)
    age_r = _apply_precedence(snapshot_item.get('batteryAge'), live_age, age_ts, live_basis)

    tires_raw = snapshot_item.get('tires')
    service_raw = snapshot_item.get('service')
    faults_raw = snapshot_item.get('faults')

    snap_meta = {
        'runDate': snapshot_item.get('runDate'),
        'dataThrough': snapshot_item.get('dataThrough'),
        'computedAt': snapshot_item.get('computedAt'),
    }

    return {
        'odometer': odo_r['value'],
        'fuelLevel': fuel_level_r['value'],  # W3: electric=charge, non-electric=fuelLevel
        'batterySoh': health_r['value'],
        'values': {
            'odometer': odo_r,
            'batteryCharge': chrg_r,   # W3: always snapshot batteryCharge
            'batteryHealth': health_r,
            'batteryAge': age_r,
            'tires': _convert_tires(tires_raw) if tires_raw is not None else None,
            'service': _convert_service(service_raw) if service_raw is not None else None,
            'faults': _convert_faults(faults_raw) if faults_raw is not None else None,
        },
        'snapshot': snap_meta,
        'snapshotStatus': snapshot_status,
    }
