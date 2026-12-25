# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A sidecar whose car is driven by a separate trip task stays off the trip task's frames.

issues/2026-12-14-fwe-scenario-drive-reads-parked/

A fresh FWE run the sidecar can't drive (an argv-only option such as ``critical_scenario``,
or more than one car) starts the agent AND a separate ``fwe-simulator`` trip task on the same
vcan. The ``vehicle-ecu`` sidecar kept its 9 s parked tick, which since 2026-12-12 carries
ignition 0, speed 0 and engine temperature on frame 0x100 and 12 V/fuel on 0x150, besides the
GPS on 0x1C8. FWE keeps the latest sample per signal, so on staging every 15 s collection
read the sidecar's parked frame (captured on vcan1 2026-12-14 23:40Z: the trip task's 0x100
with IgnitionOn 1 / 14.9 km/h was always followed by the sidecar's IgnitionOn 0 / 0 km/h
before the next collection).

The simulation Lambda now starts that sidecar with ``CMS_TRIP_TASK_OWNS_BUS=1``; the sidecar
then sends only the frame the trip task never writes (0x1CA, the upload-on-request hold).
Without the variable, and in any trip task (SIM_ID set), the parked frame is unchanged.

Mutants (each must fail a test here):
  M1  idle_emit ignores the variable (the sidecar keeps sending 0x100/0x150/0x1C8).
  M2  the yield drops the hold frame too (0x1CA gone while the trip task drives).
  M3  the yield applies to a trip task's own idle loop (SIM_ID set), leaving the bus silent
      after its trips.
  M4  any non-empty value turns the yield on ("0" too).
  M11 a signal set only by the parked frame (tried: alarmArmed) would go silent on a trip-task run.
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

import realtime_telemetry_simulator as rts  # noqa: E402
from can_encoder import CANEncoder  # noqa: E402

_EV = {"vehicleId": "VEH-YIELD-EV", "vin": "MRDYIELDEV0000001", "make": "Meridian",
       "model": "Azimuth", "fuelType": "electric"}

ENGINE_FRAME, BATTERY_FRAME, GPS_FRAME, UPLOAD_HOLD_FRAME = 0x100, 0x150, 0x1C8, 0x1CA


class _Writer:
    channel = "vcan1"

    def __init__(self):
        self.sent = []

    def send(self, frames):
        self.sent.extend(frames)


class _Sim:
    def __init__(self, encoder):
        self.can_encoder = encoder
        self.city_lat, self.city_lng = 33.47, -112.08


def _loop(encoder):
    loop = rts.PresenceLoop.__new__(rts.PresenceLoop)
    vs = rts.VehicleState(_EV["vehicleId"], 1)
    vs.route = [{"lat": 33.47, "lng": -112.08}]
    loop.vehicle_state = vs
    loop._simulator = _Sim(encoder)
    loop._vehicle_id = _EV["vehicleId"]
    loop._vehicle = _EV
    loop._upload_hold_until = 0.0
    loop._monotonic_clock = lambda: 1000.0
    return loop


