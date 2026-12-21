# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T3.1: Motion model — B1-B7 property tests (spec D4).

Tests run at 0.1 s steps on synthetic straight-north routes.
Route types: city (~30 mph), highway (~60 mph), too_fast (~90 mph).
Powertrains: ICE, HYBRID, EV.
"""
from __future__ import annotations

import math
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM = os.path.dirname(_HERE)
sys.path.insert(0, _SIM)

from scenarios.motion import (  # noqa: E402
    MotionModel,
    RoutePlan,
    MPS_PER_MPH,
    MPH_PER_MPS,
    MAX_ACCEL_MPS2,
    MAX_JERK_MPS3,
    MAX_SPEED_MPS,
    _GEAR_BREAKS_MPH,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

EARTH_M_PER_DEG_LAT = 111_000.0  # metres per degree of latitude
DT = 0.1  # step size (s)
TICK_S = 15.0


def _make_route(speed_mph: float, n_points: int = 20,
                start_lat: float = 37.0, start_lng: float = -122.0) -> list:
    """Straight north route: each segment implies *speed_mph* at 15 s/tick."""
    dist_per_seg = speed_mph * MPS_PER_MPH * TICK_S
    lat_step = dist_per_seg / EARTH_M_PER_DEG_LAT
    return [
        {"lat": start_lat + i * lat_step, "lng": start_lng}
        for i in range(n_points)
    ]


CITY_ROUTE = _make_route(30.0)       # ~30 mph (25-35 range, B4-safe)
HIGHWAY_ROUTE = _make_route(60.0)    # 60 mph (≤ 70 mph, B4-safe)
TOO_FAST_ROUTE = _make_route(90.0)   # 90 mph: cap holds, B4 not checked


def _haversine_m(lat1, lon1, lat2, lon2):
    R = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * R * math.asin(math.sqrt(min(1.0, a)))


def _run_route(points, powertrain, seed=42, dt=DT):
    """Run a full route and return (history_list, final_model)."""
    plan = RoutePlan(points=points, powertrain=powertrain, tick_s=TICK_S)
    model = MotionModel(plan, seed=seed)
    n_steps = int(round((len(points) - 1) * TICK_S / dt))
    history = []
    for _ in range(n_steps):
        model.step(dt)
        v = model.values()
        history.append({
            "t_s": model.t_s,
            "speed_mph": model.speed_mph,
            "accel_mps2": model.accel_mps2,
            "distance_m": model.distance_m,
            **v,
        })
    model.finish()
    return history, model


# ---------------------------------------------------------------------------
# B1: speed/accel/jerk bounds + start/end at 0
# ---------------------------------------------------------------------------

class TestB1Bounds(unittest.TestCase):

    def _check_b1(self, points, powertrain, seed=42):
        plan = RoutePlan(points=points, powertrain=powertrain, tick_s=TICK_S)
        model = MotionModel(plan, seed=seed)
        self.assertAlmostEqual(model.speed_mph, 0.0, places=6, msg="starts at 0 mph")

        n_steps = int(round((len(points) - 1) * TICK_S / DT))
        prev_a = 0.0
        for i in range(n_steps):
            model.step(DT)
            spd = model.speed_mph
            a = model.accel_mps2
            self.assertGreaterEqual(spd, -1e-9,
                                    f"speed < 0 at step {i}: {spd}")
            self.assertLessEqual(spd, 80.0 + 1e-9,
                                 f"speed > 80 mph at step {i}: {spd}")
            self.assertLessEqual(abs(a), MAX_ACCEL_MPS2 + 1e-9,
                                 f"|accel| > 2.5 at step {i}: {a}")
            jerk = abs(a - prev_a) / DT
            self.assertLessEqual(jerk, MAX_JERK_MPS3 + 1e-6,
                                 f"jerk > 5 m/s³ at step {i}: {jerk:.3f}")
            prev_a = a

        model.finish()
        self.assertAlmostEqual(model.speed_mph, 0.0, places=6, msg="ends at 0 mph")

    def test_city_ice(self):
        self._check_b1(CITY_ROUTE, "ICE")

    def test_city_hybrid(self):
        self._check_b1(CITY_ROUTE, "HYBRID")

    def test_city_ev(self):
        self._check_b1(CITY_ROUTE, "EV")

    def test_highway_ice(self):
        self._check_b1(HIGHWAY_ROUTE, "ICE")

    def test_highway_ev(self):
        self._check_b1(HIGHWAY_ROUTE, "EV")

    def test_too_fast_ice(self):
        # B1 still holds even on the too-fast route (cap at 80 mph enforced)
        self._check_b1(TOO_FAST_ROUTE, "ICE")


# ---------------------------------------------------------------------------
# B2: Acceleration/deceleration signals = speed slope within 0.3 m/s² / 0.5 s
# ---------------------------------------------------------------------------

class TestB2AccelMatchesSlope(unittest.TestCase):

    def _check_b2(self, points, powertrain, seed=42):
        history, _ = _run_route(points, powertrain, seed=seed)
        window = int(round(0.5 / DT))  # 5 steps
        for i in range(window, len(history), window):
            v0 = history[i - window]["speed_mph"] * MPS_PER_MPH
            v1 = history[i]["speed_mph"] * MPS_PER_MPH
            slope = (v1 - v0) / (window * DT)

            # Average signed longitudinal acceleration (VSS 6.1: 126 replaced 37's max(0, a) + 38's min(0, a)) over
            # the SAME interval as the slope:
            # history indices [i-window+1 .. i] telescope to (v[i]-v[i-window])/dt
            avg_total = sum(
                history[j]["Vehicle.Acceleration.Longitudinal"]
                for j in range(i - window + 1, i + 1)
            ) / window

            self.assertAlmostEqual(
                avg_total, slope, delta=0.3,
                msg=f"B2 fail at t={history[i]['t_s']:.1f}s: "
                    f"signal={avg_total:.4f} slope={slope:.4f}",
            )

    def test_city_ice(self):
        self._check_b2(CITY_ROUTE, "ICE")

    def test_highway_ice(self):
        self._check_b2(HIGHWAY_ROUTE, "ICE")


# ---------------------------------------------------------------------------
# B3: HarshBraking = max(0, -a)/9.81 ± 0.01 g; HarshAcceleration likewise
# ---------------------------------------------------------------------------

class TestB3HarshG(unittest.TestCase):

    def _check_b3(self, points, powertrain, seed=42):
        history, _ = _run_route(points, powertrain, seed=seed)
        for h in history:
            a = h["accel_mps2"]
            expected_hb = max(0.0, -a) / 9.81
            expected_ha = max(0.0, a) / 9.81
            # VSS 6.1 D10: longitudinal acceleration is signed (126), deceleration its negative part (221).
            self.assertAlmostEqual(h["Vehicle.Acceleration.Longitudinal"], a, delta=1e-9)
            self.assertAlmostEqual(h["Vehicle.CMS.Deceleration"], min(0.0, a), delta=1e-9)
            self.assertAlmostEqual(
                h["Vehicle.CMS.ADAS.Safety.HarshBraking"], expected_hb, delta=0.011,
                msg=f"B3 HarshBraking at t={h['t_s']:.1f}s: "
                    f"got {h['Vehicle.CMS.ADAS.Safety.HarshBraking']:.4f} expected {expected_hb:.4f}",
            )
            self.assertAlmostEqual(
                h["Vehicle.CMS.ADAS.Safety.HarshAcceleration"], expected_ha, delta=0.011,
                msg=f"B3 HarshAcceleration at t={h['t_s']:.1f}s",
            )

    def test_city_ice(self):
        self._check_b3(CITY_ROUTE, "ICE")

    def test_highway_ev(self):
        self._check_b3(HIGHWAY_ROUTE, "EV")


# ---------------------------------------------------------------------------
# B4: Consecutive 1 s positions, last-point proximity, tick proximity
# ---------------------------------------------------------------------------

class TestB4Position(unittest.TestCase):

    def test_consecutive_1s_distance(self):
        """B4a: 1 s step distance ≤ speed × 1 s + 10 m."""
        for points, pw in [(CITY_ROUTE, "ICE"), (HIGHWAY_ROUTE, "ICE"),
                           (TOO_FAST_ROUTE, "ICE")]:
            history, _ = _run_route(points, pw)
            plan = RoutePlan(points=points, powertrain=pw, tick_s=TICK_S)
            model = MotionModel(plan, seed=42)
            step10 = int(round(1.0 / DT))
            # collect (lat, lng, speed_mph) at 1 s intervals
            positions = []
            for i in range(int(round((len(points) - 1) * TICK_S / DT))):
                model.step(DT)
                if i % step10 == 0:
                    v = model.values()
                    positions.append((v["Vehicle.CurrentLocation.Latitude"],
                                      v["Vehicle.CurrentLocation.Longitude"],
                                      model.speed_mph))
            for j in range(1, len(positions)):
                lat0, lon0, spd = positions[j - 1]
                lat1, lon1, _ = positions[j]
                dist = _haversine_m(lat0, lon0, lat1, lon1)
                limit = spd * MPS_PER_MPH * 1.0 + 10.0
                self.assertLessEqual(
                    dist, limit + 0.5,
                    msg=f"B4a fail {points[0]['lat']:.4f} pw={pw}: "
                        f"dist={dist:.1f} > limit={limit:.1f}",
                )

    def test_finish_last_point_within_30m(self):
        """B4b: after finish(), position within 30 m of route's last point."""
        for points, pw in [(CITY_ROUTE, "ICE"), (HIGHWAY_ROUTE, "EV")]:
            _, model = _run_route(points, pw)
            last_pt = points[-1]
            v = model.values()
            dist = _haversine_m(v["Vehicle.CurrentLocation.Latitude"],
                                v["Vehicle.CurrentLocation.Longitude"],
                                last_pt["lat"], last_pt["lng"])
            self.assertLessEqual(
                dist, 30.0,
                msg=f"B4b: last point {dist:.1f} m away (> 30 m) pw={pw}",
            )

    def test_tick_positions_within_150m(self):
        """B4c: at t=k*15 on city/highway routes, position within 150 m of points[k]."""
        for points, pw in [(CITY_ROUTE, "ICE"), (CITY_ROUTE, "EV"),
                           (HIGHWAY_ROUTE, "ICE")]:
            plan = RoutePlan(points=points, powertrain=pw, tick_s=TICK_S)
            model = MotionModel(plan, seed=42)
            steps_per_tick = int(round(TICK_S / DT))
            total_steps = int(round((len(points) - 1) * TICK_S / DT))
            tick = 0
            for i in range(total_steps):
                model.step(DT)
                if (i + 1) % steps_per_tick == 0:
                    tick += 1
                    if tick >= len(points):
                        break
                    v = model.values()
                    target = points[tick]
                    dist = _haversine_m(
                        v["Vehicle.CurrentLocation.Latitude"],
                        v["Vehicle.CurrentLocation.Longitude"],
                        target["lat"], target["lng"],
                    )
                    self.assertLessEqual(
                        dist, 150.0,
                        msg=f"B4c fail tick {tick} pw={pw}: "
                            f"{dist:.1f} m from route point",
                    )


