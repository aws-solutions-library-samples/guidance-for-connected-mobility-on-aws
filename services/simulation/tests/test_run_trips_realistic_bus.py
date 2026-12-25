# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T2.2: sidecar plays realistic trips through A1's session (spec 2026-12-07-fwe-realistic-bus-switch).

Mutants (each caught by the named test):
  M10  sidecar starts a realistic trip at or after untilMs
       -> test_m10_at_until_ms_not_realistic
  M11  safety_rate not 0 on a realistic trip, including its first tick
       -> test_m11_safety_rate_zero_on_first_tick
  M12a an intent without the key starts a session
       -> test_m12a_no_key_no_session (also: golden pin)
  M12b a malformed key fails the drive (should not)
       -> test_m12b_malformed_key_drive_runs
  M13a the overrun abort fires on a scenario run (see test_scenario_session.py)
  M13b the overrun abort never fires above 5 % (see test_scenario_session.py)
  M21  realistic_bus_until_ms not in _OVERRIDABLE_SIM_ATTRS
       -> test_m21_until_ms_restored_after_run
  M23a completed written between trips
       -> test_m23a_no_completed_between_trips
  M23b no partial when later trip runs today's bus
       -> test_m23b_partial_when_window_closes_mid_run
  M23c trip after abort plays realistic
       -> test_m23c_trip_after_abort_not_realistic
  M23d run with no realistic trip keeps on (skipped not written)
       -> test_m23d_window_ended_on_first_trip_writes_skipped
  M23e skipped/window_ended written only at run end, not at trip boundary
       -> test_lifecycle_window_ended_written_before_first_generate
  M23f partial written only at run end, not at trip 2 boundary
       -> test_lifecycle_partial_at_trip2_boundary_nothing_after
  M23g completed written for a stopped run
       -> test_lifecycle_stopped_mid_realistic_trip_no_terminal,
          test_lifecycle_all_realistic_stopped_between_trips_no_completed
  M23h tripsPlayed counts a trip whose session failed to start
       -> test_lifecycle_session_start_failed_trips_played_zero
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time as _time_module
from decimal import Decimal
from typing import Any, List
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_SERVICES = os.path.dirname(_SIM_DIR)
_FIXTURES = os.path.join(_HERE, 'fixtures')
for _d in (_SIM_DIR, _SERVICES):
    if _d not in sys.path:
        sys.path.insert(0, _d)

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import realtime_telemetry_simulator as rts  # noqa: E402
from can_encoder import CANEncoder  # noqa: E402

_ICE = {
    "vehicleId": "VEH-RB", "vin": "MRDREALBUS000001",
    "make": "Meridian", "model": "Azimuth",
    "mileage": 8000, "fuelType": "gasoline",
    "location": {"latitude": 47.6, "longitude": -122.3},
}


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------

class _Writer:
    channel = "vcan0"
    interface = "virtual"

    def __init__(self):
        self.sent: List[Any] = []

    def send(self, frames):
        self.sent.append(list(frames))


class _FakeSession:
    instances: List[Any] = []

    def __init__(self, **kw):
        self.kw = kw
        self.log: List[Any] = []
        self.active = True
        _FakeSession.instances.append(self)

    def start(self):
        self.log.append("start")

    def on_tick(self, per_message):
        self.log.append(("tick", len(per_message)))
        return []

    def end_motion(self):
        self.log.append("end_motion")

    def close(self):
        self.log.append("close")


class _RecordingRunRow:
    def __init__(self):
        self.calls: List[Any] = []
        self._aborted = False

    def trip_started(self, realistic: bool):
        self.calls.append(("trip_started", realistic))

    def trip_finished(self):
        self.calls.append(("trip_finished",))

    def mark(self, status: str, reason=None, **fields):
        if self._aborted:
            return
        if status == 'aborted':
            self._aborted = True
        if status not in ('running', 'completed'):
            self.calls.append(("mark", status, reason))

    def run_finished(self, all_trips_completed: bool = False):
        self.calls.append(("run_finished", all_trips_completed))

    def add_event(self, event):
        pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ROUTE = [
    {"lat": 47.6 + k * 0.002, "lng": -122.3} for k in range(3)
]


def _make_gen(trips_state=None, safety_capture=None):
    """Deterministic generator: drives one trip through 3 route points."""
    _state = trips_state or {"n": 0}

    def gen(_self, vehicle, vs, force=False, parked=False):
        _state["n"] += 1
        if safety_capture is not None:
            safety_capture.append(getattr(vs, 'safety_rate', None))
        if not vs.route:
            vs.route = list(_ROUTE)
            vs.route_index = 0
            vs.trip_started = True
            vs.engine_on = True
        else:
            vs.route_index = min(vs.route_index + 1, len(vs.route) - 1)
        ignition_on = vs.route_index < len(vs.route) - 1
        return {
            "ignitionOn": ignition_on,
            "speed": 30.0 if ignition_on else 0.0,
            "timestamp": 1000 * _state["n"],
            "lat": vs.route[vs.route_index]["lat"],
            "lng": vs.route[vs.route_index]["lng"],
            "heading": 10.0,
        }
    return gen


