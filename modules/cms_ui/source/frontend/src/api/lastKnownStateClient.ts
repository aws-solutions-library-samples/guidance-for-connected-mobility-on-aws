// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// API client for the Last Known State routes (spec 2026-12-01-fwe-last-known-state § D7, D11).
//
// GET  /api/v1/vehicles/{vehicleId}/last-known-state  → LksResponse
// POST /api/commands/{vehicleId}  with command_type "state_template" → standard command response

import { getRuntimeConfig } from '../config/api';
import { getCommandsApiBase } from '../utils/api-config';
import { authFetch } from '../utils/authFetch';
import type { LksSession, LksAgent, LksTemplate, LksSignal } from '../components/vehicles/vehicle-detail/tabs/lastKnownStateStatus';

// ── Response types (Group 4 API contract) ───────────────────────────────────

export interface LksResponse {
  vehicleId: string;
  vin: string;
  onboardAgent: boolean;
  agent: LksAgent;
  templates: LksTemplate[];
  sessions: LksSession[];
  signals: LksSignal[];
}

// ── State-template command body (D7) ─────────────────────────────────────────

export interface StateTemplateCommandBody {
  command_type: 'state_template';
  stateTemplate: string;
  operation: 'fetch_snapshot' | 'activate' | 'deactivate';
  /** Required for activate: 1–3600. */
  deactivateAfterSeconds?: number;
}

export interface StateTemplateCommandResponse {
  success: boolean;
  commandId?: string;
  /** Command status string (e.g. 'SENT', 'SUCCEEDED', 'FAILED'). */
  status?: string;
  message?: string;
}

// ── Client functions ─────────────────────────────────────────────────────────

function mainApiBase(): string {
  const ep = getRuntimeConfig().apiEndpoint || '';
  return ep.replace(/\/+$/, '');
}

/**
 * Fetch the last-known-state snapshot for one vehicle.
 * Returns the parsed JSON body; throws on non-OK HTTP status.
 */
export async function getLastKnownState(vehicleId: string): Promise<LksResponse> {
  const url = `${mainApiBase()}/api/v1/vehicles/${encodeURIComponent(vehicleId)}/last-known-state`;
  const r = await authFetch(url);
  if (!r.ok) {
    const text = await r.text().catch(() => '');
    throw new Error(`GET last-known-state failed ${r.status}: ${text}`);
  }
  return r.json() as Promise<LksResponse>;
}

/**
 * Send a state-template command (fetch_snapshot, activate, deactivate) through
 * the existing commands API endpoint.
 */
export async function sendStateTemplateCommand(
  vehicleId: string,
  body: StateTemplateCommandBody,
): Promise<StateTemplateCommandResponse> {
  const base = getCommandsApiBase();
  const url = `${base}/api/commands/${encodeURIComponent(vehicleId)}`;
  const r = await authFetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!r.ok) {
    const text = await r.text().catch(() => '');
    throw new Error(`POST state_template command failed ${r.status}: ${text}`);
  }
  return r.json() as Promise<StateTemplateCommandResponse>;
}
