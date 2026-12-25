// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Wizard-level guard for the trigger-names mutant (spec 2026-12-02 §D5, T7.1c).
//
// Verifies that when the alarms tab is used:
//   - conditionExpression starts with multi_rising_edge_trigger(
//   - triggerMode is ALWAYS
//   - minimumIntervalMs is 0
//   - signalsToCollect contains the MRET signal ID (324)
//
// Mutant under test: "alarm builder omits trigger-names signal" —
//   withTriggerNamesSignal returns collected unchanged →
//   signalsToCollect would not contain 324 → this test FAILS.

import React from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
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

// Catalog includes the MultiRisingEdgeTrigger signal at ID 324
const signalCatalog = [
  { signal_id: 1, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h', vss_path: 'Vehicle.Speed' },
  { signal_id: 7, signal_name: 'BatteryLevel', signal_group: 'power', unit: '%', vss_path: 'Vehicle.Battery.Level' },
  { signal_id: 324, signal_name: 'MultiRisingEdgeTrigger', signal_group: 'system', unit: '', vss_path: 'Vehicle.MultiRisingEdgeTrigger' },
];

beforeEach(() => {
  mockAuthFetch.mockReset();
  mockAuthFetch.mockImplementation(async (u: RequestInfo | URL) => {
    const url = String(u);
    if (url.includes('signal-catalog')) return ok({ signals: signalCatalog });
    if (url.includes('decoder-manifests')) return ok({ decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
    if (url.includes('event-catalog')) return ok({ events: [] });
    if (url.includes('vehicles')) return ok({ vehicles: [] });
    // agent-features: enable custom_function_examples so the alarms tab is active
    if (url.includes('agent-features')) return ok({
      features: { custom_function_examples: true },
      bufferAboveOne: false,
      storeAndForward: {},
      reasons: {},
    });
    // POST campaigns → success
    if (url.includes('campaigns') && !url.includes('assign') && !url.includes('validate')) {
      return ok({ campaignName: 'test-cam' });
    }
    if (url.includes('campaigns/assign')) {
      return ok({ rejected: [] });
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

describe('CreateCampaignWizard alarms tab integration', () => {
  it('alarms tab submit: multi_rising_edge_trigger, ALWAYS, 0ms, signalsToCollect has 324', async () => {
    render(
      <CreateCampaignWizard
        visible={true}
        onDismiss={() => {}}
        onCreated={() => {}}
        lockedVehicle="VIN-1"
      />,
    );

    // Wait for catalog and manifest to load
    await catalogLoaded();
    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('decoder-manifests'))).toBe(true),
    );

    const wrapper = createWrapper(document.body);

    // Type campaign name
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Switch to "Any of these alarms rises" (alarms) tab
    await waitFor(() => {
      expect(screen.queryByText('Any of these alarms rises')).toBeInTheDocument();
    });
    act(() => { screen.getByText('Any of these alarms rises').click(); });

    // Wait for the alarms tab content to appear
    await waitFor(() => {
      expect(screen.queryByText('Add alarm')).toBeInTheDocument();
    });

    // Set alarm name on the first row (placeholder is 'myAlarm')
    const alarmNameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'myAlarm',
    )!;
    act(() => { alarmNameInput.setInputValue('lowBattery'); });

    // Select a signal for the first alarm — find the Select whose trigger shows "Select signal"
    const signalSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select signal'),
    )!;
    expect(signalSelect, 'signal select not found').toBeTruthy();

    act(() => { signalSelect.openDropdown(); });
    act(() => { signalSelect.selectOption(1); }); // VehicleSpeed (signal_id=1)

    // Add a second alarm to verify multi_rising_edge_trigger has two entries
    act(() => { screen.getByText('Add alarm').click(); });

    await waitFor(() => {
      const inputs = wrapper.findAllInputs().filter(
        (i) => i.findNativeInput().getElement().placeholder === 'myAlarm',
      );
      expect(inputs.length).toBe(2);
    });

    const alarmNameInputs = wrapper.findAllInputs().filter(
      (i) => i.findNativeInput().getElement().placeholder === 'myAlarm',
    );
    act(() => { alarmNameInputs[1].setInputValue('highTemp'); });

    // Select signal for second alarm
    const signalSelects = wrapper.findAllSelects().filter(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select signal'),
    );
    if (signalSelects.length > 0) {
      act(() => { signalSelects[0].openDropdown(); });
      act(() => { signalSelects[0].selectOption(2); }); // BatteryLevel (signal_id=7)
    }

    // Submit the wizard
    clickPrimary(8);

    // Wait for a POST to campaigns
    await waitFor(() => expect(posts().length).toBeGreaterThan(0), { timeout: 5000 });

    const campaignPost = posts().find(
      ([u]) => String(u).includes('campaigns') && !String(u).includes('assign') && !String(u).includes('validate'),
    )!;
    expect(campaignPost, 'POST to campaigns not found').toBeTruthy();

    const body = JSON.parse((campaignPost[1] as RequestInit).body as string);

    // conditionExpression is exactly multi_rising_edge_trigger('lowBattery', signal(1) > 0, 'highTemp', signal(7) > 0)
    expect(body.collectionScheme.conditionExpression).toBe(
      "multi_rising_edge_trigger('lowBattery', signal(1) > 0, 'highTemp', signal(7) > 0)",
    );

    // triggerMode is ALWAYS (set automatically when alarms tab is chosen)
    expect(body.collectionScheme.triggerMode).toBe('ALWAYS');

    // minimumIntervalMs is 0 (set automatically when alarms tab is chosen)
    expect(body.collectionScheme.minimumIntervalMs).toBe(0);

    // W3: exact key set — catches U5b (empty signalOptions added per signal)
    expect(Object.keys(body.collectionScheme).sort()).toEqual(
      ['conditionExpression', 'minimumIntervalMs', 'triggerMode', 'type'],
    );

    // signalsToCollect is exactly [324] (only the MRET signal — no other signals selected in step 2)
    // sorted to make the assertion order-independent
    expect([...body.signalsToCollect].sort((a: number, b: number) => a - b)).toEqual([324]);
  });
});

// ---------------------------------------------------------------------------
// W1: alarms tab is disabled when custom_function_examples is off
// Mutant "tab always enabled": tab.disabled = false always →
//   test below finds the tab enabled → expects disabled → FAILS
// ---------------------------------------------------------------------------

describe('CreateCampaignWizard alarms tab gate (W1)', () => {
  it('alarms tab is disabled when custom_function_examples is off', async () => {
    // Override: features returned without custom_function_examples
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL) => {
      const url = String(u);
      if (url.includes('signal-catalog')) return ok({ signals: signalCatalog });
      if (url.includes('decoder-manifests')) return ok({ decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
      if (url.includes('event-catalog')) return ok({ events: [] });
      if (url.includes('vehicles')) return ok({ vehicles: [] });
      if (url.includes('agent-features')) return ok({
        features: { custom_function_examples: false },
        bufferAboveOne: false,
        storeAndForward: {},
        reasons: { custom_function_examples: 'Custom function examples are not enabled in this deployment' },
      });
      return ok({});
    });

    render(
      <CreateCampaignWizard
        visible={true}
        onDismiss={() => {}}
        onCreated={() => {}}
        lockedVehicle="VIN-1"
      />,
    );

    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('agent-features'))).toBe(true),
    );

    // The alarms tab should be present but disabled
    await waitFor(() =>
      expect(screen.queryByText('Any of these alarms rises')).toBeInTheDocument(),
    );

    // Check the tab link has aria-disabled (Cloudscape disabled tab pattern)
    const alarmsTabBtn = document.querySelector('[data-testid="alarms"]');
    expect(alarmsTabBtn, 'alarms tab button not found').toBeTruthy();
    expect(alarmsTabBtn!.getAttribute('aria-disabled')).toBe('true');

    // The reason text should be shown near the tabs
    await waitFor(() =>
      expect(screen.queryByText(/Custom function examples are not enabled in this deployment/)).toBeInTheDocument(),
    );
  });

  it('shows "Loading agent features…" for the alarms reason when features is null (pre-load)', async () => {
    // Override: agent-features never resolves — the fetch stays pending
    // This tests the loading state (features === null, featuresLoadFailed === false)
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL) => {
      const url = String(u);
      if (url.includes('signal-catalog')) return ok({ signals: signalCatalog });
      if (url.includes('decoder-manifests')) return ok({ decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
      if (url.includes('event-catalog')) return ok({ events: [] });
      if (url.includes('vehicles')) return ok({ vehicles: [] });
      if (url.includes('agent-features')) return new Promise<Response>(() => {}); // never resolves → features stays null
      return ok({});
    });

    render(
      <CreateCampaignWizard
        visible={true}
        onDismiss={() => {}}
        onCreated={() => {}}
        lockedVehicle="VIN-1"
      />,
    );

    // Don't wait for agent-features (it never resolves); wait for other resources.
    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('signal-catalog'))).toBe(true),
    );

    await waitFor(() =>
      expect(screen.queryByText('Any of these alarms rises')).toBeInTheDocument(),
    );

    // The alarms tab must be disabled (aria-disabled) — not just absent text somewhere.
    // Mutant `!== false`: null?.features?.custom_function_examples !== false = true → tab enabled → FAILS ✓
    await waitFor(() => {
      const alarmsTab = document.querySelector('[data-testid="alarms"]');
      expect(alarmsTab, 'alarms tab not found').toBeTruthy();
      expect(alarmsTab!.getAttribute('aria-disabled')).toBe('true');
    });

    // The reason must be read from the specific alarms reason element.
    await waitFor(() => {
      const reasonEl = document.querySelector('[data-testid="alarms-tab-disabled-reason"]');
      expect(reasonEl, 'alarms-tab-disabled-reason element not found').toBeTruthy();
      expect(reasonEl!.textContent).toMatch(/Loading agent features/);
    });
  });

  it('403 agent-features response: alarms tab is disabled with "Couldn\'t read" reason', async () => {
    // Override: agent-features returns 403 (non-OK)
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL) => {
      const url = String(u);
      if (url.includes('signal-catalog')) return ok({ signals: signalCatalog });
      if (url.includes('decoder-manifests')) return ok({ decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
      if (url.includes('event-catalog')) return ok({ events: [] });
      if (url.includes('vehicles')) return ok({ vehicles: [] });
      if (url.includes('agent-features')) return { ok: false, status: 403, json: async () => ({ error: 'Forbidden' }) } as Response;
      return ok({});
    });

    render(
      <CreateCampaignWizard
        visible={true}
        onDismiss={() => {}}
        onCreated={() => {}}
        lockedVehicle="VIN-1"
      />,
    );

    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('agent-features'))).toBe(true),
    );

    await waitFor(() =>
      expect(screen.queryByText('Any of these alarms rises')).toBeInTheDocument(),
    );

    // Alarms tab must be disabled.
    // Mutant `!== false`: null?.features?.custom_function_examples !== false = true → tab enabled → FAILS ✓
    await waitFor(() => {
      const alarmsTab = document.querySelector('[data-testid="alarms"]');
      expect(alarmsTab, 'alarms tab not found').toBeTruthy();
      expect(alarmsTab!.getAttribute('aria-disabled')).toBe('true');
    });

    // Reason must come from the alarms reason element and say "Couldn't read".
    await waitFor(() => {
      const reasonEl = document.querySelector('[data-testid="alarms-tab-disabled-reason"]');
      expect(reasonEl, 'alarms-tab-disabled-reason element not found').toBeTruthy();
      expect(reasonEl!.textContent).toMatch(/Couldn't read this deployment's agent features/);
    });

    // The S&F section header and the pre-trigger helper get the same reason (architect wiring after FG.1: the
    // components took a featuresLoadFailed prop the wizard didn't pass). "Couldn't read" appears three times: the
    // alarms reason, the event-capture pre-trigger reason and the S&F header; with the wiring removed only one does.
    await waitFor(() =>
      expect(screen.getAllByText(/Couldn't read this deployment's agent features/).length).toBeGreaterThanOrEqual(3),
    );
    expect(screen.queryByText(/Loading agent features/)).not.toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// W2: alarms submit refused when catalog has no MRET row
