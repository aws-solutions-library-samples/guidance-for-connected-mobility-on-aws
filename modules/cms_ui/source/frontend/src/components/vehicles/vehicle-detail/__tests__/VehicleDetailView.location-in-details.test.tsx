// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Issue 2026-10-21-vehicle-page-location-block: the rebalancing location block no
// longer sits between the header and the tabs. It is a Location section in the
// Details tab, and the header's one-line summary carries one compact "Location"
// value. Both come from ONE /fleet-intelligence/locations read (that route scans
// the vehicles table to count each location's vehicles).

import React from 'react';
import { render, screen, waitFor, within } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';

vi.mock('react-router-dom', () => ({
  useParams: () => ({ vehicleId: 'VEH-LOC-001' }),
  useNavigate: () => vi.fn(),
}));
vi.mock('@/auth/useAuth', () => {
  const getAuthHeaders = () => ({ Authorization: 'Bearer test-token' });
  return { useAuth: () => ({ getAuthHeaders }) };
});
vi.mock('@/auth/useUserRole', () => ({
  useUserRole: () => ({ isAdmin: true, isOperator: false, isViewer: false, isConnectAgent: false, isEngineer: false, canWrite: true, fleetIds: [] }),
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
vi.mock('@/components/vehicles/vehicle-detail/ConnectedServicesCard', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/VehicleCampaignsTable', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/EnrollmentStatusSection', () => ({ VehicleStatusBadge: () => <span /> }));
vi.mock('@/components/vehicles/vehicle-detail/ScheduleServiceModal', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/vehicle-detail-tabs-borderless.css', () => ({}));

const VEHICLE = {
  vehicleId: 'VEH-LOC-001',
  vin: 'MRDLOCTEST0000001',
  make: 'Meridian',
  model: 'Trailwind',
  year: 2025,
  connectionStatus: 'connected',
  fleetId: 'demo-field-service',
  fleetName: 'Field service',
  locationId: 'loc-fld-atl',
};
// The staging row for loc-fld-atl (cms-staging-storage-fleet-locations, read 2026-10-21).
const LOCATIONS = {
  fleetId: 'demo-field-service',
  rebalancing: false,
  locations: [
    { fleetId: 'demo-field-service', locationId: 'loc-fld-atl', name: 'Atlanta Depot', metro: 'Atlanta', locationType: 'depot', assignedVehicles: 50 },
    { fleetId: 'demo-field-service', locationId: 'loc-fld-aus', name: 'Austin Depot', metro: 'Austin', locationType: 'depot', assignedVehicles: 50 },
  ],
  cachedAt: null,
};
const MOVES = { fleetId: 'demo-field-service', rows: [], nextToken: null };
const RENTAL_VEHICLE = {
  ...VEHICLE,
  vin: 'MRDLOCTEST0000002',
  fleetId: 'demo-rental-carshare',
  fleetName: 'Rental / car share',
  locationId: 'loc-atl-hub1',
  // fleetType is required for vehicleCapabilities to set showMoveHistory: true
  fleetType: 'rental',
};
// The route's rebalancing flag is true for the rental fleet (FI Lambda, rebalance_source).
const RENTAL_LOCATIONS = {
  fleetId: 'demo-rental-carshare',
  rebalancing: true,
  locations: [
    { fleetId: 'demo-rental-carshare', locationId: 'loc-atl-hub1', name: 'Atlanta Car-Share Hub 1', metro: 'Atlanta', locationType: 'carshare_hub', assignedVehicles: 40 },
  ],
  cachedAt: null,
};

let VehicleDetailView: React.FC<{ vehicleIdProp?: string }>;
let originalFetch: typeof globalThis.fetch;
let fetchMock: ReturnType<typeof vi.fn>;

beforeAll(async () => {
  VehicleDetailView = (await import('@/components/vehicles/vehicle-detail/VehicleDetailView')).default;
});
beforeEach(() => {
  originalFetch = globalThis.fetch;
});
afterEach(() => {
  globalThis.fetch = originalFetch;
  window.history.pushState({}, '', '/');
});

const ok = (body: unknown) => Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
const locationsCalls = () =>
  fetchMock.mock.calls.filter(([u]) => new URL(String(u)).pathname === '/api/v1/fleet-intelligence/locations');
const movesCalls = () =>
  fetchMock.mock.calls.filter(([u]) => new URL(String(u)).pathname === '/api/v1/fleet-intelligence/moves');

async function renderVehicle(vehicle: Record<string, unknown> = VEHICLE, tab?: string, locations: unknown = LOCATIONS) {
  if (tab) window.history.pushState({}, '', `/?tab=${tab}`);
  fetchMock = vi.fn((url: string) => {
    const u = new URL(String(url));
    if (u.pathname.endsWith('/api/v1/vehicles/VEH-LOC-001')) return ok({ vehicle });
    if (u.pathname === '/api/v1/fleet-intelligence/locations') return ok(locations);
    if (u.pathname === '/api/v1/fleet-intelligence/moves') return ok(MOVES);
    return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({}) });
  });
  globalThis.fetch = fetchMock as unknown as typeof fetch;
  render(<VehicleDetailView vehicleIdProp="VEH-LOC-001" />);
  await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull(), { timeout: 2000 });
}

describe('vehicle page: the location block moved into the Details tab', () => {
  it('nothing about the location sits between the header and the tabs (Overview open)', async () => {
    await renderVehicle();
    // The header has had its location value, so the locations read has answered.
    await waitFor(() => expect(screen.getByTestId('vehicle-identity').textContent).toContain('Location Atlanta Depot'));
    expect(screen.queryByText('Assigned location')).toBeNull();
    expect(screen.queryByText('Move history')).toBeNull();
    expect(screen.queryByTestId('vehicle-location-section')).toBeNull();
  });

  it('the Details tab holds the Location section, inside the tabs, with no raw type word', async () => {
    await renderVehicle(VEHICLE, 'details');
    const section = await screen.findByTestId('vehicle-location-section');
    const tabs = createWrapper(document.body).findTabs()!.getElement();
    expect(tabs.contains(section)).toBe(true);
    expect(within(section).getByTestId('vehicle-location-value').textContent).toBe('Atlanta Depot');
    expect(within(section).queryByText(/\bdepot\b/)).toBeNull();
  });

  it('a field-service (non-rental) car: just the assigned location, no move history and no /moves read', async () => {
    await renderVehicle(VEHICLE, 'details');
    const section = await screen.findByTestId('vehicle-location-section');
    expect(within(section).queryByText('Move history')).toBeNull();
    expect(within(section).queryByTestId('vehicle-moves')).toBeNull();
    expect(movesCalls()).toHaveLength(0);
  });

  it('a rental car: the Location section also shows its move history', async () => {
    await renderVehicle(RENTAL_VEHICLE, 'details', RENTAL_LOCATIONS);
    const section = await screen.findByTestId('vehicle-location-section');
    expect(within(section).getByTestId('vehicle-location-value').textContent).toBe('Atlanta Car-Share Hub 1');
    expect(within(section).getByText('Move history')).toBeInTheDocument();
    expect(await within(section).findByTestId('vehicle-moves')).toHaveTextContent('No moves on record.');
    expect(movesCalls()).toHaveLength(1);
    expect(new URL(String(movesCalls()[0][0])).searchParams.get('vin')).toBe('MRDLOCTEST0000002');
  });

  it("the header's summary carries one compact Location value: the name, not the metro again", async () => {
    await renderVehicle();
    await waitFor(() => expect(screen.getByTestId('vehicle-identity').textContent).toContain('Location Atlanta Depot'));
    const line = screen.getByTestId('vehicle-identity').textContent ?? '';
    expect(line).toContain(' · Fleet Field service · Location Atlanta Depot · Driver ');
    expect(line).not.toMatch(/Atlanta Depot,? Atlanta/);
    expect(line).not.toMatch(/\bdepot\b/);
  });

  it('header and Details share one /locations read', async () => {
    await renderVehicle(VEHICLE, 'details');
    await screen.findByTestId('vehicle-location-section');
    await waitFor(() => expect(screen.getByTestId('vehicle-identity').textContent).toContain('Location Atlanta Depot'));
    expect(locationsCalls()).toHaveLength(1);
    expect(new URL(String(locationsCalls()[0][0])).searchParams.get('fleetId')).toBe('demo-field-service');
  });

  it('a vehicle with no assigned location: no Location value in the header', async () => {
    const { locationId: _omit, ...noLoc } = VEHICLE;
    await renderVehicle(noLoc, 'details');
    await screen.findByTestId('vehicle-location-section');
    expect(screen.getByTestId('vehicle-identity').textContent).not.toContain('Location');
    expect(screen.getByTestId('vehicle-location-value').textContent).toBe('No location assigned.');
  });

  it("a vehicle with no VIN: no Location section and no /moves request (it would list the whole fleet's moves)", async () => {
    const { vin: _omit, ...noVin } = VEHICLE;
    await renderVehicle(noVin, 'details');
    await waitFor(() => expect(screen.getByTestId('vehicle-identity').textContent).toContain('Location Atlanta Depot'));
    expect(screen.queryByTestId('vehicle-location-section')).toBeNull();
    expect(movesCalls()).toHaveLength(0);
  });
});
