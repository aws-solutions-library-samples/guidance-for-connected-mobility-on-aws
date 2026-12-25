# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red tests for D12 call-shape and FI-cache-shape invariants.

Spec: ``.kiro/specs/2026-10-04-cms-adp-convergence-stage2/`` D12 and tasks 2.1/2.2.

These tests pin the D12 invariants and the FI-cache-shape 503-reason properties
that tasks 2.1, 2.2 and S6 implement in ``main_api/index.py``. They were written
red as ``xfail(strict=True)``; every one now passes with its decorator removed
(D12-3's two last, in S6.4).

Properties asserted (one or more tests per invariant):

  D12-1  ``GET /api/v1/dashboard/metrics`` makes no unbounded ``Scan`` on the
         trips table.  (index.py currently calls trips_table.scan() at ~line
         4913.)  Implementing task: 2.1.

  D12-2  ``GET /api/v1/trips?driverId=`` queries via ``driverId-index`` with a
         ``KeyConditionExpression``.  (index.py currently calls
         trips_table.scan() with FilterExpression at ~line 4709.)
         Implementing task: 2.2.

  D12-3  ``GET /api/v1/trips`` with no ``vehicleId`` returns a fleet-scoped,
         paginated page via ``fleetId-startTime-index``, not a per-vehicle
         loop.  Implementing task: S6 (2.2's fleet half). One query per request
         holds for a one-fleet caller; several fleets are a merge, tested in
         ``main_api/test_trips_fleet_scope.py``.

  D12-4  ``GET /api/v1/trips/count`` makes no ``Scan`` on the trips table for
         an admin caller; the count is served from the precomputed cache.
         Implementing task: 2.1.

  D12-5  ``GET /api/v1/dashboard/metrics`` makes no ``Scan`` on the
         maintenance-alerts table; the count is served from the precomputed
         cache (fixes the "35% of 9,270" single-page defect).
         Implementing task: 2.1.

  2.1-A  A cache miss on ``GET /api/v1/dashboard/metrics`` returns 503 with
         ``reason="not_computed"`` — never a silent 200 with zero counts.
         Implementing task: 2.1.

  2.1-B  A cache miss returns 503 with ``reason="stale"`` when the cached item
         is too old (freshness bound violated).  Implementing task: 2.1.

  2.1-C  A cache miss returns 503 with ``reason="unexpected_shape"`` when the
         manifest item exists but has the wrong schema.  Implementing task: 2.1.

  2.1-D  A cache miss returns 503 with ``reason="read_failed"`` when the cache
         table raises on ``get_item``.  Implementing task: 2.1.

  2.1-E  A request never mixes a manifest from generation N with items from
         generation N−1: if the manifest points to gen-002 but the gen-002 items
         do not exist, the response is a 503 with a reason (never silently serving
         gen-001 data).  A 200 that carries gen-002's id must carry gen-002's
         figures (not gen-001's 99 trips / 9,999 miles).
         Implementing task: 2.1.

  2.1-F  A per-scope failure (one fleet's cache items raise) does not propagate
         to other scopes — the failing fleet returns a 503, all others return 200.
         Both requests are driven through the same ``_SelectiveCache`` so a
         poisoned-state propagation bug is caught.  Implementing task: 2.1.

All tests assert on *call shape* (index name, KeyConditionExpression, status
code, body.reason) and never on latency, making every test deterministic.

Run from ``~/connected-mobility-guidance-on-aws/``::

    .venv/bin/python \\
        -m pytest modules/cms_ui/source/handlers/main_api/tests/test_trips_routes_scale.py -q
"""

from __future__ import annotations

import json
import os
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

_TASK_2_1 = 'cms-adp-convergence-stage2 task 2.1'
_TASK_2_2 = 'cms-adp-convergence-stage2 task 2.2'

# ── Bootstrap ─────────────────────────────────────────────────────────────────
# The module-level stubs must be in sys.modules before index is first imported.
# setdefault is idempotent: it wins only when nothing else won first (e.g. when
# test_connected_services_routes.py already loaded these stubs).
_HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _HANDLER_DIR)

# AWS_REGION and REDIS_ENDPOINT are read at index module-level (lines 54–56);
# they must be present before the first import, so we use setdefault here.
# All other env vars are set per test via the _env monkeypatch fixture below.
os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')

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

import index  # noqa: E402  # already imported if sibling tests ran first

# ── Per-test env vars (monkeypatch, never at module import) ───────────────────
_TABLE_ENV = {
    'TRIPS_TABLE_NAME': 'trs-trips',
    'VEHICLES_TABLE_NAME': 'trs-vehicles',
    'SAFETY_EVENTS_TABLE_NAME': 'trs-safety',
    'MAINTENANCE_ALERTS_TABLE_NAME': 'trs-maint',
    'DRIVERS_TABLE_NAME': 'trs-drivers',
    'FLEETS_TABLE_NAME': 'trs-fleets',
    'DASHBOARD_METRICS_CACHE_TABLE': 'trs-dash-cache',
    'SERVICE_HISTORY_TABLE_NAME': 'trs-service',
    'FLEET_ENROLLMENT_TABLE_NAME': 'trs-enrollment',
    'DEPLOYMENT_STAGE': 'test',
    'USER_POOL_ID': 'us-east-1_TEST',
    'DRIVER_SELF_GUARD_ENABLED': 'false',
}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    """Set all test-specific env vars via monkeypatch (never at module import).

    Also strips real AWS credentials and points every client at an unreachable
    endpoint, as the sibling CMS backfill and roster tests do, so a test whose
    fake is bypassed fails on a connection error instead of reaching AWS.
    """
    for key in [k for k in os.environ if k.startswith("AWS_")]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")
    for key, val in _TABLE_ENV.items():
        monkeypatch.setenv(key, val)


# ── Shared fakes ──────────────────────────────────────────────────────────────

class _CallRecord:
    """Records every scan() and query() call made on a fake DynamoDB table."""
    def __init__(self, name: str, items: list | None = None,
                 raise_on_scan: bool = False, raise_on_get_item: bool = False,
                 raise_on_query: bool = False):
        self.name = name
        self._items = items or []
        self._raise_on_scan = raise_on_scan
        self._raise_on_get_item = raise_on_get_item
        self._raise_on_query = raise_on_query
        self.scan_calls: list[dict] = []
        self.query_calls: list[dict] = []
        self.get_item_calls: list[dict] = []

    def scan(self, **kw):
        self.scan_calls.append(kw)
        if self._raise_on_scan:
            raise RuntimeError(f"simulated scan failure on {self.name}")
        return {'Items': list(self._items), 'Count': len(self._items)}

    def query(self, **kw):
        self.query_calls.append(kw)
        if self._raise_on_query:
            raise RuntimeError(f"simulated query failure on {self.name}")
        return {'Items': list(self._items), 'Count': len(self._items)}

    def get_item(self, **kw):
        self.get_item_calls.append(kw)
        if self._raise_on_get_item:
            raise RuntimeError(f"simulated get_item failure on {self.name}")
        return {}

    def put_item(self, **kw):
        return {}

    def delete_item(self, **kw):
        return {}

    def update_item(self, **kw):
        return {}


class _Tables:
    """A set of fake DynamoDB tables wired to an index.dynamodb replacement."""
    def __init__(self, *, cache_item=None, raise_on_cache_get=False,
                 cache_keys=None, data_tables_raise=False):
        self.trips = _CallRecord('trs-trips',
                                 raise_on_scan=data_tables_raise,
                                 raise_on_query=data_tables_raise)
        self.vehicles = _CallRecord('trs-vehicles',
                                    items=[{'vehicleId': 'VEH-T-001', 'fleetId': 'FLEET-T'}],
                                    raise_on_scan=data_tables_raise,
                                    raise_on_query=data_tables_raise)
        self.fleets = _CallRecord('trs-fleets',
                                  items=[{'fleetId': 'FLEET-T', 'name': 'Test Fleet'}])
        self.safety = _CallRecord('trs-safety',
                                  raise_on_scan=data_tables_raise,
                                  raise_on_query=data_tables_raise)
        self.maint = _CallRecord('trs-maint',
                                 raise_on_scan=data_tables_raise,
                                 raise_on_query=data_tables_raise)
        self.drivers = _CallRecord('trs-drivers',
                                   items=[{'driverId': 'DRV-001', 'fleetId': 'FLEET-T'}])
        self.cache = _CacheTable('trs-dash-cache',
                                 cache_item=cache_item,
                                 raise_on_get=raise_on_cache_get,
                                 items_by_key=cache_keys)
        self._by_name = {
            'trs-trips': self.trips,
            'trs-vehicles': self.vehicles,
            'trs-fleets': self.fleets,
            'trs-safety': self.safety,
            'trs-maint': self.maint,
            'trs-drivers': self.drivers,
            'trs-dash-cache': self.cache,
        }
        self.resource = MagicMock()
        # A table not named above is recorded too, so a read of it is visible
        # (cycle 3, area A S1).
        self.extra: dict = {}
        self.resource.Table.side_effect = lambda n: (
            self._by_name.get(n) or self.extra.setdefault(n, _CallRecord(n)))

    def data_reads(self):
        """(table, op) for every scan or query on any table except the cache."""
        tables = [t for n, t in self._by_name.items() if n != 'trs-dash-cache']
        tables += list(self.extra.values())
        return [(t.name, op) for t in tables
                for op, calls in (('scan', t.scan_calls), ('query', t.query_calls))
                if calls]


class _CacheTable:
    """Fake DASHBOARD_METRICS_CACHE_TABLE with configurable response."""
    def __init__(self, name: str, cache_item=None, raise_on_get: bool = False,
                 items_by_key: dict | None = None):
        self.name = name
        self._item = cache_item
        self._raise_on_get = raise_on_get
        self._items_by_key = items_by_key
        self.get_item_calls: list[dict] = []
        self.put_item_calls: list[dict] = []

    def get_item(self, **kw):
        self.get_item_calls.append(kw)
        if self._raise_on_get:
            raise RuntimeError("simulated cache read failure")
        if self._items_by_key is not None:
            metric_key = (kw.get('Key') or {}).get('metricKey')
            item = self._items_by_key.get(metric_key)
            return {'Item': dict(item)} if item else {}
        if self._item is not None:
            return {'Item': dict(self._item)}
        return {}

    def put_item(self, **kw):
        self.put_item_calls.append(kw)
        return {}

    def scan(self, **kw):
        return {'Items': [], 'Count': 0}

    def query(self, **kw):
        return {'Items': [], 'Count': 0}

    def delete_item(self, **kw):
        return {}


_DA_MANIFEST_KEY = 'dashboard_metrics_manifest'
_DA_ALL_SCOPE = 'all'


def _fresh_cache_keys(gen_id='g-fix4', fleet_ids=('FLEET-A', 'FLEET-B')):
    """Return an items_by_key dict with a fresh manifest + scope items.

    Includes W1 fields (totalFleets, fleetPerformance, fleetName) per step 4:
    ``_check_item`` requires them on the all-scope and fleet-scope items
    respectively.
    """
    now = int(time.time())
    scopes = [_DA_ALL_SCOPE] + list(fleet_ids)
    keys = {}
    keys[_DA_MANIFEST_KEY] = {
        'metricKey': _DA_MANIFEST_KEY,
        'generationId': gen_id,
        'refreshedAt': now - 60,       # 60 s old — well within MAX_AGE_S=5400
        'scopes': scopes,
        'notComputed': [],
        'previous': None,
    }
    base = {
        'totalTrips': 10, 'totalMiles': 200.0, 'maintenanceAlerts': 5,
        'totalVehicles': 8, 'activeVehicles': 6,
        'safety30d':    {'critical': 1, 'high': 2, 'medium': 3, 'low': 4},
        'safetyCounts': {'1h': 1, '7d': 5, '30d': 10},
    }
    for scope in scopes:
        row = dict(base)
        row['generationId'] = gen_id
        row['scope'] = scope
        row['metricKey'] = f'dashboard_metrics#{gen_id}#{scope}'
        if scope == _DA_ALL_SCOPE:
            # W1: all-scope item requires totalFleets and fleetPerformance.
            row['totalFleets'] = len(fleet_ids)
            row['fleetPerformance'] = {
                fid: {'fleetId': fid, 'name': f'Fleet {fid}', 'totalVehicles': 4}
                for fid in fleet_ids
            }
        else:
            # W1: fleet-scope item requires fleetName.
            row['fleetName'] = f'Fleet {scope}'
        keys[row['metricKey']] = row
    return keys


def _admin_event(path, method='GET', qs=None):
    return {
        'httpMethod': method,
        'path': path,
        'body': None,
        'requestContext': {'authorizer': {'claims': {
            'cognito:groups': 'platform-admin',
            'email': 'admin@example.com',
        }}},
        'queryStringParameters': qs or {},
        'pathParameters': None,
        'headers': {},
    }


def _operator_event(path, method='GET', fleet_id='FLEET-T', qs=None):
    return {
        'httpMethod': method,
        'path': path,
        'body': None,
        'requestContext': {'authorizer': {'claims': {
            'cognito:groups': 'fleet-operator',
            'custom:fleetIds': fleet_id,
            'email': 'op@example.com',
        }}},
        'queryStringParameters': qs or {},
        'pathParameters': None,
        'headers': {},
    }


def _run(event, tables: _Tables):
    with patch.object(index, 'dynamodb', tables.resource), \
            patch.object(index, '_get_redis', return_value=None):
        return index.handler(event, {})


def _fleet_key_value(query_call: dict) -> str | None:
    """Extract the fleetId value bound in a fleet-index query, or None.

    Handles both the low-level API (explicit ExpressionAttributeValues) and the
    boto3 fluent API (ConditionBase expression object passed as
    KeyConditionExpression).  Returns the first string value that looks like a
    fleet ID (starts with 'FLEET-'), or None if it cannot be found.
    """
    # Case 1: low-level API — ExpressionAttributeValues passed explicitly.
    eav = query_call.get('ExpressionAttributeValues', {})
    for v in eav.values():
        if isinstance(v, str) and v.startswith('FLEET-'):
            return v
    # Case 2: boto3 fluent API — ConditionBase needs serialisation.
    kce = query_call.get('KeyConditionExpression')
    if kce is None:
        return None
    try:
        from boto3.dynamodb.conditions import ConditionExpressionBuilder  # noqa: PLC0415
        expr = ConditionExpressionBuilder().build_expression(kce)
        for v in expr.attribute_value_placeholders.values():
            if isinstance(v, str) and v.startswith('FLEET-'):
                return v
    except Exception:  # noqa: BLE001
        pass
    return None


# ══════════════════════════════════════════════════════════════════════════════
# D12-1: dashboard/metrics must not scan trips
# ══════════════════════════════════════════════════════════════════════════════

def test_dashboard_metrics_no_trips_scan():
    """``GET /api/v1/dashboard/metrics`` must never call ``trips_table.scan()``
    or ``trips_table.query()`` on the 200 path (admin and two-fleet operator).

    The no-scan guard is vacuous when the cache is empty (the route 503s before
    touching the trips table). This test serves a fresh, valid manifest and scope
    items so the route reaches 200, then confirms no scan or query ran against
    any table but the cache (trips, vehicles, safety, maintenance, fleets,
    drivers, and any other table the route opens). A fake that raises on
    scan/query would propagate as a 500 if called.
    """
    cache_keys = _fresh_cache_keys()
    for label, event in [
        ('admin',    _admin_event('/api/v1/dashboard/metrics')),
        ('operator', _operator_event('/api/v1/dashboard/metrics',
                                     fleet_id='FLEET-A,FLEET-B')),
    ]:
        tables = _Tables(cache_keys=cache_keys, data_tables_raise=True)
        resp = _run(event, tables)
        assert resp['statusCode'] == 200, f'{label}: {resp}'
        assert not tables.trips.scan_calls, (
            f'{label}: dashboard/metrics must not scan trips table (D12) — '
            + _TASK_2_1
        )
        assert not tables.trips.query_calls, (
            f'{label}: dashboard/metrics must not query trips table — ' + _TASK_2_1)
        assert not tables.vehicles.scan_calls, (
            f'{label}: dashboard/metrics must not scan vehicles table — ' + _TASK_2_1)
        assert not tables.vehicles.query_calls, (
            f'{label}: dashboard/metrics must not query vehicles table — ' + _TASK_2_1)
        assert not tables.safety.scan_calls, (
            f'{label}: dashboard/metrics must not scan safety table — ' + _TASK_2_1)
        assert not tables.safety.query_calls, (
            f'{label}: dashboard/metrics must not query safety table — ' + _TASK_2_1)
        assert not tables.maint.scan_calls, (
            f'{label}: dashboard/metrics must not scan maint table — ' + _TASK_2_1)
        assert not tables.maint.query_calls, (
            f'{label}: dashboard/metrics must not query maint table — ' + _TASK_2_1)
        assert tables.data_reads() == [], (
            f'{label}: no data table, fleets and drivers included — ' + _TASK_2_1)


# ══════════════════════════════════════════════════════════════════════════════
# D12-2: driverId trips route must use driverId-index (not a scan)
# ══════════════════════════════════════════════════════════════════════════════

def test_driverid_trips_uses_driverid_index():
    """``GET /api/v1/trips?driverId=`` must query using ``driverId-index``
    with a KeyConditionExpression, not a Scan with FilterExpression.

    D12: "GET /api/v1/trips?driverId= uses the existing driverId-index."

    Currently (pre-Group-2), index.py calls trips_table.scan(FilterExpression=...)
    at ~line 4709 rather than trips_table.query(IndexName='driverId-index').
    """
    tables = _Tables()
    # Add a driver row so the scope check passes. Fixture change at the flip
    # (task 2.2, 2026-10-07): `_CallRecord.get_item` returns no item, so the
    # driver row is served by get_item here; the route refuses a scoped caller
    # whose driver has no row, and this test must reach the trips read.
    tables.drivers._items = [{'driverId': 'DRV-001', 'fleetId': 'FLEET-T'}]
    tables.drivers.get_item = lambda **kw: {'Item': {'driverId': 'DRV-001', 'fleetId': 'FLEET-T'}}
    tables.vehicles._items = [{'vehicleId': 'VEH-T-001', 'fleetId': 'FLEET-T'}]

    resp = _run(_operator_event('/api/v1/trips', qs={'driverId': 'DRV-001'}), tables)
    assert resp['statusCode'] == 200, resp

    # Must NOT have called trips.scan at all.
    assert not tables.trips.scan_calls, (
        "GET /api/v1/trips?driverId= must not call trips_table.scan() — "
        "it currently does (line ~4709) — " + _TASK_2_2
    )

    # Must have called trips.query with the correct index.
    assert tables.trips.query_calls, (
        "GET /api/v1/trips?driverId= must call trips_table.query() — " + _TASK_2_2
    )
    index_names = [c.get('IndexName') for c in tables.trips.query_calls]
    assert 'driverId-index' in index_names, (
        "trips query for driverId must use IndexName='driverId-index', "
        f"got {index_names!r} — " + _TASK_2_2
    )


# ══════════════════════════════════════════════════════════════════════════════
# 2.1-A: cache miss → 503 with reason "not_computed"
# ══════════════════════════════════════════════════════════════════════════════

def test_dashboard_cache_miss_returns_503_not_computed():
    """A cold cache (no manifest item in DASHBOARD_METRICS_CACHE_TABLE) must
    cause ``GET /api/v1/dashboard/metrics`` to return 503 with
    ``reason="not_computed"`` — never a 200 with silently zeroed counts.

    Task 2.1 / D12: "A miss answers 503 within a second with a reason
    (not_computed, stale, unexpected_shape, read_failed) rather than a 504 or
    a silent zero. This is the property that matters most here: the dashboard's
    maintenance count is wrong today, showing about 35% of 9,270 alerts from a
    single scan page, so a route that under-reports silently is the defect class
    being fixed, not an acceptable fallback."
    """
    # Cache table returns no item (cold cache / not yet computed).
    tables = _Tables(cache_item=None)
    resp = _run(_admin_event('/api/v1/dashboard/metrics'), tables)
    assert resp['statusCode'] == 503, (
        "dashboard/metrics with empty cache must return 503 (not_computed), "
        f"got {resp['statusCode']} — " + _TASK_2_1
    )
    body = json.loads(resp['body'])
    reason = body.get('reason', '')
    assert reason == 'not_computed', (
        f"503 reason must be 'not_computed', got {reason!r} — " + _TASK_2_1
    )


# ══════════════════════════════════════════════════════════════════════════════
# 2.1-B: stale cached item → 503 with reason "stale"
# ══════════════════════════════════════════════════════════════════════════════

def test_dashboard_stale_cache_returns_503_stale():
    """A cached aggregate that is older than the freshness bound must cause
    ``GET /api/v1/dashboard/metrics`` to return 503 with ``reason="stale"``.

    Task 2.1 / D12: "a miss answers 503 within a second, with a reason —
    not_computed, stale, unexpected_shape, read_failed."
    """
    # A manifest item whose refreshedAt is 2 hours ago (well past any reasonable bound).
    stale_item = {
        'metricKey': 'dashboard_metrics_manifest',
        'generationId': 'gen-001',
        'refreshedAt': int(time.time()) - 7200,  # 2 hours old
        'scopes': [_DA_ALL_SCOPE],
        'notComputed': [],
        'totalTrips': 42,
        'totalMiles': 1000,
    }
    tables = _Tables(cache_item=stale_item)
    resp = _run(_admin_event('/api/v1/dashboard/metrics'), tables)
    assert resp['statusCode'] == 503, (
        "dashboard/metrics with stale cache must return 503 (stale), "
        f"got {resp['statusCode']} — " + _TASK_2_1
    )
    body = json.loads(resp['body'])
    reason = body.get('reason', '')
    assert reason == 'stale', (
        f"503 reason must be 'stale', got {reason!r} — " + _TASK_2_1
    )


# ══════════════════════════════════════════════════════════════════════════════
# 2.1-C: malformed cached item → 503 with reason "unexpected_shape"
# ══════════════════════════════════════════════════════════════════════════════

def test_dashboard_wrong_shape_cache_returns_503_unexpected_shape():
    """A cached item with a wrong or missing schema must cause
    ``GET /api/v1/dashboard/metrics`` to return 503 with
    ``reason="unexpected_shape"``.

    Task 2.1 / D12: see 'unexpected_shape' in the 503 reason enum.
    """
    # An item missing required fields (no generationId, no refreshedAt).
    malformed_item = {
        'metricKey': 'dashboard_metrics_manifest',
        'garbage': 'unexpected',
    }
    tables = _Tables(cache_item=malformed_item)
    resp = _run(_admin_event('/api/v1/dashboard/metrics'), tables)
    assert resp['statusCode'] == 503, (
        "dashboard/metrics with malformed cache shape must return 503, "
        f"got {resp['statusCode']} — " + _TASK_2_1
    )
    body = json.loads(resp['body'])
    reason = body.get('reason', '')
    assert reason == 'unexpected_shape', (
        f"503 reason must be 'unexpected_shape', got {reason!r} — " + _TASK_2_1
    )


# ══════════════════════════════════════════════════════════════════════════════
# 2.1-D: cache read failure → 503 with reason "read_failed"
# ══════════════════════════════════════════════════════════════════════════════

def test_dashboard_cache_read_failure_returns_503_read_failed():
    """When the cache table raises on ``get_item``,
    ``GET /api/v1/dashboard/metrics`` must return 503 with
    ``reason="read_failed"`` — not propagate a 500 error or return a zero count.

    Task 2.1 / D12: "a miss answers 503 within a second with a reason
    (not_computed, stale, unexpected_shape, read_failed)."
    """
    tables = _Tables(raise_on_cache_get=True)
    resp = _run(_admin_event('/api/v1/dashboard/metrics'), tables)
    assert resp['statusCode'] == 503, (
        "dashboard/metrics must return 503 when cache get_item raises, "
        f"got {resp['statusCode']} — " + _TASK_2_1
    )
    body = json.loads(resp['body'])
    reason = body.get('reason', '')
    assert reason == 'read_failed', (
        f"503 reason must be 'read_failed', got {reason!r} — " + _TASK_2_1
    )


# ══════════════════════════════════════════════════════════════════════════════
# 2.1-E: manifest points to gen-N but gen-N items are absent → 503, not gen-N-1
# ══════════════════════════════════════════════════════════════════════════════

def test_dashboard_no_cross_generation_items():
    """If the manifest points to generation gen-002 but the gen-002 items do not
    exist in the cache, the response must be a 503 with a non-empty ``reason``
    field (preferred) or a 200 carrying gen-002's own figures — never gen-001's
    figures (99 trips / 9,999 miles) relabelled as gen-002.

    Task 2.1 / D12: "Published by writing a manifest last. Each refresh writes
    its outputs under a new generation id and then publishes a small manifest;
    a request reads the manifest and then that generation's entry, so it never
    mixes two refreshes."

    Mutation (b) from task 2.1: "the manifest is written first instead of last
    → the mixed-generation test fails."

    Currently (pre-Group-2), index.py ignores the cache for trip aggregates
    entirely and returns a 200 with no ``generation_id`` in the body.  The
    assertion below fails because the body lacks that field — the manifest-last
    invariant is not implemented yet.
    """
    fresh_ts = int(time.time()) - 30  # refreshed 30 s ago — within freshness bound
    manifest = {
        'metricKey': 'dashboard_metrics_manifest',
        'generationId': 'gen-002',       # generation the manifest declares
        'refreshedAt': fresh_ts,
    }

    class _PartialCache(_CacheTable):
        def get_item(self, **kw):
            key = (kw.get('Key') or {}).get('metricKey', '')
            if key == 'dashboard_metrics_manifest':
                return {'Item': dict(manifest)}
            if 'gen-002' in key:
                return {}
            # gen-001 figures exist but must NOT appear under the gen-002 manifest.
            return {'Item': {'metricKey': key, 'generationId': 'gen-001',
                              'totalTrips': 99, 'totalMiles': 9999}}

    tables = _Tables()
    tables.cache = _PartialCache('trs-dash-cache')
    tables._by_name['trs-dash-cache'] = tables.cache

    resp = _run(_admin_event('/api/v1/dashboard/metrics'), tables)

    # The fixture supplies the gen-002 manifest but holds no gen-002 items.
    # The old 200 branch checked ``!= 99`` / ``!= 9999``, which both pass when
    # the field is absent (``None != 99`` is True), so a 200 with missing fields
    # was indistinguishable from a correct gen-002 response.  Require the 503
    # fail-safe path; a named reason confirms the implementation diagnosed the
    # missing items rather than returning an opaque error code.
    assert resp['statusCode'] == 503, (
        "dashboard/metrics must return 503 when the manifest declares gen-002 but "
        "gen-002 items are absent (the fixture holds none); a 200 with absent "
        "figures passes the old != 99 / != 9999 checks silently — " + _TASK_2_1
    )
    body = json.loads(resp['body'])
    reason = body.get('reason', '')
    assert reason, (
        "503 for missing gen-002 items must include a non-empty 'reason' field — "
        + _TASK_2_1
    )


# ══════════════════════════════════════════════════════════════════════════════
# 2.1-F: per-scope failure does not propagate to other scopes
# ══════════════════════════════════════════════════════════════════════════════

def test_per_scope_failure_does_not_propagate():
    """When one fleet's cache read fails, the fleet-level response for THAT fleet
    must be a 503 identifying the failing scope, but requests for OTHER fleets
    (or the global scope) must still succeed.

    Task 2.1 / D12: "Per-scope failure isolation, and the refresh is the only
    writer. One bad vehicle fails only the scopes holding it."

    Both the failing and the healthy requests are driven through the SAME
    ``_SelectiveCache`` instance.  If the implementation poisons shared state
    on a per-scope failure (e.g. an exception that escapes and taints a
    module-level variable), the healthy request will also return 503 — caught.
    A separate ``_Tables()`` for the healthy request would hide that bug
    entirely, because no failure can propagate across independent mock instances.
    """

    class _SelectiveCache(_CacheTable):
        def get_item(self, **kw):
            key = (kw.get('Key') or {}).get('metricKey', '')
            if 'FLEET-BAD' in key:
                raise RuntimeError("simulated failure for FLEET-BAD scope")
            fresh_ts = int(time.time()) - 30
            if key == _DA_MANIFEST_KEY:
                # W2: manifest must carry scopes/notComputed as lists of strings.
                return {'Item': {
                    'metricKey': key,
                    'generationId': 'gen-001',
                    'refreshedAt': fresh_ts,
                    'scopes': ['FLEET-OK', 'FLEET-BAD'],
                    'notComputed': [],
                }}
            # Group 2 (2026-10-07): the scope item carries every figure the route
            # serves; an item missing one is `unexpected_shape` (a 503), never a 0.
            # W1 (step 4): fleet-scope items require fleetName.
            # Fields added to the fixture only; no assertion changed.
            return {'Item': {
                'metricKey': key,
                'generationId': 'gen-001',
                'refreshedAt': fresh_ts,
                'totalTrips': 5,
                'totalMiles': 50,
                'maintenanceAlerts': 2,
                'totalVehicles': 1,
                'activeVehicles': 1,
                'safety30d': {'critical': 0, 'high': 1, 'medium': 0, 'low': 0},
                'safetyCounts': {'1h': 0, '7d': 1, '30d': 1},
                'fleetName': key.split('#')[-1] if '#' in key else key,
            }}

    # Both requests share one cache backend so propagation is observable.
    shared_cache = _SelectiveCache('trs-dash-cache')

    tables_bad = _Tables()
    tables_bad.cache = shared_cache
    tables_bad._by_name['trs-dash-cache'] = shared_cache
    tables_bad.vehicles._items = [{'vehicleId': 'VEH-BAD-001', 'fleetId': 'FLEET-BAD'}]

    resp_bad = _run(
        _operator_event('/api/v1/dashboard/metrics', fleet_id='FLEET-BAD'),
        tables_bad,
    )
    assert resp_bad['statusCode'] == 503, (
        "dashboard/metrics for a fleet whose cache read fails must return 503 "
        f"(per-scope isolation); got {resp_bad['statusCode']} — " + _TASK_2_1
    )

    # The healthy-fleet request uses the SAME _SelectiveCache.  A propagation
    # bug (poisoned state, uncaught exception escaping the scope handler) would
    # surface here as an unexpected 503.
    tables_ok = _Tables()
    tables_ok.cache = shared_cache
    tables_ok._by_name['trs-dash-cache'] = shared_cache
    tables_ok.vehicles._items = [{'vehicleId': 'VEH-OK-001', 'fleetId': 'FLEET-OK'}]
    resp_ok = _run(
        _operator_event('/api/v1/dashboard/metrics', fleet_id='FLEET-OK'),
        tables_ok,
    )
    assert resp_ok['statusCode'] == 200, (
        "dashboard/metrics for a healthy fleet must return 200 when its own "
        "cache is valid (even after another fleet's scope has failed); "
        f"got {resp_ok['statusCode']} — " + _TASK_2_1
    )



# ══════════════════════════════════════════════════════════════════════════════
# D12-3: GET /trips without vehicleId must use fleetId-startTime-index
# ══════════════════════════════════════════════════════════════════════════════

def test_trips_no_vehicle_id_uses_fleet_index():
    """``GET /api/v1/trips`` with no ``vehicleId`` and no ``driverId``, called
    by a fleet-operator, must query the ``fleetId-startTime-index`` GSI with a
    ``KeyConditionExpression`` (newest first, paginated) — not issue one query
    per vehicle via ``vehicleId-startTime-index``.

    Task 2.2 / D12: "with no vehicleId, the route derives the caller's fleet
    from their Cognito claims (user_fleet_ids, already available) and queries a
    new fleetId-startTime-index (HASH fleetId, RANGE startTime), newest first,
    paginated with a LastEvaluatedKey cursor."

    Currently (pre-task-2.2), index.py calls trips_list.newest_first_page()
    with the set of per-vehicle IDs, which issues one query per vehicle via
    vehicleId-startTime-index.  After task 2.2, a single fleet-keyed query
    replaces the per-vehicle loop.
    """
    tables = _Tables()
    # A fleet-operator with one vehicle in their fleet.
    tables.vehicles._items = [{'vehicleId': 'VEH-T-001', 'fleetId': 'FLEET-T'}]

    _run(_operator_event('/api/v1/trips', fleet_id='FLEET-T'), tables)

    # Must NOT scan the trips table.
    assert not tables.trips.scan_calls, (
        "GET /api/v1/trips for a fleet-operator must not scan trips — "
        + _TASK_2_2
    )
    # Must query; the index must be the fleet-keyed GSI.
    assert tables.trips.query_calls, (
        "GET /api/v1/trips for a fleet-operator must call trips_table.query() — "
        + _TASK_2_2
    )
    index_names = [c.get('IndexName') for c in tables.trips.query_calls]
    assert 'fleetId-startTime-index' in index_names, (
        "GET /api/v1/trips for a fleet-operator must use "
        "IndexName='fleetId-startTime-index', "
        f"got {index_names!r} — " + _TASK_2_2
    )


# ══════════════════════════════════════════════════════════════════════════════
# D12-3 (additions): fleet key value and pagination
# ══════════════════════════════════════════════════════════════════════════════

def test_trips_fleet_index_key_and_pagination():
    """D12-3: fleet-scoped list is one DDB page per request with a cursor.

    Task 2.2: "paginated with a LastEvaluatedKey cursor."  The route issues one
    DDB query per HTTP request and forwards the cursor to the client.

    Two requests:
      Request 1 (no cursor): one fleet-index query; response body carries
        page-1 trips and a non-empty cursor.
      Request 2 (cursor from response 1): one fleet-index query with
        ExclusiveStartKey; response body carries page-2 trips.

    Catches:
      - Mutation 10 (follows cursor, returns only last page): T1 absent from
        response 1.
      - No cursor in response: lastKey absent or empty on response 1.
      - Ignoring cursor on request 2: ExclusiveStartKey absent from DDB call 2.
    """
    # Fixture change (S6.4, architect-authorized, ADP decisions.md "S6 started"):
    # the trips carry the caller's vehicle (the route keeps only trips whose
    # vehicle row is in the caller's fleet) and a numeric startTime (the index's
    # RANGE type), and the page key is DynamoDB's GSI LastEvaluatedKey shape
    # {table key, index keys}. No assertion changed.
    _PAGE_KEY = {'tripId': 'T1', 'fleetId': 'FLEET-T', 'startTime': 1705312800000}
    _TRIP1 = {'tripId': 'T1', 'vehicleId': 'VEH-T-001', 'fleetId': 'FLEET-T', 'startTime': 1705312800000}
    _TRIP2 = {'tripId': 'T2', 'vehicleId': 'VEH-T-001', 'fleetId': 'FLEET-T', 'startTime': 1705222800000}

    class _TwoPageTrips(_CallRecord):
        def query(self, **kw):
            self.query_calls.append(kw)
            if kw.get('IndexName') == 'fleetId-startTime-index':
                if not kw.get('ExclusiveStartKey'):
                    return {'Items': [_TRIP1], 'Count': 1, 'LastEvaluatedKey': _PAGE_KEY}
                return {'Items': [_TRIP2], 'Count': 1}
            return {'Items': [], 'Count': 0}

    # ── Request 1: no cursor ──────────────────────────────────────────────────
    tables1 = _Tables()
    tables1.trips = _TwoPageTrips('trs-trips')
    tables1._by_name['trs-trips'] = tables1.trips

    resp1 = _run(_operator_event('/api/v1/trips', fleet_id='FLEET-T'), tables1)

    fleet_qs1 = [c for c in tables1.trips.query_calls
                 if c.get('IndexName') == 'fleetId-startTime-index']

    # PC-c: exactly one DDB page per request (no internal page-following)
    assert len(fleet_qs1) == 1, (
        "request 1 must issue exactly one DDB query on fleetId-startTime-index "
        f"(one page per request); got {len(fleet_qs1)} fleet-index calls — "
        + _TASK_2_2
    )
    assert 'ExclusiveStartKey' not in fleet_qs1[0], (
        "request 1 must not carry ExclusiveStartKey (no cursor was supplied) — "
        + _TASK_2_2
    )

    # (a) fleet key value — must bind to the caller's fleetId
    bound = _fleet_key_value(fleet_qs1[0])
    assert bound == 'FLEET-T', (
        "fleet-index query must bind to caller's fleetId 'FLEET-T', "
        f"got {bound!r}; a stub ignoring the fleet key passes "
        "test_trips_no_vehicle_id_uses_fleet_index but fails here — " + _TASK_2_2
    )

    # Response body: page-1 items (catches mutation 10: only-last-page)
    assert resp1['statusCode'] == 200, (
        f"request 1 must return 200, got {resp1['statusCode']} — " + _TASK_2_2
    )
    body1 = json.loads(resp1['body'])
    trips1 = body1.get('trips') or body1.get('items') or []
    trip_ids1 = [t.get('tripId') for t in trips1]
    assert 'T1' in trip_ids1, (
        "response 1 must carry page-1 trip T1; a handler that pages both DDB "
        "pages internally and returns only the last page is caught here "
        f"(got {trip_ids1!r}) — " + _TASK_2_2
    )

    # Response body: cursor present (catches page-filling implementation with no cursor)
    cursor_val = body1.get('lastKey') or body1.get('cursor') or body1.get('nextCursor')
    assert cursor_val, (
        "response 1 must carry a cursor ('lastKey') forwarding the DDB "
        "LastEvaluatedKey to the client; a page-filling stub that never "
        "returns a cursor is caught here — " + _TASK_2_2
    )

    # ── Request 2: pass cursor back ───────────────────────────────────────────
    cursor_param = (json.dumps(cursor_val)
                    if isinstance(cursor_val, dict) else str(cursor_val))
    tables2 = _Tables()
    tables2.trips = _TwoPageTrips('trs-trips')
    tables2._by_name['trs-trips'] = tables2.trips

    resp2 = _run(
        _operator_event('/api/v1/trips', fleet_id='FLEET-T',
                        qs={'last_key': cursor_param}),
        tables2,
    )

    fleet_qs2 = [c for c in tables2.trips.query_calls
                 if c.get('IndexName') == 'fleetId-startTime-index']
    assert fleet_qs2, (
        "request 2 must query fleetId-startTime-index — " + _TASK_2_2
    )
    assert any('ExclusiveStartKey' in c for c in fleet_qs2), (
        "request 2 must set ExclusiveStartKey from the cursor; a handler that "
        "ignores the cursor and re-reads from the start is caught here — "
        + _TASK_2_2
    )

    # Response 2: page-2 items
    assert resp2['statusCode'] == 200, (
        f"request 2 must return 200, got {resp2['statusCode']} — " + _TASK_2_2
    )
    body2 = json.loads(resp2['body'])
    trips2 = body2.get('trips') or body2.get('items') or []
    trip_ids2 = [t.get('tripId') for t in trips2]
    assert 'T2' in trip_ids2, (
        "response 2 must carry page-2 trip T2 — " + _TASK_2_2
    )


# ══════════════════════════════════════════════════════════════════════════════
# D12-4: GET /trips/count must not scan trips
# ══════════════════════════════════════════════════════════════════════════════

def test_trips_count_does_not_scan():
    """``GET /api/v1/trips/count`` must make no ``Scan`` or ``query`` on the
    trips table for either an admin or a two-fleet operator; the total comes
    from the precomputed cache.

    The no-scan guard is vacuous when the cache is empty (the route 503s before
    touching the trips table). This test serves a fresh, valid manifest so the
    route reaches 200, with data-table fakes that raise on scan/query.
    """
    cache_keys = _fresh_cache_keys()
    for label, event in [
        ('admin',    _admin_event('/api/v1/trips/count')),
        ('operator', _operator_event('/api/v1/trips/count',
                                     fleet_id='FLEET-A,FLEET-B')),
    ]:
        tables = _Tables(cache_keys=cache_keys, data_tables_raise=True)
        resp = _run(event, tables)
        assert resp['statusCode'] == 200, f'{label}: {resp}'
        assert not tables.trips.scan_calls, (
            f'{label}: GET /api/v1/trips/count must not call trips_table.scan() — '
            + _TASK_2_1
        )
        assert not tables.trips.query_calls, (
            f'{label}: GET /api/v1/trips/count must not query trips table — ' + _TASK_2_1)
        assert not tables.vehicles.scan_calls, (
            f'{label}: GET /api/v1/trips/count must not scan vehicles table — ' + _TASK_2_1)
        assert not tables.vehicles.query_calls, (
            f'{label}: GET /api/v1/trips/count must not query vehicles table — ' + _TASK_2_1)
        assert not tables.safety.scan_calls, (
            f'{label}: GET /api/v1/trips/count must not scan safety table — ' + _TASK_2_1)
        assert not tables.safety.query_calls, (
            f'{label}: GET /api/v1/trips/count must not query safety table — ' + _TASK_2_1)
        assert not tables.maint.scan_calls, (
            f'{label}: GET /api/v1/trips/count must not scan maint table — ' + _TASK_2_1)
        assert not tables.maint.query_calls, (
            f'{label}: GET /api/v1/trips/count must not query maint table — ' + _TASK_2_1)
        assert tables.data_reads() == [], (
            f'{label}: no data table, fleets and drivers included — ' + _TASK_2_1)


# ══════════════════════════════════════════════════════════════════════════════
# D12-5: dashboard/metrics must not scan maintenance-alerts
# ══════════════════════════════════════════════════════════════════════════════

def test_dashboard_metrics_no_maint_scan():
    """``GET /api/v1/dashboard/metrics`` must never call
    ``maintenance_alerts_table.scan()`` or ``query()`` on the 200 path
    (admin and two-fleet operator).

    The no-scan guard is vacuous when the cache is empty (the route 503s before
    touching the maintenance-alerts table). This test serves a fresh, valid
    manifest so the route reaches 200, with data-table fakes that raise on
    scan/query.
    """
    cache_keys = _fresh_cache_keys()
    for label, event in [
        ('admin',    _admin_event('/api/v1/dashboard/metrics')),
        ('operator', _operator_event('/api/v1/dashboard/metrics',
                                     fleet_id='FLEET-A,FLEET-B')),
    ]:
        tables = _Tables(cache_keys=cache_keys, data_tables_raise=True)
        resp = _run(event, tables)
        assert resp['statusCode'] == 200, f'{label}: {resp}'
        assert not tables.maint.scan_calls, (
            f'{label}: dashboard/metrics must not scan the maintenance-alerts '
            'table (D12) — ' + _TASK_2_1
        )
        assert not tables.maint.query_calls, (
            f'{label}: dashboard/metrics must not query maint table — ' + _TASK_2_1)
        assert not tables.trips.scan_calls, (
            f'{label}: dashboard/metrics must not scan trips table — ' + _TASK_2_1)
        assert not tables.trips.query_calls, (
            f'{label}: dashboard/metrics must not query trips table — ' + _TASK_2_1)
        assert not tables.vehicles.scan_calls, (
            f'{label}: dashboard/metrics must not scan vehicles table — ' + _TASK_2_1)
        assert not tables.vehicles.query_calls, (
            f'{label}: dashboard/metrics must not query vehicles table — ' + _TASK_2_1)
        assert not tables.safety.scan_calls, (
            f'{label}: dashboard/metrics must not scan safety table — ' + _TASK_2_1)
        assert not tables.safety.query_calls, (
            f'{label}: dashboard/metrics must not query safety table — ' + _TASK_2_1)
        assert tables.data_reads() == [], (
            f'{label}: no data table, fleets and drivers included — ' + _TASK_2_1)



# ══════════════════════════════════════════════════════════════════════════════
# Decision 2 (S4 / area A): caller_scopes — a scoped caller never reads `all`
# ══════════════════════════════════════════════════════════════════════════════

def test_caller_with_all_claim_does_not_read_all_scope():
    """A scoped operator whose ``custom:fleetIds`` is just ``all`` reads no cache
    items; ``caller_scopes`` removes it, leaving an empty scope list, and the
    route returns an empty-fleets 200 (passes the early return, reads the
    manifest and gets zeros, or a 503 if the manifest is stale).

    Decision 2 (2026-10-07): a free-form ``all`` in a scoped claim must not
    grant the platform-wide figure.
    """
    cache_keys = _fresh_cache_keys()
    tables = _Tables(cache_keys=cache_keys)
    # fleet_id='all' → user_fleet_ids=['all'] → caller_scopes returns []
    resp = _run(_operator_event('/api/v1/dashboard/metrics', fleet_id='all'), tables)
    # No items served → route returns the no-fleets 200.
    assert resp['statusCode'] == 200, resp
    all_scope_key = f'dashboard_metrics#g-fix4#{_DA_ALL_SCOPE}'
    keys_fetched = [
        c.get('Key', {}).get('metricKey')
        for c in tables.cache.get_item_calls
    ]
    assert all_scope_key not in keys_fetched, (
        "A scoped operator with claim 'all' must never read the 'all' cache "
        f"key; got {keys_fetched!r} — decision 2 (S4)"
    )


def test_caller_with_fleet_a_and_all_claim_does_not_read_all_scope():
    """A scoped operator whose claims hold ``FLEET-A,all`` reads FLEET-A only
    (``all`` stripped by ``caller_scopes``), never the platform-wide item.

    Decision 2 (2026-10-07): a mixed fleet+all claim must not silently read
    the admin-only ``all`` aggregate.
    """
    cache_keys = _fresh_cache_keys()
    tables = _Tables(cache_keys=cache_keys)
    resp = _run(_operator_event('/api/v1/dashboard/metrics', fleet_id='FLEET-A,all'), tables)
    assert resp['statusCode'] == 200, resp
    all_scope_key = f'dashboard_metrics#g-fix4#{_DA_ALL_SCOPE}'
    keys_fetched = [
        c.get('Key', {}).get('metricKey')
        for c in tables.cache.get_item_calls
    ]
    assert all_scope_key not in keys_fetched, (
        "A scoped operator with claim 'FLEET-A,all' must never read the 'all' "
        f"cache key; got {keys_fetched!r} — decision 2 (S4)"
    )



# ══════════════════════════════════════════════════════════════════════════════
# C1 route: a not-computed fleet returns 503 not_computed
# ══════════════════════════════════════════════════════════════════════════════

def _not_computed_cache_keys(fleet_id='FLEET-A', gen_id='g-c1-nc'):
    """A manifest with fleet_id in notComputed (not scopes) and a not-computed item."""
    now = int(time.time())
    all_key = f'dashboard_metrics#{gen_id}#{_DA_ALL_SCOPE}'
    nc_key = f'dashboard_metrics#{gen_id}#{fleet_id}'
    return {
        _DA_MANIFEST_KEY: {
            'metricKey': _DA_MANIFEST_KEY, 'generationId': gen_id,
            'refreshedAt': now - 60,
            'scopes': [_DA_ALL_SCOPE], 'notComputed': [fleet_id], 'previous': None,
        },
        all_key: {
            'metricKey': all_key, 'generationId': gen_id, 'scope': _DA_ALL_SCOPE,
            'totalTrips': 5, 'totalMiles': 50.0, 'maintenanceAlerts': 0,
            'totalVehicles': 1, 'activeVehicles': 1,
            'safety30d': {'critical': 0, 'high': 0, 'medium': 0, 'low': 0, 'other': 0},
            'safetyCounts': {'1h': 0, '7d': 0, '30d': 0},
            'totalFleets': 0, 'fleetPerformance': {},
        },
        nc_key: {
            'metricKey': nc_key, 'generationId': gen_id, 'scope': fleet_id,
            'notComputed': True, 'error': 'RuntimeError',
        },
    }


def test_not_computed_fleet_returns_503_not_computed():
    """C1 route: an operator holding a not-computed fleet gets 503 not_computed.

    Control: a computed FLEET-A is served with 200.
    Fails under mutant n6 (known omits notComputed): FLEET-A is silently skipped
    and the route returns 200 with zeros instead of 503.
    """
    fresh_keys = _fresh_cache_keys(gen_id='g-c1-ctrl', fleet_ids=('FLEET-A',))
    tables_ctrl = _Tables(cache_keys=fresh_keys)
    resp_ctrl = _run(_operator_event('/api/v1/dashboard/metrics', fleet_id='FLEET-A'),
                     tables_ctrl)
    assert resp_ctrl['statusCode'] == 200, f'control: {resp_ctrl}'

    cache_keys = _not_computed_cache_keys(fleet_id='FLEET-A')
    tables = _Tables(cache_keys=cache_keys)
    resp = _run(_operator_event('/api/v1/dashboard/metrics', fleet_id='FLEET-A'), tables)
    assert resp['statusCode'] == 503, f'not-computed fleet must be 503: {resp}'
    body = json.loads(resp['body'])
    assert body['reason'] == 'not_computed', body



# ══════════════════════════════════════════════════════════════════════════════
# W4: an operator holding one known and one unknown fleet gets 200
# ══════════════════════════════════════════════════════════════════════════════

def test_unknown_fleet_in_claim_does_not_inflate_total_fleets():
    """W4 /dashboard/metrics: an operator holding FLEET-A,FLEET-GONE gets 200
    with totalFleets==1, FLEET-A's figures, and one fleetPerformance entry.

    Fails under mutant n8 (total_fleets = len(_scopes_dm)): FLEET-GONE is in
    _scopes_dm but not in _items_dm, so n8 reports totalFleets=2.
    """
    cache_keys = _fresh_cache_keys(gen_id='g-w4', fleet_ids=('FLEET-A',))
    tables = _Tables(cache_keys=cache_keys)
    resp = _run(_operator_event('/api/v1/dashboard/metrics', fleet_id='FLEET-A,FLEET-GONE'),
                tables)
    assert resp['statusCode'] == 200, resp
    body = json.loads(resp['body'])
    assert body['totalFleets'] == 1, (
        f"totalFleets must be 1 (only FLEET-A served), got {body['totalFleets']}")
    fp = body['fleetPerformance']
    assert len(fp) == 1, f'fleetPerformance must have 1 entry, got {fp!r}'
    assert 'FLEET-A' in fp, f'FLEET-A must be in fleetPerformance, got {fp!r}'
    # Figures come from FLEET-A's item.
    assert body['totalTrips'] == cache_keys[f'dashboard_metrics#g-w4#FLEET-A']['totalTrips']


def test_unknown_fleet_in_claim_trips_count_serves_known_total():
    """W4 /trips/count: an operator holding FLEET-A,FLEET-GONE gets FLEET-A's total.

    Not a catch for n8 (a /dashboard/metrics mutant). It catches /trips/count
    passing ``skip_unlisted=False`` (cycle 3 reviewer mutant m6).
    """
    cache_keys = _fresh_cache_keys(gen_id='g-w4-tc', fleet_ids=('FLEET-A',))
    fa_total = cache_keys[f'dashboard_metrics#g-w4-tc#FLEET-A']['totalTrips']
    tables = _Tables(cache_keys=cache_keys)
    resp = _run(_operator_event('/api/v1/trips/count', fleet_id='FLEET-A,FLEET-GONE'),
                tables)
    assert resp['statusCode'] == 200, resp
    body = json.loads(resp['body'])
    assert body['total'] == fa_total, (
        f"total must equal FLEET-A's {fa_total}, got {body['total']}")
