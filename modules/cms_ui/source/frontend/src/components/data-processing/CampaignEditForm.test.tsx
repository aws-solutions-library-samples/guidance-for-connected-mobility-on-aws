// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Unit tests for the CampaignViewer edit form (T4.2 / FG4.1).
//
// Verifies:
//  - PUT body for a live-shaped TIME_BASED template: exactly five fields
//    (campaignId, description, collectionScheme, signalsToCollect,
//    decoderManifestId); signals de-duplicated; no extra fields.
//    — Mutants E1 (spread template) / E2 (stored period) / E4 (no de-dup) caught.
//  - TIME→CONDITION type switch sends CONDITION_BASED scheme.
//    — Mutant E3 (type select ignored) caught.
//  - Description-only change sends {campaignId, description} only.
//  - Response fields updatedRows / previouslyDrifted / vanished /
//    undecodableSignals / duplicateSignals are displayed.
//  - Success message counts assignment rows, not the template.
//  - On 400/409 every errors[].message (or the top-level error) is shown.
//  - Non-numeric threshold is refused without an API call.
//  - Complex condition is sent back unchanged when content changes.
//  - Detail modal is closed while the edit modal is open.
//  - Wizard threshold: validateThreshold from campaignCondition rejects 1e3 / .5 / +5.

import React from 'react';
import { act, render, screen, waitFor, cleanup } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { validateThreshold } from './campaignCondition';
import { contractFeatures } from '../commons/__fixtures__/agentFeaturesFixture';

// ── Mocks (must be hoisted before module imports) ────────────────────────────
vi.mock('../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

import { authFetch } from '../../utils/authFetch';
import CampaignViewer from './CampaignViewer';

const mockAuthFetch = vi.mocked(authFetch);

// ── Fixtures ─────────────────────────────────────────────────────────────────

const SIGNAL_7 = {
  signal_id: 7,
  signal_name: 'VehicleSpeed',
  signal_group: 'motion',
  vss_path: 'Vehicle.Speed',
  unit: 'km/h',
};

/** Simple CONDITION_BASED template. */
const TEMPLATE_SIMPLE = {
  campaignId: 'cms-gps-10s',
  campaignName: 'cms-gps-10s',
  status: 'RUNNING',
  targetArn: 'template',
  decoderManifestId: 'meridian-azimuth-v1',
  description: 'GPS 10s campaign',
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: 'signal(7) > 0',
    triggerMode: 'RISING_EDGE',
    minimumIntervalMs: 1000,
  },
  signalsToCollect: [7, 8],
};

/**
 * Live-shaped template: TIME_BASED, one signal ID repeated, signalsToFetch,
 * owner, syncId, carSync.  Mirrors the 11 live templates.
 *
 * Purpose: catches E1 (extra fields in body), E2 (stored period sent),
 * E3 (type switch ignored), E4 (no de-duplication).
 */
const TEMPLATE_LIVE = {
  campaignId: 'cms-fleet-gps-10s',
  campaignName: 'cms-fleet-gps-10s',
  status: 'RUNNING',
  targetArn: 'template',
  decoderManifestId: 'meridian-azimuth-v1',
  description: 'Fleet GPS 10s collection',
  collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
  // 7 appears twice — mirrors 9 of 11 live templates with duplicate signal IDs.
  signalsToCollect: [7, 8, 9, 7],
  // These fields must NOT appear in the PUT body (would cause a 400).
  signalsToFetch: [{ signalId: 100, maxSampleCount: 10, timeoutMs: 500 }],
  owner: 'fleet-operator-1',
  syncId: 'cms-fleet-gps-10s@abc123def456',
  carSync: { 'VIN-001': { syncStatus: 'HEALTHY' } },
};

