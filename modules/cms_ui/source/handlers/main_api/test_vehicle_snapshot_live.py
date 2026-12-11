# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live smoke tests for the vehicle-snapshot reading via index.handler.

Two sections:
  1. LiveReadOnlyGuardUnitTest (A8) — always runs, no AWS needed.
     Tests the guard function directly (isolated from sys.modules patches).
  2. LiveSnapshotSmokeTest (C2)  — requires LIVE_TESTS=1 and Group 7 deployed.
     Calls index.handler for both detail and list routes against the real table.

Run live tests after 7.4/7.5:

    LIVE_TESTS=1 python3 -m pytest \
        modules/cms_ui/source/handlers/main_api/test_vehicle_snapshot_live.py -v

Spec: cms/.kiro/specs/2026-10-22-vehicle-data-consistency/
Brief: /tmp/2026-10-22-vehicle-data-consistency-g5-51/brief.md
Decisions: "2026-10-24 ~01:25Z — Both W6/W7 (deploy order, live check)"
           "2026-10-24 ~02:40Z — CMS C2 live test"
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import patch, MagicMock

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

# ---------------------------------------------------------------------------
# Guard helpers
# ---------------------------------------------------------------------------

_WRITE_OPS = frozenset({
    'PutItem', 'UpdateItem', 'DeleteItem', 'BatchWriteItem', 'TransactWriteItems',
})


def _make_readonly_guard():
    """Return a botocore before-call event handler that raises on DDB write ops.

    Registered on a client with:
        client.meta.events.register_last('before-call.dynamodb', guard)

    The botocore before-call event passes ``model=OperationModel`` as a
    keyword argument; the operation name is ``model.name``.
    """
    def _guard(model=None, **_kwargs):
        op_name = (model.name if model is not None else '') or ''
        if op_name in _WRITE_OPS:
            raise AssertionError(
                f"LIVE_TESTS read-only guard: DynamoDB {op_name!r} is forbidden "
                "in smoke tests"
            )
    return _guard


def install_readonly_guard(dynamodb_client):
    """Register the read-only guard on a boto3 DynamoDB client."""
    dynamodb_client.meta.events.register_last('before-call.dynamodb', _make_readonly_guard())


# ---------------------------------------------------------------------------
# A8: Guard unit tests — always runs, no AWS or boto3 import needed.
# Tests the guard function directly via a mock OperationModel, so they are
# fully isolated from any sys.modules['boto3'] patching by other test files.
# ---------------------------------------------------------------------------

class LiveReadOnlyGuardUnitTest(unittest.TestCase):
    """A8: guard function raises AssertionError on write ops and allows reads.

    Mutant A8: guard returns instead of raising → PutItem is permitted.
    Tests call _make_readonly_guard() directly with a mock model, bypassing
    boto3/botocore entirely so the test is immune to boto3 stub injection.
    """

    def _run_guard(self, op_name):
        """Invoke the guard with a mock model whose name is op_name."""
        guard = _make_readonly_guard()
        mock_model = MagicMock()
        mock_model.name = op_name
        guard(model=mock_model)

    def test_put_item_raises(self):
        """A8: guard raises AssertionError for PutItem."""
        with self.assertRaises(AssertionError) as cm:
            self._run_guard('PutItem')
        self.assertIn('PutItem', str(cm.exception),
                      "Error must name the forbidden operation")

    def test_delete_item_raises(self):
        """A8: guard raises AssertionError for DeleteItem."""
        with self.assertRaises(AssertionError):
            self._run_guard('DeleteItem')

    def test_update_item_raises(self):
        """A8: guard raises AssertionError for UpdateItem."""
        with self.assertRaises(AssertionError):
            self._run_guard('UpdateItem')

    def test_batch_write_raises(self):
        """A8: guard raises AssertionError for BatchWriteItem."""
        with self.assertRaises(AssertionError):
            self._run_guard('BatchWriteItem')

    def test_get_item_allowed(self):
        """A8 negative: GetItem must NOT be blocked."""
        try:
            self._run_guard('GetItem')
        except AssertionError:
            self.fail("Guard incorrectly blocked GetItem")

    def test_batch_get_allowed(self):
        """A8 negative: BatchGetItem must NOT be blocked."""
        try:
            self._run_guard('BatchGetItem')
        except AssertionError:
            self.fail("Guard incorrectly blocked BatchGetItem")

    def test_query_allowed(self):
        """A8 negative: Query must NOT be blocked."""
        try:
            self._run_guard('Query')
        except AssertionError:
            self.fail("Guard incorrectly blocked Query")


