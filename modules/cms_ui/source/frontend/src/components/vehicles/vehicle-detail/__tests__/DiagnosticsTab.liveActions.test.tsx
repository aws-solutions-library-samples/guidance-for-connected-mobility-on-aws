// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * W1 regression — DiagnosticsTab liveActions gate is live-state only.
 *
 * Before the fix: liveActions = capabilities?.liveDiagnostics.enabled === true
 *   liveDiagnostics.enabled folds in the role (disabled(READ_ONLY_REASON) for readers),
 *   so a reader on a live connected car got liveActions=false and Run scan disabled.
 *
 * After the fix: liveActions = capabilities != null && capabilities.liveActionsReason === null
 *   liveActionsReason is null iff the car is live. Role does not affect it.
 *   A reader on a live connected car: liveActionsReason=null → liveActions=true → enabled. ✓
 *
 * Tests run through the REAL DiagnosticsTab → VehicleDiagnosticsPanel →
 * DiagnosticsHealthStrip chain to prove the gate reaches the button.
 */

import React from 'react';
import { render, screen } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

// ── Module mocks ─────────────────────────────────────────────────────────────

const mockUseUserRole = vi.fn();
vi.mock('@/auth/useUserRole', () => ({
  useUserRole: (...args: unknown[]) => mockUseUserRole(...args),
}));

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({
    getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }),
    user: { username: 'reader@example.com', email: 'reader@example.com', groups: [], roles: [] },
  }),
}));

vi.mock('@/config/api', () => ({
  getApiEndpoint: () => 'http://localhost/',
  getRuntimeConfig: () => ({ apiEndpoint: 'http://localhost/' }),
}));

vi.mock('@/utils/simulation-config', () => ({
  getSimulationApiUrl: (p: string) => `http://localhost/api/simulation${p}`,
  getSimulationApiBase: () => 'http://localhost',
  getSimulationMode: () => 'local',
  isCloudSimAvailable: () => false,
  setSimulationMode: () => {},
}));

vi.mock('@/utils/authFetch', () => ({ authFetch: vi.fn() }));

vi.mock('@/utils/sovdScanClient', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/sovdScanClient')>();
  return {
    ...actual,
    startFullScan: vi.fn(),
    fetchLatestSovdCommand: vi.fn(),
    fetchRoutines: vi.fn(),
    runRoutineInSession: vi.fn(),
    fetchSessionCommands: vi.fn(),
    fetchAllSovdCommands: vi.fn(),
    fetchEventCatalog: vi.fn(),
    fetchDtcSuggestedRoutines: vi.fn(),
  };
});

vi.mock('@/hooks/useDealerOptions', () => ({
  useDealerOptions: vi.fn(() => ({ options: [], loading: false, error: undefined })),
  dealerPlaceholder: vi.fn(() => 'Select a dealership'),
}));

// ── Deferred imports ──────────────────────────────────────────────────────────

import DiagnosticsTab from '@/components/vehicles/vehicle-detail/tabs/DiagnosticsTab';
import type { VehicleCapabilities } from '@/components/vehicles/vehicle-detail/vehicleCapabilities';
import { NOT_LIVE_REASON, OFF_DUTY_REASON } from '@/components/vehicles/vehicle-detail/vehicleCapabilities';
import type { VehicleMetadata } from '@/components/vehicles/vehicle-detail/vehicleDetailTypes';

// ── Fixtures ──────────────────────────────────────────────────────────────────

const BASE_VEHICLE: VehicleMetadata = {
  vehicleId: 'VEH-W1-001',
  vin: 'WVW-W1-001',
  make: 'Meridian',
  model: 'Trailwind',
  year: 2024,
  connectionStatus: 'connected',
  classification: 'onboard',
  fleetId: 'fleet-w1-test',
} as VehicleMetadata;

