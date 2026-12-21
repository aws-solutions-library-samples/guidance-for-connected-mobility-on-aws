# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Scenario hooks in the sidecar's trip loop (spec 2026-12-04-fwe-sim-scenarios T5.2).

Mutants (each caught by the named test):
  M4  run_trips starts a session without a scenario
      -> test_no_scenario_takes_todays_path
  M5  an unknown scenario still drives a trip
      -> test_unknown_scenario_fails_the_run_and_drives_nothing
  M11 publish_can sends the tick's frames directly while a session runs
      -> test_session_lifecycle_around_the_trip
  --  the session isn't closed when the trip loop raises
      -> test_session_closed_when_the_trip_loop_raises

Fix Group 1, FD (review cycle 1; run by /private/tmp/a1-29ec-mutfd.py, all caught 2026-12-05):
  W2  a failed start retried on every tick -> test_failed_start_is_tried_once_per_trip
  W3b a run row per trip; abort not sticky -> test_abort_in_one_trip_survives_later_trips
  C1  sidecar doesn't pin safety rate 0    -> test_scenario_trip_drives_at_safety_rate_zero
  C1  AEB not in STEADY_FIXED              -> test_bus_holds_b8_when_every_tick_asks_for_aeb
  B10 cyclic frames drop the tick's values -> the four test_bus_* B8/B10 tests
  --  library failure cached as {}         -> test_library_load_failure_is_reported_as_unavailable
  --  writer's interface not passed        -> test_session_gets_the_writers_interface
  --  build failure not marked aborted     -> test_session_build_failure_marks_the_run_row_aborted
