# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live-tier daily planner: safety constants and run-envelope builder.

Part 1 (task 6.2a): constants and the run envelope only.  Day-planning logic
(trip selection, per-day schedule) is not yet implemented.

Deterministic seam
------------------
This module guards the boundary between the scheduled live-tier simulation and
AVX's triage classifier.  A planned run must never produce telemetry or DTC
codes that trigger a stop-driving (P0) directive on a demo driver's phone.
All safety thresholds are pinned against AVX TenantThresholds defaults from
commit fa4fb46 and must not be changed without re-running the test suite.
"""
from __future__ import annotations

import hashlib
import os
from typing import Any

# ---------------------------------------------------------------------------
# Safety constants
# Spec 1.7; thresholds pinned from AVX TenantThresholds (types.py, fa4fb46).
# ---------------------------------------------------------------------------

#: Minimum planned battery SoC (%).
#: Keeps ≥ 10 pt above the AVX P0 threshold (5 %; TenantThresholds.battery_soc_p0_pct).
#: Spec 1.7 item 2: planner minimum ≥ 15 %.
MIN_BATTERY_SOC_PCT: float = 20.0

#: Maximum planned coolant temperature (°C).
#: Must stay below the P1 band floor (115 °C; TenantThresholds.coolant_temp_p1_c,
#: types.py:66) because the predictive escalator (classifier.py:276-290) raises
#: P1 to P0 for Meridian tenants with predictiveMaintenanceWeight=escalator-one-tier.
MAX_COOLANT_TEMP_C: float = 105.0

#: Maximum planned oil temperature (°C).
#: Must stay below the P1 band floor (140 °C; TenantThresholds.oil_temp_p1_c,
#: types.py:76) for the same predictive-escalator reason.
MAX_OIL_TEMP_C: float = 125.0

#: When True the simulator would randomly emit C1234 (Brake system fault, AVX P0).
#: MUST remain False: enabling it in a scheduled run would trigger stop-driving.
C1234_RANDOM_SCENARIO_ENABLED: bool = False

#: Default safety-event rate used when a fleet type is not in the duty-cycle table.
DEFAULT_SAFETY_RATE: float = 0.02

#: Version string embedded in every plan dict for traceability.
PLAN_VERSION: str = "live-plan-v1"

# ---------------------------------------------------------------------------
# Safety property: P0 codes the planner must never emit
# ---------------------------------------------------------------------------
#: Codes that grade P0 (stop-driving) in the pinned AVX severity table.
#: Source: AVX lambdas/shared/dtc_severity.yaml, commit 325ab3a0 (C2206 added
#: 2026-12-09; the rest unchanged since fa4fb46).
#: Safety property: any code here triggers a stop-driving directive on a demo
#: driver's phone.  No entry in FAULT_ALLOWLIST may intersect this set.
P0_EXCLUDED_CODES: frozenset[str] = frozenset({
    "B0001_FIRE",
    "C1234",
    "C2206",
    "P0217",
    "P0520",
    "P0700",
    "P0A80",
    "U3000",
    "U3000_CRASH",
})

# ---------------------------------------------------------------------------
# Correctness property: planted code family prefixes (ADP stage D)
# ---------------------------------------------------------------------------
#: First-4-char prefixes used by ADP fleet_fault_events planted patterns.
#: Source: ADP platform-foundation/source/data-products/fleet_fault_events/
#:         fleet_fault_events/plants.py PLANTED_CODE_FAMILIES, commit cc675516.
#: Correctness property, not safety: a simulated fault whose prefix matches a
#: planted family corrupts the FI evaluation answer key (S1 disjointness rule).
PLANTED_FAMILY_PREFIXES: tuple[str, ...] = (
    "P0A0",
    "P1A0",
    "P1B1",
    "U007",
    "P0AA",
    "P0A7",
    "P1AB",
    "P1B0",
)

# ---------------------------------------------------------------------------
# Fault allowlist
# ---------------------------------------------------------------------------
#: DTC codes the simulator may emit in live-tier scheduled runs.
#: Requirements:
#:   1. Grade P2 or lower in the AVX severity table (safety).
#:   2. Not in P0_EXCLUDED_CODES (safety).
#:   3. First 4 chars must not match any PLANTED_FAMILY_PREFIXES (correctness).
FAULT_ALLOWLIST: tuple[str, ...] = (
    "P0420",
    "P0171",
    "P0442",
    "P0562",
    "C0035",
)

# ---------------------------------------------------------------------------
# Duty-cycle integrity digest
# ---------------------------------------------------------------------------
#: SHA-256 of deployment/config/duty_cycle.yaml (byte-exact).
#: load_duty_cycle() raises ValueError when the on-disk digest differs.
#: Update together with the file whenever the duty-cycle table changes.
DUTY_CYCLE_SHA256: str = (
    "11fb5bcbf997c48c4687c83ec54696480eab821566890cb44ec8079139678cc1"
)

# ---------------------------------------------------------------------------
# Internal path resolution
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
# live_tier/ → simulation/ → services/ → <repo root>
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_DEFAULT_DUTY_CYCLE_PATH = os.path.join(
    _REPO_ROOT, "deployment", "config", "duty_cycle.yaml"
)


# ---------------------------------------------------------------------------
# Duty-cycle loader
# ---------------------------------------------------------------------------

def load_duty_cycle(path: str | None = None) -> dict[str, Any]:
    """Load and integrity-validate the duty-cycle table.

    Resolution order for the file:
      1. ``duty_cycle.json`` beside this file (written by the asset bundler;
         accepted only when its ``_source_sha256`` matches DUTY_CYCLE_SHA256).
      2. ``path`` argument, if given.
      3. Env var ``LIVE_TIER_DUTY_CYCLE_PATH``.
      4. ``duty_cycle.yaml`` in the same directory as this file.
      5. ``<repo root>/deployment/config/duty_cycle.yaml``.

    The Lambda runtime ships no PyYAML; importing yaml is deferred to the YAML
    path only so the JSON fast-path works without it.

    Raises:
        FileNotFoundError: no candidate path resolves to an existing file.
        ValueError: the resolved file's SHA-256 does not match DUTY_CYCLE_SHA256,
            or a JSON sidecar's ``_source_sha256`` does not match.
    """
    # ------------------------------------------------------------------
    # Fast-path: duty_cycle.json beside this file (Lambda asset bundler).
    # The bundler writes {"_source_sha256": <sha256 of yaml bytes>, "table": {...}}.
    # We accept it only when its _source_sha256 matches our pinned constant,
    # which guarantees the YAML source was not changed without updating both.
    # Skipped when an explicit path is given: explicit path takes priority (S-L4).
    # ------------------------------------------------------------------
    if not path:
        _json_path = os.path.join(_HERE, "duty_cycle.json")
        if os.path.isfile(_json_path):
            import json as _json_mod  # stdlib, always available
            with open(_json_path, "rb") as _jf:
                _jdata = _json_mod.loads(_jf.read())
            _src_sha = _jdata.get("_source_sha256", "")
            if _src_sha != DUTY_CYCLE_SHA256:
                raise ValueError(
                    f"duty_cycle.json _source_sha256 mismatch.\n"
                    f"  Expected : {DUTY_CYCLE_SHA256}\n"
                    f"  Got      : {_src_sha}\n"
                    f"  File     : {_json_path}\n"
                    "Regenerate duty_cycle.json from the current duty_cycle.yaml."
                )
            return _jdata["table"]

    # ------------------------------------------------------------------
    # YAML path — only reached when no JSON sidecar exists.
    # ------------------------------------------------------------------
    import yaml  # noqa: PLC0415 — lazy; not available in the Lambda runtime

    candidates: list[str] = []
    if path:
        candidates.append(path)
    env_path = os.environ.get("LIVE_TIER_DUTY_CYCLE_PATH")
    if env_path:
        candidates.append(env_path)
    candidates.append(os.path.join(_HERE, "duty_cycle.yaml"))
    candidates.append(_DEFAULT_DUTY_CYCLE_PATH)

    resolved: str | None = None
    for candidate in candidates:
        if os.path.isfile(candidate):
            resolved = candidate
            break

    if resolved is None:
        raise FileNotFoundError(
            f"duty_cycle.yaml not found in any candidate path: {candidates}"
        )

    raw = open(resolved, "rb").read()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != DUTY_CYCLE_SHA256:
        raise ValueError(
            f"duty_cycle.yaml digest mismatch.\n"
            f"  Expected : {DUTY_CYCLE_SHA256}\n"
            f"  Got      : {digest}\n"
            f"  File     : {resolved}\n"
            "Update DUTY_CYCLE_SHA256 in planner.py whenever duty_cycle.yaml changes."
        )

    return yaml.safe_load(raw.decode("utf-8"))


# ---------------------------------------------------------------------------
# Telemetry envelope
# ---------------------------------------------------------------------------

def get_telemetry_envelope() -> dict[str, Any]:
    """Return min/max telemetry bounds for a live-tier run.

    All values stay below both the AVX P0 AND P1 thresholds so the simulator
    cannot produce a stop-driving or predictive-escalation directive.

    Returns:
        dict with keys: min_battery_soc_pct, max_coolant_temp_c,
        max_oil_temp_c, abs_status_ok.
    """
    return {
        "min_battery_soc_pct": MIN_BATTERY_SOC_PCT,
        "max_coolant_temp_c": MAX_COOLANT_TEMP_C,
        "max_oil_temp_c": MAX_OIL_TEMP_C,
        "abs_status_ok": True,
    }


# ---------------------------------------------------------------------------
# Plan builder
# ---------------------------------------------------------------------------

_DUTY_CYCLE_CACHE: dict[str, Any] | None = None


def _cached_duty_cycle() -> dict[str, Any]:
    """Return the duty-cycle table, loading and caching it on first call."""
    global _DUTY_CYCLE_CACHE
    if _DUTY_CYCLE_CACHE is None:
        _DUTY_CYCLE_CACHE = load_duty_cycle()
    return _DUTY_CYCLE_CACHE


def safety_rate_ceiling(duty_cycle: dict[str, Any] | None = None) -> float:
    """Return the largest ``safety_event_rate`` across all fleet types.

    Fix B3: the dispatcher uses this ceiling to validate ``safetyRate`` on plan
    items before starting them.  Computing it from the same table the planner
    uses ensures the ceiling tracks any future duty-cycle updates automatically.

    Args:
        duty_cycle: Pre-loaded table (default: the cached duty cycle).

    Returns:
        Maximum ``safety_event_rate`` in the table, or ``DEFAULT_SAFETY_RATE``
        if no row carries the field.
    """
    table = duty_cycle if duty_cycle is not None else _cached_duty_cycle()
    rates = [
        float(row["safety_event_rate"])
        for row in table.values()
        if isinstance(row, dict) and "safety_event_rate" in row
    ]
    return max(rates) if rates else DEFAULT_SAFETY_RATE


def build_plan(
    vehicle_id: str,
    fleet_type: str,
    plan_date: str | None = None,
) -> dict[str, Any]:
    """Build a run-envelope plan dict for one vehicle.

    Day-planning (trip selection, scheduling) is not yet implemented; this
    returns the safety envelope and duty-cycle rate only.

    Args:
        vehicle_id: The vehicle identifier.
        fleet_type: CMS fleet-type slug (e.g. ``"demo-lastmile-delivery"``).
            Unknown fleet types fall back to DEFAULT_SAFETY_RATE.
        plan_date:  ISO-8601 date (``"YYYY-MM-DD"``).  ``None`` defers to the
            caller.

    Returns:
        A dict the simulator can consume directly.  Keys:
        vehicle_id, fleet_type, plan_date, plan_version, safety_rate,
        min_battery_soc_pct, max_coolant_temp_c, max_oil_temp_c,
        scenarios, random_maintenance_rate, progressive_degradation.
    """
    table = _cached_duty_cycle()
    row = table.get(fleet_type, {})
    safety_rate: float = row.get("safety_event_rate", DEFAULT_SAFETY_RATE)

    return {
        "vehicle_id": vehicle_id,
        "fleet_type": fleet_type,
        "plan_date": plan_date,
        "plan_version": PLAN_VERSION,
        "safety_rate": safety_rate,
        "min_battery_soc_pct": MIN_BATTERY_SOC_PCT,
        "max_coolant_temp_c": MAX_COOLANT_TEMP_C,
        "max_oil_temp_c": MAX_OIL_TEMP_C,
        "scenarios": [],
        "random_maintenance_rate": 0.0,
        "progressive_degradation": False,
    }



# ── Day planning (task 6.2 part 2) ────────────────────────────────────────────
#
# plan_vehicle_day() is a pure function of (vehicle, plan_date, inputs, plan
# version): no clock, no randomness, no AWS. Every draw is a sha256 of
# (vehicleId, plan_date, plan_version, purpose), so re-planning a day gives a
# byte-identical plan (I5). The rental rules mirror Group 5's backfill
# (deployment/scripts/backfill_managed_fleet_history.py: _duty_window_utc,
# _place_in_window, _booked_segments, _rental_trip_count,
# _split_across_segments, rental_drives_on_day); a test compares the two on shared inputs.
# The rental drive-day draw is the one draw not keyed on plan_version (task 5.5 (a)): every
# writer must agree on which booked days drive.

import datetime as _dt
import json as _json
import math as _math
from zoneinfo import ZoneInfo as _ZoneInfo

_UTC = _dt.timezone.utc

#: Faults are OFF at step 1 (group6-notes G6-D7): the clear path the spec names
#: is main_api's Cognito route in another Lambda. plan_vehicle_day() refuses a
#: positive fault_rate while this is False, so "off" is executable, not a comment.
FAULTS_ENABLED: bool = False

#: FWE vehicles drive planned trips in the staggered live tier (task 5.3).
#: True as of Fix Group L1 (L3-C1): the warm-agent 409 is lifted for live-tier
#: starts (simulation_lambda.py, lane F-C2), and the flag is set here so
#: plan_vehicle_day(is_fwe=True) produces drive items for the stagger.
#: Individual callers that need the old disabled behaviour must patch it
#: explicitly; plan_live_tier_day no longer flips the global (L3-S6).
FWE_LIVE_DRIVES_ENABLED: bool = True

# ---------------------------------------------------------------------------
# FWE slot management (task 5.3; decisions.md 2026-10-22)
# ---------------------------------------------------------------------------

#: Total FWE agent slots on the shared ECS cluster (vcan0–vcan9).
CLUSTER_FWE_SLOTS: int = 10

#: Slots kept free for manual runs and demos; live-tier agents use the rest.
#: F25.3: lowered from 2 to 1 (issue 2026-10-30-dispatcher-host-reboot-stops-all-day-agents).
#: With CLUSTER_FWE_SLOTS=10 and one all-day agent (Marcus/MRDN0000000000015), this gives
#: live_tier_cap(1) = 10 − 1 − 1 = 8 live-tier slots — one more than the old cap of 7.
LIVE_TIER_RESERVE_SLOTS: int = 1

#: 5 minutes: the dispatcher starts the FWE agent this many seconds before
#: the drive's planned startAt.  Also used as the occupancy tail margin.
AGENT_LEAD_S: int = 300

#: 5 minutes: the dispatcher stops the agent this many seconds after the
#: drive's planned endAt (agentStopAt), plus one dispatcher tick of stop lag.
AGENT_TAIL_S: int = 300

#: One dispatcher tick of stop lag added to the planner's occupancy window end.
#: The dispatcher sends stop on the heal pass (the tick *after* endAt), so the
#: agent occupies [agentStartAt, agentStopAt + AGENT_STOP_LAG_S].  The planner
#: must account for this extra 5 minutes to avoid placing a new start while the
#: previous agent is still being stopped (L3-W1 "stop tick").
AGENT_STOP_LAG_S: int = AGENT_TAIL_S  # one dispatcher tick = 300 s

#: Default number of non-live-tier FWE agents counted at plan time.
#: In the current demo setup Marcus's all-day agent (MRDN0000000000015) is always
#: running, so n_non_live_tier ≥ 1 → cap = CLUSTER_FWE_SLOTS − LIVE_TIER_RESERVE_SLOTS − 1 = 8.
#: Override via plan_live_tier_day(n_non_live_tier=...) or run_planner(n_non_live_tier=...).
FWE_N_NON_LIVE_TIER_DEFAULT: int = 1

#: ECS RunTask ``startedBy`` on every agent the live tier starts (``_agent_start`` with
#: ``live_tier`` set writes the same string). The plan-time count of non-live-tier agents
#: excludes tasks carrying it (group5-lane-notes.md, Fix Group L1 "Cap accounting").
LIVE_TIER_STARTED_BY: str = "cms-live-tier"


def live_tier_cap(n_non_live_tier: int) -> int:
    """Max simultaneous live-tier FWE agents given *n_non_live_tier* occupied slots.

    Returns ``max(0, CLUSTER_FWE_SLOTS − LIVE_TIER_RESERVE_SLOTS − n_non_live_tier)``.
    Floored at 0: a value of 0 means no live-tier agent may start.

    Mutations caught
    ----------------
    * Reserve dropped to 0 → cap inflated; test_dispatcher_one_slot_reserve detects it.
    * Negative cap allowed → capacity appears unlimited; floor at 0 prevents this.
    """
    return max(0, CLUSTER_FWE_SLOTS - LIVE_TIER_RESERVE_SLOTS - n_non_live_tier)


#: G6-D11: one planned trip per FWE-off drive item (the live tier runs one
#: real simulation per dispatch slot). The dispatcher reads this constant to
#: validate plan items before starting them; a value ≠1 would indicate a
#: stale or corrupted plan row.
TRIPS_PER_DRIVE_ITEM: int = 1

#: Battery model. The planner keeps its own planned state of charge so it can
#: place charge stops; the simulator enforces MIN_BATTERY_SOC_PCT as a floor too.
START_SOC_PCT: float = 80.0            # D5: the set charge a live period returns to
#: Each UTC day starts at a deterministic draw in this range: what that night's depot
#: session restored. Tonight's depot session charges to tomorrow's draw (G6-D9).
DAY_START_SOC_RANGE: tuple[float, float] = (40.0, 80.0)
CHARGE_THRESHOLD_PCT: float = 35.0     # on-duty public stop when the next trip would cross it
DEFAULT_BATTERY_KWH: float = 75.0
EFFICIENCY_KWH_PER_MILE: float = 0.30
PUBLIC_CHARGE_KW: float = 50.0         # dc_fast (>= 50 kW, D5 tariff band)
DEPOT_CHARGE_KW: float = 11.0          # l2
DEPOT_DELAY_MIN: int = 15              # off-duty depot session starts after the last trip
#: A depot top-up shorter than this is not planned. A whole-second duration can round to 0,
#: and charging_session_writer.build_session refuses end == start, so the dispatcher marked
#: the item FAILED (issue 2026-10-17-planner-zero-length-depot-session). 60 s at 11 kW is
#: ~0.18 kWh; the next day's start SoC is drawn independently (day_start_soc).
DEPOT_MIN_SESSION_S: int = 60
#: ADP's depot tariff peak window: local [start, end) hours in the fleet's pricing zone
#: (depot_peak_zone). A copy of ADP ``fleet_cost_events/generator.py``
#: ``_DEPOT_PEAK_WINDOW_LOCAL``; tests/test_depot_offpeak.py pins it to ADP main. ADP prices a
#: depot session ``peak`` when at least half of it falls inside, so a depot session starts no
#: earlier than the end of the duty day's window (depot_start; CMS issue
#: 2026-11-02-depot-charging-at-peak).
DEPOT_PEAK_WINDOW_LOCAL: tuple[int, int] = (16, 21)

#: FWE host refresh (08:00 UTC daily ASG refresh, D10): no FWE work starts or
#: runs inside [07:45, 08:30) UTC.
FWE_REFRESH_WINDOW_UTC: tuple[tuple[int, int], tuple[int, int]] = ((7, 45), (8, 30))

#: The simulator samples one GPS point every 15 s; _start clamps to [5, 60].
_ROUTE_POINT_SECONDS: int = 15
_ROUTE_POINTS_MIN, _ROUTE_POINTS_MAX = 5, 60

#: Longest drive the simulator routes in full, in miles. One trip is at most 29 minutes of
#: 15 s frames (TripProcessor closes an older ACTIVE trip as stale) with no hop over
#: 100 km/h, and the simulator routes a longer plan to 90% of that: 43.5 km, 27.03 mi
#: (realtime_telemetry_simulator._planned_route_plan). A trip planned longer is split into
#: equal legs of at most this many miles, so the miles driven match the plan (backlog row
#: "Long rental plans short"). test_rental_legs.py pins it to the simulator's constants.
MAX_MILES_PER_DRIVE: float = 27.0
#: How long after its planned start the dispatcher may still start a drive (it retries a
#: retryable failure inside this window); past it, the drive is MISSED. dispatcher.py reads it.
DRIVE_START_WINDOW_S: int = 30 * 60
#: Least gap between two legs of a split trip. A leg can start as late as the end of its
#: start window, and its task takes a few minutes to start, so the next leg starts no
#: earlier than that after the previous leg's planned end.
LEG_GAP_S: float = DRIVE_START_WINDOW_S + 5 * 60.0

_EV_FUEL_TYPES = frozenset({"electric", "ev", "bev"})


class PlanInputError(ValueError):
    """A required planning input is missing or malformed; the vehicle is not planned."""


class BookingsUnavailable(PlanInputError):
    """Rental bookings for the day are unsettled or unreadable (U4: no booking, no trip)."""


class PlanSafetyError(AssertionError):
    """A planned value would cross the safety envelope; never written."""


def _draw(vehicle_id: str, plan_date: str, plan_version: str, purpose: str) -> float:
    """Deterministic draw in [0, 1) from sha256 of the plan key and a purpose."""
    h = hashlib.sha256(f"{vehicle_id}|{plan_date}|{plan_version}|{purpose}".encode()).digest()
    return int.from_bytes(h[:8], "big") / float(1 << 64)


def _iso(ts: _dt.datetime) -> str:
    return ts.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(value: str) -> _dt.datetime:
    ts = _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=_UTC)
    return ts.astimezone(_UTC)


def _utc_day(plan_date: str) -> tuple[_dt.datetime, _dt.datetime]:
    d = _dt.date.fromisoformat(plan_date)
    start = _dt.datetime(d.year, d.month, d.day, tzinfo=_UTC)
    return start, start + _dt.timedelta(days=1)


def _duty_window_utc(plan_date: str, operating_hours: list, tz: _ZoneInfo):
    """The local duty window of local date ``plan_date``, clipped to that UTC day."""
    d = _dt.date.fromisoformat(plan_date)
    base = _dt.datetime(d.year, d.month, d.day, tzinfo=tz)
    ls = base + _dt.timedelta(hours=int(operating_hours[0]))
    le = base + _dt.timedelta(hours=int(operating_hours[1]))
    ds, de = _utc_day(plan_date)
    ws, we = max(ls.astimezone(_UTC), ds), min(le.astimezone(_UTC), de)
    return (ws, we) if we > ws else None


def _place_in_window(ws, we, n: int, duration_s: float) -> list:
    """Start times for n equal trips centred in equal slots of [ws, we); None if one does not fit."""
    slot = (we - ws).total_seconds() / max(n, 1)
    if duration_s > slot:
        return [None] * n
    return [ws + _dt.timedelta(seconds=int(k * slot + (slot - duration_s) / 2.0)) for k in range(n)]


def _booked_segments(bookings: list, plan_date: str) -> list:
    """Fulfilled bookings of this VIN clipped to the UTC day, in start order."""
    ds, de = _utc_day(plan_date)
    segs = []
    for b in bookings:
        if b.get("outcome") != "fulfilled":
            continue
        s, e = max(_parse_ts(b["start_at"]), ds), min(_parse_ts(b["end_at"]), de)
        if e > s:
            segs.append((s, e, str(b.get("location_id") or "")))
    return sorted(segs)


def _segment_location(seg_loc: str, home: dict, locations: dict | None):
    """The booking's location: the vehicle's own when it matches or is unnamed,
    else from ``locations``; None (segment skipped) when unknown."""
    if not seg_loc or seg_loc == home.get("locationId"):
        return home
    loc = (locations or {}).get(seg_loc)
    if not loc or loc.get("latitude") is None or loc.get("longitude") is None:
        return None
    return loc


def _rental_trip_count(segments: list, trips_per_day: int, window_h: float) -> int:
    booked_h = sum((e - s).total_seconds() for s, e in segments) / 3600.0
    return max(len(segments), round(trips_per_day * min(1.0, booked_h / window_h)))


def _rental_drives_on_day(vehicle_id: str, plan_date: str, days_per_week: float) -> bool:
    """Whether a booked rental vehicle drives on UTC day ``plan_date`` (stage 2 task 5.5 (a)).

    sha256("rental-drive-day|<vehicleId>|<YYYY-MM-DD>")[:8] / 2**64 < days_per_week / 7,
    the backfill's ``rental_drives_on_day`` (a test pins the two equal). The key holds no
    plan version on purpose: the backfill, the top-up and this planner agree on every day.
    """
    share = float(days_per_week) / 7.0
    if not 0.0 < share <= 1.0:
        raise PlanInputError(f"rental days_per_week must be in (0, 7], got {days_per_week!r}")
    day = _dt.date.fromisoformat(plan_date).isoformat()
    h = hashlib.sha256(f"rental-drive-day|{vehicle_id}|{day}".encode()).digest()
    return int.from_bytes(h[:8], "big") / float(1 << 64) < share


def _legs(trip_miles: float) -> int:
    """How many drives a planned trip of ``trip_miles`` takes (each <= MAX_MILES_PER_DRIVE)."""
    return max(1, _math.ceil(trip_miles / MAX_MILES_PER_DRIVE))


def _place_trips(ws, we, n: int, trip_miles: float, speed_mph: float) -> list:
    """(start, miles) of n trips of ``trip_miles`` in [ws, we), as _place_in_window places them.

    A trip longer than one simulator run becomes equal legs (_legs), each its own drive,
    at least LEG_GAP_S apart. If the legs do not fit that far apart, the trips are planned
    whole, as before the split: the simulator then routes each to its 27-mile cap and logs
    it, which is no worse than planning nothing.
    """
    legs = _legs(trip_miles)
    if legs > 1:
        leg_miles = trip_miles / legs
        starts = _place_in_window(ws, we, n * legs, leg_miles / speed_mph * 3600.0 + LEG_GAP_S)
        if any(st is not None for st in starts):
            return [(st, leg_miles) for st in starts if st is not None]
    return [(st, trip_miles) for st in _place_in_window(ws, we, n, trip_miles / speed_mph * 3600.0)
            if st is not None]


def _split_across_segments(n: int, segments: list) -> list:
    """Trips per segment: one each, the rest by length (largest remainder, ties by order)."""
    k = len(segments)
    counts = [1] * k
    extra = n - k
    if extra <= 0:
        return counts
    lengths = [(e - s).total_seconds() for s, e in segments]
    total = sum(lengths)
    quotas = [extra * L / total for L in lengths]
    base = [int(q) for q in quotas]
    order = sorted(range(k), key=lambda i: (-(quotas[i] - base[i]), i))
    for i in order[: extra - sum(base)]:
        base[i] += 1
    return [c + b for c, b in zip(counts, base)]


def _in_refresh_window(ts: _dt.datetime) -> bool:
    (sh, sm), (eh, em) = FWE_REFRESH_WINDOW_UTC
    day = ts.astimezone(_UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return day + _dt.timedelta(hours=sh, minutes=sm) <= ts < day + _dt.timedelta(hours=eh, minutes=em)


def _clear_of_refresh(start: _dt.datetime, end: _dt.datetime) -> _dt.datetime:
    """Move an FWE run that touches [07:45, 08:30) UTC to start at 08:30."""
    (sh, sm), (eh, em) = FWE_REFRESH_WINDOW_UTC
    day = start.astimezone(_UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    ws, we = day + _dt.timedelta(hours=sh, minutes=sm), day + _dt.timedelta(hours=eh, minutes=em)
    return we if (start < we and end > ws) else start


def depot_peak_zone(duty_cycle: dict, fleet_id: str) -> _ZoneInfo:
    """The zone ADP prices a fleet's depot sessions in: the fleet row's ``timezone``, else the
    ``default`` row's (ADP ``_shared/duty_cycle.py`` ``timezone_for``). Not the location's
    ``timeZone``, which places trips."""
    row = duty_cycle.get(fleet_id) or duty_cycle.get("default") or {}
    if not row.get("timezone"):
        raise PlanInputError(f"no duty-cycle timezone for fleet {fleet_id!r} or 'default'")
    return _ZoneInfo(row["timezone"])


def _peak_end(plan_date: str, zone: _ZoneInfo) -> _dt.datetime:
    """End (UTC) of the evening peak window of local date ``plan_date`` (the duty day), built
    as ADP's ``_session_tariff_band_depot`` builds its windows."""
    _lo, hi = DEPOT_PEAK_WINDOW_LOCAL
    d = _dt.date.fromisoformat(plan_date)
    return (_dt.datetime.combine(d, _dt.time(0), tzinfo=zone) + _dt.timedelta(hours=hi)).astimezone(_UTC)