/** capabilities for a LIVE car — liveActionsReason=null. */
function liveCaps(canWrite: boolean): VehicleCapabilities {
  return {
    fleetKind: 'field',
    liveState: 'live',
    canWrite,
    showsLiveValues: true,
    liveActionsReason: null,
    showMoveHistory: false,
    remoteCommands: { enabled: canWrite, reason: canWrite ? null : 'read-only' },
    liveDiagnostics: { enabled: canWrite, reason: canWrite ? null : 'read-only' },
    scheduleService: { enabled: canWrite, reason: canWrite ? null : 'read-only' },
    moveFleet: { enabled: canWrite, reason: canWrite ? null : 'read-only' },
    unenroll: { enabled: false, reason: 'not OEM1' },
    // Start/Stop agent is the page header's, not this tab's; it doesn't read these two.
    offersAgent: false,
    agent: { action: 'start', enabled: false, reason: 'not offered' },
  };
}

/** capabilities for a HISTORY-ONLY car — liveActionsReason=NOT_LIVE_REASON. */
function histCaps(canWrite: boolean): VehicleCapabilities {
  return {
    fleetKind: 'field',
    liveState: 'history-only',
    canWrite,
    showsLiveValues: false,
    liveActionsReason: NOT_LIVE_REASON,
    showMoveHistory: false,
    remoteCommands: { enabled: false, reason: NOT_LIVE_REASON },
    liveDiagnostics: { enabled: false, reason: NOT_LIVE_REASON },
    scheduleService: { enabled: canWrite, reason: canWrite ? null : 'read-only' },
    moveFleet: { enabled: canWrite, reason: canWrite ? null : 'read-only' },
    unenroll: { enabled: false, reason: 'not OEM1' },
    offersAgent: false,
    agent: { action: 'start', enabled: false, reason: 'not offered' },
  };
}

// ── Setup ─────────────────────────────────────────────────────────────────────

const READER_ROLE = { isAdmin: false, isOperator: false, fleetIds: [] };
const WRITER_ROLE = { isAdmin: false, isOperator: true, fleetIds: ['fleet-w1-test'] };

