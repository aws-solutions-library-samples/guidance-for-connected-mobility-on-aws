"""Live checks for issue 2026-10-24-fi-queue-incomplete-carshare. Skipped unless LIVE_TESTS=1.

Every AWS call here is a read (DynamoDB Query/Scan, Lambda Invoke of a GET route with
synthetic fleet-operator claims, Lambda ListFunctions).

    LIVE_TESTS=1 python3 -m pytest test_fi_action_queue_carshare_live.py -v -s

Two parts:

* ``TestRowFilterOnRealDynamoDB`` runs this checkout's fi_action_queue against the real
  staging tables, so it can run before a deploy. For every CMS fleet and every screen's
  query, real DynamoDB returns exactly the rows the filter is meant to keep, and the route's
  answer equals its answer over the unfiltered partition. (moto: tests/fi_queue_prefilter_moto_cases.py.)
* ``TestDeployedRoute`` invokes the deployed CMS API Lambda. Its overview tests
  (``-k overview``) need the deploy that ships the overview follow-up (``view``); before it they
  fail on the missing ``view`` field. Run it after the main_api deploy
  that ships the fix; before that deploy car-share answers ``queue_incomplete`` and it fails.
  For every fleet and every feature screen the answer is complete, inside the time budget,
  holds only that fleet's Findings, and matches this checkout's answer. A no-feature answer too
  large for one Lambda response is withheld for its size, not cut off mid-read.
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from unittest import mock

import pytest

pytestmark = pytest.mark.skipif(os.environ.get('LIVE_TESTS') != '1', reason='LIVE_TESTS=1 not set')

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

REGION = os.environ.get('LIVE_AWS_REGION', 'us-west-2')
STAGE = os.environ.get('LIVE_STAGE', 'staging')
FUNCTION_PREFIX = f'cms-{STAGE}-ui-FleetAPIFunction'
# Each screen's request (issue report § "What each screen asks for").
FEATURE_SCREENS = {
    'cost panel': {'feature': 'cost'},
    'recalls panel': {'feature': 'recall,warranty'},
    'rebalancing panel': {'feature': 'rebalancing'},
    'service panel + KPI band': {'feature': 'fleet-health'},
    'faults tab': {'feature': 'fleet-health', 'status': 'pending'},
}
# The overview's tiles and the Warranty page since the overview follow-up (issue
# overview-followup/brief.md D4). A no-feature full answer is no screen's request any more.
OVERVIEW_SCREENS = {
    'overview cost tile': {'feature': 'cost', 'view': 'summary'},
    'overview utilization tile': {'feature': 'rebalancing', 'view': 'summary'},
    'overview recalls tile': {'feature': 'recall', 'view': 'summary'},
    'overview warranty tile': {'feature': 'warranty', 'view': 'summary'},
    'overview activity tile': {'view': 'activity'},
    'overview action queue tile': {'view': 'top'},
    'warranty page': {'feature': 'recall', 'status': 'pending'},
}
ALL_SCREENS = {'(no screen) full, no feature': {}, **FEATURE_SCREENS, **OVERVIEW_SCREENS}
# Inside API Gateway's 29 s with room for the network to the caller.
MAX_DURATION_MS = 25_000
_DUR = re.compile(r'\tDuration: ([0-9.]+) ms')


@pytest.fixture(scope='module')
def q():
    import fi_action_queue
    return fi_action_queue


@pytest.fixture(scope='module')
def aws():
    import boto3
    return boto3.session.Session(region_name=REGION)


@pytest.fixture(scope='module')
def ddb(aws):
    return aws.resource('dynamodb')


@pytest.fixture(scope='module')
def names(q):
    return q.table_names({'DEPLOYMENT_STAGE': STAGE})


def _every_page(call, **kwargs):
    out = []
    while True:
        page = call(**kwargs)
        out.extend(page.get('Items', []))
        if 'LastEvaluatedKey' not in page:
            return out
        kwargs['ExclusiveStartKey'] = page['LastEvaluatedKey']


@pytest.fixture(scope='module')
def fleets(ddb):
    return sorted(i['fleetId'] for i in _every_page(ddb.Table(f'cms-{STAGE}-storage-fleets').scan,
                                                    ProjectionExpression='fleetId'))


class _Recording:
    def __init__(self, table):
        self.table, self.returned = table, []

    def query(self, **kw):
        out = self.table.query(**kw)
        self.returned.extend(i['finding_id'] for i in out.get('Items', []))
        return out


class _Snapshot:
    """Serves one fleet's unfiltered partition, ignoring any FilterExpression."""

    def __init__(self, rows):
        self.rows = rows

    def query(self, **kw):
        assert all(r['fleet_id'] == kw['ExpressionAttributeValues'][':pk'] for r in self.rows)
        return {'Items': list(self.rows)}


