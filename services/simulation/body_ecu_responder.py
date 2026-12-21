# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Simulated body ECU: answers FWE's actuator command requests on CAN FD (spec D3).

Spec: `.kiro/specs/2026-12-10-one-cloud-connection-per-car/` D3 ("CAN trust"), § Command map, F3; task T4.1.

FWE's `CanCommandDispatcher` (v1.3.5, `src/CanCommandDispatcher.cpp`, `include/.../CanCommandDispatcher.h`)
sends one CAN FD frame per command on the actuator's request ID and waits for one frame on its response ID.
Every integer is network byte order (big-endian, `boost::endian::order::big`):

    request  = command ID, NUL | uint64 issuedTimestampMs | uint64 executionTimeoutMs | argument (map width)
    response = command ID, NUL | uint8 status | uint32 reason code | reason text, NUL

The request does not name the actuator; the request CAN ID does (`body_command_map.json`). FWE matches the
response `can_id` exactly and sets no `CAN_EFF_FLAG`, so answers go out 11-bit (`is_extended_id=False`).

CAN is unauthenticated (user answer H). The controls here, each pinned by a test: open only `$CAN_BUS0`
(refuse to start when unset; never iterate interfaces), drop `executionTimeoutMs == 0` and expired requests,
bounds-check every offset against the frame using the map's per-type width, and drop malformed frames with a
log instead of raising.
"""
from __future__ import annotations

import logging
import os
import struct
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Tuple

try:  # container runtime: services/_shared is copied to ./_shared
    from _shared import body_command_map as _bcm  # type: ignore[import]
except ImportError:  # repo / tests
    from services._shared import body_command_map as _bcm  # type: ignore[no-redef]

log = logging.getLogger("body_ecu_responder")

CANFD_MAX_DLEN = 64
STATUS_SUCCEEDED = 1  # FWE CommandStatus (ICommandDispatcher.h)
STATUS_EXECUTION_FAILED = 4
REASON_OK = 0
REASON_PRECONDITION_FAILED = 1
REASON_NOT_SUPPORTED = 8
REASON_ARGUMENT_OUT_OF_RANGE = 0x0C
MAX_REASON_TEXT_BYTES = 45

# (status, reason) from the existing apply path, e.g. ('SUCCEEDED', '') or ('FAILED', 'Unsupported command: ...').
ApplyFn = Callable[[_bcm.BodyCommand, object], Optional[Tuple[str, str]]]


class ResponderConfigError(RuntimeError):
    """The responder cannot start (for example `CAN_BUS0` unset)."""


@dataclass(frozen=True)
class Request:
    command_id: str
    issued_ms: int
    timeout_ms: int
    argument: object


def channel_from_env(environ=None) -> str:
    """The car's CAN channel, `$CAN_BUS0`. Raises ResponderConfigError when unset or empty."""
    env = os.environ if environ is None else environ
    channel = env.get("CAN_BUS0", "")
    if not channel.strip():
        raise ResponderConfigError("CAN_BUS0 is unset or empty: the body ECU responder opens only $CAN_BUS0")
    return channel


def truncate_utf8(text: str, limit: int) -> bytes:
    """`text` as UTF-8, cut to at most `limit` bytes on a character boundary."""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return raw
    return raw[:limit].decode("utf-8", errors="ignore").encode("utf-8")


def decode_request(data: bytes, row: _bcm.BodyCommand) -> Optional[Request]:
    """Decode one request frame for `row`, or None (logged) if the frame is malformed.

    Trailing bytes after the argument are allowed: CAN FD pads a 30-byte payload to a 32-byte DLC.
    """
    if len(data) > CANFD_MAX_DLEN:
        log.warning("drop 0x%X: %d bytes > %d", row.can_request_id, len(data), CANFD_MAX_DLEN)
        return None
    nul = data.find(b"\x00")
    if nul < 0:
        log.warning("drop 0x%X: command id not NUL-terminated", row.can_request_id)
        return None
    if nul == 0:
        log.warning("drop 0x%X: empty command id", row.can_request_id)
        return None
    try:
        command_id = data[:nul].decode("utf-8")
    except UnicodeDecodeError:
        log.warning("drop 0x%X: command id not UTF-8", row.can_request_id)
        return None
    offset = nul + 1
    width = _bcm.ARG_BYTES[row.fwe_type]
    if offset + 8 + 8 + width > len(data):
        log.warning("drop 0x%X: truncated (%d bytes, need %d)", row.can_request_id, len(data),
                    offset + 16 + width)
        return None
    issued_ms, timeout_ms = struct.unpack_from(">QQ", data, offset)
    offset += 16
    if row.fwe_type == "BOOLEAN":
        argument: object = data[offset]
    elif row.fwe_type == "INT32":
        (argument,) = struct.unpack_from(">i", data, offset)
    else:  # pragma: no cover - the map loader allows only ARG_BYTES types
        log.warning("drop 0x%X: unsupported type %s", row.can_request_id, row.fwe_type)
        return None
    return Request(command_id, issued_ms, timeout_ms, argument)