def _make_pl(until_ms=None, bad_intent=False, scenario=None, seed=0):
    """Build a PresenceLoop with optional realistic_bus_until_ms override applied."""
    sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.mode = "can"
    sim.running = True
    sim.telemetry_interval = 15
    sim.iot_rule_name = "test_rule"
    sim.charge_plan = None
    sim._last_telemetry = {}
    sim.can_encoder = CANEncoder()
    sim.can_writer = _Writer()
    sim.can_writers = {}
    sim.scenario_name = scenario
    sim.scenario_seed = seed
    if until_ms is not None:
        sim.realistic_bus_until_ms = until_ms
    if bad_intent:
        sim.realistic_bus_bad_intent = True

    pl = rts.PresenceLoop.__new__(rts.PresenceLoop)
    pl._simulator = sim
    pl._vehicle_id = _ICE["vehicleId"]
    pl.vehicle_state = rts.VehicleState()
    pl._vehicle = _ICE
    pl._force_maintenance_alert = False
    pl._trip_uds_overlay = {}
    pl._mqtt_client = MagicMock()
    pl._mqtt_client.disconnected = False
    pl._current_sim_id = "sim-rb-1"
    pl._simulations_table = lambda: None
    return pl, sim


def _reset_route(pl):
    orig_reset = pl.vehicle_state.reset

    def reset():
        orig_reset()
        pl.vehicle_state.route = []
    pl.vehicle_state.reset = reset


# ---------------------------------------------------------------------------
# Golden pin (M12a, D13)
# ---------------------------------------------------------------------------

def test_golden_pin_no_realistic_bus_key():
    """An intent WITHOUT realisticBus reproduces the recorded frames exactly."""
    golden_path = os.path.join(_FIXTURES, 'a1b_frames_golden.json')
    recorder_dir = _FIXTURES

    sys.path.insert(0, recorder_dir)
    try:
        from record_a1b_frames_golden import record
    finally:
        sys.path.pop(0)

    worktree = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
    result = record(worktree)

    with open(golden_path) as f:
        golden = json.load(f)

    # Frames must match exactly (count, sha256, and frame list).
    assert result['count'] == golden['count'], (
        f"frame count: got {result['count']}, expected {golden['count']}"
    )
    assert result['sha256'] == golden['sha256'], (
        f"sha256 mismatch: got {result['sha256']}"
    )
    assert result['overrides'] == golden['overrides'], (
        f"overrides differ: {result['overrides']} vs {golden['overrides']}"
    )
    assert result['after'] == golden['after'], (
        f"after-state differs: {result['after']} vs {golden['after']}"
    )


# ---------------------------------------------------------------------------
# M12a: no key → no session
# ---------------------------------------------------------------------------

def test_m12a_no_key_no_session():
    """PresenceLoop with no realisticBus key (and no scenario) starts no session."""
    _FakeSession.instances = []
    pl, sim = _make_pl(until_ms=None)
    _reset_route(pl)
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data', _make_gen()), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'):
        pl.run_trips(1)
    assert _FakeSession.instances == [], "No session must start when realisticBus key absent"


def test_m12a_second_intent_no_key_no_session():
    """After an intent with the key, an intent without it on the same loop starts no session."""
    _FakeSession.instances = []
    pl, sim = _make_pl(until_ms=0)   # first run: has key
    _reset_route(pl)
    trips_state = {"n": 0}
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data',
                      _make_gen(trips_state)), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'):
        pl.run_trips(1)

    first_count = len(_FakeSession.instances)

    # Simulate the override being restored (as _restore_trip_overrides does).
    if hasattr(sim, 'realistic_bus_until_ms'):
        del sim.realistic_bus_until_ms

    # Second run: no key
    pl.vehicle_state = rts.VehicleState()
    pl._current_sim_id = "sim-rb-2"
    _FakeSession.instances.clear()
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data',
                      _make_gen({"n": 100})), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'):
        pl.run_trips(1)
    assert _FakeSession.instances == [], (
        "Second intent without realisticBus key must NOT start a session "
        f"(first run had {first_count} session(s))"
    )


# ---------------------------------------------------------------------------
# M11: safety_rate = 0 BEFORE the first generate
# ---------------------------------------------------------------------------

def test_m11_safety_rate_zero_on_first_tick():
    """Realistic trip sets vs.safety_rate=0 before the first generate (M11)."""
    safety_caps: List[Any] = []
    pl, sim = _make_pl(until_ms=0)
    pl.vehicle_state.safety_rate = 1.0   # explicit starting value
    _reset_route(pl)

    _FakeSession.instances = []
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data',
                      _make_gen(safety_capture=safety_caps)), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'):
        pl.run_trips(1)

    assert safety_caps, "generate must have been called"
    # The FIRST generate call must see safety_rate == 0 (set at boundary).
    assert safety_caps[0] == 0.0, (
        f"First generate must see safety_rate=0, got {safety_caps[0]} (M11: pin applied after)"
    )


def test_safety_rate_restored_after_realistic_trip():
    """vs.safety_rate is restored to its pre-trip value after ignition-off."""
    safety_caps: List[Any] = []
    pl, sim = _make_pl(until_ms=0)
    pl.vehicle_state.safety_rate = 0.3   # a non-zero pre-trip rate
    _reset_route(pl)

    _FakeSession.instances = []
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data',
                      _make_gen(safety_capture=safety_caps)), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'):
        pl.run_trips(1)

    # First tick must have been 0.
    assert safety_caps[0] == 0.0
    # After the trip, vs.safety_rate should be back to 0.3.
    assert pl.vehicle_state.safety_rate == pytest_approx(0.3), (
        f"safety_rate should be restored to 0.3, got {pl.vehicle_state.safety_rate}"
    )


