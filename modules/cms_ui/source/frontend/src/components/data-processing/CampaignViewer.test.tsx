// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Unit tests for CampaignViewer 2c changes (T6.2a / FWE parity 2c).
//
// MUSTs:
//   1. Detail view shows "Vehicle models": "All models", "Only cars using <pin>", or legacy text.
//      Mutant "pin hidden on a pinned campaign": test fails.
//   2. Detail view renders carCountsByModel from GET campaigns?name=.
//      Per-reason counts shown individually (never summed).
//      Mutant "skipped counts summed across reasons": test fails.
//   3. Edit form sends restrictToDecoderManifest in PUT; never decoderManifestId.
//      Mutant "PUT still sends decoderManifestId": test fails.
//      Mutant "clearing the pin sends nothing instead of null": test fails.

import React from 'react';
import { act, render, screen, waitFor, cleanup } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import * as fs from 'fs';
import * as path from 'path';

vi.mock('../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

import { authFetch } from '../../utils/authFetch';
import CampaignViewer from './CampaignViewer';

const mockAuthFetch = vi.mocked(authFetch);

// ── Load fixtures ─────────────────────────────────────────────────────────────

const READS_FIXTURE = JSON.parse(
  fs.readFileSync(
    path.resolve(__dirname, '../../../../../../../services/data_processing/tests/fixtures/contract_2c_reads.json'),
    'utf8',
  ),
);
const UPDATE_FIXTURE = JSON.parse(
  fs.readFileSync(
    path.resolve(__dirname, '../../../../../../../services/data_processing/tests/fixtures/contract_2c_update.json'),
    'utf8',
  ),
);

// ── Shared helpers ────────────────────────────────────────────────────────────

const reply = (status: number, body: unknown) =>
  ({ ok: status < 400, status, json: async () => body }) as Response;

const SIGNAL_7 = {
  signal_id: 7, signal_name: 'VehicleSpeed', signal_group: 'motion', vss_path: 'Vehicle.Speed', unit: 'km/h',
};

const BASE_TEMPLATE = {
  status: 'RUNNING', targetArn: 'template', description: 'test',
  collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
  signalsToCollect: [7],
};

/** Campaign pinned to 'meridian-azimuth-v1'. */
const TEMPLATE_PINNED = {
  ...BASE_TEMPLATE,
  campaignId: 'gps-pinned', campaignName: 'gps-pinned',
  restrictToDecoderManifest: 'meridian-azimuth-v1',
};

/** Campaign with no pin and legacy decoderManifestId 'retired-base-v1' (retire D8: a legacy value like any other). */
const TEMPLATE_LEGACY_BASELINE = {
  ...BASE_TEMPLATE,
  campaignId: 'gps-legacy', campaignName: 'gps-legacy',
  decoderManifestId: 'retired-base-v1',
};

/** Campaign with no pin and no decoderManifestId (= All models). */
const TEMPLATE_ALL_MODELS = {
  ...BASE_TEMPLATE,
  campaignId: 'gps-all', campaignName: 'gps-all',
};

/** Campaign with legacy decoderManifestId 'retired-base-v0' (non-baseline legacy). */
const TEMPLATE_LEGACY_OTHER = {
  ...BASE_TEMPLATE,
  campaignId: 'gps-legacy-v1', campaignName: 'gps-legacy-v1',
  decoderManifestId: 'retired-base-v0',
};

/** Campaign with carCountsByModel data from the fixture. */
const TEMPLATE_WITH_COUNTS = {
  ...BASE_TEMPLATE,
  campaignId: READS_FIXTURE.name_query.campaigns[0].campaignId,
  campaignName: READS_FIXTURE.name_query.campaigns[0].campaignName,
};

const CAR_COUNTS_MULTI_REASON = [
  {
    modelManifestName: 'MERIDIAN-AZIMUTH',
    cars: 5,
    byStatus: { HEALTHY: 3, PENDING: 2 },
    byReason: { RESTRICTED: 3, CONDITION_SIGNAL_UNDECODABLE: 1 },
  },
];

function serve(tpl: any, nameQueryOverride?: unknown) {
  mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
    const url = String(u);
    // PUT must be checked first — the url also matches endsWith('/campaigns').
    if (init?.method === 'PUT') {
      return reply(200, UPDATE_FIXTURE);
    }
    if (url.endsWith('/campaigns')) {
      return reply(200, { campaigns: [tpl] });
    }
    if (url.includes('/campaigns?name=')) {
      if (nameQueryOverride !== undefined) return reply(200, nameQueryOverride);
      return reply(200, { campaigns: [tpl], carCountsByModel: [], count: 1 });
    }
    if (url.includes('signal-catalog')) return reply(200, { signals: [SIGNAL_7] });
    if (url.includes('decoder-manifests')) {
      return reply(200, { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
    }
    if (url.includes('collection-scheme')) {
      return reply(200, { collectionScheme: tpl.collectionScheme });
    }
    if (url.includes('agent-features')) {
      return reply(200, { features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
    }
    if (url.includes('/validate') && init?.method === 'POST') {
      return reply(200, { tree: null, partitions: [] });
    }
    return reply(404, {});
  });
}

async function openDetail(campaignName: string) {
  await waitFor(() => screen.getByText(campaignName));
  act(() => { screen.getByText(campaignName).click(); });
  await waitFor(() => screen.getByTestId('campaign-edit-btn'));
}

const putCalls = () =>
  mockAuthFetch.mock.calls.filter(([, i]) => (i as RequestInit)?.method === 'PUT');

beforeEach(() => mockAuthFetch.mockReset());
afterEach(cleanup);

// ════════════════════════════════════════════════════════════════════════════
// MUST 1: "Vehicle models" label in detail view
// ════════════════════════════════════════════════════════════════════════════

describe('MUST 1: Vehicle models label in detail view', () => {
  it('pinned campaign shows "Only cars using meridian-azimuth-v1" (mutant "pin hidden" → fails)', async () => {
    serve(TEMPLATE_PINNED);
    render(<CampaignViewer />);
    await openDetail(TEMPLATE_PINNED.campaignName);
    // The detail panel must show "Only cars using meridian-azimuth-v1" — not "All models" or blank.
    expect(screen.getByText('Only cars using meridian-azimuth-v1')).toBeInTheDocument();
    // And the "Vehicle models" label must be present.
    expect(screen.getByText('Vehicle models')).toBeInTheDocument();
  });

  // Retire D8 (mutant L1 "a retired base = All models" → fails): a retired base is not special.
  it('legacy decoderManifestId=retired-base-v1 shows the legacy text, not "All models"', async () => {
    serve(TEMPLATE_LEGACY_BASELINE);
    render(<CampaignViewer />);
    await openDetail(TEMPLATE_LEGACY_BASELINE.campaignName);
    expect(screen.getByText(/Legacy manifest retired-base-v1 \(not sent; set a model restriction\)/)).toBeInTheDocument();
  });

  it('no decoderManifestId shows "All models"', async () => {
    serve(TEMPLATE_ALL_MODELS);
    render(<CampaignViewer />);
    await openDetail(TEMPLATE_ALL_MODELS.campaignName);
    expect(screen.getAllByText('All models')[0]).toBeDefined();
  });

  it('legacy decoderManifestId=retired-base-v0 shows legacy text', async () => {
    serve(TEMPLATE_LEGACY_OTHER);
    render(<CampaignViewer />);
    await openDetail(TEMPLATE_LEGACY_OTHER.campaignName);
    expect(screen.getByText(/Legacy manifest retired-base-v0 \(not sent; set a model restriction\)/)).toBeInTheDocument();
  });
});

// ════════════════════════════════════════════════════════════════════════════
// MUST 2: carCountsByModel rendering from fixture
// ════════════════════════════════════════════════════════════════════════════

describe('MUST 2: carCountsByModel rendering', () => {
  it('renders per-model car counts from contract_2c_reads.json fixture', async () => {
    serve(TEMPLATE_WITH_COUNTS, {
      campaigns: [TEMPLATE_WITH_COUNTS],
      carCountsByModel: READS_FIXTURE.name_query.carCountsByModel,
      count: 1,
    });
    render(<CampaignViewer />);
    await openDetail(TEMPLATE_WITH_COUNTS.campaignName);

    // Wait for the name query to return and render the table.
    await waitFor(() =>
      expect(screen.getByTestId('car-counts-by-model')).toBeInTheDocument(),
    );

    // Model name visible.
    expect(screen.getByText('MERIDIAN-AZIMUTH')).toBeInTheDocument();

    // Status counts: HEALTHY: 1, PENDING: 1.
    expect(screen.getByText(/HEALTHY: 1/)).toBeInTheDocument();
    expect(screen.getByText(/PENDING: 1/)).toBeInTheDocument();
  });

  it('shows no counts block when carCountsByModel is absent', async () => {
    serve(TEMPLATE_ALL_MODELS, {
      campaigns: [TEMPLATE_ALL_MODELS],
      count: 1,
      // carCountsByModel absent
    });
    render(<CampaignViewer />);
    await openDetail(TEMPLATE_ALL_MODELS.campaignName);
    // Allow any async fetch to settle.
    await new Promise(r => setTimeout(r, 60));
    expect(document.querySelector('[data-testid="car-counts-by-model"]')).toBeNull();
  });

  it('shows each reason code individually — never sums them (mutant "sum across reasons" → fails)', async () => {
    serve(TEMPLATE_ALL_MODELS, {
      campaigns: [TEMPLATE_ALL_MODELS],
      carCountsByModel: CAR_COUNTS_MULTI_REASON,
      count: 1,
    });
    render(<CampaignViewer />);
    await openDetail(TEMPLATE_ALL_MODELS.campaignName);

    await waitFor(() =>
      expect(screen.getByTestId('car-counts-by-model')).toBeInTheDocument(),
    );

    // Each reason code must appear individually.
    expect(screen.getByText(/RESTRICTED: 3/)).toBeInTheDocument();
    expect(screen.getByText(/CONDITION_SIGNAL_UNDECODABLE: 1/)).toBeInTheDocument();

    // Mutant "sum across reasons" would show RESTRICTED: 4 (3+1) or just 4.
    // The combined sum 4 must NOT appear as a single count.
    expect(screen.queryByText(/RESTRICTED: 4/)).toBeNull();
  });
});

// ════════════════════════════════════════════════════════════════════════════
// MUST 3: Edit form sends restrictToDecoderManifest in PUT; never decoderManifestId
// ════════════════════════════════════════════════════════════════════════════

describe('MUST 3: Edit form uses restrictToDecoderManifest', () => {
  async function openEditFor(tpl: any) {
    serve(tpl);
    render(<CampaignViewer />);
    await openDetail(tpl.campaignName);
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
  }

  it('All-models campaign: PUT sends restrictToDecoderManifest: null, NOT decoderManifestId (mutant "sends decoderManifestId" → fails)', async () => {
    await openEditFor(TEMPLATE_ALL_MODELS);

    // Make content dirty by changing the period.
    const allInputs = createWrapper(document.body).findAllInputs();
    const periodWrapper = allInputs.find(
      (i) => i.getElement().getAttribute('data-testid') === 'edit-period-ms',
    );
    expect(periodWrapper, 'period input must be found').toBeTruthy();
    act(() => { periodWrapper!.setInputValue('30000'); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);

    // Must send restrictToDecoderManifest.
    expect(Object.prototype.hasOwnProperty.call(body, 'restrictToDecoderManifest')).toBe(true);
    expect(body.restrictToDecoderManifest).toBeNull();

    // Must NOT send decoderManifestId — mutant "sends decoderManifestId" would fail here.
    expect(Object.prototype.hasOwnProperty.call(body, 'decoderManifestId')).toBe(false);
  });

  it('pinned campaign: PUT sends restrictToDecoderManifest: "meridian-azimuth-v1"', async () => {
    await openEditFor(TEMPLATE_PINNED);

    const allInputs = createWrapper(document.body).findAllInputs();
    const periodWrapper = allInputs.find(
      (i) => i.getElement().getAttribute('data-testid') === 'edit-period-ms',
    );
    expect(periodWrapper, 'period input must be found').toBeTruthy();
    act(() => { periodWrapper!.setInputValue('30000'); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);

    expect(body.restrictToDecoderManifest).toBe('meridian-azimuth-v1');
    expect(Object.prototype.hasOwnProperty.call(body, 'decoderManifestId')).toBe(false);
  });

  it('clearing the pin sends restrictToDecoderManifest: null — not omitted (mutant "sends nothing instead of null" → fails)', async () => {
    // Template is pinned; user switches to "All models" then saves.
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (init?.method === 'PUT') return reply(200, UPDATE_FIXTURE);
      if (url.endsWith('/campaigns')) return reply(200, { campaigns: [TEMPLATE_PINNED] });
      if (url.includes('/campaigns?name=')) return reply(200, { campaigns: [TEMPLATE_PINNED], carCountsByModel: [], count: 1 });
      if (url.includes('signal-catalog')) return reply(200, { signals: [SIGNAL_7] });
      if (url.includes('decoder-manifests')) {
        return reply(200, { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
      }
      if (url.includes('collection-scheme')) return reply(200, { collectionScheme: TEMPLATE_PINNED.collectionScheme });
      if (url.includes('agent-features')) return reply(200, { features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
      if (url.includes('/validate') && init?.method === 'POST') return reply(200, { tree: null, partitions: [] });
      return reply(404, {});
    });
    render(<CampaignViewer />);
    await openDetail(TEMPLATE_PINNED.campaignName);
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // The edit form should show "Only cars using meridian-azimuth-v1" as the current selection.
    const allSelects = createWrapper(document.body).findAllSelects();
    const manifestSelect = allSelects.find((s) =>
      s.findTrigger()?.getElement()?.textContent?.includes('Only cars using meridian-azimuth-v1'),
    );
    expect(manifestSelect, 'manifest select must show "Only cars using meridian-azimuth-v1"').toBeTruthy();

    // Switch to "All models" (option 1).
    act(() => { manifestSelect!.openDropdown(); });
    act(() => { manifestSelect!.selectOption(1); }); // All models

    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);

    // PUT must include restrictToDecoderManifest: null to clear the pin.
    // Mutant "sends nothing instead of null" would omit the key → hasOwnProperty false.
    expect(Object.prototype.hasOwnProperty.call(body, 'restrictToDecoderManifest')).toBe(true);
    expect(body.restrictToDecoderManifest).toBeNull();
  });

  it('after a PUT with skipped[], shows each skipped car:reason from UPDATE fixture', async () => {
    // The UPDATE_FIXTURE has a skipped array with one entry.
    serve(TEMPLATE_ALL_MODELS);
    render(<CampaignViewer />);
    await openDetail(TEMPLATE_ALL_MODELS.campaignName);
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // Make content dirty.
    const allInputs = createWrapper(document.body).findAllInputs();
    const periodWrapper = allInputs.find(
      (i) => i.getElement().getAttribute('data-testid') === 'edit-period-ms',
    );
    act(() => { periodWrapper!.setInputValue('20000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() => expect(putCalls()).toHaveLength(1));

    // m5: the alert must include both the VIN and the reason from the fixture
    // Mutant "skipped list drops reason" → only VIN shown, reason absent → FAIL
    const skippedEntry = UPDATE_FIXTURE.skipped[0];
    await waitFor(() =>
      expect(screen.getAllByText(new RegExp(skippedEntry.vehicleId)).length).toBeGreaterThan(0),
    );
    expect(screen.getAllByText(new RegExp(skippedEntry.vehicleId)).length).toBeGreaterThan(0);
    // Reason must also appear in the alert (m5 catches this)
    expect(screen.getAllByText(new RegExp(skippedEntry.reason.split(':')[0])).length).toBeGreaterThan(0);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// m4 (FG18.3): CampaignViewer.handleAssign shows each skipped car and reason
// Mutant "handleAssign ignores skipped": skipped entries never shown → FAILS
// ════════════════════════════════════════════════════════════════════════════

const ASSIGN_CONTRACT = JSON.parse(
  fs.readFileSync(
    path.resolve(
      __dirname,
      '../../../../../../../services/data_processing/tests/fixtures/contract_2c_assign.json',
    ),
    'utf8',
  ),
);

describe('m4 (FG18.3): handleAssign shows each skipped car and reason from contract_2c_assign.json', () => {
  it('assign response with skipped[] shows VIN and reason in alert, no plain success message', async () => {
    // Spy on window.alert before anything renders.
    const alertSpy = vi.spyOn(window, 'alert').mockImplementation(() => {});

    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (init?.method === 'POST' && url.includes('campaigns/assign')) {
        return reply(200, ASSIGN_CONTRACT);
      }
      if (url.endsWith('/campaigns')) return reply(200, { campaigns: [TEMPLATE_ALL_MODELS] });
      if (url.includes('/campaigns?name=')) return reply(200, { campaigns: [TEMPLATE_ALL_MODELS], carCountsByModel: [], count: 1 });
      if (url.includes('signal-catalog')) return reply(200, { signals: [SIGNAL_7] });
      if (url.includes('decoder-manifests')) return reply(200, { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
      if (url.includes('collection-scheme')) return reply(200, { collectionScheme: TEMPLATE_ALL_MODELS.collectionScheme });
      if (url.includes('agent-features')) return reply(200, { features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
      if (url.includes('/validate') && init?.method === 'POST') return reply(200, { tree: null, partitions: [] });
      if (url.includes('api/v1/vehicles')) return reply(200, { vehicles: [] });
      // Fleet tab: return one fleet so the assign button becomes enabled via fleet mode.
      if (url.includes('api/v1/fleets')) return reply(200, { fleets: [{ fleetId: 'fleet-1', name: 'Test Fleet' }] });
      return reply(404, {});
    });

    render(<CampaignViewer />);
    await openDetail(TEMPLATE_ALL_MODELS.campaignName);

    // Open assign modal.
    act(() => { screen.getByText('Assign vehicles').click(); });
    await waitFor(() => screen.getByText(/Assign:/), { timeout: 3000 });

    // Wait for fleets to load, then switch to the "By fleet" tab and select a fleet.
    // This sets assignMode='fleet' and selectedFleet != null, enabling the assign button.
    await waitFor(() => screen.getByText('By fleet'), { timeout: 3000 });
    act(() => { screen.getByText('By fleet').click(); });

    // Find the fleet Select (placeholder "Select fleet") and choose the first fleet.
    const wrapper = createWrapper(document.body);
    await waitFor(() => {
      const sel = wrapper.findAllSelects().find(
        s => s.findTrigger()?.getElement()?.textContent?.includes('Select fleet'),
      );
      expect(sel).toBeTruthy();
    }, { timeout: 3000 });
    const fleetSelect = wrapper.findAllSelects().find(
      s => s.findTrigger()?.getElement()?.textContent?.includes('Select fleet'),
    )!;
    act(() => { fleetSelect.openDropdown(); });
    act(() => { fleetSelect.selectOption(1); }); // Test Fleet → setAssignMode('fleet')

    // Now the assign button text is "Assign to fleet" and is enabled.
    await waitFor(() => screen.getByText('Assign to fleet'), { timeout: 3000 });
    act(() => { screen.getByText('Assign to fleet').click(); });

    // handleAssign posts to /campaigns/assign; response has assigned:['VIN-A'],
    // skipped:[{vehicleId:'VIN-B', reason:'RESTRICTED: restricted to meridian-azimuth-v1; this car uses another model'}].
    // handleAssign must call alert with both VIN-B and the reason.
    // Mutant "handleAssign ignores skipped": skipped forEach is removed → VIN-B/reason absent → FAILS.
    await waitFor(() => expect(alertSpy).toHaveBeenCalled(), { timeout: 5000 });

    const alertMsg = alertSpy.mock.calls[0][0] as string;
    // Assigned count must appear.
    expect(alertMsg).toMatch(/Assigned to 1 vehicle/);
    // Each skipped entry: VIN-B and its reason from the fixture.
    expect(alertMsg).toMatch(/VIN-B/);
    expect(alertMsg).toMatch(/restricted to meridian-azimuth-v1/i);
    // Must NOT be a plain success message with no skipped info.
    expect(alertMsg).not.toMatch(/^Assigned to 1 vehicle\(s\)\.$/);

    alertSpy.mockRestore();
  });
});

// ════════════════════════════════════════════════════════════════════════════
// F9A.2: wiring — viewer estimate body matches edit PUT body
// ════════════════════════════════════════════════════════════════════════════

describe('F9A.2: wiring — viewer estimate body', () => {
  it('estimate body uses buildEditScheme (not editStoredScheme) after a period change', async () => {
    // Mutant "viewer prices editStoredScheme": estimate body would have periodMs=10000 (original).
    let capturedEstimateBody: any = null;

    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (init?.method === 'PUT') return reply(200, UPDATE_FIXTURE);
      if (url.includes('campaigns/estimate')) {
        capturedEstimateBody = JSON.parse((init as RequestInit).body as string);
        return reply(200, { campaign: {}, cars: [] });
      }
      if (url.endsWith('/campaigns')) return reply(200, { campaigns: [TEMPLATE_ALL_MODELS] });
      if (url.includes('/campaigns?name=')) return reply(200, { campaigns: [TEMPLATE_ALL_MODELS], carCountsByModel: [], count: 1 });
      if (url.includes('signal-catalog')) return reply(200, { signals: [SIGNAL_7] });
      if (url.includes('decoder-manifests')) return reply(200, { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
      if (url.includes('collection-scheme')) return reply(200, { collectionScheme: TEMPLATE_ALL_MODELS.collectionScheme });
      if (url.includes('agent-features')) return reply(200, { features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
      if (url.includes('/validate') && init?.method === 'POST') return reply(200, { tree: null, partitions: [] });
      return reply(404, {});
    });

    render(<CampaignViewer />);
    await openDetail(TEMPLATE_ALL_MODELS.campaignName);
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // Change periodMs to 20000 — sets editConditionDirty, so buildEditScheme uses 20000
    const allInputs = createWrapper(document.body).findAllInputs();
    const periodWrapper = allInputs.find(
      (i) => i.getElement().getAttribute('data-testid') === 'edit-period-ms',
    )!;
    act(() => { periodWrapper.setInputValue('20000'); });

    // Wait for estimate call (600ms debounce)
    await waitFor(() => expect(capturedEstimateBody).not.toBeNull(), { timeout: 3000 });

    // buildEditScheme gives periodMs=20000; editStoredScheme has periodMs=10000
    expect(capturedEstimateBody.collectionScheme?.periodMs).toBe(20000);
  });

  it('51 assigned cars sends 50 VINs (mutant "no slice" caught)', async () => {
    let capturedEstimateBody: any = null;
    // Build 51 RUNNING vehicle rows for TEMPLATE_ALL_MODELS
    const vinRows = Array.from({ length: 51 }, (_, i) => ({
      campaignName: TEMPLATE_ALL_MODELS.campaignName,
      targetArn: `vehicle:VIN${String(i).padStart(3, '0')}`,
      status: 'RUNNING',
      collectionScheme: TEMPLATE_ALL_MODELS.collectionScheme,
    }));

    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (init?.method === 'PUT') return reply(200, UPDATE_FIXTURE);
      if (url.includes('campaigns/estimate')) {
        capturedEstimateBody = JSON.parse((init as RequestInit).body as string);
        return reply(200, { campaign: {}, cars: [] });
      }
      if (url.endsWith('/campaigns')) return reply(200, { campaigns: [TEMPLATE_ALL_MODELS, ...vinRows] });
      if (url.includes('/campaigns?name=')) return reply(200, { campaigns: [TEMPLATE_ALL_MODELS, ...vinRows], carCountsByModel: [], count: 1 });
      if (url.includes('signal-catalog')) return reply(200, { signals: [SIGNAL_7] });
      if (url.includes('decoder-manifests')) return reply(200, { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
      if (url.includes('collection-scheme')) return reply(200, { collectionScheme: TEMPLATE_ALL_MODELS.collectionScheme });
      if (url.includes('agent-features')) return reply(200, { features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
      if (url.includes('/validate') && init?.method === 'POST') return reply(200, { tree: null, partitions: [] });
      return reply(404, {});
    });

    render(<CampaignViewer />);
    await openDetail(TEMPLATE_ALL_MODELS.campaignName);
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // Wait for the estimate call (default 600ms debounce)
    await waitFor(() => expect(capturedEstimateBody).not.toBeNull(), { timeout: 3000 });

    // Must send exactly 50 VINs (not 51)
    expect(Array.isArray(capturedEstimateBody.vins)).toBe(true);
    expect(capturedEstimateBody.vins.length).toBe(50);
  });

  it('no assigned cars sends no vins key (mutant "sends no vins" caught for wrong-direction)', async () => {
    let capturedEstimateBody: any = null;

    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (init?.method === 'PUT') return reply(200, UPDATE_FIXTURE);
      if (url.includes('campaigns/estimate')) {
        capturedEstimateBody = JSON.parse((init as RequestInit).body as string);
        return reply(200, { campaign: {}, cars: [] });
      }
      // Only the template row — no vehicle rows
      if (url.endsWith('/campaigns')) return reply(200, { campaigns: [TEMPLATE_ALL_MODELS] });
      if (url.includes('/campaigns?name=')) return reply(200, { campaigns: [TEMPLATE_ALL_MODELS], carCountsByModel: [], count: 1 });
      if (url.includes('signal-catalog')) return reply(200, { signals: [SIGNAL_7] });
      if (url.includes('decoder-manifests')) return reply(200, { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
      if (url.includes('collection-scheme')) return reply(200, { collectionScheme: TEMPLATE_ALL_MODELS.collectionScheme });
      if (url.includes('agent-features')) return reply(200, { features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
      if (url.includes('/validate') && init?.method === 'POST') return reply(200, { tree: null, partitions: [] });
      return reply(404, {});
    });

    render(<CampaignViewer />);
    await openDetail(TEMPLATE_ALL_MODELS.campaignName);
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    await waitFor(() => expect(capturedEstimateBody).not.toBeNull(), { timeout: 3000 });

    // No assigned cars => vins key must be absent
    expect(capturedEstimateBody).not.toHaveProperty('vins');
  });

  it('estimate body matches PUT body after editing signals and model pin', async () => {
    // Verifies that the estimate prices exactly what a save would send.
    // Mutants caught:
    //   "viewer estimate sends stored selected.signalsToCollect" → signalsToCollect mismatch
    //   "viewer sends stored selected.restrictToDecoderManifest" → restrictToDecoderManifest mismatch
    //   "viewer omits restrictToDecoderManifest" → restrictToDecoderManifest undefined vs null → mismatch
    const SIGNAL_8 = {
      signal_id: 8, signal_name: 'EngineSpeed', signal_group: 'motion',
      vss_path: 'Vehicle.EngineSpeed', unit: 'rpm',
    };

    const estimateBodies: any[] = [];
    let putBody: any = null;

    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (init?.method === 'PUT') {
        putBody = JSON.parse((init as RequestInit).body as string);
        return reply(200, UPDATE_FIXTURE);
      }
      if (url.includes('campaigns/estimate')) {
        estimateBodies.push(JSON.parse((init as RequestInit).body as string));
        return reply(200, { campaign: {}, cars: [] });
      }
      if (url.endsWith('/campaigns')) return reply(200, { campaigns: [TEMPLATE_PINNED] });
      if (url.includes('/campaigns?name=')) return reply(200, { campaigns: [TEMPLATE_PINNED], carCountsByModel: [], count: 1 });
      // Two signals: 7 (pre-selected by template) and 8 (to be added)
      if (url.includes('signal-catalog')) return reply(200, { signals: [SIGNAL_7, SIGNAL_8] });
      if (url.includes('decoder-manifests')) return reply(200, { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
      if (url.includes('collection-scheme')) return reply(200, { collectionScheme: TEMPLATE_PINNED.collectionScheme });
      if (url.includes('agent-features')) return reply(200, { features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
      if (url.includes('/validate') && init?.method === 'POST') return reply(200, { tree: null, partitions: [] });
      return reply(404, {});
    });

    render(<CampaignViewer />);
    await openDetail(TEMPLATE_PINNED.campaignName);
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // Wait for the initial estimate call (from the edit form opening with periodMs=10000)
    await waitFor(() => expect(estimateBodies.length).toBeGreaterThan(0), { timeout: 3000 });
    // Review g9 cycle 3 W1: a pin that is SET must reach the estimate (the edit below clears it, so the later
    // null-vs-null comparison alone can't see a dropped or misread pin).
    expect(estimateBodies[0].restrictToDecoderManifest).toBe('meridian-azimuth-v1');

    const wrapper = createWrapper(document.body);

    // Add signal 8 (EngineSpeed) to the signals multiselect — changes editSignals from [7] to [7,8]
    const multiselect = wrapper.findMultiselect()!;
    act(() => { multiselect.openDropdown(); });
    act(() => { multiselect.selectOption(2); }); // EngineSpeed (second in catalog)

    // Change model pin from 'meridian-azimuth-v1' to All models (null)
    const modelSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Only cars using meridian-azimuth-v1'),
    )!;
    act(() => { modelSelect.openDropdown(); });
    act(() => { modelSelect.selectOption(1); }); // All models → editManifest = null

    // Wait for a new estimate call that reflects the changes
    await waitFor(() => {
      const last = estimateBodies[estimateBodies.length - 1];
      expect(last).not.toBeNull();
      // The new estimate must have signal 8 AND null restrictToDecoderManifest
      expect(Array.isArray(last.signalsToCollect)).toBe(true);
      expect(last.signalsToCollect).toContain(8);
      expect(last.restrictToDecoderManifest).toBeNull();
    }, { timeout: 3000 });

    // Click save → PUT
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putBody).not.toBeNull(), { timeout: 3000 });

    // The latest estimate body must equal the PUT body for the three guarded fields
    const estimateBody = estimateBodies[estimateBodies.length - 1];

    expect(estimateBody.collectionScheme).toEqual(putBody.collectionScheme);
    expect(estimateBody.signalsToCollect).toEqual(putBody.signalsToCollect);
    // Both must have the pin cleared (null); if estimate uses stored 'meridian-azimuth-v1' or omits the key → FAILS
    expect(estimateBody.restrictToDecoderManifest).toBeNull();
    expect(estimateBody.restrictToDecoderManifest).toEqual(putBody.restrictToDecoderManifest);
    // Both must have signal 8 — if estimate uses stored [7] → FAILS
    expect(estimateBody.signalsToCollect).toContain(7);
    expect(estimateBody.signalsToCollect).toContain(8);
    // restrictToDecoderManifest must be present (not omitted) in the estimate body
    expect(Object.prototype.hasOwnProperty.call(estimateBody, 'restrictToDecoderManifest')).toBe(true);
  });
});
