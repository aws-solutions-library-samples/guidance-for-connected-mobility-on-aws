// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for G6F.3 fixes:
//   C3  — contentUnchanged includes fetch comparison (fetch-only change is not lost).
//   W3  — formatFetchEntry never throws; handles missing/non-numeric params, ECU -1, maxExecutionCount.
//   W1  — edit-form DTC toggle: disabled with reason for feature-off and lake-off; can still switch off.
//   W2  — OBD signals hidden from edit signal picker while obd_pids is off; 5 s note shown when on.
//   W4  — Read DTCs seeding from stored row; PUT body after adding one; round-trip of seeded live-shaped row.
//
// Uses agentFeatures.contract.json as the base fixture for contract tests.

import React from 'react';
import { act, render, screen, waitFor, cleanup } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import contractFeatures from '../commons/__fixtures__/agentFeatures.contract.json';
import { contractFeatures as makeContractFeatures } from '../commons/__fixtures__/agentFeaturesFixture';
import { formatFetchEntry } from '../commons/campaign-condition/eventCaptureFields';

// ── Mocks ─────────────────────────────────────────────────────────────────────
vi.mock('../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

import { authFetch } from '../../utils/authFetch';
import CampaignViewer from './CampaignViewer';

const mockAuthFetch = vi.mocked(authFetch);

// ── Signal fixtures ───────────────────────────────────────────────────────────

const SIGNAL_7 = {
  signal_id: 7,
  signal_name: 'VehicleSpeed',
  signal_group: 'motion',
  vss_path: 'Vehicle.Speed',
  unit: 'km/h',
};

const SIGNAL_OBD = {
  signal_id: 1050,
  signal_name: 'OBD_FuelLevel',
  signal_group: 'OBD',
  vss_path: 'Vehicle.OBD.FuelLevel',
  unit: '%',
};

// An OBD signal in the 2000-6095 range (spec 2026-12-07-vss-6-1-signal-alignment D9).
const SIGNAL_OBD_HIGH = {
  signal_id: 3264,
  signal_name: 'OBD_HighRangeSignal',
  signal_group: 'OBD',
  vss_path: 'Vehicle.OBD.HighRangeSignal',
  unit: 'C',
};

// ── Template fixtures ─────────────────────────────────────────────────────────

const BASE = {
  status: 'RUNNING',
  targetArn: 'template',
  decoderManifestId: 'meridian-azimuth-v1',
};

/** Template with a time-based signalsToFetch entry in the stored (FetchEntry) format. */
const TPLX_FETCH_TIME: Record<string, unknown> = {
  ...BASE,
  campaignId: 'fetch-time',
  campaignName: 'fetch-time',
  description: 'Campaign with time-based fetch',
  collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
  signalsToCollect: [7],
  signalsToFetch: [
    {
      signalId: 901,
      functionName: 'DTC_QUERY',
      params: [1, 2, -1],
      executionFrequencyMs: 30000,
    },
  ],
};

/** Template with a condition-based signalsToFetch entry. */
const TPLX_FETCH_COND: Record<string, unknown> = {
  ...BASE,
  campaignId: 'fetch-cond',
  campaignName: 'fetch-cond',
  description: 'Campaign with condition-based fetch',
  collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
  signalsToCollect: [7],
  signalsToFetch: [
    {
      signalId: 902,
      functionName: 'DTC_QUERY',
      params: [2, 4, -1],
      conditionBased: {
        conditionExpression: 'signal(7) > 5',
        triggerMode: 'RISING_EDGE',
      },
    },
  ],
};

/** Template with a live-shaped entry: params [-1, 2, -1] (all ECUs). */
const TPLX_FETCH_ALL_ECUS: Record<string, unknown> = {
  ...BASE,
  campaignId: 'fetch-all-ecus',
  campaignName: 'fetch-all-ecus',
  description: 'Live-shaped fetch row: all ECUs',
  collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
  signalsToCollect: [7],
  signalsToFetch: [
    {
      signalId: 900,
      functionName: 'DTC_QUERY',
      params: [-1, 2, -1],
      executionFrequencyMs: 60000,
    },
  ],
};

/** Time-based template with no signalsToFetch (fetch-less). */
const TPLX_NO_FETCH: Record<string, unknown> = {
  ...BASE,
  campaignId: 'no-fetch',
  campaignName: 'no-fetch',
  description: 'No fetch entries',
  collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
  signalsToCollect: [7],
};

// ── Mock-fetch helper ─────────────────────────────────────────────────────────

type FetchRoute = (url: string, init: RequestInit | undefined) => { status: number; body: unknown } | undefined;

function serve(route: FetchRoute, putResponse?: { status: number; body: unknown }) {
  const defaultPutResponse = putResponse ?? {
    status: 200,
    body: { updatedRows: ['fetch-time'], previouslyDrifted: [], vanished: [], undecodableSignals: [], duplicateSignals: [] },
  };
  mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
    const url = String(u);
    if (init?.method === 'PUT') {
      const r = defaultPutResponse;
      return { ok: r.status < 400, status: r.status, json: async () => r.body } as Response;
    }
    const r = route(url, init) ?? { status: 404, body: { error: 'not found' } };
    return { ok: r.status < 400, status: r.status, json: async () => r.body } as Response;
  });
}

