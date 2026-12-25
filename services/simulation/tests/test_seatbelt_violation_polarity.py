# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The MQTT simulator sends a violation-polarity seatbelt key (issue 2026-12-11-seatbelt-violation-polarity, p474 item 2).

``seatbelt`` is 1 when the belt is FASTENED on the MQTT simulator and 1 when it is UNBELTED on FWE (signal 287), so
``safety.seatbelt_unfastened`` reads ``seatbelt_violation`` (1 = unbelted) instead. The simulator derives it from the
same draw as ``seatbelt``: no new random call, so seeded frames keep every other value.

Mutant M2: the simulator emits ``seatbelt_violation: seatbelt`` (wrong polarity) -> the inverse test here fails, and so
does test_catalog_driver_behavior_rules.py's healthy-frame test (``test_both_polarities_occur`` still passes).

Run from the worktree root:
    deployment/.venv/bin/python -B -m pytest -q -p no:cacheprovider \\
        services/simulation/tests/test_seatbelt_violation_polarity.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import random
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import realtime_telemetry_simulator as rts  # noqa: E402


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_d1 = _load("_day1_helpers_seatbelt", os.path.join(_HERE, "test_live_tier_day1_findings.py"))


def _frames(safety_rate: float, trips: int = 5, per_trip: int = 50, seed: int = 20261211) -> list[dict]:
    random.seed(seed)
    sim = _d1._sim(safety_rate=safety_rate)
    out: list[dict] = []
    for _ in range(trips):
        vs = rts.VehicleState()
        vs.route = [{"lat": 47.6 + i * 1e-3, "lng": -122.33} for i in range(60)]
        vs.route_index = 1
        vs.trip_started = vs.engine_on = True
        vs.current_trip_id, vs.current_driver_id = "TRIP-1", "DRV-1"
        for _i in range(per_trip):
            with contextlib.redirect_stdout(io.StringIO()):
                out.append(sim.generate_telemetry_data(_d1._EV, vs, False))
    return out


class TestSeatbeltViolationPolarity(unittest.TestCase):

    def test_violation_is_the_inverse_of_seatbelt_on_every_frame(self):
        frames = _frames(safety_rate=1.0) + _frames(safety_rate=0.0)
        self.assertGreaterEqual(len(frames), 200)
        for f in frames:
            self.assertIn("seatbelt_violation", f)
            self.assertEqual(f["seatbelt_violation"], 1 - f["seatbelt"], f"seatbelt={f['seatbelt']}")
            self.assertEqual(f["seatbeltStatus"], f["seatbelt_violation"] == 0)

    def test_both_polarities_occur(self):
        """Guard against the property holding on belted frames only (a constant 0 would pass the test above)."""
        values = {f["seatbelt_violation"] for f in _frames(safety_rate=1.0)}
        self.assertEqual(values, {0, 1})


if __name__ == "__main__":
    unittest.main()
