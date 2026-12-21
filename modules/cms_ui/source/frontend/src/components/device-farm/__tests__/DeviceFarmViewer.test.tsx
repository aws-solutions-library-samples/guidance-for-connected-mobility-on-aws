// DeviceFarmViewer unit tests.
//
// These tests cover the UI states only — they do NOT call Device Farm or
// issue real network requests. Live verification requires DEVICE_FARM_ENABLED=true
// and real ARNs; that's an operator step, not CI.

import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import DeviceFarmViewer, { canvasClickToDevicePoint, keyEventToWdValue } from '../DeviceFarmViewer';

// ── Mocks ─────────────────────────────────────────────────────────────────────

vi.mock('@/utils/authFetch', () => ({
    authFetch: vi.fn(),
}));
vi.mock('@/config/api', () => ({
    getApiEndpoint: () => 'https://api.example.invalid',
}));
// Cloudscape components render as their display names — stub minimal ones.
vi.mock('@cloudscape-design/components', () => ({
    Alert: ({ children, header }: any) => <div data-testid="cf-alert"><strong>{header}</strong>{children}</div>,
    Box: ({ children }: any) => <div>{children}</div>,
    Button: ({ children, onClick, ariaLabel }: any) => (
        <button onClick={onClick} aria-label={ariaLabel}>{children}</button>
    ),
    ProgressBar: ({ label }: any) => <div data-testid="progress-bar">{label}</div>,
    SpaceBetween: ({ children }: any) => <div>{children}</div>,
    StatusIndicator: ({ children }: any) => <div data-testid="status-indicator">{children}</div>,
    TextContent: ({ children }: any) => <div>{children}</div>,
}));

const getAuthHeaders = () => ({ Authorization: 'Bearer test' });

// ── Tests ─────────────────────────────────────────────────────────────────────

describe('DeviceFarmViewer', () => {
    beforeEach(() => {
        vi.clearAllMocks();
    });

    it('renders idle state with launch button', () => {
        render(
            <DeviceFarmViewer vehicleId="MRDN0000000000001" onClose={() => {}} getAuthHeaders={getAuthHeaders} />
        );
        expect(screen.getByText('Launch iOS App')).toBeInTheDocument();
        expect(screen.getByText('iOS App Viewer')).toBeInTheDocument();
        expect(screen.getByText('MRDN0000000000001')).toBeInTheDocument();
    });

    it('calls onClose when the close button is clicked', () => {
        const onClose = vi.fn();
        render(
            <DeviceFarmViewer vehicleId="MRDN0000000000001" onClose={onClose} getAuthHeaders={getAuthHeaders} />
        );
        fireEvent.click(screen.getByLabelText('Close viewer'));
        expect(onClose).toHaveBeenCalledTimes(1);
    });

    it('shows creating state and calls POST /api/v1/device-farm/session on launch', async () => {
        const { authFetch } = await import('@/utils/authFetch');
        (authFetch as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
            ok: true,
            json: async () => ({ sessionArn: 'arn:aws:devicefarm:us-west-2::session:TEST', status: 'PENDING' }),
        });

        render(
            <DeviceFarmViewer vehicleId="MRDN0000000000001" onClose={() => {}} getAuthHeaders={getAuthHeaders} />
        );
        fireEvent.click(screen.getByText('Launch iOS App'));

        // Should immediately show the creating indicator.
        expect(screen.getByText(/Creating Device Farm session/)).toBeInTheDocument();

        // authFetch should have been called with POST.
        expect(authFetch).toHaveBeenCalledWith(
            'https://api.example.invalid/api/v1/device-farm/session',
            expect.objectContaining({ method: 'POST' }),
        );
    });

    it('shows error state when the session POST returns an error', async () => {
        const { authFetch } = await import('@/utils/authFetch');
        (authFetch as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
            ok: false,
            status: 503,
            json: async () => ({ error: 'Device Farm not enabled on this stage' }),
        });

        render(
            <DeviceFarmViewer vehicleId="MRDN0000000000001" onClose={() => {}} getAuthHeaders={getAuthHeaders} />
        );
        fireEvent.click(screen.getByText('Launch iOS App'));

        // Wait for the error state.
        const alert = await screen.findByTestId('cf-alert');
        expect(alert).toHaveTextContent('Device Farm not enabled on this stage');
    });

    it('shows try again button in error state', async () => {
        const { authFetch } = await import('@/utils/authFetch');
        (authFetch as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
            ok: false,
            status: 503,
            json: async () => ({ error: 'not enabled' }),
        });

        render(
            <DeviceFarmViewer vehicleId="MRDN0000000000001" onClose={() => {}} getAuthHeaders={getAuthHeaders} />
        );
        fireEvent.click(screen.getByText('Launch iOS App'));
        await screen.findByTestId('cf-alert');

        fireEvent.click(screen.getByText('Try again'));
        // Back to idle — launch button reappears.
        expect(screen.getByText('Launch iOS App')).toBeInTheDocument();
    });

    it('does not render a canvas in the idle state', () => {
        render(
            <DeviceFarmViewer vehicleId="MRDN0000000000001" onClose={() => {}} getAuthHeaders={getAuthHeaders} />
        );
        expect(document.querySelector('canvas')).toBeNull();
    });
});


