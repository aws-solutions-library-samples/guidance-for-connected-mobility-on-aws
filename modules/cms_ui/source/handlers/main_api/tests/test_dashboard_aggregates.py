# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the write/refresh side of dashboard_aggregates (stage-R1)."""

import os
import sys
import json
import time

import pytest

_HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _HANDLER_DIR)

from dashboard_aggregates import (  # noqa: E402
    ALL_SCOPE,
    ITEM_PREFIX,
    MANIFEST_KEY,
    AggregateUnavailable,
    _EMF_NAMESPACE,
    _METRIC_DIMENSION,
    _METRIC_REFRESH_FAILED,
    _METRIC_REFRESH_SUCCEEDED,
    _METRIC_SCOPES_NOT_COMPUTED,
    _check_item,
    compute,
    item_key,
    publish,
    read_scopes,
    refresh_handler,
    scan_all,
)

_TABLE_ENV = {
    'VEHICLES_TABLE_NAME': 'test-vehicles',
    'FLEETS_TABLE_NAME': 'test-fleets',
    'TRIPS_TABLE_NAME': 'test-trips',
    'TRIPS_TOTALS_INDEX_NAME': 'vehicleId-tripTotals-index',
    'SAFETY_EVENTS_TABLE_NAME': 'test-safety-events',
    'MAINTENANCE_ALERTS_TABLE_NAME': 'test-alerts',
    'DASHBOARD_METRICS_CACHE_TABLE': 'test-cache',
    'DEPLOYMENT_STAGE': 'testing',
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


# ── fakes ──────────────────────────────────────────────────────────────────────

class _MemTable:
    """In-memory DynamoDB table stub (put/get/delete/scan)."""

    def __init__(self):
        self._store: dict = {}
        self.puts: list = []
        self.deletes: list = []

    def put_item(self, Item):
        self.puts.append(dict(Item))
        self._store[Item['metricKey']] = dict(Item)

    def get_item(self, Key):
        item = self._store.get(Key['metricKey'])
        return {'Item': item} if item else {}

    def delete_item(self, Key):
        k = Key['metricKey']
        self.deletes.append(k)
        self._store.pop(k, None)

    def scan(self, **kwargs):
        return {'Items': list(self._store.values())}


class _PagedTable:
    """Fake table that returns items across N scan pages."""

    def __init__(self, *pages):
        self._pages = list(pages)
        self._calls = 0

    def scan(self, **kwargs):
        idx = self._calls
        self._calls += 1
        result = {'Items': self._pages[idx]}
        if idx + 1 < len(self._pages):
            result['LastEvaluatedKey'] = {'_page': idx}
        return result


class _RaisingTable:
    """Table whose put_item raises a RuntimeError on the nth call (1-based)."""

    def __init__(self, raise_on=1):
        self._n = raise_on
        self._count = 0
        self.puts: list = []

    def put_item(self, Item):
        self._count += 1
        if self._count == self._n:
            raise RuntimeError('injected put error')
        self.puts.append(dict(Item))

    def get_item(self, Key):
        return {}

    def delete_item(self, Key):
        pass


class _BadTrip(dict):
    """Trip dict whose distance fields raise RuntimeError to simulate a bad row."""

    def get(self, key, default=None):
        if key in ('totalDistance', 'distance'):
            raise RuntimeError('simulated bad distance')
        return super().get(key, default)


# ── helpers ────────────────────────────────────────────────────────────────────

_FA = 'FLEET-A'
_FB = 'FLEET-B'
_KPM = 1.609344  # km per mile


def _minimal_items(scopes):
    """Return a minimal compute-output items dict valid for publish + read_scopes."""
    def _row(s):
        row = {
            'totalTrips': 0, 'totalMiles': 0.0, 'maintenanceAlerts': 0,
            'totalVehicles': 0, 'activeVehicles': 0,
            'safety30d':    {'critical': 0, 'high': 0, 'medium': 0, 'low': 0, 'other': 0},
            'safetyCounts': {'1h': 0, '7d': 0, '30d': 0},
        }
        if s == ALL_SCOPE:
            row['totalFleets'] = 0
            row['fleetPerformance'] = {}
        else:
            row['fleetName'] = s
        return row
    return {s: _row(s) for s in scopes}


# ── tests ──────────────────────────────────────────────────────────────────────

def test_manifest_is_last_put():
    table = _MemTable()
    publish(table, _minimal_items([ALL_SCOPE, _FA]), {}, 'g1', 1_000_000.0)
    assert table.puts[-1]['metricKey'] == MANIFEST_KEY
    # Exactly one manifest put: a manifest written early as well as last would
    # point readers at a generation whose items are not written yet.
    assert [p['metricKey'] for p in table.puts].count(MANIFEST_KEY) == 1


@pytest.mark.parametrize('raise_on', [1, 2])
def test_scope_put_raises_no_manifest_any_position(raise_on):
    # Two scope items, so the failing put is either one of them.
    table = _RaisingTable(raise_on=raise_on)
    with pytest.raises(RuntimeError):
        publish(table, _minimal_items([ALL_SCOPE, _FA]), {}, 'g1', 1_000_000.0)
    assert not any(p.get('metricKey') == MANIFEST_KEY for p in table.puts)


def test_scope_put_raises_no_manifest():
    table = _RaisingTable(raise_on=1)
    with pytest.raises(RuntimeError):
        publish(table, _minimal_items([ALL_SCOPE]), {}, 'g1', 1_000_000.0)
    assert not any(p.get('metricKey') == MANIFEST_KEY for p in table.puts)


def test_scan_all_three_pages():
    pages = [[{'id': 1}, {'id': 2}], [{'id': 3}], [{'id': 4}, {'id': 5}]]
    result = list(scan_all(_PagedTable(*pages)))
    assert len(result) == 5
    assert {r['id'] for r in result} == {1, 2, 3, 4, 5}


def test_bad_trip_fails_fleet_a_and_all_only():
    vehicles = [
        {'vehicleId': 'v1', 'fleetId': _FA, 'status': 'active'},
        {'vehicleId': 'v2', 'fleetId': _FB, 'status': 'active'},
    ]
    fleets = [{'fleetId': _FA, 'name': 'A'}, {'fleetId': _FB, 'name': 'B'}]
    bad  = _BadTrip({'vehicleId': 'v1'})
    good = {'vehicleId': 'v2', 'totalDistance': _KPM}
    now  = 1_000_000.0

    items, failed = compute(vehicles, fleets, [bad, good], [], [], now)

    assert _FA in failed
    assert ALL_SCOPE in failed
    assert _FB not in failed
    assert _FB in items
    assert items[_FB]['totalTrips'] == 1


def test_membership_from_vehicle_row_not_trip_row():
    vehicles = [{'vehicleId': 'v1', 'fleetId': 'FLEET-NEW', 'status': 'active'}]
    fleets   = [{'fleetId': 'FLEET-NEW', 'name': 'New'}]
    trip     = {'vehicleId': 'v1', 'fleetId': 'FLEET-OLD', 'totalDistance': 0}
    now      = 1_000_000.0

    items, failed = compute(vehicles, fleets, [trip], [], [], now)

    assert 'FLEET-NEW' in items
    assert 'FLEET-OLD' not in items
    assert items['FLEET-NEW']['totalTrips'] == 1


def test_ms_safety_timestamps():
    now    = 1_700_000_000.0
    ts_ms  = int((now - 60) * 1000)   # 60 s ago expressed in milliseconds
    events = [{'vehicleId': 'v1', 'timestamp': ts_ms, 'severity': 'high'}]
    vehicles = [{'vehicleId': 'v1', 'fleetId': _FA}]
    fleets   = [{'fleetId': _FA, 'name': 'A'}]

    items, failed = compute(vehicles, fleets, [], events, [], now)

    assert not failed
    assert items[ALL_SCOPE]['safetyCounts']['1h'] == 1
    assert items[ALL_SCOPE]['safety30d']['high'] == 1


def test_prune_deletes_n_minus_2_only():
    table  = _MemTable()
    gen_n2 = 'g-n2'
    gen_n1 = 'g-n1'
    gen_n  = 'g-n'
    now    = 1_000_000.0

    # seed N-2 scope items
    for scope in (ALL_SCOPE, _FA):
        table.put_item({'metricKey': item_key(gen_n2, scope),
                        'generationId': gen_n2, 'scope': scope})

    # seed N-1 manifest (previous → N-2)
    table.put_item({
        'metricKey': MANIFEST_KEY, 'generationId': gen_n1,
        'refreshedAt': int(now) - 200,
        'scopes': [ALL_SCOPE, _FA], 'notComputed': [],
        'previous': {'generationId': gen_n2, 'scopes': [ALL_SCOPE, _FA]},
    })

    # seed N-1 scope item (must survive pruning)
    table.put_item({'metricKey': item_key(gen_n1, ALL_SCOPE),
                    'generationId': gen_n1, 'scope': ALL_SCOPE})

    publish(table, _minimal_items([ALL_SCOPE]), {}, gen_n, now)

    assert table.get_item({'metricKey': item_key(gen_n2, ALL_SCOPE)}).get('Item') is None
    assert table.get_item({'metricKey': item_key(gen_n2, _FA)}).get('Item') is None
    assert table.get_item({'metricKey': item_key(gen_n1, ALL_SCOPE)}).get('Item') is not None


def test_round_trip():
    now      = float(int(time.time()))
    vehicles = [{'vehicleId': 'v1', 'fleetId': _FA, 'status': 'active'}]
    fleets   = [{'fleetId': _FA, 'name': 'Fleet A'}]
    trips    = [{'vehicleId': 'v1', 'totalDistance': 10 * _KPM}]  # exactly 10 miles

    items, failed = compute(vehicles, fleets, trips, [], [], now)
    assert not failed

    table  = _MemTable()
    gen_id = 'g-roundtrip'
    publish(table, items, failed, gen_id, now)

    manifest, scope_items = read_scopes(table, [ALL_SCOPE, _FA], now)
    assert manifest['generationId'] == gen_id
    assert scope_items[ALL_SCOPE]['totalTrips'] == 1
    assert abs(float(scope_items[ALL_SCOPE]['totalMiles']) - 10.0) < 0.01
    assert scope_items[_FA]['totalTrips'] == 1




# ── W2: read_scopes skips unknown fleet scopes ─────────────────────────────────

def _published_with_fleet():
    """Publish a manifest that knows about FLEET-A (in scopes) and returns its table."""
    table = _MemTable()
    publish(table, _minimal_items([ALL_SCOPE, _FA]), {}, 'g-w2', 1_000_000.0)
    return table


def test_skip_unlisted_false_raises_not_computed_for_unlisted_scope():
    """skip_unlisted=False raises not_computed for a scope absent from the manifest.

    Control (default skip_unlisted=True): the same scope is silently skipped.
    Catches mutant (c): read_scopes ignores skip_unlisted.
    """
    table = _published_with_fleet()
    now = 1_000_000.0

    # Control: default (skip_unlisted=True) silently skips the unlisted scope.
    _, items = read_scopes(table, [_FA, 'FLEET-UNKNOWN'], now)
    assert _FA in items
    assert 'FLEET-UNKNOWN' not in items

    # skip_unlisted=False: raises not_computed for the unlisted scope.
    with pytest.raises(AggregateUnavailable) as exc:
        read_scopes(table, ['FLEET-UNKNOWN'], now, skip_unlisted=False)
    assert exc.value.reason == 'not_computed'
    assert exc.value.scope == 'FLEET-UNKNOWN'


def test_unknown_claimed_fleet_returns_known_fleets_figure():
    """An unknown fleet in a caller's claims (e.g. deleted fleet) is skipped;
    the response is 200 with the known fleet's figures — not a 503 for all.

    Control: read with just the known fleet succeeds.
    """
    table = _published_with_fleet()
    now = 1_000_000.0

    # Control: reading only the known fleet works.
    _, items_control = read_scopes(table, [_FA], now)
    assert _FA in items_control

    # Unknown fleet skipped; only FLEET-A returned.
    _, items = read_scopes(table, [_FA, 'FLEET-UNKNOWN'], now)
    assert _FA in items
    assert 'FLEET-UNKNOWN' not in items
    assert items[_FA]['totalTrips'] == items_control[_FA]['totalTrips']


def test_listed_fleet_with_missing_item_raises_not_computed():
    """A fleet scope in the manifest's ``scopes`` list whose item is absent is
    a genuine miss (not_computed) — not silently skipped.

    Control: the same scope with a present item succeeds.
    """
    table = _MemTable()
    publish(table, _minimal_items([ALL_SCOPE, _FA]), {}, 'g-w2b', 1_000_000.0)
    # Remove FLEET-A's item after publishing.
    table.delete_item({'metricKey': item_key('g-w2b', _FA)})
    now = 1_000_000.0

    with pytest.raises(AggregateUnavailable) as exc:
        read_scopes(table, [_FA], now)
    assert exc.value.reason == 'not_computed'
    assert exc.value.scope == _FA


def test_not_computed_scope_raises_not_computed():
    """C1: A scope the manifest lists as notComputed raises not_computed.

    compute fails FLEET-A on a bad trip row; publish writes it to notComputed;
    read_scopes(['FLEET-A']) raises not_computed with scope == 'FLEET-A'.
    Control: the computed fleet (FLEET-B) is served.
    Fails under mutant n6 (known omits notComputed): FLEET-A is not in known
    and is silently skipped, returning {} totalTrips 0 instead of raising.
    """
    now = 1_000_000.0
    vehicles = [
        {'vehicleId': 'v1', 'fleetId': _FA, 'status': 'active'},
        {'vehicleId': 'v2', 'fleetId': _FB, 'status': 'active'},
    ]
    fleets = [{'fleetId': _FA, 'name': 'A'}, {'fleetId': _FB, 'name': 'B'}]
    bad_trip = _BadTrip({'vehicleId': 'v1'})
    good_trip = {'vehicleId': 'v2', 'totalDistance': _KPM}
    items, failed = compute(vehicles, fleets, [bad_trip, good_trip], [], [], now)
    assert _FA in failed
    assert _FB in items

    table = _MemTable()
    gen_id = 'g-c1-nc'
    publish(table, items, failed, gen_id, now)

    # Control: the computed fleet is served.
    _, ctrl = read_scopes(table, [_FB], now)
    assert _FB in ctrl

    # A not-computed scope raises not_computed, not silently returns zeros.
    with pytest.raises(AggregateUnavailable) as exc:
        read_scopes(table, [_FA], now)
    assert exc.value.reason == 'not_computed'
    assert exc.value.scope == _FA


def test_manifest_without_scopes_list_raises_unexpected_shape():
    """A manifest whose ``scopes`` field is missing or not a list of strings
    raises ``unexpected_shape`` — it was written by a different code version.

    Control: a valid manifest passes.
    """
    table = _MemTable()
    publish(table, _minimal_items([ALL_SCOPE]), {}, 'g-w2c', 1_000_000.0)
    now = 1_000_000.0

    # Control: valid manifest passes.
    manifest, _ = read_scopes(table, [ALL_SCOPE], now)
    assert manifest['generationId'] == 'g-w2c'

    # Overwrite manifest with one that has a bad 'scopes' field.
    bad_manifest = dict(table.get_item({'metricKey': MANIFEST_KEY})['Item'])
    bad_manifest['scopes'] = 'not-a-list'
    table.put_item(bad_manifest)

    with pytest.raises(AggregateUnavailable) as exc:
        read_scopes(table, [ALL_SCOPE], now)
    assert exc.value.reason == 'unexpected_shape'
# Literal values on purpose: the refresher runs every 15 minutes (user decision
# 2026-10-07), so six missed runs is 90 minutes; the future-skew bound is clock
# skew and stays 5 minutes. A test that read the constant would follow a wrong
# constant.



# ── W1: _check_item scope-specific required fields ────────────────────────────

def _published_all_scope_item(extra=None):
    """Publish a single ALL_SCOPE item, optionally overriding fields."""
    table = _MemTable()
    items = _minimal_items([ALL_SCOPE])
    if extra:
        items[ALL_SCOPE].update(extra)
    publish(table, items, {}, 'g-w1', 1_000_000.0)
    return table, 1_000_000.0


def _published_fleet_item(extra=None):
    """Publish a single FLEET-A item, optionally overriding fields."""
    table = _MemTable()
    items = _minimal_items([ALL_SCOPE, _FA])
    if extra:
        items[_FA].update(extra)
    publish(table, items, {}, 'g-w1f', 1_000_000.0)
    return table, 1_000_000.0


def test_all_item_missing_total_fleets_raises_unexpected_shape():
    """Control (valid item) passes; removing totalFleets raises unexpected_shape."""
    table, now = _published_all_scope_item()
    # Control: valid item passes.
    _, items = read_scopes(table, [ALL_SCOPE], now)
    assert ALL_SCOPE in items

    # Remove totalFleets from the stored item.
    stored = dict(table.get_item({'metricKey': item_key('g-w1', ALL_SCOPE)})['Item'])
    del stored['totalFleets']
    table.put_item(stored)

    with pytest.raises(AggregateUnavailable) as exc:
        read_scopes(table, [ALL_SCOPE], now)
    assert exc.value.reason == 'unexpected_shape'
    assert exc.value.aggregate == 'totalFleets'


def test_all_item_non_dict_fleet_performance_raises_unexpected_shape():
    """Control (valid item) passes; fleetPerformance not a dict → unexpected_shape."""
    table, now = _published_all_scope_item({'fleetPerformance': 'bad'})
    with pytest.raises(AggregateUnavailable) as exc:
        read_scopes(table, [ALL_SCOPE], now)
    assert exc.value.reason == 'unexpected_shape'
    assert exc.value.aggregate == 'fleetPerformance'


def test_all_item_fleet_performance_entry_missing_total_vehicles():
    """Control (valid item) passes; a fleetPerformance entry missing totalVehicles
    raises unexpected_shape.
    """
    fp_bad = {'FLEET-X': {'fleetId': 'FLEET-X', 'name': 'X'}}  # no totalVehicles
    table, now = _published_all_scope_item({'totalFleets': 1, 'fleetPerformance': fp_bad})
    # Control: add totalVehicles — passes.
    table_ok, now_ok = _published_all_scope_item({
        'totalFleets': 1,
        'fleetPerformance': {'FLEET-X': {'fleetId': 'FLEET-X', 'name': 'X', 'totalVehicles': 3}},
    })
    _, items_ok = read_scopes(table_ok, [ALL_SCOPE], now_ok)
    assert ALL_SCOPE in items_ok

    with pytest.raises(AggregateUnavailable) as exc:
        read_scopes(table, [ALL_SCOPE], now)
    assert exc.value.reason == 'unexpected_shape'
    assert 'totalVehicles' in exc.value.aggregate


def test_all_item_fleet_performance_entry_missing_name():
    """Control (entry with a string name) passes; an entry without `name`, which
    the route serves as read, raises unexpected_shape instead of a KeyError 500.
    """
    table_ok, now_ok = _published_all_scope_item({
        'totalFleets': 1,
        'fleetPerformance': {'FLEET-X': {'fleetId': 'FLEET-X', 'name': 'X', 'totalVehicles': 3}},
    })
    _, items_ok = read_scopes(table_ok, [ALL_SCOPE], now_ok)
    assert ALL_SCOPE in items_ok

    for bad in ({'fleetId': 'FLEET-X', 'totalVehicles': 3},
                {'fleetId': 'FLEET-X', 'name': None, 'totalVehicles': 3}):
        table, now = _published_all_scope_item({'totalFleets': 1,
                                                'fleetPerformance': {'FLEET-X': bad}})
        with pytest.raises(AggregateUnavailable) as exc:
            read_scopes(table, [ALL_SCOPE], now)
        assert exc.value.reason == 'unexpected_shape'
        assert exc.value.aggregate == 'fleetPerformance.FLEET-X.name'


def test_fleet_item_missing_fleet_name_raises_unexpected_shape():
    """Control (valid fleet item with fleetName) passes; removing fleetName → unexpected_shape."""
    table, now = _published_fleet_item()
    # Control: valid fleet item passes.
    _, items = read_scopes(table, [_FA], now)
    assert _FA in items

    # Remove fleetName from the stored item.
    stored = dict(table.get_item({'metricKey': item_key('g-w1f', _FA)})['Item'])
    del stored['fleetName']
    table.put_item(stored)

    with pytest.raises(AggregateUnavailable) as exc:
        read_scopes(table, [_FA], now)
    assert exc.value.reason == 'unexpected_shape'
    assert exc.value.aggregate == 'fleetName'


def test_fleet_item_non_string_fleet_name_raises_unexpected_shape():
    """A fleetName that is not a string raises unexpected_shape."""
    table, now = _published_fleet_item({'fleetName': 42})
    with pytest.raises(AggregateUnavailable) as exc:
        read_scopes(table, [_FA], now)
    assert exc.value.reason == 'unexpected_shape'
    assert exc.value.aggregate == 'fleetName'


def _published_at(refreshed_at):
    table = _MemTable()
    publish(table, _minimal_items([ALL_SCOPE]), {}, 'g-fresh', refreshed_at)
    return table


@pytest.mark.parametrize('age_s, served', [(5399, True), (5401, False)])
def test_age_bound_is_90_minutes(age_s, served):
    refreshed_at = 1_000_000.0
    table = _published_at(refreshed_at)
    now = refreshed_at + age_s
    if served:
        manifest, items = read_scopes(table, [ALL_SCOPE], now)
        assert manifest['generationId'] == 'g-fresh'
        assert ALL_SCOPE in items
    else:
        with pytest.raises(AggregateUnavailable) as exc:
            read_scopes(table, [ALL_SCOPE], now)
        assert exc.value.reason == 'stale'
        assert exc.value.scope == 'manifest'


@pytest.mark.parametrize('ahead_s, served', [(299, True), (301, False)])
def test_future_skew_bound_is_5_minutes(ahead_s, served):
    refreshed_at = 1_000_000.0
    table = _published_at(refreshed_at)
    now = refreshed_at - ahead_s  # the manifest claims a time ahead of the reader
    if served:
        manifest, _ = read_scopes(table, [ALL_SCOPE], now)
        assert manifest['generationId'] == 'g-fresh'
    else:
        with pytest.raises(AggregateUnavailable) as exc:
            read_scopes(table, [ALL_SCOPE], now)
        assert exc.value.reason == 'stale'
        assert 'future_skew' in exc.value.detail



# ── C2: refresh_handler and _emit_emf ─────────────────────────────────────────

class _ScanFake:
    """Fake DynamoDB table that records scan kwargs and optionally raises."""
    def __init__(self, rows=(), raises=None):
        self.rows = list(rows)
        self.raises = raises
        self.calls: list = []

    def scan(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self.raises:
            raise self.raises
        return {'Items': self.rows}

    # Cache operations (only used when this fake doubles as the cache table).
    def put_item(self, Item): pass
    def get_item(self, Key): return {}
    def delete_item(self, Key): pass


def _fake_ddb(tables: dict):
    class _FakeDDB:
        def Table(self, name):
            return tables[name]
    return _FakeDDB()


def _av(v):
    """Plain value -> DynamoDB attribute value (str or number only, as the fixtures use)."""
    return {'S': v} if isinstance(v, str) else {'N': str(v)}


class _TripsQueryClient:
    """Fake low-level DynamoDB client for the trips read (spec 2026-12-19-cost-defects-f1-f2).

    Serves ``query`` on the totals index from plain rows, ``page_size`` items per
    page, and records every call. ``scan`` raises: the refresher must never Scan
    the trips table (F1: ~350M read units a week).
    """
    def __init__(self, rows=(), raises=None, page_size=2, index='vehicleId-tripTotals-index',
                 raises_for=None, raises_from_page=0):
        self.rows = list(rows)
        self.raises = raises
        self.raises_for = raises_for
        self.raises_from_page = raises_from_page
        self.page_size = page_size
        self.index = index
        self.calls: list = []
        self.scans = 0

    def scan(self, **kwargs):
        self.scans += 1
        raise AssertionError('trips table must not be scanned')

    def query(self, **kwargs):
        self.calls.append(dict(kwargs))
        vid = kwargs['ExpressionAttributeValues'][':v']['S']
        page_no = int((kwargs.get('ExclusiveStartKey') or {}).get('_i', {}).get('N', 0)) // self.page_size
        if (self.raises and (self.raises_for is None or vid == self.raises_for)
                and page_no >= self.raises_from_page):
            raise self.raises
        assert kwargs['IndexName'] == self.index, kwargs
        assert kwargs['KeyConditionExpression'] == '#v = :v', kwargs
        assert kwargs['ExpressionAttributeNames']['#v'] == 'vehicleId', kwargs
        mine = [r for r in self.rows if r.get('vehicleId') == vid]
        start = int((kwargs.get('ExclusiveStartKey') or {}).get('_i', {}).get('N', 0))
        page = mine[start:start + self.page_size]
        resp = {'Items': [{k: _av(v) for k, v in r.items()} for r in page],
                'ConsumedCapacity': {'CapacityUnits': 0.5}}
        if start + self.page_size < len(mine):
            resp['LastEvaluatedKey'] = {'_i': {'N': str(start + self.page_size)}}
        return resp


def _c2_tables(trips_rows=(), trips_raises=None, vehicles=None):
    """Return (tables dict, cache _MemTable) for refresh_handler fakes.

    ``tables['test-trips']`` is a _TripsQueryClient (the trips read goes through
    the low-level client); use _patch_boto3 to install both fakes.
    """
    cache = _MemTable()
    return {
        'test-vehicles':      _ScanFake(vehicles if vehicles is not None
                                        else [{'vehicleId': 'v1', 'fleetId': _FA, 'status': 'active'}]),
        'test-fleets':        _ScanFake([{'fleetId': _FA, 'name': 'Fleet A'}]),
        'test-trips':         _TripsQueryClient(trips_rows, raises=trips_raises),
        'test-safety-events': _ScanFake([]),
        'test-alerts':        _ScanFake([]),
        'test-cache':         cache,
    }, cache


def _patch_boto3(monkeypatch, tables):
    import boto3
    monkeypatch.setattr(boto3, 'resource', lambda *a, **kw: _fake_ddb(tables))
    monkeypatch.setattr(boto3, 'client', lambda *a, **kw: tables['test-trips'])


def test_refresh_handler_success_emits_exactly_one_emf_record(monkeypatch, capsys):
    """(a) A clean run emits one EMF record: succeeded=1, failed=0, scopes_not_computed=0;
    namespace, metric names and Stage dimension match the module constants.
    """
    import boto3
    tables, _cache = _c2_tables()
    _patch_boto3(monkeypatch, tables)

    t_before_ms = time.time() * 1000
    refresh_handler({}, None)
    t_after_ms = time.time() * 1000

    out = capsys.readouterr().out
    records = [json.loads(line) for line in out.splitlines() if line.strip().startswith('{')]
    assert len(records) == 1, f'expected 1 EMF record, got {len(records)}: {out!r}'
    rec = records[0]

    # EMF requires milliseconds since the epoch; CloudWatch drops a datapoint
    # outside its window, which silences every alarm (cycle 3, area A W1, m2).
    ts = rec['_aws']['Timestamp']
    assert isinstance(ts, int) and not isinstance(ts, bool)
    assert t_before_ms - 60_000 <= ts <= t_after_ms + 60_000, ts

    assert rec[_METRIC_REFRESH_SUCCEEDED] == 1
    assert rec[_METRIC_REFRESH_FAILED] == 0
    assert rec[_METRIC_SCOPES_NOT_COMPUTED] == 0
    assert rec[_METRIC_DIMENSION] == 'testing'  # DEPLOYMENT_STAGE from _env fixture

    cw = rec['_aws']['CloudWatchMetrics'][0]
    assert cw['Namespace'] == _EMF_NAMESPACE
    metric_names = {m['Name'] for m in cw['Metrics']}
    assert _METRIC_REFRESH_SUCCEEDED in metric_names
    assert _METRIC_REFRESH_FAILED in metric_names
    assert _METRIC_SCOPES_NOT_COMPUTED in metric_names
    # C2(a): dimension name is the literal 'Stage', not just self-referential.
    assert cw['Dimensions'] == [['Stage']], (
        f"EMF Dimensions must be [['Stage']], got {cw['Dimensions']!r}")
    # C2(b): exactly one manifest put; its generationId matches scope items'.
    manifest_puts = [p for p in _cache.puts if p.get('metricKey') == MANIFEST_KEY]
    assert len(manifest_puts) == 1, f'expected 1 manifest put, got {len(manifest_puts)}'
    expected_gen = manifest_puts[0]['generationId']
    scope_puts = [p for p in _cache.puts if (p.get('metricKey') or '').startswith(ITEM_PREFIX)]
    # The loop below is vacuous without items: the manifest's scopes must each
    # have been written (cycle 3, area A S4).
    assert {p.get('scope') for p in scope_puts} == set(manifest_puts[0]['scopes']), scope_puts
    assert set(manifest_puts[0]['scopes']) == {ALL_SCOPE, _FA}
    for sp in scope_puts:
        assert sp.get('generationId') == expected_gen, (
            f'scope item generationId {sp.get("generationId")!r} != '
            f'manifest generationId {expected_gen!r}')


def test_refresh_handler_trips_scan_raises_propagates_and_emits_failed(monkeypatch, capsys):
    """(b) A trips query that raises propagates out of refresh_handler; the EMF
    record has succeeded=0, failed=1; no manifest is written to the cache.
    """
    import boto3
    tables, cache = _c2_tables(trips_raises=RuntimeError('injected trips query error'))
    _patch_boto3(monkeypatch, tables)

    with pytest.raises(RuntimeError, match='injected trips query error'):
        refresh_handler({}, None)

    out = capsys.readouterr().out
    records = [json.loads(line) for line in out.splitlines() if line.strip().startswith('{')]
    assert len(records) == 1
    rec = records[0]
    assert rec[_METRIC_REFRESH_SUCCEEDED] == 0
    assert rec[_METRIC_REFRESH_FAILED] == 1
    assert not any(p.get('metricKey') == MANIFEST_KEY for p in cache.puts)


_F1_VEHICLES = [
    {'vehicleId': 'v1', 'fleetId': _FA, 'status': 'active'},
    {'vehicleId': 'v2', 'fleetId': _FA, 'status': 'active'},
    {'vehicleId': 'v3', 'status': 'active'},          # no fleet: counted in 'all' only
    {'vehicleId': 'v4', 'fleetId': _FA, 'status': 'parked'},  # no trips
]
_F1_TRIPS = (
    [{'vehicleId': 'v1', 'tripId': f't1-{i}', 'totalDistance': 10, 'durationMs': 3_600_000}
     for i in range(5)]                                   # 5 trips: three pages of 2
    + [{'vehicleId': 'v2', 'tripId': 't2', 'distance': 20}]   # legacy 'distance' field
    + [{'vehicleId': 'v3', 'tripId': 't3', 'totalDistance': 30}]
    + [{'vehicleId': 'vX', 'tripId': 'tx', 'totalDistance': 999}]  # vehicle row gone
)


def test_refresh_handler_reads_trips_by_query_never_scan(monkeypatch, capsys):
    """F1 (spec 2026-12-19-cost-defects-f1-f2): trips are read by one Query per
    vehicle on the totals index, following every page; the trips table is never
    scanned. Totals equal the per-vehicle sums.

    Mutants caught: trips back to scan_all (scan raises); pagination dropped (v1
    counts 2, not 5); vehicles de-duplicated wrongly / one skipped (count off).
    """
    tables, cache = _c2_tables(trips_rows=_F1_TRIPS, vehicles=_F1_VEHICLES)
    _patch_boto3(monkeypatch, tables)

    refresh_handler({}, None)

    trips = tables['test-trips']
    assert trips.scans == 0
    queried = [c['ExpressionAttributeValues'][':v']['S'] for c in trips.calls]
    assert sorted(set(queried)) == ['v1', 'v2', 'v3', 'v4']
    assert queried.count('v1') == 3, queried          # all three pages
    assert all(c['IndexName'] == 'vehicleId-tripTotals-index' for c in trips.calls)

    manifest = cache._store[MANIFEST_KEY]
    gen = manifest['generationId']
    all_row = cache._store[item_key(gen, ALL_SCOPE)]
    fa_row = cache._store[item_key(gen, _FA)]
    assert all_row['totalTrips'] == 7                  # v1 x5, v2, v3; vX not counted
    assert fa_row['totalTrips'] == 6                   # v1 x5, v2
    assert abs(float(all_row['totalMiles']) - 100 / _KPM) < 1e-6
    assert abs(float(fa_row['totalMiles']) - 70 / _KPM) < 1e-6
    assert 'trips_read_units=3.0 ' in capsys.readouterr().out   # 6 queries x 0.5 units


def test_refresh_handler_queries_every_chunk(monkeypatch):
    """F1 review c1 W1: vehicles are submitted in chunks; every chunk is read, so a
    fleet larger than one chunk is counted in full (staging: 4,303 vehicles, 64 a chunk).

    Chunks of 2: v1 v2 | v3 v4, so v3's trip is only counted if the second chunk's
    rows are. Mutants caught: only the first chunk queried; every chunk queried but
    only the first chunk's rows yielded (both total 6, not 7).
    """
    import dashboard_aggregates as _da
    monkeypatch.setattr(_da, '_TRIP_QUERY_CHUNK', 2)   # 4 vehicles -> chunks of 2 and 2
    tables, cache = _c2_tables(trips_rows=_F1_TRIPS, vehicles=_F1_VEHICLES)
    _patch_boto3(monkeypatch, tables)

    refresh_handler({}, None)

    queried = {c['ExpressionAttributeValues'][':v']['S'] for c in tables['test-trips'].calls}
    assert queried == {'v1', 'v2', 'v3', 'v4'}
    gen = cache._store[MANIFEST_KEY]['generationId']
    assert cache._store[item_key(gen, ALL_SCOPE)]['totalTrips'] == 7


def test_refresh_handler_one_vehicle_query_fails_run(monkeypatch, capsys):
    """F1: a Query error for any one vehicle fails the whole run (no manifest),
    so a vehicle whose trips couldn't be read is never published as zero trips.

    Mutant caught: _one() returning [] on error (run publishes 'all' = 6).
    """
    tables, cache = _c2_tables(trips_rows=_F1_TRIPS, vehicles=_F1_VEHICLES)
    tables['test-trips'].raises = RuntimeError('throttled v2')
    tables['test-trips'].raises_for = 'v2'
    _patch_boto3(monkeypatch, tables)

    with pytest.raises(RuntimeError, match='throttled v2'):
        refresh_handler({}, None)
    assert not any(p.get('metricKey') == MANIFEST_KEY for p in cache.puts)
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()
               if line.strip().startswith('{')]
    assert records[-1][_METRIC_REFRESH_FAILED] == 1


def test_refresh_handler_error_on_a_later_page_fails_run(monkeypatch, capsys):
    """F1 security review c1 S1: an error on a vehicle's second page also fails the
    run; its first page's rows are never published as that vehicle's total.

    Mutant caught: _one() returning the rows read so far on an error after page 1.
    """
    tables, cache = _c2_tables(trips_rows=_F1_TRIPS, vehicles=_F1_VEHICLES)
    tables['test-trips'].raises = RuntimeError('throttled v1 page 2')
    tables['test-trips'].raises_for = 'v1'
    tables['test-trips'].raises_from_page = 1
    _patch_boto3(monkeypatch, tables)

    with pytest.raises(RuntimeError, match='throttled v1 page 2'):
        refresh_handler({}, None)
    v1_pages = [c for c in tables['test-trips'].calls
                if c['ExpressionAttributeValues'][':v']['S'] == 'v1']
    assert len(v1_pages) == 2                     # page 1 read, page 2 raised
    assert not any(p.get('metricKey') == MANIFEST_KEY for p in cache.puts)
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()
               if line.strip().startswith('{')]
    assert records[-1][_METRIC_REFRESH_FAILED] == 1


