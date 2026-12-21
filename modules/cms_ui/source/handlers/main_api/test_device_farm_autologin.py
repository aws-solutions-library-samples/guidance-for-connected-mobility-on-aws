"""Tests for main_api/device_farm_autologin.py and its wiring in index.py.

The properties that matter:
- the demo password reaches the device and never the caller: not in the
  session-create response, and scrubbed from every ``detail`` string;
- the WebDriver endpoint comes from Device Farm, and the request can only name
  a session of the configured project;
- the sign-in sequence fills the form, taps Sign In and reports what happened.

Run: python3 -m pytest modules/cms_ui/source/handlers/main_api/test_device_farm_autologin.py -v
"""
from __future__ import annotations

import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from device_farm_autologin import sign_in, validate_request  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = 'arn:aws:devicefarm:us-west-2:123456789012:project:PROJ-1'
SESSION = 'arn:aws:devicefarm:us-west-2:123456789012:session:PROJ-1/RUN-1/00000'
EMAIL = 'meridian.driver@example.com'
PASSWORD = 'Demo-Pass-0000'


class FakeApp:
    """A sign-in screen driven through the WebDriver calls sign_in makes."""

    def __init__(self, email_value=EMAIL, alert=None, signs_in=True, form_appears_after=0,
                 value_error_for=None):
        self.email_value = email_value
        self.password_value = ''
        self.alert = alert
        self.signs_in = signs_in
        self.signed_in = False
        self.form_appears_after = form_appears_after  # finds before the form is drawn
        self.value_error_for = value_error_for
        self.calls = []

    def _el(self, eid):
        return 200, {'value': {'element-6066-11e4-a52e-4f735466cecf': eid}}

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path.endswith('/element') and method == 'POST':
            if self.form_appears_after > 0:
                self.form_appears_after -= 1
                return 404, {'value': {'error': 'no such element'}}
            if self.signed_in:
                return 404, {'value': {'error': 'no such element'}}
            if body['value'] == 'XCUIElementTypeSecureTextField':
                return self._el('PW')
            if body['value'] == 'XCUIElementTypeTextField':
                return self._el('EM')
            if body['using'] == 'accessibility id' and body['value'] == 'Sign In':
                return self._el('BTN')
            return 404, {'value': {'error': 'no such element'}}
        if path.endswith('/element/EM/attribute/value'):
            return 200, {'value': self.email_value}
        if path.endswith('/element/EM/clear'):
            self.email_value = ''
            return 200, {'value': None}
        if path.endswith('/value') and method == 'POST':
            target = 'EM' if '/element/EM/' in path else 'PW'
            if self.value_error_for == target:
                return 500, {'value': {'error': 'unknown error',
                                       'message': f"Failed to type '{body['text']}'"}}
            if target == 'EM':
                self.email_value = body['text']
            else:
                self.password_value = body['text']
            return 200, {'value': None}
        if path.endswith('/element/BTN/click'):
            if self.signs_in and self.password_value == PASSWORD and self.email_value == EMAIL:
                self.signed_in = True
            return 200, {'value': None}
        if path.endswith('/alert/text'):
            if self.alert:
                return 200, {'value': self.alert}
            return 404, {'value': {'error': 'no such alert'}}
        return 404, {'value': {'error': f'unexpected {method} {path}'}}


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _run(app, **kw):
    clock = Clock()
    return sign_in(app, 'SID-12345678', EMAIL, PASSWORD, sleep=clock.sleep, now=clock.now, **kw)


# ── sign-in sequence ──────────────────────────────────────────────────────────

def test_fills_password_taps_sign_in_and_reports_signed_in():
    app = FakeApp()
    result = _run(app)
    assert result == {'result': 'signed_in', 'detail': ''}
    assert app.password_value == PASSWORD
    assert ('POST', '/session/SID-12345678/element/BTN/click', {}) in app.calls


def test_replaces_a_wrong_prefilled_email():
    app = FakeApp(email_value='someone.else@example.com')
    assert _run(app)['result'] == 'signed_in'
    assert app.email_value == EMAIL


