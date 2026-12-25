"""GET /api/v1/vehicles/locations: the last-known-state fallback stays bounded.

issues/2026-10-07-fleet-map-locations-route-times-out

The fallback called ``_build_live_vehicle_state`` (three new TCP connections)
for every registry vehicle not in the geo index: ~4,245 of 4,250 on staging,
32-60 s per call, past API Gateway's 29 s, so the fleet map drew nothing. The
fix asks Redis once, pipelined, which vehicles have meta.

These tests run the real handler and the real ``_RedisClient`` against
``FakeRedis``, a TCP server on 127.0.0.1, so the counts below are commands the
server actually received.
"""

from __future__ import annotations

import json
import os
import sys
import time
import unittest
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)
cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', cache_stub)
sys.modules.setdefault('event_catalog_helper', MagicMock())

import index  # noqa: E402
from test_redis_pipeline import FakeRedis  # noqa: E402

ENV = {
    'VEHICLES_TABLE_NAME': 'loc-vehicles',
    'FLEETS_TABLE_NAME': 'loc-fleets',
    'TRIPS_TABLE_NAME': 'loc-trips',
    'SAFETY_EVENTS_TABLE_NAME': 'loc-safety-events',
    'MAINTENANCE_ALERTS_TABLE_NAME': 'loc-maintenance-alerts',
    'FLEET_ENROLLMENT_TABLE_NAME': 'loc-enrollment',
    'DASHBOARD_METRICS_CACHE_TABLE': 'loc-cache',
    'DRIVERS_TABLE_NAME': 'loc-drivers',
    'SERVICE_HISTORY_TABLE_NAME': 'loc-service-history',
    'USER_POOL_ID': 'us-east-1_EXAMPLE',
    'DEPLOYMENT_STAGE': 'test',
}

N_VEHICLES = 300
PAGE = 50
NOW_MS = int(time.time() * 1000)
OLD_MS = NOW_MS - 40 * 86400 * 1000

# Vehicles with Redis state. Positions are distinct so a mix-up shows.
LIVE = {
    'V-001': (47.61, -122.33),
    'V-150': (33.75, -84.39),
    'V-299': (40.71, -74.01),
}
META_NO_POSITION = 'V-077'
STALE = 'V-200'          # has a position, last reported 40 days ago
STORED_POSITION = 'V-010'  # lastLat/lastLng on the DDB row (base list)
NO_FLEET = 'V-270'         # registry row without fleetId, in the geo index


def _vehicles():
    rows = []
    for i in range(N_VEHICLES):
        vid = f'V-{i:03d}'
        # V-299 (live, last-known state) belongs to another fleet: the scope tests use it.
        fleet = 'FLEET-B' if vid == 'V-299' else 'FLEET-A'
        row = {'vehicleId': vid, 'vin': f'VIN{i:014d}', 'fleetId': fleet, 'make': 'Meridian', 'model': 'M'}
        if vid == NO_FLEET:
            # Registered but in no fleet (fleet delete and bulk unenroll remove fleetId, keep the row).
            del row['fleetId']
        if vid == STORED_POSITION:
            row.update({'lastLat': '45.5', 'lastLng': '-122.6'})
        rows.append(row)
    return rows


def _hashes():
    h = {'signal_catalog:reverse': {'1': 'lat|Vehicle.Lat|deg|double', '2': 'lng|Vehicle.Lng|deg|double'}}

    def put(vid, lat, lng, ts):
        h[f'vehicle:{vid}:meta'] = {'connectionStatus': 'connected', 'lastConnectedAt': str(ts),
                                    'lastSeenAt': str(ts), 'source': 'simulator'}
        if lat is not None:
            h[f'vehicle:{vid}:signals'] = {'1': str(lat), '2': str(lng)}
            h[f'vehicle:{vid}:timestamps'] = {'1': str(ts), '2': str(ts)}

    for vid, (lat, lng) in LIVE.items():
        put(vid, lat, lng, NOW_MS)
    put(META_NO_POSITION, None, None, NOW_MS)
    put(STALE, 10.0, 10.0, OLD_MS)
    return h


class _Paged:
    def __init__(self, items, page_size):
        self.items, self.page_size = items, page_size
        self.scan = MagicMock(side_effect=self._scan)

    def _scan(self, **kw):
        start = (kw.get('ExclusiveStartKey') or {}).get('__i', 0)
        page = [dict(i) for i in self.items[start:start + self.page_size]]
        out = {'Items': page, 'Count': len(page)}
        if start + self.page_size < len(self.items):
            out['LastEvaluatedKey'] = {'__i': start + self.page_size}
        return out


def _call(srv, claims=None):
    vehicles = _Paged(_vehicles(), PAGE)
    cache = MagicMock()
    cache.get_item.return_value = {}
    dyn = MagicMock()
    dyn.Table.side_effect = lambda name: {ENV['VEHICLES_TABLE_NAME']: vehicles,
                                           ENV['DASHBOARD_METRICS_CACHE_TABLE']: cache}.get(name, MagicMock())
    event = {
        'httpMethod': 'GET', 'path': '/api/v1/vehicles/locations', 'body': None,
        'requestContext': {'authorizer': {'claims': claims or {'email': 'a@example.com', 'cognito:groups': 'platform-admin'}}},
        'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
    }
    client = index._RedisClient(srv.host, srv.port, timeout=2)
    with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', dyn), \
            patch.object(index, '_get_redis', return_value=client), \
            patch.object(index, '_signal_catalog', None):
        resp = index.handler(event, {})
    _call.cache = cache
    return resp['statusCode'], json.loads(resp['body'])


