// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// RED-PHASE TESTS — Fix Group 24 (F24.2)
// Spec 2026-10-22-vehicle-data-consistency, decisions.md 2026-10-26 ~19:55Z.
// Issue: issues/2026-10-26-vehicle-page-history-values-gaps/report.md
//
// Contract:
//   A. Tire panel shows live telemetry when present; else values.tires positions
//      (pressure + tread, "as of"); hidden when neither exists.
//   B. Battery health card (electric cars) shows values.batteryHealth with "as of",
//      or "No reading yet". No 0 or 100 without a date.

import React from 'react';
import { render, screen } from '@testing-library/react';
import type { VehicleMetadata } from '../../vehicleDetailTypes';
import type { VehicleStatus } from '../../vehicleStatus';
import type { VehicleCapabilities } from '../../vehicleCapabilities';
import { psiToKpa } from '../../../../../utils/units';

const captured: Record<string, any> = {};
vi.mock('@/components/vehicles/vehicle-detail/VehicleHealthScoreWidget', () => ({
  default: () => <div data-testid="health" />,
}));
vi.mock('@/components/vehicles/vehicle-detail/TirePressureWidget', () => ({
  default: (p: any) => {
    captured.tirePressure = p;
    return <div data-testid="tire-widget" />;
  },
}));
vi.mock('@/components/vehicles/trip-detail/TripMap', () => ({ TripMap: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/tabs/VehicleFindings', () => ({ default: () => null }));

import OverviewTab, { type OverviewTabProps } from '../OverviewTab';

const STATUS_HIST: VehicleStatus = {
  connectionStatus: 'disconnected',
  lastSeenMs: null,
  source: null,
  liveState: 'history-only',
};
const STATUS_LIVE: VehicleStatus = {
  connectionStatus: 'connected',
  lastSeenMs: Date.now(),
  source: 'lastSeenAt',
  liveState: 'live',
};

function caps(showsLiveValues: boolean): VehicleCapabilities {
  const ENABLED = { enabled: true, reason: null };
  return {
    fleetKind: 'rental',
    liveState: showsLiveValues ? 'live' : 'history-only',
    canWrite: true,
    showsLiveValues,
    liveActionsReason: null,
    showMoveHistory: false,
    remoteCommands: ENABLED,
    liveDiagnostics: ENABLED,
    scheduleService: ENABLED,
    moveFleet: ENABLED,
    unenroll: ENABLED,
    offersAgent: false,
    agent: { action: 'start', enabled: false, reason: 'not offered' },
  };
}

/** Minimal vehicle with a populated values.tires (four positions). */
const SNAP_TIRES_VEH: VehicleMetadata = {
  vin: 'VIN-SNAP',
  fuelType: 'bev',
  fuelLevel: 75,
  snapshotStatus: 'ok',
  values: {
    odometer: { value: 24500, asOf: '2026-10-25', basis: 'history' },
    batteryCharge: { value: 75, asOf: '2026-10-25', basis: 'history' },
    batteryHealth: { value: 94.8, asOf: '2026-10-25', basis: 'history' },
    batteryAge: { value: 365, asOf: '2026-10-25', basis: 'history' },
    tires: {
      asOf: '2026-10-25',
      basis: 'history',
      positions: {
        FL: { pressurePsi: 32.1, treadDepthMm: 7.5 },
        FR: { pressurePsi: 31.8, treadDepthMm: 7.2 },
        RL: { pressurePsi: 31.5, treadDepthMm: 7.8 },
        RR: { pressurePsi: 31.2, treadDepthMm: 7.6 },
      },
    },
    service: { open: 1, completed: 36, openAsOf: '2026-10-25' },
  },
} as unknown as VehicleMetadata;

function baseProps(extra: Partial<OverviewTabProps> = {}): OverviewTabProps {
  return {
    vehicleId: 'VIN-SNAP',
    vehicle: SNAP_TIRES_VEH,
    isOEM1: false,
    status: STATUS_HIST,
    capabilities: caps(false),
    trips: [],
    tripsTotal: 0,
    safetyEvents: [],
    maintenanceAlerts: [],
    hasMoreMaintenanceAlerts: false,
    recalls: { known: false },
    latestTelemetry: null,
    lastTripDetails: null,
    loadingLastTrip: false,
    ...extra,
  };
}

// ── A: Tire panel from values.tires ─────────────────────────────────────────

describe('A: Tire panel shows values.tires when no live telemetry', () => {
  it('A1: history-only car with values.tires positions renders the tire widget', () => {
    // Mutation: remove the values.tires branch → widget absent → fails ✓
    render(<OverviewTab {...baseProps()} />);
    expect(screen.getByTestId('tire-widget')).toBeInTheDocument();
  });

  it('A2: tire widget receives FL/FR/RL/RR pressure from values.tires positions', () => {
    // Mutation: pass positions.FL.pressure instead of tire_fl → widget check on tire_fl fails ✓
    // The snapshot is PSI; the widget takes kPa (VSS 6.1, 3D.4 U6).
    render(<OverviewTab {...baseProps()} />);
    expect(captured.tirePressure.tirePressure.tire_fl).toBeCloseTo(psiToKpa(32.1), 6);
    expect(captured.tirePressure.tirePressure.tire_fr).toBeCloseTo(psiToKpa(31.8), 6);
    expect(captured.tirePressure.tirePressure.tire_rl).toBeCloseTo(psiToKpa(31.5), 6);
    expect(captured.tirePressure.tirePressure.tire_rr).toBeCloseTo(psiToKpa(31.2), 6);
  });

  it('A3: snapshot tire panel shows "as of" caption with values.tires.asOf date', () => {
    // Mutation: use latestTelemetry timestamp instead of asOf → date differs → fails ✓
    render(<OverviewTab {...baseProps()} />);
    const caption = screen.getByTestId('tire-last-known-caption');
    expect(caption.textContent).toContain('as of');
    // '2026-10-25' → 10/25/2026 in en-US UTC
    expect(caption.textContent).toContain(
      new Date('2026-10-25T00:00:00Z').toLocaleDateString('en-US', { timeZone: 'UTC' }),
    );
  });

  it('A4: live telemetry takes precedence over values.tires (pressure from telemetry)', () => {
    // Mutation: read values.tires first → tire_fl gets 32.1 not 99.9 → fails ✓
    render(<OverviewTab {...baseProps({
      capabilities: caps(true),
      status: STATUS_LIVE,
      latestTelemetry: {
        tire_pressure_fl: 99.9,
        tire_pressure_fr: 99.8,
        tire_pressure_rl: 99.7,
        tire_pressure_rr: 99.6,
        timestamp: 1730000000,
      } as any,
    })} />);
    expect(captured.tirePressure.tirePressure.tire_fl).toBeCloseTo(99.9, 1);
  });

  it('A5: for non-live cars, dated snapshot tires take precedence over undated row-level reading (S2)', () => {
    // Mutation: values.tires branch removed → uses 88.8 (row value) not 32.1 (snapshot) → fails ✓
    // SNAP_TIRES_VEH has values.tires.asOf = '2026-10-25' (dated).
    // caps(false) = non-live. Snapshot beats undated vehicle.tire_pressure_fl.
    render(<OverviewTab {...baseProps({
      vehicle: { ...SNAP_TIRES_VEH, tire_pressure_fl: 88.8 } as any,
      latestTelemetry: null,
    })} />);
    // Snapshot FL = 32.1, row value = 88.8 → snapshot wins for non-live with dated snapshot
    expect(captured.tirePressure.tirePressure.tire_fl).toBeCloseTo(psiToKpa(32.1), 6);
  });

  it('A6: empty positions with non-null asOf → no tire widget (positions has no readings)', () => {
    // Mutation: check only asOf → widget appears → hasTireReading is true wrongly → fails ✓
    const v = {
      ...SNAP_TIRES_VEH,
      values: {
        ...SNAP_TIRES_VEH.values,
        tires: { asOf: '2026-10-25', basis: 'history', positions: {} },
      },
    } as unknown as VehicleMetadata;
    render(<OverviewTab {...baseProps({ vehicle: v })} />);
    expect(screen.queryByTestId('tire-widget')).toBeNull();
  });

  it('A7: null values.tires → no tire widget (falls through to no-reading)', () => {
    const v = {
      ...SNAP_TIRES_VEH,
      values: { ...SNAP_TIRES_VEH.values, tires: null },
    } as unknown as VehicleMetadata;
    render(<OverviewTab {...baseProps({ vehicle: v })} />);
    expect(screen.queryByTestId('tire-widget')).toBeNull();
  });

  it('A9: snapshot tire caption lists the tread depth per position in mm', () => {
    // Mutation: drop the tread line from the caption → "Tread" absent → fails
    render(<OverviewTab {...baseProps()} />);
    const caption = screen.getByTestId('tire-last-known-caption');
    expect(caption.textContent).toContain('Tread FL 7.5 · FR 7.2 · RL 7.8 · RR 7.6 mm');
  });

  it('A8: with snapshot tires the layout uses 3 columns (tire + last trip + recent activity)', () => {
    // Mutation: hasTireReading stays false for snapshot-only → 2 columns → fails ✓
    render(<OverviewTab {...baseProps()} />);
    expect(document.querySelector('[class*="grid-columns-3"]')).not.toBeNull();
  });
});

// ── B: Battery health card ───────────────────────────────────────────────────

describe('B: Battery health card for electric cars', () => {
  it('B1: electric car with values.batteryHealth renders a Battery Health card', () => {
    // Mutation: remove batteryHealth card → queryByTestId returns null → fails ✓
    render(<OverviewTab {...baseProps()} />);
    expect(screen.getByTestId('battery-health-card')).toBeInTheDocument();
  });

  it('B2: battery health shows the value with "%" and "as of" date', () => {
    // Mutation: show batteryCharge instead of batteryHealth → 75% not 94.8% → fails ✓
    render(<OverviewTab {...baseProps()} />);
    const card = screen.getByTestId('battery-health-card');
    expect(card.textContent).toContain('94.8%');
    expect(card.textContent).toContain('as of');
  });

  it('B3: batteryHealth.value=null → "No reading yet" (not 0% or 100%)', () => {
    // Mutation: render 0% when null → contains "0%" → fails ✓
    const v = {
      ...SNAP_TIRES_VEH,
      values: {
        ...SNAP_TIRES_VEH.values,
        batteryHealth: { value: null, asOf: null, basis: null },
      },
    } as unknown as VehicleMetadata;
    render(<OverviewTab {...baseProps({ vehicle: v })} />);
    const card = screen.getByTestId('battery-health-card');
    expect(card.textContent).toContain('No reading yet');
    expect(card.textContent).not.toMatch(/\b0%/);
    expect(card.textContent).not.toMatch(/\b100%/);
  });

  it('B4: snapshotStatus=error → "Couldn\'t load" on battery health card', () => {
    // Mutation: treat error as no-reading → "No reading yet" not "Couldn't load" → fails ✓
    const v = { ...SNAP_TIRES_VEH, snapshotStatus: 'error' } as unknown as VehicleMetadata;
    render(<OverviewTab {...baseProps({ vehicle: v })} />);
    const card = screen.getByTestId('battery-health-card');
    expect(card.textContent).toMatch(/Couldn.t load/);
    expect(card.textContent).not.toContain('No reading yet');
  });

  it('B5: non-electric car has no battery health card', () => {
    // Mutation: show card for all fuelTypes → fails ✓
    const v = { ...SNAP_TIRES_VEH, fuelType: 'gasoline' } as unknown as VehicleMetadata;
    render(<OverviewTab {...baseProps({ vehicle: v })} />);
    expect(screen.queryByTestId('battery-health-card')).toBeNull();
  });

  it('B6: battery health "as of" date is formatted as "M/D/YYYY" in UTC (N5 guard)', () => {
    // N5: { timeZone: 'UTC' } removed → '2026-10-25' → 10/24 in EDT → fails ✓
    render(<OverviewTab {...baseProps()} />);
    const card = screen.getByTestId('battery-health-card');
    const date = new Date('2026-10-25T00:00:00Z').toLocaleDateString('en-US', { timeZone: 'UTC' });
    expect(card.textContent).toContain(`as of ${date}`);
  });
});
