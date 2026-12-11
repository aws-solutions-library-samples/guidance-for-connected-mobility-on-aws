// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// RED-PHASE: CommandsTab capabilities gate (spec 2026-09-30-cms-vehicle-detail-ia).
//
// These tests encode the contract that CommandsTab reads `capabilities.remoteCommands`
// before deciding whether to show the alert, render the panel, and start the poll:
//
//   1. reader (!canWrite)          → unchanged read-only alert; no poll.
//   2. live writer (enabled=true)  → no commands-not-live alert; poll runs; panel not disabled.
//   3. history-only writer         → commands-not-live alert; panel disabled=true; no poll.
//   4. off-duty writer             → commands-not-live alert with OFF_DUTY_REASON text.
//   5. missing capabilities        → treated as history-only; commands-not-live shown.
//   6. OEM1 history-only writer    → commands-not-live alert; OEM1 panel disabled=true.
//
// RED cases before implementation (CommandsTab does not yet check capabilities):
//   - cases 3–6 (alert not rendered, panel not disabled, poll runs for history-only).

import React from 'react';
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import CommandsTab, { TELEMETRY_POLL_MS } from '../CommandsTab';
import { NOT_LIVE_REASON, OFF_DUTY_REASON } from '../../vehicleCapabilities';
import type { VehicleCapabilities } from '../../vehicleCapabilities';
import type { VehicleMetadata } from '../../vehicleDetailTypes';

// ── Mock stubs (LastKnownStateSection makes API calls when mounted) ──────────
vi.mock(
  '../../../../../api/lastKnownStateClient',
  () => ({
    getLastKnownState: () => Promise.resolve({
      vehicleId: 'V-001', vin: 'V-001', onboardAgent: false,
      agent: { lastCheckinAt: null, heldSince: null },
      templates: [], sessions: [], signals: [],
    }),
    sendStateTemplateCommand: () => Promise.resolve({ success: true }),
  }),
);

// ── Stubs that expose the `disabled` prop as a data attribute ────────────────
// Using a module-level variable lets each test read the last prop value.
let lastRcpDisabled: boolean | undefined;
let lastOem1Disabled: boolean | undefined;

vi.mock(
  '@/components/vehicles/vehicle-detail/RemoteCommandsPanel',
  () => ({
    default: (props: { disabled?: boolean }) => {
      lastRcpDisabled = props.disabled;
      return <div data-testid="stub-rcp" data-disabled={String(Boolean(props.disabled))} />;
    },
  }),
);
vi.mock(
  '@/components/vehicles/vehicle-detail/OEM1RemoteCommandsPanel',
  () => ({
    default: (props: { disabled?: boolean }) => {
      lastOem1Disabled = props.disabled;
      return <div data-testid="stub-oem1-rcp" data-disabled={String(Boolean(props.disabled))} />;
    },
  }),
);
vi.mock(
  '@/components/vehicles/vehicle-detail/VehicleStatePanel',
  () => ({ default: () => <div data-testid="stub-vehicle-state" /> }),
);

// ── Fixtures ─────────────────────────────────────────────────────────────────

const BASE_VEHICLE: VehicleMetadata = {
  vehicleId: 'V-001',
  vin: 'V-001',
  make: 'Meridian',
  model: 'Trailwind',
  year: 2024,
  connectionStatus: 'connected',
  classification: 'onboard',
  fleetId: 'fleet-meridian-001',
} as VehicleMetadata;

function makeCapabilities(enabled: boolean, reason: string | null = NOT_LIVE_REASON): VehicleCapabilities {
  return {
    fleetKind: 'field',
    liveState: enabled ? 'live' : 'history-only',
    canWrite: true,
    showsLiveValues: enabled,
    liveActionsReason: enabled ? null : reason,
    showMoveHistory: false,
    remoteCommands: { enabled, reason: enabled ? null : reason },
    liveDiagnostics: { enabled, reason: enabled ? null : reason },
    scheduleService: { enabled: true, reason: null },
    moveFleet: { enabled: true, reason: null },
    unenroll: { enabled: false, reason: 'unenroll requires OEM1' },
    // Start/Stop agent is the page header's, not this tab's; it doesn't read these two.
    offersAgent: false,
    agent: { action: 'start', enabled: false, reason: 'not offered' },
  };
}

function makeProps(
  overrides: Partial<{
    canWrite: boolean;
    isOEM1: boolean;
    capabilities: VehicleCapabilities | undefined;
  }> = {},
) {
  const refresh = vi.fn(() => Promise.resolve());
  return {
    vehicleId: 'V-001',
    vehicle: BASE_VEHICLE,
    isOEM1: false,
    canWrite: true,
    latestTelemetry: null,
    onRefreshTelemetry: refresh,
    capabilities: makeCapabilities(true),
    ...overrides,
  };
}

