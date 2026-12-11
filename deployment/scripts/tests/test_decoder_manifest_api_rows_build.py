# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Generator: _decoder_payload_params reads JSON map rows written by create_decoder_manifest.

Covers Generator MUSTs from issues/2026-12-08-decoder-manifest-json-rows-unbuildable:
  G1 _decoder_payload_params dispatches dict→normalize, str+JSON→parse, str+zstd→decode, bytes→decompress
  G2 Decimal normalization: integral → int, other → float, bools stay bools
  G3 Contract: round-trip create_decoder_manifest → TypeSerializer/TypeDeserializer →
     can/obd/custom_rows_from_items → build_manifest; every CAN/OBD field equals the request
  G4 Seed-format row (base64 zstd) still gives same params as before

Mutants caught:
  M1 dict branch removed: test_payload_params_dict_input
  M2 Decimal not normalized: test_decimal_normalization
  M3 signalDecoderPayloadType ignored for JSON string: test_payload_params_json_string_requires_type_flag
  M4 None payload treated as empty: test_payload_params_bad_inputs_raise
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
from decimal import Decimal
from unittest.mock import patch

import pytest
import zstandard

# ── deployment/scripts on sys.path ───────────────────────────────────────
_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPTS_DIR, '..', '..'))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

# ── services/data_processing/lambda on sys.path ───────────────────────────
_LAMBDA_DIR = os.path.join(_REPO_ROOT, 'services', 'data_processing', 'lambda')
if _LAMBDA_DIR not in sys.path:
    sys.path.insert(0, _LAMBDA_DIR)

# ── compile proto once ────────────────────────────────────────────────────
_PROTO_SRC = os.path.join(
    _REPO_ROOT, 'modules', 'fwe-decode', 'src', 'main', 'proto', 'decoder_manifest.proto'
)
_PROTO_TMPDIR = tempfile.mkdtemp(prefix='t_dm_api_rows_pb2_')
subprocess.check_call([
    'protoc',
    f'--python_out={_PROTO_TMPDIR}',
    f'--proto_path={os.path.dirname(_PROTO_SRC)}',
    _PROTO_SRC,
])
if _PROTO_TMPDIR not in sys.path:
    sys.path.insert(0, _PROTO_TMPDIR)
import decoder_manifest_pb2 as dm_pb2  # noqa: E402

from generate_decoder_manifest import (  # noqa: E402
    _decoder_payload_params,
    can_rows_from_items,
    obd_rows_from_items,
    custom_rows_from_items,
    build_manifest,
)

# ── import data_processing_api (fake env to avoid missing env vars) ────────
with patch.dict(os.environ, {
    'SIGNAL_CATALOG_TABLE': 'test-signal-catalog',
    'DATA_SOURCE_CONFIGS_TABLE': 'test-data-sources',
    'MANIFESTS_BUCKET': 'test-manifests',
    'CAMPAIGNS_TABLE': 'test-campaigns',
    'DEPLOYMENT_STAGE': 'test',
    'AWS_DEFAULT_REGION': os.environ.get('AWS_DEFAULT_REGION', 'us-west-2'),
}):
    import data_processing_api as _api


# ---------------------------------------------------------------------------
# Helpers shared with the route tests
# ---------------------------------------------------------------------------

CATALOG = [
    {'vss_path': 'Vehicle.Speed', 'signal_id': 66},
    {'vss_path': 'Vehicle.OBD.EngineSpeed', 'signal_id': 56},
    {'vss_path': 'Vehicle.Cms.Custom', 'signal_id': 1350},
]


class _CatalogTable:
    def __init__(self):
        self.calls = []

    def scan(self, **kwargs):
        self.calls.append(kwargs)
        return {'Items': [dict(it) for it in CATALOG]}


class _DecoderTable:
    def __init__(self):
        self.writes = []

    def put_item(self, Item):
        self.writes.append(dict(Item))

    def batch_writer(self):
        table = self

        class _Batch:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def put_item(self, Item):
                table.writes.append(dict(Item))

        return _Batch()

    def signal_rows(self):
        return [w for w in self.writes if w.get('sk', '').startswith('SIGNAL_DECODER#')]


def _post_manifest(body):
    cat, dec = _CatalogTable(), _DecoderTable()
    with patch.object(_api, 'signal_catalog_table', cat), \
         patch.object(_api, 'decoder_table', dec):
        resp = _api.create_decoder_manifest({'httpMethod': 'POST', 'path': '/decoder-manifests',
                                             'body': json.dumps(body)})
    return resp, dec


def _ddb_roundtrip(item: dict) -> dict:
    """Simulate what DynamoDB returns: serialize to DDB wire format, then deserialize."""
    from boto3.dynamodb.types import TypeSerializer, TypeDeserializer
    s, d = TypeSerializer(), TypeDeserializer()
    return {k: d.deserialize(s.serialize(v)) for k, v in item.items()}


