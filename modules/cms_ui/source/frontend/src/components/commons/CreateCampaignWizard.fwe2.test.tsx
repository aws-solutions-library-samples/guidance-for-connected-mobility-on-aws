// SPDX-License-Identifier: Apache-2.0
//
// Unit tests for T6.1(b): "Read DTCs" section — signalsToFetch builder, feature gating, viewer display.
//
// MUSTs:
//   1. Fetched DTC_INFO signal is added to signalsToCollect (spec §D5 F6).
//   2. "When this condition holds" timing option NOT shown when condition_based_fetch is off.
//   3. "Always" trigger mode shows an interval warning.
//   4. Campaign viewer shows condition text (not frequency) for a condition-based fetch entry.
//
// Mutants (each assertion is labelled M1..M4; each fails independently):
//   M1: signalsToFetch signal not merged into signalsToCollect → signalsToCollect missing signal
//   M2: condition timing option shown when condition_based_fetch is off → option in DOM
//   M3: Always warning element absent when trigger mode = ALWAYS → warning testid not found
//   M4: viewer shows "every X s" for condition-based entry → "every" in entry text

import React from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

// ── Module mocks ──────────────────────────────────────────────────────────────

vi.mock('../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.invalid/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://api.example.invalid/' }),
}));

vi.mock('../../utils/authFetch', () => ({ authFetch: vi.fn() }));

import { authFetch } from '../../utils/authFetch';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import CreateCampaignWizard from './CreateCampaignWizard';
import CampaignViewer from '../data-processing/CampaignViewer';
import { contractFeatures } from './__fixtures__/agentFeaturesFixture';

const mockFetch = vi.mocked(authFetch);

// ── Feature fixture ───────────────────────────────────────────────────────────

// contractFeatures() replaces the hand-built makeFeatures() map.

// ── Wizard mock ───────────────────────────────────────────────────────────────

function setupWizardMock(featureOverrides: Record<string, boolean> = {}, opts: { fetchMs?: number } = {}) {
  const featuresResponse = contractFeatures(
    featureOverrides as Parameters<typeof contractFeatures>[0],
    opts.fetchMs !== undefined ? { fetch: { min_trigger_interval_ms: opts.fetchMs } } : {},
  );
  mockFetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const u = String(input);
    if (
      init?.method === 'POST' &&
      u.includes('/campaigns') &&
      !u.includes('assign') &&
      !u.includes('validate')
    ) {
      const body = JSON.parse(init.body as string);
      (globalThis as Record<string, unknown>).__lastPost = body;
      return { ok: true, status: 200, json: async () => ({ campaignName: body.campaignName }) } as Response;
    }
    if (u.includes('agent-features')) {
      return { ok: true, status: 200, json: async () => featuresResponse } as Response;
    }
    if (u.includes('signal-catalog')) {
      return {
        ok: true, status: 200,
        json: async () => ({
          signals: [
            { signal_id: 7, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'kph', vss_path: 'Vehicle.Speed' },
          ],
        }),
      } as Response;
    }
    if (u.includes('validate') && init?.method === 'POST') {
      return { ok: true, status: 200, json: async () => ({ tree: null, partitions: [] }) } as Response;
    }
    return {
      ok: true, status: 200,
      json: async () => ({
        decoderManifests: [{ decoderManifestName: 'dm1' }],
        manifests: [{ decoderManifestName: 'dm1' }],
        vehicles: [],
        events: [],
      }),
    } as Response;
  });
}

// ── Viewer mock ───────────────────────────────────────────────────────────────