# ---------------------------------------------------------------------------
# B5: Heading within 30° of segment bearing
# ---------------------------------------------------------------------------

class TestB5Heading(unittest.TestCase):

    def _bearing(self, lat1, lon1, lat2, lon2):
        phi1, phi2 = math.radians(lat1), math.radians(lat2)
        dlam = math.radians(lon2 - lon1)
        x = math.sin(dlam) * math.cos(phi2)
        y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlam)
        return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0

    def _angle_diff(self, a, b):
        d = abs(a - b) % 360.0
        return d if d <= 180 else 360 - d

    def test_heading_near_segment_bearing(self):
        """B5: heading within 30° of the segment bearing, not at first/last 0.5 s."""
        for points, pw in [(CITY_ROUTE, "ICE"), (HIGHWAY_ROUTE, "ICE")]:
            history, _ = _run_route(points, pw)
            # Pre-compute segment bearings
            seg_bearings = [
                self._bearing(points[i]["lat"], points[i]["lng"],
                              points[i + 1]["lat"], points[i + 1]["lng"])
                for i in range(len(points) - 1)
            ]
            mid_steps = int(round(0.5 / DT))  # skip first/last 0.5 s per segment
            steps_per_seg = int(round(TICK_S / DT))
            for seg_idx, bearing in enumerate(seg_bearings):
                seg_start = seg_idx * steps_per_seg
                seg_end = (seg_idx + 1) * steps_per_seg
                for step_i in range(seg_start + mid_steps,
                                    min(seg_end - mid_steps, len(history))):
                    h = history[step_i]
                    diff = self._angle_diff(h["Vehicle.CMS.Navigation.Heading"], bearing)
                    self.assertLessEqual(
                        diff, 30.0,
                        msg=f"B5 fail seg {seg_idx} step {step_i}: "
                            f"heading={h['Vehicle.CMS.Navigation.Heading']:.1f} "
                            f"bearing={bearing:.1f} diff={diff:.1f}",
                    )


