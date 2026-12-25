#!/usr/bin/env python3
"""Vehicle responses carry the fault setter as a role, never an identity.

Issue 2026-11-12-fleet-console-raw-labels: the vehicle list, detail and update
responses returned the whole vehicle row, so ``faultState.setBy`` (an operator's
email, or a script's ``<IAM user>+<script>@script.cms.internal``) reached every
browser that opened the car. ``fault_state_view`` drops it and adds ``setByRole``.

Run from the repo root::

    python3 -m pytest modules/cms_ui/source/handlers/main_api/test_fault_state_view.py -v
"""
from __future__ import annotations

import copy
import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
os.environ.setdefault('VEHICLES_TABLE_NAME', 'test-vehicles')
os.environ.setdefault('FLEETS_TABLE_NAME', 'test-fleets')
os.environ.setdefault('DASHBOARD_METRICS_CACHE_TABLE', 'test-cache')
os.environ.setdefault('MODEL_MANIFEST_TABLE_NAME', 'test-model-manifest')
os.environ.setdefault('VEHICLE_CERTIFICATES_TABLE_NAME', 'test-vehicle-certificates')
os.environ.setdefault('TRIPS_TABLE_NAME', 'test-trips')
os.environ.setdefault('SAFETY_EVENTS_TABLE_NAME', 'test-safety-events')
os.environ.setdefault('MAINTENANCE_ALERTS_TABLE_NAME', 'test-maintenance')
os.environ.setdefault('TELEMETRY_TABLE_NAME', 'test-telemetry')
os.environ.setdefault('DRIVERS_TABLE_NAME', 'test-drivers')
os.environ.setdefault('DEPLOYMENT_STAGE', 'test')
os.environ.setdefault('CAMPAIGNS_TABLE_NAME', 'test-campaigns')

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)

cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', cache_stub)

event_catalog_stub = MagicMock()
event_catalog_stub.enrich_event_with_catalog = MagicMock()
event_catalog_stub.normalize_event_response = MagicMock()
sys.modules.setdefault('event_catalog_helper', event_catalog_stub)

import fault_state_view  # noqa: E402
import index  # noqa: E402

SCRIPT_PRINCIPAL = 'jdoe-iam+fc-cms-take-fault-set@script.cms.internal'
PERSON_EMAIL = 'pat.lee@example.com'
VID = 'VEH-FS-001'

FAULT_STATE = {
    'ecus': {'2': {'req': '0x7E1', 'resp': '0x7E9', 'dtcs': ['P0420']}},
    'eventIds': ['maintenance.catalyst_efficiency_low'],
    'setAt': '2026-11-12T14:09:33+00:00',
    'setBy': SCRIPT_PRINCIPAL,
    'requestId': 'abcd1234',
}

ADMIN = {'cognito:groups': 'platform-admin', 'email': 'admin@example.com'}


def _row(fault_state=None):
    row = {
        'vehicleId': VID,
        'vin': VID,
        'dataSource': 'vehicle-telemetry',
        'fleetId': 'FLEET-001',
        'make': 'Meridian',
        'model': 'Crestwind',
        'year': '2024',
        'status': 'active',
        'createdAt': '2026-01-01T00:00:00Z',
    }
    if fault_state is not None:
        row['faultState'] = copy.deepcopy(fault_state)
    return row


class FaultStateViewHelperTest(unittest.TestCase):
    def test_script_principal_is_script(self):
        self.assertEqual(fault_state_view.fault_setter_role(SCRIPT_PRINCIPAL), 'script')
        self.assertEqual(fault_state_view.fault_setter_role('X+Y@SCRIPT.CMS.INTERNAL'), 'script')

    def test_bare_name_is_script(self):
        for bare in ('pattern-sample-online', 'architect-enable-clear-button', 'seed'):
            self.assertEqual(fault_state_view.fault_setter_role(bare), 'script', bare)

    def test_email_is_operator(self):
        self.assertEqual(fault_state_view.fault_setter_role(PERSON_EMAIL), 'operator')
        # The simulation API's own fallback when a claim has no email or username.
        self.assertEqual(fault_state_view.fault_setter_role('operator'), 'operator')

    def test_missing_is_none(self):
        for missing in (None, '', '   ', 42):
            self.assertIsNone(fault_state_view.fault_setter_role(missing), repr(missing))

    def test_public_fault_state_drops_identity_keeps_the_rest(self):
        original = copy.deepcopy(FAULT_STATE)
        public = fault_state_view.public_fault_state(FAULT_STATE)
        expected = {k: v for k, v in original.items() if k != 'setBy'}
        expected['setByRole'] = 'script'
        self.assertEqual(public, expected)
        self.assertEqual(FAULT_STATE, original, 'the input must not be mutated')

    def test_public_fault_state_without_setter_has_no_role(self):
        fs = {k: v for k, v in FAULT_STATE.items() if k != 'setBy'}
        self.assertEqual(fault_state_view.public_fault_state(fs), fs)

    def test_non_dict_passes_through(self):
        self.assertIsNone(fault_state_view.public_fault_state(None))
        self.assertEqual(fault_state_view.redact_vehicle_fault_state({'vehicleId': 'x'}), {'vehicleId': 'x'})


