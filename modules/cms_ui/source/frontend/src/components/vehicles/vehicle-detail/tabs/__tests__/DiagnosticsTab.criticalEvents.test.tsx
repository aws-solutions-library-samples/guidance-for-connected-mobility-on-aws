// critical events T4.5 (spec 2026-12-08-critical-events-engine, prompt 104): the vehicle-detail
// Diagnostics tab mounts the Critical events panel for every role, with the page's vehicle id.
// Mutant: drop <CriticalEventsSection> from DiagnosticsTab → the first test FAILS.
import React from 'react';
import { render, screen } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';

const mockUseUserRole = vi.fn();
vi.mock('@/auth/useUserRole', () => ({
  useUserRole: (...args: unknown[]) => mockUseUserRole(...args),
}));

vi.mock('@/components/vehicles/vehicle-detail/VehicleDiagnosticsPanel', () => ({
  default: () => <div data-testid="diagnostics-panel-stub" />,
}));

const sectionCalls: string[] = [];
vi.mock('@/components/vehicles/vehicle-detail/tabs/CriticalEventsSection', () => ({
  default: ({ vehicleId }: { vehicleId: string }) => {
    sectionCalls.push(vehicleId);
    return <div data-testid="critical-events-section-stub" />;
  },
}));

import DiagnosticsTab from '../DiagnosticsTab';
import type { VehicleMetadata } from '../../vehicleDetailTypes';

const vehicle = { vin: 'MRDN0000000000015', fleetId: 'FLEET-A', connectionStatus: 'connected' } as unknown as VehicleMetadata;

describe('critical events: Diagnostics tab mounts the panel', () => {
  for (const role of [
    { isAdmin: true, isOperator: false, fleetIds: [] },
    { isAdmin: false, isOperator: false, fleetIds: ['FLEET-A'] },
  ]) {
    it(`renders the panel with the page's vehicle id (admin=${role.isAdmin})`, () => {
      mockUseUserRole.mockReturnValue(role);
      sectionCalls.length = 0;
      render(<DiagnosticsTab vehicleId="MRDN0000000000015" vehicle={vehicle} recordedActiveDtcs={[]} />);
      expect(screen.getByTestId('critical-events-section-stub')).toBeTruthy();
      expect(sectionCalls).toContain('MRDN0000000000015');
    });
  }
});
