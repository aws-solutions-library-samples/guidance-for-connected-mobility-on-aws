// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// The shared simulation-agent hook (Simulation tab + Actions menu). The stop must name the vehicle:
// without `vehicleId` the API stops every task in the cluster
// (issues/2026-10-22-stop-agent-stops-every-agent).

import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../../../auth/useAuth', () => ({
  useAuth: () => ({ getAuthHeaders: AUTH }),
}));
vi.mock('../../../../utils/simulation-config', () => ({
  getSimulationApiBase: () => 'http://sim.test',
  getSimulationMode: () => 'local',
}));

const AUTH = () => ({ Authorization: 'Bearer test-token' });

import { AGENT_STATUS_POLL_MS, useSimulationAgent } from '../useSimulationAgent';

type Call = { url: string; method: string; body: unknown; auth: string | undefined };
let calls: Call[] = [];
let statusReply: () => Promise<Response>;
let actionReply: () => Promise<Response>;
const REAL_FETCH = global.fetch;

const json = (status: number, body: unknown) =>
  Promise.resolve({ ok: status < 400, status, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) } as Response);

beforeEach(() => {
  calls = [];
  statusReply = () => json(200, { agents: [] });
  actionReply = () => json(200, { success: true });
  global.fetch = vi.fn((url: RequestInfo | URL, init?: RequestInit) => {
    const headers = (init?.headers || {}) as Record<string, string>;
    calls.push({
      url: String(url),
      method: (init?.method || 'GET').toUpperCase(),
      body: init?.body ? JSON.parse(String(init.body)) : undefined,
      auth: headers.Authorization,
    });
    return String(url).endsWith('/agent/status') ? statusReply() : actionReply();
  }) as unknown as typeof fetch;
});
afterEach(() => {
  global.fetch = REAL_FETCH;
});

const render = (enabled = true) =>
  renderHook(() => useSimulationAgent({ vin: 'VIN-1', vehicleId: 'VEH-1', enabled }));

