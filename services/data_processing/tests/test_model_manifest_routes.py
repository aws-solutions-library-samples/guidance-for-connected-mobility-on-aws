# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""/model-manifests route rules (spec 2026-12-07-retire-cms-fleet-model D6; mutant M5).

"ACTIVE => published, and an ACTIVE model's cars never move by API". Every refusal is checked for its status, its
body ``code`` and ZERO writes: no put/update/delete/batch call on either table, and both tables' contents unchanged.
Each refusal has a must-succeed control next to it.

Tables are moto DynamoDB tables (real condition and filter semantics) wrapped in a recorder that logs every write
call. Published pointer = ``DECODER#<ref>#1`` / ``CURRENT_BUILD`` carrying ``s3Key``.
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import patch

import boto3
import pytest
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
PUBLISHED = 'pub-v1'          # pointer with s3Key
PUBLISHED_2 = 'pub2-v1'       # a second published ref
POINTER_NO_KEY = 'nokey-v1'   # pointer present, no s3Key
UNPUBLISHED = 'unpub-v1'      # metadata record only, no pointer
POWERTRAINS = ['EV', 'HYBRID', 'ICE_GASOLINE', 'ICE_DIESEL']


# ---------------------------------------------------------------------------
# Harness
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


class _FakeEvents:
    """EventBridge client stand-in: records each PutEvents entry; ``fail`` makes it raise or refuse the entry."""

    def __init__(self):
        self.entries, self.fail = [], None

    def put_events(self, Entries):
        if self.fail == 'raise':
            raise RuntimeError('PutEvents unavailable')
        if self.fail == 'refuse':
            return {'FailedEntryCount': 1, 'Entries': [{'ErrorCode': 'InternalFailure'}]}
        self.entries.extend(Entries)
        return {'FailedEntryCount': 0, 'Entries': [{'EventId': 'e-1'}]}


class _Env:
    def __init__(self, models, decoder):
        self.models_raw, self.decoder_raw = models, decoder
        self.writes = []
        self.models = _Tracked(models, self.writes)
        self.decoder = _Tracked(decoder, self.writes)
        self.events = _FakeEvents()

    def seed_model(self, name, version, status, ref=PUBLISHED, **extra):
        self.models_raw.put_item(Item={'pk': f'MODEL#{name}#{version}', 'sk': f'MODEL#{name}',
                                       'modelManifestName': name, 'modelManifestVersion': str(version),
                                       'status': status, 'decoderManifestRef': ref, 'powertrain': 'EV', **extra})

    def model_row(self, name, version='1'):
        return self.models_raw.get_item(Key={'pk': f'MODEL#{name}#{version}', 'sk': f'MODEL#{name}'}).get('Item')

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
        for ref in (PUBLISHED, PUBLISHED_2, POINTER_NO_KEY, UNPUBLISHED):
            e.decoder_raw.put_item(Item={'pk': f'DECODER#{ref}#1', 'sk': f'DECODER#{ref}',
                                         'decoderManifestName': ref, 'status': 'ACTIVE'})
        for ref in (PUBLISHED, PUBLISHED_2):
            e.decoder_raw.put_item(Item={'pk': f'DECODER#{ref}#1', 'sk': 'CURRENT_BUILD',
                                         'syncId': f'{ref}@0123456789ab', 's3Key': f'manifests/{ref}.json'})
        e.decoder_raw.put_item(Item={'pk': f'DECODER#{POINTER_NO_KEY}#1', 'sk': 'CURRENT_BUILD',
                                     'syncId': f'{POINTER_NO_KEY}@0123456789ab'})
        with patch.object(api, 'model_manifest_table', e.models), patch.object(api, 'decoder_table', e.decoder), \
                patch.object(api, '_fleets_table', None), patch.object(api, '_events_client', e.events):
            yield e


