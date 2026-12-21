# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T5.1: ScenarioSession unit tests (spec §D5, D7, D8 / M10, M11).

Covers
------
S1  start() calls run_row.mark('running'); session.active is True.
S2  on_tick while active returns [] when EVENT_MESSAGES is empty (M11:
    no cyclic frame returned directly while the cyclic bus is alive).
S3  A frame ID in EVENT_MESSAGES is returned by on_tick directly.
S4  STEADY_FIRST_TICK values are frozen: the first-tick value survives
    into the cyclic-bus base on subsequent ticks.
S5  Bus death: the next on_tick marks run_row 'aborted' once and returns
    ALL frames as the D7 fallback (M10).
S6  A raising run_row does not break on_tick.
S7  The AEB event in collision_avoidance is recorded exactly once in
    run_row with startMs < endMs.
S8  end_motion() → on_tick: the overlay returns Vehicle.Speed ≈ 0.
S9  close() is idempotent; marks 'completed' exactly once.
S10 close() does not mark 'completed' after an abort.
"""
from __future__ import annotations

import os
import sys
import unittest
from typing import Any, Dict, Optional
from unittest.mock import patch

# ---------------------------------------------------------------------------
# sys.path: add services/simulation and services/ so direct imports work
# ---------------------------------------------------------------------------
_HERE     = os.path.dirname(os.path.abspath(__file__))
_SIM      = os.path.dirname(_HERE)
_SERVICES = os.path.dirname(_SIM)
sys.path.insert(0, _SIM)
sys.path.insert(0, _SERVICES)

from can_encoder import CANEncoder                              # noqa: E402
from can_cycle_times import EVENT_MESSAGES as _REAL_EVENT_MSGS  # noqa: E402
from scenarios.can_binding import CanBinding                    # noqa: E402
from scenarios.motion import RoutePlan                          # noqa: E402
from scenarios.session import ScenarioSession                   # noqa: E402

try:
    from _shared.sim_scenarios import (                         # type: ignore[import]
        load_library, STEADY_FIRST_TICK,
    )
except ImportError:
    from services._shared.sim_scenarios import (                # type: ignore[import,no-redef]
        load_library, STEADY_FIRST_TICK,
    )

# ---------------------------------------------------------------------------
# Module-level shared fixtures (loaded once)
# ---------------------------------------------------------------------------

_ENCODER = CANEncoder()
_BINDING = CanBinding()
_LIBRARY = load_library(signal_ranges=_BINDING.ranges())

TICK_S   = 15.0
N_POINTS = 40           # (40 − 1) × 15 s = 585 s trip; collision_avoidance minTripSeconds=240


def _make_route(n: int = N_POINTS) -> list:
    lat_step = 0.001
    return [{'lat': 37.0 + i * lat_step, 'lng': -122.0} for i in range(n)]


def _make_plan(n: int = N_POINTS) -> RoutePlan:
    return RoutePlan(points=_make_route(n), powertrain='ICE', tick_s=TICK_S)


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------

class FakeCyclicBus:
    """Minimal CyclicCanBus stand-in: no background thread."""

    def __init__(self, bus: Any, db: Any, *, clock=None, **kwargs: Any) -> None:
        self.bus = bus
        self.db  = db
        self.alive      = True
        self.last_error: Optional[str] = None
        self.frames_sent = 0
        self.overruns    = 0
        self._base: Dict = {}
        self._overlay_fn = None

    def set_base(self, base: dict) -> None:
        self._base = {fid: dict(sigs) for fid, sigs in base.items()}

    def set_overlay(self, fn) -> None:
        self._overlay_fn = fn

    def start(self) -> None:
        pass  # no thread

    def stop(self, timeout_s: float = 2.0) -> None:
        pass  # idempotent no-op; tests control .alive directly


class FakeBus:
    """Records sent messages; can be made to raise on send()."""

    def __init__(self) -> None:
        self.sent = []
        self.fail = False
        self.shutdown_calls = 0

    def send(self, msg) -> None:
        if self.fail:
            raise OSError('simulated bus failure')
        self.sent.append(msg)

    def shutdown(self) -> None:
        self.shutdown_calls += 1


class RecordingRunRow:
    """Records calls; optionally raises on every call."""

    def __init__(self, raise_on_call: bool = False) -> None:
        self.calls = []
        self._raise = raise_on_call

    def mark(self, status: str, reason: Optional[str] = None) -> None:
        if self._raise:
            raise RuntimeError('run_row exploded')
        self.calls.append(('mark', status, reason))

    def add_event(self, event: dict) -> None:
        if self._raise:
            raise RuntimeError('run_row exploded')
        self.calls.append(('add_event', dict(event)))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_per_message() -> Dict[int, Dict[str, float]]:
    """Encode a small telemetry dict → per-message signal dicts.

    Includes 'infoPhoneConn' so that Vehicle.CMS.Cabin.Infotainment.PhoneConnected
    (a STEADY_FIRST_TICK signal) is present in the returned map.
    """
    telem = {
        'speed':         15.0,
        'ignitionOn':    1,
        'lat':           37.0,
        'lng':           -122.0,
        'heading':       0.0,
        'engineRPM':     1500.0,
        'infoPhoneConn': 1,    # Vehicle.CMS.Cabin.Infotainment.PhoneConnected ∈ STEADY_FIRST_TICK
    }
    return _ENCODER.encode_signal_dicts(telem)


def _build_session(
    doc=None,
    run_row=None,
    bus_obj=None,
    **kwargs,
) -> tuple:
    """Return (session, run_row, bus_obj)."""
    doc     = doc     or _LIBRARY['collision_avoidance']
    plan    = _make_plan()
    rr      = run_row or RecordingRunRow()
    bus_obj = bus_obj or FakeBus()

    def _bus_factory(channel, interface='socketcan'):
        return bus_obj

    session = ScenarioSession(
        doc=doc,
        plan=plan,
        seed=42,
        trip_index=0,
        channel='vcan0',
        encoder=_ENCODER,
        binding=_BINDING,
        run_row=rr,
        bus_factory=_bus_factory,
        **kwargs,
    )
    return session, rr, bus_obj


def _start_with_fake_cyclic(session: ScenarioSession) -> ScenarioSession:
    """Patch CyclicCanBus with FakeCyclicBus and start the session."""
    with patch('scenarios.session.CyclicCanBus', FakeCyclicBus):
        session.start()
    return session


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestScenarioSession(unittest.TestCase):

    # S1 ───────────────────────────────────────────────────────────────────
    def test_start_marks_running(self):
        """start() calls run_row.mark('running') and sets active=True."""
        session, rr, _ = _build_session()
        _start_with_fake_cyclic(session)

        marks = [(c[1]) for c in rr.calls if c[0] == 'mark']
        self.assertIn('running', marks)
        self.assertTrue(session.active)

    # S2 / M11 ─────────────────────────────────────────────────────────────
    def test_on_tick_active_returns_only_event_messages(self):
        """M11: while active, no cyclic (non-EVENT_MESSAGES) frame is returned."""
        session, _, _ = _build_session()
        _start_with_fake_cyclic(session)

        per_message = _make_per_message()
        # Confirm we have at least one non-event frame
        non_event_ids = [fid for fid in per_message
                         if fid not in _REAL_EVENT_MSGS]
        self.assertTrue(non_event_ids, 'per_message has no non-event frames')

        result = session.on_tick(per_message)

        returned_ids = {msg.arbitration_id for msg in result}
        for fid in returned_ids:
            self.assertIn(
                fid, _REAL_EVENT_MSGS,
                f'Frame 0x{fid:X} is not an EVENT_MESSAGES frame but was '
                f'returned directly while active (M11 violation)',
            )
        # In A1, EVENT_MESSAGES is empty, so result must be []
        if not _REAL_EVENT_MSGS:
            self.assertEqual(result, [],
                'All frames are cyclic in A1; on_tick must return [] while active')

        session.close()

    # S3 ───────────────────────────────────────────────────────────────────
    def test_event_message_frame_returned_directly(self):
        """A frame in EVENT_MESSAGES is returned by on_tick directly."""
        per_message = _make_per_message()
        self.assertTrue(per_message, 'per_message is empty')
        target_fid = next(iter(per_message))

        session, _, _ = _build_session()
        with patch('scenarios.session.CyclicCanBus', FakeCyclicBus), \
             patch('scenarios.session.EVENT_MESSAGES', frozenset({target_fid})):
            session.start()
            result = session.on_tick(per_message)

        returned_ids = {msg.arbitration_id for msg in result}
        self.assertIn(
            target_fid, returned_ids,
            f'Event frame 0x{target_fid:X} was not returned by on_tick',
        )
        session.close()

    # S4 ───────────────────────────────────────────────────────────────────
    def test_steady_first_tick_frozen_across_ticks(self):
        """STEADY_FIRST_TICK signals are frozen to their first-tick value."""
        session, _, _ = _build_session()
        _start_with_fake_cyclic(session)

        per_message = _make_per_message()

        # Find a STEADY_FIRST_TICK signal present in per_message
        frozen_key: tuple | None = None
        FROZEN_VAL = 7.0
        for fqn in STEADY_FIRST_TICK:
            try:
                fid, sig = _BINDING.resolve(fqn)
            except KeyError:
                continue
            if fid in per_message:
                frozen_key = (fid, sig)
                per_message[fid][sig] = FROZEN_VAL
                break

        if frozen_key is None:
            self.skipTest(
                'No STEADY_FIRST_TICK signal is present in the minimal '
                'per_message; extend _make_per_message to include one.'
            )

        # Tick 1: seed frozen value
        session.on_tick(dict(per_message))
        fid, sig = frozen_key
        self.assertAlmostEqual(
            session._steady_frozen.get(frozen_key, None), FROZEN_VAL, places=4,
            msg=f'Frozen value not stored after first tick',
        )

        # Tick 2: submit a different value; base must still carry frozen value
        per_message2 = {f: dict(s) for f, s in per_message.items()}
        per_message2[fid][sig] = 999.0  # changed on tick 2

        session.on_tick(per_message2)

        base = session._cyclic._base
        self.assertIn(fid, base,
            f'Frame 0x{fid:X} absent from cyclic base after tick 2')
        self.assertAlmostEqual(
            base[fid].get(sig), FROZEN_VAL, places=4,
            msg=f'Signal {sig!r} in cyclic base was not frozen '
                f'(got {base[fid].get(sig)}, want {FROZEN_VAL})',
        )
        session.close()

    # S5 / M10 ─────────────────────────────────────────────────────────────
    def test_bus_death_fallback_returns_all_frames(self):
        """M10: after bus dies, on_tick returns ALL frames (D7 fallback)."""
        session, rr, _ = _build_session()
        _start_with_fake_cyclic(session)

        per_message = _make_per_message()
        session.on_tick(per_message)   # tick 1: seed & arm

        # Simulate bus death
        session._cyclic.alive      = False
        session._cyclic.last_error = 'simulated failure'

        # Tick 2: must detect death, mark aborted, return ALL frames
        result = session.on_tick(per_message)

        self.assertFalse(session.active)
        self.assertEqual(
            len(result), len(per_message),
            f'D7 fallback must return all {len(per_message)} frames '
            f'after bus death (M10); got {len(result)}',
        )
        aborted = [c for c in rr.calls
                   if c[0] == 'mark' and c[1] == 'aborted']
        self.assertEqual(len(aborted), 1,
            f'Expected exactly one aborted mark, got {len(aborted)}')

        session.close()

    def test_bus_death_aborted_only_once(self):
        """run_row gets exactly one 'aborted' even across multiple on_tick calls."""
        session, rr, _ = _build_session()
        _start_with_fake_cyclic(session)

        per_message = _make_per_message()
        session.on_tick(per_message)

        session._cyclic.alive      = False
        session._cyclic.last_error = 'die'

        for _ in range(3):
            session.on_tick(per_message)

        aborted = [c for c in rr.calls if c[0] == 'mark' and c[1] == 'aborted']
        self.assertEqual(len(aborted), 1)
        session.close()

    # S6 ───────────────────────────────────────────────────────────────────
    def test_raising_run_row_does_not_break_on_tick(self):
        """A run_row that always raises must not propagate from on_tick."""
        rr = RecordingRunRow(raise_on_call=True)
        session, _, _ = _build_session(run_row=rr)
        # start() will call mark('running') which will raise internally
        with patch('scenarios.session.CyclicCanBus', FakeCyclicBus):
            session.start()   # run_row raises internally; session still active

        per_message = _make_per_message()
        try:
            session.on_tick(per_message)
        except Exception as exc:
            self.fail(f'on_tick raised with a raising run_row: {exc}')

        # Simulate death → fallback path also calls run_row
        session._cyclic.alive = False
        try:
            session.on_tick(per_message)
        except Exception as exc:
            self.fail(f'on_tick (fallback) raised with a raising run_row: {exc}')

    # S7 ───────────────────────────────────────────────────────────────────
    def test_aeb_event_recorded_once_with_valid_timestamps(self):
        """AEB event written to run_row exactly once with startMs < endMs."""
        doc = _LIBRARY['collision_avoidance']
        session, rr, _ = _build_session(doc=doc)
        _start_with_fake_cyclic(session)

        per_message = _make_per_message()
        # First tick: seeds player and arms overlay
        session.on_tick(per_message)

        # Advance player through the AEB event by calling the overlay directly.
        # collision_avoidance: atTripFraction=0.5, trip_s=(40-1)*15=585s
        #   startS ≈ 0.5 * 585 = 292.5 s   (lead-in starts at 277.5 s)
        #   endS   ≈ 292.5 + 3.8 = 296.3 s
        overlay = session._cyclic._overlay_fn
        self.assertIsNotNone(overlay, 'overlay was not stored on FakeCyclicBus')

        t0 = session._start_clock
        overlay(t0 + 100.0)   # dt ≈ 100 s   (before lead-in)
        overlay(t0 + 293.0)   # dt = 193 s   → player at ~293 s, past startS
        overlay(t0 + 300.0)   # dt =   7 s   → player at ~300 s, past endS

        # W7: event was queued in _pending_events; flush via on_tick
        session.on_tick(per_message)

        events = [c for c in rr.calls if c[0] == 'add_event']
        aeb = [c[1] for c in events
               if c[1]['name'] == 'aeb' and not c[1].get('skipped')]
        self.assertEqual(len(aeb), 1,
            f'Expected 1 AEB event entry, got {len(aeb)}: '
            f'{[c[1] for c in events]}')
        ev = aeb[0]
        self.assertLess(
            ev['startMs'], ev['endMs'],
            f'AEB startMs {ev["startMs"]} must be < endMs {ev["endMs"]}',
        )

        session.close()

    # S8 ───────────────────────────────────────────────────────────────────
    def test_end_motion_gives_speed_zero_in_overlay(self):
        """After end_motion(), overlay returns Vehicle.Speed ≈ 0."""
        session, _, _ = _build_session()
        _start_with_fake_cyclic(session)

        per_message = _make_per_message()
        session.on_tick(per_message)   # seeds player

        session.end_motion()           # player.finish() → speed = 0

        overlay = session._cyclic._overlay_fn
        self.assertIsNotNone(overlay)

        t0 = session._start_clock
        result = overlay(t0 + 1.0)    # 1 s elapsed; speed should stay 0

        fid, sig = _BINDING.resolve('Vehicle.Speed')
        speed = result.get((fid, sig))
        self.assertIsNotNone(speed,
            f'Vehicle.Speed ({sig!r} frame 0x{fid:X}) not in overlay result')
        self.assertAlmostEqual(
            speed, 0.0, delta=0.5,
            msg=f'Speed after end_motion should be ~0, got {speed}',
        )

        session.close()

    # S9 ───────────────────────────────────────────────────────────────────
    def test_close_idempotent_marks_completed_once(self):
        """close() is idempotent and marks 'completed' exactly once."""
        session, rr, _ = _build_session()
        _start_with_fake_cyclic(session)

        per_message = _make_per_message()
        session.on_tick(per_message)

        session.close()
        session.close()   # second call must be a no-op

        completed = [c for c in rr.calls
                     if c[0] == 'mark' and c[1] == 'completed']
        self.assertEqual(len(completed), 1,
            f'Expected exactly one completed mark, got {completed}')
        self.assertFalse(session.active)

    # S10 ──────────────────────────────────────────────────────────────────
    def test_close_no_completed_after_abort(self):
        """close() does not mark 'completed' when the session was aborted."""
        session, rr, _ = _build_session()
        _start_with_fake_cyclic(session)

        per_message = _make_per_message()
        session.on_tick(per_message)

        # Abort via bus death
        session._cyclic.alive      = False
        session._cyclic.last_error = 'die'
        session.on_tick(per_message)
        self.assertTrue(session._aborted)

        session.close()

        completed = [c for c in rr.calls
                     if c[0] == 'mark' and c[1] == 'completed']
        self.assertEqual(len(completed), 0,
            'close() must not mark completed after an abort')

class TestScenarioSessionReviewFixes(unittest.TestCase):
    """Tests added for review-cycle Fix Group 1 (W2, W3a, W7)."""

    # W2: bus shutdown in start() failure path ─────────────────────────────
    def test_start_failure_shuts_down_bus(self):
        """W2: bus.shutdown() is called in start()'s exception path."""
        tracking_bus = FakeBus()

        session, rr, _ = _build_session()
        session._bus_factory = lambda ch, iface='socketcan': tracking_bus

        with patch('scenarios.session.CyclicCanBus',
                   side_effect=RuntimeError('cyclic init failed')):
            with self.assertRaises(RuntimeError):
                session.start()

        self.assertEqual(
            tracking_bus.shutdown_calls, 1,
            'bus.shutdown() must be called once in start() failure path',
        )

    def test_close_shuts_down_bus(self):
        """W2: bus.shutdown() is called in close()."""
        session, rr, bus_obj = _build_session()
        _start_with_fake_cyclic(session)
        session.on_tick(_make_per_message())
        session.close()
        self.assertEqual(
            bus_obj.shutdown_calls, 1,
            'bus.shutdown() must be called once in close()',
        )

    # W3(a): close() aborts on dead sender ────────────────────────────────
    def test_close_aborts_on_dead_sender(self):
        """W3(a): close() marks aborted (not completed) if sender died after last on_tick."""
        session, rr, _ = _build_session()
        _start_with_fake_cyclic(session)

        per_message = _make_per_message()
        session.on_tick(per_message)   # tick — sender still alive

        # Sender dies after the last on_tick (e.g. during ignition-off broadcast)
        session._cyclic.alive = False
        session._cyclic.last_error = 'ENOBUFS'

        session.close()

        completed = [c for c in rr.calls if c[0] == 'mark' and c[1] == 'completed']
        aborted   = [c for c in rr.calls if c[0] == 'mark' and c[1] == 'aborted']

        self.assertEqual(len(completed), 0,
            'close() must not mark completed when sender died (W3a)')
        self.assertEqual(len(aborted), 1,
            'close() must mark aborted exactly once when sender died (W3a)')
        self.assertEqual(aborted[0][2], 'ENOBUFS',
            'aborted reason must be the sender last_error')

    def test_close_completes_when_sender_healthy(self):
        """W3(a) control: close() still marks completed when sender is healthy."""
        session, rr, _ = _build_session()
        _start_with_fake_cyclic(session)
        session.on_tick(_make_per_message())
        # cyclic is alive (FakeCyclicBus default: alive=True, last_error=None)
        session.close()

        completed = [c for c in rr.calls if c[0] == 'mark' and c[1] == 'completed']
        self.assertEqual(len(completed), 1,
            'close() must mark completed exactly once when sender is healthy')

    # W7: event queuing ────────────────────────────────────────────────────
    def test_event_queued_not_written_in_callback(self):
        """W7: overlay callback queues event; on_tick writes it once to run_row."""
        doc = _LIBRARY['collision_avoidance']
        session, rr, _ = _build_session(doc=doc)
        _start_with_fake_cyclic(session)

        per_message = _make_per_message()
        session.on_tick(per_message)   # seeds player, arms overlay

        # Drive the overlay past the AEB event end (same timing as S7)
        overlay = session._cyclic._overlay_fn
        self.assertIsNotNone(overlay, 'overlay was not stored on FakeCyclicBus')
        t0 = session._start_clock
        overlay(t0 + 100.0)   # before lead-in
        overlay(t0 + 293.0)   # past event startS
        overlay(t0 + 300.0)   # past event endS → fires _on_event('end', ...)

        # Immediately after the overlay calls, run_row must have NO add_event
        # (W7: callback only queues; no run_row call on the sender thread)
        add_events_before = [
            c for c in rr.calls
            if c[0] == 'add_event' and not c[1].get('skipped')
        ]
        self.assertEqual(
            len(add_events_before), 0,
            'run_row.add_event must not be called on the sender thread '
            f'(got {add_events_before})',
        )

        # on_tick drains the queue — now the event should appear exactly once
        session.on_tick(per_message)

        add_events_after = [
            c for c in rr.calls
            if c[0] == 'add_event' and not c[1].get('skipped')
        ]
        self.assertEqual(
            len(add_events_after), 1,
            'on_tick must write the queued event exactly once '
            f'(got {add_events_after})',
        )

        session.close()


