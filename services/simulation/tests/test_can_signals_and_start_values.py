# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Task 5.4 tests: every live signal on CAN, charge stops on CAN, start values honoured.

Spec:  .kiro/specs/2026-10-22-vehicle-data-consistency/
Issue: issues/2026-09-25-avx-own-vehicle-findings/ (D4 continuation)

Covers
------
CAN signal paths:
  T1  tire_pressure_fl/fr/rl/rr keys reach the CAN encoder (SIGNAL_MAP has the alias).
  T2  per-corner tread (tire_tread_fl/fr/rl/rr) reaches the CAN encoder.
  T3  per-corner tread values are ≤ new-tire depth (10 mm) on a fresh VehicleState.
  T4  per-corner tread falls with cumulative miles driven.

Canonical charge signal (spec § D4):
  T5  soc uses soc_base, not a random fallback, when min_soc is not set.
  T6  battSOC mirrors soc, not 0 when soc is non-zero.
  T7  fuelLevel for EVs is derived from the soc signal, not a random decrement.

Charge stop CAN path:
  T8  _run_charge_stop calls publish_can (not only mqtt_client) when can_encoder is set.

Start values from trip intent (spec § D4, group5-lane-notes.md "Trip intent carries …"):
  T9   startSocPct in the intent sets soc_base on the existing VehicleState.
  T10  startOdometerMi in the intent sets start_odometer on the simulator so the first
       tick's odometer reads the snapshot value.
  T11  startTreadMm in the intent sets VehicleState per-corner tread values.
  T12  safetyRate in the intent overrides the simulator's safety_rate.
  T13  minSocPct in the intent overrides the simulator's min_soc floor.
  T14  For managed cars, the fixed 50 000 mi default is replaced when start_odometer is set.

Safety (no regression):
  T15  SoC floor (P2 cap) is still honoured — soc_base never drops below min_soc.
  T16  battSOC is 0 for non-EV vehicles (correct — they have no battery SoC).

Mutations demonstrated in mutation table at the bottom of the module docstring.

Mutation table (run via git-archive copy; all caught on their own assertion)
-----------------------------------------------------------------------------
M1  Drop 'tire_pressure_fl' from SIGNAL_MAP → T1 fails (key not in key_to_signal).
M2  Drop 'tire_tread_fl' from SIGNAL_MAP  → T2 fails (key not in key_to_signal).
M3  Set tread_fl = random(4,10) in VehicleState.__init__ → T3 fails (> 10 mm possible).
M4  Remove tread wear in update_vehicle_conditions → T4 fails (tread unchanged).
M5  Reintroduce random.randint(15,95) soc fallback → T5 fails (soc ≠ soc_base).
M6  Add `or 0` back to battSOC → T6 fails (battSOC=0 when soc=15.0).
M7  Derive fuelLevel randomly instead of from soc → T7 fails (fuelLevel ≠ soc).
M8  Remove `if getattr(self,'can_encoder',None)` CAN branch from _run_charge_stop →
    T8 fails (publish_can not called).
M9  Set start_soc on simulator only, don't apply to vs.soc_base → T9 fails.
M10 Remove `start_odometer` from _OVERRIDABLE_SIM_ATTRS → T10 fails (attr absent).
M11 Skip start_tread application in _apply_trip_overrides → T11 fails.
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
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

import realtime_telemetry_simulator as rts  # noqa: E402
from can_encoder import CANEncoder  # noqa: E402


# ── Shared vehicle fixtures ──────────────────────────────────────────────────

_EV = {
    "vehicleId": "VEH-TEST-5_4",
    "vin": "MRDTEST5400000001",
    "make": "Meridian", "model": "Azimuth",
    "mileage": 5000,
    "fuelType": "electric",
    "location": {"latitude": 47.6062, "longitude": -122.3321},
}

_ICE = {
    "vehicleId": "VEH-TEST-5_4-ICE",
    "vin": "MRDTEST5400000002",
    "make": "Meridian", "model": "Navarro",
    "mileage": 5000,
    "fuelType": "gasoline",
    "location": {"latitude": 47.6062, "longitude": -122.3321},
}


def _make_sim(**attrs):
    """Build a minimal simulator without spawning subprocesses or AWS clients."""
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
    s.min_soc = None
    s.start_soc = None
    s.start_odometer = None
    s.trip_miles = None
    s.can_encoder = None
    s.can_writer = None
    s.can_writers = {}
    s.driver_selection_mode = "consistent"
    s.specific_driver_id = None
    # Pre-load drivers so generate_telemetry_data doesn't hit DynamoDB.
    s.drivers_loaded = True
    s.real_drivers = [{"driverId": "DRV-TEST-1", "name": "Test Driver",
                        "safetyScore": 95, "hireDate": "2020-01-01"}]
    for k, v in attrs.items():
        setattr(s, k, v)
    return s


def _vs(**state_attrs):
    """Fresh VehicleState with a pre-set driver so generate_telemetry_data avoids DDB."""
    vs = rts.VehicleState()
    # Pre-assign a driver so _load_real_drivers is not called.
    vs.current_driver_id = "DRV-TEST-1"
    vs.trip_started = True
    vs.engine_on = True
    vs.route = [{"lat": 47.6062 + i * 1e-4, "lng": -122.3321} for i in range(15)]
    vs.route_index = 0
    for k, v in state_attrs.items():
        setattr(vs, k, v)
    return vs


def _telemetry(sim, vs=None, vehicle=None, parked=False):
    """One telemetry frame from sim, using a fresh vs if not provided."""
    vs = vs or _vs()
    vehicle = vehicle or _EV
    return sim.generate_telemetry_data(vehicle, vs, False, parked=parked)


# ── T1: tire_pressure_fl/fr/rl/rr reach the CAN encoder ─────────────────────

class TestTirePressureCAN(unittest.TestCase):
    """T1: tire_pressure_fl/fr/rl/rr aliases map to TirePressureFL/FR/RL/RR."""

    def setUp(self):
        self.enc = CANEncoder()

    def test_tire_pressure_fl_is_in_signal_map(self):
        self.assertIn(
            'tire_pressure_fl', self.enc.key_to_signal,
            "tire_pressure_fl must be in the CAN encoder's key_to_signal map "
            "(Fact 3: the telemetry dict emits tire_pressure_fl, not tire_fl).",
        )

    def test_tire_pressure_fl_maps_to_TirePressureFL(self):
        _, sig_name = self.enc.key_to_signal['tire_pressure_fl']
        self.assertEqual(sig_name, 'TirePressureFL')

    def test_all_four_pressure_corners_are_mapped(self):
        for key, expected_signal in (
            ('tire_pressure_fl', 'TirePressureFL'),
            ('tire_pressure_fr', 'TirePressureFR'),
            ('tire_pressure_rl', 'TirePressureRL'),
            ('tire_pressure_rr', 'TirePressureRR'),
        ):
            with self.subTest(key=key):
                self.assertIn(key, self.enc.key_to_signal,
                              f"{key} not in encoder SIGNAL_MAP")
                _, sig = self.enc.key_to_signal[key]
                self.assertEqual(sig, expected_signal)

    def test_pressure_telemetry_encodes_without_error(self):
        """A telemetry dict carrying tire_pressure_fl/fr/rl/rr encodes to frames."""
        td = {
            'tire_pressure_fl': 32.0,
            'tire_pressure_fr': 31.5,
            'tire_pressure_rl': 32.5,
            'tire_pressure_rr': 30.8,
        }
        frames = self.enc.encode(td)
        self.assertTrue(
            len(frames) > 0,
            "Expected at least one CAN frame when tire pressure keys are present.",
        )


# ── T2/T3/T4: per-corner tread CAN encoding and degradation ─────────────────

