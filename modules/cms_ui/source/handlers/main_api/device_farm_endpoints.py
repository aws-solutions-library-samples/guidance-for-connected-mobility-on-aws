"""Restore Device Farm's ``remoteAccessSession.endpoints`` when the SDK drops it.

The main API Lambda runs on the ``python3.9`` runtime and uses the SDK bundled
with it, which is botocore 1.40.4. Device Farm added the
``RemoteAccessSession.endpoints`` member (holding ``remoteDriverEndpoint`` and
``interactiveEndpoint``) in botocore 1.40.75. botocore's parser only extracts
members its model knows about, so on 1.40.4 the field is silently discarded
and ``get_remote_access_session`` never returns the WebDriver URL the iOS
viewer needs. See
``issues/2026-09-29-device-farm-viewer-endpoint-never-returned/``.

``register(client)`` adds an ``after-call`` hook that reads the raw JSON body
of every Device Farm response and copies ``endpoints`` back onto the parsed
``remoteAccessSession``. On an SDK that already parses the field, the hook
leaves the parsed value alone.

The endpoint URLs carry embedded credentials: never log them.
"""
from __future__ import annotations

import json
import re
import time

# botocore emits ``after-call.<hyphenized service id>.<Operation>``; Device
# Farm's service id is "Device Farm", so the canonical prefix is
# ``device-farm``. (botocore's EventAliaser also maps the ``devicefarm``
# spelling onto it.) Registering the prefix covers every Device Farm operation
# that returns a ``remoteAccessSession``.
EVENT_NAME = 'after-call.device-farm'

_ENDPOINT_KEYS = ('remoteDriverEndpoint', 'interactiveEndpoint')


def restore_remote_access_endpoints(http_response=None, parsed=None, **_kwargs):
    """botocore ``after-call`` handler; mutates ``parsed`` in place."""
    if not isinstance(parsed, dict):
        return
    session = parsed.get('remoteAccessSession')
    if not isinstance(session, dict) or session.get('endpoints'):
        return
    content = getattr(http_response, 'content', None)
    if not content:
        return
    try:
        raw = json.loads(content)
    except (TypeError, ValueError):
        return
    raw_session = raw.get('remoteAccessSession') if isinstance(raw, dict) else None
    raw_endpoints = raw_session.get('endpoints') if isinstance(raw_session, dict) else None
    if not isinstance(raw_endpoints, dict):
        return
    restored = {
        key: raw_endpoints[key]
        for key in _ENDPOINT_KEYS
        if isinstance(raw_endpoints.get(key), str)
    }
    if restored:
        session['endpoints'] = restored


def register(client):
    """Attach the restore hook to a boto3 Device Farm client and return it."""
    client.meta.events.register(EVENT_NAME, restore_remote_access_endpoints)
    return client



# ── Server-side endpoint resolution ───────────────────────────────────────────
#
# The WebDriver endpoint URL carries credentials signed as the Lambda role, so
# it never goes to the browser. The browser names a session ARN; the Lambda
# checks the ARN belongs to the configured project, looks the endpoint up from
# Device Farm, and makes the WebDriver call itself. That also means the /appium
# proxy can only reach this project's Device Farm sessions, not an arbitrary URL.

# WebDriver paths the viewer and the sign-in use: /status, /session and
# /session/<id>/... Segments may not start with '.', which rules out '.' and '..'.
_WD_PATH = re.compile(r'^/(status|session(/[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}){0,6})$')
_WD_METHODS = ('GET', 'POST', 'DELETE')
_SESSION_ARN_MAX = 256
# The endpoint is fixed for the life of a session; caching it keeps the ~3
# screenshot calls a second from each costing a Device Farm API call.
ENDPOINT_CACHE_TTL_S = 300.0
_endpoint_cache = {}


class EndpointUnavailable(Exception):
    """The session has no WebDriver endpoint: not RUNNING yet, or already ended."""

    def __init__(self, status):
        super().__init__(f'session is {status or "unknown"}, not RUNNING')
        self.status = status


def validate_session_arn(session_arn, project_arn):
    """Return `session_arn` if it is a session of `project_arn`, else raise ValueError.

    Device Farm session ARNs are the project ARN with ``:project:`` replaced by
    ``:session:``, followed by ``/<run>/<n>``.
    """
    if ':project:' not in (project_arn or ''):
        raise ValueError('Device Farm project not configured')
    if not isinstance(session_arn, str) or len(session_arn) > _SESSION_ARN_MAX:
        raise ValueError('sessionArn is required')
    prefix = project_arn.replace(':project:', ':session:', 1) + '/'
    if not session_arn.startswith(prefix):
        raise ValueError('sessionArn is not a session of this project')
    return session_arn


def validate_wd_request(path, method):
    """Return (path, METHOD) for an allowed WebDriver call, else raise ValueError."""
    if not isinstance(path, str) or not _WD_PATH.match(path):
        raise ValueError('path is not an allowed WebDriver path')
    method = (method or 'GET').upper() if isinstance(method, str) else ''
    if method not in _WD_METHODS:
        raise ValueError('method is not allowed')
    return path, method


def resolve_remote_driver_endpoint(client_factory, session_arn, now=time.monotonic,
                                   cache=_endpoint_cache):
    """Return the session's WebDriver endpoint, from cache or Device Farm.

    `client_factory()` returns a registered Device Farm client; it is only
    called on a cache miss. Raises EndpointUnavailable if the session is not
    RUNNING or has no endpoint yet.
    """
    hit = cache.get(session_arn)
    if hit and hit[1] > now():
        return hit[0]
    session = client_factory().get_remote_access_session(arn=session_arn)['remoteAccessSession']
    endpoint = (session.get('endpoints') or {}).get('remoteDriverEndpoint') or ''
    if session.get('status') != 'RUNNING' or not endpoint:
        cache.pop(session_arn, None)
        raise EndpointUnavailable(session.get('status'))
    cache[session_arn] = (endpoint, now() + ENDPOINT_CACHE_TTL_S)
    return endpoint


def forget_endpoint(session_arn, cache=_endpoint_cache):
    """Drop a cached endpoint, e.g. when the session is stopped."""
    cache.pop(session_arn, None)
