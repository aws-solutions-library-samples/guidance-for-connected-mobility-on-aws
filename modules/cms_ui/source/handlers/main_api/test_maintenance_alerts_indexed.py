"""Maintenance-alert lists read through indexes, newest first.

issues/2026-10-05-fleet-alert-routes-scan (Fleet health PRD, Must Have 1)

  GET /api/v1/maintenance-alerts                  fleet-wide
  GET /api/v1/vehicles/{id}/maintenance-alerts    one vehicle

Both scanned the whole alerts table. Now: per vehicle, ``vehicleId-timestamp-index``;
fleet-wide for an unscoped caller with no fleet, ``severity-timestamp-index`` (one
partition per severity); scoped callers and a named fleet, the per-vehicle index for
each of the fleet's vehicles. Every test asserts the alerts table was never scanned.

The fake is ``test_fleet_scope_second_pass._FakeTable`` (imported as a module, so its
tests are not collected twice). Its index query is DynamoDB-shaped: sparse index,
``Limit`` before ``FilterExpression``, ``Select=COUNT``, paging, ties on timestamp in
the order opposite to the one the reader merges in.
"""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import MagicMock, patch

import test_fleet_scope_second_pass as fs2

index = fs2.index
import maintenance_alerts_read as mar  # noqa: E402

VEHICLES = [
    {'vehicleId': 'VEH-A-1', 'fleetId': 'FLEET-A'},
    {'vehicleId': 'VEH-A-2', 'fleetId': 'FLEET-A'},
    {'vehicleId': 'VEH-C-1', 'fleetId': 'FLEET-C'},
    {'vehicleId': 'VEH-B-1', 'fleetId': 'FLEET-B'},
]


def _a(aid, vid, ts, sev='MEDIUM', status='OPEN'):
    return {'alertId': aid, 'vehicleId': vid, 'timestamp': ts, 'severity': sev, 'status': status}


# Ties on timestamp across vehicles, across severities and inside one partition (500
# appears five times), so page boundaries fall inside tie groups.
ALERTS = [
    _a('A1-1', 'VEH-A-1', 900, 'CRITICAL'),
    _a('A1-2', 'VEH-A-1', 500, 'MEDIUM'),
    _a('A1-3', 'VEH-A-1', 500, 'MEDIUM', 'SCHEDULED'),
    _a('A1-4', 'VEH-A-1', 300, 'LOW'),
    _a('A1-5', 'VEH-A-1', 100, 'HIGH'),
    _a('A2-1', 'VEH-A-2', 800, 'HIGH'),
    _a('A2-2', 'VEH-A-2', 500, 'MEDIUM'),
    _a('A2-3', 'VEH-A-2', 500, 'CRITICAL'),
    _a('A2-4', 'VEH-A-2', 50, 'MEDIUM'),
    _a('C1-1', 'VEH-C-1', 700, 'LOW'),
    _a('C1-2', 'VEH-C-1', 500, 'MEDIUM'),
    _a('B1-1', 'VEH-B-1', 950, 'CRITICAL'),
    _a('B1-2', 'VEH-B-1', 400, 'MEDIUM', 'COMPLETED'),
]
# Not in either index (sparse): no timestamp; a severity outside the four.
UNINDEXED = [
    {'alertId': 'X-NOTS', 'vehicleId': 'VEH-A-1', 'severity': 'LOW', 'status': 'OPEN'},
    _a('X-SEV', 'VEH-B-1', 990, 'URGENT'),
]


def _order(rows):
    return [r['alertId'] for r in sorted(rows, key=lambda r: (r['timestamp'], r['alertId']), reverse=True)]


def _rows(**match):
    return [r for r in ALERTS if all(r.get(k) == v for k, v in match.items())]


