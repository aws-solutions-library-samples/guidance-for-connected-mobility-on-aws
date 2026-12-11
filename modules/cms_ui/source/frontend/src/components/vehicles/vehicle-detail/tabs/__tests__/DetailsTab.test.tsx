// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia D3 / Task 4.3: the Details tab holds the
// information grid, the OEM1 panel, the Connected Services card and, for an
// onboard vehicle, the data-collection campaigns with their three-state alert.

import React from 'react';
import { render, screen, within, act } from '@testing-library/react';
import type { VehicleMetadata } from '../../vehicleDetailTypes';
import type { VehicleCapabilities } from '../../vehicleCapabilities';
import type { LocationsRead } from '@/components/rebalancing/rebalanceSource';

const captured: Record<string, any> = {};
vi.mock('@/components/rebalancing/rebalanceSource', () => ({
  fetchMoves: vi.fn(),
  fetchLocations: vi.fn(),
}));
import { fetchMoves as mockFetchMovesRaw } from '@/components/rebalancing/rebalanceSource';
const mockFetchMoves = vi.mocked(mockFetchMovesRaw);

vi.mock('@/components/vehicles/vehicle-detail/ConnectedServicesCard', () => ({
  default: (p: any) => {
    captured.card = p;
    return <div data-testid="cs-card" />;
  },
}));
vi.mock('@/components/vehicles/vehicle-detail/VehicleCampaignsTable', () => ({
  default: (p: any) => {
    captured.campaigns = p;
    return <div data-testid="campaigns-table" />;
  },
}));
vi.mock('@/components/vehicles/vehicle-detail/OEM1EnrollmentPanel', () => ({
  default: (p: any) => {
    captured.oem1 = p;
    return <div data-testid="oem1-panel" />;
  },
}));
vi.mock('@/components/vehicles/vehicle-detail/ConnectivityPanelSection', () => ({
  default: (p: any) => {
    captured.connectivity = p;
    return <div data-testid="connectivity-panel-section" />;
  },
}));
vi.mock('@/components/vehicles/vehicle-detail/EnrollmentStatusSection', () => ({ VehicleStatusBadge: () => <span /> }));

import DetailsTab, { CAMPAIGN_MISSING_TEXT, CAMPAIGN_UNKNOWN_TEXT } from '../DetailsTab';

function vehicle(extra: Partial<VehicleMetadata> = {}): VehicleMetadata {
  return { vin: 'VIN-1', make: 'Meridian', model: 'Trailwind', year: 2023, fleetId: 'F1', fleetName: 'Fleet One', ...extra } as VehicleMetadata;
}

test('an onboard vehicle shows campaigns, and the table gets the write gate', () => {
  render(<DetailsTab vehicleId="V-1" vehicle={vehicle({ classification: 'onboard', hasCampaign: true })} isOEM1={false} canRefreshOEM1={false} canWrite={false} locations={null} />);
  expect(screen.getByTestId('campaigns-table')).toBeInTheDocument();
  expect(captured.campaigns).toEqual({ vehicleId: 'VIN-1', canWrite: false });
  expect(captured.card).toEqual({ vin: 'VIN-1', fleetId: 'F1', mode: 'staleEnrollmentOnly' });
  expect(screen.queryByTestId('campaign-missing-alert')).toBeNull();
  expect(screen.queryByTestId('campaign-unknown-alert')).toBeNull();
});

test('an offboard vehicle shows no campaigns and the full Connected Services card', () => {
  render(<DetailsTab vehicleId="V-1" vehicle={vehicle({ classification: 'offboard', hasCampaign: false })} isOEM1={false} canRefreshOEM1={false} canWrite={true} locations={null} />);
  expect(screen.queryByTestId('campaigns-table')).toBeNull();
  expect(screen.queryByTestId('campaign-missing-alert')).toBeNull();
  expect(captured.card.mode).toBe('full');
});