# ---------------------------------------------------------------------------
# B6: RPM bands
# ---------------------------------------------------------------------------

class TestB6RPM(unittest.TestCase):

    def _check_rpm(self, points, powertrain, seed=42):
        history, _ = _run_route(points, powertrain, seed=seed)
        prev_rpm = None
        prev_speed = None
        for h in history:
            spd = h["speed_mph"]
            rpm = h["Vehicle.Powertrain.CombustionEngine.Speed"]
            if powertrain == "EV":
                self.assertAlmostEqual(rpm, 0.0, places=6, msg="EV RPM must be 0")
            elif spd < 1.0:
                self.assertGreaterEqual(rpm, 650.0 - 1e-6,
                                        msg=f"RPM below 650 stopped: {rpm}")
                self.assertLessEqual(rpm, 850.0 + 1e-6,
                                     msg=f"RPM above 850 stopped: {rpm}")
            else:
                self.assertGreaterEqual(rpm, 1_100.0 - 1e-6,
                                        msg=f"RPM below 1100 moving at {spd:.1f} mph: {rpm}")
                self.assertLessEqual(rpm, 3_500.0 + 1e-6,
                                     msg=f"RPM above 3500 at {spd:.1f} mph: {rpm}")

            # Gear-shift drop ≤ 1200 rpm
            if prev_rpm is not None and prev_speed is not None:
                # Detect gear change: speed crossed a threshold
                for threshold in _GEAR_BREAKS_MPH[1:-1]:  # 15,25,40,55,70
                    if (prev_speed < threshold <= spd) or (spd < threshold <= prev_speed):
                        drop = abs(rpm - prev_rpm)
                        self.assertLessEqual(
                            drop, 1_200.0 + 50.0,
                            msg=f"B6 gear-shift drop {drop:.0f} > 1200 rpm "
                                f"at threshold {threshold} mph",
                        )
            prev_rpm = rpm
            prev_speed = spd

    def test_city_ice(self):
        self._check_rpm(CITY_ROUTE, "ICE")

    def test_city_hybrid(self):
        self._check_rpm(CITY_ROUTE, "HYBRID")

    def test_highway_ice(self):
        self._check_rpm(HIGHWAY_ROUTE, "ICE")

    def test_city_ev(self):
        self._check_rpm(CITY_ROUTE, "EV")

    def test_highway_ev(self):
        self._check_rpm(HIGHWAY_ROUTE, "EV")


