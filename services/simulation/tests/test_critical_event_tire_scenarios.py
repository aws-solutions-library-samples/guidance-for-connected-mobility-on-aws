# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T2.4a: Per-wheel tire-temperature smooth state and three tire scenarios.

Rates are measured in PSI/min or °F/min of *car time* from record timestamps
(W7). To eliminate the N/(N-1) interval artefact, all rate measurements use
ticks[1]..ticks[-1]: the first tick uses the telemetry_interval fallback for
_tick_min; from tick 1 onwards every interval is exactly telemetry_interval s.
Two intervals (15 s and 5 s) must yield the same per-minute rate (W7 invariant).

Mutations demonstrated (each caught by named test):
  M-fast-rate  tire_fast_leak rate set to 1 PSI/min (uniform(0.25,0.25))
               -> test_fast_leak_rate_psi_per_min fails (rate < 2)
  M-temp-max   tire_temp_max = tpmsFlTemp (not max of four)
               -> test_tire_temp_max_is_max_of_four fails
  M-temp-rand  tire_temp returned to random.randint(90,130) each reading
               -> test_temps_smooth_across_readings fails (adjacent diff > 2)
  M-rng-global coolant_temp_base updated via global random instead of _coolant_rng
               -> test_two_cars_in_one_run_differ fails (identical series)
  M-no-scale   tire_fast_leak step is uniform(3,4)/4 regardless of _tick_min
               -> test_fast_leak_rate_tick_independent fails (rate out of [2,4])
  M-bias-fl    normal-drive FL noise biased uniform(-0.3,0.1)
               -> test_slow_leak_matches_base_seed99 fails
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
# Helpers
# ---------------------------------------------------------------------------

_VEHICLE = {
    "vehicleId": "VEH-T24A", "vin": "MRDTIRE00000001",
    "make": "Meridian", "model": "Azimuth", "mileage": 10000,
    "fuelType": "gasoline",
    "location": {"latitude": 47.6, "longitude": -122.3},
}

_TICKS = 80   # 80 × 15 s = 20 min of car time
_FAKE_DRIVER = [{"driverId": "DRV-T24A-1", "name": "Test Driver",
                 "safetyScore": 90, "hireDate": "2020-01-01"}]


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
    # scenario flags (all off by default)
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
    sim.route_length = _TICKS + 2
    sim.city_lat, sim.city_lng = 47.6, -122.3
    sim.current_city = "SEATTLE"
    sim.logger = None
    sim.vehicle_states = {}
    sim.generate_route_points = lambda lat, lon, num_points=20: [
        {"lat": lat + i * 2e-3, "lng": lon} for i in range(max(2, num_points))]
    for k, v in extra.items():
        setattr(sim, k, v)
    return sim


def _run_scenario(scenario_flag: str, seed: int = 42, ticks: int = _TICKS,
                  vehicle_id: str = "", run_seed: int = 0,
                  tick_s: int | None = None) -> list[dict]:
    """Run generate_telemetry_data for `ticks` readings with the given scenario flag True.

    Sets vs.last_timestamp after each reading so timestamps are exactly tick_s (or
    telemetry_interval) seconds apart — required for timestamp-based rate measurement (W7).
    """
    random.seed(seed)
    sim = _make_sim(**{scenario_flag: True})
    if tick_s is not None:
        sim.telemetry_interval = tick_s
    vs = rts.VehicleState(vehicle_id, run_seed)
    sim.apply_forced_alert_params(vs)
    result = []
    with SimClock(rts, tick_s=tick_s or sim.telemetry_interval) as clk:
        for _ in range(ticks):
            clk.tick()
            t = sim.generate_telemetry_data(_VEHICLE, vs, False)
            vs.last_timestamp = t['timestamp']
            result.append(t)
    return result


