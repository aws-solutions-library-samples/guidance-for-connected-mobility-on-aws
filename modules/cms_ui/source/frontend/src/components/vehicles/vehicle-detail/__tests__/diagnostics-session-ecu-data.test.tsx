// SPDX-License-Identifier: Apache-2.0

/**
 * Vehicle diagnostics — session ECU data from stored scan rows.
 *
 * Tests that VehicleDiagnosticsPanel shows ECU data (cards, DTC details, and
 * freeze-frame values) when the opened session's own stored scan rows hold the
 * data, not only when the scan was run during the current page session.
 *
 * Live-shaped row fixture: no session_id; commandType read_dtcs; components ['*'];
 * status SUCCEEDED; response.components.ECU_BRAKE.dtcs[0] = C0035 with freeze_frame
 * {vehicleSpeed: {value: 62, unit: 'km/h'}, wheelSpeedFrontLeft: {value: 0, unit: 'km/h'},
 * coolantTemp: {value: 85, unit: 'degC'}}.
 *
 * Tests cover:
 *   SECU-1  Unsessioned group: ECU data appears from stored scan row.
 *   SECU-2  Non-current sessioned scan: ECU data appears from stored row.
 *   SECU-3  ECU label resolved (not raw key) in card header.
 *   SECU-4  Freeze-frame values appear below DTC code.
 *   SECU-5  A full scan beats a newer single-ECU read.
 *   SECU-6  An older full scan is shown, with its time, when the newest was offloaded.
 *   SECU-7  A partial scan says some ECUs didn't answer.
 *   SECU-8  The newest of two full scans wins, in either row order (review c3 W1).
 *
 * MUTANT records (each must fail before the fix is applied; verified and
 * restored before commit):
 *   MUTANT-1 (SECU-1/SECU-2): reverted VehicleDiagnosticsPanel to
 *     `isCurrent ? ecuCards : undefined` → ecu-cards absent for older sessions
 *     → SECU-1 and SECU-2 fail ✓
 *   MUTANT-2 (SECU-4): commented out freeze-frame value rendering block in
 *     SessionDetailView → freeze-frame-value testid absent → SECU-4 fails ✓
 *   MUTANT-3 (SECU-4): replaced formatFreezeFrameUnit to return unit unchanged
 *     → "degC" in output instead of "°C" → degC unit test in SessionDetailView
 *     (SDV-ECU-4) fails ✓
 *   MUTANT-4 (SECU-3): replaced resolveEcuLabel(item.id) → item.id in
 *     SessionDetailView card header → 'Brake' absent / 'ECU_BRAKE' present → SECU-3 fails ✓
 */

import React from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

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
  getSimulationApiUrl: (p: string) => `http://localhost/api/simulation${p}`,
  getSimulationApiBase: () => 'http://localhost',
  getSimulationMode: () => 'local',
  isCloudSimAvailable: () => false,
  setSimulationMode: () => {},
}));

vi.mock('@/utils/authFetch', () => ({
  authFetch: vi.fn(),
}));

import VehicleDiagnosticsPanel from '@/components/vehicles/vehicle-detail/VehicleDiagnosticsPanel';
import type { SessionCommandEntry, CatalogEntry } from '@/components/vehicles/vehicle-detail/VehicleDiagnosticsPanel';
import { UNSESSIONED_SESSION_ID } from '@/utils/diagnosticSessions';

// ── Live-shaped scan fixture ──────────────────────────────────────────────────
//
// Mirrors the shape a real API row carries after the fix for the snake_case keys
// (issue 2026-09-25-diagnostics-ia-uat-defects).  No session_id → unsessioned
// group.  `issuedAt` is the API's field for the submission timestamp.

const LIVE_SCAN_ROW_UNSESSIONED: SessionCommandEntry & Record<string, unknown> = {
  commandId: 'scan-dl1-001',
  commandType: 'read_dtcs',
  components: ['*'],
  status: 'SUCCEEDED',
  response: {
    components: {
      ECU_BRAKE: {
        dtcs: [
          {
            code: 'C0035',
            freeze_frame: {
              vehicleSpeed: { value: 62, unit: 'km/h', timestamp: '2026-11-11T16:15:05Z' },
              wheelSpeedFrontLeft: { value: 0, unit: 'km/h', timestamp: '2026-11-11T16:15:05Z' },
              coolantTemp: { value: 85, unit: 'degC', timestamp: '2026-11-11T16:15:05Z' },
            },
          },
        ],
      },
    },
  },
  respondedAt: '2026-11-11T16:15:05Z',
  issuedAt: '2026-11-11T16:15:00Z',
  // No session_id / sessionId → unsessioned group.
};

