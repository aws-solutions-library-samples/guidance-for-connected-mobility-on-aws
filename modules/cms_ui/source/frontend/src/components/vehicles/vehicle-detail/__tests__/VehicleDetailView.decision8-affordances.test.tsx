// SPDX-License-Identifier: Apache-2.0

// ╔══════════════════════════════════════════════════════════════════════════╗
// ║  DO NOT DELETE. DO NOT "CLEAN UP". This file exists to FAIL.             ║
// ╚══════════════════════════════════════════════════════════════════════════╝
//
// This is a POSITIVE guard: it asserts that the per-vehicle simulation
// affordances on the vehicle detail page CONTINUE TO EXIST.
//
// Why it exists
// -------------
// Spec `2026-09-14-cms-frontend-fleet-persona-alignment` Phase B (Group 5)
// planned to REMOVE these affordances. That plan was superseded on 2026-09-15
// (`decisions.md` § "2026-09-15 — Tasks 5.2–5.5 are SUPERSEDED; simulation
// stays in CMS") because `2026-09-15-cms-cs-campaign-ownership`:
//
//   * Decision 8  — Trip Simulator and Start Agent STAY in CMS. A fleet
//                   operator authoring and testing its own collection campaign
//                   is within operator authority, and the Trip Simulator is the
//                   affordance that exercises that loop. There is no CS-side
//                   replacement.
//   * Decision 11 — CS's `POST /simulate/start` is a SECOND, independently
//                   gated dispatch path, not a replacement. Simulation runs
//                   from BOTH portals.
//
// Group 5 has nevertheless been rebuilt TWICE against that standing decision:
// commit `989f2127` (2026-09-18, reverted by `ec4cd1eb`) and again on
// 2026-09-24. Both times the session read `tasks.md`'s task bodies and not
// `decisions.md`. Both times the full test suite stayed GREEN, because the only
// assertions that covered these affordances lived inside describe blocks named
// for unrelated issues — and Task 5.4's Verify step explicitly instructs the
// implementer to delete "any test that pins removed state". Following that
// instruction dismantles the guard that would have stopped the change.
//
// So this file is deliberately:
//   * named for the DECISION (`decision8-affordances`), not for an issue, so an
//     issue-guard cleanup pass has no reason to touch it;
//   * self-contained, so it survives edits to any other test file;
//   * loud about being a tripwire, so a session that makes it red reads this
//     header before "fixing" it.
//
// If this file goes red, you are probably re-executing VOID Group 5. Read
// `.kiro/specs/2026-09-14-cms-frontend-fleet-persona-alignment/decisions.md`
// § "2026-09-15 — Tasks 5.2–5.5 are SUPERSEDED" IN FULL before changing
// anything here. Reverting your change is almost certainly the correct fix.
// Deleting or weakening these assertions requires a NEW recorded decision that
// supersedes Decision 8 — a task body alone is not sufficient authority.
//
// See `issues/2026-09-24-void-task-group-rebuilt-twice/`.
//
// 2026-09-30, spec `2026-09-30-cms-vehicle-detail-ia` (D12, Task 4.5): the
// affordances MOVED, they were not removed. Start Agent, Trip Simulator, the
// simulator log and the FWE log left the page header and the "Logs" tab for a
// "Simulation" tab, offered for an onboard vehicle to a caller who may write to
// it. The four Decision 8 tests below now open that tab; what they assert is
// unchanged. The same spec extends this file (instead of adding a parallel one)
// with the per-persona write-affordance matrix of its D4.

import React from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';

// ── Module mocks ────────────────────────────────────────────────────────────
// Mirrors VehicleDetailView.test.tsx's mock set. Duplicated ON PURPOSE: this
// guard must not break, or be silently disabled, by edits to that file.
//
// Unlike that file, the role hook is REAL: `useUserRole` derives the persona
// from the signed-in user's groups and `custom:fleetIds`, exactly as in the
// app, so the matrix below exercises the real gate. The Connected Services card,
// the campaigns table and the OEM1 enrollment panel are real too, because each
// carries a write affordance the matrix must see.

