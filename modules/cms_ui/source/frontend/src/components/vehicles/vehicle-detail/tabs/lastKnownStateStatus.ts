// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Pure status deriver for the Last Known State section (spec
// 2026-12-01-fwe-last-known-state § D11).
//
// "Reporting status comes from data arriving, never from the last command alone."
// The function takes the most recent session for one template, the signals
// received for that template, the agent state, the template row, and the
// current time; it returns the D11 label string.

/** Strategy shape from the API (D7). */
export interface LksStrategy {
  onChange?: Record<string, never>;
  periodic?: { periodMs: number };
}

/** Session row from GET /api/v1/vehicles/{id}/last-known-state (Group 4 contract). */
export interface LksSession {
  template: string;
  lastCommandId: string | null;
  operation: 'fetch_snapshot' | 'activate' | 'deactivate';
  sentAt: number;
  deactivateAt: number | null;
  lastDataAt: number | null;
  lastDataCarTimeMs: number | null;
  /** Command outcome, mirrored from the commands table when the car answered. */
  commandStatus?: string | null;
  /**
   * FWE reason code when the car refused.  FWE sends an integer (e.g. 6); the
   * API may also preserve a hex string (e.g. "0x06") from an older row.
   * The UI formats integers as 0x%02X before the sentence lookup.
   */
  reasonCode?: number | string | null;
}

/** Agent state from GET /api/v1/vehicles/{id}/last-known-state. */
export interface LksAgent {
  lastCheckinAt: number | null;
  heldSince: number | null;
}

/** Template row from the API. */
export interface LksTemplate {
  name: string;
  syncStatus: string | null;
  syncReason: string | null;
  syncId: string | null;
  carSyncId: string | null;
  carSyncSince: number | null;
  /** Signal IDs the car's decoder manifest cannot decode. */
  undecodableSignals: number[];
  /** Total number of signals in the template definition (for the "N of M" label). */
  signalCount?: number;
  /**
   * When the cloud last sent a state-templates config to the car (epoch ms).
   * Used for the PENDING "Waiting for the car (sent HH:MM)" label; comes from
   * the SYNC row's lastSentAt.  Null when the car has never received a config.
   */
  sentAt?: number | null;
  strategy: LksStrategy | null;
}

/** Signal row from the API. */
export interface LksSignal {
  signalId: number;
  name: string;
  value: number | string | boolean | null;
  valueType: string;
  carTimeMs: number | null;
  receivedAt: number | null;
  template: string;
  /** Physical unit from the signal catalog (e.g. "km/h"), null when unknown. */
  unit?: string | null;
}

// ── Reason-code sentences (D7, D11) ─────────────────────────────────────────
// FWE returns hex strings such as "0x06", "0x08".
// 0x10 (already active) and 0x11 (already inactive) arrive with commandStatus
// SUCCEEDED — they are not refusals and are therefore absent from this map.
//   0x06  EXECUTION_FAILED — car doesn't hold the template
//   0x08  EXECUTION_FAILED — unknown operation (car doesn't support it)
//   0x12  EXECUTION_TIMEOUT — timed out before the car could dispatch it
const REASON_SENTENCES: Record<string, string> = {
  '0x06': "the template isn't on the car",
  '0x08': "the car doesn't support it",
  '0x12': 'timed out before dispatch',
};

function reasonSentence(code: number | string | null | undefined): string {
  if (code == null) return 'unknown reason';
  // Integer codes arrive directly from FWE via the commands row; format as 0x%02X
  // so the lookup key matches the string literals in REASON_SENTENCES.
  const hex =
    typeof code === 'number'
      ? `0x${code.toString(16).padStart(2, '0').toUpperCase()}`
      : code;
  return REASON_SENTENCES[hex.toLowerCase()] ?? `reason code ${hex}`;
}

// ── Time formatting ──────────────────────────────────────────────────────────

