# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The health score's "Vehicle disconnected" deduction uses the Connection tile's status.

Issue: issues/2026-11-04-health-score-stale-disconnected/

The Vehicle Health card shows GET /api/v1/vehicles/{id}'s connectionStatus (the row with
the Redis live overlay) in its Connection tile, and GET /api/v1/vehicles/{id}/health's
deductions beside it. The health route read the bare vehicles row, so a live FleetWise car
whose row was last written "disconnected" weeks earlier showed "Connected, last seen 55s
ago" next to "Vehicle disconnected -5" (MRDAZ01S0RC0170H0, 2026-11-04).

Each case runs both routes over the same row and the same fake Redis and requires the same
status from both, plus the deduction exactly when that status is disconnected.

Run from repo root::
    python3 -m pytest modules/cms_ui/source/handlers/main_api/test_vehicle_health_live_connection.py -v
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from test_vehicle_detail_snapshot import (  # noqa: E402
    _SnapshotSetupMixin,
    _VID,
    _vehicle_row,
    index,
)
from connection_status import STALENESS_WINDOW_S  # noqa: E402

_ADMIN = {'email': 'admin@example.com', 'custom:tenantId': 't', 'cognito:groups': 'platform-admin'}


def _iso(now_ms: int, offset_s: float) -> str:
    return (datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
            + timedelta(seconds=offset_s)).isoformat()


def _health_event(vehicle_id: str = _VID) -> dict:
    return {
        'httpMethod': 'GET',
        'path': f'/api/v1/vehicles/{vehicle_id}/health',
        'body': None,
        'requestContext': {'authorizer': {'claims': _ADMIN}},
        'queryStringParameters': {},
        'pathParameters': None,
        'headers': {},
    }


class _FakeRC:
    def __init__(self, h):
        self._h = h

    def hgetall(self, k):
        return dict(self._h.get(k, {}))


class _RaisingRC:
    def hgetall(self, k):
        raise ConnectionError("redis read failed")


