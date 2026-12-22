# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T2.3 (spec 2026-12-10-critical-events-stage-2): stage 2a feed signals and scenarios.

Thresholds, rates and field names are literals here, copied from the stage 2a rows in
deployment/scripts/seed_critical_events.py and the signal catalog, never read from the
simulator.

Signals (MQTT catalog field / CAN encoder key): hazards 139 hazard_on / hazardSignaling,
12 V 45 batteryVoltage, oil 55 oilPressure, RPM 56 engineRPM, fuel 59 fuelLevel,
transmission 64 trans_temp / transmissionTemp, motor 255 ev_motor_temp / emotorTemp,
SOC 276 ev_soc / socCurrent, battery 278 ev_battery_temp / battTempAvg,
279 ev_battery_temp_max / battTempMax.

Mutations (each caught by the named test):
  M1 EV sends oil pressure (has_engine true for EV)
     -> TestPowertrainSignals.test_ev_sends_no_oil_transmission_or_rpm
  M2 parked idle frame without batteryVoltage
     -> TestParkedIdleFrame.test_parked_frame_carries_12v_and_ignition_off
  M3 stranded scenario leaves hazards off
     -> TestStranded.test_stranded_stops_with_hazards_on_for_4_min
  M4 a scenario missing from the Lambda allowlist
     -> lambda/test_tire_flags_argv.py::test_lambda_allowlist_matches_simulator_presets
