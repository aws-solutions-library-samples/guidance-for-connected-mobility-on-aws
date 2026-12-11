"""Tests for main_api/device_farm_endpoints.py.

The Lambda's runtime SDK (botocore 1.40.4) drops
``remoteAccessSession.endpoints`` from Device Farm responses because its model
predates the field. These tests pin three things:

1. the helper restores the field from the raw body when the parsed result lacks it;
2. the hook fires on a real client for Device Farm responses. It is registered on
   an event prefix, and a prefix for another service registers fine and never
   fires, so this is checked through a real client rather than by name;
3. every Device Farm client in ``index.py`` goes through ``register``.

A developer machine usually has a newer botocore that parses the field natively,
so the client-level test removes it before the hook runs, reproducing what 1.40.4
does. Without that step the test would pass even with the hook deleted.

Run: python3 -m pytest modules/cms_ui/source/handlers/main_api/test_device_farm_endpoints.py -v
"""
from __future__ import annotations

import json
import os
import re
import sys

import botocore.session
from botocore.awsrequest import AWSResponse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import device_farm_endpoints  # noqa: E402
from device_farm_endpoints import restore_remote_access_endpoints  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SESSION_ARN = 'arn:aws:devicefarm:us-west-2:123456789012:session:p/s/00000'
DRIVER_URL = 'https://devicefarm-interactive.example/remote-endpoint/placeholder'
VIEW_URL = 'wss://devicefarm-interactive.example/view/placeholder'


class _Resp:
    def __init__(self, content):
        self.content = content


def _raw_session(endpoints=None, status='RUNNING'):
    session = {'arn': SESSION_ARN, 'status': status}
    if endpoints is not None:
        session['endpoints'] = endpoints
    return json.dumps({'remoteAccessSession': session}).encode()


# ── helper behaviour ──────────────────────────────────────────────────────────

def test_restores_endpoints_dropped_by_old_sdk():
    parsed = {'remoteAccessSession': {'arn': SESSION_ARN, 'status': 'RUNNING'}}
    body = _raw_session({'remoteDriverEndpoint': DRIVER_URL, 'interactiveEndpoint': VIEW_URL})

    restore_remote_access_endpoints(http_response=_Resp(body), parsed=parsed)

    assert parsed['remoteAccessSession']['endpoints'] == {
        'remoteDriverEndpoint': DRIVER_URL,
        'interactiveEndpoint': VIEW_URL,
    }


def test_keeps_endpoints_the_sdk_already_parsed():
    parsed = {'remoteAccessSession': {'endpoints': {'remoteDriverEndpoint': 'https://parsed'}}}
    body = _raw_session({'remoteDriverEndpoint': 'https://raw'})

    restore_remote_access_endpoints(http_response=_Resp(body), parsed=parsed)

    assert parsed['remoteAccessSession']['endpoints'] == {'remoteDriverEndpoint': 'https://parsed'}


def test_copies_only_known_string_endpoint_keys():
    parsed = {'remoteAccessSession': {}}
    body = _raw_session({'remoteDriverEndpoint': DRIVER_URL, 'interactiveEndpoint': 7, 'other': 'x'})

    restore_remote_access_endpoints(http_response=_Resp(body), parsed=parsed)

    assert parsed['remoteAccessSession']['endpoints'] == {'remoteDriverEndpoint': DRIVER_URL}


def test_leaves_response_alone_when_nothing_to_restore():
    cases = [
        (_Resp(_raw_session(None)), {'remoteAccessSession': {}}),               # PENDING: no endpoints yet
        (_Resp(b'not json'), {'remoteAccessSession': {}}),
        (_Resp(b''), {'remoteAccessSession': {}}),
        (None, {'remoteAccessSession': {}}),
        (_Resp(b'{"project": {}}'), {'project': {}}),                            # other operations
    ]
    for http_response, parsed in cases:
        before = json.dumps(parsed, sort_keys=True)
        restore_remote_access_endpoints(http_response=http_response, parsed=parsed)
        assert json.dumps(parsed, sort_keys=True) == before


# ── wiring through a real client ──────────────────────────────────────────────

class _RawStream:
    def __init__(self, body):
        self._body = body

    def stream(self, **_kwargs):
        yield self._body


def _client_returning(body):
    # botocore directly, not boto3: several sibling test modules replace
    # `boto3` in sys.modules with a stub at import time. The client and its
    # event system are the same objects boto3 would hand back.
    client = botocore.session.get_session().create_client(
        'devicefarm',
        region_name='us-west-2',
        aws_access_key_id='testing',
        aws_secret_access_key='testing',
    )

    def _fake_send(request, **_kwargs):
        return AWSResponse(request.url, 200, {'x-amzn-requestid': 'test'}, _RawStream(body))

    def _drop_like_botocore_1_40_4(parsed=None, **_kwargs):
        # The most specific handler runs first, before the prefix-registered hook.
        (parsed or {}).get('remoteAccessSession', {}).pop('endpoints', None)

    client.meta.events.register('before-send', _fake_send)
    client.meta.events.register(
        'after-call.device-farm.GetRemoteAccessSession', _drop_like_botocore_1_40_4)
    return client


def test_registered_client_returns_endpoint_the_sdk_dropped():
    body = _raw_session({'remoteDriverEndpoint': DRIVER_URL})
    client = device_farm_endpoints.register(_client_returning(body))

    session = client.get_remote_access_session(arn=SESSION_ARN)['remoteAccessSession']

    assert session['status'] == 'RUNNING'
    assert session['endpoints']['remoteDriverEndpoint'] == DRIVER_URL


