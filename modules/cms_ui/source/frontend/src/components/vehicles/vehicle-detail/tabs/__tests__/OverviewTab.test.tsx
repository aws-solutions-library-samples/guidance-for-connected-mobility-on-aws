// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia D3/D4 / Task 4.3: the Overview tab.
// Group 5 (Task 5.3.alt) adds the AVX findings section and its own test files.

import React from 'react';
import { render, screen } from '@testing-library/react';
import type { VehicleMetadata } from '../../vehicleDetailTypes';
import type { VehicleStatus } from '../../vehicleStatus';
import type { VehicleCapabilities } from '../../vehicleCapabilities';
import { deriveVehicleStatus } from '../../vehicleStatus';
import fixture from '../../../__fixtures__/vehicle-contract-5.1.json';

const captured: Record<string, any> = {};
vi.mock('@/components/vehicles/vehicle-detail/VehicleHealthScoreWidget', () => ({
  default: (p: any) => {
    captured.health = p;
    return <div data-testid="health" />;
  },
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleFinancialWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/TirePressureWidget', () => ({
  default: (p: any) => {
    captured.tirePressure = p;
    return <div data-testid="tire-widget" />;
  },
}));
vi.mock('@/components/vehicles/trip-detail/TripMap', () => ({ TripMap: () => <div data-testid="map" /> }));

import OverviewTab, { type OverviewTabProps } from '../OverviewTab';

const status: VehicleStatus = { connectionStatus: 'connected', lastSeenMs: 1, source: 'lastSeenAt', liveState: 'live' };

function props(extra: Partial<OverviewTabProps> = {}): OverviewTabProps {
  return {
    vehicleId: 'V-1',
    // C3: service counts come from values.service, not maintenanceAlerts.
    // Provide values.service so the "1 completed" KPI assertion still holds.
    vehicle: {
      vin: 'VIN-1', fuelType: 'bev', fuelLevel: 80, odometer: 1200,
      values: { service: { open: 1, completed: 1, openAsOf: null } },
    } as unknown as VehicleMetadata,
    isOEM1: false,
    status,
    trips: [],
    tripsTotal: 7,
    safetyEvents: [],
    maintenanceAlerts: [
      { alertId: 'a', vehicleId: 'V-1', alertType: 'X', severity: 'LOW', description: '' },
      { alertId: 'b', vehicleId: 'V-1', alertType: 'Y', severity: 'LOW', description: '', status: 'COMPLETED' },
    ],
    hasMoreMaintenanceAlerts: false,
    recalls: { known: false },
    latestTelemetry: null,
    lastTripDetails: null,
    loadingLastTrip: false,
    ...extra,
  };
}

test('KPI tiles read the props they are given', () => {
  render(<OverviewTab {...props()} />);
  expect(screen.getByText('Battery')).toBeInTheDocument(); // BEV label
  expect(screen.getByText('7')).toBeInTheDocument();
  expect(screen.getByText('1 completed')).toBeInTheDocument();
});

test('the Health Score widget gets the page status object itself', () => {
  render(<OverviewTab {...props()} />);
  expect(captured.health.status).toBe(status);
});

test('Active Recalls: unknown is "—", a read feed is a count with its check time', () => {
  const { unmount } = render(<OverviewTab {...props()} />);
  expect(screen.getByTestId('kpi-active-recalls').textContent).toBe('—');
  unmount();

  render(<OverviewTab {...props({ recalls: { known: true, openCount: 0, checkedAt: '2026-09-30T14:22:03Z' } })} />);
  expect(screen.getByTestId('kpi-active-recalls').textContent).toBe('0');
  expect(screen.getByTestId('kpi-active-recalls-sub').textContent).toContain('Checked');
});

test('the 17-field information grid is not on Overview (it moved to Details)', () => {
  render(<OverviewTab {...props()} />);
  expect(screen.queryByText('Vehicle Information')).toBeNull();
  expect(screen.queryByText('License Plate')).toBeNull();
});

