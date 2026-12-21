"""Charging routes are limited to the caller's fleets.

issues/2026-10-05-charging-routes-unscoped

  GET /api/v1/charging/summary    today's and month-to-date sessions, kWh, cost, BEVs
  GET /api/v1/charging/sessions   newest sessions

Both scanned the whole charging-sessions table for every caller. A scoped caller now gets
only their own vehicles' sessions, read through the fleetId-sessionStartTime-index (one
query per fleet they hold) and kept only when the session's vehicle is in their fleets by
the vehicle row's fleetId (so a stale stamped fleetId can't leak another fleet's vehicle).
Unscoped callers (platform-admin, fleet-viewer) read as before. Responses say which
(`scope`: 'fleets' | 'all').
"""
from __future__ import annotations

import json
import os
import types
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

import test_fleet_scope_second_pass as fs2

CHARGING = 'cms-test-storage-charging-sessions'
INDEX = 'fleetId-sessionStartTime-index'
TODAY = datetime.now(timezone.utc).strftime('%Y-%m-%dT') + '00:00:01Z'
THIS_MONTH = datetime.now(timezone.utc).strftime('%Y-%m') + '-01T00:00:00Z'


def _s(vid, fleet, start, kwh='10', cost='3'):
    return {'vehicleId': vid, 'fleetId': fleet, 'sessionStartTime': start,
            'kwhDelivered': Decimal(kwh), 'sessionCost': Decimal(cost)}


SESSIONS = [
    _s('VEH-A-1', 'FLEET-A', TODAY, '10', '3'),
    _s('VEH-A-1', 'FLEET-A', THIS_MONTH, '5', '2'),
    _s('VEH-A-1', 'FLEET-A', '2020-01-01T00:00:00Z', '1', '1'),
    _s('VEH-MRDN-0099', 'FLEET-C', TODAY, '7', '4'),
    _s('VEH-B-1', 'FLEET-B', TODAY, '99', '99'),
    # Stamped FLEET-A, but VEH-B-1's row says FLEET-B now (moved): not FLEET-A's.
    _s('VEH-B-1', 'FLEET-A', TODAY, '50', '50'),
    _s('VEH-NOFLEET', 'FLEET-A', TODAY, '60', '60'),
]


class _FakeCharging:
    def __init__(self, rows, page_size=1000):
        self.rows, self.page_size = rows, page_size
        self.scan = MagicMock(side_effect=self._scan)
        self.query = MagicMock(side_effect=self._query)

    def _scan(self, **kw):
        start = (kw.get('ExclusiveStartKey') or {}).get('__i', 0)
        size = min(self.page_size, kw.get('Limit', self.page_size))
        out = {'Items': [dict(r) for r in self.rows[start:start + size]]}
        if start + size < len(self.rows):
            out['LastEvaluatedKey'] = {'__i': start + size}
        return out

    def _query(self, **kw):
        assert kw['IndexName'] == INDEX and kw['KeyConditionExpression'] == 'fleetId = :f'
        rows = sorted((r for r in self.rows if r.get('fleetId') == kw['ExpressionAttributeValues'][':f']),
                      key=lambda r: r['sessionStartTime'], reverse=not kw.get('ScanIndexForward', True))
        start = (kw.get('ExclusiveStartKey') or {}).get('__i', 0)
        out = {'Items': [dict(r) for r in rows[start:start + self.page_size]]}
        if start + self.page_size < len(rows):
            out['LastEvaluatedKey'] = {'__i': start + self.page_size}
        return out


def _call(path, claims, rows=SESSIONS, page_size=1000):
    tables = fs2._Tables()
    charging = _FakeCharging(rows, page_size)
    tables._by_name[CHARGING] = charging
    # Parse `?fleetId=…` style query strings into the shape fs2._call expects.
    qs: dict = {}
    if '?' in path:
        base, qstr = path.split('?', 1)
        for pair in qstr.split('&'):
            if '=' in pair:
                k, v = pair.split('=', 1)
                qs[k] = v
    else:
        base = path
    status, body, _ = fs2._call('GET', base, claims, qs=qs, tables=tables)
    return status, body, charging


def _want(vehicles, rows=SESSIONS):
    return [r for r in rows if r['vehicleId'] in vehicles and
            {'VEH-A-1': 'FLEET-A', 'VEH-MRDN-0099': 'FLEET-C', 'VEH-B-1': 'FLEET-B'}.get(r['vehicleId']) == r['fleetId']]


