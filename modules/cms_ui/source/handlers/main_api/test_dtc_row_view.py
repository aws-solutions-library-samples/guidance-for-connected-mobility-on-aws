#!/usr/bin/env python3
"""GET /api/v1/vehicles/{id}/dtcs carries the clearer as a role, never an identity.

Issue 2026-11-12-console-api-identity-fields: the route returned each dtc-history row as
stored, so ``clearedBy`` and ``clearedAttestation.user_email`` (a console user's email or a
script principal) reached every fleet user who opened the car. ``dtc_row_view`` drops both
and adds ``clearedByRole``; the stored row is untouched.

Run from the repo root::

    python3 -m pytest modules/cms_ui/source/handlers/main_api/test_dtc_row_view.py -v
"""
from __future__ import annotations

import copy
import json
import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
os.environ.setdefault('VEHICLES_TABLE_NAME', 'test-vehicles')
os.environ.setdefault('FLEETS_TABLE_NAME', 'test-fleets')
os.environ.setdefault('DASHBOARD_METRICS_CACHE_TABLE', 'test-cache')
os.environ.setdefault('TRIPS_TABLE_NAME', 'test-trips')
os.environ.setdefault('SAFETY_EVENTS_TABLE_NAME', 'test-safety-events')
os.environ.setdefault('MAINTENANCE_ALERTS_TABLE_NAME', 'test-maintenance')
os.environ.setdefault('DRIVERS_TABLE_NAME', 'test-drivers')
os.environ.setdefault('DEPLOYMENT_STAGE', 'test')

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

import dtc_row_view  # noqa: E402
import index  # noqa: E402

SCRIPT_PRINCIPAL = 'jdoe-iam+clear_stale_dtc_rows@script.cms.internal'
PERSON_EMAIL = 'pat.lee@example.com'
VID = 'VEH-DTC-ID-001'

ATTESTATION = {'text': 'Repaired the catalytic converter', 'user_email': PERSON_EMAIL,
               'timestamp_ms': Decimal('1762960000000')}


def _row(**extra):
    row = {
        'vehicleId': VID, 'timestamp': Decimal('1762950000000'), 'code': 'P0420',
        'dtcId': 'dtc-1', 'status': 'CLEARED', 'clearedDate': '2026-11-12T15:00:00+00:00',
        'description': 'Catalyst efficiency below threshold', 'source': 'fwe-uds-dtc',
    }
    row.update(extra)
    return row


class PublicDtcRowTest(unittest.TestCase):
    def test_person_email_becomes_operator_and_attestation_loses_email(self):
        row = _row(clearedBy=PERSON_EMAIL, clearedAttestation=dict(ATTESTATION))
        original = copy.deepcopy(row)
        public = dtc_row_view.public_dtc_row(row)
        self.assertNotIn('clearedBy', public)
        self.assertEqual(public['clearedByRole'], 'operator')
        self.assertEqual(public['clearedAttestation'],
                         {'text': ATTESTATION['text'], 'timestamp_ms': ATTESTATION['timestamp_ms']})
        expected_rest = {k: v for k, v in original.items() if k not in ('clearedBy', 'clearedAttestation')}
        self.assertEqual({k: v for k, v in public.items()
                          if k not in ('clearedByRole', 'clearedAttestation')}, expected_rest)
        self.assertEqual(row, original, 'the stored row must not be mutated')

    def test_script_principals_and_bare_names_are_script(self):
        for who in (SCRIPT_PRINCIPAL, 'clear_stale_dtc_rows.py', 'architect (sim healthy-trip cleanup)'):
            public = dtc_row_view.public_dtc_row(_row(clearedBy=who))
            self.assertEqual(public['clearedByRole'], 'script', who)
            self.assertNotIn('clearedBy', public)

    def test_operator_fallback_is_operator(self):
        self.assertEqual(dtc_row_view.public_dtc_row(_row(clearedBy='operator'))['clearedByRole'], 'operator')

    def test_active_row_without_clearer_has_no_role(self):
        row = _row(status='ACTIVE')
        self.assertEqual(dtc_row_view.public_dtc_row(row), row)

    def test_non_dict_attestation_and_non_dict_row_pass_through(self):
        public = dtc_row_view.public_dtc_row(_row(clearedAttestation='legacy text'))
        self.assertEqual(public['clearedAttestation'], 'legacy text')
        self.assertIsNone(dtc_row_view.public_dtc_row(None))


class DtcRouteTest(unittest.TestCase):
    def setUp(self):
        self.dtc_table = MagicMock()
        self.generic = MagicMock()
        self.generic.get_item.return_value = {}
        self.generic.query.return_value = {'Items': []}
        self.generic.scan.return_value = {'Items': []}

        def _table(name):
            return self.dtc_table if 'dtc-history' in (name or '') else self.generic

        ddb = MagicMock()
        ddb.Table.side_effect = _table
        self._env = patch.dict(os.environ, {
            'DTC_HISTORY_TABLE_NAME': 'cms-test-storage-dtc-history',
            'SERVICE_HISTORY_TABLE_NAME': 'test-service-history',
        })
        self._env.start()
        self._p1 = patch.object(index, 'dynamodb', ddb)
        self._p1.start()

    def tearDown(self):
        self._p1.stop()
        self._env.stop()

    def _get(self):
        return index.handler({
            'httpMethod': 'GET', 'path': f'/api/v1/vehicles/{VID}/dtcs', 'body': None,
            'requestContext': {'authorizer': {'claims': {'cognito:groups': 'platform-admin',
                                                         'email': 'admin@example.com'}}},
            'queryStringParameters': None, 'pathParameters': {'vehicleId': VID}, 'headers': {},
        }, {})

    def test_route_returns_roles_and_no_identity(self):
        stored = [
            _row(clearedBy=PERSON_EMAIL, clearedAttestation=dict(ATTESTATION)),
            _row(dtcId='dtc-2', timestamp=Decimal('1762940000000'), clearedBy=SCRIPT_PRINCIPAL),
            _row(dtcId='dtc-3', timestamp=Decimal('1762930000000'), status='ACTIVE',
                 clearedDate=''),
        ]
        snapshot = copy.deepcopy(stored)
        self.dtc_table.query.return_value = {'Items': stored}
        resp = self._get()
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        raw = resp['body']
        for leak in (PERSON_EMAIL, 'jdoe-iam', 'script.cms.internal', '"clearedBy"', '"user_email"'):
            self.assertNotIn(leak, raw, leak)
        dtcs = {d['dtcId']: d for d in json.loads(raw)['dtcs']}
        self.assertEqual(dtcs['dtc-1']['clearedByRole'], 'operator')
        self.assertEqual(dtcs['dtc-1']['clearedAttestation']['text'], ATTESTATION['text'])
        self.assertEqual(dtcs['dtc-2']['clearedByRole'], 'script')
        self.assertNotIn('clearedByRole', dtcs['dtc-3'])
        # The rest of each row still reaches the screen (timestampIso is the route's own addition).
        self.assertEqual(dtcs['dtc-1']['code'], 'P0420')
        self.assertIn('timestampIso', dtcs['dtc-1'])
        # The route's own _normalize adds fields in place; the identity stays on what it read.
        self.assertEqual(stored[0]['clearedBy'], snapshot[0]['clearedBy'])
        self.assertEqual(stored[0]['clearedAttestation']['user_email'], PERSON_EMAIL)


if __name__ == '__main__':
    unittest.main()
