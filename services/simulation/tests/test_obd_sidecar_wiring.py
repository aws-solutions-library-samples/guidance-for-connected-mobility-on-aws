"""Tests for OBD ECU sidecar wiring in PresenceLoop (T2.2 wiring part).

Spec: .kiro/specs/2026-12-02-fwe-edge-interfaces/ D2 / T2.2.

Verifies:
  1. One OBDResponder per car, started only in the vehicle-ecu sidecar: a CAN writer and no
     SIM_ID (a fwe-simulator trip task has both a CAN writer after its trips and a SIM_ID).
  2. Powertrain from obd_powertrain(vehicle) → 'ev', 'hybrid' or 'ice'.
  3. fault_codes reads, per call, the map reconcile_fault_state last put on the bus (not a copy
     taken at construction), and never calls DynamoDB from the OBD thread.
  4. parked_values reads live vehicle state per call and covers every PID source.
  5. OBDResponder stopped in PresenceLoop.shutdown(); a start failure does NOT
     stop the presence loop.
  6. No change to ensure_uds_responder (single-Popen structural guard still passes).

Mutants tested (each must fail a test):
  - MUTANT-1: start OBDResponder even when can_writer is None → caught by test_no_obd_for_mqtt_direct
  - MUTANT-2: fault_codes reads map once at construction → caught by test_fault_codes_reads_per_call
  - MUTANT-3: OBDResponder not stopped on shutdown → caught by test_obd_stopped_on_shutdown
  - not stopped when run() ends → caught by test_obd_stopped_when_run_ends
  - MUTANT-4: powertrain always 'ice' → caught by test_powertrain_ev
  Review Groups 2-3 cycle 1 (Critical): gate reverted to `can_writer is not None` →
  test_no_obd_in_a_run_tied_trip_task; SIM_ID check dropped from is_presence_sidecar →
  test_is_presence_sidecar_reads_sim_id.
  Added by the architect (review of the coder's draft): fault codes read DynamoDB on each
  request → test_fault_codes_make_no_ddb_call; hybrid mapped to 'ice' →
  test_powertrain_hybrid; a parked value dropped → test_parked_values_cover_every_pid_source.
"""
from __future__ import annotations

import os
import sys
import threading
import unittest
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

# ---------------------------------------------------------------------------
# Guarded imports — collection must succeed even before the wiring exists.
# ---------------------------------------------------------------------------
try:
    from realtime_telemetry_simulator import (
        PresenceLoop,
        RealtimeTelemetrySimulator,
        vehicle_is_ev,
    )
    _IMPORT_ERROR: "Exception | None" = None
    # _obd_responder is an instance attribute; check for the helper methods instead.
    if not (hasattr(PresenceLoop, "_get_obd_fault_codes") and
            hasattr(PresenceLoop, "_get_obd_parked_values")):
        _IMPORT_ERROR = AttributeError(
            "PresenceLoop missing OBD wiring helpers (_get_obd_fault_codes / "
            "_get_obd_parked_values) — T2.2 not implemented"
        )
except Exception as _e:
    PresenceLoop = None  # type: ignore[assignment,misc]
    RealtimeTelemetrySimulator = None  # type: ignore[assignment,misc]
    vehicle_is_ev = None  # type: ignore[assignment]
    _IMPORT_ERROR = _e


def _require():
    if _IMPORT_ERROR is not None:
        raise _IMPORT_ERROR


_SAVED_SIM_ID = None


def setUpModule():
    """The ECU-expecting tests run as the sidecar: no SIM_ID in the environment."""
    global _SAVED_SIM_ID
    _SAVED_SIM_ID = os.environ.pop("SIM_ID", None)


def tearDownModule():
    if _SAVED_SIM_ID is not None:
        os.environ["SIM_ID"] = _SAVED_SIM_ID


# ---------------------------------------------------------------------------
# Minimal simulator / PresenceLoop factory (mirrors test_presence_fault_state.py)
# ---------------------------------------------------------------------------

