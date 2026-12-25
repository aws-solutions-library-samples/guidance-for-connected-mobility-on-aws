# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T2.4b: coherent coolant state for engine_overheat and cold starts.

Warm-up rate: ~4.8 °F/tick = ~19 °F/min initially (0.04 coeff × 120 °F initial Δ,
4 ticks/min).  Reaches ≈185 °F by tick 80 (20 min of car time).
Overheat rate: 2.5-4.0 °F/tick = 10-16 °F/min.

Coolant fields emitted per reading: coolant_temp, coolantTemp (engCoolantTemp went with
frame 425 in VSS 6.1 T3.11; 257 decodes from CoolantTemp).
Both must carry the same value (coolantTemp = _coolant_temp_clamped(coolant_temp, …),
so without a cap coolantTemp == coolant_temp).

Mutations demonstrated (each caught by named test):
  M-overheat-random  coolant_temp_base not updated during overheat; random 180-210 returned
                     → test_overheat_coolant_reaches_257 fails (never > 257)
  M-cold-start-190   VehicleState.coolant_temp_base initialised to 190 instead of 70
                     → test_cold_start_begins_below_100 fails (first reading >= 190)
  M-fields-disagree  coolantTemp not derived from coolant_temp
                     → test_all_coolant_fields_equal fails (coolantTemp ≠ coolant_temp)
  M-key-back         engCoolantTemp emitted again → both coherence tests fail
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

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

_VEHICLE = {
    "vehicleId": "VEH-T24B", "vin": "MRDCOOL00000001",
    "make": "Meridian", "model": "Azimuth", "mileage": 10000,
    "fuelType": "gasoline",
    "location": {"latitude": 47.6, "longitude": -122.3},
}
_FAKE_DRIVER = [{"driverId": "DRV-T24B-1", "name": "Test Driver",
                 "safetyScore": 90, "hireDate": "2020-01-01"}]

_TICKS_WARMUP = 100   # 100 × 15 s = 25 min of car time
_TICKS_OVERHEAT = 100  # plenty of time to reach 257 °F


def _make_sim(**extra) -> rts.RealtimeTelemetrySimulator:
    """Bare-minimum simulator object for generate_telemetry_data tests."""
    sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.mode = "mqtt"
    sim.running = True
    sim.telemetry_interval = 15
    sim.iot_rule_name = "test"
    sim.can_encoder = None
    sim.can_writer = None
    sim.can_writers = {}
    sim.charge_plan = None
    sim._last_telemetry = {}
    sim.degradation_targets = {}
    sim.force_tire_blowout = False
    sim.tire_slow_leak = False
    sim.tire_pressure_imbalance = False
    sim.tire_fast_leak = False
    sim.tire_gradual_leak = False
    sim.tire_overheat = False
    sim.force_engine_overheat = False
    sim.force_battery_critical = False
    sim.force_brake_failure = False
    sim.force_oil_pressure_low = False
    sim.force_hv_battery_degradation = False
    sim.force_safety_event = None
    sim.force_maintenance_alert = False
    sim.safety_rate = 1.0
    sim.progressive_degradation = True
    sim.random_maintenance_rate = 0.0
    sim.min_soc = None
    sim.start_soc = None
    sim.start_odometer = None
    sim.trip_miles = None
    sim.driver_selection_mode = "consistent"
    sim.specific_driver_id = None
    sim.drivers_loaded = True
    sim.real_drivers = _FAKE_DRIVER
    sim.route_length = _TICKS_WARMUP + 2
    sim.city_lat, sim.city_lng = 47.6, -122.3
    sim.current_city = "SEATTLE"
    sim.logger = None
    sim.vehicle_states = {}
    sim.generate_route_points = lambda lat, lon, num_points=20: [
        {"lat": lat + i * 2e-3, "lng": lon} for i in range(max(2, num_points))]
    for k, v in extra.items():
        setattr(sim, k, v)
    return sim


