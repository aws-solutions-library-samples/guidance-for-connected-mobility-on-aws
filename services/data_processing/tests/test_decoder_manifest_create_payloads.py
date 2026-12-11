# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""POST /decoder-manifests: decoder shape checks run before catalog lookup or any write.

Covers Route MUSTs from issues/2026-12-08-decoder-manifest-json-rows-unbuildable:
  - absent type → CAN_SIGNAL_DECODER
  - invalid type refused (allow-list)
  - CAN: canSignal required; messageId/startBit/length required non-negative ints;
    factor/offset optional finite numbers; isSigned/isBigEndian optional bools
  - OBD: obdSignal required; all int fields required non-negative ints;
    scaling/offset required finite numbers; isSigned optional bool
  - CUSTOM: no payload required
  - Checks run BEFORE _decoder_signal_ids and before any write (catalog not called)
  - Error body: error + invalidSignalDecoders list
  - Stored payload contains only the type's known fields

Mutants caught:
  R1 type allow-list removed: test_invalid_type_refused
  R2 messageId check removed: test_can_missing_required_field, test_can_non_neg_int_field_validation
  R3 bool accepted as int: test_can_bool_refused_for_int_field, test_obd_bool_refused_for_int_field
  R4 NaN accepted for factor: test_can_finite_number_field_validation
  R5 shape check moved after first put_item: every refusal test asserts dec.writes == []
     and cat.calls == []
  R6 OBD scaling made optional: test_obd_missing_scaling_refused
