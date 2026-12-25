"""
car_local_socket.py — Car-local UNIX socket protocol between the FWE SOVD bridge and vehicle-ecu.

The FWE extension (the bridge) receives SOVD requests on the car's one MQTT connection and forwards
each one over a UNIX domain socket on the task-scoped ``car-local`` volume. ``vehicle-ecu`` serves the
socket and answers with progress and terminal responses. The bridge publishes each answer's
``payload`` on the response topic it derives from the request topic; the service never names a topic,
so it cannot publish anywhere else.

Frame: uint32 big-endian length, then compact UTF-8 JSON (one object).

- Bridge → service: ``{"type": "sovd_request", "topic": <request topic>, "payload": <request JSON>}``,
  at most ``MAX_REQUEST_BYTES`` of JSON.
- Service → bridge: ``{"type": "sovd_progress"|"sovd_response", "correlation_id": ..., "payload": ...}``,
  at most ``MAX_RESPONSE_BYTES`` of JSON (spec D6's encoded limit).

The length is checked before any body byte is read, so a hostile length never causes an allocation.

Stdlib only. Framing and server plumbing; the simulator wires it in a later task (T4.2).

See: .kiro/specs/2026-12-10-one-cloud-connection-per-car/spec.md § "Local socket protocol (D4)", D4, D6
Tests: services/simulation/tests/test_car_local_socket.py
"""
from __future__ import annotations

import json
import os
import socket
import stat
import struct
from typing import Any, Callable, Optional

# ---------------------------------------------------------------------------
# Public constants
# ---------------------------------------------------------------------------

MAX_REQUEST_BYTES: int = 16 * 1024    # bridge → service (spec D4)
MAX_RESPONSE_BYTES: int = 120 * 1024  # service → bridge (spec D6 encoded limit)

DEFAULT_SOCKET_DIR: str = "/run/cms-car-local"
DEFAULT_SOCKET_PATH: str = DEFAULT_SOCKET_DIR + "/sovd.sock"

_HEADER = struct.Struct(">I")

_TOPIC_PREFIX = ("cms", "commands", "things")


class FrameError(Exception):
    """A frame or message that violates the car-local protocol."""


# ---------------------------------------------------------------------------
# Framing
# ---------------------------------------------------------------------------

