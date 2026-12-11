// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// RED-PHASE: RemoteCommandsPanel `disabled` prop tests.
//
// When `disabled={true}` is passed, every command-sending button in the
// Quick Actions palette must be disabled — including buttons that would
// otherwise be enabled by a catalog definition + connected status.
//
// This is the panel half of the capabilities gate: CommandsTab sets
// `disabled={true}` when `capabilities.remoteCommands.enabled !== true`,
// and the panel honours it by disabling all send controls.
//
// RED before implementation: `Props` has no `disabled` field yet, so
// the buttons are enabled (governed only by `!def || !isConnected`).

import React from 'react';
import { render, screen, waitFor, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

// ── Module mocks ────────────────────────────────────────────────────────────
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

// Catalog with all five Quick Action commands fully defined so `def` is truthy
// for every button — the connection gate is the only reason a button would be
// disabled without the `disabled` prop. Using a connected vehicle too so neither
// `!def` nor `!isConnected` fires: the only remaining disabled signal is the prop.
const FULL_OPERATOR_CATALOG = {
  security: [
    { commandName: 'lock_all_doors',        label: 'Lock All Doors',       category: 'security', valueType: 'boolean', responseTimeout: '3000', signalField: 'allDoorsLocked',   vssPath: 'Vehicle.Cabin.Door.IsAllLocked' },
    { commandName: 'remote_start',          label: 'Remote Start',         category: 'security', valueType: 'boolean', responseTimeout: '5000', signalField: 'engineRunning',      vssPath: 'Vehicle.Powertrain.Engine.IsRunning' },
    { commandName: 'find_my_vehicle',       label: 'Find My Vehicle',      category: 'security', valueType: 'boolean', responseTimeout: '3000', signalField: 'locating',           vssPath: 'Vehicle.CurrentLocation' },
    { commandName: 'start_preconditioning', label: 'Pre-Condition Cabin',  category: 'climate',  valueType: 'boolean', responseTimeout: '5000', signalField: 'preconditioning',    vssPath: 'Vehicle.Cabin.HVAC.IsEnabled' },
  ],
};

function makeFetch(catalog: Record<string, unknown[]> = FULL_OPERATOR_CATALOG) {
  return vi.fn().mockImplementation((url: string) => {
    if (typeof url === 'string' && url.includes('/catalog')) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ actuators: catalog }) });
    }
    if (typeof url === 'string' && url.includes('/geofences')) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ geofences: [] }) });
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve({ commands: [] }) });
  });
}

import RemoteCommandsPanel, { QUICK_ACTIONS } from '../RemoteCommandsPanel';

// ── Tests ─────────────────────────────────────────────────────────────────────

// Every test here assigns global.fetch directly; restoreAllMocks can't undo that, so put the
// real one back after each test.
const REAL_FETCH = global.fetch;
afterEach(() => {
  global.fetch = REAL_FETCH;
});

