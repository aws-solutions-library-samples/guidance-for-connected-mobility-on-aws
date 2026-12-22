// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Unit tests for T6.1(a): OBD-II signal group and active-DTC toggle.
//
// MUSTs:
//   1. OBD signals (IDs 1000–1255 and 2000–6095, Vehicle.OBD.*) in their own "OBD-II" group with note;
//      group only shown when feature obd_pids is on.
//   2. "Include active DTCs" toggle writes diagnosticsMode SEND_ACTIVE_DTCS when on
//      and absent (undefined) when off; disabled with reason when include_active_dtcs is off.
//   3. Edit form seeds toggle from stored diagnosticsMode value.
//
// Mutants (each assertion is labelled):
//   M1: OBD group shown when feature is off          → obd-group-note missing = test fails
//   M2: toggle writes SEND_ACTIVE_DTCS when off      → diagnosticsMode present when off = test fails
//   M3: toggle enabled when feature is off           → toggle.disabled == false = test fails
//   M4: edit form does not seed stored value          → toggle.checked == false when stored = test fails

import React from 'react';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// ── Module mocks (must be hoisted before component imports) ──────────────────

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

// ── Signal fixtures ───────────────────────────────────────────────────────────

const SIGNAL_SPEED = {
  signal_id: 7,
  signal_name: 'VehicleSpeed',
  signal_group: 'motion',
  unit: 'kph',
  vss_path: 'Vehicle.Speed',
};
const SIGNAL_OBD_1 = {
  signal_id: 1000,
  signal_name: 'Vehicle.OBD.EngineSpeed',
  signal_group: 'obd',
  unit: 'rpm',
  vss_path: 'Vehicle.OBD.EngineSpeed',
};
const SIGNAL_OBD_2 = {
  signal_id: 1100,
  signal_name: 'Vehicle.OBD.CoolantTemperature',
  signal_group: 'obd',
  unit: 'C',
  vss_path: 'Vehicle.OBD.CoolantTemperature',
};
// An OBD signal in the 2000-6095 range (spec 2026-12-07-vss-6-1-signal-alignment D9).
const SIGNAL_OBD_HIGH = {
  signal_id: 3264,
  signal_name: 'Vehicle.OBD.CatalystTemperatureHighRange',
  signal_group: 'obd',
  unit: 'C',
  vss_path: 'Vehicle.OBD.CatalystTemperatureHighRange',
};

// ── Wizard mock setup ─────────────────────────────────────────────────────────

