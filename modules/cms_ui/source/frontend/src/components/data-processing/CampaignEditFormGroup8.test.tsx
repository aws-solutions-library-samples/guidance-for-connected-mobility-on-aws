// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Unit tests for the Group 8 edit form rewrite (T8.1).
//
// Verifies:
//  - test_noop_save_sends_stored_scheme:
//      For each stored shape (time-based; simple condition without spaces; compound;
//      alarms; options with postTriggerCollectionDuration/spoolingMode/signalOptions;
//      S&F confirm), changing only the manifest and saving sends a PUT whose
//      collectionScheme deep-equals the stored scheme.
//      Mutants: re-emit expression from builder (changes nospace text); drop
//      unmodelled signalOptions keys (maxSampleCount missing) → both caught.
//  - test_edited_condition_rebuilt:
//      Change a builder threshold → PUT carries the new expression; other stored
//      keys (triggerMode, minimumIntervalMs) are kept unchanged.
//  - test_never_sends_signalsToFetch:
//      Stored template carries signalsToFetch; PUT body has no such key.
//      Mutant: body spread from loaded template → caught.
//  - test_snf_save_confirms:
//      Cancel sends no PUT; Confirm sends it.
//      Mutant: no modal (proceed without confirmation) → caught.

import React from 'react';
import { act, render, screen, waitFor, cleanup } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

// ── Mocks ─────────────────────────────────────────────────────────────────────
vi.mock('../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

import { authFetch } from '../../utils/authFetch';
import CampaignViewer from './CampaignViewer';
import {
  eventCaptureSchemeFields, preTriggerOptions, defaultEventCapture,
} from '../commons/campaign-condition/eventCaptureFields';

const mockAuthFetch = vi.mocked(authFetch);

// ── Signal fixtures ───────────────────────────────────────────────────────────

const SIGNAL_7 = { signal_id: 7, signal_name: 'VehicleSpeed', signal_group: 'motion', vss_path: 'Vehicle.Speed', unit: 'km/h' };
const SIGNAL_1 = { signal_id: 1, signal_name: 'BrakeForce', signal_group: 'safety', vss_path: 'Vehicle.Chassis.Axle.Row1.Wheel.Left.Brake.Force', unit: 'N' };
const SIGNAL_2 = { signal_id: 2, signal_name: 'RPM', signal_group: 'engine', vss_path: 'Vehicle.Powertrain.Engine.Speed', unit: 'rpm' };

const ALL_SIGNALS = [SIGNAL_7, SIGNAL_1, SIGNAL_2];

// ── Template fixtures ─────────────────────────────────────────────────────────

const BASE_TEMPLATE = {
  status: 'RUNNING',
  targetArn: 'template',
  decoderManifestId: 'meridian-azimuth-v1',
};

/** Noop fixture 1: TIME_BASED */
const TPLX_TIME = {
  ...BASE_TEMPLATE,
  campaignId: 'noop-time',
  campaignName: 'noop-time',
  description: 'Time-based noop',
  collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
  signalsToCollect: [7],
};

/** Noop fixture 2: simple condition WITHOUT spaces around operator */
const TPLX_SIMPLE_NOSPACE = {
  ...BASE_TEMPLATE,
  campaignId: 'noop-simple-ns',
  campaignName: 'noop-simple-ns',
  description: 'Simple condition without spaces',
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: 'signal(7)>5',
    triggerMode: 'RISING_EDGE',
    minimumIntervalMs: 1000,
  },
  signalsToCollect: [7],
};

/** Noop fixture 3: compound condition (AND + window function) */
const TPLX_COMPOUND = {
  ...BASE_TEMPLATE,
  campaignId: 'noop-compound',
  campaignName: 'noop-compound',
  description: 'Compound condition',
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: 'signal(1) > 0 AND last_window_avg(signal(2), 1000) < 5',
    triggerMode: 'ALWAYS',
    minimumIntervalMs: 500,
  },
  signalsToCollect: [1, 2],
};

/** Noop fixture 4: alarms expression (multi_rising_edge_trigger) */
const TPLX_ALARMS = {
  ...BASE_TEMPLATE,
  campaignId: 'noop-alarms',
  campaignName: 'noop-alarms',
  description: 'Alarms expression',
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: "multi_rising_edge_trigger('speedAlert', signal(7) > 100)",
    triggerMode: 'RISING_EDGE',
    minimumIntervalMs: 2000,
  },
  signalsToCollect: [7],
};

/** Noop fixture 5: condition with event-capture options and unmodelled signalOptions key */
const TPLX_OPTIONS = {
  ...BASE_TEMPLATE,
  campaignId: 'noop-options',
  campaignName: 'noop-options',
  description: 'Options with unmodelled keys',
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: 'signal(7) > 0',
    triggerMode: 'RISING_EDGE',
    minimumIntervalMs: 1000,
    postTriggerCollectionDuration: 3000, // 3 s in ms
    spoolingMode: 'TO_DISK',
    signalOptions: { '7': { maxSampleCount: 1 } }, // unmodelled key (pre-trigger)
  },
  signalsToCollect: [7],
};

/** Noop fixture 6: S&F with dataPartitions (triggers confirm modal) */
const SNF_PARTITION = {
  id: 'rawData',
  storageOptions: {
    storageLocation: 'rawData',
    maximumSize: { unit: 'MB', value: 50 },
    minimumTimeToLive: { unit: 'DAYS', value: 7 },
  },
  uploadOptions: { expression: 'signal(7) > 10' },
};

const TPLX_SNF = {
  ...BASE_TEMPLATE,
  campaignId: 'noop-snf',
  campaignName: 'noop-snf',
  description: 'S&F campaign',
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: 'signal(7) > 0',
    triggerMode: 'RISING_EDGE',
    minimumIntervalMs: 1000,
    dataPartitions: [SNF_PARTITION],
  },
  signalsToCollect: [7],
};

/** Fixture for test_edited_condition_rebuilt */
const TPLX_REBUILD = {
  ...BASE_TEMPLATE,
  campaignId: 'rebuild-cond',
  campaignName: 'rebuild-cond',
  description: 'Rebuild condition test',
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: 'signal(7) > 0',
    triggerMode: 'ALWAYS',
    minimumIntervalMs: 2000,
  },
  signalsToCollect: [7],
};

/** Fixture for test_never_sends_signalsToFetch (has signalsToFetch in template row) */
const TPLX_WITH_STF = {
  ...BASE_TEMPLATE,
  campaignId: 'has-fetch',
  campaignName: 'has-fetch',
  description: 'Template with signalsToFetch',
  collectionScheme: { type: 'TIME_BASED', periodMs: 5000 },
  signalsToCollect: [7],
  // These must NEVER appear in the PUT body:
  signalsToFetch: [{ signalId: 100, maxSampleCount: 10, timeoutMs: 500 }],
  owner: 'some-owner',
  syncId: 'xyz123',
};

// ── Mock-fetch helper ─────────────────────────────────────────────────────────

type FetchRoute = (url: string, init: RequestInit | undefined) => { status: number; body: unknown } | undefined;

function serve(route: FetchRoute, putResponse?: { status: number; body: unknown }) {
  const defaultPutResponse = putResponse ?? {
    status: 200,
    body: { updatedRows: ['noop-time'], previouslyDrifted: [], vanished: [], undecodableSignals: [], duplicateSignals: [] },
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

/** Returns a fresh serve() that includes the given template with two manifests. */
function serveG8(
  tpl: any,
  putResponse?: { status: number; body: unknown },
  extraValidate?: { tree?: any; partitions?: any[] },
) {
  serve((url, init) => {
    if (url.endsWith('/campaigns') || url.includes('/campaigns?')) {
      return { status: 200, body: { campaigns: [tpl] } };
    }
    if (url.includes('signal-catalog')) {
      return { status: 200, body: { signals: ALL_SIGNALS } };
    }
    if (url.includes('decoder-manifests')) {
      return {
        status: 200,
        body: {
          decoderManifests: [
            { decoderManifestName: 'meridian-azimuth-v1' },
            { decoderManifestName: 'meridian-zephyr-v1' }, // second manifest for switching
          ],
        },
      };
    }
    if (url.includes('collection-scheme')) {
      return { status: 200, body: { collectionScheme: tpl.collectionScheme } };
    }
    if (url.includes('agent-features')) {
      return {
        status: 200,
        body: { features: { store_and_forward: true }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 100 * 1024 * 1024 }, reasons: {} },
      };
    }
    if (url.includes('/validate') && init?.method === 'POST') {
      if (extraValidate !== undefined) {
        return { status: 200, body: { tree: extraValidate.tree ?? null, partitions: extraValidate.partitions ?? [] } };
      }
      const cs = tpl.collectionScheme ?? {};
      if (cs.type === 'CONDITION_BASED') {
        const expr: string = cs.conditionExpression ?? '';
        // Compound expressions (AND/OR) cannot be represented as a single-row
        // builder tree → expression mode (tree: null).
        if (/ AND | OR /i.test(expr)) {
          return { status: 200, body: { tree: null, partitions: [] } };
        }
        // Alarms (multi_rising_edge_trigger) → mret tree.
        const mretM = /multi_rising_edge_trigger\('([^']+)',\s*signal\((\d+)\)\s*(>=|<=|!=|>|<|==)\s*(-?\d+(?:\.\d+)?)/.exec(expr);
        if (mretM) {
          return {
            status: 200,
            body: {
              tree: { mret: [[mretM[1], { cmp: mretM[3], left: { signal: Number(mretM[2]) }, right: { const: Number(mretM[4]) } }]] },
              partitions: [],
            },
          };
        }
        // Simple single-cmp expression.
        const m = /signal\((\d+)\)\s*(>=|<=|!=|>|<|==)\s*(-?\d+(?:\.\d+)?)/.exec(expr);
        if (m) {
          return {
            status: 200,
            body: {
              tree: { cmp: m[2], left: { signal: Number(m[1]) }, right: { const: Number(m[3]) } },
              partitions: [],
            },
          };
        }
      }
      return { status: 200, body: { tree: null, partitions: [] } };
    }
  }, putResponse);
}

/** Returns all PUT /campaigns calls that have been made. */
const putCalls = () =>
  mockAuthFetch.mock.calls.filter(([, init]) => (init as RequestInit)?.method === 'PUT');

// ── Helpers ───────────────────────────────────────────────────────────────────

/** Open the edit modal for the given template. */
async function openG8EditModal(tpl: any) {
  serveG8(tpl, {
    status: 200,
    body: {
      campaignId: tpl.campaignId,
      updatedRows: [tpl.campaignId],
      previouslyDrifted: [],
      vanished: [],
      undecodableSignals: [],
      duplicateSignals: [],
    },
  });
  render(<CampaignViewer />);
  await waitFor(() => screen.getByText(tpl.campaignName));
  act(() => { screen.getByText(tpl.campaignName).click(); });
  await waitFor(() => screen.getByTestId('campaign-edit-btn'));
  act(() => { screen.getByTestId('campaign-edit-btn').click(); });
  await waitFor(() => screen.getByTestId('campaign-edit-save'));
}

/** Change the decoder manifest from 'All models' to 'Only cars using meridian-azimuth-v1' (triggers content path). */
async function switchManifest() {
  await waitFor(() => {
    const allSelects = createWrapper(document.body).findAllSelects();
    return expect(
      allSelects.some((s) => s.findTrigger()?.getElement()?.textContent?.includes('All models')),
    ).toBe(true);
  });
  const allSelects = createWrapper(document.body).findAllSelects();
  const manifestSelect = allSelects.find((s) =>
    s.findTrigger()?.getElement()?.textContent?.includes('All models'),
  )!;
  act(() => { manifestSelect.openDropdown(); });
  act(() => { manifestSelect.selectOption(2); }); // 'Only cars using meridian-azimuth-v1'
}

/** Wait for the ConditionBuilder threshold input (placeholder "0") to be in the DOM. */
async function waitForBuilder() {
  await waitFor(() => {
    const inputs = createWrapper(document.body).findAllInputs();
    expect(
      inputs.some((i) => i.findNativeInput().getElement().placeholder === '0'),
      'ConditionBuilder threshold (placeholder="0") must be in the DOM',
    ).toBe(true);
  });
}

/** Find the ConditionBuilder threshold input by its placeholder "0". */
function findThreshold() {
  return createWrapper(document.body)
    .findAllInputs()
    .find((i) => i.findNativeInput().getElement().placeholder === '0');
}

// ── Tests ─────────────────────────────────────────────────────────────────────

beforeEach(() => mockAuthFetch.mockReset());
afterEach(cleanup);

// ════════════════════════════════════════════════════════════════════════════
// test_noop_save_sends_stored_scheme
//
// For each fixture: change the manifest only (triggers content path), save.
// PUT's collectionScheme must deep-equal the stored scheme.
//
// Mutant M1: re-emit the expression from the builder on an untouched condition
//   → signal(7)>5 would become signal(7) > 5 → test fails because deep-equal fails.
// Mutant M2: drop unmodelled signalOptions keys (maxSampleCount)
//   → signalOptions would be {} or missing → deep-equal fails.
// ════════════════════════════════════════════════════════════════════════════

