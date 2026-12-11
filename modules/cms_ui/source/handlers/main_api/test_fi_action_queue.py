"""FI Action Queue routes (AVX spec 2026-10-02-fi-action-queue-stage-a, Group 5).

Properties under test, in order of how much depends on them:

  * **CMS's fleet scope is the only gate on the reads** (spec D7). A scoped caller's
    request never queries a fleet they do not hold, and a row on a fleet's partition
    that names another fleet is not shown. `TestReadGate` is the mutation target.
  * **CMS checks the fleet before any AVX write** (spec D6, check 1). A caller outside
    the Finding's fleet is refused and AVX is never called. `TestWriteGate` is the
    mutation target; the other half (AVX refuses with check 1 removed) is the live
    test's job.
  * **Only the contract § 7 allowlist reaches the browser**: no `decided_by.id`,
    `created_by`, audit `note`/`by`, `scope`, storage-only attribute, or a non-FI
    Action's `parameters`.
  * Queue status follows contract § 3 row by row, with the § 10a reason (or the fixed
    sentences) for blocked, refused, failed and stalled.
  * An empty queue says why: `agent_never_ran`, `empty` or `unavailable`, never a bare
    empty list.

Run from ``modules/cms_ui/source/handlers/main_api/``::

    python3 -m pytest test_fi_action_queue.py -v
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
os.environ.setdefault('SAFETY_EVENTS_TABLE_NAME', 'test-safety-events')
os.environ.setdefault('VEHICLES_TABLE_NAME', 'test-vehicles')
os.environ.setdefault('FLEETS_TABLE_NAME', 'test-fleets')
os.environ.setdefault('DASHBOARD_METRICS_CACHE_TABLE', 'test-cache')
os.environ.setdefault('DRIVERS_TABLE_NAME', 'test-drivers')
os.environ.setdefault('SERVICE_HISTORY_TABLE_NAME', 'test-service-history')
os.environ.setdefault('FLEET_ENROLLMENT_TABLE_NAME', 'test-enrollment')
os.environ.setdefault('TRIPS_TABLE_NAME', 'test-trips')
os.environ.setdefault('USER_POOL_ID', 'us-east-1_EXAMPLE')

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)
cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', cache_stub)
sys.modules.setdefault('event_catalog_helper', MagicMock())

import index  # noqa: E402
import fi_action_queue as q  # noqa: E402

NOW = datetime(2026, 10, 3, 15, 0, 0, tzinfo=timezone.utc)
STAGE_ENV = {'DEPLOYMENT_STAGE': 'unittest',
             'AVX_API_ENDPOINT': 'https://avx.example.invalid/staging/',
             'FLEETS_TABLE_NAME': 'test-fleets'}
T_FINDINGS, T_ACTIONS = 'vsa-unittest-avx-findings', 'vsa-unittest-avx-actions'
T_RUNS, T_RULES = 'vsa-unittest-avx-agent-runs', 'vsa-unittest-avx-approval-rules'
TOKEN = 'eyJraWQiOiJ0ZXN0In0.eyJzdWIiOiJ0ZXN0In0.c2ln'
SENTINEL = 'SENTINEL-must-not-reach-browser'


# ── Fakes with boto3's keyword-only signatures ──────────────────────────────

class UnusedPlaceholder(Exception):
    """Stands in for DynamoDB's ValidationException on an unused or undefined placeholder."""


class FakeTable:
    """Evaluates `#pk = :pk` key conditions on a partition attribute; records every call.

    A FilterExpression is recorded but not applied: the fake returns every row of the
    partition, a superset of what DynamoDB would return, which the route's own checks must
    turn into the same answer. The filter's own semantics are checked on moto
    (tests/fi_queue_prefilter_moto_cases.py) and against the real tables (the live tests).
    A ProjectionExpression IS honoured: result rows are trimmed to the named attributes,
    matching DynamoDB's own behaviour. Checked by tests/fi_activity_projection_moto_cases.py.
    """

    def __init__(self, name, items=(), pk=None, sk=None, index_keys=None, error=None, page_size=None):
        self.name, self.items, self.pk, self.sk = name, list(items), pk, sk
        self.index_keys = index_keys or {}
        self.error, self.page_size = error, page_size
        self.queries, self.gets, self.scans = [], [], []

    def query(self, *, KeyConditionExpression, ExpressionAttributeValues,
              ExpressionAttributeNames=None, IndexName=None, ScanIndexForward=True,
              Limit=None, ExclusiveStartKey=None, FilterExpression=None,
              ProjectionExpression=None):
        # Resolve projected attribute names; strip projection-only aliases from
        # ExpressionAttributeNames so the placeholder validation below doesn't
        # raise UnusedPlaceholder for aliases used only in the projection.
        # Honour the projection: after fetching, return only the named attributes.
        _proj_attrs = None
        if ProjectionExpression is not None:
            _orig_names = ExpressionAttributeNames or {}
            _proj_attrs = {
                (_orig_names[tok] if tok.startswith('#') else tok)
                for tok in (t.strip() for t in ProjectionExpression.split(','))
                if tok
            }
            kce = KeyConditionExpression or ''
            fe = str(FilterExpression or '')
            _used_elsewhere = set(re.findall(r'#[A-Za-z0-9_]+', kce + ' ' + fe))
            _proj_only = {t.strip() for t in ProjectionExpression.split(',')
                          if t.strip().startswith('#')} - _used_elsewhere
            if _proj_only:
                ExpressionAttributeNames = {k: v for k, v in _orig_names.items()
                                             if k not in _proj_only}
        self.queries.append({'IndexName': IndexName, 'value': ExpressionAttributeValues.get(':pk'),
                             'names': ExpressionAttributeNames, 'values': dict(ExpressionAttributeValues),
                             'forward': ScanIndexForward,
                             'expr': KeyConditionExpression, 'filter': FilterExpression})
        # As DynamoDB does: a placeholder no expression uses, or an expression placeholder
        # that isn't defined, is a ValidationException.
        used = f'{KeyConditionExpression} {FilterExpression or ""}'
        defined = [*(ExpressionAttributeNames or {}), *ExpressionAttributeValues]
        for key in defined:
            if not re.search(re.escape(key) + r'(?![A-Za-z0-9_])', used):
                raise UnusedPlaceholder(f'Value provided in expression attributes unused in expressions: {key}')
        for token in re.findall(r'[#:][A-Za-z0-9_]+', used):
            if token not in defined:
                raise UnusedPlaceholder(f'An expression attribute placeholder used is not defined: {token}')
        if self.error:
            raise self.error
        assert KeyConditionExpression == '#pk = :pk'
        attr = ExpressionAttributeNames['#pk']
        if IndexName is not None:
            assert self.index_keys.get(IndexName, (None,))[0] == attr, (IndexName, attr)
            sort = self.index_keys[IndexName][1]
        else:
            assert attr == self.pk
            sort = self.sk
        rows = [i for i in self.items if i.get(attr) == ExpressionAttributeValues[':pk']]
        if sort:
            rows.sort(key=lambda i: i.get(sort) or '', reverse=not ScanIndexForward)
        start = int(ExclusiveStartKey['n']) if ExclusiveStartKey else 0
        size = Limit or self.page_size or len(rows) or 1
        page = rows[start:start + size]
        out = {'Items': page}
        if not Limit and start + size < len(rows):
            out['LastEvaluatedKey'] = {'n': start + size}
        # Honour the projection: return only the named attributes.
        if _proj_attrs is not None:
            out['Items'] = [{k: v for k, v in row.items() if k in _proj_attrs}
                            for row in out['Items']]
        return out

    def get_item(self, *, Key, ConsistentRead=False):
        self.gets.append(Key)
        if self.error:
            raise self.error
        (k, v), = Key.items()
        for i in self.items:
            if i.get(k) == v:
                return {'Item': i}
        return {}

    def scan(self, *, ProjectionExpression=None, ExclusiveStartKey=None):
        self.scans.append(ProjectionExpression)
        return {'Items': [{'fleetId': i['fleetId']} for i in self.items]}


class FakeDynamo:
    def __init__(self, *tables):
        self.tables = {t.name: t for t in tables}

    def Table(self, name):  # noqa: N802 - boto3's name
        return self.tables.setdefault(name, FakeTable(name))


class FakeAvx:
    """Records requests; answers with (status, body)."""

    def __init__(self, status=200, body=None, error=None):
        self.status, self.body, self.error = status, body, error
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append({'url': request.full_url, 'method': request.get_method(),
                              'auth': request.get_header('Authorization'),
                              'body': json.loads(request.data) if request.data else None,
                              'timeout': timeout})
        if self.error:
            raise self.error
        raw = b'' if self.body is None else json.dumps(self.body).encode()
        if self.status >= 400:
            raise urllib.error.HTTPError(request.full_url, self.status, 'x', {}, io.BytesIO(raw))
        resp = MagicMock()
        resp.status = self.status
        resp.read.side_effect = lambda n=-1: raw
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda s, *a: False
        return resp


# ── Fixtures ────────────────────────────────────────────────────────────────

