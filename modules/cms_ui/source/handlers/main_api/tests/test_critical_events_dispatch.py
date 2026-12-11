# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""FC2 — index.handler dispatch tests for the two critical-events routes.

Covers (spec 2026-12-08-critical-events-engine, Fix Group 4 FC2):
  - GET /api/v1/critical-events/coverage
      - fleet-guest with no fleets → 200, empty coverage, CE table never scanned
      - scoped fleet-operator → only own vehicles' items
      - platform-admin → get_critical_events_coverage called with allowed=None
  - GET /api/v1/critical-event-rules
      - fleet-guest → 403
      - fleet-viewer → 200
  - Every response carries the SG5 security headers ProxyResult stamps.

Mutants exercised (each is listed in the hand-back):
  M1: _cec_allowed = None  → test_fleet_guest_no_fleets_coverage_200_empty_no_scan
  M2: _cec_allowed = set() for every caller  → test_platform_admin_coverage_called_with_allowed_none
  M3: coverage 200 as hand-built dict again  → test_fleet_guest_no_fleets_coverage_200_empty_no_scan (SG5 headers absent → fails)
  M4: rules route open to fleet-guest  → test_rules_route_fleet_guest_403_viewer_200

Run from modules/cms_ui/source/handlers/main_api/::

    python3 -m pytest tests/test_critical_events_dispatch.py -v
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

# ── Module-level stubs — must be set before any import of index or critical_events_routes ──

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

# boto3 and sub-modules must be in sys.modules before any lazy import inside
# critical_events_routes or index (e.g. `from boto3.dynamodb.conditions import Attr`).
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

import connected_services_proxy as proxy  # noqa: E402
import critical_events_routes as cer  # noqa: E402
import index  # noqa: E402

# ── Constants ──────────────────────────────────────────────────────────────────

_COVERAGE_ROUTE = '/api/v1/critical-events/coverage'
_RULES_ROUTE = '/api/v1/critical-event-rules'
_VEH_A = 'VEH-OP-001'
_VEH_B = 'VEH-OP-002'

# SG5 headers ProxyResult stamps on every response (read from the source once,
# then asserted as string literals in every test so a future change to the
# source is caught by test breakage, not by a silent value read-and-compare).
_SG5 = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Content-Type': 'application/json',
}

