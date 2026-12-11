// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Critical Events section — mounted beside LastKnownStateSection in the vehicle detail view
// (spec 2026-12-08-critical-events-engine T4.5 frontend half).
//
// Shows open episodes first, then recent (last 30 days) episodes, then per-event
// coverage (form in use and fallback reason).
//
// Read-only: no write buttons anywhere.
//
// 403 from the route renders the existing no-access state.
//
// Event names come from event_id (e.g. "critical_event.tire_fast_leak"), never from
// alert_code (which is an EVT_ code, never shown as a fault code per spec D7).

import React, { useEffect, useState } from 'react';
import {
  Alert,
  Box,
  Container,
  Header,
  SpaceBetween,
  StatusIndicator,
  Table,
} from '@cloudscape-design/components';

import {
  getVehicleCriticalEvents,
  type CriticalCoverageItem,
  type CriticalEpisode,
  type CriticalEventsResponse,
} from '../../../../api/criticalEventsClient';

export interface CriticalEventsSectionProps {
  vehicleId: string;
}

// ── Helpers ──────────────────────────────────────────────────────────────────

/** Derive the event_id from an episode's episodeKey ("EP#<event_id>#<ms>"). */
function eventIdFromEpisode(ep: CriticalEpisode): string {
  if (ep.event_id) return ep.event_id;
  const key = ep.episodeKey ?? '';
  const parts = key.split('#');
  return parts.length >= 2 ? parts[1] : key;
}

/** Format a millisecond timestamp as a locale date+time string, or "—" for null/0. */
function fmtMs(ms: number | null | undefined): string {
  if (!ms) return '—';
  return new Date(ms).toLocaleString();
}

/** Derive a short evidence summary from the episode.
 * Uses matchedLabel (e.g. "FL") and windows deltas, or falls back to evidenceCount. */
function evidenceSummary(ep: CriticalEpisode): string {
  const parts: string[] = [];
  if (ep.matchedLabel) parts.push(`label: ${ep.matchedLabel}`);
  if (Array.isArray(ep.windows) && ep.windows.length > 0) {
    parts.push(`${ep.windows.length} window${ep.windows.length === 1 ? '' : 's'}`);
  } else if (ep.evidenceCount != null && ep.evidenceCount > 0) {
    parts.push(`${ep.evidenceCount} reading${ep.evidenceCount === 1 ? '' : 's'}`);
  }
  return parts.join(', ') || '—';
}

// ── Episode table ─────────────────────────────────────────────────────────────

function EpisodeTable({
  episodes,
  'data-testid': testId,
}: {
  episodes: CriticalEpisode[];
  'data-testid'?: string;
}): React.JSX.Element {
  return (
    <Table
      data-testid={testId}
      variant="embedded"
      columnDefinitions={[
        {
          id: 'event',
          header: 'Event',
          cell: (ep: CriticalEpisode) => eventIdFromEpisode(ep),
        },
        {
          id: 'opened',
          header: 'Opened (car time)',
          cell: (ep: CriticalEpisode) => fmtMs(ep.openedAtCarMs),
        },
        {
          id: 'evidence',
          header: 'Evidence summary',
          cell: evidenceSummary,
        },
      ]}
      items={episodes}
      empty={<Box textAlign="center" padding="s" color="text-body-secondary">None</Box>}
    />
  );
}

// ── Coverage table ────────────────────────────────────────────────────────────

function CoverageTable({
  coverage,
}: {
  coverage: CriticalCoverageItem[];
}): React.JSX.Element {
  // Build rows: one per (coverage item × form entry).
  interface Row {
    id: string;
    eventId: string;
    formInUse: string;
    formName: string;
    state: string;
    reason: string;
  }

  const rows: Row[] = [];
  for (const item of coverage) {
    const eventId = item.event_id ?? item.episodeKey?.replace(/^COV#/, '') ?? '';
    const formInUse = item.formInUse ?? '—';
    if (item.forms && Object.keys(item.forms).length > 0) {
      for (const [formName, formCov] of Object.entries(item.forms)) {
        rows.push({
          id: `${eventId}/${formName}`,
          eventId,
          formInUse,
          formName,
          state: formCov.state ?? '—',
          reason: formCov.reason ?? '',
        });
      }
    } else {
      rows.push({
        id: eventId,
        eventId,
        formInUse,
        formName: '—',
        state: '—',
        reason: '',
      });
    }
  }

  return (
    <Table
      data-testid="critical-events-coverage-table"
      variant="embedded"
      columnDefinitions={[
        { id: 'event', header: 'Event', cell: (r: Row) => r.eventId },
        { id: 'form-in-use', header: 'Form in use', cell: (r: Row) => r.formInUse },
        { id: 'form', header: 'Form', cell: (r: Row) => r.formName },
        { id: 'state', header: 'State', cell: (r: Row) => r.state },
        {
          id: 'reason',
          header: 'Fallback reason',
          cell: (r: Row) => r.reason || '—',
        },
      ]}
      items={rows}
      empty={<Box textAlign="center" padding="s" color="text-body-secondary">No coverage data</Box>}
    />
  );
}

// ── Component ─────────────────────────────────────────────────────────────────

type LoadState =
  | { kind: 'loading' }
  | { kind: 'no-access' }
  | { kind: 'error'; message: string }
  | { kind: 'ready'; data: CriticalEventsResponse };

export default function CriticalEventsSection({ vehicleId }: CriticalEventsSectionProps) {
  const [state, setState] = useState<LoadState>({ kind: 'loading' });

  useEffect(() => {
    let cancelled = false;
    setState({ kind: 'loading' });
    getVehicleCriticalEvents(vehicleId)
      .then((data) => {
        if (!cancelled) setState({ kind: 'ready', data });
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        const status = typeof err === 'object' && err !== null && 'status' in err
          ? (err as { status: number }).status
          : null;
        if (status === 403) {
          setState({ kind: 'no-access' });
        } else {
          setState({
            kind: 'error',
            message: err instanceof Error ? err.message : 'Could not load critical events.',
          });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [vehicleId]);

  return (
    <Container
      header={<Header variant="h2">Critical events</Header>}
      data-testid="critical-events-section"
    >
      {state.kind === 'loading' && (
        <StatusIndicator type="loading" data-testid="critical-events-loading">
          Loading critical events…
        </StatusIndicator>
      )}

      {state.kind === 'no-access' && (
        <StatusIndicator type="info" data-testid="critical-events-no-access">
          Your account can&apos;t see this vehicle&apos;s critical events.
        </StatusIndicator>
      )}

      {state.kind === 'error' && (
        <Alert type="error" data-testid="critical-events-error">
          {state.message}
        </Alert>
      )}

      {state.kind === 'ready' && (
        <SpaceBetween size="m" data-testid="critical-events-ready">
          {/* Active (open) events */}
          <Container header={<Header variant="h3">Active events</Header>}>
            <EpisodeTable
              episodes={state.data.openEpisodes}
              data-testid="critical-events-open-table"
            />
          </Container>

          {/* Recent (last 30 days, closed) events */}
          <Container header={<Header variant="h3">Recent events (last 30 days)</Header>}>
            <EpisodeTable
              episodes={state.data.recentEpisodes}
              data-testid="critical-events-recent-table"
            />
          </Container>

          {/* Coverage per event */}
          <Container header={<Header variant="h3">Coverage</Header>}>
            <CoverageTable coverage={state.data.coverage} />
          </Container>
        </SpaceBetween>
      )}
    </Container>
  );
}
