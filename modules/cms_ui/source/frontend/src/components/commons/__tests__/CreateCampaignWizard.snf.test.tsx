// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * CreateCampaignWizard.snf.test.tsx — wizard-level tests for the store-and-forward section
 * (spec 2026-12-02 §D11, T7.2a-2).
 *
 * Mutations caught:
 *   test_disabled_section_adds_no_keys (wizard variant):
 *     Mutant: write `dataPartitions: []` when disabled
 *       → feature-off submit test fails (key would be present but empty).
 *
 * Tests:
 *   1. feature off  → S&F toggle is disabled; submit (TIME_BASED) → no `dataPartitions` in POST
 *   2. feature on   → S&F toggle is enabled; enabling + adding a partition + expression
 *                     → submit sends `collectionScheme.dataPartitions` with upload expression
 */

import React from 'react';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// ---------------------------------------------------------------------------
// Module mocks (before component import)
// ---------------------------------------------------------------------------

vi.mock('../../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.invalid/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://api.example.invalid/' }),
}));

vi.mock('../../../utils/authFetch', () => ({
  authFetch: vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST' && url.includes('/campaigns') && !url.includes('assign') && !url.includes('validate')) {
      const body = JSON.parse(init.body as string);
      (globalThis as any).__lastCampaignPost = body;
      return { ok: true, status: 200, json: async () => ({ campaignName: body.campaignName }) };
    }
    if (url.includes('agent-features')) {
      return {
        ok: true,
        status: 200,
        json: async () => (globalThis as any).__mockAgentFeatures ?? {
          features: { store_and_forward: true },
          bufferAboveOne: true,
          storeAndForward: { maxPartitionBytes: 100 * 2 ** 20 },
          reasons: {},
        },
      };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        signals: [
          { signal_id: 7, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'kph', vss_path: 'Vehicle.Speed' },
        ],
        decoderManifests: [{ decoderManifestName: 'dm1' }],
        manifests: [{ decoderManifestName: 'dm1' }],
        events: [],
        vehicles: [],
      }),
    };
  }),
}));

afterEach(() => {
  cleanup();
  delete (globalThis as any).__lastCampaignPost;
  delete (globalThis as any).__mockAgentFeatures;
});

import CreateCampaignWizard from '../CreateCampaignWizard';
import createWrapper from '@cloudscape-design/components/test-utils/dom';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function renderWizard() {
  render(<CreateCampaignWizard visible={true} onDismiss={vi.fn()} onCreated={vi.fn()} />);
}

/**
 * Wait for the wizard to finish loading: the mocked `decoder-manifests` answer reaches the "Vehicle models" select as
 * the option "Only cars using dm1" (spec 2c T6.1 replaced stage 1's manifest select, whose trigger showed `dm1`, with
 * this select, whose trigger shows "All models"; its options render only while the dropdown is open).
 */
async function waitForLoad() {
  const field = createWrapper(document.body).findAllFormFields()
    .find((f) => f.findLabel()?.getElement().textContent === 'Vehicle models');
  expect(field, '"Vehicle models" field not found').toBeTruthy();
  const select = field!.findControl()!.findSelect()!;
  await act(async () => { select.openDropdown(); });
  await waitFor(() => {
    const labels = select.findDropdown().findOptions().map((o) => o.getElement().textContent);
    expect(labels).toContain('Only cars using dm1');
  }, { timeout: 2000 });
  await act(async () => { select.closeDropdown(); });
  expect(select.findDropdown().findOpenDropdown()).toBeNull();
}

/** Navigate wizard to step 2 (Signals). */
async function goNext() {
  const wrapper = createWrapper(document.body);
  const btn = wrapper.findAllButtons().find(b => b.getElement().textContent?.trim() === 'Next');
  expect(btn, 'Next button not found').toBeTruthy();
  await act(async () => { btn!.click(); });
}

/** Click Submit button. */
async function clickSubmit() {
  const wrapper = createWrapper(document.body);
  const btn = wrapper.findAllButtons().find(b =>
    b.getElement().textContent?.includes('Create campaign'),
  );
  expect(btn, 'Submit button not found').toBeTruthy();
  await act(async () => { btn!.click(); });
}