# ---------------------------------------------------------------------------
# G1: _decoder_payload_params dispatch
# ---------------------------------------------------------------------------

def test_payload_params_dict_input():
    """A dict/Mapping payload is normalized and returned directly."""
    row = {
        'fullyQualifiedName': 'Vehicle.Speed',
        'signalDecoderPayload': {'messageId': Decimal('291'), 'startBit': Decimal('0'), 'length': Decimal('16')},
        'signalDecoderPayloadType': 'JSON',
    }
    params = _decoder_payload_params(row)
    assert type(params['messageId']) is int
    assert params['messageId'] == 291
    assert type(params['startBit']) is int


def test_payload_params_json_string():
    """A string payload with signalDecoderPayloadType==JSON is parsed as JSON."""
    row = {
        'fullyQualifiedName': 'Vehicle.Speed',
        'signalDecoderPayload': json.dumps({'messageId': 291, 'startBit': 0, 'length': 16}),
        'signalDecoderPayloadType': 'JSON',
    }
    params = _decoder_payload_params(row)
    assert params['messageId'] == 291


def test_payload_params_json_string_requires_type_flag():
    """A string payload WITHOUT signalDecoderPayloadType==JSON is treated as base64-zstd, not JSON.
    This catches the mutant 'signalDecoderPayloadType ignored for a JSON string'.
    """
    # A naked JSON string (no type flag) must NOT be parsed as JSON — it must try base64 decode
    # and fail (the JSON text is not valid base64).
    row = {
        'fullyQualifiedName': 'Vehicle.Speed',
        'signalDecoderPayload': json.dumps({'messageId': 291}),
        # signalDecoderPayloadType absent → defaults to '' → not 'JSON'
    }
    with pytest.raises(Exception):
        _decoder_payload_params(row)


def test_payload_params_base64_zstd_string():
    """A base64-zstd string with no type flag follows the seed-row path."""
    params = {'messageId': 291, 'startBit': 0, 'length': 16}
    payload_b64 = base64.b64encode(
        zstandard.ZstdCompressor().compress(json.dumps(params).encode())
    ).decode()
    row = {
        'fullyQualifiedName': 'Vehicle.Speed',
        'signalDecoderPayload': payload_b64,
    }
    result = _decoder_payload_params(row)
    assert result == params


def test_payload_params_bytes_input():
    """Raw zstd bytes are decompressed."""
    params = {'messageId': 100, 'startBit': 8, 'length': 8}
    compressed = zstandard.ZstdCompressor().compress(json.dumps(params).encode())
    row = {
        'fullyQualifiedName': 'Vehicle.Speed',
        'signalDecoderPayload': compressed,
    }
    result = _decoder_payload_params(row)
    assert result == params


def test_payload_params_binary_wrapper():
    """boto3.dynamodb.types.Binary is unwrapped via .value before decompressing."""
    from boto3.dynamodb.types import Binary

    params = {'messageId': 5, 'startBit': 0, 'length': 8}
    compressed = zstandard.ZstdCompressor().compress(json.dumps(params).encode())
    row = {
        'fullyQualifiedName': 'Vehicle.Speed',
        'signalDecoderPayload': Binary(compressed),
    }
    result = _decoder_payload_params(row)
    assert result == params


@pytest.mark.parametrize('bad_payload', [None, [], 42])
def test_payload_params_bad_inputs_raise(bad_payload):
    """None, list, or other unsupported types raise RuntimeError naming the FQN."""
    row = {'fullyQualifiedName': 'Vehicle.Speed', 'signalDecoderPayload': bad_payload}
    with pytest.raises(RuntimeError, match='Vehicle.Speed'):
        _decoder_payload_params(row)


# ---------------------------------------------------------------------------
# G2: Decimal normalization
# ---------------------------------------------------------------------------

def test_decimal_normalization():
    """Integral Decimal → int (exact Python type), non-integral → float, bools unchanged."""
    row = {
        'fullyQualifiedName': 'Vehicle.Speed',
        'signalDecoderPayload': {
            'messageId': Decimal('291'),
            'startBit': Decimal('0'),
            'length': Decimal('16'),
            'factor': Decimal('0.5'),
            'isSigned': False,  # bool — must stay bool
        },
        'signalDecoderPayloadType': 'JSON',
    }
    params = _decoder_payload_params(row)

    assert type(params['messageId']) is int, 'integral Decimal → int'
    assert params['messageId'] == 291
    assert type(params['startBit']) is int
    assert type(params['length']) is int
    assert type(params['factor']) is float, 'non-integral Decimal → float'
    assert params['factor'] == 0.5
    assert type(params['isSigned']) is bool, 'bool stays bool'
    assert params['isSigned'] is False