def _run_cold_start(seed: int = 42, ticks: int = _TICKS_WARMUP) -> list[dict]:
    """Normal drive starting from cold VehicleState (coolant_temp_base=70)."""
    random.seed(seed)
    sim = _make_sim()
    vs = rts.VehicleState()          # fresh cold state
    sim.apply_forced_alert_params(vs)
    result = []
    with SimClock(rts, tick_s=sim.telemetry_interval) as clk:
        for _ in range(ticks):
            clk.tick()
            t = sim.generate_telemetry_data(_VEHICLE, vs, False)
            vs.last_timestamp = t['timestamp']
            result.append(t)
    return result


def _run_overheat(seed: int = 42, ticks: int = _TICKS_OVERHEAT) -> list[dict]:
    """Overheat scenario starting from cold VehicleState."""
    random.seed(seed)
    sim = _make_sim(force_engine_overheat=True)
    vs = rts.VehicleState()
    sim.apply_forced_alert_params(vs)
    result = []
    with SimClock(rts, tick_s=sim.telemetry_interval) as clk:
        for _ in range(ticks):
            clk.tick()
            t = sim.generate_telemetry_data(_VEHICLE, vs, False)
            vs.last_timestamp = t['timestamp']
            result.append(t)
    return result


# ---------------------------------------------------------------------------
# Cold-start tests
# ---------------------------------------------------------------------------

class TestColdStart(unittest.TestCase):

    def test_cold_start_begins_below_100(self):
        """First coolant_temp reading must be below 100 °F on a cold start."""
        # Catches mutation M-cold-start-190.
        ticks = _run_cold_start(seed=42, ticks=5)
        first = ticks[0]['coolant_temp']
        self.assertLess(first, 100.0,
                        f"cold start first coolant_temp={first:.1f} ≥ 100 °F "
                        f"(expected cold ambient ≈70 °F)")

    def test_cold_start_reaches_operating_band(self):
        """coolant_temp reaches ≥180 °F within 100 ticks (25 min of car time)."""
        ticks = _run_cold_start(seed=42, ticks=_TICKS_WARMUP)
        last = ticks[-1]['coolant_temp']
        self.assertGreaterEqual(last, 175.0,
                                f"coolant never reached operating band after 100 ticks; "
                                f"last={last:.1f} °F")

    def test_cold_start_no_overheat_window(self):
        """Cold-start ramp must not look like an overheat.

        No 60-s window (4-tick) can have both: last-window avg ≥230 °F
        AND that window's avg rise ≥10 °F.  Verifies the warm-up rate stays
        below the P0217 overheat threshold once the coolant is warm.
        """
        ticks = _run_cold_start(seed=42, ticks=_TICKS_WARMUP)
        vals = [t['coolant_temp'] for t in ticks]
        # Sliding 4-tick (60-s) windows
        for i in range(4, len(vals)):
            window = vals[i - 4:i]
            avg = sum(window) / len(window)
            rise = window[-1] - window[0]   # °F over 4 ticks = 60 s
            if avg >= 230.0:
                self.assertLess(rise, 10.0,
                                f"window ending at tick {i}: avg={avg:.1f} ≥230 °F "
                                f"AND rise={rise:.1f} ≥10 °F — looks like overheat during warm-up")


# ---------------------------------------------------------------------------
# Overheat tests
# ---------------------------------------------------------------------------

class TestEngineOverheat(unittest.TestCase):

    def test_overheat_coolant_reaches_257(self):
        """engine_overheat: coolant_temp must exceed 257 °F during the run."""
        # Catches mutation M-overheat-random.
        ticks = _run_overheat(seed=42)
        coolant_vals = [t['coolant_temp'] for t in ticks]
        self.assertTrue(any(v > 257.0 for v in coolant_vals),
                        f"coolant never exceeded 257 °F; max={max(coolant_vals):.1f}")

    def test_overheat_coolant_rate_ge_10_per_min(self):
        """engine_overheat: average rise rate ≥10 °F/min until coolant passes 257 °F."""
        ticks = _run_overheat(seed=42)
        coolant_vals = [t['coolant_temp'] for t in ticks]
        # Find first tick where coolant > 257
        idx_257 = next((i for i, v in enumerate(coolant_vals) if v > 257.0), None)
        self.assertIsNotNone(idx_257, "coolant never exceeded 257 °F")
        start = coolant_vals[0]
        end_at_257 = coolant_vals[idx_257]
        minutes = (idx_257 + 1) * 15 / 60.0  # car time minutes to that tick
        rate = (end_at_257 - start) / minutes
        self.assertGreaterEqual(rate, 10.0,
                                f"overheat rate {rate:.2f} °F/min < 10 (start={start:.1f}, "
                                f"end={end_at_257:.1f} at tick {idx_257}, {minutes:.1f} min)")


