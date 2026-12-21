# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Body-ECU command responder (spec 2026-12-10-one-cloud-connection-per-car D3, task T4.1).

Frames follow FWE v1.3.5 `CanCommandDispatcher` (F3): network byte order, request =
command ID NUL | u64 issued ms | u64 timeout ms | argument; response = command ID NUL | u8 status |
u32 reason | text NUL. Uses python-can's `virtual` interface or a fake bus (no vcan here).

Run: python -m pytest -q services/simulation/tests/test_body_ecu_responder.py
"""
import os
import struct
import sys
import time
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import can
import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.abspath(os.path.join(_SIM_DIR, '..', '..'))
for _p in (_SIM_DIR, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault('AWS_DEFAULT_REGION', 'us-west-2')

import body_ecu_responder as ber  # noqa: E402
import realtime_telemetry_simulator as rts  # noqa: E402
from services._shared import body_command_map  # noqa: E402

ROWS = {r.name: r for r in body_command_map.load()}
NOW_MS = 1_765_000_000_000
CID = 'abcdef123456'  # 12 characters, like commands_lambda's command IDs (F6)


def request(cid=CID, issued=NOW_MS - 100, timeout=10_000, arg=b'\x01'):
    return cid.encode() + b'\x00' + struct.pack('>QQ', issued, timeout) + arg


def parse_response(data):
    nul = data.index(b'\x00')
    status, reason = struct.unpack_from('>BI', data, nul + 1)
    rest = data[nul + 6:]
    assert rest.endswith(b'\x00')
    return data[:nul].decode(), status, reason, rest[:-1]


def msg(can_id, data, extended=False):
    return can.Message(arbitration_id=can_id, data=data, is_fd=True, is_extended_id=extended)


class FakeBus:
    def __init__(self):
        self.sent = []

    def send(self, m):
        self.sent.append(m)

    def recv(self, timeout=None):
        time.sleep(0.01)
        return None

    def shutdown(self):
        pass


def make_sim():
    with patch('realtime_telemetry_simulator._spawn_uds_responder'):
        sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.mode = 'can'
    sim.vehicle_states = {}
    sim.presence_loops = {}
    sim._new_vehicle_state = lambda: rts.VehicleState()
    return sim


def make_responder(apply=None, sim=None, vid='VEH-1'):
    bus = FakeBus()
    if apply is None:
        sim = sim or make_sim()
        apply = ber.simulator_apply(sim, vid)
    r = ber.BodyEcuResponder('vcan0', apply, clock_ms=lambda: NOW_MS, bus_factory=lambda **kw: bus)
    return r, bus, sim


# -- MUST 1: decode, bounds, malformed frames ---------------------------------

def test_decode_reads_network_byte_order():
    data = request(issued=0x0102030405060708, timeout=0x1122334455667788, arg=struct.pack('>i', 3600))
    req = ber.decode_request(data, ROWS['request_stored_data_upload'])
    assert (req.command_id, req.issued_ms, req.timeout_ms, req.argument) == (
        CID, 0x0102030405060708, 0x1122334455667788, 3600)


def test_decode_allows_canfd_padding():
    data = request() + b'\x00\x00'  # 30 bytes padded to the 32-byte DLC
    assert ber.decode_request(data, ROWS['lock_trunk']).argument == 1


@pytest.mark.parametrize('name, arg', [('lock_trunk', b'\x01'), ('request_stored_data_upload', struct.pack('>i', 60))])
def test_every_truncation_is_dropped_without_raising(name, arg):
    row = ROWS[name]
    full = request(arg=arg)
    r, bus, _ = make_responder()
    for n in range(len(full)):
        assert r.handle(msg(row.can_request_id, full[:n])) is None, n
    assert bus.sent == []


def test_argument_shorter_than_type_width_is_dropped():
    row = ROWS['request_stored_data_upload']
    r, bus, _ = make_responder()
    assert r.handle(msg(row.can_request_id, request(arg=b'\x00\x3c'))) is None
    assert bus.sent == []


def test_oversized_non_nul_and_unknown_id_frames_dropped():
    r, bus, _ = make_responder()
    trunk = ROWS['lock_trunk'].can_request_id
    oversized = SimpleNamespace(arbitration_id=trunk, data=request() + b'\x00' * 40, is_extended_id=False)
    assert r.handle(oversized) is None
    assert r.handle(msg(trunk, b'A' * 40)) is None
    assert r.handle(msg(trunk, b'\x00' + request()[13:])) is None  # empty command id
    assert r.handle(msg(0x123, request())) is None
    assert r.handle(msg(trunk, request(), extended=True)) is None
    assert bus.sent == []


# -- MUST 2: timeouts -------------------------------------------------------

@pytest.mark.parametrize('issued, timeout', [
    (NOW_MS, 0), (NOW_MS + 60_000, 0),  # future issue time: only the timeout == 0 rule drops it
    (NOW_MS - 10_001, 10_000), (NOW_MS - 10_000, 10_000)])
def test_zero_and_expired_timeouts_dropped(issued, timeout):
    r, bus, _ = make_responder()
    assert r.handle(msg(ROWS['lock_trunk'].can_request_id, request(issued=issued, timeout=timeout))) is None
    assert bus.sent == []


def test_unexpired_request_answered():
    r, bus, _ = make_responder()
    r.handle(msg(ROWS['lock_trunk'].can_request_id, request(issued=NOW_MS - 9_999, timeout=10_000)))
    assert len(bus.sent) == 1


# -- MUST 3: routing, apply path, response format ---------------------------

def test_trunk_row_applies_through_apply_command_and_answers_on_response_id():
    r, bus, sim = make_responder()
    row = ROWS['lock_trunk']
    assert row.aliases == ('trunk_lock',)
    r.handle(msg(row.can_request_id, request(arg=b'\x01')))
    assert sim.vehicle_states['VEH-1'].trunk_locked is True
    sent = bus.sent[0]
    assert (sent.arbitration_id, sent.is_fd, sent.is_extended_id) == (row.can_response_id, True, False)
    assert parse_response(bytes(sent.data)) == (CID, ber.STATUS_SUCCEEDED, 0, b'')


def test_every_row_answers_on_its_own_response_id():
    r, bus, sim = make_responder()
    upload = ROWS['request_stored_data_upload']
    for row in ROWS.values():
        arg = struct.pack('>i', 60) if row is upload else b'\x00'
        r.handle(msg(row.can_request_id, request(cid=row.name[:12], arg=arg)))
    assert {(m.arbitration_id, parse_response(bytes(m.data))[0]) for m in bus.sent} == {
        (row.can_response_id, row.name[:12]) for row in ROWS.values()}


def test_remote_start_couples_engine_and_unlock_clears():
    r, bus, sim = make_responder()
    r.handle(msg(ROWS['remote_start'].can_request_id, request(arg=b'\x01')))
    r.handle(msg(ROWS['lock_all_doors'].can_request_id, request(arg=b'\x00')))
    vs = sim.vehicle_states['VEH-1']
    assert (vs.remote_start_active, vs.engine_on, vs.doors_locked) == (True, True, False)


def test_upload_goes_through_request_stored_data_upload():
    sim = make_sim()
    pl = rts.PresenceLoop.__new__(rts.PresenceLoop)
    pl._monotonic_clock = lambda: 1000.0
    pl._upload_hold_until = 0.0
    sim.presence_loops['VEH-1'] = pl
    r, bus, _ = make_responder(sim=sim)
    with patch.dict(os.environ):
        os.environ.pop('SIM_ID', None)
        r.handle(msg(ROWS['request_stored_data_upload'].can_request_id, request(arg=struct.pack('>i', 300))))
    assert pl._upload_hold_until == 1300.0
    _, status, reason, text = parse_response(bytes(bus.sent[0].data))
    assert (status, reason) == (ber.STATUS_SUCCEEDED, 0)


def test_upload_without_presence_loop_is_precondition_failed():
    r, bus, _ = make_responder()
    with patch.dict(os.environ):
        os.environ.pop('SIM_ID', None)
        r.handle(msg(ROWS['request_stored_data_upload'].can_request_id, request(arg=struct.pack('>i', 300))))
    assert parse_response(bytes(bus.sent[0].data))[1:3] == (ber.STATUS_EXECUTION_FAILED, 1)


@pytest.mark.parametrize('name, arg', [
    ('lock_trunk', b'\x02'),
    ('request_stored_data_upload', struct.pack('>i', 0)),
    ('request_stored_data_upload', struct.pack('>i', 86401)),
    ('request_stored_data_upload', struct.pack('>i', -5)),
])
def test_out_of_range_argument_is_0x0c_and_state_unchanged(name, arg):
    r, bus, sim = make_responder()
    r.handle(msg(ROWS[name].can_request_id, request(arg=arg)))
    assert parse_response(bytes(bus.sent[0].data))[1:3] == (ber.STATUS_EXECUTION_FAILED, 0x0C)
    assert sim.vehicle_states == {}


def test_unsupported_from_apply_is_8_and_other_failure_is_1():
    answers = iter([('FAILED', "Unsupported command: 'x'"), ('FAILED', 'vehicle is driving')])
    r, bus, _ = make_responder(apply=lambda row, v: next(answers))
    r.handle(msg(ROWS['honk_horn'].can_request_id, request()))
    r.handle(msg(ROWS['remote_start'].can_request_id, request()))
    assert [parse_response(bytes(m.data))[1:3] for m in bus.sent] == [
        (ber.STATUS_EXECUTION_FAILED, 8), (ber.STATUS_EXECUTION_FAILED, 1)]


def test_wire_status_and_reason_bytes_are_fwes_literal_values():
    """Group 4 review cycle 1, Warning 1: FWE casts the byte straight to CommandStatus
    (ICommandDispatcher.h: SUCCEEDED = 1, EXECUTION_FAILED = 4) and the u32 to its
    reason codes (OK 0, PRECONDITION_FAILED 1, NOT_SUPPORTED 8, ARGUMENT_OUT_OF_RANGE
    0x0C). Read from the encoded response bytes, never from the module's constants."""
    answers = iter([('SUCCEEDED', ''), ('FAILED', 'vehicle is driving'),
                    ('FAILED', "Unsupported command: 'x'")])
    r, bus, _ = make_responder(apply=lambda row, v: next(answers))
    r.handle(msg(ROWS['honk_horn'].can_request_id, request(cid='ok')))
    r.handle(msg(ROWS['remote_start'].can_request_id, request(cid='pre')))
    r.handle(msg(ROWS['honk_horn'].can_request_id, request(cid='nsup')))
    r.handle(msg(ROWS['lock_trunk'].can_request_id, request(cid='range', arg=b'\x02')))
    got = []
    for m in bus.sent:
        data = bytes(m.data)
        nul = data.index(b'\x00')
        status_byte = data[nul + 1]
        reason = int.from_bytes(data[nul + 2:nul + 6], 'big')
        got.append((data[:nul].decode(), status_byte, reason))
    assert got == [('ok', 1, 0), ('pre', 4, 1), ('nsup', 4, 8), ('range', 4, 0x0C)]


