// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// W2 fix (review cycle 1 part B): page-level tests for how VehicleDetailView
// wires status.liveState into vehicleCapabilities.
//
// Mutant R2 hardcodes `liveState: 'live'` in that wiring (VehicleDetailView.tsx).
// All previous tests passed because their fixtures all supplied liveTier:{onRoster:true},
// so status.liveState was already 'live'. These tests use history-only vehicles
// (no liveTier, or liveTier but disconnected/off-roster) so the mutation changes
// the capability computation and the assertions below fail.

import React from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { LIVE_STATE_LABEL } from '../vehicleStatus';
import { NOT_LIVE_REASON } from '../vehicleCapabilities';

// ── Module mocks — copied from VehicleDetailView.decision8-affordances.test.tsx ─

vi.mock('react-router-dom', () => ({
  useParams: () => ({ vehicleId: 'TEST-VIN-001' }),
  useNavigate: () => vi.fn(),
}));

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({
    getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }),
    user: {
      username: 'test@example.com',
      email: 'test@example.com',
      name: 'Test User',
      groups: ['platform-admin'],
      roles: ['platform-admin'],
      fleetIds: '',
    },
  }),
}));

vi.mock('@/contexts/VehicleContext', () => ({
  useVehicle: () => ({ setVehicleVin: vi.fn(), vehicleVin: null }),
}));

vi.mock('@/components/commons/UserContext', async () => {
  const React = await import('react');
  const UserContext = React.createContext({});
  return { UserContext };
});

vi.mock('@/config/api', () => ({
  getRuntimeConfig: () => ({ apiEndpoint: 'http://localhost/', dmsUiOrigin: 'https://dms.example.com' }),
  getApiEndpoint: () => 'http://localhost/',
  getDataProcessingApiEndpoint: () => 'http://localhost/dp/',
  isDemoMode: () => false,
}));

vi.mock('@/utils/simulation-config', () => ({
  getSimulationApiBase: () => 'http://localhost',
  getSimulationMode: () => 'local',
}));

vi.mock('@/utils/constants', () => ({
  UI_ROUTES: { VEHICLE_MANAGEMENT: '/vehicles', VEHICLE_EDIT: '/vehicles/edit' },
}));

vi.mock('@/utils/authFetch', () => ({
  authFetch: vi.fn((url: string) => {
    if (/\/service-history\?/.test(url)) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ serviceRecords: [], dataSource: 'live', cacheOnlyCount: 0 }) });
    }
    if (/\/safety-events\?/.test(url)) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ events: [], pagination: { page: 1, limit: 50, total: 0, totalPages: 0 } }) });
    }
    if (/\/findings$/.test(url)) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ findingsStatus: 'ok', checkedAt: null, findings: [] }) });
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve({ campaigns: [] }) });
  }),
}));

vi.mock('@/components/commons/CreateCampaignWizard', () => ({ default: () => <div /> }));

vi.mock('@/api/connectedServices', async () => {
  const actual = await vi.importActual<typeof import('@/api/connectedServices')>('@/api/connectedServices');
  return {
    ...actual,
    getSubscriptionFeed: vi.fn(() =>
      Promise.resolve({ subscription_id: 'sub-1', records: [], count: 0, vins_in_scope: [], unresolved_vins: [], quota: { records_per_call: 100 } }),
    ),
    enrollVin: vi.fn(),
    unenrollVin: vi.fn(),
  };
});

vi.mock('@/api/oem1EnrollQuota', () => ({
  oem1EnrollQuota: vi.fn(() => Promise.resolve({ remaining: 10 })),
}));

vi.mock('@/components/vehicles/vehicle-detail/FWELogViewer', () => ({
  default: () => <div data-testid="cms-fwe-log-viewer" />,
}));

vi.mock('@/components/vehicles/vehicle-detail/SimLogViewer', () => ({
  default: () => <div data-testid="cms-sim-log-viewer" />,
}));

vi.mock('@/utils/api-config', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return { ...actual, getCommandsApiBase: () => 'http://localhost' };
});

