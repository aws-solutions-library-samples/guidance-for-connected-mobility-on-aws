// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Wizard-level guard for event-capture options (spec 2026-12-02 §D4, T7.2a-1).
//
// Two cases:
//   1. post-trigger 5 s + store-while-offline → collectionScheme has
//      postTriggerCollectionDuration:5000, spoolingMode:'TO_DISK', no compression key
//   2. section untouched → none of the three keys

import React from 'react';
import { act, render, waitFor } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

import { authFetch } from '../../utils/authFetch';
import CreateCampaignWizard from './CreateCampaignWizard';

const mockAuthFetch = vi.mocked(authFetch);
const ok = (body: unknown) => ({ ok: true, status: 200, json: async () => body }) as Response;

const signalCatalog = [
  { signal_id: 7, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h', vss_path: 'Vehicle.Speed' },
];

const agentFeatures = {
  features: {},
  bufferAboveOne: false,
  storeAndForward: {},
  reasons: { bufferAboveOne: 'Buffers above 1 require store-and-forward (2b)' },
};

beforeEach(() => {
  mockAuthFetch.mockReset();
  mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
    const url = String(u);
    if (url.includes('signal-catalog')) return ok({ signals: signalCatalog });
    if (url.includes('decoder-manifests')) return ok({ decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
    if (url.includes('event-catalog')) return ok({ events: [] });
    if (url.includes('campaigns/agent-features')) return ok(agentFeatures);
    if (url.includes('campaigns/assign')) return ok({ rejected: [] });
    // POST campaigns (not assign, not agent-features)
    if (url.includes('campaigns') && (init as RequestInit)?.method === 'POST') {
      return ok({ campaignName: 'test-cam' });
    }
    return ok({});
  });
});

const catalogLoaded = () =>
  waitFor(() =>
    expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('signal-catalog'))).toBe(true),
  );

function clickPrimary(times: number) {
  const wizard = createWrapper(document.body).findWizard()!;
  for (let i = 0; i < times; i++) {
    act(() => { wizard.findPrimaryButton().click(); });
  }
}

const posts = () =>
  mockAuthFetch.mock.calls.filter(([, init]) => (init as RequestInit)?.method === 'POST');

/** Select the first signal in the ConditionBuilder to satisfy the condition check. */
function selectBuilderSignal() {
  const wrapper = createWrapper(document.body);
  const signalSelect = wrapper.findAllSelects().find(
    (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select signal'),
  )!;
  act(() => { signalSelect.openDropdown(); });
  act(() => { signalSelect.selectOption(1); }); // VehicleSpeed (signal_id=7)
}

describe('CreateCampaignWizard event-capture integration', () => {
  it('case 1: post-trigger 5s + store-while-offline → correct collectionScheme keys', async () => {
    render(
      <CreateCampaignWizard
        visible={true}
        onDismiss={() => {}}
        onCreated={() => {}}
        lockedVehicle="VIN-1"
      />,
    );

    await catalogLoaded();

    // Fill campaign name
    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Select a valid signal in the condition builder
    selectBuilderSignal();

    // Set post-trigger to 5 seconds (the input has placeholder "0–600")
    const postTriggerInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === '0–600',
    )!;
    expect(postTriggerInput, 'post-trigger input not found').toBeTruthy();
    act(() => { postTriggerInput.setInputValue('5'); });

    // Toggle store-while-offline on
    const storeToggle = createWrapper(document.body).findAllToggles().find(
      (t) => t.getElement().textContent?.includes('Store while offline'),
    )!;
    expect(storeToggle, 'store-while-offline toggle not found').toBeTruthy();
    act(() => { storeToggle.findNativeInput().click(); });

    // Submit (3 steps with lockedVehicle: Configure → Signals → Review → submit)
    clickPrimary(5);

    await waitFor(() => expect(posts().length).toBeGreaterThan(0), { timeout: 5000 });

    const campaignPost = posts().find(
      ([u]) =>
        String(u).includes('campaigns') &&
        !String(u).includes('assign') &&
        !String(u).includes('agent-features') &&
        !String(u).includes('validate'),
    )!;
    expect(campaignPost, 'POST to campaigns not found').toBeTruthy();

    const body = JSON.parse((campaignPost[1] as RequestInit).body as string);
    expect(body.collectionScheme.postTriggerCollectionDuration).toBe(5000);
    expect(body.collectionScheme.spoolingMode).toBe('TO_DISK');
    expect(body.collectionScheme).not.toHaveProperty('compression');
  });

  it('case 2: untouched event-capture section → none of the three keys in collectionScheme', async () => {
    render(
      <CreateCampaignWizard
        visible={true}
        onDismiss={() => {}}
        onCreated={() => {}}
        lockedVehicle="VIN-1"
      />,
    );

    await catalogLoaded();

    // Fill campaign name
    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Select a valid signal in the condition builder (no event-capture interaction)
    selectBuilderSignal();

    // Submit without touching event-capture
    clickPrimary(5);

    await waitFor(() => expect(posts().length).toBeGreaterThan(0), { timeout: 5000 });

    const campaignPost = posts().find(
      ([u]) =>
        String(u).includes('campaigns') &&
        !String(u).includes('assign') &&
        !String(u).includes('agent-features') &&
        !String(u).includes('validate'),
    )!;
    expect(campaignPost, 'POST to campaigns not found').toBeTruthy();

    const body = JSON.parse((campaignPost[1] as RequestInit).body as string);
    // W3: exact key set — catches U5 (priority/diagnosticsMode added) and U5b (empty signalOptions added)
    expect(Object.keys(body.collectionScheme).sort()).toEqual(
      ['conditionExpression', 'minimumIntervalMs', 'triggerMode', 'type'],
    );
  });

  it('case 3: untouched TIME_BASED section → exact key set [periodMs, type]', async () => {
    render(
      <CreateCampaignWizard
        visible={true}
        onDismiss={() => {}}
        onCreated={() => {}}
        lockedVehicle="VIN-1"
      />,
    );

    await catalogLoaded();

    // Fill campaign name
    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Switch to TIME_BASED
    const schemeSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Condition-based'),
    )!;
    expect(schemeSelect, 'scheme type select not found').toBeTruthy();
    act(() => { schemeSelect.openDropdown(); });
    act(() => { schemeSelect.selectOption(2); }); // TIME_BASED

    // Submit without touching anything else
    clickPrimary(5);

    await waitFor(() => expect(posts().length).toBeGreaterThan(0), { timeout: 5000 });

    const campaignPost = posts().find(
      ([u]) =>
        String(u).includes('campaigns') &&
        !String(u).includes('assign') &&
        !String(u).includes('agent-features') &&
        !String(u).includes('validate'),
    )!;
    expect(campaignPost, 'POST to campaigns not found').toBeTruthy();
    const body = JSON.parse((campaignPost[1] as RequestInit).body as string);
    // W3: exact key set — catches U5 (priority/diagnosticsMode added)
    expect(Object.keys(body.collectionScheme).sort()).toEqual(['periodMs', 'type']);
  });
});