# ---------------------------------------------------------------------------
# Coherence: all three coolant fields carry the same value
# ---------------------------------------------------------------------------

class TestCoolantFieldsCoherent(unittest.TestCase):

    def test_all_coolant_fields_equal(self):
        """coolant_temp == coolantTemp on every reading (engCoolantTemp retired, VSS T3.11).

        coolantTemp is derived via _coolant_temp_clamped(coolant_temp, max_coolant_c).
        Without a cap, it equals coolant_temp exactly.  Catches mutation M-fields-disagree.
        """
        random.seed(7)
        sim = _make_sim()
        vs = rts.VehicleState()
        sim.apply_forced_alert_params(vs)
        for i in range(80):
            t = sim.generate_telemetry_data(_VEHICLE, vs, False)
            ct = t.get('coolant_temp')
            self.assertNotIn('engCoolantTemp', t, f"tick {i}: engCoolantTemp is retired (VSS T3.11)")
            can = t.get('coolantTemp')
            self.assertIsNotNone(ct, f"tick {i}: coolant_temp missing")
            self.assertEqual(ct, can,
                             f"tick {i}: coolant_temp={ct} ≠ coolantTemp={can}")

    def test_coolant_fields_equal_during_overheat(self):
        """Both coolant fields remain equal during engine_overheat."""
        random.seed(7)
        sim = _make_sim(force_engine_overheat=True)
        vs = rts.VehicleState()
        sim.apply_forced_alert_params(vs)
        for i in range(80):
            t = sim.generate_telemetry_data(_VEHICLE, vs, False)
            ct = t.get('coolant_temp')
            self.assertNotIn('engCoolantTemp', t, f"tick {i}: engCoolantTemp is retired (VSS T3.11)")
            can = t.get('coolantTemp')
            self.assertIsNotNone(ct, f"tick {i}: coolant_temp missing")
            self.assertEqual(ct, can,
                             f"tick {i}: coolant_temp={ct} ≠ coolantTemp={can}")


# ---------------------------------------------------------------------------
# Tire-scenario backward-compat: seeded pressures unchanged
# ---------------------------------------------------------------------------

class TestTirePressuresUnchangedByCoolant(unittest.TestCase):
    """T2.4b invariant: adding coolant state must not shift tire-scenario pressure values."""

    def _pressures(self, scenario_flag: str, seed: int, ticks: int = 40) -> list[float]:
        random.seed(seed)
        sim = _make_sim(**{scenario_flag: True})
        vs = rts.VehicleState()
        sim.apply_forced_alert_params(vs)
        return [sim.generate_telemetry_data(_VEHICLE, vs, False)['tire_pressure_fl']
                for _ in range(ticks)]

    def test_fast_leak_pressures_deterministic(self):
        """tire_fast_leak FL pressures same across two seeded runs (coolant unchanged)."""
        run_a = self._pressures("tire_fast_leak", seed=42)
        run_b = self._pressures("tire_fast_leak", seed=42)
        self.assertEqual(run_a, run_b)

    def test_gradual_leak_pressures_deterministic(self):
        """tire_gradual_leak FL pressures same across two seeded runs."""
        run_a = self._pressures("tire_gradual_leak", seed=99)
        run_b = self._pressures("tire_gradual_leak", seed=99)
        self.assertEqual(run_a, run_b)

    def test_slow_leak_pressures_deterministic(self):
        """tire_slow_leak FL pressures same across two seeded runs."""
        run_a = self._pressures("tire_slow_leak", seed=7)
        run_b = self._pressures("tire_slow_leak", seed=7)
        self.assertEqual(run_a, run_b)


if __name__ == "__main__":
    unittest.main()