def test_reason_text_cut_to_45_bytes_on_utf8_boundary():
    long_text = 'é' * 40  # 80 bytes
    r, bus, _ = make_responder(apply=lambda row, v: ('FAILED', long_text))
    r.handle(msg(ROWS['remote_start'].can_request_id, request()))
    data = bytes(bus.sent[0].data)
    text = parse_response(data)[3]
    assert len(text) == 44
    assert text.decode('utf-8') == 'é' * 22
    assert len(data) <= 64


def test_ascii_reason_text_cut_to_exactly_45_bytes():
    text49 = 'durationSeconds 86401 outside valid range 1-86400'
    r, bus, _ = make_responder(apply=lambda row, v: ('FAILED', text49))
    r.handle(msg(ROWS['remote_start'].can_request_id, request()))
    assert parse_response(bytes(bus.sent[0].data))[3] == text49.encode()[:45]


# -- MUST 4: only $CAN_BUS0 ---------------------------------------------------

@pytest.mark.parametrize('env', [{}, {'CAN_BUS0': ''}, {'CAN_BUS0': '  '}])
def test_refuses_to_start_without_can_bus0(env, capsys):
    factory = MagicMock(return_value=FakeBus())
    with pytest.raises(SystemExit) as exc:
        ber.start_for_simulator(make_sim(), [{'vehicleId': 'VEH-1'}], environ=env, bus_factory=factory)
    assert exc.value.code not in (0, None)
    assert factory.call_count == 0
    assert 'CAN_BUS0' in capsys.readouterr().err


