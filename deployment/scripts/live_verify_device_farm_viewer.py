#!/usr/bin/env python3
"""Live check for the Device Farm iOS viewer routes in the main API Lambda.

Starts a real Device Farm remote-access session through the deployed Lambda,
polls it the way DeviceFarmViewer.tsx does, and reports whether the session
reaches RUNNING with ``driverReady`` (and fails if any response carries the
WebDriver URL, which must stay server-side). With ``--appium`` it also opens an
Appium session through the ``/appium`` proxy, naming the session ARN, and
times it, because API Gateway cuts requests off at 29 s.

The Lambda is invoked directly with synthetic platform-admin claims. That
tests the Lambda and Device Farm, NOT the API Gateway authorizer or the 29 s
limit; the Appium timing is reported so you can judge the second one.

Costs device minutes. The Device Farm session is always stopped on exit.

Run:
    LIVE_TESTS=1 python3 deployment/scripts/live_verify_device_farm_viewer.py \\
        --function cms-staging-ui-FleetAPIFunction4040B319-aJP4EyBjQ1d4 \\
        [--appium] [--light] [--probe-signin] [--probe-autologin]

See issues/2026-09-29-device-farm-viewer-endpoint-never-returned/.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import struct
import sys
import time
import xml.etree.ElementTree as ET

import boto3

API_GATEWAY_LIMIT_S = 29
INSTALL_WAIT_S = 75  # matches DeviceFarmViewer.tsx
BUNDLE_ID = 'com.aws.meridianmotors.companion'


def _invoke(lam, function, method, path, query=None, body=None):
    event = {
        'path': path,
        'httpMethod': method,
        'headers': {},
        'queryStringParameters': query,
        'body': json.dumps(body) if body is not None else None,
        'requestContext': {'authorizer': {'claims': {
            'cognito:groups': 'platform-admin',
            'email': 'live-verify@example.com',
        }}},
    }
    started = time.monotonic()
    resp = lam.invoke(FunctionName=function, Payload=json.dumps(event).encode())
    elapsed = time.monotonic() - started
    payload = json.loads(resp['Payload'].read())
    if resp.get('FunctionError'):
        raise RuntimeError(f'Lambda error on {method} {path}: {str(payload)[:300]}')
    status = payload.get('statusCode')
    raw = payload.get('body') or ''
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        parsed = {'_raw': raw[:200]}
    return status, parsed, elapsed


def _wd(lam, function, session_arn, path, method='GET', body=None):
    """One WebDriver call through the Lambda's /appium proxy."""
    req = {'sessionArn': session_arn, 'path': path, 'method': method}
    if body is not None:
        req['body'] = body
    return _invoke(lam, function, 'POST', '/api/v1/device-farm/appium', body=req)


def _tap(lam, function, session_arn, sid, x, y):
    """The same W3C tap the viewer sends."""
    return _wd(lam, function, session_arn, f'/session/{sid}/actions', 'POST', {'actions': [{
        'type': 'pointer', 'id': 'finger1', 'parameters': {'pointerType': 'touch'},
        'actions': [
            {'type': 'pointerMove', 'duration': 0, 'x': x, 'y': y},
            {'type': 'pointerDown', 'button': 0},
            {'type': 'pause', 'duration': 60},
            {'type': 'pointerUp', 'button': 0},
        ],
    }]})


def _save_screenshot(lam, function, session_arn, sid, path):
    _, shot, _ = _wd(lam, function, session_arn, f'/session/{sid}/screenshot')
    b64 = shot.get('value') or ''
    if b64:
        with open(path, 'wb') as f:
            f.write(base64.b64decode(b64))
        print(f'  saved {path}')


def _text_inputs(lam, function, session_arn, sid):
    """Text and secure-text fields from the page source, with rects in points."""
    _, src, _ = _wd(lam, function, session_arn, f'/session/{sid}/source')
    xml = src.get('value') or ''
    out = []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        print(f'  page source did not parse ({len(xml)} chars)')
        return out
    for el in root.iter():
        if el.tag in ('XCUIElementTypeTextField', 'XCUIElementTypeSecureTextField'):
            a = el.attrib
            out.append({
                'type': el.tag.replace('XCUIElementType', ''),
                'name': a.get('name'), 'value': a.get('value'),
                'x': int(a.get('x', 0)), 'y': int(a.get('y', 0)),
                'w': int(a.get('width', 0)), 'h': int(a.get('height', 0)),
                'enabled': a.get('enabled'), 'visible': a.get('visible'),
                'hittable': a.get('hittable'),
            })
    return out