/** Returns a standard serve() for a template, with a custom agent-features response. */
function serveWithFeatures(
  tpl: Record<string, unknown>,
  features: unknown,
  signals: unknown[] = [SIGNAL_7],
) {
  serve((url) => {
    if (url.endsWith('/campaigns') || url.includes('/campaigns?')) {
      return { status: 200, body: { campaigns: [tpl] } };
    }
    if (url.includes('signal-catalog')) {
      return { status: 200, body: { signals } };
    }
    if (url.includes('decoder-manifests')) {
      return { status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } };
    }
    if (url.includes('collection-scheme')) {
      return { status: 200, body: { collectionScheme: tpl.collectionScheme } };
    }
    if (url.includes('agent-features')) {
      return { status: 200, body: features };
    }
    if (url.includes('/validate')) {
      return { status: 200, body: { tree: null, partitions: [] } };
    }
  });
}

/** Open the edit modal for the given template. */
async function openEditModal(tpl: Record<string, unknown>, features: unknown = makeContractFeatures({ uds_dtc_fetch: true })) {
  serveWithFeatures(tpl, features);
  render(<CampaignViewer />);
  await waitFor(() => screen.getByText(tpl.campaignName as string));
  act(() => { screen.getByText(tpl.campaignName as string).click(); });
  await waitFor(() => screen.getByTestId('campaign-edit-btn'));
  act(() => { screen.getByTestId('campaign-edit-btn').click(); });
  await waitFor(() => screen.getByTestId('campaign-edit-save'));
}

/** Returns all PUT /campaigns calls that have been made. */
const putCalls = () =>
  mockAuthFetch.mock.calls.filter(([, init]) => (init as RequestInit)?.method === 'PUT');

beforeEach(() => mockAuthFetch.mockReset());
afterEach(cleanup);

// ════════════════════════════════════════════════════════════════════════════
// W3: formatFetchEntry — unit tests (no React needed)
// ════════════════════════════════════════════════════════════════════════════