function setupViewerMock(signalsToFetch?: object[], featureOverrides: Record<string, boolean> = {}) {
  const featuresResponse = contractFeatures(featureOverrides as Parameters<typeof contractFeatures>[0]);
  const cs: Record<string, unknown> = { type: 'TIME_BASED', periodMs: 10000 };
  mockFetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const u = String(input);
    if (init?.method === 'PUT') {
      const body = JSON.parse(init.body as string);
      (globalThis as Record<string, unknown>).__lastPut = body;
      return {
        ok: true, status: 200,
        json: async () => ({
          campaignId: 'test-campaign', updatedRows: ['test-campaign'],
          previouslyDrifted: [], vanished: [], undecodableSignals: [], duplicateSignals: [],
        }),
      } as Response;
    }
    if (u.includes('agent-features')) {
      return { ok: true, status: 200, json: async () => featuresResponse } as Response;
    }
    if (u.includes('signal-catalog')) {
      return { ok: true, status: 200, json: async () => ({ signals: [] }) } as Response;
    }
    if (u.includes('decoder-manifests')) {
      return { ok: true, status: 200, json: async () => ({ decoderManifests: [] }) } as Response;
    }
    if (u.includes('validate') && init?.method === 'POST') {
      return { ok: true, status: 200, json: async () => ({ tree: null, partitions: [] }) } as Response;
    }
    if (u.includes('assign') && init?.method === 'POST') {
      return { ok: true, status: 200, json: async () => ({}) } as Response;
    }
    if (u.includes('/campaigns')) {
      const campaign: Record<string, unknown> = {
        campaignId: 'test-campaign', campaignName: 'test-campaign',
        status: 'RUNNING', targetArn: 'template', decoderManifestId: 'dm1',
        description: 'Test campaign', collectionScheme: cs, signalsToCollect: [7],
      };
      if (signalsToFetch) campaign.signalsToFetch = signalsToFetch;
      return {
        ok: true, status: 200,
        json: async () => ({ campaigns: [campaign] }),
      } as Response;
    }
    return { ok: true, status: 200, json: async () => ({}) } as Response;
  });
}

// ── Helpers ───────────────────────────────────────────────────────────────────

afterEach(() => {
  cleanup();
  mockFetch.mockReset();
  delete (globalThis as Record<string, unknown>).__lastPost;
  delete (globalThis as Record<string, unknown>).__lastPut;
});

async function renderWizardAndSettle(featureOverrides: Record<string, boolean> = {}, opts: { fetchMs?: number } = {}) {
  setupWizardMock(featureOverrides, opts);
  render(<CreateCampaignWizard visible={true} onDismiss={vi.fn()} onCreated={vi.fn()} />);
  await act(async () => { await new Promise(r => setTimeout(r, 60)); });
}

/** Navigate wizard: fill name, switch TIME_BASED, click Add fetch query for ECU2, submit. */
async function submitWithFetchEntry(campaignName = 'test-cam', featureOverrides = {}) {
  await renderWizardAndSettle({ uds_dtc_fetch: true, ...featureOverrides });
  const wrapper = createWrapper(document.body);

  // Fill campaign name
  const nameInput = wrapper.findAllInputs().find(i =>
    i.findNativeInput().getElement().placeholder?.includes('cms-safety'),
  );
  expect(nameInput, 'name input not found').toBeTruthy();
  await act(async () => { nameInput!.setInputValue(campaignName); });

  // Switch to TIME_BASED to avoid condition-based campaign validation
  const schemeSelect = wrapper.findAllSelects().find(s =>
    s.findTrigger().getElement().textContent?.includes('Condition-based'),
  );
  if (schemeSelect) {
    await act(async () => { schemeSelect.openDropdown(); });
    await act(async () => { schemeSelect.selectOption(2); }); // TIME_BASED
  }

  // Find ECU Select (trigger shows "ECU1") and select ECU2
  const ecuSelect = wrapper.findAllSelects().find(s =>
    s.findTrigger().getElement().textContent?.trim() === 'ECU1',
  );
  expect(ecuSelect, 'ECU Select not found').toBeTruthy();
  await act(async () => { ecuSelect!.openDropdown(); });
  await act(async () => { ecuSelect!.selectOption(2); }); // ECU2 → signalId 902

  // Click "Add fetch query"
  const addBtn = wrapper.findAllButtons().find(b =>
    b.getElement().textContent?.includes('Add fetch query'),
  );
  expect(addBtn, 'Add fetch query button not found').toBeTruthy();
  await act(async () => { addBtn!.click(); });

  // Navigate wizard to submit (Next → Next → Create campaign)
  const next1 = wrapper.findAllButtons().find(b => b.getElement().textContent?.trim() === 'Next');
  expect(next1).toBeTruthy();
  await act(async () => { next1!.click(); });
  await act(async () => { await new Promise(r => setTimeout(r, 10)); });

  const next2 = wrapper.findAllButtons().find(b => b.getElement().textContent?.trim() === 'Next');
  if (next2) await act(async () => { next2.click(); });
  await act(async () => { await new Promise(r => setTimeout(r, 10)); });

  const submitBtn = wrapper.findAllButtons().find(b =>
    b.getElement().textContent?.includes('Create campaign'),
  );
  expect(submitBtn, 'Create campaign button not found').toBeTruthy();
  await act(async () => { submitBtn!.click(); });

  await waitFor(() => {
    expect((globalThis as Record<string, unknown>).__lastPost).toBeDefined();
  }, { timeout: 2000 });
}

