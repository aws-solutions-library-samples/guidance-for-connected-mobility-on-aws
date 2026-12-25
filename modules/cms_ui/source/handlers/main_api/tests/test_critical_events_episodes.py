# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""GET /api/v1/critical-events/episodes (spec 2026-12-11-command-center § D7, answer 2).

Function-level tests on critical_events_routes.get_critical_event_episodes and
dispatch-level tests through index.handler, mirroring test_critical_events_dispatch.py.

Mutants (hand-back):
  M1 route passes allowed=None for everyone  → test_scoped_operator_sees_only_own_cars,
                                               test_fleet_guest_no_fleets_empty_no_scan
  M2 page cap ignored                         → test_eleven_pages_truncated
  M3 truthiness test on the allowed set       → test_empty_allowed_set_no_scan

Run from modules/cms_ui/source/handlers/main_api/::

    python3 -m pytest tests/test_critical_events_episodes.py -q
"""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_MAIN_API = os.path.dirname(_HERE)
for _d in (_MAIN_API, _HERE):
    if _d not in sys.path:
        sys.path.insert(0, _d)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
os.environ.setdefault('DRIVER_SELF_GUARD_ENABLED', 'false')
os.environ.setdefault('SAFETY_EVENTS_TABLE_NAME', 'test-safety-events')
os.environ.setdefault('VEHICLES_TABLE_NAME', 'test-vehicles')
os.environ.setdefault('FLEETS_TABLE_NAME', 'test-fleets')
os.environ.setdefault('DASHBOARD_METRICS_CACHE_TABLE', 'test-cache')
os.environ.setdefault('DRIVERS_TABLE_NAME', 'test-drivers')
os.environ.setdefault('SERVICE_HISTORY_TABLE_NAME', 'test-service-history')
os.environ.setdefault('FLEET_ENROLLMENT_TABLE_NAME', 'test-enrollment')
os.environ.setdefault('USER_POOL_ID', 'us-east-2_EXAMPLE')
os.environ.setdefault('CLIENT_ID', 'exampleclientid')
os.environ.setdefault('CRITICAL_EVENTS_TABLE_NAME', 'test-ce')
os.environ.setdefault('CRITICAL_EVENT_RULES_TABLE_NAME', 'test-cer')

_boto3_conditions_stub = MagicMock()
_boto3_conditions_stub.Attr = lambda name: MagicMock()
_boto3_conditions_stub.Key = lambda name: MagicMock()
_boto3_dynamodb_stub = MagicMock()
_boto3_dynamodb_stub.conditions = _boto3_conditions_stub
_boto3_stub = MagicMock()
_boto3_stub.resource = MagicMock(return_value=MagicMock())
_boto3_stub.client = MagicMock(return_value=MagicMock())
_boto3_stub.dynamodb = _boto3_dynamodb_stub
sys.modules.setdefault('boto3', _boto3_stub)
sys.modules.setdefault('boto3.dynamodb', _boto3_dynamodb_stub)
sys.modules.setdefault('boto3.dynamodb.conditions', _boto3_conditions_stub)

_cache_stub = MagicMock()
_cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', _cache_stub)
sys.modules.setdefault('event_catalog_helper', MagicMock())

import critical_events_routes as cer  # noqa: E402
import index  # noqa: E402

_ROUTE = '/api/v1/critical-events/episodes'
_COVERAGE_ROUTE = '/api/v1/critical-events/coverage'
_VEH_A = 'VEH-OP-001'
_VEH_B = 'VEH-OP-002'
_NOW = 1_800_000_000_000
_H = 60 * 60 * 1000
_KEYS = {'vehicleId', 'eventId', 'status', 'openedAt', 'closedAt', 'notified'}
# Fence episodes only (spec D12); never coordinates (S18).
_FENCE_KEYS = {'geofenceId', 'fenceName', 'family'}
_SG5 = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Content-Type': 'application/json',
}
_ENV = {
    'CS_PORTAL_CLIENT_ID': 'cs-portal-test-client',  # prompt 302
    'VEHICLES_TABLE_NAME': 'test-vehicles',
    'CRITICAL_EVENTS_TABLE_NAME': 'test-ce',
    'CRITICAL_EVENT_RULES_TABLE_NAME': 'test-cer',
    'FLEET_ENROLLMENT_TABLE_NAME': 'test-enrollment',
    'FLEETS_TABLE_NAME': 'test-fleets',
    'TRIPS_TABLE_NAME': 'test-trips',
    'SAFETY_EVENTS_TABLE_NAME': 'test-safety',
    'MAINTENANCE_ALERTS_TABLE_NAME': 'test-maint',
    'DTC_HISTORY_TABLE_NAME': 'test-dtc',
    'CAMPAIGNS_TABLE_NAME': 'test-campaigns',
    'USER_PREFERENCES_TABLE_NAME': 'test-prefs',
    'DASHBOARD_METRICS_CACHE_TABLE': 'test-cache',
    'VEHICLE_CERTIFICATES_TABLE_NAME': 'test-certs',
    'DRIVERS_TABLE_NAME': 'test-drivers',
    'SERVICE_HISTORY_TABLE_NAME': 'test-svc',
    'DEPLOYMENT_STAGE': 'test',
    'USER_POOL_ID': 'us-east-1_EXAMPLE',
    'DRIVER_SELF_GUARD_ENABLED': 'false',
    'REDIS_ENDPOINT': '',
}


def _ep(vehicle_id, event_id, opened_ms, status='OPEN', closed_ms=None, notified=True):
    item = {
        'vehicleId': vehicle_id,
        'episodeKey': f'EP#{event_id}#{opened_ms - 500}',
        'status': status,
        'detectedAt': Decimal(opened_ms),
        'notified': notified,
    }
    if closed_ms is not None:
        item['closedAtMs'] = Decimal(closed_ms)
    return item


class _PagedTable:
    """Fake CE table: returns `pages` in order, LastEvaluatedKey on all but the last.
    Ignores FilterExpression, like the stubbed Attr in these tests."""

    def __init__(self, pages=None):
        self.pages = pages if pages is not None else [[]]
        self.scan_count = 0
        self.scan_kwargs: list = []

    def scan(self, **kwargs):
        self.scan_kwargs.append(kwargs)
        i = self.scan_count
        self.scan_count += 1
        resp = {'Items': list(self.pages[i]) if i < len(self.pages) else []}
        if i < len(self.pages) - 1:
            resp['LastEvaluatedKey'] = {'vehicleId': f'k{i}', 'episodeKey': f'k{i}'}
        return resp

    def query(self, **kwargs):
        return {'Items': []}


def _call(items, *, status='all', allowed=None, now=_NOW):
    return cer.get_critical_event_episodes(
        allowed, _PagedTable([items]), window='24h', status=status, now_ms=now,
    )


# ── Function-level ────────────────────────────────────────────────────────────


def test_cov_and_open_marker_items_never_appear() -> None:
    items = [
        _ep(_VEH_A, 'critical_event.tire_fast_leak', _NOW - _H),
        {'vehicleId': _VEH_A, 'episodeKey': 'COV#critical_event.tire_fast_leak',
         'detectedAt': Decimal(_NOW - _H), 'status': 'OPEN'},
        {'vehicleId': _VEH_A, 'episodeKey': 'OPEN#critical_event.tire_fast_leak',
         'detectedAt': Decimal(_NOW - _H), 'status': 'OPEN'},
    ]
    for status in ('open', 'all'):
        body = _call(items, status=status)
        assert body['count'] == 1, body
        assert body['episodes'][0]['eventId'] == 'critical_event.tire_fast_leak'


def test_24h_boundary_for_all() -> None:
    day = 24 * _H
    items = [
        _ep(_VEH_A, 'e.at_boundary', _NOW - day, status='CLOSED', closed_ms=_NOW - 1),
        _ep(_VEH_A, 'e.just_outside', _NOW - day - 1, status='CLOSED', closed_ms=_NOW - 1),
    ]
    body = _call(items, status='all')
    assert [e['eventId'] for e in body['episodes']] == ['e.at_boundary']


def test_open_vs_all() -> None:
    day = 24 * _H
    items = [
        _ep(_VEH_A, 'e.open_recent', _NOW - _H),
        _ep(_VEH_A, 'e.closed_recent', _NOW - 2 * _H, status='CLOSED', closed_ms=_NOW - _H),
        _ep(_VEH_A, 'e.open_old', _NOW - 3 * day),
        _ep(_VEH_A, 'e.closed_old', _NOW - 3 * day, status='CLOSED', closed_ms=_NOW - 2 * day),
    ]
    open_ids = [e['eventId'] for e in _call(items, status='open')['episodes']]
    all_ids = [e['eventId'] for e in _call(items, status='all')['episodes']]
    assert open_ids == ['e.open_recent', 'e.open_old']  # still-open at any age
    assert all_ids == ['e.open_recent', 'e.closed_recent']


def test_exact_item_keys_and_values_newest_first() -> None:
    items = [
        _ep(_VEH_A, 'e.older', _NOW - 2 * _H, status='CLOSED', closed_ms=_NOW - _H, notified=False),
        _ep(_VEH_B, 'e.newer', _NOW - _H),
    ]
    body = _call(items, status='all')
    assert set(body) == {'episodes', 'count', 'truncated', 'window'}
    assert body['window'] == '24h' and body['truncated'] is False and body['count'] == 2
    newer, older = body['episodes']
    for e in (newer, older):
        assert set(e) == _KEYS, e
    assert newer == {
        'vehicleId': _VEH_B, 'eventId': 'e.newer', 'status': 'OPEN',
        'openedAt': '2027-01-15T07:00:00.000Z', 'closedAt': None, 'notified': True,
    }
    assert older['closedAt'] == '2027-01-15T07:00:00.000Z'
    assert older['openedAt'] == '2027-01-15T06:00:00.000Z'
    assert older['notified'] is False
    json.dumps(body)  # no Decimal leaks


def test_fence_episode_carries_fence_fields_and_no_coordinates() -> None:
    fence = {
        'vehicleId': _VEH_A,
        'episodeKey': f'EP#critical_event.geofence_exit@gf-depot#{_NOW - _H - 500}',
        'status': 'OPEN',
        'detectedAt': Decimal(_NOW - _H),
        'notified': False,
        'family': 'geofence',
        'fenceName': 'Depot',
        'evidence': {'lat': Decimal('47.6'), 'lng': Decimal('-122.3')},
    }
    plain = _ep(_VEH_B, 'e.plain', _NOW - 2 * _H)
    fence_ep, plain_ep = _call([fence, plain], status='all')['episodes']
    assert set(fence_ep) == _KEYS | _FENCE_KEYS, fence_ep
    assert fence_ep['geofenceId'] == 'gf-depot'
    assert fence_ep['fenceName'] == 'Depot'
    assert fence_ep['family'] == 'geofence'
    assert fence_ep['eventId'] == 'critical_event.geofence_exit'
    assert set(plain_ep) == _KEYS, plain_ep
    assert 'lat' not in json.dumps(fence_ep) and '47.6' not in json.dumps(fence_ep)


def test_scan_uses_ep_filter_expression() -> None:
    tbl = _PagedTable([[]])
    cer.get_critical_event_episodes(None, tbl, window='24h', status='all', now_ms=_NOW)
    assert tbl.scan_count == 1
    assert 'FilterExpression' in tbl.scan_kwargs[0]


def test_empty_allowed_set_no_scan() -> None:
    tbl = _PagedTable([[_ep(_VEH_A, 'e.x', _NOW - _H)]])
    body = cer.get_critical_event_episodes(set(), tbl, window='24h', status='all', now_ms=_NOW)
    assert tbl.scan_count == 0, 'empty allowed set must not read the table (S7)'
    assert body == {'episodes': [], 'count': 0, 'truncated': False, 'window': '24h'}


def test_scoped_set_filters_in_code() -> None:
    items = [_ep(_VEH_A, 'e.a', _NOW - _H), _ep(_VEH_B, 'e.b', _NOW - _H)]
    body = _call(items, status='all', allowed={_VEH_A})
    assert [e['vehicleId'] for e in body['episodes']] == [_VEH_A]


def test_eleven_pages_truncated() -> None:
    pages = [[_ep(_VEH_A, f'e.p{i}', _NOW - _H - i)] for i in range(11)]
    tbl = _PagedTable(pages)
    body = cer.get_critical_event_episodes(None, tbl, window='24h', status='all', now_ms=_NOW)
    assert tbl.scan_count == cer._COVERAGE_SCAN_MAX_PAGES == 10
    assert body['truncated'] is True
    assert body['count'] == 10


def test_ten_pages_not_truncated() -> None:
    pages = [[_ep(_VEH_A, f'e.p{i}', _NOW - _H - i)] for i in range(10)]
    body = cer.get_critical_event_episodes(
        None, _PagedTable(pages), window='24h', status='all', now_ms=_NOW,
    )
    assert body['truncated'] is False and body['count'] == 10


@pytest.mark.parametrize('window,status', [('7d', 'all'), ('24h', 'closed')])
def test_function_rejects_bad_params(window, status) -> None:
    with pytest.raises(ValueError):
        cer.get_critical_event_episodes(None, _PagedTable(), window=window, status=status)


# ── Dispatch-level ────────────────────────────────────────────────────────────


# The CS portal's ID token (prompt 302): the population grant is honoured only for it.
_CS_TOKEN = {'aud': 'cs-portal-test-client', 'token_use': 'id'}


def _claims(groups=None, fleet_ids=None, token=None):
    c: dict = {'email': 'tester@example.com', **(_CS_TOKEN if token is None else token)}
    if groups is not None:
        c['cognito:groups'] = groups
    if fleet_ids is not None:
        c['custom:fleetIds'] = fleet_ids
    return c


def _event(path, claims, qs=None):
    return {
        'httpMethod': 'GET',
        'path': path,
        'body': None,
        'requestContext': {'authorizer': {'claims': claims}} if claims is not None else {},
        'queryStringParameters': qs if qs is not None else {'window': '24h', 'status': 'all'},
        'pathParameters': None,
        'headers': {},
    }


class _FakeDdb:
    def __init__(self, ce_table, vehicles_items=None):
        self._ce = ce_table
        self._vehicles_items = list(vehicles_items or [])

    def Table(self, name):  # noqa: N802
        name = name or ''
        if 'test-cer' in name:
            tbl = MagicMock()
            tbl.scan.return_value = {'Items': []}
            return tbl
        if 'test-ce' in name:
            return self._ce
        tbl = MagicMock()
        tbl.scan.return_value = {'Items': [{'vehicleId': v} for v in self._vehicles_items]}
        return tbl


def _dispatch(event, ce_tbl, vehicles_items=None):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(index, 'dynamodb', _FakeDdb(ce_tbl, vehicles_items))
        for k, v in _ENV.items():
            mp.setenv(k, v)
        return index.handler(event, MagicMock())


def _recent_items():
    return [_ep(_VEH_A, 'e.a', int(__import__('time').time() * 1000) - _H),
            _ep(_VEH_B, 'e.b', int(__import__('time').time() * 1000) - _H)]


def test_unauthorized_caller_gets_same_status_as_coverage() -> None:
    cov_tbl, ep_tbl = _PagedTable(), _PagedTable([_recent_items()])
    cov = _dispatch(_event(_COVERAGE_ROUTE, None), cov_tbl)
    ep = _dispatch(_event(_ROUTE, None), ep_tbl)
    assert ep['statusCode'] == cov['statusCode'], (ep, cov)
    if ep['statusCode'] == 200:
        assert json.loads(ep['body'])['episodes'] == []
    assert ep_tbl.scan_count == cov_tbl.scan_count == 0


def test_fleet_guest_no_fleets_empty_no_scan() -> None:
    tbl = _PagedTable([_recent_items()])
    resp = _dispatch(_event(_ROUTE, _claims(groups='fleet-guest')), tbl)
    assert resp['statusCode'] == 200, resp
    assert json.loads(resp['body'])['episodes'] == []
    assert tbl.scan_count == 0
    for key, val in _SG5.items():
        assert resp['headers'].get(key) == val


def test_scoped_operator_sees_only_own_cars() -> None:
    tbl = _PagedTable([_recent_items()])
    resp = _dispatch(
        _event(_ROUTE, _claims(groups='fleet-operator', fleet_ids='fleet-A')),
        tbl, vehicles_items=[_VEH_A],
    )
    assert resp['statusCode'] == 200, resp
    ids = [e['vehicleId'] for e in json.loads(resp['body'])['episodes']]
    assert ids == [_VEH_A], ids


def test_platform_admin_sees_all_cars() -> None:
    tbl = _PagedTable([_recent_items()])
    resp = _dispatch(_event(_ROUTE, _claims(groups='platform-admin')), tbl)
    assert resp['statusCode'] == 200, resp
    ids = sorted(e['vehicleId'] for e in json.loads(resp['body'])['episodes'])
    assert ids == [_VEH_A, _VEH_B]
    for key, val in _SG5.items():
        assert resp['headers'].get(key) == val


@pytest.mark.parametrize('qs,error', [
    ({'window': '7d', 'status': 'all'}, 'Invalid window'),
    ({'status': 'all'}, 'Invalid window'),
    ({'window': '24h', 'status': 'closed'}, 'Invalid status'),
    ({'window': '24h'}, 'Invalid status'),
])
def test_bad_window_or_status_400(qs, error) -> None:
    tbl = _PagedTable([_recent_items()])
    resp = _dispatch(_event(_ROUTE, _claims(groups='platform-admin'), qs=qs), tbl)
    assert resp['statusCode'] == 400, resp
    assert json.loads(resp['body']) == {'error': error}
    assert tbl.scan_count == 0
    for key, val in _SG5.items():
        assert resp['headers'].get(key) == val


def test_table_error_is_opaque_500() -> None:
    class _Boom(_PagedTable):
        def scan(self, **kwargs):
            raise RuntimeError('arn:aws:dynamodb:us-east-1:123456789012:table/secret')

    resp = _dispatch(_event(_ROUTE, _claims(groups='platform-admin')), _Boom())
    assert resp['statusCode'] == 500
    body = json.loads(resp['body'])
    assert body['error'] == 'Internal server error' and 'arn:' not in resp['body']



# ── review cycle 1, C4: the CS portal persona reads the population ──────────

@pytest.mark.parametrize('group', ['connected-services', 'product-engineer'])
def test_population_reader_sees_all_cars(group) -> None:
    """The Safety tile counts every car for this caller; its list must too."""
    tbl = _PagedTable([_recent_items()])
    resp = _dispatch(_event(_ROUTE, _claims(groups=group)), tbl)
    assert resp['statusCode'] == 200, resp
    ids = sorted(e['vehicleId'] for e in json.loads(resp['body'])['episodes'])
    assert ids == [_VEH_A, _VEH_B]


def test_population_rule_does_not_reach_the_coverage_route() -> None:
    """Only the episodes route widens; coverage keeps main_api's scope rule."""
    tbl = _PagedTable([[]])
    resp = _dispatch(_event(_COVERAGE_ROUTE, _claims(groups='connected-services')), tbl)
    assert tbl.scan_count == 0, resp