# ---------------------------------------------------------------------------
# M10: at or after until_ms → NOT realistic
# ---------------------------------------------------------------------------

def test_m10_at_until_ms_not_realistic():
    """A trip that starts at exactly until_ms is NOT realistic (must be strictly <)."""
    safety_caps: List[Any] = []
    _fixed_ms = 1_700_000_000_000
    pl, sim = _make_pl(until_ms=_fixed_ms)   # until_ms == now_ms → window ended
    pl.vehicle_state.safety_rate = 1.0
    _reset_route(pl)

    _FakeSession.instances = []
    # Freeze time so now_ms == until_ms exactly.
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data',
                      _make_gen(safety_capture=safety_caps)), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'), \
         patch('time.time', return_value=_fixed_ms / 1000.0):
        pl.run_trips(1)

    assert safety_caps, "generate must have been called"
    # Trip should NOT be realistic → safety_rate unchanged from 1.0
    assert safety_caps[0] == 1.0, (
        f"At exactly until_ms the trip should NOT be realistic (M10: ≤ vs <), "
        f"got safety_rate={safety_caps[0]}"
    )
    assert _FakeSession.instances == [], "No session should start when window ended"


# ---------------------------------------------------------------------------
# M21: realistic_bus_until_ms in _OVERRIDABLE_SIM_ATTRS (restored after run)
# ---------------------------------------------------------------------------

def test_m21_until_ms_restored_after_run():
    """realistic_bus_until_ms is in _OVERRIDABLE_SIM_ATTRS and restored after a run (M21)."""
    # The attr must be in _OVERRIDABLE_SIM_ATTRS so snapshot/restore works.
    assert 'realistic_bus_until_ms' in rts.PresenceLoop._OVERRIDABLE_SIM_ATTRS, (
        "realistic_bus_until_ms must be in _OVERRIDABLE_SIM_ATTRS (M21)"
    )
    assert 'realistic_bus_bad_intent' in rts.PresenceLoop._OVERRIDABLE_SIM_ATTRS, (
        "realistic_bus_bad_intent must be in _OVERRIDABLE_SIM_ATTRS"
    )

    # Verify that after _apply + _restore, the attr is gone.
    pl, sim = _make_pl()
    snap = pl._snapshot_sim_attrs()
    sim.realistic_bus_until_ms = 99999
    pl._restore_trip_overrides(snap)
    assert not hasattr(sim, 'realistic_bus_until_ms'), (
        "realistic_bus_until_ms must be removed by restore when it was absent before (M21)"
    )


# ---------------------------------------------------------------------------
# M12b: malformed key → drive runs, row skipped/bad_intent
# ---------------------------------------------------------------------------

def _run_bad_intent(raw_rb_value):
    """Helper: build a pl, resolve an intent with the given realisticBus value."""
    pl, sim = _make_pl()
    pl._ROUTE_LENGTH_MIN = 5
    pl._ROUTE_LENGTH_MAX = 60
    overrides, _ = pl._resolve_trip_overrides(
        {"simulationId": "s1", "realisticBus": raw_rb_value}
    )
    return overrides


def test_m12b_malformed_not_a_dict():
    ovr = _run_bad_intent("on")
    assert 'realistic_bus_until_ms' not in ovr
    assert ovr.get('realistic_bus_bad_intent') is True


def test_m12b_malformed_missing_until_ms():
    ovr = _run_bad_intent({})
    assert 'realistic_bus_until_ms' not in ovr
    assert ovr.get('realistic_bus_bad_intent') is True


def test_m12b_malformed_bool_until_ms():
    ovr = _run_bad_intent({"untilMs": True})
    assert ovr.get('realistic_bus_bad_intent') is True


def test_m12b_malformed_string_until_ms():
    ovr = _run_bad_intent({"untilMs": "12345"})
    assert ovr.get('realistic_bus_bad_intent') is True


def test_m12b_malformed_negative_until_ms():
    ovr = _run_bad_intent({"untilMs": -1})
    assert ovr.get('realistic_bus_bad_intent') is True


def test_m12b_valid_int_until_ms():
    ovr = _run_bad_intent({"untilMs": 1700000000000})
    assert ovr.get('realistic_bus_until_ms') == 1700000000000
    assert 'realistic_bus_bad_intent' not in ovr


def test_m12b_valid_decimal_until_ms():
    ovr = _run_bad_intent({"untilMs": Decimal("1700000000000")})
    assert ovr.get('realistic_bus_until_ms') == 1700000000000
    assert 'realistic_bus_bad_intent' not in ovr


def test_m12b_valid_zero_until_ms():
    ovr = _run_bad_intent({"untilMs": 0})
    assert ovr.get('realistic_bus_until_ms') == 0
    assert 'realistic_bus_bad_intent' not in ovr


def test_m12b_bad_intent_drive_runs():
    """A malformed intent doesn't abort the drive (trip still runs)."""
    pl, sim = _make_pl(bad_intent=True)
    _reset_route(pl)
    trips_ran = []
    _FakeSession.instances = []
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data', _make_gen()), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'):
        pl.run_trips(1)
    # Drive completed: at least one frame was sent.
    assert sim.can_writer.sent, "Drive must run even with bad_intent"
    assert _FakeSession.instances == [], "No session for bad_intent"