// ── Tap coordinate mapping ────────────────────────────────────────────────────
//
// Measured on the staging iPhone 16 (2026-09-29): screenshots are 1178x2556 px,
// GET /window/rect is 393x852 pt. The first build scaled clicks to screenshot
// pixels, so a tap on the lower two-thirds of the screen was sent at y > 852,
// which XCUITest accepts with HTTP 200 and ignores.
// issues/2026-09-29-device-farm-viewer-endpoint-never-returned/

describe('canvasClickToDevicePoint', () => {
    // Canvas drawn 388 css px wide, keeping the screenshot's aspect ratio.
    const rect = { left: 100, top: 50, width: 388, height: 388 * (2556 / 1178) };
    const iphone16 = { width: 393, height: 852 };

    it('maps a click into device points, not screenshot pixels', () => {
        // Click at 85% across and 70% down, roughly where a toggle sits.
        const pt = canvasClickToDevicePoint(
            rect.left + rect.width * 0.85, rect.top + rect.height * 0.7, rect, iphone16);
        expect(pt).toEqual({ x: 334, y: 596 });
        expect(pt!.x).toBeLessThan(iphone16.width);
        expect(pt!.y).toBeLessThan(iphone16.height);
    });

    it('maps the canvas corners onto the device bounds', () => {
        expect(canvasClickToDevicePoint(rect.left, rect.top, rect, iphone16)).toEqual({ x: 0, y: 0 });
        expect(canvasClickToDevicePoint(rect.left + rect.width, rect.top + rect.height, rect, iphone16))
            .toEqual({ x: 392, y: 851 });
    });

    it('returns null until the device window size is known', () => {
        expect(canvasClickToDevicePoint(150, 150, rect, null)).toBeNull();
        expect(canvasClickToDevicePoint(150, 150, rect, { width: 0, height: 852 })).toBeNull();
    });
});


