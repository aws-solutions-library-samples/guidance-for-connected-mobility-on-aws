"""GET /api/v1/trips?driverId= scope, and PATCH /api/v1/maintenance-alerts/{id} status values.

issues/2026-10-05-trips-driver-filter-and-alert-status

1. ``GET /api/v1/trips?driverId=`` checked the driver's fleet only when the driver
   row existed (``if 'Item' in dr``), so a scoped caller naming a driver with no
   row, or a driver row with no ``fleetId``, read that driver id's trips across
   every fleet. Now both are refused with 403, as ``/api/v1/safety-events?driverId=``
   has done since 2026-10-01.
2. ``PATCH /api/v1/maintenance-alerts/{alertId}`` wrote any ``status`` value. Now
   only the statuses the UI reads: OPEN, SCHEDULED, IN_PROGRESS, COMPLETED.

The tables and claims are ``test_fleet_scope_second_pass``'s (imported as a module,
so its tests are not collected twice), plus a trips table.
"""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import MagicMock, patch

import test_fleet_scope_second_pass as fs2

index = fs2.index

ENV = dict(fs2.ENV, TRIPS_TABLE_NAME='fs2-trips')

TRIPS = [
    {'tripId': 'T-A', 'driverId': 'DRV-A', 'vehicleId': 'VEH-A-1', 'startTime': 1},
    {'tripId': 'T-B', 'driverId': 'DRV-B', 'vehicleId': 'VEH-B-1', 'startTime': 2},
    # A driver id that has trips but no driver row (deleted, or never created).
    {'tripId': 'T-GONE', 'driverId': 'DRV-DOES-NOT-EXIST', 'vehicleId': 'VEH-B-1', 'startTime': 3},
    {'tripId': 'T-NOFLEET', 'driverId': 'DRV-NOFLEET', 'vehicleId': 'VEH-B-1', 'startTime': 4},
]


class _Tables(fs2._Tables):
    def __init__(self):
        super().__init__()
        self.trips = MagicMock(name='trips')

        def _by_driver(**kw):
            want = kw['ExpressionAttributeValues'][':driverId']
            return {'Items': [dict(t) for t in TRIPS if t['driverId'] == want]}
        # The route queries driverId-index since cms-adp-convergence-stage2 2.2
        # (2026-10-07); the scan fake stays so a regression to the old scan still
        # returns the same rows and the refusal tests below check both reads.
        self.trips.scan.side_effect = _by_driver
        self.trips.query.side_effect = _by_driver
        self._by_name[ENV['TRIPS_TABLE_NAME']] = self.trips


def _call(method, path, claims, body=None, qs=None):
    tables = _Tables()
    event = {
        'httpMethod': method, 'path': path,
        'body': json.dumps(body) if body is not None else None,
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': qs or {}, 'pathParameters': None, 'headers': {},
    }
    with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', tables.dynamo()), \
            patch.object(index, '_get_redis', return_value=None):
        resp = index.handler(event, {})
    return resp['statusCode'], json.loads(resp['body']), tables


class TestTripsByDriverScope(unittest.TestCase):
    def _get(self, driver_id, claims):
        return _call('GET', '/api/v1/trips', claims, qs={'driverId': driver_id})

    def test_operator_refused_without_reading_trips(self):
        # Another fleet's driver, a driver with no row, a driver row with no fleetId.
        for driver_id in ('DRV-B', 'DRV-DOES-NOT-EXIST', 'DRV-NOFLEET'):
            with self.subTest(driver_id=driver_id):
                status, body, t = self._get(driver_id, fs2.OPERATOR_A)
                self.assertEqual(status, 403, body)
                t.trips.scan.assert_not_called()
                t.trips.query.assert_not_called()

    def test_caller_with_no_fleets_is_refused(self):
        status, _, t = self._get('DRV-A', fs2.NO_FLEETS)
        self.assertEqual(status, 403)
        t.trips.scan.assert_not_called()
        t.trips.query.assert_not_called()

    def test_operator_reads_own_drivers_trips(self):
        status, body, _ = self._get('DRV-A', fs2.OPERATOR_A)
        self.assertEqual(status, 200, body)
        self.assertEqual([t['tripId'] for t in body['trips']], ['T-A'])

    def test_admin_and_viewer_unchanged_for_a_driver_without_a_row(self):
        for claims in (fs2.ADMIN, fs2.VIEWER):
            with self.subTest(claims=claims.get('cognito:groups')):
                status, body, _ = self._get('DRV-DOES-NOT-EXIST', claims)
                self.assertEqual(status, 200, body)
                self.assertEqual([t['tripId'] for t in body['trips']], ['T-GONE'])