class TestLocationsFallback(unittest.TestCase):
    def test_returns_last_known_positions_with_bounded_redis_reads(self):
        with FakeRedis(_hashes()) as srv:
            status, body = _call(srv)
        self.assertEqual(status, 200, body)
        got = {v['vehicleId']: (v['lat'], v['lng']) for v in body['vehicles']}
        expected = dict(LIVE)
        expected[STORED_POSITION] = (45.5, -122.6)
        self.assertEqual(got, expected)
        self.assertEqual(body['total'], N_VEHICLES)
        # One pipelined EXISTS per candidate, all on ONE connection.
        self.assertEqual(srv.commands.get('EXISTS'), N_VEHICLES - 1)
        # Live state is built only for the 5 vehicles that have meta (3 HGETALLs
        # each) plus one catalog read. Without the pre-check this is 3 x 299 + 1.
        self.assertLessEqual(srv.commands.get('HGETALL', 0), 3 * 5 + 1)
        self.assertLess(srv.connections, 25)

    def test_failed_meta_check_skips_the_fallback_but_keeps_the_rest(self):
        with FakeRedis(_hashes(), error_on='EXISTS') as srv:
            status, body = _call(srv)
        self.assertEqual(status, 200, body)
        got = {v['vehicleId'] for v in body['vehicles']}
        # The base list (stored position) still comes back; nothing is built per
        # vehicle, so a failed read cannot turn into a 299-vehicle loop.
        self.assertEqual(got, {STORED_POSITION})
        self.assertLessEqual(srv.commands.get('HGETALL', 0), 1)

    def test_fixture_puts_live_vehicles_past_the_first_scan_page(self):
        idx = sorted(int(v.split('-')[1]) for v in LIVE)
        self.assertGreater(idx[-1], PAGE)
        self.assertGreater(N_VEHICLES, 3 * PAGE)


def _bulk(s):
    b = s.encode()
    return b"$%d\r\n%s\r\n" % (len(b), b)


class _GeoRedis(FakeRedis):
    """FakeRedis whose geo index holds members, replying in GEOSEARCH WITHCOORD's real shape:
    an array of [member, [lng, lat]] arrays."""

    # V-OTHER is in the geo index but not in the registry rows a caller is scoped to.
    members = [('V-001', '-122.30000', '47.60000'), ('V-250', '-84.38800', '33.74900'),
               ('V-260', '-73.98000', '40.75000'), ('V-OTHER', '-0.12000', '51.50000'),
               (NO_FLEET, '-97.74000', '30.27000')]

    def _reply(self, cmd):
        if str(cmd[0]).upper() == 'GEOSEARCH':
            with self._lock:
                self.commands['GEOSEARCH'] = self.commands.get('GEOSEARCH', 0) + 1
            out = b"*%d\r\n" % len(self.members)
            for m, lng, lat in self.members:
                out += b"*2\r\n" + _bulk(m) + b"*2\r\n" + _bulk(lng) + _bulk(lat)
            return out
        return super()._reply(cmd)


class TestGeoIndexSource(unittest.TestCase):
    def test_every_geo_member_is_returned_at_its_geo_position(self):
        # The old parser flattened the nested reply: one member came back at (0, 0),
        # and of three only the first survived.
        with _GeoRedis(_hashes()) as srv:
            status, body = _call(srv)
        self.assertEqual(status, 200, body)
        got = {v['vehicleId']: (v['lat'], v['lng']) for v in body['vehicles']}
        self.assertEqual(got['V-001'], (47.6, -122.3))     # geo wins over last-known state
        self.assertEqual(got['V-250'], (33.749, -84.388))  # geo only, no meta
        self.assertEqual(got['V-260'], (40.75, -73.98))
        self.assertEqual(got['V-150'], LIVE['V-150'])      # last-known state, not in geo
        self.assertEqual(set(got), {'V-001', 'V-250', 'V-260', NO_FLEET, 'V-150', 'V-299', STORED_POSITION})
        # A geo member with no registry row is never drawn, not even for an admin; a registered
        # vehicle in no fleet is (narrow review W: only the missing ROW is the test).
        self.assertNotIn('V-OTHER', got)
        self.assertEqual(got[NO_FLEET], (30.27, -97.74))
        # Geo members are not candidates for the last-known-state pre-check.
        self.assertEqual(srv.commands.get('EXISTS'), N_VEHICLES - 1 - 4)

    def test_a_single_geo_member_keeps_its_position(self):
        with _GeoRedis(_hashes()) as srv:
            srv.members = [('V-250', '-84.38800', '33.74900')]
            status, body = _call(srv)
        got = {v['vehicleId']: (v['lat'], v['lng']) for v in body['vehicles']}
        self.assertEqual(got['V-250'], (33.749, -84.388))