beforeEach(() => {
  vi.useFakeTimers();
  // Stub fetch so VehicleDTCsTable (expanded inside VehicleDiagnosticsPanel) doesn't
  // hit real network when the DTC section is rendered.
  vi.spyOn(global, 'fetch').mockResolvedValue({
    ok: true,
    json: () => Promise.resolve({ dtcs: [], total: 0, faults: [], routines: [] }),
  } as Response);
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

// ── Tests ─────────────────────────────────────────────────────────────────────

describe('DiagnosticsTab — W1 liveActions gate (live-state only, not role)', () => {
  /**
   * CORE W1 regression test.
   *
   * A reader (fleet-viewer, canWrite=false) on a live connected car must see
   * Run diagnostic scan ENABLED. Before the fix liveActions folded in the role so
   * readers got liveActions=false and the button was aria-disabled.
   *
   * Mutation target: changing liveActions back to `capabilities?.liveDiagnostics.enabled === true`
   * makes this test FAIL because liveDiagnostics.enabled=false for readers.
   */
  it('W1: reader on live car — Run diagnostic scan is enabled', () => {
    mockUseUserRole.mockReturnValue(READER_ROLE);

    render(
      <DiagnosticsTab
        vehicleId="VEH-W1-001"
        vehicle={BASE_VEHICLE}
        recordedActiveDtcs={undefined}
        capabilities={liveCaps(false)}
      />,
    );

    const scanBtn = screen.getByTestId('health-strip-run-scan-button');
    // Must NOT be aria-disabled — the reader is on a live car and the
    // scan button is a read/INERT action, not a write command.
    expect(scanBtn).not.toHaveAttribute('aria-disabled', 'true');
    expect(scanBtn).not.toBeDisabled();
  });

  it('W1: reader on live car — no diagnostics-not-live alert (reader never sees the alert)', () => {
    mockUseUserRole.mockReturnValue(READER_ROLE);

    render(
      <DiagnosticsTab
        vehicleId="VEH-W1-001"
        vehicle={BASE_VEHICLE}
        recordedActiveDtcs={undefined}
        capabilities={liveCaps(false)}
      />,
    );

    // Alert is gated on canWrite — readers should never see it.
    expect(screen.queryByTestId('diagnostics-not-live')).not.toBeInTheDocument();
  });

  it('writer on live car — Run scan enabled, no alert', () => {
    mockUseUserRole.mockReturnValue(WRITER_ROLE);

    render(
      <DiagnosticsTab
        vehicleId="VEH-W1-001"
        vehicle={BASE_VEHICLE}
        recordedActiveDtcs={undefined}
        capabilities={liveCaps(true)}
      />,
    );

    expect(screen.getByTestId('health-strip-run-scan-button')).not.toHaveAttribute('aria-disabled', 'true');
    expect(screen.queryByTestId('diagnostics-not-live')).not.toBeInTheDocument();
  });

  it('writer on history-only car — Run scan disabled, alert shown with NOT_LIVE_REASON', () => {
    mockUseUserRole.mockReturnValue(WRITER_ROLE);

    render(
      <DiagnosticsTab
        vehicleId="VEH-W1-001"
        vehicle={BASE_VEHICLE}
        recordedActiveDtcs={undefined}
        capabilities={histCaps(true)}
      />,
    );

    // Alert shown with the reason.
    expect(screen.getByTestId('diagnostics-not-live')).toBeInTheDocument();
    expect(screen.getByText(NOT_LIVE_REASON)).toBeInTheDocument();

    // Scan button disabled.
    expect(screen.getByTestId('health-strip-run-scan-button')).toHaveAttribute('aria-disabled', 'true');
  });

  it('reader on history-only car — Run scan disabled, NO alert (reader never sees the alert)', () => {
    mockUseUserRole.mockReturnValue(READER_ROLE);

    render(
      <DiagnosticsTab
        vehicleId="VEH-W1-001"
        vehicle={BASE_VEHICLE}
        recordedActiveDtcs={undefined}
        capabilities={histCaps(false)}
      />,
    );

    // No alert for readers (even when not live).
    expect(screen.queryByTestId('diagnostics-not-live')).not.toBeInTheDocument();

    // Scan button is disabled because the car is not live — liveActions=false.
    expect(screen.getByTestId('health-strip-run-scan-button')).toHaveAttribute('aria-disabled', 'true');
  });

  it('missing capabilities — liveActions=false, alert NOT shown (canWrite=false reader)', () => {
    mockUseUserRole.mockReturnValue(READER_ROLE);

    render(
      <DiagnosticsTab
        vehicleId="VEH-W1-001"
        vehicle={BASE_VEHICLE}
        recordedActiveDtcs={undefined}
        // No capabilities — fail-closed: liveActions=false
      />,
    );

    expect(screen.queryByTestId('diagnostics-not-live')).not.toBeInTheDocument();
    expect(screen.getByTestId('health-strip-run-scan-button')).toHaveAttribute('aria-disabled', 'true');
  });

  it('writer + off-duty car — alert shows OFF_DUTY_REASON', () => {
    mockUseUserRole.mockReturnValue(WRITER_ROLE);

    const offDutyCaps: VehicleCapabilities = {
      fleetKind: 'field',
      liveState: 'live-off-duty',
      canWrite: true,
      showsLiveValues: false,
      liveActionsReason: OFF_DUTY_REASON,
      showMoveHistory: false,
      remoteCommands: { enabled: false, reason: OFF_DUTY_REASON },
      liveDiagnostics: { enabled: false, reason: OFF_DUTY_REASON },
      scheduleService: { enabled: true, reason: null },
      moveFleet: { enabled: true, reason: null },
      unenroll: { enabled: false, reason: 'not OEM1' },
      offersAgent: false,
      agent: { action: 'start', enabled: false, reason: 'not offered' },
    };

    render(
      <DiagnosticsTab
        vehicleId="VEH-W1-001"
        vehicle={BASE_VEHICLE}
        recordedActiveDtcs={undefined}
        capabilities={offDutyCaps}
      />,
    );

    expect(screen.getByTestId('diagnostics-not-live')).toBeInTheDocument();
    expect(screen.getByText(OFF_DUTY_REASON)).toBeInTheDocument();
  });
});
