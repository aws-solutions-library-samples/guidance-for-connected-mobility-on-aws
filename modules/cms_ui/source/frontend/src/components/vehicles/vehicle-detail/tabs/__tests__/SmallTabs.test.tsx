// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia, Task 4.3: the three pass-through tab
// components (Commands, Diagnostics, Trips & Safety). Each mounts an existing
// component unchanged; these tests pin what each one hands it.

import React from 'react';
import { render, screen } from '@testing-library/react';
import type { VehicleMetadata } from '../../vehicleDetailTypes';

const captured: Record<string, any> = {};
vi.mock('@/components/vehicles/vehicle-detail/RemoteCommandsPanel', () => ({
  default: (p: any) => {
    captured.remote = p;
    return <div data-testid="remote-commands" />;
  },
}));
vi.mock('@/components/vehicles/vehicle-detail/OEM1RemoteCommandsPanel', () => ({
  default: (p: any) => {
    captured.oem1 = p;
    return <div data-testid="oem1-commands" />;
  },
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleStatePanel', () => ({
  default: () => <div data-testid="stub-vehicle-state-panel" />,
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleDiagnosticsPanel', () => ({
  default: (p: any) => {
    captured.diagnostics = p;
    return <div data-testid="diagnostics-panel" />;
  },
}));
vi.mock('@/components/commons/TripsTable', () => ({
  TripsTable: (p: any) => {
    captured.trips = p;
    return <div data-testid="trips-table" />;
  },
}));

// Group 8: DiagnosticsTab now calls useUserRole() to derive canWrite.
// Mock it so tests don't require a SimpleAuthProvider.
const mockUseUserRole = vi.fn();
vi.mock('@/auth/useUserRole', () => ({
  useUserRole: (...args: unknown[]) => mockUseUserRole(...args),
}));

import CommandsTab, { COMMANDS_READ_ONLY_TEXT } from '../CommandsTab';
import DiagnosticsTab from '../DiagnosticsTab';
import TripsSafetyTab from '../TripsSafetyTab';

const vehicle = {
  vin: 'VIN-1',
  connectionStatus: 'connected',
  dataSource: 'cs-meridian',
  fleetId: 'fleet-v1',
} as unknown as VehicleMetadata;

const LIVE_CAPABILITIES = {
  fleetKind: 'field' as const,
  liveState: 'live' as const,
  canWrite: true,
  showsLiveValues: true,
  liveActionsReason: null,
  showMoveHistory: false,
  remoteCommands: { enabled: true, reason: null },
  liveDiagnostics: { enabled: true, reason: null },
  scheduleService: { enabled: true, reason: null },
  moveFleet: { enabled: true, reason: null },
  unenroll: { enabled: false, reason: 'not oem1' },
  // Start/Stop agent is the page header's, not this tab's; it doesn't read these two.
  offersAgent: false,
  agent: { action: 'start' as const, enabled: false, reason: 'not offered' },
};

describe('CommandsTab', () => {
  test('a non-OEM1 vehicle gets RemoteCommandsPanel with the telemetry props', () => {
    const refresh = vi.fn(() => Promise.resolve());
    render(<CommandsTab vehicleId="V-1" vehicle={vehicle} isOEM1={false} canWrite={true} latestTelemetry={{ speed: 1 }} onRefreshTelemetry={refresh} capabilities={LIVE_CAPABILITIES} />);
    expect(screen.getByTestId('remote-commands')).toBeInTheDocument();
    expect(captured.remote).toMatchObject({ vehicleId: 'V-1', connectionStatus: 'connected', latestTelemetry: { speed: 1 } });
    // onRefreshTelemetry is no longer forwarded to RemoteCommandsPanel (Review Cycle 10b S4):
    // CommandsTab owns the poll; RemoteCommandsPanel receives only latestTelemetry + refreshing.
    expect(captured.remote.onRefreshTelemetry).toBeUndefined();
    // Live capabilities → panel is NOT disabled.
    expect(captured.remote.disabled).toBeFalsy();
  });

  test('an OEM1 vehicle gets the OEM1 panel keyed by VIN, no Vehicle State panel', () => {
    render(<CommandsTab vehicleId="V-1" vehicle={vehicle} isOEM1={true} canWrite={true} latestTelemetry={null} onRefreshTelemetry={vi.fn()} capabilities={LIVE_CAPABILITIES} />);
    expect(screen.getByTestId('oem1-commands')).toBeInTheDocument();
    expect(screen.queryByTestId('remote-commands')).toBeNull();
    // Review Cycle 10b W1: no VehicleStatePanel for OEM1 vehicles.
    expect(screen.queryByTestId('stub-vehicle-state-panel')).toBeNull();
    // Live capabilities → disabled not passed; only vin is forwarded.
    expect(captured.oem1).toEqual({ vin: 'VIN-1' });
  });

  // Review Cycle 5 Critical: OEM1RemoteCommandsPanel has no persona gate and
  // RemoteCommandsPanel's has no fleet check, so the tab itself gates.
  test.each([[false], [true]])('a caller who may not write gets neither panel (isOEM1=%s)', (isOEM1) => {
    render(<CommandsTab vehicleId="V-1" vehicle={vehicle} isOEM1={isOEM1} canWrite={false} latestTelemetry={null} onRefreshTelemetry={vi.fn()} />);
    expect(screen.getByTestId('commands-read-only').textContent).toBe(COMMANDS_READ_ONLY_TEXT);
    expect(screen.queryByTestId('oem1-commands')).toBeNull();
    expect(screen.queryByTestId('remote-commands')).toBeNull();
  });
});