"""
from __future__ import annotations

import os
import sys
from decimal import Decimal
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)
_SERVICES = os.path.dirname(_SIM_DIR)
if _SERVICES not in sys.path:
    sys.path.insert(0, _SERVICES)

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import realtime_telemetry_simulator as rts  # noqa: E402
from can_encoder import CANEncoder  # noqa: E402

_ICE = {"vehicleId": "VEH-SCN", "vin": "MRDSCENARIO000001", "make": "Meridian", "model": "Azimuth",
        "mileage": 5000, "fuelType": "gasoline", "location": {"latitude": 47.6, "longitude": -122.3}}


class _Writer:
    channel = "vcan3"

    def __init__(self):
        self.sent = []

    def send(self, frames):
        self.sent.append(list(frames))


class _FakeSession:
    instances = []

    def __init__(self, **kw):
        self.kw = kw
        self.log = []
        self.active = True
        _FakeSession.instances.append(self)

    def start(self):
        self.log.append("start")

    def on_tick(self, per_message):
        self.log.append(("tick", len(per_message)))
        return []          # everything cyclic while active

    def end_motion(self):
        self.log.append("end_motion")

    def close(self):
        self.log.append("close")


def _loop(trips_route_len=3, scenario=None, seed=7):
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
    pl = rts.PresenceLoop.__new__(rts.PresenceLoop)
    pl._simulator = sim
    pl._vehicle_id = _ICE["vehicleId"]
    pl.vehicle_state = rts.VehicleState()
    pl._vehicle = _ICE
    pl._force_maintenance_alert = False
    pl._trip_uds_overlay = {}
    pl._mqtt_client = MagicMock()
    pl._mqtt_client.disconnected = False
    pl._current_sim_id = "sim-1"
    pl._simulations_table = lambda: None
    return pl, sim


def _gen(route_len=3):
    """Each trip: ticks along a short route, then the final frame."""
    state = {"i": 0}

    def gen(_self, vehicle, vs, force=False, parked=False):
        if not vs.route:
            vs.route = [{"lat": 47.6 + k * 0.002, "lng": -122.3} for k in range(route_len)]
            vs.route_index = 0
            vs.trip_started = True
            vs.engine_on = True
        else:
            vs.route_index = min(vs.route_index + 1, len(vs.route) - 1)
        state["i"] += 1
        return {"ignitionOn": vs.route_index < len(vs.route) - 1, "speed": 30.0,
                "timestamp": 1000 * state["i"], "lat": 47.6, "lng": -122.3, "heading": 10.0}
    return gen


def test_no_scenario_takes_todays_path():
    pl, sim = _loop(scenario=None)
    started = []
    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", _gen()), \
         patch.object(rts.PresenceLoop, "_start_scenario_session",
                      lambda *a, **k: started.append(a) or None), \
         patch("time.sleep"):
        pl.run_trips(1)
    assert started == []
    # Every tick sent its frame set directly, as today.
    assert sim.can_writer.sent and all(batch for batch in sim.can_writer.sent)
    assert not getattr(sim, "_scenario_sessions", None)


def test_session_lifecycle_around_the_trip():
    _FakeSession.instances = []
    pl, sim = _loop(scenario="collision_avoidance")
    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", _gen()), \
         patch("scenarios.session.ScenarioSession", _FakeSession), \
         patch("time.sleep"):
        pl.run_trips(1)
    (s,) = _FakeSession.instances
    assert s.log[0] == "start"
    assert s.log[-1] == "close"
    end = s.log.index("end_motion")
    # Ticks before the end of motion, then the ignition-off broadcast still through the session.
    assert any(isinstance(e, tuple) for e in s.log[1:end])
    assert sum(1 for e in s.log[end:] if isinstance(e, tuple)) == 3
    # While the session ran, publish_can sent only what the session returned (nothing).
    assert all(batch == [] for batch in sim.can_writer.sent)
    assert s.kw["trip_index"] == 0 and s.kw["seed"] == 7 and s.kw["channel"] == "vcan3"
    assert s.kw["plan"].powertrain == "ICE" and len(s.kw["plan"].points) == 3
    assert not sim._scenario_sessions


def test_one_session_per_trip():
    _FakeSession.instances = []
    pl, sim = _loop(scenario="cruise")
    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", _gen()), \
         patch("scenarios.session.ScenarioSession", _FakeSession), \
         patch("time.sleep"):
        orig_reset = pl.vehicle_state.reset

        def reset():
            orig_reset()
            pl.vehicle_state.route = []
        pl.vehicle_state.reset = reset
        pl.run_trips(2)
    assert [s.kw["trip_index"] for s in _FakeSession.instances] == [0, 1]
    assert all(s.log[-1] == "close" for s in _FakeSession.instances)


def test_session_start_failure_drives_a_plain_trip():
    class _Broken(_FakeSession):
        def start(self):
            raise OSError("no vcan")
    _FakeSession.instances = []
    pl, sim = _loop(scenario="cruise")
    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", _gen()), \
         patch("scenarios.session.ScenarioSession", _Broken), \
         patch("time.sleep"):
        pl.run_trips(1)
    assert sim.can_writer.sent and all(batch for batch in sim.can_writer.sent)


def test_session_closed_when_the_trip_loop_raises():
    _FakeSession.instances = []
    pl, sim = _loop(scenario="cruise")
    calls = {"n": 0}
    real = _gen()

    def gen(_self, vehicle, vs, force=False, parked=False):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("tick broke")
        return real(_self, vehicle, vs, force, parked)
    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", gen), \
         patch("scenarios.session.ScenarioSession", _FakeSession), \
         patch("time.sleep"):
        pl.run_trips(1)
    (s,) = _FakeSession.instances
    assert s.log[-1] == "close"
    assert not sim._scenario_sessions


def test_intent_scenario_fields_resolve():
    pl, _sim = _loop()
    pl._ROUTE_LENGTH_MIN, pl._ROUTE_LENGTH_MAX = 5, 60
    overrides, _ = pl._resolve_trip_overrides(
        {"simulationId": "s", "scenario": "hard_braking", "scenarioSeed": Decimal("42")})
    assert overrides["scenario_name"] == "hard_braking" and overrides["scenario_seed"] == 42
    overrides, _ = pl._resolve_trip_overrides({"simulationId": "s", "scenario": "", "scenarioSeed": 5})
    assert "scenario_name" not in overrides


class _StopAfterOne:
    def __init__(self):
        self.n = 0

    def is_set(self):
        self.n += 1
        return True


def _run_once_with_intent(pl, intent):
    pl.idle_emit = lambda w: []
    pl.heartbeat = lambda: None
    pl.reconcile_fault_state = lambda: None
    pending = [intent]
    pl.poll_trip_intent = lambda: pending.pop() if pending else None
    pl.consume_trip_intent = lambda i: True
    pl._mark_simulation_running = lambda sid: None
    pl._mark_simulation_completed = lambda sid: None
    failed = []
    pl._mark_simulation_failed = lambda sid, reason: failed.append((sid, reason))
    ran = []
    pl.run_trips = lambda n, can_writer=None: ran.append(n)
    pl._ROUTE_LENGTH_MIN, pl._ROUTE_LENGTH_MAX = 5, 60
    with patch("time.sleep"):
        pl.run(can_writer=None, idle_interval=0, _stop_event=_StopAfterOne())
    return failed, ran


def test_unknown_scenario_fails_the_run_and_drives_nothing():
    pl, _sim = _loop()
    failed, ran = _run_once_with_intent(
        pl, {"simulationId": "sim-x", "tripsCount": 1, "scenario": "no_such_scenario", "scenarioSeed": 1})
    assert failed == [("sim-x", "unknown_scenario")]
    assert ran == []


def test_known_scenario_drives_the_trip():
    pl, _sim = _loop()
    failed, ran = _run_once_with_intent(
        pl, {"simulationId": "sim-y", "tripsCount": 1, "scenario": "cruise", "scenarioSeed": 1})
    assert failed == [] and ran == [1]


def test_run_row_writes():
    table = MagicMock()
    row = rts._ScenarioRunRow(table, "sim-9", "collision_avoidance", 42, 1)
    row.mark("running")
    first = table.update_item.call_args.kwargs
    assert first["UpdateExpression"] == "SET scenario = :m"
    assert first["ExpressionAttributeValues"][":m"]["status"] == "running"
    row.mark("aborted", reason="bus died")
    second = table.update_item.call_args.kwargs
    assert second["ExpressionAttributeValues"] == {":s": "aborted", ":r": "bus died"}
    row.add_event({"name": "aeb", "trip": 0, "index": 0, "startMs": 1000, "endMs": 4800,
                   "entrySpeedMph": 47.3})
    ev = table.update_item.call_args.kwargs["ExpressionAttributeValues"][":ev"][0]
    assert ev["entrySpeedMph"] == Decimal("47.3") and ev["name"] == "aeb"
    rts._ScenarioRunRow(None, "sim-9", "x", 1, 1).mark("running")   # no table: no-op


def test_real_session_end_to_end_on_a_fake_bus():
    """Hooks + real ScenarioSession + real CyclicCanBus thread, on a fake CAN bus."""
    import threading
    import time as _time

    class _Bus:
        def __init__(self):
            self.frames = []
            self.lock = threading.Lock()

        def send(self, msg):
            with self.lock:
                self.frames.append(msg.arbitration_id)

    bus = _Bus()
    pl, sim = _loop(scenario="cruise", seed=3)
    table = MagicMock()
    pl._simulations_table = lambda: table
    real_sleep = _time.sleep

    def short_sleep(s):          # let the sender thread run a little each tick
        real_sleep(min(s, 0.15))
    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", _gen(route_len=6)), \
         patch("scenarios.session.open_bus", lambda channel, interface='socketcan': bus), \
         patch("time.sleep", short_sleep):
        pl.run_trips(1)
    present = set(sim.can_encoder.encode_signal_dicts(
        {"ignitionOn": True, "speed": 30.0, "lat": 47.6, "lng": -122.3, "heading": 10.0}))
    assert bus.frames, "the cyclic sender sent nothing"
    assert set(bus.frames) <= present
    statuses = [c.kwargs["ExpressionAttributeValues"].get(":m", {}).get("status")
                or c.kwargs["ExpressionAttributeValues"].get(":s")
                for c in table.update_item.call_args_list]
    assert statuses[0] == "running" and statuses[-1] == "completed", statuses
    assert not sim._scenario_sessions


# ── Fix Group 1, FD (review cycle 1: C1, W2, W3(b), library failure, interface) ───────────────

def test_failed_start_is_tried_once_per_trip():
    """W2: a start that fails isn't retried on the trip's later ticks (each retry opened a bus)."""
    class _Broken(_FakeSession):
        def start(self):
            raise OSError("no vcan")
    _FakeSession.instances = []
    pl, sim = _loop(scenario="cruise")
    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", _gen(route_len=8)), \
         patch("scenarios.session.ScenarioSession", _Broken), \
         patch("time.sleep"):
        orig_reset = pl.vehicle_state.reset

        def reset():
            orig_reset()
            pl.vehicle_state.route = []
        pl.vehicle_state.reset = reset
        pl.run_trips(2)
    # One attempt for each of the two trips, not one per tick.
    assert [s.kw["trip_index"] for s in _FakeSession.instances] == [0, 1]


def test_session_gets_the_writers_interface():
    _FakeSession.instances = []
    pl, sim = _loop(scenario="cruise")
    sim.can_writer.interface = "virtual"
    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", _gen()), \
         patch("scenarios.session.ScenarioSession", _FakeSession), \
         patch("time.sleep"):
        pl.run_trips(1)
    (s,) = _FakeSession.instances
    assert s.kw["interface"] == "virtual" and s.kw["channel"] == "vcan3"


def test_abort_in_one_trip_survives_later_trips():
    """W3(b): all trips of a run share one run row, and an abort isn't replaced by a later
    trip's running/completed."""
    class _MarkingSession(_FakeSession):
        def start(self):
            super().start()
            self.kw["run_row"].mark("running")

        def close(self):
            super().close()
            row = self.kw["run_row"]
            if self.kw["trip_index"] == 0:
                row.mark("aborted", reason="sender died: ENOBUFS")
            else:
                row.mark("completed")
    _FakeSession.instances = []
    pl, sim = _loop(scenario="cruise")
    table = MagicMock()
    pl._simulations_table = lambda: table
    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", _gen()), \
         patch("scenarios.session.ScenarioSession", _MarkingSession), \
         patch("time.sleep"):
        orig_reset = pl.vehicle_state.reset

        def reset():
            orig_reset()
            pl.vehicle_state.route = []
        pl.vehicle_state.reset = reset
        pl.run_trips(2)
    rows = [s.kw["run_row"] for s in _FakeSession.instances]
    assert len(rows) == 2 and rows[0] is rows[1]
    writes = [c.kwargs for c in table.update_item.call_args_list]
    assert [w["UpdateExpression"] for w in writes] == [
        "SET scenario = :m", "SET scenario.#st = :s, scenario.reason = :r"]
    assert writes[0]["ExpressionAttributeValues"][":m"]["status"] == "running"
    assert writes[1]["ExpressionAttributeValues"] == {":s": "aborted", ":r": "sender died: ENOBUFS"}