class _BothRoutes(_SnapshotSetupMixin):
    """Row + Redis meta for one car; subclasses set the shape."""

    ROW_STATUS = 'disconnected'
    ROW_LAST_SEEN_AGE_S = 29 * 86400        # row last written 2026-10-06
    ROW_EXTRA: dict = {}
    META = True                             # a Redis meta hash exists
    META_STATUS = 'connected'
    META_LAST_SEEN_AGE_S = 5
    META_LAST_CONNECTED_AGE_S = 55          # FleetWise check-in
    EXPECTED = 'connected'

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        self._redis_patch.stop()
        now_ms = int(time.time() * 1000)
        h = {'signal_catalog:reverse': {}}
        if self.META:
            meta = {'connectionStatus': self.META_STATUS, 'source': 'fleetwise'}
            if self.META_LAST_SEEN_AGE_S is not None:
                meta['lastSeenAt'] = str(now_ms - self.META_LAST_SEEN_AGE_S * 1000)
            if self.META_LAST_CONNECTED_AGE_S is not None:
                meta['lastConnectedAt'] = str(now_ms - self.META_LAST_CONNECTED_AGE_S * 1000)
            h[f'vehicle:{_VID}:meta'] = meta
            h[f'vehicle:{_VID}:signals'] = {}
            h[f'vehicle:{_VID}:timestamps'] = {}
        self._rc_patch = patch.object(index, '_get_redis', return_value=self._rc(h))
        self._rc_patch.start()
        index._signal_catalog = None
        self.mock_vehicles.get_item.return_value = {'Item': {
            **_vehicle_row(),
            'connectionStatus': self.ROW_STATUS,
            'lastSeenAt': _iso(now_ms, -self.ROW_LAST_SEEN_AGE_S),
            **self.ROW_EXTRA,
        }}

    def _rc(self, h):
        return _FakeRC(h)

    def tearDown(self):
        index._signal_catalog = None
        self._rc_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def _health(self) -> dict:
        resp = index.handler(_health_event(), {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body', '')[:300])
        return json.loads(resp['body'])

    def _page_status(self) -> str:
        return self._call()['vehicle'].get('connectionStatus')

    def test_health_status_matches_the_vehicle_page(self):
        body = self._health()
        self.assertEqual(self._page_status(), self.EXPECTED)
        self.assertEqual(body['vehicle']['connectionStatus'], self.EXPECTED)

    def test_deduction_exactly_when_disconnected(self):
        body = self._health()
        reasons = [d['reason'] for d in body['healthScoreBreakdown']['deductions']]
        if self.EXPECTED == 'connected':
            self.assertNotIn('Vehicle disconnected', reasons)
            self.assertEqual(body['healthScore'], 100)
        else:
            self.assertEqual(reasons.count('Vehicle disconnected'), 1)
            self.assertEqual(body['healthScore'], 95)


class TestLiveFleetWiseCarWithStaleRow(_BothRoutes, unittest.TestCase):
    """THE defect (MRDAZ01S0RC0170H0, 11-04): row 'disconnected' since 10-06, sending now."""


class TestSendingMqttCarRowConnected(_BothRoutes, unittest.TestCase):
    """Row says connected at MQTT connect 17 min ago; frames every 15 s (message time)."""
    ROW_STATUS = 'connected'
    ROW_LAST_SEEN_AGE_S = 17 * 60
    META_LAST_SEEN_AGE_S = 3
    META_LAST_CONNECTED_AGE_S = None


class TestCarThatStoppedSending(_BothRoutes, unittest.TestCase):
    META_LAST_SEEN_AGE_S = STALENESS_WINDOW_S + 60
    META_LAST_CONNECTED_AGE_S = STALENESS_WINDOW_S + 60
    EXPECTED = 'disconnected'


class TestEndedMqttSessionIsNotReconnectedByMessageTime(_BothRoutes, unittest.TestCase):
    """Row disconnected (session ended); only the message time is fresh: stays disconnected."""
    ROW_STATUS = 'disconnected'
    META_LAST_SEEN_AGE_S = 3
    META_LAST_CONNECTED_AGE_S = None
    EXPECTED = 'disconnected'


class TestMetaSaysDisconnected(_BothRoutes, unittest.TestCase):
    META_STATUS = 'disconnected'
    EXPECTED = 'disconnected'


class TestOem1CarIsNeverConnected(_BothRoutes, unittest.TestCase):
    ROW_EXTRA = {'oem_source': 'oem1'}
    EXPECTED = 'disconnected'


class TestNoRedisMetaRowConnectedFresh(_BothRoutes, unittest.TestCase):
    """No meta hash: the row rule alone, as before."""
    META = False
    ROW_STATUS = 'connected'
    ROW_LAST_SEEN_AGE_S = 30
    EXPECTED = 'connected'


class TestNoRedisMetaRowConnectedStale(_BothRoutes, unittest.TestCase):
    META = False
    ROW_STATUS = 'connected'
    ROW_LAST_SEEN_AGE_S = STALENESS_WINDOW_S + 60
    EXPECTED = 'disconnected'


class TestRedisReadFailureFallsBackToTheRow(unittest.TestCase, _SnapshotSetupMixin):
    """A Redis read error answers a score from the row rule, never a 500.

    Review cycle 1 W1: the row here is fresh and connected, so the row rule says connected
    and only a real fallback to it (not "disconnected whenever Redis errors") passes.
    """

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        self._redis_patch.stop()
        self._rc_patch = patch.object(index, '_get_redis', return_value=_RaisingRC())
        self._rc_patch.start()
        now_ms = int(time.time() * 1000)
        self.mock_vehicles.get_item.return_value = {'Item': {
            **_vehicle_row(), 'connectionStatus': 'connected', 'lastSeenAt': _iso(now_ms, -30),
        }}

    def tearDown(self):
        self._rc_patch.stop()
        _SnapshotSetupMixin.tearDown(self)

    def test_redis_error_scores_from_the_row(self):
        resp = index.handler(_health_event(), {})
        self.assertEqual(resp['statusCode'], 200, resp.get('body', '')[:300])
        body = json.loads(resp['body'])
        self.assertEqual(body['vehicle']['connectionStatus'], 'connected')
        self.assertNotIn('Vehicle disconnected',
                         [d['reason'] for d in body['healthScoreBreakdown']['deductions']])
        self.assertEqual(body['healthScore'], 100)


class TestRedisReadFailureStaleRow(TestRedisReadFailureFallsBackToTheRow):
    """The same fallback still fails closed on a stale row."""

    def setUp(self):
        super().setUp()
        self.mock_vehicles.get_item.return_value = {'Item': {
            **_vehicle_row(), 'connectionStatus': 'connected',
            'lastSeenAt': _iso(int(time.time() * 1000), -(STALENESS_WINDOW_S + 60)),
        }}

    def test_redis_error_scores_from_the_row(self):
        body = json.loads(index.handler(_health_event(), {})['body'])
        self.assertEqual(body['vehicle']['connectionStatus'], 'disconnected')
        self.assertEqual(body['healthScore'], 95)


class TestCapitalisedRowStatus(_BothRoutes, unittest.TestCase):
    """Review cycle 1 S1: the shared rule normalises the row status itself, for both routes."""
    ROW_STATUS = 'Connected'
    ROW_LAST_SEEN_AGE_S = 17 * 60
    META_LAST_SEEN_AGE_S = 3
    META_LAST_CONNECTED_AGE_S = None


if __name__ == '__main__':
    unittest.main()
