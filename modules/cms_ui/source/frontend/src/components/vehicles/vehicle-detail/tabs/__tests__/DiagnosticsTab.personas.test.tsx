// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * DiagnosticsTab — persona write-gate matrix (Group 8, spec
 * 2026-09-29-dtc-clear-and-injection-truth-model, task 8.2).
 *
 * Tests the single production chain:
 *   DiagnosticsTab (useUserRole + canMutateEnrollment)
 *     → VehicleDiagnosticsPanel (threads canWrite)
 *       → DiagnosticsHealthStrip (Dispatch button gated on canWrite)
 *       → VehicleDTCsTable spy (write controls gated on canWrite)
 *
 * ── Personas under test ───────────────────────────────────────────────────
 *
 *   platform-admin            — canWrite=true:  writes offered, dispatch offered
 *   fleet-op same fleet       — canWrite=true:  writes offered, dispatch offered
 *   fleet-op DIFFERENT fleet  — canWrite=false: reads offered, no writes, no dispatch
 *   fleet-viewer              — canWrite=false: reads offered, no writes, no dispatch
 *   fleet-guest               — canWrite=false: reads offered, no writes, no dispatch
 *   dispatcher                — canWrite=false: reads offered, no writes, no dispatch
 *   driver                    — canWrite=false: reads offered, no writes, no dispatch
 *   unloaded role             — canWrite=false: reads offered, no writes, no dispatch
 *
 * The "different fleet operator" and "unloaded role" rows are the two the old
 * rules got wrong. Both are mandatory mutation targets.
 *
 * ── Mutation verification (each reverted after confirming it turns RED) ───
 *
 *   (a) Drop fleet comparison in canMutateEnrollment call:
 *       canMutateEnrollment(role, vehicle.fleetId) → canMutateEnrollment(role, undefined)
 *       → different-fleet operator row: canWrite becomes true → dispatch appears → FAIL
 *
 *   (b) Default canWrite to true when prop is absent in VehicleDTCsTable:
 *       {canWrite === true && ...} → {canWrite !== false && ...}
 *       → unloaded-role row: canWrite=false → canWrite !== false is still false, PASS
 *       OR change to {(canWrite ?? true) === true && ...}
 *       → would need canWrite=undefined; DiagnosticsTab always passes it as boolean
 *       → mutation is: remove canWrite from DiagnosticsTab render → VehicleDTCsTable
 *         gets undefined → (undefined ?? true) = true → write controls appear → FAIL
 *
 *   (c) Revert dispatch to fleet-scope-blind callerGroups form:
 *       In DiagnosticsTab, replace canWrite with callerGroups (old form).
 *       DiagnosticsHealthStrip mayDispatch uses callerGroups=['fleet-operator'] for
 *       different-fleet operator → dispatch appears → FAIL
 */

import React from 'react';
import { render, screen } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

// ── Module mocks (must precede component imports) ────────────────────────────

// useUserRole — the persona's identity source. Set per test via mockReturnValue.
const mockUseUserRole = vi.fn();
vi.mock('@/auth/useUserRole', () => ({
  useUserRole: (...args: unknown[]) => mockUseUserRole(...args),
}));

// useAuth — consumed by VehicleDTCsTable, DispatchModal, RunRoutineModal.
vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({
    getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }),
    user: {
      username: 'user@example.com',
      email: 'user@example.com',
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

vi.mock('@/utils/authFetch', () => ({
  authFetch: vi.fn(),
}));

// VehicleDTCsTable — spy component. Renders a read sentinel always and a
// write sentinel only when canWrite===true. This tests:
//   - reads are offered to all personas (read sentinel always present)
//   - writes follow canWrite (write sentinel gated on canWrite)
// The spy captures canWrite so the tests can assert its exact value.
const dtcTableCalls: Array<{ canWrite: boolean | undefined }> = [];
vi.mock('@/components/vehicles/vehicle-detail/VehicleDTCsTable', () => ({
  NOT_LIVE_CONTROL_REASON: "Needs a vehicle that's sending live data.",
  default: ({ canWrite }: { canWrite?: boolean }) => {
    dtcTableCalls.push({ canWrite });
    return (
      <div>
        <div data-testid="dtc-table-reads-available" />
        {canWrite === true && <div data-testid="dtc-table-write-available" />}
      </div>
    );
  },
}));

// sovdScanClient — stub out all network calls VehicleDiagnosticsPanel makes.
vi.mock('@/utils/sovdScanClient', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/sovdScanClient')>();
  return {
    ...actual,
    startFullScan: vi.fn(),
    fetchLatestSovdCommand: vi.fn(),
    fetchRoutines: vi.fn().mockResolvedValue([]),
    runRoutine: vi.fn(),
    runRoutineInSession: vi.fn(),
    fetchSessionCommands: vi.fn().mockResolvedValue([]),
    fetchAllSovdCommands: vi.fn().mockResolvedValue([]),
    fetchDtcSuggestedRoutines: vi.fn().mockResolvedValue([]),
    fetchEventCatalog: vi.fn().mockResolvedValue([]),
  };
});