def test_session_build_failure_marks_the_run_row_aborted():
    """A failure before the session's own start() (here: building it) still reads aborted."""
    class _Unbuildable:
        def __init__(self, **kw):
            raise KeyError("Vehicle.Speed")
    pl, sim = _loop(scenario="cruise")
    table = MagicMock()
    pl._simulations_table = lambda: table
    with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", _gen()), \
         patch("scenarios.session.ScenarioSession", _Unbuildable), \
         patch("time.sleep"):
        pl.run_trips(1)
    (only,) = [c.kwargs for c in table.update_item.call_args_list]
    assert only["ExpressionAttributeValues"][":m"]["status"] == "aborted"
    assert "KeyError" in only["ExpressionAttributeValues"][":m"]["reason"]
    assert sim.can_writer.sent and all(batch for batch in sim.can_writer.sent)


def test_scenario_trip_drives_at_safety_rate_zero():
    """C1: a scenario trip drives with safety rate 0 even when the intent asks for more, and
    the container's own rate comes back after the run. Without a scenario the intent's rate
    stands."""
    def rate_during_trip(intent):
        pl, _sim = _loop()
        pl.vehicle_state.safety_rate = 1.0          # container default
        seen = []
        _run_once_with_intent_recording(pl, intent, seen)
        return seen, pl.vehicle_state.safety_rate

    seen, after = rate_during_trip({"simulationId": "s1", "tripsCount": 1, "scenario": "cruise",
                                    "scenarioSeed": 1, "safetyRate": Decimal("1.0")})
    assert seen == [0.0] and after == 1.0
    seen, after = rate_during_trip({"simulationId": "s2", "tripsCount": 1, "scenario": "cruise",
                                    "scenarioSeed": 1})
    assert seen == [0.0] and after == 1.0
    seen, after = rate_during_trip({"simulationId": "s3", "tripsCount": 1, "safetyRate": Decimal("0.7")})
    assert seen == [0.7] and after == 1.0