const PRIOR_SESSION_ID = 'prior-session-dl1-brake';

const LIVE_SCAN_ROW_PRIOR: SessionCommandEntry & Record<string, unknown> = {
  ...LIVE_SCAN_ROW_UNSESSIONED,
  commandId: 'scan-dl1-002',
  session_id: PRIOR_SESSION_ID,
  sessionId: PRIOR_SESSION_ID,
};

const CATALOG: CatalogEntry[] = [
  {
    dtc_code: 'C0035',
    description: 'Left front wheel speed sensor',
    category: 'chassis',
    severity: 2,
  },
];

// ── Setup / teardown ──────────────────────────────────────────────────────────

beforeEach(() => {
  vi.useFakeTimers();
});

// The sessions table opens on "Recent" (the last 7 days, 8a6cc1b48), and these
// fixtures are dated 2026-11-11, so from 2026-11-18 every test here lost its
// session row (issues/2026-12-15-cms-frontend-vitest-41-failing). Each test fakes
// Date only, pinned to the fixtures' day; timers stay real for the async renders.
const FIXTURE_NOW = new Date('2026-11-11T18:00:00Z');
function useRealTimersWithFixtureDate() {
  vi.useRealTimers();
  vi.useFakeTimers({ toFake: ['Date'], now: FIXTURE_NOW });
}

afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
});

// ── SECU-1: Unsessioned group shows ECU data from stored scan row ─────────────
//
// MUTANT TARGET: reverting VehicleDiagnosticsPanel to
//   `isCurrent ? ecuCards : undefined`
// makes effectiveEcuCards undefined for the unsessioned group.
// The ecu-cards element is then absent, and this test fails.

describe('SECU-1 — unsessioned group shows ECU data from stored scan row', () => {
  it('opens the unsessioned session detail and finds the ECU cards', async () => {
    useRealTimersWithFixtureDate();
    render(
      <VehicleDiagnosticsPanel
        vehicleId="MRDN0000000000015"
        connectionStatus="connected"
        catalog={CATALOG}
        priorSessionCommands={[LIVE_SCAN_ROW_UNSESSIONED as SessionCommandEntry]}
      />,
    );
    await act(async () => {});

    const openBtn = screen.getByTestId(`session-view-button-${UNSESSIONED_SESSION_ID}`);
    await act(async () => { fireEvent.click(openBtn); });

    // ECU cards must be present in the DOM (ExpandableSection renders children
    // into DOM even when collapsed — DX8/F22 Decision 1).
    expect(screen.getByTestId('ecu-cards')).toBeTruthy();
  });

  it('the unsessioned session ECU card carries the DTC count', async () => {
    useRealTimersWithFixtureDate();
    render(
      <VehicleDiagnosticsPanel
        vehicleId="MRDN0000000000015"
        connectionStatus="connected"
        priorSessionCommands={[LIVE_SCAN_ROW_UNSESSIONED as SessionCommandEntry]}
      />,
    );
    await act(async () => {});

    const openBtn = screen.getByTestId(`session-view-button-${UNSESSIONED_SESSION_ID}`);
    await act(async () => { fireEvent.click(openBtn); });

    const cards = screen.getByTestId('ecu-cards');
    // ECU_BRAKE has 1 DTC.
    expect(cards.textContent).toContain('1 DTC');
  });

  it('the unsessioned session detail does NOT show "No ECU data"', async () => {
    useRealTimersWithFixtureDate();
    render(
      <VehicleDiagnosticsPanel
        vehicleId="MRDN0000000000015"
        connectionStatus="connected"
        priorSessionCommands={[LIVE_SCAN_ROW_UNSESSIONED as SessionCommandEntry]}
      />,
    );
    await act(async () => {});

    const openBtn = screen.getByTestId(`session-view-button-${UNSESSIONED_SESSION_ID}`);
    await act(async () => { fireEvent.click(openBtn); });

    expect(screen.queryByTestId('ecu-section-empty')).toBeNull();
  });
});