OPERATOR_A = {'email': 'o@example.com', 'cognito:groups': 'fleet-operator', 'custom:fleetIds': 'FLEET-A'}
OPERATOR_Z = {'email': 'z@example.com', 'cognito:groups': 'fleet-operator', 'custom:fleetIds': 'FLEET-Z'}


class TestFleetScope(unittest.TestCase):
    """The route used to return every fleet's positions to any caller (it timed out, so
    in practice nobody got them). Now that it answers, a scoped caller sees only their
    fleets' vehicles, from every source (stored position, geo index, last-known state)."""

    def test_admin_sees_every_fleet(self):
        with _GeoRedis(_hashes()) as srv:
            status, body = _call(srv)
        self.assertEqual(status, 200, body)
        got = {v['vehicleId'] for v in body['vehicles']}
        self.assertIn('V-299', got)       # FLEET-B, last-known state
        self.assertIn('V-260', got)       # geo index, registered
        self.assertIn(NO_FLEET, got)      # geo index, registered, no fleet
        self.assertNotIn('V-OTHER', got)  # geo index, no registry row

    def test_operator_sees_only_their_fleet_from_every_source(self):
        with _GeoRedis(_hashes()) as srv:
            status, body = _call(srv, OPERATOR_A)
        self.assertEqual(status, 200, body)
        got = {v['vehicleId'] for v in body['vehicles']}
        self.assertEqual(got, {'V-001', 'V-150', STORED_POSITION, 'V-250', 'V-260'})
        self.assertNotIn(NO_FLEET, got)  # registered, but not in the operator's fleet
        self.assertTrue(all(v['fleetId'] == 'FLEET-A' for v in body['vehicles']))
        self.assertEqual(body['total'], N_VEHICLES - 2)  # all but V-299 (FLEET-B) and NO_FLEET

    def test_operator_of_another_fleet_sees_nothing(self):
        with _GeoRedis(_hashes()) as srv:
            status, body = _call(srv, OPERATOR_Z)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['vehicles'], [])
        self.assertEqual(body['total'], 0)

    def test_scoped_caller_is_never_served_the_unfiltered_cache(self):
        with _GeoRedis(_hashes()) as srv:
            _call(srv, OPERATOR_Z)
            self.assertFalse(_call.cache.get_item.called)
            _call(srv)
            self.assertTrue(_call.cache.get_item.called)


if __name__ == '__main__':
    unittest.main()


# ── Stage B tests: inTrip and fleetName (should FAIL before B implementation) ─

class TestInTripField(unittest.TestCase):
    """B.2: inTrip from data; fleetName from fleet record."""

    def test_vehicle_with_current_trip_id_is_in_trip(self):
        """B.2 / C4: inTrip=True when live state has currentTripId AND motion signal."""
        hashes = dict(_hashes())
        # Add a currentTripId to V-001's meta AND a speed signal (C4: need motion)
        hashes['vehicle:V-001:meta']['tripId'] = 'TRIP-999'
        hashes['signal_catalog:reverse']['3'] = 'speed|Vehicle.Speed|mph|double'
        hashes['vehicle:V-001:signals']['3'] = '45.0'
        hashes['vehicle:V-001:timestamps']['3'] = str(NOW_MS)
        with FakeRedis(hashes) as srv:
            status, body = _call(srv)
        v001 = next(v for v in body['vehicles'] if v['vehicleId'] == 'V-001')
        self.assertTrue(v001.get('inTrip'), "V-001 has currentTripId and speed>0 so inTrip must be True")

    def test_vehicle_without_trip_is_not_in_trip(self):
        """B.2: inTrip=False when live state has no currentTripId."""
        with FakeRedis(_hashes()) as srv:
            status, body = _call(srv)
        v150 = next(v for v in body['vehicles'] if v['vehicleId'] == 'V-150')
        self.assertFalse(v150.get('inTrip'), "V-150 has no tripId so inTrip must be False")

    def test_in_trip_is_never_random(self):
        """B.2: inTrip must be a boolean derived from data, not Math.random()."""
        with FakeRedis(_hashes()) as srv:
            _, body = _call(srv)
        in_trips = {v['vehicleId']: v.get('inTrip') for v in body['vehicles']}
        for vid, val in in_trips.items():
            self.assertIsInstance(val, bool,
                f"{vid} inTrip must be bool, got {type(val).__name__!r}")

    def test_fleet_name_from_fleet_record(self):
        """B.2: fleetName is read from the fleets table (one scan, not per car)."""
        # The test DDB mock returns a MagicMock for the fleets table.
        # To verify fleetName is populated, we need to set up a fake fleets table.
        vehicles = _vehicles()
        fleet_items = [
            {'fleetId': 'FLEET-A', 'name': 'Fleet Alpha'},
            {'fleetId': 'FLEET-B', 'name': 'Fleet Bravo'},
        ]

        class FakeFleets:
            def scan(self, **_):
                return {'Items': fleet_items}

        dyn = MagicMock()
        veh_table = _Paged(vehicles, PAGE)
        cache = MagicMock(); cache.get_item.return_value = {}
        dyn.Table.side_effect = lambda name: {
            ENV['VEHICLES_TABLE_NAME']: veh_table,
            ENV['DASHBOARD_METRICS_CACHE_TABLE']: cache,
        }.get(name, FakeFleets())
        event = {
            'httpMethod': 'GET', 'path': '/api/v1/vehicles/locations', 'body': None,
            'requestContext': {'authorizer': {'claims': {'email': 'a@example.com',
                               'cognito:groups': 'platform-admin'}}},
            'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
        }
        with FakeRedis(_hashes()) as srv:
            client = index._RedisClient(srv.host, srv.port, timeout=2)
            with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', dyn), \
                    patch.object(index, '_get_redis', return_value=client), \
                    patch.object(index, '_signal_catalog', None):
                resp = index.handler(event, {})
        body = json.loads(resp['body'])
        v001 = next((v for v in body['vehicles'] if v['vehicleId'] == 'V-001'), None)
        self.assertIsNotNone(v001, "V-001 should be in the locations response")
        self.assertEqual(v001.get('fleetName'), 'Fleet Alpha',
                         "fleetName should be resolved from the fleet record")


