// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * liveActions gate — panel-level control assertions
 * (issue 2026-10-21-vehicle-page-no-tire-pressure).
 *
 * RED-PHASE: these tests fail until VehicleDiagnosticsPanel, DiagnosticsHealthStrip,
 * and RoutineOffering gain the liveActions prop and its gates.
 *
 * LG1  liveActions=false → health-strip Run scan button is disabled
 * LG2  liveActions=true  → health-strip Run scan button is NOT disabled
 * LG3  liveActions=false → INERT routine Run button is disabled
 * LG4  liveActions=true  → INERT routine Run button is NOT disabled
 * LG5  liveActions=false → session history table still renders (not a live action)
 */

import React from 'react';
import { render, screen } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

// ── Module mocks ─────────────────────────────────────────────────────────────

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({
    getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }),
    user: {
      username: 'operator@example.com',
      email: 'operator@example.com',
      groups: [],
      roles: [],
    },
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

import VehicleDiagnosticsPanel from '@/components/vehicles/vehicle-detail/VehicleDiagnosticsPanel';

// ── Fixtures ──────────────────────────────────────────────────────────────────

const ONE_INERT_ROUTINE = [
  {
    routineId: 'lamp_self_check',
    safetyClass: 'INERT' as const,
    invocable: true,
    precondition: 'Read-only self-test.',
    reason: '',
  },
];

// Empty session props bypass network calls at mount (same pattern as persona tests).
const NO_SESSIONS = { sessionCommands: [], priorSessionCommands: [] };

// ── Setup / teardown ──────────────────────────────────────────────────────────

