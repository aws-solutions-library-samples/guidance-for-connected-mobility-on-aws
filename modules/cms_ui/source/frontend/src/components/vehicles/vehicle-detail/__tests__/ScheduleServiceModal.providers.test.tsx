// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// issues/2026-12-09-schedule-service-empty-providers: the vehicle-detail Schedule Service
// modal offered providers from a built-in array that had been [] since FI v1 T5.3, so it
// could never be submitted. It now offers DMS's authorised rooftops (useDealerOptions,
// CMS GET /api/v1/dealers) and books ONE visit for all selected alerts (it used to POST
// once per alert: a DMS repair order each, one surviving CMS row).

import React from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';

vi.mock('../../../../auth/useAuth', () => ({ useAuth: () => ({ getAuthHeaders: () => ({ Authorization: 'Bearer t' }) }) }));
vi.mock('../../../../config/api', () => ({ getApiEndpoint: () => 'http://api/' }));

type HookState = { options: Array<{ value: string; label: string; description: string }>; status: string; errorMessage: string; reload: () => void };
const reload = vi.fn();
let hookState: HookState;
const hookCalls: boolean[] = [];
vi.mock('../../../../hooks/useDealerOptions', async () => {
  const actual = await vi.importActual<typeof import('../../../../hooks/useDealerOptions')>('../../../../hooks/useDealerOptions');
  return {
    ...actual,
    useDealerOptions: (enabled?: boolean) => { hookCalls.push(Boolean(enabled)); return hookState; },
  };
});

import ScheduleServiceModal, { bookingDescription } from '../ScheduleServiceModal';
import * as fs from 'fs';
import * as path from 'path';

const SOURCE = fs.readFileSync(path.resolve(__dirname, '../ScheduleServiceModal.tsx'), 'utf-8');

const ROSTER = [
  { value: 'D-NASH-01', label: 'Meridian of Nashville', description: 'district-se' },
  { value: 'D-ATL-02', label: 'Meridian of Atlanta', description: 'district-se' },
];
const ready = (): HookState => ({ options: ROSTER, status: 'ready', errorMessage: '', reload });
const ALERTS = [
  { alertId: 'MRDN0000000000004|1796826709757|C2206|CRITICAL', alertType: 'maintenance.flat_tire', severity: 'CRITICAL', message: 'Tire pressure critically low — FL 12 PSI', estimatedCost: 120 },
  { alertId: '7911898a-95b1-4d38-9ac9-3e966de576a4', alertType: 'maintenance.check_engine_light', severity: 'HIGH', description: 'Check engine light on', estimatedCost: 80 },
];

type Call = { url: string; method: string; body: any; headers: Record<string, string> };
function mockFetch(postStatus = 201, patchStatus = 200) {
  const calls: Call[] = [];
  globalThis.fetch = vi.fn((url: string, init?: RequestInit) => {
    const method = init?.method || 'GET';
    calls.push({ url: String(url), method, body: init?.body ? JSON.parse(String(init.body)) : undefined, headers: (init?.headers || {}) as Record<string, string> });
    const st = method === 'POST' ? postStatus : patchStatus;
    return Promise.resolve({ ok: st >= 200 && st < 300, status: st, text: () => Promise.resolve(`s${st}`), json: () => Promise.resolve({}) });
  }) as unknown as typeof fetch;
  return calls;
}

function renderModal(extra: Record<string, unknown> = {}) {
  const onDismiss = vi.fn();
  const onScheduled = vi.fn();
  const props = { onDismiss, onScheduled, vehicleId: 'MRDN0000000000004', vin: 'MRDN0000000000004', selectedAlerts: ALERTS, ...extra };
  const r = render(<ScheduleServiceModal visible {...props} />);
  const w = createWrapper(r.container.ownerDocument.body);
  return { ...r, w, onDismiss, onScheduled, props };
}

const footerButtons = (w: ReturnType<typeof createWrapper>) => w.findModal()!.findFooter()!.findAllButtons();
const scheduleButton = (w: ReturnType<typeof createWrapper>) =>
  footerButtons(w).find(b => b.getElement().textContent === 'Schedule Service')!;

async function fillAndSubmit(w: ReturnType<typeof createWrapper>, dealer = 'D-ATL-02') {
  const select = w.findSelect()!;
  await act(async () => select.openDropdown());
  await act(async () => select.selectOptionByValue(dealer));
  await act(async () => w.findDatePicker()!.setInputValue('2026/12/20'));
  await act(async () => scheduleButton(w).click());
}

beforeEach(() => {
  hookState = ready();
  hookCalls.length = 0;
  reload.mockReset();
});

