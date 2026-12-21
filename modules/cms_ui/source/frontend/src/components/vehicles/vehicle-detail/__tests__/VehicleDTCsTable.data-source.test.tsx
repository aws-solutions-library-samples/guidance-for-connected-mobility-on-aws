// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Task 5.0 — spec 2026-09-29-dtc-clear-and-injection-truth-model
//
// Three mutation-catching tests for the vehicleDataSource gate (spec § D-5):
//   M1: a vehicle-backed (faultState) DTC must NOT be diverted to the platform path
//   M2: an OEM1 (cloud-telemetry) row must NOT have a Clear button
//   M3: an FWE (vehicle-telemetry) row must NOT lose its Clear button

import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';

// ── Module mocks ─────────────────────────────────────────────────────────────

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({
    getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }),
    user: { groups: ['fleet-operator'], roles: ['fleet-operator'] },
  }),
}));

vi.mock('@/config/api', () => ({
  getApiEndpoint: () => 'http://localhost/',
  getRuntimeConfig: () => ({ apiEndpoint: 'http://localhost/' }),
}));

vi.mock('@/utils/simulation-config', () => ({
  getSimulationApiUrl: (path: string) => `http://localhost/api/simulation${path}`,
  getSimulationApiBase: () => 'http://localhost',
  getSimulationMode: () => 'local',
  isCloudSimAvailable: () => false,
  setSimulationMode: () => {},
}));

vi.mock('@/utils/authFetch', () => ({
  authFetch: vi.fn(),
}));

// Mock ClearDTCModal as a spy component so we can assert the onPlatformClear prop.
// data-platform-clear-mode='vehicle' when onPlatformClear is absent (vehicle command path).
// data-platform-clear-mode='platform' when onPlatformClear is provided (PATCH path).
vi.mock('../ClearDTCModal', () => ({
  default: vi.fn(({ visible, dtc, vehicleId, connectionStatus, onPlatformClear }) =>
    visible ? (
      <div
        data-testid="clear-dtc-modal"
        data-dtc-code={dtc?.code}
        data-vehicle-id={vehicleId}
        data-connection-status={connectionStatus ?? 'undefined'}
        data-platform-clear-mode={onPlatformClear ? 'platform' : 'vehicle'}
      />
    ) : null,
  ),
}));

import { authFetch as authFetchMock } from '@/utils/authFetch';
import VehicleDTCsTable from '../VehicleDTCsTable';
import ClearDTCModal from '../ClearDTCModal';

// ── Shared fixtures ────────────────────────────────────────────────────────

const VEHICLE_ID = 'VEH-DS-001';
const T1 = 1_700_000_000_000;
const T2 = 1_700_000_100_000;

const fweDtcRow = {
  vehicleId: VEHICLE_ID,
  timestamp: T1,
  dtcId: 'dtc-fwe-0001',
  code: 'P0420',
  status: 'ACTIVE',
  severity: 'HIGH',
  system: 'Engine',
  description: 'Catalyst System Efficiency Below Threshold',
  firstSeenAt: T1,
  lastSeenAt: T2,
  occurrenceCount: 1,
  relatedServiceId: '',
  source: 'fwe-uds-dtc',
  ecu: 'ECU_ENGINE',
};

const oem1DtcRow = {
  ...fweDtcRow,
  dtcId: 'dtc-oem1-0001',
  source: 'oem1-uds-dtc',
};

/** faultState with ECU number key "2" (ECU_ENGINE) containing P0420. */
const faultStateWithP0420 = {
  ecus: {
    '2': { req: 0x7e0, resp: 0x7e8, dtcs: ['P0420'] },
  },
};

const emptyFaultState = null;

/** Returns a fetch mock that serves the DTC table with the given rows. */
function mockDtcsFetch(rows: object[]) {
  vi.spyOn(global, 'fetch').mockImplementation((url: RequestInfo | URL) => {
    const s = String(url);
    if (s.includes('/dtcs')) {
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ dtcs: rows, total: rows.length }),
      } as Response);
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve({}) } as Response);
  });
}

/** Returns an authFetch mock that serves the /faults endpoint. */
function mockFaultsFetch(faultState: object | null, injectable: object[] = []) {
  (authFetchMock as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
    if (String(url).includes('/faults')) {
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ faultState, injectable, campaignRunning: false }),
      } as Response);
    }
    return Promise.reject(new Error(`Unexpected authFetch call: ${url}`));
  });
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

