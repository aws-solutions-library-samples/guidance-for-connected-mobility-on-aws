# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for --min-soc / --start-soc / --charge-plan simulator extensions.

Task 6.4 (simulator half).

Key design decisions recorded here
===================================
* Telemetry keys for thermal limits:
    - coolant temperature  → ``coolant_temp``  (Fahrenheit; normal 180–210 °F = 82–99 °C)
    - engine temperature   → ``engineTemp``    (Fahrenheit; normal 190–210 °F = 88–99 °C)
  There is NO ``oil_temp`` / ``oilTemp`` key in the telemetry dict; ``engineTemp`` is the
  closest proxy.  Under the given test conditions (random_maintenance_rate=0, no forced
  flags, --no-progressive-degradation, safety_rate=0.02) both fields are naturally below
  115 °C (239 °F) and 140 °C (284 °F) respectively, so no clamp is required.

* battSOC / socCurrent reflect previous_state.soc_base; when min_soc is set, soc_base
  never drops below min_soc, so those telemetry fields also respect the floor.
"""
from __future__ import annotations

import os
import random
import sys
import unittest
from unittest.mock import MagicMock, patch, call

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import realtime_telemetry_simulator as rts  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_EV_VEHICLE = {
    "vehicleId": "VEH-TEST-CHARGE",
    "make": "Meridian",
    "model": "Azimuth",
    "mileage": 5000,
    "fuelType": "electric",
    "location": {"latitude": 33.749, "longitude": -84.388},
}

_ICE_VEHICLE = {
    "vehicleId": "VEH-TEST-ICE",
    "make": "Meridian",
    "model": "Azimuth",
    "mileage": 5000,
    "fuelType": "gasoline",
    "location": {"latitude": 33.749, "longitude": -84.388},
}


def _make_sim(
    *,
    min_soc=None,
    start_soc=None,
    charge_plan=None,
    progressive_degradation=True,
    safety_rate=1.0,
    random_maintenance_rate=0.0,
):
    """Build a minimally-wired RealtimeTelemetrySimulator using __new__."""
    with patch("realtime_telemetry_simulator._spawn_uds_responder"):
        sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.mode = "mqtt_direct"
    sim.running = True
    sim.vehicle_states = {}
    sim.logger = MagicMock()
    sim.route_length = 400
    sim.city_lat, sim.city_lng = 33.749, -84.388
    sim.current_city = "ATLANTA"
    sim.telemetry_interval = 15
    sim.iot_rule_name = "test_rule"
    sim.skip_mqtt = True  # tests don't publish

    # Forced-alert defaults (off)
    sim.force_tire_blowout = False
    sim.force_engine_overheat = False
    sim.force_battery_critical = False
    sim.force_brake_failure = False
    sim.force_oil_pressure_low = False
    sim.force_hv_battery_degradation = False
    sim.force_safety_event = None
    sim.tire_slow_leak = False
    sim.tire_pressure_imbalance = False
    sim.safety_rate = safety_rate
    sim.progressive_degradation = progressive_degradation
    sim.random_maintenance_rate = random_maintenance_rate

    # New charge-plan fields
    sim.min_soc = min_soc
    sim.start_soc = start_soc
    sim.charge_plan = charge_plan

    # Minimal route generator — just enough points so engine stays on
    sim.generate_route_points = lambda lat, lon, num_points=20: [
        {"lat": lat + i * 1e-4, "lng": lon} for i in range(max(2, num_points))
    ]
    return sim


def _drive_ticks(sim, vehicle, n_ticks, *, vs=None):
    """Run generate_telemetry_data + update_vehicle_conditions n times."""
    if vs is None:
        vs = rts.VehicleState()
        if sim.start_soc is not None:
            vs.soc_base = sim.start_soc
    vs.current_driver_id = "DRV-TEST-1"
    # Give the vehicle a route so engine_on/ignition fields are realistic
    vs.route = [{"lat": 33.749 + i * 1e-4, "lng": -84.388} for i in range(n_ticks + 2)]
    vs.route_index = 0
    vs.trip_started = True
    vs.engine_on = True
    frames = []
    for i in range(n_ticks):
        t = sim.generate_telemetry_data(vehicle, vs, False)
        frames.append(t)
        # Drive through real update_vehicle_conditions so the min_soc floor
        # in the production code is exercised (not a manual reimplementation).
        vs.route_index = min(i + 1, len(vs.route) - 1)
        sim.update_vehicle_conditions(vs, current_speed=60.0, acceleration=0.0, deceleration=0.0)
    return frames, vs


def _build_plan(after_trip=1, duration_s=60, rate_kw=7.2, battery_kwh=75.0):
    return [{
        "afterTrip": after_trip,
        "durationS": duration_s,
        "rateKw": rate_kw,
        "stationType": "depot",
        "powerClass": "l2",
        "planItem": "plan-item-001",
        "vehicleId": "VEH-TEST-CHARGE",
        "vin": "1HGBH41JXMN109186",
        "fleetId": "fleet-meridian-001",
        "latitude": 33.749,
        "longitude": -84.388,
        "batteryCapacityKwh": battery_kwh,
    }]


# ---------------------------------------------------------------------------
# Test 1: min_soc floor — battSOC / socCurrent never below min_soc
# ---------------------------------------------------------------------------

class TestMinSocFloor(unittest.TestCase):
    """2 000 driving ticks with min_soc=20, start_soc=22 never emit battSOC/socCurrent < 20."""

    def setUp(self):
        random.seed(20261004)

    def test_batt_soc_never_below_min_soc(self):
        sim = _make_sim(min_soc=20.0, start_soc=22.0)
        frames, vs = _drive_ticks(sim, _EV_VEHICLE, 2000)
        # Only check ignition-on frames (engine active = SOC field is meaningful)
        soc_frames = [f for f in frames if f.get("battSOC", 0) > 0]
        self.assertGreater(len(soc_frames), 100, "too few EV frames to be meaningful")
        for f in soc_frames:
            self.assertGreaterEqual(
                f["battSOC"], 20.0,
                f"battSOC {f['battSOC']} < min_soc 20.0",
            )
            self.assertGreaterEqual(
                f["socCurrent"], 20.0,
                f"socCurrent {f['socCurrent']} < min_soc 20.0",
            )

    def test_soc_base_floor_respected_in_vehicle_state(self):
        """After 2 000 ticks the VehicleState's soc_base must remain >= min_soc."""
        sim = _make_sim(min_soc=20.0, start_soc=22.0)
        _, vs = _drive_ticks(sim, _EV_VEHICLE, 2000)
        self.assertGreaterEqual(vs.soc_base, 20.0)

    def test_soc_field_never_below_min_soc(self):
        """'soc', 'battSOC', and 'socCurrent' must all be >= min_soc for 2 000 EV frames.

        Without W6 fix, 'soc' comes from random.randint(15, 95) and can dip
        below the 20 % floor even though soc_base is clamped.  W-L4: battSOC
        and socCurrent were floored via the soc variable but lacked an explicit
        guard matching the 'soc' field; the explicit guard is added alongside
        these assertions so a constant-value mutant (M7) is caught at the floor.
        """
        sim = _make_sim(min_soc=20.0, start_soc=22.0)
        frames, _ = _drive_ticks(sim, _EV_VEHICLE, 2000)
        ev_frames = [f for f in frames if f.get('soc') not in (None, 0)]
        self.assertGreater(len(ev_frames), 100, "too few EV 'soc' frames to be meaningful")
        for f in ev_frames:
            self.assertGreaterEqual(
                f['soc'], 20.0,
                f"soc {f['soc']} < min_soc 20.0",
            )
            # W-L4: battSOC and socCurrent must respect the same floor.
            batt = f.get('battSOC')
            soc_cur = f.get('socCurrent')
            if batt is not None and batt > 0:
                self.assertGreaterEqual(
                    batt, 20.0,
                    f"battSOC {batt} < min_soc 20.0",
                )
            if soc_cur is not None and soc_cur > 0:
                self.assertGreaterEqual(
                    soc_cur, 20.0,
                    f"socCurrent {soc_cur} < min_soc 20.0",
                )


