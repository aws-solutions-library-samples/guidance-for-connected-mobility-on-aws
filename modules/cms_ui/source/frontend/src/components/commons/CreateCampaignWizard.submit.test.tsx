// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The create wizard runs campaignCondition.wizardSubmitError before it calls the API (spec
// 2026-12-01-fwe-campaign-sync-correctness, review G4 c2). The rule itself is tested in campaignCondition.test.ts;
// this test proves the wizard is wired to it: an incomplete condition campaign shows a message and sends no POST.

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

beforeEach(() => {
  mockAuthFetch.mockReset();
  mockAuthFetch.mockImplementation(async (u: RequestInfo | URL) => {
    const url = String(u);
    if (url.includes('signal-catalog')) {
      return ok({ signals: [{ signal_id: 7, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h', vss_path: 'Vehicle.Speed' }] });
    }
    // One manifest, so the wizard selects it and only the condition checks can stop the submit.
    if (url.includes('decoder-manifests')) return ok({ decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
    if (url.includes('event-catalog')) {
      return ok({ events: [{ event_id: 'harsh-braking', category: 'safety', signal_id: 7, threshold_operator: '>',
        threshold_value: 5, description: 'Harsh braking', severity: 'HIGH' }] });
    }
    if (url.includes('vehicles')) return ok({ vehicles: [] });
    return ok({});
  });
});

const manifestsLoaded = () =>
  waitFor(() => expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('decoder-manifests'))).toBe(true));

/** Walks the wizard with its primary button; onNavigate doesn't validate, so the last click submits. */
function clickPrimary(times: number) {
  const wizard = createWrapper(document.body).findWizard()!;
  for (let i = 0; i < times; i++) act(() => { wizard.findPrimaryButton().click(); });
}

const posts = () => mockAuthFetch.mock.calls.filter(([, init]) => (init as RequestInit)?.method === 'POST');

describe('CreateCampaignWizard submit checks', () => {
  it('an incomplete condition campaign shows a message and sends no POST', async () => {
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();
    clickPrimary(8);
    // New builder: initial row has no signal selected → "Condition: row 1 needs a signal"
    await waitFor(() => expect(screen.getByText('Condition: row 1 needs a signal')).toBeInTheDocument());
    expect(posts()).toHaveLength(0);
  });

  it('the safety-event path refuses an emptied interval and sends no POST', async () => {
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();
    await waitFor(() => expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('event-catalog'))).toBe(true));
    // Step forward until the condition source select is on screen.
    const sourceSelect = () => createWrapper(document.body).findAllSelects()
      .find((x) => x.findTrigger()?.getElement()?.textContent?.includes('Manual expression'));
    for (let i = 0; i < 4 && !sourceSelect(); i++) clickPrimary(1);
    expect(sourceSelect(), 'condition source select').toBeTruthy();
    act(() => { sourceSelect()!.openDropdown(); });
    act(() => { sourceSelect()!.selectOption(2); }); // From safety event
    const eventSelect = createWrapper(document.body).findAllSelects()
      .find((x) => x.findTrigger()?.getElement()?.textContent?.includes('Select safety event'))!;
    act(() => { eventSelect.openDropdown(); });
    act(() => { eventSelect.selectOption(1); }); // harsh-braking
    const interval = createWrapper(document.body).findAllInputs()
      .find((i) => i.findNativeInput().getElement().type === 'number')!;
    act(() => { interval.setInputValue(''); });
    clickPrimary(8);
    await waitFor(() => expect(
      screen.getByText('Trigger interval: Min trigger interval is required')).toBeInTheDocument());
    expect(posts()).toHaveLength(0);
  });
});