# ---------------------------------------------------------------------------
# scenarioSeed read on a realistic drive
# ---------------------------------------------------------------------------

def test_scenario_seed_read_on_realistic_drive():
    """scenarioSeed is set in overrides for a realistic-bus intent."""
    pl, sim = _make_pl()
    pl._ROUTE_LENGTH_MIN = 5
    pl._ROUTE_LENGTH_MAX = 60
    ovr, _ = pl._resolve_trip_overrides(
        {"simulationId": "s1", "realisticBus": {"untilMs": 0}, "scenarioSeed": 42}
    )
    assert ovr.get('scenario_seed') == 42


def test_scenario_seed_defaults_to_zero_when_absent():
    pl, sim = _make_pl()
    pl._ROUTE_LENGTH_MIN = 5
    pl._ROUTE_LENGTH_MAX = 60
    ovr, _ = pl._resolve_trip_overrides(
        {"simulationId": "s1", "realisticBus": {"untilMs": 0}}
    )
    assert ovr.get('scenario_seed') == 0


# ---------------------------------------------------------------------------
# M23b: partial when window closes mid-run
# ---------------------------------------------------------------------------

def test_m23b_partial_when_window_closes_mid_run():
    """Trip 1 realistic, trip 2 not (until_ms passes) → row ends partial (M23b)."""
    written: list = []

    class _TrackingRow(rts._RealisticBusRunRow):
        def _write(self, **fields):
            written.append(dict(fields))

    # time.time() advances: trip1 starts before until_ms, trip2 at or after.
    _until_ms = 1_000_000  # fixed future ms
    _times = iter([
        _until_ms / 1000.0 - 1,   # trip 1 boundary check → before → realistic
        _until_ms / 1000.0,        # trip 2 boundary check → at → NOT realistic
        _until_ms / 1000.0,        # (extra calls)
        _until_ms / 1000.0,
    ])

    trips_state = {"n": 0}
    pl, sim = _make_pl(until_ms=_until_ms)
    _reset_route(pl)

    _FakeSession.instances = []
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data',
                      _make_gen(trips_state)), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'), \
         patch('time.time', side_effect=_times):
        # Inject our tracking row.
        orig_run_trips = pl.run_trips

        def _patched_run_trips(trips_count, can_writer=None):
            # Monkey-patch the row creation inside run_trips
            pl._simulations_table = lambda: _MockTable(written_rows=written_rows)
            return orig_run_trips(trips_count, can_writer=can_writer)

        written_rows = []
        rr = _TrackingRow(None, 'sim-rb-1')
        with patch.object(rts, '_RealisticBusRunRow', return_value=rr):
            pl.run_trips(2)

    # run_finished should have written partial.
    terminal = [d for d in written if d.get('status') in ('completed', 'partial', 'skipped')]
    assert terminal, f"No terminal status written; all writes: {written}"
    last_terminal = terminal[-1]
    assert last_terminal.get('status') == 'partial', (
        f"Expected partial, got {last_terminal} (M23b: partial not written)"
    )


# ---------------------------------------------------------------------------
# M23d: first trip after until_ms → skipped/window_ended
# ---------------------------------------------------------------------------

def test_m23d_window_ended_on_first_trip_writes_skipped():
    """When first trip starts after until_ms, row is skipped/window_ended (M23d)."""
    written: list = []

    class _TrackingRow(rts._RealisticBusRunRow):
        def _write(self, **fields):
            written.append(dict(fields))

    _until_ms = 1_000_000
    _times = iter([
        _until_ms / 1000.0,       # first trip at exactly until_ms → NOT realistic
        _until_ms / 1000.0,
    ])

    pl, sim = _make_pl(until_ms=_until_ms)
    _reset_route(pl)

    _FakeSession.instances = []
    rr = _TrackingRow(None, 'sim-rb-1')
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data', _make_gen()), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'), \
         patch('time.time', side_effect=_times), \
         patch.object(rts, '_RealisticBusRunRow', return_value=rr):
        pl.run_trips(1)

    terminal = [d for d in written if d.get('status') in ('completed', 'partial', 'skipped')]
    assert terminal, f"No terminal status written; all writes: {written}"
    last = terminal[-1]
    assert last.get('status') == 'skipped', (
        f"Expected skipped, got {last} (M23d: run with no realistic trip must write skipped)"
    )
    assert last.get('reason') == 'window_ended', (
        f"Expected reason='window_ended', got {last.get('reason')}"
    )


# ---------------------------------------------------------------------------
# M23a: completed ONLY at run end, not between trips
# ---------------------------------------------------------------------------

def test_m23a_no_completed_between_trips():
    """run_finished() writes completed only after the last trip, not between trips (M23a)."""
    written: list = []

    class _TrackingRow(rts._RealisticBusRunRow):
        def _write(self, **fields):
            written.append(dict(fields))

    pl, sim = _make_pl(until_ms=0)
    _reset_route(pl)
    trips_state = {"n": 0}

    _FakeSession.instances = []
    rr = _TrackingRow(None, 'sim-rb-1')
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data',
                      _make_gen(trips_state)), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'), \
         patch.object(rts, '_RealisticBusRunRow', return_value=rr):
        pl.run_trips(2)

    # Completed should appear ONCE at the very end, not twice.
    completed_writes = [d for d in written if d.get('status') == 'completed']
    assert len(completed_writes) == 1, (
        f"'completed' written {len(completed_writes)} times; expected once at run end (M23a)"
    )
    # The completed write must be the last status write.
    status_writes = [d for d in written if 'status' in d]
    assert status_writes[-1].get('status') == 'completed', (
        f"'completed' must be the last status write, got {status_writes}"
    )


