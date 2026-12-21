// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// FG4.6 tests for LastKnownStateSection (review B-C2, B-W5–B-W8, B-S1):
//   B-C2  Watch polling: exact fetch count / spacing; ends after deactivateAt.
//   B-W5  Values table shows ALL signals regardless of selected template.
//   B-W6  Value cell shows the unit.
//   B-W7  "N of M" label from signalCount for every status with undecodable signals.
//   B-W8  Exact sendStateTemplateCommand body per button; reader branch has no
//         lks-action-buttons; deploymentLabel exported and table-tested.
//   B-S1  Generation ref: stale fetch results discarded on vehicle/template change.

import React from 'react';
import { act, cleanup, render, screen, fireEvent } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import LastKnownStateSection, { deploymentLabel } from '../LastKnownStateSection';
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

/** Open the Watch dropdown and click one of its items by id. */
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

// A healthy template with a 5 s period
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

// Active Watch session: deactivateAt = NOW + 5 min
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

function makeResponse(overrides?: Partial<LksResponse>): LksResponse {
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
      {
        signalId: 243,
        name: 'Vehicle.TraveledDistance',
        value: 48000,
        valueType: 'double',
        carTimeMs: NOW - 5_000,
        receivedAt: NOW - 4_000,
        template: 'other-template',   // from a DIFFERENT template
        unit: 'km',
      },
    ],
    ...overrides,
  };
}

function emptyResponse(): LksResponse {
  return {
    vehicleId: 'V-001',
    vin: 'VIN-001',
    onboardAgent: true,
    agent: { lastCheckinAt: NOW - 5_000, heldSince: null },
    templates: [],
    sessions: [],
    signals: [],
  };
}

// ── B-W8: Exact sendStateTemplateCommand bodies ──────────────────────────────

describe('B-W8 — exact sendStateTemplateCommand bodies', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(makeResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  it('Get once sends exact body {command_type, stateTemplate, operation: fetch_snapshot} with no extra fields', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    const btn = screen.getAllByRole('button').find(b => b.textContent?.includes('Get once'));
    await act(() => { fireEvent.click(btn!); });
    await act(() => Promise.resolve());

    expect(mockSendStateTemplateCommand).toHaveBeenCalledOnce();
    const [, body] = mockSendStateTemplateCommand.mock.calls[0];
    expect(body).toEqual({
      command_type: 'state_template',
      stateTemplate: 'vehicle-status',
      operation: 'fetch_snapshot',
    });
    // No deactivateAfterSeconds
    expect(body).not.toHaveProperty('deactivateAfterSeconds');
  });

  it('Watch 1 min sends deactivateAfterSeconds: 60', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    await clickWatchItem('watch-1');

    expect(mockSendStateTemplateCommand).toHaveBeenCalledOnce();
    const [, body] = mockSendStateTemplateCommand.mock.calls[0];
    expect(body).toEqual({
      command_type: 'state_template',
      stateTemplate: 'vehicle-status',
      operation: 'activate',
      deactivateAfterSeconds: 60,
    });
  });

  it('Watch 5 min sends deactivateAfterSeconds: 300', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    await clickWatchItem('watch-5');

    expect(mockSendStateTemplateCommand).toHaveBeenCalledOnce();
    const [, body] = mockSendStateTemplateCommand.mock.calls[0];
    expect(body).toEqual({
      command_type: 'state_template',
      stateTemplate: 'vehicle-status',
      operation: 'activate',
      deactivateAfterSeconds: 300,
    });
  });

  it('Watch 15 min sends deactivateAfterSeconds: 900', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    await clickWatchItem('watch-15');

    expect(mockSendStateTemplateCommand).toHaveBeenCalledOnce();
    const [, body] = mockSendStateTemplateCommand.mock.calls[0];
    expect(body).toEqual({
      command_type: 'state_template',
      stateTemplate: 'vehicle-status',
      operation: 'activate',
      deactivateAfterSeconds: 900,
    });
  });

  it('Stop sends exact body {command_type, stateTemplate, operation: deactivate} with no deactivateAfterSeconds', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    const stopBtn = screen.getAllByRole('button').find(b => b.textContent?.includes('Stop'));
    await act(() => { fireEvent.click(stopBtn!); });
    await act(() => Promise.resolve());

    expect(mockSendStateTemplateCommand).toHaveBeenCalledOnce();
    const [, body] = mockSendStateTemplateCommand.mock.calls[0];
    expect(body).toEqual({
      command_type: 'state_template',
      stateTemplate: 'vehicle-status',
      operation: 'deactivate',
    });
    expect(body).not.toHaveProperty('deactivateAfterSeconds');
  });
});

