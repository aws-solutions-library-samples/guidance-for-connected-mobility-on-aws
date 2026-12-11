// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// FG4.9 tests for LastKnownStateSection (review-g4b-cycle2 C1, W1, W2, Suggestions):
//
//   C1  Exact fetch count over the whole Watch window; F12-F16 all caught.
//   W1  State-driven poll: reader mounted mid-watch gets updates; not gated on click.
//   W2  Generation read at start of sendCmd; returned after each await if changed;
//       bumped on unmount — click-then-unmount and click-then-vehicle-change make no
//       further fetches for the old vehicle.
//   S   Resume after page becomes visible (fetch once); template change and unmount
//       stop the poll; in-flight guard.

import React from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import LastKnownStateSection from '../LastKnownStateSection';
import type { LksResponse } from '../../../../../api/lastKnownStateClient';
import type { LksTemplate } from '../lastKnownStateStatus';

// ── Mock API client ──────────────────────────────────────────────────────────

const mockGetLastKnownState = vi.fn();
const mockSendStateTemplateCommand = vi.fn();

vi.mock('../../../../../api/lastKnownStateClient', () => ({
  getLastKnownState: (vehicleId: string) => mockGetLastKnownState(vehicleId),
  sendStateTemplateCommand: (vehicleId: string, body: unknown) =>
    mockSendStateTemplateCommand(vehicleId, body),
}));

// ── Helpers ───────────────────────────────────────────────────────────────────

async function clickWatchItem(id: 'watch-1' | 'watch-5' | 'watch-15') {
  const wrapper = createWrapper(document.body).findButtonDropdown('[data-testid="lks-watch-dropdown"]')!;
  await act(() => { wrapper.openDropdown(); });
  const item = wrapper.findItemById(id);
  expect(item).not.toBeNull();
  await act(() => {
    fireEvent.click(item!.getElement().querySelector('[role="menuitem"]')!);
  });
  await act(() => Promise.resolve());
}

// ── Fixtures ─────────────────────────────────────────────────────────────────

const NOW = 1_700_000_000_000;

const HEALTHY_TEMPLATE: LksTemplate = {
  name: 'vehicle-status',
  syncStatus: 'HEALTHY',
  syncReason: null,
  syncId: 'lks:vehicle-status@abc123def456',
  carSyncId: 'lks:vehicle-status@abc123def456',
  carSyncSince: NOW - 60_000,
  undecodableSignals: [],
  signalCount: 10,
  sentAt: NOW - 90_000,
  strategy: { periodic: { periodMs: 5_000 } },
};

// Active Watch session: deactivateAt = NOW + 5 min = NOW + 300 000 ms
const ACTIVE_SESSION = {
  template: 'vehicle-status',
  lastCommandId: 'cmd-new',
  operation: 'activate' as const,
  sentAt: NOW - 60_000,
  deactivateAt: NOW + 5 * 60_000,
  lastDataAt: NOW - 4_000,
  lastDataCarTimeMs: NOW - 5_000,
  commandStatus: null,
  reasonCode: null,
};

function makeActiveResponse(overrides?: Partial<LksResponse>): LksResponse {
  return {
    vehicleId: 'V-001',
    vin: 'VIN-001',
    onboardAgent: true,
    agent: { lastCheckinAt: NOW - 5_000, heldSince: NOW - 20 * 60_000 },
    templates: [HEALTHY_TEMPLATE],
    sessions: [ACTIVE_SESSION],
    signals: [
      {
        signalId: 66,
        name: 'Vehicle.Speed',
        value: 65,
        valueType: 'double',
        carTimeMs: NOW - 5_000,
        receivedAt: NOW - 4_000,
        template: 'vehicle-status',
        unit: 'km/h',
      },
    ],
    ...overrides,
  };
}

/** Response with no active session (idle state). */
function makeIdleResponse(): LksResponse {
  return {
    vehicleId: 'V-001',
    vin: 'VIN-001',
    onboardAgent: true,
    agent: { lastCheckinAt: NOW - 5_000, heldSince: null },
    templates: [HEALTHY_TEMPLATE],
    sessions: [],
    signals: [],
  };
}

function emptyResponse(vehicleId = 'V-002'): LksResponse {
  return {
    vehicleId,
    vin: `VIN-${vehicleId}`,
    onboardAgent: true,
    agent: { lastCheckinAt: NOW - 5_000, heldSince: null },
    templates: [],
    sessions: [],
    signals: [],
  };
}

// ── C1: Exact fetch count over the whole Watch window ───────────────────────
//
// With a 5 s period (periodMs: 5 000), deactivateAt = NOW + 300 000:
//   pollUntil = NOW + 300 000 + 5 000 + 10 000 = NOW + 315 000
//
//   - 1 fetch from the Watch click (sendCmd → fetchData)
//   - Interval fires at 5 s, 10 s, …, 315 s = 63 ticks
//     (at t=315 s the interval fetches then sees now ≥ pollUntil → stops)
//   - Total = 64 fetches; then 0 for any further time

