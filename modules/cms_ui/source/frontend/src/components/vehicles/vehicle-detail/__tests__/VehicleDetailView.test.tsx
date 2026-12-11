// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// RED-PHASE SKELETONS — spec § 9 matrix T1, T2, T3
// Tests are authored here and expected to FAIL until Group 5.1 ships
// the `isOEM1Vehicle` early-return branch in VehicleDetailView.tsx.

import React from 'react';
import { render, screen, waitFor, act, fireEvent } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { SIMULATOR_OFFLINE_REASON } from '../vehicleCapabilities';
import { isOEM1Vehicle, getVehicleSource } from '@/types/fleet-types';

// ── Module mocks ────────────────────────────────────────────────────────────

vi.mock('react-router-dom', () => ({
  useParams: () => ({ vehicleId: 'TEST-VIN-001' }),
  useNavigate: () => vi.fn(),
}));

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({ getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }) }),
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
  getRuntimeConfig: () => ({ apiEndpoint: 'http://localhost/' }),
  getApiEndpoint: () => 'http://localhost/',
}));

vi.mock('@/utils/simulation-config', () => ({
  getSimulationApiBase: () => 'http://localhost',
  getSimulationMode: () => 'local',
}));

vi.mock('@/utils/constants', () => ({ UI_ROUTES: { VEHICLE_MANAGEMENT: '/vehicles' } }));

// Heavy child components — stubs prevent sub-dependency import errors.
// data-testid markers identify CMS-native sub-tree elements so T1 can
// assert their absence when the OEM1 branch is active (Group 5.1 wires this).
vi.mock('@/components/vehicles/vehicle-detail/FWELogViewer', () => ({
  default: () => <div data-testid="cms-fwe-log-viewer" />,
}));
vi.mock('@/components/vehicles/vehicle-detail/SimLogViewer', () => ({
  default: () => <div data-testid="cms-sim-log-viewer" />,
}));
// Spec 2026-09-30-cms-vehicle-detail-ia A4: capture the props the page hands the
// card, so the fleetId the Enroll gate depends on is checked at the mount.
const connectedServicesCardProps: Array<Record<string, unknown>> = [];
vi.mock('@/components/vehicles/vehicle-detail/ConnectedServicesCard', () => ({
  default: (props: Record<string, unknown>) => {
    connectedServicesCardProps.push(props);
    return (
      <div
        data-testid="cms-connected-services-card"
        data-mode={(props.mode as string | undefined) ?? 'full'}
      />
    );
  },
}));
vi.mock('@/components/vehicles/vehicle-detail/RemoteCommandsPanel', () => ({
  default: () => <div data-testid="cms-remote-commands" />,
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleDTCsTable', () => ({
  default: () => <div data-testid="cms-dtc-table" />,
}));
// FG3: capture what the page hands the Diagnostics panel for dispatch evidence.
const diagnosticsPanelProps: Array<Record<string, unknown>> = [];
vi.mock('@/components/vehicles/vehicle-detail/VehicleDiagnosticsPanel', () => ({
  default: (props: Record<string, unknown>) => {
    diagnosticsPanelProps.push(props);
    return <div data-testid="cms-diagnostics-panel" />;
  },
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleCampaignsTable', () => ({
  default: () => <div data-testid="cms-campaigns-table" />,
}));
vi.mock('@/components/vehicles/vehicle-detail/TirePressureWidget', () => ({
  default: () => <div />,
}));
vi.mock('@/components/vehicles/vehicle-detail/TripSimulatorModal', () => ({
  default: () => <div />,
}));
vi.mock('@/components/vehicles/vehicle-detail/RouteMapModal', () => ({
  RouteMapModal: () => <div />,
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleRecallWidget', () => ({
  default: () => <div data-testid="cms-recall-widget" />,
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

vi.mock('@/auth/useUserRole', () => ({
  useUserRole: () => ({ isAdmin: true, isOperator: false, isViewer: false, isConnectAgent: false, isEngineer: false, canWrite: true, fleetIds: [] }),
}));

vi.mock(
  '@/components/vehicles/vehicle-detail/vehicle-detail-tabs-borderless.css',
  () => ({}),
);

// ── Fixtures ────────────────────────────────────────────────────────────────

// W7: only oem_source varies; all other fields use existing VehicleItem shape
// verbatim per spec C1 (no snake/camel cleanup).
function makeVehicleApiResponse(oem_source?: string) {
  return {
    vehicle: {
      vehicleId: 'TEST-VIN-001',
      vin: 'TEST-VIN-001',
      make: 'OEM-A',
      model: 'Truck-Generic',
      year: 2022,
      connectionStatus: 'connected',
      activityStatus: 'active',
      enrollmentStatus: 'ACTIVE',
      ...(oem_source !== undefined ? { oem_source } : {}),
    },
  };
}

function makeFetchMock(vehicleResponse: object) {
  return vi.fn().mockImplementation((url: string) => {
    if (String(url).includes('/dtcs')) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: [] }) });
    }
    if (String(url).includes('/api/simulation')) {
      return Promise.resolve({ ok: false });
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(vehicleResponse) });
  });
}