# ---------------------------------------------------------------------------
# M23c: trip after abort NOT realistic
# ---------------------------------------------------------------------------

def test_m23c_trip_after_abort_not_realistic():
    """After a session abort, later trips do NOT play the realistic bus (M23c)."""
    safety_caps: list = []
    written: list = []

    class _AbortingSession(_FakeSession):
        def start(self):
            super().start()
            # Trigger abort immediately.
            if self.kw.get('run_row') is not None:
                self.kw['run_row'].mark('aborted', reason='overruns')

    class _TrackingRow(rts._RealisticBusRunRow):
        def _write(self, **fields):
            written.append(dict(fields))

    pl, sim = _make_pl(until_ms=0)
    pl.vehicle_state.safety_rate = 1.0
    _reset_route(pl)
    trips_state = {"n": 0}
    _FakeSession.instances = []
    rr = _TrackingRow(None, 'sim-rb-1')
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data',
                      _make_gen(trips_state, safety_capture=safety_caps)), \
         patch('scenarios.session.ScenarioSession', _AbortingSession), \
         patch('time.sleep'), \
         patch.object(rts, '_RealisticBusRunRow', return_value=rr):
        pl.run_trips(2)

    # Trip 1 starts realistic (safety_rate first tick = 0).
    assert safety_caps, "generate must have been called"
    assert safety_caps[0] == 0.0, f"Trip 1 should be realistic; first tick safety_rate={safety_caps[0]}"

    # With route len=3: trip 1 uses gen calls 0,1,2,3 (last is the final ignition-off gen).
    # Trip 2 starts at gen call 4 (index 4). That's the FIRST tick of trip 2.
    # With the abort check in place, trip 2 is NOT realistic → safety_caps[4] == 1.0.
    # Mutant M23c removes the abort check → trip 2 IS realistic → safety_caps[4] == 0.0.
    trip2_first_tick_idx = 4  # 3 route points = calls 0,1,2 + final call 3
    assert len(safety_caps) > trip2_first_tick_idx, (
        f"Need at least {trip2_first_tick_idx+1} gen calls, got {len(safety_caps)}"
    )
    assert safety_caps[trip2_first_tick_idx] == 1.0, (
        f"Trip 2 after abort should NOT be realistic (safety_rate=1.0 on first tick), "
        f"got {safety_caps[trip2_first_tick_idx]} (M23c)"
    )

    # run_finished must write 'aborted', not 'completed'.
    aborted_writes = [d for d in written if d.get('status') == 'aborted']
    assert aborted_writes, f"Expected aborted write; got {written} (M23c)"


# ---------------------------------------------------------------------------
# Completed at run end
# ---------------------------------------------------------------------------

def test_completed_at_run_end_all_realistic():
    """When every trip was realistic, run_finished() writes completed."""
    written: list = []

    class _TrackingRow(rts._RealisticBusRunRow):
        def _write(self, **fields):
            written.append(dict(fields))

    pl, sim = _make_pl(until_ms=0)
    _reset_route(pl)
    _FakeSession.instances = []
    rr = _TrackingRow(None, 'sim-rb-1')
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data', _make_gen()), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'), \
         patch.object(rts, '_RealisticBusRunRow', return_value=rr):
        pl.run_trips(2)

    terminal = [d for d in written if d.get('status') in ('completed', 'partial', 'skipped')]
    assert terminal, f"No terminal status; writes: {written}"
    assert terminal[-1]['status'] == 'completed', (
        f"All realistic → completed; got {terminal[-1]}"
    )


# ---------------------------------------------------------------------------
# No row object when intent has no realisticBus key
# ---------------------------------------------------------------------------

def test_no_row_object_when_no_key():
    """No _RealisticBusRunRow is created when the intent has no realisticBus key."""
    created: list = []

    class _Tracking(rts._RealisticBusRunRow):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            created.append(self)

    pl, sim = _make_pl(until_ms=None)   # no key set on simulator
    _reset_route(pl)
    _FakeSession.instances = []
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data', _make_gen()), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'), \
         patch.object(rts, '_RealisticBusRunRow', _Tracking):
        pl.run_trips(1)

    assert created == [], f"_RealisticBusRunRow must not be created when no key; got {created}"


# ---------------------------------------------------------------------------
# Scenario intent ignores realisticBus entirely
# ---------------------------------------------------------------------------

def test_scenario_intent_ignores_realistic_bus():
    """When both scenario and realisticBus are in the intent, realisticBus is ignored."""
    pl, sim = _make_pl()
    pl._ROUTE_LENGTH_MIN = 5
    pl._ROUTE_LENGTH_MAX = 60
    ovr, _ = pl._resolve_trip_overrides({
        "simulationId": "s1",
        "scenario": "cruise",
        "realisticBus": {"untilMs": 0},
    })
    assert 'realistic_bus_until_ms' not in ovr, (
        "realisticBus must be ignored when scenario is present"
    )
    assert 'realistic_bus_bad_intent' not in ovr
    assert ovr.get('scenario_name') == 'cruise'