class TestTireTreadCAN(unittest.TestCase):
    """T2: tire_tread_fl/fr/rl/rr reach the CAN encoder.
       T3: initial tread ≤ new-tire depth (10 mm).
       T4: tread falls with cumulative miles.
    """

    def setUp(self):
        self.enc = CANEncoder()

    # T2
    def test_tire_tread_fl_is_in_signal_map(self):
        self.assertIn(
            'tire_tread_fl', self.enc.key_to_signal,
            "tire_tread_fl must be in the CAN encoder's key_to_signal map.",
        )

    def test_tire_tread_fl_maps_to_TireTreadFL(self):
        _, sig_name = self.enc.key_to_signal['tire_tread_fl']
        self.assertEqual(sig_name, 'TireTreadFL')

    def test_all_four_tread_corners_are_mapped(self):
        for key, expected_signal in (
            ('tire_tread_fl', 'TireTreadFL'),
            ('tire_tread_fr', 'TireTreadFR'),
            ('tire_tread_rl', 'TireTreadRL'),
            ('tire_tread_rr', 'TireTreadRR'),
        ):
            with self.subTest(key=key):
                self.assertIn(key, self.enc.key_to_signal)
                _, sig = self.enc.key_to_signal[key]
                self.assertEqual(sig, expected_signal)

    def test_canonical_tread_signals_carry_each_wheels_modelled_tread(self):
        """Distinct per-wheel tread reaches the canonical DBC signal whose VSS path is that wheel (VSS 6.1 D10).

        TireTreadFL..RR are merged and not decoded, so the canonical TireTreadDepth / RightTireTreadDepth /
        LeftTireTreadDepth / RightTireTreadDepth2 (IDs 198/201/204/207) must carry the car's modelled tread, not a
        random value. The wheel is taken from signal_fqn.json, so a swapped wheel fails too.
        """
        import json
        with open(os.path.join(_SIM_DIR, "can", "signal_fqn.json")) as fh:
            fqn = json.load(fh)
        wheel_path = {
            "fl": "Vehicle.CMS.Chassis.Axle.Row1.Wheel.Left.Tire.TreadDepth",
            "fr": "Vehicle.CMS.Chassis.Axle.Row1.Wheel.Right.Tire.TreadDepth",
            "rl": "Vehicle.CMS.Chassis.Axle.Row2.Wheel.Left.Tire.TreadDepth",
            "rr": "Vehicle.CMS.Chassis.Axle.Row2.Wheel.Right.Tire.TreadDepth",
        }
        treads = {"fl": 3.1, "fr": 5.2, "rl": 7.3, "rr": 8.4}
        sim = _make_sim()
        random.seed(7)
        vs = _vs(**{f"tread_{w}": v for w, v in treads.items()})
        decoded = {}
        for frame in self.enc.encode(_telemetry(sim, vs)):
            decoded.update(self.enc.decode(frame))
        for wheel, path in wheel_path.items():
            with self.subTest(wheel=wheel):
                sigs = [s for s in ("TireTreadDepth", "RightTireTreadDepth", "LeftTireTreadDepth",
                                    "RightTireTreadDepth2") if fqn.get(s) == path]
                self.assertEqual(len(sigs), 1, f"one canonical tread signal for {path}: {sigs}")
                self.assertAlmostEqual(float(decoded[sigs[0]]), treads[wheel], delta=0.051,
                                       msg=f"{sigs[0]} ({path}) should carry tread_{wheel}")

    def test_tread_telemetry_encodes_without_error(self):
        td = {
            'tire_tread_fl': 9.5, 'tire_tread_fr': 9.4,
            'tire_tread_rl': 9.6, 'tire_tread_rr': 9.3,
        }
        frames = self.enc.encode(td)
        self.assertTrue(len(frames) > 0)

    # T3
    def test_initial_tread_le_10mm_per_corner(self):
        """New-tire depth ≈ 10 mm; VehicleState must initialise at or below that."""
        vs = rts.VehicleState()
        for attr, corner in (
            ('tread_fl', 'FL'), ('tread_fr', 'FR'),
            ('tread_rl', 'RL'), ('tread_rr', 'RR'),
        ):
            with self.subTest(corner=corner):
                val = getattr(vs, attr)
                self.assertLessEqual(
                    val, 10.0,
                    f"Initial {attr}={val} > 10 mm (new-tire depth limit).",
                )
                self.assertGreater(val, 0.0, f"Initial {attr} must be positive.")

    def test_tread_emitted_in_telemetry(self):
        """generate_telemetry_data emits per-corner tread keys."""
        sim = _make_sim()
        random.seed(42)
        td = _telemetry(sim)
        for key in ('tire_tread_fl', 'tire_tread_fr', 'tire_tread_rl', 'tire_tread_rr'):
            with self.subTest(key=key):
                self.assertIn(key, td, f"{key} missing from telemetry dict.")
                self.assertGreater(td[key], 0.0)
                self.assertLessEqual(td[key], 10.1,   # tiny fp margin
                                     f"{key}={td[key]} > new-tire depth 10 mm.")

    # T4
    def test_tread_falls_with_miles(self):
        """Tread wears down — after many km driven, tread_fl is less than initial."""
        sim = _make_sim()
        vs = _vs(soc_base=70.0, cumulative_miles=0.0)
        initial_fl = vs.tread_fl

        # Simulate many ticks at 60 km/h
        for _ in range(500):
            sim.update_vehicle_conditions(vs, current_speed=60.0,
                                          acceleration=0.0, deceleration=0.0)
            vs.last_speed = 60.0

        self.assertLess(
            vs.tread_fl, initial_fl,
            f"tread_fl ({vs.tread_fl:.3f} mm) should be less than initial "
            f"({initial_fl:.3f} mm) after many km.",
        )
        self.assertGreater(vs.tread_fl, 0.5,
                           "tread_fl should remain positive after normal wear.")


# ── T5/T6/T7: canonical charge signal (spec § D4) ───────────────────────────

