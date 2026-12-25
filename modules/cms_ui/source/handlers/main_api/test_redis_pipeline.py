"""redis_pipeline: many commands on one connection, replies parsed by RESP length.

issues/2026-10-07-fleet-map-locations-route-times-out

``FakeRedis`` is a real TCP server on 127.0.0.1 speaking RESP2 (EXISTS, HMGET,
HGETALL, GEOSEARCH, PING), so these tests exercise actual sockets, partial
reads and connection counts rather than a mocked client. Other test modules
import it from here.
"""

from __future__ import annotations

import os
import socket
import socketserver
import sys
import threading
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

import redis_pipeline  # noqa: E402
from redis_pipeline import RedisPipelineError  # noqa: E402


def _bulk(s):
    if s is None:
        return b"$-1\r\n"
    b = s.encode("utf-8")
    return b"$%d\r\n%s\r\n" % (len(b), b)


class FakeRedis:
    """Threaded RESP2 server over a dict of hashes.

    ``hashes``: {key: {field: value}}. Counters: ``connections`` accepted and
    ``commands`` received by name. ``error_on`` makes that command reply
    ``-ERR``; ``close_after`` closes a connection after that many replies;
    ``trickle`` sends replies one byte at a time (forces partial reads).
    """

    def __init__(self, hashes=None, *, error_on=None, close_after=None, trickle=False):
        self.hashes = hashes or {}
        self.error_on = error_on
        self.close_after = close_after
        self.trickle = trickle
        self.connections = 0
        self.commands = {}
        self._lock = threading.Lock()
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                with outer._lock:
                    outer.connections += 1
                buf = b""
                pos = 0
                sent = 0
                while True:
                    try:
                        cmd, new_pos = redis_pipeline.parse_reply(buf, pos)
                    except redis_pipeline._Incomplete:
                        try:
                            data = self.request.recv(65536)
                        except OSError:
                            return
                        if not data:
                            return
                        buf += data
                        continue
                    pos = new_pos
                    reply = outer._reply(cmd)
                    if outer.trickle:
                        for i in range(len(reply)):
                            self.request.sendall(reply[i:i + 1])
                    else:
                        self.request.sendall(reply)
                    sent += 1
                    if outer.close_after is not None and sent >= outer.close_after:
                        return

        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.host, self.port = self._server.server_address
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()

    def _reply(self, cmd):
        name = str(cmd[0]).upper()
        with self._lock:
            self.commands[name] = self.commands.get(name, 0) + 1
        if self.error_on == name:
            return b"-ERR injected\r\n"
        if name == "PING":
            return b"+PONG\r\n"
        if name == "EXISTS":
            return b":%d\r\n" % sum(1 for k in cmd[1:] if k in self.hashes)
        if name == "HMGET":
            h = self.hashes.get(cmd[1], {})
            return b"*%d\r\n" % (len(cmd) - 2) + b"".join(_bulk(h.get(f)) for f in cmd[2:])
        if name == "HGETALL":
            h = self.hashes.get(cmd[1], {})
            return b"*%d\r\n" % (2 * len(h)) + b"".join(_bulk(k) + _bulk(v) for k, v in h.items())
        if name == "GEOSEARCH":
            return b"*0\r\n"
        return b"-ERR unknown command\r\n"