type TestUser = { groups: string[]; fleetIds: string };
let currentUser: TestUser = { groups: ['platform-admin'], fleetIds: '' };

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
      groups: currentUser.groups,
      roles: currentUser.groups,
      fleetIds: currentUser.fleetIds,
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

vi.mock('@/utils/constants', () => ({ UI_ROUTES: { VEHICLE_MANAGEMENT: '/vehicles', VEHICLE_EDIT: '/vehicles/edit' } }));

// The campaigns table reads through authFetch; an empty list is enough, since
// the matrix asserts which controls render, not campaign contents. Group 5's
// sections read through it too, and get one row each, so their read-only
// controls (repair-order link, map link, evidence toggle) are on screen and the
// reader allowlist is exercised.
const AUTH_FETCH_BODIES: Array<[RegExp, unknown]> = [
  [/\/service-history\?/, { serviceRecords: [{ serviceId: 'ro-1', serviceDate: '2026-09-20', status: 'Open', provenance: 'dms' }], dataSource: 'live', cacheOnlyCount: 0 }],
  [/\/safety-events\?/, {
    events: [{ eventId: 'E-1', eventType: 'hard_braking', severity: 'high', timestamp: 1727784000, location: { latitude: 37.7, longitude: -122.4 } }],
    pagination: { page: 1, limit: 50, total: 1, totalPages: 1 },
  }],
  [/\/findings$/, {
    findingsStatus: 'ok', checkedAt: '2026-10-01T12:00:00Z',
    findings: [{ findingId: 'F-1', headline: 'Battery healthy', severity: 'routine', computedAt: '2026-09-29T12:00:00Z', evidence: [{ kind: 'k', value: '1' }], evidenceTotal: 1 }],
  }],
];
vi.mock('@/utils/authFetch', () => ({
  authFetch: vi.fn((url: string) => {
    const hit = AUTH_FETCH_BODIES.find(([re]) => re.test(String(url)));
    return Promise.resolve({ ok: true, json: () => Promise.resolve(hit ? hit[1] : { campaigns: [] }) });
  }),
}));
vi.mock('@/components/commons/CreateCampaignWizard', () => ({ default: () => <div /> }));

// Connected Services: a feed with no VINs in scope, so a full-mode card shows
// "Not enrolled" and offers Enroll to whoever the card's gate admits.
vi.mock('@/api/connectedServices', async () => {
  const actual = await vi.importActual<typeof import('@/api/connectedServices')>('@/api/connectedServices');
  return {
    ...actual,
    getSubscriptionFeed: vi.fn(() =>
      Promise.resolve({
        subscription_id: 'sub-cms-telemetry',
        records: [],
        count: 0,
        vins_in_scope: [],
        unresolved_vins: [],
        quota: { records_per_call: 100 },
      }),
    ),
    enrollVin: vi.fn(),
    unenrollVin: vi.fn(),
  };
});
vi.mock('@/api/oem1EnrollQuota', () => ({ oem1EnrollQuota: vi.fn(() => Promise.resolve({ remaining: 10 })) }));