// ── Rendering helpers ──────────────────────────────────────────────────────

function renderFweVehicle(
  dtcRows: object[],
  faultState: object | null,
  connectionStatus = 'connected',
) {
  mockDtcsFetch(dtcRows);
  mockFaultsFetch(faultState);
  return render(
    <VehicleDTCsTable
      vehicleId={VEHICLE_ID}
      vehicleDataSource="vehicle-telemetry"
      connectionStatus={connectionStatus}
      canWrite={true}
    />,
  );
}

function renderOem1Vehicle(dtcRows: object[], connectionStatus = 'connected') {
  mockDtcsFetch(dtcRows);
  mockFaultsFetch(emptyFaultState);
  return render(
    <VehicleDTCsTable
      vehicleId={VEHICLE_ID}
      vehicleDataSource="cloud-telemetry"
      connectionStatus={connectionStatus}
      canWrite={true}
    />,
  );
}

// ──────────────────────────────────────────────────────────────────────────────
// M2: OEM1 (cloud-telemetry) rows must NOT have a Clear button
//
// Mutation catch: removing the `isOEM1` gate from the button block makes this
// fail because the button renders for OEM1 rows.
// ──────────────────────────────────────────────────────────────────────────────

describe('OEM1 vehicle — no Clear button (spec § D-5, DU-4)', () => {
  it('does NOT render a Clear button for an OEM1 row', async () => {
    renderOem1Vehicle([oem1DtcRow]);

    await waitFor(() => {
      expect(screen.getByText(oem1DtcRow.code)).toBeInTheDocument();
    });

    // The attested Clear button must be absent — not disabled, absent.
    expect(screen.queryByRole('button', { name: /Clear DTC remotely/i })).toBeNull();
    // Verify the correct affordance is shown instead
    expect(screen.getByText(/Status follows OEM feed/i)).toBeInTheDocument();
  });

  it('does NOT open ClearDTCModal for an OEM1 row', async () => {
    renderOem1Vehicle([oem1DtcRow]);

    await waitFor(() => {
      expect(screen.getByText(oem1DtcRow.code)).toBeInTheDocument();
    });

    expect(screen.queryByTestId('clear-dtc-modal')).toBeNull();
  });
});

// ──────────────────────────────────────────────────────────────────────────────
// M3: FWE (vehicle-telemetry) rows MUST have a Clear button
//
// Mutation catch: inverting the gate (`!isOEM1` → `isOEM1`) removes the Clear
// button from FWE rows. Both faultState-backed and table-only FWE rows must show it.
// ──────────────────────────────────────────────────────────────────────────────

describe('FWE vehicle — Clear button always present (spec § D-5)', () => {
  it('renders a Clear button for an FWE row backed by live faultState', async () => {
    renderFweVehicle([fweDtcRow], faultStateWithP0420);

    await waitFor(() => {
      expect(screen.getByText(fweDtcRow.code)).toBeInTheDocument();
    });

    expect(
      screen.getByRole('button', { name: /Clear DTC remotely/i }),
    ).toBeInTheDocument();
  });

  it('renders a Clear button for an FWE row NOT backed by live faultState', async () => {
    renderFweVehicle([fweDtcRow], emptyFaultState);

    await waitFor(() => {
      expect(screen.getByText(fweDtcRow.code)).toBeInTheDocument();
    });

    expect(
      screen.getByRole('button', { name: /Clear DTC remotely/i }),
    ).toBeInTheDocument();
  });
});

// ──────────────────────────────────────────────────────────────────────────────
// M1: vehicle-backed DTC (faultState) must NOT be diverted to the platform path
//
// The gate: when faultState.ecus[<num>].dtcs includes the code, the modal must
// receive onPlatformClear=undefined (vehicle command path). The platform path
// would turn an attested vehicle clear into a database annotation.
//
// Mutation catch: inverting the `isDtcFaultStateBacked` condition passes
// `onPlatformClear` when there IS a faultState entry, diverting to PATCH.
// The test catches it because data-platform-clear-mode would be 'platform'.
// ──────────────────────────────────────────────────────────────────────────────

