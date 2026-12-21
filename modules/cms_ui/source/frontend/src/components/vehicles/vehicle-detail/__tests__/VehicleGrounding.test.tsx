// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// GroundingBanner tests (G6-9, spec D11). Mutation-guarded:
// - show RTS to viewer → 'read-only roles see no button' fails
// - RTS refused → banner stays with reason
// - not grounded → no banner

import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import GroundingBanner from '../GroundingBanner';
import type { RecallLookup } from '../vehicleDetailTypes';
import contract from '../../../recall-warranty/recallApiContract.json';

const authFetch = vi.fn();
vi.mock('../../../../utils/authFetch', () => ({ authFetch: (...a: unknown[]) => authFetch(...a) }));
vi.mock('../../../../config/api', () => ({
  getApiEndpoint: () => 'https://api.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://api.example.com/' }),
}));

beforeEach(() => { authFetch.mockReset(); });

const GROUNDED: RecallLookup = {
  known: true,
  openCount: 1,
  checkedAt: null,
  grounding: {
    grounded: true,
    open: [{ action_id: 'ACT-001', campaign_id: 'MRD-2024-001', finding_id: 'FIND-001', grounded_at: '2026-10-09T10:00:00+00:00' }],
  },
};

const NOT_GROUNDED: RecallLookup = {
  known: true,
  openCount: 0,
  checkedAt: null,
  grounding: { grounded: false, open: [] },
};

test('shows banner with campaign id when grounded', () => {
  render(<GroundingBanner recalls={GROUNDED} vehicleId="VEH-001" canReturnToService={true} onReturned={vi.fn()} />);
  const banner = screen.getByTestId('grounding-banner');
  expect(banner.textContent).toContain('MRD-2024-001');
});

test('no banner when not grounded', () => {
  render(<GroundingBanner recalls={NOT_GROUNDED} vehicleId="VEH-001" canReturnToService={true} onReturned={vi.fn()} />);
  expect(screen.queryByTestId('grounding-banner')).toBeNull();
});

test('RTS button shown to admin/operator (mutation: show to viewer fails this)', () => {
  render(<GroundingBanner recalls={GROUNDED} vehicleId="VEH-001" canReturnToService={true} onReturned={vi.fn()} />);
  expect(screen.getByTestId('rts-button')).toBeInTheDocument();
});

test('read-only roles see no RTS button (mutation: always show button fails this)', () => {
  render(<GroundingBanner recalls={GROUNDED} vehicleId="VEH-001" canReturnToService={false} onReturned={vi.fn()} />);
  expect(screen.queryByTestId('rts-button')).toBeNull();
  // Banner still shows — the vehicle is still grounded
  expect(screen.getByTestId('grounding-banner')).toBeInTheDocument();
});

test('RTS 409 shows refusal reason and keeps banner (mutation: hide banner on 409 fails this)', async () => {
  const body409 = (contract.groundingsRts409 as Record<string, { status: number; body: unknown }>)['open_safety_recall'].body;
  authFetch.mockResolvedValue({
    status: 409,
    ok: false,
    json: () => Promise.resolve(body409),
  });
  render(<GroundingBanner recalls={GROUNDED} vehicleId="VEH-001" canReturnToService={true} onReturned={vi.fn()} />);
  await userEvent.click(screen.getByTestId('rts-button'));
  await waitFor(() => expect(screen.getByTestId('rts-error')).toBeInTheDocument());
  expect(screen.getByTestId('rts-error').textContent).toContain('open safety recall');
  // Banner still present after the refusal
  expect(screen.getByTestId('grounding-banner')).toBeInTheDocument();
});

test('RTS 200 calls onReturned and does not show error', async () => {
  authFetch.mockResolvedValue({ status: 200, ok: true, json: () => Promise.resolve({}) });
  const onReturned = vi.fn();
  render(<GroundingBanner recalls={GROUNDED} vehicleId="VEH-001" canReturnToService={true} onReturned={onReturned} />);
  await userEvent.click(screen.getByTestId('rts-button'));
  await waitFor(() => expect(onReturned).toHaveBeenCalledTimes(1));
  expect(screen.queryByTestId('rts-error')).toBeNull();
});


const rts409 = contract.groundingsRts409 as Record<string, { status: number; body: unknown }>;

test.each([
  ['not_grounded', 'no open grounding'],
  ['recall_status_unavailable', 'unavailable'],
  ['open_safety_recall', 'open safety recall'],
] as const)('C2: 409 reason %s shows non-empty sentence', async (reason, expected) => {
  authFetch.mockResolvedValue({ status: 409, ok: false, json: () => Promise.resolve(rts409[reason].body) });
  render(<GroundingBanner recalls={GROUNDED} vehicleId="VEH-001" canReturnToService={true} onReturned={vi.fn()} />);
  await userEvent.click(screen.getByTestId('rts-button'));
  await waitFor(() => expect(screen.getByTestId('rts-error')).toBeInTheDocument());
  expect(screen.getByTestId('rts-error').textContent).toContain(expected);
});

test('W4: unknown 409 reason code shows non-empty fallback sentence (mutation: empty-string silences banner)', async () => {
  authFetch.mockResolvedValue({ status: 409, ok: false, json: () => Promise.resolve({ reason: 'unknown_future_reason', campaign_ids: [] }) });
  render(<GroundingBanner recalls={GROUNDED} vehicleId="VEH-001" canReturnToService={true} onReturned={vi.fn()} />);
  await userEvent.click(screen.getByTestId('rts-button'));
  await waitFor(() => expect(screen.getByTestId('rts-error')).toBeInTheDocument());
  expect(screen.getByTestId('rts-error').textContent!.length).toBeGreaterThan(0);
});

test('W4: 503 recalls body (known:false) with open grounding still shows the banner', () => {
  const unknownWithGrounding: RecallLookup = {
    known: false,
    grounding: { grounded: true, open: [{ action_id: 'ACT-002', campaign_id: 'MRD-2026-004', finding_id: 'FIND-002', grounded_at: '2026-10-09T10:00:00+00:00' }] },
  };
  render(<GroundingBanner recalls={unknownWithGrounding} vehicleId="VEH-001" canReturnToService={false} onReturned={vi.fn()} />);
  expect(screen.getByTestId('grounding-banner')).toBeInTheDocument();
  expect(screen.queryByTestId('rts-button')).toBeNull();
});
