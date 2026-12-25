"""Live verification of GET /api/v1/vehicles/{vehicleId}/findings and the /trips guards
against staging. Spec 2026-09-30-cms-vehicle-detail-ia, Tasks 5.3.alt and 5.2b.
Skipped unless LIVE_TESTS=1.

    LIVE_TESTS=1 python3 -m pytest test_findings_proxy_live.py -v

What each case reaches that the stubbed tests (test_findings_proxy.py) cannot:

1. Through API Gateway with a real Cognito IdToken (kevin.dispatch@example.com,
   fleet-viewer): the deployed route reads AVX's real findings table on its real
   by_vin index, under the Lambda's own role. The answer is compared with an
   independent read of the same table using the same rules, so a field-name or
   index drift between CMS and AVX fails here.
2. A real stale artifact (computed more than a day ago, not yet expired) comes back
   with its stored computed_at, not the request time.
3. A vehicle with no findings answers ok with an empty list.
4-5. The deployed Lambda invoked with synthetic fleet-operator claims (bypasses API
   Gateway; tests the guards in the Lambda): own fleet 200 on /findings and /trips,
   another fleet 403.
6. /trips/{tripId}: a real trip on fleet A's vehicle, requested by fleet B's operator
   through a URL naming a fleet-B vehicle, is refused; fleet A's operator gets it.

Needs AWS credentials for the staging account. Every AWS call is a read, apart from
Lambda Invoke of GET routes.
"""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.skipif(os.environ.get('LIVE_TESTS') != '1', reason='LIVE_TESTS=1 not set')

REGION = os.environ.get('LIVE_AWS_REGION', 'us-west-2')
STAGE = os.environ.get('LIVE_STAGE', 'staging')
UI_STACK = f'cms-{STAGE}-ui'
PASSWORD_SECRET = f'cms-{STAGE}-demo-persona-passwords'
VIEWER = 'kevin.dispatch@example.com'
FINDINGS_TABLE = f'vsa-{STAGE}-avx-findings'
VEHICLES_TABLE = f'cms-{STAGE}-storage-vehicles'
NO_SUCH_FLEET = 'FLEET-LIVE-VERIFY-NONEXISTENT'
STORAGE_ONLY = {'owner_id', 'scope', 'fleet_id', 'vehicle_id', 'vin', 'finding_key', 'inputs_hash',
                'audit_trail', 'cost_usd', 'tokens_used'}


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


@pytest.fixture(scope='module')
def aws():
    import boto3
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
def api_base(aws):
    outputs = aws.client('cloudformation').describe_stacks(StackName=UI_STACK)['Stacks'][0]['Outputs']
    return next(o['OutputValue'] for o in outputs if o['OutputKey'] == 'APIEndpoint').rstrip('/')


@pytest.fixture(scope='module')
def id_token(aws, function_name):
    env = aws.client('lambda').get_function_configuration(FunctionName=function_name)['Environment']['Variables']
    passwords = json.loads(aws.client('secretsmanager').get_secret_value(SecretId=PASSWORD_SECRET)['SecretString'])
    auth = aws.client('cognito-idp').initiate_auth(
        ClientId=env['CLIENT_ID'], AuthFlow='USER_PASSWORD_AUTH',
        AuthParameters={'USERNAME': VIEWER, 'PASSWORD': passwords[VIEWER]},
    )
    return auth['AuthenticationResult']['IdToken']


@pytest.fixture(scope='module')
def vehicles(aws):
    """Every CMS vehicle with a VIN: {vin: {vehicleId, fleetId}}."""
    table = aws.resource('dynamodb').Table(VEHICLES_TABLE)
    out, kwargs = {}, {'ProjectionExpression': 'vehicleId, vin, fleetId'}
    while True:
        page = table.scan(**kwargs)
        for v in page['Items']:
            if v.get('vin'):
                out[v['vin']] = v
        if 'LastEvaluatedKey' not in page:
            return out
        kwargs['ExclusiveStartKey'] = page['LastEvaluatedKey']


@pytest.fixture(scope='module')
def findings_by_vin(aws):
    table = aws.resource('dynamodb').Table(FINDINGS_TABLE)
    out, kwargs = {}, {}
    while True:
        page = table.scan(**kwargs)
        for f in page['Items']:
            out.setdefault(f.get('vin'), []).append(f)
        if 'LastEvaluatedKey' not in page:
            return out
        kwargs['ExclusiveStartKey'] = page['LastEvaluatedKey']


def _expected_ids(rows, fleet_id, now_iso):
    """The route's rules, applied independently to the raw table rows."""
    return sorted(
        f['finding_id'] for f in rows
        if not (isinstance(f.get('expires_at'), str) and f['expires_at'] and f['expires_at'] <= now_iso)
        and (not f.get('fleet_id') or f['fleet_id'] == fleet_id)
    )


def _api_get(api_base, path, token):
    req = urllib.request.Request(f'{api_base}{path}', headers={'Authorization': token})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, json.loads(resp.read())


def _invoke(aws, function_name, path, groups, fleet_ids=None):
    claims = {'email': 'live-verify@example.com', 'cognito:groups': groups}
    if fleet_ids:
        claims['custom:fleetIds'] = fleet_ids
    ev = {'httpMethod': 'GET', 'path': path, 'body': None, 'headers': {}, 'pathParameters': None,
          'queryStringParameters': {}, 'requestContext': {'authorizer': {'claims': claims}}}
    r = aws.client('lambda').invoke(FunctionName=function_name, Payload=json.dumps(ev).encode())
    assert 'FunctionError' not in r, r['Payload'].read()[:500]
    out = json.loads(r['Payload'].read())
    return out['statusCode'], json.loads(out.get('body') or '{}')


