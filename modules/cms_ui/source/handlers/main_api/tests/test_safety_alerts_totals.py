# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for GET /api/v1/safety-alerts: total served from the refresher cache.

Spec: .kiro/specs/2026-10-04-cms-adp-convergence-stage2 task 2.4 (part 2).

Properties asserted:

  U2-1  A scoped operator holding FLEET-A and FLEET-B gets total = sum of
        safetyCounts[rng] across both fleet items, for each of 1h/7d/30d.
        Never 24, never 41494, never the 'all' scope figure.

  U2-2  An unknown timeRange falls back to '7d'.

  U2-3  An unscoped (admin) caller with no ?fleetId gets total from the 'all'
        scope item, not from individual fleet items or a prefix scan.

  U2-4  An unscoped caller with ?fleetId=FLEET-B gets FLEET-B's item total,
        not a begins_with prefix scan.

  U2-5  No scan call on the safety-events table carries Select='COUNT' for
        either path.

  U2-6  A stale manifest returns 200 (page still present) with total=null
        and totalUnavailable.reason='stale'.
"""

from __future__ import annotations

import json
import os
import sys
import time
from unittest.mock import MagicMock

import pytest

# ── bootstrap ─────────────────────────────────────────────────────────────────
_HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _HANDLER_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')

_boto3_stub = MagicMock()
_boto3_stub.resource.return_value = MagicMock()
_boto3_stub.client.return_value = MagicMock()
sys.modules.setdefault('boto3', _boto3_stub)

_cache_stub = MagicMock()
_cache_stub.create_cached_dynamodb_client.return_value = MagicMock()
sys.modules.setdefault('cache_client', _cache_stub)

sys.modules.setdefault('event_catalog_helper', MagicMock())

# ── harness imported from sibling test ────────────────────────────────────────
from test_trips_routes_scale import (  # noqa: E402
    _Tables, _CallRecord, _admin_event, _operator_event, _run, _env,
)

import dashboard_aggregates  # noqa: E402

# ── constants ─────────────────────────────────────────────────────────────────
_GEN = 'gen-sa-totals'
_ALL_SCOPE = dashboard_aggregates.ALL_SCOPE
_NOW = time.time()

# Fleet safetyCounts (distinct from 24/41494 and from all_counts)
_FA_COUNTS = {'1h': 10, '7d': 20, '30d': 100}
_FB_COUNTS = {'1h': 5,  '7d': 30, '30d':  94}
_ALL_COUNTS = {'1h': 999, '7d': 12345, '30d': 99999}


# ── _fresh_item (copied from test_dashboard_maintenance_count.py lines 129-140)
def _fresh_item(scope, **kw):
    base = {
        'generationId': _GEN, 'scope': scope,
        'totalTrips': 0, 'totalMiles': 0.0, 'maintenanceAlerts': 0,
        'totalVehicles': 0, 'activeVehicles': 0,
        'safety30d':    {s: 0 for s in dashboard_aggregates.SEVERITIES},
        'safetyCounts': {r: 0 for r in dashboard_aggregates.SAFETY_RANGES},
    }
    if scope == _ALL_SCOPE:
        # W1: all-scope item requires totalFleets and fleetPerformance.
        base['totalFleets'] = 0
        base['fleetPerformance'] = {}
    else:
        base['fleetName'] = scope
    base.update(kw)
    return base


# ── keyed cache fake (by metricKey) ──────────────────────────────────────────
class _KeyedCache:
    """Fake cache table that resolves get_item by metricKey."""

    def __init__(self, name, cache_map):
        self.name = name
        self._map = dict(cache_map)
        self.scan_calls: list[dict] = []
        self.get_item_calls: list[dict] = []

    def get_item(self, **kw):
        self.get_item_calls.append(kw)
        key = kw.get('Key', {}).get('metricKey')
        item = self._map.get(key)
        return {'Item': dict(item)} if item is not None else {}

    def put_item(self, **kw):
        return {}

    def delete_item(self, **kw):
        return {}

    def scan(self, **kw):
        self.scan_calls.append(kw)
        return {'Items': [], 'Count': 0}

    def query(self, **kw):
        return {'Items': [], 'Count': 0}


def _build_cache_map(*, stale=False, include_all=True):
    """Return a metricKey→item dict for the three fleet + all scopes."""
    refresh_time = _NOW - 10 if not stale else _NOW - 99999
    manifest = {
        'generationId': _GEN,
        'refreshedAt': refresh_time,
        'scopes': [_ALL_SCOPE, 'FLEET-A', 'FLEET-B'],
        'notComputed': [],
    }
    m = {dashboard_aggregates.MANIFEST_KEY: manifest}
    m[dashboard_aggregates.item_key(_GEN, 'FLEET-A')] = _fresh_item(
        'FLEET-A', safetyCounts=dict(_FA_COUNTS))
    m[dashboard_aggregates.item_key(_GEN, 'FLEET-B')] = _fresh_item(
        'FLEET-B', safetyCounts=dict(_FB_COUNTS))
    if include_all:
        m[dashboard_aggregates.item_key(_GEN, _ALL_SCOPE)] = _fresh_item(
            _ALL_SCOPE, safetyCounts=dict(_ALL_COUNTS))
    return m


def _tables_two_fleet(*, stale=False, include_all=True):
    """_Tables with FLEET-A + FLEET-B vehicles and a keyed cache."""
    cm = _build_cache_map(stale=stale, include_all=include_all)
    t = _Tables()
    # Vehicles for both fleets so _scoped_vehicle_ids returns non-empty sets.
    t.vehicles = _CallRecord('trs-vehicles', items=[
        {'vehicleId': 'VEH-A-001', 'fleetId': 'FLEET-A'},
        {'vehicleId': 'VEH-B-001', 'fleetId': 'FLEET-B'},
    ])
    t._by_name['trs-vehicles'] = t.vehicles
    t.cache = _KeyedCache('trs-dash-cache', cm)
    t._by_name['trs-dash-cache'] = t.cache
    return t


def _tables_admin(*, stale=False, include_all=True):
    """_Tables for an unscoped admin caller with keyed cache."""
    cm = _build_cache_map(stale=stale, include_all=include_all)
    t = _Tables()
    t.cache = _KeyedCache('trs-dash-cache', cm)
    t._by_name['trs-dash-cache'] = t.cache
    return t


# ══════════════════════════════════════════════════════════════════════════════
# U2-1  Scoped two-fleet operator: total = FLEET-A + FLEET-B
# ══════════════════════════════════════════════════════════════════════════════
class TestScopedTotalsFromRefresher:
    """Two-fleet operator gets total = sum of safetyCounts across both fleets."""

    def _call(self, time_range: str):
        t = _tables_two_fleet()
        ev = _operator_event('/api/v1/safety-alerts',
                             fleet_id='FLEET-A,FLEET-B',
                             qs={'timeRange': time_range})
        resp = _run(ev, t)
        assert resp['statusCode'] == 200
        return json.loads(resp['body']), t

    def test_7d_total_is_fleet_a_plus_fleet_b(self, _env):
        body, _ = self._call('7d')
        expected = _FA_COUNTS['7d'] + _FB_COUNTS['7d']
        assert body['total'] == expected, f"expected {expected}, got {body['total']}"
        assert body['total'] != 24
        assert body['total'] != 41494
        assert body['total'] != _ALL_COUNTS['7d']

    def test_1h_total_is_fleet_a_plus_fleet_b(self, _env):
        body, _ = self._call('1h')
        assert body['total'] == _FA_COUNTS['1h'] + _FB_COUNTS['1h']

    def test_30d_total_is_fleet_a_plus_fleet_b(self, _env):
        body, _ = self._call('30d')
        assert body['total'] == _FA_COUNTS['30d'] + _FB_COUNTS['30d']

    def test_total_pages_matches_total(self, _env):
        body, _ = self._call('7d')
        expected_total = _FA_COUNTS['7d'] + _FB_COUNTS['7d']
        limit = body['limit']
        expected_pages = max(1, (expected_total + limit - 1) // limit)
        assert body['totalPages'] == expected_pages


# ══════════════════════════════════════════════════════════════════════════════
# U2-1b  Scoped two-fleet operator with ?fleetId= → named fleet total only
# ══════════════════════════════════════════════════════════════════════════════

class TestScopedNamedFleetTotal:
    """Two-fleet operator names one fleet → total is that fleet's only.
    Catches mutant M6 (total sums all caller fleets ignoring ?fleetId=)."""

    def test_named_fleet_total_is_that_fleet_only(self, _env):
        t = _tables_two_fleet()
        ev = _operator_event('/api/v1/safety-alerts',
                             fleet_id='FLEET-A,FLEET-B',
                             qs={'timeRange': '7d', 'fleetId': 'FLEET-A'})
        resp = _run(ev, t)
        assert resp['statusCode'] == 200
        body = json.loads(resp['body'])
        assert body['total'] == _FA_COUNTS['7d']                         # 20
        assert body['total'] != _FA_COUNTS['7d'] + _FB_COUNTS['7d']     # not 50


# ══════════════════════════════════════════════════════════════════════════════
# U2-2  Unknown timeRange falls back to 7d
# ══════════════════════════════════════════════════════════════════════════════

class TestUnknownTimeRangeFallback:

    def test_unknown_range_uses_7d_bucket(self, _env):
        t = _tables_two_fleet()
        ev = _operator_event('/api/v1/safety-alerts',
                             fleet_id='FLEET-A,FLEET-B',
                             qs={'timeRange': 'weekly'})
        resp = _run(ev, t)
        assert resp['statusCode'] == 200
        body = json.loads(resp['body'])
        # 'weekly' is not in SAFETY_RANGES; falls back to '7d'
        assert body['total'] == _FA_COUNTS['7d'] + _FB_COUNTS['7d']


# ══════════════════════════════════════════════════════════════════════════════
# U2-3  Unscoped admin, no fleetId → 'all' scope
# ══════════════════════════════════════════════════════════════════════════════

class TestUnscopedNoFleetUsesAllScope:

    def test_no_fleet_param_uses_all_scope_total(self, _env):
        t = _tables_admin()
        ev = _admin_event('/api/v1/safety-alerts', qs={'timeRange': '7d'})
        resp = _run(ev, t)
        assert resp['statusCode'] == 200
        body = json.loads(resp['body'])
        assert body['total'] == _ALL_COUNTS['7d']
        assert body['total'] != _FA_COUNTS['7d'] + _FB_COUNTS['7d']

    def test_fleet_all_param_uses_all_scope_total(self, _env):
        t = _tables_admin()
        ev = _admin_event('/api/v1/safety-alerts', qs={'timeRange': '7d', 'fleetId': 'all'})
        resp = _run(ev, t)
        assert resp['statusCode'] == 200
        body = json.loads(resp['body'])
        assert body['total'] == _ALL_COUNTS['7d']


# ══════════════════════════════════════════════════════════════════════════════
# U2-4  Unscoped admin with ?fleetId=FLEET-B → FLEET-B item, not a prefix
# ══════════════════════════════════════════════════════════════════════════════

class TestUnscopedFleetBUsesFleetBItem:

    def test_fleet_b_total_from_refresher_item(self, _env):
        t = _tables_admin()
        ev = _admin_event('/api/v1/safety-alerts',
                          qs={'timeRange': '7d', 'fleetId': 'FLEET-B'})
        resp = _run(ev, t)
        assert resp['statusCode'] == 200
        body = json.loads(resp['body'])
        # Should be FLEET-B's 7d count, not 'all', not FLEET-A+FLEET-B sum
        assert body['total'] == _FB_COUNTS['7d']
        assert body['total'] != _ALL_COUNTS['7d']
        assert body['total'] != _FA_COUNTS['7d'] + _FB_COUNTS['7d']

    def test_no_count_scan_on_safety_table_unscoped(self, _env):
        """No Select='COUNT' scan on the safety table for unscoped path."""
        t = _tables_admin()
        ev = _admin_event('/api/v1/safety-alerts', qs={'timeRange': '7d'})
        resp = _run(ev, t)
        assert resp['statusCode'] == 200
        count_scans = [c for c in t.safety.scan_calls if c.get('Select') == 'COUNT']
        assert count_scans == [], f"Unexpected COUNT scans: {count_scans}"
        non_count_scans = [c for c in t.safety.scan_calls if c.get('Select') != 'COUNT']
        assert len(non_count_scans) > 0, "Safety table scan expected but not called"


# ══════════════════════════════════════════════════════════════════════════════
# U2-5  No Select='COUNT' on safety table for scoped path
# ══════════════════════════════════════════════════════════════════════════════

class TestNoCountScanScopedPath:

    def test_no_count_scan_on_safety_table_scoped(self, _env):
        t = _tables_two_fleet()
        ev = _operator_event('/api/v1/safety-alerts',
                             fleet_id='FLEET-A,FLEET-B',
                             qs={'timeRange': '7d'})
        resp = _run(ev, t)
        assert resp['statusCode'] == 200
        # The safety table is 'trs-safety'; check no COUNT scan was issued
        count_scans = [c for c in t.safety.scan_calls if c.get('Select') == 'COUNT']
        assert count_scans == [], f"Unexpected COUNT scans: {count_scans}"
        assert len(t.safety.query_calls) > 0, "Safety table vehicle query expected but not called"


# ══════════════════════════════════════════════════════════════════════════════
# U2-6  Stale manifest → 200, total=null, totalUnavailable.reason='stale'
# ══════════════════════════════════════════════════════════════════════════════

class TestRefresherMiss:

    def test_control_fresh_manifest_returns_total(self, _env):
        """Control: fresh cache returns a non-null total (proves the path works)."""
        t = _tables_two_fleet(stale=False)
        ev = _operator_event('/api/v1/safety-alerts',
                             fleet_id='FLEET-A,FLEET-B',
                             qs={'timeRange': '7d'})
        resp = _run(ev, t)
        assert resp['statusCode'] == 200
        body = json.loads(resp['body'])
        assert body['total'] is not None
        assert body['total'] == _FA_COUNTS['7d'] + _FB_COUNTS['7d']

    def test_stale_manifest_total_null_page_present(self, _env):
        t = _tables_two_fleet(stale=True)
        ev = _operator_event('/api/v1/safety-alerts',
                             fleet_id='FLEET-A,FLEET-B',
                             qs={'timeRange': '7d'})
        resp = _run(ev, t)
        assert resp['statusCode'] == 200, f"Expected 200, got {resp['statusCode']}"
        body = json.loads(resp['body'])
        assert body['total'] is None, f"Expected null total, got {body['total']}"
        assert body['totalPages'] is None
        assert 'totalUnavailable' in body
        assert body['totalUnavailable']['reason'] == 'stale'
        assert 'alerts' in body  # page still returned

    def test_stale_manifest_unscoped_total_null(self, _env):
        """Control + stale for unscoped path."""
        # Control: fresh
        t = _tables_admin(stale=False)
        ev = _admin_event('/api/v1/safety-alerts', qs={'timeRange': '7d'})
        resp = _run(ev, t)
        assert resp['statusCode'] == 200
        body = json.loads(resp['body'])
        assert body['total'] == _ALL_COUNTS['7d']

        # Stale
        t2 = _tables_admin(stale=True)
        resp2 = _run(ev, t2)
        assert resp2['statusCode'] == 200
        body2 = json.loads(resp2['body'])
        assert body2['total'] is None
        assert body2['totalPages'] is None   # catches M8 (totalPages 1 on miss)
        assert body2['totalUnavailable']['reason'] == 'stale'
        assert 'alerts' in body2



# ══════════════════════════════════════════════════════════════════════════════
# W3 (decision 2): a scoped operator with 'FLEET-A,all' reads only FLEET-A
# ══════════════════════════════════════════════════════════════════════════════

class TestFleetAAllClaimSafetyTotal:
    """W3/n7: A scoped operator with 'FLEET-A,all' gets FLEET-A's total only.

    The 'all' cache key is never fetched (decision 2 — a scoped caller must
    never read the platform-wide 'all' item).
    """

    def test_fleet_a_plus_all_serves_fleet_a_total_only(self, _env):
        t = _tables_two_fleet()
        ev = _operator_event('/api/v1/safety-alerts',
                             fleet_id='FLEET-A,all',
                             qs={'timeRange': '7d'})
        resp = _run(ev, t)
        assert resp['statusCode'] == 200, resp
        body = json.loads(resp['body'])
        # FLEET-A's figure, not the platform-wide total.
        assert body['total'] == _FA_COUNTS['7d'], (
            f"expected {_FA_COUNTS['7d']}, got {body['total']}")
        assert body['total'] != _ALL_COUNTS['7d'], (
            "total must not be the platform-wide 'all' figure")
        # The 'all' cache key was never fetched.
        all_key = dashboard_aggregates.item_key(_GEN, _ALL_SCOPE)
        fetched_keys = [kw.get('Key', {}).get('metricKey')
                        for kw in t.cache.get_item_calls]
        assert all_key not in fetched_keys, (
            f"'all' cache key must not be fetched for a FLEET-A,all claim; "
            f"keys fetched: {fetched_keys!r}")


# ══════════════════════════════════════════════════════════════════════════════
# U2-7  A refresher miss keeps the page: same rows as with a fresh cache
# ══════════════════════════════════════════════════════════════════════════════
# `'alerts' in body` above is presence only: the fakes there hold no events, so
# an empty page passes either way. Mutations u6/u6b (the miss drops the page)
# were caught only by older suites whose MagicMock cache always misses.

_PAGE_EVENTS = [
    {'eventId': 'EV-A1', 'vehicleId': 'VEH-A-001', 'timestamp': int(_NOW) - 60, 'severity': 'high'},
    {'eventId': 'EV-B1', 'vehicleId': 'VEH-B-001', 'timestamp': int(_NOW) - 120, 'severity': 'low'},
]


class _SafetyByVehicle(_CallRecord):
    """Safety table: a query returns only the queried vehicle's events."""

    def query(self, **kw):
        self.query_calls.append(kw)
        v = kw.get('ExpressionAttributeValues', {}).get(':v')
        rows = [dict(i) for i in self._items if i.get('vehicleId') == v]
        return {'Items': rows, 'Count': len(rows)}


