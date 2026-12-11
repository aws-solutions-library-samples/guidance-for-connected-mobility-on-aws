"""Live check T3.1 of spec 2026-10-29-fi-agent-activity-paging: the activity view
(``view=activity``) against real staging DynamoDB. Skipped unless LIVE_TESTS=1.

Every AWS call here is a read: DynamoDB Query/Scan, Lambda GetFunction/ListFunctions and
Lambda Invoke of the GET route with synthetic claims (same pattern as
test_fi_action_queue_carshare_live.py, which explains why a direct invoke is acceptable for
reads only).

    LIVE_TESTS=1 python3 -m pytest test_fi_activity_page_live.py -k "not Deployed" -v -s
    LIVE_TESTS=1 python3 -m pytest test_fi_activity_page_live.py -v -s   # all, after deploy

Two callers: the car-share fleet operator and a platform admin on "All fleets".

* ``TestActivityOnRealDynamoDB`` runs this checkout's read_queue against the real tables
  (read budget raised to 600 s; size guard kept for each paged call). The oracle is built
  from unprojected (``view=full``) rows by patching MAX_ACTIVITY to 99,999.

  (a) Projected ``view=activity`` feed (first N events), activityTotal, summary, agents
      and neverRan equal the unprojected oracle.

  (b) Walking every page at limit 200 (the maximum) gives the oracle's full ordered feed —
      nothing lost, nothing repeated — with activityTotal constant across every page.

  (c) Same walk checks for ``eventType=decided`` and ``feature=cost`` filters.

* ``TestDeployedRoute`` invokes the deployed FleetAPIFunction with synthetic claims; walks
  every page, records each page's billed duration, and skips until the deploy ships
  ``_encode_activity_cursor`` (checked by downloading the function's code zip).

AVX's diagnostics component rewrites vehicle-health Findings every ≈5 minutes. A walk is
compared against the oracle only when the oracle read the same fingerprint before and after
it; otherwise it is retried up to ATTEMPTS times.
"""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import sys
import time
import urllib.request
import zipfile
from datetime import datetime, timezone
from unittest import mock

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get('LIVE_TESTS') != '1', reason='LIVE_TESTS=1 not set'
)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fi_action_queue as q  # noqa: E402  (stdlib only at import)
from test_fi_action_queue_carshare_live import (  # noqa: E402  (plain helpers, no fixtures)
    _DUR, FUNCTION_PREFIX, MAX_DURATION_MS, REGION, STAGE,
)

CARSHARE = os.environ.get('LIVE_CARSHARE_FLEET', 'demo-rental-carshare')
SUB = 'fi-activity-page-live'
CALLERS = {
    'carshare': {'cognito:groups': 'fleet-operator', 'custom:fleetIds': CARSHARE},
    'admin-all-fleets': {'cognito:groups': 'platform-admin'},
}
LIMIT = 200      # largest allowed page — worst case for the cursor
MAX_PAGES = 2000  # walk backstop
ATTEMPTS = 4      # retries when DDB changes during a walk

# (c) filter combinations
_FILTER_CASES = [
    ('eventType-decided', {'eventType': 'decided'}),
    ('feature-cost', {'feature': 'cost'}),
]


# ── Caller builder ────────────────────────────────────────────────────────────

def _caller(who: str) -> q.Caller:
    if who == 'carshare':
        return q.Caller(groups=frozenset({'fleet-operator'}), fleet_ids=(CARSHARE,),
                        unscoped=False, read_only=False, sub=SUB)
    return q.Caller(groups=frozenset({'platform-admin'}), fleet_ids=(),
                    unscoped=True, read_only=False, sub=SUB)


def _make_tables(ddb, names: dict) -> dict:
    return {
        'findings_table': ddb.Table(names['findings']),
        'actions_table': ddb.Table(names['actions']),
        'runs_table': ddb.Table(names['runs']),
        'rules_table': ddb.Table(names['rules']),
    }


# ── Oracle (view=full, unprojected rows, MAX_ACTIVITY very high) ──────────────

