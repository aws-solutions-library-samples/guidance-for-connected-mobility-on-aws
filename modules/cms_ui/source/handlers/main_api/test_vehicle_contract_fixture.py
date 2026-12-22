# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""G6.0 contract fixture — generate / verify vehicle-contract-5.1.json.

Run normally:  byte-compares handler output against the saved fixture; fails
               instantly on any drift, including a hand-edit to the file.
Regenerate:    UPDATE_FIXTURE=1 python -m pytest ... -v

Cases (decisions.md 2026-10-23 ~23:20Z)
-----------------------------------------
a  history-only: snapshot present, no Redis          → snapshotStatus='ok', basis='history'
b  live-tier FWE: fresh message beats snapshot        → basis='live', liveTier.mode='fwe'
c  onboard stale: message 4 days old — snapshot wins  → basis='history', onboardLastMsgAt set
d  cloud-feed: feedLastMsgAt from DDB telemetry row   → basis='feed', feedLastMsgAt set
e  no snapshot item    → snapshotStatus='none'
f  snapshot read error → snapshotStatus='error'
list  /api/v1/vehicles summary (avgMileage, needsService, needsServiceUnknown)
map   /api/v1/vehicles/locations — one in-trip car and one parked car
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

# ── fixture path ─────────────────────────────────────────────────────────────

FIXTURE_PATH = os.path.normpath(os.path.join(
    SCRIPT_DIR,
    '../../frontend/src/components/vehicles/__fixtures__',
    'vehicle-contract-5.1.json',
))

# ── env / module stubs (before import index) ─────────────────────────────────

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
os.environ.setdefault('DEPLOYMENT_STAGE', 'test')
_CF_TABLES = {
    'VEHICLES_TABLE_NAME': 'cf-vehicles', 'FLEETS_TABLE_NAME': 'cf-fleets',
    'TRIPS_TABLE_NAME': 'cf-trips', 'SAFETY_EVENTS_TABLE_NAME': 'cf-safety',
    'MAINTENANCE_ALERTS_TABLE_NAME': 'cf-maint', 'TELEMETRY_TABLE_NAME': 'cf-tel',
    'DRIVERS_TABLE_NAME': 'cf-drivers', 'VEHICLE_CERTIFICATES_TABLE_NAME': 'cf-certs',
    'LIVE_PLAN_TABLE_NAME': 'cf-live-plan', 'CAMPAIGNS_TABLE_NAME': 'cf-camps',
    'DASHBOARD_METRICS_CACHE_TABLE': 'cf-cache', 'MODEL_MANIFEST_TABLE_NAME': 'cf-mm',
    'SERVICE_HISTORY_TABLE_NAME': 'cf-svc', 'VEHICLE_SNAPSHOT_TABLE_NAME': 'cf-snap',
}

import types as _types

_boto3 = MagicMock()
_boto3.resource.return_value = MagicMock()
_boto3.client.return_value = MagicMock()
sys.modules.setdefault('boto3', _boto3)

# boto3.dynamodb.conditions.Key is imported at runtime inside index.handler
# for telemetry table queries. Add submodule stubs so the import doesn't
# fail when boto3 is a MagicMock (not a real package).
if 'boto3.dynamodb' not in sys.modules:
    _b3_ddb_mod = _types.ModuleType('boto3.dynamodb')
    _b3_cond_mod = _types.ModuleType('boto3.dynamodb.conditions')
    _b3_cond_mod.Key = MagicMock(side_effect=lambda _name: MagicMock())  # returns a MagicMock condition
    sys.modules['boto3.dynamodb'] = _b3_ddb_mod
    sys.modules['boto3.dynamodb.conditions'] = _b3_cond_mod

_cache = MagicMock()
_cache.create_cached_dynamodb_client.return_value = MagicMock()
sys.modules.setdefault('cache_client', _cache)
sys.modules.setdefault('event_catalog_helper', MagicMock())

import index  # noqa: E402
import vehicle_list_summary as _vls  # noqa: E402
from test_redis_pipeline import FakeRedis  # noqa: E402

# ── timing constants (decisions.md 2026-10-23 ~23:20Z) ───────────────────────