def _run_once_with_intent_recording(pl, intent, seen):
    """_run_once_with_intent, with run_trips recording the VehicleState's safety rate."""
    pl.idle_emit = lambda w: []
    pl.heartbeat = lambda: None
    pl.reconcile_fault_state = lambda: None
    pending = [intent]
    pl.poll_trip_intent = lambda: pending.pop() if pending else None
    pl.consume_trip_intent = lambda i: True
    pl._mark_simulation_running = lambda sid: None
    pl._mark_simulation_completed = lambda sid: None
    pl._mark_simulation_failed = lambda sid, reason: None
    pl.run_trips = lambda n, can_writer=None: seen.append(pl.vehicle_state.safety_rate)
    pl._ROUTE_LENGTH_MIN, pl._ROUTE_LENGTH_MAX = 5, 60
    with patch("time.sleep"):
        pl.run(can_writer=None, idle_interval=0, _stop_event=_StopAfterOne())


def test_library_load_failure_is_reported_as_unavailable():
    """A library that didn't load fails the run as scenario_library_unavailable, not as
    unknown_scenario, and still drives nothing."""
    with patch.dict(rts._SCENARIO_CACHE, {}, clear=True), \
         patch("_shared.sim_scenarios.load_library", side_effect=ValueError("bad json")):
        assert rts._scenario_refusal("cruise") == "scenario_library_unavailable"
        assert rts._scenario_doc("cruise") is None
        pl, _sim = _loop()
        failed, ran = _run_once_with_intent(
            pl, {"simulationId": "sim-z", "tripsCount": 1, "scenario": "cruise", "scenarioSeed": 1})
    assert failed == [("sim-z", "scenario_library_unavailable")] and ran == []
    # With the library loaded, an unknown name is still unknown_scenario.
    assert rts._scenario_refusal("no_such_scenario") == "unknown_scenario"
    assert rts._scenario_refusal("cruise") is None