def _overlapped_peak_end(start: _dt.datetime, end: _dt.datetime, zone: _ZoneInfo):
    """End (UTC) of the first local peak window that [start, end) overlaps, else None.
    Windows are built as ADP's ``_session_tariff_band_depot`` builds them."""
    lo, hi = DEPOT_PEAK_WINDOW_LOCAL
    day = start.astimezone(zone).date() - _dt.timedelta(days=1)
    last = end.astimezone(zone).date()
    while day <= last:
        w0 = _dt.datetime.combine(day, _dt.time(lo), tzinfo=zone)
        w1 = _dt.datetime.combine(day, _dt.time(0), tzinfo=zone) + _dt.timedelta(hours=hi)
        if start < w1 and end > w0:
            return w1.astimezone(_UTC)
        day += _dt.timedelta(days=1)
    return None


def next_duty_start(plan_date: str, row: dict, duty_tz: _ZoneInfo, *, booked: bool = False) -> _dt.datetime:
    """The earliest a trip of the car's next duty can start.

    Duty-window fleets: ``operating_hours[0]`` in ``duty_tz`` on the next local date after
    ``plan_date`` the fleet drives (the next listed weekday, or the next day for a
    ``days_per_week`` row); trips are placed inside that window. Booked trips (rental,
    ``booked=True``) sit inside bookings clipped only to the UTC day, so the next one can start
    at 00:00Z on the day after ``plan_date`` (review c1 W2).
    """
    if booked:
        return _utc_day(plan_date)[1]
    day = _dt.date.fromisoformat(plan_date)
    weekdays = row.get("weekdays")
    for _ in range(7):
        day += _dt.timedelta(days=1)
        if not weekdays or day.weekday() in weekdays:
            break
    base = _dt.datetime(day.year, day.month, day.day, tzinfo=duty_tz)
    return (base + _dt.timedelta(hours=int(row["operating_hours"][0]))).astimezone(_UTC)


