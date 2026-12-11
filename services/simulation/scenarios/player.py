# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""ScenarioPlayer: drives the motion model through one scenario trip (spec D3-D5).

The player is transport-neutral (VSS FQN values only; no CAN knowledge).
It owns the event schedule, track interpolation and the signal-precedence
rule (spec D5):

    active event track > motion model > STEADY_FIXED > doc.steady > first-tick freeze

Dual-context import of ``_shared.sim_scenarios``:
- Container (WORKDIR /app): ``_shared`` is on ``sys.path``.
- Repo / test: ``services/`` is on ``sys.path`` via conftest or sys.path insert.
"""
from __future__ import annotations

import math
import random
from typing import Any, Callable, Optional

try:
    from _shared.sim_scenarios import (  # type: ignore[import]
        MOTION_FQNS,
        TRACK_FQNS,
        STEADY_FIXED,
    )
except ImportError:
    from services._shared.sim_scenarios import (  # type: ignore[import,no-redef]
        MOTION_FQNS,
        TRACK_FQNS,
        STEADY_FIXED,
    )

from scenarios.motion import MotionModel, RoutePlan  # type: ignore[import]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_MIN_LEAD_IN_OFFSET_S = 90.0   # spec D3: event lead-in start ≥ 90 s from trip start
_END_MARGIN_S = 30.0           # spec D3: event end + 30 s fits before trip end


# ---------------------------------------------------------------------------
# Track interpolation helpers
# ---------------------------------------------------------------------------

def _resolve_keys(keys: list, motion_value: float) -> list:
    """Return keys with leading null replaced by motion_value."""
    result = []
    for i, (kt, kv) in enumerate(keys):
        if kv is None:
            kv = motion_value
        result.append((kt, kv))
    return result


def _interpolate_track(
    keys: list,
    t: float,
    interp: str,
    motion_value: float,
) -> Optional[float]:
    """Return the track value at relative event time *t*, or None outside the key span.

    Parameters
    ----------
    keys:
        ``[[time, value], ...]`` pairs; first value may be null.
    t:
        Elapsed time since event start (seconds).
    interp:
        ``'step'`` or ``'linear'``.
    motion_value:
        Current motion-model value used to substitute a leading null.
    """
    if not keys:
        return None

    resolved = _resolve_keys(keys, motion_value)
    t0, t_end = resolved[0][0], resolved[-1][0]

    # Outside the key span: write nothing (spec D3)
    if t < t0 or t > t_end:
        return None

    if interp == "step":
        v = resolved[0][1]
        for kt, kv in resolved:
            if kt <= t:
                v = kv
            else:
                break
        return v

    # linear
    if t <= resolved[0][0]:
        return resolved[0][1]
    if t >= resolved[-1][0]:
        return resolved[-1][1]
    for i in range(len(resolved) - 1):
        kt0, kv0 = resolved[i]
        kt1, kv1 = resolved[i + 1]
        if kt0 <= t <= kt1:
            span = kt1 - kt0
            if span < 1e-12:
                return kv1
            alpha = (t - kt0) / span
            return kv0 + alpha * (kv1 - kv0)
    return resolved[-1][1]


def _accel_interp(keys: list, t: float) -> float:
    """Linear interpolation over an acceleration profile at relative time *t*."""
    if not keys:
        return 0.0
    t = max(keys[0][0], min(keys[-1][0], t))
    if t <= keys[0][0]:
        return keys[0][1]
    if t >= keys[-1][0]:
        return keys[-1][1]
    for i in range(len(keys) - 1):
        t0, v0 = keys[i]
        t1, v1 = keys[i + 1]
        if t0 <= t <= t1:
            span = t1 - t0
            if span < 1e-12:
                return v1
            return v0 + (t - t0) / span * (v1 - v0)
    return keys[-1][1]


# ---------------------------------------------------------------------------
# ScenarioPlayer
# ---------------------------------------------------------------------------

class ScenarioPlayer:
    """Plays one scenario document over one route plan.

    Parameters
    ----------
    doc:
        Validated scenario document (from ``load_library`` or ``validate``).
    plan:
        Route and powertrain configuration.
    seed:
        Integer seed.  Lead-in entry speeds are drawn from
        ``random.Random(seed + trip_index)``.
    trip_index:
        Zero-based trip number (affects the RNG seed so each trip in a
        multi-trip run draws independent entry speeds).
    """

    def __init__(
        self,
        doc: dict,
        plan: RoutePlan,
        *,
        seed: int,
        trip_index: int = 0,
    ) -> None:
        self._doc = doc
        self._plan = plan
        self._seed = seed
        self._trip_index = trip_index
        self._t_s: float = 0.0

        # Trip duration: (n_points − 1) × tick_s
        self._trip_s: float = (len(plan.points) - 1) * plan.tick_s

        # Motion model
        self._motion = MotionModel(plan, seed=seed)

        # First-tick values (frozen steady fields): seeded by caller / session
        self._first_tick_values: dict[str, float] = {}

        # Event callbacks
        self._callbacks: list[Callable] = []

        # Build event schedule
        rng = random.Random(seed + trip_index)
        self.events: list[dict] = self._build_events(doc, rng)

        # Callback state: fired once each
        self._event_started: list[bool] = [False] * len(self.events)
        self._event_ended: list[bool] = [False] * len(self.events)

    # ------------------------------------------------------------------
    # Event scheduling
    # ------------------------------------------------------------------

    def _build_events(self, doc: dict, rng: random.Random) -> list[dict]:
        """Build the event schedule, skipping events that violate M12."""
        events: list[dict] = []
        for i, evt in enumerate(doc.get("events", [])):
            frac = evt["atTripFraction"]
            lead_in = evt.get("leadInSeconds", 0.0)
            duration = evt["durationSeconds"]
            entry_lo, entry_hi = evt["entrySpeedMph"]

            center_s = frac * self._trip_s
            start_s = center_s
            end_s = start_s + duration
            lead_in_start = start_s - lead_in

            # Draw entry speed (even for skipped events, to keep RNG state stable)
            entry_mph = rng.uniform(entry_lo, entry_hi)

            # M12 skip rules
            skipped = False
            reason: Optional[str] = None

            if lead_in_start < _MIN_LEAD_IN_OFFSET_S:
                skipped = True
                reason = (
                    f"lead-in starts at {lead_in_start:.1f} s "
                    f"(< {_MIN_LEAD_IN_OFFSET_S} s from trip start)"
                )
            elif end_s + _END_MARGIN_S > self._trip_s:
                skipped = True
                reason = (
                    f"ends at {end_s:.1f} s + {_END_MARGIN_S} s margin "
                    f"> trip end {self._trip_s:.1f} s"
                )

            record: dict[str, Any] = {
                "name": evt["name"],
                "index": i,
                "trip": self._trip_index,
                "startS": start_s,
                "endS": end_s,
                "entrySpeedMph": entry_mph,
                "skipped": skipped,
            }
            if skipped:
                record["reason"] = reason
            events.append(record)
        return events

    # ------------------------------------------------------------------
    # Event callbacks
    # ------------------------------------------------------------------

    def on_event(self, cb: Callable) -> None:
        """Register a callback: ``cb('start'|'end', event_dict)``.

        Each event fires 'start' exactly once and 'end' exactly once.
        """
        self._callbacks.append(cb)

    def _fire(self, kind: str, event: dict) -> None:
        for cb in self._callbacks:
            cb(kind, event)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _phase_for(self, t: float):
        """Return (accel_override, entry_speed_mph) for time *t*.

        Returns (None, None) outside any event / lead-in.
        """
        for event in self.events:
            if event["skipped"]:
                continue
            evt_def = self._doc["events"][event["index"]]
            start_s = event["startS"]
            end_s = event["endS"]
            lead_in = evt_def.get("leadInSeconds", 0.0)
            lead_in_start = start_s - lead_in

            if lead_in_start <= t < start_s:
                return None, event["entrySpeedMph"]

            if start_s <= t <= end_s:
                t_in = t - start_s
                accel_keys = evt_def["acceleration"]["keys"]
                return _accel_interp(accel_keys, t_in), None

        return None, None

    def _track_values_at(
        self,
        t: float,
        motion_vals: dict[str, float],
    ) -> dict[str, float]:
        """Return active track values at absolute time *t*."""
        result: dict[str, float] = {}
        for event in self.events:
            if event["skipped"]:
                continue
            start_s = event["startS"]
            end_s = event["endS"]
            if t < start_s or t > end_s:
                continue
            t_in = t - start_s
            evt_def = self._doc["events"][event["index"]]
            for signal, track_def in evt_def.get("tracks", {}).items():
                v = _interpolate_track(
                    track_def["keys"],
                    t_in,
                    track_def["interp"],
                    motion_vals.get(signal, 0.0),
                )
                if v is not None:
                    result[signal] = v
        return result

    def _steady_values(self) -> dict[str, float]:
        """Return the combined steady map (spec D5).

        Priority: doc.steady > STEADY_FIXED > first-tick freeze. A scenario file that names a
        steady value means it; the code's quiet defaults apply otherwise.
        """
        result: dict[str, float] = {}
        result.update(self._first_tick_values)      # lowest: first-tick freeze
        result.update(STEADY_FIXED)                 # quiet defaults
        result.update(self._doc.get("steady", {}))  # the scenario's own values win
        return result

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def seed_first_tick(self, tick_values: dict[str, float]) -> None:
        """Supply the first tick's signal values for the first-tick freeze.

        Called by the session before the first ``advance()`` call (spec D5).
        """
        self._first_tick_values = dict(tick_values)

    #: Longest step the motion model takes. The cyclic bus calls ``advance`` about every 10-100 ms,
    #: but a stalled thread can hand it seconds at once; one big step would skip phase changes and
    #: break the jerk limit, so longer steps are split.
    MAX_STEP_S = 0.1

    def advance(self, dt_s: float) -> dict[str, float]:
        """Advance by *dt_s* seconds (split into steps of at most MAX_STEP_S) and return the values.

        If *dt_s* ≤ 0, return the current values without stepping (guard against
        overlay dt = 0 race when the sender reads its clock before the base is set, W6).
        """
        if dt_s <= 0:
            return self._advance_one(0.0)
        remaining = float(dt_s)
        result = None
        while remaining > 1e-9 or result is None:
            step = min(self.MAX_STEP_S, remaining)
            result = self._advance_one(step)
            remaining -= step
        return result

    def _advance_one(self, dt_s: float) -> dict[str, float]:
        """Advance by one step of *dt_s* seconds and return current signal values.

        Signal precedence (spec D5):
        1. Active event track value (highest)
        2. Motion model value
        3. STEADY_FIXED
        4. doc.steady
        5. First-tick freeze (lowest; seeded by session before first advance)

        Note: 'first-tick freezing' of STEADY_FIRST_TICK signals is the
        **session's** responsibility; the player only manages STEADY_FIXED
        and doc.steady.
        """
        t = self._t_s  # current time before this step

        # --- Determine phase for this step ---
        accel_override, entry_speed_mph = self._phase_for(t)

        # --- Step motion model ---
        self._motion.step(
            dt_s,
            accel_override=accel_override,
            entry_speed_mph=entry_speed_mph,
        )

        # --- Gather outputs ---
        motion_vals = self._motion.values()

        # Build output by precedence (lowest first so higher overrides)
        result: dict[str, float] = {}
        result.update(self._steady_values())   # STEADY_FIXED + doc.steady + first-tick
        result.update(motion_vals)             # motion overrides steady
        result.update(self._track_values_at(t, motion_vals))   # track overrides motion

        # --- Advance time ---
        self._t_s += dt_s

        # --- Fire event callbacks based on new time ---
        for idx, event in enumerate(self.events):
            if event["skipped"]:
                continue
            # start: first step where t_s crosses startS
            if not self._event_started[idx] and self._t_s >= event["startS"]:
                self._event_started[idx] = True
                self._fire("start", event)
            # end: first step where t_s is past endS (after start fired)
            if (self._event_started[idx]
                    and not self._event_ended[idx]
                    and self._t_s > event["endS"]):
                self._event_ended[idx] = True
                self._fire("end", event)

        return result

    def finish(self) -> None:
        """Force the motion model to its final (stopped, at route end) state."""
        self._motion.finish()


# ---------------------------------------------------------------------------
# Module-level timeline helper (offline; preview and tests)
# ---------------------------------------------------------------------------

def timeline(
    doc: dict,
    plan: RoutePlan,
    *,
    seed: int,
    step_s: float = 0.1,
) -> list[dict]:
    """Generate a row-per-step timeline through the full trip.

    Returns a list of dicts, each with ``'t'`` and one entry per written FQN.
    ``finish()`` is called after the last step.

    Parameters
    ----------
    doc:
        Validated scenario document.
    plan:
        Route and powertrain configuration.
    seed:
        Integer seed for the player.
    step_s:
        Time step in seconds (default 0.1 s).
    """
    player = ScenarioPlayer(doc, plan, seed=seed)
    # Offline use: no first-tick snapshot; STEADY_FIRST_TICK signals absent.
    player.seed_first_tick({})

    trip_s = (len(plan.points) - 1) * plan.tick_s
    rows: list[dict] = []
    t = 0.0
    while t < trip_s - 1e-9:
        vals = player.advance(step_s)
        row: dict[str, Any] = {"t": round(t, 6)}
        row.update(vals)
        rows.append(row)
        t += step_s

    player.finish()
    return rows
