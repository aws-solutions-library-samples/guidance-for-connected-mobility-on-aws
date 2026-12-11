"""/api/v1/rebalancing/locations: route retired (task 7.4).

The route was removed in spec 2026-10-06-fi-rebalancing-stage-e § 7.4;
all callers now receive 404 from the catch-all handler.  The TCO route
blocks (summary, breakdown, trend, outliers) were retired by spec
2026-10-02-fi-cost-stage-b § G6-D7; the TCO test classes (TestTcoScoped,
TestTcoUnscoped, _Costs, COST_ROWS, STALE_ROW, _cost(), _fleet_queries())
were removed in that earlier spec.

issues/2026-10-05-tco-rebalancing-routes-unscoped
"""

from __future__ import annotations

import json
import os
import re
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import test_fleet_scope_second_pass as fs2

index = fs2.index

STAGE = fs2.ENV['DEPLOYMENT_STAGE']


def _get(path, claims, tables=None):
    tables = tables or fs2._Tables()
    status, body, t = fs2._call('GET', path, claims, tables=tables)
    return status, body, t


class TestRebalancingRetired(unittest.TestCase):
    """The /api/v1/rebalancing/locations route was removed in 7.4.

    Every caller — admin, operator, viewer — should receive 404.
    """

    def test_admin_gets_404(self):
        status, body, _ = _get('/api/v1/rebalancing/locations', fs2.ADMIN)
        self.assertEqual(status, 404)

    def test_operator_gets_404(self):
        status, body, _ = _get('/api/v1/rebalancing/locations', fs2.OPERATOR_A)
        self.assertEqual(status, 404)

    def test_viewer_gets_404(self):
        status, body, _ = _get('/api/v1/rebalancing/locations', fs2.VIEWER)
        self.assertEqual(status, 404)


if __name__ == '__main__':
    unittest.main()
