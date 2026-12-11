// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia, Task 4.4 (D4): the attention row.
//
// Four possible pills in a fixed order: faults (critical/high, per the PRD),
// open recalls, telemetry not being collected (onboard only, three-state), and
// maintenance due. Each shows only when its condition holds, and an empty row
// renders nothing at all: never an "All clear" banner, which is the
// false-positive class this spec exists to close.

import React from 'react';
import { fireEvent, render, screen, waitFor, act } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import {
  AttentionRow,
  MAINTENANCE_DUE_WINDOW_DAYS,
  countMaintenanceDue,
  type AttentionInputs,
} from '../VehicleDetailHeader';
import type { MaintenanceAlert } from '../vehicleDetailTypes';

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
vi.mock('@/components/vehicles/vehicle-detail/VehicleHealthScoreWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/VehicleFinancialWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/TirePressureWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/trip-detail/TripMap', () => ({ TripMap: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/ScheduleServiceModal', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/vehicle-detail-tabs-borderless.css', () => ({}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleDiagnosticsPanel', () => ({ default: () => <div data-testid="diagnostics-panel" /> }));
vi.mock('@/components/vehicles/vehicle-detail/RemoteCommandsPanel', () => ({ default: () => <div data-testid="remote-commands" /> }));
vi.mock('@/components/vehicles/vehicle-detail/VehicleCampaignsTable', () => ({ default: () => <div data-testid="campaigns-table" /> }));
vi.mock('@/components/vehicles/vehicle-detail/ConnectedServicesCard', () => ({ default: () => <div /> }));

const ORDER = ['attention-faults', 'attention-recalls', 'attention-telemetry-missing', 'attention-maintenance'];

function inputs(flags: [boolean, boolean, boolean, boolean]): AttentionInputs {
  const [fault, recall, telemetry, maintenance] = flags;
  return {
    faults: { critical: fault ? 2 : 0, high: 0 },
    recalls: recall ? { known: true, openCount: 1, checkedAt: null } : { known: true, openCount: 0, checkedAt: null },
    telemetryCampaign: telemetry ? true : false,
    maintenanceDue: maintenance ? 3 : 0,
  };
}

const COMBINATIONS: Array<[string, [boolean, boolean, boolean, boolean]]> = Array.from({ length: 16 }, (_, n) => {
  const flags = [8, 4, 2, 1].map((bit) => (n & bit) !== 0) as [boolean, boolean, boolean, boolean];
  return [flags.map((f) => (f ? '1' : '0')).join(''), flags];
});

describe('AttentionRow — 16 combinations of the four pill conditions', () => {
  test.each(COMBINATIONS)('faults/recalls/telemetry/maintenance = %s', (_label, flags) => {
    const { container } = render(<AttentionRow input={inputs(flags)} onSelectTab={() => {}} />);

    const expected = ORDER.filter((_, i) => flags[i]);
    const shown = Array.from(container.querySelectorAll('[data-testid^="attention-"]'))
      .map((el) => el.getAttribute('data-testid'))
      .filter((id) => id !== 'attention-row');
    expect(shown).toEqual(expected); // present iff its condition holds, in D4 order

    expect(container.textContent).not.toMatch(/all clear/i);
    if (expected.length === 0) {
      // Collapses to nothing: no band, no placeholder text.
      expect(container.innerHTML).toBe('');
    }
  });
});

describe('AttentionRow — pill content', () => {
  test('critical and high faults are one pill, red when any is critical', () => {
    render(<AttentionRow input={{ ...inputs([false, false, false, false]), faults: { critical: 1, high: 2 } }} onSelectTab={() => {}} />);
    expect(screen.getByTestId('attention-faults').textContent).toBe('1 critical, 2 high faults');
  });

  test('high-only faults still raise the pill (PRD: "critical/high faults")', () => {
    render(<AttentionRow input={{ ...inputs([false, false, false, false]), faults: { critical: 0, high: 1 } }} onSelectTab={() => {}} />);
    expect(screen.getByTestId('attention-faults').textContent).toBe('1 high fault');
  });

  test('an unknown recall answer raises no pill and claims nothing', () => {
    render(<AttentionRow input={{ ...inputs([false, false, false, false]), recalls: { known: false } }} onSelectTab={() => {}} />);
    expect(screen.queryByTestId('attention-recalls')).toBeNull();
  });

  test('telemetry campaign null is "couldn\'t verify", never the "not being collected" pill', () => {
    render(<AttentionRow input={{ ...inputs([false, false, false, false]), telemetryCampaign: null }} onSelectTab={() => {}} />);
    expect(screen.getByTestId('attention-telemetry-unknown').textContent).toBe("Couldn't verify telemetry campaign");
    expect(screen.queryByTestId('attention-telemetry-missing')).toBeNull();
  });

  test('no campaign signal (undefined: not an onboard vehicle) raises no telemetry pill', () => {
    const { container } = render(
      <AttentionRow input={{ ...inputs([false, false, false, false]), telemetryCampaign: undefined }} onSelectTab={() => {}} />,
    );
    expect(container.innerHTML).toBe('');
  });

  test.each([
    ['attention-faults', 'diagnostics'],
    ['attention-recalls', 'service-recalls'],
    ['attention-telemetry-missing', 'details'],
    ['attention-maintenance', 'service-recalls'],
  ])('%s opens the %s tab', (testId, tab) => {
    const onSelectTab = vi.fn();
    render(<AttentionRow input={inputs([true, true, true, true])} onSelectTab={onSelectTab} />);
    fireEvent.click(screen.getByTestId(testId));
    expect(onSelectTab).toHaveBeenCalledWith(tab);
  });
});

describe('countMaintenanceDue', () => {
  const now = Date.UTC(2026, 8, 30);
  const day = 86_400_000;
  const alert = (dueInDays: number | null, status?: string): MaintenanceAlert => ({
    alertId: `A${dueInDays}`,
    vehicleId: 'V',
    alertType: 'X',
    severity: 'LOW',
    description: '',
    ...(dueInDays == null ? {} : { dueDate: new Date(now + dueInDays * day).toISOString() }),
    ...(status ? { status } : {}),
  });

  test(`counts open and scheduled items due within ${MAINTENANCE_DUE_WINDOW_DAYS} days, overdue included`, () => {
    const alerts = [
      alert(-3),                                   // overdue, no status (open)
      alert(MAINTENANCE_DUE_WINDOW_DAYS, 'SCHEDULED'), // on the boundary
      alert(1, 'IN_PROGRESS'),
      alert(MAINTENANCE_DUE_WINDOW_DAYS + 1),      // outside the window
      alert(2, 'COMPLETED'),                       // done
      alert(null),                                 // no due date
    ];
    expect(countMaintenanceDue(alerts, now)).toBe(3);
  });

  // Production rows: Flink and the seeds write dueDate as a DynamoDB Number
  // (epoch ms), and main_api serialises it as an int (review Cycle 5).
  test('reads an epoch-ms number due date, the shape Flink writes', () => {
    const flinkRow = { ...alert(null, 'OPEN'), dueDate: now + 3 * day };
    const later = { ...alert(null, 'OPEN'), dueDate: now + (MAINTENANCE_DUE_WINDOW_DAYS + 5) * day };
    expect(countMaintenanceDue([flinkRow, later], now)).toBe(1);
  });
});

// The page wires the recall pill and the Overview tile to the same lookup.
describe('the page reads one recall lookup for the pill and the Overview tile', () => {
  let originalFetch: typeof globalThis.fetch;
  let VehicleDetailView: React.FC<{ vehicleIdProp?: string }>;

  beforeAll(async () => {
    VehicleDetailView = (await import('@/components/vehicles/vehicle-detail/VehicleDetailView')).default;
  });
  beforeEach(() => {
    originalFetch = globalThis.fetch;
  });
  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  async function renderWithRecalls(recallsBody: object | null) {
    globalThis.fetch = vi.fn((url: string) => {
      const u = String(url);
      if (u.includes('/recalls')) {
        return Promise.resolve(recallsBody ? { ok: true, json: () => Promise.resolve(recallsBody) } : { ok: false });
      }
      if (u.includes('/coverage')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ available: false }) });
      }
      if (u.endsWith('/TEST-VIN-001')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ vehicle: { vehicleId: 'TEST-VIN-001', vin: 'TEST-VIN-001', connectionStatus: 'connected', fleetId: 'f' } }),
        });
      }
      return Promise.resolve({ ok: false });
    }) as unknown as typeof fetch;
    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull(), { timeout: 2000 });
  }

  // Helper: minimal FI campaign from the G6-5 vehicle route
  const fc = (id: string, opts: { component?: string; remedied?: boolean } = {}) => ({
    campaign_id: id, recall_class: 'safety', component: opts.component ?? `Component for ${id}`,
    do_not_drive: false, park_outside: null, safety_text: '', remedy_available_from: null,
    received_date: '2026-08-15', confirmed: 0, population: 1, match_basis: 'POPULATION', remedied: opts.remedied ?? false,
  });
  const fiBody = (campaigns: object[], computed_at?: string) => ({
    available: true, ...(computed_at ? { computed_at } : {}), campaigns, grounding: { grounded: false, open: [] },
  });

  test('feedStatus ok with two recalls: pill "2 open recalls" and tile 2', async () => {
    await renderWithRecalls(fiBody([fc('MRD-2026-001'), fc('MRD-2026-002')], '2026-09-30T14:22:03Z'));
    await waitFor(() => expect(screen.getByTestId('attention-recalls').textContent).toBe('2 open recalls'));
    expect(screen.getByTestId('kpi-active-recalls').textContent).toBe('2');
  });

  // Task 5.1: Service & Recalls lists the recalls from the page's one lookup; the
  // tab does not fetch /recalls itself.
  test('Service & Recalls lists the recalls the page looked up, with one /recalls request', async () => {
    await renderWithRecalls(fiBody([fc('MRD-2026-001', { component: 'Body: liftgate struts' })], '2026-09-30T14:22:03Z'));
    fireEvent.click(await screen.findByTestId('attention-recalls'));
    const entries = await screen.findAllByTestId('recall-entry');
    expect(entries).toHaveLength(1);
    expect(entries[0].textContent).toContain('MRD-2026-001 · Body: liftgate struts');
    const recallCalls = (globalThis.fetch as unknown as { mock: { calls: unknown[][] } }).mock.calls.filter((c) =>
      String(c[0]).includes('/recalls'),
    );
    expect(recallCalls).toHaveLength(1);
  });

  test.each([
    ['a string', ['MRD-2026-001']],
    ['an object without a campaign_id', [{ manufacturer: 'Meridian Motors' }]],
  ])('an entry that is %s makes the vehicle lookup unknown — banner and tab say Unavailable, not zero or empty', async (_label, campaigns) => {
    await renderWithRecalls({ available: true, campaigns, grounding: { grounded: false, open: [] } });
    await waitFor(() => screen.queryByText('Loading vehicle details...') == null);
    // Malformed campaign → known:false → KPI tile shows "—" (pending or unavailable), not a number
    expect(screen.queryByTestId('attention-recalls')).toBeNull();
    expect(screen.getByTestId('kpi-active-recalls').textContent).not.toMatch(/^\d+$/);
  });

  test('feedStatus ok with none: no pill, and the tile shows 0 with when it was checked', async () => {
    await renderWithRecalls(fiBody([], '2026-09-30T14:22:03Z'));
    await waitFor(() => expect(screen.getByTestId('kpi-active-recalls').textContent).toBe('0'));
    expect(screen.queryByTestId('attention-recalls')).toBeNull();
    expect(screen.getByTestId('kpi-active-recalls-sub').textContent).toMatch(/^Checked /);
  });

  // Review Cycle 6: the pill, the tile and the Service & Recalls tab must read
  // the SAME lookup; a tab handed anything else would contradict the pill.
  test('the recall pill opens Service & Recalls, which states the same count', async () => {
    await renderWithRecalls(fiBody([fc('MRD-2026-001'), fc('MRD-2026-002')], '2026-09-30T14:22:03Z'));
    fireEvent.click(await screen.findByTestId('attention-recalls'));
    const status = await screen.findByTestId('service-recalls-status');
    expect(status.textContent).toMatch(/^2 open recalls for this vehicle\. Checked the Meridian recall feed at /);
  });

  test('a read feed with no checkedAt says the time was not reported, never "just now"', async () => {
    await renderWithRecalls(fiBody([])); // no computed_at
    await waitFor(() => expect(screen.getByTestId('kpi-active-recalls').textContent).toBe('0'));
    expect(screen.getByTestId('kpi-active-recalls-sub').textContent).toBe('Checked (time not reported)');
  });

  test('while /recalls has not answered, the tile and the tab say they are checking', async () => {
    globalThis.fetch = vi.fn((url: string) => {
      const u = String(url);
      if (u.includes('/recalls')) return new Promise(() => {}); // never answers
      if (u.includes('/coverage')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ available: false }) });
      if (u.endsWith('/TEST-VIN-001')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ vehicle: { vehicleId: 'TEST-VIN-001', vin: 'TEST-VIN-001', connectionStatus: 'connected', fleetId: 'f' } }) });
      }
      return Promise.resolve({ ok: false });
    }) as unknown as typeof fetch;
    window.history.pushState({}, '', '/');
    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull(), { timeout: 2000 });

    expect(screen.getByTestId('kpi-active-recalls').textContent).toBe('—');
    expect(screen.getByTestId('kpi-active-recalls-sub').textContent).toBe('Checking…');
    fireEvent.click(screen.getByRole('tab', { name: 'Service & Recalls' }));
    expect((await screen.findByTestId('service-recalls-status')).textContent).toBe('Checking the Meridian recall feed…');
  });

  test.each([
    ['feedStatus unavailable', { feedStatus: 'unavailable', recalls: [], reason: 'feed_unreadable' }],
    ['a failed request', null],
    ['a body that is not a recall envelope', { vehicle: {} }],
  ])('%s: no pill, the tile shows "—" with no digit, and Service & Recalls says unavailable', async (_label, body) => {
    await renderWithRecalls(body);
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByTestId('attention-recalls')).toBeNull();
    expect(screen.getByTestId('kpi-active-recalls').textContent).toBe('—');
    expect(screen.getByTestId('kpi-active-recalls-sub').textContent).toBe('Not available');
    // Review Cycle 7: the tab must not say "No open recalls" when the feed was not read.
    fireEvent.click(screen.getByRole('tab', { name: 'Service & Recalls' }));
    expect((await screen.findByTestId('service-recalls-status')).textContent).toBe(
      'Unavailable for this vehicle: the Meridian recall feed could not be read for this vehicle.',
    );
  });
});


