// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia, Task 4.4 (D4): one status line from one
// timestamp source. The header shows the most recent of `lastSeenAt`,
// `lastConnectedAt` and the latest telemetry timestamp, and the Health Score
// widget is handed the very same status, so the two cannot disagree.

import React from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { deriveVehicleStatus, formatLastSeen, parseTimestampMs, type VehicleStatus } from '../vehicleStatus';

vi.mock('react-router-dom', () => ({
  useParams: () => ({ vehicleId: 'TEST-VIN-001' }),
  useNavigate: () => vi.fn(),
}));
vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({ getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }) }),
}));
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

const healthWidgetProps: Array<{ vehicleId: string; status: VehicleStatus }> = [];
vi.mock('@/components/vehicles/vehicle-detail/VehicleHealthScoreWidget', () => ({
  default: (props: { vehicleId: string; status: VehicleStatus }) => {
    healthWidgetProps.push(props);
    return <div data-testid="health-widget" />;
  },
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleFinancialWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/TirePressureWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/trip-detail/TripMap', () => ({ TripMap: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/ConnectedServicesCard', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/VehicleCampaignsTable', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/EnrollmentStatusSection', () => ({ VehicleStatusBadge: () => <span /> }));
vi.mock('@/components/vehicles/vehicle-detail/ScheduleServiceModal', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/vehicle-detail-tabs-borderless.css', () => ({}));

// Three distinct instants, one hour apart, written in the three shapes the API
// sends: ISO string (simulator lastSeenAt), epoch ms (Flink lastConnectedAt)
// and epoch seconds (some telemetry rows).
const T = [Date.UTC(2026, 8, 30, 10, 0, 0), Date.UTC(2026, 8, 30, 11, 0, 0), Date.UTC(2026, 8, 30, 12, 0, 0)];
type Field = 'lastSeenAt' | 'lastConnectedAt' | 'telemetry';
const FIELDS: Field[] = ['lastSeenAt', 'lastConnectedAt', 'telemetry'];

function permutations<X>(xs: X[]): X[][] {
  if (xs.length <= 1) return [xs];
  return xs.flatMap((x, i) => permutations([...xs.slice(0, i), ...xs.slice(i + 1)]).map((rest) => [x, ...rest]));
}

/** Assign T[2] (newest) to order[0], T[1] to order[1], T[0] to order[2]. */
function fixture(order: Field[]) {
  const at = (f: Field) => T[2 - order.indexOf(f)];
  return {
    vehicle: {
      vehicleId: 'TEST-VIN-001',
      vin: 'TEST-VIN-001',
      make: 'Meridian',
      model: 'Trailwind',
      year: 2023,
      connectionStatus: 'connected',
      // liveTier makes deriveLiveState return 'live' (connected + boolean onRoster).
      // Without a boolean onRoster the page shows 'History only' and suppresses vehicle-last-seen.
      liveTier: { onRoster: true },
      lastSeenAt: new Date(at('lastSeenAt')).toISOString(),
      lastConnectedAt: at('lastConnectedAt'),
      fleetId: 'fleet-meridian-001',
    },
    latestTelemetry: { timestamp: at('telemetry') / 1000 },
    newest: at(order[0]),
  };
}

let VehicleDetailView: React.FC<{ vehicleIdProp?: string }>;
let originalFetch: typeof globalThis.fetch;

beforeAll(async () => {
  VehicleDetailView = (await import('@/components/vehicles/vehicle-detail/VehicleDetailView')).default;
});
beforeEach(() => {
  originalFetch = globalThis.fetch;
  healthWidgetProps.length = 0;
});
afterEach(() => {
  globalThis.fetch = originalFetch;
  window.history.pushState({}, '', '/');
});

async function renderWith(body: object) {
  globalThis.fetch = vi.fn((url: string) =>
    Promise.resolve(
      String(url).endsWith('/TEST-VIN-001') ? { ok: true, json: () => Promise.resolve(body) } : { ok: false },
    ),
  ) as unknown as typeof fetch;
  render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
  await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull(), { timeout: 2000 });
}

describe('header status line: the most recent timestamp wins, whichever field carries it', () => {
  test.each(permutations(FIELDS).map((o) => [o.join(' > '), o] as const))('%s', async (_label, order) => {
    const { vehicle, latestTelemetry, newest } = fixture(order);
    await renderWith({ vehicle, latestTelemetry });

    expect(screen.getByTestId('vehicle-last-seen').textContent).toBe(`Last seen ${formatLastSeen(newest)}`);
    // liveState is 'live' (connected + onRoster) → LIVE_STATE_LABEL shows 'Live', not 'Connected'
    expect(screen.getByTestId('vehicle-status-line').textContent).toContain('Live');
    expect(screen.getByTestId('vehicle-status-line').textContent).not.toContain('Connected');
  });
});

describe('header status line: connection word', () => {
  test.each([
    // connectionStatus=connected + onRoster=true → liveState='live' → label 'Live'
    ['connected', { onRoster: true }, 'Live', 'History only'],
    // connectionStatus=disconnected + onRoster=true → liveState='live-off-duty' → label 'Live, off duty'
    ['disconnected', { onRoster: true }, 'Live, off duty', 'History only'],
    // connectionStatus=disconnected + onRoster=false → liveState='history-only' → label 'History only'
    ['disconnected', { onRoster: false }, 'History only', 'Live, off duty'],
  ] as [string, { onRoster: boolean }, string, string][])(
    'connectionStatus=%s + onRoster=%s → shows "%s", not "%s"',
    async (connectionStatus, liveTier, shown, absent) => {
      const { vehicle, latestTelemetry } = fixture(FIELDS);
      await renderWith({ vehicle: { ...vehicle, connectionStatus, liveTier }, latestTelemetry });
      const line = screen.getByTestId('vehicle-status-line').textContent || '';
      expect(line).toContain(shown);
      expect(line).not.toContain(absent);
    },
  );
});

describe('one source: the Health Score widget gets the header status, unchanged', () => {
  test.each(permutations(FIELDS).map((o) => [o.join(' > '), o] as const))('%s', async (_label, order) => {
    const { vehicle, latestTelemetry, newest } = fixture(order);
    await renderWith({ vehicle, latestTelemetry });

    const last = healthWidgetProps[healthWidgetProps.length - 1];
    // liveState is 'live': fixture now includes liveTier.onRoster=true
    expect(last.status).toEqual({ connectionStatus: 'connected', lastSeenMs: newest, source: order[0], liveState: 'live' });
  });

  test('the Details tab does not repeat connection or last-seen', async () => {
    const { vehicle, latestTelemetry } = fixture(FIELDS);
    await renderWith({ vehicle, latestTelemetry });
    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: 'Details' }));
    });

    for (const label of ['Connection Status', 'Last Connected', 'Last Updated', 'Last data received', 'Last seen']) {
      expect(screen.queryByText(label)).toBeNull();
    }
    expect(screen.getAllByTestId('vehicle-last-seen')).toHaveLength(1);
  });
});

