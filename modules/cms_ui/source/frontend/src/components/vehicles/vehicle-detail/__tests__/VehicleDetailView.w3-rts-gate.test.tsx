// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// W3: canReturnToService uses canWrite (not isAdmin||isOperator).
// M4 mutation: canReturnToService={true} — this test catches it at the page level.
// An operator who doesn't own the vehicle's fleet: isOperator=true but canWrite=false.

import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({ getAuthHeaders: () => ({ Authorization: 'Bearer test' }) }),
}));
vi.mock('@/auth/useUserRole', () => ({
  useUserRole: vi.fn(() => ({ isAdmin: false, isOperator: true, isViewer: false,
    isConnectAgent: false, isEngineer: false, canWrite: false, fleetIds: ['other-fleet'] })),
}));
vi.mock('react-router-dom', () => ({
  useParams: () => ({ vehicleId: 'W3-VIN' }),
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

const GROUNDED_BODY = {
  available: true, computed_at: '2026-10-10T10:00:00+00:00', campaigns: [],
  grounding: { grounded: true, open: [{ action_id: 'A1', campaign_id: 'MRD-2024-001', finding_id: 'F1', grounded_at: '2026-10-10T10:00:00+00:00' }] },
};

describe('W3: page-level RTS gate — canWrite gates the button', () => {
  beforeEach(() => {
    globalThis.fetch = vi.fn((url: string) => {
      const u = String(url);
      if (u.includes('/recalls')) return Promise.resolve({ ok: true, json: () => Promise.resolve(GROUNDED_BODY) });
      if (u.includes('/coverage')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ available: false }) });
      if (u.endsWith('/W3-VIN')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ vehicle: { vehicleId: 'W3-VIN', vin: 'W3-VIN', fleetId: 'fleet-A', connectionStatus: 'connected' } }) });
      return Promise.resolve({ ok: false });
    }) as unknown as typeof fetch;
  });

  it('M4: cross-fleet operator (canWrite=false) sees no RTS button though grounded', async () => {
    render(<VehicleDetailView vehicleIdProp="W3-VIN" />);
    await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull(), { timeout: 2000 });
    // Banner IS shown (grounded vehicle), but RTS button is absent (no canWrite)
    await waitFor(() => expect(screen.queryByTestId('grounding-banner')).toBeInTheDocument(), { timeout: 2000 });
    expect(screen.queryByTestId('rts-button')).toBeNull();
  });
});