def _oracle(ddb, names: dict, fleets_table, who: str, query: dict, now: datetime) -> dict:
    """Full unprojected event list from view=full.

    view=full never passes ProjectionExpression, so all Finding attributes are present.
    The read budget (600 s) and size guard (10 ** 10) are lifted: a laptop is not Lambda.
    MAX_ACTIVITY is patched to 99_999 so body["activity"] carries every event.
    """
    tables = _make_tables(ddb, names)
    factory = q._resource_table_factory(ddb, names['findings'], names['actions'])
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(q, 'READ_BUDGET_SECONDS', 600.0))
        stack.enter_context(mock.patch.object(q, 'MAX_RESPONSE_BYTES', 10 ** 10))
        stack.enter_context(mock.patch.object(q, 'MAX_ACTIVITY', 99_999))
        resp = q.read_queue(
            _caller(who), {**query, 'view': 'full'},
            tables, fleets_table, now, make_fleet_tables=factory,
        )
    assert resp['statusCode'] == 200, resp['body'][:300]
    body = json.loads(resp['body'])
    assert body['queueState'] != 'unavailable', (who, query, body.get('reason'))
    return body


# ── Local projected call (view=activity, one response) ───────────────────────

def _local_activity(ddb, names: dict, fleets_table, who: str, query: dict,
                    now: datetime) -> tuple[dict, int]:
    """One view=activity response from this checkout (projected rows, budget raised,
    size guard kept so pages are bounded)."""
    tables = _make_tables(ddb, names)
    factory = q._resource_table_factory(ddb, names['findings'], names['actions'])
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(q, 'READ_BUDGET_SECONDS', 600.0))
        resp = q.read_queue(
            _caller(who), {**query, 'view': 'activity'},
            tables, fleets_table, now, make_fleet_tables=factory,
        )
    assert resp['statusCode'] == 200, resp['body'][:300]
    body = json.loads(resp['body'])
    return body, q.lambda_body_bytes(resp['body'])


# ── Walk all pages of view=activity ──────────────────────────────────────────

def _walk_activity(ddb, names: dict, fleets_table, who: str, query: dict,
                   now: datetime, limit: int = LIMIT) -> list[tuple[dict, int]]:
    """Walk every page of view=activity at the given limit."""
    pages: list = []
    cursor = None
    while True:
        qs = {**query, 'limit': limit}
        if cursor:
            qs['cursor'] = cursor
        body, size = _local_activity(ddb, names, fleets_table, who, qs, now)
        pages.append((body, size))
        cursor = body.get('nextCursor')
        if not cursor or len(pages) >= MAX_PAGES:
            break
    return pages


# ── Fingerprint for stability ─────────────────────────────────────────────────

def _fingerprint(oracle_body: dict) -> tuple:
    """What a walk depends on: event identity and order, plus summary."""
    return (
        tuple((e.get('type'), e.get('findingId'), e.get('actionId', ''), e.get('at', ''))
              for e in oracle_body['activity']),
        json.dumps(oracle_body['summary'], sort_keys=True),
    )


# ── Walk checker ──────────────────────────────────────────────────────────────

def _content(event: dict) -> dict:
    """An event without ``decidedByName``.

    The oracle is built in this process without a Cognito client, so its decided
    events always carry ``decidedByName: None``. The deployed route looks the names
    up in the user pool (2026-10-30: 40 of 52 decided events of the car-share
    operator's feed), so the two feeds can only be equal apart from that one key.
    ``_check_names`` checks the key on its own.
    """
    return {k: v for k, v in event.items() if k != 'decidedByName'}


def _check_names(events: list, label: str) -> None:
    """``decidedByName`` is a non-empty string or None on a decided event, and absent
    from every other event type."""
    for e in events:
        if e.get('type') == 'decided':
            name = e.get('decidedByName')
            assert name is None or (isinstance(name, str) and name.strip()), (
                label, 'decidedByName is neither None nor a name', e.get('findingId'))
            if e.get('decidedByKind') == 'rule':
                assert name is None, (label, 'a rule decision carries a name', e.get('findingId'))
        else:
            assert 'decidedByName' not in e, (
                label, 'decidedByName on a non-decided event', e.get('type'), e.get('findingId'))


