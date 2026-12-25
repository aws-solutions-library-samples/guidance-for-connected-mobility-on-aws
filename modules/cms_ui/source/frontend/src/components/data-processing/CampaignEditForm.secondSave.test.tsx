// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Issue 2026-12-07-campaign-edit-second-save-rewrites-rows: the unchanged check compares the
// signals with each Read DTCs entry's signalId merged in on both sides (the multiselect may not
// show it; the PUT and the stored row carry it), so an unchanged Save is description-only.
//
// Cases (brief-ui.md; stage 4 decisions.md, review g6 cycle 3 Suggestion 1):
//   MUST 1  add a Read DTCs query, Save (content PUT with the fetch signal), Save again unchanged
//           → description-only PUT {campaignId, description}.
//   MUST 2  stored campaign whose signalsToCollect already has the fetch signal, saved unchanged
//           → description-only.
//   MUST 3  deselect the fetch signal in the multiselect while its query remains → description-only.
//   MUST 4a after a Save that added a normal signal, an unchanged Save is description-only (the
//           baseline moved to the saved list).
//   MUST 4b add a query, Save, remove the query, Save → content PUT without the query's signal and
//           with signalsToFetch []; a third unchanged Save is description-only.
//
// Mutants (architect's mut_ui.py and review p51 cycle 1): comparison back to multiselect vs stored
// only; either side without the fetch ids; description-only PUT carrying signalsToCollect; the
// baseline update keeping the old signalsToCollect (4a); the content PUT re-merging the stored
// signalsToFetch ids (4b).

import React from 'react';
import { act, render, screen, waitFor, cleanup } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { contractFeatures as makeContractFeatures } from '../commons/__fixtures__/agentFeaturesFixture';

vi.mock('../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

import { authFetch } from '../../utils/authFetch';
import CampaignViewer from './CampaignViewer';

const mockAuthFetch = vi.mocked(authFetch);

// ── Signal fixtures ────────────────────────────────────────────────────────

const SIGNAL_7 = {
  signal_id: 7,
  signal_name: 'VehicleSpeed',
  signal_group: 'motion',
  vss_path: 'Vehicle.Speed',
  unit: 'km/h',
};

const SIGNAL_8 = {
  signal_id: 8,
  signal_name: 'EngineRPM',
  signal_group: 'engine',
  vss_path: 'Vehicle.Engine.Speed',
  unit: 'rpm',
};

// Signal whose ID matches the fetch-query signalId (ECU1 → 901).
// Including it in the catalog gives the token a friendly name.
const SIGNAL_DTC = {
  signal_id: 901,
  signal_name: 'DTC_ECU1',
  signal_group: 'dtc',
  vss_path: 'Vehicle.OBD.DTC1',
  unit: '',
};

// ── Template fixtures ──────────────────────────────────────────────────────

const BASE = { status: 'RUNNING', targetArn: 'template', decoderManifestId: 'meridian-azimuth-v1' };

/** Campaign with no fetch entries — starting point for MUST 1 (add-then-second-save). */
const TPLX_PLAIN: Record<string, unknown> = {
  ...BASE,
  campaignId: 'plain',
  campaignName: 'plain',
  description: 'Plain campaign',
  collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
  signalsToCollect: [7],
};

/**
 * Campaign where the fetch signal (901) is ALREADY in signalsToCollect —
 * this is the state executePut writes after a first-save that merged the fetch
 * signal into the baseline.  Used by MUST 2 (unchanged save) and MUST 3 (deselect).
 */
const TPLX_MERGED: Record<string, unknown> = {
  ...BASE,
  campaignId: 'merged',
  campaignName: 'merged',
  description: 'Merged campaign',
  collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
  signalsToCollect: [7, 901],
  signalsToFetch: [
    {
      signalId: 901,
      functionName: 'DTC_QUERY' as const,
      params: [1, 2, -1],
      executionFrequencyMs: 30000,
    },
  ],
};

// ── Mock-fetch helpers ─────────────────────────────────────────────────────

const PUT_OK = {
  updatedRows: ['x'],
  previouslyDrifted: [],
  vanished: [],
  undecodableSignals: [],
  duplicateSignals: [],
};

function serveTemplate(
  tpl: Record<string, unknown>,
  signals: unknown[] = [SIGNAL_7],
  features: unknown = makeContractFeatures({ uds_dtc_fetch: true }),
) {
  mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
    const url = String(u);
    if (init?.method === 'PUT') {
      return { ok: true, status: 200, json: async () => PUT_OK } as Response;
    }
    if (url.endsWith('/campaigns') || url.includes('/campaigns?')) {
      return { ok: true, status: 200, json: async () => ({ campaigns: [tpl] }) } as Response;
    }
    if (url.includes('signal-catalog')) {
      return { ok: true, status: 200, json: async () => ({ signals }) } as Response;
    }
    if (url.includes('decoder-manifests')) {
      return { ok: true, status: 200, json: async () => ({ decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] }) } as Response;
    }
    if (url.includes('collection-scheme')) {
      return { ok: true, status: 200, json: async () => ({ collectionScheme: tpl.collectionScheme }) } as Response;
    }
    if (url.includes('agent-features')) {
      return { ok: true, status: 200, json: async () => features } as Response;
    }
    if (url.includes('/validate')) {
      return { ok: true, status: 200, json: async () => ({ tree: null, partitions: [] }) } as Response;
    }
    return { ok: false, status: 404, json: async () => ({ error: 'not found' }) } as Response;
  });
}