class TestScenarioSessionFixGroupFF(unittest.TestCase):
    """Tests for review Fix Group 2 (FF): Suggestions 1 and 4."""

    # MUST 1: close() stops sender BEFORE draining ---------------------------
    def test_close_writes_event_appended_during_drain(self):
        """FF S1: close() uses popleft-loop so events appended during drain are written.

        Simulates: sender appends a second event while drain is writing the first
        (injection into RecordingRunRow.add_event). With the fix (popleft loop),
        the loop continues and writes the injected event. With the mutant (old
        swap idiom: evs, self._pending_events = self._pending_events, []), the
        injected event lands in the new empty list and is never drained.
        """
        doc = _LIBRARY['collision_avoidance']
        session, rr, _ = _build_session(doc=doc)
        _start_with_fake_cyclic(session)
        session.on_tick(_make_per_message())

        fake_event_1 = {
            'name': 'hard_braking', 'trip': 0, 'index': 0,
            'startMs': 1000, 'endMs': 2000, 'entrySpeedMph': 25.0,
        }
        fake_event_2 = {
            'name': 'hard_braking', 'trip': 0, 'index': 1,
            'startMs': 2000, 'endMs': 3000, 'entrySpeedMph': 20.0,
        }
        session._pending_events.append(fake_event_1)

        orig_add_event = rr.add_event
        injected = []

        def injecting_add_event(ev):
            orig_add_event(ev)
            if not injected:
                injected.append(True)
                # Simulate sender appending a new event while drain is in progress
                session._pending_events.append(fake_event_2)

        rr.add_event = injecting_add_event

        session.close()

        written = [c for c in rr.calls if c[0] == 'add_event']
        self.assertEqual(
            len(written), 2,
            f'close() must drain all events including those appended during drain '
            f'(popleft loop); got {len(written)} — mutant (swap idiom) loses events '
            f'appended after the swap',
        )

    # MUST 4: start() passes interface to bus factory ------------------------
    def test_start_passes_interface_to_bus_factory(self):
        """FF S4: start() calls bus_factory(channel, interface)."""
        calls = []

        def _recording_factory(ch, iface):
            calls.append((ch, iface))
            return FakeBus()

        doc = _LIBRARY['collision_avoidance']
        session = ScenarioSession(
            doc=doc,
            plan=_make_plan(),
            seed=42,
            trip_index=0,
            channel='vcan9',
            interface='virtual',
            encoder=_ENCODER,
            binding=_BINDING,
            run_row=RecordingRunRow(),
            bus_factory=_recording_factory,
        )

        with patch('scenarios.session.CyclicCanBus', FakeCyclicBus):
            session.start()

        self.assertEqual(
            calls, [('vcan9', 'virtual')],
            f'bus_factory must be called with (channel, interface); got {calls}',
        )
        session.close()

    # FG S1 (new): stop() fires before drain → event queued by stop() is written
    def test_close_stop_before_drain_writes_stop_event(self):
        """FG S1 (new probe): close() calls stop() BEFORE draining _pending_events.

        A fake CyclicCanBus.stop() appends an event to session._pending_events,
        simulating a sender that fires its last event-callback during stop()/join().
        With the fix (stop then drain), drain sees the event and writes it once.
        Mutant: drain block moved above stop() → drain runs first (empty deque),
        then stop() appends → event is never written.
        """
        doc = _LIBRARY['collision_avoidance']
        session, rr, _ = _build_session(doc=doc)

        stop_event = {
            'name': 'hard_braking', 'trip': 0, 'index': 0,
            'startMs': 100, 'endMs': 200, 'entrySpeedMph': 10.0,
        }

        # Subclass that appends an event on stop(), simulating the sender
        # firing its last callback while stop() is waiting for the join.
        class AppendOnStop(FakeCyclicBus):
            def stop(self, timeout_s=2.0):
                session._pending_events.append(stop_event)

        with patch('scenarios.session.CyclicCanBus', AppendOnStop):
            session.start()

        session.close()

        written = [c for c in rr.calls if c[0] == 'add_event']
        self.assertEqual(
            len(written), 1,
            f'close() must drain events appended by stop(); got {len(written)} — '
            f'mutant (drain above stop) misses events queued during the join window',
        )


