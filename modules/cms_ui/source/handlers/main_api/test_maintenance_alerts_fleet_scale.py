"""Maintenance-alert list and stats at fleet scale: the per-vehicle summary table.

issues/2026-10-05-maintenance-alerts-fleet-scale (backlog row `Alert list at fleet scale`,
gate for CMS to ADP stage 1 task 6.1)

With the summary table complete (its `#backfill` marker row present):
  * a scoped list queries vehicles newest `latestTs` first and stops early, and returns
    exactly the page the per-vehicle loop returns;
  * `total` and `/stats` are sums of the caller's counters: no COUNT query, no scan;
  * only the caller's vehicles are queried or summed.
Without the marker, on a read error, or on a malformed counter, every route answers as
before (COUNT queries, and the scan for /stats).

Summary rows are built here with the stream updater's own `counter_name`, so the reader
and the writer can't drift apart unnoticed.
"""

from __future__ import annotations

import importlib.util
import json
import os
import random
import unittest
from decimal import Decimal
from unittest.mock import MagicMock

import test_fleet_scope_second_pass as fs2
import test_maintenance_alerts_indexed as mai

import maintenance_alerts_read as mar  # noqa: E402

_UPDATER = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    '../../../../../services/data_processing/lambda/maintenance_alerts_latest/handler.py'))
_spec = importlib.util.spec_from_file_location('maintenance_alerts_latest_updater', _UPDATER)
upd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(upd)

SUMMARY_NAME = fs2.ENV['MAINTENANCE_ALERTS_TABLE_NAME'] + '-latest'
FLEET = '/api/v1/maintenance-alerts'
STATS = '/api/v1/maintenance-alerts/stats'


def _indexed(a):
    ts = a.get('timestamp')
    return (isinstance(a.get('vehicleId'), str) and isinstance(ts, (int, float))
            and not isinstance(ts, bool))


def summary_rows(alerts, marker=True):
    """What the updater + backfill leave in the summary table for these alerts."""
    rows = {}
    for a in alerts:
        if not _indexed(a):
            continue
        row = rows.setdefault(a['vehicleId'], {'vehicleId': a['vehicleId'], 'latestTs': Decimal(a['timestamp'])})
        row['latestTs'] = max(row['latestTs'], Decimal(a['timestamp']))
        ck = upd.counter_name(a.get('severity'), a.get('status'))
        row[ck] = row.get(ck, Decimal(0)) + 1
    return list(rows.values()) + ([{'vehicleId': mar.SUMMARY_MARKER}] if marker else [])


class _Tables(mai._Tables):
    def __init__(self, page_size=1000, alerts=None, summary=None, vehicles=None):
        super().__init__(page_size, alerts)
        if vehicles is not None:
            self.vehicles = fs2._FakeTable(vehicles, 'vehicleId', page_size)
            self._by_name[fs2.ENV['VEHICLES_TABLE_NAME']] = self.vehicles
        alerts_now = self.maint.items
        self.summary = fs2._FakeTable(summary_rows(alerts_now) if summary is None else summary,
                                      'vehicleId', page_size)
        self._by_name[SUMMARY_NAME] = self.summary


def _counts(t):
    return [c for c in t.maint.query.call_args_list if c.kwargs.get('Select') == 'COUNT']


def _get(path, claims, qs=None, tables=None):
    tables = tables or _Tables()
    status, body, t = fs2._call('GET', path, claims, qs=qs, tables=tables)
    t.maint.scan.assert_not_called()
    return status, body, t


def _fallback_tables(**kw):
    t = _Tables(**kw)
    t._by_name.pop(SUMMARY_NAME)  # no summary table: today's reads
    return t