// ── B-C2 / B-W8: Get once poll count and spacing ────────────────────────────

describe('B-C2 / B-W8 — Get once: exact poll count and 1 s spacing', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(makeResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  it('polls exactly 10 times after Get once then stops (no active Watch)', async () => {
    // Use a fixture with templates but NO active session so the Watch effect is idle.
    // This isolates Get once fetch count from Watch ticks (P7: Get once no longer
    // calls stopWatchPoll, so Watch keeps running if there is one — tested in fg411).
    const idleWithTemplate = makeResponse({ sessions: [] });
    mockGetLastKnownState.mockResolvedValue(idleWithTemplate);

    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // mount fetch

    mockGetLastKnownState.mockClear();

    const getOnceBtn = screen.getAllByRole('button').find(b => b.textContent?.includes('Get once'));
    await act(() => { fireEvent.click(getOnceBtn!); });
    await act(() => Promise.resolve()); // sendCmd + fetchData after command = 1

    expect(mockGetLastKnownState.mock.calls.length).toBe(1);

    // Advance exactly 10 × 1 s — each second fires one poll
    for (let i = 0; i < 10; i++) {
      await act(() => { vi.advanceTimersByTime(1_000); });
      await act(() => Promise.resolve());
    }
    // 1 (after command) + 10 (poll) = 11
    expect(mockGetLastKnownState.mock.calls.length).toBe(11);

    // Advance another 10 s — no additional polls
    await act(() => { vi.advanceTimersByTime(10_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(11);
  });

  it('Get once interval fires every 1 s (not 500 ms)', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    mockGetLastKnownState.mockClear();

    const getOnceBtn = screen.getAllByRole('button').find(b => b.textContent?.includes('Get once'));
    await act(() => { fireEvent.click(getOnceBtn!); });
    await act(() => Promise.resolve()); // fetchData after command = 1

    // Advance 500 ms — should NOT have fired another poll yet
    await act(() => { vi.advanceTimersByTime(500); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(1);

    // Advance another 500 ms (total 1 s) — now one poll fires
    await act(() => { vi.advanceTimersByTime(500); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(2);
  });
});

// ── B-C2 / B-W8: Watch poll count and spacing ────────────────────────────────

describe('B-C2 / B-W8 — Watch polling: count, spacing, and stopping', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(makeResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  it('Watch polls after each 5 s interval while deactivateAt is in the future', async () => {
    // The 5 s period template → watch poll every max(1 s, min(5000, 5000)) = 5 s.
    // W3 fix: use sub-interval assertions so F19 (always 1 s) is caught:
    // — 0 fetches at 1 s and 4.9 s (interval hasn't fired yet)
    // — 1 fetch at 5 s (first tick)
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // mount fetch

    mockGetLastKnownState.mockClear();

    await clickWatchItem('watch-5');
    // fetchData after command = 1 (alreadyConfirmed stops the confirmation poll instantly)
    expect(mockGetLastKnownState.mock.calls.length).toBe(1);

    // At 1 s: should NOT have fired a Watch poll yet (interval is 5 s).
    // Under F19 (always 1 s) this would be 2, catching the mutant.
    await act(() => { vi.advanceTimersByTime(1_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(1);

    // At 4.9 s: still no Watch poll.
    await act(() => { vi.advanceTimersByTime(3_900); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(1);

    // At 5 s: first Watch tick fires.
    await act(() => { vi.advanceTimersByTime(100); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(2);

    // At 10 s: second Watch tick.
    await act(() => { vi.advanceTimersByTime(5_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(3);
  });

  it('Watch does NOT poll at 3000 s interval (B-W8 mutant: 5 min → 3000 s rejected)', async () => {
    // With deactivateAfterSeconds: 300 and periodMs: 5000, deactivateAt = NOW + 300 s.
    // The interval is 5 s. If the mutant changed it to 3000 s, no poll fires in 5 s.
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    mockGetLastKnownState.mockClear();

    await clickWatchItem('watch-5');
    // fetchData after command = 1
    expect(mockGetLastKnownState.mock.calls.length).toBe(1);

    // At 1 s: no tick yet (5 s interval). Under F19 (1 s interval) this would fire.
    await act(() => { vi.advanceTimersByTime(1_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(1);

    // At 5 s: first Watch tick should fire (interval is 5 s, not 3000 s)
    await act(() => { vi.advanceTimersByTime(4_000); });
    await act(() => Promise.resolve());
    // If interval were 3000 s, count would still be 1; if 5 s, count is 2
    expect(mockGetLastKnownState.mock.calls.length).toBe(2);
  });

  it('Watch polling ends after deactivateAt + one period + 10 s', async () => {
    // Active session: deactivateAt = NOW + 300_000 (5 min), period 5 s
    // Poll stops after NOW + 300_000 + 5_000 + 10_000 = NOW + 315_000 ms (315 s)
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    mockGetLastKnownState.mockClear();

    await clickWatchItem('watch-5');
    // fetchData after command = 1

    // Advance to 310 s in 5 s steps (310 / 5 = 62 steps, within poll window)
    for (let i = 0; i < 62; i++) {
      await act(() => { vi.advanceTimersByTime(5_000); });
      await act(() => Promise.resolve());
    }
    // Should still be polling (62 × 5 = 310 s < 315 s)
    const countAt310 = mockGetLastKnownState.mock.calls.length;
    expect(countAt310).toBeGreaterThan(1); // polling happened

    // Advance 10 more s (total 320 s > 315 s) — polling should have stopped
    await act(() => { vi.advanceTimersByTime(10_000); });
    await act(() => Promise.resolve());

    // Advance another 20 s — no new polls
    mockGetLastKnownState.mockClear();
    await act(() => { vi.advanceTimersByTime(20_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(0);
  });

  it('Watch poll stops on Stop command (after period+10 s when deactivate session arrives)', async () => {
    // W1 fix: Stop no longer calls stopWatchPoll(). The confirmation poll for deactivate
    // runs until the backend returns a deactivate session, then the Watch effect
    // naturally stops after deactivateAt + period + 10 s.
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    // Start a Watch; the response has the activate session
    await clickWatchItem('watch-5');

    // Verify Watch is polling
    await act(() => { vi.advanceTimersByTime(5_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBeGreaterThan(0);

    // Set up deactivate response: Stop returned commandId 'cmd-stop', and the GET
    // already shows the deactivate session (consistent backend). deactivateAt = NOW
    // means the Watch effect runs for period+10 s = 15 s more then stops.
    const deactivateResp = makeResponse({
      sessions: [{
        template: 'vehicle-status',
        lastCommandId: 'cmd-stop',
        operation: 'deactivate' as const,
        sentAt: NOW,
        deactivateAt: NOW,
        lastDataAt: null,
        lastDataCarTimeMs: null,
        commandStatus: null,
        reasonCode: null,
      }],
    });
    mockGetLastKnownState.mockResolvedValue(deactivateResp);
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-stop' });

    const stopBtn = screen.getAllByRole('button').find(b => b.textContent?.includes('Stop'));
    await act(() => { fireEvent.click(stopBtn!); });
    await act(() => Promise.resolve()); // fetchData after Stop → alreadyConfirmed → stopConfirmPoll

    // After Stop: Watch effect restarts with watchUntil = NOW. It runs for period+10 s = 15 s.
    // Advance past 20 s and verify the Watch has stopped.
    for (let i = 0; i < 20; i++) {
      await act(() => { vi.advanceTimersByTime(1_000); });
      await act(() => Promise.resolve());
    }
    // Now well past the 15 s window; clear and confirm no more polls.
    mockGetLastKnownState.mockClear();
    await act(() => { vi.advanceTimersByTime(10_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(0);
  });

  it('Watch poll pauses while page is hidden', async () => {
    Object.defineProperty(document, 'visibilityState', {
      value: 'visible', writable: true, configurable: true,
    });

    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    await clickWatchItem('watch-5');

    mockGetLastKnownState.mockClear();

    // Hide page
    Object.defineProperty(document, 'visibilityState', {
      value: 'hidden', writable: true, configurable: true,
    });

    // Advance two intervals — ticks fire but are paused
    await act(() => { vi.advanceTimersByTime(10_000); });
    await act(() => Promise.resolve());
    expect(mockGetLastKnownState.mock.calls.length).toBe(0);

    // Restore visibility
    Object.defineProperty(document, 'visibilityState', {
      value: 'visible', writable: true, configurable: true,
    });
  });
});

// ── B-S1: Generation ref — stale fetches discarded ──────────────────────────

describe('B-S1 — generation ref: stale fetch discarded on vehicle change', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(makeResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  it('stale fetch result is discarded after vehicleId changes', async () => {
    // First render with V-001
    let resolveV001: (v: LksResponse) => void;
    const slowFetch = new Promise<LksResponse>(r => { resolveV001 = r; });
    mockGetLastKnownState.mockReturnValueOnce(slowFetch);

    const { rerender } = render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    // Don't resolve V-001 fetch yet

    // Switch to V-002 (new vehicle)
    mockGetLastKnownState.mockResolvedValue(emptyResponse());
    rerender(<LastKnownStateSection vehicleId="V-002" canWrite={true} />);
    await act(() => Promise.resolve()); // V-002 fetch resolves

    // Now resolve V-001's slow fetch — it should be discarded
    await act(() => {
      resolveV001!(makeResponse());
      return Promise.resolve();
    });

    // The UI should show V-002's empty response (no-checkin message), not V-001's data
    expect(screen.getByTestId('lks-no-checkin')).toBeInTheDocument();
    expect(screen.queryByTestId('lks-values-table')).not.toBeInTheDocument();
  });
});

// ── B-W5: Values table shows ALL signals ────────────────────────────────────

describe('B-W5 — values table shows ALL signals, not just selected template', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(makeResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true });
  });
  afterEach(() => { cleanup(); vi.useRealTimers(); vi.clearAllMocks(); });

  it('shows signals from templates other than the selected one', async () => {
    // makeResponse() has Vehicle.Speed (vehicle-status) AND Vehicle.TraveledDistance (other-template).
    // Only 'vehicle-status' is HEALTHY so it's the selected template.
    // Both signals should appear in the table.
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    const table = screen.getByTestId('lks-values-table');
    expect(table.textContent).toContain('Vehicle.Speed');
    expect(table.textContent).toContain('Vehicle.TraveledDistance');  // from other-template
  });

  it('picker still shows only HEALTHY templates (picker drives commands, not table)', async () => {
    const resp = makeResponse();
    resp.templates.push({
      name: 'other-template',
      syncStatus: 'PENDING',
      syncReason: null,
      syncId: 'lks:other-template@xyz',
      carSyncId: null,
      carSyncSince: null,
      undecodableSignals: [],
      strategy: null,
    });
    mockGetLastKnownState.mockResolvedValue(resp);
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    const picker = screen.getByTestId('lks-template-picker');
    expect(picker.textContent).toContain('vehicle-status');
    expect(picker.textContent).not.toContain('other-template');
  });
});

// ── B-W6: Unit in value cell ─────────────────────────────────────────────────

describe('B-W6 — unit in value cell', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockSendStateTemplateCommand.mockResolvedValue({ success: true });
  });
  afterEach(() => { cleanup(); vi.useRealTimers(); vi.clearAllMocks(); });

  it('value cell shows "65 km/h" when signal has unit', async () => {
    mockGetLastKnownState.mockResolvedValue(makeResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    const table = screen.getByTestId('lks-values-table');
    expect(table.textContent).toContain('65 km/h');
  });

  it('value cell shows bare value when unit is null', async () => {
    const resp = makeResponse();
    resp.signals = [{
      signalId: 66,
      name: 'Vehicle.Speed',
      value: 65,
      valueType: 'double',
      carTimeMs: NOW - 5_000,
      receivedAt: NOW - 4_000,
      template: 'vehicle-status',
      unit: null,
    }];
    mockGetLastKnownState.mockResolvedValue(resp);
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    const table = screen.getByTestId('lks-values-table');
    // Value should appear without trailing space
    expect(table.textContent).toContain('65');
    expect(table.textContent).not.toContain('65 ');
  });

  it('value cell shows bare value when unit is absent', async () => {
    const resp = makeResponse();
    // No unit field at all
    resp.signals = [{
      signalId: 66,
      name: 'Vehicle.Speed',
      value: 42,
      valueType: 'double',
      carTimeMs: NOW - 5_000,
      receivedAt: NOW - 4_000,
      template: 'vehicle-status',
    }];
    mockGetLastKnownState.mockResolvedValue(resp);
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    const table = screen.getByTestId('lks-values-table');
    expect(table.textContent).toContain('42');
  });
});

// ── B-W7 / B-W8: deploymentLabel exported and table-tested ──────────────────

describe('B-W7 / B-W8 — deploymentLabel: every D11 label', () => {
  const sinceMs = 1_700_000_100_000; // some specific time
  const sentMs  = 1_700_000_050_000; // earlier

  function tpl(overrides: Partial<LksTemplate>): LksTemplate {
    return {
      name: 'tpl',
      syncStatus: 'HEALTHY',
      syncReason: null,
      syncId: 'lks:tpl@abc',
      carSyncId: null,
      carSyncSince: null,
      undecodableSignals: [],
      signalCount: undefined,
      sentAt: null,
      strategy: null,
      ...overrides,
    };
  }

  it('NOT_SENT with reason → "Not sent: <reason>"', () => {
    expect(deploymentLabel(tpl({ syncStatus: 'NOT_SENT', syncReason: "no signal in this car's decoder manifest" })))
      .toBe("Not sent: no signal in this car's decoder manifest");
  });

  it('NOT_SENT without reason → "Not sent"', () => {
    expect(deploymentLabel(tpl({ syncStatus: 'NOT_SENT', syncReason: null }))).toBe('Not sent');
  });

  it('HEALTHY with no undecodable, no carSyncSince → "On the car"', () => {
    expect(deploymentLabel(tpl({ syncStatus: 'HEALTHY', carSyncSince: null }))).toBe('On the car');
  });

  it('HEALTHY with carSyncSince → "On the car since HH:MM"', () => {
    // Pass nowMs = sinceMs so formatLksTime sees same-day → time-only (C6 update).
    const label = deploymentLabel(tpl({ syncStatus: 'HEALTHY', carSyncSince: sinceMs }), sinceMs);
    const timeStr = new Date(sinceMs).toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit' });
    expect(label).toBe(`On the car since ${timeStr}`);
  });

  it('HEALTHY with 2 of 10 undecodable → ends with the car-decode note', () => {
    // Pass nowMs = sinceMs so formatLksTime sees same-day → time-only (C6 update).
    const label = deploymentLabel(tpl({
      syncStatus: 'HEALTHY',
      carSyncSince: sinceMs,
      undecodableSignals: [1, 2],
      signalCount: 10,
    }), sinceMs);
    const timeStr = new Date(sinceMs).toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit' });
    expect(label).toBe(`On the car since ${timeStr} — the car can't decode 2 of 10 signals`);
  });

  it("HEALTHY with 2 undecodable, no signalCount → shows 2 signals without of M", () => {
    const label = deploymentLabel(tpl({
      syncStatus: 'HEALTHY',
      carSyncSince: sinceMs,
      undecodableSignals: [1, 2],
      signalCount: undefined,
    }));
    expect(label).toContain("can't decode 2 signals");
    expect(label).not.toContain('of ');
  });

  it('PENDING with sentAt → "Waiting for the car (sent HH:MM)"', () => {
    const label = deploymentLabel(tpl({ syncStatus: 'PENDING', sentAt: sentMs }), sentMs);  // same day: time only
    const timeStr = new Date(sentMs).toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit' });
    expect(label).toBe(`Waiting for the car (sent ${timeStr})`);
  });

  it('PENDING without sentAt → "Waiting for the car"', () => {
    expect(deploymentLabel(tpl({ syncStatus: 'PENDING', sentAt: null }))).toBe('Waiting for the car');
  });

  it('MISSING → "Not confirmed after 3 check-ins"', () => {
    expect(deploymentLabel(tpl({ syncStatus: 'MISSING' }))).toBe('Not confirmed after 3 check-ins');
  });

  it('MISSING with 1 undecodable → appends undecodable note (B-W7: any status)', () => {
    const label = deploymentLabel(tpl({
      syncStatus: 'MISSING',
      undecodableSignals: [5],
      signalCount: 15,
    }));
    expect(label).toBe("Not confirmed after 3 check-ins — the car can't decode 1 of 15 signals");
  });

  it('PENDING with undecodable signals shows the note (B-W7: not only HEALTHY)', () => {
    const label = deploymentLabel(tpl({
      syncStatus: 'PENDING',
      sentAt: sentMs,
      undecodableSignals: [5, 6],
      signalCount: 20,
    }), sentMs);  // same day: time only
    const timeStr = new Date(sentMs).toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit' });
    expect(label).toBe(`Waiting for the car (sent ${timeStr}) — the car can't decode 2 of 20 signals`);
  });

  it('OUTDATED → contains "mismatch"', () => {
    expect(deploymentLabel(tpl({ syncStatus: 'OUTDATED' }))).toContain('mismatch');
  });
});

// ── B-W8: Reader branch in CommandsTab has no lks-action-buttons ─────────────
// (Tested here via LastKnownStateSection directly since CommandsTab wraps it.)

describe('B-W8 — reader branch: lks-action-buttons absent when canWrite=false with templates', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(makeResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true });
  });
  afterEach(() => { cleanup(); vi.useRealTimers(); vi.clearAllMocks(); });

  it('canWrite=false with HEALTHY templates: lks-section present, lks-action-buttons absent', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={false} />);
    await act(() => Promise.resolve());

    expect(screen.getByTestId('lks-section')).toBeInTheDocument();
    expect(screen.getByTestId('lks-template-picker')).toBeInTheDocument();
    expect(screen.queryByTestId('lks-action-buttons')).not.toBeInTheDocument();
  });

  it('canWrite=true with HEALTHY templates: lks-action-buttons is present', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    expect(screen.getByTestId('lks-action-buttons')).toBeInTheDocument();
  });
});