/**
 * Format an epoch millisecond timestamp for display relative to a reference
 * "now", using the local calendar.
 *
 * - null  → '—'
 * - same local calendar day as nowMs → time only (HH:MM[:SS] AM/PM)
 * - different day, same year          → "Mon D, HH:MM[:SS] AM/PM" (e.g. "Dec 4, 04:39:55 PM")
 * - different year                    → "Mon D, YYYY, HH:MM[:SS] AM/PM"
 *
 * Uses the browser's local time zone so the same-day check is consistent with
 * what the user sees; tests build timestamps from `new Date(y, m, d, h, mi, s)`
 * (local) and pass the matching local `nowMs`.
 */
export function formatLksTime(ms: number | null, nowMs: number, withSeconds: boolean): string {
  if (ms == null) return '—';
  const d = new Date(ms);
  const now = new Date(nowMs);
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  const timeOpts: Intl.DateTimeFormatOptions = {
    hour: '2-digit',
    minute: '2-digit',
    ...(withSeconds ? { second: '2-digit' } : {}),
  };
  if (sameDay) {
    return d.toLocaleTimeString('en-US', timeOpts);
  }
  const sameYear = d.getFullYear() === now.getFullYear();
  return d.toLocaleString('en-US', {
    month: 'short',
    day: 'numeric',
    ...(sameYear ? {} : { year: 'numeric' }),
    ...timeOpts,
  });
}

// timeZone defaults to undefined so the browser's local zone is used in
// production; tests pass 'UTC' so labels are deterministic on any machine
// (same pattern as campaignSyncStatus.ts, W3).
function fmtTime(ms: number | null | undefined, timeZone?: string): string {
  if (ms == null) return '—';
  return new Date(ms).toLocaleTimeString('en-US', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    ...(timeZone !== undefined ? { timeZone } : {}),
  });
}

function fmtMins(ms: number): string {
  const m = Math.floor(ms / 60_000);
  return m === 1 ? '1 min' : `${m} min`;
}

// ── Main export ──────────────────────────────────────────────────────────────

/**
 * Derive the D11 reporting label for one template from the current API snapshot.
 *
 * @param session   Most recent session for this template, or null.
 * @param signals   Signal rows for this template (empty → no data received).
 * @param agent     Agent row (heldSince, lastCheckinAt), or null.
 * @param template  Template row (strategy), or null.
 * @param now       Current epoch ms.
 * @param timeZone  Optional IANA zone name for time labels (e.g. 'UTC').
 *                  Omit to use the browser's local zone (W3).
 * @returns         The D11 label string; empty string when nothing applies.
 */