// ── Helper: M8 compliance ────────────────────────────────────────────────────
// All conditional logic in test helpers MUST use isOEM1Vehicle / getVehicleSource
// from fleet-types.ts, never literal === 'oem1' (spec M8).

function verifyOEM1Classification(v: Pick<VehicleItem, 'oem_source'>, expected: boolean): void {
  expect(isOEM1Vehicle(v)).toBe(expected);
}

// ── Tests ────────────────────────────────────────────────────────────────────

// Import the component once at module scope — vi.mock() intercepts are
// registered before the describe block runs. The component is heavy so we
// import it at the top level and trust vi.mock() to stub its dependencies.
let VehicleDetailView: React.FC<{ vehicleIdProp?: string }>;

beforeAll(async () => {
  const mod = await import('@/components/vehicles/vehicle-detail/VehicleDetailView');
  VehicleDetailView = mod.default;
});

describe('VehicleDetailView — source-driven branching (spec § 9, T1/T2/T3)', () => {
  let originalFetch: typeof global.fetch;

  beforeEach(() => {
    originalFetch = global.fetch;
  });

  afterEach(() => {
    global.fetch = originalFetch;
  });

  // T1 — oem_source='oem1' → OEM1 enrollment panel rendered inline; CMS sub-tree also present
  test('T1: oem_source=oem1 renders OEM1 enrollment panel within the unified page', async () => {
    verifyOEM1Classification({ oem_source: 'oem1' }, true);
    expect(getVehicleSource({ oem_source: 'oem1' })).toBe('oem1');

    global.fetch = makeFetchMock(makeVehicleApiResponse('oem1'));
    // The OEM1 enrollment panel is on the Details tab (spec
    // 2026-09-30-cms-vehicle-detail-ia D3).
    window.history.pushState({}, '', '?tab=details');

    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);

    await waitFor(
      () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
      { timeout: 2000 },
    );
    window.history.pushState({}, '', '/');

    // OEM1 enrollment panel must be present
    expect(screen.queryByTestId('oem1-enrollment-panel')).toBeInTheDocument();

    // CMS sub-tree is also present (unified page — not a separate OEM1-only view)
    // Stage 2: VehicleDetailHeader is now h2 (page h1 is the ContentLayout title).
    expect(screen.getAllByRole('heading', { level: 2 }).some(
      (h) => /OEM-A.*Truck-Generic|Vehicle/i.test(h.textContent ?? '')
    )).toBe(true);
  });

  // T2 — oem_source='cms' → CMS branch renders; OEM1 branch absent (spec C7)
  // RED PHASE: passes now (CMS path unchanged); must continue passing after Group 5.1.
  test('T2: oem_source=cms renders CMS branch; OEM1 branch is absent', async () => {
    verifyOEM1Classification({ oem_source: 'cms' }, false);
    expect(getVehicleSource({ oem_source: 'cms' })).toBe('cms');

    global.fetch = makeFetchMock(makeVehicleApiResponse('cms'));

    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);

    await waitFor(
      () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
      { timeout: 2000 },
    );

    // OEM1 branch must NOT be present for a CMS vehicle (spec C7)
    expect(screen.queryByTestId('oem1-vehicle-detail-view')).not.toBeInTheDocument();

    // CMS header present (baseline render smoke-check)
    // Stage 2: VehicleDetailHeader is now h2 (page h1 is the ContentLayout title).
    expect(screen.getAllByRole('heading', { level: 2 }).some(
      (h) => /OEM-A.*Truck-Generic|Vehicle/i.test(h.textContent ?? '')
    )).toBe(true);
  });

  // T3 — oem_source undefined → defaults to CMS branch (spec C8 legacy-row tolerance)
  // GREEN even before Group 5.1 (no branch = always CMS = correct for undefined).
  test('T3: oem_source undefined defaults to CMS branch (legacy-row tolerance)', async () => {
    // M8: undefined normalizes to false (cms branch)
    verifyOEM1Classification({ oem_source: undefined }, false);
    expect(getVehicleSource({ oem_source: undefined })).toBe('cms');

    global.fetch = makeFetchMock(makeVehicleApiResponse(undefined));

    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);

    await waitFor(
      () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
      { timeout: 2000 },
    );

    // undefined oem_source must NOT route to OEM1 branch (spec C8)
    expect(screen.queryByTestId('oem1-vehicle-detail-view')).not.toBeInTheDocument();
  });
});