// ── Tire Pressure capability-aware rendering ────────────────────────────────

/** Minimal VehicleCapabilities shape for these tests. */
function caps(showsLiveValues: boolean): VehicleCapabilities {
  const ENABLED = { enabled: true, reason: null };
  return {
    fleetKind: 'rental',
    liveState: showsLiveValues ? 'live' : 'history-only',
    canWrite: true,
    showsLiveValues,
    liveActionsReason: showsLiveValues ? null : "This vehicle isn't sending live data.",
    showMoveHistory: showsLiveValues,
    remoteCommands: ENABLED,
    liveDiagnostics: ENABLED,
    scheduleService: ENABLED,
    moveFleet: ENABLED,
    unenroll: ENABLED,
    // Start/Stop agent is the page header's, not this tab's; it doesn't read these two.
    offersAgent: false,
    agent: { action: 'start', enabled: false, reason: 'not offered' },
  };
}

const TELE_WITH_PRESSURE = {
  tire_pressure_fl: 32.1,
  tire_pressure_fr: 31.8,
  tire_pressure_rl: 31.5,
  tire_pressure_rr: 31.2,
  timestamp: 1730000000, // 2024-10-27
};

const STATUS_LIVE: VehicleStatus = { connectionStatus: 'connected', lastSeenMs: Date.now(), source: 'lastSeenAt', liveState: 'live' };
const STATUS_HIST: VehicleStatus = { connectionStatus: 'disconnected', lastSeenMs: null, source: null, liveState: 'history-only' };

test('Tire Pressure live: widget rendered, no last-known caption', () => {
  render(<OverviewTab {...props({
    capabilities: caps(true),
    status: STATUS_LIVE,
    latestTelemetry: TELE_WITH_PRESSURE as any,
  })} />);
  expect(screen.getByTestId('tire-widget')).toBeInTheDocument();
  expect(screen.queryByTestId('tire-last-known-caption')).toBeNull();
  // W3: live car passes the telemetry timestamp as lastUpdated; R4 deletes the field
  expect(captured.tirePressure.lastUpdated).toBe(new Date(1730000000 * 1000).toISOString());
  // W4: live car passes no description override (header reads "Current tire pressure readings")
  expect(captured.tirePressure.description).toBeUndefined();
});

test('Tire Pressure history-only with dated reading: last-known caption shows the telemetry date', () => {
  render(<OverviewTab {...props({
    capabilities: caps(false),
    status: STATUS_HIST,
    latestTelemetry: TELE_WITH_PRESSURE as any,
  })} />);
  expect(screen.getByTestId('tire-widget')).toBeInTheDocument();
  const caption = screen.getByTestId('tire-last-known-caption');
  // C1: assert the exact caption string; R1 replaces epochToDate(timestamp) with new Date()
  expect(caption.textContent).toBe(`Last known reading · ${new Date(1730000000 * 1000).toLocaleDateString()}`);
  // W3: history-only car has no lastUpdated (values may be stale)
  expect(captured.tirePressure.lastUpdated).toBeUndefined();
  // W4: history-only car gets the "Last known" description on the widget header
  expect(captured.tirePressure.description).toBe('Last known tire pressure readings');
});

test('Tire Pressure row-only reading (no telemetry timestamp): last-known caption says date not recorded', () => {
  render(<OverviewTab {...props({
    capabilities: caps(false),
    status: STATUS_HIST,
    vehicle: { vin: 'VIN-1', fuelType: 'bev', fuelLevel: 80, tire_pressure_fl: 32 } as any,
    latestTelemetry: null,
  })} />);
  expect(screen.getByTestId('tire-widget')).toBeInTheDocument();
  const caption = screen.getByTestId('tire-last-known-caption');
  expect(caption.textContent).toBe('Last known reading · date not recorded');
});

