"""Tests for services/simulation/obd_responder.py, the simulated 29-bit OBD-II engine ECU.

Spec: .kiro/specs/2026-12-02-fwe-edge-interfaces/ (D2; tasks T1.3, T2.2 module part).

Offline: fake buses and a fake ISO-TP stack; the real DBC (can/cms-fleet.dbc) decodes the frames.
Checks: the ECU's CAN IDs are disjoint from every UDS ECU of the sidecar (_SIDECAR_ECU_MAP, read
with ast); values come from a fresh frame, else the parked state; mode 03 reads the fault list per
request; the functional listener handles single frames only and never the 11-bit 0x7DF probe; a
crash restarts the serve loop.

    python3 -m pytest services/simulation/tests/test_obd_responder.py -v
"""
from __future__ import annotations

import ast
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

_SIM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SIM))

import cantools  # noqa: E402

import obd_pids  # noqa: E402
import obd_responder as r  # noqa: E402

_DB = cantools.database.load_file(str(_SIM / "can" / "cms-fleet.dbc"))


@dataclass
class Msg:
    arbitration_id: int
    data: bytes
    is_extended_id: bool


class FakeBus:
    def __init__(self, msgs=()):
        self.msgs = list(msgs)
        self.filters = None
        self.shut = False

    def recv(self, timeout=None):
        return self.msgs.pop(0) if self.msgs else None

    def shutdown(self):
        self.shut = True


class FakeStack:
    def __init__(self, requests=()):
        self.requests = list(requests)
        self.sent: list[bytes] = []
        self.started = False

    def start(self):
        self.started = True

    def stop(self):
        pass

    def available(self):
        return bool(self.requests)

    def recv(self):
        return self.requests.pop(0) if self.requests else None

    def send(self, data):
        self.sent.append(bytes(data))


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _responder(powertrain="ice", faults=(), parked=None, clock=None):
    return r.OBDResponder("vcan0", powertrain, lambda: list(faults), lambda: dict(parked or {}),
                          db=_DB, clock=clock or Clock())


def _frame(msg_name: str, **signals) -> tuple[int, bytes]:
    m = _DB.get_message_by_name(msg_name)
    values = {s.name: 0 for s in m.signals}
    values.update(signals)
    return m.frame_id, m.encode(values, strict=False)


def _sidecar_ecu_ids() -> set[int]:
    tree = ast.parse((_SIM / "realtime_telemetry_simulator.py").read_text())
    for node in ast.walk(tree):
        target = getattr(node, "target", None) or (node.targets[0] if isinstance(node, ast.Assign) else None)
        if isinstance(target, ast.Name) and target.id == "_SIDECAR_ECU_MAP":
            ecus = ast.literal_eval(node.value)
            return {v for e in ecus.values() for v in (e["req_id"], e["resp_id"])}
    raise AssertionError("_SIDECAR_ECU_MAP not found")


def _parse_map_ids() -> set[int]:
    """IDs uds_dtc_responder._parse_map gives ECU1-ECU9 in its short form (no req/resp in the map)."""
    import uds_dtc_responder
    ecus = uds_dtc_responder._parse_map('{' + ",".join(f'"ECU{n}":["P0001"]' for n in range(1, 10)) + '}')
    return {v for e in ecus.values() for v in (e.req_id, e.resp_id)}


