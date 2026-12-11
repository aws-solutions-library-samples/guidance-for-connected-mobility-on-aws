// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Trips & Safety tab (spec 2026-09-30-cms-vehicle-detail-ia D2/D10). The trips
// table, then this vehicle's safety events, paged by the route
// (`GET /api/v1/vehicles/{id}/safety-events?page=&limit=`, which returns
// `pagination.totalPages`). Read-only: the only control on a row opens the
// event's location on a map.

import React, { Suspense, lazy, useEffect, useState } from 'react';
import {
  Badge,
  Box,
  Button,
  Container,
  Header,
  Pagination,
  SpaceBetween,
  StatusIndicator,
  Table,
} from '@cloudscape-design/components';
import { TripsTable } from '../../../commons/TripsTable';
import { getApiEndpoint } from '../../../../config/api';
import { authFetch } from '../../../../utils/authFetch';
import { resolveDriverLabel } from '../../../../utils/resolveDriverCell';

// Loaded on first use: the modal pulls in maplibre-gl, which the rest of the tab
// does not need.
const SafetyEventLocationModal = lazy(() =>
  import('../../../commons/SafetyEventLocationModal').then(m => ({
    default: m.SafetyEventLocationModal,
  }))
);

export interface TripsSafetyTabProps {
  vehicleId: string;
  tripsTotal: number;
}

/** Spec D10: at most 50 events per page. */
export const SAFETY_EVENTS_PAGE_SIZE = 50;

/** One row of the safety-events route. */
export interface SafetyEventRow {
  eventId?: string;
  tripId?: string;
  driverId?: string;
  /** Resolved driver name from the backend (Fix Group 24 F24.2). */
  driverName?: string;
  eventType?: string;
  severity?: string;
  /** Epoch seconds (the route converts milliseconds). */
  timestamp?: number;
  location?: { latitude?: number; longitude?: number };
  description?: string;
}

type EventsState =
  | { key: string; kind: 'failed'; at: string }
  | {
      key: string;
      kind: 'ok';
      at: string;
      events: SafetyEventRow[];
      totalPages: number;
      total: number;
    };

/**
 * Delegates to the shared `resolveDriverLabel` util so TripsTable and
 * SafetyEventsTable stay in sync (spec 2026-10-22-vehicle-data-consistency,
 * Fix Group 24 S7).
 */

function formatEventType(raw: string | undefined): string {
  if (!raw) return 'Unknown';
  return raw
    .replace(/[_-]+/g, ' ')
    .split(/\s+/)
    .filter(Boolean)
    .map(w => w.charAt(0).toUpperCase() + w.slice(1).toLowerCase())
    .join(' ');
}

function formatEventTime(ts: number | undefined): string {
  if (typeof ts !== 'number' || !Number.isFinite(ts) || ts <= 0) return '—';
  return new Date(ts > 9999999999 ? ts : ts * 1000).toLocaleString();
}

/** The route sends 0/0 when an event has no position; that is "unknown", not the Gulf of Guinea. */
function hasLocation(e: SafetyEventRow): boolean {
  const lat = e.location?.latitude;
  const lng = e.location?.longitude;
  return (
    typeof lat === 'number' &&
    typeof lng === 'number' &&
    Number.isFinite(lat) &&
    Number.isFinite(lng) &&
    !(lat === 0 && lng === 0)
  );
}

function severityColor(sev: string | undefined): 'red' | 'blue' | 'grey' {
  const s = (sev || '').toLowerCase();
  if (s === 'critical' || s === 'high') return 'red';
  if (s === 'medium') return 'blue';
  return 'grey';
}

