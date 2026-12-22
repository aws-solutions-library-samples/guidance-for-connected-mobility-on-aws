// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// F25.2 red tests: live tire tread and FleetWise pressure fallbacks.
//
// VSS 6.1 (3D.2c): FleetWise now reports tire_pressure_* and tire_tread_* (the
// catalog's emitted names), read first. The retired tires*Pressure / tires*TreadDepth
// stay as the last fallback for pre-rename DynamoDB rows (D-4, review g3d2c W2) until
// vss_rename --rewrite-stores (T3.3). Decision 1 holds: the live tread line shows only
// FleetWise tread; tire_tread_* is gated on latestTelemetry.source === 'fleetwise'
// since MQTT sends the same name, and tires*TreadDepth was only ever sent by
// FleetWise. The history below describes the pre-rename names.
//
// Issue: after a car switches from MQTT to FleetWise, `latestTelemetry` from
// the backend contains BOTH name sets (e.g. tire_pressure_fl AND tiresFLPressure;
// tires*TreadDepth from the FleetWise campaign). The backend resolves the alias
// for pressure (F25.1), but the frontend TirePanel must also:
//   (a) show tread from tires*TreadDepth (decision 1: FWE-only source for live tread), and
//   (b) accept tires*Pressure as a pressure fallback when tire_pressure_* is absent.
//
// These tests FAIL before the F25.2 changes because:
//   - TirePanel ignored tires*TreadDepth from latestTelemetry entirely
//   - TirePanel ignored tiresFLPressure when tire_pressure_fl was absent

import React from 'react';
import { render, screen } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import type { VehicleMetadata } from '../../vehicleDetailTypes';
import type { VehicleCapabilities } from '../../vehicleCapabilities';
import type { VehicleStatus } from '../../vehicleStatus';
import type { OverviewTabProps } from '../OverviewTab';
import { psiToKpa } from '../../../../../utils/units';

const captured: Record<string, any> = {};