# ── Bus level: real ticks → real session → real CyclicCanBus (fake clock) → decoded frames ─────

def _real_tick_simulator(route_len):
    with patch("realtime_telemetry_simulator._spawn_uds_responder"):
        sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.mode = "can"
    sim.running = True
    sim.vehicle_states = {}
    sim.logger = MagicMock()
    sim.route_length = route_len
    sim.city_lat, sim.city_lng = 47.6, -122.3
    sim.current_city = "SEATTLE"
    sim.telemetry_interval = 15
    # ~220 m between points: a 15 s tick at city-to-highway speed.
    sim.generate_route_points = lambda lat, lon, num_points=20: [
        {"lat": lat + i * 2e-3, "lng": lon} for i in range(max(2, num_points))]
    sim.can_encoder = CANEncoder()
    return sim


class _Rows:
    def __init__(self):
        self.calls = []

    def mark(self, status, reason=None):
        self.calls.append(("mark", status, reason))

    def add_event(self, event):
        self.calls.append(("add_event", dict(event)))


def _drive_on_the_bus(scenario, safety_rate, *, route_len=20, seed=11, rng_seed=20261205,
                      force_safety_event=None):
    """Drive one trip of real generate_telemetry_data ticks through the real ScenarioSession and
    the real CyclicCanBus, stepped by tick() on a fake clock. Returns (frames, events, rows, ticks):
    frames = [(t_s, frame_id, decoded, base_decoded)] where base_decoded is the tick's own frame;
    ticks = the tick's own decoded frames, one dict per tick (to show what the tick tried to send)."""
    import random

    import can_cyclic
    from scenarios.motion import RoutePlan
    from scenarios.session import ScenarioSession

    random.seed(rng_seed)
    sim = _real_tick_simulator(route_len)
    db = sim.can_encoder.db
    vs = rts.VehicleState()
    vs.current_driver_id = "DRV-TEST-1"
    vs.safety_rate = safety_rate
    vs.force_safety_event = force_safety_event
    clock = [1000.0]
    frames = []
    ticks = []
    base = {}
    base_decoded = {}

    class _Bus:
        def send(self, msg):
            frames.append((clock[0], msg.arbitration_id,
                           db.decode_message(msg.arbitration_id, msg.data, decode_choices=False),
                           base_decoded.get(msg.arbitration_id)))

        def shutdown(self):
            pass

    bus = _Bus()
    rows = _Rows()
    session = None
    with patch.object(rts, "hash", create=True, new=lambda _v: 5), \
         patch.object(can_cyclic.CyclicCanBus, "start",
                      lambda self: setattr(self, "alive", True)):   # no thread: tick() drives it
        while True:
            t = sim.generate_telemetry_data(_ICE, vs, False)
            if session is None:
                plan = RoutePlan(points=list(vs.route), powertrain="ICE", tick_s=15.0)
                session = ScenarioSession(
                    doc=rts._scenario_doc(scenario), plan=plan, seed=seed, trip_index=0,
                    channel="vcan9", encoder=sim.can_encoder, binding=rts._scenario_binding(),
                    run_row=rows, clock=lambda: clock[0], wall_ms=lambda: int(clock[0] * 1000),
                    bus_factory=lambda ch, itf: bus)
                session.start()
            base = sim.can_encoder.encode_signal_dicts(t)
            base_decoded.clear()
            for fid, sigs in base.items():
                m = sim.can_encoder.encode_message(fid, sigs)
                base_decoded[fid] = db.decode_message(fid, m.data, decode_choices=False)
            ticks.append(dict(base_decoded))
            for msg in session.on_tick(base):      # what publish_can would send directly
                bus.send(msg)
            end = clock[0] + 15.0
            while clock[0] < end:
                nxt = session._cyclic.tick(clock[0])
                clock[0] = min(max(nxt, clock[0] + 1e-3), end)
            if vs.route_index >= len(vs.route) - 1 and vs.trip_started:
                break
        session.close()
    events = [c[1] for c in rows.calls if c[0] == "add_event" and not c[1].get("skipped")]
    return frames, events, rows, ticks