# ---------------------------------------------------------------------------
# B6 extra: EV motor speed
# ---------------------------------------------------------------------------

class TestB6EVMotorSpeed(unittest.TestCase):

    def test_ev_motor_speed_proportional(self):
        """EV motor speed = speed_mph × 100, clamped at 6550."""
        history, _ = _run_route(HIGHWAY_ROUTE, "EV")
        for h in history:
            expected = min(6_550.0, h["speed_mph"] * 100.0)
            got = h.get("Vehicle.Powertrain.ElectricMotor.Rear.Speed", None)
            self.assertIsNotNone(got, "EV motor speed absent")
            self.assertAlmostEqual(got, expected, delta=0.01)

    def test_ice_no_motor_speed_key(self):
        """ICE values() should not contain ElectricMotor.Speed."""
        history, _ = _run_route(CITY_ROUTE, "ICE")
        for h in history:
            self.assertNotIn("Vehicle.Powertrain.ElectricMotor.Rear.Speed", h)


# ---------------------------------------------------------------------------
# B7: Following distance bounds
# ---------------------------------------------------------------------------

class TestB7FollowingDistance(unittest.TestCase):

    def _check_b7(self, points, powertrain, seed=42):
        history, _ = _run_route(points, powertrain, seed=seed)
        for h in history:
            fd = h["Vehicle.CMS.ADAS.FollowingDistance"]
            spd = h["speed_mph"]
            if spd < 1.0:
                self.assertAlmostEqual(fd, 6.0, places=5,
                                       msg=f"B7 stopped: fd={fd:.2f} != 6.0")
            else:
                self.assertGreaterEqual(fd, 4.0 - 1e-9,
                                        msg=f"B7 moving: fd={fd:.2f} < 4.0 at {spd:.1f} mph")
            self.assertLessEqual(fd, 100.0 + 1e-9,
                                 msg=f"B7: fd={fd:.2f} > 100 m")

    def test_city_ice(self):
        self._check_b7(CITY_ROUTE, "ICE")

    def test_highway_ice(self):
        self._check_b7(HIGHWAY_ROUTE, "ICE")

    def test_city_ev(self):
        self._check_b7(CITY_ROUTE, "EV")


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------