# ── C4: inTrip with stale tripId fix (fail before fix) ───────────────────────

class TestInTripWithStaleId(unittest.TestCase):
    """C4: a parked car with a stale tripId in Redis meta must not read inTrip=True.

    Live case: MRDAZ01S0RC01ACSX has a completed-trip tripId in meta but
    ignitionOn=false and speed=0.  The old code did ``bool(meta.get('tripId'))``
    which returned True for any non-empty tripId string.
    Fix: inTrip = tripId present AND (ignitionOn=true OR speed > 0).
    """

    def test_parked_car_with_stale_trip_id_not_in_trip(self):
        """C4: tripId present but ignitionOn=false and speed=0 → inTrip=False."""
        hashes = dict(_hashes())
        # V-001 has tripId (stale) but no ignitionOn or speed signal
        hashes['vehicle:V-001:meta']['tripId'] = 'TRIP-COMPLETED-999'
        # V-001 signals only have lat/lng, no ignitionOn or speed
        with FakeRedis(hashes) as srv:
            _, body = _call(srv)
        v001 = next(v for v in body['vehicles'] if v['vehicleId'] == 'V-001')
        self.assertFalse(
            v001.get('inTrip'),
            f"V-001 has stale tripId but no motion signals; inTrip must be False, "
            f"got {v001.get('inTrip')!r}"
        )

    def test_car_with_trip_and_speed_is_in_trip(self):
        """C4: tripId present AND speed > 0 → inTrip=True."""
        hashes = dict(_hashes())
        hashes['vehicle:V-001:meta']['tripId'] = 'TRIP-ACTIVE-001'
        # Extend catalog to include a 'speed' signal (ID 3)
        hashes['signal_catalog:reverse']['3'] = 'speed|Vehicle.Speed|mph|double'
        hashes['vehicle:V-001:signals']['3'] = '55.0'   # speed > 0
        hashes['vehicle:V-001:timestamps']['3'] = str(NOW_MS)
        with FakeRedis(hashes) as srv:
            _, body = _call(srv)
        v001 = next(v for v in body['vehicles'] if v['vehicleId'] == 'V-001')
        self.assertTrue(
            v001.get('inTrip'),
            f"V-001 has tripId AND speed>0; inTrip must be True, got {v001.get('inTrip')!r}"
        )


# ── S2-21: geo-path inTrip mutation guard ────────────────────────────────────

