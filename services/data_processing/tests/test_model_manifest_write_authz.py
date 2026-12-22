# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Model-manifest writes are platform-admin only (issues/2026-12-10-model-manifest-writes-no-authz).

Every non-GET method on /model-manifests goes through ``_require_model_manifest_write`` in ``handler`` before any
table is touched; it applies the decoder-manifest rule (``_require_decoder_manifest_write``). Each refusal test first
runs the same request as platform-admin (it must succeed and write), then as the refused caller (403, no table call).
The rows used are DRAFT, so the spec 2026-12-07-retire-cms-fleet-model D6 checks (published pointer, MODEL_ACTIVE)
don't decide these tests.

Mutants (each caught here; recorded in the issue's summary.md): Y1 gate removed; Y2 gate on POST only; Y3
fleet-operator admitted; Y4 unknown methods skip the gate (fall through to None); Y5 GET gated too.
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

DRAFT_ROW = {
    'pk': 'MODEL#M1#1', 'sk': 'MODEL#M1', 'modelManifestName': 'M1', 'modelManifestVersion': '1',
    'status': 'DRAFT', 'powertrain': 'EV', 'decoderManifestRef': 'm1',
}


class _Recorder:
    """Records every table call by name. Reads return one DRAFT model row."""

    def __init__(self, rows=()):
        self.calls = []
        self.rows = [dict(r) for r in rows]

    def _rec(self, name, kwargs):
        self.calls.append((name, kwargs))

    def scan(self, **kw):
        self._rec('scan', kw)
        return {'Items': [dict(r) for r in self.rows]}

    def query(self, **kw):
        self._rec('query', kw)
        return {'Items': [dict(r) for r in self.rows]}

    def get_item(self, **kw):
        self._rec('get_item', kw)
        key = kw.get('Key') or {}
        for r in self.rows:
            if r.get('pk') == key.get('pk') and r.get('sk') == key.get('sk'):
                return {'Item': dict(r)}
        return {}

    def put_item(self, **kw):
        self._rec('put_item', kw)

    def update_item(self, **kw):
        self._rec('update_item', kw)
        return {}

    def delete_item(self, **kw):
        self._rec('delete_item', kw)
        return {}


POST_BODY = {'modelManifestName': 'M2', 'modelManifestVersion': '1', 'status': 'DRAFT', 'powertrain': 'EV',
             'decoderManifestRef': 'm2'}

WRITES = {
    'POST': ({'body': json.dumps(POST_BODY)}, 201, 'put_item'),
    'PUT': ({'body': json.dumps({'modelManifestName': 'M1', 'modelManifestVersion': '1', 'description': 'x'})},
            200, 'update_item'),
    'DELETE': ({'queryStringParameters': {'name': 'M1', 'version': '1'}}, 200, 'delete_item'),
}


def _event(method, groups=None, claims=None, **extra):
    ev = {'httpMethod': method, 'path': '/model-manifests'}
    if claims is None and groups is not None:
        claims = {'sub': 'user-1', 'cognito:groups': groups}
    if claims is not None:
        ev['requestContext'] = {'authorizer': {'claims': claims}}
    ev.update(extra)
    return ev


def _call(event):
    model, dec = _Recorder([DRAFT_ROW]), _Recorder()
    with patch.object(api, 'model_manifest_table', model), patch.object(api, 'decoder_table', dec):
        resp = api.handler(event, None)
    return resp['statusCode'], json.loads(resp['body']), model, dec


ADMIN_FORMS = ['platform-admin', '[fleet-viewer,platform-admin]', ['fleet-operator', 'platform-admin']]

REFUSED = {
    'no requestContext': dict(),
    'empty claims': dict(claims={}),
    'claims without groups': dict(claims={'sub': 'user-1'}),
    'empty groups': dict(groups=''),
    'fleet-operator': dict(groups='fleet-operator'),
    'fleet-viewer': dict(groups='fleet-viewer'),
    'connected-services': dict(groups='connected-services'),
    'dms-technician': dict(groups='dms-technician'),
    'driver': dict(groups='[driver]'),
    'near miss: platform-admins': dict(groups='platform-admins'),
    'near miss: Platform-Admin': dict(groups=['Platform-Admin']),
    'platform-admin without sub': dict(claims={'cognito:groups': 'platform-admin'}),
}


def _writes(table):
    return [n for n, _ in table.calls if n in ('put_item', 'update_item', 'delete_item')]


@pytest.mark.parametrize('method', sorted(WRITES))
@pytest.mark.parametrize('admin_groups', ADMIN_FORMS, ids=['string', 'bracketed', 'list'])
def test_platform_admin_may_write(method, admin_groups):
    extra, ok_status, write_call = WRITES[method]
    status, body, model, _ = _call(_event(method, groups=admin_groups, **extra))
    assert status == ok_status, body
    assert _writes(model) == [write_call]


@pytest.mark.parametrize('method', sorted(WRITES))
@pytest.mark.parametrize('who', sorted(REFUSED))
def test_other_callers_are_refused_before_any_table_call(method, who):
    extra, ok_status, write_call = WRITES[method]
    # Control: the same request as platform-admin succeeds and writes.
    status, _, model, _ = _call(_event(method, groups='platform-admin', **extra))
    assert status == ok_status and _writes(model) == [write_call]

    status, body, model, dec = _call(_event(method, **REFUSED[who], **extra))
    assert status == 403, body
    assert body == {'error': 'Forbidden'}
    assert model.calls == [], f'{who}: model-manifest table touched: {model.calls}'
    assert dec.calls == [], f'{who}: decoder table touched: {dec.calls}'


@pytest.mark.parametrize('method', ['PATCH', 'HEAD', 'post', ''])
def test_unknown_methods_are_gated_then_refused(method):
    status, body, model, dec = _call(_event(method, groups='fleet-viewer', body=json.dumps(POST_BODY)))
    assert status == 403 and body == {'error': 'Forbidden'}
    assert model.calls == [] and dec.calls == []

    status, body, model, dec = _call(_event(method, groups='platform-admin', body=json.dumps(POST_BODY)))
    assert status == 405, body
    assert model.calls == [] and dec.calls == []


@pytest.mark.parametrize('groups', [None, 'fleet-viewer', 'driver'])
def test_reads_stay_open_to_every_signed_in_caller(groups):
    status, body, model, _ = _call(_event('GET', groups=groups))
    assert status == 200, body
    assert _writes(model) == []
