"""The vehicle DELETE route removes the vehicle's IoT credentials.

issues/2026-10-05-vehicle-delete-leaves-iot-keys

Before the fix the route deleted the vehicle row and left the certificate row (it
deleted with ``Key={'vin': ...}`` on a table keyed by ``vehicleId``), the ACTIVE
IoT certificate, the thing and the ``cms/{stage}/vehicle-cert/{vehicleId}``
secret, so a deleted vehicle could still connect.

One test per resource (certificate, thing, secret, row), plus the refusals and
the failure path. The fakes behave like the services where it matters:

* IoT refuses to delete an ACTIVE certificate (``CertificateStateException``) or
  one still attached to a thing or a policy (``DeleteConflictException``), and
  refuses to delete a thing that still has principals, so a mutant that skips or
  reorders a step fails on the fake, not on an assertion about call order alone;
* the certificate table rejects any key but ``{'vehicleId': ...}`` the way
  DynamoDB does (``ValidationException``);
* every fake method is keyword-only, like boto3.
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
import vehicle_iot_teardown  # noqa: E402

ENV = {
    'VEHICLES_TABLE_NAME': 'vd-vehicles',
    'TRIPS_TABLE_NAME': 'vd-trips',
    'SAFETY_EVENTS_TABLE_NAME': 'vd-safety-events',
    'MAINTENANCE_ALERTS_TABLE_NAME': 'vd-maintenance-alerts',
    'FLEET_ENROLLMENT_TABLE_NAME': 'vd-enrollment',
    'VEHICLE_CERTIFICATES_TABLE_NAME': 'vd-certificates',
    'FLEETS_TABLE_NAME': 'vd-fleets',
    'DRIVERS_TABLE_NAME': 'vd-drivers',
    'SERVICE_HISTORY_TABLE_NAME': 'vd-service-history',
    'DASHBOARD_METRICS_CACHE_TABLE': 'vd-cache',
    'USER_POOL_ID': 'us-east-1_EXAMPLE',
    'DEPLOYMENT_STAGE': 'staging',
}

ACCT = '123456789012'  # AWS documentation placeholder
VID = 'VEH-A-1'
VIN = 'VINA0000000000001'
OTHER_VID = 'VEH-B-1'
OTHER_VIN = 'VINB0000000000001'
SECRET = f'cms/staging/vehicle-cert/{VID}'


def _cert_arn(cid):
    return f'arn:aws:iot:us-west-2:{ACCT}:cert/{cid}'


C1 = _cert_arn('c1' * 32)
C0 = _cert_arn('c0' * 32)
CX = _cert_arn('cx' * 32)


def _err(code, op='Op'):
    return ClientError({'Error': {'Code': code, 'Message': code}}, op)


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


class FakeIot:
    """A small, stateful AWS IoT registry."""

    def __init__(self):
        self.things = {}   # name -> {'attributes': {...}, 'principals': [arn, ...]}
        self.certs = {}    # arn -> {'status': str, 'policies': [name, ...]}
        self.calls = []
        self.page_size = 100
        self.fail_once = {}     # op -> code, raised on the next call only
        self.conflicts = {}     # op -> number of DeleteConflictException to raise first

    def _rec(self, op, **kw):
        self.calls.append((op, kw))
        if op in self.fail_once:
            raise _err(self.fail_once.pop(op), op)
        if self.conflicts.get(op):
            self.conflicts[op] -= 1
            raise _err('DeleteConflictException', op)

    def add_thing(self, name, vehicle_id, principals=()):
        attrs = {'vehicleId': vehicle_id} if vehicle_id is not None else {}
        self.things[name] = {'attributes': attrs, 'principals': list(principals)}

    def add_cert(self, arn, policies=('CMS-Vehicle-IoT-Policy-Scoped',), status='ACTIVE'):
        self.certs[arn] = {'status': status, 'policies': list(policies)}

    @staticmethod
    def _page(items, token, size, key, token_key):
        start = int(token) if token else 0
        out = {key: items[start:start + size]}
        if start + size < len(items):
            out[token_key] = str(start + size)
        return out

    def describe_thing(self, *, thingName):
        self._rec('describe_thing', thingName=thingName)
        if thingName not in self.things:
            raise _err('ResourceNotFoundException', 'DescribeThing')
        return {'thingName': thingName, 'attributes': dict(self.things[thingName]['attributes'])}

    def list_thing_principals(self, *, thingName, nextToken=None):
        self._rec('list_thing_principals', thingName=thingName, nextToken=nextToken)
        if thingName not in self.things:
            raise _err('ResourceNotFoundException', 'ListThingPrincipals')
        return self._page(self.things[thingName]['principals'], nextToken, self.page_size,
                          'principals', 'nextToken')

    def list_principal_things(self, *, principal, nextToken=None):
        self._rec('list_principal_things', principal=principal, nextToken=nextToken)
        if principal not in self.certs:
            raise _err('ResourceNotFoundException', 'ListPrincipalThings')
        names = sorted(n for n, t in self.things.items() if principal in t['principals'])
        return self._page(names, nextToken, self.page_size, 'things', 'nextToken')

    def list_attached_policies(self, *, target, marker=None):
        self._rec('list_attached_policies', target=target, marker=marker)
        if target not in self.certs:
            raise _err('ResourceNotFoundException', 'ListAttachedPolicies')
        page = self._page(self.certs[target]['policies'], marker, self.page_size,
                          'policies', 'nextMarker')
        page['policies'] = [{'policyName': p} for p in page['policies']]
        return page

    def detach_thing_principal(self, *, thingName, principal):
        self._rec('detach_thing_principal', thingName=thingName, principal=principal)
        t = self.things.get(thingName)
        if t is None or principal not in t['principals']:
            raise _err('ResourceNotFoundException', 'DetachThingPrincipal')
        t['principals'].remove(principal)

    def detach_policy(self, *, policyName, target):
        self._rec('detach_policy', policyName=policyName, target=target)
        c = self.certs.get(target)
        if c is None or policyName not in c['policies']:
            raise _err('ResourceNotFoundException', 'DetachPolicy')
        c['policies'].remove(policyName)

    def update_certificate(self, *, certificateId, newStatus):
        self._rec('update_certificate', certificateId=certificateId, newStatus=newStatus)
        arn = _cert_arn(certificateId)
        if arn not in self.certs:
            raise _err('ResourceNotFoundException', 'UpdateCertificate')
        self.certs[arn]['status'] = newStatus

    def delete_certificate(self, *, certificateId, forceDelete=False):
        self._rec('delete_certificate', certificateId=certificateId, forceDelete=forceDelete)
        arn = _cert_arn(certificateId)
        c = self.certs.get(arn)
        if c is None:
            raise _err('ResourceNotFoundException', 'DeleteCertificate')
        if c['status'] == 'ACTIVE':
            raise _err('CertificateStateException', 'DeleteCertificate')
        if c['policies'] or any(arn in t['principals'] for t in self.things.values()):
            raise _err('DeleteConflictException', 'DeleteCertificate')
        del self.certs[arn]

    def delete_thing(self, *, thingName):
        self._rec('delete_thing', thingName=thingName)
        t = self.things.get(thingName)
        if t is None:
            raise _err('ResourceNotFoundException', 'DeleteThing')
        if t['principals']:
            raise _err('InvalidRequestException', 'DeleteThing')
        del self.things[thingName]

    def ops(self):
        return [op for op, _ in self.calls]

    def writes(self):
        return [c for c in self.calls if c[0].startswith(('detach', 'update', 'delete'))]


class FakeSm:
    def __init__(self):
        self.secrets = set()
        self.calls = []
        self.fail_once = None

    def delete_secret(self, *, SecretId, ForceDeleteWithoutRecovery=False, RecoveryWindowInDays=None):
        self.calls.append(('delete_secret', {'SecretId': SecretId,
                                             'ForceDeleteWithoutRecovery': ForceDeleteWithoutRecovery}))
        if self.fail_once:
            code, self.fail_once = self.fail_once, None
            raise _err(code, 'DeleteSecret')
        if SecretId not in self.secrets:
            raise _err('ResourceNotFoundException', 'DeleteSecret')
        self.secrets.discard(SecretId)


class FakeCertTable:
    """Keyed by vehicleId only; any other key fails as DynamoDB fails it."""

    def __init__(self):
        self.rows = {}
        self.calls = []

    @staticmethod
    def _check_key(Key):
        if set(Key) != {'vehicleId'}:
            raise _err('ValidationException', 'GetItem')

    def get_item(self, *, Key, ConsistentRead=False):
        self.calls.append(('get_item', Key))
        self._check_key(Key)
        row = self.rows.get(Key['vehicleId'])
        return {'Item': dict(row)} if row else {}

    def delete_item(self, *, Key):
        self.calls.append(('delete_item', Key))
        self._check_key(Key)
        self.rows.pop(Key['vehicleId'], None)


VEHICLES = {
    VID: {'vehicleId': VID, 'vin': VIN, 'fleetId': 'FLEET-A'},
    OTHER_VID: {'vehicleId': OTHER_VID, 'vin': OTHER_VIN, 'fleetId': 'FLEET-B'},
}


class World:
    """The tables, IoT registry and secrets one test runs against."""

    def __init__(self):
        self.vehicles = MagicMock(name='vehicles')
        self.vehicles.get_item.side_effect = lambda Key: (
            {'Item': dict(VEHICLES[Key['vehicleId']])} if Key['vehicleId'] in VEHICLES else {}
        )
        self.trips = MagicMock(name='trips')
        self.trips.query.return_value = {'Items': [{'tripId': 'T-1'}]}
        self.safety = MagicMock(name='safety')
        self.safety.query.return_value = {'Items': []}
        self.maint = MagicMock(name='maint')
        self.maint.query.return_value = {'Items': []}
        self.certs = FakeCertTable()
        self.iot = FakeIot()
        self.sm = FakeSm()
        self.client_factory_calls = 0
        self._by_name = {
            ENV['VEHICLES_TABLE_NAME']: self.vehicles,
            ENV['TRIPS_TABLE_NAME']: self.trips,
            ENV['SAFETY_EVENTS_TABLE_NAME']: self.safety,
            ENV['MAINTENANCE_ALERTS_TABLE_NAME']: self.maint,
            ENV['VEHICLE_CERTIFICATES_TABLE_NAME']: self.certs,
        }

    def standard_vehicle(self):
        """VEH-A-1 as the create path leaves it: thing, one cert with the scoped
        policy, a secret and a metadata-only row."""
        self.iot.add_cert(C1)
        self.iot.add_thing(VIN, VID, [C1])
        self.sm.secrets.add(SECRET)
        self.certs.rows[VID] = {'vehicleId': VID, 'vin': VIN, 'thingName': VIN,
                                'certificateId': C1.rsplit('/', 1)[-1], 'certificateArn': C1,
                                'certSecretArn': 'arn:aws:secretsmanager:...:' + SECRET}
        return self

    def dynamo(self):
        d = MagicMock()
        d.Table.side_effect = lambda name: self._by_name.get(name, MagicMock(name=f'other:{name}'))
        return d

    def clients(self):
        self.client_factory_calls += 1
        return self.iot, self.sm

    def delete(self, claims=OPERATOR_A, vehicle_id=VID):
        event = {
            'httpMethod': 'DELETE', 'path': f'/api/v1/vehicles/{vehicle_id}', 'body': None,
            'requestContext': {'authorizer': {'claims': claims}},
            'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
        }
        with patch.dict(os.environ, ENV), \
                patch.object(index, 'dynamodb', self.dynamo()), \
                patch.object(index, '_credential_clients', self.clients), \
                patch.object(vehicle_iot_teardown, '_RETRY_DELAY_SECONDS', 0):
            resp = index.handler(event, {})
        return resp['statusCode'], json.loads(resp['body'])

    def vehicle_left_in_place(self, tc):
        self.vehicles.delete_item.assert_not_called()
        self.trips.query.assert_not_called()
        self.trips.delete_item.assert_not_called()
        self.safety.query.assert_not_called()
        self.maint.query.assert_not_called()


class TestEachResourceIsRemoved(unittest.TestCase):
    def test_certificate_is_deactivated_then_deleted(self):
        w = World().standard_vehicle()
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertNotIn(C1, w.iot.certs)
        cid = C1.rsplit('/', 1)[-1]
        ops = w.iot.ops()
        self.assertIn(('update_certificate', {'certificateId': cid, 'newStatus': 'INACTIVE'}), w.iot.calls)
        self.assertLess(ops.index('update_certificate'), ops.index('delete_certificate'))

    def test_thing_is_deleted(self):
        w = World().standard_vehicle()
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertNotIn(VIN, w.iot.things)

    def test_secret_is_force_deleted(self):
        w = World().standard_vehicle()
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertNotIn(SECRET, w.sm.secrets)
        self.assertEqual(w.sm.calls, [('delete_secret', {'SecretId': SECRET,
                                                         'ForceDeleteWithoutRecovery': True})])

    def test_certificate_row_is_deleted_by_vehicle_id(self):
        w = World().standard_vehicle()
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertNotIn(VID, w.certs.rows)
        self.assertIn(('delete_item', {'vehicleId': VID}), w.certs.calls)

    def test_vehicle_row_and_cascade_still_run(self):
        w = World().standard_vehicle()
        status, _ = w.delete()
        self.assertEqual(status, 200)
        w.vehicles.delete_item.assert_called_once_with(Key={'vehicleId': VID})
        w.trips.delete_item.assert_called_once_with(Key={'tripId': 'T-1'})

    def test_credentials_go_before_any_other_delete(self):
        w = World().standard_vehicle()
        order = []
        w.trips.query.side_effect = lambda **kw: (order.append('trips'), {'Items': []})[1]
        w.vehicles.delete_item.side_effect = lambda **kw: order.append('vehicle')
        real = w.iot.delete_certificate

        def _del(**kw):
            order.append('cert')
            return real(**kw)
        w.iot.delete_certificate = _del
        status, _ = w.delete()
        self.assertEqual(status, 200)
        self.assertEqual(order, ['cert', 'trips', 'vehicle'])

    def test_only_status_ever_set_is_inactive(self):
        w = World().standard_vehicle()
        w.iot.add_cert(C0)
        w.iot.things[VIN]['principals'].append(C0)
        w.delete()
        statuses = {kw['newStatus'] for op, kw in w.iot.calls if op == 'update_certificate'}
        self.assertEqual(statuses, {'INACTIVE'})


class TestWhichCertificates(unittest.TestCase):
    def test_superseded_certificate_on_the_thing_is_removed_too(self):
        w = World().standard_vehicle()
        w.iot.add_cert(C0)
        w.iot.things[VIN]['principals'].insert(0, C0)
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertNotIn(C0, w.iot.certs)
        self.assertNotIn(C1, w.iot.certs)

    def test_row_certificate_on_no_thing_is_removed(self):
        # An orphan from an earlier mint: recorded in the row, attached nowhere.
        w = World().standard_vehicle()
        w.iot.things[VIN]['principals'] = []
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertNotIn(C1, w.iot.certs)
        self.assertNotIn(VIN, w.iot.things)

    def test_thing_principals_and_policies_are_paged(self):
        w = World().standard_vehicle()
        w.iot.add_cert(C0, policies=('P-1', 'P-2', 'P-3'))
        w.iot.things[VIN]['principals'].insert(0, C0)
        w.iot.page_size = 1
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertEqual(w.iot.certs, {})
        self.assertEqual(w.iot.things, {})

    def test_no_row_and_no_thing_still_deletes_the_vehicle(self):
        w = World()  # cloud-telemetry vehicle: nothing was ever minted
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertEqual(w.iot.writes(), [])
        w.vehicles.delete_item.assert_called_once_with(Key={'vehicleId': VID})

    def test_thing_found_by_vin_when_there_is_no_row(self):
        w = World()
        w.iot.add_cert(C1)
        w.iot.add_thing(VIN, VID, [C1])
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertEqual(w.iot.certs, {})
        self.assertEqual(w.iot.things, {})


class TestRefusals(unittest.TestCase):
    def _assert_untouched(self, w):
        self.assertEqual(w.iot.writes(), [])
        self.assertEqual(w.sm.calls, [])
        self.assertNotIn(('delete_item', {'vehicleId': VID}), w.certs.calls)
        w.vehicle_left_in_place(self)

    def test_thing_owned_by_another_vehicle_holding_the_row_cert_is_refused(self):
        w = World().standard_vehicle()
        w.iot.things[VIN]['attributes'] = {'vehicleId': OTHER_VID}
        status, body = w.delete()
        self.assertEqual(status, 409, body)
        self.assertEqual(body['reason'], 'credentials_not_owned')
        self.assertEqual(w.iot.certs[C1]['status'], 'ACTIVE')
        self._assert_untouched(w)

    def test_thing_without_vehicle_id_attribute_is_not_this_vehicles(self):
        w = World().standard_vehicle()
        w.iot.things[VIN]['attributes'] = {}
        status, body = w.delete()
        self.assertEqual(status, 409, body)
        # Its own reason and remedy, not "shares a certificate".
        self.assertEqual(body['reason'], 'thing_not_bound_to_vehicle')
        self.assertIn('migrate_iot_vin_binding.py', body['error'])
        self._assert_untouched(w)

    def test_unbound_thing_without_a_row_is_refused_too(self):
        # Review cycle 2, S2: without a row the delete answered 200 and left the
        # thing's ACTIVE certificate in place.
        w = World().standard_vehicle()
        w.iot.things[VIN]['attributes'] = {}
        del w.certs.rows[VID]
        status, body = w.delete()
        self.assertEqual(status, 409, body)
        self.assertEqual(body['reason'], 'thing_not_bound_to_vehicle')
        self.assertEqual(w.iot.certs[C1]['status'], 'ACTIVE')
        self._assert_untouched(w)

    def test_unbound_thing_whose_certificate_is_also_on_another_vehicle_is_not_owned(self):
        # Review cycle 2, S1: binding the thing wouldn't make this delete safe, so
        # the answer is "shared", not "bind it and retry".
        w = World().standard_vehicle()
        w.iot.things[VIN]['attributes'] = {}
        w.iot.add_thing(OTHER_VIN, OTHER_VID, [C1])
        status, body = w.delete()
        self.assertEqual(status, 409, body)
        self.assertEqual(body['reason'], 'credentials_not_owned')
        self.assertEqual(w.iot.certs[C1]['status'], 'ACTIVE')
        self._assert_untouched(w)

    def test_unbound_thing_with_the_row_cert_elsewhere_is_not_owned(self):
        # Review cycle 3, S1: the thing holds C0; the row's C1 is on another vehicle's
        # thing. "Bind and retry" would only lead to a second refusal.
        w = World().standard_vehicle()
        w.iot.add_cert(C0)
        w.iot.things[VIN] = {'attributes': {}, 'principals': [C0]}
        w.iot.add_thing(OTHER_VIN, OTHER_VID, [C1])
        status, body = w.delete()
        self.assertEqual(status, 409, body)
        self.assertEqual(body['reason'], 'credentials_not_owned')
        self._assert_untouched(w)

    def test_unbound_thing_holding_only_a_non_certificate_principal_does_not_block(self):
        # Review cycle 3, S2: only certificates count as "holding credentials".
        w = World().standard_vehicle()
        w.iot.things[VIN] = {'attributes': {}, 'principals': [f'arn:aws:iam::{ACCT}:role/some-role']}
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertNotIn(C1, w.iot.certs)
        self.assertIn(VIN, w.iot.things)

    def test_unbound_thing_with_no_certificates_does_not_block_the_delete(self):
        w = World().standard_vehicle()
        w.iot.things[VIN] = {'attributes': {}, 'principals': []}
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertNotIn(C1, w.iot.certs)  # the row's certificate, on no thing, is removed
        self.assertIn(VIN, w.iot.things)  # not this vehicle's to delete

    def test_refusal_on_a_later_cert_changes_no_earlier_cert(self):
        # Review W1: two certificates; the one that sorts first (C0, superseded,
        # owned) is fine, the row's (C1) is also on another vehicle's thing. The
        # refusal must come before ANY change, not after C0 is torn down.
        w = World().standard_vehicle()
        w.iot.add_cert(C0)
        w.iot.things[VIN]['principals'].insert(0, C0)
        w.iot.add_thing(OTHER_VIN, OTHER_VID, [C1])
        self.assertLess(C0, C1)  # the premise: C0 is processed first
        status, body = w.delete()
        self.assertEqual(status, 409, body)
        self.assertEqual(body['reason'], 'credentials_not_owned')
        self.assertEqual(w.iot.certs[C0]['status'], 'ACTIVE')
        self.assertIn(C0, w.iot.things[VIN]['principals'])
        self._assert_untouched(w)

    def test_thing_with_a_non_certificate_principal_is_refused_up_front(self):
        # Review S2: such a principal would make delete_thing fail after the
        # certificates were already deleted, leaving the vehicle undeletable.
        w = World().standard_vehicle()
        w.iot.things[VIN]['principals'].append(f'arn:aws:iam::{ACCT}:role/some-role')
        status, body = w.delete()
        self.assertEqual(status, 409, body)
        self.assertEqual(body['reason'], 'thing_has_other_principals')
        self.assertEqual(w.iot.certs[C1]['status'], 'ACTIVE')
        self._assert_untouched(w)

    def test_certificate_also_on_another_thing_is_refused(self):
        w = World().standard_vehicle()
        w.iot.add_thing(OTHER_VIN, OTHER_VID, [C1])
        status, body = w.delete()
        self.assertEqual(status, 409, body)
        self.assertEqual(w.iot.certs[C1]['status'], 'ACTIVE')
        self.assertIn(VIN, w.iot.things)
        self._assert_untouched(w)

    def test_another_vehicles_thing_is_left_alone_when_no_cert_is_shared(self):
        w = World().standard_vehicle()
        w.iot.things[VIN] = {'attributes': {'vehicleId': OTHER_VID}, 'principals': [CX]}
        w.iot.add_cert(CX)
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertNotIn(C1, w.iot.certs)
        self.assertIn(VIN, w.iot.things)
        self.assertEqual(w.iot.certs[CX]['status'], 'ACTIVE')

    def test_scope_denial_makes_no_credential_call(self):
        w = World().standard_vehicle()
        status, _ = w.delete(OPERATOR_A, OTHER_VID)
        self.assertEqual(status, 403)
        self.assertEqual(w.client_factory_calls, 0)
        self.assertEqual(w.iot.calls, [])
        self.assertEqual(w.certs.calls, [])

    def test_viewer_makes_no_credential_call(self):
        w = World().standard_vehicle()
        status, _ = w.delete(VIEWER)
        self.assertEqual(status, 403)
        self.assertEqual(w.client_factory_calls, 0)
        self.assertEqual(w.iot.calls, [])


class TestFailureAndRetry(unittest.TestCase):
    def test_iot_failure_leaves_the_vehicle_in_place(self):
        w = World().standard_vehicle()
        w.iot.fail_once['update_certificate'] = 'AccessDeniedException'
        status, body = w.delete()
        self.assertEqual(status, 502, body)
        self.assertEqual(body['reason'], 'credential_removal_failed')
        w.vehicle_left_in_place(self)
        self.assertIn(VID, w.certs.rows)
        self.assertIn(SECRET, w.sm.secrets)

    def test_secret_failure_leaves_the_vehicle_and_row_in_place(self):
        w = World().standard_vehicle()
        w.sm.fail_once = 'AccessDeniedException'
        status, _ = w.delete()
        self.assertEqual(status, 502)
        w.vehicle_left_in_place(self)
        self.assertIn(VID, w.certs.rows)

    def test_retry_after_a_partial_failure_finishes_the_job(self):
        w = World().standard_vehicle()
        w.iot.fail_once['delete_thing'] = 'ThrottlingException'
        self.assertEqual(w.delete()[0], 502)
        self.assertNotIn(C1, w.iot.certs)  # first attempt got this far
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertEqual(w.iot.things, {})
        self.assertNotIn(SECRET, w.sm.secrets)
        self.assertNotIn(VID, w.certs.rows)

    def test_delete_conflict_after_detach_is_retried(self):
        w = World().standard_vehicle()
        w.iot.conflicts['delete_certificate'] = 2
        status, body = w.delete()
        self.assertEqual(status, 200, body)
        self.assertNotIn(C1, w.iot.certs)

    def test_persistent_conflict_gives_up_with_502(self):
        w = World().standard_vehicle()
        w.iot.conflicts['delete_certificate'] = 100
        status, _ = w.delete()
        self.assertEqual(status, 502)
        attempts = w.iot.ops().count('delete_certificate')
        self.assertEqual(attempts, vehicle_iot_teardown._RETRY_ATTEMPTS)
        w.vehicle_left_in_place(self)


if __name__ == '__main__':
    unittest.main()
