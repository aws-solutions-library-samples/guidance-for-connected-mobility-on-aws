# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Car-side SOVD and command handlers make no AWS call (spec D5, § Tests row 5).

Spec: .kiro/specs/2026-12-10-one-cloud-connection-per-car/ (task T2.3-C).

An autouse fixture replaces ``botocore.client.BaseClient._make_api_call`` with a recorder
that appends ``(service, operation)`` and raises. Every test asserts the recorded list is
``[]``: ``_handle_sovd`` catches errors and still answers, so "no exception" proves nothing.

``read_data`` uses the ``modelManifestName`` and ``didProfileRef`` the commands Lambda
puts in the request (T4.2), so it makes no DynamoDB call.

Run: PYTHONPATH=services python -m pytest -q services/simulation/tests/test_car_side_no_aws_calls.py
"""
import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.abspath(os.path.join(_SIM_DIR, '..', '..'))
for _p in (_SIM_DIR, _REPO_ROOT, os.path.join(_REPO_ROOT, 'deployment', 'scripts')):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault('AWS_DEFAULT_REGION', 'us-west-2')

import boto3  # noqa: E402
import botocore.client  # noqa: E402

import realtime_telemetry_simulator as rts  # noqa: E402
import powertrain_profiles as profiles  # noqa: E402
from services._shared import body_command_map  # noqa: E402
from services._shared import routine_catalog  # noqa: E402

# A real DID-profile entry: the EV profile's BMS F190 record (only the EV profile has F190 on BMS).
DID_PROFILE_REF = profiles.DID_PROFILE_EV
DID_ECU = 'BMS'
DID = 'F190'
DID_RECORD = next(r for r in profiles.get_did_profile(DID_PROFILE_REF)[DID_ECU] if r['did'] == DID)
MODEL_MANIFEST_NAME = 'meridian-ev'


@pytest.fixture(autouse=True)
def recorded(monkeypatch):
    calls = []

    def _record(self, operation_name, api_params):
        calls.append((self.meta.service_model.service_name, operation_name))
        raise RuntimeError("AWS call in car-side handler")

    monkeypatch.setattr(botocore.client.BaseClient, '_make_api_call', _record)
    return calls


def _sovd(cmd, *, vehicle_state=None, powertrain='ev', uds_dtcs=()):
    """Run _handle_sovd against a fake bus; return the published messages.

    ``uds_dtcs`` is what the stubbed ``_issue_uds_read`` returns for every ECU.
    """
    client = MagicMock()
    fake_can = MagicMock()
    fake_can.Bus.return_value = MagicMock()
    cmd = {'correlation_id': 'corr-no-aws', 'include_freeze_frame': False, **cmd}
    with patch.dict(sys.modules, {'can': fake_can}), \
         patch.object(rts, '_issue_uds_read', side_effect=lambda *a, **k: [dict(d) for d in uds_dtcs]), \
         patch.object(rts, '_issue_uds_clear', return_value=True):
        rts._handle_sovd(
            cmd=cmd,
            msg_topic='cms/commands/things/VIN-NOAWS/executions/corr-no-aws/sovd/request',
            mqtt_client=client, vehicle_id='VEH-NOAWS', vin='VIN-NOAWS',
            token_bucket=rts.TokenBucket(rate=1.0, capacity=10.0, per=10.0),
            vehicle_state=vehicle_state, powertrain=powertrain,
        )
    return [json.loads(c[0][1]) for c in client.publish.call_args_list]


def _terminal(messages):
    terminal = [m for m in messages if m.get('status') != 'PROGRESS']
    assert len(terminal) == 1, messages
    return terminal[0]


def test_read_data_uses_the_profile_in_the_request(recorded):
    messages = _sovd({
        'command_type': 'read_data', 'components': [DID_ECU], 'parameters': {'did': DID},
        'modelManifestName': MODEL_MANIFEST_NAME, 'didProfileRef': DID_PROFILE_REF,
    })
    assert recorded == []
    terminal = _terminal(messages)
    assert terminal['status'] == 'SUCCEEDED', terminal
    result = terminal['components'][DID_ECU]
    assert (result['did'], result['name'], result['unit']) == (DID, DID_RECORD['name'], DID_RECORD.get('unit', ''))


def _a_routine_id():
    return next(r['routine_id'] for r in routine_catalog.get_routines_for_profile('EV')
                if r['safety_class'] == routine_catalog.INERT)


@pytest.mark.parametrize('cmd', [
    {'command_type': 'read_dtcs', 'components': ['ECU_BRAKE']},
    {'command_type': 'clear_dtcs', 'components': ['ECU_BRAKE']},
    # modelEcus: what the commands Lambda sends with read_identity since main's D7 identity
    # baselines (prompt 203); without it the MQTT path reads the model from DynamoDB until P4.
    {'command_type': 'read_identity', 'components': ['*'],
     'modelEcus': [{'ecu': 'TCU', 'baselineVersion': '1.0.0'}]},
    {'command_type': 'run_routine', 'components': None, 'routine_id': '<inert>'},
], ids=['read_dtcs', 'clear_dtcs', 'read_identity', 'run_routine'])
def test_sovd_command_makes_no_aws_call(recorded, cmd):
    if cmd.get('routine_id') == '<inert>':
        cmd = {**cmd, 'routine_id': _a_routine_id()}
    state = rts.VehicleState(vehicle_id='VEH-NOAWS')
    messages = _sovd(cmd, vehicle_state=state)
    assert recorded == []
    assert messages, 'handler published nothing'


def _oversize_dtcs():
    """Enough DTCs that a read_dtcs response is over SIZE_THRESHOLD_BYTES."""
    from sovd_payload_sizing import SIZE_THRESHOLD_BYTES
    dtcs = [{'code': f'P{i:04X}', 'status': 'confirmed'} for i in range(0x0100, 0x0100 + 4000)]
    assert len(json.dumps(dtcs, separators=(',', ':'))) > SIZE_THRESHOLD_BYTES
    return dtcs


@pytest.mark.xfail(strict=True, reason="T9.2 (P4): the MQTT SOVD path keeps its S3 upload until P4; socket mode is covered by test_sovd_local_socket.py")
def test_oversize_read_dtcs_makes_no_s3_call(recorded, monkeypatch):
    monkeypatch.setattr(rts, 'SOVD_RESPONSES_BUCKET', 'cms-staging-storage-sovd-responses-test')
    state = rts.VehicleState(vehicle_id='VEH-NOAWS')
    messages = _sovd({'command_type': 'read_dtcs', 'components': ['ECU_BRAKE'], 'include_freeze_frame': True},
                     vehicle_state=state, uds_dtcs=_oversize_dtcs())
    assert recorded == []
    assert _terminal(messages).get('encoding') == 'gzip+base64'


def _body_command_names():
    names = set()
    for row in body_command_map.load():
        names.add(row.name)
        names.update(row.aliases)
    return sorted(names)


def _presence_loop():
    with patch.object(rts, '_spawn_uds_responder'):
        sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.mode = 'can'
    sim.running = True
    sim.vehicle_states = {}
    sim.presence_loops = {}
    sim.logger = MagicMock()
    sim.can_encoder = MagicMock()
    sim.can_writers = {}
    sim.can_writer = MagicMock()
    sim.region = 'us-west-2'
    sim.table_names = {}
    sim.command_request_topic = MagicMock(return_value='cms/commands/VEH/request')
    mqtt = MagicMock()
    mqtt.disconnected = False
    mqtt.is_connected.return_value = True
    return rts.PresenceLoop(sim, 'VEH-NOAWS', mqtt)


def test_every_body_command_makes_no_aws_call(recorded):
    rows = {r.name: r for r in body_command_map.load()}
    by_alias = {a: r for r in rows.values() for a in r.aliases}
    pl = _presence_loop()
    statuses = {}
    for name in _body_command_names():
        row = rows.get(name) or by_alias[name]
        value = True if row.fwe_type == 'BOOLEAN' else row.arg_min
        if row.kind == 'upload':  # its own branch in the simulator, not the actuator map
            statuses[name] = pl.request_stored_data_upload(value)
        else:
            statuses[name] = pl.apply_command(name, value)
    assert {n for n, (status, _) in statuses.items() if status != 'SUCCEEDED'} == set(), statuses
    assert recorded == []


def test_stored_data_upload_request_makes_no_aws_call(recorded):
    pl = _presence_loop()
    status, _ = pl.request_stored_data_upload(60)
    assert status == 'SUCCEEDED'
    assert recorded == []


def test_recorder_catches_a_boto3_call(recorded):
    client = boto3.client('dynamodb', region_name='us-west-2')
    with pytest.raises(RuntimeError, match='AWS call in car-side handler'):
        client.describe_table(TableName='x')
    assert recorded == [('dynamodb', 'DescribeTable')]