def test_refresh_handler_requires_totals_index_env(monkeypatch):
    """F1: without TRIPS_TOTALS_INDEX_NAME the run fails rather than guess an index."""
    tables, cache = _c2_tables()
    _patch_boto3(monkeypatch, tables)
    monkeypatch.delenv('TRIPS_TOTALS_INDEX_NAME')
    with pytest.raises(KeyError):
        refresh_handler({}, None)
    assert tables['test-trips'].calls == [] and tables['test-trips'].scans == 0


def test_refresh_handler_bad_row_emits_scopes_not_computed(monkeypatch, capsys):
    """C2(c): A run with one failing trip row emits ScopesNotComputed equal to
    len(manifest['notComputed']), and that count is 2.

    Fails under mutant n4 (ScopesNotComputed always 0): EMF reports 0 while
    the manifest's notComputed carries FLEET-A and 'all' (2 scopes).
    """
    import boto3
    bad_trip = _BadTrip({'vehicleId': 'v1'})  # v1 belongs to _FA; fails _FA and 'all'
    tables, cache = _c2_tables()
    _patch_boto3(monkeypatch, tables)
    # A _BadTrip can't round-trip through the client fake's serializer; inject
    # it where the trips rows enter compute.
    import dashboard_aggregates as _da
    monkeypatch.setattr(_da, 'query_trips_by_vehicle', lambda *a, **kw: iter([bad_trip]))

    refresh_handler({}, None)

    out = capsys.readouterr().out
    records = [json.loads(line) for line in out.splitlines() if line.strip().startswith('{')]
    assert len(records) == 1
    rec = records[0]
    assert rec[_METRIC_REFRESH_SUCCEEDED] == 1  # run succeeded (compute + publish ran)

    manifest_puts = [p for p in cache.puts if p.get('metricKey') == MANIFEST_KEY]
    assert len(manifest_puts) == 1
    not_computed = manifest_puts[0].get('notComputed', [])
    assert len(not_computed) == 2, f'expected 2 not-computed scopes, got {not_computed!r}'
    assert rec[_METRIC_SCOPES_NOT_COMPUTED] == len(not_computed), (
        f'EMF ScopesNotComputed {rec[_METRIC_SCOPES_NOT_COMPUTED]} != '
        f'manifest notComputed count {len(not_computed)}')
    assert rec[_METRIC_SCOPES_NOT_COMPUTED] == 2