# ---------------------------------------------------------------------------
# G3: Contract test — route → DDB round-trip → generator → build_manifest
# ---------------------------------------------------------------------------

_CAN_REQ = {'messageId': 291, 'startBit': 0, 'length': 16, 'factor': 0.5, 'offset': -40.0,
            'isSigned': True, 'isBigEndian': True}
_OBD_REQ = {'pidResponseLength': 4, 'serviceMode': 1, 'pid': 12,
            'startByte': 0, 'byteLength': 2, 'bitRightShift': 0,
            'bitMaskLength': 16, 'scaling': 0.25, 'offset': -40.0, 'isSigned': True}

_REQUEST_BODY = {
    'name': 'contract-test',
    'networkInterfaces': [
        {'interfaceId': '1', 'type': 'CAN_INTERFACE', 'canInterface': {}},
        {'interfaceId': '2', 'type': 'OBD_INTERFACE', 'obdInterface': {}},
    ],
    'signalDecoders': [
        {'fullyQualifiedName': 'Vehicle.Speed', 'type': 'CAN_SIGNAL_DECODER',
         'interfaceId': '1', 'canSignal': _CAN_REQ},
        {'fullyQualifiedName': 'Vehicle.OBD.EngineSpeed', 'type': 'OBD_SIGNAL',
         'interfaceId': '2', 'obdSignal': _OBD_REQ},
        {'fullyQualifiedName': 'Vehicle.Cms.Custom', 'type': 'CUSTOM_DECODING_SIGNAL',
         'interfaceId': '3'},
    ],
}

_CATALOG_IDS = {'Vehicle.Speed': 66, 'Vehicle.OBD.EngineSpeed': 56, 'Vehicle.Cms.Custom': 1350}


def test_contract_route_to_build_manifest():
    """Full round-trip: create_decoder_manifest → DDB → generator → build_manifest."""
    resp, dec = _post_manifest(_REQUEST_BODY)
    assert json.loads(resp['body'])['signalCount'] == 3, json.loads(resp['body'])

    # Simulate DDB round-trip (TypeSerializer → TypeDeserializer converts floats to Decimal)
    all_rows = [_ddb_roundtrip(row) for row in dec.signal_rows()]

    can_rows = can_rows_from_items(all_rows, _CATALOG_IDS)
    obd_rows = obd_rows_from_items(all_rows, _CATALOG_IDS)
    custom_rows = custom_rows_from_items(all_rows, _CATALOG_IDS)

    # Build the manifest — raises if any field is a Decimal (protobuf rejects Decimal)
    m = build_manifest(dm_pb2, can_rows, custom_rows, obd_rows=obd_rows,
                       manifest_name='contract-test')

    # Verify CAN signal fields
    assert len(m.can_signals) == 1
    cs = m.can_signals[0]
    assert cs.signal_id == _CATALOG_IDS['Vehicle.Speed']
    assert cs.message_id == _CAN_REQ['messageId']
    assert cs.start_bit == _CAN_REQ['startBit']
    assert cs.length == _CAN_REQ['length']
    assert abs(cs.factor - _CAN_REQ['factor']) < 1e-9
    assert abs(cs.offset - _CAN_REQ['offset']) < 1e-9
    assert cs.is_signed == _CAN_REQ['isSigned']
    assert cs.is_big_endian == _CAN_REQ['isBigEndian']

    # Verify OBD signal fields
    obd_sigs = [s for s in m.obd_pid_signals]
    assert len(obd_sigs) == 1
    obs = obd_sigs[0]
    assert obs.signal_id == _CATALOG_IDS['Vehicle.OBD.EngineSpeed']
    assert obs.pid_response_length == _OBD_REQ['pidResponseLength']
    assert obs.service_mode == _OBD_REQ['serviceMode']
    assert obs.pid == _OBD_REQ['pid']
    assert abs(obs.scaling - _OBD_REQ['scaling']) < 1e-9
    assert abs(obs.offset - _OBD_REQ['offset']) < 1e-9
    assert obs.start_byte == _OBD_REQ['startByte']
    assert obs.byte_length == _OBD_REQ['byteLength']
    assert obs.bit_right_shift == _OBD_REQ['bitRightShift']
    assert obs.bit_mask_length == _OBD_REQ['bitMaskLength']
    assert obs.is_signed == _OBD_REQ['isSigned']

    # Stored CAN payload equals request's known fields exactly (K1/K2/K6 would fail here)
    can_ddb_row = next(r for r in all_rows if r.get('signalDecoderType') == 'CAN_SIGNAL_DECODER')
    can_p = can_ddb_row['signalDecoderPayload']
    can_expected = {k: (Decimal(str(_CAN_REQ[k])) if isinstance(_CAN_REQ[k], (int, float)) and not isinstance(_CAN_REQ[k], bool)
                        else _CAN_REQ[k])
                   for k in _api._CAN_KNOWN_FIELDS if k in _CAN_REQ}
    assert can_p == can_expected

    obd_ddb_row = next(r for r in all_rows if r.get('signalDecoderType') == 'OBD_SIGNAL')
    obd_p = obd_ddb_row['signalDecoderPayload']
    obd_expected = {k: (Decimal(str(_OBD_REQ[k])) if isinstance(_OBD_REQ[k], (int, float)) and not isinstance(_OBD_REQ[k], bool)
                        else _OBD_REQ[k])
                   for k in _api._OBD_KNOWN_FIELDS if k in _OBD_REQ}
    assert obd_p == obd_expected

    # Custom signal appears in custom_decoding_signals (after the 9 UDS DTC constants)
    custom_fqns = {s.custom_decoding_id for s in m.custom_decoding_signals}
    assert 'Vehicle.Cms.Custom' in custom_fqns