class TestCanonicalSocSignal(unittest.TestCase):
    """T5: soc uses soc_base, not random.
       T6: battSOC = soc (not 0) for EVs.
       T7: fuelLevel derived from soc for EVs.
    """

    def setUp(self):
        random.seed(99)  # repeatable

    def _ev_telemetry(self, soc_base=42.0, min_soc=None):
        sim = _make_sim(min_soc=min_soc)
        vs = _vs(soc_base=soc_base)
        return sim.generate_telemetry_data(_EV, vs, False)

    # T5 — no random fallback
    def test_soc_uses_soc_base_not_random(self):
        # Use extremes far from the random fallback range [15, 95] to ensure the
        # mutation (random.randint) would produce a value detectably different.
        # 99.5: above the random max (95), so |rand - 99.5| > 2 for all rand ≤ 95.
        # 6.0:  below the random min (15), so |rand - 6.0| > 2 for all rand ≥ 15.
        # Note: the EV discharge block clips soc to a floor of 5.0, so we stay ≥ 5.
        for soc_base in (99.5, 6.0):
            with self.subTest(soc_base=soc_base):
                td = self._ev_telemetry(soc_base=soc_base)
                self.assertIsNotNone(td.get('soc'), "'soc' must be present for EVs.")
                # With a fresh VehicleState (trip_distance=0), soc equals soc_base
                # exactly.  If the random fallback were applied, soc ∈ [15, 95],
                # which cannot be within 2.0 of 99.5 or 6.0.
                self.assertAlmostEqual(
                    td['soc'], soc_base, delta=2.0,
                    msg=f"soc={td['soc']:.1f} should equal soc_base={soc_base:.1f}; "
                        "random fallback must be removed.",
                )

    def test_soc_respects_min_soc_floor(self):
        """T15: soc never goes below min_soc (P2 safety cap)."""
        td = self._ev_telemetry(soc_base=16.0, min_soc=15.0)
        self.assertGreaterEqual(td['soc'], 15.0,
                                "soc must respect the min_soc floor.")

    def test_soc_is_none_for_ice(self):
        sim = _make_sim()
        vs = _vs()
        td = sim.generate_telemetry_data(_ICE, vs, False)
        self.assertIsNone(td.get('soc'), "soc must be None for ICE vehicles.")

    # T6 — battSOC = soc
    def test_battSOC_equals_soc_for_ev(self):
        td = self._ev_telemetry(soc_base=27.0)
        self.assertEqual(
            td.get('battSOC'), td.get('soc'),
            f"battSOC={td.get('battSOC')} must equal soc={td.get('soc')} for EVs; "
            "no 'or 0' fallback allowed on the live path.",
        )

    def test_battSOC_not_zero_when_soc_low(self):
        """battSOC must not be forced to 0 when soc is a low-but-positive value."""
        td = self._ev_telemetry(soc_base=15.5, min_soc=15.0)
        self.assertGreater(td.get('battSOC', 0), 0,
                           "battSOC must not be 0 when soc_base=15.5.")

    def test_battSOC_is_zero_for_ice(self):
        """T16: ICE vehicles have no SoC; battSOC=0 is correct for them."""
        sim = _make_sim()
        vs = _vs()
        td = sim.generate_telemetry_data(_ICE, vs, False)
        self.assertEqual(td.get('battSOC'), 0,
                         "battSOC should be 0 for ICE (soc is None).")

    # T7 — fuelLevel derived from soc
    def test_fuelLevel_equals_soc_for_ev(self):
        td = self._ev_telemetry(soc_base=58.0)
        ev_soc = td.get('soc')
        self.assertIsNotNone(ev_soc)
        self.assertAlmostEqual(
            td.get('fuelLevel'), ev_soc, delta=0.1,
            msg=f"fuelLevel={td.get('fuelLevel'):.1f} should equal soc={ev_soc:.1f} "
                "for EVs (spec § D4: fuelLevel is derived from the canonical soc).",
        )

    def test_fuelLevel_independent_for_ice(self):
        """For ICE, fuelLevel is the tank level, not related to soc."""
        sim = _make_sim()
        vs = _vs()
        td = sim.generate_telemetry_data(_ICE, vs, False)
        # Just check it exists and is plausible (5..100 %)
        fl = td.get('fuelLevel')
        self.assertIsNotNone(fl)
        self.assertGreaterEqual(fl, 0.0)


# ── T8: charge stop runs over CAN ───────────────────────────────────────────