def test_refresh_handler_projections_cover_all_fields_compute_reads(monkeypatch):
    """(c) Projection strings passed to each scan include every field
    trip_miles and compute read.

    Fields trip_miles reads from a trip row:   totalDistance, distance, durationMs
    Fields compute reads from trips:           vehicleId (for _ss), + the above
    Fields compute reads from safety_events:   vehicleId, severity, timestamp (as #ts)
    Fields compute reads from vehicles:        vehicleId, fleetId, status (as #s)
    Fields compute reads from alerts:          vehicleId
    Fields compute reads from fleets:          fleetId, name (as #n)
    """
    import boto3
    tables, _cache = _c2_tables()
    _patch_boto3(monkeypatch, tables)

    refresh_handler({}, None)

    trips_call = tables['test-trips'].calls[0]
    trips_names = trips_call['ExpressionAttributeNames']
    projected = {trips_names[t.strip()] for t in trips_call['ProjectionExpression'].split(',')}
    assert projected == {'vehicleId', 'totalDistance', 'distance', 'durationMs'}, projected

    safety_proj = tables['test-safety-events'].calls[0]['ProjectionExpression']
    for field in ('vehicleId', 'severity'):
        assert field in safety_proj, f'safety projection missing {field!r}: {safety_proj!r}'
    # timestamp is aliased via ExpressionAttributeNames
    safety_attrs = tables['test-safety-events'].calls[0].get('ExpressionAttributeNames', {})
    assert 'timestamp' in safety_attrs.values(), (
        f'safety scan ExpressionAttributeNames should map to timestamp: {safety_attrs!r}'
    )

    vehicles_proj = tables['test-vehicles'].calls[0]['ProjectionExpression']
    for field in ('vehicleId', 'fleetId'):
        assert field in vehicles_proj, f'vehicles projection missing {field!r}: {vehicles_proj!r}'
    vehicles_attrs = tables['test-vehicles'].calls[0].get('ExpressionAttributeNames', {})
    assert 'status' in vehicles_attrs.values(), (
        f'vehicles scan ExpressionAttributeNames should map to status: {vehicles_attrs!r}')

    fleets_proj = tables['test-fleets'].calls[0]['ProjectionExpression']
    assert 'fleetId' in fleets_proj, f'fleets projection missing fleetId: {fleets_proj!r}'
    fleets_attrs = tables['test-fleets'].calls[0].get('ExpressionAttributeNames', {})
    assert 'name' in fleets_attrs.values(), (
        f'fleets scan ExpressionAttributeNames should map to name: {fleets_attrs!r}')

    alerts_proj = tables['test-alerts'].calls[0]['ProjectionExpression']
    assert 'vehicleId' in alerts_proj, f'alerts projection missing vehicleId: {alerts_proj!r}'



