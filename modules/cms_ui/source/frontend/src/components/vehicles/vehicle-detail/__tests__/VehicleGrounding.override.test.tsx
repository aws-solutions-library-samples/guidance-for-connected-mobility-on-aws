// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// GroundingBanner — return-to-service override button and modal (spec D8, Group 9).
// Also tests GroundingHistorySection (exported from ServiceRecallsTab).
//
// RED tests — fail on base because:
//   rts-override-button does not exist in GroundingBanner.tsx
//   GroundingHistorySection is not exported from ServiceRecallsTab.tsx
//
// Failures by test:
//   override button tests  → no rts-override-button rendered
//   GroundingHistorySection tests → import raises "does not provide an export named 'GroundingHistorySection'"
//
// Task 9.2 (spec D8, Group 9).

import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import GroundingBanner from '../GroundingBanner';
import { GroundingHistorySection } from '../tabs/ServiceRecallsTab';
import type { RecallLookup, VehicleGrounding, GroundingHistoryEntry } from '../vehicleDetailTypes';

const authFetch = vi.fn();
vi.mock('../../../../utils/authFetch', () => ({ authFetch: (...a: unknown[]) => authFetch(...a) }));
vi.mock('../../../../config/api', () => ({
  getApiEndpoint: () => 'https://api.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://api.example.com/' }),
}));

beforeEach(() => { authFetch.mockReset(); });

// ── Fixtures ──────────────────────────────────────────────────────────────────

const FAULT_GROUNDED: RecallLookup = {
  known: true, openCount: 0, checkedAt: null,
  grounding: {
    grounded: true,
    open: [{ action_id: 'ACT-F-001', campaign_id: null, finding_id: 'FIND-F-001',
             grounded_at: '2026-11-04T10:00:00Z', reason: 'fault', fault_codes: ['P0A0F'] }],
  },
};

/** Click RTS button, have it refused with fault_not_repaired; returns the spy. */
async function setupAfterFaultRefusal(onReturned = vi.fn()) {
  authFetch.mockResolvedValueOnce({
    status: 409, ok: false,
    json: () => Promise.resolve({ reason: 'fault_not_repaired', message: 'No repair is recorded for P0A0F yet.' }),
  });
  render(<GroundingBanner recalls={FAULT_GROUNDED} vehicleId="VEH-001" canReturnToService onReturned={onReturned} />);
  await userEvent.click(screen.getByTestId('rts-button'));
  await waitFor(() => expect(screen.getByTestId('rts-error')).toBeInTheDocument());
  return { onReturned };
}

// ── Override button visibility ────────────────────────────────────────────────

test('O1: override button appears only after fault_not_repaired refusal', async () => {
  await setupAfterFaultRefusal();
  expect(screen.getByTestId('rts-override-button')).toBeInTheDocument();
});

test('O2: override button absent before any RTS attempt (control)', () => {
  render(<GroundingBanner recalls={FAULT_GROUNDED} vehicleId="VEH-001" canReturnToService onReturned={vi.fn()} />);
  expect(screen.queryByTestId('rts-override-button')).toBeNull();
});

test('O3: override button absent after non-fault_not_repaired 409', async () => {
  authFetch.mockResolvedValueOnce({
    status: 409, ok: false,
    json: () => Promise.resolve({ reason: 'not_grounded', message: '' }),
  });
  render(<GroundingBanner recalls={FAULT_GROUNDED} vehicleId="VEH-001" canReturnToService onReturned={vi.fn()} />);
  await userEvent.click(screen.getByTestId('rts-button'));
  await waitFor(() => expect(screen.getByTestId('rts-error')).toBeInTheDocument());
  expect(screen.queryByTestId('rts-override-button')).toBeNull();
});

test('O4: override button absent without canReturnToService (mutation: always show override fails this)', () => {
  render(<GroundingBanner recalls={FAULT_GROUNDED} vehicleId="VEH-001" canReturnToService={false} onReturned={vi.fn()} />);
  expect(screen.queryByTestId('rts-override-button')).toBeNull();
});