_EOD_20251021 = 1761177599999  # end of 2025-10-21 UTC (snapshot asOf day)
_FRESH_TS = _EOD_20251021 + 1_000   # 1 s after asOf end → live beats snapshot
_STALE_TS = 1760659200000            # 2025-10-17T00:00Z — older than snapshot → snapshot wins
_FEED_TS  = _EOD_20251021 + 5_000   # 5 s after → feed beats snapshot
# Pinned "now" for detail b/c calls: 60 s after _FRESH_TS so (b) is within the
# 180 s staleness window (connected) and (c) is ~6 days old (disconnected).
_NOW_S_DETAIL = _FRESH_TS / 1000 + 60

_VID = 'VEH-CF-001'

_SNAP = {
    'vehicleId': _VID, 'schemaVersion': Decimal('1'),
    'runDate': '2025-10-21', 'dataThrough': '2025-10-21',
    'computedAt': '2025-10-22T00:05:00Z',
    'odometer':      {'value': Decimal('24500'), 'asOf': '2025-10-21', 'basis': 'history'},
    'batteryAge':    {'value': Decimal('365'),   'asOf': '2025-10-21', 'basis': 'history'},
    'batteryHealth': {'value': Decimal('91'),    'asOf': '2025-10-21', 'basis': 'history'},
    'batteryCharge': {'value': Decimal('72'),    'asOf': '2025-10-21', 'basis': 'history'},
    'tires':  {'asOf': '2025-10-21', 'basis': 'history', 'positions': {}},
    'service': {'open': Decimal('1'), 'openAsOf': '2025-10-21',
                'completed': Decimal('0'), 'completedAsOf': None, 'basis': 'history'},
    'faults': {'open': Decimal('0'), 'history': Decimal('0'), 'asOf': '2025-10-21', 'basis': 'history'},
}

_ENV_DETAIL = dict(_CF_TABLES)


# ── mock builders ─────────────────────────────────────────────────────────────

def _vrow(*, ds='vehicle-telemetry', ft='electric'):
    return {'vehicleId': _VID, 'vin': '1MERIDIAN0CF0001', 'fleetId': 'FLEET-CF',
            'dataSource': ds, 'fuelType': ft, 'status': 'active',
            'connectionStatus': 'disconnected', 'enrollmentStatus': 'ENROLLED'}


def _make_ddb(*, snap=_SNAP, snap_raises=False, ds='vehicle-telemetry', ft='electric',
               lp_item=None, tel_row=None):
    """Mock dynamodb resource (Table + batch_get_item) for detail cases."""
    import copy as _copy
    ddb = MagicMock()
    veh = MagicMock()
    veh.get_item.return_value = {'Item': _vrow(ds=ds, ft=ft)}
    veh.query.return_value = {'Items': [], 'Count': 0}
    flt = MagicMock()
    flt.get_item.return_value = {'Item': {'fleetId': 'FLEET-CF', 'name': 'CF Fleet'}}
    snp = MagicMock()
    if snap_raises:
        snp.get_item.side_effect = Exception('DynamoDB error')
    elif snap is None:
        snp.get_item.return_value = {}
    else:
        snp.get_item.return_value = {'Item': dict(snap)}
    lp = MagicMock()
    lp.get_item.return_value = {'Item': lp_item} if lp_item else {}
    gen = MagicMock()
    gen.get_item.return_value = {}
    gen.scan.return_value = {'Items': []}
    gen.query.return_value = {'Items': [], 'Count': 0}
    # Dedicated telemetry mock returns a deep copy per call so in-place
    # mutations by the handler between concurrent futures don't corrupt it.
    tel = MagicMock()
    tel.get_item.return_value = {}
    tel.scan.return_value = {'Items': []}
    if tel_row:
        tel.query.side_effect = lambda **_: {'Items': [_copy.deepcopy(tel_row)], 'Count': 1}
    else:
        tel.query.return_value = {'Items': [], 'Count': 0}

    _tel_name = _CF_TABLES['TELEMETRY_TABLE_NAME'].lower()

    def _t(name: str):
        n = (name or '').lower()
        if 'vehicles' in n and 'cert' not in n and 'enroll' not in n: return veh
        if 'fleet' in n and 'enroll' not in n: return flt
        if 'snapshot' in n or n.endswith('snap'): return snp
        if 'live-plan' in n or 'live_plan' in n: return lp
        if n == _tel_name: return tel
        return gen

    ddb.Table.side_effect = _t
    return ddb


def _sorted(obj):
    if isinstance(obj, dict):
        return {k: _sorted(v) for k, v in sorted(obj.items())}
    if isinstance(obj, list):
        return [_sorted(v) for v in obj]
    return obj


