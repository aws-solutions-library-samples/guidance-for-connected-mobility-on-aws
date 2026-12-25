#!/usr/bin/env python3
"""PUT /api/v1/drivers/{id} assignment rules that bound which car a driver can command
(issues/2026-12-15-remote-command-authz-gaps/ gaps 2 and 4).

The commands Lambda authorizes a driver's remote commands on the driver row's
``assignedVehicleId`` alone, so this route bounds which car a driver can be given. It doesn't bound
an assignment that outlives its reason (car later unenrolled or moved); see the issue's decisions.md.

Gap 2: a driver could self-assign a car in no fleet (the fleet-match check needed BOTH sides to
carry a fleetId). Now a driver-self caller may claim only a vehicle ENROLLED in their own fleet.

Security review c1 W1: a scoped operator could move a driver into another fleet and hand them that
fleet's car (or a car in no fleet). Now ``fleetId`` must be in the operator's fleets and the car must be
in one of them.

Gap 4: displacing the car's previous driver was one unpaginated filtered Scan; a scan error read as
"no holders"; a failed displacement was skipped; the new assignment was written regardless. Now
every page of ``assignedVehicleId-index`` is read and any failure aborts with 503 before the new
assignment is written.

DynamoDB is a dict-backed fake patched onto ``index.dynamodb``; the assertions read its rows.

Mutants (issues/2026-12-15-remote-command-authz-gaps/mutants.py):
  M2   driver enrollment check disabled          -> DriverSelfAssignTest refusals fail
  M4a  prior-holder lookup reads page 1 only     -> test_holder_on_second_page_is_displaced fails
  M4b  lookup error swallowed as "no holders"    -> test_lookup_error_aborts_without_assigning fails
  M4c  failed displacement skipped               -> test_displacement_error_aborts_without_assigning fails
  M4d  displacement unconditional                -> the two stale-index-hit tests fail
  M5a  operator fleetId move unchecked            -> ScopedOperatorAssignTest foreign-fleet tests fail
  M5b  operator car scope unchecked               -> ScopedOperatorAssignTest car tests fail

Run from ``modules/cms_ui/source/handlers/main_api/``::

    python3 -m pytest test_driver_assign_authz.py -v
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
os.environ['DRIVERS_TABLE_NAME'] = 'test-drivers'
os.environ['VEHICLES_TABLE_NAME'] = 'test-vehicles'
os.environ['FLEET_ENROLLMENT_TABLE_NAME'] = 'test-fleet-enrollment'
for _var in ('SAFETY_EVENTS_TABLE_NAME', 'FLEETS_TABLE_NAME', 'DASHBOARD_METRICS_CACHE_TABLE',
             'SERVICE_HISTORY_TABLE_NAME'):
    os.environ.setdefault(_var, f'test-{_var.lower()}')
os.environ.pop('VSA_USER_POOL_ID', None)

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

DRIVER = 'DRV-SELF-1'
FLEET = 'FLEET-A'
CAR_IN_FLEET = 'VEH-IN-A'
CAR_OTHER_FLEET = 'VEH-IN-B'
CAR_NO_FLEET = 'VEH-NOFLEET'
CAR_ROW_SAYS_A_NOT_ENROLLED = 'VEH-ROW-A'


class _FakeTable:
    def __init__(self, name, key_names, db):
        self.name, self.key_names, self.db = name, key_names, db
        self.rows = {}
        self.queries = []
        self.query_pages = None   # list of pages for the assignedVehicleId-index
        self.query_error = None
        self.update_error_for = set()
        self.updates = []

    def _k(self, key):
        return tuple(key[k] for k in self.key_names)

    def put(self, item):
        self.rows[self._k(item)] = dict(item)

    def get_item(self, Key, **_kw):
        row = self.rows.get(self._k(Key))
        return {'Item': dict(row)} if row else {}

    def query(self, **kw):
        self.queries.append(kw)
        if self.query_error:
            raise self.query_error
        assert kw['IndexName'] == 'assignedVehicleId-index', kw
        assert kw['KeyConditionExpression'] == ('eq', 'assignedVehicleId', self.db.assigning), kw
        pages = self.query_pages
        if pages is None:  # derive from rows: one page
            vid = self.db.assigning
            pages = [[{'driverId': r['driverId']} for r in self.rows.values()
                      if r.get('assignedVehicleId') == vid]]
        i = kw.get('ExclusiveStartKey', {}).get('page', 0)
        out = {'Items': pages[i]}
        if i + 1 < len(pages):
            out['LastEvaluatedKey'] = {'page': i + 1}
        return out

    def scan(self, **_kw):
        raise AssertionError('prior-holder lookup must not Scan the drivers table')

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues=None, **kw):
        did = Key.get('driverId')
        self.updates.append((did, UpdateExpression, ExpressionAttributeValues))
        if did in self.update_error_for:
            raise RuntimeError('throttle')
        cond = kw.get('ConditionExpression')
        if cond is not None:
            assert cond == 'assignedVehicleId = :v', cond
            current = self.rows.get(self._k(Key))
            if not current or current.get('assignedVehicleId') != (ExpressionAttributeValues or {}).get(':v'):
                err = Exception('ConditionalCheckFailedException')
                err.response = {'Error': {'Code': 'ConditionalCheckFailedException'}}
                raise err
        row = self.rows.setdefault(self._k(Key), dict(Key))
        old = dict(row)
        if 'REMOVE assignedVehicleId' in UpdateExpression:
            row.pop('assignedVehicleId', None)
        vals = ExpressionAttributeValues or {}
        if ':assigned_vehicle_id' in vals:
            row['assignedVehicleId'] = vals[':assigned_vehicle_id']
        if ':fleet_id' in vals:
            row['fleetId'] = vals[':fleet_id']
        return {'Attributes': old if kw.get('ReturnValues') == 'ALL_OLD' else dict(row)}


class _FakeDdb:
    def __init__(self):
        self.assigning = None
        self.tables = {
            'test-drivers': _FakeTable('test-drivers', ['driverId'], self),
            'test-vehicles': _FakeTable('test-vehicles', ['vehicleId'], self),
            'test-fleet-enrollment': _FakeTable('test-fleet-enrollment', ['PK', 'SK'], self),
        }

    def Table(self, name):  # noqa: N802
        if name not in self.tables:
            self.tables[name] = _FakeTable(name or '<unset>', ['id'], self)
        return self.tables[name]


def _event(path, claims, body):
    return {
        'httpMethod': 'PUT', 'path': path, 'body': json.dumps(body),
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': None, 'pathParameters': None, 'headers': {},
    }


def _driver_claims():
    return {'email': 'd@example.com', 'custom:driverId': DRIVER}


def _admin_claims():
    return {'email': 'a@example.com', 'cognito:groups': 'platform-admin'}


class _FakeKey:
    """Stand-in for boto3.dynamodb.conditions.Key so the fake query can read the condition."""

    def __init__(self, name):
        self.name = name

    def eq(self, value):
        return ('eq', self.name, value)


def _fake_conditions_modules():
    import types
    pkg = types.ModuleType('boto3.dynamodb')
    pkg.__path__ = []
    cond = types.ModuleType('boto3.dynamodb.conditions')
    cond.Key = _FakeKey
    cond.Attr = MagicMock()
    pkg.conditions = cond
    return {'boto3.dynamodb': pkg, 'boto3.dynamodb.conditions': cond}


class _Base(unittest.TestCase):
    def setUp(self):
        mods = patch.dict(sys.modules, _fake_conditions_modules())
        mods.start()
        self.addCleanup(mods.stop)
        self.db = _FakeDdb()
        d, v, e = (self.db.tables[n] for n in ('test-drivers', 'test-vehicles', 'test-fleet-enrollment'))
        d.put({'driverId': DRIVER, 'fleetId': FLEET, 'status': 'active', 'email': 'd@example.com'})
        v.put({'vehicleId': CAR_IN_FLEET, 'fleetId': FLEET})
        v.put({'vehicleId': CAR_OTHER_FLEET, 'fleetId': 'FLEET-B'})
        v.put({'vehicleId': CAR_NO_FLEET})
        v.put({'vehicleId': CAR_ROW_SAYS_A_NOT_ENROLLED, 'fleetId': FLEET})
        e.put({'PK': f'FLEET#{FLEET}', 'SK': f'VEHICLE#{CAR_IN_FLEET}'})
        e.put({'PK': 'FLEET#FLEET-B', 'SK': f'VEHICLE#{CAR_OTHER_FLEET}'})
        self.drivers = d
        p = patch.object(index, 'dynamodb', self.db)
        p.start()
        self.addCleanup(p.stop)

    def put(self, vid, claims, driver=DRIVER):
        self.db.assigning = vid
        return index.handler(_event(f'/api/v1/drivers/{driver}', claims, {'assignedVehicleId': vid}), {})

    def assigned(self, did=DRIVER):
        return self.drivers.rows[(did,)].get('assignedVehicleId')


class DriverSelfAssignTest(_Base):
    def test_driver_may_claim_car_enrolled_in_own_fleet(self):
        resp = self.put(CAR_IN_FLEET, _driver_claims())
        self.assertEqual(resp['statusCode'], 200, resp)
        self.assertEqual(self.assigned(), CAR_IN_FLEET)

    def test_driver_may_not_claim_car_in_no_fleet(self):
        resp = self.put(CAR_NO_FLEET, _driver_claims())
        self.assertEqual(resp['statusCode'], 403, resp)
        self.assertIn('own fleet', resp['body'])
        self.assertIsNone(self.assigned())

    def test_driver_may_not_claim_car_whose_row_says_fleet_but_is_not_enrolled(self):
        resp = self.put(CAR_ROW_SAYS_A_NOT_ENROLLED, _driver_claims())
        self.assertEqual(resp['statusCode'], 403, resp)
        self.assertIsNone(self.assigned())

    def test_driver_may_not_claim_car_in_another_fleet(self):
        resp = self.put(CAR_OTHER_FLEET, _driver_claims())
        self.assertIn(resp['statusCode'], (400, 403), resp)
        self.assertIsNone(self.assigned())

    def test_refused_claim_displaces_nobody(self):
        self.drivers.put({'driverId': 'DRV-HOLDER', 'assignedVehicleId': CAR_NO_FLEET})
        self.put(CAR_NO_FLEET, _driver_claims())
        self.assertEqual(self.assigned('DRV-HOLDER'), CAR_NO_FLEET)

    def test_enrollment_read_error_refuses(self):
        def boom(**_kw):
            raise RuntimeError('throttled')
        self.db.tables['test-fleet-enrollment'].get_item = boom
        resp = self.put(CAR_IN_FLEET, _driver_claims())
        self.assertGreaterEqual(resp['statusCode'], 500, resp)
        self.assertIsNone(self.assigned())

    def test_admin_may_still_assign_fleetless_car(self):
        """Control: operators keep their assignment rules (gap 2 is driver-self only)."""
        resp = self.put(CAR_NO_FLEET, _admin_claims())
        self.assertEqual(resp['statusCode'], 200, resp)
        self.assertEqual(self.assigned(), CAR_NO_FLEET)


def _operator_claims(fleets=FLEET):
    return {'email': 'op@example.com', 'cognito:groups': 'fleet-operator', 'custom:fleetIds': fleets}


class ScopedOperatorAssignTest(_Base):
    """Security review c1 W1: a scoped operator assigns only within their own fleets."""

    def put_body(self, body, claims):
        self.db.assigning = body.get('assignedVehicleId')
        return index.handler(_event(f'/api/v1/drivers/{DRIVER}', claims, body), {})

    def test_operator_assigns_car_in_own_fleet(self):
        resp = self.put(CAR_IN_FLEET, _operator_claims())
        self.assertEqual(resp['statusCode'], 200, resp)
        self.assertEqual(self.assigned(), CAR_IN_FLEET)

    def test_operator_may_not_move_driver_to_foreign_fleet_with_its_car(self):
        resp = self.put_body({'fleetId': 'FLEET-B', 'assignedVehicleId': CAR_OTHER_FLEET}, _operator_claims())
        self.assertEqual(resp['statusCode'], 403, resp)
        self.assertIsNone(self.assigned())
        self.assertEqual(self.drivers.rows[(DRIVER,)]['fleetId'], FLEET)

    def test_operator_may_not_move_driver_to_foreign_fleet_alone(self):
        resp = self.put_body({'fleetId': 'FLEET-B'}, _operator_claims())
        self.assertEqual(resp['statusCode'], 403, resp)

    def test_operator_may_not_assign_fleetless_car(self):
        resp = self.put(CAR_NO_FLEET, _operator_claims())
        self.assertEqual(resp['statusCode'], 403, resp)
        self.assertIsNone(self.assigned())

    def test_operator_may_not_assign_car_of_other_fleet(self):
        resp = self.put(CAR_OTHER_FLEET, _operator_claims())
        self.assertEqual(resp['statusCode'], 403, resp)
        self.assertIsNone(self.assigned())

    def test_operator_edit_form_resending_current_fleet_is_not_a_move(self):
        """The web UI's edit form resends fleetId with every save ('' for a fleetless driver)."""
        self.drivers.put({'driverId': 'DRV-NOFLEET', 'status': 'active'})
        resp = index.handler(_event('/api/v1/drivers/DRV-NOFLEET', _operator_claims(),
                                    {'entry': {'firstName': 'Ana', 'fleetId': ''}}), {})
        self.assertEqual(resp['statusCode'], 200, resp)
        resp = index.handler(_event(f'/api/v1/drivers/{DRIVER}', _operator_claims(),
                                    {'entry': {'firstName': 'Bo', 'fleetId': FLEET}}), {})
        self.assertEqual(resp['statusCode'], 200, resp)

    def test_operator_may_move_driver_between_own_fleets(self):
        resp = self.put_body({'fleetId': 'FLEET-A2'}, _operator_claims(f'{FLEET},FLEET-A2'))
        self.assertEqual(resp['statusCode'], 200, resp)
        self.assertEqual(self.drivers.rows[(DRIVER,)].get('fleetId'), 'FLEET-A2')

    def test_operator_may_not_make_in_fleet_driver_fleetless(self):
        resp = self.put_body({'fleetId': ''}, _operator_claims())
        self.assertEqual(resp['statusCode'], 403, resp)
        self.assertEqual(self.drivers.rows[(DRIVER,)].get('fleetId'), FLEET)

    def test_operator_unknown_and_foreign_car_look_the_same(self):
        unknown = self.put('VEH-DOES-NOT-EXIST', _operator_claims())
        foreign = self.put(CAR_OTHER_FLEET, _operator_claims())
        self.assertEqual((unknown['statusCode'], unknown['body']), (foreign['statusCode'], foreign['body']))
        self.assertEqual(unknown['statusCode'], 403)

    def test_admin_unknown_car_still_400(self):
        self.assertEqual(self.put('VEH-DOES-NOT-EXIST', _admin_claims())['statusCode'], 400)

    def test_admin_may_move_driver_across_fleets(self):
        resp = self.put_body({'fleetId': 'FLEET-B', 'assignedVehicleId': CAR_OTHER_FLEET}, _admin_claims())
        self.assertEqual(resp['statusCode'], 200, resp)
        self.assertEqual(self.assigned(), CAR_OTHER_FLEET)