# ── W3: compute safety windows and vehicle counts ─────────────────────────────

def test_40_day_ms_event_is_not_in_30d():
    """A safety event 40 days old, expressed in milliseconds, must NOT appear in
    the 30d window (r2 mutant: ms→s conversion removed lets it count).
    """
    now = 1_700_000_000.0
    ts_ms = int((now - 40 * 86400) * 1000)  # 40 days ago in ms
    events = [{'vehicleId': 'v1', 'timestamp': ts_ms, 'severity': 'high'}]
    vehicles = [{'vehicleId': 'v1', 'fleetId': _FA}]
    fleets = [{'fleetId': _FA, 'name': 'A'}]

    items, failed = compute(vehicles, fleets, [], events, [], now)

    assert not failed
    assert items[ALL_SCOPE]['safetyCounts']['30d'] == 0, (
        '40-day-old ms-timestamp event must not appear in 30d'
    )


def test_40_day_s_event_is_not_in_30d():
    """A safety event 40 days old, expressed in seconds, must NOT appear in the
    30d window (r3 mutant: 30-day bound dropped lets it count).
    """
    now = 1_700_000_000.0
    ts_s = now - 40 * 86400  # 40 days ago in seconds
    events = [{'vehicleId': 'v1', 'timestamp': ts_s, 'severity': 'high'}]
    vehicles = [{'vehicleId': 'v1', 'fleetId': _FA}]
    fleets = [{'fleetId': _FA, 'name': 'A'}]

    items, failed = compute(vehicles, fleets, [], events, [], now)

    assert not failed
    assert items[ALL_SCOPE]['safetyCounts']['30d'] == 0, (
        '40-day-old s-timestamp event must not appear in 30d'
    )