vi.mock('@/components/vehicles/vehicle-detail/VehicleHealthScoreWidget', () => ({
  default: () => <div />,
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleFinancialWidget', () => ({ default: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/TirePressureWidget', () => ({
  default: (p: any) => {
    captured.tirePressure = p;
    return <div data-testid="tire-widget" />;
  },
}));
vi.mock('@/components/vehicles/trip-detail/TripMap', () => ({ TripMap: () => <div /> }));
vi.mock('@/components/vehicles/vehicle-detail/tabs/VehicleFindings', () => ({ default: () => <div /> }));

import OverviewTab from '../OverviewTab';

const STATUS: VehicleStatus = {
  connectionStatus: 'connected',
  lastSeenMs: 1,
  source: 'lastSeenAt',
  liveState: 'live',
};

function liveCaps(): VehicleCapabilities {
  const ENABLED = { enabled: true, reason: null };
  return {
    fleetKind: 'rental',
    liveState: 'live',
    canWrite: true,
    showsLiveValues: true,
    liveActionsReason: null,
    showMoveHistory: true,
    remoteCommands: ENABLED,
    liveDiagnostics: ENABLED,
    scheduleService: ENABLED,
    moveFleet: ENABLED,
    unenroll: ENABLED,
    offersAgent: false,
    agent: { action: 'start', enabled: false, reason: 'not offered' },
  };
}

function mkProps(
  telemetry: Record<string, any> | null,
  vehicleOverrides: Partial<VehicleMetadata> = {},
): OverviewTabProps {
  return {
    vehicleId: 'MRDAZ01S0RC01ACSX',
    vehicle: {
      vin: 'MRDAZ01S0RC01ACSX',
      fuelType: 'electric',
      fuelLevel: 73,
      odometer: 37321,
      values: {},
    } as unknown as VehicleMetadata,
    isOEM1: false,
    status: STATUS,
    capabilities: liveCaps(),
    trips: [],
    tripsTotal: 0,
    safetyEvents: [],
    maintenanceAlerts: [],
    hasMoreMaintenanceAlerts: false,
    recalls: { known: false },
    latestTelemetry: telemetry,
    lastTripDetails: null,
    loadingLastTrip: false,
    ...vehicleOverrides,
  } as OverviewTabProps;
}

// W2 (review g3d2c cycle 1): with no Redis state, latestTelemetry is the raw newest
// telemetry DynamoDB row (main_api index.py "Fallback: if no Redis data"), numbers
// already floats. A row FleetWise wrote before the rename carries only the retired
// tires*Pressure / tires*TreadDepth (D-4), so those stay as the last fallback until
// vss_rename --rewrite-stores (T3.3).
const PRE_RENAME_FWE_DDB_ROW = {
  timestamp: 1793314944165,
  vehicleTime: 1793314943000,
  source: 'fleetwise',
  speed: 0.0,
  tiresFLPressure: 32.1,
  tiresFRPressure: 32.0,
  tiresRLPressure: 31.9,
  tiresRRPressure: 32.2,
  tiresFLTreadDepth: 6.6,
  tiresFRTreadDepth: 6.8,
  tiresRLTreadDepth: 8.1,
  tiresRRTreadDepth: 8.0,
};

// ── Pressure: emitted tire_pressure_* (FleetWise and MQTT), retired names last (D-4) ──

describe('TirePanel: tire pressure names after VSS 6.1', () => {
  it('FleetWise latestTelemetry with emitted tire_pressure_* fills the widget', () => {
    render(
      <OverviewTab
        {...mkProps({
          source: 'fleetwise',
          tire_pressure_fl: 32.1,
          tire_pressure_fr: 32.0,
          tire_pressure_rl: 32.0,
          tire_pressure_rr: 32.1,
          timestamp: 1793314944165,
        })}
      />,
    );
    expect(screen.getByTestId('tire-widget')).toBeDefined();
    expect(captured.tirePressure?.tirePressure?.tire_fl).toBeCloseTo(32.1, 1);
    expect(captured.tirePressure?.tirePressure?.tire_rr).toBeCloseTo(32.1, 1);
  });

  // W2 (review g3d2c cycle 1): a pre-rename FleetWise DynamoDB row (PRE_RENAME_FWE_DDB_ROW
  // above). Mutant: any tires*Pressure fallback dropped → caught here.
  it('pre-rename FleetWise DynamoDB row: the retired tires*Pressure fill all four positions', () => {
    render(<OverviewTab {...mkProps(PRE_RENAME_FWE_DDB_ROW)} />);
    expect(screen.getByTestId('tire-widget')).toBeDefined();
    // A pre-rename row predates the VSS 6.1 switch: PSI, passed to the widget as kPa.
    expect(captured.tirePressure?.tirePressure?.tire_fl).toBeCloseTo(psiToKpa(32.1), 6);
    expect(captured.tirePressure?.tirePressure?.tire_fr).toBeCloseTo(psiToKpa(32.0), 6);
    expect(captured.tirePressure?.tirePressure?.tire_rl).toBeCloseTo(psiToKpa(31.9), 6);
    expect(captured.tirePressure?.tirePressure?.tire_rr).toBeCloseTo(psiToKpa(32.2), 6);
  });

  it('a position reported only under its retired name falls back to it', () => {
    // FR/RL/RR are emitted names; FL carries only the retired tiresFLPressure (D-4).
    render(
      <OverviewTab
        {...mkProps({
          tiresFLPressure: 35.5,
          tire_pressure_fr: 32.0,
          tire_pressure_rl: 32.0,
          tire_pressure_rr: 32.1,
          timestamp: 1793314944165,
        })}
      />,
    );
    expect(screen.getByTestId('tire-widget')).toBeDefined();
    expect(captured.tirePressure?.tirePressure?.tire_fl).toBeCloseTo(psiToKpa(35.5), 6);
    expect(captured.tirePressure?.tirePressure?.tire_fr).toBeCloseTo(32.0, 1);
  });

  it('MQTT names still work as primary when present (no regression)', () => {
    render(
      <OverviewTab
        {...mkProps({
          tire_pressure_fl: 31.5,
          tire_pressure_fr: 31.6,
          tire_pressure_rl: 31.7,
          tire_pressure_rr: 31.8,
          timestamp: 1793314944165,
        })}
      />,
    );
    expect(captured.tirePressure?.tirePressure?.tire_fl).toBeCloseTo(31.5, 1);
  });
});

// ── Tread from latestTelemetry (live path) ────────────────────────────────

describe('TirePanel: live tread display', () => {
  it('shows live tread line when tires*TreadDepth keys are in latestTelemetry', () => {
    // Decision 1 (2026-10-30 ~16:30Z): the live tread line reads only the FleetWise
    // campaign names (tires*TreadDepth). MQTT-only cars carry a flat 10.0 on
    // tire_tread_* and do NOT publish tires*TreadDepth, so they show no tread line.
    render(
      <OverviewTab
        {...mkProps({
          tire_pressure_fl: 32.1,
          tire_pressure_fr: 32.0,
          tire_pressure_rl: 32.0,
          tire_pressure_rr: 32.1,
          source: 'fleetwise',
          tire_tread_fl: 6.6,
          tire_tread_fr: 6.8,
          tire_tread_rl: 8.1,
          tire_tread_rr: 8.0,
          timestamp: 1793314944165,
        })}
      />,
    );
    // A tread line in the format "Tread FL 6.6 ..." should appear
    expect(screen.getByText(/Tread/i)).toBeInTheDocument();
    // Values present
    expect(screen.getByText(/6\.6/)).toBeInTheDocument();
  });

  it('MQTT-only car: no tread line from tire_tread_* (decision 1)', () => {
    // Decision 1: MQTT cars carry tire_tread_*=10.0 constant; the live tread line is
    // FleetWise-only, so a simulator-sourced message shows no tread line.
    render(
      <OverviewTab
        {...mkProps({
          source: 'simulator',
          tire_pressure_fl: 32.1,
          tire_pressure_fr: 32.0,
          tire_pressure_rl: 32.0,
          tire_pressure_rr: 32.1,
          tire_tread_fl: 10.0,
          tire_tread_fr: 10.0,
          tire_tread_rl: 10.0,
          tire_tread_rr: 10.0,
          timestamp: 1793314944165,
        })}
      />,
    );
    // No tread line — tire_tread_* are not used for the live tread caption
    expect(screen.queryByText(/Tread/i)).toBeNull();
  });

  it('pre-rename FleetWise DynamoDB row: tread line from the retired tires*TreadDepth (D-4)', () => {
    // Mutant: any tires*TreadDepth fallback dropped → that position leaves the line → caught.
    render(<OverviewTab {...mkProps(PRE_RENAME_FWE_DDB_ROW)} />);
    expect(screen.getByText('Tread FL 6.6 · FR 6.8 · RL 8.1 · RR 8 mm')).toBeInTheDocument();
  });

  it('emitted FleetWise tire_tread_* wins over a retired tires*TreadDepth beside it', () => {
    render(
      <OverviewTab
        {...mkProps({
          source: 'fleetwise',
          tire_pressure_fl: 32.1,
          tire_pressure_fr: 32.0,
          tire_tread_fl: 5.5,
          tiresFLTreadDepth: 6.6,
          timestamp: 1793314944165,
        })}
      />,
    );
    expect(screen.getByText('Tread FL 5.5 mm')).toBeInTheDocument();
  });

  it('no tread line when no tread keys in latestTelemetry', () => {
    render(
      <OverviewTab
        {...mkProps({
          tire_pressure_fl: 32.1,
          tire_pressure_fr: 32.0,
          tire_pressure_rl: 32.0,
          tire_pressure_rr: 32.1,
          timestamp: 1793314944165,
        })}
      />,
    );
    // No "Tread" line when tread data absent
    expect(screen.queryByText(/Tread/i)).toBeNull();
  });
});

// ── W5: canonical pressure wins over FWE alias; all four positions; real floats ──

describe('TirePanel W5: full position coverage and canonical-wins precedence', () => {
  // Mutant result table for this describe block:
  //   F02 RR pressure read dropped         → CAUGHT (all four pressure positions from tire_pressure_*)
  //   F03 pressure FL: retired name first  → CAUGHT (retired tires*Pressure beside it is ignored)
  //   F04 pressure RL: retired name first  → CAUGHT (retired tires*Pressure beside it is ignored)
  //   FD3 tread not gated on fleetwise     → CAUGHT (MQTT-only car: no tread line from tire_tread_*)
  //   F06 tread RR fallback dropped        → CAUGHT (test_full_tread_line_all_positions_real_floats)
  //   FD2 decision 1 reverted for FL only  → CAUGHT (test_full_tread_line_all_positions_real_floats)
  //   F10 tread rounding removed           → CAUGHT (test_full_tread_line_all_positions_real_floats)
  //   F11 RR left out of tread line        → CAUGHT (test_full_tread_line_all_positions_real_floats)

  it('tire_pressure_* is read and a retired tires*Pressure beside it is ignored (F03/F04)', () => {
    render(
      <OverviewTab
        {...mkProps({
          tire_pressure_fl: 31.5,
          tiresFLPressure: 35.5,        // retired name — different value
          tire_pressure_fr: 31.6,
          tiresFRPressure: 35.6,
          tire_pressure_rl: 31.7,
          tiresRLPressure: 35.7,
          tire_pressure_rr: 31.8,
          tiresRRPressure: 35.8,
          timestamp: 1793314944165,
        })}
      />,
    );
    expect(captured.tirePressure?.tirePressure?.tire_fl).toBeCloseTo(31.5, 1);
    expect(captured.tirePressure?.tirePressure?.tire_fr).toBeCloseTo(31.6, 1);
    expect(captured.tirePressure?.tirePressure?.tire_rl).toBeCloseTo(31.7, 1);
    expect(captured.tirePressure?.tirePressure?.tire_rr).toBeCloseTo(31.8, 1);
  });

  it('all four pressure positions populated from FleetWise tire_pressure_* (F02 catch)', () => {
    render(
      <OverviewTab
        {...mkProps({
          source: 'fleetwise',
          tire_pressure_fl: 32.1,
          tire_pressure_fr: 32.0,
          tire_pressure_rl: 32.0,
          tire_pressure_rr: 32.1,
          timestamp: 1793314944165,
        })}
      />,
    );
    expect(captured.tirePressure?.tirePressure?.tire_fl).toBeCloseTo(32.1, 1);
    expect(captured.tirePressure?.tirePressure?.tire_fr).toBeCloseTo(32.0, 1);
    expect(captured.tirePressure?.tirePressure?.tire_rl).toBeCloseTo(32.0, 1);
    expect(captured.tirePressure?.tirePressure?.tire_rr).toBeCloseTo(32.1, 1);
  });

  it('full tread line with all four positions and real float values (F06/F07/F10/F11)', () => {
    // S2 / F10: uses the real tiresFLTreadDepth=6.6000000000000005 from the FWE fixture.
    // Without rounding: "FL 6.6000000000000005". With rounding: "FL 6.6". F10 (no rounding)
    // causes the raw float to appear, which won't match /Tread FL 6\.6 · FR 6\.8/.
    // F07: if FWE name were read after canonical, tire_tread_fl would read tire_tread_fl=undefined
    // (absent here) → no FL in line → test fails.
    // F06/F11: RR tread absent from line → missing "RR 8" → test fails.
    render(
      <OverviewTab
        {...mkProps({
          tire_pressure_fl: 32.1,
          tire_pressure_fr: 32.0,
          tire_pressure_rl: 32.0,
          tire_pressure_rr: 32.1,
          source: 'fleetwise',
          tire_tread_fl: 6.6000000000000005,
          tire_tread_fr: 6.800000000000001,
          tire_tread_rl: 8.1,
          tire_tread_rr: 8.0,
          timestamp: 1793314944165,
        })}
      />,
    );
    const captionEl = screen.getByTestId('tire-last-known-caption');
    const caption = captionEl.textContent ?? '';
    // Full line: "Tread FL 6.6 · FR 6.8 · RL 8.1 · RR 8 mm"
    expect(caption).toMatch(/Tread FL 6\.6 · FR 6\.8 · RL 8\.1 · RR 8 mm/);
  });
});

// ── W6: non-live and snapshot paths do not show live tread ──────────────────

/** Build non-live capabilities (showsLiveValues=false). */
function nonLiveCaps(): VehicleCapabilities {
  const ENABLED = { enabled: true, reason: null };
  return {
    fleetKind: 'rental',
    liveState: 'history-only' as any,
    canWrite: false,
    showsLiveValues: false,
    liveActionsReason: 'not live',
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

describe('TirePanel W6: non-live and snapshot paths preserve their captions', () => {
  // Mutant result table:
  //   F08  tread caption on non-live path             → CAUGHT (non-live_shows_last_known_not_tread)
  //   F09  snapshot caption replaced by live tread    → CAUGHT (snapshot_branch_caption_unchanged_F09)
  //   F09b hasTelemetryReading removed from if cond   → CAUGHT (15 F24 tests)

  it('non-live car with tires*TreadDepth in latestTelemetry shows Last known reading, not tread (F08)', () => {
    // F08 mutant: removes the !showsLiveValues guard → tread code runs on non-live path.
    // The tread line would appear instead of "Last known reading". This test catches it.
    render(
      <OverviewTab
        {...mkProps(
          {
            tire_pressure_fl: 32.1,
            tire_pressure_fr: 32.0,
            source: 'fleetwise',
            tire_tread_fl: 6.6000000000000005,
            tire_tread_fr: 6.800000000000001,
            tire_tread_rl: 8.1,
            tire_tread_rr: 8.0,
            timestamp: 1793314944165,
          },
          // mkProps spreads second arg at top-level OverviewTabProps, so capabilities
          // and status override the defaults:
          { capabilities: nonLiveCaps() } as any,
        )}
      />,
    );
    const captionEl = screen.getByTestId('tire-last-known-caption');
    const caption = captionEl.textContent ?? '';
    // Must be "Last known reading · ..." — NOT a "Tread ..." line
    // F08 mutant: removes the showsLiveValues guard → tread code runs → "Tread 6.6 ..."
    expect(caption).toMatch(/Last known reading/i);
    expect(caption).not.toMatch(/Tread/i);
  });

  it('non-live car with telemetry pressure and snapshot: telemetry path wins over snapshot caption (F09b)', () => {
    // F09b: hasTelemetryReading is removed from the if condition → preferSnapshot takes
    // priority → snapshot path → caption = "as of 2026-01-15 · Tread 7 mm".
    // (This test was previously labelled F09 in cycle 2. The real F09 — snapshot caption
    // replaced by live tread in the else branch — is tested in
    // snapshot_branch_caption_unchanged_F09 below.)
    render(
      <OverviewTab
        {...mkProps(
          {
            tire_pressure_fl: 32.1,
            tire_pressure_fr: 32.0,
            timestamp: 1793314944165,
          },
          // Override capabilities + vehicle (with snapshot tires) at top-level:
          {
            capabilities: nonLiveCaps(),
            vehicle: {
              vin: 'MRDAZ01S0RC01ACSX',
              fuelType: 'electric',
              fuelLevel: 73,
              odometer: 37321,
              values: {
                tires: {
                  asOf: '2026-01-15',
                  basis: 'adp',
                  positions: {
                    FL: { pressurePsi: 33.0, treadDepthMm: 7.0, wearCategory: null, needsReplacement: null },
                    FR: { pressurePsi: 33.0, treadDepthMm: 7.0, wearCategory: null, needsReplacement: null },
                    RL: { pressurePsi: 33.0, treadDepthMm: 7.0, wearCategory: null, needsReplacement: null },
                    RR: { pressurePsi: 33.0, treadDepthMm: 7.0, wearCategory: null, needsReplacement: null },
                  },
                },
              },
            } as any,
          } as any,
        )}
      />,
    );
    const captionEl = screen.getByTestId('tire-last-known-caption');
    const caption = captionEl.textContent ?? '';
    // hasTelemetryReading=true → telemetry path → "Last known reading · ..."
    // F09b mutant: snapshot priority → "as of 2026-01-15 · Tread 7 · 7 · 7 · 7 mm"
    expect(caption).toMatch(/Last known reading/i);
    expect(caption).not.toMatch(/as of/i);
  });

  it('snapshot-only car: snapshot caption uses snapshot tread, not live tires*TreadDepth (F09)', () => {
    // F09: the else branch (snapshot path) must use snapshotTreadLine(), not latestTelemetry
    // tires*TreadDepth. A mutant replacing snapshotTreadLine with live tread logic would show
    // the live tread values (6.6/6.8/8.1/8.0) instead of the snapshot tread (7 mm).
    //
    // Setup: non-live car, NO pressure in latestTelemetry (→ hasTelemetryReading=false),
    // latestTelemetry has tires*TreadDepth with values different from snapshot tread.
    // Expected caption: "as of 2026-01-15 · Tread FL 7 · FR 7 · RL 7 · RR 7 mm"
    // F09 mutant: caption shows "6.6" (live tread) instead of "7" (snapshot tread).
    render(
      <OverviewTab
        {...mkProps(
          {
            // NO pressure → hasTelemetryReading=false → snapshot branch taken
            source: 'fleetwise',
            tire_tread_fl: 6.6,   // live tread, different from snapshot (7 mm)
            tire_tread_fr: 6.8,
            tire_tread_rl: 8.1,
            tire_tread_rr: 8.0,
            timestamp: 1793314944165,
          },
          {
            capabilities: nonLiveCaps(),
            vehicle: {
              vin: 'MRDAZ01S0RC01ACSX',
              fuelType: 'electric',
              fuelLevel: 73,
              odometer: 37321,
              values: {
                tires: {
                  asOf: '2026-01-15',
                  basis: 'adp',
                  positions: {
                    FL: { pressurePsi: 33.0, treadDepthMm: 7.0, wearCategory: null, needsReplacement: null },
                    FR: { pressurePsi: 33.0, treadDepthMm: 7.0, wearCategory: null, needsReplacement: null },
                    RL: { pressurePsi: 33.0, treadDepthMm: 7.0, wearCategory: null, needsReplacement: null },
                    RR: { pressurePsi: 33.0, treadDepthMm: 7.0, wearCategory: null, needsReplacement: null },
                  },
                },
              },
            } as any,
          } as any,
        )}
      />,
    );
    const captionEl = screen.getByTestId('tire-last-known-caption');
    const caption = captionEl.textContent ?? '';
    // Snapshot path: caption contains "as of [date]" and the snapshot tread (7 mm)
    expect(caption).toMatch(/as of/i);
    expect(caption).toMatch(/Tread/i);
    // Snapshot tread is 7; live tread is 6.6 — must NOT show live values
    expect(caption).not.toMatch(/6\.6/);
    expect(caption).toMatch(/7/);
  });
});

// ── W4: TirePanel presence check — FL=0 psi edge cases ───────────────────────
//
// Round 2 introduced `(telePressureFL ?? telePressureFR)` in hasTelemetryReading
// inside TirePanel, which returns 0 (falsy) when FL=0 and never falls through to FR.
// Fix: use `||` so a zero FL still checks FR.

describe('TirePanel W4: FL=0 psi does not hide a valid FR reading', () => {
  // Mutant result table:
  //   G3 TirePanel hasTelemetryReading || → ?? (revert fix) → CAUGHT (fl_zero_fr_32_shows_panel)
  //   G1 hasTelemetryReading back to != null in TirePanel   → CAUGHT (K1: non_live_fl0_row31_caption_date_not_recorded)
  //   G2 hasTireReading back to != null                     → CAUGHT (K2: fl0_only_grid_closes_to_2_columns)
  //
  // Why G1/G2 are NOT caught by fl_zero_fr_absent_no_panel:
  //   Under G2 (hasTireReading != null): (0 != null)=true → 3-col grid BUT TirePanel returns null
  //   (hasTelemetryReading stays false with correct ||) → tire-widget still absent → test passes ✗
  //   Under G1 (hasTelemetryReading != null): hasTireReading uses correct || → (0 || undefined)=false
  //   → TirePanel not called at all → tire-widget absent → test passes ✗
  //   Each check hides the other in the single-FL-0 scenario; separate tests are required (K1, K2).
  it('FL=0, FR=32 shows the tire panel (G3 catch: || → ?? would hide it)', () => {
    // With ?? fix reverted: (0 ?? 32) = 0 (falsy) → hasTelemetryReading=false → panel hidden
    // With || fix applied:  (0 || 32) = 32 (truthy) → hasTelemetryReading=true → panel shown
    render(
      <OverviewTab
        {...mkProps({
          tire_pressure_fl: 0,    // 0 psi (flat tire)
          tire_pressure_fr: 32,
          tire_pressure_rl: 32,
          tire_pressure_rr: 32,
          timestamp: 1793314944165,
        })}
      />,
    );
    expect(screen.getByTestId('tire-widget')).toBeDefined();
    // FR=32 must appear in the widget
    expect(captured.tirePressure?.tirePressure?.tire_fr).toBeCloseTo(32, 0);
  });

  it('FL=0, FR absent, no row-level, no snapshot: no panel', () => {
    // When FL=0 and no FR, no row-level reading, and no snapshot → no pressure at all.
    // Correct ||: (0 || undefined) = undefined → hasTelemetryReading=false → no panel.
    // Note: this does NOT catch G1 or G2 (see table above); K1 and K2 do.
    render(
      <OverviewTab
        {...mkProps({
          tire_pressure_fl: 0,    // FL=0, no other pressure
          timestamp: 1793314944165,
        })}
      />,
    );
    // No tire-widget: hasTelemetryReading should be false (no meaningful pressure reading)
    expect(screen.queryByTestId('tire-widget')).toBeNull();
  });

  // ── K2: G2 killer — grid closes to 2 columns when FL=0 only ─────────────
  it('K2 (G2 killer): FL=0 only, no row-level, no snapshot: grid closes up to 2 columns', () => {
    // G2 mutant (hasTireReading back to != null):
    //   (0 != null)=true → hasTireReading=true → ColumnLayout columns={3}
    //   → [class*="grid-columns-3"] present → test fails ✓
    // Correct (hasTireReading uses ||):
    //   (0 || undefined)=undefined → hasTireReading=false → columns={2}
    //   → [class*="grid-columns-2"] present, no grid-columns-3
    render(
      <OverviewTab
        {...mkProps({
          tire_pressure_fl: 0,
          timestamp: 1793314944165,
        })}
      />,
    );
    expect(screen.queryByTestId('tire-widget')).toBeNull();
    expect(document.querySelector('[class*="grid-columns-3"]')).toBeNull();
    expect(document.querySelector('[class*="grid-columns-2"]')).not.toBeNull();
  });

  // ── K1: G1 killer — non-live + row-level FL=31 gets "date not recorded" caption ─
  it('K1 (G1 killer): non-live, telemetry FL=0 with timestamp, row-level FL=31: caption is "date not recorded"', () => {
    // hasTireReading: vehicle.tire_pressure_fl=31 → true (TirePanel mounts for both G1 and correct code)
    // Correct hasTelemetryReading (||): (0 || undefined)=undefined → false
    //   → no telemetry path → caption = 'Last known reading · date not recorded'
    // G1 hasTelemetryReading (!= null): (0 != null)=true → true
    //   → telemetry path → caption = 'Last known reading · ' + epochToDate(ts).toLocaleDateString()
    //   → caption contains a date, not "date not recorded" → test fails ✓
    render(
      <OverviewTab
        {...mkProps(
          { tire_pressure_fl: 0, timestamp: 1793314944165 },
          {
            capabilities: nonLiveCaps(),
            vehicle: {
              vin: 'MRDAZ01S0RC01ACSX',
              fuelType: 'electric',
              fuelLevel: 73,
              odometer: 37321,
              tire_pressure_fl: 31,
              values: {},
            } as any,
          } as any,
        )}
      />,
    );
    expect(screen.getByTestId('tire-widget')).toBeDefined();
    expect(captured.tirePressure?.tirePressure?.tire_fl).toBe(psiToKpa(31));  // row PSI → kPa
    expect(screen.getByTestId('tire-last-known-caption').textContent).toBe(
      'Last known reading · date not recorded',
    );
  });
});

// ── VSS 6.1 (3D.4 U6, D11): the same tire reads the same PSI before and after ──
// Before the switch a FleetWise row carried 32.0 PSI; after it the car sends
// tire_pressure_* in kPa. Either way the widget (which shows kpaToPsi(x).toFixed(1))
// must get a value it prints as "32.0".
// Mutants: PSI history passed to the widget unconverted → "4.6" → caught;
// live kPa converted again as if PSI → "220.6" → caught.
describe('TirePanel: VSS 6.1 units', () => {
  const shown = (kpa: number | undefined) => (kpa == null ? 'N/A' : (kpa / 6.894757293168361).toFixed(1));

  it('pre-switch row in PSI and post-switch live kPa give the widget the same reading', () => {
    render(<OverviewTab {...mkProps({ tiresFLPressure: 32.0, tiresFRPressure: 31.8, timestamp: 1793314944165 })} />);
    const before = captured.tirePressure?.tirePressure;
    render(
      <OverviewTab
        {...mkProps({ source: 'fleetwise', tire_pressure_fl: 220.6, tire_pressure_fr: 219.3, timestamp: 1793314944165 })}
      />,
    );
    const after = captured.tirePressure?.tirePressure;
    expect([shown(before?.tire_fl), shown(before?.tire_fr)]).toEqual(['32.0', '31.8']);
    expect([shown(after?.tire_fl), shown(after?.tire_fr)]).toEqual(['32.0', '31.8']);
  });

  it('a vehicle-row PSI reading is passed as kPa', () => {
    render(
      <OverviewTab
        {...mkProps(null, { vin: 'V', fuelType: 'electric', tire_pressure_fl: 32.0, values: {} } as any)}
      />,
    );
    expect(shown(captured.tirePressure?.tirePressure?.tire_fl)).toBe('32.0');
  });
});