class TestSummary(unittest.TestCase):
    path = '/api/v1/charging/summary'

    def test_operator_sees_only_their_vehicles(self):
        status, body, t = _call(self.path, fs2.OPERATOR_A)
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {'sessionsToday': 1, 'kwhToday': 10.0, 'costMTD': 5.0,
                                'bevVehicles': 1, 'totalSessionsMTD': 2, 'scope': 'fleets'})
        t.scan.assert_not_called()
        self.assertEqual({c.kwargs['ExpressionAttributeValues'][':f'] for c in t.query.call_args_list}, {'FLEET-A'})

    def test_operator_of_two_fleets(self):
        _, body, _ = _call(self.path, fs2.OPERATOR_AC)
        self.assertEqual((body['sessionsToday'], body['bevVehicles'], body['kwhToday']), (2, 2, 17.0))

    def test_no_fleets_reads_nothing(self):
        _, body, t = _call(self.path, fs2.NO_FLEETS)
        self.assertEqual((body['sessionsToday'], body['bevVehicles'], body['scope']), (0, 0, 'fleets'))
        t.scan.assert_not_called()
        t.query.assert_not_called()

    def test_unscoped_callers_read_every_session(self):
        for claims in (fs2.ADMIN, fs2.VIEWER):
            _, body, t = _call(self.path, claims)
            self.assertEqual((body['bevVehicles'], body['scope']), (4, 'all'))
            t.query.assert_not_called()

    def test_unscoped_summary_reads_every_page(self):
        _, body, t = _call(self.path, fs2.ADMIN, page_size=2)
        self.assertEqual((body['bevVehicles'], body['sessionsToday']), (4, 5))
        self.assertGreater(t.scan.call_count, 2)

    def test_every_page_of_a_fleet_is_read(self):
        rows = [_s('VEH-A-1', 'FLEET-A', f'2020-01-{d:02d}T00:00:00Z') for d in range(1, 28)] + SESSIONS
        _, body, t = _call(self.path, fs2.OPERATOR_A, rows=rows, page_size=2)
        self.assertEqual(body['sessionsToday'], 1)
        self.assertGreater(t.query.call_count, 10)


class TestSessions(unittest.TestCase):
    path = '/api/v1/charging/sessions'

    def test_operator_sees_only_their_vehicles_newest_first(self):
        status, body, t = _call(self.path, fs2.OPERATOR_A)
        self.assertEqual(status, 200, body)
        self.assertEqual({s['vehicleId'] for s in body['sessions']}, {'VEH-A-1'})
        starts = [s['sessionStartTime'] for s in body['sessions']]
        self.assertEqual(starts, sorted(starts, reverse=True))
        self.assertEqual((body['count'], body['scope']), (3, 'fleets'))
        t.scan.assert_not_called()

    def test_operator_read_stops_after_100_kept_rows_per_fleet(self):
        rows = [_s('VEH-A-1', 'FLEET-A', f'2025-{m:02d}-{d:02d}T00:00:00Z') for m in range(1, 13) for d in range(1, 29)]
        _, body, t = _call(self.path, fs2.OPERATOR_A, rows=rows, page_size=10)
        self.assertEqual(len(body['sessions']), 50)
        self.assertEqual(body['sessions'][0]['sessionStartTime'], '2025-12-28T00:00:00Z')
        self.assertEqual(t.query.call_count, 10)  # 100 rows, then stop

    def test_unscoped_unchanged(self):
        _, body, t = _call(self.path, fs2.ADMIN)
        self.assertEqual((body['count'], body['scope']), (len(SESSIONS), 'all'))
        t.query.assert_not_called()


# ── issues/2026-10-09-charging-fleet-filter/: honor ?fleetId= ──────────────