"""
from __future__ import annotations

import os
import random
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import realtime_telemetry_simulator as rts  # noqa: E402
from _sim_clock import SimClock  # noqa: E402

_LOC = {"latitude": 47.61, "longitude": -122.20}
_ICE = {"vehicleId": "VEH-2A-ICE", "vin": "MRD2AICE000000001", "make": "Meridian", "model": "Azimuth",
        "mileage": 10000, "fuelType": "gasoline", "location": _LOC}
_EV = {"vehicleId": "VEH-2A-EV", "vin": "MRD2AEV0000000001", "make": "Meridian", "model": "Volt",
       "mileage": 10000, "fuelType": "electric", "location": _LOC}
_HYB = {"vehicleId": "VEH-2A-HYB", "vin": "MRD2AHYB000000001", "make": "Meridian", "model": "Azimuth",
        "mileage": 10000, "fuelType": "hybrid", "location": _LOC}
_DRIVER = [{"driverId": "DRV-2A-1", "name": "Test Driver", "safetyScore": 90, "hireDate": "2020-01-01"}]

_TICK_S = 15
_PER_MIN = 60 // _TICK_S  # readings per minute

_STAGE2A = (
    "oil_pressure_lost", "charging_system_failed", "ev_battery_heating_fast", "motor_overheat",
    "transmission_overheat", "stranded_hazards", "stranded_hazards_depot", "running_dry_fuel",
    "running_dry_soc", "dead_12v_parked",
)


def _make_sim(**extra) -> rts.RealtimeTelemetrySimulator:
    sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    for k, v in dict(
        mode="mqtt", running=True, telemetry_interval=_TICK_S, iot_rule_name="test",
        can_encoder=None, can_writer=None, can_writers={}, charge_plan=None, _last_telemetry={},
        degradation_targets={}, force_tire_blowout=False, tire_slow_leak=False,
        tire_pressure_imbalance=False, tire_fast_leak=False, tire_gradual_leak=False,
        tire_overheat=False, force_engine_overheat=False, force_battery_critical=False,
        force_brake_failure=False, force_oil_pressure_low=False, force_hv_battery_degradation=False,
        force_safety_event=None, force_maintenance_alert=False, safety_rate=0.0,
        progressive_degradation=True, random_maintenance_rate=0.0, min_soc=None, start_soc=None,
        start_odometer=None, trip_miles=None, driver_selection_mode="consistent",
        specific_driver_id=None, drivers_loaded=True, real_drivers=_DRIVER, route_length=120,
        city_lat=47.6, city_lng=-122.3, current_city="SEATTLE", logger=None, vehicle_states={},
        critical_scenario=None, depot_lat=None, depot_lon=None,
    ).items():
        setattr(sim, k, v)
    sim.generate_route_points = lambda lat, lon, num_points=20: [
        {"lat": lat + i * 2e-3, "lng": lon} for i in range(max(2, num_points))]
    for k, v in extra.items():
        setattr(sim, k, v)
    return sim


def _drive(vehicle: dict, scenario=None, ticks: int = 80, seed: int = 7, **extra) -> list[dict]:
    """Driving readings, 15 s of car time apart; the trip starts on the first reading."""
    random.seed(seed)
    sim = _make_sim(critical_scenario=scenario, **extra)
    vs = rts.VehicleState(vehicle["vehicleId"], seed)
    sim.apply_forced_alert_params(vs)
    out = []
    with SimClock(rts, tick_s=_TICK_S) as clk:
        for _ in range(ticks):
            clk.tick()
            t = sim.generate_telemetry_data(vehicle, vs, False)
            vs.last_timestamp = t["timestamp"]
            out.append(t)
    return out


def _window_avgs(values):
    """Average of each 60 s window (4 readings), in order."""
    return [sum(values[i:i + _PER_MIN]) / _PER_MIN for i in range(0, len(values) - _PER_MIN + 1, _PER_MIN)]


class TestPowertrainSignals(unittest.TestCase):

    def test_ev_sends_no_oil_transmission_or_rpm(self):
        for f in _drive(_EV, ticks=40):
            for key in ("oilPressure", "oil_press", "trans_temp", "transmissionTemp"):
                self.assertNotIn(key, f)
            self.assertEqual(f["engineRPM"], 0)
            self.assertTrue(40.0 <= f["ev_motor_temp"] <= 80.0, f["ev_motor_temp"])
            self.assertEqual(f["ev_motor_temp"], f["emotorTemp"])
            spread = round(f["ev_battery_temp_max"] - f["ev_battery_temp"], 1)
            self.assertTrue(1.0 <= spread <= 4.0, spread)
            self.assertEqual(f["ev_battery_temp_max"], f["battTempMax"])
            self.assertEqual(f["ev_battery_temp"], f["battTempAvg"])
            self.assertEqual(f["ev_soc"], f["soc"])
            self.assertEqual(f["hazard_on"], 0)

    def test_ice_sends_no_motor_or_traction_battery(self):
        frames = _drive(_ICE, ticks=40)
        for f in frames:
            for key in ("ev_motor_temp", "ev_battery_temp", "ev_battery_temp_max", "ev_soc"):
                self.assertNotIn(key, f)
            self.assertTrue(150.0 <= f["trans_temp"] <= 200.0, f["trans_temp"])
            self.assertEqual(f["trans_temp"], f["transmissionTemp"])
            self.assertEqual(f["hazard_on"], 0)
            self.assertEqual(f["hazardSignaling"], 0)
        driving = [f for f in frames if f["ignitionOn"]]
        self.assertTrue(driving)
        for f in driving:
            self.assertTrue(25.0 <= f["oilPressure"] <= 65.0, f["oilPressure"])
            self.assertGreater(f["engineRPM"], 500)
            self.assertTrue(13.0 <= f["batteryVoltage"] <= 14.5, f["batteryVoltage"])

    def test_hybrid_sends_all(self):
        for f in _drive(_HYB, ticks=20):
            for key in ("oilPressure", "trans_temp", "ev_motor_temp", "ev_battery_temp_max", "batteryVoltage"):
                self.assertIn(key, f)

    def test_normal_drive_does_not_look_like_an_overheat(self):
        """No 60 s window rises by the rows' amounts: 64 +7.2 °F, 255 +4 °C, 279/278 +3 °C."""
        ice = _drive(_ICE, ticks=80)
        ev = _drive(_EV, ticks=80)
        for vals, rise in (([f["trans_temp"] for f in ice], 7.2),
                           ([f["ev_motor_temp"] for f in ev], 4.0),
                           ([f["ev_battery_temp_max"] for f in ev], 3.0),
                           ([f["ev_battery_temp"] for f in ev], 3.0)):
            w = _window_avgs(vals)
            self.assertTrue(all(b - a < rise for a, b in zip(w, w[1:])), w)


class TestOilPressureLost(unittest.TestCase):

    def test_sudden_loss_below_7_25_with_rpm_over_500_for_15_s(self):
        frames = _drive(_ICE, "oil_pressure_lost", ticks=20)
        low = [f for f in frames if f["oilPressure"] < 7.25 and f["engineRPM"] > 500]
        self.assertGreaterEqual(len(low), 2, "needs 2 readings 15 s apart (hold 5 s)")
        first = frames.index(low[0])
        self.assertGreaterEqual(frames[first - 1]["oilPressure"], 25.0, "drops suddenly from normal")
        self.assertTrue(all(f["oilPressure"] < 7.25 for f in frames[first:] if f["ignitionOn"]))

    def test_ev_has_no_oil_pressure_in_scenario(self):
        self.assertTrue(all("oilPressure" not in f for f in _drive(_EV, "oil_pressure_lost", ticks=12)))