# Full env required by the route-entry guard (index.py ~3540).
_ENV = {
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

# ── Test helpers ───────────────────────────────────────────────────────────────


def _claims(groups=None, fleet_ids=None):
    c: dict = {'email': 'tester@example.com'}
    if groups is not None:
        c['cognito:groups'] = groups
    if fleet_ids is not None:
        c['custom:fleetIds'] = fleet_ids
    return c


def _event(path, method, claims):
    return {
        'httpMethod': method,
        'path': path,
        'body': None,
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': {},
        'pathParameters': None,
        'headers': {},
    }


def _invoke(event):
    return index.handler(event, MagicMock())


def _body(resp):
    return json.loads(resp['body'])


class _FakeCeTable:
    """Fake CE table that records Scan calls; ignores FilterExpression."""

    def __init__(self, items=None):
        self.scan_count = 0
        self._items = list(items or [])

    def scan(self, **kwargs):
        self.scan_count += 1
        return {'Items': self._items}

    def query(self, **kwargs):
        return {'Items': []}


class _FakeDdb:
    """Dispatch dynamodb.Table by name: routes vehicles, CE, and rules fakes."""

    def __init__(self, ce_table=None, vehicles_items=None, rules_items=None):
        self._ce = ce_table if ce_table is not None else _FakeCeTable()
        self._vehicles_items = list(vehicles_items or [])
        self._rules_items = list(rules_items or [])

    def Table(self, name):  # noqa: N802
        name = name or ''
        if 'test-cer' in name or ('critical-event-rules' in name and 'coverage' not in name):
            tbl = MagicMock()
            tbl.scan.return_value = {'Items': self._rules_items}
            tbl.query.return_value = {'Items': self._rules_items}
            return tbl
        if 'test-ce' in name or 'critical-events' in name:
            return self._ce
        # vehicles table — used by _fleet_vehicle_ids
        tbl = MagicMock()
        tbl.scan.return_value = {
            'Items': [{'vehicleId': v} for v in self._vehicles_items]
        }
        return tbl


# ── Coverage route ─────────────────────────────────────────────────────────────


def test_fleet_guest_no_fleets_coverage_200_empty_no_scan(monkeypatch) -> None:
    """Fleet-guest with no custom:fleetIds → 200, empty coverage, CE table never scanned.

    spec S7: an empty allowed set means "caller has no entitlement" — not "scan all".
    The episodes table must not be touched when _scoped_vehicle_ids() returns set().

    M1 guard: if the route passed None instead of set() for a no-fleet guest, the
    table would be scanned and scan_count would be > 0, failing this test.
    M3 guard: if the coverage 200 is returned as a hand-built dict (not ProxyResult),
    Cache-Control is absent, so the SG5 header assertions below fail.
    """
    ce_tbl = _FakeCeTable()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(index, 'dynamodb', _FakeDdb(ce_table=ce_tbl))
        for k, v in _ENV.items():
            mp.setenv(k, v)
        resp = _invoke(_event(_COVERAGE_ROUTE, 'GET', _claims(groups='fleet-guest')))

    assert resp['statusCode'] == 200, f'expected 200, got {resp["statusCode"]}: {resp.get("body")}'
    body = _body(resp)
    assert body['coverage'] == [], f'expected empty coverage list, got {body["coverage"]}'
    assert ce_tbl.scan_count == 0, (
        f'CE table was scanned {ce_tbl.scan_count} time(s) — must not be scanned '
        'when allowed set is empty (spec S7)'
    )
    for key, val in _SG5.items():
        assert resp['headers'].get(key) == val, (
            f'SG5 header {key!r} wrong or missing: got {resp["headers"].get(key)!r}'
        )


def test_scoped_operator_coverage_filtered_to_own_cars(monkeypatch) -> None:
    """Scoped fleet-operator sees only their own vehicles' coverage items.

    _fleet_vehicle_ids resolves fleet-A → {_VEH_A}; _VEH_B coverage present in
    the CE table must be absent from the response — its presence would be a
    cross-fleet leak.

    M2 guard: if _cec_allowed were hardcoded to set() for every caller, the scan
    would skip the table entirely and return empty coverage (count 0), which fails
    the assertion that _VEH_A is present.
    """
    cov_a = {
        'vehicleId': _VEH_A,
        'episodeKey': 'COV#critical_event.tire_fast_leak',
        'ruleVersion': Decimal('1'),
        'formInUse': 'per_wheel',
        'writtenAtMs': Decimal('1700000000000'),
        'forms': {
            'per_wheel': {
                'state': 'RUNNABLE',
                'reason': None,
                'lastSeenAtCarMs': {'196': Decimal('1700000000000')},
                'medianIntervalMs': {'196': Decimal('15000')},
            }
        },
    }
    cov_b = dict(cov_a, vehicleId=_VEH_B,
                 episodeKey='COV#critical_event.tire_fast_leak_b')

    ce_tbl = _FakeCeTable(items=[cov_a, cov_b])
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(index, 'dynamodb', _FakeDdb(
            ce_table=ce_tbl,
            vehicles_items=[_VEH_A],  # only VEH_A belongs to fleet-A
        ))
        for k, v in _ENV.items():
            mp.setenv(k, v)
        resp = _invoke(_event(
            _COVERAGE_ROUTE, 'GET',
            _claims(groups='fleet-operator', fleet_ids='fleet-A'),
        ))

    assert resp['statusCode'] == 200, f'expected 200: {resp.get("body")}'
    body = _body(resp)
    vehicle_ids = [c['vehicleId'] for c in body['coverage']]
    assert _VEH_A in vehicle_ids, f'own vehicle {_VEH_A!r} missing from coverage'
    assert _VEH_B not in vehicle_ids, (
        f'{_VEH_B!r} from another fleet must not appear — cross-fleet scope leak'
    )
    for key, val in _SG5.items():
        assert resp['headers'].get(key) == val, (
            f'SG5 header {key!r} wrong or missing'
        )


def test_platform_admin_coverage_called_with_allowed_none(monkeypatch) -> None:
    """Platform-admin → get_critical_events_coverage called with allowed_vehicle_ids=None.

    allowed=None is the unscoped sentinel (spec S7). Using set() instead would
    return an empty result to the admin — wrong, and would look like a misconfiguration.

    M2 guard: if the route hardcoded _cec_allowed = set(), the spy records set()
    not None, and the assertion `calls[0] is None` fails.
    M3 guard: hand-built dict bypasses ProxyResult → SG5 headers absent → header
    assertion fails.
    """
    calls: list = []
    original_fn = cer.get_critical_events_coverage

    def _spy(allowed_vehicle_ids, episodes_table, **kwargs):
        calls.append(allowed_vehicle_ids)
        return original_fn(allowed_vehicle_ids, episodes_table, **kwargs)

    ce_tbl = _FakeCeTable()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(index, 'dynamodb', _FakeDdb(ce_table=ce_tbl))
        mp.setattr(cer, 'get_critical_events_coverage', _spy)
        for k, v in _ENV.items():
            mp.setenv(k, v)
        resp = _invoke(_event(_COVERAGE_ROUTE, 'GET', _claims(groups='platform-admin')))

    assert resp['statusCode'] == 200, f'expected 200: {resp.get("body")}'
    assert len(calls) == 1, f'expected 1 call to get_critical_events_coverage, got {len(calls)}'
    assert calls[0] is None, (
        f'platform-admin must pass allowed_vehicle_ids=None (unscoped), '
        f'got {calls[0]!r}'
    )
    for key, val in _SG5.items():
        assert resp['headers'].get(key) == val, (
            f'SG5 header {key!r} wrong or missing'
        )


# ── Rules route ────────────────────────────────────────────────────────────────


def test_rules_route_fleet_guest_403_viewer_200(monkeypatch) -> None:
    """Rules route: fleet-guest → 403; fleet-viewer → 200. Both carry SG5 headers.

    spec D11: only platform-admin and fleet-viewer may read rules.
    fleet-guest has has_unscoped_access=False and must be refused.

    M4 guard: if `if not has_unscoped_access:` were removed, the guest would reach
    the table lookup and get a 200 or 503 — not 403.  The 403 assertion is the guard.
    """
    # fleet-guest → 403
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(index, 'dynamodb', _FakeDdb())
        for k, v in _ENV.items():
            mp.setenv(k, v)
        guest_resp = _invoke(_event(
            _RULES_ROUTE, 'GET', _claims(groups='fleet-guest'),
        ))

    assert guest_resp['statusCode'] == 403, (
        f'fleet-guest must be refused, got {guest_resp["statusCode"]}: '
        f'{guest_resp.get("body")}'
    )
    for key, val in _SG5.items():
        assert guest_resp['headers'].get(key) == val, (
            f'SG5 header {key!r} wrong or missing on 403 response'
        )

    # fleet-viewer → 200
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(index, 'dynamodb', _FakeDdb())
        for k, v in _ENV.items():
            mp.setenv(k, v)
        viewer_resp = _invoke(_event(
            _RULES_ROUTE, 'GET', _claims(groups='fleet-viewer'),
        ))

    assert viewer_resp['statusCode'] == 200, (
        f'fleet-viewer must have rules access, got {viewer_resp["statusCode"]}: '
        f'{viewer_resp.get("body")}'
    )
    for key, val in _SG5.items():
        assert viewer_resp['headers'].get(key) == val, (
            f'SG5 header {key!r} wrong or missing on 200 response'
        )


# ── Error path: no exception text to the caller (security review g4-cms cycle 1 W1) ──

_ARN_IN_ERROR = (
    'User: arn:aws:sts::123456789012:assumed-role/cms-test-main-api-role/s is not '
    'authorized to perform: dynamodb:Scan on resource: '
    'arn:aws:dynamodb:us-west-2:123456789012:table/cms-test-critical-events'
)


def _access_denied():
    from botocore.exceptions import ClientError
    return ClientError(
        {'Error': {'Code': 'AccessDeniedException', 'Message': _ARN_IN_ERROR}}, 'Scan'
    )


class _RaisingTable:
    def scan(self, **kwargs):
        raise _access_denied()

    def query(self, **kwargs):
        raise _access_denied()

    def get_item(self, **kwargs):
        raise _access_denied()


class _RaisingDdb:
    def Table(self, name):  # noqa: N802
        return _RaisingTable()


def _context(request_id='req-ce-test-1'):
    ctx = MagicMock()
    ctx.aws_request_id = request_id
    return ctx


@pytest.mark.parametrize('path, claims', [
    (_COVERAGE_ROUTE, _claims(groups='platform-admin')),
    (_RULES_ROUTE, _claims(groups='platform-admin')),
    (f'/api/v1/vehicles/{_VEH_A}/critical-events', _claims(groups='platform-admin')),
])
def test_critical_events_route_500_hides_exception_text(path, claims) -> None:
    """A DynamoDB AccessDenied inside a critical-events route returns a generic 500
    with a correlationId and the SG5 headers; the ARN, account id and exception text
    stay out of the body (they go to CloudWatch only).

    Mutant: remove a route's try/except → the handler-wide except answers with
    'Internal server error: <str(e)>' and no SG5 headers → FAILS.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(index, 'dynamodb', _RaisingDdb())
        mp.setattr(index, '_get_redis', lambda: None)
        mp.setattr(index, '_get_signal_catalog', lambda _r: {})
        for k, v in _ENV.items():
            mp.setenv(k, v)
        resp = index.handler(_event(path, 'GET', claims), _context())

    assert resp['statusCode'] == 500, f'{path}: expected 500, got {resp["statusCode"]}'
    assert json.loads(resp['body']) == {
        'error': 'Internal server error',
        'correlationId': 'req-ce-test-1',
    }
    for needle in ('arn:', '123456789012', 'AccessDenied', 'cms-test-'):
        assert needle not in resp['body'], f'{path}: {needle!r} leaked into the 500 body'
    for key, val in _SG5.items():
        assert resp['headers'].get(key) == val, (
            f'{path}: SG5 header {key!r} wrong or missing: got {resp["headers"].get(key)!r}'
        )


def test_critical_events_500_correlation_id_without_context() -> None:
    """``context`` None (as elsewhere in the suite) still yields a JSON 500, not a crash."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(index, 'dynamodb', _RaisingDdb())
        for k, v in _ENV.items():
            mp.setenv(k, v)
        resp = index.handler(
            _event(_COVERAGE_ROUTE, 'GET', _claims(groups='platform-admin')), None
        )
    assert resp['statusCode'] == 500
    assert json.loads(resp['body']) == {
        'error': 'Internal server error',
        'correlationId': 'no-request-id',
    }