// ── MUST 1: fetched signal added to signalsToCollect ─────────────────────────

describe('MUST 1 — fetched signal added to signalsToCollect (spec §D5 F6)', () => {
  it('adds DTC_INFO signal (902) to signalsToCollect when ECU2 fetch entry added', async () => {
    await submitWithFetchEntry();
    const posted = (globalThis as Record<string, unknown>).__lastPost as Record<string, unknown>;
    // M1: if the merge is removed, 902 is absent → this assertion fails
    expect((posted.signalsToCollect as number[])).toContain(902);
  });

  it('signalsToFetch entry has correct shape (signalId=902, params=[2,2,-1])', async () => {
    await submitWithFetchEntry();
    const posted = (globalThis as Record<string, unknown>).__lastPost as Record<string, unknown>;
    const fetches = posted.signalsToFetch as Array<Record<string, unknown>>;
    expect(fetches).toBeDefined();
    expect(fetches.length).toBeGreaterThan(0);
    expect(fetches[0].signalId).toBe(902);
    expect(fetches[0].functionName).toBe('DTC_QUERY');
    expect((fetches[0].params as number[])[0]).toBe(2); // ECU target
  });
});

// ── MUST 2: condition option only shown when condition_based_fetch is on ──────

describe('MUST 2 — condition timing option hidden when condition_based_fetch is off', () => {
  it('does NOT offer "When this condition holds" in timing Select when condition_based_fetch is off', async () => {
    await renderWizardAndSettle({ uds_dtc_fetch: true, condition_based_fetch: false });
    const wrapper = createWrapper(document.body);

    // Open the timing Select (trigger shows "Every N s")
    const timingSelect = wrapper.findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.trim() === 'Every N s',
    );
    expect(timingSelect, 'timing Select not found — uds_dtc_fetch must be on').toBeTruthy();
    await act(async () => { timingSelect!.openDropdown(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });

    // M2: if the gate is removed, "When this condition holds" appears → assertion fails
    expect(screen.queryByText('When this condition holds')).toBeNull();

    timingSelect!.closeDropdown();
  });

  it('DOES offer "When this condition holds" when condition_based_fetch is on', async () => {
    await renderWizardAndSettle({ uds_dtc_fetch: true, condition_based_fetch: true });
    const wrapper = createWrapper(document.body);

    const timingSelect = wrapper.findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.trim() === 'Every N s',
    );
    expect(timingSelect).toBeTruthy();
    await act(async () => { timingSelect!.openDropdown(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });

    expect(screen.queryByText('When this condition holds')).not.toBeNull();

    timingSelect!.closeDropdown();
  });

  it('Read DTCs section is NOT rendered when uds_dtc_fetch is off', async () => {
    await renderWizardAndSettle({ uds_dtc_fetch: false });
    expect(screen.queryByText('Add fetch query')).toBeNull();
  });
});

// ── MUST 3: Always trigger shows interval warning ─────────────────────────────