@pytest.mark.parametrize('delta_s, in_7d, in_1h', [
    (7 * 86400 - 1, True,  False),  # just inside 7d window, outside 1h
    (7 * 86400 + 1, False, False),  # just outside 7d window
    (3599,           True,  True),   # just inside 1h window
    (3601,           True,  False),  # just outside 1h window, inside 7d
])
def test_safety_event_window_edges(delta_s, in_7d, in_1h):
    """Events just inside and just outside the 7d and 1h edges are bucketed correctly."""
    now = 1_700_000_000.0
    ts_s = now - delta_s
    events = [{'vehicleId': 'v1', 'timestamp': ts_s, 'severity': 'high'}]
    vehicles = [{'vehicleId': 'v1', 'fleetId': _FA}]
    fleets = [{'fleetId': _FA, 'name': 'A'}]

    items, _ = compute(vehicles, fleets, [], events, [], now)
    sc = items[ALL_SCOPE]['safetyCounts']

    assert sc['30d'] == 1, f'delta={delta_s}s: event must be in 30d'
    assert sc['7d'] == (1 if in_7d else 0), f'delta={delta_s}s: 7d expected {in_7d}'
    assert sc['1h'] == (1 if in_1h else 0), f'delta={delta_s}s: 1h expected {in_1h}'


