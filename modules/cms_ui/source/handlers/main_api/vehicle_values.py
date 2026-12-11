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

- ``live_state['odometer']``   : index.py:1304; unit = miles
  (telemetry_generator.py:237-238 calculates miles_traveled in miles per hour)
- ``live_state['fuelLevel']``  : index.py:1304, aliases index.py:1310;
  unit = percent (0-100)
- ``live_state['metaLastSeenAt']``: index.py `_build_live_vehicle_state`; meta lastSeenAt, epoch ms or ISO (str)
- ``live_state['telemetrySource']``: index.py:1271; from Redis meta.get("source")
- ``latest_telemetry['odometer']``  : index.py:8415 (Redis signal path)
- ``latest_telemetry['fuelLevel']`` : index.py:8415
- ``latest_telemetry['timestamp']`` : index.py:8422-8432; epoch ms
- ``latest_telemetry['source']``    : DDB telemetry row field (simulation_lambda.py:2763)
- Snapshot fields ``odometer/batteryCharge/batteryHealth/batteryAge``:
  each a ``{value, asOf, basis}`` dict; ``value`` is DynamoDB Decimal;
  unit = miles / percent / percent / days respectively (brief § "snapshot item")
"""
from __future__ import annotations

import math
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

_CHARGE_SIGNAL_NAMES = ('soc', 'powertrainEVStateOfCharge', 'battSOC', 'socCurrent', 'ev_soc', 'fuelLevel')
_ODOMETER_SIGNAL_NAMES = ('odometer', 'powertrainOdometer', 'odo')
_KM_TO_MI = 0.621371  # odometer_km → miles (B0.2)

# F25.1: latestTelemetry alias groups — for each pair (canonical, fwe_alias),
# the newest timestamp's value is written under the canonical key.
# Tire tread pairs are included so both the canonical and alias keys survive in
# the output; after decision 1 the frontend reads tires*TreadDepth directly.
_LATEST_TELEMETRY_ALIAS_PAIRS: "tuple[tuple[str, str], ...]" = (
    ('tire_pressure_fl', 'tiresFLPressure'),
    ('tire_pressure_fr', 'tiresFRPressure'),
    ('tire_pressure_rl', 'tiresRLPressure'),
    ('tire_pressure_rr', 'tiresRRPressure'),
    ('tire_tread_fl', 'tiresFLTreadDepth'),
    ('tire_tread_fr', 'tiresFRTreadDepth'),
    ('tire_tread_rl', 'tiresRLTreadDepth'),
    ('tire_tread_rr', 'tiresRRTreadDepth'),
    ('soc', 'powertrainEVStateOfCharge'),
    ('odometer', 'powertrainOdometer'),
    ('coolant_temp', 'powertrainEngineCoolantTemp'),
    ('trunk_locked', 'bodyTrunkLocked'),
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
    name in _ODOMETER_SIGNAL_NAMES wins).  Older aliases (e.g. MQTT `odometer`
    at ts T-1) do not shadow a newer alias (e.g. FleetWise `powertrainOdometer`
    at ts T).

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
                v = float(sig['value'])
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
    # 2. flat live_state (redis-flat values — use meta time)
    v = live_state.get('odometer')
    if v is not None:
        try:
            return float(v), meta_ts_ms
        except (TypeError, ValueError):
            pass
    # 3 + 4. latest_telemetry — use the row's own timestamp
    if latest_telemetry:
        row_ts = _parse_ts_ms(latest_telemetry.get('timestamp')) or 0
        v = latest_telemetry.get('odometer')
        if v is not None:
            try:
                return float(v), row_ts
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

    F25.1: among the SoC-family signals in Tier 1 (soc, powertrainEVStateOfCharge,
    battSOC, socCurrent, ev_soc), the one with the newest per-signal timestamp
    wins. Ties keep list order (earlier name wins). ``fuelLevel`` is Tier 2:
    it wins only when NO Tier 1 signal is present in liveSignals, preserving
    the W1 requirement that value and timestamp always come from the same signal.

    Sources: liveSignals (Tier 1 newest-ts, Tier 2 fallback) → flat live_state
    → latest_telemetry flat → latest_telemetry['signals']['battery_soc'].
    """
    # Tier 1: state-of-charge signals (newest timestamp wins among those present).
    # Tier 2: fuelLevel (fallback when no Tier 1 signal exists).
    _CHARGE_TIER1 = ('soc', 'powertrainEVStateOfCharge', 'battSOC', 'socCurrent', 'ev_soc')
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

    F25.1: after building the flat signal dict, resolves alias groups so the
    canonical (MQTT) key always carries the newest reading:

    - ``tire_pressure_{fl,fr,rl,rr}`` ← newest of itself / ``tires{FL,FR,RL,RR}Pressure``
    - ``tire_tread_{fl,fr,rl,rr}``    ← newest of itself / ``tires{FL,FR,RL,RR}TreadDepth``
    - ``soc``                          ← newest of itself / ``powertrainEVStateOfCharge``
    - ``odometer``                     ← newest of itself / ``powertrainOdometer``
    - ``coolant_temp``                 ← newest of itself / ``powertrainEngineCoolantTemp``
    - ``trunk_locked``                 ← newest of itself / ``bodyTrunkLocked``
    - ``allDoorsLocked``               ← derived from the four door-lock signals when all four
                                         are present AND their minimum timestamp strictly exceeds
                                         ``allDoorsLocked``'s own timestamp (or ``allDoorsLocked``
                                         is absent). Ties keep the original value unchanged.

    Alias pairs are also left under their original key so the frontend can
    read either name safely.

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

    # Resolve alias pairs: newer timestamp wins; tie keeps canonical.
    for canonical, alias in _LATEST_TELEMETRY_ALIAS_PAIRS:
        c_present = canonical in latest
        a_present = alias in latest
        if c_present and a_present:
            if sig_ts.get(alias, 0) > sig_ts.get(canonical, 0):
                latest[canonical] = latest[alias]
                # Update the canonical ts so downstream alias chains are consistent.
                sig_ts[canonical] = sig_ts[alias]
        elif a_present and not c_present:
            latest[canonical] = latest[alias]
            sig_ts[canonical] = sig_ts.get(alias, 0)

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
