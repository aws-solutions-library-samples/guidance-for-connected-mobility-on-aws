"""Per-car store-and-forward size pass (spec D11, task T4.2b) and the S&F campaign-name rule on edit.

A car's stored partitions are the sum over every RUNNING store-and-forward campaign it runs (its ``vehicle:<VIN>``
rows and every ``all`` row).  The API refuses a create, edit, resume or assign that would put a car over
``store_and_forward.max_car_bytes`` with ``PARTITION_CAR_SIZE`` and writes nothing.

The fake campaigns table answers ``status-index`` queries by status and records every write, so a refused request
can be shown to have written nothing.  No AWS calls.
"""
from __future__ import annotations

import copy
import json
import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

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
    import campaign_validation

from tests.manifest_fakes import fake_manifest_tables, model, RaisingVehiclesTable  # noqa: E402

MB = 1_048_576
CAP_MB = 250
AGENT_CFG = {
    'features': {'custom_function_examples': False, 'named_signal_interface': False, 'store_and_forward': True},
    'store_and_forward': {'max_partition_bytes': 100 * MB, 'max_car_bytes': CAP_MB * MB, 'forward_records_per_s': 10,
                          'max_time_to_live_seconds': 2592000},
}
VIN1 = 'VINCAPTEST0000001'
VIN2 = 'VINCAPTEST0000002'
# Retire spec D3 (no baseline): every test car's model is ACTIVE and its decoderManifestRef is published.
MODEL_BASE = 'meridian-azimuth-v1'
_VEHICLE_ITEMS = {vin: {'vehicleId': vin, 'modelManifestName': 'MERIDIAN-AZIMUTH'} for vin in (VIN1, VIN2)}


def _partition(pid, size_mb, unit='MB'):
    return {
        'id': pid,
        'storageOptions': {'storageLocation': f'{pid}_data', 'maximumSize': {'unit': unit, 'value': size_mb},
                           'minimumTimeToLive': {'unit': 'DAYS', 'value': 7}},
        'uploadOptions': {'expression': 'signal(40) < 1'},
    }


def _snf_scheme(*sizes_mb):
    return {'type': 'CONDITION_BASED', 'conditionExpression': 'signal(40) > 0.3',
            'dataPartitions': [_partition(f'p{i}', s) for i, s in enumerate(sizes_mb)]}


PLAIN_SCHEME = {'type': 'TIME_BASED', 'periodMs': 30000}


def _row(cid, name, target, status, scheme, **extra):
    r = {'campaignId': cid, 'campaignName': name, 'targetArn': target, 'status': status,
         'collectionScheme': scheme, 'signalsToCollect': [40],
         'owner': 'platform'}
    r.update(extra)
    return r


class FakeCampaigns:
    """campaigns_table stand-in: get/put/update by campaignId, status-index and targetArn-index queries, name scan."""

    def __init__(self, rows):
        self.rows = {r['campaignId']: copy.deepcopy(r) for r in rows}
        self.writes = []
        self.queries = []
        self.meta = MagicMock()
        self.meta.client.exceptions.ConditionalCheckFailedException = type('CCF', (Exception,), {})

    def get_item(self, Key):
        r = self.rows.get(Key['campaignId'])
        return {'Item': copy.deepcopy(r)} if r else {}

    def put_item(self, Item, ConditionExpression=None):
        self.writes.append(('put', Item['campaignId']))
        if ConditionExpression and Item['campaignId'] in self.rows:
            raise self.meta.client.exceptions.ConditionalCheckFailedException()
        self.rows[Item['campaignId']] = copy.deepcopy(Item)

    def update_item(self, **kw):
        self.writes.append(('update', kw['Key']['campaignId']))
        if kw['Key']['campaignId'] not in self.rows:
            raise self.meta.client.exceptions.ConditionalCheckFailedException()

    def query(self, **kw):
        self.queries.append(kw.get('IndexName'))
        value = kw['ExpressionAttributeValues']
        if kw.get('IndexName') == 'status-index':
            items = [r for r in self.rows.values() if r.get('status') == value[':s']]
            if 'dataPartitions' in kw.get('FilterExpression', ''):
                items = [r for r in items if 'dataPartitions' in (r.get('collectionScheme') or {})]
        elif kw.get('IndexName') == 'targetArn-index':
            items = [r for r in self.rows.values() if r.get('targetArn') == value[':t']]
        else:
            raise AssertionError(f'unexpected query {kw}')
        return {'Items': copy.deepcopy(items)}

    def scan(self, **kw):
        name = kw['ExpressionAttributeValues'][':n']
        return {'Items': copy.deepcopy([r for r in self.rows.values() if r.get('campaignName') == name])}