test('Tire Pressure no reading at all: panel absent, no "No tire pressure data available" box', () => {
  // vehicle has no tire_pressure_* and latestTelemetry is null
  render(<OverviewTab {...props({
    capabilities: caps(false),
    status: STATUS_HIST,
    vehicle: { vin: 'VIN-1', fuelType: 'bev', fuelLevel: 80 } as any,
    latestTelemetry: null,
  })} />);
  expect(screen.queryByTestId('tire-widget')).toBeNull();
  expect(screen.queryByText(/No tire pressure data available/i)).toBeNull();
  // Last Trip and Recent Activity stay; the row closes up (no empty tire column left behind).
  expect(screen.getByText('Last Trip')).toBeInTheDocument();
  expect(screen.getByText('Recent Activity')).toBeInTheDocument();
  expect(document.querySelectorAll('div[style*="min-height: 420px"]')).toHaveLength(2);
  // W1: no reading → ColumnLayout uses 2 columns; R2 forces columns={3} and this fails
  expect(document.querySelector('[class*="grid-columns-3"]')).toBeNull();
  expect(document.querySelector('[class*="grid-columns-2"]')).not.toBeNull();
});

test('Tire Pressure with a reading keeps its column', () => {
  render(<OverviewTab {...props({
    capabilities: caps(false),
    status: STATUS_HIST,
    vehicle: { vin: 'VIN-1', fuelType: 'bev', fuelLevel: 80, tire_pressure_fl: 35 } as any,
    latestTelemetry: null,
  })} />);
  expect(document.querySelectorAll('div[style*="min-height: 420px"]')).toHaveLength(3);
  // W1: with a reading → ColumnLayout uses 3 columns; R2 forces columns={3} always but the
  // no-reading test (above) catches it.
  expect(document.querySelector('[class*="grid-columns-3"]')).not.toBeNull();
});

test('Battery/Fuel KPI: caption shows "date not recorded" when no asOf — history and live', () => {
  // History car with no batteryCharge asOf → "date not recorded"
  const { unmount } = render(<OverviewTab {...props({ capabilities: caps(false), status: STATUS_HIST })} />);
  expect(screen.getByTestId('fuel-last-reported').textContent).toBe('date not recorded');
  unmount();
  // Live car: caption now shown (W3 fix — live cars show it too); same vehicle has no asOf
  render(<OverviewTab {...props({ capabilities: caps(true), status: STATUS_LIVE })} />);
  expect(screen.getByTestId('fuel-last-reported').textContent).toBe('date not recorded');
});

test('Battery/Fuel KPI: caption shows exact "as of 10/24/2025" for batteryCharge.asOf 2025-10-24 (UTC; N5+N6)', () => {
  // N5: drop { timeZone: 'UTC' } → in EDT renders 10/23, not 10/24 → fails ✓
  // N6: "as of" → "Last seen" → fails ✓
  const v = {
    vin: 'VIN-1', fuelType: 'bev', snapshotStatus: 'ok',
    values: { odometer: { value: null, asOf: null, basis: null },
              batteryCharge: { value: 80, asOf: '2025-10-24', basis: 'history' },
              batteryHealth: { value: null, asOf: null, basis: null },
              batteryAge: { value: null, asOf: null, basis: null } },
  } as any as VehicleMetadata;
  render(<OverviewTab {...props({ capabilities: caps(false), status: STATUS_HIST, vehicle: v })} />);
  const caption = screen.getByTestId('fuel-last-reported');
  expect(caption.textContent).toBe('as of 10/24/2025');
});

// W5: no caption when fuelLevel is not a number (OEM1 "—" case; also null/undefined)
test('Battery/Fuel KPI: caption absent when fuelLevel is not a number', () => {
  render(<OverviewTab {...props({
    capabilities: caps(false),
    status: STATUS_HIST,
    vehicle: { vin: 'VIN-1', fuelType: 'bev' } as any, // fuelLevel absent
  })} />);
  expect(screen.queryByTestId('fuel-last-reported')).toBeNull();
});

