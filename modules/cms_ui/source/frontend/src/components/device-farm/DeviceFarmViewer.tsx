// DeviceFarmViewer — streams an iOS device screen via AWS Device Farm Remote Access.
//
// Architecture:
//   1. POST /api/v1/device-farm/session  → creates a session, returns sessionArn + status
//   2. Poll GET ?arn=...                 → waits for status=RUNNING and driverReady
//   3. POST /api/v1/device-farm/appium   → every WebDriver call (screenshots every
//                                           ~300 ms, taps, keys), naming the session ARN
//   4. POST /api/v1/device-farm/autologin → the Lambda signs the app in
//   5. DELETE /api/v1/device-farm/session?arn=...  on unmount
//
// The browser never sees the session's WebDriver URL: it carries credentials
// signed as the Lambda's role, so the Lambda looks it up from the session ARN
// and makes each WebDriver call itself.
//
// Device Farm is us-west-2 only and sessions cost device-minutes. Each open panel
// = one running session. The component stops the session when the panel closes.
//
// Per the POC findings (2026-09-25): ~3-4 fps, ~250-340 ms/frame, tap latency
// ~500-950 ms. Good enough for demo navigation; not suitable for voice.

import React, {
    useCallback,
    useEffect,
    useRef,
    useState,
} from 'react';
import {
    Alert,
    Box,
    Button,
    ProgressBar,
    SpaceBetween,
    StatusIndicator,
    TextContent,
} from '@cloudscape-design/components';
import { authFetch } from '@/utils/authFetch';
import { getApiEndpoint } from '@/config/api';

// ── Types ──────────────────────────────────────────────────────────────────────

type SessionStatus =
    | 'idle'
    | 'creating'
    | 'pending'     // session PENDING in Device Farm
    | 'installing'  // session RUNNING, waiting for IPA install to complete (~60-90s)
    | 'running'     // WebDriver endpoint live + app ready
    | 'error'
    | 'stopped';

interface Props {
    vehicleId: string;
    onClose: () => void;
    getAuthHeaders: () => Record<string, string>;
    autoStart?: boolean;  // if true, start session on mount (pre-warm before panel opens)
}

// ── Constants ─────────────────────────────────────────────────────────────────

// Appium WebDriver paths, relative to the session's WebDriver endpoint.
const WD = {
    status: '/status',
    session: '/session',
    screenshot: (sid: string) => `/session/${sid}/screenshot`,
    actions: (sid: string) => `/session/${sid}/actions`,
    settings: (sid: string) => `/session/${sid}/appium/settings`,
    windowRect: (sid: string) => `/session/${sid}/window/rect`,
};

// Polling interval for screenshots while running (ms).
const SCREENSHOT_INTERVAL_MS = 300;
// Polling interval for session-status while PENDING (ms).
const STATUS_POLL_INTERVAL_MS = 3000;
// Max seconds to wait for RUNNING before giving up.
const STARTUP_TIMEOUT_S = 480;  // 80s PENDING + 75s install wait + margin

// ── Keyboard forwarding ───────────────────────────────────────────────────────

// W3C WebDriver key values for the non-printable keys the viewer forwards.
const WD_KEYS: Record<string, string> = {
    Backspace: '\uE003',
    Tab: '\uE004',
    Enter: '\uE007',
    Escape: '\uE00C',
    Delete: '\uE017',
    ArrowLeft: '\uE012',
    ArrowUp: '\uE013',
    ArrowRight: '\uE014',
    ArrowDown: '\uE015',
};

/**
 * Map a browser keydown to the W3C key value to send to the device, or null
 * to leave the key to the browser. Shortcuts with Ctrl/Cmd/Alt stay with the
 * browser so copy, paste and tab switching keep working.
 */
export function keyEventToWdValue(
    e: { key: string; ctrlKey: boolean; metaKey: boolean; altKey: boolean },
): string | null {
    if (e.ctrlKey || e.metaKey || e.altKey) return null;
    if (Object.prototype.hasOwnProperty.call(WD_KEYS, e.key)) return WD_KEYS[e.key];
    return Array.from(e.key).length === 1 ? e.key : null;  // printable, incl. shifted and space
}

// ── Coordinate mapping ────────────────────────────────────────────────────────

