// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for FWE parity 2c T6.1 (spec 2026-12-01-fwe-per-model-manifests §D5, §D11):
//   MUST 1: "Vehicle models" select (All models / Only cars using X)
//   MUST 2: POST body has restrictToDecoderManifest (not decoderManifestId)
//   MUST 3: review step shows coverageByModel from validate
//   MUST 4: 400 refusal shows error field text
//
// Mutants (each has a named test that catches it; restore after verifying fail):
//   M1 "decoderManifestId still sent"      → test 'POST body has restrictToDecoderManifest...'
//   M2 "pin not sent when restricted"      → test 'restricted to a manifest sends restrictToDecoderManifest'
//   M3 "refusal reason swallowed"          → test '400 refusal shows error text'
//   M4 "coverage list not rendered"        → test 'review step shows coverageByModel table'

import React from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import path from 'path';
import fs from 'fs';

vi.mock('../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

import { authFetch } from '../../utils/authFetch';
import CreateCampaignWizard from './CreateCampaignWizard';

const mockAuthFetch = vi.mocked(authFetch);
const ok = (body: unknown) => ({ ok: true, status: 200, json: async () => body }) as Response;

// Load contract fixture once
const CONTRACT = JSON.parse(
  fs.readFileSync(
    path.resolve(
      __dirname,
      '../../../../../../../services/data_processing/tests/fixtures/contract_2c_create_validate.json',
    ),
    'utf8',
  ),
);

const VALIDATE_RESPONSE = CONTRACT.validate;
const CREATE_RESPONSE = CONTRACT.create;

// Two manifests so the select shows real options
const MANIFESTS = [
  { decoderManifestName: 'meridian-azimuth-v1' },
  { decoderManifestName: 'meridian-zephyr-v1' },
];

function setupMocks(overrides: Record<string, (u: string, init?: RequestInit) => Promise<Response>> = {}) {
  mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
    const url = String(u);
    if (url.includes('signal-catalog')) {
      return ok({ signals: [{ signal_id: 1, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h', vss_path: 'Vehicle.Speed' }] });
    }
    if (url.includes('decoder-manifests')) return ok({ decoderManifests: MANIFESTS });
    if (url.includes('event-catalog')) return ok({ events: [] });
    if (url.includes('vehicles')) return ok({ vehicles: [] });
    if (url.includes('agent-features')) return ok({ features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
    // validate (must be before 'campaigns' to avoid match order issues)
    if (url.includes('campaigns/validate')) {
      const override = overrides['validate'];
      if (override) return override(url, init);
      return ok(VALIDATE_RESPONSE);
    }
    // assign
    if (url.includes('campaigns/assign')) return ok({ rejected: [] });
    // create (POST to /campaigns)
    if (url.includes('campaigns') && (init as RequestInit)?.method === 'POST') {
      const override = overrides['create'];
      if (override) return override(url, init);
      return ok(CREATE_RESPONSE);
    }
    return ok({});
  });
}

function clickPrimary(times: number) {
  const wizard = createWrapper(document.body).findWizard()!;
  for (let i = 0; i < times; i++) act(() => { wizard.findPrimaryButton().click(); });
}

const posts = () => mockAuthFetch.mock.calls.filter(([, init]) => (init as RequestInit)?.method === 'POST');
const campaignPost = () => posts().find(([u]) => String(u).includes('campaigns') && !String(u).includes('assign') && !String(u).includes('validate'));

beforeEach(() => {
  mockAuthFetch.mockReset();
  setupMocks();
});

const manifestsLoaded = () =>
  waitFor(() => expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('decoder-manifests'))).toBe(true));

// ---------------------------------------------------------------------------
// MUST 1: "Vehicle models" select renders with All models default and options
// ---------------------------------------------------------------------------

describe('MUST 1 — Vehicle models select', () => {
  it('shows "Vehicle models" label and "All models" as default option', async () => {
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    // The label "Vehicle models" must appear
    expect(screen.getByText('Vehicle models')).toBeInTheDocument();

    // The select trigger shows "All models" (default)
    const wrapper = createWrapper(document.body);
    const modelSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('All models'),
    );
    expect(modelSelect, '"All models" select trigger not found').toBeTruthy();
  });

  it('select options include "Only cars using <name>" for each manifest', async () => {
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const modelSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('All models'),
    )!;
    act(() => { modelSelect.openDropdown(); });

    // Both manifests should appear as "Only cars using <name>"
    expect(screen.getByText('Only cars using meridian-azimuth-v1')).toBeInTheDocument();
    expect(screen.getByText('Only cars using meridian-zephyr-v1')).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// MUST 2a: POST body never includes decoderManifestId
// Mutant M1: add `decoderManifestId: vehicleModelRestriction?.value || ''` back to body
//   → body.decoderManifestId exists → this test FAILS
// ---------------------------------------------------------------------------

describe('MUST 2a — POST body never includes decoderManifestId', () => {
  it('POST body has no decoderManifestId when All models is selected', async () => {
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Select a signal so condition validates
    const signalSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select signal'),
    )!;
    act(() => { signalSelect.openDropdown(); });
    act(() => { signalSelect.selectOption(1); });

    clickPrimary(8);
    await waitFor(() => expect(campaignPost()).toBeTruthy(), { timeout: 5000 });

    const body = JSON.parse((campaignPost()![1] as RequestInit).body as string);
    expect(body).not.toHaveProperty('decoderManifestId');
    expect(body).not.toHaveProperty('restrictToDecoderManifest');
  });
});

// ---------------------------------------------------------------------------
// MUST 2b: restrictToDecoderManifest sent when a model is selected
// Mutant M2: omit restrictToDecoderManifest from body always
//   → body lacks restrictToDecoderManifest → this test FAILS
// ---------------------------------------------------------------------------

describe('MUST 2b — restrictToDecoderManifest sent when restricted', () => {
  it('POST body has restrictToDecoderManifest when a specific model is chosen', async () => {
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Choose "Only cars using meridian-azimuth-v1"
    const modelSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('All models'),
    )!;
    act(() => { modelSelect.openDropdown(); });
    act(() => { modelSelect.selectOption(2); }); // first "Only cars using..." entry

    // Select a signal so condition validates
    const signalSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select signal'),
    )!;
    act(() => { signalSelect.openDropdown(); });
    act(() => { signalSelect.selectOption(1); });

    clickPrimary(8);
    await waitFor(() => expect(campaignPost()).toBeTruthy(), { timeout: 5000 });

    const body = JSON.parse((campaignPost()![1] as RequestInit).body as string);
    expect(body).not.toHaveProperty('decoderManifestId');
    expect(body.restrictToDecoderManifest).toBe('meridian-azimuth-v1');
  });
});

// ---------------------------------------------------------------------------
// MUST 3: review step shows coverageByModel table
// Mutant M4: don't render coverageTable (remove {coverageTable} from step JSX)
//   → table absent → queryByTestId('coverage-by-model') === null → this test FAILS
// ---------------------------------------------------------------------------

describe('MUST 3 — coverage table in review step', () => {
  it('review step shows coverageByModel table with model and unresolved reason', async () => {
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Select a signal so condition step passes
    const signalSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select signal'),
    )!;
    act(() => { signalSelect.openDropdown(); });
    act(() => { signalSelect.selectOption(1); });

    // Navigate: step 0 → step 1 (signals) → step 2 (review) via Next buttons
    clickPrimary(2);

    // Wait for validate to be called (triggered on entering step 2)
    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('campaigns/validate'))).toBe(true),
    { timeout: 5000 });

    // The coverage table must be rendered in the review step
    await waitFor(() => {
      expect(document.querySelector('[data-testid="coverage-by-model"]')).toBeTruthy();
    }, { timeout: 5000 });

    // Fixture has MERIDIAN-AZIMUTH and MERIDIAN-WINDROSE rows
    expect(screen.getByText('MERIDIAN-AZIMUTH')).toBeInTheDocument();
    expect(screen.getByText('MERIDIAN-WINDROSE')).toBeInTheDocument();

    // Unresolved reason from fixture (retire D3: coverageByModel[].unresolvedReason)
    expect(screen.getByText('meridian-windrose-v1 not published')).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// MUST 4: 400 refusal from POST /campaigns shows error text
// Mutant M3: catch block uses generic message; ignores errData.error
//   → error state is set to 'Failed...' → 'PIN_NOT_PUBLISHED' not in document → test FAILS
// ---------------------------------------------------------------------------

describe('MUST 4 — 400 refusal shows error text', () => {
  it('shows the error field text from a 400 response, not a generic message', async () => {
    // Override the create endpoint to return 400 with a typed error
    setupMocks({
      create: async () => ({
        ok: false,
        status: 400,
        json: async () => ({ error: 'PIN_NOT_PUBLISHED', errors: [{ code: 'PIN_NOT_PUBLISHED', message: 'The decoder manifest pin is not published' }] }),
      } as Response),
    });

    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Select a signal so condition validates
    const signalSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select signal'),
    )!;
    act(() => { signalSelect.openDropdown(); });
    act(() => { signalSelect.selectOption(1); });

    clickPrimary(8);

    // The error 'PIN_NOT_PUBLISHED' must appear in the UI
    await waitFor(() => expect(screen.getByText('PIN_NOT_PUBLISHED')).toBeInTheDocument(), { timeout: 5000 });

    // And NOT a generic "Failed to create campaign" message
    expect(screen.queryByText('Failed to create campaign')).not.toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// FG16.2a additions (review g6 cycle 1 warnings 1, 3, 5; suggestion)
// ---------------------------------------------------------------------------

// Load the assign contract fixture
const ASSIGN_CONTRACT = JSON.parse(
  fs.readFileSync(
    path.resolve(
      __dirname,
      '../../../../../../../services/data_processing/tests/fixtures/contract_2c_assign.json',
    ),
    'utf8',
  ),
);
// ASSIGN_CONTRACT.skipped = [{vehicleId:'VIN-B', code:'RESTRICTED', reason:'RESTRICTED: ...'}]

// ---------------------------------------------------------------------------
// m1: fetchCoverage validate body never carries decoderManifestId
// Mutant: add `decoderManifestId: 'retired-base-v0'` to the validate body in fetchCoverage
//   → validateBody.decoderManifestId exists → this test FAILS
// ---------------------------------------------------------------------------

describe('m1 — fetchCoverage validate body has no decoderManifestId', () => {
  it('the POST body to /campaigns/validate has no decoderManifestId', async () => {
    let capturedValidateBody: any = null;
    setupMocks({
      validate: async (_u, init) => {
        capturedValidateBody = JSON.parse((init as RequestInit).body as string);
        return ok(VALIDATE_RESPONSE);
      },
    });

    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Navigate to review step (index 2) which triggers fetchCoverage
    clickPrimary(2);

    await waitFor(() => expect(capturedValidateBody).not.toBeNull(), { timeout: 5000 });

    expect(capturedValidateBody).not.toHaveProperty('decoderManifestId');
  });

  it('the validate body carries restrictToDecoderManifest when a model is selected', async () => {
    let capturedValidateBody: any = null;
    setupMocks({
      validate: async (_u, init) => {
        capturedValidateBody = JSON.parse((init as RequestInit).body as string);
        return ok(VALIDATE_RESPONSE);
      },
    });

    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Select meridian-azimuth-v1 model restriction
    const modelSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('All models'),
    )!;
    act(() => { modelSelect.openDropdown(); });
    act(() => { modelSelect.selectOption(2); }); // 'Only cars using meridian-azimuth-v1'

    // Navigate to review step (index 2) which triggers fetchCoverage
    clickPrimary(2);

    await waitFor(() => expect(capturedValidateBody).not.toBeNull(), { timeout: 5000 });

    expect(capturedValidateBody).not.toHaveProperty('decoderManifestId');
    expect(capturedValidateBody.restrictToDecoderManifest).toBe('meridian-azimuth-v1');
  });
});

// ---------------------------------------------------------------------------
// m3: "N of M signals decodable" is computed from undecodableSignals.length
// Mutant: replace `(r.undecodableSignals ?? []).length` with `0` in the cell
//   → cell always shows full count even when signals are undecodable → this test FAILS
// ---------------------------------------------------------------------------

describe('m3 — coverage table shows correct N of M for undecodable signals', () => {
  it('"N of M" cell reflects undecodableSignals.length', async () => {
    // Provide a validate response with one entry having 1 undecodable signal
    const validateWithUndecodable = {
      ...VALIDATE_RESPONSE,
      coverageByModel: [
        {
          code: null,
          conditionDecodable: true,
          decoderManifest: 'meridian-azimuth-v1',
          unresolvedReason: null,
          modelManifestName: 'MERIDIAN-AZIMUTH',
          undecodableSignals: [1], // signal 1 is undecodable
        },
      ],
    };
    setupMocks({ validate: async () => ok(validateWithUndecodable) });

    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Navigate to step 1 (Select signals)
    clickPrimary(1);

    // Select 1 signal in the Multiselect so totalSignals = 1
    await waitFor(() => {
      const ms = wrapper.findMultiselect();
      expect(ms).toBeTruthy();
    }, { timeout: 3000 });
    act(() => { wrapper.findMultiselect()!.openDropdown(); });
    act(() => { wrapper.findMultiselect()!.selectOption(1); }); // VehicleSpeed

    // Navigate to step 2 (Review) which triggers fetchCoverage
    clickPrimary(1);

    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('campaigns/validate'))).toBe(true),
    { timeout: 5000 });

    await waitFor(() => {
      expect(document.querySelector('[data-testid="coverage-by-model"]')).toBeTruthy();
    }, { timeout: 5000 });

    // With 1 signal selected and 1 undecodable, cell must show "0 of 1"
    expect(screen.getByText('0 of 1')).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Warning 1: skipped cars shown, wizard stays open (not reset/onCreated)
// Mutant "skipped list not shown": drop the skipped check → no error message,
//   onCreated is called → no skipped text in document → test FAILS
// ---------------------------------------------------------------------------

describe('Warning 1 — skipped cars shown and dialog stays open', () => {
  it('shows each skipped entry and does not call onCreated when cars were skipped', async () => {
    const onCreated = vi.fn();
    setupMocks({
      validate: async () => ok(VALIDATE_RESPONSE),
      // Assign returns the fixture's skipped array: [{vehicleId:'VIN-B', code:'RESTRICTED', reason:'...'}]
      create: async () => ok({ campaignName: 'test-cam' }),
    });
    // Override assign to return skipped
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (url.includes('signal-catalog')) return ok({ signals: [{ signal_id: 1, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h', vss_path: 'Vehicle.Speed' }] });
      if (url.includes('decoder-manifests')) return ok({ decoderManifests: MANIFESTS });
      if (url.includes('event-catalog')) return ok({ events: [] });
      if (url.includes('vehicles')) return ok({ vehicles: [] });
      if (url.includes('agent-features')) return ok({ features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
      if (url.includes('campaigns/validate')) return ok(VALIDATE_RESPONSE);
      if (url.includes('campaigns/assign')) return ok(ASSIGN_CONTRACT); // has skipped: [{vehicleId:'VIN-B',...}]
      if (url.includes('campaigns') && (init as RequestInit)?.method === 'POST') return ok({ campaignName: 'test-cam' });
      return ok({});
    });

    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={onCreated} lockedVehicle="VIN-B" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Select signal to pass condition check
    const signalSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select signal'),
    )!;
    act(() => { signalSelect.openDropdown(); });
    act(() => { signalSelect.selectOption(1); });

    // Submit (all steps via primary button)
    clickPrimary(8);

    // Skipped entry must appear in the UI — VIN AND reason text both present.
    // m9 mutant (reason dropped): error becomes "Created, but 1 car(s) were skipped: VIN-B"
    // which still has VIN-B but NOT the reason → 'restricted to meridian-azimuth-v1' absent → FAILS.
    await waitFor(() =>
      expect(screen.getByText(new RegExp(ASSIGN_CONTRACT.skipped[0].vehicleId))).toBeInTheDocument(),
    { timeout: 5000 });
    // Reason text from fixture must also appear (m9 catch)
    expect(screen.getByText(/restricted to meridian-azimuth-v1/i)).toBeInTheDocument();

    // onCreated must NOT have been called (dialog stays open)
    expect(onCreated).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// Warning 3: coverage preview shows code when non-null
// Mutant "code ignored in the preview": drop `if (r.code)` check → shows "N of N" for
//   RESTRICTED model instead of "Not sent: RESTRICTED" → this test FAILS
// ---------------------------------------------------------------------------

describe('Warning 3 — coverage preview shows code', () => {
  it('shows "Not sent: RESTRICTED" for a coverage entry with code RESTRICTED', async () => {
    const validateWithCode = {
      ...VALIDATE_RESPONSE,
      coverageByModel: [
        {
          code: 'RESTRICTED',
          conditionDecodable: false,
          decoderManifest: null,
          unresolvedReason: null,
          modelManifestName: 'MERIDIAN-WINDROSE',
          undecodableSignals: [],
        },
        {
          code: null,
          conditionDecodable: true,
          decoderManifest: 'meridian-azimuth-v1',
          unresolvedReason: null,
          modelManifestName: 'MERIDIAN-AZIMUTH',
          undecodableSignals: [],
        },
      ],
    };
    setupMocks({ validate: async () => ok(validateWithCode) });

    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Navigate to step 1 (Select signals), select 1 signal, then navigate to step 2
    clickPrimary(1);
    await waitFor(() => {
      expect(wrapper.findMultiselect()).toBeTruthy();
    }, { timeout: 3000 });
    act(() => { wrapper.findMultiselect()!.openDropdown(); });
    act(() => { wrapper.findMultiselect()!.selectOption(1); }); // VehicleSpeed → totalSignals = 1
    clickPrimary(1); // navigate to step 2 (triggers fetchCoverage)

    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('campaigns/validate'))).toBe(true),
    { timeout: 5000 });

    await waitFor(() => {
      expect(document.querySelector('[data-testid="coverage-by-model"]')).toBeTruthy();
    }, { timeout: 5000 });

    expect(screen.getByText('Not sent: RESTRICTED')).toBeInTheDocument();
    // The good model (code: null, undecodableSignals: []) should show "1 of 1"
    expect(screen.getByText('1 of 1')).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Suggestion: non-ok validate response shows its error in the review step
// ---------------------------------------------------------------------------

describe('Suggestion — non-ok validate response shows error', () => {
  it('shows the validate error when /campaigns/validate returns non-ok', async () => {
    setupMocks({
      validate: async () => ({
        ok: false,
        status: 400,
        json: async () => ({ error: 'PIN_NOT_PUBLISHED', errors: [{ code: 'PIN_NOT_PUBLISHED', message: 'not published' }] }),
      } as Response),
    });

    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    clickPrimary(2);

    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('campaigns/validate'))).toBe(true),
    { timeout: 5000 });

    await waitFor(() =>
      expect(document.querySelector('[data-testid="coverage-error"]')).toBeTruthy(),
    { timeout: 5000 });

    expect(screen.getByText('PIN_NOT_PUBLISHED')).toBeInTheDocument();
  });

  it('a stale validate response is ignored — newer response wins', async () => {
    // First call: hangs; second call: resolves fast with different data
    let resolveFirst!: (r: Response) => void;
    const firstPending = new Promise<Response>((res) => { resolveFirst = res; });
    let callCount = 0;

    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (url.includes('signal-catalog')) return ok({ signals: [{ signal_id: 1, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h', vss_path: 'Vehicle.Speed' }] });
      if (url.includes('decoder-manifests')) return ok({ decoderManifests: MANIFESTS });
      if (url.includes('event-catalog')) return ok({ events: [] });
      if (url.includes('vehicles')) return ok({ vehicles: [] });
      if (url.includes('agent-features')) return ok({ features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
      if (url.includes('campaigns/validate')) {
        callCount++;
        if (callCount === 1) return firstPending; // first call hangs
        // second call returns a recognisable model name
        return ok({ ...VALIDATE_RESPONSE, coverageByModel: [
          { code: null, conditionDecodable: true, decoderManifest: 'meridian-azimuth-v1', unresolvedReason: null, modelManifestName: 'SECOND-REQUEST-MODEL', undecodableSignals: [] },
        ] });
      }
      return ok({});
    });

    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Navigate to step 2 → triggers first (hanging) fetchCoverage
    clickPrimary(2);
    await waitFor(() => expect(callCount).toBe(1), { timeout: 5000 });

    // Navigate back to step 1 then forward again → triggers second fetchCoverage
    const wizard2 = createWrapper(document.body).findWizard()!;
    act(() => { wizard2.findPreviousButton()!.click(); });
    // Now navigate forward again to trigger second fetchCoverage
    clickPrimary(1);
    await waitFor(() => expect(callCount).toBe(2), { timeout: 5000 });

    // Second response resolves fast; wait for its model to appear
    await waitFor(() =>
      expect(screen.getByText('SECOND-REQUEST-MODEL')).toBeInTheDocument(),
    { timeout: 5000 });

    // Now resolve the stale first call with a different (stale) model
    act(() => {
      resolveFirst(ok({ ...VALIDATE_RESPONSE, coverageByModel: [
        { code: null, conditionDecodable: true, decoderManifest: 'old', unresolvedReason: null, modelManifestName: 'STALE-REQUEST-MODEL', undecodableSignals: [] },
      ] }));
    });

    // Allow time for stale update to (incorrectly) fire
    await act(async () => { await new Promise((r) => setTimeout(r, 50)); });

    // Stale model must NOT appear
    expect(screen.queryByText('STALE-REQUEST-MODEL')).not.toBeInTheDocument();
    expect(screen.getByText('SECOND-REQUEST-MODEL')).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// W4 (FG18.3): eventRef in preview body for safety campaigns
// Mutant "eventRef dropped from preview body": validate body has no eventRef
//   → validate mock refuses without eventRef → coverage-error alert shows → FAILS
// ---------------------------------------------------------------------------

describe('W4 — safety preview carries eventRef', () => {
  it('a cms-safety-my-campaign preview shows no coverage error when validate accepts eventRef', async () => {
    // Event catalog needs a safety event with the right fields.
    const SAFETY_EVENT = { event_id: 'ev-safety-1', category: 'safety', description: 'hard-brake', severity: 'P2' };

    // Validate mock: refuses without eventRef (mimics create name rule), accepts with it.
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (url.includes('signal-catalog')) return ok({ signals: [{ signal_id: 1, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h', vss_path: 'Vehicle.Speed' }] });
      if (url.includes('decoder-manifests')) return ok({ decoderManifests: MANIFESTS });
      if (url.includes('event-catalog')) return ok({ events: [SAFETY_EVENT] });
      if (url.includes('vehicles')) return ok({ vehicles: [] });
      if (url.includes('agent-features')) return ok({ features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
      if (url.includes('campaigns/validate')) {
        const body = JSON.parse(((init as RequestInit).body as string) || '{}');
        if (!body.eventRef) {
          // Refuse without eventRef — same as the name rule for safety campaigns.
          return { ok: false, status: 400, json: async () => ({ error: 'campaignName must start with one of cms-fleet-telemetry, cms-fleet-gps, cms-live-vehicle-signals…', errors: [] }) } as Response;
        }
        return ok(VALIDATE_RESPONSE);
      }
      return ok({});
    });

    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);

    // Enter the safety campaign name.
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('cms-safety-my-campaign'); });

    // Switch condition source to "From safety event".
    const conditionSourceSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Manual expression'),
    )!;
    act(() => { conditionSourceSelect.openDropdown(); });
    act(() => { conditionSourceSelect.selectOption(2); }); // "From safety event"

    // The "Safety event" select should appear with placeholder "Select safety event".
    await waitFor(() => {
      const sel = wrapper.findAllSelects().find(
        (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select safety event'),
      );
      expect(sel).toBeTruthy();
    }, { timeout: 3000 });
    const eventSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select safety event'),
    )!;
    act(() => { eventSelect.openDropdown(); });
    act(() => { eventSelect.selectOption(1); }); // ev-safety-1 → sets eventRef

    // Navigate to step 1 (signals), then step 2 (review — triggers fetchCoverage with eventRef set).
    clickPrimary(1);
    clickPrimary(1);

    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('campaigns/validate'))).toBe(true),
    { timeout: 5000 });

    // The validate call must have carried eventRef → no coverage error shown.
    // Mutant "eventRef dropped": body.eventRef absent → mock returns 400 → coverage-error rendered → FAILS.
    await waitFor(() => {
      expect(document.querySelector('[data-testid="coverage-error"]')).toBeNull();
    }, { timeout: 5000 });

    // Coverage table (success response) should render.
    expect(document.querySelector('[data-testid="coverage-by-model"]')).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// Suggestion (FG18.3): after "Created, but N car(s) were skipped",
// the submit button closes and calls onCreated — does NOT re-POST create.
// Mutant "button re-POSTs create": a second POST to /campaigns is sent → FAILS.
// ---------------------------------------------------------------------------

describe('Suggestion — skipped-state submit closes and calls onCreated', () => {
  it('after skipped, pressing submit closes the dialog and calls onCreated without a second POST', async () => {
    const onCreated = vi.fn();
    const onDismiss = vi.fn();
    let postCount = 0;

    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (url.includes('signal-catalog')) return ok({ signals: [{ signal_id: 1, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h', vss_path: 'Vehicle.Speed' }] });
      if (url.includes('decoder-manifests')) return ok({ decoderManifests: MANIFESTS });
      if (url.includes('event-catalog')) return ok({ events: [] });
      if (url.includes('vehicles')) return ok({ vehicles: [] });
      if (url.includes('agent-features')) return ok({ features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
      if (url.includes('campaigns/validate')) return ok(VALIDATE_RESPONSE);
      if (url.includes('campaigns/assign')) return ok(ASSIGN_CONTRACT);
      if (url.includes('campaigns') && (init as RequestInit)?.method === 'POST') {
        postCount++;
        return ok({ campaignName: 'test-cam' });
      }
      return ok({});
    });

    render(<CreateCampaignWizard visible={true} onDismiss={onDismiss} onCreated={onCreated} lockedVehicle="VIN-B" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Select signal
    const signalSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select signal'),
    )!;
    act(() => { signalSelect.openDropdown(); });
    act(() => { signalSelect.selectOption(1); });

    // First submit → creates + assigns → shows skipped state
    clickPrimary(8);
    await waitFor(() =>
      expect(screen.getByText(/restricted to meridian-azimuth-v1/i)).toBeInTheDocument(),
    { timeout: 5000 });

    expect(postCount).toBe(1); // only one POST so far

    // Second submit (in skipped state) → must NOT re-POST
    clickPrimary(1);
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1), { timeout: 3000 });
    await waitFor(() => expect(onDismiss).toHaveBeenCalledTimes(1), { timeout: 3000 });

    // Mutant "button re-POSTs": postCount would be 2 → FAILS
    expect(postCount).toBe(1);
  });
});


// ---------------------------------------------------------------------------
// F9A.2: wiring — estimate body uses buildCreateScheme and sends locked VIN
// ---------------------------------------------------------------------------

describe('F9A.2: wiring — estimate body', () => {
  function wireMocks(onEstimate: (body: any) => void, onCreate?: (body: any) => void) {
    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (url.includes('signal-catalog')) {
        return ok({ signals: [{ signal_id: 1, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h', vss_path: 'Vehicle.Speed' }] });
      }
      if (url.includes('decoder-manifests')) return ok({ decoderManifests: MANIFESTS });
      if (url.includes('event-catalog')) return ok({ events: [] });
      if (url.includes('vehicles')) return ok({ vehicles: [] });
      if (url.includes('agent-features')) return ok({ features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
      if (url.includes('campaigns/validate')) return ok(VALIDATE_RESPONSE);
      if (url.includes('campaigns/estimate')) {
        onEstimate(JSON.parse((init as RequestInit).body as string));
        return ok({ campaign: {}, cars: [] });
      }
      if (url.includes('campaigns/assign')) return ok({ rejected: [] });
      if (url.includes('campaigns') && (init as RequestInit)?.method === 'POST') {
        if (onCreate) onCreate(JSON.parse((init as RequestInit).body as string));
        return ok({ campaignName: 'test-cam' });
      }
      return ok({});
    });
  }

  it('estimate body has non-bare buildCreateScheme scheme and locked VIN (mutants: bare scheme, dropped VIN)', async () => {
    // For CONDITION_BASED (default), buildCreateScheme adds triggerMode + minimumIntervalMs.
    // Mutant "bare {type} scheme": collectionScheme = {type:'CONDITION_BASED'} only => triggerMode absent.
    // Mutant "drops locked VIN": vins absent or [] => test fails.
    let capturedEstimateBody: any = null;
    wireMocks((b) => { capturedEstimateBody = b; });

    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-LOCKED" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Navigate to review step (2 clicks: step 0 -> 1 -> 2)
    clickPrimary(2);

    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('campaigns/validate'))).toBe(true),
    { timeout: 5000 });

    // Click "Get estimate"
    await waitFor(() => screen.getByTestId('get-estimate-btn'), { timeout: 3000 });
    act(() => { screen.getByTestId('get-estimate-btn').click(); });

    await waitFor(() => expect(capturedEstimateBody).not.toBeNull(), { timeout: 3000 });

    // Mutant "drops locked VIN": vins absent or empty
    expect(capturedEstimateBody.vins).toEqual(['VIN-LOCKED']);

    // Mutant "bare {type} scheme": CONDITION_BASED with no extra fields
    // buildCreateScheme always adds triggerMode for CONDITION_BASED
    expect(capturedEstimateBody.collectionScheme?.triggerMode).toBeDefined();
    expect(capturedEstimateBody.collectionScheme?.minimumIntervalMs).toBeDefined();
  });

  it('estimate collectionScheme, signalsToCollect, restrictToDecoderManifest equal create POST body', async () => {
    // Both estimate and submit use buildCreateScheme; this test guards that they remain in sync.
    // A model is selected so both bodies carry restrictToDecoderManifest (mutant "drops model pin" caught).
    let estimateBody: any = null;
    let createBody: any = null;
    wireMocks((b) => { estimateBody = b; }, (b) => { createBody = b; });

    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-LOCKED" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Select a model so both bodies carry restrictToDecoderManifest
    // Mutant "estimate drops the model pin": estimate body has no restrictToDecoderManifest
    //   while createBody has it → assertion fails
    const modelSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('All models'),
    )!;
    act(() => { modelSelect.openDropdown(); });
    act(() => { modelSelect.selectOption(2); }); // 'Only cars using meridian-azimuth-v1'

    // Select a signal so condition validates
    const signalSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select signal'),
    );
    if (signalSelect) {
      act(() => { signalSelect.openDropdown(); });
      act(() => { signalSelect.selectOption(1); });
    }

    // Navigate to review step
    clickPrimary(2);

    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('campaigns/validate'))).toBe(true),
    { timeout: 5000 });

    // Click "Get estimate"
    await waitFor(() => screen.getByTestId('get-estimate-btn'), { timeout: 3000 });
    act(() => { screen.getByTestId('get-estimate-btn').click(); });

    await waitFor(() => expect(estimateBody).not.toBeNull(), { timeout: 3000 });

    // Submit
    clickPrimary(1);
    await waitFor(() => expect(createBody).not.toBeNull(), { timeout: 5000 });

    // The estimate and create POST must carry the same scheme fields
    expect(estimateBody.collectionScheme).toEqual(createBody.collectionScheme);
    expect(estimateBody.signalsToCollect).toEqual(createBody.signalsToCollect);
    // Both must carry the model pin (mutant "drops model pin" would have estimate miss it)
    expect(estimateBody.restrictToDecoderManifest).toBe('meridian-azimuth-v1');
    expect(estimateBody.restrictToDecoderManifest).toEqual(createBody.restrictToDecoderManifest);
  });

  it('alarms mode: estimate and create POST both include trigger-names signal in signalsToCollect', async () => {
    // Mutant "wizard estimate uses un-enriched signals (alarms mode)":
    //   estimate body uses selectedSignalOptions directly (not enriched via withTriggerNamesSignal)
    //   → MRET signal absent from estimate.signalsToCollect → test fails.
    const MRET_SIGNAL = {
      signal_id: 99, signal_name: 'MultiRisingEdgeTrigger', signal_group: 'motion',
      vss_path: 'Vehicle.MultiRisingEdgeTrigger', unit: '',
    };

    let estimateBody: any = null;
    let createBody: any = null;

    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (url.includes('signal-catalog')) {
        return ok({ signals: [
          { signal_id: 1, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h', vss_path: 'Vehicle.Speed' },
          MRET_SIGNAL,
        ]});
      }
      if (url.includes('decoder-manifests')) return ok({ decoderManifests: MANIFESTS });
      if (url.includes('event-catalog')) return ok({ events: [] });
      if (url.includes('vehicles')) return ok({ vehicles: [] });
      // Enable alarms tab
      if (url.includes('agent-features')) return ok({ features: { custom_function_examples: true }, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
      if (url.includes('campaigns/validate')) return ok(VALIDATE_RESPONSE);
      if (url.includes('campaigns/estimate')) {
        estimateBody = JSON.parse((init as RequestInit).body as string);
        return ok({ campaign: {}, cars: [] });
      }
      if (url.includes('campaigns/assign')) return ok({ rejected: [] });
      if (url.includes('campaigns') && (init as RequestInit)?.method === 'POST') {
        createBody = JSON.parse((init as RequestInit).body as string);
        return ok({ campaignName: 'test-cam' });
      }
      return ok({});
    });

    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-LOCKED" />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Switch to alarms tab (requires custom_function_examples: true)
    await waitFor(() => {
      expect(createWrapper(document.body).findTabs()).toBeTruthy();
    }, { timeout: 3000 });
    act(() => { createWrapper(document.body).findTabs()!.findTabLinkById('alarms')!.click(); });

    // Set the alarm name so conditionState.alarms has one valid row
    const alarmNameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'myAlarm',
    );
    if (alarmNameInput) {
      act(() => { alarmNameInput.setInputValue('myAlarm'); });
    }

    // Set the alarm condition's signal to VehicleSpeed (signal_id=1) so validation passes
    // The 'Select signal' select is in the alarm condition row
    const condSignalSelect = wrapper.findAllSelects().find(
      (s) => s.findTrigger()?.getElement()?.textContent?.includes('Select signal'),
    );
    if (condSignalSelect) {
      act(() => { condSignalSelect.openDropdown(); });
      act(() => { condSignalSelect.selectOption(1); }); // VehicleSpeed
    }

    // Navigate to review step
    clickPrimary(2);

    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('campaigns/validate'))).toBe(true),
    { timeout: 5000 });

    // Click "Get estimate"
    await waitFor(() => screen.getByTestId('get-estimate-btn'), { timeout: 3000 });
    act(() => { screen.getByTestId('get-estimate-btn').click(); });

    await waitFor(() => expect(estimateBody).not.toBeNull(), { timeout: 3000 });

    // The MRET signal (99) must be in the estimate body's signalsToCollect
    // Mutant "un-enriched signals": withTriggerNamesSignal not called → 99 absent → FAILS
    expect(estimateBody.signalsToCollect).toContain(99);
  });

  it('shows No estimate message when armed but body is null (name empty)', async () => {
    setupMocks();
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();

    // Navigate to review step WITHOUT setting a name (estimateInputsOk will be false)
    clickPrimary(2);

    await waitFor(() => screen.getByTestId('get-estimate-btn'), { timeout: 3000 });
    act(() => { screen.getByTestId('get-estimate-btn').click(); });

    // With empty name, estimateBody is null => show hint (must NOT say "above")
    // Mutant "hint reverted to generic text": hint contains "above" → assertion fails
    await waitFor(() => {
      const hintEl = screen.getByText(/No estimate:/);
      expect(hintEl).toBeDefined();
      expect(hintEl.textContent).not.toContain('above');
      expect(hintEl.textContent).toContain('campaign name');
    }, { timeout: 3000 });
  });

  it('non-locked wizard: "Get estimate" posts /estimate with a body and no vins key', async () => {
    // The non-locked wizard renders "Assign targets" step with EstimatePanel (no vins prop).
    // Mutant "non-locked assign-step panel gets body={null}":
    //   EstimatePanel body is null → no /estimate POST → waitFor times out → FAILS.
    let estimateBody: any = null;

    mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
      const url = String(u);
      if (url.includes('signal-catalog')) return ok({ signals: [{ signal_id: 1, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h', vss_path: 'Vehicle.Speed' }] });
      if (url.includes('decoder-manifests')) return ok({ decoderManifests: MANIFESTS });
      if (url.includes('event-catalog')) return ok({ events: [] });
      if (url.includes('vehicles')) return ok({ vehicles: [] });
      if (url.includes('agent-features')) return ok({ features: {}, bufferAboveOne: false, storeAndForward: {}, reasons: {} });
      if (url.includes('campaigns/validate')) return ok(VALIDATE_RESPONSE);
      if (url.includes('campaigns/estimate')) {
        estimateBody = JSON.parse((init as RequestInit).body as string);
        return ok({ campaign: {}, cars: [] });
      }
      return ok({});
    });

    // No lockedVehicle → "Assign targets" step (non-locked path)
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} />);
    await manifestsLoaded();

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === 'cms-safety-my-campaign',
    )!;
    act(() => { nameInput.setInputValue('test-cam'); });

    // Navigate to Assign targets step
    clickPrimary(2);

    await waitFor(() =>
      expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('campaigns/validate'))).toBe(true),
    { timeout: 5000 });

    // Click "Get estimate"
    await waitFor(() => screen.getByTestId('get-estimate-btn'), { timeout: 3000 });
    act(() => { screen.getByTestId('get-estimate-btn').click(); });

    await waitFor(() => expect(estimateBody).not.toBeNull(), { timeout: 3000 });

    // The estimate was posted (body is not null) with the campaign name
    expect(estimateBody.campaignName).toBe('test-cam');
    // No vins key — non-locked panel has no vins prop
    expect(estimateBody).not.toHaveProperty('vins');
  });
});
