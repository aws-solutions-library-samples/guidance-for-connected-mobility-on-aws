# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""POST /decoder-manifests: every decoder row takes its signal's ID from the signal catalog.

The old code wrote each row's 1-based position in FQN order as its ``signalId``, which could be another
catalog signal's ID (issues/2026-12-07-api-decoder-manifest-positional-ids). A request naming a signal the
catalog can't give an ID is refused with 400 before anything is written.

Mutants (each caught here): A1/A1b position restored (``'signalId': idx``, JSON/DBC); A2 position as the fallback
for an unknown FQN; A3/A3b a write before the check (JSON/DBC); A4 one catalog page only; A5 the request's signalId
not compared; A6 ``int()`` instead of the non-negative-integer check; A7 ambiguous vss_path keeps the first ID;
A8 two FQNs sharing an ID allowed; A9 FQN-string check removed; A10 duplicate FQNs allowed; A11 request signalId
compared raw; A12 ambiguous reported as unknown; A13/A14 DBC vssMapping checks removed.
The DBC mutants (A1b, A3b, A13, A14) were retired with the DBC path on 2026-12-08; see the DBC section.

Since spec 2026-12-07-retire-cms-fleet-model D6, POST writes the metadata record only (rows come from the seed's DBC),
so the catalog-ID checks are request checks: accepted cases assert 201 with no SIGNAL_DECODER# row (A1/A2 no longer
apply), refused cases still assert nothing was written.
"""
from __future__ import annotations

import base64
import json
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

# Catalog IDs chosen so that every FQN-order position (1, 2, 3) is wrong, and 1 belongs to another signal.
CATALOG = [
    {'vss_path': 'Vehicle.ABS.IsActive', 'signal_id': 1},
    {'vss_path': 'Vehicle.Cms.Custom', 'signal_id': 1350},
    {'vss_path': 'Vehicle.OBD.EngineSpeed', 'signal_id': 56},
    {'vss_path': 'Vehicle.Speed', 'signal_id': 66},
]


class _CatalogTable:
    """Scan fake serving ``pages`` in order by ExclusiveStartKey."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def scan(self, **kwargs):
        self.calls.append(kwargs)
        assert len(self.calls) <= 20, 'scan cursor not advancing'
        idx = kwargs.get('ExclusiveStartKey', {}).get('page', 0)
        resp = {'Items': [dict(it) for it in self.pages[idx]]}
        if idx + 1 < len(self.pages):
            resp['LastEvaluatedKey'] = {'page': idx + 1}
        return resp


class _DecoderTable:
    """Records every write: put_item and batch_writer().put_item."""

    def __init__(self):
        self.writes = []

    def get_item(self, **_kw):
        return {}   # no existing metadata record

    def put_item(self, Item, **_kw):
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

    def decoder_ids(self):
        return {w['fullyQualifiedName']: w['signalId'] for w in self.writes if w['sk'].startswith('SIGNAL_DECODER#')}

    def metadata_only(self, name='m1'):
        """POST wrote exactly the metadata record (spec 2026-12-07-retire-cms-fleet-model D6)."""
        return [w['sk'] for w in self.writes] == [f'DECODER#{name}']


def _post(body, catalog_pages=(CATALOG,)):
    cat, dec = _CatalogTable(list(catalog_pages)), _DecoderTable()
    with patch.object(api, 'signal_catalog_table', cat), patch.object(api, 'decoder_table', dec):
        resp = api.create_decoder_manifest({'httpMethod': 'POST', 'path': '/decoder-manifests',
                                            'body': json.dumps(body)})
    return resp['statusCode'], json.loads(resp['body']), dec, cat


def _decoder(fqn, kind='CAN_SIGNAL_DECODER', **extra):
    if kind == 'OBD_SIGNAL':
        sd = {'fullyQualifiedName': fqn, 'type': kind, 'interfaceId': '1',
              'obdSignal': {'pidResponseLength': 1, 'serviceMode': 1, 'pid': 0,
                            'startByte': 0, 'byteLength': 1, 'bitRightShift': 0,
                            'bitMaskLength': 8, 'scaling': 1.0, 'offset': 0.0}}
    elif kind == 'CUSTOM_DECODING_SIGNAL':
        sd = {'fullyQualifiedName': fqn, 'type': kind, 'interfaceId': '1'}
    else:
        sd = {'fullyQualifiedName': fqn, 'type': kind, 'interfaceId': '1',
              'canSignal': {'messageId': 100, 'startBit': 0, 'length': 16}}
    sd.update(extra)
    return sd


def _json_body(*decoders):
    return {'name': 'm1', 'networkInterfaces': [{'interfaceId': '1', 'type': 'CAN_INTERFACE', 'canInterface': {}}],
            'signalDecoders': list(decoders)}


