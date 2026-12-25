"""Sign the demo driver into the iOS app on a Device Farm session, server-side.

The viewer used to receive the demo password in the session-create response and
type it from the browser. This module does the sign-in inside the Lambda
instead, so the password goes from Secrets Manager to the device and never
reaches the browser. The caller is a platform-admin who is already signed in
to CMS; this signs the *app* in as the demo driver.

The WebDriver endpoint is looked up from Device Farm by session ARN, never
taken from the request, and the session ARN must belong to the configured
project. The endpoint URL and the password must never be logged.

See issues/2026-09-29-device-farm-viewer-endpoint-never-returned/.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request

from device_farm_endpoints import validate_session_arn

DEMO_DRIVER_EMAIL = 'meridian.driver@example.com'

_ELEMENT_KEYS = ('element-6066-11e4-a52e-4f735466cecf', 'ELEMENT')
_WD_SESSION_ID = re.compile(r'^[A-Za-z0-9-]{8,64}$')
# `accessibility id` matches the element's name, which SwiftUI sets from the
# button's text. A `type == "XCUIElementTypeButton" AND label == ...` predicate
# found nothing on the staging iPhone although the page source listed
# Button name='Sign In' label='Sign In', so the predicate is only a fallback.
_SIGN_IN_LABEL = 'Sign In'
_SIGN_IN_PREDICATE = 'label == "Sign In" OR name == "Sign In"'


def validate_request(body, project_arn):
    """Return (session_arn, wd_session_id) or raise ValueError with a safe message.

    The session must belong to `project_arn` (see
    ``device_farm_endpoints.validate_session_arn``).
    """
    if not isinstance(body, dict):
        raise ValueError('body must be a JSON object')
    session_arn = body.get('sessionArn')
    wd_session_id = body.get('wdSessionId')
    if not isinstance(session_arn, str) or not isinstance(wd_session_id, str):
        raise ValueError('sessionArn and wdSessionId are required')
    validate_session_arn(session_arn, project_arn)
    if not _WD_SESSION_ID.match(wd_session_id):
        raise ValueError('wdSessionId is malformed')
    return session_arn, wd_session_id


def make_webdriver(endpoint, timeout_s=10.0):
    """Return ``wd(method, path, body=None) -> (status, parsed_json)`` bound to `endpoint`."""
    base = endpoint.rstrip('/')

    def wd(method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {'Content-Type': 'application/json'} if data is not None else {}
        req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw, status = resp.read(), resp.status
        except urllib.error.HTTPError as err:
            raw, status = err.read(), err.code
        try:
            return status, json.loads(raw or b'{}')
        except ValueError:
            return status, {}

    return wd


def _element_id(parsed):
    value = parsed.get('value') if isinstance(parsed, dict) else None
    if isinstance(value, dict):
        for key in _ELEMENT_KEYS:
            if isinstance(value.get(key), str):
                return value[key]
    return None


def _find(wd, sid, using, value):
    status, parsed = wd('POST', f'/session/{sid}/element', {'using': using, 'value': value})
    return _element_id(parsed) if status == 200 else None


def _error_message(parsed):
    value = parsed.get('value') if isinstance(parsed, dict) else None
    if isinstance(value, dict):
        return str(value.get('message') or value.get('error') or '')
    return ''


def _alert_text(wd, sid):
    status, parsed = wd('GET', f'/session/{sid}/alert/text')
    if status == 200 and isinstance(parsed.get('value'), str):
        return parsed['value']
    return None


def sign_in(wd, sid, email, password, budget_s=22.0, poll_s=1.0,
            sleep=time.sleep, now=time.monotonic):
    """Fill the app's sign-in form and submit it.

    Returns a dict with ``result`` in {'signed_in', 'not_on_sign_in', 'failed',
    'timeout'} and a ``detail`` string safe to show to the caller: the password
    is scrubbed from every message. `budget_s` keeps the call inside API
    Gateway's 29 s integration limit.
    """
    deadline = now() + budget_s

    def done(result, detail=''):
        if password:
            detail = detail.replace(password, '***')
        return {'result': result, 'detail': detail[:300]}

    # The app can still be drawing its first screen right after launch, so give
    # the form a few seconds to appear before concluding it isn't there.
    appear_by = min(deadline, now() + 6.0)
    secure = _find(wd, sid, 'class name', 'XCUIElementTypeSecureTextField')
    while not secure and now() < appear_by:
        sleep(poll_s)
        secure = _find(wd, sid, 'class name', 'XCUIElementTypeSecureTextField')
    if not secure:
        return done('not_on_sign_in', 'no password field on screen; the app may already be signed in')

    email_el = _find(wd, sid, 'class name', 'XCUIElementTypeTextField')
    if email_el:
        _, current = wd('GET', f'/session/{sid}/element/{email_el}/attribute/value')
        if current.get('value') != email:
            wd('POST', f'/session/{sid}/element/{email_el}/clear', {})
            status, parsed = wd('POST', f'/session/{sid}/element/{email_el}/value', {'text': email})
            if status != 200:
                return done('failed', f'could not enter the email: {_error_message(parsed)}')

    status, parsed = wd('POST', f'/session/{sid}/element/{secure}/value', {'text': password})
    if status != 200:
        return done('failed', f'could not enter the password: {_error_message(parsed)}')

    button = (_find(wd, sid, 'accessibility id', _SIGN_IN_LABEL)
              or _find(wd, sid, 'predicate string', _SIGN_IN_PREDICATE))
    if not button:
        return done('failed', 'Sign In button not found')
    status, parsed = wd('POST', f'/session/{sid}/element/{button}/click', {})
    if status != 200:
        return done('failed', f'could not tap Sign In: {_error_message(parsed)}')

    # Check the form first: after a successful sign-in the app can raise a
    # system permission prompt (microphone), which is an alert but not a
    # failure. An alert only means failure while the form is still there.
    while now() < deadline:
        sleep(poll_s)
        if not _find(wd, sid, 'class name', 'XCUIElementTypeSecureTextField'):
            return done('signed_in')
        alert = _alert_text(wd, sid)
        if alert:
            return done('failed', f'the app said: {alert}')
    return done('timeout', 'still on the sign-in screen')
