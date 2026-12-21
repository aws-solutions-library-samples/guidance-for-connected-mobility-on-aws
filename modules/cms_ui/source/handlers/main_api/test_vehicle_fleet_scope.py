"""Fleet scope on vehicle edit/delete and the per-vehicle alert routes.

issues/2026-10-01-vehicle-write-and-alert-routes-no-fleet-check

Routes:
  PUT    /api/v1/vehicles/{id}                      (edit; fleetId in body moves the vehicle)
  DELETE /api/v1/vehicles/{id}                      (cascades to trips, safety events, alerts)
  GET    /api/v1/vehicles/{id}/safety-alerts
  GET    /api/v1/vehicles/{id}/maintenance-alerts

Each had no fleet check: PUT and DELETE checked only `is_read_only`, and the two
GETs checked nothing. The guard is the /dtcs one (issues/2026-08-10-dtc-endpoint-idor)
in the form /recalls uses: a scoped caller is denied with 403 when the vehicle is
missing, has no fleetId, or is outside custom:fleetIds. PUT also requires a scoped
caller to hold the TARGET fleet when the body changes fleetId.

Every denial test asserts that no data call ran, not just the status code, so a
guard moved below the write or the read fails here.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)
cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', cache_stub)
sys.modules.setdefault('event_catalog_helper', MagicMock())

import index  # noqa: E402

INDEX_FILE = os.path.join(SCRIPT_DIR, 'index.py')

# Distinct names so each table mock is reachable only through its own env var.
# Set per test with patch.dict: other test modules setdefault different values
# into the same process, so module-level setdefault here would not be enough.
ENV = {
    'VEHICLES_TABLE_NAME': 'fs-vehicles',
    'TRIPS_TABLE_NAME': 'fs-trips',
    'SAFETY_EVENTS_TABLE_NAME': 'fs-safety-events',
    'MAINTENANCE_ALERTS_TABLE_NAME': 'fs-maintenance-alerts',
    'FLEET_ENROLLMENT_TABLE_NAME': 'fs-enrollment',
    'VEHICLE_CERTIFICATES_TABLE_NAME': 'fs-certificates',
    'FLEETS_TABLE_NAME': 'fs-fleets',
    'DRIVERS_TABLE_NAME': 'fs-drivers',
    'SERVICE_HISTORY_TABLE_NAME': 'fs-service-history',
    'DASHBOARD_METRICS_CACHE_TABLE': 'fs-cache',
    'USER_POOL_ID': 'us-east-1_EXAMPLE',
}

IN_FLEET = {'vehicleId': 'VEH-A-1', 'vin': 'VINA0000000000001', 'fleetId': 'FLEET-A'}
OTHER_FLEET = {'vehicleId': 'VEH-B-1', 'vin': 'VINB0000000000001', 'fleetId': 'FLEET-B'}
# Exists, so only the fleetless branch can deny it. Every staging vehicle has a
# fleetId, so without this fixture the branch would never be exercised.
FLEETLESS = {'vehicleId': 'VEH-NOFLEET', 'vin': 'VINN0000000000001'}
VEHICLES = {v['vehicleId']: v for v in (IN_FLEET, OTHER_FLEET, FLEETLESS)}
MISSING = 'VEH-DOES-NOT-EXIST'


def _claims(groups, fleet_ids=None):
    c = {'email': 'user@example.com', 'custom:tenantId': 'test-tenant'}
    if groups:
        c['cognito:groups'] = groups
    if fleet_ids is not None:
        c['custom:fleetIds'] = fleet_ids
    return c


ADMIN = _claims('platform-admin')
VIEWER = _claims('fleet-viewer')
OPERATOR_A = _claims('fleet-operator', 'FLEET-A')
OPERATOR_AC = _claims('fleet-operator', 'FLEET-A,FLEET-C')
# Not read-only and not unscoped: before the fix these passed PUT/DELETE on any
# fleet's vehicle. Pins that the check is on fleet, not on group.
DISPATCHER_A = _claims('dispatcher', 'FLEET-A')
GROUPLESS = _claims(None)


class _Tables:
    """One MagicMock per table, routed by the env var's name at call time."""

    def __init__(self):
        self.vehicles = MagicMock(name='vehicles')
        self.vehicles.get_item.side_effect = lambda Key: (
            {'Item': dict(VEHICLES[Key['vehicleId']])} if Key['vehicleId'] in VEHICLES else {}
        )
        self.vehicles.update_item.side_effect = lambda **kw: {'Attributes': {'vehicleId': kw['Key']['vehicleId']}}
        self.trips = MagicMock(name='trips')
        self.trips.query.return_value = {'Items': [{'tripId': 'T-1'}]}
        self.safety = MagicMock(name='safety')
        self.safety.query.return_value = {'Items': [{'eventId': 'E-1'}]}
        self.safety.scan.return_value = {'Items': [], 'Count': 0}
        self.maint = MagicMock(name='maint')
        self.maint.query.return_value = {'Items': [{'alertId': 'A-1'}]}
        self.maint.scan.return_value = {'Items': [], 'Count': 0}
        self.enrollment = MagicMock(name='enrollment')
        self.certificates = MagicMock(name='certificates')
        self.certificates.get_item.return_value = {}
        # DELETE's credential teardown (issues/2026-10-05-vehicle-delete-leaves-
        # iot-keys) runs against these. Nothing was minted for these
        # fixtures: no thing, no secret. Covered in test_vehicle_delete_iot_teardown.py.
        self.iot = MagicMock(name='iot')
        self.iot.describe_thing.side_effect = ClientError(
            {'Error': {'Code': 'ResourceNotFoundException', 'Message': 'x'}}, 'DescribeThing')
        self.sm = MagicMock(name='secretsmanager')
        self.sm.delete_secret.side_effect = ClientError(
            {'Error': {'Code': 'ResourceNotFoundException', 'Message': 'x'}}, 'DeleteSecret')
        self.credential_client_calls = 0
        self.other = MagicMock(name='other')
        self._by_name = {
            ENV['VEHICLES_TABLE_NAME']: self.vehicles,
            ENV['TRIPS_TABLE_NAME']: self.trips,
            ENV['SAFETY_EVENTS_TABLE_NAME']: self.safety,
            ENV['MAINTENANCE_ALERTS_TABLE_NAME']: self.maint,
            ENV['FLEET_ENROLLMENT_TABLE_NAME']: self.enrollment,
            ENV['VEHICLE_CERTIFICATES_TABLE_NAME']: self.certificates,
        }

    def dynamo(self):
        d = MagicMock()
        d.Table.side_effect = lambda name: self._by_name.get(name, self.other)
        return d

    def credential_clients(self):
        self.credential_client_calls += 1
        return self.iot, self.sm

    def assert_no_writes(self, tc):
        tc.vehicles_untouched_by_writes(self)
        for t in (self.trips, self.safety, self.maint, self.enrollment, self.certificates):
            t.delete_item.assert_not_called()
            t.put_item.assert_not_called()
            t.update_item.assert_not_called()