# --- JSON (FleetWise) path ---------------------------------------------------------------------------------------

def test_json_can_obd_and_custom_with_catalog_ids_accepted_metadata_only():
    status, body, dec, _ = _post(_json_body(
        _decoder('Vehicle.Speed'),
        _decoder('Vehicle.OBD.EngineSpeed', 'OBD_SIGNAL'),
        _decoder('Vehicle.Cms.Custom', 'CUSTOM_DECODING_SIGNAL'),
    ))
    assert status == 201, body
    assert dec.decoder_ids() == {} and dec.metadata_only()   # D6: no SIGNAL_DECODER# rows; IDs only checked


def test_json_unknown_signal_refused_and_nothing_written():
    status, body, dec, _ = _post(_json_body(_decoder('Vehicle.Speed'), _decoder('Vehicle.Not.InCatalog', 'OBD_SIGNAL')))
    assert status == 400
    assert body['unknownSignals'] == ['Vehicle.Not.InCatalog']
    assert body['unknownSignalCount'] == 1
    assert 'Vehicle.Not.InCatalog' in body['error'] and 'Nothing was written' in body['error']
    assert dec.writes == [], 'a refused request must leave no metadata, interface or decoder row'


def test_json_request_signal_id_must_match_the_catalog():
    status, body, dec, _ = _post(_json_body(_decoder('Vehicle.Speed', signalId=3)))
    assert status == 400
    assert body['mismatchedSignals'] == [
        {'fullyQualifiedName': 'Vehicle.Speed', 'signalId': '3', 'catalogSignalId': 66}]
    assert 'Vehicle.Speed (3 vs 66)' in body['error']
    assert dec.writes == []

    status, body, dec, _ = _post(_json_body(_decoder('Vehicle.Speed', signalId=66)))
    assert status == 201, body
    assert dec.decoder_ids() == {} and dec.metadata_only()   # D6: no SIGNAL_DECODER# rows; IDs only checked


@pytest.mark.parametrize('bad', [None, '', 7, ['Vehicle.Speed']])
def test_json_decoder_without_an_fqn_string_refused(bad):
    sd = _decoder('Vehicle.Speed')
    sd['fullyQualifiedName'] = bad
    status, body, dec, _ = _post(_json_body(sd))
    assert status == 400
    assert dec.writes == []


def test_catalog_id_on_a_later_page_is_found():
    pages = ([{'vss_path': 'Vehicle.ABS.IsActive', 'signal_id': 1}], [], [{'vss_path': 'Vehicle.Speed', 'signal_id': 66}])
    status, body, dec, cat = _post(_json_body(_decoder('Vehicle.Speed')), catalog_pages=pages)
    assert status == 201, body
    assert dec.decoder_ids() == {} and dec.metadata_only()   # D6: no SIGNAL_DECODER# rows; IDs only checked
    assert len(cat.calls) == 3
    assert all(c['ProjectionExpression'] == 'vss_path, signal_id' for c in cat.calls)


@pytest.mark.parametrize('raw', ['5.5', -1, '-1', 'abc', True, None, 2.5])
def test_catalog_id_that_is_not_a_non_negative_integer_is_unknown(raw):
    row = {'vss_path': 'Vehicle.Speed'}
    if raw is not None:
        row['signal_id'] = raw
    status, body, dec, _ = _post(_json_body(_decoder('Vehicle.Speed')), catalog_pages=([row],))
    assert status == 400
    assert body['unknownSignals'] == ['Vehicle.Speed']
    assert dec.writes == []


def test_catalog_id_stored_as_a_digit_string_is_used():
    status, body, dec, _ = _post(_json_body(_decoder('Vehicle.Speed')),
                                 catalog_pages=([{'vss_path': 'Vehicle.Speed', 'signal_id': '66'}],))
    assert status == 201, body
    assert dec.decoder_ids() == {} and dec.metadata_only()   # D6: no SIGNAL_DECODER# rows; IDs only checked


def test_vss_path_with_two_different_catalog_ids_is_refused():
    pages = ([{'vss_path': 'Vehicle.Speed', 'signal_id': 66}, {'vss_path': 'Vehicle.Speed', 'signal_id': 67}],)
    status, body, dec, _ = _post(_json_body(_decoder('Vehicle.Speed')), catalog_pages=pages)
    assert status == 400
    assert body['ambiguousSignals'] == ['Vehicle.Speed']
    assert body['unknownSignals'] == []
    assert 'different signal IDs: Vehicle.Speed' in body['error']
    assert dec.writes == []


def test_alias_rows_with_the_same_vss_path_and_id_are_fine():
    pages = ([{'vss_path': 'Vehicle.Speed', 'signal_id': 66}, {'vss_path': 'Vehicle.Speed', 'signal_id': 66}],)
    status, body, dec, _ = _post(_json_body(_decoder('Vehicle.Speed')), catalog_pages=pages)
    assert status == 201, body
    assert dec.decoder_ids() == {} and dec.metadata_only()   # D6: no SIGNAL_DECODER# rows; IDs only checked