def _with_events(t):
    t.safety = _SafetyByVehicle('trs-safety', items=_PAGE_EVENTS)
    t._by_name['trs-safety'] = t.safety
    return t


class TestRefresherMissKeepsPage:

    def _body(self, tables, event):
        resp = _run(event, tables)
        assert resp['statusCode'] == 200
        return json.loads(resp['body'])

    def test_scoped_miss_returns_the_same_page(self, _env):
        ev = _operator_event('/api/v1/safety-alerts', fleet_id='FLEET-A,FLEET-B',
                             qs={'timeRange': '7d'})
        fresh = self._body(_with_events(_tables_two_fleet(stale=False)), ev)
        # Control: the fresh page holds both fleets' events and a total.
        assert [a['eventId'] for a in fresh['alerts']] == ['EV-A1', 'EV-B1']
        assert fresh['total'] == _FA_COUNTS['7d'] + _FB_COUNTS['7d']
        stale = self._body(_with_events(_tables_two_fleet(stale=True)), ev)
        assert stale['total'] is None
        assert stale['alerts'] == fresh['alerts']
        assert stale['hasNextPage'] == fresh['hasNextPage']

    def test_unscoped_miss_returns_the_same_page(self, _env):
        ev = _admin_event('/api/v1/safety-alerts', qs={'timeRange': '7d'})
        fresh = self._body(_with_events(_tables_admin(stale=False)), ev)
        assert sorted(a['eventId'] for a in fresh['alerts']) == ['EV-A1', 'EV-B1']
        assert fresh['total'] == _ALL_COUNTS['7d']
        stale = self._body(_with_events(_tables_admin(stale=True)), ev)
        assert stale['total'] is None
        assert stale['alerts'] == fresh['alerts']