class _Tables(fs2._Tables):
    def __init__(self, page_size=1000, alerts=None):
        super().__init__(page_size)
        self.vehicles = fs2._FakeTable(VEHICLES, 'vehicleId', page_size)
        self.maint = fs2._FakeTable(list(alerts if alerts is not None else ALERTS + UNINDEXED),
                                    'alertId', page_size)
        self._by_name[fs2.ENV['VEHICLES_TABLE_NAME']] = self.vehicles
        self._by_name[fs2.ENV['MAINTENANCE_ALERTS_TABLE_NAME']] = self.maint


def _get(path, claims, qs=None, tables=None):
    tables = tables or _Tables()
    status, body, t = fs2._call('GET', path, claims, qs=qs, tables=tables)
    t.maint.scan.assert_not_called()
    return status, body, t


FLEET = '/api/v1/maintenance-alerts'


def _walk(path, claims, limit, qs=None, page_size=1000):
    """Every page until hasNextPage is false; returns (ids in order, totals seen)."""
    ids, totals, page = [], set(), 1
    while True:
        status, body, _ = _get(path, claims, dict(qs or {}, page=str(page), limit=str(limit)),
                               _Tables(page_size))
        assert status == 200, body
        ids.extend(a['alertId'] for a in body['alerts'])
        totals.add(body['total'])
        if not body.get('hasNextPage', page * limit < body['total']):
            return ids, totals
        page += 1
        assert page < 100


class TestPerVehicle(unittest.TestCase):
    def path(self, vid='VEH-A-1'):
        return f'/api/v1/vehicles/{vid}/maintenance-alerts'

    def test_newest_first_through_the_vehicle_index(self):
        status, body, t = _get(self.path(), fs2.ADMIN)
        self.assertEqual(status, 200, body)
        self.assertEqual([a['alertId'] for a in body['alerts']], _order(_rows(vehicleId='VEH-A-1')))
        self.assertEqual(body['total'], 5)  # X-NOTS has no timestamp: not in the index
        self.assertEqual({c.kwargs['IndexName'] for c in t.maint.query.call_args_list},
                         {'vehicleId-timestamp-index'})

    def test_pages_are_contiguous_across_a_tie(self):
        for page_size in (1000, 1):
            with self.subTest(page_size=page_size):
                ids, totals = [], set()
                for page in (1, 2, 3):
                    _, body, _ = _get(self.path(), fs2.ADMIN, {'page': str(page), 'limit': '2'},
                                      _Tables(page_size))
                    ids += [a['alertId'] for a in body['alerts']]
                    totals.add(body['total'])
                self.assertEqual(ids, _order(_rows(vehicleId='VEH-A-1')))
                self.assertEqual(totals, {5})

    def test_operator_reads_own_vehicle_only(self):
        status, body, _ = _get(self.path('VEH-A-2'), fs2.OPERATOR_A)
        self.assertEqual(status, 200)
        self.assertEqual({a['vehicleId'] for a in body['alerts']}, {'VEH-A-2'})
        status, _, t = _get(self.path('VEH-B-1'), fs2.OPERATOR_A)
        self.assertEqual(status, 403)
        t.maint.query.assert_not_called()

    def test_bad_paging_is_400(self):
        for qs in ({'page': '0'}, {'page': 'x'}, {'limit': 'abc'}, {'page': '600', 'limit': '20'}):
            with self.subTest(qs=qs):
                status, _, t = _get(self.path(), fs2.ADMIN, qs)
                self.assertEqual(status, 400)
                t.maint.query.assert_not_called()