class TestPipeline(unittest.TestCase):
    def test_replies_in_order_across_chunks_on_one_connection(self):
        hashes = {f"vehicle:V{i}:meta": {"lastSeenAt": str(1000 + i)} for i in range(0, 25, 2)}
        with FakeRedis(hashes) as srv:
            cmds = [("EXISTS", f"vehicle:V{i}:meta") for i in range(25)]
            out = redis_pipeline.pipeline(srv.host, srv.port, cmds, chunk=4)
            self.assertEqual(out, [1 if i % 2 == 0 else 0 for i in range(25)])
            self.assertEqual(srv.connections, 1)
            self.assertEqual(srv.commands, {"EXISTS": 25})

    def test_partial_reads_and_crlf_inside_bulk_string(self):
        # A value containing CRLF must be read by its declared length, not split.
        hashes = {"vehicle:A:meta": {"note": "line1\r\nline2", "lastSeenAt": "5"}}
        with FakeRedis(hashes, trickle=True) as srv:
            out = redis_pipeline.pipeline(
                srv.host, srv.port,
                [("HMGET", "vehicle:A:meta", "note", "missing", "lastSeenAt"), ("EXISTS", "vehicle:A:meta")])
            self.assertEqual(out, [["line1\r\nline2", None, "5"], 1])

    def test_empty_command_list_opens_no_connection(self):
        with FakeRedis() as srv:
            self.assertEqual(redis_pipeline.pipeline(srv.host, srv.port, []), [])
            self.assertEqual(srv.connections, 0)

    def test_server_closing_early_raises(self):
        with FakeRedis({}, close_after=3) as srv:
            with self.assertRaises(RedisPipelineError):
                redis_pipeline.pipeline(srv.host, srv.port, [("EXISTS", f"k{i}") for i in range(10)])

    def test_connect_refused_raises(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        with self.assertRaises(RedisPipelineError):
            redis_pipeline.pipeline("127.0.0.1", port, [("PING",)], timeout=0.5)

    def test_encode_uses_byte_lengths(self):
        self.assertEqual(redis_pipeline.encode_command(["SET", "é"]), b"*2\r\n$3\r\nSET\r\n$2\r\n\xc3\xa9\r\n")

    def test_bulk_string_longer_than_declared_raises(self):
        # Security review S1: "$5" followed by "hello!!" is malformed, not "hello". No
        # trailing CRLF, so only the bulk-terminator check (not the trailing-bytes check) sees it.
        with _RawReply(b"$5\r\nhello!!") as srv:
            with self.assertRaises(RedisPipelineError):
                redis_pipeline.pipeline(srv.host, srv.port, [("PING",)])

    def test_deeply_nested_reply_raises_a_pipeline_error_not_recursion(self):
        # Security review S2: a hostile reply cannot drive the parser into RecursionError.
        with _RawReply(b"*1\r\n" * 50 + b":1\r\n") as srv:
            with self.assertRaises(RedisPipelineError):
                redis_pipeline.pipeline(srv.host, srv.port, [("PING",)])

    def test_two_level_nesting_is_accepted(self):
        with _RawReply(b"*1\r\n*2\r\n$1\r\nA\r\n*2\r\n$1\r\n1\r\n$1\r\n2\r\n") as srv:
            self.assertEqual(redis_pipeline.pipeline(srv.host, srv.port, [("PING",)]), [[["A", ["1", "2"]]]])


class _RawReply(FakeRedis):
    """Answers every command with the same raw bytes."""

    def __init__(self, raw):
        super().__init__()
        self.raw = raw

    def _reply(self, cmd):
        return self.raw


class TestKeysWithMeta(unittest.TestCase):
    def test_returns_exactly_the_ids_whose_meta_exists(self):
        hashes = {"vehicle:B:meta": {"x": "1"}, "vehicle:D:meta": {"x": "1"}, "vehicle:Z:signals": {"1": "2"}}
        with FakeRedis(hashes) as srv:
            got = redis_pipeline.keys_with_meta(srv.host, srv.port, ["A", "B", "", "C", "D", "Z"])
            self.assertEqual(got, {"B", "D"})
            self.assertEqual(srv.connections, 1)

    def test_error_reply_raises_rather_than_reading_as_absent(self):
        with FakeRedis({"vehicle:B:meta": {"x": "1"}}, error_on="EXISTS") as srv:
            with self.assertRaises(RedisPipelineError):
                redis_pipeline.keys_with_meta(srv.host, srv.port, ["A", "B"])


class TestMetaFields(unittest.TestCase):
    def test_absent_fields_and_keys_are_omitted(self):
        hashes = {"vehicle:A:meta": {"lastSeenAt": "9", "other": "x"}}
        with FakeRedis(hashes) as srv:
            got = redis_pipeline.meta_fields(srv.host, srv.port, ["A", "B"], ["lastConnectedAt", "lastSeenAt"])
            self.assertEqual(got, {"A": {"lastSeenAt": "9"}, "B": {}})
            self.assertEqual(srv.connections, 1)

    def test_error_reply_raises(self):
        with FakeRedis({}, error_on="HMGET") as srv:
            with self.assertRaises(RedisPipelineError):
                redis_pipeline.meta_fields(srv.host, srv.port, ["A"], ["lastSeenAt"])


if __name__ == "__main__":
    unittest.main()