// ── SECU-2: Non-current sessioned scan shows ECU data from stored row ─────────
//
// Same MUTANT TARGET as SECU-1.

describe('SECU-2 — non-current sessioned scan shows ECU data from stored row', () => {
  it('opens the prior session detail and finds the ECU cards', async () => {
    useRealTimersWithFixtureDate();
    render(
      <VehicleDiagnosticsPanel
        vehicleId="MRDN0000000000015"
        connectionStatus="connected"
        catalog={CATALOG}
        priorSessionCommands={[LIVE_SCAN_ROW_PRIOR as SessionCommandEntry]}
      />,
    );
    await act(async () => {});

    const openBtn = screen.getByTestId(`session-view-button-${PRIOR_SESSION_ID}`);
    await act(async () => { fireEvent.click(openBtn); });

    expect(screen.getByTestId('ecu-cards')).toBeTruthy();
  });

  it('the prior session detail does NOT show "No ECU data"', async () => {
    useRealTimersWithFixtureDate();
    render(
      <VehicleDiagnosticsPanel
        vehicleId="MRDN0000000000015"
        connectionStatus="connected"
        priorSessionCommands={[LIVE_SCAN_ROW_PRIOR as SessionCommandEntry]}
      />,
    );
    await act(async () => {});

    const openBtn = screen.getByTestId(`session-view-button-${PRIOR_SESSION_ID}`);
    await act(async () => { fireEvent.click(openBtn); });

    expect(screen.queryByTestId('ecu-section-empty')).toBeNull();
  });
});

// ── SECU-3: ECU label resolved in card header ────────────────────────────────

describe('SECU-3 — ECU label resolved (not raw key) in card header', () => {
  it('the card header shows the ECU name "Brake", not the raw key', async () => {
    // ECU_BRAKE has label 'Brake' in ECU_OPTIONS (ecu_names.ts); it read
    // 'Brake (ECU_BRAKE)' before issue 2026-11-12-fleet-console-raw-labels.
    // MUTANT TARGET: replacing resolveEcuLabel(item.id) → item.id, or restoring the
    // '(ECU_BRAKE)' suffix, puts 'ECU_BRAKE' in the card → this test fails.
    useRealTimersWithFixtureDate();
    render(
      <VehicleDiagnosticsPanel
        vehicleId="MRDN0000000000015"
        connectionStatus="connected"
        priorSessionCommands={[LIVE_SCAN_ROW_UNSESSIONED as SessionCommandEntry]}
      />,
    );
    await act(async () => {});

    const openBtn = screen.getByTestId(`session-view-button-${UNSESSIONED_SESSION_ID}`);
    await act(async () => { fireEvent.click(openBtn); });

    const cards = screen.getByTestId('ecu-cards');
    // The resolved label for ECU_BRAKE is 'Brake': the name only, no key.
    expect(cards.textContent).toContain('Brake');
    expect(cards.textContent).not.toContain('ECU_BRAKE');
  });
});

// ── SECU-4: Freeze-frame values appear below DTC code ────────────────────────
//
// MUTANT TARGET: commenting out the freeze-frame value rendering block causes
// freeze-frame-value testids to be absent, failing this test.

describe('SECU-4 — freeze-frame values appear below DTC code in session detail', () => {
  it('shows vehicle speed freeze-frame value for the unsessioned group', async () => {
    useRealTimersWithFixtureDate();
    render(
      <VehicleDiagnosticsPanel
        vehicleId="MRDN0000000000015"
        connectionStatus="connected"
        priorSessionCommands={[LIVE_SCAN_ROW_UNSESSIONED as SessionCommandEntry]}
      />,
    );
    await act(async () => {});

    const openBtn = screen.getByTestId(`session-view-button-${UNSESSIONED_SESSION_ID}`);
    await act(async () => { fireEvent.click(openBtn); });

    const speedEl = screen.getByTestId('freeze-frame-value-ECU_BRAKE-C0035-vehicleSpeed');
    expect(speedEl.textContent).toBe('Vehicle speed: 38.5 mph');
  });

  it('shows coolant temperature with °C (not degC) for the prior session', async () => {
    // MUTANT TARGET for degC→°C: reverting formatFreezeFrameUnit to return unit
    // unchanged causes "degC" to appear instead of "°C" → this test fails.
    useRealTimersWithFixtureDate();
    render(
      <VehicleDiagnosticsPanel
        vehicleId="MRDN0000000000015"
        connectionStatus="connected"
        priorSessionCommands={[LIVE_SCAN_ROW_PRIOR as SessionCommandEntry]}
      />,
    );
    await act(async () => {});

    const openBtn = screen.getByTestId(`session-view-button-${PRIOR_SESSION_ID}`);
    await act(async () => { fireEvent.click(openBtn); });

    const tempEl = screen.getByTestId('freeze-frame-value-ECU_BRAKE-C0035-coolantTemp');
    expect(tempEl.textContent).toContain('°C');
    expect(tempEl.textContent).not.toContain('degC');
  });
});