# ---------------------------------------------------------------------------
# Test 2: charge stop emits correct telemetry and SOC rises
# ---------------------------------------------------------------------------

class TestChargeStop(unittest.TestCase):
    """_run_charge_stop emits isCharging=1, chargeRate>0 every frame, SOC strictly rises."""

    def setUp(self):
        random.seed(20261004)

    def _run_charge_stop_with_fake_dynamo(self, plan_list):
        """Run _run_charge_stop with time.sleep patched and DynamoDB faked."""
        sim = _make_sim(min_soc=20.0, start_soc=30.0, charge_plan=plan_list)
        vs = rts.VehicleState()
        vs.soc_base = 30.0
        vs.current_driver_id = "DRV-TEST-1"

        fake_table = MagicMock()
        fake_table.put_item.return_value = {}

        frames_captured: list[dict] = []

        def _fake_generate(vehicle, state, force_alert, **_kw):
            # Record a snapshot of the key charging fields
            return {
                "isCharging": 1 if state.is_charging else 0,
                "chargeRate": round(state.charge_rate_kw, 2),
                "battSOC": state.soc_base,
                "socCurrent": state.soc_base,
                "vehicleId": vehicle["vehicleId"],
                "ignitionOn": False,
            }

        plan = plan_list[0]

        with patch("time.sleep"), \
             patch.object(sim, "generate_telemetry_data", side_effect=_fake_generate) as mock_gen, \
             patch("boto3.resource") as mock_b3:
            mock_b3.return_value.Table.return_value = fake_table
            sim._run_charge_stop(_EV_VEHICLE, vs, None, plan, interval_s=15)

        # Collect all frames that were generated during charging
        frames_captured = [c.args[1:] for c in mock_gen.call_args_list]
        return vs, fake_table, mock_gen

    def test_all_frames_show_is_charging_one(self):
        plan = _build_plan(after_trip=1, duration_s=60, rate_kw=7.2, battery_kwh=75.0)
        sim = _make_sim(min_soc=20.0, start_soc=30.0)
        vs = rts.VehicleState()
        vs.soc_base = 30.0
        vs.current_driver_id = "DRV-TEST-1"

        charging_frames: list[dict] = []

        def _capture_gen(vehicle, state, force_alert, **_kw):
            f = {
                "isCharging": 1 if state.is_charging else 0,
                "chargeRate": round(state.charge_rate_kw, 2),
                "battSOC": state.soc_base,
            }
            charging_frames.append(f)
            return f

        with patch("time.sleep"), \
             patch.object(sim, "generate_telemetry_data", side_effect=_capture_gen), \
             patch("boto3.resource") as mock_b3:
            mock_b3.return_value.Table.return_value = MagicMock()
            sim._run_charge_stop(_EV_VEHICLE, vs, None, plan[0], interval_s=15)

        self.assertGreater(len(charging_frames), 0)
        for i, f in enumerate(charging_frames):
            self.assertEqual(f["isCharging"], 1, f"frame {i}: isCharging != 1")
            self.assertGreater(f["chargeRate"], 0.0, f"frame {i}: chargeRate <= 0")

    def test_soc_strictly_rises_during_charge_stop(self):
        rate_kw, battery_kwh = 22.0, 75.0  # fast charger, noticeable rise per tick
        plan = _build_plan(after_trip=1, duration_s=300, rate_kw=rate_kw, battery_kwh=battery_kwh)
        sim = _make_sim(min_soc=20.0, start_soc=40.0)
        vs = rts.VehicleState()
        vs.soc_base = 40.0
        vs.current_driver_id = "DRV-TEST-1"

        soc_sequence: list[float] = []

        def _capture_gen(vehicle, state, force_alert, **_kw):
            soc_sequence.append(state.soc_base)
            return {"isCharging": 1, "chargeRate": state.charge_rate_kw, "battSOC": state.soc_base}

        with patch("time.sleep"), \
             patch.object(sim, "generate_telemetry_data", side_effect=_capture_gen), \
             patch("boto3.resource") as mock_b3:
            mock_b3.return_value.Table.return_value = MagicMock()
            sim._run_charge_stop(_EV_VEHICLE, vs, None, plan[0], interval_s=15)

        self.assertGreater(len(soc_sequence), 1)
        for i in range(1, len(soc_sequence)):
            self.assertGreater(
                soc_sequence[i], soc_sequence[i - 1],
                f"SoC did not rise at tick {i}: {soc_sequence[i - 1]} → {soc_sequence[i]}",
            )

    def test_soc_field_clamped_and_nondecreasing_during_charge_stop(self):
        """Real frames from _run_charge_stop: 'soc', 'battSOC', and 'socCurrent' all
        respect min_soc and are non-decreasing.  Additionally battSOC and socCurrent
        must be strictly higher at the end of the stop than at its start — a constant
        value (M7 mutant: ``'battSOC': 50 if _ev else 0``) fails this last assertion.

        Without W6 fix, 'soc' comes from random.randint(15, 95) during charging
        and can land below 20 % and jump around between ticks.
        """
        rate_kw, battery_kwh = 22.0, 75.0
        plan = _build_plan(after_trip=1, duration_s=300, rate_kw=rate_kw, battery_kwh=battery_kwh)
        sim = _make_sim(min_soc=20.0, start_soc=30.0)
        vs = rts.VehicleState()
        vs.soc_base = 30.0
        vs.current_driver_id = "DRV-TEST-1"

        soc_values: list[float] = []
        batt_soc_values: list[float] = []
        soc_current_values: list[float] = []
        _real_gen = sim.generate_telemetry_data

        def _wrap_gen(vehicle, state, force_alert, **kw):
            frame = _real_gen(vehicle, state, force_alert, **kw)
            v = frame.get("soc")
            if v is not None:
                soc_values.append(float(v))
            b = frame.get("battSOC")
            if b is not None and b > 0:
                batt_soc_values.append(float(b))
            c = frame.get("socCurrent")
            if c is not None and c > 0:
                soc_current_values.append(float(c))
            return frame

        with patch("time.sleep"), \
             patch.object(sim, "generate_telemetry_data", side_effect=_wrap_gen), \
             patch("boto3.resource") as mock_b3:
            mock_b3.return_value.Table.return_value = MagicMock()
            sim._run_charge_stop(_EV_VEHICLE, vs, None, plan[0], interval_s=15)

        self.assertGreater(len(soc_values), 1, "no 'soc' frames captured during charge stop")
        for i, v in enumerate(soc_values):
            self.assertGreaterEqual(v, 20.0, f"frame {i}: soc {v} < min_soc 20.0")
        for i in range(1, len(soc_values)):
            self.assertGreaterEqual(
                soc_values[i], soc_values[i - 1],
                f"soc dipped at tick {i}: {soc_values[i - 1]} → {soc_values[i]}",
            )

        # W-L4: battSOC and socCurrent — floor + strictly-higher-at-end (catches M7).
        self.assertGreater(len(batt_soc_values), 1, "no battSOC frames captured during charge stop")
        for i, v in enumerate(batt_soc_values):
            self.assertGreaterEqual(v, 20.0, f"battSOC frame {i}: {v} < min_soc 20.0")
        self.assertGreater(
            batt_soc_values[-1], batt_soc_values[0],
            f"battSOC did not rise during charge stop: {batt_soc_values[0]} → {batt_soc_values[-1]}",
        )

        self.assertGreater(len(soc_current_values), 1, "no socCurrent frames captured during charge stop")
        for i, v in enumerate(soc_current_values):
            self.assertGreaterEqual(v, 20.0, f"socCurrent frame {i}: {v} < min_soc 20.0")
        self.assertGreater(
            soc_current_values[-1], soc_current_values[0],
            f"socCurrent did not rise during charge stop: {soc_current_values[0]} → {soc_current_values[-1]}",
        )

    def test_is_charging_false_after_stop(self):
        plan = _build_plan(after_trip=1, duration_s=60, rate_kw=7.2, battery_kwh=75.0)
        sim = _make_sim(min_soc=20.0, start_soc=30.0)
        vs = rts.VehicleState()
        vs.soc_base = 30.0
        vs.current_driver_id = "DRV-TEST-1"

        with patch("time.sleep"), \
             patch.object(sim, "generate_telemetry_data", return_value={}), \
             patch("boto3.resource") as mock_b3:
            mock_b3.return_value.Table.return_value = MagicMock()
            sim._run_charge_stop(_EV_VEHICLE, vs, None, plan[0], interval_s=15)

        self.assertFalse(vs.is_charging)
        self.assertEqual(vs.charge_rate_kw, 0.0)