def _check_walk(pages: list, oracle_events: list, oracle_total: int, label: str) -> tuple:
    """Assert one walk against the oracle event list.

    Checks: no event lost, no event repeated, correct order, activityTotal constant
    and equal to oracle_total, nextCursor absent on the last page, every page under
    the size guard.

    Returns (walk_events, max_page_size).
    """
    walk_events = [e for body, _ in pages for e in body['activity']]

    # No repeated events (key = type + findingId + actionId + at + _implicit_pos)
    # Events don't carry _pos (stripped), so we build a hashable key from visible fields.
    walk_keys = [
        (e.get('type'), e.get('findingId'), e.get('actionId', ''), e.get('at', ''))
        for e in walk_events
    ]
    assert len(walk_keys) == len(set(walk_keys)), (label, 'repeated events in walk')

    # Exact match: order, content, length (``decidedByName`` is checked by _check_names)
    _check_names(walk_events, label)
    if [_content(e) for e in walk_events] != [_content(e) for e in oracle_events]:
        walk_ids = [(e.get('type'), e.get('findingId')) for e in walk_events]
        oracle_ids = [(e.get('type'), e.get('findingId')) for e in oracle_events]
        lost = [x for x in oracle_ids if x not in set(walk_ids)]
        extra = [x for x in walk_ids if x not in set(oracle_ids)]
        diff_pos = next(
            (i for i, (a, b) in enumerate(zip(walk_ids, oracle_ids)) if a != b), None
        )
        pytest.fail(
            f'{label}: walk ({len(walk_events)}) != oracle ({len(oracle_events)}); '
            f'lost={lost[:5]}, extra={extra[:5]}, first order diff at pos {diff_pos}'
        )

    # activityTotal constant across pages
    totals = [body['activityTotal'] for body, _ in pages]
    assert len(set(totals)) == 1, (label, 'activityTotal varies across pages', totals[:10])
    assert totals[0] == oracle_total, (
        label, 'activityTotal', totals[0], '!=', oracle_total)

    # nextCursor absent on the last page
    assert pages[-1][0].get('nextCursor') is None, (label, 'last page has nextCursor')

    # Pages under the size guard
    max_size = max(size for _, size in pages)
    assert max_size <= q.MAX_RESPONSE_BYTES, (label, 'page over guard', max_size)

    return walk_events, max_size


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(scope='module')
def aws():
    import boto3
    return boto3.session.Session(region_name=REGION)


@pytest.fixture(scope='module')
def ddb():
    """DynamoDB resource with the read-only guard installed."""
    import boto3
    resource = boto3.resource('dynamodb', region_name=REGION)
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    '../../../../../deployment/scripts'))
    import readonly_guard
    readonly_guard.install_on_client(resource.meta.client)
    return resource


@pytest.fixture(scope='module')
def names():
    return q.table_names({'DEPLOYMENT_STAGE': STAGE})


@pytest.fixture(scope='module')
def fleets_table(ddb):
    return ddb.Table(f'cms-{STAGE}-storage-fleets')


@pytest.fixture(scope='module')
def activity_deployed(aws):
    """True when the deployed Lambda's code zip contains ``_encode_activity_cursor``.

    Downloads the function's code zip from the pre-signed URL Lambda provides; parses
    every .py file looking for the name. The zip is typically 2–4 MB so this is fast.
    Returns False on any error rather than failing the fixture (the deployed tests
    skip on False).
    """
    try:
        lam = aws.client('lambda')
        found = [
            f['FunctionName']
            for page in lam.get_paginator('list_functions').paginate()
            for f in page['Functions']
            if f['FunctionName'].startswith(FUNCTION_PREFIX)
        ]
        if not found:
            return False
        fn = lam.get_function(FunctionName=found[0])
        url = fn['Code']['Location']
        data = urllib.request.urlopen(url, timeout=30).read()  # pre-signed URL, no auth
        zf = zipfile.ZipFile(io.BytesIO(data))
        needle = b'_encode_activity_cursor'
        for name in zf.namelist():
            if name.endswith('.py') and needle in zf.read(name):
                return True
        return False
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture(scope='module')
def invoke(aws):
    """GET only, synthetic claims, straight to the deployed FleetAPIFunction (reads only)."""
    lam = aws.client('lambda')
    found = [
        f['FunctionName']
        for page in lam.get_paginator('list_functions').paginate()
        for f in page['Functions']
        if f['FunctionName'].startswith(FUNCTION_PREFIX)
    ]
    assert len(found) == 1, found

    def _invoke(claims: dict, qs: dict) -> tuple:
        event = {
            'httpMethod': 'GET', 'path': '/api/v1/fleet-intelligence/actions',
            'headers': {}, 'queryStringParameters': qs or None,
            'pathParameters': None, 'body': None,
            'requestContext': {'authorizer': {'claims': {
                'sub': SUB, 'email': f'{SUB}@example.invalid', **claims,
            }}},
        }
        resp = lam.invoke(FunctionName=found[0], Payload=json.dumps(event).encode(),
                          LogType='Tail')
        log = base64.b64decode(resp.get('LogResult', '')).decode(errors='replace')
        raw = resp['Payload'].read()
        assert not resp.get('FunctionError'), (
            resp.get('FunctionError'), raw[:500], log[-1500:])
        out = json.loads(raw)
        dur = _DUR.search(log)
        return (out['statusCode'], json.loads(out['body']),
                float(dur.group(1)) if dur else None, log, len(raw))

    return _invoke


