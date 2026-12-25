# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Motion model for scenario drives (spec D4).

Pure Python, stdlib only — no AWS, no CAN.

The model integrates a jerk-limited longitudinal controller that follows a
route schedule (each point[k] is due at t = k * tick_s), producing VSS
signals for speed, acceleration, RPM, position, heading and following
distance (spec B1-B7).
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MPS_PER_MPH: float = 0.44704
MPH_PER_MPS: float = 1.0 / MPS_PER_MPH

# Longitudinal limits (spec B1)
MAX_SPEED_MPS: float = 80.0 * MPS_PER_MPH   # 35.763 m/s
MAX_ACCEL_MPS2: float = 2.5
MAX_JERK_MPS3: float = 5.0                   # |Δa| ≤ 5 m/s³ → per dt: 5*dt

EARTH_RADIUS_M: float = 6_371_000.0

# RPM model (spec B6): ICE / HYBRID
_GEAR_BREAKS_MPH = (0.0, 15.0, 25.0, 40.0, 55.0, 70.0, 80.0)
_RPM_IDLE_LOW = 650.0
_RPM_IDLE_HIGH = 850.0
_RPM_MOVE_LOW = 1_100.0    # RPM at bottom of gear 1 (> 1 mph)
_RPM_MOVE_HIGH = 3_500.0   # RPM at top of each gear (upshift point)
# Drop at each shift: 3500 − 2300 = 1200 (gear 1 continues to 3500;
# gears 2+ begin at 2300 so the drop is exactly 1200).
_RPM_SHIFT_RESET = _RPM_MOVE_HIGH - 1_200.0  # 2300

# Following distance (spec B7)
_GAP_S_MIN = 1.6
_GAP_S_MAX = 2.4
_FOLLOW_DIST_FLOOR_MOVING = 4.0
_FOLLOW_DIST_STOPPED = 6.0
_FOLLOW_DIST_MAX = 100.0
_STOPPED_THRESHOLD_MPS = 1.0 * MPS_PER_MPH  # < 1 mph → stopped

# HarshBraking / HarshAcceleration clamp (spec D4)
_HARSH_MAX_G = 1.02

# EV motor speed (spec D4)
_EV_MOTOR_SPEED_MAX = 6_550.0  # rpm

# Schedule-following controller horizon (s).  Must satisfy H > 2*tick_s to
# avoid oscillation; 32 s gives decay factor 1 − 15/32 = 0.53 per tick.
_HORIZON_S = 32.0

# Speed-controller proportional time constant (s): a = error/T_CTRL
_T_CTRL = 1.5


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2.0 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, a)))


def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Forward azimuth from point 1 to point 2 in degrees [0, 360)."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlam = math.radians(lon2 - lon1)
    x = math.sin(dlam) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlam)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

@dataclass
class RoutePlan:
    """Specifies the route and powertrain for a motion-model session.

    Parameters
    ----------
    points:
        Ordered list of ``{'lat': float, 'lng': float}`` dicts.  Point k is
        due at ``t = k * tick_s``; the trip lasts ``(len(points)-1) * tick_s``
        seconds.
    powertrain:
        ``'ICE'``, ``'HYBRID'`` or ``'EV'``.
    tick_s:
        Seconds between consecutive route points (default 15 s).
    """
    points: list
    powertrain: str
    tick_s: float = 15.0


# ---------------------------------------------------------------------------
# RPM helper (outside class so mutant tests can patch)
# ---------------------------------------------------------------------------

def _gear_index(speed_mph: float) -> int:
    """Zero-based gear index for *speed_mph* (0 = first gear)."""
    for i, threshold in enumerate(_GEAR_BREAKS_MPH[1:]):
        if speed_mph < threshold:
            return i
    return len(_GEAR_BREAKS_MPH) - 2


def _rpm_for_speed(speed_mph: float, idle_rpm: float) -> float:
    """Engine RPM for ICE / HYBRID at *speed_mph*.

    Gear model: gear 1 maps [1, 15) mph → [RPM_MOVE_LOW, RPM_MOVE_HIGH];
    gears 2-6 map [lo, hi) mph → [RPM_SHIFT_RESET, RPM_MOVE_HIGH].
    Drop at each upshift = 1 200 rpm (spec B6).
    """
    if speed_mph < 1.0:
        return idle_rpm
    g = _gear_index(speed_mph)
    lo = max(1.0, _GEAR_BREAKS_MPH[g])
    hi = _GEAR_BREAKS_MPH[g + 1]
    rpm_lo = _RPM_MOVE_LOW if g == 0 else _RPM_SHIFT_RESET
    span = max(1e-6, hi - lo)
    t = max(0.0, min(1.0, (speed_mph - lo) / span))
    return rpm_lo + t * (_RPM_MOVE_HIGH - rpm_lo)


# ---------------------------------------------------------------------------
# Motion model
# ---------------------------------------------------------------------------

