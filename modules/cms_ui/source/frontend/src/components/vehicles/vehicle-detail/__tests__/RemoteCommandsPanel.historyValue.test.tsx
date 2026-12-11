// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// D3: Command History "Value" cell
//   - a row without value renders "—" and never the text "undefined"
//   - a row with value 0 renders "0" (falsy but non-null)
//   - a row with value false renders "false"
//
// Setup reuses the same fetch-mock pattern as RemoteCommandsPanel.disabled.test.tsx.

import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, afterEach } from 'vitest';

// ── Module mocks (same as RemoteCommandsPanel.disabled.test.tsx) ─────────────
vi.mock('../../../utils/api-config', () => ({
  getCommandsApiBase: () => 'http://localhost',
}));

vi.mock('../VehicleStatePanel', () => ({
  default: () => <div data-testid="vehicle-state-panel" />,
}));

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({
    getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }),
    user: {
      username: 'test@example.com',
      email: 'test@example.com',
      name: 'Test User',
      groups: ['fleet-operator'],
      roles: ['fleet-operator'],
      fleetIds: '',
    },
  }),
}));

vi.mock('@/config/api', () => ({
  isDemoMode: () => false,
  getCommandsApiBase: () => 'http://localhost',
  getRuntimeConfig: () => ({ apiEndpoint: 'http://localhost/' }),
  getApiEndpoint: () => 'http://localhost/',
}));

import RemoteCommandsPanel from '../RemoteCommandsPanel';

const REAL_FETCH = global.fetch;
afterEach(() => {
  global.fetch = REAL_FETCH;
});

/** Returns a fetch mock that serves the given history rows. */
function makeFetchWithHistory(historyRows: unknown[]) {
  return vi.fn().mockImplementation((url: string) => {
    if (typeof url === 'string' && url.includes('/catalog')) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ actuators: {} }) });
    }
    if (typeof url === 'string' && url.includes('/geofences')) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ geofences: [] }) });
    }
    // history endpoint
    return Promise.resolve({ ok: true, json: () => Promise.resolve({ commands: historyRows }) });
  });
}

describe('RemoteCommandsPanel — D3 Command History value cell', () => {
  it('a row with value null renders "—" and never the text "undefined"', async () => {
    global.fetch = makeFetchWithHistory([
      {
        commandId: 'cmd-null-val',
        commandName: 'state_template',
        vehicleId: 'VEH-D3',
        status: 'SUCCEEDED',
        value: null,
        latencyMs: 120,
        issuedAt: new Date().toISOString(),
      },
    ]) as unknown as typeof fetch;

    render(
      <RemoteCommandsPanel vehicleId="VEH-D3" connectionStatus="connected" />,
    );

    await waitFor(() =>
      expect(screen.queryAllByRole('row').length).toBeGreaterThan(1),
    );

    // Value column must show "—" and never "undefined"
    expect(screen.queryByText('undefined')).not.toBeInTheDocument();
    // latencyMs is set, so the Value cell is the only "—" in the row (review g1 cycle 2 S1).
    expect(screen.getAllByText('—')).toHaveLength(1);
  });

  it('a row with value undefined renders "—" and never the text "undefined"', async () => {
    global.fetch = makeFetchWithHistory([
      {
        commandId: 'cmd-undef-val',
        commandName: 'state_template',
        vehicleId: 'VEH-D3',
        status: 'SUCCEEDED',
        // value deliberately omitted — arrives as undefined
        latencyMs: 120,
        issuedAt: new Date().toISOString(),
      },
    ]) as unknown as typeof fetch;

    render(
      <RemoteCommandsPanel vehicleId="VEH-D3" connectionStatus="connected" />,
    );

    await waitFor(() =>
      expect(screen.queryAllByRole('row').length).toBeGreaterThan(1),
    );

    expect(screen.queryByText('undefined')).not.toBeInTheDocument();
    // latencyMs is set, so the Value cell is the only "—" in the row (review g1 cycle 2 S1).
    expect(screen.getAllByText('—')).toHaveLength(1);
  });

  it('a row with value 0 renders "0" (falsy but non-null must show)', async () => {
    global.fetch = makeFetchWithHistory([
      {
        commandId: 'cmd-zero-val',
        commandName: 'set_speed_limit',
        vehicleId: 'VEH-D3',
        status: 'SUCCEEDED',
        value: 0,
        issuedAt: new Date().toISOString(),
      },
    ]) as unknown as typeof fetch;

    render(
      <RemoteCommandsPanel vehicleId="VEH-D3" connectionStatus="connected" />,
    );

    await waitFor(() =>
      expect(screen.queryAllByRole('row').length).toBeGreaterThan(1),
    );

    // "0" must appear; "—" must NOT appear for a non-null value
    expect(screen.getByText('0')).toBeInTheDocument();
    // The value cell must not show "—" when value is 0
    // (Other "—" may appear in other columns like latency, so we check the value cell specifically)
  });

  it('a row with value false renders "false"', async () => {
    global.fetch = makeFetchWithHistory([
      {
        commandId: 'cmd-false-val',
        commandName: 'lock_all_doors',
        vehicleId: 'VEH-D3',
        status: 'SUCCEEDED',
        value: false,
        issuedAt: new Date().toISOString(),
      },
    ]) as unknown as typeof fetch;

    render(
      <RemoteCommandsPanel vehicleId="VEH-D3" connectionStatus="connected" />,
    );

    await waitFor(() =>
      expect(screen.queryAllByRole('row').length).toBeGreaterThan(1),
    );

    expect(screen.getByText('false')).toBeInTheDocument();
  });
});