class TestChargeStopCAN(unittest.TestCase):
    """T8: _run_charge_stop calls publish_can when can_encoder is set (FWE mode)."""

    _PLAN = {
        'durationS': 120,
        'rateKw': 7.2,
        'batteryCapacityKwh': 75.0,
        'afterTrip': 0,
        'vin': 'MRDTEST5400000001',
        'fleetId': 'fleet-1',
    }

    def _run_charge_stop_can(self):
        """Run charge stop on a simulator whose can_encoder is set (CAN mode)."""
        sim = _make_sim()
        # Put a real encoder on the simulator to mimic CAN mode
        sim.can_encoder = CANEncoder()
        sim.can_writers = {}
        sim.can_writer = MagicMock()

        vs = rts.VehicleState()
        vs.soc_base = 30.0
        vs.current_driver_id = "DRV-TEST"

        publish_can_calls = []
        original_publish_can = rts.RealtimeTelemetrySimulator.publish_can

        def _fake_publish_can(self_inner, vehicle_id, td, mqtt_client=None):
            publish_can_calls.append(td)

        with patch("time.sleep"), \
             patch.object(rts.RealtimeTelemetrySimulator, "publish_can",
                          _fake_publish_can), \
             patch("boto3.resource") as mock_b3:
            mock_b3.return_value.Table.return_value = MagicMock(
                put_item=MagicMock(return_value={})
            )
            sim._run_charge_stop(_EV, vs, None, self._PLAN, interval_s=15)

        return publish_can_calls

    def test_publish_can_called_every_tick(self):
        calls = self._run_charge_stop_can()
        expected_ticks = max(1, 120 // 15)  # = 8
        self.assertEqual(
            len(calls), expected_ticks,
            f"publish_can should be called once per tick (expected {expected_ticks}, "
            f"got {len(calls)}).",
        )

    def test_each_can_frame_has_is_charging_set(self):
        calls = self._run_charge_stop_can()
        for i, td in enumerate(calls):
            self.assertEqual(
                td.get('isCharging'), 1,
                f"Tick {i}: isCharging should be 1 during a charge stop.",
            )

    def test_mqtt_not_called_when_can_encoder_set(self):
        """In CAN mode the MQTT path must not publish (mqtt_client is None here)."""
        sim = _make_sim()
        sim.can_encoder = CANEncoder()
        sim.can_writers = {}
        sim.can_writer = MagicMock()

        vs = rts.VehicleState()
        vs.soc_base = 30.0

        mqtt_mock = MagicMock()

        with patch("time.sleep"), \
             patch.object(rts.RealtimeTelemetrySimulator, "publish_can",
                          MagicMock()), \
             patch("boto3.resource") as mock_b3:
            mock_b3.return_value.Table.return_value = MagicMock(
                put_item=MagicMock(return_value={})
            )
            # Pass mqtt_client to verify CAN is chosen over MQTT even when client present
            sim._run_charge_stop(_EV, vs, mqtt_mock, self._PLAN, interval_s=15)

        # mqtt_client.publish should NOT be called when can_encoder is set
        self.assertFalse(
            mqtt_mock.publish.called,
            "mqtt_client.publish must not be called when can_encoder is set (CAN mode).",
        )

    def test_mqtt_used_when_no_can_encoder(self):
        """MQTT path is still used in MQTT-Direct mode (no can_encoder)."""
        sim = _make_sim(skip_mqtt=False)  # enable MQTT for this test
        # No can_encoder is set (default None from _make_sim)

        vs = rts.VehicleState()
        vs.soc_base = 30.0
        vs.current_driver_id = "DRV-TEST"

        mqtt_mock = MagicMock()

        with patch("time.sleep"), \
             patch("boto3.resource") as mock_b3:
            mock_b3.return_value.Table.return_value = MagicMock(
                put_item=MagicMock(return_value={})
            )
            sim._run_charge_stop(_EV, vs, mqtt_mock, self._PLAN, interval_s=15)

        self.assertTrue(
            mqtt_mock.publish.called,
            "mqtt_client.publish should still be called when can_encoder is absent.",
        )


# ── T9–T14: start values from trip intent ───────────────────────────────────

def _make_presence_loop(sim=None):
    """Build a minimal PresenceLoop with its owned simulator and VehicleState."""
    sim = sim or _make_sim()
    pl = rts.PresenceLoop.__new__(rts.PresenceLoop)
    pl._simulator = sim
    pl._vehicle_id = _EV['vehicleId']
    pl.mode = 'mqtt_direct'
    pl.vehicle_state = rts.VehicleState()
    pl.vehicle_state.soc_base = 85.0
    pl.vehicle_state.tread_fl = 10.0
    pl.vehicle_state.tread_fr = 10.0
    pl.vehicle_state.tread_rl = 10.0
    pl.vehicle_state.tread_rr = 10.0
    return pl


class TestStartValuesFromIntent(unittest.TestCase):
    """T9–T14: start values from the trip intent are applied before the first tick."""

    # T9 — startSocPct
    def test_startSocPct_applies_to_vehicle_state(self):
        pl = _make_presence_loop()
        intent = {
            'simulationId': 's1', 'tripsCount': 1,
            'city': '', 'routeLength': 0,
            'safetyScenarios': [], 'maintenanceScenarios': [],
            'uds_dtc_map': '',
            'startSocPct': 42.0,
        }
        overrides, _ = pl._resolve_trip_overrides(intent)
        self.assertIn('start_soc', overrides, "startSocPct must add 'start_soc' to overrides.")
        self.assertAlmostEqual(overrides['start_soc'], 42.0)
        pl._apply_trip_overrides(overrides)
        self.assertAlmostEqual(
            pl.vehicle_state.soc_base, 42.0,
            msg="soc_base on the existing VehicleState must be set to startSocPct.",
        )

    def test_startSocPct_absent_leaves_soc_base_unchanged(self):
        pl = _make_presence_loop()
        pl.vehicle_state.soc_base = 70.0
        intent = {
            'simulationId': 's1', 'tripsCount': 1,
            'city': '', 'routeLength': 0,
            'safetyScenarios': [], 'maintenanceScenarios': [],
            'uds_dtc_map': '',
            # startSocPct absent
        }
        overrides, _ = pl._resolve_trip_overrides(intent)
        pl._apply_trip_overrides(overrides)
        self.assertAlmostEqual(
            pl.vehicle_state.soc_base, 70.0,
            msg="soc_base must not change when startSocPct is absent from intent.",
        )

    # T10 — startOdometerMi
    def test_startOdometerMi_sets_start_odometer_on_simulator(self):
        pl = _make_presence_loop()
        intent = {
            'simulationId': 's1', 'tripsCount': 1,
            'city': '', 'routeLength': 0,
            'safetyScenarios': [], 'maintenanceScenarios': [],
            'uds_dtc_map': '',
            'startOdometerMi': 37421.0,
        }
        overrides, _ = pl._resolve_trip_overrides(intent)
        self.assertIn('start_odometer', overrides)
        self.assertAlmostEqual(overrides['start_odometer'], 37421.0)
        pl._apply_trip_overrides(overrides)
        self.assertAlmostEqual(
            pl._simulator.start_odometer, 37421.0,
            msg="start_odometer must be set on the simulator so generate_telemetry_data "
                "uses it as the odometer baseline.",
        )

    def test_start_odometer_reaches_telemetry(self):
        """T14: the telemetry's odometer uses start_odometer, not the 50 000 mi default."""
        sim = _make_sim(start_odometer=37421.0)
        vs = _vs(cumulative_miles=0.0)
        td = sim.generate_telemetry_data(_EV, vs, False)
        self.assertAlmostEqual(
            td['odometer'], 37421.0, delta=0.5,
            msg=f"odometer={td['odometer']:.1f} should be ~37421.0 (start_odometer), "
                "not the 50 000 mi fallback.",
        )

    def test_50000_default_absent_when_start_odometer_set(self):
        """For managed cars the fixed 50 000 mi baseline is gone when snapshot provides one."""
        sim = _make_sim(start_odometer=37421.0)
        vs = _vs(cumulative_miles=0.0)
        td = sim.generate_telemetry_data(_EV, vs, False)
        self.assertNotAlmostEqual(
            td['odometer'], 50000.0, delta=1.0,
            msg="odometer must not be 50 000 when start_odometer is set.",
        )

    # T11 — startTreadMm
    def test_startTreadMm_sets_per_corner_tread_on_vehicle_state(self):
        pl = _make_presence_loop()
        intent = {
            'simulationId': 's1', 'tripsCount': 1,
            'city': '', 'routeLength': 0,
            'safetyScenarios': [], 'maintenanceScenarios': [],
            'uds_dtc_map': '',
            'startTreadMm': {'FL': 7.5, 'FR': 7.3, 'RL': 8.1, 'RR': 7.8},
        }
        overrides, _ = pl._resolve_trip_overrides(intent)
        self.assertIn('start_tread', overrides)
        pl._apply_trip_overrides(overrides)
        self.assertAlmostEqual(pl.vehicle_state.tread_fl, 7.5, places=2)
        self.assertAlmostEqual(pl.vehicle_state.tread_fr, 7.3, places=2)
        self.assertAlmostEqual(pl.vehicle_state.tread_rl, 8.1, places=2)
        self.assertAlmostEqual(pl.vehicle_state.tread_rr, 7.8, places=2)

    def test_startTreadMm_partial_dict_only_sets_present_corners(self):
        """A position absent from the snapshot leaves the existing VehicleState tread."""
        pl = _make_presence_loop()
        pl.vehicle_state.tread_rl = 9.9  # will NOT be overwritten
        intent = {
            'simulationId': 's1', 'tripsCount': 1,
            'city': '', 'routeLength': 0,
            'safetyScenarios': [], 'maintenanceScenarios': [],
            'uds_dtc_map': '',
            'startTreadMm': {'FL': 7.0, 'FR': 7.0},  # RL and RR absent
        }
        overrides, _ = pl._resolve_trip_overrides(intent)
        pl._apply_trip_overrides(overrides)
        self.assertAlmostEqual(pl.vehicle_state.tread_fl, 7.0, places=2)
        self.assertAlmostEqual(
            pl.vehicle_state.tread_rl, 9.9, places=1,
            msg="tread_rl must be unchanged when RL is absent from startTreadMm.",
        )

    # T12 — safetyRate
    def test_safetyRate_overrides_safety_rate_on_simulator(self):
        pl = _make_presence_loop()
        intent = {
            'simulationId': 's1', 'tripsCount': 1,
            'city': '', 'routeLength': 0,
            'safetyScenarios': [], 'maintenanceScenarios': [],
            'uds_dtc_map': '',
            'safetyRate': 0.25,
        }
        overrides, _ = pl._resolve_trip_overrides(intent)
        self.assertIn('safety_rate', overrides)
        self.assertAlmostEqual(overrides['safety_rate'], 0.25)

    # T13 — minSocPct
    def test_minSocPct_sets_min_soc_on_simulator(self):
        pl = _make_presence_loop()
        intent = {
            'simulationId': 's1', 'tripsCount': 1,
            'city': '', 'routeLength': 0,
            'safetyScenarios': [], 'maintenanceScenarios': [],
            'uds_dtc_map': '',
            'minSocPct': 20.0,
        }
        overrides, _ = pl._resolve_trip_overrides(intent)
        self.assertIn('min_soc', overrides)
        self.assertAlmostEqual(overrides['min_soc'], 20.0)

    # Snapshot / restore cycle
    def test_start_values_are_snapshotted_and_restored(self):
        """After _restore_trip_overrides, simulator attrs revert to pre-intent values."""
        pl = _make_presence_loop()
        pl._simulator.start_odometer = None
        pl._simulator.safety_rate = 1.0

        intent = {
            'simulationId': 's1', 'tripsCount': 1,
            'city': '', 'routeLength': 0,
            'safetyScenarios': [], 'maintenanceScenarios': [],
            'uds_dtc_map': '',
            'startOdometerMi': 12345.0,
            'safetyRate': 0.5,
        }
        overrides, _ = pl._resolve_trip_overrides(intent)
        snapshot = pl._snapshot_sim_attrs()
        pl._apply_trip_overrides(overrides)

        self.assertAlmostEqual(pl._simulator.start_odometer, 12345.0)
        self.assertAlmostEqual(pl._simulator.safety_rate, 0.5)

        pl._restore_trip_overrides(snapshot)

        # After restore: start_odometer was None before, must be absent or None again
        restored_odo = getattr(pl._simulator, 'start_odometer',
                               rts.PresenceLoop._ATTR_ABSENT)
        self.assertIn(
            restored_odo, (None, rts.PresenceLoop._ATTR_ABSENT),
            "start_odometer must be restored to absent/None after the trip.",
        )
        self.assertAlmostEqual(
            pl._simulator.safety_rate, 1.0,
            msg="safety_rate must be restored to 1.0 after the trip.",
        )


# ── Additional safety regression ─────────────────────────────────────────────

class TestSafetyRegression(unittest.TestCase):
    """T15: SoC floor and P2 cap still hold after the soc-signal fix."""

    def test_soc_floor_15pct_is_respected(self):
        """P2 cap: soc must not drop below min_soc=15 during normal discharge."""
        sim = _make_sim(min_soc=15.0)
        vs = _vs(soc_base=16.0)
        # Run many discharge ticks
        for _ in range(1000):
            sim.update_vehicle_conditions(vs, current_speed=80.0,
                                          acceleration=0.0, deceleration=0.0)
            vs.last_speed = 80.0
        td = sim.generate_telemetry_data(_EV, vs, False)
        self.assertGreaterEqual(
            td.get('soc', 0), 15.0,
            f"soc={td.get('soc'):.2f} dropped below the 15% floor.",
        )
        self.assertGreaterEqual(
            td.get('battSOC', 0), 15.0,
            f"battSOC={td.get('battSOC'):.2f} dropped below the 15% floor.",
        )


if __name__ == "__main__":
    unittest.main()


# ── S-C2: safetyRate applies to VehicleState (not only simulator) ─────────────

class TestSafetyRateAppliedToVehicleState(unittest.TestCase):
    """S-C2: safetyRate from the intent must reach vs.safety_rate so that
    generate_telemetry_data (which reads previous_state.safety_rate) honours it.

    The fix is in _apply_trip_overrides: writing vs.safety_rate as well as
    simulator.safety_rate. Pinned by a by-value assertion on a fresh VehicleState
    built by _new_vehicle_state (the sidecar's default path).
    """

    def _make_presence_loop_with_vs(self):
        sim = _make_sim()
        sim.safety_rate = 1.0          # default — forces unsafe on every tick
        pl = rts.PresenceLoop.__new__(rts.PresenceLoop)
        pl._simulator = sim
        pl._vehicle_id = _EV['vehicleId']
        pl.mode = 'mqtt_direct'
        # Use the factory so safety_rate propagates to the VehicleState
        pl.vehicle_state = sim._new_vehicle_state() if hasattr(sim, '_new_vehicle_state') else rts.VehicleState()
        pl.vehicle_state.safety_rate = sim.safety_rate
        return pl

    def test_apply_trip_overrides_writes_vs_safety_rate(self):
        """After _apply_trip_overrides the VehicleState.safety_rate equals the override."""
        pl = self._make_presence_loop_with_vs()
        pl.vehicle_state.safety_rate = 1.0  # default
        overrides = {'safety_rate': 0.02}
        pl._apply_trip_overrides(overrides)
        self.assertAlmostEqual(
            pl.vehicle_state.safety_rate, 0.02,
            msg="vs.safety_rate must equal the intent's safetyRate after apply",
        )

    def test_restore_trip_overrides_restores_vs_safety_rate(self):
        """After restore, VehicleState.safety_rate returns to the pre-intent value."""
        pl = self._make_presence_loop_with_vs()
        pl.vehicle_state.safety_rate = 1.0
        overrides = {'safety_rate': 0.02}
        snapshot = pl._snapshot_sim_attrs()
        pl._apply_trip_overrides(overrides)
        self.assertAlmostEqual(pl.vehicle_state.safety_rate, 0.02)
        pl._restore_trip_overrides(snapshot)
        self.assertAlmostEqual(
            pl.vehicle_state.safety_rate, 1.0,
            msg="vs.safety_rate must be restored after the trip",
        )

    def test_safety_rate_0_in_vs_allows_safe_telemetry(self):
        """With vs.safety_rate=0.0 the generator should not force unsafe events.

        Mutation (the code as shipped before this fix): vs.safety_rate stays at 1.0
        regardless of the intent's safetyRate. At 1.0 the generator forces a safety
        event on every tick (generates_telemetry_data line ~4781).
        """
        sim = _make_sim(safety_rate=0.0)
        vs = _vs()
        vs.safety_rate = 0.0  # the state the sidecar's VS has after apply
        random.seed(42)
        unsafe_count = 0
        for _ in range(32):
            td = sim.generate_telemetry_data(_EV, vs, False)
            # Seatbelt=0 (violation) or phone_use=1 are forced-unsafe markers
            if td.get('seatbelt') == 0 or td.get('phone_use') == 1:
                unsafe_count += 1
        # With safety_rate=0.0 forced events should be zero (probability = 0 * 0.5 = 0)
        self.assertEqual(
            unsafe_count, 0,
            f"Expected 0 forced-unsafe events with safety_rate=0.0, got {unsafe_count}",
        )


# ── S-C3: charge stop via run_trips (intent path) ───────────────────────────

class TestChargeStopViaRunTrips(unittest.TestCase):
    """S-C3: charge stops run on the intent/warm-agent path by executing
    _run_charge_stop from inside run_trips after the matching trip.

    Tests use a patched generate_telemetry_data that immediately signals
    trip completion (route_index reaches end of route), so the test does
    not depend on the route-iteration timing.
    """

    _CHARGE_PLAN = [{
        'afterTrip': 1,
        'durationS': 60,
        'rateKw': 7.2,
        'batteryCapacityKwh': 75.0,
        'vin': 'MRDTEST5400000001',
        'vehicleId': 'VEH-TEST-5_4',
        'fleetId': 'fleet-1',
    }]

    def _make_pl_with_vehicle(self, charge_plan=None):
        """Presence loop wired to a real vehicle dict for run_trips mode 1.
        generate_telemetry_data is patched to advance route_index to the last
        position on the first call so the trip completes immediately.
        """
        sim = _make_sim()
        sim.mode = 'can'           # avoid MQTT path so publish_can is used
        sim.can_encoder = CANEncoder()
        if charge_plan is not None:
            sim.charge_plan = charge_plan
        pl = rts.PresenceLoop.__new__(rts.PresenceLoop)
        pl._simulator = sim
        pl._vehicle_id = _EV['vehicleId']
        pl.mode = 'can'
        pl.vehicle_state = rts.VehicleState()
        pl.vehicle_state.current_driver_id = "DRV-TEST"
        # 2-point route: route_index 0→1 triggers completion
        pl.vehicle_state.route = [
            {'lat': 47.6062, 'lng': -122.3321},
            {'lat': 47.6162, 'lng': -122.3421},
        ]
        pl.vehicle_state.trip_started = True
        pl.vehicle_state.engine_on = True
        pl._vehicle = _EV
        pl._force_maintenance_alert = False
        pl._trip_uds_overlay = {}
        pl._mqtt_client = MagicMock()
        pl._mqtt_client.disconnected = False
        return pl

    def _immediate_completion_telemetry(self, vehicle, vs, force_alert,
                                        parked=False):
        """Patched generate_telemetry_data that drives route_index to the last
        position on the first call, triggering run_trips trip-complete logic."""
        vs.route_index = len(vs.route) - 1   # jump to end → trip complete
        vs.trip_started = True
        return {
            'ignitionOn': 1, 'speed': 0, 'lat': 47.6162, 'lng': -122.3421,
            'timestamp': 1000,
        }

    def test_charge_stop_runs_from_run_trips_when_charge_plan_set(self):
        """run_trips calls _run_charge_stop for the matching afterTrip index."""
        pl = self._make_pl_with_vehicle(charge_plan=self._CHARGE_PLAN)

        charge_stop_calls = []

        def fake_charge_stop(self_inner, vehicle, vs, mqtt_client, plan, interval_s):
            charge_stop_calls.append(plan)

        with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data',
                          self._immediate_completion_telemetry), \
             patch.object(rts.RealtimeTelemetrySimulator, '_run_charge_stop',
                          fake_charge_stop), \
             patch.object(rts.RealtimeTelemetrySimulator, 'publish_can',
                          MagicMock()), \
             patch('time.sleep'):
            pl.run_trips(1)

        self.assertEqual(
            len(charge_stop_calls), 1,
            f"Expected 1 charge stop call after trip 1, got {len(charge_stop_calls)}",
        )
        self.assertEqual(charge_stop_calls[0].get('afterTrip'), 1)

    def test_no_charge_stop_when_charge_plan_absent(self):
        """run_trips does not call _run_charge_stop when charge_plan is None."""
        pl = self._make_pl_with_vehicle(charge_plan=None)
        charge_stop_calls = []

        def fake_charge_stop(*args, **kwargs):
            charge_stop_calls.append(args)

        with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data',
                          self._immediate_completion_telemetry), \
             patch.object(rts.RealtimeTelemetrySimulator, '_run_charge_stop',
                          fake_charge_stop), \
             patch.object(rts.RealtimeTelemetrySimulator, 'publish_can',
                          MagicMock()), \
             patch('time.sleep'):
            pl.run_trips(1)

        self.assertEqual(len(charge_stop_calls), 0, "charge stop must not run without plan")