describe('RemoteCommandsPanel — disabled prop', () => {
  beforeEach(() => {
    global.fetch = makeFetch() as unknown as typeof fetch;
  });

  it('all quick action buttons are disabled when disabled=true (connected vehicle, full catalog)', async () => {
    render(
      <RemoteCommandsPanel
        vehicleId="VEH-001"
        connectionStatus="connected"
        disabled={true}
      />,
    );

    // Wait for catalog to load so buttons have their final state.
    // Lock All Doors is the first Quick Action; it serves as the hydration sentinel.
    const lockBtn = await screen.findByRole('button', { name: /^Lock All Doors$/ });

    // RED: `disabled` prop does not exist yet — the button is NOT disabled
    // because both `!def` (false, catalog entry found) and `!isConnected`
    // (false, connected) resolve to enabled.
    expect(lockBtn).toBeDisabled();

    // Assert ALL Quick Action buttons are disabled when `disabled=true`.
    for (const { label } of QUICK_ACTIONS) {
      const btn = screen.getByRole('button', { name: new RegExp(`^${label.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}$`) });
      expect(btn).toBeDisabled();
    }
  });

  it('quick action buttons are NOT disabled when disabled is not passed (default)', async () => {
    render(
      <RemoteCommandsPanel
        vehicleId="VEH-001"
        connectionStatus="connected"
        // disabled omitted — defaults to false/undefined
      />,
    );

    const lockBtn = await screen.findByRole('button', { name: /^Lock All Doors$/ });
    expect(lockBtn).not.toBeDisabled();
  });

  it('quick action buttons are NOT disabled when disabled=false (connected, full catalog)', async () => {
    render(
      <RemoteCommandsPanel
        vehicleId="VEH-001"
        connectionStatus="connected"
        disabled={false}
      />,
    );

    const lockBtn = await screen.findByRole('button', { name: /^Lock All Doors$/ });
    expect(lockBtn).not.toBeDisabled();
  });

  it('when disabled=true, clicking a button sends no POST command request', async () => {
    const fetchSpy = makeFetch();
    global.fetch = fetchSpy as unknown as typeof fetch;

    render(
      <RemoteCommandsPanel
        vehicleId="VEH-001"
        connectionStatus="connected"
        disabled={true}
      />,
    );

    await screen.findByRole('button', { name: /^Lock All Doors$/ });

    // All buttons are disabled so click handlers cannot fire. Verify
    // that no POST to /api/commands/ occurred during or after render.
    const postCalls = (fetchSpy.mock.calls as [string, RequestInit | undefined][]).filter(
      ([url, opts]) => opts?.method === 'POST' && String(url).includes('/api/commands/'),
    );
    expect(postCalls).toHaveLength(0);
  });
});

// ── W2: All Commands table On/Off/Set with disabled=true ─────────────────────
// Clicking every CommandAction button when disabled=true must fire zero POSTs.
// Mutation MA (CommandAction ignores disabled) makes this test FAIL.

import { fireEvent } from '@testing-library/react';
import OEM1RemoteCommandsPanel from '../OEM1RemoteCommandsPanel';
import * as authFetchModule from '@/utils/authFetch';

// Catalog with one boolean, one options, and one numeric command so all three
// CommandAction branches (On/Off, Select+Set, Input+Set) can be tested.
const ALL_COMMANDS_CATALOG = {
  climate: [
    {
      commandName: 'climate_on', label: 'Climate On/Off', category: 'climate',
      valueType: 'boolean', responseTimeout: '5000', signalField: 'climateOn', vssPath: 'Vehicle.HVAC.IsEnabled',
    },
  ],
  lights: [
    {
      commandName: 'light_mode', label: 'Light Mode', category: 'lights',
      valueType: 'options', options: ['Off', 'Low', 'High'], responseTimeout: '3000',
      signalField: 'lightMode', vssPath: 'Vehicle.Body.Lights.Mode',
    },
  ],
  security: [
    {
      commandName: 'lock_all_doors', label: 'Lock All Doors', category: 'security',
      valueType: 'boolean', responseTimeout: '3000', signalField: 'allDoorsLocked',
      vssPath: 'Vehicle.Cabin.Door.IsAllLocked',
    },
    {
      commandName: 'speed_limit', label: 'Speed Limit', category: 'security',
      valueType: 'number', min: 0, max: 200, unit: 'km/h', responseTimeout: '5000',
      signalField: 'speedLimit', vssPath: 'Vehicle.Speed.Limit',
    },
  ],
};

