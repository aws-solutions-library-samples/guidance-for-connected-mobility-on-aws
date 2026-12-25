"""Campaign create/update refuse a python custom function whose script is missing (spec p481 D5).

DynamoDB faked as in test_campaign_create_2c / test_campaign_update_2c (MagicMock tables + manifest fakes);
S3 is a botocore Stubber on a real client patched in as ``api.s3``.

Mutants caught: update skipping the script check (TestUpdate.test_missing_script_refused_nothing_written);
create skipping it (TestCreate.test_missing_script_refused_nothing_written).
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

import boto3
from botocore.stub import Stubber

LAMBDA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lambda'))
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)
TESTS_DIR = os.path.abspath(os.path.dirname(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

with patch.dict(os.environ, {
    'SIGNAL_CATALOG_TABLE': 'test-signal-catalog',
    'DATA_SOURCE_CONFIGS_TABLE': 'test-data-sources',
    'MANIFESTS_BUCKET': 'test-manifests',
    'CAMPAIGNS_TABLE': 'test-campaigns',
    'DEPLOYMENT_STAGE': 'test',
    'AWS_DEFAULT_REGION': os.environ.get('AWS_DEFAULT_REGION', 'us-west-2'),
}):
    import data_processing_api as api

import campaign_validation  # noqa: E402
from manifest_fakes import RaisingVehiclesTable, fake_manifest_tables, model  # noqa: E402

_BUCKET = 'cms-test-campaign-scripts-us-west-2-123456789012'
_OWNER = '123456789012'
_CLIENT = 'cs-portal-client-test'
_NAME = 'cms-fleet-telemetry-p481-python'
_EXPR = "custom_function('python', 'scripts/door-count/', 'rising_edge_count', signal(1) == 1)"
_KEY = 'scripts/door-count/rising_edge_count.py'
_SCHEME = {'type': 'CONDITION_BASED', 'conditionExpression': _EXPR}
_WRITES = ('put_item', 'update_item', 'delete_item', 'batch_writer', 'transact_write_items')


def _event(method, body):
    return {
        'httpMethod': method, 'path': '/campaigns', 'queryStringParameters': {},
        'body': json.dumps(body),
        'requestContext': {'authorizer': {'claims': {
            'aud': _CLIENT, 'token_use': 'id', 'cognito:groups': 'connected-services', 'sub': 'test-sub',
        }}},
    }


class _Base(unittest.TestCase):
    def setUp(self):
        tables = fake_manifest_tables({'retired-base-v1': [1, 2, 3], 'meridian-azimuth-v1': [1, 2, 3]},
                                      models=[model('MERIDIAN-AZIMUTH', 'meridian-azimuth-v1')])
        self.campaigns = MagicMock()
        self.campaigns.meta.client.exceptions.ConditionalCheckFailedException = type('CCF', (Exception,), {})
        self.campaigns.scan.return_value = {'Items': []}
        catalog = MagicMock()
        catalog.scan.return_value = {'Items': [{'signal_id': s} for s in (1, 2, 3)]}
        self.s3 = boto3.client('s3', region_name='us-west-2',
                               aws_access_key_id='testing', aws_secret_access_key='testing')
        self.stub = Stubber(self.s3)
        self.stub.activate()
        features = dict(campaign_validation._agent_config()['features'], python_custom_functions=True)
        self._patches = [
            patch.dict(os.environ, {'CS_PORTAL_CLIENT_ID': _CLIENT, 'CAMPAIGN_SCRIPTS_BUCKET': _BUCKET,
                                    'CAMPAIGN_SCRIPTS_BUCKET_OWNER': _OWNER}),
            patch.dict(campaign_validation._agent_config(), {'features': features}),
            patch.object(api, 's3', self.s3),
            patch.object(api, 'campaigns_table', self.campaigns),
            patch.object(api, 'signal_catalog_table', catalog),
            patch.object(api, 'decoder_table', tables.decoder),
            patch.object(api, 'model_manifest_table', tables.models),
            patch.object(api, '_vehicles_ddb', RaisingVehiclesTable()),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self.stub.deactivate()

    def _head_ok(self):
        self.stub.add_response('head_object', {'ContentLength': 10},
                               {'Bucket': _BUCKET, 'Key': _KEY, 'ExpectedBucketOwner': _OWNER})

    def _head_missing(self):
        self.stub.add_client_error('head_object', service_error_code='404', http_status_code=404,
                                   expected_params={'Bucket': _BUCKET, 'Key': _KEY, 'ExpectedBucketOwner': _OWNER})

    def _writes(self):
        return [c for c in self.campaigns.method_calls if c[0] in _WRITES]

    def _assert_missing(self, resp):
        self.assertEqual(resp['statusCode'], 400, resp['body'])
        body = json.loads(resp['body'])
        self.assertEqual([e['code'] for e in body['errors']], ['CONDITION_PYTHON_SCRIPT_MISSING'])
        self.assertIn(_KEY, body['error'])
        self.assertEqual(self._writes(), [])
        self.stub.assert_no_pending_responses()


class TestCreate(_Base):
    def _create(self):
        return api.handler(_event('POST', {'campaignName': _NAME, 'collectionScheme': _SCHEME,
                                           'signalsToCollect': [1]}), {})

    def test_missing_script_refused_nothing_written(self):
        self._head_missing()
        self._assert_missing(self._create())

    def test_present_script_accepted(self):
        self._head_ok()
        resp = self._create()
        self.assertEqual(resp['statusCode'], 201, resp['body'])
        self.campaigns.put_item.assert_called_once()
        self.stub.assert_no_pending_responses()

    def test_no_bucket_configured_refused(self):
        with patch.dict(os.environ, {'CAMPAIGN_SCRIPTS_BUCKET': ''}):
            resp = self._create()
        self.assertEqual(resp['statusCode'], 400, resp['body'])
        self.assertEqual([e['code'] for e in json.loads(resp['body'])['errors']], ['FEATURE_PYTHON_FUNCTION'])
        self.assertEqual(self._writes(), [])


class TestUpdate(_Base):
    def setUp(self):
        super().setUp()
        row = {'campaignId': _NAME, 'campaignName': _NAME, 'targetArn': 'template', 'status': 'ACTIVE',
               'owner': 'oem', 'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
               'signalsToCollect': [1]}
        self.campaigns.get_item.side_effect = (
            lambda Key, **_kw: {'Item': row} if Key['campaignId'] == _NAME else {})

    def _update(self):
        return api.handler(_event('PUT', {'campaignId': _NAME, 'collectionScheme': _SCHEME,
                                          'signalsToCollect': [1]}), {})

    def test_missing_script_refused_nothing_written(self):
        self._head_missing()
        self._assert_missing(self._update())

    def test_present_script_accepted(self):
        self._head_ok()
        resp = self._update()
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        self.assertTrue(self._writes())
        self.stub.assert_no_pending_responses()


class TestAssign(_Base):
    """p481 review c1 S2: assignment re-checks the scripts (a script deleted since create)."""

    def setUp(self):
        super().setUp()
        row = {'campaignId': _NAME, 'campaignName': _NAME, 'targetArn': 'template', 'status': 'ACTIVE',
               'owner': 'oem', 'collectionScheme': _SCHEME, 'signalsToCollect': [1]}
        self.campaigns.get_item.side_effect = (
            lambda Key, **_kw: {'Item': row} if Key['campaignId'] == _NAME else {})

    def _assign(self):
        ev = _event('POST', {'campaignName': _NAME, 'vehicles': ['1HGBH41JXMN109186']})
        ev['path'] = '/campaigns/assign'
        return api.handler(ev, {})

    def test_missing_script_refused_nothing_written(self):
        self._head_missing()
        self._assert_missing(self._assign())


if __name__ == '__main__':
    unittest.main()