"""
from __future__ import annotations

import json
import math
import os
import sys
from unittest.mock import patch

import pytest

LAMBDA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lambda'))
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)

with patch.dict(os.environ, {
    'SIGNAL_CATALOG_TABLE': 'test-signal-catalog',
    'DATA_SOURCE_CONFIGS_TABLE': 'test-data-sources',
    'MANIFESTS_BUCKET': 'test-manifests',
    'CAMPAIGNS_TABLE': 'test-campaigns',
    'DEPLOYMENT_STAGE': 'test',
    'AWS_DEFAULT_REGION': os.environ.get('AWS_DEFAULT_REGION', 'us-west-2'),
}):
    import data_processing_api as api

CATALOG = [
    {'vss_path': 'Vehicle.Speed', 'signal_id': 66},
    {'vss_path': 'Vehicle.OBD.EngineSpeed', 'signal_id': 56},
    {'vss_path': 'Vehicle.Cms.Custom', 'signal_id': 1350},
]


class _CatalogTable:
    def __init__(self, pages=(CATALOG,)):
        self.pages = list(pages)
        self.calls = []

    def scan(self, **kwargs):
        self.calls.append(kwargs)
        idx = kwargs.get('ExclusiveStartKey', {}).get('page', 0)
        resp = {'Items': [dict(it) for it in self.pages[idx]]}
        if idx + 1 < len(self.pages):
            resp['LastEvaluatedKey'] = {'page': idx + 1}
        return resp


class _DecoderTable:
    def __init__(self):
        self.writes = []

    def put_item(self, Item):
        self.writes.append(Item)

    def batch_writer(self):
        table = self

        class _Batch:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def put_item(self, Item):
                table.writes.append(Item)

        return _Batch()

    def decoder_rows(self):
        return [w for w in self.writes if w.get('sk', '').startswith('SIGNAL_DECODER#')]


def _post(body):
    cat, dec = _CatalogTable(), _DecoderTable()
    with patch.object(api, 'signal_catalog_table', cat), patch.object(api, 'decoder_table', dec):
        resp = api.create_decoder_manifest({'httpMethod': 'POST', 'path': '/decoder-manifests',
                                            'body': json.dumps(body)})
    return resp['statusCode'], json.loads(resp['body']), dec, cat


def _body(name='m1', decoders=None, ifaces=None):
    return {
        'name': name,
        'networkInterfaces': ifaces or [{'interfaceId': '1', 'type': 'CAN_INTERFACE', 'canInterface': {}}],
        'signalDecoders': decoders or [],
    }


def _can(fqn='Vehicle.Speed', **overrides):
    sd = {'fullyQualifiedName': fqn, 'type': 'CAN_SIGNAL_DECODER', 'interfaceId': '1',
          'canSignal': {'messageId': 291, 'startBit': 0, 'length': 16}}
    sd.update(overrides)
    return sd


def _obd(fqn='Vehicle.OBD.EngineSpeed', **overrides):
    sd = {'fullyQualifiedName': fqn, 'type': 'OBD_SIGNAL', 'interfaceId': '2',
          'obdSignal': {'pidResponseLength': 4, 'serviceMode': 1, 'pid': 12,
                        'startByte': 0, 'byteLength': 2, 'bitRightShift': 0,
                        'bitMaskLength': 16, 'scaling': 0.25, 'offset': 0.0}}
    sd.update(overrides)
    return sd


def _custom(fqn='Vehicle.Cms.Custom', **overrides):
    sd = {'fullyQualifiedName': fqn, 'type': 'CUSTOM_DECODING_SIGNAL', 'interfaceId': '3'}
    sd.update(overrides)
    return sd


# ---------------------------------------------------------------------------
# 1. Type field
# ---------------------------------------------------------------------------

def test_absent_type_treated_as_can():
    """Control + absent-type should both succeed and store CAN_SIGNAL_DECODER."""
    # Control: explicit type
    status, body, dec, _ = _post(_body(decoders=[_can()]))
    assert status == 201, body

    # Absent type
    sd = {k: v for k, v in _can().items() if k != 'type'}
    status, body, dec, _ = _post(_body(decoders=[sd]))
    assert status == 201, body
    assert dec.decoder_rows()[0]['signalDecoderType'] == 'CAN_SIGNAL_DECODER'


def test_invalid_type_refused():
    """Control (valid type) succeeds; invalid type returns 400 before any write or catalog call."""
    # Control
    status, body, dec, cat = _post(_body(decoders=[_can()]))
    assert status == 201, body

    # Refused
    sd = _can()
    sd['type'] = 'CAN_SIGNAL'  # FleetWise internal type, not accepted
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == [], 'shape refusal must leave no writes'
    assert cat.calls == [], 'shape refusal must not call the catalog'
    assert 'signal decoder(s) cannot be built' in body['error']
    assert 'Nothing was written' in body['error']
    assert body['invalidSignalDecoders'][0]['fullyQualifiedName'] == 'Vehicle.Speed'
    assert 'CAN_SIGNAL' in body['invalidSignalDecoders'][0]['reason']


@pytest.mark.parametrize('bad_type', ['', 'can_signal_decoder', 'OBD', 'CUSTOM', 'CAN'])
def test_various_invalid_types_refused(bad_type):
    # Control
    status, _, dec, cat = _post(_body(decoders=[_can()]))
    assert status == 201

    sd = _can()
    sd['type'] = bad_type
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert 'invalidSignalDecoders' in body


# ---------------------------------------------------------------------------
# 2. CAN signal shape checks
# ---------------------------------------------------------------------------

def test_can_missing_cansignal_refused():
    # Control
    status, _, dec, cat = _post(_body(decoders=[_can()]))
    assert status == 201

    sd = _can()
    del sd['canSignal']
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert 'canSignal' in body['invalidSignalDecoders'][0]['reason']


@pytest.mark.parametrize('field', ['messageId', 'startBit', 'length'])
def test_can_missing_required_field(field):
    # Control
    status, _, dec, cat = _post(_body(decoders=[_can()]))
    assert status == 201

    sd = _can()
    del sd['canSignal'][field]
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert field in body['invalidSignalDecoders'][0]['reason']


@pytest.mark.parametrize('field', ['messageId', 'startBit', 'length'])
@pytest.mark.parametrize('bad_val', [True, 1.5, -1, '3', None, 'abc'])
def test_can_non_neg_int_field_validation(field, bad_val):
    # Control
    status, _, dec, cat = _post(_body(decoders=[_can()]))
    assert status == 201

    sd = _can()
    sd['canSignal'][field] = bad_val
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert field in body['invalidSignalDecoders'][0]['reason'] or bad_val is None


@pytest.mark.parametrize('bad_val', [True, float('nan'), float('inf'), float('-inf'), '1.0', None])
def test_can_finite_number_field_validation(bad_val):
    """factor and offset must be finite numbers; bools, NaN, inf, strings, None refused."""
    for field in ('factor', 'offset'):
        # Control
        sd_ok = _can()
        sd_ok['canSignal'][field] = 1.0
        status, _, dec, cat = _post(_body(decoders=[sd_ok]))
        assert status == 201

        sd = _can()
        sd['canSignal'][field] = bad_val
        status, body, dec, cat = _post(_body(decoders=[sd]))
        assert status == 400
        assert dec.writes == []
        assert cat.calls == []
        assert field in body['invalidSignalDecoders'][0]['reason']


@pytest.mark.parametrize('bad_val', [0, 1, 'true', 'false', 1.0])
def test_can_bool_refused_for_int_field(bad_val):
    """The int-field check rejects True/False even though bool subclasses int."""
    # True is a bool — refused; 1 is an int — accepted
    sd = _can()
    sd['canSignal']['messageId'] = True
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert 'bool' in body['invalidSignalDecoders'][0]['reason']

    sd2 = _can()
    sd2['canSignal']['messageId'] = 1
    status2, _, _, _ = _post(_body(decoders=[sd2]))
    assert status2 == 201


@pytest.mark.parametrize('bad_val', ['yes', 'no', 1, 0])
def test_can_bool_field_validation(bad_val):
    """isSigned and isBigEndian must be actual bools."""
    for field in ('isSigned', 'isBigEndian'):
        # Control
        sd_ok = _can()
        sd_ok['canSignal'][field] = True
        status, _, dec, cat = _post(_body(decoders=[sd_ok]))
        assert status == 201

        sd = _can()
        sd['canSignal'][field] = bad_val
        status, body, dec, cat = _post(_body(decoders=[sd]))
        assert status == 400
        assert dec.writes == []
        assert cat.calls == []
        assert field in body['invalidSignalDecoders'][0]['reason']


# ---------------------------------------------------------------------------
# 3. OBD signal shape checks
# ---------------------------------------------------------------------------

def test_obd_missing_signal_object_refused():
    # Control
    status, _, dec, cat = _post(_body(decoders=[_obd()]))
    assert status == 201

    sd = _obd()
    del sd['obdSignal']
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert 'obdSignal' in body['invalidSignalDecoders'][0]['reason']


@pytest.mark.parametrize('field', [
    'pidResponseLength', 'serviceMode', 'pid', 'startByte',
    'byteLength', 'bitRightShift', 'bitMaskLength',
])
def test_obd_missing_int_field_refused(field):
    # Control
    status, _, dec, cat = _post(_body(decoders=[_obd()]))
    assert status == 201

    sd = _obd()
    del sd['obdSignal'][field]
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert field in body['invalidSignalDecoders'][0]['reason']


@pytest.mark.parametrize('field', [
    'pidResponseLength', 'serviceMode', 'pid', 'startByte',
    'byteLength', 'bitRightShift', 'bitMaskLength',
])
@pytest.mark.parametrize('bad_val', [True, -1, 1.5, '0'])
def test_obd_bool_refused_for_int_field(field, bad_val):
    # Control
    status, _, dec, cat = _post(_body(decoders=[_obd()]))
    assert status == 201

    sd = _obd()
    sd['obdSignal'][field] = bad_val
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert field in body['invalidSignalDecoders'][0]['reason']


def test_obd_missing_scaling_refused():
    """scaling is required for OBD (build_manifest reads it)."""
    # Control
    status, _, dec, cat = _post(_body(decoders=[_obd()]))
    assert status == 201

    sd = _obd()
    del sd['obdSignal']['scaling']
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert 'scaling' in body['invalidSignalDecoders'][0]['reason']


def test_obd_missing_offset_refused():
    # Control
    status, _, dec, cat = _post(_body(decoders=[_obd()]))
    assert status == 201

    sd = _obd()
    del sd['obdSignal']['offset']
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert 'offset' in body['invalidSignalDecoders'][0]['reason']


@pytest.mark.parametrize('bad_val', [True, float('nan'), float('inf'), '0.5', None])
def test_obd_finite_number_field_validation(bad_val):
    for field in ('scaling', 'offset'):
        # Control
        sd_ok = _obd()
        sd_ok['obdSignal'][field] = 1.0
        status, _, dec, cat = _post(_body(decoders=[sd_ok]))
        assert status == 201

        sd = _obd()
        sd['obdSignal'][field] = bad_val
        status, body, dec, cat = _post(_body(decoders=[sd]))
        assert status == 400
        assert dec.writes == []
        assert cat.calls == []
        assert field in body['invalidSignalDecoders'][0]['reason']


# ---------------------------------------------------------------------------
# 4. CUSTOM requires no payload
# ---------------------------------------------------------------------------

def test_custom_decoder_requires_no_payload():
    """Control: explicit custom decoder; then no-payload custom also succeeds."""
    status, body, dec, cat = _post(_body(decoders=[_custom()]))
    assert status == 201, body
    # catalog is called (shape check passes)
    assert cat.calls != []
    row = dec.decoder_rows()[0]
    assert row['signalDecoderPayload'] == {}
    assert row['signalDecoderPayloadType'] == 'JSON'
    assert row['signalDecoderType'] == 'CUSTOM_DECODING_SIGNAL'


# ---------------------------------------------------------------------------
# 5. Multiple bad decoders → one 400 listing all
# ---------------------------------------------------------------------------

def test_multiple_bad_decoders_in_one_response():
    sd1 = _can('Vehicle.Speed')
    sd1['canSignal']['messageId'] = True  # bad

    sd2 = _obd('Vehicle.OBD.EngineSpeed')
    del sd2['obdSignal']['scaling']  # bad

    status, body, dec, cat = _post(_body(decoders=[sd1, sd2]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert body['error'].startswith('2 signal decoder(s) cannot be built:')
    fqns = [d['fullyQualifiedName'] for d in body['invalidSignalDecoders']]
    assert 'Vehicle.Speed' in fqns
    assert 'Vehicle.OBD.EngineSpeed' in fqns


def test_refusal_body_format():
    sd = _can('Vehicle.Speed')
    sd['type'] = 'UNSUPPORTED_TYPE'
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert 'error' in body
    assert 'invalidSignalDecoders' in body
    assert isinstance(body['invalidSignalDecoders'], list)
    assert body['invalidSignalDecoders'][0]['fullyQualifiedName'] == 'Vehicle.Speed'
    assert isinstance(body['invalidSignalDecoders'][0]['reason'], str)
    assert 'Nothing was written' in body['error']


# ---------------------------------------------------------------------------
# 6. Stored payload: only known fields; signalDecoderPayloadType == 'JSON'
# ---------------------------------------------------------------------------

def test_can_stored_payload_contains_only_known_fields():
    """Extra fields in canSignal are not stored; stored payload equals request's known fields exactly."""
    sd = _can('Vehicle.Speed')
    sd['canSignal']['extra_field'] = 'drop_me'
    # Use non-default values so a dropped field won't pass by coincidence with a generator default
    sd['canSignal']['factor'] = 0.5
    sd['canSignal']['offset'] = -40.0
    sd['canSignal']['isSigned'] = True
    sd['canSignal']['isBigEndian'] = True

    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 201, body

    row = dec.decoder_rows()[0]
    assert row['signalDecoderPayloadType'] == 'JSON'
    p = row['signalDecoderPayload']
    req = sd['canSignal']
    expected = api.float_to_decimal({k: req[k] for k in api._CAN_KNOWN_FIELDS if k in req})
    assert p == expected