// Mutant "check returns null": triggerNamesSignalError → null always →
//   submit proceeds, POST is sent → test expects no POST → FAILS
// ---------------------------------------------------------------------------

describe('CreateCampaignWizard alarms submit refuses when no MRET row (W2)', () => {
  it('shows error and sends no POST when catalog has no Vehicle.MultiRisingEdgeTrigger', async () => {
    // Catalog without MRET
    const catalogNoMret = [
      { signal_id: 1, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h', vss_path: 'Vehicle.Speed' },
    ];
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL) => {
      const url = String(u);
      if (url.includes('signal-catalog')) return ok({ signals: catalogNoMret });
      if (url.includes('decoder-manifests')) return ok({ decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
      if (url.includes('event-catalog')) return ok({ events: [] });
      if (url.includes('vehicles')) return ok({ vehicles: [] });
      if (url.includes('agent-features')) return ok({
        features: { custom_function_examples: true },
        bufferAboveOne: false,
        storeAndForward: {},
        reasons: {},
      });
      if (url.includes('campaigns') && !url.includes('assign') && !url.includes('validate')) {
        return ok({ campaignName: 'test-cam' });
      }
      return ok({});
    });

    render(
      <CreateCampaignWizard
        visible={true}
        onDismiss={() => {}}
        onCreated={() => {}}
        lockedVehicle="VIN-1"
      />,
    );

    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('signal-catalog'))).toBe(true),
    );
    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('decoder-manifests'))).toBe(true),
    );

    const wrapper = createWrapper(document.body);

    // Type campaign name
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Switch to alarms tab (enabled because custom_function_examples is true)
    await waitFor(() => expect(screen.queryByText('Any of these alarms rises')).toBeInTheDocument());
    act(() => { screen.getByText('Any of these alarms rises').click(); });

    await waitFor(() => expect(screen.queryByText('Add alarm')).toBeInTheDocument());

    const alarmNameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'myAlarm',
    )!;
    act(() => { alarmNameInput.setInputValue('speedAlarm'); });

    const signalSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select signal'),
    )!;
    act(() => { signalSelect.openDropdown(); });
    act(() => { signalSelect.selectOption(1); });

    // Submit
    const wizard = createWrapper(document.body).findWizard()!;
    for (let i = 0; i < 8; i++) {
      act(() => { wizard.findPrimaryButton().click(); });
    }

    await waitFor(() =>
      expect(screen.queryByText(/Vehicle\.MultiRisingEdgeTrigger/)).toBeInTheDocument(),
    );

    // No POST should have been made
    const campaignPosts = mockAuthFetch.mock.calls.filter(
      ([u, init]) =>
        String(u).includes('campaigns') &&
        !String(u).includes('assign') &&
        !String(u).includes('agent-features') &&
        !String(u).includes('validate') &&
        (init as RequestInit)?.method === 'POST',
    );
    expect(campaignPosts).toHaveLength(0);
  });
});