def finding(fid, fleet, **over):
    row = {
        'finding_id': fid, 'fleet_id': fleet, 'agent_id': 'agent-fi-cost',
        'finding_kind': 'fleet.cost.anomaly', 'severity': 'attention', 'confidence': 'high',
        'headline': f'{fid} headline', 'detail': 'detail', 'computed_at': '2026-10-03T14:00:00Z',
        'expires_at': '2026-10-04T14:00:00Z', 'agent_version': '1.0.0',
        'scope': {'fleet_id': fleet}, 'finding_key': 'k', 'inputs_hash': 'h', 'subject_key': 's',
        'tokens_used': Decimal('0'), 'cost_usd': Decimal('0'), 'audit_trail': [],
        'evidence': [{'kind': 'cost.delta', 'source': 'adp', 'value': {'usd': Decimal('12.5')},
                      'computed_at': '2026-10-03T13:00:00Z', 'provenance': 'mocked', 'vin': 'MRDN0000000000015',
                      'source_ref': 'ref'}],
        'recommended_action': {'action_kind': 'acknowledge_only', 'target_system': 'none',
                               'parameters': {}, 'estimated_value_usd': Decimal('40')},
    }
    row.update(over)
    return {k: v for k, v in row.items() if v is not DROP}


DROP = object()


def health(fid, fleet, **over):
    return finding(fid, fleet, agent_id='agent-2-vehicle-health', finding_kind='health.battery',
                   scope={'vin': 'MRDN0000000000015'}, vin='MRDN0000000000015',
                   recommended_action=DROP, subject_key=DROP, **over)


def decision(fid, fleet, status='pending_execution', decision_='approved', trail=(), **over):
    row = {
        'action_id': q.decision_id(fid), 'finding_id': fid, 'fleet_id': fleet,
        'action_kind': 'acknowledge_only', 'target_system': 'none', 'status': status,
        'decision': decision_, 'decided_by': {'kind': 'operator', 'id': 'sub-operator-a'},
        'created_by': 'sub-operator-a', 'created_at': '2026-10-03T14:50:00Z',
        'updated_at': '2026-10-03T14:55:00Z', 'parameters': {'note_to_self': 'kept'},
        'audit_trail': list(trail),
    }
    row.update(over)
    return row


def entry(to_status, **over):
    e = {'at': '2026-10-03T14:56:00Z', 'from_status': 'pending_execution', 'to_status': to_status,
         'note': SENTINEL, 'by': SENTINEL}
    e.update(over)
    return e


def run_record(component, started, agent='agent-2-vehicle-health', status='completed'):
    return {'agent_component': f'{agent}#{component}', 'started_at': started,
            'finished_at': started, 'status': status, 'artifacts_written': Decimal('14'),
            'duplicates_skipped': Decimal('2'), 'agent_version': 'v-' + SENTINEL}


def tables(findings=(), actions=(), runs=(), rules=(), fleets=('FLEET-A', 'FLEET-B'), **errors):
    return FakeDynamo(
        FakeTable(T_FINDINGS, findings, pk='finding_id',
                  index_keys={'by_fleet': ('fleet_id', None)}, error=errors.get('findings_error')),
        FakeTable(T_ACTIONS, actions, pk='action_id',
                  index_keys={'by_fleet': ('fleet_id', 'updated_at')}, error=errors.get('actions_error')),
        FakeTable(T_RUNS, runs, pk='agent_component', sk='started_at', error=errors.get('runs_error')),
        FakeTable(T_RULES, rules, pk='fleet_id', sk='rule_id', error=errors.get('rules_error')),
        FakeTable('test-fleets', [{'fleetId': f} for f in fleets]),
    )


def caller(groups=('fleet-operator',), fleets=('FLEET-A',), unscoped=False, read_only=False, sub='sub-operator-a'):
    return q.Caller(groups=frozenset(groups), fleet_ids=tuple(fleets), unscoped=unscoped,
                    read_only=read_only, sub=sub)


OPERATOR_A = caller()
OPERATOR_B = caller(fleets=('FLEET-B',), sub='sub-operator-b')
ADMIN = caller(groups=('platform-admin',), fleets=(), unscoped=True, sub='sub-admin')
VIEWER = caller(groups=('fleet-viewer',), fleets=(), unscoped=True, read_only=True, sub='sub-viewer')
GUEST = caller(groups=('fleet-guest',), fleets=('FLEET-A',), read_only=True, sub='sub-guest')
# main_api treats platform-admin + fleet-viewer as read-only (is_viewer without
# fleet-operator), and AVX would accept their approve as a platform-admin, so
# CMS's read_only term is the only thing that refuses them.
ADMIN_VIEWER = caller(groups=('platform-admin', 'fleet-viewer'), fleets=(), unscoped=True, read_only=True,
                      sub='sub-admin-viewer')


def call(c, method, path, ddb, query=None, body=None, headers=None, avx=None, env=None):
    resp = q.route(method=method, path=path, query=query or {}, raw_body=body,
                   headers={'Authorization': TOKEN} if headers is None else headers, caller=c,
                   dynamodb=ddb, environ=STAGE_ENV if env is None else env,
                   opener=avx or FakeAvx(), now=NOW)
    return resp['statusCode'], (json.loads(resp['body']) if resp['body'] else None)


def get_queue(c, ddb, **query):
    return call(c, 'GET', q.ACTIONS_PATH, ddb, query=query)


def queried_fleets(ddb, name=T_FINDINGS):
    return {x['value'] for x in ddb.Table(name).queries}


# ── The read gate (spec D7) — mutation target ───────────────────────────────