describe('useSimulationAgent', () => {
  it('reads the agent status with auth headers and reports the simulator reachable', async () => {
    const { result } = render();
    expect(result.current.simulator).toBe('checking');
    await waitFor(() => expect(result.current.simulator).toBe('reachable'));
    expect(calls[0]).toMatchObject({ url: 'http://sim.test/api/simulation/agent/status', method: 'GET', auth: 'Bearer test-token' });
    expect(result.current.running).toBe(false);
  });

  it('a running agent for this VIN reads as running; another VIN does not', async () => {
    statusReply = () => json(200, { agents: [{ vin: 'OTHER', status: 'RUNNING' }, { vehicleName: 'VIN-1', status: 'PENDING' }] });
    const { result } = render();
    await waitFor(() => expect(result.current.running).toBe(true));
    statusReply = () => json(200, { agents: [{ vin: 'OTHER', status: 'RUNNING' }] });
    const other = render();
    await waitFor(() => expect(other.result.current.simulator).toBe('reachable'));
    expect(other.result.current.running).toBe(false);
  });

  it('a failed status read reports the simulator offline', async () => {
    statusReply = () => json(503, {});
    const { result } = render();
    await waitFor(() => expect(result.current.simulator).toBe('offline'));
  });

  it('polls nothing when disabled', async () => {
    const { result } = render(false);
    await act(async () => {});
    expect(calls).toEqual([]);
    expect(result.current.simulator).toBe('checking');
  });

  it('start sends {vin, vehicleId} with auth headers and flips to running', async () => {
    const { result } = render();
    await waitFor(() => expect(result.current.simulator).toBe('reachable'));
    await act(async () => { await result.current.toggle(); });
    const post = calls.filter((c) => c.method === 'POST');
    expect(post).toEqual([{ url: 'http://sim.test/api/simulation/agent/start', method: 'POST', body: { vin: 'VIN-1', vehicleId: 'VEH-1' }, auth: 'Bearer test-token' }]);
    expect(result.current.running).toBe(true);
  });

  it('stop names the vehicle ({vin, vehicleId}), never the cluster-wide form', async () => {
    statusReply = () => json(200, { agents: [{ vin: 'VIN-1', status: 'RUNNING' }] });
    const { result } = render();
    await waitFor(() => expect(result.current.running).toBe(true));
    await act(async () => { await result.current.toggle(); });
    const post = calls.filter((c) => c.method === 'POST');
    expect(post).toEqual([{ url: 'http://sim.test/api/simulation/agent/stop', method: 'POST', body: { vin: 'VIN-1', vehicleId: 'VEH-1' }, auth: 'Bearer test-token' }]);
    expect(result.current.running).toBe(false);
  });

  it('a refusal is shown as an error and the state does not flip', async () => {
    actionReply = () => json(403, { error: 'Forbidden' });
    const { result } = render();
    await waitFor(() => expect(result.current.simulator).toBe('reachable'));
    await act(async () => { await result.current.toggle(); });
    expect(result.current.running).toBe(false);
    expect(result.current.error).toBeTruthy();
    act(() => result.current.clearError());
    expect(result.current.error).toBeNull();
  });

  it('an unreachable simulation service on start says so', async () => {
    actionReply = () => Promise.reject(new TypeError('fetch failed'));
    const { result } = render();
    await waitFor(() => expect(result.current.simulator).toBe('reachable'));
    await act(async () => { await result.current.toggle(); });
    expect(result.current.error).toBe('Cannot reach the simulation service.');
  });

  // Review cycle 1 (Start/Stop agent) W2: the page component is reused across vehicles.
  it('a new vehicle starts clean: no carried running state, error or simulator answer, and a fresh read', async () => {
    statusReply = () => json(200, { agents: [{ vin: 'VIN-1', status: 'RUNNING' }] });
    actionReply = () => json(403, { error: 'Forbidden' });
    const { result, rerender } = renderHook((p: { vin: string; vehicleId: string }) =>
      useSimulationAgent({ ...p, enabled: true }), { initialProps: { vin: 'VIN-1', vehicleId: 'VEH-1' } });
    await waitFor(() => expect(result.current.running).toBe(true));
    await act(async () => { await result.current.toggle(); });
    expect(result.current.error).toBeTruthy();

    let release!: () => void;
    statusReply = () => new Promise<Response>((r) => { release = () => r(json(200, { agents: [] }) as unknown as Response); });
    const before = calls.filter((c) => c.url.endsWith('/agent/status')).length;
    rerender({ vin: 'VIN-2', vehicleId: 'VEH-2' });
    expect(result.current.running).toBe(false);
    expect(result.current.error).toBeNull();
    expect(result.current.simulator).toBe('checking');
    expect(calls.filter((c) => c.url.endsWith('/agent/status')).length).toBe(before + 1);
    await act(async () => { release(); });
    await waitFor(() => expect(result.current.simulator).toBe('reachable'));
  });

  it('a start still in flight for the previous vehicle does not flip the new one', async () => {
    let finish!: () => void;
    actionReply = () => new Promise<Response>((r) => { finish = () => r(json(200, { success: true }) as unknown as Response); });
    const { result, rerender } = renderHook((p: { vin: string; vehicleId: string }) =>
      useSimulationAgent({ ...p, enabled: true }), { initialProps: { vin: 'VIN-1', vehicleId: 'VEH-1' } });
    await waitFor(() => expect(result.current.simulator).toBe('reachable'));
    let pending!: Promise<void>;
    act(() => { pending = result.current.toggle(); });
    expect(result.current.loading).toBe(true);
    // The new car's status read never answers, so only the old car's start could flip `running`.
    statusReply = () => new Promise<Response>(() => {});
    rerender({ vin: 'VIN-2', vehicleId: 'VEH-2' });
    expect(result.current.loading).toBe(false);
    await act(async () => { finish(); await pending; });
    expect(result.current.running).toBe(false);
    expect(result.current.loading).toBe(false);
  });

  // Review cycle 2 W2: a failed answer for the previous car is dropped too, not only a successful one.
  it.each([
    ['refused (403)', () => json(403, { error: 'Forbidden' })],
    ['unreachable (network error)', () => Promise.reject(new TypeError('fetch failed'))],
  ] as const)('a start for the previous vehicle that comes back %s shows no error on the new one', async (_name, answer) => {
    let finish!: () => void;
    actionReply = () => new Promise<Response>((resolve, reject) => {
      finish = () => { (answer() as Promise<Response>).then(resolve, reject); };
    });
    const { result, rerender } = renderHook((p: { vin: string; vehicleId: string }) =>
      useSimulationAgent({ ...p, enabled: true }), { initialProps: { vin: 'VIN-1', vehicleId: 'VEH-1' } });
    await waitFor(() => expect(result.current.simulator).toBe('reachable'));
    let pending!: Promise<void>;
    act(() => { pending = result.current.toggle(); });
    rerender({ vin: 'VIN-2', vehicleId: 'VEH-2' });
    await act(async () => { finish(); await pending; });
    expect(result.current.error).toBeNull();
    expect(result.current.loading).toBe(false);
  });

  it('a new vehicle id for the same VIN reads the status again at once', async () => {
    const { result, rerender } = renderHook((p: { vehicleId: string }) =>
      useSimulationAgent({ vin: 'VIN-1', vehicleId: p.vehicleId, enabled: true }), { initialProps: { vehicleId: 'VEH-1' } });
    await waitFor(() => expect(result.current.simulator).toBe('reachable'));
    const before = calls.filter((c) => c.url.endsWith('/agent/status')).length;
    rerender({ vehicleId: 'VEH-9' });
    expect(calls.filter((c) => c.url.endsWith('/agent/status')).length).toBe(before + 1);
    await waitFor(() => expect(result.current.simulator).toBe('reachable'));
  });

  it('refuses, with no request, when the vehicle id is empty (an empty id is the cluster-wide stop)', async () => {
    const { result } = renderHook(() => useSimulationAgent({ vin: 'VIN-1', vehicleId: '', enabled: true }));
    await waitFor(() => expect(result.current.simulator).toBe('reachable'));
    await act(async () => { await result.current.toggle(); });
    expect(calls.filter((c) => c.method === 'POST')).toEqual([]);
    expect(result.current.error).toMatch(/no VIN or id/);
  });

  it('after the simulator has answered, a bad reply keeps the last state', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      statusReply = () => json(200, { agents: [{ vin: 'VIN-1', status: 'RUNNING' }] });
      const { result } = render();
      await waitFor(() => expect(result.current.running).toBe(true));
      statusReply = () => json(503, {});
      const before = calls.length;
      await act(async () => { vi.advanceTimersByTime(AGENT_STATUS_POLL_MS); });
      await waitFor(() => expect(calls.length).toBe(before + 1));
      await act(async () => {});
      expect(result.current.simulator).toBe('reachable');
      expect(result.current.running).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it('a hidden page does not poll, and reads again when it is shown', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const hidden = vi.spyOn(document, 'hidden', 'get');
    try {
      hidden.mockReturnValue(false);
      const { result } = render();
      await waitFor(() => expect(result.current.simulator).toBe('reachable'));
      const before = calls.length;
      hidden.mockReturnValue(true);
      await act(async () => { vi.advanceTimersByTime(AGENT_STATUS_POLL_MS * 3); });
      expect(calls.length).toBe(before);
      hidden.mockReturnValue(false);
      await act(async () => { document.dispatchEvent(new Event('visibilitychange')); });
      expect(calls.length).toBe(before + 1);
    } finally {
      hidden.mockRestore();
      vi.useRealTimers();
    }
  });
});
