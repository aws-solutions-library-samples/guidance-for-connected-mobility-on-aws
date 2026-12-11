"""Live check L5 of AVX spec 2026-10-27-avx-findings-retention: the Action Queue's paged view
(``view=page``) against real staging DynamoDB. Skipped unless LIVE_TESTS=1.

Every AWS call here is a read: DynamoDB Query/Scan, Lambda ListFunctions, and Lambda Invoke of
the GET route with synthetic claims (as in test_fi_action_queue_carshare_live.py, which also
explains why a direct invoke is acceptable for reads only).

    LIVE_TESTS=1 python3 -m pytest test_fi_action_queue_page_live.py -v -s

Callers: the car-share fleet operator, and a platform admin on "All fleets". Screens: the four
Action Queue panels (cost, recall & warranty, rebalancing, fleet health), each under the Status
buckets "All statuses" (the panel's default) and "Waiting".

* ``TestPagedOnRealDynamoDB`` runs this checkout's read_queue against the real tables. Walking
  every page at limit 200 (the largest page, so the worst case for the size guard) gives exactly
  view=full's items after the panel's recall dedup, the status bucket, the page sort and the
  groups: no item lost, repeated or out of order, no grouped item in any page, groups on page 1
  only, and ``itemsTotal`` and ``summary`` equal to view=full's on every page. Every page is under
  the 5.5 MB guard.
* ``TestDeployedPagedRoute`` walks the same pages on the deployed CMS API Lambda: each page
  answers inside the time budget and the guard, the car-share walk holds only car-share's
  Findings, and the walk equals the expected order from this checkout's view=full read around
  it. The panel's own page size (10) is checked on the first three pages: they are the first 30
  items of the limit-200 walk, with the same groups.

The oracle (recall dedup, page sort) is written out here rather than imported from the code under
test; it mirrors test_fi_action_queue_page.py's helpers. AVX writes Findings while a walk runs
(the fleet-health agent, the diagnostics component every 5 minutes), so a walk is compared only
when view=full read the same before and after it; otherwise it is retried.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from unittest import mock

import pytest

pytestmark = pytest.mark.skipif(os.environ.get('LIVE_TESTS') != '1', reason='LIVE_TESTS=1 not set')

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fi_action_queue as q  # noqa: E402  (stdlib only at import)
from test_fi_action_queue_carshare_live import (  # noqa: E402  (plain helpers, no fixtures)
    _DUR, FUNCTION_PREFIX, MAX_DURATION_MS, REGION, STAGE, _every_page,
)

CARSHARE = os.environ.get('LIVE_CARSHARE_FLEET', 'demo-rental-carshare')
SUB = 'fiq-page-live'
CALLERS = {
    'carshare': {'cognito:groups': 'fleet-operator', 'custom:fleetIds': CARSHARE},
    'admin-all-fleets': {'cognito:groups': 'platform-admin'},
}
# The panels' `features` (ActionQueue.tsx, RecallActionQueue.tsx, RebalanceActionQueue.tsx,
# ServiceDashboard.tsx), joined with "," as actionQueueApi.ts sends them.
SCREENS = {'cost': 'cost', 'recall-warranty': 'recall,warranty', 'rebalancing': 'rebalancing',
           'fleet-health': 'fleet-health'}
STATUSES = ('all', 'pending')
CASES = [(who, screen, status) for who in CALLERS for screen in SCREENS for status in STATUSES]
CASE_IDS = [f'{who}-{screen}-{status}' for who, screen, status in CASES]
LIMIT = 200
PANEL_LIMIT = 10      # ActionQueuePanel.tsx PAGE_SIZE
PANEL_PAGES = 3
MAX_PAGES = 200
ATTEMPTS = 4


# ── The oracle ───────────────────────────────────────────────────────────────

def _awaiting(item):
    return item.get('queueStatus') == 'pending' and not item.get('informational', True)


def _in_bucket(item, status):
    return status == 'all' or _awaiting(item)


def _order(items):
    """Awaiting first, then computedAt newest first (string order; empty last), then findingId."""
    out = sorted(items, key=lambda i: i['findingId'])
    out.sort(key=lambda i: i.get('computedAt') or '', reverse=True)   # stable, '' last
    out.sort(key=lambda i: 0 if _awaiting(i) else 1)
    return out


def _dedup(items):
    """The panel's recall dedup: newest attempt per (vin, campaign_id, item, slot)."""
    seen, out = {}, []
    for item in items:
        ev = next((e for e in item.get('evidence') or []
                   if isinstance(e, dict) and e.get('kind') == 'recall.item'
                   and isinstance(e.get('value'), dict)), None)
        if ev:
            v = ev['value']
            if isinstance(v.get('campaign_id'), str) and isinstance(v.get('item'), str):
                key = (item.get('vin') or '', v['campaign_id'], v['item'],
                       '' if v.get('slot') is None else str(v['slot']))
                attempt = int(v['attempt']) if isinstance(v.get('attempt'), (int, float)) else 0
                prev = seen.get(key)
                if prev and prev[0] >= attempt:
                    continue
                if prev:
                    out = [o for o in out if o['findingId'] != prev[1]]
                seen[key] = (attempt, item['findingId'])
        out.append(item)
    return out


