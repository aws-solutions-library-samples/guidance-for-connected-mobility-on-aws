// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia, Task 5.2 (D10): Trips & Safety shows the
// trips table, then this vehicle's safety events paged by the route. The empty
// state names the route and the check time; a failed read is its own state.

import React from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';

const authFetch = vi.fn();
vi.mock('../../../../../utils/authFetch', () => ({ authFetch: (...a: unknown[]) => authFetch(...a) }));
vi.mock('../../../../../config/api', () => ({ getApiEndpoint: () => 'https://api.example.com/' }));
vi.mock('../../../../commons/TripsTable', () => ({
  TripsTable: (p: { vehicleId: string }) => <div data-testid="trips-table">{p.vehicleId}</div>,
}));
vi.mock('../../../../commons/SafetyEventLocationModal', () => ({
  SafetyEventLocationModal: (p: { eventLocation: { latitude: number; longitude: number } }) => (
    <div data-testid="location-modal">{`${p.eventLocation.latitude},${p.eventLocation.longitude}`}</div>
  ),
}));

import TripsSafetyTab, { SAFETY_EVENTS_PAGE_SIZE, SafetyEventsTable } from '../TripsSafetyTab';

const NOW = new Date('2026-10-01T12:00:00Z').getTime();
const VID = 'MRDN0000000000015';

function event(i: number, extra: Record<string, unknown> = {}) {
  return {
    eventId: `E-${i}`,
    tripId: 'T-1',
    driverId: 'DRV-0001',
    eventType: 'hard_braking',
    severity: 'high',
    timestamp: 1_727_784_000 + i,
    location: { latitude: 37.7 + i / 1000, longitude: -122.4 },
    description: `event ${i}`,
    ...extra,
  };
}

/** The route's paging: slice a fixture by page and limit, as main_api does. */
function serve(all: ReturnType<typeof event>[]) {
  authFetch.mockImplementation((url: string) => {
    const u = new URL(url);
    const page = Number(u.searchParams.get('page'));
    const limit = Number(u.searchParams.get('limit'));
    const events = all.slice((page - 1) * limit, page * limit);
    return Promise.resolve({
      ok: true,
      json: () => Promise.resolve({ events, pagination: { page, limit, total: all.length, totalPages: Math.ceil(all.length / limit) } }),
    });
  });
}

async function renderTab() {
  render(<TripsSafetyTab vehicleId={VID} tripsTotal={3} />);
  await waitFor(() => expect(screen.getByTestId('safety-events-status').textContent).not.toMatch(/Loading/));
  return screen.getByTestId('safety-events-status');
}

beforeEach(() => {
  authFetch.mockReset();
  vi.useFakeTimers({ shouldAdvanceTime: true, toFake: ['Date'] });
  vi.setSystemTime(NOW);
});
afterEach(() => vi.useRealTimers());

test('mounts the trips table, then three events', async () => {
  serve([event(1), event(2), event(3)]);
  await renderTab();
  expect(screen.getByTestId('trips-table')).toHaveTextContent(VID);
  const table = screen.getByTestId('safety-events-table');
  expect(table.querySelectorAll('tbody tr')).toHaveLength(3);
  expect(screen.getAllByText('Hard Braking')).toHaveLength(3);
  expect(authFetch).toHaveBeenCalledWith(
    `https://api.example.com/api/v1/vehicles/${VID}/safety-events?page=1&limit=${SAFETY_EVENTS_PAGE_SIZE}`,
  );
});

test('pages through the route: 60 events are 50 on page 1 and 10 on page 2', async () => {
  serve(Array.from({ length: 60 }, (_, i) => event(i)));
  await renderTab();
  expect(screen.getByTestId('safety-events-table').querySelectorAll('tbody tr')).toHaveLength(50);
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: '2' }));
  });
  await waitFor(() => expect(screen.getByTestId('safety-events-table').querySelectorAll('tbody tr')).toHaveLength(10));
  expect(authFetch).toHaveBeenLastCalledWith(
    `https://api.example.com/api/v1/vehicles/${VID}/safety-events?page=2&limit=${SAFETY_EVENTS_PAGE_SIZE}`,
  );
});

test('empty: names the route and the check time, and is not a success indicator', async () => {
  serve([]);
  const el = await renderTab();
  expect(el.textContent).toBe(
    `No safety events for this vehicle. Checked /api/v1/vehicles/${VID}/safety-events at ${new Date(NOW).toLocaleString()}.`,
  );
  expect(el.querySelector('[class*="status-success"]')).toBeNull();
});

test('a failed read is its own state, never "no safety events"', async () => {
  authFetch.mockResolvedValue({ ok: false, json: () => Promise.resolve({ error: 'Access denied' }) });
  const el = await renderTab();
  expect(el.textContent).toBe(`Safety events could not be loaded. Last attempt ${new Date(NOW).toLocaleString()}.`);
  expect(el.textContent).not.toMatch(/no safety events/i);
});

test('a body without an events list is a failed read', async () => {
  authFetch.mockResolvedValue({ ok: true, json: () => Promise.resolve({ pagination: { totalPages: 0 } }) });
  const el = await renderTab();
  expect(el.textContent).toMatch(/^Safety events could not be loaded\./);
});