# ---------------------------------------------------------------------------
# C2: Live tests — require LIVE_TESTS=1 + Group 7 deployed
# ---------------------------------------------------------------------------

class LiveReadOnlyGuardInstallTest(unittest.TestCase):
    """F13 W5: ``install_readonly_guard`` really installs the guard on a real
    botocore client, so a write is refused before it is sent.

    Cycle 2 found the guard was never installed; the A8 tests above call the
    guard function directly and can't see that. No AWS: the client points at a
    dead endpoint with dummy keys and no retries, built with ``botocore.session``
    (immune to any ``boto3`` stub in ``sys.modules``).
    """

    def _client(self):
        import botocore.session
        from botocore.config import Config
        self.assertTrue(hasattr(botocore.session, 'Session'),
                        'botocore must be the real package here, not a stub')
        return botocore.session.Session().create_client(
            'dynamodb', region_name='us-west-2', endpoint_url='http://127.0.0.1:1',
            aws_access_key_id='x', aws_secret_access_key='x',
            config=Config(retries={'max_attempts': 0}, connect_timeout=0.5,
                          read_timeout=0.5))

    def test_installed_guard_refuses_put_item_before_sending(self):
        client = self._client()
        install_readonly_guard(client)
        with self.assertRaises(Exception) as cm:
            client.put_item(TableName='t', Item={'vehicleId': {'S': 'v'}})
        self.assertIs(type(cm.exception), AssertionError,
                      f'expected the guard to refuse PutItem; got {type(cm.exception).__name__}: '
                      f'{cm.exception}')
        self.assertIn('read-only guard', str(cm.exception))

    def test_installed_guard_lets_get_item_through(self):
        client = self._client()
        install_readonly_guard(client)
        with self.assertRaises(Exception) as cm:
            client.get_item(TableName='t', Key={'vehicleId': {'S': 'v'}})
        self.assertIsNot(type(cm.exception), AssertionError,
                         f'GetItem must pass the guard and fail only on the dead endpoint; '
                         f'got {cm.exception}')

    def test_uninstalled_client_sends_put_item(self):
        """Control: without the guard the same PutItem reaches the (dead) endpoint."""
        with self.assertRaises(Exception) as cm:
            self._client().put_item(TableName='t', Item={'vehicleId': {'S': 'v'}})
        self.assertIsNot(type(cm.exception), AssertionError, str(cm.exception))


import pytest  # noqa: E402

_LIVE = os.environ.get('LIVE_TESTS', '').lower() in ('1', 'true', 'yes')

_STAGE = os.environ.get('DEPLOYMENT_STAGE', 'staging')
_REGION = os.environ.get('AWS_DEFAULT_REGION', 'us-west-2')
_TEST_VEHICLE_ID = os.environ.get('LIVE_TEST_VEHICLE_ID', 'MRDN0000000000015')
_SNAPSHOT_TABLE = f"cms-{_STAGE}-storage-vehicle-snapshot"


@pytest.mark.skipif(not _LIVE,
                    reason="LIVE_TESTS=1 not set; run after Group 7 deploys the snapshot table")