def _fingerprint(full):
    """What a walk depends on: the items' ids, status and sort fields, and the summary."""
    return ([(i['findingId'], i['queueStatus'], i.get('informational'), i.get('computedAt'))
             for i in full['items']], json.dumps(full['summary'], sort_keys=True))


def _check_walk(pages, full, status, label):
    """Assert one walk (list of (body, payload bytes)) against view=full's answer.

    Returns the walk's findingIds, its grouped ids and the largest page's size."""
    deduped = _dedup(full['items'])
    first = pages[0][0]
    groups = first.get('groups')
    assert isinstance(groups, list), (label, 'page 1 carries no groups list')
    grouped = [m for g in groups for m in g['memberIds']]
    assert all(len(g['memberIds']) >= 2 for g in groups), (label, 'a group of fewer than 2')
    assert len(grouped) == len(set(grouped)), (label, 'an item in two groups')
    pending = {i['findingId'] for i in deduped if i['queueStatus'] == 'pending'}
    assert set(grouped) <= pending, (label, sorted(set(grouped) - pending)[:5])
    expected = [i['findingId'] for i in _order([i for i in deduped
                                                if _in_bucket(i, status) and i['findingId'] not in set(grouped)])]
    walk = [i['findingId'] for body, _ in pages for i in body['items']]
    assert len(walk) == len(set(walk)), (label, 'an item on two pages')
    assert not set(walk) & set(grouped), (label, 'a grouped item on a page')
    if walk != expected:
        lost, extra = sorted(set(expected) - set(walk)), sorted(set(walk) - set(expected))
        first_diff = next((n for n, (a, b) in enumerate(zip(walk, expected)) if a != b), None)
        pytest.fail(f'{label}: walk != expected (walk {len(walk)}, expected {len(expected)}, '
                    f'lost {lost[:5]}, extra {extra[:5]}, first difference at {first_diff})')
    for n, (body, size) in enumerate(pages):
        assert body.get('view') == 'page', (label, n)
        assert body['queueState'] in ('data', 'empty', 'agent_never_ran'), (label, n, body.get('reason'))
        assert size <= q.MAX_RESPONSE_BYTES, (label, n, size)
        assert body['itemsTotal'] == len(expected), (label, n, body['itemsTotal'], len(expected))
        assert body['summary'] == full['summary'], (label, n, 'summary differs from view=full')
        assert len(body['items']) <= LIMIT, (label, n)
        if n:
            assert body.get('groups') is None, (label, n, 'groups after page 1')
        assert (body.get('nextCursor') is None) == (n == len(pages) - 1), (label, n, 'nextCursor')
    return walk, grouped, max(size for _, size in pages)


def _walk(call, query, limit=LIMIT, max_pages=MAX_PAGES):
    pages, cursor = [], None
    while True:
        qs = {**query, 'view': 'page', 'limit': str(limit)}
        if cursor:
            qs['cursor'] = cursor
        body, size = call(qs)
        pages.append((body, size))
        cursor = body.get('nextCursor')
        if not cursor or len(pages) >= max_pages:
            return pages


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture(scope='module')
def aws():
    import boto3
    return boto3.session.Session(region_name=REGION)