class TestScopedList(unittest.TestCase):
    def test_same_pages_and_total_as_without_the_summary_and_no_count_query(self):
        for claims in (fs2.OPERATOR_A, fs2.OPERATOR_AC):
            for limit in (1, 2, 3, 5, 20):
                page = 1
                while True:
                    qs = {'page': str(page), 'limit': str(limit)}
                    s1, fast, t = _get(FLEET, claims, qs)
                    s2, slow, _ = fs2._call('GET', FLEET, claims, qs=qs, tables=_fallback_tables())
                    self.assertEqual((s1, s2), (200, 200), (fast, slow))
                    self.assertEqual([a['alertId'] for a in fast['alerts']],
                                     [a['alertId'] for a in slow['alerts']], (claims, limit, page))
                    for k in ('total', 'totalPages', 'hasNextPage'):
                        self.assertEqual(fast[k], slow[k], (k, claims, limit, page))
                    self.assertEqual(_counts(t), [])
                    if not fast['hasNextPage']:
                        break
                    page += 1

    def test_filters_are_counted_from_the_counters(self):
        for qs in ({'severity': 'MEDIUM'}, {'status': 'SCHEDULED'},
                   {'severity': 'MEDIUM', 'status': 'OPEN'}, {'status': 'NOPE'}):
            _, fast, t = _get(FLEET, fs2.OPERATOR_AC, qs)
            _, slow, _ = fs2._call('GET', FLEET, fs2.OPERATOR_AC, qs=qs, tables=_fallback_tables())
            self.assertEqual(fast['total'], slow['total'], qs)
            self.assertEqual([a['alertId'] for a in fast['alerts']], [a['alertId'] for a in slow['alerts']])
            self.assertEqual(_counts(t), [])

    def test_a_filter_skips_vehicles_whose_counters_hold_no_match(self):
        """S3 (review cycle 1): with a filter and no range, vehicles with no matching row
        in their counters aren't queried; the page and total are unchanged."""
        qs = {'severity': 'LOW'}
        _, fast, t = _get(FLEET, fs2.OPERATOR_AC, qs)
        _, slow, _ = fs2._call('GET', FLEET, fs2.OPERATOR_AC, qs=qs, tables=_fallback_tables())
        self.assertEqual([a['alertId'] for a in fast['alerts']], [a['alertId'] for a in slow['alerts']])
        self.assertEqual(fast['total'], slow['total'])
        queried = {c.kwargs['ExpressionAttributeValues'][':pk'] for c in t.maint.query.call_args_list}
        self.assertEqual(queried, {'VEH-A-1', 'VEH-C-1'})  # VEH-A-2 has no LOW alert

    def test_only_the_callers_vehicles_are_queried_or_summed(self):
        # VEH-B-1 (FLEET-B) has the newest alert in the summary; operator A never reads it.
        _, body, t = _get(FLEET, fs2.OPERATOR_A, {'limit': '100'})
        queried = {c.kwargs['ExpressionAttributeValues'][':pk'] for c in t.maint.query.call_args_list}
        self.assertEqual(queried, {'VEH-A-1', 'VEH-A-2'})
        self.assertEqual(body['total'], len(mai._rows(vehicleId='VEH-A-1')) + len(mai._rows(vehicleId='VEH-A-2')))
        self.assertTrue(all(a['vehicleId'].startswith('VEH-A-') for a in body['alerts']))

    def test_admin_naming_a_fleet_uses_the_summary_for_that_fleet(self):
        _, fast, t = _get(FLEET, fs2.ADMIN, {'fleetId': 'FLEET-C'})
        _, slow, _ = fs2._call('GET', FLEET, fs2.ADMIN, qs={'fleetId': 'FLEET-C'}, tables=_fallback_tables())
        self.assertEqual(fast['total'], slow['total'])
        self.assertEqual(fast['total'], 2)
        self.assertEqual(_counts(t), [])

    def test_a_time_range_counts_with_queries_but_only_for_vehicles_that_can_hold_rows(self):
        # Millisecond timestamps (13 digits), as stored; the range is read as ms.
        scaled = [dict(a, timestamp=a['timestamp'] * 10**10) if _indexed(a) else a
                  for a in mai.ALERTS + mai.UNINDEXED]
        qs = {'startTime': str(450 * 10**10), 'endTime': str(850 * 10**10)}
        _, fast, t = _get(FLEET, fs2.OPERATOR_AC, qs, tables=_Tables(alerts=scaled))
        _, slow, _ = fs2._call('GET', FLEET, fs2.OPERATOR_AC, qs=qs, tables=_fallback_tables(alerts=scaled))
        self.assertEqual(fast['total'], slow['total'])
        self.assertGreater(fast['total'], 0)
        self.assertEqual([a['alertId'] for a in fast['alerts']], [a['alertId'] for a in slow['alerts']])
        self.assertTrue(_counts(t))
        # Every operator vehicle has an alert at or after 450: all are counted.
        self.assertEqual({c.kwargs['ExpressionAttributeValues'][':pk'] for c in _counts(t)},
                         {'VEH-A-1', 'VEH-A-2', 'VEH-C-1'})
        # A range after VEH-C-1's newest alert (700) skips it entirely.
        qs = {'startTime': str(750 * 10**10), 'endTime': str(990 * 10**10)}
        _, fast, t = _get(FLEET, fs2.OPERATOR_AC, qs, tables=_Tables(alerts=scaled))
        queried = {c.kwargs['ExpressionAttributeValues'][':pk'] for c in t.maint.query.call_args_list}
        self.assertNotIn('VEH-C-1', queried)
        self.assertEqual(fast['total'], 2)  # A1-1 (900), A2-1 (800)
        # W2 (review cycle 1): a range starting exactly at VEH-C-1's newest alert (700)
        # counts it; the route's own boundary check, not only the reader's.
        qs = {'startTime': str(700 * 10**10), 'endTime': str(700 * 10**10)}
        _, fast, t = _get(FLEET, fs2.OPERATOR_AC, qs, tables=_Tables(alerts=scaled))
        self.assertEqual(fast['total'], 1)
        self.assertEqual([a['alertId'] for a in fast['alerts']], ['C1-1'])
        self.assertIn('VEH-C-1', {c.kwargs['ExpressionAttributeValues'][':pk'] for c in _counts(t)})

    def test_no_fleets_reads_nothing_not_even_the_summary(self):
        status, body, t = _get(FLEET, fs2.NO_FLEETS)
        self.assertEqual((status, body['total'], body['alerts']), (200, 0, []))
        t.summary.scan.assert_not_called()
        t.maint.query.assert_not_called()