// ── Override modal ────────────────────────────────────────────────────────────

test('M1: override modal opens when button clicked', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  expect(screen.getByTestId('rts-override-modal')).toBeInTheDocument();
});

test('M2: reason shorter than 10 chars (trimmed) blocks submit client-side', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'too short');       // 9 chars — below minimum
  expect(screen.getByTestId('rts-override-modal').textContent).not.toContain('Reason must be');
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  expect(authFetch).not.toHaveBeenCalledWith(
    expect.stringContaining('return-to-service-override'), expect.anything(),
  );
  // review g9 c2 W1: the testid sits on the FormField root, so assert the message text itself.
  expect(screen.getByTestId('rts-override-validation').textContent).toContain('Reason must be at least 10 characters');
});

test('M3: reason longer than 500 chars (trimmed) blocks submit client-side', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'a'.repeat(501));   // 501 chars — above maximum
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  expect(authFetch).not.toHaveBeenCalledWith(
    expect.stringContaining('return-to-service-override'), expect.anything(),
  );
  expect(screen.getByTestId('rts-override-validation').textContent).toContain('Reason must be at most 500 characters');
});

test('M3b: a valid reason shows no validation message', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  await userEvent.type(screen.getByRole('textbox'), 'Fault data was regenerated; no active fault.');
  authFetch.mockResolvedValueOnce({
    status: 200, ok: true,
    json: () => Promise.resolve({ returnedAt: 't', returnedActionIds: [], stillGrounded: false }),
  });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  expect(document.body.textContent).not.toContain('Reason must be');
});

test('M4: sends exact URL and body {"reason":…} on valid reason', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const reason = 'Fault data was regenerated; fault no longer present.';
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, reason);
  authFetch.mockResolvedValueOnce({
    status: 200, ok: true,
    json: () => Promise.resolve({ returnedAt: '2026-11-04T12:00:00Z', returnedActionIds: ['ACT-F-001'], stillGrounded: false }),
  });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(authFetch).toHaveBeenLastCalledWith(
    'https://api.example.com/api/v1/fleet-intelligence/groundings/VEH-001/return-to-service-override',
    expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ reason }),
    }),
  ));
});

test('M5: reason is trimmed before sending', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, '  Fault data gone; no active fault.  ');
  authFetch.mockResolvedValueOnce({
    status: 200, ok: true,
    json: () => Promise.resolve({ returnedAt: '2026-11-04T12:00:00Z', returnedActionIds: [], stillGrounded: false }),
  });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(authFetch).toHaveBeenLastCalledWith(
    expect.stringContaining('return-to-service-override'),
    expect.objectContaining({ body: JSON.stringify({ reason: 'Fault data gone; no active fault.' }) }),
  ));
});

test('M6: 200 calls onReturned (mutation: omit onReturned call fails this)', async () => {
  const { onReturned } = await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'Fault gone after regeneration of data.');
  authFetch.mockResolvedValueOnce({
    status: 200, ok: true,
    json: () => Promise.resolve({ returnedAt: '2026-11-04T12:00:00Z', returnedActionIds: [], stillGrounded: false }),
  });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(onReturned).toHaveBeenCalledTimes(1));
});

// ── Override 409 refusals ─────────────────────────────────────────────────────

test('R1: 409 current_stop_driving_fault shows the server message verbatim', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'Fault data was regenerated; fault no longer active.');
  authFetch.mockResolvedValueOnce({
    status: 409, ok: false,
    json: () => Promise.resolve({
      reason: 'current_stop_driving_fault',
      message: 'P0A0F is an active stop-driving fault; override is not permitted.',
      fault_codes: ['P0A0F'],
    }),
  });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(screen.getByTestId('rts-override-error')).toBeInTheDocument());
  expect(screen.getByTestId('rts-override-error').textContent)
    .toBe('P0A0F is an active stop-driving fault; override is not permitted.');
});

