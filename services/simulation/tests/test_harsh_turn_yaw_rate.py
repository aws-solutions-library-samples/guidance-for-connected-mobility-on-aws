# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The simulator's ``harsh_turn`` is signal 120's yaw rate in deg/s, so harsh cornering fires on a harsh corner only.

Issue 2026-12-15-harsh-cornering-threshold-unit (option A). The simulator used to copy its lateral acceleration (m/s^2)
into ``harsh_turn``; the rule now compares deg/s with 45 (seed_event_catalog.py). Checked here:
- the derivation (``omega = a / v``, deg/s, 0-102.3, 0 below walking pace);
- frames from the real simulator: a forced harsh corner is above the seeded threshold on both paths' field (MQTT
  ``harsh_turn``, FWE ``safetyHarshTurn``); healthy driving, and a highway lane change, are below it;
- ``lateralAcceleration`` is still the lateral acceleration in m/s^2 (TripProcessor's driver score reads it).

Mutants (2026-12-15, prompt 340; each applied, this file failed, restored): the forced corner taken at the frame's
speed instead of HARSH_CORNER_SPEED_MPS; ``harsh_turn`` back to ``lateral_acceleration``; the derivation without the
rad -> deg conversion; (review c1 W2) the normal corner speed as ``current_speed * 1.0`` and ``* 0.1``.

Run from services/:  python -m pytest simulation/tests/test_harsh_turn_yaw_rate.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import random
import sys
import unittest
from decimal import Decimal

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import test_catalog_ordinary_fields as base  # noqa: E402  (paths, sim)

rts, _d1 = base.rts, base._d1

_SEED = os.path.join(_HERE, os.pardir, os.pardir, os.pardir, "deployment", "scripts", "seed_event_catalog.py")


def _seed_threshold() -> float:
    spec = importlib.util.spec_from_file_location("_p340_seed_event_catalog", _SEED)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    row = next(r for r in mod.EVENTS if r["event_id"] == "safety.harsh_cornering")
    assert row["json_fields"] == ["harsh_turn"] and row["threshold_operator"] == ">"
    return float(Decimal(str(row["threshold_value"])))


THRESHOLD = _seed_threshold()
MPH = 0.44704


def _frames(force: bool, n: int = 40) -> list[dict]:
    random.seed(20261215 if force else 20261216)
    sim = _d1._sim(safety_rate=0.0)
    out = []
    for _ in range(n):
        vs = rts.VehicleState()
        vs.safety_rate = 0.0
        if force:
            vs.force_safety_event = "harsh_cornering"
        vs.route = [{"lat": 47.6 + i * 1e-3, "lng": -122.33} for i in range(60)]
        vs.route_index = 1
        vs.trip_started = vs.engine_on = True
        vs.current_trip_id, vs.current_driver_id = "TRIP-1", "DRV-1"
        for _i in range(10):
            with contextlib.redirect_stdout(io.StringIO()):
                out.append(sim.generate_telemetry_data(_d1._EV, vs, False))
    return out


class TestDerivation(unittest.TestCase):

    def test_yaw_rate_is_lateral_over_speed_in_deg_s(self):
        self.assertAlmostEqual(rts.harsh_turn_yaw_rate_deg_s(5.0, 10.0), 28.6, places=1)   # 0.5 rad/s
        self.assertAlmostEqual(rts.harsh_turn_yaw_rate_deg_s(-5.0, 10.0), 28.6, places=1)  # magnitude only

    def test_clamped_to_signal_120s_range(self):
        self.assertEqual(rts.harsh_turn_yaw_rate_deg_s(9.0, 0.6), rts.HARSH_TURN_MAX_DEG_S)
        self.assertEqual(rts.HARSH_TURN_MAX_DEG_S, 102.3)

    def test_zero_when_not_moving_or_not_turning(self):
        self.assertEqual(rts.harsh_turn_yaw_rate_deg_s(6.0, 0.0), 0.0)
        self.assertEqual(rts.harsh_turn_yaw_rate_deg_s(6.0, 0.4), 0.0)
        self.assertEqual(rts.harsh_turn_yaw_rate_deg_s(0.0, 20.0), 0.0)
        self.assertEqual(rts.harsh_turn_yaw_rate_deg_s(None, 20.0), 0.0)

    def test_forced_band_at_the_corner_speed_is_above_the_threshold(self):
        for lat in (5.0, 6.0, 7.0):
            with self.subTest(lat=lat):
                self.assertGreater(rts.harsh_turn_yaw_rate_deg_s(lat, rts.HARSH_CORNER_SPEED_MPS), THRESHOLD)

    def test_ordinary_driving_is_below_the_threshold(self):
        cases = {
            "normal cornering band top at 20 mph": (1.5, 20 * MPH),
            "highway lane change, 2 m/s^2 at 65 mph": (2.0, 65 * MPH),
            "brisk lane change, 3 m/s^2 at 40 mph": (3.0, 40 * MPH),
            "90-degree junction turn, 3 m/s^2 at 15 mph": (3.0, 15 * MPH),
        }
        for name, (lat, v) in cases.items():
            with self.subTest(case=name):
                self.assertLess(rts.harsh_turn_yaw_rate_deg_s(lat, v), THRESHOLD)


class TestSimulatorFrames(unittest.TestCase):

    def test_a_forced_harsh_corner_fires_on_both_paths_fields(self):
        frames = [f for f in _frames(force=True) if f.get("speed", 0) > 0]
        self.assertTrue(frames)
        for f in frames:
            with self.subTest(speed=f.get("speed")):
                self.assertGreater(f["harsh_turn"], THRESHOLD)
                self.assertLessEqual(f["harsh_turn"], rts.HARSH_TURN_MAX_DEG_S)
                self.assertEqual(f["safetyHarshTurn"], f["harsh_turn"])     # FWE decodes harsh_turn from it
                self.assertTrue(5.0 <= f["lateralAcceleration"] <= 7.0)    # still m/s^2

    def test_healthy_driving_never_fires(self):
        frames = _frames(force=False)
        moving = [f for f in frames if f.get("speed", 0) > 0]
        self.assertTrue(any(f["harsh_turn"] > 0 for f in moving), "harness check: some cornering is generated")
        for f in frames:
            self.assertLess(f["harsh_turn"], THRESHOLD)
            self.assertLessEqual(f["lateralAcceleration"], 1.5)

    def test_harsh_turn_is_derived_from_the_frames_own_values(self):
        """Exact, not a bound (review c1 W2): a normal frame's yaw rate is its lateral acceleration over its own speed
        (mph -> m/s); a forced frame's is over the corner speed."""
        normal = [f for f in _frames(force=False) if f.get("speed", 0) > 0]
        forced = [f for f in _frames(force=True) if f.get("speed", 0) > 0]
        self.assertTrue(any(f["harsh_turn"] > 0 for f in normal))
        for f in normal:
            with self.subTest(kind="normal", speed=f["speed"]):
                self.assertAlmostEqual(
                    f["harsh_turn"], rts.harsh_turn_yaw_rate_deg_s(f["lateralAcceleration"], f["speed"] * MPH), places=6)
        for f in forced:
            with self.subTest(kind="forced", speed=f["speed"]):
                self.assertAlmostEqual(
                    f["harsh_turn"],
                    rts.harsh_turn_yaw_rate_deg_s(f["lateralAcceleration"], rts.HARSH_CORNER_SPEED_MPS), places=6)

    def test_the_old_copy_would_not_have_fired_at_the_deg_s_threshold(self):
        """Harness check: the m/s^2 value the field used to carry stays under 45, so a forced frame firing here is the
        derivation's doing, not the old number."""
        for f in _frames(force=True, n=5):
            self.assertLess(f["lateralAcceleration"], THRESHOLD)


if __name__ == "__main__":
    unittest.main()
