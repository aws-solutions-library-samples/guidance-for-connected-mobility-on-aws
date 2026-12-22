// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// One status source for the vehicle detail page (spec
// 2026-09-30-cms-vehicle-detail-ia D4).
//
// Before this, connection was shown five ways with five fallback chains
// (connection badge, "Last Connected", "Last Updated", "Last data received", and
// the Health Score widget, which carried an override so it would not disagree
// with the rest). The container now derives ONE `VehicleStatus` and hands the
// same object to the header, the Details grid and the Health Score widget.

import type { LatestTelemetry, VehicleMetadata } from './vehicleDetailTypes';
import { CLOUD_DATA_SOURCES } from '@/types/fleet-types';

export type VehicleStatusSource = 'lastSeenAt' | 'lastConnectedAt' | 'telemetry';

/**
 * Whether the car sends live data (issue 2026-10-21-vehicle-page-no-tire-pressure):
 * - `live`: sending now (the server says connected).
 * - `live-off-duty`: on the live-tier roster but not sending right now.
 * - `history-only`: not on the roster and not sending; its history is generated.
 * Decided by the car's own connection and the roster answer, never by the fleet type.
 */
export type VehicleLiveState = 'live' | 'live-off-duty' | 'history-only';

export const LIVE_STATE_LABEL: Record<VehicleLiveState, string> = {
  live: 'Live',
  'live-off-duty': 'Live, off duty',
  'history-only': 'History only',
};

export interface VehicleStatus {
  /** Server-resolved (`resolve_connection_status`); null when the API sent none. */
  connectionStatus: 'connected' | 'disconnected' | null;
  /** The most recent of the three timestamps, epoch ms; null if none parsed. */
  lastSeenMs: number | null;
  /** Which field supplied `lastSeenMs`. */
  source: VehicleStatusSource | null;
  /** Live, Live off duty, or History only (see `deriveLiveState`). */
  liveState: VehicleLiveState;
}

/**
 * The live state from the server's connection status and its roster answer
 * (`liveTier: {onRoster: boolean}` on `GET /api/v1/vehicles/{id}`). A missing or
 * malformed roster answer (the read failed, or an older API) is History only even
 * when the car is connected: the page then greys out live actions rather than guess.
 */
export function deriveLiveState(connectionStatus: unknown, liveTier: unknown): VehicleLiveState {
  if (liveTier == null || typeof liveTier !== 'object' || Array.isArray(liveTier)) return 'history-only';
  const onRoster = (liveTier as { onRoster?: unknown }).onRoster;
  if (typeof onRoster !== 'boolean') return 'history-only';
  if (typeof connectionStatus === 'string' && connectionStatus.toLowerCase() === 'connected') return 'live';
  return onRoster ? 'live-off-duty' : 'history-only';
}

/**
 * Epoch seconds, epoch ms (number or numeric string) or an ISO string → epoch ms.
 * Uses this page's existing `> 9999999999` seconds/ms heuristic. 0, negatives
 * and unparseable values are null: a zero timestamp means "never", not 1970.
 */
export function parseTimestampMs(value: unknown): number | null {
  if (typeof value !== 'number' && typeof value !== 'string') return null;
  if (value === '') return null;
  const n = typeof value === 'number' ? value : Number(value);
  if (Number.isFinite(n)) {
    if (n <= 0) return null;
    return n > 9999999999 ? n : n * 1000;
  }
  if (typeof value !== 'string') return null;
  const ms = new Date(value).getTime();
  return Number.isFinite(ms) && ms > 0 ? ms : null;
}