# ── prompt 302: the population grant needs the CS portal's ID token ───────────

@pytest.mark.parametrize('group', ['connected-services', 'product-engineer'])
@pytest.mark.parametrize('token', [
    {'aud': '6fig3o3ndv7a0j29irl0lm4qi5', 'token_use': 'id'},  # CMSUserPoolClient
    {'aud': 'cs-portal-test-client', 'token_use': 'access'},
    {'token_use': 'id'},
    {},
], ids=['other-client', 'access-token', 'no-aud', 'no-token-claims'])
def test_population_grant_refused_off_the_cs_portal_client(group, token) -> None:
    tbl = _PagedTable([_recent_items()])
    resp = _dispatch(_event(_ROUTE, _claims(groups=group, token=token)), tbl)
    if resp['statusCode'] == 200:
        assert json.loads(resp['body'])['episodes'] == []
    assert tbl.scan_count == 0, resp


@pytest.mark.parametrize('client_env', ['', None])
def test_population_grant_refused_without_the_client_env(client_env) -> None:
    tbl = _PagedTable([_recent_items()])
    with pytest.MonkeyPatch.context() as mp:
        if client_env is None:
            mp.setitem(_ENV, 'CS_PORTAL_CLIENT_ID', '')
            mp.delitem(_ENV, 'CS_PORTAL_CLIENT_ID')
        else:
            mp.setitem(_ENV, 'CS_PORTAL_CLIENT_ID', client_env)
        mp.delenv('CS_PORTAL_CLIENT_ID', raising=False)
        resp = _dispatch(_event(_ROUTE, _claims(groups='connected-services')), tbl)
        # An empty env must not match an empty aud either.
        resp2 = _dispatch(_event(_ROUTE, _claims(groups='connected-services', token={'aud': '', 'token_use': 'id'})), tbl)
    for r in (resp, resp2):
        if r['statusCode'] == 200:
            assert json.loads(r['body'])['episodes'] == []
    assert tbl.scan_count == 0, (resp, resp2)