class TestReadGate(unittest.TestCase):
    def setUp(self):
        self.rows = [finding('FIND-A1', 'FLEET-A'), finding('FIND-B1', 'FLEET-B')]

    def test_operator_reads_only_their_fleet(self):
        ddb = tables(self.rows)
        status, body = get_queue(OPERATOR_A, ddb)
        self.assertEqual(status, 200)
        self.assertEqual([i['findingId'] for i in body['items']], ['FIND-A1'])
        self.assertEqual(queried_fleets(ddb), {'FLEET-A'})
        self.assertEqual(queried_fleets(ddb, T_ACTIONS), {'FLEET-A'})

    def test_operator_asking_for_another_fleet_is_refused_before_any_read(self):
        ddb = tables(self.rows)
        status, body = get_queue(OPERATOR_A, ddb, fleetId='FLEET-B')
        self.assertEqual((status, body['error']), (403, 'fleet_not_in_scope'))
        self.assertEqual(ddb.Table(T_FINDINGS).queries, [])
        self.assertEqual(ddb.Table(T_ACTIONS).queries, [])

    def test_operator_asking_for_own_fleet_gets_it(self):
        status, body = get_queue(OPERATOR_A, tables(self.rows), fleetId='FLEET-A')
        self.assertEqual((status, [i['findingId'] for i in body['items']]), (200, ['FIND-A1']))

    def test_multi_fleet_operator_reads_each_fleet_they_hold(self):
        c = caller(fleets=('FLEET-A', 'FLEET-B'))
        status, body = get_queue(c, tables(self.rows))
        self.assertEqual(sorted(i['findingId'] for i in body['items']), ['FIND-A1', 'FIND-B1'])
        self.assertEqual(body['fleetsChecked'], 2)

    def test_unscoped_callers_read_every_cms_fleet(self):
        for c in (ADMIN, VIEWER):
            ddb = tables(self.rows)
            status, body = get_queue(c, ddb)
            self.assertEqual(sorted(i['findingId'] for i in body['items']), ['FIND-A1', 'FIND-B1'], c)
            self.assertEqual(queried_fleets(ddb), {'FLEET-A', 'FLEET-B'})

    def test_unscoped_callers_may_name_any_fleet(self):
        status, body = get_queue(VIEWER, tables(self.rows), fleetId='FLEET-B')
        self.assertEqual([i['findingId'] for i in body['items']], ['FIND-B1'])

    def test_guest_is_scoped(self):
        status, body = get_queue(GUEST, tables(self.rows))
        self.assertEqual([i['findingId'] for i in body['items']], ['FIND-A1'])
        status, body = get_queue(GUEST, tables(self.rows), fleetId='FLEET-B')
        self.assertEqual(status, 403)

    def test_caller_without_a_fleet_group_is_refused(self):
        c = caller(groups=('dms-service-advisor',), fleets=('FLEET-A',))
        ddb = tables(self.rows)
        status, body = get_queue(c, ddb)
        self.assertEqual((status, body['error']), (403, 'not_a_fleet_user'))
        self.assertEqual(ddb.Table(T_FINDINGS).queries, [])

    def test_row_naming_another_fleet_on_this_partition_is_not_shown(self):
        # Index drift or a bad write: A's partition returns a row that says B.
        ddb = tables()
        drifted = [finding('FIND-A1', 'FLEET-A'), finding('FIND-X', 'FLEET-B')]
        ddb.Table(T_FINDINGS).query = lambda **kw: {'Items': drifted}
        ddb.Table(T_ACTIONS).query = lambda **kw: {'Items': [decision('FIND-X', 'FLEET-B')]}
        status, body = get_queue(OPERATOR_A, ddb)
        self.assertEqual([i['findingId'] for i in body['items']], ['FIND-A1'])
        self.assertEqual(body['activity'][0]['findingId'], 'FIND-A1')
        self.assertNotIn('FIND-X', json.dumps(body))

    def test_decision_naming_another_fleet_on_this_partition_is_not_attached(self):
        ddb = tables()
        ddb.Table(T_FINDINGS).query = lambda **kw: {'Items': [finding('FIND-A1', 'FLEET-A')]}
        ddb.Table(T_ACTIONS).query = lambda **kw: {'Items': [decision('FIND-A1', 'FLEET-B')]}
        status, body = get_queue(OPERATOR_A, ddb)
        self.assertEqual((body['items'][0]['queueStatus'], body['items'][0]['decision']), ('pending', None))

    def test_invalid_fleet_id_is_a_400(self):
        status, body = get_queue(OPERATOR_A, tables(self.rows), fleetId='../FLEET-A')
        self.assertEqual(status, 400)

    def test_scoped_caller_with_no_fleets_sees_no_fleets_state(self):
        status, body = get_queue(caller(fleets=()), tables(self.rows))
        self.assertEqual((status, body['queueState'], body['items']), (200, 'no_fleets', []))

    def test_unscoped_read_over_the_fleet_cap_is_withheld_not_cut(self):
        fleets = [f'FLEET-{i:04d}' for i in range(q.MAX_FLEETS + 1)]
        ddb = tables([finding('FIND-LAST', fleets[-1])], fleets=fleets)
        status, body = get_queue(ADMIN, ddb)
        self.assertEqual((status, body['queueState'], body['reason'], body['items']),
                         (200, 'unavailable', 'queue_incomplete', []))
        self.assertEqual(ddb.Table(T_FINDINGS).queries, [])

    def test_exactly_the_fleet_cap_is_read(self):
        fleets = [f'FLEET-{i:04d}' for i in range(q.MAX_FLEETS)]
        status, body = get_queue(ADMIN, tables([finding('FIND-LAST', fleets[-1])], fleets=fleets))
        self.assertEqual((body['queueState'], body['fleetsChecked'], [i['findingId'] for i in body['items']]),
                         ('data', q.MAX_FLEETS, ['FIND-LAST']))

    def test_fleet_scan_that_never_finishes_is_withheld(self):
        ddb = tables()
        ddb.Table('test-fleets').scan = lambda **kw: {'Items': [{'fleetId': 'FLEET-A'}], 'LastEvaluatedKey': {'k': 1}}
        status, body = get_queue(ADMIN, ddb)
        self.assertEqual((body['queueState'], body['reason']), ('unavailable', 'queue_incomplete'))

    def test_fleet_cap_early_stop_after_exactly_two_pages(self):
        """_list_all_fleets raises queue_incomplete after page 2 (page 3 never read).

        Page 1 = 150 ids, page 2 = 60 ids → 210 total > MAX_FLEETS (200).
        The cap check fires mid-loop before following the page-2 continuation key.
        The fake bombs at call 20 so a looping mutant fails on a wrong assertion
        rather than running MAX_PAGES iterations.
        Mutant caught: MAX_FLEETS check moved after the loop.
        """
        BOMB_AFTER = 20

        class _PagedFleets:
            def __init__(self):
                self.scan_count = 0

            def scan(self, *, ProjectionExpression=None, ExclusiveStartKey=None):
                self.scan_count += 1
                if self.scan_count > BOMB_AFTER:
                    raise AssertionError(
                        f"fake bomb: {self.scan_count} scan calls exceed limit {BOMB_AFTER}"
                    )
                page = (ExclusiveStartKey or {}).get('page', 0)
                if page == 0:
                    return {
                        'Items': [{'fleetId': f'P1-{i:03d}'} for i in range(150)],
                        'LastEvaluatedKey': {'page': 1},
                    }
                if page == 1:
                    return {
                        'Items': [{'fleetId': f'P2-{i:03d}'} for i in range(60)],
                        'LastEvaluatedKey': {'page': 2},
                    }
                # Page 3+ must never be reached; with a looping mutant the bomb fires
                return {
                    'Items': [{'fleetId': f'P3-{i:03d}'} for i in range(10)],
                    'LastEvaluatedKey': {'page': page + 1},
                }

        fake = _PagedFleets()
        budget = q._Budget(lambda: 0.0, seconds=9999.0)
        with self.assertRaises(q._ReadFailed) as ctx:
            q._list_all_fleets(fake, budget)
        self.assertEqual(ctx.exception.reason, 'queue_incomplete')
        self.assertEqual(fake.scan_count, 2)  # cap fires after page 2; page-3 key never followed

    def test_rules_row_naming_another_fleet_is_not_shown(self):
        ddb = tables()
        ddb.Table(T_RULES).query = lambda **kw: {'Items': [
            {'fleet_id': 'FLEET-A', 'rule_id': 'r-a', 'action_kind': 'acknowledge_only', 'enabled': False},
            {'fleet_id': 'FLEET-B', 'rule_id': 'r-b', 'action_kind': 'acknowledge_only', 'enabled': True}]}
        status, body = call(OPERATOR_A, 'GET', q.RULES_PATH, ddb, query={'fleetId': 'FLEET-A'})
        self.assertEqual([r['ruleId'] for r in body['rules']], ['r-a'])

    def test_rules_read_is_gated_the_same_way(self):
        ddb = tables(rules=[{'fleet_id': 'FLEET-B', 'rule_id': 'r1', 'action_kind': 'acknowledge_only',
                             'enabled': True, 'created_by': SENTINEL, 'updated_at': '2026-10-03T14:00:00Z'}])
        status, body = call(OPERATOR_A, 'GET', q.RULES_PATH, ddb, query={'fleetId': 'FLEET-B'})
        self.assertEqual(status, 403)
        self.assertEqual(ddb.Table(T_RULES).queries, [])
        status, body = call(OPERATOR_A, 'GET', q.RULES_PATH, ddb, query={})
        self.assertEqual((status, body['error']), (400, 'fleet_id_required'))


class TestHandlerWiring(unittest.TestCase):
    """main_api builds the Caller from the authorizer's claims and serves the prefix."""

    def _event(self, path, claims, method='GET', query=None):
        return {'httpMethod': method, 'path': path, 'body': None,
                'requestContext': {'authorizer': {'claims': claims}},
                'queryStringParameters': query or {}, 'pathParameters': None,
                'headers': {'Authorization': TOKEN}}

    def _run(self, event, ddb):
        with patch.object(index, 'dynamodb', ddb), patch.dict(os.environ, STAGE_ENV):
            return index.handler(event, {})

    def test_csv_fleet_claim_scopes_the_read(self):
        ddb = tables([finding('FIND-A1', 'FLEET-A'), finding('FIND-B1', 'FLEET-B'),
                      finding('FIND-C1', 'FLEET-C')])
        claims = {'email': 'op@example.com', 'cognito:groups': 'fleet-operator',
                  'custom:fleetIds': 'FLEET-A, FLEET-C', 'sub': 'sub-op'}
        resp = self._run(self._event(q.ACTIONS_PATH, claims), ddb)
        body = json.loads(resp['body'])
        self.assertEqual(resp['statusCode'], 200)
        self.assertEqual(sorted(i['findingId'] for i in body['items']), ['FIND-A1', 'FIND-C1'])
        self.assertIn('Access-Control-Allow-Origin', resp['headers'])

    def test_viewer_is_read_only_through_the_handler(self):
        ddb = tables([finding('FIND-A1', 'FLEET-A')])
        claims = {'cognito:groups': 'fleet-viewer', 'sub': 'v'}
        resp = self._run(self._event(f'{q.ACTIONS_PATH}/FIND-A1/approve', claims, method='POST'), ddb)
        self.assertEqual(resp['statusCode'], 403)

    def test_unknown_sub_path_is_404_not_a_fall_through(self):
        claims = {'cognito:groups': 'platform-admin', 'sub': 'a'}
        resp = self._run(self._event(q.ACTIONS_PATH + '/nope', claims), tables())
        self.assertEqual(resp['statusCode'], 404)

    def test_admin_who_is_also_a_viewer_is_read_only_through_the_handler(self):
        ddb = tables([finding('FIND-A1', 'FLEET-A')])
        claims = {'cognito:groups': 'platform-admin,fleet-viewer', 'sub': 'av'}
        # main_api must pass read_only=True for this caller; without it the request
        # would go on to AVX (here an unresolvable host, so a 504, not a 403).
        for method, path in (('POST', f'{q.ACTIONS_PATH}/FIND-A1/approve'),
                             ('POST', f'{q.ACTIONS_PATH}/FIND-A1/decline'),
                             ('PUT', f'{q.RULES_PATH}/FLEET-A/r1'),
                             ('DELETE', f'{q.RULES_PATH}/FLEET-A/r1')):
            resp = self._run(self._event(path, claims, method=method), ddb)
            self.assertEqual((resp['statusCode'], json.loads(resp['body'])['error']), (403, 'read_only'), path)

    def test_operator_who_is_also_a_viewer_cannot_write_another_fleet(self):
        """issues/2026-10-05-fi-pm-schedule-write-admits-read-only-roles (review cycle 2 W1):
        fleet-viewer is cross-fleet for reads only. main_api must not hand this caller a
        cross-fleet Caller, or CMS's check 1 would let approve/decline of another fleet's
        Finding through to AVX."""
        ddb = tables([finding('FIND-A1', 'FLEET-A')])
        claims = {'cognito:groups': 'fleet-operator,fleet-viewer', 'custom:fleetIds': 'FLEET-B', 'sub': 'ov'}
        for method, path in (('POST', f'{q.ACTIONS_PATH}/FIND-A1/approve'),
                             ('POST', f'{q.ACTIONS_PATH}/FIND-A1/decline'),
                             ('PUT', f'{q.RULES_PATH}/FLEET-A/r1'),
                             ('DELETE', f'{q.RULES_PATH}/FLEET-A/r1')):
            resp = self._run(self._event(path, claims, method=method), ddb)
            self.assertEqual((resp['statusCode'], json.loads(resp['body'])['error']),
                             (403, 'fleet_not_in_scope'), path)

    def test_driver_self_token_is_refused_by_main_api(self):
        claims = {'custom:driverId': 'DRV-1', 'sub': 'd'}
        with patch.dict(os.environ, {'DRIVER_SELF_GUARD_ENABLED': 'true'}):
            resp = self._run(self._event(q.ACTIONS_PATH, claims), tables([finding('FIND-A1', 'FLEET-A')]))
        self.assertEqual(resp['statusCode'], 403)


