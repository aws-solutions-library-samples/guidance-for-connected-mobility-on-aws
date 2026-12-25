// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// issues/2026-10-08-cms-sim-tab-misses-outside-sims: SimLogViewer called /list and /status
// without the caller's token, and the deployed simulation API answers 401 without it, so the
// simulator log stayed empty on every deployed stage.

import React from 'react';
import { act, render, waitFor } from '@testing-library/react';

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({ getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }) }),
}));
vi.mock('@/utils/simulation-config', () => ({
  getSimulationApiUrl: (p: string) => `http://sim/api/simulation${p}`,
}));

import SimLogViewer from '../SimLogViewer';

let originalFetch: typeof globalThis.fetch;
beforeEach(() => {
  originalFetch = globalThis.fetch;
});
afterEach(() => {
  globalThis.fetch = originalFetch;
  vi.useRealTimers();
});

function mockApi() {
  const fetchMock = vi.fn((url: string, _init?: RequestInit) =>
    Promise.resolve(
      String(url).endsWith('/list')
        ? { ok: true, json: () => Promise.resolve({ simulations: [] }) }
        : { ok: true, json: () => Promise.resolve({ status: 'running', output: [{ timestamp: '2026-10-08T10:00:01', message: 'hello' }] }) },
    ),
  );
  globalThis.fetch = fetchMock as unknown as typeof fetch;
  return fetchMock;
}

const callsTo = (m: ReturnType<typeof mockApi>, suffix: string) =>
  m.mock.calls.filter((c) => String(c[0]).endsWith(suffix));

test('the list and the run status are read with the caller\'s auth headers', async () => {
  const fetchMock = mockApi();
  render(<SimLogViewer vehicleId="V-1" vin="VIN-1" simReachable simulationId="sim-1" />);
  await waitFor(() => expect(callsTo(fetchMock, '/status/sim-1').length).toBeGreaterThan(0));
  await waitFor(() => expect(callsTo(fetchMock, '/list').length).toBeGreaterThan(0));
  for (const c of [...callsTo(fetchMock, '/status/sim-1'), ...callsTo(fetchMock, '/list')]) {
    expect((c[1] as RequestInit | undefined)?.headers).toMatchObject({ Authorization: 'Bearer test-token' });
  }
});

test('discoverSims={false} reads the list once and does not poll it', async () => {
  vi.useFakeTimers();
  const fetchMock = mockApi();
  render(<SimLogViewer vehicleId="V-1" vin="VIN-1" simReachable simulationId={null} discoverSims={false} />);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(10000);
  });
  expect(callsTo(fetchMock, '/list').length).toBe(1);
});

test('by default it polls the list while no simulation is named', async () => {
  vi.useFakeTimers();
  const fetchMock = mockApi();
  render(<SimLogViewer vehicleId="V-1" vin="VIN-1" simReachable simulationId={null} />);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(10000);
  });
  expect(callsTo(fetchMock, '/list').length).toBeGreaterThan(1);
});
