// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/**
 * API client for the realistic-bus admin routes.
 * GET  /api/simulation/realistic-bus
 * PUT  /api/simulation/realistic-bus
 * Spec: .kiro/specs/2026-12-07-fwe-realistic-bus-switch/ § D9, D10.
 */

import { getSimulationApiBase } from '../utils/simulation-config';
import { authFetch } from '../utils/authFetch';
import type { RealisticBusSettings } from '../components/simulation/realisticBusRules';

// ---------------------------------------------------------------------------
// Response types
// ---------------------------------------------------------------------------
export interface ResolvedEntry {
  on: boolean;
  source: string | null;
  reason: string;
  untilMs: number;
  nextChange: string | null;
}

export interface RunEntry {
  vin: string;
  simulationId: string;
  kind: string;
  requestedAt: string;
  untilMs: number;
}

export interface RecentChange {
  version: number;
  when: string;
  who: { name: string; source: string };
  oldVersion: number;
  summary: string;
  expiries: Record<string, string | null>;
  note?: string;
}

export interface RealisticBusState {
  settings: RealisticBusSettings | null;
  version: number;
  updatedAt: string | null;
  updatedBy: { name: string; source: string } | null;
  now: string;
  resolved: {
    fleetWide: ResolvedEntry;
    cars: Record<string, ResolvedEntry>;
  };
  nextChange: string | null;
  running: {
    count: number;
    cap: number;
    hardMax: number;
    runs: RunEntry[];
  };
  recentChanges: RecentChange[];
}

export interface ApiError {
  status: number;
  reason: string;
  version?: number;
}

/** PUT /api/simulation/realistic-bus response — either a full state or a
 *  lightweight acknowledgement when the server cannot return state inline. */
export type PutRealisticBusResponse =
  | RealisticBusState
  | { version: number; stateUnavailable: true };

// ---------------------------------------------------------------------------
// API functions
// ---------------------------------------------------------------------------

export async function getRealisticBus(): Promise<RealisticBusState> {
  const url = `${getSimulationApiBase()}/api/simulation/realistic-bus`;
  const res = await authFetch(url);
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw { status: res.status, reason: body.reason || 'internal' } as ApiError;
  }
  return res.json();
}

export async function putRealisticBus(body: {
  expectedVersion: number;
  settings: RealisticBusSettings | null;
  note?: string;
}): Promise<PutRealisticBusResponse> {
  const url = `${getSimulationApiBase()}/api/simulation/realistic-bus`;
  const res = await authFetch(url, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...body, clientHint: 'panel' }),
  });
  if (!res.ok) {
    const payload = await res.json().catch(() => ({}));
    const err: ApiError = { status: res.status, reason: payload.reason || 'internal' };
    if (payload.version !== undefined) err.version = payload.version;
    throw err;
  }
  return res.json();
}
