"""Authorization of the data-processing /signals write routes.

Issue ``2026-12-07-signals-writes-no-access-check``: POST/PUT/DELETE /signals wrote the platform-wide
signal catalog for any caller the API's Cognito authorizer admitted. They now follow the neighbouring
write routes' rule (``_require_signal_catalog_write``): the campaign write groups, then the owner rule,
under which a fleet operator may not write a row with no fleet owner. Catalog rows have none, so only
``platform-admin`` and ``connected-services`` may write them.

Each refusal test asserts 403 AND that the catalog table was not called; each admitted case asserts the
write ran with the request's key, so a fake that never writes can't pass the refusals vacuously.
GET stays open to any authenticated caller (unchanged).
"""

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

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
}):
    import data_processing_api as api  # noqa: E402


_BODY = {'signal_group': 'custom', 'signal_name': 'Vehicle.Test.Signal', 'data_type': 'DOUBLE',
         'description': 'probe'}
_WRITES = [('POST', 'put_item'), ('PUT', 'update_item'), ('DELETE', 'update_item')]


def _event(method, groups=None, fleet_ids=None, sub='sub-1', claims=True):
    ctx = {}
    if claims:
        c = {}
        if groups is not None:
            c['cognito:groups'] = ','.join(groups)
            c.update({'aud': 'cs-portal-client-test', 'token_use': 'id'})  # prompt 302: CS-portal ID token
        if sub is not None:
            c['sub'] = sub
        if fleet_ids is not None:
            c['custom:fleetIds'] = fleet_ids
        ctx = {'authorizer': {'claims': c}}
    return {'httpMethod': method, 'path': '/api/v1/signals', 'queryStringParameters': {},
            'body': json.dumps(_BODY), 'requestContext': ctx}


def _call(event):
    table = MagicMock()
    table.query.return_value = {'Items': []}
    with patch.object(api, 'signal_catalog_table', table):
        res = api.handler(event, None)
    return res, table


class TestAdmitted(unittest.TestCase):
    """Must-succeed controls: admin and OEM callers write, with the request's key."""

    def _assert_written(self, method, op, groups):
        res, table = _call(_event(method, groups))
        self.assertIn(res['statusCode'], (200, 201), res)
        getattr(table, op).assert_called_once()
        kwargs = getattr(table, op).call_args.kwargs
        if op == 'put_item':
            self.assertEqual(kwargs['Item']['signal_name'], 'Vehicle.Test.Signal')
            self.assertEqual(kwargs['Item']['signal_group'], 'custom')
        else:
            self.assertEqual(kwargs['Key'], {'signal_group': 'custom', 'signal_name': 'Vehicle.Test.Signal'})

    def test_platform_admin_writes(self):
        for method, op in _WRITES:
            with self.subTest(method=method):
                self._assert_written(method, op, ['platform-admin'])

    def test_connected_services_writes(self):
        for method, op in _WRITES:
            with self.subTest(method=method):
                self._assert_written(method, op, ['connected-services'])

    def test_admin_who_is_also_a_fleet_operator_writes(self):
        for method, op in _WRITES:
            with self.subTest(method=method):
                self._assert_written(method, op, ['fleet-operator', 'platform-admin'])


class TestRefused(unittest.TestCase):
    """Every refused caller: 403 and no catalog table call at all."""

    def _assert_refused(self, event):
        res, table = _call(event)
        self.assertEqual(res['statusCode'], 403, res)
        self.assertEqual(json.loads(res['body']), {'error': 'Forbidden'})
        self.assertEqual(table.mock_calls, [], 'a refused write must not touch the catalog table')

    def test_fleet_viewer_refused(self):
        for method, _ in _WRITES:
            with self.subTest(method=method):
                self._assert_refused(_event(method, ['fleet-viewer'], fleet_ids='FLEET-A'))

    def test_fleet_operator_one_fleet_refused(self):
        for method, _ in _WRITES:
            with self.subTest(method=method):
                self._assert_refused(_event(method, ['fleet-operator'], fleet_ids='FLEET-A'))

    def test_fleet_operator_two_fleets_refused(self):
        for method, _ in _WRITES:
            with self.subTest(method=method):
                self._assert_refused(_event(method, ['fleet-operator'], fleet_ids='FLEET-A,FLEET-B'))

    def test_fleet_operator_without_fleet_ids_refused(self):
        for method, _ in _WRITES:
            with self.subTest(method=method):
                self._assert_refused(_event(method, ['fleet-operator'], fleet_ids=' , '))

    def test_no_group_refused(self):
        for method, _ in _WRITES:
            with self.subTest(method=method):
                self._assert_refused(_event(method, groups=None))

    def test_unknown_group_refused(self):
        for method, _ in _WRITES:
            with self.subTest(method=method):
                self._assert_refused(_event(method, ['fleet-guest']))

    def test_no_claims_refused(self):
        for method, _ in _WRITES:
            with self.subTest(method=method):
                self._assert_refused(_event(method, claims=False))

    def test_admin_without_sub_refused(self):
        for method, _ in _WRITES:
            with self.subTest(method=method):
                self._assert_refused(_event(method, ['platform-admin'], sub=None))

    def test_unknown_method_checked_as_a_write(self):
        self._assert_refused(_event('PATCH', ['fleet-viewer']))


class TestUnknownMethodAdmitted(unittest.TestCase):
    def test_admin_patch_gets_405_and_no_table_call(self):
        res, table = _call(_event('PATCH', ['platform-admin']))
        self.assertEqual(res['statusCode'], 405, res)
        self.assertEqual(table.mock_calls, [])


class TestReadUnchanged(unittest.TestCase):
    def test_get_open_to_a_fleet_viewer(self):
        res, table = _call(_event('GET', ['fleet-viewer'], fleet_ids='FLEET-A'))
        self.assertEqual(res['statusCode'], 200, res)
        table.query.assert_called_once()

    def test_get_open_to_a_caller_in_no_group(self):
        res, table = _call(_event('GET', groups=None))
        self.assertEqual(res['statusCode'], 200, res)


@pytest.fixture(autouse=True)
def _no_aws(monkeypatch):
    for k in ('AWS_PROFILE', 'AWS_SESSION_TOKEN'):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'x')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'x')
    monkeypatch.setenv('AWS_ENDPOINT_URL', 'http://127.0.0.1:1')
    monkeypatch.setenv('CS_PORTAL_CLIENT_ID', 'cs-portal-client-test')  # prompt 302
