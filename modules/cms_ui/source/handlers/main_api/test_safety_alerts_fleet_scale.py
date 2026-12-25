"""Scoped GET /api/v1/safety-alerts at fleet scale.

issues/2026-10-01-safety-alerts-operator-scan (section "Fleet scale")

A scoped caller's page used to cost one index query per vehicle they hold. The read
now uses the latest-event table (`<safety-events table>-latest`, one row per vehicle
holding its newest event `timestamp`) to query vehicles newest first and stop once the
page is filled. Contract pinned here:

  * Same answer. Every page, its order and `hasNextPage` equal the per-vehicle loop's,
    including ties at the page boundary and deep pages.
  * Same authorization. Rows come only from `_scoped_vehicle_ids`; a latest-event row
    for any other vehicle is never queried.
  * Bounded reads. Page 1 of 20 for an operator of 3,000 vehicles queries at most 21
    vehicles (the per-vehicle loop queries all 3,000).
  * Safe fallback. Without the table's completion marker, or when the table cannot be
    read, the per-vehicle loop answers.

`TestSafetyAlertListHinted` re-runs every scoped-path test of
`test_fleet_scope_second_pass.TestSafetyAlertList` with a complete latest-event table.
"""

from __future__ import annotations

import json
import os
import random
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

import test_fleet_scope_second_pass as fs2  # noqa: E402  (stubs boto3, imports index)
import safety_alerts_scoped as sas  # noqa: E402

LATEST_NAME = fs2.ENV['SAFETY_EVENTS_TABLE_NAME'] + '-latest'
PATH = '/api/v1/safety-alerts'


class _LatestTable:
    """scan over latest-event rows, paged like DynamoDB; optionally raises."""

    def __init__(self, rows, page_size=1000, error=None):
        self.rows, self.page_size, self.error = rows, page_size, error
        self.scan = MagicMock(side_effect=self._scan)
        self.query = MagicMock(side_effect=AssertionError('latest table is scanned, not queried'))

    def _scan(self, **kw):
        if self.error is not None:
            raise self.error
        start = (kw.get('ExclusiveStartKey') or {}).get('__i', 0)
        out = {'Items': [dict(r) for r in self.rows[start:start + self.page_size]]}
        if start + self.page_size < len(self.rows):
            out['LastEvaluatedKey'] = {'__i': start + self.page_size}
        return out


class _IndexedSafety(fs2._FakeTable):
    """The second-pass fake with rows bucketed by vehicle, for thousands of vehicles.

    Same query semantics as `_FakeTable._query` (the per-vehicle loop's tests pin them);
    only the lookup is faster.
    """

    def __init__(self, items, page_size=1000):
        super().__init__(items, 'eventId', page_size)
        self._by_vehicle = {}
        for i in items:
            self._by_vehicle.setdefault(i.get('vehicleId'), []).append(i)

    def _query(self, **kw):
        values = kw['ExpressionAttributeValues']
        assert kw['IndexName'] == 'vehicleId-timestamp-index'
        assert kw['ExpressionAttributeNames'] == {'#ts': 'timestamp'}
        rows = [dict(i) for i in self._by_vehicle.get(values[':v'], []) if i['timestamp'] >= values[':t']]
        rows.sort(key=lambda r: r['timestamp'], reverse=not kw.get('ScanIndexForward', True))
        start = (kw.get('ExclusiveStartKey') or {}).get('__q', 0)
        size = min(self.page_size, kw['Limit'])
        out = {'Items': rows[start:start + size]}
        if start + size < len(rows):
            out['LastEvaluatedKey'] = {'__q': start + size}
        return out


def latest_rows(safety_items, marker=True, extra=(), seed=0):
    """Latest-event rows a complete backfill would leave: each vehicle's max timestamp.

    Mirrors the index: only items with a non-empty string vehicleId and a numeric
    timestamp. Rows come back in a shuffled order, as a real scan's would.
    """
    best = {}
    for e in safety_items:
        v, ts = e.get('vehicleId'), e.get('timestamp')
        if isinstance(v, str) and v and isinstance(ts, (int, Decimal)) and not isinstance(ts, bool):
            best[v] = max(best.get(v, ts), ts)
    rows = [{'vehicleId': v, 'latestTs': Decimal(ts)} for v, ts in best.items()] + list(extra)
    if marker:
        rows.append({'vehicleId': sas.LATEST_MARKER, 'completedAt': '2026-10-04T00:00:00Z'})
    random.Random(seed).shuffle(rows)
    return rows


