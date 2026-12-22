# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""/decoder-manifests route rules (spec 2026-12-07-retire-cms-fleet-model D6; mutants M21, M28).

POST refuses an existing name and writes the metadata record only; PUT and DELETE refuse a ref any ACTIVE or DRAFT
model names, a sync-ID name (``@``) and a RETIRED record; DELETE never removes ``CURRENT_BUILD``; GET hides RETIRED
records unless ``?includeRetired=true``. Every refusal is checked for status, body ``code`` and ZERO writes (no
write call on any table, both tables' contents unchanged), with a must-succeed control next to it.

Tables are moto DynamoDB tables wrapped in a write recorder; callers are platform-admin
(see test_decoder_manifest_write_authz.py for the gate itself).
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import patch

import boto3
import pytest
from boto3.dynamodb.conditions import Key
from moto import mock_aws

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

REGION = 'us-west-2'
SYNC_NAME = 'used-v1@0123456789ab'


# ---------------------------------------------------------------------------
# Harness (same shape as test_model_manifest_routes.py)
# ---------------------------------------------------------------------------

class _Tracked:
    """Delegates to a real (moto) Table; records every write call."""

    def __init__(self, table, log):
        self._t, self._log = table, log

    def __getattr__(self, name):
        return getattr(self._t, name)

    def put_item(self, **kw):
        self._log.append(('put_item', kw))
        return self._t.put_item(**kw)

    def update_item(self, **kw):
        self._log.append(('update_item', kw))
        return self._t.update_item(**kw)

    def delete_item(self, **kw):
        self._log.append(('delete_item', kw))
        return self._t.delete_item(**kw)

    def batch_writer(self, *a, **kw):
        log, real = self._log, self._t.batch_writer(*a, **kw)

        class _B:
            def __enter__(self):
                real.__enter__()
                return self

            def __exit__(self, *exc):
                return real.__exit__(*exc)

            def put_item(self, **k):
                log.append(('batch_put_item', k))
                return real.put_item(**k)

            def delete_item(self, **k):
                log.append(('batch_delete_item', k))
                return real.delete_item(**k)

        return _B()


class _Catalog:
    """Read-only signal catalog (vss_path -> signal_id)."""

    def scan(self, **_kw):
        return {'Items': [{'vss_path': 'Vehicle.Speed', 'signal_id': 66},
                          {'vss_path': 'Vehicle.Other', 'signal_id': 5}]}


class _Env:
    def __init__(self, models, decoder):
        self.models_raw, self.decoder_raw = models, decoder
        self.writes = []
        self.models = _Tracked(models, self.writes)
        self.decoder = _Tracked(decoder, self.writes)

    def seed_manifest(self, name, status='ACTIVE', pointer=True):
        pk = f'DECODER#{name}#1'
        self.decoder_raw.put_item(Item={'pk': pk, 'sk': f'DECODER#{name}', 'decoderManifestName': name,
                                        'decoderManifestVersion': '1', 'status': status, 'description': 'seeded'})
        self.decoder_raw.put_item(Item={'pk': pk, 'sk': 'NETWORK_INTERFACE#1', 'interfaceId': '1'})
        for fqn, sid in (('Vehicle.Other', 5), ('Vehicle.Speed', 66)):
            self.decoder_raw.put_item(Item={'pk': pk, 'sk': f'SIGNAL_DECODER#{fqn}', 'fullyQualifiedName': fqn,
                                            'signalId': sid})
        if pointer:
            self.decoder_raw.put_item(Item={'pk': pk, 'sk': 'CURRENT_BUILD', 'syncId': f'{name}@0123456789ab',
                                            's3Key': f'manifests/{name}.json'})

    def seed_model(self, name, status, ref):
        self.models_raw.put_item(Item={'pk': f'MODEL#{name}#1', 'sk': f'MODEL#{name}', 'modelManifestName': name,
                                       'modelManifestVersion': '1', 'status': status, 'decoderManifestRef': ref})

    def partition(self, name):
        return {i['sk']: i for i in self.decoder_raw.query(
            KeyConditionExpression=Key('pk').eq(f'DECODER#{name}#1'))['Items']}

    def snapshot(self):
        def _all(t):
            return sorted((json.dumps(i, sort_keys=True, default=str) for i in t.scan()['Items']))
        return _all(self.models_raw), _all(self.decoder_raw)


def _table(ddb, name):
    return ddb.create_table(TableName=name, BillingMode='PAY_PER_REQUEST',
                            KeySchema=[{'AttributeName': 'pk', 'KeyType': 'HASH'},
                                       {'AttributeName': 'sk', 'KeyType': 'RANGE'}],
                            AttributeDefinitions=[{'AttributeName': 'pk', 'AttributeType': 'S'},
                                                  {'AttributeName': 'sk', 'AttributeType': 'S'}])


@pytest.fixture
def env():
    with mock_aws():
        ddb = boto3.resource('dynamodb', region_name=REGION)
        e = _Env(_table(ddb, 'test-model-manifest'), _table(ddb, 'test-decoder-manifest'))
        with patch.object(api, 'model_manifest_table', e.models), patch.object(api, 'decoder_table', e.decoder), \
                patch.object(api, 'signal_catalog_table', _Catalog()), patch.object(api, '_fleets_table', None):
            yield e


def _event(method, body=None, params=None):
    ev = {'httpMethod': method, 'path': '/decoder-manifests',
          'requestContext': {'authorizer': {'claims': {'sub': 'admin-1', 'cognito:groups': 'platform-admin'}}}}
    if body is not None:
        ev['body'] = json.dumps(body)
    if params is not None:
        ev['queryStringParameters'] = params
    return ev


def _call(event):
    resp = api.handler(event, None)
    return resp['statusCode'], json.loads(resp['body'])


def _code(body):
    """The refusal code: top-level ``code`` or the first ``errors[].code``."""
    if isinstance(body.get('code'), str):
        return body['code']
    errs = body.get('errors') or []
    return errs[0].get('code') if errs and isinstance(errs[0], dict) else None


def _assert_refused(env, event, status, code=None):
    env.writes.clear()
    before = env.snapshot()
    got, body = _call(event)
    assert got == status, body
    if code is None:
        assert _code(body), f'refusal carries no code: {body}'
    else:
        assert _code(body) == code, body
    assert env.writes == [], f'refusal wrote: {env.writes}'
    assert env.snapshot() == before, 'table contents changed on a refusal'


def _post_body(name):
    return {'name': name, 'description': 'new',
            'networkInterfaces': [{'interfaceId': '1', 'type': 'CAN_INTERFACE', 'canInterface': {}}],
            'signalDecoders': [{'fullyQualifiedName': 'Vehicle.Speed', 'type': 'CAN_SIGNAL_DECODER',
                                'interfaceId': '1',
                                'canSignal': {'messageId': 100, 'startBit': 0, 'length': 16, 'factor': 1.0,
                                              'offset': 0.0, 'isSigned': False, 'isBigEndian': False}}]}


def _put(name):
    return _event('PUT', {'name': name, 'description': 'changed'})


def _delete(name):
    return _event('DELETE', params={'name': name})


def _write(method, name):
    return _put(name) if method == 'PUT' else _delete(name)


# ---------------------------------------------------------------------------
# POST
# ---------------------------------------------------------------------------

def test_post_new_name_succeeds(env):
    status, body = _call(_event('POST', _post_body('fresh-v1')))
    assert status == 201, body
    assert 'DECODER#fresh-v1' in env.partition('fresh-v1')


def test_post_new_name_writes_metadata_record_only(env):
    status, body = _call(_event('POST', _post_body('fresh-v1')))
    assert status == 201, body
    sks = sorted(env.partition('fresh-v1'))
    assert [s for s in sks if s.startswith('SIGNAL_DECODER#')] == [], sks
    assert sks == ['DECODER#fresh-v1'], sks


def test_post_existing_name_refused_manifest_exists_no_row_renumbered(env):
    env.seed_manifest('used-v1')
    # Control: a new name is accepted.
    status, body = _call(_event('POST', _post_body('fresh-v1')))
    assert status == 201, body
    rows_before = env.partition('used-v1')
    _assert_refused(env, _event('POST', _post_body('used-v1')), 409, 'MANIFEST_EXISTS')
    assert env.partition('used-v1') == rows_before
    assert env.partition('used-v1')['SIGNAL_DECODER#Vehicle.Speed']['signalId'] == 66


def test_post_racing_a_concurrent_create_refused_manifest_exists(env):
    # D4 (review g6-8 dataproc cycle 1, Warning 1): the record appears between the existence check and the put, so
    # only the conditional put stops the overwrite.
    status, body = _call(_event('POST', _post_body('fresh-v1')))  # control
    assert status == 201, body
    env.seed_manifest('raced-v1')
    rows_before = env.partition('raced-v1')
    env.decoder.get_item = lambda **_kw: {}  # the existence check misses the concurrent create
    env.writes.clear()
    before = env.snapshot()
    status, body = _call(_event('POST', _post_body('raced-v1')))
    assert status == 409, body
    assert _code(body) == 'MANIFEST_EXISTS', body
    assert [w[0] for w in env.writes] == ['put_item'], env.writes
    assert env.writes[0][1].get('ConditionExpression'), env.writes
    assert env.snapshot() == before, 'table contents changed on a refusal'
    assert env.partition('raced-v1') == rows_before


# ---------------------------------------------------------------------------
# PUT / DELETE: in use by a model
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('method', ['PUT', 'DELETE'])
def test_write_succeeds_when_no_model_names_the_ref(env, method):
    env.seed_manifest('used-v1')
    env.seed_model('OTHER', 'ACTIVE', 'other-v1')
    status, body = _call(_write(method, 'used-v1'))
    assert status == 200, body


@pytest.mark.parametrize('method', ['PUT', 'DELETE'])
def test_write_succeeds_when_only_a_retired_model_names_the_ref(env, method):
    env.seed_manifest('used-v1')
    env.seed_model('OLD', 'RETIRED', 'used-v1')
    status, body = _call(_write(method, 'used-v1'))
    assert status == 200, body


@pytest.mark.parametrize('model_status', ['ACTIVE', 'DRAFT'])
@pytest.mark.parametrize('method', ['PUT', 'DELETE'])
def test_write_refused_while_a_model_names_the_ref(env, method, model_status):
    env.seed_manifest('used-v1')
    env.seed_model('USER', model_status, 'used-v1')
    _assert_refused(env, _write(method, 'used-v1'), 409, 'MANIFEST_IN_USE')


# ---------------------------------------------------------------------------
# PUT / DELETE: sync-ID names and RETIRED records
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('method', ['PUT', 'DELETE'])
def test_write_with_sync_id_name_refused_400(env, method):
    env.seed_manifest(SYNC_NAME, pointer=False)
    env.seed_manifest('used-v1')
    # Control: the base name (unused) is accepted.
    status, body = _call(_write(method, 'used-v1'))
    assert status == 200, body
    _assert_refused(env, _write(method, SYNC_NAME), 400)


@pytest.mark.parametrize('method', ['PUT', 'DELETE'])
def test_write_on_retired_record_refused_manifest_retired(env, method):
    env.seed_manifest('old-v1', status='RETIRED')
    env.seed_manifest('live-v1', status='ACTIVE')
    # Control: an unused ACTIVE record is accepted.
    status, body = _call(_write(method, 'live-v1'))
    assert status == 200, body
    _assert_refused(env, _write(method, 'old-v1'), 409, 'MANIFEST_RETIRED')


# ---------------------------------------------------------------------------
# DELETE keeps CURRENT_BUILD
# ---------------------------------------------------------------------------

def test_delete_unused_removes_rows(env):
    env.seed_manifest('gone-v1')
    status, body = _call(_delete('gone-v1'))
    assert status == 200, body
    left = env.partition('gone-v1')
    assert 'DECODER#gone-v1' not in left
    assert [s for s in left if s.startswith('SIGNAL_DECODER#')] == []


def test_delete_never_removes_current_build(env):
    env.seed_manifest('gone-v1')
    pointer = env.partition('gone-v1')['CURRENT_BUILD']
    status, body = _call(_delete('gone-v1'))
    assert status == 200, body
    assert env.partition('gone-v1').get('CURRENT_BUILD') == pointer
    assert not any(k.get('Key', {}).get('sk') == 'CURRENT_BUILD' for _, k in env.writes), env.writes


# ---------------------------------------------------------------------------
# GET hides RETIRED
# ---------------------------------------------------------------------------

def _listed(params=None):
    status, body = _call(_event('GET', params=params))
    assert status == 200, body
    return sorted(m['decoderManifestName'] for m in body['decoderManifests'])


def test_get_hides_retired_by_default(env):
    env.seed_manifest('live-v1')
    env.seed_manifest('old-v1', status='RETIRED')
    assert _listed() == ['live-v1']
    assert _listed({'includeRetired': 'false'}) == ['live-v1']


def test_get_include_retired_lists_both(env):
    env.seed_manifest('live-v1')
    env.seed_manifest('old-v1', status='RETIRED')
    assert _listed({'includeRetired': 'true'}) == ['live-v1', 'old-v1']