// ── Tests ─────────────────────────────────────────────────────────────────────

describe('CommandsTab — capabilities gate', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    lastRcpDisabled = undefined;
    lastOem1Disabled = undefined;
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  // ── Case 1: Reader (canWrite=false) ──────────────────────────────────────

  it('reader: shows commands-read-only alert; no commands-not-live; no poll', async () => {
    const props = makeProps({ canWrite: false, capabilities: makeCapabilities(true) });
    render(<CommandsTab {...props} />);

    expect(screen.getByTestId('commands-read-only')).toBeInTheDocument();
    expect(screen.queryByTestId('commands-not-live')).not.toBeInTheDocument();

    await act(() => Promise.resolve());
    await act(() => { vi.advanceTimersByTime(TELEMETRY_POLL_MS * 2); });
    expect(props.onRefreshTelemetry).not.toHaveBeenCalled();
  });

  it('reader: LKS section is rendered alongside the read-only alert (D11)', async () => {
    const props = makeProps({ canWrite: false, capabilities: makeCapabilities(true) });
    render(<CommandsTab {...props} />);
    await act(() => Promise.resolve());
    // The commands-read-only alert must still be there
    expect(screen.getByTestId('commands-read-only')).toBeInTheDocument();
    // And the LKS section must ALSO be rendered for read-only callers
    expect(screen.getByTestId('lks-section')).toBeInTheDocument();
  });

  // ── Case 2: Live writer (enabled=true) ──────────────────────────────────

  it('live writer: no commands-not-live alert', () => {
    const props = makeProps({ canWrite: true, capabilities: makeCapabilities(true) });
    render(<CommandsTab {...props} />);

    expect(screen.queryByTestId('commands-not-live')).not.toBeInTheDocument();
    expect(screen.queryByTestId('commands-read-only')).not.toBeInTheDocument();
    expect(screen.getByTestId('stub-rcp')).toBeInTheDocument();
  });

  it('live writer: panel is NOT disabled', async () => {
    const props = makeProps({ canWrite: true, capabilities: makeCapabilities(true) });
    render(<CommandsTab {...props} />);

    await act(() => Promise.resolve());
    // RED until implementation: panel currently receives no disabled prop
    expect(screen.getByTestId('stub-rcp')).toHaveAttribute('data-disabled', 'false');
  });

  it('live writer: polls on mount', async () => {
    const props = makeProps({ canWrite: true, capabilities: makeCapabilities(true) });
    render(<CommandsTab {...props} />);

    await act(() => Promise.resolve());
    expect(props.onRefreshTelemetry).toHaveBeenCalledTimes(1);
  });

  // ── Case 3: History-only writer (enabled=false) ──────────────────────────

  it('history-only writer: shows commands-not-live alert with NOT_LIVE_REASON', async () => {
    const props = makeProps({ canWrite: true, capabilities: makeCapabilities(false) });
    render(<CommandsTab {...props} />);

    // RED: CommandsTab does not yet check capabilities
    expect(screen.getByTestId('commands-not-live')).toBeInTheDocument();
    expect(screen.getByText(NOT_LIVE_REASON)).toBeInTheDocument();
  });

  it('history-only writer: still renders the panel (vehicle state visible)', () => {
    const props = makeProps({ canWrite: true, capabilities: makeCapabilities(false) });
    render(<CommandsTab {...props} />);

    // Panel must be present so last-known vehicle state remains visible.
    // RED: panel not shown in current implementation (either not rendered or no disabled prop)
    expect(screen.getByTestId('stub-rcp')).toBeInTheDocument();
  });

  it('history-only writer: panel receives disabled=true', async () => {
    const props = makeProps({ canWrite: true, capabilities: makeCapabilities(false) });
    render(<CommandsTab {...props} />);

    await act(() => Promise.resolve());
    // RED: no disabled prop yet
    expect(screen.getByTestId('stub-rcp')).toHaveAttribute('data-disabled', 'true');
  });

  it('history-only writer: no poll', async () => {
    const props = makeProps({ canWrite: true, capabilities: makeCapabilities(false) });
    render(<CommandsTab {...props} />);

    await act(() => Promise.resolve());
    await act(() => { vi.advanceTimersByTime(TELEMETRY_POLL_MS * 2); });
    // RED: poll currently runs for any canWrite=true, non-OEM1 case
    expect(props.onRefreshTelemetry).not.toHaveBeenCalled();
  });

  // ── Case 4: Off-duty writer ──────────────────────────────────────────────

  it('off-duty writer: shows commands-not-live with OFF_DUTY_REASON', () => {
    const props = makeProps({ canWrite: true, capabilities: makeCapabilities(false, OFF_DUTY_REASON) });
    render(<CommandsTab {...props} />);

    // RED: no alert rendered yet
    expect(screen.getByTestId('commands-not-live')).toBeInTheDocument();
    expect(screen.getByText(OFF_DUTY_REASON)).toBeInTheDocument();
  });

  // ── Case 5: Missing capabilities ────────────────────────────────────────

  it('missing capabilities: treats as not-live; shows commands-not-live with NOT_LIVE_REASON', () => {
    const props = makeProps({ canWrite: true, capabilities: undefined });
    render(<CommandsTab {...props} />);

    // RED: CommandsTab renders normally when capabilities is absent
    expect(screen.getByTestId('commands-not-live')).toBeInTheDocument();
    expect(screen.getByText(NOT_LIVE_REASON)).toBeInTheDocument();
  });

  it('missing capabilities: no poll', async () => {
    const props = makeProps({ canWrite: true, capabilities: undefined });
    render(<CommandsTab {...props} />);

    await act(() => Promise.resolve());
    await act(() => { vi.advanceTimersByTime(TELEMETRY_POLL_MS * 2); });
    // RED: poll currently runs
    expect(props.onRefreshTelemetry).not.toHaveBeenCalled();
  });

  // ── Case 6: OEM1 history-only writer ────────────────────────────────────

  it('OEM1 history-only: shows commands-not-live alert', () => {
    const props = makeProps({ canWrite: true, isOEM1: true, capabilities: makeCapabilities(false) });
    render(<CommandsTab {...props} />);

    // RED: OEM1 branch renders OEM1 panel directly without checking capabilities
    expect(screen.getByTestId('commands-not-live')).toBeInTheDocument();
  });

  it('OEM1 history-only: OEM1 panel receives disabled=true', async () => {
    const props = makeProps({ canWrite: true, isOEM1: true, capabilities: makeCapabilities(false) });
    render(<CommandsTab {...props} />);

    await act(() => Promise.resolve());
    // RED: no disabled prop on OEM1 panel
    expect(screen.getByTestId('stub-oem1-rcp')).toHaveAttribute('data-disabled', 'true');
  });

  it('OEM1 live writer: no alert; OEM1 panel NOT disabled', async () => {
    const props = makeProps({ canWrite: true, isOEM1: true, capabilities: makeCapabilities(true) });
    render(<CommandsTab {...props} />);

    await act(() => Promise.resolve());
    expect(screen.queryByTestId('commands-not-live')).not.toBeInTheDocument();
    // The stub receives disabled=false (or undefined which renders as false)
    expect(screen.getByTestId('stub-oem1-rcp')).toHaveAttribute('data-disabled', 'false');
  });
});

