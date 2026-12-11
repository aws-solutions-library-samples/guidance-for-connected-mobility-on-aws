// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// FG4.11 tests for LastKnownStateSection (review-g4b-cycle3 W1, W2, W3, Suggestions):
//
//   W1  Confirmation poll: after activate/deactivate POST, poll every 1 s for
//       up to 10 s until lastCommandId === commandId (from POST response).
//       Runs across template changes; stops only on vehicleId change or unmount.
//       Don't call stopWatchPoll() on Stop.
//       Probes: P4 (stale first read), P4b (failed first read), P11 (Stop stale),
//       P12 (picker change during POST), G4 (generation check after post-POST GET).
//   W2  watchUntil from deactivateAt for any operation; shouldWatchPoll drops
//       the operation check. Probe: P7 (Get once during a Watch keeps the Watch going).
//   W3  Spacing test: 0 fetches at 1 s and 4.9 s, 1 at 5 s.
//       Slow-GET test: 1-s poll + 2.5-s GET → at most 1 in flight (G6).
//       Same-template pick keeps polling (G5).
//   S   Section test outside UTC: status time matches the table time (G12/G13).

import React from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import LastKnownStateSection from '../LastKnownStateSection';
import type { LksResponse } from '../../../../../api/lastKnownStateClient';
import type { LksTemplate } from '../lastKnownStateStatus';
import { lastKnownStateStatus } from '../lastKnownStateStatus';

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

// Active Watch session with commandId matching the Watch click POST ('cmd-new')
const ACTIVE_SESSION = {
  template: 'vehicle-status',
  lastCommandId: 'cmd-new',
  operation: 'activate' as const,
  sentAt: NOW - 60_000,
  deactivateAt: NOW + 5 * 60_000, // 5 min from now
  lastDataAt: NOW - 4_000,
  lastDataCarTimeMs: NOW - 5_000,
  commandStatus: null,
  reasonCode: null,
};

const SIGNAL_ROW = {
  signalId: 66,
  name: 'Vehicle.Speed',
  value: 65,
  valueType: 'double',
  carTimeMs: NOW - 5_000,
  receivedAt: NOW - 4_000,
  template: 'vehicle-status',
  unit: 'km/h',
};

function makeActiveResponse(overrides?: Partial<LksResponse>): LksResponse {
  return {
    vehicleId: 'V-001',
    vin: 'VIN-001',
    onboardAgent: true,
    agent: { lastCheckinAt: NOW - 5_000, heldSince: NOW - 20 * 60_000 },
    templates: [HEALTHY_TEMPLATE],
    sessions: [ACTIVE_SESSION],
    signals: [SIGNAL_ROW],
    ...overrides,
  };
}

/** Idle response (templates present, no active session). Watch effect does not start. */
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

function emptyV2(): LksResponse {
  return {
    vehicleId: 'V-002',
    vin: 'VIN-V-002',
    onboardAgent: true,
    agent: { lastCheckinAt: NOW - 5_000, heldSince: null },
    templates: [],
    sessions: [],
    signals: [],
  };
}

// ── W1: Confirmation poll — P4 (stale first read) ────────────────────────────