class TestAddressing:
    def test_ids_are_29_bit_obd_ids(self):
        assert (r.FUNCTIONAL_ID, r.PHYSICAL_ID, r.RESPONSE_ID) == (0x18DB33F1, 0x18DA10F1, 0x18DAF110)

    def test_no_id_shared_with_a_uds_ecu(self):
        ids = _sidecar_ecu_ids()
        assert len(ids) == 18
        assert not ids & {r.FUNCTIONAL_ID, r.PHYSICAL_ID, r.RESPONSE_ID}

    def test_no_id_shared_with_the_uds_responders_short_form(self):
        ids = _parse_map_ids()
        assert len(ids) == 18
        assert not ids & {r.FUNCTIONAL_ID, r.PHYSICAL_ID, r.RESPONSE_ID}

    def test_real_isotp_stack_is_29_bit_rx_physical_tx_response(self):
        """_make_stack without a factory: the property that lets FWE's flow control and physical
        requests reach this ECU (review cycle 1: every other test injects a fake stack)."""
        import can
        bus = can.Bus(interface="virtual", channel="obd-test", receive_own_messages=False)
        try:
            stack = _responder()._make_stack(bus)
            addr = stack.address
            assert addr.is_rx_29bits() and addr.is_tx_29bits()
            assert addr.get_rx_arbitration_id() == 0x18DA10F1
            assert addr.get_tx_arbitration_id() == 0x18DAF110
        finally:
            bus.shutdown()

    def test_stack_bus_takes_only_frames_for_this_ecu(self):
        assert r.OBDResponder._stack_filters() == [{"can_id": 0x18DA10F1, "can_mask": 0x1FFFFFFF, "extended": True}]

    def test_response_id_is_the_tx_fwe_derives_from_the_rx(self):
        """FWE: tx = ((rx & 0xFF) << 8) | 0x18DA00F1 (OBDOverCANModule::getTxIDByRxID)."""
        assert ((r.RESPONSE_ID & 0xFF) << 8) | 0x18DA00F1 == r.PHYSICAL_ID

    def test_listener_filters_take_the_functional_id_and_the_source_frames(self):
        f = _responder()._filters()
        assert f[0] == {"can_id": 0x18DB33F1, "can_mask": 0x1FFFFFFF, "extended": True}
        # 0x1BB: POWERTRAIN (443), the source of PIDs 0F and 11.
        assert {x["can_id"] for x in f[1:]} == {0x100, 0x101, 0x150, 0x151, 0x1A3, 0x1BB}
        assert all(x["extended"] is False for x in f[1:])
        assert 0x7DF not in {x["can_id"] for x in f}


class TestValues:
    def test_fresh_frame_wins(self):
        clock = Clock()
        e = _responder(clock=clock, parked={("ECM_Engine_1", "VehicleSpeed"): 0.0})
        e.on_frame(*_frame("ECM_Engine_1", VehicleSpeed=60.0))
        clock.t += 4.9
        assert e.obd_value(0x0D) == pytest.approx(96.56, abs=0.02)

    def test_stale_frame_falls_back_to_parked_state(self):
        clock = Clock()
        e = _responder(clock=clock, parked={("ECM_Engine_1", "VehicleSpeed"): 0.0})
        e.on_frame(*_frame("ECM_Engine_1", VehicleSpeed=60.0))
        clock.t += 5.1
        assert e.obd_value(0x0D) == 0.0

    def test_no_frame_and_no_parked_value_means_no_value(self):
        assert _responder().obd_value(0x0C) is None

    def test_parked_values_are_in_dbc_units(self):
        e = _responder(parked={("ECM_Engine_2", "CoolantTemp"): 212.0})
        assert e.obd_value(0x05) == pytest.approx(100.0)

    def test_malformed_frame_falls_back(self):
        e = _responder(parked={("ECM_Engine_1", "VehicleSpeed"): 10.0})
        e.on_frame(0x100, b"\x01")
        assert e.obd_value(0x0D) == pytest.approx(16.09, abs=0.01)


