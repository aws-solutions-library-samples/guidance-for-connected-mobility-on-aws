# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""GET /api/v1/vehicles/{vehicleId}/connectivity — CMS proxy to the
carmaker's connectivity platform (spec D2, D5, D6 CMS side).

Every test is RED until Group 3 ships:
  • connectivity_platform.py + route in index.py (T3.1)
  • stack env var and execute-api grant (T3.2)

The file collects without error even when connectivity_platform is absent:
the module-level try/except sets _CP_AVAILABLE and each test that needs the
module calls self.fail() with the property name it guards.

Run from modules/cms_ui/source/handlers/main_api/::
    ../../../../../.venv/bin/python -m pytest test_vehicle_connectivity.py -q
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')

# Stub heavy third-party modules so index.py loads without real boto3 / Redis.
_boto3_stub = MagicMock()
_boto3_stub.resource = MagicMock(return_value=MagicMock())
_boto3_stub.client  = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', _boto3_stub)
_cache_stub = MagicMock()
_cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', _cache_stub)
sys.modules.setdefault('event_catalog_helper', MagicMock())

import index  # noqa: E402

# connectivity_platform (T3.1) is not yet built. Catching the ImportError here
# keeps the file collectible; every test that needs the module calls
# self.fail('property: <name> — module not built yet').
try:
    import connectivity_platform as _cp
    _CP_AVAILABLE = True
except ImportError:
    _cp = None            # type: ignore[assignment]
    _CP_AVAILABLE = False

INDEX_FILE = os.path.join(SCRIPT_DIR, 'index.py')

# ── Shared fixtures ───────────────────────────────────────────────────────────

# execute-api URL shape used throughout; the account-id placeholder follows the
# AWS documentation convention.
_PLATFORM_URL = 'https://abc123defg.execute-api.us-west-2.amazonaws.com/staging'

# Minimal ENV for index.handler. CONNECTIVITY_PLATFORM_URL is added by
# ENV_WITH_URL when the platform is configured for the stage.
ENV = {
    'VEHICLES_TABLE_NAME':             'cv-vehicles',
    'SAFETY_EVENTS_TABLE_NAME':        'cv-safety',
    'MAINTENANCE_ALERTS_TABLE_NAME':   'cv-maint',
    'MODEL_MANIFEST_TABLE_NAME':       'cv-manifest',
    'FLEET_ENROLLMENT_TABLE_NAME':     'cv-enrollment',
    'VEHICLE_CERTIFICATES_TABLE_NAME': 'cv-certs',
    'FLEETS_TABLE_NAME':               'cv-fleets',
    'DRIVERS_TABLE_NAME':              'cv-drivers',
    'SERVICE_HISTORY_TABLE_NAME':      'cv-service-history',
    'DASHBOARD_METRICS_CACHE_TABLE':   'cv-cache',
    'USER_POOL_ID':                    'us-east-1_EXAMPLE',
    'DEPLOYMENT_STAGE':                'test',
}

ENV_WITH_URL = {**ENV, 'CONNECTIVITY_PLATFORM_URL': _PLATFORM_URL}

# ISO 3779-valid 17-char VINs (A-H, J-N, P-Z, 0-9; no I, O, Q).
_VIN_A    = 'MRDN0000000000015'
_VIN_B    = 'MRDN0000000000016'
_VIN_SHORT = 'MRDN0000000001'   # 14 chars — fails the 17-char check

# Vehicle fixtures
VEH_IN_FLEET  = {'vehicleId': 'VEH-TEST-0015', 'vin': _VIN_A,    'fleetId': 'FLEET-A'}
VEH_FLEET_B   = {'vehicleId': 'VEH-MRDN-0016', 'vin': _VIN_B,    'fleetId': 'FLEET-B'}
VEH_FLEETLESS = {'vehicleId': 'VEH-NOFLEET',   'vin': _VIN_A}
VEH_BAD_VIN   = {'vehicleId': 'VEH-BADVIN',    'vin': _VIN_SHORT, 'fleetId': 'FLEET-A'}