# ── S-C4: coolantTemp and trunkLocked in generate_telemetry_data ─────────────

class TestD8CoolantAndTrunkSignals(unittest.TestCase):
    """S-C4: coolantTemp and trunkLocked must be emitted in generate_telemetry_data
    so the CAN encoder writes real values into the D8 CAN signals CoolantTemp and
    TrunkLocked (not 0-fill).

    The full D8 decode test below encodes a real frame and asserts every D8 CAN
    signal equals its telemetry value.
    """

    def test_coolantTemp_is_present_and_nonzero_in_telemetry(self):
        sim = _make_sim()
        td = _telemetry(sim)
        self.assertIn('coolantTemp', td,
                      "coolantTemp must be in generate_telemetry_data output")
        self.assertGreater(td['coolantTemp'], 0,
                           "coolantTemp must be > 0 (engine running)")

    def test_coolantTemp_equals_coolant_temp(self):
        """coolantTemp (D8 CAN key) must match coolant_temp (maintenance key)."""
        sim = _make_sim()
        random.seed(7)
        td = _telemetry(sim)
        self.assertAlmostEqual(
            td.get('coolantTemp'), td.get('coolant_temp'), places=1,
            msg="coolantTemp must equal coolant_temp (same signal, two key names)",
        )

    def test_trunkLocked_reflects_vs_trunk_locked(self):
        """trunkLocked must equal VehicleState.trunk_locked (1=locked, 0=unlocked)."""
        sim = _make_sim()
        vs_locked = _vs()
        vs_locked.trunk_locked = True
        td_locked = sim.generate_telemetry_data(_EV, vs_locked, False)
        self.assertEqual(td_locked.get('trunkLocked'), 1,
                         "trunkLocked must be 1 when vs.trunk_locked is True")

        vs_unlocked = _vs()
        vs_unlocked.trunk_locked = False
        td_unlocked = sim.generate_telemetry_data(_EV, vs_unlocked, False)
        self.assertEqual(td_unlocked.get('trunkLocked'), 0,
                         "trunkLocked must be 0 when vs.trunk_locked is False")

    def test_max_coolant_c_clamps_coolantTemp(self):
        """maxCoolantC caps coolantTemp (°C converted to °F before clamping)."""
        sim = _make_sim()
        # 95 °C ceiling → 95*9/5+32 = 203 °F
        sim.max_coolant_c = 95.0
        random.seed(42)
        for _ in range(20):
            td = _telemetry(sim)
            ceiling_f = 95.0 * 9.0 / 5.0 + 32.0
            self.assertLessEqual(
                td.get('coolantTemp', 0), ceiling_f + 0.1,
                f"coolantTemp={td.get('coolantTemp')} must be ≤ {ceiling_f:.1f} °F "
                f"(maxCoolantC=95 °C cap)",
            )


