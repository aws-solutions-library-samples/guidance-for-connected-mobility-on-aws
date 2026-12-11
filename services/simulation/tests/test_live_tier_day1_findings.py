# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live-tier day-1 findings F1-F3 (ADP spec 2026-10-04-cms-adp-convergence-stage2, task 6.6a).

F1  A charge stop published ordinary driving frames (speed 15-65 km/h, ignition on), so
    Flink's TripProcessor opened a phantom trip for every charge stop.
F2  The command subscription creates the vehicle's VehicleState before the telemetry
    loop (CMS 9e20d97ac, 2026-08-03), so the loop's first-sight block never ran: every
    run used VehicleState's defaults (soc_base 85, safety_rate 1.0, no forced alerts)
    and ignored --start-soc, --safety-rate and the force_* parameters.
F3  The route's destination was a random point within ~5 km, so a live drive's distance
    had nothing to do with its planned miles (1.5-6.5 km against 13.7 km planned).

Each test here was seen failing on its own assertion against CMS main 52f26e1f1, or, for
the review 6.6a cycle-3 tests (W12-W14, S18), against b873a065a.
"""
from __future__ import annotations

import contextlib
import io
import json
import math
import os
import random
import sys
import time
import unittest
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import realtime_telemetry_simulator as rts  # noqa: E402

_EV = {
    "vehicleId": "VEH-TEST-DAY1",
    "vin": "MRDTEST0000000001",
    "make": "Meridian",
    "model": "Azimuth",
    "mileage": 5000,
    "fuelType": "electric",
    "location": {"latitude": 47.6062, "longitude": -122.3321},
}

#: Fields that describe motion or driving behaviour; a parked, charging vehicle reports
#: none of them.
_MOTION_FIELDS = (
    "speed", "acceleration", "deceleration", "engineRPM",
    "harsh_acc", "harsh_brk", "harsh_turn", "esc_act", "abs_act", "aeb_act", "phone_use",
    "laneDepartWarning", "laneDepartureWarning",
)


def _sim(**attrs):
    with patch("realtime_telemetry_simulator._spawn_uds_responder"):
        s = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    s.mode = "mqtt_direct"
    s.running = True
    s.vehicle_states = {}
    s.logger = MagicMock()
    s.route_length = 10
    s.city_lat, s.city_lng = 47.6062, -122.3321
    s.current_city = "SEATTLE"
    s.telemetry_interval = 15
    s.iot_rule_name = "test_rule"
    s.skip_mqtt = True
    s.force_tire_blowout = False
    s.force_engine_overheat = False
    s.force_battery_critical = False
    s.force_brake_failure = False
    s.force_oil_pressure_low = False
    s.force_hv_battery_degradation = False
    s.force_safety_event = None
    s.tire_slow_leak = False
    s.tire_pressure_imbalance = False
    s.safety_rate = 1.0
    s.progressive_degradation = False
    s.random_maintenance_rate = 0.0
    s.min_soc = 20.0
    s.start_soc = None
    s.charge_plan = None
    s.trip_miles = None
    s.driver_selection_mode = "consistent"
    s.specific_driver_id = None
    for k, v in attrs.items():
        setattr(s, k, v)
    return s


def _plan(duration_s=120):
    return {
        "afterTrip": 1, "durationS": duration_s, "rateKw": 50, "stationType": "public",
        "powerClass": "dc_fast", "planItem": "2026-10-16#VEH-TEST-DAY1#000#charge",
        "vehicleId": "VEH-TEST-DAY1", "vin": "MRDTEST0000000001", "fleetId": "demo-test",
        "latitude": 47.6062, "longitude": -122.3321, "batteryCapacityKwh": 75.0,
    }


def _state_after_completed_trip():
    """The VehicleState as the trip-completion branch leaves it, just before a charge stop."""
    vs = rts.VehicleState()
    vs.soc_base = 40.0
    vs.current_driver_id = "DRV-TEST-1"
    vs.route = [{"lat": 47.6062 + i * 1e-3, "lng": -122.3321} for i in range(10)]
    vs.route_index = 1          # completion resets to 0, then the frame advances it to 1
    vs.trip_started = False
    vs.engine_on = False
    vs.current_trip_id = None
    vs.cumulative_miles = 3.0
    vs.last_speed = 42.0        # the last moving frame's speed
    vs.last_timestamp = int(time.time() * 1000) - 30_000  # a real previous frame, 30 s ago
    return vs


def _run_charge_stop(sim, vs, duration_s=120):
    frames = []
    real = sim.generate_telemetry_data

    def _capture(vehicle, state, force_alert=False, **kw):
        f = real(vehicle, state, force_alert, **kw)
        frames.append(f)
        return f

    out = io.StringIO()
    with patch("time.sleep"), \
         patch.object(sim, "generate_telemetry_data", side_effect=_capture), \
         patch("boto3.resource") as b3, \
         contextlib.redirect_stdout(out):
        b3.return_value.Table.return_value = MagicMock()
        sim._run_charge_stop(_EV, vs, None, _plan(duration_s), interval_s=15)
    return frames, out.getvalue()


#: Every field a parked frame must report as 0/False, listed here, not read from the
#: module, so dropping one from _PARKED_ZERO_FIELDS fails (review 6.6a c1 W1).
#: fcwWarning is the first field of the P0 safety.collision_detected rule.
_EXPECTED_PARKED_ZERO = (
    "speed", "acceleration", "deceleration", "acceleration2", "deceleration2",
    "lateralAccel", "lateralAcceleration", "engineRPM", "emotorSpeed", "emotorTorque",
    "harsh_acc", "harsh_brk", "harsh_turn", "safetyHarshAcc", "safetyHarshBrk",
    "safetyHarshTurn", "safetySpeedViol", "speedLimitViolated",
    "aeb_act", "aebIsEngaged", "abs_act", "esc_act", "fcwWarning",
    "laneDepartWarning", "laneDepartureWarning", "phone_use", "driverPhone",
    "bsdLeftWarning", "bsdRightWarning", "driverDrowsinessLevel", "driverDrowsy", "transGearPos",
)
_EXPECTED_PARKED_DROPPED = ("forwardCollisionDistance", "followingDistance", "engineEvent", "tripProgress")


# ── F1: a charge stop is a parked vehicle, not a trip ──────────────────────────

class TestParkFrame(unittest.TestCase):

    def test_every_motion_field_zeroed_and_readings_dropped(self):
        frame = {k: 1 for k in _EXPECTED_PARKED_ZERO}
        frame.update(aebIsEngaged=True, driverDrowsy=True, speedLimitViolated=True)
        frame.update(forwardCollisionDistance=0.8, followingDistance=1.1, engineEvent="ENGINE_START",
                     tripProgress={"routeIndex": 3}, ignitionOn=True,
                     soc=50.0, isCharging=1, chargeRate=50, lat=47.6, lng=-122.3, tire_pressure_fl=33.0)
        out = rts._park_frame(dict(frame))
        for k in _EXPECTED_PARKED_ZERO:
            self.assertIn(out[k], (0, False), f"{k}={out[k]!r} on a parked frame")
            self.assertIsNot(out[k], True, k)
        for k in ("aebIsEngaged", "driverDrowsy", "speedLimitViolated"):
            self.assertIs(out[k], False, f"bool field {k} must stay a bool")
        for k in _EXPECTED_PARKED_DROPPED:
            self.assertNotIn(k, out)
        self.assertIs(out["ignitionOn"], False)
        for k in ("soc", "isCharging", "chargeRate", "lat", "lng", "tire_pressure_fl"):
            self.assertEqual(out[k], frame[k], f"{k} must be left as generated")


class TestChargeStopIsParked(unittest.TestCase):

    def setUp(self):
        random.seed(20261016)

    def test_charge_stop_starts_no_trip(self):
        sim = _sim()
        vs = _state_after_completed_trip()
        _, printed = _run_charge_stop(sim, vs)
        self.assertFalse(vs.trip_started, "a charge stop must not start a trip")
        self.assertIsNone(vs.current_trip_id, "a charge stop must not mint a trip id")
        self.assertNotIn("Starting trip", printed)

    def test_charge_frames_report_ignition_off_and_standstill(self):
        sim = _sim()
        frames, _ = _run_charge_stop(sim, _state_after_completed_trip())
        self.assertGreater(len(frames), 1)
        for i, f in enumerate(frames):
            self.assertIs(f["ignitionOn"], False, f"frame {i}: ignition on during a charge stop")
            self.assertEqual(f["speed"], 0, f"frame {i}: speed {f['speed']} during a charge stop")
            self.assertNotIn("engineEvent", f, f"frame {i}: engine event during a charge stop")

    def test_charge_frames_carry_no_driving_behaviour(self):
        # safety_rate 1.0 forces unsafe driving on moving frames; none may leak into parked ones.
        # The longest stop (7200 s, 480 frames) so the per-frame random flags (esc_act at
        # 0.3%, lane departure at 1% x safety_rate) would show up if not zeroed.
        sim = _sim(safety_rate=1.0)
        frames, _ = _run_charge_stop(sim, _state_after_completed_trip(), duration_s=7200)
        self.assertGreater(len(frames), 400)
        for i, f in enumerate(frames):
            for k in _MOTION_FIELDS:
                if k in f:
                    self.assertEqual(f[k], 0, f"frame {i}: {k}={f[k]} while parked")
            self.assertNotIn("tripProgress", f, f"frame {i}: tripProgress while parked")

    def test_charge_frames_parked_at_the_live_safety_rate(self):
        # The live tier plans ~0.03; random ADAS flags (blind spot 25%) appear on moving frames.
        sim = _sim(safety_rate=0.03)
        vs = _state_after_completed_trip()
        vs.safety_rate = 0.03  # the rate the factory puts on a live drive's state
        frames, _ = _run_charge_stop(sim, vs, duration_s=600)
        for i, f in enumerate(frames):
            for k in _EXPECTED_PARKED_ZERO:
                if k in f:
                    self.assertIn(f[k], (0, False), f"frame {i}: {k}={f[k]!r} while parked at 0.03")
            for k in _EXPECTED_PARKED_DROPPED:
                self.assertNotIn(k, f, f"frame {i}: {k} while parked at 0.03")
            self.assertIs(f["ignitionOn"], False)

    def test_forced_hard_braking_not_counted_while_parked(self):
        sim = _sim(force_safety_event="hard_braking", safety_rate=0.03)
        vs = _state_after_completed_trip()
        vs.force_safety_event = "hard_braking"
        vs.safety_rate = 0.03
        _run_charge_stop(sim, vs, duration_s=600)
        self.assertEqual(vs.hard_braking_count, 0)

    def test_charge_stop_leaves_route_and_odometer_alone(self):
        sim = _sim()
        vs = _state_after_completed_trip()
        frames, _ = _run_charge_stop(sim, vs)
        self.assertEqual(vs.route_index, 1)
        self.assertEqual(vs.cumulative_miles, 3.0)
        self.assertEqual({(f["lat"], f["lng"]) for f in frames},
                         {(vs.route[-1]["lat"], vs.route[-1]["lng"])},
                         "a parked vehicle stays where its trip ended")

    def test_charge_stop_does_not_brake_wear_or_accrue_trip_distance(self):
        # route_index 2 is the forced hard-braking position at safety_rate 1.0 (moving frames).
        sim = _sim(safety_rate=1.0)
        vs = _state_after_completed_trip()
        vs.route_index = 2
        before = (vs.hard_braking_count, vs.brake_wear, vs.trip_distance)
        _run_charge_stop(sim, vs, duration_s=600)
        self.assertEqual((vs.hard_braking_count, vs.brake_wear, vs.trip_distance), before)

    def test_parked_frame_from_a_moving_state_logs_no_hard_brake(self):
        # Even straight after a moving frame (42 km/h, 15 s ago), a parked frame is no speed change.
        sim = _sim()
        vs = _state_after_completed_trip()
        vs.last_timestamp = int(time.time() * 1000) - 15_000
        before = (vs.hard_braking_count, vs.brake_wear)
        with contextlib.redirect_stdout(io.StringIO()):
            sim.generate_telemetry_data(_EV, vs, False, parked=True)
        self.assertEqual((vs.hard_braking_count, vs.brake_wear), before)

    def test_charging_still_reported_and_soc_rises(self):
        sim = _sim()
        vs = _state_after_completed_trip()
        frames, _ = _run_charge_stop(sim, vs)
        self.assertTrue(all(f["isCharging"] == 1 for f in frames))
        socs = [f["battSOC"] for f in frames]
        self.assertTrue(all(b >= a for a, b in zip(socs, socs[1:])), f"SoC dipped while charging: {socs}")
        self.assertGreater(socs[-1], socs[0])
        self.assertFalse(vs.is_charging)


# ── F2: the run's settings reach the state however it was first created ────────

#: Every run setting the factory must copy onto a vehicle's first state (review 6.6a c1 W2/W3).
_RUN_SETTINGS = {
    "force_tire_blowout": True, "force_engine_overheat": True, "force_battery_critical": True,
    "force_brake_failure": True, "force_oil_pressure_low": True, "force_hv_battery_degradation": True,
    "force_safety_event": "hard_braking", "safety_rate": 0.03,
    "tire_slow_leak": True, "tire_pressure_imbalance": True,
}


class TestRunSettingsReachFirstState(unittest.TestCase):
    """simulate_vehicle_telemetry with no pre-wired state: the command-subscription setdefault
    creates it, which is exactly the live path."""

    def setUp(self):
        random.seed(20261016)

    def _run(self, sim):
        sim.mode = "can"
        sim.route_length = 2
        firsts = []
        real = sim.generate_telemetry_data

        def _capture(vehicle, state, force_alert=False, **kw):
            if not firsts:
                firsts.append({k: getattr(state, k) for k in ("soc_base",) + tuple(_RUN_SETTINGS)})
            return real(vehicle, state, force_alert, **kw)

        with patch("time.sleep"), \
             patch.object(sim, "publish_can"), \
             patch.object(sim, "_load_real_drivers", return_value=[{"driverId": "DRV-TEST-1"}]), \
             patch.object(sim, "generate_telemetry_data", side_effect=_capture), \
             patch("boto3.resource") as b3, \
             contextlib.redirect_stdout(io.StringIO()):
            b3.return_value.Table.return_value = MagicMock()
            sim.simulate_vehicle_telemetry(dict(_EV), trips_count=1)
        return firsts[0]

    def test_start_soc_applies(self):
        first = self._run(_sim(start_soc=40.33))
        self.assertAlmostEqual(first["soc_base"], 40.33, places=2)

    def test_safety_rate_applies(self):
        first = self._run(_sim(safety_rate=0.03))
        self.assertEqual(first["safety_rate"], 0.03)

    def test_every_forced_setting_applies(self):
        first = self._run(_sim(**_RUN_SETTINGS))
        for k, v in _RUN_SETTINGS.items():
            self.assertEqual(first[k], v, f"{k} did not reach the run's first state")

    def test_init_settings_reach_the_first_state(self):
        # The CLI builds alert_params (scenario presets included) and passes them to __init__.
        with patch("realtime_telemetry_simulator.boto3.Session") as sess, \
             patch("realtime_telemetry_simulator._spawn_uds_responder"), \
             patch.object(rts.logging, "basicConfig"), patch.object(rts.logging, "FileHandler"), \
             contextlib.redirect_stdout(io.StringIO()):
            sess.return_value.client.return_value.get_caller_identity.return_value = {"Account": "123456789012"}
            sim = rts.RealtimeTelemetrySimulator(profile_name="default", region="us-west-2", **_RUN_SETTINGS)
            vs = sim._new_vehicle_state()
        for k, v in _RUN_SETTINGS.items():
            self.assertEqual(getattr(vs, k), v, f"{k} lost between __init__ and the first state")

    def test_factory_applies_run_settings(self):
        sim = _sim(start_soc=55.0, safety_rate=0.05)
        vs = sim._new_vehicle_state()
        self.assertEqual((vs.soc_base, vs.safety_rate), (55.0, 0.05))

    def test_presence_loop_creates_a_configured_state(self):
        sim = _sim(start_soc=61.0, safety_rate=0.04)
        loop = rts.PresenceLoop(sim, "VEH-TEST-DAY1", MagicMock(disconnected=False))
        self.assertEqual((loop.vehicle_state.soc_base, loop.vehicle_state.safety_rate), (61.0, 0.04))


class _MainStopped(Exception):
    pass


class TestScenarioPresetsReachFirstState(unittest.TestCase):
    """Every --scenario preset, from main()'s CLI through __init__ to the first VehicleState
    (review 6.6a c3 W14)."""

    _NOT_ALERTS = ("profile_name", "region", "certificates_table_name", "mode", "iot_rule_name")

    def _main_kwargs(self, scenario):
        captured = {}

        def _ctor(**kw):
            captured.update(kw)
            raise _MainStopped()

        argv = ["realtime_telemetry_simulator.py", "--scenario", scenario]
        with patch.object(sys, "argv", argv), patch.dict(os.environ, {"DEPLOYMENT_STAGE": "test"}), \
             patch("event_catalog_driver.EventCatalogDriver") as ecd, \
             patch.object(rts, "RealtimeTelemetrySimulator", side_effect=_ctor), \
             contextlib.redirect_stdout(io.StringIO()):
            ecd.return_value.get_safe_ranges.return_value = {}
            with self.assertRaises(_MainStopped):
                rts.main()
        return captured

    def test_every_preset_reaches_the_simulator(self):
        self.assertGreaterEqual(len(rts._SCENARIOS), 13)
        for name, preset in rts._SCENARIOS.items():
            with self.subTest(scenario=name):
                kw = self._main_kwargs(name)
                for k, v in preset.items():
                    if k != "desc":
                        self.assertEqual(kw.get(k), v, f"--scenario {name} lost {k}")

    def test_every_preset_reaches_the_first_state(self):
        for name, preset in rts._SCENARIOS.items():
            with self.subTest(scenario=name):
                alerts = {k: v for k, v in self._main_kwargs(name).items() if k not in self._NOT_ALERTS}
                with patch("realtime_telemetry_simulator.boto3.Session") as sess, \
                     patch("realtime_telemetry_simulator._spawn_uds_responder"), \
                     patch.object(rts.logging, "basicConfig"), patch.object(rts.logging, "FileHandler"), \
                     contextlib.redirect_stdout(io.StringIO()):
                    sess.return_value.client.return_value.get_caller_identity.return_value = {"Account": "123456789012"}
                    vs = rts.RealtimeTelemetrySimulator(profile_name="default", region="us-west-2",
                                                        **alerts)._new_vehicle_state()
                for k, v in preset.items():
                    if k != "desc":
                        self.assertEqual(getattr(vs, k), v, f"--scenario {name}: {k} did not reach the state")


# ── F3: a drive's distance follows its planned miles ───────────────────────────

_R_KM = 6371.0088


def _hav_km(lat1, lng1, lat2, lng2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _R_KM * math.asin(math.sqrt(a))


def _dest(lat, lng, bearing_deg, km):
    d, b = km / _R_KM, math.radians(bearing_deg)
    p1, l1 = math.radians(lat), math.radians(lng)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return math.degrees(p2), math.degrees(l2)


def _km(points):
    return sum(_hav_km(a["lat"], a["lng"], b["lat"], b["lng"]) for a, b in zip(points, points[1:]))


def _tp_km(points, interval_s=15.0):
    """What TripProcessor accrues for a drive over points, one fix per interval_s.

    Written from TripProcessor.java, independently of the simulator's _accrued_km:
    - the trip loop never publishes route[n-2], and the last frame (route[n-1]) turns the
      ignition off: completeTrip records it as the end position but keeps totalDistance, so
      only route[0..n-3] accrue (live 2026-10-16: 58 trip points from a 60-point route);
    - updateTripRoute skips a fix under route_min_distance_meters (10 m) from the last kept
      fix, re-anchors without accruing on a hop over MAX_PLAUSIBLE_SEGMENT_KMH (250), and
      stores totalDistance as String.format("%.2f", existing + hop_km) after every frame;
    - haversineMeters uses R = 6,371,000 m.
    """
    from decimal import Decimal, ROUND_HALF_UP

    def hav_m(a, b):
        p1, p2 = math.radians(a[0]), math.radians(b[0])
        dl = math.radians(b[1] - a[1])
        h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        return 6_371_000.0 * 2 * math.atan2(math.sqrt(h), math.sqrt(1 - h))

    fixes = [(float(p["lat"]), float(p["lng"])) for p in points]
    fixes = fixes[:-2] if len(fixes) >= 3 else fixes
    total, prev = Decimal("0.00"), None
    for f in fixes:
        if prev is not None and f != prev:
            m = hav_m(prev, f)
            if m < 10.0:
                continue
            if (m / 1000.0) / (interval_s / 3600.0) <= 250.0:
                total = (Decimal(float(total) + m / 1000.0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if f != prev:
            prev = f
    return float(total)


def _straight_linestring(lat, lng, km, step_km=0.05, bearing=45.0):
    pts, d = [], 0.0
    while d <= km + 1e-9:
        p = _dest(lat, lng, bearing, d)
        pts.append([p[1], p[0]])  # Amazon Location: [lon, lat]
        d += step_km
    return {"Legs": [{"Geometry": {"LineString": pts}}]}


class TestRouteFollowsTripMiles(unittest.TestCase):

    def setUp(self):
        random.seed(20261016)

    def _route(self, sim, responses, num_points=60):
        client = MagicMock()
        client.calculate_route.side_effect = responses
        sess = MagicMock()
        sess.client.return_value = client
        sim.profile_name = "default"
        sim.region = "us-west-2"
        out = io.StringIO()
        with patch("boto3.Session", return_value=sess), contextlib.redirect_stdout(out):
            pts = sim.generate_route_points(47.6062, -122.3321, num_points=num_points)
        self.stdout = out.getvalue()
        return pts, client

    def test_route_length_matches_planned_miles(self):
        sim = _sim(trip_miles=8.5)
        target = 8.5 * 1.609344
        pts, client = self._route(sim, [_straight_linestring(47.6062, -122.3321, 40.0)])
        self.assertEqual(len(pts), 60)
        self.assertAlmostEqual(_km(pts), target, delta=0.02 * target)
        self.assertEqual(client.calculate_route.call_count, 1, "a long-enough route must not be retried")

    def test_destination_requested_at_planned_distance(self):
        sim = _sim(trip_miles=12.5)
        _, client = self._route(sim, [_straight_linestring(47.6062, -122.3321, 40.0)])
        kw = client.calculate_route.call_args.kwargs
        dlon, dlat = kw["DestinationPosition"]
        d = _hav_km(47.6062, -122.3321, dlat, dlon)
        self.assertAlmostEqual(d, 12.5 * 1.609344, delta=0.01 * 12.5 * 1.609344)

    def _bearing(self, dlat, dlon):
        p1, p2 = math.radians(47.6062), math.radians(dlat)
        dl = math.radians(dlon + 122.3321)
        y = math.sin(dl) * math.cos(p2)
        x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
        return math.degrees(math.atan2(y, x)) % 360.0

    def test_short_route_retried_on_the_opposite_bearing(self):
        sim = _sim(trip_miles=8.5)
        target = 8.5 * 1.609344
        pts, client = self._route(sim, [_straight_linestring(47.6062, -122.3321, 0.9 * target),
                                        _straight_linestring(47.6062, -122.3321, 40.0)])
        self.assertEqual(client.calculate_route.call_count, 2, "a route at 0.9x the plan must be retried")
        b1, b2 = (self._bearing(c.kwargs["DestinationPosition"][1], c.kwargs["DestinationPosition"][0])
                  for c in client.calculate_route.call_args_list)
        self.assertAlmostEqual((b2 - b1) % 360.0, 180.0, delta=1.0)
        self.assertAlmostEqual(_km(pts), target, delta=0.02 * target)
        # The longer (second) route is driven one way: it ends ~target km from the start,
        # not back toward it as an out-and-back of the short first route would.
        self.assertAlmostEqual(_hav_km(47.6062, -122.3321, pts[-1]["lat"], pts[-1]["lng"]), target,
                               delta=0.02 * target)

    def test_route_within_tolerance_not_retried(self):
        sim = _sim(trip_miles=8.5)
        target = 8.5 * 1.609344
        pts, client = self._route(sim, [_straight_linestring(47.6062, -122.3321, 0.97 * target)])
        self.assertEqual(client.calculate_route.call_count, 1, "a route at 0.97x the plan is within tolerance")
        self.assertGreaterEqual(_km(pts), 0.95 * target)

    def test_both_routes_short_driven_out_and_back(self):
        sim = _sim(trip_miles=8.5)
        target = 8.5 * 1.609344
        pts, client = self._route(sim, [_straight_linestring(47.6062, -122.3321, 5.0),
                                        _straight_linestring(47.6062, -122.3321, 9.0)])
        self.assertEqual(client.calculate_route.call_count, 2)
        self.assertAlmostEqual(_km(pts), target, delta=0.05 * target)

    def test_failed_first_call_still_retried(self):
        sim = _sim(trip_miles=8.5)
        target = 8.5 * 1.609344
        pts, client = self._route(sim, [Exception("throttled"), _straight_linestring(47.6062, -122.3321, 40.0)])
        self.assertEqual(client.calculate_route.call_count, 2)
        self.assertAlmostEqual(_km(pts), target, delta=0.02 * target)

    def test_fallback_route_scaled_to_planned_miles(self):
        # 5 miles: the old fallback (0.002 deg steps) happens to come out near 10 miles.
        sim = _sim(trip_miles=5.0)
        pts, _ = self._route(sim, Exception("no route"))
        self.assertAlmostEqual(_km(pts), 5.0 * 1.609344, delta=0.03 * 5.0 * 1.609344)

    def _max_segment_kmh(self, pts):
        return max(_hav_km(a["lat"], a["lng"], b["lat"], b["lng"]) for a, b in zip(pts, pts[1:])) / (15 / 3600.0)

    def _zigzag(self, km, leg_km=0.8, step_km=0.05):
        # A road turning 90 degrees every leg_km (a city grid).
        pts, lat, lng, d, b = [], 47.6062, -122.3321, 0.0, 45.0
        pts.append([lng, lat])
        while d < km:
            for _ in range(int(leg_km / step_km)):
                lat, lng = _dest(lat, lng, b, step_km)
                pts.append([lng, lat])
                d += step_km
            b = (b + 90.0) % 360.0 if int(d / leg_km) % 2 else (b - 90.0) % 360.0
        return {"Legs": [{"Geometry": {"LineString": pts}}]}

    def _off_road_m(self, pts, linestring):
        road = [(c[1], c[0]) for c in linestring["Legs"][0]["Geometry"]["LineString"]]
        return max(min(_hav_km(p["lat"], p["lng"], r[0], r[1]) for r in road) for p in pts) * 1000.0

    def test_winding_road_within_tolerance(self):
        # Measured as TripProcessor accrues it, not over every route point (review 6.6a c3 W12).
        for miles in (8.5, 25.0, 50.0):
            with self.subTest(miles=miles):
                sim = _sim(trip_miles=miles)
                target = sim._planned_route_plan(60)[0]  # 50 mi is capped
                road = self._zigzag(3 * target, leg_km=0.3)  # a turn every 0.3 km: resampling cuts corners
                pts, _ = self._route(sim, [road])
                self.assertGreaterEqual(_tp_km(pts), 0.95 * target)
                self.assertLessEqual(_tp_km(pts), 1.05 * target)
                self.assertLessEqual(self._max_segment_kmh(pts), 100.0 * 1.001)
                self.assertLessEqual((len(pts) - 1) * 15, 29 * 60)
                self.assertLessEqual(self._off_road_m(pts, road), 250.0, "the road route must be kept")

    def test_grid_road_stays_under_the_speed_ceiling(self):
        # Cutting further along a city grid must add points, not speed (review 6.6a c3 W12 R1).
        sim = _sim(trip_miles=25.0)
        target = 25.0 * 1.609344
        road = self._zigzag(3 * target)
        pts, _ = self._route(sim, [road])
        self.assertLessEqual(self._max_segment_kmh(pts), 100.0 * 1.001)
        self.assertGreaterEqual(_tp_km(pts), 0.95 * target)
        self.assertLessEqual(_tp_km(pts), 1.05 * target)
        self.assertLessEqual(self._off_road_m(pts, road), 250.0, "the road route must be kept")

    def _winding_then_straight(self, target):
        pre = self._zigzag(0.7 * target, leg_km=0.2)["Legs"][0]["Geometry"]["LineString"]
        lng, lat = pre[-1]
        suf = _straight_linestring(lat, lng, 3 * target, bearing=90.0)["Legs"][0]["Geometry"]["LineString"]
        return {"Legs": [{"Geometry": {"LineString": pre + suf[1:]}}]}

    def test_winding_then_straight_road_neither_overshoots_nor_jumps(self):
        # A correction sized for the winding part overshoots on the straight part; the search must come
        # back inside the tolerance without a hop TripProcessor drops (review 6.6a c3 W12 R2).
        sim = _sim(trip_miles=25.0)
        target = 25.0 * 1.609344
        road = self._winding_then_straight(target)
        pts, _ = self._route(sim, [road])
        self.assertLessEqual(self._max_segment_kmh(pts), 100.0 * 1.001)
        last_hop_kmh = _hav_km(pts[-3]["lat"], pts[-3]["lng"], pts[-1]["lat"], pts[-1]["lng"]) / (15 / 3600.0)
        self.assertLessEqual(last_hop_kmh, 250.0, "the two-segment last hop reads as a GPS jump")
        self.assertGreaterEqual(_tp_km(pts), 0.95 * target)
        self.assertLessEqual(_tp_km(pts), 1.05 * target)
        self.assertLessEqual(self._off_road_m(pts, road), 250.0, "the road route must be kept")

    def test_short_road_after_correction_uses_the_straight_line(self):
        # 1.0 km of road for a 25 mi plan: every turnaround cuts a corner, so no cut reaches 95% and the
        # planned distance wins over the road (review 6.6a c3 W13 M1).
        sim = _sim(trip_miles=25.0)
        target = 25.0 * 1.609344
        road = _straight_linestring(47.6062, -122.3321, 1.0, step_km=0.01)
        pts, _ = self._route(sim, [road, road])
        self.assertGreaterEqual(_tp_km(pts), 0.95 * target)
        self.assertLessEqual(_tp_km(pts), 1.05 * target)
        self.assertAlmostEqual(_hav_km(47.6062, -122.3321, pts[-1]["lat"], pts[-1]["lng"]), target,
                               delta=0.02 * target)

    def test_capped_plan_is_logged(self):
        # The ⚠️ line is the only record that a drive was routed short of its plan (review 6.6a c3 S18).
        sim = _sim(trip_miles=50.0)
        cap = 0.9 * (29 * 60 // 15) * (100.0 * 15 / 3600.0)
        pts, _ = self._route(sim, [_straight_linestring(47.6062, -122.3321, 200.0, step_km=0.2)])
        self.assertIn(f"⚠️ Planned trip {50.0 * 1.609344:.2f} km exceeds {cap:.2f} km", self.stdout)
        self.assertGreaterEqual(_tp_km(pts), 0.95 * cap)
        self.assertLessEqual(_tp_km(pts), 1.05 * cap)

    def _route_with_measure(self, miles, knots):
        """Route a long straight road with the published distance replaced by a curve: for a cut of w x
        target, TripProcessor is taken to accrue g(w) x target, g piecewise linear through knots (slope
        1 after the last; chords are never longer than the road). Tests the cut search on its own."""
        sim = _sim(trip_miles=miles)
        target = miles * 1.609344

        def g(w):
            for (w0, g0), (w1, g1) in zip(knots, knots[1:]):
                if w <= w1:
                    return g0 + (g1 - g0) * (w - w0) / (w1 - w0)
            return knots[-1][1] + (w - knots[-1][0])

        with patch.object(rts, "_accrued_km", side_effect=lambda route, dt: target * g(_km(route) / target)):
            pts, _ = self._route(sim, [_straight_linestring(47.6062, -122.3321, 200.0, step_km=0.2)])
        return target * g(_km(pts) / target), target, pts

    def test_search_rejects_an_overshoot(self):
        # 0.4 x target of road with almost no published progress, then straight: the first correction
        # reaches 122% of the plan, which must be searched back down, not accepted (review 6.6a c3 W12).
        got, target, pts = self._route_with_measure(8.5, [(0.0, 0.0), (0.1, 0.0), (0.4, 0.03)])
        self.assertGreaterEqual(got, 0.95 * target)
        self.assertLessEqual(got, 1.05 * target, "an overshooting cut was accepted")
        self.assertNotIn("using the straight-line route", self.stdout)

    def test_search_lands_inside_the_margin(self):
        # A curve whose first correction reaches 104.7% of plan: inside the 5% tolerance but outside the
        # 0.5% margin, so the search must go on and land within 95.5-104.5% (_ACCRUAL_MARGIN).
        got, target, pts = self._route_with_measure(8.5, [(0.0, 0.0), (0.195, 0.0)])
        self.assertGreaterEqual(got, 0.955 * target)
        self.assertLessEqual(got, 1.045 * target, "a cut outside the margin was accepted")
        self.assertNotIn("using the straight-line route", self.stdout)

    def test_search_brackets_its_corrections(self):
        # Curves on which the secant step alone bounces in and out of the bracket for all ten rounds; the
        # search must bisect inside [longest short cut, shortest long cut] and keep the road.
        for name, knots in (
            ("after an overshoot", [(0.0, 0.0), (0.8, 0.4), (1.3, 0.55), (2.1, 0.63), (2.6, 0.63), (2.8, 0.65)]),
            ("after an undershoot", [(0.0, 0.0), (0.3, 0.3), (0.5, 0.4), (1.3, 0.64), (2.1, 0.64), (2.4, 0.94)]),
        ):
            with self.subTest(name):
                got, target, pts = self._route_with_measure(8.5, knots)
                self.assertGreaterEqual(got, 0.95 * target, "the search gave up on the road")
                self.assertLessEqual(got, 1.05 * target)
                self.assertLessEqual(self._max_segment_kmh(pts), 100.0 * 1.001)

    def test_accrued_distance_stops_at_the_last_ignition_on_frame(self):
        # route[n-2] is never published and route[n-1] (ignition off) completes the trip without
        # accruing its hop; a hop over 250 km/h accrues nothing (TripProcessor; seen live 2026-10-16).
        a, b, c, d, e, f = (_dest(47.6062, -122.3321, 90.0, km) for km in (0.0, 0.3, 10.3, 10.6, 10.9, 11.2))
        route = [{"lat": p[0], "lng": p[1]} for p in (a, b, c, d, e, f)]
        # Accrued: a->b 0.3, b->c 10.0 (2,400 km/h: dropped), c->d 0.3; not d->f (ignition off).
        self.assertAlmostEqual(rts._accrued_km(route, 15.0), 0.6, delta=0.005)
        self.assertAlmostEqual(_tp_km(route), 0.6, delta=0.005)

    def test_accrued_distance_uses_tripprocessors_radius(self):
        # haversineMeters uses R = 6,371,000 m. A hop of 0.3050002 km at the mean radius (6371.0088 km) is
        # 0.3049998 km at TripProcessor's, which it stores as 0.30, not 0.31.
        lng = math.degrees(0.3050002 / 6371.0088)
        route = [{"lat": 0.0, "lng": 0.0}, {"lat": 0.0, "lng": lng}, {"lat": 1.0, "lng": 1.0}, {"lat": 2.0, "lng": 2.0}]
        self.assertEqual(_tp_km(route), 0.30)
        self.assertEqual(rts._accrued_km(route, 15.0), 0.30)

    def test_accrued_distance_skips_jitter_fixes(self):
        # TripProcessor neither appends nor accrues a fix under 10 m from the last kept fix; the next hop is
        # measured from the kept one. Eleven fixes 6 m apart keep every second: 5 hops of 12 m, each stored
        # as '%.2f' km (0.01, 0.02, ... 0.05). Counting every 6 m hop would store 0.10.
        fixes = [_dest(47.6062, -122.3321, 90.0, 0.006 * i) for i in range(11)]
        route = [{"lat": p[0], "lng": p[1]} for p in fixes] + [{"lat": 47.7, "lng": -122.3}] * 2
        self.assertEqual(_tp_km(route), 0.05)
        self.assertEqual(rts._accrued_km(route, 15.0), 0.05)

    def test_accrual_model_reproduces_live_trips(self):
        # The first three live drives after the 2026-10-16 deploy: their stored route points and
        # totalDistance (review 6.6a accrual W1/W2). The unrounded polylines are 0.02-0.07 km longer.
        path = os.path.join(_HERE, "fixtures", "live_tier_trips_2026-10-16.json")
        with open(path) as fh:
            trips = json.load(fh)["trips"]
        self.assertEqual(len(trips), 3)
        for t in trips:
            with self.subTest(trip=t["tripId"]):
                pts = [{"lat": float(a), "lng": float(b)} for a, b in t["route"]]
                stored = float(t["totalDistance"])
                # The stored route is route[0..n-3]; route[n-2] and the ignition-off route[n-1] follow it.
                driven = pts + [pts[-1], {"lat": pts[-1]["lat"] + 0.004, "lng": pts[-1]["lng"]}]
                self.assertEqual(_tp_km(driven), stored)
                self.assertEqual(rts._accrued_km(driven, 15.0), stored)
                self.assertGreater(_km(pts) - stored, 0.01)

    def _arterial(self, km, seed, step_km=0.05):
        # Straight 0.4-2 km legs joined by 20-90 degree turns either way (review 6.6a accrual W1's sweep).
        rng = random.Random(seed)
        lat, lng, b, d = 47.6062, -122.3321, rng.uniform(0.0, 360.0), 0.0
        pts = [[lng, lat]]
        while d < km:
            for _ in range(int(rng.uniform(0.4, 2.0) / step_km)):
                lat, lng = _dest(lat, lng, b, step_km)
                pts.append([lng, lat])
                d += step_km
            b = (b + rng.choice((-1, 1)) * rng.uniform(20.0, 90.0)) % 360.0
        return {"Legs": [{"Geometry": {"LineString": pts}}]}

    def test_duty_cycle_drives_accrue_to_plan_on_arterial_roads(self):
        # As TripProcessor accrues it (rounding included), every duty-cycle distance lands at 95-105% of
        # plan on roads of straight legs and turns; before the W1 fix 26 of 60 such 8.5 mi drives did not.
        # The search aims _ACCRUAL_MARGIN (0.5%) inside the band, so a small model error stays in it.
        for miles in (8.5, 10.0, 12.5, 25.0):
            target = miles * 1.609344
            for seed in range(10):
                with self.subTest(miles=miles, seed=seed):
                    sim = _sim(trip_miles=miles)
                    road = self._arterial(3 * target, seed)
                    pts, _ = self._route(sim, [road])
                    self.assertGreaterEqual(_tp_km(pts), 0.955 * target)
                    self.assertLessEqual(_tp_km(pts), 1.045 * target)
                    self.assertLessEqual(self._max_segment_kmh(pts), 100.0 * 1.001)
                    self.assertLessEqual(self._off_road_m(pts, road), 250.0, "the road route must be kept")

    def test_short_road_needs_several_out_and_back_legs(self):
        sim = _sim(trip_miles=8.5)
        target = 8.5 * 1.609344
        road = _straight_linestring(47.6062, -122.3321, 3.0)
        pts, _ = self._route(sim, [road, road])
        self.assertGreaterEqual(_km(pts), 0.95 * target)
        self.assertLessEqual(self._off_road_m(pts, road), 60.0, "driven out and back on the road")

    def test_out_and_back_stays_on_the_road(self):
        # L-shaped road; driving back must retrace it, never jump from the end to the start.
        sim = _sim(trip_miles=8.5)
        first = _straight_linestring(47.6062, -122.3321, 2.0, bearing=0.0)["Legs"][0]["Geometry"]["LineString"]
        end_lat, end_lng = first[-1][1], first[-1][0]
        second = _straight_linestring(end_lat, end_lng, 2.0, bearing=90.0)["Legs"][0]["Geometry"]["LineString"]
        road = {"Legs": [{"Geometry": {"LineString": first + second[1:]}}]}
        pts, _ = self._route(sim, [road, road])
        # Points are evenly spaced along the road, so no hop is longer than a straight-stretch hop (corner
        # and turnaround chords are shorter); a jump from the end back to the start would be ~11x that.
        hops = sorted(_hav_km(a["lat"], a["lng"], b["lat"], b["lng"]) for a, b in zip(pts, pts[1:]))
        self.assertLessEqual(hops[-1], 1.01 * hops[len(hops) // 2], "a hop longer than the road spacing")
        self.assertLessEqual(self._off_road_m(pts, road), 60.0, "every point on the L-shaped road")

    def test_tiny_road_uses_the_straight_line(self):
        # 50 out-and-back legs of a 0.1 km road cannot reach 13.7 km: the planned distance wins.
        sim = _sim(trip_miles=8.5)
        target = 8.5 * 1.609344
        road = _straight_linestring(47.6062, -122.3321, 0.1, step_km=0.01)
        pts, _ = self._route(sim, [road, road])
        self.assertAlmostEqual(_km(pts), target, delta=0.02 * target)

    def test_route_at_point_nine_reaches_the_plan(self):
        sim = _sim(trip_miles=8.5)
        target = 8.5 * 1.609344
        short = _straight_linestring(47.6062, -122.3321, 0.9 * target)
        pts, _ = self._route(sim, [short, short])
        self.assertGreaterEqual(_km(pts), 0.95 * target)

    def test_fallback_uses_the_extra_points(self):
        sim = _sim(trip_miles=25.0)
        pts, _ = self._route(sim, Exception("no route"))
        self.assertGreater(len(pts), 60)
        self.assertLessEqual(self._max_segment_kmh(pts), 100.0 * 1.001)

    def test_trip_stays_under_thirty_minutes(self):
        # TripProcessor treats an ACTIVE trip older than 30 min as stale (review 6.6a c2 W7); a CLI
        # --route-length above 117 points must not lengthen a planned trip past it either, on the road
        # route or the straight-line fallback.
        for num_points in (60, 200):
            for responses in ([_straight_linestring(47.6062, -122.3321, 200.0, step_km=0.2)], Exception("no route")):
                with self.subTest(num_points=num_points, road=not isinstance(responses, Exception)):
                    sim = _sim(trip_miles=50.0)
                    pts, _ = self._route(sim, responses, num_points=num_points)
                    self.assertLessEqual((len(pts) - 1) * 15, 29 * 60)
                    self.assertLessEqual(self._max_segment_kmh(pts), 100.0 * 1.001)

    def test_long_trip_gets_more_points_not_less_distance(self):
        # 50 mi (a one-trip rental booking) in 60 points would be ~330 km/h, which TripProcessor drops as
        # GPS jumps; the route gets more points (a longer trip) instead (review 6.6a c1 W4).
        sim = _sim(trip_miles=25.0)
        target = 25.0 * 1.609344
        pts, _ = self._route(sim, [_straight_linestring(47.6062, -122.3321, 200.0, step_km=0.2)])
        self.assertGreater(len(pts), 60)
        self.assertAlmostEqual(_km(pts), target, delta=0.02 * target)
        self.assertLessEqual(self._max_segment_kmh(pts), 100.0 * 1.001)

    def test_every_duty_cycle_trip_routes_to_plan(self):
        for miles in (8.5, 12.5, 10.0, 25.0):  # deployment/config/duty_cycle.yaml rows (50 mi: test_trip_stays_under_thirty_minutes)
            with self.subTest(miles=miles):
                sim = _sim(trip_miles=miles)
                target = miles * 1.609344
                pts, _ = self._route(sim, [_straight_linestring(47.6062, -122.3321, 200.0, step_km=0.2)])
                self.assertGreaterEqual(_tp_km(pts), 0.95 * target)
                self.assertLessEqual(_tp_km(pts), 1.05 * target)
                self.assertLessEqual(self._max_segment_kmh(pts), 100.0 * 1.001)

    def test_two_segment_hop_stays_under_the_jump_limit(self):
        # The trip loop never publishes route[n-2], so the published route[n-3] -> route[n-1] hop spans
        # two segments. That frame turns the ignition off and TripProcessor neither checks nor accrues it;
        # the ceiling keeps it under MAX_PLAUSIBLE_SEGMENT_KMH (250) anyway.
        self.assertLessEqual(2 * rts._MAX_ROUTE_KMH, 250.0)

    def test_unusable_trip_miles_ignored(self):
        for v in (float("nan"), float("inf"), float("-inf"), 0, -1, "abc", True):
            with self.subTest(trip_miles=v):
                sim = _sim(trip_miles=v)
                self.assertIsNone(sim._planned_route_plan(60))
                _, client = self._route(sim, [_straight_linestring(47.6062, -122.3321, 5.0)])
                dlon, dlat = client.calculate_route.call_args.kwargs["DestinationPosition"]
                self.assertLessEqual(abs(dlat - 47.6062), 0.045)

    def test_without_trip_miles_route_is_unchanged(self):
        sim = _sim(trip_miles=None)
        _, client = self._route(sim, [_straight_linestring(47.6062, -122.3321, 5.0)])
        self.assertEqual(client.calculate_route.call_count, 1)
        dlon, dlat = client.calculate_route.call_args.kwargs["DestinationPosition"]
        self.assertLessEqual(abs(dlat - 47.6062), 0.045)
        self.assertLessEqual(abs(dlon + 122.3321), 0.045)

    def test_cli_trip_miles_reaches_the_simulator(self):
        import argparse
        sim = _sim()
        ns = argparse.Namespace(min_soc=20.0, start_soc=40.0, trip_miles=8.5, exit_after_trips=True,
                                charge_plan=None)
        rts._apply_live_tier_args(sim, ns)
        self.assertEqual((sim.trip_miles, sim.start_soc, sim.min_soc), (8.5, 40.0, 20.0))


if __name__ == "__main__":
    unittest.main()