vi.mock('@/components/vehicles/vehicle-detail/VehicleDiagnosticsPanel', () => ({
  default: () => <div data-testid="cms-diagnostics-panel" />,
}));

vi.mock('@/components/vehicles/vehicle-detail/VehicleDTCsTable', () => ({
  default: () => <div data-testid="cms-dtc-table" />,
}));

vi.mock('@/components/vehicles/vehicle-detail/TirePressureWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/TripSimulatorModal', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/RouteMapModal', () => ({ RouteMapModal: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/VehicleRecallWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/VehicleHealthScoreWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/VehicleFinancialWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/ScheduleServiceModal', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/EnrollmentStatusSection', () => ({ VehicleStatusBadge: () => <span /> }));
vi.mock('@/components/vehicles/vehicle-detail/SimulationLogViewer', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/GeofenceWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/commons/TripsTable', () => ({ TripsTable: () => <div /> }));
vi.mock('@/components/commons/SafetyEventsTable', () => ({ SafetyEventsTable: () => <div /> }));
vi.mock('@/components/commons/SafetyEventLocationModal', () => ({ SafetyEventLocationModal: () => <div /> }));
vi.mock('@/components/vehicles/trip-detail/TripMap', () => ({ TripMap: () => <div /> }));
vi.mock('@/pages/PlatformAdmin/VehicleDiagnose', () => ({ default: () => <div /> }));
vi.mock('@/api/oem1RefreshStatus', () => ({
  oem1RefreshStatus: vi.fn().mockResolvedValue({ refreshed: [] }),
  OEM1RefreshStatusError: class extends Error {},
}));
vi.mock('@/components/vehicles/vehicle-detail/vehicle-detail-tabs-borderless.css', () => ({}));

// ── Fixtures ─────────────────────────────────────────────────────────────────

const BASE_VEHICLE = {
  vehicleId: 'TEST-VIN-001',
  vin: 'TEST-VIN-001',
  make: 'Meridian',
  model: 'Trailwind',
  year: 2023,
  enrollmentStatus: 'ACTIVE',
  classification: 'offboard', // no simulation tab needed for these tests
  fleetId: 'fleet-meridian-001',
  fleetName: 'Meridian fleet',
};

function makeVehicleResponse(vehicleOverrides: object) {
  return {
    vehicle: { ...BASE_VEHICLE, ...vehicleOverrides },
    maintenanceAlerts: { items: [], total: 0 },
  };
}

function makeFetchMock(vehicleResponse: object) {
  return vi.fn().mockImplementation((url: string) => {
    if (String(url).includes('/dtcs'))
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: [] }) });
    if (String(url).includes('/recalls'))
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ feedStatus: 'ok', recalls: [], checkedAt: null }) });
    if (String(url).includes('/api/simulation'))
      return Promise.resolve({ ok: false });
    return Promise.resolve({ ok: true, json: () => Promise.resolve(vehicleResponse) });
  });
}

let VehicleDetailView: React.FC<{ vehicleIdProp?: string }>;

// The view's import tree is large; under a loaded machine the default 10 s hook limit
// times out the import (seen in a full-suite run at load 30), not the tests.
beforeAll(async () => {
  VehicleDetailView = (await import('@/components/vehicles/vehicle-detail/VehicleDetailView')).default;
}, 60_000);

let savedFetch: typeof globalThis.fetch;
beforeEach(() => { savedFetch = globalThis.fetch; });
afterEach(() => {
  globalThis.fetch = savedFetch;
  window.history.pushState({}, '', '/');
});

async function renderVehicle(vehicleOverrides: object) {
  globalThis.fetch = makeFetchMock(makeVehicleResponse(vehicleOverrides)) as unknown as typeof fetch;
  window.history.pushState({}, '', '/');
  render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
  await waitFor(
    () => expect(screen.queryByText('Loading vehicle details...')).toBeNull(),
    { timeout: 3000 },
  );
}