def _detail(ddb, *, live=None):
    event = {
        'httpMethod': 'GET', 'path': f'/api/v1/vehicles/{_VID}', 'body': None,
        'requestContext': {'authorizer': {'claims': {'cognito:groups': 'platform-admin'}}},
        'queryStringParameters': None, 'pathParameters': {'vehicleId': _VID}, 'headers': {},
    }
    ps = [patch.object(index, 'dynamodb', ddb),
          patch.object(index, '_get_redis', return_value=None),
          patch.dict(os.environ, _ENV_DETAIL)]
    if live is not None:
        ps.append(patch.object(index, '_build_live_vehicle_state', return_value=live))
    for p in ps:
        p.start()
    try:
        resp = index.handler(event, {})
    finally:
        for p in ps:
            p.stop()
    assert resp['statusCode'] == 200, resp.get('body', '')[:200]
    return json.loads(resp['body'])['vehicle']


# ── fixture gatherer ───────────────────────────────────────────────────────────

def _gather():
    """Run every handler case and return the fixture dict (values JSON-safe)."""
    out = {}

    # (a) history-only: no Redis, snapshot present
    out['a_history_only'] = _sorted(_detail(_make_ddb()))

    # (b) live-tier FWE car with fresh message newer than snapshot
    # Pin time.time to _NOW_S_DETAIL so resolve_connection_status sees (b)'s
    # lastConnectedAt as 60 s ago (< 180 s window → connected).
    with patch('time.time', return_value=_NOW_S_DETAIL):
        out['b_live_fwe_fresh'] = _sorted(_detail(
            _make_ddb(lp_item={'planDate': 'roster', 'sk': _VID, 'state': 'live', 'mode': 'fwe'}),
            live={
                'odometer': 25100.0, 'fuelLevel': 65.0,
                'metaLastSeenAt': str(_FRESH_TS), 'lastUpdated': str(_FRESH_TS),
                'lastConnectedAt': str(_FRESH_TS),
                'telemetrySource': 'fleetwise',
                'connectionStatus': 'connected', 'enrollmentStatus': 'ACTIVE', 'liveSignals': [],
            }))

    # (c) onboard stale: message 4 days old — snapshot wins
    # Same clock: (c)'s lastConnectedAt is ~6 days before _NOW_S_DETAIL → disconnected.
    with patch('time.time', return_value=_NOW_S_DETAIL):
        out['c_onboard_stale'] = _sorted(_detail(
            _make_ddb(),
            live={
                'odometer': 22000.0, 'fuelLevel': 55.0,
                'metaLastSeenAt': str(_STALE_TS), 'lastUpdated': str(_STALE_TS),
                'lastConnectedAt': str(_STALE_TS),
                'telemetrySource': 'mqtt_direct',
                'connectionStatus': 'connected', 'enrollmentStatus': 'ACTIVE', 'liveSignals': [],
            }))

    # (d) cloud-feed car with DDB telemetry row newer than snapshot → feed wins
    out['d_cloud_feed'] = _sorted(_detail(_make_ddb(
        ds='cloud-telemetry', ft='gasoline',
        tel_row={'vehicleId': _VID, 'timestamp': _FEED_TS,
                 # 243 is stored in metres since VSS 6.1; the response stays miles (24600).
                 'odometer': 24600.0 * 1609.344, 'fuelLevel': 48.0, 'source': 'cloud-oem1'})))

    # (e) no snapshot item → snapshotStatus='none'
    out['e_no_snapshot'] = _sorted(_detail(_make_ddb(snap=None)))

    # (f) snapshot read error → snapshotStatus='error'
    out['f_snap_error'] = _sorted(_detail(_make_ddb(snap_raises=True)))

    # ── list summary ─────────────────────────────────────────────────────────
    # 3 vehicles (all disconnected): V1 snap service.open=1, V2 snap svc.open=0, V3 no snap
    # → avgMileage=15000 (V1+V2), needsService=1 (V1), needsServiceUnknown=1 (V3)
    _vl1 = {'vehicleId': 'VEH-CF-L01', 'vin': 'VCFL001', 'fleetId': 'FLEET-CF',
             'dataSource': 'vehicle-telemetry', 'connectionStatus': 'disconnected',
             'createdAt': '2026-01-01T00:00:00+00:00'}
    _vl2 = {'vehicleId': 'VEH-CF-L02', 'vin': 'VCFL002', 'fleetId': 'FLEET-CF',
             'dataSource': 'vehicle-telemetry', 'connectionStatus': 'disconnected',
             'createdAt': '2026-01-02T00:00:00+00:00'}
    _vl3 = {'vehicleId': 'VEH-CF-L03', 'vin': 'VCFL003', 'fleetId': 'FLEET-CF',
             'dataSource': 'vehicle-telemetry', 'connectionStatus': 'disconnected',
             'createdAt': '2026-01-03T00:00:00+00:00'}
    _sl1 = {'vehicleId': 'VEH-CF-L01',
            'odometer': {'value': Decimal('10000'), 'asOf': '2025-10-21', 'basis': 'history'},
            'service': {'open': Decimal('1'), 'openAsOf': '2025-10-21'}}
    _sl2 = {'vehicleId': 'VEH-CF-L02',
            'odometer': {'value': Decimal('20000'), 'asOf': '2025-10-21', 'basis': 'history'},
            'service': {'open': Decimal('0'), 'openAsOf': '2025-10-21'}}
    _vls._alerts_cache.update({'at': 0.0, 'ids': None})
    _vls._snapshot_cache.clear()

    class _FlatScan:
        def __init__(self, items):
            self.scan = MagicMock(return_value={'Items': list(items), 'Count': len(items)})
            self.query = MagicMock(return_value={'Items': [], 'Count': 0})
            self.get_item = MagicMock(return_value={})

    list_ddb = MagicMock()
    _tables_l = {
        'cf-vehicles': _FlatScan([_vl1, _vl2, _vl3]),
        'cf-maint':    _FlatScan([]),
    }
    list_ddb.Table.side_effect = lambda n: _tables_l.get(n, _FlatScan([]))
    list_ddb.batch_get_item.return_value = {
        'Responses': {'cf-snap': [_sl1, _sl2]},
        'UnprocessedKeys': {},
    }
    _list_event = {
        'httpMethod': 'GET', 'path': '/api/v1/vehicles', 'body': None,
        'requestContext': {'authorizer': {'claims': {'cognito:groups': 'platform-admin'}}},
        'queryStringParameters': {'limit': '25', 'page': '1'},
        'pathParameters': None, 'headers': {},
    }
    with patch.object(index, 'dynamodb', list_ddb), \
         patch.object(index, '_get_redis', return_value=None), \
         patch.dict(os.environ, _CF_TABLES):
        lr = index.handler(_list_event, {})
    assert lr['statusCode'] == 200, lr.get('body', '')[:200]
    out['list_summary'] = _sorted(json.loads(lr['body'])['summary'])

    # ── map: one in-trip car, one parked ─────────────────────────────────────
    _NOW_MS_MAP = 1761177600000  # fixed epoch ms (2025-10-22T00:00Z) for stable fixture
    _map_veh = [
        {'vehicleId': 'MAP-001', 'vin': 'VMAP001', 'fleetId': 'FLEET-MAP'},
        {'vehicleId': 'MAP-002', 'vin': 'VMAP002', 'fleetId': 'FLEET-MAP'},
    ]
    _map_hashes = {
        'signal_catalog:reverse': {
            '1': 'lat|Vehicle.Lat|deg|double',
            '2': 'lng|Vehicle.Lng|deg|double',
            '3': 'speed|Vehicle.Speed|mph|double',
        },
        # MAP-001: in-trip (tripId + speed>0 + connected)
        'vehicle:MAP-001:meta': {
            'connectionStatus': 'connected', 'lastSeenAt': str(_NOW_MS_MAP),
            'lastConnectedAt': str(_NOW_MS_MAP), 'source': 'fleetwise', 'tripId': 'TRIP-MAP-001',
        },
        'vehicle:MAP-001:signals':    {'1': '37.77', '2': '-122.41', '3': '35.0'},
        'vehicle:MAP-001:timestamps': {'1': str(_NOW_MS_MAP), '2': str(_NOW_MS_MAP),
                                        '3': str(_NOW_MS_MAP)},
        # MAP-002: parked (no tripId, no speed)
        'vehicle:MAP-002:meta': {
            'connectionStatus': 'connected', 'lastSeenAt': str(_NOW_MS_MAP),
            'lastConnectedAt': str(_NOW_MS_MAP), 'source': 'fleetwise',
        },
        'vehicle:MAP-002:signals':    {'1': '40.71', '2': '-74.00'},
        'vehicle:MAP-002:timestamps': {'1': str(_NOW_MS_MAP), '2': str(_NOW_MS_MAP)},
    }

    class _FlatVehScan:
        def __init__(self, items):
            self._items = items
        def scan(self, **kw):
            start = (kw.get('ExclusiveStartKey') or {}).get('__i', 0)
            return {'Items': list(self._items[start:]), 'Count': len(self._items)}
        def get_item(self, **_):
            return {}

    _map_ddb = MagicMock()
    _map_event = {
        'httpMethod': 'GET', 'path': '/api/v1/vehicles/locations', 'body': None,
        'requestContext': {'authorizer': {
            'claims': {'cognito:groups': 'platform-admin', 'email': 'a@example.com'}}},
        'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
    }
    with FakeRedis(_map_hashes) as _srv:
        _rc = index._RedisClient(_srv.host, _srv.port, timeout=2)
        with patch.object(index, 'dynamodb', _map_ddb), \
             patch.object(index, '_get_redis', return_value=_rc), \
             patch.object(index, '_signal_catalog', None), \
             patch('time.time', return_value=_NOW_MS_MAP / 1000), \
             patch.dict(os.environ, _CF_TABLES):
            _map_tables = {
                os.environ['VEHICLES_TABLE_NAME']: _FlatVehScan(_map_veh),
                os.environ['DASHBOARD_METRICS_CACHE_TABLE']: _FlatVehScan([]),
                # the map's fleet name comes from the fleet record (tasks.md 6.2)
                os.environ['FLEETS_TABLE_NAME']: _FlatVehScan([{'fleetId': 'FLEET-MAP', 'name': 'Map Fleet'}]),
            }
            _map_ddb.Table.side_effect = lambda n: _map_tables.get(n, MagicMock())
            mr = index.handler(_map_event, {})
    assert mr['statusCode'] == 200, mr.get('body', '')[:200]
    _map_body = json.loads(mr['body'])
    _map_body.pop('timestamp', None)   # server response time — not part of contract
    out['map'] = _sorted(_map_body)

    return out