def _make_simulator(mode: str = "can"):
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

    with patch("realtime_telemetry_simulator._spawn_uds_responder"):
        sim = RealtimeTelemetrySimulator.__new__(RealtimeTelemetrySimulator)

    sim.mode = mode
    sim.running = True
    sim.vehicle_states = {}
    sim.logger = MagicMock()
    sim.can_encoder = MagicMock()
    sim.can_encoder.encode.return_value = [MagicMock()]
    sim.can_writers = {}
    sim.can_writer = MagicMock()
    sim.region = "us-west-2"
    sim.iot_rule_name = "cms_test_iot_rule"
    sim.table_names = {}  # no DDB by default → early returns in heartbeat/reconcile
    sim.dynamodb = MagicMock()
    sim.command_request_topic = MagicMock(return_value="cms/commands/VEH/request")
    return sim


def _make_presence(vehicle_id: str = "VEH-OBD-001", mode: str = "can"):
    _require()
    sim = _make_simulator(mode=mode)
    mqtt = MagicMock()
    mqtt.disconnected = False
    mqtt.is_connected.return_value = True
    pl = PresenceLoop(sim, vehicle_id, mqtt)
    return pl, sim


def _fake_writer(channel: str = "vcan0"):
    w = MagicMock()
    w.channel = channel
    return w


def _stopped() -> threading.Event:
    """A threading.Event that is already set, so run() exits after one tick."""
    e = threading.Event()
    e.set()
    return e


# ---------------------------------------------------------------------------
# Replace OBDResponder in-process so run() doesn't create real CAN sockets.
# ---------------------------------------------------------------------------

class FakeOBD:
    """Minimal OBDResponder stand-in that records calls and captures init kwargs."""
    instances: "list[FakeOBD]"

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        cls.instances = []

    def __init__(self, channel, powertrain, fault_codes, parked_values, **kw):
        self.channel = channel
        self.powertrain = powertrain
        self.fault_codes = fault_codes
        self.parked_values = parked_values
        self.freshness_s = kw.get('freshness_s', 5.0)
        self.started = False
        self.stopped = False
        type(self).instances.append(self)

    def start(self):
        self.started = True

    def stop(self, timeout_s=3.0):
        self.stopped = True


def _make_fake_obd_class():
    """Return a fresh FakeOBD subclass with its own instances list."""
    cls = type("FakeOBD", (FakeOBD,), {"instances": []})
    return cls


# ===========================================================================
# T1: OBDResponder started only when can_writer is not None
# ===========================================================================