def _tick_count(ticks, fqn, pred):
    fid, sig = rts._scenario_binding().resolve(fqn)
    return sum(1 for frames in ticks if fid in frames and pred(frames[fid][sig]))


def _writable_frame_signals():
    from _shared.sim_scenarios import MOTION_FQNS, STEADY_FIRST_TICK, STEADY_FIXED, TRACK_FQNS
    binding = rts._scenario_binding()
    out = set()
    for fqn in MOTION_FQNS | TRACK_FQNS | set(STEADY_FIXED) | STEADY_FIRST_TICK:
        try:
            out.add(binding.resolve(fqn))
        except KeyError:
            pass
    return out


def _inside(t_s, events):
    return any(e["startMs"] <= t_s * 1000 <= e["endMs"] for e in events)


def _check_b8_b10(frames, events, scenario):
    binding = rts._scenario_binding()
    aeb_fid, aeb_sig = binding.resolve("Vehicle.CMS.ADAS.AEB.Active")
    dec_fid, dec_sig = binding.resolve("Vehicle.CMS.Deceleration")
    fcw_fid, fcw_sig = binding.resolve("Vehicle.CMS.ADAS.FCW.IsWarning")
    spd_fid, spd_sig = binding.resolve("Vehicle.Speed")
    writable = _writable_frame_signals()
    assert frames, "nothing reached the bus"

    aeb_on = [t for t, fid, d, _b in frames if fid == aeb_fid and d[aeb_sig] >= 0.5]
    hard = [t for t, fid, d, _b in frames if fid == dec_fid and d[dec_sig] < -4.5]
    # B8: AEB only inside collision_avoidance events; deceleration < -4.5 only inside events.
    if scenario == "collision_avoidance":
        assert aeb_on, "no AEB frame inside the event: the check would pass on silence"
        assert all(_inside(t, events) for t in aeb_on), [t for t in aeb_on if not _inside(t, events)][:5]
        fcw_on = [t for t, fid, d, _b in frames if fid == fcw_fid and d[fcw_sig] >= 0.5]
        assert fcw_on and min(fcw_on) < min(aeb_on)
    else:
        assert aeb_on == [], aeb_on[:5]
    if scenario in ("collision_avoidance", "hard_braking"):
        assert hard, "no hard-braking frame inside the event"
    assert all(_inside(t, events) for t in hard), [t for t in hard if not _inside(t, events)][:5]
    # B8: speed > 5 mph whenever deceleration < -4.5 (latest speed frame at or before it).
    speeds = [(t, d[spd_sig]) for t, fid, d, _b in frames if fid == spd_fid]
    for t in hard:
        before = [v for ts, v in speeds if ts <= t]
        assert before and before[-1] > 5, (t, before[-3:])

    # B10: every signal the scenario can't write carries the tick's own value, frame by frame
    # (SoC, coolant, oil, fault status, DTCs, ABS fault, all of frame 457, ...).
    checked_457 = 0
    for t, fid, d, b in frames:
        assert b is not None, f"frame {fid} sent but not in the tick's present set"
        for sig, v in d.items():
            if (fid, sig) in writable:
                continue
            assert v == b[sig], (t, fid, sig, v, b[sig])
        checked_457 += fid == 457
    assert checked_457, "frame 457 never checked"


