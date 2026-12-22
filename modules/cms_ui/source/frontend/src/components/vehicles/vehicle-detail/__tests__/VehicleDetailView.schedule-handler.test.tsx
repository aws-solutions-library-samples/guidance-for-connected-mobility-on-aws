// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia, Group 5 (security review Cycle 3 S1):
// the page hands Service & Recalls a Schedule handler only when the caller may
// write. The tab checks too (ServiceRecallsTab.test.tsx); this pins the page's
// half, which a persona matrix cannot see because the tab's own gate hides it.

import React from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';

let role = { isAdmin: false, isOperator: false, isViewer: true, isConnectAgent: false, isEngineer: false, canWrite: false, fleetIds: [] as string[] };
const tabProps: Array<{ onSchedule?: unknown; canWrite: boolean; selectedAlerts?: unknown[]; onSelectionChange?: (a: unknown[]) => void }> = [];
const moveProps: Array<{ allowedTargetFleetIds: string[] | null; currentFleetId: string | undefined; onSuccess: () => void }> = [];

vi.mock('react-router-dom', () => ({ useParams: () => ({ vehicleId: 'TEST-VIN-001' }), useNavigate: () => vi.fn() }));
vi.mock('@/auth/useAuth', () => ({ useAuth: () => ({ getAuthHeaders: () => ({}) }) }));
vi.mock('@/auth/useUserRole', () => ({ useUserRole: () => role }));
vi.mock('@/contexts/VehicleContext', () => ({ useVehicle: () => ({ setVehicleVin: vi.fn(), vehicleVin: null }) }));
vi.mock('@/config/api', () => ({ getRuntimeConfig: () => ({ apiEndpoint: 'http://localhost/' }), getApiEndpoint: () => 'http://localhost/' }));
vi.mock('@/utils/constants', () => ({ UI_ROUTES: { VEHICLE_MANAGEMENT: '/vehicles', VEHICLE_EDIT: '/vehicles/edit' } }));
vi.mock('@/components/vehicles/vehicle-detail/vehicle-detail-tabs-borderless.css', () => ({}));
vi.mock('@/components/vehicles/vehicle-detail/tabs/OverviewTab', () => ({ default: () => <div /> }));
const scheduleProps: Array<{ onScheduled?: () => void; selectedAlerts: unknown[] }> = [];
vi.mock('@/components/vehicles/vehicle-detail/ScheduleServiceModal', () => ({
  default: (p: { onScheduled?: () => void; selectedAlerts: unknown[] }) => {
    scheduleProps.push(p);
    return <div />;
  },
}));
vi.mock('@/components/vehicles/vehicle-detail/MoveFleetModal', () => ({
  default: (p: { allowedTargetFleetIds: string[] | null; currentFleetId: string | undefined; onSuccess: () => void }) => {
    moveProps.push(p);
    return <div data-testid="move-fleet-stub" />;
  },
}));
vi.mock('@/components/vehicles/vehicle-detail/tabs/ServiceRecallsTab', () => ({
  default: (p: { onSchedule?: unknown; canWrite: boolean; selectedAlerts?: unknown[]; onSelectionChange?: (a: unknown[]) => void }) => {
    tabProps.push(p);
    return <div data-testid="service-tab-stub" />;
  },
}));

let VehicleDetailView: React.FC<{ vehicleIdProp?: string }>;
beforeAll(async () => {
  VehicleDetailView = (await import('@/components/vehicles/vehicle-detail/VehicleDetailView')).default;
});

async function openServiceTab() {
  tabProps.length = 0;
  globalThis.fetch = vi.fn((url: string) =>
    String(url).endsWith('/TEST-VIN-001')
      ? Promise.resolve({ ok: true, json: () => Promise.resolve({ vehicle: { vehicleId: 'TEST-VIN-001', vin: 'V1', fleetId: 'FLEET-A', connectionStatus: 'connected' } }) })
      : Promise.resolve({ ok: false }),
  ) as unknown as typeof fetch;
  render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
  await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull());
  await act(async () => {
    fireEvent.click(screen.getByRole('tab', { name: 'Service & Recalls' }));
  });
  await screen.findByTestId('service-tab-stub');
  return tabProps[tabProps.length - 1];
}

test('a reader gets no Schedule handler', async () => {
  role = { ...role, isAdmin: false, isOperator: false, isViewer: true, canWrite: false, fleetIds: [] };
  const p = await openServiceTab();
  expect(p.canWrite).toBe(false);
  expect(p.onSchedule).toBeUndefined();
});

