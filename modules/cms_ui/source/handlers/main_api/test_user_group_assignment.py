"""SDV OTA v1a review g7a c3 C1: main_api's user-management routes can't grant (or strip) OTA groups.

The Cognito pool is shared with the OTA API. On staging every Federate sign-in is auto-assigned ``platform-admin``,
which makes it a main_api admin, so ``POST /api/v1/users`` and ``PUT /api/v1/users/{username}`` may set only the CMS
roles. Otherwise any employee could add themselves to the hand-managed OTA admin group (``ota-admin``) and hold the
D34 OTA signing authority alone.

Run: ``cd modules/cms_ui/source/handlers/main_api && python -m pytest test_user_group_assignment.py -q``
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
os.environ['DRIVER_SELF_GUARD_ENABLED'] = 'true'
os.environ.setdefault('DRIVERS_TABLE_NAME', 'test-drivers')
os.environ.setdefault('VEHICLES_TABLE_NAME', 'test-vehicles')
os.environ.setdefault('FLEET_ENROLLMENT_TABLE_NAME', 'test-enrollment')
os.environ.setdefault('USER_POOL_ID', 'us-east-2_EXAMPLE')
os.environ.setdefault('SAFETY_EVENTS_TABLE_NAME', 'test-safety-events')
os.environ.setdefault('FLEETS_TABLE_NAME', 'test-fleets')
os.environ.setdefault('DASHBOARD_METRICS_CACHE_TABLE', 'test-cache')
os.environ.setdefault('SERVICE_HISTORY_TABLE_NAME', 'test-service-history')

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)
cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', cache_stub)
event_catalog_stub = MagicMock()
sys.modules.setdefault('event_catalog_helper', event_catalog_stub)

import index  # noqa: E402

OTA_GROUPS = ('ota-admin', 'sw-release-manager', 'ota-campaign-operator')
ADMIN_CLAIMS = {'email': 'employee@example.com', 'custom:tenantId': 't', 'cognito:groups': 'platform-admin'}


def _event(method, path, body):
    return {'httpMethod': method, 'path': path, 'body': json.dumps(body),
            'requestContext': {'authorizer': {'claims': ADMIN_CLAIMS}},
            'queryStringParameters': {}, 'pathParameters': None, 'headers': {}}


def _call(method, path, body, existing=(), status='CONFIRMED', attrs=(), list_error=None, next_token=None):
    cognito = MagicMock()
    groups = {'Groups': [{'GroupName': g} for g in existing]}
    if next_token:
        groups['NextToken'] = next_token
    cognito.admin_list_groups_for_user.return_value = groups
    if list_error:
        cognito.admin_list_groups_for_user.side_effect = list_error
    cognito.admin_get_user.return_value = {'UserStatus': status,
                                           'UserAttributes': [{'Name': k, 'Value': v} for k, v in attrs]}
    cognito.admin_create_user.return_value = {}
    with patch.object(index, 'boto3') as mock_boto3:
        mock_boto3.client.return_value = cognito
        resp = index.handler(_event(method, path, body), {})
    return resp, cognito


class OtaGroupsNotAssignable(unittest.TestCase):

    def test_put_refuses_every_ota_group_and_never_calls_cognito(self):
        for group in OTA_GROUPS + ('connected-services', 'anything'):
            with self.subTest(group=group):
                resp, cognito = _call('PUT', '/api/v1/users/AmazonFederate_employee', {'group': group})
                self.assertEqual(resp['statusCode'], 403, resp)
                self.assertEqual(json.loads(resp['body'])['error'], 'GROUP_NOT_ASSIGNABLE')
                cognito.admin_add_user_to_group.assert_not_called()
                cognito.admin_remove_user_from_group.assert_not_called()

    def test_post_refuses_every_ota_group_and_never_creates_the_user(self):
        for group in OTA_GROUPS:
            with self.subTest(group=group):
                resp, cognito = _call('POST', '/api/v1/users', {'email': 'x@example.com', 'group': group})
                self.assertEqual(resp['statusCode'], 403, resp)
                cognito.admin_create_user.assert_not_called()
                cognito.admin_add_user_to_group.assert_not_called()

    def test_non_string_group_refused(self):
        resp, cognito = _call('PUT', '/api/v1/users/u', {'group': ['ota-admin']})
        self.assertEqual(resp['statusCode'], 403, resp)
        cognito.admin_add_user_to_group.assert_not_called()

    def test_role_change_keeps_groups_outside_the_cms_set(self):
        resp, cognito = _call('PUT', '/api/v1/users/u', {'group': 'fleet-operator'},
                              existing=('platform-admin', 'ota-admin', 'sw-release-manager', 'connected-services'))
        self.assertEqual(resp['statusCode'], 200, resp)
        removed = [c.kwargs['GroupName'] for c in cognito.admin_remove_user_from_group.call_args_list]
        self.assertEqual(removed, ['platform-admin'])
        cognito.admin_add_user_to_group.assert_called_once_with(
            UserPoolId='us-east-2_EXAMPLE', Username='u', GroupName='fleet-operator')

    def test_cms_roles_still_assignable(self):
        for group in ('platform-admin', 'fleet-operator', 'fleet-viewer', 'fleet-guest', 'connect-agent',
                      'product-engineer'):
            with self.subTest(group=group):
                resp, cognito = _call('POST', '/api/v1/users', {'email': 'x@example.com', 'group': group})
                self.assertEqual(resp['statusCode'], 201, resp)
                cognito.admin_add_user_to_group.assert_called_once()


REPO_ROOT = os.path.abspath(os.path.join(SCRIPT_DIR, *(['..'] * 5)))
SHARED_CONTRACT = os.path.join(REPO_ROOT, 'shared', 'contract', 'platform-contract.json')


def _module_groups():
    """Module-owned groups (platform split R1) from the shared contract. Fails, never skips, without `make init`."""
    with open(SHARED_CONTRACT) as fh:
        groups = [g['name'] for g in json.load(fh)['groups'] if g['kind'] == 'module']
    assert groups, 'the shared contract lists no module group'
    return groups


class ModuleGroupsNotAssignable(unittest.TestCase):
    """Platform split R1: a module creates its own groups (connectivity-admin for SDV); core's admin routes can't
    grant them, and a user holding one is not managed here."""

    def test_put_and_post_refuse_every_module_group(self):
        for group in _module_groups():
            with self.subTest(group=group):
                resp, cognito = _call('PUT', '/api/v1/users/AmazonFederate_employee', {'group': group})
                self.assertEqual(resp['statusCode'], 403, resp)
                self.assertEqual(json.loads(resp['body'])['error'], 'GROUP_NOT_ASSIGNABLE')
                cognito.admin_add_user_to_group.assert_not_called()
                cognito.admin_remove_user_from_group.assert_not_called()
                resp, cognito = _call('POST', '/api/v1/users', {'email': 'x@example.com', 'group': group})
                self.assertEqual(resp['statusCode'], 403, resp)
                cognito.admin_create_user.assert_not_called()

    def test_role_change_keeps_a_module_group(self):
        for group in _module_groups():
            with self.subTest(group=group):
                resp, cognito = _call('PUT', '/api/v1/users/u', {'group': 'fleet-viewer'},
                                      existing=('fleet-operator', group))
                self.assertEqual(resp['statusCode'], 200, resp)
                removed = [c.kwargs['GroupName'] for c in cognito.admin_remove_user_from_group.call_args_list]
                self.assertEqual(removed, ['fleet-operator'])


ACTIONS = {  # PUT action -> the Cognito call it makes
    'disable': 'admin_disable_user', 'enable': 'admin_enable_user', 'resetPassword': 'admin_reset_user_password',
    'setTempPassword': 'admin_set_user_password', 'resendInvite': 'admin_create_user',
}
PASSWORD_ACTIONS = ('resetPassword', 'setTempPassword', 'resendInvite')
FEDERATED_ID = '[{"userId":"otaadmin","providerName":"AmazonFederate"}]'


class ProtectedTargets(unittest.TestCase):
    """Security g7a c2 W1 / S1: no password, enable/disable or delete on an OTA-group holder or another portal's user,
    and no password action on a federated profile (that would let the caller sign in as them)."""

    def _put(self, action, **kw):
        return _call('PUT', '/api/v1/users/AmazonFederate_otaadmin', {'action': action, 'tempPassword': 'Xx1!aaaa'}, **kw)

    def test_actions_refused_on_ota_and_other_portal_group_holders(self):
        for group in OTA_GROUPS + ('connected-services',) + tuple(_module_groups()):
            for action, call in ACTIONS.items():
                with self.subTest(group=group, action=action):
                    resp, cognito = self._put(action, existing=('platform-admin', group))
                    self.assertEqual(resp['statusCode'], 403, resp)
                    self.assertEqual(json.loads(resp['body'])['error'], 'USER_NOT_MANAGED_HERE')
                    getattr(cognito, call).assert_not_called()

    def test_delete_refused_on_ota_group_holder(self):
        for group in OTA_GROUPS + tuple(_module_groups()):
            with self.subTest(group=group):
                resp, cognito = _call('DELETE', '/api/v1/users/AmazonFederate_otaadmin', {}, existing=(group,))
                self.assertEqual(resp['statusCode'], 403, resp)
                self.assertEqual(json.loads(resp['body'])['error'], 'USER_NOT_MANAGED_HERE')
                cognito.admin_delete_user.assert_not_called()

    def test_password_actions_refused_on_federated_profile_with_cms_roles_only(self):
        for kw in ({'status': 'EXTERNAL_PROVIDER'}, {'attrs': (('identities', FEDERATED_ID),)}):
            for action in PASSWORD_ACTIONS:
                with self.subTest(kw=kw, action=action):
                    resp, cognito = self._put(action, existing=('platform-admin',), **kw)
                    self.assertEqual(resp['statusCode'], 403, resp)
                    self.assertEqual(json.loads(resp['body'])['error'], 'FEDERATED_USER')
                    getattr(cognito, ACTIONS[action]).assert_not_called()

    def test_lookup_failure_or_paged_groups_refuse(self):
        for kw in ({'list_error': RuntimeError('throttled')}, {'next_token': 'more'}):
            with self.subTest(kw=kw):
                resp, cognito = self._put('setTempPassword', existing=('fleet-operator',), **kw)
                self.assertEqual(resp['statusCode'], 403, resp)
                cognito.admin_set_user_password.assert_not_called()

    def test_native_cms_user_still_managed(self):
        for action, call in ACTIONS.items():
            with self.subTest(action=action):
                resp, cognito = self._put(action, existing=('fleet-operator',))
                self.assertEqual(resp['statusCode'], 200, resp)
                getattr(cognito, call).assert_called_once()
        resp, cognito = _call('DELETE', '/api/v1/users/FleetManager@example.com', {}, existing=('fleet-operator',))
        self.assertEqual(resp['statusCode'], 200, resp)
        cognito.admin_delete_user.assert_called_once()

    def test_federated_user_can_still_be_disabled_when_cms_roles_only(self):
        """Disable/enable/delete have no takeover effect on a federated CMS-only user, so they stay available."""
        resp, cognito = self._put('disable', existing=('platform-admin',), status='EXTERNAL_PROVIDER')
        self.assertEqual(resp['statusCode'], 200, resp)
        cognito.admin_disable_user.assert_called_once()


if __name__ == '__main__':
    unittest.main()