class TestSidecarYieldsToTripTask(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.encoder = CANEncoder()

    def _emit(self, env):
        writer = _Writer()
        with patch.dict(os.environ, env, clear=False):
            for key in ("SIM_ID", "CMS_TRIP_TASK_OWNS_BUS"):
                if key not in env:
                    os.environ.pop(key, None)
            frames = _loop(self.encoder).idle_emit(writer)
        self.assertEqual(frames, writer.sent)
        return {f.arbitration_id: f for f in frames}

    def _decode(self, frame):
        return self.encoder.db.decode_message(frame.arbitration_id, frame.data, decode_choices=False)

    def test_without_the_variable_the_sidecar_sends_its_parked_frame(self):
        frames = self._emit({})
        self.assertTrue({ENGINE_FRAME, BATTERY_FRAME, GPS_FRAME, UPLOAD_HOLD_FRAME} <= set(frames))
        engine = self._decode(frames[ENGINE_FRAME])
        self.assertEqual((engine["IgnitionOn"], engine["VehicleSpeed"]), (0, 0))

    def test_a_trip_task_owned_bus_gets_only_the_hold_frame_from_the_sidecar(self):
        frames = self._emit({"CMS_TRIP_TASK_OWNS_BUS": "1"})
        self.assertEqual(set(frames), {UPLOAD_HOLD_FRAME})
        self.assertEqual(self._decode(frames[UPLOAD_HOLD_FRAME])["StoredDataUploadRequest"], 0)

    def test_the_hold_still_reaches_the_bus_while_the_trip_task_drives(self):
        loop = _loop(self.encoder)
        loop._upload_hold_until = 2000.0  # active: clock reads 1000
        writer = _Writer()
        with patch.dict(os.environ, {"CMS_TRIP_TASK_OWNS_BUS": "1"}):
            os.environ.pop("SIM_ID", None)
            (frame,) = loop.idle_emit(writer)
        self.assertEqual(frame.arbitration_id, UPLOAD_HOLD_FRAME)
        self.assertEqual(self._decode(frame)["StoredDataUploadRequest"], 1)

    def test_a_trip_tasks_own_idle_loop_keeps_its_parked_frame(self):
        """The trip task idles at its route's end after its trips; it is then the car's only
        writer of the parked frame, so the variable never silences it."""
        frames = self._emit({"CMS_TRIP_TASK_OWNS_BUS": "1", "SIM_ID": "sim-123"})
        self.assertIn(ENGINE_FRAME, frames)
        self.assertIn(GPS_FRAME, frames)
        self.assertNotIn(UPLOAD_HOLD_FRAME, frames)  # the hold is the sidecar's alone

    def test_only_1_turns_the_yield_on(self):
        for value in ("", "0", "false", "yes"):
            with self.subTest(value=value):
                self.assertIn(ENGINE_FRAME, self._emit({"CMS_TRIP_TASK_OWNS_BUS": value}))

    def test_the_predicate_reads_the_given_environment(self):
        self.assertTrue(rts.trip_task_owns_bus({"CMS_TRIP_TASK_OWNS_BUS": "1"}))
        self.assertTrue(rts.trip_task_owns_bus({"CMS_TRIP_TASK_OWNS_BUS": " 1 "}))
        self.assertFalse(rts.trip_task_owns_bus({}))
        self.assertFalse(rts.trip_task_owns_bus({"CMS_TRIP_TASK_OWNS_BUS": "1", "SIM_ID": "s"}))

    def test_every_signal_the_sidecar_stops_sending_comes_from_a_trip_tick(self):
        """Nothing goes silent: a signal added to the parked frame only (as stage 2a's 12 V and
        ignition were) would stop reaching the cloud on trip-task runs. Compared per (frame,
        signal) the parked tick sets, not per frame: the encoder zero-fills unset signals."""
        import test_critical_event_stage2a_scenarios as s2a

        def pairs(telemetry):
            return {(fid, sig) for fid, sigs in self.encoder.encode_signal_dicts(telemetry).items()
                    for sig in sigs}

        captured = []
        loop = _loop(self.encoder)
        real_encode = self.encoder.encode
        with patch.object(self.encoder, "encode", side_effect=lambda t: captured.append(t) or real_encode(t)):
            with patch.dict(os.environ):
                os.environ.pop("SIM_ID", None)
                os.environ.pop("CMS_TRIP_TASK_OWNS_BUS", None)
                loop.idle_emit(_Writer())
        (parked_telemetry,) = captured
        parked = {p for p in pairs(parked_telemetry) if p[0] != UPLOAD_HOLD_FRAME}
        self.assertGreater(len(parked), 10)
        for vehicle in (s2a._EV, s2a._ICE, s2a._HYB):
            with self.subTest(fuelType=vehicle["fuelType"]):
                trip = set()
                for tick in s2a._drive(vehicle, ticks=3):
                    trip |= pairs(tick)
                self.assertEqual(parked - trip, set())

if __name__ == "__main__":
    unittest.main()