describe('VehicleDetailView — onboard-agent actions gated on classification (issues/2026-09-18-start-agent-button-shown-for-offboard-vehicles/)', () => {
  let originalFetch: typeof global.fetch;

  beforeEach(() => {
    originalFetch = global.fetch;
  });

  afterEach(() => {
    global.fetch = originalFetch;
    window.history.pushState({}, '', '/');
  });

  function makeVehicleApiResponseWithClassification(
    classification: 'onboard' | 'offboard' | 'unknown' | undefined,
  ) {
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
        // No oem_source at all — matches every real Meridian vehicle row
        // (issue's own live finding: `isOEM1` is false for Meridian
        // regardless of true onboard/offboard status, which is exactly
        // the bug this gate fixes).
        ...(classification !== undefined ? { classification } : {}),
      },
    };
  }

  // Previously gated on `!isOEM1` alone, which is `true` (buttons shown)
  // for every vehicle in this describe block regardless of the case below
  // — that was the bug. Each case pins the classification-driven outcome.
  // Spec 2026-09-30-cms-vehicle-detail-ia D12: Start Agent and Trip Simulator
  // moved from the page header to the Simulation tab, which is offered only for
  // an onboard vehicle. `?tab=simulation` opens it when it is offered and falls
  // back to Overview when it is not, so each case below opens the page there.
  test('classification=onboard shows Start Agent', async () => {
    window.history.pushState({}, '', '?tab=simulation');
    global.fetch = makeFetchMock(makeVehicleApiResponseWithClassification('onboard'));

    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);

    await waitFor(
      () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
      { timeout: 2000 },
    );

    expect(screen.queryByText('Start Agent')).toBeInTheDocument();
  });

  // issues/2026-09-19-fwe-agent-logs-and-message-count-shown-for-cloud-vehicle/
  // (CMS-side half of that finding) — FWELogViewer only has state to show for
  // an onboard vehicle; ConnectedServicesCard only has state to show for an
  // offboard one. Each gate is the mirror of the other, both driven by the
  // same classification field, so pinning them together documents that
  // relationship rather than treating them as two unrelated assertions.
  //
  // Changed 2026-09-30: an onboard vehicle mounts the card in
  // `staleEnrollmentOnly` mode, never `full`. That mode renders nothing unless
  // the VIN is still enrolled, and then offers only Unenroll
  // (issues/2026-09-30-cs-feed-rejected-onboard-vehicle-in-scope/).
  // The card is on the Details tab and the FWE log on the Simulation tab
  // (spec 2026-09-30-cms-vehicle-detail-ia D3/D12).
  test('classification=onboard shows FWELogViewer, mounts ConnectedServicesCard only in staleEnrollmentOnly mode', async () => {
    window.history.pushState({}, '', '?tab=details');
    global.fetch = makeFetchMock(makeVehicleApiResponseWithClassification('onboard'));

    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);

    await waitFor(
      () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
      { timeout: 2000 },
    );

    expect(screen.getByTestId('cms-connected-services-card')).toHaveAttribute(
      'data-mode',
      'staleEnrollmentOnly',
    );

    const simulationTab = await screen.findByText('Simulation');
    await act(async () => {
      simulationTab.click();
    });

    expect(await screen.findByTestId('cms-fwe-log-viewer')).toBeInTheDocument();
  });

  test('classification=offboard hides Start Agent (the exact case this issue was filed for)', async () => {
    window.history.pushState({}, '', '?tab=simulation');
    global.fetch = makeFetchMock(makeVehicleApiResponseWithClassification('offboard'));

    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);

    await waitFor(
      () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
      { timeout: 2000 },
    );

    expect(screen.queryByText('Start Agent')).not.toBeInTheDocument();
    expect(screen.queryByText('Trip Simulator')).not.toBeInTheDocument();
    expect(screen.queryByText('Simulator Offline')).not.toBeInTheDocument();
  });

  // Mirror of the onboard case above — the exact live UAT finding for
  // MRDN0000001000021 (onboard) and its sibling (offboard, this test).
  test('classification=offboard shows ConnectedServicesCard, hides FWELogViewer', async () => {
    window.history.pushState({}, '', '?tab=details');
    global.fetch = makeFetchMock(makeVehicleApiResponseWithClassification('offboard'));

    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);

    await waitFor(
      () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
      { timeout: 2000 },
    );

    expect(screen.getByTestId('cms-connected-services-card')).toHaveAttribute('data-mode', 'full');

    // No Simulation tab is offered for an offboard vehicle, so there is no FWE
    // log anywhere on the page.
    expect(screen.queryByRole('tab', { name: 'Simulation' })).not.toBeInTheDocument();
    expect(screen.queryByTestId('cms-fwe-log-viewer')).not.toBeInTheDocument();
  });

  test('classification=unknown hides Start Agent (fail closed, not fail open)', async () => {
    window.history.pushState({}, '', '?tab=simulation');
    global.fetch = makeFetchMock(makeVehicleApiResponseWithClassification('unknown'));

    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);

    await waitFor(
      () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
      { timeout: 2000 },
    );

    expect(screen.queryByText('Start Agent')).not.toBeInTheDocument();
  });

  test('classification absent (legacy row, no field at all) hides Start Agent', async () => {
    window.history.pushState({}, '', '?tab=simulation');
    global.fetch = makeFetchMock(makeVehicleApiResponseWithClassification(undefined));

    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);

    await waitFor(
      () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
      { timeout: 2000 },
    );

    expect(screen.queryByText('Start Agent')).not.toBeInTheDocument();
  });

  // Fail closed on classification: only 'offboard' gets the card that offers
  // Enroll. 2026-09-30.
  test.each([['unknown'], [undefined]])(
    'classification=%s never mounts ConnectedServicesCard in full mode',
    async (classification) => {
      window.history.pushState({}, '', '?tab=details');
      global.fetch = makeFetchMock(
        makeVehicleApiResponseWithClassification(classification as 'unknown' | undefined),
      );

      render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);

      await waitFor(
        () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
        { timeout: 2000 },
      );

      expect(screen.getByTestId('cms-connected-services-card')).toHaveAttribute(
        'data-mode',
        'staleEnrollmentOnly',
      );
    },
  );
});