def test_vehicle_counts_active_vs_total_per_scope():
    """totalVehicles and activeVehicles are computed per scope with a mix of statuses
    (r8 mutant: every vehicle counted active).
    """
    vehicles = [
        {'vehicleId': 'v1', 'fleetId': _FA, 'status': 'active'},
        {'vehicleId': 'v2', 'fleetId': _FA, 'status': 'inactive'},
        {'vehicleId': 'v3', 'fleetId': _FB, 'status': 'active'},
    ]
    fleets = [{'fleetId': _FA, 'name': 'A'}, {'fleetId': _FB, 'name': 'B'}]

    items, failed = compute(vehicles, fleets, [], [], [], 1_000_000.0)

    assert not failed
    assert items[ALL_SCOPE]['totalVehicles']  == 3
    assert items[ALL_SCOPE]['activeVehicles'] == 2
    assert items[_FA]['totalVehicles']  == 2
    assert items[_FA]['activeVehicles'] == 1
    assert items[_FB]['totalVehicles']  == 1
    assert items[_FB]['activeVehicles'] == 1



# ── W1: compute output shape ──────────────────────────────────────────────────

def test_compute_all_item_has_total_fleets_and_fleet_performance():
    """compute's `all` item has totalFleets == number of fleets and a fleetPerformance
    entry per fleet with a string name and numeric totalVehicles (r7 mutant: totalFleets
    row deleted, served as 0 with no test failing).
    """
    fleets = [
        {'fleetId': _FA, 'name': 'Fleet A'},
        {'fleetId': _FB, 'name': 'Fleet B'},
    ]
    vehicles = [
        {'vehicleId': 'v1', 'fleetId': _FA, 'status': 'active'},
        {'vehicleId': 'v2', 'fleetId': _FB, 'status': 'active'},
    ]
    items, failed = compute(vehicles, fleets, [], [], [], 1_000_000.0)

    assert not failed
    all_item = items[ALL_SCOPE]
    assert all_item['totalFleets'] == 2, 'totalFleets must equal the number of fleets'
    fp = all_item['fleetPerformance']
    assert isinstance(fp, dict)
    for fid in (_FA, _FB):
        assert fid in fp
        assert isinstance(fp[fid]['name'], str), f'fleetPerformance[{fid}].name must be str'
        assert isinstance(fp[fid]['totalVehicles'], (int, float)), (
            f'fleetPerformance[{fid}].totalVehicles must be numeric'
        )

    # Each fleet item must carry a string fleetName.
    assert isinstance(items[_FA]['fleetName'], str)
    assert isinstance(items[_FB]['fleetName'], str)