#: The dispatcher reads plan items of today and yesterday (UTC) and writes a depot session on
#: its first tick at or after the item's ``endAt``. An after-peak session must end this long
#: before plan day D drops out of that read at 00:00Z on D+2 (review c1 S3).
DEPOT_READ_MARGIN: _dt.timedelta = _dt.timedelta(hours=1)


def depot_start(candidate: _dt.datetime, duration: _dt.timedelta, *, plan_date: str, row: dict,
                peak_zone: _ZoneInfo, duty_tz: _ZoneInfo, booked: bool = False) -> tuple:
    """``(start, rule, reason)`` for a depot session that could start at ``candidate``.

    The session starts at the later of ``candidate`` and the end of the duty day's evening peak
    window in ``peak_zone`` (``after_peak``), provided it then ends by the car's next duty start,
    touches no later peak window and ends ``DEPOT_READ_MARGIN`` before the dispatcher stops
    reading the plan day. Otherwise it keeps ``candidate`` (``peak_no_fit``; ``reason`` says why).
    """
    start = max(candidate, _peak_end(plan_date, peak_zone))
    if start == candidate:
        return candidate, "after_peak", None
    end = start + duration
    nxt = next_duty_start(plan_date, row, duty_tz, booked=booked)
    if end > nxt:
        return candidate, "peak_no_fit", (
            f"the after-peak start {_iso(start)} would end at {_iso(end)}, "
            f"after the next duty start {_iso(nxt)}")
    if _overlapped_peak_end(start, end, peak_zone) is not None:
        return candidate, "peak_no_fit", (
            f"the after-peak start {_iso(start)} would end at {_iso(end)}, inside the next "
            f"peak window (next duty start {_iso(nxt)})")
    read_until = _utc_day(plan_date)[1] + _dt.timedelta(days=1) - DEPOT_READ_MARGIN
    if end > read_until:
        return candidate, "peak_no_fit", (
            f"the after-peak start {_iso(start)} would end at {_iso(end)}, after "
            f"{_iso(read_until)}, too late for the dispatcher to write it")
    return start, "after_peak", None