class TestFleetWideUnscoped(unittest.TestCase):
    def test_admin_reads_every_severity_partition_newest_first(self):
        status, body, t = _get(FLEET, fs2.ADMIN, {'limit': '100'})
        self.assertEqual(status, 200, body)
        self.assertEqual([a['alertId'] for a in body['alerts']], _order(ALERTS))
        self.assertEqual(body['total'], len(ALERTS))
        used = {(c.kwargs['IndexName'], c.kwargs['ExpressionAttributeValues'][':pk'])
                for c in t.maint.query.call_args_list}
        self.assertEqual(used, {('severity-timestamp-index', s) for s in mar.SEVERITIES})

    def test_walking_every_page_returns_each_alert_once(self):
        for limit, page_size in ((1, 1000), (2, 1), (3, 2), (5, 1000)):
            with self.subTest(limit=limit, page_size=page_size):
                ids, totals = _walk(FLEET, fs2.ADMIN, limit, page_size=page_size)
                self.assertEqual(ids, _order(ALERTS))
                self.assertEqual(totals, {len(ALERTS)})

    def test_viewer_is_unscoped_too(self):
        _, body, _ = _get(FLEET, fs2.VIEWER, {'limit': '100'})
        self.assertEqual(body['total'], len(ALERTS))

    def test_severity_reads_one_partition(self):
        status, body, t = _get(FLEET, fs2.ADMIN, {'severity': 'CRITICAL', 'limit': '100'})
        self.assertEqual(status, 200)
        self.assertEqual([a['alertId'] for a in body['alerts']], _order(_rows(severity='CRITICAL')))
        self.assertEqual(body['total'], 3)
        self.assertEqual({c.kwargs['ExpressionAttributeValues'][':pk'] for c in t.maint.query.call_args_list},
                         {'CRITICAL'})

    def test_status_filter_follows_pages_past_filtered_out_rows(self):
        # Limit is applied before the filter, so a page of the index can hold no
        # SCHEDULED row at all; the reader must keep reading.
        for page_size in (1000, 1):
            with self.subTest(page_size=page_size):
                _, body, _ = _get(FLEET, fs2.ADMIN, {'status': 'SCHEDULED'}, _Tables(page_size))
                self.assertEqual([a['alertId'] for a in body['alerts']], ['A1-3'])
                self.assertEqual(body['total'], 1)

    def test_admin_naming_a_fleet_reads_its_vehicles(self):
        _, body, t = _get(FLEET, fs2.ADMIN, {'fleetId': 'FLEET-A', 'limit': '100'})
        self.assertEqual([a['alertId'] for a in body['alerts']],
                         _order(_rows(vehicleId='VEH-A-1') + _rows(vehicleId='VEH-A-2')))
        self.assertEqual({c.kwargs['IndexName'] for c in t.maint.query.call_args_list},
                         {'vehicleId-timestamp-index'})

    def test_time_range_matches_stored_milliseconds(self):
        # Rows store epoch milliseconds (all 9,270 staging rows, 2026-10-05). A bound
        # in milliseconds is used as is; one of 10 digits or fewer is seconds. The
        # old route divided milliseconds by 1000 and matched nothing (review S4).
        base = 1_781_000_000_000
        rows = [_a(f'T-{k}', 'VEH-A-1', base + k * 60_000) for k in range(10)]
        lo_ms, hi_ms = base + 2 * 60_000, base + 5 * 60_000
        want = _order([r for r in rows if lo_ms <= r['timestamp'] <= hi_ms])
        self.assertEqual(len(want), 4)
        for qs in ({'startTime': str(lo_ms), 'endTime': str(hi_ms)},
                   {'startTime': str(lo_ms // 1000), 'endTime': str(hi_ms // 1000)}):
            with self.subTest(qs=qs):
                _, body, t = _get(FLEET, fs2.ADMIN, dict(qs, limit='100'), _Tables(alerts=rows))
                self.assertEqual([a['alertId'] for a in body['alerts']], want)
                self.assertEqual(body['total'], 4)
                self.assertTrue(all('#ts BETWEEN :lo AND :hi' in c.kwargs['KeyConditionExpression']
                                    for c in t.maint.query.call_args_list))

    def test_bad_parameters_are_400_before_any_read(self):
        for qs in ({'severity': 'critical'}, {'severity': 'URGENT'}, {'status': 'OPEN; x'},
                   {'startTime': 'a', 'endTime': '1'}, {'startTime': '9', 'endTime': '1'},
                   {'page': '-1'}, {'page': '101', 'limit': '100'}):
            with self.subTest(qs=qs):
                status, _, t = _get(FLEET, fs2.ADMIN, qs)
                self.assertEqual(status, 400)
                t.maint.query.assert_not_called()

    def test_pages_past_the_depth_cap_are_not_advertised(self):
        # Review S5: page * limit above MAX_DEPTH is a 400, so totalPages and
        # hasNextPage stop at the last reachable page; total stays exact.
        rows = [_a(f'D-{i:05d}', 'VEH-A-1', 1_000 + i) for i in range(mar.MAX_DEPTH + 25)]
        _, body, _ = _get(FLEET, fs2.ADMIN, {'page': str(mar.MAX_DEPTH // 100), 'limit': '100'},
                          _Tables(alerts=rows))
        self.assertEqual(body['total'], mar.MAX_DEPTH + 25)
        self.assertEqual(body['totalPages'], mar.MAX_DEPTH // 100)
        self.assertFalse(body['hasNextPage'])
        self.assertEqual(len(body['alerts']), 100)

    def test_a_mock_shaped_response_fails_instead_of_looping(self):
        t = _Tables()
        t.maint.query = MagicMock(return_value=MagicMock())
        status, _, _ = _get(FLEET, fs2.ADMIN, tables=t)
        self.assertEqual(status, 500)


class TestFleetWideScoped(unittest.TestCase):
    def test_operator_sees_only_their_vehicles_newest_first(self):
        status, body, t = _get(FLEET, fs2.OPERATOR_A, {'limit': '100'})
        self.assertEqual(status, 200, body)
        own = _rows(vehicleId='VEH-A-1') + _rows(vehicleId='VEH-A-2')
        self.assertEqual([a['alertId'] for a in body['alerts']], _order(own))
        self.assertEqual(body['total'], len(own))
        queried = {c.kwargs['ExpressionAttributeValues'][':pk'] for c in t.maint.query.call_args_list}
        self.assertEqual(queried, {'VEH-A-1', 'VEH-A-2'})

    def test_operator_walk_across_ties(self):
        own = _rows(vehicleId='VEH-A-1') + _rows(vehicleId='VEH-A-2') + _rows(vehicleId='VEH-C-1')
        for limit, page_size in ((1, 1000), (2, 1), (4, 3)):
            with self.subTest(limit=limit, page_size=page_size):
                ids, totals = _walk(FLEET, fs2.OPERATOR_AC, limit, page_size=page_size)
                self.assertEqual(ids, _order(own))
                self.assertEqual(totals, {len(own)})

    def test_operator_severity_and_status_are_filters(self):
        _, body, _ = _get(FLEET, fs2.OPERATOR_A, {'severity': 'MEDIUM', 'status': 'OPEN', 'limit': '100'})
        self.assertEqual([a['alertId'] for a in body['alerts']],
                         _order([r for r in _rows(severity='MEDIUM', status='OPEN')
                                 if r['vehicleId'] in ('VEH-A-1', 'VEH-A-2')]))

    def test_operator_naming_another_fleet_is_denied_before_any_read(self):
        status, _, t = _get(FLEET, fs2.OPERATOR_A, {'fleetId': 'FLEET-B'})
        self.assertEqual(status, 403)
        t.maint.query.assert_not_called()

    def test_operator_with_no_fleets_reads_nothing(self):
        status, body, t = _get(FLEET, fs2.NO_FLEETS)
        self.assertEqual((status, body['alerts'], body['total']), (200, [], 0))
        t.maint.query.assert_not_called()


class TestReader(unittest.TestCase):
    """The page arithmetic on its own, against the same fake."""

    def test_a_seconds_end_bound_covers_its_whole_second(self):
        # Review cycle 2, S4: `* 1000` alone dropped rows at s*1000+1 .. s*1000+999.
        self.assertEqual(mar.parse_time_range('1791201992', '1791201992'),
                         (1791201992000, 1791201992999))
        self.assertEqual(mar.parse_time_range('1791201992000', '1791201992500'),
                         (1791201992000, 1791201992500))

    def test_page_past_the_end_is_empty_with_the_total(self):
        t = fs2._FakeTable(ALERTS, 'alertId')
        items, total = mar.newest_first_page(t, mar.severity_partitions(), page=10, limit=5)
        self.assertEqual((items, total), ([], len(ALERTS)))

    def test_no_partitions_reads_nothing(self):
        t = fs2._FakeTable(ALERTS, 'alertId')
        self.assertEqual(mar.newest_first_page(t, [], 1, 20), ([], 0))
        t.query.assert_not_called()

    def test_non_dynamodb_responses_raise_in_the_page_read(self):
        # The count check alone would turn a MagicMock client into a 500 at the
        # route; the page read must refuse it too, and refuse a bad cursor.
        t = MagicMock()
        t.query.return_value = MagicMock()
        with self.assertRaises(TypeError):
            mar._partition_top(t, mar.vehicle_partitions(['VEH-A-1'])[0], 5, None, {})
        t.query.return_value = {'Items': [], 'LastEvaluatedKey': 'not-a-key'}
        with self.assertRaises(TypeError):
            mar._partition_top(t, mar.vehicle_partitions(['VEH-A-1'])[0], 5, None, {})
        t.query.return_value = {'Count': True}
        with self.assertRaises(TypeError):
            mar._partition_count(t, mar.vehicle_partitions(['VEH-A-1'])[0], None, {})

    def test_page_read_is_bounded_by_the_page(self):
        # Review W2: page 1 of 5 from a 1,000-row partition reads about 6 rows, not
        # the partition (a mutant reading oldest first, then sorting, gave the same
        # page at full cost).
        rows = [_a(f'B-{i:04d}', 'VEH-A-1', 1_000 + i) for i in range(1000)]
        t = fs2._FakeTable(rows, 'alertId')
        items, total = mar.newest_first_page(t, mar.vehicle_partitions(['VEH-A-1']), 1, 5)
        self.assertEqual([a['alertId'] for a in items], _order(rows)[:5])
        self.assertEqual(total, 1000)
        read = sum(len(c_result.get('Items', [])) for c_result in
                   (fs2._FakeTable._query_pk(t, **c.kwargs) for c in t.query.call_args_list
                    if c.kwargs.get('Select') != 'COUNT'))
        self.assertLessEqual(read, 6)

    def test_a_filter_reads_full_pages(self):
        # Review S3: Limit applies before the filter, so a filtered read uses full
        # pages instead of need + 1 rows per call.
        rows = [_a(f'F-{i:04d}', 'VEH-A-1', 1_000 + i, status='OPEN') for i in range(3000)]
        rows.append(_a('F-RARE', 'VEH-A-1', 10, status='SCHEDULED'))
        t = fs2._FakeTable(rows, 'alertId')
        items, total = mar.newest_first_page(t, mar.vehicle_partitions(['VEH-A-1']), 1, 20,
                                             filters={'status': 'SCHEDULED'})
        self.assertEqual(([a['alertId'] for a in items], total), (['F-RARE'], 1))
        page_reads = [c for c in t.query.call_args_list if c.kwargs.get('Select') != 'COUNT']
        self.assertLessEqual(len(page_reads), 4)

    def test_long_tie_is_read_whole(self):
        tied = [_a(f'T-{i:02d}', 'VEH-A-1', 500) for i in range(40)]
        for page_size in (1000, 3):
            with self.subTest(page_size=page_size):
                t = fs2._FakeTable(tied, 'alertId', page_size)
                got = []
                for page in range(1, 9):
                    items, _ = mar.newest_first_page(t, mar.vehicle_partitions(['VEH-A-1']), page, 5)
                    got += [a['alertId'] for a in items]
                self.assertEqual(got, _order(tied))


if __name__ == '__main__':
    unittest.main()
