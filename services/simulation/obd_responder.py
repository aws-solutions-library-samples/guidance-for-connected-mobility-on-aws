"""Simulated OBD-II engine ECU for CMS's FWE cars (spec 2026-12-02-fwe-edge-interfaces, D2).

FWE's OBD module (configure-fwe.sh adds `obdInterface` on the car's vcan) detects ECUs once per agent
start: an 11-bit probe on 0x7DF, and only if no frame arrives in 0x7E8-0x7EF, a 29-bit probe on
0x18DB33F1. Every 11-bit pair belongs to CMS's UDS responder (uds_dtc_responder.py, ECU1-ECU8) and
ECU9 uses 0x18DA09F1/0x18DAF109, so this ECU is 29-bit only, at an address nothing else uses:

    functional requests  0x18DB33F1   (FWE sends every OBD request here: broadcastRequests is on)
    physical requests    0x18DA10F1   (also flow control for multi-frame answers)
    answers              0x18DAF110

It answers mode 01 (current data, incl. the support bitmaps) and mode 03 (stored DTCs). Anything else
gets no answer, as J1979 ECUs do on functional requests.

Values come from the CAN bus, so they agree with the CAN signals whichever process writes the bus (the
sidecar's presence loop or a trip task): the latest raw frame per source CAN ID is kept and decoded
with the DBC only when a request arrives. A frame older than `freshness_s` (or none) falls back to
`parked_values()`, the sidecar's parked state, because the idle presence loop sends no engine,
battery or climate frames (docs/tech.md § "FWE edge interfaces").

Mode 03 reads `fault_codes()` on every request, so injected and cleared faults show at once.

This module does no wiring: PresenceLoop starts `OBDResponder.start()` (task T2.2).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable, Dict, Iterable, Optional, Tuple

import obd_pids

log = logging.getLogger("obd_responder")

FUNCTIONAL_ID = 0x18DB33F1
PHYSICAL_ID = 0x18DA10F1
RESPONSE_ID = 0x18DAF110

DEFAULT_DBC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "can", "cms-fleet.dbc")

SourceKey = Tuple[str, str]  # (DBC message name, DBC signal name)


class OBDResponder:
    """One simulated OBD-II ECU on one CAN channel."""

    def __init__(
        self,
        channel: str,
        powertrain: str,
        fault_codes: Callable[[], Iterable[str]],
        parked_values: Callable[[], Dict[SourceKey, float]],
        *,
        dbc_path: str = DEFAULT_DBC,
        interface: str = "socketcan",
        freshness_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
        bus_factory: Optional[Callable[..., object]] = None,
        stack_factory: Optional[Callable[..., object]] = None,
        db=None,
    ):
        obd_pids.supported_pids(powertrain)  # validates the powertrain
        self.channel = channel
        self.interface = interface
        self.powertrain = powertrain
        self.fault_codes = fault_codes
        self.parked_values = parked_values
        self.freshness_s = freshness_s
        self.clock = clock
        self._bus_factory = bus_factory
        self._stack_factory = stack_factory
        if db is None:
            import cantools  # lazy, as can_encoder does
            db = cantools.database.load_file(dbc_path)
        self._db = db
        self._source_ids: Dict[SourceKey, int] = {}
        for spec in obd_pids.PIDS.values():
            msg, _sig = spec.source
            self._source_ids[spec.source] = self._db.get_message_by_name(msg).frame_id
        self._frames: Dict[int, Tuple[bytes, float]] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ── Pure request handling ────────────────────────────────────────────────

    def on_frame(self, arbitration_id: int, data: bytes) -> None:
        """Keep the latest frame of a source CAN ID."""
        with self._lock:
            self._frames[arbitration_id] = (bytes(data), self.clock())

    def source_value(self, key: SourceKey) -> Optional[float]:
        """The DBC-unit value of one source signal: a fresh frame, else the parked state."""
        frame_id = self._source_ids[key]
        with self._lock:
            entry = self._frames.get(frame_id)
        if entry is not None and self.clock() - entry[1] <= self.freshness_s:
            try:
                decoded = self._db.decode_message(frame_id, entry[0], decode_choices=False)
                if key[1] in decoded:
                    return float(decoded[key[1]])
            except Exception:  # a short or malformed frame: fall back
                log.debug("OBD ECU: could not decode frame %#x", frame_id, exc_info=True)
        parked = self.parked_values() or {}
        v = parked.get(key)
        return None if v is None else float(v)

    def obd_value(self, pid: int) -> Optional[float]:
        spec = obd_pids.PIDS[pid]
        v = self.source_value(spec.source)
        return None if v is None else spec.to_obd(v)

    def handle_request(self, payload: bytes) -> Optional[bytes]:
        """The answer to one OBD request payload (mode byte first), or None for no answer."""
        if not payload:
            return None
        mode = payload[0]
        if mode == 0x01 and 1 < len(payload) <= 1 + obd_pids.MAX_PIDS_PER_REQUEST:
            return obd_pids.encode_mode01(list(payload[1:]), self.obd_value, self.powertrain)
        if mode == 0x03 and len(payload) == 1:
            return obd_pids.encode_mode03(list(self.fault_codes() or []))
        return None

    @staticmethod
    def single_frame_payload(data: bytes) -> Optional[bytes]:
        """The payload of an ISO-TP single frame (first nibble 0, length 1-7), else None. OBD
        requests are always single frames; anything else on the functional ID is ignored."""
        if not data or (data[0] >> 4) != 0:
            return None
        n = data[0] & 0x0F
        if n < 1 or n > 7 or len(data) < 1 + n:
            return None
        return bytes(data[1:1 + n])

    # ── CAN I/O ──────────────────────────────────────────────────────────────

    def _make_bus(self, filters):
        if self._bus_factory is not None:
            return self._bus_factory(filters)
        import can
        return can.Bus(interface=self.interface, channel=self.channel, receive_own_messages=False,
                       can_filters=filters)

    def _make_stack(self, bus):
        if self._stack_factory is not None:
            return self._stack_factory(bus)
        import isotp
        addr = isotp.Address(isotp.AddressingMode.Normal_29bits, rxid=PHYSICAL_ID, txid=RESPONSE_ID)
        return isotp.CanStack(bus=bus, address=addr,
                              error_handler=lambda e: log.warning("OBD ECU ISO-TP error: %s", e))

    @staticmethod
    def _stack_filters():
        """The ISO-TP stack only needs frames sent to this ECU (requests and flow control)."""
        return [{"can_id": PHYSICAL_ID, "can_mask": 0x1FFFFFFF, "extended": True}]

    def _filters(self):
        f = [{"can_id": FUNCTIONAL_ID, "can_mask": 0x1FFFFFFF, "extended": True}]
        for frame_id in sorted(set(self._source_ids.values())):
            f.append({"can_id": frame_id, "can_mask": 0x7FF, "extended": False})
        return f

    def serve_once(self, listen_bus, stack, timeout_s: float = 0.2) -> None:
        """One pass: read at most one frame from the listener, then any physical request."""
        msg = listen_bus.recv(timeout_s)
        if msg is not None:
            if msg.is_extended_id and msg.arbitration_id == FUNCTIONAL_ID:
                payload = self.single_frame_payload(bytes(msg.data))
                answer = self.handle_request(payload) if payload else None
                if answer:
                    stack.send(answer)
            elif not msg.is_extended_id:
                self.on_frame(msg.arbitration_id, bytes(msg.data))
        if stack.available():
            req = stack.recv()
            if req:
                answer = self.handle_request(bytes(req))
                if answer:
                    stack.send(answer)

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            listen_bus = stack_bus = stack = None
            try:
                listen_bus = self._make_bus(self._filters())
                stack_bus = self._make_bus(self._stack_filters())
                stack = self._make_stack(stack_bus)
                stack.start()
                log.info("OBD ECU 0x%X listening on %s (powertrain=%s)", RESPONSE_ID, self.channel, self.powertrain)
                backoff = 1.0
                while not self._stop.is_set():
                    self.serve_once(listen_bus, stack)
            except Exception:
                log.exception("OBD ECU failed; restarting in %.0f s", backoff)
                self._close(stack, listen_bus, stack_bus)
                stack = listen_bus = stack_bus = None
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)
            finally:
                self._close(stack, listen_bus, stack_bus)

    @staticmethod
    def _close(stack, listen_bus, stack_bus) -> None:
        """Stop the stack and shut both buses, so nothing stays bound during a backoff wait."""
        for closer in (getattr(stack, "stop", None), getattr(listen_bus, "shutdown", None),
                       getattr(stack_bus, "shutdown", None)):
            if closer is not None:
                try:
                    closer()
                except Exception:
                    pass

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="obd-ecu", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 3.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_s)