def _depot_start_fields(rule: str, reason) -> dict:
    return {"depotStartRule": rule, **({"depotStartReason": reason} if reason else {})}


def _is_ev(vehicle: dict) -> bool:
    return str(vehicle.get("fuelType") or "").strip().lower() in _EV_FUEL_TYPES


def day_start_soc(vehicle_id: str, plan_date: str, plan_version: str = PLAN_VERSION) -> float:
    """The planned state of charge at the start of a UTC day (a draw in DAY_START_SOC_RANGE)."""
    lo, hi = DAY_START_SOC_RANGE
    return round(lo + (hi - lo) * _draw(vehicle_id, plan_date, plan_version, "day-start-soc"), 2)


def select_fault(vehicle_id: str, plan_date: str, plan_version: str, fault_rate: float):
    """At most one fault per vehicle-day: a code from FAULT_ALLOWLIST, or None."""
    if not 0.0 <= fault_rate <= 1.0:
        raise PlanInputError(f"fault_rate {fault_rate!r} outside [0, 1]")
    if _draw(vehicle_id, plan_date, plan_version, "fault") >= fault_rate:
        return None
    i = int(_draw(vehicle_id, plan_date, plan_version, "fault-code") * len(FAULT_ALLOWLIST))
    code = FAULT_ALLOWLIST[i]
    if code in P0_EXCLUDED_CODES or code[:4] in PLANTED_FAMILY_PREFIXES:
        raise PlanSafetyError(f"fault code {code!r} is excluded")
    return code