VEHICLES = {
    v['vehicleId']: v
    for v in (VEH_IN_FLEET, VEH_FLEET_B, VEH_FLEETLESS, VEH_BAD_VIN)
}

# Platform 200 body — exact D6 key set (snake_case, platform side).
# CMS projects this to camelCase before returning it to the browser.
_PLATFORM_OK = {
    'vin': _VIN_A,
    'connection': {
        'state': 'connected',
        'network': 'cellular',
        'generation': '5G',
        'market_name': 'United States',
    },
    'cause': None,
    'restriction': None,
    'plan': {
        'name': 'connected-services-basic',
        'status': 'active',
        'paid_services': True,
        'renews_on': None,
    },
    'data': {
        'cycle_start': '2026-10-01',
        'used_mb': 12.3,
        'allowance_mb': None,
    },
}

# Expected CMS response key sets (camelCase, spec D6 CMS side).
_ENROLLED_TOP_KEYS = frozenset({
    'configured', 'enrolled', 'connection', 'cause', 'restriction', 'plan', 'data',
})
_CONNECTION_KEYS = frozenset({'state', 'network', 'generation', 'marketName'})
_PLAN_KEYS       = frozenset({'name', 'status', 'paidServices', 'renewsOn'})
_DATA_KEYS       = frozenset({'cycleStart', 'usedMb', 'allowanceMb'})


def _claims(groups, fleet_ids=None, driver_id=None):
    c = {'email': 'user@example.com', 'custom:tenantId': 'test-tenant'}
    if groups:
        c['cognito:groups'] = groups
    if fleet_ids is not None:
        c['custom:fleetIds'] = fleet_ids
    if driver_id is not None:
        c['custom:driverId'] = driver_id
    return c


ADMIN      = _claims('platform-admin')
OPERATOR_A = _claims('fleet-operator', 'FLEET-A')
DRIVER     = _claims(None, driver_id='DRV-001')   # driver-self token; no group


class _HttpRecorder:
    """Stubs connectivity_platform.HTTP, capturing every call."""

    def __init__(self, status=200, body=None, error=None):
        self.calls: list[dict] = []
        self.status = status
        self._body  = json.dumps(body if body is not None else _PLATFORM_OK).encode()
        self._error = error

    def __call__(self, method, url, headers, timeout):
        self.calls.append({
            'method': method, 'url': url, 'headers': headers, 'timeout': timeout,
        })
        if self._error is not None:
            raise self._error
        return self.status, self._body


def _make_dynamo():
    """DynamoDB mock whose vehicles table looks up from VEHICLES."""
    vt = MagicMock()
    vt.get_item.side_effect = lambda Key, **_kw: (
        {'Item': VEHICLES[Key['vehicleId']]} if Key['vehicleId'] in VEHICLES else {}
    )
    other = MagicMock()
    other.get_item.return_value = {}
    d = MagicMock()
    d.Table.side_effect = lambda name: (
        vt if name == ENV['VEHICLES_TABLE_NAME'] else other
    )
    return d


def _call(vehicle_id, claims, *, env=None, http=None):
    """
    Invoke GET /api/v1/vehicles/{vehicleId}/connectivity through index.handler.

    `http` is an _HttpRecorder or callable that stands in for
    connectivity_platform.HTTP. Returns (status_code, body_dict, http).
    """
    event = {
        'httpMethod': 'GET',
        'path':       f'/api/v1/vehicles/{vehicle_id}/connectivity',
        'body':       None,
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': {},
        'pathParameters': None,
        'headers':    {},
    }
    effective_env = env if env is not None else ENV_WITH_URL
    dynamo = _make_dynamo()

    if http is None:
        http = _HttpRecorder()

    with patch.dict(os.environ, effective_env), \
         patch.object(index, 'dynamodb', dynamo), \
         patch.object(index, '_get_redis', return_value=None):
        if _CP_AVAILABLE:
            with patch.object(_cp, 'HTTP', http):
                resp = index.handler(event, {})
        else:
            resp = index.handler(event, {})

    return resp['statusCode'], json.loads(resp['body']), http