// DispatchModal dependency
vi.mock('@/hooks/useDealerOptions', () => ({
  useDealerOptions: vi.fn(() => ({
    options: [{ value: 'dealer-1', label: 'Dealer 1' }],
    loading: false,
    error: undefined,
  })),
  dealerPlaceholder: vi.fn((_status: string) => 'Select a dealership'),
}));

import DiagnosticsTab from '@/components/vehicles/vehicle-detail/tabs/DiagnosticsTab';
import type { VehicleMetadata } from '@/components/vehicles/vehicle-detail/vehicleDetailTypes';

// ── Fixtures ──────────────────────────────────────────────────────────────────

/** The vehicle's fleet. Same-fleet operators must be in this fleet. */
const THIS_FLEET = 'fleet-alpha-001';

const VEHICLE = {
  vehicleId: 'VEH-TEST-G8',
  vin: 'G800000000000001',
  make: 'Meridian',
  model: 'Traverse',
  year: 2024,
  color: 'Silver',
  fleetId: THIS_FLEET,
  dataSource: 'vehicle-telemetry',
  connectionStatus: 'connected',
} as unknown as VehicleMetadata;

/** Shared role fields for all personas (override as needed). */
const BASE_ROLE = {
  isAdmin: false,
  isOperator: false,
  isViewer: false,
  isGuest: false,
  isConnectAgent: false,
  isEngineer: false,
  isDispatcher: false,
  canWrite: false,
  fleetIds: [] as string[],
};

// ── Shared setup / teardown ───────────────────────────────────────────────────

beforeEach(() => {
  vi.useFakeTimers();
  dtcTableCalls.length = 0;
});

afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
});

/** Render DiagnosticsTab with the given useUserRole mock value. */
function renderTab() {
  return render(
    <DiagnosticsTab
      vehicleId={VEHICLE.vehicleId ?? 'VEH-TEST-G8'}
      vehicle={VEHICLE}
      recordedActiveDtcs={undefined}
    />,
  );
}

// ── Persona table ─────────────────────────────────────────────────────────────

describe('DiagnosticsTab write-gate — platform-admin', () => {
  it('canWrite=true: dispatch offered, DTC write controls offered, reads offered', () => {
    mockUseUserRole.mockReturnValue({
      ...BASE_ROLE,
      isAdmin: true,
      canWrite: true,
    });

    renderTab();

    // Reads always available
    expect(screen.getByTestId('dtc-table-reads-available')).toBeInTheDocument();
    // Write controls offered (canWrite=true)
    expect(screen.getByTestId('dtc-table-write-available')).toBeInTheDocument();
    // Dispatch offered: DiagnosticsHealthStrip renders dispatch button when
    // canWrite=true AND vin is provided.
    expect(screen.getByTestId('dispatch-to-service-button')).toBeInTheDocument();
  });
});

describe('DiagnosticsTab write-gate — fleet-operator of THIS vehicle\'s fleet', () => {
  it('canWrite=true: dispatch offered, DTC write controls offered, reads offered', () => {
    mockUseUserRole.mockReturnValue({
      ...BASE_ROLE,
      isOperator: true,
      canWrite: true,
      fleetIds: [THIS_FLEET],
    });

    renderTab();

    expect(screen.getByTestId('dtc-table-reads-available')).toBeInTheDocument();
    expect(screen.getByTestId('dtc-table-write-available')).toBeInTheDocument();
    expect(screen.getByTestId('dispatch-to-service-button')).toBeInTheDocument();
  });
});

