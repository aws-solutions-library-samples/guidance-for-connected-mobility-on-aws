// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// FG4.6 — B-W8: CommandsTab reader branch must pass canWrite=false to LKS section.
//
// Mutant to catch: CommandsTab's reader branch passes canWrite={true} to
// LastKnownStateSection (review B-W8).  When templates exist, the action
// buttons must NOT be visible for a read-only caller.

import React from 'react';
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import CommandsTab, { TELEMETRY_POLL_MS } from '../CommandsTab';
import type { VehicleCapabilities } from '../../vehicleCapabilities';
import type { VehicleMetadata } from '../../vehicleDetailTypes';

// ── Mock LKS client: return a response WITH a HEALTHY template ───────────────

vi.mock(
  '../../../../../api/lastKnownStateClient',
  () => ({
    getLastKnownState: () => Promise.resolve({
      vehicleId: 'V-001',
      vin: 'VIN-001',
      onboardAgent: true,
      agent: { lastCheckinAt: Date.now() - 5_000, heldSince: null },
      templates: [
        {
          name: 'vehicle-status',
          syncStatus: 'HEALTHY',
          syncReason: null,
          syncId: 'lks:vehicle-status@abc',
          carSyncId: 'lks:vehicle-status@abc',
          carSyncSince: Date.now() - 60_000,
          undecodableSignals: [],
          signalCount: 5,
          sentAt: Date.now() - 90_000,
          strategy: { periodic: { periodMs: 5_000 } },
        },
      ],
      sessions: [],
      signals: [],
    }),
    sendStateTemplateCommand: () => Promise.resolve({ success: true }),
  }),
);

// ── Stubs ────────────────────────────────────────────────────────────────────

vi.mock(
  '@/components/vehicles/vehicle-detail/RemoteCommandsPanel',
  () => ({ default: () => <div data-testid="stub-rcp" /> }),
);
vi.mock(
  '@/components/vehicles/vehicle-detail/OEM1RemoteCommandsPanel',
  () => ({ default: () => <div data-testid="stub-oem1-rcp" /> }),
);
vi.mock(
  '@/components/vehicles/vehicle-detail/VehicleStatePanel',
  () => ({ default: () => <div data-testid="stub-vsp" /> }),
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

function makeLiveCapabilities(): VehicleCapabilities {
  return {
    fleetKind: 'field',
    liveState: 'live',
    canWrite: false,
    showsLiveValues: true,
    liveActionsReason: null,
    showMoveHistory: false,
    remoteCommands: { enabled: true, reason: null },
    liveDiagnostics: { enabled: true, reason: null },
    scheduleService: { enabled: true, reason: null },
    moveFleet: { enabled: true, reason: null },
    unenroll: { enabled: false, reason: 'not oem1' },
    offersAgent: false,
    agent: { action: 'start', enabled: false, reason: 'not offered' },
  };
}

function makeProps() {
  return {
    vehicleId: 'V-001',
    vehicle: BASE_VEHICLE,
    isOEM1: false,
    canWrite: false,            // ← reader
    latestTelemetry: null,
    onRefreshTelemetry: vi.fn(() => Promise.resolve()),
    capabilities: makeLiveCapabilities(),
  };
}

// ── Tests ─────────────────────────────────────────────────────────────────────

describe('CommandsTab — B-W8: reader branch passes canWrite=false to LKS section', () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { cleanup(); vi.useRealTimers(); vi.clearAllMocks(); });

  it('reader with HEALTHY templates: lks-section present but lks-action-buttons absent', async () => {
    render(<CommandsTab {...makeProps()} />);
    await act(() => Promise.resolve()); // LKS fetch resolves

    // The LKS section must be rendered for read-only callers (D11)
    expect(screen.getByTestId('lks-section')).toBeInTheDocument();

    // The read-only alert must be shown
    expect(screen.getByTestId('commands-read-only')).toBeInTheDocument();

    // The action buttons must NOT be visible — this is the mutant target:
    // if CommandsTab were to pass canWrite={true}, the section would render
    // lks-action-buttons even for a reader, failing this test.
    expect(screen.queryByTestId('lks-action-buttons')).not.toBeInTheDocument();
  });

  it('no telemetry poll for reader even when capabilities.remoteCommands.enabled=true', async () => {
    const props = makeProps();
    render(<CommandsTab {...props} />);
    await act(() => Promise.resolve());
    await act(() => { vi.advanceTimersByTime(TELEMETRY_POLL_MS * 2); });
    expect(props.onRefreshTelemetry).not.toHaveBeenCalled();
  });
});