class TestChargingSystemFailed(unittest.TestCase):

    def test_12v_falls_below_12_while_driving(self):
        frames = _drive(_ICE, "charging_system_failed", ticks=40)
        v = [f["batteryVoltage"] for f in frames]
        start = next(i for i, x in enumerate(v) if x <= 12.6)
        tail = v[start:start + 4 * _PER_MIN + 1]
        rate = (tail[0] - tail[-1]) / 4.0
        self.assertTrue(0.2 <= rate <= 0.4, rate)
        w = _window_avgs(v[start:])
        hit = [i for i in range(1, len(w)) if w[i] < 12.0 and w[i - 1] > w[i]]
        self.assertTrue(hit, w)
        end = frames[start + (hit[0] + 1) * _PER_MIN - 1]
        self.assertTrue(end["ignitionOn"])
        self.assertGreater(end["speed"], 5)


class TestBatteryHeatingFast(unittest.TestCase):

    def test_279_and_278_rise_3_per_min_to_55(self):
        frames = _drive(_EV, "ev_battery_heating_fast", ticks=60)
        for key in ("ev_battery_temp_max", "ev_battery_temp"):
            w = _window_avgs([f[key] for f in frames])
            hit = [i for i in range(1, len(w)) if w[i] - w[i - 1] >= 3.0 and w[i] >= 55.0]
            self.assertTrue(hit, (key, w))
        self.assertTrue(all(f["ev_battery_temp_max"] <= 75.0 for f in frames))

    def test_ice_has_no_battery_temperature(self):
        self.assertTrue(all("ev_battery_temp_max" not in f
                            for f in _drive(_ICE, "ev_battery_heating_fast", ticks=12)))


class TestMotorOverheat(unittest.TestCase):

    def test_motor_rises_4_per_min_to_110(self):
        w = _window_avgs([f["ev_motor_temp"] for f in _drive(_EV, "motor_overheat", ticks=60)])
        self.assertTrue([i for i in range(1, len(w)) if w[i] - w[i - 1] >= 4.0 and w[i] >= 110.0], w)


class TestTransmissionOverheat(unittest.TestCase):

    def test_transmission_rises_7_2_per_min_to_230(self):
        w = _window_avgs([f["trans_temp"] for f in _drive(_ICE, "transmission_overheat", ticks=60)])
        self.assertTrue([i for i in range(1, len(w)) if w[i] - w[i - 1] >= 7.2 and w[i] >= 230.0], w)


class TestStranded(unittest.TestCase):

    def _stopped_run(self, frames):
        stop = next(i for i, f in enumerate(frames) if f["speed"] == 0 and f["hazard_on"] == 1)
        return stop, frames[stop:]

    def test_stranded_stops_with_hazards_on_for_4_min(self):
        frames = _drive(_ICE, "stranded_hazards", ticks=30)
        self.assertGreater(frames[0]["speed"], 0, "drives first")
        stop, run = self._stopped_run(frames)
        self.assertGreaterEqual(len(run), 4 * _PER_MIN + 1, "4+ min stopped")
        for f in run:
            self.assertEqual(f["speed"], 0)
            self.assertEqual(f["hazard_on"], 1)
            self.assertEqual(f["hazardSignaling"], 1)
            self.assertEqual((f["lat"], f["lng"]), (run[0]["lat"], run[0]["lng"]))
        self.assertNotEqual((round(run[0]["lat"], 4), round(run[0]["lng"], 4)), (47.61, -122.20),
                            "stops on the route, not at the depot")
        self.assertTrue(all(f["hazard_on"] == 0 for f in frames[:stop]))

    def test_depot_variant_stops_at_vehicle_location(self):
        _, run = self._stopped_run(_drive(_ICE, "stranded_hazards_depot", ticks=30))
        self.assertEqual((run[0]["lat"], run[0]["lng"]), (47.61, -122.20))

    def test_depot_variant_takes_lat_lon_parameters(self):
        _, run = self._stopped_run(_drive(_EV, "stranded_hazards_depot", ticks=30,
                                          depot_lat=40.5, depot_lon=-74.25))
        self.assertEqual((run[0]["lat"], run[0]["lng"]), (40.5, -74.25))