# ── Unconfigured stage ────────────────────────────────────────────────────────

class TestUnconfigured(unittest.TestCase):
    """D5: no CONNECTIVITY_PLATFORM_URL → 200 {configured:false}, no HTTP call."""

    def test_unconfigured_exact_body_and_no_call(self):
        """property: unconfigured → exactly {"configured": false}, no platform call."""
        http = _HttpRecorder()
        status, body, http = _call('VEH-TEST-0015', ADMIN, env=ENV, http=http)
        self.assertEqual(
            status, 200,
            'property: unconfigured stage → HTTP 200 (route not built yet)',
        )
        self.assertEqual(
            set(body.keys()), {'configured'},
            'property: unconfigured body has exactly one key: configured',
        )
        self.assertIs(
            body['configured'], False,
            'property: unconfigured → configured=false',
        )
        self.assertEqual(
            len(http.calls), 0,
            'property: unconfigured → no call to the carmaker\'s connectivity platform',
        )


# ── Fleet scope ───────────────────────────────────────────────────────────────

class TestFleetScope(unittest.TestCase):
    """D2: fleet-scope guard fires before calling the carmaker's connectivity platform."""

    def test_own_fleet_200_positive_control(self):
        """property: own-fleet operator → 200, enrolled=true, exact D6 key sets."""
        status, body, _ = _call('VEH-TEST-0015', OPERATOR_A)
        self.assertEqual(
            status, 200,
            'property: own-fleet operator → 200 (route not built yet)',
        )
        self.assertTrue(
            body.get('enrolled'),
            'property: own-fleet → enrolled=true',
        )
        self.assertEqual(
            set(body.keys()), _ENROLLED_TOP_KEYS,
            'property: enrolled top-level keys must equal D6 contract exactly',
        )
        conn = body.get('connection') or {}
        self.assertEqual(
            set(conn.keys()), _CONNECTION_KEYS,
            'property: connection key set must equal D6 camelCase contract',
        )
        plan = body.get('plan') or {}
        self.assertEqual(
            set(plan.keys()), _PLAN_KEYS,
            'property: plan key set must equal D6 camelCase contract',
        )
        data = body.get('data') or {}
        self.assertEqual(
            set(data.keys()), _DATA_KEYS,
            'property: data key set must equal D6 camelCase contract',
        )

    def test_other_fleet_scoped_403_no_call(self):
        """property: operator on another fleet's vehicle → 403, body key set
        exactly {"error"} (no connectivity fields), no platform call.

        Decisions.md Q3 mutation-check: this test fails if the scope guard
        is removed, the fleet check is flipped, or a fleetless row is let
        through — see decisions.md "FG3 scope-guard mutations".
        """
        http = _HttpRecorder()
        status, body, http = _call('VEH-MRDN-0016', OPERATOR_A, http=http)
        self.assertEqual(
            status, 403,
            'property: other-fleet scoped caller → 403 before platform call',
        )
        self.assertEqual(
            len(http.calls), 0,
            'property: 403 on other-fleet vehicle must not call the platform',
        )
        self.assertEqual(
            set(body.keys()), {'error'},
            'property: 403 body key set must be exactly {"error"}; '
            f'got {sorted(body.keys())!r}',
        )

    def test_fleetless_vehicle_scoped_403_no_call(self):
        """property: scoped caller on a vehicle with no fleet → 403, body key
        set exactly {"error"}, no platform call.

        Decisions.md Q3 mutation-check — see test_other_fleet_scoped above.
        """
        http = _HttpRecorder()
        status, body, http = _call('VEH-NOFLEET', OPERATOR_A, http=http)
        self.assertEqual(
            status, 403,
            'property: fleetless vehicle for scoped caller → 403',
        )
        self.assertEqual(
            len(http.calls), 0,
            'property: 403 on fleetless vehicle must not call the platform',
        )
        self.assertEqual(
            set(body.keys()), {'error'},
            'property: 403 body key set must be exactly {"error"}; '
            f'got {sorted(body.keys())!r}',
        )

    def test_missing_vehicle_scoped_403_no_call(self):
        """property: scoped caller, unknown vehicleId → 403, body key set
        exactly {"error"}, no platform call.

        Decisions.md Q3 mutation-check — see test_other_fleet_scoped above.
        """
        http = _HttpRecorder()
        status, body, http = _call('VEH-DOES-NOT-EXIST', OPERATOR_A, http=http)
        self.assertEqual(
            status, 403,
            'property: missing vehicle for scoped caller → 403',
        )
        self.assertEqual(
            len(http.calls), 0,
            'property: 403 on missing vehicle must not call the platform',
        )
        self.assertEqual(
            set(body.keys()), {'error'},
            'property: 403 body key set must be exactly {"error"}; '
            f'got {sorted(body.keys())!r}',
        )

    def test_admin_missing_vehicle_404(self):
        """property: admin caller, unknown vehicleId → 404."""
        status, _, _ = _call('VEH-DOES-NOT-EXIST', ADMIN)
        self.assertEqual(
            status, 404,
            'property: admin + missing vehicle → 404',
        )

    def test_driver_self_403_no_call(self):
        """property: driver-self token → 403, route not in driver allowlist."""
        http = _HttpRecorder()
        status, _, http = _call('VEH-TEST-0015', DRIVER, http=http)
        self.assertEqual(
            status, 403,
            'property: driver-self token → 403 (connectivity not in driver allowlist)',
        )
        self.assertEqual(
            len(http.calls), 0,
            'property: driver-self 403 must not call the platform',
        )