# ── W5: three-generation prune via publish ─────────────────────────────────────

def test_compute_coerces_non_string_fleet_name():
    """W1 (decision 2): compute coerces non-string fleet names to str(fleetId).

    Fixtures with numeric, empty, null and missing names all produce string names;
    every item produced by compute passes _check_item; and a round trip with a
    numeric name serves 200-shaped items.
    Mutant: name coercion removed — compute writes a Decimal name; _check_item
    raises unexpected_shape, and the route returns a permanent 503.
    """
    from decimal import Decimal

    now = 1_000_000.0
    gen_id = 'g-w1-coerce'
    fleets = [
        {'fleetId': 'FLEET-NUM',   'name': Decimal(123)},   # numeric → str(fleetId)
        {'fleetId': 'FLEET-EMPTY', 'name': ''},              # empty   → str(fleetId)
        {'fleetId': 'FLEET-NULL',  'name': None},            # null    → str(fleetId)
        {'fleetId': 'FLEET-MISS'},                           # missing → str(fleetId)
        {'fleetId': 'FLEET-OK',    'name': 'Real Name'},     # valid   → kept
    ]
    vehicles = [
        {'vehicleId': f'v{i}', 'fleetId': f['fleetId'], 'status': 'active'}
        for i, f in enumerate(fleets)
    ]
    # A fleet only vehicles reference (its row deleted while vehicles keep the
    # fleetId): compute names it from the vehicle rows' id, not the fleet map
    # (review cycle 3, area A W2, mutant m3).
    vehicles.append({'vehicleId': 'v-orphan', 'fleetId': 'FLEET-ORPHAN', 'status': 'active'})

    items, failed = compute(vehicles, fleets, [], [], [], now)
    assert not failed
    assert items['FLEET-ORPHAN']['fleetName'] == 'FLEET-ORPHAN'

    all_item = items[ALL_SCOPE]
    fp = all_item['fleetPerformance']
    for fid in ('FLEET-NUM', 'FLEET-EMPTY', 'FLEET-NULL', 'FLEET-MISS'):
        assert isinstance(fp[fid]['name'], str), f'fp[{fid}].name must be str'
        assert fp[fid]['name'] == fid, f'fp[{fid}].name must equal the fleetId'
        assert isinstance(items[fid]['fleetName'], str), f'{fid}.fleetName must be str'
        assert items[fid]['fleetName'] == fid
    assert fp['FLEET-OK']['name'] == 'Real Name', 'valid name must be preserved'

    # Every item passes _check_item (no unexpected_shape from a non-string name).
    for scope, item in items.items():
        _check_item({**item, 'generationId': gen_id}, gen_id, scope)

    # Round trip: compute → publish → read_scopes with a numeric name serves 200.
    table = _MemTable()
    publish(table, items, {}, gen_id, now)
    manifest, scope_items = read_scopes(table, [ALL_SCOPE, 'FLEET-NUM', 'FLEET-ORPHAN'], now)
    assert manifest['generationId'] == gen_id
    assert ALL_SCOPE in scope_items
    assert 'FLEET-NUM' in scope_items
    assert scope_items['FLEET-ORPHAN']['fleetName'] == 'FLEET-ORPHAN'