test('the location link opens the map modal at the event', async () => {
  serve([event(1)]);
  await renderTab();
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'View on map' }));
  });
  expect(await screen.findByTestId('location-modal')).toHaveTextContent('37.701,-122.4');
});

test('an event with no position offers no map link', async () => {
  serve([event(1, { location: { latitude: 0, longitude: 0 } })]);
  await renderTab();
  expect(screen.queryByRole('button', { name: 'View on map' })).toBeNull();
});


test('an empty page past the first says so', async () => {
  // Two pages declared, but page 2 comes back empty (rows deleted between requests).
  authFetch.mockImplementation((url: string) => {
    const page = Number(new URL(url).searchParams.get('page'));
    const events = page === 1 ? [event(1)] : [];
    return Promise.resolve({ ok: true, json: () => Promise.resolve({ events, pagination: { page, limit: 50, total: 51, totalPages: 2 } }) });
  });
  await renderTab();
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: '2' }));
  });
  await waitFor(() => expect(screen.getByTestId('safety-events-status').textContent).toBe('No safety events on this page.'));
});

// The table itself, without the tab's remount-by-key, so its own guard is tested.
test('a vehicle change starts at page 1 and never requests the old page for the new vehicle', async () => {
  serve(Array.from({ length: 60 }, (_, i) => event(i)));
  const { rerender } = render(<SafetyEventsTable vehicleId="VEH-A" />);
  await waitFor(() => expect(screen.getByTestId('safety-events-table')).toBeInTheDocument());
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: '2' }));
  });
  await waitFor(() => expect(authFetch).toHaveBeenLastCalledWith(expect.stringContaining('/VEH-A/safety-events?page=2&')));
  authFetch.mockClear();
  rerender(<SafetyEventsTable vehicleId="VEH-B" />);
  await waitFor(() => expect(authFetch).toHaveBeenCalled());
  const urls = authFetch.mock.calls.map((c) => String(c[0]));
  expect(urls.some((u) => u.includes('/VEH-B/safety-events?page=1&'))).toBe(true);
  expect(urls.some((u) => u.includes('/VEH-B/safety-events?page=2&'))).toBe(false);
});


test('returning to a vehicle starts again at page 1 (the tab remounts the table per vehicle)', async () => {
  serve(Array.from({ length: 60 }, (_, i) => event(i)));
  const { rerender } = render(<TripsSafetyTab vehicleId="VEH-A" tripsTotal={0} />);
  await waitFor(() => expect(screen.getByTestId('safety-events-table')).toBeInTheDocument());
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: '2' }));
  });
  await waitFor(() => expect(authFetch).toHaveBeenLastCalledWith(expect.stringContaining('/VEH-A/safety-events?page=2&')));
  rerender(<TripsSafetyTab vehicleId="VEH-B" tripsTotal={0} />);
  authFetch.mockClear();
  rerender(<TripsSafetyTab vehicleId="VEH-A" tripsTotal={0} />);
  await waitFor(() => expect(authFetch).toHaveBeenCalled());
  const urls = authFetch.mock.calls.map((c) => String(c[0]));
  expect(urls.some((u) => u.includes('/VEH-A/safety-events?page=1&'))).toBe(true);
  expect(urls.some((u) => u.includes('/VEH-A/safety-events?page=2&'))).toBe(false);
});

test('an empty later page that reports one page keeps the page control', async () => {
  authFetch.mockImplementation((url: string) => {
    const page = Number(new URL(url).searchParams.get('page'));
    const body = page === 1
      ? { events: [event(1)], pagination: { page, limit: 50, total: 51, totalPages: 2 } }
      : { events: [], pagination: { page, limit: 50, total: 1, totalPages: 1 } };
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  });
  await renderTab();
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: '2' }));
  });
  await waitFor(() => expect(screen.getByTestId('safety-events-status').textContent).toBe('No safety events on this page.'));
  expect(screen.getByRole('button', { name: '1' })).toBeInTheDocument();
});


// ── Task 6.6: null severity → "Unknown" (grey badge) ────────────────────────
// The route now returns null for a missing severity. The table must render
// "Unknown" with a grey badge, not "medium" with a blue badge.
// Mutation: in TripsSafetyTab.tsx change `e.severity || 'Unknown'` to
// `e.severity || 'medium'` → the "Unknown" assertion fails.

test('an event with null severity renders "Unknown" (not "medium")', async () => {
  serve([event(1, { severity: null })]);
  await renderTab();
  expect(screen.getByText('Unknown')).toBeInTheDocument();
  expect(screen.queryByText('medium')).toBeNull();
});

test('an event with a defined severity renders it as-is', async () => {
  serve([event(1, { severity: 'high' })]);
  await renderTab();
  // The badge renders the raw route value (no title-casing); null check proves
  // 'Unknown' does not appear when a real severity is present.
  expect(screen.queryByText('Unknown')).toBeNull();
  expect(screen.getByText('high')).toBeInTheDocument();
});