# ---------------------------------------------------------------------------
# Test 3: writer called exactly once, correct fields, no price fields
# ---------------------------------------------------------------------------

class TestSessionWriterIntegration(unittest.TestCase):
    """write_session called once; session has stationType/powerClass; no FORBIDDEN_FIELDS."""

    def setUp(self):
        random.seed(20261004)

    def test_writer_called_exactly_once(self):
        plan = _build_plan(after_trip=1, duration_s=60, rate_kw=7.2, battery_kwh=75.0)
        sim = _make_sim(min_soc=20.0, start_soc=30.0)
        vs = rts.VehicleState()
        vs.soc_base = 30.0
        vs.current_driver_id = "DRV-TEST-1"

        fake_table = MagicMock()

        with patch("time.sleep"), \
             patch.object(sim, "generate_telemetry_data", return_value={}), \
             patch("boto3.resource") as mock_b3:
            mock_b3.return_value.Table.return_value = fake_table
            sim._run_charge_stop(_EV_VEHICLE, vs, None, plan[0], interval_s=15)

        fake_table.put_item.assert_called_once()

    def test_session_has_station_type_and_power_class(self):
        plan = _build_plan(
            after_trip=1, duration_s=60, rate_kw=7.2, battery_kwh=75.0,
        )
        plan[0]["stationType"] = "public"
        plan[0]["powerClass"] = "dc_fast"
        sim = _make_sim(min_soc=20.0, start_soc=30.0)
        vs = rts.VehicleState()
        vs.soc_base = 30.0
        vs.current_driver_id = "DRV-TEST-1"

        captured_item: dict = {}

        def _fake_put(Item, **kw):
            captured_item.update(Item)
            return {}

        fake_table = MagicMock()
        fake_table.put_item.side_effect = _fake_put

        with patch("time.sleep"), \
             patch.object(sim, "generate_telemetry_data", return_value={}), \
             patch("boto3.resource") as mock_b3:
            mock_b3.return_value.Table.return_value = fake_table
            sim._run_charge_stop(_EV_VEHICLE, vs, None, plan[0], interval_s=15)

        # stationType and powerClass from plan
        self.assertEqual(str(captured_item.get("stationType")), "public")
        self.assertEqual(str(captured_item.get("powerClass")), "dc_fast")

    def test_no_price_fields_in_session(self):
        """FORBIDDEN_FIELDS (ratePerKwh, sessionCost, stationLocation) must not appear."""
        from live_tier.charging_session_writer import FORBIDDEN_FIELDS
        plan = _build_plan(after_trip=1, duration_s=60, rate_kw=7.2, battery_kwh=75.0)
        sim = _make_sim(min_soc=20.0, start_soc=30.0)
        vs = rts.VehicleState()
        vs.soc_base = 30.0
        vs.current_driver_id = "DRV-TEST-1"

        captured_item: dict = {}

        def _fake_put(Item, **kw):
            captured_item.update(Item)
            return {}

        fake_table = MagicMock()
        fake_table.put_item.side_effect = _fake_put

        with patch("time.sleep"), \
             patch.object(sim, "generate_telemetry_data", return_value={}), \
             patch("boto3.resource") as mock_b3:
            mock_b3.return_value.Table.return_value = fake_table
            sim._run_charge_stop(_EV_VEHICLE, vs, None, plan[0], interval_s=15)

        bad = FORBIDDEN_FIELDS & set(captured_item.keys())
        self.assertEqual(bad, set(), f"FORBIDDEN_FIELDS in session: {bad}")


