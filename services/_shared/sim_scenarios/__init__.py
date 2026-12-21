# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shared scenario library: loader, validator and helpers.

Both deployment units consume this module:
- The simulation Lambda bundle validates scenario names and returns the preset list.
- The vehicle-ECU sidecar image plays scenarios during a drive.

IMPORT RULE
-----------
stdlib only.  The Lambda bundle has no cantools; CAN knowledge lives in
``services/simulation/scenarios/can_binding.py`` only.

ALLOWLIST
---------
``TRACK_FQNS`` — signals an event track may write.
``STEADY_FIXED`` — signals always frozen to their quiet value at trip start.
``STEADY_FIRST_TICK`` — signals frozen to the first tick's value at trip start.
A scenario file may reference signals in this combined set only; anything else is
refused at validation time (spec D12 safety rail).

OLD VSS PATHS (VSS 6.1 alias period)
------------------------------------
Scenario files name signals by path only, so ``validate()`` accepts an old (pre-VSS 6.1)
path as an alias of its new path (spec ``2026-12-07-vss-6-1-signal-alignment`` D8), via
``_shared.vss_aliases.resolve_alias``: a ``steady`` key or an event ``tracks`` key that is
not in its allowlist, but whose renames-file new path is, is accepted with a WARN naming the
old path. ``validate()`` rewrites that key to the new path in place (same position, same
value), so the returned doc, the player, the sidecar and ``index()`` only ever see new paths,
and every later check (prefix, CAN ID, quiet value, DBC range, track rules) runs on the new
path. A path already in the allowlist is never remapped. An old path whose new path is not
allowlisted is refused ``signal_not_allowed`` like any other path; an old path and its new
path in the same block is refused ``signal_duplicate``. The renames file is read only when a
key is not allowlisted; if it is then missing, ``vss_aliases.RenamesUnavailable`` propagates
(fail closed, never "no renames").
"""
from __future__ import annotations

import json
import math
import os
import pathlib
import re
from typing import Collection, Optional

from .. import vss_aliases as _vss_aliases

# ---------------------------------------------------------------------------
# Schema version
# ---------------------------------------------------------------------------

SCHEMA_VERSION: int = 1

# ---------------------------------------------------------------------------
# Name constraint
# ---------------------------------------------------------------------------

NAME_RE: re.Pattern = re.compile(r'^[a-z][a-z0-9_]{2,39}$')

# ---------------------------------------------------------------------------
# Motion signals (spec D4) — owned by the motion model during a scenario drive
# ---------------------------------------------------------------------------

MOTION_FQNS: frozenset = frozenset({
    "Vehicle.Speed",
    "Vehicle.Powertrain.CombustionEngine.Speed",
    "Vehicle.Powertrain.ElectricMotor.Rear.Speed",
    "Vehicle.Acceleration.Longitudinal",
    "Vehicle.CMS.Deceleration",
    "Vehicle.CMS.ADAS.Safety.HarshBraking",
    "Vehicle.CMS.ADAS.Safety.HarshAcceleration",
    "Vehicle.CurrentLocation.Latitude",
    "Vehicle.CurrentLocation.Longitude",
    "Vehicle.CMS.Navigation.Heading",
    "Vehicle.CMS.ADAS.FollowingDistance",
})

# ---------------------------------------------------------------------------
# Track signals — allowed in event ``tracks`` blocks (spec D12)
# ---------------------------------------------------------------------------

TRACK_FQNS: frozenset = frozenset({
    "Vehicle.CMS.ADAS.FCW.IsWarning",
    "Vehicle.CMS.ADAS.AEB.Active",
    "Vehicle.CMS.ADAS.FollowingDistance",
})

# ---------------------------------------------------------------------------
# Steady signals — spec D5
#
# STEADY_FIXED: always overridden to their quiet value.
# STEADY_FIRST_TICK: frozen to the trip's first tick value.
# ---------------------------------------------------------------------------

STEADY_FIXED: dict = {
    "Vehicle.CMS.ADAS.FCW.IsWarning": 0,
    "Vehicle.CMS.ADAS.BSD.Left.IsWarning": 0,
    "Vehicle.CMS.ADAS.BSD.Right.IsWarning": 0,
    "Vehicle.Body.Horn.IsActive": 0,
    "Vehicle.ADAS.ABS.IsEngaged": 0,
    "Vehicle.ADAS.ESC.IsEngaged": 0,
    "Vehicle.CMS.Safety.Airbag.Warning": 0,
    "Vehicle.CMS.Powertrain.RemoteStart.IsActive": 0,
    "Vehicle.CMS.ADAS.AEB.Active": 0,   # spec D5 / Critical fix: pin to 0; track wins inside events
}

STEADY_FIRST_TICK: frozenset = frozenset({
    "Vehicle.CMS.Cabin.Infotainment.PhoneConnected",
    "Vehicle.Body.Lights.LightSwitch",
    "Vehicle.Cabin.HVAC.IsRecirculationActive",
    "Vehicle.Cabin.Seat.Row1.DriverSide.HeatingCooling",
    "Vehicle.CMS.Connectivity.Cellular.NetworkType",
    "Vehicle.Cabin.Door.Row2.DriverSide.IsChildLockActive",
    "Vehicle.Cabin.Door.Row2.PassengerSide.IsChildLockActive",
    "Vehicle.CMS.Powertrain.ElectricMotor.RegenerativeBraking.Level",
    "Vehicle.CMS.Powertrain.Transmission.DriveMode",
    "Vehicle.Powertrain.CombustionEngine.EngineHours",
    "Vehicle.CMS.Chassis.Axle.Row1.Wheel.Left.Tire.TreadDepth",
    "Vehicle.CMS.Chassis.Axle.Row2.Wheel.Left.Tire.TreadDepth",
    "Vehicle.CMS.Chassis.Axle.Row1.Wheel.Right.Tire.TreadDepth",
    "Vehicle.CMS.Chassis.Axle.Row2.Wheel.Right.Tire.TreadDepth",
    "Vehicle.Body.Windshield.Front.WasherFluid.Level",
    "Vehicle.CMS.Powertrain.FuelSystem.FuelType",
    "Vehicle.CMS.Connectivity.OTA.IsUpdateAvailable",
})

# ---------------------------------------------------------------------------
# Combined steady allowlist (used by the validator)
# ---------------------------------------------------------------------------

_STEADY_ALLOWLIST: frozenset = frozenset(STEADY_FIXED.keys()) | STEADY_FIRST_TICK

# Default library path: the ``library/`` folder next to this file.
_DEFAULT_LIBRARY: pathlib.Path = pathlib.Path(__file__).parent / "library"

# Known top-level keys (spec D3 schema)
_TOP_KEYS = frozenset({
    "schemaVersion", "name", "title", "description",
    "minTripSeconds", "motion", "steady", "events",
})

# Known event keys
_EVENT_KEYS = frozenset({
    "name", "atTripFraction", "entrySpeedMph", "leadInSeconds",
    "durationSeconds", "acceleration", "tracks",
})

# Known track-definition keys
_TRACK_DEF_KEYS = frozenset({"interp", "keys"})

# Acceleration bounds (m/s²)
_ACCEL_MIN = -9.0
_ACCEL_MAX = 4.0

# Minimum time before an event's lead-in starts (spec D3: FWE needs ≥ 90 s to
# evaluate at least one cycle before a condition can rise: 2a facts F8, F19)
_MIN_LEAD_IN_OFFSET = 90.0

# Minimum clearance after event end before trip end
_END_MARGIN = 30.0

# Structural bounds (refused outside them)
_EVENT_NAME_RE = re.compile(r'^[a-z][a-z0-9_]{0,39}$')
_ENTRY_MPH_MIN = 5.0
_ENTRY_MPH_MAX = 80.0
_LEAD_IN_MAX = 60.0
_DURATION_MAX = 30.0
_MAX_TRIP_SECONDS = 900.0      # route_length is clamped to 60 points of 15 s
_TEXT_MAX = 500


# ---------------------------------------------------------------------------
# Error type
# ---------------------------------------------------------------------------

class ScenarioError(ValueError):
    """Raised when a scenario document fails validation.

    Attributes
    ----------
    code : str
        Machine-readable error code, one per spec D3 rule.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _is_can_id(key: str) -> bool:
    """Return True if *key* looks like a CAN frame ID rather than a VSS path."""
    # Hex form: 0x...
    if key.startswith("0x") or key.startswith("0X"):
        return True
    # Decimal digits only
    if key.isdigit():
        return True
    return False