describe('DiagnosticsTab', () => {
  test('mounts VehicleDiagnosticsPanel with the vehicle, its recorded DTCs and canWrite=true for an operator of this fleet', () => {
    mockUseUserRole.mockReturnValue({
      isAdmin: false, isOperator: true, isViewer: false, isGuest: false,
      isConnectAgent: false, isEngineer: false, isDispatcher: false,
      canWrite: true, fleetIds: ['fleet-v1'],
    });
    const dtcs = [{ code: 'P0217' }];
    render(<DiagnosticsTab vehicleId="V-1" vehicle={vehicle} recordedActiveDtcs={dtcs} isAdmin={false} isOperator={true} />);
    expect(screen.getByTestId('diagnostics-panel')).toBeInTheDocument();
    // toEqual, NOT toMatchObject: this is the only assertion pinning the EXACT prop
    // set the tab hands the panel, and that pin is load-bearing. DiagnosticsHealthStrip's
    // dispatch gate is dual-mode — it falls back to the pre-Group-8, fleet-scope-blind
    // `callerGroups` rule whenever `canWrite` is absent. Re-adding `callerGroups` here is
    // exactly what would re-arm that branch, and toMatchObject cannot see an added prop.
    // Review Cycle 1 flagged the relaxation to toMatchObject as a Warning for this reason;
    // it was also unnecessary, since the tab passes precisely these six props.
    // toStrictEqual, not toEqual: toEqual IGNORES props whose value is undefined, so
    // `callerGroups={something.undefined}` would slip past it. Harmless in itself
    // (undefined cannot arm the fallback) but it weakens the pin for no reason.
    expect(captured.diagnostics).toStrictEqual({
      vehicleId: 'V-1',
      connectionStatus: 'connected',
      vin: 'VIN-1',
      recordedActiveDtcs: dtcs,
      vehicleDataSource: 'cs-meridian',
      canWrite: true,
      // No capabilities passed: live diagnostics fail closed (issue
      // 2026-10-21-vehicle-page-no-tire-pressure).
      liveActions: false,
    });
  });

  test('passes undefined DTCs through, and canWrite=true for platform-admin', () => {
    mockUseUserRole.mockReturnValue({
      isAdmin: true, isOperator: false, isViewer: false, isGuest: false,
      isConnectAgent: false, isEngineer: false, isDispatcher: false,
      canWrite: true, fleetIds: [],
    });
    render(<DiagnosticsTab vehicleId="V-1" vehicle={vehicle} recordedActiveDtcs={undefined} isAdmin={true} isOperator={false} />);
    expect(captured.diagnostics.recordedActiveDtcs).toBeUndefined();
    expect(captured.diagnostics.canWrite).toBe(true);
  });
});

describe('TripsSafetyTab', () => {
  test('mounts TripsTable for this vehicle with the driver column and the total', () => {
    render(<TripsSafetyTab vehicleId="V-1" tripsTotal={42} />);
    expect(screen.getByTestId('trips-table')).toBeInTheDocument();
    expect(captured.trips).toEqual({ vehicleId: 'V-1', showVehicleColumn: false, showDriverColumn: true, totalTripsCount: 42 });
  });
});
