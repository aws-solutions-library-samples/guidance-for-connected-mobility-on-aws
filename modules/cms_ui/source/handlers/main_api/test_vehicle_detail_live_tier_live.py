"""Live verification of liveTier and fleetType on GET /api/v1/vehicles/{id}.

Issue: issues/2026-10-21-vehicle-page-no-tire-pressure/report.md
Warning: review cycle 1 part A, Warning 2 (no live verification of the stubbed read).

SKIP by default; opt in with:

    LIVE_TESTS=1 python3 -m pytest test_vehicle_detail_live_tier_live.py -v -s

Run from ``modules/cms_ui/source/handlers/main_api/``, beside the other ``*_live.py`` checks.  Do NOT run this file in batch with the other
handler tests in this directory — they stub boto3 at import time, which makes
real AWS calls fail.

Checks (read-only):

  L1: a vehicle whose vehicleId appears as the ``sk`` on a
      ``planDate='roster'`` row with ``state='live'`` in the
      cms-staging-storage-live-plan table → ``liveTier == {'onRoster': True}``
      AND ``fleetType`` equals the fleet record's value.

  L2: a vehicle whose vehicleId does NOT appear on the roster
      → ``liveTier == {'onRoster': False}``.

The test discovers one roster vehicle and one non-roster vehicle from the live
tables at runtime rather than hard-coding vehicle IDs, so it stays green even
as the roster changes.

No writes.  Invokes the Lambda directly (bypassing API Gateway and Cognito),
using synthetic platform-admin claims.

``-s`` prints each Lambda's billed duration.
"""
from __future__ import annotations

import base64
import json
import os
import re

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get('LIVE_TESTS') != '1',
    reason='LIVE_TESTS=1 not set',
)

REGION = os.environ.get('LIVE_AWS_REGION', 'us-west-2')
STAGE = os.environ.get('LIVE_STAGE', 'staging')
UI_STACK = f'cms-{STAGE}-ui'
LIVE_PLAN_TABLE = f'cms-{STAGE}-storage-live-plan'
VEHICLES_TABLE_ENV = 'VEHICLES_TABLE_NAME'   # read from Lambda env

_DURATION = re.compile(r'Duration: ([0-9.]+) ms')
_ADMIN = {'cognito:groups': 'platform-admin'}


# ── AWS / Lambda fixtures ────────────────────────────────────────────────────

@pytest.fixture(scope='module')
def aws():
    import boto3
    if not hasattr(boto3, 'session') or type(boto3).__name__ == 'MagicMock':
        pytest.skip(
            'boto3 is stubbed by another test module; '
            'run this file on its own: LIVE_TESTS=1 python3 -m pytest '
            'test_vehicle_detail_live_tier_live.py -v -s',
        )
    return boto3.session.Session(region_name=REGION)


@pytest.fixture(scope='module')
def function_name(aws):
    """Physical name of the FleetAPIFunction Lambda in the staging stack."""
    cfn = aws.client('cloudformation')
    for page in cfn.get_paginator('list_stack_resources').paginate(StackName=UI_STACK):
        for res in page['StackResourceSummaries']:
            if (res['ResourceType'] == 'AWS::Lambda::Function'
                    and res['LogicalResourceId'].startswith('FleetAPIFunction')):
                return res['PhysicalResourceId']
    pytest.fail(f'FleetAPIFunction not found in {UI_STACK}')


@pytest.fixture(scope='module')
def lam_env(aws, function_name):
    """Environment variables of the deployed Lambda."""
    cfg = aws.client('lambda').get_function_configuration(FunctionName=function_name)
    return cfg.get('Environment', {}).get('Variables', {})


@pytest.fixture(scope='module')
def invoke(aws, function_name):
    """Callable that invokes the Lambda with a synthetic API-Gateway event."""
    lam = aws.client('lambda')

    def _invoke(vehicle_id: str, claims: dict) -> tuple[int, dict]:
        event = {
            'httpMethod': 'GET',
            'path': f'/api/v1/vehicles/{vehicle_id}',
            'headers': {},
            'queryStringParameters': None,
            'pathParameters': {'vehicleId': vehicle_id},
            'body': None,
            'requestContext': {
                'authorizer': {
                    'claims': {
                        'sub': f'live-tier-test-{vehicle_id}',
                        'email': 'live-tier-test@example.com',
                        **claims,
                    }
                }
            },
        }
        resp = lam.invoke(
            FunctionName=function_name,
            Payload=json.dumps(event).encode(),
            LogType='Tail',
        )
        log = base64.b64decode(resp.get('LogResult', '')).decode(errors='replace')
        m = _DURATION.search(log)
        print(f'  GET /api/v1/vehicles/{vehicle_id} [{claims.get("cognito:groups")}]'
              f' {m.group(1) if m else "?"} ms')
        out = json.loads(resp['Payload'].read())
        body = json.loads(out.get('body', '{}'))
        return out.get('statusCode', 0), body

    return _invoke


# ── Data fixtures ────────────────────────────────────────────────────────────

