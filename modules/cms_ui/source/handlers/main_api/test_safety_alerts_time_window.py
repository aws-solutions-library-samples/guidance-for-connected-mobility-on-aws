"""Scoped GET /api/v1/safety-alerts: the page honours `timeRange`.

issues/2026-10-18-safety-alerts-time-range-and-severity, defect (1). Every safety-event
`timestamp` is epoch MILLISECONDS (19,881 of 19,881 staging rows, 2026-10-18), while the
scoped page's window threshold was `int(time.time()) - window` in SECONDS, so the
`#ts >= :t` key condition matched every row and the page was all-time while the total
(refresher, ms-aware) honoured the window. Fixture timestamps here are real epoch ms
relative to now, the shape production rows have.
"""

from __future__ import annotations

import os
import sys
import time
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

import test_fleet_scope_second_pass as fs2  # noqa: E402  (stubs boto3, imports index)
from test_safety_alerts_fleet_scale import (  # noqa: E402
    PATH, _IndexedSafety, _LatestTable, _NoLatestNameOverride, latest_rows, with_latest,
)

_NOW_MS = int(time.time() * 1000)
_H, _D = 3_600_000, 86_400_000

# VEH-A-1 is in FLEET-A (fs2.VEHICLES); OPERATOR_A holds FLEET-A.
_EVENTS = [
    {'eventId': 'E-30MIN', 'vehicleId': 'VEH-A-1', 'timestamp': _NOW_MS - 30 * 60_000},
    {'eventId': 'E-2D', 'vehicleId': 'VEH-A-1', 'timestamp': _NOW_MS - 2 * _D},
    {'eventId': 'E-20D', 'vehicleId': 'VEH-A-1', 'timestamp': _NOW_MS - 20 * _D},
    {'eventId': 'E-60D', 'vehicleId': 'VEH-A-1', 'timestamp': _NOW_MS - 60 * _D},
]


def _tables(hinted):
    t = fs2._Tables()
    t.safety = _IndexedSafety([dict(e) for e in _EVENTS])
    t._by_name[fs2.ENV['SAFETY_EVENTS_TABLE_NAME']] = t.safety
    if hinted:
        with_latest(t, _LatestTable(latest_rows(_EVENTS)))
    return t


class TestScopedPageHonoursTimeRange(_NoLatestNameOverride, unittest.TestCase):

    def _ids(self, time_range, hinted):
        status, body, _ = fs2._call('GET', PATH, fs2.OPERATOR_A,
                                    qs={'timeRange': time_range, 'limit': '20'},
                                    tables=_tables(hinted))
        self.assertEqual(status, 200, body)
        return [a['eventId'] for a in body['alerts']], body['hasNextPage']

    def test_each_range_returns_only_its_window(self):
        expected = {
            '1h': ['E-30MIN'],
            '7d': ['E-30MIN', 'E-2D'],
            '30d': ['E-30MIN', 'E-2D', 'E-20D'],
        }
        for hinted in (False, True):
            for rng, want in expected.items():
                with self.subTest(timeRange=rng, hinted=hinted):
                    self.assertEqual(self._ids(rng, hinted), (want, False))

    def test_unknown_range_reads_as_7d(self):
        self.assertEqual(self._ids('weekly', hinted=False), (['E-30MIN', 'E-2D'], False))


if __name__ == '__main__':
    unittest.main()
