// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// New Critical: coverage route sends {coverage:[{coverage_group,...}]}, not {groups:[...]}.
// VehicleDetailView must map coverage_group→group before passing CoverageLookup to
// ServiceRecallsTab/WarrantySection. This restores the page-level contract fixture that
// the cycle-1 fix replaced at ServiceRecallsTab.test.tsx:478.
// M: switching body.coverage → body.groups makes coverage-table vanish.

import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({ getAuthHeaders: () => ({ Authorization: 'Bearer test' }) }),
}));
vi.mock('@/auth/useUserRole', () => ({
  useUserRole: vi.fn(() => ({ isAdmin: true, isOperator: false, isViewer: false,
    isConnectAgent: false, isEngineer: false, canWrite: true, fleetIds: [] })),
}));
vi.mock('react-router-dom', () => ({
  useParams: () => ({ vehicleId: 'COV-VIN-001' }),
  useNavigate: () => vi.fn(),
}));
vi.mock('@/contexts/VehicleContext', () => ({
  useVehicle: () => ({ setVehicleVin: vi.fn(), vehicleVin: null }),
}));
vi.mock('@/config/api', () => ({
  getRuntimeConfig: () => ({ apiEndpoint: 'http://localhost/' }),
  getApiEndpoint: () => 'http://localhost/',
}));
vi.mock('@/utils/simulation-config', () => ({
  getSimulationApiBase: () => 'http://localhost',
  getSimulationMode: () => 'local',
}));
vi.mock('@/utils/constants', () => ({ UI_ROUTES: { VEHICLE_MANAGEMENT: '/vehicles', VEHICLE_EDIT: '/vehicles/edit' } }));
vi.mock('@/components/vehicles/vehicle-detail/VehicleHealthScoreWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/VehicleFinancialWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/TirePressureWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/trip-detail/TripMap', () => ({ TripMap: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/ScheduleServiceModal', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/vehicle-detail-tabs-borderless.css', () => ({}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleDiagnosticsPanel', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/RemoteCommandsPanel', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/VehicleCampaignsTable', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/ConnectedServicesCard', () => ({ default: () => <div /> }));

import VehicleDetailView from '../VehicleDetailView';
import CONTRACT from '../../../recall-warranty/recallApiContract.json';

const COV_BODY = CONTRACT.vehicleCoverage['MRDAZ2024CGA00001'].body;
const VEHICLE_BODY = { vehicle: { vehicleId: 'COV-VIN-001', vin: 'MRDAZ2024CGA00001',
  fleetId: 'flt-contract', connectionStatus: 'connected' } };

describe('New Critical: page-level coverage mapping — contract body renders coverage-table', () => {
  beforeEach(() => {
    globalThis.fetch = vi.fn((url: string) => {
      const u = String(url);
      if (u.includes('/coverage')) return Promise.resolve({ ok: true, json: () => Promise.resolve(COV_BODY) });
      if (u.includes('/recalls')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ available: false }) });
      if (u.endsWith('/COV-VIN-001')) return Promise.resolve({ ok: true, json: () => Promise.resolve(VEHICLE_BODY) });
      return Promise.resolve({ ok: false });
    }) as unknown as typeof fetch;
  });

  it('renders coverage-table when route sends coverage[] with coverage_group', async () => {
    render(<VehicleDetailView vehicleIdProp="COV-VIN-001" />);
    await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull(), { timeout: 2000 });
    // Navigate to the Service & Recalls tab so coverage section is visible.
    const serviceTab = screen.queryByRole('tab', { name: /service/i });
    if (serviceTab) serviceTab.click();
    await waitFor(() => expect(screen.queryByTestId('coverage-table')).not.toBeNull(), { timeout: 2000 });
    // Every row the contract carries is on screen, by its group and its miles left.
    const table = screen.getByTestId('coverage-table').textContent ?? '';
    for (const row of COV_BODY.coverage as { coverage_group: string; miles_left: number }[]) {
      expect(table).toContain(row.coverage_group);
      expect(table).toContain(row.miles_left.toLocaleString());
    }
  });
});