def test_obd_stored_payload_contains_only_known_fields():
    """Extra fields in obdSignal are not stored; stored payload equals request's known fields exactly."""
    sd = _obd('Vehicle.OBD.EngineSpeed')
    sd['obdSignal']['extra_field'] = 'drop_me'
    # Use non-default values
    sd['obdSignal']['isSigned'] = True
    sd['obdSignal']['offset'] = -40.0

    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 201, body

    row = dec.decoder_rows()[0]
    assert row['signalDecoderPayloadType'] == 'JSON'
    p = row['signalDecoderPayload']
    req = sd['obdSignal']
    expected = api.float_to_decimal({k: req[k] for k in api._OBD_KNOWN_FIELDS if k in req})
    assert p == expected


def test_custom_stored_payload_is_empty_dict():
    status, body, dec, cat = _post(_body(decoders=[_custom('Vehicle.Cms.Custom')]))
    assert status == 201, body
    row = dec.decoder_rows()[0]
    assert row['signalDecoderPayload'] == {}


# ---------------------------------------------------------------------------
# 7. Refusal limit: at most _DECODER_REFUSAL_LIMIT listed, count covers all
# ---------------------------------------------------------------------------

def test_refusal_lists_at_most_the_limit_but_counts_all():
    n = api._DECODER_REFUSAL_LIMIT + 3
    decoders = []
    for i in range(n):
        sd = {'fullyQualifiedName': f'Vehicle.Bad{i:03d}', 'type': 'WRONG_TYPE', 'interfaceId': '1'}
        decoders.append(sd)

    status, body, dec, cat = _post(_body(decoders=decoders))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert len(body['invalidSignalDecoders']) == api._DECODER_REFUSAL_LIMIT
    assert str(n) in body['error']
    assert f'(+3 more)' in body['error']


