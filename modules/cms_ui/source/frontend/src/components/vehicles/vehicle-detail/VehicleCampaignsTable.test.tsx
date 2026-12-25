// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for T6.2b: VehicleCampaignsTable per-car labels (D6 carStatus) and
// campaign assign skipped-reason display.
//
// MUSTs:
//   M1: carStatus data shown per campaign (syncStatus from status table, not row fields)
//   M2: NOT_SENT reason code and text shown when status is NOT_SENT
//   M3: Vehicle models column shows "All models" / pin / legacy label
//   M4: Assign skipped reason shown when vehicleId appears in assign response `skipped`
//
// Mutants (documented at the test that catches each):
//   MUTANT-1: carStatus ignored (row fields only) → M1 test fails
//   MUTANT-2: NOT_SENT reason not shown → M2 test fails
//   MUTANT-3: skipped assign reported as success (getSkipError returns null always) → M4 test fails
//   MUTANT-4: pin hidden in Vehicle models column → M3 pin test fails

import React from 'react';
import { render, screen, waitFor, act, fireEvent } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import * as fs from 'fs';
import * as path from 'path';
import { authFetch } from '../../../utils/authFetch';
import VehicleCampaignsTable, {
  vehicleModelsLabel,
  carStatusSyncLabel,
  carStatusIndicatorType,
  getSkipError,
} from './VehicleCampaignsTable';