def _operator(q, fleet):
    return q.Caller(groups=frozenset({'fleet-operator'}), fleet_ids=(fleet,), unscoped=False,
                    read_only=False, sub='fiq-carshare-live')


def _tables(ddb, names, findings_table):
    return {'findings_table': findings_table, 'actions_table': ddb.Table(names['actions']),
            'runs_table': ddb.Table(names['runs']), 'rules_table': ddb.Table(names['rules'])}


def _local(q, ddb, names, fleet, rows, query, now, with_filter=True):
    """This checkout's answer for one fleet. A laptop is not the Lambda, so the read budget is
    lifted here; the deployed route's budget is checked in TestDeployedRoute."""
    findings = _Recording(ddb.Table(names['findings'])) if with_filter else _Snapshot(rows)
    with mock.patch.object(q, 'READ_BUDGET_SECONDS', 600.0), mock.patch.object(q, 'MAX_RESPONSE_BYTES', 10 ** 10):
        resp = q.read_queue(_operator(q, fleet), dict(query), _tables(ddb, names, findings), None, now)
    return json.loads(resp['body']), getattr(findings, 'returned', None)


def _keeps(row, features, now_iso, decisions_only=False):
    def s(v):
        return isinstance(v, str) and bool(v)
    if not s(row.get('finding_id')) or not s(row.get('headline')):
        return True
    if decisions_only and not isinstance(row.get('recommended_action'), dict):
        return False
    if not isinstance(row.get('recommended_action'), dict) and s(row.get('expires_at')) \
            and row['expires_at'] <= now_iso:
        return False
    if not features:
        return True
    rules = {'cost': ('fleet.cost.', 'agent-fi-cost'), 'warranty': ('fleet.warranty.', None),
             'recall': ('fleet.recall.', 'agent-fi-recall-warranty'),
             'rebalancing': ('fleet.rebalance.', 'agent-fi-rebalancing'),
             'fleet-health': ('fleet.health.', 'agent-fi-fleet-health'),
             'health': ('health.', 'agent-2-vehicle-health')}
    kind = row.get('finding_kind') if isinstance(row.get('finding_kind'), str) else None
    agent = row.get('agent_id') if isinstance(row.get('agent_id'), str) else None
    return any((kind is not None and kind.startswith(rules[f][0])) or (rules[f][1] and agent == rules[f][1])
               for f in features)


def _partition(ddb, names, fleet):
    return _every_page(ddb.Table(names['findings']).query, IndexName='by_fleet',
                       KeyConditionExpression='fleet_id = :f', ExpressionAttributeValues={':f': fleet})


def _same(a, b):
    key = lambda rows: sorted(json.dumps(r, sort_keys=True, default=str) for r in rows)  # noqa: E731
    return key(a) == key(b)


class TestRowFilterOnRealDynamoDB:
    """AVX's diagnostics component rewrites health Findings every 5 minutes, so each fleet is
    compared only when its partition read the same before and after the filtered reads."""

    # Plus two no-screen queries: `health` (no screen asks for it; admin all-fleets was a 5.43 MB
    # payload on 2026-10-24, near the guard) and `warranty`
    # alone (its rule has no agent, so the filter must not carry an unused #fqagent).
    SCREENS = {**ALL_SCREENS, '(no screen) health': {'feature': 'health'},
               '(no screen) warranty': {'feature': 'warranty'}}

    def test_filtered_answer_equals_unfiltered_on_every_fleet_and_screen(self, q, ddb, names, fleets):
        for fleet in fleets:
            for attempt in range(4):
                now = datetime.now(timezone.utc)
                before = _partition(ddb, names, fleet)
                answers = {}
                for screen, query in self.SCREENS.items():
                    t0 = time.perf_counter()
                    with_filter, returned = _local(q, ddb, names, fleet, None, query, now)
                    secs = time.perf_counter() - t0
                    without, _ = _local(q, ddb, names, fleet, before, query, now, with_filter=False)
                    answers[screen] = (with_filter, returned, secs, without)
                after = _partition(ddb, names, fleet)
                if _same(before, after):
                    break
                print(f'  {fleet}: partition changed during the check; again ({attempt + 1})')
            else:
                pytest.fail(f'{fleet}: partition kept changing; re-run')
            for screen, query in self.SCREENS.items():
                with_filter, returned, secs, without = answers[screen]
                features = query['feature'].split(',') if query.get('feature') else None
                expected = {r['finding_id'] for r in before
                            if _keeps(r, features, q._iso(now), decisions_only=query.get('view') == 'top')}
                print(f'  {screen:32s} {fleet:26s} partition={len(before):5d} returned={len(returned):5d} '
                      f'items={len(with_filter["items"]):5d} {secs:5.1f}s from here')
                assert sorted(returned) == sorted(expected), (fleet, screen, sorted(set(returned) ^ expected)[:10])
                # `agents` and `asOf` come from the run records, which AVX's diagnostics component
                # rewrites every 5 minutes; the filter only touches the Findings read.
                strip = lambda b: {k: v for k, v in b.items() if k not in ('agents', 'asOf')}  # noqa: E731
                assert strip(with_filter) == strip(without), (fleet, screen)
                assert with_filter['queueState'] != 'unavailable', (fleet, screen, with_filter.get('reason'))


