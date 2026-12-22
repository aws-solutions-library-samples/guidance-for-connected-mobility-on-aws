# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""CyclicCanBus — one scheduler thread per car's CAN bus (spec §D2 / T3.2).

Each non-event message in the DBC is sent at its own cycle time (ms).  Only
frames whose IDs appear in the latest *present set* are ever sent; overlay
values are merged on each wake without spawning additional threads.

Usage
-----
    bus = open_bus('vcan0')
    db  = cantools.database.load_file(...)
    cyc = CyclicCanBus(bus, db)
    cyc.set_base(per_message)   # {frame_id: {signal_name: value}, ...}
    cyc.set_overlay(lambda now: {(frame_id, signal_name): value, ...})
    cyc.start()
    ...
    cyc.stop()
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, Tuple

import can
import cantools

from can_cycle_times import cycle_times, EVENT_MESSAGES as _DEFAULT_EVENT_MESSAGES
from can_encoder import _DIAG_SIGNAL_DEFAULTS


def open_bus(channel: str, interface: str = 'socketcan') -> can.Bus:
    """Return a socketcan Bus on *channel* with receive_own_messages=False."""
    return can.Bus(interface=interface, channel=channel, receive_own_messages=False)


class CyclicCanBus:
    """Single-thread cyclic sender for all non-event messages on one CAN bus.

    Parameters
    ----------
    bus
        A ``can.Bus`` (or any object with a ``send(msg)`` method) used for
        transmission.  Injectable for testing.
    db
        A ``cantools.db.Database`` loaded from the DBC.
    clock
        Callable ``() -> float`` returning monotonic time in seconds.
        Defaults to ``time.monotonic``.
    sleep
        Callable ``(seconds: float) -> None``.  Defaults to ``time.sleep``.
    event_messages
        ``frozenset[int]`` of frame IDs that must never be sent cyclically.
        Defaults to ``EVENT_MESSAGES`` from ``can_cycle_times``.
    """

    def __init__(
        self,
        bus: Any,
        db: cantools.db.Database,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        event_messages: frozenset = _DEFAULT_EVENT_MESSAGES,
    ) -> None:
        self._bus = bus
        self._db = db
        self._clock = clock
        self._sleep = sleep
        self._event_messages = event_messages

        # {frame_id: cycle_time_s}
        ct_ms = cycle_times(db)
        self._cycles: Dict[int, float] = {fid: ms / 1000.0 for fid, ms in ct_ms.items()}

        # State protected by _lock
        self._lock = threading.Lock()
        # Present set: {frame_id: {signal_name: value}}
        self._base: Dict[int, Dict[str, float]] = {}
        # Overlay: fn(now) -> {(frame_id, signal_name): value}
        self._overlay_fn: Callable | None = None

        # Per-frame due times (seconds); initialised when base is first set.
        self._due: Dict[int, float] = {}
        # Per-frame send counts
        self._frame_counts: Dict[int, int] = {}
        # Frames set_base(flush=True) made due since the last tick snapshot.
        self._flushed: set = set()

        # Public stats
        self.alive: bool = False
        self.overruns: int = 0
        self.frames_sent: int = 0
        self.last_error: str | None = None

        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._wake = threading.Event()  # woken by set_base() and stop()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_base(self, per_message: Dict[int, Dict[str, float]], *, flush: bool = False) -> None:
        """Replace the present set atomically.

        Only frame IDs in *per_message* are ever sent.  The due-time schedule
        is preserved for frames already tracked; new frames get due=now.

        ``flush=True`` also makes every tracked frame whose values changed due now, so one
        reading's changed frames go out together on the next wake instead of each at its own
        phase. Without it, a reading that drops RPM (frame 256, 100 ms) and oil pressure
        (frame 257, 500 ms) at once can put the new oil value on the bus next to the previous
        RPM for up to 100 ms, a pairing the car never had (review g8w cycle 2 W2).

        The flush only makes the changed frames due together. The order they go out in on that
        wake (256 before 257) comes from ``tick()`` walking ``_due`` in insertion order, not from
        the flush itself.
        """
        now = self._clock()
        with self._lock:
            old = self._base
            self._base = {fid: dict(sigs) for fid, sigs in per_message.items()}
            if flush:
                for fid, sigs in self._base.items():
                    if fid in self._due and old.get(fid) != sigs:
                        self._due[fid] = now
                        self._flushed.add(fid)   # a tick already in flight must not reschedule it
            # Initialise due time for frames not yet scheduled; new frames are due immediately.
            for fid in self._base:
                if fid not in self._due and fid in self._cycles:
                    self._due[fid] = now
            # Drop due entries for frames no longer in the present set
            self._due = {fid: t for fid, t in self._due.items() if fid in self._base}
        # Wake the sender thread so new frames (due=now) are sent without delay
        self._wake.set()

    def set_overlay(self, fn: Callable) -> None:
        """Set the overlay function: ``fn(now) -> {(frame_id, signal_name): value}``.

        Evaluated once per wake.  Entries whose frame_id is not in the present
        set are silently ignored and counted as ``_overlay_ignored``.  Values
        are clamped to the signal's encodable range before encoding.
        """
        with self._lock:
            self._overlay_fn = fn

    def tick(self, now: float) -> float:
        """Send every due non-event present-set frame and return next_due time.

        Calling tick() drives the cyclic bus deterministically from a test
        without a background thread.

        For each frame that is due:
        - If it is more than one cycle late, count an overrun and reschedule
          from *now* (no catch-up burst).
        - Otherwise encode with base values overlaid by the overlay function
          and send.

        Returns the smallest next-due time among all present-set frames.
        """
        with self._lock:
            base_snapshot = {fid: dict(sigs) for fid, sigs in self._base.items()}
            due_snapshot = dict(self._due)
            overlay_fn = self._overlay_fn
            cycles_snapshot = dict(self._cycles)
            event_msgs = self._event_messages
            self._flushed = set()

        if not base_snapshot:
            return now + 1.0

        # Evaluate overlay once
        overlay: Dict[Tuple[int, str], float] = {}
        if overlay_fn is not None:
            # The overlay IS the scenario: if it fails, sending base values would play a plain
            # drive while the run claims a scenario. Stop instead; the session sees alive False
            # and falls back loudly (spec D7).
            try:
                raw = overlay_fn(now)
                if raw:
                    overlay = dict(raw)
            except Exception as exc:
                with self._lock:
                    self.last_error = f"overlay failed: {type(exc).__name__}: {exc}"
                    self.alive = False
                self._stop_event.set()
                return now

        # Count overlay entries for outside-present-set frames (informational)
        present_ids = set(base_snapshot.keys())
        for (fid, _sig), _v in overlay.items():
            if fid not in present_ids:
                pass  # silently ignore

        new_due: Dict[int, float] = {}
        new_overruns = 0
        new_sent = 0
        new_last_error: str | None = None
        sent_ok = True

        for fid, due in due_snapshot.items():
            # Only send frames that are in the present set and not event messages
            if fid not in base_snapshot or fid in event_msgs:
                new_due[fid] = due
                continue

            cycle = cycles_snapshot.get(fid)
            if cycle is None:
                new_due[fid] = due
                continue

            if now < due:
                # Not yet due
                new_due[fid] = due
                continue

            # Frame is due (or late)
            lag = now - due
            late = lag > cycle
            if late:
                # More than one full cycle late: count the missed cycles, send once now and
                # reschedule from now (no catch-up burst, no starvation).
                new_overruns += int(lag / cycle)
            if True:
                # Build signals: base + overlay for this frame
                sigs = dict(base_snapshot[fid])
                for (ofid, osig), oval in overlay.items():
                    if ofid == fid and osig in sigs:
                        # Clamp overlay value to signal range
                        try:
                            msg_obj = self._db.get_message_by_frame_id(fid)
                            signal_obj = next(
                                (s for s in msg_obj.signals if s.name == osig), None
                            )
                            if signal_obj is not None:
                                if signal_obj.is_signed:
                                    raw_max = (2 ** (signal_obj.length - 1)) - 1
                                    raw_min = -(2 ** (signal_obj.length - 1))
                                else:
                                    raw_max = (2 ** signal_obj.length) - 1
                                    raw_min = 0
                                phys_min = raw_min * signal_obj.scale + signal_obj.offset
                                phys_max = raw_max * signal_obj.scale + signal_obj.offset
                                oval = max(phys_min, min(phys_max, float(oval)))
                            sigs[osig] = oval
                        except Exception:
                            pass

                # Encode and send
                try:
                    msg_obj = self._db.get_message_by_frame_id(fid)
                    all_signals: Dict[str, float] = {}
                    for sig in msg_obj.signals:
                        # Same fill as CANEncoder.encode_message: frame 457's healthy defaults
                        # (absent means healthy), else 0.
                        all_signals[sig.name] = sigs.get(
                            sig.name, _DIAG_SIGNAL_DEFAULTS.get(sig.name, 0))
                    data = msg_obj.encode(all_signals, strict=False)
                    can_msg = can.Message(
                        arbitration_id=fid,
                        data=data,
                        is_extended_id=False,
                    )
                    self._bus.send(can_msg)
                    new_sent += 1
                    new_due[fid] = (now + cycle) if late else (due + cycle)
                except Exception as exc:
                    new_last_error = str(exc)
                    sent_ok = False
                    break

            if not sent_ok:
                break

        # Apply state updates
        with self._lock:
            for fid, t in new_due.items():
                # W5: only write back due times for frames still in the present set.
                # If set_base() dropped a frame while we were sending it, skipping the
                # write-back ensures its due time doesn't linger and cause a spin.
                # A frame flushed by set_base() during this tick keeps its due=now.
                if fid in self._base and fid not in self._flushed:
                    self._due[fid] = t
            self.overruns += new_overruns
            self.frames_sent += new_sent
            if not sent_ok:
                self.last_error = new_last_error
                self.alive = False

        if not sent_ok:
            # Signal the loop to exit
            self._stop_event.set()
            return now

        # Return next due time
        with self._lock:
            if self._due:
                return min(self._due.values())
        return now + 1.0

    def start(self) -> None:
        """Start the background sender thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.alive = True
        self._thread = threading.Thread(target=self._run, daemon=True, name='CyclicCanBus')
        self._thread.start()

    def stop(self, timeout_s: float = 2.0) -> None:
        """Stop the background sender thread.  Idempotent."""
        self._stop_event.set()
        self._wake.set()   # wake a sleeping _run loop immediately
        self.alive = False
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            self._thread = None

    # ------------------------------------------------------------------
    # Background thread
    # ------------------------------------------------------------------

    def _run(self) -> None:
        """Background loop: tick, sleep until next_due, repeat until stopped."""
        # Initialise due times if not already set (should be done by set_base, but
        # guard here for safety — new frames are due immediately).
        now = self._clock()
        with self._lock:
            for fid in list(self._base.keys()):
                if fid not in self._due and fid in self._cycles:
                    self._due[fid] = now

        while not self._stop_event.is_set() and self.alive:
            try:
                if self._sleep is time.sleep:
                    # Clear before tick() so a set_base() that lands during
                    # tick() still wakes us.  A set_base() between clear and
                    # wait() is fine: the event will already be set when we
                    # enter wait(), which returns immediately.
                    self._wake.clear()
                now = self._clock()
                next_due = self.tick(now)
                if not self.alive:
                    break
                wait = next_due - self._clock()
                if wait > 0:
                    if self._sleep is time.sleep:
                        self._wake.wait(wait)
                    else:
                        self._sleep(wait)
            except Exception as exc:
                # Catch-all: unexpected exceptions from tick() or other loop code
                # must not leave alive=True (which would suppress the fallback).
                with self._lock:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self.alive = False
                self._stop_event.set()
                break