def _event(method, body=None, params=None):
    ev = {'httpMethod': method, 'path': '/api/v1/model-manifests',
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


def _body(**over):
    b = {'modelManifestName': 'TEST-MODEL', 'modelManifestVersion': '1', 'displayName': 'Test model',
         'powertrain': 'EV', 'decoderManifestRef': PUBLISHED, 'didProfileRef': 'did-profile-test'}
    b.update(over)
    return {k: v for k, v in b.items() if v is not _DROP}


_DROP = object()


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


# ---------------------------------------------------------------------------
# Create: field validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('powertrain', POWERTRAINS)
def test_create_control_each_powertrain_succeeds(env, powertrain):
    status, body = _call(_event('POST', _body(powertrain=powertrain)))
    assert status == 201, body
    assert env.model_row('TEST-MODEL') is not None


def test_create_stores_powertrain_and_did_profile_ref(env):
    status, body = _call(_event('POST', _body(powertrain='HYBRID')))
    assert status == 201, body
    row = env.model_row('TEST-MODEL')
    assert row.get('powertrain') == 'HYBRID', row
    assert row.get('didProfileRef') == 'did-profile-test', row


def test_create_without_did_profile_ref_is_allowed(env):
    status, body = _call(_event('POST', _body(didProfileRef=_DROP)))
    assert status == 201, body


def test_create_status_defaults_to_draft(env):
    status, body = _call(_event('POST', _body()))
    assert status == 201, body
    assert env.model_row('TEST-MODEL')['status'] == 'DRAFT'


BAD_FIELDS = {
    'powertrain missing': dict(powertrain=_DROP),
    'powertrain blank': dict(powertrain=''),
    'powertrain unknown': dict(powertrain='DIESEL'),
    'powertrain lower-case': dict(powertrain='ev'),
    'powertrain not a string': dict(powertrain=['EV']),
    'ref missing': dict(decoderManifestRef=_DROP),
    'ref empty': dict(decoderManifestRef=''),
    'ref blank': dict(decoderManifestRef='   '),
    'ref 129 chars': dict(decoderManifestRef='r' * 129),
    'ref with @ (sync ID)': dict(decoderManifestRef=f'{PUBLISHED}@0123456789ab'),
}


@pytest.mark.parametrize('case', sorted(BAD_FIELDS))
def test_create_bad_field_refused_400_nothing_written(env, case):
    # Control: the same model with good fields is created.
    status, body = _call(_event('POST', _body(modelManifestName='CONTROL-MODEL')))
    assert status == 201, body
    _assert_refused(env, _event('POST', _body(**BAD_FIELDS[case])), 400)


def test_create_ref_of_exactly_128_chars_is_allowed(env):
    status, body = _call(_event('POST', _body(decoderManifestRef='r' * 128)))
    assert status == 201, body


# ---------------------------------------------------------------------------
# Create: ACTIVE needs the published pointer, and version 2+ keeps the ref
# ---------------------------------------------------------------------------

def test_create_active_with_published_ref_succeeds(env):
    status, body = _call(_event('POST', _body(status='ACTIVE')))
    assert status == 201, body
    assert env.model_row('TEST-MODEL')['status'] == 'ACTIVE'


@pytest.mark.parametrize('ref', [UNPUBLISHED, POINTER_NO_KEY, 'never-heard-of-v1'])
def test_create_active_with_unpublished_ref_refused_409(env, ref):
    _assert_refused(env, _event('POST', _body(status='ACTIVE', decoderManifestRef=ref)), 409)


def test_create_draft_with_unpublished_ref_is_allowed(env):
    status, body = _call(_event('POST', _body(decoderManifestRef=UNPUBLISHED)))
    assert status == 201, body


def test_create_active_v2_same_ref_succeeds(env):
    env.seed_model('TEST-MODEL', '1', 'ACTIVE', PUBLISHED)
    status, body = _call(_event('POST', _body(modelManifestVersion='2', status='ACTIVE')))
    assert status == 201, body


def test_create_active_v2_other_ref_refused_model_ref_change(env):
    env.seed_model('TEST-MODEL', '1', 'ACTIVE', PUBLISHED)
    _assert_refused(env, _event('POST', _body(modelManifestVersion='2', status='ACTIVE',
                                              decoderManifestRef=PUBLISHED_2)), 409, 'MODEL_REF_CHANGE')


def test_create_active_v3_compares_with_highest_active_version(env):
    # v1 ACTIVE on pub-v1, v2 ACTIVE on pub2-v1 (seeded directly): v3 must match v2's ref, not v1's.
    env.seed_model('TEST-MODEL', '1', 'ACTIVE', PUBLISHED)
    env.seed_model('TEST-MODEL', '2', 'ACTIVE', PUBLISHED_2)
    status, body = _call(_event('POST', _body(modelManifestVersion='3', status='ACTIVE',
                                              decoderManifestRef=PUBLISHED_2)))
    assert status == 201, body
    _assert_refused(env, _event('POST', _body(modelManifestVersion='4', status='ACTIVE',
                                              decoderManifestRef=PUBLISHED)), 409, 'MODEL_REF_CHANGE')


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------

def _put(**fields):
    return _event('PUT', {'modelManifestName': 'TEST-MODEL', 'modelManifestVersion': '1', **fields})


def test_update_draft_to_active_published_succeeds(env):
    env.seed_model('TEST-MODEL', '1', 'DRAFT', PUBLISHED)
    status, body = _call(_put(status='ACTIVE'))
    assert status == 200, body
    assert env.model_row('TEST-MODEL')['status'] == 'ACTIVE'


@pytest.mark.parametrize('ref', [UNPUBLISHED, POINTER_NO_KEY])
def test_update_draft_to_active_unpublished_refused_409(env, ref):
    env.seed_model('TEST-MODEL', '1', 'DRAFT', ref)
    _assert_refused(env, _put(status='ACTIVE'), 409)


def test_update_draft_to_active_v2_other_ref_refused_model_ref_change(env):
    env.seed_model('TEST-MODEL', '1', 'ACTIVE', PUBLISHED)
    env.seed_model('TEST-MODEL', '2', 'DRAFT', PUBLISHED_2)
    _assert_refused(env, _event('PUT', {'modelManifestName': 'TEST-MODEL', 'modelManifestVersion': '2',
                                        'status': 'ACTIVE'}), 409, 'MODEL_REF_CHANGE')


def test_update_active_row_description_succeeds(env):
    env.seed_model('TEST-MODEL', '1', 'ACTIVE', PUBLISHED)
    status, body = _call(_put(description='new words'))
    assert status == 200, body
    assert env.model_row('TEST-MODEL')['description'] == 'new words'


def test_update_draft_row_ref_succeeds(env):
    env.seed_model('TEST-MODEL', '1', 'DRAFT', PUBLISHED)
    status, body = _call(_put(decoderManifestRef=PUBLISHED_2))
    assert status == 200, body
    assert env.model_row('TEST-MODEL')['decoderManifestRef'] == PUBLISHED_2


def test_update_active_row_ref_refused_model_active(env):
    env.seed_model('TEST-MODEL', '1', 'ACTIVE', PUBLISHED)
    _assert_refused(env, _put(decoderManifestRef=PUBLISHED_2), 409, 'MODEL_ACTIVE')


@pytest.mark.parametrize('new_status', ['DRAFT', 'RETIRED'])
def test_update_active_row_status_away_refused_model_active(env, new_status):
    env.seed_model('TEST-MODEL', '1', 'ACTIVE', PUBLISHED)
    _assert_refused(env, _put(status=new_status), 409, 'MODEL_ACTIVE')


def test_update_draft_row_to_retired_succeeds(env):
    env.seed_model('TEST-MODEL', '1', 'DRAFT', PUBLISHED)
    status, body = _call(_put(status='RETIRED'))
    assert status == 200, body


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------

def _delete():
    return _event('DELETE', params={'name': 'TEST-MODEL', 'version': '1'})


@pytest.mark.parametrize('status_', ['DRAFT', 'RETIRED'])
def test_delete_draft_or_retired_succeeds(env, status_):
    env.seed_model('TEST-MODEL', '1', status_, PUBLISHED)
    status, body = _call(_delete())
    assert status == 200, body
    assert env.model_row('TEST-MODEL') is None


def test_delete_active_refused_model_active(env):
    env.seed_model('TEST-MODEL', '1', 'ACTIVE', PUBLISHED)
    _assert_refused(env, _delete(), 409, 'MODEL_ACTIVE')


# ---------------------------------------------------------------------------
# Race guards and RETIRED (review g6-8 dataproc cycle 1, Warning 1; mutants U1-U4)
# ---------------------------------------------------------------------------

def _assert_refused_by_condition(env, event, status, code, method):
    """A refusal that only the conditional write catches: the one attempted write is conditional and failed.

    The recorder logs the attempt, so "zero writes" here means exactly one ``method`` call carrying a
    ``ConditionExpression`` and both tables' contents unchanged.
    """
    env.writes.clear()
    before = env.snapshot()
    got, body = _call(event)
    assert got == status, body
    assert _code(body) == code, body
    assert [w[0] for w in env.writes] == [method], env.writes
    assert env.writes[0][1].get('ConditionExpression'), env.writes
    assert env.snapshot() == before, 'table contents changed on a refusal'


def _stale_get_item(env, stale_row):
    """Make the route's status read return ``stale_row`` while the stored row stays as seeded."""
    env.models.get_item = lambda **_kw: {'Item': dict(stale_row)}


def test_create_duplicate_of_active_as_draft_refused_model_exists(env):
    # U4: the conditional put is the only guard; a DRAFT create needs no pointer and passes every other check.
    env.seed_model('TEST-MODEL', '1', 'ACTIVE', PUBLISHED)
    stored = env.model_row('TEST-MODEL')
    # Control: a new version with the same body is created.
    status, body = _call(_event('POST', _body(modelManifestVersion='2', decoderManifestRef=PUBLISHED_2)))
    assert status == 201, body
    _assert_refused_by_condition(env, _event('POST', _body(decoderManifestRef=PUBLISHED_2)), 409, 'MODEL_EXISTS',
                                 'put_item')
    assert env.model_row('TEST-MODEL') == stored


def test_update_retired_to_active_refused_model_retired(env):
    # U2. Control: a DRAFT row on the same published ref activates.
    env.seed_model('CONTROL-MODEL', '1', 'DRAFT', PUBLISHED)
    status, body = _call(_event('PUT', {'modelManifestName': 'CONTROL-MODEL', 'modelManifestVersion': '1',
                                        'status': 'ACTIVE'}))
    assert status == 200, body
    env.seed_model('TEST-MODEL', '1', 'RETIRED', PUBLISHED)
    _assert_refused(env, _put(status='ACTIVE'), 409, 'MODEL_RETIRED')
    assert env.model_row('TEST-MODEL')['status'] == 'RETIRED'


def test_update_when_status_changed_after_read_refused_model_changed(env):
    # U1: the row read as DRAFT became ACTIVE before the write; the ref change must not land on the ACTIVE row.
    env.seed_model('CONTROL-MODEL', '1', 'DRAFT', PUBLISHED)
    status, body = _call(_event('PUT', {'modelManifestName': 'CONTROL-MODEL', 'modelManifestVersion': '1',
                                        'decoderManifestRef': PUBLISHED_2}))
    assert status == 200, body
    env.seed_model('TEST-MODEL', '1', 'ACTIVE', PUBLISHED)
    stored = env.model_row('TEST-MODEL')
    _stale_get_item(env, {**stored, 'status': 'DRAFT'})
    _assert_refused_by_condition(env, _put(decoderManifestRef=PUBLISHED_2), 409, 'MODEL_CHANGED', 'update_item')
    assert env.models_raw.get_item(Key={'pk': stored['pk'], 'sk': stored['sk']})['Item'] == stored


def test_delete_when_row_became_active_after_read_refused_row_kept(env):
    # U3: the row read as DRAFT became ACTIVE before the delete.
    env.seed_model('CONTROL-MODEL', '1', 'DRAFT', PUBLISHED)
    status, body = _call(_event('DELETE', params={'name': 'CONTROL-MODEL', 'version': '1'}))
    assert status == 200, body
    env.seed_model('TEST-MODEL', '1', 'ACTIVE', PUBLISHED)
    stored = env.model_row('TEST-MODEL')
    _stale_get_item(env, {**stored, 'status': 'DRAFT'})
    _assert_refused_by_condition(env, _delete(), 409, 'MODEL_ACTIVE', 'delete_item')
    assert env.models_raw.get_item(Key={'pk': stored['pk'], 'sk': stored['sk']})['Item'] == stored


# ---------------------------------------------------------------------------
# Model attributes and the change event (spec 2026-12-17-platform-core-modules D12, Design § 10)
# ---------------------------------------------------------------------------

_CONTRACT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..', 'shared', 'contract',
                                         'platform-contract.json'))