describe('RemoteCommandsPanel — W2: All Commands table with disabled=true', () => {
  afterEach(() => vi.restoreAllMocks());

  it('clicking boolean On/Off buttons fires no POST when disabled=true', async () => {
    const fetchSpy = vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      if (String(url).includes('/catalog')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ actuators: ALL_COMMANDS_CATALOG }) });
      }
      if (String(url).includes('/geofences')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ geofences: [] }) });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ commands: [] }) });
    });
    global.fetch = fetchSpy as unknown as typeof fetch;

    render(
      <RemoteCommandsPanel
        vehicleId="VEH-W2"
        connectionStatus="connected"
        disabled={true}
      />,
    );

    // Wait for catalog to load (boolean command renders On + Off buttons).
    await screen.findByRole('button', { name: /^On$/ });

    // Click every On, Off, and Set button in the All Commands table.
    for (const btn of screen.queryAllByRole('button', { name: /^(On|Off|Set)$/ })) {
      fireEvent.click(btn);
    }

    await new Promise((r) => setTimeout(r, 30));

    const postCalls = fetchSpy.mock.calls.filter(
      (args) =>
        (args[1] as RequestInit | undefined)?.method === 'POST' &&
        String(args[0]).includes('/api/commands/'),
    );
    // MA mutation: ignoring disabled sends the command → postCalls.length > 0 → FAIL
    expect(postCalls).toHaveLength(0);
  });

  // Command History is a read: it stays usable on a car that isn't sending live data.
  it('Command History Refresh stays enabled when disabled=true, and clicking it reads the history', async () => {
    const fetchSpy = makeFetch();
    global.fetch = fetchSpy as unknown as typeof fetch;
    render(<RemoteCommandsPanel vehicleId="VEH-HIST" connectionStatus="connected" disabled={true} />);
    // The Command History header's own Refresh: walk up from its heading to the first ancestor
    // holding a Refresh button (other panels on the page carry their own).
    let scope: HTMLElement | null = await screen.findByText('Command History');
    while (scope && within(scope).queryAllByRole('button', { name: /^Refresh$/ }).length === 0) scope = scope.parentElement;
    expect(scope).not.toBeNull();
    const refresh = within(scope!).getByRole('button', { name: /^Refresh$/ });
    expect(refresh).not.toBeDisabled();
    const historyReads = () =>
      fetchSpy.mock.calls.filter((args) => String(args[0]).endsWith('/api/commands/VEH-HIST?limit=50')).length;
    const before = historyReads();
    fireEvent.click(refresh);
    await waitFor(() => expect(historyReads()).toBe(before + 1));
  });
});

// ── W2: OEM1 panel real-render with disabled=true ────────────────────────────
// Clicking OEM1 Lock/Unlock/Start/Stop with disabled=true must fire no POST.
// Mutation MB (OEM1 panel ignores disabled) makes this test FAIL.

describe('OEM1RemoteCommandsPanel — W2: disabled=true sends no command', () => {
  afterEach(() => vi.restoreAllMocks());

  it('clicking every OEM1 button fires no authFetch POST when disabled=true', async () => {
    const authFetchSpy = vi.spyOn(authFetchModule, 'authFetch').mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({ results: [{}] }),
    } as Response);

    render(<OEM1RemoteCommandsPanel vin="WVW-OEM1-TEST" disabled={true} />);

    // All four OEM1 command buttons should be present (they are rendered regardless).
    const buttons = screen.getAllByRole('button').filter(
      (b) => ['Lock', 'Unlock', 'Remote Start', 'Remote Stop'].includes(b.textContent?.trim() ?? ''),
    );
    expect(buttons.length).toBeGreaterThanOrEqual(4);

    // Click every button.
    for (const btn of buttons) {
      fireEvent.click(btn);
    }

    await new Promise((r) => setTimeout(r, 30));

    // MB mutation: onClick fires without disabled guard → authFetch POST is called → FAIL
    const postCalls = authFetchSpy.mock.calls.filter(
      ([_url, opts]) => opts?.method === 'POST',
    );
    expect(postCalls).toHaveLength(0);
  });

  it('OEM1 panel: command buttons are aria-disabled when disabled=true', () => {
    vi.spyOn(authFetchModule, 'authFetch').mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({}),
    } as Response);

    render(<OEM1RemoteCommandsPanel vin="WVW-OEM1-GATE" disabled={true} />);

    const lockBtn = screen.getByRole('button', { name: /Lock/ });
    // disabled=true → the button must be disabled (either native or aria-disabled).
    const isDisab = lockBtn.hasAttribute('disabled') || lockBtn.getAttribute('aria-disabled') === 'true';
    expect(isDisab).toBe(true);
  });
});
