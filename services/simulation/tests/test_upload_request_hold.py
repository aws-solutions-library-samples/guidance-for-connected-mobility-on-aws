# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T7.2 tests: storedDataUploadRequest hold on PresenceLoop.

Spec: .kiro/specs/2026-12-02-fwe-edge-interfaces/  Decision: T7.2 design

Verifies:
  R1  handle_command_message (the live on_command callback's body) routes
      request_stored_data_upload → request_stored_data_upload(duration),
      reading durationSeconds; valid int 1-86400 → SUCCEEDED; bool/non-int/out-of-range →
      FAILED, hold unchanged; other commands go through apply_command exactly as before.
  R2  Hold on injected monotonic clock stored on PresenceLoop; max(current, now+duration)
      so a second request extends but a shorter one never shortens.
  R3  idle_emit includes storedDataUploadRequest: 1 while active, 0 otherwise.
  R4  run_trips telemetry dicts passed to publish_can carry storedDataUploadRequest.
  R5  Hold survives vehicle_state.reset().
  R6  No CAN write from MQTT callback thread (request_stored_data_upload mutates only
      _upload_hold_until; can_writer.send not called during the command handler).

Mutants documented (each must FAIL a test):
  MUTANT-1  overwrite instead of extend: _upload_hold_until = now + duration (no max).
  MUTANT-2  hold on VehicleState, cleared by reset().
  MUTANT-3  storedDataUploadRequest absent from idle_emit output.
  MUTANT-4  storedDataUploadRequest absent from run_trips telemetry.
  MUTANT-5  bool True accepted as a valid duration.
  MUTANT-6  expiry check uses <= instead of <, so it never returns to 0.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch, call

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

# ---------------------------------------------------------------------------
# Guarded imports — collection must succeed even if the feature is absent.
# ---------------------------------------------------------------------------
try:
    from realtime_telemetry_simulator import (
        PresenceLoop,
        RealtimeTelemetrySimulator,
        VehicleState,
    )
    _IMPORT_ERROR: "Exception | None" = None
    _SEAM_ERROR: "Exception | None" = None
    for _attr in ('request_stored_data_upload', '_upload_hold_active',
                  '_upload_hold_until', '_monotonic_clock'):
        if not hasattr(PresenceLoop, _attr) and _attr not in ('_upload_hold_until',
                                                               '_monotonic_clock'):
            _SEAM_ERROR = AttributeError(
                f"PresenceLoop missing T7.2 attribute {_attr!r}"
            )
            break
except Exception as _e:
    PresenceLoop = None  # type: ignore[assignment,misc]
    RealtimeTelemetrySimulator = None  # type: ignore[assignment,misc]
    VehicleState = None  # type: ignore[assignment,misc]
    _IMPORT_ERROR = _e
    _SEAM_ERROR = None


def _require():
    if _IMPORT_ERROR is not None:
        raise _IMPORT_ERROR
    if _SEAM_ERROR is not None:
        raise _SEAM_ERROR


# ---------------------------------------------------------------------------
# Minimal simulator factory
# ---------------------------------------------------------------------------

def _make_simulator():
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

    with patch("realtime_telemetry_simulator._spawn_uds_responder"):
        sim = RealtimeTelemetrySimulator.__new__(RealtimeTelemetrySimulator)

    sim.mode = "can"
    sim.running = True
    sim.vehicle_states = {}
    sim.presence_loops = {}
    sim.logger = MagicMock()
    sim.can_encoder = MagicMock()
    sim.can_encoder.encode.return_value = [MagicMock()]
    sim.can_writers = {}
    sim.can_writer = MagicMock()
    sim.region = "us-west-2"
    sim.iot_rule_name = "cms_test_iot_rule"
    sim.table_names = {}
    sim.dynamodb = MagicMock()
    sim.command_request_topic = MagicMock(return_value="cms/commands/VEH/request")
    sim.apply_command = MagicMock(return_value=("SUCCEEDED", "ok"))
    return sim


def _make_presence(vehicle_id: str = "VEH-T72-001"):
    """Return (PresenceLoop, sim) with injected monotonic clock."""
    _require()
    sim = _make_simulator()
    mqtt = MagicMock()
    mqtt.disconnected = False
    mqtt.is_connected.return_value = True
    pl = PresenceLoop(sim, vehicle_id, mqtt)
    return pl, sim


class _FakeClock:
    """Injectable monotonic clock for hold tests.  ``now`` is writable."""
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


# ---------------------------------------------------------------------------
# R1a: routing — request_stored_data_upload command routed to hold-setter
# ---------------------------------------------------------------------------

class TestCommandRouting(unittest.TestCase):
    """R1: the live command path (RealtimeTelemetrySimulator.handle_command_message, which the
    on_command MQTT callback calls) routes by commandName. Runs as the sidecar (no SIM_ID);
    responses are read from pl._mqtt_client, passed as the client."""

    def _send(self, pl, payload_dict):
        sim = pl._simulator
        sim.presence_loops[pl._vehicle_id] = pl
        with patch.dict(os.environ):
            os.environ.pop("SIM_ID", None)
            sim.handle_command_message(pl._mqtt_client, pl._vehicle_id,
                                       json.dumps(payload_dict).encode(), "cms/commands/VEH/response")

    def test_valid_duration_routes_to_hold_setter(self):
        """SUCCEEDED response for a valid durationSeconds."""
        _require()
        pl, sim = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock

        self._send(pl, {
            'commandId': 'cmd-001',
            'commandName': 'request_stored_data_upload',
            'durationSeconds': 300,
            'value': 1,
        })

        # apply_command must NOT have been called for this command name
        sim.apply_command.assert_not_called()

        # Response published via MQTT
        resp_call = pl._mqtt_client.publish.call_args
        self.assertIsNotNone(resp_call, "must publish a response")
        resp = json.loads(resp_call[0][1])
        self.assertEqual(resp['status'], 'SUCCEEDED')
        self.assertIn('storeddatauploadrequest', resp['reason'].lower(),
                     "reason must name the hold signal")

    def test_invalid_bool_routes_to_hold_setter_and_fails(self):
        """Bool True must be refused (FAILED); apply_command not called."""
        _require()
        pl, sim = _make_presence()
        self._send(pl, {
            'commandId': 'cmd-002',
            'commandName': 'request_stored_data_upload',
            'durationSeconds': True,
            'value': 1,
        })
        sim.apply_command.assert_not_called()
        resp = json.loads(pl._mqtt_client.publish.call_args[0][1])
        self.assertEqual(resp['status'], 'FAILED',
                         "bool True must be refused — MUTANT-5 guard")

    def test_other_commands_go_through_apply_command(self):
        """Non-upload commands delegate to apply_command exactly as before."""
        _require()
        pl, sim = _make_presence()
        self._send(pl, {
            'commandId': 'cmd-003',
            'commandName': 'lockDoors',
            'value': 1,
        })
        sim.apply_command.assert_called_once()
        args = sim.apply_command.call_args[0]
        self.assertEqual(args[1], 'lockDoors')

    def test_out_of_range_duration_fails(self):
        """Duration 0 and 86401 → FAILED, hold unchanged."""
        _require()
        for bad in (0, 86401, -1):
            pl, sim = _make_presence()
            prev = pl._upload_hold_until
            self._send(pl, {
                'commandId': 'cmd-oor',
                'commandName': 'request_stored_data_upload',
                'durationSeconds': bad,
            })
            resp = json.loads(pl._mqtt_client.publish.call_args[0][1])
            self.assertEqual(resp['status'], 'FAILED',
                             f"duration={bad} must be FAILED")
            self.assertEqual(pl._upload_hold_until, prev,
                             "hold must not change on FAILED validation")

    def test_missing_duration_fails(self):
        """durationSeconds absent (None) → FAILED."""
        _require()
        pl, sim = _make_presence()
        self._send(pl, {
            'commandId': 'cmd-nd',
            'commandName': 'request_stored_data_upload',
        })
        resp = json.loads(pl._mqtt_client.publish.call_args[0][1])
        self.assertEqual(resp['status'], 'FAILED')

    def test_float_duration_fails(self):
        """Float 300.0 → FAILED (not an int)."""
        _require()
        pl, sim = _make_presence()
        self._send(pl, {
            'commandId': 'cmd-float',
            'commandName': 'request_stored_data_upload',
            'durationSeconds': 300.0,
        })
        resp = json.loads(pl._mqtt_client.publish.call_args[0][1])
        self.assertEqual(resp['status'], 'FAILED',
                         "float must be refused as non-integer")


# ---------------------------------------------------------------------------
# R2: hold clock / extend semantics
# ---------------------------------------------------------------------------

class TestHoldClock(unittest.TestCase):
    """R2: monotonic clock, max-extend, no-shorten."""

    def test_hold_set_to_now_plus_duration(self):
        """After a valid request, _upload_hold_until == now + duration."""
        _require()
        pl, _ = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock

        status, reason = pl.request_stored_data_upload(300)
        self.assertEqual(status, 'SUCCEEDED')
        self.assertAlmostEqual(pl._upload_hold_until, 1300.0)

    def test_second_longer_request_extends(self):
        """A later, longer request extends the hold (MUTANT-1 guard)."""
        _require()
        pl, _ = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock

        pl.request_stored_data_upload(300)   # hold_until = 1300
        clock.now = 1050.0
        pl.request_stored_data_upload(400)   # now+400 = 1450 > 1300 → extend
        self.assertAlmostEqual(pl._upload_hold_until, 1450.0,
                               msg="longer second request must extend hold — MUTANT-1")

    def test_second_shorter_request_does_not_shorten(self):
        """A shorter second request must NOT shorten the hold (MUTANT-1 guard)."""
        _require()
        pl, _ = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock

        pl.request_stored_data_upload(300)   # hold_until = 1300
        clock.now = 1050.0
        pl.request_stored_data_upload(50)    # now+50 = 1100 < 1300 → no change
        self.assertAlmostEqual(pl._upload_hold_until, 1300.0,
                               msg="shorter second request must not shorten — MUTANT-1")

    def test_hold_active_before_expiry(self):
        """_upload_hold_active() True before hold_until."""
        _require()
        pl, _ = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock

        pl.request_stored_data_upload(100)   # hold_until = 1100
        clock.now = 1099.9
        self.assertTrue(pl._upload_hold_active())

    def test_hold_inactive_at_expiry(self):
        """_upload_hold_active() False at exactly hold_until (MUTANT-6 guard).

        The check is strict < so clock == hold_until means expired.
        """
        _require()
        pl, _ = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock

        pl.request_stored_data_upload(100)   # hold_until = 1100
        clock.now = 1100.0
        self.assertFalse(
            pl._upload_hold_active(),
            "at exactly hold_until the hold must be expired — MUTANT-6 guard",
        )

    def test_hold_inactive_after_expiry(self):
        """_upload_hold_active() False past hold_until."""
        _require()
        pl, _ = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock

        pl.request_stored_data_upload(100)
        clock.now = 1200.0
        self.assertFalse(pl._upload_hold_active())


# ---------------------------------------------------------------------------
# R3: idle_emit includes storedDataUploadRequest
# ---------------------------------------------------------------------------

class TestIdleEmitIncludesSignal(unittest.TestCase):
    """R3: idle_emit reflects storedDataUploadRequest in its CAN dict."""

    def _run_idle_emit_capture(self, pl):
        """Call idle_emit and capture the dict passed to can_encoder.encode."""
        captured = []
        pl._simulator.can_encoder.encode = lambda td: (captured.append(td), [MagicMock()])[1]
        writer = MagicMock()
        pl.idle_emit(writer)
        return captured

    def test_idle_emit_has_key_when_inactive(self):
        """storedDataUploadRequest is 0 in idle_emit when hold not active (MUTANT-3)."""
        _require()
        pl, _ = _make_presence()
        # hold not set → inactive
        caps = self._run_idle_emit_capture(pl)
        self.assertTrue(caps, "idle_emit must call encode at least once")
        td = caps[0]
        self.assertIn('storedDataUploadRequest', td,
                      "storedDataUploadRequest must be in idle telemetry — MUTANT-3")
        self.assertEqual(td['storedDataUploadRequest'], 0)

    def test_idle_emit_key_is_1_when_hold_active(self):
        """storedDataUploadRequest is 1 in idle_emit while hold runs."""
        _require()
        pl, _ = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock
        pl.request_stored_data_upload(300)  # active until 1300

        caps = self._run_idle_emit_capture(pl)
        td = caps[0]
        self.assertEqual(td.get('storedDataUploadRequest'), 1)

    def test_idle_emit_key_is_0_after_expiry(self):
        """storedDataUploadRequest drops to 0 after the hold expires."""
        _require()
        pl, _ = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock
        pl.request_stored_data_upload(100)  # hold_until = 1100

        clock.now = 1200.0  # expired
        caps = self._run_idle_emit_capture(pl)
        td = caps[0]
        self.assertEqual(td.get('storedDataUploadRequest'), 0)


# ---------------------------------------------------------------------------
# R4: run_trips publish_can telemetry carries storedDataUploadRequest
# ---------------------------------------------------------------------------

class TestRunTripsCarriesSignal(unittest.TestCase):
    """R4: publish_can gets storedDataUploadRequest in telemetry (MUTANT-4)."""

    def _make_presence_with_vehicle(self):
        """PresenceLoop wired with a minimal vehicle for Mode 1 run_trips."""
        _require()
        pl, sim = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock

        # Minimal vehicle dict
        vehicle = {
            'vehicleId': pl._vehicle_id,
            'make': 'Test',
            'model': 'Car',
            'year': 2024,
            'city': 'NYC',
        }

        # Fake route with two points so vs.route_index hits len-1 fast
        import datetime as _dt
        vs = pl.vehicle_state
        vs.route = [
            {'lat': 40.7, 'lng': -74.0},
            {'lat': 40.8, 'lng': -74.1},
        ]
        vs.route_index = 1          # already at the last route point
        vs.trip_started = True      # mark as mid-trip so trip-complete fires
        vs.last_speed = 10
        vs.last_timestamp = int(_dt.datetime.now().timestamp() * 1000)

        # Stub generate_telemetry_data to return a minimal dict
        fake_telem = {
            'speed': 0,
            'engineRPM': 0,
            'timestamp': vs.last_timestamp + 1000,
            'ignitionOn': 0,
        }
        sim.generate_telemetry_data = MagicMock(return_value=dict(fake_telem))
        sim._last_telemetry = {}

        sim.telemetry_interval = 1

        # Collect all publish_can calls
        published = []
        def _fake_publish_can(vid, td, mc):
            published.append(dict(td))
        sim.publish_can = _fake_publish_can

        pl.set_vehicle(vehicle)
        return pl, sim, published, clock

    def _make_presence_with_vehicle_real_publish(self):
        """PresenceLoop wired with real publish_can; fake encoder captures dicts."""
        _require()
        from realtime_telemetry_simulator import is_presence_sidecar
        pl, sim = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock

        vehicle = {
            'vehicleId': pl._vehicle_id,
            'make': 'Test', 'model': 'Car', 'year': 2024, 'city': 'NYC',
        }
        import datetime as _dt
        vs = pl.vehicle_state
        vs.route = [{'lat': 40.7, 'lng': -74.0}, {'lat': 40.8, 'lng': -74.1}]
        vs.route_index = 1
        vs.trip_started = True
        vs.last_speed = 10
        vs.last_timestamp = int(_dt.datetime.now().timestamp() * 1000)

        fake_telem = {
            'speed': 0, 'engineRPM': 0,
            'timestamp': vs.last_timestamp + 1000, 'ignitionOn': 0,
        }
        sim.generate_telemetry_data = MagicMock(return_value=dict(fake_telem))
        sim._last_telemetry = {}
        sim.telemetry_interval = 1

        # Register the presence loop so publish_can finds it
        sim.presence_loops[pl._vehicle_id] = pl
        # Give sim a real mode=can and writer/encoder so publish_can works
        sim.mode = 'can'
        encoded_dicts = []
        sim.can_encoder.encode = lambda td: (encoded_dicts.append(dict(td)), [])[1]
        sim.can_writer.send = MagicMock()

        pl.set_vehicle(vehicle)
        return pl, sim, encoded_dicts, clock

    def test_regular_frame_carries_signal_active(self):
        """While hold active, encoder receives storedDataUploadRequest=1 from publish_can (MUTANT-4)."""
        _require()
        pl, sim, encoded_dicts, clock = self._make_presence_with_vehicle_real_publish()

        pl.request_stored_data_upload(300)   # active

        pl.run_trips(1)

        self.assertTrue(encoded_dicts, "publish_can must have called encoder")
        # At least one encoded dict must carry the stamp (from publish_can's sidecar path)
        stamped = [td for td in encoded_dicts if 'storedDataUploadRequest' in td]
        self.assertTrue(stamped,
                        "storedDataUploadRequest must be in at least one encoded dict — MUTANT-4")
        self.assertTrue(all(td['storedDataUploadRequest'] == 1 for td in stamped),
                        "must be 1 while hold active")

    def test_driving_frames_carry_signal_active(self):
        """The sidecar's publish_can stamps frames with storedDataUploadRequest=1 during driving.
        Architect's addition: the trip-complete-only test let the driving-frame site go
        unchecked (mutant "trip key missing" survived)."""
        _require()
        pl, sim, encoded_dicts, clock = self._make_presence_with_vehicle_real_publish()
        vs = pl.vehicle_state
        vs.route = [{'lat': 40.7, 'lng': -74.0}, {'lat': 40.75, 'lng': -74.05}, {'lat': 40.8, 'lng': -74.1}]
        vs.route_index = 0

        def _gen(vehicle, state, *_a, **_k):
            state.route_index = min(state.route_index + 1, len(state.route) - 1)
            return {'speed': 30, 'engineRPM': 2000, 'ignitionOn': 1,
                    'timestamp': state.last_timestamp + 1000, 'regular': True}
        sim.generate_telemetry_data = _gen

        pl.request_stored_data_upload(300)
        with patch("realtime_telemetry_simulator.time.sleep", lambda *_a: None):
            pl.run_trips(1)

        stamped = [td for td in encoded_dicts if 'storedDataUploadRequest' in td]
        self.assertTrue(stamped, "at least one encoded dict must carry the stamp")
        self.assertTrue(all(td['storedDataUploadRequest'] == 1 for td in stamped))

    def test_regular_frame_carries_signal_inactive(self):
        """When hold not active, encoder receives storedDataUploadRequest=0 from publish_can."""
        _require()
        pl, sim, encoded_dicts, clock = self._make_presence_with_vehicle_real_publish()
        # no request → inactive

        pl.run_trips(1)

        self.assertTrue(encoded_dicts, "publish_can must have called encoder")
        stamped = [td for td in encoded_dicts if 'storedDataUploadRequest' in td]
        self.assertTrue(stamped,
                        "storedDataUploadRequest must still appear when inactive — MUTANT-4")
        self.assertTrue(all(td['storedDataUploadRequest'] == 0 for td in stamped),
                        "must be 0 when hold inactive")


# ---------------------------------------------------------------------------
# R5: hold survives vehicle_state.reset()
# ---------------------------------------------------------------------------

class TestHoldSurvivesReset(unittest.TestCase):
    """R5: vehicle_state.reset() does not clear the hold (MUTANT-2)."""

    def test_hold_survives_reset(self):
        """Hold remains active after vehicle_state.reset()."""
        _require()
        pl, _ = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock

        pl.request_stored_data_upload(300)
        self.assertTrue(pl._upload_hold_active(), "hold must be active before reset")

        pl.vehicle_state.reset()

        self.assertTrue(
            pl._upload_hold_active(),
            "hold must survive vehicle_state.reset() — MUTANT-2 guard: "
            "if hold were on VehicleState it would be cleared here",
        )

    def test_hold_is_on_presence_loop_not_vehicle_state(self):
        """_upload_hold_until is an attribute of PresenceLoop, not VehicleState."""
        _require()
        pl, _ = _make_presence()
        self.assertTrue(
            hasattr(pl, '_upload_hold_until'),
            "_upload_hold_until must be on PresenceLoop",
        )
        self.assertFalse(
            hasattr(pl.vehicle_state, '_upload_hold_until'),
            "_upload_hold_until must NOT be on VehicleState — MUTANT-2",
        )


# ---------------------------------------------------------------------------
# R6: no CAN write from MQTT callback thread
# ---------------------------------------------------------------------------

class TestNoCancWriteFromCallbackThread(unittest.TestCase):
    """R6: request_stored_data_upload does not touch can_writer."""

    def test_no_can_write_during_hold_setter(self):
        """request_stored_data_upload must NOT call can_writer.send."""
        _require()
        pl, sim = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock

        can_writer = MagicMock()
        # Inject the can_writer; if the method writes CAN it would call send
        pl._can_writer = can_writer

        pl.request_stored_data_upload(300)

        can_writer.send.assert_not_called()
        sim.can_writer.send.assert_not_called()




# ---------------------------------------------------------------------------
# Sidecar guard: trip-task (SIM_ID set) must NOT stamp in idle_emit or publish_can
# ---------------------------------------------------------------------------

class TestSidecarGuard(unittest.TestCase):
    """Warning fix: stamp in one place (publish_can), only when is_presence_sidecar()."""

    def _capture_idle_emit(self, pl, sim_id_value=None):
        """Call idle_emit with optional SIM_ID and return the dict passed to encode."""
        captured = []
        pl._simulator.can_encoder.encode = lambda td: (captured.append(dict(td)), [])[1]
        writer = MagicMock()
        env = {'SIM_ID': sim_id_value} if sim_id_value is not None else {}
        with patch.dict(os.environ, env, clear=(sim_id_value is None)):
            # Remove SIM_ID entirely when testing sidecar context
            if sim_id_value is None:
                os.environ.pop('SIM_ID', None)
            pl.idle_emit(writer)
        return captured

    def test_trip_task_idle_emit_has_no_stamp(self):
        """With SIM_ID set (trip-task process), idle_emit must NOT include storedDataUploadRequest."""
        _require()
        pl, sim = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock
        pl.request_stored_data_upload(300)  # hold active

        captured = []
        pl._simulator.can_encoder.encode = lambda td: (captured.append(dict(td)), [])[1]
        writer = MagicMock()
        with patch.dict(os.environ, {'SIM_ID': 'ab12cd34'}):
            pl.idle_emit(writer)

        self.assertTrue(captured)
        td = captured[0]
        self.assertNotIn('storedDataUploadRequest', td,
                         "trip-task idle_emit must NOT stamp storedDataUploadRequest")

    def test_sidecar_idle_emit_has_stamp(self):
        """Without SIM_ID (sidecar process), idle_emit includes storedDataUploadRequest."""
        _require()
        pl, sim = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock
        pl.request_stored_data_upload(300)  # hold active

        captured = []
        pl._simulator.can_encoder.encode = lambda td: (captured.append(dict(td)), [])[1]
        writer = MagicMock()
        saved = os.environ.pop('SIM_ID', None)
        try:
            pl.idle_emit(writer)
        finally:
            if saved is not None:
                os.environ['SIM_ID'] = saved

        self.assertTrue(captured)
        td = captured[0]
        self.assertIn('storedDataUploadRequest', td,
                      "sidecar idle_emit must stamp storedDataUploadRequest")
        self.assertEqual(td['storedDataUploadRequest'], 1)

    def test_publish_can_sidecar_stamps_hold_active(self):
        """In sidecar context, publish_can stamps storedDataUploadRequest=1 when hold active."""
        _require()
        pl, sim = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock
        pl.request_stored_data_upload(300)  # hold active

        # Register the presence loop so publish_can can find it
        sim.presence_loops[pl._vehicle_id] = pl
        sim.mode = 'can'
        encoded_dicts = []
        sim.can_encoder.encode = lambda td: (encoded_dicts.append(dict(td)), [])[1]
        sim.can_writer.send = MagicMock()

        saved = os.environ.pop('SIM_ID', None)
        try:
            sim.publish_can(pl._vehicle_id, {'speed': 0}, None)
        finally:
            if saved is not None:
                os.environ['SIM_ID'] = saved

        self.assertTrue(encoded_dicts)
        td = encoded_dicts[0]
        self.assertIn('storedDataUploadRequest', td,
                      "sidecar publish_can must stamp storedDataUploadRequest — MUTANT-4")
        self.assertEqual(td['storedDataUploadRequest'], 1,
                         "must be 1 while hold active")

    def test_publish_can_sidecar_stamps_hold_inactive(self):
        """In sidecar context, publish_can stamps storedDataUploadRequest=0 when hold inactive."""
        _require()
        pl, sim = _make_presence()
        # hold not set → inactive

        sim.presence_loops[pl._vehicle_id] = pl
        sim.mode = 'can'
        encoded_dicts = []
        sim.can_encoder.encode = lambda td: (encoded_dicts.append(dict(td)), [])[1]
        sim.can_writer.send = MagicMock()

        saved = os.environ.pop('SIM_ID', None)
        try:
            sim.publish_can(pl._vehicle_id, {'speed': 0}, None)
        finally:
            if saved is not None:
                os.environ['SIM_ID'] = saved

        self.assertTrue(encoded_dicts)
        td = encoded_dicts[0]
        self.assertIn('storedDataUploadRequest', td)
        self.assertEqual(td['storedDataUploadRequest'], 0)

    def test_publish_can_trip_task_no_stamp(self):
        """In trip-task context (SIM_ID set), publish_can must NOT stamp storedDataUploadRequest."""
        _require()
        pl, sim = _make_presence()
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock
        pl.request_stored_data_upload(300)  # hold active but SIM_ID set → not sidecar

        sim.presence_loops[pl._vehicle_id] = pl
        sim.mode = 'can'
        encoded_dicts = []
        sim.can_encoder.encode = lambda td: (encoded_dicts.append(dict(td)), [])[1]
        sim.can_writer.send = MagicMock()

        with patch.dict(os.environ, {'SIM_ID': 'ab12cd34'}):
            sim.publish_can(pl._vehicle_id, {'speed': 0}, None)

        self.assertTrue(encoded_dicts)
        td = encoded_dicts[0]
        self.assertNotIn('storedDataUploadRequest', td,
                         "trip-task publish_can must NOT stamp storedDataUploadRequest")


# ---------------------------------------------------------------------------
# _dispatch_command on RealtimeTelemetrySimulator
# ---------------------------------------------------------------------------

class TestDispatchCommand(unittest.TestCase):
    """_dispatch_command routes request_stored_data_upload to presence_loop in sidecar."""

    def _make_sim_with_loop(self):
        _require()
        sim = _make_simulator()
        sim.presence_loops = {}
        mqtt = MagicMock()
        mqtt.disconnected = False
        mqtt.is_connected.return_value = True
        pl = PresenceLoop(sim, 'VEH-DC-001', mqtt)
        clock = _FakeClock(1000.0)
        pl._monotonic_clock = clock
        sim.presence_loops['VEH-DC-001'] = pl
        return sim, pl, clock

    def test_dispatch_routes_upload_to_presence_loop_sidecar(self):
        """In sidecar context (no SIM_ID), upload command reaches presence_loop.request_stored_data_upload."""
        sim, pl, clock = self._make_sim_with_loop()
        cmd = {'commandName': 'request_stored_data_upload', 'durationSeconds': 120}
        saved = os.environ.pop('SIM_ID', None)
        try:
            result = sim._dispatch_command('VEH-DC-001', cmd)
        finally:
            if saved is not None:
                os.environ['SIM_ID'] = saved

        self.assertIsNotNone(result)
        status, reason = result
        self.assertEqual(status, 'SUCCEEDED')
        self.assertEqual(reason, 'storedDataUploadRequest held for 120 s')
        # The hold itself, from the command's own duration (review cycle 2).
        self.assertEqual(pl._upload_hold_until, 1120.0)

    def test_dispatch_returns_none_in_trip_task(self):
        """In trip-task context (SIM_ID set), _dispatch_command returns None for upload — MUTANT closure."""
        sim, pl, clock = self._make_sim_with_loop()
        sim.mode = 'can'
        cmd = {'commandName': 'request_stored_data_upload', 'durationSeconds': 120}
        with patch.dict(os.environ, {'SIM_ID': 'ab12cd34'}):
            result = sim._dispatch_command('VEH-DC-001', cmd)
        self.assertIsNone(result,
                          "_dispatch_command must return None in trip-task context (CAN mode)")

    def test_dispatch_other_commands_use_apply_command(self):
        """Non-upload commands delegate to apply_command."""
        sim, pl, clock = self._make_sim_with_loop()
        cmd = {'commandName': 'lockDoors', 'value': 1}
        saved = os.environ.pop('SIM_ID', None)
        try:
            result = sim._dispatch_command('VEH-DC-001', cmd)
        finally:
            if saved is not None:
                os.environ['SIM_ID'] = saved
        self.assertIsNotNone(result)
        sim.apply_command.assert_called_once()

    def test_dispatch_upload_no_presence_loop_fails(self):
        """Without a registered presence_loop, upload command returns FAILED."""
        sim, pl, clock = self._make_sim_with_loop()
        sim.presence_loops = {}   # remove the loop
        cmd = {'commandName': 'request_stored_data_upload', 'durationSeconds': 120}
        saved = os.environ.pop('SIM_ID', None)
        try:
            result = sim._dispatch_command('VEH-DC-001', cmd)
        finally:
            if saved is not None:
                os.environ['SIM_ID'] = saved
        self.assertIsNotNone(result)
        status, reason = result
        self.assertEqual(status, 'FAILED')

    def test_dispatch_upload_non_can_mode_fails(self):
        """An MQTT-direct sim-worker (which always has SIM_ID) answers FAILED, never silence."""
        sim, pl, clock = self._make_sim_with_loop()
        sim.mode = 'mqtt_direct'
        cmd = {'commandName': 'request_stored_data_upload', 'durationSeconds': 120}
        with patch.dict(os.environ, {'SIM_ID': 'ab12cd34'}):
            result = sim._dispatch_command('VEH-DC-001', cmd)
        self.assertIsNotNone(result)
        status, reason = result
        self.assertEqual(status, 'FAILED')

    def test_on_command_closure_calls_handle_command_message(self):
        """Source pin: the registered on_command callback hands the message to
        handle_command_message, whose behaviour the tests below check."""
        import inspect
        from realtime_telemetry_simulator import RealtimeTelemetrySimulator
        src = inspect.getsource(RealtimeTelemetrySimulator.simulate_vehicle_telemetry)
        self.assertIn('self.handle_command_message(client, vehicle_id, msg.payload, resp_topic)', src)


class TestHandleCommandMessage(unittest.TestCase):
    """The live dispatch-and-respond path (review cycle 2): who answers, and with what."""

    def _setup(self, mode="can"):
        _require()
        sim = _make_simulator()
        sim.mode = mode
        mqtt = MagicMock()
        mqtt.disconnected = False
        mqtt.is_connected.return_value = True
        pl = PresenceLoop(sim, 'VEH-HCM-001', mqtt)
        pl._monotonic_clock = _FakeClock(1000.0)
        sim.presence_loops['VEH-HCM-001'] = pl
        return sim, pl, MagicMock()

    @staticmethod
    def _payload(name="request_stored_data_upload", **kw):
        return json.dumps({"commandId": "c1", "commandName": name, "value": 1, **kw}).encode()

    def test_trip_task_publishes_nothing_for_the_upload_request(self):
        sim, pl, client = self._setup("can")
        with patch.dict(os.environ, {"SIM_ID": "ab12cd34"}):
            sim.handle_command_message(client, 'VEH-HCM-001', self._payload(durationSeconds=120), "resp")
        client.publish.assert_not_called()
        self.assertEqual(pl._upload_hold_until, 0.0)

    def test_trip_task_still_answers_other_commands(self):
        sim, pl, client = self._setup("can")
        with patch.dict(os.environ, {"SIM_ID": "ab12cd34"}):
            sim.handle_command_message(client, 'VEH-HCM-001', self._payload("lock_all_doors"), "resp")
        client.publish.assert_called_once()

    def test_sidecar_answers_once_and_starts_the_hold(self):
        sim, pl, client = self._setup("can")
        with patch.dict(os.environ):
            os.environ.pop("SIM_ID", None)
            sim.handle_command_message(client, 'VEH-HCM-001', self._payload(durationSeconds=120), "resp")
        client.publish.assert_called_once()
        resp = json.loads(client.publish.call_args[0][1])
        self.assertEqual((resp["status"], resp["reason"]), ("SUCCEEDED", "storedDataUploadRequest held for 120 s"))
        self.assertEqual(pl._upload_hold_until, 1120.0)

    def test_reason_rounds_the_remaining_seconds(self):
        """A float clock must not report 3599 s for a 3600 s request (review cycle 3)."""
        sim, pl, client = self._setup("can")
        pl._monotonic_clock = _FakeClock(2786.6995059375154)
        self.assertEqual(pl.request_stored_data_upload(3600),
                         ("SUCCEEDED", "storedDataUploadRequest held for 3600 s"))

    def test_unparseable_payload_gets_one_failed_response(self):
        sim, pl, client = self._setup("can")
        sim.handle_command_message(client, 'VEH-HCM-001', b"not json", "resp")
        client.publish.assert_called_once()
        self.assertEqual(json.loads(client.publish.call_args[0][1])["status"], "FAILED")

    def test_presence_loop_on_command_uses_the_live_path_for_the_upload_request(self):
        sim, pl, client = self._setup("can")
        msg = MagicMock()
        msg.payload = self._payload(durationSeconds=120)
        with patch.dict(os.environ):
            os.environ.pop("SIM_ID", None)
            pl._on_command(client, None, msg)
        client.publish.assert_called_once()
        self.assertEqual(pl._upload_hold_until, 1120.0)

    def test_value_other_than_1_is_refused_and_starts_no_hold(self):
        """Security review: the sidecar mirrors T7.1's value contract (absent or 1)."""
        sim, pl, client = self._setup("can")
        with patch.dict(os.environ):
            os.environ.pop("SIM_ID", None)
            sim.handle_command_message(client, 'VEH-HCM-001', self._payload(durationSeconds=120, value=0), "resp")
        self.assertEqual(json.loads(client.publish.call_args[0][1])["status"], "FAILED")
        self.assertEqual(pl._upload_hold_until, 0.0)

    def test_bad_duration_reason_names_only_the_type(self):
        sim, pl, client = self._setup("can")
        status, reason = pl.request_stored_data_upload("x" * 500)
        self.assertEqual(status, "FAILED")
        self.assertNotIn("xxxx", reason)

    def test_mqtt_direct_worker_answers_failed(self):
        sim, pl, client = self._setup("mqtt_direct")
        with patch.dict(os.environ, {"SIM_ID": "ab12cd34"}):
            sim.handle_command_message(client, 'VEH-HCM-001', self._payload(durationSeconds=120), "resp")
        client.publish.assert_called_once()
        self.assertEqual(json.loads(client.publish.call_args[0][1])["status"], "FAILED")


if __name__ == '__main__':
    unittest.main()
