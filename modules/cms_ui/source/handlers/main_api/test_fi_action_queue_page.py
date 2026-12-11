"""FI Action Queue ``view=page`` paged backend — task C1.

Spec: .kiro/specs/2026-10-27-avx-findings-retention/spec.md § Design A
      decisions.md note N1 (recall group key: campaign_id + dealer_id)

Properties:
  * Joining every page of a corpus equals view=full's items after the same
    recall dedup, page-status/vin filters, grouping, and sort — in order.
  * Ties on computedAt neither lose nor repeat items (findingId tiebreaker).
  * Status buckets (all/pending/executed/rejected) mirror ActionQueuePanel.tsx.
  * VIN filter: case-insensitive substring.
  * Fleet-health groups: pending fleet-health items sharing (faultCode, locationId,
    actionKind), ≥2 members; grouped items excluded from items.
  * Recall booking groups (N1 delta): pending book_recall_service items sharing
    (campaign_id, dealer_id), ≥2 members; 117-item / 5-dealer corpus → 5 groups
    with correct vehicleCount, vins, and distinct disclosureTxt verbatim.
  * Scope in every page and in groups.
  * Size guard withholds queue_incomplete.
  * bad limit/cursor → 400 invalid_limit / invalid_cursor.
  * groups sent on first page only (null on subsequent pages).

Mutations recorded in mutations-C1.md after the green phase:
  M1 cursor resumes after last-READ instead of last-RETURNED item
  M2 tie-break dropped (sort by computedAt only)
  M3 recall group key without dealer_id
  M4 scope check skipped on page ≥2
  M5 summary computed over the page, not the full set

Run from modules/cms_ui/source/handlers/main_api/::

    nice -n 19 python3 -m pytest test_fi_action_queue_page.py -q -p no:cacheprovider
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from decimal import Decimal
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_fi_action_queue import (  # noqa: E402
    ADMIN, NOW, OPERATOR_A, OPERATOR_B, T_ACTIONS, T_FINDINGS,
    caller, finding, health, decision, run_record, tables, get_queue, q, DROP,
)


# ── Helpers ──────────────────────────────────────────────────────────────────

def _fi(fid, fleet='FLEET-A', computed_at='2026-10-03T14:00:00Z', **over):
    """A pending cost FI finding."""
    defaults = dict(
        finding_kind='fleet.cost.anomaly', agent_id='agent-fi-cost',
        recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                            'parameters': {}, 'estimated_value_usd': Decimal('40')},
    )
    defaults.update(over)
    return finding(fid, fleet, computed_at=computed_at, **defaults)


def _recall(fid, fleet, campaign_id, dealer_id, vin, attempt=1, disclosure=None, **over):
    """A pending book_recall_service finding."""
    ev = {'kind': 'recall.item', 'source': 'avx',
          'value': {'campaign_id': campaign_id, 'item': 'main',
                    'slot': None, 'attempt': attempt},
          'computed_at': '2026-10-27T05:00:00Z', 'provenance': 'live', 'vin': vin}
    rec = {'action_kind': 'book_recall_service', 'target_system': 'dms',
           'parameters': {'dealer_id': dealer_id},
           'estimated_value_usd': Decimal('0')}
    extras = {'finding_kind': 'fleet.recall.vehicle',
               'agent_id': 'agent-fi-recall-warranty',
               'recommended_action': rec,
               'scope': {'fleet_id': fleet, 'vin': vin},
               'evidence': [ev]}
    if disclosure is not None:
        extras['disclosure_txt'] = disclosure
    extras.update(over)
    return finding(fid, fleet, computed_at='2026-10-27T05:00:00Z', **extras)


def _fh(fid, fleet, fault_code, location_id, action_kind='book_fleet_service',
        dealer_id=None, **over):
    """A pending fleet-health booking finding."""
    params = {'fault_code': fault_code, 'locationId': location_id}
    if dealer_id is not None:
        params['dealer_id'] = dealer_id
    rec = {'action_kind': action_kind, 'target_system': 'dms',
           'parameters': params, 'estimated_value_usd': Decimal('0')}
    return finding(fid, fleet, computed_at='2026-10-27T06:00:00Z',
                   finding_kind='fleet.health.service', agent_id='agent-fi-fleet-health',
                   recommended_action=rec, **over)


def get_page(c, ddb, **query):
    """Call GET /actions?view=page …, assert 200, return body."""
    status, body = get_queue(c, ddb, view='page', **query)
    assert status == 200, (status, body)
    return body


def all_pages(c, ddb, limit=10, **query):
    """Collect all items across all pages of view=page."""
    items = []
    cursor = None
    pages = 0
    while True:
        q_params = {'limit': limit, **query}
        if cursor:
            q_params['cursor'] = cursor
        body = get_page(c, ddb, **q_params)
        items.extend(body['items'])
        cursor = body.get('nextCursor')
        pages += 1
        if not cursor or pages > 500:
            break
    return items, pages


def _awaiting(item):
    return item.get('queueStatus') == 'pending' and not item.get('informational', True)


def _page_sort_key(item):
    """Python sort key mirroring the server's page sort.
    Empty or missing computedAt sorts LAST, matching view=full's reverse=True on ''.
    The +[1] terminator ensures a timestamp prefix does not compare equal to the longer
    timestamp — same semantics as the server's b"\\xff" terminator."""
    aw = _awaiting(item)
    ct = item.get('computedAt') or ''
    fid = item.get('findingId') or ''
    # Empty ct sorts last: (1,[]) > (0,[-50,...]) because 1 > 0.
    if ct:
        ct_key = (0, [-ord(c) for c in ct] + [1])   # +[1] terminator: 1 > max(-ord) ≥ -126
    else:
        ct_key = (1, [])
    return (0 if aw else 1, ct_key, fid)


def _client_recall_dedup(items):
    """Mirror the panel's recall dedup (newest attempt per vin/campaign/item/slot)."""
    seen = {}
    deduped = []
    for item in items:
        evidence = item.get('evidence') or []
        rev = next((e for e in evidence
                    if isinstance(e, dict) and e.get('kind') == 'recall.item'
                    and isinstance(e.get('value'), dict)), None)
        if rev:
            v = rev['value']
            cid = v.get('campaign_id')
            itm = v.get('item')
            if isinstance(cid, str) and isinstance(itm, str):
                vin = item.get('vin') or ''
                slot = str(v.get('slot')) if v.get('slot') is not None else ''
                key = f"{vin}\0{cid}\0{itm}\0{slot}"
                attempt = int(v['attempt']) if isinstance(v.get('attempt'), (int, float)) else 0
                prev = seen.get(key)
                if prev and prev[0] >= attempt:
                    continue
                if prev:
                    deduped = [d for d in deduped if d.get('findingId') != prev[1]]
                seen[key] = (attempt, item['findingId'])
        deduped.append(item)
    return deduped


# ── 1. Parameter validation ───────────────────────────────────────────────────

class TestPageParams(unittest.TestCase):

    def test_unknown_view_still_400(self):
        status, body = get_queue(OPERATOR_A, tables([_fi('F1')]), view='pages')
        self.assertEqual(status, 400)

    def test_view_page_returns_200(self):
        # Will fail (400) until view=page is added to VIEWS
        status, body = get_queue(OPERATOR_A, tables([_fi('F1')]), view='page')
        self.assertEqual(status, 200)

    def test_limit_default_is_100(self):
        rows = [_fi(f'F{i:03d}', computed_at=f'2026-10-03T{14 - i // 60:02d}:{i % 60:02d}:00Z')
                for i in range(150)]
        body = get_page(OPERATOR_A, tables(rows))
        self.assertLessEqual(len(body['items']), 100)
        self.assertGreater(len(body['items']), 0)

    def test_limit_1_returns_1_item(self):
        rows = [_fi('F1'), _fi('F2')]
        body = get_page(OPERATOR_A, tables(rows), limit=1)
        self.assertEqual(len(body['items']), 1)
        self.assertIsNotNone(body.get('nextCursor'))

    def test_limit_200_accepted(self):
        status, body = get_queue(OPERATOR_A, tables([_fi('F1')]), view='page', limit=200)
        self.assertEqual(status, 200)

    def test_limit_0_is_400(self):
        status, body = get_queue(OPERATOR_A, tables([_fi('F1')]), view='page', limit=0)
        self.assertIn(status, (400,))

    def test_limit_201_is_400(self):
        status, body = get_queue(OPERATOR_A, tables([_fi('F1')]), view='page', limit=201)
        self.assertEqual(status, 400)

    def test_limit_non_integer_is_400(self):
        status, body = get_queue(OPERATOR_A, tables([_fi('F1')]), view='page', limit='bad')
        self.assertEqual(status, 400)

    def test_unknown_status_bucket_is_400(self):
        status, body = get_queue(OPERATOR_A, tables([_fi('F1')]), view='page', status='blocked')
        self.assertEqual(status, 400)

    def test_known_status_buckets_accepted(self):
        for b in ('all', 'pending', 'executed', 'rejected'):
            status, body = get_queue(OPERATOR_A, tables([_fi('F1')]), view='page', status=b)
            self.assertEqual(status, 200, f'status={b}')

    def test_bad_cursor_is_400(self):
        status, body = get_queue(OPERATOR_A, tables([_fi('F1')]), view='page', cursor='!!garbage!!')
        self.assertEqual(status, 400)

    def test_cursor_from_different_query_is_400(self):
        # Page with no fleetId filter, get a cursor, then use with fleetId filter
        rows = [_fi(f'F{i:03d}', computed_at=f'2026-10-03T14:{i:02d}:00Z') for i in range(5)]
        body1 = get_page(OPERATOR_A, tables(rows), limit=2)
        cursor = body1.get('nextCursor')
        self.assertIsNotNone(cursor)
        # Use cursor with a different query (vin filter)
        status, body = get_queue(OPERATOR_A, tables(rows), view='page',
                                  limit=2, cursor=cursor, vin='SOMEVIN')
        self.assertEqual(status, 400)

    def test_view_page_response_has_required_fields(self):
        body = get_page(OPERATOR_A, tables([_fi('F1')]))
        for field in ('view', 'items', 'nextCursor', 'itemsTotal', 'groups', 'summary',
                      'queueState', 'checkedAt', 'asOf', 'agents', 'neverRan'):
            self.assertIn(field, body, field)
        self.assertEqual(body['view'], 'page')


# ── 2. Page join properties ───────────────────────────────────────────────────