test('R2: 409 no_fault_grounding shows plain words', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'Fault data was regenerated; no active fault.');
  authFetch.mockResolvedValueOnce({
    status: 409, ok: false,
    json: () => Promise.resolve({ reason: 'no_fault_grounding' }),
  });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(screen.getByTestId('rts-override-error')).toBeInTheDocument());
  expect(screen.getByTestId('rts-override-error').textContent!.length).toBeGreaterThan(0);
  expect(screen.getByTestId('rts-override-error').textContent).not.toBe('no_fault_grounding');
});

test('R3: 409 open_safety_recall includes campaign ids', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'Fault data was regenerated; no active fault.');
  authFetch.mockResolvedValueOnce({
    status: 409, ok: false,
    json: () => Promise.resolve({ reason: 'open_safety_recall', campaign_ids: ['MRD-2026-004'] }),
  });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(screen.getByTestId('rts-override-error')).toBeInTheDocument());
  expect(screen.getByTestId('rts-override-error').textContent).toContain('MRD-2026-004');
});

test.each([
  ['recall_status_unavailable', 'unavailable'],
  ['health_cache_unavailable', "can't be read"],
  ['not_grounded', 'grounding'],
] as const)('R4: 409 %s shows non-empty plain words (not the raw code)', async (reason, fragment) => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'Fault data was regenerated; no active fault.');
  authFetch.mockResolvedValueOnce({
    status: 409, ok: false,
    json: () => Promise.resolve({ reason }),
  });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(screen.getByTestId('rts-override-error')).toBeInTheDocument());
  expect(screen.getByTestId('rts-override-error').textContent).toContain(fragment);
  expect(screen.getByTestId('rts-override-error').textContent).not.toBe(reason);
});

test('R5: 400 shows a plain retry message (not the status code)', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'Fault data was regenerated; no active fault.');
  authFetch.mockResolvedValueOnce({ status: 400, ok: false, json: () => Promise.resolve({ detail: 'invalid' }) });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(screen.getByTestId('rts-override-error')).toBeInTheDocument());
  expect(screen.getByTestId('rts-override-error').textContent!.length).toBeGreaterThan(0);
});

test('R6: 500 shows a plain retry message', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'Fault data was regenerated; no active fault.');
  authFetch.mockResolvedValueOnce({ status: 500, ok: false, json: () => Promise.reject(new Error('parse fail')) });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(screen.getByTestId('rts-override-error')).toBeInTheDocument());
  expect(screen.getByTestId('rts-override-error').textContent!.length).toBeGreaterThan(0);
});

test('R7: network error shows a plain retry message', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'Fault data was regenerated; no active fault.');
  authFetch.mockRejectedValueOnce(new Error('network'));
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(screen.getByTestId('rts-override-error')).toBeInTheDocument());
  expect(screen.getByTestId('rts-override-error').textContent!.length).toBeGreaterThan(0);
});

// ── GroundingHistorySection ───────────────────────────────────────────────────

const FAULT_HISTORY_ENTRY: GroundingHistoryEntry = {
  action_id: 'ACT-H-001',
  reason: 'fault',
  fault_codes: ['P0A0F', 'P0AA6'],
  campaign_id: null,
  grounded_at: '2026-11-01T10:00:00Z',
  returned_at: '2026-11-04T12:00:00Z',
  returned_by_kind: 'operator_override',
  override_reason: 'Fault data was regenerated on 2026-11-03; no active fault.',
};

const RECALL_HISTORY_ENTRY: GroundingHistoryEntry = {
  action_id: 'ACT-H-002',
  reason: 'recall',
  campaign_id: 'MRD-2026-004',
  grounded_at: '2026-10-01T10:00:00Z',
  returned_at: '2026-10-15T12:00:00Z',
  returned_by_kind: 'operator',
};

const SIM_HISTORY_ENTRY: GroundingHistoryEntry = {
  action_id: 'ACT-H-003',
  reason: 'fault',
  fault_codes: ['P0C9B'],
  grounded_at: '2026-10-20T10:00:00Z',
  returned_at: '2026-10-21T12:00:00Z',
  returned_by_kind: 'simulated_fleet_operator',
};

