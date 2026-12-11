"""main_api 500s: static message + correlation id + security headers, never exception text.

issues/2026-12-09-main-api-error-text-leak

Three layers:
  * server_errors unit tests (finalize / run / correlation_id / caller messages);
  * index.handler tests for the escaping-exception path and the CORS constant;
  * a sweep over every route literal in index.py with every DynamoDB call raising a
    ClientError-shaped canary (account id, role ARN, table ARN): no response body
    may contain any of it, whatever the status, and every 500 must be the rebuilt
    shape.
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys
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
import server_errors  # noqa: E402
from connected_services_proxy import ProxyResult  # noqa: E402

INDEX_FILE = os.path.join(SCRIPT_DIR, 'index.py')

ENV = {
    'VEHICLES_TABLE_NAME': 'se-vehicles',
    'SAFETY_EVENTS_TABLE_NAME': 'se-safety-events',
    'MAINTENANCE_ALERTS_TABLE_NAME': 'se-maintenance-alerts',
    'MODEL_MANIFEST_TABLE_NAME': 'se-model-manifest',
    'FLEET_ENROLLMENT_TABLE_NAME': 'se-enrollment',
    'VEHICLE_CERTIFICATES_TABLE_NAME': 'se-certificates',
    'FLEETS_TABLE_NAME': 'se-fleets',
    'DRIVERS_TABLE_NAME': 'se-drivers',
    'SERVICE_HISTORY_TABLE_NAME': 'se-service-history',
    'DASHBOARD_METRICS_CACHE_TABLE': 'se-cache',
    'TRIPS_TABLE_NAME': 'se-trips',
    'DTC_HISTORY_TABLE_NAME': 'se-dtc-history',
    'USER_POOL_ID': 'us-east-1_EXAMPLE',
    'DEPLOYMENT_STAGE': 'test',
}

# What a boto3 ClientError's str() looks like on an IAM denial (shape from the
# critical-events security review's mutant M-D). 123456789012 is the AWS docs
# placeholder account.
CANARY_ACCOUNT = '123456789012'
CANARY = (
    'An error occurred (AccessDeniedException) when calling the Query operation: '
    f'User: arn:aws:sts::{CANARY_ACCOUNT}:assumed-role/cms-test-main-api-role/canary-session '
    'is not authorized to perform: dynamodb:Query on resource: '
    f'arn:aws:dynamodb:us-west-2:{CANARY_ACCOUNT}:table/cms-test-storage-vehicles'
)
CANARY_FRAGMENTS = (CANARY_ACCOUNT, 'arn:aws', 'assumed-role', 'AccessDenied', 'canary-session')

SECURITY_HEADERS = ProxyResult.SECURITY_HEADERS


class _Ctx:
    aws_request_id = 'req-se-0001'


def _claims(groups, fleet_ids=None):
    c = {'email': 'user@example.com', 'custom:tenantId': 'test-tenant', 'sub': 'sub-1'}
    if groups:
        c['cognito:groups'] = groups
    if fleet_ids is not None:
        c['custom:fleetIds'] = fleet_ids
    return c


ADMIN = _claims('platform-admin')


def _event(method, path, claims=ADMIN, body=None, resource=None):
    e = {
        'httpMethod': method, 'path': path,
        'body': json.dumps(body) if body is not None else None,
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
    }
    if resource is not None:
        e['resource'] = resource
    return e


def _assert_rebuilt_500(tc, resp, cid, message=server_errors.GENERIC_MESSAGE):
    tc.assertEqual(resp['statusCode'], 500)
    tc.assertEqual(json.loads(resp['body']), {'error': message, 'correlationId': cid})
    for k, v in SECURITY_HEADERS.items():
        tc.assertEqual(resp['headers'].get(k), v, k)


# ── server_errors unit tests ──────────────────────────────────────────────────

class TestFinalize(unittest.TestCase):
    CORS = {'Access-Control-Allow-Origin': '*'}

    def test_a_500_carrying_exception_text_is_rebuilt(self):
        resp = {'statusCode': 500, 'headers': dict(self.CORS),
                'body': json.dumps({'error': f'Failed to fetch vehicles: {CANARY}'})}
        with patch('builtins.print') as p:
            out = server_errors.finalize(resp, _event('GET', '/x', resource='/api/v1/x'), 'cid-1')
        _assert_rebuilt_500(self, out, 'cid-1')
        self.assertEqual(out['headers']['Access-Control-Allow-Origin'], '*')
        for frag in CANARY_FRAGMENTS:
            self.assertNotIn(frag, out['body'])
        logged = ' '.join(str(a) for c in p.call_args_list for a in c.args)
        self.assertIn('cid-1', logged)
        self.assertIn(CANARY, logged, 'the detail must reach CloudWatch')
        self.assertIn('GET /x', logged)

    def test_the_log_line_masks_vin_shaped_path_segments(self):
        event = _event('GET', '/api/v1/vehicles/1G1FY6S07N4100001/trips')
        with patch('builtins.print') as p:
            server_errors.finalize({'statusCode': 500, 'body': '{}'}, event, 'cid-v')
        logged = ' '.join(str(a) for c in p.call_args_list for a in c.args)
        self.assertIn('GET /api/v1/vehicles/<vin>/trips', logged)
        self.assertNotIn('1G1FY6S07N4100001', logged)

    def test_the_log_line_cannot_be_split_by_the_path(self):
        event = _event('GET', '/api/v1/x\nmain_api: 500 [correlationId=forged]\r')
        with patch('builtins.print') as p:
            server_errors.finalize({'statusCode': 500, 'body': '{}'}, event, 'cid-crlf')
        line = p.call_args_list[0].args[0]
        self.assertNotIn('\n', line)
        self.assertNotIn('\r', line)
        self.assertIn('\\nmain_api', line)

    def test_integer_and_string_500_are_both_rebuilt(self):
        for status in (500, '500'):
            out = server_errors.finalize(
                {'statusCode': status, 'headers': {}, 'body': json.dumps({'error': CANARY})},
                {}, 'cid-2')
            _assert_rebuilt_500(self, out, 'cid-2')

    def test_each_caller_message_is_kept_and_nothing_else(self):
        for msg in server_errors.CALLER_MESSAGES:
            body = {'error': msg, 'detail': CANARY, 'correlationId': 'route-own-id'}
            out = server_errors.finalize(
                {'statusCode': 500, 'headers': {}, 'body': json.dumps(body)}, {}, 'cid-3')
            _assert_rebuilt_500(self, out, 'cid-3', message=msg)

    def test_a_message_that_merely_contains_a_caller_message_is_generic(self):
        msg = 'Failed to create service record: ' + CANARY
        out = server_errors.finalize(
            {'statusCode': 500, 'headers': {}, 'body': json.dumps({'error': msg})}, {}, 'cid-4')
        _assert_rebuilt_500(self, out, 'cid-4')

    def test_unparseable_or_odd_bodies_become_generic(self):
        for body in (CANARY, None, b'bytes', json.dumps([CANARY]),
                     json.dumps({'error': [CANARY]}), json.dumps({'message': CANARY})):
            out = server_errors.finalize({'statusCode': 500, 'body': body}, {}, 'cid-5')
            _assert_rebuilt_500(self, out, 'cid-5')

    def test_non_500_responses_pass_through_unchanged(self):
        cases = [
            {'statusCode': 200, 'headers': {}, 'body': json.dumps({'ok': True})},
            {'statusCode': 400, 'headers': {}, 'body': json.dumps({'error': 'limit must be an integer'})},
            {'statusCode': 404, 'headers': {}, 'body': json.dumps({'error': 'Endpoint not found'})},
            {'statusCode': 502, 'headers': {}, 'body': json.dumps({'error': 'x', 'reason': 'y'})},
            {'statusCode': 503, 'headers': {}, 'body': json.dumps({'error': 'z', 'reason': 'not_computed'})},
            {'statusCode': True, 'body': 'x'},
        ]
        for resp in cases:
            self.assertIs(server_errors.finalize(resp, {}, 'cid'), resp)
        for odd in (None, 'text', ['a']):
            self.assertIs(server_errors.finalize(odd, {}, 'cid'), odd)

    def test_security_headers_win_over_route_headers(self):
        out = server_errors.finalize(
            {'statusCode': 500, 'headers': {'Cache-Control': 'max-age=600', 'Content-Type': 'text/html'},
             'body': '{}'}, {}, 'cid-6')
        _assert_rebuilt_500(self, out, 'cid-6')


class TestRun(unittest.TestCase):
    def test_an_escaping_exception_is_logged_and_answered_generically(self):
        def route(event, context):
            raise RuntimeError(CANARY)
        with patch('builtins.print') as p:
            out = server_errors.run(route, _event('GET', '/y', resource='/api/v1/y'), _Ctx(),
                                    {'Access-Control-Allow-Origin': '*'})
        _assert_rebuilt_500(self, out, 'req-se-0001')
        self.assertEqual(out['headers']['Access-Control-Allow-Origin'], '*')
        logged = ' '.join(str(a) for c in p.call_args_list for a in c.args)
        self.assertIn('req-se-0001', logged)
        self.assertIn(CANARY, logged)
        self.assertIn('Traceback', logged, 'the traceback must reach CloudWatch')
        self.assertIn('RuntimeError', logged)

    def test_a_route_500_goes_through_finalize(self):
        out = server_errors.run(
            lambda e, c: {'statusCode': 500, 'headers': {}, 'body': json.dumps({'error': CANARY})},
            {}, _Ctx(), {})
        _assert_rebuilt_500(self, out, 'req-se-0001')

    def test_exit_point_keeps_the_wrapped_function_for_inspect(self):
        self.assertTrue(hasattr(index.handler, '__wrapped__'))
        self.assertEqual(index.handler.__name__, 'handler')


class TestCorrelationId(unittest.TestCase):
    def test_lambda_request_id_is_used(self):
        self.assertEqual(server_errors.correlation_id(_Ctx()), 'req-se-0001')

    def test_contexts_without_a_string_id_fall_back(self):
        # MagicMock() answers aws_request_id with another MagicMock, not a string.
        for ctx in (None, {}, MagicMock(spec=[]), MagicMock()):
            self.assertEqual(server_errors.correlation_id(ctx), server_errors.NO_REQUEST_ID)


class TestCallerMessagesExistInIndex(unittest.TestCase):
    def test_every_caller_message_is_a_string_literal_in_index(self):
        tree = ast.parse(open(INDEX_FILE, encoding='utf-8').read())
        literals = {n.value for n in ast.walk(tree)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        for msg in server_errors.CALLER_MESSAGES:
            self.assertIn(msg, literals, f'caller message no longer in index.py: {msg!r}')

    def test_no_caller_message_interpolates_anything(self):
        for msg in server_errors.CALLER_MESSAGES:
            self.assertNotRegex(msg, r'[{}]')
            self.assertNotIn('arn:', msg)


# ── index.handler ─────────────────────────────────────────────────────────────

def _call(event, ctx=None, dynamo=None, extra_env=None):
    env = dict(ENV, **(extra_env or {}))
    with patch.dict(os.environ, env), \
            patch.object(index, 'dynamodb', dynamo or MagicMock()), \
            patch.object(index, '_get_redis', return_value=None):
        return index.handler(event, ctx if ctx is not None else _Ctx())


class TestHandler(unittest.TestCase):
    def test_cors_constant_matches_the_route_headers(self):
        resp = _call(_event('GET', '/api/v1/no-such-route-for-se-test'))
        self.assertEqual(resp['statusCode'], 404)
        self.assertEqual(resp['headers'], index._CORS_HEADERS)

    def test_exception_inside_the_handler_wide_try_reaches_the_exit_point(self):
        """fi_action_queue.route runs inside handler()'s outer try with no local try:
        its exception goes through the handler-wide except, which must re-raise."""
        with patch.object(index.fi_action_queue, 'route', side_effect=RuntimeError(CANARY)), \
                patch('builtins.print') as p:
            resp = _call(_event('GET', '/api/v1/fleet-intelligence/actions',
                                resource='/api/v1/fleet-intelligence/actions'))
        _assert_rebuilt_500(self, resp, 'req-se-0001')
        self.assertEqual(resp['headers']['Access-Control-Allow-Origin'], '*')
        for frag in CANARY_FRAGMENTS:
            self.assertNotIn(frag, resp['body'])
        logged = ' '.join(str(a) for c in p.call_args_list for a in c.args)
        self.assertIn('Traceback', logged)
        self.assertIn(CANARY, logged)
        self.assertIn('req-se-0001', logged)

    def test_exception_before_the_handler_wide_try_reaches_the_exit_point(self):
        """Claims that are not a dict raise before handler()'s outer try. That used to
        escape the Lambda (API Gateway's own 502); now it is the generic 500."""
        event = _event('GET', '/api/v1/vehicles')
        event['requestContext'] = {'authorizer': {'claims': ['not', 'a', 'dict']}}
        with patch('builtins.print'):
            resp = _call(event)
        _assert_rebuilt_500(self, resp, 'req-se-0001')

    def test_a_route_level_str_e_500_is_rebuilt(self):
        """GET /api/v1/fleets/{id}: its except returned f'Failed to fetch fleet: {str(e)}'."""
        dyn = MagicMock()
        dyn.Table.return_value.get_item.side_effect = RuntimeError(CANARY)
        with patch('builtins.print') as p:
            resp = _call(_event('GET', '/api/v1/fleets/FLEET-A'), dynamo=dyn)
        _assert_rebuilt_500(self, resp, 'req-se-0001')
        logged = ' '.join(str(a) for c in p.call_args_list for a in c.args)
        self.assertIn(CANARY, logged)

    def test_missing_env_var_500_names_no_variable(self):
        env = {k: v for k, v in ENV.items() if k != 'VEHICLES_TABLE_NAME'}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(index, '_get_redis', return_value=None), patch('builtins.print'):
            resp = index.handler(_event('GET', '/api/v1/vehicles'), _Ctx())
        _assert_rebuilt_500(self, resp, 'req-se-0001')


class TestAppiumProxyUpstreamErrors(unittest.TestCase):
    """POST /api/v1/device-farm/appium forwards WebDriver's own error bodies. WebDriver
    answers 500 for `session not created`; the proxy sends that as 502 with the body,
    so the exit point does not replace the reason the viewer shows (review cycle 1 W)."""

    WD_BODY = json.dumps({'value': {'error': 'session not created',
                                    'message': 'A new session could not be created.'}})

    def _post(self, upstream_status):
        import io
        import urllib.error
        err = urllib.error.HTTPError('https://wd.example/status', upstream_status, 'x', {},
                                     io.BytesIO(self.WD_BODY.encode()))
        env = dict(ENV, DEVICE_FARM_ENABLED='true', DEVICE_FARM_PROJECT_ARN='arn:aws:devicefarm:us-west-2:123456789012:project:p')
        with patch.dict(os.environ, env), \
                patch.object(index, '_get_redis', return_value=None), \
                patch.object(index.device_farm_endpoints, 'validate_session_arn', return_value='arn:s'), \
                patch.object(index.device_farm_endpoints, 'validate_wd_request', return_value=('/status', 'GET')), \
                patch.object(index.device_farm_endpoints, 'resolve_remote_driver_endpoint',
                             return_value='https://wd.example'), \
                patch('urllib.request.urlopen', side_effect=err), patch('builtins.print'):
            return index.handler(_event('POST', '/api/v1/device-farm/appium',
                                        body={'sessionArn': 'arn:s', 'path': '/status'}), _Ctx())

    def test_upstream_500_is_forwarded_as_502_with_the_webdriver_body(self):
        resp = self._post(500)
        self.assertEqual(resp['statusCode'], 502)
        self.assertEqual(resp['body'], self.WD_BODY)

    def test_upstream_4xx_is_forwarded_as_is(self):
        resp = self._post(404)
        self.assertEqual(resp['statusCode'], 404)
        self.assertEqual(resp['body'], self.WD_BODY)


# ── sweep: every route literal, every DynamoDB call failing with the canary ───

def _route_cases():
    """(method, path) for every `path == '...'` and `path.startswith('...')` literal in
    index.py, with the method named on the same line (all five when none is)."""
    src = open(INDEX_FILE, encoding='utf-8').read()
    cases = set()
    for line in src.splitlines():
        literals = re.findall(r"path(?:\.startswith\(| == )'(/api/[^']*)'", line)
        if not literals:
            continue
        methods = re.findall(r"method == '([A-Z]+)'", line) or ['GET', 'POST', 'PUT', 'PATCH', 'DELETE']
        for lit in literals:
            path = lit + 'VEH-A-1' if lit.endswith('/') else lit
            for m in methods:
                cases.add((m, path))
    return sorted(cases)


class _Canary(Exception):
    pass


def _failing_dynamo():
    table = MagicMock()
    for name in ('get_item', 'query', 'scan', 'put_item', 'update_item', 'delete_item',
                 'batch_get_item', 'batch_writer', 'transact_write_items'):
        getattr(table, name).side_effect = _Canary(CANARY)
    dyn = MagicMock()
    dyn.Table.return_value = table
    dyn.batch_get_item.side_effect = _Canary(CANARY)
    dyn.meta.client.batch_get_item.side_effect = _Canary(CANARY)
    dyn.meta.client.transact_write_items.side_effect = _Canary(CANARY)
    return dyn


class TestSweep(unittest.TestCase):
    def test_no_route_returns_exception_text(self):
        cases = _route_cases()
        self.assertGreater(len(cases), 60, 'route extraction found too few routes')
        rebuilt, reached = 0, 0
        failures = []
        body = {'vin': '1G1FY6S07N4100001', 'fleetId': 'FLEET-A', 'name': 'n', 'status': 'ACKNOWLEDGED'}
        for method, path in cases:
            with patch('builtins.print') as p:
                resp = _call(_event(method, path, body=body), dynamo=_failing_dynamo())
            logged = ' '.join(str(a) for c in p.call_args_list for a in c.args)
            if 'route body:' in logged and CANARY in logged:
                reached += 1  # the route put the canary in its own 500 body
            text = resp.get('body') or ''
            for frag in CANARY_FRAGMENTS:
                if frag in text:
                    failures.append(f'{method} {path} -> {resp["statusCode"]}: {text[:160]}')
                    break
            if resp['statusCode'] == 500:
                rebuilt += 1
                parsed = json.loads(text)
                if set(parsed) != {'error', 'correlationId'} or parsed['correlationId'] != 'req-se-0001' \
                        or parsed['error'] not in server_errors.CALLER_MESSAGES | {server_errors.GENERIC_MESSAGE}:
                    failures.append(f'{method} {path}: 500 body not rebuilt: {text[:160]}')
                for k, v in SECURITY_HEADERS.items():
                    if resp['headers'].get(k) != v:
                        failures.append(f'{method} {path}: 500 missing {k}')
        self.assertEqual(failures, [])
        # Not vacuous: the canary reached many routes and many answered 500.
        # 2026-12-09: 73 cases, 30 answered 500, 29 of them with the canary in the
        # route's own body (each one a leak before the exit point).
        self.assertGreater(reached, 20, f'canary reached only {reached} route 500 bodies')
        self.assertGreater(rebuilt, 20, f'only {rebuilt} routes answered 500')


if __name__ == '__main__':
    unittest.main()