// W5: OEM1 car whose fuelLevel is 0 now shows "0%" (same rule as non-OEM1; a real 0 shows).
test('Battery/Fuel: OEM1 car with fuelLevel=0 shows "0%" and date-not-recorded caption (W5)', () => {
  render(<OverviewTab {...props({
    capabilities: caps(false),
    status: STATUS_HIST,
    isOEM1: true,
    vehicle: { vin: 'VIN-1', fuelType: 'bev', fuelLevel: 0 } as any,
    latestTelemetry: null,
  })} />);
  // Caption shows "date not recorded" because no values.batteryCharge.asOf
  expect(screen.getByTestId('fuel-last-reported').textContent).toBe('date not recorded');
  // W5: 0 is a real reading; card must show "0%", not "—"
  let card: HTMLElement | null = screen.getByText('Battery');
  while (card && card.textContent === 'Battery') card = card.parentElement;
  expect(card?.textContent).toContain('0%');
});

// ── W2: page tests render from the 5.1 contract fixture ──────────────────────
// Pins Overview values to the fixture so renames/drops under `values` fail here.
// Probe assertions: P3 (a) asOf date present; P4 (f) "Couldn't load".

vi.mock('@/components/vehicles/vehicle-detail/tabs/VehicleFindings', () => ({ default: () => null }));
vi.mock('@/components/vehicles/shared/classification-badge', () => ({ ClassificationBadge: () => null }));
vi.mock('@/components/vehicles/vehicle-detail/EnrollmentStatusSection', () => ({ VehicleStatusBadge: () => null }));

const carFix = (k: keyof typeof fixture) => fixture[k] as unknown as VehicleMetadata;
function renderFixtureCar(k: keyof typeof fixture) {
  const v = carFix(k);
  const st = deriveVehicleStatus(v, null);
  return render(
    <OverviewTab vehicleId="X" vehicle={v} isOEM1={false} status={st}
      trips={[]} tripsTotal={0} safetyEvents={[]} maintenanceAlerts={[]}
      hasMoreMaintenanceAlerts={false} recalls={{ known: false } as never}
      latestTelemetry={null} lastTripDetails={null} loadingLastTrip={false} />,
  );
}

describe('W2: Overview renders 5.1 fixture values (pin to contract)', () => {
  it('case (a) history-only: odometer 24,500 with exact "as of 10/21/2025" (UTC; N6 must fail)', () => {
    const { container, getByTestId } = renderFixtureCar('a_history_only');
    expect(container.textContent).toContain('24,500');
    // N6: "as of" → "Last seen" → "Last seen 10/21/2025" → toBe fails ✓
    expect(getByTestId('odometer-date').textContent).toBe('as of 10/21/2025');
    expect(container.textContent).not.toContain('date not recorded');
  });

  it('case (b) live FWE: odometer 25,100 with 2025 as-of date', () => {
    const { container } = renderFixtureCar('b_live_fwe_fresh');
    expect(container.textContent).toContain('25,100');
    expect(container.textContent).toMatch(/2025/);
  });

  it('case (d) cloud feed: odometer 24,600 with 2025 as-of date', () => {
    const { container } = renderFixtureCar('d_cloud_feed');
    expect(container.textContent).toContain('24,600');
    expect(container.textContent).toMatch(/2025/);
  });

  it('case (e) no snapshot: values show "No reading yet", not "Couldn\'t load"', () => {
    const { container } = renderFixtureCar('e_no_snapshot');
    expect(container.textContent).toContain('No reading yet');
    expect(container.textContent).not.toMatch(/Couldn.t load/);
  });

  it('case (f) snap error: values show "Couldn\'t load", not "No reading yet"', () => {
    const { container } = renderFixtureCar('f_snap_error');
    expect(container.textContent).toMatch(/Couldn.t load/);
    expect(container.textContent).not.toContain('No reading yet');
  });

  it('case (a) history-only: battery charge caption is "as of 10/21/2025" — UTC; N5+N6 must fail', () => {
    // N5: { timeZone: 'UTC' } removed → '2025-10-21' renders 10/20 in EDT → fails ✓
    // N6: "as of" → "Last seen" → fails ✓
    const { container } = renderFixtureCar('a_history_only');
    const caption = container.querySelector('[data-testid="fuel-last-reported"]');
    expect(caption?.textContent).toBe('as of 10/21/2025');
  });

  it('case (b) live FWE: battery charge caption is "as of 10/23/2025" — shown for live car', () => {
    // batteryCharge.asOf = '2025-10-23T00:00:00.999Z' → UTC → "10/23/2025"
    const { container } = renderFixtureCar('b_live_fwe_fresh');
    const caption = container.querySelector('[data-testid="fuel-last-reported"]');
    expect(caption?.textContent).toBe('as of 10/23/2025');
  });
});

