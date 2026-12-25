# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T4.4 (spec 2026-12-12-geofencing): geofencing simulator scenarios.

Each scenario's reading sequence is checked against the fence by an independent haversine (below),
never the simulator's. Thresholds are literals from spec D3/D4/D7 and the live-verification plan:
hysteresis 2 readings, speed hold 10 s with >= 2 readings, speed clear 30 s, vehicle_moved hold 60 s
with speed > 5 mph or > 200 m from the parked anchor, towed 8-15 mph every 15 s, missed arrival 2 km.

Mutations (each caught by the named test):
  G1 fence_route without the jump reading -> TestFenceRoute.test_gps_jump_is_one_isolated_inside_reading
  G2 fence_dwell parks for dwell_min - 1   -> TestFenceDwell.test_stays_inside_past_the_minutes
  G3 fence_speeding fast phase 1 reading    -> TestFenceSpeeding.test_over_the_limit_inside_for_the_hold
  G4 towed with the ignition on             -> TestTowed.test_moves_with_ignition_off_at_8_to_15_mph
  G5 missed_arrival parked at the centre    -> TestMissedArrival.test_never_inside_and_2_km_out
  G6 missed_arrival without its 2 ignition-on readings
                                            -> TestParkedAnchor.test_no_ignition_off_reading_far_from_the_last_ignition_on_one
  G7 the hold keeps the last step's speed   -> TestGenerator.test_the_hold_after_a_moving_plan_is_stopped
  G8 interval_s not passed to the plan      -> TestGenerator.test_the_plan_is_built_for_the_loops_interval