# ── Projection and error-handling (require connectivity_platform) ─────────────

class TestProjectionAndErrors(unittest.TestCase):
    """D2/D6: projection, VIN validation, and error cases.

    Tests in this class require connectivity_platform (T3.1). Each test calls
    self.fail() naming its property when the module is absent.
    """

    def _require_cp(self, prop):
        if not _CP_AVAILABLE:
            self.fail(
                f'property: {prop} — connectivity_platform module not built yet (T3.1)'
            )

    def test_extra_platform_keys_dropped(self):
        """property: extra keys from the platform are not forwarded to the caller."""
        self._require_cp('extra platform keys dropped')
        extra = {
            **_PLATFORM_OK,
            'secret_internal_id': 'SOME-ID-0001',
            'carrier_apn': 'carrier.apn.example',
        }
        http = _HttpRecorder(body=extra)
        status, body, _ = _call('VEH-TEST-0015', ADMIN, http=http)
        self.assertEqual(status, 200, 'property: extra keys → still 200')
        body_str = json.dumps(body)
        self.assertNotIn('secret_internal_id', body_str,
                         'property: extra key must not be forwarded')
        self.assertNotIn('carrier_apn', body_str,
                         'property: carrier_apn must not be forwarded')

    def test_vin_sent_is_from_vehicle_row(self):
        """property: the URL called uses the VIN from the vehicle row, not vehicleId."""
        self._require_cp('VIN from the vehicle row')
        http = _HttpRecorder()
        _call('VEH-TEST-0015', ADMIN, http=http)
        self.assertTrue(
            http.calls,
            'property: VIN from row — platform must be called for enrolled vehicle',
        )
        called_url = http.calls[0]['url']
        self.assertIn(
            _VIN_A, called_url,
            f'property: URL must contain the row VIN ({_VIN_A})',
        )
        self.assertNotIn(
            'VEH-TEST-0015', called_url,
            'property: vehicleId must not appear in the platform URL',
        )

    def test_vin_mismatch_502(self):
        """property: platform returns a different VIN → 502 connectivity_unavailable."""
        self._require_cp('VIN mismatch → 502')
        wrong = {**_PLATFORM_OK, 'vin': _VIN_B}  # _VIN_B ≠ _VIN_A
        http = _HttpRecorder(body=wrong)
        status, body, _ = _call('VEH-TEST-0015', ADMIN, http=http)
        self.assertEqual(
            status, 502,
            'property: platform VIN mismatch → CMS 502',
        )
        self.assertEqual(
            body.get('error'), 'connectivity_unavailable',
            'property: VIN mismatch → error=connectivity_unavailable',
        )

    def test_bad_enum_value_502(self):
        """property: unknown connection.state enum → 502 connectivity_unavailable."""
        self._require_cp('bad enum → 502')
        bad = {
            **_PLATFORM_OK,
            'connection': {**_PLATFORM_OK['connection'], 'state': 'quantum_flicker'},
        }
        http = _HttpRecorder(body=bad)
        status, body, _ = _call('VEH-TEST-0015', ADMIN, http=http)
        self.assertEqual(
            status, 502,
            'property: unknown enum value → 502',
        )
        self.assertEqual(
            body.get('error'), 'connectivity_unavailable',
            'property: bad enum → error=connectivity_unavailable',
        )

    def test_platform_5xx_502(self):
        """property: platform 5xx response → CMS 502."""
        self._require_cp('platform 5xx → CMS 502')
        http = _HttpRecorder(status=503, body={'error': 'service_unavailable'})
        status, body, _ = _call('VEH-TEST-0015', ADMIN, http=http)
        self.assertEqual(
            status, 502,
            'property: platform 5xx → CMS 502',
        )
        self.assertEqual(
            body.get('error'), 'connectivity_unavailable',
            'property: platform 5xx → error=connectivity_unavailable',
        )

    def test_platform_timeout_502(self):
        """property: platform connection timeout → CMS 502."""
        self._require_cp('platform timeout → CMS 502')
        import urllib.error as _ue
        http = _HttpRecorder(error=_ue.URLError('timed out'))
        status, body, _ = _call('VEH-TEST-0015', ADMIN, http=http)
        self.assertEqual(
            status, 502,
            'property: platform timeout → CMS 502',
        )
        self.assertEqual(
            body.get('error'), 'connectivity_unavailable',
            'property: platform timeout → error=connectivity_unavailable',
        )

    def test_platform_404_returns_not_enrolled(self):
        """property: platform 404 → 200 {configured:true, enrolled:false}."""
        self._require_cp('platform 404 → not enrolled')
        http = _HttpRecorder(status=404, body={'error': 'not_found'})
        status, body, _ = _call('VEH-TEST-0015', ADMIN, http=http)
        self.assertEqual(
            status, 200,
            'property: platform 404 → CMS 200',
        )
        self.assertTrue(
            body.get('configured'),
            'property: platform 404 → configured=true',
        )
        self.assertIs(
            body.get('enrolled'), False,
            'property: platform 404 → enrolled=false',
        )
        self.assertEqual(
            set(body.keys()), {'configured', 'enrolled'},
            'property: not-enrolled body has exactly two keys: configured, enrolled',
        )

    def test_invalid_stored_vin_not_enrolled_no_call(self):
        """property: vehicle row has an invalid VIN → not enrolled, no platform call."""
        self._require_cp('invalid stored VIN → not enrolled, no call')
        http = _HttpRecorder()
        status, body, http = _call('VEH-BADVIN', ADMIN, http=http)
        self.assertEqual(
            status, 200,
            'property: bad VIN in row → 200',
        )
        self.assertIs(
            body.get('enrolled'), False,
            'property: bad VIN in row → enrolled=false',
        )
        self.assertEqual(
            len(http.calls), 0,
            'property: bad VIN in row → no platform call',
        )


