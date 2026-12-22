// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Vehicle Critical events section with per-fence episode keys (spec 2026-12-12-geofencing D4, D12;
 * T2.5 red tests, built in T4.2).
 *
 * Today `eventIdFromEpisode` takes `episodeKey.split('#')[1]`, so a fence episode
 * `EP#critical_event.geofence_enter@gf-0123456789ab#<ms>` is labelled `critical_event.geofence_enter@gf-0123456789ab`.
 *
 * Expected:
 *   src/components/vehicles/vehicle-detail/tabs/CriticalEventsSection.tsx
 *     - labels episodes with episodeEventId(ep) from src/api/episodeKey.ts (attribute first, `@...` stripped)
 *     - shows the fence for fence episodes: `fenceName` if present, else episodeGeofenceId(ep)
 *     - non-fence episodes unchanged (CriticalEventsSection.test.tsx keeps covering them)
 *   src/api/episodeKey.ts: parseEpisodeKey, episodeEventId, episodeGeofenceId (see api/__tests__/episodeKey.test.ts)
 *   src/api/criticalEventsClient.ts: CriticalEpisode gains optional eventId, geofenceId, fenceName
 */

import React from 'react';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import CriticalEventsSection from '../CriticalEventsSection';

const mockGetVehicleCriticalEvents = vi.fn();

vi.mock('../../../../../api/criticalEventsClient', () => ({
  getVehicleCriticalEvents: (vehicleId: string) => mockGetVehicleCriticalEvents(vehicleId),
}));

const src = readFileSync(resolve(__dirname, '../CriticalEventsSection.tsx'), 'utf8');

const NOW_MS = 1_765_550_000_000;
const OPENED = NOW_MS - 10 * 60 * 1000;

function response(openEpisodes: unknown[], recentEpisodes: unknown[] = []) {
  return { openEpisodes, recentEpisodes, coverage: [] };
}

async function renderFor(resp: unknown) {
  mockGetVehicleCriticalEvents.mockResolvedValue(resp);
  render(<CriticalEventsSection vehicleId="MRDN0000001000031" />);
  await act(() => Promise.resolve());
}

beforeEach(() => {
  (window as unknown as { runtimeConfig: unknown }).runtimeConfig = { apiEndpoint: 'https://cms.example.invalid/' };
  vi.useFakeTimers({ now: NOW_MS });
  mockGetVehicleCriticalEvents.mockReset();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('critical events: @ fence keys', () => {
  it('an old-style fence key with no attributes is labelled by its event, without the @ suffix', async () => {
    await renderFor(response([
      {
        vehicleId: 'MRDN0000001000031',
        episodeKey: `EP#critical_event.geofence_enter@gf-0123456789ab#${OPENED}`,
        alertCode: 'EVT_GEOFENCE_ENTER',
        status: 'OPEN',
        detectedAt: OPENED + 500,
        openedAtCarMs: OPENED,
      },
    ]));
    const table = screen.getByTestId('critical-events-open-table');
    expect(table.textContent).toContain('critical_event.geofence_enter');
    expect(table.textContent).not.toContain('critical_event.geofence_enter@');
    expect(table.textContent).not.toContain('EVT_GEOFENCE_ENTER');
  });

  it('shows the fence ID from the key when there is no fence name', async () => {
    await renderFor(response([
      {
        vehicleId: 'MRDN0000001000031',
        episodeKey: `EP#critical_event.geofence_enter@gf-0123456789ab#${OPENED}`,
        status: 'OPEN',
        detectedAt: OPENED,
        openedAtCarMs: OPENED,
      },
    ]));
    const text = screen.getByTestId('critical-events-open-table').textContent ?? '';
    expect(text).toContain('gf-0123456789ab');
    expect(text).not.toContain('@gf-'); // shown as the fence, not as part of the event label
  });

  it('prefers the eventId / geofenceId attributes and shows the fence name', async () => {
    await renderFor(response([], [
      {
        vehicleId: 'MRDN0000001000031',
        episodeKey: `EP#critical_event.geofence_dwell@gf-ddddeeeeffff#${OPENED}`,
        eventId: 'critical_event.geofence_dwell',
        geofenceId: 'gf-ddddeeeeffff',
        fenceName: 'Customer lot',
        status: 'CLEARED',
        detectedAt: OPENED,
        openedAtCarMs: OPENED,
      },
    ]));
    const table = screen.getByTestId('critical-events-recent-table');
    expect(table.textContent).toContain('critical_event.geofence_dwell');
    expect(table.textContent).toContain('Customer lot');
    expect(table.textContent).not.toContain('@');
  });

  it('a fence episode and a non-fence episode side by side keep their own labels', async () => {
    await renderFor(response([
      {
        vehicleId: 'MRDN0000001000031',
        episodeKey: `EP#critical_event.tire_fast_leak#${OPENED}`,
        alertCode: 'EVT_TIRE_FAST_LEAK',
        status: 'OPEN',
        detectedAt: OPENED,
        openedAtCarMs: OPENED,
      },
      {
        vehicleId: 'MRDN0000001000031',
        episodeKey: `EP#critical_event.geofence_exit@gf-aaaabbbbcccc#${OPENED}`,
        status: 'OPEN',
        detectedAt: OPENED,
        openedAtCarMs: OPENED,
      },
    ]));
    const text = screen.getByTestId('critical-events-open-table').textContent ?? '';
    expect(text).toContain('critical_event.tire_fast_leak');
    expect(text).toContain('critical_event.geofence_exit');
    expect(text).toContain('gf-aaaabbbbcccc');
    expect(text).not.toContain('@');
  });

  it('parses keys through api/episodeKey (source guard)', () => {
    expect(src).toMatch(/from '\.\.\/\.\.\/\.\.\/\.\.\/api\/episodeKey'/);
    expect(src).not.toMatch(/key\.split\('#'\)/);
  });
});
