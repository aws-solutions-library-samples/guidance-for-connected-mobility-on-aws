"""Live verification of Fix Group 19 (the server half of Group 8's write gate).

issues/2026-09-29-dtc-clear-and-injection-truth-model (DTC spec), Group 8 security review
Warning 1 + Cycle 2's companion-route finding. Skipped unless LIVE_TESTS=1. Run on its own:
other test modules in this directory stub boto3.

    LIVE_TESTS=1 python3 -m pytest test_dtc_write_caller_role_live.py -v -s

Invokes the deployed main_api Lambda directly with synthetic Cognito claims (API Gateway and
Cognito are skipped), same pattern as test_fleet_scope_second_pass_live.py.

No writes that matter. All three checks use a caller already scoped to the right fleet, so the
request body is engineered to fail validation AFTER the role check for an allowed caller:
PATCH /dtcs/{id} with an empty body resolves `relatedServiceId` to '' (no DynamoDB write
observed as a side effect worth asserting on, but the route's own 200/404 path is enough to
show the role check passed); PATCH /maintenance-alerts/{id} with an empty body hits the
route's own `400 status is required` after the role check, so a 403 vs non-403 is the signal,
never a real status flip; POST .../schedule-service with a nonexistent dtcId resolves to the
route's own 404 for an allowed caller. A refused caller gets 403 before any of that runs.
"""
from __future__ import annotations

import base64
import json
import os
import re

import pytest

pytestmark = pytest.mark.skipif(os.environ.get('LIVE_TESTS') != '1', reason='LIVE_TESTS=1 not set')

REGION = os.environ.get('LIVE_AWS_REGION', 'us-west-2')
STAGE = os.environ.get('LIVE_STAGE', 'staging')
UI_STACK = f'cms-{STAGE}-ui'

# MRDN0000000000015 / demo-city-public, and its one real OPEN maintenance alert — both
# already used read-only by test_fleet_scope_second_pass_live.py, so their shape is known.
# (The fleet was FLEET-MERIDIAN-ONBOARD until it was emptied on 2026-10-06 and retired;
# issues/2026-10-21-staging-empty-fleets/.)
OWN_FLEET = 'demo-city-public'
OWN_VEHICLE = 'MRDN0000000000015'
# The alert is looked up per run (fixture `own_alert`): the fixed id this file used,
# 30638fd0-3501-468a-b6a6-af12ec33e16d, no longer exists (checked 2026-10-21).
# A dtcId that does not exist on OWN_VEHICLE — the route's own "not found" path for an
# allowed caller, never reached by a denied one.
NO_SUCH_DTC = 'DTC-FSCHECK-GROUP19-DOES-NOT-EXIST'

DISPATCHER_ONLY = {'cognito:groups': 'dispatcher', 'custom:fleetIds': OWN_FLEET}
OPERATOR = {'cognito:groups': 'fleet-operator', 'custom:fleetIds': OWN_FLEET}

_DURATION = re.compile(r'Duration: ([0-9.]+) ms')


def _is_refusal(body):
    """True for either 403 the deployed main_api gives a dispatcher-only caller.

    Since this file was written the general read-only gate (`_deny_viewer`: every group
    except platform-admin and fleet-operator) answers first with 'Read-only access'; the
    per-route 'requires fleet-operator or platform-admin' message is reached only if that
    gate is bypassed. Either way the dispatcher is refused, which is the property here
    (re-checked 2026-10-21, issues/2026-10-21-staging-empty-fleets/).
    """
    error = body.get('error', '')
    return error == 'Read-only access' or 'fleet-operator or platform-admin' in error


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
def own_alert(aws, function_name):
    """An OPEN maintenance alert on OWN_VEHICLE, read from the table the Lambda uses."""
    env = aws.client('lambda').get_function_configuration(
        FunctionName=function_name)['Environment']['Variables']
    table = aws.resource('dynamodb').Table(env['MAINTENANCE_ALERTS_TABLE_NAME'])
    kw = {'FilterExpression': 'vehicleId = :v AND #s = :open',
          'ExpressionAttributeNames': {'#s': 'status'},
          'ExpressionAttributeValues': {':v': OWN_VEHICLE, ':open': 'OPEN'},
          'ProjectionExpression': 'alertId'}
    ids = []
    while True:
        resp = table.scan(**kw)
        ids += [i['alertId'] for i in resp['Items']]
        if 'LastEvaluatedKey' not in resp:
            break
        kw['ExclusiveStartKey'] = resp['LastEvaluatedKey']
    if not ids:
        pytest.fail(f'fixture: {OWN_VEHICLE} has no OPEN maintenance alert')
    return sorted(ids)[0]