async function openEditModal(
  tpl: Record<string, unknown>,
  signals: unknown[] = [SIGNAL_7],
  features: unknown = makeContractFeatures({ uds_dtc_fetch: true }),
) {
  serveTemplate(tpl, signals, features);
  render(<CampaignViewer />);
  await waitFor(() => screen.getByText(tpl.campaignName as string));
  act(() => { screen.getByText(tpl.campaignName as string).click(); });
  await waitFor(() => screen.getByTestId('campaign-edit-btn'));
  act(() => { screen.getByTestId('campaign-edit-btn').click(); });
  await waitFor(() => screen.getByTestId('campaign-edit-save'));
}

const putCalls = () =>
  mockAuthFetch.mock.calls.filter(([, init]) => (init as RequestInit)?.method === 'PUT');

beforeEach(() => mockAuthFetch.mockReset());
afterEach(cleanup);

// ════════════════════════════════════════════════════════════════════════════
// MUST 1: add Read DTCs query → first Save → second Save (unchanged) → desc-only
// ════════════════════════════════════════════════════════════════════════════

describe('F7 MUST 1: second Save after adding a Read DTCs query → description-only PUT', () => {
  it('first Save carries fetch signal in signalsToCollect; second Save (unchanged) is {campaignId, description} only (mutant M1/M2: sigsSame uses multiselect only → second Save is content PUT)', async () => {
    // The baseline for the second Save comes from executePut's update of `selected`, not from
    // load() (which never sets `selected`); the list mock below changes after the first PUT only
    // so the campaign table shows what was saved.
    let savesDone = 0;
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (init?.method === 'PUT') {
        savesDone++;
        return { ok: true, status: 200, json: async () => PUT_OK } as Response;
      }
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) {
        const tpl = savesDone >= 1
          ? {
              ...TPLX_PLAIN,
              signalsToCollect: [7, 901],
              signalsToFetch: [{ signalId: 901, functionName: 'DTC_QUERY', params: [1, 2, -1], executionFrequencyMs: 30000 }],
            }
          : TPLX_PLAIN;
        return { ok: true, status: 200, json: async () => ({ campaigns: [tpl] }) } as Response;
      }
      if (url.includes('signal-catalog')) {
        return { ok: true, status: 200, json: async () => ({ signals: [SIGNAL_7] }) } as Response;
      }
      if (url.includes('decoder-manifests')) {
        return { ok: true, status: 200, json: async () => ({ decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] }) } as Response;
      }
      if (url.includes('collection-scheme')) {
        return { ok: true, status: 200, json: async () => ({ collectionScheme: TPLX_PLAIN.collectionScheme }) } as Response;
      }
      if (url.includes('agent-features')) {
        return { ok: true, status: 200, json: async () => makeContractFeatures({ uds_dtc_fetch: true }) } as Response;
      }
      if (url.includes('/validate')) {
        return { ok: true, status: 200, json: async () => ({ tree: null, partitions: [] }) } as Response;
      }
      return { ok: false, status: 404, json: async () => ({ error: 'not found' }) } as Response;
    });

    render(<CampaignViewer />);
    await waitFor(() => screen.getByText('plain'));
    act(() => { screen.getByText('plain').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // Add ECU1 fetch query (default pending state: ECU1, 30 s, time-based).
    act(() => {
      const btn = Array.from(document.querySelectorAll('button')).find(
        b => b.textContent?.trim() === 'Add fetch query',
      );
      btn?.click();
    });

    // ── First Save ─────────────────────────────────────────────────────────
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));

    const first = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    // Content PUT: has collectionScheme and fetch signal in signalsToCollect.
    expect(first.collectionScheme).toBeDefined();
    expect((first.signalsToCollect as number[]).includes(901)).toBe(true);

    // Wait for submitting to clear (Save button re-enabled) before second click.
    await waitFor(() =>
      expect(screen.getByTestId('campaign-edit-save')).not.toBeDisabled(),
    );

    // ── Second Save (no change) ─────────────────────────────────────────────
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(2));

    const second = JSON.parse((putCalls()[1][1] as RequestInit).body as string);
    // Must be exactly {campaignId, description} — no collectionScheme, no signalsToCollect.
    expect(second).toEqual({ campaignId: 'plain', description: 'Plain campaign' });
  });
});

// ════════════════════════════════════════════════════════════════════════════
// MUST 2: stored campaign already has fetch signal in signalsToCollect
// ════════════════════════════════════════════════════════════════════════════

