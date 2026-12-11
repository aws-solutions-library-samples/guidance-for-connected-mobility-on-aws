"""Live verification of the fleet-scope second pass.

issues/2026-10-01-fleet-scope-second-pass. Skipped unless LIVE_TESTS=1. Run it on
its own: other test modules in this directory stub boto3.

    LIVE_TESTS=1 python3 -m pytest test_fleet_scope_second_pass_live.py -v -s

Invokes the deployed main_api Lambda directly with synthetic Cognito claims (API
Gateway and Cognito are skipped) and compares what a scoped caller gets with the
real tables read directly.

No writes. The two write routes are checked with bodies that fail validation AFTER
the fleet check: a refused caller gets 403, an allowed caller gets the route's own
400. So a broken guard would still change nothing (POST names a model that does not
exist; PATCH sends no `status`).

`-s` prints each request's Lambda billed duration, for the read-cost note.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time

import pytest

pytestmark = pytest.mark.skipif(os.environ.get('LIVE_TESTS') != '1', reason='LIVE_TESTS=1 not set')

REGION = os.environ.get('LIVE_AWS_REGION', 'us-west-2')
STAGE = os.environ.get('LIVE_STAGE', 'staging')
UI_STACK = f'cms-{STAGE}-ui'

# Demo fleets since 2026-10-21: the three fleets these named were emptied on 2026-10-06 and
# retired (issues/2026-10-21-staging-empty-fleets/). OWN + SECOND hold 950 vehicles, under the
# vehicle-list check's limit of 1000.
OWN = 'demo-city-public'
SECOND = 'demo-lastmile-delivery'
OTHER = 'demo-field-service'
OWN_VEHICLE = 'MRDN0000000000001'      # demo-city-public
OTHER_VEHICLE = 'MRDN0000001000001'  # demo-field-service

OP = {'cognito:groups': 'fleet-operator', 'custom:fleetIds': OWN}
OP_TWO = {'cognito:groups': 'fleet-operator', 'custom:fleetIds': f'{OWN},{SECOND}'}
ADMIN = {'cognito:groups': 'platform-admin'}

_DURATION = re.compile(r'Duration: ([0-9.]+) ms')


@pytest.fixture(scope='module')
def aws():
    import boto3
    if not hasattr(boto3, 'session') or type(boto3).__name__ == 'MagicMock':
        pytest.skip('boto3 is stubbed by another test module; run this file on its own')
    return boto3.session.Session(region_name=REGION)


@pytest.fixture(scope='module')
def function_name(aws):
    cfn = aws.client('cloudformation')
    for page in cfn.get_paginator('list_stack_resources').paginate(StackName=UI_STACK):
        for res in page['StackResourceSummaries']:
            if (res['ResourceType'] == 'AWS::Lambda::Function'
                    and res['LogicalResourceId'].startswith('FleetAPIFunction')):
                return res['PhysicalResourceId']
    pytest.fail(f'no FleetAPIFunction in {UI_STACK}')


@pytest.fixture(scope='module')
def env(aws, function_name):
    return aws.client('lambda').get_function_configuration(FunctionName=function_name)['Environment']['Variables']


@pytest.fixture(scope='module')
def invoke(aws, function_name):
    lam = aws.client('lambda')

    def _invoke(method, path, claims, body=None, qs=None):
        event = {
            'httpMethod': method, 'path': path, 'headers': {},
            'queryStringParameters': qs, 'pathParameters': None,
            'body': json.dumps(body) if body is not None else None,
            'requestContext': {'authorizer': {'claims': {
                'sub': 'fscheck2-live', 'email': 'fscheck2-live@example.com', **claims}}},
        }
        resp = lam.invoke(FunctionName=function_name, Payload=json.dumps(event).encode(), LogType='Tail')
        log = base64.b64decode(resp.get('LogResult', '')).decode(errors='replace')
        m = _DURATION.search(log)
        print(f'  {method} {path} {qs or ""} [{claims.get("cognito:groups")}] '
              f'{m.group(1) if m else "?"} ms')
        out = json.loads(resp['Payload'].read())
        return out['statusCode'], json.loads(out['body'])
    return _invoke


def _scan_all(table, **kw):
    items = []
    while True:
        resp = table.scan(**kw)
        items.extend(resp.get('Items', []))
        if 'LastEvaluatedKey' not in resp:
            return items
        kw['ExclusiveStartKey'] = resp['LastEvaluatedKey']


_WINDOW_7D_MS = 7 * 86_400_000
_NOW_MS = int(time.time() * 1000)


@pytest.fixture(scope='module')
def truth(aws, env):
    ddb = aws.resource('dynamodb')
    vehicles = _scan_all(ddb.Table(env['VEHICLES_TABLE_NAME']), ProjectionExpression='vehicleId, fleetId')
    fleet_of = {v['vehicleId']: v.get('fleetId') for v in vehicles}
    alerts = _scan_all(ddb.Table(env['MAINTENANCE_ALERTS_TABLE_NAME']), ProjectionExpression='alertId, vehicleId')
    own_ids = {v for v, f in fleet_of.items() if f == OWN}
    events = _scan_all(ddb.Table(env['SAFETY_EVENTS_TABLE_NAME']), ProjectionExpression='vehicleId, #ts',
                       ExpressionAttributeNames={'#ts': 'timestamp'})
    return {
        'fleet_of': fleet_of,
        'own_ids': own_ids,
        'two_fleet_ids': {v for v, f in fleet_of.items() if f in (OWN, SECOND)},
        'alerts': alerts,
        'own_alerts': [a for a in alerts if a.get('vehicleId') in own_ids],
        # An alert on an existing vehicle in some fleet the operator does not hold.
        # Newest first, as the route sorts them, inside the route's default 7d window
        # (epoch ms since issues/2026-10-18-safety-alerts-time-range-and-severity; before
        # that fix the window was a no-op). An event crossing the edge mid-run: re-run.
        'own_event_ts': sorted((int(e['timestamp']) for e in events
                                if e.get('vehicleId') in own_ids and 'timestamp' in e
                                and int(e['timestamp']) >= _NOW_MS - _WINDOW_7D_MS), reverse=True),
        'other_alert': next(a for a in alerts if fleet_of.get(a.get('vehicleId')) not in (None, OWN)),
    }


def test_vehicle_list(invoke, truth):
    assert len(truth['two_fleet_ids']) <= 1000, (
        f"fixture: {OWN} + {SECOND} hold {len(truth['two_fleet_ids'])} vehicles, over this "
        "check's limit of 1000; pick a smaller SECOND fleet")
    status, body = invoke('GET', '/api/v1/vehicles', OP_TWO, qs={'limit': '1000'})
    assert status == 200, body
    got = {v['vehicleId'] for v in body['vehicles']}
    assert got == truth['two_fleet_ids'] and body['total'] == len(got), (len(got), body['total'])
    status, body = invoke('GET', '/api/v1/vehicles', OP_TWO, qs={'fleetId': OTHER})
    assert status == 403, body
    status, body = invoke('GET', '/api/v1/vehicles', ADMIN, qs={'limit': '1000'})
    assert status == 200 and body['total'] == len(truth['fleet_of']), body.get('total')


def test_vehicle_create_checked_before_validation(invoke):
    entry = {'producer': 'meridian', 'modelManifestName': 'FSCHECK-NO-SUCH-MODEL', 'vin': 'FSCHECK0000000001'}
    status, body = invoke('POST', '/api/v1/vehicles', OP, body={'entry': {**entry, 'fleetId': OTHER}})
    assert status == 403, body
    status, body = invoke('POST', '/api/v1/vehicles', OP, body={'entry': entry})
    assert status == 403, body
    status, body = invoke('POST', '/api/v1/vehicles', OP, body={'entry': {**entry, 'fleetId': OWN}})
    assert status == 400 and 'Unknown modelManifestName' in body['error'], body


def test_safety_alert_list(invoke, truth):
    status, body = invoke('GET', '/api/v1/safety-alerts', OP)
    assert status == 200, body
    assert {a.get('vehicleId') for a in body['alerts']} <= truth['own_ids']
    # Page 1 is exactly the operator's newest events (issues/2026-10-01-safety-alerts-operator-scan).
    assert truth['own_event_ts'], 'fixture: the operator fleet has no safety events'
    got = [int(a['timestamp']) for a in body['alerts']]
    assert got == truth['own_event_ts'][:20], (got[:3], truth['own_event_ts'][:3])
    assert body['hasNextPage'] == (len(truth['own_event_ts']) > 20)
    status, body = invoke('GET', '/api/v1/safety-alerts', OP, qs={'page': '3', 'limit': '10'})
    assert status == 200 and [int(a['timestamp']) for a in body['alerts']] == truth['own_event_ts'][20:30], body
    status, body = invoke('GET', '/api/v1/safety-alerts', OP, qs={'fleetId': OTHER})
    assert status == 403, body
    status, body = invoke('GET', '/api/v1/safety-alerts', ADMIN)
    assert status == 200, body


def test_maintenance_alert_list_and_stats(invoke, truth):
    status, body = invoke('GET', '/api/v1/maintenance-alerts', OP, qs={'limit': '100'})
    assert status == 200, body
    assert {a.get('vehicleId') for a in body['alerts']} <= truth['own_ids']
    assert body['total'] == len(truth['own_alerts']), (body['total'], len(truth['own_alerts']))
    status, body = invoke('GET', '/api/v1/maintenance-alerts', OP, qs={'fleetId': OTHER})
    assert status == 403, body

    status, body = invoke('GET', '/api/v1/maintenance-alerts/stats', OP)
    assert status == 200 and body['total'] == len(truth['own_alerts']), body
    status, body = invoke('GET', '/api/v1/maintenance-alerts/stats', ADMIN)
    assert status == 200 and body['total'] == len(truth['alerts']), body


def test_maintenance_alert_patch_checked_before_validation(invoke, truth):
    own_alert = truth['own_alerts'][0]['alertId']
    other_alert = truth['other_alert']['alertId']
    status, body = invoke('PATCH', f'/api/v1/maintenance-alerts/{other_alert}', OP, body={})
    assert status == 403, body
    status, body = invoke('PATCH', '/api/v1/maintenance-alerts/FSCHECK-NO-SUCH-ALERT', OP, body={})
    assert status == 403, body
    status, body = invoke('PATCH', f'/api/v1/maintenance-alerts/{own_alert}', OP, body={})
    assert status == 400 and body['error'] == 'status is required', body


def test_fleet_wide_safety_events(invoke, truth):
    status, body = invoke('GET', '/api/v1/safety-events', OP)
    assert status == 200, body
    assert body['events'] and {e.get('vehicleId') for e in body['events']} <= truth['own_ids']
    status, body = invoke('GET', '/api/v1/safety-events', OP, qs={'vehicleId': OTHER_VEHICLE})
    assert status == 403, body
    status, body = invoke('GET', '/api/v1/safety-events', OP, qs={'vehicleId': OWN_VEHICLE})
    assert status == 200, body
    status, body = invoke('GET', '/api/v1/safety-events', OP, qs={'driverId': 'DRV-FSCHECK-DOES-NOT-EXIST'})
    assert status == 403, body
    status, body = invoke('GET', '/api/v1/safety-events', ADMIN)
    assert status == 200 and body['events'], body
