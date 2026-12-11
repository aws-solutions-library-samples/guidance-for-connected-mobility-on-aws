# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""ScenarioSession — orchestrates one scenario trip (spec §D5, D7, D8 / T5.1).

Responsibilities
----------------
* Opens a CyclicCanBus on the car's channel at the first tick.
* Sets the cyclic base to the tick's non-event frames every tick (D7).
* Returns only EVENT_MESSAGES frames to the caller for direct send while
  active; returns all frames as the D7 fallback when the cyclic bus dies.
* Advances the ScenarioPlayer via the cyclic overlay, mapping VSS values to
  DBC (frame_id, signal) pairs through CanBinding.
* Freezes STEADY_FIRST_TICK signals to their first-tick values (spec D5).
* Writes run-row status and event records; every run_row call is wrapped so
  a raising run_row never breaks the drive.

Usage
-----
    session = ScenarioSession(doc=doc, plan=plan, seed=seed, ...)
    session.start()                       # first on_tick comes later
    ...
    msgs = session.on_tick(per_message)   # returns frames for direct send
    ...
    session.end_motion()                  # end of last route point
    ...
    session.close()                       # idempotent
"""
from __future__ import annotations

import collections
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import can

from can_cyclic import CyclicCanBus, open_bus
from can_cycle_times import EVENT_MESSAGES

try:
    from _shared.sim_scenarios import STEADY_FIRST_TICK  # type: ignore[import]
except ImportError:
    from services._shared.sim_scenarios import STEADY_FIRST_TICK  # type: ignore[import,no-redef]

from scenarios.player import ScenarioPlayer  # type: ignore[import]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _safe(run_row: Any, method: str, /, *args: Any, **kwargs: Any) -> None:
    """Call run_row.<method>(*args, **kwargs), swallowing any exception."""
    try:
        getattr(run_row, method)(*args, **kwargs)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# ScenarioSession
# ---------------------------------------------------------------------------

class ScenarioSession:
    """Manages one scenario drive on a single car.

    Parameters
    ----------
    doc        Validated scenario document from ``load_library()``.
    plan       ``RoutePlan`` for this trip.
    seed       Integer seed; also fed to ScenarioPlayer.
    trip_index Zero-based trip number within the simulation run.
    channel    CAN interface name (e.g. ``'vcan0'``).
    encoder    ``CANEncoder`` — owns the loaded DBC database.
    binding    ``CanBinding`` — translates VSS FQNs to DBC (frame, signal).
    run_row    Object with ``mark(status, reason=None)`` and
               ``add_event(event_dict)`` methods.
    clock      Monotonic clock; injectable for tests.  Default:
               ``time.monotonic``.
    wall_ms    Wall-clock ms; injectable for tests.  Default:
               ``lambda: int(time.time() * 1000)``.
    bus_factory  ``callable(channel) → can.Bus``.  Default: ``open_bus``.
    """

    def __init__(
        self,
        *,
        doc: dict,
        plan: Any,
        seed: int,
        trip_index: int,
        channel: str,
        interface: str = 'socketcan',
        encoder: Any,
        binding: Any,
        run_row: Any,
        clock: Callable[[], float] = time.monotonic,
        wall_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        bus_factory: Optional[Callable] = None,
        overrun_abort_pct: Optional[float] = None,
    ) -> None:
        self._doc = doc
        self._plan = plan
        self._seed = seed
        self._trip_index = trip_index
        self._channel = channel
        self._interface = interface
        self._encoder = encoder
        self._binding = binding
        self._run_row = run_row
        self._clock = clock
        self._wall_ms = wall_ms
        self._bus_factory = bus_factory if bus_factory is not None else open_bus

        self.active: bool = False
        self._aborted: bool = False
        self._closed: bool = False

        # Overrun abort (spec 2026-12-07-fwe-realistic-bus-switch D7.3).
        # None means disabled (scenario runs); a float is the % threshold over 60 s.
        self._overrun_abort_pct: Optional[float] = overrun_abort_pct
        self._overrun_window_clock: float = 0.0
        self._overrun_window_frames: int = 0
        self._overrun_window_overruns: int = 0

        # Created in start()
        self._bus_obj: Optional[Any] = None
        self._cyclic: Optional[CyclicCanBus] = None
        self._player: Optional[ScenarioPlayer] = None
        self._player_lock = threading.Lock()

        # STEADY_FIRST_TICK freeze state
        self._first_tick_done: bool = False
        self._steady_frozen: Dict[Tuple[int, str], float] = {}

        # Pre-compute STEADY_FIRST_TICK mappings: (fqn, frame_id, sig_name)
        self._sfti_mapping: List[Tuple[str, int, str]] = []
        for fqn in STEADY_FIRST_TICK:
            try:
                fid, sig = binding.resolve(fqn)
                self._sfti_mapping.append((fqn, fid, sig))
            except KeyError:
                pass

        # Timing references (set in start())
        self._start_wall_ms: int = 0
        self._start_clock: float = 0.0
        self._last_log_clock: float = 0.0

        # Overlay state (protected by _overlay_lock)
        self._overlay_armed: bool = False
        self._overlay_lock = threading.Lock()
        self._overlay_last_now: float = 0.0

        # Events queued by _on_event (sender thread) and drained by on_tick/close()
        # on the caller's thread (W7: no run_row call on the sender thread).
        self._pending_events: collections.deque = collections.deque()

        self._name: str = doc.get('name', '')

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Open the cyclic bus and start the scenario player.

        On failure: marks run_row ``'aborted'``, sets ``active=False``,
        re-raises the exception.
        """
        try:
            self._bus_obj = self._bus_factory(self._channel, self._interface)
            self._cyclic = CyclicCanBus(
                self._bus_obj,
                self._encoder.db,
                clock=self._clock,
            )
            self._player = ScenarioPlayer(
                self._doc, self._plan,
                seed=self._seed,
                trip_index=self._trip_index,
            )

            # Capture wall and monotonic reference times
            self._start_wall_ms = self._wall_ms()
            self._start_clock = self._clock()
            self._overlay_last_now = self._start_clock
            self._last_log_clock = self._start_clock
            # Overrun abort: initialise the 60 s window counters.
            self._overrun_window_clock = self._start_clock
            self._overrun_window_frames = 0
            self._overrun_window_overruns = 0

            # --- Event callbacks ---
            start_wall = self._start_wall_ms  # snapshot; captured by closure

            def _on_event(kind: str, event: dict) -> None:
                if event.get('skipped'):
                    return
                if kind == 'start':
                    print(
                        f"▶ event {event['name']} started "
                        f"(trip={event['trip']})",
                        flush=True,
                    )
                elif kind == 'end':
                    start_ms = start_wall + int(event['startS'] * 1000)
                    end_ms   = start_wall + int(event['endS']   * 1000)
                    print(
                        f"■ event {event['name']} ended "
                        f"(trip={event['trip']})",
                        flush=True,
                    )
                    # W7: queue here (sender thread); on_tick/close() write on caller thread.
                    self._pending_events.append({
                        'name':          event['name'],
                        'trip':          event['trip'],
                        'index':         event['index'],
                        'startMs':       start_ms,
                        'endMs':         end_ms,
                        'entrySpeedMph': event['entrySpeedMph'],
                    })

            self._player.on_event(_on_event)

            # --- Overlay function ---
            # Closed over self so the background thread can call it.
            # _overlay_lock guards _overlay_armed / _overlay_last_now only;
            # _player_lock guards player.advance() only — no double-lock.
            def _overlay(now: float) -> Dict[Tuple[int, str], float]:
                with self._overlay_lock:
                    if not self._overlay_armed:
                        return {}
                    dt = now - self._overlay_last_now
                    self._overlay_last_now = now

                with self._player_lock:
                    if self._player is None:
                        return {}
                    vals = self._player.advance(max(0.0, dt))

                result: Dict[Tuple[int, str], float] = {}
                for fqn, v in vals.items():
                    try:
                        fid, sig = self._binding.resolve(fqn)
                        result[(fid, sig)] = v
                    except KeyError:
                        pass
                return result

            self._cyclic.set_overlay(_overlay)

            # Mark running
            _safe(self._run_row, 'mark', 'running')

            # Add skipped events immediately (spec D3 / player M12)
            for event in self._player.events:
                if event.get('skipped'):
                    start_ms = self._start_wall_ms + int(event['startS'] * 1000)
                    end_ms   = self._start_wall_ms + int(event['endS']   * 1000)
                    _safe(self._run_row, 'add_event', {
                        'name':          event['name'],
                        'trip':          event['trip'],
                        'index':         event['index'],
                        'startMs':       start_ms,
                        'endMs':         end_ms,
                        'entrySpeedMph': event['entrySpeedMph'],
                        'skipped':       True,
                    })

            self._cyclic.start()
            self.active = True

            print(
                f"🎬 SCENARIO {self._name} seed={self._seed} "
                f"trip={self._trip_index} started",
                flush=True,
            )

        except Exception as exc:
            self.active = False
            self._aborted = True
            # W2: shut down the bus if it was opened before the failure
            if self._bus_obj is not None and hasattr(self._bus_obj, 'shutdown'):
                try:
                    self._bus_obj.shutdown()
                except Exception:
                    pass
            _safe(self._run_row, 'mark', 'aborted', reason=str(exc))
            raise

    def on_tick(
        self,
        per_message: Dict[int, Dict[str, float]],
    ) -> List[can.Message]:
        """Process one tick.

        Returns the ``can.Message`` objects the caller must send directly NOW:

        * While active: only EVENT_MESSAGES frames.
        * When not active (D7 fallback): every frame in *per_message*.

        The first call seeds the player with frozen STEADY_FIRST_TICK values
        and arms the overlay.  Every call updates the cyclic base with the
        non-event present set.
        """
        # Periodic log every 60 s
        if self._cyclic is not None and self.active:
            now = self._clock()
            if now - self._last_log_clock >= 60.0:
                print(
                    f"📊 frames_sent={self._cyclic.frames_sent} "
                    f"overruns={self._cyclic.overruns}",
                    flush=True,
                )
                self._last_log_clock = now
                # Overrun abort check: if overruns exceeded the threshold % over
                # this 60 s window, stop the sender and fall back to direct sends.
                if self._overrun_abort_pct is not None:
                    _wf = self._cyclic.frames_sent - self._overrun_window_frames
                    _wo = self._cyclic.overruns - self._overrun_window_overruns
                    self._overrun_window_clock = now
                    self._overrun_window_frames = self._cyclic.frames_sent
                    self._overrun_window_overruns = self._cyclic.overruns
                    if _wf > 0 and (_wo / _wf * 100.0) > self._overrun_abort_pct:
                        print(
                            f"💀 SCENARIO overrun abort: {_wo}/{_wf} frames "
                            f"({_wo/_wf*100:.1f}% > {self._overrun_abort_pct}%)",
                            flush=True,
                        )
                        try:
                            self._cyclic.stop()
                        except Exception:
                            pass
                        self.active = False
                        self._aborted = True
                        _safe(self._run_row, 'mark', 'aborted', reason='overruns')

        # Detect bus death (once — after this, active=False and _aborted=True)
        if self.active and self._cyclic is not None and not self._cyclic.alive:
            reason = self._cyclic.last_error or 'bus died'
            self.active = False
            self._aborted = True
            _safe(self._run_row, 'mark', 'aborted', reason=reason)
            print(f"💀 SCENARIO {self._name} aborted: {reason}", flush=True)

        # First tick: seed the player with STEADY_FIRST_TICK values from the
        # tick snapshot, then arm the overlay.
        if not self._first_tick_done:
            first_vss: Dict[str, float] = {}
            for fqn, fid, sig in self._sfti_mapping:
                v = per_message.get(fid, {}).get(sig)
                if v is not None:
                    self._steady_frozen[(fid, sig)] = v
                    first_vss[fqn] = v
            with self._player_lock:
                if self._player is not None:
                    self._player.seed_first_tick(first_vss)
            with self._overlay_lock:
                self._overlay_armed = True
                self._overlay_last_now = self._clock()
            self._first_tick_done = True

        # Apply STEADY_FIRST_TICK freeze to a copy of per_message
        if self._steady_frozen:
            per_message = {fid: dict(sigs) for fid, sigs in per_message.items()}
            for (fid, sig), v in self._steady_frozen.items():
                if fid in per_message:
                    per_message[fid][sig] = v

        # D7 fallback: session not active → encode all frames for direct send
        if not self.active:
            direct: List[can.Message] = []
            for fid, sigs in per_message.items():
                try:
                    direct.append(self._encoder.encode_message(fid, sigs))
                except Exception:
                    pass
            return direct

        # Active: update cyclic base with non-event present set
        base = {
            fid: sigs
            for fid, sigs in per_message.items()
            if fid not in EVENT_MESSAGES
        }
        try:
            self._cyclic.set_base(base)  # type: ignore[union-attr]
        except Exception:
            pass

        # W7: drain events queued by _on_event on the sender thread
        while self._pending_events:
            try:
                ev = self._pending_events.popleft()
            except IndexError:
                break
            _safe(self._run_row, 'add_event', ev)

        # Return event frames for direct send
        event_direct: List[can.Message] = []
        for fid, sigs in per_message.items():
            if fid in EVENT_MESSAGES:
                try:
                    event_direct.append(self._encoder.encode_message(fid, sigs))
                except Exception:
                    pass
        return event_direct

    def end_motion(self) -> None:
        """Force the motion model to its final (stopped) state.

        Called when the trip reaches its last route point so the cyclic
        bus continues broadcasting speed=0 during the ignition-off
        sequence that follows.
        """
        with self._player_lock:
            if self._player is not None:
                self._player.finish()

    def close(self) -> None:
        """Stop the cyclic bus and mark the run completed.  Idempotent."""
        if self._closed:
            return
        self._closed = True
        # Stop the sender first so an event that ends during close is still
        # written: the callback can still append to _pending_events while
        # stop() is waiting for the thread, and popleft() below will see it.
        if self._cyclic is not None:
            try:
                self._cyclic.stop()
            except Exception:
                pass
        # Drain any queued events (stop first guarantees no more appends)
        while self._pending_events:
            try:
                ev = self._pending_events.popleft()
            except IndexError:
                break
            _safe(self._run_row, 'add_event', ev)
        # W2: shut down the underlying bus object
        if self._bus_obj is not None and hasattr(self._bus_obj, 'shutdown'):
            try:
                self._bus_obj.shutdown()
            except Exception:
                pass
        if not self._aborted:
            # W3(a): a dead sender (died after the last on_tick) counts as an abort.
            # Check last_error only: alive=False after a normal stop() is not an error.
            if self._cyclic is not None and self._cyclic.last_error:
                reason = self._cyclic.last_error
                self._aborted = True
                _safe(self._run_row, 'mark', 'aborted', reason=reason)
            else:
                _safe(self._run_row, 'mark', 'completed')
        self.active = False