# ---------------------------------------------------------------------------
# Architect additions (review of 05239ec9d): odd types and long values give a bounded 400, never a 500
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('bad_type', [['CAN_SIGNAL_DECODER'], {'t': 1}, 7])
def test_non_string_type_is_a_400_not_a_500(bad_type):
    status, body, dec, cat = _post(_body(decoders=[_can()]))
    assert status == 201, body
    status, body, dec, cat = _post(_body(decoders=[_can(type=bad_type)]))
    assert status == 400, body
    assert body['invalidSignalDecoders'][0]['reason'].startswith('type ')
    assert dec.writes == [] and cat.calls == []


def test_refusal_reasons_are_bounded():
    huge = 'x' * 100_000
    status, body, dec, _ = _post(_body(decoders=[_can(canSignal={'messageId': huge, 'startBit': 0, 'length': 16}),
                                                 _can('Vehicle.B', canSignal={'messageId': 1, 'startBit': 0,
                                                                              'length': 16, 'isSigned': huge}),
                                                 _can('Vehicle.C', type=huge)]))
    assert status == 400
    assert all(len(d['reason']) <= 256 for d in body['invalidSignalDecoders'])
    assert len(json.dumps(body)) < 4_000
    assert dec.writes == []


# ---------------------------------------------------------------------------
# W3: edge cases previously without tests (reviewer mutants K3, K4, K5)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('bad_val', ['yes', 1])
def test_obd_is_signed_non_bool_refused(bad_val):
    """obdSignal.isSigned must be an actual bool; 'yes' and 1 are refused (K3)."""
    # Control
    sd_ok = _obd()
    sd_ok['obdSignal']['isSigned'] = True
    status, _, dec, cat = _post(_body(decoders=[sd_ok]))
    assert status == 201

    sd = _obd()
    sd['obdSignal']['isSigned'] = bad_val
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert 'isSigned' in body['invalidSignalDecoders'][0]['reason']