class TestRunningDry(unittest.TestCase):

    def test_fuel_reaches_3_pct_while_moving(self):
        frames = [f for f in _drive(_ICE, "running_dry_fuel", ticks=40) if f["ignitionOn"]]
        fuel = [f["fuelLevel"] for f in frames]
        self.assertLessEqual(fuel[0], 4.0)
        self.assertTrue(all(b <= a for a, b in zip(fuel, fuel[1:])), "never refills")
        rate = (fuel[0] - fuel[4 * _PER_MIN]) / 4.0
        self.assertTrue(0.25 <= rate <= 0.45, rate)
        hit = [f for f in frames if f["fuelLevel"] <= 3.0 and f["speed"] > 5]
        self.assertTrue(hit)

    def test_soc_reaches_3_pct_while_moving(self):
        frames = [f for f in _drive(_EV, "running_dry_soc", ticks=40) if f["ignitionOn"]]
        soc = [f["ev_soc"] for f in frames]
        self.assertLessEqual(soc[0], 4.0)
        self.assertTrue(all(f["socCurrent"] == f["ev_soc"] == f["soc"] for f in frames))
        rate = (soc[0] - soc[4 * _PER_MIN]) / 4.0
        self.assertTrue(0.3 <= rate <= 0.5, rate)
        self.assertTrue([f for f in frames if f["ev_soc"] <= 3.0 and f["speed"] > 5])


class _Encoder:
    def __init__(self):
        self.calls = []

    def encode(self, telemetry):
        self.calls.append(dict(telemetry))
        return ["frame"]


class _Writer:
    channel = "vcan0"

    def send(self, frames):
        pass


def _presence(scenario=None, vehicle=_ICE):
    sim = _make_sim(critical_scenario=scenario)
    sim.can_encoder = _Encoder()
    loop = rts.PresenceLoop.__new__(rts.PresenceLoop)
    vs = rts.VehicleState(vehicle["vehicleId"], 1)
    sim.apply_forced_alert_params(vs)
    vs.route = [{"lat": 47.7, "lng": -122.4}]
    loop.vehicle_state = vs
    loop._simulator = sim
    loop._vehicle_id = vehicle["vehicleId"]
    loop._vehicle = vehicle
    return loop, sim.can_encoder


class TestParkedIdleFrame(unittest.TestCase):

    def test_parked_frame_carries_12v_and_ignition_off(self):
        loop, enc = _presence()
        for _ in range(10):
            loop.idle_emit(_Writer())
        for t in enc.calls:
            self.assertTrue(12.4 <= t["batteryVoltage"] <= 12.7, t["batteryVoltage"])
            self.assertEqual(t["ignitionOn"], 0)
            self.assertNotIn("speed", t)
            for key in ("allDoorsLocked", "chargeDoorOpen", "lat", "lng", "vehicleId"):
                self.assertIn(key, t)
            self.assertEqual((t["lat"], t["lng"]), (47.7, -122.4))
            self.assertGreater(t["fuelLevel"], 0, "shared 0x150 frame: fuel not zero-filled")

    def test_dead_12v_parked_holds_11_5_for_35_min(self):
        loop, enc = _presence("dead_12v_parked")
        n = 35 * 60 // 9 + 1  # idle_emit every 9 s for 35 min
        for _ in range(n):
            loop.idle_emit(_Writer())
        self.assertEqual(len(enc.calls), n)
        for t in enc.calls:
            self.assertTrue(11.45 <= t["batteryVoltage"] <= 11.55, t["batteryVoltage"])
            self.assertLess(t["batteryVoltage"], 11.8)
            self.assertEqual(t["ignitionOn"], 0)


class TestPresets(unittest.TestCase):

    def test_every_stage2a_scenario_is_a_preset(self):
        for name in _STAGE2A:
            with self.subTest(scenario=name):
                self.assertEqual(rts._SCENARIOS[name]["critical_scenario"], name)
        # Stage 2b's presets share the list; test_critical_event_crash_scenario.py and
        # test_critical_event_stage2b_scenarios.py cover them.
        self.assertEqual(set(rts.CRITICAL_SCENARIO_NAMES), set(_STAGE2A) | {"crash", "tire_blowout", "wheel_vibration_severe",
                                                                  "engine_stalled_moving", "tire_sensor_fault"})


if __name__ == "__main__":
    unittest.main()