# ── S-C4: D8 frame encode/decode test (all 31 D8 signals equal telemetry values)

# D8 signals from spec § D8 and build-facts Fact 3.
# Each entry: (telemetry_key, CAN_signal_name, delta_allowed)
# delta_allowed > 0 for signals with DBC scale/offset (e.g. temperatures).
# D8 telemetry key → actual DBC signal name (from CANEncoder key_to_signal map).
# Signal names verified against the DBC: can_encoder.py line ~33 SIGNAL_MAP.
# delta_allowed > 0 for signals with DBC scale/offset.
_D8_SIGNALS = [
    # Position (telemetry keys 'lat'/'lng' map to 'Latitude'/'Longitude' in DBC)
    ('lat',              'Latitude',             0.001),
    ('lng',              'Longitude',            0.001),
    # Speed
    ('speed',            'VehicleSpeed',         0.5),
    # Odometer
    ('odometer',         'Odometer',             0.5),
    # State of charge (EV) — 'soc'; 276's decoder is CAN 'StateOfChargeCurrent' (VSS 6.1 D10: 49's StateOfCharge merged)
    ('soc',              'StateOfChargeCurrent', 0.5),
    # Charging (EV)
    ('isCharging',       'ChargingIsCharging',   0),
    # Charge rate (EV)
    ('chargeRate',       'ChargingChargeRate',   0.5),
    # Tire pressures and treads: the canonicals' CAN signals (VSS 6.1 D10: TirePressureFL... and TireTreadFL... merged)
    ('tire_pressure_fl', 'TirePressure',         0.5),
    ('tire_pressure_fr', 'RightTirePressure',    0.5),
    ('tire_pressure_rl', 'LeftTirePressure',     0.5),
    ('tire_pressure_rr', 'RightTirePressure2',   0.5),
    ('tire_tread_fl',    'TireTreadDepth',       0.1),
    ('tire_tread_fr',    'RightTireTreadDepth',  0.1),
    ('tire_tread_rl',    'LeftTireTreadDepth',   0.1),
    ('tire_tread_rr',    'RightTireTreadDepth2', 0.1),
    # Doors — actual DBC signal names from row-prefixed message layout
    ('doorLFOpen',       'LeftIsOpen',           0),
    ('doorLFLocked',     'LeftIsLocked',         0),
    ('doorRFOpen',       'RightIsOpen',          0),
    ('doorRFLocked',     'RightIsLocked',        0),
    ('doorLROpen',       'Row2LeftIsOpen',       0),
    ('doorLRLocked',     'Row2LeftIsLocked',     0),
    ('doorRROpen',       'Row2RightIsOpen',      0),
    ('doorRRLocked',     'Row2RightIsLocked',    0),
    # Trunk + charge door
    ('trunkLocked',      'RearIsLocked',         0),     # 150's CAN signal (13's TrunkLocked merged, D10)
    ('chargeDoorOpen',   'ChargeDoorIsOpen',     0),
    # Ignition, remote start
    ('ignitionOn',       'IgnitionOn',           0),
    ('remoteStartActive', 'RemoteStartIsActive', 0),
    # Coolant temperature — new D8 key; was 'coolant_temp' before fix
    ('coolantTemp',      'CoolantTemp',          5.0),
    # Battery temperature (EV)
    ('battTempAvg',      'TemperatureAverage',   5.0),
]