class DriverOracleTest(_Base):
    def test_unknown_vehicle_and_foreign_vehicle_look_the_same_to_a_driver(self):
        unknown = self.put('VEH-DOES-NOT-EXIST', _driver_claims())
        foreign = self.put(CAR_NO_FLEET, _driver_claims())
        self.assertEqual(unknown['statusCode'], 403, unknown)
        self.assertEqual((unknown['statusCode'], unknown['body']), (foreign['statusCode'], foreign['body']))


class DisplacementTest(_Base):
    def test_previous_holder_displaced(self):
        self.drivers.put({'driverId': 'DRV-OLD', 'assignedVehicleId': CAR_IN_FLEET})
        resp = self.put(CAR_IN_FLEET, _admin_claims())
        self.assertEqual(resp['statusCode'], 200, resp)
        self.assertIsNone(self.assigned('DRV-OLD'))
        self.assertEqual(self.assigned(), CAR_IN_FLEET)

    def test_holder_on_second_page_is_displaced(self):
        for did in ('DRV-P1', 'DRV-P2'):
            self.drivers.put({'driverId': did, 'assignedVehicleId': CAR_IN_FLEET})
        self.drivers.query_pages = [[{'driverId': 'DRV-P1'}], [], [{'driverId': 'DRV-P2'}]]
        resp = self.put(CAR_IN_FLEET, _admin_claims())
        self.assertEqual(resp['statusCode'], 200, resp)
        self.assertIsNone(self.assigned('DRV-P1'))
        self.assertIsNone(self.assigned('DRV-P2'), 'holder on page 3 must be displaced')
        self.assertEqual(len(self.drivers.queries), 3)

    def test_lookup_error_aborts_without_assigning(self):
        self.drivers.query_error = RuntimeError('throttled')
        resp = self.put(CAR_IN_FLEET, _admin_claims())
        self.assertEqual(resp['statusCode'], 503, resp)
        self.assertIsNone(self.assigned())

    def test_displacement_error_aborts_without_assigning(self):
        self.drivers.put({'driverId': 'DRV-STUCK', 'assignedVehicleId': CAR_IN_FLEET})
        self.drivers.update_error_for = {'DRV-STUCK'}
        resp = self.put(CAR_IN_FLEET, _admin_claims())
        self.assertEqual(resp['statusCode'], 503, resp)
        self.assertIsNone(self.assigned(), 'new assignment must not be written')

    def test_stale_index_hit_leaves_newer_assignment_alone(self):
        """The index still lists DRV-MOVED for this car, but its row now holds another car."""
        self.drivers.put({'driverId': 'DRV-MOVED', 'assignedVehicleId': CAR_OTHER_FLEET})
        self.drivers.query_pages = [[{'driverId': 'DRV-MOVED'}]]
        resp = self.put(CAR_IN_FLEET, _admin_claims())
        self.assertEqual(resp['statusCode'], 200, resp)
        self.assertEqual(self.assigned('DRV-MOVED'), CAR_OTHER_FLEET)
        self.assertEqual(self.assigned(), CAR_IN_FLEET)

    def test_stale_index_hit_for_deleted_driver_creates_no_row(self):
        self.drivers.query_pages = [[{'driverId': 'DRV-GONE'}]]
        resp = self.put(CAR_IN_FLEET, _admin_claims())
        self.assertEqual(resp['statusCode'], 200, resp)
        self.assertNotIn(('DRV-GONE',), self.drivers.rows)

    def test_self_reassign_does_not_displace_self(self):
        self.drivers.rows[(DRIVER,)]['assignedVehicleId'] = CAR_IN_FLEET
        resp = self.put(CAR_IN_FLEET, _driver_claims())
        self.assertEqual(resp['statusCode'], 200, resp)
        self.assertEqual(self.assigned(), CAR_IN_FLEET)
        self.assertNotIn(DRIVER, [u[0] for u in self.drivers.updates if 'REMOVE' in u[1]])

    def test_unassign_runs_no_lookup(self):
        index.handler(_event(f'/api/v1/drivers/{DRIVER}', _driver_claims(), {'assignedVehicleId': ''}), {})
        self.assertEqual(self.drivers.queries, [])


if __name__ == '__main__':
    unittest.main()
