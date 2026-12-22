# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The time gap and the following distance are two signals (spec 2026-12-07-vss-6-1-signal-alignment T3.11,
research § 7.5 option a, user T2.2).

The generator's seconds (2-5 above 30 mph, 10 below, 0.5-1.5 when tailgating) go to key ``following_distance`` and
frame 321 ``FollowingTimeGap`` (1406, ``Vehicle.ADAS.ObstacleDetection.Front.Center.TimeGap``, seconds until 3D.4).
Key ``followingDistance`` and frame 321 ``FollowingDistance`` carry metres only (speed x gap, the scenario motion
model's floor 4 m and cap 100 m), and so does key ``adasFollowDist`` (frame 446 ADASFollowingDistance, 112 on FWE).
The tailgating rule reads ``following_distance`` < 2 above 30 mph.

TG1  Every driving frame's ``following_distance`` is one of the generator's second values, and its
     ``followingDistance`` is the metres for that gap at that speed (mutant: the seconds back on followingDistance ->
     caught).
TG2  Encoded, frame 321 carries the seconds in FollowingTimeGap and the metres in FollowingDistance (mutants: the
     encoder mapping following_distance to FollowingDistance, or the seconds on followingDistance -> caught).
TG3  The aligned tailgating rule fires on the forced tailgating frames; a healthy frame above 30 mph (gap >= 2) does
     not fire and the same frame at 1.9 s does; read on followingDistance it would never fire (mutant: the rule left
     on followingDistance -> caught).
TG5  Healthy driving above 30 mph never has a gap under 2 s, so forced tailgating is the only band under the rule
     (review g3d3a cycle 1 S3; mutant: the healthy floor back at 1.0 -> caught).
TG6  ``adasFollowDist`` is the same metres as ``followingDistance`` on every driving frame, and frame 446 carries it
     (review g3d3a cycle 1 S1; mutant: uniform 20-80 noise -> caught).
TG4  A parked frame drops both keys.
"""
from __future__ import annotations

import contextlib
import io
import os
import random
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM = os.path.dirname(_HERE)
_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(_SIM)), "deployment", "scripts")
for _p in (_HERE, _SIM, _SCRIPTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import test_live_tier_day1_findings as _d1  # noqa: E402  (simulator harness)
from can_encoder import CANEncoder  # noqa: E402

rts = _d1.rts
MPS_PER_MPH = 0.44704


def _frames(safety_rate: float, n_trips: int = 10, ticks: int = 20) -> list[dict]:
    random.seed(20261211)
    frames: list[dict] = []
    sim = _d1._sim(safety_rate=safety_rate)
    for _ in range(n_trips):
        vs = rts.VehicleState()
        vs.safety_rate = safety_rate
        vs.route = [{"lat": 47.6 + i * 1e-3, "lng": -122.33} for i in range(60)]
        vs.route_index = 1
        vs.trip_started = vs.engine_on = True
        vs.current_trip_id, vs.current_driver_id = "TRIP-1", "DRV-1"
        for _i in range(ticks):
            with contextlib.redirect_stdout(io.StringIO()):
                frames.append(sim.generate_telemetry_data(_d1._EV, vs, False))
    return [f for f in frames if "following_distance" in f]


def _metres(speed_mph: float, gap_s: float) -> float:
    if speed_mph <= 0:
        return 6.0
    return round(max(4.0, min(100.0, speed_mph * MPS_PER_MPH * gap_s)), 1)


def _tailgating_fires(fields: list, frame: dict) -> bool:
    """The aligned composite: first present field of conditions[0] < 2 AND speed > 30."""
    value = next((frame[f] for f in fields if f in frame), None)
    return value is not None and float(value) < 2 and float(frame.get("speed", 0)) > 30


class TestFollowingTimeGapSplit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.healthy = _frames(0.0)
        cls.tailgating = _frames(1.0)
        cls.encoder = CANEncoder()

    def test_tg1_seconds_on_following_distance_metres_on_followingDistance(self):
        self.assertGreater(len(self.healthy), 50)
        self.assertGreater(len(self.tailgating), 50)
        for f in self.healthy + self.tailgating:
            gap = f["following_distance"]
            self.assertTrue(0.5 <= gap <= 10.0, gap)
            self.assertEqual(f["followingDistance"], _metres(f["speed"], gap), f)
        # At speed the metres and the seconds differ; a frame where they were equal would hide the mutant.
        moving = [f for f in self.healthy if f["speed"] > 30]
        self.assertTrue(moving)
        self.assertTrue(all(f["followingDistance"] != f["following_distance"] for f in moving))

    def test_tg2_frame_321_carries_both_signals_apart(self):
        _, sig = self.encoder.key_to_signal["following_distance"]
        self.assertEqual(sig, "FollowingTimeGap")
        for f in (self.healthy + self.tailgating)[:80]:
            frames = {m.arbitration_id: m for m in self.encoder.encode(f)}
            decoded = self.encoder.decode(frames[321])
            self.assertAlmostEqual(decoded["FollowingTimeGap"], f["following_distance"], delta=0.006)
            self.assertAlmostEqual(decoded["FollowingDistance"], min(102.3, f["followingDistance"]), delta=0.06)

    def test_tg3_tailgating_rule_reads_the_time_gap(self):
        import align_event_catalog_signals as align  # noqa: PLC0415

        fields = align.DESIRED["safety.tailgating"]["composite"][0]["json_fields"]
        self.assertEqual(fields, ["following_distance"])
        fast_tailgating = [f for f in self.tailgating if f["speed"] > 30]
        self.assertTrue(fast_tailgating)
        self.assertTrue(all(_tailgating_fires(fields, f) for f in fast_tailgating))
        fast_healthy = [f for f in self.healthy if f["speed"] > 30]
        self.assertTrue(fast_healthy)
        for f in fast_healthy[:20]:
            self.assertGreaterEqual(f["following_distance"], 2, f)
            self.assertFalse(_tailgating_fires(fields, f), f)
            self.assertTrue(_tailgating_fires(fields, dict(f, following_distance=1.9)), f)
        # The metres never drop under 2 (floor 4 m), so a rule on followingDistance could never fire.
        self.assertFalse(any(_tailgating_fires(["followingDistance"], f) for f in fast_tailgating))

    def test_tg5_healthy_gap_floor_is_two_seconds_at_speed(self):
        fast_healthy = [f for f in self.healthy if f["speed"] > 30]
        self.assertGreater(len(fast_healthy), 30)
        self.assertTrue(all(f["following_distance"] >= 2.0 for f in fast_healthy))
        # Seeded run reaches the floor's neighbourhood, so a floor back at 1.0 would show gaps under 2.
        self.assertLess(min(f["following_distance"] for f in fast_healthy), 2.5)

    def test_tg6_adas_follow_dist_is_the_same_metres(self):
        for f in self.healthy + self.tailgating:
            self.assertEqual(f["adasFollowDist"], f["followingDistance"], f)
        _, sig = self.encoder.key_to_signal["adasFollowDist"]
        self.assertEqual(sig, "ADASFollowingDistance")
        for f in (self.healthy + self.tailgating)[:80]:
            frames = {m.arbitration_id: m for m in self.encoder.encode(f)}
            decoded = self.encoder.decode(frames[446])
            self.assertAlmostEqual(decoded["ADASFollowingDistance"], f["followingDistance"], delta=0.051)

    def test_tg4_parked_frame_drops_both(self):
        frame = rts._park_frame({"following_distance": 1.2, "followingDistance": 20.0, "speed": 0})
        self.assertNotIn("following_distance", frame)
        self.assertNotIn("followingDistance", frame)


if __name__ == "__main__":
    unittest.main()
