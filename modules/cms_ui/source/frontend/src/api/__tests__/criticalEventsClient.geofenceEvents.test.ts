// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Client for `GET /api/v1/geofence-events?window=24h|7d&status=open|all` (spec 2026-12-12-geofencing D12;
 * T2.5 red tests, built in T4.2; route in T3.8).
 *
 * Expected export (new, in an existing module):
 *   src/api/criticalEventsClient.ts
 *     export function getGeofenceEvents(q: { window: '24h' | '7d'; status: 'open' | 'all' }):
 *       Promise<{ episodes: GeofenceEventEpisode[] }>
 *     - main_api base from getRuntimeConfig().apiEndpoint, trailing slashes trimmed (as getVehicleCriticalEvents)
 *     - goes through authFetch (Cognito ID token)
 *     - 403 -> throws an Error with `status: 403`; other non-OK -> throws
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import * as authFetchModule from '@/utils/authFetch';
import { getGeofenceEvents } from '../criticalEventsClient';

vi.mock('@/utils/authFetch', () => ({ authFetch: vi.fn() }));

beforeEach(() => {
  vi.clearAllMocks();
  (window as unknown as { runtimeConfig: unknown }).runtimeConfig = { apiEndpoint: 'https://cms.example.invalid/' };
});

describe('getGeofenceEvents', () => {
  it('calls the geofence-events route with window and status through authFetch', async () => {
    vi.mocked(authFetchModule.authFetch).mockResolvedValue(
      new Response(JSON.stringify({ episodes: [] }), { status: 200 }),
    );
    const out = await getGeofenceEvents({ window: '7d', status: 'open' });
    expect(out).toEqual({ episodes: [] });
    const url = new URL(String(vi.mocked(authFetchModule.authFetch).mock.calls[0][0]));
    expect(url.origin + url.pathname).toBe('https://cms.example.invalid/api/v1/geofence-events');
    expect(url.searchParams.get('window')).toBe('7d');
    expect(url.searchParams.get('status')).toBe('open');
  });

  it('403 throws with status 403', async () => {
    vi.mocked(authFetchModule.authFetch).mockResolvedValue(new Response('{}', { status: 403 }));
    await expect(getGeofenceEvents({ window: '24h', status: 'all' })).rejects.toMatchObject({ status: 403 });
  });

  it('a 500 throws', async () => {
    vi.mocked(authFetchModule.authFetch).mockResolvedValue(new Response('boom', { status: 500 }));
    await expect(getGeofenceEvents({ window: '24h', status: 'all' })).rejects.toThrow();
  });
});