// ---------------------------------------------------------------------------
// W7: operator notes rendered under the condition tabs
// One test that finds each of the four sentences
// ---------------------------------------------------------------------------

describe('CreateCampaignWizard operator notes (W7)', () => {
  it('renders all four operator notes under the condition tabs', async () => {
    render(
      <CreateCampaignWizard
        visible={true}
        onDismiss={() => {}}
        onCreated={() => {}}
        lockedVehicle="VIN-1"
      />,
    );

    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('signal-catalog'))).toBe(true),
    );

    expect(screen.getByText(/A condition is false until every signal in it has a value/)).toBeInTheDocument();
    expect(screen.getByText(/Nothing fires in the first minimum interval/)).toBeInTheDocument();
    expect(screen.getByText(/Rising edge needs the condition to be false first/)).toBeInTheDocument();
    expect(screen.getByText(/Functions are evaluated continuously/)).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Suggestion: expression tab renders "Insert signal" picker (signals wiring)
// Removing the picker from the wizard's expression tab passes all tests unless
// this assertion exists.
// ---------------------------------------------------------------------------

describe('CreateCampaignWizard expression tab Insert signal (Suggestion S4)', () => {
  it('expression tab renders "Insert signal" label', async () => {
    render(
      <CreateCampaignWizard
        visible={true}
        onDismiss={() => {}}
        onCreated={() => {}}
        lockedVehicle="VIN-1"
      />,
    );

    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('signal-catalog'))).toBe(true),
    );

    // Switch to the Expression tab
    await waitFor(() => expect(screen.queryByText('Expression')).toBeInTheDocument());
    act(() => { screen.getByText('Expression').click(); });

    // The expression editor shows "Insert signal" because signals are wired
    await waitFor(() =>
      expect(screen.queryByText('Insert signal')).toBeInTheDocument(),
    );
  });
});
