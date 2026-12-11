"""main_api writes: platform-admin and fleet-operator only; read-only by default.

issues/2026-10-05-read-only-role-gap (user decision 2026-10-05). `is_read_only` used to
list the read-only groups (fleet-viewer, fleet-guest), so every other group passed every
write gate: dispatcher, product-engineer, connect-agent and the rest, plus any group
added later. Now only platform-admin and fleet-operator may write; fleet-viewer and
fleet-guest stay read-only even alongside platform-admin, as before; a driver acting for
themself keeps the self-service rules.

Exercised through a real write route (PATCH /api/v1/maintenance-alerts/{id}, which gates
on `_deny_viewer()` before its fleet check) with each caller holding the alert's fleet.
"""

import re
import unittest
from pathlib import Path

import test_fleet_scope_second_pass as fs2
from test_trips_driver_and_alert_status import _call

# Every group in the staging pool on 2026-10-05 except the two writers, plus one that
# doesn't exist yet: none may write.
NON_WRITERS = [
    'fleet-viewer', 'fleet-guest', 'dispatcher', 'product-engineer', 'connect-agent', 'agent',
    'service-advisor', 'connected-services', 'subscriber', 'vehicle-owner', 'dealer-admin',
    'dms-technician', 'dms-viewer', 'parts-manager', 'district-manager', 'f-and-i-manager',
    'bdc-rep', 'fleet-driver', 'a-group-added-later',
]


def _patch(claims):
    return _call('PATCH', '/api/v1/maintenance-alerts/M-A', claims, {'status': 'SCHEDULED'})


class TestWriteGroups(unittest.TestCase):
    def test_every_other_group_is_read_only_even_holding_the_fleet(self):
        for group in NON_WRITERS:
            with self.subTest(group=group):
                status, body, t = _patch(fs2._claims(group, 'FLEET-A'))
                self.assertEqual((status, body.get('error')), (403, 'Read-only access'), body)
                t.maint.update_item.assert_not_called()

    def test_groupless_caller_is_read_only(self):
        status, _, t = _patch(fs2._claims(None, 'FLEET-A'))
        self.assertEqual(status, 403)
        t.maint.update_item.assert_not_called()

    def test_operator_and_admin_write(self):
        for claims in (fs2.OPERATOR_A, fs2.ADMIN, fs2._claims('fleet-operator,dispatcher', 'FLEET-A')):
            with self.subTest(groups=claims.get('cognito:groups')):
                status, body, t = _patch(claims)
                self.assertEqual(status, 200, body)
                t.maint.update_item.assert_called_once()

    def test_viewer_alongside_admin_stays_read_only(self):
        # `is_viewer` is fleet-viewer without fleet-operator, so admin + viewer stays
        # read-only, as before this change.
        status, _, t = _patch(fs2._claims('platform-admin,fleet-viewer'))
        self.assertEqual(status, 403)
        t.maint.update_item.assert_not_called()

    def test_guest_never_narrows_an_admin_or_operator(self):
        # fleet-guest applies only without a higher group (`is_guest`), unchanged.
        for groups, fleets in (('platform-admin,fleet-guest', None), ('fleet-operator,fleet-guest', 'FLEET-A')):
            with self.subTest(groups=groups):
                status, body, t = _patch(fs2._claims(groups, fleets))
                self.assertEqual(status, 200, body)
                t.maint.update_item.assert_called_once()


class TestDriverSelfStillWrites(unittest.TestCase):
    """Review cycle 3, W1: a driver acting for themself keeps self-service writes.

    The driver-self branch clears `is_read_only`; without that every driver's
    `PUT /api/v1/drivers/{self}` (iOS claimVehicle) would answer `Read-only access`.
    """

    def test_driver_unassigns_their_own_vehicle(self):
        import json as _json
        import os as _os
        from unittest.mock import MagicMock, patch
        drivers = MagicMock(name='drivers')
        drivers.get_item.return_value = {'Item': {'driverId': 'DRV-SELF', 'fleetId': 'FLEET-A',
                                                  'assignedVehicleId': 'VEH-A-1'}}
        drivers.update_item.return_value = {'Attributes': {'driverId': 'DRV-SELF'}}
        other = MagicMock(name='other')
        other.get_item.return_value = {'Item': {'vehicleId': 'VEH-A-1', 'fleetId': 'FLEET-A'}}
        other.scan.return_value = {'Items': []}
        other.query.return_value = {'Items': []}
        dynamo = MagicMock()
        dynamo.Table.side_effect = lambda name: drivers if name == fs2.ENV['DRIVERS_TABLE_NAME'] else other
        claims = {'email': 'driver@example.com', 'custom:tenantId': 't',
                  'custom:driverId': 'DRV-SELF', 'custom:fleetIds': 'FLEET-A'}
        event = {'httpMethod': 'PUT', 'path': '/api/v1/drivers/DRV-SELF',
                 'body': _json.dumps({'assignedVehicleId': ''}),
                 'requestContext': {'authorizer': {'claims': claims}},
                 'queryStringParameters': {}, 'pathParameters': None, 'headers': {}}
        with patch.dict(_os.environ, dict(fs2.ENV, DRIVER_SELF_GUARD_ENABLED='true')), \
                patch.object(fs2.index, 'dynamodb', dynamo):
            resp = fs2.index.handler(event, {})
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        self.assertNotIn('Read-only', resp['body'])
        drivers.update_item.assert_called()


class TestPredicate(unittest.TestCase):
    def test_the_write_groups_are_exactly_admin_and_operator(self):
        src = (Path(__file__).parent / 'index.py').read_text(encoding='utf-8')
        m = re.search(r"^\s*_MAIN_API_WRITE_GROUPS\s*=\s*(\(.*\))\s*$", src, re.M)
        self.assertIsNotNone(m)
        self.assertEqual(set(eval(m.group(1))), {'platform-admin', 'fleet-operator'})  # noqa: S307
        self.assertRegex(src, r"is_read_only = is_viewer or is_guest or not any\(g in user_groups for g in _MAIN_API_WRITE_GROUPS\)")


if __name__ == '__main__':
    unittest.main()