vi.mock('@/components/vehicles/vehicle-detail/FWELogViewer', () => ({
  default: () => <div data-testid="cms-fwe-log-viewer" />,
}));
vi.mock('@/components/vehicles/vehicle-detail/SimLogViewer', () => ({
  default: () => <div data-testid="cms-sim-log-viewer" />,
}));
// The command panels are REAL here (review Cycle 5): stubbing them made the
// Remote Commands rows unable to fail, while OEM1RemoteCommandsPanel offered
// Lock / Unlock / Remote Start to every persona. Their API base is all that is
// mocked; their fetches go to the fetch mock below.
vi.mock('@/utils/api-config', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return { ...actual, getCommandsApiBase: () => 'http://localhost' };
});
// The Diagnostics panel belongs to spec 2026-09-29-dtc-clear-and-injection-
// truth-model. It is stubbed, so the matrix does NOT assert the Diagnostics tab:
// review Cycle 5 found its real controls offered to non-writers (Dispatch to an
// operator of another fleet; the DTC table's writes to everyone but
// fleet-viewer). Recorded as a D4 exception and handed to the owning spec in
// this spec's decisions.md.
vi.mock('@/components/vehicles/vehicle-detail/VehicleDiagnosticsPanel', () => ({
  default: () => <div data-testid="cms-diagnostics-panel" />,
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleDTCsTable', () => ({
  default: () => <div data-testid="cms-dtc-table" />,
}));
vi.mock('@/components/vehicles/vehicle-detail/TirePressureWidget', () => ({
  default: () => <div />,
}));
vi.mock('@/components/vehicles/vehicle-detail/TripSimulatorModal', () => ({
  default: () => <div data-testid="cms-trip-simulator-modal" />,
}));
vi.mock('@/components/vehicles/vehicle-detail/RouteMapModal', () => ({
  RouteMapModal: () => <div />,
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleRecallWidget', () => ({
  default: () => <div />,
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleHealthScoreWidget', () => ({
  default: () => <div />,
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleFinancialWidget', () => ({
  default: () => <div />,
}));
vi.mock('@/components/vehicles/vehicle-detail/ScheduleServiceModal', () => ({
  default: () => <div />,
}));
vi.mock('@/components/vehicles/vehicle-detail/EnrollmentStatusSection', () => ({
  VehicleStatusBadge: () => <span />,
}));
vi.mock('@/components/vehicles/vehicle-detail/SimulationLogViewer', () => ({
  default: () => <div />,
}));
vi.mock('@/components/vehicles/vehicle-detail/GeofenceWidget', () => ({
  default: () => <div />,
}));
vi.mock('@/components/commons/TripsTable', () => ({
  TripsTable: () => <div />,
}));
vi.mock('@/components/commons/SafetyEventsTable', () => ({
  SafetyEventsTable: () => <div />,
}));
vi.mock('@/components/commons/SafetyEventLocationModal', () => ({
  SafetyEventLocationModal: () => <div />,
}));
vi.mock('@/components/vehicles/trip-detail/TripMap', () => ({
  TripMap: () => <div />,
}));
vi.mock('@/pages/PlatformAdmin/VehicleDiagnose', () => ({
  default: () => <div data-testid="mock-vehicle-diagnose" />,
}));
vi.mock('@/api/oem1RefreshStatus', () => ({
  oem1RefreshStatus: vi.fn().mockResolvedValue({ refreshed: [] }),
  OEM1RefreshStatusError: class extends Error {},
}));
vi.mock(
  '@/components/vehicles/vehicle-detail/vehicle-detail-tabs-borderless.css',
  () => ({}),
);

// ── Fixtures ────────────────────────────────────────────────────────────────

const FLEET = 'fleet-meridian-001';
const OTHER_FLEET = 'fleet-other-002';

// `classification: 'onboard'` is required: the agent actions are gated on it
// per issues/2026-09-18-start-agent-button-shown-for-offboard-vehicles/. An
// onboard vehicle is the case in which these affordances MUST appear.
// `liveTier: {onRoster: true}` is used here: deriveLiveState returns 'live' for any
// connected car with a boolean roster answer (`vehicleCapabilities.test.ts:40`). Without a
// boolean onRoster (i.e. liveTier missing or null) the vehicle is 'history-only'
// while disabling all command buttons — 'Command panel' affordance still
// detected (container renders), but the fixture should model a live vehicle.
function makeOnboardVehicleResponse() {
  return {
    vehicle: {
      vehicleId: 'TEST-VIN-001',
      vin: 'TEST-VIN-001',
      make: 'Meridian',
      model: 'Trailwind',
      year: 2023,
      connectionStatus: 'connected',
      activityStatus: 'active',
      enrollmentStatus: 'ACTIVE',
      classification: 'onboard',
      fleetId: FLEET,
      fleetName: 'Meridian fleet',
      hasCampaign: true,
      currentDriverName: 'Dana Driver',
      currentDriverId: 'DRV-1',
      liveTier: { onRoster: true },
    },
    // One open alert due soon: the Service table has a row a writer could
    // select, and the header shows the maintenance pill on every tab.
    maintenanceAlerts: {
      items: [{ alertId: 'A1', vehicleId: 'TEST-VIN-001', alertType: 'BRAKE_PAD_WEAR', severity: 'HIGH', description: 'Brake pads', status: 'OPEN', dueDate: Date.now() + 2 * 86_400_000 }],
      total: 1,
    },
  };
}