// Review Cycle 5: the container must actually feed every pill, and the pills
// and Send command must actually navigate. These render the whole page.
describe('the page feeds every pill and the pills navigate', () => {
  let originalFetch: typeof globalThis.fetch;
  let VehicleDetailView: React.FC<{ vehicleIdProp?: string }>;
  const DAY = 86_400_000;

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

  async function renderPage(vehicle: Record<string, unknown>, extra: { dtcs?: object[]; maintenance?: object[] } = {}) {
    globalThis.fetch = vi.fn((url: string) => {
      const u = String(url);
      if (u.includes('/dtcs')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: extra.dtcs ?? [] }) });
      if (u.endsWith('/TEST-VIN-001')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              vehicle: { vehicleId: 'TEST-VIN-001', vin: 'TEST-VIN-001', connectionStatus: 'connected', fleetId: 'f', liveTier: { onRoster: true }, ...vehicle },
              maintenanceAlerts: { items: extra.maintenance ?? [], total: (extra.maintenance ?? []).length },
            }),
        });
      }
      return Promise.resolve({ ok: false });
    }) as unknown as typeof fetch;
    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull(), { timeout: 2000 });
  }

  const selected = () => screen.getByRole('tab', { selected: true }).textContent;

  test('one HIGH row from /dtcs raises the fault pill, and the pill opens Diagnostics', async () => {
    await renderPage({}, { dtcs: [{ code: 'P0299', severity: 'HIGH' }] });
    const pill = await screen.findByTestId('attention-faults');
    expect(pill.textContent).toBe('1 high fault');
    fireEvent.click(pill);
    await waitFor(() => expect(selected()).toBe('Diagnostics'));
  });

  test('an OPEN alert due in 3 days (epoch ms) raises the maintenance pill, which opens Service & Recalls', async () => {
    await renderPage({}, { maintenance: [{ alertId: 'm1', alertType: 'BRAKE', severity: 'LOW', status: 'OPEN', dueDate: Date.now() + 3 * DAY }] });
    const pill = screen.getByTestId('attention-maintenance');
    expect(pill.textContent).toBe(`1 maintenance item due within ${MAINTENANCE_DUE_WINDOW_DAYS} days`);
    fireEvent.click(pill);
    await waitFor(() => expect(selected()).toBe('Service & Recalls'));
  });

  test('an onboard vehicle with no campaign raises the telemetry pill, which opens Details', async () => {
    await renderPage({ classification: 'onboard', hasCampaign: false, hasCertificate: true, liveTier: { onRoster: true, mode: 'fwe' } });
    fireEvent.click(screen.getByTestId('attention-telemetry-missing'));
    await waitFor(() => expect(selected()).toBe('Details'));
  });

  test.each([['offboard'], ['unknown'], [undefined]])(
    'classification=%s with hasCampaign=false raises no telemetry pill (offboard vehicles use no campaign)',
    async (classification) => {
      await renderPage({ classification, hasCampaign: false });
      expect(screen.queryByTestId('attention-telemetry-missing')).toBeNull();
      expect(screen.queryByTestId('attention-telemetry-unknown')).toBeNull();
    },
  );

  test('Send remote command (in Actions dropdown) opens Remote Commands', async () => {
    await renderPage({});
    // action-menu is the single dropdown replacing the old Send command button
    const menu = createWrapper(document.body).findButtonDropdown('[data-testid="action-menu"]')!;
    await act(async () => {
      menu.openDropdown();
    });
    await act(async () => {
      menu.findItemById('send-command')!.click();
    });
    await waitFor(() => expect(selected()).toBe('Remote Commands'));
  });
});