def _item(vehicle: dict, plan_date: str, plan_version: str, seq: int, kind: str,
          start: _dt.datetime, end: _dt.datetime, **fields) -> dict:
    item = {
        "planDate": plan_date,
        "sk": f"{vehicle['vehicleId']}#{seq:03d}",
        "vehicleId": vehicle["vehicleId"],
        "vin": vehicle.get("vin") or vehicle["vehicleId"],
        "fleetId": vehicle["fleetId"],
        "seq": seq,
        "kind": kind,
        "planVersion": plan_version,
        "startAt": _iso(start),
        "endAt": _iso(end),
        **fields,
    }
    item["planHash"] = plan_hash(item)
    item["status"] = "PENDING"
    return item


def plan_hash(item: dict) -> str:
    """sha256 of an item's plan fields (everything but status and dispatcher state)."""
    plan_fields = {k: v for k, v in item.items() if k not in _STATE_FIELDS}
    return hashlib.sha256(_json.dumps(plan_fields, sort_keys=True, separators=(",", ":"),
                                      default=str).encode()).hexdigest()


#: Attributes the dispatcher owns; never part of the plan or its hash.
_STATE_FIELDS = frozenset({"status", "planHash", "attemptId", "startedAt", "doneAt",
                           "failedAt", "failureReason", "simulationId", "taskArn", "ttl"})


def plan_vehicle_day(vehicle: dict, plan_date: str, *, location: dict, is_fwe: bool,
                     bookings: list | None = None, duty_cycle: dict | None = None,
                     plan_version: str = PLAN_VERSION, fault_rate: float = 0.0,
                     locations: dict | None = None) -> list:
    """Plan one live vehicle's UTC day. Pure: same inputs, same list, byte for byte.

    vehicle: ``vehicleId``, ``vin``, ``fleetId`` (a duty-cycle key), optional ``fuelType``
    and ``batteryCapacityKwh``. location: ``locationId``, ``latitude``, ``longitude``,
    optional ``timeZone``. bookings (rental only): this VIN's bookings touching the day,
    each ``start_at``/``end_at``/``outcome``; ``None`` means unsettled or unreadable.
    """
    if fault_rate and not FAULTS_ENABLED:
        raise PlanInputError("faults are off at step 1 (group6-notes G6-D7); fault_rate must be 0")
    vid, fleet = vehicle.get("vehicleId"), vehicle.get("fleetId")
    table = duty_cycle if duty_cycle is not None else _cached_duty_cycle()
    row = table.get(fleet) if fleet != "default" else None
    if not vid or not row or "trips_per_day" not in row:
        raise PlanInputError(f"no duty-cycle row for fleet {fleet!r} (vehicle {vid!r})")
    for key in ("latitude", "longitude"):
        if location.get(key) is None:
            raise PlanInputError(f"location for {vid!r} has no {key}")
    # While FWE_LIVE_DRIVES_ENABLED is False, FWE vehicles plan no drives or
    # depot sessions (review C-L1): return only the agent item so the 409
    # warm-agent path is never reached and no fabricated charging energy is written.
    if is_fwe and not FWE_LIVE_DRIVES_ENABLED:
        day_start, day_end = _utc_day(plan_date)
        return [_item(vehicle, plan_date, plan_version, 0, "agent", day_start, day_end)]
    tz = _ZoneInfo(location.get("timeZone") or row["timezone"])
    miles = float(row["miles_per_trip"])
    oh = row["operating_hours"]

    speed = float(row["avg_speed_mph"])
    day_start, day_end = _utc_day(plan_date)
    # Placements: (start, latest allowed end, location dict, trip miles).
    placements: list = []
    if fleet == "demo-rental-carshare":
        if bookings is None:
            raise BookingsUnavailable(f"bookings for {vid!r} on {plan_date} are not settled")
        if row.get("days_per_week") is None:
            raise PlanInputError(f"the rental duty-cycle row has no days_per_week, which the "
                                 f"drive-day draw needs (task 5.5 (a); vehicle {vid!r})")
        segs = _booked_segments(bookings, plan_date)
        if segs and not _rental_drives_on_day(vid, plan_date, row["days_per_week"]):
            segs = []   # a booked day the drive-day draw skips: no drive, no depot session
        window_h = float(oh[1] - oh[0])
        n = _rental_trip_count([(a, b) for a, b, _l in segs], int(row["trips_per_day"]), window_h) if segs else 0
        counts = _split_across_segments(n, [(a, b) for a, b, _l in segs]) if segs else []
        for (a, b, seg_loc), k in zip(segs, counts):
            # U4: the trip happens at the booking's location (review c1 A-W3).
            loc = _segment_location(seg_loc, location, locations)
            if loc is None:
                continue
            # Rental miles follow the booked share of the window, split over the
            # segment's trips (Group 5 review c2 W2; review c1 A-W4).
            seg_h = (b - a).total_seconds() / 3600.0
            trip_miles = int(row["trips_per_day"]) * miles * min(1.0, seg_h / window_h) / k
            # A trip longer than the simulator drives in one run becomes equal legs, each
            # its own drive, inside the booking (_place_trips). The Group 5 backfill writes
            # trips directly (no simulator), so it keeps one trip: a live day can then have
            # more trips than a generated one, with the same miles.
            for st, leg_miles in _place_trips(a, b, k, trip_miles, speed):
                placements.append((st, b, loc, leg_miles))
    else:
        window = _duty_window_utc(plan_date, oh, tz)
        weekday = _dt.date.fromisoformat(plan_date).weekday()
        if window and weekday in row.get("weekdays", []):
            for st, leg_miles in _place_trips(window[0], window[1], int(row["trips_per_day"]),
                                              miles, speed):
                placements.append((st, day_end, location, leg_miles))

    trips, prev_end = [], None
    for st, limit, loc, trip_miles in placements:
        t_dur = _dt.timedelta(seconds=trip_miles / speed * 3600.0)
        if is_fwe:
            st = _clear_of_refresh(st, st + t_dur)
        en = st + t_dur
        # A shift out of the refresh window must not leave the booking (review c1 A-W1).
        if en > min(limit, day_end) or (prev_end is not None and st < prev_end):
            continue
        trips.append((st, en, loc, trip_miles, limit))
        prev_end = en

    ev = _is_ev(vehicle)
    cap = float(vehicle.get("batteryCapacityKwh") or DEFAULT_BATTERY_KWH)
    run_fields = {
        "mode": "fwe" if is_fwe else "mqtt_direct",
        "trips": TRIPS_PER_DRIVE_ITEM,
        "safetyRate": float(row["safety_event_rate"]),
        "minSocPct": MIN_BATTERY_SOC_PCT,
        "maxCoolantC": MAX_COOLANT_TEMP_C, "maxOilC": MAX_OIL_TEMP_C,
        "randomMaintenanceRate": 0.0, "progressiveDegradation": False,
        "batteryCapacityKwh": cap,
    }
    refresh_ws = None
    if is_fwe:
        (rsh, rsm), _ = FWE_REFRESH_WINDOW_UTC
        refresh_ws = day_start + _dt.timedelta(hours=rsh, minutes=rsm)

    items, seq = [], 0
    # Stage 3 (task 5.3): when FWE drives are enabled, plan_live_tier_day emits
    # per-drive-window agent items.  No all-day agent is added here — that is only
    # for the FWE=disabled staging guard, handled by the early return above.
    # Mutation guard: test_agent_window.test_no_allday_agent_in_full_fwe_plan checks
    # that plan_vehicle_day emits no agent kind when FWE_LIVE_DRIVES_ENABLED=True.
    soc = day_start_soc(vid, plan_date, plan_version)
    drives = []
    for k, (s, e, loc, trip_miles, _limit) in enumerate(trips):
        t_secs = (e - s).total_seconds()
        fields = dict(
            run_fields, startSocPct=round(soc, 2) if ev else None, chargeAfter=None,
            routeLength=max(_ROUTE_POINTS_MIN, min(_ROUTE_POINTS_MAX, round(t_secs / _ROUTE_POINT_SECONDS))),
            cityLat=round(float(loc["latitude"]), 3), cityLng=round(float(loc["longitude"]), 3),
            locationId=loc.get("locationId"), plannedMiles=round(trip_miles, 3),
        )
        trip_pct = trip_miles * EFFICIENCY_KWH_PER_MILE / cap * 100.0
        if ev:
            soc -= trip_pct
            if soc < MIN_BATTERY_SOC_PCT:
                raise PlanSafetyError(f"{vid!r} {plan_date}: planned SoC {soc:.1f}% < {MIN_BATTERY_SOC_PCT}%")
            next_pct = trips[k + 1][3] * EFFICIENCY_KWH_PER_MILE / cap * 100.0 if k + 1 < len(trips) else 0.0
            if k + 1 < len(trips) and soc - next_pct < CHARGE_THRESHOLD_PCT:
                gap_s = (trips[k + 1][0] - e).total_seconds()
                need_kwh = (START_SOC_PCT - soc) / 100.0 * cap
                dur = min(need_kwh / PUBLIC_CHARGE_KW * 3600.0, max(0.0, gap_s - 300.0))
                if refresh_ws is not None and e < refresh_ws:
                    # The charge runs inside the FWE run: it must end before the refresh
                    # window opens (review c1 A-W1, the charge-tail case).
                    dur = min(dur, max(0.0, (refresh_ws - e).total_seconds() - 60.0))
                if dur > 0:
                    kwh = PUBLIC_CHARGE_KW * dur / 3600.0
                    after = soc + kwh / cap * 100.0
                    fields["chargeAfter"] = {
                        "durationS": int(dur), "rateKw": PUBLIC_CHARGE_KW, "stationType": "public",
                        "powerClass": "dc_fast", "socBeforePct": round(soc, 2),
                        "socAfterPct": round(after, 2), "kwh": round(kwh, 3),
                    }
                    soc = after
        drives.append((s, e, fields))
    for s, e, fields in drives:
        end = e + _dt.timedelta(seconds=(fields["chargeAfter"] or {}).get("durationS", 0))
        items.append(_item(vehicle, plan_date, plan_version, seq, "drive", s, end, **fields))
        seq += 1

    next_date = (_dt.date.fromisoformat(plan_date) + _dt.timedelta(days=1)).isoformat()
    target = day_start_soc(vid, next_date, plan_version)
    if ev and trips and soc < target:
        last_end = _parse_ts(items[-1]["endAt"]) + _dt.timedelta(minutes=DEPOT_DELAY_MIN)
        if fleet == "demo-rental-carshare":
            # Off duty means after the booking that holds the last trip (review c1 A-W5).
            last_end = max(last_end, trips[-1][4])
        kwh = (target - soc) / 100.0 * cap
        duration = _dt.timedelta(seconds=int(kwh / DEPOT_CHARGE_KW * 3600.0))
        if duration.total_seconds() >= DEPOT_MIN_SESSION_S:
            # After the evening peak ADP prices in, if the charge still ends by the next duty
            # start (issue 2026-11-02-depot-charging-at-peak).
            start, rule, reason = depot_start(last_end, duration, plan_date=plan_date, row=row,
                                              peak_zone=depot_peak_zone(table, fleet), duty_tz=tz,
                                              booked=fleet == "demo-rental-carshare")
            items.append(_item(
                vehicle, plan_date, plan_version, seq, "depot_session", start, start + duration,
                stationType="depot", powerClass="l2", rateKw=DEPOT_CHARGE_KW,
                socBeforePct=round(soc, 2), socAfterPct=target, kwh=round(kwh, 3),
                locationId=trips[-1][2].get("locationId"),
                latitude=round(float(trips[-1][2]["latitude"]), 3),
                longitude=round(float(trips[-1][2]["longitude"]), 3),
                batteryCapacityKwh=cap, **_depot_start_fields(rule, reason),
            ))
            seq += 1

    if fault_rate:
        code = select_fault(vid, plan_date, plan_version, fault_rate)
        if code and trips:
            s, e = trips[0]
            items.append(_item(vehicle, plan_date, plan_version, seq, "fault", s, e, code=code))
    return items