def encode_response(command_id: str, status: int, reason_code: int, reason_text: str) -> bytes:
    """One response frame payload (≤ 64 bytes); reason text cut to 45 bytes and to what fits."""
    cid = command_id.encode("utf-8") + b"\x00"
    room = CANFD_MAX_DLEN - len(cid) - 1 - 4 - 1
    text = truncate_utf8(reason_text, max(0, min(MAX_REASON_TEXT_BYTES, room)))
    return cid + struct.pack(">BI", status, reason_code) + text + b"\x00"


def _check_argument(row: _bcm.BodyCommand, argument: object) -> Optional[str]:
    """Reason text if `argument` is out of the row's range, else None."""
    if row.fwe_type == "BOOLEAN":
        if argument not in (0, 1):
            return f"boolean argument {argument} not 0 or 1"
        return None
    if not (row.arg_min <= argument <= row.arg_max):
        return f"argument {argument} outside {row.arg_min}-{row.arg_max}"
    return None


class BodyEcuResponder:
    """One simulated body ECU on one CAN FD channel."""

    def __init__(
        self,
        channel: str,
        apply: ApplyFn,
        *,
        rows: Optional[Tuple[_bcm.BodyCommand, ...]] = None,
        interface: str = "socketcan",
        clock_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        bus_factory: Optional[Callable[..., object]] = None,
    ):
        if not channel or not str(channel).strip():
            raise ResponderConfigError("body ECU responder needs a CAN channel ($CAN_BUS0)")
        self.channel = channel
        self._apply = apply
        rows = _bcm.load() if rows is None else rows
        self._by_request_id: Dict[int, _bcm.BodyCommand] = {r.can_request_id: r for r in rows}
        self._interface = interface
        self._clock_ms = clock_ms
        self._bus_factory = bus_factory
        self._bus = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- bus --------------------------------------------------------------
    def open(self):
        if self._bus is None:
            factory = self._bus_factory
            if factory is None:
                import can  # python-can; imported lazily so the module loads without it

                factory = can.Bus
            filters = [{"can_id": i, "can_mask": 0x7FF, "extended": False} for i in self._by_request_id]
            self._bus = factory(channel=self.channel, interface=self._interface, fd=True, can_filters=filters)
        return self._bus

    def start(self) -> "BodyEcuResponder":
        self.open()
        self._thread = threading.Thread(target=self.run, name="body-ecu-responder", daemon=True)
        self._thread.start()
        log.info("body ECU responder on %s: %d request IDs", self.channel, len(self._by_request_id))
        return self

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
        if self._bus is not None:
            try:
                self._bus.shutdown()
            except Exception:  # pragma: no cover - best effort
                log.exception("bus shutdown failed")

    def run(self) -> None:
        bus = self.open()
        while not self._stop.is_set():
            try:
                msg = bus.recv(0.2)
            except Exception:
                log.exception("recv failed on %s", self.channel)
                self._stop.wait(0.2)
                continue
            if msg is None:
                continue
            try:
                self.handle(msg)
            except Exception:
                log.exception("frame 0x%X dropped", getattr(msg, "arbitration_id", -1))

    # -- one frame --------------------------------------------------------
    def handle(self, msg) -> Optional[bytes]:
        """Answer one received frame; return the response payload sent, or None if dropped."""
        if getattr(msg, "is_extended_id", False):
            log.warning("drop 0x%X: 29-bit id", msg.arbitration_id)
            return None
        row = self._by_request_id.get(msg.arbitration_id)
        if row is None:
            log.warning("drop 0x%X: not a body command request id", msg.arbitration_id)
            return None
        req = decode_request(bytes(msg.data), row)
        if req is None:
            return None
        if req.timeout_ms == 0:
            log.warning("drop %s on 0x%X: executionTimeoutMs == 0", req.command_id, row.can_request_id)
            return None
        if req.issued_ms + req.timeout_ms <= self._clock_ms():
            log.warning("drop %s on 0x%X: expired", req.command_id, row.can_request_id)
            return None
        status, code, text = self._execute(row, req)
        payload = encode_response(req.command_id, status, code, text)
        self._send(row.can_response_id, payload)
        return payload

    def _execute(self, row: _bcm.BodyCommand, req: Request) -> Tuple[int, int, str]:
        bad = _check_argument(row, req.argument)
        if bad is not None:
            return STATUS_EXECUTION_FAILED, REASON_ARGUMENT_OUT_OF_RANGE, bad
        value = bool(req.argument) if row.fwe_type == "BOOLEAN" else req.argument
        try:
            result = self._apply(row, value)
        except Exception as exc:
            log.exception("apply %s failed", row.name)
            return STATUS_EXECUTION_FAILED, REASON_PRECONDITION_FAILED, f"{row.name}: {exc}"
        if result is None:
            return STATUS_EXECUTION_FAILED, REASON_PRECONDITION_FAILED, f"{row.name}: not handled here"
        status, reason = result
        if status == "SUCCEEDED":
            return STATUS_SUCCEEDED, REASON_OK, reason or ""
        reason = reason or ""
        if reason.startswith("Unsupported command"):
            return STATUS_EXECUTION_FAILED, REASON_NOT_SUPPORTED, reason
        if "outside valid range" in reason or "must be an integer" in reason:
            return STATUS_EXECUTION_FAILED, REASON_ARGUMENT_OUT_OF_RANGE, reason
        return STATUS_EXECUTION_FAILED, REASON_PRECONDITION_FAILED, reason

    def _send(self, can_id: int, payload: bytes) -> None:
        import can

        self.open().send(can.Message(arbitration_id=can_id, data=payload, is_fd=True,
                                     is_extended_id=False, bitrate_switch=False))