describe('VehicleDetailView — simulation-agent fetch calls carry auth headers (issues/2026-09-19-simulation-agent-fetch-missing-auth-headers/)', () => {
  let originalFetch: typeof global.fetch;

  beforeEach(() => {
    originalFetch = global.fetch;
  });

  afterEach(() => {
    global.fetch = originalFetch;
    window.history.pushState({}, '', '/');
  });

  // The agent controls and their status poll live on the Simulation tab
  // (spec 2026-09-30-cms-vehicle-detail-ia D12).
  beforeEach(() => {
    window.history.pushState({}, '', '?tab=simulation');
  });

  function makeVehicleApiResponseOnboard() {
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
        // Off the live tier, so Start Agent is offered (a missing liveTier reads as
        // "roster unknown" and greys it out; issue 2026-10-22-stop-agent-stops-every-agent).
        liveTier: { onRoster: false },
      },
    };
  }

  // Fixed by the same commit this test ships with. Prior to the fix, this
  // call carried no `headers` argument at all — the real deployed endpoint
  // 401s an unauthenticated request (confirmed live 2026-09-19), the 401
  // never throws, and `simReachable` silently stayed `false` forever. This
  // test asserts the property that makes the fix real: not merely that the
  // call happens, but that it carries the SAME Authorization header
  // `getAuthHeaders()` returns elsewhere in this component.
  test('agent/status poll sends Authorization header', async () => {
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (String(url).includes('/dtcs')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: [] }) });
      }
      if (String(url).includes('/api/simulation/agent/status')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ agents: [] }) });
      }
      if (String(url).includes('/api/simulation')) {
        return Promise.resolve({ ok: false });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve(makeVehicleApiResponseOnboard()) });
    });
    global.fetch = fetchMock;

    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);

    await waitFor(
      () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
      { timeout: 2000 },
    );

    await waitFor(() => {
      const statusCall = fetchMock.mock.calls.find(
        (call) => String(call[0]).includes('/api/simulation/agent/status'),
      );
      expect(statusCall).toBeDefined();
      const init = statusCall?.[1] as RequestInit | undefined;
      expect(init?.headers).toMatchObject({ Authorization: 'Bearer test-token' });
    });
  });

  // The mutation this guards against: reverting toggleAgent's headers to
  // omit `...getAuthHeaders()` — confirmed to make this test fail before
  // the fix was in place (mutation-tested per testing.md's discipline).
  test('agent/start and agent/stop both send Authorization header', async () => {
    // A VIN unlike the vehicle id, so a swapped or dropped field in the stop body shows.
    const response = makeVehicleApiResponseOnboard();
    response.vehicle.vin = '1MRDTEST000000002';
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (String(url).includes('/dtcs')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: [] }) });
      }
      if (String(url).includes('/api/simulation/agent/status')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ agents: [] }) });
      }
      if (
        String(url).includes('/api/simulation/agent/start') ||
        String(url).includes('/api/simulation/agent/stop')
      ) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve(response) });
    });
    global.fetch = fetchMock;

    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);

    await waitFor(
      () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
      { timeout: 2000 },
    );

    const startButton = await screen.findByText('Start Agent');
    await act(async () => {
      startButton.closest('button')?.click();
    });

    await waitFor(() => {
      const startCall = fetchMock.mock.calls.find(
        (call) => String(call[0]).includes('/api/simulation/agent/start'),
      );
      expect(startCall).toBeDefined();
      const init = startCall?.[1] as RequestInit | undefined;
      expect(init?.headers).toMatchObject({ Authorization: 'Bearer test-token' });
    });

    // The stop half: the same header, and the body names the vehicle. A stop without
    // `vehicleId` is the simulation API's cluster-wide stop, which ends every agent and
    // the live tier's drives (issues/2026-10-22-stop-agent-stops-every-agent).
    const stopButton = await screen.findByText('Stop Agent');
    await act(async () => {
      stopButton.closest('button')?.click();
    });
    await waitFor(() => {
      const stopCall = fetchMock.mock.calls.find(
        (call) => String(call[0]).includes('/api/simulation/agent/stop'),
      );
      expect(stopCall).toBeDefined();
      const init = stopCall?.[1] as RequestInit | undefined;
      expect(init?.headers).toMatchObject({ Authorization: 'Bearer test-token' });
      expect(JSON.parse(String(init?.body))).toEqual({ vin: '1MRDTEST000000002', vehicleId: 'TEST-VIN-001' });
    });
  });

  // User go 2026-10-22: Start agent in the Actions menu makes the same call as the Simulation tab,
  // naming both the VIN and the vehicle id (here different, so a swap or a dropped field shows).
  test('Actions → Start agent posts /agent/start with this VIN and vehicle id', async () => {
    window.history.pushState({}, '', '/');
    const response = makeVehicleApiResponseOnboard();
    response.vehicle.vin = '1MRDTEST000000001';
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (String(url).includes('/dtcs')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: [] }) });
      }
      if (String(url).includes('/api/simulation/agent/status')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ agents: [] }) });
      }
      if (String(url).includes('/api/simulation/agent/start')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
      }
      if (String(url).includes('/api/simulation')) return Promise.resolve({ ok: false });
      return Promise.resolve({ ok: true, json: () => Promise.resolve(response) });
    });
    global.fetch = fetchMock;

    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await waitFor(
      () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
      { timeout: 2000 },
    );

    const menu = createWrapper(document.body).findButtonDropdown('[data-testid="action-menu"]')!;
    // The item is enabled once the simulator has answered.
    await waitFor(async () => {
      await act(async () => { menu.openDropdown(); });
      expect(menu.findItemById('agent')!.getElement().querySelector('[role="menuitem"]')).not.toHaveAttribute('aria-disabled', 'true');
    });
    await act(async () => {
      fireEvent.click(menu.findItemById('agent')!.getElement().querySelector('[role="menuitem"]')!);
    });

    await waitFor(() => {
      const startCall = fetchMock.mock.calls.find((call) => String(call[0]).includes('/api/simulation/agent/start'));
      expect(startCall).toBeDefined();
      const init = startCall?.[1] as RequestInit | undefined;
      expect(init?.method).toBe('POST');
      expect(init?.headers).toMatchObject({ Authorization: 'Bearer test-token' });
      expect(JSON.parse(String(init?.body))).toEqual({ vin: '1MRDTEST000000001', vehicleId: 'TEST-VIN-001' });
    });
  });

  // The page passes its capability answer to the Simulation tab: on a live-tier car the tab's
  // Start Agent is greyed out with the reason, though the simulator answers and there is a certificate.
  test('on a live-tier car the Simulation tab greys Start Agent out and says why', async () => {
    const response = makeVehicleApiResponseOnboard();
    (response.vehicle as { liveTier: unknown }).liveTier = { onRoster: true };
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (String(url).includes('/dtcs')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: [] }) });
      }
      if (String(url).includes('/api/simulation/agent/status')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ agents: [] }) });
      }
      if (String(url).includes('/api/simulation')) return Promise.resolve({ ok: false });
      return Promise.resolve({ ok: true, json: () => Promise.resolve(response) });
    });
    global.fetch = fetchMock;

    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await waitFor(() => expect(screen.getByTestId('agent-capability-reason')).toBeInTheDocument(), { timeout: 2000 });
    // The simulator answered (Trip Simulator is offered), so only the live tier greys Start Agent out.
    await waitFor(() => expect(screen.getByText('Trip Simulator').closest('button')).not.toBeDisabled());
    expect(screen.getByText('Start Agent').closest('button')).toBeDisabled();
  });

  // Review cycle 1 (Start/Stop agent) W3: the menu and the tab read one agent.
  type PageFetch = {
    vehicle?: Record<string, unknown>;
    status?: () => Promise<unknown>;
    action?: (path: 'start' | 'stop') => Promise<unknown>;
    certificate?: () => Promise<unknown>;
  };
  function pageFetch(opts: PageFetch = {}) {
    const response = makeVehicleApiResponseOnboard();
    Object.assign(response.vehicle, opts.vehicle ?? {});
    let vehicleReads = 0;
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      const u = String(url);
      if (u.includes('/dtcs')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: [] }) });
      if (u.includes('/api/simulation/agent/status')) {
        return opts.status ? opts.status() : Promise.resolve({ ok: true, json: () => Promise.resolve({ agents: [] }) });
      }
      if (u.includes('/api/simulation/agent/start') || u.includes('/api/simulation/agent/stop')) {
        const path = u.includes('/agent/start') ? 'start' : 'stop';
        return opts.action ? opts.action(path) : Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
      }
      if (u.includes('/api/simulation')) return Promise.resolve({ ok: false });
      if (u.endsWith('/certificate') && opts.certificate) return opts.certificate();
      // The first vehicle read answers; with a certificate stub, later reads (the re-fetch after a
      // provision) never land, so the test sees the page before the re-fetch.
      if (/\/vehicles\/[^/]+$/.test(u.split('?')[0])) {
        vehicleReads += 1;
        if (opts.certificate && vehicleReads > 1) return new Promise(() => {});
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve(response) });
    });
    global.fetch = fetchMock;
    return fetchMock;
  }

  const actionsMenu = () => createWrapper(document.body).findButtonDropdown('[data-testid="action-menu"]')!;
  async function menuAgentItem() {
    const menu = actionsMenu();
    await act(async () => { menu.openDropdown(); });
    return menu.findItemById('agent')!.getElement().querySelector('[role="menuitem"]') as HTMLElement;
  }
  const loaded = () =>
    waitFor(() => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(), { timeout: 2000 });

  test('a running agent reads as Stop in the menu and on the tab, and a menu stop flips both', async () => {
    let running = true;
    pageFetch({
      status: () => Promise.resolve({ ok: true, json: () => Promise.resolve({ agents: running ? [{ vin: 'TEST-VIN-001', status: 'RUNNING' }] : [] }) }),
      action: () => { running = false; return Promise.resolve({ ok: true, json: () => Promise.resolve({}) }); },
    });
    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await loaded();
    await waitFor(() => expect(screen.getByText('Stop Agent')).toBeInTheDocument());
    const item = await menuAgentItem();
    expect(item.textContent).toContain('Stop agent');
    await act(async () => { fireEvent.click(item); });
    await waitFor(() => expect(screen.getByText('Start Agent')).toBeInTheDocument());
    expect(screen.queryByText('Stop Agent')).toBeNull();
    expect((await menuAgentItem()).textContent).toContain('Start agent');
  });

  test('a failed status read greys the menu item out with the simulator-offline reason', async () => {
    pageFetch({ status: () => Promise.resolve({ ok: false, status: 503, json: () => Promise.resolve({}) }) });
    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await loaded();
    await waitFor(() => expect(screen.getByText('Simulator Offline')).toBeInTheDocument());
    const item = await menuAgentItem();
    expect(item).toHaveAttribute('aria-disabled', 'true');
    const descId = item.getAttribute('aria-describedby');
    expect(descId && document.getElementById(descId)?.textContent).toBe(SIMULATOR_OFFLINE_REASON);
  });

  // Review cycle 1 W1(b): straight after a 201 the menu and the tab both offer Start, before the re-fetch.
  test('after provisioning a certificate, Start Agent is offered before the vehicle is read again', async () => {
    pageFetch({
      vehicle: { hasCertificate: false, modelManifestName: 'MODEL-X' },
      certificate: () => Promise.resolve({ ok: true, status: 201, json: () => Promise.resolve({}) }),
    });
    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await loaded();
    await waitFor(() => expect(screen.getByText('Trip Simulator')).toBeInTheDocument());
    expect(screen.getByText('Start Agent').closest('button')).toBeDisabled();
    await act(async () => {
      screen.getByText('Provision certificate').closest('button')!.click();
    });
    await waitFor(() => expect(screen.getByText('Start Agent').closest('button')).not.toBeDisabled());
    expect((await menuAgentItem())).not.toHaveAttribute('aria-disabled', 'true');
  });

  // Review cycle 2 W1: the 201 is authoritative for this car's page. The re-fetch after it can be stale
  // (the vehicle GET reads the certificate row without a consistent read), so a stale "no certificate"
  // must not grey Start back out. Leaving the car clears the override; a later visit reads the response.
  test('after a provision, a stale re-fetch keeps Start offered, and a later visit reads the response', async () => {
    const carA = makeVehicleApiResponseOnboard();
    Object.assign(carA.vehicle, { hasCertificate: false, modelManifestName: 'MODEL-X' });
    const carB = makeVehicleApiResponseOnboard();
    Object.assign(carB.vehicle, { vehicleId: 'TEST-VIN-002', vin: 'TEST-VIN-002', classification: 'offboard', oem_source: 'oem1' });
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      const u = String(url).split('?')[0];
      if (u.includes('/dtcs')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: [] }) });
      if (u.includes('/api/simulation/agent/status')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ agents: [] }) });
      }
      if (u.includes('/api/simulation')) return Promise.resolve({ ok: false });
      if (u.endsWith('/certificate')) return Promise.resolve({ ok: true, status: 201, json: () => Promise.resolve({}) });
      // Every read of car A says "no certificate", including the re-fetch right after the 201. A fresh
      // object per read, as a real JSON body is, so each read really replaces the page's vehicle.
      const body = u.endsWith('/vehicles/TEST-VIN-002') ? carB : carA;
      return Promise.resolve({ ok: true, json: () => Promise.resolve(structuredClone(body)) });
    });
    global.fetch = fetchMock;
    const vehicleReads = () =>
      fetchMock.mock.calls.filter((c) => String(c[0]).split('?')[0].endsWith('/vehicles/TEST-VIN-001')).length;

    const { rerender } = render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await loaded();
    await waitFor(() => expect(screen.getByText('Trip Simulator')).toBeInTheDocument());
    expect(screen.getByText('Start Agent').closest('button')).toBeDisabled();
    const readsBefore = vehicleReads();
    await act(async () => {
      screen.getByText('Provision certificate').closest('button')!.click();
    });
    // The stale re-fetch has landed, and Start Agent is still offered on the tab and in the menu.
    await waitFor(() => expect(vehicleReads()).toBe(readsBefore + 1));
    await act(async () => {});
    await waitFor(() => expect(screen.getByText('Start Agent').closest('button')).not.toBeDisabled());
    expect(await menuAgentItem()).not.toHaveAttribute('aria-disabled', 'true');
    expect(screen.queryByTestId('agent-capability-reason')).toBeNull();

    // Another car, then back: the override is gone and car A's response decides.
    rerender(<VehicleDetailView vehicleIdProp="TEST-VIN-002" />);
    await waitFor(() => expect(screen.queryByRole('tab', { name: 'Simulation' })).toBeNull());
    rerender(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await waitFor(() => expect(screen.getByRole('tab', { name: 'Simulation' })).toBeInTheDocument());
    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: 'Simulation' }));
    });
    await waitFor(() => expect(screen.getByText('Trip Simulator')).toBeInTheDocument());
    expect(screen.getByText('Start Agent').closest('button')).toBeDisabled();
    expect(screen.getByTestId('no-certificate-reason')).toBeInTheDocument();
  });

  // Review cycle 1 W2: the page component is reused across vehicles; car A's agent error stays with car A.
  test('an agent error on one car is not shown on the next, offboard car', async () => {
    pageFetch({ action: () => Promise.resolve({ ok: false, status: 403, text: () => Promise.resolve('{"error":"Forbidden"}'), json: () => Promise.resolve({ error: 'Forbidden' }) }) });
    const { rerender } = render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await loaded();
    await waitFor(() => expect(screen.getByText('Start Agent').closest('button')).not.toBeDisabled());
    await act(async () => { screen.getByText('Start Agent').closest('button')!.click(); });
    await waitFor(() => expect(screen.getByTestId('agent-error')).toBeInTheDocument());

    pageFetch({ vehicle: { vehicleId: 'TEST-VIN-002', vin: 'TEST-VIN-002', classification: 'offboard', oem_source: 'oem1' } });
    rerender(<VehicleDetailView vehicleIdProp="TEST-VIN-002" />);
    await loaded();
    await waitFor(() => expect(screen.queryByRole('tab', { name: 'Simulation' })).toBeNull());
    expect(screen.queryByTestId('agent-error')).toBeNull();
  });
});


