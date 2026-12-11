"""Simulated powertrain is stable per vehicle, and the tire alert carries no brake DTC.

Issue: issues/2026-10-05-sim-healthy-trip-faults-residual/
"""
import os
import random
import subprocess
import sys
import unittest
import zlib
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

import realtime_telemetry_simulator as rts  # noqa: E402


class VehicleIsEv(unittest.TestCase):
    def test_registry_fuel_type_decides(self):
        self.assertTrue(rts.vehicle_is_ev({"vehicleId": "A", "fuelType": "electric"}))
        self.assertTrue(rts.vehicle_is_ev({"vehicleId": "A", "fuelType": "EV"}))
        self.assertFalse(rts.vehicle_is_ev({"vehicleId": "A", "fuelType": "hybrid"}))
        self.assertFalse(rts.vehicle_is_ev({"vehicleId": "A", "fuelType": "gasoline"}))

    def test_registry_hybrid_that_hashes_to_ev_is_classified_correctly(self):
        """VEH-TEST-0008 (crc32%10=1) and MRDN0000000000009 (crc32%10=2) are hybrids
        whose crc32 < 3 — without fuelType they would be simulated as EVs (live
        evidence 2026-10-06). This is the regression guard for issue
        2026-10-06-sim-powertrain-chosen-by-hash. VEH-TEST-0008 is a test-only id
        whose VIN is MRDN0000000000008.

        Mutation: drop fuelType from the dict → should flip to True (fails the test).
        """
        for vid in ("VEH-TEST-0008", "MRDN0000000000009"):
            # Confirm these IDs hash to EV without fuelType (the broken state).
            self.assertTrue(
                zlib.crc32(vid.encode()) % 10 < 3,
                f"{vid} must hash to EV to be the regression case",
            )
            # With the registry fuelType present they must NOT be EVs.
            self.assertFalse(
                rts.vehicle_is_ev({"vehicleId": vid, "fuelType": "hybrid"}),
                f"{vid} with fuelType='hybrid' must not be classified as EV",
            )

    def test_without_fuel_type_a_stable_hash_decides(self):
        for vid in ("MRDN0000000000015", "MRDN0000000000001", "MRDN0000000000003", "VEH-X"):
            self.assertEqual(rts.vehicle_is_ev({"vehicleId": vid}),
                             zlib.crc32(vid.encode()) % 10 < 3, vid)

    def test_same_answer_in_processes_with_different_string_hash_seeds(self):
        """The old hash(vehicle_id) changed with PYTHONHASHSEED, i.e. per process."""
        code = ("import sys; sys.path.insert(0, %r); import realtime_telemetry_simulator as r; "
                "print(''.join('1' if r.vehicle_is_ev({'vehicleId': 'VEH-%%04d' %% i}) else '0' "
                "for i in range(40)))") % _SIM_DIR
        outs = set()
        for seed in ("1", "2", "3"):
            env = {**os.environ, "PYTHONHASHSEED": seed, "AWS_DEFAULT_REGION": "us-west-2"}
            r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            outs.add(r.stdout.strip().splitlines()[-1])
        self.assertEqual(len(outs), 1, outs)
        self.assertIn("1", outs.pop(), "some vehicles must still be EVs")


class TelemetryUsesTheStablePowertrain(unittest.TestCase):
    def test_hybrid_sends_healthy_turbo_whatever_the_process_hash_says(self):
        """MRDN0000000000015 (hybrid) raised P0299 with turbo 0 on 2026-10-02: simulated as an EV."""
        from test_healthy_trip_baseline import _make_simulator, TURBO_UNDERBOOST_PSI
        random.seed(20261005)
        sim = _make_simulator()
        vs = rts.VehicleState()
        vs.current_driver_id = "DRV-TEST-1"
        vehicle = {"vehicleId": "VEH-TEST-HYBRID", "fuelType": "hybrid", "mileage": 1000,
                   "location": {"latitude": 33.749, "longitude": -84.388}}
        on = []
        with patch.object(rts, "hash", create=True, new=lambda _v: 1):  # "EV" by the old rule
            for _ in range(60):
                t = sim.generate_telemetry_data(vehicle, vs, False)
                if t.get("ignitionOn"):
                    on.append(t)
        self.assertGreaterEqual(len(on), 20)
        for t in on:
            self.assertIn("turbo_boost", t)
            self.assertGreaterEqual(t["turbo_boost"], TURBO_UNDERBOOST_PSI)
            self.assertGreaterEqual(t["turboBoost"], TURBO_UNDERBOOST_PSI)


class EveryEvFieldFollowsVehicleIsEv(unittest.TestCase):
    """Review cycle 1 W1: six fields still used hash(vehicle_id), so one message said both."""

    def _messages(self, vehicle, old_hash):
        from test_healthy_trip_baseline import _make_simulator
        random.seed(20261005)
        sim = _make_simulator()
        vs = rts.VehicleState()
        vs.current_driver_id = "DRV-TEST-1"
        with patch.object(rts, "hash", create=True, new=lambda _v: old_hash):
            return [sim.generate_telemetry_data(vehicle, vs, False) for _ in range(30)]

    def test_message_agrees_with_vehicle_is_ev_whatever_the_old_hash(self):
        base = {"mileage": 1000, "location": {"latitude": 33.749, "longitude": -84.388}}
        for fuel, ev in (("hybrid", False), ("electric", True)):
            for old_hash in (1, 7):  # "EV" and "ICE" by the old per-process rule
                vehicle = {"vehicleId": "VEH-TEST-PT", "fuelType": fuel, **base}
                for t in self._messages(vehicle, old_hash):
                    self.assertIs(t["is_ev"], ev, (fuel, old_hash))
                    for f in ("soc", "volt", "regen_pwr"):
                        self.assertEqual(t[f] is not None, ev, (fuel, old_hash, f))
                    for f in ("fuel_rate", "fuel_lvl"):
                        self.assertEqual(t[f] is not None, not ev, (fuel, old_hash, f))


class TireAlertCode(unittest.TestCase):
    def _sim(self):
        sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
        sim.vehicle_states = {}
        sim.logger = MagicMock()
        return sim

    def test_tire_pressure_alert_has_no_dtc_and_names_the_catalog_event(self):
        # random.random calls: the brake-wear condition (fails at 0.5), then the tire one (0.1).
        seq = iter([0.5, 0.1])
        with patch.object(rts.random, "random", lambda: next(seq)):
            alerts = self._sim().generate_maintenance_alerts(
                {"vehicleId": "V1", "timestamp": 1, "oilPressure": 40, "engineTemp": 195,
                 "batteryVoltage": 13.8, "engineRPM": 2000, "fuelLevel": 50, "odometer": 1},
                force_alert=True)
        self.assertEqual(len(alerts), 1)
        a = alerts[0]
        self.assertEqual(a["alertType"], "TIRE_PRESSURE")
        self.assertIsNone(a["dtc"], "C1234 is the catalog's P0 brake-fault code")
        self.assertEqual(a["eventId"], "maintenance.tire_pressure")


if __name__ == "__main__":
    unittest.main()