@pytest.fixture(scope='module')
def ddb(aws):
    return aws.resource('dynamodb')


@pytest.fixture(scope='module')
def names():
    return q.table_names({'DEPLOYMENT_STAGE': STAGE})


@pytest.fixture(scope='module')
def fleets_table(ddb):
    return ddb.Table(f'cms-{STAGE}-storage-fleets')


@pytest.fixture(scope='module')
def invoke(aws):
    """GET only, synthetic claims, straight to the deployed FleetAPIFunction (reads only)."""
    lam = aws.client('lambda')
    found = [f['FunctionName'] for page in lam.get_paginator('list_functions').paginate()
             for f in page['Functions'] if f['FunctionName'].startswith(FUNCTION_PREFIX)]
    assert len(found) == 1, found

    def _invoke(claims, qs):
        event = {'httpMethod': 'GET', 'path': '/api/v1/fleet-intelligence/actions', 'headers': {},
                 'queryStringParameters': qs or None, 'pathParameters': None, 'body': None,
                 'requestContext': {'authorizer': {'claims': {
                     'sub': SUB, 'email': f'{SUB}@example.invalid', **claims}}}}
        resp = lam.invoke(FunctionName=found[0], Payload=json.dumps(event).encode(), LogType='Tail')
        log = base64.b64decode(resp.get('LogResult', '')).decode(errors='replace')
        raw = resp['Payload'].read()
        assert not resp.get('FunctionError'), (resp.get('FunctionError'), raw[:500], log[-1500:])
        out = json.loads(raw)
        dur = _DUR.search(log)
        # len(raw) is what Lambda's 6 MB limit and the route's guard count.
        return out['statusCode'], json.loads(out['body']), (float(dur.group(1)) if dur else None), log, len(raw)
    return _invoke


# ── This checkout against the real tables ────────────────────────────────────


def _caller(who):
    if who == 'carshare':
        return q.Caller(groups=frozenset({'fleet-operator'}), fleet_ids=(CARSHARE,), unscoped=False,
                        read_only=False, sub=SUB)
    return q.Caller(groups=frozenset({'platform-admin'}), fleet_ids=(), unscoped=True,
                    read_only=False, sub=SUB)


def _local(ddb, names, fleets_table, who, query, now, guard):
    """This checkout's answer. A laptop is not the Lambda, so the read budget is lifted; the
    size guard is kept for page reads and lifted for view=full (car-share's full answer is
    over it, which is why the paged view exists)."""
    tables = {'findings_table': ddb.Table(names['findings']), 'actions_table': ddb.Table(names['actions']),
              'runs_table': ddb.Table(names['runs']), 'rules_table': ddb.Table(names['rules'])}
    factory = q._resource_table_factory(ddb, names['findings'], names['actions'])
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(q, 'READ_BUDGET_SECONDS', 600.0))
        if not guard:
            stack.enter_context(mock.patch.object(q, 'MAX_RESPONSE_BYTES', 10 ** 10))
        resp = q.read_queue(_caller(who), dict(query), tables, fleets_table, now, make_fleet_tables=factory)
    assert resp['statusCode'] == 200, resp['body'][:300]
    return json.loads(resp['body']), q.lambda_body_bytes(resp['body'])


def _full(ddb, names, fleets_table, who, feature, now):
    body, _ = _local(ddb, names, fleets_table, who, {'feature': feature}, now, guard=False)
    assert body['queueState'] != 'unavailable', (who, feature, body.get('reason'))
    return body