describe('MUST 3 — Always trigger mode shows interval warning', () => {
  it('shows "fetch-always-warning" with 5 s interval when trigger mode is ALWAYS', async () => {
    // W4 (mutant M8 guard): set min_trigger_interval_ms=7000 so the test can't pass with a hardcoded 5000.
    await renderWizardAndSettle({ uds_dtc_fetch: true, condition_based_fetch: true }, { fetchMs: 7000 });
    const wrapper = createWrapper(document.body);

    // Switch scheme to TIME_BASED to avoid campaign condition-trigger Select conflict
    const schemeSelect = wrapper.findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.includes('Condition-based'),
    );
    if (schemeSelect) {
      await act(async () => { schemeSelect.openDropdown(); });
      await act(async () => { schemeSelect.selectOption(2); });
      await act(async () => { await new Promise(r => setTimeout(r, 10)); });
    }

    // Switch timing from "Every N s" to "When this condition holds"
    const timingSelect = createWrapper(document.body).findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.trim() === 'Every N s',
    );
    expect(timingSelect, 'timing Select not found').toBeTruthy();
    await act(async () => { timingSelect!.openDropdown(); });
    await act(async () => { timingSelect!.selectOption(2); }); // "When this condition holds"
    await act(async () => { await new Promise(r => setTimeout(r, 20)); });

    // Now find the fetch trigger mode Select (shows "Rising edge") and switch to "Always"
    const trigModeSelect = createWrapper(document.body).findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.trim() === 'Rising edge',
    );
    expect(trigModeSelect, 'fetch trigger mode Select not found').toBeTruthy();
    await act(async () => { trigModeSelect!.openDropdown(); });
    await act(async () => { trigModeSelect!.selectOption(2); }); // "Always"
    await act(async () => { await new Promise(r => setTimeout(r, 20)); });

    // M3: if the warning Alert is removed, this assertion fails
    const warning = screen.queryByTestId('fetch-always-warning');
    expect(warning).not.toBeNull();
    // fetchMs=7000 → 7 s; hardcoded 5000 would show "5 s" and this test would fail (mutant M8)
    expect(warning!.textContent).toContain('7 s');
  });

  it('does NOT show fetch-always-warning when trigger mode is RISING_EDGE', async () => {
    await renderWizardAndSettle({ uds_dtc_fetch: true, condition_based_fetch: true });
    const wrapper = createWrapper(document.body);

    const schemeSelect = wrapper.findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.includes('Condition-based'),
    );
    if (schemeSelect) {
      await act(async () => { schemeSelect.openDropdown(); });
      await act(async () => { schemeSelect.selectOption(2); });
      await act(async () => { await new Promise(r => setTimeout(r, 10)); });
    }

    const timingSelect = createWrapper(document.body).findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.trim() === 'Every N s',
    );
    expect(timingSelect).toBeTruthy();
    await act(async () => { timingSelect!.openDropdown(); });
    await act(async () => { timingSelect!.selectOption(2); });
    await act(async () => { await new Promise(r => setTimeout(r, 20)); });

    // Trigger mode defaults to Rising edge — no warning
    expect(screen.queryByTestId('fetch-always-warning')).toBeNull();
  });
});

// ── MUST 4: viewer shows condition text, not frequency, for condition-based entry ─────────────