# ---------------------------------------------------------------------------
# Test 4: without new options — defaults unchanged
# ---------------------------------------------------------------------------

class TestNoOptionsDefaults(unittest.TestCase):
    """Without min_soc/start_soc/charge_plan, behaviour is identical to old code."""

    def setUp(self):
        random.seed(20261004)

    def test_fresh_vehicle_state_starts_at_85(self):
        vs = rts.VehicleState()
        self.assertEqual(vs.soc_base, 85.0)

    def test_is_charging_defaults_false(self):
        vs = rts.VehicleState()
        self.assertFalse(vs.is_charging)
        self.assertEqual(vs.charge_rate_kw, 0.0)

    def test_telemetry_is_charging_zero_without_charge_stop(self):
        sim = _make_sim()  # no min_soc / charge_plan
        vs = rts.VehicleState()
        vs.current_driver_id = "DRV-TEST-1"
        # Run 50 ticks; isCharging must always be 0
        for _ in range(50):
            t = sim.generate_telemetry_data(_EV_VEHICLE, vs, False)
            self.assertEqual(t.get("isCharging"), 0, "isCharging != 0 without charge stop")

    def test_soc_can_drop_below_20_without_min_soc(self):
        """Without min_soc, soc_base decreases past 20 with repeated discharge calls."""
        sim = _make_sim()  # no min_soc
        vs = rts.VehicleState()
        vs.soc_base = 21.0
        # Discharge 500 times at high speed (each tick ~0.007 drop at 60 mph)
        for _ in range(500):
            sim.update_vehicle_conditions(vs, current_speed=60.0, acceleration=0.0, deceleration=0.0)
        self.assertLess(vs.soc_base, 20.0, "Without min_soc, soc_base should drop below 20")


