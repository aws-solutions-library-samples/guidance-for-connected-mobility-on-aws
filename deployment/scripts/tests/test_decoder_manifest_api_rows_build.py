# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Generator: _decoder_payload_params reads JSON map rows written by create_decoder_manifest.

Covers Generator MUSTs from issues/2026-12-08-decoder-manifest-json-rows-unbuildable:
  G1 _decoder_payload_params dispatches dict→normalize, str+JSON→parse, str+zstd→decode, bytes→decompress
  G2 Decimal normalization: integral → int, other → float, bools stay bools
  G3 (removed by retire spec D6, T7.5: POST /decoder-manifests writes the metadata record only, so the
     API-rows → build round trip no longer exists; rows come from the seed, which G4 covers)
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
# Request fixtures (the G3 route → build round-trip tests were removed by retire spec D6/T7.5;
# what remains below uses them only where a test still names them)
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