// An offboard OEM1 vehicle: the Connected Services card mounts in full mode
// (Enroll), the OEM1 panel offers Refresh; the menu offers Unenroll, the only
// unenroll handler that exists for a single vehicle (OEM1 bulk unenroll).
// "Retry enrollment" was removed in Task 6.1b (no handler existed for it).
function makeOffboardOem1VehicleResponse() {
  const base = makeOnboardVehicleResponse();
  return {
    ...base,
    vehicle: {
      ...base.vehicle,
      classification: 'offboard',
      oem_source: 'oem1',
      oem1_active_sku: 'SKU-00000069',
      oem1_enrollment_status: 'FAILED',
      oem1_fcs_code: 8020,
      hasCampaign: undefined,
    },
  };
}

function makeFetchMock(vehicleResponse: object) {
  return vi.fn().mockImplementation((url: string) => {
    if (String(url).includes('/dtcs')) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: [] }) });
    }
    if (String(url).includes('/recalls')) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ feedStatus: 'ok', recalls: [], checkedAt: null }) });
    }
    if (String(url).includes('/api/simulation')) {
      return Promise.resolve({ ok: false });
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(vehicleResponse) });
  });
}

let VehicleDetailView: React.FC<{ vehicleIdProp?: string }>;

beforeAll(async () => {
  const mod = await import('@/components/vehicles/vehicle-detail/VehicleDetailView');
  VehicleDetailView = mod.default;
});

async function renderVehicle(response: object, tab?: string) {
  globalThis.fetch = makeFetchMock(response) as unknown as typeof fetch;
  window.history.pushState({}, '', tab ? `?tab=${tab}` : '/');
  render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
  await waitFor(
    () => expect(screen.queryByText('Loading vehicle details...')).toBeNull(),
    { timeout: 2000 },
  );
}

async function renderOnboardVehicle(tab?: string) {
  await renderVehicle(makeOnboardVehicleResponse(), tab);
}