def test_refuses_without_exactly_one_vehicle():
    factory = MagicMock(return_value=FakeBus())
    with pytest.raises(SystemExit) as exc:
        ber.start_for_simulator(make_sim(), [{'vehicleId': 'A'}, {'vehicleId': 'B'}],
                                environ={'CAN_BUS0': 'vcan3'}, bus_factory=factory)
    assert exc.value.code not in (0, None)
    assert factory.call_count == 0


def test_opens_only_can_bus0_once_as_fd():
    bus = FakeBus()
    factory = MagicMock(return_value=bus)
    r = ber.start_for_simulator(make_sim(), [{'vehicleId': 'VEH-1'}], environ={'CAN_BUS0': 'vcan3'},
                                bus_factory=factory)
    try:
        time.sleep(0.05)
        assert factory.call_count == 1
        kwargs = factory.call_args.kwargs
        assert (kwargs['channel'], kwargs['fd']) == ('vcan3', True)
        assert {f['can_id'] for f in kwargs['can_filters']} == {row.can_request_id for row in ROWS.values()}
    finally:
        r.stop()


def test_channel_from_env_reads_can_bus0():
    assert ber.channel_from_env({'CAN_BUS0': 'vcan7', 'CAN_BUS1': 'vcan8'}) == 'vcan7'
    with pytest.raises(ber.ResponderConfigError):
        ber.channel_from_env({'CAN_BUS1': 'vcan8'})