class TestPageJoin(unittest.TestCase):
    """Joining all pages = view=full items after recall dedup, groups removed, page sort."""

    def _corpus_no_groups(self, n=30):
        """n cost FI items at distinct timestamps, no groups."""
        return [_fi(f'F{i:03d}', computed_at=f'2026-10-03T{14 + i // 60:02d}:{i % 60:02d}:00Z')
                for i in range(n)]

    def test_single_page_equals_corpus(self):
        rows = self._corpus_no_groups(5)
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        self.assertIsNone(body['nextCursor'])
        # All 5 items on the single page
        self.assertEqual(len(body['items']), 5)
        self.assertEqual(body['itemsTotal'], 5)

    def test_all_pages_contain_all_items_no_loss_no_repeat(self):
        rows = self._corpus_no_groups(25)
        items, pages = all_pages(OPERATOR_A, tables(rows), limit=5)
        fids = [i['findingId'] for i in items]
        self.assertEqual(len(fids), 25, 'items lost or repeated')
        self.assertEqual(len(set(fids)), 25, 'duplicate findingIds')
        self.assertGreater(pages, 1)

    def test_items_in_page_sort_order(self):
        """Awaiting items first, then computedAt newest first, findingId ascending for ties."""
        rows = [
            _fi('PEND-NEW', computed_at='2026-10-03T14:05:00Z'),  # pending, newest
            _fi('PEND-OLD', computed_at='2026-10-03T14:01:00Z'),  # pending, older
            health('INFO-NEW', 'FLEET-A', computed_at='2026-10-03T14:06:00Z'),  # informational
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=10)
        fids = [i['findingId'] for i in body['items']]
        # Awaiting (pending FI) first, then informational
        self.assertEqual(fids, ['PEND-NEW', 'PEND-OLD', 'INFO-NEW'], fids)

    def test_ties_on_computed_at_use_finding_id_tiebreaker(self):
        """Items with identical computedAt are sorted by findingId ASC — no loss, no repeat."""
        ts = '2026-10-03T14:00:00Z'
        rows = [_fi(f'TIE-{c}', computed_at=ts) for c in ('C', 'A', 'B')]
        items, pages = all_pages(OPERATOR_A, tables(rows), limit=1)
        fids = [i['findingId'] for i in items]
        self.assertEqual(len(fids), 3, 'item lost across tied pages')
        self.assertEqual(len(set(fids)), 3, 'item repeated across tied pages')
        self.assertEqual(sorted(fids), fids, 'not sorted by findingId for ties')

    def test_cursor_resumes_strictly_after_last_returned(self):
        """Page 2 starts after the last item returned on page 1, NOT the last item read."""
        rows = [_fi(f'F{i:02d}', computed_at=f'2026-10-03T14:{59 - i:02d}:00Z')
                for i in range(10)]
        body1 = get_page(OPERATOR_A, tables(rows), limit=3)
        p1_fids = [i['findingId'] for i in body1['items']]
        self.assertEqual(len(p1_fids), 3)
        # Page 2 starts after item at index 2 (last returned on page 1)
        body2 = get_page(OPERATOR_A, tables(rows), limit=3, cursor=body1['nextCursor'])
        p2_fids = [i['findingId'] for i in body2['items']]
        self.assertFalse(set(p1_fids) & set(p2_fids),
                         f'overlap: {set(p1_fids) & set(p2_fids)}')

    def test_no_next_cursor_on_last_page(self):
        rows = self._corpus_no_groups(3)
        body = get_page(OPERATOR_A, tables(rows), limit=10)
        self.assertIsNone(body['nextCursor'])

    def test_items_total_consistent_across_pages(self):
        rows = self._corpus_no_groups(17)
        items, _ = all_pages(OPERATOR_A, tables(rows), limit=5)
        body_first = get_page(OPERATOR_A, tables(rows), limit=5)
        self.assertEqual(body_first['itemsTotal'], 17)
        self.assertEqual(len(items), 17)


# ── 3. Status filter (panel buckets) ─────────────────────────────────────────

class TestPageStatusFilter(unittest.TestCase):

    def _corpus(self):
        rows = [
            _fi('PEND', computed_at='2026-10-03T14:05:00Z'),
            _fi('EXEC', computed_at='2026-10-03T14:04:00Z'),
            _fi('REJ', computed_at='2026-10-03T14:03:00Z'),
            health('INFO', 'FLEET-A', computed_at='2026-10-03T14:02:00Z'),
        ]
        acts = [
            decision('EXEC', 'FLEET-A', status='completed', decision_='approved'),
            decision('REJ', 'FLEET-A', status='declined', decision_='declined'),
        ]
        return rows, acts

    def test_status_all_returns_all(self):
        rows, acts = self._corpus()
        body = get_page(OPERATOR_A, tables(rows, acts), status='all', limit=100)
        fids = {i['findingId'] for i in body['items']}
        self.assertIn('PEND', fids)
        self.assertIn('EXEC', fids)
        self.assertIn('REJ', fids)
        self.assertIn('INFO', fids)

    def test_status_pending_shows_only_awaiting(self):
        rows, acts = self._corpus()
        body = get_page(OPERATOR_A, tables(rows, acts), status='pending', limit=100)
        fids = {i['findingId'] for i in body['items']}
        self.assertIn('PEND', fids)
        self.assertNotIn('EXEC', fids)
        self.assertNotIn('REJ', fids)
        self.assertNotIn('INFO', fids)  # informational is not awaiting

    def test_status_executed_shows_decided_items(self):
        rows, acts = self._corpus()
        body = get_page(OPERATOR_A, tables(rows, acts), status='executed', limit=100)
        fids = {i['findingId'] for i in body['items']}
        self.assertIn('EXEC', fids)
        self.assertNotIn('PEND', fids)
        self.assertNotIn('REJ', fids)

    def test_status_rejected_shows_declined(self):
        rows, acts = self._corpus()
        body = get_page(OPERATOR_A, tables(rows, acts), status='rejected', limit=100)
        fids = {i['findingId'] for i in body['items']}
        self.assertIn('REJ', fids)
        self.assertNotIn('PEND', fids)
        self.assertNotIn('EXEC', fids)

    def test_status_filter_does_not_affect_summary(self):
        """summary is over the full matching set, not the filtered page items (M5 mutation)."""
        rows, acts = self._corpus()
        body_all = get_page(OPERATOR_A, tables(rows, acts), status='all', limit=100)
        body_pend = get_page(OPERATOR_A, tables(rows, acts), status='pending', limit=100)
        # summary should be identical regardless of page status filter
        self.assertEqual(body_all['summary']['total'], body_pend['summary']['total'],
                         'summary total differs between status=all and status=pending')


# ── 4. VIN filter ─────────────────────────────────────────────────────────────

class TestPageVinFilter(unittest.TestCase):

    def test_vin_filter_case_insensitive_substring(self):
        rows = [
            _fi('MATCH', computed_at='2026-10-03T14:05:00Z',
                scope={'vin': 'MRDN0000000ABC01', 'fleet_id': 'FLEET-A'},
                recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                    'parameters': {}, 'estimated_value_usd': Decimal('0')}),
            _fi('NOMATCH', computed_at='2026-10-03T14:04:00Z',
                scope={'vin': 'ZZZZ9999999999', 'fleet_id': 'FLEET-A'},
                recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                    'parameters': {}, 'estimated_value_usd': Decimal('0')}),
        ]
        for query_vin in ('abc', 'ABC', 'mrdn', 'MRDN0000000ABC01'):
            body = get_page(OPERATOR_A, tables(rows), vin=query_vin, limit=10)
            fids = {i['findingId'] for i in body['items']}
            self.assertIn('MATCH', fids, f'vin={query_vin}')
            self.assertNotIn('NOMATCH', fids, f'vin={query_vin}')

    def test_vin_filter_empty_returns_all(self):
        rows = [_fi('F1'), _fi('F2')]
        body = get_page(OPERATOR_A, tables(rows), vin='', limit=10)
        self.assertEqual(len(body['items']), 2)

    def test_vin_filter_does_not_affect_summary(self):
        rows = [
            _fi('F1', scope={'vin': 'ABC123', 'fleet_id': 'FLEET-A'},
                recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                    'parameters': {}, 'estimated_value_usd': Decimal('0')}),
            _fi('F2', scope={'vin': 'XYZ999', 'fleet_id': 'FLEET-A'},
                recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                    'parameters': {}, 'estimated_value_usd': Decimal('0')}),
        ]
        body_all = get_page(OPERATOR_A, tables(rows), vin='', limit=10)
        body_filt = get_page(OPERATOR_A, tables(rows), vin='ABC', limit=10)
        self.assertEqual(body_all['summary']['total'], body_filt['summary']['total'])


# ── 5. Groups ─────────────────────────────────────────────────────────────────