export function deriveVehicleStatus(
  vehicle:
    | (Pick<VehicleMetadata, 'connectionStatus' | 'lastSeenAt' | 'lastConnectedAt'> & Pick<Partial<VehicleMetadata>, 'liveTier'>)
    | null
    | undefined,
  latestTelemetry: LatestTelemetry,
): VehicleStatus {
  const candidates: Array<[VehicleStatusSource, number | null]> = [
    ['lastSeenAt', parseTimestampMs(vehicle?.lastSeenAt)],
    ['lastConnectedAt', parseTimestampMs(vehicle?.lastConnectedAt)],
    ['telemetry', parseTimestampMs(latestTelemetry?.timestamp)],
  ];
  let lastSeenMs: number | null = null;
  let source: VehicleStatusSource | null = null;
  for (const [name, ms] of candidates) {
    if (ms != null && (lastSeenMs == null || ms > lastSeenMs)) {
      lastSeenMs = ms;
      source = name;
    }
  }
  const raw = (vehicle?.connectionStatus || '').toLowerCase();
  const connectionStatus = raw === 'connected' ? 'connected' : raw === 'disconnected' ? 'disconnected' : null;
  return { connectionStatus, lastSeenMs, source, liveState: deriveLiveState(connectionStatus, vehicle?.liveTier) };
}

/** The one rendering of "last seen" used everywhere on the page. */
export function formatLastSeen(lastSeenMs: number | null): string {
  return lastSeenMs == null ? 'never' : new Date(lastSeenMs).toLocaleString();
}

// ── Source line (spec 2026-10-22-vehicle-data-consistency § D5) ──────────────

export interface SourceLineInput {
  /** 'vehicle-telemetry' | 'cloud-telemetry' — the fleet-expected connection type */
  dataSource?: string | null;
  /** Roster row: null means the roster read FAILED (no source line for any car,
   *  not even a cloud-feed car). Use { onRoster: false } for a car explicitly
   *  off the roster. */
  liveTier?: { onRoster: boolean; mode?: 'fwe' | 'mqtt_direct' | null } | null;
  /** Epoch ms of the most recent message from the onboard path (FleetWise or MQTT) */
  onboardLastMsgAt?: number | null;
  /** Tag on that message: 'fleetwise' | 'mqtt_direct' | other */
  onboardLastMsgSource?: string | null;
  /** Epoch ms of the most recent message from the carmaker cloud feed */
  feedLastMsgAt?: number | null;
  /** Reference epoch ms for the 15-minute threshold (default: Date.now()).
   *  Pass explicitly in tests to avoid wall-clock drift. */
  now?: number;
}

export interface SourceLine {
  /** First line, e.g. "Onboard device, live" */
  primary: string;
  /** Second line, e.g. "FleetWise Edge agent" */
  secondary: string;
}

const FWE_THRESHOLD_MS = 15 * 60 * 1000;

/** Returns null for history-only cars with no device (no source line shown). */
export function deriveSourceLine(input: SourceLineInput): SourceLine | null {
  // Fail-safe: liveTier null/undefined = roster read failed → suppress source line
  if (input.liveTier == null) return null;

  const now = input.now ?? Date.now();
  const onboardAt = input.onboardLastMsgAt ?? null;
  const onboardSrc = input.onboardLastMsgSource ?? null;

  // Row 2: FWE agent actively sending within the last 15 minutes
  const fweRecent =
    onboardSrc === 'fleetwise' && onboardAt != null && now - onboardAt < FWE_THRESHOLD_MS;
  if (fweRecent) return { primary: 'Onboard device, live', secondary: 'FleetWise Edge agent' };

  // Row 1: MQTT-direct, on roster, actively sending
  const mqttRecent =
    input.liveTier.onRoster &&
    input.liveTier.mode === 'mqtt_direct' &&
    onboardAt != null &&
    now - onboardAt < FWE_THRESHOLD_MS;
  if (mqttRecent) return { primary: 'Onboard device, live', secondary: 'Live simulator' };

  // W3: accept legacy 'cloud-oem1' via the shared constant (fleet-types.ts).
  const isCloud = CLOUD_DATA_SOURCES.has(input.dataSource ?? '');

  // Rows 4-5: carmaker cloud feed
  if (isCloud) {
    if (input.feedLastMsgAt != null) {
      const date = new Date(input.feedLastMsgAt).toLocaleDateString();
      return { primary: `Carmaker cloud feed, last received ${date}`, secondary: '' };
    }
    return { primary: 'Carmaker cloud feed, nothing received yet', secondary: '' };
  }

  // Row 3: onboard device that sent before but not recently
  if (onboardAt != null) {
    const date = new Date(onboardAt).toLocaleDateString();
    const secondary =
      onboardSrc === 'fleetwise' || input.liveTier.mode === 'fwe'
        ? 'FleetWise Edge agent'
        : 'Live simulator';
    return { primary: `Onboard device, last received ${date}`, secondary };
  }

  // Row 6: history-only onboard car, no device, no messages → no source line
  return null;
}

