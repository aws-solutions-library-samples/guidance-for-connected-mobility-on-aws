// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * getVehicleCriticalEvents rejects a 200 body whose three lists are not arrays
 * (issues/2026-12-15-cms-frontend-vitest-41-failing). CriticalEventsSection
 * iterates all three during render and the vehicle page has no error boundary,
 * so passing such a body through blanked the whole page.
 *
 * Mutations checked (each fails a test here):
 *   - shape check removed (return body as-is)        -> the "missing" cases fail
 *   - one list's Array.isArray dropped (e.g. coverage) -> that list's case fails
 *   - lists defaulted to [] instead of throwing        -> the "missing" cases fail
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import * as authFetchModule from '@/utils/authFetch';
import { getVehicleCriticalEvents } from '../criticalEventsClient';

vi.mock('@/utils/authFetch', () => ({ authFetch: vi.fn() }));

const OK_BODY = { openEpisodes: [], recentEpisodes: [], coverage: [] };

function answer(body: unknown) {
  vi.mocked(authFetchModule.authFetch).mockResolvedValue(
    new Response(JSON.stringify(body), { status: 200 }),
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  (window as unknown as { runtimeConfig: unknown }).runtimeConfig = { apiEndpoint: 'https://cms.example.invalid/' };
});

describe('getVehicleCriticalEvents response shape', () => {
  it('returns a body with all three lists', async () => {
    const body = { ...OK_BODY, coverage: [{ eventId: 'critical_event.x' }] };
    answer(body);
    await expect(getVehicleCriticalEvents('VIN1')).resolves.toEqual(body);
  });

  it.each(['openEpisodes', 'recentEpisodes', 'coverage'] as const)(
    'throws when %s is missing',
    async (key) => {
      const body: Record<string, unknown> = { ...OK_BODY };
      delete body[key];
      answer(body);
      await expect(getVehicleCriticalEvents('VIN1')).rejects.toThrow('not in the expected form');
    },
  );

  it.each(['openEpisodes', 'recentEpisodes', 'coverage'] as const)(
    'throws when %s is not an array',
    async (key) => {
      answer({ ...OK_BODY, [key]: {} });
      await expect(getVehicleCriticalEvents('VIN1')).rejects.toThrow('not in the expected form');
    },
  );

  it('throws on a null or non-object body', async () => {
    answer(null);
    await expect(getVehicleCriticalEvents('VIN1')).rejects.toThrow('not in the expected form');
    answer([1, 2]);
    await expect(getVehicleCriticalEvents('VIN1')).rejects.toThrow('not in the expected form');
  });

  it('a 403 still throws with status 403', async () => {
    vi.mocked(authFetchModule.authFetch).mockResolvedValue(new Response('{}', { status: 403 }));
    await expect(getVehicleCriticalEvents('VIN1')).rejects.toMatchObject({ status: 403 });
  });
});