vi.mock('../../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://api.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

const mockAuthFetch = vi.mocked(authFetch);

// Load contract fixtures
const CONTRACT = JSON.parse(
  fs.readFileSync(
    path.resolve(
      __dirname,
      '../../../../../../../../services/data_processing/tests/fixtures/contract_2c_reads.json',
    ),
    'utf8',
  ),
);

const CONTRACT_ASSIGN = JSON.parse(
  fs.readFileSync(
    path.resolve(
      __dirname,
      '../../../../../../../../services/data_processing/tests/fixtures/contract_2c_assign.json',
    ),
    'utf8',
  ),
);

function makeResponse(body: unknown, ok = true) {
  return { ok, status: ok ? 200 : 400, json: async () => body } as unknown as Response;
}

function setupRender(campaignsBody: unknown) {
  mockAuthFetch.mockResolvedValueOnce(makeResponse(campaignsBody));
  mockAuthFetch.mockResolvedValueOnce(makeResponse({ signals: [] }));
}

beforeEach(() => {
  mockAuthFetch.mockReset();
});

// ---------------------------------------------------------------------------
// Unit: vehicleModelsLabel
// ---------------------------------------------------------------------------

describe('vehicleModelsLabel', () => {
  it('returns "All models" when no pin or decoderManifestId', () => {
    expect(vehicleModelsLabel({})).toBe('All models');
  });

  // Retire D8 (mutant L1 → fails): a retired base is a legacy value like any other.
  it('returns the legacy label for a retired base', () => {
    expect(vehicleModelsLabel({ decoderManifestId: 'retired-base-v1' }))
      .toBe('Legacy manifest retired-base-v1 (not sent; set a model restriction)');
  });

  // MUTANT-4: if restrictToDecoderManifest is ignored, returns "All models" → FAIL
  it('returns "Only cars using <pin>" for pinned campaign', () => {
    expect(vehicleModelsLabel({ restrictToDecoderManifest: 'meridian-azimuth-v1' }))
      .toBe('Only cars using meridian-azimuth-v1');
  });

  it('returns legacy label for other decoderManifestId values', () => {
    expect(vehicleModelsLabel({ decoderManifestId: 'retired-base-v0' }))
      .toBe('Legacy manifest retired-base-v0 (not sent; set a model restriction)');
  });
});

// ---------------------------------------------------------------------------
// Unit: carStatusSyncLabel
// ---------------------------------------------------------------------------

describe('carStatusSyncLabel', () => {
  it('returns syncStatus as text for non-NOT_SENT', () => {
    const r = carStatusSyncLabel({ syncStatus: 'HEALTHY', decoderManifestSyncId: 'dms-abc' });
    expect(r.text).toBe('HEALTHY');
    expect(r.detail).toContain('dms-abc');
  });

  // MUTANT-2: if syncReason not included in text, won't match → FAIL
  it('shows full NOT_SENT reason text', () => {
    const r = carStatusSyncLabel({
      syncStatus: 'NOT_SENT',
      syncReason: 'RESTRICTED: restricted to meridian-azimuth-v1; this car uses meridian-zephyr-v1',
    });
    expect(r.text).toContain('Not sent:');
    expect(r.text).toContain('RESTRICTED: restricted to meridian-azimuth-v1; this car uses meridian-zephyr-v1');
  });

  // Retire D3: manifestFallback is no longer written; an old item that still carries it shows no fallback.
  it('does not show a historical manifestFallback', () => {
    const old = { syncStatus: 'HEALTHY', decoderManifestSyncId: 'sid-x', manifestFallback: 'baseline-ptr' };
    const r = carStatusSyncLabel(old as Parameters<typeof carStatusSyncLabel>[0]);
    expect(r.detail).toContain('sid-x');
    expect(r.detail).not.toContain('baseline-ptr');
    expect(r.detail).not.toContain('fallback');
  });

  it('includes undecodableSignals in detail when non-empty', () => {
    const r = carStatusSyncLabel({ syncStatus: 'HEALTHY', undecodableSignals: [42, 99] });
    expect(r.detail).toContain('42');
    expect(r.detail).toContain('99');
  });

  it('omits detail when no manifest and no undecodable signals', () => {
    const r = carStatusSyncLabel({ syncStatus: 'HEALTHY', undecodableSignals: [] });
    expect(r.detail).toBeUndefined();
  });

  // Fix Group 4 (spec 2026-12-23-campaign-schedule): an expired row the car dropped is labelled, not raw.
  it('labels EXPIRED "Expired: not collecting"', () => {
    expect(carStatusSyncLabel({ syncStatus: 'EXPIRED' }).text).toBe('Expired: not collecting');
  });
});

// ---------------------------------------------------------------------------
// Unit: getSkipError
// MUTANT-3: if getSkipError always returns null, the error string is never set → FAIL
// ---------------------------------------------------------------------------

describe('carStatusIndicatorType', () => {
  it.each([
    ['HEALTHY', 'success'], ['IN_SYNC', 'success'], ['NOT_SENT', 'stopped'], ['EXPIRED', 'stopped'],
    ['PENDING', 'loading'], ['MISSING', 'info'], [undefined, 'info'],
  ])('%s → %s', (status, type) => {
    expect(carStatusIndicatorType(status as string | undefined)).toBe(type);
  });
});

describe('getSkipError', () => {
  it('returns null when vehicleId not in skipped', () => {
    const result = getSkipError('VIN-A', [{ vehicleId: 'VIN-B', reason: 'RESTRICTED: ...' }]);
    expect(result).toBeNull();
  });

  // MUTANT-3: if find() is replaced with () => undefined or logic removed → result is null → FAIL
  it('returns formatted error when vehicleId is in skipped', () => {
    const skipped = CONTRACT_ASSIGN.skipped; // [{vehicleId:'VIN-B', code:'RESTRICTED', reason:'RESTRICTED: restricted to ...'}]
    const result = getSkipError('VIN-B', skipped);
    expect(result).not.toBeNull();
    expect(result).toContain('Skipped:');
    expect(result).toContain('RESTRICTED');
    expect(result).toContain('meridian-azimuth-v1');
  });

  it('uses code as fallback when reason is absent', () => {
    const result = getSkipError('VIN-X', [{ vehicleId: 'VIN-X', code: 'NO_DECODABLE_SIGNALS' }]);
    expect(result).toBe('Skipped: NO_DECODABLE_SIGNALS');
  });
});

// ---------------------------------------------------------------------------
// M1: carStatus rendered from contract fixture (not from row-level fields)
// MUTANT-1: if carStatus is ignored, the HEALTHY status coming from carStatus map
//   is never rendered; the row has no syncStatus → different/missing text → FAIL
// ---------------------------------------------------------------------------

describe('M1: carStatus data rendered per campaign', () => {
  it('shows HEALTHY from carStatus when campaign row has no syncStatus', async () => {
    const vehicleQuery = CONTRACT.vehicle_query;
    // Campaign row has campaignId CAMP-GPS-1 but NO syncStatus/syncReason
    const row = {
      campaignId: 'CAMP-GPS-1',
      campaignName: 'gps',
      targetArn: 'vehicle:VIN-TEST',
      status: 'RUNNING',
    };
    setupRender({ campaigns: [row], carStatus: vehicleQuery.carStatus });

    render(<VehicleCampaignsTable vehicleId="VIN-TEST" canWrite={false} />);

    await waitFor(() => {
      // "HEALTHY" can only come from carStatus[CAMP-GPS-1].syncStatus
      expect(screen.getByText(/HEALTHY/)).toBeDefined();
    });
  });

  it('renders decoderManifestSyncId from carStatus in Sync column', async () => {
    const vehicleQuery = CONTRACT.vehicle_query;
    const row = {
      campaignId: 'CAMP-GPS-1',
      campaignName: 'gps',
      targetArn: 'vehicle:VIN-TEST',
      status: 'RUNNING',
    };
    setupRender({ campaigns: [row], carStatus: vehicleQuery.carStatus });

    render(<VehicleCampaignsTable vehicleId="VIN-TEST" canWrite={false} />);

    await waitFor(() => {
      // "dms-abc" is the decoderManifestSyncId from carStatus
      expect(screen.getByText(/dms-abc/)).toBeDefined();
    });
  });
});

// ---------------------------------------------------------------------------
// M2: NOT_SENT reason code and text rendered
// MUTANT-2: if syncReason not included in display, text won't match → FAIL
// ---------------------------------------------------------------------------

describe('M2: NOT_SENT reason shown in Sync column', () => {
  it('shows RESTRICTED reason text from carStatus', async () => {
    const row = {
      campaignId: 'CAMP-RESTR-1',
      campaignName: 'restricted-campaign',
      targetArn: 'vehicle:VIN-B',
      status: 'RUNNING',
    };
    const carStatusMap = {
      'CAMP-RESTR-1': {
        syncStatus: 'NOT_SENT',
        syncReason: 'RESTRICTED: restricted to meridian-azimuth-v1; this car uses meridian-zephyr-v1',
        decoderManifestSyncId: 'meridian-zephyr-v1@00000086204a',
        undecodableSignals: [],
      },
    };
    setupRender({ campaigns: [row], carStatus: carStatusMap });

    render(<VehicleCampaignsTable vehicleId="VIN-B" canWrite={false} />);

    await waitFor(() => {
      expect(screen.getByText(/Not sent: RESTRICTED/)).toBeDefined();
      expect(screen.getByText(/restricted to meridian-azimuth-v1/)).toBeDefined();
    });
  });

  it('shows undecodable signals detail from carStatus when non-empty', async () => {
    const row = {
      campaignId: 'CAMP-UNDEC',
      campaignName: 'undec-campaign',
      targetArn: 'vehicle:VIN-C',
      status: 'RUNNING',
    };
    const carStatusMap = {
      'CAMP-UNDEC': {
        syncStatus: 'HEALTHY',
        syncReason: null,
        decoderManifestSyncId: 'sid-y',
        undecodableSignals: [101, 202],
      },
    };
    setupRender({ campaigns: [row], carStatus: carStatusMap });

    render(<VehicleCampaignsTable vehicleId="VIN-C" canWrite={false} />);

    await waitFor(() => {
      expect(screen.getByText(/101/)).toBeDefined();
      expect(screen.getByText(/202/)).toBeDefined();
    });
  });
});

// ---------------------------------------------------------------------------
// M3: Vehicle models column
// MUTANT-4: if pin hidden, "Only cars using …" → "All models" → FAIL
// ---------------------------------------------------------------------------

describe('M3: Vehicle models column renders correct label', () => {
  it('shows "All models" for unpinned campaign', async () => {
    const row = {
      campaignId: 'CAMP-ALLM',
      campaignName: 'all-models-campaign',
      targetArn: 'vehicle:VIN-X',
      status: 'RUNNING',
    };
    setupRender({ campaigns: [row], carStatus: {} });

    render(<VehicleCampaignsTable vehicleId="VIN-X" canWrite={false} />);

    await waitFor(() => {
      expect(screen.getByText('All models')).toBeDefined();
    });
  });

  it('shows "Only cars using <pin>" for pinned campaign', async () => {
    const row = {
      campaignId: 'CAMP-PIN',
      campaignName: 'pinned-campaign',
      targetArn: 'vehicle:VIN-X',
      status: 'RUNNING',
      restrictToDecoderManifest: 'meridian-azimuth-v1',
    };
    setupRender({ campaigns: [row], carStatus: {} });

    render(<VehicleCampaignsTable vehicleId="VIN-X" canWrite={false} />);

    await waitFor(() => {
      expect(screen.getByText('Only cars using meridian-azimuth-v1')).toBeDefined();
    });
  });

  it('shows legacy manifest label for pre-2c decoderManifestId', async () => {
    const row = {
      campaignId: 'CAMP-LEG',
      campaignName: 'legacy-campaign',
      targetArn: 'vehicle:VIN-X',
      status: 'RUNNING',
      decoderManifestId: 'retired-base-v0',
    };
    setupRender({ campaigns: [row], carStatus: {} });

    render(<VehicleCampaignsTable vehicleId="VIN-X" canWrite={false} />);

    await waitFor(() => {
      expect(screen.getByText(/Legacy manifest retired-base-v0/)).toBeDefined();
    });
  });
});

// ---------------------------------------------------------------------------
// M4: getSkipError integration with CONTRACT_ASSIGN fixture
// MUTANT-3: if getSkipError always returns null → error not shown → test fails
// ---------------------------------------------------------------------------

describe('M4: assign skipped reason via contract fixture', () => {
  it('extracts skipped reason for VIN-B from contract_2c_assign skipped array', () => {
    // Uses the exact fixture the backend generates
    const result = getSkipError('VIN-B', CONTRACT_ASSIGN.skipped);
    expect(result).not.toBeNull();
    expect(result).toContain('Skipped:');
    // The contract has reason: "RESTRICTED: restricted to meridian-azimuth-v1; this car uses meridian-windrose-v1"
    expect(result).toContain('restricted to meridian-azimuth-v1');
    expect(result).toContain('this car uses meridian-windrose-v1');
  });

  it('returns null for a vehicle not in the skipped list', () => {
    // VIN-A was assigned successfully in the fixture
    const result = getSkipError('VIN-A', CONTRACT_ASSIGN.skipped);
    expect(result).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// carStatus-only rows: contract_2c_reads.json vehicle_query verbatim
// Updated for FG18.1b: fleet-wide rows now come from fleetWideCampaigns, not
// from bare carStatus keys.  The fixture's vehicle_query now has
// fleetWideCampaigns: [{campaignId:'CAMP-GPS-1', campaignName:'gps', status:'RUNNING'}].
// Mutant: "fleet-wide row dropped (built from bare carStatus key again)" → table
//   row shows stale carStatus-only content or is absent → FAIL on 'gps' or badge check.
// ---------------------------------------------------------------------------

describe('carStatus-only rows rendered from verbatim vehicle_query fixture', () => {
  it('shows row name and sync manifest for CAMP-GPS-1 from fleetWideCampaigns when campaigns is empty', async () => {
    // Use the fixture VERBATIM — campaigns:[] plus fleetWideCampaigns carrying the gps row.
    const vehicleQuery = CONTRACT.vehicle_query;
    setupRender(vehicleQuery);

    render(<VehicleCampaignsTable vehicleId="VIN-TEST" canWrite={false} />);

    await waitFor(() => {
      // campaignName from fleetWideCampaigns: 'gps'
      expect(screen.getByText('gps')).toBeDefined();
      // The decoderManifestSyncId from carStatus appears in the Sync column detail
      expect(screen.getByText(/dms-abc/)).toBeDefined();
      // Fleet-wide badge in Source column
      expect(screen.getByText('Fleet-wide')).toBeDefined();
    });
  });
});

// ---------------------------------------------------------------------------
// m4: component-level test that assignCampaign wires skipped through to the UI
// m4 wiring check: if assignCampaign ignores skipped (never calls getSkipError or
//   discards its result), the assignError state is never set → no error shown → FAIL
// ---------------------------------------------------------------------------

describe('m4: component-level assign skipped wiring', () => {
  it('shows skip reason in assign Alert when API returns skipped for this vehicle', async () => {
    const template: any = {
      campaignId: 'CAMP-GPS-1',
      campaignName: 'gps',
      targetArn: 'template',
      status: 'RUNNING',
    };

    // Initial load: no campaign rows yet
    mockAuthFetch.mockResolvedValueOnce(makeResponse({ campaigns: [], carStatus: {} }));
    // signal catalog
    mockAuthFetch.mockResolvedValueOnce(makeResponse({ signals: [] }));
    // loadTemplates (called on openAssign)
    mockAuthFetch.mockResolvedValueOnce(makeResponse({ campaigns: [template] }));
    // assign POST response: VIN-TEST is skipped
    const skipReason = 'RESTRICTED: restricted to meridian-azimuth-v1; this car uses meridian-zephyr-v1';
    mockAuthFetch.mockResolvedValueOnce(makeResponse({
      assigned: [],
      alreadyAssigned: [],
      rejected: [],
      skipped: [{ vehicleId: 'VIN-TEST', code: 'RESTRICTED', reason: skipReason }],
    }));

    render(<VehicleCampaignsTable vehicleId="VIN-TEST" canWrite={true} />);

    // Wait for initial load
    await waitFor(() => {
      expect(screen.queryByText('Loading campaigns...')).toBeNull();
    });

    // Open assign modal
    const assignBtn = screen.getByRole('button', { name: /Assign existing/i });
    act(() => { fireEvent.click(assignBtn); });

    // Wait for templates to be listed in the Select dropdown
    await waitFor(() => {
      // templates loaded (3rd mock call consumed)
      expect(mockAuthFetch.mock.calls.length).toBeGreaterThanOrEqual(3);
    });

    // Select the template using cloudscape test utils
    const wrapper = createWrapper(document.body);
    const sel = wrapper.findSelect();
    if (sel) {
      act(() => { sel.openDropdown(); });
      act(() => { sel.selectOptionByValue('gps'); });
    }

    // Click Assign
    const assignActionBtn = screen.getByRole('button', { name: /^Assign$/ });
    await act(async () => { fireEvent.click(assignActionBtn); });

    // m4: if assignCampaign discards the skipped result, assignError is never set → no alert
    await waitFor(() => {
      // The skip reason should appear in the assign modal's error Alert
      expect(screen.getByText(new RegExp('RESTRICTED'))).toBeDefined();
    });
  });
});

// ---------------------------------------------------------------------------
// MUST 1 (FG18.1b): rows come from fleetWideCampaigns, not bare carStatus keys
// Mutant "row built from a bare carStatus key again": a carStatus key with no
//   matching fleetWideCampaigns entry creates a stale row → stale ID shown → FAIL
// ---------------------------------------------------------------------------

describe('MUST 1: fleet-wide rows from fleetWideCampaigns only, no bare carStatus rows', () => {
  it('does not show a row for a carStatus key that has no fleetWideCampaigns entry', async () => {
    // CAMP-GHOST is in carStatus but NOT in fleetWideCampaigns (deleted campaign)
    const body = {
      campaigns: [],
      fleetWideCampaigns: [
        { campaignId: 'CAMP-GPS-1', campaignName: 'gps', status: 'RUNNING', targetArn: 'all' },
      ],
      carStatus: {
        'CAMP-GPS-1': {
          syncStatus: 'HEALTHY',
          decoderManifestSyncId: 'dms-abc',
          undecodableSignals: [],
        },
        'CAMP-GHOST': {
          campaignName: 'ghost-campaign',
          syncStatus: 'HEALTHY',
          undecodableSignals: [],
        },
      },
    };
    setupRender(body);

    render(<VehicleCampaignsTable vehicleId="VIN-TEST" canWrite={false} />);

    await waitFor(() => {
      // gps row from fleetWideCampaigns IS shown
      expect(screen.getByText('gps')).toBeDefined();
    });
    // ghost-campaign is in carStatus only — must NOT appear as a row
    expect(screen.queryByText('ghost-campaign')).toBeNull();
    expect(screen.queryByText('CAMP-GHOST')).toBeNull();
  });

  it('shows the fleetWideCampaigns campaignName (not carStatus key) for the row', async () => {
    // campaignName from fleetWideCampaigns entry is 'telemetry-30s'
    const body = {
      campaigns: [],
      fleetWideCampaigns: [
        { campaignId: 'CAMP-TEL-1', campaignName: 'telemetry-30s', status: 'RUNNING', targetArn: 'all' },
      ],
      carStatus: {
        'CAMP-TEL-1': {
          campaignName: 'different-name', // should be ignored; row name comes from fleetWideCampaigns
          syncStatus: 'HEALTHY',
          undecodableSignals: [],
        },
      },
    };
    setupRender(body);

    render(<VehicleCampaignsTable vehicleId="VIN-TEST" canWrite={false} />);

    await waitFor(() => {
      expect(screen.getByText('telemetry-30s')).toBeDefined();
    });
    expect(screen.queryByText('different-name')).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// MUST 2 (FG18.1b): fleet-wide rows are read-only
// Mutant 1 "fleet-wide row selectable": isItemDisabled removed → clicking the
//   fleet-wide row's checkbox selects it → Actions ButtonDropdown becomes
//   enabled → assertion that it is disabled fails → CAUGHT.
// Mutant 2 "Remove sends DELETE for it": deleteCampaigns guard removed → with
//   fleet-wide row selected (mutant 1 also applied), clicking Remove sends
//   DELETE for it → assertion on no DELETE fails → CAUGHT (combined with m1).
// ---------------------------------------------------------------------------

describe('MUST 2: fleet-wide rows are read-only — not selectable, no DELETE', () => {
  it('fleet-wide row cannot be selected: Actions ButtonDropdown remains disabled', async () => {
    const vehicleQuery = CONTRACT.vehicle_query; // campaigns:[], fleetWideCampaigns:[CAMP-GPS-1]
    mockAuthFetch.mockResolvedValueOnce(makeResponse(vehicleQuery));
    mockAuthFetch.mockResolvedValueOnce(makeResponse({ signals: [] }));

    render(<VehicleCampaignsTable vehicleId="VIN-TEST" canWrite={true} />);

    await waitFor(() => {
      expect(screen.getByText('gps')).toBeDefined();
    });

    const wrapper = createWrapper(document.body);
    const table = wrapper.findTable('[data-testid="vehicle-campaigns-table"]');

    // Try to select the fleet-wide row (row 1 in the table)
    act(() => { table?.findRowSelectionArea(1)?.click(); });

    // The Actions ButtonDropdown must remain disabled because nothing was selected.
    // Mutant 1 (isItemDisabled removed): click succeeds, row enters selectedItems,
    //   ButtonDropdown becomes enabled → this assertion fails → CAUGHT.
    const bd = wrapper.findButtonDropdown();
    const bdBtn = bd?.getElement()?.querySelector('button');
    expect(bdBtn?.disabled).toBe(true);

    // Confirm no DELETE was attempted regardless
    expect(
      mockAuthFetch.mock.calls.filter((args: any[]) => args[1]?.method === 'DELETE').length,
    ).toBe(0);
  });

  it('fleet-wide row in selectedItems does not cause DELETE when Remove is invoked', async () => {
    // Test the deleteCampaigns guard: a vehicle row + fleet-wide row; select the vehicle row
    // (fleet-wide is not selectable), click Remove → only vehicle row DELETE fires.
    // Mutant 2 "Remove sends DELETE for it" combined with mutant 1 (both applied):
    //   fleet-wide row becomes selectable AND guard removed → DELETE sent for fleet-wide → CAUGHT.
    const body = {
      campaigns: [
        { campaignId: 'CAMP-VEH-1', campaignName: 'vehicle-campaign', targetArn: 'vehicle:VIN-TEST', status: 'RUNNING' },
      ],
      fleetWideCampaigns: [
        { campaignId: 'CAMP-GPS-1', campaignName: 'gps', status: 'RUNNING', targetArn: 'all' },
      ],
      carStatus: {},
    };
    // load
    mockAuthFetch.mockResolvedValueOnce(makeResponse(body));
    // signal catalog
    mockAuthFetch.mockResolvedValueOnce(makeResponse({ signals: [] }));
    // DELETE for vehicle row
    mockAuthFetch.mockResolvedValueOnce(makeResponse({}));
    // reload
    mockAuthFetch.mockResolvedValueOnce(makeResponse({ campaigns: [], fleetWideCampaigns: [], carStatus: {} }));
    mockAuthFetch.mockResolvedValueOnce(makeResponse({ signals: [] }));

    render(<VehicleCampaignsTable vehicleId="VIN-TEST" canWrite={true} />);

    await waitFor(() => {
      expect(screen.getByText('vehicle-campaign')).toBeDefined();
      expect(screen.getByText('gps')).toBeDefined();
    });

    const wrapper = createWrapper(document.body);
    const table = wrapper.findTable('[data-testid="vehicle-campaigns-table"]');

    // Select the vehicle row (row 1, non-disabled) and try to select fleet-wide row (row 2)
    act(() => { table?.findRowSelectionArea(1)?.click(); });
    act(() => { table?.findRowSelectionArea(2)?.click(); });

    // Click Actions > Remove
    const bd = wrapper.findButtonDropdown();
    act(() => { bd?.openDropdown(); });
    act(() => { bd?.findItemById('delete')?.click(); });

    await waitFor(() => {
      // Exactly one DELETE — for CAMP-VEH-1; fleet-wide CAMP-GPS-1 must NOT be deleted
      const deleteCalls = mockAuthFetch.mock.calls.filter((args: any[]) => args[1]?.method === 'DELETE');
      expect(deleteCalls.length).toBe(1);
      expect((deleteCalls[0][0] as string)).toContain('CAMP-VEH-1');
      expect((deleteCalls[0][0] as string)).not.toContain('CAMP-GPS-1');
    });
  });
});

// ---------------------------------------------------------------------------
// MUST 3 (FG18.1b): header counter includes fleet-wide rows
// Mutant "count excludes fleet-wide rows": counter shows only vehicle row count,
//   fleet-wide label absent → assertion on fleet-wide label fails → FAIL
// ---------------------------------------------------------------------------

describe('MUST 3: header counter includes fleet-wide rows', () => {
  it('shows fleet-wide count in header when fleet-wide rows present', async () => {
    const body = {
      campaigns: [
        { campaignId: 'CAMP-VEH-1', campaignName: 'vehicle-campaign', targetArn: 'vehicle:VIN-TEST', status: 'RUNNING' },
      ],
      fleetWideCampaigns: [
        { campaignId: 'CAMP-GPS-1', campaignName: 'gps', status: 'RUNNING', targetArn: 'all' },
      ],
      carStatus: {},
    };
    const onCountChange = vi.fn();
    mockAuthFetch.mockResolvedValueOnce(makeResponse(body));
    mockAuthFetch.mockResolvedValueOnce(makeResponse({ signals: [] }));

    render(<VehicleCampaignsTable vehicleId="VIN-TEST" canWrite={false} onCountChange={onCountChange} />);

    await waitFor(() => {
      // Header counter: total 2, 1 fleet-wide
      // Mutant "count excludes fleet-wide rows" → counter shows "(1)" → no "fleet-wide" text → FAIL
      expect(screen.getByText(/fleet-wide/)).toBeDefined();
      // onCountChange should be called with 2 (1 vehicle + 1 fleet-wide)
      expect(onCountChange).toHaveBeenCalledWith(2);
    });
  });

  it('shows plain counter when no fleet-wide rows', async () => {
    const body = {
      campaigns: [
        { campaignId: 'CAMP-VEH-1', campaignName: 'vehicle-campaign', targetArn: 'vehicle:VIN-TEST', status: 'RUNNING' },
      ],
      fleetWideCampaigns: [],
      carStatus: {},
    };
    const onCountChange = vi.fn();
    mockAuthFetch.mockResolvedValueOnce(makeResponse(body));
    mockAuthFetch.mockResolvedValueOnce(makeResponse({ signals: [] }));

    render(<VehicleCampaignsTable vehicleId="VIN-TEST" canWrite={false} onCountChange={onCountChange} />);

    await waitFor(() => {
      expect(onCountChange).toHaveBeenCalledWith(1);
      // Counter should NOT say "fleet-wide" when there are none
      expect(screen.queryByText(/fleet-wide/)).toBeNull();
    });
  });
});

// ---------------------------------------------------------------------------
// MUST 4 / Suggestion S (FG18.1b): Status column shows campaign row's status
// for fleet-wide rows (RUNNING from the row), not syncStatus from carStatus.
// Mutant: build fleet-wide row with status = syncStatus ('HEALTHY' instead of
//   'RUNNING') → Status column shows 'HEALTHY' → assertion on 'RUNNING' fails → FAIL
// ---------------------------------------------------------------------------

describe('MUST 4: fleet-wide row Status column shows campaign status not syncStatus', () => {
  it('shows RUNNING (from fleetWideCampaigns status) in Status column, not HEALTHY from carStatus', async () => {
    const body = {
      campaigns: [],
      fleetWideCampaigns: [
        { campaignId: 'CAMP-GPS-1', campaignName: 'gps', status: 'RUNNING', targetArn: 'all' },
      ],
      carStatus: {
        'CAMP-GPS-1': {
          syncStatus: 'HEALTHY', // appears in Sync Health column, NOT in Status column
          decoderManifestSyncId: 'dms-abc',
          undecodableSignals: [],
        },
      },
    };
    setupRender(body);

    render(<VehicleCampaignsTable vehicleId="VIN-TEST" canWrite={false} />);

    await waitFor(() => {
      expect(screen.getByText('gps')).toBeDefined();
      // Status column: RUNNING from campaign row
      // Mutant: row built with status=syncStatus='HEALTHY' → RUNNING missing/wrong → FAIL
      expect(screen.getAllByText('RUNNING').length).toBeGreaterThan(0);
    });
    // The raw syncStatus 'HEALTHY' should appear in Sync Health column, not Status column
    // Both statuses may appear on screen but RUNNING must be there for the campaign row
    expect(screen.getByText('RUNNING')).toBeDefined();
  });
});
