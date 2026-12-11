// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia, Task 6.4: Move fleet. The modal offers
// only fleets the caller may move into, sends exactly the fleet change, and never
// reports success on a refusal.

import React from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';

const authFetch = vi.fn();
vi.mock('@/utils/authFetch', () => ({ authFetch: (...a: unknown[]) => authFetch(...a) }));
vi.mock('@/config/api', () => ({ getRuntimeConfig: () => ({ apiEndpoint: 'https://api.example.com/' }) }));

import MoveFleetModal from '../MoveFleetModal';

const FLEETS = { fleets: [
  { fleetId: 'FLEET-A', fleetName: 'Fleet A' },
  { fleetId: 'FLEET-B', fleetName: 'Fleet B' },
  { fleetId: 'FLEET-C', fleetName: 'Fleet C' },
  // S6 (cycle 10b): main_api POST /fleets stores the key as `name`, not `fleetName`.
  // This entry tests the label fallback so a fleet with only `name` shows the right label.
  { fleetId: 'FLEET-D', name: 'Fleet D' },
] };

function serve(put: { ok: boolean; status: number; body: unknown } = { ok: true, status: 200, body: {} }, fleetsOk = true) {
  authFetch.mockImplementation((url: string, init?: RequestInit) => {
    if (init?.method === 'PUT') return Promise.resolve({ ok: put.ok, status: put.status, json: () => Promise.resolve(put.body) });
    return Promise.resolve({ ok: fleetsOk, status: fleetsOk ? 200 : 500, json: () => Promise.resolve(fleetsOk ? FLEETS : { error: 'x' }) });
  });
}

async function open(allowed: string[] | null, onSuccess = vi.fn()) {
  render(
    <MoveFleetModal visible vehicleId="VEH-1" currentFleetId="FLEET-A" allowedTargetFleetIds={allowed} onDismiss={vi.fn()} onSuccess={onSuccess} />,
  );
  await waitFor(() => expect(authFetch).toHaveBeenCalled());
  return onSuccess;
}

function selectWrapper() {
  return createWrapper(document.body).findSelect()!;
}

async function options(): Promise<string[]> {
  await waitFor(() => expect(screen.queryByText('Loading fleets…')).toBeNull());
  await act(async () => {
    selectWrapper().openDropdown();
  });
  return (selectWrapper().findDropdown().findOptions() ?? []).map((o) => o.getElement().textContent || '');
}

async function choose(label: string) {
  const labels = await options();
  await act(async () => {
    selectWrapper().selectOption(labels.indexOf(label) + 1);
  });
}

beforeEach(() => authFetch.mockReset());

test('platform-admin: every fleet but the current one', async () => {
  serve();
  await open(null);
  expect(await options()).toEqual(['Fleet B', 'Fleet C', 'Fleet D']);
});

test('operator: only fleets they hold, never the current one', async () => {
  serve();
  await open(['FLEET-A', 'FLEET-C']);
  expect(await options()).toEqual(['Fleet C']);
});

test('operator with no other fleet is told so, with no target to pick', async () => {
  serve();
  await open(['FLEET-A']);
  await waitFor(() => expect(screen.getByTestId('move-fleet-none')).toBeInTheDocument());
  expect(screen.getByTestId('move-fleet-submit').querySelector('button') ?? screen.getByTestId('move-fleet-submit')).toBeDisabled();
});

test('a failed fleet list is its own state, not an empty list', async () => {
  serve(undefined, false);
  await open(null);
  await waitFor(() => expect(screen.getByTestId('move-fleet-fleets-error')).toBeInTheDocument());
  expect(screen.queryByTestId('move-fleet-none')).toBeNull();
});

test('submit sends exactly the fleet change to the vehicle', async () => {
  serve();
  const onSuccess = await open(null);
  await choose('Fleet B');
  await act(async () => {
    fireEvent.click(screen.getByText('Move to fleet'));
  });
  const put = authFetch.mock.calls.find((c) => c[1]?.method === 'PUT');
  expect(put?.[0]).toBe('https://api.example.com/api/v1/vehicles/VEH-1');
  expect(JSON.parse(String(put?.[1]?.body))).toEqual({ entry: { fleetId: 'FLEET-B' } });
  await waitFor(() => expect(onSuccess).toHaveBeenCalledTimes(1));
});

test("a 403 shows the server's refusal and never reports success", async () => {
  serve({ ok: false, status: 403, body: { error: 'Access denied to this fleet' } });
  const onSuccess = await open(null);
  await choose('Fleet C');
  await act(async () => {
    fireEvent.click(screen.getByText('Move to fleet'));
  });
  await waitFor(() => expect(screen.getByTestId('move-fleet-error').textContent).toContain('Access denied to this fleet'));
  expect(onSuccess).not.toHaveBeenCalled();
});

// S6 (review cycle 10b): fleet rows store `name`, not `fleetName` (main_api POST /fleets).
// The modal must fall back to `name` when `fleetName` is absent, so Fleet D shows correctly.
test("uses fleet name field as fallback label when fleetName is absent", async () => {
  serve();
  await open(null);
  const labels = await options();
  // Fleet D has only `name: 'Fleet D'` — no `fleetName`.
  expect(labels).toContain('Fleet D');
  expect(labels).not.toContain('FLEET-D'); // fleetId must not bleed into label
});