describe('W3: formatFetchEntry shapes', () => {
  it('missing params → fallback (mutant: remove params guard → crash)', () => {
    // Mutant: remove the params guard → TypeError at runtime.
    const entry = { signalId: 100, functionName: 'DTC_QUERY' } as any;
    expect(formatFetchEntry(entry)).toBe('DTC query (unknown format)');
  });

  it('non-array params → fallback', () => {
    const entry = { signalId: 100, functionName: 'DTC_QUERY', params: 'bad' } as any;
    expect(formatFetchEntry(entry)).toBe('DTC query (unknown format)');
  });

  it('time-based entry renders frequency', () => {
    const entry = {
      signalId: 901,
      functionName: 'DTC_QUERY' as const,
      params: [1, 2, -1] as [number, number, number],
      executionFrequencyMs: 30000,
    };
    expect(formatFetchEntry(entry)).toBe('Read DTCs from ECU1 (0x02) every 30 s');
  });

  it('target -1 → "all ECUs" not "ECU-1" (mutant: remove -1 special-case → "ECU-1")', () => {
    // Mutant: remove the params[0] === -1 check → returns "ECU-1".
    const entry = {
      signalId: 900,
      functionName: 'DTC_QUERY' as const,
      params: [-1, 2, -1] as [number, number, number],
      executionFrequencyMs: 60000,
    };
    const text = formatFetchEntry(entry);
    expect(text).toContain('all ECUs');
    expect(text).not.toContain('ECU-1');
  });

  it('maxExecutionCount > 0 → shows run limit (mutant: remove maxExecutionCount check → no limit shown)', () => {
    // Mutant: remove maxExecutionCount branch → "(up to 5 runs)" absent.
    const entry = {
      signalId: 901,
      functionName: 'DTC_QUERY' as const,
      params: [1, 2, -1] as [number, number, number],
      executionFrequencyMs: 10000,
      maxExecutionCount: 5,
    };
    const text = formatFetchEntry(entry);
    expect(text).toContain('up to 5 runs');
  });

  it('condition-based entry renders "when ... (rising edge)"', () => {
    const entry = {
      signalId: 902,
      functionName: 'DTC_QUERY' as const,
      params: [2, 4, -1] as [number, number, number],
      conditionBased: { conditionExpression: 'signal(7) > 5', triggerMode: 'RISING_EDGE' as const },
    };
    const text = formatFetchEntry(entry);
    expect(text).toContain('when signal(7) > 5 (rising edge)');
  });

  it('condition-based ALWAYS renders "always"', () => {
    const entry = {
      signalId: 903,
      functionName: 'DTC_QUERY' as const,
      params: [3, 2, -1] as [number, number, number],
      conditionBased: { conditionExpression: 'signal(7) > 0', triggerMode: 'ALWAYS' as const },
    };
    const text = formatFetchEntry(entry);
    expect(text).toContain('always');
  });
});

// ════════════════════════════════════════════════════════════════════════════
// C3: contentUnchanged includes fetch — fetch-only edit is saved
// ════════════════════════════════════════════════════════════════════════════

describe('C3: fetch-only change is not dropped', () => {
  it('adding a fetch entry triggers content path: PUT carries the new signalsToFetch (mutant: contentUnchanged ignores fetch → description-only PUT)', async () => {
    // Mutant: remove fetchSame from contentUnchanged → PUT body lacks signalsToFetch.
    await openEditModal(TPLX_NO_FETCH, makeContractFeatures({ uds_dtc_fetch: true }));

    // The Read DTCs section is visible (uds_dtc_fetch=true). Click Add fetch query.
    // Default pending state: ECU1, sub-func 0x02, time-based, 30 s.
    act(() => {
      const btn = Array.from(document.querySelectorAll('button')).find(
        (b) => b.textContent?.trim() === 'Add fetch query',
      );
      btn?.click();
    });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);

    // The PUT must carry signalsToFetch with the added entry.
    expect(Array.isArray(body.signalsToFetch)).toBe(true);
    expect(body.signalsToFetch).toHaveLength(1);
    expect(body.signalsToFetch[0].functionName).toBe('DTC_QUERY');
    expect(body.signalsToFetch[0].params).toEqual([1, 2, -1]);
  });

  it('untouched edit (description-only) still takes description-only path when template has signalsToFetch (mutant: fetchSame breaks desc path → unwanted signalsToFetch in body)', async () => {
    // Mutant: fetchSame always false → desc-only path not taken.
    await openEditModal(TPLX_FETCH_TIME, makeContractFeatures({ uds_dtc_fetch: true }));

    // Change only description — do not touch fetch entries.
    const textareas = createWrapper(document.body).findAllTextareas();
    act(() => { textareas[0]!.setTextareaValue('Updated description only'); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);

    // Status path: exactly {campaignId, description}.
    expect(body).toEqual({
      campaignId: 'fetch-time',
      description: 'Updated description only',
    });
  });
});

// ════════════════════════════════════════════════════════════════════════════
// W4: Read DTCs seeding, PUT body, round-trip
// ════════════════════════════════════════════════════════════════════════════