class TestGeoPathInTrip(unittest.TestCase):
    """S2-21: the geo-path inTrip must also use the motion guard.

    The geo path uses geosearch (not available in FakeRedis).  This test
    patches the Redis client to return a geo result and verifies inTrip
    is True only when speed > 0.
    """

    def _call_with_geo(self, meta_extra=None, signals_extra=None):
        """Call the locations handler with a mocked Redis returning one geo hit."""
        vehicles = _Paged(_vehicles(), PAGE)
        cache = MagicMock()
        cache.get_item.return_value = {}
        dyn = MagicMock()
        dyn.Table.side_effect = lambda name: {
            ENV['VEHICLES_TABLE_NAME']: vehicles,
            ENV['DASHBOARD_METRICS_CACHE_TABLE']: cache,
        }.get(name, MagicMock())

        # Build a Redis mock that supports geosearch and hgetall
        _hashes = {
            'signal_catalog:reverse': {
                '1': 'lat|Vehicle.Lat|deg|double',
                '2': 'lng|Vehicle.Lng|deg|double',
                '3': 'speed|Vehicle.Speed|mph|double',
            },
            'vehicle:V-001:meta': {
                'connectionStatus': 'connected',
                'lastConnectedAt': str(NOW_MS),
                'lastSeenAt': str(NOW_MS),
                'source': 'simulator',
                **(meta_extra or {}),
            },
            'vehicle:V-001:signals': {'1': '47.61', '2': '-122.33', **(signals_extra or {})},
            'vehicle:V-001:timestamps': {'1': str(NOW_MS), '2': str(NOW_MS),
                                          **(({'3': str(NOW_MS)} if signals_extra else {}))},
        }
        rc_mock = MagicMock()
        rc_mock.host = '127.0.0.1'
        rc_mock.port = 16379
        rc_mock.timeout = 2

        def _hgetall(key):
            return _hashes.get(key, {})

        def _geosearch(key, *args, **kwargs):
            return [{'vehicleId': 'V-001', 'lat': 47.61, 'lng': -122.33}]

        rc_mock.hgetall.side_effect = _hgetall
        rc_mock.geosearch.side_effect = _geosearch
        # pipeline.keys_with_meta: no LKS vehicles (geo already handled them)
        import redis_pipeline
        rc_mock.host = '127.0.0.1'; rc_mock.port = 16379; rc_mock.timeout = 2

        event = {
            'httpMethod': 'GET', 'path': '/api/v1/vehicles/locations', 'body': None,
            'requestContext': {'authorizer': {'claims': {'email': 'a@example.com',
                               'cognito:groups': 'platform-admin'}}},
            'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
        }
        with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', dyn), \
                patch.object(index, '_get_redis', return_value=rc_mock), \
                patch.object(index, '_signal_catalog', None), \
                patch.object(redis_pipeline, 'keys_with_meta', return_value=set()), \
                patch.object(redis_pipeline, 'pipeline',
                             side_effect=lambda host, port, cmds, **kw: [
                                 [x for pair in _hashes.get(cmds[0][1], {}).items() for x in pair]
                                 if cmds else []
                             ]):
            resp = index.handler(event, {})
        return resp['statusCode'], json.loads(resp['body'])

    def test_geo_car_with_trip_and_speed_is_in_trip(self):
        """S2-21: geo path: tripId + speed > 0 → inTrip=True."""
        _, body = self._call_with_geo(
            meta_extra={'tripId': 'TRIP-GEO-001'},
            signals_extra={'3': '45.0'},   # speed > 0
        )
        v001 = next((v for v in body['vehicles'] if v['vehicleId'] == 'V-001'), None)
        self.assertIsNotNone(v001)
        self.assertTrue(
            v001.get('inTrip'),
            "geo-path: tripId + speed>0 must give inTrip=True (S2-21 mutant: always False)"
        )

    def test_geo_car_parked_with_stale_trip_not_in_trip(self):
        """S2-21 complement: geo path: tripId with no speed → inTrip=False."""
        _, body = self._call_with_geo(
            meta_extra={'tripId': 'TRIP-GEO-STALE'},
            signals_extra={},   # no speed signal
        )
        v001 = next((v for v in body['vehicles'] if v['vehicleId'] == 'V-001'), None)
        self.assertIsNotNone(v001)
        self.assertFalse(
            v001.get('inTrip'),
            "geo-path: tripId with no speed must give inTrip=False (stale tripId)"
        )


# ── C1/A1/A2: inTrip requires connectionStatus == 'connected' ────────────────

