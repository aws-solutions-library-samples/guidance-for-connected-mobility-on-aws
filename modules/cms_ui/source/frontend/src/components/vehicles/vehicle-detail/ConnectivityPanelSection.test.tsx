// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * ConnectivityPanelSection hands the vehicle page's live state to the panel
 * (issues/2026-10-28-connectivity-panel-history-only-state): the same 200
 * body from the route reads "Online" for a Live car and "History only" for a
 * History only car.
 *
 * Run from modules/cms_ui/source/frontend/:
 *   yarn vitest run src/components/vehicles/vehicle-detail/ConnectivityPanelSection.test.tsx
 */

import React from 'react';
import { render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/auth/useAuth', () => ({
  useAuth: () => ({ getAuthHeaders: () => ({ Authorization: 'Bearer test-token' }) }),
}));

vi.mock('@/config/api', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return { ...actual, getApiEndpoint: () => 'https://api.example.test/' };
});

import ConnectivityPanelSection from './ConnectivityPanelSection';
import { LIVE_STATE_LABEL } from './vehicleStatus';

const ENROLLED_ONLINE = {
  configured: true,
  enrolled: true,
  connection: { state: 'connected', network: 'cellular', generation: '5G', marketName: 'United States' },
  cause: null,
  restriction: null,
  plan: { name: 'connected-services-basic', status: 'active', paidServices: true, renewsOn: null },
  data: { cycleStart: '2026-10-01', usedMb: 12.3, allowanceMb: null },
};

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  fetchMock = vi.fn(async () => new Response(JSON.stringify(ENROLLED_ONLINE), { status: 200 }));
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('ConnectivityPanelSection passes the page live state to the panel', () => {
  it('history-only: the platform says connected, the panel says History only', async () => {
    render(<ConnectivityPanelSection vehicleId="MRDAZ01S0NC004CBD" liveState="history-only" />);
    const status = await screen.findByTestId('connectivity-status');
    expect(within(status).getByText(LIVE_STATE_LABEL['history-only'])).toBeInTheDocument();
    expect(screen.queryByText('Online')).toBeNull();
    // The route was called for this vehicle: the panel still shows plan and usage.
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String(fetchMock.mock.calls[0][0])).toBe(
      'https://api.example.test/api/v1/vehicles/MRDAZ01S0NC004CBD/connectivity',
    );
    expect(screen.getByText(/12\.3 MB/)).toBeInTheDocument();
  });

  it.each(['live', 'live-off-duty'] as const)('%s: the panel shows the platform\'s Online', async (liveState) => {
    render(<ConnectivityPanelSection vehicleId="MRDAZ01S0NC004BKF" liveState={liveState} />);
    const status = await screen.findByTestId('connectivity-status');
    expect(within(status).getByText('Online')).toBeInTheDocument();
    expect(screen.queryByText(LIVE_STATE_LABEL['history-only'])).toBeNull();
  });
});
