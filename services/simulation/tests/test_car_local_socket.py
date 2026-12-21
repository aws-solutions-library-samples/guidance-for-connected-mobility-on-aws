# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Car-local socket protocol (spec 2026-12-10-one-cloud-connection-per-car, § "Local socket protocol (D4)").
#
# Run: python -m pytest services/simulation/tests/test_car_local_socket.py -v

import io
import json
import os
import shutil
import socket
import stat
import struct
import tempfile
import threading

import pytest

import sys

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from services.simulation import car_local_socket as cls  # noqa: E402
from services.simulation.car_local_socket import (  # noqa: E402
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    FrameError,
    bind_server,
    encode_frame,
    make_progress,
    make_response,
    parse_request_topic,
    read_frame,
    serve_one,
)

TOPIC = "cms/commands/things/VIN123/executions/exec-1/sovd/request"


def _raw(body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + body


def _request(topic=TOPIC, payload=None):
    return {"type": "sovd_request", "topic": topic,
            "payload": payload if payload is not None else {"correlation_id": "c1", "op": "read_dtcs"}}


@pytest.fixture
def short_dir():
    # macOS caps AF_UNIX paths at ~104 chars; pytest's tmp_path is often longer.
    d = tempfile.mkdtemp(dir="/tmp", prefix="cls-")
    yield d
    shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

def test_caps():
    assert MAX_REQUEST_BYTES == 16 * 1024
    assert MAX_RESPONSE_BYTES == 120 * 1024


# ---------------------------------------------------------------------------
# Framing
# ---------------------------------------------------------------------------

def test_encode_frame_is_be_length_plus_compact_json():
    frame = encode_frame({"a": 1, "b": "é"})
    body = json.dumps({"a": 1, "b": "é"}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    assert frame == struct.pack(">I", len(body)) + body


def test_roundtrip_over_socketpair():
    a, b = socket.socketpair()
    try:
        a.sendall(encode_frame({"x": [1, 2]}) + encode_frame({"y": None}))
        a.shutdown(socket.SHUT_WR)
        assert read_frame(b, 1024) == {"x": [1, 2]}
        assert read_frame(b, 1024) == {"y": None}
        assert read_frame(b, 1024) is None  # clean EOF
    finally:
        a.close()
        b.close()


def test_read_frame_accepts_file_and_callable():
    data = encode_frame({"k": "v"})
    assert read_frame(io.BytesIO(data), 1024) == {"k": "v"}
    assert read_frame(io.BytesIO(data).read, 1024) == {"k": "v"}


def test_clean_eof_returns_none():
    assert read_frame(io.BytesIO(b""), 1024) is None


@pytest.mark.parametrize("data", [
    b"\x00\x00",                       # EOF inside header
    struct.pack(">I", 10) + b"{}",     # EOF mid-body
    _raw(b"\xff\xfe{}"),               # invalid UTF-8
    _raw(b"{not json"),                # invalid JSON
    _raw(b"[1,2]"),                    # not an object
    _raw(b"\"str\""),                  # not an object
], ids=["short-header", "short-body", "bad-utf8", "bad-json", "array", "string"])
def test_read_frame_rejects(data):
    with pytest.raises(FrameError):
        read_frame(io.BytesIO(data), 1024)


def test_read_frame_rejects_over_max_len():
    with pytest.raises(FrameError):
        read_frame(io.BytesIO(_raw(b"{" + b" " * 99 + b"}")), 100)
    assert read_frame(io.BytesIO(_raw(b"{" + b" " * 98 + b"}")), 100) == {}


def test_read_frame_maps_deep_nesting_to_frame_error(monkeypatch):
    # A parser RecursionError must surface as FrameError. Whether real nesting reaches json's limit depends on
    # the Python version: 3.12/3.13 raise at ~10k levels, 3.14 decodes the 60k levels that fit the 120 KB cap
    # (issue 2026-12-17-car-local-socket-deep-nesting-test-python-bound). So the parser's RecursionError is
    # forced here, and the real-nesting case is the test below.
    # MUTANT (caught): RecursionError dropped from read_frame's except clause.
    def _deep(_text, *a, **k):
        raise RecursionError("maximum recursion depth exceeded while decoding a JSON array")

    monkeypatch.setattr(cls.json, "loads", _deep)
    with pytest.raises(FrameError):
        read_frame(io.BytesIO(_raw(b'{"a":[[[]]]}')), MAX_RESPONSE_BYTES)


def test_read_frame_deep_nesting_never_escapes_as_recursion_error():
    # ~100 KB of nesting fits MAX_RESPONSE_BYTES. On any Python it is either decoded or refused as FrameError;
    # a RecursionError must never reach the caller.
    body = b'{"a":' + b"[" * 50_000 + b"]" * 50_000 + b"}"
    assert len(body) < MAX_RESPONSE_BYTES
    try:
        obj = read_frame(io.BytesIO(_raw(body)), MAX_RESPONSE_BYTES)
    except FrameError:
        return
    assert isinstance(obj, dict) and list(obj) == ["a"]


class _RecordingSource:
    """A source that records every read size and hits EOF after the header."""

    def __init__(self, header: bytes):
        self.header = header
        self.sizes = []

    def read(self, n):
        self.sizes.append(n)
        out, self.header = self.header[:n], self.header[n:]
        return out


def test_length_checked_before_body_is_read():
    src = _RecordingSource(struct.pack(">I", 0xFFFFFFFF))  # 4 GB length
    with pytest.raises(FrameError):
        read_frame(src, MAX_REQUEST_BYTES)
    assert set(src.sizes) == {4}


# ---------------------------------------------------------------------------
# Request topic
# ---------------------------------------------------------------------------

def test_parse_request_topic_ok():
    assert parse_request_topic(TOPIC) == ("VIN123", "exec-1")


@pytest.mark.parametrize("topic", [
    "cms/commands/things/+/executions/exec-1/sovd/request",
    "cms/commands/things/VIN123/executions/+/sovd/request",
    "cms/commands/things/VIN123/executions/#",
    "cms/commands/things/VIN123/executions/a#/sovd/request",
    "cms/commands/things//executions/exec-1/sovd/request",
    "cms/commands/things/VIN123/executions//sovd/request",
    "cms/commands/things/VIN123/executions/exec-1/sovd/response",
    "cms/commands/things/VIN123/executions/exec-1/sovd/request/extra",
    "/cms/commands/things/VIN123/executions/exec-1/sovd/request",
    "cms/commands/VIN123/request",
    "cms/commands/things/VIN123/executions/e/xxx/request",
    "cms/commands/things/VIN123/yyy/e/sovd/request",
    "",
    None,
])
def test_parse_request_topic_rejects(topic):
    with pytest.raises(FrameError):
        parse_request_topic(topic)


# ---------------------------------------------------------------------------
# Service → bridge
# ---------------------------------------------------------------------------

def test_make_progress_and_response_keys():
    p = make_progress("c1", {"status": "IN_PROGRESS"})
    r = make_response("c1", {"status": "SUCCEEDED"})
    assert set(p) == {"type", "correlation_id", "payload"}
    assert set(r) == {"type", "correlation_id", "payload"}
    assert (p["type"], r["type"]) == ("sovd_progress", "sovd_response")


def test_answers_never_accept_a_topic():
    for builder in (make_progress, make_response):
        with pytest.raises(TypeError):
            builder("c1", {"s": 1}, topic="evil/topic")
        out = builder("c1", {"s": 1})
        assert set(out) == {"type", "correlation_id", "payload"}


def test_make_response_enforces_cap():
    overhead = len(json.dumps(make_response("c1", {"d": ""}), separators=(",", ":")).encode())
    fits = "a" * (MAX_RESPONSE_BYTES - overhead)
    assert make_response("c1", {"d": fits})["payload"]["d"] == fits
    with pytest.raises(FrameError):
        make_response("c1", {"d": fits + "a"})


# ---------------------------------------------------------------------------
# bind_server
# ---------------------------------------------------------------------------

def test_bind_server_mode_0600_and_listens(short_dir):
    path = os.path.join(short_dir, "s.sock")
    srv = bind_server(path, allowed_dir=short_dir)
    try:
        st = os.stat(path)
        assert stat.S_ISSOCK(st.st_mode)
        assert stat.S_IMODE(st.st_mode) == 0o600
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.connect(path)
        c.close()
    finally:
        srv.close()


def test_bind_server_restores_umask(short_dir):
    before = os.umask(0o022)
    os.umask(before)
    srv = bind_server(os.path.join(short_dir, "s.sock"), allowed_dir=short_dir)
    srv.close()
    after = os.umask(before)
    os.umask(after)
    assert after == before


def test_bind_server_refuses_outside_default_dir(short_dir):
    with pytest.raises(ValueError):
        bind_server(os.path.join(short_dir, "s.sock"))
    with pytest.raises(ValueError):
        bind_server(os.path.join(short_dir, "..", "s.sock"), allowed_dir=short_dir)
    with pytest.raises(ValueError):
        bind_server("/run/cms-car-local-evil/sovd.sock")
    assert set(os.listdir(short_dir)) == set()


def test_bind_server_refuses_abstract_address(short_dir):
    with pytest.raises(ValueError):
        bind_server("\0cms-car-local", allowed_dir=short_dir)


def test_bind_server_unlinks_stale_socket(short_dir):
    path = os.path.join(short_dir, "s.sock")
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(path)
    stale.close()  # leaves the socket file behind
    srv = bind_server(path, allowed_dir=short_dir)
    srv.close()
    assert stat.S_ISSOCK(os.stat(path).st_mode)


def test_bind_server_never_removes_regular_file(short_dir):
    path = os.path.join(short_dir, "s.sock")
    with open(path, "w") as f:
        f.write("keep")
    with pytest.raises(ValueError):
        bind_server(path, allowed_dir=short_dir)
    with open(path) as f:
        assert f.read() == "keep"


# ---------------------------------------------------------------------------
# serve_one
# ---------------------------------------------------------------------------

def _drain(sock):
    frames = []
    while True:
        f = read_frame(sock, MAX_RESPONSE_BYTES)
        if f is None:
            return frames
        frames.append(f)


def _serve(handler, client_bytes, short_dir):
    path = os.path.join(short_dir, "s.sock")
    srv = bind_server(path, allowed_dir=short_dir)
    errors = []

    def run():
        conn, _ = srv.accept()
        try:
            serve_one(conn, handler)
        except BaseException as exc:  # noqa: BLE001 — surfaced to the test
            errors.append(exc)

    t = threading.Thread(target=run)
    t.start()
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.settimeout(5)
    c.connect(path)
    # The server may close the connection on a bad frame before the client finishes; that is expected.
    try:
        c.sendall(client_bytes)
        c.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    try:
        frames = _drain(c)
    except OSError:
        frames = []
    c.close()
    t.join(5)
    srv.close()
    assert not t.is_alive()
    return frames, errors


def test_serve_one_calls_handler_and_emits(short_dir):
    calls = []

    def handler(thing, execution_id, payload, emit):
        calls.append((thing, execution_id, payload))
        emit("progress", payload["correlation_id"], {"status": "IN_PROGRESS"})
        emit("response", payload["correlation_id"], {"status": "SUCCEEDED"})

    req2 = _request(topic="cms/commands/things/VIN9/executions/e2/sovd/request",
                    payload={"correlation_id": "c2"})
    frames, errors = _serve(handler, encode_frame(_request()) + encode_frame(req2), short_dir)
    assert errors == []
    assert calls == [("VIN123", "exec-1", {"correlation_id": "c1", "op": "read_dtcs"}),
                     ("VIN9", "e2", {"correlation_id": "c2"})]
    assert [f["type"] for f in frames] == ["sovd_progress", "sovd_response"] * 2
    assert {k for f in frames for k in f} == {"type", "correlation_id", "payload"}


def test_serve_one_rejects_oversize_request(short_dir):
    calls = []
    big = _request(payload={"correlation_id": "c1", "pad": "a" * MAX_REQUEST_BYTES})
    frames, errors = _serve(lambda *a: calls.append(a), encode_frame(big), short_dir)
    assert (calls, frames, errors) == ([], [], [])


@pytest.mark.parametrize("bad", [
    {"type": "sovd_response", "topic": TOPIC, "payload": {}},
    {"type": "sovd_request", "topic": TOPIC},
    {"type": "sovd_request", "topic": TOPIC, "payload": []},
    {"type": "sovd_request", "topic": TOPIC, "payload": {}, "extra": 1},
    {"type": "sovd_request", "topic": "cms/commands/things/+/executions/e/sovd/request", "payload": {}},
])
def test_serve_one_closes_on_bad_request_without_raising(short_dir, bad):
    calls = []
    frames, errors = _serve(lambda *a: calls.append(a),
                            encode_frame(bad) + encode_frame(_request()), short_dir)
    # The bad frame closes the connection; the good one after it is never handled.
    assert (calls, frames, errors) == ([], [], [])


def test_serve_one_closes_on_oversize_response(short_dir):
    def handler(thing, execution_id, payload, emit):
        emit("response", "c1", {"d": "a" * MAX_RESPONSE_BYTES})

    frames, errors = _serve(handler, encode_frame(_request()), short_dir)
    assert (frames, errors) == ([], [])


def test_serve_one_emit_rejects_unknown_kind(short_dir):
    def handler(thing, execution_id, payload, emit):
        emit("publish", "c1", {"topic": "x"})

    frames, errors = _serve(handler, encode_frame(_request()), short_dir)
    assert (frames, errors) == ([], [])


def test_module_has_no_aws_imports():
    src = open(cls.__file__).read()
    assert "boto" not in src