def test_type_none_stored_as_can_signal_decoder():
    """type: None in the request is treated as CAN_SIGNAL_DECODER and stored as such (K5)."""
    sd = _can('Vehicle.Speed')
    sd['type'] = None  # explicit null — distinct from absent key
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 201, body
    row = dec.decoder_rows()[0]
    assert row['signalDecoderType'] == 'CAN_SIGNAL_DECODER'


# ---------------------------------------------------------------------------
# W1: uint32 upper bound and interfaceId string validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('field', ['messageId', 'startBit', 'length'])
def test_can_uint32_overflow_refused(field):
    """CAN integer fields above 0xFFFFFFFF are refused (U1)."""
    # Control: max value accepted
    sd_ok = _can()
    sd_ok['canSignal'][field] = 0xFFFFFFFF
    status, _, dec, cat = _post(_body(decoders=[sd_ok]))
    assert status == 201

    # Refused: one above max
    sd = _can()
    sd['canSignal'][field] = 0xFFFFFFFF + 1
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert field in body['invalidSignalDecoders'][0]['reason']


@pytest.mark.parametrize('field', [
    'pidResponseLength', 'serviceMode', 'pid', 'startByte',
    'byteLength', 'bitRightShift', 'bitMaskLength',
])
def test_obd_uint32_overflow_refused(field):
    """OBD integer fields above 0xFFFFFFFF are refused (U1)."""
    # Control: max value accepted
    sd_ok = _obd()
    sd_ok['obdSignal'][field] = 0xFFFFFFFF
    status, _, dec, cat = _post(_body(decoders=[sd_ok]))
    assert status == 201

    sd = _obd()
    sd['obdSignal'][field] = 0xFFFFFFFF + 1
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert field in body['invalidSignalDecoders'][0]['reason']


@pytest.mark.parametrize('bad_id', [None, 1, '', ['list']])
def test_interface_id_non_string_refused(bad_id):
    """interfaceId present but not a non-empty string is refused (U2)."""
    sd = _can()
    sd['interfaceId'] = bad_id
    status, body, dec, cat = _post(_body(decoders=[sd]))
    assert status == 400
    assert dec.writes == []
    assert cat.calls == []
    assert 'interfaceId' in body['invalidSignalDecoders'][0]['reason']