describe('VehicleDetailView — Decision 8 affordances MUST remain (VOID Group 5 tripwire)', () => {
  let originalFetch: typeof globalThis.fetch;

  beforeEach(() => {
    originalFetch = globalThis.fetch;
    currentUser = { groups: ['platform-admin'], fleetIds: '' };
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    window.history.pushState({}, '', '/');
  });

  // Inverse of VOID task 5.2. Redundant with the classification guard in
  // VehicleDetailView.test.tsx by design — that one is named for an issue and
  // is therefore deletable by a cleanup pass; this one is not.
  test('Start Agent / Stop Agent control is present (VOID 5.2 would remove it)', async () => {
    await renderOnboardVehicle('simulation');

    expect(screen.queryByText(/^(Start Agent|Stop Agent)$/)).not.toBeNull();
  });

  // Also inverse of VOID task 5.2. Asserts the union of both label states: the
  // label is `simReachable ? 'Trip Simulator' : 'Simulator Offline'`, and the
  // fetch mock above makes `/api/simulation` unreachable, so under test the
  // control renders as 'Simulator Offline'. Either label satisfies the
  // decision — what must not happen is the control disappearing entirely.
  test('Trip Simulator / Simulator Offline control is present (VOID 5.2 would remove it)', async () => {
    await renderOnboardVehicle('simulation');

    expect(screen.queryByText(/^(Trip Simulator|Simulator Offline)$/)).not.toBeNull();
  });

  // Inverse of VOID task 5.3. SimLogViewer is scoped to a `simId` the CS portal
  // does not have, so this tab cannot move to CS at all. The "Logs" tab became
  // the "Simulation" tab (D12); it must still hold the simulator log.
  test('Simulation tab (formerly Logs) is present and holds the simulator log (VOID 5.3 would remove it)', async () => {
    await renderOnboardVehicle('logs');

    expect(screen.getByRole('tab', { name: 'Simulation' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByTestId('cms-sim-log-viewer')).toBeInTheDocument();
  });

  // Inverse of VOID task 5.5 — the one assertion here that is not merely
  // "don't delete this". That caption is FACTUALLY FALSE: per Decision 11
  // simulation runs from BOTH portals, so telling an operator it runs from
  // Connected Services misdirects them away from a working local control.
  // `decisions.md:920` quotes this exact sentence and rejects it in advance.
  test('the false "simulation is run from Connected Services" caption is absent (VOID 5.5 would add it)', async () => {
    await renderOnboardVehicle('simulation');

    expect(screen.queryByText(/simulation is run from Connected Services/i)).toBeNull();
  });
});

// ── Per-persona write-affordance matrix (spec 2026-09-30-cms-vehicle-detail-ia
//    D4, Task 4.5) ────────────────────────────────────────────────────────────
//
// "Read-only personas see zero write affordances anywhere on the page." For
// each persona and each vehicle, the test opens EVERY tab the page offers and
// records which write affordances are on screen there, then compares that with
// the expected set. The header's action bar is visible on every tab, so it is
// counted on every tab.
//
// The header's single 'Actions menu' dropdown is the one affordance the writer bar
// contributes; all 5 items live inside it (Schedule service, Send remote command,
// Move fleet, Unenroll, Edit vehicle). The dropdown trigger is counted here as
// 'Actions menu'; what's inside is checked in the explicit menu-items test below.

type Affordance =
  | 'Actions menu'
  | 'Schedule selected alerts'
  | 'Select service alerts'
  | 'Select campaigns'
  | 'Other row selection'
  | 'Enroll on CS card'
  | 'Refresh OEM1 status'
  | 'Create campaign'
  | 'Assign campaign'
  | 'Campaign actions menu'
  | 'Command panel'
  | 'Start Agent'
  | 'Trip Simulator';

function visibleAffordances(): Set<Affordance> {
  const seen = new Set<Affordance>();
  if (screen.queryByTestId('action-menu')) seen.add('Actions menu');
  if (screen.queryByTestId('service-schedule-selected')) seen.add('Schedule selected alerts');
  const checkboxes = screen.queryAllByRole('checkbox');
  const inside = (testId: string) => {
    const table = screen.queryByTestId(testId);
    return table ? checkboxes.filter((c) => table.contains(c)) : [];
  };
  const serviceBoxes = inside('service-alerts-table');
  const campaignBoxes = inside('vehicle-campaigns-table');
  if (serviceBoxes.length > 0) seen.add('Select service alerts');
  if (campaignBoxes.length > 0) seen.add('Select campaigns');
  // Any other selectable rows are a write affordance this matrix does not know.
  if (checkboxes.length > serviceBoxes.length + campaignBoxes.length) seen.add('Other row selection');
  if (screen.queryByTestId('cs-enroll')) seen.add('Enroll on CS card');
  if (screen.queryByTestId('refresh-now-btn')) seen.add('Refresh OEM1 status');
  if (screen.queryByText(/^Create campaign$/)) seen.add('Create campaign');
  if (screen.queryByText(/^Assign existing$/)) seen.add('Assign campaign');
  const campaigns = screen.queryByTestId('vehicle-campaigns-table');
  if (campaigns && within(campaigns).queryByText(/^Actions$/)) seen.add('Campaign actions menu');
  if (screen.queryByText('Quick Actions') || screen.queryAllByText(/^(Lock|Unlock|Remote Start|Remote Stop)$/).length > 0) {
    seen.add('Command panel');
  }
  if (screen.queryByText(/^(Start Agent|Stop Agent)$/)) seen.add('Start Agent');
  if (screen.queryByText(/^(Trip Simulator|Simulator Offline)$/)) seen.add('Trip Simulator');
  return seen;
}

const HEADER: Affordance[] = ['Actions menu'];

/**
 * Default deny for a caller who may not write: every enabled button, menu
 * item, checkbox or input on the tab must be one of these read-only controls.
 * Anything else fails the row, so a write control the list above does not
 * name (review Cycle 5: a new button, an ungated Actions menu) cannot pass.
 * Controls inside a dialog are skipped: a dialog opens only from a control on
 * the tab, which this check sees.
 */
const READ_ONLY_TEST_IDS = new Set([
  // attention pills: each only switches tab
  'attention-faults', 'attention-recalls', 'attention-telemetry-missing', 'attention-telemetry-unknown', 'attention-maintenance',
  'history-only-info',       // history-only Popover trigger (read-only)
  'service-filter',          // Service & Recalls status filter
  'vehicle-driver-link',     // driver detail page
  // 'enrollment-history-link' removed in Task 6.1b: the link itself was deleted.
  'ro-link',                 // Service & Recalls: DMS fleet repair-order page (read-only)
  'safety-event-location',   // Trips & Safety: event location map
  'finding-evidence',        // Overview: a finding's evidence list toggle
]);

function isReadOnlyControl(el: Element): boolean {
  if (el.closest('[role="dialog"]')) return true;
  if (el.getAttribute('role') === 'tab') return true;
  // Named controls only (review Cycle 6): a rule by role or prefix would admit
  // a new ungated Select or a pill-shaped write.
  const testId = el.closest('[data-testid]')?.getAttribute('data-testid') ?? '';
  if (READ_ONLY_TEST_IDS.has(testId)) return true;
  const label = el.getAttribute('aria-label') ?? '';
  if (label === 'Preferences') return true; // page size
  if (/^\d+$/.test(label) || label === 'Next page' || label === 'Previous page') return true; // pagination, exact labels
  if (label === 'Refresh campaigns') return true;
  return false;
}

function unexpectedControls(): string[] {
  return Array.from(document.body.querySelectorAll('button, [role="button"], [role="menuitem"], input, textarea, a[href]'))
    .filter((el) => !(el as HTMLButtonElement).disabled && el.getAttribute('aria-disabled') !== 'true')
    .filter((el) => !isReadOnlyControl(el))
    .map((el) => el.getAttribute('aria-label') || (el.textContent || '').trim() || `<${el.tagName.toLowerCase()} ${el.getAttribute('type') ?? ''}>`);
}

type VehicleKind = 'onboard' | 'offboard-oem1';

/** Expected write affordances per tab label for a caller who MAY write. */
const WRITER_EXPECTED: Record<VehicleKind, Record<string, Affordance[]>> = {
  onboard: {
    Overview: HEADER,
    'Trips & Safety': HEADER,
    'Service & Recalls': [...HEADER, 'Schedule selected alerts', 'Select service alerts'],
    // Cost tab (issues/2026-10-09-vehicle-cost-tab/): read-only — the FI cost
    // actions are recorded by the queue approve/decline flow, not here.
    Cost: HEADER,
    'Remote Commands': [...HEADER, 'Command panel'],
    Details: [...HEADER, 'Create campaign', 'Assign campaign', 'Campaign actions menu', 'Select campaigns'],
    Simulation: [...HEADER, 'Start Agent', 'Trip Simulator'],
  },
  'offboard-oem1': {
    Overview: HEADER,
    'Trips & Safety': HEADER,
    'Service & Recalls': [...HEADER, 'Schedule selected alerts', 'Select service alerts'],
    Cost: HEADER,
    'Remote Commands': [...HEADER, 'Command panel'],
    Details: [...HEADER, 'Enroll on CS card', 'Refresh OEM1 status'],
  },
};

const PERSONAS: Array<{ name: string; groups: string[]; fleetIds: string; writer: boolean }> = [
  { name: 'platform-admin', groups: ['platform-admin'], fleetIds: '', writer: true },
  { name: 'fleet-operator (own fleet)', groups: ['fleet-operator'], fleetIds: `${OTHER_FLEET},${FLEET}`, writer: true },
  { name: 'fleet-operator (other fleet)', groups: ['fleet-operator'], fleetIds: OTHER_FLEET, writer: false },
  { name: 'fleet-viewer', groups: ['fleet-viewer'], fleetIds: FLEET, writer: false },
  { name: 'dispatcher', groups: ['dispatcher'], fleetIds: FLEET, writer: false },
  { name: 'guest', groups: ['fleet-guest'], fleetIds: FLEET, writer: false },
  { name: 'driver (no groups)', groups: [], fleetIds: FLEET, writer: false },
];

const CASES = PERSONAS.flatMap((p) =>
  (['onboard', 'offboard-oem1'] as VehicleKind[]).map((kind) => [p.name, kind, p] as const),
);

async function affordancesByTab(): Promise<{ byTab: Record<string, string[]>; unexpected: Record<string, string[]> }> {
  const result: Record<string, string[]> = {};
  const unexpected: Record<string, string[]> = {};
  const labels = screen.getAllByRole('tab').map((t) => t.textContent || '');
  for (const label of labels) {
    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: label }));
    });
    // Let tab-owned fetches (campaigns, CS feed) settle before looking.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });
    if (label === 'Details') {
      await waitFor(() => expect(screen.queryByTestId('cs-loading')).toBeNull());
    }
    if (label === 'Diagnostics') continue; // stubbed; see the mock's comment
    result[label] = [...visibleAffordances()].sort();
    unexpected[label] = unexpectedControls();
  }
  return { byTab: result, unexpected };
}