describe('DeviceFarmViewer tap forwarding', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        vi.useFakeTimers();
        if (!(window as any).PointerEvent) {
            // jsdom may lack PointerEvent; MouseEvent carries clientX/clientY.
            (window as any).PointerEvent = class extends MouseEvent {};
        }
    });
    afterEach(() => {
        vi.restoreAllMocks();
        vi.useRealTimers();
    });

    // Drives the viewer from Launch to a live Appium session with a mocked backend.
    async function startLiveSession(autologinReply: { status?: number; body: unknown }) {
        const { authFetch } = await import('@/utils/authFetch');
        const wdBodies: any[] = [];
        const autologinBodies: any[] = [];
        const ok = (body: unknown, status = 200) => ({ ok: status < 400, status, json: async () => body });
        (authFetch as ReturnType<typeof vi.fn>).mockImplementation(async (url: string, init?: any) => {
            if (url.endsWith('/api/v1/device-farm/session') && init?.method === 'POST') {
                return ok({ sessionArn: 'arn:aws:devicefarm:us-west-2::session:TEST', status: 'PENDING' });
            }
            if (url.includes('/api/v1/device-farm/session?')) {
                return ok({ status: 'RUNNING', driverReady: true, installed: true });
            }
            if (url.endsWith('/api/v1/device-farm/appium')) {
                const b = JSON.parse(init.body);
                wdBodies.push(b);
                if (b.path === '/session') return ok({ value: { sessionId: 'S1' } });
                if (b.path === '/session/S1/window/rect') return ok({ value: { x: 0, y: 0, width: 393, height: 852 } });
                return ok({ value: null });
            }
            if (url.endsWith('/api/v1/device-farm/autologin')) {
                autologinBodies.push(JSON.parse(init.body));
                return ok(autologinReply.body, autologinReply.status ?? 200);
            }
            return ok({});
        });

        render(
            <DeviceFarmViewer vehicleId="MRDN0000000000001" onClose={() => {}} getAuthHeaders={getAuthHeaders} />
        );
        fireEvent.click(screen.getByText('Launch iOS App'));
        await vi.advanceTimersByTimeAsync(3_000);   // first status poll: RUNNING + driverReady
        await vi.advanceTimersByTimeAsync(75_000);  // install wait, then Appium session + window/rect
        return { wdBodies, autologinBodies };
    }

    it('tells the user to sign in on the device when automatic sign-in fails', async () => {
        await startLiveSession({ body: { result: 'failed', detail: 'the app said: Incorrect email or password.' } });
        expect(screen.getByText(/Automatic sign-in didn't finish \(the app said: Incorrect email or password\.\)/))
            .toBeInTheDocument();
    });

    it('sends the tap in device points taken from window/rect', async () => {
        const { wdBodies, autologinBodies } = await startLiveSession({
            body: { result: 'signed_in', detail: '', email: 'meridian.driver@example.com' },
        });
        const canvas = document.querySelector('canvas') as HTMLCanvasElement;
        expect(canvas).not.toBeNull();

        // Once the Appium session is open, the viewer asks the Lambda to sign the
        // app in. It sends only the two session ids; no WebDriver call from the
        // browser carries a password or targets the sign-in form.
        expect(autologinBodies).toEqual([
            { sessionArn: 'arn:aws:devicefarm:us-west-2::session:TEST', wdSessionId: 'S1' },
        ]);
        expect(wdBodies.some(b => /\/element(\/|$)/.test(b.path))).toBe(false);
        expect(screen.getByText('Signed in as meridian.driver@example.com.')).toBeInTheDocument();

        // The app is launched in light mode via the UserDefaults argument domain.
        const created = wdBodies.find(b => b.path === '/session');
        expect(created.body.capabilities.alwaysMatch['appium:processArguments'])
            .toEqual({ args: ['-appearancePreference', 'light'] });

        // Every WebDriver call names the session; none carries a URL to fetch.
        expect(wdBodies.length).toBeGreaterThan(0);
        for (const b of wdBodies) {
            expect(b.sessionArn).toBe('arn:aws:devicefarm:us-west-2::session:TEST');
            expect(b).not.toHaveProperty('endpoint');
        }

        vi.spyOn(canvas, 'getBoundingClientRect').mockReturnValue(
            { left: 0, top: 0, width: 200, height: 200 * (852 / 393), right: 200, bottom: 0, x: 0, y: 0, toJSON: () => ({}) } as DOMRect);

        fireEvent.pointerDown(canvas, { clientX: 100, clientY: 100 * (852 / 393) });
        await vi.advanceTimersByTimeAsync(0);

        const tap = wdBodies.find(b => b.path === '/session/S1/actions');
        expect(tap).toBeDefined();
        const move = tap.body.actions[0].actions[0];
        expect({ x: move.x, y: move.y }).toEqual({ x: 197, y: 426 });

        // Typing after the tap goes to the device as W3C key actions, in order,
        // even when later keys arrive while the first send is still in flight.
        fireEvent.keyDown(canvas, { key: 'p' });
        fireEvent.keyDown(canvas, { key: 'W' });
        fireEvent.keyDown(canvas, { key: 'Backspace' });
        fireEvent.keyDown(canvas, { key: 'r', metaKey: true });  // browser shortcut: not forwarded
        await vi.advanceTimersByTimeAsync(0);

        const sent = wdBodies
            .filter(b => b.path === '/session/S1/actions' && b.body.actions[0].type === 'key')
            .flatMap(b => b.body.actions[0].actions)
            .filter((a: any) => a.type === 'keyDown')
            .map((a: any) => a.value);
        expect(sent).toEqual(['p', 'W', '\uE003']);
    });
});

describe('keyEventToWdValue', () => {
    const key = (k: string, mods: Partial<{ ctrlKey: boolean; metaKey: boolean; altKey: boolean }> = {}) =>
        keyEventToWdValue({ key: k, ctrlKey: false, metaKey: false, altKey: false, ...mods });

    it('forwards printable characters as themselves', () => {
        expect(['a', 'Z', '7', '@', '!', ' '].map(k => key(k))).toEqual(['a', 'Z', '7', '@', '!', ' ']);
    });

    it('maps editing and navigation keys to W3C key codes', () => {
        expect(key('Backspace')).toBe('\uE003');
        expect(key('Enter')).toBe('\uE007');
        expect(key('Tab')).toBe('\uE004');
        expect(key('ArrowLeft')).toBe('\uE012');
    });

    it('leaves modifiers and browser shortcuts to the browser', () => {
        expect(key('Shift')).toBeNull();
        expect(key('Meta')).toBeNull();
        expect(key('F5')).toBeNull();
        expect(key('v', { metaKey: true })).toBeNull();
        expect(key('c', { ctrlKey: true })).toBeNull();
    });
});