@pytest.fixture(scope='module')
def with_finding(vehicles, findings_by_vin):
    """A CMS vehicle with at least one finding the route should show."""
    now = _now_iso()
    for vin, rows in sorted(findings_by_vin.items(), key=lambda kv: str(kv[0])):
        v = vehicles.get(vin)
        if v and v.get('fleetId') and _expected_ids(rows, v['fleetId'], now):
            return v, rows
    pytest.fail('no CMS vehicle has an unexpired finding on staging')


def test_case1_route_matches_an_independent_read_of_the_table(api_base, id_token, with_finding):
    vehicle, rows = with_finding
    now = _now_iso()
    status, body = _api_get(api_base, f"/api/v1/vehicles/{vehicle['vehicleId']}/findings", id_token)
    assert status == 200
    assert body['findingsStatus'] == 'ok', body
    assert body['sourcesChecked'] == ['avx-findings']
    assert sorted(f['findingId'] for f in body['findings']) == _expected_ids(rows, vehicle['fleetId'], now)
    stored = {r['finding_id']: r for r in rows}
    for f in body['findings']:
        assert not STORAGE_ONLY & set(f), f
        assert f['computedAt'] == stored[f['findingId']].get('computed_at')
        assert f['headline'] == stored[f['findingId']]['headline']


def test_case2_a_stale_artifact_keeps_its_own_computed_at(api_base, id_token, vehicles, findings_by_vin):
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=1)).isoformat(timespec='seconds').replace('+00:00', 'Z')
    now_iso = _now_iso()
    for vin, rows in sorted(findings_by_vin.items(), key=lambda kv: str(kv[0])):
        v = vehicles.get(vin)
        if not v or not v.get('fleetId'):
            continue
        shown = set(_expected_ids(rows, v['fleetId'], now_iso))
        stale = [r for r in rows if r['finding_id'] in shown and str(r.get('computed_at', 'z')) < cutoff]
        if stale:
            _, body = _api_get(api_base, f"/api/v1/vehicles/{v['vehicleId']}/findings", id_token)
            got = {f['findingId']: f['computedAt'] for f in body['findings']}
            assert got[stale[0]['finding_id']] == stale[0]['computed_at']
            assert got[stale[0]['finding_id']] < cutoff
            return
    pytest.skip('no unexpired finding older than a day on staging right now')


def test_case3_vehicle_without_findings_is_ok_and_empty(api_base, id_token, vehicles, findings_by_vin):
    v = next((v for vin, v in sorted(vehicles.items()) if vin not in findings_by_vin and v.get('fleetId')), None)
    assert v, 'every CMS vehicle has findings; pick another check'
    status, body = _api_get(api_base, f"/api/v1/vehicles/{v['vehicleId']}/findings", id_token)
    assert status == 200
    assert body['findingsStatus'] == 'ok'
    assert body['findings'] == []
    assert body['checkedAt']
    assert 'reason' not in body


def test_case4_operator_of_the_vehicles_fleet_reads_it_under_the_lambda_role(aws, function_name, with_finding):
    vehicle, _ = with_finding
    status, body = _invoke(aws, function_name, f"/api/v1/vehicles/{vehicle['vehicleId']}/findings",
                           'fleet-operator', vehicle['fleetId'])
    assert status == 200
    assert body['findingsStatus'] == 'ok', body  # 'unavailable' here = the role cannot read the index
    assert body['findings']
    status, body = _invoke(aws, function_name, f"/api/v1/vehicles/{vehicle['vehicleId']}/trips",
                           'fleet-operator', vehicle['fleetId'])
    assert status == 200


def test_case5_operator_of_another_fleet_is_refused(aws, function_name, with_finding):
    vehicle, _ = with_finding
    for suffix in ('findings', 'trips'):
        status, body = _invoke(aws, function_name, f"/api/v1/vehicles/{vehicle['vehicleId']}/{suffix}",
                               'fleet-operator', NO_SUCH_FLEET)
        assert status == 403, (suffix, body)
        assert 'findings' not in body and 'trips' not in body


def test_case6_trip_detail_authorizes_on_the_trips_own_vehicle(aws, function_name, vehicles):
    # A real trip on some vehicle A (fleet X), and a vehicle B in another fleet Y.
    for vin, a in sorted(vehicles.items()):
        if not a.get('fleetId'):
            continue
        status, body = _invoke(aws, function_name, f"/api/v1/vehicles/{a['vehicleId']}/trips", 'platform-admin')
        trips = body.get('trips') or []
        if status == 200 and trips:
            break
    else:
        pytest.fail('no vehicle on staging has a trip')
    trip_id = trips[0]['tripId']
    b = next((v for v in vehicles.values() if v.get('fleetId') and v['fleetId'] != a['fleetId']), None)
    assert b, f"staging has no vehicle outside {a['fleetId']}; case 6 needs two fleets"

    lie, _ = _invoke(aws, function_name, f"/api/v1/vehicles/{b['vehicleId']}/trips/{trip_id}",
                     'fleet-operator', b['fleetId'])
    assert lie == 403
    probe, _ = _invoke(aws, function_name, f"/api/v1/vehicles/{b['vehicleId']}/trips/TRIP-LIVE-VERIFY-NONE",
                       'fleet-operator', b['fleetId'])
    assert probe == 403
    own, body = _invoke(aws, function_name, f"/api/v1/vehicles/{a['vehicleId']}/trips/{trip_id}",
                        'fleet-operator', a['fleetId'])
    assert own == 200, body