describe('VehicleDetailView — write affordances per persona, vehicle and tab (D4)', () => {
  let originalFetch: typeof globalThis.fetch;

  beforeEach(() => {
    originalFetch = globalThis.fetch;
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    window.history.pushState({}, '', '/');
  });

  test.each(CASES)('%s on an %s vehicle', async (_name, kind, persona) => {
    currentUser = { groups: persona.groups, fleetIds: persona.fleetIds };
    await renderVehicle(kind === 'onboard' ? makeOnboardVehicleResponse() : makeOffboardOem1VehicleResponse());

    const { byTab, unexpected } = await affordancesByTab();

    const expected: Record<string, string[]> = {};
    for (const [label, list] of Object.entries(WRITER_EXPECTED[kind])) {
      if (label === 'Simulation' && !persona.writer) continue; // not offered at all
      expected[label] = persona.writer ? [...list].sort() : [];
    }
    expect(byTab).toEqual(expected);
    // The fixture's pill and driver link are on screen, so the allowlist is exercised.
    expect(screen.getByTestId('attention-maintenance')).toBeInTheDocument();
    expect(screen.getByTestId('vehicle-driver-link')).toBeInTheDocument();
    // The Diagnostics tab is offered to everyone; only its contents are unasserted.
    expect(screen.getByRole('tab', { name: 'Diagnostics' })).toBeInTheDocument();
    if (!persona.writer) {
      const none = Object.fromEntries(Object.keys(unexpected).map((label) => [label, []]));
      expect(unexpected).toEqual(none);
      await act(async () => {
        fireEvent.click(screen.getByRole('tab', { name: 'Remote Commands' }));
      });
      expect(screen.getByTestId('commands-read-only')).toBeInTheDocument();
    }
  });

  // The single 'Actions' dropdown holds the same 5 items on every vehicle; they're
  // always present but may be disabled per capabilities. An onboard vehicle adds
  // Start agent (user go 2026-10-22: writers on onboard cars only), so it has 6.
  // The test checks item text content (disabled items still render their text).
  test.each([
    ['onboard', ['Edit vehicle', 'Move fleet', 'Schedule service', 'Send remote command', 'Start agent', 'Unenroll']],
    ['offboard-oem1', ['Edit vehicle', 'Move fleet', 'Schedule service', 'Send remote command', 'Unenroll']],
  ] as const)('the Actions menu on an %s vehicle holds its items for a writer', async (kind, items) => {
    currentUser = { groups: ['fleet-operator'], fleetIds: FLEET };
    await renderVehicle(kind === 'onboard' ? makeOnboardVehicleResponse() : makeOffboardOem1VehicleResponse());

    const menu = screen.getByTestId('action-menu');
    await act(async () => {
      fireEvent.click(within(menu).getByRole('button'));
    });
    const shown = within(menu).getAllByRole('menuitem').map((el) => el.textContent?.trim()).sort();
    expect(shown).toEqual(items.slice().sort());
  });

  // Group 5: the reader allowlist's new entries are exercised. Each control is on
  // screen and enabled for a reader, so the default-deny rows above would fail if
  // the allowlist entry were missing or if the control were a write.
  test('a reader sees the read-only Group 5 controls the allowlist names', async () => {
    currentUser = { groups: ['fleet-viewer'], fleetIds: FLEET };
    await renderVehicle(makeOnboardVehicleResponse());
    const visit = async (label: string, testId: string) => {
      await act(async () => {
        fireEvent.click(screen.getByRole('tab', { name: label }));
      });
      await waitFor(() => expect(screen.getByTestId(testId)).toBeInTheDocument());
    };
    await visit('Overview', 'finding-evidence');
    await visit('Trips & Safety', 'safety-event-location');
    await visit('Service & Recalls', 'ro-link');
    expect(screen.queryByTestId('service-schedule-selected')).toBeNull();
  });
});