def _run_normal(seed: int = 42, ticks: int = _TICKS,
                vehicle_id: str = "", run_seed: int = 0,
                tick_s: int | None = None) -> list[dict]:
    """Run generate_telemetry_data with no scenario (normal drive).

    Sets vs.last_timestamp after each reading so timestamps are exactly tick_s (or
    telemetry_interval) seconds apart — required for timestamp-based rate measurement (W7).
    """
    random.seed(seed)
    sim = _make_sim()
    if tick_s is not None:
        sim.telemetry_interval = tick_s
    vs = rts.VehicleState(vehicle_id, run_seed)
    sim.apply_forced_alert_params(vs)
    result = []
    with SimClock(rts, tick_s=tick_s or sim.telemetry_interval) as clk:
        for _ in range(ticks):
            clk.tick()
            t = sim.generate_telemetry_data(_VEHICLE, vs, False)
            vs.last_timestamp = t['timestamp']
            result.append(t)
    return result


# ---------------------------------------------------------------------------
# Smooth temperature state
# ---------------------------------------------------------------------------

class TestTireTempSmooth(unittest.TestCase):

    def test_temps_in_90_130_on_normal_drive(self):
        """All four per-wheel temperatures stay in 90-130 °F on a normal drive."""
        ticks = _run_normal(seed=7)
        for i, t in enumerate(ticks):
            for key in ('tpmsFlTemp', 'tpmsFrTemp', 'tpmsRlTemp', 'tpmsRrTemp'):
                v = t[key]
                self.assertGreaterEqual(v, 90, f"tick {i} {key}={v} below 90")
                self.assertLessEqual(v, 130, f"tick {i} {key}={v} above 130")

    def test_tire_temp_max_is_max_of_four(self):
        """tire_temp_max == tireTempMaxExp == max(tpms*Temp) on every reading."""
        ticks = _run_normal(seed=7)
        for i, t in enumerate(ticks):
            four_max = max(t['tpmsFlTemp'], t['tpmsFrTemp'],
                           t['tpmsRlTemp'], t['tpmsRrTemp'])
            self.assertEqual(t['tire_temp_max'], four_max,
                             f"tick {i}: tire_temp_max={t['tire_temp_max']} != max={four_max}")
            self.assertEqual(t['tireTempMaxExp'], four_max,
                             f"tick {i}: tireTempMaxExp={t['tireTempMaxExp']} != max={four_max}")

    def test_temps_smooth_across_readings(self):
        """Adjacent FL temp readings differ by at most 5 °F (mean-reverting, not random)."""
        ticks = _run_normal(seed=7)
        fl_temps = [t['tpmsFlTemp'] for t in ticks]
        big_jumps = [(i, abs(fl_temps[i] - fl_temps[i - 1]))
                     for i in range(1, len(fl_temps))
                     if abs(fl_temps[i] - fl_temps[i - 1]) > 5]
        self.assertEqual(big_jumps, [],
                         "FL temp jumped > 5 °F between adjacent readings (not smooth): "
                         + str(big_jumps[:5]))


# ---------------------------------------------------------------------------
# Scenario rates
# ---------------------------------------------------------------------------