class TestRequests:
    def test_mode01_answer_uses_frame_values(self):
        e = _responder()
        e.on_frame(*_frame("ECM_Engine_1", VehicleSpeed=30.0, EngineRPM=2000))
        out = e.handle_request(bytes([0x01, 0x0C, 0x0D]))
        assert out == bytes([0x41, 0x0C]) + obd_pids.encode_pid(0x0C, 2000) + bytes([0x0D]) + obd_pids.encode_pid(0x0D, 30 * 1.609344)

    def test_ev_has_no_engine_answer(self):
        e = _responder("ev", parked={("ECM_Engine_1", "EngineRPM"): 0.0})
        assert e.handle_request(bytes([0x01, 0x0C])) is None

    def test_mode03_reads_faults_on_every_request(self):
        faults: list[str] = []
        e = r.OBDResponder("vcan0", "ice", lambda: list(faults), dict, db=_DB)
        assert e.handle_request(b"\x03") == bytes([0x43, 0])
        faults.append("P0562")
        assert e.handle_request(b"\x03") == bytes([0x43, 1]) + obd_pids.encode_dtc("P0562")

    @pytest.mark.parametrize("payload", [b"", b"\x02\x0c", b"\x07", b"\x01", b"\x03\x00", b"\x22\xf1\x90"])
    def test_other_requests_get_no_answer(self, payload):
        assert _responder(parked={("ECM_Engine_1", "EngineRPM"): 1.0}).handle_request(payload) is None

    @pytest.mark.parametrize("data,expected", [
        (bytes([0x02, 0x01, 0x0D, 0, 0, 0, 0, 0]), b"\x01\x0d"),
        (bytes([0x01, 0x03, 0, 0, 0, 0, 0, 0]), b"\x03"),
        (bytes([0x10, 0x08, 0x01, 0x0D]), None),   # first frame of a multi-frame message
        (bytes([0x30, 0, 0]), None),               # flow control
        (bytes([0x00]), None),
        (bytes([0x05, 0x01]), None),               # length longer than the frame
    ])
    def test_single_frame_parsing(self, data, expected):
        assert r.OBDResponder.single_frame_payload(data) == expected


class TestServeLoop:
    def test_functional_request_is_answered_on_the_stack(self):
        e = _responder(parked={("ECM_Engine_1", "VehicleSpeed"): 0.0})
        bus = FakeBus([Msg(0x18DB33F1, bytes([0x02, 0x01, 0x0D, 0, 0, 0, 0, 0]), True)])
        stack = FakeStack()
        e.serve_once(bus, stack)
        assert stack.sent == [bytes([0x41, 0x0D, 0x00])]

    def test_11_bit_probe_is_ignored(self):
        e = _responder(parked={("ECM_Engine_1", "VehicleSpeed"): 0.0})
        bus = FakeBus([Msg(0x7DF, bytes([0x02, 0x01, 0x00, 0, 0, 0, 0, 0]), False)])
        stack = FakeStack()
        e.serve_once(bus, stack)
        assert stack.sent == []

    def test_source_frames_are_cached(self):
        e = _responder()
        fid, data = _frame("ECM_Engine_1", VehicleSpeed=10.0)
        e.serve_once(FakeBus([Msg(fid, data, False)]), FakeStack())
        assert e.obd_value(0x0D) == pytest.approx(16.09, abs=0.02)

    def test_physical_request_is_answered(self):
        e = _responder()
        stack = FakeStack([b"\x03"])
        e.serve_once(FakeBus(), stack)
        assert stack.sent == [bytes([0x43, 0])]

    def test_loop_restarts_after_a_failure(self):
        calls = {"bus": 0}

        def bus_factory(_filters):
            calls["bus"] += 1
            if calls["bus"] == 1:
                raise OSError("no such device")
            return FakeBus()

        e = r.OBDResponder("vcan0", "ice", list, dict, db=_DB, bus_factory=bus_factory,
                           stack_factory=lambda _b: FakeStack())
        e.start()
        try:
            deadline = time.monotonic() + 5
            while calls["bus"] < 3 and time.monotonic() < deadline:
                time.sleep(0.05)
        finally:
            e.stop()
        assert calls["bus"] >= 3, calls  # first attempt failed, second built both buses

    def test_run_builds_the_listener_and_a_stack_bus_with_its_own_filters(self):
        seen: list = []

        def bus_factory(filters):
            seen.append(filters)
            return FakeBus()

        e = r.OBDResponder("vcan0", "ice", list, dict, db=_DB, bus_factory=bus_factory,
                           stack_factory=lambda _b: FakeStack())
        e.start()
        try:
            deadline = time.monotonic() + 3
            while len(seen) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            e.stop()
        assert seen[0] == e._filters()
        assert seen[1] == r.OBDResponder._stack_filters()

    def test_buses_are_closed_before_the_backoff_wait(self):
        built: list[FakeBus] = []
        state = {"n": 0}

        def bus_factory(_filters):
            state["n"] += 1
            b = FakeBus()
            built.append(b)
            return b

        def stack_factory(_bus):
            raise OSError("ISO-TP module missing")

        e = r.OBDResponder("vcan0", "ice", list, dict, db=_DB, bus_factory=bus_factory, stack_factory=stack_factory)
        e.start()
        try:
            deadline = time.monotonic() + 3
            while len(built) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.1)  # inside the 1 s backoff wait
            assert len(built) == 2 and all(b.shut for b in built), [b.shut for b in built]
        finally:
            e.stop()

    def test_stop_ends_the_thread(self):
        e = r.OBDResponder("vcan0", "ice", list, dict, db=_DB, bus_factory=lambda _f: FakeBus(),
                           stack_factory=lambda _b: FakeStack())
        e.start()
        thread = e._thread
        e.stop()
        # This responder's own thread: other suites' threads may share the name.
        assert thread is not None and not thread.is_alive()

    def test_unknown_powertrain_is_refused(self):
        with pytest.raises(ValueError):
            r.OBDResponder("vcan0", "steam", list, dict, db=_DB)


