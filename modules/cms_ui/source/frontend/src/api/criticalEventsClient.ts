// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// API client for the Critical Events vehicle-detail route (spec 2026-12-08-critical-events-engine T4.5).
//
// GET /api/v1/vehicles/{vehicleId}/critical-events → CriticalEventsResponse

import { getRuntimeConfig } from '../config/api';
import { authFetch } from '../utils/authFetch';
import type { SpeedUnitName } from '../utils/units';

// ── Response types ───────────────────────────────────────────────────────────

export interface CriticalEpisode {
  vehicleId: string;
  episodeKey: string;
  /** Not stored on the item (prompt 104): derived from `episodeKey` (`EP#<event_id>#<ms>`). */
  event_id?: string;
  /** Stage 3 attributes (spec 2026-12-12-geofencing D4): preferred over parsing the key. */
  eventId?: string;
  geofenceId?: string | null;
  fenceName?: string | null;
  /** The `EVT_` code, as CMS DynamoEpisodeStore writes it. Never shown (spec D7). */
  alertCode?: string;
  status: string;
  detectedAt: number;
  openedAtCarMs: number;
  form?: string;
  matchedLabel?: string;
  evidence?: unknown[];
  windows?: unknown[];
  confidence?: string;
  ruleVersion?: number;
  notified?: boolean;
  evidenceTruncated?: boolean;
  evidenceCount?: number;
}

export interface CriticalCoverageFormState {
  state: string;
  reason?: string | null;
  lastSeenAtCarMs?: Record<string, number>;
  medianIntervalMs?: Record<string, number>;
}

export interface CriticalCoverageItem {
  vehicleId: string;
  episodeKey: string;
  event_id?: string;
  ruleVersion?: number;
  formInUse?: string | null;
  forms?: Record<string, CriticalCoverageFormState>;
}

export interface CriticalEventsResponse {
  openEpisodes: CriticalEpisode[];
  recentEpisodes: CriticalEpisode[];
  coverage: CriticalCoverageItem[];
}

// ── Client function ──────────────────────────────────────────────────────────

function mainApiBase(): string {
  const ep = getRuntimeConfig().apiEndpoint || '';
  return ep.replace(/\/+$/, '');
}

/**
 * Fetch critical events (open episodes, recent episodes, coverage) for one vehicle.
 * Returns the parsed JSON body; throws on non-OK HTTP status.
 * On 403 the error message is marked with a 403 prefix so callers can show a
 * scoped no-access state.
 */
export async function getVehicleCriticalEvents(vehicleId: string): Promise<CriticalEventsResponse> {
  const url = `${mainApiBase()}/api/v1/vehicles/${encodeURIComponent(vehicleId)}/critical-events`;
  const r = await authFetch(url);
  if (r.status === 403) {
    throw Object.assign(new Error('403'), { status: 403 });
  }
  if (!r.ok) {
    const text = await r.text().catch(() => '');
    throw new Error(`GET critical-events failed ${r.status}: ${text}`);
  }
  const body: unknown = await r.json();
  // The section iterates all three lists during render, and the vehicle page has
  // no error boundary, so a body missing one blanked the whole page
  // (issues/2026-12-15-cms-frontend-vitest-41-failing). Reject it here so the
  // section shows its error state. Not defaulted to []: an empty table would say
  // "no events" when the answer is unknown.
  const b = body as Partial<Record<keyof CriticalEventsResponse, unknown>> | null;
  if (
    typeof b !== 'object' || b === null ||
    !Array.isArray(b.openEpisodes) || !Array.isArray(b.recentEpisodes) || !Array.isArray(b.coverage)
  ) {
    throw new Error('Critical events response was not in the expected form.');
  }
  return body as CriticalEventsResponse;
}

// ── Geofence events (spec 2026-12-12-geofencing D12) ─────────────────────────

/** One episode from `GET /api/v1/geofence-events` (main_api `get_geofence_events` projection; no coordinates). */
export interface GeofenceEventEpisode {
  vehicleId: string;
  episodeKey: string;
  /** Full catalog id, e.g. `critical_event.geofence_enter` (decision 34). */
  eventId?: string;
  geofenceId?: string | null;
  fenceName?: string | null;
  status: string;
  severity?: 'p0' | 'high' | 'info' | null;
  openedAtCarMs: number | null;
  /** ISO UTC, from `detectedAt`. */
  openedAt?: string | null;
  closedAt?: string | null;
  detectedAt?: number;
  notified?: boolean;
  form?: string | null;
  /** The engine writes a string such as `"20:00-06:00"`; the `{start, end}` object is accepted as a fallback. */
  activeHours?: string | { days?: string[]; start: string; end: string } | null;
  minutes?: number | null;
  limitKph?: number | null;
  /** The reader's unit for `limitKph` (decision 35). */
  speedUnit?: SpeedUnitName | null;
  /** The `EVT_` code. Never shown. */
  alertCode?: string | null;
}

export interface GeofenceEventsResponse {
  episodes: GeofenceEventEpisode[];
  count?: number;
  truncated?: boolean;
  window?: string;
}

/** Fleet-scoped geofence episodes. Throws `{ status: 403 }` on 403 and an Error on any other non-OK status. */
export async function getGeofenceEvents(q: { window: '24h' | '7d'; status: 'open' | 'all' }): Promise<GeofenceEventsResponse> {
  const params = new URLSearchParams({ window: q.window, status: q.status });
  const r = await authFetch(`${mainApiBase()}/api/v1/geofence-events?${params.toString()}`);
  if (r.status === 403) {
    throw Object.assign(new Error('403'), { status: 403 });
  }
  if (!r.ok) {
    const text = await r.text().catch(() => '');
    throw Object.assign(new Error(`GET geofence-events failed ${r.status}: ${text}`), { status: r.status });
  }
  return r.json() as Promise<GeofenceEventsResponse>;
}