def simulator_apply(simulator, vehicle_id: str) -> ApplyFn:
    """An ApplyFn that goes through the simulator's existing command path (`_dispatch_command`).

    That path calls `apply_command` (aliases such as `trunk_lock` are keys there too) and, for the
    upload row, `PresenceLoop.request_stored_data_upload`.
    """
    def _apply(row: _bcm.BodyCommand, value):
        if row.kind == "upload":
            cmd = {"commandName": row.name, "value": 1, "durationSeconds": value}
        else:
            if _trip_task_owns_bus():
                # The sidecar sends only its hold frame while a separate trip task drives the
                # car, and the trip task reports doors etc. from its own state, so a change
                # applied here would be acknowledged but never shown. Refuse it.
                # issues/2026-12-14-fwe-scenario-drive-reads-parked (security review c1 W1).
                return "FAILED", "a scenario trip task drives this car"
            cmd = {"commandName": row.name, "value": value}
        return simulator._dispatch_command(vehicle_id, cmd)
    return _apply


def _trip_task_owns_bus(environ=None) -> bool:
    """Same rule as realtime_telemetry_simulator.trip_task_owns_bus (the sidecar, no SIM_ID, with
    CMS_TRIP_TASK_OWNS_BUS exactly "1"), read here from the env so the check never imports the
    simulator a second time (the sidecar runs it as __main__). Keep the two in step; a test pins it."""
    env = os.environ if environ is None else environ
    return (not (env.get("SIM_ID") or "").strip()
            and (env.get("CMS_TRIP_TASK_OWNS_BUS") or "").strip() == "1")


def start_for_simulator(simulator, vehicles, *, environ=None, bus_factory=None) -> BodyEcuResponder:
    """Start the responder for the sidecar's one car. Exits 2 with a clear error if it cannot start."""
    try:
        channel = channel_from_env(environ)
        ids = [v.get("vehicleId") for v in (vehicles or []) if isinstance(v, dict) and v.get("vehicleId")]
        if len(ids) != 1:
            raise ResponderConfigError(
                f"--body-cmd-responder needs exactly one vehicle in --vehicle-config, got {len(ids)}")
        responder = BodyEcuResponder(channel, simulator_apply(simulator, ids[0]), bus_factory=bus_factory)
        return responder.start()
    except ResponderConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        sys.exit(2)
