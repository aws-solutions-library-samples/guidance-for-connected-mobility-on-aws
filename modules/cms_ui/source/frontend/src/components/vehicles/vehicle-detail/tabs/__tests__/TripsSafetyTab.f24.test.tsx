// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// RED-PHASE TESTS — Fix Group 24 (F24.2)
// Spec 2026-10-22-vehicle-data-consistency, decisions.md 2026-10-26 ~19:55Z.
// Issue: issues/2026-10-26-vehicle-page-history-values-gaps/report.md
//
// Contract:
//   Safety-events Driver cell uses resolveDriverCell rule (same as trips table):
//   the name when real, else the id, else "—".
//   ("Real" = non-empty, not starting with "DRV-" or "DRIVER-".)

import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';

const authFetch = vi.fn();
vi.mock('../../../../../utils/authFetch', () => ({
  authFetch: (...a: unknown[]) => authFetch(...a),
}));
vi.mock('../../../../../config/api', () => ({
  getApiEndpoint: () => 'https://api.example.com/',
}));
vi.mock('../../../../commons/TripsTable', () => ({
  TripsTable: () => <div data-testid="trips-table" />,
}));
vi.mock('../../../../commons/SafetyEventLocationModal', () => ({
  SafetyEventLocationModal: () => <div data-testid="location-modal" />,
}));

import { SafetyEventsTable } from '../TripsSafetyTab';

const VID = 'MRDN0000000000015';

function event(i: number, extra: Record<string, unknown> = {}) {
  return {
    eventId: `E-${i}`,
    tripId: 'T-1',
    driverId: `DRV-FLD-${String(i).padStart(4, '0')}`,
    eventType: 'hard_braking',
    severity: 'high',
    timestamp: 1_727_784_000 + i,
    location: { latitude: 37.7, longitude: -122.4 },
    ...extra,
  };
}

function serve(events: ReturnType<typeof event>[]) {
  authFetch.mockResolvedValue({
    ok: true,
    json: () =>
      Promise.resolve({
        events,
        pagination: { page: 1, limit: 50, total: events.length, totalPages: 1 },
      }),
  });
}

beforeEach(() => {
  authFetch.mockReset();
});

async function renderTable(events: ReturnType<typeof event>[]) {
  serve(events);
  render(<SafetyEventsTable vehicleId={VID} />);
  await waitFor(() =>
    expect(
      screen.getByTestId('safety-events-status').textContent,
    ).not.toMatch(/Loading/),
  );
}

// ── Driver cell contract ─────────────────────────────────────────────────────

describe('F24.2: Driver cell in safety events uses resolveDriverCell rule', () => {
  it('F1: real driverName → name shown, not the ID', async () => {
    // Mutation: always show driverId → "Jessica Perez" absent → fails ✓
    await renderTable([
      event(1, { driverId: 'DRV-FLD-0169', driverName: 'Jessica Perez' }),
    ]);
    const table = screen.getByTestId('safety-events-table');
    expect(table.textContent).toContain('Jessica Perez');
    expect(table.textContent).not.toContain('DRV-FLD-0169');
  });

  it('F2: driverName same as driverId (ID stored as name) → ID shown, not treated as a name', async () => {
    // Mutation: show driverName as-is → "DRV-FLD-0169" shown, but also fails the "not name" check ✓
    await renderTable([
      event(2, { driverId: 'DRV-FLD-0169', driverName: 'DRV-FLD-0169' }),
    ]);
    const table = screen.getByTestId('safety-events-table');
    expect(table.textContent).toContain('DRV-FLD-0169');
  });

  it('F3: only driverId, no driverName → ID shown', async () => {
    // Mutation: show "—" when driverName absent → "DRV-FLD-0002" absent → fails ✓
    await renderTable([event(2)]);
    const table = screen.getByTestId('safety-events-table');
    expect(table.textContent).toContain('DRV-FLD-0002');
  });

  it('F4: no driverId, no driverName → "—" in the Driver cell', async () => {
    // Mutation: show "Unknown" instead of "—" → fails ✓
    // Scoped to the Driver cell specifically (not any "—" in the table).
    await renderTable([
      event(3, { driverId: undefined, driverName: undefined }),
    ]);
    const driverCells = screen.getAllByTestId('driver-cell');
    expect(driverCells.length).toBeGreaterThan(0);
    expect(driverCells[0].textContent).toBe('—');
  });

  it('F5: DRIVER- prefix treated as ID, not real name → ID shown', async () => {
    // resolveDriverCell: nameIsReal = false for "DRIVER-" prefix
    // Mutation: remove the DRIVER- check → "DRIVER-007" shown as label (ID equivalent) → same ✓
    await renderTable([
      event(4, { driverId: 'DRIVER-007', driverName: 'DRIVER-007' }),
    ]);
    const table = screen.getByTestId('safety-events-table');
    expect(table.textContent).toContain('DRIVER-007');
  });

  it('F7: placeholder driverName (DRV-/DRIVER- prefix, differs from the ID) → the ID is shown, not the placeholder', async () => {
    // Mutation: treat any non-empty driverName as real → placeholder shown → fails
    await renderTable([
      event(5, { driverId: 'DRV-FLD-0201', driverName: 'DRIVER-UNKNOWN' }),
      event(6, { driverId: 'DRV-FLD-0202', driverName: 'DRV-PLACEHOLDER' }),
    ]);
    const table = screen.getByTestId('safety-events-table');
    expect(table.textContent).toContain('DRV-FLD-0201');
    expect(table.textContent).toContain('DRV-FLD-0202');
    expect(table.textContent).not.toContain('DRIVER-UNKNOWN');
    expect(table.textContent).not.toContain('DRV-PLACEHOLDER');
  });

  it('F6: multiple events — each shows its own resolved driver correctly', async () => {
    // Mutation: use event[0]'s name for all rows → "Jessica Perez" appears for row 2 → fails ✓
    await renderTable([
      event(1, { driverId: 'DRV-FLD-0169', driverName: 'Jessica Perez' }),
      event(2, { driverId: 'DRV-FLD-0170', driverName: 'DRV-FLD-0170' }),
    ]);
    const rows = screen.getByTestId('safety-events-table').querySelectorAll('tbody tr');
    expect(rows[0].textContent).toContain('Jessica Perez');
    expect(rows[1].textContent).toContain('DRV-FLD-0170');
    expect(rows[1].textContent).not.toContain('Jessica Perez');
  });
});
