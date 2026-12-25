// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Tests for CriticalEventsSection (spec 2026-12-08-critical-events-engine T4.5).
//
// describe name: "critical events" (brief requirement).
//
// Covers:
//   - Active (open) events listed with event name, opened time, and evidence summary
//   - Recent (last 30 days) events shown below
//   - Coverage per event with form in use and fallback reason
//   - per_wheel car: formInUse = per_wheel, state RUNNABLE
//   - car_wide car: formInUse = car_wide, per_wheel NOT_RECEIVED with observed reason
//   - No EVT_ code shown as a fault code (alert_code never rendered)
//   - 403 shows the no-access state
//   - Read-only: no Save, Edit, Delete, Create button
//
// Mutations (brief):
//   M1: panel shows alert_code as the event label   → caught by "event name is event_id not EVT_"
//   M2: panel drops the fallback reason              → caught by "car_wide observed reason"

import React from 'react';
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import CriticalEventsSection, { groupLowPressureAlerts, lowPressureWheel } from '../CriticalEventsSection';

// ── Mock the API client ───────────────────────────────────────────────────────

const mockGetVehicleCriticalEvents = vi.fn();

vi.mock('../../../../../api/criticalEventsClient', () => ({
  getVehicleCriticalEvents: (vehicleId: string) => mockGetVehicleCriticalEvents(vehicleId),
}));

// ── Fixtures ──────────────────────────────────────────────────────────────────

const NOW_MS = 1_700_000_000_000;
const OPENED_CAR_MS = NOW_MS - 5 * 60 * 1000; // 5 min ago
const RECENT_CAR_MS = NOW_MS - 2 * 24 * 60 * 60 * 1000; // 2 days ago

function makePerWheelCoverage() {
  return {
    vehicleId: 'VEH-TEST-PERWHEEL',
    episodeKey: 'COV#critical_event.tire_overheat',
    event_id: 'critical_event.tire_overheat',
    formInUse: 'per_wheel',
    forms: {
      per_wheel: { state: 'RUNNABLE', reason: null },
      car_wide: { state: 'RUNNABLE', reason: null },
    },
  };
}

function makeCarWideCoverage() {
  return {
    vehicleId: 'VEH-TEST-CARWIDE',
    episodeKey: 'COV#critical_event.tire_overheat',
    event_id: 'critical_event.tire_overheat',
    formInUse: 'car_wide',
    forms: {
      per_wheel: { state: 'NOT_RECEIVED', reason: 'per-wheel tire temperatures not received' },
      car_wide: { state: 'RUNNABLE', reason: null },
    },
  };
}

function makeResponse() {
  return {
    openEpisodes: [
      {
        vehicleId: 'VEH-TEST-PERWHEEL',
        episodeKey: 'EP#critical_event.tire_fast_leak#' + String(OPENED_CAR_MS),
        event_id: 'critical_event.tire_fast_leak',
        alert_code: 'EVT_TIRE_FAST_LEAK',
        status: 'OPEN',
        detectedAt: OPENED_CAR_MS + 500,
        openedAtCarMs: OPENED_CAR_MS,
        matchedLabel: 'FL',
        windows: [{ signalId: 196, delta: 7 }],
        confidence: 'rule',
      },
    ],
    recentEpisodes: [
      {
        vehicleId: 'VEH-TEST-PERWHEEL',
        episodeKey: 'EP#critical_event.tire_overheat#' + String(RECENT_CAR_MS),
        event_id: 'critical_event.tire_overheat',
        alert_code: 'EVT_TIRE_OVERHEAT',
        status: 'CLEARED',
        detectedAt: RECENT_CAR_MS + 1000,
        openedAtCarMs: RECENT_CAR_MS,
        matchedLabel: 'RL',
        windows: [{ signalId: 197, delta: 15 }],
        confidence: 'rule',
      },
    ],
    coverage: [makePerWheelCoverage(), makeCarWideCoverage()],
  };
}

// ── Setup / teardown ──────────────────────────────────────────────────────────

