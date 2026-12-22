"""FI Action Queue ``view`` parameter properties.

Issue 2026-10-24-fi-queue-incomplete-carshare, overview follow-up.
See issues/.../overview-followup/tests-backend.md (properties 1-7).

Run from ``modules/cms_ui/source/handlers/main_api/``::

    python3 -m pytest test_fi_action_queue_views.py -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_fi_action_queue import (  # noqa: E402  (stubs set up there)
    ADMIN, NOW, OPERATOR_A, OPERATOR_B, T_ACTIONS, T_FINDINGS,
    caller, finding, health, decision, tables, get_queue, q, DROP,
)


# ── Helpers ──────────────────────────────────────────────────────────────────

def _body(c, ddb, **query):
    """Call GET /actions and assert 200; return the parsed body."""
    status, body = get_queue(c, ddb, **query)
    assert status == 200, (status, body)
    return body


def _rec(**over):
    """A minimal valid recommended_action dict."""
    r = {'action_kind': 'acknowledge_only', 'target_system': 'none',
         'parameters': {}, 'estimated_value_usd': Decimal('40')}
    r.update(over)
    return r


def _fi(fid, fleet='FLEET-A', severity='attention',
        computed_at='2026-10-03T14:00:00Z', **over):
    """A pending FI (non-informational, feature=cost) finding; caller may override any key."""
    defaults = dict(finding_kind='fleet.cost.anomaly', agent_id='agent-fi-cost',
                    recommended_action=_rec())
    defaults.update(over)
    return finding(fid, fleet, severity=severity, computed_at=computed_at, **defaults)


def _warrant(fid, fleet='FLEET-A', severity='attention',
             computed_at='2026-10-03T14:00:00Z', **over):
    """A pending warranty finding."""
    return finding(fid, fleet, severity=severity, computed_at=computed_at,
                   finding_kind='fleet.warranty.claim_candidate',
                   agent_id='agent-fi-recall-warranty',
                   recommended_action=_rec(), **over)


def _top_corpus():
    """27 awaiting items: 2 crit / 10 high / 10 med / 5 low.

    Timestamps are *intentionally interleaved* so that the time-only order differs from
    the priority order — HIGH-0 (14:59) is newer than CRIT-0 (14:58), so removing the
    priority sort (M3) puts HIGH-0 first instead of CRIT-0 first.
    All timestamps are distinct to keep the stable sort deterministic.
    """
    rows = []
    # 10 high items at even-minute offsets from 14:00; highest is 14:40
    for i in range(10):
        rows.append(_fi(f'HIGH-{i}', severity='attention',
                        computed_at=f'2026-10-03T14:{40 - 2 * i:02d}:00Z'))
    # 2 critical items: CRIT-0 (14:59) and CRIT-1 (14:58) — NEWER than all highs
    for i, ct in enumerate(['2026-10-03T14:59:00Z', '2026-10-03T14:58:00Z']):
        rows.append(_fi(f'CRIT-{i}', severity='p0', computed_at=ct))
    # 10 medium items at 14:29 down to 14:20
    for i in range(10):
        rows.append(_fi(f'MED-{i}', severity='soon',
                        computed_at=f'2026-10-03T14:{29 - i:02d}:00Z',
                        finding_kind='fleet.recall.vehicle',
                        agent_id='agent-fi-recall-warranty'))
    # 5 low items at 14:19 down to 14:15
    for i in range(5):
        rows.append(_fi(f'LOW-{i}', severity='other_sev',
                        computed_at=f'2026-10-03T14:{19 - i:02d}:00Z',
                        finding_kind='fleet.warranty.claim_candidate',
                        agent_id='agent-fi-recall-warranty'))
    return rows  # 27 items, all awaiting


def _bf_corpus():
    """26 awaiting warranty items for byFeature.awaiting tests (> TOP_ITEMS=25).

    Includes: positive/negative/zero/missing/bool values; operator-required;
    missing agentId (→ None); 19 medium items to exceed the cut.
    """
    rows = [
        # high, positive value 100
        finding('BF-H-POS', 'FLEET-A', finding_kind='fleet.warranty.claim_candidate',
                agent_id='agent-fi-recall-warranty', severity='attention',
                computed_at='2026-10-03T14:01:00Z',
                recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                    'parameters': {}, 'estimated_value_usd': Decimal('100')}),
        # high, negative value -50
        finding('BF-H-NEG', 'FLEET-A', finding_kind='fleet.warranty.claim_candidate',
                agent_id='agent-fi-recall-warranty', severity='attention',
                computed_at='2026-10-03T14:02:00Z',
                recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                    'parameters': {}, 'estimated_value_usd': Decimal('-50')}),
        # high, zero value
        finding('BF-H-ZERO', 'FLEET-A', finding_kind='fleet.warranty.claim_candidate',
                agent_id='agent-fi-recall-warranty', severity='attention',
                computed_at='2026-10-03T14:03:00Z',
                recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                    'parameters': {}, 'estimated_value_usd': Decimal('0')}),
        # high, missing estimated_value_usd → estimatedValueUsd=None → unvalued
        finding('BF-H-MISS', 'FLEET-A', finding_kind='fleet.warranty.claim_candidate',
                agent_id='agent-fi-recall-warranty', severity='attention',
                computed_at='2026-10-03T14:04:00Z',
                recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                    'parameters': {}}),
        # high, bool True → not numeric → estimatedValueUsd=None → unvalued
        finding('BF-H-BOOL', 'FLEET-A', finding_kind='fleet.warranty.claim_candidate',
                agent_id='agent-fi-recall-warranty', severity='attention',
                computed_at='2026-10-03T14:05:00Z',
                recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                    'parameters': {}, 'estimated_value_usd': True}),
        # critical, operator required (submit_warranty_claim → G3)
        finding('BF-C-OPR', 'FLEET-A', finding_kind='fleet.warranty.claim_candidate',
                agent_id='agent-fi-recall-warranty', severity='p0',
                computed_at='2026-10-03T14:06:00Z',
                recommended_action={'action_kind': 'submit_warranty_claim',
                                    'target_system': 'dms', 'parameters': {},
                                    'estimated_value_usd': Decimal('200')}),
        # critical, missing agent_id → agentId=None (goes last in agentIds sort)
        finding('BF-C-NOAG', 'FLEET-A', finding_kind='fleet.warranty.claim_candidate',
                agent_id=DROP, severity='p0',
                computed_at='2026-10-03T14:07:00Z',
                recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                    'parameters': {}, 'estimated_value_usd': Decimal('50')}),
    ]
    # 19 medium items to push total past TOP_ITEMS=25
    for i in range(19):
        rows.append(finding(f'BF-M-{i:02d}', 'FLEET-A',
                            finding_kind='fleet.warranty.claim_candidate',
                            agent_id='agent-fi-recall-warranty', severity='soon',
                            computed_at=f'2026-10-03T13:{i:02d}:00Z',
                            recommended_action={'action_kind': 'acknowledge_only',
                                               'target_system': 'none', 'parameters': {},
                                               'estimated_value_usd': Decimal('10')}))
    return rows  # 7 + 19 = 26 awaiting warranty items


# ── 1. view parameter validation ──────────────────────────────────────────────

class TestViewParameter(unittest.TestCase):
    """view absent/""/full give the same body (except the view field); unknowns → 400."""

    def setUp(self):
        self.rows = [_fi('FIND-A1'), health('FIND-H1', 'FLEET-A')]

    def _strip_view(self, body):
        b = dict(body)
        b.pop('view', None)
        return json.dumps(b, sort_keys=True)

    def test_control_absent_gives_full_view_and_reads_queue(self):
        status, body = get_queue(OPERATOR_A, tables(self.rows))
        self.assertEqual(status, 200)
        self.assertEqual(body['view'], 'full')
        self.assertGreater(len(body['items']), 0)  # queue was actually read

    def test_empty_string_equals_full(self):
        _, full = get_queue(OPERATOR_A, tables(self.rows), view='full')
        _, empty_str = get_queue(OPERATOR_A, tables(self.rows), view='')
        self.assertEqual(empty_str['view'], 'full')
        self.assertEqual(self._strip_view(full), self._strip_view(empty_str))

    def test_explicit_full_equals_absent(self):
        _, no_view = get_queue(OPERATOR_A, tables(self.rows))
        _, explicit = get_queue(OPERATOR_A, tables(self.rows), view='full')
        self.assertEqual(self._strip_view(no_view), self._strip_view(explicit))

    def test_unknown_values_are_400_with_no_table_read(self):
        for bad in ('top2', 'FULL', 'summary,top'):
            ddb = tables(self.rows)
            status, body = get_queue(OPERATOR_A, ddb, view=bad)
            self.assertEqual((status, body.get('error')), (400, 'invalid_filter'), bad)
            self.assertEqual(ddb.Table(T_FINDINGS).queries, [], f'table read on bad view={bad!r}')
            self.assertEqual(ddb.Table(T_ACTIONS).queries, [], f'actions read on bad view={bad!r}')


# ── 2. summary view ───────────────────────────────────────────────────────────

class TestSummaryView(unittest.TestCase):
    """items/activity empty; summary/activityTotal/queueState/asOf/agents/neverRan match full."""

    def _rows_and_actions(self):
        rows = [_fi('A1', computed_at='2026-10-03T14:00:00Z'),
                _fi('A2', computed_at='2026-10-03T13:00:00Z'),
                health('H1', 'FLEET-A')]
        acts = [decision('A1', 'FLEET-A', status='completed', decision_='approved')]
        return rows, acts

    def test_control_full_has_items_and_activity(self):
        rows, acts = self._rows_and_actions()
        body = _body(OPERATOR_A, tables(rows, acts))
        self.assertGreater(len(body['items']), 0)
        self.assertGreater(len(body['activity']), 0)

    def test_summary_items_empty(self):
        rows, acts = self._rows_and_actions()
        body = _body(OPERATOR_A, tables(rows, acts), view='summary')
        self.assertEqual(body['items'], [])

    def test_summary_activity_empty(self):
        rows, acts = self._rows_and_actions()
        body = _body(OPERATOR_A, tables(rows, acts), view='summary')
        self.assertEqual(body['activity'], [])

    def test_summary_fields_match_full(self):
        rows, acts = self._rows_and_actions()
        full = _body(OPERATOR_A, tables(rows, acts))
        summ = _body(OPERATOR_A, tables(rows, acts), view='summary')
        for key in ('summary', 'activityTotal', 'queueState', 'asOf', 'agents', 'neverRan'):
            self.assertEqual(summ[key], full[key], key)

    def test_summary_itemsTotal_equals_full_item_count(self):
        rows, acts = self._rows_and_actions()
        full = _body(OPERATOR_A, tables(rows, acts))
        summ = _body(OPERATOR_A, tables(rows, acts), view='summary')
        self.assertEqual(summ['itemsTotal'], len(full['items']))


# ── 3. activity view ──────────────────────────────────────────────────────────

class TestActivityView(unittest.TestCase):
    """items empty; activity equals full's; itemsTotal == full's item count."""

    def _rows_and_actions(self):
        rows = [_fi('A1'), _fi('A2'), health('H1', 'FLEET-A')]
        acts = [decision('A1', 'FLEET-A', status='completed', decision_='approved')]
        return rows, acts

    def test_control_full_has_items_and_activity(self):
        rows, acts = self._rows_and_actions()
        body = _body(OPERATOR_A, tables(rows, acts))
        self.assertGreater(len(body['items']), 0)
        self.assertGreater(len(body['activity']), 0)

    def test_activity_items_empty(self):
        rows, acts = self._rows_and_actions()
        body = _body(OPERATOR_A, tables(rows, acts), view='activity')
        self.assertEqual(body['items'], [])

    def test_activity_feed_equals_full(self):
        rows, acts = self._rows_and_actions()
        full = _body(OPERATOR_A, tables(rows, acts))
        actv = _body(OPERATOR_A, tables(rows, acts), view='activity')
        self.assertEqual(actv['activity'], full['activity'])
        self.assertGreater(len(actv['activity']), 0)

    def test_activity_itemsTotal_equals_full_count(self):
        rows, acts = self._rows_and_actions()
        full = _body(OPERATOR_A, tables(rows, acts))
        actv = _body(OPERATOR_A, tables(rows, acts), view='activity')
        self.assertEqual(actv['itemsTotal'], len(full['items']))


# ── 4. top view ───────────────────────────────────────────────────────────────

class TestTopView(unittest.TestCase):
    """TOP_ITEMS highest-priority awaiting items; decisions_only filter."""

    def test_control_top_returns_top_item(self):
        body = _body(OPERATOR_A, tables([_fi('FIND-A1')]), view='top')
        self.assertEqual(body['view'], 'top')
        self.assertEqual(body['items'][0]['findingId'], 'FIND-A1')

    def test_top_cut_at_top_items_when_more_available(self):
        body = _body(OPERATOR_A, tables(_top_corpus()), view='top')
        self.assertEqual(len(body['items']), q.TOP_ITEMS)

    def test_top_itemsTotal_is_total_awaiting_not_the_cut(self):
        body = _body(OPERATOR_A, tables(_top_corpus()), view='top')
        self.assertEqual(body['itemsTotal'], 27)

    def test_top_items_ordered_critical_high_medium_low_then_newest(self):
        body = _body(OPERATOR_A, tables(_top_corpus()), view='top')
        ids = [i['findingId'] for i in body['items']]
        expected = (
            ['CRIT-0', 'CRIT-1']
            + [f'HIGH-{i}' for i in range(10)]
            + [f'MED-{i}' for i in range(10)]
            + ['LOW-0', 'LOW-1', 'LOW-2']
        )
        self.assertEqual(ids, expected)

    def test_top_exactly_top_items_when_exactly_that_many_awaiting(self):
        rows = [_fi(f'EX-{i:02d}', severity='attention',
                    computed_at=f'2026-10-03T14:{i:02d}:00Z') for i in range(q.TOP_ITEMS)]
        body = _body(OPERATOR_A, tables(rows), view='top')
        self.assertEqual((len(body['items']), body['itemsTotal']), (q.TOP_ITEMS, q.TOP_ITEMS))

    def test_top_activity_empty(self):
        body = _body(OPERATOR_A, tables(_top_corpus()), view='top')
        self.assertEqual(body['activity'], [])

    def test_top_informational_only_corpus_has_no_items_zero_summary_informational(self):
        rows = [health(f'H-{i}', 'FLEET-A') for i in range(5)]
        body = _body(OPERATOR_A, tables(rows), view='top')
        self.assertEqual(body['items'], [])
        self.assertEqual(body['itemsTotal'], 0)
        self.assertEqual(body['summary']['informational'], 0)

    def test_top_other_feature_excluded_from_items_and_itemsTotal(self):
        # feature='other' → awaiting_decision returns False → not counted
        other = finding('OTHER-1', 'FLEET-A', agent_id='agent-x', finding_kind='other.thing',
                        recommended_action=_rec())
        cost = _fi('COST-1')
        body = _body(OPERATOR_A, tables([other, cost]), view='top')
        fids = [i['findingId'] for i in body['items']]
        self.assertIn('COST-1', fids)
        self.assertNotIn('OTHER-1', fids)
        self.assertEqual(body['itemsTotal'], 1)

    def test_top_findings_queries_carry_decisions_only_filter(self):
        # The decisions_only filter adds ") AND attribute_type(#fqra, :fqM)" at the end of keep.
        ddb = tables([_fi('FIND-A1')])
        _body(OPERATOR_A, ddb, view='top')
        (fq,) = ddb.Table(T_FINDINGS).queries
        now_iso = q._iso(NOW)
        top_expr, _, _ = q.findings_filter(None, now_iso, decisions_only=True)
        self.assertEqual(fq['filter'], top_expr)

    def test_non_top_views_do_not_carry_decisions_only_filter(self):
        now_iso = q._iso(NOW)
        nontop_expr, _, _ = q.findings_filter(None, now_iso, decisions_only=False)
        for view in ('full', 'summary', 'activity'):
            ddb = tables([_fi('FIND-A1')])
            _body(OPERATOR_A, ddb, view=view)
            (fq,) = ddb.Table(T_FINDINGS).queries
            self.assertEqual(fq['filter'], nontop_expr, view)

    def test_unrenderable_row_makes_top_unavailable(self):
        # unrenderable (missing headline) triggers unavailable before the informational skip
        bad = finding('BAD', 'FLEET-A', headline=DROP, recommended_action=_rec())
        body = _body(OPERATOR_A, tables([bad, _fi('FIND-A1')]), view='top')
        self.assertEqual((body['queueState'], body.get('reason')),
                         ('unavailable', 'queue_unreadable'))

    def test_unrenderable_informational_row_makes_top_unavailable(self):
        """The fail-closed check runs before the `top` skip of non-map rows (brief D2): an
        unrenderable row that is also informational must not be skipped as informational."""
        for bad in (health('BAD-NO-HEADLINE', 'FLEET-A', headline=DROP),
                    health('BAD-EMPTY-HEADLINE', 'FLEET-A', headline=''),
                    health('BAD-EXPIRED', 'FLEET-A', headline=DROP, expires_at='2026-10-01T00:00:00Z'),
                    finding('BAD-NO-ID', 'FLEET-A', finding_id=DROP, recommended_action=DROP)):
            control = _body(OPERATOR_A, tables([_fi('FIND-A1')]), view='top')
            self.assertEqual(control['queueState'], 'data')
            body = _body(OPERATOR_A, tables([bad, _fi('FIND-A1')]), view='top')
            self.assertEqual((body['queueState'], body.get('reason'), body['items']),
                             ('unavailable', 'queue_unreadable', []), bad.get('finding_id'))

    def test_severity_is_case_insensitive_in_order_and_counts(self):
        rows = [_fi('LOW-NEW', severity='other', computed_at='2026-10-03T14:59:00Z'),
                _fi('CRIT-UPPER', severity='P0', computed_at='2026-10-03T14:00:00Z'),
                _fi('HIGH-MIXED', severity='Attention', computed_at='2026-10-03T14:10:00Z'),
                _fi('MED-UPPER', severity='SOON', computed_at='2026-10-03T14:20:00Z')]
        body = _body(OPERATOR_A, tables(rows), view='top')
        self.assertEqual([i['findingId'] for i in body['items']],
                         ['CRIT-UPPER', 'HIGH-MIXED', 'MED-UPPER', 'LOW-NEW'])
        by_priority = body['summary']['byFeature']['cost']['awaiting']['byPriority']
        self.assertEqual({k: v['count'] for k, v in by_priority.items()},
                         {'critical': 1, 'high': 1, 'medium': 1, 'low': 1})

    def test_top_describes_decision_rows_only(self):
        """Pinned on purpose (review cycle 1 W1, overview-followup/brief.md R1): `top` doesn't read
        informational rows, so a fleet with only health rows and no run records answers
        `agent_never_ran` with no asOf in `top`, where `full` answers `data` from those rows."""
        rows = [health('H-1', 'FLEET-A', computed_at='2026-10-03T14:20:00Z')]
        full = _body(OPERATOR_A, tables(rows))
        top = _body(OPERATOR_A, tables(rows), view='top')
        self.assertEqual((full['queueState'], full['asOf']), ('data', '2026-10-03T14:20:00Z'))
        self.assertEqual((top['queueState'], top['asOf'], top['itemsTotal']), ('agent_never_ran', None, 0))
        self.assertEqual(top['summary']['total'], 0)
        self.assertEqual(top['activityTotal'], 0)
        self.assertIn('agent-2-vehicle-health', top['neverRan'])
        self.assertNotIn('agent-2-vehicle-health', full['neverRan'])


# ── 5. summary.byFeature.awaiting ────────────────────────────────────────────

class TestSummaryByFeature(unittest.TestCase):
    """byPriority counts/values, unvalued, operatorRequired, agentIds; Σ == awaitingDecision;
    identical in full and top; computed over all items, not the cut."""

    @classmethod
    def setUpClass(cls):
        cls.rows = _bf_corpus()
        cls.full = _body(OPERATOR_A, tables(cls.rows))
        cls.top = _body(OPERATOR_A, tables(cls.rows), view='top')

    def _aw(self, body=None):
        """byFeature['warranty']['awaiting'] from the given body (default: full)."""
        if body is None:
            body = self.full
        return body['summary']['byFeature']['warranty']['awaiting']

    def test_control_full_has_awaiting_byPriority(self):
        self.assertIn('high', self._aw()['byPriority'])

    def test_byPriority_sum_equals_awaitingDecision(self):
        bf = self.full['summary']['byFeature']['warranty']
        total = sum(c['count'] for c in self._aw()['byPriority'].values())
        self.assertEqual(total, bf['awaitingDecision'])
        self.assertEqual(total, self.full['summary']['awaitingDecision'])

    def test_byPriority_counts_correct(self):
        bp = self._aw()['byPriority']
        self.assertEqual(bp['high']['count'], 5)
        self.assertEqual(bp['critical']['count'], 2)
        self.assertEqual(bp['medium']['count'], 19)
        self.assertNotIn('low', bp)

    def test_value_usd_includes_negatives(self):
        # high items: 100 + (−50) + 0 = 50; the two unvalued don't change the sum
        self.assertEqual(self._aw()['byPriority']['high']['valueUsd'], 50.0)

    def test_unvalued_counts_missing_and_bool(self):
        # BF-H-MISS (no key) and BF-H-BOOL (bool True → None) → 2 unvalued
        self.assertEqual(self._aw()['unvalued'], 2)

    def test_positive_value_usd_sums_only_positives(self):
        # 100 + 200 + 50 + 19×10 = 540
        self.assertEqual(self._aw()['positiveValueUsd'], 540.0)

    def test_operator_required_count(self):
        # only BF-C-OPR has submit_warranty_claim
        self.assertEqual(self._aw()['operatorRequired'], 1)

    def test_agent_ids_distinct_sorted_none_last(self):
        # 'agent-fi-recall-warranty' (most items) and None (BF-C-NOAG)
        self.assertEqual(self._aw()['agentIds'], ['agent-fi-recall-warranty', None])

    def test_numeric_rejects_bool_directly(self):
        # M8: _numeric admits bool → _numeric(True) would return True; must be False.
        # _public_recommended_action already excludes bools before _summary sees the value,
        # so this directly tests the _numeric guard on the bool type.
        self.assertFalse(q._numeric(True))
        self.assertFalse(q._numeric(False))
        self.assertTrue(q._numeric(1))
        self.assertTrue(q._numeric(1.5))
        self.assertFalse(q._numeric(None))

    def test_summary_is_the_same_in_full_and_top(self):
        # corpus has no informational rows → shown set is the same in both views
        self.assertEqual(self.full['summary'], self.top['summary'])

    def test_summary_computed_over_all_items_not_the_cut(self):
        # items is cut to TOP_ITEMS=25
        self.assertEqual(len(self.top['items']), q.TOP_ITEMS)
        # but summary and itemsTotal cover all 26 awaiting items
        self.assertEqual(self.top['summary']['awaitingDecision'], 26)
        self.assertEqual(self.top['itemsTotal'], 26)


# ── 6. fleet scope in every view ─────────────────────────────────────────────

class TestViewScoping(unittest.TestCase):
    """Another fleet's items never appear in any view; counts reflect the correct fleet."""

    _FLEET_A = [_fi(f'A-{i:02d}', computed_at=f'2026-10-03T14:{i:02d}:00Z') for i in range(3)]
    _STRAY = [finding('B-01', 'FLEET-B', recommended_action=_rec(), agent_id='agent-stray-b'),
              finding('C-01', 'FLEET-C', recommended_action=_rec(), agent_id='agent-stray-c')]

    def _install_misbehaving(self, ddb, all_rows):
        """Findings index returns all_rows regardless of queried fleet."""
        def misbehaving_index(**kw):
            return {'Items': all_rows}
        ddb.Table(T_FINDINGS).query = misbehaving_index
        ddb.Table(T_ACTIONS).query = lambda **kw: {'Items': []}

    def test_control_fleet_a_items_in_full_view(self):
        body = _body(OPERATOR_A, tables(self._FLEET_A + self._STRAY))
        self.assertEqual({i['findingId'] for i in body['items']},
                         {r['finding_id'] for r in self._FLEET_A})

    def test_misbehaving_index_stray_rows_excluded_in_every_view(self):
        for view in q.VIEWS:
            ddb = tables()
            self._install_misbehaving(ddb, self._FLEET_A + self._STRAY)
            body = _body(OPERATOR_A, ddb, view=view)
            body_str = json.dumps(body)
            for stray in self._STRAY:
                self.assertNotIn(stray['finding_id'], body_str,
                                 f'stray {stray["finding_id"]} in view={view}')
            self.assertEqual(body['itemsTotal'], 3, view)
            self.assertEqual(body['summary']['total'], 3, view)
            self.assertNotIn('agent-stray', body_str, view)
            self.assertEqual(body['summary']['byFeature']['cost']['awaiting']['agentIds'],
                             ['agent-fi-cost'], view)

    def test_operator_b_never_sees_fleet_a_rows_in_every_view(self):
        rows = [_fi('A-01'), _fi('A-02'), _fi('A-03', agent_id='agent-only-a'),
                finding('B-01', 'FLEET-B', recommended_action=_rec())]
        for view in q.VIEWS:
            body = _body(OPERATOR_B, tables(rows), view=view)
            self.assertNotIn('A-0', json.dumps(body), f'view={view}')
            self.assertNotIn('agent-only-a', json.dumps(body), f'view={view}')
            # A scope leak in summary/activity shows only in the counts.
            self.assertEqual((body['itemsTotal'], body['summary']['total'],
                              body['summary']['awaitingDecision']), (1, 1, 1), f'view={view}')

    def test_two_fleet_caller_queries_name_only_held_fleets(self):
        two = caller(fleets=('FLEET-A', 'FLEET-B'))
        rows = (self._FLEET_A + [finding('B-01', 'FLEET-B', recommended_action=_rec()),
                                  finding('C-01', 'FLEET-C', recommended_action=_rec())])
        for view in q.VIEWS:
            ddb = tables(rows, fleets=('FLEET-A', 'FLEET-B', 'FLEET-C'))
            _body(two, ddb, view=view)
            queried = {x['value'] for x in ddb.Table(T_FINDINGS).queries}
            self.assertNotIn('FLEET-C', queried, f'view={view}')
            self.assertTrue(queried <= {'FLEET-A', 'FLEET-B'}, (view, queried))