def _call(method, path, claims, body=None, tables=None):
    tables = tables or _Tables()
    event = {
        'httpMethod': method, 'path': path,
        'body': json.dumps(body) if body is not None else None,
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
    }
    with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', tables.dynamo()), \
            patch.object(index, '_credential_clients', tables.credential_clients):
        resp = index.handler(event, {})
    return resp['statusCode'], json.loads(resp['body']), tables


class _Base(unittest.TestCase):
    def vehicles_untouched_by_writes(self, tables):
        tables.vehicles.update_item.assert_not_called()
        tables.vehicles.delete_item.assert_not_called()
        tables.vehicles.put_item.assert_not_called()


class TestOneHandlerPerRoute(unittest.TestCase):
    def test_each_route_predicate_appears_once(self):
        # A second, unguarded copy of a route below the first cannot run, but a
        # reorder or merge that removed the first copy would make it live with
        # no test failing (this happened to /safety-events).
        src = open(INDEX_FILE, encoding='utf-8').read()
        for pattern in (
            "path.startswith('/api/v1/vehicles/') and method == 'PUT'",
            "path.startswith('/api/v1/vehicles/') and method == 'DELETE'",
            "path.endswith('/safety-alerts') and method == 'GET'",
            "path.endswith('/maintenance-alerts') and method == 'GET'",
        ):
            self.assertEqual(src.count(pattern), 1, pattern)


