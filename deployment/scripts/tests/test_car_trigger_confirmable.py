# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Car-only critical events are confirmable on their own uploads (review g6a cycle 2 W1, W2, S1).

For each stage 2b row with a ``car_form``, the test builds the samples the compiled campaign would upload and
re-checks the cloud rule on them, the way the engine will (T7.1):

* **Car side.** Frames arrive at each input's DBC frame cycle (``GenMsgCycleTime``) with a uniform arrival jitter
  (0, ±5 ms, ±20 ms), and FWE v1.3.5's keep rule (``CollectionInspectionEngine.h``: a sample is kept only when
  ``receiveTime >= lastSample + minimumSampleIntervalMs``) picks the samples the car sees and buffers (review g6a
  cycle 3 W1: with the interval equal to the cycle, every early frame is dropped). The car condition
  runs on FWE windows anchored on the car's own clock (``car_phase_ms``), not the epoch, so every test sweeps the
  phase. The trigger is the first evaluation where the car condition is true at or after the event's onset. Two
  close models: the window closes on the next reading of its signal (``WindowState``'s rule), or on FWE's timer at
  the boundary, which leaves the reading that crosses it out of the upload. FWE keeps sampling for
  ``postTriggerCollectionDuration`` P after the trigger and uploads at trigger + P (decision T1.1(d)), so the upload
  is the last ``maxSampleCount`` samples per signal up to trigger + P (T7.1d: P = W on the windowed 2b rows).
* **Cloud side.** Readings outside an input's ``valid_min``/``valid_max`` are dropped first, as
  ``CriticalEventEngine`` does (``EventRule.Input.isValid``; review g6a cycle 3 W2). Then a Python mirror of ``modules/flink/.../criticalevents/WindowState.java`` (epoch-aligned windows
  closed by a later reading of the same signal, a closed window counted only with at least
  ``MIN_READINGS_PER_WINDOW`` readings) and of ``CriticalEventEvaluator``'s rule that any UNDEFINED term makes the
  condition UNDEFINED. Samples are applied in car-time order and the rule (each ``any_of`` alternative separately)
  is evaluated after each one, as stage 1's path evaluates a record; confirmed means TRUE (so defined) at some
  sample. The repo has no Python evaluator of the engine's windows; this one is written here.

Assumptions (T7.1 owns the re-check model, review g6a cycle 3 W3): the re-check starts from fresh window state
seeded only by the upload (no feed readings already in the car's windows), and the rule is evaluated after each
applied sample. Stage 1's runnable rule (>= 3 readings, median interval) is not mirrored.

No AWS, no Java. Real rows (``seed_critical_events.ROWS``), real manifests, catalog and DBC frame cycles.
"""
from __future__ import annotations

import os
import random
import re
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import compile_critical_campaigns as cc  # noqa: E402
import seed_critical_events  # noqa: E402

_WINDOW_STATE_JAVA = os.path.join(_SCRIPTS_DIR, "..", "..", "modules", "flink", "src", "main", "java", "com", "cms",
                                  "telemetry", "criticalevents", "WindowState.java")
MIN_READINGS_PER_WINDOW = 2


class Window:
    """``WindowState`` (Java) for one (signal, period); ``phase`` 0 is the engine's epoch alignment."""

    def __init__(self, period: int, phase: int = 0):
        self.period, self.phase = period, phase
        self.started = False
        self.start = 0
        self.values: list = []
        self.last = None
        self.prev = None

    def start_of(self, t: int) -> int:
        return (t - self.phase) // self.period * self.period + self.phase

    def add(self, t: int, v: float) -> None:
        w = self.start_of(t)
        if not self.started:
            self.started, self.start, self.values = True, w, [v]
            return
        if t < self.start:
            return  # LATE_IGNORED
        if w == self.start:
            self.values.append(v)
            return
        closed = list(self.values) if len(self.values) >= MIN_READINGS_PER_WINDOW else None
        if w == self.start + self.period:
            self.prev, self.last = self.last, closed
        else:  # a whole window skipped
            self.last, self.prev = None, closed
        self.start, self.values = w, [v]


_FN = re.compile(r"(prev_)?last_window_(min|max|avg)\(signal\((\d+)\), (\d+)\)")
_SIG = re.compile(r"signal\((\d+)\)")
_AGG = {"min": min, "max": max, "avg": lambda xs: sum(xs) / len(xs)}


class Evaluator:
    """One condition over a stream of (t, signal_id, value) readings; ``step`` returns True/False/None (UNDEFINED)."""

    def __init__(self, expr: str, phase: int = 0):
        self.expr = expr
        self.windows = {(int(m.group(3)), int(m.group(4))): Window(int(m.group(4)), phase)
                        for m in _FN.finditer(expr)}
        self.latest: dict = {}

    def step(self, t: int, sid: int, v: float):
        self.latest[sid] = v
        for (s, _p), w in self.windows.items():
            if s == sid:
                w.add(t, v)
        return self.value()

    def value(self):
        undefined = []

        def fn(m):
            w = self.windows[(int(m.group(3)), int(m.group(4)))]
            vals = w.prev if m.group(1) else w.last
            if vals is None:
                undefined.append(m.group(0))
                return "0"
            return repr(_AGG[m.group(2)](vals))

        def sig(m):
            sid = int(m.group(1))
            if sid not in self.latest:
                undefined.append(m.group(0))
                return "0"
            return repr(self.latest[sid])

        py = _SIG.sub(sig, _FN.sub(fn, self.expr)).replace(" AND ", " and ").replace(" OR ", " or ")
        if undefined:
            return None  # CriticalEventEvaluator: any UNDEFINED term -> UNDEFINED, never a match
        return bool(eval(py, {"__builtins__": {}}))  # noqa: S307  (our own seed strings, numbers only)


# ---------------------------------------------------------------------------
# Compiled campaigns and scripted events
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def frame_cycles():
    return cc.load_frame_cycles(cc.load_catalog())


@pytest.fixture(scope="module")
def compiled(frame_cycles):
    catalog = cc.load_catalog()
    models = cc.load_model_signals(catalog)
    campaigns, _skips, refusals = cc.compile_rows(seed_critical_events.ROWS, models, cc.catalog_index(catalog),
                                                  frame_cycles)
    assert refusals == []
    out: dict = {}
    for c in campaigns:  # one per event: every model's copy carries the same scheme
        out.setdefault(c["campaignName"], c)
    return out


def _rows():
    return {r["event_id"]: r for r in seed_critical_events.ROWS}


def _cloud_conditions(row: dict) -> list:
    if row.get("any_of"):
        return [a["condition"] for a in row["any_of"]]
    if row.get("forms"):  # 2a rows: each form is evaluated on its own (T7.5c)
        return [f["condition"] for f in row["forms"]]
    return [row["condition"]]


def _step(o):
    """Value of a signal that switches from *before* to *after* at onset *o*."""
    return lambda before, after: (lambda t: after if t >= o else before)


def _tire(o):
    s = _step(o)  # full deflation: the pressure ends at 0 kPa (review g6a cycle 3 W2)
    return {196: s(240.0, 0.0), 199: lambda t: 240.0, 202: lambda t: 240.0, 205: lambda t: 240.0,
            1401: s(0.2, 2.0)}


def _vibration(o):
    return {1401: _step(o)(0.2, 1.4), 66: lambda t: 60.0}


def _stalled(o):
    return {56: _step(o)(2000.0, 0.0), 66: lambda t: 40.0, 60: lambda t: 1.0}


def _vibration_for(duration_ms):
    """Severe vibration lasting *duration_ms* from onset, then smooth again."""
    return lambda o: {1401: lambda t: 1.4 if o <= t < o + duration_ms else 0.2, 66: lambda t: 60.0}


def _stalled_for(duration_ms):
    """Engine stalled at speed for *duration_ms* from onset, then restarted."""
    return lambda o: {56: lambda t: 0.0 if o <= t < o + duration_ms else 2000.0, 66: lambda t: 40.0,
                      60: lambda t: 1.0}


def _crash(o):
    # Crash latches at o; the car slows from 60 km/h to rest over 5 s after it.
    return {1407: _step(o)(0.0, 1.0), 66: lambda t: 60.0 if t < o else max(0.0, 60.0 - 12.0 * (t - o) / 1000.0)}


# event: (scripted signals, onset range, run length ms)
SCENARIOS = {
    "critical_event.tire_blowout": (_tire, range(20000, 23000, 375), 45000),
    "critical_event.wheel_vibration_severe": (_vibration, range(30000, 40000, 2450), 110000),
    "critical_event.engine_stalled_moving": (_stalled, range(20000, 26000, 1450), 50000),
    "critical_event.crash_stopped": (_crash, range(20000, 22000, 650), 40000),
}


def _ramp(o, start, per_min, cap):
    """*start* until onset *o*, then *per_min* per minute towards *cap* (the generator's ``_ce2b_ramp``)."""
    lo, hi = min(start, cap), max(start, cap)
    return lambda t: start if t < o else min(hi, max(lo, start + per_min * (t - o) / 60_000.0))


def _battery_heating(o):
    mx = _ramp(o, 45.0, 4.0, 68.0)  # max cell 4 °C/min from 45 °C, average 3 °C below
    return {279: mx, 278: lambda t: mx(t) - 3.0}


# Stage 2a rows that carried a car_form until T7.5d (brief p373 T7.5d removed them), scripted as T7.5c's drives.
# Onsets sweep one 60 s cloud window. With their former car forms (FORMER_2A_CAR_FORMS) these rows do NOT confirm
# on their own upload within the compiler's P limit: see test_former_2a_car_forms_do_not_confirm_within_the_limit.
SCENARIOS_2A = {
    "critical_event.ev_battery_heating_fast": (_battery_heating, range(60000, 120000, 7500), 460000),
    "critical_event.drive_overheat_motor": (lambda o: {255: _ramp(o, 95.0, 5.0, 122.0)},
                                            range(60000, 120000, 7500), 460000),
    "critical_event.drive_overheat_transmission": (lambda o: {64: _ramp(o, 95.0, 5.0, 122.0)},
                                                   range(60000, 120000, 7500), 460000),
    "critical_event.charging_system_failed": (lambda o: {45: _ramp(o, 12.6, -0.2, 11.4), 60: lambda t: 1.0,
                                                         66: lambda t: 60.0}, range(60000, 120000, 7500), 460000),
}
# The car_form each of those rows carried (T6.5b) until T7.5d removed it, copied from the removed seed rows.
FORMER_2A_CAR_FORMS = {
    "critical_event.ev_battery_heating_fast": {"condition": "signal(279) >= 55"},
    "critical_event.drive_overheat_motor": {"condition": "signal(255) >= 110"},
    "critical_event.drive_overheat_transmission": {"condition": "signal(64) >= 110"},
    "critical_event.charging_system_failed": {"condition": "signal(45) < 12.0 AND signal(60) == 1"},
}


JITTERS = (0, 5, 20)  # ms of uniform frame-arrival jitter
# Jitter seeds per onset (review t71 c1 W2): ``onset + k * SEED_STEP``. One seed (``onset``) passed the tire row by
# luck while other seeds missed jittered blowouts.
SEED_STEP = 7919
SEEDS = tuple(range(7))


def _stream(signals: dict, options: dict, length: int, frames: dict, jitter: int = 0, seed: int = 0) -> list:
    """The samples FWE keeps: frames at each signal's DBC cycle (*frames*) arriving ±*jitter* ms off schedule, kept
    only when ``receiveTime >= lastSample + minimumSampleIntervalMs`` (FWE v1.3.5). Offsets keep signals off a
    shared instant."""
    rng = random.Random(seed)
    out = []
    for k, (sid, fn) in enumerate(sorted(signals.items())):
        iv = options[str(sid)]["minimumSamplingIntervalMs"]
        cycle = frames[sid]
        nominal, last = 30 + 7 * k, None
        while nominal < length:
            t = nominal + (rng.randint(-jitter, jitter) if jitter else 0)
            if last is None or t >= last + iv:
                out.append((t, sid, fn(t)))
                last = t
            nominal += cycle
    return sorted(out)


def _upload(campaign: dict, row: dict, readings: list, onset: int, phase: int, timer_close: bool):
    """The upload time and the samples FWE uploads (None if the car condition never fires).

    FWE v1.3.5 (decision T1.1(d)) keeps sampling for ``postTriggerCollectionDuration`` P after the trigger and
    uploads at ``trigger + P``: the last ``maxSampleCount`` samples per signal received up to then."""
    scheme = campaign["collectionScheme"]
    post = scheme["postTriggerCollectionDuration"]
    car = Evaluator(scheme["conditionExpression"], phase)
    trig = None
    for i, r in enumerate(readings):
        if car.step(*r) and r[0] >= onset:
            trig = i
            break
    if trig is None:
        return None, []
    t = readings[trig][0]
    before = readings[: trig + 1]
    if timer_close and car.windows:
        boundary = min(w.start_of(t) for w in car.windows.values())  # FWE's timer fired here, before reading t
        before = [r for r in before if r[0] < boundary]
        t = boundary
    if post:
        t += post
        before = [r for r in readings if r[0] <= t]  # pre-trigger buffer plus everything sampled until upload
    up = []
    for sid, opt in scheme["signalOptions"].items():
        up += [r for r in before if r[1] == int(sid)][-opt["maxSampleCount"]:]
    return t, sorted(up)


def _valid_ranges(row: dict) -> dict:
    """``{signal_id: (valid_min, valid_max)}`` over the row's inputs and any form's."""
    inputs = list(row.get("inputs") or [])
    for alt in (row.get("any_of") or []) + (row.get("forms") or []):
        inputs += alt.get("inputs") or []
    return {int(i["signal_id"]): (i["valid_min"], i["valid_max"]) for i in inputs}


# FWTelemetryProcessor's full-sample bounds (T7.5c): per field, then in total, then in serialized bytes, each keeping
# the newest. Pinned to the Java constants by test_processor_bounds_match_the_java_processor.
FULL_SAMPLE_CAP_PER_SIGNAL = 3000  # AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP
FULL_SAMPLE_TOTAL_CAP = 4000
FULL_SAMPLE_BYTE_BUDGET = 256 * 1024
_ITEM_BYTES = len('{"t":1796688000000,"v":-12.3456}') + 1  # an upper bound per serialized sample (and its comma)


def _processor_kept(upload: list) -> list:
    """What ``FWTelemetryProcessor.addFullSamples`` passes to the engine: the newest ``FULL_SAMPLE_CAP_PER_SIGNAL``
    per signal, then the newest ``FULL_SAMPLE_TOTAL_CAP`` and ``FULL_SAMPLE_BYTE_BUDGET`` (bytes bounded above by
    ``_ITEM_BYTES`` per sample) across signals; the oldest are dropped."""
    kept = []
    for sid in sorted({r[1] for r in upload}):
        kept += sorted(r for r in upload if r[1] == sid)[-FULL_SAMPLE_CAP_PER_SIGNAL:]
    kept.sort()
    kept = kept[max(0, len(kept) - FULL_SAMPLE_TOTAL_CAP):]
    return kept[max(0, len(kept) - FULL_SAMPLE_BYTE_BUDGET // _ITEM_BYTES):]


def _confirmed(row: dict, upload: list) -> bool:
    ranges = _valid_ranges(row)
    upload = _processor_kept(upload)  # what the engine gets (T7.5c: an upload the processor cuts loses its oldest)
    valid = [r for r in upload if ranges[r[1]][0] <= r[2] <= ranges[r[1]][1]]  # EventRule.Input.isValid
    for cond in _cloud_conditions(row):
        ev = Evaluator(cond)
        if any(ev.step(*r) is True for r in valid):
            return True
    return False


def _failures(compiled, frames: dict, event_id: str, row: dict | None = None, jitter: int = 0,
              signals_of=None, onsets=None, length=None, seeds=(0,)):
    row = row or _rows()[event_id]
    campaign = compiled[cc.event_name(event_id)]
    d_signals, d_onsets, d_length = SCENARIOS.get(event_id) or SCENARIOS_2A[event_id]
    signals_of, onsets, length = signals_of or d_signals, onsets or d_onsets, length or d_length
    car_windows = [int(p) for _x, _a, _s, p in _FN.findall(campaign["collectionScheme"]["conditionExpression"])]
    phases = range(0, max(car_windows), max(car_windows) // 8) if car_windows else [0]
    bad = []
    for onset in onsets:
        for k in seeds:
            if k and not jitter:
                continue  # no jitter: every seed gives the same stream
            readings = _stream(signals_of(onset), campaign["collectionScheme"]["signalOptions"], length, frames,
                               jitter, seed=onset + k * SEED_STEP)
            for phase in phases:
                for timer_close in (False, True):
                    t, up = _upload(campaign, row, readings, onset, phase, timer_close)
                    if t is None or not _confirmed(row, up):
                        bad.append((onset, k, phase, timer_close, t))
    return bad


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_window_mirror_matches_the_java_constant():
    src = open(_WINDOW_STATE_JAVA, encoding="utf-8").read()
    m = re.search(r"MIN_READINGS_PER_WINDOW\s*=\s*(\d+)\s*;", src)
    assert m and int(m.group(1)) == MIN_READINGS_PER_WINDOW
    assert "Math.floorDiv(carTimeMs, periodMs) * periodMs" in src  # epoch-aligned, as Window(phase=0)


def test_window_mirror_semantics():
    w = Window(1000)
    for t, v in ((100, 1.0), (600, 3.0), (1200, 5.0)):
        w.add(t, v)
    assert (w.last, w.prev) == ([1.0, 3.0], None)
    w.add(1500, 7.0)
    w.add(3100, 9.0)  # skips window 2000: last unavailable, prev <- the collecting window
    assert (w.last, w.prev) == (None, [5.0, 7.0])
    one = Window(1000)
    one.add(100, 1.0)
    one.add(1100, 2.0)
    assert one.last is None  # a closed window with one reading is UNDEFINED
    ev = Evaluator("last_window_max(signal(1), 1000) < 5 AND signal(2) == 1")
    assert ev.step(100, 1, 1.0) is None and ev.step(600, 1, 2.0) is None
    assert ev.step(1100, 1, 9.0) is None  # window defined, signal(2) not yet read
    assert ev.step(1200, 2, 1.0) is True


def test_every_car_form_row_is_scripted(compiled):
    """Every row carrying car_form is scripted here and compiles. Since T7.5d that is the 2b set: a 2a car_form
    re-added must get a SCENARIOS entry and confirm on its upload before it can come back."""
    with_car = {r["event_id"] for r in seed_critical_events.ROWS if "car_form" in r and r.get("family") != "geofence"}
    assert with_car == set(SCENARIOS)
    # Geofencing T7.2: the geofence family's car rows are vehicle_moved's alone, confirmed by its hold mirror below.
    assert {r["event_id"] for r in seed_critical_events.ROWS
            if "car_form" in r and r.get("family") == "geofence"} == {MOVED}
    assert {cc.event_name(e) for e in with_car} <= set(compiled)


@pytest.mark.parametrize("jitter", JITTERS)
@pytest.mark.parametrize("event_id", sorted(SCENARIOS))
def test_cloud_rule_confirms_the_compiled_upload(compiled, frame_cycles, event_id, jitter):
    """Mutants: MW1 (tire cloud windows back to 1000 ms: one TPMS reading per window, UNDEFINED), MW2 (vibration
    car form back to the instantaneous `signal(1401) >= 1.0 AND signal(66) > 30`), MH (history halved in
    row_history_ms), MSAME (car windows equal to the cloud's, the review's suggestion: fails on car-clock phases
    not aligned with the epoch), MJ (tire pressure sample_interval_ms back to 1000: the jittered cases lose every
    early frame), MV (tire pressure valid_min back to 6.89: the 0 kPa end state is dropped), M1401 (1401 back at
    100 ms: jittered blowouts on seeds other than ``onset`` miss, review t71 c1 W2). Each fails here. Seeds
    ``onset + k * 7919`` for k in ``SEEDS``."""
    assert _failures(compiled, frame_cycles, event_id, jitter=jitter, seeds=SEEDS) == []


# Detection floor (T7.1d, decision 166 Q2; before it, review g6a cycle 3 W4 / decision 151's 2W car windows gave 40 s
# and 12 s): with a car window W and postTriggerCollectionDuration W, an episode of 2W always alerts, the same floor
# as the cloud rule alone. Pinned so a later window or P change shows up.
@pytest.mark.parametrize("jitter", (0, 5))
def test_vibration_detection_floor(compiled, frame_cycles, jitter):
    ev = "critical_event.wheel_vibration_severe"
    onsets, length = range(30000, 40000, 2450), 110000
    assert _failures(compiled, frame_cycles, ev, jitter=jitter, signals_of=_vibration_for(20000),
                     onsets=onsets, length=length) == []  # >= 20 s (2W) always alerts
    assert _failures(compiled, frame_cycles, ev, jitter=jitter, signals_of=_vibration_for(15000),
                     onsets=onsets, length=length) != []  # 15 s may be missed (documented floor)


@pytest.mark.parametrize("jitter", (0, 5))
def test_stall_detection_floor(compiled, frame_cycles, jitter):
    ev = "critical_event.engine_stalled_moving"
    onsets, length = range(20000, 26000, 1450), 50000
    assert _failures(compiled, frame_cycles, ev, jitter=jitter, signals_of=_stalled_for(6100),
                     onsets=onsets, length=length) == []  # >= 6.1 s (2W) always alerts
    assert _failures(compiled, frame_cycles, ev, jitter=jitter, signals_of=_stalled_for(4000),
                     onsets=onsets, length=length) != []  # 4 s may be missed (documented floor)


def _latencies(compiled, frames: dict, event_id: str, jitter: int, seeds=(0,)) -> list:
    """Car time from onset to upload (trigger + P) over the step scenario's grid."""
    campaign = compiled[cc.event_name(event_id)]
    row = _rows()[event_id]
    signals_of, onsets, length = SCENARIOS[event_id]
    wins = [int(p) for _x, _a, _s, p in _FN.findall(campaign["collectionScheme"]["conditionExpression"])]
    out = []
    for onset in onsets:
        for k in seeds:
            if k and not jitter:
                continue
            readings = _stream(signals_of(onset), campaign["collectionScheme"]["signalOptions"], length, frames,
                               jitter, seed=onset + k * SEED_STEP)
            for phase in range(0, max(wins), max(wins) // 8):
                for timer_close in (False, True):
                    t, _up = _upload(campaign, row, readings, onset, phase, timer_close)
                    out.append(t - onset)
    return out


# Worst car-time latency, onset to upload, under T7.1d vs the 2W car windows it replaced (vibration 37.8 s, stall
# 11.7 s over the full jitter/seed grid): P adds W to every upload, the shorter car window takes back more.
@pytest.mark.parametrize("event_id, bound", [("critical_event.wheel_vibration_severe", 30000),
                                             ("critical_event.engine_stalled_moving", 9000)])
def test_upload_latency_no_worse_than_the_2w_windows(compiled, frame_cycles, event_id, bound):
    lat = [x for j in JITTERS for x in _latencies(compiled, frame_cycles, event_id, j, SEEDS)]
    assert max(lat) <= bound


@pytest.mark.parametrize("event_id", ["critical_event.wheel_vibration_severe", "critical_event.engine_stalled_moving"])
def test_post_trigger_is_what_confirms_the_w_car_window(compiled, frame_cycles, event_id):
    """T7.1d: with P cut to W / 2 (or 0) the W car window misses car-clock phases, so P = W is the smallest P tried
    that confirms (hand-back table). Mutant (a), P ignored by ``_upload``'s upload time, fails the confirm test."""
    name = cc.event_name(event_id)
    full = compiled[name]["collectionScheme"]["postTriggerCollectionDuration"]
    assert full > 0
    for post in (0, full // 2):
        scheme = {**compiled[name]["collectionScheme"], "postTriggerCollectionDuration": post}
        cut = {**compiled, name: {**compiled[name], "collectionScheme": scheme}}
        assert _failures(cut, frame_cycles, event_id, jitter=5) != [], post


def _tire_sensor_fault(o):
    """A dead TPMS sensor: FL reads 0 kPa from *o*, but the car rides smooth (1401 stays 0.2 g, below 1.5 g)."""
    return {196: _step(o)(240.0, 0.0), 199: lambda t: 240.0, 202: lambda t: 240.0, 205: lambda t: 240.0,
            1401: lambda t: 0.2}


_VIBRATION_TERM = " AND last_window_max(signal(1401), 2000) >= 1.5"


def _sensor_fault_outcomes(compiled, frames: dict, row: dict) -> tuple:
    """(uploads triggered, uploads the cloud rule confirms) over the tire blowout sweep with a sensor fault."""
    ev = "critical_event.tire_blowout"
    campaign = compiled[cc.event_name(ev)]
    _s, onsets, length = SCENARIOS[ev]
    car_windows = [int(p) for _x, _a, _s2, p in _FN.findall(campaign["collectionScheme"]["conditionExpression"])]
    triggered = confirmed = 0
    for onset in onsets:
        readings = _stream(_tire_sensor_fault(onset), campaign["collectionScheme"]["signalOptions"], length, frames,
                           seed=onset)
        for phase in range(0, max(car_windows), max(car_windows) // 8):
            for timer_close in (False, True):
                t, up = _upload(campaign, row, readings, onset, phase, timer_close)
                if t is None:
                    continue
                triggered += 1
                confirmed += _confirmed(row, up)
    return triggered, confirmed


def test_tire_sensor_fault_never_confirms_blowout(compiled, frame_cycles):
    """Review g6a c4 S2: a pressure that falls to 0 kPa with 1401 smooth (< 1.5 g) is a sensor fault, not a blowout.
    The car form (pressure only) triggers and uploads, and tire_blowout's cloud condition is never TRUE on any
    upload. Mutant: the 1401 term removed from the cloud condition (this test's copy of the row only) -> confirmed,
    pinned by the second half."""
    row = _rows()["critical_event.tire_blowout"]
    assert all(_VIBRATION_TERM in a["condition"] for a in row["any_of"])
    triggered, confirmed = _sensor_fault_outcomes(compiled, frame_cycles, row)
    assert triggered > 0, "the car form must fire on the dead sensor, or the scenario proves nothing"
    assert confirmed == 0
    no_vibration = {**row, "any_of": [{**a, "condition": a["condition"].replace(_VIBRATION_TERM, "")}
                                      for a in row["any_of"]]}
    assert _sensor_fault_outcomes(compiled, frame_cycles, no_vibration)[1] > 0, "1401 is what refuses it"


def test_upload_sizes_are_the_compiled_ones(compiled):
    """The per-row buffers the confirmability test runs on (hand-back figures)."""
    got = {name: {sid: (o["minimumSamplingIntervalMs"], o["maxSampleCount"])
                  for sid, o in c["collectionScheme"]["signalOptions"].items()}
           for name, c in compiled.items() if name in {cc.event_name(e) for e in SCENARIOS}}
    assert got == {
        "cms-critical-tire_blowout": {"196": (500, 10), "199": (500, 10), "202": (500, 10), "205": (500, 10),
                                      "1401": (50, 91)},
        "cms-critical-wheel_vibration_severe": {"1401": (50, 401), "66": (50, 401)},
        "cms-critical-engine_stalled_moving": {"56": (50, 121), "66": (50, 121), "60": (50, 121)},
        "cms-critical-crash_stopped": {"1407": (50, 1), "66": (50, 1)},
    }
    rows = _rows()
    assert {e: cc.row_history_ms(rows[e]) for e in SCENARIOS} == {
        "critical_event.tire_blowout": 9000, "critical_event.wheel_vibration_severe": 30000,
        "critical_event.engine_stalled_moving": 9000, "critical_event.crash_stopped": 0}
    # T7.1d: the buffers hold history + P, so they are unchanged from the 2W car windows (40 s, 12 s).
    assert {e: cc.buffer_ms(rows[e]) for e in SCENARIOS} == {
        "critical_event.tire_blowout": 9000, "critical_event.wheel_vibration_severe": 40000,
        "critical_event.engine_stalled_moving": 12000, "critical_event.crash_stopped": 0}


# ---------------------------------------------------------------------------
# Former stage 2a car forms (T7.5c evidence; T7.5d removed them)
# ---------------------------------------------------------------------------

_FWT_PROCESSOR_JAVA = os.path.join(_SCRIPTS_DIR, "..", "..", "modules", "flink", "src", "main", "java", "com", "cms",
                                   "telemetry", "FWTelemetryProcessor.java")
_AGENT_FEATURES_JAVA = os.path.join(os.path.dirname(_FWT_PROCESSOR_JAVA), "AgentFeatures.java")


def test_processor_bounds_match_the_java_processor():
    src = open(_FWT_PROCESSOR_JAVA, encoding="utf-8").read()
    feat = open(_AGENT_FEATURES_JAVA, encoding="utf-8").read()
    assert "FULL_SAMPLE_CAP_PER_SIGNAL = AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP;" in src
    assert re.search(r"DEFAULT_SAMPLE_BUFFER_CAP\s*=\s*3_000\s*;", feat) and FULL_SAMPLE_CAP_PER_SIGNAL == 3000
    assert re.search(r"FULL_SAMPLE_TOTAL_CAP\s*=\s*4000\s*;", src) and FULL_SAMPLE_TOTAL_CAP == 4000
    assert re.search(r"FULL_SAMPLE_BYTE_BUDGET\s*=\s*256 \* 1024\s*;", src)
    assert cc.FULL_SAMPLE_TOTAL_CAP == FULL_SAMPLE_TOTAL_CAP


def test_processor_cut_keeps_the_newest():
    up = [(t, 1, 0.0) for t in range(3500)] + [(t, 2, 0.0) for t in range(1000, 2500)]
    kept = _processor_kept(up)
    capped = sorted([r for r in up if r[1] == 2] + [r for r in up if r[1] == 1 and r[0] >= 500])  # 3000 of signal 1
    assert kept == capped[-FULL_SAMPLE_TOTAL_CAP:]  # then the newest 4000 across signals
    assert _processor_kept(up[:10]) == sorted(up[:10])


@pytest.fixture(scope="module")
def compile_inputs():
    catalog = cc.load_catalog()
    return cc.load_model_signals(catalog), cc.catalog_index(catalog)


def _compile_with_post(row: dict, post: int, compile_inputs, frames: dict):
    """(campaign, refusal codes) for *row* compiled with ``postTriggerCollectionDuration`` *post*."""
    models, idx = compile_inputs
    tuned = {**row, "car_form": {**row["car_form"], "postTriggerCollectionDuration": post}}
    campaigns, _skips, refusals = cc.compile_rows([tuned], models, idx, frames)
    return (campaigns[0] if campaigns else None), [r.code for r in refusals]


# T7.5c findings (mirror grid: jitter 0/5/20 x 7 seeds x 8 onsets over one 60 s window x 2 close models = 240 cases;
# instantaneous car forms, so one car-clock phase). The car form fires when the reading crosses the threshold; the
# cloud's last closed 60 s average reaches it only once a whole window centred at or after the crossing has closed,
# 30-90 s later. Failures out of 240:
#   ev_battery_heating_fast       P 0: 240, 30 s: 238, 45 s: 172, 60 s (limit): 132; 0 only from P 100 s
#   drive_overheat_motor          P 0: 240, 30 s: 240, 45 s: 182, 60 s (limit): 122; 0 only from P 100 s
#   drive_overheat_transmission   P 0: 240, 30 s: 240, 45 s: 196, 60 s (limit): 130; 0 only from P 100 s
#   charging_system_failed        P 0: 240; compiles only up to P 10 s (3993 of FULL_SAMPLE_TOTAL_CAP 4000: 60 and 66
#                                 at their 100 ms catalog cycle, which sample_interval_ms can't coarsen), still 240
# So T7.5d (brief p373) removed the four car_forms: the rows alert from the 15 s feed (trigger: cloud) only. This test
# applies each former car form inline and keeps the finding: none confirms at any P the compiler accepts.
@pytest.mark.parametrize("event_id", sorted(SCENARIOS_2A))
def test_former_2a_car_forms_do_not_confirm_within_the_limit(frame_cycles, compile_inputs, event_id):
    assert set(FORMER_2A_CAR_FORMS) == set(SCENARIOS_2A)
    seeded = _rows()[event_id]
    assert "car_form" not in seeded  # removed (T7.5d); test_every_car_form_row_is_scripted guards a re-add
    row = {**seeded, "car_form": FORMER_2A_CAR_FORMS[event_id]}
    name = cc.event_name(event_id)
    _s, onsets, _l = SCENARIOS_2A[event_id]
    cases = len(onsets) * len(SEEDS) * 2
    campaign, codes = _compile_with_post(row, 0, compile_inputs, frame_cycles)
    assert codes == [] and campaign["collectionScheme"]["postTriggerCollectionDuration"] == 0
    p0 = {name: campaign}
    assert len(_failures(p0, frame_cycles, event_id, row=row, jitter=5, seeds=SEEDS)) == cases  # P 0: never confirms
    limit = cc.longest_cloud_window_ms(row)
    assert limit == 60000
    best = limit
    campaign, codes = _compile_with_post(row, best, compile_inputs, frame_cycles)
    while campaign is None:  # the largest P the compiler accepts (charging: the 4000 total cap)
        assert codes == [cc.SAMPLE_BUFFER_OVER_TOTAL], codes
        best -= 1000
        campaign, codes = _compile_with_post(row, best, compile_inputs, frame_cycles)
    assert best == (10000 if event_id == "critical_event.charging_system_failed" else limit)
    cut = {name: campaign}
    assert _failures(cut, frame_cycles, event_id, row=row, jitter=5, seeds=SEEDS) != []  # still misses at the largest P


# ── vehicle_moved car trigger (geofencing spec 2026-12-12-geofencing D7, T7.2) ──────────────────────────────────
# The cloud side is not a condition row: CriticalEventEngine feeds the upload's 60/66 samples, in car-time order, to
# VehicleMovedEvaluator (form moving_ignition_off), whose hold opens after HOLD_MS of car time with >= 2 readings,
# ignition off and speed above 5 mph (no location rides the upload, so the 200 m anchor half never helps here). Each
# sample is one reading carrying the latest ignition and speed seen at or before it (the engine's merge). Mirror of
# geofence/VehicleMovedEvaluator.java + HoldTracker.java; constants pinned to the Java below.

MOVED = "critical_event.vehicle_moved"
_MOVED_JAVA = os.path.join(_SCRIPTS_DIR, "..", "..", "modules", "flink", "src", "main", "java", "com", "cms",
                           "telemetry", "criticalevents", "geofence", "VehicleMovedEvaluator.java")
MOVED_HOLD_MS = 60_000
MOVED_MAX_GAP_MS = 60_000
MOVED_SPEED_MPH = 5.0
KM_PER_MILE = 1.609344
# A tow: parked with the ignition off, then pulled away, reaching its speed over MOVED_RAMP_MS.
MOVED_RAMP_MS = 3_000
MOVED_ONSETS = tuple(20_000 + k * 1_337 for k in range(8))


def _moved_confirmed(upload: list) -> bool:
    """The engine's moved re-check over *upload* (``(t, signal, value)``, any order): True when the hold opens."""
    ign = spd = None
    start = last = None
    count = 0
    for t, sid, v in _processor_kept(upload):
        if sid == 60:
            if v not in (0.0, 1.0):
                continue  # valid range [0, 1], integral
            ign = v
        elif sid == 66:
            if not 0.0 <= v <= 400.0:
                continue
            spd = v
        if ign is None:
            continue
        truth = ign == 0.0 and spd is not None and spd / KM_PER_MILE > MOVED_SPEED_MPH
        if not truth:
            start, count = None, 0
            continue
        if count == 0 or t - last > MOVED_MAX_GAP_MS:
            start, count = t, 1
        else:
            count += 1
        last = t
        if count >= 2 and t - start >= MOVED_HOLD_MS:
            return True
    return False


def _tow_signals(onset: int, kmh: float) -> dict:
    return {60: lambda t: 0.0,
            66: lambda t: 0.0 if t < onset else round(min(kmh, kmh * (t - onset) / MOVED_RAMP_MS), 2)}


def _moved_failures(campaign: dict, frames: dict, kmh: float, jitter: int, post: int | None = None) -> list:
    row = _rows()[MOVED]
    if post is not None:
        campaign = {**campaign, "collectionScheme": {**campaign["collectionScheme"],
                                                      "postTriggerCollectionDuration": post}}
    opts = campaign["collectionScheme"]["signalOptions"]
    misses = []
    for onset in MOVED_ONSETS:
        for seed in SEEDS:
            readings = _stream(_tow_signals(onset, kmh), opts, onset + 120_000, frames, jitter,
                               seed=onset + seed * SEED_STEP)
            _t, up = _upload(campaign, row, readings, onset, 0, False)
            if not up or not _moved_confirmed(up):
                misses.append((onset, seed))
    return misses


def test_moved_mirror_constants_match_the_java():
    src = open(_MOVED_JAVA, encoding="utf-8").read()
    assert re.search(r"HOLD_MS\s*=\s*60_000L\s*;", src) and MOVED_HOLD_MS == cc.MOVED_HOLD_MS == 60_000
    assert re.search(r"MAX_GAP_MS\s*=\s*HOLD_MS\s*;", src)
    assert re.search(r"SPEED_THRESHOLD_MPH\s*=\s*5\.0\s*;", src)
    assert re.search(r"CAR_TRIGGER_MIN_POST_MS\s*=\s*HOLD_MS\s*\+\s*2_000L\s*;", src)
    assert re.search(r"CAR_TRIGGER_MAX_POST_MS\s*=\s*90_000L\s*;", src)
    assert (cc.MOVED_MIN_POST_TRIGGER_MS, cc.MOVED_MAX_POST_TRIGGER_MS) == (62_000, 90_000)


@pytest.mark.parametrize("jitter", JITTERS)
@pytest.mark.parametrize("kmh", [9.0, 13.0, 24.0])
def test_moved_upload_confirms_the_hold(compiled, frame_cycles, kmh, jitter):
    """One upload of the compiled cms-critical-vehicle_moved campaign opens the moved hold, for a slow (9 km/h,
    5.6 mph) to a 15 mph tow, every onset, seed and jitter. Mutants: post-trigger 50 s (below the hold) ->
    test_moved_short_post_trigger_never_confirms; car condition speed threshold above the cloud's
    (test_moved_car_condition_is_the_cloud_threshold)."""
    assert _moved_failures(compiled[cc.event_name(MOVED)], frame_cycles, kmh, jitter) == []


def test_moved_short_post_trigger_never_confirms(compiled, frame_cycles):
    """Not vacuous: with 50 s of post-trigger collection (the compiler refuses it) no upload holds 60 s."""
    campaign = compiled[cc.event_name(MOVED)]
    assert len(_moved_failures(campaign, frame_cycles, 13.0, 5, post=50_000)) == len(MOVED_ONSETS) * len(SEEDS)


def test_moved_no_upload_below_the_threshold(compiled, frame_cycles):
    """A car rolling at 7 km/h (4.3 mph, under both thresholds) never triggers, so it uploads nothing."""
    campaign = compiled[cc.event_name(MOVED)]
    row = _rows()[MOVED]
    readings = _stream(_tow_signals(20_000, 7.0), campaign["collectionScheme"]["signalOptions"], 150_000,
                       frame_cycles)
    assert _upload(campaign, row, readings, 20_000, 0, False) == (None, [])


def test_moved_car_condition_is_the_cloud_threshold():
    """The car condition starts the upload where the cloud's hold can start: 66 > 8.05 km/h is above 5 mph
    (8.0467 km/h) by under 0.01 km/h, with the ignition off. A higher car threshold would start the upload late."""
    cond = _rows()[MOVED]["car_form"]["condition"]
    m = re.fullmatch(r"signal\(60\) == 0 AND signal\(66\) > ([\d.]+)", cond)
    assert m, cond
    kmh = float(m.group(1))
    assert MOVED_SPEED_MPH * KM_PER_MILE <= kmh < MOVED_SPEED_MPH * KM_PER_MILE + 0.01
