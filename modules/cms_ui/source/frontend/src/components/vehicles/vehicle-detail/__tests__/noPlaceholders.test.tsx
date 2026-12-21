// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Red-phase tests for the no-placeholder rule (spec
// `.kiro/specs/2026-10-22-vehicle-data-consistency/` § D6) and the
// HISTORY_ONLY_INFO wording (§ D5).
//
// Implementing task: 6.1 (screens).
//
// Rules under test (spec § D6):
//   "No screen may print 0 mi, 0% or 100% unless a reading said so."
//   HISTORY_ONLY_INFO must contain neither "generated" nor "ADP" (§ D5, decision 1).
//
// Each `it.fails` wraps an assertion that currently FAILS because the component
// renders a placeholder (e.g. `|| 0` coerces null fuel to "0%", `?? 0` coerces
// null odometer to "0 mi"). The tests render the real component with
// Testing Library and assert on visible text — source-code grep is insufficient
// because a refactor can satisfy the pattern without changing the screen text
// (e.g. replacing `|| 0` with `?? 0` still shows "0%").
//
// C3 mutation verification:
//   - fuelLevel null → "0%": without it.fails, `expect(container.textContent).not.toContain('0%')`
//     fails on the current code (shows "0%"), confirming the test catches the placeholder.
//   - odometer null → "0 mi": same, `not.toContain('0 mi')` fails on current code.
//
// Positive controls confirm the display is not simply removed: a real 0 reading
// (fuelLevel=0, odometer=0) must still reach the screen as "0%" / "0 mi", and
// fuelLevel=100 must appear as "100%".

import React from 'react';
import { render } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { HISTORY_ONLY_INFO } from '../vehicleCapabilities';
import OverviewTab from '../tabs/OverviewTab';
import DetailsTab from '../tabs/DetailsTab';
import type { OverviewTabProps } from '../tabs/OverviewTab';
import type { DetailsTabProps } from '../tabs/DetailsTab';
import type { VehicleMetadata } from '../vehicleDetailTypes';
import type { VehicleStatus } from '../vehicleStatus';
import { floorOdometer } from '../../../../utils/units';

// ── Module mocks — sub-components with complex import chains ─────────────────