class TestPagedOnRealDynamoDB:
    @pytest.mark.parametrize('who,screen,status', CASES, ids=CASE_IDS)
    def test_every_page_joins_to_the_full_view(self, ddb, names, fleets_table, who, screen, status):
        feature, label = SCREENS[screen], f'local {who} {screen} {status}'
        for attempt in range(ATTEMPTS):
            now = datetime.now(timezone.utc)
            t0 = time.perf_counter()
            before = _full(ddb, names, fleets_table, who, feature, now)
            pages = _walk(lambda qs: _local(ddb, names, fleets_table, who, qs, now, guard=True),
                          {'feature': feature, 'status': status})
            after = _full(ddb, names, fleets_table, who, feature, now)
            secs = time.perf_counter() - t0
            if _fingerprint(before) == _fingerprint(after):
                break
            print(f'  {label}: view=full changed during the walk; again ({attempt + 1})')
        else:
            pytest.fail(f'{label}: the queue kept changing; re-run')
        walk, grouped, biggest = _check_walk(pages, before, status, label)
        # Items sharing a computedAt with another item: where the findingId tie-break decides.
        ties = sum(n for n in Counter(i.get('computedAt') for b, _ in pages for i in b['items']).values() if n > 1)
        print(f'  {label:40s} pages={len(pages):3d} items={len(walk):5d} grouped={len(grouped):5d} '
              f'groups={len(pages[0][0]["groups"]):3d} full={len(before["items"]):5d} '
              f'computedAt ties={ties:4d} largest page {biggest / 1e6:4.2f} MB '
              f'(guard {q.MAX_RESPONSE_BYTES / 1e6} MB) {secs:6.1f}s')


# ── The deployed route ───────────────────────────────────────────────────────

def _deployed(invoke, who):
    timings = []

    def call(qs):
        status, body, ms, log, payload = invoke(CALLERS[who], qs)
        assert status == 200, (who, qs, status, body)
        assert ms is not None and ms <= MAX_DURATION_MS, (who, qs.get('cursor') is not None, ms)
        timings.append(ms)
        return body, payload
    return call, timings


def _own_ids(ddb, names):
    return {r['finding_id'] for r in _every_page(
        ddb.Table(names['findings']).query, IndexName='by_fleet', KeyConditionExpression='fleet_id = :f',
        ExpressionAttributeValues={':f': CARSHARE}, ProjectionExpression='finding_id')}


class TestDeployedPagedRoute:
    @pytest.mark.parametrize('who,screen,status', CASES, ids=CASE_IDS)
    def test_every_deployed_page_joins_to_the_full_view(self, ddb, names, fleets_table, invoke,
                                                        who, screen, status):
        feature, label = SCREENS[screen], f'deployed {who} {screen} {status}'
        query = {'feature': feature, 'status': status}
        for attempt in range(ATTEMPTS):
            call, timings = _deployed(invoke, who)
            pages = _walk(call, query)
            now = datetime.fromisoformat(pages[0][0]['checkedAt'].replace('Z', '+00:00'))
            before = _full(ddb, names, fleets_table, who, feature, now)
            panel = _walk(call, query, limit=PANEL_LIMIT, max_pages=PANEL_PAGES) if status == 'all' else None
            after = _full(ddb, names, fleets_table, who, feature, now)
            if _fingerprint(before) != _fingerprint(after):
                print(f'  {label}: view=full changed during the walk; again ({attempt + 1})')
                continue
            try:
                walk, grouped, biggest = _check_walk(pages, before, status, label)
            except AssertionError:
                if attempt == ATTEMPTS - 1:
                    raise
                # Each deployed page re-reads the partition; a write between two pages that
                # view=full read before and after both missed is retried, not reported.
                print(f'  {label}: walk differs from this checkout; again ({attempt + 1})')
                continue
            break
        else:
            pytest.fail(f'{label}: the queue kept changing; re-run')
        if who == 'carshare':
            own = _own_ids(ddb, names)
            assert set(walk) | set(grouped) <= own, (label, sorted((set(walk) | set(grouped)) - own)[:5])
        if panel is not None:
            panel_walk = [i['findingId'] for body, _ in panel for i in body['items']]
            assert panel_walk == walk[:len(panel_walk)], (label, 'panel-size pages differ from the walk')
            assert len(panel_walk) == min(len(walk), PANEL_LIMIT * PANEL_PAGES), (label, len(panel_walk))
            panel_groups = sorted(sorted(g['memberIds']) for g in panel[0][0]['groups'])
            assert panel_groups == sorted(sorted(g['memberIds']) for g in pages[0][0]['groups']), label
            assert all(body.get('groups') is None for body, _ in panel[1:]), label
        print(f'  {label:42s} pages={len(pages):3d} items={len(walk):5d} grouped={len(grouped):5d} '
              f'largest page {biggest / 1e6:4.2f} MB slowest page {max(timings):7.0f} ms '
              f'(budget {MAX_DURATION_MS} ms)')