@pytest.fixture(scope='module')
def invoke(aws, function_name):
    lam = aws.client('lambda')

    def _invoke(method, path, claims, body=None):
        event = {
            'httpMethod': method, 'path': path, 'headers': {},
            'queryStringParameters': {}, 'pathParameters': None,
            'body': json.dumps(body) if body is not None else json.dumps({}),
            'requestContext': {'authorizer': {'claims': {
                'sub': 'fg19check-live', 'email': 'fg19check-live@example.com', **claims}}},
        }
        resp = lam.invoke(FunctionName=function_name, Payload=json.dumps(event).encode(), LogType='Tail')
        log = base64.b64decode(resp.get('LogResult', '')).decode(errors='replace')
        m = _DURATION.search(log)
        print(f'  {method} {path} [{claims.get("cognito:groups")}] '
              f'{m.group(1) if m else "?"} ms')
        out = json.loads(resp['Payload'].read())
        return out['statusCode'], json.loads(out['body'])
    return _invoke


def test_dispatcher_only_is_refused_on_dtc_clear(invoke):
    """A dispatcher-only caller, scoped to the vehicle's own fleet, must be refused."""
    status, body = invoke(
        'PATCH', f'/api/v1/vehicles/{OWN_VEHICLE}/dtcs/{NO_SUCH_DTC}', DISPATCHER_ONLY)
    assert status == 403, body
    assert _is_refusal(body), body


def test_same_fleet_operator_passes_the_role_check_on_dtc_clear(invoke):
    """A same-fleet operator must pass the role check (reaches the route's own
    not-found path for a dtcId that was never real — not a 403)."""
    status, body = invoke(
        'PATCH', f'/api/v1/vehicles/{OWN_VEHICLE}/dtcs/{NO_SUCH_DTC}', OPERATOR)
    assert status != 403, (status, body)
    assert 'fleet-operator or platform-admin' not in body.get('error', ''), body


def test_dispatcher_only_is_refused_on_schedule_service(invoke):
    status, body = invoke(
        'POST', f'/api/v1/vehicles/{OWN_VEHICLE}/dtcs/{NO_SUCH_DTC}/schedule-service',
        DISPATCHER_ONLY, body={'notes': 'fg19 live check'})
    assert status == 403, body
    assert _is_refusal(body), body


def test_same_fleet_operator_passes_the_role_check_on_schedule_service(invoke):
    status, body = invoke(
        'POST', f'/api/v1/vehicles/{OWN_VEHICLE}/dtcs/{NO_SUCH_DTC}/schedule-service',
        OPERATOR, body={'notes': 'fg19 live check'})
    assert status != 403, (status, body)
    assert 'fleet-operator or platform-admin' not in body.get('error', ''), body


def test_dispatcher_only_is_refused_on_maintenance_alert_patch(invoke, own_alert):
    """A dispatcher-only caller must be refused before the route reads the alert at all —
    an empty body would otherwise 400 for an allowed caller; a 403 here can only be the
    role check, since the alert and vehicle both resolve for OWN_FLEET."""
    status, body = invoke('PATCH', f'/api/v1/maintenance-alerts/{own_alert}', DISPATCHER_ONLY)
    assert status == 403, body
    assert _is_refusal(body), body


def test_same_fleet_operator_passes_the_role_check_on_maintenance_alert_patch(invoke, own_alert):
    """A same-fleet operator must pass the role check — reaches the route's own
    `status is required` 400 on an empty body, never the role-check 403. No status
    flip: an empty body never reaches update_item."""
    status, body = invoke('PATCH', f'/api/v1/maintenance-alerts/{own_alert}', OPERATOR)
    assert status == 400 and body.get('error') == 'status is required', (status, body)