/** Open the Actions menu and return the ButtonDropdown wrapper. */
async function openActionsMenu() {
  const wrapper = createWrapper(document.body).findButtonDropdown('[data-testid="action-menu"]')!;
  await act(async () => { wrapper.openDropdown(); });
  return wrapper;
}

/** The disabledReason text associated with a menu item via aria-describedby. */
function getItemDisabledReason(
  menu: NonNullable<ReturnType<ReturnType<typeof createWrapper>['findButtonDropdown']>>,
  itemId: string,
): string | null {
  const li = menu.findItemById(itemId)!.getElement();
  const menuItem = li.querySelector('[role="menuitem"]') as HTMLElement;
  const descId = menuItem?.getAttribute('aria-describedby');
  if (!descId) return null;
  return document.getElementById(descId)?.textContent ?? null;
}

// ── Tests ─────────────────────────────────────────────────────────────────────

describe('VehicleDetailView — live-state wiring into vehicleCapabilities (W2)', () => {
  // (a) No liveTier key: deriveLiveState returns 'history-only'.
  // R2 (hardcodes liveState:'live') would make capabilities.remoteCommands.enabled=true,
  // causing send-command to be enabled and this assertion to fail.
  test('(a) no liveTier: header is History only, send-command disabled with NOT_LIVE_REASON, commands-not-live shown', async () => {
    await renderVehicle({ connectionStatus: 'connected' }); // liveTier absent → history-only

    // Header label
    expect(screen.getByTestId('vehicle-status-line').textContent).toContain(
      LIVE_STATE_LABEL['history-only'],
    );

    // Actions → Send remote command disabled with NOT_LIVE_REASON
    const menu = await openActionsMenu();
    const sendCmdEl = menu.findItemById('send-command')!.getElement().querySelector('[role="menuitem"]') as HTMLElement;
    expect(sendCmdEl.getAttribute('aria-disabled')).toBe('true');
    expect(getItemDisabledReason(menu, 'send-command')).toBe(NOT_LIVE_REASON);

    // Remote Commands tab shows the not-live alert
    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: 'Remote Commands' }));
    });
    expect(screen.getByTestId('commands-not-live')).toBeInTheDocument();
  });

  // (b) liveTier with onRoster:false and disconnected: deriveLiveState returns 'history-only'.
  // Same R2 catch as (a).
  test('(b) liveTier:{onRoster:false} + disconnected: header is History only, send-command disabled, commands-not-live shown', async () => {
    await renderVehicle({ connectionStatus: 'disconnected', liveTier: { onRoster: false } });

    expect(screen.getByTestId('vehicle-status-line').textContent).toContain(
      LIVE_STATE_LABEL['history-only'],
    );

    const menu = await openActionsMenu();
    const sendCmdEl = menu.findItemById('send-command')!.getElement().querySelector('[role="menuitem"]') as HTMLElement;
    expect(sendCmdEl.getAttribute('aria-disabled')).toBe('true');
    expect(getItemDisabledReason(menu, 'send-command')).toBe(NOT_LIVE_REASON);

    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: 'Remote Commands' }));
    });
    expect(screen.getByTestId('commands-not-live')).toBeInTheDocument();
  });

  // (c) onRoster:true + connected: deriveLiveState returns 'live'.
  // Send remote command must be ENABLED. R2 would also give 'live' here, so this
  // case does not catch R2 — it confirms the live path works correctly.
  test('(c) liveTier:{onRoster:true} + connected: header is Live, send-command enabled', async () => {
    await renderVehicle({ connectionStatus: 'connected', liveTier: { onRoster: true } });

    expect(screen.getByTestId('vehicle-status-line').textContent).toContain(
      LIVE_STATE_LABEL['live'],
    );

    const menu = await openActionsMenu();
    const sendCmdEl = menu.findItemById('send-command')!.getElement().querySelector('[role="menuitem"]') as HTMLElement;
    expect(sendCmdEl.getAttribute('aria-disabled')).not.toBe('true');
  });
});