def _require_vehicle_prefix(signal: str, context: str) -> None:
    """Raise ScenarioError if *signal* is a CAN ID or lacks the Vehicle. prefix."""
    if _is_can_id(signal):
        raise ScenarioError(
            "invalid_signal_key",
            f"{context}: {signal!r} looks like a CAN frame ID; "
            "use the VSS path (Vehicle.xxx) instead",
        )
    if not signal.startswith("Vehicle."):
        raise ScenarioError(
            "invalid_signal_key",
            f"{context}: {signal!r} is not a Vehicle. VSS path",
        )


def _resolve_block_keys(block: dict, allowlist: Collection[str], context: str) -> None:
    """Rewrite old-path keys of *block* to their new paths, in place, preserving order and values.

    Only ``Vehicle.`` keys outside *allowlist* are looked up (renames entries are all
    ``Vehicle.`` paths), so CAN-ID and other malformed keys reach their own refusal unchanged.
    """
    resolved = []
    changed = False
    for key, value in block.items():
        new = key
        if isinstance(key, str) and key.startswith("Vehicle.") and key not in allowlist:
            new, old = _vss_aliases.resolve_alias(key, allowlist, context=context)
            changed = changed or old is not None
        resolved.append((new, value))
    if not changed:
        return
    seen = set()
    for new, _ in resolved:
        if new in seen:
            raise ScenarioError(
                "signal_duplicate",
                f"{context}: {new!r} appears twice (an old VSS path and its new path)",
            )
        seen.add(new)
    block.clear()
    block.update(resolved)