# ---------------------------------------------------------------------------
# G4: seed-format row (base64 zstd) still works unchanged
# ---------------------------------------------------------------------------

def test_seed_format_still_works():
    """A base64-zstd CAN row (the seed_decoder_and_campaign.py format) is unchanged."""
    _PARAMS = {"messageId": 291, "startBit": 0, "length": 16, "factor": 1.0, "offset": 0.0}
    payload_b64 = base64.b64encode(
        zstandard.ZstdCompressor().compress(json.dumps(_PARAMS).encode())
    ).decode()

    row = {
        'fullyQualifiedName': 'Vehicle.Speed',
        'signalDecoderPayload': payload_b64,
        'interfaceId': '1',
    }
    rows = can_rows_from_items([row], {'Vehicle.Speed': 66})
    assert len(rows) == 1
    fqn, sid, iface, params = rows[0]
    assert fqn == 'Vehicle.Speed'
    assert sid == 66
    assert params == _PARAMS


# Architect addition (review of 05239ec9d): a JSON-string payload must be an object.
@pytest.mark.parametrize('payload', ['[1, 2]', '"text"', '3'])
def test_json_string_payload_that_is_not_an_object_raises_naming_the_fqn(payload):
    row = {'fullyQualifiedName': 'Vehicle.Speed', 'signalDecoderPayloadType': 'JSON', 'signalDecoderPayload': payload}
    with pytest.raises(RuntimeError, match='Vehicle.Speed'):
        _decoder_payload_params(row)


# ---------------------------------------------------------------------------
# W1: uint32 upper bound (U1) and interfaceId string check (U2) — route→build
# ---------------------------------------------------------------------------

def test_uint32_max_accepted_and_builds():
    """0xFFFFFFFF is accepted by the route and builds with build_manifest (control for U1)."""
    body = {
        'name': 'uint32-max-test',
        'networkInterfaces': [{'interfaceId': '1', 'type': 'CAN_INTERFACE', 'canInterface': {}}],
        'signalDecoders': [{
            'fullyQualifiedName': 'Vehicle.Speed', 'type': 'CAN_SIGNAL_DECODER',
            'interfaceId': '1',
            'canSignal': {'messageId': 0xFFFFFFFF, 'startBit': 0, 'length': 16}
        }]
    }
    resp, dec = _post_manifest(body)
    assert resp['statusCode'] == 201, json.loads(resp['body'])
    all_rows = [_ddb_roundtrip(row) for row in dec.signal_rows()]
    can_rows = can_rows_from_items(all_rows, _CATALOG_IDS)
    m = build_manifest(dm_pb2, can_rows, [], manifest_name='uint32-max-test')
    assert len(m.can_signals) == 1
    assert m.can_signals[0].message_id == 0xFFFFFFFF


def test_non_empty_string_interface_id_accepted_and_builds():
    """A non-default string interfaceId is accepted and the row stores that string (U2 control)."""
    body = {
        'name': 'iface-id-test',
        'networkInterfaces': [{'interfaceId': 'can0', 'type': 'CAN_INTERFACE', 'canInterface': {}}],
        'signalDecoders': [{
            'fullyQualifiedName': 'Vehicle.Speed', 'type': 'CAN_SIGNAL_DECODER',
            'interfaceId': 'can0',
            'canSignal': {'messageId': 291, 'startBit': 0, 'length': 16}
        }]
    }
    resp, dec = _post_manifest(body)
    assert resp['statusCode'] == 201, json.loads(resp['body'])
    row = dec.signal_rows()[0]
    assert row['interfaceId'] == 'can0'