// ── S1: reason Alert must precede the panel ──────────────────────────────────
// Mutant MC moves the Alert below the panel. The order assertion catches it.

describe('CommandsTab — S1: reason Alert precedes the panel', () => {
  beforeEach(() => { vi.useFakeTimers(); lastRcpDisabled = undefined; lastOem1Disabled = undefined; });
  afterEach(() => { cleanup(); vi.useRealTimers(); });

  it('S1 (non-OEM1): commands-not-live Alert appears before stub-rcp in the DOM', () => {
    const props = makeProps({ canWrite: true, capabilities: makeCapabilities(false) });
    const { container } = render(<CommandsTab {...props} />);

    const alert = container.querySelector('[data-testid="commands-not-live"]');
    const panel = container.querySelector('[data-testid="stub-rcp"]');
    expect(alert).not.toBeNull();
    expect(panel).not.toBeNull();

    // Node.DOCUMENT_POSITION_FOLLOWING (4) means panel comes after alert.
    // MC mutation: moves alert AFTER panel → compareDocumentPosition returns PRECEDING → FAIL
    const pos = alert!.compareDocumentPosition(panel!);
    expect(pos & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('S1 (OEM1): commands-not-live Alert appears before stub-oem1-rcp in the DOM', () => {
    const props = makeProps({ canWrite: true, isOEM1: true, capabilities: makeCapabilities(false) });
    const { container } = render(<CommandsTab {...props} />);

    const alert = container.querySelector('[data-testid="commands-not-live"]');
    const panel = container.querySelector('[data-testid="stub-oem1-rcp"]');
    expect(alert).not.toBeNull();
    expect(panel).not.toBeNull();

    const pos = alert!.compareDocumentPosition(panel!);
    expect(pos & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});
