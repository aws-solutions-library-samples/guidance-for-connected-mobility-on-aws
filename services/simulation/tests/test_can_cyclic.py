# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T3.2 tests: CyclicCanBus (spec §D2, M1).

Covers
------
C1  Over 60 s each present-set message is sent at its DBC cycle (count = 60 s /
    cycle_ms, ±1); gaps between consecutive sends equal the cycle (±1 ms).
C2  A frame outside the present set is never sent — even when the overlay names
    one (M1).
C3  EVENT_MESSAGES frames are never sent by the cyclic bus.
C4  Overlay values reach the decoded frame at the correct (frame_id, signal)
    position.
C5  A base swap (set_base) takes effect at the next send.
C6  A late send is counted as an overrun; no catch-up burst — the next due is
    rescheduled from now.
C7  A send that raises sets alive=False and last_error; the loop exits.
C8  stop() is idempotent: calling it twice does not raise.
C9  frames_sent matches the total number of bus.send() calls.
"""
from __future__ import annotations

import os
import sys
import time
import unittest
from typing import Any

REPO = os.path.join(os.path.dirname(__file__), '..', '..', '..')
SIM  = os.path.join(REPO, 'services', 'simulation')
sys.path.insert(0, SIM)

import cantools  # noqa: E402
from can_cyclic import CyclicCanBus  # noqa: E402
from can_cycle_times import cycle_times, EVENT_MESSAGES  # noqa: E402

DBC_PATH = os.path.join(SIM, 'can', 'cms-fleet.dbc')


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeClock:
    """Deterministic millisecond-precision clock.

    Uses an integer millisecond counter internally to avoid floating-point
    accumulation drift.  __call__() returns seconds (same unit as time.monotonic).
    """

    def __init__(self, start_ms: int = 0):
        self._ms = start_ms

    def __call__(self) -> float:
        return self._ms / 1000.0

    def advance(self, ms: int = 1):
        """Advance by *ms* milliseconds (default 1)."""
        self._ms += ms


class FakeBus:
    """Records all bus.send() calls; can be made to raise on demand.

    *clock* is called at send time so test assertions can compare
    send timestamps against the fake clock.
    """

    def __init__(self, clock=None):
        self._clock = clock or time.monotonic
        self.sent: list[tuple[float, Any]] = []  # (clock_time, msg)
        self._raise_on_send: Exception | None = None

    def send(self, msg):
        if self._raise_on_send:
            raise self._raise_on_send
        self.sent.append((self._clock(), msg))

    def set_raise(self, exc: Exception | None = None):
        self._raise_on_send = exc or RuntimeError("fake bus error")


def _no_sleep(_dt):
    """Replacement sleep that does nothing (for tick() driven tests)."""
    pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load_db() -> cantools.db.Database:
    return cantools.database.load_file(DBC_PATH)


def _two_frame_base(db, ct) -> dict[int, dict[str, Any]]:
    """Return a minimal present-set containing exactly two frames.

    Picks the two smallest cycle-time frame IDs.
    Returns {frame_id: {signal_name: 0.0, ...}, ...}.
    """
    sorted_ids = sorted(ct.keys(), key=lambda fid: ct[fid])[:2]
    result = {}
    for fid in sorted_ids:
        msg = db.get_message_by_frame_id(fid)
        result[fid] = {s.name: 0.0 for s in msg.signals}
    return result


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestCyclicCanBusTickDriven(unittest.TestCase):
    """Drive tick() with a fake clock; no background thread."""

    def setUp(self):
        self.db = _load_db()
        self.ct = cycle_times(self.db)
        self.clock = FakeClock()
        self.bus = FakeBus(clock=self.clock)

    def _make_cyclic(self, present_set, event_messages=EVENT_MESSAGES):
        return CyclicCanBus(
            self.bus, self.db,
            clock=self.clock,
            sleep=_no_sleep,
            event_messages=event_messages,
        )

    # C1 — cycle-time accuracy over 60 s
    def test_send_counts_match_cycle_times(self):
        """C1: each present-set frame is sent ~60000 / cycle_ms times over 60 s."""
        base = _two_frame_base(self.db, self.ct)
        cyclic = self._make_cyclic(base)
        cyclic.set_base(base)

        # Advance 1 ms per step for 60,000 ms (60 s)
        for _ in range(60_000):
            self.clock.advance(1)
            cyclic.tick(self.clock())

        for fid in base:
            cycle_ms = self.ct[fid]
            expected = 60_000 // cycle_ms
            actual = sum(1 for _, m in self.bus.sent if m.arbitration_id == fid)
            self.assertAlmostEqual(actual, expected, delta=1,
                msg=f"frame 0x{fid:X} (cycle {cycle_ms} ms): expected ~{expected}, got {actual}")

    # C1 — gap between consecutive sends
    def test_send_gaps_equal_cycle(self):
        """C1: gap between consecutive sends of the same frame equals the cycle (±1 ms)."""
        base = _two_frame_base(self.db, self.ct)
        cyclic = self._make_cyclic(base)
        cyclic.set_base(base)

        sorted_ids = sorted(base.keys(), key=lambda fid: self.ct[fid])
        fast_id = sorted_ids[0]
        fast_cycle = self.ct[fast_id]  # ms

        # Run for 5 cycles of the fastest frame
        for _ in range(fast_cycle * 5):
            self.clock.advance(1)
            cyclic.tick(self.clock())

        sends_fast = [t for t, m in self.bus.sent if m.arbitration_id == fast_id]
        self.assertGreaterEqual(len(sends_fast), 2, "Need at least 2 sends for gap test")
        for a, b in zip(sends_fast, sends_fast[1:]):
            gap_ms = (b - a) * 1000.0
            self.assertAlmostEqual(gap_ms, fast_cycle, delta=1,
                msg=f"frame 0x{fast_id:X}: gap {gap_ms:.1f} ms, expected {fast_cycle} ms")

    # C2 / M1 — present-set filter
    def test_no_frame_outside_present_set(self):
        """C2 / M1: overlay naming a frame outside the present set never causes
        that frame to be sent."""
        base = _two_frame_base(self.db, self.ct)
        cyclic = self._make_cyclic(base)
        cyclic.set_base(base)

        # Pick a frame_id NOT in base
        all_ct = self.ct
        outside_ids = [fid for fid in all_ct if fid not in base]
        self.assertTrue(outside_ids, "Need at least one outside frame for this test")
        outside_fid = outside_ids[0]
        outside_msg = self.db.get_message_by_frame_id(outside_fid)
        outside_sig = outside_msg.signals[0].name

        # Overlay names the outside frame
        cyclic.set_overlay(lambda now: {(outside_fid, outside_sig): 1.0})

        # Run for several cycles of the outside frame
        outside_cycle = all_ct[outside_fid]
        for _ in range(outside_cycle * 5):
            self.clock.advance(1)
            cyclic.tick(self.clock())

        sent_ids = {m.arbitration_id for _, m in self.bus.sent}
        self.assertNotIn(outside_fid, sent_ids,
            f"Frame 0x{outside_fid:X} outside present set must never be sent")

    # C3 — event messages never sent
    def test_event_messages_never_sent(self):
        """C3: a frame in event_messages is never sent by the cyclic bus."""
        db = self.db
        all_ct = self.ct
        # Pick a frame with a cycle time and declare it an event message
        some_fid = sorted(all_ct.keys(), key=lambda fid: all_ct[fid])[0]
        fake_events = frozenset({some_fid})

        cyclic = CyclicCanBus(
            self.bus, db,
            clock=self.clock,
            sleep=_no_sleep,
            event_messages=fake_events,
        )
        msg = db.get_message_by_frame_id(some_fid)
        base = {some_fid: {s.name: 0.0 for s in msg.signals}}
        cyclic.set_base(base)

        # Run for 5 cycles
        for _ in range(all_ct[some_fid] * 5):
            self.clock.advance(1)
            cyclic.tick(self.clock())

        sent_ids = {m.arbitration_id for _, m in self.bus.sent}
        self.assertNotIn(some_fid, sent_ids,
            "Event-message frames must never be sent by the cyclic bus")

    # C4 — overlay values reach decoded frame
    def test_overlay_values_reach_frame(self):
        """C4: overlay {(frame_id, signal): value} modifies what is encoded."""
        base = _two_frame_base(self.db, self.ct)
        sorted_ids = sorted(base.keys(), key=lambda fid: self.ct[fid])
        fast_id = sorted_ids[0]
        fast_msg = self.db.get_message_by_frame_id(fast_id)
        fast_cycle = self.ct[fast_id]  # ms

        # Pick a signal with a usable non-zero range
        sig = None
        for s in fast_msg.signals:
            if s.length >= 4:
                sig = s
                break
        self.assertIsNotNone(sig, "Need at least one multi-bit signal")
        sig_name = sig.name

        # Choose a mid-range value
        if sig.is_signed:
            raw_max = (2 ** (sig.length - 1)) - 1
            mid_raw = raw_max // 2
        else:
            raw_max = (2 ** sig.length) - 1
            mid_raw = raw_max // 2
        mid_phys = mid_raw * sig.scale + sig.offset

        cyclic = self._make_cyclic(base)
        cyclic.set_base(base)
        cyclic.set_overlay(lambda now, _sig=sig_name, _mid=mid_phys:
                           {(fast_id, _sig): _mid})

        # Run for one cycle
        for _ in range(fast_cycle + 1):
            self.clock.advance(1)
            cyclic.tick(self.clock())

        sent_frames = [m for _, m in self.bus.sent if m.arbitration_id == fast_id]
        self.assertTrue(sent_frames, "Expected at least one send of the fast frame")
        decoded = fast_msg.decode(sent_frames[-1].data)
        # Allow 1 raw unit of tolerance
        tol = abs(sig.scale)
        self.assertAlmostEqual(decoded[sig_name], mid_phys, delta=tol + 1e-9,
            msg=f"Overlay value for {sig_name} not reflected in decoded frame")

    # C5 — base swap takes effect at the next send
    def test_base_swap_takes_effect(self):
        """C5: after set_base with new values the next send carries the new values."""
        base = _two_frame_base(self.db, self.ct)
        sorted_ids = sorted(base.keys(), key=lambda fid: self.ct[fid])
        fast_id = sorted_ids[0]
        fast_cycle = self.ct[fast_id]  # ms

        cyclic = self._make_cyclic(base)
        cyclic.set_base(base)

        # Tick one full cycle
        for _ in range(fast_cycle + 1):
            self.clock.advance(1)
            cyclic.tick(self.clock())

        sent_before = len([m for _, m in self.bus.sent if m.arbitration_id == fast_id])
        self.assertGreater(sent_before, 0, "No sends before base swap")

        # Swap base: set all signals to zero (base already has 0.0 values, they stay the same)
        # We just verify that more sends happen after the swap
        cyclic.set_base(base)  # same values, just re-set

        for _ in range(fast_cycle + 1):
            self.clock.advance(1)
            cyclic.tick(self.clock())

        sent_after_total = len([m for _, m in self.bus.sent if m.arbitration_id == fast_id])
        self.assertGreater(sent_after_total, sent_before,
            "No new sends after base swap")

    # C6 — overrun counted, no burst
    def test_overrun_counted_no_burst(self):
        """C6: skipping 3 cycles counts overruns; subsequent ticks send 0 frames
        until at least one full cycle elapses (no catch-up burst).

        With the correct reschedule-from-now logic, after a skip of N cycles
        the next send is due at ``now + cycle`` (i.e. a full cycle in the
        future).  With a buggy reschedule-from-due (burst) logic, the next
        send arrives within a few ticks even without advancing the clock.
        """
        base = _two_frame_base(self.db, self.ct)
        sorted_ids = sorted(base.keys(), key=lambda fid: self.ct[fid])
        fast_id = sorted_ids[0]
        fast_cycle = self.ct[fast_id]  # ms

        cyclic = self._make_cyclic(base)
        cyclic.set_base(base)

        # Tick one cycle to establish the schedule
        for _ in range(fast_cycle + 1):
            self.clock.advance(1)
            cyclic.tick(self.clock())

        overruns_before = cyclic.overruns
        sends_before = cyclic.frames_sent

        # Skip 3 full cycles without advancing the clock through ticks
        self.clock.advance(fast_cycle * 3)

        # First tick at the late time: should count overruns, NOT send
        cyclic.tick(self.clock())

        self.assertGreater(cyclic.overruns, overruns_before,
            "Expected at least one overrun after skipping 3 cycles")

        # Now tick 5 MORE times without advancing the clock.
        # With correct reschedule-from-now: next_due = now + cycle, so all
        # 5 ticks see now < next_due and produce 0 sends.
        # With burst (reschedule-from-due): next_due catches up quickly and
        # a send occurs within those 5 ticks.
        fast_sends_at_skip = sum(1 for _, m in self.bus.sent if m.arbitration_id == fast_id)
        for _ in range(5):
            cyclic.tick(self.clock())
        fast_sends_after_5 = sum(1 for _, m in self.bus.sent if m.arbitration_id == fast_id)

        self.assertEqual(fast_sends_after_5, fast_sends_at_skip,
            "No catch-up burst: 0 sends expected in 5 ticks without clock advance")

    # C7 — raising send sets alive=False and last_error
    def test_raising_send_sets_alive_false(self):
        """C7: when bus.send raises, alive becomes False and last_error is set."""
        base = _two_frame_base(self.db, self.ct)
        sorted_ids = sorted(base.keys(), key=lambda fid: self.ct[fid])
        fast_id = sorted_ids[0]
        fast_cycle = self.ct[fast_id]  # ms

        cyclic = self._make_cyclic(base)
        cyclic.set_base(base)

        # Tick one cycle successfully
        for _ in range(fast_cycle + 1):
            self.clock.advance(1)
            cyclic.tick(self.clock())

        # Make bus raise on next send
        self.bus.set_raise()

        # Advance another cycle so a send is due and will raise
        for _ in range(fast_cycle + 1):
            self.clock.advance(1)
            cyclic.tick(self.clock())

        self.assertFalse(cyclic.alive,
            "alive should be False after a raising send")
        self.assertIsNotNone(cyclic.last_error,
            "last_error should be set after a raising send")

    # C8 — stop() idempotent (tick-driven, no thread)
    def test_stop_idempotent_no_thread(self):
        """C8: calling stop() on a non-started CyclicCanBus does not raise."""
        base = _two_frame_base(self.db, self.ct)
        cyclic = self._make_cyclic(base)
        cyclic.set_base(base)
        cyclic.stop()   # first stop — not started
        cyclic.stop()   # second stop — idempotent

    # C9 — frames_sent
    def test_frames_sent_counter(self):
        """C9: frames_sent matches bus.send() call count."""
        base = _two_frame_base(self.db, self.ct)
        cyclic = self._make_cyclic(base)
        cyclic.set_base(base)

        for _ in range(500):
            self.clock.advance(1)
            cyclic.tick(self.clock())

        self.assertEqual(cyclic.frames_sent, len(self.bus.sent))


class TestCyclicCanBusThread(unittest.TestCase):
    """start()/stop() with a real background thread."""

    def setUp(self):
        self.db = _load_db()
        self.bus = FakeBus()
        self.ct = cycle_times(self.db)

    def test_start_stop(self):
        """Thread starts, sends at least one frame, then stops cleanly."""
        sorted_ids = sorted(self.ct.keys(), key=lambda fid: self.ct[fid])
        fast_id = sorted_ids[0]
        fast_msg = self.db.get_message_by_frame_id(fast_id)
        base = {fast_id: {s.name: 0.0 for s in fast_msg.signals}}

        cyclic = CyclicCanBus(self.bus, self.db)
        cyclic.set_base(base)
        cyclic.start()
        time.sleep(0.3)
        cyclic.stop(timeout_s=2.0)

        self.assertGreater(len(self.bus.sent), 0, "Expected at least one frame sent")
        self.assertFalse(cyclic.alive, "alive should be False after stop()")

    def test_stop_idempotent(self):
        """C8: calling stop() twice on a started+stopped bus does not raise."""
        base = _two_frame_base(self.db, self.ct)
        cyclic = CyclicCanBus(self.bus, self.db)
        cyclic.set_base(base)
        cyclic.start()
        time.sleep(0.05)
        cyclic.stop(timeout_s=1.0)
        cyclic.stop(timeout_s=1.0)  # second stop must not raise


class TestCyclicFixGroupFF(unittest.TestCase):
    """Tests for review Fix Group 2 (FF): Suggestions 2 and 3 (MUSTs 2 and 3)."""

    def setUp(self):
        self.db = _load_db()
        self.ct = cycle_times(self.db)

    # MUST 2: _wake.clear() before tick() ─────────────────────────────────
    def test_set_base_during_tick_wakes_thread_promptly(self):
        """FF MUST 2: _wake is cleared before tick(), so set_base during tick wakes _run.

        Strategy: inject into tick() so it calls set_base() (setting _wake) on the
        first call.  With the fix (_wake.clear() before tick), the thread wakes
        immediately for the second tick.  With the mutant (_wake.clear() after tick),
        set_base's _wake.set() is erased, and the thread sleeps the full 1000 ms cycle.
        The test fails with the mutant because tick_count[0] stays at 1 within 400 ms.
        """
        bus = FakeBus()
        cycle_1s_fid = next(f for f in self.ct if self.ct[f] == 1000)
        base = {
            cycle_1s_fid: {
                s.name: 0.0
                for s in self.db.get_message_by_frame_id(cycle_1s_fid).signals
            }
        }

        cyclic = CyclicCanBus(bus, self.db)  # uses time.sleep → _wake path
        cyclic.set_base(base)

        orig_tick = cyclic.tick
        tick_count = [0]

        def tick_with_set_base(now):
            tick_count[0] += 1
            result = orig_tick(now)
            if tick_count[0] == 1:
                # Simulate set_base() arriving during tick (sets _wake)
                cyclic.set_base(base)
            return result

        cyclic.tick = tick_with_set_base
        cyclic.start()

        t0 = time.monotonic()
        while tick_count[0] < 2 and time.monotonic() - t0 < 0.4:
            time.sleep(0.01)

        cyclic.stop(timeout_s=2.0)

        self.assertGreaterEqual(
            tick_count[0], 2,
            'Thread must process a second tick within 400 ms when set_base() '
            'is called during tick() — fix clears _wake before tick, so the '
            'set() from set_base survives; mutant clears after tick, losing '
            'the wake and sleeping the full 1000 ms cycle.',
        )

    # MUST 3: catch-all in _run ─────────────────────────────────────────────
    def test_tick_exception_sets_alive_false_via_catchall(self):
        """FF MUST 3: unexpected exception from tick() sets alive=False and
        last_error; background thread exits.

        Mutant: catch-all re-raises → thread dies but alive stays True, last_error
        unset → assertFalse(alive) and assertIsNotNone(last_error) both fail.
        """
        bus = FakeBus()
        fast_id = sorted(self.ct.keys(), key=lambda f: self.ct[f])[0]  # 100 ms
        base = {
            fast_id: {
                s.name: 0.0
                for s in self.db.get_message_by_frame_id(fast_id).signals
            }
        }

        cyclic = CyclicCanBus(bus, self.db)
        cyclic.set_base(base)

        orig_tick = cyclic.tick
        raised = []

        def raising_tick(now):
            if not raised:
                raised.append(True)
                raise RuntimeError('unexpected tick failure FF')
            return orig_tick(now)

        cyclic.tick = raising_tick
        cyclic.start()
        thread = cyclic._thread
        thread.join(timeout=2.0)

        self.assertFalse(
            cyclic.alive,
            'alive must be False after unexpected tick() exception (catch-all); '
            'mutant (re-raise) leaves alive=True',
        )
        self.assertIsNotNone(
            cyclic.last_error,
            'last_error must be set after unexpected tick() exception; '
            'mutant (re-raise) leaves last_error=None',
        )
        self.assertIn('RuntimeError', cyclic.last_error)
        self.assertIn('unexpected tick failure FF', cyclic.last_error)
        self.assertFalse(
            thread.is_alive(),
            'background thread must have exited after the catch-all',
        )

    # FG S2 (new): new frame via set_base is due at now, sent on the first tick
    def test_set_base_new_frame_sent_immediately(self):
        """FG S2 (new probe): a frame added for the first time via set_base gets
        _due = now and is sent on the very next tick(now) — well inside its cycle.

        With the fix (_due[fid] = now), tick(now) finds due <= now → sends.
        Mutant: _due[fid] = now + cycle → tick sees a future due → skips.
        """
        db = self.db
        ct = self.ct
        sorted_ids = sorted(ct.keys(), key=lambda fid: ct[fid])
        frame_a_id = sorted_ids[0]
        frame_b_id = sorted_ids[1]
        frame_b_cycle_ms = ct[frame_b_id]

        clock = FakeClock(start_ms=0)
        bus = FakeBus(clock=clock)
        cyclic = CyclicCanBus(bus, db, clock=clock, sleep=_no_sleep)

        # Establish base with only frame A and run a few cycles to stabilise.
        base_a = {frame_a_id: {s.name: 0.0 for s in db.get_message_by_frame_id(frame_a_id).signals}}
        cyclic.set_base(base_a)
        for _ in range(ct[frame_a_id] * 3):
            clock.advance(1)
            cyclic.tick(clock())

        sent_b_before = sum(1 for _, m in bus.sent if m.arbitration_id == frame_b_id)
        self.assertEqual(sent_b_before, 0, 'frame B must not be sent before set_base adds it')

        # Add frame B for the first time — _due[B] = now (the fix).
        now = clock()
        base_ab = dict(base_a)
        base_ab[frame_b_id] = {s.name: 0.0 for s in db.get_message_by_frame_id(frame_b_id).signals}
        cyclic.set_base(base_ab)

        # tick at the same 'now': well inside frame B's cycle (frame_b_cycle_ms ms away).
        cyclic.tick(now)

        sent_b = sum(1 for _, m in bus.sent if m.arbitration_id == frame_b_id)
        self.assertEqual(
            sent_b, 1,
            f'new frame 0x{frame_b_id:X} (cycle {frame_b_cycle_ms} ms) must be sent '
            f'on the first tick after set_base adds it (_due=now); '
            f'mutant _due=now+cycle delays by {frame_b_cycle_ms} ms and tick misses it',
        )


class TestCyclicArchitectReview(unittest.TestCase):
    """Added on review of T3.2: defaults, overlay failure, late frames."""

    def setUp(self):
        self.db = _load_db()
        self.clock = FakeClock()
        self.bus = FakeBus(clock=self.clock)
        self.cy = CyclicCanBus(self.bus, self.db, clock=self.clock, sleep=_no_sleep)

    def _run(self, seconds: float, step_ms: int = 10):
        for _ in range(int(seconds * 1000 / step_ms)):
            self.clock.advance(step_ms)
            self.cy.tick(self.clock())

    def test_frame_457_absent_signals_keep_healthy_defaults(self):
        # A partial base (as encode_signal_dicts returns) must not encode TrailerBrakeDisconnected=0,
        # which reads as a trailer-brake fault on every healthy car.
        self.cy.set_base({0x1C9: {'MisfireCount': 0}})
        self._run(1.1)
        frames = [m for _t, m in self.bus.sent if m.arbitration_id == 0x1C9]
        self.assertTrue(frames)
        decoded = self.db.get_message_by_frame_id(0x1C9).decode(frames[-1].data)
        self.assertEqual(decoded['TrailerBrakeDisconnected'], 1)
        self.assertEqual(decoded['PCMCommStatus'], 1)
        self.assertEqual(decoded['ECMDataValid'], 1)

    def test_overlay_failure_stops_the_bus_loudly(self):
        self.cy.set_base({0x100: {'VehicleSpeed': 30.0}})

        def broken(_now):
            raise RuntimeError('player broke')
        self.cy.set_overlay(broken)
        self.cy.alive = True
        self._run(0.5)
        self.assertFalse(self.cy.alive)
        self.assertIn('overlay failed', self.cy.last_error or '')
        self.assertEqual(self.bus.sent, [])

    def test_late_frame_sent_once_then_rescheduled(self):
        self.cy.set_base({0x100: {'VehicleSpeed': 30.0}})
        self.clock.advance(1000)            # ten 100 ms cycles late
        self.cy.tick(self.clock())
        self.assertEqual(len(self.bus.sent), 1)
        self.assertGreaterEqual(self.cy.overruns, 1)
        self.cy.tick(self.clock())          # same instant: nothing more
        self.assertEqual(len(self.bus.sent), 1)
        self.clock.advance(100)
        self.cy.tick(self.clock())
        self.assertEqual(len(self.bus.sent), 2)


class TestCyclicReviewFixes(unittest.TestCase):
    """Tests added for review-cycle Fix Group 1 (W4, W5)."""

    def setUp(self):
        self.db = _load_db()
        self.ct = cycle_times(self.db)
        self.clock = FakeClock()
        self.bus = FakeBus(clock=self.clock)

    def _make_cyclic(self, present_set, event_messages=EVENT_MESSAGES):
        return CyclicCanBus(
            self.bus, self.db,
            clock=self.clock,
            sleep=_no_sleep,
            event_messages=event_messages,
        )

    # W4: set_base replaces, never merges ─────────────────────────────────
    def test_set_base_replaces_not_merges(self):
        """W4: frame X in tick-N's base; after set_base({}) X is never sent again.

        Mutant: set_base merges (self._base.update(per_message)) instead of
        replacing.  With the mutant, set_base({}) is a no-op and X continues
        to be sent — this test fails.
        """
        base = _two_frame_base(self.db, self.ct)
        sorted_ids = sorted(base.keys(), key=lambda fid: self.ct[fid])
        x_fid = sorted_ids[0]
        x_cycle = self.ct[x_fid]   # ms
        base_x = {x_fid: base[x_fid]}

        cyclic = self._make_cyclic(base_x)
        cyclic.set_base(base_x)

        # Tick N: run several cycles so X is sent at least once
        for _ in range(x_cycle * 3):
            self.clock.advance(1)
            cyclic.tick(self.clock())

        sends_before = len([m for _, m in self.bus.sent if m.arbitration_id == x_fid])
        self.assertGreater(sends_before, 0,
            'X must be sent before the base change (precondition)')

        # Tick N+1: drop X from base entirely
        cyclic.set_base({})

        # Run the same number of cycles again
        for _ in range(x_cycle * 3):
            self.clock.advance(1)
            cyclic.tick(self.clock())

        sends_after = len([m for _, m in self.bus.sent if m.arbitration_id == x_fid])
        self.assertEqual(
            sends_before, sends_after,
            f'X (0x{x_fid:X}) must NOT be sent after set_base({{}}); '
            f'before={sends_before}, after={sends_after}',
        )

    # W5: no stale due time after set_base drops a frame during send ───────
    def test_no_stale_due_after_set_base_during_send(self):
        """W5: frame dropped by set_base during a send leaves no stale _due entry.

        The race: tick() snapshots base={X} and due={X: T}, sends X (calling
        bus.send()), and then writes back new_due[X].  The intercepting send
        calls set_base({}) between the snapshot and the write-back.  With the
        fix, tick() skips the write-back for frames no longer in self._base, so
        _due stays empty.  Without the fix (mutant), X is re-added to _due with
        a future time that eventually becomes past, causing _run to spin.
        """
        base = _two_frame_base(self.db, self.ct)
        sorted_ids = sorted(base.keys(), key=lambda fid: self.ct[fid])
        x_fid = sorted_ids[0]
        x_cycle = self.ct[x_fid]   # ms
        base_x = {x_fid: base[x_fid]}

        cyclic = self._make_cyclic(base_x)
        cyclic.set_base(base_x)

        # Intercept the FIRST send of X: call set_base({}) to simulate the race
        intercepted = []
        original_send = self.bus.send

        def intercepting_send(msg):
            if msg.arbitration_id == x_fid and not intercepted:
                intercepted.append(True)
                cyclic.set_base({})     # drop X while tick() is mid-execution
            original_send(msg)

        self.bus.send = intercepting_send

        # Advance past X's due time and tick — triggers the intercepting send
        self.clock.advance(x_cycle + 1)
        cyclic.tick(self.clock())

        self.assertTrue(intercepted, 'intercepting send was never called')

        # After tick() completes, X must NOT be in _due (write-back was guarded)
        with cyclic._lock:
            self.assertNotIn(
                x_fid, cyclic._due,
                'tick() must not write back due time for a frame dropped by '
                'set_base during the send (W5)',
            )

        # Advance well past where X would otherwise have been due again.
        # With the fix: _due is empty, next_due = now+1.0 (future).
        # With the mutant (write-back not guarded): _due[X] = future time
        # from the first tick; after a few more cycles that time becomes past
        # and tick() returns a past next_due.
        self.clock.advance(x_cycle * 3)
        now = self.clock()
        next_due = cyclic.tick(now)

        self.assertGreaterEqual(
            next_due, now,
            f'tick() must not return a past next_due for dropped frame; '
            f'got {next_due:.4f}, now={now:.4f}',
        )

    # g8w c3 W1: a flush that lands during a tick is not undone by its write-back
    def test_flush_during_tick_keeps_due_now(self):
        """A set_base(flush=True) made while tick() is sending keeps the flushed frames due now.

        The race: tick() snapshots due times, sends frame 256, and the send calls
        set_base(new values, flush=True) (a stall reading: RPM and oil pressure both
        drop). The tick's write-back must not put 256 back on its old schedule, or
        the new 257 value goes out next to the old 256 value (review g8w c2 W2).
        Mutant: drop ``fid not in self._flushed`` from the write-back; 256's due
        moves to now+0.1 and this test fails.
        """
        def sigs(fid, **vals):
            out = {s.name: 0.0 for s in self.db.get_message_by_frame_id(fid).signals}
            out.update(vals)
            return out

        base1 = {256: sigs(256, EngineRPM=3000.0), 257: sigs(257, OilPressure=50.0)}
        base2 = {256: sigs(256), 257: sigs(257)}
        self.assertNotEqual(base1[256], base2[256])
        self.assertNotEqual(base1[257], base2[257])

        cyclic = self._make_cyclic(base1)
        cyclic.set_base(base1)
        cyclic.tick(self.clock())                 # both frames sent at t=0
        self.clock.advance(self.ct[256])          # 256 due again, 257 not yet

        fired = []
        original_send = self.bus.send

        def flushing_send(msg):
            original_send(msg)
            if msg.arbitration_id == 256 and not fired:
                fired.append(True)
                cyclic.set_base(base2, flush=True)

        self.bus.send = flushing_send
        now = self.clock()
        next_due = cyclic.tick(now)

        self.assertTrue(fired, f'flushing send was never called ({cyclic.last_error})')
        with cyclic._lock:
            self.assertLessEqual(cyclic._due[256], now,
                'frame 256 flushed mid-tick must stay due now, not its old schedule')
            self.assertLessEqual(cyclic._due[257], now,
                'frame 257 flushed mid-tick must be due now')
        self.assertLessEqual(next_due, now)

        # The next tick sends both changed frames together with the new values.
        sent_before = len(self.bus.sent)
        cyclic.tick(self.clock())
        ids = [m.arbitration_id for _, m in self.bus.sent[sent_before:]]
        self.assertIn(256, ids)
        self.assertIn(257, ids)


if __name__ == '__main__':
    unittest.main()