describe('FWE vehicle — routing based on faultState backing (spec § D-3)', () => {
  it('M1: faultState-backed DTC uses the vehicle command path (onPlatformClear absent)', async () => {
    renderFweVehicle([fweDtcRow], faultStateWithP0420);

    await waitFor(() => {
      expect(screen.getByText(fweDtcRow.code)).toBeInTheDocument();
    });

    // Click the Clear button to open the modal
    const clearBtn = screen.getByRole('button', { name: /Clear DTC remotely/i });
    clearBtn.click();

    await waitFor(() => {
      expect(screen.getByTestId('clear-dtc-modal')).toBeInTheDocument();
    });

    // Must use vehicle command path — onPlatformClear must be absent.
    expect(screen.getByTestId('clear-dtc-modal')).toHaveAttribute(
      'data-platform-clear-mode',
      'vehicle',
    );
  });

  it('table-only DTC (no faultState) uses the platform path (onPlatformClear provided)', async () => {
    // faultState exists but does NOT contain P0420 — table-only row.
    const faultStateWithOtherCode = {
      ecus: {
        '9': { req: 0x7e8, resp: 0x7ef, dtcs: ['B0001'] },
      },
    };
    renderFweVehicle([fweDtcRow], faultStateWithOtherCode);

    await waitFor(() => {
      expect(screen.getByText(fweDtcRow.code)).toBeInTheDocument();
    });

    const clearBtn = screen.getByRole('button', { name: /Clear DTC remotely/i });
    clearBtn.click();

    await waitFor(() => {
      expect(screen.getByTestId('clear-dtc-modal')).toBeInTheDocument();
    });

    // Must use platform path — onPlatformClear must be present.
    expect(screen.getByTestId('clear-dtc-modal')).toHaveAttribute(
      'data-platform-clear-mode',
      'platform',
    );
  });

  it('missing vehicleDataSource defaults to vehicle-telemetry (shows Clear button)', async () => {
    // When vehicleDataSource is absent, treat as vehicle-telemetry — same as FWE.
    mockDtcsFetch([fweDtcRow]);
    mockFaultsFetch(emptyFaultState);
    render(
      <VehicleDTCsTable
        vehicleId={VEHICLE_ID}
        // vehicleDataSource intentionally absent
        connectionStatus="connected"
        canWrite={true}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText(fweDtcRow.code)).toBeInTheDocument();
    });

    expect(
      screen.getByRole('button', { name: /Clear DTC remotely/i }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Status follows OEM feed/i)).toBeNull();
  });
});

// ──────────────────────────────────────────────────────────────────────────────
// ClearDTCModal platform-clear path integration tests live in
// ClearDTCModal.test.tsx (same file, separate describe block).
// The three structural mutation tests above are the spec's required mutation
// catches for task 5.0. See decisions.md § 5.0 mutation results.


// ──────────────────────────────────────────────────────────────────────────────
// Task 15.6 mutation tests — spec 2026-09-29-dtc-clear-and-injection-truth-model
//
// Four mutation catches for the attested-clear path (Criticals 1-3 + Warning 1):
//   Mutation 1: legacy cloud-oem1 must not become clearable (Critical 1 — dual-read)
//   Mutation 2: rejecting PATCH must not report success (Critical 2 — throws)
//   Mutation 3: onPlatformClear receives attestation (Critical 3 — persistence)
//   Mutation 4: unloaded faultState must not route to platform path (Warning 1)
// ──────────────────────────────────────────────────────────────────────────────

// ──────────────────────────────────────────────────────────────────────────────
// Mutation 1 — legacy cloud-oem1 must not become clearable
//
// Critical 1 (client half): isOEM1 must use the dual-read set {cloud-telemetry,
// cloud-oem1}, not === 'cloud-telemetry'. A vehicle that transitioned from the
// old enum string must still be refused a Clear button.
//
// Mutation catch: changing isOEM1 back to `=== 'cloud-telemetry'` makes this
// test fail because cloud-oem1 would no longer suppress the Clear button.
// ──────────────────────────────────────────────────────────────────────────────

describe('Task 15.6 M1 — legacy cloud-oem1 is treated as OEM1 (dual-read)', () => {
  it('does NOT render a Clear button for vehicleDataSource="cloud-oem1"', async () => {
    mockDtcsFetch([oem1DtcRow]);
    mockFaultsFetch(emptyFaultState);
    render(
      <VehicleDTCsTable
        vehicleId={VEHICLE_ID}
        vehicleDataSource="cloud-oem1"
        connectionStatus="connected"
        canWrite={true}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText(oem1DtcRow.code)).toBeInTheDocument();
    });

    // Must be absent — not disabled — for OEM1 rows.
    expect(screen.queryByRole('button', { name: /Clear DTC remotely/i })).toBeNull();
    expect(screen.getByText(/Status follows OEM feed/i)).toBeInTheDocument();
  });

  it('does NOT open ClearDTCModal for a legacy cloud-oem1 vehicle', async () => {
    mockDtcsFetch([oem1DtcRow]);
    mockFaultsFetch(emptyFaultState);
    render(
      <VehicleDTCsTable
        vehicleId={VEHICLE_ID}
        vehicleDataSource="cloud-oem1"
        connectionStatus="connected"
        canWrite={true}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText(oem1DtcRow.code)).toBeInTheDocument();
    });

    expect(screen.queryByTestId('clear-dtc-modal')).toBeNull();
  });
});