export interface DeviceWindowSize { width: number; height: number }

/**
 * Map a click on the canvas to an XCUITest tap point.
 *
 * Screenshots arrive in device PIXELS (1178x2556 on the staging iPhone 16),
 * but W3C pointer actions on iOS take POINTS (393x852, a 3x scale). Scaling
 * the click to the screenshot's pixel size puts nearly every tap off-screen,
 * and XCUITest accepts an off-screen tap with HTTP 200 and does nothing.
 * The target size must come from GET /session/:id/window/rect, never from
 * the canvas's intrinsic size.
 */
export function canvasClickToDevicePoint(
    clientX: number,
    clientY: number,
    rect: { left: number; top: number; width: number; height: number },
    windowSize: DeviceWindowSize | null,
): { x: number; y: number } | null {
    if (!windowSize || windowSize.width <= 0 || windowSize.height <= 0) return null;
    if (rect.width <= 0 || rect.height <= 0) return null;
    const clamp = (v: number, max: number) => Math.min(Math.max(v, 0), max - 1);
    return {
        x: clamp(Math.round(((clientX - rect.left) / rect.width) * windowSize.width), windowSize.width),
        y: clamp(Math.round(((clientY - rect.top) / rect.height) * windowSize.height), windowSize.height),
    };
}

// ── Component ─────────────────────────────────────────────────────────────────