def _catalogue():
    with open(_CONTRACT) as fh:
        return json.load(fh)['vehicleAttributes']


def _spec(name):
    return next(a for a in _catalogue()['attributes'] if a['name'] == name)


def test_event_source_and_detail_type_equal_contract():
    change = _catalogue()['changeEvent']
    assert api.VEHICLE_ATTRIBUTES_EVENT_SOURCE == change['source']
    assert api.VEHICLE_ATTRIBUTES_EVENT_DETAIL_TYPE == change['detailType']


def test_handler_copies_of_catalogue_values_equal_contract():
    assert api._BODY_TYPES == frozenset(_spec('bodyType')['values'])
    assert api._POWERTRAINS == frozenset(_spec('powertrain')['values'])
    battery = _spec('batteryCapacityKwh')
    assert (battery['min'], battery.get('minExclusive'), battery['max']) == (0, True, api._BATTERY_MAX_KWH)
    assert api._TRIM_CODE.pattern == _spec('trim')['pattern']


def _events_detail(env):
    return [(e['Source'], e['DetailType'], json.loads(e['Detail'])) for e in env.events.entries]


def _model_event(version='1', name='TEST-MODEL'):
    return ('platform.vehicle-attributes', 'vehicle-attributes-changed',
            {'scope': 'model', 'name': name, 'version': version})