class TestOBDStartedOnlyWithCanWriter(unittest.TestCase):
    """MUTANT-1: start OBDResponder even with can_writer=None → test_no_obd_for_mqtt_direct fails."""

    def test_no_obd_for_mqtt_direct(self):
        """can_writer=None (MQTT-Direct): OBDResponder must NOT be constructed or started."""
        _require()
        pl, _sim = _make_presence()
        import obd_responder as _obd_mod
        FakeCls = _make_fake_obd_class()
        orig = _obd_mod.OBDResponder
        _obd_mod.OBDResponder = FakeCls
        import contextlib, io
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                pl.run(can_writer=None, idle_interval=0, _stop_event=_stopped())
        finally:
            _obd_mod.OBDResponder = orig

        self.assertEqual(len(FakeCls.instances), 0,
                         "OBDResponder must NOT be created when can_writer is None")
        self.assertIsNone(pl._obd_responder)
        # Not even attempted: a guard that relies on the start failing would log on every
        # MQTT-direct worker.
        self.assertNotIn("OBD ECU", out.getvalue())

    def test_no_obd_in_a_run_tied_trip_task(self):
        """A fwe-simulator trip task (SIM_ID set) reaches the presence loop with a CAN writer
        after its trips: it must not start a second ECU on the car's IDs."""
        _require()
        pl, _sim = _make_presence()
        pl.set_vehicle({"vehicleId": "VEH-OBD-TRIP", "fuelType": "gasoline"})
        import contextlib, io
        import obd_responder as _obd_mod
        FakeCls = _make_fake_obd_class()
        orig = _obd_mod.OBDResponder
        _obd_mod.OBDResponder = FakeCls
        out = io.StringIO()
        try:
            with patch.dict(os.environ, {"SIM_ID": "ab12cd34"}), contextlib.redirect_stdout(out):
                pl.run(can_writer=_fake_writer("vcan7"), idle_interval=0, _stop_event=_stopped())
        finally:
            _obd_mod.OBDResponder = orig
        self.assertEqual(FakeCls.instances, [])
        self.assertNotIn("OBD ECU", out.getvalue())

    def test_is_presence_sidecar_reads_sim_id(self):
        _require()
        from realtime_telemetry_simulator import is_presence_sidecar
        self.assertTrue(is_presence_sidecar({}))
        self.assertTrue(is_presence_sidecar({"SIM_ID": "  "}))
        self.assertFalse(is_presence_sidecar({"SIM_ID": "ab12cd34"}))

    def test_obd_started_with_can_writer(self):
        """can_writer not None (FWE sidecar): OBDResponder MUST be created and started."""
        _require()
        pl, _sim = _make_presence()
        pl.set_vehicle({"vehicleId": "VEH-OBD-001", "fuelType": "gasoline"})
        import obd_responder as _obd_mod
        FakeCls = _make_fake_obd_class()
        orig = _obd_mod.OBDResponder
        _obd_mod.OBDResponder = FakeCls
        try:
            writer = _fake_writer("vcan0")
            pl.run(can_writer=writer, idle_interval=0, _stop_event=_stopped())
        finally:
            _obd_mod.OBDResponder = orig

        self.assertEqual(len(FakeCls.instances), 1, "Expected exactly one OBDResponder")
        self.assertTrue(FakeCls.instances[0].started, "OBDResponder.start() must be called")
        # run() has ended, so the ECU it started is stopped again.
        self.assertTrue(FakeCls.instances[0].stopped)
        self.assertIsNone(pl._obd_responder)

    def test_obd_not_started_twice_while_one_runs(self):
        """run() must not create a second OBDResponder while one is running."""
        _require()
        pl, _sim = _make_presence()
        pl.set_vehicle({"vehicleId": "VEH-OBD-001", "fuelType": "gasoline"})
        import obd_responder as _obd_mod
        FakeCls = _make_fake_obd_class()
        running = FakeCls("vcan0", "ice", list, dict)
        running.start()
        pl._obd_responder = running
        orig = _obd_mod.OBDResponder
        _obd_mod.OBDResponder = FakeCls
        try:
            pl.run(can_writer=_fake_writer("vcan0"), idle_interval=0, _stop_event=_stopped())
        finally:
            _obd_mod.OBDResponder = orig

        self.assertEqual(FakeCls.instances, [running],
                         "run() must not create a new OBDResponder while one runs")

    def test_rerun_starts_a_fresh_ecu_after_the_first_stopped(self):
        _require()
        pl, _sim = _make_presence()
        pl.set_vehicle({"vehicleId": "VEH-OBD-001", "fuelType": "gasoline"})
        import obd_responder as _obd_mod
        FakeCls = _make_fake_obd_class()
        orig = _obd_mod.OBDResponder
        _obd_mod.OBDResponder = FakeCls
        try:
            writer = _fake_writer("vcan0")
            pl.run(can_writer=writer, idle_interval=0, _stop_event=_stopped())
            pl.run(can_writer=writer, idle_interval=0, _stop_event=_stopped())
        finally:
            _obd_mod.OBDResponder = orig

        self.assertEqual(len(FakeCls.instances), 2)
        self.assertTrue(all(o.stopped for o in FakeCls.instances))

    def test_channel_matches_writer_channel(self):
        """OBDResponder channel must equal can_writer.channel."""
        _require()
        pl, _sim = _make_presence()
        pl.set_vehicle({"vehicleId": "VEH-OBD-001", "fuelType": "gasoline"})
        import obd_responder as _obd_mod
        FakeCls = _make_fake_obd_class()
        orig = _obd_mod.OBDResponder
        _obd_mod.OBDResponder = FakeCls
        try:
            writer = _fake_writer("vcan3")
            pl.run(can_writer=writer, idle_interval=0, _stop_event=_stopped())
        finally:
            _obd_mod.OBDResponder = orig

        self.assertEqual(FakeCls.instances[0].channel, "vcan3")

    def test_freshness_s_is_2x_telemetry_interval_plus_5(self):
        """freshness_s passed to OBDResponder must be 2 * telemetry_interval + 5 (35 s at 15 s)."""
        _require()
        pl, sim = _make_presence()
        pl.set_vehicle({"vehicleId": "VEH-OBD-FRESH", "fuelType": "gasoline"})
        sim.telemetry_interval = 15
        import obd_responder as _obd_mod
        FakeCls = _make_fake_obd_class()
        orig = _obd_mod.OBDResponder
        _obd_mod.OBDResponder = FakeCls
        try:
            pl.run(can_writer=_fake_writer(), idle_interval=0, _stop_event=_stopped())
        finally:
            _obd_mod.OBDResponder = orig

        self.assertEqual(len(FakeCls.instances), 1)
        expected = 2 * 15 + 5  # 35 s
        self.assertEqual(FakeCls.instances[0].freshness_s, expected,
                         f"freshness_s must be 2*telemetry_interval+5={expected}s")