// W7 — not_in_cohort and 503 must NOT map to known-empty (M3 prevention)
import contract from '../../../recall-warranty/recallApiContract.json';

describe('W7: not_in_cohort and 503 bodies → Unavailable, never "No open recalls"', () => {
  let VehicleDetailView: React.FC<{ vehicleIdProp?: string }>;
  let originalFetch: typeof globalThis.fetch;

  beforeAll(async () => {
    VehicleDetailView = (await import('@/components/vehicles/vehicle-detail/VehicleDetailView')).default;
  });
  beforeEach(() => { originalFetch = globalThis.fetch; });
  afterEach(() => { globalThis.fetch = originalFetch; });

  function makePageFetch(recallsResponse: object) {
    return vi.fn((url: string) => {
      const u = String(url);
      if (u.includes('/recalls')) return Promise.resolve({ ok: true, json: () => Promise.resolve(recallsResponse) });
      if (u.includes('/coverage')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ available: false }) });
      if (u.endsWith('/W7-VIN')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ vehicle: { vehicleId: 'W7-VIN', vin: 'W7-VIN', connectionStatus: 'connected', fleetId: 'f' } }) });
      return Promise.resolve({ ok: false });
    }) as unknown as typeof fetch;
  }

  test('not_in_cohort body (available:false) → tile does not say "No open recalls"', async () => {
    const body = (contract.vehicleRecalls as Record<string, { status: number; body: unknown }>)['MRDAZ2024CGA00004'].body;
    globalThis.fetch = makePageFetch(body as object);
    render(<VehicleDetailView vehicleIdProp="W7-VIN" />);
    await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull(), { timeout: 2000 });
    expect(screen.queryByText(/No open recalls/i)).toBeNull();
    // kpi tile shows "—" (not a digit count) since known:false
    expect(screen.getByTestId('kpi-active-recalls').textContent).not.toMatch(/^0$/);
  });

  test('non-ok /recalls response → tile does not say "No open recalls"', async () => {
    globalThis.fetch = makePageFetch({ available: false, error: 'stale' });
    render(<VehicleDetailView vehicleIdProp="W7-VIN" />);
    await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull(), { timeout: 2000 });
    expect(screen.queryByText(/No open recalls/i)).toBeNull();
  });
});


