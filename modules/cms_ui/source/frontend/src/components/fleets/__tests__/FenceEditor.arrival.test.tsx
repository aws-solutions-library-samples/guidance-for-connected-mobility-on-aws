// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/**
 * The Fence editor offers "Not arriving by (one car only)" since geofencing Group 7 made the engine
 * evaluate `arrival` rules (T7.1, live-checked by T7.5). It's enabled only for a one-car fence; a
 * fence that already carries one shows it, so editing that fence neither hides nor silently drops it.
 */
import React from 'react';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import FenceEditor, { ARRIVAL_RULE_OFFERED, offeredRuleTypes, type StoredFence } from '../vehicle-map/FenceEditor';

const ARRIVAL_LABEL = 'Not arriving by (one car only)';

function renderEditor(existing: StoredFence | null) {
  return render(
    <FenceEditor commandsApiBase="https://cmd.example.invalid" fleetId="fleet-a" vehicles={[{ id: 'VEH-1', label: 'VEH-1' }]}
      existing={existing} onSaved={() => {}} onCancel={() => {}} />,
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function arrivalInput(): HTMLInputElement {
  const label = screen.getByText(ARRIVAL_LABEL).closest('label') ?? screen.getByText(ARRIVAL_LABEL).parentElement!;
  const input = label.querySelector('input[type="checkbox"]') as HTMLInputElement | null
    ?? (label.parentElement!.querySelector('input[type="checkbox"]') as HTMLInputElement);
  return input;
}

describe('arrival rule offer', () => {
  it('is on since Group 7', () => {
    expect(ARRIVAL_RULE_OFFERED).toBe(true);
  });

  it('offers every rule type, arrival included, for a new fence', () => {
    expect(offeredRuleTypes(undefined)).toEqual(['enter', 'exit', 'dwell', 'speed', 'arrival']);
    expect(offeredRuleTypes([{ type: 'exit' }])).toEqual(['enter', 'exit', 'dwell', 'speed', 'arrival']);
  });

  it('keeps arrival for a fence that already has one', () => {
    expect(offeredRuleTypes([{ type: 'arrival', days: ['MON'], start: '08:00', end: '09:00' }])).toContain('arrival');
    // Arrival among other rules and not first (review cycle 3 W1: `.every` / first-rule mutants).
    expect(offeredRuleTypes([{ type: 'exit' }, { type: 'arrival', days: ['MON'], start: '08:00', end: '09:00' }])).toContain('arrival');
  });

  it('a new fence: the editor shows the arrival checkbox', () => {
    renderEditor(null);
    expect(screen.getByText('Leaving the fence')).toBeTruthy();
    expect(screen.getByText(ARRIVAL_LABEL)).toBeTruthy();
  });

  it('a fence without arrival: the arrival checkbox shows', () => {
    renderEditor({ geofenceId: 'gf-1', name: 'Depot', scope: 'vehicle', vehicleId: 'VEH-1', shape: 'circle',
      centerLat: 47.6, centerLng: -122.3, radiusKm: 1, version: 2, rules: [{ type: 'exit' }] } as StoredFence);
    expect(screen.getByText('Leaving the fence')).toBeTruthy();
    expect(screen.getByText(ARRIVAL_LABEL)).toBeTruthy();
  });

  it('arrival can be ticked on a one-car fence and not on a fleet fence', () => {
    const base = { name: 'Depot', shape: 'circle', centerLat: 47.6, centerLng: -122.3, radiusKm: 1, version: 2,
      rules: [{ type: 'exit' }] };
    renderEditor({ ...base, geofenceId: 'gf-3', scope: 'vehicle', vehicleId: 'VEH-1' } as StoredFence);
    expect(arrivalInput().disabled).toBe(false);
    cleanup();
    renderEditor({ ...base, geofenceId: 'gf-4', scope: 'fleet', fleetId: 'fleet-a' } as StoredFence);
    expect(arrivalInput().disabled).toBe(true);
  });

  it('a ticked arrival box can still be unticked after switching to the fleet, and then it saves (review c1 W1)', async () => {
    const fetchMock = vi.fn(async () => new Response('{}', { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    renderEditor({ geofenceId: 'gf-5', name: 'Depot', scope: 'vehicle', vehicleId: 'VEH-1', shape: 'circle',
      centerLat: 47.6, centerLng: -122.3, radiusKm: 1, version: 2, timezone: 'UTC',
      rules: [{ type: 'exit' }, { type: 'arrival', days: ['MON'], start: '08:00', end: '09:00' }] } as StoredFence);
    expect(arrivalInput().checked).toBe(true);
    fireEvent.click(screen.getByText('The picked fleet'));
    fireEvent.click(screen.getByText('Save changes'));
    expect(await screen.findByText('Arrival rules are for one-car fences only.')).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(arrivalInput().disabled).toBe(false);
    fireEvent.click(arrivalInput());
    expect(arrivalInput().checked).toBe(false);
    expect(arrivalInput().disabled).toBe(true);
    fireEvent.click(screen.getByText('Save changes'));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    const body = JSON.parse(String(init.body));
    expect(body.scope).toBe('fleet');
    expect(body.rules).toEqual([{ type: 'exit' }]);
  });

  it('a fence with arrival: the checkbox shows, so the rule can be removed', () => {
    renderEditor({ geofenceId: 'gf-2', name: 'Depot', scope: 'vehicle', vehicleId: 'VEH-1', shape: 'circle',
      centerLat: 47.6, centerLng: -122.3, radiusKm: 1, version: 2,
      rules: [{ type: 'exit' }, { type: 'arrival', days: ['MON'], start: '08:00', end: '09:00' }] } as StoredFence);
    expect(screen.getByText(ARRIVAL_LABEL)).toBeTruthy();
  });
});
