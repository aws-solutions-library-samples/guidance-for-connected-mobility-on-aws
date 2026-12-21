// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// The DTC table's live controls on a car that isn't sending live data (issue
// 2026-10-21-vehicle-page-no-tire-pressure): visible to a writer, disabled with the reason,
// and a click sends nothing. Fault history and Mark cleared stay usable.

import React from 'react';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({
    getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }),
    user: { groups: ['fleet-operator'], roles: ['fleet-operator'] },
  }),
}));
vi.mock('@/config/api', () => ({
  getApiEndpoint: () => 'http://localhost/',
  getRuntimeConfig: () => ({ apiEndpoint: 'http://localhost/' }),
}));
vi.mock('@/utils/simulation-config', () => ({
  getSimulationApiUrl: (path: string) => `http://localhost/api/simulation${path}`,
  getSimulationApiBase: () => 'http://localhost',
  getSimulationMode: () => 'local',
  isCloudSimAvailable: () => false,
  setSimulationMode: () => {},
}));

import VehicleDTCsTable, { NOT_LIVE_CONTROL_REASON } from '../VehicleDTCsTable';

const ROW = {
  vehicleId: 'V1',
  timestamp: 1_700_000_000_000,
  dtcId: 'dtc-live-1',
  code: 'P0217',
  status: 'ACTIVE',
  severity: 'HIGH',
  system: 'Engine',
  description: 'Coolant over temp',
  firstSeenAt: 1_700_000_000_000,
  lastSeenAt: 1_700_000_100_000,
  occurrenceCount: 1,
  relatedServiceId: '',
  source: 'flink-maintenance-processor',
};

let calls: Array<{ url: string; method: string }> = [];
beforeEach(() => {
  calls = [];
  vi.spyOn(global, 'fetch').mockImplementation((url: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ url: String(url), method: (init?.method || 'GET').toUpperCase() });
    if (String(url).includes('/dtcs')) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ dtcs: [ROW], total: 1 }) } as Response);
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve({}) } as Response);
  });
});
afterEach(() => vi.restoreAllMocks());

// A Cloudscape button with a disabledReason is aria-disabled (still focusable so the reason
// can be read); a link-variant button takes no reason and is natively disabled. Either way
// it can't be used.
const isDisabled = (el: HTMLElement) => el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true';

const LIVE_LABELS = ['Read DTCs', 'Full Scan', 'Set fault on vehicle', 'Clear faults on vehicle'];

async function renderTable(liveActions: boolean) {
  render(
    <VehicleDTCsTable vehicleId="V1" canWrite={true} connectionStatus="connected" liveActions={liveActions} />,
  );
  await waitFor(() => expect(screen.getByText('P0217')).toBeInTheDocument());
}

test('not live: every live control is shown, disabled, and states the reason', async () => {
  await renderTable(false);
  for (const label of LIVE_LABELS) {
    const btn = screen.getByRole('button', { name: label });
    expect(btn).toHaveAttribute('aria-disabled', 'true');
    expect(isDisabled(btn)).toBe(true);
  }
  const clear = screen.getByTestId('clear-dtc-btn-dtc-live-1');
  expect(isDisabled(clear)).toBe(true);
  // Cloudscape renders disabledReason as an off-screen description of the button.
  expect(document.body.textContent).toContain(NOT_LIVE_CONTROL_REASON);
});

test('not live: clicking a live control sends no request to the vehicle', async () => {
  await renderTable(false);
  const before = calls.length;
  for (const label of LIVE_LABELS) fireEvent.click(screen.getByRole('button', { name: label }));
  fireEvent.click(screen.getByTestId('clear-dtc-btn-dtc-live-1'));
  await new Promise((r) => setTimeout(r, 50));
  expect(calls.slice(before).filter((c) => c.method !== 'GET')).toEqual([]);
  expect(screen.queryByRole('dialog')).toBeNull();
});

test('live: the same controls are enabled', async () => {
  await renderTable(true);
  for (const label of ['Read DTCs', 'Full Scan', 'Set fault on vehicle']) {
    expect(isDisabled(screen.getByRole('button', { name: label }))).toBe(false);
  }
  expect(isDisabled(screen.getByTestId('clear-dtc-btn-dtc-live-1'))).toBe(false);
  expect(document.body.textContent).not.toContain(NOT_LIVE_CONTROL_REASON);
});

// ── W3: history actions stay usable when liveActions=false ──────────────────
// Mark cleared (PATCH) and Schedule service (modal trigger) must remain enabled
// even when liveActions=false — they are history actions, not live commands.
// Mutation MD (disabled={notLive || inFlight}) makes the Mark cleared assertion FAIL.

test('W3: Mark cleared button is enabled when liveActions=false', async () => {
  await renderTable(false);

  // The Mark cleared button is an inline-icon button with ariaLabel "Mark cleared".
  const markClearedBtn = screen.getByRole('button', { name: 'Mark cleared' });
  // MD mutation: disabled={notLive || inFlight} → disabled when liveActions=false → FAIL
  expect(markClearedBtn).not.toBeDisabled();
  expect(markClearedBtn).not.toHaveAttribute('aria-disabled', 'true');
});

test('W3: clicking Mark cleared fires a PATCH request when liveActions=false', async () => {
  await renderTable(false);

  const before = calls.length;
  fireEvent.click(screen.getByRole('button', { name: 'Mark cleared' }));
  await new Promise((r) => setTimeout(r, 80));

  const patches = calls.slice(before).filter((c) => c.method === 'PATCH');
  // MD mutation: button disabled → click swallowed → no PATCH → FAIL
  expect(patches.length).toBeGreaterThanOrEqual(1);
});

test('W3: Schedule service button is enabled when liveActions=false', async () => {
  await renderTable(false);
  // The Schedule service button is an inline-icon calendar button, ariaLabel "Schedule service".
  const schedBtn = screen.getByRole('button', { name: 'Schedule service' });
  expect(schedBtn).not.toBeDisabled();
  expect(schedBtn).not.toHaveAttribute('aria-disabled', 'true');
});