def _catalog():
    m = MagicMock()
    m.scan.return_value = {'Items': [{'signal_id': s, 'signal_name': f'sig_{s}'} for s in (1, 2, 3, 40)]}
    return m


def _event(method, path, body):
    return {'httpMethod': method, 'path': path, 'queryStringParameters': {}, 'body': json.dumps(body),
            'requestContext': {'authorizer': {'claims': {'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services', 'sub': 't'}}}}


class _Base(unittest.TestCase):
    rows: list = []

    def setUp(self):
        self.table = FakeCampaigns(self.rows)
        ctx_tables = fake_manifest_tables({MODEL_BASE: [1, 2, 3, 40]}, models=[model('MERIDIAN-AZIMUTH', MODEL_BASE)])
        self._patches = [
            patch.object(api, 'campaigns_table', self.table),
            patch.object(api, 'signal_catalog_table', _catalog()),
            patch.object(api, 'decoder_table', ctx_tables.decoder),
            patch.object(api, 'model_manifest_table', ctx_tables.models),
            patch.object(api, '_vehicles_ddb', RaisingVehiclesTable(items=_VEHICLE_ITEMS)),
            patch.object(api, '_resolve_vin_to_vehicle_id', lambda vin: f'veh-{vin}'),
            patch.object(campaign_validation, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def call(self, fn, method, path, body):
        resp = fn(_event(method, path, body))
        return resp['statusCode'], json.loads(resp['body'])

    def assert_cap_refused(self, status, body):
        self.assertEqual(status, 400, body)
        self.assertEqual([e['code'] for e in body['errors']], ['PARTITION_CAR_SIZE'], body)


class TestSchemeBytes(unittest.TestCase):
    def test_sums_mb_and_gb(self):
        scheme = {'dataPartitions': [_partition('a', 50), _partition('b', 1, unit='GB')]}
        self.assertEqual(campaign_validation.snf_scheme_bytes(scheme), 50 * MB + 1024 * MB)

    def test_stored_decimals(self):
        scheme = {'dataPartitions': [_partition('a', Decimal('100'))]}
        self.assertEqual(campaign_validation.snf_scheme_bytes(scheme), 100 * MB)

    def test_no_partitions_is_zero(self):
        self.assertEqual(campaign_validation.snf_scheme_bytes(PLAIN_SCHEME), 0)
        self.assertEqual(campaign_validation.snf_scheme_bytes(None), 0)


class TestCreateAndValidate(_Base):
    rows = []

    def _body(self, *sizes):
        return {'campaignName': 'cms-fleet-telemetry-snf-new',
                'collectionScheme': _snf_scheme(*sizes), 'signalsToCollect': [40]}

    def test_create_own_total_over_cap_refused_and_nothing_written(self):
        status, body = self.call(api.create_campaign, 'POST', '/api/v1/campaigns', self._body(100, 100, 60))
        self.assert_cap_refused(status, body)
        self.assertEqual(self.table.writes, [])

    def test_create_at_cap_accepted(self):
        status, body = self.call(api.create_campaign, 'POST', '/api/v1/campaigns', self._body(100, 100, 50))
        self.assertEqual(status, 201, body)

    def test_validate_reports_cap_error(self):
        status, body = self.call(api.validate_campaign, 'POST', '/api/v1/campaigns/validate', self._body(100, 100, 60))
        self.assertEqual(status, 200, body)
        self.assertFalse(body['ok'])
        self.assertEqual([e['code'] for e in body['errors']], ['PARTITION_CAR_SIZE'])
        self.assertEqual(self.table.writes, [])


class TestAssign(_Base):
    rows = [
        _row('snf-a', 'snf-a', 'template', 'ACTIVE', _snf_scheme(100)),
        _row('plain', 'plain', 'template', 'ACTIVE', PLAIN_SCHEME),
        _row(f'other-{VIN1}', 'other', f'vehicle:{VIN1}', 'RUNNING', _snf_scheme(100, 60)),
        _row(f'paused-{VIN2}', 'paused', f'vehicle:{VIN2}', 'SUSPENDED', _snf_scheme(100, 100)),
    ]

    def assign(self, name, vins):
        return self.call(api.assign_campaign, 'POST', '/api/v1/campaigns/assign',
                         {'campaignName': name, 'vehicles': vins})

    def test_car_over_cap_refuses_whole_request(self):
        # VIN1 runs 160 MB of another campaign; +100 MB = 260 MB > 250 MB.  VIN2 alone would fit.
        status, body = self.assign('snf-a', [VIN2, VIN1])
        self.assert_cap_refused(status, body)
        self.assertIn(VIN1, body['error'])
        self.assertEqual(self.table.writes, [])

    def test_suspended_rows_do_not_count(self):
        # VIN2's 200 MB campaign is SUSPENDED, so the car stores nothing for it: 100 MB fits.
        status, body = self.assign('snf-a', [VIN2])
        self.assertEqual(status, 200, body)
        self.assertEqual(body['assigned'], [VIN2])

    def test_all_rows_count_for_every_car(self):
        self.table.rows['bcast'] = _row('bcast', 'bcast', 'all', 'RUNNING', _snf_scheme(100, 60))
        status, body = self.assign('snf-a', [VIN2])
        self.assert_cap_refused(status, body)

    def test_same_campaign_is_not_counted_twice(self):
        # VIN1 already runs snf-a (100 MB); re-assigning it must not add it again: 100 + 100 (other) = 200 MB fits.
        self.table.rows[f'other-{VIN1}']['collectionScheme'] = _snf_scheme(100)
        self.table.rows[f'snf-a-{VIN1}'] = _row(f'snf-a-{VIN1}', 'snf-a', f'vehicle:{VIN1}', 'RUNNING',
                                                 _snf_scheme(100))
        status, body = self.assign('snf-a', [VIN1])
        self.assertEqual(status, 200, body)
        self.assertEqual(body['alreadyAssigned'], [VIN1])

    def test_exactly_at_cap_accepted(self):
        self.table.rows[f'other-{VIN1}']['collectionScheme'] = _snf_scheme(100, 50)  # 150 + 100 = 250 MB
        status, body = self.assign('snf-a', [VIN1])
        self.assertEqual(status, 200, body)

    def test_non_snf_assign_reads_no_status_index(self):
        status, body = self.assign('plain', [VIN1])
        self.assertEqual(status, 200, body)
        self.assertNotIn('status-index', self.table.queries)


class TestUpdate(_Base):
    rows = [
        _row('snf-t', 'snf-t', 'template', 'ACTIVE', _snf_scheme(50)),
        _row(f'snf-t-{VIN1}', 'snf-t', f'vehicle:{VIN1}', 'RUNNING', _snf_scheme(50)),
        _row(f'snf-t-{VIN2}', 'snf-t', f'vehicle:{VIN2}', 'SUSPENDED', _snf_scheme(50)),
        _row(f'other-{VIN1}', 'other', f'vehicle:{VIN1}', 'RUNNING', _snf_scheme(100, 60)),
        _row(f'big-{VIN2}', 'big', f'vehicle:{VIN2}', 'RUNNING', _snf_scheme(100, 100)),
    ]

    def update(self, body):
        return self.call(api.update_campaign, 'PUT', '/api/v1/campaigns', body)

    def test_template_edit_over_cap_on_running_assignment_refused(self):
        # VIN1: 160 MB other + 100 MB edited = 260 MB.
        status, body = self.update({'campaignId': 'snf-t', 'collectionScheme': _snf_scheme(100)})
        self.assert_cap_refused(status, body)
        self.assertEqual(self.table.writes, [])

    def test_template_edit_ignores_suspended_assignment(self):
        # Only VIN2's assignment is SUSPENDED; VIN2 runs 200 MB of 'big', which 90 MB would overflow if counted.
        del self.table.rows[f'snf-t-{VIN1}']
        status, body = self.update({'campaignId': 'snf-t', 'collectionScheme': _snf_scheme(90)})
        self.assertEqual(status, 200, body)

    def test_template_edit_within_cap_accepted(self):
        status, body = self.update({'campaignId': 'snf-t', 'collectionScheme': _snf_scheme(90)})
        self.assertEqual(status, 200, body)

    def test_all_row_checks_the_fullest_car_without_naming_it(self):
        self.table.rows['bc'] = _row('bc', 'bc', 'template', 'ACTIVE', _snf_scheme(10))
        self.table.rows['bc-all'] = _row('bc-all', 'bc', 'all', 'RUNNING', _snf_scheme(10))
        # Fullest car is VIN2 with 200 MB: + 60 MB = 260 MB.
        status, body = self.update({'campaignId': 'bc', 'collectionScheme': _snf_scheme(60)})
        self.assert_cap_refused(status, body)
        self.assertNotIn(VIN2, body['error'])
        self.assertNotIn(VIN1, body['error'])

    def test_resume_over_cap_refused(self):
        # Resuming VIN2's snf-t (50 MB) next to 'big' (200 MB): 250 MB fits; make 'big' 210 MB so it doesn't.
        self.table.rows[f'big-{VIN2}']['collectionScheme'] = _snf_scheme(100, 100, 10)
        status, body = self.update({'campaignId': f'snf-t-{VIN2}', 'status': 'RUNNING'})
        self.assert_cap_refused(status, body)
        self.assertEqual(self.table.writes, [])

    def test_resume_within_cap_accepted(self):
        status, body = self.update({'campaignId': f'snf-t-{VIN2}', 'status': 'RUNNING'})
        self.assertEqual(status, 200, body)

    def test_suspend_is_never_refused(self):
        self.table.rows[f'other-{VIN1}']['collectionScheme'] = _snf_scheme(100, 100, 100)
        status, body = self.update({'campaignId': f'snf-t-{VIN1}', 'status': 'SUSPENDED'})
        self.assertEqual(status, 200, body)


class TestTemplatelessEdit(_Base):
    """Content edits of an assignment row with no template (the single-row path), review g4-5 cycle 1 W1/W2."""
    rows = [
        _row(f'solo-{VIN1}', 'solo', f'vehicle:{VIN1}', 'RUNNING', _snf_scheme(50)),
        _row(f'paused-{VIN1}', 'paused', f'vehicle:{VIN1}', 'SUSPENDED', _snf_scheme(10)),
        _row(f'other-{VIN1}', 'other', f'vehicle:{VIN1}', 'RUNNING', _snf_scheme(100, 100)),
    ]

    def update(self, body):
        return self.call(api.update_campaign, 'PUT', '/api/v1/campaigns', body)

    def test_running_edit_over_cap_refused_and_nothing_written(self):
        # VIN1: 200 MB other + 60 MB edited = 260 MB.
        status, body = self.update({'campaignId': f'solo-{VIN1}', 'collectionScheme': _snf_scheme(60)})
        self.assert_cap_refused(status, body)
        self.assertEqual(self.table.writes, [])

    def test_running_edit_at_cap_accepted(self):
        status, body = self.update({'campaignId': f'solo-{VIN1}', 'collectionScheme': _snf_scheme(50)})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.table.writes, [('update', f'solo-{VIN1}')])

    def test_edit_that_resumes_is_cap_checked(self):
        # The row is SUSPENDED, but the edit sets RUNNING: 200 + 50 (solo) + 10 = 260 MB.
        status, body = self.update({'campaignId': f'paused-{VIN1}', 'collectionScheme': _snf_scheme(10),
                                    'status': 'RUNNING'})
        self.assert_cap_refused(status, body)
        self.assertEqual(self.table.writes, [])

    def test_edit_that_suspends_is_not_cap_checked(self):
        # 260 MB if counted, but the edit takes the row off the car.
        status, body = self.update({'campaignId': f'solo-{VIN1}', 'collectionScheme': _snf_scheme(60),
                                    'status': 'SUSPENDED'})
        self.assertEqual(status, 200, body)


class TestLegacyRowWithoutName(_Base):
    rows = [
        {'campaignId': f'legacy-{VIN1}', 'targetArn': f'vehicle:{VIN1}', 'status': 'RUNNING',
         'collectionScheme': PLAIN_SCHEME, 'signalsToCollect': [40],
         'owner': 'platform'},
    ]

    def test_snf_edit_of_row_without_campaign_name_refused(self):
        status, body = self.call(api.update_campaign, 'PUT', '/api/v1/campaigns',
                                 {'campaignId': f'legacy-{VIN1}', 'collectionScheme': _snf_scheme(50)})
        self.assertEqual(status, 400, body)
        self.assertEqual([e['code'] for e in body['errors']], ['PARTITION_NAME_INVALID'])
        self.assertEqual(self.table.writes, [])

    def test_plain_edit_of_row_without_campaign_name_still_accepted(self):
        status, body = self.call(api.update_campaign, 'PUT', '/api/v1/campaigns',
                                 {'campaignId': f'legacy-{VIN1}', 'collectionScheme': {'type': 'TIME_BASED',
                                                                                      'periodMs': 60000}})
        self.assertEqual(status, 200, body)


if __name__ == '__main__':
    unittest.main()


# prompt 302: connected-services grants need a CS-portal ID token; claims above carry its aud.
import os as _p302_os  # noqa: E402
from unittest.mock import patch as _p302_patch  # noqa: E402

_CS_PORTAL_ENV = _p302_patch.dict(_p302_os.environ, {'CS_PORTAL_CLIENT_ID': 'cs-portal-client-test'})


def setUpModule():
    _CS_PORTAL_ENV.start()


def tearDownModule():
    _CS_PORTAL_ENV.stop()