function setupWizardMock(
  featureOverrides: Record<string, boolean> = {},
  opts: { bufferAboveOne?: boolean; fetchMs?: number; reasons?: Record<string, string> } = {},
  rawFeaturesResponse?: unknown,
) {
  const featuresResponse = rawFeaturesResponse ?? contractFeatures(
    featureOverrides as Parameters<typeof contractFeatures>[0],
    {
      ...(opts.bufferAboveOne !== undefined ? { bufferAboveOne: opts.bufferAboveOne } : {}),
      ...(opts.fetchMs !== undefined ? { fetch: { min_trigger_interval_ms: opts.fetchMs } } : {}),
      ...(opts.reasons ? { reasons: opts.reasons } : {}),
    },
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
        json: async () => ({ signals: [SIGNAL_SPEED, SIGNAL_OBD_1, SIGNAL_OBD_2, SIGNAL_OBD_HIGH] }),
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

// ── CampaignViewer mock setup ─────────────────────────────────────────────────

function setupViewerMock(
  storedDiagnosticsMode?: string,
  featureOverrides: Record<string, boolean> = {},
  opts: { bufferAboveOne?: boolean } = {},
) {
  const featuresResponse = contractFeatures(
    featureOverrides as Parameters<typeof contractFeatures>[0],
    opts.bufferAboveOne !== undefined ? { bufferAboveOne: opts.bufferAboveOne } : {},
  );
  const cs: Record<string, unknown> = { type: 'TIME_BASED', periodMs: 10000 };
  if (storedDiagnosticsMode) cs.diagnosticsMode = storedDiagnosticsMode;
  mockFetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const u = String(input);
    if (init?.method === 'PUT') {
      const body = JSON.parse(init.body as string);
      (globalThis as Record<string, unknown>).__lastPut = body;
      return {
        ok: true, status: 200,
        json: async () => ({
          campaignId: 'test-campaign',
          updatedRows: ['test-campaign'],
          previouslyDrifted: [], vanished: [],
          undecodableSignals: [], duplicateSignals: [],
        }),
      } as Response;
    }
    if (u.includes('agent-features')) {
      return { ok: true, status: 200, json: async () => featuresResponse } as Response;
    }
    if (u.includes('signal-catalog')) {
      return { ok: true, status: 200, json: async () => ({ signals: [SIGNAL_SPEED] }) } as Response;
    }
    if (u.includes('decoder-manifests')) {
      return { ok: true, status: 200, json: async () => ({ decoderManifests: [{ decoderManifestName: 'dm1' }] }) } as Response;
    }
    if (u.includes('validate') && init?.method === 'POST') {
      return { ok: true, status: 200, json: async () => ({ tree: null, partitions: [] }) } as Response;
    }
    if (u.includes('assign') && init?.method === 'POST') {
      return { ok: true, status: 200, json: async () => ({}) } as Response;
    }
    if (u.includes('/campaigns')) {
      return {
        ok: true, status: 200,
        json: async () => ({
          campaigns: [{
            campaignId: 'test-campaign', campaignName: 'test-campaign',
            status: 'RUNNING', targetArn: 'template', decoderManifestId: 'dm1',
            description: 'Test campaign', collectionScheme: cs, signalsToCollect: [7],
          }],
        }),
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

/** Render wizard and flush all initial useEffect async calls. */
async function renderWizardAndSettle(
  featureOverrides: Record<string, boolean> = {},
  opts: { bufferAboveOne?: boolean; fetchMs?: number; reasons?: Record<string, string> } = {},
) {
  setupWizardMock(featureOverrides, opts);
  render(<CreateCampaignWizard visible={true} onDismiss={vi.fn()} onCreated={vi.fn()} />);
  await act(async () => { await new Promise(r => setTimeout(r, 50)); });
}

/** Navigate wizard to the signal-picker step (step 2). */
async function goToSignalStep() {
  const wrapper = createWrapper(document.body);
  const btn = wrapper.findAllButtons().find(b => b.getElement().textContent?.trim() === 'Next');
  expect(btn, 'Next button not found').toBeTruthy();
  await act(async () => { btn!.click(); });
}

/** Submit the wizard: fill name, switch to TIME_BASED, navigate to last step, click Create campaign. */
async function submitWithDiagnosticsModeOn(campaignName = 'test-cam') {
  const wrapper = createWrapper(document.body);
  const nameInput = wrapper.findAllInputs().find(i =>
    i.findNativeInput().getElement().placeholder?.includes('cms-safety'),
  );
  expect(nameInput, 'name input').toBeTruthy();
  await act(async () => { nameInput!.setInputValue(campaignName); });

  const schemeSelect = wrapper.findAllSelects().find(s =>
    s.findTrigger().getElement().textContent?.includes('Condition-based'),
  );
  if (schemeSelect) {
    await act(async () => { schemeSelect.openDropdown(); });
    await act(async () => { schemeSelect.selectOption(2); });
  }

  const toggle = wrapper.findAllToggles().find(t =>
    t.getElement().textContent?.includes('Include active DTCs'),
  );
  expect(toggle, 'DTC toggle').toBeTruthy();
  await act(async () => { toggle!.findNativeInput().click(); });

  const next1 = wrapper.findAllButtons().find(b => b.getElement().textContent?.trim() === 'Next');
  expect(next1, 'Next button (step 1→2)').toBeTruthy();
  await act(async () => { next1!.click(); });

  await act(async () => { await new Promise(r => setTimeout(r, 10)); });
  const next2 = wrapper.findAllButtons().find(b => b.getElement().textContent?.trim() === 'Next');
  if (next2) await act(async () => { next2.click(); });

  await act(async () => { await new Promise(r => setTimeout(r, 10)); });
  const submit = wrapper.findAllButtons().find(b =>
    b.getElement().textContent?.includes('Create campaign'),
  );
  expect(submit, 'Create campaign button').toBeTruthy();
  await act(async () => { submit!.click(); });

  await waitFor(() => {
    expect((globalThis as Record<string, unknown>).__lastPost).toBeDefined();
  }, { timeout: 2000 });
}

/** Submit wizard with toggle OFF. */
async function submitWithDiagnosticsModeOff(campaignName = 'test-cam') {
  const wrapper = createWrapper(document.body);
  const nameInput = wrapper.findAllInputs().find(i =>
    i.findNativeInput().getElement().placeholder?.includes('cms-safety'),
  );
  expect(nameInput, 'name input').toBeTruthy();
  await act(async () => { nameInput!.setInputValue(campaignName); });

  const schemeSelect = wrapper.findAllSelects().find(s =>
    s.findTrigger().getElement().textContent?.includes('Condition-based'),
  );
  if (schemeSelect) {
    await act(async () => { schemeSelect.openDropdown(); });
    await act(async () => { schemeSelect.selectOption(2); });
  }

  const next1 = wrapper.findAllButtons().find(b => b.getElement().textContent?.trim() === 'Next');
  expect(next1).toBeTruthy();
  await act(async () => { next1!.click(); });

  await act(async () => { await new Promise(r => setTimeout(r, 10)); });
  const next2 = wrapper.findAllButtons().find(b => b.getElement().textContent?.trim() === 'Next');
  if (next2) await act(async () => { next2.click(); });

  await act(async () => { await new Promise(r => setTimeout(r, 10)); });
  const submit = wrapper.findAllButtons().find(b =>
    b.getElement().textContent?.includes('Create campaign'),
  );
  expect(submit).toBeTruthy();
  await act(async () => { submit!.click(); });

  await waitFor(() => {
    expect((globalThis as Record<string, unknown>).__lastPost).toBeDefined();
  }, { timeout: 2000 });
}

// ── 1. OBD-II signal group ────────────────────────────────────────────────────

describe('OBD-II signal group (wizard)', () => {
  it('shows obd-group-note when obd_pids is ON', async () => {
    await renderWizardAndSettle({ obd_pids: true });
    await goToSignalStep();
    expect(screen.queryByTestId('obd-group-note')).not.toBeNull();
  });

  it('does NOT show obd-group-note when obd_pids is OFF (mutant M1)', async () => {
    await renderWizardAndSettle({ obd_pids: false });
    await goToSignalStep();
    expect(screen.queryByTestId('obd-group-note')).toBeNull();
  });

  it('obd_pids absent (missing key) → no obd-group-note (mutant M1 misses absent)', async () => {
    // W2: build a response with obd_pids absent (not just false) to test the fail-closed property:
    // features?.features?.obd_pids !== false must treat undefined the same as false.
    const base = contractFeatures({});
    const features = { ...base.features } as Record<string, unknown>;
    delete features.obd_pids;
    setupWizardMock({}, {}, { ...base, features });
    render(<CreateCampaignWizard visible={true} onDismiss={vi.fn()} onCreated={vi.fn()} />);
    await act(async () => { await new Promise(r => setTimeout(r, 50)); });
    await goToSignalStep();
    expect(screen.queryByTestId('obd-group-note')).toBeNull();
  });

  // W2: OBD filter applies to condition/alarm builder signal options too
  it('OBD signal absent from condition builder when obd_pids is OFF (mutant M6)', async () => {
    await renderWizardAndSettle({ obd_pids: false });
    // Stay on step 1 — the condition builder is on step 1 (default CONDITION_BASED scheme)
    const wrapper = createWrapper(document.body);
    // Open the signal Select inside ConditionBuilder (placeholder "Select signal")
    const signalSelect = wrapper.findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.includes('Select signal'),
    );
    expect(signalSelect, 'ConditionBuilder signal select not found — CONDITION_BASED must be default').toBeTruthy();
    await act(async () => { signalSelect!.openDropdown(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });
    // M6: if OBD filter is removed from builderSignalOptions, signal 1000 appears
    const optionTexts = Array.from(document.querySelectorAll('[role="option"]')).map(el => el.textContent ?? '');
    expect(optionTexts.some(t => t.includes('1000')), 'OBD signal 1000 must not appear').toBe(false);
    signalSelect!.closeDropdown();
  });

  it('OBD signal present in condition builder when obd_pids is ON', async () => {
    await renderWizardAndSettle({ obd_pids: true });
    const wrapper = createWrapper(document.body);
    const signalSelect = wrapper.findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.includes('Select signal'),
    );
    expect(signalSelect).toBeTruthy();
    await act(async () => { signalSelect!.openDropdown(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });
    const optionTexts = Array.from(document.querySelectorAll('[role="option"]')).map(el => el.textContent ?? '');
    expect(optionTexts.some(t => t.includes('1000')), 'OBD signal 1000 must appear').toBe(true);
    signalSelect!.closeDropdown();
  });

  // Mutant: signalOptions = allSignals.map(...) — multiselect built from allSignals instead of visibleSignals.
  // M6 catches it only via the condition builder; this test asserts the picker the filter exists for.
  it('OBD signal absent from "Signals to collect" multiselect when obd_pids is OFF (mutant signalOptions=allSignals)', async () => {
    await renderWizardAndSettle({ obd_pids: false });
    await goToSignalStep();
    const ms = createWrapper(document.body).findMultiselect();
    expect(ms, '"Signals to collect" Multiselect not found on signal step').toBeTruthy();
    await act(async () => { ms!.openDropdown(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });
    const optionTexts = Array.from(document.querySelectorAll('[role="option"]')).map(el => el.textContent ?? '');
    expect(optionTexts.some(t => t.includes('1000')), 'OBD signal 1000 must not appear in multiselect').toBe(false);
    ms!.closeDropdown();
  });

  it('OBD signal present in "Signals to collect" multiselect when obd_pids is ON', async () => {
    await renderWizardAndSettle({ obd_pids: true });
    await goToSignalStep();
    const ms = createWrapper(document.body).findMultiselect();
    expect(ms, '"Signals to collect" Multiselect not found on signal step').toBeTruthy();
    await act(async () => { ms!.openDropdown(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });
    const optionTexts = Array.from(document.querySelectorAll('[role="option"]')).map(el => el.textContent ?? '');
    expect(optionTexts.some(t => t.includes('1000')), 'OBD signal 1000 must appear in multiselect when obd_pids on').toBe(true);
    ms!.closeDropdown();
  });

  // D9: 2000-6095 is OBD too. Mutant: isObdSignal back to 1000-1255 only → 3264 appears while off.
  it('OBD signal 3264 (2000-6095 range) absent from multiselect and condition builder when obd_pids is OFF', async () => {
    await renderWizardAndSettle({ obd_pids: false });
    const wrapper = createWrapper(document.body);
    const signalSelect = wrapper.findAllSelects().find(s =>
      s.findTrigger().getElement().textContent?.includes('Select signal'),
    );
    expect(signalSelect).toBeTruthy();
    await act(async () => { signalSelect!.openDropdown(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });
    let optionTexts = Array.from(document.querySelectorAll('[role="option"]')).map(el => el.textContent ?? '');
    expect(optionTexts.some(t => t.includes('3264')), 'OBD signal 3264 must not appear in condition builder').toBe(false);
    signalSelect!.closeDropdown();

    await goToSignalStep();
    const ms = createWrapper(document.body).findMultiselect();
    expect(ms).toBeTruthy();
    await act(async () => { ms!.openDropdown(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });
    optionTexts = Array.from(document.querySelectorAll('[role="option"]')).map(el => el.textContent ?? '');
    expect(optionTexts.some(t => t.includes('3264')), 'OBD signal 3264 must not appear in multiselect').toBe(false);
    // Control: a non-OBD signal is still offered, so the assertion above isn't vacuous.
    expect(optionTexts.some(t => t.includes('VehicleSpeed')), 'non-OBD signal must appear').toBe(true);
    ms!.closeDropdown();
  });

  it('OBD signal 3264 (2000-6095 range) present in multiselect when obd_pids is ON', async () => {
    await renderWizardAndSettle({ obd_pids: true });
    await goToSignalStep();
    const ms = createWrapper(document.body).findMultiselect();
    expect(ms).toBeTruthy();
    await act(async () => { ms!.openDropdown(); });
    await act(async () => { await new Promise(r => setTimeout(r, 10)); });
    const optionTexts = Array.from(document.querySelectorAll('[role="option"]')).map(el => el.textContent ?? '');
    expect(optionTexts.some(t => t.includes('3264')), 'OBD signal 3264 must appear when obd_pids on').toBe(true);
    ms!.closeDropdown();
  });
});

// ── 2. Include active DTCs toggle — wizard ────────────────────────────────────

describe('Include active DTCs toggle — wizard', () => {
  it('toggle is disabled when include_active_dtcs is OFF (mutant M3)', async () => {
    await renderWizardAndSettle({ include_active_dtcs: false });
    const wrapper = createWrapper(document.body);
    const toggle = wrapper.findAllToggles().find(t =>
      t.getElement().textContent?.includes('Include active DTCs'),
    );
    expect(toggle, 'DTC toggle not found').toBeTruthy();
    expect(toggle!.findNativeInput().getElement().disabled).toBe(true);
    // Disabled reason shown with include_active_dtcs key
    expect(screen.queryByTestId('dtc-disabled-reason')).not.toBeNull();
    expect(screen.getByTestId('dtc-disabled-reason').textContent).toContain('include_active_dtcs');
  });

  it('toggle is disabled with lake reason when include_active_dtcs is ON but bufferAboveOne is false', async () => {
    // W1: lake-off disable path
    // The reason text is what the endpoint sends in this state (data_processing_api._ACTIVE_DTCS_NEEDS_LAKE_MSG).
    await renderWizardAndSettle({ include_active_dtcs: true }, {
      bufferAboveOne: false,
      reasons: {
        include_active_dtcs_lake:
          'collectionScheme.diagnosticsMode SEND_ACTIVE_DTCS requires the sample lake (deploy with FWE_LAKE_ENABLED=true)',
      },
    });
    const wrapper = createWrapper(document.body);
    const toggle = wrapper.findAllToggles().find(t =>
      t.getElement().textContent?.includes('Include active DTCs'),
    );
    expect(toggle, 'DTC toggle not found').toBeTruthy();
    expect(toggle!.findNativeInput().getElement().disabled).toBe(true);
    // The endpoint's lake reason is shown (not the include_active_dtcs one)
    expect(screen.queryByTestId('dtc-disabled-reason')).not.toBeNull();
    expect(screen.getByTestId('dtc-disabled-reason').textContent).toContain('requires the sample lake');
  });

  it('toggle is NOT disabled when include_active_dtcs is ON and bufferAboveOne is true', async () => {
    // W1: enabled requires both include_active_dtcs AND bufferAboveOne
    await renderWizardAndSettle({ include_active_dtcs: true }, { bufferAboveOne: true });
    const wrapper = createWrapper(document.body);
    const toggle = wrapper.findAllToggles().find(t =>
      t.getElement().textContent?.includes('Include active DTCs'),
    );
    expect(toggle, 'DTC toggle not found').toBeTruthy();
    expect(toggle!.findNativeInput().getElement().disabled).toBe(false);
    expect(screen.queryByTestId('dtc-disabled-reason')).toBeNull();
  });

  it('toggle absent (feature missing) → disabled', async () => {
    // W2: serve include_active_dtcs absent with bufferAboveOne: true so only the missing key can disable the toggle.
    // Mutant dtcFeatureOff = features?.features?.include_active_dtcs === false treats undefined as "on" (fail open).
    const base = contractFeatures({}, { bufferAboveOne: true });
    const features = { ...base.features } as Record<string, unknown>;
    delete features.include_active_dtcs;
    setupWizardMock({}, {}, { ...base, features });
    render(<CreateCampaignWizard visible={true} onDismiss={vi.fn()} onCreated={vi.fn()} />);
    await act(async () => { await new Promise(r => setTimeout(r, 50)); });
    const wrapper = createWrapper(document.body);
    const toggle = wrapper.findAllToggles().find(t =>
      t.getElement().textContent?.includes('Include active DTCs'),
    );
    expect(toggle).toBeTruthy();
    expect(toggle!.findNativeInput().getElement().disabled).toBe(true);
  });

  it('writes diagnosticsMode SEND_ACTIVE_DTCS when toggle is ON (mutant M2 guard)', async () => {
    await renderWizardAndSettle({ include_active_dtcs: true }, { bufferAboveOne: true });
    await submitWithDiagnosticsModeOn();
    const posted = (globalThis as Record<string, unknown>).__lastPost as Record<string, unknown>;
    expect(
      (posted.collectionScheme as Record<string, unknown>).diagnosticsMode,
    ).toBe('SEND_ACTIVE_DTCS');
  });

  it('does NOT write diagnosticsMode when toggle is OFF (mutant M2)', async () => {
    await renderWizardAndSettle({ include_active_dtcs: true }, { bufferAboveOne: true });
    await submitWithDiagnosticsModeOff();
    const posted = (globalThis as Record<string, unknown>).__lastPost as Record<string, unknown>;
    expect(
      (posted.collectionScheme as Record<string, unknown>).diagnosticsMode,
    ).toBeUndefined();
  });
});

// ── 3. Edit form — seeds stored diagnosticsMode ───────────────────────────────

describe('Edit form — stored diagnosticsMode (mutant M4)', () => {
  beforeEach(() => {
    delete (globalThis as Record<string, unknown>).__lastPut;
  });

  async function openEditModal(storedDiagnosticsMode?: string, featureOverrides: Record<string, boolean> = {}, opts: { bufferAboveOne?: boolean } = {}) {
    setupViewerMock(storedDiagnosticsMode, featureOverrides, opts);
    render(<CampaignViewer />);
    await waitFor(() => screen.getByText('test-campaign'), { timeout: 2000 });
    act(() => { screen.getByText('test-campaign').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-btn'), { timeout: 2000 });
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => {
      expect(createWrapper(document.body).findAllToggles().some(t =>
        t.getElement().textContent?.includes('Include active DTCs'),
      )).toBe(true);
    }, { timeout: 3000 });
  }

  it('seeds DTC toggle as ON when stored is SEND_ACTIVE_DTCS (mutant M4)', async () => {
    await openEditModal('SEND_ACTIVE_DTCS', { include_active_dtcs: true }, { bufferAboveOne: true });
    const toggle = createWrapper(document.body).findAllToggles().find(t =>
      t.getElement().textContent?.includes('Include active DTCs'),
    );
    expect(toggle, 'edit DTC toggle not found').toBeTruthy();
    const input = toggle!.findNativeInput().getElement() as HTMLInputElement;
    expect(input.checked).toBe(true);
  });

  it('seeds DTC toggle as OFF when stored is absent', async () => {
    await openEditModal(undefined, { include_active_dtcs: true }, { bufferAboveOne: true });
    const toggle = createWrapper(document.body).findAllToggles().find(t =>
      t.getElement().textContent?.includes('Include active DTCs'),
    );
    expect(toggle).toBeTruthy();
    const input = toggle!.findNativeInput().getElement() as HTMLInputElement;
    expect(input.checked).toBe(false);
  });
});