# ── SigV4 / HTTP contract ─────────────────────────────────────────────────────

class TestPlatformHttpContract(unittest.TestCase):
    """D1: connectivity_platform interface and SigV4 GET contract."""

    def _require_cp(self, prop):
        if not _CP_AVAILABLE:
            self.fail(
                f'property: {prop} — connectivity_platform module not built yet (T3.1)'
            )

    def test_platform_path_constant(self):
        """property: PLATFORM_PATH is /fleet/v1/vehicles/{vin}/connectivity."""
        self._require_cp('PLATFORM_PATH constant')
        self.assertEqual(
            _cp.PLATFORM_PATH,
            '/fleet/v1/vehicles/{vin}/connectivity',
            'property: PLATFORM_PATH must equal /fleet/v1/vehicles/{vin}/connectivity',
        )

    def test_platform_url_none_when_unset(self):
        """property: platform_url(environ) returns None when CONNECTIVITY_PLATFORM_URL absent."""
        self._require_cp('platform_url returns None when CONNECTIVITY_PLATFORM_URL unset')
        result = _cp.platform_url({})
        self.assertIsNone(
            result,
            'property: platform_url({}) must return None',
        )

    def test_platform_url_returns_value_when_set(self):
        """property: platform_url(environ) returns the configured URL."""
        self._require_cp('platform_url returns value when CONNECTIVITY_PLATFORM_URL set')
        result = _cp.platform_url({'CONNECTIVITY_PLATFORM_URL': _PLATFORM_URL})
        self.assertEqual(
            result, _PLATFORM_URL,
            'property: platform_url must return CONNECTIVITY_PLATFORM_URL',
        )

    def test_http_called_with_get_method(self):
        """property: SigV4 GET — method must be GET."""
        self._require_cp('SigV4 GET — method=GET')
        http = _HttpRecorder()
        _call('VEH-TEST-0015', ADMIN, http=http)
        self.assertTrue(
            http.calls,
            'property: SigV4 — HTTP must be called for an enrolled vehicle',
        )
        self.assertEqual(
            http.calls[0]['method'], 'GET',
            'property: SigV4 — method must be GET, not POST or other',
        )

    def test_http_url_starts_with_platform_url(self):
        """property: SigV4 GET — URL starts with the configured platform URL."""
        self._require_cp('SigV4 GET — URL prefix matches CONNECTIVITY_PLATFORM_URL')
        http = _HttpRecorder()
        _call('VEH-TEST-0015', ADMIN, http=http)
        self.assertTrue(http.calls, 'property: HTTP must be called')
        self.assertTrue(
            http.calls[0]['url'].startswith(_PLATFORM_URL),
            f'property: URL must start with {_PLATFORM_URL!r}',
        )
        self.assertIn(
            _VIN_A, http.calls[0]['url'],
            f'property: URL must contain the VIN ({_VIN_A})',
        )

    def test_http_timeout_is_three_seconds(self):
        """property: SigV4 GET — timeout must be 3 s (D1 spec)."""
        self._require_cp('SigV4 GET — 3 s timeout')
        http = _HttpRecorder()
        _call('VEH-TEST-0015', ADMIN, http=http)
        self.assertTrue(http.calls, 'property: HTTP must be called')
        self.assertEqual(
            http.calls[0]['timeout'], 3,
            'property: HTTP timeout must be 3 seconds (D1)',
        )

    def test_credentials_callable_attribute(self):
        """property: connectivity_platform.CREDENTIALS is a callable."""
        self._require_cp('CREDENTIALS attribute')
        self.assertTrue(
            callable(_cp.CREDENTIALS),
            'property: connectivity_platform.CREDENTIALS must be callable',
        )

    def test_http_callable_attribute(self):
        """property: connectivity_platform.HTTP is a callable."""
        self._require_cp('HTTP attribute')
        self.assertTrue(
            callable(_cp.HTTP),
            'property: connectivity_platform.HTTP must be callable',
        )


# ── Source guard ──────────────────────────────────────────────────────────────

class TestRouteSourceGuard(unittest.TestCase):
    """index.py must register exactly one handler for the connectivity route."""

    def test_exactly_one_connectivity_route_predicate(self):
        """property: exactly one GET /connectivity handler predicate in index.py."""
        src = open(INDEX_FILE, encoding='utf-8').read()
        pattern = "path.endswith('/connectivity') and method == 'GET'"
        count = src.count(pattern)
        self.assertEqual(
            count, 1,
            f'property: exactly one connectivity handler predicate in index.py '
            f'(currently {count} — T3.1 not built yet)',
        )


if __name__ == '__main__':
    unittest.main()