# ===========================================================================
# T2: Powertrain mapped from vehicle_is_ev
# ===========================================================================

class TestPowertrain(unittest.TestCase):
    """MUTANT-4: powertrain always 'ice' → test_powertrain_ev fails."""

    def _run_and_capture_powertrain(self, fuel_type: str) -> str:
        _require()
        pl, _sim = _make_presence()
        pl.set_vehicle({"vehicleId": "VEH-OBD-PT", "fuelType": fuel_type})
        import obd_responder as _obd_mod
        FakeCls = _make_fake_obd_class()
        orig = _obd_mod.OBDResponder
        _obd_mod.OBDResponder = FakeCls
        try:
            pl.run(can_writer=_fake_writer(), idle_interval=0, _stop_event=_stopped())
        finally:
            _obd_mod.OBDResponder = orig

        self.assertEqual(len(FakeCls.instances), 1)
        return FakeCls.instances[0].powertrain

    def test_powertrain_ev(self):
        """An EV fuel type must yield powertrain='ev'."""
        pt = self._run_and_capture_powertrain("electric")
        self.assertEqual(pt, "ev")

    def test_powertrain_ice(self):
        """A gasoline fuel type must yield powertrain='ice'."""
        pt = self._run_and_capture_powertrain("gasoline")
        self.assertEqual(pt, "ice")

    def test_powertrain_hybrid(self):
        """The registry's hybrid fuelType must yield powertrain='hybrid' (PID 0x5B answered)."""
        pt = self._run_and_capture_powertrain("hybrid")
        self.assertEqual(pt, "hybrid")

    def test_powertrain_diesel_is_ice(self):
        pt = self._run_and_capture_powertrain("diesel")
        self.assertEqual(pt, "ice")

    def test_powertrain_in_obd_pids_powertrains(self):
        """The captured powertrain must be a member of obd_pids.POWERTRAINS."""
        import obd_pids
        for fuel in ("electric", "gasoline", "hybrid", "diesel"):
            pt = self._run_and_capture_powertrain(fuel)
            self.assertIn(pt, obd_pids.POWERTRAINS,
                          f"powertrain {pt!r} not in obd_pids.POWERTRAINS")


# ===========================================================================
# T3: fault_codes reads dynamically per call, not a copy taken at start
# ===========================================================================

