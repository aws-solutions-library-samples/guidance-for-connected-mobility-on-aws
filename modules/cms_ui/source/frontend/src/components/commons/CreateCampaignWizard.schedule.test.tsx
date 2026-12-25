// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec 2026-12-23-campaign-schedule D5: the wizard sends startTime / expiryTime only when set, and shows the
// schedule error. Mutant "create body omits expiryTime" fails the first test.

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
    if (url.includes('decoder-manifests')) return ok({ decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
    if (url.includes('event-catalog')) return ok({ events: [] });
    if (url.includes('vehicles')) return ok({ vehicles: [] });
    return ok({});
  });
});

const manifestsLoaded = () =>
  waitFor(() => expect(mockAuthFetch.mock.calls.some(([u]) => String(u).includes('decoder-manifests'))).toBe(true));

function clickPrimary(times: number) {
  const wizard = createWrapper(document.body).findWizard()!;
  for (let i = 0; i < times; i++) act(() => { wizard.findPrimaryButton().click(); });
}

const createPosts = () => mockAuthFetch.mock.calls.filter(
  ([u, init]) => (init as RequestInit)?.method === 'POST' && String(u) === 'https://dp.example.com/campaigns');
const validatePosts = () => mockAuthFetch.mock.calls.filter(
  ([u, init]) => (init as RequestInit)?.method === 'POST' && String(u).endsWith('campaigns/validate'));
const bodyOf = (call: unknown[]) => JSON.parse(String((call[1] as RequestInit).body));

/** Time-based scheme with a name: no condition checks stand between the wizard and the POST. */
function fillBasics() {
  const w = createWrapper(document.body);
  act(() => { w.findAllInputs()[0].setInputValue('sched-test'); });
  const scheme = w.findAllSelects().find((s) => s.findTrigger()?.getElement()?.textContent?.includes('Condition-based'))!;
  act(() => { scheme.openDropdown(); });
  act(() => { scheme.selectOption(2); }); // Time-based
}

function setSchedule(field: 'start' | 'expiry', date: string, time: string) {
  const w = createWrapper(document.body);
  act(() => { w.findDatePicker(`[data-testid="schedule-${field}-date"]`)!.setInputValue(date); });
  act(() => { w.findTimeInput(`[data-testid="schedule-${field}-time"]`)!.setInputValue(time); });
}

describe('CreateCampaignWizard schedule fields', () => {
  it('both fields set → startTime and expiryTime ISO strings in the create and validate bodies', async () => {
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();
    fillBasics();
    setSchedule('start', '2098/01/15', '08:00');
    setSchedule('expiry', '2099/02/01', '17:30');
    clickPrimary(2); // → review
    await waitFor(() => expect(screen.getByTestId('review-starts').textContent).toBe('2098-01-15T08:00:00Z'));
    expect(screen.getByTestId('review-expires').textContent).toBe('2099-02-01T17:30:00Z');
    await waitFor(() => expect(validatePosts().length).toBeGreaterThan(0));
    expect(bodyOf(validatePosts()[0])).toMatchObject({
      startTime: '2098-01-15T08:00:00Z', expiryTime: '2099-02-01T17:30:00Z',
    });
    clickPrimary(1); // submit
    await waitFor(() => expect(createPosts()).toHaveLength(1));
    const body = bodyOf(createPosts()[0]);
    expect(body.startTime).toBe('2098-01-15T08:00:00Z');
    expect(body.expiryTime).toBe('2099-02-01T17:30:00Z');
  });

  it('fields left empty → neither key is sent', async () => {
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();
    fillBasics();
    clickPrimary(2);
    await waitFor(() => expect(screen.getByTestId('review-starts').textContent).toBe('When assigned'));
    expect(screen.getByTestId('review-expires').textContent).toBe('No expiry');
    clickPrimary(1);
    await waitFor(() => expect(createPosts()).toHaveLength(1));
    const body = bodyOf(createPosts()[0]);
    expect('startTime' in body).toBe(false);
    expect('expiryTime' in body).toBe(false);
    await waitFor(() => expect(validatePosts().length).toBeGreaterThan(0));
    const vbody = bodyOf(validatePosts()[0]);
    expect('startTime' in vbody).toBe(false);
    expect('expiryTime' in vbody).toBe(false);
  });

  it('a past expiry shows the error, blocks Next and sends no create', async () => {
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();
    fillBasics();
    setSchedule('expiry', '2020/01/01', '00:00');
    expect(screen.getByText('Expiry time must be in the future')).toBeInTheDocument();
    clickPrimary(3);
    // Still on the configure step: the schedule field is on screen, nothing was created.
    expect(createWrapper(document.body).findDatePicker('[data-testid="schedule-expiry-date"]')).toBeTruthy();
    expect(createPosts()).toHaveLength(0);
  });

  it('a time without a date shows "needs a date", blocks Next and sends no create (review c2 S3)', async () => {
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();
    fillBasics();
    const w = createWrapper(document.body);
    act(() => { w.findTimeInput('[data-testid="schedule-start-time"]')!.setInputValue('08:00'); });
    expect(screen.getByText('Start time needs a date')).toBeInTheDocument();
    clickPrimary(3);
    expect(createWrapper(document.body).findDatePicker('[data-testid="schedule-start-date"]')).toBeTruthy();
    expect(createPosts()).toHaveLength(0);
  });

  it('expiry before start shows the ordering error', async () => {
    render(<CreateCampaignWizard visible={true} onDismiss={() => {}} onCreated={() => {}} lockedVehicle="VIN-1" />);
    await manifestsLoaded();
    fillBasics();
    setSchedule('start', '2099/03/01', '08:00');
    setSchedule('expiry', '2099/02/01', '08:00');
    expect(screen.getByText('Expiry time must be after the start time')).toBeInTheDocument();
  });
});