def _dumps(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def encode_frame(obj: dict) -> bytes:
    """Return ``obj`` as one frame: uint32 big-endian length + compact UTF-8 JSON."""
    if not isinstance(obj, dict):
        raise FrameError("frame body must be a JSON object")
    body = _dumps(obj)
    if len(body) > 0xFFFFFFFF:
        raise FrameError("frame body too large for a uint32 length")
    return _HEADER.pack(len(body)) + body


def _reader(source: Any) -> Callable[[int], bytes]:
    """Return a ``read(n)`` callable for a socket, a binary file object or a ``recv``-like callable."""
    if hasattr(source, "recv"):
        return source.recv
    if hasattr(source, "read"):
        return source.read
    if callable(source):
        return source
    raise TypeError("source must be a socket, a binary file object or a recv(n) callable")


def _read_exact(read: Callable[[int], bytes], n: int) -> bytes:
    """Read exactly ``n`` bytes; return fewer only on EOF."""
    chunks = []
    remaining = n
    while remaining > 0:
        chunk = read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frame(source: Any, max_len: int) -> Optional[dict]:
    """Read one frame from ``source`` and return its decoded object.

    Returns ``None`` on EOF before any length byte (clean close). Raises ``FrameError`` on a length over
    ``max_len`` (checked before reading the body), EOF mid-frame, invalid UTF-8, invalid JSON, or a
    body that is not a JSON object.
    """
    read = _reader(source)
    header = _read_exact(read, _HEADER.size)
    if not header:
        return None
    if len(header) < _HEADER.size:
        raise FrameError("EOF inside the length header")
    (length,) = _HEADER.unpack(header)
    if length > max_len:
        raise FrameError(f"frame length {length} exceeds the {max_len}-byte cap")
    body = _read_exact(read, length)
    if len(body) < length:
        raise FrameError(f"EOF after {len(body)} of {length} body bytes")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FrameError("frame body is not valid UTF-8") from exc
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise FrameError("frame body is not valid JSON") from exc
    if not isinstance(obj, dict):
        raise FrameError("frame body is not a JSON object")
    return obj


# ---------------------------------------------------------------------------
# Bridge → service
# ---------------------------------------------------------------------------

def parse_request_topic(topic: Any) -> tuple[str, str]:
    """Return ``(thing, execution_id)`` from ``cms/commands/things/<thing>/executions/<id>/sovd/request``.

    Rejects any other shape, empty segments and MQTT wildcards (``+``, ``#``).
    """
    if not isinstance(topic, str):
        raise FrameError("topic must be a string")
    parts = topic.split("/")
    if len(parts) != 8:
        raise FrameError("topic is not a SOVD request topic")
    for part in parts:
        if not part or "+" in part or "#" in part or "\0" in part:
            raise FrameError("topic has an empty or wildcard segment")
    if (
        tuple(parts[0:3]) != _TOPIC_PREFIX
        or parts[4] != "executions"
        or parts[6] != "sovd"
        or parts[7] != "request"
    ):
        raise FrameError("topic is not a SOVD request topic")
    return parts[3], parts[5]


def validate_request(obj: Any) -> tuple[str, str, dict]:
    """Validate a bridge → service message; return ``(thing, execution_id, payload)``."""
    if not isinstance(obj, dict) or set(obj) != {"type", "topic", "payload"}:
        raise FrameError("request must have exactly the keys type, topic, payload")
    if obj["type"] != "sovd_request":
        raise FrameError("request type must be sovd_request")
    if not isinstance(obj["payload"], dict):
        raise FrameError("request payload must be a JSON object")
    thing, execution_id = parse_request_topic(obj["topic"])
    return thing, execution_id, obj["payload"]


# ---------------------------------------------------------------------------
# Service → bridge
# ---------------------------------------------------------------------------

def _make_answer(kind: str, correlation_id: Any, payload: Any) -> dict:
    if not isinstance(correlation_id, str) or not correlation_id:
        raise FrameError("correlation_id must be a non-empty string")
    if not isinstance(payload, dict):
        raise FrameError("payload must be a JSON object")
    return {"type": kind, "correlation_id": correlation_id, "payload": payload}


def make_progress(correlation_id: str, payload: dict) -> dict:
    """Build a ``sovd_progress`` message. It never carries a topic."""
    return _make_answer("sovd_progress", correlation_id, payload)


def make_response(correlation_id: str, payload: dict) -> dict:
    """Build a ``sovd_response`` message; raise ``FrameError`` if its JSON exceeds ``MAX_RESPONSE_BYTES``.

    The caller must size a response before handing it to ``emit``: an oversize response raised here
    inside ``emit`` closes the connection, and the bridge sees a dropped socket, not an answer. When
    the response is too large the caller answers ``RESPONSE_TOO_LARGE`` itself (spec D6).
    """
    msg = _make_answer("sovd_response", correlation_id, payload)
    if len(_dumps(msg)) > MAX_RESPONSE_BYTES:
        raise FrameError(f"response exceeds the {MAX_RESPONSE_BYTES}-byte cap")
    return msg


_EMIT_BUILDERS = {"progress": make_progress, "response": make_response}


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

def bind_server(path: str, allowed_dir: Optional[str] = None, backlog: int = 4) -> socket.socket:
    """Bind and listen on a UNIX socket at ``path``, mode 0600.

    ``path`` must sit inside ``allowed_dir`` (default ``/run/cms-car-local``). Abstract addresses are
    refused. A stale socket file at ``path`` is unlinked; any other existing file is refused.
    """
    if not isinstance(path, str) or not path or path.startswith("\0"):
        raise ValueError("abstract or empty socket addresses are refused")
    base = os.path.abspath(allowed_dir if allowed_dir is not None else DEFAULT_SOCKET_DIR)
    target = os.path.abspath(path)
    if not target.startswith(base + os.sep):
        raise ValueError(f"socket path must name a file inside {base}")

    try:
        st = os.lstat(target)
    except FileNotFoundError:
        st = None
    if st is not None:
        if not stat.S_ISSOCK(st.st_mode):
            raise ValueError(f"{target} exists and is not a socket; refusing to remove it")
        os.unlink(target)

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        old_umask = os.umask(0o077)
        try:
            sock.bind(target)
        finally:
            os.umask(old_umask)
        os.chmod(target, 0o600)
        sock.listen(backlog)
    except BaseException:
        sock.close()
        raise
    return sock


Handler = Callable[[str, str, dict, Callable[[str, str, dict], None]], None]


def serve_one(conn: socket.socket, handler: Handler) -> None:
    """Serve request frames on ``conn`` until clean EOF, then close it.

    For each request calls ``handler(thing, execution_id, payload, emit)``; ``emit(kind, correlation_id,
    payload)`` writes a ``progress`` or ``response`` frame. A ``FrameError`` (bad frame, bad request,
    oversize answer) closes the connection without raising.

    The handler must size a response before calling ``emit``: an oversize frame raises ``FrameError``
    inside ``emit`` and closes the connection, so the bridge gets no answer. For a response over
    ``MAX_RESPONSE_BYTES`` the handler emits ``RESPONSE_TOO_LARGE`` itself (spec D6). ``make_progress``
    has no size cap. Exceptions other than ``FrameError`` from the handler propagate out of
    ``serve_one`` (the connection still closes); the caller must catch them.
    """
    def emit(kind: str, correlation_id: str, payload: dict) -> None:
        builder = _EMIT_BUILDERS.get(kind)
        if builder is None:
            raise FrameError(f"emit kind must be one of {sorted(_EMIT_BUILDERS)}")
        conn.sendall(encode_frame(builder(correlation_id, payload)))

    try:
        while True:
            obj = read_frame(conn, MAX_REQUEST_BYTES)
            if obj is None:
                return
            thing, execution_id, payload = validate_request(obj)
            handler(thing, execution_id, payload, emit)
    except FrameError:
        return
    finally:
        conn.close()
