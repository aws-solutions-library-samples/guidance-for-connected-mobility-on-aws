// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// D1: formatLksTime unit tests
// D2: LastKnownStateSection renders date for a yesterday timestamp
//
// Timezone-independent: timestamps are built from new Date(y, m, d, h, mi, s)
// (local constructor) so same-day comparisons work on any machine.
// Clock fixed with vi.setSystemTime.

import React from 'react';
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { formatLksTime } from '../lastKnownStateStatus';
import LastKnownStateSection, { deploymentLabel } from '../LastKnownStateSection';
import type { LksResponse } from '../../../../../api/lastKnownStateClient';

// ── Mock API client (D2) ─────────────────────────────────────────────────────
const mockGetLastKnownState = vi.fn();
vi.mock('../../../../../api/lastKnownStateClient', () => ({
  getLastKnownState: (vehicleId: string) => mockGetLastKnownState(vehicleId),
  sendStateTemplateCommand: vi.fn(),
}));

// ── Helpers ───────────────────────────────────────────────────────────────────

// Dec 5, 2024 15:00:00 local — "today" for all tests in this file.
const TODAY = new Date(2024, 11, 5, 15, 0, 0);
const TODAY_MS = TODAY.getTime();

// Dec 5 same day 10:30:45
const SAME_DAY_MS = new Date(2024, 11, 5, 10, 30, 45).getTime();
// Dec 4 previous day 16:39:55
const PREV_DAY_MS = new Date(2024, 11, 4, 16, 39, 55).getTime();
// Dec 4 previous year 16:39:55
const PREV_YEAR_MS = new Date(2023, 11, 4, 16, 39, 55).getTime();

// ── D1: formatLksTime unit tests ─────────────────────────────────────────────