class TestPutVehicleFleetScope(_Base):
    def _put(self, vehicle_id, entry, claims):
        return _call('PUT', f'/api/v1/vehicles/{vehicle_id}', claims, {'entry': entry})

    def test_operator_cannot_edit_other_fleets_vehicle(self):
        status, _, t = self._put('VEH-B-1', {'color': 'red'}, OPERATOR_A)
        self.assertEqual(status, 403)
        t.assert_no_writes(self)

    def test_operator_cannot_pull_other_fleets_vehicle_into_own_fleet(self):
        # The takeover: move FLEET-B's vehicle into FLEET-A. Must be denied on
        # the CURRENT fleet even though the caller holds the target fleet.
        status, _, t = self._put('VEH-B-1', {'fleetId': 'FLEET-A'}, OPERATOR_A)
        self.assertEqual(status, 403)
        t.assert_no_writes(self)

    def test_dispatcher_with_fleet_ids_is_scoped_too(self):
        status, _, t = self._put('VEH-B-1', {'color': 'red'}, DISPATCHER_A)
        self.assertEqual(status, 403)
        t.assert_no_writes(self)

    def test_groupless_caller_is_denied(self):
        status, _, t = self._put('VEH-A-1', {'color': 'red'}, GROUPLESS)
        self.assertEqual(status, 403)
        t.assert_no_writes(self)

    def test_operator_gets_403_not_404_for_missing_vehicle(self):
        status, _, t = self._put(MISSING, {'color': 'red'}, OPERATOR_A)
        self.assertEqual(status, 403)
        t.assert_no_writes(self)

    def test_operator_cannot_edit_fleetless_vehicle(self):
        status, _, t = self._put('VEH-NOFLEET', {'color': 'red'}, OPERATOR_A)
        self.assertEqual(status, 403)
        t.assert_no_writes(self)

    def test_operator_cannot_move_own_vehicle_into_fleet_they_do_not_hold(self):
        status, body, t = self._put('VEH-A-1', {'fleetId': 'FLEET-B'}, OPERATOR_A)
        self.assertEqual(status, 403)
        self.assertIn('target fleet', body['error'])
        t.assert_no_writes(self)

    def test_operator_cannot_make_vehicle_fleetless(self):
        for target in ('', None, ['FLEET-A'], 7):
            with self.subTest(target=target):
                status, _, t = self._put('VEH-A-1', {'fleetId': target}, OPERATOR_A)
                self.assertEqual(status, 403)
                t.assert_no_writes(self)

    def test_operator_edits_own_fleets_vehicle(self):
        status, _, t = self._put('VEH-A-1', {'color': 'red'}, OPERATOR_A)
        self.assertEqual(status, 200)
        t.vehicles.update_item.assert_called_once()
        t.enrollment.put_item.assert_not_called()

    def test_operator_may_resend_the_current_fleet(self):
        status, _, t = self._put('VEH-A-1', {'fleetId': 'FLEET-A', 'color': 'red'}, OPERATOR_A)
        self.assertEqual(status, 200)
        t.vehicles.update_item.assert_called_once()

    def test_operator_moves_vehicle_between_fleets_they_hold(self):
        status, _, t = self._put('VEH-A-1', {'fleetId': 'FLEET-C'}, OPERATOR_AC)
        self.assertEqual(status, 200)
        t.enrollment.delete_item.assert_called_once_with(
            Key={'PK': 'FLEET#FLEET-A', 'SK': 'VEHICLE#VEH-A-1'})
        self.assertEqual(t.enrollment.put_item.call_args.kwargs['Item']['PK'], 'FLEET#FLEET-C')

    def test_admin_edits_and_moves_any_vehicle(self):
        status, _, t = self._put('VEH-B-1', {'fleetId': 'FLEET-Z'}, ADMIN)
        self.assertEqual(status, 200)
        t.vehicles.update_item.assert_called_once()

    def test_admin_still_gets_404_for_missing_vehicle(self):
        status, _, t = self._put(MISSING, {'color': 'red'}, ADMIN)
        self.assertEqual(status, 404)
        t.vehicles.update_item.assert_not_called()

    def test_viewer_still_read_only(self):
        status, body, t = self._put('VEH-A-1', {'color': 'red'}, VIEWER)
        self.assertEqual(status, 403)
        self.assertEqual(body['error'], 'Read-only access')
        t.assert_no_writes(self)