class TestUnscopedList(unittest.TestCase):
    def test_admin_total_from_counters_counts_only_the_four_severities(self):
        for qs in ({}, {'severity': 'CRITICAL'}, {'status': 'OPEN'}, {'limit': '3', 'page': '2'}):
            _, fast, t = _get(FLEET, fs2.ADMIN, qs)
            _, slow, _ = fs2._call('GET', FLEET, fs2.ADMIN, qs=qs, tables=_fallback_tables())
            self.assertEqual(fast['total'], slow['total'], qs)
            self.assertEqual([a['alertId'] for a in fast['alerts']], [a['alertId'] for a in slow['alerts']])
            self.assertEqual(_counts(t), [], qs)
        # X-SEV (severity URGENT) is in the summary but not in the severity index.
        _, body, _ = _get(FLEET, fs2.ADMIN)
        self.assertEqual(body['total'], len(mai.ALERTS))

    def test_a_ranged_admin_request_still_counts(self):
        qs = {'startTime': '0', 'endTime': '0'}  # seconds: 0..999 ms, every fixture row
        _, fast, t = _get(FLEET, fs2.ADMIN, qs)
        _, slow, _ = fs2._call('GET', FLEET, fs2.ADMIN, qs=qs, tables=_fallback_tables())
        self.assertEqual(fast['total'], slow['total'])
        self.assertGreater(fast['total'], 0)
        self.assertTrue(_counts(t))


class TestFallback(unittest.TestCase):
    def _same_as_today(self, tables):
        _, fast, t = _get(FLEET, fs2.OPERATOR_AC, {'limit': '3'}, tables)
        _, slow, _ = fs2._call('GET', FLEET, fs2.OPERATOR_AC, qs={'limit': '3'}, tables=_fallback_tables())
        self.assertEqual(fast, slow)
        self.assertTrue(_counts(t), 'expected the COUNT path')

    def test_without_the_marker(self):
        self._same_as_today(_Tables(summary=summary_rows(mai.ALERTS + mai.UNINDEXED, marker=False)))

    def test_on_a_scan_error(self):
        t = _Tables()
        t.summary.scan.side_effect = RuntimeError('boom')
        self._same_as_today(t)

    def test_on_a_non_dynamodb_response(self):
        t = _Tables()
        t.summary.scan.side_effect = None
        t.summary.scan.return_value = MagicMock()
        self._same_as_today(t)

    def test_on_a_negative_or_fractional_counter(self):
        for bad in (Decimal(-1), Decimal('1.5'), 'x', True):
            rows = summary_rows(mai.ALERTS + mai.UNINDEXED)
            rows[0]['c#LOW#OPEN'] = bad
            self._same_as_today(_Tables(summary=rows))

    def test_on_a_malformed_counter_name(self):
        rows = summary_rows(mai.ALERTS + mai.UNINDEXED)
        rows[0]['c#LOWOPEN'] = Decimal(1)
        self._same_as_today(_Tables(summary=rows))

    def test_past_the_page_cap(self):
        t = _Tables(page_size=1)
        t.summary.items = [{'vehicleId': f'V{i}', 'latestTs': Decimal(1)} for i in range(mar.MAX_SUMMARY_PAGES + 1)] \
            + summary_rows(mai.ALERTS + mai.UNINDEXED)
        self._same_as_today(t)