def test_unregistered_client_loses_endpoint_on_old_sdk():
    # Control: proves the simulation reproduces the defect, so the test above
    # would fail without the hook.
    body = _raw_session({'remoteDriverEndpoint': DRIVER_URL})
    client = _client_returning(body)

    session = client.get_remote_access_session(arn=SESSION_ARN)['remoteAccessSession']

    assert 'endpoints' not in session


# ── every Device Farm client in index.py is registered ────────────────────────

def test_every_index_devicefarm_client_is_registered():
    with open(os.path.join(HERE, 'index.py'), encoding='utf-8') as f:
        src = f.read()
    creations = re.findall(r"[^\n]*boto3\.client\(\s*['\"]devicefarm['\"][^\n]*", src)
    assert creations, 'expected at least one Device Farm client in index.py'
    for line in creations:
        assert 'device_farm_endpoints.register(' in line, line.strip()



# ── server-side endpoint resolution (the /appium proxy fix) ───────────────────
#
# The browser used to hold the WebDriver URL, which carries credentials signed
# as the Lambda role, and /appium fetched whatever URL the browser sent. Now the
# browser names a session ARN and the Lambda resolves the endpoint itself.

import pytest  # noqa: E402

from device_farm_endpoints import (  # noqa: E402
    EndpointUnavailable,
    resolve_remote_driver_endpoint,
    validate_session_arn,
    validate_wd_request,
)

PROJECT = 'arn:aws:devicefarm:us-west-2:123456789012:project:PROJ-1'
SESSION = 'arn:aws:devicefarm:us-west-2:123456789012:session:PROJ-1/RUN-1/00000'


class _FakeDf:
    def __init__(self, status='RUNNING', endpoint=DRIVER_URL):
        self.status, self.endpoint, self.calls = status, endpoint, 0

    def get_remote_access_session(self, arn):
        self.calls += 1
        session = {'arn': arn, 'status': self.status}
        if self.endpoint:
            session['endpoints'] = {'remoteDriverEndpoint': self.endpoint}
        return {'remoteAccessSession': session}


def test_accepts_only_sessions_of_the_configured_project():
    assert validate_session_arn(SESSION, PROJECT) == SESSION
    for bad in (SESSION.replace('PROJ-1', 'OTHER'), SESSION.replace('123456789012', '987654321098'),
                PROJECT, 'https://evil.example/x', '', None, 'x' * 300):
        with pytest.raises(ValueError):
            validate_session_arn(bad, PROJECT)
    with pytest.raises(ValueError):
        validate_session_arn(SESSION, '')


@pytest.mark.parametrize('path,method', [
    ('/status', 'GET'), ('/session', 'POST'), ('/session/SID-1/screenshot', 'GET'),
    ('/session/SID-1/actions', 'post'), ('/session/SID-1/appium/settings', 'POST'),
    ('/session/SID-1/window/rect', 'GET'), ('/session/SID-1/element/E1.2/click', 'POST'),
    ('/session/SID-1', 'DELETE'),
])
def test_allows_the_webdriver_calls_the_viewer_makes(path, method):
    assert validate_wd_request(path, method) == (path, method.upper())


@pytest.mark.parametrize('path,method', [
    ('https://evil.example/x', 'GET'), ('//evil.example/x', 'GET'), ('/session/../../x', 'GET'),
    ('/session/./x', 'GET'), ('/session?x=1', 'GET'), ('/other', 'GET'), ('', 'GET'), (None, 'GET'),
    ('/status', 'PUT'), ('/status', None),
])
def test_rejects_other_paths_and_methods(path, method):
    with pytest.raises(ValueError):
        validate_wd_request(path, method)


def test_resolves_and_caches_the_endpoint():
    df, cache, clock = _FakeDf(), {}, [0.0]
    now = lambda: clock[0]  # noqa: E731
    assert resolve_remote_driver_endpoint(lambda: df, SESSION, now=now, cache=cache) == DRIVER_URL
    assert resolve_remote_driver_endpoint(lambda: df, SESSION, now=now, cache=cache) == DRIVER_URL
    assert df.calls == 1  # the second call came from the cache
    clock[0] = 10_000.0
    resolve_remote_driver_endpoint(lambda: df, SESSION, now=now, cache=cache)
    assert df.calls == 2  # expired entries are looked up again


@pytest.mark.parametrize('status,endpoint', [('PENDING', ''), ('RUNNING', ''), ('COMPLETED', DRIVER_URL)])
def test_refuses_sessions_without_a_live_endpoint(status, endpoint):
    cache = {SESSION: ('https://stale.example/ep', -1.0)}
    with pytest.raises(EndpointUnavailable):
        resolve_remote_driver_endpoint(lambda: _FakeDf(status, endpoint), SESSION, cache=cache)
    assert SESSION not in cache


def _index_block(start_marker, end_marker):
    with open(os.path.join(HERE, 'index.py'), encoding='utf-8') as f:
        src = f.read()
    start = src.index(start_marker)
    return src[start:src.index(end_marker, start)]


def test_appium_proxy_resolves_the_endpoint_instead_of_trusting_the_request():
    block = _index_block("if path == '/api/v1/device-farm/appium'", '# ── End Device Farm Appium proxy')
    assert 'validate_session_arn(' in block
    assert 'validate_wd_request(' in block
    assert 'resolve_remote_driver_endpoint(' in block
    assert not re.search(r"req_body\.get\(\s*['\"]endpoint", block)


def test_no_session_route_returns_the_webdriver_url():
    block = _index_block("if path == '/api/v1/device-farm/session' and method in", '# ── End Device Farm ──')
    assert not re.search(r"['\"]remoteDriverEndpoint['\"]\s*:", block)
    assert block.count('validate_session_arn(') >= 2  # GET and DELETE