# ---------------------------------------------------------------------------
# REALISTIC_BUS_SCENARIO constant
# ---------------------------------------------------------------------------

def test_realistic_bus_scenario_constant():
    assert rts.REALISTIC_BUS_SCENARIO == "cruise"


# ---------------------------------------------------------------------------
# FG6.1b lifecycle-ordering and boundary tests (W2 fix)
# ---------------------------------------------------------------------------

def test_lifecycle_window_ended_written_before_first_generate():
    """skipped/window_ended written at trip boundary, BEFORE first generate (W2)."""
    events: list = []

    class _TrackingRow(rts._RealisticBusRunRow):
        def _write(self, **fields):
            events.append(('write', dict(fields)))

    _until_ms = 1_000_000
    pl, sim = _make_pl(until_ms=_until_ms)
    _reset_route(pl)

    def _tracking_gen(_self, vehicle, vs, force=False, parked=False):
        events.append(('generate',))
        # Stop after first generate so the loop exits cleanly.
        sim.running = False
        return {'ignitionOn': False, 'speed': 0.0, 'timestamp': 1,
                'lat': 47.6, 'lng': -122.3, 'heading': 0.0}

    rr = _TrackingRow(None, 'sim-rb-1')
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data', _tracking_gen), \
         patch('time.sleep'), \
         patch('time.time', return_value=_until_ms / 1000.0), \
         patch.object(rts, '_RealisticBusRunRow', return_value=rr):
        pl.run_trips(1)

    skipped_indices = [i for i, e in enumerate(events)
                       if e[0] == 'write' and e[1].get('status') == 'skipped']
    gen_indices = [i for i, e in enumerate(events) if e[0] == 'generate']
    assert skipped_indices, f"No skipped write in events: {events}"
    assert gen_indices, f"No generate call in events: {events}"
    assert skipped_indices[0] < gen_indices[0], (
        f"skipped/window_ended must be written before first generate (W2); "
        f"write at {skipped_indices[0]}, generate at {gen_indices[0]}; events: {events}"
    )
    assert events[skipped_indices[0]][1].get('reason') == 'window_ended', (
        f"reason must be 'window_ended'; got {events[skipped_indices[0]]}"
    )


def test_lifecycle_partial_at_trip2_boundary_nothing_after():
    """Trip 1 realistic, trip 2 not → partial written at trip 2 boundary; run_finished writes nothing."""
    events: list = []

    class _TrackingRow(rts._RealisticBusRunRow):
        def _write(self, **fields):
            events.append(('write', dict(fields)))

    _until_ms = 1_000_000
    _times = iter([
        _until_ms / 1000.0 - 1,   # trip 1 boundary → before → realistic
        _until_ms / 1000.0,        # trip 2 boundary → at → NOT realistic
        _until_ms / 1000.0,
        _until_ms / 1000.0,
        _until_ms / 1000.0,
    ])
    gen_trips: list = []  # records which trip each generate belongs to
    trip_counter = [0]    # 0 = before trip 1 completes, 1 = trip 2

    trips_state = {'n': 0}

    def _tracking_gen(_self, vehicle, vs, force=False, parked=False):
        trips_state['n'] += 1
        events.append(('generate', trip_counter[0]))
        if not vs.route:
            vs.route = list(_ROUTE)
            vs.route_index = 0
            vs.trip_started = True
            vs.engine_on = True
        else:
            vs.route_index = min(vs.route_index + 1, len(vs.route) - 1)
        ignition_on = vs.route_index < len(vs.route) - 1
        return {
            'ignitionOn': ignition_on,
            'speed': 30.0 if ignition_on else 0.0,
            'timestamp': 1000 * trips_state['n'],
            'lat': vs.route[vs.route_index]['lat'],
            'lng': vs.route[vs.route_index]['lng'],
            'heading': 10.0,
        }

    pl, sim = _make_pl(until_ms=_until_ms)
    _reset_route(pl)
    _FakeSession.instances = []
    rr = _TrackingRow(None, 'sim-rb-1')

    # Patch vs.reset to also bump trip_counter.
    orig_reset = pl.vehicle_state.reset
    def _tracked_reset():
        orig_reset()
        pl.vehicle_state.route = []
        trip_counter[0] += 1
    pl.vehicle_state.reset = _tracked_reset

    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data', _tracking_gen), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'), \
         patch('time.time', side_effect=_times), \
         patch.object(rts, '_RealisticBusRunRow', return_value=rr):
        pl.run_trips(2)

    writes = [(i, e) for i, e in enumerate(events) if e[0] == 'write']
    generates = [(i, e) for i, e in enumerate(events) if e[0] == 'generate']

    # 'running' must be before the FIRST generate.
    running_indices = [i for i, e in writes if e[1].get('status') == 'running']
    assert running_indices, f"No 'running' write; events: {events}"
    assert running_indices[0] < generates[0][0], (
        f"'running' must precede first generate; events: {events}"
    )

    # 'partial' must be written and before trip 2's generates.
    partial_indices = [i for i, e in writes if e[1].get('status') == 'partial']
    assert partial_indices, f"No 'partial' write; events: {events}"

    trip2_gen_indices = [i for i, e in generates if e[1] == 1]
    assert trip2_gen_indices, (
        f"trip2_gen_indices must be non-empty; generates: {generates}"
    )
    if trip2_gen_indices:
        assert partial_indices[0] < trip2_gen_indices[0], (
            f"'partial' must precede trip 2's first generate; events: {events}"
        )

    # No terminal write after partial (run_finished must write nothing).
    terminal_writes = [e[1] for _, e in writes
                       if e[1].get('status') in ('completed', 'partial', 'skipped')]
    assert len(terminal_writes) == 1, (
        f"Expected exactly 1 terminal write ('partial'), got {terminal_writes}; "
        f"all writes: {[e for _, e in writes]}"
    )
    assert terminal_writes[0]['status'] == 'partial', terminal_writes[0]


