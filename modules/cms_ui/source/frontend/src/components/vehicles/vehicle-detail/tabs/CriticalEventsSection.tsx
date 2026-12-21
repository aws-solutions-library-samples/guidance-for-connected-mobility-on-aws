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

import React, { useEffect, useMemo, useState } from 'react';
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
import { episodeEventId, episodeGeofenceId } from '../../../../api/episodeKey';
import type { MaintenanceAlert } from '../vehicleDetailTypes';

export interface CriticalEventsSectionProps {
  vehicleId: string;
  /**
   * The vehicle's maintenance alerts (stage 2 D4). A P2 low-pressure alert
   * (`maintenance.tire_pressure`) whose wheel matches an OPEN episode's `alertGroup`
   * (`tire:<wheel>`) is shown as a member line under that episode. Optional: absent
   * means no grouping.
   */
  maintenanceAlerts?: readonly MaintenanceAlert[];
}

// ── Alert groups (stage 2 D4) ────────────────────────────────────────────────

/** The catalog event the P2 low-pressure row is written under (seed_signal_catalog.py, < 25 PSI). */
export const LOW_PRESSURE_ALERT_TYPE = 'maintenance.tire_pressure';

type Wheel = 'FL' | 'FR' | 'RL' | 'RR';

/**
 * The wheel a P2 low-pressure alert fired on, from its `triggerField` (the telemetry field
 * EventCatalogEvaluator matched): `tire_pressure_fl`, `tire_fl`, `tiresFLPressure`, or a VSS
 * path `…Axle.Row1.Wheel.Left.Tire.Pressure`. Anything else → null (not grouped).
 */
export function lowPressureWheel(alert: MaintenanceAlert): Wheel | null {
  if (alert.alertType !== LOW_PRESSURE_ALERT_TYPE) return null;
  const field = typeof alert.triggerField === 'string' ? alert.triggerField : '';
  const f = field.toLowerCase();
  const m =
    /^tire_pressure_(fl|fr|rl|rr)$/.exec(f) ??
    /^tire_(fl|fr|rl|rr)$/.exec(f) ??
    /^tires(fl|fr|rl|rr)pressure$/.exec(f);
  if (m) return m[1].toUpperCase() as Wheel;
  const vss = /axle\.row([12])\.wheel\.(left|right)\.tire\.pressure$/.exec(f);
  if (vss) {
    return `${vss[1] === '1' ? 'F' : 'R'}${vss[2] === 'left' ? 'L' : 'R'}` as Wheel;
  }
  return null;
}

type GroupedEpisode = CriticalEpisode & { alertGroup?: string };

/**
 * Group P2 low-pressure alerts under the OPEN episode whose `alertGroup` is `tire:<same wheel>`.
 * Returns the members per episodeKey and the alerts left ungrouped (shown as today). An alert
 * whose wheel can't be read, or with no OPEN episode on that wheel, is never grouped.
 */
export function groupLowPressureAlerts(
  episodes: readonly CriticalEpisode[],
  alerts: readonly MaintenanceAlert[],
): { members: Map<string, MaintenanceAlert[]>; ungrouped: MaintenanceAlert[] } {
  const openByWheel = new Map<string, string>();
  for (const ep of (Array.isArray(episodes) ? episodes : []) as readonly GroupedEpisode[]) {
    if (ep.status !== 'OPEN' || typeof ep.alertGroup !== 'string') continue;
    const m = /^tire:(FL|FR|RL|RR)$/.exec(ep.alertGroup);
    if (m && !openByWheel.has(m[1])) openByWheel.set(m[1], ep.episodeKey);
  }
  const members = new Map<string, MaintenanceAlert[]>();
  const ungrouped: MaintenanceAlert[] = [];
  for (const alert of Array.isArray(alerts) ? alerts : []) {
    const wheel = lowPressureWheel(alert);
    const epKey = wheel !== null ? openByWheel.get(wheel) : undefined;
    if (epKey === undefined) {
      ungrouped.push(alert);
      continue;
    }
    const list = members.get(epKey) ?? [];
    list.push(alert);
    members.set(epKey, list);
  }
  return { members, ungrouped };
}

// ── Helpers ──────────────────────────────────────────────────────────────────

/** The episode's event_id: `eventId` attribute, stage 1 `event_id`, else the parsed key with `@<fence>` stripped (D4). */
function eventIdFromEpisode(ep: CriticalEpisode): string {
  return episodeEventId(ep);
}

/** The fence a fence episode belongs to: its `fenceName`, else its geofence ID; null for non-fence episodes. */
function fenceFromEpisode(ep: CriticalEpisode): string | null {
  const geofenceId = episodeGeofenceId({ geofenceId: ep.geofenceId ?? undefined, episodeKey: ep.episodeKey });
  if (geofenceId === null && !ep.fenceName) return null;
  return ep.fenceName || geofenceId;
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
  members,
  'data-testid': testId,
}: {
  episodes: CriticalEpisode[];
  /** Grouped alert members per episodeKey (stage 2 D4); open table only. */
  members?: Map<string, MaintenanceAlert[]>;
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
          cell: (ep: CriticalEpisode) => {
            const grouped = members?.get(ep.episodeKey) ?? [];
            const fence = fenceFromEpisode(ep);
            if (grouped.length === 0 && fence === null) return eventIdFromEpisode(ep);
            return (
              <SpaceBetween size="xxxs">
                <span>{eventIdFromEpisode(ep)}</span>
                {fence !== null && (
                  <Box fontSize="body-s" color="text-body-secondary">
                    Fence: {fence}
                  </Box>
                )}
                {grouped.map((a) => (
                  <Box
                    key={a.alertId}
                    fontSize="body-s"
                    color="text-body-secondary"
                    data-testid={`critical-events-group-member-${a.alertId}`}
                  >
                    Also raised: {a.description || a.alertType} ({a.severity})
                  </Box>
                ))}
              </SpaceBetween>
            );
          },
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

export default function CriticalEventsSection({ vehicleId, maintenanceAlerts }: CriticalEventsSectionProps) {
  const [state, setState] = useState<LoadState>({ kind: 'loading' });
  const grouping = useMemo(
    () =>
      state.kind === 'ready'
        ? groupLowPressureAlerts(state.data.openEpisodes ?? [], maintenanceAlerts ?? [])
        : null,
    [state, maintenanceAlerts],
  );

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
              members={grouping?.members}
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