def test_two_signals_sharing_one_catalog_id_are_refused():
    pages = ([{'vss_path': 'Vehicle.Speed', 'signal_id': 66}, {'vss_path': 'Vehicle.SpeedCopy', 'signal_id': 66}],)
    status, body, dec, _ = _post(_json_body(_decoder('Vehicle.Speed'), _decoder('Vehicle.SpeedCopy')),
                                 catalog_pages=pages)
    assert status == 400
    assert body['sharedSignalIds'] == [{'signalId': 66, 'fullyQualifiedNames': ['Vehicle.Speed', 'Vehicle.SpeedCopy']}]
    assert '66 (Vehicle.Speed, Vehicle.SpeedCopy)' in body['error']
    assert dec.writes == []


def test_json_duplicate_fqn_is_refused_even_with_a_matching_last_signal_id():
    # requested_ids keeps the last entry, so without the duplicate check the first entry's 3 is never compared.
    status, body, dec, _ = _post(_json_body(_decoder('Vehicle.Speed', signalId=3), _decoder('Vehicle.Speed', signalId=66)))
    assert status == 400
    assert body['duplicateSignals'] == ['Vehicle.Speed']
    assert 'more than once: Vehicle.Speed' in body['error']
    assert dec.writes == []


def test_json_request_signal_id_as_a_digit_string_matches():
    status, body, dec, _ = _post(_json_body(_decoder('Vehicle.Speed', signalId='66')))
    assert status == 201, body
    assert dec.decoder_ids() == {} and dec.metadata_only()   # D6: no SIGNAL_DECODER# rows; IDs only checked


def test_refusal_lists_at_most_the_limit_but_counts_all():
    many = [_decoder(f'Vehicle.Unknown{i:03d}') for i in range(api._DECODER_REFUSAL_LIMIT + 5)]
    status, body, dec, _ = _post(_json_body(*many))
    assert status == 400
    assert len(body['unknownSignals']) == api._DECODER_REFUSAL_LIMIT
    assert body['unknownSignalCount'] == api._DECODER_REFUSAL_LIMIT + 5
    assert '(+5 more)' in body['error']
    assert f'Vehicle.Unknown{api._DECODER_REFUSAL_LIMIT - 1:03d}' in body['error']
    assert f'Vehicle.Unknown{api._DECODER_REFUSAL_LIMIT:03d}' not in body['error']
    assert dec.writes == []


# --- DBC path ----------------------------------------------------------------------------------------------------
# The server-side DBC path was removed (issues/2026-12-08-decoder-manifest-dbc-upload-broken): it needed cantools
# and zstandard, which the Lambda doesn't bundle, and failed on every request. A ``dbc`` field is refused.
# Mutants: D1 refusal removed (body falls through to the JSON path); D2 refusal after the catalog scan;
# D3 ``dbc: null`` refused too; D4 a cantools/zstandard import back in the module.

_DBC = '''VERSION ""

BU_: ECU

BO_ 100 Msg1: 8 ECU
 SG_ Speed : 0|16@1+ (0.1,0) [0|6553.5] "km/h" ECU
'''


@pytest.mark.parametrize('extra', [{}, {'signalDecoders': [_decoder('Vehicle.Speed')]}, {'vssMapping': {'Speed': 'Vehicle.Speed'}}],
                         ids=['dbc only', 'dbc and signalDecoders', 'dbc and vssMapping'])
@pytest.mark.parametrize('dbc', [base64.b64encode(_DBC.encode()).decode(), '', 'not base64'])
def test_dbc_field_is_refused_before_anything_is_read_or_written(dbc, extra):
    status, body, dec, cat = _post({'name': 'm-dbc', 'dbc': dbc, **extra})
    assert status == 400, body
    assert 'DBC upload is not supported' in body['error'] and 'signalDecoders' in body['error']
    assert dec.writes == []
    assert cat.calls == [], 'refused before the catalog scan'


def test_dbc_null_is_treated_as_absent():
    status, body, dec, _ = _post({'name': 'm1', 'dbc': None, **_json_body(_decoder('Vehicle.Speed'))})
    assert status == 201, body
    assert dec.decoder_ids() == {} and dec.metadata_only()   # D6: no SIGNAL_DECODER# rows; IDs only checked


def test_lambda_module_imports_no_dbc_or_zstd_package():
    import ast
    tree = ast.parse(open(api.__file__).read())
    imported = {a.name.split('.')[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {(n.module or '').split('.')[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not imported & {'cantools', 'zstandard'}, 'the Lambda bundles neither package (data_processing_stack.py)'