describe('deriveVehicleStatus / parseTimestampMs', () => {
  test('no usable timestamp reads "never", not the epoch or the current time', () => {
    const status = deriveVehicleStatus({ connectionStatus: 'disconnected', lastSeenAt: 0, lastConnectedAt: '' }, { timestamp: 0 });
    expect(status).toEqual({ connectionStatus: 'disconnected', lastSeenMs: null, source: null, liveState: 'history-only' });
    expect(formatLastSeen(status.lastSeenMs)).toBe('never');
  });

  test('seconds, milliseconds, numeric strings and ISO strings are the same instant', () => {
    const ms = T[1];
    expect(parseTimestampMs(ms)).toBe(ms);
    expect(parseTimestampMs(ms / 1000)).toBe(ms);
    expect(parseTimestampMs(String(ms))).toBe(ms);
    expect(parseTimestampMs(new Date(ms).toISOString())).toBe(ms);
    expect(parseTimestampMs('not a date')).toBeNull();
    expect(parseTimestampMs(true)).toBeNull(); // Number(true) is 1, i.e. 1970
    expect(parseTimestampMs({})).toBeNull();
  });

  test('an unrecognised connectionStatus is unknown, not "connected"', () => {
    expect(deriveVehicleStatus({ connectionStatus: 'weird' } as never, null).connectionStatus).toBeNull();
  });
});