vi.mock('@/components/vehicles/trip-detail/TripMap', () => ({ TripMap: () => null }));
vi.mock('@/components/vehicles/vehicle-detail/TirePressureWidget', () => ({ default: () => null }));
vi.mock('@/components/vehicles/vehicle-detail/VehicleHealthScoreWidget', () => ({ default: () => null }));
vi.mock('@/components/vehicles/vehicle-detail/tabs/VehicleFindings', () => ({ default: () => null }));
vi.mock('@/components/vehicles/shared/classification-badge', () => ({ ClassificationBadge: () => null }));
vi.mock('@/components/vehicles/vehicle-detail/EnrollmentStatusSection', () => ({
  VehicleStatusBadge: () => null,
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleCampaignsTable', () => ({ default: () => null }));
vi.mock('@/components/vehicles/vehicle-detail/OEM1EnrollmentPanel', () => ({ default: () => null }));
vi.mock('@/components/vehicles/vehicle-detail/ConnectedServicesCard', () => ({ default: () => null }));
vi.mock('@/components/rebalancing/VehicleLocationAndMoves', () => ({ default: () => null }));
vi.mock('@/components/vehicles/vehicle-detail/ConnectivityPanelSection', () => ({ default: () => null }));

// ── Minimal vehicle fixtures ─────────────────────────────────────────────────

/** A non-OEM1 onboard car with no numeric readings at all. */
const noValueVehicle = {
  vin: 'TEST-VIN-NULL-01',
  licensePlate: '', make: 'Test', model: 'Car', year: 2024,
  color: 'White', vehicleType: 'sedan',
  fleetId: 'fleet-1', fleetName: 'Test Fleet',
  fuelType: 'gas', status: 'Active',
  classification: 'onboard',
  // null readings — the prop type says number, but these arrive as null at runtime
  // when no reading has been stored. The component must not substitute a default.
  fuelLevel: null,
  odometer: null,
  calculatedOdometer: null,
} as unknown as VehicleMetadata;

/** Same car with explicit 0 readings — the screen must show "0%" and "0 mi". */
const zeroValueVehicle = {
  ...noValueVehicle,
  fuelLevel: 0,
  odometer: 0,
  calculatedOdometer: undefined,
} as unknown as VehicleMetadata;

/** Same car with fuelLevel=100 — a full tank must show "100%". */
const fullTankVehicle = {
  ...noValueVehicle,
  fuelLevel: 100,
} as unknown as VehicleMetadata;

/** Only fuelLevel is null; odometer=0 is a real zero reading.
 *  One null value per fixture so the toContain('No reading yet') assertion is
 *  scoped to the null field, not masked by the other field's "No reading yet".
 *  Reviewer's surviving mutant (F3.4): rendering '' for null odometer still
 *  passes the both-null fixture's toContain because fuel shows "No reading yet".
 *  With this fixture fuel=null/odometer=0, an empty-string odometer is caught:
 *  odometer=0 renders "0 mi" (not "No reading yet"), so toContain fails. */
const nullFuelOnlyVehicle = {
  ...noValueVehicle,
  fuelLevel: null,
  odometer: 0,
  calculatedOdometer: undefined,
} as unknown as VehicleMetadata;

/** Only odometer is null; fuelLevel=50 is a real reading (renders "50%").
 *  Mutant caught: a fix that renders '' for null odometer is caught because
 *  fuel=50 shows "50%", not "No reading yet", so toContain('No reading yet')
 *  fails when the odometer label is missing the required text. */
const nullOdometerOnlyVehicle = {
  ...noValueVehicle,
  fuelLevel: 50,
  odometer: null,
  calculatedOdometer: null,
} as unknown as VehicleMetadata;

const baseStatus: VehicleStatus = {
  connectionStatus: 'disconnected',
  lastSeenMs: null,
  source: null,
  liveState: 'history-only',
};

const overviewNoValueProps: OverviewTabProps = {
  vehicleId: 'TEST-VIN-NULL-01',
  vehicle: noValueVehicle,
  isOEM1: false,
  status: baseStatus,
  trips: [],
  tripsTotal: 0,
  safetyEvents: [],
  maintenanceAlerts: [],
  hasMoreMaintenanceAlerts: false,
  recalls: { known: false },
  latestTelemetry: null,
  lastTripDetails: null,
  loadingLastTrip: false,
};

const overviewZeroProps: OverviewTabProps = {
  ...overviewNoValueProps,
  vehicle: zeroValueVehicle,
};

const overviewFullTankProps: OverviewTabProps = {
  ...overviewNoValueProps,
  vehicle: fullTankVehicle,
};

/** Per-value null props — one null field per fixture (F3.4 C3-residue fix). */
const overviewNullFuelProps: OverviewTabProps = {
  ...overviewNoValueProps,
  vehicle: nullFuelOnlyVehicle,
};
const overviewNullOdometerProps: OverviewTabProps = {
  ...overviewNoValueProps,
  vehicle: nullOdometerOnlyVehicle,
};

const detailsNoValueProps: DetailsTabProps = {
  vehicleId: 'TEST-VIN-NULL-01',
  vehicle: noValueVehicle,
  isOEM1: false,
  canRefreshOEM1: false,
  canWrite: false,
  locations: null,
};

const detailsZeroProps: DetailsTabProps = {
  ...detailsNoValueProps,
  vehicle: zeroValueVehicle,
};

/** Per-value null props — one null field per fixture (F3.4 C3-residue fix). */
const detailsNullFuelProps: DetailsTabProps = {
  ...detailsNoValueProps,
  vehicle: nullFuelOnlyVehicle,
};
const detailsNullOdometerProps: DetailsTabProps = {
  ...detailsNoValueProps,
  vehicle: nullOdometerOnlyVehicle,
};

// ── HISTORY_ONLY_INFO copy ───────────────────────────────────────────────────

describe("HISTORY_ONLY_INFO wording (spec § D5, task 1.3 red phase)", () => {
  // Currently: "Its trips, safety events, service and cost come from generated history."
  it("HISTORY_ONLY_INFO: no 'generated' (decision 1 forbids ADP/generated on screen)", () => {
    expect(HISTORY_ONLY_INFO).not.toContain('generated');
  });

  // The current string does not contain 'ADP', so this is not an it.fails — it already passes.
  // It remains here as a guard so a future edit cannot reintroduce the word.
  it("HISTORY_ONLY_INFO: no 'ADP' (decision 1 forbids internal tool names on screen)", () => {
    expect(HISTORY_ONLY_INFO).not.toContain('ADP');
  });

  // Positive control: the string still explains the history-only concept (not blanked).
  it("positive: HISTORY_ONLY_INFO still mentions 'live data' after rewording", () => {
    // The current string says "need a vehicle that is sending live data" — this passes now.
    // After task 6.1 the reworded string must also mention "live data" or equiv.
    expect(HISTORY_ONLY_INFO.toLowerCase()).toMatch(/live\s+data/);
  });
});

// ── DetailsTab: no "0%" or "0 mi" for missing values ────────────────────────

describe("DetailsTab: no 0% or 0 mi without a reading (spec § D6, task 1.3 red phase)", () => {
  // Currently line ~151: `{Math.round((vehicle.fuelLevel || 0) * 10) / 10}%`
  // `null || 0` → 0, so null fuelLevel renders as "0%".
  //
  // Mutation caught: the `|| 0` fallback is the defect. Without it.fails, this assertion
  // fails on the current source (shows "0%"). After task 6.1 replaces the fallback with
  // a null-check, the rendered text shows "No reading yet" and the assertion passes.
  //
  // Per-value fixture (F3.4): only fuelLevel is null; odometer=0 renders "0 mi".
  // Reviewer's surviving mutant caught: a fix that renders '' for null fuel fails
  // toContain('No reading yet') because odometer=0 shows "0 mi", not "No reading yet".
  // (scratch: /tmp/2026-10-22-vehicle-data-consistency-f34/run-placeholder-mutant.mjs)
  it("DetailsTab: null fuelLevel must not render '0%' or '100%'", () => {
    const { container } = render(<DetailsTab {...detailsNullFuelProps} />);
    // Boundary regex: /(?<!\d)0%/ matches "0%" but not "10%" or "50%"
    // (plain toContain('0%') also fires on '10%' since '0%' is a substring).
    expect(container.textContent).not.toMatch(/(?<!\d)0%/);
    expect(container.textContent).not.toContain('100%');
    // Per-value scope: only fuel is null here; this assertion is for the fuel label.
    expect(container.textContent).toContain('No reading yet');
  });

  // Currently line ~156: `formatMiles(toNumber(vehicle.calculatedOdometer) ?? toNumber(vehicle.odometer) ?? 0)`
  // `null ?? null ?? 0 = 0` → `formatMiles(0)` = "0 mi".
  //
  // Per-value fixture (F3.4): only odometer is null; fuelLevel=50 renders "50%".
  // Reviewer's surviving mutant caught: a fix that renders '' for null odometer fails
  // toContain('No reading yet') because fuelLevel=50 shows "50%", not "No reading yet".
  // (scratch: /tmp/2026-10-22-vehicle-data-consistency-f34/run-placeholder-mutant.mjs)
  it("DetailsTab: null odometer must not render '0 mi'", () => {
    const { container } = render(<DetailsTab {...detailsNullOdometerProps} />);
    expect(container.textContent).not.toContain('0 mi');
    // Per-value scope: only odometer is null here; fuelLevel=50 shows "50%" (not "No reading yet"),
    // so this assertion fires only if the odometer label itself shows "No reading yet".
    expect(container.textContent).toContain('No reading yet');
  });

  // Positive control: a real fuelLevel=0 must show "0%" (not replaced by "No reading yet").
  // Confirmed: DetailsTab's formula `Math.round((0 || 0) * 10) / 10` = 0 → "0%".
  it("positive: fuelLevel=0 renders '0%' in DetailsTab (real zero reading survives)", () => {
    const { container } = render(<DetailsTab {...detailsZeroProps} />);
    expect(container.textContent).toContain('0%');
  });

  // Positive control: a real odometer=0 must show "0 mi".
  // Confirmed: `formatMiles(0)` = "0 mi" (isNum(0) is true).
  it("positive: odometer=0 renders '0 mi' in DetailsTab (real zero reading survives)", () => {
    const { container } = render(<DetailsTab {...detailsZeroProps} />);
    expect(container.textContent).toContain('0 mi');
  });
});

// ── OverviewTab: no "0%" or "0 mi" for missing values ───────────────────────

describe("OverviewTab: no 0% or 0 mi without a reading (spec § D6, task 1.3 red phase)", () => {
  // Currently line ~230: `{fuelReading ? ... : isOEM1 ? '—' : '0%'}`
  // Non-OEM1 car, no fuelLevel (fuelReading=false) → hard-coded '0%'.
  //
  // Per-value fixture (F3.4): only fuelLevel is null; odometer=0 renders "0 mi".
  // Reviewer's surviving mutant caught: same reasoning as DetailsTab fuel test above.
  it("OverviewTab: null fuelLevel must not render '0%'", () => {
    const { container } = render(<OverviewTab {...overviewNullFuelProps} />);
    // Boundary regex prevents false-positive on "10%", "50%" etc.
    expect(container.textContent).not.toMatch(/(?<!\d)0%/);
    // Per-value scope: only fuel is null; odometer=0 shows "0 mi" (not "No reading yet").
    expect(container.textContent).toContain('No reading yet');
  });

  // Currently line ~186 (inside IIFE): `return isOEM1 ? '—' : formatMiles(0)`
  // Non-OEM1, no odometer → `formatMiles(0)` = "0 mi".
  //
  // Per-value fixture (F3.4): only odometer is null; fuelLevel=50 renders "~50%".
  // Reviewer's surviving mutant caught: '' for null odometer is caught because
  // fuelLevel=50 does NOT show "No reading yet".
  it("OverviewTab: null odometer must not render '0 mi'", () => {
    const { container } = render(<OverviewTab {...overviewNullOdometerProps} />);
    expect(container.textContent).not.toContain('0 mi');
    // Per-value scope: only odometer is null; fuelLevel=50 shows a real reading.
    expect(container.textContent).toContain('No reading yet');
  });

  // Positive control: fuelLevel=100 renders "100%".
  // This is a real full-tank reading and must still appear as "100%".
  // Confirms the fix doesn't suppress all percentages, only the null-sourced ones.
  it("positive: fuelLevel=100 renders '100%' in OverviewTab (real 100% reading survives)", () => {
    const { container } = render(<OverviewTab {...overviewFullTankProps} />);
    expect(container.textContent).toContain('100%');
  });

  // Positive control: fuelLevel=0 and odometer=0 both render correctly.
  it("positive: fuelLevel=0 and odometer=0 render '0%' and '0 mi' in OverviewTab", () => {
    const { container } = render(<OverviewTab {...overviewZeroProps} />);
    expect(container.textContent).toContain('0%');
    expect(container.textContent).toContain('0 mi');
  });
});

// ── Odometer flooring (spec decisions ~02:40Z; AVX W1) ───────────────────────

describe('odometer flooring (spec decisions ~02:40Z: floor not round, same as AVX)', () => {
  // Mutation: if Math.floor is replaced with Math.round, floorOdometer(21268.7) = 21269 ≠ 21268.
  it('floorOdometer(21268.7) returns 21268 (not 21269)', () => {
    expect(floorOdometer(21268.7)).toBe(21268);
  });

  it('OverviewTab renders 21268.7 as "21,268" not "21,269"', () => {
    const v = { ...noValueVehicle, odometer: 21268.7, calculatedOdometer: undefined } as unknown as VehicleMetadata;
    const { container } = render(<OverviewTab {...overviewNoValueProps} vehicle={v} />);
    expect(container.textContent).toContain('21,268');
    expect(container.textContent).not.toContain('21,269');
  });

  it('DetailsTab renders 21268.7 as "21,268" not "21,269"', () => {
    const v = { ...noValueVehicle, odometer: 21268.7, calculatedOdometer: undefined } as unknown as VehicleMetadata;
    const { container } = render(<DetailsTab {...detailsNoValueProps} vehicle={v} />);
    expect(container.textContent).toContain('21,268');
    expect(container.textContent).not.toContain('21,269');
  });
});

// ── Connection type in DetailsTab (spec § D5) ────────────────────────────────

describe('DetailsTab: Connection type from dataSource (spec § D5)', () => {
  it('vehicle-telemetry → "Onboard device"', () => {
    const v = { ...noValueVehicle, dataSource: 'vehicle-telemetry' } as unknown as VehicleMetadata;
    const { getByTestId } = render(<DetailsTab {...detailsNoValueProps} vehicle={v} />);
    expect(getByTestId('connection-type').textContent).toBe('Onboard device');
  });

  it('cloud-telemetry → "Carmaker cloud feed"', () => {
    const v = { ...noValueVehicle, dataSource: 'cloud-telemetry' } as unknown as VehicleMetadata;
    const { getByTestId } = render(<DetailsTab {...detailsNoValueProps} vehicle={v} />);
    expect(getByTestId('connection-type').textContent).toBe('Carmaker cloud feed');
  });

  it('absent dataSource → "—"', () => {
    const v = { ...noValueVehicle, dataSource: undefined } as unknown as VehicleMetadata;
    const { getByTestId } = render(<DetailsTab {...detailsNoValueProps} vehicle={v} />);
    expect(getByTestId('connection-type').textContent).toBe('—');
  });
});