def test_lifecycle_stopped_mid_realistic_trip_no_terminal():
    """Run stopped mid-trip 1 (realistic): no skipped/completed written (W2)."""
    written: list = []

    class _TrackingRow(rts._RealisticBusRunRow):
        def _write(self, **fields):
            written.append(dict(fields))

    gen_calls = [0]

    def _stopping_gen(_self, vehicle, vs, force=False, parked=False):
        gen_calls[0] += 1
        # First generate sets the route; second stops the run.
        if gen_calls[0] == 2:
            sim.running = False
        if not vs.route:
            vs.route = list(_ROUTE)
            vs.route_index = 0
            vs.trip_started = True
            vs.engine_on = True
        else:
            vs.route_index = min(vs.route_index + 1, len(vs.route) - 1)
        ignition_on = vs.route_index < len(vs.route) - 1
        return {
            'ignitionOn': ignition_on, 'speed': 30.0 if ignition_on else 0.0,
            'timestamp': 1000 * gen_calls[0],
            'lat': vs.route[vs.route_index]['lat'],
            'lng': vs.route[vs.route_index]['lng'],
            'heading': 10.0,
        }

    pl, sim = _make_pl(until_ms=0)
    _reset_route(pl)
    _FakeSession.instances = []
    rr = _TrackingRow(None, 'sim-rb-1')
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data', _stopping_gen), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'), \
         patch.object(rts, '_RealisticBusRunRow', return_value=rr):
        pl.run_trips(1)

    # 'running' must be there (trip started realistically).
    running_writes = [d for d in written if d.get('status') == 'running']
    assert running_writes, f"Expected 'running'; got {written}"

    # No terminal write (skipped/completed/partial).
    terminal = [d for d in written if d.get('status') in ('completed', 'partial', 'skipped')]
    assert not terminal, (
        f"Stopped mid-trip must write no terminal status; got {terminal}; all: {written}"
    )


def test_lifecycle_all_realistic_stopped_between_trips_no_completed():
    """3-trip run, trips 1-2 complete realistically, stopped before trip 3 boundary: no completed (W2).

    This is the key mutant catch: _trips_played == _total_trips but all_trips_completed is False
    because completed_trips (2) < trips_count (3).
    """
    written: list = []

    class _TrackingRow(rts._RealisticBusRunRow):
        def _write(self, **fields):
            written.append(dict(fields))

    # Trips 1 and 2 complete; then stop BEFORE trip 3's boundary (in the sleep/reset phase).
    trips_done = [0]
    trips_state = {'n': 0}

    def _gen(_self, vehicle, vs, force=False, parked=False):
        trips_state['n'] += 1
        if not vs.route:
            vs.route = list(_ROUTE)
            vs.route_index = 0
            vs.trip_started = True
            vs.engine_on = True
        else:
            vs.route_index = min(vs.route_index + 1, len(vs.route) - 1)
        ignition_on = vs.route_index < len(vs.route) - 1
        return {
            'ignitionOn': ignition_on, 'speed': 30.0 if ignition_on else 0.0,
            'timestamp': 1000 * trips_state['n'],
            'lat': vs.route[vs.route_index]['lat'],
            'lng': vs.route[vs.route_index]['lng'],
            'heading': 10.0,
        }

    # Stop after 2 inter-trip sleeps (after trip 2 completes, before trip 3 starts).
    sleep_calls = [0]
    def _sleep(t):
        if t == 5:  # inter-trip sleep
            sleep_calls[0] += 1
            if sleep_calls[0] >= 2:
                sim.running = False

    pl, sim = _make_pl(until_ms=0)
    _reset_route(pl)
    orig_reset = pl.vehicle_state.reset
    def _r():
        orig_reset()
        pl.vehicle_state.route = []
    pl.vehicle_state.reset = _r

    _FakeSession.instances = []
    rr = _TrackingRow(None, 'sim-rb-1')
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data', _gen), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep', side_effect=_sleep), \
         patch.object(rts, '_RealisticBusRunRow', return_value=rr):
        pl.run_trips(3)

    # Trips 1 and 2 played → tripsPlayed written twice.
    trips_played_writes = [d for d in written if 'tripsPlayed' in d]
    assert len(trips_played_writes) == 2, (
        f"Expected tripsPlayed written 2 times; got {trips_played_writes}"
    )

    # No completed or partial written.
    terminal = [d for d in written if d.get('status') in ('partial', 'completed')]
    assert not terminal, (
        f"Stopped between trips must not write completed/partial (all_trips_completed=False); "
        f"got {terminal}; all: {written}"
    )