// Review cycle 1 (Start/Stop agent) W3: the page polls the agent status only where Start/Stop agent is
// offered (writers on onboard cars). Each poll costs the simulation Lambda four cluster-wide ECS reads.
describe('VehicleDetailView — agent status is polled only where Start/Stop agent is offered', () => {
  let originalFetch: typeof globalThis.fetch;
  beforeEach(() => {
    originalFetch = globalThis.fetch;
  });
  afterEach(() => {
    globalThis.fetch = originalFetch;
    window.history.pushState({}, '', '/');
  });

  const statusCalls = () =>
    (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.filter((c) =>
      String(c[0]).includes('/api/simulation/agent/status'));

  test.each([
    ['a reader on an onboard car', ['fleet-viewer'], FLEET, 'onboard'],
    ['an operator of another fleet on an onboard car', ['fleet-operator'], 'fleet-other', 'onboard'],
    ['a writer on an offboard car', ['fleet-operator'], FLEET, 'offboard-oem1'],
  ] as const)('%s: no agent status call', async (_name, groups, fleetIds, kind) => {
    currentUser = { groups: [...groups], fleetIds };
    await renderVehicle(kind === 'onboard' ? makeOnboardVehicleResponse() : makeOffboardOem1VehicleResponse());
    await act(async () => {});
    expect(statusCalls()).toEqual([]);
  });

  test('a writer on an onboard car: the status is read (the positive control)', async () => {
    currentUser = { groups: ['fleet-operator'], fleetIds: FLEET };
    await renderVehicle(makeOnboardVehicleResponse());
    await waitFor(() => expect(statusCalls().length).toBeGreaterThan(0));
  });
});