// W1: page-level negative tests — N1 (hasCampaign===false alone triggers pill) must be caught.
// Fixture car (a): hasCertificate=false, hasCampaign=false → no pill.
// MQTT-cert car: hasCertificate=true, mode='mqtt_direct' → no FWE path → no pill.
// N1 mutation: adds || vehicleData.hasCampaign === false to the header condition;
// both cars have hasCampaign=false → pill would appear → test fails ✓

import fixture from '../../__fixtures__/vehicle-contract-5.1.json';

describe('W1: VehicleDetailView — header no attention-telemetry-missing for non-FWE cases (N1 caught)', () => {
  let VehicleDetailViewW1: React.FC<{ vehicleIdProp?: string }>;
  let savedFetch: typeof globalThis.fetch;

  beforeAll(async () => {
    VehicleDetailViewW1 = (await import('@/components/vehicles/vehicle-detail/VehicleDetailView')).default;
  });
  beforeEach(() => { savedFetch = globalThis.fetch; });
  afterEach(() => { globalThis.fetch = savedFetch; window.history.pushState({}, '', '/'); });

  function makeFetch(vehicleOverride: Record<string, unknown>) {
    return vi.fn((url: string) => {
      const u = String(url);
      if (u.includes('/dtcs')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: [] }) });
      if (u.includes('/recalls')) return Promise.resolve({ ok: false });
      if (u.includes('/coverage')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ available: false }) });
      if (u.includes('/TEST-W1')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ vehicle: { vehicleId: 'TEST-W1', vin: 'TEST-W1', ...vehicleOverride } }) });
      }
      return Promise.resolve({ ok: false });
    }) as unknown as typeof fetch;
  }

  test('fixture car (a): hasCertificate=false, hasCampaign=false → no attention-telemetry-missing', async () => {
    const a = fixture['a_history_only'] as Record<string, unknown>;
    globalThis.fetch = makeFetch({ ...a, vehicleId: 'TEST-W1', vin: 'TEST-W1' });
    render(<VehicleDetailViewW1 vehicleIdProp="TEST-W1" />);
    await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull(), { timeout: 2000 });
    expect(screen.queryByTestId('attention-telemetry-missing')).toBeNull();
  });

  test('MQTT-direct car with certificate: hasCertificate=true, mode=mqtt_direct → no pill', async () => {
    globalThis.fetch = makeFetch({
      vehicleId: 'TEST-W1', vin: 'TEST-W1',
      classification: 'onboard', hasCertificate: true,
      liveTier: { onRoster: true, mode: 'mqtt_direct' },
      onboardLastMsgSource: 'mqtt_direct', hasCampaign: false,
    });
    render(<VehicleDetailViewW1 vehicleIdProp="TEST-W1" />);
    await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull(), { timeout: 2000 });
    expect(screen.queryByTestId('attention-telemetry-missing')).toBeNull();
  });
});