// ──────────────────────────────────────────────────────────────────────────────
// Mutation 2 — rejecting PATCH must not report success
//
// Critical 2: the onPlatformClear lambda built in VehicleDTCsTable must throw
// when the PATCH returns a non-ok status. The modal's catch block then surfaces
// the error and does NOT call onSuccess()/onDismiss().
//
// Mutation catch: if the lambda swallows the error (no throw), the Promise
// resolves successfully and the modal calls onSuccess — onPlatformClearFn would
// NOT throw, which is what the test checks.
// ──────────────────────────────────────────────────────────────────────────────

describe('Task 15.6 M2 — rejecting PATCH propagates through onPlatformClear', () => {
  it('onPlatformClear rejects when the PATCH returns 500', async () => {
    // DTCs load OK; faults load OK (so faultStateLoaded becomes true).
    vi.spyOn(global, 'fetch').mockImplementation((url: RequestInfo | URL, init?: RequestInit) => {
      const s = String(url);
      if (s.includes('/dtcs?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ dtcs: [fweDtcRow], total: 1 }),
        } as Response);
      }
      // PATCH /dtcs/{dtcId} — server error
      if (s.includes('/dtcs/') && (init as RequestInit)?.method === 'PATCH') {
        return Promise.resolve({
          ok: false,
          status: 500,
          text: () => Promise.resolve('Internal server error'),
        } as Response);
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) } as Response);
    });
    // faultState settles to null (no faults) so faultStateLoaded=true, platform path is offered.
    (authFetchMock as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (String(url).includes('/faults')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ faultState: null, injectable: [], campaignRunning: false }),
        } as Response);
      }
      return Promise.reject(new Error(`Unexpected authFetch: ${url}`));
    });

    render(
      <VehicleDTCsTable
        vehicleId={VEHICLE_ID}
        vehicleDataSource="vehicle-telemetry"
        connectionStatus="connected"
        canWrite={true}
      />,
    );

    // Wait for DTCs and faults to load
    await waitFor(() => expect(screen.getByText(fweDtcRow.code)).toBeInTheDocument());

    // Open modal
    screen.getByRole('button', { name: /Clear DTC remotely/i }).click();

    await waitFor(() => expect(screen.getByTestId('clear-dtc-modal')).toBeInTheDocument());

    // Grab onPlatformClear from the mocked modal's last props
    const MockModal = vi.mocked(ClearDTCModal as unknown as ReturnType<typeof vi.fn>);
    const lastCallProps = MockModal.mock.calls[MockModal.mock.calls.length - 1][0] as {
      onPlatformClear?: (att: object) => Promise<void>;
    };

    expect(lastCallProps.onPlatformClear).toBeDefined();

    // Call it — must reject because the PATCH is returning 500
    await expect(
      lastCallProps.onPlatformClear!({ text: 'test', user_email: 'u@e.com', timestamp_ms: 1 }),
    ).rejects.toThrow('HTTP 500');
  });
});

// ──────────────────────────────────────────────────────────────────────────────
// Mutation 3 — onPlatformClear receives attestation dict
//
// Critical 3: the lambda in VehicleDTCsTable must pass an attestation object to
// the PATCH body. The test checks the onPlatformClear prop has the right signature
// by verifying the PATCH body includes clearedAttestation with the expected shape.
// This test is also present (from the modal side) in ClearDTCModal.test.tsx §
// "platform-clear path — attestation is passed to onPlatformClear".
//
// Mutation catch: if the lambda drops clearedAttestation from the body (sends
// `{}` like before), the PATCH body won't contain clearedAttestation and the
// test on the fetch body will fail.
// ──────────────────────────────────────────────────────────────────────────────