# ── Browser allowlist (§ 7) ─────────────────────────────────────────────────

class TestAllowlist(unittest.TestCase):
    def test_no_storage_or_identity_field_reaches_the_browser(self):
        f = finding('FIND-A1', 'FLEET-A', owner_id=SENTINEL, vehicle_id=SENTINEL, dealership_id=SENTINEL,
                    district_id=SENTINEL, finding_key=SENTINEL, inputs_hash=SENTINEL, subject_key=SENTINEL,
                    agent_version='2.0.1', audit_trail=[{'note': SENTINEL}],
                    scope={'fleet_id': 'FLEET-A', 'owner_id': SENTINEL}, extra_field=SENTINEL,
                    evidence=[{'kind': 'k', 'source': 's', 'source_ref': SENTINEL, 'value': 1,
                               'computed_at': '2026-10-03T13:00:00Z', 'provenance': 'mocked',
                               'secret': SENTINEL}])
        a = decision('FIND-A1', 'FLEET-A', status='failed',
                     decided_by={'kind': 'operator', 'id': SENTINEL}, created_by=SENTINEL,
                     trail=[entry('failed', failure_kind='executor_terminal_error',
                                  failure_reason='DMS did not accept the request (HTTP 400).',
                                  error_status=400, retry_count=1, extra=SENTINEL)])
        status, body = get_queue(OPERATOR_A, tables([f], [a], runs=[run_record('battery', '2026-10-03T02:20:00Z')]),
                                 )
        self.assertEqual(status, 200)
        text = json.dumps(body)
        self.assertNotIn(SENTINEL, text)
        self.assertNotIn('fleet_id', text)
        self.assertNotIn('artifacts_written', text)
        item = body['items'][0]
        self.assertEqual(item['agentVersion'], '2.0.1')
        self.assertEqual(item['decision']['decidedByKind'], 'operator')
        self.assertNotIn('id', item['decision'])

    def test_a_cms_refusal_shows_cms_own_words_through_the_route(self):
        """AVX contract v2.8 § 10b, through GET /actions end to end: the item's statusReason,
        its decision's audit entry and the activity event all carry CMS's own text."""
        words = "Vehicle MRDN0000000000015 is grounded and can't be moved."
        f = finding('FIND-A1', 'FLEET-A', recommended_action={
            'action_kind': 'move_vehicles', 'target_system': 'cms', 'parameters': {}})
        a = decision('FIND-A1', 'FLEET-A', status='declined', action_kind='move_vehicles',
                     target_system='cms',
                     trail=[entry('declined', failure_kind='target_refused', retry_count=0,
                                  error_status=Decimal('409'),
                                  failure_reason='CMS refused the request (HTTP 409).',
                                  target_reason=words)])
        status, body = get_queue(OPERATOR_A, tables([f], [a], runs=[run_record('battery', '2026-10-03T02:20:00Z')]))
        self.assertEqual(status, 200)
        item = body['items'][0]
        self.assertEqual((item['queueStatus'], item['statusReason'], item['errorStatus']),
                         ('refused', words, 409))
        self.assertEqual(item['decision']['auditTrail'][-1]['targetReason'], words)
        self.assertEqual(item['decision']['auditTrail'][-1]['failureReason'],
                         'CMS refused the request (HTTP 409).')
        (event,) = [e for e in body['activity'] if e['type'] == 'status']
        self.assertEqual(event['targetReason'], words)

    def test_expired_informational_item_is_hidden_but_expired_fi_item_stays(self):
        rows = [health('FIND-H-OLD', 'FLEET-A', expires_at='2026-10-03T14:00:00Z'),
                health('FIND-H-NEW', 'FLEET-A'),
                finding('FIND-C-OLD', 'FLEET-A', expires_at='2026-10-03T14:00:00Z')]
        status, body = get_queue(OPERATOR_A, tables(rows))
        got = {i['findingId']: i['queueStatus'] for i in body['items']}
        self.assertEqual(got, {'FIND-H-NEW': 'pending', 'FIND-C-OLD': 'expired'})

    def test_items_say_whether_a_rule_could_decide_them(self):
        ack = q.queue_item(finding('F1', 'FLEET-A'), None, NOW)
        ground = q.queue_item(finding('F2', 'FLEET-A', recommended_action={
            'action_kind': 'ground_vehicle', 'target_system': 'cms', 'parameters': {}}), None, NOW)
        info = q.queue_item(health('F3', 'FLEET-A'), None, NOW)
        self.assertEqual((ack['autoApprovable'], ack['operatorRequiredReason']), (True, None))
        self.assertEqual((ground['autoApprovable'], ground['operatorRequiredReason']),
                         (False, 'Grounding a vehicle needs a fleet operator.'))
        self.assertEqual((info['autoApprovable'], info['operatorRequiredReason']), (False, None))

    def test_vin_scoped_item_carries_its_vin(self):
        status, body = get_queue(OPERATOR_A, tables([health('FIND-H1', 'FLEET-A')]), feature='health')
        self.assertEqual(body['items'][0]['vin'], 'MRDN0000000000015')

    def test_non_decision_action_parameters_never_returned(self):
        a = q.public_action({'action_id': 'A1', 'status': 'executed',
                             'parameters': {'symptom_note': SENTINEL}})
        self.assertNotIn('parameters', a)
        self.assertNotIn(SENTINEL, json.dumps(a))

    def test_decision_action_parameters_are_returned(self):
        a = q.public_action(decision('FIND-A1', 'FLEET-A'))
        self.assertEqual(a['parameters'], {'note_to_self': 'kept'})

    def test_rule_read_drops_created_by(self):
        ddb = tables(rules=[{'fleet_id': 'FLEET-A', 'rule_id': 'r1', 'action_kind': 'acknowledge_only',
                             'enabled': True, 'created_by': SENTINEL, 'updated_at': '2026-10-03T14:00:00Z'}])
        status, body = call(OPERATOR_A, 'GET', q.RULES_PATH, ddb, query={'fleetId': 'FLEET-A'})
        self.assertEqual(status, 200)
        self.assertNotIn(SENTINEL, json.dumps(body))
        self.assertNotIn('createdBy', body['rules'][0])
        self.assertEqual(body['rules'][0]['enabled'], True)

    def test_decided_by_you_is_the_only_trace_of_the_decider(self):
        a = q.public_action(decision('FIND-A1', 'FLEET-A'), caller_sub='sub-operator-a')
        b = q.public_action(decision('FIND-A1', 'FLEET-A'), caller_sub='sub-someone-else')
        self.assertTrue(a['decidedByYou'])
        self.assertFalse(b['decidedByYou'])
        self.assertFalse(q.public_action(decision('FIND-A1', 'FLEET-A'))['decidedByYou'])

    def test_evidence_is_capped_with_a_total(self):
        f = finding('FIND-A1', 'FLEET-A', evidence=[{'kind': f'k{i}'} for i in range(240)])
        item = q.queue_item(f, None, NOW)
        self.assertEqual((len(item['evidence']), item['evidenceTotal']), (q.MAX_EVIDENCE, 240))


# ── § 3 queue status ────────────────────────────────────────────────────────

