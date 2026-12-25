// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Campaign start/expiry helpers (spec 2026-12-23-campaign-schedule D5). Pure: no I/O, no clock reads.
// scheduleError mirrors the API's SCHEDULE_EXPIRY_BEFORE_START / SCHEDULE_EXPIRY_PAST checks.

/** Joins a DatePicker value (YYYY-MM-DD) and a TimeInput value (hh:mm) into an ISO 8601 UTC string. */
export function toIsoUtc(date: string, time: string): string | null {
  const d = date.trim();
  if (!d) return null;
  const t = time.trim() || '00:00';
  return `${d}T${t}:00Z`;
}

/** "Start time needs a date" when a time is entered without a date (it would otherwise be dropped). */
export function missingDateError(label: 'Start' | 'Expiry', date: string, time: string): string | null {
  return !date.trim() && time.trim() ? `${label} time needs a date` : null;
}

/** The message to show for a start/expiry pair, or null when the pair is acceptable. */
export function scheduleError(startIso: string | null, expiryIso: string | null, nowMs: number): string | null {
  const startMs = startIso ? Date.parse(startIso) : NaN;
  const expiryMs = expiryIso ? Date.parse(expiryIso) : NaN;
  if (startIso && Number.isNaN(startMs)) return 'Start time is not a valid date and time';
  if (expiryIso && Number.isNaN(expiryMs)) return 'Expiry time is not a valid date and time';
  if (!expiryIso) return null;
  if (startIso && expiryMs <= startMs) return 'Expiry time must be after the start time';
  if (expiryMs <= nowMs) return 'Expiry time must be in the future';
  return null;
}

/** Epoch seconds → "YYYY-MM-DD HH:mm UTC". */
export function formatUtc(epochSeconds: number): string {
  const iso = new Date(epochSeconds * 1000).toISOString();
  return `${iso.slice(0, 10)} ${iso.slice(11, 16)} UTC`;
}

const STATE_TEXT: Record<string, string> = {
  SCHEDULED: 'Scheduled',
  RUNNING: 'Running',
  EXPIRED: 'Expired',
  // A stored time that isn't a number: the sync refuses the row, so the car never gets it (review c2 S2).
  INVALID: 'Invalid schedule',
};

/**
 * The list's Schedule cell. `state` is the scheduleState (missing → RUNNING), `text` the
 * second line: "Starts …" / "Expires …" when set, else "No schedule".
 */
export function scheduleLabel(row: { startTime?: number; expiryTime?: number; scheduleState?: string }): {
  text: string;
  state: string;
} {
  const state = row.scheduleState && STATE_TEXT[row.scheduleState] ? row.scheduleState : 'RUNNING';
  const parts: string[] = [];
  if (row.startTime != null) parts.push(`Starts ${formatUtc(row.startTime)}`);
  if (row.expiryTime != null) parts.push(`Expires ${formatUtc(row.expiryTime)}`);
  return { text: parts.length > 0 ? parts.join(' · ') : 'No schedule', state };
}

/** Display text for a schedule state. */
export function scheduleStateText(state: string): string {
  return STATE_TEXT[state] ?? 'Running';
}

/** Cloudscape StatusIndicator type for a schedule state. */
export function scheduleStatusType(state: string): 'pending' | 'success' | 'stopped' | 'error' {
  if (state === 'SCHEDULED') return 'pending';
  if (state === 'EXPIRED') return 'stopped';
  if (state === 'INVALID') return 'error';
  return 'success';
}