describe('F7 MUST 2: stored campaign with fetch signal in signalsToCollect → description-only on unchanged save', () => {
  it('opening a campaign where signalsToCollect already includes the fetch signal and saving unchanged → description-only PUT (mutant M2: merged without fetch ids → sigsSame false → content PUT; mutant M4: desc-only PUT has signalsToCollect)', async () => {
    await openEditModal(TPLX_MERGED);

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));

    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    // Exactly {campaignId, description} — the merged signal list equals the baseline.
    expect(body).toEqual({ campaignId: 'merged', description: 'Merged campaign' });
  });
});

// ════════════════════════════════════════════════════════════════════════════
// MUST 3: deselect the fetch signal token from the multiselect
// ════════════════════════════════════════════════════════════════════════════

describe('F7 MUST 3: deselect fetch signal token from multiselect while query remains → description-only', () => {
  it('dismissing the signal 901 token from the multiselect while the fetch query remains → description-only PUT (mutant M1: curSigs loses 901 → sigsSame false → content PUT)', async () => {
    // signal 901 is in the catalog so it gets a named token "DTC_ECU1 (dtc)".
    await openEditModal(TPLX_MERGED, [SIGNAL_7, SIGNAL_DTC]);

    // Find the signals Multiselect and locate the DTC_ECU1 token.
    const multiselect = createWrapper(document.body).findAllMultiselects()[0];
    expect(multiselect, 'signals Multiselect must be present').toBeTruthy();

    const tokens = multiselect!.findTokens();
    // With signalsToCollect:[7, 901], both VehicleSpeed and DTC_ECU1 tokens should be present.
    const token901 = tokens.find(t => {
      const text = t.getElement().textContent ?? '';
      return text.includes('DTC_ECU1') || text.includes('signal_901');
    });
    expect(token901, 'token for fetch signal 901 must be present in multiselect').toBeTruthy();

    // Dismiss the token — this removes 901 from editSignals (the multiselect selection).
    // The fetch query {signalId: 901} still remains in editFetchEntries.
    act(() => { token901!.findDismiss().click(); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));

    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    // The merged list (fetch ids add 901 back) equals the baseline → description-only.
    expect(body).toEqual({ campaignId: 'merged', description: 'Merged campaign' });
  });
});

// ════════════════════════════════════════════════════════════════════════════
// MUST 4a / 4b: controls after a first Save
// ════════════════════════════════════════════════════════════════════════════

const putBody = (n: number) => JSON.parse((putCalls()[n][1] as RequestInit).body as string);

async function save(n: number) {
  await waitFor(() => expect(screen.getByTestId('campaign-edit-save')).not.toBeDisabled());
  act(() => { screen.getByTestId('campaign-edit-save').click(); });
  await waitFor(() => expect(putCalls()).toHaveLength(n));
  return putBody(n - 1);
}

describe('F7 MUST 4a: a Save that adds a normal signal moves the baseline', () => {
  it('add EngineRPM, Save → content PUT [7, 8]; Save unchanged → description-only (mutant: baseline keeps the old signalsToCollect)', async () => {
    await openEditModal(TPLX_PLAIN, [SIGNAL_7, SIGNAL_8]);
    const multiselect = createWrapper(document.body).findAllMultiselects()[0];
    expect(multiselect, 'signals Multiselect must be present').toBeTruthy();
    act(() => { multiselect!.openDropdown(); });
    act(() => { multiselect!.selectOptionByValue('8'); });

    const first = await save(1);
    expect(first.collectionScheme).toBeDefined();
    expect([...(first.signalsToCollect as number[])].sort((a, b) => a - b)).toEqual([7, 8]);

    const second = await save(2);
    expect(second).toEqual({ campaignId: 'plain', description: 'Plain campaign' });
  });
});

describe('F7 MUST 4b: removing a query after a Save drops its signal', () => {
  it('add query, Save; remove it, Save → content PUT [7], signalsToFetch []; third Save unchanged → description-only (mutant: PUT re-merges stored fetch ids)', async () => {
    await openEditModal(TPLX_PLAIN);
    act(() => {
      const btn = Array.from(document.querySelectorAll('button')).find(
        b => b.textContent?.trim() === 'Add fetch query',
      );
      btn?.click();
    });

    const first = await save(1);
    expect([...(first.signalsToCollect as number[])].sort((a, b) => a - b)).toEqual([7, 901]);
    expect(first.signalsToFetch).toHaveLength(1);

    const removeBtns = Array.from(document.querySelectorAll('button[aria-label="Remove fetch entry"]'));
    expect(removeBtns).toHaveLength(1);
    act(() => { (removeBtns[0] as HTMLButtonElement).click(); });

    const second = await save(2);
    expect(second.collectionScheme).toBeDefined();
    expect(second.signalsToCollect).toEqual([7]);
    expect(second.signalsToFetch).toEqual([]);

    const third = await save(3);
    expect(third).toEqual({ campaignId: 'plain', description: 'Plain campaign' });
  });
});