// FG3 (issue 2026-09-25-diagnostics-ia-uat-defects): the page already loads the
// vehicle's ACTIVE DTCs for its severity badge. Those rows must reach the
// Diagnostics panel, so a threshold-raised code (not read from an ECU, so a scan
// need not return it) is carried in the dispatch to service.
describe('VehicleDetailView — recorded ACTIVE DTCs reach the Diagnostics panel', () => {
  let originalFetch: typeof global.fetch;
  const P0217 = { code: 'P0217', severity: 'CRITICAL', description: 'Engine coolant critically overheated' };

  function fetchWithDtcs(dtcsFor: (url: string) => object | null) {
    return vi.fn().mockImplementation((url: string) => {
      if (String(url).includes('/dtcs')) {
        const body = dtcsFor(String(url));
        return Promise.resolve(body ? { ok: true, json: () => Promise.resolve(body) } : { ok: false });
      }
      if (String(url).includes('/api/simulation')) return Promise.resolve({ ok: false });
      return Promise.resolve({ ok: true, json: () => Promise.resolve(makeVehicleApiResponse('cms')) });
    });
  }

  const lastPanelProps = () => diagnosticsPanelProps[diagnosticsPanelProps.length - 1];

  beforeEach(() => {
    originalFetch = global.fetch;
    diagnosticsPanelProps.length = 0;
    window.history.pushState({}, '', '?tab=dtcs');
  });

  afterEach(() => {
    global.fetch = originalFetch;
    window.history.pushState({}, '', '/');
  });

  test('passes the ACTIVE rows, reduced to code, description and source', async () => {
    global.fetch = fetchWithDtcs(() => ({
      dtcs: [{ ...P0217, source: 'flink-maintenance-processor', occurrenceCount: '3' }, { code: '', severity: 'LOW' }],
    }));
    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await waitFor(() =>
      expect(lastPanelProps()?.recordedActiveDtcs).toEqual([
        { code: 'P0217', description: 'Engine coolant critically overheated', source: 'flink-maintenance-processor' },
      ]),
    );
  });

  test('a late response for the previous vehicle never reaches the next vehicle\'s panel', async () => {
    let releaseA: (v: unknown) => void = () => {};
    const aResponse = new Promise((resolve) => { releaseA = resolve; });
    global.fetch = vi.fn().mockImplementation((url: string) => {
      const u = String(url);
      if (u.includes('/TEST-VIN-001/dtcs')) return aResponse;
      if (u.includes('/dtcs')) return Promise.resolve({ ok: false });
      if (u.includes('/api/simulation')) return Promise.resolve({ ok: false });
      return Promise.resolve({ ok: true, json: () => Promise.resolve(makeVehicleApiResponse('cms')) });
    });
    const { rerender } = render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    rerender(<VehicleDetailView vehicleIdProp="TEST-VIN-002" />);
    await waitFor(() => {
      const calls = vi.mocked(global.fetch).mock.calls.map((c) => String(c[0]));
      expect(calls.some((u) => u.includes('/TEST-VIN-002/dtcs'))).toBe(true);
    });
    await act(async () => {
      releaseA({ ok: true, json: () => Promise.resolve({ dtcs: [P0217] }) });
      await aResponse;
    });
    await waitFor(() => expect(lastPanelProps()?.vehicleId).toBe('TEST-VIN-002'));
    expect(lastPanelProps()?.recordedActiveDtcs).toBeUndefined();
  });

  test('the next vehicle keeps its own codes when the previous vehicle\'s response arrives late', async () => {
    let releaseA: (v: unknown) => void = () => {};
    const aResponse = new Promise((resolve) => { releaseA = resolve; });
    const C0035 = { code: 'C0035', severity: 'HIGH', description: 'Wheel speed sensor' };
    global.fetch = vi.fn().mockImplementation((url: string) => {
      const u = String(url);
      if (u.includes('/TEST-VIN-001/dtcs')) return aResponse;
      if (u.includes('/TEST-VIN-002/dtcs')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: [C0035] }) });
      }
      if (u.includes('/api/simulation')) return Promise.resolve({ ok: false });
      return Promise.resolve({ ok: true, json: () => Promise.resolve(makeVehicleApiResponse('cms')) });
    });
    const { rerender } = render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    rerender(<VehicleDetailView vehicleIdProp="TEST-VIN-002" />);
    await waitFor(() =>
      expect(lastPanelProps()?.recordedActiveDtcs).toEqual([{ code: 'C0035', description: 'Wheel speed sensor' }]),
    );
    await act(async () => {
      releaseA({ ok: true, json: () => Promise.resolve({ dtcs: [P0217] }) });
      await aResponse;
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(lastPanelProps()?.vehicleId).toBe('TEST-VIN-002');
    expect(lastPanelProps()?.recordedActiveDtcs).toEqual([{ code: 'C0035', description: 'Wheel speed sensor' }]);
  });

  test('a failed fetch for the next vehicle does not keep the previous vehicle\'s codes', async () => {
    global.fetch = fetchWithDtcs((url) => (url.includes('/TEST-VIN-001/') ? { dtcs: [P0217] } : null));
    const { rerender } = render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await waitFor(() => expect(lastPanelProps()?.recordedActiveDtcs).toHaveLength(1));
    rerender(<VehicleDetailView vehicleIdProp="TEST-VIN-002" />);
    await waitFor(() => {
      const calls = vi.mocked(global.fetch).mock.calls.map((c) => String(c[0]));
      expect(calls.some((u) => u.includes('/TEST-VIN-002/dtcs'))).toBe(true);
    });
    await waitFor(() => expect(lastPanelProps()?.recordedActiveDtcs).toBeUndefined());
  });
});