class TestTireFastLeak(unittest.TestCase):

    def test_fast_leak_rate_psi_per_min(self):
        """tire_fast_leak: FL pressure drops 2-4 PSI/min measured from record timestamps (W7).

        Uses ticks[1..20] to avoid the N/(N-1) interval artefact on tick 0.
        Catches mutation M-fast-rate (rate set to 1 PSI/min -> rate < 2).
        """
        ticks = _run_scenario("tire_fast_leak", seed=42, ticks=21)
        p_start = ticks[1]['tire_pressure_fl']
        p_end = ticks[-1]['tire_pressure_fl']
        duration_min = (ticks[-1]['timestamp'] - ticks[1]['timestamp']) / 60_000.0
        rate = (p_start - p_end) / duration_min
        self.assertGreaterEqual(rate, 2.0, f"fast leak rate {rate:.2f} PSI/min < 2")
        self.assertLessEqual(rate, 4.0, f"fast leak rate {rate:.2f} PSI/min > 4")

    def test_fast_leak_rate_tick_independent(self):
        """tire_fast_leak: same 2-4 PSI/min rate at 5 s tick as at 15 s tick (W7 mutation M-no-scale).

        Mutation M-no-scale: remove _tick_min scaling -> rate at 5 s = rate_15s × (15/5) ≠ rate_15s.
        Catches: test_fast_leak_rate_tick_independent fails (rate out of [2,4]).
        """
        ticks = _run_scenario("tire_fast_leak", seed=42, ticks=21,
                              vehicle_id="VEH-5S-FL", run_seed=42, tick_s=5)
        p_start = ticks[1]['tire_pressure_fl']
        p_end = ticks[-1]['tire_pressure_fl']
        duration_min = (ticks[-1]['timestamp'] - ticks[1]['timestamp']) / 60_000.0
        rate = (p_start - p_end) / duration_min
        self.assertGreaterEqual(rate, 2.0, f"5 s tick fast leak rate {rate:.2f} PSI/min < 2")
        self.assertLessEqual(rate, 4.0, f"5 s tick fast leak rate {rate:.2f} PSI/min > 4")

    def test_fast_leak_fl_only(self):
        """tire_fast_leak: FR/RL/RR pressures unchanged (natural variation only)."""
        ticks = _run_scenario("tire_fast_leak", seed=42)
        for key in ('tire_pressure_fr', 'tire_pressure_rl', 'tire_pressure_rr'):
            vals = [t[key] for t in ticks]
            spread = max(vals) - min(vals)
            self.assertLess(spread, 2.0,
                            f"{key} spread {spread:.2f} PSI too large (should be natural variation only)")

    def test_fast_leak_pressure_persists(self):
        """tire_fast_leak: pressure monotonically decreases across readings."""
        ticks = _run_scenario("tire_fast_leak", seed=42)
        pressures = [t['tire_pressure_fl'] for t in ticks]
        non_decreases = sum(1 for i in range(1, len(pressures)) if pressures[i] > pressures[i - 1])
        self.assertLessEqual(non_decreases, 1, f"{non_decreases} readings had FL pressure increase")


class TestTireGradualLeak(unittest.TestCase):

    def test_gradual_leak_rate_psi_per_min(self):
        """tire_gradual_leak: FL pressure drops <= 0.1 PSI/min measured from timestamps (W7)."""
        ticks = _run_scenario("tire_gradual_leak", seed=42, ticks=81)
        p_start = ticks[1]['tire_pressure_fl']
        p_end = ticks[-1]['tire_pressure_fl']
        duration_min = (ticks[-1]['timestamp'] - ticks[1]['timestamp']) / 60_000.0
        rate = (p_start - p_end) / duration_min
        self.assertGreaterEqual(rate, 0.0, f"gradual leak pressure increased: rate={rate:.4f}")
        self.assertLessEqual(rate, 0.1, f"gradual leak rate {rate:.4f} PSI/min > 0.1")


class TestTireOverheat(unittest.TestCase):

    def test_overheat_fl_temp_rate_df_per_min(self):
        """tire_overheat: FL temp rises 13-17 °F/min measured from timestamps (W7).

        Uses 21 ticks (ticks[1..20]) to stay well below the 250 °F cap and avoid
        the N/(N-1) interval artefact.
        """
        ticks = _run_scenario("tire_overheat", seed=42, ticks=21)
        t_start = ticks[1]['tpmsFlTemp']
        t_end = ticks[-1]['tpmsFlTemp']
        duration_min = (ticks[-1]['timestamp'] - ticks[1]['timestamp']) / 60_000.0
        rate = (t_end - t_start) / duration_min
        self.assertGreaterEqual(rate, 13.0, f"overheat FL temp rate {rate:.2f} °F/min < 13")
        self.assertLessEqual(rate, 17.0, f"overheat FL temp rate {rate:.2f} °F/min > 17")

    def test_overheat_fl_pressure_rate_psi_per_min(self):
        """tire_overheat: FL pressure drops 1.2-1.8 PSI/min measured from timestamps (W7)."""
        ticks = _run_scenario("tire_overheat", seed=42, ticks=21)
        p_start = ticks[1]['tire_pressure_fl']
        p_end = ticks[-1]['tire_pressure_fl']
        duration_min = (ticks[-1]['timestamp'] - ticks[1]['timestamp']) / 60_000.0
        rate = (p_start - p_end) / duration_min
        self.assertGreaterEqual(rate, 1.2, f"overheat FL pressure rate {rate:.2f} PSI/min < 1.2")
        self.assertLessEqual(rate, 1.8, f"overheat FL pressure rate {rate:.2f} PSI/min > 1.8")

    def test_overheat_fl_temp_exceeds_160(self):
        """tire_overheat: FL temp eventually passes 160 °F."""
        ticks = _run_scenario("tire_overheat", seed=42)
        fl_temps = [t['tpmsFlTemp'] for t in ticks]
        self.assertTrue(any(v > 160 for v in fl_temps),
                        f"FL temp never exceeded 160 °F; max was {max(fl_temps):.1f}")