class TestStats(unittest.TestCase):
    def _both(self, claims):
        _, fast, t = _get(STATS, claims)
        _, slow, _ = fs2._call('GET', STATS, claims, tables=_fallback_tables())
        return fast, slow, t

    def test_from_counters_without_scanning_and_same_as_the_scan(self):
        # The scan counted X-NOTS (no timestamp), which no list can show; the counters
        # count what the lists show. Compare against the scan over indexed rows.
        indexed_only = [a for a in mai.ALERTS + mai.UNINDEXED if _indexed(a)]
        for claims in (fs2.ADMIN, fs2.VIEWER, fs2.OPERATOR_A, fs2.OPERATOR_AC):
            _, fast, t = _get(STATS, claims)
            _, slow, _ = fs2._call('GET', STATS, claims, tables=_fallback_tables(alerts=indexed_only))
            self.assertEqual(fast, slow, claims)
            t.maint.scan.assert_not_called()
            t.maint.query.assert_not_called()

    def test_operator_stats_cover_only_their_vehicles(self):
        _, body, _ = _get(STATS, fs2.OPERATOR_A)
        self.assertEqual(body['total'], len(mai._rows(vehicleId='VEH-A-1')) + len(mai._rows(vehicleId='VEH-A-2')))
        self.assertEqual(body['bySeverity'].get('URGENT'), None)  # VEH-B-1's

    def test_missing_values_report_as_unknown(self):
        alerts = mai.ALERTS + [{'alertId': 'N1', 'vehicleId': 'VEH-A-1', 'timestamp': 5}]
        _, body, _ = _get(STATS, fs2.ADMIN, tables=_Tables(alerts=alerts))
        self.assertEqual((body['bySeverity']['UNKNOWN'], body['byStatus']['UNKNOWN']), (1, 1))

    def test_no_fleets_reads_nothing(self):
        _, body, t = _get(STATS, fs2.NO_FLEETS)
        self.assertEqual(body['total'], 0)
        t.summary.scan.assert_not_called()
        t.maint.scan.assert_not_called()

    def test_falls_back_to_the_scan_without_the_marker(self):
        t = _Tables(summary=summary_rows(mai.ALERTS + mai.UNINDEXED, marker=False))
        status, body, t = fs2._call('GET', STATS, fs2.ADMIN, tables=t)
        self.assertEqual(status, 200)
        self.assertTrue(t.maint.scan.called)
        self.assertEqual(body['total'], len(mai.ALERTS + mai.UNINDEXED))