describe('provider list comes from the dealer directory', () => {
  test('the picker offers the roster rooftops', async () => {
    const { w } = renderModal();
    const select = w.findSelect()!;
    await act(async () => select.openDropdown());
    const labels = select.findDropdown()!.findOptions().map(o => o.findLabel().getElement().textContent);
    expect(labels).toEqual(['Meridian of Nashville', 'Meridian of Atlanta']);
  });

  test('every service type offers the same roster (the roster has no type)', async () => {
    const { w } = renderModal();
    await act(async () => w.findRadioGroup()!.findInputByValue('mobile')!.click());
    const select = w.findSelect()!;
    await act(async () => select.openDropdown());
    expect(select.findDropdown()!.findOptions()).toHaveLength(2);
  });

  test('the hook only fetches while the modal is open', () => {
    const { rerender, props } = renderModal();
    expect(hookCalls.at(-1)).toBe(true);
    rerender(<ScheduleServiceModal {...props} visible={false} />);
    expect(hookCalls.at(-1)).toBe(false);
  });

  test('no built-in provider list in the source', () => {
    expect(SOURCE).not.toMatch(/const serviceProviders\b/);
    expect(SOURCE).not.toMatch(/providers\s*=\s*\[/);
    expect(SOURCE).toContain('useDealerOptions(visible)');
  });
});

describe('when the directory has nothing to offer, the form says why and stays closed', () => {
  test('error: the reason, a retry, a disabled picker and no submit', async () => {
    hookState = { options: [], status: 'error', errorMessage: 'Dealer directory returned 502.', reload };
    const { w } = renderModal();
    // A date is set, so only the missing rooftop keeps the button disabled.
    await act(async () => w.findDatePicker()!.setInputValue('2026/12/20'));
    expect(screen.getByText('Dealer directory returned 502.')).toBeTruthy();
    expect(w.findSelect()!.isDisabled()).toBe(true);
    expect(w.findSelect()!.findTrigger().getElement().textContent).toContain('Service centres unavailable');
    expect(scheduleButton(w).isDisabled()).toBe(true);
    const retry = w.findAllButtons().find(b => b.getElement().textContent === 'Retry loading service centres')!;
    await act(async () => retry.click());
    expect(reload).toHaveBeenCalledTimes(1);
  });

  test('empty: an explicit empty state, no submit', async () => {
    hookState = { options: [], status: 'empty', errorMessage: '', reload };
    const { w } = renderModal();
    await act(async () => w.findDatePicker()!.setInputValue('2026/12/20'));
    expect(screen.getByText('The dealer directory returned no authorised rooftops.')).toBeTruthy();
    expect(w.findSelect()!.isDisabled()).toBe(true);
    expect(scheduleButton(w).isDisabled()).toBe(true);
  });

  test('loading: says so, no submit', () => {
    hookState = { options: [], status: 'loading', errorMessage: '', reload };
    const { w } = renderModal();
    expect(w.findSelect()!.findTrigger().getElement().textContent).toContain('Loading service centres');
    expect(scheduleButton(w).isDisabled()).toBe(true);
  });

  test('ready with a date but no rooftop picked: no submit', async () => {
    const { w } = renderModal();
    await act(async () => w.findDatePicker()!.setInputValue('2026/12/20'));
    expect(scheduleButton(w).isDisabled()).toBe(true);
  });
});

describe('submit books one visit at the picked rooftop', () => {
  test('one POST for two alerts, carrying the rooftop id and name, then one PATCH per alert', async () => {
    const calls = mockFetch();
    const { w, onScheduled } = renderModal();
    await fillAndSubmit(w);
    await waitFor(() => expect(screen.getByText(/Service scheduled successfully/)).toBeTruthy());
    expect(calls.map(c => c.method)).toEqual(['POST', 'PATCH', 'PATCH']);
    const post = calls[0];
    expect(post.url).toBe('http://api/api/v1/service-history');
    // main_api's DMS-backed POST answers 502 without the caller's token.
    expect(post.headers.Authorization).toBe('Bearer t');
    expect(post.body).toMatchObject({
      vehicleId: 'MRDN0000000000004',
      serviceDate: '2026-12-20',
      dealerId: 'D-ATL-02',
      provider: 'Meridian of Atlanta',
      status: 'scheduled',
      category: 'MAINTENANCE_ALERT',
      description: 'flat tire: Tire pressure critically low; check engine light: Check engine light on',
      cost: { estimatedAmount: 200 },
    });
    expect(post.body.serviceDetails.alertIds).toEqual(ALERTS.map(a => a.alertId));
    expect(post.body.serviceDetails.serviceMode).toBe('service-center');
    expect(post.body).not.toHaveProperty('entry');
    expect(calls.slice(1).map(c => decodeURIComponent(c.url.split('/').pop()!))).toEqual(ALERTS.map(a => a.alertId));
    expect(calls.slice(1).map(c => c.headers.Authorization)).toEqual(['Bearer t', 'Bearer t']);
    expect(onScheduled).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Repair order created at Meridian of Atlanta.')).toBeTruthy();
  });

  test('with nothing selected (header Actions → Schedule service) it books one visit from the notes and PATCHes nothing', async () => {
    const calls = mockFetch();
    const { w, onScheduled } = renderModal({ selectedAlerts: [] });
    await act(async () => w.findTextarea()!.setTextareaValue('Annual service'));
    await fillAndSubmit(w);
    await waitFor(() => expect(screen.getByText(/Service scheduled successfully/)).toBeTruthy());
    expect(calls.map(c => c.method)).toEqual(['POST']);
    expect(calls[0].body).toMatchObject({ description: 'Annual service', notes: 'Annual service', category: 'SCHEDULED_SERVICE', dealerId: 'D-ATL-02' });
    expect(calls[0].body.serviceDetails.alertIds).toEqual([]);
    expect(onScheduled).toHaveBeenCalledTimes(1);
  });

  test('notes typed with alerts selected reach the repair order description', async () => {
    const calls = mockFetch();
    const { w } = renderModal({ selectedAlerts: [ALERTS[0]] });
    await act(async () => w.findTextarea()!.setTextareaValue('Key in lockbox'));
    await fillAndSubmit(w);
    await waitFor(() => expect(calls.length).toBeGreaterThan(0));
    expect(calls[0].body.description).toBe('flat tire: Tire pressure critically low. Notes: Key in lockbox');
    expect(calls[0].body.category).toBe('MAINTENANCE_ALERT');
  });

  test('a rooftop picked earlier cannot be submitted while the directory is unavailable', async () => {
    const { w, rerender, props } = renderModal();
    const select = w.findSelect()!;
    await act(async () => select.openDropdown());
    await act(async () => select.selectOptionByValue('D-ATL-02'));
    await act(async () => w.findDatePicker()!.setInputValue('2026/12/20'));
    expect(scheduleButton(w).isDisabled()).toBe(false);
    // Cancel, the directory then fails, and the modal is opened again.
    rerender(<ScheduleServiceModal {...props} visible={false} />);
    hookState = { options: [], status: 'error', errorMessage: 'Dealer directory returned 502.', reload };
    rerender(<ScheduleServiceModal {...props} visible />);
    expect(scheduleButton(w).isDisabled()).toBe(true);
  });

  test('the picked service mode is recorded', async () => {
    const calls = mockFetch();
    const { w } = renderModal();
    await act(async () => w.findRadioGroup()!.findInputByValue('mobile')!.click());
    await fillAndSubmit(w, 'D-NASH-01');
    await waitFor(() => expect(calls.length).toBeGreaterThan(0));
    expect(calls[0].body.serviceDetails.serviceMode).toBe('mobile');
    expect(calls[0].body.dealerId).toBe('D-NASH-01');
  });

  test('a refused booking shows the error, PATCHes nothing and does not report scheduled', async () => {
    const calls = mockFetch(400);
    const { w, onScheduled, onDismiss } = renderModal();
    await fillAndSubmit(w);
    await waitFor(() => expect(screen.getByText(/POST service-history: HTTP 400/)).toBeTruthy());
    expect(calls.map(c => c.method)).toEqual(['POST']);
    expect(onScheduled).not.toHaveBeenCalled();
    expect(onDismiss).not.toHaveBeenCalled();
    expect(screen.queryByText(/Service scheduled successfully/)).toBeNull();
  });

  test('a failed alert PATCH still tells the page the booking exists', async () => {
    mockFetch(201, 404);
    const { onScheduled, w } = renderModal();
    await fillAndSubmit(w);
    await waitFor(() => expect(screen.getByText('Alert status not updated')).toBeTruthy());
    expect(onScheduled).toHaveBeenCalledTimes(1);
  });
});

describe('bookingDescription', () => {
  test('falls back to the notes, then a fixed text, and caps at 500 characters', () => {
    expect(bookingDescription([], 'Annual service')).toBe('Annual service');
    expect(bookingDescription([], '')).toBe('Scheduled service');
    expect(bookingDescription([{ alertType: 'maintenance.flat_tire', severity: 'LOW', message: 'Low' }], 'Call first')).toBe('flat tire: Low. Notes: Call first');
    const long = [{ alertType: 'maintenance.x', severity: 'LOW', message: 'y'.repeat(600) }];
    expect(bookingDescription(long, '')).toHaveLength(500);
  });
});