# -- MUST 5: concurrent commands, one bad frame doesn't stop the loop (virtual bus) --

def test_concurrent_commands_each_answered_and_bad_frame_does_not_stop_loop():
    channel = f'body-ecu-{uuid.uuid4().hex[:8]}'
    sim = make_sim()
    r = ber.BodyEcuResponder(channel, ber.simulator_apply(sim, 'VEH-1'), interface='virtual',
                             clock_ms=lambda: NOW_MS).start()
    fwe = can.Bus(channel=channel, interface='virtual', fd=True)
    try:
        names = ['lock_trunk', 'honk_horn', 'open_charge_door', 'flash_hazards']
        fwe.send(msg(ROWS['lock_trunk'].can_request_id, b'garbage-no-nul'))
        fwe.send(msg(ROWS['honk_horn'].can_request_id, request()[:10]))
        for i, name in enumerate(names):
            fwe.send(msg(ROWS[name].can_request_id, request(cid=f'cmd{i:09d}')))
        got = set()
        deadline = time.time() + 3
        while len(got) < len(names) and time.time() < deadline:
            m = fwe.recv(0.2)
            if m is not None:
                cid, status, reason, _ = parse_response(bytes(m.data))
                got.add((m.arbitration_id, cid, status, reason))
        assert got == {(ROWS[n].can_response_id, f'cmd{i:09d}', ber.STATUS_SUCCEEDED, 0)
                       for i, n in enumerate(names)}
        assert sim.vehicle_states['VEH-1'].trunk_locked is True
    finally:
        fwe.shutdown()
        r.stop()


# -- MUST 6: the old command line starts no responder -------------------------

def _run_main(argv):
    fake_catalog = MagicMock()
    fake_catalog.EventCatalogDriver.return_value.get_safe_ranges.return_value = {}
    start = MagicMock()
    with patch.object(sys, 'argv', ['realtime_telemetry_simulator.py'] + argv), \
            patch.dict(sys.modules, {'event_catalog_driver': fake_catalog}), \
            patch.dict(os.environ, {'DEPLOYMENT_STAGE': 'test'}), \
            patch.object(rts, 'RealtimeTelemetrySimulator') as sim_cls, \
            patch.object(rts.signal, 'signal'), \
            patch.object(ber, 'start_for_simulator', start):
        sim_cls.return_value.start_failed = False
        rts.main()
    return start