class TestPageGroups(unittest.TestCase):

    def test_fleet_health_groups_of_two_appear_in_groups(self):
        rows = [
            _fh('FH1', 'FLEET-A', 'P0128', 'loc-01'),
            _fh('FH2', 'FLEET-A', 'P0128', 'loc-01'),
            _fh('FH3', 'FLEET-A', 'P0128', 'loc-01'),  # 3 members → 1 group
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh_groups = [g for g in (body.get('groups') or [])
                     if g.get('groupType') == 'fleet_health']
        self.assertEqual(len(fh_groups), 1)
        g = fh_groups[0]
        self.assertEqual(g['count'], 3)
        self.assertEqual(set(g['memberIds']), {'FH1', 'FH2', 'FH3'})

    def test_fleet_health_group_of_one_does_not_appear(self):
        rows = [_fh('FH1', 'FLEET-A', 'P0001', 'loc-01')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh_groups = [g for g in (body.get('groups') or [])
                     if g.get('groupType') == 'fleet_health']
        self.assertEqual(fh_groups, [])
        # The single item should appear in items instead
        fids = {i['findingId'] for i in body['items']}
        self.assertIn('FH1', fids)

    def test_fleet_health_grouped_items_excluded_from_items(self):
        rows = [
            _fh('FH1', 'FLEET-A', 'P0128', 'loc-01'),
            _fh('FH2', 'FLEET-A', 'P0128', 'loc-01'),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fids = {i['findingId'] for i in body['items']}
        self.assertNotIn('FH1', fids)
        self.assertNotIn('FH2', fids)

    def test_recall_groups_by_campaign_and_dealer(self):
        """N1 delta: key is (campaign_id, dealer_id), not (campaign_id, item, slot)."""
        rows = [
            _recall('R1', 'FLEET-A', 'MRD-001', 'dealer-A', 'VIN001'),
            _recall('R2', 'FLEET-A', 'MRD-001', 'dealer-A', 'VIN002'),
            _recall('R3', 'FLEET-A', 'MRD-001', 'dealer-B', 'VIN003'),
            _recall('R4', 'FLEET-A', 'MRD-001', 'dealer-B', 'VIN004'),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        rec_groups = [g for g in (body.get('groups') or [])
                      if g.get('groupType') == 'recall_booking']
        self.assertEqual(len(rec_groups), 2)
        by_dealer = {g['dealerId']: g for g in rec_groups}
        self.assertIn('dealer-A', by_dealer)
        self.assertIn('dealer-B', by_dealer)
        self.assertEqual(by_dealer['dealer-A']['vehicleCount'], 2)
        self.assertEqual(set(by_dealer['dealer-A']['vins']), {'VIN001', 'VIN002'})
        self.assertEqual(by_dealer['dealer-B']['vehicleCount'], 2)

    def test_recall_groups_null_dealer_is_own_group(self):
        rows = [
            _recall('R1', 'FLEET-A', 'MRD-001', None, 'VIN001'),
            _recall('R2', 'FLEET-A', 'MRD-001', None, 'VIN002'),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        rec_groups = [g for g in (body.get('groups') or [])
                      if g.get('groupType') == 'recall_booking']
        self.assertEqual(len(rec_groups), 1)
        self.assertIsNone(rec_groups[0]['dealerId'])
        self.assertEqual(rec_groups[0]['vehicleCount'], 2)

    def test_recall_117_item_5_dealer_corpus(self):
        """117 items, 5 dealers → 5 groups with correct counts and distinct disclosures."""
        campaign = 'MRD-2026-003'
        dealers = [f'dealer-{c}' for c in 'ABCDE']
        counts = [25, 24, 24, 24, 20]  # sum = 117
        assert sum(counts) == 117
        disclosures_a = 'Do not drive if warning light is on.'
        disclosures_b = 'Schedule service within 30 days.'
        rows = []
        vin_counter = 0
        for dealer, count in zip(dealers, counts):
            for j in range(count):
                vin_counter += 1
                disc = disclosures_a if j % 2 == 0 else disclosures_b
                rows.append(_recall(
                    f'R-{dealer}-{j:03d}', 'FLEET-A', campaign, dealer,
                    f'VIN{vin_counter:05d}', disclosure=disc,
                ))
        body = get_page(OPERATOR_A, tables(rows), limit=200)
        rec_groups = [g for g in (body.get('groups') or [])
                      if g.get('groupType') == 'recall_booking']
        self.assertEqual(len(rec_groups), 5, [g['dealerId'] for g in rec_groups])
        by_dealer = {g['dealerId']: g for g in rec_groups}
        for dealer, count in zip(dealers, counts):
            g = by_dealer.get(dealer)
            self.assertIsNotNone(g, f'group for {dealer} missing')
            self.assertEqual(g['vehicleCount'], count, dealer)
            self.assertEqual(len(g['vins']), count, f'vins count for {dealer}')
            # distinct disclosures verbatim
            disc_set = set(g['disclosureTxt'])
            self.assertIn(disclosures_a, disc_set, f'disclosure A missing for {dealer}')
            self.assertIn(disclosures_b, disc_set, f'disclosure B missing for {dealer}')
        # All 117 recall items excluded from items list
        fids_in_items = {i['findingId'] for i in body['items']}
        recall_fids = {r['finding_id'] for r in rows}
        self.assertEqual(fids_in_items & recall_fids, set())

    def test_recall_grouped_items_excluded_from_items(self):
        rows = [
            _recall('R1', 'FLEET-A', 'MRD-001', 'dealer-A', 'VIN001'),
            _recall('R2', 'FLEET-A', 'MRD-001', 'dealer-A', 'VIN002'),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fids = {i['findingId'] for i in body['items']}
        self.assertNotIn('R1', fids)
        self.assertNotIn('R2', fids)

    def test_groups_sent_on_first_page_only(self):
        rows = [_fi(f'F{i:03d}', computed_at=f'2026-10-03T14:{59-i:02d}:00Z')
                for i in range(10)]
        body1 = get_page(OPERATOR_A, tables(rows), limit=3)
        self.assertIsNotNone(body1.get('groups'), 'groups absent on page 1')
        # groups is a list on page 1
        self.assertIsInstance(body1['groups'], list)
        cursor = body1['nextCursor']
        self.assertIsNotNone(cursor)
        body2 = get_page(OPERATOR_A, tables(rows), limit=3, cursor=cursor)
        self.assertIsNone(body2.get('groups'), 'groups should be null on page 2')

    def test_recall_group_memberId_scope_is_scoped_fleet(self):
        """Groups include only items from the caller's fleet (scope check)."""
        rows = [
            _recall('R-A1', 'FLEET-A', 'MRD-001', 'D1', 'V001'),
            _recall('R-A2', 'FLEET-A', 'MRD-001', 'D1', 'V002'),
            _recall('R-B1', 'FLEET-B', 'MRD-001', 'D1', 'V003'),
            _recall('R-B2', 'FLEET-B', 'MRD-001', 'D1', 'V004'),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        rec_groups = [g for g in (body.get('groups') or [])
                      if g.get('groupType') == 'recall_booking']
        all_member_ids = [mid for g in rec_groups for mid in g['memberIds']]
        self.assertNotIn('R-B1', all_member_ids)
        self.assertNotIn('R-B2', all_member_ids)


# ── 6. Scope in every page ────────────────────────────────────────────────────

class TestPageScope(unittest.TestCase):

    def test_scope_enforced_on_every_page(self):
        """Operator A (FLEET-A) never sees FLEET-B items on any page."""
        rows = [_fi(f'A-{i:02d}', 'FLEET-A',
                    computed_at=f'2026-10-03T{14 + i // 60:02d}:{i % 60:02d}:00Z')
                for i in range(15)]
        rows += [_fi(f'B-{i:02d}', 'FLEET-B',
                     computed_at=f'2026-10-03T{14 + i // 60:02d}:{i % 60:02d}:00Z')
                 for i in range(15)]
        items, pages = all_pages(OPERATOR_A, tables(rows), limit=5)
        b_items = [i for i in items if i['findingId'].startswith('B-')]
        self.assertEqual(b_items, [], f'FLEET-B items leaked to FLEET-A caller: {b_items}')
        self.assertEqual(len(items), 15)
        self.assertGreater(pages, 1)

    def test_scope_check_not_skipped_on_later_pages(self):
        """Scope check must hold on page 2+ (M4 mutation target)."""
        # Install a misbehaving index that returns all rows for any query
        ddb = tables()
        fleet_a = [_fi(f'A-{i:02d}', 'FLEET-A', computed_at=f'2026-10-03T14:{59-i:02d}:00Z')
                   for i in range(6)]
        fleet_b = [_fi(f'B-{i:02d}', 'FLEET-B', computed_at=f'2026-10-03T14:{49-i:02d}:00Z')
                   for i in range(6)]
        all_rows = fleet_a + fleet_b
        ddb.Table(T_FINDINGS).query = lambda **kw: {'Items': all_rows}
        ddb.Table(T_ACTIONS).query = lambda **kw: {'Items': []}

        items, pages = all_pages(OPERATOR_A, ddb, limit=3)
        b_items = [i for i in items if i['findingId'].startswith('B-')]
        self.assertEqual(b_items, [], f'scope check failed on later pages: {b_items}')


# ── 7. Size guard ─────────────────────────────────────────────────────────────

class TestPageSizeGuard(unittest.TestCase):

    def test_size_guard_withholds_queue_incomplete(self):
        ev = [{'kind': 'cost.delta', 'source': 'adp', 'value': {'note': 'x' * 400},
               'computed_at': '2026-10-03T13:00:00Z', 'provenance': 'live', 'vin': None}] * 8
        rows = [_fi(f'BIG-{i:03d}', evidence=ev,
                    computed_at=f'2026-10-03T13:{i:02d}:00Z')
                for i in range(50)]
        from unittest.mock import patch
        with patch.object(q, 'MAX_RESPONSE_BYTES', 100):
            status, body = get_queue(OPERATOR_A, tables(rows), view='page', limit=10)
        self.assertEqual(status, 200)
        self.assertEqual((body['queueState'], body.get('reason')),
                         ('unavailable', 'queue_incomplete'))


# ── 8. Mutation verification ──────────────────────────────────────────────────
# These run AFTER the implementation is green to verify each mutation is caught.

class TestPageMutations(unittest.TestCase):
    """Verify each mutation in mutations-C1.md is caught by the tests above."""

    def test_M1_cursor_after_last_read_not_last_returned(self):
        """Cursor skipping last-read (not last-returned) causes items to be skipped or repeated.
        
        Corpus of 10 items, limit=3: p1 returns [0,1,2], nextCursor = after item[2].
        If cursor incorrectly points after item[3] (last item READ during limit+1 lookahead),
        p2 would start at item[4], skipping item[3]. We detect: joining all pages = 10 items.
        """
        rows = [_fi(f'F{i:02d}', computed_at=f'2026-10-03T14:{59-i:02d}:00Z')
                for i in range(10)]
        items, _ = all_pages(OPERATOR_A, tables(rows), limit=3)
        self.assertEqual(len(items), 10, f'M1: items lost; got {len(items)}')

    def test_M2_tie_break_dropped(self):
        """Without findingId tiebreaker, tied items may be lost or repeated across pages."""
        ts = '2026-10-03T14:00:00Z'
        rows = [_fi(f'TIE-{c}', computed_at=ts) for c in 'ABCDEFGH']
        items, _ = all_pages(OPERATOR_A, tables(rows), limit=2)
        fids = [i['findingId'] for i in items]
        self.assertEqual(len(fids), 8, f'M2: items lost; got {fids}')
        self.assertEqual(len(set(fids)), 8, f'M2: items repeated; got {fids}')

    def test_M3_group_key_without_dealer(self):
        """Without dealer_id in key, all recall items in a campaign form one big group."""
        rows = [
            _recall('R-D1-1', 'FLEET-A', 'MRD-001', 'dealer-X', 'V001'),
            _recall('R-D1-2', 'FLEET-A', 'MRD-001', 'dealer-X', 'V002'),
            _recall('R-D2-1', 'FLEET-A', 'MRD-001', 'dealer-Y', 'V003'),
            _recall('R-D2-2', 'FLEET-A', 'MRD-001', 'dealer-Y', 'V004'),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        rec_groups = [g for g in (body.get('groups') or [])
                      if g.get('groupType') == 'recall_booking']
        # Correct: 2 groups (one per dealer); M3 would give 1 group
        self.assertEqual(len(rec_groups), 2, f'M3: wrong group count; got {len(rec_groups)}')

    def test_M4_scope_not_skipped_page2(self):
        """Scope check on page 2 is exercised by TestPageScope.test_scope_check_not_skipped_on_later_pages."""
        # Covered by TestPageScope above; this is a marker test for mutations-C1.md
        pass

    def test_M5_summary_over_full_set_not_page(self):
        """summary.total must equal the count over ALL items, not just the page."""
        rows = [_fi(f'F{i:03d}', computed_at=f'2026-10-03T{14 + i // 60:02d}:{i % 60:02d}:00Z')
                for i in range(25)]
        body = get_page(OPERATOR_A, tables(rows), limit=5)
        # First page has 5 items; summary must reflect all 25
        self.assertEqual(body['summary']['total'], 25,
                         f'M5: summary.total={body["summary"]["total"]}, expected 25')


# ── Helper fixture for status-filter tests (unused in imports but kept for clarity) ──────────


# ══════════════════════════════════════════════════════════════════════════════
# Fix Group 1 (review-cms-cycle1.md): red tests then implementation fixes.
# Each class maps to one or more Critical/Warning items in the review.
# ══════════════════════════════════════════════════════════════════════════════

def _make_bad_cursor(rows_for_qhash, **field_overrides):
    """Get a cursor from a real page request, replace specified fields, re-encode.

    Use to build syntactically valid but semantically wrong cursors for W3/W4 tests.
    """
    import base64, json as _json
    body = get_page(OPERATOR_A, tables(rows_for_qhash), limit=2)
    cursor_str = body.get('nextCursor')
    assert cursor_str, 'corpus too small — no nextCursor generated'
    raw = base64.urlsafe_b64decode(cursor_str.encode() + b'==')
    data = _json.loads(raw)
    data.update(field_overrides)
    return base64.urlsafe_b64encode(
        _json.dumps(data, separators=(',', ':')).encode()
    ).decode()


def _custom_recall_ev(campaign_id, item_name, vin, attempt=1):
    """Build a recall.item evidence entry with a custom item name (for vehicleCount tests)."""
    return {
        'kind': 'recall.item', 'source': 'avx',
        'value': {'campaign_id': campaign_id, 'item': item_name,
                  'slot': None, 'attempt': attempt},
        'computed_at': '2026-10-27T05:00:00Z', 'provenance': 'live', 'vin': vin,
    }


# ── Critical C1: fleet-health groups carry no item data ──────────────────────

class TestGroupMemberData(unittest.TestCase):
    """C1: Every group carries members {findingId, vin, headline} and distinct disclosureTxt."""

    def test_fleet_health_group_has_members_field(self):
        rows = [_fh('FH1', 'FLEET-A', 'P0128', 'loc-01'),
                _fh('FH2', 'FLEET-A', 'P0128', 'loc-01')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'fleet_health']
        self.assertEqual(len(fh_groups), 1, 'expected one fleet-health group')
        self.assertIn('members', fh_groups[0], 'fleet-health group missing members field (C1)')

    def test_fleet_health_group_members_have_required_keys(self):
        rows = [_fh('FH1', 'FLEET-A', 'P0128', 'loc-01',
                    scope={'fleet_id': 'FLEET-A', 'vin': 'VIN-FH1'}),
                _fh('FH2', 'FLEET-A', 'P0128', 'loc-01',
                    scope={'fleet_id': 'FLEET-A', 'vin': 'VIN-FH2'})]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        g = next(g for g in (body.get('groups') or []) if g.get('groupType') == 'fleet_health')
        members = g['members']
        fid_to_member = {m['findingId']: m for m in members}
        self.assertEqual(set(fid_to_member), {'FH1', 'FH2'})
        # Assert actual values, not just key presence (W4: mutations must be caught)
        self.assertEqual(fid_to_member['FH1']['vin'], 'VIN-FH1',
                         'fleet-health member vin must carry the actual VIN (W4)')
        self.assertEqual(fid_to_member['FH2']['vin'], 'VIN-FH2')
        self.assertEqual(fid_to_member['FH1']['headline'], 'FH1 headline',
                         'fleet-health member headline must carry the actual headline (W4)')
        self.assertEqual(fid_to_member['FH2']['headline'], 'FH2 headline')

    def test_fleet_health_group_has_disclosureTxt(self):
        disc = 'STOP DRIVING: battery thermal event.'
        rows = [_fh('FH1', 'FLEET-A', 'P0128', 'loc-01', disclosure_txt=disc),
                _fh('FH2', 'FLEET-A', 'P0128', 'loc-01')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        g = next(g for g in (body.get('groups') or []) if g.get('groupType') == 'fleet_health')
        self.assertIn('disclosureTxt', g)
        self.assertIn(disc, g['disclosureTxt'],
                      'disclosure text must appear verbatim in group disclosureTxt (C1)')

    def test_fleet_health_disclosure_verbatim_two_distinct(self):
        d1 = 'Do not charge indoors.'
        d2 = 'STOP DRIVING: battery thermal event.'
        rows = [_fh('FH1', 'FLEET-A', 'P0128', 'loc-01', disclosure_txt=d1),
                _fh('FH2', 'FLEET-A', 'P0128', 'loc-01', disclosure_txt=d2)]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        g = next(g for g in (body.get('groups') or []) if g.get('groupType') == 'fleet_health')
        self.assertIn(d1, g['disclosureTxt'])
        self.assertIn(d2, g['disclosureTxt'])
        self.assertEqual(len(g['disclosureTxt']), 2)

    def test_fleet_health_disclosure_verbatim_whitespace_preserved(self):
        """Disclosures with internal spaces, newlines, and trailing whitespace are byte-identical."""
        d_ws = 'Check  tire  pressure.\nInspect brakes. '   # double space + newline + trailing
        rows = [_fh('FH1', 'FLEET-A', 'P0128', 'loc-01', disclosure_txt=d_ws),
                _fh('FH2', 'FLEET-A', 'P0128', 'loc-01')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        g = next(g for g in (body.get('groups') or []) if g.get('groupType') == 'fleet_health')
        self.assertIn(d_ws, g['disclosureTxt'],
                      'disclosure with double space, newline and trailing space must be verbatim (W4)')

    def test_recall_group_has_members(self):
        """Recall groups also carry members with findingId, vin, headline, item."""
        rows = [_recall('R1', 'FLEET-A', 'MRD-001', 'D1', 'VIN001'),
                _recall('R2', 'FLEET-A', 'MRD-001', 'D1', 'VIN002')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        rec_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'recall_booking']
        self.assertEqual(len(rec_groups), 1)
        g = rec_groups[0]
        self.assertIn('members', g, 'recall group missing members (C1 suggestion)')
        for m in g['members']:
            self.assertIn('findingId', m)
            self.assertIn('vin', m)
            self.assertIn('headline', m)

    def test_recall_group_members_have_item_field(self):
        """Recall group members carry the recall evidence item value (W4: assert value not just presence)."""
        rows = [_recall('R1', 'FLEET-A', 'MRD-001', 'D1', 'VIN001'),
                _recall('R2', 'FLEET-A', 'MRD-001', 'D1', 'VIN002')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        g = next(g for g in (body.get('groups') or []) if g.get('groupType') == 'recall_booking')
        for m in g['members']:
            self.assertIn('item', m, 'recall member missing item field')
            self.assertEqual(m['item'], 'main',
                             'recall member item must equal the recall.item evidence item value (W4)')
        # headline values
        fid_to_m = {m['findingId']: m for m in g['members']}
        self.assertEqual(fid_to_m['R1']['headline'], 'R1 headline',
                         'recall member headline must carry the actual headline (W4)')
        self.assertEqual(fid_to_m['R2']['headline'], 'R2 headline')


# ── Critical C2: missing computedAt breaks sort order ─────────────────────────

class TestMissingComputedAt(unittest.TestCase):
    """C2: An item with no computedAt must sort last (like view=full)."""

    def _no_ct(self, fid, fleet='FLEET-A'):
        """A pending FI item with no computed_at field."""
        return finding(fid, fleet, computed_at=DROP,
                       finding_kind='fleet.cost.anomaly', agent_id='agent-fi-cost',
                       recommended_action={'action_kind': 'acknowledge_only',
                                           'target_system': 'none', 'parameters': {},
                                           'estimated_value_usd': Decimal('40')})

    def test_missing_computed_at_sorts_last(self):
        """An item with no computedAt should come after all items with a real timestamp."""
        rows = [_fi('HAS-A', computed_at='2026-10-03T14:05:00Z'),
                _fi('HAS-B', computed_at='2026-10-03T14:01:00Z'),
                self._no_ct('NO-DATE')]
        body = get_page(OPERATOR_A, tables(rows), limit=10)
        fids = [i['findingId'] for i in body['items']]
        self.assertEqual(fids[-1], 'NO-DATE',
                         f'missing computedAt should sort last; got {fids}')

    def test_missing_computed_at_no_loss_across_pages(self):
        """All items including the no-date one survive paging."""
        rows = [_fi('A', computed_at='2026-10-03T14:05:00Z'),
                _fi('B', computed_at='2026-10-03T14:03:00Z'),
                _fi('C', computed_at='2026-10-03T14:01:00Z'),
                self._no_ct('NO-DATE')]
        items, _ = all_pages(OPERATOR_A, tables(rows), limit=2)
        fids = [i['findingId'] for i in items]
        self.assertEqual(sorted(fids), ['A', 'B', 'C', 'NO-DATE'])
        self.assertEqual(fids[-1], 'NO-DATE',
                         f'NO-DATE should be last across pages; order was {fids}')

    def test_view_full_and_page_agree_on_missing_computed_at_order(self):
        """view=page joined order equals view=full order when a row has no computedAt."""
        rows = [_fi('A', computed_at='2026-10-03T14:05:00Z'),
                self._no_ct('NO-DATE'),
                _fi('B', computed_at='2026-10-03T14:01:00Z')]
        _, full_body = get_queue(OPERATOR_A, tables(rows), view='full')
        full_fids = [i['findingId'] for i in full_body['items']]
        page_items, _ = all_pages(OPERATOR_A, tables(rows), limit=2)
        page_fids = [i['findingId'] for i in page_items]
        self.assertEqual(page_fids, full_fids,
                         f'page order differs from full: page={page_fids} full={full_fids}')


# ── Warning W1: fleet-health grouping rule differs from panel ─────────────────

class TestFleetHealthGroupRule(unittest.TestCase):
    """W1: Groups use panel's rule — feature==fleet-health, any actionKind."""

    def _fh_any_action(self, fid, action_kind, dealer_id='D-7'):
        params = {'dealer_id': dealer_id}
        rec = {'action_kind': action_kind, 'target_system': 'cms',
               'parameters': params, 'estimated_value_usd': Decimal('0')}
        return finding(fid, 'FLEET-A', computed_at='2026-10-27T06:00:00Z',
                       finding_kind='fleet.health.service', agent_id='agent-fi-fleet-health',
                       recommended_action=rec)

    def _cost_bfs(self, fid, dealer_id='D-7'):
        """A cost-feature item with book_fleet_service action (non-fleet-health feature)."""
        params = {'dealer_id': dealer_id}
        rec = {'action_kind': 'book_fleet_service', 'target_system': 'dms',
               'parameters': params, 'estimated_value_usd': Decimal('0')}
        return finding(fid, 'FLEET-A', computed_at='2026-10-27T06:00:00Z',
                       finding_kind='fleet.cost.anomaly', agent_id='agent-fi-cost',
                       recommended_action=rec)

    def test_non_book_fleet_service_fleet_health_items_group(self):
        """fleet-health items with actionKind != book_fleet_service still form groups (panel rule)."""
        rows = [self._fh_any_action('FH-G1', 'ground_vehicle'),
                self._fh_any_action('FH-G2', 'ground_vehicle')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'fleet_health']
        self.assertEqual(len(fh_groups), 1,
                         'fleet-health items with non-book_fleet_service actionKind must group (W1)')
        self.assertEqual(set(fh_groups[0]['memberIds']), {'FH-G1', 'FH-G2'})

    def test_non_fleet_health_book_fleet_service_does_not_group(self):
        """book_fleet_service items of a non-fleet-health feature must not form fleet_health groups."""
        rows = [self._cost_bfs('CF1'), self._cost_bfs('CF2')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'fleet_health']
        self.assertEqual(fh_groups, [],
                         'cost-feature book_fleet_service must not group as fleet_health (W1)')
        fids = {i['findingId'] for i in body['items']}
        self.assertIn('CF1', fids)
        self.assertIn('CF2', fids)


# ── Warning W2: move pairs not built ─────────────────────────────────────────

class TestMovePairs(unittest.TestCase):
    """W2: Pending rebalancing move-pair items are grouped on the server."""

    def _move_item(self, fid, from_loc, to_loc, fleet='FLEET-A'):
        params = {'from_location_id': from_loc, 'to_location_id': to_loc,
                  'vehicle_vins': ['VIN001']}
        rec = {'action_kind': 'move_vehicles', 'target_system': 'cms',
               'parameters': params, 'estimated_value_usd': Decimal('0')}
        return finding(fid, fleet, computed_at='2026-10-27T06:00:00Z',
                       finding_kind='fleet.rebalance.move', agent_id='agent-fi-rebalancing',
                       recommended_action=rec,
                       location={'from_location_id': from_loc, 'to_location_id': to_loc})

    def _gap_item(self, fid, location_id, fleet='FLEET-A'):
        """AVX real gap row: no recommended_action (D10), location carries location_id."""
        return finding(fid, fleet, computed_at='2026-10-27T06:00:00Z',
                       finding_kind='fleet.rebalance.gap', agent_id='agent-fi-rebalancing',
                       location={'location_id': location_id},
                       recommended_action=DROP)  # gap rows carry no recommended_action (D10)

    def test_move_pair_groups_same_from_to(self):
        rows = [self._move_item('MV1', 'loc-A', 'loc-B'),
                self._move_item('MV2', 'loc-A', 'loc-B')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        mv_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'move_pair']
        self.assertEqual(len(mv_groups), 1, 'two move items with same from/to should pair (W2)')
        self.assertEqual(set(mv_groups[0]['memberIds']), {'MV1', 'MV2'})

    def test_gap_pair_groups_same_location(self):
        rows = [self._gap_item('GP1', 'loc-X'), self._gap_item('GP2', 'loc-X')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        mv_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'move_pair']
        self.assertEqual(len(mv_groups), 1, 'two gap items with same locationId should pair (W2)')
        self.assertEqual(set(mv_groups[0]['memberIds']), {'GP1', 'GP2'})

    def test_move_pair_has_members(self):
        rows = [self._move_item('MV1', 'A', 'B'), self._move_item('MV2', 'A', 'B')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        g = next((g for g in (body.get('groups') or []) if g.get('groupType') == 'move_pair'), None)
        self.assertIsNotNone(g, 'move_pair group not found (W2)')
        fid_to_m = {m['findingId']: m for m in g['members']}
        self.assertEqual(set(fid_to_m), {'MV1', 'MV2'})
        # Assert actual values, not just key presence (W4)
        self.assertEqual(fid_to_m['MV1']['headline'], 'MV1 headline',
                         'move-pair member headline must carry the actual value (W4)')
        self.assertEqual(fid_to_m['MV2']['headline'], 'MV2 headline')

    def test_move_pair_grouped_items_excluded_from_items(self):
        rows = [self._move_item('MV1', 'A', 'B'), self._move_item('MV2', 'A', 'B')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fids = {i['findingId'] for i in body['items']}
        self.assertNotIn('MV1', fids, 'paired move item must be excluded from items (W2)')
        self.assertNotIn('MV2', fids)

    def test_single_move_item_not_paired(self):
        rows = [self._move_item('MV1', 'A', 'B')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        mv_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'move_pair']
        self.assertEqual(mv_groups, [], 'single move item must not be paired')
        self.assertIn('MV1', {i['findingId'] for i in body['items']})

    def test_different_from_to_not_paired(self):
        rows = [self._move_item('MV1', 'A', 'B'), self._move_item('MV2', 'A', 'C')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        mv_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'move_pair']
        self.assertEqual(mv_groups, [], 'different from/to must not pair')


# ── Warning W3: cursor with wrong field types raises TypeError, not 400 ────────

class TestCursorFieldTypeValidation(unittest.TestCase):
    """W3: Cursor with non-string ct/fid or non-0/1 aw returns 400, not TypeError."""

    def _rows(self):
        return [_fi(f'F{i:02d}', computed_at=f'2026-10-03T14:{59-i:02d}:00Z')
                for i in range(5)]

    def test_cursor_with_int_ct_is_400(self):
        rows = self._rows()
        bad = _make_bad_cursor(rows, ct=5)
        status, body = get_queue(OPERATOR_A, tables(rows), view='page', limit=2, cursor=bad)
        self.assertEqual(status, 400, f'int ct should give 400, not raise TypeError; got {status}')

    def test_cursor_with_int_fid_is_400(self):
        rows = self._rows()
        bad = _make_bad_cursor(rows, fid=123)
        status, body = get_queue(OPERATOR_A, tables(rows), view='page', limit=2, cursor=bad)
        self.assertEqual(status, 400, f'int fid should give 400; got {status}')

    def test_cursor_with_bool_aw_is_400(self):
        """bool is a subclass of int in Python; True==1 but should still be rejected."""
        rows = self._rows()
        bad = _make_bad_cursor(rows, aw=True)
        status, body = get_queue(OPERATOR_A, tables(rows), view='page', limit=2, cursor=bad)
        self.assertEqual(status, 400, f'bool aw should give 400; got {status}')

    def test_cursor_with_aw_2_is_400(self):
        rows = self._rows()
        bad = _make_bad_cursor(rows, aw=2)
        status, body = get_queue(OPERATOR_A, tables(rows), view='page', limit=2, cursor=bad)
        self.assertEqual(status, 400, f'aw=2 should give 400; got {status}')


# ── Warning W4: location not in query hash ─────────────────────────────────────

class TestLocationInCursorHash(unittest.TestCase):
    """W4: The cursor query hash must include location."""

    def test_cursor_from_location_rejected_for_different_location(self):
        """Cursor generated with location=loc-1 is 400 for location=loc-2."""
        rows = (
            [_fi(f'L1-{i:02d}', computed_at=f'2026-10-03T14:{59-i:02d}:00Z',
                 location={'location_id': 'loc-1'}) for i in range(5)]
            + [_fi(f'L2-{i:02d}', computed_at=f'2026-10-03T14:{49-i:02d}:00Z',
                   location={'location_id': 'loc-2'}) for i in range(5)]
        )
        body1 = get_page(OPERATOR_A, tables(rows), limit=2, location='loc-1')
        cursor = body1.get('nextCursor')
        self.assertIsNotNone(cursor, 'need a cursor from loc-1 request')
        status, body = get_queue(OPERATOR_A, tables(rows), view='page', limit=2,
                                  cursor=cursor, location='loc-2')
        self.assertEqual(status, 400,
                         'cursor from location=loc-1 must be rejected for location=loc-2 (W4)')

    def test_cursor_without_location_rejected_for_location_query(self):
        """Cursor from a no-location request is 400 when a location is later added."""
        rows = [_fi(f'F{i:02d}', computed_at=f'2026-10-03T14:{59-i:02d}:00Z',
                    location={'location_id': 'loc-1'}) for i in range(5)]
        body1 = get_page(OPERATOR_A, tables(rows), limit=2)
        cursor = body1.get('nextCursor')
        self.assertIsNotNone(cursor)
        status, body = get_queue(OPERATOR_A, tables(rows), view='page', limit=2,
                                  cursor=cursor, location='loc-1')
        self.assertEqual(status, 400,
                         'cursor from no-location request must be rejected for location query (W4)')


# ── Critical C3: join-to-view=full reference comparison ──────────────────────

def _status_matches_ref(item: dict, page_status: str) -> bool:
    """Reference implementation of panel bucket filter (mirrors _page_status_matches)."""
    if page_status == 'all':
        return True
    if page_status == 'pending':
        return item.get('queueStatus') == 'pending' and not item.get('informational', True)
    if page_status == 'executed':
        return item.get('queueStatus') in ('approved', 'overridden', 'auto_approved', 'executed')
    if page_status == 'rejected':
        if item.get('queueStatus') in ('rejected', 'refused', 'cancelled', 'expired'):
            return True
        dec = item.get('decision')
        return isinstance(dec, dict) and dec.get('decision') == 'declined'
    return True


class TestPageJoinReference(unittest.TestCase):
    """C3: Joined pages equal view=full items after dedup, group exclusion, and sort — in order.

    Uses the fixed _page_sort_key and _client_recall_dedup helpers as the reference.
    Covers every status bucket, a VIN query, and limits 1 and 2.
    """

    def _mixed_corpus(self):
        rows = [
            _fi('PEND-A', computed_at='2026-10-03T14:10:00Z'),
            _fi('PEND-B', computed_at='2026-10-03T14:08:00Z'),
            health('INFO-A', 'FLEET-A', computed_at='2026-10-03T14:06:00Z'),
            _fi('EXEC-A', computed_at='2026-10-03T14:04:00Z'),
            _fi('REJ-A', computed_at='2026-10-03T14:02:00Z'),
        ]
        acts = [
            decision('EXEC-A', 'FLEET-A', status='completed', decision_='approved'),
            decision('REJ-A', 'FLEET-A', status='declined', decision_='declined'),
        ]
        return rows, acts

    def _reference_grouped_ids(self, items):
        """Compute grouped_ids independently (client-side group rule) — not from server page 1.
        This mirrors _compute_page_groups so it can catch grouping bugs (Suggestion: independent ref)."""
        from collections import defaultdict
        fh_m: dict = defaultdict(list)
        rec_m: dict = defaultdict(list)
        mv_m: dict = defaultdict(list)
        gp_m: dict = defaultdict(list)
        for item in items:
            if item.get('queueStatus') != 'pending':
                continue
            # Gap pairs: panel rule, no recommendedAction check
            if (item.get('feature') == 'rebalancing' and
                    item.get('findingKind') == 'fleet.rebalance.gap'):
                loc = item.get('location') or {}
                if 'locationId' in loc:
                    gp_m[loc['locationId']].append(item)
                continue
            if item.get('informational'):
                continue
            ra = item.get('recommendedAction')
            if not isinstance(ra, dict):
                continue
            ak = ra.get('actionKind', '')
            params = ra.get('parameters') or {}
            if item.get('feature') == 'fleet-health':
                fc_v = params.get('fault_code') if params.get('fault_code') is not None \
                    else params.get('faultCode')
                fault_code = str(fc_v) if fc_v is not None else ''
                li_v = (params.get('locationId') if params.get('locationId') is not None
                        else params.get('location_id') if params.get('location_id') is not None
                        else params.get('dealer_id'))
                loc_id = str(li_v) if li_v is not None else ''
                key = f"{fault_code}\0{loc_id}\0{ak}"
                fh_m[key].append(item)
            elif ak == 'book_recall_service':
                evs = item.get('evidence') or []
                rev = next((e for e in evs if isinstance(e, dict) and e.get('kind') == 'recall.item'
                            and isinstance(e.get('value'), dict)), None)
                if rev:
                    cid = rev['value'].get('campaign_id')
                    if isinstance(cid, str):
                        did = params.get('dealer_id')
                        key = f"{cid}\0{'' if did is None else str(did)}"
                        rec_m[key].append(item)
            elif ak == 'move_vehicles':
                loc = item.get('location') or {}
                fkind = item.get('findingKind') or ''
                if (fkind == 'fleet.rebalance.move' and
                        'fromLocationId' in loc and 'toLocationId' in loc):
                    key = f"{loc['fromLocationId']}\0{loc['toLocationId']}"
                    mv_m[key].append(item)
        grouped: set = set()
        for m in (fh_m, rec_m, mv_m, gp_m):
            for lst in m.values():
                if len(lst) >= 2:
                    grouped.update(i['findingId'] for i in lst)
        return grouped

    def _get_reference(self, rows, acts, status_bucket, vin_query=''):
        _, full_body = get_queue(OPERATOR_A, tables(rows, acts), view='full')
        full_items = full_body['items']
        deduped = _client_recall_dedup(full_items)
        # Compute grouped_ids independently — not from the server's own page 1
        grouped_ids = self._reference_grouped_ids(deduped)
        q_low = vin_query.strip().lower()
        filtered = [
            i for i in deduped
            if i['findingId'] not in grouped_ids
            and _status_matches_ref(i, status_bucket)
            and (not q_low or q_low in (i.get('vin') or '').lower())
        ]
        return sorted(filtered, key=_page_sort_key)

    def test_join_equals_full_all_status_limit_1(self):
        rows, acts = self._mixed_corpus()
        ref = self._get_reference(rows, acts, 'all')
        joined, _ = all_pages(OPERATOR_A, tables(rows, acts), limit=1, status='all')
        self.assertEqual([i['findingId'] for i in joined],
                         [i['findingId'] for i in ref],
                         'join at limit=1 status=all differs from view=full reference')

    def test_join_equals_full_all_status_limit_2(self):
        rows, acts = self._mixed_corpus()
        ref = self._get_reference(rows, acts, 'all')
        joined, _ = all_pages(OPERATOR_A, tables(rows, acts), limit=2, status='all')
        self.assertEqual([i['findingId'] for i in joined],
                         [i['findingId'] for i in ref],
                         'join at limit=2 status=all differs from view=full reference')

    def test_join_equals_full_pending_bucket(self):
        rows, acts = self._mixed_corpus()
        ref = self._get_reference(rows, acts, 'pending')
        joined, _ = all_pages(OPERATOR_A, tables(rows, acts), limit=1, status='pending')
        self.assertEqual([i['findingId'] for i in joined],
                         [i['findingId'] for i in ref])

    def test_join_equals_full_executed_bucket(self):
        rows, acts = self._mixed_corpus()
        ref = self._get_reference(rows, acts, 'executed')
        joined, _ = all_pages(OPERATOR_A, tables(rows, acts), limit=1, status='executed')
        self.assertEqual([i['findingId'] for i in joined],
                         [i['findingId'] for i in ref])

    def test_join_equals_full_rejected_bucket(self):
        rows, acts = self._mixed_corpus()
        ref = self._get_reference(rows, acts, 'rejected')
        joined, _ = all_pages(OPERATOR_A, tables(rows, acts), limit=1, status='rejected')
        self.assertEqual([i['findingId'] for i in joined],
                         [i['findingId'] for i in ref])

    def test_join_equals_full_with_vin_filter(self):
        rows = [
            _fi('MATCH', computed_at='2026-10-03T14:05:00Z',
                scope={'vin': 'ABC123', 'fleet_id': 'FLEET-A'},
                recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                    'parameters': {}, 'estimated_value_usd': Decimal('0')}),
            _fi('NO-MATCH', computed_at='2026-10-03T14:04:00Z',
                scope={'vin': 'XYZ999', 'fleet_id': 'FLEET-A'},
                recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                    'parameters': {}, 'estimated_value_usd': Decimal('0')}),
        ]
        ref = self._get_reference(rows, [], 'all', vin_query='abc')
        joined, _ = all_pages(OPERATOR_A, tables(rows), limit=1, status='all', vin='abc')
        self.assertEqual([i['findingId'] for i in joined],
                         [i['findingId'] for i in ref],
                         'join with VIN filter differs from view=full reference')

    def test_join_with_missing_computed_at_equals_full_order(self):
        """C2+C3: An item with no computedAt is ordered consistently between page and full."""
        rows = [
            _fi('A', computed_at='2026-10-03T14:05:00Z'),
            _fi('B', computed_at='2026-10-03T14:03:00Z'),
            finding('NO-DATE', 'FLEET-A', computed_at=DROP,
                    finding_kind='fleet.cost.anomaly', agent_id='agent-fi-cost',
                    recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                        'parameters': {}, 'estimated_value_usd': Decimal('40')}),
        ]
        ref = self._get_reference(rows, [], 'all')
        joined, _ = all_pages(OPERATOR_A, tables(rows), limit=2, status='all')
        self.assertEqual([i['findingId'] for i in joined],
                         [i['findingId'] for i in ref],
                         f'no-date order: page={[i["findingId"] for i in joined]} ref={[i["findingId"] for i in ref]}')

    def test_awaiting_items_before_informational_across_pages(self):
        """Awaiting items are first in every page; their relative order matches view=full."""
        rows = [
            _fi('PEND-NEW', computed_at='2026-10-03T14:05:00Z'),
            health('INFO-1', 'FLEET-A', computed_at='2026-10-03T14:06:00Z'),  # informational, newer
            _fi('PEND-OLD', computed_at='2026-10-03T14:01:00Z'),
        ]
        ref = self._get_reference(rows, [], 'all')
        joined, _ = all_pages(OPERATOR_A, tables(rows), limit=2, status='all')
        self.assertEqual([i['findingId'] for i in joined],
                         [i['findingId'] for i in ref])
        # Awaiting first
        self.assertEqual(joined[0]['findingId'], 'PEND-NEW')
        self.assertEqual(joined[1]['findingId'], 'PEND-OLD')
        self.assertEqual(joined[2]['findingId'], 'INFO-1')


# ── Critical C4: recall dedup test ────────────────────────────────────────────

class TestRecallDedup(unittest.TestCase):
    """C4: Recall dedup keeps only the newest attempt per (vin, campaign_id, item, slot)."""

    def test_newer_attempt_survives_dedup(self):
        """Only the newest attempt per (vin, campaign, item, slot) survives."""
        rows = [
            _recall('R-ATT2', 'FLEET-A', 'MRD-001', 'D1', 'VIN001', attempt=2),
            _recall('R-ATT1', 'FLEET-A', 'MRD-001', 'D1', 'VIN001', attempt=1),
            _recall('R-VIN2', 'FLEET-A', 'MRD-001', 'D1', 'VIN002', attempt=1),
        ]
        # After dedup: R-ATT2 + R-VIN2 → recall group with 2 members
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        rec_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'recall_booking']
        self.assertEqual(len(rec_groups), 1)
        member_ids = set(rec_groups[0]['memberIds'])
        self.assertIn('R-ATT2', member_ids, 'newer attempt (2) should be in group')
        self.assertNotIn('R-ATT1', member_ids, 'older attempt (1) should be deduped away')

    def test_older_attempt_first_in_full_order_still_deduped(self):
        """Dedup works regardless of which attempt appears first in the item list."""
        # R-ATT1 (attempt=1) appears before R-ATT2 (attempt=2) in the rows list.
        # The dedup should still keep R-ATT2 (the newer attempt).
        rows = [
            _recall('R-ATT1', 'FLEET-A', 'MRD-001', 'D1', 'VIN001', attempt=1),   # earlier in list
            _recall('R-VIN2', 'FLEET-A', 'MRD-001', 'D1', 'VIN002', attempt=1),
            _recall('R-ATT2', 'FLEET-A', 'MRD-001', 'D1', 'VIN001', attempt=2),   # later in list
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        rec_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'recall_booking']
        self.assertEqual(len(rec_groups), 1)
        member_ids = set(rec_groups[0]['memberIds'])
        self.assertIn('R-ATT2', member_ids,
                      'attempt=2 survives dedup even when it comes later in the item list')
        self.assertNotIn('R-ATT1', member_ids,
                         'attempt=1 deduped away even when it comes first in the list')


# ── Warning W5: coverage tests for status buckets, group keys, mutations ─────

class TestFilterGroupingCoverage(unittest.TestCase):
    """W5: Coverage for status buckets, group keys, and mutations that survive current suite."""

    def test_expired_item_in_rejected_bucket(self):
        """An expired FI item (queueStatus=expired) appears in status=rejected."""
        rows = [_fi('EXPIRED', computed_at='2026-10-03T14:00:00Z',
                    expires_at='2026-10-03T14:30:00Z',  # past NOW=15:00
                    recommended_action={'action_kind': 'acknowledge_only', 'target_system': 'none',
                                        'parameters': {}, 'estimated_value_usd': Decimal('0')})]
        body = get_page(OPERATOR_A, tables(rows), status='rejected', limit=100)
        fids = {i['findingId'] for i in body['items']}
        self.assertIn('EXPIRED', fids, 'expired FI item should appear in status=rejected')

    def test_declined_decision_pending_execution_in_rejected_bucket(self):
        """Item with decision=declined (queueStatus='declined') appears in rejected bucket."""
        rows = [_fi('DECL', computed_at='2026-10-03T14:05:00Z')]
        acts = [decision('DECL', 'FLEET-A', status='pending_execution', decision_='declined')]
        body = get_page(OPERATOR_A, tables(rows, acts), status='rejected', limit=100)
        fids = {i['findingId'] for i in body['items']}
        self.assertIn('DECL', fids,
                      'declined-decision item should appear in rejected via decision.decision clause')
        decl_item = next(i for i in body['items'] if i['findingId'] == 'DECL')
        # queueStatus should be 'declined', not in the simple rejected set
        self.assertNotIn(decl_item['queueStatus'],
                         ('rejected', 'refused', 'cancelled', 'expired'),
                         'queueStatus should be declined (caught by second clause)')

    def test_approved_overridden_auto_approved_in_executed_bucket(self):
        """approved, overridden, and auto_approved items appear in status=executed.
        Uses pending_execution/in_progress actions so each item really has the
        individual queueStatus (not 'executed'), catching any reduction of
        _PAGE_EXECUTED_STATUSES to only {'executed'} (W2)."""
        rows = [
            _fi('APPR', computed_at='2026-10-03T14:05:00Z'),
            _fi('OVER', computed_at='2026-10-03T14:04:00Z'),
            _fi('AUTO', computed_at='2026-10-03T14:03:00Z'),
        ]
        acts = [
            # pending_execution inside the stall window → queueStatus = 'approved'
            decision('APPR', 'FLEET-A', status='pending_execution', decision_='approved'),
            # in_progress → queueStatus = 'overridden'
            decision('OVER', 'FLEET-A', status='in_progress', decision_='overridden'),
            # pending_execution → queueStatus = 'auto_approved'
            decision('AUTO', 'FLEET-A', status='pending_execution', decision_='auto_approved'),
        ]
        body = get_page(OPERATOR_A, tables(rows, acts), status='executed', limit=100)
        fids = {i['findingId'] for i in body['items']}
        self.assertIn('APPR', fids, 'approved should be in executed bucket')
        self.assertIn('OVER', fids, 'overridden should be in executed bucket')
        self.assertIn('AUTO', fids, 'auto_approved should be in executed bucket')
        # Assert each individual queueStatus — so reducing _PAGE_EXECUTED_STATUSES
        # to {"executed"} is caught (W2)
        qs_map = {i['findingId']: i['queueStatus'] for i in body['items']}
        self.assertEqual(qs_map['APPR'], 'approved',
                         'APPR must have queueStatus=approved, not executed (W2)')
        self.assertEqual(qs_map['OVER'], 'overridden',
                         'OVER must have queueStatus=overridden, not executed (W2)')
        self.assertEqual(qs_map['AUTO'], 'auto_approved',
                         'AUTO must have queueStatus=auto_approved, not executed (W2)')

    def test_recall_group_vehiclecount_is_distinct_vins_not_member_count(self):
        """vehicleCount is distinct VINs (1 VIN, 2 members → vehicleCount=1)."""
        rows = [
            # Same VIN, same campaign/dealer, different item names → 2 members, 1 VIN
            _recall('R-A', 'FLEET-A', 'MRD-001', 'D1', 'VIN001',
                    evidence=[_custom_recall_ev('MRD-001', 'item-A', 'VIN001')]),
            _recall('R-B', 'FLEET-A', 'MRD-001', 'D1', 'VIN001',
                    evidence=[_custom_recall_ev('MRD-001', 'item-B', 'VIN001')]),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        rec_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'recall_booking']
        self.assertEqual(len(rec_groups), 1)
        g = rec_groups[0]
        self.assertEqual(g['vehicleCount'], 1,
                         'vehicleCount=1 (one VIN), not 2 (member count)')
        self.assertEqual(len(g['memberIds']), 2, 'but 2 members')

    def test_fleet_health_groups_differ_only_by_location(self):
        """Two fleet-health groups differing only by location are separate."""
        rows = [
            _fh('FH-L1-A', 'FLEET-A', 'P0128', 'loc-01'),
            _fh('FH-L1-B', 'FLEET-A', 'P0128', 'loc-01'),
            _fh('FH-L2-A', 'FLEET-A', 'P0128', 'loc-02'),
            _fh('FH-L2-B', 'FLEET-A', 'P0128', 'loc-02'),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'fleet_health']
        self.assertEqual(len(fh_groups), 2,
                         'groups differing only by location should be separate')

    def test_fleet_health_groups_differ_only_by_fault_code(self):
        """Two fleet-health groups differing only by fault code are separate."""
        rows = [
            _fh('FH-P0128-A', 'FLEET-A', 'P0128', 'loc-01'),
            _fh('FH-P0128-B', 'FLEET-A', 'P0128', 'loc-01'),
            _fh('FH-P0456-A', 'FLEET-A', 'P0456', 'loc-01'),
            _fh('FH-P0456-B', 'FLEET-A', 'P0456', 'loc-01'),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'fleet_health']
        self.assertEqual(len(fh_groups), 2,
                         'groups differing only by fault code should be separate')

    def test_decided_items_not_in_fleet_health_groups(self):
        """Decided fleet-health items are not grouped; they appear in items."""
        rows = [
            _fh('FH-PEND-1', 'FLEET-A', 'P0128', 'loc-01'),
            _fh('FH-PEND-2', 'FLEET-A', 'P0128', 'loc-01'),
            _fh('FH-DONE', 'FLEET-A', 'P0128', 'loc-01'),
        ]
        acts = [decision('FH-DONE', 'FLEET-A', status='completed', decision_='approved')]
        body = get_page(OPERATOR_A, tables(rows, acts), limit=100)
        fh_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'fleet_health']
        self.assertEqual(len(fh_groups), 1, 'only 2 pending items form a group')
        member_ids = set(fh_groups[0]['memberIds'])
        self.assertNotIn('FH-DONE', member_ids, 'decided item not in group')
        fids = {i['findingId'] for i in body['items']}
        self.assertIn('FH-DONE', fids, 'decided item appears in items list')

    def test_groups_computed_before_vin_filter(self):
        """Group computation is not affected by the VIN filter."""
        rows = [
            _recall('R-MATCH', 'FLEET-A', 'MRD-001', 'D1', 'MATCH-VIN',
                    scope={'fleet_id': 'FLEET-A', 'vin': 'MATCH-VIN'}),
            _recall('R-OTHER', 'FLEET-A', 'MRD-001', 'D1', 'OTHER-VIN',
                    scope={'fleet_id': 'FLEET-A', 'vin': 'OTHER-VIN'}),
        ]
        body_filtered = get_page(OPERATOR_A, tables(rows), limit=100, vin='match')
        body_all = get_page(OPERATOR_A, tables(rows), limit=100)
        rec_filt = [g for g in (body_filtered.get('groups') or []) if g.get('groupType') == 'recall_booking']
        rec_all = [g for g in (body_all.get('groups') or []) if g.get('groupType') == 'recall_booking']
        self.assertEqual(len(rec_filt), len(rec_all),
                         'VIN filter must not affect group count (groups computed before filter)')
        if rec_filt:
            self.assertEqual(rec_filt[0]['vehicleCount'], 2,
                             'vehicleCount from pre-filter set (2 vehicles)')

    def test_fleet_health_groups_differ_only_by_action_kind(self):
        """Two fleet-health groups differing only by actionKind are separate (W3).
        Dropping {action_kind} from the group key merges them into one — this test catches it."""
        rows = [
            _fh('FH-GV-A', 'FLEET-A', 'P0128', 'loc-01', action_kind='ground_vehicle'),
            _fh('FH-GV-B', 'FLEET-A', 'P0128', 'loc-01', action_kind='ground_vehicle'),
            _fh('FH-BFS-A', 'FLEET-A', 'P0128', 'loc-01', action_kind='book_fleet_service'),
            _fh('FH-BFS-B', 'FLEET-A', 'P0128', 'loc-01', action_kind='book_fleet_service'),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'fleet_health']
        self.assertEqual(len(fh_groups), 2,
                         'groups differing only by actionKind should be separate (W3)')
        member_sets = [frozenset(g['memberIds']) for g in fh_groups]
        self.assertIn(frozenset({'FH-GV-A', 'FH-GV-B'}), member_sets)
        self.assertIn(frozenset({'FH-BFS-A', 'FH-BFS-B'}), member_sets)

    def test_groups_present_under_status_executed(self):
        """Groups are computed from the full set, not the status-filtered set (W4).
        Groups must appear in the response even when status=executed filters out non-executed items."""
        rows = [
            _fh('FH-PEND-1', 'FLEET-A', 'P0128', 'loc-01'),
            _fh('FH-PEND-2', 'FLEET-A', 'P0128', 'loc-01'),
        ]
        # All items are pending; status=executed shows 0 items — but groups still from full set.
        body_exec = get_page(OPERATOR_A, tables(rows), status='executed', limit=100)
        fh_exec = [g for g in (body_exec.get('groups') or []) if g.get('groupType') == 'fleet_health']
        self.assertEqual(len(fh_exec), 1,
                         'groups must be present on first page under status=executed (W4 — '
                         'groups computed over whole set, not status-filtered set)')

    def test_groups_present_under_status_rejected(self):
        """Groups are computed from the full set under status=rejected too."""
        rows = [
            _fh('FH-PEND-1', 'FLEET-A', 'P0128', 'loc-01'),
            _fh('FH-PEND-2', 'FLEET-A', 'P0128', 'loc-01'),
        ]
        body_rej = get_page(OPERATOR_A, tables(rows), status='rejected', limit=100)
        fh_rej = [g for g in (body_rej.get('groups') or []) if g.get('groupType') == 'fleet_health']
        self.assertEqual(len(fh_rej), 1,
                         'groups must be present under status=rejected (W4)')
        """Real AVX fleet-health writer params (dealer_id, no fault_code) still group."""
        def _fh_real(fid, dealer_id):
            params = {'vehicle_vin': 'VIN001', 'needs': 'brake_inspection',
                      'dealer_id': dealer_id, 'urgency': 'urgent'}
            rec = {'action_kind': 'book_fleet_service', 'target_system': 'dms',
                   'parameters': params, 'estimated_value_usd': Decimal('0')}
            return finding(fid, 'FLEET-A', computed_at='2026-10-27T06:00:00Z',
                           finding_kind='fleet.health.service', agent_id='agent-fi-fleet-health',
                           recommended_action=rec)
        rows = [_fh_real('FH-REAL-1', 'D-7'), _fh_real('FH-REAL-2', 'D-7')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'fleet_health']
        self.assertEqual(len(fh_groups), 1,
                         'real fleet-health params (no fault_code, dealer_id only) should group')
        self.assertEqual(set(fh_groups[0]['memberIds']), {'FH-REAL-1', 'FH-REAL-2'})


# ── Suggestions ───────────────────────────────────────────────────────────────

class TestSuggestions(unittest.TestCase):
    """Suggestion-level improvements: summary equality, activityTotal, size corpus."""

    def test_whole_summary_equal_to_view_full(self):
        """summary dict equals view=full's for the same query."""
        rows = [
            _fi('F1', computed_at='2026-10-03T14:05:00Z'),
            _fi('F2', computed_at='2026-10-03T14:04:00Z'),
        ]
        acts = [decision('F2', 'FLEET-A', status='completed', decision_='approved')]
        _, full_body = get_queue(OPERATOR_A, tables(rows, acts), view='full')
        page_body = get_page(OPERATOR_A, tables(rows, acts), limit=100)
        self.assertEqual(full_body['summary'], page_body['summary'],
                         'summary must equal view=full for the same query')

    def test_activity_total_nonzero_in_page_view(self):
        """activityTotal equals view=full's value (Suggestion: asserting > 0 misses setting it to len(decisions))."""
        rows = [_fi('F1', computed_at='2026-10-03T14:05:00Z')]
        acts = [decision('F1', 'FLEET-A', status='completed', decision_='approved')]
        body = get_page(OPERATOR_A, tables(rows, acts), limit=100)
        _, full_body = get_queue(OPERATOR_A, tables(rows, acts), view='full')
        self.assertEqual(body.get('activityTotal'), full_body.get('activityTotal'),
                         'activityTotal must equal view=full for the same query (Suggestion)')

    def test_size_guard_corpus_larger_than_limit(self):
        """Size guard with corpus > limit: paged normally, unavailable when truly over limit."""
        ev = [{'kind': 'cost.delta', 'source': 'adp', 'value': {'note': 'x' * 400},
               'computed_at': '2026-10-03T13:00:00Z', 'provenance': 'live', 'vin': None}] * 8
        # 120 items with valid timestamps (day + hour to stay within valid ranges)
        rows = [_fi(f'BIG-{i:03d}', evidence=ev,
                    computed_at=f'2026-10-{i // 24 + 1:02d}T{i % 24:02d}:00:00Z')
                for i in range(120)]   # > PAGE_DEFAULT_LIMIT=100
        body_normal = get_page(OPERATOR_A, tables(rows), limit=10)
        self.assertEqual(body_normal['queueState'], 'data',
                         '120-item corpus with limit=10 should serve normally')
        from unittest.mock import patch
        with patch.object(q, 'MAX_RESPONSE_BYTES', 100):
            status, body = get_queue(OPERATOR_A, tables(rows), view='page', limit=10)
        self.assertEqual((body['queueState'], body.get('reason')),
                         ('unavailable', 'queue_incomplete'))


# ── FC2 Critical: move-pair members missing card data ─────────────────────────

class TestMovePairMemberData(unittest.TestCase):
    """Critical: Move-pair group members must carry computedAt, confidence,
    recommendedAction (incl. vehicle_vins), informational, and location ids —
    the fields MoveLocationPairCard and MoveVehiclesPicker need."""

    def _move_avx(self, fid, from_loc, to_loc, vins=None, confidence='high',
                  ct='2026-10-27T06:00:00Z'):
        """AVX real move row shape: from+to location, vehicle_vins in parameters."""
        vins = vins or ['VIN-A', 'VIN-B']
        params = {'from_location_id': from_loc, 'to_location_id': to_loc,
                  'vehicle_vins': vins}
        rec = {'action_kind': 'move_vehicles', 'target_system': 'cms',
               'parameters': params, 'estimated_value_usd': Decimal('0')}
        return finding(fid, 'FLEET-A', computed_at=ct,
                       finding_kind='fleet.rebalance.move', agent_id='agent-fi-rebalancing',
                       recommended_action=rec, confidence=confidence,
                       location={'from_location_id': from_loc, 'to_location_id': to_loc})

    def _move_group(self, from_loc='L-DT', to_loc='L-AP', vins=None):
        """Two paired move rows and the resulting group."""
        rows = [self._move_avx('MV-W44', from_loc, to_loc, vins=vins,
                               ct='2026-10-27T06:00:00Z'),
                self._move_avx('MV-W45', from_loc, to_loc, vins=vins,
                               ct='2026-10-27T05:00:00Z')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        g = next((g for g in (body.get('groups') or []) if g.get('groupType') == 'move_pair'),
                 None)
        self.assertIsNotNone(g, 'move_pair group not found (need two same-from/to rows)')
        return g

    def test_move_pair_members_carry_recommended_action(self):
        """Members carry recommendedAction — card gates isActionable on it."""
        g = self._move_group()
        for m in g['members']:
            self.assertIn('recommendedAction', m,
                          'move-pair member missing recommendedAction (Critical)')

    def test_move_pair_members_carry_vehicle_vins(self):
        """Members carry recommendedAction.parameters.vehicle_vins — MoveVehiclesPicker needs it."""
        vins = ['VIN-A', 'VIN-B']
        g = self._move_group(vins=vins)
        for m in g['members']:
            ra = m.get('recommendedAction')
            self.assertIsNotNone(ra, 'recommendedAction must not be null')
            params = (ra.get('parameters') or {})
            self.assertIn('vehicle_vins', params,
                          'move member recommendedAction.parameters.vehicle_vins missing (Critical)')
            self.assertEqual(params['vehicle_vins'], vins,
                             f"expected {vins}, got {params.get('vehicle_vins')}")

    def test_move_pair_members_carry_computed_at(self):
        """Members carry computedAt — card shows 'As of {computedAt}'."""
        rows = [self._move_avx('MV-W44', 'A', 'B', ct='2026-10-27T06:00:00Z'),
                self._move_avx('MV-W45', 'A', 'B', ct='2026-10-27T05:00:00Z')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        g = next((g for g in (body.get('groups') or []) if g.get('groupType') == 'move_pair'), None)
        self.assertIsNotNone(g)
        computed_ats = {m['findingId']: m.get('computedAt') for m in g['members']}
        self.assertEqual(computed_ats.get('MV-W44'), '2026-10-27T06:00:00Z',
                         'move-pair member missing computedAt (Critical)')
        self.assertEqual(computed_ats.get('MV-W45'), '2026-10-27T05:00:00Z')

    def test_move_pair_members_carry_confidence(self):
        """Members carry confidence — card shows 'Confidence: {confidence}'."""
        rows = [self._move_avx('MV-W44', 'A', 'B', confidence='high'),
                self._move_avx('MV-W45', 'A', 'B', confidence='medium')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        g = next((g for g in (body.get('groups') or []) if g.get('groupType') == 'move_pair'), None)
        self.assertIsNotNone(g)
        confs = {m['findingId']: m.get('confidence') for m in g['members']}
        self.assertEqual(confs.get('MV-W44'), 'high')
        self.assertEqual(confs.get('MV-W45'), 'medium')

    def test_move_pair_members_carry_location_ids(self):
        """Members carry fromLocationId / toLocationId for the pair label."""
        rows = [self._move_avx('MV-W44', 'L-DT', 'L-AP'),
                self._move_avx('MV-W45', 'L-DT', 'L-AP')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        g = next((g for g in (body.get('groups') or []) if g.get('groupType') == 'move_pair'), None)
        self.assertIsNotNone(g)
        for m in g['members']:
            loc = m.get('location')
            self.assertIsNotNone(loc, 'move-pair member missing location (Critical)')
            self.assertEqual(loc.get('fromLocationId'), 'L-DT')
            self.assertEqual(loc.get('toLocationId'), 'L-AP')

    def test_move_pair_members_carry_informational(self):
        """Members carry informational — card checks it for label (Informational vs actionable)."""
        g = self._move_group()
        for m in g['members']:
            self.assertIn('informational', m,
                          'move-pair member missing informational (Critical)')
            self.assertFalse(m['informational'],
                             'move row (has recommendedAction) must have informational=False')


# ── FC2 W1: gap pairs never built for AVX's real gap shape ────────────────────

class TestGapPairRealShape(unittest.TestCase):
    """W1: Gap pairs must be built from AVX's real gap shape (no recommended_action).

    The panel pairs pending rebalancing fleet.rebalance.gap items at the same
    locationId with no recommended_action or informational check.
    AVX gap rows carry no recommended_action (D10), so informational=True.
    The server must apply the panel's rule before the informational skip.
    """

    def _gap_real(self, fid, location_id, fleet='FLEET-A',
                  ct='2026-10-27T06:00:00Z'):
        """AVX real gap row: no recommended_action, location carries location_id."""
        return finding(fid, fleet, computed_at=ct,
                       finding_kind='fleet.rebalance.gap', agent_id='agent-fi-rebalancing',
                       location={'location_id': location_id},
                       recommended_action=DROP)  # AVX gap rows carry no recommended_action (D10)

    def test_gap_pair_avx_real_shape_no_recommended_action(self):
        """Two real AVX gap rows at the same location form a gap pair group."""
        rows = [self._gap_real('GP-W44', 'L-AP'),
                self._gap_real('GP-W45', 'L-AP')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        mv_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'move_pair']
        self.assertEqual(len(mv_groups), 1,
                         'two real AVX gap rows at same location must form a pair group (W1)')
        self.assertEqual(set(mv_groups[0]['memberIds']), {'GP-W44', 'GP-W45'})

    def test_gap_pair_real_shape_members_carry_location_id(self):
        """Gap pair group members carry locationId in their location field."""
        rows = [self._gap_real('GP-W44', 'L-AP'),
                self._gap_real('GP-W45', 'L-AP')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        g = next((g for g in (body.get('groups') or []) if g.get('groupType') == 'move_pair'), None)
        self.assertIsNotNone(g, 'gap pair group not found (W1)')
        for m in g['members']:
            loc = m.get('location')
            self.assertIsNotNone(loc, 'gap pair member missing location (W1)')
            self.assertEqual(loc.get('locationId'), 'L-AP')

    def test_gap_pair_members_carry_informational_true(self):
        """Gap row members are informational (no recommendedAction) — card shows 'Informational'."""
        rows = [self._gap_real('GP-W44', 'L-AP'),
                self._gap_real('GP-W45', 'L-AP')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        g = next((g for g in (body.get('groups') or []) if g.get('groupType') == 'move_pair'), None)
        self.assertIsNotNone(g)
        for m in g['members']:
            self.assertIn('informational', m, 'gap pair member missing informational (W1)')
            self.assertTrue(m['informational'],
                            'gap row (no recommendedAction) must have informational=True')

    def test_gap_pair_different_location_not_paired(self):
        """Gap rows at different locations do not pair."""
        rows = [self._gap_real('GP-A', 'L-AP'), self._gap_real('GP-B', 'L-DT')]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        mv_groups = [g for g in (body.get('groups') or []) if g.get('groupType') == 'move_pair']
        self.assertEqual(mv_groups, [], 'gap rows at different locations must not pair')


# ── FC2 prefix sort key: computedAt prefix of another ────────────────────────

# The asOf fallback (pre-existing, out of scope) raises TypeError when a row
# has a naive computedAt (no timezone suffix) and finished=[].  Supply a cost
# run record so finished is non-empty and the else branch never runs.
_COST_RUN = [run_record('cost', '2026-10-03T14:00:00Z', agent='agent-fi-cost')]


class TestPrefixComputedAt(unittest.TestCase):
    """Prefix-safe sort key: a computedAt that is a prefix of another sorts correctly."""

    def test_prefix_computed_at_page_matches_full_order(self):
        """Probe: '2026-10-03T14:00:00Z' and '2026-10-03T14:00:00' (prefix pair).
        view=full gives LONG then SHORT; view=page joined must agree."""
        rows = [
            _fi('LONG', computed_at='2026-10-03T14:00:00Z'),
            _fi('SHORT', computed_at='2026-10-03T14:00:00'),  # prefix of LONG, no Z
        ]
        _, full_body = get_queue(OPERATOR_A, tables(rows, runs=_COST_RUN), view='full')
        full_fids = [i['findingId'] for i in full_body['items']]
        joined, _ = all_pages(OPERATOR_A, tables(rows, runs=_COST_RUN), limit=1)
        page_fids = [i['findingId'] for i in joined]
        self.assertEqual(page_fids, full_fids,
                         f'prefix computedAt: page={page_fids} full={full_fids} — '
                         'sort key needs a terminator (e.g. b"\\xff") so shorter is not prefix')

    def test_prefix_computed_at_no_loss_across_pages(self):
        """Both items survive paging when one computedAt is a prefix of another."""
        rows = [
            _fi('LONG', computed_at='2026-10-03T14:00:00Z'),
            _fi('SHORT', computed_at='2026-10-03T14:00:00'),
        ]
        joined, _ = all_pages(OPERATOR_A, tables(rows, runs=_COST_RUN), limit=1)
        fids = {i['findingId'] for i in joined}
        self.assertEqual(fids, {'LONG', 'SHORT'},
                         'both items must survive paging over a prefix computedAt pair')


if __name__ == '__main__':
    unittest.main()