# ---------------------------------------------------------------------------
# M13: overrun_abort_pct (spec 2026-12-07-fwe-realistic-bus-switch D7.3)
# ---------------------------------------------------------------------------

class TestOverrunAbortPct(unittest.TestCase):
    """M13a: abort must NOT fire on scenario runs (None).
    M13b: abort fires above 5 %, NOT at or below."""

    def _make_session_with_overrun_pct(self, overrun_abort_pct, library_doc=None):
        doc = library_doc or _LIBRARY['collision_avoidance']
        session, rr, bus_obj = _build_session(doc=doc, overrun_abort_pct=overrun_abort_pct)
        with patch('scenarios.session.CyclicCanBus', FakeCyclicBus):
            session.start()
        return session, rr

    def _run_tick_with_overruns(self, session, frames_sent, overruns):
        """Simulate the cyclic bus having the given cumulative counters, then fire a tick."""
        # Advance the clock past 60 s to trigger the window check.
        session._last_log_clock = session._start_clock - 65.0
        session._overrun_window_clock = session._start_clock - 65.0
        session._overrun_window_frames = 0
        session._overrun_window_overruns = 0
        session._cyclic.frames_sent = frames_sent
        session._cyclic.overruns = overruns
        per_msg = _make_per_message()
        session.on_tick(per_msg)

    # M13b: abort fires above 5 %
    def test_abort_fires_above_five_pct(self):
        """overrun_abort_pct=5.0: abort when overruns > 5 % of sends (M13b)."""
        session, rr = self._make_session_with_overrun_pct(5.0)
        # 6 overruns in 100 sends = 6% > 5% → must abort.
        self._run_tick_with_overruns(session, frames_sent=100, overruns=6)
        self.assertFalse(session.active,
                         "Session must abort when overruns > 5 % of sends")
        self.assertTrue(session._aborted)
        aborted_calls = [c for c in rr.calls if c[0] == 'mark' and c[1] == 'aborted']
        self.assertTrue(aborted_calls,
                        f"run_row.mark('aborted', 'overruns') must be called; calls={rr.calls}")
        self.assertEqual(aborted_calls[0][2], 'overruns')

    # M13b: NOT at exactly 5 %
    def test_abort_does_not_fire_at_exactly_five_pct(self):
        """overrun_abort_pct=5.0: NO abort when overruns == 5 % (must be strictly >)."""
        session, rr = self._make_session_with_overrun_pct(5.0)
        # 5 overruns in 100 sends = exactly 5 % → must NOT abort.
        self._run_tick_with_overruns(session, frames_sent=100, overruns=5)
        self.assertTrue(session.active,
                        "Session must NOT abort when overruns == 5 % (strict >)")

    def test_abort_does_not_fire_below_threshold(self):
        """overrun_abort_pct=5.0: NO abort when overruns < 5 %."""
        session, rr = self._make_session_with_overrun_pct(5.0)
        self._run_tick_with_overruns(session, frames_sent=100, overruns=4)
        self.assertTrue(session.active)

    # M13a: abort must NOT fire when overrun_abort_pct is None (scenario runs)
    def test_m13a_abort_never_fires_when_pct_is_none(self):
        """overrun_abort_pct=None: even with 100 % overruns, abort never fires (M13a)."""
        session, rr = self._make_session_with_overrun_pct(None)
        self._run_tick_with_overruns(session, frames_sent=100, overruns=100)
        self.assertTrue(session.active,
                        "Session must NOT abort when overrun_abort_pct is None (M13a)")
        aborted_calls = [c for c in rr.calls if c[0] == 'mark' and c[1] == 'aborted']
        self.assertEqual(aborted_calls, [],
                         f"No abort must be marked for None pct; calls={rr.calls}")

    def test_fallback_active_after_abort(self):
        """After overrun abort, on_tick returns all frames as the D7 fallback."""
        session, rr = self._make_session_with_overrun_pct(5.0)
        self._run_tick_with_overruns(session, frames_sent=100, overruns=6)
        self.assertFalse(session.active)
        # Next tick: D7 fallback — returns ALL frames for direct send.
        per_msg = _make_per_message()
        direct = session.on_tick(per_msg)
        self.assertTrue(len(direct) > 0,
                        "D7 fallback must return frames for direct send after abort")


if __name__ == '__main__':
    unittest.main()
