// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// GroundingBanner, fault groundings (AVX spec 2026-10-05 fi-fleet-health-stage-d, D17):
// - a fault grounding names its stop-driving codes; a recall grounding still names its campaign
// - Return to service shows the server's refusal ("No repair is recorded for P0A0F yet.")
// - a stale or unreadable health cache refuses in words, never as a generic failure
// Refusal bodies come from the FI contract the backend generates (fleetHealthApiContract.json).

import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import GroundingBanner, { groundingHeader } from '../GroundingBanner';
import type { RecallLookup } from '../vehicleDetailTypes';
import contract from '../../../fleet-health/fleetHealthApiContract.json';

const authFetch = vi.fn();
vi.mock('../../../../utils/authFetch', () => ({ authFetch: (...a: unknown[]) => authFetch(...a) }));
vi.mock('../../../../config/api', () => ({
  getApiEndpoint: () => 'https://api.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://api.example.com/' }),
}));

beforeEach(() => { authFetch.mockReset(); });

// The open[] entry shape index.py's vehicle recalls route returns for a fault grounding.
const FAULT_OPEN = {
  action_id: 'ACT-F-001', campaign_id: null, finding_id: 'FIND-F-001',
  grounded_at: '2026-10-09T10:00:00+00:00', reason: 'fault' as const, fault_codes: ['P0A0F', 'P0AA6'],
};
const RECALL_OPEN = {
  action_id: 'ACT-R-001', campaign_id: 'MRD-2026-004', finding_id: 'FIND-R-001',
  grounded_at: '2026-10-09T10:00:00+00:00', reason: 'recall' as const, fault_codes: [],
};

const lookup = (open: NonNullable<RecallLookup['grounding']>['open']): RecallLookup => ({
  known: true, openCount: 0, checkedAt: null, grounding: { grounded: true, open },
});

test('a fault grounding names its codes, not a recall', () => {
  render(<GroundingBanner recalls={lookup([FAULT_OPEN])} vehicleId="VEH-001" canReturnToService onReturned={vi.fn()} />);
  const banner = screen.getByTestId('grounding-banner');
  expect(banner.textContent).toContain('stop-driving faults P0A0F, P0AA6');
  expect(banner.textContent).not.toMatch(/safety recall/);
  expect(banner.textContent).not.toContain('null');
});

test('a vehicle grounded for both names the recall and the codes', () => {
  expect(groundingHeader([RECALL_OPEN, FAULT_OPEN]))
    .toBe('Grounded for safety recall MRD-2026-004 and stop-driving faults P0A0F, P0AA6');
});

test('an entry from before Stage D (no reason field) still reads as a recall grounding', () => {
  expect(groundingHeader([{ action_id: 'A', campaign_id: 'MRD-2024-001', finding_id: 'F', grounded_at: 'x' }]))
    .toBe('Grounded for safety recall MRD-2024-001');
});

test('return to service refused for an unrepaired fault shows the server sentence as sent', async () => {
  const { body } = contract.groundingsRts409FaultNotRepaired;
  authFetch.mockResolvedValue({ status: 409, ok: false, json: () => Promise.resolve(body) });
  render(<GroundingBanner recalls={lookup([FAULT_OPEN])} vehicleId="VEH-001" canReturnToService onReturned={vi.fn()} />);
  await userEvent.click(screen.getByTestId('rts-button'));
  await waitFor(() => expect(screen.getByTestId('rts-error')).toBeInTheDocument());
  expect(screen.getByTestId('rts-error').textContent).toBe(body.message);
  expect(body.message).toBe('No repair is recorded for P0A0F yet.');
  expect(screen.getByTestId('grounding-banner')).toBeInTheDocument();
});

test('a stale health cache refuses in words and keeps the banner', async () => {
  const { body } = contract.groundingsRts409HealthCacheUnavailable;
  authFetch.mockResolvedValue({ status: 409, ok: false, json: () => Promise.resolve(body) });
  const onReturned = vi.fn();
  render(<GroundingBanner recalls={lookup([FAULT_OPEN])} vehicleId="VEH-001" canReturnToService onReturned={onReturned} />);
  await userEvent.click(screen.getByTestId('rts-button'));
  await waitFor(() => expect(screen.getByTestId('rts-error')).toBeInTheDocument());
  expect(screen.getByTestId('rts-error').textContent).toContain("Fault repair records can't be read right now");
  expect(onReturned).not.toHaveBeenCalled();
  expect(screen.getByTestId('grounding-banner')).toBeInTheDocument();
});