class TestFaultCodesDynamic(unittest.TestCase):
    """MUTANT-2: fault map read once at construction → the per-call tests fail."""

    @staticmethod
    def _reconcile(pl):
        with patch("realtime_telemetry_simulator.ensure_uds_responder") as ensure:
            pl.reconcile_fault_state()
        return ensure

    def test_fault_codes_reads_per_call(self):
        """_get_obd_fault_codes() reflects each reconcile, not the state at construction."""
        _require()
        pl, _sim = _make_presence()
        self.assertEqual(pl._get_obd_fault_codes(), [])

        pl._trip_uds_overlay = {
            "ECU1": {"req": "0x7E0", "resp": "0x7E8", "dtcs": ["P0300", "P0420"]},
        }
        ensure = self._reconcile(pl)
        codes = pl._get_obd_fault_codes()
        self.assertEqual(sorted(codes), ["P0300", "P0420"])
        # Same map as the UDS responder was given.
        self.assertEqual(ensure.call_args.args[0], pl._uds_map_on_bus)

        pl._trip_uds_overlay = {}
        self._reconcile(pl)
        self.assertEqual(pl._get_obd_fault_codes(), [])

    def test_fault_codes_are_strings_only(self):
        """A non-string code in the map is skipped rather than crashing mode 03 (security review)."""
        _require()
        pl, _sim = _make_presence()
        pl._uds_map_on_bus = {"ECU7": {"req": "0x7E6", "resp": "0x7EE", "dtcs": ["P0562", 562, None]}}
        self.assertEqual(pl._get_obd_fault_codes(), ["P0562"])

    def test_fault_codes_make_no_ddb_call(self):
        """The OBD thread must not read (or repair) the vehicle row: no _fault_state_uds_map call."""
        _require()
        pl, _sim = _make_presence()
        pl._trip_uds_overlay = {"ECU1": {"req": "0x7E0", "resp": "0x7E8", "dtcs": ["P0562"]}}
        self._reconcile(pl)
        with patch.object(pl, "_fault_state_uds_map", side_effect=AssertionError("DDB read")):
            self.assertEqual(pl._get_obd_fault_codes(), ["P0562"])

    def test_fault_codes_callable_passed_to_obd_reads_per_call(self):
        """The fault_codes callable passed to OBDResponder must read live state per invocation."""
        _require()
        pl, _sim = _make_presence()
        pl.set_vehicle({"vehicleId": "VEH-OBD-DYN", "fuelType": "gasoline"})
        import obd_responder as _obd_mod
        FakeCls = _make_fake_obd_class()
        orig = _obd_mod.OBDResponder
        _obd_mod.OBDResponder = FakeCls
        try:
            with patch("realtime_telemetry_simulator.ensure_uds_responder"):
                pl.run(can_writer=_fake_writer(), idle_interval=0, _stop_event=_stopped())
        finally:
            _obd_mod.OBDResponder = orig

        self.assertEqual(len(FakeCls.instances), 1)
        fc = FakeCls.instances[0].fault_codes
        self.assertEqual(fc(), [])

        pl._trip_uds_overlay = {
            "ECU1": {"req": "0x7E0", "resp": "0x7E8", "dtcs": ["P0217"]},
        }
        self._reconcile(pl)
        self.assertEqual(fc(), ["P0217"],
                         "fault_codes() must read live state, not a snapshot taken at construction")


# ===========================================================================
# T4: parked_values reads live vehicle state per call
# ===========================================================================

class TestParkedValues(unittest.TestCase):

    def test_parked_values_reads_per_call(self):
        """_get_obd_parked_values() must reflect current vehicle_state per call."""
        _require()
        pl, _sim = _make_presence()

        pv1 = pl._get_obd_parked_values()
        self.assertEqual(pv1[("ECM_Engine_1", "VehicleSpeed")], 0.0)
        self.assertEqual(pv1[("ECM_Engine_1", "EngineRPM")], 0.0)
        self.assertAlmostEqual(pv1[("BMS_EV", "StateOfCharge")], 85.0)  # default soc_base

        # Mutate vehicle_state; next call must reflect change
        pl.vehicle_state.soc_base = 42.0
        pl.vehicle_state.battery_voltage_base = 11.5
        pv2 = pl._get_obd_parked_values()
        self.assertAlmostEqual(pv2[("BMS_EV", "StateOfCharge")], 42.0)
        self.assertAlmostEqual(pv2[("BMS_Battery", "BatteryVoltage")], 11.5)

    def test_parked_values_uses_obd_pids_source_keys(self):
        """Every key in _get_obd_parked_values() must be a source key in obd_pids.PIDS."""
        _require()
        import obd_pids
        pl, _ = _make_presence()
        pv = pl._get_obd_parked_values()
        all_sources = {spec.source for spec in obd_pids.PIDS.values()}
        for key in pv:
            self.assertIn(key, all_sources,
                          f"parked_values key {key!r} not in obd_pids source keys")

    def test_parked_values_cover_every_pid_source(self):
        """Every PID's source has a parked value, so a parked car answers every supported PID."""
        _require()
        import obd_pids
        pl, _ = _make_presence()
        pv = pl._get_obd_parked_values()
        missing = sorted({spec.source for spec in obd_pids.PIDS.values()} - set(pv))
        self.assertEqual(missing, [])

    def test_parked_values_speed_rpm_zero(self):
        """Speed and RPM must always be 0 in parked state."""
        _require()
        pl, _ = _make_presence()
        pv = pl._get_obd_parked_values()
        self.assertEqual(pv[("ECM_Engine_1", "VehicleSpeed")], 0.0)
        self.assertEqual(pv[("ECM_Engine_1", "EngineRPM")], 0.0)

    def test_parked_values_callable_passed_to_obd_reads_per_call(self):
        """The parked_values callable passed to OBDResponder reads live vehicle_state."""
        _require()
        pl, _sim = _make_presence()
        pl.set_vehicle({"vehicleId": "VEH-OBD-PV", "fuelType": "gasoline"})
        import obd_responder as _obd_mod
        FakeCls = _make_fake_obd_class()
        orig = _obd_mod.OBDResponder
        _obd_mod.OBDResponder = FakeCls
        try:
            pl.run(can_writer=_fake_writer(), idle_interval=0, _stop_event=_stopped())
        finally:
            _obd_mod.OBDResponder = orig

        self.assertEqual(len(FakeCls.instances), 1)
        pv_fn = FakeCls.instances[0].parked_values

        result1 = pv_fn()
        soc1 = result1[("BMS_EV", "StateOfCharge")]

        # Mutate vehicle state after construction
        pl.vehicle_state.soc_base = soc1 + 10.0
        result2 = pv_fn()
        soc2 = result2[("BMS_EV", "StateOfCharge")]

        self.assertAlmostEqual(soc2, soc1 + 10.0,
                               msg="parked_values callable must read live state per call")


