"""Pipelined Redis reads for main_api's raw-socket Redis client.

``index._RedisClient`` opens a new TCP connection for every command. That is
fine for one vehicle, and far too slow for thousands: the fleet map's
last-known-state fallback and the fleet vehicle counts each needed one or
more round trips per vehicle, ~10-15 ms apiece, which took
``GET /api/v1/vehicles/locations`` past API Gateway's 29 s once the registry
reached 4,250 vehicles (issues/2026-10-07-fleet-map-locations-route-times-out).

``pipeline`` sends many commands on ONE connection and reads their replies in
order, so N reads cost a handful of round trips instead of N connections. The
reply parser follows RESP2 lengths exactly (bulk strings are read by their
declared length, not by splitting on CRLF), and any socket error, timeout,
short read or protocol error raises ``RedisPipelineError``: callers decide
what a failed read means, rather than receiving a silently empty result.

Python 3.9 (the main_api runtime): no ``X | Y`` evaluated at runtime.
"""
from __future__ import annotations

import socket
from typing import Any, Iterable, List, Optional, Sequence, Tuple

# Commands sent per write before reading their replies. Bounded so one
# request never queues an unbounded buffer on either side.
DEFAULT_CHUNK = 500
_RECV_BYTES = 65536
# Deepest array nesting accepted in a reply (GEOSEARCH WITHCOORD is 2).
MAX_DEPTH = 8


class RedisPipelineError(Exception):
    """A pipelined read did not complete; no partial result is returned."""


class RedisReplyError:
    """A Redis error reply (``-ERR ...``) in place of a value."""

    __slots__ = ("message",)

    def __init__(self, message: str) -> None:
        self.message = message

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"RedisReplyError({self.message!r})"


class _Incomplete(Exception):
    pass


def encode_command(args: Sequence[Any]) -> bytes:
    """RESP2 array of bulk strings; lengths are byte lengths."""
    parts = [b"*%d\r\n" % len(args)]
    for a in args:
        b = a if isinstance(a, bytes) else str(a).encode("utf-8")
        parts.append(b"$%d\r\n" % len(b))
        parts.append(b)
        parts.append(b"\r\n")
    return b"".join(parts)


def parse_reply(buf: bytes, pos: int = 0, _depth: int = 0) -> Tuple[Any, int]:
    """Parse one RESP2 reply starting at ``pos``; return ``(value, next_pos)``.

    Raises ``_Incomplete`` when ``buf`` does not yet hold the whole reply, and
    ``RedisPipelineError`` on a malformed reply (including arrays nested deeper
    than ``MAX_DEPTH``; the replies main_api reads nest at most two deep).
    """
    if _depth > MAX_DEPTH:
        raise RedisPipelineError("reply nested too deeply")
    end = buf.find(b"\r\n", pos)
    if end < 0:
        raise _Incomplete()
    kind = buf[pos:pos + 1]
    line = buf[pos + 1:end]
    nxt = end + 2
    try:
        if kind == b"+":
            return line.decode("utf-8", errors="replace"), nxt
        if kind == b"-":
            return RedisReplyError(line.decode("utf-8", errors="replace")), nxt
        if kind == b":":
            return int(line), nxt
        if kind == b"$":
            n = int(line)
            if n < 0:
                return None, nxt
            if len(buf) < nxt + n + 2:
                raise _Incomplete()
            if buf[nxt + n:nxt + n + 2] != b"\r\n":
                raise RedisPipelineError("bulk string not terminated by CRLF")
            return buf[nxt:nxt + n].decode("utf-8", errors="replace"), nxt + n + 2
        if kind == b"*":
            n = int(line)
            if n < 0:
                return None, nxt
            items: List[Any] = []
            p = nxt
            for _ in range(n):
                v, p = parse_reply(buf, p, _depth + 1)
                items.append(v)
            return items, p
    except ValueError as exc:
        raise RedisPipelineError(f"malformed reply header: {exc}") from None
    raise RedisPipelineError(f"unknown reply type {kind!r}")


def pipeline(host: str, port: int, commands: Iterable[Sequence[Any]], *,
             timeout: float = 2.0, chunk: int = DEFAULT_CHUNK,
             connect=None) -> List[Any]:
    """Send ``commands`` on one connection; return their replies in order.

    ``connect`` is for tests (a callable returning a connected socket);
    production uses ``socket.create_connection``.
    """
    cmds = [list(c) for c in commands]
    if not cmds:
        return []
    if chunk < 1:
        raise ValueError("chunk must be >= 1")
    try:
        sock = (connect or socket.create_connection)((host, port), timeout)
    except OSError as exc:
        raise RedisPipelineError(f"connect failed: {type(exc).__name__}") from None
    try:
        sock.settimeout(timeout)
        replies: List[Any] = []
        for start in range(0, len(cmds), chunk):
            batch = cmds[start:start + chunk]
            sock.sendall(b"".join(encode_command(c) for c in batch))
            buf = b""
            pos = 0
            got = 0
            while got < len(batch):
                try:
                    value, new_pos = parse_reply(buf, pos)
                except _Incomplete:
                    data = sock.recv(_RECV_BYTES)
                    if not data:
                        raise RedisPipelineError(
                            f"connection closed after {len(replies) + got} of {len(cmds)} replies")
                    buf += data
                    continue
                replies.append(value)
                pos = new_pos
                got += 1
            if pos != len(buf):
                raise RedisPipelineError("unexpected bytes after the last reply")
        return replies
    except (OSError, socket.timeout) as exc:
        raise RedisPipelineError(f"pipeline failed: {type(exc).__name__}") from None
    finally:
        try:
            sock.close()
        except OSError:
            pass


def keys_with_meta(host: str, port: int, vehicle_ids: Sequence[str], *,
                   timeout: float = 2.0, connect=None) -> set:
    """Vehicle ids whose ``vehicle:{id}:meta`` hash exists, from pipelined EXISTS.

    Raises ``RedisPipelineError`` if any reply is missing or not an integer, so a
    caller never mistakes a failed read for "no vehicle has live state".
    """
    ids = [v for v in vehicle_ids if v]
    replies = pipeline(host, port, [("EXISTS", f"vehicle:{v}:meta") for v in ids],
                       timeout=timeout, connect=connect)
    out = set()
    for vid, rep in zip(ids, replies):
        if not isinstance(rep, int) or isinstance(rep, bool):
            raise RedisPipelineError(f"EXISTS returned {type(rep).__name__}")
        if rep > 0:
            out.add(vid)
    return out


def meta_fields(host: str, port: int, vehicle_ids: Sequence[str], fields: Sequence[str], *,
                timeout: float = 2.0, connect=None) -> dict:
    """``{vehicleId: {field: value}}`` from pipelined ``HMGET vehicle:{id}:meta <fields>``.

    Absent fields are omitted, so a vehicle with no meta maps to ``{}`` (what
    ``HGETALL`` of a missing key gives). Raises ``RedisPipelineError`` on any
    failed or malformed reply.
    """
    ids = [v for v in vehicle_ids if v]
    flds = list(fields)
    replies = pipeline(host, port, [("HMGET", f"vehicle:{v}:meta", *flds) for v in ids],
                       timeout=timeout, connect=connect)
    out = {}
    for vid, rep in zip(ids, replies):
        if not isinstance(rep, list) or len(rep) != len(flds):
            raise RedisPipelineError(f"HMGET returned {type(rep).__name__}")
        out[vid] = {f: v for f, v in zip(flds, rep) if v is not None}
    return out