_AEB = "Vehicle.CMS.ADAS.AEB.Active"


def test_bus_collision_avoidance_holds_b8_b10_at_safety_rate_half():
    """A rate in (0, 1): the tick draws its own AEB and seatbelt values at random."""
    frames, events, rows, _ticks = _drive_on_the_bus("collision_avoidance", 0.5)
    assert [e["name"] for e in events] == ["aeb"]
    _check_b8_b10(frames, events, "collision_avoidance")
    assert rows.calls[-1] == ("mark", "completed", None)


def test_bus_collision_avoidance_holds_b8_b10_at_safety_rate_one():
    """Rate 1.0 is the container default when a request sends none (the forced seatbelt,
    phone and harsh-turn rotation). B8/B10 hold on the bus; the run itself drives at 0 (C1)."""
    frames, events, _rows, _ticks = _drive_on_the_bus("collision_avoidance", 1.0)
    _check_b8_b10(frames, events, "collision_avoidance")


def test_bus_holds_b8_when_every_tick_asks_for_aeb():
    """The worst tick there is: AEB on and -5..-8 m/s2 on every tick (the tick's forced
    collision). Outside the scenario's event the bus still shows neither (AEB in STEADY_FIXED,
    deceleration owned by the motion model)."""
    for scenario in ("collision_avoidance", "hard_braking", "cruise"):
        frames, events, _rows, ticks = _drive_on_the_bus(
            scenario, 0.5, force_safety_event="collision_avoidance")
        assert _tick_count(ticks, _AEB, lambda v: v >= 0.5) == len(ticks)
        _check_b8_b10(frames, events, scenario)


def test_bus_hard_braking_has_no_aeb_at_safety_rate_one():
    frames, events, _rows, _ticks = _drive_on_the_bus("hard_braking", 1.0)
    assert events
    _check_b8_b10(frames, events, "hard_braking")


def test_bus_cruise_at_the_pinned_rate_is_a_quiet_drive():
    """What a scenario run actually drives (safety rate 0, C1): no event values on the bus."""
    frames, events, _rows, _ticks = _drive_on_the_bus("cruise", 0.0)
    assert events == []
    _check_b8_b10(frames, events, "cruise")
    binding = rts._scenario_binding()
    quiet = {"Vehicle.Cabin.Seat.Row1.DriverSide.IsBelted": 1, "Vehicle.CMS.Safety.Driver.PhoneUsage": 0}
    checked = 0
    for fqn, want in quiet.items():
        try:
            fid, sig = binding.resolve(fqn)
        except KeyError:
            continue
        got = {d[sig] for _t, f, d, _b in frames if f == fid}
        assert got and got <= {want}, (fqn, got)
        checked += 1
    assert checked >= 2
    turn_fid, turn_sig = binding.resolve("Vehicle.CMS.ADAS.Safety.HarshTurn")
    # HarshTurn (signal 120) is a yaw rate in deg/s since issue 2026-12-15-harsh-cornering-threshold-unit: ordinary
    # cornering (<= 1.5 m/s^2 above 20 mph) tops out at 9.6 deg/s; a forced harsh corner is >= 53 (rule: > 45).
    assert max(d[turn_sig] for _t, f, d, _b in frames if f == turn_fid) < 10.0