"""
from __future__ import annotations

import math
import os
import random
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
for _p in (_SIM_DIR, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import realtime_telemetry_simulator as rts  # noqa: E402
from _sim_clock import SimClock  # noqa: E402

_FENCE = {"lat": 47.61, "lng": -122.20, "radius_m": 500.0}
_SMALL = {"lat": 40.75, "lng": -73.99, "radius_m": 100.0}
_GEOFENCE = ("fence_route", "fence_dwell", "fence_speeding", "towed", "missed_arrival")


def _dist_m(lat1, lng1, lat2, lng2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6_371_000.0 * math.asin(min(1.0, math.sqrt(a)))


def _from_centre(r, fence=_FENCE) -> float:
    return _dist_m(fence["lat"], fence["lng"], r["lat"], r["lng"])


def _inside(r, fence=_FENCE) -> bool:
    return _from_centre(r, fence) <= fence["radius_m"]


def _runs(flags) -> list:
    """[(value, start, length)] of consecutive equal values."""
    out = []
    for i, v in enumerate(flags):
        if out and out[-1][0] == v:
            out[-1][2] += 1
        else:
            out.append([v, i, 1])
    return [tuple(x) for x in out]


class _Common(unittest.TestCase):

    def assert_spaced(self, plan, seconds):
        self.assertEqual([p["dt_s"] for p in plan], [i * seconds for i in range(len(plan))])

    def assert_clear_of_line(self, plan, fence=_FENCE, margin_m=5.0):
        for r in plan:
            self.assertGreater(abs(_from_centre(r, fence) - fence["radius_m"]), margin_m, r)


class TestFenceRoute(_Common):

    def test_drives_in_and_out_once(self):
        for fence in (_FENCE, _SMALL):
            with self.subTest(radius=fence["radius_m"]):
                plan = rts.geofence_scenario_plan("fence_route", fence)
                runs = _runs([_inside(r, fence) for r in plan])
                self.assertEqual([v for v, _, _ in runs], [False, True, False], runs)
                self.assertGreaterEqual(runs[0][2], 5)
                self.assertGreaterEqual(runs[1][2], 5, "enough inside readings for 2-reading hysteresis")
                self.assertGreaterEqual(runs[2][2], 5)
                self.assert_spaced(plan, 15)
                self.assert_clear_of_line(plan, fence)
                for r in plan:
                    self.assertTrue(r["ignitionOn"])
                    self.assertTrue(3.0 <= r["speed"] <= 25.0, r["speed"])

    def test_positions_follow_the_speed(self):
        plan = rts.geofence_scenario_plan("fence_route", _FENCE)
        for a, b in zip(plan, plan[1:]):
            moved = _dist_m(a["lat"], a["lng"], b["lat"], b["lng"])
            self.assertAlmostEqual(moved, a["speed"] * 0.44704 * 15, delta=2.0)

    def test_gps_jump_is_one_isolated_inside_reading(self):
        plain = rts.geofence_scenario_plan("fence_route", _FENCE)
        jump = rts.geofence_scenario_plan("fence_route", _FENCE, gps_jump=True)
        sides = [_inside(r) for r in jump]
        self.assertEqual(sides[:3], [False, True, False])
        self.assertLess(_from_centre(jump[1]), 1.0, "jumps to the centre")
        self.assertEqual(jump[:1] + jump[2:], plain[:1] + plain[2:], "only the one reading changes")
        runs = _runs(sides)
        self.assertEqual([v for v, _, _ in runs], [False, True, False, True, False])


class TestFenceDwell(_Common):

    def test_stays_inside_past_the_minutes(self):
        for minutes in (5, 10):
            with self.subTest(minutes=minutes):
                plan = rts.geofence_scenario_plan("fence_dwell", _FENCE, dwell_min=minutes)
                runs = _runs([_inside(r) for r in plan])
                self.assertEqual([v for v, _, _ in runs], [False, True, False], runs)
                _, start, n = runs[1]
                span_s = plan[start + n - 1]["dt_s"] - plan[start]["dt_s"]
                self.assertGreaterEqual(span_s, minutes * 60 + 60, span_s)
                stopped = [r for r in plan[start:start + n] if r["speed"] == 0]
                self.assertGreaterEqual((len(stopped) - 1) * 15, minutes * 60)
                self.assertTrue(all(r["ignitionOn"] for r in plan))
                self.assert_spaced(plan, 15)
                self.assert_clear_of_line(plan)


class TestFenceSpeeding(_Common):

    def test_over_the_limit_inside_for_the_hold(self):
        for limit in (15.0, 40.0):
            with self.subTest(limit=limit):
                plan = rts.geofence_scenario_plan("fence_speeding", _FENCE, speed_limit_mph=limit)
                over = [r["speed"] > limit for r in plan]
                runs = [x for x in _runs(over) if x[0]]
                self.assertEqual(len(runs), 1, "one over-the-limit stretch")
                _, start, n = runs[0]
                self.assertGreaterEqual(n, 2)
                self.assertGreaterEqual(plan[start + n - 1]["dt_s"] - plan[start]["dt_s"], 10)
                self.assertTrue(all(_inside(r) for r in plan[start:start + n]), "speeding only inside")
                for r in plan[start - 2:start]:
                    self.assertTrue(_inside(r), "inside (2 readings) before it speeds")
                after = plan[start + n:]
                calm = 0
                for r in after:
                    if not _inside(r):
                        break
                    self.assertLessEqual(r["speed"], limit)
                    calm += 1
                self.assertGreaterEqual((calm - 1) * 15, 30, "30 s at or below the limit, inside")
                self.assertFalse(_inside(plan[0]))
                self.assertFalse(_inside(plan[-1]))
                self.assert_spaced(plan, 15)
                self.assert_clear_of_line(plan)


class TestTowed(_Common):

    def test_moves_with_ignition_off_at_8_to_15_mph(self):
        plan = rts.geofence_scenario_plan("towed", _FENCE, seed=3)
        self.assert_spaced(plan, 15)
        self.assertTrue(plan[0]["ignitionOn"] and plan[0]["speed"] == 0, "parked with ignition on first")
        anchor = [r for r in plan if r["ignitionOn"]][-1]
        moving = [i for i, r in enumerate(plan) if r["speed"] > 0]
        self.assertTrue(moving)
        self.assertEqual(moving, list(range(moving[0], moving[-1] + 1)), "one continuous tow")
        self.assertGreaterEqual((len(moving) - 1) * 15, 60, "past the 60 s hold")
        for i in moving:
            r = plan[i]
            self.assertFalse(r["ignitionOn"])
            self.assertTrue(8.0 <= r["speed"] <= 15.0, r["speed"])
            prev = plan[i - 1]
            moved = _dist_m(prev["lat"], prev["lng"], r["lat"], r["lng"])
            self.assertAlmostEqual(moved, r["speed"] * 0.44704 * 15, delta=2.0)
        far = _dist_m(anchor["lat"], anchor["lng"], plan[moving[-1]]["lat"], plan[moving[-1]]["lng"])
        self.assertGreater(far, 200.0)
        self.assertEqual(plan[-1]["speed"], 0)

    def test_always_15_s_even_with_another_interval(self):
        self.assert_spaced(rts.geofence_scenario_plan("towed", _FENCE, interval_s=30), 15)


class TestMissedArrival(_Common):

    def test_never_inside_and_2_km_out(self):
        plan = rts.geofence_scenario_plan("missed_arrival", _FENCE, deadline_min=30)
        self.assertFalse(any(_inside(r) for r in plan))
        for r in plan:
            self.assertAlmostEqual(_from_centre(r) - 500.0, 2000.0, delta=5.0)
            self.assertEqual(r["speed"], 0)
        self.assertAlmostEqual(_from_centre(plan[-1]) - 500.0, 2000.0, delta=5.0, msg="ends 2 km out")
        self.assertFalse(plan[-1]["ignitionOn"])
        self.assertGreaterEqual(plan[-1]["dt_s"], 30 * 60 + 60, "reports past the deadline")
        self.assert_spaced(plan, 15)


class TestParkedAnchor(unittest.TestCase):
    """W2 (review g4 sim): VehicleMovedEvaluator anchors at the last ignition-on location and opens
    on an ignition-off reading > 200 m from it. No plan may move the car that far with the
    ignition off unless the ignition was on first at a nearby spot (towed's tow is the one
    intended exception: only its parking reading is checked)."""

    def test_no_ignition_off_reading_far_from_the_last_ignition_on_one(self):
        for name in _GEOFENCE:
            for fence in (_FENCE, _SMALL):
                with self.subTest(scenario=name, radius=fence["radius_m"]):
                    plan = rts.geofence_scenario_plan(name, fence, seed=3)
                    self.assertTrue(plan[0]["ignitionOn"], "the ignition is on first, setting the anchor")
                    # towed: the tow is meant to leave the anchor, so only its first ignition-off
                    # reading (where it parks) is checked.
                    readings = plan[:plan.index(next(r for r in plan if not r["ignitionOn"])) + 1] \
                        if name == "towed" else plan
                    anchor = None
                    for r in readings:
                        if r["ignitionOn"]:
                            anchor = r
                        else:
                            self.assertLessEqual(
                                _dist_m(anchor["lat"], anchor["lng"], r["lat"], r["lng"]), 200.0, r)


class TestPlanInputs(unittest.TestCase):

    def test_unknown_name_and_bad_radius_refused(self):
        with self.assertRaises(ValueError):
            rts.geofence_scenario_plan("fence_teleport", _FENCE)
        with self.assertRaises(ValueError):
            rts.geofence_scenario_plan("fence_route", dict(_FENCE, radius_m=0))


class TestPresets(unittest.TestCase):

    def test_each_is_a_preset_outside_the_stage2a_allowlist(self):
        for name in _GEOFENCE:
            with self.subTest(scenario=name):
                self.assertEqual(rts._SCENARIOS[name]["critical_scenario"], name)
                self.assertNotIn(name, rts.CRITICAL_SCENARIO_NAMES)
        self.assertEqual(set(rts.GEOFENCE_SCENARIO_NAMES), set(_GEOFENCE))


# --- through the generator -------------------------------------------------------------------

_ICE = {"vehicleId": "VEH-GF-ICE", "vin": "MRDGFICE000000001", "make": "Meridian", "model": "Azimuth",
        "mileage": 10000, "fuelType": "gasoline", "location": {"latitude": 47.61, "longitude": -122.20}}


def _drive(scenario, ticks, **extra):
    from test_critical_event_stage2a_scenarios import _make_sim
    random.seed(11)
    sim = _make_sim(critical_scenario=scenario, **extra)
    vs = rts.VehicleState(_ICE["vehicleId"], 11)
    sim.apply_forced_alert_params(vs)
    out = []
    with SimClock(rts, tick_s=15) as clk:
        for _ in range(ticks):
            clk.tick()
            t = sim.generate_telemetry_data(_ICE, vs, False)
            vs.last_timestamp = t["timestamp"]
            out.append(t)
    return out, vs


class TestGenerator(unittest.TestCase):

    def test_readings_follow_the_plan_round_the_given_fence(self):
        frames, vs = _drive("fence_route", 30, fence_lat=40.75, fence_lon=-73.99, fence_radius_m=100.0)
        plan = vs.gf_plan
        self.assertEqual(len(frames), 30)
        for f, p in zip(frames, plan):
            self.assertEqual((f["lat"], f["lng"], f["geoLat"], f["geoLng"]), (p["lat"], p["lng"], p["lat"], p["lng"]))
            self.assertEqual((f["speed"], f["ignitionOn"]), (p["speed"], p["ignitionOn"]))
        runs = _runs([_inside(f, _SMALL) for f in frames[:len(plan)]])
        self.assertEqual([v for v, _, _ in runs][:3], [False, True, False])
        ts = [f["timestamp"] for f in frames]
        self.assertTrue(all(b - a == 15_000 for a, b in zip(ts, ts[1:])))

    def test_towed_frames_have_ignition_off_and_engine_stopped(self):
        frames, vs = _drive("towed", 25)
        moving = [f for f in frames if f["speed"] > 0]
        self.assertGreaterEqual(len(moving), 5)
        for f in moving:
            self.assertFalse(f["ignitionOn"])
            self.assertEqual(f["engineRPM"], 0)
            self.assertTrue(8.0 <= f["speed"] <= 15.0)
        self.assertLess(_dist_m(47.61, -122.20, frames[0]["lat"], frames[0]["lng"]), 1.0,
                        "starts at the depot when no fence centre is given")

    def test_after_the_plan_the_car_holds_the_last_step(self):
        frames, vs = _drive("towed", len(rts.geofence_scenario_plan("towed", _FENCE)) + 3)
        last = vs.gf_plan[-1]
        for f in frames[-3:]:
            self.assertEqual((f["lat"], f["lng"]), (last["lat"], last["lng"]))
            self.assertEqual(f["speed"], 0)
            self.assertFalse(f["ignitionOn"], "towed ends parked")

    def test_the_hold_after_a_moving_plan_is_stopped(self):
        # S2 (review g4): fence_route's last step moves at ~25 mph; the hold must not.
        n = len(rts.geofence_scenario_plan("fence_route", _FENCE))
        frames, vs = _drive("fence_route", n + 3)
        self.assertGreater(vs.gf_plan[-1]["speed"], 0)
        for f in frames[-3:]:
            self.assertEqual((f["lat"], f["lng"]), (vs.gf_plan[-1]["lat"], vs.gf_plan[-1]["lng"]))
            self.assertEqual(f["speed"], 0)

    def test_the_plan_is_built_for_the_loops_interval(self):
        # S3 (review g4): the plan's spacing follows telemetry_interval, not a fixed 15 s.
        _, vs = _drive("fence_dwell", 2, telemetry_interval=30)
        dts = [p["dt_s"] for p in vs.gf_plan]
        self.assertEqual(dts, [i * 30 for i in range(len(dts))])


if __name__ == "__main__":
    unittest.main()