describe('DiagnosticsTab write-gate — fleet-operator of a DIFFERENT fleet', () => {
  /**
   * This is the key mutation-catching row.
   *
   * Old rule (callerGroups): isOperator → callerGroups=['fleet-operator'] →
   * mayDispatch=true → Dispatch OFFERED (WRONG — fleet-scope-blind).
   *
   * New rule (canMutateEnrollment): isOperator but fleetIds=['fleet-beta']
   * doesn't include THIS_FLEET → canWrite=false → Dispatch ABSENT (correct).
   *
   * Mutation (a) catch: drop fleet comparison → canWrite becomes true → dispatch
   *   appears → this test FAILS.
   * Mutation (c) catch: revert to callerGroups form → dispatch appears for any
   *   fleet-operator → this test FAILS.
   */
  it('canWrite=false: no dispatch, no DTC write controls, reads still offered', () => {
    mockUseUserRole.mockReturnValue({
      ...BASE_ROLE,
      isOperator: true,
      canWrite: true, // useUserRole.canWrite is true (operator), but fleet doesn't match
      fleetIds: ['fleet-beta-999'],  // different fleet
    });

    renderTab();

    expect(screen.getByTestId('dtc-table-reads-available')).toBeInTheDocument();
    // No write controls — canMutateEnrollment(role, THIS_FLEET) returns false
    expect(screen.queryByTestId('dtc-table-write-available')).not.toBeInTheDocument();
    // No dispatch — same canWrite=false gate
    expect(screen.queryByTestId('dispatch-to-service-button')).not.toBeInTheDocument();
  });
});