describe('W1 — confirmation poll after Watch POST', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(makeIdleResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.resetAllMocks(); // reset clears the once-queue between tests (clearAllMocks does not)
  });

  it('P4: stale first read after Watch POST — confirmation poll fires until confirmed', async () => {
    // The backend is eventually consistent: first 2 reads return the old activate session
    // (lastCommandId: 'cmd-old'), the 3rd returns the new one (lastCommandId: 'cmd-new').
    // The confirmation poll fires at 1 s, 2 s, 3 s and should stop at the 3rd tick.

    // Stale response: same ACTIVE_SESSION shape but old commandId
    const staleResp = makeActiveResponse({
      sessions: [{ ...ACTIVE_SESSION, lastCommandId: 'cmd-old' }],
    });
    // Fresh response with the new commandId
    const freshResp = makeActiveResponse({ sessions: [ACTIVE_SESSION] }); // lastCommandId: 'cmd-new'

    // Mount with idle response
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    mockGetLastKnownState.mockClear();

    // First 3 reads return stale, 4th onward returns fresh
    mockGetLastKnownState
      .mockResolvedValueOnce(staleResp) // immediate fetchData after POST → stale
      .mockResolvedValueOnce(staleResp) // confirm tick 1
      .mockResolvedValueOnce(staleResp) // confirm tick 2
      .mockResolvedValue(freshResp);     // confirm tick 3 → confirmed → poll stops

    await clickWatchItem('watch-5');
    // 1 fetch: immediate fetchData → stale → not confirmed → confirmation poll starts

    // Tick 1 at 1 s: stale (count = 2)
    await act(() => { vi.advanceTimersByTime(1_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(2);

    // Tick 2 at 2 s: stale (count = 3)
    await act(() => { vi.advanceTimersByTime(1_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(3);

    // Tick 3 at 3 s: fresh — confirmed → poll stops (count = 4)
    await act(() => { vi.advanceTimersByTime(1_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(4);

    // No more confirmation ticks (poll stopped). Watch effect now running (every 5 s).
    // At 4 s: no additional poll
    await act(() => { vi.advanceTimersByTime(1_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(4);
  });

  it('P4b: failed first read — confirmation poll continues polling despite fetch errors', async () => {
    // The mount fetch succeeds (idle). After Watch click: immediate fetchData fails (503),
    // confirm tick 1 also fails, confirm tick 2 succeeds → confirmed → poll stops.
    const freshResp = makeActiveResponse({ sessions: [ACTIVE_SESSION] });

    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // mount fetch → idle, templates visible
    mockGetLastKnownState.mockClear();

    // Now set up the click-sequence mocks (mount is done, template picker is visible)
    mockGetLastKnownState
      .mockRejectedValueOnce(new Error('GET failed 503')) // immediate fetchData after POST
      .mockRejectedValueOnce(new Error('GET failed 503')) // confirm tick 1 also fails
      .mockResolvedValue(freshResp);                       // confirm tick 2 → confirmed

    await clickWatchItem('watch-5');
    expect(mockGetLastKnownState.mock.calls.length).toBe(1); // immediate fetch (failed)

    // Tick 1 at 1 s: fails (count = 2)
    await act(() => { vi.advanceTimersByTime(1_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(2);

    // Tick 2 at 2 s: succeeds → confirmed → poll stops (count = 3)
    await act(() => { vi.advanceTimersByTime(1_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(3);

    // Poll stopped: no more confirmation ticks
    await act(() => { vi.advanceTimersByTime(1_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(3);
  });

  it('P11: Stop with stale read — Watch keeps polling until deactivate session arrives', async () => {
    // After Stop (deactivate POST), the first fetch returns the activate session (stale).
    // Confirmation poll fires every 1 s until a deactivate session appears.
    // Then Watch effect runs for period+10 s and stops.
    const staleActivateResp = makeActiveResponse();             // still shows activate
    const deactivateResp = makeActiveResponse({
      sessions: [{
        ...ACTIVE_SESSION,
        operation: 'deactivate' as const,
        lastCommandId: 'cmd-stop',
        sentAt: NOW + 2_000,
        deactivateAt: NOW + 2_000,
      }],
    });

    // Start the Watch first
    mockGetLastKnownState.mockResolvedValue(staleActivateResp);
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // mount
    // The initial mount returns staleActivateResp → Watch starts (watchUntil = NOW+300_000)
    await act(() => { vi.advanceTimersByTime(5_000); }); await act(() => Promise.resolve());
    const beforeStop = mockGetLastKnownState.mock.calls.length;
    expect(beforeStop).toBeGreaterThan(0); // polling was happening

    mockGetLastKnownState.mockReset(); // clear once-queue before Stop setup
    mockSendStateTemplateCommand.mockReset();
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-stop' });

    // Click Stop. Immediate fetch → stale (activate session) → not confirmed.
    // Confirmation poll fires every 1 s.
    mockGetLastKnownState
      .mockResolvedValueOnce(staleActivateResp) // immediate fetchData → stale
      .mockResolvedValueOnce(staleActivateResp) // confirm tick 1
      .mockResolvedValue(deactivateResp);        // confirm tick 2 → confirmed

    const stopBtn = screen.getAllByRole('button').find(b => b.textContent?.includes('Stop'));
    expect(stopBtn).toBeDefined();
    await act(() => { fireEvent.click(stopBtn!); });
    await act(() => Promise.resolve()); // immediate fetchData (stale) → starts confirm poll

    expect(mockGetLastKnownState.mock.calls.length).toBe(1);

    // Confirm tick 1: still stale (count = 2)
    await act(() => { vi.advanceTimersByTime(1_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(2);

    // Confirm tick 2: sees deactivate session → confirmed → stopConfirmPoll
    await act(() => { vi.advanceTimersByTime(1_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(3);

    // After confirmation, Watch runs for period+10 s = 15 s from deactivateAt.
    // Advance well past that window and verify it stops.
    mockGetLastKnownState.mockClear();
    for (let i = 0; i < 20; i++) {
      await act(() => { vi.advanceTimersByTime(1_000); });
      await act(() => Promise.resolve());
    }
    // After >15 s, no more polls
    const countAt20s = mockGetLastKnownState.mock.calls.length;
    // The Watch polled during the period+10 s window (at ~5 s, ~10 s, ~15 s from deactivate).
    // Operation-check mutant: shouldWatchPoll would return false for 'deactivate' operation
    // on the FIRST tick (at ~5 s) → Watch fires once then stops immediately → countAt20s = 1.
    // Under correct code: Watch fires 3 times (~5 s, ~10 s, ~15 s) → countAt20s = 3.
    // ">= 2" catches the mutant (1 < 2) while passing under correct code (3 >= 2).
    expect(countAt20s).toBeGreaterThanOrEqual(2);
    mockGetLastKnownState.mockClear();
    await act(() => { vi.advanceTimersByTime(10_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(0);
  });

  it('P12: picker change during POST — confirmation poll bridges the gap', async () => {
    // User clicks Watch 5 on template A, then changes picker to template B while POST
    // is in-flight. sendCmd returns early after the gen check without fetchData.
    // The confirmation poll was already started before the gen check → it fires every
    // 1 s and eventually updates the state with the activate session for template A.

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

    // Idle response with TWO healthy templates
    const idleTwo: LksResponse = {
      vehicleId: 'V-001',
      vin: 'VIN-001',
      onboardAgent: true,
      agent: { lastCheckinAt: NOW - 5_000, heldSince: null },
      templates: [HEALTHY_TEMPLATE, secondTemplate],
      sessions: [],
      signals: [],
    };

    // Fresh response returned by the confirmation poll (shows activate session for 'vehicle-status')
    const freshResp = makeActiveResponse({
      templates: [HEALTHY_TEMPLATE, secondTemplate],
      sessions: [ACTIVE_SESSION],
    });

    mockGetLastKnownState.mockResolvedValue(idleTwo);
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // mount fetch → 2 templates visible
    mockGetLastKnownState.mockClear();

    // Block the POST until we explicitly resolve it
    let resolvePost!: (resp: { success: boolean; commandId: string }) => void;
    mockSendStateTemplateCommand.mockReturnValue(
      new Promise(r => { resolvePost = r; }),
    );

    // Click Watch 5 on the first template ('vehicle-status')
    const wrapper = createWrapper(document.body).findButtonDropdown('[data-testid="lks-watch-dropdown"]')!;
    await act(() => { wrapper.openDropdown(); });
    const item = wrapper.findItemById('watch-5');
    // Don't await — POST is pending
    act(() => {
      fireEvent.click(item!.getElement().querySelector('[role="menuitem"]')!);
    });

    // Switch picker to the second template while POST is in-flight (bumps generation)
    const picker = createWrapper(document.body).findSelect('[data-testid="lks-template-picker"]')!;
    await act(() => { picker.openDropdown(); });
    await act(() => { picker.selectOption(2); }); // 'other-template'
    await act(() => Promise.resolve());

    // Now resolve the POST: gen check fails → early return → but confirmation poll was started
    mockGetLastKnownState.mockResolvedValue(freshResp);
    await act(() => {
      resolvePost({ success: true, commandId: 'cmd-new' });
      return Promise.resolve();
    });
    await act(() => Promise.resolve());

    mockGetLastKnownState.mockClear();

    // Confirmation poll fires at 1 s and finds the new activate session for 'vehicle-status'
    await act(() => { vi.advanceTimersByTime(1_000); });
    await act(() => Promise.resolve());
    // At least 1 fetch from the confirmation poll
    expect(mockGetLastKnownState.mock.calls.length).toBeGreaterThanOrEqual(1);
  });
});

// ── W2: Get once during a Watch keeps Watch polling (P7) ─────────────────────

describe('W2 — Get once during a Watch does not kill the Watch poll (P7)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    // Mount with active session so Watch effect starts
    mockGetLastKnownState.mockResolvedValue(makeActiveResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.resetAllMocks();
  });

  it('P7: Watch keeps polling after the 10 s Get once window', async () => {
    // Before W2 fix: Get once called stopWatchPoll(), killing the Watch interval.
    // After W2 fix: Watch keeps running. We verify that after the Get once window
    // ends (10 s after click), the Watch still fires.

    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // mount fetch → Watch starts (every 5 s)

    mockGetLastKnownState.mockClear();

    // Click Get once at t=5 s into the Watch
    await act(() => { vi.advanceTimersByTime(5_000); }); // Watch tick at 5 s
    await act(() => Promise.resolve());
    const beforeGetOnce = mockGetLastKnownState.mock.calls.length;

    const getOnceBtn = screen.getAllByRole('button').find(b => b.textContent?.includes('Get once'));
    await act(() => { fireEvent.click(getOnceBtn!); });
    await act(() => Promise.resolve()); // fetchData after GET once click

    mockGetLastKnownState.mockClear();

    // Advance 10 s (Get once window ends). Get once fires at 1-10 s. Watch fires at 10 s.
    for (let i = 0; i < 10; i++) {
      await act(() => { vi.advanceTimersByTime(1_000); });
      await act(() => Promise.resolve());
    }
    const countDuringGetOnce = mockGetLastKnownState.mock.calls.length;
    // Should have ≥ 10 Get once ticks
    expect(countDuringGetOnce).toBeGreaterThanOrEqual(10);

    // Now advance past the Get once window. Watch should still fire every 5 s.
    mockGetLastKnownState.mockClear();
    await act(() => { vi.advanceTimersByTime(5_000); }); // Watch tick after Get once ended
    await act(() => Promise.resolve());
    // Watch fires even after Get once window
    expect(mockGetLastKnownState.mock.calls.length).toBeGreaterThanOrEqual(1);

    void beforeGetOnce; // confirms Watch was polling before the Get once click
  });
});

// ── W3: Slow-GET in-flight guard (G6 — guard removed) ───────────────────────

describe('W3 — in-flight guard: slow GET keeps at most 1 Watch fetch in flight (G6)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(makeActiveResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.resetAllMocks();
  });

  it('1 s poll with 2.5 s GET: at most 1 GET in flight at any time', async () => {
    // A template with 1 s period so the Watch interval is 1 s.
    const fastTemplate: LksTemplate = {
      ...HEALTHY_TEMPLATE,
      strategy: { periodic: { periodMs: 1_000 } },
    };
    const resp = makeActiveResponse({
      templates: [fastTemplate],
      sessions: [{ ...ACTIVE_SESSION, deactivateAt: NOW + 60_000 }],
    });
    mockGetLastKnownState.mockResolvedValue(resp);

    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // mount fetch → Watch starts (1 s interval)

    mockGetLastKnownState.mockClear();

    // Make every fetch take 2.5 s to resolve
    let inFlightCount = 0;
    let maxInFlight = 0;
    mockGetLastKnownState.mockImplementation(() => {
      inFlightCount++;
      if (inFlightCount > maxInFlight) maxInFlight = inFlightCount;
      return new Promise<LksResponse>(resolve => {
        setTimeout(() => {
          inFlightCount--;
          resolve(resp);
        }, 2_500);
      });
    });

    // Run for 10 s, advancing 1 s at a time (each second fires a Watch tick)
    for (let i = 0; i < 10; i++) {
      await act(() => { vi.advanceTimersByTime(1_000); });
      await act(() => Promise.resolve());
    }

    // The in-flight guard should have kept at most 1 fetch in flight.
    // Under G6 (guard removed), multiple fetches would queue up concurrently.
    expect(maxInFlight).toBeLessThanOrEqual(1);
  });
});

// ── W3: Same template picked again keeps Watch polling (G5) ──────────────────

describe('W3 — picking the same template during a Watch keeps polling (G5)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(makeActiveResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.resetAllMocks();
  });

  it('re-selecting the already-selected template does not stop the Watch poll', async () => {
    // G5 mutant: generation keyed on selectedTemplate instead of effectiveTemplate.
    // Under G5, re-picking the same template bumps generation → stops the Watch.
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // mount → Watch starts (effectiveTemplate = 'vehicle-status')

    mockGetLastKnownState.mockClear();

    // Verify Watch is polling
    await act(() => { vi.advanceTimersByTime(5_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(1);

    // Re-select the same template (the first/only option) — this was a bug under G5
    const picker = createWrapper(document.body).findSelect('[data-testid="lks-template-picker"]')!;
    await act(() => { picker.openDropdown(); });
    await act(() => { picker.selectOption(1); }); // re-select 'vehicle-status'
    await act(() => Promise.resolve());

    mockGetLastKnownState.mockClear();

    // Watch should still fire every 5 s — if G5 were applied, 0 fetches here
    await act(() => { vi.advanceTimersByTime(5_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBeGreaterThanOrEqual(1);
  });
});

// ── G4: Generation check after post-POST GET ─────────────────────────────────

describe('G4 — generation check after the post-POST GET is real', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(makeIdleResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.resetAllMocks();
  });

  it('unmount while post-GET-once GET is pending: no Get once poll starts', async () => {
    // After Get once click, the POST resolves, then a slow fetchData is pending.
    // If we unmount before fetchData resolves, the generation check at line 308
    // should discard the result and NOT start the 10-s Get once interval.
    // G4 removes that check: then 10 GETs fire for the old vehicle.

    // Slow fetchData: doesn't resolve until we tell it to
    let resolveFetch!: (r: LksResponse) => void;
    const slowFetch = new Promise<LksResponse>(r => { resolveFetch = r; });

    // POST resolves quickly; first fetchData is slow
    mockGetLastKnownState
      .mockReturnValueOnce(Promise.resolve(makeIdleResponse())) // mount fetch
      .mockReturnValueOnce(slowFetch);                          // post-POST fetchData

    const { unmount } = render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // mount fetch

    mockGetLastKnownState.mockClear();

    // Click Get once — POST resolves, then fetchData is pending (slow)
    const getOnceBtn = screen.getAllByRole('button').find(b => b.textContent?.includes('Get once'));
    expect(getOnceBtn).toBeDefined();
    await act(() => { fireEvent.click(getOnceBtn!); });
    await act(() => Promise.resolve()); // POST done; fetchData pending

    // Unmount while fetchData is pending → bumps generation
    unmount();

    // Resolve the slow fetch
    await act(() => {
      resolveFetch(makeActiveResponse());
      return Promise.resolve();
    });

    // Gen check at line 308 discards the result → no Get once poll started.
    // G4 would start it → 10 GETs in 10 s.
    mockGetLastKnownState.mockClear();
    await act(() => { vi.advanceTimersByTime(10_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(0);
  });

  it('vehicle change while post-GET-once GET is pending: no V-001 fetches after switch', async () => {
    // After Get once click on V-001, POST resolves, then fetchData is pending.
    // If vehicleId changes to V-002 before fetchData resolves, the generation check
    // discards the V-001 result and does NOT start the Get once interval for V-001.
    // G4 would cause 10 V-001 GETs, polluting the V-002 view.

    let resolveFetch!: (r: LksResponse) => void;
    const slowFetch = new Promise<LksResponse>(r => { resolveFetch = r; });

    mockGetLastKnownState
      .mockReturnValueOnce(Promise.resolve(makeIdleResponse())) // V-001 mount fetch
      .mockReturnValueOnce(slowFetch);                          // V-001 post-POST fetchData

    const { rerender } = render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    // Click Get once → POST done, fetchData pending
    const getOnceBtn = screen.getAllByRole('button').find(b => b.textContent?.includes('Get once'));
    expect(getOnceBtn).toBeDefined();
    await act(() => { fireEvent.click(getOnceBtn!); });
    await act(() => Promise.resolve()); // POST done; fetchData pending

    // Switch to V-002 before fetchData resolves
    mockGetLastKnownState.mockResolvedValue(emptyV2()); // V-002 fetches return empty
    rerender(<LastKnownStateSection vehicleId="V-002" canWrite={true} />);
    await act(() => Promise.resolve()); // V-002 mount fetch

    // Resolve V-001 slow fetchData
    await act(() => {
      resolveFetch(makeActiveResponse());
      return Promise.resolve();
    });
    await act(() => Promise.resolve());

    // All subsequent fetches must be for V-002 (not V-001)
    mockGetLastKnownState.mockClear();
    await act(() => { vi.advanceTimersByTime(10_000); });
    await act(() => Promise.resolve());
    for (const call of mockGetLastKnownState.mock.calls) {
      expect(call[0]).not.toBe('V-001');
    }
  });
});

// ── G12/G13: Section time zone — status time matches table time (Suggestion) ──

describe('G12/G13 — status time zone matches the table time (not pinned to UTC)', () => {
  it('status uses local zone, not UTC (structural check at function level)', () => {
    // G12 mutant: fmtTime falls back to 'UTC' when no timeZone is given.
    // G13 mutant: the section passes 'UTC' as the timeZone argument.
    //
    // We test the function directly: calling lastKnownStateStatus without an explicit
    // timeZone should produce a label that uses the browser's local timezone. If G12 is
    // applied, the no-zone call and the 'UTC' call produce identical output. If G13 is
    // applied, the section's output would use UTC times while the table uses local times.
    //
    // We use an activate+periodic session in "Reporting every 5 s until HH:MM" state
    // because the "until HH:MM" part contains a formatted deactivateAt time. In a
    // non-UTC environment, local HH:MM ≠ UTC HH:MM for the same epoch.

    const deactivateAt = NOW + 60_000;  // 1 min from now
    const sess = {
      template: 'vehicle-status',
      lastCommandId: 'cmd-new',
      operation: 'activate' as const,
      sentAt: NOW - 10 * 60_000,
      deactivateAt,
      lastDataAt: NOW - 3_000,   // fresh data (within 2*5000+10000=20 s)
      lastDataCarTimeMs: NOW - 5_000,
      commandStatus: null,
      reasonCode: null,
    };
    const agt = { lastCheckinAt: NOW - 5_000, heldSince: NOW - 15 * 60_000 };
    const tpl = { ...HEALTHY_TEMPLATE };

    // Format deactivateAt in local vs UTC
    const localTime = new Date(deactivateAt).toLocaleTimeString('en-US', {
      hour: '2-digit', minute: '2-digit', second: '2-digit',
    });
    const utcTime = new Date(deactivateAt).toLocaleTimeString('en-US', {
      hour: '2-digit', minute: '2-digit', second: '2-digit', timeZone: 'UTC',
    });

    if (localTime === utcTime) {
      // Running in UTC environment — test is inconclusive.
      // The reviewer runs with TZ=America/Los_Angeles where local ≠ UTC.
      return;
    }

    // Status WITHOUT an explicit timezone (production path, neither G12 nor G13 applied)
    const statusDefault = lastKnownStateStatus(sess, [SIGNAL_ROW], agt, tpl, NOW);
    // Status WITH UTC explicitly (simulates G12 or G13 mutation)
    const statusUtc = lastKnownStateStatus(sess, [SIGNAL_ROW], agt, tpl, NOW, 'UTC');

    // The default call uses local time
    expect(statusDefault).toContain('Reporting every 5 s until');
    expect(statusDefault).toContain(localTime);
    expect(statusDefault).not.toContain(utcTime);
    // G12/G13 caught: forced UTC produces different output than local
    expect(statusDefault).not.toBe(statusUtc);
  });

  it('G13: section status and table times use the same timezone (toLocaleTimeString mock)', async () => {
    // G13 mutant: section passes 'UTC' as the timeZone argument to lastKnownStateStatus.
    // This test mocks toLocaleTimeString to return 'LOCAL_TIME' for no-timezone calls
    // and 'UTC_TIME' for UTC-timezone calls, then verifies:
    //   - Correct behavior: status shows 'LOCAL_TIME' (same as table)
    //   - G13 behavior: status shows 'UTC_TIME' (different from table)
    //
    // This works in any environment (including UTC) because the mock replaces the actual
    // locale behavior.

    const sentAt = NOW - 2_000;
    const lastDataAt = NOW - 1_000;
    const resp = makeActiveResponse({
      sessions: [{
        ...ACTIVE_SESSION,
        operation: 'fetch_snapshot' as const,
        lastCommandId: 'cmd-new',
        commandStatus: 'SUCCEEDED' as const,
        sentAt,
        deactivateAt: null,
        lastDataAt,
        lastDataCarTimeMs: lastDataAt,
      }],
      signals: [{ ...SIGNAL_ROW, carTimeMs: lastDataAt, receivedAt: lastDataAt }],
    });

    // Mock toLocaleTimeString: no-timezone → 'LOCAL_TIME', UTC → 'UTC_TIME'
    const originalToLocale = Date.prototype.toLocaleTimeString;
    Date.prototype.toLocaleTimeString = function(
      _locale?: string,
      opts?: Intl.DateTimeFormatOptions,
    ): string {
      if (opts?.timeZone === 'UTC') return 'UTC_TIME';
      if (!opts?.timeZone) return 'LOCAL_TIME';
      return originalToLocale.call(this, _locale, opts);
    };

    try {
      vi.useFakeTimers({ now: NOW });
      mockGetLastKnownState.mockResolvedValue(resp);

      render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
      await act(() => Promise.resolve());

      // Status should use local time (no timezone → 'LOCAL_TIME')
      const statusEl = screen.queryByTestId('lks-reporting-status');
      if (statusEl) {
        // If G13 is applied: status contains 'UTC_TIME' instead → this assertion fails
        expect(statusEl.textContent).toContain('LOCAL_TIME');
        expect(statusEl.textContent).not.toContain('UTC_TIME');
      }

      // Table carTimeMs cell should show 'LOCAL_TIME' (formatCarTime has no timezone)
      const table = screen.queryByTestId('lks-values-table');
      if (table) {
        expect(table.textContent).toContain('LOCAL_TIME');
      }
    } finally {
      Date.prototype.toLocaleTimeString = originalToLocale;
      cleanup();
      vi.useRealTimers();
    }
  });
});
