# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""SOVD over the car-local socket, no AWS calls (spec 2026-12-10-one-cloud-connection-per-car D4-D6, T4.2).

- MUST 1: ``--sovd-socket PATH``; ``serve_sovd_socket`` answers ``sovd_request`` frames with
  ``sovd_progress``/``sovd_response`` frames (never a topic); bad frames get a framed error and
  the server keeps serving.
- MUST 2: read_data takes ``modelManifestName``/``didProfileRef`` from the request; over the
  socket a request without them fails ``MISSING_MODEL_MANIFEST``; the MQTT path still looks up
  DynamoDB when they are absent.
- MUST 3: ``encode_for_socket``: ≤ 80 KB inline, over → gzip+base64 envelope, envelope over
  120 KB → ``RESPONSE_TOO_LARGE``; socket mode never calls S3.
- MUST 4: socket mode over five command types makes zero AWS calls.
- MUST 5: the encoded output decodes in ``command_response_handler._decode_sovd_payload``.

Run: python -m pytest -q services/simulation/tests/test_sovd_local_socket.py
"""
import base64
import gzip
import json
import os
import random
import shutil
import socket
import sys
import tempfile
import threading
from unittest.mock import MagicMock, patch

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.abspath(os.path.join(_SIM_DIR, '..', '..'))
_COMMANDS_DIR = os.path.join(_REPO_ROOT, 'services', 'commands')
for _p in (_SIM_DIR, _REPO_ROOT, os.path.join(_REPO_ROOT, 'deployment', 'scripts')):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault('AWS_DEFAULT_REGION', 'us-west-2')

import botocore.client  # noqa: E402

import car_local_socket as cls  # noqa: E402
import powertrain_profiles as profiles  # noqa: E402
import realtime_telemetry_simulator as rts  # noqa: E402
import sovd_payload_sizing as sizing  # noqa: E402
from services._shared import routine_catalog  # noqa: E402

VIN = 'VIN-SOCK'
VEHICLE_ID = 'VEH-SOCK'
TOPIC = f'cms/commands/things/{VIN}/executions/exec-1/sovd/request'
DID_PROFILE_REF = profiles.DID_PROFILE_EV
DID_RECORD = next(r for r in profiles.get_did_profile(DID_PROFILE_REF)['BMS'] if r['did'] == 'F190')


@pytest.fixture(autouse=True)
def recorded(monkeypatch):
    calls = []

    def _record(self, operation_name, api_params):
        calls.append((self.meta.service_model.service_name, operation_name))
        raise RuntimeError("AWS call in car-side handler")

    monkeypatch.setattr(botocore.client.BaseClient, '_make_api_call', _record)
    return calls


@pytest.fixture
def can_fakes():
    fake_can = MagicMock()
    fake_can.Bus.return_value = MagicMock()
    with patch.dict(sys.modules, {'can': fake_can}), \
         patch.object(rts, '_issue_uds_read', side_effect=lambda *a, **k: [{'code': 'C0035', 'status': 'confirmed'}]), \
         patch.object(rts, '_issue_uds_clear', return_value=True):
        yield


def _bucket():
    return rts.TokenBucket(rate=1.0, capacity=50.0, per=10.0)


def _req(payload, topic=TOPIC):
    return {'type': 'sovd_request', 'topic': topic, 'payload': payload}


def _cmd(**kw):
    return {'correlation_id': kw.pop('correlation_id', 'corr-1'), 'include_freeze_frame': False, **kw}


def _serve(frames, *, state=None, raw=b''):
    """Send frames (and raw bytes) on a socketpair to _serve_sovd_connection; return answers."""
    a, b = socket.socketpair()
    for f in frames:
        a.sendall(cls.encode_frame(f))
    if raw:
        a.sendall(raw)
    a.shutdown(socket.SHUT_WR)
    out = []

    def _drain():  # read concurrently so a large frame cannot fill the socket buffer
        while True:
            obj = cls.read_frame(a, cls.MAX_RESPONSE_BYTES + 1024)
            if obj is None:
                return
            out.append(obj)

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    rts._serve_sovd_connection(b, vehicle_id=VEHICLE_ID, vin=VIN, token_bucket=_bucket(),
                               vehicle_state_fn=lambda: state, powertrain='ev')
    reader.join(10)
    assert not reader.is_alive()
    a.close()
    return out


def _responses(out):
    return [m for m in out if m['type'] == 'sovd_response']


# ── MUST 1 ────────────────────────────────────────────────────────────────────

def test_flag_is_parsed(monkeypatch):
    seen = {}

    class _Stop(Exception):
        pass

    def _capture(args):
        seen['sovd_socket'] = args.sovd_socket
        raise _Stop

    monkeypatch.setattr(rts, '_presence_local_conflict', _capture)
    monkeypatch.setattr(sys, 'argv', ['rts', '--sovd-socket', '/run/cms-car-local/sovd.sock'])
    with pytest.raises(_Stop):
        rts.main()
    assert seen == {'sovd_socket': '/run/cms-car-local/sovd.sock'}


def test_read_dtcs_answers_progress_then_one_response_frame(can_fakes, recorded):
    out = _serve([_req(_cmd(command_type='read_dtcs', components=['ECU_BRAKE', 'ECU_COMM']))])
    assert {m['type'] for m in out} == {'sovd_progress', 'sovd_response'}
    assert {frozenset(m) for m in out} == {frozenset({'type', 'correlation_id', 'payload'})}  # no topic
    assert {m['correlation_id'] for m in out} == {'corr-1'}
    (resp,) = _responses(out)
    assert resp['payload']['status'] == 'SUCCEEDED'
    assert set(resp['payload']['components']) == {'ECU_BRAKE', 'ECU_COMM'}
    assert recorded == []


def test_bad_request_gets_framed_error_and_connection_keeps_serving(can_fakes):
    out = _serve([
        {'type': 'sovd_request', 'topic': 'cms/commands/things/+/executions/x/sovd/request',
         'payload': {'correlation_id': 'bad-topic'}},
        _req(_cmd(correlation_id='other-car', command_type='read_dtcs', components=['ECU_BRAKE']),
             topic='cms/commands/things/VIN-OTHER/executions/e/sovd/request'),
        _req({'command_type': 'read_dtcs'}),  # no correlation_id
        _req(_cmd(correlation_id='unknown-cmd', command_type='format_disk')),
        _req(_cmd(correlation_id='good', command_type='read_dtcs', components=['ECU_BRAKE'])),
    ])
    by_cid = {m['correlation_id']: m['payload'] for m in _responses(out)}
    assert set(by_cid) == {'bad-topic', 'other-car', 'unknown', 'unknown-cmd', 'good'}
    assert {c: p['status'] for c, p in by_cid.items()} == {
        'bad-topic': 'FAILED', 'other-car': 'FAILED', 'unknown': 'FAILED', 'unknown-cmd': 'FAILED',
        'good': 'SUCCEEDED'}
    assert by_cid['other-car']['error'].startswith('WRONG_VEHICLE')


def test_unreadable_frame_gets_framed_error_then_close():
    import struct
    out = _serve([], raw=struct.pack('>I', cls.MAX_REQUEST_BYTES + 1))
    assert [(m['type'], m['correlation_id'], m['payload']['status']) for m in out] == [
        ('sovd_response', 'unknown', 'FAILED')]
    assert out[0]['payload']['error'].startswith('BAD_FRAME')


def test_handler_exception_gets_framed_error():
    with patch.object(rts, '_handle_sovd', side_effect=RuntimeError('boom')):
        out = _serve([_req(_cmd(command_type='read_dtcs', components=['ECU_BRAKE']))])
    assert [(m['correlation_id'], m['payload']['error']) for m in out] == [('corr-1', 'INTERNAL: RuntimeError')]


def test_bound_server_keeps_serving_after_a_bad_connection(can_fakes):
    d = tempfile.mkdtemp(dir='/tmp')
    try:
        path = os.path.join(d, 's.sock')
        listener = cls.bind_server(path, allowed_dir=d)
        stop = threading.Event()
        t = threading.Thread(target=rts.serve_sovd_socket, daemon=True, kwargs=dict(
            listener=listener, vehicle_id=VEHICLE_ID, vin=VIN, token_bucket=_bucket(),
            powertrain='ev', stop_event=stop))
        t.start()
        bad = socket.socket(socket.AF_UNIX)
        bad.connect(path)
        bad.sendall(b'\x00\x00\x00\x05nope!')
        assert cls.read_frame(bad, cls.MAX_RESPONSE_BYTES)['payload']['error'].startswith('BAD_FRAME')
        bad.close()
        good = socket.socket(socket.AF_UNIX)
        good.settimeout(10)
        good.connect(path)
        good.sendall(cls.encode_frame(_req(_cmd(command_type='clear_dtcs', components=['ECU_BRAKE']))))
        frames = []
        while not frames or frames[-1]['type'] != 'sovd_response':
            frames.append(cls.read_frame(good, cls.MAX_RESPONSE_BYTES))
        good.close()
        stop.set()
        listener.close()
        t.join(5)
        assert frames[-1]['payload']['status'] == 'SUCCEEDED'
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ── MUST 2 ────────────────────────────────────────────────────────────────────

def _read_data(fields):
    return _req(_cmd(command_type='read_data', components=['BMS'], parameters={'did': 'F190'}, **fields))


def test_socket_read_data_uses_request_fields_and_no_dynamodb(recorded):
    out = _serve([_read_data({'modelManifestName': 'meridian-ev', 'didProfileRef': DID_PROFILE_REF})])
    (resp,) = _responses(out)
    assert resp['payload']['status'] == 'SUCCEEDED', resp
    assert resp['payload']['components']['BMS']['name'] == DID_RECORD['name']
    assert recorded == []


def test_socket_read_data_without_fields_fails_missing_model_manifest(recorded):
    out = _serve([_read_data({})])
    (resp,) = _responses(out)
    assert (resp['payload']['status'], resp['payload']['error']) == (
        'FAILED', f'MISSING_MODEL_MANIFEST: vehicle {VEHICLE_ID} has no modelManifestName')
    assert recorded == []


def test_mqtt_read_data_without_fields_still_looks_up_dynamodb(recorded):
    client = MagicMock()
    rts._handle_sovd(cmd=_cmd(command_type='read_data', components=['BMS'], parameters={'did': 'F190'}),
                     msg_topic=TOPIC, mqtt_client=client, vehicle_id=VEHICLE_ID, vin=VIN,
                     token_bucket=_bucket(), powertrain='ev')
    assert set(recorded) == {('dynamodb', 'GetItem')}


# ── MUST 3 ────────────────────────────────────────────────────────────────────

def _payload_of_size(n_dtcs, seed=0):
    rnd = random.Random(seed)
    dtcs = [{'code': f'P{rnd.getrandbits(64):016X}', 'status': 'confirmed',
             'blob': base64.b64encode(rnd.randbytes(48)).decode()} for _ in range(n_dtcs)]
    return {'correlation_id': 'c', 'status': 'SUCCEEDED', 'command_type': 'read_dtcs',
            'components': {'ECU_BRAKE': {'dtcs': dtcs}}, 'latency_ms': 7, 'storage_uri': None}


def test_small_payload_is_inline_unchanged():
    p = _payload_of_size(10)
    assert sizing.encoded_size_bytes(p) <= sizing.SIZE_THRESHOLD_BYTES
    assert sizing.encode_for_socket(p) is p


def test_payload_at_exactly_80kb_is_inline_and_one_over_is_encoded():
    base = {'correlation_id': 'c', 'status': 'SUCCEEDED', 'command_type': 'read_dtcs', 'pad': ''}
    base['pad'] = 'x' * (sizing.SIZE_THRESHOLD_BYTES - sizing.encoded_size_bytes(base))
    assert sizing.encoded_size_bytes(base) == sizing.SIZE_THRESHOLD_BYTES
    assert sizing.encode_for_socket(base) is base
    over = {**base, 'pad': base['pad'] + 'x'}
    assert sizing.encode_for_socket(over)['encoding'] == 'gzip+base64'


def test_large_payload_is_gzip_base64_envelope():
    p = _payload_of_size(1200)
    assert sizing.encoded_size_bytes(p) > sizing.SIZE_THRESHOLD_BYTES
    env = sizing.encode_for_socket(p)
    assert set(env) == {'correlation_id', 'status', 'command_type', 'encoding', 'data'}
    assert (env['correlation_id'], env['status'], env['command_type'], env['encoding']) == (
        'c', 'SUCCEEDED', 'read_dtcs', 'gzip+base64')
    assert json.loads(gzip.decompress(base64.b64decode(env['data']))) == p
    cls.make_response('c', env)  # fits the socket frame


def test_incompressible_payload_over_120kb_is_refused():
    p = _payload_of_size(4000)
    out = sizing.encode_for_socket(p)
    assert (out['status'], out['command_type'], out['correlation_id']) == ('FAILED', 'read_dtcs', 'c')
    assert out['error'].startswith('RESPONSE_TOO_LARGE')
    assert 'fewer ECUs' in out['error']
    cls.make_response('c', out)


def _worst_case_payload():
    """9 ECUs × 10 faults × 12 freeze-frame signals (research/d6-measure.md)."""
    rnd = random.Random(42)
    sigs = ['vehicleSpeed', 'engineSpeed', 'coolantTemp', 'fuelPressure', 'throttlePosition',
            'batteryVoltage', 'intakeAirTemp', 'engineLoad', 'oilPressure', 'ambientTemp',
            'hvBatteryVoltage', 'stateOfCharge']
    comps = {}
    for e in range(9):
        dtcs = []
        for f in range(10):
            dtcs.append({
                'code': f'C{e:02X}{f:02X}', 'status': 'confirmed', 'occurrence_count': rnd.randint(1, 9),
                'first_seen': f'2026-12-10T10:{e:02d}:{f:02d}.{rnd.randint(0, 999999):06d}Z',
                'freeze_frame': {s: {'value': round(rnd.uniform(0, 500), 3), 'unit': 'u',
                                     'timestamp': f'2026-12-10T10:{e:02d}:{f:02d}.{rnd.randint(0, 999999):06d}Z'}
                                 for s in sigs},
            })
        comps[f'ECU_{e}'] = {'dtcs': dtcs, 'ecu_status': 'ok'}
    p = {'correlation_id': 'worst', 'status': 'SUCCEEDED', 'command_type': 'read_dtcs',
         'components': comps, 'latency_ms': 1234, 'storage_uri': None}
    assert sum(len(c['dtcs'][0]['freeze_frame']) for c in comps.values()) == 9 * 12
    return p


def test_documented_worst_case_fits_encoded():
    p = _worst_case_payload()
    assert sizing.encoded_size_bytes(p) > sizing.SIZE_THRESHOLD_BYTES
    env = sizing.encode_for_socket(p)
    assert env['encoding'] == 'gzip+base64'
    assert sizing.encoded_size_bytes(env) < sizing.ENCODED_MAX_BYTES // 2


def test_socket_oversize_read_dtcs_is_encoded_and_makes_no_s3_call(recorded, monkeypatch):
    monkeypatch.setattr(rts, 'SOVD_RESPONSES_BUCKET', 'cms-staging-storage-sovd-responses-test')
    dtcs = [{'code': f'P{i:04X}', 'status': 'confirmed'} for i in range(0x0100, 0x0100 + 4000)]
    fake_can = MagicMock()
    with patch.dict(sys.modules, {'can': fake_can}), \
         patch.object(rts, '_issue_uds_read', side_effect=lambda *a, **k: [dict(d) for d in dtcs]):
        out = _serve([_req(_cmd(command_type='read_dtcs', components=['ECU_BRAKE']))])
    (resp,) = _responses(out)
    assert resp['payload']['encoding'] == 'gzip+base64'
    assert recorded == []


# ── MUST 4 ────────────────────────────────────────────────────────────────────

def _routine_id():
    return next(r['routine_id'] for r in routine_catalog.get_routines_for_profile('EV')
                if r['safety_class'] == routine_catalog.INERT)


@pytest.mark.parametrize('cmd', [
    {'command_type': 'read_dtcs', 'components': ['ECU_BRAKE']},
    {'command_type': 'read_data', 'components': ['BMS'], 'parameters': {'did': 'F190'},
     'modelManifestName': 'meridian-ev', 'didProfileRef': DID_PROFILE_REF},
    {'command_type': 'clear_dtcs', 'components': ['ECU_BRAKE']},
    {'command_type': 'read_identity', 'components': ['*']},
    {'command_type': 'run_routine', 'components': None, 'routine_id': '<inert>'},
], ids=['read_dtcs', 'read_data', 'clear_dtcs', 'read_identity', 'run_routine'])
def test_socket_mode_makes_no_aws_call(can_fakes, recorded, cmd):
    if cmd.get('routine_id') == '<inert>':
        cmd = {**cmd, 'routine_id': _routine_id()}
    out = _serve([_req(_cmd(**cmd))], state=rts.VehicleState(vehicle_id=VEHICLE_ID))
    assert len(_responses(out)) == 1, out
    assert set(recorded) == set()


# ── MUST 5 ────────────────────────────────────────────────────────────────────

def test_encoded_output_decodes_in_command_response_handler(monkeypatch):
    for p in (_COMMANDS_DIR, os.path.join(_COMMANDS_DIR, 'package')):
        monkeypatch.syspath_prepend(p)
    monkeypatch.syspath_prepend(os.path.join(_REPO_ROOT, 'services'))
    import importlib
    crh = importlib.import_module('command_response_handler')
    p = _worst_case_payload()
    env = sizing.encode_for_socket(p)
    assert env['encoding'] == 'gzip+base64'
    assert crh._decode_sovd_payload(env) == p
    small = _payload_of_size(3)
    assert crh._decode_sovd_payload(sizing.encode_for_socket(small)) == small


# ── read_identity over the socket uses the request's modelEcus (prompt 203) ──────
# main's D7 identity check reads the car's model from DynamoDB; over the socket the car makes
# no AWS call, so the expected versions come from the request. Mutants caught: socket mode
# ignores modelEcus (test 1), socket mode falls back to the DynamoDB read when modelEcus is
# absent (test_socket_mode_makes_no_aws_call[read_identity] above).

def test_socket_read_identity_uses_request_model_ecus(can_fakes, recorded):
    cmd = _cmd(command_type='read_identity', components=['*'],
               modelEcus=[{'ecu': 'TCU', 'baselineVersion': '9.9.9'}, {'ecu': 'BMS'}])
    out = _serve([_req(cmd)], state=rts.VehicleState(vehicle_id=VEHICLE_ID))
    (resp,) = _responses(out)
    comps = resp['payload']['components']
    assert set(comps) == {'TCU', 'BMS'}, comps
    assert comps['TCU']['expected']['sw_version'] == '9.9.9'
    assert comps['BMS']['expected'] is None and comps['BMS']['delta']['sw'] == 'unknown'
    assert recorded == []


def test_socket_read_identity_without_model_ecus_fails_closed(can_fakes, recorded):
    out = _serve([_req(_cmd(command_type='read_identity', components=['*']))],
                 state=rts.VehicleState(vehicle_id=VEHICLE_ID))
    (resp,) = _responses(out)
    comps = resp['payload']['components']
    assert comps and all(c.get('expected') is None and c['delta']['sw'] == 'unknown'
                         for c in comps.values() if 'delta' in c), comps
    assert recorded == []