test('an operator of another fleet gets no Schedule handler', async () => {
  role = { ...role, isAdmin: false, isOperator: true, isViewer: false, canWrite: true, fleetIds: ['FLEET-B'] };
  const p = await openServiceTab();
  expect(p.onSchedule).toBeUndefined();
});

test('a writer gets one', async () => {
  role = { ...role, isAdmin: false, isOperator: true, isViewer: false, canWrite: true, fleetIds: ['FLEET-A'] };
  const p = await openServiceTab();
  expect(p.canWrite).toBe(true);
  expect(typeof p.onSchedule).toBe('function');
});


// Task 6.4: the page hands Move fleet the fleets this caller may move into.
async function openMoveFleet() {
  moveProps.length = 0;
  await openServiceTab();
  const menu = createWrapper(document.body).findButtonDropdown('[data-testid="action-menu"]')!;
  await act(async () => {
    menu.openDropdown();
  });
  await act(async () => {
    menu.findItemById('move-fleet')!.click();
  });
  await screen.findByTestId('move-fleet-stub');
  return moveProps[moveProps.length - 1];
}

test('an operator may move only into fleets they hold', async () => {
  role = { ...role, isAdmin: false, isOperator: true, isViewer: false, canWrite: true, fleetIds: ['FLEET-A', 'FLEET-C'] };
  expect((await openMoveFleet()).allowedTargetFleetIds).toEqual(['FLEET-A', 'FLEET-C']);
});

test('platform-admin may move into any fleet', async () => {
  role = { ...role, isAdmin: true, isOperator: false, isViewer: false, canWrite: true, fleetIds: [] };
  expect((await openMoveFleet()).allowedTargetFleetIds).toBeNull();
});

// Review Cycle 10b W2: the page passes currentFleetId=vehicleData.fleetId (M3) and calls
// fetchVehicleData on success (M2). Both were unguarded before this cycle.
test('the page passes the vehicle fleetId as currentFleetId to MoveFleetModal (M3 guard)', async () => {
  role = { ...role, isAdmin: true, isOperator: false, isViewer: false, canWrite: true, fleetIds: [] };
  const p = await openMoveFleet();
  // currentFleetId must be the vehicle's actual fleetId, never undefined.
  // Mutation M3: passing currentFleetId={undefined} lets the current fleet appear as a target.
  expect(p.currentFleetId).toBe('FLEET-A');
});

test('calling onSuccess triggers a refetch GET for the vehicle (M2 guard)', async () => {
  role = { ...role, isAdmin: true, isOperator: false, isViewer: false, canWrite: true, fleetIds: [] };
  const p = await openMoveFleet();
  const fetchMock = globalThis.fetch as ReturnType<typeof vi.fn>;
  const callsBefore = fetchMock.mock.calls.filter((c) => String(c[0]).endsWith('/TEST-VIN-001')).length;
  // Calling onSuccess should trigger fetchVehicleData → GET /vehicles/TEST-VIN-001.
  // Mutation M2: removing void fetchVehicleData() from onSuccess makes this fail.
  await act(async () => {
    p.onSuccess();
    await Promise.resolve();
  });
  await waitFor(() => {
    const callsAfter = fetchMock.mock.calls.filter((c) => String(c[0]).endsWith('/TEST-VIN-001')).length;
    expect(callsAfter).toBeGreaterThan(callsBefore);
  });
});

// issues/2026-12-09-schedule-service-empty-providers: after a booking the page clears the
// selection and refetches the vehicle, so the booked alerts show Scheduled without a reload.
test('onScheduled clears the selection and refetches the vehicle', async () => {
  role = { ...role, isAdmin: false, isOperator: true, isViewer: false, canWrite: true, fleetIds: ['FLEET-A'] };
  scheduleProps.length = 0;
  const tab = await openServiceTab();
  await act(async () => tab.onSelectionChange!([{ alertId: 'A|1', alertType: 'x', severity: 'LOW' }]));
  await waitFor(() => expect(scheduleProps.at(-1)!.selectedAlerts).toHaveLength(1));
  const fetchMock = globalThis.fetch as ReturnType<typeof vi.fn>;
  const before = fetchMock.mock.calls.filter((c) => String(c[0]).endsWith('/TEST-VIN-001')).length;
  await act(async () => {
    scheduleProps.at(-1)!.onScheduled!();
    await Promise.resolve();
  });
  await waitFor(() => {
    expect(fetchMock.mock.calls.filter((c) => String(c[0]).endsWith('/TEST-VIN-001')).length).toBeGreaterThan(before);
    expect(scheduleProps.at(-1)!.selectedAlerts).toHaveLength(0);
  });
});