test.each([
  [false, 'campaign-missing-alert', CAMPAIGN_MISSING_TEXT],
  [null, 'campaign-unknown-alert', CAMPAIGN_UNKNOWN_TEXT],
] as const)('hasCampaign=%s on an onboard vehicle shows %s', (hasCampaign, testId, text) => {
  // Both states require conditions 1-2 (cert + FWE path): hasCampaign=false for the
  // warning (decision 7), and hasCampaign=null for the info alert (S1 ruling).
  const extra = { hasCertificate: true, liveTier: { onRoster: true, mode: 'fwe' as const } };
  render(<DetailsTab vehicleId="V-1" vehicle={vehicle({ classification: 'onboard', hasCampaign, ...extra })} isOEM1={false} canRefreshOEM1={false} canWrite={true} locations={null} />);
  expect(screen.getByTestId(testId).textContent).toContain(text);
  const other = testId === 'campaign-missing-alert' ? 'campaign-unknown-alert' : 'campaign-missing-alert';
  expect(screen.queryByTestId(other)).toBeNull();
});

test('an OEM1 vehicle gets the OEM1 panel with the refresh gate', () => {
  render(<DetailsTab vehicleId="V-1" vehicle={vehicle({ classification: 'offboard' })} isOEM1={true} canRefreshOEM1={true} canWrite={true} locations={null} />);
  expect(screen.getByTestId('oem1-panel')).toBeInTheDocument();
  expect(captured.oem1.canRefresh).toBe(true);
  expect(captured.oem1.vin).toBe('VIN-1');
});

// ── W2: capability gate for move history (R3 mutant: DetailsTab drops showMoveHistory prop) ──
// Delivery and unknown fleet types have capabilities.showMoveHistory=false.
// Even when the /locations route returns rebalancing:true (rental-looking),
// the tab must not show "Move history" and must not call /moves.
// R3 in run_mutants.py deletes `showMoveHistory={capabilities?.showMoveHistory}` from
// DetailsTab; with VLM's new gate (=== true), the location-in-details rental test catches it.
// These tests assert the behavioral property independently.

/** Minimal rental-looking locations read (rebalancing:true) to exercise the gate. */
const RENTAL_LIKE_LOCS: LocationsRead = {
  state: 'data',
  fleetId: 'F1',
  rebalancing: true,
  locations: [
    {
      locationId: 'L1', name: 'Hub 1', metro: null, district: null, locationType: 'depot',
      latitude: null, longitude: null, parkingSpaces: null, assignedVehicles: null, createdAt: null,
    },
  ],
  cachedAt: null,
};

function deliveryCaps(): VehicleCapabilities {
  const ENABLED = { enabled: true, reason: null };
  return {
    fleetKind: 'delivery',
    liveState: 'history-only',
    canWrite: true,
    showsLiveValues: false,
    liveActionsReason: "This vehicle isn't sending live data.",
    showMoveHistory: false,
    remoteCommands: { enabled: false, reason: "..." },
    liveDiagnostics: { enabled: false, reason: "..." },
    scheduleService: ENABLED,
    moveFleet: ENABLED,
    unenroll: { enabled: false, reason: "..." },
    // Start/Stop agent is the page header's, not this tab's; it doesn't read these two.
    offersAgent: false,
    agent: { action: 'start', enabled: false, reason: 'not offered' },
  };
}

function unknownCaps(): VehicleCapabilities {
  return { ...deliveryCaps(), fleetKind: 'unknown' };
}

beforeEach(() => { mockFetchMoves.mockResolvedValue({ state: 'data', fleetId: 'F1', rows: [], nextToken: null }); });

test('W2 delivery fleet with rebalancing=true locations: no Move history, /moves never fetched', async () => {
  render(<DetailsTab
    vehicleId="V-1"
    vehicle={vehicle({ classification: 'onboard', hasCampaign: null })}
    isOEM1={false}
    canRefreshOEM1={false}
    canWrite={true}
    locations={RENTAL_LIKE_LOCS}
    capabilities={deliveryCaps()}
  />);
  const section = await screen.findByTestId('vehicle-location-section');
  expect(within(section).queryByText('Move history')).toBeNull();
  await act(async () => {});
  expect(mockFetchMoves).not.toHaveBeenCalled();
});

test('W2 unknown fleet type with rebalancing=true locations: no Move history, /moves never fetched', async () => {
  render(<DetailsTab
    vehicleId="V-1"
    vehicle={vehicle({ classification: 'onboard', hasCampaign: null })}
    isOEM1={false}
    canRefreshOEM1={false}
    canWrite={true}
    locations={RENTAL_LIKE_LOCS}
    capabilities={unknownCaps()}
  />);
  const section = await screen.findByTestId('vehicle-location-section');
  expect(within(section).queryByText('Move history')).toBeNull();
  await act(async () => {});
  expect(mockFetchMoves).not.toHaveBeenCalled();
});