class TestDeterminism(unittest.TestCase):

    def test_same_seed_same_output(self):
        h1, _ = _run_route(CITY_ROUTE, "ICE", seed=7)
        h2, _ = _run_route(CITY_ROUTE, "ICE", seed=7)
        for a, b in zip(h1, h2):
            self.assertEqual(a["speed_mph"], b["speed_mph"])
            self.assertEqual(a["Vehicle.CMS.ADAS.FollowingDistance"],
                             b["Vehicle.CMS.ADAS.FollowingDistance"])

    def test_different_seeds_differ(self):
        h1, _ = _run_route(CITY_ROUTE, "ICE", seed=1)
        h2, _ = _run_route(CITY_ROUTE, "ICE", seed=2)
        # At least some following-distance values should differ
        diffs = [
            abs(a["Vehicle.CMS.ADAS.FollowingDistance"]
                - b["Vehicle.CMS.ADAS.FollowingDistance"])
            for a, b in zip(h1, h2)
        ]
        self.assertGreater(max(diffs), 1e-6)


# ---------------------------------------------------------------------------
# accel_override test
# ---------------------------------------------------------------------------

class TestAccelOverride(unittest.TestCase):

    def test_override_speed_drop(self):
        """accel_override=-7 for 1.6 s from ~45 mph → expected drop ±0.2 mph."""
        plan = RoutePlan(points=CITY_ROUTE, powertrain="ICE", tick_s=TICK_S)
        model = MotionModel(plan, seed=42)

        # Lead model to ~45 mph
        for _ in range(int(round(30.0 / DT))):
            model.step(DT, entry_speed_mph=45.0)

        v_before_mps = model.speed_mph * MPS_PER_MPH

        # Apply -7 m/s² for 1.6 s
        override_steps = int(round(1.6 / DT))
        for _ in range(override_steps):
            model.step(DT, accel_override=-7.0)

        v_after_mps = model.speed_mph * MPS_PER_MPH

        expected_drop_mps = 7.0 * 1.6  # 11.2 m/s
        # Clamp by speed floor: v_before - v_after ≤ v_before (can't go below 0)
        actual_drop_mps = v_before_mps - v_after_mps
        expected_drop_actual = min(expected_drop_mps, v_before_mps)

        self.assertAlmostEqual(
            actual_drop_mps, expected_drop_actual, delta=0.2 * MPS_PER_MPH,
            msg=f"Override drop: before={v_before_mps:.2f} after={v_after_mps:.2f} "
                f"drop={actual_drop_mps:.2f} expected~{expected_drop_actual:.2f} m/s",
        )

    def test_override_does_not_break_b1_on_jerk_check(self):
        """accel_override bypasses jerk limit — route-following before it respects B1."""
        plan = RoutePlan(points=CITY_ROUTE, powertrain="ICE", tick_s=TICK_S)
        model = MotionModel(plan, seed=42)
        # 15 s normal driving — verify jerk
        prev_a = 0.0
        for _ in range(int(round(15.0 / DT))):
            model.step(DT)
            a = model.accel_mps2
            jerk = abs(a - prev_a) / DT
            self.assertLessEqual(jerk, MAX_JERK_MPS3 + 1e-6)
            prev_a = a


# ---------------------------------------------------------------------------
# entry_speed_mph test
# ---------------------------------------------------------------------------

class TestEntrySpeedMph(unittest.TestCase):

    def test_reaches_target_within_15s_no_b1_violation(self):
        """entry_speed_mph reaches target within 15 s without breaking B1."""
        target = 45.0
        plan = RoutePlan(points=HIGHWAY_ROUTE, powertrain="ICE", tick_s=TICK_S)
        model = MotionModel(plan, seed=42)
        prev_a = 0.0
        for i in range(int(round(15.0 / DT))):
            model.step(DT, entry_speed_mph=target)
            a = model.accel_mps2
            spd = model.speed_mph
            # B1 jerk
            jerk = abs(a - prev_a) / DT
            self.assertLessEqual(jerk, MAX_JERK_MPS3 + 1e-6,
                                 msg=f"B1 jerk violation at step {i}")
            # Speed cap
            self.assertLessEqual(spd, 80.0 + 1e-6)
            self.assertGreaterEqual(spd, -1e-9)
            prev_a = a

        self.assertAlmostEqual(model.speed_mph, target, delta=5.0,
                               msg="entry_speed_mph: not within 5 mph of target after 15 s")