def with_latest(tables, latest):
    tables.latest = latest
    tables._by_name[LATEST_NAME] = latest
    return tables


class _NoLatestNameOverride:
    """Drop SAFETY_EVENTS_LATEST_TABLE_NAME for each test, so the route derives the
    name these fakes register, whatever another module in the process has set."""

    def setUp(self):
        super().setUp()
        saved = os.environ.pop('SAFETY_EVENTS_LATEST_TABLE_NAME', None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, 'SAFETY_EVENTS_LATEST_TABLE_NAME', saved)


def queried_vehicles(tables):
    return [c.kwargs['ExpressionAttributeValues'][':v'] for c in tables.safety.query.call_args_list]


def page(claims, tables, qs=None):
    status, body, t = fs2._call('GET', PATH, claims, qs=qs, tables=tables)
    assert status == 200, body
    return [a['eventId'] for a in body['alerts']], body['hasNextPage'], t


class TestSafetyAlertListHinted(_NoLatestNameOverride, fs2.TestSafetyAlertList):
    """Every scoped-path test of the per-vehicle loop, with a complete latest-event table."""

    def _get(self, claims, qs=None, tables=None):
        tables = tables or fs2._Tables()
        with_latest(tables, _LatestTable(latest_rows(tables.safety.items)))
        return super()._get(claims, qs, tables)


class TestLatestTableName(unittest.TestCase):
    def test_derived_from_the_safety_events_table(self):
        self.assertEqual(sas.latest_table_name('cms-staging-storage-safety-events', env={}),
                         'cms-staging-storage-safety-events-latest')

    def test_env_override_wins(self):
        self.assertEqual(sas.latest_table_name('x', env={'SAFETY_EVENTS_LATEST_TABLE_NAME': 'y'}), 'y')


