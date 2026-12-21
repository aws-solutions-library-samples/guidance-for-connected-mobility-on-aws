"""Live verification of the vehicle write and per-vehicle alert fleet checks.

issues/2026-10-01-vehicle-write-and-alert-routes-no-fleet-check. Skipped unless
LIVE_TESTS=1. Run it on its own: other test modules in this directory stub boto3.

    LIVE_TESTS=1 python3 -m pytest test_vehicle_fleet_scope_live.py -v

Invokes the deployed main_api Lambda directly with synthetic Cognito claims, so it
tests the guard in the deployed package (API Gateway and Cognito are skipped).

Writes: creates two throwaway vehicles (`VEH-FSCHECK-*`, connectionStatus
`disconnected`, so the vehicles-stream availability listener ignores them), one in
the operator's fleet and one in a fleet the operator does not hold. Every PUT and
DELETE in this file targets a throwaway, so a broken guard can only damage a
throwaway. Both are removed at the end whatever the outcome. Real vehicles are only
read (the alert GETs).

Since 2026-10-21 the throwaways sit in two demo fleets (demo-city-public,
demo-field-service), which show in pickers and dashboards. A run killed before its
`finally` leaves `VEH-FSCHECK-*` rows there: delete them by that prefix.
"""
from __future__ import annotations

import json
import os
import time

import pytest

pytestmark = pytest.mark.skipif(os.environ.get('LIVE_TESTS') != '1', reason='LIVE_TESTS=1 not set')

REGION = os.environ.get('LIVE_AWS_REGION', 'us-west-2')
STAGE = os.environ.get('LIVE_STAGE', 'staging')
UI_STACK = f'cms-{STAGE}-ui'

# Demo fleets since 2026-10-21: the FLEET-MERIDIAN-ONBOARD / -OFFBOARD fleets these named were
# emptied on 2026-10-06 and retired (issues/2026-10-21-staging-empty-fleets/).
OWN_FLEET = 'demo-city-public'
OTHER_FLEET = 'demo-field-service'
OWN_REAL = 'MRDN0000000000001'      # demo-city-public
OTHER_REAL = 'MRDN0000001000001'  # demo-field-service
MISSING = 'VEH-FSCHECK-DOES-NOT-EXIST'

OPERATOR = {'cognito:groups': 'fleet-operator', 'custom:fleetIds': OWN_FLEET}
ADMIN = {'cognito:groups': 'platform-admin'}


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

    def _invoke(method, path, claims, body=None):
        event = {
            'httpMethod': method, 'path': path, 'headers': {},
            'queryStringParameters': None, 'pathParameters': None,
            'body': json.dumps(body) if body is not None else None,
            'requestContext': {'authorizer': {'claims': {
                'sub': 'fscheck-live', 'email': 'fscheck-live@example.com', **claims}}},
        }
        resp = lam.invoke(FunctionName=function_name, Payload=json.dumps(event).encode())
        out = json.loads(resp['Payload'].read())
        return out['statusCode'], json.loads(out['body'])
    return _invoke


@pytest.fixture(scope='module')
def throwaways(aws, env):
    """Two throwaway vehicles: (own_fleet_id, other_fleet_id). Removed afterwards."""
    ddb = aws.resource('dynamodb')
    vehicles = ddb.Table(env['VEHICLES_TABLE_NAME'])
    enrollment = ddb.Table(env['FLEET_ENROLLMENT_TABLE_NAME'])
    stamp = str(int(time.time()))
    own, other = f'VEH-FSCHECK-OWN-{stamp}', f'VEH-FSCHECK-OTHER-{stamp}'
    for vid, fleet in ((own, OWN_FLEET), (other, OTHER_FLEET)):
        vehicles.put_item(
            Item={'vehicleId': vid, 'vin': vid.replace('-', '')[:17], 'fleetId': fleet,
                  'make': 'Meridian', 'model': 'fleet-scope-live-check', 'color': 'white',
                  'status': 'test', 'connectionStatus': 'disconnected'},
            ConditionExpression='attribute_not_exists(vehicleId)')
    try:
        yield own, other
    finally:
        for vid in (own, other):
            vehicles.delete_item(Key={'vehicleId': vid})
            for fleet in (OWN_FLEET, OTHER_FLEET):
                enrollment.delete_item(Key={'PK': f'FLEET#{fleet}', 'SK': f'VEHICLE#{vid}'})


def _row(aws, env, vid):
    return aws.resource('dynamodb').Table(env['VEHICLES_TABLE_NAME']).get_item(
        Key={'vehicleId': vid}, ConsistentRead=True).get('Item')


@pytest.mark.parametrize('suffix', ['safety-alerts', 'maintenance-alerts'])
def test_alert_reads(invoke, suffix):
    status, body = invoke('GET', f'/api/v1/vehicles/{OWN_REAL}/{suffix}', OPERATOR)
    assert status == 200 and body.get('vehicleId', OWN_REAL) == OWN_REAL, (status, body)
    status, body = invoke('GET', f'/api/v1/vehicles/{OTHER_REAL}/{suffix}', OPERATOR)
    assert status == 403, (status, body)
    status, body = invoke('GET', f'/api/v1/vehicles/{MISSING}/{suffix}', OPERATOR)
    assert status == 403, (status, body)


def test_put(aws, env, invoke, throwaways):
    own, other = throwaways
    status, body = invoke('PUT', f'/api/v1/vehicles/{own}', OPERATOR, {'entry': {'color': 'fscheck-own'}})
    assert status == 200, (status, body)
    assert _row(aws, env, own)['color'] == 'fscheck-own'

    status, body = invoke('PUT', f'/api/v1/vehicles/{other}', OPERATOR, {'entry': {'color': 'fscheck-other'}})
    assert status == 403, (status, body)
    assert _row(aws, env, other)['color'] == 'white'

    # The takeover: pull the other fleet's vehicle into the operator's fleet.
    status, body = invoke('PUT', f'/api/v1/vehicles/{other}', OPERATOR, {'entry': {'fleetId': OWN_FLEET}})
    assert status == 403, (status, body)
    assert _row(aws, env, other)['fleetId'] == OTHER_FLEET

    # Moving own vehicle into a fleet the operator does not hold.
    status, body = invoke('PUT', f'/api/v1/vehicles/{own}', OPERATOR, {'entry': {'fleetId': OTHER_FLEET}})
    assert status == 403, (status, body)
    assert _row(aws, env, own)['fleetId'] == OWN_FLEET

    status, body = invoke('PUT', f'/api/v1/vehicles/{MISSING}', OPERATOR, {'entry': {'color': 'x'}})
    assert status == 403, (status, body)


def test_delete(aws, env, invoke, throwaways):
    own, other = throwaways
    status, body = invoke('DELETE', f'/api/v1/vehicles/{other}', OPERATOR)
    assert status == 403, (status, body)
    assert _row(aws, env, other) is not None

    status, body = invoke('DELETE', f'/api/v1/vehicles/{MISSING}', OPERATOR)
    assert status == 403, (status, body)

    status, body = invoke('DELETE', f'/api/v1/vehicles/{own}', OPERATOR)
    assert status == 200, (status, body)
    assert _row(aws, env, own) is None


def test_admin_unchanged(invoke):
    status, body = invoke('GET', f'/api/v1/vehicles/{OTHER_REAL}/safety-alerts', ADMIN)
    assert status == 200, (status, body)
    status, body = invoke('DELETE', f'/api/v1/vehicles/{MISSING}', ADMIN)
    assert status == 404, (status, body)
