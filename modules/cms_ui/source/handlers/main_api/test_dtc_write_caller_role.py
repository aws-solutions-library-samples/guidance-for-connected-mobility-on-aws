"""The server half of Group 8's write gate, on the two main_api DTC write routes.

Security review of Group 8 (spec 2026-09-29-dtc-clear-and-injection-truth-model),
Warning 1. Group 8 gated the Diagnostics tab's write controls on
``vehicleWriteGate.canMutateEnrollment`` — platform-admin, or a fleet-operator of this
vehicle's fleet. The server did not match it on two routes:

  * ``PATCH  /api/v1/vehicles/{vehicleId}/dtcs/{dtcId}``
  * ``POST   /api/v1/vehicles/{vehicleId}/dtcs/{dtcId}/schedule-service``

Both ran ``_deny_viewer()`` plus a fleet-scope check. ``_deny_viewer()`` rejects only
``fleet-viewer`` and ``fleet-guest``; it admits ``dispatcher``, ``product-engineer`` and
``connect-agent``. So a token in one of those groups carrying ``custom:fleetIds`` for the
vehicle's fleet passed BOTH server predicates while the client gate denied it.

The only thing preventing that in staging was that every seeded account in those groups
also carries ``fleet-viewer`` — an operational coincidence, not a control, and one with
nothing pinning it. A hidden button is not the boundary; these tests are.

Run from ``modules/cms_ui/source/handlers/main_api/``::

    ../../../../../.venv/bin/python -m pytest test_dtc_write_caller_role.py -v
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
os.environ.setdefault('SAFETY_EVENTS_TABLE_NAME', 'test-safety-events')
os.environ.setdefault('VEHICLES_TABLE_NAME', 'test-vehicles')
os.environ.setdefault('FLEETS_TABLE_NAME', 'test-fleets')
os.environ.setdefault('DASHBOARD_METRICS_CACHE_TABLE', 'test-cache')
os.environ.setdefault('DRIVERS_TABLE_NAME', 'test-drivers')
os.environ.setdefault('SERVICE_HISTORY_TABLE_NAME', 'test-service-history')
os.environ.setdefault('FLEET_ENROLLMENT_TABLE_NAME', 'test-enrollment')
os.environ.setdefault('USER_POOL_ID', 'us-east-1_EXAMPLE')

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)

cache_stub = MagicMock()
sys.modules.setdefault('redis', cache_stub)
sys.modules.setdefault('redis.client', cache_stub)

event_catalog_stub = MagicMock()
event_catalog_stub.enrich_event_with_catalog = MagicMock()
event_catalog_stub.normalize_event_response = MagicMock()
sys.modules.setdefault('event_catalog_helper', event_catalog_stub)

import index  # noqa: E402

_VEHICLE = 'VEH-ROLE-001'
_DTC = 'DTC-P0420'
_FLEET = 'FLEET-ROLE'


def _claims(groups: str, fleet_ids: str = _FLEET) -> dict:
    """Claims for a caller in `groups`, scoped to this vehicle's fleet.

    `custom:fleetIds` deliberately MATCHES the vehicle's fleet in every case, so the
    fleet-scope guard always passes and the ROLE check is the only thing under test.
    A test that also failed scope would pass for the wrong reason.
    """
    return {
        'email': 'caller@example.com',
        'cognito:groups': groups,
        'custom:fleetIds': fleet_ids,
        'custom:tenantId': 'test-tenant',
    }


def _mocks():
    vehicles_table = MagicMock()
    vehicles_table.get_item.return_value = {
        'Item': {'vehicleId': _VEHICLE, 'fleetId': _FLEET},
    }
    dtc_table = MagicMock()
    dtc_table.query.return_value = {
        'Items': [{
            'vehicleId': _VEHICLE,
            'timestamp': 1_700_000_000,
            'dtcId': _DTC,
            'status': 'ACTIVE',
        }],
    }
    dtc_table.update_item.return_value = {}
    service_table = MagicMock()
    service_table.put_item.return_value = {}

    def _factory(name: str):
        if name == os.environ['VEHICLES_TABLE_NAME']:
            return vehicles_table
        if name == os.environ['SERVICE_HISTORY_TABLE_NAME']:
            return service_table
        return dtc_table

    dynamo = MagicMock()
    dynamo.Table.side_effect = _factory
    return dtc_table, service_table, dynamo


def _patch_event(groups: str) -> dict:
    return {
        'httpMethod': 'PATCH',
        'path': f'/api/v1/vehicles/{_VEHICLE}/dtcs/{_DTC}',
        'body': json.dumps({}),
        'requestContext': {'authorizer': {'claims': _claims(groups)}},
        'queryStringParameters': {},
        'pathParameters': None,
        'headers': {},
    }


def _schedule_event(groups: str) -> dict:
    return {
        'httpMethod': 'POST',
        'path': f'/api/v1/vehicles/{_VEHICLE}/dtcs/{_DTC}/schedule-service',
        'body': json.dumps({'notes': 'x'}),
        'requestContext': {'authorizer': {'claims': _claims(groups)}},
        'queryStringParameters': {},
        'pathParameters': None,
        'headers': {},
    }


# The personas the client gate denies but `_deny_viewer()` admitted. Each is scoped to
# the vehicle's own fleet, so only the role check can stop them.
_DENIED_WRITE_GROUPS = [
    'dispatcher',
    'product-engineer',
    'connect-agent',
    'dms-technician',
    'cs-auditor',
]

# The personas the client gate allows.
_ALLOWED_WRITE_GROUPS = [
    'platform-admin',
    'fleet-operator',
]


class TestDtcPatchRequiresWriteRole(unittest.TestCase):

    def test_denied_groups_cannot_clear_a_dtc(self):
        for groups in _DENIED_WRITE_GROUPS:
            with self.subTest(groups=groups):
                dtc_table, _, dynamo = _mocks()
                with patch.object(index, 'dynamodb', dynamo):
                    resp = index.handler(_patch_event(groups), {})
                self.assertEqual(
                    resp['statusCode'], 403,
                    f"{groups!r} is scoped to this vehicle's fleet but must NOT be able "
                    f"to clear a DTC. Got {resp['statusCode']}: {resp.get('body')}",
                )
                dtc_table.update_item.assert_not_called()

    def test_allowed_groups_can_clear_a_dtc(self):
        """Non-vacuity: the check must not refuse everyone."""
        for groups in _ALLOWED_WRITE_GROUPS:
            with self.subTest(groups=groups):
                dtc_table, _, dynamo = _mocks()
                with patch.object(index, 'dynamodb', dynamo):
                    resp = index.handler(_patch_event(groups), {})
                self.assertEqual(
                    resp['statusCode'], 200,
                    f"{groups!r} must be able to clear a DTC. "
                    f"Got {resp['statusCode']}: {resp.get('body')}",
                )
                dtc_table.update_item.assert_called_once()

    def test_fleet_viewer_still_denied(self):
        """The pre-existing _deny_viewer() behaviour must not regress."""
        dtc_table, _, dynamo = _mocks()
        with patch.object(index, 'dynamodb', dynamo):
            resp = index.handler(_patch_event('fleet-viewer'), {})
        self.assertEqual(resp['statusCode'], 403, resp.get('body'))
        dtc_table.update_item.assert_not_called()

    def test_dispatcher_who_also_holds_fleet_operator_is_allowed(self):
        """The role check is additive, not a denylist.

        A real account may hold several groups. Holding a denied group alongside
        fleet-operator must not deny — otherwise the fix would break live accounts,
        several of which carry multiple groups.
        """
        dtc_table, _, dynamo = _mocks()
        with patch.object(index, 'dynamodb', dynamo):
            resp = index.handler(_patch_event('dispatcher,fleet-operator'), {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        dtc_table.update_item.assert_called_once()


def _alert_event(groups: str) -> dict:
    return {
        'httpMethod': 'PATCH',
        'path': '/api/v1/maintenance-alerts/ALERT-1',
        'body': json.dumps({'status': 'SCHEDULED'}),
        'requestContext': {'authorizer': {'claims': _claims(groups)}},
        'queryStringParameters': {},
        'pathParameters': None,
        'headers': {},
    }


class TestMaintenanceAlertPatchRequiresWriteRole(unittest.TestCase):
    """SR cycle 2: the companion call to the route Fix Group 19 gated.

    ScheduleServiceModal calls PATCH /maintenance-alerts/{id} immediately after
    POST .../dtcs/{id}/schedule-service. Gating the first and not this one left the
    pair half-closed: a dispatcher denied on the DTC route could still flip the
    alert's status here.
    """

    def test_denied_groups_cannot_patch_an_alert(self):
        for groups in _DENIED_WRITE_GROUPS:
            with self.subTest(groups=groups):
                _, _, dynamo = _mocks()
                with patch.object(index, 'dynamodb', dynamo):
                    resp = index.handler(_alert_event(groups), {})
                self.assertEqual(
                    resp['statusCode'], 403,
                    f"{groups!r} must NOT be able to update a maintenance alert. "
                    f"Got {resp['statusCode']}: {resp.get('body')}",
                )

    def test_allowed_groups_pass_the_role_check(self):
        for groups in _ALLOWED_WRITE_GROUPS:
            with self.subTest(groups=groups):
                _, _, dynamo = _mocks()
                with patch.object(index, 'dynamodb', dynamo):
                    resp = index.handler(_alert_event(groups), {})
                self.assertNotIn(
                    'requires fleet-operator or platform-admin', resp.get('body') or '',
                    f"{groups!r} must pass the role check. Got "
                    f"{resp['statusCode']}: {resp.get('body')}",
                )


class TestScheduleServiceRequiresWriteRole(unittest.TestCase):

    def test_denied_groups_cannot_schedule_service(self):
        for groups in _DENIED_WRITE_GROUPS:
            with self.subTest(groups=groups):
                _, service_table, dynamo = _mocks()
                with patch.object(index, 'dynamodb', dynamo):
                    resp = index.handler(_schedule_event(groups), {})
                self.assertEqual(
                    resp['statusCode'], 403,
                    f"{groups!r} must NOT be able to schedule service. "
                    f"Got {resp['statusCode']}: {resp.get('body')}",
                )
                service_table.put_item.assert_not_called()

    def test_allowed_groups_reach_past_the_role_check(self):
        """Non-vacuity for the schedule route.

        Asserts only that the response is NOT the role-check 403 — the route's later
        behaviour (409 already-scheduled, 200 created) depends on fixture detail that
        is not what this test is about.
        """
        for groups in _ALLOWED_WRITE_GROUPS:
            with self.subTest(groups=groups):
                _, _, dynamo = _mocks()
                with patch.object(index, 'dynamodb', dynamo):
                    resp = index.handler(_schedule_event(groups), {})
                body = resp.get('body') or ''
                # Stronger than a string-not-in-body check (SR cycle 2, S1): assert the
                # response is not a 403 at all, so a reworded error message cannot make
                # this pass while the route still denies.
                self.assertNotEqual(
                    resp['statusCode'], 403,
                    f"{groups!r} must pass the role check. Got "
                    f"{resp['statusCode']}: {body}",
                )
                self.assertNotIn('requires fleet-operator or platform-admin', body)


if __name__ == '__main__':
    unittest.main()