def _scan_first_page(table, **kwargs):
    """Return the first page of a DynamoDB scan (enough for fixture discovery)."""
    resp = table.scan(**kwargs)
    return resp.get('Items', [])


@pytest.fixture(scope='module')
def roster_vehicle_id(aws, lam_env) -> str:
    """vehicleId of a vehicle on the live roster (state='live').

    Reads the live-plan table directly to discover a roster entry.  If none is
    found the test is skipped rather than failing — an empty roster is a data
    problem, not a code problem.
    """
    from boto3.dynamodb.conditions import Key
    ddb = aws.resource('dynamodb', region_name=REGION)
    table = ddb.Table(LIVE_PLAN_TABLE)
    # Query the roster partition (all pages); a Scan with Limit applies the limit
    # BEFORE the filter and can return nothing on a table with many plan items.
    items, kwargs = [], {'KeyConditionExpression': Key('planDate').eq('roster')}
    while True:
        resp = table.query(**kwargs)
        items.extend(i for i in resp.get('Items', []) if i.get('state') == 'live')
        if 'LastEvaluatedKey' not in resp:
            break
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
    if not items:
        pytest.skip(f'no state=live roster rows found in {LIVE_PLAN_TABLE}')
    return items[0]['sk']


@pytest.fixture(scope='module')
def non_roster_vehicle_id(aws, lam_env, roster_vehicle_id) -> str:
    """vehicleId of a managed vehicle that is NOT on the live roster.

    Scans the vehicles table for a vehicle in any fleet, then confirms it has
    no live roster row.  If no such vehicle is found the test is skipped.
    """
    ddb = aws.resource('dynamodb', region_name=REGION)
    vehicles_table_name = lam_env.get(VEHICLES_TABLE_ENV)
    if not vehicles_table_name:
        pytest.skip(f'{VEHICLES_TABLE_ENV} not set in Lambda env')
    vtable = ddb.Table(vehicles_table_name)
    items = _scan_first_page(
        vtable,
        ProjectionExpression='vehicleId',
        Limit=50,
    )
    lp_table = ddb.Table(LIVE_PLAN_TABLE)
    for item in items:
        vid = item.get('vehicleId')
        if not vid or vid == roster_vehicle_id:
            continue
        # Check it has no live roster row
        resp = lp_table.get_item(
            Key={'planDate': 'roster', 'sk': vid},
            ProjectionExpression='#st',
            ExpressionAttributeNames={'#st': 'state'},
        )
        if resp.get('Item', {}).get('state') != 'live':
            return vid
    pytest.skip('could not find a non-roster managed vehicle in the staging tables')


# ── Tests ────────────────────────────────────────────────────────────────────

def test_l1_roster_vehicle_has_on_roster_true_and_fleet_type(invoke, roster_vehicle_id, aws, lam_env):
    """L1: a vehicle on the roster returns liveTier={'onRoster': True}.

    Also asserts fleetType equals the vehicle's fleet record's ``fleetType``,
    read directly from the fleets table.

    Read-only: no writes.  Issues a single Lambda invocation.
    """
    status, body = invoke(roster_vehicle_id, _ADMIN)
    assert status == 200, f'expected 200, got {status}: {body}'
    vehicle = body.get('vehicle', {})
    assert 'liveTier' in vehicle, (
        f"'liveTier' missing from vehicle detail for {roster_vehicle_id!r}; "
        f"vehicle keys: {list(vehicle.keys())}"
    )
    assert vehicle['liveTier'] == {'onRoster': True}, (
        f"expected {{'onRoster': True}} for a roster vehicle, "
        f"got {vehicle['liveTier']!r}.  "
        f"Possible causes: Lambda not yet deployed with this change; "
        f"roster vehicle {roster_vehicle_id!r} moved off the live roster between "
        f"fixture discovery and invocation."
    )
    assert 'fleetType' in vehicle, (
        f"'fleetType' missing from vehicle detail for {roster_vehicle_id!r}; "
        f"expected the fleet record's fleetType to be surfaced"
    )
    fleet = aws.resource('dynamodb', region_name=REGION).Table(lam_env['FLEETS_TABLE_NAME']).get_item(
        Key={'fleetId': vehicle['fleetId']}).get('Item') or {}
    assert vehicle['fleetType'] == fleet.get('fleetType'), (
        f"fleetType {vehicle['fleetType']!r} != fleet record's {fleet.get('fleetType')!r}"
    )


def test_l2_non_roster_vehicle_has_on_roster_false(invoke, non_roster_vehicle_id):
    """L2: a vehicle NOT on the roster returns liveTier={'onRoster': False}.

    Read-only.
    """
    status, body = invoke(non_roster_vehicle_id, _ADMIN)
    assert status == 200, f'expected 200, got {status}: {body}'
    vehicle = body.get('vehicle', {})
    assert 'liveTier' in vehicle, (
        f"'liveTier' missing from vehicle detail for {non_roster_vehicle_id!r}"
    )
    assert vehicle['liveTier'] == {'onRoster': False}, (
        f"expected {{'onRoster': False}} for a non-roster vehicle, "
        f"got {vehicle['liveTier']!r}"
    )