def _probe_signin(lam, function, session_arn, sid):
    """Can a viewer tap focus the password field, and does a W3C key action type into it?"""
    print('sign-in probe:')
    _save_screenshot(lam, function, session_arn, sid, '/tmp/df-probe-before.png')
    fields = _text_inputs(lam, function, session_arn, sid)
    for f in fields:
        print(f'  field {f}')
    secure = next((f for f in fields if f['type'] == 'SecureTextField'), None)
    if not secure:
        print('  no SecureTextField in the page source')
        return
    cx, cy = secure['x'] + secure['w'] // 2, secure['y'] + secure['h'] // 2
    status, _, took = _tap(lam, function, session_arn, sid, cx, cy)
    print(f'  tap password field centre ({cx},{cy}) -> {status} in {took:.1f}s')
    time.sleep(1.5)
    _, kb, _ = _wd(lam, function, session_arn, f'/session/{sid}/appium/device/is_keyboard_shown')
    print(f'  keyboard shown: {kb.get("value")}')
    _, active, _ = _wd(lam, function, session_arn, f'/session/{sid}/element/active')
    val = active.get('value') or {}
    eid = val.get('ELEMENT') or val.get('element-6066-11e4-a52e-4f735466cecf')
    if eid:
        _, typ, _ = _wd(lam, function, session_arn, f'/session/{sid}/element/{eid}/attribute/type')
        print(f'  focused element type: {typ.get("value")}')
    else:
        print(f'  focused element: none ({json.dumps(val)[:200]})')
    keys = [a for ch in 'abc' for a in ({'type': 'keyDown', 'value': ch}, {'type': 'keyUp', 'value': ch})]
    status, typed, took = _wd(lam, function, session_arn, f'/session/{sid}/actions', 'POST',
                              {'actions': [{'type': 'key', 'id': 'keyboard', 'actions': keys}]})
    err = (typed.get('value') or {}).get('message') if isinstance(typed.get('value'), dict) else None
    print(f'  W3C key actions "abc" -> {status} in {took:.1f}s{f": {err[:300]}" if err else ""}')
    time.sleep(1)
    after = next((f for f in _text_inputs(lam, function, session_arn, sid) if f['type'] == 'SecureTextField'), None)
    print(f'  password field value after typing: {after and after["value"]!r}')
    _save_screenshot(lam, function, session_arn, sid, '/tmp/df-probe-after.png')