// ── Campaign pill (spec § D5 decision 7) ─────────────────────────────────────

export interface TelemetryPillInput {
  /** Only an explicit false means no certificate; undefined = not reported. */
  hasCertificate?: boolean;
  /** Onboard path mode from liveTier (null or undefined = not on roster / unknown). */
  liveTierMode?: 'fwe' | 'mqtt_direct' | null;
  /** Tag on the most recent onboard message ('fleetwise' | 'mqtt_direct' | other).
   *  Required to detect off-roster FWE cars (decision 7 second branch). */
  onboardLastMsgSource?: string | null;
  /** Backend campaign-cover result: true=covered, false=not covered, null=unknown. */
  hasCampaign: boolean | null | undefined;
}

/**
 * Whether to show the "Telemetry not being collected" pill (decision 7).
 *
 * Returns true when:
 *   hasCertificate === true AND hasCampaign === false AND (
 *     liveTierMode === 'fwe'                                   (on-roster FWE)
 *     OR liveTierMode === null AND onboardLastMsgSource === 'fleetwise'  (off-roster FWE)
 *   )
 *
 * liveTierMode === undefined means the roster read failed → no pill.
 */
export function showTelemetryPill(input: TelemetryPillInput): boolean {
  if (input.hasCertificate !== true || input.hasCampaign !== false) return false;
  if (input.liveTierMode === 'fwe') return true;
  // Off-roster FWE: mode is explicitly null (not undefined / failed-read) and the
  // last onboard message was tagged 'fleetwise'.
  if (input.liveTierMode === null && input.onboardLastMsgSource === 'fleetwise') return true;
  return false;
}

import { isOnboard } from './vehicleDetailTypes';

/**
 * True iff the vehicle has an active certificate and its data-collection path
 * is FleetWise (decision 7 conditions 1-2). Used to gate both the
 * "Couldn't verify" pill and the Details info alert on a meaningful state.
 */
export function onFwePath(input: Pick<TelemetryPillInput, 'hasCertificate' | 'liveTierMode' | 'onboardLastMsgSource'>): boolean {
  if (input.hasCertificate !== true) return false;
  if (input.liveTierMode === 'fwe') return true;
  if (input.liveTierMode === null && input.onboardLastMsgSource === 'fleetwise') return true;
  return false;
}

/**
 * The `telemetryCampaign` value the attention row needs for this vehicle (W1).
 *
 * Centralises the IIFE that VehicleDetailView computes inline so test helpers
 * can import the exact same logic rather than copy it.
 *
 * Returns:
 *   undefined  — not an onboard vehicle (no pill)
 *   null       — couldn't verify (hasCampaign === null; maps to "Couldn't verify" pill)
 *   true       — missing (showTelemetryPill conditions met)
 *   false      — confirmed present / not applicable
 */
export function vehicleTelemetryCampaign(
  v: Pick<VehicleMetadata, 'classification' | 'hasCampaign' | 'hasCertificate' | 'liveTier' | 'onboardLastMsgSource'>,
): boolean | null | undefined {
  if (!isOnboard(v)) return undefined;
  if (v.hasCampaign === null) {
    // "Couldn't verify" only when conditions 1-2 hold (S1 ruling); otherwise no pill.
    return onFwePath({ hasCertificate: v.hasCertificate, liveTierMode: v.liveTier?.mode, onboardLastMsgSource: v.onboardLastMsgSource }) ? null : false;
  }
  return showTelemetryPill({
    hasCertificate: v.hasCertificate,
    liveTierMode: v.liveTier?.mode,
    onboardLastMsgSource: v.onboardLastMsgSource,
    hasCampaign: v.hasCampaign,
  }) ? true : false;
}