// ── SECU-5: Full scan preferred over newer single-ECU read (W1) ──────────────
//
// MUTANT TARGET: removing the isFullScanRequest preference (reverting to any
// read_dtcs with results) causes the full scan's C0035 to be replaced by the
// single-ECU row's ECU_BODY → the C0035 testid is missing → SECU-5 fails.

/** Full scan row (components ['*']) with C0035 and a freeze frame. */
const FULL_SCAN_ROW: SessionCommandEntry & Record<string, unknown> = {
  ...LIVE_SCAN_ROW_UNSESSIONED,
  commandId: 'scan-full-001',
  respondedAt: '2026-11-11T16:00:00Z',
};

/** Newer single-ECU read_dtcs row for ECU_BODY only — no faults. */
const SINGLE_ECU_ROW_NEWER: SessionCommandEntry & Record<string, unknown> = {
  commandId: 'scan-single-001',
  commandType: 'read_dtcs',
  components: ['ECU_BODY'],
  status: 'SUCCEEDED',
  response: {
    components: {
      ECU_BODY: { dtcs: [] },
    },
  },
  respondedAt: '2026-11-11T16:30:00Z',  // newer than FULL_SCAN_ROW
  issuedAt:    '2026-11-11T16:29:55Z',
  // No session_id → unsessioned group
};

describe('SECU-5 — full scan preferred over newer single-ECU read (W1)', () => {
  it('shows C0035 from the full scan even when a newer single-ECU row exists', async () => {
    // Arrange: provide both rows; single-ECU is newer but covers only ECU_BODY.
    // The full scan carried C0035 on ECU_BRAKE and must still be shown.
    // MUTANT: drop isFullScanRequest preference → storedScanSummary picks the
    // newer SINGLE_ECU_ROW_NEWER → only the ECU_BODY card renders →
    // freeze-frame-value-ECU_BRAKE-C0035-vehicleSpeed absent → test fails ✓
    useRealTimersWithFixtureDate();
    render(
      <VehicleDiagnosticsPanel
        vehicleId="MRDN0000000000015"
        connectionStatus="connected"
        catalog={CATALOG}
        priorSessionCommands={[
          FULL_SCAN_ROW as SessionCommandEntry,
          SINGLE_ECU_ROW_NEWER as SessionCommandEntry,
        ]}
      />,
    );
    await act(async () => {});

    const openBtn = screen.getByTestId(`session-view-button-${UNSESSIONED_SESSION_ID}`);
    await act(async () => { fireEvent.click(openBtn); });

    // The full scan's C0035 on ECU_BRAKE must be visible.
    const speedEl = screen.getByTestId('freeze-frame-value-ECU_BRAKE-C0035-vehicleSpeed');
    expect(speedEl.textContent).toBe('Vehicle speed: 38.5 mph');
  });
});

// ── Review c2 W1: the scan time, when the newest full scan was offloaded ──────
// Mutants: drop the scan-read-at block (SessionDetailView) or the scanReadAt prop
// (panel) -> SECU-6 fails; drop scanPartial -> SECU-7 fails.

/** Newer full scan whose result was offloaded: no per-ECU results on the row. */
const OFFLOADED_FULL_SCAN_NEWER: SessionCommandEntry & Record<string, unknown> = {
  commandId: 'scan-offloaded-001',
  commandType: 'read_dtcs',
  components: ['*'],
  status: 'SUCCEEDED',
  s3Key: 'sovd/MRDN0000000000015/scan-offloaded-001.json',
  response: { storage_uri: 's3://example-bucket/sovd/scan-offloaded-001.json' },
  respondedAt: '2026-11-11T17:00:00Z',
  issuedAt: '2026-11-11T16:59:55Z',
};