class MotionModel:
    """Longitudinal + position model for a scenario drive (spec D4).

    Parameters
    ----------
    plan:
        Route and powertrain configuration.
    seed:
        Integer seed for the ``random.Random`` instance; the model uses
        no other source of randomness.
    """

    def __init__(self, plan: RoutePlan, *, seed: int) -> None:
        self._plan = plan
        self._rng = random.Random(seed)

        # Pre-compute cumulative distances along the polyline.
        pts = plan.points
        self._seg_dists: list[float] = []
        self._cum_dists: list[float] = [0.0]
        for i in range(len(pts) - 1):
            d = _haversine(pts[i]["lat"], pts[i]["lng"],
                           pts[i + 1]["lat"], pts[i + 1]["lng"])
            self._seg_dists.append(max(d, 1e-6))
            self._cum_dists.append(self._cum_dists[-1] + max(d, 1e-6))

        self._total_dist: float = self._cum_dists[-1]
        self._total_time: float = (len(pts) - 1) * plan.tick_s

        # Segment bearings
        self._seg_bearings: list[float] = [
            _bearing(pts[i]["lat"], pts[i]["lng"],
                     pts[i + 1]["lat"], pts[i + 1]["lng"])
            for i in range(len(pts) - 1)
        ]

        # --- Longitudinal state ---
        self._t_s: float = 0.0
        self._speed_mps: float = 0.0
        # `_cmd_accel` tracks the last jerk-limited command for jerk book-keeping.
        self._cmd_accel: float = 0.0
        # `_accel_mps2` is the returned property: actual Δv/Δt.
        self._accel_mps2: float = 0.0
        self._dist_m: float = 0.0

        # --- Stochastic state (seeded) ---
        # Following-distance time-gap (random walk in [1.6, 2.4] s)
        self._gap_s: float = self._rng.uniform(
            (_GAP_S_MIN + _GAP_S_MAX) / 2 - 0.1,
            (_GAP_S_MIN + _GAP_S_MAX) / 2 + 0.1,
        )
        # Idle RPM (fixed per seed within spec band)
        self._idle_rpm: float = self._rng.uniform(_RPM_IDLE_LOW, _RPM_IDLE_HIGH)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _schedule_dist(self, t: float) -> float:
        """Scheduled cumulative distance at time *t*."""
        if t <= 0.0:
            return 0.0
        if t >= self._total_time:
            return self._total_dist
        t_frac = t / self._plan.tick_s
        k = min(int(t_frac), len(self._seg_dists) - 1)
        alpha = t_frac - k
        return self._cum_dists[k] + alpha * self._seg_dists[k]

    def _desired_speed_mps(self) -> float:
        """Target speed from the route schedule look-ahead controller."""
        if self._t_s >= self._total_time:
            return 0.0

        # Schedule look-ahead: target the speed that covers the needed
        # distance to match the schedule at t + horizon.
        horizon = min(_HORIZON_S, self._total_time - self._t_s)
        if horizon < 0.05:
            return 0.0
        t_ahead = self._t_s + horizon
        sched_ahead = self._schedule_dist(t_ahead)
        needed = max(0.0, sched_ahead - self._dist_m)
        sched_speed = needed / horizon

        # Braking constraint: speed must not exceed what allows stopping
        # within the remaining distance.
        remaining = max(0.0, self._total_dist - self._dist_m)
        if remaining < 1e-3:
            return 0.0
        braking_limit = math.sqrt(2.0 * MAX_ACCEL_MPS2 * remaining)

        return max(0.0, min(MAX_SPEED_MPS, min(sched_speed, braking_limit)))

    def _locate(self, dist: float) -> tuple[float, float, int]:
        """Return (lat, lng, seg_index) for cumulative distance *dist*."""
        d = max(0.0, min(dist, self._total_dist))
        # Find segment via linear scan (routes are short in tests)
        k = 0
        for i in range(len(self._seg_dists)):
            if d <= self._cum_dists[i + 1]:
                k = i
                break
        else:
            k = len(self._seg_dists) - 1

        seg_len = self._seg_dists[k]
        alpha = 0.0 if seg_len < 1e-9 else (d - self._cum_dists[k]) / seg_len
        alpha = max(0.0, min(1.0, alpha))
        pts = self._plan.points
        lat = pts[k]["lat"] + alpha * (pts[k + 1]["lat"] - pts[k]["lat"])
        lng = pts[k]["lng"] + alpha * (pts[k + 1]["lng"] - pts[k]["lng"])
        return lat, lng, k

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def step(
        self,
        dt_s: float,
        *,
        accel_override: Optional[float] = None,
        entry_speed_mph: Optional[float] = None,
    ) -> None:
        """Advance the model by *dt_s* seconds.

        Parameters
        ----------
        dt_s:
            Time step in seconds (typically 0.1 s).
        accel_override:
            If provided, the model uses exactly this acceleration (m/s²) for
            this step; speed is floored at 0.  Jerk limits do NOT apply.
        entry_speed_mph:
            If provided (and accel_override is None), the model drives toward
            this speed (lead-in).  B1 limits apply.
        """
        if dt_s <= 0:
            # Zero or negative step: no-op (guard against overlay dt=0 race, W6)
            return
        old_speed = self._speed_mps

        if accel_override is not None:
            # Exact acceleration, no limits.
            a = float(accel_override)
            new_speed = max(0.0, old_speed + a * dt_s)
            self._cmd_accel = a
        else:
            # Route-following or entry-speed lead-in — B1 limits apply.
            if entry_speed_mph is not None:
                target_mps = float(entry_speed_mph) * MPS_PER_MPH
                target_mps = max(0.0, min(MAX_SPEED_MPS, target_mps))
            else:
                target_mps = self._desired_speed_mps()

            # Proportional speed controller → desired acceleration
            raw_a = (target_mps - old_speed) / _T_CTRL
            # Clamp to ±2.5 m/s²
            desired_a = max(-MAX_ACCEL_MPS2, min(MAX_ACCEL_MPS2, raw_a))
            # Apply jerk limit: |Δa| ≤ MAX_JERK * dt_s
            max_da = MAX_JERK_MPS3 * dt_s
            a = max(self._cmd_accel - max_da,
                    min(self._cmd_accel + max_da, desired_a))
            a = max(-MAX_ACCEL_MPS2, min(MAX_ACCEL_MPS2, a))
            self._cmd_accel = a
            new_speed = max(0.0, old_speed + a * dt_s)

        # Trapezoidal distance integration
        self._dist_m += 0.5 * (old_speed + new_speed) * dt_s
        # Actual achieved acceleration (Δv/Δt) — satisfies B2 exactly
        self._accel_mps2 = (new_speed - old_speed) / dt_s
        self._speed_mps = new_speed
        self._t_s += dt_s

        # Following-distance gap: slow random walk
        delta = self._rng.uniform(-0.005, 0.005) * dt_s
        self._gap_s = max(_GAP_S_MIN, min(_GAP_S_MAX, self._gap_s + delta))

    def finish(self) -> None:
        """Force speed to 0 and position to the route's last point."""
        self._speed_mps = 0.0
        self._cmd_accel = 0.0
        self._accel_mps2 = 0.0
        self._dist_m = self._total_dist

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def t_s(self) -> float:
        """Current simulation time (seconds)."""
        return self._t_s

    @property
    def speed_mph(self) -> float:
        """Current speed in mph."""
        return self._speed_mps * MPH_PER_MPS

    @property
    def accel_mps2(self) -> float:
        """Actual acceleration = Δv/Δt (m/s²)."""
        return self._accel_mps2

    @property
    def distance_m(self) -> float:
        """Cumulative distance integrated from speed (metres)."""
        return self._dist_m

    # ------------------------------------------------------------------
    # VSS signal output
    # ------------------------------------------------------------------

    def values(self) -> dict:
        """Return a VSS FQN → value dict for the current state (spec D4).

        Includes ``Vehicle.Powertrain.ElectricMotor.Rear.Speed`` only for
        ``powertrain == 'EV'``.
        """
        a = self._accel_mps2
        spd_mph = self._speed_mps * MPH_PER_MPS

        lat, lng, seg_idx = self._locate(self._dist_m)
        heading = self._seg_bearings[min(seg_idx, len(self._seg_bearings) - 1)]

        # Following distance
        if self._speed_mps < _STOPPED_THRESHOLD_MPS:
            follow_dist = _FOLLOW_DIST_STOPPED
        else:
            follow_dist = max(
                _FOLLOW_DIST_FLOOR_MOVING,
                min(_FOLLOW_DIST_MAX, self._speed_mps * self._gap_s),
            )

        # RPM
        pt = self._plan.powertrain
        if pt == "EV":
            rpm = 0.0
        else:
            rpm = _rpm_for_speed(spd_mph, self._idle_rpm)

        # Harsh g-values (clamped to 1.02 g)
        harsh_braking = min(_HARSH_MAX_G, max(0.0, -a) / 9.81)
        harsh_accel = min(_HARSH_MAX_G, max(0.0, a) / 9.81)

        result = {
            "Vehicle.Speed": spd_mph,
            # VSS 6.1 D10: the retired Performance.* rows merged into their canonicals. Longitudinal acceleration is
            # signed (126's semantics; the old 37 wrote max(0, a)); deceleration stays the negative part (221).
            "Vehicle.Acceleration.Longitudinal": a,
            "Vehicle.CMS.Deceleration": min(0.0, a),
            "Vehicle.CMS.ADAS.Safety.HarshBraking": harsh_braking,
            "Vehicle.CMS.ADAS.Safety.HarshAcceleration": harsh_accel,
            "Vehicle.CurrentLocation.Latitude": lat,
            "Vehicle.CurrentLocation.Longitude": lng,
            "Vehicle.CMS.Navigation.Heading": heading,
            # Metres (112). VSS 6.1 T3.11: retired 65's path left the writers; the seconds are 1406's (the generator).
            "Vehicle.CMS.ADAS.FollowingDistance": follow_dist,
            "Vehicle.Powertrain.CombustionEngine.Speed": rpm,
        }

        if pt == "EV":
            result["Vehicle.Powertrain.ElectricMotor.Rear.Speed"] = min(
                _EV_MOTOR_SPEED_MAX, spd_mph * 100.0
            )

        return result