class TestQueueStatus(unittest.TestCase):
    def status(self, action, **finding_over):
        return q.queue_status(finding('FIND-A1', 'FLEET-A', **finding_over), action, NOW)

    def test_pending_and_expired(self):
        self.assertEqual(self.status(None), ('pending', None, None))
        self.assertEqual(self.status(None, expires_at='2026-10-03T14:59:59Z'), ('expired', None, None))
        self.assertEqual(self.status(None, expires_at=DROP), ('pending', None, None))

    def test_rejected(self):
        a = decision('FIND-A1', 'FLEET-A', status='declined', decision_='declined')
        self.assertEqual(self.status(a), ('rejected', None, None))

    def test_blocked_shows_the_guardrail_reason(self):
        a = decision('FIND-A1', 'FLEET-A', status='declined', trail=[entry(
            'declined', failure_kind='target_refused', guardrail='G2',
            failure_reason='Blocked: grounding a vehicle needs a fleet operator.')])
        self.assertEqual(self.status(a), ('blocked', 'Blocked: grounding a vehicle needs a fleet operator.', None))

    def test_refused_shows_reason_and_status(self):
        a = decision('FIND-A1', 'FLEET-A', status='declined', trail=[entry(
            'declined', failure_kind='target_refused', error_status=Decimal('422'),
            failure_reason='DMS refused the request (HTTP 422).')])
        self.assertEqual(self.status(a), ('refused', 'DMS refused the request (HTTP 422).', 422))

    def test_failed_shows_reason_and_status(self):
        a = decision('FIND-A1', 'FLEET-A', status='failed', trail=[entry(
            'failed', failure_kind='executor_terminal_error', error_status=400,
            failure_reason='DMS did not accept the request (HTTP 400).')])
        self.assertEqual(self.status(a), ('failed', 'DMS did not accept the request (HTTP 400).', 400))

    def test_no_reason_recorded(self):
        a = decision('FIND-A1', 'FLEET-A', status='failed', trail=[entry('failed')])
        self.assertEqual(self.status(a), ('failed', q.NO_REASON, None))
        self.assertEqual(q.NO_REASON, 'AVX did not record a reason.')

    def test_reason_outside_the_vocabulary_is_never_shown(self):
        a = decision('FIND-A1', 'FLEET-A', status='failed', trail=[entry(
            'failed', failure_reason='ConnectionError: https://internal.example.invalid token=abc')])
        self.assertEqual(self.status(a)[1], q.UNRECOGNISED_REASON)

    def test_executed(self):
        for s in ('completed', 'executed'):
            self.assertEqual(self.status(decision('FIND-A1', 'FLEET-A', status=s))[0], 'executed')

    def test_stalled_after_fifteen_minutes(self):
        old = decision('FIND-A1', 'FLEET-A', updated_at='2026-10-03T14:44:59Z')
        fresh = decision('FIND-A1', 'FLEET-A', updated_at='2026-10-03T14:45:01Z')
        self.assertEqual(self.status(old), ('stalled', q.STALLED_REASON, None))
        self.assertEqual(q.STALLED_REASON,
                         'AVX recorded this approval, but the system it was sent to never reported back.')
        self.assertEqual(self.status(fresh), ('approved', None, None))

    def test_unrecognised_decision_is_not_invented(self):
        a = decision('FIND-A1', 'FLEET-A', status='in_progress', decision_='made-up')
        self.assertEqual(self.status(a)[0], 'unknown')

    def test_in_flight_shows_the_decision(self):
        for d in ('approved', 'overridden', 'auto_approved'):
            a = decision('FIND-A1', 'FLEET-A', status='in_progress', decision_=d)
            self.assertEqual(self.status(a)[0], d)

    def test_informational_item_has_only_pending_or_expired(self):
        h = health('FIND-H1', 'FLEET-A')
        self.assertEqual(q.queue_status(h, decision('FIND-H1', 'FLEET-A'), NOW)[0], 'pending')

    def test_note_is_never_rendered(self):
        a = decision('FIND-A1', 'FLEET-A', status='failed', trail=[entry('failed')])
        item = q.queue_item(finding('FIND-A1', 'FLEET-A'), a, NOW)
        self.assertNotIn(SENTINEL, json.dumps(item))


# ── Queue state honesty, filters, summary, activity, agents ────────────────

class TestQueueState(unittest.TestCase):
    def test_agent_never_ran(self):
        status, body = get_queue(OPERATOR_A, tables(), feature='cost')
        self.assertEqual((body['queueState'], body['items'], body['asOf']), ('agent_never_ran', [], None))
        self.assertEqual(body['agents'][0]['agentId'], 'agent-fi-cost')
        self.assertEqual(body['agents'][0]['state'], 'never_ran')

    def test_one_agent_ran_and_another_never_did_is_not_empty(self):
        # The Recalls & Coverage screen: the health agent ran, the recall agent never has.
        ddb = tables(runs=[run_record('battery', '2026-10-03T02:20:00Z')])
        status, body = get_queue(OPERATOR_A, ddb, feature='recall,warranty,health')
        self.assertEqual((body['queueState'], body['neverRan']), ('agent_never_ran', ['agent-fi-recall-warranty']))

    def test_unreadable_runs_win_over_never_ran(self):
        # No items, health runs unreadable, FI agents never ran: unavailable, not "never ran".
        status, body = get_queue(OPERATOR_A, tables(runs_error=RuntimeError('x')), feature='recall,health')
        self.assertEqual((body['queueState'], body['reason']), ('unavailable', 'runs_unreadable'))

    def test_an_unreadable_agent_is_not_listed_as_never_ran(self):
        ddb = tables([health('FIND-H1', 'FLEET-A')], runs_error=RuntimeError('x'))
        status, body = get_queue(OPERATOR_A, ddb, feature='health')
        self.assertEqual((body['queueState'], body['neverRan']), ('data', []))
        self.assertEqual(body['agents'][0]['state'], 'unavailable')

    def test_recommended_events_carry_the_agent_version(self):
        status, body = get_queue(OPERATOR_A, tables([finding('FIND-A1', 'FLEET-A', agent_version='3.1.4')]))
        self.assertEqual(body['activity'][0]['agentVersion'], '3.1.4')

    def test_items_with_an_agent_that_never_ran_name_it(self):
        ddb = tables([health('FIND-H1', 'FLEET-A')], runs=[run_record('battery', '2026-10-03T02:20:00Z')])
        status, body = get_queue(OPERATOR_A, ddb)
        self.assertEqual(body['queueState'], 'data')
        # Stage D (2026-10-05-fi-fleet-health-stage-d D17) registers agent-fi-fleet-health.
        self.assertEqual(sorted(body['neverRan']), ['agent-fi-cost', 'agent-fi-fleet-health', 'agent-fi-rebalancing', 'agent-fi-recall-warranty'])

    def test_empty_after_a_run(self):
        ddb = tables(runs=[run_record('battery', '2026-10-03T02:20:00Z')])
        status, body = get_queue(OPERATOR_A, ddb, feature='health')
        self.assertEqual(body['queueState'], 'empty')
        self.assertEqual(body['asOf'], '2026-10-03T02:20:00Z')

    def test_read_error_is_unavailable(self):
        status, body = get_queue(OPERATOR_A, tables(findings_error=RuntimeError('boom')))
        self.assertEqual((status, body['queueState'], body['reason']), (200, 'unavailable', 'queue_unreadable'))
        status, body = get_queue(OPERATOR_A, tables(actions_error=RuntimeError('boom')))
        self.assertEqual(body['queueState'], 'unavailable')

    def test_page_cap_is_unavailable_not_partial(self):
        ddb = tables([finding(f'FIND-{i}', 'FLEET-A') for i in range(q.MAX_PAGES + 1)])
        ddb.Table(T_FINDINGS).page_size = 1
        status, body = get_queue(OPERATOR_A, ddb)
        self.assertEqual((body['queueState'], body['reason'], body['items']), ('unavailable', 'queue_incomplete', []))

    def test_paged_read_reads_every_page(self):
        ddb = tables([finding(f'FIND-{i}', 'FLEET-A') for i in range(3)])
        ddb.Table(T_FINDINGS).page_size = 1
        status, body = get_queue(OPERATOR_A, ddb)
        self.assertEqual(len(body['items']), 3)

    def test_runs_unreadable_with_no_items_is_unavailable(self):
        status, body = get_queue(OPERATOR_A, tables(runs_error=RuntimeError('x')), feature='health')
        self.assertEqual((body['queueState'], body['reason']), ('unavailable', 'runs_unreadable'))

    def test_malformed_matching_row_is_unavailable(self):
        status, body = get_queue(OPERATOR_A, tables([finding('FIND-A1', 'FLEET-A', headline=DROP)]))
        self.assertEqual(body['queueState'], 'unavailable')

    def test_unscoped_fleet_list_failure_is_unavailable(self):
        ddb = tables()
        ddb.Table('test-fleets').scan = MagicMock(side_effect=RuntimeError('x'))
        status, body = get_queue(ADMIN, ddb)
        self.assertEqual(body['queueState'], 'unavailable')