// Spec 2026-09-30-cms-vehicle-detail-ia, Phase A (Fix Group A, review cycle 1).
// Render-level checks for the properties the source guards in
// VehicleDetailView.phase-a-honesty.test.ts cannot see: what the Overview recall
// tile actually shows, where a ?tab=warranty bookmark actually lands, and which
// fleet the page hands the Connected Services card.
describe('VehicleDetailView — Phase A honesty, rendered', () => {
  let originalFetch: typeof global.fetch;

  function vehicleResponse(extra: Record<string, unknown> = {}) {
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
        ...extra,
      },
    };
  }

  async function renderLoaded() {
    render(<VehicleDetailView vehicleIdProp="TEST-VIN-001" />);
    await waitFor(
      () => expect(screen.queryByText('Loading vehicle details...')).not.toBeInTheDocument(),
      { timeout: 2000 },
    );
  }

  beforeEach(() => {
    originalFetch = global.fetch;
    connectedServicesCardProps.length = 0;
  });

  afterEach(() => {
    global.fetch = originalFetch;
    window.history.pushState({}, '', '/');
  });

  // The fetch mock answers /recalls with a body that is not a recall envelope,
  // so the lookup is unknown. Known answers are covered in
  // VehicleDetailView.attention-row.test.tsx.
  test('the Overview "Active Recalls" tile shows unknown, never a count', async () => {
    global.fetch = makeFetchMock(vehicleResponse());
    await renderLoaded();

    const tile = screen.getByTestId('kpi-active-recalls');
    expect(tile.textContent?.trim()).toBe('—');
    // A digit here is a count the page has no source for. "0" was the false
    // clear this phase removed.
    expect(tile.textContent).not.toMatch(/\d/);
    expect(screen.getByTestId('kpi-active-recalls-sub').textContent).toBe('Not available');
  });

  test('the Overview has no "Warranty Claims" tile', async () => {
    global.fetch = makeFetchMock(vehicleResponse());
    await renderLoaded();

    expect(screen.queryByText('Warranty Claims')).not.toBeInTheDocument();
  });

  // Phase B (Task 4.2): `warranty` now maps to Service & Recalls, which shows
  // the recall status from the page's recall lookup.
  test('a ?tab=warranty bookmark opens the tab with the recall status', async () => {
    window.history.pushState({}, '', '?tab=warranty');
    global.fetch = makeFetchMock(vehicleResponse());
    await renderLoaded();

    expect(await screen.findByTestId('service-recalls-status')).toBeInTheDocument();
    expect(screen.queryByText('Warranty')).not.toBeInTheDocument();
  });

  test('the Connected Services card receives the vehicle fleet', async () => {
    window.history.pushState({}, '', '?tab=details');
    global.fetch = makeFetchMock(
      vehicleResponse({ classification: 'offboard', fleetId: 'fleet-meridian-001' }),
    );
    await renderLoaded();

    expect(screen.getByTestId('cms-connected-services-card')).toBeInTheDocument();
    const last = connectedServicesCardProps[connectedServicesCardProps.length - 1];
    expect(last.vin).toBe('TEST-VIN-001');
    expect(last.fleetId).toBe('fleet-meridian-001');
  });
});


// W3: canReturnToService uses canWrite (not isAdmin||isOperator) — M4 prevention.
// Full component-level coverage: VehicleGrounding.test.tsx "read-only roles see no button".
// Page wiring confirmed: VehicleDetailView.tsx passes canWrite, not isAdmin||isOperator.