class TestMaintenanceAlertPatchStatus(unittest.TestCase):
    def _patch(self, status_value, claims=fs2.ADMIN, alert_id='M-A'):
        return _call('PATCH', f'/api/v1/maintenance-alerts/{alert_id}', claims, {'status': status_value})

    def test_ui_statuses_are_accepted(self):
        for value in ('OPEN', 'SCHEDULED', 'IN_PROGRESS', 'COMPLETED'):
            with self.subTest(value=value):
                status, body, t = self._patch(value)
                self.assertEqual(status, 200, body)
                self.assertEqual(
                    t.maint.update_item.call_args.kwargs['ExpressionAttributeValues'][':s'], value)

    def test_other_values_are_refused_before_the_write(self):
        for value in ('RESOLVED', 'scheduled', 'Scheduled', 'DELETED', ' OPEN', 'OPEN ',
                      'X' * 5000, 7, True, ['SCHEDULED'], {'S': 'OPEN'}):
            with self.subTest(value=value):
                status, body, t = self._patch(value)
                self.assertEqual(status, 400, body)
                self.assertIn('status must be one of', body['error'])
                t.maint.update_item.assert_not_called()

    def test_missing_status_still_400(self):
        status, body, t = _call('PATCH', '/api/v1/maintenance-alerts/M-A', fs2.ADMIN, {})
        self.assertEqual(status, 400)
        self.assertEqual(body['error'], 'status is required')
        t.maint.update_item.assert_not_called()

    def test_scope_is_checked_before_the_status(self):
        # Another fleet's alert with a bad status: 403, so a scoped caller cannot
        # tell from the answer whether the alert exists.
        status, _, t = self._patch('BOGUS', fs2.OPERATOR_A, alert_id='M-B')
        self.assertEqual(status, 403)
        t.maint.update_item.assert_not_called()

    def test_operator_sets_a_ui_status_on_own_alert(self):
        status, _, t = self._patch('SCHEDULED', fs2.OPERATOR_A)
        self.assertEqual(status, 200)
        t.maint.update_item.assert_called_once()

    def test_unknown_alert_is_404_not_created(self):
        # Review S7: the update is conditional on the alert existing; before, an
        # admin PATCHing an unknown id upserted a row with only status/updatedAt.
        from botocore.exceptions import ClientError
        tables = _Tables()
        tables.maint.update_item.side_effect = ClientError(
            {'Error': {'Code': 'ConditionalCheckFailedException', 'Message': 'x'}}, 'UpdateItem')
        event = {
            'httpMethod': 'PATCH', 'path': '/api/v1/maintenance-alerts/M-NOPE',
            'body': json.dumps({'status': 'SCHEDULED'}),
            'requestContext': {'authorizer': {'claims': fs2.ADMIN}},
            'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
        }
        with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', tables.dynamo()), \
                patch.object(index, '_get_redis', return_value=None):
            resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 404, resp['body'])
        kwargs = tables.maint.update_item.call_args.kwargs
        self.assertEqual(kwargs['ConditionExpression'], 'attribute_exists(alertId)')

    def test_existing_alert_update_carries_the_condition(self):
        status, _, t = self._patch('OPEN')
        self.assertEqual(status, 200)
        self.assertEqual(t.maint.update_item.call_args.kwargs['ConditionExpression'],
                         'attribute_exists(alertId)')


if __name__ == '__main__':
    unittest.main()
