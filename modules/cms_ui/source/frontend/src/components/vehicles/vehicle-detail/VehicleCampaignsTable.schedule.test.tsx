// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec 2026-12-23-campaign-schedule (review c2 W2): the vehicle's campaign list shows each row's schedule state, so an
// expired RUNNING row next to the "no active campaign" alert reads as expired, not as an active campaign.
// Mutant: drop the Schedule column (or ignore scheduleState) -> this test fails.

import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { authFetch } from '../../../utils/authFetch';

vi.mock('../../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://api.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

import VehicleCampaignsTable from './VehicleCampaignsTable';

const mockAuthFetch = vi.mocked(authFetch);
const ok = (body: unknown) => ({ ok: true, status: 200, json: async () => body }) as unknown as Response;

const row = (id: string, extra: Record<string, unknown>) => ({
  campaignId: id,
  campaignName: id,
  targetArn: 'vehicle:MRDN0000000000001',
  status: 'RUNNING',
  collectionScheme: { type: 'TIME_BASED', periodMs: 30000 },
  signalsToCollect: [1],
  ...extra,
});

beforeEach(() => {
  mockAuthFetch.mockReset();
  mockAuthFetch.mockImplementation(async (u: RequestInfo | URL) => {
    const url = String(u);
    if (url.includes('campaigns?vehicle=')) {
      return ok({
        campaigns: [
          row('c-expired', { expiryTime: 1_800_000_000, scheduleState: 'EXPIRED' }),
          row('c-scheduled', { startTime: 4_100_000_000, scheduleState: 'SCHEDULED' }),
          row('c-plain', { scheduleState: 'RUNNING' }),
        ],
      });
    }
    return ok({ signals: [], campaigns: [] });
  });
});

describe('VehicleCampaignsTable Schedule column', () => {
  it('shows Expired / Scheduled / Running per row', async () => {
    render(<VehicleCampaignsTable vehicleId="MRDN0000000000001" canWrite={false} />);
    await waitFor(() => expect(screen.getByTestId('vehicle-schedule-c-expired')).toBeDefined());
    expect(screen.getByTestId('vehicle-schedule-c-expired').textContent).toContain('Expired');
    expect(screen.getByTestId('vehicle-schedule-c-expired').textContent).toContain('Expires 2027-01-15 08:00 UTC');
    expect(screen.getByTestId('vehicle-schedule-c-scheduled').textContent).toContain('Scheduled');
    expect(screen.getByTestId('vehicle-schedule-c-plain').textContent).toContain('Running');
    expect(screen.getByTestId('vehicle-schedule-c-plain').textContent).toContain('No schedule');
  });
});