describe('time-based period edit keeps stored options', () => {
  // Architect fix on T8.1: the TIME_BASED branch rebuilt the scheme as {type, periodMs}, dropping stored option keys.
  // Mutant "rebuild from scratch on a period edit" fails this test.
  it('editing the period keeps spoolingMode and signalOptions', async () => {
    const tpl = {
      ...TPLX_TIME,
      campaignId: 'time-opts',
      campaignName: 'time-opts',
      collectionScheme: {
        type: 'TIME_BASED', periodMs: 10000, spoolingMode: 'TO_DISK',
        signalOptions: { '7': { maxSampleCount: 1 } },
      },
    };
    await openG8EditModal(tpl);
    const period = createWrapper(document.body).findAllInputs().find(
      (i) => i.getElement().closest('[data-testid="edit-period-ms"]') || i.getElement().getAttribute('data-testid') === 'edit-period-ms',
    )!;
    act(() => { period.setInputValue('20000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(body.collectionScheme).toEqual({
      type: 'TIME_BASED', periodMs: 20000, spoolingMode: 'TO_DISK', signalOptions: { '7': { maxSampleCount: 1 } },
    });
  });
});

describe('test_noop_save_sends_stored_scheme', () => {
  it('[noop 1] TIME_BASED: manifest change → stored collectionScheme sent verbatim (M1 N/A for time-based)', async () => {
    await openG8EditModal(TPLX_TIME);
    await switchManifest();
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(body.collectionScheme).toEqual(TPLX_TIME.collectionScheme);
  });

  it('[noop 2] simple condition WITHOUT spaces: stored expression sent verbatim (M1: re-emit → signal(7) > 5 ≠ signal(7)>5)', async () => {
    await openG8EditModal(TPLX_SIMPLE_NOSPACE);
    // The validate call returns a tree → builder mode (threshold=5, signalId=7).
    // The builder would emit "signal(7) > 5" (with spaces), not "signal(7)>5" (stored).
    // With dirty=false, the STORED text must be used.
    await waitForBuilder(); // wait for validate to complete and builder to appear
    await switchManifest();
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    // The stored expression has no spaces. M1 mutant would emit with spaces.
    expect(body.collectionScheme).toEqual(TPLX_SIMPLE_NOSPACE.collectionScheme);
    expect(body.collectionScheme.conditionExpression).toBe('signal(7)>5');
  });

  it('[noop 3] compound condition (AND + window fn): stored expression sent verbatim', async () => {
    await openG8EditModal(TPLX_COMPOUND);
    // validate returns tree:null for compound → expression mode (no builder shown)
    await switchManifest();
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(body.collectionScheme).toEqual(TPLX_COMPOUND.collectionScheme);
  });

  it('[noop 4] alarms expression: stored expression sent verbatim', async () => {
    await openG8EditModal(TPLX_ALARMS);
    // validate returns tree:null for mret expression → expression mode
    await switchManifest();
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(body.collectionScheme).toEqual(TPLX_ALARMS.collectionScheme);
  });

  it('[noop 5] options (postTrigger, spooling, unmodelled signalOptions): all preserved verbatim (M2: drop maxSampleCount → fails)', async () => {
    await openG8EditModal(TPLX_OPTIONS);
    // validate returns a tree for signal(7) > 0 → builder mode
    await waitForBuilder();
    await switchManifest();
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    // M2: a mutant that forgets unmodelled keys would have signalOptions = {} or missing.
    expect(body.collectionScheme).toEqual(TPLX_OPTIONS.collectionScheme);
    // Explicit check for the unmodelled key:
    expect(body.collectionScheme.signalOptions?.['7']?.maxSampleCount).toBe(1);
  });

  it('[noop 6] S&F: confirm modal shown; after confirm, stored scheme sent verbatim', async () => {
    await openG8EditModal(TPLX_SNF);
    await waitForBuilder();
    await switchManifest();
    // Clicking Save should show the S&F confirmation modal (not send the PUT yet).
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    // Modal confirmation text must appear.
    await waitFor(() =>
      expect(screen.getByText(/saving deletes the data each car has stored/i)).toBeInTheDocument(),
    );
    // No PUT sent yet.
    expect(putCalls()).toHaveLength(0);
    // Confirm → PUT sent.
    act(() => { screen.getByTestId('snf-confirm-btn').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(body.collectionScheme).toEqual(TPLX_SNF.collectionScheme);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// test_edited_condition_rebuilt
//
// Change a builder threshold → PUT carries the new expression.
// Other stored keys (triggerMode, minimumIntervalMs) are kept unchanged.
// ════════════════════════════════════════════════════════════════════════════

describe('test_edited_condition_rebuilt', () => {
  it('changing a builder threshold rebuilds the condition expression; stored trigger/interval kept', async () => {
    await openG8EditModal(TPLX_REBUILD);
    await waitForBuilder(); // validate returns tree for signal(7) > 0 → builder mode

    // Change the threshold from 0 to 50 (makes condition dirty).
    const thresholdInput = findThreshold();
    expect(thresholdInput, 'builder threshold must be present').toBeTruthy();
    act(() => { thresholdInput!.setInputValue('50'); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);

    // New expression from the rebuilt builder:
    expect(body.collectionScheme.conditionExpression).toBe('signal(7) > 50');
    // Stored trigger and interval keys are preserved (not rebuilt since only threshold changed):
    expect(body.collectionScheme.triggerMode).toBe('ALWAYS');
    expect(body.collectionScheme.minimumIntervalMs).toBe(2000);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// test_never_sends_signalsToFetch
//
// Stored template row carries signalsToFetch; PUT body must not include it.
// Mutant: body spread from the loaded template → caught because signalsToFetch appears.
// ════════════════════════════════════════════════════════════════════════════

describe('test_never_sends_signalsToFetch', () => {
  it('PUT body never carries signalsToFetch even when it is on the stored template', async () => {
    await openG8EditModal(TPLX_WITH_STF);
    // Change period to trigger content path (time-based, scheme type change marks dirty).
    const allSelects = createWrapper(document.body).findAllSelects();
    const schemeSelect = allSelects.find(
      (s) => s.getElement().getAttribute('data-testid') === 'edit-scheme-type',
    )!;
    // No need to change scheme type — just change the manifest to trigger content path.
    await switchManifest();

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);

    // The PUT body must not carry signalsToFetch (server refuses it).
    expect(Object.prototype.hasOwnProperty.call(body, 'signalsToFetch')).toBe(false);
    // Nor any other server-managed fields from the template row:
    expect(Object.prototype.hasOwnProperty.call(body, 'owner')).toBe(false);
    expect(Object.prototype.hasOwnProperty.call(body, 'syncId')).toBe(false);
    // Exactly five fields in the content path:
    expect(Object.keys(body)).toEqual(
      expect.arrayContaining(['campaignId', 'description', 'collectionScheme', 'signalsToCollect', 'restrictToDecoderManifest']),
    );
    expect(Object.keys(body)).toHaveLength(5);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// test_snf_save_confirms
//
// An S&F campaign's save button shows the confirmation modal first.
// Cancel: no PUT. Confirm: PUT sent.
// Mutant "no modal" (proceed without confirmation): test_snf_cancel fails because
// PUT is sent when it should not be.
// ════════════════════════════════════════════════════════════════════════════

describe('test_snf_save_confirms', () => {
  it('Cancel sends no PUT (mutant "no modal" → this test fails)', async () => {
    await openG8EditModal(TPLX_SNF);
    await waitForBuilder();
    await switchManifest();

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    // Confirmation modal must appear.
    await waitFor(() =>
      expect(screen.getByText(/saving deletes the data each car has stored/i)).toBeInTheDocument(),
    );
    // Cancel.
    act(() => { screen.getByTestId('snf-cancel-btn').click(); });

    // No PUT sent.
    await new Promise(resolve => setTimeout(resolve, 50)); // let any pending effects run
    expect(putCalls()).toHaveLength(0);
  });

  it('Confirm sends the PUT', async () => {
    await openG8EditModal(TPLX_SNF);
    await waitForBuilder();
    await switchManifest();

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() =>
      expect(screen.getByText(/saving deletes the data each car has stored/i)).toBeInTheDocument(),
    );
    // Confirm.
    act(() => { screen.getByTestId('snf-confirm-btn').click(); });

    await waitFor(() => expect(putCalls()).toHaveLength(1));
    // The PUT body is the full campaign content (not just description).
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(Object.prototype.hasOwnProperty.call(body, 'collectionScheme')).toBe(true);
    expect(body.collectionScheme.dataPartitions).toHaveLength(1);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// W7: Tests for the seven surviving probe mutants
//
// Each test is paired with its named mutant. The mutant is described in the
// test comment and the test name ends with the mutant description in parens.
// ════════════════════════════════════════════════════════════════════════════

/** Faithful /validate stub: refuses bodies without campaignName the way the real
 *  handler does (data_processing_api.py validate_campaign, CAMPAIGN_NAME_REQUIRED). */
function faithfulValidate(tree: unknown, partitions: unknown[] = []) {
  return (b: any) =>
    b.campaignName
      ? { status: 200, body: { ok: true, errors: [], warnings: [], tree, partitions } }
      : {
          status: 400,
          body: {
            ok: false,
            error: 'campaignName is required',
            errors: [{ code: 'CAMPAIGN_NAME_REQUIRED', message: 'campaignName is required' }],
          },
        };
}

/** Returns all /validate POST calls. */
const validateCalls = () =>
  mockAuthFetch.mock.calls.filter(
    ([u, i]) => String(u).includes('/validate') && (i as RequestInit)?.method === 'POST',
  );

const tick = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

// ── Feature-gate tests ────────────────────────────────────────────────────────

describe('W7 feature gates', () => {
  const condTpl = {
    ...BASE_TEMPLATE,
    campaignId: 'gate-cond',
    campaignName: 'gate-cond',
    description: 'gate test',
    collectionScheme: {
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(7) > 5',
      triggerMode: 'RISING_EDGE',
      minimumIntervalMs: 1000,
    },
    signalsToCollect: [7],
  };

  it('alarms tab disabled when features=403 (load-failed); mutant "alarms gate removed" caught', async () => {
    // Mutant: remove the guard that disables the alarms tab → tab would be enabled.
    serve((url, init) => {
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return { status: 200, body: { campaigns: [condTpl] } };
      if (url.includes('signal-catalog')) return { status: 200, body: { signals: ALL_SIGNALS } };
      if (url.includes('decoder-manifests')) return { status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } };
      if (url.includes('collection-scheme')) return { status: 200, body: { collectionScheme: condTpl.collectionScheme } };
      if (url.includes('agent-features')) return { status: 403, body: { error: 'Forbidden' } };
      if (url.includes('/validate') && init?.method === 'POST') return { status: 200, body: { tree: null, partitions: [] } };
    });
    const { screen: s } = { screen };
    render(<CampaignViewer />);
    await waitFor(() => s.getByText(condTpl.campaignName));
    act(() => { s.getByText(condTpl.campaignName).click(); });
    await waitFor(() => s.getByTestId('campaign-edit-btn'));
    act(() => { s.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => s.getByTestId('campaign-edit-save'));
    await tick(100);

    const alarmsTab = Array.from(document.querySelectorAll('[role="tab"]')).find(
      (e) => e.textContent?.includes('alarms rises'),
    );
    expect(alarmsTab?.getAttribute('aria-disabled')).toBe('true');
    expect(s.queryAllByText(/Couldn't read this deployment's agent features/).length).toBeGreaterThan(0);
  });

  it('alarms tab disabled when custom_function_examples=false (deployment reason); mutant "alarms gate removed" caught', async () => {
    // Mutant: remove the guard that uses `custom_function_examples` → tab would be enabled.
    serve((url, init) => {
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return { status: 200, body: { campaigns: [condTpl] } };
      if (url.includes('signal-catalog')) return { status: 200, body: { signals: ALL_SIGNALS } };
      if (url.includes('decoder-manifests')) return { status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } };
      if (url.includes('collection-scheme')) return { status: 200, body: { collectionScheme: condTpl.collectionScheme } };
      if (url.includes('agent-features')) return {
        status: 200,
        body: {
          features: { store_and_forward: true, custom_function_examples: false },
          bufferAboveOne: false,
          storeAndForward: { maxPartitionBytes: 100 * 1024 * 1024 },
          reasons: { custom_function_examples: 'Custom alarms are disabled in this deployment' },
        },
      };
      if (url.includes('/validate') && init?.method === 'POST') return { status: 200, body: { tree: null, partitions: [] } };
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(condTpl.campaignName));
    act(() => { screen.getByText(condTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);

    const alarmsTab = Array.from(document.querySelectorAll('[role="tab"]')).find(
      (e) => e.textContent?.includes('alarms rises'),
    );
    expect(alarmsTab?.getAttribute('aria-disabled')).toBe('true');
    expect(screen.getByText(/Custom alarms are disabled in this deployment/)).toBeInTheDocument();
  });

  it('S&F toggle disabled when features=403 (failing open on null: mutant "null → enabled" caught)', async () => {
    // Mutant: remove the null/403 guard on the S&F toggle → toggle would be enabled.
    serve((url, init) => {
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return { status: 200, body: { campaigns: [condTpl] } };
      if (url.includes('signal-catalog')) return { status: 200, body: { signals: ALL_SIGNALS } };
      if (url.includes('decoder-manifests')) return { status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } };
      if (url.includes('collection-scheme')) return { status: 200, body: { collectionScheme: condTpl.collectionScheme } };
      if (url.includes('agent-features')) return { status: 403, body: { error: 'Forbidden' } };
      if (url.includes('/validate') && init?.method === 'POST') return { status: 200, body: { tree: null, partitions: [] } };
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(condTpl.campaignName));
    act(() => { screen.getByText(condTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);

    const toggle = createWrapper(document.body)
      .findAllToggles()
      .find((t) => t.getElement().textContent?.includes('Store on the car'));
    expect(toggle?.findNativeInput().getElement().disabled).toBe(true);
  });

  it('featuresLoadFailed is passed to EventCaptureOptions; mutant "flag not passed" caught', async () => {
    // Mutant: remove featuresLoadFailed prop from EventCaptureOptions → the pre-trigger
    // toggle description that EventCaptureOptions renders when load fails would not appear.
    // The old assertion matched document.body.textContent which is too broad (the alarms
    // gate and S&F section both render the same string). Assert on the pre-trigger toggle's
    // own description text — unique to EventCaptureOptions.
    serve((url, init) => {
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return { status: 200, body: { campaigns: [condTpl] } };
      if (url.includes('signal-catalog')) return { status: 200, body: { signals: ALL_SIGNALS } };
      if (url.includes('decoder-manifests')) return { status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } };
      if (url.includes('collection-scheme')) return { status: 200, body: { collectionScheme: condTpl.collectionScheme } };
      if (url.includes('agent-features')) return { status: 403, body: { error: 'Forbidden' } };
      if (url.includes('/validate') && init?.method === 'POST') return { status: 200, body: { tree: null, partitions: [] } };
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(condTpl.campaignName));
    act(() => { screen.getByText(condTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);
    // The pre-trigger toggle (Enable pre-trigger history) has description = the load-failed
    // reason when featuresLoadFailed is true. This is unique to EventCaptureOptions.
    const preTriggerToggle = createWrapper(document.body)
      .findAllToggles()
      .find((t) => /pre-trigger history/i.test(t.getElement().textContent ?? ''));
    expect(preTriggerToggle).toBeTruthy();
    expect(preTriggerToggle!.getElement().textContent).toMatch(/Couldn't read this deployment's agent features/);
  });
});

// ── Section-scoping tests ─────────────────────────────────────────────────────

describe('W7 section scoping', () => {
  const SNF_PART = {
    id: 'rawData',
    storageOptions: {
      storageLocation: 'rawData',
      maximumSize: { unit: 'MB', value: 50 },
      minimumTimeToLive: { unit: 'DAYS', value: 7 },
    },
    uploadOptions: { expression: 'signal(7) > 10' },
  };

  const snfTpl = {
    ...BASE_TEMPLATE,
    campaignId: 'scope-snf',
    campaignName: 'scope-snf',
    description: 'section scoping',
    collectionScheme: {
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(7) > 0',
      triggerMode: 'RISING_EDGE',
      minimumIntervalMs: 1000,
      postTriggerCollectionDuration: 3000,
      spoolingMode: 'TO_DISK' as const,
      dataPartitions: [SNF_PART],
    },
    signalsToCollect: [7],
  };

  it('capture edit keeps dataPartitions in body; mutant "capture edit drops dataPartitions" caught', async () => {
    // Mutant: the capture-dirty branch deletes `dataPartitions` from newScheme →
    // the PUT body would have no `dataPartitions` and the test fails because
    // the S&F confirm would not appear (no partitions → no confirm).
    serveG8(snfTpl, { status: 200, body: { campaignId: snfTpl.campaignId, updatedRows: [snfTpl.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(snfTpl.campaignName));
    act(() => { screen.getByText(snfTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);

    // Edit the compression checkbox (marks capture dirty).
    const compress = createWrapper(document.body)
      .findAllCheckboxes()
      .find((c) => /compress/i.test(c.getElement().textContent ?? ''));
    if (compress) {
      act(() => { compress.findNativeInput().click(); });
    } else {
      // Some stubs render a toggle instead of a checkbox.
      const toggleC = createWrapper(document.body)
        .findAllToggles()
        .find((t) => /compress/i.test(t.getElement().textContent ?? ''));
      act(() => { toggleC!.findNativeInput().click(); });
    }

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    // S&F confirmation must appear (dataPartitions still in the body).
    await waitFor(() =>
      expect(screen.getByText(/saving deletes the data each car has stored/i)).toBeInTheDocument(),
    );
    expect(putCalls()).toHaveLength(0); // PUT not sent yet — confirm required
    act(() => { screen.getByTestId('snf-confirm-btn').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(body.collectionScheme.dataPartitions).toBeDefined();
    expect(body.collectionScheme.dataPartitions).toHaveLength(1);
  });

  it('condition edit keeps spoolingMode and postTriggerCollectionDuration; mutant "condition edit drops capture keys" caught', async () => {
    // Mutant: the condition-dirty branch deletes `spoolingMode` or
    // `postTriggerCollectionDuration` → the PUT body would be missing those
    // keys and this test fails.
    const tpl = {
      ...BASE_TEMPLATE,
      campaignId: 'cond-keeps-cap',
      campaignName: 'cond-keeps-cap',
      description: 'condition edit test',
      collectionScheme: {
        type: 'CONDITION_BASED',
        conditionExpression: 'signal(7) > 0',
        triggerMode: 'RISING_EDGE',
        minimumIntervalMs: 1000,
        postTriggerCollectionDuration: 2000,
        spoolingMode: 'TO_DISK' as const,
      },
      signalsToCollect: [7],
    };
    serveG8(tpl, { status: 200, body: { campaignId: tpl.campaignId, updatedRows: [tpl.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    // Wait for builder to appear (validate returns a simple tree for signal(7) > 0).
    await waitFor(() => {
      return expect(
        createWrapper(document.body)
          .findAllInputs()
          .some((i) => i.findNativeInput().getElement().placeholder === '0'),
      ).toBe(true);
    });

    // Change the builder threshold (marks condition dirty).
    const thr = createWrapper(document.body)
      .findAllInputs()
      .find((i) => i.findNativeInput().getElement().placeholder === '0')!;
    act(() => { thr.setInputValue('10'); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(body.collectionScheme.conditionExpression).toBe('signal(7) > 10');
    expect(body.collectionScheme.spoolingMode).toBe('TO_DISK');
    expect(body.collectionScheme.postTriggerCollectionDuration).toBe(2000);
  });
});

// ── Baseline / open tests ─────────────────────────────────────────────────────

describe('W7 baseline and /validate', () => {
  const baseTpl = {
    ...BASE_TEMPLATE,
    campaignId: 'base-tpl',
    campaignName: 'base-tpl',
    description: 'baseline test',
    collectionScheme: {
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(7) > 0',
      triggerMode: 'RISING_EDGE',
      minimumIntervalMs: 1000,
    },
    signalsToCollect: [7],
  };

  it('editStoredScheme moves after a save; second save builds on first; mutant "stored scheme not updated" caught', async () => {
    // Mutant: `setEditStoredScheme` not called after save → second save uses the
    // original stored scheme as the base and the second PUT has the original
    // conditionExpression instead of the first save's conditionExpression.
    serveG8(baseTpl, { status: 200, body: { campaignId: baseTpl.campaignId, updatedRows: [baseTpl.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(baseTpl.campaignName));
    act(() => { screen.getByText(baseTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await waitFor(() =>
      expect(
        createWrapper(document.body)
          .findAllInputs()
          .some((i) => i.findNativeInput().getElement().placeholder === '0'),
      ).toBe(true),
    );

    // First save: change threshold 0 → 50.
    const thr = createWrapper(document.body)
      .findAllInputs()
      .find((i) => i.findNativeInput().getElement().placeholder === '0')!;
    act(() => { thr.setInputValue('50'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    expect(JSON.parse((putCalls()[0][1] as RequestInit).body as string).collectionScheme.conditionExpression)
      .toBe('signal(7) > 50');

    // Second save (after save, dirty flags reset; operator marks capture dirty by
    // switching manifest, which also makes content differ → content path).
    await switchManifest();
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(2));
    const secondBody = JSON.parse((putCalls()[1][1] as RequestInit).body as string);
    // The second save must base off the SAVED scheme (expression = signal(7) > 50),
    // not the original stored scheme (expression = signal(7) > 0).
    expect(secondBody.collectionScheme.conditionExpression).toBe('signal(7) > 50');
  });

  it('/validate called exactly once on form open; mutant "second /validate on open" caught', async () => {
    // Mutant: a second authFetch to /validate is added in openEdit (e.g. a debug
    // double-call) → validateCalls().length would be 2 and this test fails.
    serveG8(baseTpl);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(baseTpl.campaignName));
    act(() => { screen.getByText(baseTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(600); // let debounced validate settle
    expect(validateCalls()).toHaveLength(1);
  });

  it('open-time validate body carries campaignName (server requires it); mutant "drop campaignName" caught', async () => {
    // Mutant: the campaignName field is omitted from the /validate request body →
    // the faithful stub below returns 400, the tree is null, the form opens in
    // expression mode (builder not shown), and this test fails.
    const tree = { cmp: '>', left: { signal: 7 }, right: { const: 0 } };
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      const reply = (r: { status: number; body: unknown }) =>
        ({ ok: r.status < 400, status: r.status, json: async () => r.body }) as Response;
      if (init?.method === 'PUT') return reply({ status: 200, body: { campaignId: baseTpl.campaignId, updatedRows: [] } });
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return reply({ status: 200, body: { campaigns: [baseTpl] } });
      if (url.includes('signal-catalog')) return reply({ status: 200, body: { signals: ALL_SIGNALS } });
      if (url.includes('decoder-manifests')) return reply({ status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } });
      if (url.includes('collection-scheme')) return reply({ status: 200, body: { collectionScheme: baseTpl.collectionScheme } });
      if (url.includes('agent-features')) return reply({ status: 200, body: { features: { store_and_forward: true, custom_function_examples: true }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 100 * 1024 * 1024 }, reasons: {} } });
      if (url.includes('/validate') && init?.method === 'POST') {
        const b = JSON.parse(String(init?.body ?? '{}'));
        return reply(faithfulValidate(tree)(b));
      }
      return reply({ status: 404, body: {} });
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(baseTpl.campaignName));
    act(() => { screen.getByText(baseTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(600);
    // With campaignName in the body, the faithful stub returns the tree →
    // form opens in builder mode (threshold input visible).
    await waitFor(() =>
      expect(
        createWrapper(document.body)
          .findAllInputs()
          .some((i) => i.findNativeInput().getElement().placeholder === '0'),
        'builder threshold (placeholder="0") must be visible when validate returns a tree',
      ).toBe(true),
    );
  });
});

// ════════════════════════════════════════════════════════════════════════════
// test_snf_confirm_on_toggle_off (Critical fix)
//
// Turning S&F off on a stored S&F campaign must show the confirmation even
// though the new scheme has no dataPartitions.
//
// Mutant: "check only the new scheme's dataPartitions" →
//   the confirmation is skipped and the PUT goes out immediately,
//   silently deleting the cars' stored data.
// ════════════════════════════════════════════════════════════════════════════

describe('test_snf_confirm_on_toggle_off', () => {
  const SNF_PART_OT = {
    id: 'rawData',
    storageOptions: {
      storageLocation: 'rawData',
      maximumSize: { unit: 'MB', value: 50 },
      minimumTimeToLive: { unit: 'DAYS', value: 7 },
    },
    uploadOptions: { expression: 'signal(7) > 10' },
  };

  const snfTpl = {
    ...BASE_TEMPLATE,
    campaignId: 'snf-toggle-off',
    campaignName: 'snf-toggle-off',
    description: 'S&F campaign for toggle-off test',
    collectionScheme: {
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(7) > 0',
      triggerMode: 'RISING_EDGE',
      minimumIntervalMs: 1000,
      dataPartitions: [SNF_PART_OT],
    },
    signalsToCollect: [7],
  };

  it('turning S&F off on an S&F campaign asks for confirmation (mutant "check new scheme only" → skips confirm → test fails)', async () => {
    serveG8(snfTpl, { status: 200, body: { campaignId: snfTpl.campaignId, updatedRows: [snfTpl.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(snfTpl.campaignName));
    act(() => { screen.getByText(snfTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await new Promise((r) => setTimeout(r, 100));

    // Toggle S&F off (marks S&F dirty with no partitions → new scheme has no dataPartitions).
    const toggle = createWrapper(document.body)
      .findAllToggles()
      .find((t) => t.getElement().textContent?.includes('Store on the car'))!;
    act(() => { toggle.findNativeInput().click(); });

    // Save — confirmation must appear because the STORED scheme had dataPartitions.
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await new Promise((r) => setTimeout(r, 100));

    // No PUT sent yet.
    expect(putCalls()).toHaveLength(0);
    // Confirmation text visible.
    expect(screen.queryByText(/saving deletes the data each car has stored/i)).toBeInTheDocument();

    // Cancel sends no PUT.
    act(() => { screen.getByTestId('snf-cancel-btn').click(); });
    await new Promise((r) => setTimeout(r, 50));
    expect(putCalls()).toHaveLength(0);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// test_w2_stale_validate_response (W2 fix)
//
// Two scenarios for the per-open request token and dirty-state guards:
//  1. An edit made before the validate response arrives is not overwritten.
//  2. A late validate response for campaign A does not land on campaign B.
//
// Mutant "no token / no dirty check": remove the token comparison and the
//   dirty-flag guards from the validate callback.
// ════════════════════════════════════════════════════════════════════════════

/** All /campaigns PUT calls (helper). */
const putCallsW2 = () =>
  mockAuthFetch.mock.calls.filter(([, i]) => (i as RequestInit)?.method === 'PUT');
/** All /validate POST calls (helper). */
const valCallsW2 = () =>
  mockAuthFetch.mock.calls.filter(
    ([u, i]) => String(u).includes('/validate') && (i as RequestInit)?.method === 'POST',
  );

/** Returns the last textarea in the form (the expression editor). */
const exprTA = () => {
  const tas = createWrapper(document.body).findAllTextareas();
  return tas[tas.length - 1];
};

function makeValidateGate() {
  let release: () => void = () => {};
  const gate = new Promise<void>((r) => { release = r; });
  return { gate, release: () => release() };
}

describe('test_w2_stale_validate_response', () => {
  const cmpTpl = {
    ...BASE_TEMPLATE,
    campaignId: 'w2-cmp',
    campaignName: 'w2-cmp',
    description: 'W2 test',
    collectionScheme: {
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(1) > 0',
      triggerMode: 'ALWAYS',
      minimumIntervalMs: 500,
    },
    signalsToCollect: [1, 2],
  };

  it('an expression edit before the late validate response is not overwritten (mutant "no dirty check" → edit is overwritten → test fails)', async () => {
    // Gate the first validate response so it arrives AFTER the user edits.
    const { gate, release } = makeValidateGate();
    let gated = true;
    serve((url, init) => {
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return { status: 200, body: { campaigns: [cmpTpl] } };
      if (url.includes('signal-catalog')) return { status: 200, body: { signals: ALL_SIGNALS } };
      if (url.includes('decoder-manifests')) return { status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } };
      if (url.includes('collection-scheme')) return { status: 200, body: { collectionScheme: cmpTpl.collectionScheme } };
      if (url.includes('agent-features')) return { status: 200, body: { features: { store_and_forward: true, custom_function_examples: true }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 100 * 1024 * 1024 }, reasons: {} } };
      // Note: validate is async — not usable in this synchronous route handler.
    });
    // Override for the gated validate:
    const origImpl = mockAuthFetch.getMockImplementation();
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (url.includes('/validate') && (init as RequestInit)?.method === 'POST') {
        if (gated) { gated = false; await gate; }
        return { ok: true, status: 200, json: async () => ({ tree: null, partitions: [] }) } as Response;
      }
      return origImpl!(u, init);
    });

    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(cmpTpl.campaignName));
    act(() => { screen.getByText(cmpTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // User edits the expression BEFORE the validate response arrives.
    act(() => { exprTA().setTextareaValue('signal(1) > 9'); });

    // Now release the gated validate response.
    await act(async () => { release(); await new Promise((r) => setTimeout(r, 50)); });

    // The edit must NOT have been overwritten.
    expect(exprTA().getTextareaValue()).toBe('signal(1) > 9');
  });

  it('a late validate response for campaign A does not overwrite campaign B (mutant "no token" → A overwrites B → test fails)', async () => {
    // We open campaign A, gate its validate, then open campaign B; when A's
    // validate finally resolves, B's condition must remain unchanged.
    const tplA = { ...cmpTpl, campaignId: 'w2-a', campaignName: 'w2-a' };
    const tplB = {
      ...BASE_TEMPLATE,
      campaignId: 'w2-b',
      campaignName: 'w2-b',
      description: 'campaign B',
      collectionScheme: { type: 'CONDITION_BASED', conditionExpression: 'signal(2) > 5', triggerMode: 'RISING_EDGE' as const, minimumIntervalMs: 1000 },
      signalsToCollect: [2],
    };

    const { gate, release } = makeValidateGate();
    let callCount = 0;

    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      const reply = (r: { status: number; body: unknown }) =>
        ({ ok: r.status < 400, status: r.status, json: async () => r.body }) as Response;
      if (init?.method === 'PUT') return reply({ status: 200, body: { campaignId: 'w2-b', updatedRows: [] } });
      if (url.endsWith('/campaigns') || url.includes('/campaigns?'))
        return reply({ status: 200, body: { campaigns: [tplA, tplB] } });
      if (url.includes('signal-catalog')) return reply({ status: 200, body: { signals: ALL_SIGNALS } });
      if (url.includes('decoder-manifests')) return reply({ status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } });
      if (url.includes('collection-scheme')) return reply({ status: 200, body: { collectionScheme: tplA.collectionScheme } });
      if (url.includes('agent-features')) return reply({ status: 200, body: { features: { store_and_forward: false, custom_function_examples: false }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 0 }, reasons: {} } });
      if (url.includes('/validate') && (init as RequestInit)?.method === 'POST') {
        callCount++;
        if (callCount === 1) {
          // A's validate — gate it
          await gate;
          return reply({ status: 200, body: { tree: null, partitions: [], conditionExpression: 'signal(1) > 0 OVERWRITTEN' } });
        }
        // B's validate
        return reply({ status: 200, body: { tree: null, partitions: [] } });
      }
      return reply({ status: 404, body: {} });
    });

    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tplA.campaignName));

    // Open A, let it begin the validate call (which is gated).
    act(() => { screen.getByText(tplA.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    // A's validate is now gated (not yet resolved).

    // Close A, navigate to B.
    act(() => { screen.getByTestId('campaign-edit-cancel').click(); });
    await new Promise((r) => setTimeout(r, 30));

    // Open B.
    act(() => { screen.getByText(tplB.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // Record B's expression before A's response lands.
    const beforeRelease = exprTA().getTextareaValue();

    // Release A's gated validate response.
    await act(async () => { release(); await new Promise((r) => setTimeout(r, 60)); });

    // B's expression must be unchanged (A's response must have been ignored).
    expect(exprTA().getTextareaValue()).toBe(beforeRelease);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// test_w3_prune_signal_options (W3 fix)
//
// When a signal is removed from the signals-to-collect list, any
// signalOptions entry for that signal must also be dropped from the PUT body.
// Without this, the server returns SIGNAL_OPTION_NOT_COLLECTED.
//
// Mutant "no prune": remove the signalOptions pruning loop.
// ════════════════════════════════════════════════════════════════════════════

describe('test_w3_prune_signal_options', () => {
  const SNF_OPTS = {
    id: 'p2',
    storageOptions: {
      storageLocation: 'p2',
      maximumSize: { unit: 'MB', value: 50 },
      minimumTimeToLive: { unit: 'DAYS', value: 7 },
    },
    uploadOptions: { expression: 'signal(2) > 1' },
  };

  const optsTpl = {
    ...BASE_TEMPLATE,
    campaignId: 'w3-opts',
    campaignName: 'w3-opts',
    description: 'signalOptions pruning',
    collectionScheme: {
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(7)>0',
      triggerMode: 'RISING_EDGE',
      minimumIntervalMs: 1000,
      signalOptions: { '7': { maxSampleCount: 1 }, '2': { dataPartitionId: 'p2' } },
      dataPartitions: [SNF_OPTS],
    },
    signalsToCollect: [7, 2],
  };

  it('removing signal 2 drops its signalOptions entry from the PUT body (mutant "no prune" → stale key survives → test fails)', async () => {
    serveG8(optsTpl, { status: 200, body: { campaignId: optsTpl.campaignId, updatedRows: [optsTpl.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(optsTpl.campaignName));
    act(() => { screen.getByText(optsTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await new Promise((r) => setTimeout(r, 100));

    // Remove signal 2 (RPM) from the multiselect.
    const ms = createWrapper(document.body)
      .findAllMultiselects()
      .find((m) => m.findTokens().length === 2)!;
    const tok = ms.findTokens().find((t) => t.getElement().textContent?.includes('RPM'));
    expect(tok).toBeTruthy();
    act(() => { tok!.findDismiss().click(); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    // S&F confirm appears (stored scheme still has dataPartitions).
    await waitFor(() =>
      expect(screen.getByText(/saving deletes the data each car has stored/i)).toBeInTheDocument(),
    );
    act(() => { screen.getByTestId('snf-confirm-btn').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));

    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    const soKeys = Object.keys(body.collectionScheme.signalOptions ?? {}).map(Number);
    const collected: number[] = body.signalsToCollect;
    // Every signalOptions key must be in signalsToCollect (no stale key '2').
    expect(soKeys.every((k) => collected.includes(k))).toBe(true);
    // Signal '2' was removed — its signalOptions entry must be gone.
    expect(soKeys).not.toContain(2);
    // Signal '7' (maxSampleCount) is still collected — its entry must remain.
    expect(soKeys).toContain(7);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// test_w4_description_only_error_handling (W4 fix)
//
// The description-only PUT path must be wrapped in try/catch with
// editSubmitting guard, matching the content path.
//
// Mutant "no try/catch": remove the try/catch and editSubmitting guard from
//   the description-only branch.
//   - A network failure becomes an unhandled rejection (not shown in the UI).
//   - A double-click sends two PUTs.
// ════════════════════════════════════════════════════════════════════════════

describe('test_w4_description_only_error_handling', () => {
  const timeTpl = {
    ...BASE_TEMPLATE,
    campaignId: 'w4-time',
    campaignName: 'w4-time',
    description: 'W4 test',
    collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
    signalsToCollect: [7],
  };

  it('a network failure on a description-only save is shown in the UI (mutant "no try/catch" → error not shown → test fails)', async () => {
    // The PUT throws a network error (not a JSON 4xx/5xx — a real network failure).
    serve(
      (url, _init) => {
        if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return { status: 200, body: { campaigns: [timeTpl] } };
        if (url.includes('signal-catalog')) return { status: 200, body: { signals: ALL_SIGNALS } };
        if (url.includes('decoder-manifests')) return { status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } };
        if (url.includes('collection-scheme')) return { status: 200, body: { collectionScheme: timeTpl.collectionScheme } };
        if (url.includes('agent-features')) return { status: 200, body: { features: { store_and_forward: false, custom_function_examples: false }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 0 }, reasons: {} } };
      },
      // PUT throws — simulates a network failure on the description-only path
      undefined,
    );
    // Override the PUT to throw.
    const origImpl = mockAuthFetch.getMockImplementation();
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      if ((init as RequestInit)?.method === 'PUT') throw new Error('Network down');
      return origImpl!(u, init);
    });

    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(timeTpl.campaignName));
    act(() => { screen.getByText(timeTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // Edit only the description — triggers the description-only PUT path.
    act(() => { createWrapper(document.body).findAllTextareas()[0].setTextareaValue('new description'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await new Promise((r) => setTimeout(r, 100));

    // The error must be shown in the UI.
    expect(screen.queryByText(/Network down/)).toBeInTheDocument();
  });

  it('double-click on Save sends only one PUT on the description-only path (mutant "no try/catch" → no submitting guard → two PUTs)', async () => {
    serveG8(timeTpl, { status: 200, body: { campaignId: timeTpl.campaignId, updatedRows: [timeTpl.campaignId] } });

    // Make PUT artificially slow so a second click can land before the first resolves.
    let putBarrier: ((v: Response) => void) | undefined;
    const origImpl2 = mockAuthFetch.getMockImplementation();
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      if ((init as RequestInit)?.method === 'PUT') {
        return new Promise<Response>((resolve) => { putBarrier = resolve; });
      }
      return origImpl2!(u, init);
    });

    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(timeTpl.campaignName));
    act(() => { screen.getByText(timeTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    act(() => { createWrapper(document.body).findAllTextareas()[0].setTextareaValue('desc'); });

    // Click Save twice in quick succession.
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    // Resolve the pending PUT.
    await act(async () => {
      putBarrier?.({ ok: true, status: 200, json: async () => ({ campaignId: timeTpl.campaignId }) } as Response);
      await new Promise((r) => setTimeout(r, 50));
    });

    // Only one PUT should have been sent.
    const puts = mockAuthFetch.mock.calls.filter(([, i]) => (i as RequestInit)?.method === 'PUT');
    expect(puts).toHaveLength(1);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// test_w6_value_based_content_check (W6 fix)
//
// Content-unchanged check is by value, not dirty flags. Two scenarios:
//  1. Period changed back to original + description edit → description-only PUT.
//  2. S&F campaign, Expression tab clicked + description edit → no modal, desc-only PUT.
//
// Mutant "dirty flags decide": replace the value-based check with dirty-flag check.
//   Scenario 1 fails: period was touched (dirty=true) → content PUT sent even
//     though the value is unchanged → body has 5 keys instead of 2.
//   Scenario 2 fails: condition tab was clicked (dirty=true) → S&F confirm appears
//     even though content is unchanged → modal shown when it shouldn't be.
// ════════════════════════════════════════════════════════════════════════════

describe('test_w6_value_based_content_check', () => {
  it('period changed back to original + description edit → description-only PUT (mutant "dirty flags" → 5-field body)', async () => {
    const tpl = {
      ...BASE_TEMPLATE,
      campaignId: 'w6-period',
      campaignName: 'w6-period',
      description: 'value check',
      collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
      signalsToCollect: [7],
    };
    serveG8(tpl, { status: 200, body: { campaignId: tpl.campaignId, updatedRows: [tpl.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // Change period 10000 → 20000 → 10000 (reverts to original).
    const period = createWrapper(document.body)
      .findAllInputs()
      .find(
        (i) =>
          i.getElement().closest('[data-testid="edit-period-ms"]') ||
          i.getElement().getAttribute('data-testid') === 'edit-period-ms',
      )!;
    act(() => { period.setInputValue('20000'); });
    act(() => { period.setInputValue('10000'); });
    // Also change the description.
    act(() => { createWrapper(document.body).findAllTextareas()[0].setTextareaValue('new desc'); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));

    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    // Value-based: scheme is unchanged → description-only → exactly 2 keys.
    expect(Object.keys(body).sort()).toEqual(['campaignId', 'description']);
  });

  it('S&F campaign: Expression tab + description edit → no S&F confirm, description-only PUT (mutant "dirty flags" → modal appears)', async () => {
    const SNF_PART_W6 = {
      id: 'rawData',
      storageOptions: { storageLocation: 'rawData', maximumSize: { unit: 'MB', value: 50 }, minimumTimeToLive: { unit: 'DAYS', value: 7 } },
      uploadOptions: { expression: 'signal(7) > 10' },
    };
    const snfTpl = {
      ...BASE_TEMPLATE,
      campaignId: 'w6-snf',
      campaignName: 'w6-snf',
      description: 'S&F value check',
      collectionScheme: {
        type: 'CONDITION_BASED',
        conditionExpression: 'signal(7) > 0',
        triggerMode: 'RISING_EDGE',
        minimumIntervalMs: 1000,
        dataPartitions: [SNF_PART_W6],
      },
      signalsToCollect: [7],
    };
    serveG8(
      snfTpl,
      { status: 200, body: { campaignId: snfTpl.campaignId, updatedRows: [snfTpl.campaignId] } },
      { tree: { cmp: '>', left: { signal: 7 }, right: { const: 0 } }, partitions: [] },
    );
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(snfTpl.campaignName));
    act(() => { screen.getByText(snfTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    // Wait for builder mode (validate returns a simple tree).
    await waitFor(() =>
      expect(
        createWrapper(document.body).findAllInputs().some((i) => i.findNativeInput().getElement().placeholder === '0'),
      ).toBe(true),
    );

    // Click the Expression tab (marks condition dirty but doesn't change values).
    const exprTab = Array.from(document.querySelectorAll('[role="tab"]')).find(
      (e) => e.textContent?.trim() === 'Expression',
    ) as HTMLElement;
    act(() => { exprTab.click(); });

    // Edit the description only.
    act(() => { createWrapper(document.body).findAllTextareas()[0].setTextareaValue('new desc'); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await new Promise((r) => setTimeout(r, 100));

    // No S&F confirmation (content is unchanged by value).
    expect(screen.queryByText(/saving deletes the data each car has stored/i)).toBeNull();
    // Description-only PUT sent immediately.
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(Object.keys(body).sort()).toEqual(['campaignId', 'description']);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// W-dbl: Confirm button has distinct label "Delete stored data and save"
//
// A double-click on Save with the old "Save" label would click Cancel/Save in the
// same footer slot → accidental confirmation.
// Mutant "label Save": change label back to "Save" → assertion fails.
// ════════════════════════════════════════════════════════════════════════════

describe('W-dbl confirm button label', () => {
  const snfTpl = {
    ...BASE_TEMPLATE,
    campaignId: 'wdbl-snf',
    campaignName: 'wdbl-snf',
    description: 'W-dbl test',
    collectionScheme: {
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(7) > 0',
      triggerMode: 'RISING_EDGE',
      minimumIntervalMs: 1000,
      dataPartitions: [{
        id: 'raw',
        storageOptions: { storageLocation: 'raw', maximumSize: { unit: 'MB', value: 50 }, minimumTimeToLive: { unit: 'DAYS', value: 7 } },
        uploadOptions: { expression: 'signal(7) > 10' },
      }],
    },
    signalsToCollect: [7],
  };

  it('confirm button label is "Delete stored data and save" not "Save" (mutant "label Save" → test fails)', async () => {
    serveG8(snfTpl, { status: 200, body: { campaignId: snfTpl.campaignId, updatedRows: [snfTpl.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(snfTpl.campaignName));
    act(() => { screen.getByText(snfTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await waitForBuilder();
    await switchManifest();

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(screen.getByTestId('snf-confirm-btn')).toBeInTheDocument());

    // Confirm button must have the distinct label — not "Save".
    expect(screen.getByTestId('snf-confirm-btn').textContent?.trim()).toBe('Delete stored data and save');
    // The original Save button is gone while confirming.
    expect(screen.queryByTestId('campaign-edit-save')).toBeNull();
  });

  it('confirmation is inside the edit modal root (mutant "separate modal" → test fails)', async () => {
    // Mutant W5_separate_modal: moves the confirmation to a separate <Modal> → there
    // would be two modal roots in the DOM. Assert only one root contains the edit header.
    serveG8(snfTpl, { status: 200, body: { campaignId: snfTpl.campaignId, updatedRows: [snfTpl.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(snfTpl.campaignName));
    act(() => { screen.getByText(snfTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await waitForBuilder();
    await switchManifest();

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(screen.getByTestId('snf-confirm-btn')).toBeInTheDocument());

    // There should be exactly one DOM root that contains both the edit header and the confirm button.
    const roots = Array.from(document.body.children).filter(
      (k) => k.textContent?.includes('Edit:') && k.textContent?.includes(snfTpl.campaignName),
    );
    expect(roots).toHaveLength(1);
    expect(roots[0].contains(screen.getByTestId('snf-confirm-btn'))).toBe(true);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// W-stale: Edit made while the S&F confirmation is showing is what gets saved
//
// With the old pendingPutBody approach, the body captured at first-click time was
// sent even if the operator changed a field before confirming.
// Mutant "pendingPutBody": store and use the body from first click.
// ════════════════════════════════════════════════════════════════════════════

describe('W-stale confirmation body rebuilt at confirm time', () => {
  const snfTpl = {
    ...BASE_TEMPLATE,
    campaignId: 'stale-snf',
    campaignName: 'stale-snf',
    description: 'stale test',
    collectionScheme: {
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(7) > 0',
      triggerMode: 'RISING_EDGE',
      minimumIntervalMs: 1000,
      dataPartitions: [{
        id: 'raw',
        storageOptions: { storageLocation: 'raw', maximumSize: { unit: 'MB', value: 50 }, minimumTimeToLive: { unit: 'DAYS', value: 7 } },
        uploadOptions: { expression: 'signal(7) > 10' },
      }],
    },
    signalsToCollect: [7],
  };
  const minIntField = () => createWrapper(document.body)
    .findAllFormFields()
    .find((f) => f.findLabel()?.getElement().textContent?.includes('Min trigger interval'))!;

  it('value changed while confirming is in the final PUT (mutant "pendingPutBody" → stale value sent → test fails)', async () => {
    serveG8(snfTpl, { status: 200, body: { campaignId: snfTpl.campaignId, updatedRows: [snfTpl.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(snfTpl.campaignName));
    act(() => { screen.getByText(snfTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);

    // Set min interval to 2000.
    act(() => { minIntField().findControl()!.findInput()!.setInputValue('2000'); });

    // Click Save → S&F confirmation.
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(screen.getByTestId('snf-confirm-btn')).toBeInTheDocument());

    // Change interval to 3000 while confirmation is showing.
    act(() => { minIntField().findControl()!.findInput()!.setInputValue('3000'); });

    // Confirm.
    act(() => { screen.getByTestId('snf-confirm-btn').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));

    // PUT must carry the form's current value (3000), not the stale value (2000).
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(body.collectionScheme.minimumIntervalMs).toBe(3000);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// W-round: Stored sub-second post-trigger preserved on capture edit
//
// Before the fix, eventCaptureFromScheme rounded 1500 ms to "2" and 400 ms to "0".
// A capture-only edit then sent 2000 ms or 0 ms instead of the original value.
// Mutant "revert rounding": change seed back to Math.round(ptcd / 1000).
// ════════════════════════════════════════════════════════════════════════════

describe('W-round post-trigger preserved on capture edit', () => {
  function mkRoundTpl(ptcd: number, id: string) {
    return {
      ...BASE_TEMPLATE,
      campaignId: id,
      campaignName: id,
      description: 'round test',
      collectionScheme: {
        type: 'CONDITION_BASED',
        conditionExpression: 'signal(7) > 0',
        triggerMode: 'RISING_EDGE',
        minimumIntervalMs: 1000,
        postTriggerCollectionDuration: ptcd,
      },
      signalsToCollect: [7],
    };
  }

  async function editCompression() {
    // Find and click the compression control (checkbox or toggle).
    const compress = createWrapper(document.body)
      .findAllCheckboxes()
      .find((c) => /compress/i.test(c.getElement().textContent ?? ''));
    if (compress) {
      act(() => { compress.findNativeInput().click(); });
    } else {
      const toggleC = createWrapper(document.body)
        .findAllToggles()
        .find((t) => /compress/i.test(t.getElement().textContent ?? ''));
      act(() => { toggleC!.findNativeInput().click(); });
    }
  }

  it('stored 1500 ms: compression edit preserves ptcd=1500 (mutant "round" → 2000 sent → test fails)', async () => {
    const tpl = mkRoundTpl(1500, 'round-1500');
    serveG8(tpl, { status: 200, body: { campaignId: tpl.campaignId, updatedRows: [tpl.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);

    await editCompression();
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(body.collectionScheme.postTriggerCollectionDuration).toBe(1500);
  });

  it('stored 400 ms: compression edit preserves ptcd=400 (mutant "round" → 0 sent / key missing → test fails)', async () => {
    const tpl = mkRoundTpl(400, 'round-400');
    serveG8(tpl, { status: 200, body: { campaignId: tpl.campaignId, updatedRows: [tpl.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);

    await editCompression();
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(body.collectionScheme.postTriggerCollectionDuration).toBe(400);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// W6 key order: compress round trip on S&F campaign with options before dataPartitions
//
// JSON.stringify is order-sensitive. When the capture section is rebuilt, keys move.
// A compress on→off round trip on a campaign where postTriggerCollectionDuration and
// spoolingMode come BEFORE dataPartitions in the stored scheme should still compare as
// equal (sortedStringify normalises key order).
// Mutant "plain JSON.stringify": replace sortedStringify with JSON.stringify.
// ════════════════════════════════════════════════════════════════════════════

describe('W6 key-order-independent description-only check', () => {
  it('compress on/off + description on S&F campaign with options before dataPartitions → description-only (mutant "plain stringify" → S&F confirm shown)', async () => {
    // Keys inserted in this order: postTriggerCollectionDuration and spoolingMode
    // appear BEFORE dataPartitions in the stored scheme. After the capture-dirty
    // branch rebuilds newScheme, those keys move to after dataPartitions.
    // sortedStringify should still compare equal; plain JSON.stringify would not.
    const tpl = {
      ...BASE_TEMPLATE,
      campaignId: 'w6-order',
      campaignName: 'w6-order',
      description: 'key order test',
      collectionScheme: {
        type: 'CONDITION_BASED',
        conditionExpression: 'signal(7) > 0',
        triggerMode: 'RISING_EDGE',
        minimumIntervalMs: 1000,
        postTriggerCollectionDuration: 3000,  // ← before dataPartitions
        spoolingMode: 'TO_DISK' as const,     // ← before dataPartitions
        dataPartitions: [{
          id: 'raw',
          storageOptions: { storageLocation: 'raw', maximumSize: { unit: 'MB', value: 50 }, minimumTimeToLive: { unit: 'DAYS', value: 7 } },
          uploadOptions: { expression: 'signal(7) > 10' },
        }],
      },
      signalsToCollect: [7],
    };
    serveG8(tpl, { status: 200, body: { campaignId: tpl.campaignId, updatedRows: [tpl.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);

    // Compress on then off (round trip, marks capture dirty but value unchanged).
    const compress = createWrapper(document.body)
      .findAllCheckboxes()
      .find((c) => /compress/i.test(c.getElement().textContent ?? ''));
    if (compress) {
      act(() => { compress.findNativeInput().click(); });
      act(() => { compress.findNativeInput().click(); });
    } else {
      const toggleC = createWrapper(document.body)
        .findAllToggles()
        .find((t) => /compress/i.test(t.getElement().textContent ?? ''));
      act(() => { toggleC!.findNativeInput().click(); });
      act(() => { toggleC!.findNativeInput().click(); });
    }
    act(() => { createWrapper(document.body).findAllTextareas()[0].setTextareaValue('new desc'); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await tick(150);

    // No S&F confirmation should appear — content is unchanged by value.
    expect(screen.queryByText(/saving deletes the data each car has stored/i)).toBeNull();
    // Description-only PUT is sent.
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(Object.keys(body).sort()).toEqual(['campaignId', 'description']);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// W7 missing tests
// ════════════════════════════════════════════════════════════════════════════

/** All /validate POST bodies. */
const validateBodies = () =>
  mockAuthFetch.mock.calls
    .filter(([u, i]) => String(u).includes('/validate') && (i as RequestInit)?.method === 'POST')
    .map(([, i]) => JSON.parse(String((i as RequestInit).body ?? '{}')));

/** Faithful stub that also checks signalsToCollect is an array of integers and non-empty. */
function faithfulValidateStrict(tree: unknown, partitions: unknown[] = []) {
  return (b: any) => {
    if (!b.campaignName) {
      return { status: 400, body: { ok: false, errors: [{ code: 'CAMPAIGN_NAME_REQUIRED', message: 'campaignName is required' }] } };
    }
    const sigs = b.signalsToCollect;
    if (!Array.isArray(sigs) || sigs.length === 0) {
      return { status: 400, body: { ok: false, errors: [{ code: 'SIGNALS_EMPTY', message: 'signalsToCollect must be non-empty' }] } };
    }
    if (!sigs.every((s: unknown) => Number.isInteger(s))) {
      return { status: 400, body: { ok: false, errors: [{ code: 'SIGNAL_NOT_INTEGER', message: 'signalsToCollect must be integers' }] } };
    }
    return { status: 200, body: { ok: true, errors: [], warnings: [], tree, partitions } };
  };
}

/** Faithful strict stub that also requires eventRef for safety campaign names. */
function faithfulValidateWithEventRef(tree: unknown, partitions: unknown[] = []) {
  return (b: any) => {
    if (/^cms-safety-/.test(b.campaignName ?? '') && !b.eventRef) {
      return { status: 400, body: { ok: false, errors: [{ code: 'CAMPAIGN_NAME_INVALID', message: 'eventRef required for safety campaigns' }] } };
    }
    return faithfulValidateStrict(tree, partitions)(b);
  };
}

describe('W7 TIME_BASED with partitions calls /validate', () => {
  it('TIME_BASED+partitions: /validate called with campaignName; upload condition opens in builder (mutant "skip for TIME_BASED" → tree not fetched → builder not shown → test fails)', async () => {
    const tpl = {
      ...BASE_TEMPLATE,
      campaignId: 'tb-parts',
      campaignName: 'tb-parts',
      description: 'time-based with partitions',
      collectionScheme: {
        type: 'TIME_BASED',
        periodMs: 10000,
        dataPartitions: [{
          id: 'p1',
          storageOptions: { storageLocation: 'p1', maximumSize: { unit: 'MB', value: 50 }, minimumTimeToLive: { unit: 'DAYS', value: 7 } },
          uploadOptions: { expression: 'signal(7) > 10' },
        }],
      },
      signalsToCollect: [7],
    };
    const uploadTree = { cmp: '>', left: { signal: 7 }, right: { const: 10 } };
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      const reply = (r: { status: number; body: unknown }) =>
        ({ ok: r.status < 400, status: r.status, json: async () => r.body }) as Response;
      if (init?.method === 'PUT') return reply({ status: 200, body: { campaignId: tpl.campaignId, updatedRows: [] } });
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return reply({ status: 200, body: { campaigns: [tpl] } });
      if (url.includes('signal-catalog')) return reply({ status: 200, body: { signals: ALL_SIGNALS } });
      if (url.includes('decoder-manifests')) return reply({ status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } });
      if (url.includes('collection-scheme')) return reply({ status: 200, body: { collectionScheme: tpl.collectionScheme } });
      if (url.includes('agent-features')) return reply({ status: 200, body: { features: { store_and_forward: true }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 100 * 1024 * 1024 }, reasons: {} } });
      if (url.includes('/validate') && init?.method === 'POST') {
        const b = JSON.parse(String(init?.body ?? '{}'));
        return reply(faithfulValidateStrict(null, [{ id: 'p1', uploadTree }])(b));
      }
      return reply({ status: 404, body: {} });
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(300);

    // Exactly one /validate call (the open-time call, with campaignName).
    expect(validateBodies()).toHaveLength(1);
    expect(validateBodies()[0].campaignName).toBe('tb-parts');

    // The upload condition builder (threshold placeholder "0") appears (uploadTree returned).
    expect(
      createWrapper(document.body).findAllInputs().some((i) => i.findNativeInput().getElement().value === '10'),
    ).toBe(true);
  });
});

describe('W7 open-time eventRef in validate body', () => {
  const safetyTpl = {
    ...BASE_TEMPLATE,
    campaignId: 'cms-safety-hard-brake',
    campaignName: 'cms-safety-hard-brake',
    description: 'safety campaign',
    eventRef: 'evt-brake',
    collectionScheme: {
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(7) > 0',
      triggerMode: 'RISING_EDGE',
      minimumIntervalMs: 1000,
    },
    signalsToCollect: [7],
  };
  const condTree = { cmp: '>', left: { signal: 7 }, right: { const: 0 } };

  it('open-time body carries eventRef (mutant "drop eventRef" → handler returns 400 → builder not shown → test fails)', async () => {
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      const reply = (r: { status: number; body: unknown }) =>
        ({ ok: r.status < 400, status: r.status, json: async () => r.body }) as Response;
      if (init?.method === 'PUT') return reply({ status: 200, body: { campaignId: safetyTpl.campaignId, updatedRows: [] } });
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return reply({ status: 200, body: { campaigns: [safetyTpl] } });
      if (url.includes('signal-catalog')) return reply({ status: 200, body: { signals: ALL_SIGNALS } });
      if (url.includes('decoder-manifests')) return reply({ status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } });
      if (url.includes('collection-scheme')) return reply({ status: 200, body: { collectionScheme: safetyTpl.collectionScheme } });
      if (url.includes('agent-features')) return reply({ status: 200, body: { features: { store_and_forward: true, custom_function_examples: true }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 100 * 1024 * 1024 }, reasons: {} } });
      if (url.includes('/validate') && init?.method === 'POST') {
        const b = JSON.parse(String(init?.body ?? '{}'));
        return reply(faithfulValidateWithEventRef(condTree)(b));
      }
      return reply({ status: 404, body: {} });
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(safetyTpl.campaignName));
    act(() => { screen.getByText(safetyTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(600);

    // Builder must have opened — validate succeeded (eventRef was included in body).
    await waitFor(() =>
      expect(
        createWrapper(document.body).findAllInputs().some((i) => i.findNativeInput().getElement().placeholder === '0'),
        'Builder threshold placeholder=0 must be visible when validate returns tree',
      ).toBe(true),
    );
    // The open-time body must carry eventRef.
    expect(validateBodies()[0].eventRef).toBe('evt-brake');
  });
});

describe('W7 editor eventRef in live-check body', () => {
  const safetyTpl = {
    ...BASE_TEMPLATE,
    campaignId: 'cms-safety-brk',
    campaignName: 'cms-safety-brk',
    description: 'editor eventRef test',
    eventRef: 'evt-brk',
    collectionScheme: {
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(7) > 0',
      triggerMode: 'RISING_EDGE',
      minimumIntervalMs: 1000,
    },
    signalsToCollect: [7],
  };

  it('condition editor live-check body carries eventRef (mutant "drop editor prop" → CAMPAIGN_NAME_INVALID badge shown → test fails)', async () => {
    // Stub refuses safety-campaign name without eventRef.
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      const reply = (r: { status: number; body: unknown }) =>
        ({ ok: r.status < 400, status: r.status, json: async () => r.body }) as Response;
      if (init?.method === 'PUT') return reply({ status: 200, body: { campaignId: safetyTpl.campaignId, updatedRows: [] } });
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return reply({ status: 200, body: { campaigns: [safetyTpl] } });
      if (url.includes('signal-catalog')) return reply({ status: 200, body: { signals: ALL_SIGNALS } });
      if (url.includes('decoder-manifests')) return reply({ status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } });
      if (url.includes('collection-scheme')) return reply({ status: 200, body: { collectionScheme: safetyTpl.collectionScheme } });
      if (url.includes('agent-features')) return reply({ status: 200, body: { features: { store_and_forward: true, custom_function_examples: true }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 100 * 1024 * 1024 }, reasons: {} } });
      if (url.includes('/validate') && init?.method === 'POST') {
        const b = JSON.parse(String(init?.body ?? '{}'));
        return reply(faithfulValidateWithEventRef(null)(b));
      }
      return reply({ status: 404, body: {} });
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(safetyTpl.campaignName));
    act(() => { screen.getByText(safetyTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(900); // let debounced live check fire

    // No CAMPAIGN_NAME_INVALID badge (editor included eventRef).
    expect(screen.queryByText(/CAMPAIGN_NAME_INVALID/)).toBeNull();
    // All editor bodies must carry eventRef.
    const editorBodies = validateBodies().slice(1); // skip open-time call
    if (editorBodies.length > 0) {
      expect(editorBodies.every((b: any) => b.eventRef === 'evt-brk')).toBe(true);
    }
  });

  it('condition editor live-check signalsToCollect are integers (mutant "objects for signals" → SIGNAL_NOT_INTEGER badge shown → test fails)', async () => {
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      const reply = (r: { status: number; body: unknown }) =>
        ({ ok: r.status < 400, status: r.status, json: async () => r.body }) as Response;
      if (init?.method === 'PUT') return reply({ status: 200, body: { campaignId: safetyTpl.campaignId, updatedRows: [] } });
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return reply({ status: 200, body: { campaigns: [safetyTpl] } });
      if (url.includes('signal-catalog')) return reply({ status: 200, body: { signals: ALL_SIGNALS } });
      if (url.includes('decoder-manifests')) return reply({ status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } });
      if (url.includes('collection-scheme')) return reply({ status: 200, body: { collectionScheme: safetyTpl.collectionScheme } });
      if (url.includes('agent-features')) return reply({ status: 200, body: { features: { store_and_forward: false, custom_function_examples: false }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 0 }, reasons: {} } });
      if (url.includes('/validate') && init?.method === 'POST') {
        const b = JSON.parse(String(init?.body ?? '{}'));
        return reply(faithfulValidateStrict(null)(b));
      }
      return reply({ status: 404, body: {} });
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(safetyTpl.campaignName));
    act(() => { screen.getByText(safetyTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(900);

    // No SIGNAL_NOT_INTEGER badge (editor sent integers).
    expect(screen.queryByText(/SIGNAL_NOT_INTEGER/)).toBeNull();
    const editorBodies = validateBodies().slice(1);
    if (editorBodies.length > 0) {
      expect(editorBodies.every((b: any) =>
        Array.isArray(b.signalsToCollect) && b.signalsToCollect.every(Number.isInteger),
      )).toBe(true);
    }
  });
});

describe('W7 S&F dirty guard on late /validate re-seed', () => {
  it('S&F edit before late /validate response is not overwritten (mutant "no S&F dirty check" → edit is overwritten → test fails)', async () => {
    const tpl = {
      ...BASE_TEMPLATE,
      campaignId: 'w2s-snf',
      campaignName: 'w2s-snf',
      description: 'S&F dirty guard',
      collectionScheme: {
        type: 'CONDITION_BASED',
        conditionExpression: 'signal(7) > 0',
        triggerMode: 'RISING_EDGE',
        minimumIntervalMs: 1000,
        dataPartitions: [{
          id: 'raw',
          storageOptions: { storageLocation: 'raw', maximumSize: { unit: 'MB', value: 50 }, minimumTimeToLive: { unit: 'DAYS', value: 7 } },
          uploadOptions: { expression: 'signal(7) > 10' },
        }],
      },
      signalsToCollect: [7],
    };

    let release: () => void = () => {};
    const gate = new Promise<void>((r) => { release = r; });

    serve((url, init) => {
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return { status: 200, body: { campaigns: [tpl] } };
      if (url.includes('signal-catalog')) return { status: 200, body: { signals: ALL_SIGNALS } };
      if (url.includes('decoder-manifests')) return { status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } };
      if (url.includes('collection-scheme')) return { status: 200, body: { collectionScheme: tpl.collectionScheme } };
      if (url.includes('agent-features')) return { status: 200, body: { features: { store_and_forward: true }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 100 * 1024 * 1024 }, reasons: {} } };
    });
    const origImpl = mockAuthFetch.getMockImplementation()!;
    let first = true;
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      if (String(u).includes('/validate') && (init as RequestInit)?.method === 'POST' && first) {
        first = false;
        await gate;
        // Late response with a partition that has an uploadTree
        return { ok: true, status: 200, json: async () => ({
          ok: true, errors: [], warnings: [], tree: null,
          partitions: [{ id: 'raw', uploadTree: { cmp: '>', left: { signal: 7 }, right: { const: 10 } } }],
        }) } as Response;
      }
      return origImpl(u, init);
    });

    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(50);

    // User edits the S&F partition size to 60 BEFORE the validate response arrives.
    const size = createWrapper(document.body).findAllInputs()
      .find((i) => ['50', '60'].includes(i.findNativeInput().getElement().value));
    if (size) {
      act(() => { size.setInputValue('60'); });
    }

    // Release the gated validate response (which would re-seed the S&F value).
    await act(async () => { release(); await tick(100); });

    // The partition size must still be 60 (not overwritten to 50 by the late response).
    const sizeAfter = createWrapper(document.body).findAllInputs()
      .find((i) => i.findNativeInput().getElement().value === '60');
    expect(sizeAfter).toBeTruthy();
  });
});

describe('W7 description-only path clears old error', () => {
  it('description-only save clears a previous error (mutant "old error kept" → error shown alongside success → test fails)', async () => {
    const tpl = {
      ...BASE_TEMPLATE,
      campaignId: 'clr-err',
      campaignName: 'clr-err',
      description: 'error clear test',
      collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
      signalsToCollect: [7],
    };
    let putCount = 0;
    serve((url, _init) => {
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return { status: 200, body: { campaigns: [tpl] } };
      if (url.includes('signal-catalog')) return { status: 200, body: { signals: ALL_SIGNALS } };
      if (url.includes('decoder-manifests')) return { status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } };
      if (url.includes('collection-scheme')) return { status: 200, body: { collectionScheme: tpl.collectionScheme } };
      if (url.includes('agent-features')) return { status: 200, body: { features: { store_and_forward: false, custom_function_examples: false }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 0 }, reasons: {} } };
    });
    const origImpl = mockAuthFetch.getMockImplementation()!;
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      if ((init as RequestInit)?.method === 'PUT') {
        putCount++;
        if (putCount === 1) {
          // First PUT (content path: period changed) → fail with an error.
          return { ok: false, status: 400, json: async () => ({ error: 'First PUT failed' }) } as Response;
        }
        // Second PUT (description-only: period reverted) → succeed.
        return { ok: true, status: 200, json: async () => ({ campaignId: tpl.campaignId, updatedRows: [tpl.campaignId] }) } as Response;
      }
      return origImpl(u, init);
    });

    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // Find the period input.
    const periodInput = createWrapper(document.body)
      .findAllInputs()
      .find(
        (i) =>
          i.getElement().closest('[data-testid="edit-period-ms"]') ||
          i.getElement().getAttribute('data-testid') === 'edit-period-ms',
      )!;

    // First save: change period 10000 → 20000 (content path) → server returns 400 → error shown.
    act(() => { periodInput.setInputValue('20000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(screen.queryByText(/First PUT failed/)).toBeInTheDocument());

    // Revert period back to 10000 + edit description → content is unchanged → description-only path.
    act(() => { periodInput.setInputValue('10000'); });
    act(() => { createWrapper(document.body).findAllTextareas()[0].setTextareaValue('new desc'); });

    // Second save: description-only → error must be cleared.
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(screen.queryByText(/Description updated/)).toBeInTheDocument());
    // Error must not be shown alongside the success.
    expect(screen.queryByText(/First PUT failed/)).toBeNull();
  });
});

// ════════════════════════════════════════════════════════════════════════════
// W-live partition editor: collected signals and eventRef passed through
// ════════════════════════════════════════════════════════════════════════════

describe('W-live partition upload editor live check', () => {
  // Safety campaign with S&F partition: upload expression editor in expression mode
  const safetySnfTpl = {
    ...BASE_TEMPLATE,
    campaignId: 'cms-safety-snf',
    campaignName: 'cms-safety-snf',
    description: 'safety S&F',
    eventRef: 'evt-snf',
    collectionScheme: {
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(7) > 0',
      triggerMode: 'RISING_EDGE',
      minimumIntervalMs: 1000,
      dataPartitions: [{
        id: 'raw',
        storageOptions: { storageLocation: 'raw', maximumSize: { unit: 'MB', value: 50 }, minimumTimeToLive: { unit: 'DAYS', value: 7 } },
        uploadOptions: { expression: 'signal(7) > 10' },
      }],
    },
    signalsToCollect: [7, 1],
  };

  function serveSnfStrictValidate(condTree: unknown) {
    // Returns the right tree for the open-time call; for live checks uses the strict stub.
    // The open-time body carries campaignName, so the strict stub accepts it.
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      const reply = (r: { status: number; body: unknown }) =>
        ({ ok: r.status < 400, status: r.status, json: async () => r.body }) as Response;
      if (init?.method === 'PUT') return reply({ status: 200, body: { campaignId: safetySnfTpl.campaignId, updatedRows: [] } });
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return reply({ status: 200, body: { campaigns: [safetySnfTpl] } });
      if (url.includes('signal-catalog')) return reply({ status: 200, body: { signals: ALL_SIGNALS } });
      if (url.includes('decoder-manifests')) return reply({ status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } });
      if (url.includes('collection-scheme')) return reply({ status: 200, body: { collectionScheme: safetySnfTpl.collectionScheme } });
      if (url.includes('agent-features')) return reply({ status: 200, body: { features: { store_and_forward: true, custom_function_examples: false }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 100 * 1024 * 1024 }, reasons: {} } });
      if (url.includes('/validate') && init?.method === 'POST') {
        const b = JSON.parse(String(init?.body ?? '{}'));
        // For condition expressions (no uploadOptions), use standard strict check with eventRef.
        // For partition upload expressions (body has an expression inside the scheme), same check.
        return reply(faithfulValidateWithEventRef(condTree)(b));
      }
      return reply({ status: 404, body: {} });
    });
  }

  it('partition upload editor sends non-empty signalsToCollect (mutant "empty list" → SIGNALS_EMPTY → badge shown → test fails)', async () => {
    serveSnfStrictValidate(null);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(safetySnfTpl.campaignName));
    act(() => { screen.getByText(safetySnfTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // Expand the S&F section so the partition editor renders and fires its live check.
    const snfSection = screen.getByTestId('snf-section');
    act(() => { snfSection.querySelector('button')?.click(); });
    await tick(900);

    // No SIGNALS_EMPTY badge (partition editor received non-empty signalsToCollect
    // from the form's editSignals). The strict stub returns SIGNALS_EMPTY for empty
    // arrays; absence of the badge confirms the fix is wired end-to-end.
    expect(screen.queryByText(/SIGNALS_EMPTY/)).toBeNull();
  });

  it('partition upload editor carries eventRef for safety campaigns (mutant "no eventRef" → CAMPAIGN_NAME_INVALID → badge shown → test fails)', async () => {
    serveSnfStrictValidate(null);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(safetySnfTpl.campaignName));
    act(() => { screen.getByText(safetySnfTpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // Expand the S&F section.
    const snfSection = screen.getByTestId('snf-section');
    act(() => { snfSection.querySelector('button')?.click(); });
    await tick(900);

    // No CAMPAIGN_NAME_INVALID badge (partition editor included eventRef from the form).
    expect(screen.queryByText(/CAMPAIGN_NAME_INVALID/)).toBeNull();
  });
});

// ════════════════════════════════════════════════════════════════════════════
// C1: stored-text rule (P3-REEMIT / R3-EXPR-UNK)
//
// Before the fix the rule compared builder JSON, so expression-mode and
// alarms edits were silently dropped whenever /validate returned a tree.
// Fix: compare effectiveExpression(current) with
//      effectiveExpression(initialConditionState(seeded, stored)).
//
// Mutant: builder-only comparison (HEAD) → all five tests below fail.
// ════════════════════════════════════════════════════════════════════════════

/** Serve a campaign and return the given tree only for the open-time /validate
 *  call (which carries the full stored scheme including triggerMode).
 *  Editor live-check calls receive tree:null.  Also includes MRET (99) in signals. */
function serveC1(tpl: any, tree: unknown, partitions: unknown[] = []) {
  const MRET_SIG = { signal_id: 99, signal_name: 'MRET', signal_group: 'meta', vss_path: 'Vehicle.MultiRisingEdgeTrigger', unit: '' };
  const sigs = [...ALL_SIGNALS, MRET_SIG];
  const reply = (r: { status: number; body: unknown }) =>
    ({ ok: r.status < 400, status: r.status, json: async () => r.body }) as Response;
  mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
    const url = String(u);
    if ((init as RequestInit)?.method === 'PUT')
      return reply({ status: 200, body: { campaignId: tpl.campaignId, updatedRows: [tpl.campaignId] } });
    if (url.endsWith('/campaigns') || url.includes('/campaigns?'))
      return reply({ status: 200, body: { campaigns: [tpl] } });
    if (url.includes('signal-catalog'))
      return reply({ status: 200, body: { signals: sigs } });
    if (url.includes('decoder-manifests'))
      return reply({ status: 200, body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] } });
    if (url.includes('collection-scheme'))
      return reply({ status: 200, body: { collectionScheme: tpl.collectionScheme } });
    if (url.includes('agent-features'))
      return reply({ status: 200, body: { features: { store_and_forward: true, custom_function_examples: true }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 100 * 1024 * 1024 }, reasons: {} } });
    if (url.includes('/validate') && (init as RequestInit)?.method === 'POST') {
      const b = JSON.parse(String((init as RequestInit).body ?? '{}'));
      // Open-time call carries the full stored scheme (has triggerMode for CONDITION_BASED).
      const isOpen = b.collectionScheme && ('triggerMode' in b.collectionScheme || b.collectionScheme.type === 'TIME_BASED');
      if (isOpen)
        return reply({ status: 200, body: { ok: true, errors: [], warnings: [], tree, partitions } });
      return reply({ status: 200, body: { ok: true, errors: [], warnings: [], tree: null, partitions: [] } });
    }
    return reply({ status: 404, body: {} });
  });
}

const NOT_TREE_C1 = { not: { cmp: '>', left: { signal: 7 }, right: { const: 5 } } };
const CMP_TREE_C1 = { cmp: '>', left: { signal: 7 }, right: { const: 0 } };
const MRET_TREE_C1 = { mret: [['hot', { cmp: '>', left: { signal: 7 }, right: { const: 50 } }]] };

/** Second textarea in the edit form is the condition expression editor. */
const condExprTextarea = () => createWrapper(document.body).findAllTextareas()[1];

/** Condition tabs widget (contains 'alarms' tab link). */
const condTabsWidget = () => createWrapper(document.body).findAllTabs().find((t) => t.findTabLinkById('alarms') !== null)!;

describe('C1 stored-text rule: expression edits saved when /validate returns a tree', () => {
  it('P3-REEMIT-EXPR: expression-mode campaign, edit expression, PUT carries the new expression (mutant "builder-compare" → drops edit, PUT is desc-only)', async () => {
    const tpl = { ...BASE_TEMPLATE, campaignId: 'c1ex', campaignName: 'c1ex', description: 'd',
      signalsToCollect: [7], collectionScheme: { type: 'CONDITION_BASED', conditionExpression: '!(signal(7) > 5)', triggerMode: 'RISING_EDGE', minimumIntervalMs: 1000 } };
    serveC1(tpl, NOT_TREE_C1);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(150);
    // Expression mode: edit the textarea
    act(() => { condExprTextarea().setTextareaValue('!(signal(7) > 9)'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const b = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(b.collectionScheme?.conditionExpression).toBe('!(signal(7) > 9)');
  });

  it('P3-REEMIT-TAB: builder campaign, switch to Expression tab, edit, PUT carries typed text (mutant "builder-compare" → stored text re-emitted)', async () => {
    const tpl = { ...BASE_TEMPLATE, campaignId: 'c1tab', campaignName: 'c1tab', description: 'd',
      signalsToCollect: [7], collectionScheme: { type: 'CONDITION_BASED', conditionExpression: 'signal(7) > 0', triggerMode: 'RISING_EDGE', minimumIntervalMs: 1000 } };
    serveC1(tpl, CMP_TREE_C1);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(150);
    act(() => { condTabsWidget().findTabLinkById('expression')!.click(); });
    act(() => { condExprTextarea().setTextareaValue('signal(7) > 42'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const b = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(b.collectionScheme?.conditionExpression).toBe('signal(7) > 42');
  });

  it('P3-REEMIT-ALARMS: alarms campaign, change threshold 50→60, PUT contains 60 (mutant "builder-compare" → stored text, threshold stays 50)', async () => {
    const tpl = { ...BASE_TEMPLATE, campaignId: 'c1al', campaignName: 'c1al', description: 'd',
      signalsToCollect: [7, 99], collectionScheme: { type: 'CONDITION_BASED', conditionExpression: "multi_rising_edge_trigger('hot', signal(7) > 50)", triggerMode: 'ALWAYS', minimumIntervalMs: 0 } };
    serveC1(tpl, MRET_TREE_C1);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(150);
    // Find and change the threshold input (value '50')
    const thrInput = createWrapper(document.body).findAllInputs().find((i) => i.findNativeInput().getElement().value === '50')!;
    act(() => { thrInput.setInputValue('60'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const b = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(String(b.collectionScheme?.conditionExpression)).toContain('60');
  });

  it('P3-REEMIT-SNF: expression edit + interval edit on S&F campaign, confirmed PUT carries the new expression (mutant "builder-compare" → old expression sent)', async () => {
    const tpl = { ...BASE_TEMPLATE, campaignId: 'c1snf', campaignName: 'c1snf', description: 'd',
      signalsToCollect: [7], collectionScheme: { type: 'CONDITION_BASED', conditionExpression: '!(signal(7) > 5)', triggerMode: 'RISING_EDGE', minimumIntervalMs: 1000,
        dataPartitions: [SNF_PARTITION] } };
    serveC1(tpl, NOT_TREE_C1);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(150);
    act(() => { condExprTextarea().setTextareaValue('!(signal(7) > 9)'); });
    const minIntF = () => createWrapper(document.body).findAllFormFields().find((f) => f.findLabel()?.getElement().textContent?.includes('Min trigger interval'))!;
    act(() => { minIntF().findControl()!.findInput()!.setInputValue('2000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(screen.queryByText(/saving deletes the data each car has stored/i)).toBeInTheDocument());
    act(() => { screen.getByTestId('snf-confirm-btn').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const b = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(b.collectionScheme?.conditionExpression).toBe('!(signal(7) > 9)');
  });

  it('R3-REEMIT: builder-fit campaign, change interval only, stored non-canonical text preserved (mutant "rule removed" → canonical text emitted → test fails)', async () => {
    const tpl = { ...BASE_TEMPLATE, campaignId: 'c1nc', campaignName: 'c1nc', description: 'd',
      signalsToCollect: [7], collectionScheme: { type: 'CONDITION_BASED', conditionExpression: 'signal(7)>0', triggerMode: 'RISING_EDGE', minimumIntervalMs: 1000 } };
    serveC1(tpl, CMP_TREE_C1);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(150);
    // Only change the interval (makes condition dirty; expression unchanged → stored text preserved).
    const minIntF = () => createWrapper(document.body).findAllFormFields().find((f) => f.findLabel()?.getElement().textContent?.includes('Min trigger interval'))!;
    act(() => { minIntF().findControl()!.findInput()!.setInputValue('2000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const b = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    // Stored non-canonical text 'signal(7)>0' (no spaces) must be preserved.
    expect(b.collectionScheme?.conditionExpression).toBe('signal(7)>0');
  });

  it('R3-EXPR-UNK: expression-only (tree does not fit builder), edit text + interval, PUT carries the typed text (mutant "builder-compare" → drops edit)', async () => {
    const tpl = { ...BASE_TEMPLATE, campaignId: 'c1unk', campaignName: 'c1unk', description: 'd',
      signalsToCollect: [7], collectionScheme: { type: 'CONDITION_BASED', conditionExpression: '!(signal(7) > 0)', triggerMode: 'RISING_EDGE', minimumIntervalMs: 1000 } };
    serveC1(tpl, NOT_TREE_C1);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(150);
    act(() => { condExprTextarea().setTextareaValue('!(signal(7) > 9)'); });
    const minIntF = () => createWrapper(document.body).findAllFormFields().find((f) => f.findLabel()?.getElement().textContent?.includes('Min trigger interval'))!;
    act(() => { minIntF().findControl()!.findInput()!.setInputValue('2000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const b = JSON.parse((putCalls()[0][1] as RequestInit).body as string);
    expect(b.collectionScheme?.conditionExpression).toBe('!(signal(7) > 9)');
  });
});

// ════════════════════════════════════════════════════════════════════════════
// C2: skipSnfConfirmRef left set after a confirm that did not reach the PUT
//
// Before the fix, three early returns in handleEdit left the flag set, so
// the next S&F content save skipped the confirmation.
// Fix: read and clear the flag on entry, check the local copy.
//
// Mutants: flag not cleared on entry → P3-SKIP-DESC, P3-SKIP-ERR each fail.
//          Cancel keeps the flag → R3-REF-TOGGLEOFF fails.
// ════════════════════════════════════════════════════════════════════════════

describe('C2 skipSnfConfirmRef cleared on entry to handleEdit', () => {
  const minIntFld = () => createWrapper(document.body).findAllFormFields()
    .find((f) => f.findLabel()?.getElement().textContent?.includes('Min trigger interval'))!;
  const confirmMsg = /saving deletes the data each car has stored/i;
  const snfTog = () => createWrapper(document.body).findAllToggles()
    .find((t) => /Store on the car and upload/i.test(t.getElement().textContent ?? ''))!;

  it('P3-SKIP-DESC: confirm resolves to description-only; the next S&F content save still asks (mutant "flag not cleared" → no confirmation shown → test fails)', async () => {
    serveG8(TPLX_SNF, { status: 200, body: { campaignId: TPLX_SNF.campaignId, updatedRows: [TPLX_SNF.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TPLX_SNF.campaignName));
    act(() => { screen.getByText(TPLX_SNF.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);
    // First save: change interval → confirmation.
    act(() => { minIntFld().findControl()!.findInput()!.setInputValue('2000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(screen.getByText(confirmMsg)).toBeInTheDocument());
    // Revert interval while confirming → description-only PUT.
    act(() => { minIntFld().findControl()!.findInput()!.setInputValue('1000'); });
    act(() => { screen.getByTestId('snf-confirm-btn').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    // Second save: change interval again → must ask again.
    act(() => { minIntFld().findControl()!.findInput()!.setInputValue('3000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await tick(150);
    expect(screen.queryByText(confirmMsg)).toBeInTheDocument();
    expect(putCalls()).toHaveLength(1);
  });

  it('P3-SKIP-ERR: confirm hits a client error; the corrected save still asks (mutant "flag not cleared" → no confirmation → test fails)', async () => {
    serveG8(TPLX_SNF, { status: 200, body: { campaignId: TPLX_SNF.campaignId, updatedRows: [TPLX_SNF.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TPLX_SNF.campaignName));
    act(() => { screen.getByText(TPLX_SNF.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);
    act(() => { minIntFld().findControl()!.findInput()!.setInputValue('2000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(screen.getByText(confirmMsg)).toBeInTheDocument());
    // Clear interval → validation error on confirm click.
    act(() => { minIntFld().findControl()!.findInput()!.setInputValue(''); });
    act(() => { screen.getByTestId('snf-confirm-btn').click(); });
    await tick(100);
    // Now fix and save again → must still ask.
    act(() => { minIntFld().findControl()!.findInput()!.setInputValue('3000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await tick(150);
    expect(screen.queryByText(confirmMsg)).toBeInTheDocument();
    expect(putCalls()).toHaveLength(0);
  });

  it('R3-REF-TOGGLEOFF: confirm resolves desc-only; turning S&F off on the next save still asks (mutant "Cancel keeps flag" → no confirmation → test fails)', async () => {
    serveG8(TPLX_SNF, { status: 200, body: { campaignId: TPLX_SNF.campaignId, updatedRows: [TPLX_SNF.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TPLX_SNF.campaignName));
    act(() => { screen.getByText(TPLX_SNF.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);
    act(() => { minIntFld().findControl()!.findInput()!.setInputValue('2000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(screen.getByText(confirmMsg)).toBeInTheDocument());
    act(() => { minIntFld().findControl()!.findInput()!.setInputValue('1000'); });
    act(() => { screen.getByTestId('snf-confirm-btn').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    // Now turn S&F off → must ask.
    act(() => { snfTog().findNativeInput().click(); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await tick(150);
    expect(screen.queryByText(confirmMsg)).toBeInTheDocument();
  });
});

// ════════════════════════════════════════════════════════════════════════════
// W double-click: Cancel is the rightmost footer button while confirming
//
// Mutant: HEAD order (confirm last) → test fails.
//         Alert moved back into content → test fails.
// ════════════════════════════════════════════════════════════════════════════

describe('W double-click: footer button order while confirming', () => {
  it('R3-DBL: snf-cancel-btn is last in the footer; snf-confirm-alert is in the footer (mutant "confirm last" or "alert in content" → test fails)', async () => {
    serveG8(TPLX_SNF, { status: 200, body: { campaignId: TPLX_SNF.campaignId, updatedRows: [TPLX_SNF.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TPLX_SNF.campaignName));
    act(() => { screen.getByText(TPLX_SNF.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);
    const minIntFld = () => createWrapper(document.body).findAllFormFields()
      .find((f) => f.findLabel()?.getElement().textContent?.includes('Min trigger interval'))!;
    act(() => { minIntFld().findControl()!.findInput()!.setInputValue('2000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(screen.getByTestId('snf-confirm-btn')).toBeInTheDocument());
    // Footer is the ancestor shared by both buttons and the alert.
    const footer = screen.getByTestId('snf-cancel-btn').closest('[class*="footer"]')!;
    const footerBtns = Array.from(footer.querySelectorAll('button')).map((b) => b.getAttribute('data-testid'));
    // Cancel must be the last button (rightmost slot).
    expect(footerBtns[footerBtns.length - 1]).toBe('snf-cancel-btn');
    // The alert must be inside the footer, not in the modal content.
    expect(footer.contains(screen.getByTestId('snf-confirm-alert'))).toBe(true);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// W rounding: stored 1001 ms round-trips exactly
//
// Mutant: drop Math.round at eventCaptureFields.ts:132 → 1000.9999... sent → test fails.
// ════════════════════════════════════════════════════════════════════════════

describe('W rounding: stored 1001 ms preserved on capture edit', () => {
  it('R3-MS1: stored 1001 ms, compression on, PUT carries exact integer 1001 (mutant "no Math.round" → 1000.999... sent → test fails)', async () => {
    const tpl = { ...BASE_TEMPLATE, campaignId: 'ms1', campaignName: 'ms1', description: 'd',
      signalsToCollect: [7], collectionScheme: { type: 'CONDITION_BASED', conditionExpression: 'signal(7) > 0',
        triggerMode: 'RISING_EDGE', minimumIntervalMs: 1000, postTriggerCollectionDuration: 1001 } };
    serveG8(tpl, { status: 200, body: { campaignId: tpl.campaignId, updatedRows: [tpl.campaignId] } });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);
    const compress = createWrapper(document.body).findAllCheckboxes()
      .find((c) => /compress/i.test(c.getElement().textContent ?? ''))
      ?? createWrapper(document.body).findAllToggles()
        .find((t) => /compress/i.test(t.getElement().textContent ?? ''))!;
    act(() => { compress.findNativeInput().click(); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const v = JSON.parse((putCalls()[0][1] as RequestInit).body as string).collectionScheme.postTriggerCollectionDuration;
    expect(v).toBe(1001);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// W in-flight: form inputs disabled while PUT is in flight
//
// Mutant: the fieldset's disabled={editSubmitting} → false (or the fieldset removed) →
//   the form's controls stay enabled while submitting → test fails.
// ════════════════════════════════════════════════════════════════════════════

describe('W in-flight: form inputs disabled while editSubmitting', () => {
  it('R3-INFLIGHT: every form control disabled while the PUT is in flight, re-enabled on completion (mutant "not disabled" → test fails)', async () => {
    const tpl = { ...BASE_TEMPLATE, campaignId: 'inflt', campaignName: 'inflt', description: 'd',
      signalsToCollect: [7], collectionScheme: { type: 'CONDITION_BASED', conditionExpression: 'signal(7) > 0', triggerMode: 'RISING_EDGE', minimumIntervalMs: 1000 } };
    // Set up a PUT that hangs until we resolve it.
    let resolvePut!: (r: Response) => void;
    const putPromise = new Promise<Response>((r) => { resolvePut = r; });
    const reply = (s: number, body: unknown) =>
      ({ ok: s < 400, status: s, json: async () => body }) as Response;
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if ((init as RequestInit)?.method === 'PUT') return putPromise;
      if (url.endsWith('/campaigns') || url.includes('/campaigns?'))
        return reply(200, { campaigns: [tpl] });
      if (url.includes('signal-catalog')) return reply(200, { signals: ALL_SIGNALS });
      if (url.includes('decoder-manifests')) return reply(200, { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
      if (url.includes('collection-scheme')) return reply(200, { collectionScheme: tpl.collectionScheme });
      if (url.includes('agent-features')) return reply(200, { features: { store_and_forward: false }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 0 }, reasons: {} });
      if (url.includes('/validate') && (init as RequestInit)?.method === 'POST')
        return reply(200, { ok: true, errors: [], warnings: [], tree: null, partitions: [] });
      return reply(404, {});
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(tpl.campaignName));
    act(() => { screen.getByText(tpl.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    // Click save (PUT is now pending).
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    // While in-flight, every kind of control in the form is disabled: the description and the
    // condition text, the min-interval input, the manifest select's trigger and the condition tabs.
    const formControls = () => {
      const fs = screen.getByTestId('campaign-edit-fieldset');
      return Array.from(fs.querySelectorAll('textarea, input, button')) as HTMLElement[];
    };
    const minInterval = () => createWrapper(document.body).findAllFormFields()
      .find((f) => f.findLabel()?.getElement().textContent?.includes('Min trigger interval'))!
      .findControl()!.findInput()!.findNativeInput().getElement();
    await waitFor(() => expect(screen.getByTestId('campaign-edit-fieldset').matches(':disabled')).toBe(true));
    expect(formControls().length).toBeGreaterThan(5);
    expect(formControls().every((el) => el.matches(':disabled'))).toBe(true);
    expect(minInterval().matches(':disabled')).toBe(true);
    // The footer's Save stays outside the fieldset.
    expect(screen.getByTestId('campaign-edit-fieldset').contains(screen.getByTestId('campaign-edit-save'))).toBe(false);
    // Resolve the PUT.
    act(() => { resolvePut(reply(200, { campaignId: tpl.campaignId, updatedRows: [tpl.campaignId] })); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    // After completion, the form is enabled again.
    await waitFor(() => expect(minInterval().matches(':disabled')).toBe(false));
    const ta = createWrapper(document.body).findAllTextareas()[0].getElement().querySelector('textarea');
    expect((ta as HTMLTextAreaElement).matches(':disabled')).toBe(false);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// Fix G8 cycle 4 — Critical token check + keepdirty + untested mechanisms
// ════════════════════════════════════════════════════════════════════════════

/** Resolve a Response-shaped gate entry. */
const okPutReply = (id: string): Response =>
  ({ ok: true, status: 200, json: async () => ({ campaignId: id, updatedRows: [id] }) }) as Response;

const fieldset = () => screen.getByTestId('campaign-edit-fieldset');

/** Dispatch a real mouse click on the element that shows the given text (bypasses disabled fieldset). */
const labelClick = (text: string) =>
  act(() => {
    screen.getByText(text).dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
  });

const toggleByText = (re: RegExp) =>
  createWrapper(document.body).findAllToggles().find((t) => re.test(t.getElement().textContent ?? ''))!;

const minIntField = () =>
  createWrapper(document.body)
    .findAllFormFields()
    .find((f) => f.findLabel()?.getElement().textContent?.includes('Min trigger interval'))!
    .findControl()!
    .findInput()!;

const descField = () => createWrapper(document.body).findAllTextareas()[0];

const confirmText = /saving deletes the data each car has stored/i;

// ── Shared fixtures for stale-token tests ────────────────────────────────────

const TPLX_A = {
  ...BASE_TEMPLATE,
  campaignId: 'aaa',
  campaignName: 'aaa',
  description: 'Campaign A',
  signalsToCollect: [7],
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: 'signal(7) > 0',
    triggerMode: 'RISING_EDGE',
    minimumIntervalMs: 1000,
  },
};

const TPLX_B_SNF = {
  ...BASE_TEMPLATE,
  campaignId: 'bbb',
  campaignName: 'bbb',
  description: 'Campaign B',
  signalsToCollect: [7, 1],
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: 'signal(1) > 3',
    triggerMode: 'RISING_EDGE',
    minimumIntervalMs: 5000,
    dataPartitions: [SNF_PARTITION],
  },
};

/** Build a mock that serves [tplA, tplB] with collection-scheme routed by campaignId query. */
function serveAB(
  tplA: typeof TPLX_A,
  tplB: typeof TPLX_B_SNF,
  gates: Array<(r: Response) => void>,
  gatePuts = true,
) {
  const reply = (s: number, b: unknown) => ({ ok: s < 400, status: s, json: async () => b }) as Response;
  mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
    const url = String(u);
    if ((init as RequestInit)?.method === 'PUT') {
      if (gatePuts) return new Promise<Response>((r) => gates.push(r));
      return reply(200, { campaignId: 'x', updatedRows: ['x'] });
    }
    if (url.endsWith('/campaigns') || url.includes('/campaigns?'))
      return reply(200, { campaigns: [tplA, tplB] });
    if (url.includes('signal-catalog')) return reply(200, { signals: ALL_SIGNALS });
    if (url.includes('decoder-manifests'))
      return reply(200, { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
    if (url.includes('collection-scheme')) {
      const tpl = url.includes(tplB.campaignId) ? tplB : tplA;
      return reply(200, { collectionScheme: tpl.collectionScheme });
    }
    if (url.includes('agent-features'))
      return reply(200, { features: { store_and_forward: true }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 100 * 1024 * 1024 }, reasons: {} });
    if (url.includes('/validate') && (init as RequestInit)?.method === 'POST')
      return reply(200, { tree: null, partitions: [] });
    return reply(404, {});
  });
}

async function openEditOf(tpl: { campaignName: string }) {
  await waitFor(() => screen.getByText(tpl.campaignName));
  act(() => { screen.getByText(tpl.campaignName).click(); });
  await waitFor(() => screen.getByTestId('campaign-edit-btn'));
  act(() => { screen.getByTestId('campaign-edit-btn').click(); });
  await waitFor(() => screen.getByTestId('campaign-edit-save'));
}

// ════════════════════════════════════════════════════════════════════════════
// Critical: stale PUT must not write into the new campaign's form
// Mutant for each path: remove the editOpenTokenRef check → test fails.
// ════════════════════════════════════════════════════════════════════════════

describe('R4-STALE: a PUT completing after the form was closed and reopened', () => {
  it('R4-STALE-OTHER: A saved (content), form closed, B opened, A responds → B shows no success alert (mutant "no token check" → alert appears on B → test fails)', async () => {
    const gates: Array<(r: Response) => void> = [];
    serveAB(TPLX_A, TPLX_B_SNF, gates);
    render(<CampaignViewer />);

    // 1. Open A, change interval → PUT gated.
    await openEditOf(TPLX_A);
    await tick(80);
    act(() => { minIntField().setInputValue('2000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await tick(20);
    expect(putCalls()).toHaveLength(1);

    // 2. Close A's form with the modal's X (dismiss).
    const modal = createWrapper(document.body).findAllModals().find((m) => m.isVisible())!;
    act(() => { modal.findDismissButton().click(); });

    // 3. Open B.
    await openEditOf(TPLX_B_SNF);
    await tick(80);

    // 4. Release A's gate.
    await act(async () => { gates[0](okPutReply(TPLX_A.campaignId)); });
    await tick(80);

    // Property: B shows no success alert (A's result must not land on B).
    const alert = document.body.textContent?.match(
      /Description updated\.|Template and \d+ assignment row\(s\) updated\./,
    )?.[0] ?? null;
    expect(alert).toBeNull();

    // The harmful step: B's next save (a description edit only) must carry nothing of A's scheme.
    act(() => { descField().setTextareaValue('B description edit'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(2));
    const bBody = JSON.parse((putCalls()[1][1] as RequestInit).body as string);
    expect(bBody).toEqual({ campaignId: TPLX_B_SNF.campaignId, description: 'B description edit' });
  });

  it('R4-NO-DISMISS: the form cannot be closed (X or Cancel) while its PUT is in flight (mutants "onDismiss guard removed", "Cancel enabled" → the form closes → test fails)', async () => {
    const gates: Array<(r: Response) => void> = [];
    serveAB(TPLX_A, TPLX_B_SNF, gates);
    render(<CampaignViewer />);
    await openEditOf(TPLX_A);
    await tick(80);
    act(() => { minIntField().setInputValue('2000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await tick(20);
    expect(putCalls()).toHaveLength(1);

    const editModal = () => createWrapper(document.body).findAllModals().find((m) => m.isVisible());
    expect((screen.getByTestId('campaign-edit-cancel') as HTMLButtonElement).disabled).toBe(true);
    act(() => { screen.getByTestId('campaign-edit-cancel').click(); });
    expect(editModal()).toBeTruthy();
    act(() => { editModal()!.findDismissButton().click(); });
    expect(editModal()).toBeTruthy();
    expect(screen.queryByTestId('campaign-edit-save')).not.toBeNull();

    // After the response, the form can be closed again.
    await act(async () => { gates[0](okPutReply(TPLX_A.campaignId)); });
    await tick(80);
    expect((screen.getByTestId('campaign-edit-cancel') as HTMLButtonElement).disabled).toBe(false);
    act(() => { editModal()!.findDismissButton().click(); });
    await waitFor(() => expect(editModal()).toBeFalsy());
  });

  it('R4-STALE-OTHER-DESC: A description-only save completes after B opened → B shows no success alert (mutant "no descToken check" → "Description updated." appears on B → test fails)', async () => {
    const gates: Array<(r: Response) => void> = [];
    serveAB(TPLX_A, TPLX_B_SNF, gates);
    render(<CampaignViewer />);

    // 1. Open A, edit description only → description-only PUT gated.
    await openEditOf(TPLX_A);
    await tick(80);
    act(() => { descField().setTextareaValue('A new description'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await tick(20);
    expect(putCalls()).toHaveLength(1);

    // 2. Close A, open B.
    const modal = createWrapper(document.body).findAllModals().find((m) => m.isVisible())!;
    act(() => { modal.findDismissButton().click(); });
    await openEditOf(TPLX_B_SNF);
    await tick(80);

    // 3. Release A's description-only PUT gate.
    await act(async () => { gates[0](okPutReply(TPLX_A.campaignId)); });
    await tick(80);

    // Property: B shows no "Description updated." alert.
    const alert = document.body.textContent?.match(/Description updated\./)?.[ 0] ?? null;
    expect(alert).toBeNull();
  });
});

// ════════════════════════════════════════════════════════════════════════════
// T10A.1: toggle clicks during PUT are blocked (disabled prop on EventCaptureOptions
// and StoreAndForwardPartitions, ORed with editSubmitting).
// Pre-fix ("keepdirty") tests verified that clicks WERE captured; post-fix they
// must be blocked.  Mutant: drop `disabled={editSubmitting}` from either component
// in CampaignViewer → click reaches onChange → state changes → test fails.
// ════════════════════════════════════════════════════════════════════════════

describe('R4-INF-toggle: label clicks during PUT are blocked (T10A.1)', () => {
  it('R4-INF-COMPRESS-LABEL: compress toggle click during PUT is blocked; next save is description-only (mutant "disabled prop not passed" → click changes state → next save carries SNAPPY → test fails)', async () => {
    const tpl = {
      ...BASE_TEMPLATE,
      campaignId: 'compress-test',
      campaignName: 'compress-test',
      description: 'd',
      signalsToCollect: [7],
      collectionScheme: {
        type: 'CONDITION_BASED',
        conditionExpression: 'signal(7) > 0',
        triggerMode: 'RISING_EDGE',
        minimumIntervalMs: 1000,
      },
    };

    const gates: Array<(r: Response) => void> = [];
    const reply = (s: number, b: unknown) => ({ ok: s < 400, status: s, json: async () => b }) as Response;
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if ((init as RequestInit)?.method === 'PUT') return new Promise<Response>((r) => gates.push(r));
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return reply(200, { campaigns: [tpl] });
      if (url.includes('signal-catalog')) return reply(200, { signals: ALL_SIGNALS });
      if (url.includes('decoder-manifests')) return reply(200, { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
      if (url.includes('collection-scheme')) return reply(200, { collectionScheme: tpl.collectionScheme });
      if (url.includes('agent-features')) return reply(200, { features: { store_and_forward: false }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 0 }, reasons: {} });
      if (url.includes('/validate') && (init as RequestInit)?.method === 'POST') return reply(200, { tree: null, partitions: [] });
      return reply(404, {});
    });

    render(<CampaignViewer />);
    await openEditOf(tpl);
    await tick(80);

    // Start a content PUT (interval change).
    act(() => { minIntField().setInputValue('2000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(fieldset().matches(':disabled')).toBe(true));

    // Dispatch a click on the Compress toggle's label span.
    // With the T10A.1 fix the toggle is disabled → onClick is undefined → state unchanged.
    labelClick('Compress uploads (Snappy)');
    // S1: the native input must still be disabled and its checked value must be unchanged.
    expect(toggleByText(/Compress uploads/).findNativeInput().getElement().disabled, 'compress input must be disabled when click is dispatched').toBe(true);
    expect((toggleByText(/Compress uploads/).findNativeInput().getElement() as HTMLInputElement).checked, 'compress checked value must not change while PUT is in flight').toBe(false);

    // Release the first PUT gate.
    await act(async () => { gates[0](reply(200, { campaignId: tpl.campaignId, updatedRows: [tpl.campaignId] })); });
    await waitFor(() => expect(fieldset().matches(':disabled')).toBe(false));

    // Save again: compress is still false (click was blocked) → content unchanged → description-only PUT.
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls().length).toBeGreaterThanOrEqual(2));
    // Release the second gate so the PUT resolves.
    if (gates.length > 1) {
      await act(async () => { gates[1](reply(200, { campaignId: tpl.campaignId, updatedRows: [tpl.campaignId] })); });
    }

    const secondBody = JSON.parse((putCalls()[1][1] as RequestInit).body as string);
    // Property: second PUT is description-only (no content fields, no compression = SNAPPY).
    // Mutant "disabled prop not passed" → compress toggle fires → state becomes true →
    // second save carries compression = SNAPPY → isDescOnly check fails. ✓
    expect(secondBody.collectionScheme?.compression).toBeUndefined();
    // Exactly {campaignId, description} — no collectionScheme.
    expect(Object.keys(secondBody).sort()).toEqual(['campaignId', 'description']);
  });

  it('R4-INF-SNF-LABEL: S&F toggle click during confirmed PUT is blocked; next save is description-only (no confirmation) (mutant "disabled prop not passed" → click turns S&F off → next save shows confirm → test fails)', async () => {
    const tpl = { ...TPLX_B_SNF, campaignId: 'snf-label', campaignName: 'snf-label', description: 'd' };

    const gates: Array<(r: Response) => void> = [];
    const reply = (s: number, b: unknown) => ({ ok: s < 400, status: s, json: async () => b }) as Response;
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if ((init as RequestInit)?.method === 'PUT') return new Promise<Response>((r) => gates.push(r));
      if (url.endsWith('/campaigns') || url.includes('/campaigns?')) return reply(200, { campaigns: [tpl] });
      if (url.includes('signal-catalog')) return reply(200, { signals: ALL_SIGNALS });
      if (url.includes('decoder-manifests')) return reply(200, { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
      if (url.includes('collection-scheme')) return reply(200, { collectionScheme: tpl.collectionScheme });
      if (url.includes('agent-features')) return reply(200, { features: { store_and_forward: true }, bufferAboveOne: false, storeAndForward: { maxPartitionBytes: 100 * 1024 * 1024 }, reasons: {} });
      if (url.includes('/validate') && (init as RequestInit)?.method === 'POST') return reply(200, { tree: null, partitions: [] });
      return reply(404, {});
    });

    render(<CampaignViewer />);
    await openEditOf(tpl);
    await tick(80);

    // Start a content PUT that needs S&F confirmation.
    act(() => { minIntField().setInputValue('2000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => screen.getByText(confirmText));
    act(() => { screen.getByTestId('snf-confirm-btn').click(); });
    await waitFor(() => expect(fieldset().matches(':disabled')).toBe(true));

    // Click the S&F toggle's label span during the in-flight PUT.
    // With the T10A.1 fix the toggle is disabled → click is blocked → S&F stays enabled.
    labelClick('Store on the car and upload on a condition');
    // S1: the native input must still be disabled and its checked value must be unchanged (true = S&F on).
    expect(toggleByText(/Store on the car and upload/).findNativeInput().getElement().disabled, 'S&F master input must be disabled when click is dispatched').toBe(true);
    expect((toggleByText(/Store on the car and upload/).findNativeInput().getElement() as HTMLInputElement).checked, 'S&F master checked value must not change while PUT is in flight').toBe(true);

    // Release the gate.
    await act(async () => { gates[0](reply(200, { campaignId: tpl.campaignId, updatedRows: [tpl.campaignId] })); });
    await waitFor(() => expect(fieldset().matches(':disabled')).toBe(false));

    // Save again: S&F still enabled (click was blocked), content unchanged from just-saved scheme
    // → description-only path → no S&F confirmation shown.
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await tick(100);

    // Property: NO S&F confirmation (content is description-only).
    // Mutant "disabled prop not passed" → S&F click turns it off → editSnfDirty=true →
    // next save builds newScheme without dataPartitions, storedHasSnf=true → confirm shown → test fails. ✓
    expect(screen.queryByText(confirmText)).not.toBeInTheDocument();
    // PUT is sent (description-only), no pending confirmation.
    await waitFor(() => expect(putCalls()).toHaveLength(2));
    // Release the second gate.
    if (gates.length > 1) {
      await act(async () => { gates[1](reply(200, { campaignId: tpl.campaignId, updatedRows: [tpl.campaignId] })); });
    }
    const secondBody = JSON.parse((putCalls()[1][1] as RequestInit).body as string);
    expect(Object.keys(secondBody).sort()).toEqual(['campaignId', 'description']);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// Untested mechanisms (all three mutants previously failed 0 tests)
// ════════════════════════════════════════════════════════════════════════════

describe('R4 untested mechanisms', () => {
  it('R4-CANCEL-THEN-SAVE: confirm shown, Cancel, Save again → modal shown again, no PUT sent (mutant "Cancel sets flag true" → no confirm on second save → test fails)', async () => {
    const tpl = { ...TPLX_B_SNF, campaignId: 'cancel-test', campaignName: 'cancel-test', description: 'd' };
    serveG8(tpl);
    render(<CampaignViewer />);
    await openEditOf(tpl);
    await tick(80);

    act(() => { minIntField().setInputValue('2000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => screen.getByText(confirmText));

    // Cancel.
    act(() => { screen.getByTestId('snf-cancel-btn').click(); });

    // Save again.
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await tick(100);

    // Property: confirmation must reappear and no PUT was sent.
    expect(screen.queryByText(confirmText)).toBeInTheDocument();
    expect(putCalls()).toHaveLength(0);
  });

  it('R4-PRETRIG-1001: pre-trigger afterSeconds 1.001 → postTriggerCollectionDuration = 1001 ms exactly (mutant "Math.round removed" → 1000.999... sent → test fails)', () => {
    const v = {
      ...defaultEventCapture(),
      preTrigger: { enabled: true, beforeSeconds: '1', afterSeconds: '1.001', sampleEveryMs: '100' },
    };
    const f = eventCaptureSchemeFields(v, 'CONDITION_BASED', [7]) as any;
    // Property: rounded to exactly 1001 ms.
    expect(f.postTriggerCollectionDuration).toBe(1001);
  });

  it('P2-INVALID: invalid post-trigger (-5 s) with description edit → error shown, no PUT (mutant "pre-check after unchanged check" → error silently dropped → test fails)', async () => {
    const tpl = {
      ...BASE_TEMPLATE,
      campaignId: 'invalid-pt',
      campaignName: 'invalid-pt',
      description: 'd',
      signalsToCollect: [7],
      collectionScheme: {
        type: 'CONDITION_BASED',
        conditionExpression: 'signal(7) > 0',
        triggerMode: 'RISING_EDGE',
        minimumIntervalMs: 1000,
      },
    };
    serveG8(tpl);
    render(<CampaignViewer />);
    await openEditOf(tpl);
    await tick(80);

    // Enter an invalid post-trigger duration and also change description.
    const postTriggerField = createWrapper(document.body)
      .findAllFormFields()
      .find((f) => f.findLabel()?.getElement().textContent?.includes('Post-trigger duration'))!;
    act(() => { postTriggerField.findControl()!.findInput()!.setInputValue('-5'); });
    act(() => { descField().setTextareaValue('new description'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await tick(100);

    // Property: error shown, no PUT.
    expect(screen.queryByText(/Post-trigger: must be a whole number/)).toBeInTheDocument();
    expect(putCalls()).toHaveLength(0);
  });
});
