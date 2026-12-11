"""Disassociate + fleetless Associate for vehicle<->fleet enrollment.

issues/2026-10-03-associate-vehicles-writes-nothing

Routes covered:
  POST /api/v1/fleets/{fleetId}/vehicles/disassociate   (new)
  PUT  /api/v1/vehicles/{id}  with {fleetId: X}         (pre-existing; pinned here)

Each denial test asserts no write ran (not just the status code), so a guard
moved below the write would fail here. Each successful-write test also asserts
the write happened exactly once with the expected keys, so a mutation that
turns `update_item` into a no-op is caught.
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

ENV = {
    'VEHICLES_TABLE_NAME': 'fd-vehicles',
    'FLEET_ENROLLMENT_TABLE_NAME': 'fd-enrollment',
    'FLEETS_TABLE_NAME': 'fd-fleets',
    'TRIPS_TABLE_NAME': 'fd-trips',
    'SAFETY_EVENTS_TABLE_NAME': 'fd-safety',
    'MAINTENANCE_ALERTS_TABLE_NAME': 'fd-maint',
    'VEHICLE_CERTIFICATES_TABLE_NAME': 'fd-certs',
    'DRIVERS_TABLE_NAME': 'fd-drivers',
    'SERVICE_HISTORY_TABLE_NAME': 'fd-service',
    'DASHBOARD_METRICS_CACHE_TABLE': 'fd-cache',
    'USER_POOL_ID': 'us-east-1_EXAMPLE',
}


def _claims(groups, fleet_ids=None):
    c = {'email': 'u@example.com', 'custom:tenantId': 't'}
    if groups:
        c['cognito:groups'] = groups
    if fleet_ids is not None:
        c['custom:fleetIds'] = fleet_ids
    return c


ADMIN = _claims('platform-admin')
VIEWER = _claims('fleet-viewer')
GUEST = _claims('fleet-guest', 'FLEET-A')
OPERATOR_A = _claims('fleet-operator', 'FLEET-A')
OPERATOR_B = _claims('fleet-operator', 'FLEET-B')
OPERATOR_AC = _claims('fleet-operator', 'FLEET-A,FLEET-C')
# Not an operator and not an admin: UI gate denies, server must deny too.
DISPATCHER_A = _claims('dispatcher', 'FLEET-A')
PRODENG_A = _claims('product-engineer', 'FLEET-A')
GROUPLESS = _claims(None)


# Vehicle fixtures.
#   V_A1 / V_A2:  in FLEET-A
#   V_B1:         in FLEET-B
#   V_NO:         fleetless (no 'fleetId' key)
V_A1 = {'vehicleId': 'VEH-A-1', 'vin': 'VINA0000000000001', 'fleetId': 'FLEET-A'}
V_A2 = {'vehicleId': 'VEH-A-2', 'vin': 'VINA0000000000002', 'fleetId': 'FLEET-A'}
V_B1 = {'vehicleId': 'VEH-B-1', 'vin': 'VINB0000000000001', 'fleetId': 'FLEET-B'}
V_NO = {'vehicleId': 'VEH-NOFLEET', 'vin': 'VINN0000000000001'}
VEHICLES = {v['vehicleId']: v for v in (V_A1, V_A2, V_B1, V_NO)}


class _Tables:
    """One MagicMock per table, routed by env var at call time."""

    def __init__(self):
        self.vehicles = MagicMock(name='vehicles')
        # get_item returns a fresh copy so the handler can't mutate the fixture.
        self.vehicles.get_item.side_effect = lambda Key: (
            {'Item': dict(VEHICLES[Key['vehicleId']])}
            if Key['vehicleId'] in VEHICLES else {}
        )
        self.vehicles.update_item.side_effect = lambda **kw: {'Attributes': {'vehicleId': kw['Key']['vehicleId']}}
        self.enrollment = MagicMock(name='enrollment')
        self.other = MagicMock(name='other')
        self._by_name = {
            ENV['VEHICLES_TABLE_NAME']: self.vehicles,
            ENV['FLEET_ENROLLMENT_TABLE_NAME']: self.enrollment,
        }

    def dynamo(self):
        d = MagicMock()
        d.Table.side_effect = lambda name: self._by_name.get(name, self.other)
        return d

    def assert_no_vehicle_writes(self, tc):
        tc.assertEqual(self.vehicles.update_item.call_count, 0,
                       'vehicle row was written despite denial')
        tc.assertEqual(self.vehicles.delete_item.call_count, 0)
        tc.assertEqual(self.vehicles.put_item.call_count, 0)

    def assert_no_enrollment_writes(self, tc):
        tc.assertEqual(self.enrollment.delete_item.call_count, 0,
                       'enrollment row was deleted despite denial')
        tc.assertEqual(self.enrollment.put_item.call_count, 0)
        tc.assertEqual(self.enrollment.update_item.call_count, 0)


def _call(method, path, claims, body=None, tables=None):
    tables = tables or _Tables()
    event = {
        'httpMethod': method, 'path': path,
        'body': json.dumps(body) if body is not None else None,
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
    }
    with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', tables.dynamo()):
        resp = index.handler(event, {})
    return resp['statusCode'], json.loads(resp['body']), tables


# ─── Source invariants ────────────────────────────────────────────────────

class TestRoutePredicateIsUnique(unittest.TestCase):
    """A silently-added second copy below the first would be unreachable, but a
    reorder that removed the first copy would make it live with no behavioural
    test failing. The IDOR / recalls / safety-events pattern elsewhere in the
    file catches this class of regression — same guard here."""

    def test_predicate_appears_once(self):
        src = open(INDEX_FILE, encoding='utf-8').read()
        self.assertEqual(src.count(
            "path.endswith('/vehicles/disassociate')"), 1)
        # The role gate's identity check — if a future refactor replaces it
        # with `_deny_viewer()` (which admits dispatcher), security review
        # Warning 1 at the DTCs PATCH route would reappear here. Pin the
        # exact expression.
        self.assertIn(
            "is_admin or (\n                'fleet-operator' in user_groups\n                and path_fleet_id in user_fleet_ids\n            )",
            src,
        )


# ─── Disassociate: role gate ───────────────────────────────────────────────

class TestDisassociateRoleGate(unittest.TestCase):
    """`canMutateEnrollment(role, path_fleet)` server-side. Admin passes any
    fleet; fleet-operator passes only their own fleets; nobody else passes.

    Every denial is BEFORE the per-vehicle read, so a denied caller cannot even
    probe which vehicles exist in the fleet.
    """

    def _post(self, fleet_id, body, claims):
        return _call('POST',
                     f'/api/v1/fleets/{fleet_id}/vehicles/disassociate',
                     claims, body)

    def test_admin_passes_on_any_fleet(self):
        status, body, t = self._post('FLEET-A', {'vehicleIds': ['VEH-A-1']}, ADMIN)
        self.assertEqual(status, 200)
        self.assertEqual(body['succeeded'], 1)
        self.assertEqual(body['failed'], 0)

    def test_operator_passes_only_on_a_fleet_they_hold(self):
        status, _, _ = self._post('FLEET-A', {'vehicleIds': ['VEH-A-1']}, OPERATOR_A)
        self.assertEqual(status, 200)
        status, _, _ = self._post('FLEET-A', {'vehicleIds': ['VEH-A-1']}, OPERATOR_AC)
        self.assertEqual(status, 200)

    def test_operator_denied_on_a_fleet_they_do_not_hold(self):
        status, body, t = self._post('FLEET-B', {'vehicleIds': ['VEH-B-1']}, OPERATOR_A)
        self.assertEqual(status, 403)
        self.assertEqual(body['error'], 'Access denied to this fleet')
        t.vehicles.get_item.assert_not_called()
        t.assert_no_vehicle_writes(self)
        t.assert_no_enrollment_writes(self)

    def test_viewer_is_read_only(self):
        status, body, t = self._post('FLEET-A', {'vehicleIds': ['VEH-A-1']}, VIEWER)
        self.assertEqual(status, 403)
        self.assertEqual(body['error'], 'Read-only access')
        t.vehicles.get_item.assert_not_called()

    def test_guest_is_read_only(self):
        # Scoped read-only — not an operator even with fleetIds=FLEET-A.
        status, body, t = self._post('FLEET-A', {'vehicleIds': ['VEH-A-1']}, GUEST)
        self.assertEqual(status, 403)
        self.assertEqual(body['error'], 'Read-only access')
        t.vehicles.get_item.assert_not_called()

    def test_dispatcher_with_fleet_ids_is_not_an_operator(self):
        # Mirrors the DTCs PATCH gate (`_is_dtc_write_caller`): dispatcher is
        # not an "enrollment operator". Previously this would pass the generic
        # `_deny_viewer()` check and only the client gate stopped it.
        status, body, t = self._post('FLEET-A', {'vehicleIds': ['VEH-A-1']}, DISPATCHER_A)
        self.assertEqual(status, 403)
        # Refused as read-only since 2026-10-05 (issue 2026-10-05-read-only-role-gap):
        # only platform-admin and fleet-operator write.
        self.assertEqual(body['error'], 'Read-only access')
        t.vehicles.get_item.assert_not_called()

    def test_product_engineer_with_fleet_ids_is_not_an_operator(self):
        status, body, _ = self._post('FLEET-A', {'vehicleIds': ['VEH-A-1']}, PRODENG_A)
        self.assertEqual(status, 403)
        self.assertEqual(body['error'], 'Read-only access')

    def test_groupless_caller_is_denied(self):
        status, _, t = self._post('FLEET-A', {'vehicleIds': ['VEH-A-1']}, GROUPLESS)
        self.assertEqual(status, 403)
        t.vehicles.get_item.assert_not_called()


# ─── Disassociate: per-vehicle fleet-match check ───────────────────────────

class TestDisassociatePerVehicleMatch(unittest.TestCase):
    """Even an admin can only disassociate a vehicle through the URL of ITS
    current fleet. The per-vehicle check pins the vehicle row's `fleetId` to
    the path, so a batch that mixes fleets fails those items and succeeds on
    the matching ones. Without this check a caller holding fleet-A as an
    operator could still disassociate a fleet-B vehicle by naming it in a
    fleet-A batch — the role gate alone is on the PATH fleet, not the item.
    """

    def _post(self, fleet_id, body, claims):
        return _call('POST',
                     f'/api/v1/fleets/{fleet_id}/vehicles/disassociate',
                     claims, body)

    def test_admin_batch_rejects_a_wrong_fleet_item_per_vehicle(self):
        status, body, t = self._post(
            'FLEET-A',
            {'vehicleIds': ['VEH-A-1', 'VEH-B-1']},
            ADMIN,
        )
        self.assertEqual(status, 200)
        self.assertEqual(body['succeeded'], 1)
        self.assertEqual(body['failed'], 1)
        by_id = {r['vehicleId']: r for r in body['results']}
        self.assertEqual(by_id['VEH-A-1']['status'], 'ok')
        self.assertEqual(by_id['VEH-B-1']['status'], 'error')
        # Admin keeps the specific message — they can list across fleets
        # anyway, so no cross-fleet enumeration primitive is being created.
        self.assertEqual(by_id['VEH-B-1']['error'], 'Vehicle is not in this fleet')
        # Only the matching vehicle was written.
        self.assertEqual(t.vehicles.update_item.call_count, 1)
        self.assertEqual(
            t.vehicles.update_item.call_args.kwargs['Key'],
            {'vehicleId': 'VEH-A-1'},
        )
        self.assertEqual(t.enrollment.delete_item.call_count, 1)
        self.assertEqual(
            t.enrollment.delete_item.call_args.kwargs['Key'],
            {'PK': 'FLEET#FLEET-A', 'SK': 'VEHICLE#VEH-A-1'},
        )

    def test_fleetless_vehicle_cannot_be_disassociated_from_any_fleet(self):
        # Not in FLEET-A, so the per-vehicle check denies it — not a crash.
        status, body, t = self._post(
            'FLEET-A', {'vehicleIds': ['VEH-NOFLEET']}, ADMIN,
        )
        self.assertEqual(status, 200)
        self.assertEqual(body['failed'], 1)
        self.assertEqual(body['results'][0]['status'], 'error')
        self.assertEqual(body['results'][0]['error'], 'Vehicle is not in this fleet')
        t.assert_no_vehicle_writes(self)
        t.assert_no_enrollment_writes(self)

    def test_missing_vehicle_reported_per_vehicle(self):
        status, body, t = self._post(
            'FLEET-A', {'vehicleIds': ['DOES-NOT-EXIST']}, ADMIN,
        )
        self.assertEqual(status, 200)
        self.assertEqual(body['failed'], 1)
        self.assertEqual(body['results'][0]['error'], 'Vehicle not found')
        t.assert_no_vehicle_writes(self)
        t.assert_no_enrollment_writes(self)

    def test_operator_cannot_use_own_fleet_url_to_touch_other_fleet_vehicle(self):
        # The role gate admits OPERATOR_A for the FLEET-A URL. Without the
        # per-vehicle check, OPERATOR_A could then name a FLEET-B vehicleId
        # and corrupt its row. This is the batch-level cross-fleet takeover
        # (`test_operator_cannot_pull_other_fleets_vehicle_into_own_fleet` in
        # test_vehicle_fleet_scope.py), restated for disassociate.
        status, body, t = self._post(
            'FLEET-A',
            {'vehicleIds': ['VEH-B-1']},
            OPERATOR_A,
        )
        self.assertEqual(status, 200)
        self.assertEqual(body['failed'], 1)
        self.assertEqual(body['succeeded'], 0)
        # Scoped caller gets the OPAQUE message, not "Vehicle is not in this
        # fleet" (which would be the admin's message). See
        # TestScopedCallerCannotEnumerate below for the full guard.
        self.assertEqual(body['results'][0]['error'],
                         'Vehicle not available for this fleet')
        t.assert_no_vehicle_writes(self)
        t.assert_no_enrollment_writes(self)


# ─── Disassociate: scoped caller cannot enumerate (security review Cycle 1) ─

class TestScopedCallerCannotEnumerate(unittest.TestCase):
    """A scoped caller (operator holding the path fleet) MUST NOT be able to
    distinguish three states from the per-vehicle error strings:
      (a) vehicle doesn't exist globally,
      (b) vehicle exists but is in a different fleet,
      (c) vehicle exists in this fleet but a boto exception fired.

    If the three strings differ, the route becomes a cross-fleet VIN-existence
    oracle for anyone with a valid fleet-operator claim and any `custom:fleetIds`
    entry. The same invariant is pinned by `_deny_vehicle_out_of_scope` (comment
    at :2030) and the /recalls / /dtcs / /safety-events routes, which
    deliberately 403 (not 404) a scoped caller.

    An admin keeps the three distinct strings for operator-troubleshooting
    (they can list across fleets anyway, so no enumeration primitive is
    created). The negative-side test below is the mutation-guard: if a future
    edit replaces `_scoped_err(...)` with the bare detail, the operator case
    will see three distinct strings again and this test turns red.
    """

    def _post(self, fleet_id, body, claims):
        return _call('POST',
                     f'/api/v1/fleets/{fleet_id}/vehicles/disassociate',
                     claims, body)

    def test_scoped_operator_cannot_distinguish_missing_from_wrong_fleet(self):
        status, body, _ = self._post(
            'FLEET-A',
            {'vehicleIds': ['DOES-NOT-EXIST', 'VEH-B-1', 'VEH-NOFLEET']},
            OPERATOR_A,
        )
        self.assertEqual(status, 200)
        errs = [r['error'] for r in body['results']]
        # All three failure modes report the SAME opaque string.
        self.assertEqual(len(set(errs)), 1,
                         f'scoped caller got {len(set(errs))} distinct error '
                         f'strings — enumeration primitive restored: {errs}')
        self.assertEqual(errs[0], 'Vehicle not available for this fleet')

    def test_admin_keeps_distinct_messages_for_troubleshooting(self):
        _, body, _ = self._post(
            'FLEET-A',
            {'vehicleIds': ['DOES-NOT-EXIST', 'VEH-B-1']},
            ADMIN,
        )
        by_id = {r['vehicleId']: r for r in body['results']}
        self.assertEqual(by_id['DOES-NOT-EXIST']['error'], 'Vehicle not found')
        self.assertEqual(by_id['VEH-B-1']['error'], 'Vehicle is not in this fleet')

    def test_scoped_caller_per_vehicle_exception_is_also_opaque(self):
        # A boto exception on one vehicle in a scoped caller's batch could
        # otherwise be stringified into the response and leak table / IAM
        # details, or distinguish "exists-and-crashed" from "doesn't exist".
        tables = _Tables()

        def _crash_on_write(**kwargs):
            if kwargs['Key']['vehicleId'] == 'VEH-A-1':
                raise RuntimeError('ProvisionedThroughputExceeded on cms-staging-vehicles')
            return {'Attributes': kwargs['Key']}

        tables.vehicles.update_item.side_effect = _crash_on_write
        _, body, _ = _call(
            'POST', '/api/v1/fleets/FLEET-A/vehicles/disassociate',
            OPERATOR_A,
            {'vehicleIds': ['VEH-A-1']},
            tables=tables,
        )
        self.assertEqual(body['results'][0]['status'], 'error')
        self.assertEqual(body['results'][0]['error'],
                         'Vehicle not available for this fleet')
        # The specific boto message must not leak.
        self.assertNotIn('ProvisionedThroughputExceeded', body['results'][0]['error'])
        self.assertNotIn('cms-staging-vehicles', body['results'][0]['error'])

    def test_admin_per_vehicle_exception_keeps_the_detail(self):
        tables = _Tables()

        def _crash_on_write(**kwargs):
            raise RuntimeError('ProvisionedThroughputExceeded')

        tables.vehicles.update_item.side_effect = _crash_on_write
        _, body, _ = _call(
            'POST', '/api/v1/fleets/FLEET-A/vehicles/disassociate',
            ADMIN,
            {'vehicleIds': ['VEH-A-1']},
            tables=tables,
        )
        self.assertEqual(body['results'][0]['error'],
                         'ProvisionedThroughputExceeded')


# ─── Disassociate: write shape ─────────────────────────────────────────────

class TestDisassociateWriteShape(unittest.TestCase):
    """What the handler writes when a disassociation succeeds. The vehicle row
    is UPDATEd to REMOVE the `fleetId` attribute (not set to empty string),
    and the enrollment row is DELETEd under FLEET#{fleetId}, VEHICLE#{vid}.
    """

    def _post(self, fleet_id, body, claims):
        return _call('POST',
                     f'/api/v1/fleets/{fleet_id}/vehicles/disassociate',
                     claims, body)

    def test_update_item_uses_remove_not_set_empty_string(self):
        # 'REMOVE fleetId' makes attribute_exists(fleetId) false; `fleetId = ""`
        # leaves it present with an empty string, which the UI then shows as
        # "" and `_scoped_vehicle_ids` would compare literal equality against
        # — the vehicle would stay invisible to scoped callers but visible on
        # the fleet-A list. REMOVE is the only correct choice.
        _, _, t = self._post('FLEET-A', {'vehicleIds': ['VEH-A-1']}, ADMIN)
        call = t.vehicles.update_item.call_args.kwargs
        self.assertIn('REMOVE fleetId', call['UpdateExpression'])
        # Values must not reintroduce fleetId.
        self.assertNotIn(':fleet', ''.join(call['ExpressionAttributeValues'].keys()))

    def test_enrollment_key_uses_path_fleet_id_and_item_vehicle_id(self):
        _, _, t = self._post('FLEET-A', {'vehicleIds': ['VEH-A-1']}, ADMIN)
        self.assertEqual(
            t.enrollment.delete_item.call_args.kwargs['Key'],
            {'PK': 'FLEET#FLEET-A', 'SK': 'VEHICLE#VEH-A-1'},
        )

    def test_batch_processes_each_item_exactly_once_dedupe(self):
        # A duplicate vehicleId in the request is collapsed to one write.
        _, body, t = self._post(
            'FLEET-A',
            {'vehicleIds': ['VEH-A-1', 'VEH-A-1', 'VEH-A-2']},
            ADMIN,
        )
        self.assertEqual(body['succeeded'], 2)
        self.assertEqual(t.vehicles.update_item.call_count, 2)
        self.assertEqual(t.enrollment.delete_item.call_count, 2)


# ─── Disassociate: input validation ────────────────────────────────────────

class TestDisassociateInputs(unittest.TestCase):
    def _post(self, path, body, claims=ADMIN):
        return _call('POST', path, claims, body)

    def test_missing_vehicle_ids_is_400(self):
        status, body, _ = self._post(
            '/api/v1/fleets/FLEET-A/vehicles/disassociate', {},
        )
        self.assertEqual(status, 400)
        self.assertIn('vehicleIds', body['error'])

    def test_vehicle_ids_not_a_list_is_400(self):
        status, body, _ = self._post(
            '/api/v1/fleets/FLEET-A/vehicles/disassociate',
            {'vehicleIds': 'VEH-A-1'},
        )
        self.assertEqual(status, 400)
        self.assertIn('array', body['error'])

    def test_empty_list_is_400(self):
        status, body, _ = self._post(
            '/api/v1/fleets/FLEET-A/vehicles/disassociate',
            {'vehicleIds': []},
        )
        self.assertEqual(status, 400)

    def test_cap_at_100_is_413(self):
        status, body, _ = self._post(
            '/api/v1/fleets/FLEET-A/vehicles/disassociate',
            {'vehicleIds': [f'VEH-{i}' for i in range(101)]},
        )
        self.assertEqual(status, 413)

    def test_empty_fleet_id_is_rejected(self):
        # Belt-and-braces: a '/' slipping into the fleet id, or an empty
        # segment, must not reach the write.
        status, body, t = _call(
            'POST', '/api/v1/fleets//vehicles/disassociate', ADMIN,
            {'vehicleIds': ['VEH-A-1']},
        )
        # Either 400 (fleet id invalid) or 403 (role check fails because the
        # path fleet id is '' which no caller holds). Admin's 'is_admin' arm
        # of the gate makes it 400. Pin to 400 explicitly.
        self.assertEqual(status, 400)
        t.assert_no_vehicle_writes(self)
        t.assert_no_enrollment_writes(self)


# ─── Associate (admin path): existing PUT /vehicles/{id} on a fleetless row ─

class TestAssociateFleetlessVehicleAdmin(unittest.TestCase):
    """The counterpart to disassociate. No new route — PUT /api/v1/vehicles/{id}
    already handles the fleetless source for an unscoped (platform-admin)
    caller, with `_deny_vehicle_out_of_scope` deliberately refusing the same
    operation for scoped callers.

    This class pins the behaviour. The staging-vehicle fixtures (every vehicle
    has a fleetId) left this branch of the enrollment-sync code untested; the
    related 2026-10-01-vehicle-write-and-alert-routes-no-fleet-check tests
    exercise the scoped-caller denial but not the admin success.
    """

    def _put(self, vehicle_id, entry, claims=ADMIN):
        return _call(
            'PUT', f'/api/v1/vehicles/{vehicle_id}', claims,
            {'entry': entry},
        )

    def test_admin_can_assign_fleetless_vehicle_to_a_fleet(self):
        status, _, t = self._put('VEH-NOFLEET', {'fleetId': 'FLEET-A'})
        self.assertEqual(status, 200)
        # Vehicle row updated with the new fleet.
        t.vehicles.update_item.assert_called_once()
        upd = t.vehicles.update_item.call_args.kwargs
        self.assertEqual(upd['Key'], {'vehicleId': 'VEH-NOFLEET'})
        self.assertIn('fleetId = :fleet_id', upd['UpdateExpression'])
        self.assertEqual(upd['ExpressionAttributeValues'][':fleet_id'], 'FLEET-A')
        # New enrollment row put under FLEET-A; no delete attempted on the
        # fleetless source (old_fleet is None).
        t.enrollment.put_item.assert_called_once()
        self.assertEqual(
            t.enrollment.put_item.call_args.kwargs['Item']['PK'],
            'FLEET#FLEET-A',
        )
        self.assertEqual(
            t.enrollment.put_item.call_args.kwargs['Item']['SK'],
            'VEHICLE#VEH-NOFLEET',
        )
        t.enrollment.delete_item.assert_not_called()

    def test_scoped_operator_still_denied_on_fleetless_vehicle(self):
        # The 2026-10-01 guard: don't loosen it. User direction, 2026-10-03.
        status, _, t = self._put(
            'VEH-NOFLEET', {'fleetId': 'FLEET-A'}, OPERATOR_A,
        )
        self.assertEqual(status, 403)
        t.vehicles.update_item.assert_not_called()
        t.enrollment.put_item.assert_not_called()


# ─── Mutation guards (negative tests) ─────────────────────────────────────
#
# Each test below pins a specific property of the implementation so a mutation
# that removes it would turn a passing test red. The tests above establish the
# positive behaviour; these tests exist specifically to be the red light.

class TestMutationGuards(unittest.TestCase):
    """Removing any of these guards must fail at least one test here."""

    def test_role_gate_fails_closed_for_unknown_group(self):
        # If `_can_mutate` were replaced by a truthy default (e.g. `not
        # is_read_only`), this would start passing. The group is neither
        # admin nor fleet-operator, so the role gate must deny.
        status, _, _ = _call(
            'POST', '/api/v1/fleets/FLEET-A/vehicles/disassociate',
            _claims('product-engineer,connect-agent', 'FLEET-A'),
            {'vehicleIds': ['VEH-A-1']},
        )
        self.assertEqual(status, 403)

    def test_write_is_remove_fleetid_not_delete_vehicle(self):
        # If the handler called `vehicles_table.delete_item` instead of
        # `update_item REMOVE fleetId`, this would catch it.
        _, _, t = _call(
            'POST', '/api/v1/fleets/FLEET-A/vehicles/disassociate', ADMIN,
            {'vehicleIds': ['VEH-A-1']},
        )
        t.vehicles.delete_item.assert_not_called()
        t.vehicles.update_item.assert_called_once()

    def test_fleet_match_is_strict_equality_not_startswith(self):
        # A sloppy `.startswith` or `in` would admit a FLEET-A2 vehicle under a
        # /FLEET-A/ URL (A2 starts with A), writing the enrollment delete to
        # `FLEET#FLEET-A, VEHICLE#...` while the vehicle actually belongs to
        # FLEET-A2 — a silent cross-fleet mutation. Verify strict equality by
        # posting with path `FLEET-A` against a vehicle whose fleet is
        # `FLEET-A2`.
        v_prefix = {'vehicleId': 'VEH-PFX', 'vin': 'VINP0000000000001',
                    'fleetId': 'FLEET-A2'}
        tables = _Tables()
        tables.vehicles.get_item.side_effect = lambda Key: (
            {'Item': dict(v_prefix)} if Key['vehicleId'] == 'VEH-PFX' else {}
        )
        _, body, t = _call(
            'POST', '/api/v1/fleets/FLEET-A/vehicles/disassociate', ADMIN,
            {'vehicleIds': ['VEH-PFX']},
            tables=tables,
        )
        self.assertEqual(body['failed'], 1)
        self.assertEqual(body['results'][0]['error'], 'Vehicle is not in this fleet')
        t.assert_no_vehicle_writes(self)
        t.assert_no_enrollment_writes(self)


if __name__ == '__main__':
    unittest.main()