# ---------------------------------------------------------------------------
# Live-tier staggered planner (task 5.3)
# ---------------------------------------------------------------------------

from typing import Callable as _Callable  # noqa: E402 — stdlib, already available


def _compute_drive_peak(items: list, lead_s: int, tail_s: int) -> int:
    """Peak concurrent drive-occupancy count (sample every 5 minutes)."""
    windows: list = []
    for it in items:
        if it.get("kind") != "drive":
            continue
        s = _parse_ts(it["startAt"])
        e = _parse_ts(it["endAt"])
        windows.append((s - _dt.timedelta(seconds=lead_s),
                        e + _dt.timedelta(seconds=tail_s)))
    if not windows:
        return 0
    all_starts = [w[0] for w in windows]
    day_start_t = min(all_starts)
    day_end_t = max(w[1] for w in windows)
    t, peak = day_start_t, 0
    while t < day_end_t:
        c = sum(1 for s, e in windows if s <= t < e)
        if c > peak:
            peak = c
        t += _dt.timedelta(minutes=5)
    return peak


def _stagger_drives(
    drive_items: list,
    cap: int,
    duty_cycle: dict,
    plan_date: str,
    *,
    lead_s: int = AGENT_LEAD_S,
    tail_s: int = AGENT_TAIL_S,
    locations: "dict | None" = None,
) -> tuple:
    """Return (staggered_drives, moved_count, unplaceable_vids).

    Greedy: process drives in natural start order.  For each drive, find the
    earliest T ≥ natural_start where the peak concurrent count would be ≤ cap.

    A drive that cannot be placed within its duty window is kept at its natural
    start time, marked ``capOverflow=True``, and its vehicleId is added to
    *unplaceable_vids*.  "A drive that can't be placed is reported and kept,
    never silently dropped" (decisions.md 2026-10-22, L3-W3).

    Parameters
    ----------
    locations : vehicleId → {timeZone, …}  (L3-W2).
        When given, each drive's duty-window end is computed using the
        *location's* time zone, not the fleet row's zone.  Drives in a
        time zone different from the fleet's default (e.g. Phoenix
        field-service vs Chicago default) would be mis-classified as
        unplaceable if the fleet zone were used.
    """
    sorted_drives = sorted(drive_items, key=lambda d: d.get("startAt", ""))

    # L3-S1: no slots → every drive is unplaceable immediately.
    if cap <= 0:
        flagged = []
        for drive in sorted_drives:
            d = dict(drive)
            d["capOverflow"] = True
            flagged.append(d)
        return flagged, 0, [d.get("vehicleId", "?") for d in sorted_drives]

    # Build duty-window-end per (fleet, tz) — the timezone varies by location (L3-W2)
    _duty_end_cache: dict = {}

    def _duty_end_utc(fleet_id: str, vehicle_id: str) -> "_dt.datetime | None":
        # L3-W2: prefer the location's timeZone over the fleet row's timezone
        loc = (locations or {}).get(vehicle_id) or {}
        row = duty_cycle.get(fleet_id, {})
        oh = row.get("operating_hours")
        tz_name = (loc.get("timeZone") or row.get("timezone"))
        cache_key = (fleet_id, tz_name)
        if cache_key in _duty_end_cache:
            return _duty_end_cache[cache_key]
        if not oh or not tz_name:
            _duty_end_cache[cache_key] = None
            return None
        tz = _ZoneInfo(tz_name)
        result = _duty_window_utc(plan_date, oh, tz)
        end = result[1] if result else None
        _duty_end_cache[cache_key] = end
        return end

    placed: list = []   # list of (occ_start, occ_end)
    result: list = []
    moved_count = 0
    unplaceable: list = []

    def _overlap_count_at(candidate_start: "_dt.datetime", dur_s: float) -> int:
        """Count placed occupancy windows that overlap the candidate's window.

        Occupancy window = [candidate_start − lead_s, candidate_start + dur_s + tail_s].
        This is a worst-case overlap count (any overlap anywhere in the window);
        it is safe (slightly pessimistic) and avoids an O(n) point-sample scan per
        candidate (L3-S2 note: a true peak check would be more precise but this
        level of precision is sufficient at the measured 18-car scale).
        """
        new_occ_s = candidate_start - _dt.timedelta(seconds=lead_s)
        new_occ_e = candidate_start + _dt.timedelta(seconds=dur_s + tail_s)
        return sum(
            1 for (ps, pe) in placed
            if ps < new_occ_e and pe > new_occ_s
        )

    for drive in sorted_drives:
        nat_start = _parse_ts(drive["startAt"])
        nat_end = _parse_ts(drive["endAt"])
        dur_s = max(0.0, (nat_end - nat_start).total_seconds())
        fleet = drive.get("fleetId", "")
        vid = drive.get("vehicleId", "")
        duty_end = _duty_end_utc(fleet, vid)

        # Try to find earliest T ≥ nat_start that fits
        T = nat_start
        best_start: "_dt.datetime | None" = None
        while True:
            if duty_end is not None and T + _dt.timedelta(seconds=dur_s) > duty_end:
                break  # can't fit in duty window at T; report unplaceable
            cnt = _overlap_count_at(T, dur_s)
            if cnt < cap:
                best_start = T
                break
            T += _dt.timedelta(minutes=1)

        new_end = nat_end  # default: unchanged
        if best_start is None:
            # L3-W3: keep at natural start, flag as unplaceable (never drop)
            unplaceable.append(vid or "?")
            best_start = nat_start
            new_end = nat_end
            new_drive = dict(drive)
            new_drive["capOverflow"] = True
            result.append(new_drive)
        elif best_start != nat_start:
            moved_count += 1
            new_end = best_start + _dt.timedelta(seconds=dur_s)
            new_drive = dict(drive)
            new_drive["startAt"] = _iso(best_start)
            new_drive["endAt"] = _iso(new_end)
            result.append(new_drive)
        else:
            new_end = nat_end
            result.append(drive)

        # L3-W1: planner occupancy window = [start-LEAD, end+TAIL+STOP_LAG]
        # The extra AGENT_STOP_LAG_S accounts for the dispatcher's stop
        # happening on the heal pass (one tick after agentStopAt).
        placed.append((
            best_start - _dt.timedelta(seconds=lead_s),
            new_end + _dt.timedelta(seconds=tail_s + AGENT_STOP_LAG_S),
        ))

    return result, moved_count, unplaceable