# ── 7. size guard in every view ───────────────────────────────────────────────

class TestSizeGuard(unittest.TestCase):
    """MAX_RESPONSE_BYTES=100 withholds the answer as queue_incomplete in every view."""

    def setUp(self):
        ev = [{'kind': 'cost.delta', 'source': 'adp', 'value': {'note': 'x' * 400},
               'computed_at': '2026-10-03T13:00:00Z', 'provenance': 'live', 'vin': None}] * 8
        self.rows = [_fi(f'FIND-{i:03d}', evidence=ev) for i in range(10)]

    def test_control_real_limit_allows_answer(self):
        body = _body(OPERATOR_A, tables(self.rows))
        self.assertEqual(body['queueState'], 'data')

    def test_each_view_measures_its_own_answer(self):
        """A limit between the small views' answers and the full answer withholds only `full`:
        the point of the views is that their answers fit where the full one doesn't."""
        ev = [{'kind': 'cost.delta', 'source': 'adp', 'value': {'note': 'x' * 400},
               'computed_at': '2026-10-03T13:00:00Z', 'provenance': 'live', 'vin': None}] * 4
        rows = [_fi(f'BIG-{i:03d}', evidence=ev, computed_at=f'2026-10-03T13:{i:02d}:00Z')
                for i in range(q.TOP_ITEMS * 2 + 10)]
        sizes = {}
        for view in q.VIEWS:
            status, body = get_queue(OPERATOR_A, tables(rows), view=view)
            sizes[view] = q.lambda_body_bytes(json.dumps(body))
        small = max(sizes[v] for v in ('summary', 'activity', 'top'))
        self.assertLess(small + 2000, sizes['full'], sizes)
        with patch.object(q, 'MAX_RESPONSE_BYTES', small + 1000):
            for view in q.VIEWS:
                body = _body(OPERATOR_A, tables(rows), view=view)
                # `full` and `page` carry all items so they can be as large as `full`.
                expected = 'unavailable' if view in ('full', 'page') else 'data'
                self.assertEqual(body['queueState'], expected, (view, sizes))

    def test_limit_100_withholds_unavailable_queue_incomplete_in_every_view(self):
        for view in q.VIEWS:
            with patch.object(q, 'MAX_RESPONSE_BYTES', 100):
                body = _body(OPERATOR_A, tables(self.rows), view=view)
            self.assertEqual((body['queueState'], body.get('reason')),
                             ('unavailable', 'queue_incomplete'), f'view={view}')
            self.assertEqual(body['items'], [], view)


if __name__ == '__main__':
    unittest.main()
