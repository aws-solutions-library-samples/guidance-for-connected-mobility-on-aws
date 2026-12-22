"""GET /api/v1/safety-alerts: `limit`/`page` validation and the admin time window.

issues/2026-10-18-safety-alerts-time-range-and-severity (small-fixes batch):
  * a non-integer `limit` or `page` was a 500 (`int()` raised); now a 400 naming it
  * `page` is 1.._SAFETY_ALERTS_MAX_PAGE (1000); outside that is a 400
  * the unscoped (platform-admin) scan compared a SECONDS threshold against epoch-ms
    timestamps, so its `timeRange` matched every row; it now uses the scoped path's
    ms window, same parameter name and 7d default.
"""

from __future__ import annotations

import os
import sys
import time
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

import test_fleet_scope_second_pass as fs2  # noqa: E402  (stubs boto3, imports index)

PATH = '/api/v1/safety-alerts'
_NOW_MS = int(time.time() * 1000)
_D = 86_400_000

_EVENTS = [
    {'eventId': 'E-30MIN', 'vehicleId': 'VEH-A-1', 'timestamp': _NOW_MS - 30 * 60_000},
    {'eventId': 'E-2D', 'vehicleId': 'VEH-B-1', 'timestamp': _NOW_MS - 2 * _D},
    {'eventId': 'E-20D', 'vehicleId': 'VEH-A-1', 'timestamp': _NOW_MS - 20 * _D},
    {'eventId': 'E-60D', 'vehicleId': 'VEH-B-1', 'timestamp': _NOW_MS - 60 * _D},
]


def _tables():
    t = fs2._Tables()
    t.safety.items = [dict(e) for e in _EVENTS]
    return t


class TestLimitAndPageValidation(unittest.TestCase):

    def _status(self, claims, qs):
        status, body, t = fs2._call('GET', PATH, claims, qs=qs, tables=_tables())
        return status, body, t

    def test_bad_limit_is_400_naming_limit(self):
        for claims in (fs2.OPERATOR_A, fs2.ADMIN):
            for limit in ('abc', '1.5', ''):
                with self.subTest(claims=claims.get('cognito:groups'), limit=limit):
                    status, body, t = self._status(claims, {'limit': limit})
                    self.assertEqual(status, 400, body)
                    self.assertIn('limit', body['error'])
                    t.safety.query.assert_not_called()
                    t.safety.scan.assert_not_called()

    def test_bad_page_is_400_naming_page(self):
        for claims in (fs2.OPERATOR_A, fs2.ADMIN):
            for page in ('abc', '1.5', '-1', '0', '1001', str(10 ** 9)):
                with self.subTest(claims=claims.get('cognito:groups'), page=page):
                    status, body, t = self._status(claims, {'page': page})
                    self.assertEqual(status, 400, body)
                    self.assertIn('page', body['error'])
                    t.safety.query.assert_not_called()
                    t.safety.scan.assert_not_called()

    def test_page_bounds_and_defaults_accepted(self):
        for claims in (fs2.OPERATOR_A, fs2.ADMIN):
            for qs in ({}, {'page': '1'}, {'page': '1000'}, {'limit': '500', 'page': '2'}):
                with self.subTest(claims=claims.get('cognito:groups'), qs=qs):
                    status, body, _ = self._status(claims, qs)
                    self.assertEqual(status, 200, body)
        _, body, _ = self._status(fs2.ADMIN, {})
        self.assertEqual((body['page'], body['limit']), (1, 20))
        _, body, _ = self._status(fs2.ADMIN, {'limit': '500'})
        self.assertEqual(body['limit'], 100)

    def test_max_page_constant(self):
        self.assertEqual(fs2.index._SAFETY_ALERTS_MAX_PAGE, 1000)


class TestAdminListHonoursTimeRange(unittest.TestCase):

    def _ids(self, claims, qs):
        status, body, _ = fs2._call('GET', PATH, claims, qs=dict(qs, limit='20'), tables=_tables())
        self.assertEqual(status, 200, body)
        return {a['eventId'] for a in body['alerts']}

    def test_each_range_returns_only_its_window(self):
        expected = {
            '1h': {'E-30MIN'},
            '7d': {'E-30MIN', 'E-2D'},
            '30d': {'E-30MIN', 'E-2D', 'E-20D'},
        }
        for claims in (fs2.ADMIN, fs2.VIEWER):
            for rng, want in expected.items():
                with self.subTest(claims=claims.get('cognito:groups'), timeRange=rng):
                    self.assertEqual(self._ids(claims, {'timeRange': rng}), want)

    def test_default_and_unknown_range_read_as_7d(self):
        self.assertEqual(self._ids(fs2.ADMIN, {}), {'E-30MIN', 'E-2D'})
        self.assertEqual(self._ids(fs2.ADMIN, {'timeRange': 'weekly'}), {'E-30MIN', 'E-2D'})


if __name__ == '__main__':
    unittest.main()