def test_cee_population_reader_helper() -> None:
    env = {'CS_PORTAL_CLIENT_ID': 'cs-portal-test-client'}
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env.items():
            mp.setenv(k, v)
        assert index._cee_population_reader(['product-engineer'], dict(_CS_TOKEN)) is True
        assert index._cee_population_reader(['product-engineer'], None) is False
        assert index._cee_population_reader(['product-engineer'], {'aud': 'x', 'token_use': 'id'}) is False
        # Review p302 c1 W2: aud must be the string itself, not a list holding it.
        assert index._cee_population_reader(['product-engineer'], {'aud': ['cs-portal-test-client'], 'token_use': 'id'}) is False
        assert index._cee_population_reader(['fleet-viewer'], dict(_CS_TOKEN)) is False


@pytest.mark.parametrize('group', ['connected-services-x', 'Connected-Services', 'subscriber'])
def test_near_miss_groups_stay_scoped(group) -> None:
    tbl = _PagedTable([_recent_items()])
    resp = _dispatch(_event(_ROUTE, _claims(groups=group)), tbl)
    if resp['statusCode'] == 200:
        assert json.loads(resp['body'])['episodes'] == []
    assert tbl.scan_count == 0


# ── ?fleetId= (prompt 381; issues/2026-12-16-episodes-fleetid-ignored/) ─────
# Same rule as GET /api/v1/geofence-events (prompt 376) and the maintenance-alerts list: a scoped caller
# naming a fleet they don't hold gets 403 before any read; `all`/empty = the caller's fleets; an unscoped
# caller (or a CS-portal population reader) naming a fleet gets that fleet's cars.

