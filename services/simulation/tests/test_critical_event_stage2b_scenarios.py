# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Stage 2b simulator presets (spec 2026-12-10-critical-events-stage-2, deploy-plan-2b.md § W0).

``tire_blowout``, ``wheel_vibration_severe``, ``engine_stalled_moving`` and ``tire_sensor_fault`` drive 15 s readings
through ``generate_telemetry_data``. Each reading then goes through the REAL sender path a run uses: the trip loops'
``_open_critical_hold`` (a base-only ``CyclicCanBus``, no motion overlay), ``publish_can`` (which makes the reading
the hold's base) and the hold's ``tick`` with a fake clock, into a fake CAN writer that records each frame and its
time (review g8w cycle 1 C1). The captured frames are decoded with the DBC (``can/cms-fleet.dbc``), converted to
the catalog unit with conversions-6.1.json (66 mph -> km/h, 196-205 PSI -> kPa) and fed to the real rows of
``deployment/scripts/seed_critical_events.py`` through the Python mirror of the engine's windows
(``deployment/scripts/tests/test_car_trigger_confirmable.py`` ``Evaluator``), cloud condition and car form alike,
after the rows' ``valid_min``/``valid_max`` filter.

Mutations (each caught):
  M1 blowout pressure floor 150 kPa (21.8 PSI) instead of 0 -> test_positive_cloud_and_car_form[tire_blowout-*],
     test_blowout_shape
  M2 wheel_vibration not raised in wheel_vibration_severe -> test_positive_cloud_and_car_form[wheel_vibration_severe-*],
     test_vibration_shape
  M3 stall with ignition off -> test_positive_cloud_and_car_form[engine_stalled_moving-ICE], test_stall_shape
  M4 sensor fault confirming (1401 raised with the pressure) -> test_sensor_fault_car_form_fires_cloud_does_not
  M5 hold removed (_open_critical_hold returns None: the plain once-per-tick path) ->
     test_2b_preset_does_not_use_the_plain_once_per_tick_path, test_positive_cloud_and_car_form[*]
  M6 realistic-bus guard removed (cruise session starts on a 2b preset) -> test_realistic_bus_does_not_overlay_2b_preset
  M7 stall refusal removed -> test_stall_on_non_ice_is_refused_at_start

Review g8w cycle 2 (each caught):
  W1 bounded-loop _open_critical_hold removed / its finally close removed / hold built on self.can_writer ->
     test_trip_task_holds_the_bus_through_the_trip_and_closes_before_the_tail (and test_open_hold_uses_the_cars_writer)
  W1 hold.start() dropped from the production factory -> test_production_hold_factory_sends_from_its_own_thread
  W1 alive check removed from _live_critical_hold -> test_dead_hold_falls_back_to_plain_sends_loudly
  W1 hold stop removed from cleanup -> test_cleanup_stops_holds_before_closing_the_writer
  W2 flush removed (publish_can's flush=False, or set_base ignoring flush) -> oil_pressure_lost fires on the stall:
     test_held_stream_fires_only_the_expected_rows[engine_stalled_moving-gasoline]
  S1 "held" log removed -> test_publish_can_logs_held_while_a_hold_is_open
  S3 shared-writer refusal removed -> test_2b_preset_refused_when_two_cars_share_a_writer
"""
from __future__ import annotations

import importlib.util
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_LAMBDA_DIR = os.path.join(_SIM_DIR, "lambda")
_REPO = os.path.abspath(os.path.join(_SIM_DIR, "..", ".."))
for _p in (_SIM_DIR, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import test_critical_event_stage2a_scenarios as s2a  # noqa: E402

rts = s2a.rts

_MIRROR_PATH = os.path.join(_REPO, "deployment", "scripts", "tests", "test_car_trigger_confirmable.py")
_spec = importlib.util.spec_from_file_location("_ce2b_sim_mirror", _MIRROR_PATH)
mirror = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mirror)
ROWS = {r["event_id"]: r for r in mirror.seed_critical_events.ROWS}

BLOWOUT, VIBRATION, STALL = ("critical_event.tire_blowout", "critical_event.wheel_vibration_severe",
                             "critical_event.engine_stalled_moving")
#: catalog signal ID -> simulator telemetry key (CAN encoder key); literals from the catalog / can_encoder.py.
_KEYS = {66: "speed", 56: "engineRPM", 60: "ignitionOn", 196: "tire_pressure_fl", 199: "tire_pressure_fr",
         202: "tire_pressure_rl", 205: "tire_pressure_rr", 1401: "wheel_vibration"}
_MPH_TO_KMH, _PSI_TO_KPA = 1.609344, 6.894757293168361
_UNIT = {66: _MPH_TO_KMH, 196: _PSI_TO_KPA, 199: _PSI_TO_KPA, 202: _PSI_TO_KPA, 205: _PSI_TO_KPA}

_TICKS = 40


@pytest.fixture(scope="module")
def bus():
    import can_encoder
    enc = can_encoder.CANEncoder()
    cycles = {m.frame_id: int(m.cycle_time) for m in enc.db.messages if m.cycle_time}
    route = {sid: enc.key_to_signal[key] for sid, key in _KEYS.items()}  # sid -> (message, signal name)
    return enc, cycles, route


def _decoded(enc, route, reading: dict) -> dict:
    """{signal ID: value in the catalog unit} as the car's bus carries *reading*."""
    msgs = {m.arbitration_id: m for m in enc.encode(reading)}
    out = {}
    for sid, (message, name) in route.items():
        if message.frame_id in msgs:
            raw = enc.db.decode_message(message.frame_id, msgs[message.frame_id].data, decode_choices=False)
            out[sid] = float(raw[name]) * _UNIT.get(sid, 1.0)
    return out


def _held_model_stream(bus, readings: list, start: int = 0) -> list:
    """Worst-case MODEL, not the sender: every reading held at its frame's cycle until the next.

    Used only for normal drives (which run the plain path), to show no 2b row fires even if a normal drive's
    readings were held. The 2b presets' tests use _sender_stream, the real path.
    """
    enc, cycles, route = bus
    out = []
    for i in range(start, len(readings)):
        t0 = readings[i]["timestamp"]
        t1 = readings[i + 1]["timestamp"] if i + 1 < len(readings) else t0 + s2a._TICK_S * 1000
        for sid, v in _decoded(enc, route, readings[i]).items():
            cyc = cycles[route[sid][0].frame_id]
            out += [(t, sid, v) for t in range(t0, t1, cyc)]
    return sorted(out)


class _Clock:
    """Fake monotonic clock (seconds) shared by the hold and the capturing writer."""

    def __init__(self):
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class _CaptureWriter:
    """Stands in for the car's CANBusWriter: records (time s, can.Message) for every frame sent."""
    channel, interface = "vcan0", "virtual"

    def __init__(self, clock):
        self._clock = clock
        self.sent: list = []

    def send(self, frames):
        self.sent += [(self._clock(), f) for f in frames]


_VID = "VEH-2B"


def _can_sim(scen, clock, **extra):
    """A CAN-mode simulator whose 2b hold is a real CyclicCanBus on the fake clock, ticked by the test."""
    import can_cyclic
    import can_encoder
    sim = s2a._make_sim(critical_scenario=scen, mode="can", can_encoder=can_encoder.CANEncoder(), **extra)
    writer = _CaptureWriter(clock)
    sim.can_writer, sim.can_writers = writer, {}
    made = []

    def factory(bus, db):
        hold = can_cyclic.CyclicCanBus(bus, db, clock=clock)
        hold.alive = True   # the test drives tick() itself instead of the sender thread
        made.append(hold)
        return hold
    sim._ce2b_hold_factory = factory
    return sim, writer, made


def _send(sim, writer, clock, readings: list, start: int = 0):
    """Run *readings* through the real sender: open the hold, publish_can each, tick the hold until the next.

    Returns (direct, hold): ``direct`` counts frames publish_can wrote itself per reading.
    """
    hold = sim._open_critical_hold(_VID)
    direct = []
    for i, r in enumerate(readings):
        t0 = r["timestamp"] / 1000.0
        t1 = readings[i + 1]["timestamp"] / 1000.0 if i + 1 < len(readings) else t0 + s2a._TICK_S
        clock.t = t0
        before = len(writer.sent)
        sim.publish_can(_VID, dict(r))
        direct.append(len(writer.sent) - before)
        if hold is None or i < start:
            continue
        now = t0
        while now < t1:
            clock.t = now
            now = hold.tick(now)
    sim._close_critical_hold(_VID)
    return direct, hold


def _decode_sent(bus, sent: list) -> list:
    """(t ms, signal ID, value in the catalog unit) for each captured frame carrying a watched signal."""
    enc, _cycles, route = bus
    by_fid: dict = {}
    for sid, (message, name) in route.items():
        by_fid.setdefault(message.frame_id, []).append((sid, name))
    out = []
    for t, msg in sent:
        if msg.arbitration_id not in by_fid:
            continue
        raw = enc.db.decode_message(msg.arbitration_id, msg.data, decode_choices=False)
        for sid, name in by_fid[msg.arbitration_id]:
            out.append((int(round(t * 1000)), sid, float(raw[name]) * _UNIT.get(sid, 1.0)))
    return out


def _sender_stream(bus, scen, frames: list, start: int = 0) -> list:
    clock = _Clock()
    sim, writer, _made = _can_sim(scen, clock)
    _send(sim, writer, clock, frames, start=start)
    return _decode_sent(bus, writer.sent)


def _valid(row: dict):
    return {int(i["signal_id"]): (i["valid_min"], i["valid_max"]) for i in row["inputs"]}


def _first_true(cond: str, row: dict, stream: list):
    """Car time of the first frame after which *cond* is TRUE, else None."""
    ranges, ev = _valid(row), mirror.Evaluator(cond)
    for t, sid, v in stream:
        if sid in ranges and ranges[sid][0] <= v <= ranges[sid][1] and ev.step(t, sid, v) is True:
            return t
    return None


def _cloud(row: dict) -> list:
    return [a["condition"] for a in row["any_of"]] if row.get("any_of") else [row["condition"]]


def _cloud_true(row, stream):
    hits = [t for t in (_first_true(c, row, stream) for c in _cloud(row)) if t is not None]
    return min(hits) if hits else None


def _onset_index(frames: list, scen: str) -> int:
    """Index of the scenario's first fault reading (the latched onset time)."""
    return next(i for i, f in enumerate(frames) if f["timestamp"] >= _onset_ts(scen, frames))


_ONSETS: dict = {}


def _drive(vehicle: dict, scen, ticks: int = _TICKS, seed: int = 7) -> list:
    import random
    random.seed(seed)
    sim = s2a._make_sim(critical_scenario=scen)
    vs = rts.VehicleState(vehicle["vehicleId"], seed)
    sim.apply_forced_alert_params(vs)
    out = []
    with s2a.SimClock(rts, tick_s=s2a._TICK_S) as clk:
        for _ in range(ticks):
            clk.tick()
            t = sim.generate_telemetry_data(vehicle, vs, False)
            vs.last_timestamp = t["timestamp"]
            out.append(t)
    _ONSETS[id(out)] = vs.ce2b_onset_ts
    return out


def _onset_ts(scen, frames):
    ts = _ONSETS[id(frames)]
    assert ts is not None, f"{scen}: no onset"
    return ts


_POSITIVES = [("tire_blowout", BLOWOUT, s2a._ICE), ("tire_blowout", BLOWOUT, s2a._EV),
              ("wheel_vibration_severe", VIBRATION, s2a._ICE), ("wheel_vibration_severe", VIBRATION, s2a._EV),
              ("engine_stalled_moving", STALL, s2a._ICE)]


def test_presets_are_listed():
    for name in ("tire_blowout", "wheel_vibration_severe", "engine_stalled_moving", "tire_sensor_fault"):
        assert name in rts.CRITICAL_SCENARIO_NAMES
        assert rts._SCENARIOS[name]["critical_scenario"] == name


@pytest.mark.parametrize("scen,event_id,vehicle", _POSITIVES,
                         ids=[f"{s}-{v['fuelType']}" for s, _e, v in _POSITIVES])
def test_positive_cloud_and_car_form(bus, scen, event_id, vehicle):
    frames = _drive(vehicle, scen)
    o = _onset_ts(scen, frames)
    i = _onset_index(frames, scen)
    assert i >= rts.CE_ONSET_MIN * s2a._PER_MIN - 1, "normal driving first"
    row = ROWS[event_id]
    stream = _sender_stream(bus, scen, frames)
    hit = _cloud_true(row, stream)
    assert hit is not None and hit >= o, (scen, hit, o)
    assert hit - o <= 25_000, "the cloud rule sees it within its window"
    car = _first_true(row["car_form"]["condition"], row, stream)
    assert car is not None and car >= o, (scen, car, o)
    # Before the onset, neither form is true.
    pre = [x for x in stream if x[0] < o]
    assert pre, "the bus carried normal driving first"
    assert _cloud_true(row, pre) is None
    assert _first_true(row["car_form"]["condition"], row, pre) is None


def test_blowout_shape(bus):
    frames = _drive(s2a._ICE, "tire_blowout")
    i = _onset_index(frames, "tire_blowout")
    enc, _c, route = bus
    dec = [_decoded(enc, route, f) for f in frames]
    assert dec[i - 1][196] >= 193.05 and dec[i - 1][66] > 0, "healthy and moving just before"
    assert frames[i]["timestamp"] - frames[i - 1]["timestamp"] <= 15_000
    assert dec[i][196] < 100, "under 100 kPa at the first fault reading (the bus carries it within 1 s)"
    assert dec[i][1401] >= 1.5 and dec[i][66] > 0, "shaking, still moving"
    for d in dec[i:]:
        assert d[196] < 100, "stays down"
        assert min(d[199], d[202], d[205]) >= 193.05, "one wheel only"
    assert dec[-1][66] == 0, "slows to rest"


def test_vibration_shape(bus):
    frames = _drive(s2a._ICE, "wheel_vibration_severe")
    i = _onset_index(frames, "wheel_vibration_severe")
    enc, _c, route = bus
    dec = [_decoded(enc, route, f) for f in frames[i:i + 3]]
    assert all(d[1401] >= 1.0 and d[66] > 30 for d in dec), dec  # 3 readings = 30 s held (> 20 s)
    assert all(min(d[196], d[199], d[202], d[205]) >= 193.05 for d in dec), "pressures normal"


def test_stall_shape(bus):
    frames = _drive(s2a._ICE, "engine_stalled_moving")
    i = _onset_index(frames, "engine_stalled_moving")
    enc, _c, route = bus
    d = _decoded(enc, route, frames[i])
    assert d[56] < 100 and d[66] > 25 and d[60] == 1, d  # held 15 s on the bus (> 5 s)
    assert _decoded(enc, route, frames[i - 1])[56] >= 500, "running before"
    assert all(_decoded(enc, route, f)[56] < 100 for f in frames[i:]), "never restarts"


def test_stall_is_ice_only():
    for vehicle in (s2a._EV, s2a._HYB):
        frames = _drive(vehicle, "engine_stalled_moving")
        assert _ONSETS[id(frames)] is None, vehicle["fuelType"]


def test_sensor_fault_car_form_fires_cloud_does_not(bus):
    frames = _drive(s2a._ICE, "tire_sensor_fault")
    o = _onset_ts("tire_sensor_fault", frames)
    row = ROWS[BLOWOUT]
    stream = _sender_stream(bus, "tire_sensor_fault", frames)
    car = _first_true(row["car_form"]["condition"], row, stream)
    assert car is not None and car >= o, "the car form fires"
    assert _cloud_true(row, stream) is None, "the cloud rule does not confirm"
    enc, _c, route = bus
    assert all(_decoded(enc, route, f)[1401] < 0.5 for f in frames), "the ride stays smooth"


_NORMAL = [(s2a._ICE, None), (s2a._EV, None), (s2a._HYB, None), (s2a._ICE, "oil_pressure_lost"),
           (s2a._ICE, "crash"), (s2a._ICE, "stranded_hazards")]


@pytest.mark.parametrize("vehicle,scen", _NORMAL, ids=[f"{v['fuelType']}-{s}" for v, s in _NORMAL])
def test_normal_drive_keeps_vibration_low_and_fires_no_2b_rule(bus, vehicle, scen):
    frames = s2a._drive(vehicle, scen, ticks=60, seed=11)
    assert all(0 <= f["wheel_vibration"] < 0.5 for f in frames), max(f["wheel_vibration"] for f in frames)
    assert any(f["wheel_vibration"] > 0 for f in frames), "1401 is sent while moving"
    stream = _held_model_stream(bus, frames)
    for event_id in (BLOWOUT, VIBRATION, STALL):
        row = ROWS[event_id]
        if rts._scenario_powertrain(vehicle) not in row.get("powertrains", ("ICE", "HYBRID", "EV")):
            continue  # the engine runs the row only on its powertrains (stall: ICE; an EV's RPM is 0)
        assert _cloud_true(row, stream) is None, event_id
        assert _first_true(row["car_form"]["condition"], row, stream) is None, event_id


# --- the hold: real sender path ------------------------------------------------------------------------------------

_HOLD_PRESETS = ("tire_blowout", "wheel_vibration_severe", "engine_stalled_moving", "tire_sensor_fault")


@pytest.mark.parametrize("scen", _HOLD_PRESETS)
def test_2b_preset_does_not_use_the_plain_once_per_tick_path(bus, scen):
    """publish_can writes nothing itself; the hold repeats each reading at its frame's DBC cycle."""
    frames = _drive(s2a._ICE, scen, ticks=6)
    clock = _Clock()
    sim, writer, made = _can_sim(scen, clock)
    direct, hold = _send(sim, writer, clock, frames)
    assert made and hold is made[0] and hold._overlay_fn is None, "a base-only CyclicCanBus"
    assert direct == [0] * len(frames), "no frame goes out once per tick from publish_can"
    _enc, cycles, _route = bus
    t_first, t_last = frames[0]["timestamp"] / 1000.0, frames[-1]["timestamp"] / 1000.0 + s2a._TICK_S
    span = t_last - t_first
    for fid in (449, 460):   # TPMS 1000 ms, WheelVibration 100 ms
        n = sum(1 for _t, m in writer.sent if m.arbitration_id == fid)
        assert n >= int(span * 1000 / cycles[fid]) - 1, (fid, n, span)
    assert "_ce2b_holds" not in sim.__dict__ or not sim._ce2b_holds, "closed after the run"


@pytest.mark.parametrize("scen", [None, "crash", "oil_pressure_lost"])
def test_other_runs_keep_the_plain_path(bus, scen):
    """Control: without a 2b preset no hold opens and publish_can sends each reading's frames once."""
    frames = s2a._drive(s2a._ICE, scen, ticks=3)
    clock = _Clock()
    sim, writer, made = _can_sim(scen, clock)
    direct, hold = _send(sim, writer, clock, frames)
    assert hold is None and made == []
    assert all(n > 0 for n in direct)


def test_realistic_bus_does_not_overlay_2b_preset(bus):
    """A car with realisticBus on and a 2b preset: no cruise session; the hold carries the preset's speed/RPM."""
    import can_encoder
    sys.path.insert(0, _HERE)
    import test_run_trips_realistic_bus as rb
    for scen, want_session in (("engine_stalled_moving", False), (None, True)):
        rb._FakeSession.instances = []
        pl, sim = rb._make_pl(until_ms=0)
        rb._reset_route(pl)
        sim.critical_scenario = scen
        clock = _Clock()
        writer = _CaptureWriter(clock)
        sim.can_writer = writer
        holds = []

        def factory(b, db, holds=holds):
            import can_cyclic
            h = can_cyclic.CyclicCanBus(b, db, clock=clock)
            h.alive = True
            holds.append(h)
            return h
        sim._ce2b_hold_factory = factory
        bases = []
        with patch.object(rts.RealtimeTelemetrySimulator, "generate_telemetry_data", rb._make_gen()), \
                patch("scenarios.session.ScenarioSession", rb._FakeSession), patch("time.sleep"):
            orig = sim.publish_can

            def publish(vid, td, mqtt_client=None):
                orig(vid, td, mqtt_client)
                if holds:
                    bases.append(dict(holds[0]._base))
                    holds[0].tick(clock.t)   # the frames the bus carries for this reading
                    clock.t += 1.0
            sim.publish_can = publish
            pl.run_trips(1)
        assert bool(rb._FakeSession.instances) is want_session, scen
        if want_session:
            assert holds == []
            continue
        assert len(holds) == 1 and holds[0]._overlay_fn is None, "base-only hold, no motion overlay"
        assert not sim._ce2b_holds, "run_trips closes the hold"
        enc = can_encoder.CANEncoder()
        speed_msg, speed_sig = enc.key_to_signal["speed"]
        sent_speeds = [enc.db.decode_message(m.arbitration_id, m.data)[speed_sig]
                       for _t, m in writer.sent if m.arbitration_id == speed_msg.frame_id]
        base_speeds = [b[speed_msg.frame_id][speed_sig] for b in bases if speed_msg.frame_id in b]
        assert sent_speeds and sent_speeds == pytest.approx(base_speeds, abs=0.1), "speed is the reading's own"


def test_stall_on_non_ice_is_refused_at_start(capsys):
    for vehicle in (s2a._EV, s2a._HYB):
        sim = s2a._make_sim(critical_scenario="engine_stalled_moving", simulation_threads=[], start_failed=False,
                            logger=MagicMock())
        sim.start_simulation(trips_per_vehicle=1, vehicles=[dict(vehicle)])
        assert sim.start_failed is True and sim.simulation_threads == [], vehicle["fuelType"]
        out = capsys.readouterr().out
        assert "REFUSED: engine_stalled_moving is ICE only" in out and vehicle["vehicleId"] in out
    assert rts._stall_preset_refusal("engine_stalled_moving", [s2a._ICE]) is None
    assert rts._stall_preset_refusal("tire_blowout", [s2a._EV]) is None
    assert rts.START_FAILED_EXIT_CODE != 0


# --- the hold on the trip task's path (review g8w cycle 2 W1) ------------------------------------------------------

class _RecHold:
    """Records what the simulator does with a hold: its bus, every base, and the stop."""

    def __init__(self, bus, log):
        self.bus, self.log = bus, log
        self.alive, self.frames_sent, self.bases, self.last_error = True, 0, [], None

    def set_base(self, per_message, flush=False):
        self.bases.append((per_message, flush))

    def stop(self):
        self.alive = False
        self.log.append("stop")
        print("HOLD-STOPPED", flush=True)


class _SendLog:
    """A CAN writer that records each send() call's frame count and its close()."""
    interface = "virtual"

    def __init__(self, channel, log=None):
        self.channel, self.sends, self.log = channel, [], log if log is not None else []

    def send(self, frames):
        self.sends.append(len(frames))

    def close(self):
        self.log.append("close")


def _rec_sim(scen="tire_blowout", **extra):
    import can_encoder
    sim = s2a._make_sim(critical_scenario=scen, mode="can", can_encoder=can_encoder.CANEncoder(), skip_mqtt=True,
                        commands_mqtt=False, route_length=30, presence_loops={}, logger=MagicMock(), **extra)
    sim.publish_heartbeat = lambda *a, **k: None
    log, made = [], []

    def factory(bus, db):
        made.append(_RecHold(bus, log))
        return made[-1]
    sim._ce2b_hold_factory = factory
    return sim, log, made


def test_trip_task_holds_the_bus_through_the_trip_and_closes_before_the_tail(capsys):
    """simulate_vehicle_telemetry (CAN mode, 1 trip): the T8.2 path. The hold is opened on the car's own writer,
    every reading of the trip goes to it (nothing sent directly), and it stops before the CAN-only tail."""
    vid = s2a._ICE["vehicleId"]
    sim, log, made = _rec_sim()
    default, car = _SendLog("vcan0"), _SendLog("vcan1")
    sim.can_writer, sim.can_writers = default, {vid: car}
    with s2a.SimClock(rts, tick_s=s2a._TICK_S) as clk, \
            patch.object(rts.time, "sleep", lambda s: clk.tick() if s == s2a._TICK_S else None):
        clk.tick()
        sim.simulate_vehicle_telemetry(dict(s2a._ICE), trips_count=1)
    out = capsys.readouterr().out
    assert len(made) == 1, "one hold for the trip"
    hold = made[0]
    assert hold.bus._writer is car and default.sends == [], "the car's can_writers entry, not the default"
    assert len(hold.bases) >= 10 and len(hold.bases) == len(car.sends), "every trip reading became the base"
    assert all(flush for _b, flush in hold.bases), "each base flushes (W2)"
    assert set(car.sends) == {0}, "publish_can sent nothing itself while the hold was open"
    assert log == ["stop"] and not sim._ce2b_holds
    tail = out.index("no presence idle loop")
    assert out.index("HOLD-STOPPED") < tail, "the hold stops before the CAN-only tail"


def test_open_hold_uses_the_cars_writer():
    sim, _log, made = _rec_sim()
    default, car = _SendLog("vcan0"), _SendLog("vcan1")
    sim.can_writer, sim.can_writers = default, {"CAR-A": car}
    sim._open_critical_hold("CAR-A")
    sim._open_critical_hold("CAR-B")
    assert made[0].bus._writer is car and made[1].bus._writer is default


def test_dead_hold_falls_back_to_plain_sends_loudly(capsys):
    sim, log, made = _rec_sim()
    writer = _SendLog("vcan0")
    sim.can_writer = writer
    sim._open_critical_hold(_VID)
    made[0].alive, made[0].last_error = False, "boom"
    sim.publish_can(_VID, dict(_drive(s2a._ICE, "tire_blowout", ticks=1)[0]))
    out = capsys.readouterr().out
    assert made[0].bases == [], "a dead hold gets no base"
    assert writer.sends and writer.sends[0] > 0, "the reading went out directly"
    assert not sim._ce2b_holds and log == ["stop"]
    assert "💀" in out and "boom" in out


def test_cleanup_stops_holds_before_closing_the_writer():
    sim, log, _made = _rec_sim()
    sim.can_writer = _SendLog("vcan0", log)
    sim._open_critical_hold(_VID)
    sim._open_critical_hold("CAR-2")
    sim.cleanup()
    assert log == ["stop", "stop", "close"]
    assert not sim._ce2b_holds


def test_production_hold_factory_sends_from_its_own_thread():
    """The unreplaced _ce2b_hold_factory: a started CyclicCanBus thread repeats the base at each frame's cycle,
    and _close_critical_hold stops it (as /tmp/g8w-probe-thread.py)."""
    import threading
    import time
    import can_encoder

    class W:
        channel, interface = "vcan0", "virtual"

        def __init__(self):
            self.sent, self.threads = [], set()

        def send(self, frames):
            self.threads.add(threading.current_thread().name)
            self.sent += [f.arbitration_id for f in frames]

    frames = _drive(s2a._ICE, "tire_blowout", ticks=2)
    sim = s2a._make_sim(critical_scenario="tire_blowout", mode="can", can_encoder=can_encoder.CANEncoder())
    w = W()
    sim.can_writer, sim.can_writers = w, {}
    hold = sim._open_critical_hold("V")
    assert "_ce2b_hold_factory" not in sim.__dict__
    try:
        sim.publish_can("V", dict(frames[0]))
        time.sleep(0.45)
        assert hold.alive and hold._thread is not None
        th = hold._thread
    finally:
        sim._close_critical_hold("V")
    assert not th.is_alive() and not hold.alive, "stopped on close"
    assert w.sent.count(460) >= 3, "frame 460 (100 ms) repeated by the hold"
    assert w.sent.count(449) >= 1 and len(set(w.sent)) >= 50, "every frame of the base went out"
    assert "CyclicCanBus" in w.threads
    n = len(w.sent)
    time.sleep(0.15)
    assert len(w.sent) == n, "nothing sent after close"


def test_publish_can_logs_held_while_a_hold_is_open(capsys):
    sim, _log, made = _rec_sim()
    sim.can_writer = _SendLog("vcan0")
    sim._open_critical_hold(_VID)
    made[0].frames_sent = 1234
    capsys.readouterr()
    sim.publish_can(_VID, dict(_drive(s2a._ICE, "tire_blowout", ticks=1)[0]))
    out = capsys.readouterr().out
    assert "held (1234 CAN frames sent by the hold)" in out and "0 CAN frames" not in out


def test_2b_preset_refused_when_two_cars_share_a_writer(capsys):
    import can_encoder
    a, b = dict(s2a._ICE, vehicleId="CAR-A"), dict(s2a._ICE, vehicleId="CAR-B")
    shared = _SendLog("vcan0")
    sim = s2a._make_sim(critical_scenario="tire_blowout", mode="can", can_encoder=can_encoder.CANEncoder(),
                        simulation_threads=[], start_failed=False, logger=MagicMock())
    sim.can_writer, sim.can_writers = shared, {}
    with patch.object(rts.threading, "Thread") as thread:
        sim.start_simulation(trips_per_vehicle=1, vehicles=[a, b])
    assert sim.start_failed is True and sim.simulation_threads == [] and not thread.called
    out = capsys.readouterr().out
    assert "REFUSED: tire_blowout holds each car's CAN bus" in out and "vcan0: CAR-A, CAR-B" in out
    # A car on its own vcan, or one car, or a run that holds nothing, is fine.
    sim.can_writers = {"CAR-B": _SendLog("vcan1")}
    assert sim._ce2b_shared_writer_refusal([a, b]) is None
    sim.can_writers = {}
    assert sim._ce2b_shared_writer_refusal([a]) is None
    for scen in (None, "crash"):
        sim.critical_scenario = scen
        assert sim._ce2b_shared_writer_refusal([a, b]) is None
    sim.critical_scenario, sim.mode = "tire_blowout", "mqtt"
    assert sim._ce2b_shared_writer_refusal([a, b]) is None


# --- every row with inputs over each 2b preset's held stream (review g8w cycle 2 W2) -------------------------------

#: catalog signal ID -> simulator key for every seed row with inputs (stage 1, 2a and 2b).
_ALL_KEYS = {**_KEYS, 55: "oilPressure", 257: "coolantTemp", 45: "batteryVoltage", 139: "hazardSignaling",
             1407: "crashDetected"}


def _conversions() -> dict:
    import json
    with open(os.path.join(_REPO, "deployment", "config", "vss", "conversions-6.1.json")) as f:
        conv = json.load(f)
    return {int(k): (v["factor"], v["offset"]) for k, v in conv.items()}


def _wide_stream(scen, frames) -> list:
    import can_encoder
    enc = can_encoder.CANEncoder()
    conv = _conversions()
    by_fid: dict = {}
    for sid, key in _ALL_KEYS.items():
        message, name = enc.key_to_signal[key]
        by_fid.setdefault(message.frame_id, []).append((sid, name))
    clock = _Clock()
    sim, writer, _made = _can_sim(scen, clock)
    _send(sim, writer, clock, frames)
    out = []
    for t, msg in writer.sent:
        if msg.arbitration_id in by_fid:
            raw = enc.db.decode_message(msg.arbitration_id, msg.data, decode_choices=False)
            for sid, name in by_fid[msg.arbitration_id]:
                factor, offset = conv.get(sid, (1.0, 0.0))
                out.append((int(round(t * 1000)), sid, float(raw[name]) * factor + offset))
    return out


# Geofence rows are evaluated by the engine's fence and moved evaluators, not as conditions: vehicle_moved (T7.2) has
# inputs and a car form but no cloud condition, so its car form is checked on its own below.
_ROWS_WITH_INPUTS = sorted(eid for eid, r in ROWS.items() if r.get("inputs") and r.get("family") != "geofence")
_MOVED = "critical_event.vehicle_moved"
#: (preset) -> {event: forms that fire}. Blowout's 72 km/h, 1.98 g onset held 15 s meets the vibration row too
#: (review g8w cycle 2 Checked: the replay fixture _sc_tire has the same shape). The sensor fault fires only
#: the blowout car form.
_EXPECTED = {
    "tire_blowout": {BLOWOUT: ("cloud", "car"), VIBRATION: ("cloud", "car")},
    "wheel_vibration_severe": {VIBRATION: ("cloud", "car")},
    "engine_stalled_moving": {STALL: ("cloud", "car")},
    "tire_sensor_fault": {BLOWOUT: ("car",)},
}
_WIDE = [(s, v) for s in _HOLD_PRESETS for v in (s2a._ICE, s2a._EV) if not (s == "engine_stalled_moving"
                                                                            and v is s2a._EV)]


@pytest.mark.parametrize("scen,vehicle", _WIDE, ids=[f"{s}-{v['fuelType']}" for s, v in _WIDE])
def test_held_stream_fires_only_the_expected_rows(scen, vehicle):
    """Stage 1, 2a and 2b rows over the sender's stream: only the preset's own events fire. Without the hold's
    flush, the stall's oil 0 (frame 257) can go out before its RPM 0 (frame 256) and fire oil_pressure_lost."""
    assert set(_ALL_KEYS) >= {int(i["signal_id"]) for eid in _ROWS_WITH_INPUTS for i in ROWS[eid]["inputs"]}
    stream = _wide_stream(scen, _drive(vehicle, scen))
    fired = {}
    for eid in _ROWS_WITH_INPUTS:
        row = ROWS[eid]
        if rts._scenario_powertrain(vehicle) not in (row.get("powertrains") or ("ICE", "HYBRID", "EV")):
            continue
        forms = tuple(f for f, hit in (("cloud", _cloud_true(row, stream)),
                                       ("car", _first_true(row["car_form"]["condition"], row, stream)
                                        if "car_form" in row else None)) if hit is not None)
        if forms:
            fired[eid] = forms
    want = {e: f for e, f in _EXPECTED[scen].items()
            if rts._scenario_powertrain(vehicle) in (ROWS[e].get("powertrains") or ("ICE", "HYBRID", "EV"))}
    assert fired == want, (scen, vehicle["fuelType"])
    # geofencing T7.2: no 2b preset (ignition on throughout) trips the vehicle_moved car trigger
    assert _first_true(ROWS[_MOVED]["car_form"]["condition"], ROWS[_MOVED], stream) is None, scen


# --- simulation Lambda ---------------------------------------------------------------------------------------------

def _lambda_mod():
    if _LAMBDA_DIR not in sys.path:
        sys.path.insert(0, _LAMBDA_DIR)
    import test_tire_flags_argv as tfa
    return tfa


@pytest.mark.parametrize("name", ["tire_blowout", "wheel_vibration_severe", "engine_stalled_moving",
                                  "tire_sensor_fault"])
def test_lambda_accepts_preset(monkeypatch, name):
    tfa = _lambda_mod()
    assert name in tfa.sl._CRITICAL_SCENARIOS
    ecs, _ = tfa._wire(monkeypatch)
    resp = tfa.sl._start(dict(tfa.RUN, critical_scenario=name))
    assert resp["statusCode"] == 200, resp
    argv = tfa._sim_argv(ecs)
    assert argv[argv.index("--scenario") + 1] == name


def test_lambda_allowlist_is_the_simulator_presets():
    tfa = _lambda_mod()
    sim = set(rts.CRITICAL_SCENARIO_NAMES) | set(rts.GEOFENCE_SCENARIO_NAMES)
    assert set(tfa.sl._CRITICAL_SCENARIOS) == sim