def test_lifecycle_all_realistic_stopped_in_trip2_no_partial_completed():
    """3-trip all-realistic run stopped in trip 2: no partial/completed written (W2)."""
    written: list = []

    class _TrackingRow(rts._RealisticBusRunRow):
        def _write(self, **fields):
            written.append(dict(fields))

    # Trip 1 completes fully, trip 2 is stopped mid-trip.
    gen_calls = [0]
    trips_state = {'n': 0}

    def _gen(_self, vehicle, vs, force=False, parked=False):
        gen_calls[0] += 1
        trips_state['n'] += 1
        if not vs.route:
            vs.route = list(_ROUTE)
            vs.route_index = 0
            vs.trip_started = True
            vs.engine_on = True
        else:
            vs.route_index = min(vs.route_index + 1, len(vs.route) - 1)
        ignition_on = vs.route_index < len(vs.route) - 1
        # Stop run after trip 2 starts (after the 1-trip reset + 1 tick into trip 2).
        # Trip 1 uses 4 gen calls (3 route ticks + 1 final); trip 2 starts at call 5.
        if gen_calls[0] == 5:
            sim.running = False
        return {
            'ignitionOn': ignition_on, 'speed': 30.0 if ignition_on else 0.0,
            'timestamp': 1000 * trips_state['n'],
            'lat': vs.route[vs.route_index]['lat'],
            'lng': vs.route[vs.route_index]['lng'],
            'heading': 10.0,
        }

    pl, sim = _make_pl(until_ms=0)
    _reset_route(pl)
    orig_reset = pl.vehicle_state.reset
    def _r():
        orig_reset()
        pl.vehicle_state.route = []
    pl.vehicle_state.reset = _r

    _FakeSession.instances = []
    rr = _TrackingRow(None, 'sim-rb-1')
    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data', _gen), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'), \
         patch.object(rts, '_RealisticBusRunRow', return_value=rr):
        pl.run_trips(3)

    # Must have 'running' (trip 1 started realistically).
    assert any(d.get('status') == 'running' for d in written), (
        f"Expected 'running'; got {written}"
    )
    # No partial/completed written.
    terminal = [d for d in written if d.get('status') in ('partial', 'completed')]
    assert not terminal, (
        f"Stopped mid-run must not write partial/completed; got {terminal}; all: {written}"
    )


def test_lifecycle_session_start_failed_trips_played_zero():
    """When the realistic session fails to start, tripsPlayed must not be incremented (W2)."""
    written: list = []

    class _TrackingRow(rts._RealisticBusRunRow):
        def _write(self, **fields):
            written.append(dict(fields))

    pl, sim = _make_pl(until_ms=0)
    _reset_route(pl)
    _FakeSession.instances = []
    rr = _TrackingRow(None, 'sim-rb-1')

    # Mock _start_realistic_session to return None (session failed to start).
    pl._start_realistic_session = lambda *a, **kw: None

    with patch.object(rts.RealtimeTelemetrySimulator, 'generate_telemetry_data', _make_gen()), \
         patch('scenarios.session.ScenarioSession', _FakeSession), \
         patch('time.sleep'), \
         patch.object(rts, '_RealisticBusRunRow', return_value=rr):
        pl.run_trips(1)

    trips_played_writes = [d for d in written if 'tripsPlayed' in d]
    assert not trips_played_writes, (
        f"tripsPlayed must not be written when session failed to start; got {trips_played_writes}"
    )
    assert rr._trips_played == 0, (
        f"_trips_played must be 0 when session failed to start; got {rr._trips_played}"
    )


# ---------------------------------------------------------------------------
# Approx helper (avoid pytest dependency for the safety_rate restore tests)
# ---------------------------------------------------------------------------

class pytest_approx:
    def __init__(self, expected, rel=1e-6):
        self._exp = expected
        self._rel = rel

    def __eq__(self, actual):
        return abs(actual - self._exp) <= self._rel * max(abs(self._exp), 1e-9)

    def __repr__(self):
        return f"approx({self._exp})"

# ---------------------------------------------------------------------------
# Mutant L3: overrun-aborted trip must not count in tripsPlayed
# ---------------------------------------------------------------------------

def test_overrun_aborted_trip_not_counted_in_trips_played():
    """An overrun-aborted trip must not increment tripsPlayed.

    Mutant L3 drops the ``if self._aborted: return`` guard in ``trip_finished``;
    without it an aborted trip would write ``tripsPlayed=1`` before it's played.
    """
    written: list = []

    class _TrackingRow(rts._RealisticBusRunRow):
        def _write(self, **fields):
            written.append(dict(fields))

    rr = _TrackingRow(None, "sim-rb-overrun")
    # Trip started realistically (writes 'running').
    rr.trip_started(realistic=True)
    # Trip is overrun-aborted.
    rr.mark("aborted", "overrun")
    # trip_finished is still called by the loop after the ignition-off; it must be a no-op.
    rr.trip_finished()

    trips_played_writes = [d for d in written if "tripsPlayed" in d]
    assert not trips_played_writes, (
        f"tripsPlayed must not be written for an aborted trip; got {trips_played_writes}"
    )
    assert rr._trips_played == 0, (
        f"_trips_played must remain 0 for an aborted trip; got {rr._trips_played}"
    )