_FLEET_OF = {_VEH_A: 'fleet-A', _VEH_B: 'fleet-B'}


class _FleetVehicles:
    """Vehicles table fake that honours `_fleet_vehicle_ids`' `fleetId = :_svfN OR ...` filter."""

    def __init__(self):
        self.scans = 0

    def scan(self, **kwargs):
        self.scans += 1
        wanted = set((kwargs.get('ExpressionAttributeValues') or {}).values())
        assert kwargs.get('FilterExpression'), 'a fleet read must filter on fleetId'
        return {'Items': [{'vehicleId': v} for v, f in _FLEET_OF.items() if f in wanted]}


class _FleetDdb(_FakeDdb):
    def __init__(self, ce_table):
        super().__init__(ce_table)
        self.vehicles = _FleetVehicles()

    def Table(self, name):  # noqa: N802
        if 'vehicles' in (name or ''):
            return self.vehicles
        return super().Table(name)


def _fleet_dispatch(claims, qs):
    tbl = _PagedTable([_recent_items()])
    fake = _FleetDdb(tbl)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(index, 'dynamodb', fake)
        for k, v in _ENV.items():
            mp.setenv(k, v)
        resp = index.handler(_event(_ROUTE, claims, qs=qs), MagicMock())
    return resp, tbl, fake


