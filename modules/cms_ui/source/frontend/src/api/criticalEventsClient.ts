// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// API client for the Critical Events vehicle-detail route (spec 2026-12-08-critical-events-engine T4.5).
//
// GET /api/v1/vehicles/{vehicleId}/critical-events → CriticalEventsResponse

import { getRuntimeConfig } from '../config/api';
import { authFetch } from '../utils/authFetch';

// ── Response types ───────────────────────────────────────────────────────────

export interface CriticalEpisode {
  vehicleId: string;
  episodeKey: string;
  /** Not stored on the item (prompt 104): derived from `episodeKey` (`EP#<event_id>#<ms>`). */
  event_id?: string;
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
  return r.json() as Promise<CriticalEventsResponse>;
}