class LiveSnapshotSmokeTest(unittest.TestCase):
    """C2: routes call index.handler with real DDB to exercise the handler path.

    Verifies: key shape, GetItem/BatchGetItem path, Decimal handling,
    snapshotStatus and values contract.  Redis is set to None (no connection).
    """

    def _make_env(self):
        return {
            'DEPLOYMENT_STAGE':               _STAGE,
            'VEHICLES_TABLE_NAME':            f'cms-{_STAGE}-storage-vehicles',
            'VEHICLE_SNAPSHOT_TABLE_NAME':    _SNAPSHOT_TABLE,
            'MAINTENANCE_ALERTS_TABLE_NAME':  f'cms-{_STAGE}-storage-maintenance-alerts',
            'TELEMETRY_TABLE_NAME':           f'cms-{_STAGE}-storage-telemetry',
            'FLEETS_TABLE_NAME':              f'cms-{_STAGE}-storage-fleets',
            'TRIPS_TABLE_NAME':               f'cms-{_STAGE}-storage-trips',
            'SAFETY_EVENTS_TABLE_NAME':       f'cms-{_STAGE}-storage-safety-events',
            'DRIVERS_TABLE_NAME':             f'cms-{_STAGE}-storage-driver-users',
            'VEHICLE_CERTIFICATES_TABLE_NAME': f'cms-{_STAGE}-storage-vehicle-certificates',
            'LIVE_PLAN_TABLE_NAME':           f'cms-{_STAGE}-storage-live-plan',
            'CAMPAIGNS_TABLE_NAME':           f'cms-{_STAGE}-storage-campaigns',
            'DASHBOARD_METRICS_CACHE_TABLE':  f'cms-{_STAGE}-storage-dashboard-metrics-cache',
            'MODEL_MANIFEST_TABLE_NAME':      f'cms-{_STAGE}-storage-model-manifest',
            'SERVICE_HISTORY_TABLE_NAME':     f'cms-{_STAGE}-storage-service-history',
            'REDIS_ENDPOINT':                 '',
        }

    def test_detail_route_calls_handler_and_returns_snapshot_ok(self):
        """C2: GET /api/v1/vehicles/{id} → snapshotStatus='ok', dated values.odometer."""
        import boto3
        import index as _index

        ddb = boto3.resource('dynamodb', region_name=_REGION)
        install_readonly_guard(ddb.meta.client)

        event = {
            'httpMethod': 'GET',
            'path': f'/api/v1/vehicles/{_TEST_VEHICLE_ID}',
            'body': None,
            'requestContext': {'authorizer': {'claims': {
                'email': 'smoke-test@example.com',
                'cognito:groups': 'platform-admin',
            }}},
            'queryStringParameters': None,
            'pathParameters': {'vehicleId': _TEST_VEHICLE_ID},
            'headers': {},
        }
        with patch.dict(os.environ, self._make_env()), \
                patch.object(_index, 'dynamodb', ddb), \
                patch.object(_index, '_get_redis', return_value=None):
            resp = _index.handler(event, {})

        self.assertEqual(resp['statusCode'], 200, resp.get('body', '')[:300])
        body = json.loads(resp['body'])
        vehicle = body.get('vehicle', {})
        status = vehicle.get('snapshotStatus')
        self.assertEqual(status, 'ok',
                         f"snapshotStatus='ok' required; got {status!r}. "
                         "Run the snapshot job (Group 7 step 7.4) first.")
        odo = (vehicle.get('values') or {}).get('odometer') or {}
        self.assertIsNotNone(odo.get('value'), "values.odometer.value must be non-null")
        self.assertIsNotNone(odo.get('asOf'), "values.odometer.asOf must be non-null")
        print(f"\n✓ detail: status={status}, odo={odo.get('value')}, asOf={odo.get('asOf')}")

    def test_list_route_calls_handler_and_returns_avg_mileage(self):
        """C2: GET /api/v1/vehicles?page=1 → summary.avgMileage > 0 (BatchGetItem hit)."""
        import boto3
        import index as _index

        ddb = boto3.resource('dynamodb', region_name=_REGION)
        install_readonly_guard(ddb.meta.client)

        event = {
            'httpMethod': 'GET',
            'path': '/api/v1/vehicles',
            'body': None,
            'requestContext': {'authorizer': {'claims': {
                'email': 'smoke-test@example.com',
                'cognito:groups': 'platform-admin',
            }}},
            'queryStringParameters': {'page': '1'},
            'pathParameters': None,
            'headers': {},
        }
        with patch.dict(os.environ, self._make_env()), \
                patch.object(_index, 'dynamodb', ddb), \
                patch.object(_index, '_get_redis', return_value=None):
            resp = _index.handler(event, {})

        self.assertEqual(resp['statusCode'], 200, resp.get('body', '')[:300])
        body = json.loads(resp['body'])
        summary = body.get('summary', {})
        avg = summary.get('avgMileage')
        self.assertIsNotNone(avg, "summary.avgMileage non-null required (run snapshot job first)")
        self.assertGreater(float(avg), 0, f"avgMileage must be > 0; got {avg!r}")
        print(f"\n✓ list: avgMileage={avg}, count={summary.get('avgMileageCount')}")


if __name__ == '__main__':
    unittest.main()