describe('DiagnosticsTab write-gate — fleet-viewer', () => {
  it('canWrite=false: no dispatch, no DTC write controls, reads still offered', () => {
    mockUseUserRole.mockReturnValue({
      ...BASE_ROLE,
      isViewer: true,
    });

    renderTab();

    expect(screen.getByTestId('dtc-table-reads-available')).toBeInTheDocument();
    expect(screen.queryByTestId('dtc-table-write-available')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dispatch-to-service-button')).not.toBeInTheDocument();
  });
});

describe('DiagnosticsTab write-gate — fleet-guest', () => {
  it('canWrite=false: no dispatch, no DTC write controls, reads still offered', () => {
    mockUseUserRole.mockReturnValue({
      ...BASE_ROLE,
      isGuest: true,
    });

    renderTab();

    expect(screen.getByTestId('dtc-table-reads-available')).toBeInTheDocument();
    expect(screen.queryByTestId('dtc-table-write-available')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dispatch-to-service-button')).not.toBeInTheDocument();
  });
});

describe('DiagnosticsTab write-gate — dispatcher', () => {
  it('canWrite=false: no dispatch, no DTC write controls, reads still offered', () => {
    mockUseUserRole.mockReturnValue({
      ...BASE_ROLE,
      isDispatcher: true,
    });

    renderTab();

    expect(screen.getByTestId('dtc-table-reads-available')).toBeInTheDocument();
    expect(screen.queryByTestId('dtc-table-write-available')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dispatch-to-service-button')).not.toBeInTheDocument();
  });
});

describe('DiagnosticsTab write-gate — driver (no recognized group)', () => {
  it('canWrite=false: no dispatch, no DTC write controls, reads still offered', () => {
    mockUseUserRole.mockReturnValue({
      ...BASE_ROLE,
      // All role flags false — represents a driver or unrecognized role
    });

    renderTab();

    expect(screen.getByTestId('dtc-table-reads-available')).toBeInTheDocument();
    expect(screen.queryByTestId('dtc-table-write-available')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dispatch-to-service-button')).not.toBeInTheDocument();
  });
});

describe('DiagnosticsTab write-gate — unloaded/default role', () => {
  /**
   * Mutation (b) catch: if VehicleDTCsTable or DiagnosticsHealthStrip defaults
   * canWrite to true when the prop is absent, the unloaded-role row fails.
   *
   * Specifically: removing canWrite from DiagnosticsTab's VehicleDiagnosticsPanel
   * render → canWrite=undefined → if a downstream component defaults undefined to
   * true, write controls appear → this test FAILS.
   *
   * The unloaded state is isAdmin=false, isOperator=false, fleetIds=[],
   * which is what useUserRole returns before Cognito groups have loaded.
   * canMutateEnrollment({isAdmin:false, isOperator:false, fleetIds:[]}, fleetId)
   * returns false → canWrite={false} → fail-closed.
   */
  it('canWrite=false: no dispatch, no DTC write controls, reads still offered', () => {
    mockUseUserRole.mockReturnValue({
      ...BASE_ROLE,
      // All fields at default: isAdmin=false, isOperator=false, fleetIds=[]
      // This matches the "loading" state where groups haven't been resolved yet.
    });

    renderTab();

    expect(screen.getByTestId('dtc-table-reads-available')).toBeInTheDocument();
    // Fail-closed: absent/false canWrite → no write controls
    expect(screen.queryByTestId('dtc-table-write-available')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dispatch-to-service-button')).not.toBeInTheDocument();
  });
});

// ── canWrite prop value assertion ─────────────────────────────────────────────
//
// These tests assert the exact boolean value of canWrite passed to
// VehicleDTCsTable, providing precise anchors for mutations (a) and (b).
//
// Mutation (a) catch: drop fleet comparison → canWrite=true for different-fleet
//   operator → dtcTableCalls.canWrite becomes true → FAILS.
//
// Mutation (b) catch: don't pass canWrite from DiagnosticsTab → canWrite=undefined
//   → dtcTableCalls.canWrite is not false → FAILS.

describe('DiagnosticsTab — canWrite prop value to VehicleDTCsTable', () => {
  it('passes canWrite=true for platform-admin', () => {
    mockUseUserRole.mockReturnValue({ ...BASE_ROLE, isAdmin: true, canWrite: true });
    renderTab();
    expect(dtcTableCalls[dtcTableCalls.length - 1].canWrite).toBe(true);
  });

  it('passes canWrite=false for a different-fleet operator', () => {
    mockUseUserRole.mockReturnValue({
      ...BASE_ROLE,
      isOperator: true,
      canWrite: true,
      fleetIds: ['fleet-other'],
    });
    renderTab();
    expect(dtcTableCalls[dtcTableCalls.length - 1].canWrite).toBe(false);
  });

  /**
   * Mutation (b) anchor: the unloaded role must receive canWrite=false (not undefined).
   * If DiagnosticsTab stops passing canWrite, the prop becomes undefined → this
   * assertion flips from `.toBe(false)` to `.toBe(undefined)` → test FAILS.
   */
  it('passes canWrite=false for unloaded/default role (not undefined, not true)', () => {
    mockUseUserRole.mockReturnValue({ ...BASE_ROLE });
    renderTab();
    expect(dtcTableCalls[dtcTableCalls.length - 1].canWrite).toBe(false);
  });
});

// ── Source-level guard on the production threading chain ──────────────────────
//
// DiagnosticsHealthStrip.mayDispatch is dual-mode: it uses `canWrite === true`
// when the prop is provided, and falls back to the OLD fleet-scope-blind
// `callerGroups` check when it is absent. The fallback exists only so that ~60
// existing render sites across six unrelated test files (stationary safety gate,
// poll survival, session log) keep working without being rewritten.
//
// That fallback is a latent trap of exactly the shape this spec keeps finding: a
// weaker rule kept alive for tests, reachable in production the moment a prop is
// dropped in a refactor. No behavioural test can see it, because in production the
// prop is always passed — which is precisely why it would go unnoticed.
//
// So the invariant is asserted at the source instead: every link in the chain
// tabs/DiagnosticsTab -> VehicleDiagnosticsPanel -> {DiagnosticsHealthStrip,
// VehicleDTCsTable} must thread canWrite. If any link drops it, dispatch silently
// reverts to the fleet-scope-blind rule and the DTC table's writes revert to
// fail-open. This test fails instead.
//
// Same technique as the script-attribution guard in
// deployment/scripts/tests/test_script_principal.py, and for the same reason.
describe('canWrite threading chain (source-level invariant)', () => {
  const read = (p: string) =>
    readFileSync(resolve(__dirname, p), 'utf8');

  it('DiagnosticsTab derives the gate from canMutateEnrollment and passes it to the panel', () => {
    const src = read('../DiagnosticsTab.tsx');
    expect(src).toMatch(/canMutateEnrollment\s*\(/);
    expect(src).toMatch(/canWrite=\{canWrite\}/);
    // The gate must be fleet-scoped: canMutateEnrollment needs the vehicle's fleet.
    expect(src).toMatch(/canMutateEnrollment\(\s*role\s*,\s*vehicle\.fleetId\s*\)/);
  });

  it('VehicleDiagnosticsPanel threads canWrite to BOTH write surfaces', () => {
    const src = read('../../VehicleDiagnosticsPanel.tsx');
    const occurrences = (src.match(/canWrite=\{canWrite\}/g) || []).length;
    expect(
      occurrences,
      'panel must pass canWrite to DiagnosticsHealthStrip (dispatch) and ' +
        'VehicleDTCsTable (DTC writes) — found ' + occurrences,
    ).toBeGreaterThanOrEqual(2);
  });

  it('VehicleDTCsTable gates writes on canWrite === true, not on a group denylist', () => {
    const src = read('../../VehicleDTCsTable.tsx');
    expect(src).toMatch(/canWrite === true/);
    // The old fail-open rule must be gone: an empty groups array made isViewer
    // false, which SHOWED the write controls.
    expect(src).not.toMatch(/const isViewer\s*=/);
  });
});