describe('MUST 4 — viewer shows condition text (not frequency) for condition-based fetch entry', () => {
  it('shows "when signal(66) > 5 (rising edge)" and no "every" for a condition-based entry', async () => {
    const signalsToFetch = [
      {
        signalId: 903,
        functionName: 'DTC_QUERY',
        params: [3, 2, -1],
        conditionBased: { conditionExpression: 'signal(66) > 5', triggerMode: 'RISING_EDGE' },
      },
    ];
    setupViewerMock(signalsToFetch);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText('test-campaign'), { timeout: 2000 });

    // Open the detail modal
    act(() => { screen.getByText('test-campaign').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'), { timeout: 2000 });

    // Check the DTC query entry in the detail view
    const entry = screen.getByTestId('fetch-entry-0');
    // M4: if formatFetchEntry shows "every X s" for condition-based, this assertion fails
    expect(entry.textContent).toContain('when signal(66) > 5');
    expect(entry.textContent).toContain('rising edge');
    // Mutation guard: condition-based must NOT show a frequency
    expect(entry.textContent).not.toContain('every');
  });

  it('shows "every 30 s" for a time-based entry', async () => {
    const signalsToFetch = [
      {
        signalId: 902,
        functionName: 'DTC_QUERY',
        params: [2, 2, -1],
        executionFrequencyMs: 30000,
      },
    ];
    setupViewerMock(signalsToFetch);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText('test-campaign'), { timeout: 2000 });

    act(() => { screen.getByText('test-campaign').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'), { timeout: 2000 });

    const entry = screen.getByTestId('fetch-entry-0');
    expect(entry.textContent).toContain('every 30 s');
    expect(entry.textContent).not.toContain('when');
  });

  it('shows "Includes active DTCs" when diagnosticsMode is SEND_ACTIVE_DTCS', async () => {
    setupViewerMock(undefined, {});
    // Override the campaign to include diagnosticsMode
    mockFetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const u = String(input);
      if (u.includes('/campaigns') && !init?.method) {
        return {
          ok: true, status: 200,
          json: async () => ({
            campaigns: [{
              campaignId: 'test-campaign', campaignName: 'test-campaign',
              status: 'RUNNING', targetArn: 'template', decoderManifestId: 'dm1',
              description: 'Test', signalsToCollect: [],
              collectionScheme: { type: 'TIME_BASED', periodMs: 10000, diagnosticsMode: 'SEND_ACTIVE_DTCS' },
            }],
          }),
        } as Response;
      }
      return { ok: true, status: 200, json: async () => ({}) } as Response;
    });
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText('test-campaign'), { timeout: 2000 });

    act(() => { screen.getByText('test-campaign').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'), { timeout: 2000 });

    expect(screen.queryByText('Includes active DTCs')).not.toBeNull();
  });
});

// ── W4: condition-based fetch entry — POST body asserts conditionExpression and triggerMode ──

describe('W4 — condition-based fetch entry in POST body (mutant M7)', () => {
  /** Navigate wizard to submit with a condition-based Read DTCs entry. */
  async function submitWithConditionFetchEntry(campaignName = 'test-cond-cam') {
    await renderWizardAndSettle({ uds_dtc_fetch: true, condition_based_fetch: true });
    const wrapper = createWrapper(document.body);

    // Fill campaign name
    const nameInput = wrapper.findAllInputs().find(i =>
      i.findNativeInput().getElement().placeholder?.includes('cms-safety'),
    );
    expect(nameInput, 'name input not found').toBeTruthy();
    await act(async () => { nameInput!.setInputValue(campaignName); });

    // Switch to TIME_BASED to avoid campaign condition-expression validation
    const schemeSelect = wrapper.findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.includes('Condition-based'),
    );
    if (schemeSelect) {
      await act(async () => { schemeSelect.openDropdown(); });
      await act(async () => { schemeSelect.selectOption(2); });
      await act(async () => { await new Promise(r => setTimeout(r, 10)); });
    }

    // Switch fetch timing to "When this condition holds"
    const timingSelect = createWrapper(document.body).findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.trim() === 'Every N s',
    );
    expect(timingSelect, 'timing Select not found').toBeTruthy();
    await act(async () => { timingSelect!.openDropdown(); });
    await act(async () => { timingSelect!.selectOption(2); }); // condition
    await act(async () => { await new Promise(r => setTimeout(r, 20)); });

    // Enter a condition expression - wait for ConditionExpressionEditor to render, then set value
    // Note: findAllTextareas()[0] is the description field; [-1] is the fetch condition editor
    await waitFor(() => {
      expect(createWrapper(document.body).findAllTextareas().length).toBeGreaterThan(1);
    }, { timeout: 1000 });
    const condAreas = createWrapper(document.body).findAllTextareas();
    await act(async () => { condAreas[condAreas.length - 1].setTextareaValue('signal(7) > 50'); });
    await act(async () => { await new Promise(r => setTimeout(r, 20)); });

    // Trigger mode defaults to RISING_EDGE — leave as is

    // Click "Add fetch query"
    const addBtn = createWrapper(document.body).findAllButtons().find(b =>
      b.getElement().textContent?.includes('Add fetch query'),
    );
    expect(addBtn, 'Add fetch query button not found').toBeTruthy();
    await act(async () => { addBtn!.click(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });

    // Navigate wizard to submit (Next → Next → Create campaign)
    const next1 = createWrapper(document.body).findAllButtons().find(b => b.getElement().textContent?.trim() === 'Next');
    expect(next1).toBeTruthy();
    await act(async () => { next1!.click(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });

    const next2 = createWrapper(document.body).findAllButtons().find(b => b.getElement().textContent?.trim() === 'Next');
    if (next2) await act(async () => { next2.click(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });

    const submitBtn = createWrapper(document.body).findAllButtons().find(b =>
      b.getElement().textContent?.includes('Create campaign'),
    );
    expect(submitBtn, 'Create campaign button not found').toBeTruthy();
    await act(async () => { submitBtn!.click(); });

    await waitFor(() => {
      expect((globalThis as Record<string, unknown>).__lastPost).toBeDefined();
    }, { timeout: 2000 });
  }

  it('POST body signalsToFetch entry has conditionExpression and triggerMode (mutant M7)', async () => {
    await submitWithConditionFetchEntry();
    const posted = (globalThis as Record<string, unknown>).__lastPost as Record<string, unknown>;
    const fetches = posted.signalsToFetch as Array<Record<string, unknown>>;
    expect(fetches, 'signalsToFetch missing').toBeDefined();
    expect(fetches.length).toBeGreaterThan(0);
    // M7: if conditionExpression is sent as '' or omitted, this assertion fails
    const cb = fetches[0].conditionBased as Record<string, unknown>;
    expect(cb, 'conditionBased missing').toBeDefined();
    expect(cb.conditionExpression).toBe('signal(7) > 50');
    expect(cb.triggerMode).toBe('RISING_EDGE');
  });

  it('condition-based entry has no executionFrequencyMs', async () => {
    await submitWithConditionFetchEntry();
    const posted = (globalThis as Record<string, unknown>).__lastPost as Record<string, unknown>;
    const fetches = posted.signalsToFetch as Array<Record<string, unknown>>;
    expect(fetches[0].executionFrequencyMs).toBeUndefined();
  });

  // Mutant: triggerMode: 'RISING_EDGE' hardcoded in the wizard entry builder.
  // The existing test posts the default and expects RISING_EDGE, so a hardcoded value passes it.
  // This test selects ALWAYS and expects ALWAYS in the POST body, catching the mutant.
  it('POST body signalsToFetch entry has triggerMode ALWAYS when ALWAYS is selected', async () => {
    await renderWizardAndSettle({ uds_dtc_fetch: true, condition_based_fetch: true });
    const wrapper = createWrapper(document.body);

    const nameInput = wrapper.findAllInputs().find(i =>
      i.findNativeInput().getElement().placeholder?.includes('cms-safety'),
    );
    expect(nameInput, 'name input not found').toBeTruthy();
    await act(async () => { nameInput!.setInputValue('test-always-cam'); });

    // Switch to TIME_BASED to avoid campaign condition-expression validation conflict
    const schemeSelect = wrapper.findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.includes('Condition-based'),
    );
    if (schemeSelect) {
      await act(async () => { schemeSelect.openDropdown(); });
      await act(async () => { schemeSelect.selectOption(2); });
      await act(async () => { await new Promise(r => setTimeout(r, 10)); });
    }

    // Switch fetch timing to "When this condition holds"
    const timingSelect = createWrapper(document.body).findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.trim() === 'Every N s',
    );
    expect(timingSelect, 'timing Select not found').toBeTruthy();
    await act(async () => { timingSelect!.openDropdown(); });
    await act(async () => { timingSelect!.selectOption(2); }); // condition
    await act(async () => { await new Promise(r => setTimeout(r, 20)); });

    // Enter a condition expression
    await waitFor(() => {
      expect(createWrapper(document.body).findAllTextareas().length).toBeGreaterThan(1);
    }, { timeout: 1000 });
    const condAreas = createWrapper(document.body).findAllTextareas();
    await act(async () => { condAreas[condAreas.length - 1].setTextareaValue('signal(7) > 10'); });
    await act(async () => { await new Promise(r => setTimeout(r, 20)); });

    // Switch trigger mode to "Always"
    const trigModeSelect = createWrapper(document.body).findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.trim() === 'Rising edge',
    );
    expect(trigModeSelect, 'trigger mode Select not found').toBeTruthy();
    await act(async () => { trigModeSelect!.openDropdown(); });
    await act(async () => { trigModeSelect!.selectOption(2); }); // Always
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });

    // Add fetch query
    const addBtn = createWrapper(document.body).findAllButtons().find(b =>
      b.getElement().textContent?.includes('Add fetch query'),
    );
    expect(addBtn, 'Add fetch query button not found').toBeTruthy();
    await act(async () => { addBtn!.click(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });

    // Navigate wizard to submit
    const next1 = createWrapper(document.body).findAllButtons().find(b => b.getElement().textContent?.trim() === 'Next');
    expect(next1).toBeTruthy();
    await act(async () => { next1!.click(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });

    const next2 = createWrapper(document.body).findAllButtons().find(b => b.getElement().textContent?.trim() === 'Next');
    if (next2) await act(async () => { next2.click(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });

    const submitBtn = createWrapper(document.body).findAllButtons().find(b =>
      b.getElement().textContent?.includes('Create campaign'),
    );
    expect(submitBtn, 'Create campaign button not found').toBeTruthy();
    await act(async () => { submitBtn!.click(); });

    await waitFor(() => {
      expect((globalThis as Record<string, unknown>).__lastPost).toBeDefined();
    }, { timeout: 2000 });

    const posted = (globalThis as Record<string, unknown>).__lastPost as Record<string, unknown>;
    const fetches = posted.signalsToFetch as Array<Record<string, unknown>>;
    expect(fetches, 'signalsToFetch missing').toBeDefined();
    expect(fetches.length).toBeGreaterThan(0);
    // Exact entry equality for the condition-based shape:
    expect(fetches[0]).toEqual({
      signalId: 901,
      functionName: 'DTC_QUERY',
      params: [1, 2, -1],
      conditionBased: {
        conditionExpression: 'signal(7) > 10',
        triggerMode: 'ALWAYS',
      },
    });
  });
});