# ---------------------------------------------------------------------------
# Test 5: thermal limits under live-tier args — no clamp needed
# ---------------------------------------------------------------------------

class TestThermalLimitsUnderLiveArgs(unittest.TestCase):
    """coolant_temp and engineTemp stay below 115 °C / 140 °C with live args.

    Telemetry key findings
    ----------------------
    * ``coolant_temp`` — Fahrenheit float, normal range 180–210 °F (82–99 °C).
      115 °C = 239 °F.  Under live args the value never reaches 239 °F.
    * ``engineTemp``   — Fahrenheit float, normal range ~190–210 °F (88–99 °C).
      140 °C = 284 °F.  Under live args the value never reaches 284 °F.
    * There is no ``oil_temp`` / ``oilTemp`` key; ``engineTemp`` is the proxy.

    No clamp is added because under the given conditions (random_maintenance_rate=0,
    no forced flags, progressive_degradation=False, safety_rate=0.02) both fields
    are naturally bounded below the P1 alarm thresholds.
    """

    # Thresholds in Fahrenheit (115 °C = 239 °F, 140 °C = 284 °F)
    COOLANT_LIMIT_F = 239.0   # 115 °C
    ENGINE_LIMIT_F = 284.0    # 140 °C

    def setUp(self):
        random.seed(20261004)

    def _run_live_args(self, n_ticks):
        sim = _make_sim(
            progressive_degradation=False,
            safety_rate=0.02,
            random_maintenance_rate=0.0,
        )
        vs = rts.VehicleState()
        vs.current_driver_id = "DRV-TEST-1"
        frames = []
        for _ in range(n_ticks):
            t = sim.generate_telemetry_data(_ICE_VEHICLE, vs, False)
            frames.append(t)
        return frames

    def test_coolant_below_115c_for_2000_ticks(self):
        for i, f in enumerate(self._run_live_args(2000)):
            ct = f.get("coolant_temp")
            if ct is None:
                continue
            self.assertLess(
                ct, self.COOLANT_LIMIT_F,
                f"tick {i}: coolant_temp {ct} °F >= 239 °F (115 °C)",
            )

    def test_engine_temp_below_140c_for_2000_ticks(self):
        for i, f in enumerate(self._run_live_args(2000)):
            et = f.get("engineTemp")
            if et is None:
                continue
            self.assertLess(
                et, self.ENGINE_LIMIT_F,
                f"tick {i}: engineTemp {et} °F >= 284 °F (140 °C)",
            )