def test_three_generations_through_publish_keeps_only_two_newest():
    """Publishing three generations keeps only gen-2 and gen-3 items; gen-1 items
    including failure markers are pruned (r1 mutant: previous=None, prune never fires).

    gen-1: scopes=[all, FLEET-A], failed=['FLEET-FAIL']
    gen-2: scopes=[all, FLEET-A], failed=[]
    gen-3: scopes=[all],          failed=['FLEET-FAIL2']

    After three publishes the prune pass on gen-3 deletes gen-1.
    """
    table = _MemTable()
    now = 1_000_000.0

    publish(table, _minimal_items([ALL_SCOPE, _FA]),      {'FLEET-FAIL': 'BadRow'}, 'g1', now)
    publish(table, _minimal_items([ALL_SCOPE, _FA]),      {},                        'g2', now + 1)
    publish(table, _minimal_items([ALL_SCOPE]),           {'FLEET-FAIL2': 'OtherErr'}, 'g3', now + 2)

    # gen-1 pruned — scope items and failure marker
    for scope in (ALL_SCOPE, _FA, 'FLEET-FAIL'):
        assert table.get_item({'metricKey': item_key('g1', scope)}).get('Item') is None, (
            f'gen-1 item for {scope!r} should have been pruned'
        )

    # gen-2 survives
    for scope in (ALL_SCOPE, _FA):
        assert table.get_item({'metricKey': item_key('g2', scope)}).get('Item') is not None, (
            f'gen-2 item for {scope!r} must survive'
        )

    # gen-3 survives, including failure marker
    assert table.get_item({'metricKey': item_key('g3', ALL_SCOPE)}).get('Item') is not None
    assert table.get_item({'metricKey': item_key('g3', 'FLEET-FAIL2')}).get('Item') is not None



# ── Step 6: fleet whose fleetId == ALL_SCOPE ──────────────────────────────────

def test_fleet_named_all_counts_in_all_item_and_creates_no_separate_scope():
    """A fleet whose fleetId equals ALL_SCOPE ('all') must count its rows once in
    the 'all' accumulator and create no separate scope item.  It must not appear
    in totalFleets or fleetPerformance of the 'all' item (decision 2, last sentence).
    """
    # One vehicle belongs to the 'all' fleet, one to _FA.
    vehicles = [
        {'vehicleId': 'v1', 'fleetId': ALL_SCOPE, 'status': 'active'},
        {'vehicleId': 'v2', 'fleetId': _FA,       'status': 'active'},
    ]
    fleets = [
        {'fleetId': ALL_SCOPE, 'name': 'should-be-filtered'},
        {'fleetId': _FA,       'name': 'Fleet A'},
    ]

    items, failed = compute(vehicles, fleets, [], [], [], 1_000_000.0)

    assert not failed
    # Exactly two scope items: ALL_SCOPE and _FA — no third entry for the 'all' fleet.
    assert set(items) == {ALL_SCOPE, _FA}, (
        f'unexpected scopes in items: {set(items)}'
    )
    all_item = items[ALL_SCOPE]
    # Both vehicles count in the 'all' accumulator.
    assert all_item['totalVehicles'] == 2
    # The 'all' fleet does NOT count as a fleet in totalFleets.
    assert all_item['totalFleets'] == 1, (
        'totalFleets must count only real fleets, not the ALL_SCOPE fleet'
    )
    # fleetPerformance must not have an entry for ALL_SCOPE.
    assert ALL_SCOPE not in all_item['fleetPerformance'], (
        'fleetPerformance must not contain an entry for ALL_SCOPE'
    )
    assert _FA in all_item['fleetPerformance']


# ── issues/2026-10-18-safety-alerts-time-range-and-severity, defect (2) ────────
# SafetyProcessor copies the event catalog's numeric severity as a string ('1'..'4');
# GeofenceProcessor writes '3' / '1'. The catalog pairs them with severity_hint
# (4/P0 collision_detected, 3/P1 aeb_activation, 2/P2 speeding, 1/P3 harsh_braking), the
# same scale as the frontend's severityLabel. Named strings ('HIGH', 'LOW', ...) are what
# the managed-history backfill wrote. Before the fix every numeric row counted as 'other'.

def test_numeric_severities_map_to_the_catalog_scale():
    now = 1_700_000_000.0
    ts_ms = int((now - 60) * 1000)
    sev = ['4', '3', '3', '2', '1', 3, 'HIGH', 'low', '9', 'weird']
    events = [{'vehicleId': 'v1', 'timestamp': ts_ms, 'severity': s} for s in sev]
    vehicles = [{'vehicleId': 'v1', 'fleetId': _FA}]
    fleets = [{'fleetId': _FA, 'name': 'A'}]

    items, failed = compute(vehicles, fleets, [], events, [], now)

    assert not failed
    want = {'critical': 1, 'high': 4, 'medium': 1, 'low': 2, 'other': 2}
    assert items[ALL_SCOPE]['safety30d'] == want
    assert items[_FA]['safety30d'] == want


def test_a_huge_numeric_severity_is_other_without_reaching_int(monkeypatch):
    # int() of Decimal('9e999999') takes seconds (1e100000 already ~0.2 s), so one stored
    # severity like it would stall every refresh. severity_name checks the size first.
    # issues/2026-10-18-safety-alerts-time-range-and-severity
    import builtins
    from decimal import Decimal as _Dec
    import dashboard_aggregates as da

    def bounded_int(x, *args):
        assert not (isinstance(x, _Dec) and abs(x) >= 1000), f'int() reached with {x!r}'
        return builtins.int(x, *args)

    monkeypatch.setattr(da, 'int', bounded_int, raising=False)
    for raw in ('9e999999', '-9e999999', _Dec('4E+999999999'), '1e3', 1000):
        assert da.severity_name(raw) == 'other', raw
    assert [da.severity_name(r) for r in ('4', '3', 2, _Dec('1'))] == ['critical', 'high', 'medium', 'low']
