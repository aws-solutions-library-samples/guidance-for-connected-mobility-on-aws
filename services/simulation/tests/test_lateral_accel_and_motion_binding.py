# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Signal 127 follows the cornering model, and every scenario motion/track path has a CAN home
(spec 2026-12-07-vss-6-1-signal-alignment, review g3d3a cycle 1 W3 and S7).

LA1  ``lateralAccel`` (frame 447 AccelerationLateral -> 127 Vehicle.Acceleration.Lateral, read by the rules as
     ``lateralG``) is the cornering model's ``lateralAcceleration`` with a turn-direction sign: healthy driving stays
     within 1.5 m/s^2, harsh cornering reaches 5-7, and both signs occur (mutant: back to ``uniform(-2, 2)`` noise ->
     caught, its magnitude no longer matches the model and healthy frames leave the 1.5 band).
LA2  Encoded on frame 447 and decoded, the value survives within the signal's 0.1 resolution, sign included.
MB1  Every ``MOTION_FQNS`` and ``TRACK_FQNS`` path resolves in ``CanBinding`` (mutant: an unresolvable path in
     either set -> caught).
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
_SERVICES = os.path.dirname(_SIM)
for _p in (_HERE, _SIM, _SERVICES):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import test_live_tier_day1_findings as _d1  # noqa: E402  (simulator harness)
from can_encoder import CANEncoder  # noqa: E402

try:
    from _shared.sim_scenarios import MOTION_FQNS, TRACK_FQNS  # type: ignore[import]  # noqa: E402
except ImportError:  # pragma: no cover
    from services._shared.sim_scenarios import MOTION_FQNS, TRACK_FQNS  # type: ignore[import,no-redef]  # noqa: E402

rts = _d1.rts

#: The cornering model's bands (realtime_telemetry_simulator, LATERAL ACCELERATION): normal 0-1.5, harsh 5-7 m/s^2.
HEALTHY_MAX = 1.5
HARSH_BAND = (5.0, 7.0)


def _frames(safety_rate: float, n_trips: int = 10, ticks: int = 20) -> list[dict]:
    random.seed(20261212)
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
    return [f for f in frames if "lateralAccel" in f and float(f.get("speed") or 0) > 0]


class TestLateralAccelFollowsCorneringModel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.healthy = _frames(0.0)
        cls.harsh = _frames(1.0)
        cls.encoder = CANEncoder()

    def test_la1_magnitude_is_the_cornering_model(self):
        self.assertGreater(len(self.healthy), 50)
        self.assertGreater(len(self.harsh), 50)
        for f in self.healthy + self.harsh:
            self.assertAlmostEqual(abs(f["lateralAccel"]), f["lateralAcceleration"], places=6, msg=f)

    def test_la1_healthy_stays_in_the_normal_band(self):
        self.assertTrue(all(abs(f["lateralAccel"]) <= HEALTHY_MAX for f in self.healthy))
        # Cornering at speed is modelled, so the healthy band is not all zero.
        self.assertTrue(any(abs(f["lateralAccel"]) > 0.5 for f in self.healthy))

    def test_la1_harsh_cornering_reaches_the_harsh_band(self):
        lo, hi = HARSH_BAND
        harsh = [f for f in self.harsh if abs(f["lateralAccel"]) >= lo]
        self.assertTrue(harsh)
        self.assertTrue(all(abs(f["lateralAccel"]) <= hi for f in harsh))

    def test_la1_both_turn_directions(self):
        values = [f["lateralAccel"] for f in self.healthy + self.harsh]
        self.assertTrue(any(v > 0.5 for v in values))
        self.assertTrue(any(v < -0.5 for v in values))

    def test_la2_frame_447_carries_the_signed_value(self):
        self.assertEqual(self.encoder.key_to_signal["lateralAccel"][1], "AccelerationLateral")
        checked = 0
        for f in (self.healthy + self.harsh)[:120]:
            frames = {m.arbitration_id: m for m in self.encoder.encode(f)}
            if 447 not in frames:
                continue
            decoded = self.encoder.decode(frames[447])
            self.assertAlmostEqual(decoded["AccelerationLateral"], f["lateralAccel"], delta=0.051, msg=f)
            checked += 1
        self.assertGreater(checked, 50)


class TestMotionAndTrackPathsResolve(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from scenarios.can_binding import CanBinding  # noqa: PLC0415

        cls.binding = CanBinding()

    def _unresolved(self, paths) -> list[str]:
        missing = []
        for fqn in sorted(paths):
            try:
                self.binding.resolve(fqn)
            except KeyError:
                missing.append(fqn)
        return missing

    def test_mb1_motion_fqns_resolve(self):
        self.assertTrue(MOTION_FQNS)
        self.assertEqual(self._unresolved(MOTION_FQNS), [])

    def test_mb1_track_fqns_resolve(self):
        self.assertTrue(TRACK_FQNS)
        self.assertEqual(self._unresolved(TRACK_FQNS), [])


if __name__ == "__main__":
    unittest.main()