def _merge_agent_items(
    staggered_drives: list,
    lead_s: int = AGENT_LEAD_S,
    tail_s: int = AGENT_TAIL_S,
) -> list:
    """Return one agent item per merged per-car window from *staggered_drives*.

    For each drive ``d`` the agent window is
    ``[d.startAt − lead_s, d.endAt + tail_s]``.  Overlapping windows for the same
    car merge into one span.  The result is sorted (vehicleId, startAt) so
    the planner's output order is deterministic.

    Each drive also gets two new fields written in-place:
    ``agentStartAt`` and ``agentStopAt`` so the dispatcher can correlate a drive
    with its owning agent item.

    Mutations caught (task 5.3 stage 3)
    ------------------------------------
    M_allDay: restore all-day agent in plan_vehicle_day →
        agent items span midnight-to-midnight → test_no_allday_agent fails.
    """
    # Group drives by vehicleId, preserving the full item for vehicle metadata.
    per_car: dict[str, list[dict]] = {}
    for drive in staggered_drives:
        vid = drive.get("vehicleId", "")
        per_car.setdefault(vid, []).append(drive)

    agent_items: list = []
    for vid, drives in sorted(per_car.items()):
        if not drives:
            continue
        # Sort drives by their planned start time.
        sorted_drives = sorted(drives, key=lambda d: d.get("startAt", ""))

        # Build [agentStart, agentStop] per drive and annotate each drive.
        windows: list[tuple[_dt.datetime, _dt.datetime]] = []
        for d in sorted_drives:
            a_start = _parse_ts(d["startAt"]) - _dt.timedelta(seconds=lead_s)
            a_stop  = _parse_ts(d["endAt"])   + _dt.timedelta(seconds=tail_s)
            d["agentStartAt"] = _iso(a_start)
            d["agentStopAt"]  = _iso(a_stop)
            windows.append((a_start, a_stop))

        # Merge overlapping windows (interval-union sweep).
        ws, we = windows[0]
        first_drive = sorted_drives[0]   # W-a: first drive of the current open window
        merged: list[tuple[_dt.datetime, _dt.datetime]] = []
        merged_first_drives: list = []   # W-a: first drive of each merged window
        for i, (s, e) in enumerate(windows[1:], 1):
            if s <= we:          # overlapping or adjacent
                we = max(we, e)
            else:
                merged.append((ws, we))
                merged_first_drives.append(first_drive)
                ws, we = s, e
                first_drive = sorted_drives[i]
        merged.append((ws, we))
        merged_first_drives.append(first_drive)

        # Emit one agent item per merged window.
        # Use seq numbers >= 900 to avoid conflicting with drive/depot items (which
        # start at seq=0 since plan_vehicle_day no longer emits the seq=0 agent).
        rep = sorted_drives[0]
        vehicle_meta = {
            "vehicleId": vid,
            "vin": rep.get("vin", vid),
            "fleetId": rep.get("fleetId", ""),
        }
        pd_ = rep.get("planDate", "")
        pv_ = rep.get("planVersion", PLAN_VERSION)
        for idx, (ws_, we_) in enumerate(merged):
            agent_item = _item(vehicle_meta, pd_, pv_, 900 + idx, "agent", ws_, we_)
            # W-a: carry the first drive's city coordinates so the sidecar starts
            # at the right location before the trip (not at the NYC default).
            fd = merged_first_drives[idx]
            if "cityLat" in fd:
                agent_item["cityLat"] = fd["cityLat"]
            if "cityLng" in fd:
                agent_item["cityLng"] = fd["cityLng"]
            if "cityLat" in fd or "cityLng" in fd:
                # S-R3-e: recompute hash after city fields are added; _item() ran
                # before them so the hash was stale.
                agent_item["planHash"] = plan_hash(agent_item)
            agent_items.append(agent_item)

    return agent_items


def _add_snapshot_fields(item: dict, snap: "dict | None") -> None:
    """Add startOdometer/startSoc/startTread from snapshot to a drive item.

    Shape: ``{value: ..., asOf: ..., basis: ...}`` per field.
    A missing snapshot or null value gives value=None, not 0/100 (D2 rule).

    Tread: each position's value is clamped to 10 mm (new-tyre depth; L3-C4).
    A position with no reading is omitted; the sidecar keeps its own value.

    Note: this function writes a single snapshot's values as-is.  Odometer
    chaining across a car's drives is handled in ``plan_live_tier_day``
    (L3-C4), which calls this function only when no chaining context is
    available (i.e. for single-drive calls outside the stagger batch).
    """
    if snap is None:
        item["startOdometer"] = {"value": None, "asOf": None, "basis": None}
        item["startSoc"] = {"value": None, "asOf": None, "basis": None}
        return

    odo = snap.get("startOdometer")
    if odo is not None:
        item["startOdometer"] = odo
    else:
        item["startOdometer"] = {"value": None, "asOf": None, "basis": None}

    soc = snap.get("startSoc")
    if soc is not None:
        item["startSoc"] = soc
    else:
        item["startSoc"] = {"value": None, "asOf": None, "basis": None}

    tread = snap.get("startTread")
    if tread is not None:
        # L3-C4: clamp each tread position to ≤ 10 mm (new-tyre depth); omit absent positions
        _NEW_TYRE_DEPTH_MM: float = 10.0
        clamped: dict = {}
        for pos in ("FL", "FR", "RL", "RR"):
            pos_data = tread.get(pos)
            if pos_data is not None:
                v = pos_data.get("value")
                if v is not None:
                    clamped[pos] = {
                        "value": min(float(v), _NEW_TYRE_DEPTH_MM),
                        "asOf": pos_data.get("asOf"),
                        "basis": pos_data.get("basis"),
                    }
        if clamped:
            item["startTread"] = clamped