describe('C3: the Open service items KPI comes from values.service (snapshot), not maintenanceAlerts', () => {
  // Fail against old code: maintenanceAlerts=[] → openCount=0; after fix: values.service.open=1.
  it('case (a) history-only: Open service items shows values.service.open (1)', () => {
    const { container } = renderFixtureCar('a_history_only');
    expect(container.textContent).toMatch(/Open service items1/);
    // User 2026-10-27: the KPI is named after the section it counts.
    expect(container.textContent).not.toContain('Service Alerts');
  });

  // case (e) snapshotStatus='none', values.service=null → no-reading rule: "No reading yet".
  it('case (e) no snapshot: Open service items shows "No reading yet"', () => {
    const { container } = renderFixtureCar('e_no_snapshot');
    // snapshot values section also shows "No reading yet"; text present at least once.
    const text = container.textContent ?? '';
    // The Open service items KPI shows "No reading yet" (not a count).
    expect(text).toContain('No reading yet');
    // Must not show a numeric count for the service alert (there is none to show).
    expect(text).not.toMatch(/Open service items\d/);
  });

  // case (f) snapshotStatus='error', values.service=null → error rule: "Couldn't load".
  it('case (f) snap error: Open service items shows "Couldn\'t load"', () => {
    const { container } = renderFixtureCar('f_snap_error');
    const text = container.textContent ?? '';
    // At least one "Couldn't load" (odometer, battery, service alerts all error).
    expect(text).toMatch(/Couldn.t load/);
    // Must not show a numeric count for service alerts.
    expect(text).not.toMatch(/Open service items\d/);
  });
});

// ── C1: fuel vs charge — non-electric cars use top-level fuelLevel ────────────
// Probe shapes (PR1-PR2): car (a) with fuelType overridden.
// isEv (shared from vehicleDetailTypes) must gate which source the tab uses.
describe('C1: non-electric cars show fuelLevel, not values.batteryCharge', () => {
  const NULL_SV = { value: null, asOf: null, basis: null };
  const carA = carFix('a_history_only'); // electric, fuelLevel 72, batteryCharge.value 72

  function kpiText(container: HTMLElement, label: string): string {
    const el = Array.from(container.querySelectorAll('span')).find((s) => s.textContent === label);
    let card: HTMLElement | null = el ?? null;
    while (card && card.textContent === label) card = card.parentElement;
    return card?.textContent ?? '';
  }

  function renderCar(v: VehicleMetadata) {
    return render(
      <OverviewTab vehicleId="X" vehicle={v} isOEM1={false}
        status={deriveVehicleStatus(v, null)}
        trips={[]} tripsTotal={0} safetyEvents={[]} maintenanceAlerts={[]}
        hasMoreMaintenanceAlerts={false} recalls={{ known: false } as never}
        latestTelemetry={null} lastTripDetails={null} loadingLastTrip={false} />,
    );
  }

  it('gasoline car (fuelLevel 40, batteryCharge null): Fuel Level shows 40%, not "No reading yet"', () => {
    const v = { ...carA, fuelType: 'gasoline', fuelLevel: 40,
      values: { ...carA.values, batteryCharge: NULL_SV } } as unknown as VehicleMetadata;
    const { container } = renderCar(v);
    expect(kpiText(container, 'Fuel Level')).toContain('40%');
    expect(kpiText(container, 'Fuel Level')).not.toContain('No reading yet');
  });

  it('hybrid car (fuelLevel 40, batteryCharge 80): Fuel Level shows 40% (fuel), not 80% (charge)', () => {
    const v = { ...carA, fuelType: 'hybrid', fuelLevel: 40,
      values: { ...carA.values, batteryCharge: { value: 80, asOf: '2025-10-21', basis: 'history' } } } as unknown as VehicleMetadata;
    const { container } = renderCar(v);
    expect(kpiText(container, 'Fuel Level')).toContain('40%');
    expect(kpiText(container, 'Fuel Level')).not.toContain('80%');
  });
});

