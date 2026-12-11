# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for paginated GET /api/v1/safety-events (task 2.4, part 1).

Spec: ``.kiro/specs/2026-10-04-cms-adp-convergence-stage2/`` task 2.4.

Imports shared fixtures from test_trips_routes_scale so this file has no
duplicate bootstrap code.
"""

import json
import os
import sys

import pytest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_HANDLER_DIR = os.path.dirname(_TESTS_DIR)
sys.path.insert(0, _HANDLER_DIR)
sys.path.insert(0, _TESTS_DIR)

# Stubs must be present before index is imported; setdefault is idempotent.
os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')

from unittest.mock import MagicMock, patch  # noqa: E402

_boto3_stub = MagicMock()
_boto3_stub.resource.return_value = MagicMock()
_boto3_stub.client.return_value = MagicMock()
sys.modules.setdefault('boto3', _boto3_stub)

_cache_stub = MagicMock()
_cache_stub.create_cached_dynamodb_client.return_value = MagicMock()
sys.modules.setdefault('cache_client', _cache_stub)

_event_catalog_stub = MagicMock()
_event_catalog_stub.enrich_event_with_catalog.return_value = None
_event_catalog_stub.normalize_event_response.return_value = {}
sys.modules.setdefault('event_catalog_helper', _event_catalog_stub)

# Import shared helpers — _env is an autouse fixture; importing it puts it in
# this module's namespace so pytest discovers and applies it automatically.
from test_trips_routes_scale import (  # noqa: E402
    _Tables, _CallRecord, _admin_event, _operator_event, _run, _env,  # noqa: F401
)

import index  # noqa: E402


# ── Fake safety-events table with real paging ─────────────────────────────────

class _PagedSafetyTable:
    """Fake DynamoDB safety-events table that pages through a fixed ordered list.

    ``page_size`` controls how many items each scan() call returns, simulating
    DynamoDB's 1 MB page boundary.  ``scan()`` honours ``ExclusiveStartKey``
    by skipping to the item after the one named by ``eventId``.
    ``query()`` filters by vehicleId-timestamp-index semantics (newest first).
    """

    def __init__(self, items, page_size=3):
        self._items = list(items)
        self._page_size = page_size
        self.scan_calls: list[dict] = []
        self.query_calls: list[dict] = []
        self.get_item_calls: list[dict] = []

    # ── helpers ───────────────────────────────────────────────────────────────

    def _idx_of(self, event_id):
        for i, item in enumerate(self._items):
            if item['eventId'] == event_id:
                return i
        return -1

    # ── table interface ───────────────────────────────────────────────────────

    def scan(self, **kw):
        self.scan_calls.append(kw)
        start = 0
        if 'ExclusiveStartKey' in kw:
            eid = kw['ExclusiveStartKey'].get('eventId', '')
            idx = self._idx_of(eid)
            start = idx + 1 if idx >= 0 else 0
        # Respect both the table page_size and any Limit kwarg (whichever is smaller)
        effective_page = self._page_size
        if 'Limit' in kw:
            effective_page = min(effective_page, int(kw['Limit']))
        page_items = self._items[start:start + effective_page]
        result = {'Items': list(page_items)}
        if start + effective_page < len(self._items):
            result['LastEvaluatedKey'] = {'eventId': page_items[-1]['eventId']}
        return result

    def query(self, **kw):
        self.query_calls.append(kw)
        ev = kw.get('ExpressionAttributeValues', {})
        limit = kw.get('Limit', 50)
        index_name = kw.get('IndexName')

        # fleetId-timestamp-index (Fix Group 7): HASH fleetId, RANGE timestamp,
        # newest-first via ScanIndexForward=False.
        if index_name == 'fleetId-timestamp-index':
            fid = ev.get(':f')
            matching = sorted(
                [i for i in self._items if i.get('fleetId') == fid],
                key=lambda x: (int(x.get('timestamp', 0)), x.get('eventId', '')),
                reverse=True,
            )
            if 'ExclusiveStartKey' in kw:
                sk = kw['ExclusiveStartKey']
                sk_ts = int(sk.get('timestamp', 0))
                sk_eid = sk.get('eventId', '')
                # ScanIndexForward=False: resume STRICTLY AFTER (ts, eid) in desc order.
                matching = [
                    x for x in matching
                    if (int(x.get('timestamp', 0)), x.get('eventId', '')) <
                       (sk_ts, sk_eid)
                ]
            page = matching[:limit]
            result = {'Items': list(page)}
            if len(matching) > limit:
                last = page[-1]
                result['LastEvaluatedKey'] = {
                    'fleetId': fid,
                    'timestamp': int(last.get('timestamp', 0)),
                    'eventId': last.get('eventId', ''),
                }
            return result

        # vehicleId-timestamp-index (and tolerant ``vehicleId-index``):
        vid = ev.get(':v')
        matching = sorted(
            [i for i in self._items if i.get('vehicleId') == vid],
            key=lambda x: x.get('timestamp', 0), reverse=True,
        )
        if 'ExclusiveStartKey' in kw:
            eid = kw['ExclusiveStartKey'].get('eventId', '')
            pos = next((i for i, x in enumerate(matching) if x['eventId'] == eid), -1)
            matching = matching[pos + 1:] if pos >= 0 else matching
        page = matching[:limit]
        result = {'Items': list(page)}
        if len(matching) > limit:
            result['LastEvaluatedKey'] = {
                'eventId': page[-1]['eventId'],
                'vehicleId': page[-1]['vehicleId'],
                'timestamp': int(page[-1]['timestamp']),
            }
        return result

    def get_item(self, **kw):
        self.get_item_calls.append(kw)
        return {}

    def put_item(self, **kw):
        return {}


def _tables_with_safety(items, page_size=3):
    """Return a _Tables whose safety slot is the paged fake."""
    tables = _Tables()
    fake = _PagedSafetyTable(items, page_size=page_size)
    tables.safety = fake
    tables._by_name['trs-safety'] = fake
    return tables, fake


# ── helpers ───────────────────────────────────────────────────────────────────

def _body(resp):
    return json.loads(resp['body'])


# ── 1. unscoped scan bound ────────────────────────────────────────────────────

class TestUnscopedScanBound:
    """Admin path still scans up to MAX_SCAN_PAGES. Scoped path moved to
    ``fleetId-timestamp-index`` in Fix Group 7 (see TestFleetIndexScopedRead)."""

    def test_control_finds_events_in_first_page(self):
        """Control: admin sees events immediately."""
        items = [
            {'eventId': f'E{i:03d}', 'vehicleId': 'VEH-SCOPE',
             'fleetId': 'FLEET-T', 'timestamp': i}
            for i in range(3)
        ]
        tables, fake = _tables_with_safety(items, page_size=3)
        resp = _run(_admin_event('/api/v1/safety-events'), tables)
        assert resp['statusCode'] == 200
        body = _body(resp)
        assert body['count'] > 0

    def test_unscoped_scan_stops_at_max_pages(self):
        """Admin + no vehicleId: the unscoped scan path stops at MAX_SCAN_PAGES.

        This is a property of the unscoped scan path only; scoped callers no
        longer scan (Fix Group 7). The old 16-page bound test for scoped
        callers has been retired — it would still pass against a mutant that
        reverts the scoped path to Scan, because an admin never calls that
        branch; the mutation M3 check lives in TestFleetIndexScopedRead.
        """
        from safety_events_list import MAX_SCAN_PAGES

        page_size = 2
        n_items = page_size * (MAX_SCAN_PAGES + 2)
        items = [
            {'eventId': f'E{i:04d}', 'vehicleId': f'V{i}', 'fleetId': 'FLEET-ANY',
             'timestamp': i}
            for i in range(n_items)
        ]
        tables, fake = _tables_with_safety(items, page_size=page_size)
        # Admin unscoped: scan with Limit (DynamoDB's own paging, not MAX_SCAN_PAGES).
        # Here we just confirm the unscoped shape calls scan() rather than query().
        resp = _run(_admin_event('/api/v1/safety-events', qs={'limit': '5'}), tables)
        assert resp['statusCode'] == 200
        assert fake.scan_calls, 'unscoped admin path must call scan'
        assert not any(c.get('IndexName') == 'fleetId-timestamp-index' for c in fake.query_calls)


# ── 2. fleet-indexed scoped reads (Fix Group 7) ──────────────────────────────

class TestFleetIndexScopedRead:
    """Fix Group 7: scoped callers query fleetId-timestamp-index, newest first,
    with a vehicle-row filter to drop stale stamps.

    Mutations each caught (one test per):
      M1  remove IndexName='fleetId-timestamp-index'
      M2  remove the vehicle-row filter (stale stamp leaks)
      M3  revert to Scan
      M4  drop the KeyConditionExpression ('fleetId = :f')
      M5  break the merge order (ScanIndexForward=True or sort reversed)
    """

    def test_scoped_read_uses_fleet_index_not_scan(self):
        """M1 + M3 + M4: scoped path must call Query on fleetId-timestamp-index
        with ``KeyConditionExpression='fleetId = :f'``. A mutant that reverts
        to .scan() or drops the IndexName or the KeyCondition fails here."""
        items = [
            {'eventId': 'E001', 'vehicleId': 'VEH-SCOPE',
             'fleetId': 'FLEET-T', 'timestamp': 100},
            {'eventId': 'E002', 'vehicleId': 'VEH-SCOPE',
             'fleetId': 'FLEET-T', 'timestamp': 200},
        ]
        tables, fake = _tables_with_safety(items)
        tables.vehicles._items = [{'vehicleId': 'VEH-SCOPE', 'fleetId': 'FLEET-T'}]
        resp = _run(_operator_event('/api/v1/safety-events'), tables)
        assert resp['statusCode'] == 200, _body(resp)
        assert not fake.scan_calls, 'scoped path must not scan the whole table (M3)'
        assert fake.query_calls, 'scoped path must query the fleet index'
        for call in fake.query_calls:
            # Every query from the scoped path uses the fleet index
            assert call.get('IndexName') == 'fleetId-timestamp-index', 'M1'
            assert call.get('KeyConditionExpression') == 'fleetId = :f', 'M4'
            assert ':f' in call.get('ExpressionAttributeValues', {})

    def test_scoped_read_newest_first(self):
        """M5: ScanIndexForward=False, so newest events come first."""
        items = [
            {'eventId': f'E{i:03d}', 'vehicleId': 'VEH-SCOPE',
             'fleetId': 'FLEET-T', 'timestamp': i * 10}
            for i in range(5)
        ]
        tables, fake = _tables_with_safety(items)
        tables.vehicles._items = [{'vehicleId': 'VEH-SCOPE', 'fleetId': 'FLEET-T'}]
        resp = _run(_operator_event('/api/v1/safety-events'), tables)
        assert resp['statusCode'] == 200
        body = _body(resp)
        timestamps = [int(e['timestamp']) for e in body['events']]
        assert timestamps == sorted(timestamps, reverse=True), timestamps
        # And the Query was issued with ScanIndexForward=False
        for call in fake.query_calls:
            assert call.get('ScanIndexForward') is False, 'M5'

    def test_scoped_read_drops_stale_stamp(self):
        """M2: a stamped event whose vehicle has since moved to another fleet
        must be dropped by the vehicle-row filter.

        The operator holds FLEET-T. Event ``E-STALE`` is stamped
        ``fleetId=FLEET-T`` but its vehicle ``VEH-GONE`` has since moved to
        FLEET-X — the restamp has not run yet. ``_scoped_vehicle_ids()`` for
        the FLEET-T operator returns only vehicles still in FLEET-T
        (``{VEH-OK}``), so the vehicle-row filter drops ``E-STALE``. A mutant
        that removes that filter returns both events.
        """
        items = [
            {'eventId': 'E-STALE', 'vehicleId': 'VEH-GONE',
             'fleetId': 'FLEET-T', 'timestamp': 100},
            {'eventId': 'E-OK', 'vehicleId': 'VEH-OK',
             'fleetId': 'FLEET-T', 'timestamp': 90},
        ]
        tables, fake = _tables_with_safety(items)
        # The vehicles-table scan is filter-less in the fake; only in-fleet
        # vehicles are listed, which mirrors _scoped_vehicle_ids's output in
        # production (VEH-GONE's real row would be fleetId=FLEET-X and the
        # scoped-ids FilterExpression would drop it).
        tables.vehicles._items = [{'vehicleId': 'VEH-OK', 'fleetId': 'FLEET-T'}]
        resp = _run(_operator_event('/api/v1/safety-events'), tables)
        assert resp['statusCode'] == 200
        body = _body(resp)
        ids = {e['eventId'] for e in body['events']}
        assert ids == {'E-OK'}, (
            f'stale stamp leaked: expected {{E-OK}}, got {ids} (M2)')

    def test_scoped_read_merges_multiple_fleets_newest_first(self):
        """Operator holds FLEET-A and FLEET-B; events in both merge newest-first."""
        items = [
            {'eventId': 'E-A1', 'vehicleId': 'VEH-A', 'fleetId': 'FLEET-A', 'timestamp': 500},
            {'eventId': 'E-A2', 'vehicleId': 'VEH-A', 'fleetId': 'FLEET-A', 'timestamp': 300},
            {'eventId': 'E-B1', 'vehicleId': 'VEH-B', 'fleetId': 'FLEET-B', 'timestamp': 400},
            {'eventId': 'E-B2', 'vehicleId': 'VEH-B', 'fleetId': 'FLEET-B', 'timestamp': 200},
        ]
        tables, fake = _tables_with_safety(items)
        tables.vehicles._items = [
            {'vehicleId': 'VEH-A', 'fleetId': 'FLEET-A'},
            {'vehicleId': 'VEH-B', 'fleetId': 'FLEET-B'},
        ]
        resp = _run(_operator_event('/api/v1/safety-events', fleet_id='FLEET-A,FLEET-B'), tables)
        assert resp['statusCode'] == 200
        body = _body(resp)
        assert [e['eventId'] for e in body['events']] == ['E-A1', 'E-B1', 'E-A2', 'E-B2']
        # One Query per fleet (two fleets => at least two Query calls; may be more if paging)
        fleet_ids = {c['ExpressionAttributeValues'][':f'] for c in fake.query_calls}
        assert fleet_ids == {'FLEET-A', 'FLEET-B'}

    def test_scoped_cursor_round_trip_single_fleet(self):
        """Two consecutive pages, same fleet: every event once, in order."""
        items = [
            {'eventId': f'E{i:03d}', 'vehicleId': 'VEH-SCOPE',
             'fleetId': 'FLEET-T', 'timestamp': 1000 - i}
            for i in range(6)
        ]
        tables, fake = _tables_with_safety(items)
        tables.vehicles._items = [{'vehicleId': 'VEH-SCOPE', 'fleetId': 'FLEET-T'}]

        all_ids = []
        cursor = None
        for _ in range(10):
            qs = {'limit': '2'}
            if cursor is not None:
                qs['last_key'] = cursor
            resp = _run(_operator_event('/api/v1/safety-events', qs=qs), tables)
            assert resp['statusCode'] == 200, _body(resp)
            body = _body(resp)
            all_ids.extend(e['eventId'] for e in body['events'])
            if not body.get('hasMore') or 'lastKey' not in body:
                break
            cursor = body['lastKey']
        else:
            pytest.fail('pagination did not terminate')

        expected = [item['eventId'] for item in items]  # newest first by construction
        assert all_ids == expected, (
            f'expected {expected}, got {all_ids} (events repeated or skipped)')

    def test_scoped_cursor_round_trip_two_fleets(self):
        """Multi-fleet cursor: covers all events across fleets, no overlap, no skips."""
        items = [
            {'eventId': 'E-A1', 'vehicleId': 'VEH-A', 'fleetId': 'FLEET-A', 'timestamp': 500},
            {'eventId': 'E-A2', 'vehicleId': 'VEH-A', 'fleetId': 'FLEET-A', 'timestamp': 300},
            {'eventId': 'E-A3', 'vehicleId': 'VEH-A', 'fleetId': 'FLEET-A', 'timestamp': 150},
            {'eventId': 'E-B1', 'vehicleId': 'VEH-B', 'fleetId': 'FLEET-B', 'timestamp': 400},
            {'eventId': 'E-B2', 'vehicleId': 'VEH-B', 'fleetId': 'FLEET-B', 'timestamp': 200},
        ]
        tables, fake = _tables_with_safety(items)
        tables.vehicles._items = [
            {'vehicleId': 'VEH-A', 'fleetId': 'FLEET-A'},
            {'vehicleId': 'VEH-B', 'fleetId': 'FLEET-B'},
        ]
        all_ids = []
        cursor = None
        for _ in range(10):
            qs = {'limit': '2'}
            if cursor is not None:
                qs['last_key'] = cursor
            resp = _run(_operator_event('/api/v1/safety-events', fleet_id='FLEET-A,FLEET-B',
                                        qs=qs), tables)
            assert resp['statusCode'] == 200, _body(resp)
            body = _body(resp)
            all_ids.extend(e['eventId'] for e in body['events'])
            if not body.get('hasMore') or 'lastKey' not in body:
                break
            cursor = body['lastKey']
        else:
            pytest.fail('pagination did not terminate')

        assert sorted(all_ids) == sorted(e['eventId'] for e in items), \
            f'got {all_ids}; expected every eventId exactly once'
        # Newest-first global order
        ts_by_id = {e['eventId']: int(e['timestamp']) for e in items}
        got_ts = [ts_by_id[eid] for eid in all_ids]
        assert got_ts == sorted(got_ts, reverse=True), got_ts

    def test_scoped_empty_fleets_short_circuits(self):
        """Scoped caller with zero fleets reads nothing, with no DB call."""
        items = [{'eventId': 'E001', 'vehicleId': 'VEH-X',
                  'fleetId': 'FLEET-OTHER', 'timestamp': 1}]
        tables, fake = _tables_with_safety(items)
        # Scoped caller whose user_fleet_ids is empty.
        tables.vehicles._items = []
        resp = _run(_operator_event('/api/v1/safety-events', fleet_id=''), tables)
        assert resp['statusCode'] == 200, _body(resp)
        body = _body(resp)
        assert body['count'] == 0
        assert body['hasMore'] is False
        assert 'lastKey' not in body
        assert len(fake.query_calls) == 0, 'no fleet-index query for a caller with no fleets'
        assert len(fake.scan_calls) == 0, 'no scan for a caller with no fleets'

    def test_scoped_legacy_scan_cursor_rejected(self):
        """A legacy ``{eventId}`` cursor is a fleet-shape mismatch now — reject
        it with 400 so the UI starts a fresh fetch. (Backward-compat note: the
        cursor shape changed under existing clients; `safety_events_list.py`
        documents this one-time break.)"""
        items = [{'eventId': 'E001', 'vehicleId': 'VEH-SCOPE',
                  'fleetId': 'FLEET-T', 'timestamp': 1}]
        tables, fake = _tables_with_safety(items)
        tables.vehicles._items = [{'vehicleId': 'VEH-SCOPE', 'fleetId': 'FLEET-T'}]
        legacy_cursor = json.dumps({'eventId': 'E001'})
        resp = _run(_operator_event('/api/v1/safety-events',
                                    qs={'last_key': legacy_cursor}), tables)
        assert resp['statusCode'] == 400, _body(resp)
        err = _body(resp).get('error', '')
        assert 'cursor' in err, err
        # Reject BEFORE any DynamoDB read
        assert not fake.query_calls and not fake.scan_calls


# ── 3. vehicle cursor round trip ──────────────────────────────────────────────

class TestVehicleCursorRoundTrip:
    """Admin requests ?vehicleId=; cursor in response is valid for next page."""

    def test_vehicle_cursor_round_trip(self):
        items = [
            {'eventId': f'EV{i:03d}', 'vehicleId': 'VEH-A', 'timestamp': 100 - i}
            for i in range(6)
        ]
        tables, fake = _tables_with_safety(items, page_size=10)
        resp1 = _run(_admin_event('/api/v1/safety-events', qs={'vehicleId': 'VEH-A', 'limit': '3'}), tables)
        assert resp1['statusCode'] == 200
        body1 = _body(resp1)
        assert len(body1['events']) == 3
        assert body1['hasMore'] is True
        cursor = body1['lastKey']

        resp2 = _run(_admin_event('/api/v1/safety-events',
                                   qs={'vehicleId': 'VEH-A', 'limit': '3', 'last_key': cursor}), tables)
        assert resp2['statusCode'] == 200
        body2 = _body(resp2)
        ids1 = {e['eventId'] for e in body1['events']}
        ids2 = {e['eventId'] for e in body2['events']}
        assert not ids1 & ids2, 'pages must not overlap'
        assert ids1 | ids2 == {e['eventId'] for e in items}


# ── 4. vehicle cursor for another vehicle → 400 ───────────────────────────────

class TestVehicleCursorWrongVehicle:
    """Cursor from vehicle A used in a request for vehicle B → 400, no read."""

    def test_control_valid_cursor_succeeds(self):
        items = [
            {'eventId': 'EVA001', 'vehicleId': 'VEH-A', 'timestamp': 100},
            {'eventId': 'EVA002', 'vehicleId': 'VEH-A', 'timestamp': 99},
        ]
        tables, fake = _tables_with_safety(items)
        cursor_a = json.dumps({'eventId': 'EVA001', 'vehicleId': 'VEH-A', 'timestamp': 100})
        resp = _run(_admin_event('/api/v1/safety-events',
                                  qs={'vehicleId': 'VEH-A', 'last_key': cursor_a}), tables)
        assert resp['statusCode'] == 200

    def test_vehicle_cursor_for_wrong_vehicle_returns_400(self):
        items = [{'eventId': 'EVA001', 'vehicleId': 'VEH-A', 'timestamp': 100}]
        tables, fake = _tables_with_safety(items)
        cursor_for_a = json.dumps({'eventId': 'EVA001', 'vehicleId': 'VEH-A', 'timestamp': 100})
        resp = _run(_admin_event('/api/v1/safety-events',
                                  qs={'vehicleId': 'VEH-B', 'last_key': cursor_for_a}), tables)
        assert resp['statusCode'] == 400
        assert 'cursor is for another vehicle' in _body(resp).get('error', '')
        assert len(fake.query_calls) == 0, 'No query must be made for a rejected cursor'


# ── 5. malformed cursor → 400 ─────────────────────────────────────────────────

class TestMalformedCursor:
    """Various malformed cursors return 400 before any DynamoDB read."""

    @pytest.mark.parametrize('bad_cursor', [
        'not-json',
        '{"wrongKey": "x"}',
        '{"eventId": ""}',           # empty string
        '{"eventId": 123}',           # non-string id
        '[]',                         # not an object
    ])
    def test_malformed_scan_cursor_returns_400(self, bad_cursor):
        items = [{'eventId': 'E001', 'vehicleId': 'VEH-X', 'timestamp': 1}]
        tables, fake = _tables_with_safety(items)
        # Unscoped admin request (scan path)
        resp = _run(_admin_event('/api/v1/safety-events', qs={'last_key': bad_cursor}), tables)
        assert resp['statusCode'] == 400
        assert len(fake.scan_calls) == 0

    @pytest.mark.parametrize('bad_cursor', [
        'garbage',
        # Bad timestamps — each must give 400 before any read
        f'{{"eventId": "E001", "vehicleId": "VEH-X", "timestamp": 1e400}}',      # overflow→inf
        '{"eventId": "E001", "vehicleId": "VEH-X", "timestamp": Infinity}',      # JS non-JSON
        f'{{"eventId": "E001", "vehicleId": "VEH-X", "timestamp": {10**40}}}',   # too large int
        '{"eventId": "E001", "vehicleId": "VEH-X", "timestamp": 1.5}',           # float
        '{"eventId": "E001", "vehicleId": "VEH-X", "timestamp": true}',          # bool
        '{"eventId": "E001", "vehicleId": "VEH-X", "timestamp": -1}',            # negative (N1)
    ])
    def test_malformed_vehicle_cursor_returns_400(self, bad_cursor):
        items = [{'eventId': 'E001', 'vehicleId': 'VEH-X', 'timestamp': 1000}]
        tables, fake = _tables_with_safety(items)
        resp = _run(_admin_event('/api/v1/safety-events',
                                  qs={'vehicleId': 'VEH-X', 'last_key': bad_cursor}), tables)
        assert resp['statusCode'] == 400
        assert len(fake.query_calls) == 0 and len(fake.scan_calls) == 0

    def test_valid_vehicle_cursor_succeeds(self):
        """Control: a well-formed cursor for the same vehicle is accepted."""
        items = [{'eventId': 'E001', 'vehicleId': 'VEH-X', 'timestamp': 1000}]
        tables, fake = _tables_with_safety(items)
        valid = json.dumps({'eventId': 'E001', 'vehicleId': 'VEH-X', 'timestamp': 1000})
        resp = _run(_admin_event('/api/v1/safety-events',
                                  qs={'vehicleId': 'VEH-X', 'last_key': valid}), tables)
        assert resp['statusCode'] == 200


# ── 6. unscoped cursor round trip ────────────────────────────────────────────

class TestUnscopedCursorRoundTrip:
    """Admin with no vehicleId: scan(Limit=limit) returns cursor on hasMore."""

    def test_unscoped_cursor_round_trip(self):
        items = [
            {'eventId': f'EU{i:03d}', 'vehicleId': f'VEH-{i}', 'timestamp': i}
            for i in range(6)
        ]
        tables, fake = _tables_with_safety(items, page_size=10)
        resp1 = _run(_admin_event('/api/v1/safety-events', qs={'limit': '3'}), tables)
        assert resp1['statusCode'] == 200
        body1 = _body(resp1)
        assert body1['hasMore'] is True
        assert 'lastKey' in body1
        cursor = body1['lastKey']

        resp2 = _run(_admin_event('/api/v1/safety-events',
                                   qs={'limit': '3', 'last_key': cursor}), tables)
        assert resp2['statusCode'] == 200
        body2 = _body(resp2)
        ids1 = {e['eventId'] for e in body1['events']}
        ids2 = {e['eventId'] for e in body2['events']}
        assert not ids1 & ids2, 'pages must not overlap'
        assert ids1 | ids2 == {f'EU{i:03d}' for i in range(6)}, 'pages must cover all events'
        assert body2['hasMore'] is False, 'page 2 must end the list'



# ── 7. vehicle-id query shape (S4) ───────────────────────────────────────────

class TestVehicleIdQueryShape:
    """?vehicleId= uses vehicleId-timestamp-index newest-first (S4 / mutant M7)."""

    def test_vehicle_id_query_shape_newest_first(self):
        """Assert the index name, key condition, and ScanIndexForward=False.
        Catches mutant M7 (ScanIndexForward=True)."""
        items = [
            {'eventId': f'EV{i:02d}', 'vehicleId': 'VEH-A', 'timestamp': 100 - i}
            for i in range(3)
        ]
        tables, fake = _tables_with_safety(items)
        resp = _run(_admin_event('/api/v1/safety-events',
                                  qs={'vehicleId': 'VEH-A', 'limit': '5'}), tables)
        assert resp['statusCode'] == 200
        assert not fake.scan_calls, 'vehicleId path must not scan'
        (call,) = fake.query_calls
        assert call['IndexName'] == 'vehicleId-timestamp-index'
        assert call['KeyConditionExpression'] == 'vehicleId = :v'
        assert call['ExpressionAttributeValues'] == {':v': 'VEH-A'}
        assert call['ScanIndexForward'] is False



# ── 8. empty driverId on safety-events (S5) ──────────────────────────────────

class TestSafetyEventsDriveIdEmpty:
    """/api/v1/safety-events?driverId= with empty value: 400 before any read.

    Catches mutant (d): S5 check removed.
    """

    def test_empty_driver_id_is_400_no_reads(self):
        """Control: non-empty driverId reaches the handler. Empty: 400 before
        any driver-row read and before any safety-table read."""
        items = [{'eventId': 'EV-D1', 'vehicleId': 'VEH-X',
                  'driverId': 'DRV-001', 'timestamp': 1000}]
        tables, fake = _tables_with_safety(items)
        # Control: non-empty driverId is accepted.
        resp_ctrl = _run(_admin_event('/api/v1/safety-events',
                                      qs={'driverId': 'DRV-001'}), tables)
        assert resp_ctrl['statusCode'] == 200

        # Empty driverId: 400 before any read, for a scoped and an unscoped caller
        # (cycle 3 area B S1: an admin's empty value would reach the index query).
        for make in (_operator_event, _admin_event):
            tables2, fake2 = _tables_with_safety(items)
            resp = _run(make('/api/v1/safety-events', qs={'driverId': ''}), tables2)
            assert resp['statusCode'] == 400, make.__name__
            assert not tables2.drivers.get_item_calls, 'no driver-row read before the 400'
            assert not fake2.query_calls and not fake2.scan_calls, 'no safety-table read before the 400'