/** Switch the wizard's scheme type to TIME_BASED using the scheme Select. */
async function selectTimeBased() {
  const wrapper = createWrapper(document.body);
  // The scheme type Select shows "Condition-based" initially
  const schemeSelect = wrapper.findAllSelects().find(s =>
    s.findTrigger().getElement().textContent?.includes('Condition-based'),
  );
  expect(schemeSelect, 'Scheme type select not found').toBeTruthy();
  await act(async () => {
    schemeSelect!.openDropdown();
  });
  await act(async () => {
    schemeSelect!.selectOption(2); // option 2 = TIME_BASED
  });
}

/** Expand the S&F ExpandableSection. */
async function expandSnfSection() {
  const wrapper = createWrapper(document.body);
  const section = wrapper.findExpandableSection('[data-testid="snf-section"]');
  expect(section, 'S&F section not found').toBeTruthy();
  if (section) {
    await act(async () => { section.findExpandButton().click(); });
  }
}

/** Enable the S&F master toggle. */
async function enableSnfToggle() {
  const wrapper = createWrapper(document.body);
  const toggle = wrapper.findAllToggles().find(t =>
    t.getElement().textContent?.includes('Store on the car'),
  );
  expect(toggle, 'S&F toggle not found').toBeTruthy();
  await act(async () => { toggle!.findNativeInput().click(); });
}

/** Click "Add partition" button. */
async function clickAddPartition() {
  const wrapper = createWrapper(document.body);
  const btn = wrapper.findAllButtons().find(b =>
    b.getElement().textContent?.trim() === 'Add partition',
  );
  expect(btn, '"Add partition" button not found').toBeTruthy();
  await act(async () => { btn!.click(); });
}

// ---------------------------------------------------------------------------
// test_disabled_section_adds_no_keys (wizard variant)
// Mutant: write `dataPartitions: []` when disabled → submit with feature off, POST has the key → test fails
// ---------------------------------------------------------------------------