# ── test ──────────────────────────────────────────────────────────────────────

class TestContractFixture(unittest.TestCase):
    """G6.0: generate vehicle-contract-5.1.json and byte-compare.

    Byte-compare failure demo: if you hand-edit the saved file — e.g. change
    ``"snapshotStatus": "ok"`` to ``"snapshotStatus": "none"`` — the test fails
    with an AssertionError naming the mismatch key path, because the handler
    still produces "ok" and the file no longer matches.
    """

    def test_fixture_matches_handler_output(self):
        """G6.0: regenerated output is byte-identical to vehicle-contract-5.1.json."""
        generated = json.dumps(_gather(), indent=2, sort_keys=True)
        if os.environ.get('UPDATE_FIXTURE'):
            os.makedirs(os.path.dirname(FIXTURE_PATH), exist_ok=True)
            with open(FIXTURE_PATH, 'w') as fh:
                fh.write(generated + '\n')
            self.skipTest('UPDATE_FIXTURE set — fixture written')
        self.assertTrue(os.path.exists(FIXTURE_PATH),
                        f'Fixture not found; run UPDATE_FIXTURE=1 pytest to generate: {FIXTURE_PATH}')
        with open(FIXTURE_PATH) as fh:
            on_disk = fh.read().rstrip('\n')
        self.assertEqual(
            generated, on_disk,
            'Handler output no longer matches vehicle-contract-5.1.json — '
            'rerun with UPDATE_FIXTURE=1 if the change is intentional, '
            'or revert the file edit if it was accidental.',
        )

    def test_b_and_c_connection_status(self):
        """W3/S3: case (b) resolves connected and (c) disconnected at fixture clock.

        time.time is pinned to _NOW_S_DETAIL inside _gather(), 60 s after (b)'s
        lastConnectedAt.  Within the 180 s staleness window → connected.
        (c)'s lastConnectedAt is ~6 days earlier → disconnected.
        """
        data = _gather()
        self.assertEqual(
            data['b_live_fwe_fresh']['connectionStatus'], 'connected',
            '(b) fresh live-FWE car must resolve connected at fixture clock',
        )
        self.assertEqual(
            data['c_onboard_stale']['connectionStatus'], 'disconnected',
            '(c) stale onboard car must resolve disconnected at fixture clock',
        )


if __name__ == '__main__':
    unittest.main()
