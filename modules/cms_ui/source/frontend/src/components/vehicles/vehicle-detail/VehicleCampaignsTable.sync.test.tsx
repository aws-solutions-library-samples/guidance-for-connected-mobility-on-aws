// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Render tests for VehicleCampaignsTable — FG4.2.
// Verifies:
//   - A NOT_SENT row's reason appears in the Sync column.
//   (`wrapLines` is set on the table so long reasons wrap; not asserted here, needs a browser check.)

import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { authFetch } from '../../../utils/authFetch';
import VehicleCampaignsTable from './VehicleCampaignsTable';

vi.mock('../../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://api.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

const mockAuthFetch = vi.mocked(authFetch);

const NOT_SENT_CAMPAIGN = {
  campaignId: 'c-1',
  campaignName: 'gps-10s',
  targetArn: 'vehicle:MRDN0000000000001',
  status: 'RUNNING',
  decoderManifestId: 'cms-fleet-v3',
  collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
  signalsToCollect: [1, 2, 3],
  syncStatus: 'NOT_SENT',
  syncReason: 'MANIFEST_MISMATCH: cms-fleet-v2',
  syncId: 'gps-10s@abc123def456',
  lastCheckinAt: Date.now() - 10_000,
};

function makeResponse(campaigns: object[]) {
  return {
    ok: true,
    status: 200,
    json: async () => ({ campaigns }),
  } as unknown as Response;
}

beforeEach(() => {
  mockAuthFetch.mockReset();
});

describe('VehicleCampaignsTable sync column', () => {
  it('shows the NOT_SENT reason in the Sync column', async () => {
    // Call 1: campaigns list; Call 2: signal catalog (new T7.2b fetch)
    mockAuthFetch.mockResolvedValueOnce(makeResponse([NOT_SENT_CAMPAIGN]));
    mockAuthFetch.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => ({ signals: [] }),
    } as unknown as Response);
    render(<VehicleCampaignsTable vehicleId="MRDN0000000000001" canWrite={false} />);

    // Wait for the async load to complete
    await waitFor(() => {
      expect(screen.getByText(/MANIFEST_MISMATCH/)).toBeDefined();
    });
    expect(screen.getByText(/Not sent: MANIFEST_MISMATCH: cms-fleet-v2/)).toBeDefined();
  });
});