describe('formatLksTime — D1', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(TODAY);
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('null → "—"', () => {
    expect(formatLksTime(null, TODAY_MS, true)).toBe('—');
    expect(formatLksTime(null, TODAY_MS, false)).toBe('—');
  });

  it('same local calendar day → time only (no month name)', () => {
    const result = formatLksTime(SAME_DAY_MS, TODAY_MS, true);
    // Should look like "10:30:45 AM" — no month abbreviation
    expect(result).not.toMatch(/Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec/);
    // Should match the toLocaleTimeString output
    const expected = new Date(SAME_DAY_MS).toLocaleTimeString('en-US', {
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
    expect(result).toBe(expected);
  });

  it('same day without seconds — time only, no seconds', () => {
    const result = formatLksTime(SAME_DAY_MS, TODAY_MS, false);
    expect(result).not.toMatch(/Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec/);
    const expected = new Date(SAME_DAY_MS).toLocaleTimeString('en-US', {
      hour: '2-digit',
      minute: '2-digit',
    });
    expect(result).toBe(expected);
  });

  it('previous day → "Dec 4, <time>" (includes month and day)', () => {
    const result = formatLksTime(PREV_DAY_MS, TODAY_MS, true);
    // Must include "Dec" and "4"
    expect(result).toContain('Dec');
    expect(result).toContain('4,');
    // Must NOT contain the year (same year as TODAY)
    expect(result).not.toContain('2024');
    // Must match toLocaleString output
    const expected = new Date(PREV_DAY_MS).toLocaleString('en-US', {
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
    expect(result).toBe(expected);
  });

  it('previous year → includes year "2023" in output', () => {
    const result = formatLksTime(PREV_YEAR_MS, TODAY_MS, false);
    expect(result).toContain('Dec');
    expect(result).toContain('2023');
    // Must match toLocaleString with year
    const expected = new Date(PREV_YEAR_MS).toLocaleString('en-US', {
      month: 'short',
      day: 'numeric',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
    expect(result).toBe(expected);
  });

  it('same day of the month in another month → date shown (review g1 cycle 2 W2)', () => {
    const NOV_5 = new Date(2024, 10, 5, 9, 0, 0).getTime();
    expect(formatLksTime(NOV_5, TODAY_MS, false)).toContain('Nov 5');
  });

  it('same month and day in another year → year shown (review g1 cycle 2 W2)', () => {
    const DEC_5_2023 = new Date(2023, 11, 5, 9, 0, 0).getTime();
    const out = formatLksTime(DEC_5_2023, TODAY_MS, false);
    expect(out).toContain('Dec 5');
    expect(out).toContain('2023');
  });

  it('PENDING "sent" time shows the date when the send was yesterday (review g1 cycle 2 W1)', () => {
    const label = deploymentLabel(
      { name: 't', syncStatus: 'PENDING', sentAt: PREV_DAY_MS, carSyncSince: null, undecodableSignals: [] } as never,
      TODAY_MS,
    );
    expect(label).toContain('Dec 4');
    const today = deploymentLabel(
      { name: 't', syncStatus: 'PENDING', sentAt: SAME_DAY_MS, carSyncSince: null, undecodableSignals: [] } as never,
      TODAY_MS,
    );
    expect(today).not.toContain('Dec');
  });

  it('HEALTHY with carSyncSince 0 → "On the car" (0 = no known time; review g1 cycle 3 S1)', () => {
    const label = deploymentLabel(
      { name: 't', syncStatus: 'HEALTHY', carSyncSince: 0, undecodableSignals: [] } as never,
      TODAY_MS,
    );
    expect(label).toBe('On the car');
  });

  it('previous year with seconds includes year', () => {
    const result = formatLksTime(PREV_YEAR_MS, TODAY_MS, true);
    expect(result).toContain('2023');
  });
});

// ── D2: LastKnownStateSection renders date for a yesterday timestamp ─────────

describe('LastKnownStateSection — D2 date display for yesterday timestamps', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(TODAY);
    mockGetLastKnownState.mockResolvedValue({} as LksResponse);
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  function makeResponse(): LksResponse {
    return {
      vehicleId: 'V-D2',
      vin: 'VIN-D2',
      onboardAgent: true,
      agent: { lastCheckinAt: TODAY_MS - 5_000, heldSince: null },
      templates: [
        {
          name: 'yesterday-tpl',
          syncStatus: 'HEALTHY',
          syncReason: null,
          syncId: 'lks:yesterday-tpl@abc',
          carSyncId: 'lks:yesterday-tpl@abc',
          carSyncSince: PREV_DAY_MS,  // yesterday — should trigger date display
          undecodableSignals: [],
          strategy: { periodic: { periodMs: 5_000 } },
        },
      ],
      sessions: [
        {
          template: 'yesterday-tpl',
          lastCommandId: 'cmd-d2',
          operation: 'activate',
          sentAt: TODAY_MS - 10 * 60_000,
          deactivateAt: TODAY_MS + 5 * 60_000,
          lastDataAt: TODAY_MS - 4_000,
          lastDataCarTimeMs: PREV_DAY_MS,  // yesterday carTime
          commandStatus: null,
          reasonCode: null,
        },
      ],
      signals: [
        {
          signalId: 1,
          name: 'Vehicle.Speed',
          value: 60,
          valueType: 'double',
          carTimeMs: PREV_DAY_MS,  // yesterday — should trigger date display
          receivedAt: TODAY_MS - 4_000,
          template: 'yesterday-tpl',
        },
      ],
    };
  }

  it('values table "Reported by the car at" shows "Dec 4" for a yesterday carTimeMs', async () => {
    mockGetLastKnownState.mockResolvedValue(makeResponse());
    render(<LastKnownStateSection vehicleId="V-D2" canWrite={false} />);
    await act(() => Promise.resolve());
    const table = screen.getByTestId('lks-values-table');
    // The cell should contain the date portion "Dec 4"
    expect(table.textContent).toContain('Dec 4');
    // And should NOT show time-only (no leading month on a time-only result)
    // We verify by checking the date appears at all
  });

  it('templates table "On the car since" label shows "Dec 4" for a yesterday carSyncSince', async () => {
    mockGetLastKnownState.mockResolvedValue(makeResponse());
    render(<LastKnownStateSection vehicleId="V-D2" canWrite={false} />);
    await act(() => Promise.resolve());
    const templatesTable = screen.getByTestId('lks-templates-table');
    // The HEALTHY label should read "On the car since Dec 4, ..."
    expect(templatesTable.textContent).toContain('On the car since');
    expect(templatesTable.textContent).toContain('Dec 4');
  });
});