beforeEach(() => {
  (window as any).runtimeConfig = { apiEndpoint: 'https://cms.example.invalid/' };
  vi.useFakeTimers({ now: NOW_MS });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

// ── Tests ─────────────────────────────────────────────────────────────────────

describe('critical events', () => {
  it('shows loading state while fetch is in flight', () => {
    mockGetVehicleCriticalEvents.mockReturnValue(new Promise(() => {}));
    render(<CriticalEventsSection vehicleId="VEH-TEST-PERWHEEL" />);
    expect(screen.getByTestId('critical-events-loading')).toBeTruthy();
  });

  it('active open event: event name is event_id not alert_code (mutant M1)', async () => {
    // The event must be labelled "critical_event.tire_fast_leak", not "EVT_TIRE_FAST_LEAK".
    mockGetVehicleCriticalEvents.mockResolvedValue(makeResponse());
    render(<CriticalEventsSection vehicleId="VEH-TEST-PERWHEEL" />);
    await act(() => Promise.resolve());

    const openTable = screen.getByTestId('critical-events-open-table');
    expect(openTable.textContent).toContain('critical_event.tire_fast_leak');
    // alert_code must NEVER appear as an event label
    expect(openTable.textContent).not.toContain('EVT_TIRE_FAST_LEAK');
  });

  it('item shaped as CMS writes it (no event_id, alertCode) is labelled from episodeKey (prompt 104)', async () => {
    // DynamoEpisodeStore writes alertCode and no event_id; coverage items carry no event_id either.
    // Mutant: eventIdFromEpisode returns ep.event_id only → the label is empty → FAILS.
    const real = makeResponse();
    real.openEpisodes = real.openEpisodes.map(({ event_id: _e, alert_code: _a, ...rest }) =>
      ({ ...rest, alertCode: 'EVT_TIRE_FAST_LEAK' })) as unknown as typeof real.openEpisodes;
    real.coverage = real.coverage.map(({ event_id: _e, ...rest }) => rest) as unknown as typeof real.coverage;
    mockGetVehicleCriticalEvents.mockResolvedValue(real);
    render(<CriticalEventsSection vehicleId="VEH-TEST-PERWHEEL" />);
    await act(() => Promise.resolve());

    const openTable = screen.getByTestId('critical-events-open-table');
    expect(openTable.textContent).toContain('critical_event.tire_fast_leak');
    expect(openTable.textContent).not.toContain('EVT_TIRE_FAST_LEAK');
    expect(screen.getAllByText(/critical_event\.tire_overheat/).length).toBeGreaterThan(0);
  });

  it('active open event: shows opened car time', async () => {
    mockGetVehicleCriticalEvents.mockResolvedValue(makeResponse());
    render(<CriticalEventsSection vehicleId="VEH-TEST-PERWHEEL" />);
    await act(() => Promise.resolve());

    // openedAtCarMs is rendered; the cell is not empty (not "—")
    const openTable = screen.getByTestId('critical-events-open-table');
    // The table has an opened-time column; the cell content includes a year (locale date)
    expect(openTable.textContent).toMatch(/\d{4}/);
  });

  it('active open event: shows evidence summary', async () => {
    mockGetVehicleCriticalEvents.mockResolvedValue(makeResponse());
    render(<CriticalEventsSection vehicleId="VEH-TEST-PERWHEEL" />);
    await act(() => Promise.resolve());

    const openTable = screen.getByTestId('critical-events-open-table');
    // matchedLabel FL and 1 window
    expect(openTable.textContent).toContain('FL');
    expect(openTable.textContent).toContain('window');
  });

  it('recent events shown below open events', async () => {
    mockGetVehicleCriticalEvents.mockResolvedValue(makeResponse());
    render(<CriticalEventsSection vehicleId="VEH-TEST-PERWHEEL" />);
    await act(() => Promise.resolve());

    const recentTable = screen.getByTestId('critical-events-recent-table');
    expect(recentTable.textContent).toContain('critical_event.tire_overheat');
    // alert_code never shown
    expect(recentTable.textContent).not.toContain('EVT_TIRE_OVERHEAT');
  });

  it('coverage: per_wheel car shows per_wheel as form in use', async () => {
    mockGetVehicleCriticalEvents.mockResolvedValue(makeResponse());
    render(<CriticalEventsSection vehicleId="VEH-TEST-PERWHEEL" />);
    await act(() => Promise.resolve());

    const coverageTable = screen.getByTestId('critical-events-coverage-table');
    expect(coverageTable.textContent).toContain('per_wheel');
  });

  it('coverage: car_wide car shows car_wide as form in use with NOT_RECEIVED observed reason (mutant M2)', async () => {
    // Mutant: if the reason column is dropped, this test fails.
    mockGetVehicleCriticalEvents.mockResolvedValue(makeResponse());
    render(<CriticalEventsSection vehicleId="VEH-TEST-PERWHEEL" />);
    await act(() => Promise.resolve());

    const coverageTable = screen.getByTestId('critical-events-coverage-table');
    // car_wide in use
    expect(coverageTable.textContent).toContain('car_wide');
    // fallback reason from NOT_RECEIVED per_wheel form
    expect(coverageTable.textContent).toContain('per-wheel tire temperatures not received');
  });

  it('403 shows no-access state, not an error alert', async () => {
    const err = Object.assign(new Error('403'), { status: 403 });
    mockGetVehicleCriticalEvents.mockRejectedValue(err);
    render(<CriticalEventsSection vehicleId="VEH-TEST-PERWHEEL" />);
    await act(() => Promise.resolve());

    expect(screen.getByTestId('critical-events-no-access')).toBeTruthy();
    // Should NOT show the generic error alert
    expect(screen.queryByTestId('critical-events-error')).toBeNull();
  });

  it('renders no Save, Edit, Delete, or Create button (read-only)', async () => {
    mockGetVehicleCriticalEvents.mockResolvedValue(makeResponse());
    render(<CriticalEventsSection vehicleId="VEH-TEST-PERWHEEL" />);
    await act(() => Promise.resolve());

    const buttons = screen.queryAllByRole('button');
    const forbidden = ['save', 'edit', 'delete', 'create'];
    for (const btn of buttons) {
      const label = (btn.textContent ?? '').toLowerCase();
      for (const word of forbidden) {
        expect(label).not.toContain(word);
      }
    }
  });
});

// ── Stage 2 D4: P2 low-pressure alert grouped under the open tire episode ──────
// Mutant M3 (grouping ignores the wheel) → caught by "other wheel not grouped".

function groupedEpisode(status: 'OPEN' | 'CLEARED', wheel: string) {
  return {
    vehicleId: 'VEH-TEST-PERWHEEL',
    episodeKey: 'EP#critical_event.tire_fast_leak#' + String(OPENED_CAR_MS),
    alertCode: 'EVT_TIRE_FAST_LEAK',
    status,
    detectedAt: OPENED_CAR_MS + 500,
    openedAtCarMs: OPENED_CAR_MS,
    form: 'per_wheel',
    matchedLabel: wheel,
    windows: [],
    confidence: 'rule',
    alertGroup: `tire:${wheel}`,
  };
}

// The maintenance-alerts row EventCatalogEvaluator writes for the P2 rule (< 25 PSI).
function lowPressureAlert(alertId: string, triggerField: string) {
  return {
    alertId,
    vehicleId: 'VEH-TEST-PERWHEEL',
    alertType: 'maintenance.tire_pressure',
    severity: 'HIGH',
    description: 'Tire pressure below safe level',
    status: 'ACTIVE',
    triggerField,
    triggerCondition: `${triggerField} < 25.0`,
  };
}

function responseWith(ep: ReturnType<typeof groupedEpisode>) {
  return {
    openEpisodes: ep.status === 'OPEN' ? [ep] : [],
    recentEpisodes: ep.status === 'OPEN' ? [] : [ep],
    coverage: [],
  };
}

describe('critical events alert groups (stage 2 D4)', () => {
  it('P2 low-pressure alert on the same wheel is a member line under the OPEN episode', async () => {
    mockGetVehicleCriticalEvents.mockResolvedValue(responseWith(groupedEpisode('OPEN', 'FL')));
    render(
      <CriticalEventsSection
        vehicleId="VEH-TEST-PERWHEEL"
        maintenanceAlerts={[lowPressureAlert('A-FL', 'tire_pressure_fl')]}
      />,
    );
    await act(() => Promise.resolve());

    const openTable = screen.getByTestId('critical-events-open-table');
    const member = screen.getByTestId('critical-events-group-member-A-FL');
    expect(openTable.contains(member)).toBe(true);
    expect(member.textContent).toContain('Tire pressure below safe level');
  });

  it('P2 alert is not grouped once the episode is CLEARED', async () => {
    mockGetVehicleCriticalEvents.mockResolvedValue(responseWith(groupedEpisode('CLEARED', 'FL')));
    render(
      <CriticalEventsSection
        vehicleId="VEH-TEST-PERWHEEL"
        maintenanceAlerts={[lowPressureAlert('A-FL', 'tire_pressure_fl')]}
      />,
    );
    await act(() => Promise.resolve());

    expect(screen.queryByTestId('critical-events-group-member-A-FL')).toBeNull();
    const { members, ungrouped } = groupLowPressureAlerts(
      [groupedEpisode('CLEARED', 'FL')],
      [lowPressureAlert('A-FL', 'tire_pressure_fl')] as never,
    );
    expect(members.size).toBe(0);
    expect(ungrouped.map((a) => a.alertId)).toEqual(['A-FL']);
  });

  it('P2 alert on another wheel is not grouped (mutant M3)', async () => {
    mockGetVehicleCriticalEvents.mockResolvedValue(responseWith(groupedEpisode('OPEN', 'FL')));
    render(
      <CriticalEventsSection
        vehicleId="VEH-TEST-PERWHEEL"
        maintenanceAlerts={[
          lowPressureAlert('A-RR', 'tire_pressure_rr'),
          lowPressureAlert('A-FL', 'tiresFLPressure'),
        ]}
      />,
    );
    await act(() => Promise.resolve());

    expect(screen.queryByTestId('critical-events-group-member-A-RR')).toBeNull();
    expect(screen.getByTestId('critical-events-group-member-A-FL')).toBeTruthy();
  });

  it('a P2 alert whose wheel cannot be read is never grouped', () => {
    const { members, ungrouped } = groupLowPressureAlerts(
      [groupedEpisode('OPEN', 'FL')],
      [lowPressureAlert('A-X', 'unknown')] as never,
    );
    expect(members.size).toBe(0);
    expect(ungrouped.map((a) => a.alertId)).toEqual(['A-X']);
  });

  it('reads the wheel from every field shape the P2 rule watches', () => {
    expect(lowPressureWheel(lowPressureAlert('a', 'tire_pressure_rl') as never)).toBe('RL');
    expect(lowPressureWheel(lowPressureAlert('b', 'tire_fr') as never)).toBe('FR');
    expect(lowPressureWheel(lowPressureAlert('c', 'tiresRRPressure') as never)).toBe('RR');
    expect(
      lowPressureWheel(lowPressureAlert('d', 'Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure') as never),
    ).toBe('FL');
  });
});
