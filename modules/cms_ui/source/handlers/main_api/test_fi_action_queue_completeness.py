"""FI Action Queue reads complete for a fleet past the old 10-page cap.

Issue 2026-10-24-fi-queue-incomplete-carshare. Properties under test:

  * A fleet whose findings need more than the old cap of 10 pages reads complete.
  * Every request stays inside one time budget for all of its AVX reads, checked before
    each page and shared across fleets; when it is spent the answer is `queue_incomplete`,
    never a cut list. A store that never stops paging is stopped by the backstop.
  * An answer larger than one Lambda response can carry is withheld as `queue_incomplete`.
  * Another fleet's items never appear, however many pages a read takes.
  * feature_of() is unchanged by its move to a rule table (the server-side row filter reads
    the same table; its DynamoDB semantics are tested on moto, see
    tests/test_fi_queue_prefilter_moto.py, and live).

Run from ``modules/cms_ui/source/handlers/main_api/``::

    python3 -m pytest test_fi_action_queue_completeness.py -v
"""
from __future__ import annotations

import contextlib
import inspect
import io
import itertools
import json
import re
import os
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_fi_action_queue import (  # noqa: E402  (sets up the stubs and env first)
    ADMIN, NOW, OPERATOR_A, T_ACTIONS, T_FINDINGS, caller, finding, get_queue, health, q, tables, call,
)


class Clock:
    """A clock that moves only when a query or scan is made."""

    def __init__(self, per_call=0.0):
        self.t, self.per_call = 1000.0, per_call

    def __call__(self):
        return self.t

    def tick(self):
        self.t += self.per_call


def ticking(ddb, clock, names=(T_FINDINGS,)):
    """Make each query on the named tables advance `clock`."""
    for name in names:
        table = ddb.Table(name)
        real = table.query

        def query(_real=real, **kw):
            clock.tick()
            return _real(**kw)
        table.query = query
    return ddb