def main() -> int:
    if os.environ.get('LIVE_TESTS') != '1':
        print('refusing to run: set LIVE_TESTS=1 (this starts a billed Device Farm session)')
        return 2
    ap = argparse.ArgumentParser()
    ap.add_argument('--function', required=True)
    ap.add_argument('--region', default='us-west-2')
    ap.add_argument('--vehicle-id', default='MRDN0000000000015')
    ap.add_argument('--timeout', type=int, default=420, help='seconds to wait for driverReady')
    ap.add_argument('--appium', action='store_true', help='also open and time an Appium session')
    ap.add_argument('--probe-signin', action='store_true',
                    help='with --appium: tap the password field, report focus/keyboard, type test keys, '
                         'save before/after screenshots to /tmp')
    ap.add_argument('--probe-autologin', action='store_true',
                    help='with --appium: call POST /api/v1/device-farm/autologin and save '
                         '/tmp/df-autologin-after.png')
    ap.add_argument('--light', action='store_true',
                    help='with --appium: launch the app forced into light mode, as the viewer does')
    args = ap.parse_args()

    lam = boto3.client('lambda', region_name=args.region)
    t0 = time.monotonic()
    status, created, _ = _invoke(lam, args.function, 'POST', '/api/v1/device-farm/session',
                                 body={'vehicleId': args.vehicle_id})
    arn = created.get('sessionArn', '')
    print(f'POST session -> {status}, arn={"yes" if arn else "MISSING"}')
    if not arn:
        print(f'  error: {created.get("error")}')
        return 1

    result = 1
    try:
        ready, installed, first_running = False, False, None
        while time.monotonic() - t0 < args.timeout:
            time.sleep(5)
            query = {'arn': arn}
            if installed:
                query['installed'] = '1'
            status, polled, _ = _invoke(lam, args.function, 'GET', '/api/v1/device-farm/session', query)
            elapsed = round(time.monotonic() - t0)
            ds = polled.get('status')
            installed = installed or bool(polled.get('installed'))
            ready = bool(polled.get('driverReady'))
            if 'remoteDriverEndpoint' in polled:
                print('  FAIL: the session GET returned the WebDriver URL to the caller')
                return 1
            if ds == 'RUNNING' and first_running is None:
                first_running = elapsed
            print(f'  t+{elapsed:>3}s GET -> {status} status={ds} driverReady={ready}')
            if ds == 'RUNNING' and ready:
                break
            if ds in ('STOPPING', 'STOPPED', 'ERRORED', 'COMPLETED'):
                break

        if not ready:
            print(f'FAIL: session never became driverReady (first RUNNING at t+{first_running}s)')
            return 1
        print(f'PASS: session RUNNING with a WebDriver endpoint (URL kept server-side), '
              f'first RUNNING at t+{first_running}s')
        result = 0

        if args.appium:
            # /status needs no app, so an authorization problem on the endpoint
            # shows up here immediately rather than after the install wait.
            status, st, took = _invoke(lam, args.function, 'POST', '/api/v1/device-farm/appium', body={
                'sessionArn': arn, 'path': '/status', 'method': 'GET'})
            print(f'Appium GET /status -> {status} in {took:.1f}s')
            if status != 200:
                print(f'  error: {(st.get("value") or {}).get("message") or json.dumps(st)[:1000]}')
                return 1
            # The proxy must refuse anything that isn't one of this project's
            # sessions: a caller-supplied URL, or another project's session ARN.
            for label, bad in (
                ('caller-supplied URL', {'endpoint': 'https://example.com/x', 'path': '/status', 'method': 'GET'}),
                ('foreign session ARN', {'sessionArn': arn.replace(':session:', ':session:other-project-', 1),
                                         'path': '/status', 'method': 'GET'}),
                ('path traversal', {'sessionArn': arn, 'path': '/session/../../x', 'method': 'GET'}),
            ):
                status, _, _ = _invoke(lam, args.function, 'POST', '/api/v1/device-farm/appium', body=bad)
                print(f'  refuses {label}: {"yes" if status == 400 else f"NO (HTTP {status})"}')
                if status != 400:
                    return 1
            print(f'waiting {INSTALL_WAIT_S}s for the app install, as the viewer does')
            time.sleep(INSTALL_WAIT_S)
            caps = {
                'platformName': 'iOS',
                'appium:automationName': 'XCUITest',
                'appium:bundleId': BUNDLE_ID,
            }
            if args.light:
                # Same as DeviceFarmViewer.tsx: a `-key value` launch argument lands in
                # UserDefaults' argument domain, which the app's @AppStorage
                # ("appearancePreference") reads, forcing light mode for this launch.
                caps['appium:processArguments'] = {'args': ['-appearancePreference', 'light']}
            status, wd, took = _invoke(lam, args.function, 'POST', '/api/v1/device-farm/appium', body={
                'sessionArn': arn, 'path': '/session', 'method': 'POST',
                'body': {'capabilities': {'alwaysMatch': caps}},
            })
            sid = wd.get('sessionId') or (wd.get('value') or {}).get('sessionId') or ''
            print(f'Appium POST /session -> {status} in {took:.1f}s, sessionId={"yes" if sid else "no"}'
                  f'{"" if took < API_GATEWAY_LIMIT_S else f"  WARNING: over the {API_GATEWAY_LIMIT_S}s API Gateway limit"}')
            if not sid:
                print(f'  response: {json.dumps(wd)[:1000]}')
                return 1
            _, appearance, _ = _wd(lam, args.function, arn, f'/session/{sid}/execute/sync', 'POST',
                                   {'script': 'mobile: getAppearance', 'args': []})
            print(f'device system appearance: {json.dumps(appearance.get("value"))[:120]}')
            time.sleep(3)
            _save_screenshot(lam, args.function, arn, sid, '/tmp/df-launch.png')
            status, shot, took = _invoke(lam, args.function, 'POST', '/api/v1/device-farm/appium', body={
                'sessionArn': arn, 'path': f'/session/{sid}/screenshot', 'method': 'GET'})
            b64 = shot.get('value') or ''
            px_w = px_h = 0
            if b64:
                png = base64.b64decode(b64[:64] + '=' * (-len(b64[:64]) % 4))
                if png[:8] == b'\x89PNG\r\n\x1a\n':
                    px_w, px_h = struct.unpack('>II', png[16:24])
            print(f'Appium GET screenshot -> {status} in {took:.1f}s, {len(b64)} base64 chars, {px_w}x{px_h} px')

            # The viewer scales canvas clicks into screenshot pixels. XCUITest
            # actions take points, so compare the two coordinate spaces.
            status, rect, _ = _invoke(lam, args.function, 'POST', '/api/v1/device-farm/appium', body={
                'sessionArn': arn, 'path': f'/session/{sid}/window/rect', 'method': 'GET'})
            win = rect.get('value') or {}
            pt_w, pt_h = win.get('width', 0), win.get('height', 0)
            print(f'Appium GET window/rect -> {status}, {pt_w}x{pt_h} pt'
                  f'{f", screenshot/window scale {px_w / pt_w:.2f}" if pt_w else ""}')
            for label, (x, y) in (('pixel-space centre', (px_w // 2, px_h // 2)),
                                  ('point-space centre', (pt_w // 2, pt_h // 2))):
                status, tap, took = _invoke(lam, args.function, 'POST', '/api/v1/device-farm/appium', body={
                    'sessionArn': arn, 'path': f'/session/{sid}/actions', 'method': 'POST',
                    'body': {'actions': [{
                        'type': 'pointer', 'id': 'finger1', 'parameters': {'pointerType': 'touch'},
                        'actions': [
                            {'type': 'pointerMove', 'duration': 0, 'x': x, 'y': y},
                            {'type': 'pointerDown', 'button': 0},
                            {'type': 'pause', 'duration': 60},
                            {'type': 'pointerUp', 'button': 0},
                        ],
                    }]},
                })
                err = (tap.get('value') or {}).get('message') if isinstance(tap.get('value'), dict) else None
                print(f'  tap at {label} ({x},{y}) -> {status} in {took:.1f}s'
                      f'{f": {err[:300]}" if err else ""}')
            if args.probe_signin:
                _probe_signin(lam, args.function, arn, sid)
            if args.probe_autologin:
                status, al, took = _invoke(lam, args.function, 'POST', '/api/v1/device-farm/autologin',
                                           body={'sessionArn': arn, 'wdSessionId': sid})
                print(f'autologin -> {status} in {took:.1f}s: result={al.get("result")} '
                      f'detail={al.get("detail")!r} error={al.get("error")!r}'
                      f'{"" if took < API_GATEWAY_LIMIT_S else f"  WARNING: over the {API_GATEWAY_LIMIT_S}s API Gateway limit"}')
                if 'autoLoginPassword' in json.dumps(al) or 'password' in al:
                    print('  WARNING: response carries a password field')
                time.sleep(3)
                _save_screenshot(lam, args.function, arn, sid, '/tmp/df-autologin-after.png')
                _, src, _ = _wd(lam, args.function, arn, f'/session/{sid}/source')
                try:
                    for el in ET.fromstring(src.get('value') or '<x/>').iter():
                        a = el.attrib
                        if 'Sign' in (a.get('name') or '') + (a.get('label') or '') or el.tag.endswith('Button'):
                            print(f'  source: {el.tag.replace("XCUIElementType", "")} name={a.get("name")!r} '
                                  f'label={a.get("label")!r} enabled={a.get("enabled")} visible={a.get("visible")}')
                except ET.ParseError:
                    print('  page source did not parse')
                if al.get('result') != 'signed_in':
                    result = 1
            _invoke(lam, args.function, 'POST', '/api/v1/device-farm/appium', body={
                'sessionArn': arn, 'path': f'/session/{sid}', 'method': 'DELETE'})
        return result
    finally:
        status, _, _ = _invoke(lam, args.function, 'DELETE', '/api/v1/device-farm/session', {'arn': arn})
        print(f'DELETE session -> {status}')


if __name__ == '__main__':
    sys.exit(main())