# ── (a) Projected equals unprojected ─────────────────────────────────────────

_CASES_A = list(CALLERS)
_IDS_A = _CASES_A


class TestActivityOnRealDynamoDB:
    """T3.1 (a)–(c) against the real staging tables using this checkout's read_queue."""

    @pytest.mark.parametrize('who', _CASES_A, ids=_IDS_A)
    def test_a_projected_equals_unprojected(self, ddb, names, fleets_table, who):
        """(a) Projected view=activity feed matches the unprojected oracle on:
        the first N events (content equality), activityTotal, summary, agents by
        agentId set, and neverRan set.
        """
        label = f'(a) {who}'
        for attempt in range(ATTEMPTS):
            now = datetime.now(timezone.utc)
            t0 = time.perf_counter()
            oracle = _oracle(ddb, names, fleets_table, who, {}, now)
            proj, _ = _local_activity(ddb, names, fleets_table, who, {}, now)
            oracle2 = _oracle(ddb, names, fleets_table, who, {}, now)
            secs = time.perf_counter() - t0
            if _fingerprint(oracle) != _fingerprint(oracle2):
                print(f'  {label}: oracle changed during read; again ({attempt + 1})')
                continue
            break
        else:
            pytest.fail(f'{label}: oracle kept changing; re-run')

        oracle_events = oracle['activity']   # all events, MAX_ACTIVITY patched to 99_999
        proj_events = proj['activity']        # first N (default limit=100)

        n = len(proj_events)
        # Feed: first N events must match oracle exactly (projection didn't change content)
        for i, (oe, pe) in enumerate(zip(oracle_events[:n], proj_events)):
            if oe != pe:
                pytest.fail(
                    f'{label}: event[{i}] differs between projected and oracle\n'
                    f'  oracle:     {oe}\n'
                    f'  projected:  {pe}'
                )

        # activityTotal from projected view must equal the full count from oracle
        assert proj['activityTotal'] == len(oracle_events), (
            label, 'activityTotal', proj['activityTotal'], '!=', len(oracle_events))

        # summary must match (catches M3: severity dropped from projection)
        assert proj['summary'] == oracle['summary'], (
            label, 'summary differs between projected and oracle')

        # agents: same set of agentIds
        assert ({a['agentId'] for a in proj['agents']}
                == {a['agentId'] for a in oracle['agents']}), (
            label, 'agents agentId sets differ')

        # neverRan must match
        assert sorted(proj['neverRan']) == sorted(oracle['neverRan']), (
            label, 'neverRan differs')

        print(f'  {label:46s}  oracle={len(oracle_events):6d} events  '
              f'checked={n}  {secs:.1f}s')

    # ── (b) Full walk at limit 200 ────────────────────────────────────────────

    @pytest.mark.parametrize('who', _CASES_A, ids=_IDS_A)
    def test_b_walk_complete_at_limit_200(self, ddb, names, fleets_table, who):
        """(b) Walking every page at limit 200 gives the oracle's full ordered feed:
        nothing lost, nothing repeated, activityTotal constant across every page.
        """
        label = f'(b) {who}'
        for attempt in range(ATTEMPTS):
            now = datetime.now(timezone.utc)
            t0 = time.perf_counter()
            oracle = _oracle(ddb, names, fleets_table, who, {}, now)
            pages = _walk_activity(ddb, names, fleets_table, who, {}, now, limit=LIMIT)
            oracle2 = _oracle(ddb, names, fleets_table, who, {}, now)
            secs = time.perf_counter() - t0
            if _fingerprint(oracle) != _fingerprint(oracle2):
                print(f'  {label}: oracle changed during walk; again ({attempt + 1})')
                continue
            break
        else:
            pytest.fail(f'{label}: oracle kept changing; re-run')

        oracle_events = oracle['activity']
        walk_events, max_size = _check_walk(
            pages, oracle_events, len(oracle_events), label)

        # Count consecutive at-ties (where the tie-break decides page placement)
        ties = sum(
            1 for i in range(1, len(walk_events))
            if walk_events[i].get('at') == walk_events[i - 1].get('at')
        )
        print(
            f'  {label:46s}  pages={len(pages):3d}  events={len(walk_events):6d}  '
            f'at-ties={ties:5d}  largest={max_size / 1e6:.2f} MB  {secs:.1f}s'
        )

    # ── (c) Filtered walks ────────────────────────────────────────────────────

    @pytest.mark.parametrize(
        'who,case_name,extra_query',
        [(who, name, q) for who in CALLERS for name, q in _FILTER_CASES],
        ids=[f'{who}-{name}' for who in CALLERS for name, _ in _FILTER_CASES],
    )
    def test_c_filtered_walk(self, ddb, names, fleets_table, who, case_name, extra_query):
        """(c) Same walk checks for eventType=decided and feature=cost."""
        label = f'(c) {who} {case_name}'
        # Oracle query: same feature filter as the walk (if any), but no eventType;
        # view=full does not accept eventType, and the oracle's full event list is
        # filtered in the test to derive oracle_total.
        oracle_query = {k: v for k, v in extra_query.items() if k != 'eventType'}

        for attempt in range(ATTEMPTS):
            now = datetime.now(timezone.utc)
            t0 = time.perf_counter()
            oracle = _oracle(ddb, names, fleets_table, who, oracle_query, now)
            pages = _walk_activity(ddb, names, fleets_table, who, extra_query, now,
                                   limit=LIMIT)
            oracle2 = _oracle(ddb, names, fleets_table, who, oracle_query, now)
            secs = time.perf_counter() - t0
            if _fingerprint(oracle) != _fingerprint(oracle2):
                print(f'  {label}: oracle changed during walk; again ({attempt + 1})')
                continue
            break
        else:
            pytest.fail(f'{label}: oracle kept changing; re-run')

        # Apply the eventType filter to the oracle if the walk carries one
        oracle_events = oracle['activity']
        et_param = extra_query.get('eventType')
        if et_param:
            et_set = set(et_param.split(','))
            oracle_events = [e for e in oracle_events if e.get('type') in et_set]

        walk_events, max_size = _check_walk(
            pages, oracle_events, len(oracle_events), label)

        print(
            f'  {label:46s}  pages={len(pages):3d}  events={len(walk_events):6d}  '
            f'largest={max_size / 1e6:.2f} MB  {secs:.1f}s'
        )