def _is_number(v) -> bool:
    """A JSON number (int or float), not a bool."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _check_keys_shape(keys, context: str, *, allow_null_value: bool) -> None:
    """Keys must be a non-empty list of [time, value] pairs with numeric times."""
    if not isinstance(keys, list) or not keys:
        raise ScenarioError("key_malformed", f"{context}: keys must be a non-empty list")
    for kv in keys:
        if (not isinstance(kv, list) or len(kv) != 2 or not _is_number(kv[0])
                or not (_is_number(kv[1]) or (allow_null_value and kv[1] is None))):
            raise ScenarioError("key_malformed", f"{context}: key {kv!r} is not [time, value]")


def _validate_track_def(
    signal: str,
    track_def: dict,
    duration_s: float,
    signal_ranges: Optional[dict],
) -> None:
    """Validate a single track definition (interp + keys list)."""
    unknown = set(track_def.keys()) - _TRACK_DEF_KEYS
    if unknown:
        raise ScenarioError(
            "unknown_key",
            f"track {signal!r}: unknown key(s) {unknown}",
        )

    interp = track_def.get("interp")
    if interp not in ("step", "linear"):
        raise ScenarioError(
            "unknown_key",
            f"track {signal!r}: unknown interp {interp!r}; expected 'step' or 'linear'",
        )

    keys = track_def.get("keys")
    _check_keys_shape(keys, f"track {signal!r}", allow_null_value=True)
    prev_t = None
    for i, kv in enumerate(keys):
        t, v = kv[0], kv[1]

        # Keys strictly increasing
        if prev_t is not None and t <= prev_t:
            raise ScenarioError(
                "keys_not_strictly_increasing",
                f"track {signal!r}: time {t} not strictly greater than {prev_t}",
            )
        prev_t = t

        # Keys inside [0, durationSeconds]
        if t < 0 or t > duration_s:
            raise ScenarioError(
                "key_out_of_duration",
                f"track {signal!r}: time {t} outside [0, {duration_s}]",
            )

        # Null only as first value
        if v is None and i > 0:
            raise ScenarioError(
                "null_not_first",
                f"track {signal!r}: null value at position {i} (only position 0 may be null)",
            )

        if v is None:
            continue

        # Step tracks take only 0 or 1
        if interp == "step" and v not in (0, 1):
            raise ScenarioError(
                "step_value_not_binary",
                f"track {signal!r}: step value {v!r} is not 0 or 1",
            )

        # DBC physical range check (only when signal_ranges is provided)
        if signal_ranges and signal in signal_ranges:
            lo, hi = signal_ranges[signal]
            if not (lo <= v <= hi):
                raise ScenarioError(
                    "value_out_of_range",
                    f"track {signal!r}: value {v} outside DBC range [{lo}, {hi}]",
                )


def _validate_acceleration_def(accel_def: dict, duration_s: float) -> None:
    """Validate an acceleration profile dict (spec D3)."""
    if not isinstance(accel_def, dict) or set(accel_def) != {"keys"}:
        raise ScenarioError("acceleration_missing", "acceleration must be {\"keys\": [...]}")
    keys = accel_def.get("keys")
    _check_keys_shape(keys, "acceleration", allow_null_value=False)
    if len(keys) < 2:
        raise ScenarioError("key_malformed", "acceleration: at least two keys")
    prev_t = None
    for kv in keys:
        t, v = kv[0], kv[1]

        # Keys strictly increasing
        if prev_t is not None and t <= prev_t:
            raise ScenarioError(
                "keys_not_strictly_increasing",
                f"acceleration: time {t} not strictly greater than {prev_t}",
            )
        prev_t = t

        # Keys inside [0, durationSeconds]
        if t < 0 or t > duration_s:
            raise ScenarioError(
                "key_out_of_duration",
                f"acceleration: time {t} outside [0, {duration_s}]",
            )

        # Values in [-9.0, 4.0] m/s²
        if not (_ACCEL_MIN <= v <= _ACCEL_MAX):
            raise ScenarioError(
                "acceleration_out_of_range",
                f"acceleration: value {v} outside [{_ACCEL_MIN}, {_ACCEL_MAX}] m/s²",
            )


def _validate_event(
    evt: dict,
    min_trip_s: float,
    signal_ranges: Optional[dict],
    scenario_name: str = "",
) -> None:
    """Validate a single event dict."""
    unknown = set(evt.keys()) - _EVENT_KEYS
    if unknown:
        raise ScenarioError("unknown_key", f"event: unknown key(s) {unknown}")

    if not _EVENT_NAME_RE.match(str(evt.get("name", ""))):
        raise ScenarioError("event_name_invalid", f"event name {evt.get('name')!r} is not {_EVENT_NAME_RE.pattern}")
    at_fraction = evt.get("atTripFraction")
    if not _is_number(at_fraction) or not 0.0 < at_fraction < 1.0:
        raise ScenarioError("event_fraction_invalid", f"event {evt['name']!r}: atTripFraction must be in (0, 1)")
    entry = evt.get("entrySpeedMph")
    if (not isinstance(entry, list) or len(entry) != 2 or not all(_is_number(x) for x in entry)
            or not _ENTRY_MPH_MIN <= entry[0] <= entry[1] <= _ENTRY_MPH_MAX):
        raise ScenarioError("entry_speed_invalid",
                            f"event {evt['name']!r}: entrySpeedMph must be [lo, hi] within "
                            f"[{_ENTRY_MPH_MIN}, {_ENTRY_MPH_MAX}] mph, lo <= hi")
    lead_in = evt.get("leadInSeconds")
    if not _is_number(lead_in) or not 0.0 <= lead_in <= _LEAD_IN_MAX:
        raise ScenarioError("lead_in_invalid", f"event {evt['name']!r}: leadInSeconds must be in [0, {_LEAD_IN_MAX}]")
    duration_s = evt.get("durationSeconds")
    if not _is_number(duration_s) or not 0.0 < duration_s <= _DURATION_MAX:
        raise ScenarioError("duration_invalid", f"event {evt['name']!r}: durationSeconds must be in (0, {_DURATION_MAX}]")
    if "acceleration" not in evt:
        raise ScenarioError("acceleration_missing", f"event {evt['name']!r}: acceleration is required")
    tracks_raw = evt.get("tracks", {})
    if not isinstance(tracks_raw, dict):
        raise ScenarioError("tracks_invalid", f"event {evt['name']!r}: tracks must be an object")

    # Early-placement check: lead-in start must be ≥ 90 s from trip start
    lead_in_start = at_fraction * min_trip_s - lead_in
    if lead_in_start < _MIN_LEAD_IN_OFFSET:
        raise ScenarioError(
            "event_too_early",
            f"event '{evt.get('name')}': lead-in starts at {lead_in_start:.1f} s "
            f"(< {_MIN_LEAD_IN_OFFSET} s); "
            f"increase atTripFraction or decrease leadInSeconds",
        )

    # Late-placement check: event end + 30 s must fit before minTripSeconds
    event_end = at_fraction * min_trip_s + duration_s
    if event_end + _END_MARGIN > min_trip_s:
        raise ScenarioError(
            "event_too_late",
            f"event '{evt.get('name')}': ends at {event_end:.1f} s, "
            f"+{_END_MARGIN} s clearance would exceed minTripSeconds={min_trip_s}",
        )

    # Acceleration
    _validate_acceleration_def(evt.get("acceleration"), duration_s)

    # Tracks (old VSS paths resolved to their new paths first; spec 6.1 D8)
    tracks = evt.get("tracks") or {}
    _resolve_block_keys(tracks, TRACK_FQNS,
                        f"scenario {scenario_name!r} event {evt['name']!r} tracks")
    for signal, track_def in tracks.items():
        if not isinstance(track_def, dict):
            raise ScenarioError("tracks_invalid", f"track {signal!r} must be an object")
        _require_vehicle_prefix(signal, "track")
        if signal not in TRACK_FQNS:
            raise ScenarioError(
                "signal_not_allowed",
                f"track signal {signal!r} is not in TRACK_FQNS allowlist",
            )
        _validate_track_def(signal, track_def, duration_s, signal_ranges)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def validate(doc: dict, *, signal_ranges: Optional[dict] = None) -> dict:
    """Validate a scenario document against the schema (spec D3).

    Parameters
    ----------
    doc:
        A dict parsed from a scenario JSON file.
    signal_ranges:
        Optional mapping of VSS FQN → (min, max) physical range.  When
        provided, track values are checked against these bounds.

    Returns
    -------
    The same *doc* dict (pass-through convenience), with any old VSS path key in
    ``steady`` or an event's ``tracks`` rewritten in place to its new path (see the
    module docstring).

    Raises
    ------
    ScenarioError
        On the first validation failure, with a ``code`` attribute naming the
        specific rule violated.
    """
    if not isinstance(doc, dict):
        raise ScenarioError("doc_invalid", "a scenario must be a JSON object")
    # Schema version
    version = doc.get("schemaVersion")
    if version != SCHEMA_VERSION:
        raise ScenarioError(
            "schema_version_unsupported",
            f"schemaVersion {version!r} is not supported; expected {SCHEMA_VERSION}",
        )

    # Unknown top-level keys
    unknown = set(doc.keys()) - _TOP_KEYS
    if unknown:
        raise ScenarioError("unknown_key", f"unknown top-level key(s): {unknown}")

    # Name
    name = doc.get("name", "")
    if not NAME_RE.match(str(name)):
        raise ScenarioError(
            "invalid_name",
            f"name {name!r} does not match {NAME_RE.pattern}",
        )

    for field in ("title", "description"):
        text = doc.get(field)
        if not isinstance(text, str) or not text.strip() or len(text) > _TEXT_MAX:
            raise ScenarioError("text_invalid", f"{field} must be a non-empty string of at most {_TEXT_MAX} chars")

    if doc.get("motion") != "route":
        raise ScenarioError("motion_unsupported", f"motion {doc.get('motion')!r}: only 'route' in schema 1")

    min_trip = doc.get("minTripSeconds")
    if not _is_number(min_trip) or not 0 < min_trip <= _MAX_TRIP_SECONDS:
        raise ScenarioError("min_trip_invalid", f"minTripSeconds must be in (0, {_MAX_TRIP_SECONDS:.0f}]")

    # Steady signals
    steady = doc.get("steady", {})
    if not isinstance(steady, dict):
        raise ScenarioError("steady_invalid", "steady must be an object")
    _resolve_block_keys(steady, _STEADY_ALLOWLIST, f"scenario {name!r} steady")
    for signal, value in steady.items():
        _require_vehicle_prefix(signal, "steady")
        if not _is_number(value):
            raise ScenarioError("steady_invalid", f"steady {signal!r}: value must be a number")
        if signal not in _STEADY_ALLOWLIST:
            raise ScenarioError(
                "signal_not_allowed",
                f"steady signal {signal!r} is not in the allowlist",
            )
        # STEADY_FIXED signals may only carry their quiet value (spec D5 / Suggestion).
        # STEADY_FIRST_TICK signals accept any numeric value.
        if signal in STEADY_FIXED and value != STEADY_FIXED[signal]:
            raise ScenarioError(
                "steady_not_quiet",
                f"steady {signal!r}: is in STEADY_FIXED and must hold its quiet "
                f"value {STEADY_FIXED[signal]!r}; got {value!r}",
            )

    # Events
    events = doc.get("events")
    if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
        raise ScenarioError("events_invalid", "events must be a list of objects")
    names = [e.get("name") for e in events]
    if len(set(names)) != len(names):
        raise ScenarioError("event_name_duplicate", f"event names must be unique: {names}")
    min_trip_s = float(min_trip)
    for evt in events:
        _validate_event(evt, min_trip_s, signal_ranges, name)

    return doc


def load_library(
    path: Optional[str] = None,
    *,
    signal_ranges: Optional[dict] = None,
) -> dict:
    """Load and validate every ``*.json`` file in *path*.

    Parameters
    ----------
    path:
        Directory to scan.  Defaults to the ``library/`` folder bundled with
        this package.
    signal_ranges:
        Passed through to ``validate()``.

    Returns
    -------
    A dict mapping scenario *name* (the file stem) to the validated document.

    Raises
    ------
    ScenarioError
        If any file fails validation, or if ``doc["name"]`` does not match the
        file stem (names are canonical — the file name wins).
    """
    lib_path = pathlib.Path(path) if path is not None else _DEFAULT_LIBRARY
    library: dict = {}
    for entry in sorted(lib_path.iterdir()):
        if entry.suffix != ".json":
            continue
        stem = entry.stem
        with entry.open("r", encoding="utf-8") as fh:
            doc = json.load(fh)
        # Name in the document must match the file stem (spec D3)
        if doc.get("name") != stem:
            raise ScenarioError(
                "name_mismatch",
                f"scenario file {entry.name!r}: "
                f"doc name {doc.get('name')!r} != file stem {stem!r}",
            )
        validate(doc, signal_ranges=signal_ranges)
        library[stem] = doc
    return library


def index(library: dict) -> list:
    """Return a preset-list representation of *library*.

    Each element has ``name``, ``title``, ``description`` and
    ``minRouteLength`` (``min_route_length(doc)``: ``ceil(minTripSeconds / 15) + 1``).  The list is
    sorted by name.

    Parameters
    ----------
    library:
        Output of ``load_library()``.
    """
    result = []
    for name in sorted(library):
        doc = library[name]
        result.append({
            "name": name,
            "title": doc.get("title", ""),
            "description": doc.get("description", ""),
            "minRouteLength": min_route_length(doc),
        })
    return result


def min_route_length(doc: dict) -> int:
    """Return the minimum number of route points needed for *doc*.

    A trip of *n* points lasts *(n − 1) × 15* s, so to cover at least
    ``minTripSeconds`` the route must have ``ceil(minTripSeconds / 15) + 1``
    points.
    """
    return math.ceil(doc.get("minTripSeconds", 0) / 15) + 1
