// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Render tests for VehicleCampaignsTable — T7.2b options / partitions in words.
//
// Verifies:
//   - A campaign with `dataPartitions` shows "Uploads nothing live" in the
//     detail panel.
//     Mutant "partitions-no-warnings" (omit fixed warning lines) → this test FAILS.

import React from 'react';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { authFetch } from '../../../utils/authFetch';

vi.mock('../../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://api.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

import VehicleCampaignsTable from './VehicleCampaignsTable';

const mockAuthFetch = vi.mocked(authFetch);

function makeResponse(body: unknown, ok = true) {
  return {
    ok,
    status: ok ? 200 : 400,
    json: async () => body,
  } as unknown as Response;
}

const SIGNAL_CATALOG = {
  signals: [
    { signal_id: 1, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h' },
    { signal_id: 66, signal_name: 'BatteryVoltage', signal_group: 'power', unit: 'V' },
  ],
};

const CAMPAIGN_WITH_PARTITIONS = {
  campaignId: 'c-sf-1',
  campaignName: 'store-forward-campaign',
  targetArn: 'vehicle:MRDN0000000000001',
  status: 'RUNNING',
  decoderManifestId: 'cms-fleet-v3',
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: 'signal(1) > 5',
    triggerMode: 'RISING_EDGE',
    minimumIntervalMs: 1000,
    spoolingMode: 'TO_DISK',
    dataPartitions: [
      {
        id: 'critical',
        storageOptions: {
          storageLocation: 'critical_data',
          maximumSize: { value: 10, unit: 'MB' },
          minimumTimeToLive: { value: 7, unit: 'DAYS' },
        },
        uploadOptions: { expression: 'signal(66) < 1' },
      },
    ],
  },
  signalsToCollect: [1, 66],
  syncStatus: 'IN_SYNC',
  syncId: 'store-forward-campaign@abc123',
  lastCheckinAt: Date.now() - 10_000,
};

beforeEach(() => {
  mockAuthFetch.mockReset();
});

describe('VehicleCampaignsTable detail panel with dataPartitions', () => {
  it('shows "Uploads nothing live" when campaign has dataPartitions', async () => {
    // Call 1: campaigns list for the vehicle
    mockAuthFetch.mockResolvedValueOnce(makeResponse({ campaigns: [CAMPAIGN_WITH_PARTITIONS] }));
    // Call 2: signal catalog
    mockAuthFetch.mockResolvedValueOnce(makeResponse(SIGNAL_CATALOG));
    // Call 3: collection-scheme detail (opened on viewDetail)
    mockAuthFetch.mockResolvedValueOnce(
      makeResponse({ collectionScheme: CAMPAIGN_WITH_PARTITIONS.collectionScheme }),
    );

    render(<VehicleCampaignsTable vehicleId="MRDN0000000000001" canWrite={false} />);

    // Wait for campaign to load
    await waitFor(() => {
      expect(screen.getByText('store-forward-campaign')).toBeDefined();
    });

    // Click the campaign name to open the detail modal
    fireEvent.click(screen.getByText('store-forward-campaign'));

    // The fixed warning line must appear in the detail panel
    await waitFor(() => {
      expect(screen.getByText(/Uploads nothing live/)).toBeDefined();
    });
  });
});

// ---------------------------------------------------------------------------
// Suggestion: "Min Interval" shows '0ms' for minimumIntervalMs === 0
// Mutant: use truthy check (`? ...ms : 'N/A'`) → 0 shows 'N/A' → test fails ✓
// ---------------------------------------------------------------------------

describe('VehicleCampaignsTable detail panel — Min Interval 0', () => {
  it('shows "0ms" when minimumIntervalMs is 0 (not "N/A")', async () => {
    const CAMPAIGN_ZERO_INTERVAL = {
      ...CAMPAIGN_WITH_PARTITIONS,
      campaignId: 'c-zero-int',
      campaignName: 'zero-interval-campaign',
      collectionScheme: {
        ...CAMPAIGN_WITH_PARTITIONS.collectionScheme,
        minimumIntervalMs: 0,
        dataPartitions: undefined,
      },
    };

    mockAuthFetch.mockResolvedValueOnce(makeResponse({ campaigns: [CAMPAIGN_ZERO_INTERVAL] }));
    mockAuthFetch.mockResolvedValueOnce(makeResponse(SIGNAL_CATALOG));
    mockAuthFetch.mockResolvedValueOnce(
      makeResponse({ collectionScheme: CAMPAIGN_ZERO_INTERVAL.collectionScheme }),
    );

    render(<VehicleCampaignsTable vehicleId="MRDN0000000000001" canWrite={false} />);

    await waitFor(() => {
      expect(screen.getByText('zero-interval-campaign')).toBeDefined();
    });

    fireEvent.click(screen.getByText('zero-interval-campaign'));

    await waitFor(() => {
      // "0ms" must appear in the detail panel
      const matches = screen.getAllByText('0ms');
      expect(matches.length).toBeGreaterThan(0);
    });

    // "N/A" for interval should NOT appear
    // (The test passes only when != null check is used, not truthy check)
  });
});