class TestFilters(unittest.TestCase):
    def setUp(self):
        self.rows = [
            finding('FIND-C1', 'FLEET-A'),
            finding('FIND-R1', 'FLEET-A', agent_id='agent-fi-recall-warranty', finding_kind='fleet.recall.vehicle'),
            finding('FIND-W1', 'FLEET-A', agent_id='agent-fi-recall-warranty',
                    finding_kind='fleet.warranty.claim_candidate'),
            finding('FIND-M1', 'FLEET-A', agent_id='agent-fi-rebalancing', finding_kind='fleet.rebalance.move',
                    location={'from_location_id': 'loc-downtown-01', 'to_location_id': 'loc-airport-02'}),
            finding('FIND-G1', 'FLEET-A', agent_id='agent-fi-rebalancing', finding_kind='fleet.rebalance.gap',
                    location={'location_id': 'loc-airport-02'}),
            health('FIND-H1', 'FLEET-A'),
        ]

    def ids(self, **query):
        status, body = get_queue(OPERATOR_A, tables(self.rows, [decision('FIND-C1', 'FLEET-A')]), **query)
        self.assertEqual(status, 200, body)
        return sorted(i['findingId'] for i in body['items'])

    def test_feature(self):
        self.assertEqual(self.ids(feature='cost'), ['FIND-C1'])
        self.assertEqual(self.ids(feature='recall,warranty,health'), ['FIND-H1', 'FIND-R1', 'FIND-W1'])
        self.assertEqual(self.ids(feature='rebalancing'), ['FIND-G1', 'FIND-M1'])

    def test_location_matches_any_location_id(self):
        self.assertEqual(self.ids(location='loc-airport-02'), ['FIND-G1', 'FIND-M1'])
        self.assertEqual(self.ids(location='loc-downtown-01'), ['FIND-M1'])

    def test_status(self):
        self.assertEqual(self.ids(status='approved'), ['FIND-C1'])
        self.assertNotIn('FIND-C1', self.ids(status='pending'))

    def test_bad_filter_is_400(self):
        for query in ({'feature': 'everything'}, {'status': 'done'}, {'location': 'a b'}):
            status, body = get_queue(OPERATOR_A, tables(self.rows), **query)
            self.assertEqual(status, 400, query)


class TestSummaryActivityAgents(unittest.TestCase):
    def test_summary_counts(self):
        rows = [finding('FIND-1', 'FLEET-A'), finding('FIND-2', 'FLEET-A'),
                health('FIND-H', 'FLEET-A')]
        status, body = get_queue(OPERATOR_A, tables(rows, [decision('FIND-2', 'FLEET-A')]))
        s = body['summary']
        self.assertEqual((s['total'], s['awaitingDecision'], s['informational']), (3, 1, 1))
        self.assertEqual(s['byStatus'], {'pending': 2, 'approved': 1})
        self.assertEqual(s['pendingEstimatedValueUsd'], 40)

    def test_activity_merges_recommended_decided_and_transitions(self):
        a = decision('FIND-1', 'FLEET-A', status='failed', created_at='2026-10-03T14:50:00Z',
                     trail=[entry('failed', at='2026-10-03T14:51:00Z', failure_kind='executor_terminal_error',
                                  failure_reason='DMS did not accept the request (HTTP 400).', error_status=400)])
        status, body = get_queue(OPERATOR_A, tables([finding('FIND-1', 'FLEET-A')], [a]))
        types = [(e['type'], e['at']) for e in body['activity']]
        self.assertEqual(types, [('status', '2026-10-03T14:51:00Z'), ('decided', '2026-10-03T14:50:00Z'),
                                 ('recommended', '2026-10-03T14:00:00Z')])
        self.assertEqual(body['activity'][0]['failureReason'], 'DMS did not accept the request (HTTP 400).')
        self.assertEqual(body['activity'][1]['decidedByKind'], 'operator')
        self.assertNotIn(SENTINEL, json.dumps(body['activity']))

    def test_activity_ignores_actions_without_a_decision(self):
        other = {'action_id': 'AVX-ACT-other', 'finding_id': 'FIND-1', 'fleet_id': 'FLEET-A',
                 'status': 'executed', 'created_at': '2026-10-03T14:59:00Z', 'updated_at': '2026-10-03T14:59:00Z',
                 'parameters': {'symptom_note': SENTINEL}}
        status, body = get_queue(OPERATOR_A, tables([finding('FIND-1', 'FLEET-A')], [other]))
        self.assertEqual([e['type'] for e in body['activity']], ['recommended'])
        self.assertEqual(body['items'][0]['queueStatus'], 'pending')

    def test_activity_is_capped_with_a_total(self):
        rows = [finding(f'FIND-{i}', 'FLEET-A') for i in range(q.MAX_ACTIVITY + 5)]
        status, body = get_queue(OPERATOR_A, tables(rows))
        self.assertEqual((len(body['activity']), body['activityTotal']), (q.MAX_ACTIVITY, q.MAX_ACTIVITY + 5))

    def test_staleness_by_cadence(self):
        runs = [run_record('battery', '2026-10-02T11:59:00Z'),       # 27 h 1 m: stale
                run_record('tires', '2026-10-02T12:01:00Z'),         # 26 h 59 m: fresh
                run_record('diagnostics', '2026-10-03T12:59:00Z'),   # 2 h 1 m: stale
                run_record('evaluator', '2026-09-01T00:00:00Z', agent='agent-fi-evaluator')]
        out = q.agent_runs(tables(runs=runs).Table(T_RUNS), ['agent-2-vehicle-health', 'agent-fi-evaluator'], NOW)
        comps = {c['component']: c for a in out for c in a['components']}
        self.assertTrue(comps['battery']['stale'])
        self.assertFalse(comps['tires']['stale'])
        self.assertTrue(comps['diagnostics']['stale'])
        self.assertEqual(comps['brakes']['state'], 'never_ran')
        self.assertFalse(comps['evaluator']['stale'])
        self.assertEqual(out[0]['lastRanAt'], '2026-10-03T12:59:00Z')
        self.assertEqual(out[1]['state'], 'ran')

    def test_newest_run_is_read(self):
        runs = [run_record('diagnostics', '2026-10-03T14:00:00Z'), run_record('diagnostics', '2026-10-03T14:55:00Z')]
        ddb = tables(runs=runs)
        out = q.agent_runs(ddb.Table(T_RUNS), ['agent-2-vehicle-health'], NOW)
        diag = [c for c in out[0]['components'] if c['component'] == 'diagnostics'][0]
        self.assertEqual(diag['startedAt'], '2026-10-03T14:55:00Z')
        self.assertFalse(ddb.Table(T_RUNS).queries[-1]['forward'])


# ── Writes: CMS's check 1 before AVX (spec D6) — mutation target ───────────