class TestGeoPathInTripConnected(unittest.TestCase):
    """C1/A1: geo path inTrip requires connectionStatus == 'connected'.

    A car that stopped sending mid-trip keeps a stale tripId in Redis meta
    for the 7-day meta TTL.  Even with a moving last frame (ignitionOn=true,
    speed > 0), if the car is disconnected it must not show inTrip=True.

    Mutant A1: drop `connectionStatus == 'connected'` → disconnected car
    with moving frame gives inTrip=True (wrong).
    """

    def _call_with_geo_connected(self, meta_extra=None, signals_extra=None):
        """Geo path with full meta control including connectionStatus."""
        import redis_pipeline
        vehicles = _Paged(_vehicles(), PAGE)
        cache = MagicMock()
        cache.get_item.return_value = {}
        dyn = MagicMock()
        dyn.Table.side_effect = lambda name: {
            ENV['VEHICLES_TABLE_NAME']: vehicles,
            ENV['DASHBOARD_METRICS_CACHE_TABLE']: cache,
        }.get(name, MagicMock())

        _hashes = {
            'signal_catalog:reverse': {
                '1': 'lat|Vehicle.Lat|deg|double',
                '2': 'lng|Vehicle.Lng|deg|double',
                '3': 'speed|Vehicle.Speed|mph|double',
                '4': 'ignitionOn|Vehicle.Ignition.IsOn|bool|boolean',
            },
            'vehicle:V-001:meta': {
                'lastConnectedAt': str(NOW_MS),
                'lastSeenAt': str(NOW_MS),
                'source': 'simulator',
                **(meta_extra or {}),
            },
            'vehicle:V-001:signals': {
                '1': '47.61', '2': '-122.33',
                **(signals_extra or {}),
            },
            'vehicle:V-001:timestamps': {
                '1': str(NOW_MS), '2': str(NOW_MS),
                **({k: str(NOW_MS) for k in (signals_extra or {})} if signals_extra else {}),
            },
        }
        rc_mock = MagicMock()
        rc_mock.host = '127.0.0.1'
        rc_mock.port = 16379
        rc_mock.timeout = 2
        rc_mock.hgetall.side_effect = lambda key: _hashes.get(key, {})
        rc_mock.geosearch.side_effect = lambda *a, **kw: [
            {'vehicleId': 'V-001', 'lat': 47.61, 'lng': -122.33}
        ]

        event = {
            'httpMethod': 'GET', 'path': '/api/v1/vehicles/locations', 'body': None,
            'requestContext': {'authorizer': {'claims': {
                'email': 'a@example.com', 'cognito:groups': 'platform-admin',
            }}},
            'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
        }
        with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', dyn), \
                patch.object(index, '_get_redis', return_value=rc_mock), \
                patch.object(index, '_signal_catalog', None), \
                patch.object(redis_pipeline, 'keys_with_meta', return_value=set()), \
                patch.object(redis_pipeline, 'pipeline',
                             side_effect=lambda host, port, cmds, **kw: [
                                 [x for pair in _hashes.get(cmds[0][1], {}).items() for x in pair]
                                 if cmds else []
                             ]):
            resp = index.handler(event, {})
        return resp['statusCode'], json.loads(resp['body'])

    def test_geo_disconnected_car_with_moving_frame_not_in_trip(self):
        """A1: geo path: disconnected car + tripId + speed > 0 → inTrip=False.

        Probe P-C4a shape: meta last seen 2 days ago → disconnected, but last
        frame has ignitionOn=true and speed=45, tripId in meta.
        """
        _, body = self._call_with_geo_connected(
            meta_extra={
                'tripId': 'TRIP-STALE-001',
                'connectionStatus': 'disconnected',  # resolved as disconnected
                'lastConnectedAt': str(NOW_MS - 2 * 86400 * 1000),  # 2 days ago
                'lastSeenAt':      str(NOW_MS - 2 * 86400 * 1000),
            },
            signals_extra={'3': '45.0', '4': 'true'},  # speed>0, ignitionOn=true
        )
        v001 = next((v for v in body['vehicles'] if v['vehicleId'] == 'V-001'), None)
        self.assertIsNotNone(v001, "V-001 not in geo response")
        self.assertFalse(
            v001.get('inTrip'),
            f"disconnected car with moving last frame must give inTrip=False; "
            f"got {v001.get('inTrip')!r}. A1 mutant: drop connectionStatus check."
        )

    def test_geo_p_c4a_stored_connected_stale_stamps_not_in_trip(self):
        """P-C4a: stored connectionStatus='connected' + stale stamps → resolved
        disconnected → inTrip=False even with tripId + ignitionOn=true + speed=45.
        Catches C3-C1s (reads meta.get('connectionStatus') instead of resolved status).
        """
        STALE_MS = NOW_MS - 300_000  # 300 s > STALENESS_WINDOW_S (180 s)
        _, body = self._call_with_geo_connected(
            meta_extra={
                'tripId':            'TRIP-STALE-002',
                'connectionStatus':  'connected',   # stored connected ...
                'lastConnectedAt':   str(STALE_MS),  # ... but stamps are stale
                'lastSeenAt':        str(STALE_MS),
            },
            signals_extra={'3': '45.0', '4': 'true'},
        )
        v001 = next((v for v in body['vehicles'] if v['vehicleId'] == 'V-001'), None)
        self.assertIsNotNone(v001, "V-001 must be in geo response")
        self.assertFalse(
            v001.get('inTrip'),
            f"stored connected + stale stamps → resolved disconnected; "
            f"inTrip must be False; got {v001.get('inTrip')!r}. "
            "C3-C1s mutant: reads stored status instead of resolving.",
        )

    def test_geo_connected_ignition_true_speed_zero_is_in_trip(self):
        """N05/C1: geo path: connected + tripId + ignitionOn=true + speed=0 → inTrip=True.

        N05 mutant: ignitionOn is not None (any value counts) → already buggy.
        N03 mutant: drop ignitionOn clause → ignitionOn=true + speed=0 gives False.
        C1 fix: connected + ignitionOn=true → True.
        """
        _, body = self._call_with_geo_connected(
            meta_extra={
                'tripId': 'TRIP-001',
                'connectionStatus': 'connected',
                'lastConnectedAt': str(NOW_MS),
                'lastSeenAt':      str(NOW_MS),
            },
            signals_extra={'4': 'true'},  # ignitionOn=true, no speed signal (speed=0)
        )
        v001 = next((v for v in body['vehicles'] if v['vehicleId'] == 'V-001'), None)
        self.assertIsNotNone(v001)
        self.assertTrue(
            v001.get('inTrip'),
            f"connected + tripId + ignitionOn=true + speed=0 must give inTrip=True; "
            f"got {v001.get('inTrip')!r}. N03 mutant: drops ignitionOn check."
        )

    def test_geo_connected_ignition_false_speed_zero_not_in_trip(self):
        """N03: geo path: connected + tripId + ignitionOn=false + speed=0 → inTrip=False."""
        _, body = self._call_with_geo_connected(
            meta_extra={
                'tripId': 'TRIP-001',
                'connectionStatus': 'connected',
                'lastConnectedAt': str(NOW_MS),
                'lastSeenAt':      str(NOW_MS),
            },
            signals_extra={'4': 'false'},  # ignitionOn=false, no speed
        )
        v001 = next((v for v in body['vehicles'] if v['vehicleId'] == 'V-001'), None)
        self.assertIsNotNone(v001)
        self.assertFalse(
            v001.get('inTrip'),
            f"connected + tripId + ignitionOn=false + speed=0 must give inTrip=False; "
            f"got {v001.get('inTrip')!r}"
        )