describe('W4: Read DTCs edit-form seeding and round-trip', () => {
  it('time-based entry is seeded into the edit form from stored row (mutant: entries not seeded → empty list)', async () => {
    // Mutant: skip setEditFetchEntries(signalsToFetch) → list is empty.
    await openEditModal(TPLX_FETCH_TIME, makeContractFeatures({ uds_dtc_fetch: true }));

    // The seeded entry should appear as "Read DTCs from ECU1 (0x02) every 30 s".
    await waitFor(() =>
      expect(screen.getByTestId('fetch-entry-0')).toBeInTheDocument(),
    );
    expect(screen.getByTestId('fetch-entry-0').textContent).toContain('ECU1');
    expect(screen.getByTestId('fetch-entry-0').textContent).toContain('30 s');
  });

  it('condition-based entry is seeded and displays correctly', async () => {
    await openEditModal(TPLX_FETCH_COND, makeContractFeatures({ uds_dtc_fetch: true, condition_based_fetch: true }));

    await waitFor(() =>
      expect(screen.getByTestId('fetch-entry-0')).toBeInTheDocument(),
    );
    // Condition-based: "when signal(7) > 5 (rising edge)"
    expect(screen.getByTestId('fetch-entry-0').textContent).toContain('when signal(7) > 5');
  });

  it('PUT body after adding one entry carries the new signalsToFetch and signalsToCollect includes fetch signal (mutant: fetchSignalIds = [] → 901 absent)', async () => {
    await openEditModal(TPLX_FETCH_TIME, makeContractFeatures({ uds_dtc_fetch: true }));

    // Change ECU to ECU2 (signalId 902) so we don't duplicate the seeded ECU1 entry.
    // The ECU select is the first Select in the Read DTCs section.
    const selects = createWrapper(document.body).findAllSelects();
    const ecuSelect = selects.find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('ECU'),
    );
    if (ecuSelect) {
      act(() => { ecuSelect.openDropdown(); });
      act(() => { ecuSelect.selectOption(2); }); // ECU2
    }

    act(() => {
      const btn = Array.from(document.querySelectorAll('button')).find(
        (b) => b.textContent?.trim() === 'Add fetch query',
      );
      btn?.click();
    });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);

    // PUT must carry signalsToFetch with both entries (seeded ECU1 + added ECU2).
    expect(Array.isArray(body.signalsToFetch)).toBe(true);
    expect(body.signalsToFetch).toHaveLength(2);
    expect(body.signalsToFetch.every((e: any) => e.functionName === 'DTC_QUERY')).toBe(true);
    // No duplicate signalIds (ECU1→901, ECU2→902).
    const sigIds = body.signalsToFetch.map((e: any) => e.signalId);
    expect(new Set(sigIds).size).toBe(2);
    // F6 merge: 901 (from seeded ECU1) must be in signalsToCollect.
    expect(Array.isArray(body.signalsToCollect)).toBe(true);
    expect(body.signalsToCollect).toContain(901);
  });

  it('round-trip of live-shaped row (params [-1, 2, -1]): seeded entry preserved without loss in PUT body (mutant: params discarded → round-trip fails)', async () => {
    // Mutant: seed does not copy the full entry → params lost on save.
    // Contract fixture: uds_dtc_fetch=true, fetch.min_trigger_interval_ms=5000.
    await openEditModal(TPLX_FETCH_ALL_ECUS, contractFeatures as any);

    // Confirm the seeded entry renders "all ECUs".
    await waitFor(() =>
      expect(screen.getByTestId('fetch-entry-0')).toBeInTheDocument(),
    );
    expect(screen.getByTestId('fetch-entry-0').textContent).toContain('all ECUs');

    // Add a second entry to trigger the content path (also makes editFetchDirty=true).
    act(() => {
      const btn = Array.from(document.querySelectorAll('button')).find(
        (b) => b.textContent?.trim() === 'Add fetch query',
      );
      btn?.click();
    });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);

    // The original entry must be present in the PUT body, params intact.
    const original = (body.signalsToFetch as any[]).find(
      (e) => Array.isArray(e.params) && e.params[0] === -1,
    );
    expect(original).toBeTruthy();
    expect(original.params).toEqual([-1, 2, -1]);
    expect(original.executionFrequencyMs).toBe(60000);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// W1: DTC toggle disabled reasons
// ════════════════════════════════════════════════════════════════════════════

describe('W1: DTC toggle disabled reasons', () => {
  it('toggle disabled with include_active_dtcs reason when feature is off (mutant: disable guard removed → toggle enabled)', async () => {
    // Mutant: remove dtcFeatureOff check → toggle is not disabled.
    // Review g6 cycle 3 W: the lake must be ON here (bufferAboveOne: true), otherwise the lake gate disables the
    // toggle by itself and `dtcGated = lakeOff` survives (mutant 9).
    // S2: build without include_active_dtcs_lake — the endpoint does not emit it when include_active_dtcs is off.
    const featureOffResponse = { ...makeContractFeatures(
      { include_active_dtcs: false },
      { bufferAboveOne: true, reasons: { include_active_dtcs: "Active DTC reporting is not enabled in this deployment's FWE agent (feature include_active_dtcs)" } },
    )};
    const reasons = { ...featureOffResponse.reasons } as Record<string, string>;
    delete reasons.include_active_dtcs_lake;
    await openEditModal(TPLX_NO_FETCH, { ...featureOffResponse, reasons });

    const toggle = createWrapper(document.body)
      .findAllToggles()
      .find((t) => t.getElement().textContent?.includes('Include active DTCs'));
    expect(toggle?.findNativeInput().getElement().disabled).toBe(true);
    expect(screen.getByTestId('edit-dtc-disabled-reason').textContent).toContain(
      'Active DTC reporting is not enabled',
    );
  });

  it('toggle disabled with lake reason when bufferAboveOne is false (mutant: lake check removed → toggle enabled)', async () => {
    // Mutant: remove lakeOff check → toggle is not disabled when lake is off.
    await openEditModal(TPLX_NO_FETCH, makeContractFeatures(
      { include_active_dtcs: true },
      { bufferAboveOne: false, reasons: { include_active_dtcs_lake: 'Lake is off — active DTCs require the lake' } },
    ));

    const toggle = createWrapper(document.body)
      .findAllToggles()
      .find((t) => t.getElement().textContent?.includes('Include active DTCs'));
    expect(toggle?.findNativeInput().getElement().disabled).toBe(true);
    expect(screen.getByTestId('edit-dtc-disabled-reason').textContent).toContain(
      'Lake is off',
    );
  });

  it('a row with SEND_ACTIVE_DTCS can be switched off even when the feature is disabled (mutant: disabled=true always → cannot clear)', async () => {
    // Mutant: disabled always = dtcGated (no editDiagnosticsMode exception) →
    // operator cannot clear SEND_ACTIVE_DTCS.
    const tplWithDtc = {
      ...TPLX_NO_FETCH,
      campaignId: 'has-dtc',
      campaignName: 'has-dtc',
      collectionScheme: {
        type: 'TIME_BASED',
        periodMs: 10000,
        diagnosticsMode: 'SEND_ACTIVE_DTCS',
      },
    };
    await openEditModal(tplWithDtc, makeContractFeatures(
      { include_active_dtcs: false },
      { bufferAboveOne: true, reasons: { include_active_dtcs: "Active DTC reporting is not enabled in this deployment's FWE agent (feature include_active_dtcs)" } },
    ));

    const toggle = createWrapper(document.body)
      .findAllToggles()
      .find((t) => t.getElement().textContent?.includes('Include active DTCs'));
    // Toggle is ON (checked) and must NOT be disabled (operator can turn it off).
    expect(toggle?.findNativeInput().getElement().checked).toBe(true);
    expect(toggle?.findNativeInput().getElement().disabled).toBe(false);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// W2: OBD filter in edit signal picker
// ════════════════════════════════════════════════════════════════════════════

describe('W2: OBD signals hidden from edit signal picker when obd_pids is off', () => {
  it('OBD signal (ID 1050) is absent from options when obd_pids=false (mutant: OBD filter removed → signal appears)', async () => {
    // Mutant: remove OBD filter → signal_id 1050 appears in options.
    await openEditModal(TPLX_NO_FETCH, makeContractFeatures({ obd_pids: false }));
    // Remount with OBD signal in catalog.
    cleanup();
    mockAuthFetch.mockReset();
    serveWithFeatures(
      TPLX_NO_FETCH,
      makeContractFeatures({ obd_pids: false }),
      [SIGNAL_7, SIGNAL_OBD],
    );
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TPLX_NO_FETCH.campaignName as string));
    act(() => { screen.getByText(TPLX_NO_FETCH.campaignName as string).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // The multiselect options should NOT include OBD_FuelLevel.
    const multiselect = createWrapper(document.body).findAllMultiselects()[0];
    expect(multiselect).toBeTruthy();
    multiselect!.openDropdown();
    // OBD signal must not appear in the option list.
    expect(screen.queryByText(/OBD_FuelLevel/)).toBeNull();
  });

  it('OBD signal is present and 5 s note shown when obd_pids=true (mutant: OBD filter incorrectly applied → signal absent)', async () => {
    cleanup();
    mockAuthFetch.mockReset();
    serveWithFeatures(
      TPLX_NO_FETCH,
      makeContractFeatures({ obd_pids: true }),
      [SIGNAL_7, SIGNAL_OBD],
    );
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TPLX_NO_FETCH.campaignName as string));
    act(() => { screen.getByText(TPLX_NO_FETCH.campaignName as string).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // The 5 s note must appear.
    expect(screen.getByTestId('edit-obd-note')).toBeInTheDocument();

    // The OBD signal must be present in the multiselect options.
    const multiselect = createWrapper(document.body).findAllMultiselects()[0];
    expect(multiselect).toBeTruthy();
    multiselect!.openDropdown();
    expect(screen.getByText(/OBD_FuelLevel/)).toBeInTheDocument();
  });

  // D9: 2000-6095 is OBD too. Mutant: the gate back to 1000-1255 only → 3264 appears while off.
  it('OBD signal 3264 (2000-6095 range) is absent when obd_pids=false and present when true', async () => {
    for (const on of [false, true]) {
      cleanup();
      mockAuthFetch.mockReset();
      serveWithFeatures(
        TPLX_NO_FETCH,
        makeContractFeatures({ obd_pids: on }),
        [SIGNAL_7, SIGNAL_OBD_HIGH],
      );
      render(<CampaignViewer />);
      await waitFor(() => screen.getByText(TPLX_NO_FETCH.campaignName as string));
      act(() => { screen.getByText(TPLX_NO_FETCH.campaignName as string).click(); });
      await waitFor(() => screen.getByTestId('campaign-edit-btn'));
      act(() => { screen.getByTestId('campaign-edit-btn').click(); });
      await waitFor(() => screen.getByTestId('campaign-edit-save'));

      const multiselect = createWrapper(document.body).findAllMultiselects()[0];
      expect(multiselect).toBeTruthy();
      multiselect!.openDropdown();
      if (on) {
        expect(screen.getByText(/OBD_HighRangeSignal/)).toBeInTheDocument();
      } else {
        expect(screen.queryByText(/OBD_HighRangeSignal/)).toBeNull();
        // Control: the non-OBD signal is still offered.
        expect(screen.getAllByText(/VehicleSpeed/).length).toBeGreaterThan(0);
      }
    }
  });
});

// ════════════════════════════════════════════════════════════════════════════
// Critical MUST 1: two-Save — baseline update includes signalsToFetch
// ════════════════════════════════════════════════════════════════════════════

/** Template for the two-Save critical test: has ECU1 fetch entry. */
const TPLX_TWO_SAVE: Record<string, unknown> = {
  ...BASE,
  campaignId: 'two-save',
  campaignName: 'two-save',
  description: 'd',
  collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
  signalsToCollect: [7, 901, 902], // includes both ECU1 and ECU2 signal IDs (probe shape)
  signalsToFetch: [
    {
      signalId: 901,
      functionName: 'DTC_QUERY',
      params: [1, 2, -1],
      executionFrequencyMs: 30000,
    },
  ],
};

describe('Critical: second Save carries signalsToFetch (baseline must include it)', () => {
  it('after first Save adds ECU2 and second Save removes ECU2, the second PUT carries signalsToFetch=[ECU1 only] and not description-only (mutant: baseline update without signalsToFetch → second PUT is description-only)', async () => {
    // Mutant: remove signalsToFetch from the baseline update in executePut →
    // origFetch stays [ECU1] after first save, fetchSame=true on second save,
    // second PUT is description-only { campaignId, description }.
    serveWithFeatures(TPLX_TWO_SAVE, makeContractFeatures({ uds_dtc_fetch: true }));
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TPLX_TWO_SAVE.campaignName as string));
    act(() => { screen.getByText(TPLX_TWO_SAVE.campaignName as string).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // ── First Save: add ECU2 ──────────────────────────────────────────────
    // Change ECU to ECU2 in the pending ECU select.
    const selects1 = createWrapper(document.body).findAllSelects();
    const ecuSelect1 = selects1.find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('ECU1'),
    );
    if (ecuSelect1) {
      act(() => { ecuSelect1.openDropdown(); });
      act(() => { ecuSelect1.selectOption(2); }); // ECU2
    }
    act(() => {
      const btn = Array.from(document.querySelectorAll('button')).find(
        (b) => b.textContent?.trim() === 'Add fetch query',
      );
      btn?.click();
    });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    // Wait for first PUT.
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const firstBody = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    // First PUT has two entries: ECU1 (seeded) and ECU2 (added).
    expect(firstBody.signalsToFetch).toHaveLength(2);

    // ── Second Save: remove ECU2 (fetch-entry-1) ──────────────────────────
    // After first save, `selected.signalsToFetch` must have been updated to [ECU1, ECU2].
    // Click the remove button for the second entry (index 1).
    const removeBtns = Array.from(document.querySelectorAll('button[aria-label="Remove fetch entry"]'));
    expect(removeBtns.length).toBeGreaterThanOrEqual(2);
    act(() => { (removeBtns[1] as HTMLButtonElement).click(); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    // Wait for second PUT.
    await waitFor(() => expect(putCalls()).toHaveLength(2));
    const secondBody = JSON.parse((putCalls()[1][1] as RequestInit).body as string);

    // The second PUT must carry signalsToFetch=[ECU1 only] — not description-only.
    expect(Array.isArray(secondBody.signalsToFetch)).toBe(true);
    expect(secondBody.signalsToFetch).toHaveLength(1);
    expect(secondBody.signalsToFetch[0].signalId).toBe(901); // ECU1
    // Not description-only: description-only body has exactly { campaignId, description }.
    expect(Object.prototype.hasOwnProperty.call(secondBody, 'collectionScheme')).toBe(true);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// Warning 2: ALWAYS warning reads the interval from features (not hardcoded 5 s)
// ════════════════════════════════════════════════════════════════════════════

describe('Warning 2: ALWAYS fetch warning reads interval from features', () => {
  it('ALWAYS warning shows "7 s" when features.fetch.min_trigger_interval_ms=7000 (mutant: hardcoded "5 s" → reads "5 s" not "7 s")', async () => {
    // Mutant: hardcode "5 s" → the warning says "5 s" even when min_trigger_interval_ms is 7000.
    const features = makeContractFeatures(
      { uds_dtc_fetch: true, condition_based_fetch: true },
      { fetch: { min_trigger_interval_ms: 7000 } },
    );
    await openEditModal(TPLX_NO_FETCH, features);

    // Switch the pending entry timing to "condition" (required for ALWAYS warning to appear).
    const selects = createWrapper(document.body).findAllSelects();
    const timingSelect = selects.find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Every N s'),
    );
    expect(timingSelect, 'timing select must be found').toBeTruthy();
    act(() => { timingSelect!.openDropdown(); });
    act(() => { timingSelect!.selectOption(2); }); // "When this condition holds"

    // Now find the trigger mode select (appears after switching to condition timing).
    const selects2 = createWrapper(document.body).findAllSelects();
    const triggerSelect = selects2.find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Rising edge'),
    );
    expect(triggerSelect, 'trigger mode select must be found').toBeTruthy();
    act(() => { triggerSelect!.openDropdown(); });
    act(() => { triggerSelect!.selectOption(2); }); // "Always"

    // The ALWAYS warning must appear and read "7 s" (not "5 s").
    await waitFor(() => expect(screen.getByTestId('edit-fetch-always-warning')).toBeInTheDocument());
    const warningText = screen.getByTestId('edit-fetch-always-warning').textContent ?? '';
    expect(warningText).toContain('7 s');
    expect(warningText).not.toContain('5 s');
  });
});

// ════════════════════════════════════════════════════════════════════════════
// Warning 1 (condition builder): obd_pids filter applies to builderSignalOptions
// ════════════════════════════════════════════════════════════════════════════

/** CONDITION_BASED template for ConditionExpressionEditor signal-picker tests. */
const TPLX_COND_OBD: Record<string, unknown> = {
  ...BASE,
  campaignId: 'cond-obd',
  campaignName: 'cond-obd',
  description: 'Condition-based OBD test',
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: 'signal(7) > 0',
    triggerMode: 'RISING_EDGE',
    minimumIntervalMs: 1000,
  },
  signalsToCollect: [7],
};

describe('Warning 1: OBD filter applies to condition builder (builderSignalOptions)', () => {
  it('condition builder Insert-signal picker excludes 1050 when obd_pids=false (contract fixture); multiselect also excludes it (mutant: filtered list replaced by unfiltered for condition builder → signal appears)', async () => {
    // Mutant: builderSignalOptions = Object.values(signalMap).map(...) (unfiltered) →
    // the Insert-signal Select in ConditionExpressionEditor includes OBD_FuelLevel.
    serveWithFeatures(TPLX_COND_OBD, makeContractFeatures({ obd_pids: false }), [SIGNAL_7, SIGNAL_OBD]);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TPLX_COND_OBD.campaignName as string));
    act(() => { screen.getByText(TPLX_COND_OBD.campaignName as string).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // The ConditionExpressionEditor has an "Insert signal" Select (placeholder "Choose signal…").
    const selects = createWrapper(document.body).findAllSelects();
    const insertSignalSelect = selects.find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Choose signal'),
    );
    expect(insertSignalSelect, 'Insert signal select must be present').toBeTruthy();
    act(() => { insertSignalSelect!.openDropdown(); });
    // OBD signal must NOT appear in the picker (obd_pids=false → fail-closed).
    expect(screen.queryByText(/OBD_FuelLevel/)).toBeNull();

    // Also check the multiselect (same filtered list).
    act(() => { insertSignalSelect!.closeDropdown(); });
    const multiselect = createWrapper(document.body).findAllMultiselects()[0];
    expect(multiselect).toBeTruthy();
    multiselect!.openDropdown();
    expect(screen.queryByText(/OBD_FuelLevel/)).toBeNull();
  });

  it('condition builder Insert-signal picker includes 1050 when obd_pids=true', async () => {
    cleanup();
    mockAuthFetch.mockReset();
    serveWithFeatures(TPLX_COND_OBD, makeContractFeatures({ obd_pids: true }), [SIGNAL_7, SIGNAL_OBD]);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TPLX_COND_OBD.campaignName as string));
    act(() => { screen.getByText(TPLX_COND_OBD.campaignName as string).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    const selects = createWrapper(document.body).findAllSelects();
    const insertSignalSelect = selects.find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Choose signal'),
    );
    expect(insertSignalSelect, 'Insert signal select must be present').toBeTruthy();
    act(() => { insertSignalSelect!.openDropdown(); });
    expect(screen.getByText(/OBD_FuelLevel/)).toBeInTheDocument();
  });

  it('condition builder Insert-signal picker excludes 1050 when features is null (fail-closed)', async () => {
    // features null = agent-features fetch failed; fail-closed means OBD is excluded.
    cleanup();
    mockAuthFetch.mockReset();
    // Return 500 for agent-features so editFeatures stays null.
    serve((url) => {
      if (url.endsWith('/campaigns') || url.includes('/campaigns?'))
        return { status: 200, body: { campaigns: [TPLX_COND_OBD] } };
      if (url.includes('signal-catalog'))
        return { status: 200, body: { signals: [SIGNAL_7, SIGNAL_OBD] } };
      if (url.includes('decoder-manifests'))
        return { status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } };
      if (url.includes('collection-scheme'))
        return { status: 200, body: { collectionScheme: TPLX_COND_OBD.collectionScheme } };
      if (url.includes('agent-features'))
        return { status: 500, body: { error: 'features unavailable' } };
      if (url.includes('/validate'))
        return { status: 200, body: { tree: null, partitions: [] } };
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TPLX_COND_OBD.campaignName as string));
    act(() => { screen.getByText(TPLX_COND_OBD.campaignName as string).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // With features null, obd_pids === true is false → OBD is excluded (fail-closed).
    const selects = createWrapper(document.body).findAllSelects();
    const insertSignalSelect = selects.find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Choose signal'),
    );
    expect(insertSignalSelect, 'Insert signal select must be present').toBeTruthy();
    act(() => { insertSignalSelect!.openDropdown(); });
    expect(screen.queryByText(/OBD_FuelLevel/)).toBeNull();
  });
});
