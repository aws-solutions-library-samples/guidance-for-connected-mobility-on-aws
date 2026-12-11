// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Render tests for CampaignViewer — T7.2b options / partitions in words.
//
// Verifies:
//   - A CONDITION_BASED template with two signals shows both signal names
//     in the "Collection Scheme" table cell (schemeSummary → replaceSignalTokens
//     replaces all tokens, not just the first).
//     Mutant "drop-g-flag" (only first signal replaced) → this test FAILS.
//   - The detail panel shows "Options" with the per-option sentences.
//   - The detail panel shows "Store and forward" and "Uploads nothing live"
//     when dataPartitions is present.

import React from 'react';
import { render, screen, waitFor, fireEvent, cleanup } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { authFetch } from '../../utils/authFetch';

vi.mock('../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

import CampaignViewer from './CampaignViewer';

const mockAuthFetch = vi.mocked(authFetch);

function makeResponse(body: unknown, ok = true) {
  return {
    ok,
    status: ok ? 200 : 400,
    json: async () => body,
  } as unknown as Response;
}

// Signal catalog: two signals used in the condition expression
const SIGNAL_CATALOG = {
  signals: [
    { signal_id: 1, signal_name: 'VehicleSpeed', signal_group: 'motion', unit: 'km/h' },
    { signal_id: 2, signal_name: 'EngineTemp', signal_group: 'engine', unit: '°C' },
    { signal_id: 66, signal_name: 'BatteryVoltage', signal_group: 'power', unit: 'V' },
  ],
};

// Template with two distinct signal IDs in the condition expression
const TEMPLATE_TWO_SIGNALS = {
  campaignId: 'cms-two-sig',
  campaignName: 'cms-two-sig',
  status: 'RUNNING',
  targetArn: 'template',
  vehicleCount: 0,
  decoderManifestId: 'cms-fleet-v3',
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: 'signal(1) > 10 AND signal(2) < 100',
    triggerMode: 'RISING_EDGE',
    minimumIntervalMs: 1000,
  },
  signalsToCollect: [1, 2],
};

// Template with options and dataPartitions (store-and-forward)
const TEMPLATE_WITH_OPTIONS = {
  campaignId: 'cms-sf',
  campaignName: 'cms-sf',
  status: 'RUNNING',
  targetArn: 'template',
  vehicleCount: 0,
  decoderManifestId: 'cms-fleet-v3',
  collectionScheme: {
    type: 'CONDITION_BASED',
    conditionExpression: 'signal(1) > 5',
    triggerMode: 'RISING_EDGE',
    minimumIntervalMs: 1000,
    postTriggerCollectionDuration: 3000,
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
};

beforeEach(() => {
  mockAuthFetch.mockReset();
});
afterEach(cleanup);

// ---------------------------------------------------------------------------
// Test: both signal names appear in the table row (Collection Scheme cell)
// Mutant "drop-g-flag": only the first signal replaced → test FAILS
// ---------------------------------------------------------------------------

describe('CampaignViewer collection scheme cell with two signals', () => {
  it('shows both signal names in the Collection Scheme column cell', async () => {
    // First call: campaigns list; second: signal catalog
    mockAuthFetch.mockResolvedValueOnce(
      makeResponse({ campaigns: [TEMPLATE_TWO_SIGNALS] }),
    );
    mockAuthFetch.mockResolvedValueOnce(makeResponse(SIGNAL_CATALOG));

    render(<CampaignViewer />);

    await waitFor(() => {
      // Both signal names must appear in the cell text
      expect(screen.getAllByText(/VehicleSpeed \(1\)/)[0]).toBeDefined();
    });
    // EngineTemp must also appear — if only the first token is replaced, this fails
    expect(screen.getAllByText(/EngineTemp \(2\)/)[0]).toBeDefined();
  });
});

// ---------------------------------------------------------------------------
// Test: detail panel shows Options and Store-and-forward items
// ---------------------------------------------------------------------------

describe('CampaignViewer detail panel options and partitions', () => {
  it('shows "Uploads nothing live" in the detail panel when dataPartitions present', async () => {
    // Call 1: campaigns list
    mockAuthFetch.mockResolvedValueOnce(
      makeResponse({ campaigns: [TEMPLATE_WITH_OPTIONS] }),
    );
    // Call 2: signal catalog
    mockAuthFetch.mockResolvedValueOnce(makeResponse(SIGNAL_CATALOG));
    // Call 3: collection-scheme detail (opened on viewCampaign)
    mockAuthFetch.mockResolvedValueOnce(
      makeResponse({ collectionScheme: TEMPLATE_WITH_OPTIONS.collectionScheme }),
    );

    render(<CampaignViewer />);

    // Wait for the table to load
    await waitFor(() => {
      expect(screen.getByText('cms-sf')).toBeDefined();
    });

    // Click the campaign name link to open the detail panel
    fireEvent.click(screen.getByText('cms-sf'));

    // The detail panel should show the "Uploads nothing live" warning
    await waitFor(() => {
      expect(screen.getByText(/Uploads nothing live/)).toBeDefined();
    });

    // Also verify the options line
    expect(screen.getByText(/Keeps collecting for 3 s after the trigger/)).toBeDefined();
    expect(screen.getByText(/Stores data on the car while offline/)).toBeDefined();
  });
});