beforeEach(() => {
  vi.useFakeTimers();
  // W4: stub fetch so VehicleDTCsTable (mounted inside VehicleDiagnosticsPanel when the
  // DTC expandable section is open) does not hit real network and cause
  // "ReferenceError: window is not defined" / "fetch failed" unhandled rejections.
  vi.spyOn(global, 'fetch').mockResolvedValue({
    ok: true,
    json: () => Promise.resolve({ dtcs: [], total: 0, faults: [], routines: [] }),
  } as Response);
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

// ── Tests ─────────────────────────────────────────────────────────────────────

describe('liveActions gate — Run scan button', () => {
  /**
   * LG1 — liveActions=false: Run scan button is disabled.
   *
   * The vehicle is connected (connectionStatus='connected'), which satisfies
   * HARD GATE H.  liveActions=false is the ONLY disabling condition; therefore a
   * still-disabled button proves the liveActions gate exists and is applied.
   */
  it('LG1: Run scan button is disabled when liveActions=false (connected vehicle)', () => {
    render(
      <VehicleDiagnosticsPanel
        vehicleId="V-LG-001"
        connectionStatus="connected"
        canWrite={true}
        liveActions={false}
        {...NO_SESSIONS}
      />,
    );
    const scanBtn = screen.getByTestId('health-strip-run-scan-button');
    // Disabled with a reason: Cloudscape keeps the button focusable (aria-disabled)
    // so the reason can be read, and swallows the click.
    expect(scanBtn).toHaveAttribute('aria-disabled', 'true');
  });

  /**
   * LG2 — liveActions=true: Run scan button is NOT disabled by liveActions.
   *
   * Confirms the gate is conditional, not always-on: a connected vehicle with
   * liveActions=true still has the scan button enabled.
   * (HARD GATE H does not disable it when connectionStatus='connected'.)
   */
  it('LG2: Run scan button is NOT disabled when liveActions=true (connected vehicle)', () => {
    render(
      <VehicleDiagnosticsPanel
        vehicleId="V-LG-001"
        connectionStatus="connected"
        canWrite={true}
        liveActions={true}
        {...NO_SESSIONS}
      />,
    );
    const scanBtn = screen.getByTestId('health-strip-run-scan-button');
    expect(scanBtn).not.toBeDisabled();
  });
});

describe('liveActions gate — INERT routine Run button', () => {
  /**
   * LG3 — liveActions=false: INERT routine Run button is disabled.
   *
   * Running a routine starts a diagnostic session on the vehicle — a live action.
   * With liveActions=false, the button must be disabled even though the routine
   * is invocable (invocable=true, mayInvokeForCaller would return true).
   */
  it('LG3: INERT routine Run button is disabled when liveActions=false', () => {
    render(
      <VehicleDiagnosticsPanel
        vehicleId="V-LG-001"
        connectionStatus="connected"
        canWrite={true}
        liveActions={false}
        routines={ONE_INERT_ROUTINE}
        {...NO_SESSIONS}
      />,
    );
    const runBtn = screen.getByTestId('run-routine-lamp_self_check');
    // Disabled with a reason: Cloudscape keeps the button focusable (aria-disabled)
    // so the reason can be read, and swallows the click.
    expect(runBtn).toHaveAttribute('aria-disabled', 'true');
  });

  /**
   * LG4 — liveActions=true: INERT routine Run button is NOT disabled by liveActions.
   *
   * Negative control for LG3: liveActions=true restores the button to enabled.
   * aria-disabled must not be set to 'true' and the button must not be disabled.
   */
  it('LG4: INERT routine Run button is NOT disabled when liveActions=true', () => {
    render(
      <VehicleDiagnosticsPanel
        vehicleId="V-LG-001"
        connectionStatus="connected"
        canWrite={true}
        liveActions={true}
        routines={ONE_INERT_ROUTINE}
        {...NO_SESSIONS}
      />,
    );
    const runBtn = screen.getByTestId('run-routine-lamp_self_check');
    expect(runBtn).not.toBeDisabled();
    expect(runBtn).not.toHaveAttribute('aria-disabled', 'true');
  });

  /**
   * LG5 — liveActions=false: session history table still renders.
   *
   * Sessions history is NOT a live action. The DiagnosticSessionsTable must be
   * present in the DOM regardless of liveActions to preserve the history-only
   * user's ability to review past sessions.
   */
  it('LG5: session history table renders when liveActions=false', () => {
    render(
      <VehicleDiagnosticsPanel
        vehicleId="V-LG-001"
        connectionStatus="connected"
        canWrite={true}
        liveActions={false}
        {...NO_SESSIONS}
      />,
    );
    expect(screen.getByTestId('diagnostic-sessions-table')).toBeInTheDocument();
  });
});

// ── S6: click tests — disabled controls must not invoke scan/routine ─────────
// S6 asks for click assertions (not just aria-disabled) that startFullScan and
// runRoutineInSession are not called when liveActions=false.

import { fireEvent } from '@testing-library/react';
import * as sovdClient from '@/utils/sovdScanClient';

describe('S6 click gate — disabled controls do nothing when liveActions=false', () => {
  it('S6a: clicking Run scan when liveActions=false does not call startFullScan', () => {
    const startFullScan = vi.spyOn(sovdClient, 'startFullScan').mockResolvedValue({} as never);

    render(
      <VehicleDiagnosticsPanel
        vehicleId="V-S6-001"
        connectionStatus="connected"
        canWrite={true}
        liveActions={false}
        {...NO_SESSIONS}
      />,
    );

    const scanBtn = screen.getByTestId('health-strip-run-scan-button');
    expect(scanBtn).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(scanBtn);

    expect(startFullScan).not.toHaveBeenCalled();
  });

  it('S6b: clicking Run routine when liveActions=false does not call runRoutineInSession', () => {
    const runRoutineInSession = vi.spyOn(sovdClient, 'runRoutineInSession').mockResolvedValue({} as never);

    render(
      <VehicleDiagnosticsPanel
        vehicleId="V-S6-002"
        connectionStatus="connected"
        canWrite={true}
        liveActions={false}
        routines={[
          {
            routineId: 'lamp_self_check',
            safetyClass: 'INERT' as const,
            invocable: true,
            precondition: 'Read-only self-test.',
            reason: '',
          },
        ]}
        {...NO_SESSIONS}
      />,
    );

    const runBtn = screen.getByTestId('run-routine-lamp_self_check');
    expect(runBtn).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(runBtn);

    expect(runRoutineInSession).not.toHaveBeenCalled();
  });
});