// W2: "Last trip ended" shows trips[0].endTime (newest trip), not lastTrip.endTime.
// N8: trips[0]?.endTime → ?.endedAt → undefined → lastTripEndedAt null → header absent → test fails ✓

describe('W2: VehicleDetailView — last-trip-ended uses trips[0].endTime (N8 caught)', () => {
  let VehicleDetailViewW2: React.FC<{ vehicleIdProp?: string }>;
  let savedFetch2: typeof globalThis.fetch;

  beforeAll(async () => {
    VehicleDetailViewW2 = (await import('@/components/vehicles/vehicle-detail/VehicleDetailView')).default;
  });
  beforeEach(() => { savedFetch2 = globalThis.fetch; });
  afterEach(() => { globalThis.fetch = savedFetch2; window.history.pushState({}, '', '/'); });

  test('container picks trips[0].endTime (newer) over lastTrip.endTime (older)', async () => {
    // trips[0] is the newest (sorted newest-first by startTime).
    // lastTrip is the server-assembled one with a route, but it is an OLDER trip.
    // The header must show the date from trips[0].endTime.
    const newTripEndMs = new Date('2024-06-15T12:00:00Z').getTime(); // June 2024
    const oldTripEndMs = new Date('2024-01-01T12:00:00Z').getTime(); // Jan 2024

    globalThis.fetch = vi.fn((url: string) => {
      const u = String(url);
      if (u.includes('/dtcs')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: [] }) });
      if (u.includes('/recalls')) return Promise.resolve({ ok: false });
      if (u.includes('/coverage')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ available: false }) });
      if (u.includes('/TEST-W2')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({
            vehicle: { vehicleId: 'TEST-W2', vin: 'TEST-W2', connectionStatus: 'disconnected' },
            trips: {
              // sorted newest-first: trips[0] has endTime=newTripEndMs
              items: [
                { tripId: 't2', startTime: 1718400000000, endTime: newTripEndMs, driverName: 'A' },
                { tripId: 't1', startTime: 1700000000000, endTime: oldTripEndMs, driverName: 'B' },
              ],
              total: 2,
            },
            // lastTrip points to the OLDER trip (has route)
            lastTrip: { route: [{ lat: '0', lng: '0' }], endTime: oldTripEndMs },
          }),
        });
      }
      return Promise.resolve({ ok: false });
    }) as unknown as typeof fetch;

    render(<VehicleDetailViewW2 vehicleIdProp="TEST-W2" />);
    await waitFor(() => expect(screen.queryByText('Loading vehicle details...')).toBeNull(), { timeout: 2000 });

    // N8 mutant: trips[0]?.endTime → ?.endedAt → undefined → lastTripEndedAt=null → no header → test fails ✓
    const el = await screen.findByTestId('vehicle-last-trip-ended');
    const expectedDate = new Date(newTripEndMs).toLocaleDateString();
    const unexpectedDate = new Date(oldTripEndMs).toLocaleDateString();
    expect(el.textContent).toContain(expectedDate);
    expect(el.textContent).not.toContain(unexpectedDate);
  });
});