describe('CreateCampaignWizard snf — feature off (test_disabled_section_adds_no_keys wizard variant)', () => {
  beforeEach(() => {
    (globalThis as any).__mockAgentFeatures = {
      features: { store_and_forward: false },
      bufferAboveOne: false,
      storeAndForward: {},
      reasons: { store_and_forward: 'Store and forward not available' },
    };
  });

  it('S&F toggle is disabled', async () => {
    renderWizard();
    await waitForLoad();
    await expandSnfSection();

    const toggle = createWrapper(document.body).findAllToggles().find(t =>
      t.getElement().textContent?.includes('Store on the car'),
    );
    expect(toggle, 'S&F toggle not found').toBeTruthy();
    expect(toggle!.findNativeInput().getElement().disabled).toBe(true);
  });

  it('submit (TIME_BASED) sends no dataPartitions — mutation guard', async () => {
    // Mutation: if the wizard writes `dataPartitions: []` even when S&F is disabled, this test fails.
    renderWizard();
    await waitForLoad();

    const wrapper = createWrapper(document.body);

    // Fill campaign name
    const nameInput = wrapper.findAllInputs()[0];
    await act(async () => { nameInput.setInputValue('no-snf-campaign'); });

    // Switch to TIME_BASED
    await selectTimeBased();

    // Navigate: step 1 → 2 → 3 (review)
    await goNext();
    await goNext();
    await clickSubmit();

    // Wait for POST to be captured
    await waitFor(() => {
      expect((globalThis as any).__lastCampaignPost).toBeDefined();
    }, { timeout: 2000 });

    const posted = (globalThis as any).__lastCampaignPost;
    // dataPartitions must be ABSENT, not set to []
    expect('dataPartitions' in (posted?.collectionScheme ?? {})).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// feature on: S&F enabled + partition → submit sends dataPartitions
// ---------------------------------------------------------------------------

describe('CreateCampaignWizard snf — feature on', () => {
  it('toggle is not disabled when store_and_forward feature is on', async () => {
    // Default mock has store_and_forward: true
    renderWizard();
    await waitForLoad();
    await expandSnfSection();

    const toggle = createWrapper(document.body).findAllToggles().find(t =>
      t.getElement().textContent?.includes('Store on the car'),
    );
    expect(toggle, 'S&F toggle not found').toBeTruthy();
    expect(toggle!.findNativeInput().getElement().disabled).toBe(false);
  });

  it('submit with one partition (expression mode) sends dataPartitions', async () => {
    renderWizard();
    await waitForLoad();

    const wrapper = createWrapper(document.body);

    // Fill campaign name
    const nameInput = wrapper.findAllInputs()[0];
    await act(async () => { nameInput.setInputValue('snf-campaign'); });

    // Switch to TIME_BASED to avoid condition validation
    await selectTimeBased();

    // Expand S&F section and enable it
    await expandSnfSection();
    await enableSnfToggle();

    // Add a partition, switch its upload condition to expression mode and type one (the default builder row has no
    // signal, which snfError now refuses: architect fix on T7.2a-2).
    await clickAddPartition();
    const seg = wrapper.findAllSegmentedControls().find((c) => c.findSegmentById('expression'));
    expect(seg, 'upload condition Builder/Expression switch').toBeTruthy();
    await act(async () => { seg!.findSegmentById('expression')!.click(); });
    const areas = wrapper.findAllTextareas();
    await act(async () => { areas[areas.length - 1].setTextareaValue('signal(7) > 1'); });

    // Navigate: step 1 → 2 → 3
    await goNext();
    await goNext();
    await clickSubmit();

    // Wait for POST
    await waitFor(() => {
      expect((globalThis as any).__lastCampaignPost).toBeDefined();
    }, { timeout: 2000 });

    const posted = (globalThis as any).__lastCampaignPost;
    const dp = posted?.collectionScheme?.dataPartitions as any[] | undefined;
    expect(dp, 'dataPartitions missing from POST body').toBeTruthy();
    expect(Array.isArray(dp)).toBe(true);
    expect(dp!.length).toBeGreaterThan(0);
    expect(dp).toEqual([{
      id: 'partition_1',
      storageOptions: {
        storageLocation: 'partition_1',
        maximumSize: { unit: 'MB', value: 10 },
        minimumTimeToLive: { unit: 'DAYS', value: 7 },
      },
      uploadOptions: { expression: 'signal(7) > 1' },
    }]);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// P3-WIZ-LIVE: wizard S&F partition editor receives signalsToCollect and
// eventRef from CreateCampaignWizard after step 2 (signals chosen).
//
// Mutants:
//   - signalsToCollect dropped at CreateCampaignWizard.tsx:589 → partition
//     editor fires live-check with signalsToCollect:[] → stub returns
//     SIGNALS_EMPTY error → badge appears → test fails.
//   - eventRef dropped at :590 → stub returns CAMPAIGN_NAME_INVALID →
//     badge appears → test fails.
// ════════════════════════════════════════════════════════════════════════════

// Import the vi-mocked authFetch so we can override per test.
import { authFetch as _authFetch } from '../../../utils/authFetch';
const mockAuthFetch = vi.mocked(_authFetch);

describe('P3-WIZ-LIVE wizard S&F partition editor live-check body wiring', () => {
  afterEach(() => { mockAuthFetch.mockRestore?.(); });

  it('after choosing signals, the partition editor live-check carries non-empty signalsToCollect and eventRef (mutants: each prop dropped → badge → test fails)', async () => {
    // Override mock: record /validate bodies; use a strict stub that rejects
    // empty signalsToCollect or missing eventRef for safety campaign names.
    mockAuthFetch.mockImplementation(async (url: string | URL | Request, init?: RequestInit) => {
      const u = String(url);
      if (u.includes('/validate') && init?.method === 'POST') {
        const b = JSON.parse(String(init.body ?? '{}'));
        ((globalThis as any).__wlBodies ??= []).push(b);
        const sigs = b.signalsToCollect;
        if (!Array.isArray(sigs) || sigs.length === 0)
          return { ok: false, status: 400, json: async () => ({ ok: false, errors: [{ code: 'SIGNALS_EMPTY', message: 'signalsToCollect must be non-empty' }] }) } as Response;
        if (/^cms-safety-/.test(b.campaignName ?? '') && !b.eventRef)
          return { ok: false, status: 400, json: async () => ({ ok: false, errors: [{ code: 'CAMPAIGN_NAME_INVALID', message: 'eventRef required' }] }) } as Response;
        return { ok: true, status: 200, json: async () => ({ ok: true, errors: [], warnings: [], tree: null, partitions: [] }) } as Response;
      }
      if (u.includes('agent-features'))
        return { ok: true, status: 200, json: async () => ({ features: { store_and_forward: true }, bufferAboveOne: true, storeAndForward: { maxPartitionBytes: 100 * 2 ** 20 }, reasons: {} }) } as Response;
      return { ok: true, status: 200, json: async () => ({
        signals: [{ signal_id: 7, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'kph', vss_path: 'Vehicle.Speed' }],
        decoderManifests: [{ decoderManifestName: 'dm1' }],
        manifests: [{ decoderManifestName: 'dm1' }],
        events: [{ event_id: 'evt-1', category: 'safety', description: 'Hard brake', severity: 2, signal_id: 7, threshold_operator: '>', threshold_value: 5 }],
        vehicles: [],
      }) } as Response;
    });

    render(<CreateCampaignWizard visible={true} onDismiss={vi.fn()} onCreated={vi.fn()} />);
    await waitForLoad();
    const w = createWrapper(document.body);
    // Set a safety campaign name so eventRef validation fires.
    await act(async () => { w.findAllInputs()[0].setInputValue('cms-safety-wl1'); });
    // Switch condition source to "From safety event".
    const src = w.findAllSelects().find((s) => s.findTrigger().getElement().textContent?.includes('Manual expression'))!;
    await act(async () => { src.openDropdown(); });
    await act(async () => { src.selectOption(2); });
    // Pick the safety event.
    const evFld = w.findAllFormFields().find((f) => f.findLabel()?.getElement().textContent === 'Safety event')!.findControl()!.findSelect()!;
    await act(async () => { evFld.openDropdown(); });
    await act(async () => { evFld.selectOption(1); });
    // Enable S&F and add a partition with an expression condition.
    await act(async () => { w.findExpandableSection('[data-testid="snf-section"]')!.findExpandButton().click(); });
    const toggle = w.findAllToggles().find((t) => t.getElement().textContent?.includes('Store on the car'))!;
    await act(async () => { toggle.findNativeInput().click(); });
    await act(async () => { w.findAllButtons().find((b) => b.getElement().textContent?.trim() === 'Add partition')!.click(); });
    const seg = w.findAllSegmentedControls().find((c) => c.findSegmentById('expression'))!;
    await act(async () => { seg.findSegmentById('expression')!.click(); });
    let areas = w.findAllTextareas();
    await act(async () => { areas[areas.length - 1].setTextareaValue('signal(7) > 1'); });
    await act(async () => { await new Promise((r) => setTimeout(r, 700)); });
    // Go to step 2 (Signals) and select the signal.
    await act(async () => { w.findAllButtons().find((b) => b.getElement().textContent?.trim() === 'Next')!.click(); });
    await act(async () => { screen.getByText('Select all').click(); });
    // Return to step 1 and change the expression so the editor fires another live-check.
    await act(async () => { w.findAllButtons().find((b) => b.getElement().textContent?.trim() === 'Previous')!.click(); });
    areas = w.findAllTextareas();
    await act(async () => { areas[areas.length - 1].setTextareaValue('signal(7) > 2'); });
    await act(async () => { await new Promise((r) => setTimeout(r, 700)); });
    // The partition editor must not show an error badge (SIGNALS_EMPTY or CAMPAIGN_NAME_INVALID).
    expect(screen.queryByText(/SIGNALS_EMPTY/)).toBeNull();
    expect(screen.queryByText(/CAMPAIGN_NAME_INVALID/)).toBeNull();
    // The last validate body after step 2 must carry a non-empty signalsToCollect and eventRef.
    const bodies: any[] = ((globalThis as any).__wlBodies ?? [])
      .filter((b: any) => b.collectionScheme?.conditionExpression === 'signal(7) > 2');
    expect(bodies.length).toBeGreaterThan(0);
    const last = bodies[bodies.length - 1];
    expect(Array.isArray(last.signalsToCollect) && last.signalsToCollect.length > 0).toBe(true);
    expect(last.eventRef).toBe('evt-1');

    delete (globalThis as any).__wlBodies;
  });
});