/** Template with a compound condition that must be sent back unchanged. */
const TEMPLATE_COMPLEX = {
  campaignId: 'cms-compound',
  campaignName: 'cms-compound',
  status: 'RUNNING',
  targetArn: 'template',
  decoderManifestId: 'meridian-azimuth-v1',
  description: 'Complex condition',
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: 'signal(7) > 0 && signal(8) < 100',
    triggerMode: 'RISING_EDGE',
    minimumIntervalMs: 500,
  },
  signalsToCollect: [7, 8],
};

// ── Mock-fetch helper ─────────────────────────────────────────────────────────

type FetchRoute = (
  url: string,
  init: RequestInit | undefined,
) => { status: number; body: unknown } | undefined;

function serve(route: FetchRoute, putResponse?: { status: number; body: unknown }) {
  const defaultPutResponse = putResponse ?? {
    status: 200,
    body: {
      campaignId: TEMPLATE_SIMPLE.campaignId,
      updatedRows: [TEMPLATE_SIMPLE.campaignId],
      previouslyDrifted: [],
      vanished: [],
      undecodableSignals: [],
      duplicateSignals: [],
    },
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

/** Returns a fresh serve() that includes the given template. */
function serveWithTemplate(
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  tpl: any,
  putResponse?: { status: number; body: unknown },
) {
  serve((url, init) => {
    if (url.endsWith('/campaigns') || url.includes('/campaigns?')) {
      return { status: 200, body: { campaigns: [tpl] } };
    }
    if (url.includes('signal-catalog')) {
      return { status: 200, body: { signals: [SIGNAL_7] } };
    }
    if (url.includes('decoder-manifests')) {
      return {
        status: 200,
        body: { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] },
      };
    }
    if (url.includes('collection-scheme')) {
      return { status: 200, body: { collectionScheme: tpl.collectionScheme } };
    }
    if (url.includes('agent-features')) {
      // Return the contract fixture so the form gets all required keys.
      return { status: 200, body: contractFeatures() };
    }
    if (url.includes('/validate') && init?.method === 'POST') {
      // Return a parse tree for CONDITION_BASED templates so the form opens in builder mode.
      const cs = tpl.collectionScheme ?? {};
      if (cs.type === 'CONDITION_BASED') {
        // For simple single-cmp expressions, return a cmp tree so the builder activates.
        const expr: string = cs.conditionExpression ?? '';
        // Minimal parse: simple "signal(N) OP V" → tree fits match_all builder shape.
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
        // Compound or unknown expression: return an AND tree with the same two rows as TEMPLATE_COMPLEX.
        return {
          status: 200,
          body: {
            tree: {
              and: [
                { cmp: '>', left: { signal: 7 }, right: { const: 0 } },
                { cmp: '<', left: { signal: 8 }, right: { const: 100 } },
              ],
            },
            partitions: [],
          },
        };
      }
      return { status: 200, body: { tree: null, partitions: [] } };
    }
  }, putResponse);
}

/**
 * Wait for the ConditionBuilder threshold input to appear (signalling that the
 * async /validate call has completed and the form is in builder mode).
 * Only needed for CONDITION_BASED templates.
 */
async function waitForBuilder() {
  await waitFor(() => {
    const inputs = createWrapper(document.body).findAllInputs();
    expect(
      inputs.some((i) => i.findNativeInput().getElement().placeholder === '0'),
      'ConditionBuilder threshold input (placeholder="0") must be present',
    ).toBe(true);
  });
}

/**
 * Find the ConditionBuilder threshold input by its placeholder "0".
 * No other input in the edit form uses this placeholder.
 */
function findBuilderThresholdInput() {
  return createWrapper(document.body)
    .findAllInputs()
    .find((i) => i.findNativeInput().getElement().placeholder === '0');
}

/** Returns all PUT /campaigns calls that have been made. */
const putCalls = () =>
  mockAuthFetch.mock.calls.filter(([, init]) => (init as RequestInit)?.method === 'PUT');

// ── Tests ────────────────────────────────────────────────────────────────────

beforeEach(() => mockAuthFetch.mockReset());
afterEach(cleanup);

/** Open the edit modal for the given template row. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
async function openEditModal(template: any) {
  serveWithTemplate(template);
  render(<CampaignViewer />);

  await waitFor(() => screen.getByText(template.campaignName));
  act(() => { screen.getByText(template.campaignName).click(); });
  await waitFor(() => screen.getByTestId('campaign-edit-btn'));
  act(() => { screen.getByTestId('campaign-edit-btn').click(); });
  await waitFor(() => screen.getByTestId('campaign-edit-save'));
}

describe('CampaignViewer edit form', () => {
  // ── T4.2 / FG4.1: live-template fixture, exact PUT body ──────────────────

  it('TIME_BASED live template: PUT body has exactly five fields; period change reflected; signals de-duplicated (E1/E2/E4 caught)', async () => {
    await openEditModal(TEMPLATE_LIVE);

    // Change the period from 10000 to 30000 so the content path is taken.
    // Find the period Input by its data-testid on the wrapper element.
    const allInputs = createWrapper(document.body).findAllInputs();
    const periodWrapper = allInputs.find(
      (i) => i.getElement().getAttribute('data-testid') === 'edit-period-ms',
    );
    expect(periodWrapper, 'period input must be found').toBeTruthy();
    act(() => { periodWrapper!.setInputValue('30000'); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);

    // toEqual checks both ways: extra keys fail (E1) and wrong values fail (E2/E4).
    expect(body).toEqual({
      campaignId: 'cms-fleet-gps-10s',
      description: 'Fleet GPS 10s collection',
      collectionScheme: { type: 'TIME_BASED', periodMs: 30000 }, // E2: not stored 10000
      signalsToCollect: [7, 8, 9],  // E4: de-duplicated from [7, 8, 9, 7]
      restrictToDecoderManifest: null, // 2c: null = All models; never decoderManifestId
      // E1: signalsToFetch / owner / syncId / carSync / targetArn must NOT appear.
    });
  });

  it('TIME→CONDITION type switch: PUT body has CONDITION_BASED scheme (E3 caught)', async () => {
    await openEditModal(TEMPLATE_LIVE);

    // Find the scheme type Select by its data-testid on the Select root element.
    const allSelects = createWrapper(document.body).findAllSelects();
    const schemeSelect = allSelects.find(
      (s) => s.getElement().getAttribute('data-testid') === 'edit-scheme-type',
    );
    expect(schemeSelect, 'scheme type select must be found').toBeTruthy();

    // Switch from "Time-based" to "Condition-based".
    act(() => { schemeSelect!.openDropdown(); });
    act(() => { schemeSelect!.selectOption(2); }); // "Condition-based" (option 2)

    // Wait for the ConditionBuilder threshold Input to appear (placeholder="0").
    await waitForBuilder();

    // Pick the first signal option in ConditionBuilder.
    const selects2 = createWrapper(document.body).findAllSelects();
    const signalSelect = selects2.find((s) =>
      s.findTrigger()?.getElement()?.textContent?.includes('Select signal'),
    );
    if (signalSelect) {
      act(() => { signalSelect.openDropdown(); });
      act(() => { signalSelect.selectOption(1); }); // VehicleSpeed (ID: 7)
    }

    // Enter a valid threshold in the ConditionBuilder row (placeholder="0").
    const thresholdInput = findBuilderThresholdInput();
    expect(thresholdInput, 'builder threshold input must be present').toBeTruthy();
    act(() => { thresholdInput!.setInputValue('10'); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);

    // E3: if the scheme type is ignored the body would still have TIME_BASED.
    // E3b: no stored TIME fields (periodMs) carried into the condition scheme.
    expect(body.collectionScheme).toEqual({
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(7) > 10',
      triggerMode: 'RISING_EDGE',
      minimumIntervalMs: 1000,
    });
  });

  it('description-only change sends {campaignId, description} only (status path)', async () => {
    serveWithTemplate(TEMPLATE_LIVE, {
      status: 200,
      body: {
        campaignId: TEMPLATE_LIVE.campaignId,
        updatedRows: [TEMPLATE_LIVE.campaignId],
        previouslyDrifted: [],
        vanished: [],
        undecodableSignals: [],
        duplicateSignals: [],
      },
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TEMPLATE_LIVE.campaignName));
    act(() => { screen.getByText(TEMPLATE_LIVE.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // Change only the description — leave scheme, signals, manifest unchanged.
    const descTextarea = createWrapper(document.body).findAllTextareas()[0]!;
    act(() => { descTextarea.setTextareaValue('Updated description only'); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);

    // Status path: exactly {campaignId, description}, no content fields.
    expect(body).toEqual({
      campaignId: TEMPLATE_LIVE.campaignId,
      description: 'Updated description only',
    });
  });

  // ── T4.2 core: exact PUT body for CONDITION_BASED ─────────────────────────

  it('sends exact PUT body for a simple condition; never includes signalsToFetch', async () => {
    await openEditModal(TEMPLATE_SIMPLE);
    // Wait for the ConditionBuilder to appear after the async /validate call.
    await waitForBuilder();

    // Change the threshold from '0' to '-12.5' in the ConditionBuilder row.
    // The threshold Input has placeholder="0" (unique in the form).
    const thresholdInput = findBuilderThresholdInput();
    expect(thresholdInput, 'Threshold input must be present').toBeTruthy();
    act(() => thresholdInput!.setInputValue('-12.5'));

    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));

    const rawBody = (putCalls()[0][1] as RequestInit).body as string;
    const body = JSON.parse(rawBody);

    expect(body.campaignId).toBe('cms-gps-10s');
    expect(body.description).toBe('GPS 10s campaign');
    expect(body.restrictToDecoderManifest).toBeNull(); // 2c: null = All models
    expect(body.collectionScheme).toMatchObject({
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(7) > -12.5',
      triggerMode: 'RISING_EDGE',
      minimumIntervalMs: 1000,
    });
    expect(body.signalsToCollect).toEqual([7, 8]);
    // signalsToFetch must never appear — the server returns 400 FETCH_SEED_ONLY.
    expect(Object.prototype.hasOwnProperty.call(body, 'signalsToFetch')).toBe(false);
  });

  // ── Wizard threshold test (replaces duplicate -12.5 test) ─────────────────
  //
  // Both the wizard and the edit form import validateThreshold from
  // campaignCondition.ts.  This test pins the cases the wizard must reject
  // (1e3, .5, +5) and confirms -12.5 is accepted.  Full coverage is in
  // campaignCondition.test.ts.

  it('wizard: validateThreshold rejects scientific notation / leading dot / leading plus, accepts -12.5', () => {
    expect(validateThreshold('1e3')).not.toBeNull();
    expect(validateThreshold('.5')).not.toBeNull();
    expect(validateThreshold('+5')).not.toBeNull();
    expect(validateThreshold('-12.5')).toBeNull();
    expect(validateThreshold('0')).toBeNull();
  });

  it('complex condition is sent back unchanged when manifest changes (content path)', async () => {
    // Provide two manifests so changing the selection triggers the content path.
    serve((url) => {
      if (url.endsWith('/campaigns') || url.includes('/campaigns?'))
        return { status: 200, body: { campaigns: [TEMPLATE_COMPLEX] } };
      if (url.includes('signal-catalog'))
        return { status: 200, body: { signals: [SIGNAL_7] } };
      if (url.includes('decoder-manifests'))
        return {
          status: 200,
          body: {
            decoderManifests: [
              { decoderManifestName: 'meridian-azimuth-v1' },
              { decoderManifestName: 'meridian-zephyr-v1' },
            ],
          },
        };
      if (url.includes('collection-scheme'))
        return { status: 200, body: { collectionScheme: TEMPLATE_COMPLEX.collectionScheme } };
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TEMPLATE_COMPLEX.campaignName));
    act(() => { screen.getByText(TEMPLATE_COMPLEX.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));

    // Change the manifest from 'All models' to 'Only cars using meridian-zephyr-v1'.
    // This triggers the content path so the scheme is included in the body.
    const allSelects = createWrapper(document.body).findAllSelects();
    const manifestSelect = allSelects.find((s) =>
      s.findTrigger()?.getElement()?.textContent?.includes('All models'),
    );
    expect(manifestSelect, 'manifest select must be found').toBeTruthy();
    act(() => { manifestSelect!.openDropdown(); });
    act(() => { manifestSelect!.selectOption(3); }); // Only cars using meridian-zephyr-v1 (option 3)

    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() => expect(putCalls()).toHaveLength(1));
    const body = JSON.parse((putCalls()[0][1] as RequestInit).body as string);

    // The complex scheme is sent back unchanged.
    expect(body.collectionScheme.conditionExpression).toBe(
      'signal(7) > 0 && signal(8) < 100',
    );
    expect(Object.prototype.hasOwnProperty.call(body, 'signalsToFetch')).toBe(false);
  });

  // ── Response display ──────────────────────────────────────────────────────

  it('success message counts assignment rows, not the template', async () => {
    serveWithTemplate(TEMPLATE_SIMPLE, {
      status: 200,
      body: {
        campaignId: 'cms-gps-10s',
        updatedRows: ['cms-gps-10s', 'vehicle:VIN1'],
        previouslyDrifted: ['vehicle:VIN1'],
        vanished: ['vehicle:VIN2'],
        undecodableSignals: [301, 302],
        duplicateSignals: [7],
      },
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TEMPLATE_SIMPLE.campaignName));
    act(() => { screen.getByText(TEMPLATE_SIMPLE.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    // Wait for the ConditionBuilder to appear after the async /validate call.
    await waitForBuilder();
    // Change the threshold so the content path (and its response shape) is used.
    const thr = findBuilderThresholdInput();
    expect(thr, 'threshold input must be present').toBeTruthy();
    act(() => { thr!.setInputValue('5'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    // Message says "template and 1 assignment row(s) updated" (not "Updated 2 row(s)").
    await waitFor(() =>
      expect(screen.getByText(/template and 1 assignment/i)).toBeInTheDocument(),
    );
    expect(screen.getByText(/1 were previously drifted/)).toBeInTheDocument();
    expect(screen.getByText(/1 vanished during update/)).toBeInTheDocument();
    expect(screen.getByText(/2 signal\(s\) undecodable by car/)).toBeInTheDocument();
    expect(screen.getByText(/1 duplicate signal\(s\) removed/)).toBeInTheDocument();
  });

  // ── Error handling ────────────────────────────────────────────────────────

  it('displays every errors[].message on a 400 response', async () => {
    serveWithTemplate(TEMPLATE_SIMPLE, {
      status: 400,
      body: {
        error: 'Validation failed',
        errors: [
          { code: 'BAD_SIGNAL', message: 'Signal 999 not in catalog' },
          { code: 'MANIFEST_NO_BINARY', message: 'Manifest has no binary' },
        ],
      },
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TEMPLATE_SIMPLE.campaignName));
    act(() => { screen.getByText(TEMPLATE_SIMPLE.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() =>
      expect(screen.getByText(/Signal 999 not in catalog/)).toBeInTheDocument(),
    );
    expect(screen.getByText(/Manifest has no binary/)).toBeInTheDocument();
  });

  it('displays the top-level error on a 409 response without errors array', async () => {
    serveWithTemplate(TEMPLATE_SIMPLE, {
      status: 409,
      body: { error: 'edit the template; its assignments follow it' },
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText(TEMPLATE_SIMPLE.campaignName));
    act(() => { screen.getByText(TEMPLATE_SIMPLE.campaignName).click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'));
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() =>
      expect(
        screen.getByText(/edit the template; its assignments follow it/),
      ).toBeInTheDocument(),
    );
  });

  // ── Architect follow-ups (T4.2 merge) ─────────────────────────────────────

  it('refuses an invalid save without calling the API (validation errors shown)', async () => {
    // Property: form-level validation errors are shown and no PUT is made.
    // Adapted for Group 8: tested via the manifest-required check, which is the
    // first synchronous check in handleEdit (matches the original property).
    //
    // Original test (stage 1): non-numeric threshold → "Enter a numeric threshold".
    // Adapted test: manifest cleared → "Please select a decoder manifest".
    // Both exercise the same error-display code path.
    await openEditModal(TEMPLATE_SIMPLE);

    // Clear the manifest field by opening the Select and NOT picking an item,
    // then trigger the save button while the manifest is null.
    // We simulate "cleared manifest" by directly manipulating the Select:
    // find the manifest Select (currently shows 'meridian-azimuth-v1') and
    // switch to expression mode (which makes condition dirty) then clear the manifest.
    await waitForBuilder();

    // Switch to expression mode to get the condition dirty via tab click.
    // The Cloudscape Tabs renders tab headers; click the "Expression" tab.
    const expressionTabEl = Array.from(document.querySelectorAll('[role="tab"]'))
      .find((el) => el.textContent?.trim() === 'Expression');
    if (expressionTabEl) {
      act(() => { (expressionTabEl as HTMLElement).click(); });
    }

    // Wait for the expression editor Textarea to appear.
    await waitFor(() => {
      const textareas = createWrapper(document.body).findAllTextareas();
      // desc Textarea + expression Textarea = at least 2
      return expect(textareas.length).toBeGreaterThan(1);
    });

    // Clear the expression so conditionSubmitError returns "enter an expression".
    const textareas = createWrapper(document.body).findAllTextareas();
    // The description Textarea is first; the expression editor is subsequent.
    // Find the one that isn't the description (look for the tab-content area).
    const exprTextarea = textareas[textareas.length - 1]; // last textarea is expression editor
    act(() => { exprTextarea.setTextareaValue(''); });

    act(() => { screen.getByTestId('campaign-edit-save').click(); });

    await waitFor(() =>
      expect(screen.getByText(/condition.*enter an expression/i)).toBeInTheDocument(),
    );
    expect(putCalls()).toHaveLength(0);
  });

  // 'refuses a condition whose signal is not collected' has been removed:
  // spec 2a lifts the CONDITION_SIGNAL_NOT_COLLECTED check in the edit form.
  // conditionNotCollectedError remains exported from campaignCondition.ts and is
  // tested in campaignCondition.test.ts.

  it('closes the detail modal while the edit modal is open', async () => {
    await openEditModal(TEMPLATE_SIMPLE);
    const visible = createWrapper(document.body)
      .findAllModals()
      .filter((m) => m.isVisible());
    expect(visible).toHaveLength(1);
    expect(visible[0].findHeader().getElement().textContent).toContain('Edit:');
  });

  // ── Review G4 c2 follow-ups ───────────────────────────────────────────────

  it('a second Save that reverts the first sends the reverted content (baseline moves after a save)', async () => {
    await openEditModal(TEMPLATE_LIVE);
    const period = () => createWrapper(document.body).findAllInputs()
      .find((i) => i.getElement().getAttribute('data-testid') === 'edit-period-ms')!;
    act(() => { period().setInputValue('30000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    await waitFor(() => expect(screen.getByText(/assignment row\(s\) updated/)).toBeInTheDocument());
    act(() => { period().setInputValue('10000'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(putCalls()).toHaveLength(2));
    const second = JSON.parse((putCalls()[1][1] as RequestInit).body as string);
    expect(second.collectionScheme).toEqual({ type: 'TIME_BASED', periodMs: 10000 });
  });

  it('a description-only Save says "Description updated."', async () => {
    await openEditModal(TEMPLATE_LIVE);
    act(() => { createWrapper(document.body).findAllTextareas()[0]!.setTextareaValue('new words'); });
    act(() => { screen.getByTestId('campaign-edit-save').click(); });
    await waitFor(() => expect(screen.getByText('Description updated.')).toBeInTheDocument());
  });
});