# ══════════════════════════════════════════════════════════════════════════════
# W1 (decision 1): ?fleetId= naming an unlisted fleet → not_computed, page served
# Catches mutants (a) drop skip_unlisted=False on unscoped path,
#                  (b) drop skip_unlisted=False on scoped path.
# ══════════════════════════════════════════════════════════════════════════════

_FLEET_NEW_EVENT = {'eventId': 'EV-NEW-1', 'vehicleId': 'VEH-NEW-001',
                    'timestamp': int(_NOW) - 60, 'severity': 'low'}
_FLEET_C_EVENT   = {'eventId': 'EV-C-1',   'vehicleId': 'VEH-C-001',
                    'timestamp': int(_NOW) - 60, 'severity': 'low'}


def _build_cache_map_fleet_a_only():
    """Cache map listing only FLEET-A (FLEET-NEW and FLEET-C are unlisted)."""
    manifest = {
        'generationId': _GEN,
        'refreshedAt': _NOW - 10,
        'scopes': [_ALL_SCOPE, 'FLEET-A'],
        'notComputed': [],
    }
    m = {dashboard_aggregates.MANIFEST_KEY: manifest}
    m[dashboard_aggregates.item_key(_GEN, 'FLEET-A')] = _fresh_item(
        'FLEET-A', safetyCounts=dict(_FA_COUNTS))
    m[dashboard_aggregates.item_key(_GEN, _ALL_SCOPE)] = _fresh_item(
        _ALL_SCOPE, safetyCounts=dict(_ALL_COUNTS))
    return m