class TestDeleteVehicleFleetScope(_Base):
    def _delete(self, vehicle_id, claims):
        return _call('DELETE', f'/api/v1/vehicles/{vehicle_id}', claims)

    def _assert_no_cascade(self, t):
        t.assert_no_writes(self)
        self.assertEqual(t.credential_client_calls, 0)
        t.trips.query.assert_not_called()
        t.safety.query.assert_not_called()
        t.maint.query.assert_not_called()

    def test_operator_cannot_delete_other_fleets_vehicle(self):
        status, _, t = self._delete('VEH-B-1', OPERATOR_A)
        self.assertEqual(status, 403)
        self._assert_no_cascade(t)

    def test_dispatcher_with_fleet_ids_is_scoped_too(self):
        status, _, t = self._delete('VEH-B-1', DISPATCHER_A)
        self.assertEqual(status, 403)
        self._assert_no_cascade(t)

    def test_operator_gets_403_not_404_for_missing_vehicle(self):
        status, _, t = self._delete(MISSING, OPERATOR_A)
        self.assertEqual(status, 403)
        self._assert_no_cascade(t)

    def test_operator_cannot_delete_fleetless_vehicle(self):
        status, _, t = self._delete('VEH-NOFLEET', OPERATOR_A)
        self.assertEqual(status, 403)
        self._assert_no_cascade(t)

    def test_operator_deletes_own_fleets_vehicle(self):
        status, _, t = self._delete('VEH-A-1', OPERATOR_A)
        self.assertEqual(status, 200)
        t.vehicles.delete_item.assert_called_once_with(Key={'vehicleId': 'VEH-A-1'})
        t.trips.delete_item.assert_called()

    def test_admin_deletes_any_vehicle(self):
        status, _, t = self._delete('VEH-B-1', ADMIN)
        self.assertEqual(status, 200)
        t.vehicles.delete_item.assert_called_once_with(Key={'vehicleId': 'VEH-B-1'})

    def test_admin_still_gets_404_for_missing_vehicle(self):
        status, _, t = self._delete(MISSING, ADMIN)
        self.assertEqual(status, 404)
        t.vehicles.delete_item.assert_not_called()

    def test_viewer_still_read_only(self):
        status, body, t = self._delete('VEH-A-1', VIEWER)
        self.assertEqual(status, 403)
        self.assertEqual(body['error'], 'Read-only access')
        self._assert_no_cascade(t)


class _AlertRouteFleetScope(_Base):
    """Shared cases for the two per-vehicle alert reads."""

    suffix = ''

    def _get(self, vehicle_id, claims):
        return _call('GET', f'/api/v1/vehicles/{vehicle_id}/{self.suffix}', claims)

    def _alert_table(self, t):
        raise NotImplementedError

    def _assert_not_read(self, t):
        table = self._alert_table(t)
        table.query.assert_not_called()
        table.scan.assert_not_called()

    def _assert_read(self, t):
        table = self._alert_table(t)
        self.assertTrue(table.query.called or table.scan.called)

    def test_operator_on_other_fleet_is_denied_before_the_read(self):
        status, _, t = self._get('VEH-B-1', OPERATOR_A)
        self.assertEqual(status, 403)
        self._assert_not_read(t)

    def test_operator_on_missing_vehicle_is_denied(self):
        status, _, t = self._get(MISSING, OPERATOR_A)
        self.assertEqual(status, 403)
        self._assert_not_read(t)

    def test_operator_on_fleetless_vehicle_is_denied(self):
        status, _, t = self._get('VEH-NOFLEET', OPERATOR_A)
        self.assertEqual(status, 403)
        self._assert_not_read(t)

    def test_groupless_caller_is_denied(self):
        status, _, t = self._get('VEH-A-1', GROUPLESS)
        self.assertEqual(status, 403)
        self._assert_not_read(t)

    def test_operator_in_fleet_reaches_the_read(self):
        status, _, t = self._get('VEH-A-1', OPERATOR_A)
        self.assertEqual(status, 200)
        self._assert_read(t)

    def test_admin_is_unscoped(self):
        status, _, t = self._get('VEH-B-1', ADMIN)
        self.assertEqual(status, 200)
        self._assert_read(t)

    def test_viewer_is_unscoped_for_reads(self):
        status, _, t = self._get('VEH-B-1', VIEWER)
        self.assertEqual(status, 200)
        self._assert_read(t)


class TestSafetyAlertsFleetScope(_AlertRouteFleetScope):
    suffix = 'safety-alerts'

    def _alert_table(self, t):
        return t.safety


class TestMaintenanceAlertsFleetScope(_AlertRouteFleetScope):
    suffix = 'maintenance-alerts'

    def _alert_table(self, t):
        return t.maint


del _AlertRouteFleetScope  # base class holds no runnable tests of its own


if __name__ == '__main__':
    unittest.main()