const DeviceFarmViewer: React.FC<Props> = ({ vehicleId, onClose, getAuthHeaders, autoStart = false }) => {
    const [status, setStatus] = useState<SessionStatus>('idle');
    const [errorMsg, setErrorMsg] = useState('');
    const [sessionArn, setSessionArn] = useState('');
    const [wdSessionId, setWdSessionId] = useState('');
    const [startedAt, setStartedAt] = useState(0);
    const startedAtRef = useRef(0);   // ref so interval closure always reads current value
    const ipaInstalledRef = useRef(false);  // guard: only trigger IPA install once per session
    const [elapsedS, setElapsedS] = useState(0);

    const canvasRef = useRef<HTMLCanvasElement>(null);
    const screenshotTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
    const statusTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
    const sessionArnRef = useRef('');
    const wdSessionIdRef = useRef('');
    const windowSizeRef = useRef<DeviceWindowSize | null>(null);  // device size in points
    // Keys typed while a send is in flight wait here, so order is preserved.
    const keyQueueRef = useRef<string[]>([]);
    const keySendingRef = useRef(false);
    const [keyboardFocused, setKeyboardFocused] = useState(false);
    const [signInNote, setSignInNote] = useState('');
    const isMountedRef = useRef(true);

    // ── Helpers ────────────────────────────────────────────────────────────────

    const apiBase = getApiEndpoint();

    const stopSession = useCallback(async (arn: string) => {
        if (!arn) return;
        try {
            await authFetch(
                `${apiBase}/api/v1/device-farm/session?arn=${encodeURIComponent(arn)}`,
                { method: 'DELETE', headers: getAuthHeaders() },
            );
        } catch (_) { /* best-effort */ }
    }, [apiBase, getAuthHeaders]);

    // ── Appium WebDriver helpers ───────────────────────────────────────────────
    // All WebDriver calls are proxied through our Lambda (/api/v1/device-farm/appium)
    // to avoid browser CORS issues with Device Farm's SigV4-embedded endpoint URLs.

    const wdCall = useCallback(async (
        sessionArn: string,
        wdPath: string,
        method: string = 'GET',
        body?: unknown,
    ) => {
        const r = await authFetch(`${apiBase}/api/v1/device-farm/appium`, {
            method: 'POST',
            headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
            body: JSON.stringify({ sessionArn, path: wdPath, method, body }),
        });
        return r.json();
    }, [apiBase, getAuthHeaders]);

    // Open an Appium session on the Device Farm session's WebDriver endpoint.
    const openAppiumSession = useCallback(async (sessionArn: string) => {
        // POST /session with the real bundle ID — proxied through Lambda.
        // The launch argument forces the app into light mode for this launch:
        // `-key value` lands in UserDefaults' argument domain, which the app's
        // @AppStorage("appearancePreference") reads. Dark mode is hard to read
        // in the stream, and the device's own setting is not ours to change.
        const resp = await wdCall(sessionArn, WD.session, 'POST', {
            capabilities: {
                alwaysMatch: {
                    platformName: 'iOS',
                    'appium:automationName': 'XCUITest',
                    'appium:bundleId': 'com.aws.meridianmotors.companion',
                    'appium:processArguments': { args: ['-appearancePreference', 'light'] },
                },
            },
        });
        const sid = resp?.sessionId ?? resp?.value?.sessionId ?? '';
        if (!sid) throw new Error(`Appium session create failed: ${JSON.stringify(resp).slice(0, 200)}`);

        // Disable idle-wait so taps feel snappy (best-effort, non-fatal).
        try {
            await wdCall(sessionArn, WD.settings(sid), 'POST',
                { settings: { waitForIdleTimeout: 0, animationCoolOffTimeout: 0 } });
        } catch (_) { /* non-fatal */ }

        return sid;
    }, [wdCall]);

    // Device size in points, which is what W3C pointer actions take on iOS.
    const fetchWindowSize = useCallback(async (sessionArn: string, sid: string): Promise<DeviceWindowSize | null> => {
        try {
            const resp = await wdCall(sessionArn, WD.windowRect(sid), 'GET');
            const width = Number(resp?.value?.width);
            const height = Number(resp?.value?.height);
            return width > 0 && height > 0 ? { width, height } : null;
        } catch (err) {
            console.warn('[DeviceFarm] window/rect failed:', err);
            return null;
        }
    }, [wdCall]);

    // ── Server-side sign-in ────────────────────────────────────────────────────
    // The Lambda signs the app in as the demo driver. The password stays in the
    // Lambda; the browser only learns the outcome.
    const requestAutoLogin = useCallback(async (sessionArn: string, sid: string) => {
        setSignInNote('Signing the app in as the demo driver…');
        try {
            const r = await authFetch(`${apiBase}/api/v1/device-farm/autologin`, {
                method: 'POST',
                headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
                body: JSON.stringify({ sessionArn, wdSessionId: sid }),
            });
            const data = await r.json().catch(() => ({}));
            if (!isMountedRef.current) return;
            if (!r.ok) {
                setSignInNote(`Automatic sign-in unavailable (${data.error ?? `HTTP ${r.status}`}). Sign in on the device.`);
            } else if (data.result === 'signed_in') {
                setSignInNote(`Signed in as ${data.email}.`);
            } else if (data.result === 'not_on_sign_in') {
                setSignInNote('');
            } else {
                setSignInNote(`Automatic sign-in didn't finish (${data.detail || data.result}). Sign in on the device.`);
            }
        } catch (err) {
            console.warn('[DeviceFarm] autologin failed:', err);
            if (isMountedRef.current) setSignInNote('Automatic sign-in failed. Sign in on the device.');
        }
    }, [apiBase, getAuthHeaders]);

    // ── Screenshot loop ────────────────────────────────────────────────────────

    const drawScreenshot = useCallback(async () => {
        const ep = sessionArnRef.current;  // WebDriver calls name the session
        const sid = wdSessionIdRef.current;
        if (!ep || !sid || !isMountedRef.current) return;
        try {
            const resp = await wdCall(ep, WD.screenshot(sid), 'GET');
            const b64 = resp?.value ?? '';
            if (!b64) return;
            const img = new Image();
            img.onload = () => {
                const canvas = canvasRef.current;
                if (!canvas) return;
                canvas.width = img.width;
                canvas.height = img.height;
                const ctx = canvas.getContext('2d');
                ctx?.drawImage(img, 0, 0);
            };
            img.src = `data:image/png;base64,${b64}`;
        } catch (_) { /* network blip; next frame will retry */ }
    }, [wdCall]);

    const startScreenshotLoop = useCallback(() => {
        if (screenshotTimerRef.current) clearInterval(screenshotTimerRef.current);
        screenshotTimerRef.current = setInterval(drawScreenshot, SCREENSHOT_INTERVAL_MS);
    }, [drawScreenshot]);

    // ── Tap forwarding ────────────────────────────────────────────────────────

    const handleCanvasPointerDown = useCallback(async (e: React.PointerEvent<HTMLCanvasElement>) => {
        const ep = sessionArnRef.current;  // WebDriver calls name the session
        const sid = wdSessionIdRef.current;
        const canvas = canvasRef.current;
        if (!ep || !sid || !canvas) return;
        // Read the click position before any await; the layout can move meanwhile.
        const { clientX, clientY } = e;
        const rect = canvas.getBoundingClientRect();
        canvas.focus();  // keystrokes go to the canvas, and from there to the device

        if (!windowSizeRef.current) {
            windowSizeRef.current = await fetchWindowSize(ep, sid);
        }
        const pt = canvasClickToDevicePoint(clientX, clientY, rect, windowSizeRef.current);
        if (!pt) {
            console.warn('[DeviceFarm] tap skipped: device window size unknown');
            return;
        }

        // W3C pointer action — a tap is a pointerDown + pointerUp sequence.
        try {
            const resp = await wdCall(ep, WD.actions(sid), 'POST', {
                actions: [{
                    type: 'pointer',
                    id: 'finger1',
                    parameters: { pointerType: 'touch' },
                    actions: [
                        { type: 'pointerMove', duration: 0, x: pt.x, y: pt.y },
                        { type: 'pointerDown', button: 0 },
                        { type: 'pause', duration: 60 },
                        { type: 'pointerUp', button: 0 },
                    ],
                }],
            });
            if (resp?.value?.error) {
                console.warn('[DeviceFarm] tap rejected:', resp.value.error, resp.value.message);
            }
        } catch (err) {
            console.warn('[DeviceFarm] tap failed:', err);
        }
    }, [wdCall, fetchWindowSize]);

    // Send queued keys as W3C key actions to whatever is focused on the device.
    // One request at a time; keys typed meanwhile go out in the next batch.
    // Never log key values: this carries passwords.
    const flushKeys = useCallback(async () => {
        if (keySendingRef.current) return;
        keySendingRef.current = true;
        try {
            while (keyQueueRef.current.length > 0) {
                const ep = sessionArnRef.current;  // WebDriver calls name the session
                const sid = wdSessionIdRef.current;
                if (!ep || !sid) {
                    keyQueueRef.current = [];
                    break;
                }
                const batch = keyQueueRef.current.splice(0);
                try {
                    const resp = await wdCall(ep, WD.actions(sid), 'POST', {
                        actions: [{
                            type: 'key',
                            id: 'keyboard',
                            actions: batch.flatMap(value => [
                                { type: 'keyDown', value },
                                { type: 'keyUp', value },
                            ]),
                        }],
                    });
                    if (resp?.value?.error) {
                        console.warn('[DeviceFarm] keys rejected:', resp.value.error);
                    }
                } catch (err) {
                    console.warn('[DeviceFarm] keys failed:', err);
                }
            }
        } finally {
            keySendingRef.current = false;
        }
    }, [wdCall]);

    const queueKeys = useCallback((values: string[]) => {
        if (values.length === 0) return;
        keyQueueRef.current.push(...values);
        void flushKeys();
    }, [flushKeys]);

    const handleCanvasKeyDown = useCallback((e: React.KeyboardEvent<HTMLCanvasElement>) => {
        const value = keyEventToWdValue(e);
        if (value === null) return;
        e.preventDefault();  // keep Space/Tab/arrows from scrolling or moving focus
        queueKeys([value]);
    }, [queueKeys]);

    const handleCanvasPaste = useCallback((e: React.ClipboardEvent<HTMLCanvasElement>) => {
        const text = e.clipboardData?.getData('text') ?? '';
        if (!text) return;
        e.preventDefault();
        queueKeys(Array.from(text));
    }, [queueKeys]);

    // ── Session lifecycle ─────────────────────────────────────────────────────

    const startSession = useCallback(async () => {
        setStatus('creating');
        setErrorMsg('');
        const now = Date.now();
        setStartedAt(now);
        startedAtRef.current = now;
        ipaInstalledRef.current = false;

        try {
            const r = await authFetch(`${apiBase}/api/v1/device-farm/session`, {
                method: 'POST',
                headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
                body: JSON.stringify({ vehicleId }),
            });
            if (!r.ok) {
                const body = await r.json().catch(() => ({}));
                throw new Error(body.error ?? `HTTP ${r.status}`);
            }
            const data = await r.json();
            const arn = data.sessionArn ?? '';
            if (!arn) throw new Error('No sessionArn in response');

            setSessionArn(arn);
            sessionArnRef.current = arn;
            setStatus('pending');

            // Poll until RUNNING or timeout.
            statusTimerRef.current = setInterval(async () => {
                if (!isMountedRef.current) return;
                const elapsed = (Date.now() - startedAtRef.current) / 1000;
                setElapsedS(Math.round(elapsed));
                if (elapsed > STARTUP_TIMEOUT_S) {
                    clearInterval(statusTimerRef.current!);
                    setStatus('error');
                    setErrorMsg('Session startup timed out. Device Farm may be busy — try again.');
                    return;
                }
                try {
                        const installed = ipaInstalledRef.current ? '&installed=1' : '';
                    const pr = await authFetch(
                        `${apiBase}/api/v1/device-farm/session?arn=${encodeURIComponent(arn)}${installed}`,
                        { headers: getAuthHeaders() },
                    );
                    if (!pr.ok) return;
                    const pd = await pr.json();
                    if (pd.installed) ipaInstalledRef.current = true;
                    if (pd.status === 'RUNNING' && pd.driverReady) {
                        clearInterval(statusTimerRef.current!);
                        setStatus('installing');

                        // install_to_remote_access_session returns immediately but the
                        // app takes ~60-90s to actually install on the device before
                        // Appium can open a session against it. Wait 75s then connect.
                        setTimeout(async () => {
                            if (!isMountedRef.current) return;
                            setStatus('running');
                            try {
                                const sid = await openAppiumSession(arn);
                                setWdSessionId(sid);
                                wdSessionIdRef.current = sid;
                                windowSizeRef.current = await fetchWindowSize(arn, sid);
                                // Start streaming first so the sign-in is visible as it happens.
                                startScreenshotLoop();
                                void requestAutoLogin(arn, sid);
                            } catch (appiumErr) {
                                setStatus('error');
                                setErrorMsg(`Appium session failed: ${appiumErr}`);
                            }
                        }, 75_000);
                    } else if (['STOPPING', 'STOPPED', 'ERRORED'].includes(pd.status)) {
                        clearInterval(statusTimerRef.current!);
                        setStatus('error');
                        setErrorMsg(`Session ended unexpectedly (${pd.status})`);
                    }
                } catch (_) { /* poll blip; retry next interval */ }
            }, STATUS_POLL_INTERVAL_MS);

        } catch (err: unknown) {
            setStatus('error');
            setErrorMsg(err instanceof Error ? err.message : String(err));
        }
    }, [apiBase, getAuthHeaders, vehicleId, openAppiumSession, fetchWindowSize, startScreenshotLoop, requestAutoLogin]);

    // ── Cleanup ───────────────────────────────────────────────────────────────

    useEffect(() => {
        isMountedRef.current = true;
        return () => {
            isMountedRef.current = false;
            if (screenshotTimerRef.current) clearInterval(screenshotTimerRef.current);
            if (statusTimerRef.current) clearInterval(statusTimerRef.current);
            if (sessionArnRef.current) stopSession(sessionArnRef.current);
        };
    }, [stopSession]);

    // Auto-start: kick off session immediately on mount so it's RUNNING by the
    // time the user opens the panel. Only fires when autoStart=true and status is idle.
    useEffect(() => {
        if (autoStart && status === 'idle') {
            startSession();
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [autoStart]);  // intentionally only on mount

    // ── Render ────────────────────────────────────────────────────────────────

    const progressPct = Math.min(100, Math.round((elapsedS / STARTUP_TIMEOUT_S) * 100));

    return (
        <SpaceBetween size="s" direction="vertical">
            {/* Header */}
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <TextContent>
                    <strong>iOS App Viewer</strong>
                    {vehicleId && (
                        <span style={{ marginLeft: 8, color: '#687078', fontSize: '0.875rem' }}>
                            {vehicleId}
                        </span>
                    )}
                </TextContent>
                <Button
                    variant="icon"
                    iconName="close"
                    ariaLabel="Close viewer"
                    onClick={() => {
                        if (statusTimerRef.current) clearInterval(statusTimerRef.current);
                        if (screenshotTimerRef.current) clearInterval(screenshotTimerRef.current);
                        if (sessionArnRef.current) stopSession(sessionArnRef.current);
                        onClose();
                    }}
                />
            </div>

            {status === 'idle' && (
                <Box textAlign="center" padding={{ vertical: 'xl' }}>
                    <SpaceBetween size="s" direction="vertical" alignItems="center">
                        <TextContent>
                            <p>Starts a live iPhone session in AWS Device Farm.</p>
                            <p style={{ color: '#687078', fontSize: '0.8rem' }}>
                                Takes ~3 min to start. Audio unavailable. Tap to interact.
                            </p>
                        </TextContent>
                        <Button variant="primary" iconName="contact" onClick={startSession}>
                            Launch iOS App
                        </Button>
                    </SpaceBetween>
                </Box>
            )}

            {status === 'creating' && (
                <StatusIndicator type="loading">
                    {autoStart ? 'Pre-warming session in background…' : 'Creating Device Farm session…'}
                </StatusIndicator>
            )}

            {(status === 'pending' || status === 'installing') && (
                <SpaceBetween size="xs" direction="vertical">
                    <StatusIndicator type="loading">
                        {status === 'installing'
                            ? `Installing app on device — almost ready (${elapsedS}s)`
                            : autoStart
                                ? `Warming up in background — ready in ~${Math.max(0, 120 - elapsedS)}s`
                                : `Waiting for device — typically 2-4 min (${elapsedS}s elapsed)`}
                    </StatusIndicator>
                    <ProgressBar
                        value={progressPct}
                        label="Session startup"
                        description="Device Farm is provisioning the iPhone and installing the app"
                    />
                </SpaceBetween>
            )}

            {status === 'error' && (
                <SpaceBetween size="s" direction="vertical">
                    <Alert type="error" header="Session failed">
                        {errorMsg}
                    </Alert>
                    <Button onClick={() => { setStatus('idle'); setErrorMsg(''); }}>
                        Try again
                    </Button>
                </SpaceBetween>
            )}

            {status === 'running' && (
                <SpaceBetween size="xs" direction="vertical">
                    <StatusIndicator type="success">
                        {keyboardFocused
                            ? 'Live — your keyboard types into the device'
                            : 'Live — tap the screen to interact, then type'}
                    </StatusIndicator>
                    {signInNote && (
                        <Box color="text-body-secondary" fontSize="body-s">{signInNote}</Box>
                    )}
                    {/* The phone screen fits the panel's height (App.tsx: top 72px, bottom
                        24px) and keeps its aspect ratio; the rest of the panel is about
                        290px of chrome. Tap mapping reads the drawn size, so any size works. */}
                    <div style={{ display: 'flex', justifyContent: 'center' }}>
                        <canvas
                            ref={canvasRef}
                            tabIndex={0}
                            style={{
                                display: 'block',
                                width: 'auto',
                                height: 'auto',
                                maxWidth: '100%',
                                maxHeight: 'calc(100vh - 290px)',
                                borderRadius: 12,
                                background: '#000',
                                cursor: 'pointer',
                                touchAction: 'none',
                                outline: keyboardFocused ? '2px solid #037F0C' : 'none',
                            }}
                            onPointerDown={handleCanvasPointerDown}
                            onKeyDown={handleCanvasKeyDown}
                            onPaste={handleCanvasPaste}
                            onFocus={() => setKeyboardFocused(true)}
                            onBlur={() => setKeyboardFocused(false)}
                            aria-label="iOS device screen — click to interact, then type"
                        />
                    </div>
                    <Box color="text-body-secondary" fontSize="body-s">
                        While a password field is focused, iOS hides the keyboard and the
                        dots from the stream, so the field looks empty as you type.
                    </Box>
                </SpaceBetween>
            )}

            {status === 'stopped' && (
                <SpaceBetween size="s" direction="vertical">
                    <StatusIndicator type="stopped">Session ended</StatusIndicator>
                    <Button onClick={() => setStatus('idle')}>Start new session</Button>
                </SpaceBetween>
            )}
        </SpaceBetween>
    );
};

export default DeviceFarmViewer;