// ── C2: Service counts follow value rule; open count shows openAsOf ───────────
// Probe PR4: null counts with snapshotStatus ok → "No reading yet" (not "0 open 0 completed").
// Probe PR5: car (a) openAsOf '2025-10-21' → "as of 10/21/2025" (UTC).

describe('C2: null Service counts show "No reading yet"; open count shows openAsOf date', () => {
  it('PR4: service.open=null with snapshotStatus ok → kpi-service-open absent, "No reading yet" shown', () => {
    // Mutation check: changing null to 0 makes kpi-service-open appear → test fails ✓
    const v: VehicleMetadata = {
      vin: 'VIN-1', fuelType: 'bev',
      snapshotStatus: 'ok',
      values: { service: { open: null, completed: null, openAsOf: null } },
    } as unknown as VehicleMetadata;
    const { container } = render(
      <OverviewTab vehicleId="X" vehicle={v} isOEM1={false} status={status}
        trips={[]} tripsTotal={0} safetyEvents={[]} maintenanceAlerts={[]}
        hasMoreMaintenanceAlerts={false} recalls={{ known: false } as never}
        latestTelemetry={null} lastTripDetails={null} loadingLastTrip={false} />,
    );
    expect(screen.queryByTestId('kpi-service-open')).toBeNull();
    const text = container.textContent ?? '';
    expect(text).not.toMatch(/0 open/);
    expect(text).not.toMatch(/0 completed/);
    // "No reading yet" appears at least for the service counts
    expect(text).toContain('No reading yet');
  });

  it('PR5: car (a) — open count shows "as of 10/21/2025" (UTC) for openAsOf 2025-10-21', () => {
    // Mutation check: "as of" → "Last seen" on service-open-asof → toBe fails ✓
    const { getByTestId } = renderFixtureCar('a_history_only');
    expect(getByTestId('service-open-asof').textContent).toBe('as of 10/21/2025');
  });

  // W1: each count rendered independently; a null open must not hide a real completed count.
  function renderServiceCounts(open: number | null, completed: number | null) {
    const v: VehicleMetadata = {
      vin: 'VIN-1', fuelType: 'bev',
      snapshotStatus: 'ok',
      values: { service: { open, completed, openAsOf: null } },
    } as unknown as VehicleMetadata;
    return render(
      <OverviewTab vehicleId="X" vehicle={v} isOEM1={false} status={status}
        trips={[]} tripsTotal={0} safetyEvents={[]} maintenanceAlerts={[]}
        hasMoreMaintenanceAlerts={false} recalls={{ known: false } as never}
        latestTelemetry={null} lastTripDetails={null} loadingLastTrip={false} />,
    );
  }

  it('W1: open=null, completed=36 — shows "No reading yet" for open AND "36 completed" (Q3 guard)', () => {
    // Q3 mutant: `(svcCompleted ?? null)` → `(svcCompleted ?? 0)`:
    //   null ?? 0 = 0, 0 !== null → shows "0 completed" instead of "Completed: No reading yet" → fails Q3 test below.
    // This test is not the Q3 catcher (completed=36, both forms give 36); it guards W1 independence.
    const { container } = renderServiceCounts(null, 36);
    const text = container.textContent ?? '';
    expect(text).toContain('No reading yet');
    expect(text).toContain('36 completed');
    // open is null → no open count element
    expect(screen.queryByTestId('kpi-service-open')).toBeNull();
  });

  function renderOpenItems(open: number | null, openItemsTotal: number | null | undefined) {
    const service: Record<string, unknown> = { open, completed: 5, openAsOf: null };
    if (openItemsTotal !== undefined) service.openItemsTotal = openItemsTotal;
    const v = { vin: 'VIN-1', fuelType: 'bev', snapshotStatus: 'ok', values: { service } } as unknown as VehicleMetadata;
    return render(
      <OverviewTab vehicleId="X" vehicle={v} isOEM1={false} status={status}
        trips={[]} tripsTotal={0} safetyEvents={[]} maintenanceAlerts={[]}
        hasMoreMaintenanceAlerts={false} recalls={{ known: false } as never}
        latestTelemetry={null} lastTripDetails={null} loadingLastTrip={false} />,
    );
  }

  it('N11 W1: the KPI shows the section count (openItemsTotal); open telemetry alerts on their own line', () => {
    // API open = 3 (1 open item + 2 OPEN CMS telemetry alerts), openItemsTotal = 1.
    renderOpenItems(3, 1);
    expect(screen.getByTestId('kpi-service-open').textContent).toMatch(/^1\s*open$/);
    expect(screen.getByTestId('kpi-service-telemetry-alerts').textContent).toBe('2 open telemetry alerts');
  });

  it('N12: the telemetry-alerts line is amber when above 0, like the open count; a 0 open count stays uncoloured', () => {
    // A car whose only open items are telemetry alerts: 0 open items, 2 open alerts.
    renderOpenItems(2, 0);
    expect(screen.getByTestId('kpi-service-open').style.color).toBe('');
    expect(screen.getByTestId('kpi-service-telemetry-alerts').style.color).toBe('rgb(141, 102, 5)');
  });

  it('N11 W1: one telemetry alert reads singular; none means no line', () => {
    const { unmount } = renderOpenItems(2, 1);
    expect(screen.getByTestId('kpi-service-telemetry-alerts').textContent).toBe('1 open telemetry alert');
    unmount();
    renderOpenItems(2, 2);
    expect(screen.getByTestId('kpi-service-open').textContent).toMatch(/^2\s*open$/);
    expect(screen.queryByTestId('kpi-service-telemetry-alerts')).toBeNull();
  });

  it('N11 W1: openItemsTotal null (as the API sends it) falls back to open, with no alerts line', () => {
    // Review cycle 2 S2: vehicle_values.py sends null, not a missing key.
    renderOpenItems(2, null);
    expect(screen.getByTestId('kpi-service-open').textContent).toMatch(/^2\s*open$/);
    expect(screen.queryByTestId('kpi-service-telemetry-alerts')).toBeNull();
  });

  it('N11 W1: an item written before Fix Group 24 (no openItemsTotal) falls back to open, with no alerts line', () => {
    renderOpenItems(2, undefined);
    expect(screen.getByTestId('kpi-service-open').textContent).toMatch(/^2\s*open$/);
    expect(screen.queryByTestId('kpi-service-telemetry-alerts')).toBeNull();
    expect(document.body.textContent).toContain('5 completed');
  });

  it('W1: open=2, completed=null — shows "2 open" AND "Completed: No reading yet" (Q3 mutant must fail)', () => {
    // Q3 mutant: `(svcCompleted ?? null)` → `(svcCompleted ?? 0)`:
    //   null ?? 0 = 0, 0 !== null → shows "0 completed" → toContain fails ✓
    const { container } = renderServiceCounts(2, null);
    const text = container.textContent ?? '';
    expect(screen.getByTestId('kpi-service-open')).toBeInTheDocument();
    expect(text).toMatch(/2\s*open/);
    expect(text).toContain('Completed: No reading yet');
    expect(text).not.toMatch(/0 completed/);
  });
});