describe('SECU-6 — an older full scan is shown with the time it was read', () => {
  it('shows C0035 and the older scan time when the newest full scan was offloaded', async () => {
    useRealTimersWithFixtureDate();
    render(
      <VehicleDiagnosticsPanel
        vehicleId="MRDN0000000000015"
        connectionStatus="connected"
        catalog={CATALOG}
        priorSessionCommands={[
          FULL_SCAN_ROW as SessionCommandEntry,
          OFFLOADED_FULL_SCAN_NEWER as SessionCommandEntry,
        ]}
      />,
    );
    await act(async () => {});
    await act(async () => {
      fireEvent.click(screen.getByTestId(`session-view-button-${UNSESSIONED_SESSION_ID}`));
    });
    expect(screen.getByTestId('freeze-frame-value-ECU_BRAKE-C0035-vehicleSpeed').textContent)
      .toBe('Vehicle speed: 38.5 mph');
    expect(screen.getByTestId('scan-read-at').textContent)
      .toBe(`Scan read ${new Date('2026-11-11T16:00:00Z').toLocaleString()}`);
  });
});

describe('SECU-7 — a partial scan says some ECUs did not answer', () => {
  it('adds the partial note to the scan time', async () => {
    useRealTimersWithFixtureDate();
    const partial = { ...FULL_SCAN_ROW, commandId: 'scan-partial-001', status: 'PARTIAL' };
    render(
      <VehicleDiagnosticsPanel
        vehicleId="MRDN0000000000015"
        connectionStatus="connected"
        priorSessionCommands={[partial as SessionCommandEntry]}
      />,
    );
    await act(async () => {});
    await act(async () => {
      fireEvent.click(screen.getByTestId(`session-view-button-${UNSESSIONED_SESSION_ID}`));
    });
    expect(screen.getByTestId('scan-read-at').textContent)
      .toContain("some ECUs didn't answer, so a fault code can be missing");
  });
});

// ── Review c3 W1: the newest of two full scans wins ───────────────────────────
// Mutants: `>` -> `<` (oldest wins), no date compare (first row wins) -> the
// [older, newer] order fails; "last row wins" -> the [newer, older] order fails.

const FULL_SCAN_NEWER_C0040: SessionCommandEntry & Record<string, unknown> = {
  ...LIVE_SCAN_ROW_UNSESSIONED,
  commandId: 'scan-full-newer-c0040',
  response: {
    components: {
      ECU_BRAKE: {
        dtcs: [{
          code: 'C0040',
          freeze_frame: { vehicleSpeed: { value: 40, unit: 'km/h', timestamp: '2026-11-11T17:30:00Z' } },
        }],
      },
    },
  },
  respondedAt: '2026-11-11T17:30:00Z',
  issuedAt: '2026-11-11T17:29:55Z',
};

describe('SECU-8 — the newest of two full scans wins', () => {
  const orders: Array<[string, Array<SessionCommandEntry & Record<string, unknown>>]> = [
    ['older first', [FULL_SCAN_ROW, FULL_SCAN_NEWER_C0040]],
    ['newer first', [FULL_SCAN_NEWER_C0040, FULL_SCAN_ROW]],
  ];
  for (const [name, rows] of orders) {
    it(`shows only the newer scan's code (${name})`, async () => {
      useRealTimersWithFixtureDate();
      render(
        <VehicleDiagnosticsPanel
          vehicleId="MRDN0000000000015"
          connectionStatus="connected"
          priorSessionCommands={rows as SessionCommandEntry[]}
        />,
      );
      await act(async () => {});
      await act(async () => {
        fireEvent.click(screen.getByTestId(`session-view-button-${UNSESSIONED_SESSION_ID}`));
      });
      expect(screen.getByTestId('dtc-detail-ECU_BRAKE-C0040')).toBeTruthy();
      expect(screen.queryByTestId('dtc-detail-ECU_BRAKE-C0035')).toBeNull();
      expect(screen.getByTestId('scan-read-at').textContent)
        .toBe(`Scan read ${new Date('2026-11-11T17:30:00Z').toLocaleString()}`);
    });
  }
});