class TestWriteGate(unittest.TestCase):
    def setUp(self):
        self.rows = [finding('FIND-A1', 'FLEET-A'), finding('FIND-B1', 'FLEET-B'),
                     health('FIND-H1', 'FLEET-A'), finding('FIND-NOFLEET', DROP, scope={'vin': 'MRDN0000000000001'})]
        self.avx_action = decision('FIND-A1', 'FLEET-A', created_by=SENTINEL,
                                   decided_by={'kind': 'operator', 'id': SENTINEL})
        self.avx_action.pop('fleet_id')

    def approve(self, c, fid, body=None, avx=None, **kw):
        avx = avx or FakeAvx(200, json.loads(json.dumps(self.avx_action, default=str)))
        self.ddb = tables(self.rows)
        status, out = call(c, 'POST', f'{q.ACTIONS_PATH}/{fid}/approve', self.ddb,
                           body=None if body is None else json.dumps(body), avx=avx, **kw)
        return status, out, avx

    def test_operator_approves_own_fleet_item_with_their_own_token(self):
        status, out, avx = self.approve(OPERATOR_A, 'FIND-A1')
        self.assertEqual(status, 200, out)
        (req,) = avx.requests
        self.assertEqual(req['url'], 'https://avx.example.invalid/staging/findings/FIND-A1/approve')
        self.assertEqual((req['method'], req['auth']), ('POST', TOKEN))
        self.assertEqual(req['body'], {'action_kind': 'acknowledge_only', 'target_system': 'none', 'parameters': {}})
        self.assertLessEqual(req['timeout'], 25)
        self.assertEqual(out['item']['queueStatus'], 'approved')
        self.assertNotIn(SENTINEL, json.dumps(out))

    def test_operator_on_another_fleets_item_is_refused_and_avx_is_never_called(self):
        status, out, avx = self.approve(OPERATOR_A, 'FIND-B1')
        self.assertEqual((status, out['error']), (403, 'fleet_not_in_scope'))
        self.assertEqual(avx.requests, [])

    def test_decline_on_another_fleets_item_is_refused_and_avx_is_never_called(self):
        avx = FakeAvx(200, {})
        status, out = call(OPERATOR_A, 'POST', f'{q.ACTIONS_PATH}/FIND-B1/decline', tables(self.rows), avx=avx)
        self.assertEqual(status, 403)
        self.assertEqual(avx.requests, [])

    def test_fleet_viewer_and_guest_cannot_approve(self):
        for c in (VIEWER, GUEST):
            status, out, avx = self.approve(c, 'FIND-A1')
            self.assertEqual((status, out['error']), (403, 'read_only'), c)
            self.assertEqual(avx.requests, [])
            # Refused before the Finding is even read.
            self.assertEqual(self.ddb.Table(T_FINDINGS).gets, [])

    def test_admin_who_is_also_a_viewer_cannot_decide(self):
        for verb in ('approve', 'decline'):
            avx = FakeAvx(200, {})
            self.ddb = tables(self.rows)
            status, out = call(ADMIN_VIEWER, 'POST', f'{q.ACTIONS_PATH}/FIND-A1/{verb}', self.ddb, avx=avx)
            self.assertEqual((status, out['error']), (403, 'read_only'), verb)
            self.assertEqual(avx.requests, [])
            self.assertEqual(self.ddb.Table(T_FINDINGS).gets, [])

    def test_caller_without_an_operator_group_cannot_approve(self):
        status, out, avx = self.approve(caller(groups=('fleet-driver',)), 'FIND-A1')
        self.assertEqual(status, 403)
        self.assertEqual(avx.requests, [])

    def test_platform_admin_reaches_avx_for_any_fleet(self):
        status, out, avx = self.approve(ADMIN, 'FIND-B1')
        self.assertEqual(len(avx.requests), 1)

    def test_missing_finding_is_403_for_scoped_and_404_for_unscoped(self):
        self.assertEqual(self.approve(OPERATOR_A, 'FIND-NONE')[0], 403)
        self.assertEqual(self.approve(ADMIN, 'FIND-NONE')[0], 404)

    def test_finding_with_no_fleet_is_refused(self):
        status, out, avx = self.approve(ADMIN, 'FIND-NOFLEET')
        self.assertEqual(status, 403)
        self.assertEqual(avx.requests, [])

    def test_informational_item_is_not_approvable(self):
        status, out, avx = self.approve(OPERATOR_A, 'FIND-H1')
        self.assertEqual((status, out['error']), (400, 'not_a_queue_item'))
        self.assertEqual(avx.requests, [])

    def test_override_forwards_the_operators_parameters(self):
        status, out, avx = self.approve(OPERATOR_A, 'FIND-A1', body={'parameters': {'x': 1}})
        self.assertEqual(avx.requests[0]['body']['parameters'], {'x': 1})

    def test_body_fields_other_than_parameters_are_refused(self):
        status, out, avx = self.approve(OPERATOR_A, 'FIND-A1', body={'decided_by': 'someone'})
        self.assertEqual(status, 400)
        self.assertEqual(avx.requests, [])

    def test_avx_refusal_is_passed_through_as_status_and_code_only(self):
        avx = FakeAvx(403, {'error': 'insufficient scope to approve this finding', 'message': SENTINEL})
        status, out, _ = self.approve(OPERATOR_A, 'FIND-A1', avx=avx)
        self.assertEqual((status, out['error'], out['avxStatus']), (403, 'avx_refused', 403))
        self.assertNotIn(SENTINEL, json.dumps(out))

    def test_already_decided_carries_the_action_id(self):
        avx = FakeAvx(409, {'error': 'already_decided', 'action_id': q.decision_id('FIND-A1')})
        status, out, _ = self.approve(OPERATOR_A, 'FIND-A1', avx=avx)
        self.assertEqual((status, out['error'], out['actionId']), (409, 'already_decided', q.decision_id('FIND-A1')))

    def test_avx_server_error_unreachable_and_unconfigured(self):
        self.assertEqual(self.approve(OPERATOR_A, 'FIND-A1', avx=FakeAvx(500, {}))[0], 502)
        self.assertEqual(self.approve(OPERATOR_A, 'FIND-A1', avx=FakeAvx(error=TimeoutError()))[1]['error'],
                         'avx_unreachable')
        env = {k: v for k, v in STAGE_ENV.items() if k != 'AVX_API_ENDPOINT'}
        status, out, avx = self.approve(OPERATOR_A, 'FIND-A1', env=env)
        self.assertEqual((status, out['error']), (503, 'approvals_unavailable'))
        self.assertEqual(avx.requests, [])
        for bad in ('http://avx.example.invalid', 'https://avx.example.invalid?x=1', 'https://u@avx.example.invalid'):
            self.assertIsNone(q.avx_base_url({'AVX_API_ENDPOINT': bad}), bad)

    def test_no_token_is_401(self):
        status, out, avx = self.approve(OPERATOR_A, 'FIND-A1', headers={})
        self.assertEqual(status, 401)
        self.assertEqual(avx.requests, [])

    def test_bearer_prefix_is_stripped_before_forwarding(self):
        status, out, avx = self.approve(OPERATOR_A, 'FIND-A1', headers={'authorization': f'Bearer {TOKEN}'})
        self.assertEqual(avx.requests[0]['auth'], TOKEN)

    def test_failed_approve_shows_its_reason_at_once(self):
        failed = dict(self.avx_action, status='failed', audit_trail=[entry(
            'failed', failure_kind='executor_terminal_error', error_status=400,
            failure_reason='DMS did not accept the request (HTTP 400).')])
        status, out, _ = self.approve(OPERATOR_A, 'FIND-A1', avx=FakeAvx(200, failed))
        self.assertEqual((out['item']['queueStatus'], out['item']['statusReason'], out['item']['errorStatus']),
                         ('failed', 'DMS did not accept the request (HTTP 400).', 400))

    def test_decline_forwards_the_reason(self):
        avx = FakeAvx(200, dict(self.avx_action, status='declined', decision='declined'))
        status, out = call(OPERATOR_A, 'POST', f'{q.ACTIONS_PATH}/FIND-A1/decline', tables(self.rows),
                           body=json.dumps({'reason': 'Handled offline'}), avx=avx)
        self.assertEqual(status, 200)
        self.assertEqual(avx.requests[0]['url'], 'https://avx.example.invalid/staging/findings/FIND-A1/decline')
        self.assertEqual(avx.requests[0]['body'], {'reason': 'Handled offline'})
        self.assertEqual(out['item']['queueStatus'], 'rejected')
        status, _ = call(OPERATOR_A, 'POST', f'{q.ACTIONS_PATH}/FIND-A1/decline', tables(self.rows),
                         body=json.dumps({'reason': 'x' * 501}), avx=FakeAvx())
        self.assertEqual(status, 400)

    def test_path_segments_cannot_escape(self):
        status, out, avx = self.approve(OPERATOR_A, 'FIND%2F..%2Fx')
        self.assertEqual(status, 400)
        self.assertEqual(avx.requests, [])
        self.assertEqual(q._path('findings', 'a/b', 'approve'), '/findings/a%2Fb/approve')

    def test_redirects_are_not_followed(self):
        self.assertIsNone(q._NoRedirect().redirect_request(None, None, 302, 'x', {}, 'https://evil.example.invalid/'))

    def test_the_real_opener_does_not_carry_the_token_through_a_redirect(self):
        """Behaviour, not presence: AVX answering 302 must not send the token on (security review Cycle 5)."""
        import http.server
        import threading

        seen = []

        class Elsewhere(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                seen.append(self.headers.get('Authorization'))
                self.send_response(200)
                self.end_headers()

            def do_GET(self):  # noqa: N802
                self.do_POST()

            def log_message(self, *a):
                pass

        other = http.server.HTTPServer(('127.0.0.1', 0), Elsewhere)

        class Redirector(Elsewhere):
            def do_POST(self):  # noqa: N802
                self.send_response(302)
                self.send_header('Location', f'http://127.0.0.1:{other.server_port}/steal')
                self.send_header('Content-Length', '0')
                self.end_headers()

        avx = http.server.HTTPServer(('127.0.0.1', 0), Redirector)
        threads = [threading.Thread(target=srv.serve_forever, daemon=True) for srv in (avx, other)]
        for t in threads:
            t.start()
        try:
            status, body = q.call_avx(f'http://127.0.0.1:{avx.server_port}', 'POST', '/findings/F/approve',
                                      TOKEN, {})
        finally:
            avx.shutdown()
            other.shutdown()
        self.assertEqual(status, 302)
        self.assertEqual(seen, [])


class TestRuleWrites(unittest.TestCase):
    def put(self, c, fleet='FLEET-A', body=None, avx=None):
        avx = avx or FakeAvx(200, {'fleet_id': fleet, 'rule_id': 'r1', 'action_kind': 'acknowledge_only',
                                   'enabled': False, 'created_by': SENTINEL, 'updated_at': '2026-10-03T14:00:00Z'})
        status, out = call(c, 'PUT', f'{q.RULES_PATH}/{fleet}/r1', tables(),
                           body=json.dumps(body if body is not None else {'actionKind': 'acknowledge_only'}),
                           avx=avx)
        return status, out, avx

    def test_operator_creates_a_rule_on_their_fleet(self):
        status, out, avx = self.put(OPERATOR_A)
        self.assertEqual(status, 200)
        (req,) = avx.requests
        self.assertEqual(req['url'], 'https://avx.example.invalid/staging/approval-rules/fleet/FLEET-A/r1')
        self.assertEqual((req['method'], req['auth'], req['body']), ('PUT', TOKEN, {'action_kind': 'acknowledge_only'}))
        self.assertEqual(out['rule']['enabled'], False)

    def test_created_by_never_reaches_the_browser(self):
        status, out, _ = self.put(OPERATOR_A)
        self.assertNotIn(SENTINEL, json.dumps(out))
        self.assertNotIn('createdBy', out['rule'])
        self.assertNotIn('created_by', out['rule'])

    def test_operator_on_another_fleet_is_refused_before_avx(self):
        status, out, avx = self.put(OPERATOR_A, fleet='FLEET-B')
        self.assertEqual((status, out['error']), (403, 'fleet_not_in_scope'))
        self.assertEqual(avx.requests, [])

    def test_viewer_cannot_write_rules(self):
        status, out, avx = self.put(VIEWER)
        self.assertEqual(status, 403)
        self.assertEqual(avx.requests, [])

    def test_admin_who_is_also_a_viewer_cannot_write_rules(self):
        status, out, avx = self.put(ADMIN_VIEWER)
        self.assertEqual((status, out['error']), (403, 'read_only'))
        self.assertEqual(avx.requests, [])
        avx = FakeAvx(204)
        status, out = call(ADMIN_VIEWER, 'DELETE', f'{q.RULES_PATH}/FLEET-A/r1', tables(), avx=avx)
        self.assertEqual(status, 403)
        self.assertEqual(avx.requests, [])

    def test_enable_is_forwarded_as_a_boolean_only(self):
        status, out, avx = self.put(OPERATOR_A, body={'enabled': True})
        self.assertEqual(avx.requests[0]['body'], {'enabled': True})
        status, out, avx = self.put(OPERATOR_A, body={'enabled': 'true'})
        self.assertEqual(status, 400)
        status, out, avx = self.put(OPERATOR_A, body={'created_by': 'x'})
        self.assertEqual(status, 400)

    def test_platform_admin_needs_fleet_membership_to_write_rules(self):
        # AVX gives platform-admin no bypass of fleet membership for rules (contract § 6); nor does CMS.
        status, out, avx = self.put(ADMIN)
        self.assertEqual((status, out['error']), (403, 'fleet_not_in_scope'))
        self.assertEqual(avx.requests, [])
        member = caller(groups=('platform-admin',), fleets=('FLEET-A',), unscoped=True, sub='sub-admin-a')
        status, out, avx = self.put(member)
        self.assertEqual((status, len(avx.requests)), (200, 1))

    def test_delete(self):
        avx = FakeAvx(204, None)
        status, out = call(OPERATOR_A, 'DELETE', f'{q.RULES_PATH}/FLEET-A/r1', tables(), avx=avx)
        self.assertEqual((status, out), (204, None))
        self.assertEqual(avx.requests[0]['method'], 'DELETE')
        status, out = call(OPERATOR_A, 'DELETE', f'{q.RULES_PATH}/FLEET-B/r1', tables(), avx=FakeAvx(204))
        self.assertEqual(status, 403)

    def test_rules_screen_lists_what_can_never_be_auto_approved(self):
        status, body = call(OPERATOR_A, 'GET', q.RULES_PATH, tables(), query={'fleetId': 'FLEET-A'})
        self.assertEqual(body['ruleableKinds'], ['acknowledge_only', 'book_fleet_service'])
        guarded = {k['actionKind']: k['guardrail'] for k in body['neverAutoApproved']}
        self.assertEqual({k: g for k, g in guarded.items() if g},
                         {'exempt_recall': 'G1', 'ground_vehicle': 'G2', 'submit_warranty_claim': 'G3',
                          'complete_recall': 'G4'})
        self.assertEqual(body['rulesState'], 'empty')


class TestContractPins(unittest.TestCase):
    def test_decision_id_literal(self):
        # The same literal AVX pins in lambdas/api-avx-findings/tests/test_decline_override.py.
        self.assertEqual(q.decision_id('FIND-decline-00000000-0000-0000-0000-000000000001'),
                         'AVX-ACT-2e9e1581-571a-8940-5628-be69b348a2bf')

    def test_queue_reads_use_the_pinned_indexes(self):
        ddb = tables([finding('FIND-A1', 'FLEET-A')])
        get_queue(OPERATOR_A, ddb)
        (fq,) = ddb.Table(T_FINDINGS).queries
        (aq,) = ddb.Table(T_ACTIONS).queries
        self.assertEqual((fq['IndexName'], fq['names']['#pk'], fq['expr']), ('by_fleet', 'fleet_id', '#pk = :pk'))
        # The row filter's own names never reuse the key condition's placeholder.
        self.assertTrue(all(n == '#pk' or n.startswith('#fq') for n in fq['names']), fq['names'])
        self.assertEqual((aq['IndexName'], aq['names'], aq['forward']), ('by_fleet', {'#pk': 'fleet_id'}, False))

    def test_table_names_follow_the_stage(self):
        self.assertEqual(q.table_names({'DEPLOYMENT_STAGE': 'staging'}), {
            'findings': 'vsa-staging-avx-findings', 'actions': 'vsa-staging-avx-actions',
            'runs': 'vsa-staging-avx-agent-runs', 'rules': 'vsa-staging-avx-approval-rules'})
        self.assertIsNone(q.table_names({}))


if __name__ == '__main__':
    unittest.main()




# ── Queue `asOf` + `neverRan` derivation (issues/2026-10-09-fi-cost-queue-defects/) ──

class TestAsOfAndNeverRanWithItemsPresent(unittest.TestCase):
    """The queue read used to say "Cost agent has not run yet" and "As of unknown"
    even when it was already listing that agent's items. The cost agent's run
    record is missing (its `components` tuple is empty, so it never emits one),
    but the findings themselves prove it ran.

    After the fix:
      1. `asOf` falls back to the newest `item.computedAt` when no agent has a
         `lastRanAt`.
      2. `neverRan` suppresses any agent whose id appears as `item.agentId` on
         at least one shown row.
    """

    def test_as_of_falls_back_to_newest_item_computed_at(self):
        rows = [
            finding('FIND-A1', 'FLEET-A', computed_at='2026-10-08T09:00:00Z'),
            finding('FIND-A2', 'FLEET-A', computed_at='2026-10-08T19:30:00Z'),
            finding('FIND-A3', 'FLEET-A', computed_at='2026-10-07T06:00:00Z'),
        ]
        ddb = tables(rows)
        status, body = get_queue(OPERATOR_A, ddb)
        self.assertEqual(status, 200)
        # Newest among the three items.
        self.assertEqual(body['asOf'], '2026-10-08T19:30:00Z')

    def test_never_ran_suppresses_agents_that_produced_items(self):
        rows = [finding('FIND-A1', 'FLEET-A')]  # agent-fi-cost by default
        ddb = tables(rows)
        status, body = get_queue(OPERATOR_A, ddb)
        self.assertEqual(status, 200)
        self.assertNotIn('agent-fi-cost', body['neverRan'],
                         "A queue listing cost agent findings must not report "
                         "the cost agent as never-ran — issues/2026-10-09-fi-cost-queue-defects/.")

    def test_mutation_as_of_fallback_absent_breaks_this_test(self):
        """Positive control for the asOf fallback: with items present and no run
        records, the response must NOT be null.
        """
        rows = [finding('FIND-A1', 'FLEET-A', computed_at='2026-10-08T19:30:00Z')]
        ddb = tables(rows)
        _, body = get_queue(OPERATOR_A, ddb)
        self.assertIsNotNone(body['asOf'],
                             "asOf must be derived from the newest item when no agent run exists")

    def test_mutation_never_ran_suppression_catches_regression(self):
        """Positive control for the neverRan suppression: with ONLY an item whose
        agentId is in the agent list, that agent must not be reported as never-ran.
        Narrow the view to `feature=cost` so the only relevant agent is agent-fi-cost.
        """
        rows = [finding('FIND-A1', 'FLEET-A', agent_id='agent-fi-cost')]
        ddb = tables(rows)
        _, body = get_queue(OPERATOR_A, ddb, feature='cost')
        self.assertEqual(body['neverRan'], [],
                         "No agent should be reported as never-ran when every "
                         "relevant agent produced at least one item.")



class TestFleetHealthFeature(unittest.TestCase):
    """Stage D (spec 2026-10-05-fi-fleet-health-stage-d D17, task 7.4): the fleet-health
    agent's items are their own feature, never Agent 2's `health` (whose items move to the
    Service page) and never recall's."""

    def test_fleet_health_findings_are_the_fleet_health_feature(self):
        self.assertEqual(q.feature_of(
            {"finding_kind": "fleet.health.service", "agent_id": "agent-fi-fleet-health"}), "fleet-health")
        self.assertEqual(q.feature_of({"agent_id": "agent-fi-fleet-health"}), "fleet-health")
        self.assertEqual(q.feature_of(
            {"finding_kind": "health.brakes", "agent_id": "agent-2-vehicle-health"}), "health")

    def test_fleet_health_agent_registered_with_its_daily_component(self):
        self.assertEqual(q.FEATURE_AGENTS["fleet-health"], ("agent-fi-fleet-health",))
        self.assertEqual(q.AGENTS["agent-fi-fleet-health"][1], (("service", "daily"),))
        self.assertIn("fleet-health", q.FEATURES)


if __name__ == '__main__':
    unittest.main()