class TestSupportBitmapsMatchAnswers:
    """The ECU advertises exactly what it answers (spec 2026-12-07-vss-6-1-signal-alignment D9
    "Unsupported PIDs"; task D1.4). FWE requests only the PIDs a support bitmap lists, so a bit for a
    PID with no answer makes FWE poll it for nothing, and a missing bit hides a PID it could read.

    "Answered" is found by asking the responder for every data PID 0x01-0xFF one at a time, with a
    parked value for every source signal, so the check doesn't reuse obd_pids.supported_pids."""

    @staticmethod
    def _all_parked() -> dict:
        return {spec.source: 50.0 for spec in obd_pids.PIDS.values()}

    def _answered(self, e) -> set[int]:
        out = set()
        for pid in range(0x01, 0x100):
            if pid in obd_pids.SUPPORT_PIDS:
                continue
            ans = e.handle_request(bytes([0x01, pid]))
            if ans is not None:
                assert ans[:2] == bytes([0x41, pid]), hex(pid)
                out.add(pid)
        return out

    @pytest.mark.parametrize("powertrain", ["ev", "ice", "hybrid"])
    def test_every_support_pid_sets_exactly_the_answered_bits(self, powertrain):
        e = _responder(powertrain, parked=self._all_parked())
        answered = self._answered(e)
        assert answered, powertrain
        advertised: set[int] = set()
        chained_to = 0x00  # FWE walks the chain from 0x00, always answered
        for base in obd_pids.SUPPORT_PIDS:
            ans = e.handle_request(bytes([0x01, base]))
            in_range = {p for p in answered if base < p < base + 0x20}
            higher = any(p > base + 0x20 for p in answered)
            if ans is None:
                assert base != 0x00, "support PID 0x00 is always answered"
                assert not in_range and not higher, (powertrain, hex(base))
                assert chained_to < base, f"{powertrain}: {base:#04x} chained to but not answered"
                continue
            assert ans[:2] == bytes([0x41, base]) and len(ans) == 6, (powertrain, hex(base))
            word = int.from_bytes(ans[2:6], "big")
            bits = {base + 1 + i for i in range(32) if word & (1 << (31 - i))}
            data_bits = bits - {base + 0x20}
            assert data_bits == in_range, (powertrain, hex(base), sorted(map(hex, data_bits ^ in_range)))
            # The last bit names the next support PID: set only when a higher PID is answered.
            assert ((base + 0x20) in bits) == higher, (powertrain, hex(base))
            if base + 0x20 in bits:
                chained_to = base + 0x20
            advertised |= data_bits
        assert advertised == answered, powertrain