class TestUnlistedFleetNotComputed:
    """?fleetId= naming a fleet absent from the manifest: total/totalPages null,
    page still served, totalUnavailable.reason='not_computed' and scope is the
    named fleet.  The "all my fleets" request silently skips the unlisted fleet
    and returns the listed fleet's figure.
    """

    def test_admin_unlisted_fleet_total_null_page_served(self, _env):
        """Admin ?fleetId=FLEET-NEW (unlisted): 200, page present, total null.

        Control: ?fleetId=FLEET-A (listed) returns total == _FA_COUNTS['7d'].
        Catches mutant (a): drop skip_unlisted=False on unscoped path.
        """
        cm = _build_cache_map_fleet_a_only()
        t = _Tables()
        t.safety = _CallRecord('trs-safety', items=[dict(_FLEET_NEW_EVENT)])
        t._by_name['trs-safety'] = t.safety
        t.cache = _KeyedCache('trs-dash-cache', cm)
        t._by_name['trs-dash-cache'] = t.cache

        # Control: FLEET-A is listed and returns a total.
        ctrl = _run(_admin_event('/api/v1/safety-alerts',
                                 qs={'timeRange': '7d', 'fleetId': 'FLEET-A'}), t)
        assert ctrl['statusCode'] == 200
        assert json.loads(ctrl['body'])['total'] == _FA_COUNTS['7d']

        # FLEET-NEW is unlisted: total/totalPages null, page served.
        resp = _run(_admin_event('/api/v1/safety-alerts',
                                 qs={'timeRange': '7d', 'fleetId': 'FLEET-NEW'}), t)
        assert resp['statusCode'] == 200
        body = json.loads(resp['body'])
        assert body['total'] is None
        assert body['totalPages'] is None
        assert 'totalUnavailable' in body
        assert body['totalUnavailable']['reason'] == 'not_computed'
        assert body['totalUnavailable']['scope'] == 'FLEET-NEW'
        assert len(body['alerts']) > 0, 'page must carry the matching events'

    def test_operator_unlisted_named_fleet_total_null_page_served(self, _env):
        """Operator FLEET-A,FLEET-C asks ?fleetId=FLEET-C (unlisted): total null.

        Same operator with no ?fleetId= gets FLEET-A's total (skip).
        Catches mutant (b): drop skip_unlisted=False on scoped path.
        """
        cm = _build_cache_map_fleet_a_only()
        t = _Tables()
        t.vehicles = _CallRecord('trs-vehicles', items=[
            {'vehicleId': 'VEH-A-001', 'fleetId': 'FLEET-A'},
            {'vehicleId': 'VEH-C-001', 'fleetId': 'FLEET-C'},
        ])
        t._by_name['trs-vehicles'] = t.vehicles
        t.safety = _SafetyByVehicle('trs-safety', items=[dict(_FLEET_C_EVENT)])
        t._by_name['trs-safety'] = t.safety
        t.cache = _KeyedCache('trs-dash-cache', cm)
        t._by_name['trs-dash-cache'] = t.cache

        # Control: no ?fleetId= → all my fleets; FLEET-C skipped, FLEET-A total.
        ctrl = _run(_operator_event('/api/v1/safety-alerts',
                                    fleet_id='FLEET-A,FLEET-C',
                                    qs={'timeRange': '7d'}), t)
        assert ctrl['statusCode'] == 200
        ctrl_body = json.loads(ctrl['body'])
        assert ctrl_body['total'] == _FA_COUNTS['7d'], (
            f"skip: expected {_FA_COUNTS['7d']}, got {ctrl_body['total']}")

        # ?fleetId=all also means "all my fleets" (index.py
        # _deny_requested_fleet_out_of_scope): the skip, not a null total
        # (cycle 3 area B S2, mutant P3).
        all_resp = _run(_operator_event('/api/v1/safety-alerts',
                                        fleet_id='FLEET-A,FLEET-C',
                                        qs={'timeRange': '7d', 'fleetId': 'all'}), t)
        assert all_resp['statusCode'] == 200
        assert json.loads(all_resp['body'])['total'] == _FA_COUNTS['7d']

        # ?fleetId=FLEET-C (unlisted): total/totalPages null, page served.
        resp = _run(_operator_event('/api/v1/safety-alerts',
                                    fleet_id='FLEET-A,FLEET-C',
                                    qs={'timeRange': '7d', 'fleetId': 'FLEET-C'}), t)
        assert resp['statusCode'] == 200
        body = json.loads(resp['body'])
        assert body['total'] is None
        assert body['totalPages'] is None
        assert 'totalUnavailable' in body
        assert body['totalUnavailable']['reason'] == 'not_computed'
        assert body['totalUnavailable']['scope'] == 'FLEET-C'
        assert len(body['alerts']) > 0, 'page must carry the matching events'
