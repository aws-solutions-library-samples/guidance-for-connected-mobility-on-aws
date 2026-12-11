// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia, Task 4.2 (D2): every `?tab=` value the
// page has served opens a real tab, and the address bar is rewritten to it.
//
// The ten legacy values are Group 1's inventory (decisions.md § "Legacy ?tab=
// inventory"), including `dtcs`, the live Diagnostics id that the spec's D2
// table missed, and `trips`, which App.tsx linked to.

import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';

let role = { isAdmin: true, isOperator: false, fleetIds: [] as string[] };

vi.mock('react-router-dom', () => ({
  useParams: () => ({ vehicleId: 'TEST-VIN-001' }),
  useNavigate: () => vi.fn(),
}));
vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({ getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }) }),
}));
vi.mock('@/auth/useUserRole', () => ({
  useUserRole: () => ({ isViewer: false, isConnectAgent: false, isEngineer: false, canWrite: role.isAdmin, ...role }),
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

// Every tab's content is stubbed: this file tests which tab opens, not what is in it.
vi.mock('@/components/vehicles/vehicle-detail/tabs/OverviewTab', () => ({ default: () => <div data-testid="tab-overview" /> }));
vi.mock('@/components/vehicles/vehicle-detail/tabs/TripsSafetyTab', () => ({ default: () => <div data-testid="tab-trips-safety" /> }));
vi.mock('@/components/vehicles/vehicle-detail/tabs/DiagnosticsTab', () => ({ default: () => <div data-testid="tab-diagnostics" /> }));
vi.mock('@/components/vehicles/vehicle-detail/tabs/ServiceRecallsTab', () => ({ default: () => <div data-testid="tab-service-recalls" /> }));
vi.mock('@/components/vehicles/vehicle-detail/tabs/CommandsTab', () => ({ default: () => <div data-testid="tab-commands" /> }));
vi.mock('@/components/vehicles/vehicle-detail/tabs/DetailsTab', () => ({ default: () => <div data-testid="tab-details" /> }));
vi.mock('@/components/vehicles/vehicle-detail/tabs/SimulationTab', () => ({ default: () => <div data-testid="tab-simulation" /> }));
vi.mock('@/components/vehicles/vehicle-detail/ScheduleServiceModal', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/vehicle-detail-tabs-borderless.css', () => ({}));

const TAB_LABEL: Record<string, string> = {
  overview: 'Overview',
  'trips-safety': 'Trips & Safety',
  diagnostics: 'Diagnostics',
  'service-recalls': 'Service & Recalls',
  commands: 'Remote Commands',
  details: 'Details',
  simulation: 'Simulation',
};

function vehicleResponse(classification: 'onboard' | 'offboard') {
  return {
    vehicle: {
      vehicleId: 'TEST-VIN-001',
      vin: 'TEST-VIN-001',
      make: 'Meridian',
      model: 'Trailwind',
      year: 2023,
      connectionStatus: 'connected',
      classification,
      fleetId: 'fleet-meridian-001',
    },
  };
}

let VehicleDetailView: React.FC<{ vehicleIdProp?: string }>;
let originalFetch: typeof globalThis.fetch;

beforeAll(async () => {
  VehicleDetailView = (await import('@/components/vehicles/vehicle-detail/VehicleDetailView')).default;
});

beforeEach(() => {
  originalFetch = globalThis.fetch;
  role = { isAdmin: true, isOperator: false, fleetIds: [] };
});

afterEach(() => {
  globalThis.fetch = originalFetch;
  window.history.pushState({}, '', '/');
});

async function openAt(search: string, classification: 'onboard' | 'offboard' = 'onboard') {
  window.history.pushState({}, '', `/vehicles/management/TEST-VIN-001${search}`);
  globalThis.fetch = vi.fn((url: string) =>
    Promise.resolve(
      String(url).endsWith('/TEST-VIN-001')
        ? { ok: true, json: () => Promise.resolve(vehicleResponse(classification)) }
        : { ok: false },
    ),
  ) as unknown as typeof fetch;
  render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
  await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull(), { timeout: 2000 });
}

function selectedTab(): string {
  return screen.getByRole('tab', { selected: true }).textContent || '';
}

// Group 1's inventory: legacy value → the tab it now opens.
const LEGACY: Array<[string, string]> = [
  ['overview', 'overview'],
  ['trips', 'trips-safety'],
  ['diagnostics', 'diagnostics'],
  ['dtcs', 'diagnostics'],
  ['maintenance', 'service-recalls'],
  ['recalls', 'service-recalls'],
  ['warranty', 'service-recalls'],
  ['commands', 'commands'],
  ['campaigns', 'details'],
  ['logs', 'simulation'],
];

describe('legacy ?tab= values (Task 4.2)', () => {
  test('the inventory has all ten legacy values', () => {
    expect(LEGACY.map(([v]) => v).sort()).toEqual(
      ['campaigns', 'commands', 'diagnostics', 'dtcs', 'logs', 'maintenance', 'overview', 'recalls', 'trips', 'warranty'],
    );
  });

  test.each(LEGACY)('?tab=%s opens %s and the URL is rewritten to it', async (legacy, target) => {
    await openAt(`?tab=${legacy}`);

    expect(selectedTab()).toBe(TAB_LABEL[target]);
    expect(screen.getByTestId(`tab-${target}`)).toBeInTheDocument();
    expect(new URLSearchParams(window.location.search).get('tab')).toBe(target);
  });

  test.each(Object.keys(TAB_LABEL))('current id ?tab=%s opens itself and is left as is', async (id) => {
    await openAt(`?tab=${id}`);

    expect(selectedTab()).toBe(TAB_LABEL[id]);
    expect(new URLSearchParams(window.location.search).get('tab')).toBe(id);
  });
});

describe('values that cannot open their tab', () => {
  test('an unknown value opens Overview and the URL says so', async () => {
    await openAt('?tab=bogus');

    expect(selectedTab()).toBe('Overview');
    expect(new URLSearchParams(window.location.search).get('tab')).toBe('overview');
  });

  test('?tab=logs on an offboard vehicle opens Overview: there is no Simulation tab to land on', async () => {
    await openAt('?tab=logs', 'offboard');

    expect(screen.queryByRole('tab', { name: 'Simulation' })).toBeNull();
    expect(selectedTab()).toBe('Overview');
    expect(new URLSearchParams(window.location.search).get('tab')).toBe('overview');
  });

  test('?tab=simulation for a caller who may not write opens Overview', async () => {
    role = { isAdmin: false, isOperator: false, fleetIds: [] };
    await openAt('?tab=simulation');

    expect(screen.queryByRole('tab', { name: 'Simulation' })).toBeNull();
    expect(selectedTab()).toBe('Overview');
    expect(new URLSearchParams(window.location.search).get('tab')).toBe('overview');
  });
});

describe('the rewrite touches only the tab parameter', () => {
  test('other parameters and the hash survive', async () => {
    await openAt('?from=fleet&tab=trips#top');

    expect(window.location.search).toBe('?from=fleet&tab=trips-safety');
    expect(window.location.hash).toBe('#top');
  });

  test('with no ?tab= the page opens Overview and adds nothing to the URL', async () => {
    await openAt('');

    expect(selectedTab()).toBe('Overview');
    expect(window.location.search).toBe('');
  });
});
