# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for guards and readers added in B3 stage of task 5.2.

Covers (spec group5-notes.md § "Build brief for 5.2's runner (stage B3)", items 1–2):
  * check_apply_guards   — refuses wrong stage, non-12-digit account, account mismatch
  * install_dry_run_guard — refuses PutItem/UpdateItem/DeleteItem/BatchWriteItem;
                            allows Query/Scan/GetItem/BatchGetItem and Athena
                            StartQueryExecution
  * read_fleet_vehicles  — two-page enrollment Query + UnprocessedKeys retry
  * read_driver_assignments — two-page drivers Scan; picks latest hireDate per vehicle
  * read_locations        — two-page fleet-locations Query
  * read_vehicle_trips    — two-page vehicleId-startTime-index Query

No AWS call: all DynamoDB operations go through botocore Stubber.
"""
from __future__ import annotations

import os
import sys

import boto3
import pytest
from botocore.stub import Stubber

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from backfill_managed_fleet_history import (  # noqa: E402
    Refused,
    check_apply_guards,
    install_dry_run_guard,
    read_driver_assignments,
    read_fleet_vehicles,
    read_locations,
    read_vehicle_trips,
)


# ── Env isolation ─────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    for key in list(os.environ):
        if key.startswith('AWS_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-west-2')


# ── Fake STS ──────────────────────────────────────────────────────────────────


class _FakeSTS:
    def __init__(self, account: str) -> None:
        self._account = account

    def get_caller_identity(self) -> dict:
        return {'Account': self._account}


# ── check_apply_guards ────────────────────────────────────────────────────────


def test_guard_refuses_non_staging():
    with pytest.raises(Refused, match="staging"):
        check_apply_guards(
            stage='prod',
            account_id='123456789012',
            sts_client=_FakeSTS('123456789012'),
        )


def test_guard_refuses_non_staging_dev():
    with pytest.raises(Refused, match="staging"):
        check_apply_guards(
            stage='dev',
            account_id='123456789012',
            sts_client=_FakeSTS('123456789012'),
        )


def test_guard_refuses_non_12_digit_account():
    with pytest.raises(Refused, match="12-digit"):
        check_apply_guards(
            stage='staging',
            account_id='not-an-account',
            sts_client=_FakeSTS('123456789012'),
        )


def test_guard_refuses_short_account():
    with pytest.raises(Refused, match="12-digit"):
        check_apply_guards(
            stage='staging',
            account_id='12345',
            sts_client=_FakeSTS('123456789012'),
        )


def test_guard_refuses_account_mismatch():
    # Synthesise a different account so no literal 12-digit run sits in source.
    _other = '9' * 12
    with pytest.raises(Refused, match="does not match"):
        check_apply_guards(
            stage='staging',
            account_id='123456789012',
            sts_client=_FakeSTS(_other),
        )


def test_guard_passes_when_valid():
    # Should not raise
    check_apply_guards(
        stage='staging',
        account_id='123456789012',
        sts_client=_FakeSTS('123456789012'),
    )


# ── install_dry_run_guard ─────────────────────────────────────────────────────


def _guarded_ddb():
    """A DynamoDB client whose session has the dry-run guard installed."""
    s = boto3.Session(
        region_name='us-west-2',
        aws_access_key_id='x',
        aws_secret_access_key='y',
    )
    install_dry_run_guard(s)
    return s.client('dynamodb')


@pytest.mark.parametrize('op,kwargs', [
    (
        'put_item',
        {'TableName': 't', 'Item': {'k': {'S': 'v'}}},
    ),
    (
        'update_item',
        {'TableName': 't', 'Key': {'k': {'S': 'v'}},
         'UpdateExpression': 'SET x = :x',
         'ExpressionAttributeValues': {':x': {'S': '1'}}},
    ),
    (
        'delete_item',
        {'TableName': 't', 'Key': {'k': {'S': 'v'}}},
    ),
    (
        'batch_write_item',
        {'RequestItems': {'t': [{'PutRequest': {'Item': {'k': {'S': 'v'}}}}]}},
    ),
])
def test_dry_run_guard_refuses_write(op, kwargs):
    ddb = _guarded_ddb()
    with pytest.raises(Refused):
        getattr(ddb, op)(**kwargs)


@pytest.mark.parametrize('op,params,stub_response', [
    (
        'query',
        {
            'TableName': 't',
            'KeyConditionExpression': 'pk = :v',
            'ExpressionAttributeValues': {':v': {'S': 'x'}},
        },
        {'Items': [], 'Count': 0, 'ScannedCount': 0, 'ResponseMetadata': {}},
    ),
    (
        'scan',
        {'TableName': 't'},
        {'Items': [], 'Count': 0, 'ScannedCount': 0, 'ResponseMetadata': {}},
    ),
    (
        'get_item',
        {'TableName': 't', 'Key': {'k': {'S': 'v'}}},
        {'ResponseMetadata': {}},
    ),
])
def test_dry_run_guard_allows_read(op, params, stub_response):
    ddb = _guarded_ddb()
    with Stubber(ddb) as st:
        st.add_response(op, stub_response, params)
        getattr(ddb, op)(**params)


def test_dry_run_guard_allows_athena_start_query():
    s = boto3.Session(
        region_name='us-east-1',
        aws_access_key_id='x',
        aws_secret_access_key='y',
    )
    install_dry_run_guard(s)
    athena = s.client('athena', region_name='us-east-1')
    params = {
        'QueryString': 'SELECT 1',
        'WorkGroup': 'wg',
        'ResultConfiguration': {'OutputLocation': 's3://b/p'},
    }
    with Stubber(athena) as st:
        st.add_response(
            'start_query_execution',
            {'QueryExecutionId': 'qid-001', 'ResponseMetadata': {}},
            params,
        )
        athena.start_query_execution(**params)  # must not raise Refused


# ── Helpers ───────────────────────────────────────────────────────────────────


def _ddb_client():
    return boto3.client(
        'dynamodb',
        region_name='us-west-2',
        aws_access_key_id='x',
        aws_secret_access_key='y',
    )


# ── read_fleet_vehicles ───────────────────────────────────────────────────────


def test_read_fleet_vehicles_two_pages_and_unprocessed_keys():
    """Two enrollment pages; BatchGetItem returns UnprocessedKeys that are retried."""
    ddb = _ddb_client()
    stage = 'staging'
    fleet_id = 'demo-lastmile-delivery'
    enroll_tbl = f'cms-{stage}-storage-fleet-enrollment'
    veh_tbl = f'cms-{stage}-storage-vehicles'
    vid1, vid2, vid3 = 'VEH-001', 'VEH-002', 'VEH-003'

    lek1 = {
        'PK': {'S': f'FLEET#{fleet_id}'},
        'SK': {'S': f'VEHICLE#{vid2}'},
    }

    with Stubber(ddb) as st:
        # Enrollment page 1 → vid1, vid2; more pages
        st.add_response(
            'query',
            {
                'Items': [
                    {'vehicleId': {'S': vid1}},
                    {'vehicleId': {'S': vid2}},
                ],
                'LastEvaluatedKey': lek1,
                'Count': 2,
                'ScannedCount': 2,
                'ResponseMetadata': {},
            },
            {
                'TableName': enroll_tbl,
                'KeyConditionExpression': 'PK = :pk',
                'ExpressionAttributeValues': {':pk': {'S': f'FLEET#{fleet_id}'}},
                'ProjectionExpression': 'vehicleId',
            },
        )
        # Enrollment page 2 → vid3; no more pages
        st.add_response(
            'query',
            {
                'Items': [{'vehicleId': {'S': vid3}}],
                'Count': 1,
                'ScannedCount': 1,
                'ResponseMetadata': {},
            },
            {
                'TableName': enroll_tbl,
                'KeyConditionExpression': 'PK = :pk',
                'ExpressionAttributeValues': {':pk': {'S': f'FLEET#{fleet_id}'}},
                'ProjectionExpression': 'vehicleId',
                'ExclusiveStartKey': lek1,
            },
        )
        # BatchGetItem attempt 1: returns vid1 + vid3; vid2 unprocessed
        st.add_response(
            'batch_get_item',
            {
                'Responses': {
                    veh_tbl: [
                        {'vehicleId': {'S': vid1}, 'fleetId': {'S': fleet_id}},
                        {'vehicleId': {'S': vid3}, 'fleetId': {'S': fleet_id}},
                    ],
                },
                'UnprocessedKeys': {
                    veh_tbl: {'Keys': [{'vehicleId': {'S': vid2}}]},
                },
                'ResponseMetadata': {},
            },
            {
                'RequestItems': {
                    veh_tbl: {
                        'Keys': [
                            {'vehicleId': {'S': vid1}},
                            {'vehicleId': {'S': vid2}},
                            {'vehicleId': {'S': vid3}},
                        ],
                    },
                },
            },
        )
        # BatchGetItem retry for vid2
        st.add_response(
            'batch_get_item',
            {
                'Responses': {
                    veh_tbl: [
                        {'vehicleId': {'S': vid2}, 'fleetId': {'S': fleet_id}},
                    ],
                },
                'UnprocessedKeys': {},
                'ResponseMetadata': {},
            },
            {
                'RequestItems': {
                    veh_tbl: {'Keys': [{'vehicleId': {'S': vid2}}]},
                },
            },
        )

        result = read_fleet_vehicles(stage, fleet_id, ddb)

    assert {v['vehicleId'] for v in result} == {vid1, vid2, vid3}


# ── read_driver_assignments ───────────────────────────────────────────────────


def test_read_driver_assignments_two_pages_latest_hire_date():
    """Two scan pages; for VEH-A two drivers compete — latest hireDate wins."""
    ddb = _ddb_client()
    stage = 'staging'
    tbl = f'cms-{stage}-storage-drivers'
    lek1 = {'driverId': {'S': 'DRV-002'}}

    with Stubber(ddb) as st:
        # Page 1
        st.add_response(
            'scan',
            {
                'Items': [
                    {
                        'driverId': {'S': 'DRV-001'},
                        'assignedVehicleId': {'S': 'VEH-A'},
                        'hireDate': {'S': '2023-01-01'},
                    },
                    {
                        'driverId': {'S': 'DRV-002'},
                        'assignedVehicleId': {'S': 'VEH-A'},
                        'hireDate': {'S': '2024-06-01'},
                    },
                ],
                'LastEvaluatedKey': lek1,
                'Count': 2,
                'ScannedCount': 2,
                'ResponseMetadata': {},
            },
            {
                'TableName': tbl,
                'ProjectionExpression': 'driverId, assignedVehicleId, hireDate',
            },
        )
        # Page 2
        st.add_response(
            'scan',
            {
                'Items': [
                    {
                        'driverId': {'S': 'DRV-003'},
                        'assignedVehicleId': {'S': 'VEH-B'},
                        'hireDate': {'S': '2022-03-15'},
                    },
                ],
                'Count': 1,
                'ScannedCount': 1,
                'ResponseMetadata': {},
            },
            {
                'TableName': tbl,
                'ProjectionExpression': 'driverId, assignedVehicleId, hireDate',
                'ExclusiveStartKey': lek1,
            },
        )

        result = read_driver_assignments(stage, ddb)

    # DRV-002 wins for VEH-A (later hireDate); DRV-003 for VEH-B
    assert result == {'VEH-A': 'DRV-002', 'VEH-B': 'DRV-003'}


# ── read_locations ────────────────────────────────────────────────────────────


def test_read_locations_two_pages():
    ddb = _ddb_client()
    stage = 'staging'
    fleet_id = 'demo-lastmile-delivery'
    tbl = f'cms-{stage}-storage-fleet-locations'
    lek1 = {'fleetId': {'S': fleet_id}, 'locationId': {'S': 'LOC-01'}}

    with Stubber(ddb) as st:
        # Page 1
        st.add_response(
            'query',
            {
                'Items': [
                    {
                        'fleetId': {'S': fleet_id},
                        'locationId': {'S': 'LOC-01'},
                        'name': {'S': 'Depot Alpha'},
                    },
                ],
                'LastEvaluatedKey': lek1,
                'Count': 1,
                'ScannedCount': 1,
                'ResponseMetadata': {},
            },
            {
                'TableName': tbl,
                'KeyConditionExpression': 'fleetId = :fid',
                'ExpressionAttributeValues': {':fid': {'S': fleet_id}},
            },
        )
        # Page 2
        st.add_response(
            'query',
            {
                'Items': [
                    {
                        'fleetId': {'S': fleet_id},
                        'locationId': {'S': 'LOC-02'},
                        'name': {'S': 'Depot Beta'},
                    },
                ],
                'Count': 1,
                'ScannedCount': 1,
                'ResponseMetadata': {},
            },
            {
                'TableName': tbl,
                'KeyConditionExpression': 'fleetId = :fid',
                'ExpressionAttributeValues': {':fid': {'S': fleet_id}},
                'ExclusiveStartKey': lek1,
            },
        )

        result = read_locations(stage, fleet_id, ddb)

    assert set(result.keys()) == {'LOC-01', 'LOC-02'}
    assert result['LOC-01']['name'] == 'Depot Alpha'
    assert result['LOC-02']['name'] == 'Depot Beta'


# ── read_vehicle_trips ────────────────────────────────────────────────────────


def test_read_vehicle_trips_two_pages():
    ddb = _ddb_client()
    stage = 'staging'
    vid = 'VEH-999'
    tbl = f'cms-{stage}-storage-trips'
    from_ms = 1_700_000_000_000
    until_ms = 1_700_100_000_000
    lek1 = {
        'tripId': {'S': 'trip-001'},
        'vehicleId': {'S': vid},
        'startTime': {'N': str(from_ms)},
    }

    base_params = {
        'TableName': tbl,
        'IndexName': 'vehicleId-startTime-index',
        'KeyConditionExpression': (
            'vehicleId = :vid AND startTime BETWEEN :from_ms AND :until_ms'
        ),
        'ExpressionAttributeValues': {
            ':vid': {'S': vid},
            ':from_ms': {'N': str(from_ms)},
            ':until_ms': {'N': str(until_ms)},
        },
        'ProjectionExpression': 'tripId, startTime, #wr, writerVersion, driverId',  # cycle 4: the stored driver
        'ExpressionAttributeNames': {'#wr': 'writer'},
    }

    with Stubber(ddb) as st:
        # Page 1
        st.add_response(
            'query',
            {
                'Items': [
                    {
                        'tripId': {'S': 'trip-001'},
                        'startTime': {'N': str(from_ms)},
                        'writer': {'S': 'backfill_managed_fleet_history'},
                        'writerVersion': {'S': 'v1'},
                    },
                ],
                'LastEvaluatedKey': lek1,
                'Count': 1,
                'ScannedCount': 1,
                'ResponseMetadata': {},
            },
            base_params,
        )
        # Page 2
        p2 = dict(base_params)
        p2['ExclusiveStartKey'] = lek1
        st.add_response(
            'query',
            {
                'Items': [
                    {
                        'tripId': {'S': 'trip-002'},
                        'startTime': {'N': str(from_ms + 3_600_000)},
                        'writer': {'S': 'backfill_managed_fleet_history'},
                        'writerVersion': {'S': 'v1'},
                    },
                ],
                'Count': 1,
                'ScannedCount': 1,
                'ResponseMetadata': {},
            },
            p2,
        )

        result = read_vehicle_trips(stage, vid, from_ms, until_ms, ddb)

    assert [t['tripId'] for t in result] == ['trip-001', 'trip-002']



# ══ run_backfill / _execute_plan (written by the architect, Group 5) ══════════
#
# In-memory tables: just enough DynamoDB for record_coverage and the runner.
# Conditions are not evaluated except put_item's attribute_not_exists (the only
# one these single-writer cases reach); calls are recorded in order.

import datetime as _dt  # noqa: E402

import backfill_managed_fleet_history as mod  # noqa: E402


# ── No real AWS from this file, ever (Group 5: a mutant once reached the
#    machine's default credentials from a file without this). Unreachable
#    endpoint, dummy keys, no shared credentials or config, no IMDS. ──────────
@pytest.fixture(autouse=True)
def _no_real_aws(monkeypatch):
    for key in list(os.environ):
        if key.startswith('AWS_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-west-2')
    monkeypatch.setenv('AWS_ENDPOINT_URL', 'http://127.0.0.1:1')
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', '/dev/null')
    monkeypatch.setenv('AWS_CONFIG_FILE', '/dev/null')
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')


_TESTS = os.path.dirname(os.path.abspath(__file__))
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)


class _FakeTable:
    def __init__(self, name, key, log, fail_batch=False):
        self.name, self.key, self.log, self.fail_batch = name, key, log, fail_batch
        self.items: dict = {}
        self.fail_after = None      # batch puts that succeed before the next one raises
        self.fail_delete = False
        self.puts = 0

    def _k(self, key):
        return tuple(key[k] for k in self.key)

    def put_item(self, Item, ConditionExpression=None, **_):
        self.log.append((self.name, 'put_item'))
        k = self._k(Item)
        if ConditionExpression and 'attribute_not_exists' in ConditionExpression and k in self.items:
            raise RuntimeError('ConditionalCheckFailedException')
        self.items[k] = dict(Item)

    def delete_item(self, Key, **_):
        self.log.append((self.name, 'delete_item'))
        self.items.pop(self._k(Key), None)

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues,
                    ExpressionAttributeNames=None, ConditionExpression=None, **_):
        self.log.append((self.name, 'update_item', UpdateExpression, ConditionExpression))
        names = ExpressionAttributeNames or {}
        item = self.items.setdefault(self._k(Key), dict(Key))
        for part in UpdateExpression[len('SET '):].split(','):
            lhs, rhs = (x.strip() for x in part.split('='))
            item[names.get(lhs, lhs)] = ExpressionAttributeValues[rhs]
        return {'Attributes': dict(item)}

    def query(self, KeyConditionExpression, **_):
        vid = KeyConditionExpression.get_expression()['values'][1]
        return {'Items': [dict(v) for k, v in self.items.items() if k[0] == vid]}

    def batch_writer(self, overwrite_by_pkeys=None):
        table = self

        class _BW:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def put_item(self, Item):
                table.log.append((table.name, 'batch_put'))
                if table.fail_batch:
                    raise RuntimeError('ProvisionedThroughputExceeded (fake)')
                if table.fail_after is not None and table.puts >= table.fail_after:
                    raise RuntimeError('ProvisionedThroughputExceeded (fake, after N)')
                table.puts += 1
                table.items[table._k(Item)] = dict(Item)

            def delete_item(self, Key):
                table.log.append((table.name, 'batch_delete'))
                if table.fail_delete:
                    raise RuntimeError('InternalServerError (fake delete)')
                table.items.pop(table._k(Key), None)
        return _BW()


class _FakeDDB:
    """The low-level client's BatchGetItem over the fake trips table (the count-back).

    Review cycle 2 W3: it answers only for the trips table and returns only the
    attributes the request's ProjectionExpression names, as DynamoDB does.
    """

    TABLE = 'cms-staging-storage-trips'

    def __init__(self, tables, drop=()):
        self.tables, self.drop, self.requests = tables, set(drop), []

    def batch_get_item(self, RequestItems):
        from boto3.dynamodb.types import TypeSerializer
        ser = TypeSerializer()
        (name, req), = RequestItems.items()
        assert name == self.TABLE, f'count-back read {name!r}, not the trips table'
        self.requests.append(req)
        names = req.get('ExpressionAttributeNames', {})
        wanted = [names.get(a.strip(), a.strip()) for a in req['ProjectionExpression'].split(',')]
        rows = []
        for k in req['Keys']:
            tid = k['tripId']['S']
            item = self.tables['trips'].items.get((tid,))
            if item is not None and tid not in self.drop:
                rows.append({a: ser.serialize(item[a]) for a in wanted if a in item})
        return {'Responses': {name: rows}, 'UnprocessedKeys': {}}


def _tables(log, fail_trips=False):
    return {
        'coverage': _FakeTable('coverage', ('vehicleId', 'coverageKey'), log),
        'trips': _FakeTable('trips', ('tripId',), log, fail_batch=fail_trips),
        'safety_events': _FakeTable('safety_events', ('eventId',), log),
        'vehicles': _FakeTable('vehicles', ('vehicleId',), log),
    }


_RV = {
    'vehicleId': 'MRDN0000000000777', 'vin': 'MRDN0000000000777',
    'fleetId': 'demo-field-service', 'in_service_date': '2020-01-01',
    'assignedDriverId': 'DRV-RUN-1',
}


def _lib_and_locs():
    import test_backfill_managed_fleet_history as _t  # same folder, already importable
    return _t._LIBRARY, _t._LOCATIONS, _t._LOC_ID


def _plan(run_date='2026-10-05', window_days=7, intervals=None, trips=None):
    lib, locs, loc_id = _lib_and_locs()
    v = dict(_RV, locationId=loc_id)
    return mod.plan_writes_for_vehicle(v, run_date, window_days, library=lib, locations=locs,
                                       existing_intervals=intervals or [],
                                       existing_trips=trips or [])


def _patch_count(monkeypatch, tables):
    """The real count-back, answered by a BatchGetItem fake over the fake trips table.

    Call correction (review cycle 1 W1): the count-back reads the base table by
    tripId (consistent), no longer the vehicleId index, so the fake answers
    BatchGetItem instead of standing in for read_vehicle_trips.
    """
    fake = _FakeDDB(tables)
    real = mod._count_own_trips
    monkeypatch.setattr(mod, '_count_own_trips', lambda stage, trips, ddb: real(stage, trips, fake))
    monkeypatch.setattr(mod, '_sleep', lambda s: None)

    def _read(stage, vehicle_id, from_ms, until_ms, ddb):   # the runner's existing-trips read
        return [t for t in tables['trips'].items.values()
                if t['vehicleId'] == vehicle_id and from_ms <= t['startTime'] < until_ms]
    monkeypatch.setattr(mod, 'read_vehicle_trips', _read)

    def _read_events(stage, vehicle_id, from_ms, until_ms, ddb):   # cycle 4: existing events
        return [e for e in tables['safety_events'].items.values()
                if e.get('vehicleId') == vehicle_id and from_ms <= int(e['timestamp']) <= until_ms]
    monkeypatch.setattr(mod, 'read_vehicle_events', _read_events)
    return fake


def test_runner_coverage_written_before_first_trip(monkeypatch):
    log: list = []
    t = _tables(log)
    _patch_count(monkeypatch, t)
    out = mod._execute_plan(_plan(), stage='staging', tables=t, ddb_client=None)
    assert not out['failed'] and out['trips'] > 0
    first_cov = log.index(('coverage', 'put_item'))
    first_trip = log.index(('trips', 'batch_put'))
    assert first_cov < first_trip


def test_failed_trip_write_undoes_a_put(monkeypatch):
    log: list = []
    t = _tables(log, fail_trips=True)
    _patch_count(monkeypatch, t)
    out = mod._execute_plan(_plan(), stage='staging', tables=t, ddb_client=None)
    assert out['failed']
    assert t['coverage'].items == {}, 'R4: no coverage may remain over the unwritten range'


def test_failed_trip_write_undoes_an_extend(monkeypatch):
    log: list = []
    t = _tables(log, fail_trips=True)
    _patch_count(monkeypatch, t)
    own = {'vehicleId': _RV['vehicleId'], 'coverageKey': 'backfill#2026-09-01',
           'fromDate': '2026-09-01', 'untilDate': '2026-09-28',
           'writer': mod.WRITER, 'writerVersion': mod.WRITER_VERSION, 'updatedAt': 'x'}
    t['coverage'].items[(own['vehicleId'], own['coverageKey'])] = dict(own)
    plan = _plan(intervals=[own])
    assert [p['action'] for p in plan if p['kind'] == 'coverage'] == ['extend']
    out = mod._execute_plan(plan, stage='staging', tables=t, ddb_client=None)
    assert out['failed']
    assert t['coverage'].items[(own['vehicleId'], own['coverageKey'])]['untilDate'] == '2026-09-28'


def test_short_count_back_undoes_coverage(monkeypatch):
    log: list = []
    t = _tables(log)
    real = mod._count_own_trips
    monkeypatch.setattr(mod, '_sleep', lambda s: None)
    monkeypatch.setattr(mod, '_count_own_trips',
                        lambda stage, trips, ddb: real(stage, trips, _FakeDDB({'trips': _FakeTable(
                            'trips', ('tripId',), [])})))     # the table holds none of them
    out = mod._execute_plan(_plan(), stage='staging', tables=t, ddb_client=None)
    assert out['failed'] and 'count-back' in out['error']
    assert t['coverage'].items == {}


def test_weekend_is_covered_with_no_trips(monkeypatch):
    # User answer 2026-10-09: a day whose plan is legitimately empty is covered.
    plan = _plan(run_date='2026-10-05', window_days=7)          # 2026-09-28 .. 2026-10-04
    cov = [p for p in plan if p['kind'] == 'coverage']
    assert len(cov) == 1 and cov[0]['fromDate'] == '2026-09-28' and cov[0]['untilDate'] == '2026-10-05'
    trip_days = {_dt.datetime.fromtimestamp(p['startTime'] / 1000, _dt.timezone.utc).date().isoformat()
                 for p in plan if p['kind'] == 'trip'}
    assert '2026-10-03' not in trip_days and '2026-10-04' not in trip_days   # Sat, Sun
    assert '2026-10-02' in trip_days


def test_unreadable_bookings_cover_nothing(monkeypatch):
    # User answer 2026-10-09: never cover a day the run couldn't plan (bookings unreadable).
    import test_backfill_managed_fleet_history as _t
    lib, locs, rental_loc = _t._LIBRARY, _t._LOCATIONS, _t._RENTAL_LOC_ID

    class _Broken(mod.StaticBookingSource):
        def prefetch(self, *a, **k):
            raise RuntimeError('AccessDenied (fake)')

    calls: list = []
    session = _recording_session(calls, monkeypatch)
    v = {'vehicleId': 'MRDN0000000000778', 'vin': 'MRDN0000000000778',
         'fleetId': 'demo-rental-carshare', 'in_service_date': '2020-01-01',
         'locationId': rental_loc}
    with pytest.raises(mod.Refused):
        mod.run_backfill(dry_run=False, vehicles=[v], library=lib, locations=locs,
                         booking_source=_Broken([]), session=session, stage='staging',
                         account_id='123456789012', run_date='2026-10-05', window_days=3)
    assert not [c for c in calls if c[1] in ('PutItem', 'UpdateItem', 'BatchWriteItem')]


def test_rerun_of_same_plan_writes_zero_new_items(monkeypatch):
    log: list = []
    t = _tables(log)
    _patch_count(monkeypatch, t)
    mod._execute_plan(_plan(), stage='staging', tables=t, ddb_client=None)
    n_trips, n_cov = len(t['trips'].items), len(t['coverage'].items)
    intervals = list(t['coverage'].items.values())
    trips = list(t['trips'].items.values())
    plan2 = _plan(intervals=intervals, trips=trips)
    assert [p['action'] for p in plan2 if p['kind'] == 'coverage'] == ['exists']
    out = mod._execute_plan(plan2, stage='staging', tables=t, ddb_client=None)
    assert not out['failed']
    assert (len(t['trips'].items), len(t['coverage'].items)) == (n_trips, n_cov)


def _recording_session(calls, monkeypatch):
    import boto3 as _b3
    import botocore.client

    session = _b3.Session(region_name='us-west-2', aws_access_key_id='x',
                          aws_secret_access_key='y')
    def _rec(self, op, params):
        calls.append((self.meta.service_model.service_name, op))
        if op == 'GetCallerIdentity':
            return {'Account': '123456789012'}
        return {}
    monkeypatch.setattr(botocore.client.BaseClient, '_make_api_call', _rec)
    return session


def test_dry_run_makes_no_write_call(monkeypatch):
    lib, locs, loc_id = _lib_and_locs()
    calls: list = []
    import botocore.client
    monkeypatch.setattr(botocore.client.BaseClient, '_make_api_call',
                        lambda self, op, p: calls.append(op) or {})
    import boto3 as _b3
    rep = mod.run_backfill(dry_run=True, vehicles=[dict(_RV, locationId=loc_id)], library=lib,
                           locations=locs, session=_b3.Session(region_name='us-west-2'),
                           run_date='2026-10-05', window_days=3)
    assert rep['totals']['trips'] > 0
    assert not [c for c in calls if c in ('PutItem', 'UpdateItem', 'DeleteItem', 'BatchWriteItem')]


def test_vehicle_update_sets_only_position_conditionally(monkeypatch):
    log: list = []
    t = _tables(log)
    _patch_count(monkeypatch, t)
    mod._execute_plan(_plan(), stage='staging', tables=t, ddb_client=None)
    upd = [e for e in log if e[0] == 'vehicles']
    assert len(upd) == 1
    _, op, expr, cond = upd[0]
    assert op == 'update_item'
    assert sorted(x.split('=')[0].strip() for x in expr[4:].split(',')) == \
        ['lastLatitude', 'lastLongitude', 'lastSeenAt', 'lastTripId']
    assert 'locationId' not in expr
    assert cond is not None and 'attribute_exists(vehicleId)' in cond, cond


def test_vehicle_update_condition_failure_is_kept_newer():
    class _E(Exception):
        response = {'Error': {'Code': 'ConditionalCheckFailedException'}}

    class _T:
        def update_item(self, **k):
            raise _E()
    assert mod._update_last_seen(_T(), {'vehicleId': 'v', 'lastLatitude': 1, 'lastLongitude': 2,
                                         'lastSeenAt': '2026-10-01T00:00:00+00:00',
                                         'lastTripId': 't'}) == 'kept_newer'



# ══ 5.6 top-up (mode='topup') ═════════════════════════════════════════════════


class _FakeSession:
    """client()/resource() over the in-memory tables; STS answers the test account."""

    def __init__(self, tables):
        self._by_name = {
            'cms-staging-storage-record-coverage': tables['coverage'],
            'cms-staging-storage-trips': tables['trips'],
            'cms-staging-storage-safety-events': tables['safety_events'],
            'cms-staging-storage-vehicles': tables['vehicles'],
        }

    def client(self, name, **_):
        # scan: the drivers table, read for rental cars' members (none here, so their
        # trips stay driverless as these tests expect).
        return _types_ns(get_caller_identity=lambda: {'Account': '123456789012'},
                         scan=lambda **kw: {'Items': []})

    def resource(self, name, **_):
        return _types_ns(Table=lambda n: self._by_name[n])


def _types_ns(**kw):
    import types
    return types.SimpleNamespace(**kw)


def _run_version():
    """The writerVersion run_backfill stamps for the shared test library (W6)."""
    lib, _, _ = _lib_and_locs()
    return mod.writer_version_for(lib, mod.load_duty_cycle())


def _own(from_d, until_d):
    # Fixture correction (review cycle 1 W6): an interval the runner treats as its
    # own carries the run's writerVersion (WRITER_VERSION plus the inputs' hash).
    return {'vehicleId': _RV['vehicleId'], 'coverageKey': f'backfill#{from_d}',
            'fromDate': from_d, 'untilDate': until_d, 'writer': mod.WRITER,
            'writerVersion': _run_version(), 'updatedAt': 'x'}


def _topup(monkeypatch, tables, run_date):
    _patch_count(monkeypatch, tables)
    lib, locs, loc_id = _lib_and_locs()
    return mod.run_backfill(dry_run=False, mode='topup', vehicles=[dict(_RV, locationId=loc_id)],
                            library=lib, locations=locs, session=_FakeSession(tables),
                            stage='staging', account_id='123456789012', run_date=run_date)


def _cov(tables):
    return sorted((v['fromDate'], v.get('untilDate')) for v in tables['coverage'].items.values())


def test_topup_extends_the_backfill_interval_by_yesterday(monkeypatch):
    t = _tables([])
    own = _own('2026-07-07', '2026-10-05')
    t['coverage'].items[(own['vehicleId'], own['coverageKey'])] = dict(own)
    rep = _topup(monkeypatch, t, '2026-10-06')                 # D = 2026-10-05 (a Monday)
    assert rep['totals']['failed'] == 0 and rep['totals']['extend'] == 1
    assert _cov(t) == [('2026-07-07', '2026-10-06')]
    assert rep['totals']['trips'] > 0


def test_topup_skips_a_live_day_and_does_not_extend_across_it(monkeypatch):
    # 5.6 Verify 1: the vehicle was live on D; nothing written, interval not extended.
    t = _tables([])
    own = _own('2026-07-07', '2026-10-05')
    live = {'vehicleId': _RV['vehicleId'], 'coverageKey': 'live#2026-10-05',
            'fromDate': '2026-10-05', 'writer': 'live_tier_roster', 'writerVersion': 'v1'}
    for it in (own, live):
        t['coverage'].items[(it['vehicleId'], it['coverageKey'])] = dict(it)
    rep = _topup(monkeypatch, t, '2026-10-06')
    assert rep['totals']['extend'] == 0
    live_day_trips = [x for x in t['trips'].items.values()
                      if _dt.datetime.fromtimestamp(x['startTime'] / 1000, _dt.timezone.utc)
                      .date().isoformat() == '2026-10-05']
    assert live_day_trips == [], 'nothing may be written on the live day'
    assert ('2026-07-07', '2026-10-05') in _cov(t), 'the backfill interval must stop before the live day'
    days_with_two_sources = [d for d in ('2026-10-05',)
                             if sum(1 for f, u in _cov(t) if f <= d and (u is None or d < u)) > 1]
    assert days_with_two_sources == [], 'I1/I4: a day covered by two sources'


def test_topup_rerun_of_a_day_writes_zero_new_rows(monkeypatch):
    # 5.6 Verify 2 (I5).
    t = _tables([])
    own = _own('2026-07-07', '2026-10-05')
    t['coverage'].items[(own['vehicleId'], own['coverageKey'])] = dict(own)
    _topup(monkeypatch, t, '2026-10-06')
    n = (len(t['trips'].items), len(t['safety_events'].items), len(t['coverage'].items))
    cov = _cov(t)
    rep2 = _topup(monkeypatch, t, '2026-10-06')
    assert rep2['totals']['failed'] == 0
    assert (len(t['trips'].items), len(t['safety_events'].items), len(t['coverage'].items)) == n
    assert _cov(t) == cov


def test_topup_never_backfilled_vehicle_is_skipped(monkeypatch):
    t = _tables([])
    rep = _topup(monkeypatch, t, '2026-10-06')
    assert rep['stats'].get('topup_never_backfilled') == 1
    assert t['trips'].items == {} and t['coverage'].items == {}


def test_topup_catches_up_missed_days(monkeypatch):
    t = _tables([])
    own = _own('2026-07-07', '2026-10-02')                     # runs for 10-02..10-04 were missed
    t['coverage'].items[(own['vehicleId'], own['coverageKey'])] = dict(own)
    _topup(monkeypatch, t, '2026-10-06')
    assert _cov(t) == [('2026-07-07', '2026-10-06')]


def test_topup_failed_write_leaves_the_interval_where_it_was(monkeypatch):
    # The user's answer (2026-10-09): never cover a day the run couldn't write.
    t = _tables([], fail_trips=True)
    own = _own('2026-07-07', '2026-10-05')
    t['coverage'].items[(own['vehicleId'], own['coverageKey'])] = dict(own)
    rep = _topup(monkeypatch, t, '2026-10-06')
    assert rep['totals']['failed'] == 1
    assert _cov(t) == [('2026-07-07', '2026-10-05')]


def test_topup_start_rules():
    assert mod.topup_start([], '2026-09-29', '2026-10-06') is None
    # Critical 2 (review cycle 1): the whole catch-up window is re-planned, not
    # only the days after the interval's end ...
    assert mod.topup_start([_own('2026-07-07', '2026-10-05')], '2026-09-29', '2026-10-06') == '2026-09-29'
    # ... but never before this writer's first covered day.
    assert mod.topup_start([_own('2026-10-02', '2026-10-05')], '2026-09-29', '2026-10-06') == '2026-10-02'
    assert mod.topup_start([_own('2026-07-07', '2026-09-01')], '2026-09-29', '2026-10-06') == '2026-09-29'
    other = dict(_own('2026-07-07', '2026-10-05'), writer='someone_else')
    assert mod.topup_start([other], '2026-09-29', '2026-10-06') is None
    with pytest.raises(mod.Refused):
        mod.topup_start([dict(_own('2026-07-07', None), untilDate=None)], '2026-09-29', '2026-10-06')



# ══ Tests added for the mutants that survived the first run (5.2-02/10/12/16) ═


def _rate_one(monkeypatch):
    real = mod.load_duty_cycle

    def _load(*a, **k):
        d = {k2: dict(v) for k2, v in real(*a, **k).items()}
        for v in d.values():
            if 'safety_event_rate' in v:
                v['safety_event_rate'] = 1.0
        return d
    monkeypatch.setattr(mod, 'load_duty_cycle', _load)


def test_event_ids_are_deterministic_across_runs(monkeypatch):
    # mutant 5.2-02: uuid4 event ids
    _rate_one(monkeypatch)
    ev1 = [p['eventId'] for p in _plan() if p['kind'] == 'safety_event']
    ev2 = [p['eventId'] for p in _plan() if p['kind'] == 'safety_event']
    assert ev1 and ev1 == ev2


def test_unsettled_rental_day_is_not_covered(monkeypatch):
    # mutant 5.2-10: an unsettled bookings day covered. Day 2 has only a pending
    # request (no VIN), so it is unsettled and must sit outside every interval.
    import test_backfill_managed_fleet_history as _t
    vin = 'MRDN0000000000779'
    rows = [
        {'outcome': 'fulfilled', 'vin': vin, 'start_at': '2026-10-01 15:00:00.000',
         'end_at': '2026-10-01 19:00:00.000', 'location_id': _t._RENTAL_LOC_ID},
        {'outcome': 'pending', 'vin': None, 'start_at': '2026-10-02 15:00:00.000',
         'end_at': '2026-10-02 19:00:00.000', 'location_id': _t._RENTAL_LOC_ID},
        {'outcome': 'turned_away', 'vin': None, 'start_at': '2026-10-03 15:00:00.000',
         'end_at': '2026-10-03 19:00:00.000', 'location_id': _t._RENTAL_LOC_ID},
    ]
    v = {'vehicleId': vin, 'vin': vin, 'fleetId': 'demo-rental-carshare',
         'in_service_date': '2020-01-01', 'locationId': _t._RENTAL_LOC_ID}
    plan = mod.plan_writes_for_vehicle(v, '2026-10-04', 3, library=_t._LIBRARY,
                                       locations=_t._LOCATIONS,
                                       booking_source=mod.StaticBookingSource(rows))
    cov = [(p['fromDate'], p['untilDate']) for p in plan if p['kind'] == 'coverage']
    assert cov == [('2026-10-01', '2026-10-02'), ('2026-10-03', '2026-10-04')], cov


def test_dry_run_installs_the_write_guard(monkeypatch):
    # mutant 5.2-12: the dry run must install the botocore write guard on its session
    lib, locs, loc_id = _lib_and_locs()
    seen = []
    monkeypatch.setattr(mod, 'install_dry_run_guard', lambda s: seen.append(s))
    import botocore.client
    monkeypatch.setattr(botocore.client.BaseClient, '_make_api_call', lambda self, op, p: {})
    import boto3 as _b3
    session = _b3.Session(region_name='us-west-2')
    mod.run_backfill(dry_run=True, vehicles=[dict(_RV, locationId=loc_id)], library=lib,
                     locations=locs, session=session, run_date='2026-10-05', window_days=2)
    assert seen == [session]


def test_no_day_before_the_in_service_date_is_written_or_covered():
    # mutant 5.2-16: a not-in-service day written
    plan = _plan(run_date='2026-10-05', window_days=7)
    lib, locs, loc_id = _lib_and_locs()
    v = dict(_RV, locationId=loc_id, in_service_date='2026-10-01')
    plan = mod.plan_writes_for_vehicle(v, '2026-10-05', 7, library=lib, locations=locs)
    cov = [(p['fromDate'], p['untilDate']) for p in plan if p['kind'] == 'coverage']
    assert cov == [('2026-10-01', '2026-10-05')]
    first_trip = min(p['startTime'] for p in plan if p['kind'] == 'trip')
    assert _dt.datetime.fromtimestamp(first_trip / 1000, _dt.timezone.utc).date().isoformat() >= '2026-10-01'


# ══ Review cycle 1 Critical 1 and 2 ═══════════════════════════════════════════


def test_athena_parameters_are_single_quoted_literals():
    params = mod._athena_string_params(['loc-sac-airport', 'LOC_2'], ['2026-07-01'])
    assert params == ["'loc-sac-airport'", "'LOC_2'", "'2026-07-01'"]
    with pytest.raises(mod.Refused):
        mod._athena_string_params(["x' OR '1'='1"], [])
    with pytest.raises(mod.Refused):
        mod._athena_string_params([], ['2026-07-01; DROP'])


def test_prefetch_sends_quoted_parameters(monkeypatch):
    sent = {}

    class _Athena:
        def start_query_execution(self, **kw):
            sent.update(kw)
            return {'QueryExecutionId': 'q1'}

        def get_query_execution(self, **kw):
            return {'QueryExecution': {'Status': {'State': 'SUCCEEDED'}}}

        def get_query_results(self, **kw):
            return {'ResultSet': {'ResultSetMetadata': {'ColumnInfo': [{'Label': 'vin'}]},
                                  'Rows': [{'Data': [{'VarCharValue': 'vin'}]}]}}
    monkeypatch.setattr(mod.boto3, 'client', lambda *a, **k: _Athena())
    src = mod.AthenaBookingSource(stage='staging', account='123456789012')
    src.prefetch('demo-rental-carshare', '2026-07-01', '2026-10-01')
    params = sent['ExecutionParameters']
    assert params and all(p.startswith("'") and p.endswith("'") for p in params), params
    assert sent['QueryString'].count('?') == len(params)


def test_topup_heals_a_covered_day_left_without_rows(monkeypatch):
    # A Lambda killed after the extend and before the trip write leaves D covered
    # with no rows (R4). The next run (same run date) must write D's trips.
    t = _tables([])
    own = _own('2026-07-07', '2026-10-06')                     # already extended across D
    t['coverage'].items[(own['vehicleId'], own['coverageKey'])] = dict(own)
    rep = _topup(monkeypatch, t, '2026-10-06')                 # D = 2026-10-05
    assert rep['totals']['failed'] == 0
    days = {_dt.datetime.fromtimestamp(x['startTime'] / 1000, _dt.timezone.utc).date().isoformat()
            for x in t['trips'].items.values()}
    assert '2026-10-05' in days
    assert _cov(t) == [('2026-07-07', '2026-10-06')]


def test_topup_rewrites_no_trip_that_already_exists(monkeypatch):
    log: list = []
    t = _tables(log)
    own = _own('2026-07-07', '2026-10-05')
    t['coverage'].items[(own['vehicleId'], own['coverageKey'])] = dict(own)
    _topup(monkeypatch, t, '2026-10-06')
    before = sum(1 for e in log if e == ('trips', 'batch_put'))
    _topup(monkeypatch, t, '2026-10-06')
    after = sum(1 for e in log if e == ('trips', 'batch_put'))
    assert after == before, 'a healthy re-plan must write no trip'



# ══ Review cycle 1 Warnings (2026-10-10) ═══════════════════════════════════════
# One block per Warning; each names the mutant it was written against.

import copy as _copy  # noqa: E402


def _apply_run(monkeypatch, tables, vehicles, *, library=None, locations=None,
               booking_source=None, run_date='2026-10-05', window_days=7, mode='backfill',
               **kw):
    """run_backfill for real against the in-memory tables (no AWS)."""
    _patch_count(monkeypatch, tables)
    lib, locs, _ = _lib_and_locs()
    return mod.run_backfill(dry_run=False, mode=mode, vehicles=vehicles,
                            library=library or lib, locations=locations or locs,
                            booking_source=booking_source, session=_FakeSession(tables),
                            stage='staging', account_id='123456789012', run_date=run_date,
                            window_days=window_days, **kw)


def _trip_days(tables):
    return sorted({_dt.datetime.fromtimestamp(x['startTime'] / 1000, _dt.timezone.utc)
                   .date().isoformat() for x in tables['trips'].items.values()})


# ── W7: an unresolvable time zone fails closed (mutant W7-m: UTC fallback) ──

def test_an_unresolvable_time_zone_raises():
    assert str(mod._resolve_tz('America/Chicago')) == 'America/Chicago'
    for bad in ('America/Chicgo', '', 'Not/AZone', '../etc/passwd'):
        with pytest.raises(mod.BadTimezone):
            mod._resolve_tz(bad)


def test_a_vehicle_whose_zone_does_not_resolve_fails_and_writes_nothing(monkeypatch):
    lib, locs, loc_id = _lib_and_locs()
    bad_locs = _copy.deepcopy(locs)
    bad_locs[loc_id]['timeZone'] = 'America/Chicgo'
    t = _tables([])
    rep = _apply_run(monkeypatch, t, [dict(_RV, locationId=loc_id)], locations=bad_locs)
    assert rep['totals']['failed'] == 1
    assert 'BadTimezone' in next(iter(rep['vehicles'].values()))['error']
    assert t['trips'].items == {} and t['coverage'].items == {}



# ── W6: the run's inputs are in writerVersion and so in every id ─────────────
# Mutants: W6-m1 writer_version_for ignores the library; W6-m2 run_backfill
# stamps the bare WRITER_VERSION; W6-m3 topup_start counts only this version.

def _lib_b():
    """The shared library with every route 1.5x longer: other durations, so other start times."""
    lib, _, _ = _lib_and_locs()
    b = _copy.deepcopy(lib)
    for entry in b['routes'].values():
        for r in entry['routes']:
            r['distance_miles'] = float(r['distance_miles']) * 1.5
    return b


def test_writer_version_follows_the_library_and_the_duty_cycle():
    lib, _, _ = _lib_and_locs()
    duty = mod.load_duty_cycle()
    v = mod.writer_version_for(lib, duty)
    assert v.startswith(mod.WRITER_VERSION + '.') and v != mod.WRITER_VERSION
    assert mod.writer_version_for(_copy.deepcopy(lib), _copy.deepcopy(duty)) == v
    assert mod.writer_version_for(_lib_b(), duty) != v
    duty2 = _copy.deepcopy(duty)
    duty2['demo-field-service']['trips_per_day'] += 1
    assert mod.writer_version_for(lib, duty2) != v


def test_every_row_carries_the_run_version(monkeypatch):
    _rate_one(monkeypatch)
    lib, _, loc_id = _lib_and_locs()
    t = _tables([])
    rep = _apply_run(monkeypatch, t, [dict(_RV, locationId=loc_id)])
    wv = rep['writer_version']
    assert wv == mod.writer_version_for(lib, mod.load_duty_cycle())
    assert t['trips'].items and t['safety_events'].items and t['coverage'].items
    for table in ('trips', 'safety_events', 'coverage'):
        assert {r['writerVersion'] for r in t[table].items.values()} == {wv}, table


def test_a_rebuilt_library_does_not_duplicate_own_days(monkeypatch):
    _, _, loc_id = _lib_and_locs()
    t = _tables([])
    v = dict(_RV, locationId=loc_id)
    rep1 = _apply_run(monkeypatch, t, [v])
    assert rep1['totals']['trips'] > 0
    trips1, cov1 = dict(t['trips'].items), _cov(t)
    rep2 = _apply_run(monkeypatch, t, [v], library=_lib_b())
    assert rep2['totals']['failed'] == 0
    assert rep2['writer_version'] != rep1['writer_version']
    assert t['trips'].items == trips1, 'a rebuilt library must not add a second set of trips'
    assert _cov(t) == cov1
    assert rep2['stats'].get('days_covered_elsewhere') == 7


def test_the_topup_continues_after_a_library_rebuild(monkeypatch):
    # The vehicle was backfilled with the old library (version A); the top-up now
    # runs with library B. It must not drop out as "never backfilled", must not
    # rewrite A's days, and must cover D under B's version.
    _, _, loc_id = _lib_and_locs()
    t = _tables([])
    own_a = _own('2026-07-07', '2026-10-05')
    t['coverage'].items[(own_a['vehicleId'], own_a['coverageKey'])] = dict(own_a)
    rep = _apply_run(monkeypatch, t, [dict(_RV, locationId=loc_id)], library=_lib_b(),
                     mode='topup', run_date='2026-10-06')
    assert rep['totals']['failed'] == 0 and rep['totals']['put'] == 1
    assert 'topup_never_backfilled' not in rep['stats']
    assert _cov(t) == [('2026-07-07', '2026-10-05'), ('2026-10-05', '2026-10-06')]
    new = t['coverage'].items[(_RV['vehicleId'], 'backfill#2026-10-05')]
    assert new['writerVersion'] == rep['writer_version'] != own_a['writerVersion']
    assert _trip_days(t) == ['2026-10-05']



# ── W1: the run's budget ─────────────────────────────────────────────────────
# Mutants: W1-m1 count-back read not consistent; W1-m2 duty cycle loaded per
# vehicle; W1-m3 booking lookups scan every row; W1-m4 no time check.

class _UnprocessedOnceDDB(_FakeDDB):
    def __init__(self, tables, always=False):
        super().__init__(tables)
        self.always, self.calls = always, 0

    def batch_get_item(self, RequestItems):
        self.calls += 1
        (name, req), = RequestItems.items()
        if self.always or self.calls == 1:
            self.requests.append(req)
            return {'Responses': {name: []}, 'UnprocessedKeys': {name: {'Keys': req['Keys']}}}
        return super().batch_get_item(RequestItems)


def _written_trips(n=3, version='v9'):
    t = _tables([])
    trips = []
    for i in range(n):
        item = {'tripId': f'T{i}', 'writer': mod.WRITER, 'writerVersion': version,
                'vehicleId': 'V', 'startTime': i}
        t['trips'].items[(item['tripId'],)] = item
        trips.append(dict(item, kind='trip'))
    return t, trips


def test_count_back_is_a_consistent_read_of_the_base_table(monkeypatch):
    monkeypatch.setattr(mod, '_sleep', lambda s: None)
    t, trips = _written_trips()
    fake = _FakeDDB(t)
    assert mod._count_own_trips('staging', trips, fake) == 3
    assert fake.requests and all(r.get('ConsistentRead') is True for r in fake.requests)
    assert all(sorted(k) == ['tripId'] for r in fake.requests for k in r['Keys'])


def test_count_back_counts_only_this_writer_at_each_trips_version(monkeypatch):
    monkeypatch.setattr(mod, '_sleep', lambda s: None)
    t, trips = _written_trips()
    t['trips'].items[('T1',)]['writerVersion'] = 'v8'          # an older version's row
    t['trips'].items[('T2',)]['writer'] = 'someone_else'
    assert mod._count_own_trips('staging', trips, _FakeDDB(t)) == 1


def test_count_back_retries_unprocessed_keys_and_stops_after_its_waits(monkeypatch):
    waits = []
    monkeypatch.setattr(mod, '_sleep', waits.append)
    t, trips = _written_trips()
    once = _UnprocessedOnceDDB(t)
    assert mod._count_own_trips('staging', trips, once) == 3 and once.calls == 2
    waits.clear()
    never = _UnprocessedOnceDDB(t, always=True)
    assert mod._count_own_trips('staging', trips, never) == 0
    assert never.calls == len(mod.COUNT_BACK_DELAYS) + 1 and waits == list(mod.COUNT_BACK_DELAYS)


def test_the_duty_cycle_is_loaded_once_per_run(monkeypatch):
    _, _, loc_id = _lib_and_locs()
    real, n = mod.load_duty_cycle, []
    monkeypatch.setattr(mod, 'load_duty_cycle', lambda *a, **k: n.append(1) or real(*a, **k))
    vehicles = [dict(_RV, vehicleId=f'MRDN000000000077{i}', vin=f'MRDN000000000077{i}',
                     locationId=loc_id) for i in range(3)]
    rep = _apply_run(monkeypatch, _tables([]), vehicles)
    assert rep['totals']['trips'] > 0 and len(n) == 1


class _Explodes(list):
    def __iter__(self):
        raise AssertionError('a lookup scanned every cached booking row')


def _booking_rows():
    return [
        {'vin': 'VIN-A', 'outcome': 'fulfilled', 'start_at': '2026-10-01 10:00:00.000',
         'end_at': '2026-10-01 12:00:00.000', 'location_id': 'LOC-1'},
        {'vin': None, 'outcome': 'pending', 'start_at': '2026-10-02 10:00:00.000',
         'end_at': '2026-10-02 12:00:00.000', 'location_id': 'LOC-1'},
        {'vin': 'VIN-B', 'outcome': 'fulfilled', 'start_at': '2026-10-02 09:00:00.000',
         'end_at': '2026-10-02 11:00:00.000', 'location_id': 'LOC-1'},
    ]


def _check_index_answers(src):
    assert [b['vin'] for b in src.get_bookings_for_vin('VIN-A', '2026-10-01', '2026-10-01')] == ['VIN-A']
    assert src.get_bookings_for_vin('VIN-A', '2026-10-02', '2026-10-02') == []
    assert len(src.get_bookings_for_date('2026-10-02')) == 2
    assert src.is_settled('VIN-A', '2026-10-01') and not src.is_settled('VIN-B', '2026-10-02')


def test_booking_lookups_read_the_index_not_every_row(monkeypatch):
    static = mod.StaticBookingSource(_booking_rows())
    static._bookings = _Explodes(static._bookings)
    _check_index_answers(static)

    rows = _booking_rows()
    cols = list(rows[0])

    class _Athena:
        def start_query_execution(self, **kw):
            return {'QueryExecutionId': 'q1'}

        def get_query_execution(self, **kw):
            return {'QueryExecution': {'Status': {'State': 'SUCCEEDED'}}}

        def get_query_results(self, **kw):
            data = [{'Data': [{'VarCharValue': c} for c in cols]}]
            data += [{'Data': [{'VarCharValue': '' if r[c] is None else r[c]} for c in cols]}
                     for r in rows]
            return {'ResultSet': {'ResultSetMetadata': {'ColumnInfo': [{'Label': c} for c in cols]},
                                  'Rows': data}}
    monkeypatch.setattr(mod.boto3, 'client', lambda *a, **k: _Athena())
    athena = mod.AthenaBookingSource(stage='staging', account='123456789012')
    athena.prefetch('demo-rental-carshare', '2026-10-01', '2026-10-03')
    athena._rows = _Explodes(athena._rows)
    _check_index_answers(athena)


def test_a_run_stops_cleanly_before_a_vehicle_when_time_is_short(monkeypatch):
    _, _, loc_id = _lib_and_locs()
    vehicles = [dict(_RV, vehicleId=f'MRDN000000000088{i}', vin=f'MRDN000000000088{i}',
                     locationId=loc_id) for i in range(3)]
    left = iter([600.0, 600.0, mod.STOP_MARGIN_S - 1])
    t = _tables([])
    rep = _apply_run(monkeypatch, t, vehicles, time_left_s=lambda: next(left))
    assert rep['totals']['stopped'] == 1 and rep['totals']['failed'] == 0
    assert list(rep['vehicles'].values())[-1] == {'skipped': 'stopped_for_time'}
    assert {x['vehicleId'] for x in t['trips'].items.values()} == {v['vehicleId'] for v in vehicles[:2]}



# ── W5: a failed range leaves no rows outside coverage ───────────────────────
# Mutants: W5-m1 rows not deleted before the coverage undo; W5-m2 coverage
# undone although the row delete failed; W5-m3 rows deleted in an `exists` range.

def _plan_with_events(monkeypatch):
    _rate_one(monkeypatch)
    plan = _plan()
    assert sum(1 for p in plan if p['kind'] == 'trip') > 3
    assert any(p['kind'] == 'safety_event' for p in plan)
    return plan


def test_a_range_failing_part_way_removes_its_rows_then_its_coverage(monkeypatch):
    plan = _plan_with_events(monkeypatch)
    log: list = []
    t = _tables(log)
    t['trips'].fail_after = 3                       # three trips land, the fourth raises
    _patch_count(monkeypatch, t)
    out = mod._execute_plan(plan, stage='staging', tables=t, ddb_client=None)
    assert out['failed']
    assert t['trips'].items == {} and t['safety_events'].items == {}
    assert t['coverage'].items == {}
    assert log.index(('trips', 'batch_delete')) < log.index(('coverage', 'delete_item'))


def test_a_short_count_back_removes_the_rows_written(monkeypatch):
    plan = _plan_with_events(monkeypatch)
    t = _tables([])
    real = mod._count_own_trips
    monkeypatch.setattr(mod, '_sleep', lambda s: None)
    first = next(p['tripId'] for p in plan if p['kind'] == 'trip')
    monkeypatch.setattr(mod, '_count_own_trips',
                        lambda stage, trips, ddb: real(stage, trips, _FakeDDB(t, drop={first})))
    out = mod._execute_plan(plan, stage='staging', tables=t, ddb_client=None)
    assert out['failed'] and 'count-back' in out['error']
    assert t['trips'].items == {} and t['safety_events'].items == {} and t['coverage'].items == {}


def test_rows_that_cannot_be_removed_keep_their_coverage(monkeypatch):
    plan = _plan_with_events(monkeypatch)
    t = _tables([])
    t['trips'].fail_after = 3
    t['trips'].fail_delete = True
    _patch_count(monkeypatch, t)
    out = mod._execute_plan(plan, stage='staging', tables=t, ddb_client=None)
    assert out['failed'] and 'coverage kept' in out['error']
    assert len(t['trips'].items) == 3
    assert len(t['coverage'].items) == 1, 'rows remain, so their coverage must stay'


def test_a_failed_rerun_inside_own_coverage_keeps_its_rows_and_coverage(monkeypatch):
    _rate_one(monkeypatch)
    t = _tables([])
    real_count = mod._count_own_trips
    _patch_count(monkeypatch, t)
    mod._execute_plan(_plan(), stage='staging', tables=t, ddb_client=None)
    trips, cov = dict(t['trips'].items), dict(t['coverage'].items)
    plan2 = _plan(intervals=list(cov.values()), trips=list(trips.values()))
    assert [p['action'] for p in plan2 if p['kind'] == 'coverage'] == ['exists']
    # The re-run fails after its coverage check: its count-back comes up short (cycle 3:
    # a re-run writes no event for a trip already there, so a failed event batch no longer
    # reaches this path).
    lost = sorted(k[0] for k in trips)[0]
    monkeypatch.setattr(mod, '_count_own_trips',
                        lambda stage, tr, ddb: real_count(stage, tr, _FakeDDB(t, drop={lost})))
    out = mod._execute_plan(plan2, stage='staging', tables=t, ddb_client=None,
                            existing_ids=set(k[0] for k in trips))
    assert out['failed']
    assert t['trips'].items == trips and t['coverage'].items == cov



# ── W3: a rental trip goes at its booking's location ─────────────────────────
# Mutants: W3-m1 routes sampled from the vehicle row's location; W3-m2 a booking
# at an unknown location is not skipped (the vehicle then fails outright).

_R02 = 'LOC-SHARED-R02'


def _two_rental_locations():
    """Two rental locations in two metros; routes 25 mi (the duty cycle's rental
    miles_per_trip, as the built library's are: W4), 50 minutes at 30 mph."""
    import test_backfill_managed_fleet_history as _t
    lib, locs = _copy.deepcopy(_t._LIBRARY), _copy.deepcopy(_t._LOCATIONS)
    for r in lib['routes'][_t._RENTAL_LOC_ID]['routes']:
        r['distance_miles'] = 25.0
    lib['routes'][_R02] = {
        'fleet_id': 'demo-rental-carshare', 'metro': 'Dallas', 'location_id': _R02,
        'routes': [{'points': [[-96.797, 32.777], [-96.787, 32.787], [-96.797, 32.777]],
                    'distance_miles': 25.0}]}
    locs[_R02] = {'locationId': _R02, 'fleetId': 'demo-rental-carshare',
                  'timeZone': 'America/Chicago', 'metro': 'Dallas', 'latitude': 32.777,
                  'longitude': -96.797, 'name': 'Dallas Downtown'}
    return lib, locs, _t._RENTAL_LOC_ID


def _rental_vehicle(vin, loc):
    return {'vehicleId': vin, 'vin': vin, 'fleetId': 'demo-rental-carshare',
            'in_service_date': '2020-01-01', 'locationId': loc}


def test_rental_trips_start_and_end_at_the_bookings_location():
    lib, locs, home = _two_rental_locations()
    vin = 'MRDN0000000000881'
    rows = [{'outcome': 'fulfilled', 'vin': vin, 'location_id': _R02,
             'start_at': '2026-10-01 15:00:00.000', 'end_at': '2026-10-01 19:00:00.000'}]
    plan = mod.plan_writes_for_vehicle(_rental_vehicle(vin, home), '2026-10-02', 1,
                                       library=lib, locations=locs,
                                       booking_source=mod.StaticBookingSource(rows))
    trips = [p for p in plan if p['kind'] == 'trip']
    assert trips, 'the booked day must carry trips'
    for trip in trips:
        assert trip['attributes']['city'] == 'Dallas'
        assert float(trip['startLocation']['latitude']) == pytest.approx(32.777, abs=1e-4)
        assert float(trip['startLocation']['longitude']) == pytest.approx(-96.797, abs=1e-4)


def test_a_booking_at_an_unknown_location_leaves_only_its_day_uncovered(monkeypatch):
    lib, locs, home = _two_rental_locations()
    # A VIN the rental drive-day draw admits on 2026-10-01 (5.5 (a), 2026-10-17; ...882 is skipped).
    vin = 'MRDN0000000000890'
    rows = [
        {'outcome': 'fulfilled', 'vin': vin, 'location_id': home,
         'start_at': '2026-10-01 15:00:00.000', 'end_at': '2026-10-01 19:00:00.000'},
        {'outcome': 'fulfilled', 'vin': vin, 'location_id': 'LOC-NOT-SEEDED',
         'start_at': '2026-10-02 15:00:00.000', 'end_at': '2026-10-02 19:00:00.000'},
    ]
    t = _tables([])
    rep = _apply_run(monkeypatch, t, [_rental_vehicle(vin, home)], library=lib, locations=locs,
                     booking_source=mod.StaticBookingSource(rows), run_date='2026-10-03',
                     window_days=2)
    assert rep['totals']['failed'] == 0
    assert rep['stats'].get('days_unknown_booking_location') == 1
    assert _cov(t) == [('2026-10-01', '2026-10-02')]
    assert _trip_days(t) == ['2026-10-01']



# ══ Review cycle 2 (2026-10-10) ════════════════════════════════════════════════

# ── C1: re-plan to heal, never to replace ────────────────────────────────────
# Mutants: C1-m1 the comparison dropped (a day with other-inputs rows rewritten);
# C1-m2 any present row skips the day (a partly written day never healed).

_LOC_B = 'LOC-SHARED-02'


def _with_second_depot():
    lib, locs, loc_a = _lib_and_locs()
    lib, locs = _copy.deepcopy(lib), _copy.deepcopy(locs)
    lib['routes'][_LOC_B] = _copy.deepcopy(lib['routes'][loc_a])
    lib['routes'][_LOC_B]['location_id'] = _LOC_B
    lib['routes'][_LOC_B]['routes'][0]['distance_miles'] = 7.0     # other durations
    locs[_LOC_B] = dict(locs[loc_a], locationId=_LOC_B, name='Chicago Depot B')
    return lib, locs, loc_a


def _per_day(tables):
    out: dict = {}
    for x in tables['trips'].items.values():
        d = _dt.datetime.fromtimestamp(x['startTime'] / 1000, _dt.timezone.utc).date().isoformat()
        out[d] = out.get(d, 0) + 1
    return out


def test_a_moved_depot_never_doubles_a_covered_day(monkeypatch):
    lib, locs, loc_a = _with_second_depot()
    t = _tables([])
    own = dict(_own('2026-07-07', '2026-10-05'))
    own['writerVersion'] = mod.writer_version_for(lib, mod.load_duty_cycle())
    t['coverage'].items[(own['vehicleId'], own['coverageKey'])] = own
    v = dict(_RV, locationId=loc_a)
    r1 = _apply_run(monkeypatch, t, [v], library=lib, locations=locs, mode='topup',
                    run_date='2026-10-06')
    assert r1['totals']['failed'] == 0
    first = _per_day(t)
    assert first.get('2026-10-05') == 4                          # the day the first run wrote
    trips1 = dict(t['trips'].items)
    events1 = dict(t['safety_events'].items)
    r2 = _apply_run(monkeypatch, t, [dict(v, locationId=_LOC_B)], library=lib, locations=locs,
                    mode='topup', run_date='2026-10-07')
    assert r2['totals']['failed'] == 0
    per_day = _per_day(t)
    assert all(n <= 4 for n in per_day.values()), per_day     # field service: 4 a day
    # Review cycle 3 W2: the four driving days written at depot A (09-30, 10-01, 10-02,
    # 10-05) are each counted, and their rows are exactly the first run's.
    assert per_day['2026-10-05'] == 4 and r2['stats'].get('days_inputs_changed') == 4
    assert {k: v for k, v in t['trips'].items.items() if k in trips1} == trips1
    assert {k: v for k, v in t['safety_events'].items.items() if k in events1} == events1
    assert len(t['trips'].items) - len(trips1) == per_day.get('2026-10-06', 0) == 4


def test_a_changed_booking_never_doubles_a_covered_rental_day(monkeypatch):
    lib, locs, home = _two_rental_locations()
    # A VIN the rental drive-day draw admits on 2026-10-04 (5.5 (a), 2026-10-17; ...883 is skipped).
    vin = 'MRDN0000000000891'
    v = _rental_vehicle(vin, home)

    def _rows(start, end):
        return [{'outcome': 'fulfilled', 'vin': vin, 'location_id': home,
                 'start_at': f'2026-10-04 {start}:00.000', 'end_at': f'2026-10-04 {end}:00.000'}]
    t = _tables([])
    _apply_run(monkeypatch, t, [v], library=lib, locations=locs, run_date='2026-10-05',
               window_days=1, booking_source=mod.StaticBookingSource(_rows('15:00', '19:00')))
    before = dict(t['trips'].items)
    assert before
    rep = _apply_run(monkeypatch, t, [v], library=lib, locations=locs, run_date='2026-10-05',
                     window_days=1,
                     booking_source=mod.StaticBookingSource(_rows('10:00', '12:00')))
    assert rep['totals']['failed'] == 0 and rep['stats'].get('days_inputs_changed') == 1
    assert t['trips'].items == before


def test_a_partly_written_day_is_healed(monkeypatch):
    log: list = []
    t = _tables(log)
    _patch_count(monkeypatch, t)
    mod._execute_plan(_plan(), stage='staging', tables=t, ddb_client=None)
    full = dict(t['trips'].items)
    lost = sorted(full)[0]
    del t['trips'].items[lost]                                   # a run killed mid-batch
    plan2 = _plan(intervals=list(t['coverage'].items.values()), trips=list(t['trips'].items.values()))
    puts = sum(1 for e in log if e == ('trips', 'batch_put'))
    out = mod._execute_plan(plan2, stage='staging', tables=t, ddb_client=None,
                            existing_ids={k[0] for k in t['trips'].items})
    assert not out['failed'] and t['trips'].items.keys() == full.keys()
    assert sum(1 for e in log if e == ('trips', 'batch_put')) - puts == 1


# ── W1: the bookings read is by fleet, so unknown locations reach the guard ──
# Mutants: C2W1-m1 the query lists known locations again; C2W1-m2 run_backfill
# passes the location list.

def test_the_bookings_query_selects_by_fleet(monkeypatch):
    sent = {}

    class _Athena:
        def start_query_execution(self, **kw):
            sent.update(kw)
            return {'QueryExecutionId': 'q1'}

        def get_query_execution(self, **kw):
            return {'QueryExecution': {'Status': {'State': 'SUCCEEDED'}}}

        def get_query_results(self, **kw):
            return {'ResultSet': {'ResultSetMetadata': {'ColumnInfo': [{'Label': 'vin'}]},
                                  'Rows': [{'Data': [{'VarCharValue': 'vin'}]}]}}
    monkeypatch.setattr(mod.boto3, 'client', lambda *a, **k: _Athena())
    mod.AthenaBookingSource(stage='staging', account='123456789012').prefetch(
        'demo-rental-carshare', '2026-07-01', '2026-10-01')
    assert ' WHERE fleet_id = ?' in sent['QueryString'] and 'location_id IN' not in sent['QueryString']
    assert sent['ExecutionParameters'][0] == "'demo-rental-carshare'"


def test_the_run_prefetches_the_rental_fleet(monkeypatch):
    lib, locs, home = _two_rental_locations()
    seen = []

    class _Src(mod.StaticBookingSource):
        def prefetch(self, *a, **k):
            seen.append(a)
    _apply_run(monkeypatch, _tables([]), [_rental_vehicle('MRDN0000000000884', home)],
               library=lib, locations=locs, booking_source=_Src([]), run_date='2026-10-03',
               window_days=1)
    assert seen and seen[0][0] == 'demo-rental-carshare', seen


def test_an_unknown_location_booking_on_a_settled_day_is_not_covered(monkeypatch):
    lib, locs, home = _two_rental_locations()
    vin = 'MRDN0000000000885'
    rows = [
        {'outcome': 'fulfilled', 'vin': 'MRDN-OTHER', 'location_id': home,      # settles the day
         'start_at': '2026-10-02 09:00:00.000', 'end_at': '2026-10-02 11:00:00.000'},
        {'outcome': 'fulfilled', 'vin': vin, 'location_id': 'LOC-NOT-SEEDED',
         'start_at': '2026-10-02 15:00:00.000', 'end_at': '2026-10-02 19:00:00.000'},
    ]
    t = _tables([])
    rep = _apply_run(monkeypatch, t, [_rental_vehicle(vin, home)], library=lib, locations=locs,
                     booking_source=mod.StaticBookingSource(rows), run_date='2026-10-03',
                     window_days=1)
    assert rep['totals']['failed'] == 0 and rep['stats'].get('days_unknown_booking_location') == 1
    assert t['coverage'].items == {} and t['trips'].items == {}


# ── W2: rental miles follow ADP's booked-share rule, and every booking fits ──
# Mutants: C2W2-m1 rental miles from the route again; C2W2-m2 a day whose trips
# all dropped is covered.

def _rental_day(monkeypatch, start, end, vin='MRDN0000000000886'):
    lib, locs, home = _two_rental_locations()
    rows = [{'outcome': 'fulfilled', 'vin': vin, 'location_id': home,
             'start_at': f'2026-10-01 {start}:00.000', 'end_at': f'2026-10-01 {end}:00.000'}]
    return mod.plan_writes_for_vehicle(_rental_vehicle(vin, home), '2026-10-02', 1, library=lib,
                                       locations=locs, booking_source=mod.StaticBookingSource(rows),
                                       stats={})


def test_a_45_minute_booking_gets_its_trip_inside_it(monkeypatch):
    plan = _rental_day(monkeypatch, '15:00', '15:45')
    trips = [p for p in plan if p['kind'] == 'trip']
    assert len(trips) == 1 and [p['action'] for p in plan if p['kind'] == 'coverage'] == ['put']
    lo = _dt.datetime(2026, 10, 1, 15, 0, tzinfo=_dt.timezone.utc).timestamp() * 1000
    assert lo <= trips[0]['startTime'] and trips[0]['endTime'] <= lo + 45 * 60 * 1000


def test_a_rental_days_miles_follow_the_booked_share(monkeypatch):
    duty = mod.load_duty_cycle()['demo-rental-carshare']
    window_h = duty['operating_hours'][1] - duty['operating_hours'][0]
    for start, end, hours in (('15:00', '19:00', 4.0), ('08:00', '22:00', 14.0)):
        plan = _rental_day(monkeypatch, start, end)
        trips = [p for p in plan if p['kind'] == 'trip']
        km = sum(float(p['distance']) for p in trips)
        want_mi = duty['trips_per_day'] * duty['miles_per_trip'] * min(1.0, hours / window_h)
        # Stored in km (review cycle 3 C1): miles x 1.609344, stamped.
        assert abs(km - want_mi * 1.609344) <= 0.01, (start, end, km, want_mi)
        assert {p.get('distanceUnit') for p in trips} == {'km'}


def test_a_driving_day_whose_trips_all_drop_is_not_covered(monkeypatch):
    real = mod.load_duty_cycle

    def _slow(*a, **k):
        d = {k2: dict(v) for k2, v in real(*a, **k).items()}
        d['demo-field-service']['avg_speed_mph'] = 0.2            # no trip fits its slot
        return d
    monkeypatch.setattr(mod, 'load_duty_cycle', _slow)
    stats: dict = {}
    lib, locs, loc_id = _lib_and_locs()
    plan = mod.plan_writes_for_vehicle(dict(_RV, locationId=loc_id), '2026-10-03', 1,
                                       library=lib, locations=locs, stats=stats)  # Fri 10-02
    assert plan == [] and stats.get('days_all_trips_dropped') == 1


# ── W4: the delete-then-undo on an extend range and on ids already present ───
# Mutants: C2W4-m1 delete only for put ranges; C2W4-m2 delete only new ids.

def test_an_extend_failing_part_way_removes_its_rows_then_shrinks(monkeypatch):
    _rate_one(monkeypatch)
    log: list = []
    t = _tables(log)
    own = {'vehicleId': _RV['vehicleId'], 'coverageKey': 'backfill#2026-09-01',
           'fromDate': '2026-09-01', 'untilDate': '2026-09-28',
           'writer': mod.WRITER, 'writerVersion': mod.WRITER_VERSION, 'updatedAt': 'x'}
    t['coverage'].items[(own['vehicleId'], own['coverageKey'])] = dict(own)
    plan = _plan(intervals=[own])
    assert [p['action'] for p in plan if p['kind'] == 'coverage'] == ['extend']
    t['trips'].fail_after = 2
    _patch_count(monkeypatch, t)
    out = mod._execute_plan(plan, stage='staging', tables=t, ddb_client=None)
    assert out['failed']
    assert t['trips'].items == {} and t['safety_events'].items == {}
    assert t['coverage'].items[(own['vehicleId'], own['coverageKey'])]['untilDate'] == '2026-09-28'
    shrink = [i for i, e in enumerate(log) if e[0] == 'coverage' and e[1] == 'update_item']
    assert log.index(('trips', 'batch_delete')) < shrink[-1]


def test_a_failed_put_range_also_removes_ids_that_were_already_there(monkeypatch):
    t = _tables([])
    plan = _plan()
    old = next(p for p in plan if p['kind'] == 'trip')
    t['trips'].items[(old['tripId'],)] = mod._strip_kind(old)     # an orphan from a killed run
    t['trips'].fail_after = 1
    _patch_count(monkeypatch, t)
    out = mod._execute_plan(plan, stage='staging', tables=t, ddb_client=None,
                            existing_ids={old['tripId']})
    assert out['failed'] and t['trips'].items == {} and t['coverage'].items == {}



# ══ Review cycle 3 (2026-10-10) ════════════════════════════════════════════════

# ── C1: trips store km and km/h, stamped ─────────────────────────────────────
# Mutant C3C1-m: the conversion dropped (miles stored unstamped, read as km).

def test_depot_trips_store_km_and_kmh_stamped(monkeypatch):
    _rate_one(monkeypatch)
    lib, _, loc_id = _lib_and_locs()
    plan = _plan()
    trips = [p for p in plan if p['kind'] == 'trip']
    events = [p for p in plan if p['kind'] == 'safety_event']
    route_mi = float(lib['routes'][loc_id]['routes'][0]['distance_miles'])
    mph = mod.load_duty_cycle()['demo-field-service']['avg_speed_mph']
    assert trips and events
    for t in trips:
        assert t.get('distanceUnit') == 'km'
        assert float(t['distance']) == pytest.approx(route_mi * 1.609344, abs=0.001)
        assert float(t['totalDistance']) == float(t['distance'])
        assert float(t['averageSpeed']) == pytest.approx(mph * 1.609344, abs=0.15)
        assert float(t['maxSpeed']) >= float(t['averageSpeed'])
    by_trip = {t['tripId']: t for t in trips}
    for e in events:
        assert float(e['speed']) <= float(by_trip[e['tripId']]['maxSpeed']) + 0.1


# ── C2: a trip already there keeps its events ────────────────────────────────
# Mutants: C3C2-m1 every planned event written again; C3C2-m2 events after trips.

def test_a_driver_change_never_rewrites_past_events(monkeypatch):
    _rate_one(monkeypatch)
    _, _, loc_id = _lib_and_locs()
    t = _tables([])
    own = _own('2026-07-07', '2026-10-05')
    t['coverage'].items[(own['vehicleId'], own['coverageKey'])] = dict(own)
    v = dict(_RV, locationId=loc_id, assignedDriverId='DRV-OLD')
    _apply_run(monkeypatch, t, [v], mode='topup', run_date='2026-10-06')
    events1 = {k: dict(e) for k, e in t['safety_events'].items.items()}
    assert events1
    rep = _apply_run(monkeypatch, t, [dict(v, assignedDriverId='DRV-NEW')], mode='topup',
                     run_date='2026-10-07')
    assert rep['totals']['failed'] == 0
    for k, e in events1.items():
        assert t['safety_events'].items[k] == e, 'a covered day\u2019s events must not change'
    trips = {x['tripId']: x for x in t['trips'].items.values()}
    for e in t['safety_events'].items.values():
        assert e.get('driverId') == trips[e['tripId']].get('driverId')
    assert rep['totals']['events_written'] == sum(
        1 for e in t['safety_events'].items.values() if e['driverId'] == 'DRV-NEW')


def test_a_ranges_events_are_written_before_its_trips(monkeypatch):
    _rate_one(monkeypatch)
    log: list = []
    t = _tables(log)
    _patch_count(monkeypatch, t)
    out = mod._execute_plan(_plan(), stage='staging', tables=t, ddb_client=None)
    assert not out['failed'] and out['events_written'] > 0
    assert log.index(('safety_events', 'batch_put')) < log.index(('trips', 'batch_put'))


def test_rerunning_a_repaired_day_writes_nothing(monkeypatch):
    _rate_one(monkeypatch)
    log: list = []
    t = _tables(log)
    _patch_count(monkeypatch, t)
    mod._execute_plan(_plan(), stage='staging', tables=t, ddb_client=None)
    del t['trips'].items[sorted(t['trips'].items)[0]]
    for _ in range(2):                                  # repair, then re-run the repaired day
        plan = _plan(intervals=list(t['coverage'].items.values()),
                     trips=list(t['trips'].items.values()))
        snapshot = (dict(t['trips'].items), dict(t['safety_events'].items),
                    dict(t['coverage'].items))
        out = mod._execute_plan(plan, stage='staging', tables=t, ddb_client=None,
                                existing_ids={k[0] for k in t['trips'].items})
        assert not out['failed']
    assert (out['trips_written'], out['events_written']) == (0, 0)
    assert (dict(t['trips'].items), dict(t['safety_events'].items),
            dict(t['coverage'].items)) == snapshot


# ── W1: the bookings query's date bounds ─────────────────────────────────────
# Mutants: C3W1-m1 the lookback and start dates swapped; C3W1-m2 no lookback.

_BOOKING_COLS = ['request_id', 'fleet_id', 'location_id', 'requested_at', 'start_at', 'end_at',
                 'booking_type', 'lead_time_days', 'outcome', 'vin', 'event_id']


class _WhereAthena:
    """A fake Athena that applies the prefetch query's fleet and date predicates."""

    def __init__(self, rows):
        self.rows, self.sent = rows, {}

    def start_query_execution(self, **kw):
        self.sent.update(kw)
        return {'QueryExecutionId': 'q1'}

    def get_query_execution(self, **kw):
        return {'QueryExecution': {'Status': {'State': 'SUCCEEDED'}}}

    def get_query_results(self, **kw):
        fleet, lb, end, start = (p.strip("'") for p in self.sent['ExecutionParameters'])
        keep = [r for r in self.rows if r['fleet_id'] == fleet and lb <= r['start_at'][:10] <= end
                and r['end_at'][:10] >= start]
        data = [{'Data': [{'VarCharValue': c} for c in _BOOKING_COLS]}]
        data += [{'Data': [{'VarCharValue': '' if r.get(c) is None else str(r[c])}
                           for c in _BOOKING_COLS]} for r in keep]
        return {'ResultSet': {'ResultSetMetadata': {'ColumnInfo': [{'Label': c} for c in _BOOKING_COLS]},
                              'Rows': data}}


def test_the_bookings_query_sends_its_exact_parameters(monkeypatch):
    fake = _WhereAthena([])
    monkeypatch.setattr(mod.boto3, 'client', lambda *a, **k: fake)
    mod.AthenaBookingSource(stage='staging', account='123456789012').prefetch(
        'demo-rental-carshare', '2026-07-01', '2026-10-01')
    assert fake.sent['ExecutionParameters'] == [
        "'demo-rental-carshare'", "'2026-06-01'", "'2026-10-01'", "'2026-07-01'"]


def test_a_rental_on_rent_since_before_the_window_is_planned(monkeypatch):
    lib, locs, home = _two_rental_locations()
    vin = 'MRDN0000000000887'
    base = {'fleet_id': 'demo-rental-carshare', 'location_id': home, 'requested_at': '',
            'booking_type': 'rental', 'lead_time_days': '1', 'event_id': None}
    rows = [dict(base, request_id='R-LONG', outcome='fulfilled', vin=vin,
                 start_at='2026-09-25 09:00:00.000', end_at='2026-10-08 09:00:00.000'),
            dict(base, request_id='R-AWAY', outcome='turned_away', vin=None,      # settles 10-05
                 start_at='2026-10-05 10:00:00.000', end_at='2026-10-05 12:00:00.000')]
    fake = _WhereAthena(rows)
    monkeypatch.setattr(mod.boto3, 'client', lambda *a, **k: fake)
    t = _tables([])
    rep = _apply_run(monkeypatch, t, [_rental_vehicle(vin, home)], library=lib, locations=locs,
                     booking_source=mod.AthenaBookingSource(stage='staging', account='123456789012'),
                     run_date='2026-10-06', window_days=1)
    assert rep['totals']['failed'] == 0
    assert _trip_days(t) == ['2026-10-05'], 'a rental on rent since 09-25 must drive on 10-05'


# ── W3: a turnover day carries each segment's booked share ───────────────────
# Mutant C3W3-m: the share capped per day instead of per segment.

def test_a_turnover_days_miles_are_summed_per_segment(monkeypatch):
    lib, locs, home = _two_rental_locations()
    vin = 'MRDN0000000000888'
    rows = [{'outcome': 'fulfilled', 'vin': vin, 'location_id': home,
             'start_at': '2026-10-01 00:00:00.000', 'end_at': '2026-10-01 12:00:00.000'},
            {'outcome': 'fulfilled', 'vin': vin, 'location_id': home,
             'start_at': '2026-10-01 13:00:00.000', 'end_at': '2026-10-02 00:00:00.000'}]
    plan = mod.plan_writes_for_vehicle(_rental_vehicle(vin, home), '2026-10-02', 1, library=lib,
                                       locations=locs, booking_source=mod.StaticBookingSource(rows))
    duty = mod.load_duty_cycle()['demo-rental-carshare']
    window_h = duty['operating_hours'][1] - duty['operating_hours'][0]
    want_mi = duty['trips_per_day'] * duty['miles_per_trip'] * (
        min(1.0, 12 / window_h) + min(1.0, 11 / window_h))
    km = sum(float(p['distance']) for p in plan if p['kind'] == 'trip')
    assert km == pytest.approx(want_mi * 1.609344, abs=0.05)    # miles rounded to 0.01 per trip



# ══ Review cycle 4 (2026-10-10) ════════════════════════════════════════════════

# ── C1: never a trip whose events are gone ───────────────────────────────────
# Mutants: C4C1-m1 the undo deletes events before trips; C4C1-m2 a trip already
# there never gets its missing events; C4C1-m3 such an event keeps today's driver.

def _events_by_trip(tables):
    out: dict = {}
    for e in tables['safety_events'].items.values():
        out.setdefault(e['tripId'], []).append(e)
    return out


def test_a_failed_trip_delete_leaves_each_remaining_trip_its_events(monkeypatch):
    _rate_one(monkeypatch)
    t = _tables([])
    t['trips'].fail_after = 3
    t['trips'].fail_delete = True
    _patch_count(monkeypatch, t)
    out = mod._execute_plan(_plan(), stage='staging', tables=t, ddb_client=None)
    assert out['failed'] and len(t['trips'].items) == 3
    have = _events_by_trip(t)
    assert all(have.get(k[0]) for k in t['trips'].items), 'a trip left without its events'


def test_a_trip_already_there_gets_its_missing_events_with_its_own_driver(monkeypatch):
    _rate_one(monkeypatch)
    _, _, loc_id = _lib_and_locs()
    t = _tables([])
    own = _own('2026-07-07', '2026-10-05')
    t['coverage'].items[(own['vehicleId'], own['coverageKey'])] = dict(own)
    v = dict(_RV, locationId=loc_id, assignedDriverId='DRV-OLD')
    _apply_run(monkeypatch, t, [v], mode='topup', run_date='2026-10-06')
    lost = sorted(t['safety_events'].items)[:3]
    gone = {k: t['safety_events'].items.pop(k) for k in lost}       # a failed undo's damage
    rep = _apply_run(monkeypatch, t, [dict(v, assignedDriverId='DRV-NEW')], mode='topup',
                     run_date='2026-10-06')
    assert rep['totals']['failed'] == 0
    for k, e in gone.items():
        assert t['safety_events'].items.get(k, {}).get('driverId') == 'DRV-OLD', k
    trips = {x['tripId']: x for x in t['trips'].items.values()}
    assert all(e['driverId'] == trips[e['tripId']]['driverId']
               for e in t['safety_events'].items.values())


# ── W3: events whose trip neither exists nor is planned are removed ──────────
# Mutants: C4W3-m1 no sweep; C4W3-m2 the sweep also takes another writer's events.

def test_orphan_events_of_this_writer_are_removed_and_counted(monkeypatch):
    _, _, loc_id = _lib_and_locs()
    t = _tables([])
    ts = int(_dt.datetime(2026, 10, 2, 15, tzinfo=_dt.timezone.utc).timestamp() * 1000)
    for i in range(3):                       # a killed run's events, then the inputs moved
        t['safety_events'].items[(f'ORPHAN{i}',)] = {
            'eventId': f'ORPHAN{i}', 'tripId': f'GONE{i}', 'vehicleId': _RV['vehicleId'],
            'timestamp': ts + i, 'writer': mod.WRITER, 'writerVersion': 'v1.old'}
    t['safety_events'].items[('LIVE1',)] = {
        'eventId': 'LIVE1', 'tripId': 'FLINK-TRIP', 'vehicleId': _RV['vehicleId'],
        'timestamp': ts, 'writer': 'flink'}
    rep = _apply_run(monkeypatch, t, [dict(_RV, locationId=loc_id)])
    assert rep['totals']['failed'] == 0 and rep['stats'].get('orphan_events_removed') == 3
    assert not any(k[0].startswith('ORPHAN') for k in t['safety_events'].items)
    assert ('LIVE1',) in t['safety_events'].items
    trip_ids = {k[0] for k in t['trips'].items}
    assert all(e['tripId'] in trip_ids for e in t['safety_events'].items.values()
               if e.get('writer') == mod.WRITER)


# ── W1: the event's stored speed is km/h, in both fields ─────────────────────
# Mutants: C4W1-m1 `speed` left in mph; C4W1-m2 `signal_values.speed` left in mph.

def test_event_speeds_are_stored_in_kmh(monkeypatch):
    _rate_one(monkeypatch)
    plan = _plan()
    trips = {p['tripId']: p for p in plan if p['kind'] == 'trip'}
    events = [p for p in plan if p['kind'] == 'safety_event']
    assert events
    for e in events:
        mph = float(e['speed']) / 1.609344
        cap = max(16, int(float(trips[e['tripId']]['maxSpeed']) / 1.609344 + 0.05))
        assert abs(mph - round(mph)) <= 0.04 and 15 <= round(mph) <= cap, (e['speed'], cap)
        assert float(e['signal_values']['speed']) == float(e['speed'])