# ── Deployed route (skips until _encode_activity_cursor ships) ────────────────

class TestDeployedRoute:
    """Walk the deployed FleetAPIFunction's view=activity; record billed duration per page.

    Skips until ``_encode_activity_cursor`` is found in the function's code zip
    (i.e. until the activity-paging deploy from T5.2 is live).
    """

    @pytest.mark.parametrize('who', list(CALLERS), ids=list(CALLERS))
    def test_deployed_activity_walk(self, ddb, names, fleets_table, invoke,
                                    activity_deployed, who):
        if not activity_deployed:
            pytest.skip(
                'deployed code does not yet contain _encode_activity_cursor; '
                'run after T5.2 deploys'
            )
        label = f'deployed {who}'
        timings: list = []

        def deployed_call(qs: dict) -> tuple[dict, int]:
            # qs values must be strings (API Gateway query string params)
            str_qs = {k: str(v) for k, v in qs.items()}
            status, body, ms, log, payload = invoke(CALLERS[who], str_qs)
            assert status == 200, (who, str_qs, status, body)
            assert ms is not None and ms <= MAX_DURATION_MS, (
                who, str_qs.get('cursor') is not None, ms,
                f'budget={MAX_DURATION_MS} ms')
            timings.append(ms)
            return body, payload

        for attempt in range(ATTEMPTS):
            timings = []
            now = datetime.now(timezone.utc)
            t0 = time.perf_counter()
            oracle = _oracle(ddb, names, fleets_table, who, {}, now)

            # Walk deployed route at limit 200
            pages: list = []
            cursor = None
            while True:
                qs: dict = {'view': 'activity', 'limit': '200'}
                if cursor:
                    qs['cursor'] = cursor
                body, payload = deployed_call(qs)
                pages.append((body, payload))
                cursor = body.get('nextCursor')
                if not cursor or len(pages) >= MAX_PAGES:
                    break

            oracle2 = _oracle(ddb, names, fleets_table, who, {}, now)
            secs = time.perf_counter() - t0
            if _fingerprint(oracle) != _fingerprint(oracle2):
                print(f'  {label}: oracle changed during deployed walk; again ({attempt + 1})')
                continue
            break
        else:
            pytest.fail(f'{label}: oracle kept changing; re-run')

        oracle_events = oracle['activity']
        walk_events, max_payload = _check_walk(
            pages, oracle_events, len(oracle_events), label)

        print(
            f'  {label:46s}  pages={len(pages):3d}  events={len(walk_events):6d}  '
            f'slowest={max(timings):.0f} ms (budget {MAX_DURATION_MS} ms)  '
            f'largest={max_payload / 1e6:.2f} MB  {secs:.1f}s'
        )


