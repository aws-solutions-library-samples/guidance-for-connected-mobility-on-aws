// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Tests for LastKnownStateSection (spec 2026-12-01-fwe-last-known-state § D11).
//
// Covers:
//  - Renders "needs agent" message when onboardAgent=false
//  - Renders "hasn't checked in" message when no templates/sessions/signals
//  - Shows template picker from templates list
//  - Values table rendered from signals
//  - Templates on this car table with deployment labels
//  - Reporting status uses lastKnownStateStatus output
//  - Buttons hidden when canWrite=false
//  - Buttons present when canWrite=true
//  - Get once: polls once/sec for 10 s after command
//  - Fetch error shown in alert
//  - Command error shown in alert

import React from 'react';
import { act, cleanup, render, screen, fireEvent } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import LastKnownStateSection, { GET_ONCE_POLL_SECS } from '../LastKnownStateSection';
import type { LksResponse } from '../../../../../api/lastKnownStateClient';

// ── Mock the API client ───────────────────────────────────────────────────────

const mockGetLastKnownState = vi.fn();
const mockSendStateTemplateCommand = vi.fn();

vi.mock('../../../../../api/lastKnownStateClient', () => ({
  getLastKnownState: (vehicleId: string) => mockGetLastKnownState(vehicleId),
  sendStateTemplateCommand: (vehicleId: string, body: unknown) =>
    mockSendStateTemplateCommand(vehicleId, body),
}));

// ── Fixtures ──────────────────────────────────────────────────────────────────

const NOW = 1_700_000_000_000;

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

function fullResponse(): LksResponse {
  return {
    vehicleId: 'V-001',
    vin: 'VIN-001',
    onboardAgent: true,
    // heldSince BEFORE sentAt so we don't trigger the agent-restart path
    agent: { lastCheckinAt: NOW - 5_000, heldSince: NOW - 15 * 60_000 },
    templates: [
      {
        name: 'vehicle-status',
        syncStatus: 'HEALTHY',
        syncReason: null,
        syncId: 'lks:vehicle-status@abc123def456',
        carSyncId: 'lks:vehicle-status@abc123def456',
        carSyncSince: NOW - 60_000,
        undecodableSignals: [],
        strategy: { periodic: { periodMs: 5_000 } },
      },
    ],
    sessions: [
      {
        template: 'vehicle-status',
        lastCommandId: 'cmd-001',
        operation: 'activate',
        sentAt: NOW - 10 * 60_000,
        deactivateAt: NOW + 5 * 60_000,
        lastDataAt: NOW - 4_000,  // fresh data (within 2*5000+10000=20s)
        lastDataCarTimeMs: NOW - 5_000,
        commandStatus: null,
        reasonCode: null,
      },
    ],
    signals: [
      { signalId: 66, name: 'Vehicle.Speed', value: 65, valueType: 'double', carTimeMs: NOW - 5_000, receivedAt: NOW - 4_000, template: 'vehicle-status' },
      { signalId: 243, name: 'Vehicle.TraveledDistance', value: 48000, valueType: 'double', carTimeMs: NOW - 5_000, receivedAt: NOW - 4_000, template: 'vehicle-status' },
    ],
  };
}

function noAgentResponse(): LksResponse {
  return { ...emptyResponse(), onboardAgent: false };
}

// ── Tests ─────────────────────────────────────────────────────────────────────

