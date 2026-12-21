"""Live verification of the fleet-scale safety-alerts read.

issues/2026-10-01-safety-alerts-operator-scan (section "Fleet scale"). Skipped unless
LIVE_TESTS=1. Run it on its own: other test modules in this directory stub boto3.

    LIVE_TESTS=1 ../../../../../deployment/.venv/bin/python -m pytest test_safety_alerts_fleet_scale_live.py -v -s

LIVE_STAGE (default staging) and LIVE_AWS_REGION (default us-west-2) pick the target.

Read-only. Invokes the deployed main_api Lambda with synthetic fleet-operator claims for
the fleet with the most safety events (found from the tables, so fleet renames do not
break it) and checks:

  * pages 1, 3 and a deep page equal the operator's own events read straight from the
    safety-events table, newest first;
  * the read ran in `latest` mode (the `safety-alerts scoped read:` line in the
    invocation's log tail), and page 1 read no more vehicles than can hold one of its 21
    newest events (it prints when the data cannot tell an early stop from none);
  * the latest-event table has its marker and every vehicle with an event has
    `latestTs` at or above its newest event (the property the read relies on).

`-s` prints billed durations and the read stats.

Ground truth applies the route's default 7d window in epoch ms. Until
issues/2026-10-18-safety-alerts-time-range-and-severity the route compared a seconds
threshold, so the window was a no-op and the truth applied none; this module matches the
route only once that fix is deployed. An event written during the run, or one crossing the
window edge, can make a page differ; re-run.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
from collections import Counter
from decimal import Decimal

import pytest

pytestmark = pytest.mark.skipif(os.environ.get('LIVE_TESTS') != '1', reason='LIVE_TESTS=1 not set')

REGION = os.environ.get('LIVE_AWS_REGION', 'us-west-2')
STAGE = os.environ.get('LIVE_STAGE', 'staging')
UI_STACK = f'cms-{STAGE}-ui'
MARKER = '#backfill'

_DURATION = re.compile(r'Billed Duration: ([0-9.]+) ms')
_STATS = re.compile(r'safety-alerts scoped read: (\{.*\})')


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


def _scan_all(table, **kw):
    items = []
    while True:
        resp = table.scan(**kw)
        items.extend(resp.get('Items', []))
        if 'LastEvaluatedKey' not in resp:
            return items
        kw['ExclusiveStartKey'] = resp['LastEvaluatedKey']


@pytest.fixture(scope='module')
def truth(aws, env):
    ddb = aws.resource('dynamodb')
    vehicles = _scan_all(ddb.Table(env['VEHICLES_TABLE_NAME']), ProjectionExpression='vehicleId, fleetId')
    fleet_of = {v['vehicleId']: v.get('fleetId') for v in vehicles}
    events = [e for e in _scan_all(ddb.Table(env['SAFETY_EVENTS_TABLE_NAME']), ProjectionExpression='vehicleId, #ts',
                                   ExpressionAttributeNames={'#ts': 'timestamp'})
              # What vehicleId-timestamp-index holds: string vehicleId, number timestamp.
              if isinstance(e.get('vehicleId'), str) and e['vehicleId'] and isinstance(e.get('timestamp'), Decimal)]
    newest = {}
    for e in events:
        newest[e['vehicleId']] = max(newest.get(e['vehicleId'], e['timestamp']), e['timestamp'])
    # The route's default window (7d, epoch ms).
    cutoff_ms = int(time.time() * 1000) - 7 * 86_400_000
    events = [e for e in events if int(e['timestamp']) >= cutoff_ms]
    per_fleet = Counter(fleet_of.get(e['vehicleId']) for e in events if fleet_of.get(e['vehicleId']))
    assert per_fleet, 'no safety events on any fleet vehicle'
    fleet = per_fleet.most_common(1)[0][0]
    own = {v for v, f in fleet_of.items() if f == fleet}
    own_events = [e for e in events if e['vehicleId'] in own]
    latest_name = env.get('SAFETY_EVENTS_LATEST_TABLE_NAME') or env['SAFETY_EVENTS_TABLE_NAME'] + '-latest'
    latest_rows = _scan_all(ddb.Table(latest_name))
    return {
        'fleet': fleet,
        'own_vehicles': own,
        'own_vehicles_with_events': {e['vehicleId'] for e in own_events},
        'own_ts': sorted((int(e['timestamp']) for e in own_events), reverse=True),
        'newest': newest,
        'latest': {r['vehicleId']: r.get('latestTs') for r in latest_rows if r['vehicleId'] != MARKER},
        'marker': any(r['vehicleId'] == MARKER for r in latest_rows),
        'cutoff_ms': cutoff_ms,
    }


@pytest.fixture(scope='module')
def invoke(aws, function_name):
    lam = aws.client('lambda')

    def _invoke(claims, qs):
        event = {
            'httpMethod': 'GET', 'path': '/api/v1/safety-alerts', 'headers': {},
            'queryStringParameters': qs, 'pathParameters': None, 'body': None,
            'requestContext': {'authorizer': {'claims': {
                'sub': 'sa-fleet-scale-live', 'email': 'sa-fleet-scale-live@example.com', **claims}}},
        }
        resp = lam.invoke(FunctionName=function_name, Payload=json.dumps(event).encode(), LogType='Tail')
        log = base64.b64decode(resp.get('LogResult', '')).decode(errors='replace')
        billed = _DURATION.search(log)
        stats = _STATS.search(log)
        stats = json.loads(stats.group(1)) if stats else None
        print(f'  safety-alerts {qs} {billed.group(1) if billed else "?"} ms billed, stats={stats}')
        out = json.loads(resp['Payload'].read())
        return out['statusCode'], json.loads(out['body']), stats
    return _invoke


def test_latest_table_covers_every_vehicle(truth):
    assert truth['marker'], 'latest-event table has no marker: the read is falling back'
    short = [v for v, ts in truth['newest'].items()
             if truth['latest'].get(v) is None or truth['latest'][v] < ts]
    assert not short, f'{len(short)} vehicle(s) have events newer than latestTs'


def test_pages_match_the_table_and_use_the_latest_mode(invoke, truth):
    op = {'cognito:groups': 'fleet-operator', 'custom:fleetIds': truth['fleet']}
    own_ts = truth['own_ts']
    print(f"  fleet {truth['fleet']}: {len(truth['own_vehicles'])} vehicles, "
          f"{len(truth['own_vehicles_with_events'])} with events, {len(own_ts)} events")

    status, body, stats1 = invoke(op, {'limit': '20', 'page': '1'})
    assert status == 200, body
    assert [int(a['timestamp']) for a in body['alerts']] == own_ts[:20]
    assert body['hasNextPage'] == (len(own_ts) > 20)
    assert {a['vehicleId'] for a in body['alerts']} <= truth['own_vehicles']
    assert stats1 and stats1['mode'] == 'latest', stats1

    status, body, stats = invoke(op, {'limit': '10', 'page': '3'})
    assert status == 200 and [int(a['timestamp']) for a in body['alerts']] == own_ts[20:30], body
    assert stats['mode'] == 'latest'

    # The early stop happened. Page 1 needs the 21 newest events (20 plus one for
    # hasNextPage). The route reads vehicles newest latestTs first (a non-numeric latestTs
    # first of all) and stops at the first one strictly older than the 21st newest event it
    # holds, so it reads at most the vehicles whose latestTs is at or above own_ts[20]
    # (ties included). Without the early stop it reads every vehicle in the window. Not
    # compared with `hinted` (stale vehicles are skipped before any query: review
    # 2026-10-18 W1) nor gated on more than 21 vehicles in the window (a small fleet never
    # opens that gate: review 2026-10-19 C2-S1). Checked after page 3, which pins the 21st
    # row: an event landing at that row between the truth scans and the invoke (or index
    # lag) fails there with the row shown, not here as an early-stop failure (C3-S1).
    def _at_or_above(v, ts):
        lt = truth['latest'][v]
        return not (isinstance(lt, Decimal) and lt.is_finite()) or lt >= ts

    hinted_own = [v for v in truth['own_vehicles'] if v in truth['latest']]
    if len(own_ts) > 20:
        can_hold = [v for v in hinted_own if _at_or_above(v, own_ts[20])]
        assert stats1['queried'] <= len(can_hold), (
            f"early stop: page 1 read {stats1['queried']} vehicles; only {len(can_hold)} can hold "
            f"one of its 21 newest events ({stats1})")
        in_window = [v for v in hinted_own if _at_or_above(v, truth['cutoff_ms'])]
        if len(can_hold) == len(in_window):
            print(f'  early stop not distinguishable: all {len(in_window)} in-window vehicles can hold a page-1 event')
    else:
        print(f'  early stop not checked: {len(own_ts)} events in the window, page 1 reads every vehicle')

    deep = max(1, len(own_ts) // 100)
    status, body, stats = invoke(op, {'limit': '100', 'page': str(deep)})
    assert status == 200
    assert [int(a['timestamp']) for a in body['alerts']] == own_ts[(deep - 1) * 100:deep * 100]
    assert body['hasNextPage'] == (len(own_ts) > deep * 100)
    assert stats['mode'] == 'latest'