function groundingWith(history: GroundingHistoryEntry[]): VehicleGrounding {
  return { grounded: false, open: [], history };
}

test('H1: history table rendered with entries (mutation: render nothing fails this)', () => {
  render(<GroundingHistorySection grounding={groundingWith([FAULT_HISTORY_ENTRY])} />);
  expect(screen.getByTestId('grounding-history-table')).toBeInTheDocument();
});

test('H2: nothing rendered when history is absent', () => {
  render(<GroundingHistorySection grounding={{ grounded: false, open: [] }} />);
  expect(screen.queryByTestId('grounding-history-section')).toBeNull();
});

test('H3: nothing rendered when history is empty', () => {
  render(<GroundingHistorySection grounding={groundingWith([])} />);
  expect(screen.queryByTestId('grounding-history-section')).toBeNull();
});

test('H4: nothing rendered when grounding is absent', () => {
  render(<GroundingHistorySection />);
  expect(screen.queryByTestId('grounding-history-section')).toBeNull();
});

test('H5: fault entry shows fault codes in the "For" column', () => {
  render(<GroundingHistorySection grounding={groundingWith([FAULT_HISTORY_ENTRY])} />);
  expect(screen.getByTestId('grounding-history-table').textContent).toContain('P0A0F');
});

test('H6: recall entry shows campaign id in the "For" column', () => {
  render(<GroundingHistorySection grounding={groundingWith([RECALL_HISTORY_ENTRY])} />);
  expect(screen.getByTestId('grounding-history-table').textContent).toContain('MRD-2026-004');
});

test('H7: operator_override shows "Fleet operator (override)" (mutation: "Fleet operator" fails this)', () => {
  render(<GroundingHistorySection grounding={groundingWith([FAULT_HISTORY_ENTRY])} />);
  expect(screen.getByTestId('grounding-history-table').textContent).toContain('Fleet operator (override)');
});

test('H8: simulated_fleet_operator shows "Simulated fleet operator"', () => {
  render(<GroundingHistorySection grounding={groundingWith([SIM_HISTORY_ENTRY])} />);
  expect(screen.getByTestId('grounding-history-table').textContent).toContain('Simulated fleet operator');
});

test('H9: plain operator shows "Fleet operator"', () => {
  render(<GroundingHistorySection grounding={groundingWith([RECALL_HISTORY_ENTRY])} />);
  expect(screen.getByTestId('grounding-history-table').textContent).toContain('Fleet operator');
  expect(screen.getByTestId('grounding-history-table').textContent).not.toContain('(override)');
  expect(screen.getByTestId('grounding-history-table').textContent).not.toContain('Simulated');
});

test('H10: override reason shown in note column for override entry', () => {
  render(<GroundingHistorySection grounding={groundingWith([FAULT_HISTORY_ENTRY])} />);
  expect(screen.getByTestId('grounding-history-table').textContent)
    .toContain('Fault data was regenerated on 2026-11-03; no active fault.');
});

test('H11: note column is "—" for non-override entry', () => {
  render(<GroundingHistorySection grounding={groundingWith([RECALL_HISTORY_ENTRY])} />);
  const tbl = screen.getByTestId('grounding-history-table');
  // The dash should appear (no override_reason on recall entry)
  expect(tbl.textContent).toContain('—');
});

// ── Nullable grounded_at / returned_at / returned_by_kind ────────────────────

const NULL_FIELDS_HISTORY_ENTRY: GroundingHistoryEntry = {
  action_id: 'ACT-H-004',
  reason: 'fault',
  fault_codes: ['P0C00'],
  grounded_at: null,
  returned_at: null,
  returned_by_kind: null,
};

test('H12: row with all nullable date/kind fields renders em-dash without throwing', () => {
  // Must not throw (formatSnapshotDate(null) would throw before the fix)
  expect(() =>
    render(<GroundingHistorySection grounding={groundingWith([NULL_FIELDS_HISTORY_ENTRY])} />),
  ).not.toThrow();
  const tbl = screen.getByTestId('grounding-history-table');
  // null dates → "—" in grounded and returned columns
  expect(tbl.textContent).not.toContain('Invalid Date');
  // At least the fault code and a dash are present
  expect(tbl.textContent).toContain('P0C00');
  expect(tbl.textContent).toContain('—');
});