# ===========================================================================
# T5: OBDResponder stopped on shutdown; start failure does not stop loop
# ===========================================================================

class TestShutdownAndFailure(unittest.TestCase):
    """MUTANT-3: not stopped on shutdown → test_obd_stopped_on_shutdown fails."""

    def test_obd_stopped_when_run_ends(self):
        """The OBD ECU lives as long as run(): it is stopped when the loop exits."""
        _require()
        pl, _sim = _make_presence()
        pl.set_vehicle({"vehicleId": "VEH-OBD-END", "fuelType": "gasoline"})
        import obd_responder as _obd_mod
        FakeCls = _make_fake_obd_class()
        orig = _obd_mod.OBDResponder
        _obd_mod.OBDResponder = FakeCls
        try:
            pl.run(can_writer=_fake_writer(), idle_interval=0, _stop_event=_stopped())
        finally:
            _obd_mod.OBDResponder = orig

        self.assertEqual(len(FakeCls.instances), 1)
        self.assertTrue(FakeCls.instances[0].stopped, "run() must stop the OBD ECU when it ends")
        self.assertIsNone(pl._obd_responder)

    def test_obd_stopped_on_shutdown(self):
        """shutdown() must call stop() on a running OBDResponder (run() may have raised)."""
        _require()
        pl, _sim = _make_presence()
        FakeCls = _make_fake_obd_class()
        obd = FakeCls("vcan0", "ice", list, dict)
        obd.start()
        pl._obd_responder = obd
        self.assertFalse(obd.stopped)

        pl.shutdown()

        self.assertTrue(obd.stopped, "shutdown() must call OBDResponder.stop()")
        self.assertIsNone(pl._obd_responder, "_obd_responder must be None after shutdown")

    def test_start_failure_does_not_stop_presence_loop(self):
        """A crash in OBDResponder.__init__ must not propagate out of run()."""
        _require()
        pl, _sim = _make_presence()
        pl.set_vehicle({"vehicleId": "VEH-OBD-FAIL", "fuelType": "gasoline"})
        import obd_responder as _obd_mod
        orig = _obd_mod.OBDResponder

        class BrokenOBD:
            def __init__(self, **kwargs):
                raise RuntimeError("Simulated CAN bus not found")
            def start(self): pass
            def stop(self, timeout_s=3.0): pass

        _obd_mod.OBDResponder = BrokenOBD
        try:
            # Must not raise
            pl.run(can_writer=_fake_writer(), idle_interval=0, _stop_event=_stopped())
        finally:
            _obd_mod.OBDResponder = orig

        # _obd_responder stays None after a failed start
        self.assertIsNone(pl._obd_responder)

    def test_no_obd_stopped_when_none(self):
        """shutdown() on a loop that never started OBD (None writer) must not raise."""
        _require()
        pl, _sim = _make_presence()
        pl.run(can_writer=None, idle_interval=0, _stop_event=_stopped())
        # Must not raise
        pl.shutdown()
        self.assertIsNone(pl._obd_responder)