# ---------------------------------------------------------------------------
# Backward-compat: tire_slow_leak pressures unchanged
# ---------------------------------------------------------------------------

class TestTireSlowLeakUnchanged(unittest.TestCase):

    def _slow_leak_pressures(self, seed: int) -> list[float]:
        random.seed(seed)
        sim = _make_sim(tire_slow_leak=True)
        vs = rts.VehicleState()
        sim.apply_forced_alert_params(vs)
        return [sim.generate_telemetry_data(_VEHICLE, vs, False)['tire_pressure_fl']
                for _ in range(40)]

    def test_slow_leak_pressures_deterministic(self):
        """tire_slow_leak FL pressures are identical across two seeded runs (unchanged)."""
        run_a = self._slow_leak_pressures(seed=99)
        run_b = self._slow_leak_pressures(seed=99)
        self.assertEqual(run_a, run_b, "tire_slow_leak pressures not deterministic")


# ---------------------------------------------------------------------------
# Tire-temp max on overheat (suggestion)
# ---------------------------------------------------------------------------

class TestTireTempMaxOnOverheat(unittest.TestCase):

    def test_tire_temp_max_on_overheat(self):
        """tireTempMaxExp == tire_temp_max == max(tpms*Temp) also during tire_overheat.

        FL temperature rises above 130 °F, then further to the 250 °F cap;
        at every tick the max should equal FL, and both exported fields must agree.
        Catches mutation M-temp-max on the overheat scenario.
        """
        ticks = _run_scenario("tire_overheat", seed=42)
        for i, t in enumerate(ticks):
            four_max = max(t['tpmsFlTemp'], t['tpmsFrTemp'],
                          t['tpmsRlTemp'], t['tpmsRrTemp'])
            self.assertEqual(t['tire_temp_max'], four_max,
                             f"tick {i}: tire_temp_max={t['tire_temp_max']} != max={four_max}")
            self.assertEqual(t['tireTempMaxExp'], four_max,
                             f"tick {i}: tireTempMaxExp={t['tireTempMaxExp']} != max={four_max}")


# ---------------------------------------------------------------------------
# W6: seeded output of existing fields is unchanged from base cf0d6e75b
# ---------------------------------------------------------------------------