// ── onReturned is never called on a refusal ───────────────────────────────────

test.each([
  ['current_stop_driving_fault', { reason: 'current_stop_driving_fault', message: 'P0A0F is an active stop-driving fault.' }],
  ['no_fault_grounding',         { reason: 'no_fault_grounding' }],
  ['open_safety_recall',         { reason: 'open_safety_recall', campaign_ids: ['MRD-2026-004'] }],
  ['recall_status_unavailable',  { reason: 'recall_status_unavailable' }],
  ['health_cache_unavailable',   { reason: 'health_cache_unavailable' }],
] as const)('NR-409 %s: onReturned is NOT called on a 409 refusal', async (_, body) => {
  const onReturned = vi.fn();
  await setupAfterFaultRefusal(onReturned);
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'Fault data was regenerated; no active fault.');
  authFetch.mockResolvedValueOnce({
    status: 409, ok: false,
    json: () => Promise.resolve(body),
  });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(screen.getByTestId('rts-override-error')).toBeInTheDocument());
  expect(onReturned).not.toHaveBeenCalled();
});

test('NR-400: onReturned is NOT called on a 400', async () => {
  const onReturned = vi.fn();
  await setupAfterFaultRefusal(onReturned);
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'Fault data was regenerated; no active fault.');
  authFetch.mockResolvedValueOnce({ status: 400, ok: false, json: () => Promise.resolve({ detail: 'invalid' }) });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(screen.getByTestId('rts-override-error')).toBeInTheDocument());
  expect(onReturned).not.toHaveBeenCalled();
});

test('NR-500: onReturned is NOT called on a 500', async () => {
  const onReturned = vi.fn();
  await setupAfterFaultRefusal(onReturned);
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'Fault data was regenerated; no active fault.');
  authFetch.mockResolvedValueOnce({ status: 500, ok: false, json: () => Promise.reject(new Error('parse fail')) });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(screen.getByTestId('rts-override-error')).toBeInTheDocument());
  expect(onReturned).not.toHaveBeenCalled();
});

test('NR-network: onReturned is NOT called on a network error', async () => {
  const onReturned = vi.fn();
  await setupAfterFaultRefusal(onReturned);
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'Fault data was regenerated; no active fault.');
  authFetch.mockRejectedValueOnce(new Error('network'));
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(screen.getByTestId('rts-override-error')).toBeInTheDocument());
  expect(onReturned).not.toHaveBeenCalled();
});

// ── 400 shows server error string when present ────────────────────────────────

test('R5b: 400 with server error field shows the server error string verbatim', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const ta = screen.getByRole('textbox');
  await userEvent.type(ta, 'Fault data was regenerated; no active fault.');
  authFetch.mockResolvedValueOnce({
    status: 400, ok: false,
    json: () => Promise.resolve({ error: 'Reason contains a control character.' }),
  });
  await userEvent.click(screen.getByTestId('rts-override-confirm'));
  await waitFor(() => expect(screen.getByTestId('rts-override-error')).toBeInTheDocument());
  expect(screen.getByTestId('rts-override-error').textContent).toBe('Reason contains a control character.');
});

// ── Dialog shows all three D8 statements ─────────────────────────────────────

test('D8-statements: modal body contains the three required D8 statements', async () => {
  await setupAfterFaultRefusal();
  await userEvent.click(screen.getByTestId('rts-override-button'));
  const modalText = screen.getByTestId('rts-override-modal').textContent ?? '';
  // 1. Refused while a current stop-driving fault or open safety recall
  expect(modalText).toContain('current stop-driving fault');
  expect(modalText).toContain('open safety recall');
  // 2. Never ends a recall grounding
  expect(modalText).toContain('never ends a recall grounding');
  // 3. Reason and operator identity recorded
  expect(modalText).toContain('identity are recorded');
});