def test_waits_for_the_form_to_appear_after_launch():
    app = FakeApp(form_appears_after=3)
    assert _run(app)['result'] == 'signed_in'


def test_reports_not_on_sign_in_when_there_is_no_password_field():
    app = FakeApp()
    app.signed_in = True  # already past the sign-in screen
    result = _run(app)
    assert result['result'] == 'not_on_sign_in'
    assert not any(p.endswith('/value') for _, p, _ in app.calls)


def test_reports_the_apps_error_alert():
    app = FakeApp(signs_in=False, alert='Incorrect email or password.')
    result = _run(app)
    assert result == {'result': 'failed', 'detail': 'the app said: Incorrect email or password.'}


def test_permission_prompt_after_sign_in_is_not_a_failure():
    # Seen live on 2026-09-29: the app asks for the microphone right after a
    # successful sign-in, and the prompt is an alert.
    app = FakeApp(alert='"Meridian" Would Like to Access the Microphone')
    assert _run(app)['result'] == 'signed_in'


def test_times_out_inside_the_budget():
    app = FakeApp(signs_in=False)
    result = _run(app, budget_s=5.0)
    assert result['result'] == 'timeout'


# ── the password never comes back ─────────────────────────────────────────────

def test_password_is_scrubbed_from_error_details():
    app = FakeApp(value_error_for='PW')
    result = _run(app)
    assert result['result'] == 'failed'
    assert PASSWORD not in result['detail']
    assert '***' in result['detail']


def test_password_is_scrubbed_from_alert_text():
    app = FakeApp(signs_in=False, alert=f'Password {PASSWORD} rejected')
    result = _run(app)
    assert PASSWORD not in result['detail']


def test_session_create_response_carries_no_credentials():
    with open(os.path.join(HERE, 'index.py'), encoding='utf-8') as f:
        src = f.read()
    start = src.index("if path == '/api/v1/device-farm/session' and method in")
    end = src.index('# ── End Device Farm ──', start)
    block = src[start:end]
    assert 'autoLoginPassword' not in block
    assert 'autoLoginEmail' not in block
    assert 'get_secret_value' not in block


# ── request validation ────────────────────────────────────────────────────────

def test_accepts_a_session_of_the_configured_project():
    assert validate_request({'sessionArn': SESSION, 'wdSessionId': 'SID-12345678'}, PROJECT) == (
        SESSION, 'SID-12345678')


@pytest.mark.parametrize('body', [
    {'sessionArn': SESSION.replace('PROJ-1', 'OTHER'), 'wdSessionId': 'SID-12345678'},
    {'sessionArn': SESSION.replace('123456789012', '987654321098'), 'wdSessionId': 'SID-12345678'},
    {'sessionArn': PROJECT, 'wdSessionId': 'SID-12345678'},
    {'sessionArn': SESSION, 'wdSessionId': 'SID/../../x'},
    {'sessionArn': SESSION, 'wdSessionId': 'short'},
    {'sessionArn': SESSION},
    {'wdSessionId': 'SID-12345678'},
    'not-an-object',
])
def test_rejects_requests_outside_the_project_or_malformed(body):
    with pytest.raises(ValueError):
        validate_request(body, PROJECT)


def test_rejects_everything_when_no_project_is_configured():
    with pytest.raises(ValueError):
        validate_request({'sessionArn': SESSION, 'wdSessionId': 'SID-12345678'}, '')


def test_autologin_route_looks_up_the_endpoint_instead_of_trusting_the_request():
    with open(os.path.join(HERE, 'index.py'), encoding='utf-8') as f:
        src = f.read()
    start = src.index("if path == '/api/v1/device-farm/autologin'")
    end = src.index('# ── End Device Farm autologin', start)
    block = src[start:end]
    assert 'validate_request(' in block
    assert 'resolve_remote_driver_endpoint(' in block
    assert not re.search(r"_al_body\.get\(\s*['\"]endpoint", block)