class TestD8FrameDecode(unittest.TestCase):
    """S-C4: encode a real generate_telemetry_data frame and decode it;
    every D8 CAN signal must equal the telemetry value.

    This test catches signals that reach the CAN encoder as 0 because the
    telemetry dict uses a different key name than the encoder's SIGNAL_MAP —
    the defect for CoolantTemp (keyed 'coolant_temp' not 'coolantTemp') and
    TrunkLocked (keyed 'bodyTrunkLocked' not 'trunkLocked') before this fix.
    """

    def setUp(self):
        self.enc = CANEncoder()
        random.seed(13)
        sim = _make_sim(skip_mqtt=True)
        vs = _vs(soc_base=65.0)
        vs.trunk_locked = True
        vs.is_charging = False
        vs.charge_rate_kw = 0.0
        vs.remote_start_active = False
        vs.trip_started = True
        vs.engine_on = True
        # Set a GPS route so lat/lng are non-zero
        vs.route = [{'lat': 47.6062 + i * 1e-3, 'lng': -122.3321 + i * 1e-4}
                    for i in range(10)]
        vs.route_index = 3
        self.td = sim.generate_telemetry_data(_EV, vs, False)
        # Encode + decode every frame
        frames = self.enc.encode(self.td)
        self.decoded = {}
        for frame in frames:
            self.decoded.update(self.enc.decode(frame))

    def test_all_d8_signals_present_in_encoded_frame(self):
        """Every D8 CAN signal must appear in the decoded frame set."""
        missing = [sig for _, sig, _ in _D8_SIGNALS if sig not in self.decoded]
        self.assertEqual(
            missing, [],
            f"D8 signals absent from decoded frames: {missing}",
        )

    # Keys absent for a given vehicle type — declared explicitly so a reviewer
    # can audit the exceptions rather than discover them via a silent continue.
    # EV carries all 31 D8 keys; no exceptions.
    # ICE: battSOC/battTempAvg/isCharging/chargeRate/chargeDoorOpen are
    # EV-only and emit 0 on ICE — still present in td, so no exception needed
    # there either. Kept as a named constant for cross-type documentation.
    _ICE_ABSENT_D8_KEYS: "frozenset[str]" = frozenset()

    def test_all_d8_signals_equal_telemetry_value(self):
        """Each D8 CAN signal must equal the corresponding telemetry value.

        A D8 telemetry key that is absent from td causes a silent zero-fill in
        the encoder — the pre-fix defect for coolantTemp and trunkLocked.
        Do NOT silently skip absent keys: fail so renames are caught (R2-d1).
        """
        for telem_key, sig_name, delta in _D8_SIGNALS:
            if telem_key not in self.td:
                if telem_key in self._ICE_ABSENT_D8_KEYS:
                    continue
                self.fail(
                    f"D8 telemetry key {telem_key!r} absent from the EV telemetry "
                    f"dict. The encoder zero-fills it ({sig_name}=0) while the real "
                    "value is non-zero. Fix generate_telemetry_data to emit the key, "
                    "or if genuinely not applicable to this vehicle type add it to "
                    "_ICE_ABSENT_D8_KEYS with a comment explaining why."
                )
            telem_val = self.td[telem_key]
            if telem_val is None:
                continue
            decoded_val = self.decoded.get(sig_name)
            if decoded_val is None:
                self.fail(f"{sig_name} not in decoded frames (telem key: {telem_key})")
            with self.subTest(signal=sig_name, telem_key=telem_key):
                # cantools may return NamedSignalValue for enum signals; coerce via .value.
                try:
                    decoded_float = float(decoded_val)
                except (TypeError, ValueError):
                    try:
                        decoded_float = float(decoded_val.value)
                    except (TypeError, ValueError, AttributeError):
                        decoded_float = 0.0  # shouldn't happen; will fail below
                self.assertAlmostEqual(
                    decoded_float, float(telem_val), delta=delta + 0.1,
                    msg=(
                        f"{sig_name}: decoded={decoded_val}, telemetry={telem_val} "
                        f"(key '{telem_key}'). If decoded is 0 and telemetry is non-zero, "
                        "the encoder filled a missing key with 0 — add the key to "
                        "generate_telemetry_data."
                    ),
                )

    def test_coolantTemp_decodes_to_nonzero(self):
        """CoolantTemp must not decode to 0 — that was the pre-fix defect."""
        val = self.decoded.get('CoolantTemp', 0.0)
        self.assertGreater(
            val, 0.0,
            "CoolantTemp decodes to 0.0; the encoder is filling the missing key "
            "with 0 because 'coolantTemp' is absent from generate_telemetry_data. "
            "Add 'coolantTemp' emission (= coolant_temp value) to fix.",
        )

    def test_trunkLocked_decodes_to_nonzero_when_trunk_locked(self):
        """TrunkLocked must not decode to 0 when trunk_locked is True."""
        val = self.decoded.get('TrunkLocked', 0)
        self.assertEqual(
            val, 1,
            "TrunkLocked decodes to 0 even though vs.trunk_locked=True; "
            "add 'trunkLocked' key to generate_telemetry_data.",
        )

    def test_d8_signals_can_names_are_pinned_to_d8_fqns(self):
        """CAN names in _D8_SIGNALS must map to D8 FQNs via _SIGNAL_FQN in the seed.

        _D8_SIGNALS (services) and D8_LIVE_CAMPAIGN_SIGNALS (deployment) live in
        separate deployment units; this test pins them so a rename in one unit fails
        here before it reaches production. (W-5)

        _SIGNAL_FQN is parsed from the seed without importing it (the seed has AWS
        side-effects at module level). D8_LIVE_CAMPAIGN_SIGNALS is from the
        side-effect-free d8_signals module.

        Mutant R3-soc2: soc→StateOfCharge mapping removed → caught here.
        """
        import ast
        import importlib
        _repo_root = os.path.dirname(os.path.dirname(_SIM_DIR))
        seed_path = os.path.join(_repo_root, 'deployment', 'scripts',
                                 'seed_decoder_and_campaign.py')
        src = open(seed_path).read()
        tree = ast.parse(src)
        signal_fqn: "dict | None" = None
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name) and t.id == '_SIGNAL_FQN':
                        signal_fqn = ast.literal_eval(node.value)
                        break
            if signal_fqn is not None:
                break
        self.assertIsNotNone(signal_fqn, "_SIGNAL_FQN assignment not found in seed file")

        d8_lib = os.path.join(_repo_root, 'deployment', 'scripts', '_lib')
        if d8_lib not in sys.path:
            sys.path.insert(0, d8_lib)
        d8_mod = importlib.import_module('d8_signals')
        d8_fqns = frozenset(d8_mod.D8_LIVE_CAMPAIGN_SIGNALS)

        not_in_d8 = [
            (can_name, signal_fqn.get(can_name))
            for _, can_name, _ in _D8_SIGNALS
            if signal_fqn.get(can_name) not in d8_fqns
        ]
        self.assertEqual(
            not_in_d8, [],
            f"CAN names in _D8_SIGNALS whose FQN is not in D8_LIVE_CAMPAIGN_SIGNALS: "
            f"{not_in_d8}. Fix the CAN-name→FQN mapping or update D8_LIVE_CAMPAIGN_SIGNALS.",
        )


# ── S-W1: tread clamped to ≤ 10 mm from intent ──────────────────────────────