describe('LastKnownStateSection', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(emptyResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  // ── Renders at all ────────────────────────────────────────────────────────

  it('renders the section container', async () => {
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    expect(screen.getByTestId('lks-section')).toBeInTheDocument();
  });

  // ── No agent ─────────────────────────────────────────────────────────────

  it('shows needs-agent message when onboardAgent=false', async () => {
    mockGetLastKnownState.mockResolvedValue(noAgentResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    expect(screen.getByTestId('lks-no-agent')).toBeInTheDocument();
    expect(screen.getByTestId('lks-no-agent').textContent).toContain('FleetWise Edge Agent');
  });

  it('does NOT show needs-agent message when onboardAgent=true', async () => {
    mockGetLastKnownState.mockResolvedValue(emptyResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    expect(screen.queryByTestId('lks-no-agent')).not.toBeInTheDocument();
  });

  // ── No check-in ───────────────────────────────────────────────────────────

  it('shows no-checkin message when onboardAgent=true but no templates/sessions/signals', async () => {
    mockGetLastKnownState.mockResolvedValue(emptyResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    expect(screen.getByTestId('lks-no-checkin')).toBeInTheDocument();
    expect(screen.getByTestId('lks-no-checkin').textContent).toContain("hasn't checked in");
  });

  it('does NOT show no-checkin message when templates exist', async () => {
    mockGetLastKnownState.mockResolvedValue(fullResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    expect(screen.queryByTestId('lks-no-checkin')).not.toBeInTheDocument();
  });

  // ── Template picker ───────────────────────────────────────────────────────

  it('shows template picker when templates are present', async () => {
    mockGetLastKnownState.mockResolvedValue(fullResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    expect(screen.getByTestId('lks-template-picker')).toBeInTheDocument();
  });

  it('does NOT show template picker when no templates', async () => {
    mockGetLastKnownState.mockResolvedValue(emptyResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    expect(screen.queryByTestId('lks-template-picker')).not.toBeInTheDocument();
  });

  // ── Write gate ────────────────────────────────────────────────────────────

  it('shows action buttons when canWrite=true', async () => {
    mockGetLastKnownState.mockResolvedValue(fullResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    expect(screen.getByTestId('lks-action-buttons')).toBeInTheDocument();
  });

  it('hides action buttons when canWrite=false', async () => {
    mockGetLastKnownState.mockResolvedValue(fullResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={false} />);
    await act(() => Promise.resolve());
    expect(screen.queryByTestId('lks-action-buttons')).not.toBeInTheDocument();
  });

  // ── Values table ──────────────────────────────────────────────────────────

  it('renders values table with signal rows', async () => {
    mockGetLastKnownState.mockResolvedValue(fullResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    expect(screen.getByTestId('lks-values-table')).toBeInTheDocument();
    expect(screen.getByText('Vehicle.Speed')).toBeInTheDocument();
    expect(screen.getByText('Vehicle.TraveledDistance')).toBeInTheDocument();
  });

  it('does NOT render values table when no signals for selected template', async () => {
    mockGetLastKnownState.mockResolvedValue(emptyResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    expect(screen.queryByTestId('lks-values-table')).not.toBeInTheDocument();
  });

  // ── Templates table ───────────────────────────────────────────────────────

  it('renders templates table when templates present', async () => {
    mockGetLastKnownState.mockResolvedValue(fullResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    const templatesTable = screen.getByTestId('lks-templates-table');
    expect(templatesTable).toBeInTheDocument();
    // The table should have a row with the template name
    expect(templatesTable.textContent).toContain('vehicle-status');
  });

  it('does NOT render templates table when no templates', async () => {
    mockGetLastKnownState.mockResolvedValue(emptyResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    expect(screen.queryByTestId('lks-templates-table')).not.toBeInTheDocument();
  });

  // ── Reporting status ──────────────────────────────────────────────────────

  it('renders reporting status derived from session+signals+agent+template', async () => {
    // The session is an active periodic watch with fresh data → "Reporting every..."
    mockGetLastKnownState.mockResolvedValue(fullResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    const status = screen.getByTestId('lks-reporting-status');
    expect(status).toBeInTheDocument();
    expect(status.textContent).toContain('Reporting every 5 s until');
  });

  // ── Fetch error ───────────────────────────────────────────────────────────

  it('shows fetch error when getLastKnownState throws', async () => {
    mockGetLastKnownState.mockRejectedValue(new Error('Network error'));
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    expect(screen.getByTestId('lks-fetch-error')).toBeInTheDocument();
    expect(screen.getByTestId('lks-fetch-error').textContent).toContain('Network error');
  });

  // ── Get Once polling ──────────────────────────────────────────────────────

  it('polls once per second for GET_ONCE_POLL_SECS after Get Once command', async () => {
    mockGetLastKnownState.mockResolvedValue(fullResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve()); // initial fetch

    // Reset the mock count after the initial render fetch
    mockGetLastKnownState.mockClear();
    mockGetLastKnownState.mockResolvedValue(fullResponse());

    // Find and click the Get Once button via the button group's first button
    // The ButtonGroup renders buttons; we find by text
    const getOnceBtn = screen.getAllByRole('button').find(b => b.textContent?.includes('Get once'));
    expect(getOnceBtn).toBeDefined();

    await act(() => {
      fireEvent.click(getOnceBtn!);
    });
    await act(() => Promise.resolve()); // sendCmd + fetchData after command

    // Advance clock GET_ONCE_POLL_SECS times (1s each)
    for (let i = 0; i < GET_ONCE_POLL_SECS; i++) {
      await act(() => {
        vi.advanceTimersByTime(1_000);
      });
      await act(() => Promise.resolve());
    }

    // Should have fetched: 1 (after command) + GET_ONCE_POLL_SECS times
    expect(mockGetLastKnownState.mock.calls.length).toBeGreaterThanOrEqual(GET_ONCE_POLL_SECS);
  });

  it('stops polling after GET_ONCE_POLL_SECS seconds', async () => {
    // Use a fixture with templates but no active session so the Watch effect is idle.
    // W2 fix: Get once no longer calls stopWatchPoll, so a concurrent Watch would fire.
    // This test only verifies that Get once itself stops; P7 tests Watch+Get once together.
    const noSession = { ...fullResponse(), sessions: [] };
    mockGetLastKnownState.mockResolvedValue(noSession);
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    mockGetLastKnownState.mockClear();
    mockGetLastKnownState.mockResolvedValue(noSession);

    const getOnceBtn = screen.getAllByRole('button').find(b => b.textContent?.includes('Get once'));
    await act(() => { fireEvent.click(getOnceBtn!); });
    await act(() => Promise.resolve());

    // Advance well past the poll window
    for (let i = 0; i < GET_ONCE_POLL_SECS + 5; i++) {
      await act(() => { vi.advanceTimersByTime(1_000); });
      await act(() => Promise.resolve());
    }

    const countAfterStop = mockGetLastKnownState.mock.calls.length;

    // Advance further — no more Get once calls (and no Watch since session is idle)
    await act(() => { vi.advanceTimersByTime(10_000); });
    await act(() => Promise.resolve());

    expect(mockGetLastKnownState.mock.calls.length).toBe(countAfterStop);
  });

  // ── Command error ─────────────────────────────────────────────────────────

  it('shows command error when sendStateTemplateCommand throws', async () => {
    mockGetLastKnownState.mockResolvedValue(fullResponse());
    mockSendStateTemplateCommand.mockRejectedValue(new Error('Command failed'));
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    const getOnceBtn = screen.getAllByRole('button').find(b => b.textContent?.includes('Get once'));
    await act(() => { fireEvent.click(getOnceBtn!); });
    await act(() => Promise.resolve());

    expect(screen.getByTestId('lks-command-error')).toBeInTheDocument();
    expect(screen.getByTestId('lks-command-error').textContent).toContain('Command failed');
  });
});

// ── FG4.2 additions ───────────────────────────────────────────────────────────

describe('LastKnownStateSection — FG4.2 fixes', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
    mockGetLastKnownState.mockResolvedValue(emptyResponse());
    mockSendStateTemplateCommand.mockResolvedValue({ success: true, commandId: 'cmd-new' });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  // ── Read-only callers still see the section ──────────────────────────────

  it('canWrite=false: section mounts and shows picker when templates present', async () => {
    mockGetLastKnownState.mockResolvedValue(fullResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={false} />);
    await act(() => Promise.resolve());
    expect(screen.getByTestId('lks-section')).toBeInTheDocument();
    expect(screen.getByTestId('lks-template-picker')).toBeInTheDocument();
  });

  it('canWrite=false: values table is shown', async () => {
    mockGetLastKnownState.mockResolvedValue(fullResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={false} />);
    await act(() => Promise.resolve());
    expect(screen.getByTestId('lks-values-table')).toBeInTheDocument();
  });

  it('canWrite=false: action buttons are hidden', async () => {
    mockGetLastKnownState.mockResolvedValue(fullResponse());
    render(<LastKnownStateSection vehicleId="V-001" canWrite={false} />);
    await act(() => Promise.resolve());
    expect(screen.queryByTestId('lks-action-buttons')).not.toBeInTheDocument();
  });

  // ── Picker shows only HEALTHY templates ──────────────────────────────────

  it('picker excludes PENDING templates (only HEALTHY listed)', async () => {
    const resp = fullResponse();
    // Add a PENDING template alongside the HEALTHY one
    resp.templates.push({
      name: 'pending-tpl',
      syncStatus: 'PENDING',
      syncReason: null,
      syncId: 'lks:pending-tpl@pendingid0001',
      carSyncId: null,
      carSyncSince: null,
      undecodableSignals: [],
      sentAt: NOW - 30_000,
      strategy: { periodic: { periodMs: 5_000 } },
    });
    mockGetLastKnownState.mockResolvedValue(resp);
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    // The picker is present (HEALTHY template) but the PENDING one must not appear in it.
    // We verify by checking that the picker options don't include 'pending-tpl'.
    // The templates table may show it, but the picker must not.
    const picker = screen.getByTestId('lks-template-picker');
    // The picker shows only the HEALTHY template name
    expect(picker.textContent).toContain('vehicle-status');
    expect(picker.textContent).not.toContain('pending-tpl');
  });

  it('picker shows no options when no HEALTHY templates exist', async () => {
    // Only a PENDING template — picker should be absent (no HEALTHY templates)
    const resp = emptyResponse();
    resp.templates.push({
      name: 'only-pending',
      syncStatus: 'PENDING',
      syncReason: null,
      syncId: 'lks:only-pending@abc',
      carSyncId: null,
      carSyncSince: null,
      undecodableSignals: [],
      sentAt: NOW - 10_000,
      strategy: null,
    });
    resp.onboardAgent = true;
    mockGetLastKnownState.mockResolvedValue(resp);
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    // No picker — no HEALTHY templates
    expect(screen.queryByTestId('lks-template-picker')).not.toBeInTheDocument();
  });

  // ── PENDING label uses sentAt, not carSyncSince ──────────────────────────

  it('PENDING deployment label uses sentAt time, not carSyncSince', async () => {
    // sentAt = 30 min ago; carSyncSince = 5 min ago (they differ)
    const sentAt = NOW - 30 * 60_000;
    const carSyncSince = NOW - 5 * 60_000;
    const resp = fullResponse();
    resp.templates = [
      {
        name: 'pending-tpl',
        syncStatus: 'PENDING',
        syncReason: null,
        syncId: 'lks:pending-tpl@xyz',
        carSyncId: null,
        carSyncSince,
        undecodableSignals: [],
        sentAt,
        strategy: null,
      },
    ];
    resp.sessions = [];
    resp.signals = [];
    mockGetLastKnownState.mockResolvedValue(resp);
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());

    const templatesTable = screen.getByTestId('lks-templates-table');
    // The PENDING row should include the sentAt time formatted as HH:MM
    const sentTimeStr = new Date(sentAt).toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit' });
    const carSyncStr = new Date(carSyncSince).toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit' });
    expect(templatesTable.textContent).toContain(sentTimeStr);
    // Must NOT use carSyncSince time
    expect(templatesTable.textContent).not.toContain(carSyncStr);
  });

  // ── undecodableSignals as list → "N of M signals" label ──────────────────

  it('HEALTHY label shows "N of M signals" when signalCount available', async () => {
    const resp = fullResponse();
    resp.templates[0] = {
      ...resp.templates[0],
      undecodableSignals: [101, 202],
      signalCount: 10,
      carSyncSince: NOW - 60_000,
    };
    mockGetLastKnownState.mockResolvedValue(resp);
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    const templatesTable = screen.getByTestId('lks-templates-table');
    expect(templatesTable.textContent).toContain("the car can't decode 2 of 10 signals");
  });

  it('HEALTHY label shows "N signals" when signalCount not available', async () => {
    const resp = fullResponse();
    resp.templates[0] = {
      ...resp.templates[0],
      undecodableSignals: [101, 202, 303],
      signalCount: undefined,
    };
    mockGetLastKnownState.mockResolvedValue(resp);
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    const templatesTable = screen.getByTestId('lks-templates-table');
    expect(templatesTable.textContent).toContain("the car can't decode 3 signals");
  });

  it('HEALTHY label has no undecodable note when list is empty', async () => {
    const resp = fullResponse();
    resp.templates[0] = {
      ...resp.templates[0],
      undecodableSignals: [],
      signalCount: 10,
    };
    mockGetLastKnownState.mockResolvedValue(resp);
    render(<LastKnownStateSection vehicleId="V-001" canWrite={true} />);
    await act(() => Promise.resolve());
    const templatesTable = screen.getByTestId('lks-templates-table');
    expect(templatesTable.textContent).not.toContain("can't decode");
  });
});
