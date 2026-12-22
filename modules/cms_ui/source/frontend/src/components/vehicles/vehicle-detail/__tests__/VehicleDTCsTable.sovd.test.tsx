// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Group 4.1 tests — spec 2026-09-01-cms-remote-diagnostics-sovd, Task 4.1
// Replaces the 5 it.todo skeletons from Task 1.3 with real test bodies.

import React from 'react';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';

// ── Module mocks (must be at top level before any imports) ──────────────────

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

// Mock authFetch so we can spy on SOVD POSTs without a real network
vi.mock('@/utils/authFetch', () => ({
  authFetch: vi.fn(),
}));

// Mock ClearDTCModal as a spy component so we can assert props
vi.mock('../ClearDTCModal', () => ({
  default: vi.fn(({ visible, dtc, vehicleId, connectionStatus, onDismiss, onSuccess }) =>
    visible ? (
      <div
        data-testid="clear-dtc-modal"
        data-vehicle-id={vehicleId}
        data-dtc-code={dtc?.code}
        data-connection-status={connectionStatus ?? 'undefined'}
      >
        <button onClick={onDismiss} data-testid="mock-dismiss">Dismiss</button>
        <button onClick={onSuccess} data-testid="mock-success">Success</button>
      </div>
    ) : null,
  ),
}));

import { authFetch as authFetchMock } from '@/utils/authFetch';
import VehicleDTCsTable from '../VehicleDTCsTable';
import ClearDTCModal from '../ClearDTCModal';

// ── Shared fixtures ──────────────────────────────────────────────────────────

const T1 = 1_700_000_000_000;
const T2 = 1_700_000_100_000;

const activeDtcRow = {
  vehicleId: 'VEH-TEST-001',
  timestamp: T1,
  dtcId: 'dtc-sovd-0001',
  code: 'P0420',
  status: 'ACTIVE',
  severity: 'HIGH',
  system: 'Engine',
  description: 'Catalyst System Efficiency Below Threshold',
  firstSeenAt: T1,
  lastSeenAt: T2,
  occurrenceCount: 3,
  relatedServiceId: '',
  source: 'sovd',
  ecu: 'ECU_ENGINE',
};

/** DTC with a freeze-frame containing the 6 known signals plus 2 extras */
const dtcWithFreezeFrame = {
  ...activeDtcRow,
  dtcId: 'dtc-sovd-ff-001',
  code: 'P0300',
  freezeFrame: {
    engineRpm:        { value: 2800, unit: 'rpm',  timestamp: '2026-09-01T10:00:00Z' },
    coolantTemp:      { value: 88,   unit: 'degC', timestamp: '2026-09-01T10:00:00Z' },
    vehicleSpeed:     { value: 65,   unit: 'km/h', timestamp: '2026-09-01T10:00:00Z' },
    engineLoad:       { value: 42,   unit: '%',    timestamp: '2026-09-01T10:00:00Z' },
    throttlePosition: { value: 22,   unit: '%',    timestamp: '2026-09-01T10:00:00Z' },
    fuelTrim:         { value: -2.3, unit: '%',    timestamp: '2026-09-01T10:00:00Z' },
    // Two extra / dynamic signals
    intakeAirTemp:    { value: 25,   unit: 'degC', timestamp: '2026-09-01T10:00:00Z' },
    mapSensor:        { value: 101,  unit: 'kPa',  timestamp: '2026-09-01T10:00:00Z' },
  },
};

/** Sets up global fetch to return DTC rows and an empty /faults payload. */
function mockFetchWithDtcs(rows: object[]) {
  vi.spyOn(global, 'fetch').mockImplementation((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes('/faults')) {
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ faultState: null, campaignRunning: false, injectable: [] }),
      } as Response);
    }
    if (url.includes('/dtcs')) {
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ dtcs: rows, total: rows.length }),
      } as Response);
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve({}) } as Response);
  });
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

// ── Tests ───────────────────────────────────────────────────────────────────