# ===========================================================================
# T6: Structural guard — single-Popen contract still passes
# ===========================================================================

class TestSinglePopenGuard(unittest.TestCase):
    """Ensure adding OBD wiring did not introduce a second subprocess.Popen site."""

    def test_single_popen_site(self):
        """realtime_telemetry_simulator.py must still have exactly one Popen call."""
        import ast
        import pathlib
        src = pathlib.Path(_SIM_DIR, "realtime_telemetry_simulator.py").read_text()
        tree = ast.parse(src)
        popen_calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "Popen")
                or (isinstance(node.func, ast.Name) and node.func.id == "Popen")
            )
        ]
        self.assertEqual(
            len(popen_calls), 1,
            f"Expected exactly 1 Popen call in realtime_telemetry_simulator.py; "
            f"found {len(popen_calls)}: lines {[n.lineno for n in popen_calls]}",
        )




# ===========================================================================
# The sidecar marker against the launch paths that set it
# ===========================================================================

class TestSidecarMarkerMatchesTheLaunchPaths(unittest.TestCase):
    """is_presence_sidecar keys on SIM_ID. Pin that the simulation Lambda gives every
    fwe-simulator trip task a SIM_ID and never gives one to the vehicle-ecu sidecar."""

    @classmethod
    def setUpClass(cls):
        lam = os.path.normpath(os.path.join(_SIM_DIR, "lambda"))
        conn = os.path.normpath(os.path.join(_SIM_DIR, "..", "connectors", "oem1"))
        cls._added_paths = [p for p in (lam, conn) if p not in sys.path]
        for p in cls._added_paths:
            sys.path.insert(0, p)
        cls._env = patch.dict(os.environ)
        cls._env.start()
        for k, v in {
            "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1", "DEPLOYMENT_STAGE": "test",
            "ECS_CLUSTER": "test-cluster",
            "WORKER_TASK_DEF": "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1",
            "WORKER_SUBNETS": "subnet-aaa,subnet-bbb", "WORKER_SECURITY_GROUP": "sg-zzz",
            "SIMULATIONS_TABLE": "cms-test-simulations", "FWE_TASK_DEF": "cms-test-fwe-agent",
            "FWE_SIM_TASK_DEF": "cms-test-fwe-simulator",
        }.items():
            os.environ.setdefault(k, v)
        import simulation_lambda
        cls.lam = simulation_lambda

    @classmethod
    def tearDownClass(cls):
        cls._env.stop()
        for p in cls._added_paths:
            if p in sys.path:
                sys.path.remove(p)

    def test_vehicle_ecu_override_has_no_sim_id(self):
        _agent, ecu = self.lam._build_fwe_container_overrides(
            "VEH-1", "VIN1", "vcan3", "gasoline", idle_coords=(47.6, -122.3))
        self.assertEqual(ecu["name"], "vehicle-ecu")
        self.assertNotIn("SIM_ID", {e["name"] for e in ecu["environment"]})

    def test_trip_task_env_carries_sim_id(self):
        import inspect
        src = inspect.getsource(self.lam._start)
        self.assertIn('{"name": "SIM_ID", "value": sim_id}', src)
        self.assertIn("sim_env = env_overrides", src)
        # prompt 303: the trip task's argv is `args` plus the car's start coordinates.
        self.assertIn('{"name": "fwe-simulator", "command": trip_task_args, "environment": sim_env}', src)

    def test_vehicle_ecu_task_definition_sets_no_sim_id(self):
        stack = os.path.normpath(os.path.join(_SIM_DIR, "..", "..", "deployment", "stacks", "simulation_stack.py"))
        self.assertNotIn("SIM_ID", open(stack).read())


if __name__ == "__main__":
    unittest.main()