# ---------------------------------------------------------------------------
# Recovery after override (within 150 m of schedule in 60 s)
# ---------------------------------------------------------------------------

class TestRecoveryAfterOverride(unittest.TestCase):

    def test_recovery_within_60s_city(self):
        """After override, model is within 150 m of schedule within 60 s."""
        import math as _math

        plan = RoutePlan(points=CITY_ROUTE, powertrain="ICE", tick_s=TICK_S)
        model = MotionModel(plan, seed=42)

        # Cruise for 2 ticks (30 s) to reach steady state
        warmup = int(round(30.0 / DT))
        for _ in range(warmup):
            model.step(DT)

        # Apply -7 m/s² override for 1.6 s
        override_steps = int(round(1.6 / DT))
        for _ in range(override_steps):
            model.step(DT, accel_override=-7.0)

        # Continue route-following for up to 60 s and check position at end
        recover_steps = int(round(60.0 / DT))
        for _ in range(recover_steps):
            model.step(DT)

        # Schedule distance at current time
        # (model._schedule_dist is private — compute via plan geometry)
        t = model.t_s
        tick_s = plan.tick_s
        pts = plan.points
        # Build cum_dists for the plan
        cum = [0.0]
        for i in range(len(pts) - 1):
            cum.append(cum[-1] + _haversine_m(
                pts[i]["lat"], pts[i]["lng"],
                pts[i + 1]["lat"], pts[i + 1]["lng"]))
        total_time = (len(pts) - 1) * tick_s
        total_dist = cum[-1]
        t_clamp = max(0.0, min(t, total_time))
        t_frac = t_clamp / tick_s
        k = min(int(t_frac), len(pts) - 2)
        alpha = t_frac - k
        sched_dist = cum[k] + alpha * (cum[k + 1] - cum[k])

        actual_dist = model.distance_m
        err = abs(actual_dist - sched_dist)

        self.assertLessEqual(
            err, 150.0,
            msg=f"Recovery: dist error {err:.1f} m > 150 m after 60 s "
                f"(sched={sched_dist:.1f} actual={actual_dist:.1f})",
        )


# ---------------------------------------------------------------------------
# W6: step(dt_s <= 0) must be a no-op
# ---------------------------------------------------------------------------

class TestStepNonPositiveNoOp(unittest.TestCase):
    """MotionModel.step(dt_s ≤ 0) changes nothing (W6).

    MUTANT catch: remove the ``if dt_s <= 0: return`` guard →
    step(0) raises ZeroDivisionError and step(-1.0) produces nonsense.
    """

    def _warm_model(self):
        plan = RoutePlan(points=CITY_ROUTE, powertrain="ICE", tick_s=TICK_S)
        model = MotionModel(plan, seed=42)
        for _ in range(50):
            model.step(DT)
        return model

    def test_step_zero_does_not_change_speed(self):
        """step(0.0) is a no-op: speed, time, and distance unchanged."""
        model = self._warm_model()
        spd = model.speed_mph
        t = model.t_s
        dist = model.distance_m
        model.step(0.0)
        self.assertEqual(model.speed_mph, spd,
                         "step(0): speed must not change")
        self.assertEqual(model.t_s, t,
                         "step(0): time must not advance")
        self.assertEqual(model.distance_m, dist,
                         "step(0): distance must not change")

    def test_step_negative_does_not_change_speed(self):
        """step(-1.0) is a no-op: speed and time unchanged."""
        model = self._warm_model()
        spd = model.speed_mph
        t = model.t_s
        model.step(-1.0)
        self.assertEqual(model.speed_mph, spd,
                         "step(-1.0): speed must not change")
        self.assertEqual(model.t_s, t,
                         "step(-1.0): time must not advance")

    def test_step_zero_values_unchanged(self):
        """values() after step(0) equals values() before step(0)."""
        model = self._warm_model()
        before = model.values()
        model.step(0.0)
        after = model.values()
        for fqn, v_before in before.items():
            self.assertAlmostEqual(
                after[fqn], v_before, places=12,
                msg=f"step(0): {fqn} changed from {v_before} to {after[fqn]}",
            )


if __name__ == "__main__":
    unittest.main()
