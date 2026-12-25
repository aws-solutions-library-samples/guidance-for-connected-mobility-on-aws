# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T6.1b (spec 2026-12-10-critical-events-stage-2 D10): the simulator's ``crash`` scenario.

Field names and thresholds are literals here, copied from the signal catalog, never read from the simulator:
crash 1407 json_field ``crash_detected`` (CAN encoder key ``crashDetected`` -> CrashStatus.CrashDetected),
longitudinal acceleration 126 json_field ``acceleration`` in m/s² (FWE copy ``acceleration2``). The impact
reading must reach 19 m/s² of deceleration (126's full scale is -20 m/s²; p373 call).

Mutations (each caught by the named test):
  M1 latch dropped (crash 1 only on the impact reading)
     -> TestCrash.test_impact_then_latched_stopped_ignition_on
  M2 crash set on a normal drive
     -> TestNoCrash.test_normal_drives_never_crash
  M3 silence window off by its length (never resumes)
     -> TestSilence.test_silence_drops_only_the_window, test_run_trips_loop_skips_the_window
  MA silence block deleted from simulate_vehicle_telemetry's inline trip loop (review g6a W1)
     -> TestSilence.test_simulate_vehicle_telemetry_loop_skips_the_window
  ME airbag_warn set to 1 once the crash latches (review g6a S1)
     -> TestAirbagUntouched.test_airbag_stays_normal_through_a_crash
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import test_critical_event_stage2a_scenarios as s2a  # noqa: E402
from _sim_clock import SimClock  # noqa: E402

rts = s2a.rts
_FOUR_G = 19.0  # m/s², impact threshold (named for history; 126 saturates at -20)


def _impact_index(frames):
    return next(i for i, f in enumerate(frames) if f["crash_detected"] == 1)


class TestCrash(unittest.TestCase):

    def test_impact_then_latched_stopped_ignition_on(self):
        for vehicle in (s2a._ICE, s2a._EV):
            with self.subTest(vehicle=vehicle["vehicleId"]):
                frames = s2a._drive(vehicle, "crash", ticks=40)
                i = _impact_index(frames)
                self.assertGreaterEqual(i, rts.CE_ONSET_MIN * s2a._PER_MIN - 1, "normal driving first")
                for f in frames[:i]:
                    self.assertEqual((f["crash_detected"], f["crashDetected"]), (0, 0))
                    self.assertGreater(-f["acceleration"], -_FOUR_G)
                self.assertGreater(frames[i - 1]["speed"], 0, "was moving")
                hit = frames[i]
                self.assertLessEqual(hit["acceleration"], -_FOUR_G, hit["acceleration"])
                self.assertEqual(hit["acceleration2"], hit["acceleration"])
                self.assertEqual(hit["crashDetected"], 1)
                after = frames[i:]
                self.assertGreaterEqual(len(after), 20)
                for f in after:
                    self.assertEqual((f["crash_detected"], f["crashDetected"]), (1, 1))
                    self.assertEqual(f["speed"], 0)
                    self.assertTrue(f["ignitionOn"])
                    self.assertEqual((f["lat"], f["lng"]), (hit["lat"], hit["lng"]))
                for f in frames[i + 1:]:
                    self.assertEqual(f["acceleration"], 0.0, "one impact reading only")

    def test_preset(self):
        self.assertEqual(rts._SCENARIOS["crash"]["critical_scenario"], "crash")
        self.assertIn("crash", rts.CRITICAL_SCENARIO_NAMES)


class TestNoCrash(unittest.TestCase):

    def test_normal_drives_never_crash(self):
        for vehicle, scen in ((s2a._ICE, None), (s2a._EV, None), (s2a._HYB, None),
                              (s2a._ICE, "stranded_hazards"), (s2a._ICE, "oil_pressure_lost")):
            with self.subTest(vehicle=vehicle["vehicleId"], scenario=scen):
                for f in s2a._drive(vehicle, scen, ticks=60, seed=11):
                    self.assertEqual((f["crash_detected"], f["crashDetected"]), (0, 0))
                    self.assertGreater(f["acceleration"], -_FOUR_G)
                    self.assertGreater(f["acceleration2"], -_FOUR_G)


class TestSilence(unittest.TestCase):

    def _dropped(self, silence_s):
        sim = s2a._make_sim(critical_scenario="crash", crash_silence_s=silence_s)
        vs = rts.VehicleState(s2a._ICE["vehicleId"], 7)
        sim.apply_forced_alert_params(vs)
        frames, dropped = [], []
        with SimClock(rts, tick_s=s2a._TICK_S) as clk:
            for _ in range(30):
                clk.tick()
                t = sim.generate_telemetry_data(s2a._ICE, vs, False)
                vs.last_timestamp = t["timestamp"]
                frames.append(t)
                dropped.append(sim.crash_silenced(vs, t))
        return frames, dropped

    def test_silence_drops_only_the_window(self):
        frames, dropped = self._dropped(60)
        i = _impact_index(frames)
        self.assertFalse(any(dropped[:i + 1]), "the impact reading and everything before it are sent")
        self.assertEqual(dropped[i + 1:i + 4], [True] * 3, "+15, +30, +45 s silent")
        self.assertFalse(any(dropped[i + 4:]), "resumes at +60 s")
        self.assertEqual(frames[i + 4]["timestamp"] - frames[i]["timestamp"], 60_000)

    def test_zero_silence_drops_nothing(self):
        self.assertFalse(any(self._dropped(0)[1]))

    def test_run_trips_loop_skips_the_window(self):
        published = []

        class _Mqtt:
            def publish(self, topic, payload, qos=0):
                published.append(payload)
                return mock.Mock(rc=0)

        def run(silence_s):
            published.clear()
            sim = s2a._make_sim(critical_scenario="crash", crash_silence_s=silence_s, route_length=30)
            sim.compress_telemetry = lambda t: dict(t)
            loop = rts.PresenceLoop.__new__(rts.PresenceLoop)
            vs = rts.VehicleState(s2a._ICE["vehicleId"], 7)
            sim.apply_forced_alert_params(vs)
            loop.vehicle_state, loop._simulator = vs, sim
            loop._vehicle_id, loop._vehicle = s2a._ICE["vehicleId"], s2a._ICE
            loop.on_trip_complete = lambda: None
            with SimClock(rts, tick_s=s2a._TICK_S) as clk, \
                    mock.patch.object(rts.time, "sleep", lambda s: clk.tick() if s == s2a._TICK_S else None):
                clk.tick()
                loop._run_trips_loop(1, s2a._ICE, vs, sim, _Mqtt(), False, s2a._TICK_S, None)
            return [p for p in published if "crash_detected" in p]

        sent = run(60)
        i = _impact_index(sent)
        gap = [b["timestamp"] - a["timestamp"] for a, b in zip(sent, sent[1:])]
        self.assertEqual(gap[i], 60_000, "nothing sent for 60 s after the impact reading")
        self.assertTrue(all(g == 15_000 for g in gap[:i] + gap[i + 1:]), gap)
        self.assertGreater(len(sent) - i - 1, 5, "resumes")
        self.assertTrue(all(g == 15_000 for g in
                            [b["timestamp"] - a["timestamp"] for a, b in zip(*(lambda r: (r, r[1:]))(run(0)))]))

    def test_simulate_vehicle_telemetry_loop_skips_the_window(self):
        """Review g6a W1: the inline trip loop in ``simulate_vehicle_telemetry`` (MQTT direct, the
        bounded-trip path) honours --crash-silence-s too. Fake MQTT client, fake clock and sleep;
        PresenceLoop's DynamoDB writes are stubbed so nothing leaves the process. Mutant MA (the
        silence block deleted from that loop) fails here."""

        def run(silence_s):
            published = []
            client = mock.MagicMock()
            client.subscribe.return_value = (0, 1)
            client.connect.side_effect = lambda *a, **k: client.on_connect(client, None, {}, 0)
            client.publish.side_effect = lambda topic, payload, qos=0: (
                published.append(payload), mock.Mock(rc=0))[1]
            sim = s2a._make_sim(critical_scenario="crash", crash_silence_s=silence_s, route_length=30,
                                skip_mqtt=False, commands_mqtt=False, exit_after_trips=True,
                                iot_endpoint="example.invalid", presence_loops={},
                                logger=mock.Mock())
            sim.compress_telemetry = lambda t: dict(t)
            sim.create_mqtt_connection = lambda vehicle_id, vin=None: client
            sim.publish_heartbeat = lambda *a, **k: None
            with SimClock(rts, tick_s=s2a._TICK_S) as clk, \
                    mock.patch.object(rts.time, "sleep",
                                      lambda s: clk.tick() if s == s2a._TICK_S else None), \
                    mock.patch.object(rts.PresenceLoop, "shutdown") as shutdown, \
                    mock.patch.object(rts.PresenceLoop, "notify_connected"), \
                    mock.patch.object(rts.PresenceLoop, "notify_disconnected"):
                clk.tick()
                sim.simulate_vehicle_telemetry(s2a._ICE, trips_count=1)
            self.assertTrue(shutdown.called, "the run reached --exit-after-trips")
            return [p for p in published if "crash_detected" in p and p.get("ignitionOn")]

        sent = run(60)
        i = _impact_index(sent)
        gap = [b["timestamp"] - a["timestamp"] for a, b in zip(sent, sent[1:])]
        self.assertEqual(gap[i], 60_000, "nothing sent for 60 s after the impact reading")
        self.assertTrue(all(g == 15_000 for g in gap[:i] + gap[i + 1:]), gap)
        self.assertGreater(len(sent) - i - 1, 5, "resumes")
        self.assertTrue(all(f["crash_detected"] == 1 for f in sent[i:]))
        loud = run(0)
        self.assertTrue(all(b["timestamp"] - a["timestamp"] == 15_000 for a, b in zip(loud, loud[1:])))


class TestCli(unittest.TestCase):

    def test_crash_silence_bounds(self):
        import argparse
        for ok in ("0", "45", "600"):
            self.assertEqual(rts._crash_silence_s(ok), float(ok))
        for bad in ("-1", "600.5", "nan", "inf", "soon"):
            with self.subTest(value=bad), self.assertRaises(argparse.ArgumentTypeError):
                rts._crash_silence_s(bad)


class TestCrashOnCan(unittest.TestCase):
    """The crash flag reaches frame 459 CrashStatus.CrashDetected through the CAN encoder."""

    def test_crash_detected_encodes_on_frame_459(self):
        import can_encoder
        enc = can_encoder.CANEncoder()
        on = {m.arbitration_id: m for m in enc.encode({"crashDetected": 1, "speed": 0})}
        self.assertIn(459, on)
        self.assertEqual(enc.decode(on[459]).get("CrashDetected"), 1)
        off = {m.arbitration_id: m for m in enc.encode({"crashDetected": 0, "speed": 0})}
        self.assertEqual(enc.decode(off[459]).get("CrashDetected"), 0)


class TestAirbagUntouched(unittest.TestCase):
    """Review g6a S1: the crash run leaves the airbag signals (285 airbag_warn -> frame 320
    AirbagWarning, safetyAirbag) at their normal-drive value 0, so no rule reading 285 can pass
    replay on this scenario. Mutant ME (airbag_warn = 1 once the crash latches) fails here."""

    def test_airbag_stays_normal_through_a_crash(self):
        import can_encoder
        enc = can_encoder.CANEncoder()
        for vehicle in (s2a._ICE, s2a._EV):
            with self.subTest(vehicle=vehicle["vehicleId"]):
                frames = s2a._drive(vehicle, "crash", ticks=40)
                i = _impact_index(frames)
                self.assertGreaterEqual(len(frames) - i, 20, "drive well past the impact")
                for f in frames:
                    self.assertEqual((f["airbag_warn"], f["safetyAirbag"]), (0, 0), f["timestamp"])
                for f in (frames[i - 1], frames[i], frames[i + 1], frames[-1]):
                    msgs = {m.arbitration_id: m for m in enc.encode(f)}
                    self.assertIn(320, msgs)
                    self.assertEqual(enc.decode(msgs[320]).get("AirbagWarning"), 0, f["timestamp"])


if __name__ == "__main__":
    unittest.main()