def printed(fn):
    """Run fn(); return (its result, what it printed)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        out = fn()
    return out, buf.getvalue()


def get(c, ddb, clock=None, **query):
    resp = q.route(method='GET', path=q.ACTIONS_PATH, query=query, raw_body=None, headers={},
                   caller=c, dynamodb=ddb, environ={'DEPLOYMENT_STAGE': 'unittest',
                                                    'FLEETS_TABLE_NAME': 'test-fleets'},
                   now=NOW, clock=clock or Clock())
    return json.loads(resp['body'])


def fleet_rows(fleet, n, prefix='FIND'):
    return [finding(f'{prefix}-{fleet}-{i:03d}', fleet, computed_at=f'2026-10-03T{i // 60:02d}:{i % 60:02d}:00Z')
            for i in range(n)]


# ── Past the old cap ────────────────────────────────────────────────────────

class TestPastTheOldCap(unittest.TestCase):
    def test_fleet_needing_25_pages_reads_complete(self):
        ddb = tables(fleet_rows('FLEET-A', 25))
        ddb.Table(T_FINDINGS).page_size = 1
        body = get(OPERATOR_A, ddb)
        self.assertEqual((body['queueState'], len(body['items'])), ('data', 25))
        self.assertEqual(len(ddb.Table(T_FINDINGS).queries), 25)
        self.assertEqual({i['findingId'] for i in body['items']},
                         {f'FIND-FLEET-A-{i:03d}' for i in range(25)})

    def test_backstop_stops_a_store_that_never_stops_paging(self):
        ddb = tables()
        calls = []

        def endless(**kw):
            calls.append(kw)
            if len(calls) > q.MAX_PAGES + 5:
                raise AssertionError('read past the backstop')
            return {'Items': [], 'LastEvaluatedKey': {'n': len(calls)}}
        ddb.Table(T_FINDINGS).query = endless
        body, log = printed(lambda: get(OPERATOR_A, ddb))
        self.assertEqual((body['queueState'], body['reason'], body['items']),
                         ('unavailable', 'queue_incomplete', []))
        self.assertEqual(len(calls), q.MAX_PAGES)
        # The live test reads these lines to tell a spent budget from an oversized answer.
        self.assertIn('fi_action_queue: page backstop reached; answer withheld', log)

    def test_backstop_is_far_above_any_demo_fleet(self):
        # car-share is 13 pages today; the backstop is not the limit a real fleet meets.
        self.assertGreaterEqual(q.MAX_PAGES, 100)


# ── Time budget ─────────────────────────────────────────────────────────────

class TestTimeBudget(unittest.TestCase):
    def test_spent_budget_withholds_the_answer_and_stops_reading(self):
        clock = Clock(per_call=1.0)
        ddb = ticking(tables(fleet_rows('FLEET-A', 30)), clock)
        ddb.Table(T_FINDINGS).page_size = 1
        with patch.object(q, 'READ_BUDGET_SECONDS', 18.0):
            body, log = printed(lambda: get(OPERATOR_A, ddb, clock))
        self.assertEqual((body['queueState'], body['reason'], body['items'], body['activity']),
                         ('unavailable', 'queue_incomplete', [], []))
        # Checked before each page: pages 1-18 start at t+0..t+17; page 19 would start at t+18.
        self.assertEqual(len(ddb.Table(T_FINDINGS).queries), 18)
        self.assertIn('fi_action_queue: read budget spent; answer withheld', log)
        self.assertNotIn('bytes as Lambda sends it', log)

    def test_read_inside_the_budget_completes(self):
        clock = Clock(per_call=1.0)
        ddb = ticking(tables(fleet_rows('FLEET-A', 17)), clock)
        ddb.Table(T_FINDINGS).page_size = 1
        with patch.object(q, 'READ_BUDGET_SECONDS', 18.0):
            body = get(OPERATOR_A, ddb, clock)
        self.assertEqual((body['queueState'], len(body['items'])), ('data', 17))

    def test_budget_is_shared_across_fleets(self):
        clock = Clock(per_call=1.0)
        two = caller(fleets=('FLEET-A', 'FLEET-B'))
        ddb = ticking(tables(fleet_rows('FLEET-A', 14) + fleet_rows('FLEET-B', 6)), clock)
        ddb.Table(T_FINDINGS).page_size = 1
        with patch.object(q, 'READ_BUDGET_SECONDS', 18.0):
            body = get(two, ddb, clock)
        # A takes 14 pages and B needs 6 more: 20 one-second pages don't fit in 18 s, though
        # each fleet alone would.
        self.assertEqual((body['queueState'], body['reason']), ('unavailable', 'queue_incomplete'))
        self.assertEqual(len(ddb.Table(T_FINDINGS).queries), 18)

    def test_budget_counts_the_actions_reads(self):
        clock = Clock(per_call=1.0)
        ddb = ticking(tables(fleet_rows('FLEET-A', 10)), clock, names=(T_FINDINGS, T_ACTIONS))
        ddb.Table(T_FINDINGS).page_size = 1
        calls = []

        def endless_actions(**kw):
            calls.append(kw)
            clock.tick()
            if len(calls) > 40:
                raise AssertionError('actions read past any budget')
            return {'Items': [], 'LastEvaluatedKey': {'n': len(calls)}}
        ddb.Table(T_ACTIONS).query = endless_actions
        with patch.object(q, 'READ_BUDGET_SECONDS', 18.0):
            body = get(OPERATOR_A, ddb, clock)
        self.assertEqual((body['queueState'], body['reason']), ('unavailable', 'queue_incomplete'))
        # 10 findings pages, then the actions read gets the 8 seconds that are left.
        self.assertEqual((len(ddb.Table(T_FINDINGS).queries), len(calls)), (10, 8))

    def test_budget_counts_the_fleet_list_scan(self):
        clock = Clock(per_call=1.0)
        ddb = tables([finding('FIND-A1', 'FLEET-A')])
        scans = []

        def endless_scan(**kw):
            scans.append(kw)
            clock.tick()
            if len(scans) > q.MAX_PAGES + 5:
                raise AssertionError('scan read past the backstop')
            return {'Items': [{'fleetId': 'FLEET-A'}], 'LastEvaluatedKey': {'k': len(scans)}}
        ddb.Table('test-fleets').scan = endless_scan
        with patch.object(q, 'READ_BUDGET_SECONDS', 18.0):
            body = get(ADMIN, ddb, clock)
        self.assertEqual((body['queueState'], body['reason']), ('unavailable', 'queue_incomplete'))
        self.assertEqual(len(scans), 18)

    def test_slow_fleet_list_leaves_no_time_for_the_findings(self):
        clock = Clock(per_call=1.0)
        ddb = tables([finding('FIND-A1', 'FLEET-A')])
        fleets_scan = ddb.Table('test-fleets').scan

        def slow_scan(**kw):
            clock.t += 18.0
            return fleets_scan(**kw)
        ddb.Table('test-fleets').scan = slow_scan
        with patch.object(q, 'READ_BUDGET_SECONDS', 18.0):
            body = get(ADMIN, ddb, clock)
        self.assertEqual((body['queueState'], body['reason']), ('unavailable', 'queue_incomplete'))
        # Checked before each page: no findings page starts once the budget is gone.
        self.assertEqual(ddb.Table(T_FINDINGS).queries, [])

    def test_route_and_read_queue_use_the_monotonic_clock_by_default(self):
        for fn in (q.route, q.read_queue):
            self.assertIs(inspect.signature(fn).parameters['clock'].default, time.monotonic, fn.__name__)

    def test_budget_fits_api_gateway(self):
        """API Gateway gives a REST integration 29 s. Measured 2026-10-24 inside the deployed
        Lambda: 0.73 s per full 1 MB page (worst seen ~1.2 s), Init 0.85 s; building and
        serialising the largest answer (~7,000 items) ~2 s. Keep 3 s spare."""
        worst_page, cold_start, build, spare = 1.2, 0.9, 2.0, 3.0
        self.assertLessEqual(q.READ_BUDGET_SECONDS + worst_page + cold_start + build + spare, 29.0)
        # And not so small that today's largest read (car-share, 13 pages ~9.5 s) misses it.
        self.assertGreaterEqual(q.READ_BUDGET_SECONDS, 13 * 0.73 * 1.5)

    def test_view_page_respects_budget(self):
        """view=page uses the same _Budget as other views: a spent budget withholds the answer."""
        clock = Clock(per_call=1.0)
        ddb = ticking(tables(fleet_rows('FLEET-A', 30)), clock)
        ddb.Table(T_FINDINGS).page_size = 1
        with patch.object(q, 'READ_BUDGET_SECONDS', 18.0):
            body, log = printed(lambda: get(OPERATOR_A, ddb, clock, view='page'))
        self.assertEqual((body['queueState'], body.get('reason')),
                         ('unavailable', 'queue_incomplete'))
        self.assertIn('fi_action_queue: read budget spent; answer withheld', log)


# ── Response size ───────────────────────────────────────────────────────────

def big_rows(n=30):
    ev = [{'kind': 'cost.delta', 'source': 'adp', 'value': {'note': 'x' * 400},
           'computed_at': '2026-10-03T13:00:00Z', 'provenance': 'live', 'vin': None}] * 8
    return [finding(f'FIND-{i:03d}', 'FLEET-A', evidence=ev) for i in range(n)]


class TestResponseSize(unittest.TestCase):
    def test_answer_over_the_limit_is_withheld(self):
        with patch.object(q, 'MAX_RESPONSE_BYTES', 50_000):
            body, log = printed(lambda: get(OPERATOR_A, tables(big_rows())))
        self.assertEqual((body['queueState'], body['reason'], body['items'], body['activity'],
                          body['summary']['total']), ('unavailable', 'queue_incomplete', [], [], 0))
        self.assertRegex(log, r'fi_action_queue: answer is \d+ bytes as Lambda sends it; withheld')
        self.assertNotIn('read budget spent', log)

    def test_route_body_is_ascii_so_the_size_is_exact(self):
        rows = [finding('FIND-U1', 'FLEET-A', headline='Zoë → ✓ "quoted" back\\slash', detail='Ünïcode')]
        resp = q.route(method='GET', path=q.ACTIONS_PATH, query={}, raw_body=None, headers={},
                       caller=OPERATOR_A, dynamodb=tables(rows), environ={'DEPLOYMENT_STAGE': 'unittest'},
                       now=NOW, clock=Clock())
        self.assertEqual(json.loads(resp['body'])['items'][0]['headline'], 'Zoë → ✓ "quoted" back\\slash')
        self.assertTrue(resp['body'].isascii())
        self.assertEqual(q.lambda_body_bytes(resp['body']), len(json.dumps(resp['body'])))

    def test_answer_at_the_limit_is_sent_and_one_byte_over_is_not(self):
        rows = big_rows()
        with patch.object(q, 'MAX_RESPONSE_BYTES', 10 ** 9):
            resp = q.route(method='GET', path=q.ACTIONS_PATH, query={}, raw_body=None, headers={},
                           caller=OPERATOR_A, dynamodb=tables(rows),
                           environ={'DEPLOYMENT_STAGE': 'unittest'}, now=NOW, clock=Clock())
        size = q.lambda_body_bytes(resp['body'])
        self.assertGreater(size, 50_000)
        with patch.object(q, 'MAX_RESPONSE_BYTES', size):
            self.assertEqual(get(OPERATOR_A, tables(rows))['queueState'], 'data')
        with patch.object(q, 'MAX_RESPONSE_BYTES', size - 1):
            self.assertEqual(get(OPERATOR_A, tables(rows))['reason'], 'queue_incomplete')

    def test_size_is_measured_as_lambda_escapes_the_body(self):
        for obj in ({'a': 'plain'}, {'q': 'say "hi"', 'b': 'back\\slash', 'u': 'Zoë → ✓', 'n': 'line\nbreak'},
                    [{'k': '\\"\\'} for _ in range(50)]):
            text = json.dumps(obj)
            self.assertEqual(q.lambda_body_bytes(text), len(json.dumps(text)), obj)

    def test_limit_leaves_room_under_lambdas_response_limit(self):
        self.assertEqual(q.LAMBDA_RESPONSE_LIMIT_BYTES, 6_291_556)
        # statusCode, the CORS headers main_api adds and the wrapper fit in what is left.
        self.assertLessEqual(q.MAX_RESPONSE_BYTES + 64 * 1024, q.LAMBDA_RESPONSE_LIMIT_BYTES)
        self.assertGreaterEqual(q.MAX_RESPONSE_BYTES, 4_000_000)


# ── Scope across pages ──────────────────────────────────────────────────────

class TestScopeAcrossPages(unittest.TestCase):
    def test_rows_naming_another_fleet_on_a_late_page_never_appear(self):
        own = fleet_rows('FLEET-A', 24)
        stray = [finding('FIND-B-STRAY', 'FLEET-B'), finding('FIND-C-STRAY', 'FLEET-C')]
        pages = [[r] for r in own[:15]] + [stray] + [[r] for r in own[15:]]
        ddb = tables()
        seen = []

        def misbehaving_index(**kw):
            seen.append(kw['ExpressionAttributeValues'][':pk'])
            i = kw.get('ExclusiveStartKey', {}).get('n', 0)
            out = {'Items': pages[i]}
            if i + 1 < len(pages):
                out['LastEvaluatedKey'] = {'n': i + 1}
            return out
        ddb.Table(T_FINDINGS).query = misbehaving_index
        body = get(OPERATOR_A, ddb)
        self.assertEqual(body['queueState'], 'data')
        self.assertEqual({i['findingId'] for i in body['items']}, {r['finding_id'] for r in own})
        self.assertEqual(set(seen), {'FLEET-A'})

    def test_each_findings_query_names_only_a_held_fleet(self):
        two = caller(fleets=('FLEET-A', 'FLEET-B'))
        ddb = tables(fleet_rows('FLEET-A', 12) + fleet_rows('FLEET-B', 12) + fleet_rows('FLEET-C', 12))
        ddb.Table(T_FINDINGS).page_size = 1
        body = get(two, ddb, feature='cost')
        self.assertEqual(len(body['items']), 24)
        for qy in ddb.Table(T_FINDINGS).queries:
            self.assertIn(qy['value'], ('FLEET-A', 'FLEET-B'))
        self.assertNotIn('FLEET-C', json.dumps(body))


# ── The row filter's shape (semantics: moto and live tests) ──────────────────

def old_feature_of(finding_):
    """feature_of() before issue 2026-10-24-fi-queue-incomplete-carshare, frozen here."""
    kind = finding_.get("finding_kind") if isinstance(finding_.get("finding_kind"), str) else ""
    agent = finding_.get("agent_id") if isinstance(finding_.get("agent_id"), str) else ""
    if kind.startswith("fleet.cost.") or agent == "agent-fi-cost":
        return "cost"
    if kind.startswith("fleet.warranty."):
        return "warranty"
    if kind.startswith("fleet.recall.") or agent == "agent-fi-recall-warranty":
        return "recall"
    if kind.startswith("fleet.rebalance.") or agent == "agent-fi-rebalancing":
        return "rebalancing"
    if kind.startswith("fleet.health.") or agent == "agent-fi-fleet-health":
        return "fleet-health"
    if kind.startswith("health.") or agent == "agent-2-vehicle-health":
        return "health"
    return "other"


class TestRowFilterShape(unittest.TestCase):
    KINDS = ('fleet.cost.anomaly', 'fleet.warranty.claim_candidate', 'fleet.recall.vehicle',
             'fleet.rebalance.move', 'fleet.health.service', 'health.battery', 'fleet.other.x',
             'fleet.cost', 'health', '', None, 7, ['health.battery'])
    AGENTS = ('agent-fi-cost', 'agent-fi-recall-warranty', 'agent-fi-rebalancing', 'agent-fi-fleet-health',
              'agent-2-vehicle-health', 'agent-fi-evaluator', 'agent-x', '', None, 3)

    def test_feature_of_is_unchanged(self):
        for kind, agent in itertools.product(self.KINDS, self.AGENTS):
            row = {'finding_kind': kind, 'agent_id': agent}
            self.assertEqual(q.feature_of(row), old_feature_of(row), row)
        self.assertEqual(q.feature_of({}), 'other')

    def test_findings_queries_carry_the_filter_and_actions_queries_do_not(self):
        ddb = tables([finding('FIND-A1', 'FLEET-A')])
        get(OPERATOR_A, ddb, feature='cost')
        (fq,) = ddb.Table(T_FINDINGS).queries
        (aq,) = ddb.Table(T_ACTIONS).queries
        # The request's features and the request's `now` reach the filter.
        expression, names, values = q.findings_filter(['cost'], '2026-10-03T15:00:00Z')
        self.assertEqual(fq['filter'], expression)
        self.assertNotEqual(fq['filter'], q.findings_filter(None, '2026-10-03T15:00:00Z')[0])
        self.assertEqual(fq['values'][':fqnow'], '2026-10-03T15:00:00Z')
        self.assertEqual(fq['values'], {':pk': 'FLEET-A', **values})
        self.assertEqual(fq['names'], {'#pk': 'fleet_id', **names})
        self.assertIsNone(aq['filter'])

    def test_every_placeholder_is_used_for_every_feature_set(self):
        """DynamoDB rejects a Query holding a placeholder no expression uses (checked against
        staging 2026-10-24: ValidationException ... unused in expressions)."""
        sets = [None] + [list(c) for n in range(1, len(q.FEATURES) + 1)
                         for c in itertools.combinations(q.FEATURES, n)]
        self.assertEqual(len(sets), 64)
        for features in sets:
            expression, names, values = q.findings_filter(features, '2026-10-03T15:00:00Z')
            for key in [*names, *values]:
                self.assertRegex(expression, re.escape(key) + r'(?![A-Za-z0-9_])', (features, key))

    def test_every_feature_set_reads_through_the_route(self):
        rows = [finding('FIND-A1', 'FLEET-A'), health('FIND-H1', 'FLEET-A')]
        for n in range(1, len(q.FEATURES) + 1):
            for combo in itertools.combinations(q.FEATURES, n):
                body = get(OPERATOR_A, tables(rows), feature=','.join(combo))
                self.assertNotEqual(body['queueState'], 'unavailable', (combo, body.get('reason')))

    def test_every_requestable_feature_has_a_rule(self):
        self.assertEqual({f for f, _, _ in q._FEATURE_RULES}, set(q.FEATURES))

    def test_passing_a_filter_does_not_change_the_answer_over_the_same_rows(self):
        """The fake doesn't apply the filter (the moto and live tests check what DynamoDB keeps),
        but it does reject unused placeholders as DynamoDB does, so this checks that adding the
        filter to the Query is accepted and leaves the route's own checks deciding the answer."""
        rows = [finding('FIND-A1', 'FLEET-A'), health('FIND-H1', 'FLEET-A'),
                health('FIND-H-EXP', 'FLEET-A', expires_at='2026-10-01T00:00:00Z'),
                finding('FIND-W1', 'FLEET-A', agent_id='agent-fi-cost', finding_kind='fleet.warranty.claim_candidate')]
        for feature in (None, 'cost', 'warranty', 'health', 'recall,warranty'):
            qs = {'feature': feature} if feature else {}
            with_filter = get(OPERATOR_A, tables(rows), **qs)
            with patch.object(q, 'findings_filter', lambda features, now_iso, **_: None):
                without = get(OPERATOR_A, tables(rows), **qs)
            self.assertEqual(with_filter, without, feature)


if __name__ == '__main__':
    unittest.main()