# ── The walk checker itself (no AWS calls; runs with LIVE_TESTS=1 like the rest) ──

def _ev(kind: str, n: int, **extra) -> dict:
    base = {'type': kind, 'at': f'2026-10-30T12:{n:02d}:00+00:00', 'findingId': f'f{n}',
            'feature': 'cost'}
    if kind == 'recommended':
        base.update(agentId='a', agentVersion='1', headline=f'headline {n}')
    elif kind == 'decided':
        base.update(actionId=f'x{n}', decision='approved', decidedByKind='operator')
    return {**base, **extra}


def _pages(events: list) -> list:
    return [({'activity': events, 'activityTotal': len(events), 'nextCursor': None}, 1000)]


class TestWalkChecker:
    """``_check_walk`` accepts a different ``decidedByName`` and nothing else."""

    @staticmethod
    def _oracle() -> list:
        return [_ev('recommended', 1), _ev('decided', 2, decidedByName=None),
                _ev('decided', 3, decidedByKind='rule', decidedByName=None), _ev('recommended', 4)]

    def test_names_resolved_on_the_walk_only_are_accepted(self):
        oracle = self._oracle()
        walk = [dict(e) for e in oracle]
        walk[1]['decidedByName'] = 'Some Operator'
        _check_walk(_pages(walk), oracle, len(oracle), 't')

    def test_another_changed_field_is_a_failure(self):
        oracle = self._oracle()
        walk = [dict(e) for e in oracle]
        walk[0]['headline'] = 'changed'
        with pytest.raises(pytest.fail.Exception):
            _check_walk(_pages(walk), oracle, len(oracle), 't')

    def test_a_lost_or_reordered_event_is_a_failure(self):
        oracle = self._oracle()
        with pytest.raises(pytest.fail.Exception):
            _check_walk(_pages(oracle[:-1]), oracle, len(oracle), 't')
        with pytest.raises(pytest.fail.Exception):
            _check_walk(_pages([oracle[1], oracle[0], *oracle[2:]]), oracle, len(oracle), 't')

    @pytest.mark.parametrize('bad', ['', '   ', 7])
    def test_a_name_that_is_not_a_name_is_a_failure(self, bad):
        oracle = self._oracle()
        walk = [dict(e) for e in oracle]
        walk[1]['decidedByName'] = bad
        with pytest.raises(AssertionError):
            _check_walk(_pages(walk), oracle, len(oracle), 't')

    def test_a_name_on_a_rule_decision_or_a_non_decided_event_is_a_failure(self):
        oracle = self._oracle()
        rule = [dict(e) for e in oracle]
        rule[2]['decidedByName'] = 'Some Operator'
        with pytest.raises(AssertionError):
            _check_walk(_pages(rule), oracle, len(oracle), 't')
        other = [dict(e) for e in oracle]
        other[0]['decidedByName'] = 'Some Operator'
        with pytest.raises(AssertionError):
            _check_walk(_pages(other), oracle, len(oracle), 't')