def test_old_command_line_starts_no_responder():
    start = _run_main(['--mode', 'can', '--skip-mqtt', '--commands-mqtt', '--vehicle-config', '["VEH-1"]'])
    assert start.call_count == 0


def test_flag_starts_responder_once():
    start = _run_main(['--mode', 'can', '--skip-mqtt', '--body-cmd-responder', '--vehicle-config', '["VEH-1"]'])
    assert start.call_count == 1
    assert start.call_args.args[1] == [{'vehicleId': 'VEH-1'}]


# -- A trip task owns the bus (issues/2026-12-14-fwe-scenario-drive-reads-parked) ---------------
# The sidecar sends only the hold frame then, so an actuator it applied would never reach the cloud
# (the trip task reports doors from its own state): refuse it instead of answering SUCCEEDED.

def test_an_actuator_row_is_refused_while_a_trip_task_owns_the_bus():
    r, bus, sim = make_responder()
    with patch.dict(os.environ, {'CMS_TRIP_TASK_OWNS_BUS': '1'}):
        os.environ.pop('SIM_ID', None)
        r.handle(msg(ROWS['lock_all_doors'].can_request_id, request(arg=b'\x00')))
    _, status, reason, text = parse_response(bytes(bus.sent[0].data))
    assert (status, reason) == (ber.STATUS_EXECUTION_FAILED, ber.REASON_PRECONDITION_FAILED)
    assert b'trip task' in text
    assert 'VEH-1' not in sim.vehicle_states or sim.vehicle_states['VEH-1'].doors_locked is True


def test_every_actuator_row_is_refused_and_the_upload_row_still_works():
    sim = make_sim()
    pl = rts.PresenceLoop.__new__(rts.PresenceLoop)
    pl._monotonic_clock = lambda: 1000.0
    pl._upload_hold_until = 0.0
    sim.presence_loops['VEH-1'] = pl
    r, bus, _ = make_responder(sim=sim)
    upload = ROWS['request_stored_data_upload']
    with patch.dict(os.environ, {'CMS_TRIP_TASK_OWNS_BUS': '1'}):
        os.environ.pop('SIM_ID', None)
        cids = {}
        for i, row in enumerate(ROWS.values()):
            arg = struct.pack('>i', 60) if row is upload else b'\x01'
            cids[row.name] = f'c{i:02d}'
            r.handle(msg(row.can_request_id, request(cid=cids[row.name], arg=arg)))
    got = {parse_response(bytes(m.data))[0]: parse_response(bytes(m.data))[1] for m in bus.sent}
    assert len(got) == len(ROWS)
    assert got.pop(cids[upload.name]) == ber.STATUS_SUCCEEDED
    assert got and set(got.values()) == {ber.STATUS_EXECUTION_FAILED}
    assert pl._upload_hold_until == 1060.0


def test_without_the_flag_an_actuator_row_still_applies():
    r, bus, sim = make_responder()
    with patch.dict(os.environ, {'CMS_TRIP_TASK_OWNS_BUS': '0'}):
        os.environ.pop('SIM_ID', None)
        r.handle(msg(ROWS['lock_all_doors'].can_request_id, request(arg=b'\x00')))
    assert parse_response(bytes(bus.sent[0].data))[1] == ber.STATUS_SUCCEEDED
    assert sim.vehicle_states['VEH-1'].doors_locked is False


def test_the_responders_rule_matches_the_simulators():
    envs = [{}, {'CMS_TRIP_TASK_OWNS_BUS': '1'}, {'CMS_TRIP_TASK_OWNS_BUS': ' 1 '},
            {'CMS_TRIP_TASK_OWNS_BUS': '01'}, {'CMS_TRIP_TASK_OWNS_BUS': '0'},
            {'CMS_TRIP_TASK_OWNS_BUS': '1', 'SIM_ID': 'sim-1'}, {'CMS_TRIP_TASK_OWNS_BUS': '1', 'SIM_ID': ' '}]
    for env in envs:
        assert ber._trip_task_owns_bus(env) == rts.trip_task_owns_bus(env), env