@pytest.fixture(scope='module')
def function_name(aws):
    lam = aws.client('lambda')
    found = [f['FunctionName'] for page in lam.get_paginator('list_functions').paginate()
             for f in page['Functions'] if f['FunctionName'].startswith(FUNCTION_PREFIX)]
    assert len(found) == 1, found
    return found[0]


@pytest.fixture(scope='module')
def invoke(aws, function_name):
    lam = aws.client('lambda')

    def _invoke(claims, qs, method='GET'):
        # Invoking the function directly with synthetic claims skips the Cognito authorizer
        # and API Gateway's access log. That is acceptable for reads only: a live write must go
        # through the deployed API Gateway with a real token, so it is attributable.
        assert method == 'GET', 'live writes must go through API Gateway, not a direct invoke'
        event = {'httpMethod': method, 'path': '/api/v1/fleet-intelligence/actions', 'headers': {},
                 'queryStringParameters': qs or None, 'pathParameters': None, 'body': None,
                 'requestContext': {'authorizer': {'claims': {
                     'sub': 'fiq-carshare-live', 'email': 'fiq-carshare-live@example.invalid', **claims}}}}
        resp = lam.invoke(FunctionName=function_name, Payload=json.dumps(event).encode(), LogType='Tail')
        log = base64.b64decode(resp.get('LogResult', '')).decode(errors='replace')
        raw = resp['Payload'].read()
        assert not resp.get('FunctionError'), (resp.get('FunctionError'), raw[:500], log[-1500:])
        out = json.loads(raw)
        dur = _DUR.search(log)
        # len(raw) is the Lambda payload, what Lambda's 6 MB limit and the route's guard
        # (lambda_body_bytes, plus a few header bytes) count; not len(json.dumps(body)).
        return out['statusCode'], json.loads(out['body']), (float(dur.group(1)) if dur else None), log, len(raw)
    return _invoke


