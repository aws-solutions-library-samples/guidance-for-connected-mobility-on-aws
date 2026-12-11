// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// issues/2026-12-09-alert-patch-pipe-id-not-decoded: the modal PATCHed each alert to
// SCHEDULED and ignored the answer (fetch doesn't throw on a 404, and the catch was
// empty), so it said "Service scheduled successfully" while a pipe-id alert stayed OPEN.
// It now checks each response, URL-encodes the id, and shows the failure.

import React from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';

vi.mock('@/auth/useAuth', () => ({ useAuth: () => ({ getAuthHeaders: () => ({ Authorization: 'Bearer t' }) }) }));
vi.mock('../../../../auth/useAuth', () => ({ useAuth: () => ({ getAuthHeaders: () => ({ Authorization: 'Bearer t' }) }) }));
vi.mock('../../../../config/api', () => ({ getApiEndpoint: () => 'http://api/' }));
// The roster comes from useDealerOptions (issues/2026-12-09-schedule-service-empty-providers).
vi.mock('../../../../hooks/useDealerOptions', async () => {
  const actual = await vi.importActual<typeof import('../../../../hooks/useDealerOptions')>('../../../../hooks/useDealerOptions');
  return {
    ...actual,
    useDealerOptions: () => ({ options: [{ value: 'sc-1', label: 'Test Service Center', description: '' }], status: 'ready', errorMessage: '', reload: () => {} }),
  };
});

import ScheduleServiceModal, { markAlertsScheduled } from '../ScheduleServiceModal';

const PIPE_ID = 'MRDAZ01S1SR033UKS|1796826709757|C2206|CRITICAL';
const ALERTS = [{ alertId: PIPE_ID, alertType: 'maintenance.flat_tire', severity: 'CRITICAL', message: 'Tire pressure critically low' }];

type Call = { url: string; method: string };

function mockFetch(patchStatus: number | 'throw') {
  const calls: Call[] = [];
  globalThis.fetch = vi.fn((url: string, init?: RequestInit) => {
    const method = init?.method || 'GET';
    calls.push({ url: String(url), method });
    if (method === 'PATCH') {
      if (patchStatus === 'throw') return Promise.reject(new Error('network down'));
      return Promise.resolve({ ok: patchStatus >= 200 && patchStatus < 300, status: patchStatus,
        text: () => Promise.resolve(patchStatus === 404 ? '{"error": "Maintenance alert not found"}' : '{}') });
    }
    return Promise.resolve({ ok: true, status: 201, text: () => Promise.resolve('{}'), json: () => Promise.resolve({}) });
  }) as unknown as typeof fetch;
  return calls;
}

describe('markAlertsScheduled', () => {
  test('a 404 is reported as a failure', async () => {
    mockFetch(404);
    const f = await markAlertsScheduled('http://api/', [{ alertId: PIPE_ID }], {});
    expect(f).toEqual([{ alertId: PIPE_ID, status: 404, detail: '{"error": "Maintenance alert not found"}' }]);
  });

  test('a network error is reported as a failure', async () => {
    mockFetch('throw');
    const f = await markAlertsScheduled('http://api/', [{ alertId: PIPE_ID }], {});
    expect(f).toEqual([{ alertId: PIPE_ID, status: null, detail: 'network down' }]);
  });

  test('a 200 is not a failure, and the id is URL-encoded', async () => {
    const calls = mockFetch(200);
    const f = await markAlertsScheduled('http://api/', [{ alertId: PIPE_ID }, {}], {});
    expect(f).toEqual([]);
    expect(calls).toEqual([{
      url: 'http://api/api/v1/maintenance-alerts/MRDAZ01S1SR033UKS%7C1796826709757%7CC2206%7CCRITICAL',
      method: 'PATCH',
    }]);
  });

  test('one failure does not stop the other alerts', async () => {
    const answers: Record<string, number> = { 'A|1': 404, 'B|2': 200, 'C|3': 500 };
    const calls: string[] = [];
    globalThis.fetch = vi.fn((url: string) => {
      const id = decodeURIComponent(String(url).split('/').pop()!);
      calls.push(id);
      const st = answers[id];
      return Promise.resolve({ ok: st >= 200 && st < 300, status: st, text: () => Promise.resolve(`s${st}`) });
    }) as unknown as typeof fetch;
    const f = await markAlertsScheduled('http://api/', [{ alertId: 'A|1' }, { alertId: 'B|2' }, { alertId: 'C|3' }], {});
    expect(calls).toEqual(['A|1', 'B|2', 'C|3']);
    expect(f).toEqual([
      { alertId: 'A|1', status: 404, detail: 's404' },
      { alertId: 'C|3', status: 500, detail: 's500' },
    ]);
  });
});

async function submit(patchStatus: number) {
  const calls = mockFetch(patchStatus);
  const onDismiss = vi.fn();
  const props = { onDismiss, vehicleId: 'MRDAZ01S1SR033UKS', vin: 'MRDAZ01S1SR033UKS', selectedAlerts: ALERTS };
  const { container, rerender } = render(<ScheduleServiceModal visible {...props} />);
  const w = createWrapper(container.ownerDocument.body);
  const select = w.findSelect()!;
  await act(async () => select.openDropdown());
  await act(async () => select.selectOptionByValue('sc-1'));
  await act(async () => w.findDatePicker()!.setInputValue('2026/12/20'));
  const button = w.findModal()!.findFooter()!.findAllButtons().find(b => b.getElement().textContent === 'Schedule Service')!;
  await act(async () => button.click());
  return { calls, onDismiss, w, rerender, props };
}

describe('ScheduleServiceModal', () => {
  test('a failed alert PATCH shows the failure, not success', async () => {
    const { calls, onDismiss, w } = await submit(404);
    await waitFor(() => expect(screen.getByText('Alert status not updated')).toBeTruthy());
    expect(screen.queryByText(/Service scheduled successfully/)).toBeNull();
    expect(screen.getByText(new RegExp(`${PIPE_ID.replace(/\|/g, '\\|')}: HTTP 404`))).toBeTruthy();
    expect(calls.map(c => c.method)).toEqual(['POST', 'PATCH']);
    expect(onDismiss).not.toHaveBeenCalled();
    const labels = w.findModal()!.findFooter()!.findAllButtons().map(b => b.getElement().textContent);
    expect(labels).toEqual(['Close', 'Service record created']);
  });

  test('closing after a failure calls onDismiss and the next open shows the form again', async () => {
    const { onDismiss, w, rerender, props } = await submit(404);
    await waitFor(() => expect(screen.getByText('Alert status not updated')).toBeTruthy());
    const close = w.findModal()!.findFooter()!.findAllButtons().find(b => b.getElement().textContent === 'Close')!;
    await act(async () => close.click());
    expect(onDismiss).toHaveBeenCalledTimes(1);
    rerender(<ScheduleServiceModal visible={false} {...props} />);
    rerender(<ScheduleServiceModal visible {...props} />);
    expect(screen.queryByText('Alert status not updated')).toBeNull();
    const labels = w.findModal()!.findFooter()!.findAllButtons().map(b => b.getElement().textContent);
    expect(labels).toEqual(['Cancel', 'Schedule Service']);
  });

  test('control: a 200 PATCH shows success', async () => {
    const { calls } = await submit(200);
    await waitFor(() => expect(screen.getByText(/Service scheduled successfully/)).toBeTruthy());
    expect(screen.queryByText('Alert status not updated')).toBeNull();
    expect(calls.map(c => c.method)).toEqual(['POST', 'PATCH']);
  });
});
