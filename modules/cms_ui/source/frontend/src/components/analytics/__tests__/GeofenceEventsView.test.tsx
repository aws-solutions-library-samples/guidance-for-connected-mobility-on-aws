// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Geofence Events page (spec 2026-12-12-geofencing D12; T2.5 red tests, built in T4.2).
 *
 * The page stops being a "not connected" stub (F8) and reads `GET /api/v1/geofence-events` (T3.8).
 *
 * Expected modules and exports:
 *   src/components/analytics/GeofenceEventsView.tsx      (exists as a stub today)
 *     export default function GeofenceEventsView(): JSX.Element
 *     test IDs: 'geofence-events' (root), 'geofence-events-table', 'geofence-events-count-total',
 *               'geofence-events-count-open', 'geofence-events-count-high', 'geofence-events-empty',
 *               'geofence-events-no-access', 'geofence-events-earlier-link'
 *     columns, in order: Time, Vehicle, Fence, Event, Status, Severity
 *     event cell: fleetEventLabel(ep) (geofenceEventLabels.ts, D8 signed texts)
 *     "Earlier events" link: Safety page `/alerts/safety?eventType=geofence_*` (D10)
 *   src/api/criticalEventsClient.ts
 *     export interface GeofenceEventEpisode {
 *       vehicleId: string; episodeKey: string; eventId?: string; geofenceId?: string; fenceName?: string;
 *       status: string; severity?: 'p0' | 'high' | 'info'; openedAtCarMs: number; detectedAt?: number;
 *       form?: string; activeHours?: string | { days?: string[]; start: string; end: string } | null;
 *       minutes?: number; limitKph?: number; alertCode?: string;
 *     }
 *     export interface GeofenceEventsResponse { episodes: GeofenceEventEpisode[] }
 *     export function getGeofenceEvents(q: { window: '24h' | '7d'; status: 'open' | 'all' }):
 *       Promise<GeofenceEventsResponse>   // throws { status: 403 } on 403
 *
 * Response field names are this file's proposal; T2.3/T3.8 own the route, so keep the two in step.
 *
 * Follow-on for T4.2: `src/__tests__/fi-dead-controls.test.tsx` asserts this page shows NOT_CONNECTED_REASON and
 * has no link or digit; its "Geofence Events" row has to be removed when the page is wired.
 */