class TestBaseSeededStability(unittest.TestCase):
    """Global-RNG sequence is restored by parity discards; seeded fields match the base.

    Mutation M-bias-fl: normal-drive FL noise biased to uniform(-0.3, 0.1) shifts the
    global sequence -> test_slow_leak_matches_base_seed99 fails.
    """

    # Captured from base cf0d6e75b, then re-captured on wip/vss-retire-integration f77f4c58e
    # (prompt 272): the VSS 6.1 simulator changes (T3.11 following_distance, the 3D.3a
    # lateral/cornering model) moved the global draw order, which shifted every column
    # from tick 1. The property the table guards is unchanged: a tire scenario adds no
    # global draws (test_slow_leak_does_not_shift_the_global_sequence below), and a
    # future change to the global order fails here until re-captured deliberately.
    # (tire_slow_leak, seed=99, ticks=10)
    _SLOW_LEAK_SEED99 = [
        (31.4, 25.0, 194.5, 26.6, 72.9),
        (31.5, 31.8, 196.6, 32.1, 72.2),
        (31.4, 58.4, 195.4, 29.6, 70.8),
        (31.4, 33.7, 193.0, 37.6, 69.8),
        (31.4, 43.2, 192.7, 25.0, 68.5),
        (31.3, 61.3, 198.8, 37.0, 67.5),
        (31.2, 40.2, 195.2, 34.5, 66.5),
        (31.7, 61.2, 195.7, 35.7, 65.0),
        (31.7, 25.6, 196.6, 28.7, 64.2),
        (31.2, 32.3, 193.7, 34.6, 63.1),
    ]
    # (normal drive, seed=99, ticks=10)
    _NORMAL_SEED99 = [
        (32.0, 25.0, 194.5, 26.6, 72.9),
        (32.0, 31.8, 196.6, 32.1, 72.2),
        (32.0, 58.4, 195.4, 29.6, 70.8),
        (32.0, 33.7, 193.0, 37.6, 69.8),
        (32.0, 43.2, 192.7, 25.0, 68.5),
        (32.1, 61.3, 198.8, 37.0, 67.5),
        (32.1, 40.2, 195.2, 34.5, 66.5),
        (31.9, 61.2, 195.7, 35.7, 65.0),
        (31.9, 25.6, 196.6, 28.7, 64.2),
        (32.1, 32.3, 193.7, 34.6, 63.1),
    ]

    def _run(self, tire_slow_leak: bool, seed: int) -> list[dict]:
        random.seed(seed)
        sim = _make_sim(tire_slow_leak=tire_slow_leak)
        vs = rts.VehicleState()   # backward-compat: _vs_seed=42
        sim.apply_forced_alert_params(vs)
        return [sim.generate_telemetry_data(_VEHICLE, vs, False) for _ in range(10)]

    def _assert_match(self, ticks, expected, label):
        for i, (pfl, spd, eng, oil, fuel) in enumerate(expected):
            t = ticks[i]
            self.assertEqual(t['tire_pressure_fl'], pfl, f"{label} tick {i} pfl")
            self.assertEqual(t['speed'], spd, f"{label} tick {i} speed")
            self.assertEqual(t.get('engineTemp'), eng, f"{label} tick {i} eng")
            self.assertEqual(t.get('oilPressure'), oil, f"{label} tick {i} oil")
            self.assertEqual(t['fuelLevel'], fuel, f"{label} tick {i} fuel")

    def test_slow_leak_matches_base_seed99(self):
        """tire_slow_leak seeded fields match the f77f4c58e capture exactly (W6).

        Catches M-bias-fl: biased FL noise shifts global sequence -> values differ.
        """
        self._assert_match(self._run(True, 99), self._SLOW_LEAK_SEED99, "slow_leak")

    def test_normal_matches_base_seed99(self):
        """Normal-drive seeded fields match the f77f4c58e capture exactly (W6)."""
        self._assert_match(self._run(False, 99), self._NORMAL_SEED99, "normal")

    def test_slow_leak_does_not_shift_the_global_sequence(self):
        """Capture-independent: slow leak and normal drive agree on every global-RNG field."""
        leak, normal = self._run(True, 99), self._run(False, 99)
        for i, (a, b) in enumerate(zip(leak, normal)):
            for key in ('speed', 'engineTemp', 'oilPressure', 'fuelLevel'):
                self.assertEqual(a.get(key), b.get(key), f"tick {i} {key}")


# ---------------------------------------------------------------------------
# W5: per-vehicle per-run RNG seeding
# ---------------------------------------------------------------------------