describe('C1 — exact Watch fetch count over the whole 5 s window', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    // Initial mount: idle (no active session) so the poll doesn't start until after click
    mockGetLastKnownState.mockResolvedValue(makeIdleResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  it('exact count: 1 after click + 63 interval ticks = 64 total; then 0', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // mount fetch → idle, no Watch poll starts

    // After click the fetchData returns the active session → effect starts interval
    mockGetLastKnownState.mockResolvedValue(makeActiveResponse());
    mockGetLastKnownState.mockClear();

    await clickWatchItem('watch-5');
    // 1 fetch from sendCmd's fetchData
    expect(mockGetLastKnownState.mock.calls.length).toBe(1);

    // 63 interval ticks × 5 s each = 315 s
    for (let i = 0; i < 63; i++) {
      await act(() => { vi.advanceTimersByTime(5_000); });
      await act(() => Promise.resolve());
    }
    // 1 (click) + 63 (interval at 5 s … 315 s) = 64
    expect(mockGetLastKnownState.mock.calls.length).toBe(64);

    // Advance another 20 s — interval stopped itself after the 315 s tick
    mockGetLastKnownState.mockClear();
    await act(() => { vi.advanceTimersByTime(20_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(0);
  });

  // F12 mutant: ends at deactivateAt (300 s), not deactivateAt + period + 10 s (315 s).
  // If F12 were applied, the interval would stop at 300 s, so only
  //   1 (click) + 60 (at 5 s … 300 s) = 61 total — fewer than 64. Test catches F12.
  it('F12 caught: still polling at 305 s (> deactivateAt=300 s)', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    mockGetLastKnownState.mockResolvedValue(makeActiveResponse());
    mockGetLastKnownState.mockClear();

    await clickWatchItem('watch-5');
    // Advance to 305 s (61 ticks × 5 s)
    for (let i = 0; i < 61; i++) {
      await act(() => { vi.advanceTimersByTime(5_000); });
      await act(() => Promise.resolve());
    }
    // 1 (click) + 61 (at 5 s … 305 s) = 62. Must be > 61 to show polling past 300 s.
    expect(mockGetLastKnownState.mock.calls.length).toBe(62);
  });

  // F13 mutant: polling stops 15 s in (pollUntil = deactivateAt - 300_000 s).
  // If F13 were applied, nothing would poll past ~15 s.
  it('F13 caught: still polling at 20 s', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    mockGetLastKnownState.mockResolvedValue(makeActiveResponse());
    mockGetLastKnownState.mockClear();

    await clickWatchItem('watch-5');
    // Advance 4 intervals (20 s)
    for (let i = 0; i < 4; i++) {
      await act(() => { vi.advanceTimersByTime(5_000); });
      await act(() => Promise.resolve());
    }
    // 1 + 4 = 5; F13 would have stopped after ~3 ticks, so count ≤ 4 there.
    expect(mockGetLastKnownState.mock.calls.length).toBe(5);
  });

  // F15 mutant: template change no longer stops the poll (effect key / generation check removed).
  // Design: both templates have active sessions with the SAME deactivateAt so watchUntil stays
  // at NOW+300 s when the user picks 'other-template' — only effectiveTemplate-dep cleanup and
  // the generation check stop the old interval. The generation check is removed in the mutant,
  // but the bottom gen check (`generationRef.current !== myGen`) in the interval returns early
  // before shouldWatchPoll runs, so the old interval never self-stops via shouldWatchPoll.
  // Key: advance past t=315 s where the CORRECT new interval has stopped (shouldWatchPoll=false)
  // but the F15 old interval is still running (shouldWatchPoll never reached). Assert 0 fetches
  // at t=320 s to catch F15 (which produces 1).
  it('F15 caught: template change stops the poll', async () => {
    const secondTemplate: LksTemplate = {
      name: 'other-template',
      syncStatus: 'HEALTHY' as const,
      syncReason: null,
      syncId: 'lks:other-template@xyz',
      carSyncId: 'lks:other-template@xyz',
      carSyncSince: NOW - 30_000,
      undecodableSignals: [],
      signalCount: 5,
      sentAt: NOW - 60_000,
      strategy: { periodic: { periodMs: 5_000 } },
    };
    const otherSession = {
      template: 'other-template',
      lastCommandId: 'cmd-other',
      operation: 'activate' as const,
      sentAt: NOW - 60_000,
      deactivateAt: NOW + 5 * 60_000, // SAME as ACTIVE_SESSION — watchUntil unchanged on switch
      lastDataAt: NOW - 4_000,
      lastDataCarTimeMs: NOW - 5_000,
      commandStatus: null,
      reasonCode: null,
    };

    const twoTemplateIdle: LksResponse = { ...makeIdleResponse(), templates: [HEALTHY_TEMPLATE, secondTemplate] };
    mockGetLastKnownState.mockResolvedValue(twoTemplateIdle);
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    const twoTemplateActive: LksResponse = {
      ...makeActiveResponse(),
      templates: [HEALTHY_TEMPLATE, secondTemplate],
      sessions: [ACTIVE_SESSION, otherSession],
    };
    mockGetLastKnownState.mockResolvedValue(twoTemplateActive);
    mockGetLastKnownState.mockClear();
    await clickWatchItem('watch-5');
    expect(mockGetLastKnownState.mock.calls.length).toBe(1);

    // Advance 2 × 5 s to confirm polling (t = 10 s)
    await act(() => { vi.advanceTimersByTime(5_000); }); await act(() => Promise.resolve());
    await act(() => { vi.advanceTimersByTime(5_000); }); await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(3); // 1 click + 2 ticks

    // Switch to 'other-template'. watchUntil stays NOW+300 s (same session deactivateAt).
    const pickerWrapper = createWrapper(document.body).findSelect('[data-testid="lks-template-picker"]')!;
    await act(() => { pickerWrapper.openDropdown(); }); await act(() => Promise.resolve());
    await act(() => { pickerWrapper.selectOption(2); }); await act(() => Promise.resolve());

    // Advance from t=10 s to t=315 s (61 × 5 s intervals). Both correct and F15 produce
    // 61 fetches here: correct via the new 'other-template' interval, F15 via the old
    // 'vehicle-status' interval (bottom gen check returns early before shouldWatchPoll).
    mockGetLastKnownState.mockClear();
    for (let i = 0; i < 61; i++) {
      await act(() => { vi.advanceTimersByTime(5_000); });
      await act(() => Promise.resolve());
    }

    // Advance one more 5 s (to t=320 s).
    // Correct: at t=315 s the new interval ran shouldWatchPoll → false → stopped. 0 fetches.
    // F15 mutant: old interval never reached shouldWatchPoll (bottom gen check returned early).
    //             Still firing. 1 fetch at t=320 s.
    mockGetLastKnownState.mockClear();
    await act(() => { vi.advanceTimersByTime(5_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(0);
  });

  // F16 mutant: unmount no longer clears the poll.
  it('F16 caught: unmount stops the poll', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    mockGetLastKnownState.mockResolvedValue(makeActiveResponse());
    mockGetLastKnownState.mockClear();
    await clickWatchItem('watch-5');
    expect(mockGetLastKnownState.mock.calls.length).toBe(1);

    // Confirm it's polling
    await act(() => { vi.advanceTimersByTime(5_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(2);

    // Unmount
    cleanup();

    mockGetLastKnownState.mockClear();
    await act(() => { vi.advanceTimersByTime(30_000); });
    await act(() => Promise.resolve());
    // F16: would fire 6 more calls. Correct: 0.
    expect(mockGetLastKnownState.mock.calls.length).toBe(0);
  });
});

// ── W1: State-driven poll — reader mounted mid-watch ────────────────────────

describe('W1 — reader mounted during an active Watch polls without a click', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    // Mount with active session already in place
    mockGetLastKnownState.mockResolvedValue(makeActiveResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  it('reader (canWrite=false) mounted mid-watch gets poll updates without clicking', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={false} />);
    await act(() => Promise.resolve()); // mount fetch → active session → effect → interval starts

    // No Write buttons visible
    expect(screen.queryByTestId('lks-action-buttons')).not.toBeInTheDocument();

    mockGetLastKnownState.mockClear();

    // Interval should fire every 5 s
    await act(() => { vi.advanceTimersByTime(5_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(1);

    await act(() => { vi.advanceTimersByTime(5_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(2);
  });

  it('remount: new instance starts polling from the existing active session', async () => {
    const { unmount } = render(<LastKnownStateSection vehicleId="V-001" canWrite={false} />);
    await act(() => Promise.resolve());
    unmount();

    mockGetLastKnownState.mockClear();

    // Remount — should pick up polling again
    render(<LastKnownStateSection vehicleId="V-001" canWrite={false} />);
    await act(() => Promise.resolve()); // mount fetch

    mockGetLastKnownState.mockClear();
    await act(() => { vi.advanceTimersByTime(5_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(1);
  });

  // F14 mutant: hidden page stops the poll for good (instead of pausing it).
  it('F14 caught: resume after page becomes hidden then visible again', async () => {
    Object.defineProperty(document, 'visibilityState', {
      value: 'visible', writable: true, configurable: true,
    });

    render(<LastKnownStateSection vehicleId="V-001" canWrite={false} />);
    await act(() => Promise.resolve()); // mount + poll starts

    mockGetLastKnownState.mockClear();

    // Hide the page — ticks fire but are skipped
    Object.defineProperty(document, 'visibilityState', {
      value: 'hidden', writable: true, configurable: true,
    });
    await act(() => { vi.advanceTimersByTime(10_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(0); // paused

    // Come back visible — visibilitychange fires one immediate fetch
    Object.defineProperty(document, 'visibilityState', {
      value: 'visible', writable: true, configurable: true,
    });
    await act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(1); // one fetch on resume

    // Interval continues normally after resume
    await act(() => { vi.advanceTimersByTime(5_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(2);
  });
});

// ── W2: Generation check in sendCmd ─────────────────────────────────────────

describe('W2 — sendCmd reads generation at start; returns if changed mid-flight', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(makeIdleResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  it('click-then-unmount: no fetches for the old vehicle after unmount', async () => {
    // Slow POST: doesn't resolve until we tell it to
    let resolvePost!: () => void;
    mockSendStateTemplateCommand.mockReturnValue(new Promise<void>(r => { resolvePost = r; }));

    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // mount fetch

    mockGetLastKnownState.mockClear();

    // Click Watch — POST is now in-flight
    const wrapper = createWrapper(document.body).findButtonDropdown('[data-testid="lks-watch-dropdown"]')!;
    await act(() => { wrapper.openDropdown(); });
    const item = wrapper.findItemById('watch-5');
    act(() => { fireEvent.click(item!.getElement().querySelector('[role="menuitem"]')!); });
    // Don't await — POST is pending

    // Unmount before POST resolves → bumps generation
    cleanup();

    // Now resolve the POST
    await act(() => { resolvePost(); return Promise.resolve(); });
    await act(() => Promise.resolve());

    // The generation check in sendCmd should have returned early — no fetchData
    expect(mockGetLastKnownState.mock.calls.length).toBe(0);

    // Advance 30 s — no interval should be running
    await act(() => { vi.advanceTimersByTime(30_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(0);
  });

  it('click-then-vehicle-change: no fetches for V-001 after vehicle changes to V-002', async () => {
    let resolvePost!: () => void;
    mockSendStateTemplateCommand.mockReturnValue(new Promise<void>(r => { resolvePost = r; }));

    const { rerender } = render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // mount fetch V-001

    mockGetLastKnownState.mockClear();

    // Click Watch on V-001 — POST in-flight
    const wrapper = createWrapper(document.body).findButtonDropdown('[data-testid="lks-watch-dropdown"]')!;
    await act(() => { wrapper.openDropdown(); });
    const item = wrapper.findItemById('watch-5');
    act(() => { fireEvent.click(item!.getElement().querySelector('[role="menuitem"]')!); });

    // Switch to V-002 before POST resolves → bumps generation
    mockGetLastKnownState.mockResolvedValue(emptyResponse('V-002'));
    rerender(<LastKnownStateSection vehicleId="V-002" canWrite={true} />);
    await act(() => Promise.resolve()); // V-002 mount fetch

    const v002FetchCount = mockGetLastKnownState.mock.calls.length;
    expect(v002FetchCount).toBeGreaterThanOrEqual(1); // at least one for V-002

    // Confirm all calls are for V-002, not V-001
    for (const call of mockGetLastKnownState.mock.calls) {
      expect(call[0]).toBe('V-002');
    }

    // Resolve the V-001 POST — generation check should discard it
    await act(() => { resolvePost(); return Promise.resolve(); });
    await act(() => Promise.resolve());

    // No new V-001 fetches
    const afterPost = mockGetLastKnownState.mock.calls.filter((c: string[]) => c[0] === 'V-001');
    expect(afterPost.length).toBe(0);

    // Advance 10 s — no V-001 interval running
    mockGetLastKnownState.mockClear();
    await act(() => { vi.advanceTimersByTime(10_000); });
    await act(() => Promise.resolve());
    for (const call of mockGetLastKnownState.mock.calls) {
      expect(call[0]).not.toBe('V-001');
    }
  });
});

// ── "poll only from click" mutant ────────────────────────────────────────────
// If the state-driven Watch effect were removed and polling only started from
// sendCmd (the old behaviour), readers would never poll and remounts would
// not resume. These tests confirm that is caught.

describe('state-driven poll — not gated on sendCmd', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(makeActiveResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  it('mount with active session starts polling without any sendCmd call', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // mount fetch → effect

    // Zero sendCmd calls
    expect(mockSendStateTemplateCommand.mock.calls.length).toBe(0);

    mockGetLastKnownState.mockClear();
    await act(() => { vi.advanceTimersByTime(5_000); });
    await act(() => Promise.resolve());

    // Interval should have fired
    expect(mockGetLastKnownState.mock.calls.length).toBe(1);
  });
});