def test_create_stores_model_attributes_and_puts_one_event(env):
    trims = {'Long Range': {'batteryCapacityKwh': 82.5}, 'Base': {}}
    status, body = _call(_event('POST', _body(bodyType='suv', batteryCapacityKwh=77.4, trims=trims)))
    assert status == 201, body
    row = env.model_row('TEST-MODEL')
    assert row['bodyType'] == 'suv'
    assert float(row['batteryCapacityKwh']) == 77.4
    assert float(row['trims']['Long Range']['batteryCapacityKwh']) == 82.5 and row['trims']['Base'] == {}
    assert _events_detail(env) == [_model_event()]


@pytest.mark.parametrize('over, code', [
    ({'bodyType': 'spaceship'}, 'INVALID_BODY_TYPE'),
    ({'batteryCapacityKwh': 0}, 'INVALID_BATTERY_CAPACITY'),
    ({'batteryCapacityKwh': -5}, 'INVALID_BATTERY_CAPACITY'),
    ({'batteryCapacityKwh': 300.1}, 'INVALID_BATTERY_CAPACITY'),
    ({'batteryCapacityKwh': '77'}, 'INVALID_BATTERY_CAPACITY'),
    ({'batteryCapacityKwh': True}, 'INVALID_BATTERY_CAPACITY'),
    ({'powertrain': 'ICE_GASOLINE', 'batteryCapacityKwh': 60}, 'BATTERY_ON_ICE'),
    ({'powertrain': 'ICE_DIESEL', 'trims': {'LX': {'batteryCapacityKwh': 1}}}, 'BATTERY_ON_ICE'),
    ({'trims': ['LX']}, 'INVALID_TRIMS'),
    ({'trims': {'bad/code': {}}}, 'INVALID_TRIMS'),
    ({'trims': {'x' * 33: {}}}, 'INVALID_TRIMS'),
    ({'trims': {'LX': {'colour': 'red'}}}, 'INVALID_TRIMS'),
    ({'trims': {'LX': {'batteryCapacityKwh': 301}}}, 'INVALID_BATTERY_CAPACITY'),
])
def test_create_invalid_model_attribute_refused(env, over, code):
    _assert_refused(env, _event('POST', _body(**over)), 400, code)
    assert env.events.entries == []