def _ids_of(resp):
    assert resp['statusCode'] == 200, resp
    return sorted(e['vehicleId'] for e in json.loads(resp['body'])['episodes'])


_DAY = {'window': '24h', 'status': 'all'}


def test_vehicles_env_names_the_fleet_fake() -> None:
    assert 'vehicles' in _ENV['VEHICLES_TABLE_NAME'], 'the fleet fake keys on the vehicles table name'


@pytest.mark.parametrize('groups', ['platform-admin', 'fleet-viewer'])
def test_unscoped_caller_fleet_id_narrows(groups) -> None:
    resp, _, _ = _fleet_dispatch(_claims(groups=groups), {**_DAY, 'fleetId': 'fleet-B'})
    assert _ids_of(resp) == [_VEH_B]
    resp, _, _ = _fleet_dispatch(_claims(groups=groups), {**_DAY, 'fleetId': 'all'})
    assert _ids_of(resp) == [_VEH_A, _VEH_B]


@pytest.mark.parametrize('group', ['connected-services', 'product-engineer'])
def test_population_reader_fleet_id_narrows(group) -> None:
    resp, _, _ = _fleet_dispatch(_claims(groups=group), {**_DAY, 'fleetId': 'fleet-B'})
    assert _ids_of(resp) == [_VEH_B]
    resp, _, _ = _fleet_dispatch(_claims(groups=group), _DAY)
    assert _ids_of(resp) == [_VEH_A, _VEH_B]