class TestDeployedRoute:
    @pytest.mark.parametrize('screen', sorted(FEATURE_SCREENS))
    def test_every_feature_screen_reads_complete_for_every_fleet(self, q, ddb, names, fleets, invoke, screen):
        query = FEATURE_SCREENS[screen]
        for fleet in fleets:
            status, body, ms, log, payload = invoke({'cognito:groups': 'fleet-operator', 'custom:fleetIds': fleet}, query)
            print(f'  {screen:26s} {fleet:26s} {body["queueState"]:15s} items={len(body["items"]):5d} '
                  f'payload {payload / 1e6:5.2f} MB (guard {q.MAX_RESPONSE_BYTES / 1e6} MB) {ms} ms')
            assert status == 200
            assert body['queueState'] in ('data', 'empty', 'agent_never_ran'), (fleet, body.get('reason'))
            assert ms is not None and ms <= MAX_DURATION_MS, (fleet, ms)
            for attempt in range(3):
                own = {r['finding_id'] for r in _partition(ddb, names, fleet)}
                shown = {i['findingId'] for i in body['items']}
                local, _ = _local(q, ddb, names, fleet, None, query,
                                  datetime.fromisoformat(body['checkedAt'].replace('Z', '+00:00')))
                if shown <= own and shown == {i['findingId'] for i in local['items']}:
                    break
                print(f'  {fleet}: differs from a fresh read; again ({attempt + 1})')
                status, body, ms, log, payload = invoke({'cognito:groups': 'fleet-operator', 'custom:fleetIds': fleet}, query)
            assert shown <= own, (fleet, sorted(shown - own)[:5])  # no other fleet's Findings
            assert shown == {i['findingId'] for i in local['items']}, fleet

    def test_no_feature_answer_is_complete_or_withheld_for_its_size(self, fleets, invoke):
        for fleet in fleets:
            status, body, ms, log, payload = invoke({'cognito:groups': 'fleet-operator', 'custom:fleetIds': fleet}, {})
            print(f'  no feature {fleet:26s} {body["queueState"]:15s} {body.get("reason")} '
                  f'payload {payload / 1e6:5.2f} MB {ms} ms')
            assert status == 200 and ms is not None and ms <= MAX_DURATION_MS, (fleet, ms)
            if body['queueState'] == 'unavailable':
                assert body['reason'] == 'queue_incomplete', (fleet, body['reason'])
                assert 'bytes as Lambda sends it; withheld' in log, (fleet, log[-800:])
                assert 'read budget spent' not in log and 'page backstop' not in log, fleet

    @pytest.mark.parametrize('screen', sorted(OVERVIEW_SCREENS))
    def test_every_overview_screen_reads_complete_for_every_fleet(self, q, ddb, names, fleets, invoke, screen):
        """After the deploy that ships the overview follow-up: every fleet's tile and Warranty page
        answer complete, inside the time budget and the size guard, with only that fleet's
        Findings, and with the same items and counts as this checkout's answer."""
        query = OVERVIEW_SCREENS[screen]
        for fleet in fleets:
            for attempt in range(3):
                status, body, ms, log, payload = invoke(
                    {'cognito:groups': 'fleet-operator', 'custom:fleetIds': fleet}, query)
                print(f'  {screen:28s} {fleet:26s} {body["queueState"]:15s} items={len(body["items"]):4d} '
                      f'itemsTotal={body.get("itemsTotal")} payload {payload / 1e6:5.2f} MB {ms} ms')
                assert status == 200
                assert body.get('view') == query.get('view', 'full'), 'the deployed route predates `view`'
                assert body['queueState'] in ('data', 'empty', 'agent_never_ran'), (fleet, body.get('reason'))
                assert ms is not None and ms <= MAX_DURATION_MS, (fleet, ms)
                assert payload <= q.MAX_RESPONSE_BYTES, (fleet, payload)
                own = {r['finding_id'] for r in _partition(ddb, names, fleet)}
                shown = {i['findingId'] for i in body['items']}
                local, _ = _local(q, ddb, names, fleet, None, query,
                                  datetime.fromisoformat(body['checkedAt'].replace('Z', '+00:00')))
                same = (shown == {i['findingId'] for i in local['items']}
                        and body['itemsTotal'] == local['itemsTotal']
                        and body['summary']['byFeature'] == local['summary']['byFeature'])
                if shown <= own and same:
                    break
                # AVX's diagnostics component rewrites health Findings every 5 minutes.
                print(f'  {fleet}: differs from a fresh read; again ({attempt + 1})')
            assert shown <= own, (fleet, sorted(shown - own)[:5])  # no other fleet's Findings
            assert same, (fleet, screen)

    @pytest.mark.parametrize('screen', sorted(OVERVIEW_SCREENS))
    def test_admin_all_fleets_overview_screens_read_complete(self, q, invoke, screen):
        status, body, ms, log, payload = invoke({'cognito:groups': 'platform-admin'}, OVERVIEW_SCREENS[screen])
        print(f'  admin all fleets {screen:28s} {body["queueState"]:15s} items={len(body["items"]):4d} '
              f'itemsTotal={body.get("itemsTotal")} payload {payload / 1e6:5.2f} MB {ms} ms')
        assert status == 200
        assert body.get('view') == OVERVIEW_SCREENS[screen].get('view', 'full'), 'the deployed route predates `view`'
        assert payload <= q.MAX_RESPONSE_BYTES, payload
        assert body['queueState'] in ('data', 'empty', 'agent_never_ran'), body.get('reason')
        assert ms is not None and ms <= MAX_DURATION_MS, ms

    @pytest.mark.parametrize('screen', sorted(FEATURE_SCREENS))
    def test_admin_all_fleets_feature_screens_read_complete(self, q, invoke, screen):
        status, body, ms, log, payload = invoke({'cognito:groups': 'platform-admin'}, FEATURE_SCREENS[screen])
        print(f'  admin all fleets {screen:26s} {body["queueState"]:15s} items={len(body["items"]):5d} '
              f'payload {payload / 1e6:5.2f} MB (guard {q.MAX_RESPONSE_BYTES / 1e6} MB) {ms} ms')
        assert status == 200
        assert body['queueState'] in ('data', 'empty', 'agent_never_ran'), body.get('reason')
        assert ms is not None and ms <= MAX_DURATION_MS, ms