def test_create_battery_at_max_and_ice_without_battery_succeed(env):
    assert _call(_event('POST', _body(batteryCapacityKwh=300)))[0] == 201
    status, body = _call(_event('POST', _body(modelManifestName='ICE-MODEL', powertrain='ICE_GASOLINE',
                                              bodyType='pickup', trims={'XLT': {}})))
    assert status == 201, body


def test_create_new_version_copies_model_attributes_from_latest(env):
    env.seed_model('TEST-MODEL', '1', 'ACTIVE', PUBLISHED, bodyType='sedan', batteryCapacityKwh=60)
    env.seed_model('TEST-MODEL', '2', 'DRAFT', PUBLISHED, bodyType='suv', batteryCapacityKwh=77,
                   trims={'LR': {'batteryCapacityKwh': 82}})
    status, body = _call(_event('POST', _body(modelManifestVersion='3')))
    assert status == 201, body
    row = env.model_row('TEST-MODEL', '3')
    assert row['bodyType'] == 'suv'
    assert row['batteryCapacityKwh'] == 77
    assert row['trims'] == {'LR': {'batteryCapacityKwh': 82}}


def test_create_new_version_body_overrides_copy(env):
    env.seed_model('TEST-MODEL', '1', 'DRAFT', PUBLISHED, bodyType='sedan', batteryCapacityKwh=60)
    status, body = _call(_event('POST', _body(modelManifestVersion='2', bodyType='wagon', batteryCapacityKwh=None)))
    assert status == 201, body
    row = env.model_row('TEST-MODEL', '2')
    assert row['bodyType'] == 'wagon'
    assert 'batteryCapacityKwh' not in row