class TestFleetIdParam(unittest.TestCase):
    """The UI fleet picker passes ?fleetId=X; the backend narrows to that fleet.

    Guards:
      - a scoped caller cannot escape their claim through this parameter
        (403 when the fleetId isn't in custom:fleetIds);
      - an unscoped caller can narrow with ?fleetId=;
      - a scoped caller WITH the fleet in their claim gets the narrowed view.
    """
    summary = '/api/v1/charging/summary'
    sessions = '/api/v1/charging/sessions'

    def test_admin_narrows_to_requested_fleet(self):
        status, body, _ = _call(self.summary + '?fleetId=FLEET-A', fs2.ADMIN)
        self.assertEqual(status, 200, body)
        # Only FLEET-A sessions (3 rows: 2 current VEH-A-1 + 1 old). Stamped-wrong
        # VEH-B-1 and VEH-NOFLEET are dropped by the vehicles-table membership
        # test, same as the scoped case.
        self.assertEqual(body['scope'], 'fleet')
        self.assertEqual(body['bevVehicles'], 1)

    def test_scoped_caller_cannot_escape_claim(self):
        status, body, _ = _call(self.summary + '?fleetId=FLEET-B', fs2.OPERATOR_A)
        self.assertEqual(status, 403, body)
        self.assertIn('fleet', (body or {}).get('error', '').lower())

    def test_scoped_caller_in_claim(self):
        status, body, _ = _call(self.summary + '?fleetId=FLEET-A', fs2.OPERATOR_AC)
        self.assertEqual(status, 200)
        self.assertEqual(body['scope'], 'fleet')
        self.assertEqual(body['bevVehicles'], 1)

    def test_sessions_route_also_honors_fleet_id(self):
        status, body, _ = _call(self.sessions + '?fleetId=FLEET-A', fs2.ADMIN)
        self.assertEqual(status, 200)
        self.assertEqual(body['scope'], 'fleet')
        # Only FLEET-A sessions survive.
        self.assertTrue(all(s['vehicleId'] == 'VEH-A-1' for s in body['sessions']))


# ── fleetId=all sentinel — both routes treat it as "my fleets" ─────────────

class TestFleetIdAll(unittest.TestCase):
    """?fleetId=all is a UI convenience meaning "no narrowing" — treat as omitted.

    _deny_requested_fleet_out_of_scope already treats 'all' as None; the charging
    routes must match. Before the fix, _check_fleet_access('all') returns 403 for a
    scoped caller (since 'all' is not in user_fleet_ids), and for admin
    _fleet_vehicle_ids(['all']) returns an empty set (no fleet named 'all').
    """
    summary = '/api/v1/charging/summary'
    sessions = '/api/v1/charging/sessions'

    def test_fleetid_all_scoped_caller_summary_returns_own_fleets(self):
        """Scoped caller: ?fleetId=all on /summary returns the caller's own fleets."""
        # RED before fix: _check_fleet_access('all') → 403.
        status, body, t = _call(self.summary + '?fleetId=all', fs2.OPERATOR_A)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['scope'], 'fleets')
        self.assertEqual(body['bevVehicles'], 1)       # only VEH-A-1
        t.scan.assert_not_called()

    def test_fleetid_all_scoped_caller_sessions_returns_own_fleets(self):
        """Scoped caller: ?fleetId=all on /sessions returns the caller's own fleets."""
        # RED before fix: _check_fleet_access('all') → 403.
        status, body, t = _call(self.sessions + '?fleetId=all', fs2.OPERATOR_A)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['scope'], 'fleets')
        self.assertEqual({s['vehicleId'] for s in body['sessions']}, {'VEH-A-1'})
        t.scan.assert_not_called()

    def test_fleetid_all_admin_sessions_returns_all(self):
        """Admin: ?fleetId=all returns every session (same as no fleetId param)."""
        # RED before fix: _fleet_vehicle_ids(['all']) → empty set → 0 sessions.
        status, body, t = _call(self.sessions + '?fleetId=all', fs2.ADMIN)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['count'], len(SESSIONS))
        self.assertEqual(body['scope'], 'all')
        t.query.assert_not_called()

    def test_fleetid_all_admin_summary_returns_all(self):
        """Admin: ?fleetId=all on /summary returns same as no fleetId (all sessions)."""
        # RED before fix: same _fleet_vehicle_ids(['all']) problem → 0 BEVs.
        _, body, t = _call(self.summary + '?fleetId=all', fs2.ADMIN)
        self.assertEqual(body['bevVehicles'], 4)       # all distinct vehicles
        self.assertEqual(body['scope'], 'all')
        t.query.assert_not_called()


# ── Defense in depth: scoped vehicle lookup independent of fleet-access check ──

