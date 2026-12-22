// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Render tests: header attention pill and Details campaign-missing alert for
// vehicle-contract-5.1.json fixture cases a-f, plus synthesised MQTT-direct
// and off-roster FWE cases (decisions 2026-10-24 ~15:40Z, page C1 + W4).

import React from 'react';
import { render } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { AttentionRow, computeAttentionItems } from '../VehicleDetailHeader';
import DetailsTab from '../tabs/DetailsTab';
import { vehicleTelemetryCampaign } from '../vehicleStatus';
import type { VehicleMetadata } from '../vehicleDetailTypes';
import fixture from '../../__fixtures__/vehicle-contract-5.1.json';

vi.mock('@/components/vehicles/vehicle-detail/VehicleCampaignsTable', () => ({ default: () => null }));
vi.mock('@/components/vehicles/vehicle-detail/OEM1EnrollmentPanel', () => ({ default: () => null }));
vi.mock('@/components/vehicles/vehicle-detail/ConnectedServicesCard', () => ({ default: () => null }));
vi.mock('@/components/vehicles/vehicle-detail/ConnectivityPanelSection', () => ({ default: () => null }));
vi.mock('@/components/vehicles/shared/classification-badge', () => ({ ClassificationBadge: () => null }));
vi.mock('@/components/vehicles/vehicle-detail/EnrollmentStatusSection', () => ({ VehicleStatusBadge: () => null }));

type FixtureKey = keyof typeof fixture;

function car(k: FixtureKey): VehicleMetadata {
  return fixture[k] as unknown as VehicleMetadata;
}

/** Build the telemetryCampaign input using the page's exported function (W1). */
function pillInput(v: VehicleMetadata): boolean | null | undefined {
  return vehicleTelemetryCampaign(v);
}

// ── Fixture cases a-f: none has hasCertificate:true, so pill must not show ───

const NO_PILL_CASES: Array<[string, FixtureKey]> = [
  ['(a) history-only', 'a_history_only'],
  ['(b) live FWE fresh (no cert)', 'b_live_fwe_fresh'],
  ['(c) onboard stale (no cert)', 'c_onboard_stale'],
  ['(d) cloud feed (offboard)', 'd_cloud_feed'],
  ['(e) no snapshot (no cert)', 'e_no_snapshot'],
  ['(f) snapshot error (no cert)', 'f_snap_error'],
];

describe('header attention: pill must not show for fixture cases a-f', () => {
  it.each(NO_PILL_CASES)('%s', (_label, key) => {
    const v = car(key);
    const items = computeAttentionItems({
      faults: { critical: 0, high: 0 },
      recalls: { known: false } as never,
      telemetryCampaign: pillInput(v),
      maintenanceDue: 0,
    });
    expect(items.map((i) => i.testId)).not.toContain('attention-telemetry-missing');
  });
});

describe('DetailsTab: campaign-missing-alert must not show for fixture cases a-f', () => {
  it.each(NO_PILL_CASES)('%s', (_label, key) => {
    const { queryByTestId } = render(
      <DetailsTab vehicleId="X" vehicle={car(key)} isOEM1={false} canRefreshOEM1={false} canWrite={false} locations={null} />,
    );
    expect(queryByTestId('campaign-missing-alert')).toBeNull();
  });
});

// ── MQTT-direct car with a certificate: no FWE path → no pill ────────────────

const MQTT_CERT: VehicleMetadata = {
  ...(car('c_onboard_stale') as VehicleMetadata),
  hasCertificate: true,
  liveTier: { onRoster: true, mode: 'mqtt_direct' },
  onboardLastMsgSource: 'mqtt_direct',
};

describe('MQTT-direct car with certificate', () => {
  it('header: no pill (not an FWE path)', () => {
    const items = computeAttentionItems({
      faults: { critical: 0, high: 0 },
      recalls: { known: false } as never,
      telemetryCampaign: pillInput(MQTT_CERT),
      maintenanceDue: 0,
    });
    expect(items.map((i) => i.testId)).not.toContain('attention-telemetry-missing');
  });

  it('Details: no campaign-missing-alert', () => {
    const { queryByTestId } = render(
      <DetailsTab vehicleId="X" vehicle={MQTT_CERT} isOEM1={false} canRefreshOEM1={false} canWrite={false} locations={null} />,
    );
    expect(queryByTestId('campaign-missing-alert')).toBeNull();
  });
});

// ── Off-roster FWE car: fleetwise evidence + cert + no campaign → pill ────────

const OFF_ROSTER_FWE: VehicleMetadata = {
  ...(car('a_history_only') as VehicleMetadata),
  hasCertificate: true,
  liveTier: { onRoster: false, mode: null },
  onboardLastMsgSource: 'fleetwise',
  hasCampaign: false,
};

describe('off-roster FWE car (cert + fleetwise source + no campaign)', () => {
  it('header: pill shows', () => {
    const items = computeAttentionItems({
      faults: { critical: 0, high: 0 },
      recalls: { known: false } as never,
      telemetryCampaign: pillInput(OFF_ROSTER_FWE),
      maintenanceDue: 0,
    });
    expect(items.map((i) => i.testId)).toContain('attention-telemetry-missing');
  });

  it('Details: campaign-missing-alert shows', () => {
    const { queryByTestId } = render(
      <DetailsTab vehicleId="X" vehicle={OFF_ROSTER_FWE} isOEM1={false} canRefreshOEM1={false} canWrite={false} locations={null} />,
    );
    expect(queryByTestId('campaign-missing-alert')).not.toBeNull();
  });
});