def test_create_ice_version_does_not_copy_battery(env):
    env.seed_model('TEST-MODEL', '1', 'DRAFT', PUBLISHED, bodyType='van', batteryCapacityKwh=60,
                   trims={'LR': {'batteryCapacityKwh': 82}})
    status, body = _call(_event('POST', _body(modelManifestVersion='2', powertrain='ICE_DIESEL')))
    assert status == 201, body
    row = env.model_row('TEST-MODEL', '2')
    assert row['bodyType'] == 'van' and 'batteryCapacityKwh' not in row and row['trims'] == {'LR': {}}


def test_update_sets_model_attributes_and_puts_one_event(env):
    env.seed_model('TEST-MODEL', '1', 'ACTIVE', PUBLISHED)
    status, body = _call(_put(bodyType='hatchback', batteryCapacityKwh=58, trims={'SR': {'batteryCapacityKwh': 50}}))
    assert status == 200, body
    row = env.model_row('TEST-MODEL')
    assert (row['bodyType'], row['batteryCapacityKwh']) == ('hatchback', 58)
    assert row['trims'] == {'SR': {'batteryCapacityKwh': 50}}
    assert _events_detail(env) == [_model_event()]


def test_update_null_clears_model_attribute(env):
    env.seed_model('TEST-MODEL', '1', 'DRAFT', PUBLISHED, batteryCapacityKwh=60, bodyType='suv')
    status, body = _call(_put(batteryCapacityKwh=None))
    assert status == 200, body
    row = env.model_row('TEST-MODEL')
    assert 'batteryCapacityKwh' not in row and row['bodyType'] == 'suv'


def test_update_powertrain_change_refused(env):
    env.seed_model('TEST-MODEL', '1', 'DRAFT', PUBLISHED)
    _assert_refused(env, _put(powertrain='HYBRID', description='x'), 409, 'POWERTRAIN_IMMUTABLE')
    assert env.model_row('TEST-MODEL')['powertrain'] == 'EV'
    assert env.events.entries == []
    # Control: sending the same powertrain is allowed.
    assert _call(_put(powertrain='EV', description='x'))[0] == 200


def test_update_battery_on_ice_row_refused(env):
    env.seed_model('TEST-MODEL', '1', 'DRAFT', PUBLISHED, powertrain='ICE_GASOLINE')
    _assert_refused(env, _put(batteryCapacityKwh=50), 400, 'BATTERY_ON_ICE')
    _assert_refused(env, _put(bodyType='spaceship'), 400, 'INVALID_BODY_TYPE')
    assert _call(_put(bodyType='sedan'))[0] == 200


def test_delete_puts_one_event(env):
    env.seed_model('TEST-MODEL', '1', 'DRAFT', PUBLISHED)
    assert _call(_delete())[0] == 200
    assert _events_detail(env) == [_model_event()]


@pytest.mark.parametrize('fail', ['raise', 'refuse'])
def test_event_failure_logs_metric_and_write_succeeds(env, fail, capsys):
    env.events.fail = fail
    status, body = _call(_event('POST', _body(bodyType='suv')))
    assert status == 201, body
    assert env.model_row('TEST-MODEL')['bodyType'] == 'suv'
    emf = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"_aws"' in line]
    assert [m.get('VehicleAttributesEventPutFailed') for m in emf] == [1]
    assert emf[0]['_aws']['CloudWatchMetrics'][0]['Namespace'] == 'Platform/VehicleAttributes'