class TestLksInTripConnected(unittest.TestCase):
    """C1/A2: LKS path inTrip requires connectionStatus == 'connected'.

    A disconnected car with a stale tripId and moving last frame must not
    show inTrip=True on the last-known-state path.

    Mutant A2: drop connectionStatus check → disconnected gives inTrip=True.
    """

    def _call_lks(self, state_extra=None):
        """LKS fallback path with full state control."""
        vehicles = _Paged(_vehicles(), PAGE)
        cache = MagicMock()
        cache.get_item.return_value = {}
        dyn = MagicMock()
        dyn.Table.side_effect = lambda name: {
            ENV['VEHICLES_TABLE_NAME']: vehicles,
            ENV['DASHBOARD_METRICS_CACHE_TABLE']: cache,
        }.get(name, MagicMock())

        import redis_pipeline

        # V-001 is NOT in geo index → falls through to LKS
        base_state = {
            'connectionStatus': 'disconnected',
            'currentTripId': 'TRIP-LKS-001',
            'currentLocation': {'latitude': '47.61', 'longitude': '-122.33',
                                'lastUpdated': str(NOW_MS)},
            'ignitionOn': True,
            'speed': 45.0,
        }
        if state_extra:
            base_state.update(state_extra)

        rc_mock = MagicMock()
        rc_mock.host = '127.0.0.1'
        rc_mock.port = 16379
        rc_mock.timeout = 2
        rc_mock.geosearch.side_effect = lambda *a, **kw: []  # no geo hits

        event = {
            'httpMethod': 'GET', 'path': '/api/v1/vehicles/locations', 'body': None,
            'requestContext': {'authorizer': {'claims': {
                'email': 'a@example.com', 'cognito:groups': 'platform-admin',
            }}},
            'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
        }
        with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', dyn), \
                patch.object(index, '_get_redis', return_value=rc_mock), \
                patch.object(index, '_signal_catalog', None), \
                patch.object(redis_pipeline, 'keys_with_meta',
                             return_value={'V-001'}), \
                patch.object(index, '_build_live_vehicle_state',
                             return_value=base_state):
            resp = index.handler(event, {})
        return resp['statusCode'], json.loads(resp['body'])

    def test_lks_disconnected_trip_and_speed_not_in_trip(self):
        """A2: LKS: disconnected + tripId + speed > 0 → inTrip=False.

        Mutant A2: drop connectionStatus check → disconnected gives True.
        """
        _, body = self._call_lks({'connectionStatus': 'disconnected'})
        v001 = next((v for v in body['vehicles'] if v['vehicleId'] == 'V-001'), None)
        self.assertIsNotNone(v001, "V-001 must appear in the LKS fallback response (30-day window)")
        self.assertFalse(
            v001.get('inTrip'),
            f"LKS: disconnected + tripId + speed>0 must give inTrip=False; "
            f"got {v001.get('inTrip')!r}. A2 mutant."
        )

    def test_lks_connected_ignition_off_speed_zero_not_in_trip(self):
        """Cycle 3 stage 2 W3 (c2 N04): LKS, connected + tripId + ignitionOn=False
        present + speed=0 → inTrip=False (a stale tripId on a parked car)."""
        _, body = self._call_lks({
            'connectionStatus': 'connected', 'speed': 0.0, 'ignitionOn': False,
        })
        v001 = next((v for v in body['vehicles'] if v['vehicleId'] == 'V-001'), None)
        self.assertIsNotNone(v001, "V-001 must appear in the LKS fallback response")
        self.assertIs(v001.get('inTrip'), False, v001)

    def test_lks_connected_ignition_on_speed_zero_is_in_trip(self):
        """N04: LKS: connected + tripId + ignitionOn=True + speed=0 → inTrip=True.

        N04 mutant: ignitionOn is not None → any non-None value counts,
        including False.  Fix: require ignitionOn is True (not just not None).
        """
        _, body = self._call_lks({
            'connectionStatus': 'connected',
            'speed': 0.0,
            'ignitionOn': True,  # True specifically, speed=0
        })
        v001 = next((v for v in body['vehicles'] if v['vehicleId'] == 'V-001'), None)
        self.assertIsNotNone(v001, "V-001 must appear in the LKS fallback response")
        self.assertTrue(
            v001.get('inTrip'),
            f"LKS: connected + tripId + ignitionOn=True + speed=0 must give inTrip=True; "
            f"got {v001.get('inTrip')!r}. N04 mutant."
        )


# ── W4/A7: geo path skips expensive state read when no tripId ────────────────