describe('Task 15.6 M3 — onPlatformClear sends clearedAttestation in PATCH body', () => {
  it('the attestation passed to onPlatformClear reaches the PATCH body', async () => {
    const capturedBodies: object[] = [];

    vi.spyOn(global, 'fetch').mockImplementation((url: RequestInfo | URL, init?: RequestInit) => {
      const s = String(url);
      if (s.includes('/dtcs?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ dtcs: [fweDtcRow], total: 1 }),
        } as Response);
      }
      if (s.includes('/dtcs/') && (init as RequestInit)?.method === 'PATCH') {
        capturedBodies.push(JSON.parse((init as RequestInit).body as string));
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({}),
        } as Response);
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) } as Response);
    });
    (authFetchMock as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (String(url).includes('/faults')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ faultState: null, injectable: [], campaignRunning: false }),
        } as Response);
      }
      return Promise.reject(new Error(`Unexpected authFetch: ${url}`));
    });

    render(
      <VehicleDTCsTable
        vehicleId={VEHICLE_ID}
        vehicleDataSource="vehicle-telemetry"
        connectionStatus="connected"
        canWrite={true}
      />,
    );

    await waitFor(() => expect(screen.getByText(fweDtcRow.code)).toBeInTheDocument());

    screen.getByRole('button', { name: /Clear DTC remotely/i }).click();
    await waitFor(() => expect(screen.getByTestId('clear-dtc-modal')).toBeInTheDocument());

    const MockModal = vi.mocked(ClearDTCModal as unknown as ReturnType<typeof vi.fn>);
    const lastCallProps = MockModal.mock.calls[MockModal.mock.calls.length - 1][0] as {
      onPlatformClear?: (att: { text: string; user_email: string; timestamp_ms: number }) => Promise<void>;
    };

    expect(lastCallProps.onPlatformClear).toBeDefined();

    const fakeAttestation = {
      text: 'I have verified the underlying repair is complete',
      user_email: 'operator@example.com',
      timestamp_ms: 1_700_000_000_000,
    };
    await lastCallProps.onPlatformClear!(fakeAttestation);

    // The PATCH body must carry clearedAttestation
    expect(capturedBodies).toHaveLength(1);
    expect(capturedBodies[0]).toEqual(
      expect.objectContaining({ clearedAttestation: fakeAttestation }),
    );
  });
});

// ──────────────────────────────────────────────────────────────────────────────
// Mutation 4 — unloaded faultState must not route to platform path
//
// Warning 1: faultState is null before the first /faults read AND after any
// failure. isDtcFaultStateBacked returns false in both cases, so without the
// faultStateLoaded guard every row would be routed to the platform path while
// the simulation API is still pending — including genuinely vehicle-backed faults.
//
// Mutation catch: removing the faultStateLoaded gate from the onPlatformClear
// expression causes the modal to open with data-platform-clear-mode='platform'
// while faultState is still loading. The test verifies it is 'vehicle' instead.
// ──────────────────────────────────────────────────────────────────────────────

describe('Task 15.6 M4 — unloaded faultState must not route to platform path', () => {
  it('Clear modal uses vehicle path while faultState load is still pending', async () => {
    // DTCs resolve immediately; faults NEVER resolve (simulates slow/unreachable API).
    vi.spyOn(global, 'fetch').mockImplementation((url: RequestInfo | URL) => {
      if (String(url).includes('/dtcs')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ dtcs: [fweDtcRow], total: 1 }),
        } as Response);
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) } as Response);
    });
    // authFetch (used by loadFaults) never resolves — faultStateLoaded stays false.
    (authFetchMock as ReturnType<typeof vi.fn>).mockImplementation(
      () => new Promise(() => {}),
    );

    render(
      <VehicleDTCsTable
        vehicleId={VEHICLE_ID}
        vehicleDataSource="vehicle-telemetry"
        connectionStatus="connected"
        canWrite={true}
      />,
    );

    // DTCs are visible; faults are still loading (authFetch never resolved).
    await waitFor(() => expect(screen.getByText(fweDtcRow.code)).toBeInTheDocument());

    // Click Clear — modal opens before faultState settles.
    screen.getByRole('button', { name: /Clear DTC remotely/i }).click();

    await waitFor(() => expect(screen.getByTestId('clear-dtc-modal')).toBeInTheDocument());

    // Must use vehicle path — onPlatformClear absent because faultState not yet loaded.
    expect(screen.getByTestId('clear-dtc-modal')).toHaveAttribute(
      'data-platform-clear-mode',
      'vehicle',
    );
  });
});