export function SafetyEventsTable({ vehicleId }: { vehicleId: string }) {
  // The page belongs to a vehicle, so a vehicle change starts at page 1 without
  // first fetching the previous vehicle's page number.
  const [pageFor, setPageFor] = useState({ vehicleId, page: 1 });
  const page = pageFor.vehicleId === vehicleId ? pageFor.page : 1;
  const setPage = (n: number) => setPageFor({ vehicleId, page: n });
  const [state, setState] = useState<EventsState | undefined>(undefined);
  const [selected, setSelected] = useState<SafetyEventRow | null>(null);
  const key = `${vehicleId}|${page}`;


  useEffect(() => {
    let cancelled = false;
    const settle = (s: EventsState) => {
      if (!cancelled) setState(s);
    };
    (async () => {
      const at = new Date().toISOString();
      const apiEndpoint = getApiEndpoint();
      if (!apiEndpoint) return settle({ key, kind: 'failed', at });
      try {
        const res = await authFetch(
          `${apiEndpoint}api/v1/vehicles/${encodeURIComponent(vehicleId)}/safety-events?page=${page}&limit=${SAFETY_EVENTS_PAGE_SIZE}`
        );
        const body = res.ok ? await res.json() : null;
        if (!body || !Array.isArray(body.events)) return settle({ key, kind: 'failed', at });
        const totalPages = Number(body.pagination?.totalPages);
        const total = Number(body.pagination?.total);
        settle({
          key,
          kind: 'ok',
          at,
          events: body.events as SafetyEventRow[],
          totalPages: Number.isFinite(totalPages) && totalPages > 0 ? totalPages : 1,
          total: Number.isFinite(total) ? total : body.events.length,
        });
      } catch {
        settle({ key, kind: 'failed', at });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps

  const current = state && state.key === key ? state : undefined;
  const checked = current ? new Date(current.at).toLocaleString() : '';
  const route = `/api/v1/vehicles/${vehicleId}/safety-events`;

  let body: React.ReactNode;
  if (!current) {
    body = <StatusIndicator type='loading'>Loading safety events…</StatusIndicator>;
  } else if (current.kind === 'failed') {
    body = (
      <StatusIndicator type='warning'>{`Safety events could not be loaded. Last attempt ${checked}.`}</StatusIndicator>
    );
  } else if (current.events.length === 0 && page > 1) {
    body = <StatusIndicator type="info">No safety events on this page.</StatusIndicator>;
  } else if (current.events.length === 0) {
    body = (
      <StatusIndicator type='info'>{`No safety events for this vehicle. Checked ${route} at ${checked}.`}</StatusIndicator>
    );
  } else {
    body = (
      <Table
        data-testid='safety-events-table'
        variant='embedded'
        items={current.events}
        columnDefinitions={[
          { id: 'time', header: 'Time', cell: e => formatEventTime(e.timestamp), width: 190 },
          { id: 'type', header: 'Event', cell: e => formatEventType(e.eventType) },
          {
            id: 'severity',
            header: 'Severity',
            cell: e => <Badge color={severityColor(e.severity)}>{e.severity || 'Unknown'}</Badge>,
            width: 110,
          },
          { id: 'driver', header: 'Driver', cell: e => {
              const label = resolveDriverLabel(e);
              return <span data-testid="driver-cell">{label ?? '—'}</span>;
            } },
          {
            id: 'location',
            header: 'Location',
            cell: e =>
              hasLocation(e) ? (
                <span data-testid='safety-event-location'>
                  <Button variant='inline-link' onClick={() => setSelected(e)}>
                    View on map
                  </Button>
                </span>
              ) : (
                '—'
              ),
            width: 130,
          },
        ]}
      />
    );
  }

  // Never fewer pages than the one shown, so an empty later page keeps a way back.
  const pagesCount = Math.max(current?.kind === 'ok' ? current.totalPages : 1, page);
  return (
    <Container
      header={
        <Header
          variant='h2'
          counter={current?.kind === 'ok' ? `(${current.total})` : undefined}
          actions={
            pagesCount > 1 ? (
              <Pagination
                currentPageIndex={page}
                pagesCount={pagesCount}
                onChange={({ detail }) => setPage(detail.currentPageIndex)}
              />
            ) : undefined
          }
        >
          Safety events
        </Header>
      }
    >
      <SpaceBetween size='s'>
        <div data-testid='safety-events-status'>{body}</div>
      </SpaceBetween>
      {selected && hasLocation(selected) && (
        <Suspense fallback={null}>
          <SafetyEventLocationModal
            visible
            onDismiss={() => setSelected(null)}
            eventLocation={{
              latitude: selected.location!.latitude as number,
              longitude: selected.location!.longitude as number,
            }}
            eventDetails={{
              eventType: selected.eventType || 'unknown',
              severity: selected.severity || 'unknown',
              vehicleId,
              timestamp: typeof selected.timestamp === 'number' ? selected.timestamp : 0,
              description: selected.description,
            }}
          />
        </Suspense>
      )}
    </Container>
  );
}

const TripsSafetyTab: React.FC<TripsSafetyTabProps> = ({ vehicleId, tripsTotal }) => (
  <SpaceBetween size='l'>
    <TripsTable
      vehicleId={vehicleId}
      showVehicleColumn={false}
      showDriverColumn={true}
      totalTripsCount={tripsTotal}
    />
    {/* Keyed by vehicle: a different vehicle starts fresh at page 1. */}
    <SafetyEventsTable key={vehicleId} vehicleId={vehicleId} />
  </SpaceBetween>
);

export default TripsSafetyTab;