class _RouteHarness(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {
            'SERVICE_HISTORY_TABLE_NAME': 'test-service-history',
            'SAFETY_EVENTS_TABLE_NAME': 'test-safety-events',
            'DRIVERS_TABLE_NAME': 'test-drivers',
        })
        self._env.start()
        self.vehicles = MagicMock()
        self.campaigns = MagicMock()
        self.campaigns.query.return_value = {'Items': [], 'Count': 0}
        self.generic = MagicMock()
        self.generic.get_item.return_value = {}
        self.generic.scan.return_value = {'Items': []}
        self.generic.query.return_value = {'Items': [], 'Count': 0}

        def _table(name):
            n = (name or '').lower()
            if 'vehicles' in n and 'certificate' not in n:
                return self.vehicles
            if 'campaigns' in n:
                return self.campaigns
            return self.generic

        ddb = MagicMock()
        ddb.Table.side_effect = _table
        self._p1 = patch.object(index, 'dynamodb', ddb)
        self._p1.start()
        self._p2 = patch.object(index.boto3, 'client', return_value=MagicMock())
        self._p2.start()

    def tearDown(self):
        self._p1.stop()
        self._p2.stop()
        self._env.stop()

    def _assert_no_identity(self, raw_body: str):
        self.assertNotIn('jdoe-iam', raw_body)
        self.assertNotIn('script.cms.internal', raw_body)
        self.assertNotIn('"setBy"', raw_body)


class VehicleDetailRouteTest(_RouteHarness):
    def test_detail_returns_role_not_identity(self):
        self.vehicles.get_item.return_value = {'Item': _row(FAULT_STATE)}
        resp = index.handler({
            'httpMethod': 'GET', 'path': f'/api/v1/vehicles/{VID}', 'body': None,
            'requestContext': {'authorizer': {'claims': ADMIN}},
            'queryStringParameters': None, 'pathParameters': {'vehicleId': VID}, 'headers': {},
        }, {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        self._assert_no_identity(resp['body'])
        fs = json.loads(resp['body'])['vehicle']['faultState']
        self.assertEqual(fs['setByRole'], 'script')
        self.assertEqual(fs['eventIds'], FAULT_STATE['eventIds'])

    def test_detail_without_fault_state_has_none(self):
        self.vehicles.get_item.return_value = {'Item': _row()}
        resp = index.handler({
            'httpMethod': 'GET', 'path': f'/api/v1/vehicles/{VID}', 'body': None,
            'requestContext': {'authorizer': {'claims': ADMIN}},
            'queryStringParameters': None, 'pathParameters': {'vehicleId': VID}, 'headers': {},
        }, {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        self.assertNotIn('faultState', json.loads(resp['body'])['vehicle'])


class VehicleListRouteTest(_RouteHarness):
    def _list(self, qs):
        return index.handler({
            'httpMethod': 'GET', 'path': '/api/v1/vehicles', 'body': None,
            'requestContext': {'authorizer': {'claims': ADMIN}},
            'queryStringParameters': qs, 'pathParameters': None, 'headers': {},
        }, {})

    def test_list_returns_role_not_identity(self):
        other = _row({**FAULT_STATE, 'setBy': PERSON_EMAIL})
        other['vehicleId'] = 'VEH-FS-002'
        items = [_row(FAULT_STATE), other]

        def _scan(**kwargs):
            if kwargs.get('Select') == 'COUNT':
                return {'Count': len(items), 'ScannedCount': len(items)}
            return {'Items': copy.deepcopy(items), 'Count': len(items)}

        self.vehicles.scan.side_effect = _scan
        for qs in ({'fleetId': 'FLEET-001'}, {'search': 'VEH'}, None):
            resp = self._list(qs)
            self.assertEqual(resp['statusCode'], 200, resp.get('body'))
            self._assert_no_identity(resp['body'])
            self.assertNotIn('pat.lee', resp['body'])
            roles = {v['vehicleId']: v['faultState']['setByRole']
                     for v in json.loads(resp['body'])['vehicles']}
            self.assertEqual(roles, {VID: 'script', 'VEH-FS-002': 'operator'}, qs)


class VehicleUpdateRouteTest(_RouteHarness):
    def test_update_response_returns_role_not_identity(self):
        self.vehicles.get_item.return_value = {'Item': _row(FAULT_STATE)}
        self.vehicles.update_item.return_value = {'Attributes': _row(FAULT_STATE)}
        resp = index.handler({
            'httpMethod': 'PUT', 'path': f'/api/v1/vehicles/{VID}',
            'body': json.dumps({'entry': {'make': 'Meridian'}}),
            'requestContext': {'authorizer': {'claims': ADMIN}},
            'queryStringParameters': None, 'pathParameters': {'vehicleId': VID}, 'headers': {},
        }, {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        self._assert_no_identity(resp['body'])
        self.assertEqual(json.loads(resp['body'])['vehicle']['faultState']['setByRole'], 'script')
        # The write itself never touches faultState.
        kwargs = self.vehicles.update_item.call_args.kwargs
        self.assertNotIn('faultState', json.dumps(kwargs, default=str))


if __name__ == '__main__':
    unittest.main()