def _build_check_open_index():
    """Return an index module variant with the _check_fleet_access guard removed.

    Removes the two lines that return 403 when fleet_id not in user_fleet_ids,
    making _check_fleet_access always return None (allow everything). The scoped
    path still uses _scoped_vehicle_ids, so a caller without the requested fleet
    in their claim gets an empty vehicle set → empty rows (200 with count == 0).
    M4 (scoped path reverted to _fleet_vehicle_ids): _fleet_vehicle_ids returns
    the foreign fleet's vehicles → rows are returned → test fails.
    """
    src = open(fs2.INDEX_FILE, encoding='utf-8').read()
    opened = src.replace(
        "        if fleet_id and fleet_id not in user_fleet_ids:\n"
        "            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied to this fleet'})}\n",
        ""
    )
    assert opened != src, "sentinel not found in index.py; update _build_check_open_index"
    mod = types.ModuleType('_index_check_open')
    mod.__file__ = fs2.INDEX_FILE
    exec(compile(opened, fs2.INDEX_FILE, 'exec'), mod.__dict__)  # noqa: S102
    return mod


_CHECK_OPEN_INDEX = _build_check_open_index()


def _call_check_open(path, claims, rows=SESSIONS, page_size=1000):
    """Like _call but uses the check-open index variant (fleet-access guard removed)."""
    tables = fs2._Tables()
    charging = _FakeCharging(rows, page_size)
    tables._by_name[CHARGING] = charging
    qs: dict = {}
    if '?' in path:
        base, qstr = path.split('?', 1)
        for pair in qstr.split('&'):
            if '=' in pair:
                k, v = pair.split('=', 1)
                qs[k] = v
    else:
        base = path
    event = {
        'httpMethod': 'GET', 'path': base,
        'body': None,
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': qs, 'pathParameters': None, 'headers': {},
    }
    with patch.dict(os.environ, fs2.ENV), \
         patch.object(_CHECK_OPEN_INDEX, 'dynamodb', tables.dynamo()), \
         patch.object(_CHECK_OPEN_INDEX, '_get_redis', return_value=None):
        resp = _CHECK_OPEN_INDEX.handler(event, {})
    return resp['statusCode'], json.loads(resp['body']), charging


class TestScopeDefenseInDepth(unittest.TestCase):
    """_scoped_vehicle_ids gates data even when the fleet-access check is bypassed.

    Uses _build_check_open_index to load a variant of index.py with the
    `not in user_fleet_ids` return removed from _check_fleet_access. The
    check-open variant is used so _scoped_vehicle_ids is the only guard.

    M4 (run on /tmp/2026-10-27-fi-sweep-sm/F1.2/mut scratch copy):
      Revert both scoped-path calls from _scoped_vehicle_ids([fleet_param_*])
      back to _fleet_vehicle_ids([fleet_param_*]) while _check_fleet_access
      is opened. _fleet_vehicle_ids(['FLEET-B']) returns {'VEH-B-1'};
      _charging_fleet_rows returns VEH-B-1 sessions; both tests fail.
      M4 caught: 2026-10-27 on scratch copy /tmp/2026-10-27-fi-sweep-sm/F1.2/mut.
    """
    summary = '/api/v1/charging/summary'
    sessions = '/api/v1/charging/sessions'

    def test_sessions_no_foreign_rows_when_check_open(self):
        """OPERATOR_A requesting FLEET-B: check open → 200 with no foreign sessions.

        _scoped_vehicle_ids(['FLEET-B']) for OPERATOR_A (fleets=['FLEET-A']) returns
        set() (FLEET-B not in claim) → _charging_fleet_rows returns [] → count == 0.
        M4: _fleet_vehicle_ids(['FLEET-B']) returns {'VEH-B-1'} → sessions leak → FAIL.
        """
        status, body, _ = _call_check_open(self.sessions + '?fleetId=FLEET-B', fs2.OPERATOR_A)
        self.assertEqual(status, 200)
        self.assertEqual(body.get('count', 0), 0,
                         f"foreign sessions leaked: {body.get('sessions')}")
        self.assertNotIn('VEH-B-1',
                         {s['vehicleId'] for s in body.get('sessions', [])})

    def test_summary_no_foreign_rows_when_check_open(self):
        """Same guarantee on /summary: check open → 200 with bevVehicles == 0."""
        status, body, _ = _call_check_open(self.summary + '?fleetId=FLEET-B', fs2.OPERATOR_A)
        self.assertEqual(status, 200)
        self.assertEqual(body.get('bevVehicles', 0), 0,
                         f"foreign vehicles leaked: {body}")


if __name__ == '__main__':
    unittest.main()