// ── C1: fuel vs charge — non-electric cars use top-level fuelLevel ───────────
// Probe shapes (PR3): gasoline/hybrid with fuelLevel 40; after fix, Details shows 40%.
describe('C1: non-electric cars show fuelLevel, not values.batteryCharge (Details)', () => {
  it('gasoline car (fuelLevel 40, batteryCharge null): Fuel shows 40%', () => {
    const { container } = render(<DetailsTab vehicleId="V-1"
      vehicle={vehicle({ fuelType: 'gasoline', fuelLevel: 40, snapshotStatus: 'ok',
        values: { batteryCharge: { value: null, asOf: null, basis: null } } as any })}
      isOEM1={false} canRefreshOEM1={false} canWrite={false} locations={null} />);
    // old code: batteryCharge.value null → "No reading yet"; fix: fuelLevel 40 → "40%"
    expect(container.textContent).toContain('40%');
  });

  it('hybrid car (fuelLevel 40, batteryCharge 80): Fuel shows 40% (fuel), not 80% (charge)', () => {
    const { container } = render(<DetailsTab vehicleId="V-1"
      vehicle={vehicle({ fuelType: 'hybrid', fuelLevel: 40, snapshotStatus: 'ok',
        values: { batteryCharge: { value: 80, asOf: '2025-10-21', basis: 'history' } } as any })}
      isOEM1={false} canRefreshOEM1={false} canWrite={false} locations={null} />);
    expect(container.textContent).toContain('40%');
    expect(container.textContent).not.toContain('80%');
  });
});

// W3: legacy dataSource values map to the same labels as their new counterparts.
// Mutation: "match only 'cloud-telemetry' literally" → 'cloud-oem1' shows raw string, not label
//   → first test fails ('Carmaker cloud feed' absent); similarly for 'onboard-fwe'.
test.each([
  ['vehicle-telemetry', 'Onboard device'],
  ['onboard-fwe', 'Onboard device'],           // legacy onboard value
  ['cloud-telemetry', 'Carmaker cloud feed'],
  ['cloud-oem1', 'Carmaker cloud feed'],        // legacy cloud value
] as const)('Connection type: dataSource=%s → "%s"', (dataSource, expected) => {
  render(<DetailsTab vehicleId="V-1" vehicle={vehicle({ dataSource })} isOEM1={false} canRefreshOEM1={false} canWrite={false} locations={null} />);
  const el = screen.getByTestId('connection-type');
  expect(el.textContent).toBe(expected);
});

// ── Connectivity panel gets the page's live state ────────────────────────────
// issues/2026-10-28-connectivity-panel-history-only-state: the panel shows the
// platform's session state only for Live / Live, off duty cars, so the tab must
// hand it the page's one live state (capabilities.liveState), and fail safe to
// History only when capabilities are missing.
describe('Connectivity panel live state', () => {
  test.each(['live', 'live-off-duty', 'history-only'] as const)(
    'capabilities.liveState %s reaches the connectivity section',
    (liveState) => {
      delete captured.connectivity;
      render(<DetailsTab vehicleId="V-1" vehicle={vehicle({ classification: 'onboard' })} isOEM1={false}
        canRefreshOEM1={false} canWrite={true} locations={null}
        capabilities={{ ...deliveryCaps(), liveState }} />);
      expect(screen.getByTestId('connectivity-panel-section')).toBeInTheDocument();
      expect(captured.connectivity).toEqual({ vehicleId: 'V-1', liveState });
    },
  );

  test('no capabilities: the section is told History only', () => {
    delete captured.connectivity;
    render(<DetailsTab vehicleId="V-1" vehicle={vehicle({ classification: 'onboard', connectionStatus: 'connected', liveTier: { onRoster: true } } as any)}
      isOEM1={false} canRefreshOEM1={false} canWrite={true} locations={null} />);
    expect(captured.connectivity).toEqual({ vehicleId: 'V-1', liveState: 'history-only' });
  });
});