# ---------------------------------------------------------------------------
# Test 6: simulate_vehicle_telemetry drives the after-trip charge stop (C4)
# ---------------------------------------------------------------------------

class TestSimulateVehicleTelemetryChargePlan(unittest.TestCase):
    """simulate_vehicle_telemetry reaches _run_charge_stop via the trip-completion path.

    The old code raised ``NameError: name 'interval_s' is not defined`` at line
    6474; the inner except swallowed it and broke out of the trip loop, so the
    charge stop never ran and ``write_session`` was never called.  The fix passes
    ``int(getattr(self, 'telemetry_interval', 15))`` instead.
    """

    def setUp(self):
        random.seed(20261004)

    def test_charge_stop_fires_and_write_session_called_once(self):
        """write_session is called exactly once after the single trip completes."""
        plan = _build_plan(after_trip=1, duration_s=60, rate_kw=7.2, battery_kwh=75.0)
        sim = _make_sim(min_soc=20.0, start_soc=40.0, charge_plan=plan)
        # CAN mode: the trip-completion block calls publish_can (mocked below)
        # rather than mqtt_client.publish(None, ...) which would raise.
        sim.mode = "can"
        sim.route_length = 2  # 2-point route completes on the first telemetry tick

        # Pre-wire a VehicleState with a driver id so _load_real_drivers is skipped.
        vs = rts.VehicleState()
        vs.soc_base = 40.0
        vs.current_driver_id = "DRV-TEST-1"
        sim.vehicle_states[_EV_VEHICLE["vehicleId"]] = vs

        fake_table = MagicMock()
        fake_table.put_item.return_value = {}

        with patch("time.sleep"), \
             patch.object(sim, "publish_can"), \
             patch("boto3.resource") as mock_b3:
            mock_b3.return_value.Table.return_value = fake_table
            sim.simulate_vehicle_telemetry(_EV_VEHICLE, trips_count=1)

        # write_session calls table.put_item exactly once.
        fake_table.put_item.assert_called_once()


if __name__ == "__main__":
    unittest.main()
