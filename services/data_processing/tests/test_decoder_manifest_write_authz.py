# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Decoder-manifest writes are platform-admin only (issues/2026-12-08-decoder-manifest-writes-no-authz).

Every non-GET method on /decoder-manifests goes through ``_require_decoder_manifest_write`` in ``handler`` before any
table is touched. Each refusal test first runs the same request as platform-admin (it must succeed and write), then
as the refused caller (403, no table call at all).

Mutants (each caught here, see the issue's summary.md): Z1 gate removed; Z2 gate on POST only; Z3 fleet-operator
admitted; Z4 absent claims admitted; Z5 unknown methods skip the gate; Z6 substring match on the raw groups claim;
Z7 gate after the write; Z8 GET gated too.
"""
from __future__ import annotations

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


class _Recorder:
    """Records every table call by name. Returns shapes the routes accept."""

    def __init__(self, scan_items=()):
        self.calls = []
        self.scan_items = list(scan_items)

    def _rec(self, name, kwargs):
        self.calls.append((name, kwargs))

    def scan(self, **kw):
        self._rec('scan', kw)
        return {'Items': [dict(i) for i in self.scan_items]}

    def query(self, **kw):
        self._rec('query', kw)
        return {'Items': [{'pk': 'DECODER#m1#1', 'sk': 'DECODER#m1'}]}

    def get_item(self, **kw):
        self._rec('get_item', kw)
        return {}

    def put_item(self, **kw):
        self._rec('put_item', kw)

    def update_item(self, **kw):
        self._rec('update_item', kw)

    def delete_item(self, **kw):
        self._rec('delete_item', kw)

    def batch_writer(self):
        rec = self

        class _Batch:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def put_item(self, **kw):
                rec._rec('batch_put_item', kw)

            def delete_item(self, **kw):
                rec._rec('batch_delete_item', kw)

        return _Batch()


CATALOG = [{'vss_path': 'Vehicle.Speed', 'signal_id': 66}]

POST_BODY = {
    'name': 'm1',
    'networkInterfaces': [{'interfaceId': '1', 'type': 'CAN_INTERFACE', 'canInterface': {}}],
    'signalDecoders': [{'fullyQualifiedName': 'Vehicle.Speed', 'type': 'CAN_SIGNAL_DECODER', 'interfaceId': '1',
                        'canSignal': {'messageId': 100, 'startBit': 0, 'length': 16, 'factor': 1.0, 'offset': 0.0,
                                      'isSigned': False, 'isBigEndian': False}}],
}

WRITES = {
    # POST writes the metadata record only (spec 2026-12-07-retire-cms-fleet-model D6), with one conditional put.
    'POST': ({'body': json.dumps(POST_BODY)}, 201, 'put_item'),
    'PUT': ({'body': json.dumps({'name': 'm1', 'status': 'INACTIVE'})}, 200, 'update_item'),
    'DELETE': ({'queryStringParameters': {'name': 'm1'}}, 200, 'batch_delete_item'),
}


def _event(method, groups=None, claims=None, **extra):
    ev = {'httpMethod': method, 'path': '/decoder-manifests'}
    if claims is None and groups is not None:
        claims = {'sub': 'user-1', 'cognito:groups': groups}
    if claims is not None:
        ev['requestContext'] = {'authorizer': {'claims': claims}}
    ev.update(extra)
    return ev


def _call(event):
    cat, dec, models = _Recorder(CATALOG), _Recorder(), _Recorder()
    # PUT/DELETE read the model table for the D6 in-use check; an empty one names no ref.
    with patch.object(api, 'signal_catalog_table', cat), patch.object(api, 'decoder_table', dec), \
            patch.object(api, 'model_manifest_table', models):
        resp = api.handler(event, None)
    return resp['statusCode'], json.loads(resp['body']), dec, cat


ADMIN_FORMS = ['platform-admin', '[fleet-viewer,platform-admin]', ['fleet-operator', 'platform-admin']]

REFUSED = {
    'no requestContext': dict(),
    'empty claims': dict(claims={}),
    'claims without groups': dict(claims={'sub': 'user-1'}),
    'empty groups': dict(groups=''),
    'empty list': dict(groups=[]),
    'fleet-operator': dict(groups='fleet-operator'),
    'fleet-viewer': dict(groups='fleet-viewer'),
    'connected-services': dict(groups='connected-services'),
    'dms-technician': dict(groups='dms-technician'),
    'driver': dict(groups='[driver]'),
    'near miss: platform-admins': dict(groups='platform-admins'),
    'near miss: Platform-Admin': dict(groups=['Platform-Admin']),
    'near miss: admin': dict(groups='admin'),
    'platform-admin without sub': dict(claims={'cognito:groups': 'platform-admin'}),
    'platform-admin with blank sub': dict(claims={'cognito:groups': 'platform-admin', 'sub': '  '}),
}


@pytest.mark.parametrize('method', sorted(WRITES))
@pytest.mark.parametrize('admin_groups', ADMIN_FORMS, ids=['string', 'bracketed', 'list'])
def test_platform_admin_may_write(method, admin_groups):
    extra, ok_status, write_call = WRITES[method]
    status, body, dec, _ = _call(_event(method, groups=admin_groups, **extra))
    assert status == ok_status, body
    assert write_call in [name for name, _ in dec.calls]


@pytest.mark.parametrize('method', sorted(WRITES))
@pytest.mark.parametrize('who', sorted(REFUSED))
def test_other_callers_are_refused_before_any_table_call(method, who):
    extra, ok_status, write_call = WRITES[method]
    # Control: the same request as platform-admin succeeds and writes.
    status, _, dec, _ = _call(_event(method, groups='platform-admin', **extra))
    assert status == ok_status and write_call in [n for n, _ in dec.calls]

    status, body, dec, cat = _call(_event(method, **REFUSED[who], **extra))
    assert status == 403, body
    assert body == {'error': 'Forbidden'}
    assert dec.calls == [], f'{who}: decoder table touched: {dec.calls}'
    assert cat.calls == [], f'{who}: signal catalog touched: {cat.calls}'


@pytest.mark.parametrize('method', ['PATCH', 'HEAD', 'post', ''])
def test_unknown_methods_are_gated_then_refused(method):
    status, body, dec, cat = _call(_event(method, groups='fleet-viewer', body=json.dumps(POST_BODY)))
    assert status == 403 and body == {'error': 'Forbidden'}
    assert dec.calls == [] and cat.calls == []

    status, body, dec, cat = _call(_event(method, groups='platform-admin', body=json.dumps(POST_BODY)))
    assert status == 405, body
    assert dec.calls == [] and cat.calls == []


@pytest.mark.parametrize('groups', [None, 'fleet-viewer', 'driver'])
def test_reads_stay_open_to_every_signed_in_caller(groups):
    status, body, dec, _ = _call(_event('GET', groups=groups))
    assert status == 200, body
    assert [n for n, _ in dec.calls] == ['scan']


def test_signals_subpath_writes_are_gated_too():
    # '/decoder-manifests/signals' must not slip into the '/signals' (signal catalog) branch or past the gate.
    status, body, dec, cat = _call(dict(_event('DELETE', groups='fleet-operator', queryStringParameters={'name': 'm1'}),
                                        path='/decoder-manifests/signals'))
    assert status == 403 and dec.calls == [] and cat.calls == []