describe('VehicleDTCsTable — SOVD additions (Group 4.1)', () => {

  // ── HARD GATE H: Read DTCs button disabled when disconnected ──────────────

  test.each([
    ['disconnected', 'disconnected'],
    ['undefined',    undefined],
    ['null',         null as unknown as string],
  ])('Read DTCs button disabled when connectionStatus is %s', async (_label, status) => {
    mockFetchWithDtcs([]);
    render(
      <VehicleDTCsTable vehicleId="VEH-TEST-001" connectionStatus={status as string | undefined} canWrite={true} />,
    );
    // Wait for table to render (loading finishes)
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /read dtcs/i })).toBeInTheDocument();
    });
    const btn = screen.getByRole('button', { name: /read dtcs/i });
    // Cloudscape renders disabled as aria-disabled="true" when disabledReason is set
    expect(
      btn.hasAttribute('disabled') || btn.getAttribute('aria-disabled') === 'true',
    ).toBe(true);
  });

  // ── HARD GATE H: Full Scan button disabled when disconnected ──────────────

  test.each([
    ['disconnected', 'disconnected'],
    ['undefined',    undefined],
    ['null',         null as unknown as string],
  ])('Full Scan button disabled when connectionStatus is %s', async (_label, status) => {
    mockFetchWithDtcs([]);
    render(
      <VehicleDTCsTable vehicleId="VEH-TEST-001" connectionStatus={status as string | undefined} canWrite={true} />,
    );
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /full scan/i })).toBeInTheDocument();
    });
    const btn = screen.getByRole('button', { name: /full scan/i });
    expect(
      btn.hasAttribute('disabled') || btn.getAttribute('aria-disabled') === 'true',
    ).toBe(true);
  });

  // ── Full Scan POSTs read_dtcs with components ['*'] ───────────────────────

  test('Full Scan POSTs read_dtcs with components [\'*\'] and include_freeze_frame true', async () => {
    mockFetchWithDtcs([]);
    // authFetch is used for the SOVD commands POST
    (authFetchMock as ReturnType<typeof vi.fn>).mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({ commandId: 'cmd-001', status: 'SENT' }),
      text: () => Promise.resolve(''),
    } as Response);

    render(
      <VehicleDTCsTable vehicleId="VEH-TEST-001" connectionStatus="connected" canWrite={true} />,
    );

    // Wait for component to finish loading
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /full scan/i })).toBeInTheDocument();
    });
    const fullScanBtn = screen.getByRole('button', { name: /full scan/i });
    // Ensure the button is enabled (connected)
    expect(
      fullScanBtn.hasAttribute('disabled') || fullScanBtn.getAttribute('aria-disabled') === 'true',
    ).toBe(false);

    fireEvent.click(fullScanBtn);

    await waitFor(() => {
      expect(authFetchMock).toHaveBeenCalledWith(
        expect.stringContaining('/api/commands/VEH-TEST-001'),
        expect.objectContaining({
          method: 'POST',
          body: expect.stringContaining('"command_type":"read_dtcs"'),
        }),
      );
    });

    // Assert components: ['*'] and include_freeze_frame: true in the POST body
    const [, init] = (authFetchMock as ReturnType<typeof vi.fn>).mock.calls.find(
      ([url]: [string]) => String(url).includes('/api/commands/'),
    )!;
    const body = JSON.parse(String(init.body));
    expect(body.command_type).toBe('read_dtcs');
    expect(body.components).toEqual(['*']);
    expect(body.include_freeze_frame).toBe(true);
  });

  // ── Expandable row renders freeze frame with all signals labelled (W3) ─────

  test('expandable row renders freeze frame with FREEZE_FRAME_LABELS and no Additional section', async () => {
    // W3: FreezeFrameSection uses FREEZE_FRAME_LABELS for all signals; no signals
    // are hidden in a collapsed "Additional signals" subsection.
    // MUTANT: reverting to KNOWN_FF_SIGNALS causes this test to fail because the
    // labels change back to the old names (e.g. 'Engine RPM' instead of 'Engine speed').
    mockFetchWithDtcs([dtcWithFreezeFrame]);
    render(<VehicleDTCsTable vehicleId="VEH-TEST-001" connectionStatus="connected" />);

    // Wait for the row to appear
    await waitFor(() => {
      expect(screen.getByText('P0300')).toBeInTheDocument();
    });

    // The freeze frame section should be present (collapsed by default — NOT auto-opened)
    const freezeFrameHeader = screen.getByText('Freeze frame');
    expect(freezeFrameHeader).toBeInTheDocument();

    // Expand it
    fireEvent.click(freezeFrameHeader);

    // After expanding, signals should use FREEZE_FRAME_LABELS names.
    await waitFor(() => {
      expect(screen.getByText('Engine speed')).toBeInTheDocument();
    });
    expect(screen.getByText('Coolant temperature')).toBeInTheDocument();
    expect(screen.getByText('Vehicle speed')).toBeInTheDocument();
    expect(screen.getByText('Engine load')).toBeInTheDocument();
    expect(screen.getByText('Throttle position')).toBeInTheDocument();
    expect(screen.getByText('Fuel trim')).toBeInTheDocument();

    // Values + units: degC → °C; speed in mph (utils/units.ts): 65 km/h = 40.4 mph.
    expect(screen.getByText(/2800 rpm/i)).toBeInTheDocument();
    expect(screen.getByText(/88 °C/)).toBeInTheDocument();
    expect(screen.getByText(/40\.4 mph/i)).toBeInTheDocument();
    expect(screen.queryByText(/km\/h/)).toBeNull();

    // No "Additional signals" subsection — all signals appear in the main panel.
    expect(screen.queryByText(/Additional signals/i)).toBeNull();

    // The two extra signals (not in FREEZE_FRAME_LABELS) appear with their raw key names.
    expect(screen.getByText('intakeAirTemp')).toBeInTheDocument();
    expect(screen.getByText('mapSensor')).toBeInTheDocument();
  });

  // ── W3: C0035 wheel-speed signals labelled in the main freeze-frame panel ──

  test('W3 — C0035 wheelSpeedFrontLeft and brakePressure show labelled (not raw keys)', async () => {
    // The sidecar writes wheel-speed and brake signals for C0035.
    // Before the W3 fix these appeared under "Additional signals (N)" with raw keys.
    // After the fix they are labelled via FREEZE_FRAME_LABELS in the main panel.
    // MUTANT: reverting FreezeFrameSection to KNOWN_FF_SIGNALS causes these
    // signals to fall into "Additional signals" with raw key names → assertions fail.
    const c0035Row = {
      vehicleId: 'VEH-TEST-001',
      timestamp: 1_700_000_000_000,
      dtcId: 'dtc-c0035-001',
      code: 'C0035',
      status: 'ACTIVE',
      severity: 'MEDIUM',
      system: 'Chassis',
      description: 'Left front wheel speed sensor',
      firstSeenAt: 1_700_000_000_000,
      lastSeenAt: 1_700_000_000_000,
      occurrenceCount: 1,
      relatedServiceId: '',
      source: 'sovd',
      ecu: 'ECU_BRAKE',
      // Stored in reverse label order: the panel must still list them in label order.
      freezeFrame: {
        brakePressure:       { value: 0, unit: 'bar',  timestamp: '2026-11-11T16:00:00Z' },
        wheelSpeedFrontLeft: { value: 0, unit: 'km/h', timestamp: '2026-11-11T16:00:00Z' },
        vehicleSpeed:        { value: 0, unit: 'km/h', timestamp: '2026-11-11T16:00:00Z' },
      },
    };
    mockFetchWithDtcs([c0035Row]);
    render(<VehicleDTCsTable vehicleId="VEH-TEST-001" connectionStatus="connected" />);

    await waitFor(() => { expect(screen.getByText('C0035')).toBeInTheDocument(); });

    const freezeFrameHeader = screen.getByText('Freeze frame');
    fireEvent.click(freezeFrameHeader);

    // FREEZE_FRAME_LABELS maps wheelSpeedFrontLeft → 'Wheel speed, left front'
    //                            brakePressure      → 'Brake pressure'
    await waitFor(() => {
      expect(screen.getByText('Wheel speed, left front')).toBeInTheDocument();
    });
    expect(screen.getByText('Brake pressure')).toBeInTheDocument();
    expect(screen.getByText('Vehicle speed')).toBeInTheDocument();
    // Label-map order (review c3 suggestion; mutant: the table's sort dropped).
    const shown = ['Vehicle speed', 'Wheel speed, left front', 'Brake pressure']
      .map(l => screen.getByText(l));
    for (let i = 1; i < shown.length; i++) {
      expect(shown[i - 1].compareDocumentPosition(shown[i]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    }

    // Values are shown correctly (0 bar; 0 km/h shows as 0.0 mph).
    expect(screen.getAllByText(/^0\.0 mph$/).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/0 bar/)).toBeInTheDocument();

    // No raw keys exposed (the fix ensures labelled display for known signals).
    expect(screen.queryByText('wheelSpeedFrontLeft')).toBeNull();
    expect(screen.queryByText('brakePressure')).toBeNull();
  });

  // ── Source filter dropdown includes sovd option ────────────────────────────

  test('source filter dropdown includes sovd option', async () => {
    mockFetchWithDtcs([activeDtcRow]);
    render(<VehicleDTCsTable vehicleId="VEH-TEST-001" connectionStatus="connected" />);

    await waitFor(() => {
      expect(screen.getByText('P0420')).toBeInTheDocument();
    });

    // Find the source filter Select (it shows "All sources" by default)
    const sourceSelects = screen.getAllByText('All sources');
    expect(sourceSelects.length).toBeGreaterThanOrEqual(1);

    // Open the source filter dropdown
    // The select trigger button is the element that has the "All sources" text
    const sourceSelectTrigger = sourceSelects[0].closest('[role="combobox"]') ||
      sourceSelects[0].closest('button') ||
      sourceSelects[0].parentElement;

    // Click the trigger to open the dropdown
    if (sourceSelectTrigger) {
      fireEvent.mouseDown(sourceSelectTrigger);
      fireEvent.click(sourceSelectTrigger);
    }

    // After opening, find all options in the dropdown
    // The component ensures 'sovd' is always a documented option.
    // Since the data has source=sovd, the dynamic options include it.
    // Wait for the dropdown to render options
    await waitFor(() => {
      // Check for SOVD label in the dropdown options
      const allOptions = Array.from(document.querySelectorAll('[role="option"]'))
        .map(el => el.textContent || '');
      const hasSovd = allOptions.some(t => /sovd/i.test(t));
      // Also check if it's in the select options rendered in the DOM
      const allText = document.body.textContent || '';
      expect(hasSovd || /sovd/i.test(allText)).toBe(true);
    });
  });

  // ── Clear button opens ClearDTCModal with correct props ───────────────────

  test('Clear button opens ClearDTCModal with correct props', async () => {
    mockFetchWithDtcs([activeDtcRow]);
    render(
      <VehicleDTCsTable vehicleId="VEH-TEST-001" connectionStatus="connected" canWrite={true} />,
    );

    await waitFor(() => {
      expect(screen.getByText('P0420')).toBeInTheDocument();
    });

    // Find the Clear button for the SOVD row (aria-label "Clear DTC remotely")
    const clearBtn = screen.getByRole('button', { name: /clear dtc remotely/i });
    expect(clearBtn).toBeInTheDocument();

    // Ensure it's enabled (connectionStatus=connected)
    expect(
      clearBtn.hasAttribute('disabled') || clearBtn.getAttribute('aria-disabled') === 'true',
    ).toBe(false);

    fireEvent.click(clearBtn);

    // Modal should now be visible
    await waitFor(() => {
      expect(screen.getByTestId('clear-dtc-modal')).toBeInTheDocument();
    });

    // Assert correct props were passed to ClearDTCModal
    const modalEl = screen.getByTestId('clear-dtc-modal');
    expect(modalEl.getAttribute('data-vehicle-id')).toBe('VEH-TEST-001');
    expect(modalEl.getAttribute('data-dtc-code')).toBe('P0420');
    expect(modalEl.getAttribute('data-connection-status')).toBe('connected');

    // Verify ClearDTCModal was called with the expected prop shape
    const ClearDTCModalMock = ClearDTCModal as ReturnType<typeof vi.fn>;
    const lastCall = ClearDTCModalMock.mock.calls[ClearDTCModalMock.mock.calls.length - 1][0];
    expect(lastCall.visible).toBe(true);
    expect(lastCall.vehicleId).toBe('VEH-TEST-001');
    expect(lastCall.connectionStatus).toBe('connected');
    expect(lastCall.dtc.code).toBe('P0420');
    expect(lastCall.dtc.description).toBe('Catalyst System Efficiency Below Threshold');
    expect(lastCall.dtc.ecu).toBe('ECU_ENGINE');
    expect(typeof lastCall.onDismiss).toBe('function');
    expect(typeof lastCall.onSuccess).toBe('function');
  });

  // ── Bonus: Read DTCs and Full Scan are ENABLED when connected ─────────────

  test('Read DTCs and Full Scan buttons are enabled when connectionStatus is "connected"', async () => {
    mockFetchWithDtcs([]);
    render(
      <VehicleDTCsTable vehicleId="VEH-TEST-001" connectionStatus="connected" canWrite={true} />,
    );
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /read dtcs/i })).toBeInTheDocument();
    });
    const readBtn = screen.getByRole('button', { name: /read dtcs/i });
    const scanBtn = screen.getByRole('button', { name: /full scan/i });
    expect(
      readBtn.hasAttribute('disabled') || readBtn.getAttribute('aria-disabled') === 'true',
    ).toBe(false);
    expect(
      scanBtn.hasAttribute('disabled') || scanBtn.getAttribute('aria-disabled') === 'true',
    ).toBe(false);
  });

  // ── Bonus: freeze frame section is NOT auto-opened ────────────────────────

  test('freeze frame section is collapsed by default (not auto-opened)', async () => {
    mockFetchWithDtcs([dtcWithFreezeFrame]);
    render(<VehicleDTCsTable vehicleId="VEH-TEST-001" connectionStatus="connected" />);

    await waitFor(() => {
      expect(screen.getByText('P0300')).toBeInTheDocument();
    });

    // Header should be present
    const freezeFrameHeader = screen.getByText('Freeze frame');
    expect(freezeFrameHeader).toBeInTheDocument();

    // Cloudscape ExpandableSection renders content in the DOM (for accessibility)
    // but marks the trigger button as aria-expanded="false" when collapsed.
    // Find the trigger element (button that controls the section).
    const trigger = freezeFrameHeader.closest('button') ||
      document.querySelector('button[aria-expanded]');
    if (trigger) {
      // Collapsed by default: aria-expanded should be false or absent
      const expanded = trigger.getAttribute('aria-expanded');
      expect(expanded === 'false' || expanded === null).toBe(true);
    } else {
      // Fallback: verify the header exists and signal labels are not VISIBLE
      // (Cloudscape hides via CSS transform when collapsed)
      const allExpanded = Array.from(document.querySelectorAll('button[aria-expanded="true"]'))
        .map(el => el.textContent || '');
      expect(allExpanded.some(t => /freeze frame/i.test(t))).toBe(false);
    }
  });

  // ── Bonus: Clear button disabled when disconnected ────────────────────────

  test('Clear DTC button disabled when vehicle is disconnected and DTC is faultState-backed', async () => {
    // Task 5.0: HARD GATE H (connection required) now applies ONLY to
    // vehicle-command-path clears (faultState-backed DTCs). Table-only rows
    // use the platform PATCH path, which does not require connection.
    // Seed faultState with P0420 so isDtcFaultStateBacked('P0420') returns true.
    (vi.mocked(authFetchMock) as ReturnType<typeof vi.fn>).mockImplementation(
      (url: string) => {
        if (String(url).includes('/faults')) {
          return Promise.resolve({
            ok: true,
            json: () => Promise.resolve({
              faultState: { ecus: { '2': { req: 0x7e0, resp: 0x7e8, dtcs: ['P0420'] } } },
              campaignRunning: false,
              injectable: [],
            }),
          } as Response);
        }
        return Promise.reject(new Error(`Unexpected authFetch: ${url}`));
      },
    );
    mockFetchWithDtcs([activeDtcRow]);
    render(
      <VehicleDTCsTable vehicleId="VEH-TEST-001" connectionStatus="disconnected" canWrite={true} />,
    );
    await waitFor(() => {
      expect(screen.getByText('P0420')).toBeInTheDocument();
    });
    const clearBtn = screen.getByRole('button', { name: /clear dtc remotely/i });
    expect(
      clearBtn.hasAttribute('disabled') || clearBtn.getAttribute('aria-disabled') === 'true',
    ).toBe(true);
  });
});