import React from 'react';
import { act, cleanup, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import GeofenceEventsView from '../GeofenceEventsView';

const mockGetGeofenceEvents = vi.fn();

vi.mock('../../../api/criticalEventsClient', () => ({
  getGeofenceEvents: (q: unknown) => mockGetGeofenceEvents(q),
  getVehicleCriticalEvents: vi.fn(),
}));

const NOW_MS = 1_765_550_000_000; // 2025-12-12
const MIN = 60 * 1000;

function episodes() {
  return [
    {
      vehicleId: 'MRDN0000001000031',
      episodeKey: `EP#critical_event.geofence_enter@gf-0123456789ab#${NOW_MS - 10 * MIN}`,
      eventId: 'critical_event.geofence_enter',
      geofenceId: 'gf-0123456789ab',
      fenceName: 'Depot North',
      status: 'OPEN',
      severity: 'info',
      openedAtCarMs: NOW_MS - 10 * MIN,
      alertCode: 'EVT_GEOFENCE_ENTER',
    },
    {
      vehicleId: 'MRDN0000001000032',
      episodeKey: `EP#critical_event.geofence_exit@gf-aaaabbbbcccc#${NOW_MS - 60 * MIN}`,
      eventId: 'critical_event.geofence_exit',
      geofenceId: 'gf-aaaabbbbcccc',
      fenceName: 'Yard South',
      status: 'CLEARED',
      severity: 'info',
      openedAtCarMs: NOW_MS - 60 * MIN,
      activeHours: '20:00-06:00', // the engine's shape (ActiveHours.label())
      alertCode: 'EVT_GEOFENCE_EXIT',
    },
    {
      vehicleId: 'MRDN0000001000033',
      episodeKey: `EP#critical_event.vehicle_moved#${NOW_MS - 5 * MIN}`,
      eventId: 'critical_event.vehicle_moved',
      form: 'moving_ignition_off',
      status: 'OPEN',
      severity: 'high',
      openedAtCarMs: NOW_MS - 5 * MIN,
      alertCode: 'EVT_VEHICLE_MOVED',
    },
    {
      vehicleId: 'MRDN0000001000034',
      episodeKey: `EP#critical_event.geofence_dwell@gf-ddddeeeeffff#${NOW_MS - 120 * MIN}`,
      eventId: 'critical_event.geofence_dwell',
      geofenceId: 'gf-ddddeeeeffff',
      fenceName: 'Customer lot',
      status: 'CLOSED_FENCE_CHANGED',
      severity: 'info',
      minutes: 45,
      openedAtCarMs: NOW_MS - 120 * MIN,
      alertCode: 'EVT_GEOFENCE_DWELL',
    },
  ];
}

function renderView() {
  return render(
    <MemoryRouter>
      <GeofenceEventsView />
    </MemoryRouter>,
  );
}

async function flush() {
  await act(() => Promise.resolve());
  await act(() => Promise.resolve());
}

beforeEach(() => {
  (window as unknown as { runtimeConfig: unknown }).runtimeConfig = { apiEndpoint: 'https://cms.example.invalid/' };
  vi.useFakeTimers({ now: NOW_MS, toFake: ['Date'] });
  mockGetGeofenceEvents.mockReset();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('GeofenceEventsView', () => {
  it('reads the geofence-events route (no longer a not-connected stub)', async () => {
    mockGetGeofenceEvents.mockResolvedValue({ episodes: episodes() });
    renderView();
    await flush();
    expect(mockGetGeofenceEvents).toHaveBeenCalled();
    expect(mockGetGeofenceEvents.mock.calls[0][0]).toMatchObject({ window: '24h' });
    expect(screen.getByTestId('geofence-events').textContent).not.toMatch(/not connected/i);
  });

  it('columns are time, vehicle, fence, event, status, severity, in that order', async () => {
    mockGetGeofenceEvents.mockResolvedValue({ episodes: episodes() });
    renderView();
    await flush();
    const table = screen.getByTestId('geofence-events-table');
    const headers = within(table).getAllByRole('columnheader').map((h) => (h.textContent ?? '').trim());
    expect(headers).toEqual(['Time', 'Vehicle', 'Fence', 'Event', 'Status', 'Severity']);
  });

  it('a row shows the vehicle, the fence name, the signed fleet label, status and severity', async () => {
    mockGetGeofenceEvents.mockResolvedValue({ episodes: episodes() });
    renderView();
    await flush();
    const table = screen.getByTestId('geofence-events-table');
    const rows = within(table).getAllByRole('row').slice(1); // drop the header row
    expect(rows).toHaveLength(4);

    const enterRow = rows.find((r) => (r.textContent ?? '').includes('MRDN0000001000031'))!;
    expect(enterRow).toBeTruthy();
    expect(enterRow.textContent).toContain('Depot North');
    expect(enterRow.textContent).toContain('Entered Depot North');
    expect(enterRow.textContent).toMatch(/open/i);
    expect(enterRow.textContent).toMatch(/info/i);
    expect(enterRow.textContent).toMatch(/\d{4}/); // a formatted date/time

    const exitRow = rows.find((r) => (r.textContent ?? '').includes('MRDN0000001000032'))!;
    expect(exitRow.textContent).toContain('Left Yard South outside 20:00-06:00');
    expect(exitRow.textContent).not.toMatch(/\bopen\b/i);

    const movedRow = rows.find((r) => (r.textContent ?? '').includes('MRDN0000001000033'))!;
    expect(movedRow.textContent).toContain('Moving with the ignition off');
    expect(movedRow.textContent).toMatch(/high/i);

    const dwellRow = rows.find((r) => (r.textContent ?? '').includes('MRDN0000001000034'))!;
    expect(dwellRow.textContent).toContain('In Customer lot for over 45 min');
    // Any status other than OPEN reads as closed (stage 2 decision 23); the raw enum is not shown.
    expect(dwellRow.textContent).not.toContain('CLOSED_FENCE_CHANGED');
    expect(dwellRow.textContent).not.toMatch(/\bopen\b/i);
  });

  it('never shows an EVT_ code, a raw @ episode key, or a placeholder marker', async () => {
    mockGetGeofenceEvents.mockResolvedValue({ episodes: episodes() });
    renderView();
    await flush();
    const text = screen.getByTestId('geofence-events').textContent ?? '';
    expect(text).not.toMatch(/EVT_/);
    expect(text).not.toContain('@gf-');
    expect(text).not.toContain('EP#');
    expect(text).not.toMatch(/Q-G-PLACEHOLDER/);
  });

  it('counts at the top: total, open, high', async () => {
    mockGetGeofenceEvents.mockResolvedValue({ episodes: episodes() });
    renderView();
    await flush();
    expect(screen.getByTestId('geofence-events-count-total').textContent).toMatch(/\b4\b/);
    expect(screen.getByTestId('geofence-events-count-open').textContent).toMatch(/\b2\b/);
    expect(screen.getByTestId('geofence-events-count-high').textContent).toMatch(/\b1\b/);
  });

  it('a truncated response shows the "list incomplete" notice above the counts', async () => {
    mockGetGeofenceEvents.mockResolvedValue({ episodes: episodes(), truncated: true });
    renderView();
    await flush();
    const notice = screen.getByTestId('geofence-events-truncated');
    expect(notice.textContent).toBe('List incomplete: counts cover the first page of results.');
    expect(notice.compareDocumentPosition(screen.getByTestId('geofence-events-count-total')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('a response without `truncated` reads as truncated (anything but false)', async () => {
    mockGetGeofenceEvents.mockResolvedValue({ episodes: episodes() });
    renderView();
    await flush();
    expect(screen.getByTestId('geofence-events-truncated')).toBeTruthy();
  });

  it('truncated: false shows no notice', async () => {
    mockGetGeofenceEvents.mockResolvedValue({ episodes: episodes(), truncated: false });
    renderView();
    await flush();
    expect(screen.queryByTestId('geofence-events-truncated')).toBeNull();
  });

  it("the speed label uses the episode's speedUnit (km/h)", async () => {
    mockGetGeofenceEvents.mockResolvedValue({
      episodes: [{
        vehicleId: 'MRDN0000001000035',
        episodeKey: `EP#critical_event.geofence_speed@gf-school-1#${NOW_MS - MIN}`,
        eventId: 'critical_event.geofence_speed',
        geofenceId: 'gf-school-1',
        fenceName: 'School zone',
        status: 'OPEN',
        severity: 'high',
        limitKph: 50,
        speedUnit: 'km/h',
        openedAtCarMs: NOW_MS - MIN,
      }],
      truncated: false,
    });
    renderView();
    await flush();
    expect(screen.getByTestId('geofence-events-table').textContent).toContain('Over the 50 km/h limit in School zone');
  });

  it('empty scope (operator with no fleets, route returns no episodes): empty state and zero counts', async () => {
    mockGetGeofenceEvents.mockResolvedValue({ episodes: [] });
    renderView();
    await flush();
    expect(screen.getByTestId('geofence-events-empty')).toBeTruthy();
    expect(screen.getByTestId('geofence-events-count-total').textContent).toMatch(/\b0\b/);
    expect(screen.getByTestId('geofence-events-count-open').textContent).toMatch(/\b0\b/);
    expect(screen.getByTestId('geofence-events-count-high').textContent).toMatch(/\b0\b/);
  });

  it('403 shows the no-access state, not a table', async () => {
    mockGetGeofenceEvents.mockRejectedValue(Object.assign(new Error('403'), { status: 403 }));
    renderView();
    await flush();
    expect(screen.getByTestId('geofence-events-no-access')).toBeTruthy();
    expect(screen.queryByTestId('geofence-events-table')).toBeNull();
  });

  it('"Earlier events" links to the Safety page filtered to geofence_*', async () => {
    mockGetGeofenceEvents.mockResolvedValue({ episodes: [] });
    renderView();
    await flush();
    const link = screen.getByTestId('geofence-events-earlier-link');
    const anchor = link.tagName === 'A' ? link : link.querySelector('a');
    expect(anchor).toBeTruthy();
    expect(anchor!.textContent).toMatch(/earlier events/i);
    const url = new URL(anchor!.getAttribute('href') ?? '', 'https://ui.example.invalid');
    expect(url.pathname).toBe('/alerts/safety');
    expect(url.searchParams.get('eventType')).toBe('geofence_*');
  });

  it('the earlier-events link is shown alongside a populated table too', async () => {
    mockGetGeofenceEvents.mockResolvedValue({ episodes: episodes() });
    renderView();
    await flush();
    expect(screen.getByTestId('geofence-events-earlier-link')).toBeTruthy();
  });
});