def plan_live_tier_day(
    vehicles: list,
    plan_date: str,
    *,
    n_non_live_tier: int,
    snapshot_fn: "_Callable[[str], dict | None]",
    done_miles_fn: "_Callable[[str, str], float] | None" = None,
    duty_cycle: dict | None = None,
    locations: dict | None = None,
    dry_run: bool = False,
    error_collector: "set | None" = None,
) -> "list | dict":
    """Plan all live-tier vehicles for *plan_date* with FWE-only, staggered drives.

    Parameters
    ----------
    vehicles:         List of vehicle dicts (vehicleId, vin, fleetId, fuelType, …).
    plan_date:        ISO-8601 date.
    n_non_live_tier:  Non-live-tier FWE agent slots already occupied at plan time
                      (e.g. Marcus's all-day demo agent).  Used to compute
                      ``cap = live_tier_cap(n_non_live_tier)``.
    snapshot_fn:      ``(vehicleId) → {startOdometer, startSoc, startTread} | None``.
                      A missing item or value gives ``null``, never 0 (D2).
    done_miles_fn:    ``(vehicleId, asof_date) → float``.  Optional.  Returns the
                      total ``plannedMiles`` of DONE drives on plan days AFTER
                      ``asof_date`` (the snapshot's odometer asOf date).  Used to
                      bridge the gap between the snapshot time (07:30Z) and the
                      previous live day (planner runs at 05:30Z, so it misses the
                      previous day's drives in the snapshot).  When absent (unit
                      tests), only within-day chaining is used.
    duty_cycle:       Duty-cycle dict; ``None`` loads from the default path.
    locations:        ``{vehicleId: {locationId, latitude, longitude, timeZone}}``.
    dry_run:          When ``True``, return a summary dict instead of plan items.
                      The summary includes ``unstaggered_peak`` and ``moved_drives``.

    Returns
    -------
    list of plan items (kind in 'agent', 'drive', 'depot_session')
    — or a summary dict when ``dry_run=True``.

    Mutations caught (task 5.3 mutations)
    --------------------------------------
    M3  1-slot reserve dropped → cap inflated → test_dispatcher_one_slot_reserve fails.
    M5  mqtt_direct allowed → drive items carry mode='mqtt_direct' → test fails.
    """
    cap = live_tier_cap(n_non_live_tier)
    table = duty_cycle if duty_cycle is not None else _cached_duty_cycle()
    locs = locations or {}
    # FWE_LIVE_DRIVES_ENABLED is now True at module level (L3-C1), so
    # plan_vehicle_day(is_fwe=True) produces drive items directly.
    # No global flag manipulation needed (L3-S6: the flag is already True).
    all_items: list = []
    skipped_count = 0
    for vehicle in vehicles:
        vid = vehicle.get("vehicleId")
        loc = locs.get(vid)
        if not loc:
            skipped_count += 1
            if error_collector is not None:
                error_collector.add(vid)
            continue
        try:
            items = plan_vehicle_day(
                vehicle,
                plan_date,
                location=loc,
                is_fwe=True,
                duty_cycle=table,
            )
        except (PlanInputError, PlanSafetyError):
            skipped_count += 1
            if error_collector is not None:
                error_collector.add(vid)
            continue
        all_items.extend(items)

    # Separate drives from other items (agent, depot_session)
    drive_items = [it for it in all_items if it.get("kind") == "drive"]
    other_items = [it for it in all_items if it.get("kind") != "drive"]

    # Compute unstaggered peak BEFORE stagger
    unstaggered_peak = _compute_drive_peak(all_items, AGENT_LEAD_S, AGENT_TAIL_S)

    # Stagger drives within cap — pass locations for per-location timezone (L3-W2)
    staggered_drives, moved_count, unplaceable = _stagger_drives(
        drive_items, cap, table, plan_date, locations=locs
    )

    # ── Attach snapshot start values to each staggered drive (L3-C4) ──────────
    # Fetch snapshot once per car, then chain odometer across the car's drives.
    # W-N5: if snapshot_fn or done_miles_fn raises for a car, skip that car
    # (its drives are removed from the output — no drive from a wrong start).
    from collections import defaultdict as _defaultdict  # noqa: PLC0415
    drives_by_car: "dict[str, list]" = _defaultdict(list)
    for item in staggered_drives:
        drives_by_car[item.get("vehicleId", "")].append(item)

    _NEW_TYRE_DEPTH_MM: float = 10.0
    skip_vids: set = set()  # W-N5: cars that had a read error; filtered out below

    for vid, car_drives in drives_by_car.items():
        try:
            snap = snapshot_fn(vid) if snapshot_fn is not None else None
        except Exception:  # noqa: BLE001 — snapshot_fn already emitted; skip car
            skip_vids.add(vid)
            if error_collector is not None:
                error_collector.add(vid)
            continue
        sorted_car = sorted(car_drives, key=lambda d: d.get("startAt", ""))

        # Odometer base and metadata from snapshot
        odo_base = None
        odo_asof = None
        odo_basis = None
        if snap and snap.get("startOdometer"):
            so = snap["startOdometer"]
            odo_base = so.get("value")  # None if missing — never default to 0
            odo_asof = so.get("asOf")
            odo_basis = so.get("basis")

        # Tread: clamp to ≤ 10 mm; absent positions omitted (L3-C4)
        start_tread: "dict | None" = None
        if snap and snap.get("startTread"):
            st_snap = snap["startTread"]
            clamped: dict = {}
            for pos in ("FL", "FR", "RL", "RR"):
                pd_ = st_snap.get(pos)
                if pd_ is not None:
                    v = pd_.get("value")
                    if v is not None:
                        clamped[pos] = {
                            "value": min(float(v), _NEW_TYRE_DEPTH_MM),
                            "asOf": pd_.get("asOf"),
                            "basis": pd_.get("basis"),
                        }
            if clamped:
                start_tread = clamped

        # startSoc shape for the record (L3-C4: the planner's startSocPct is the intent value)
        snap_soc: "dict | None" = snap.get("startSoc") if snap else None

        cumulative_miles = 0.0
        for drive in sorted_car:
            # Odometer: base + DONE drives after snapshot.asOf + earlier same-day drives (L3-C4)
            done_offset = 0.0
            if done_miles_fn is not None and odo_asof is not None:
                try:
                    done_offset = done_miles_fn(vid, odo_asof)
                except Exception:  # noqa: BLE001 — done_miles_fn already emitted; skip car
                    skip_vids.add(vid)
                    if error_collector is not None:
                        error_collector.add(vid)
                    break  # skip remaining drives for this car
            if odo_base is not None:
                drive["startOdometer"] = {
                    "value": round(float(odo_base) + done_offset + cumulative_miles, 3),
                    "asOf": odo_asof,
                    "basis": odo_basis,
                }
            else:
                drive["startOdometer"] = {"value": None, "asOf": odo_asof, "basis": odo_basis}

            # startSoc: snapshot charge for the record; intent uses startSocPct (already set)
            if snap_soc is not None:
                drive["startSoc"] = snap_soc
            else:
                drive["startSoc"] = {"value": None, "asOf": None, "basis": None}

            if start_tread is not None:
                drive["startTread"] = start_tread

            cumulative_miles += float(drive.get("plannedMiles") or 0)
            # planHash is recomputed AFTER _merge_agent_items annotates agentStartAt/agentStopAt

    # ── Move depot sessions with their last drive (L3-W6) ─────────────────────
    last_drive_end: "dict[str, _dt.datetime]" = {}
    for drive in staggered_drives:
        vid = drive.get("vehicleId")
        if vid:
            d_end = _parse_ts(drive["endAt"])
            if vid not in last_drive_end or d_end > last_drive_end[vid]:
                last_drive_end[vid] = d_end

    updated_other: list = []
    for item in other_items:
        if item.get("kind") == "depot_session":
            vid = item.get("vehicleId")
            if vid and vid in last_drive_end:
                orig_start = _parse_ts(item["startAt"])
                orig_end = _parse_ts(item["endAt"])
                duration = orig_end - orig_start
                # The same start rule as plan_vehicle_day: after the peak ADP prices in, if
                # it still fits (issue 2026-11-02-depot-charging-at-peak).
                fleet_id = item.get("fleetId", "")
                row = table.get(fleet_id) or {}
                duty_tz = _ZoneInfo((locs.get(vid) or {}).get("timeZone") or row["timezone"])
                new_start, rule, reason = depot_start(
                    last_drive_end[vid] + _dt.timedelta(minutes=DEPOT_DELAY_MIN), duration,
                    plan_date=plan_date, row=row, peak_zone=depot_peak_zone(table, fleet_id),
                    duty_tz=duty_tz, booked=fleet_id == "demo-rental-carshare")
                # (booked: no rental reaches this move today; plan_vehicle_day raises
                # BookingsUnavailable without bookings, so the car is skipped above.)
                new_end = new_start + duration
                # Drop a reason plan_vehicle_day recorded: the rule is re-decided here from the
                # moved last drive (today every drive ends by 00:00Z, before 21:00 in any US
                # pricing zone, so a peak_no_fit item cannot become after_peak here).
                item = {k: v for k, v in item.items() if k != "depotStartReason"}
                item["startAt"] = _iso(new_start)
                item["endAt"] = _iso(new_end)
                item.update(_depot_start_fields(rule, reason))
                # L3-W6: recompute planHash for moved depot session
                item["planHash"] = plan_hash(item)
        updated_other.append(item)
    other_items = updated_other

    # W-N5: remove drives and other items for cars that had a read error
    if skip_vids:
        staggered_drives = [d for d in staggered_drives if d.get("vehicleId") not in skip_vids]
        other_items = [it for it in other_items if it.get("vehicleId") not in skip_vids]

    # Build per-drive-window agent items (stage 3: not all-day).
    # This also annotates each staggered drive with agentStartAt / agentStopAt.
    merged_agents = _merge_agent_items(staggered_drives)

    # L3-W6: recompute planHash NOW that all plan fields are set (stagger position,
    # snapshot fields, AND agentStartAt/agentStopAt from _merge_agent_items).
    for drive in staggered_drives:
        drive["planHash"] = plan_hash(drive)

    if dry_run:
        return {
            "unstaggered_peak": unstaggered_peak,
            "moved_drives": moved_count,
            "cap": cap,
            "unplaceable": unplaceable,
            "unplaceable_count": len(unplaceable),
            "skipped_cars": skipped_count,
        }

    # other_items contains depot_session items from plan_vehicle_day (no all-day agents,
    # since plan_vehicle_day no longer emits them when FWE_LIVE_DRIVES_ENABLED=True).
    return merged_agents + other_items + staggered_drives