class TestGeoCostOnlyWhenTripId(unittest.TestCase):
    """W4/A7 + cycle 3 stage 2 W2: the Redis commands each geo member costs.

    The answer: a member without a `tripId` costs its meta read only; a member
    with one costs meta + ONE pipeline round trip holding one HGETALL of its
    signals hash (catalog as today), never the full builder. The helper records
    every `rc.hgetall` key, every pipeline command list and every builder call.
    """

    _CATALOG = {'1': 'ignitionOn|Vehicle.Ignition.IsOn|bool|boolean',
                '2': 'speed|Vehicle.Speed|km/h|double'}

    def _run(self, members):
        """members: {vid: (meta, signals_by_id)}. Returns (hgetall keys, pipeline
        command lists, builder calls, response body)."""
        import redis_pipeline as rp

        vehicles = _Paged(_vehicles(), PAGE)
        cache = MagicMock()
        cache.get_item.return_value = {}
        dyn = MagicMock()
        dyn.Table.side_effect = lambda name: {
            ENV['VEHICLES_TABLE_NAME']: vehicles,
            ENV['DASHBOARD_METRICS_CACHE_TABLE']: cache,
        }.get(name, MagicMock())

        hgetall_keys, pipeline_cmds, build_calls = [], [], []

        def _hgetall(key):
            hgetall_keys.append(key)
            if key == 'signal_catalog:reverse':
                return dict(self._CATALOG)
            for vid, (meta, _sigs) in members.items():
                if key == f'vehicle:{vid}:meta':
                    return dict(meta)
            return {}

        def _pipeline(host, port, commands, timeout=None):
            pipeline_cmds.append([tuple(c) for c in commands])
            replies = []
            for c in commands:
                vid = c[1].split(':')[1]
                flat = []
                for sid, val in members.get(vid, ({}, {}))[1].items():
                    flat += [sid, val]
                replies.append(flat)
            return replies

        rc_mock = MagicMock()
        rc_mock.host, rc_mock.port, rc_mock.timeout = '127.0.0.1', 16379, 2
        rc_mock.hgetall.side_effect = _hgetall
        rc_mock.geosearch.side_effect = lambda *a, **kw: [
            {'vehicleId': vid, 'lat': 47.61, 'lng': -122.33} for vid in members]

        event = {
            'httpMethod': 'GET', 'path': '/api/v1/vehicles/locations', 'body': None,
            'requestContext': {'authorizer': {'claims': {
                'email': 'a@example.com', 'cognito:groups': 'platform-admin',
            }}},
            'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
        }
        with patch.dict(os.environ, ENV), patch.object(index, 'dynamodb', dyn), \
                patch.object(index, '_get_redis', return_value=rc_mock), \
                patch.object(index, '_signal_catalog', None), \
                patch.object(rp, 'keys_with_meta', return_value=set()), \
                patch.object(rp, 'pipeline', side_effect=_pipeline), \
                patch.object(index, '_build_live_vehicle_state',
                             side_effect=lambda v, r: build_calls.append(v) or {}):
            resp = index.handler(event, {})
        return hgetall_keys, pipeline_cmds, build_calls, json.loads(resp['body'])

    @staticmethod
    def _meta(trip_id=None):
        meta = {'connectionStatus': 'connected', 'lastConnectedAt': str(NOW_MS),
                'lastSeenAt': str(NOW_MS), 'source': 'simulator'}
        if trip_id:
            meta['tripId'] = trip_id
        return meta

    def test_no_trip_id_costs_the_meta_read_only(self):
        """A7 / F13-W4n: no tripId → meta read only; no pipeline, no builder."""
        keys, cmds, builds, _ = self._run({'V-001': (self._meta(), {'2': '45'})})
        self.assertEqual(keys, ['vehicle:V-001:meta'])
        self.assertEqual(cmds, [], 'a member without a tripId must not pay a pipelined read')
        self.assertEqual(builds, [])

    def test_trip_id_costs_meta_plus_one_signals_pipeline(self):
        """W4 / F13-W4x / F13-W4b: tripId → meta (+ catalog) and ONE pipeline of one
        HGETALL of the signals hash; never the full builder."""
        keys, cmds, builds, body = self._run(
            {'V-001': (self._meta('TRIP-CMD-001'), {'1': 'true'})})
        self.assertEqual(set(keys), {'vehicle:V-001:meta', 'signal_catalog:reverse'}, keys)
        self.assertEqual(cmds, [[('HGETALL', 'vehicle:V-001:signals')]])
        self.assertEqual(builds, [])
        v = next(v for v in body['vehicles'] if v['vehicleId'] == 'V-001')
        self.assertIs(v.get('inTrip'), True, v)

    def test_non_numeric_speed_reads_as_zero_and_keeps_later_members(self):
        """F13 S1 (probe P-SPD): speed "null" on a tripId member reads as 0; the
        next geo member still comes back from the live source."""
        _, _, _, body = self._run({
            'V-001': (self._meta('TRIP-SPD-001'), {'2': 'null'}),
            'V-002': (self._meta(), {}),
        })
        by_id = {v['vehicleId']: v for v in body['vehicles']}
        self.assertIs(by_id['V-001'].get('inTrip'), False, by_id.get('V-001'))
        self.assertIn('V-002', by_id, 'a later geo member was dropped')