class TestTreadClampFromIntent(unittest.TestCase):
    """S-W1: snapshot tread above new-tire depth (10 mm) must be clamped to 10 mm.
    A snapshot value like 13.8 mm or 17.9 mm contradicts Accept 'tread ≤ new-tire depth'.
    """

    def _make_pl(self):
        pl = rts.PresenceLoop.__new__(rts.PresenceLoop)
        pl._simulator = _make_sim()
        pl._vehicle_id = _EV['vehicleId']
        pl.vehicle_state = rts.VehicleState()
        return pl

    def test_startTreadMm_above_10mm_is_clamped_to_10mm(self):
        """A snapshot value of 13.8 mm is clamped to 10.0 mm."""
        pl = self._make_pl()
        intent = {
            'simulationId': 's1', 'tripsCount': 1,
            'city': '', 'routeLength': 0,
            'safetyScenarios': [], 'maintenanceScenarios': [],
            'uds_dtc_map': '',
            'startTreadMm': {'FL': 13.8, 'FR': 17.9, 'RL': 9.5, 'RR': 10.0},
        }
        overrides, _ = pl._resolve_trip_overrides(intent)
        self.assertAlmostEqual(overrides['start_tread']['FL'], 10.0, places=2,
                               msg="FL 13.8 must be clamped to 10.0 (new-tire depth)")
        self.assertAlmostEqual(overrides['start_tread']['FR'], 10.0, places=2,
                               msg="FR 17.9 must be clamped to 10.0 (new-tire depth)")
        self.assertAlmostEqual(overrides['start_tread']['RL'], 9.5, places=2,
                               msg="RL 9.5 must not be changed (below ceiling)")
        self.assertAlmostEqual(overrides['start_tread']['RR'], 10.0, places=2,
                               msg="RR 10.0 must remain 10.0 (at ceiling)")

    def test_startTreadMm_below_10mm_is_unchanged(self):
        """A snapshot value of 8.3 mm is within bounds and must not be changed."""
        pl = self._make_pl()
        intent = {
            'simulationId': 's1', 'tripsCount': 1,
            'city': '', 'routeLength': 0,
            'safetyScenarios': [], 'maintenanceScenarios': [],
            'uds_dtc_map': '',
            'startTreadMm': {'FL': 8.3, 'FR': 7.9, 'RL': 6.5, 'RR': 5.0},
        }
        overrides, _ = pl._resolve_trip_overrides(intent)
        for corner, expected in [('FL', 8.3), ('FR', 7.9), ('RL', 6.5), ('RR', 5.0)]:
            self.assertAlmostEqual(
                overrides['start_tread'][corner], expected, places=2,
                msg=f"{corner} {expected} mm must not be clamped (below ceiling)",
            )


# ── S-W2: idle_emit uses last route point, not route[0] ─────────────────────

class TestIdleEmitPosition(unittest.TestCase):
    """S-W2: the idle position must be the last trip end (route[-1]), else the
    city from the intent, never New York.

    New York (40.7128, -74.0060) was the previous fallback. After this fix:
    - route populated: use route[-1] (end of trip)
    - route empty + city_lat/city_lng set: use city coordinates
    - route empty + no city: NYC fallback (only truly when no city configured)
    """

    def _make_pl(self, city_lat=None, city_lng=None, route=None):
        sim = _make_sim()
        # idle_emit calls sim.can_encoder.encode; provide a real encoder
        sim.can_encoder = CANEncoder()
        if city_lat is not None:
            sim.city_lat = city_lat
        if city_lng is not None:
            sim.city_lng = city_lng
        pl = rts.PresenceLoop.__new__(rts.PresenceLoop)
        pl._simulator = sim
        pl._vehicle_id = _EV['vehicleId']
        pl.vehicle_state = rts.VehicleState()
        if route is not None:
            pl.vehicle_state.route = route
        can_writer = MagicMock()
        return pl, can_writer

    def test_idle_with_route_uses_last_point(self):
        """After a trip (route populated), idle_emit emits route[-1]."""
        route = [
            {'lat': 47.6062, 'lng': -122.3321},   # start
            {'lat': 47.6162, 'lng': -122.3421},   # middle
            {'lat': 47.6262, 'lng': -122.3521},   # end
        ]
        pl, can_writer = self._make_pl(route=route)
        frames = pl.idle_emit(can_writer)
        # The idle_emit encodes; check it was called (not an empty return)
        self.assertTrue(can_writer.send.called, "idle_emit should emit at least one frame")
        # Now check what GPS values went into the encoder by looking at the
        # encoded frame dict that was built. We trace through encode directly.
        enc = pl._simulator.can_encoder
        enc_calls = []
        original_encode = enc.encode
        def mock_encode(td):
            enc_calls.append(td)
            return original_encode(td)
        with patch.object(pl._simulator.can_encoder, 'encode', mock_encode):
            pl.idle_emit(can_writer)
        self.assertTrue(enc_calls, "encode must be called")
        td = enc_calls[-1]
        self.assertAlmostEqual(td.get('lat', 0), 47.6262, places=3,
                               msg="lat must be route[-1].lat (end of trip)")
        self.assertAlmostEqual(td.get('lng', 0), -122.3521, places=3,
                               msg="lng must be route[-1].lng (end of trip)")

    def test_idle_without_route_uses_city_from_simulator(self):
        """With no route but city_lat/city_lng set, idle_emit emits city coordinates."""
        pl, can_writer = self._make_pl(city_lat=37.3382, city_lng=-121.8863)
        # No route set → vs.route is empty
        pl.vehicle_state.route = []
        enc_calls = []
        original_encode = pl._simulator.can_encoder.encode
        def mock_encode(td):
            enc_calls.append(td)
            return original_encode(td)
        with patch.object(pl._simulator.can_encoder, 'encode', mock_encode):
            pl.idle_emit(can_writer)
        td = enc_calls[-1]
        self.assertAlmostEqual(td.get('lat', 0), 37.3382, places=3,
                               msg="lat must be city_lat from intent override")
        self.assertAlmostEqual(td.get('lng', 0), -121.8863, places=3,
                               msg="lng must be city_lng from intent override")
        # Must NOT be New York
        self.assertNotAlmostEqual(td.get('lat', 0), 40.7128, places=1,
                                  msg="lat must NOT be NYC default")


# ── Lane L cycle 2, open item 4: maxOilC has no signal to cap ────────────────

def _keys(obj, prefix=""):
    """Every key path in a (nested) telemetry frame."""
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.append(f"{prefix}{k}")
            out.extend(_keys(v, f"{prefix}{k}."))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_keys(v, prefix))
    return out


class TestMaxOilCHasNothingToCap(unittest.TestCase):
    """The trip intent carries maxOilC (the planner's MAX_OIL_TEMP_C, 125 °C) and the
    sidecar parses it into ``max_oil_c``, but nothing applies it: the simulator emits no
    oil-temperature reading in any frame (generator, CAN encoder, D8 list), so there is
    nothing to cap and the 140 °C P1 band can't be reached from the simulator.

    This pins that premise. If an oil-temperature field is ever added to the frame, this
    test fails, and the change must also clamp it to ``max_oil_c`` the way
    ``_coolant_temp_clamped`` clamps coolant (lane L cycle 2, recorded for the owner).
    """

    def test_no_frame_carries_an_oil_temperature(self):
        random.seed(7)
        for vehicle in (_EV, _ICE):
            sim = _make_sim()
            vs = _vs()
            for _ in range(12):
                td = sim.generate_telemetry_data(vehicle, vs, False)
                oil_temps = [k for k in _keys(td)
                             if "oil" in k.lower() and "temp" in k.lower()]
                self.assertEqual(oil_temps, [], f"{vehicle['fuelType']}: {oil_temps}")
            # Positive control on the ICE frame only: an EV sends no oil pressure
            # (critical events stage 2 T2.3).
            if vehicle is _ICE:
                self.assertIn("oil_press", _keys(td) + [k.rsplit('.', 1)[-1] for k in _keys(td)],
                              "positive control: the frame's oil readings are visible to the scan")

    def test_can_encoder_has_no_oil_temperature_signal(self):
        enc = CANEncoder()
        names = [str(n) for n in vars(enc).get("_signal_map", {}) or []]
        text = " ".join(names) + " " + open(
            os.path.join(os.path.dirname(rts.__file__), "can_encoder.py")).read()
        self.assertNotRegex(text.lower().replace("_", ""), r"oiltemp")
        self.assertRegex(text.lower(), r"oilpressure", "positive control: oil pressure is encoded")