class TestHintedRead(_NoLatestNameOverride, unittest.TestCase):

    # ── Same answer ──────────────────────────────────────────────────────────

    def test_matches_the_per_vehicle_loop_on_random_data(self):
        # Random fleets, ties (timestamps drawn from a small range), small query
        # and scan pages, any page/limit. The two reads must agree exactly.
        fleets = ['FLEET-A', 'FLEET-C', 'FLEET-B']
        for seed in range(300):
            rng = random.Random(seed)
            vehicles = [{'vehicleId': f'VEH-R{i:02d}', 'fleetId': rng.choice(fleets)}
                        for i in range(rng.randint(1, 12))]
            events = [{'eventId': f'E{n}', 'vehicleId': rng.choice(vehicles)['vehicleId'],
                       'timestamp': 2_000_000_000_000 + rng.randint(0, 25)}
                      for n in range(rng.randint(0, 60))]
            qs = {'limit': str(rng.randint(1, 10)), 'page': str(rng.randint(1, 6))}
            claims = rng.choice([fs2.OPERATOR_A, fs2.OPERATOR_AC])
            page_size = rng.randint(1, 5)
            results = []
            for hinted in (False, True):
                tables = fs2._Tables(page_size=page_size)
                tables.vehicles.items = vehicles
                tables.safety.items = events
                if hinted:
                    with_latest(tables, _LatestTable(latest_rows(events, seed=seed), page_size=page_size))
                ids, has_next, _ = page(claims, tables, qs)
                results.append((ids, has_next))
            with self.subTest(seed=seed):
                self.assertEqual(results[1], results[0])

    def test_ties_at_the_page_boundary(self):
        # Three vehicles share the boundary timestamp; the page must keep the
        # per-vehicle loop's order (vehicle id, then index order).
        vehicles = [{'vehicleId': v, 'fleetId': 'FLEET-A'} for v in ('VEH-T1', 'VEH-T2', 'VEH-T3')]
        events = ([{'eventId': 'N1', 'vehicleId': 'VEH-T1', 'timestamp': 2_000_000_000_009}]
                  + [{'eventId': f'TIE-{v}', 'vehicleId': v, 'timestamp': 2_000_000_000_005}
                     for v in ('VEH-T3', 'VEH-T2', 'VEH-T1')])
        results = []
        for hinted in (False, True):
            tables = fs2._Tables()
            tables.vehicles.items, tables.safety.items = vehicles, events
            if hinted:
                with_latest(tables, _LatestTable(latest_rows(events)))
            results.append(page(fs2.OPERATOR_A, tables, {'limit': '1', 'page': '2'})[:2])
        self.assertEqual(results[1], results[0])
        self.assertEqual(results[1], (['TIE-VEH-T1'], True))

    # ── Bounded reads ────────────────────────────────────────────────────────

    def _rental_fleet(self, n=3000, per_vehicle=3):
        vehicles = [{'vehicleId': f'VEH-RTL-{i:04d}', 'fleetId': 'FLEET-A'} for i in range(n)]
        # Interleaved in time so every vehicle has recent events.
        events = [{'eventId': f'R{i}-{k}', 'vehicleId': f'VEH-RTL-{i:04d}',
                   'timestamp': 2_000_000_000_000 + k * n + i}
                  for i in range(n) for k in range(per_vehicle)]
        return vehicles, events

    def _tables(self, vehicles, events, latest=None):
        tables = fs2._Tables()
        tables.vehicles.items = vehicles
        tables.safety = _IndexedSafety(events)
        tables._by_name[fs2.ENV['SAFETY_EVENTS_TABLE_NAME']] = tables.safety
        if latest is not None:
            with_latest(tables, latest)
        return tables

    def test_page_one_of_a_3000_vehicle_fleet_queries_at_most_21_vehicles(self):
        vehicles, events = self._rental_fleet()
        hinted = self._tables(vehicles, events, _LatestTable(latest_rows(events)))
        ids, has_next, t = page(fs2.OPERATOR_A, hinted, {'limit': '20', 'page': '1'})
        self.assertLessEqual(len(set(queried_vehicles(t))), 21)
        self.assertLessEqual(t.safety.query.call_count, 21)
        t.safety.scan.assert_not_called()
        # The per-vehicle loop gives the same page, one query per vehicle.
        loop = self._tables(vehicles, events)
        loop_ids, loop_next, lt = page(fs2.OPERATOR_A, loop, {'limit': '20', 'page': '1'})
        self.assertEqual((ids, has_next), (loop_ids, loop_next))
        self.assertEqual(lt.safety.query.call_count, 3000)
        self.assertEqual(ids[0], 'R2999-2')

    def test_a_deeper_page_reads_proportionally(self):
        vehicles, events = self._rental_fleet()
        hinted = self._tables(vehicles, events, _LatestTable(latest_rows(events)))
        ids, _, t = page(fs2.OPERATOR_A, hinted, {'limit': '20', 'page': '5'})
        self.assertLessEqual(len(set(queried_vehicles(t))), 101)
        loop = self._tables(vehicles, events)
        self.assertEqual(ids, page(fs2.OPERATOR_A, loop, {'limit': '20', 'page': '5'})[0])

    def test_vehicles_with_no_events_are_not_queried(self):
        # 3,000 vehicles, 10 with events: only those 10 are read.
        vehicles = [{'vehicleId': f'VEH-Q-{i:04d}', 'fleetId': 'FLEET-A'} for i in range(3000)]
        events = [{'eventId': f'Q{i}', 'vehicleId': f'VEH-Q-{i:04d}', 'timestamp': 2_000_000_000_000 + i}
                  for i in range(0, 3000, 300)]
        t = page(fs2.OPERATOR_A, self._tables(vehicles, events, _LatestTable(latest_rows(events))))[2]
        self.assertEqual(sorted(queried_vehicles(t)), sorted(e['vehicleId'] for e in events))

    def test_vehicles_older_than_the_window_are_not_queried(self):
        # VEH-A-1's only events are older than any window; its latest-event row
        # says so, so it is not read (the per-vehicle loop reads it and gets nothing).
        tables = fs2._Tables()
        tables.safety.items = [e for e in fs2.SAFETY if e['eventId'] != 'E-A']
        with_latest(tables, _LatestTable(latest_rows(tables.safety.items)))
        ids, _, t = page(fs2.OPERATOR_AC, tables)
        self.assertEqual(ids, ['E-MRDN'])
        self.assertEqual(queried_vehicles(t), ['VEH-MRDN-0099'])

    def test_latest_table_is_read_through_every_page(self):
        # Marker on the last scan page: still found, so the hinted read is used.
        vehicles, events = self._rental_fleet(n=300, per_vehicle=1)
        rows = latest_rows(events, marker=False) + [{'vehicleId': sas.LATEST_MARKER}]
        latest = _LatestTable(rows, page_size=16)
        t = page(fs2.OPERATOR_A, self._tables(vehicles, events, latest), {'limit': '5'})[2]
        self.assertEqual(latest.scan.call_count, -(-len(rows) // 16))
        self.assertLessEqual(t.safety.query.call_count, 6)

    # ── Same authorization ───────────────────────────────────────────────────

    def test_other_vehicles_latest_rows_are_never_queried(self):
        # FLEET-B's vehicle and a vehicle that does not exist hold the newest
        # latest-event rows; an operator of A and C must not read either.
        tables = fs2._Tables()
        extra = [{'vehicleId': 'VEH-GHOST', 'latestTs': Decimal(9_999_999_999)}]
        with_latest(tables, _LatestTable(latest_rows(tables.safety.items, extra=extra)))
        ids, _, t = page(fs2.OPERATOR_AC, tables)
        self.assertEqual(set(ids), {'E-A', 'E-MRDN'})
        self.assertTrue(set(queried_vehicles(t)) <= {'VEH-A-1', 'VEH-MRDN-0099'})

    def test_held_fleet_narrowing_still_applies(self):
        tables = with_latest(fs2._Tables(), _LatestTable(latest_rows(fs2.SAFETY)))
        ids, _, t = page(fs2.OPERATOR_AC, tables, {'fleetId': 'FLEET-C'})
        self.assertEqual((ids, queried_vehicles(t)), (['E-MRDN'], ['VEH-MRDN-0099']))

    def test_no_fleets_reads_nothing_not_even_the_latest_table(self):
        tables = with_latest(fs2._Tables(), _LatestTable(latest_rows(fs2.SAFETY)))
        ids, _, t = page(fs2.NO_FLEETS, tables)
        self.assertEqual(ids, [])
        t.latest.scan.assert_not_called()
        t.safety.query.assert_not_called()

    def test_admin_path_does_not_read_the_latest_table(self):
        tables = with_latest(fs2._Tables(), _LatestTable(latest_rows(fs2.SAFETY)))
        page(fs2.ADMIN, tables)
        tables.latest.scan.assert_not_called()

    def test_the_stats_log_line_carries_counts_only(self):
        # Security review cycle 1 suggestion 5: no vehicle ids or timestamps.
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            page(fs2.OPERATOR_AC, with_latest(fs2._Tables(), _LatestTable(latest_rows(fs2.SAFETY))))
        lines = [l for l in out.getvalue().splitlines() if l.startswith('safety-alerts scoped read: ')]
        self.assertEqual(len(lines), 1)
        stats = json.loads(lines[0][len('safety-alerts scoped read: '):])
        self.assertEqual(set(stats), {'mode', 'vehicles', 'hinted', 'queried', 'calls'})
        self.assertEqual(stats['mode'], 'latest')
        self.assertTrue(all(isinstance(stats[k], int) for k in ('vehicles', 'hinted', 'queried', 'calls')))

    # ── Safe fallback ────────────────────────────────────────────────────────

    def _fallback_case(self, latest):
        tables = with_latest(fs2._Tables(), latest)
        ids, _, t = page(fs2.OPERATOR_AC, tables)
        self.assertEqual(set(ids), {'E-A', 'E-MRDN'})
        # The per-vehicle loop: every vehicle queried, in id order.
        self.assertEqual(queried_vehicles(t), ['VEH-A-1', 'VEH-MRDN-0099'])

    def test_no_marker_falls_back_to_the_per_vehicle_loop(self):
        # A partial table (one vehicle missing, as before a backfill) must not be
        # trusted: without the marker the vehicle missing from it is still read.
        rows = [r for r in latest_rows(fs2.SAFETY, marker=False) if r['vehicleId'] != 'VEH-A-1']
        self._fallback_case(_LatestTable(rows))

    def test_unreadable_table_falls_back(self):
        for error in (RuntimeError('ResourceNotFoundException'), ValueError('AccessDenied')):
            with self.subTest(error=error):
                self._fallback_case(_LatestTable(latest_rows(fs2.SAFETY), error=error))

    def test_unexpected_scan_shape_falls_back(self):
        latest = _LatestTable([])
        latest.scan = MagicMock(return_value=MagicMock())
        self._fallback_case(latest)

    def test_too_many_scan_pages_falls_back(self):
        # A latest-event table needing more than MAX_LATEST_PAGES pages is not
        # used (and not scanned further): one page holds ~20,000 vehicles.
        rows = latest_rows(fs2.SAFETY, marker=False)
        rows = rows + [{'vehicleId': f'VEH-PAD-{i}', 'latestTs': Decimal(1)}
                       for i in range(sas.MAX_LATEST_PAGES - len(rows))]
        within = rows[:sas.MAX_LATEST_PAGES - 1] + [{'vehicleId': sas.LATEST_MARKER}]
        latest = _LatestTable(within, page_size=1)
        ids, _, t = page(fs2.OPERATOR_AC, with_latest(fs2._Tables(), latest))
        self.assertEqual(latest.scan.call_count, sas.MAX_LATEST_PAGES)
        self.assertNotIn('VEH-PAD-0', queried_vehicles(t))
        beyond = _LatestTable(rows + [{'vehicleId': sas.LATEST_MARKER}], page_size=1)
        self._fallback_case(beyond)
        self.assertEqual(beyond.scan.call_count, sas.MAX_LATEST_PAGES)

    # ── Values in the latest-event table ─────────────────────────────────────

    def test_a_latest_value_above_the_vehicles_newest_event_is_harmless(self):
        # Events deleted (TTL) or re-keyed after the row was raised.
        extra_high = [{'vehicleId': 'VEH-A-1', 'latestTs': Decimal(3_000_000_000_000)}]
        rows = [r for r in latest_rows(fs2.SAFETY) if r['vehicleId'] != 'VEH-A-1'] + extra_high
        ids = page(fs2.OPERATOR_AC, with_latest(fs2._Tables(), _LatestTable(rows)))[0]
        self.assertEqual(set(ids), {'E-A', 'E-MRDN'})

    def test_a_malformed_latest_value_means_query_the_vehicle(self):
        for bad in ('2000000000', None, True, {'N': '1'}):
            with self.subTest(bad=bad):
                rows = [r for r in latest_rows(fs2.SAFETY) if r['vehicleId'] != 'VEH-A-1']
                rows.append({'vehicleId': 'VEH-A-1', 'latestTs': bad})
                ids, _, t = page(fs2.OPERATOR_AC, with_latest(fs2._Tables(), _LatestTable(rows)))
                self.assertEqual(set(ids), {'E-A', 'E-MRDN'})
                self.assertIn('VEH-A-1', queried_vehicles(t))


class TestReadPageDirect(unittest.TestCase):
    """The module's merge on its own, without the route around it."""

    def test_matches_the_per_vehicle_loop_across_the_window_boundary(self):
        # Review cycle 1 W3: the route's threshold sits below every test timestamp,
        # so the window skip was never exercised at its edge. Here thresholds fall
        # inside the timestamp range, and latestTs is often above the true newest
        # event (the state TTL deletes and re-VINs leave behind).
        for seed in range(2000):
            rng = random.Random(seed)
            vids = [f'VEH-W{i}' for i in range(rng.randint(1, 8))]
            items = [{'eventId': f'E{n}', 'vehicleId': rng.choice(vids), 'timestamp': Decimal(rng.randint(0, 40))}
                     for n in range(rng.randint(0, 40))]
            newest = {}
            for e in items:
                newest[e['vehicleId']] = max(newest.get(e['vehicleId'], e['timestamp']), e['timestamp'])
            latest = {v: ts + (rng.randint(1, 15) if rng.random() < 0.4 else 0) for v, ts in newest.items()}
            for v in vids:
                if v not in latest and rng.random() < 0.2:
                    latest[v] = Decimal(rng.randint(0, 40))  # row with no events behind it
            scope = set(rng.sample(vids, rng.randint(1, len(vids))))
            start, limit, threshold = rng.randint(0, 6), rng.randint(1, 5), rng.randint(0, 45)
            table = _IndexedSafety(items, page_size=rng.randint(1, 4))
            want = sas.read_page(table, scope, start, limit, threshold, latest=None)[:2]
            got = sas.read_page(table, scope, start, limit, threshold, latest=latest)[:2]
            with self.subTest(seed=seed):
                self.assertEqual(([r['eventId'] for r in got[0]], got[1]),
                                 ([r['eventId'] for r in want[0]], want[1]))

    def test_stop_rule_is_strict(self):
        # After VEH-Z the page plus one is full and its oldest needed row is at
        # 5, which equals VEH-M's newest. Rows at equal timestamps sort by vehicle
        # id, so VEH-M's row belongs on the page: stopping at "oldest needed >=
        # next vehicle's newest" would drop it.
        events = _IndexedSafety([
            {'eventId': 'Z9', 'vehicleId': 'VEH-Z', 'timestamp': 9},
            {'eventId': 'Z5a', 'vehicleId': 'VEH-Z', 'timestamp': 5},
            {'eventId': 'Z5b', 'vehicleId': 'VEH-Z', 'timestamp': 5},
            {'eventId': 'M5', 'vehicleId': 'VEH-M', 'timestamp': 5},
        ])
        latest = {'VEH-Z': Decimal(9), 'VEH-M': Decimal(5)}
        rows, has_next, stats = sas.read_page(events, {'VEH-Z', 'VEH-M'}, start=0, limit=2,
                                              threshold=0, latest=latest)
        self.assertEqual(([r['eventId'] for r in rows], has_next), (['Z9', 'M5'], True))
        self.assertEqual(stats['queried'], 2)

    def test_stops_once_the_next_vehicle_cannot_reach_the_page(self):
        events = _IndexedSafety([
            {'eventId': 'Z9', 'vehicleId': 'VEH-Z', 'timestamp': 9},
            {'eventId': 'Z8', 'vehicleId': 'VEH-Z', 'timestamp': 8},
            {'eventId': 'Z7', 'vehicleId': 'VEH-Z', 'timestamp': 7},
            {'eventId': 'M5', 'vehicleId': 'VEH-M', 'timestamp': 5},
        ])
        latest = {'VEH-Z': Decimal(9), 'VEH-M': Decimal(5)}
        rows, has_next, stats = sas.read_page(events, {'VEH-Z', 'VEH-M'}, start=0, limit=2,
                                              threshold=0, latest=latest)
        self.assertEqual(([r['eventId'] for r in rows], has_next), (['Z9', 'Z8'], True))
        self.assertEqual(stats['queried'], 1)

    def test_next_page_known_when_the_extra_row_is_on_an_unread_vehicle(self):
        # Mutation R3: stopping once only the page itself is full (not page + 1)
        # keeps the page right but loses VEH-M's row, the only proof of a next page.
        events = _IndexedSafety([
            {'eventId': 'Z9', 'vehicleId': 'VEH-Z', 'timestamp': 9},
            {'eventId': 'Z8', 'vehicleId': 'VEH-Z', 'timestamp': 8},
            {'eventId': 'M5', 'vehicleId': 'VEH-M', 'timestamp': 5},
        ])
        latest = {'VEH-Z': Decimal(9), 'VEH-M': Decimal(5)}
        rows, has_next, stats = sas.read_page(events, {'VEH-Z', 'VEH-M'}, start=0, limit=2,
                                              threshold=0, latest=latest)
        self.assertEqual(([r['eventId'] for r in rows], has_next), (['Z9', 'Z8'], True))
        self.assertEqual(stats['queried'], 2)

    def test_stats_describe_the_read(self):
        events = _IndexedSafety([{'eventId': 'X1', 'vehicleId': 'VEH-X', 'timestamp': 5}])
        _, _, stats = sas.read_page(events, {'VEH-X', 'VEH-Z'}, start=0, limit=5, threshold=0,
                                    latest={'VEH-X': Decimal(5)})
        self.assertEqual(stats, {'mode': 'latest', 'vehicles': 2, 'hinted': 1, 'queried': 1, 'calls': 1})
        _, _, stats = sas.read_page(events, {'VEH-X', 'VEH-Z'}, start=0, limit=5, threshold=0, latest=None)
        self.assertEqual(stats, {'mode': 'per-vehicle', 'vehicles': 2, 'hinted': 0, 'queried': 2, 'calls': 2})


if __name__ == '__main__':
    unittest.main()