class TestPerVehicleRng(unittest.TestCase):
    """Coolant and tire-temperature noise is seeded per-vehicle per-run (W5).

    Mutation M-rng-global: coolant updated via global random instead of _coolant_rng
    -> two vehicles in one run produce identical coolant series
    -> test_two_cars_in_one_run_differ fails.
    """

    def _coolant_series(self, vehicle_id: str, run_seed: int,
                        sim_seed: int = 42, ticks: int = 20) -> list[float]:
        random.seed(sim_seed)
        sim = _make_sim()
        vs = rts.VehicleState(vehicle_id, run_seed)
        sim.apply_forced_alert_params(vs)
        return [sim.generate_telemetry_data(_VEHICLE, vs, False)['coolant_temp']
                for _ in range(ticks)]

    def test_two_run_seeds_differ(self):
        """Different run seeds produce different coolant series for the same car (W5)."""
        series1 = self._coolant_series("VEH-RNG-X", run_seed=1)
        series2 = self._coolant_series("VEH-RNG-X", run_seed=2)
        self.assertNotEqual(series1, series2,
                            "same coolant series for run_seed=1 and run_seed=2 "
                            "(per-vehicle RNG not seeded per-run)")

    def test_two_cars_in_one_run_differ(self):
        """Different vehicle IDs produce different coolant series in the same run (W5).

        Catches M-rng-global: global RNG ignores vehicle_id -> both cars identical.
        """
        series_a = self._coolant_series("VEH-RNG-AA", run_seed=42)
        series_b = self._coolant_series("VEH-RNG-BB", run_seed=42)
        self.assertNotEqual(series_a, series_b,
                            "same coolant series for VEH-RNG-AA and VEH-RNG-BB "
                            "(per-vehicle RNG not seeded per-vehicle)")


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Architect (review g2 W7 fix): timestamps stay wall-clock; rates follow the real car-time delta
# ---------------------------------------------------------------------------

class TestCarTimeFollowsClock(unittest.TestCase):

    def _run_mismatched(self, scenario_flag: str, clock_tick_s: int, interval_s: int, ticks: int = 21):
        random.seed(42)
        sim = _make_sim(**{scenario_flag: True})
        sim.telemetry_interval = interval_s
        vs = rts.VehicleState("VEH-CLOCK", 42)
        sim.apply_forced_alert_params(vs)
        out = []
        with SimClock(rts, tick_s=clock_tick_s) as clk:
            for _ in range(ticks):
                clk.tick()
                t = sim.generate_telemetry_data(_VEHICLE, vs, False)
                vs.last_timestamp = t['timestamp']
                out.append(t)
        return out

    def test_timestamps_follow_the_clock_not_last_plus_interval(self):
        """A loop running every 20 s with a configured 15 s interval stamps readings 20 s apart.

        Mutation (the G2-P2 draft): timestamp = last_timestamp + interval -> 15 000 ms gaps -> fails.
        Live cars' car time must track real time, or the engine's freshness check (D4) goes stale.
        """
        ticks = self._run_mismatched("tire_fast_leak", clock_tick_s=20, interval_s=15, ticks=6)
        gaps = [ticks[i]['timestamp'] - ticks[i - 1]['timestamp'] for i in range(1, len(ticks))]
        self.assertEqual(gaps, [20_000] * 5)

    def test_rate_per_minute_uses_real_delta(self):
        """Configured interval 15 s but readings 5 s apart: still 2-4 PSI per minute of car time.

        Mutation: scale by the configured interval instead of the real delta -> 3x too fast -> fails.
        """
        ticks = self._run_mismatched("tire_fast_leak", clock_tick_s=5, interval_s=15)
        p_start, p_end = ticks[1]['tire_pressure_fl'], ticks[-1]['tire_pressure_fl']
        minutes = (ticks[-1]['timestamp'] - ticks[1]['timestamp']) / 60_000.0
        rate = (p_start - p_end) / minutes
        self.assertGreaterEqual(rate, 2.0, f"rate {rate:.2f}")
        self.assertLessEqual(rate, 4.0, f"rate {rate:.2f}")