def test_operator_fleet_id_narrows_to_that_fleet() -> None:
    claims = _claims(groups='fleet-operator', fleet_ids='fleet-A,fleet-B')
    resp, _, _ = _fleet_dispatch(claims, _DAY)
    assert _ids_of(resp) == [_VEH_A, _VEH_B]
    resp, _, _ = _fleet_dispatch(claims, {**_DAY, 'fleetId': 'fleet-A'})
    assert _ids_of(resp) == [_VEH_A]


def test_operator_fleet_id_all_is_own_fleets() -> None:
    resp, _, _ = _fleet_dispatch(_claims(groups='fleet-operator', fleet_ids='fleet-B'), {**_DAY, 'fleetId': 'all'})
    assert _ids_of(resp) == [_VEH_B]


@pytest.mark.parametrize('claims', [
    _claims(groups='fleet-operator', fleet_ids='fleet-B'),
    _claims(groups='connected-services', token={'aud': 'other-client', 'token_use': 'id'}),
], ids=['operator', 'population-group-off-cs-portal'])
def test_scoped_caller_naming_a_foreign_fleet_is_403_before_any_read(claims) -> None:
    resp, tbl, fake = _fleet_dispatch(claims, {**_DAY, 'fleetId': 'fleet-A'})
    assert resp['statusCode'] == 403, resp
    assert 'episodes' not in json.loads(resp['body'])
    assert tbl.scan_count == 0
    assert fake.vehicles.scans == 0  # no read at all before the 403 (review c1 S1)