export function lastKnownStateStatus(
  session: LksSession | null,
  signals: LksSignal[],
  agent: LksAgent | null,
  template: LksTemplate | null,
  now: number,
  timeZone?: string,
): string {
  if (!session) return '';

  const { operation, sentAt, deactivateAt, lastDataAt, lastDataCarTimeMs, commandStatus, reasonCode } = session;

  // ── Car refused (FAILED or TIMEOUT with a reason code) ──────────────────
  // 0x10 (already active) and 0x11 (already inactive) arrive with SUCCEEDED —
  // they are not refusals and do not reach this path.
  if ((commandStatus === 'FAILED' || commandStatus === 'TIMEOUT') && reasonCode != null) {
    return `The car refused: ${reasonSentence(reasonCode)}`;
  }

  // ── Fetch snapshot ───────────────────────────────────────────────────────
  if (operation === 'fetch_snapshot') {
    // Count data as belonging to this command only when it arrived after sentAt
    // (ingest moves lastDataAt forward only, so an older value is from a prior
    // command — B-C1).
    const hasDataForThisCommand = lastDataAt != null && lastDataAt >= sentAt;

    if (commandStatus === 'SUCCEEDED') {
      // Car acknowledged the command; show data-based label (B-W2).
      if (hasDataForThisCommand) {
        if (signals.length === 0) {
          return "The car answered but sent no values (it hasn't read these signals yet)";
        }
        return `Asked ${fmtTime(sentAt, timeZone)}, values reported ${fmtTime(lastDataAt, timeZone)}`;
      }
      // SUCCEEDED but no data since sentAt yet.  FWE acknowledges the command
      // before the snapshot worker builds the response (up to ~1 s later), so
      // keep the "waiting…" label for the first 10 s, then show the no-values
      // label (W4).
      if (now - sentAt <= 10_000) {
        return `Asked ${fmtTime(sentAt, timeZone)}, waiting…`;
      }
      return "The car answered but sent no values (it hasn't read these signals yet)";
    }

    // commandStatus is SENT (or null/unknown) — time-based labels while waiting.
    // "No answer" shows only while the command is still in-flight (B-W2).
    if (now - sentAt > 10_000) {
      return 'No answer from the car after 10 s';
    }
    return `Asked ${fmtTime(sentAt, timeZone)}, waiting…`;
  }

  // ── Deactivate ───────────────────────────────────────────────────────────
  // The builder sets watchUntil = now_ms on deactivate, so deactivateAt equals
  // the stop time (always in the past).  Show only the stop time — no
  // "(auto-stop)" suffix, since this was an explicit user action (B-W3).
  if (operation === 'deactivate') {
    return `Stopped at ${fmtTime(deactivateAt, timeZone)}`;
  }

  // ── Activate ─────────────────────────────────────────────────────────────
  if (operation === 'activate') {
    // Agent restart: only within the watch window (sentAt < heldSince < deactivateAt).
    // The deactivateAt bound is checked before auto-stop so that it is reachable:
    // a restart after the watch window closed loses to auto-stop (B-W4).
    const heldSince = agent?.heldSince ?? null;
    const restartDuringWatch =
      heldSince != null &&
      heldSince > sentAt &&
      (deactivateAt == null || heldSince < deactivateAt);
    if (restartDuringWatch) {
      return `Stopped: the car's agent restarted at ${fmtTime(heldSince, timeZone)}`;
    }

    // Auto-stop: the watch window has expired.
    // Checked after restart so that a restart BEFORE deactivateAt still wins
    // over a later auto-stop of the same watch.
    const autoStopped = deactivateAt != null && now >= deactivateAt;
    if (autoStopped) {
      return `Stopped at ${fmtTime(deactivateAt, timeZone)} (auto-stop)`;
    }

    // Count data as belonging to this activate only when it arrived after sentAt
    // (B-C1).
    const hasDataForThisCommand = lastDataAt != null && lastDataAt >= sentAt;
    const strategy = template?.strategy ?? null;
    const periodMs = strategy?.periodic?.periodMs ?? null;
    const isOnChange = strategy?.onChange != null;

    if (hasDataForThisCommand) {
      if (isOnChange) {
        return `Started ${fmtTime(sentAt, timeZone)}, last value ${fmtTime(lastDataCarTimeMs, timeZone)} (the car sends only when a value changes)`;
      }
      // Periodic: check if data is still arriving (within 2 periods + 10 s).
      const freshWindow = periodMs != null ? periodMs * 2 + 10_000 : 20_000;
      const dataFresh = now - lastDataAt <= freshWindow;
      if (dataFresh && deactivateAt != null) {
        const perStr = periodMs != null ? `${Math.round(periodMs / 1_000)} s` : '—';
        return `Reporting every ${perStr} until ${fmtTime(deactivateAt, timeZone)}`;
      }
      // Data arrived but is now stale (or deactivateAt is null).
      const staleMin = fmtMins(now - lastDataAt);
      return `Started ${fmtTime(sentAt, timeZone)}, no data for ${staleMin}`;
    }

    // No data yet (or data is from a prior command).
    const sinceMin = fmtMins(now - sentAt);
    return `Started ${fmtTime(sentAt, timeZone)}, no data for ${sinceMin}`;
  }

  return '';
}
