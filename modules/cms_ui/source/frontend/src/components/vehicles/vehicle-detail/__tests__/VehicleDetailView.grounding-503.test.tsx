// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// W4: grounding banner shown when vehicle-recalls route returns available:false
// (both 503/stale and 200 not_in_cohort) but carries a grounding object.
// fiGet must pass grounding through from both bodies.
// M: dropping grounding from the unavailable return → banner absent.

import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({ getAuthHeaders: () => ({ Authorization: 'Bearer test' }) }),
}));
vi.mock('@/auth/useUserRole', () => ({
  useUserRole: vi.fn(() => ({ isAdmin: true, isOperator: true, isViewer: false,
    isConnectAgent: false, isEngineer: false, canWrite: true, fleetIds: [] })),
}));
vi.mock('react-router-dom', () => ({
  useParams: () => ({ vehicleId: 'W4-VIN' }),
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

const VEHICLE_BODY = { vehicle: { vehicleId: 'W4-VIN', vin: 'W4-VIN',
  fleetId: 'flt-contract', connectionStatus: 'connected' } };

function setupFetch(recallsEntry: { status: number; body: Record<string, unknown> }) {
  globalThis.fetch = vi.fn((url: string) => {
    const u = String(url);
    if (u.includes('/recalls')) return Promise.resolve({
      ok: recallsEntry.status < 400,
      status: recallsEntry.status,
      json: () => Promise.resolve(recallsEntry.body),
    });
    if (u.includes('/coverage')) return Promise.resolve({ ok: true,
      json: () => Promise.resolve({ available: false }) });
    if (u.endsWith('/W4-VIN')) return Promise.resolve({ ok: true,
      json: () => Promise.resolve(VEHICLE_BODY) });
    return Promise.resolve({ ok: false });
  }) as unknown as typeof fetch;
}

describe('W4: grounding banner shown for unavailable vehicle-recalls (fiGet passes grounding through)', () => {
  it('shows banner when recalls body is 200 not_in_cohort with grounded:true', async () => {
    setupFetch(CONTRACT.vehicleRecalls['MRDAZ2024CGA00005'] as { status: number; body: Record<string, unknown> });
    render(<VehicleDetailView vehicleIdProp="W4-VIN" />);
    await waitFor(() => expect(screen.queryByTestId('grounding-banner')).toBeInTheDocument(),
      { timeout: 2000 });
  });

  it('shows banner when recalls body is 503 stale with grounded:true', async () => {
    setupFetch(CONTRACT.vehicleRecalls['MRDAZ2024CGA00006'] as { status: number; body: Record<string, unknown> });
    render(<VehicleDetailView vehicleIdProp="W4-VIN" />);
    await waitFor(() => expect(screen.queryByTestId('grounding-banner')).toBeInTheDocument(),
      { timeout: 2000 });
  });
});