class TestLatestFirstPage(unittest.TestCase):
    """The reader against the per-vehicle loop on random data."""

    def test_equals_the_per_vehicle_loop_on_random_datasets(self):
        rng = random.Random(20261005)
        sevs = ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW')
        for trial in range(300):
            nveh = rng.randint(1, 12)
            vids = [f'V{i:02d}' for i in range(nveh)]
            alerts = []
            for i in range(rng.randint(0, 60)):
                alerts.append({'alertId': f'A{i:03d}', 'vehicleId': rng.choice(vids),
                               'timestamp': rng.choice((rng.randint(0, 40), rng.randint(0, 5) * 10)),
                               'severity': rng.choice(sevs), 'status': rng.choice(('OPEN', 'SCHEDULED'))})
            table = fs2._FakeTable(alerts, 'alertId', rng.choice((1, 2, 3, 1000)))
            table.tie_order = rng.choice(('asc', 'desc'))
            summary = mar.load_summary(fs2._FakeTable(summary_rows(alerts), 'vehicleId'))
            scope = set(rng.sample(vids, rng.randint(0, nveh)))
            limit, page = rng.randint(1, 7), rng.randint(1, 5)
            filters = rng.choice(({}, {'status': 'OPEN'}, {'severity': 'HIGH'}))
            time_range = rng.choice((None, (10, 30)))
            fast, _ = mar.latest_first_page(table, scope, summary, page, limit, time_range, filters)
            slow, total = mar.newest_first_page(table, mar.vehicle_partitions(scope), page, limit,
                                                time_range, filters)
            self.assertEqual([r['alertId'] for r in fast], [r['alertId'] for r in slow], trial)
            if time_range is None:
                self.assertEqual(mar.summary_total(summary, scope, severity=filters.get('severity'),
                                                   status=filters.get('status')), total, trial)

    def test_page_one_of_3000_vehicles_reads_at_most_limit_plus_ties(self):
        vehicles = [f'V{i:04d}' for i in range(3000)]
        alerts = [{'alertId': f'{v}-{j}', 'vehicleId': v, 'timestamp': i * 10 + j,
                   'severity': 'MEDIUM', 'status': 'OPEN'} for i, v in enumerate(vehicles) for j in range(3)]
        table = fs2._FakeTable(alerts, 'alertId')
        summary = mar.load_summary(fs2._FakeTable(summary_rows(alerts), 'vehicleId', 10_000))
        rows, stats = mar.latest_first_page(table, set(vehicles), summary, 1, 20)
        self.assertEqual([r['alertId'] for r in rows],
                         [r['alertId'] for r in sorted(alerts, key=lambda r: (r['timestamp'], r['alertId']), reverse=True)[:20]])
        self.assertLessEqual(stats['queried'], 21)
        _, stats5 = mar.latest_first_page(table, set(vehicles), summary, 5, 20)
        self.assertLessEqual(stats5['queried'], 101)
        self.assertEqual(mar.summary_total(summary, set(vehicles)), 9000)

    def test_an_unreadable_latest_is_queried_first(self):
        alerts = [{'alertId': 'X', 'vehicleId': 'V1', 'timestamp': 999, 'severity': 'LOW', 'status': 'OPEN'},
                  {'alertId': 'Y', 'vehicleId': 'V2', 'timestamp': 5, 'severity': 'LOW', 'status': 'OPEN'}]
        rows = summary_rows(alerts)
        rows[0]['latestTs'] = 'garbage'  # V1
        summary = mar.load_summary(fs2._FakeTable(rows, 'vehicleId'))
        out, stats = mar.latest_first_page(fs2._FakeTable(alerts, 'alertId'), {'V1', 'V2'}, summary, 1, 1)
        self.assertEqual([r['alertId'] for r in out], ['X'])
        self.assertEqual(stats['queried'], 1)

    def test_a_tie_at_the_boundary_keeps_reading(self):
        # V1 and V2 both have newest 50; the page of 1 is the larger alertId (V2's 'Z').
        alerts = [{'alertId': 'A', 'vehicleId': 'V1', 'timestamp': 50, 'severity': 'LOW', 'status': 'OPEN'},
                  {'alertId': 'Z', 'vehicleId': 'V2', 'timestamp': 50, 'severity': 'LOW', 'status': 'OPEN'}]
        summary = mar.load_summary(fs2._FakeTable(summary_rows(alerts), 'vehicleId'))
        out, stats = mar.latest_first_page(fs2._FakeTable(alerts, 'alertId'), {'V1', 'V2'}, summary, 1, 1)
        self.assertEqual([r['alertId'] for r in out], ['Z'])
        self.assertEqual(stats['queried'], 2)


class TestWriterParity(unittest.TestCase):
    def test_constants_match_the_updater(self):
        self.assertEqual((mar.SUMMARY_MARKER, mar.COUNTER_PREFIX, mar.OTHER),
                         (upd.SUMMARY_MARKER, upd.COUNTER_PREFIX, upd.OTHER))

    def test_every_name_the_updater_writes_parses_back(self):
        for sev in ('CRITICAL', 'medium', None, '', 'a b', 'X' * 40, 'due_soon'):
            for st in ('OPEN', 'overdue', None, 'x#y', ''):
                parsed = mar._counter(upd.counter_name(sev, st), Decimal(3))
                self.assertEqual(parsed, ((upd.bucket(sev), upd.bucket(st)), 3))

    def test_every_filter_value_names_its_own_counter(self):
        # parse_severity/parse_status accept exactly words; the updater buckets words as
        # themselves, so a filter can never fall into OTHER.
        for st in ('OPEN', 'due_soon', 'A' * 32):
            self.assertEqual(upd.bucket(mar.parse_status(st)), st)
        for sev in mar.SEVERITIES:
            self.assertEqual(upd.bucket(mar.parse_severity(sev)), sev)

    def test_summary_table_name(self):
        self.assertEqual(mar.summary_table_name('cms-x-storage-maintenance-alerts', env={}),
                         'cms-x-storage-maintenance-alerts-latest')


if __name__ == '__main__':
    unittest.main()
