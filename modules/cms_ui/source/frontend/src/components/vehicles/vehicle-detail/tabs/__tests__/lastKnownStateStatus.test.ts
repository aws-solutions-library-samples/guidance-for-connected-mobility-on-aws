// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Unit tests for lastKnownStateStatus — covers every D11 label.
//
// The function takes (session, signals, agent, template, now) and returns a
// display label for the Last Known State reporting status panel.
//
// Fixes applied in this revision (B-C1, B-W1..B-W4, status parts of B-W8):
//   B-C1   lastDataAt >= sentAt required before data counts for the current command.
//   B-W1   TIMEOUT (not just FAILED) triggers the refused path; 0x10/0x11 arrive
//          with SUCCEEDED and must NOT show the refused label.
//   B-W2   "No answer" shows only while commandStatus is SENT; SUCCEEDED with no
//          data since sentAt shows "waiting…" for the first 10 s, then
//          "answered but sent no values" (W4).
//   B-W3   deactivate shows "Stopped at HH:MM" with no "(auto-stop)" suffix.
//   B-W4   Restart label only when heldSince is within the watch window
//          (sentAt < heldSince < deactivateAt).
//   B-W8   Full label strings asserted with times pinned to UTC (timeZone:'UTC'
//          in fmtTime); tests cover exact period strings, fresh-window boundary,
//          and "Started" uses sentAt not now.
//
// D11 labels:
//   no session                                              → ''
//   (FAILED|TIMEOUT) + reasonCode                          → 'The car refused: ...'
//   fetch_snapshot + SENT + within 10 s                    → 'Asked {time}, waiting…'
//   fetch_snapshot + SENT + > 10 s                         → 'No answer from the car after 10 s'
//   fetch_snapshot + SUCCEEDED + data since sentAt + sigs  → 'Asked {time}, values reported {time}'
//   fetch_snapshot + SUCCEEDED + data since sentAt + none  → 'The car answered but sent no values (...)'
//   fetch_snapshot + SUCCEEDED + no data + ≤ 10 s          → 'Asked {time}, waiting…' (W4)
//   fetch_snapshot + SUCCEEDED + no data + > 10 s          → 'The car answered but sent no values (...)' (W4)
//   activate + within window + heldSince > sentAt          → 'Stopped: the car's agent restarted at {time}'
//   activate + deactivateAt in past                        → 'Stopped at {time} (auto-stop)'
//   activate + periodic + data fresh + deact               → 'Reporting every N s until {time}'
//   activate + onChange + data since sentAt                → 'Started {time}, last value {time} (...)'
//   activate + stale data                                  → 'Started {time}, no data for N min'
//   activate + no data (or data before sentAt)             → 'Started {time}, no data for N min'
//   deactivate                                             → 'Stopped at {time}'

import { describe, expect, it } from 'vitest';
import { lastKnownStateStatus } from '../lastKnownStateStatus';
import type { LksSession, LksAgent, LksTemplate, LksSignal } from '../lastKnownStateStatus';

// ── Fixtures ─────────────────────────────────────────────────────────────────

const NOW = 1_700_000_000_000; // Nov 14 2023 22:13:20 UTC — fixed epoch for reproducible tests

function session(overrides: Partial<LksSession> = {}): LksSession {
  return {
    template: 'vehicle-status',
    lastCommandId: 'cmd-001',
    operation: 'activate',
    sentAt: NOW - 2 * 60_000,    // 10:11:20 PM UTC
    deactivateAt: NOW + 13 * 60_000, // 10:26:20 PM UTC
    lastDataAt: null,
    lastDataCarTimeMs: null,
    commandStatus: null,
    reasonCode: null,
    ...overrides,
  };
}

function agent(overrides: Partial<LksAgent> = {}): LksAgent {
  return {
    lastCheckinAt: NOW - 5_000,
    heldSince: NOW - 60_000, // templates held for 1 min (before sentAt of 2 min)
    ...overrides,
  };
}

function template(overrides: Partial<LksTemplate> = {}): LksTemplate {
  return {
    name: 'vehicle-status',
    syncStatus: 'HEALTHY',
    syncReason: null,
    syncId: 'lks:vehicle-status@abc123def456',
    carSyncId: 'lks:vehicle-status@abc123def456',
    carSyncSince: NOW - 60_000,
    undecodableSignals: [],
    strategy: { periodic: { periodMs: 5_000 } },
    ...overrides,
  };
}

function signals(count = 1): LksSignal[] {
  return Array.from({ length: count }, (_, i) => ({
    signalId: i + 1,
    name: `Signal.${i + 1}`,
    value: 42 + i,
    valueType: 'double',
    carTimeMs: NOW - 3_000,
    receivedAt: NOW - 2_000,
    template: 'vehicle-status',
  }));
}

// ── D11 label table ───────────────────────────────────────────────────────────

describe('lastKnownStateStatus — D11 labels', () => {
  // ── No session ──────────────────────────────────────────────────────────

  it('returns empty string when session is null', () => {
    expect(lastKnownStateStatus(null, [], agent(), template(), NOW, 'UTC')).toBe('');
  });

  // ── Car refused (B-W1) ──────────────────────────────────────────────────
  // FAILED triggers the refused path; so does TIMEOUT (FWE status 2).
  // 0x10 and 0x11 arrive with SUCCEEDED and must NOT use the refused path.

  it('car refused: FAILED + 0x06 → template not on car', () => {
    const s = session({ operation: 'fetch_snapshot', commandStatus: 'FAILED', reasonCode: '0x06' });
    expect(lastKnownStateStatus(s, [], null, null, NOW, 'UTC')).toBe("The car refused: the template isn't on the car");
  });

  it('car refused: FAILED + 0x08 → unsupported operation', () => {
    const s = session({ operation: 'activate', commandStatus: 'FAILED', reasonCode: '0x08' });
    expect(lastKnownStateStatus(s, [], null, null, NOW, 'UTC')).toBe("The car refused: the car doesn't support it");
  });

  it('car refused: TIMEOUT + 0x12 → timed out before dispatch (B-W1)', () => {
    // FWE status 2 → commandStatus 'TIMEOUT'; 0x12 is the reason sub-code.
    const s = session({ operation: 'activate', commandStatus: 'TIMEOUT', reasonCode: '0x12' });
    expect(lastKnownStateStatus(s, [], null, null, NOW, 'UTC')).toBe('The car refused: timed out before dispatch');
  });

  it('car refused: TIMEOUT + integer reasonCode 18 (=0x12) → timed out before dispatch', () => {
    const s = session({ operation: 'fetch_snapshot', commandStatus: 'TIMEOUT', reasonCode: 18 });
    expect(lastKnownStateStatus(s, [], null, null, NOW, 'UTC')).toBe('The car refused: timed out before dispatch');
  });

  it('car refused: unknown reason code gets generic sentence', () => {
    const s = session({ operation: 'activate', commandStatus: 'FAILED', reasonCode: '0x99' });
    expect(lastKnownStateStatus(s, [], null, null, NOW, 'UTC')).toContain('reason code 0x99');
  });

  it('car refused: integer reasonCode 6 → template not on car (FG4.3)', () => {
    const s = session({ operation: 'fetch_snapshot', commandStatus: 'FAILED', reasonCode: 6 });
    expect(lastKnownStateStatus(s, [], null, null, NOW, 'UTC')).toBe("The car refused: the template isn't on the car");
  });

  it('FAILED with no reasonCode does not use the refused path', () => {
    const s = session({ operation: 'activate', commandStatus: 'FAILED', reasonCode: null });
    const result = lastKnownStateStatus(s, [], agent(), template(), NOW, 'UTC');
    expect(result).not.toContain('The car refused');
  });

  it('SUCCEEDED + 0x10 does NOT show the refused label (B-W1: 0x10 arrives with SUCCEEDED)', () => {
    // FWE sends 0x10 (already active) with commandStatus SUCCEEDED — not a refusal.
    const s = session({ operation: 'activate', commandStatus: 'SUCCEEDED', reasonCode: 16 });
    const result = lastKnownStateStatus(s, [], agent(), template(), NOW, 'UTC');
    expect(result).not.toContain('The car refused');
  });

  it('SUCCEEDED + 0x11 does NOT show the refused label (B-W1: 0x11 arrives with SUCCEEDED)', () => {
    const s = session({ operation: 'activate', commandStatus: 'SUCCEEDED', reasonCode: 17 });
    const result = lastKnownStateStatus(s, [], agent(), template(), NOW, 'UTC');
    expect(result).not.toContain('The car refused');
  });

  // ── Fetch snapshot ───────────────────────────────────────────────────────
  // "No answer" shows only while commandStatus is SENT (B-W2).
  // Data counts for this command only when lastDataAt >= sentAt (B-C1).

  it('fetch_snapshot: SENT within 10 s → waiting label', () => {
    const s = session({ operation: 'fetch_snapshot', commandStatus: 'SENT', sentAt: NOW - 5_000, lastDataAt: null });
    const result = lastKnownStateStatus(s, [], null, null, NOW, 'UTC');
    expect(result).toBe('Asked 10:13:15 PM, waiting…');
  });

  it('fetch_snapshot: SENT past 10 s → no answer label', () => {
    const s = session({ operation: 'fetch_snapshot', commandStatus: 'SENT', sentAt: NOW - 11_000, lastDataAt: null });
    expect(lastKnownStateStatus(s, [], null, null, NOW, 'UTC')).toBe('No answer from the car after 10 s');
  });

  it('fetch_snapshot: null commandStatus past 10 s → no answer (treats null like SENT)', () => {
    const s = session({ operation: 'fetch_snapshot', sentAt: NOW - 11_000, lastDataAt: null });
    expect(lastKnownStateStatus(s, [], null, null, NOW, 'UTC')).toBe('No answer from the car after 10 s');
  });

  it('fetch_snapshot: SUCCEEDED + data since sentAt + signals → exact asked/reported string (B-W8)', () => {
    // sentAt 10:13:17 PM, lastDataAt 10:13:19 PM — the two must differ so "values reported"
    // cannot be the mutant that shows sentAt instead (B-W8).
    const s = session({
      operation: 'fetch_snapshot',
      commandStatus: 'SUCCEEDED',
      sentAt: NOW - 3_000,    // 10:13:17 PM
      lastDataAt: NOW - 1_000, // 10:13:19 PM
    });
    expect(lastKnownStateStatus(s, signals(3), null, null, NOW, 'UTC'))
      .toBe('Asked 10:13:17 PM, values reported 10:13:19 PM');
  });

  it('fetch_snapshot: SUCCEEDED + data since sentAt + no signals → no values label (B-W2)', () => {
    const s = session({
      operation: 'fetch_snapshot',
      commandStatus: 'SUCCEEDED',
      sentAt: NOW - 2 * 60_000,
      lastDataAt: NOW - 1_000, // after sentAt
    });
    expect(lastKnownStateStatus(s, [], null, null, NOW, 'UTC'))
      .toBe("The car answered but sent no values (it hasn't read these signals yet)");
  });

  it('fetch_snapshot: SUCCEEDED + no data since sentAt + within 10 s → waiting label (W4 / B-C1)', () => {
    // FWE answers SUCCEEDED before the snapshot data arrives (~1 s later).
    // Old data before sentAt (B-C1) must not trigger hasDataForThisCommand,
    // and within 10 s the label must stay "waiting…", not jump to "no values".
    const s = session({
      operation: 'fetch_snapshot',
      commandStatus: 'SUCCEEDED',
      sentAt: NOW - 1_000,     // sent 1 s ago
      lastDataAt: NOW - 5_000, // data arrived 5 s ago (before sentAt — B-C1)
    });
    expect(lastKnownStateStatus(s, signals(2), null, null, NOW, 'UTC'))
      .toBe('Asked 10:13:19 PM, waiting…');
  });

  it('fetch_snapshot: SUCCEEDED + no data since sentAt + past 10 s → no values label (W4)', () => {
    // After 10 s without data, FWE has had time to build the snapshot; if it
    // still hasn't arrived the car genuinely has no values for these signals.
    const s = session({
      operation: 'fetch_snapshot',
      commandStatus: 'SUCCEEDED',
      sentAt: NOW - 15_000, // sent 15 s ago
      lastDataAt: null,
    });
    expect(lastKnownStateStatus(s, [], null, null, NOW, 'UTC'))
      .toBe("The car answered but sent no values (it hasn't read these signals yet)");
  });

  // ── W4 boundary (Suggestion G10): test at exactly 10 s and 11 s ──────────
  // G10 replaces the 10 s guard with 2 s, which would fail these tests.

  it('fetch_snapshot: SUCCEEDED + no data + exactly 10 s elapsed → still waiting (W4 boundary)', () => {
    // At the boundary (now - sentAt === 10_000), the guard fires: now - sentAt <= 10_000.
    // "waiting…" should still show at exactly 10 s.
    const s = session({
      operation: 'fetch_snapshot',
      commandStatus: 'SUCCEEDED',
      sentAt: NOW - 10_000, // exactly 10 s ago
      lastDataAt: null,
    });
    expect(lastKnownStateStatus(s, [], null, null, NOW, 'UTC')).toContain('waiting');
  });

  it('fetch_snapshot: SUCCEEDED + no data + 11 s elapsed → no-values label (W4 boundary)', () => {
    // One second past the boundary: "waiting…" is replaced by the no-values label.
    // G10 (guard = 2 s) would have already switched at 3 s, but here we pin at 11 s.
    const s = session({
      operation: 'fetch_snapshot',
      commandStatus: 'SUCCEEDED',
      sentAt: NOW - 11_000, // 11 s ago
      lastDataAt: null,
    });
    expect(lastKnownStateStatus(s, [], null, null, NOW, 'UTC'))
      .toBe("The car answered but sent no values (it hasn't read these signals yet)");
  });

  // ── Activate: agent restart (B-W4) ──────────────────────────────────────
  // Restart label only when sentAt < heldSince < deactivateAt.

  it('activate: heldSince within watch window → agent-restart label', () => {
    const s = session({
      operation: 'activate',
      sentAt: NOW - 5 * 60_000,    // 10:08:20 PM
      deactivateAt: NOW + 13 * 60_000, // 10:26:20 PM (default)
      lastDataAt: NOW - 3 * 60_000,
    });
    const a = agent({ heldSince: NOW - 2 * 60_000 }); // 10:11:20 PM — after sentAt, before deactivateAt
    const result = lastKnownStateStatus(s, signals(), a, template(), NOW, 'UTC');
    expect(result).toBe("Stopped: the car's agent restarted at 10:11:20 PM");
  });

  it('activate: heldSince BEFORE sentAt → NOT agent-restart label', () => {
    const s = session({ operation: 'activate', sentAt: NOW - 2 * 60_000 });
    const a = agent({ heldSince: NOW - 5 * 60_000 }); // held before sentAt — normal
    const result = lastKnownStateStatus(s, signals(), a, template(), NOW, 'UTC');
    expect(result).not.toContain("Stopped: the car's agent restarted");
  });

  it('activate: heldSince AFTER deactivateAt → auto-stop wins, not restart (B-W4)', () => {
    // Auto-stop happened at deactivateAt; a later restart is irrelevant.
    const s = session({
      operation: 'activate',
      sentAt: NOW - 20 * 60_000,
      deactivateAt: NOW - 5 * 60_000, // auto-stopped 5 min ago
    });
    const a = agent({ heldSince: NOW - 2 * 60_000 }); // restarted after deactivateAt
    const result = lastKnownStateStatus(s, signals(), a, template(), NOW, 'UTC');
    expect(result).toBe('Stopped at 10:08:20 PM (auto-stop)');
  });

  // ── Activate: auto-stop ──────────────────────────────────────────────────

  it('activate: deactivateAt in the past → stopped/auto-stop label', () => {
    const s = session({ operation: 'activate', sentAt: NOW - 20 * 60_000, deactivateAt: NOW - 5 * 60_000 });
    const a = agent({ heldSince: NOW - 20 * 60_000 }); // heldSince == sentAt, not > sentAt
    expect(lastKnownStateStatus(s, signals(), a, template(), NOW, 'UTC')).toBe('Stopped at 10:08:20 PM (auto-stop)');
  });

  // ── Activate: periodic, reporting ───────────────────────────────────────

  it('activate: periodic 5 s, fresh data → exact reporting string (B-W8)', () => {
    const s = session({
      operation: 'activate',
      sentAt: NOW - 10 * 60_000,
      deactivateAt: NOW + 5 * 60_000, // 10:18:20 PM
      lastDataAt: NOW - 4_000,         // 4 s ago — within 20 s window
    });
    const t = template({ strategy: { periodic: { periodMs: 5_000 } } });
    const a = agent({ heldSince: NOW - 15 * 60_000 });
    expect(lastKnownStateStatus(s, signals(), a, t, NOW, 'UTC')).toBe('Reporting every 5 s until 10:18:20 PM');
  });

  it('activate: periodic 10 s, fresh data → "every 10 s" (B-W8: catches hard-coded period mutant)', () => {
    const s = session({
      operation: 'activate',
      sentAt: NOW - 10 * 60_000,
      deactivateAt: NOW + 5 * 60_000,
      lastDataAt: NOW - 4_000,
    });
    const t = template({ strategy: { periodic: { periodMs: 10_000 } } });
    const a = agent({ heldSince: NOW - 15 * 60_000 });
    expect(lastKnownStateStatus(s, signals(), a, t, NOW, 'UTC')).toBe('Reporting every 10 s until 10:18:20 PM');
  });

  it('activate: data at 2*period+5 s → still fresh (B-W8: catches missing +10 s in freshWindow)', () => {
    // freshWindow = 2*5000+10000 = 20 s.  Data 15 s ago is inside 20 s but outside 10 s.
    // If +10_000 were dropped the mutant makes freshWindow=10_000 and data would look stale.
    const s = session({
      operation: 'activate',
      sentAt: NOW - 10 * 60_000,
      deactivateAt: NOW + 5 * 60_000,
      lastDataAt: NOW - 15_000, // 15 s ago
    });
    const t = template({ strategy: { periodic: { periodMs: 5_000 } } });
    const a = agent({ heldSince: NOW - 15 * 60_000 });
    expect(lastKnownStateStatus(s, signals(), a, t, NOW, 'UTC')).toBe('Reporting every 5 s until 10:18:20 PM');
  });

  it('activate: periodic, stale data → started/no-data with sentAt time (B-W8)', () => {
    const s = session({
      operation: 'activate',
      sentAt: NOW - 10 * 60_000, // 10:03:20 PM
      deactivateAt: NOW + 5 * 60_000,
      lastDataAt: NOW - 6 * 60_000, // 6 min ago — stale vs 20 s window
    });
    const t = template({ strategy: { periodic: { periodMs: 5_000 } } });
    const a = agent({ heldSince: NOW - 15 * 60_000 });
    expect(lastKnownStateStatus(s, signals(), a, t, NOW, 'UTC')).toBe('Started 10:03:20 PM, no data for 6 min');
  });

  // ── Activate: on-change ──────────────────────────────────────────────────

  it('activate: onChange, data since sentAt → exact started/last-value string (B-W8)', () => {
    const s = session({
      operation: 'activate',
      sentAt: NOW - 5 * 60_000,       // 10:08:20 PM
      deactivateAt: NOW + 10 * 60_000,
      lastDataAt: NOW - 60_000,        // after sentAt ✓
      lastDataCarTimeMs: NOW - 55_000, // 10:12:25 PM
    });
    const t = template({ strategy: { onChange: {} } });
    const a = agent({ heldSince: NOW - 10 * 60_000 });
    expect(lastKnownStateStatus(s, signals(), a, t, NOW, 'UTC'))
      .toBe('Started 10:08:20 PM, last value 10:12:25 PM (the car sends only when a value changes)');
  });

  it('activate: onChange, lastDataAt BEFORE sentAt → no data label (B-C1)', () => {
    // Old data should not count as the current watch receiving data.
    const s = session({
      operation: 'activate',
      sentAt: NOW - 5 * 60_000,
      deactivateAt: NOW + 10 * 60_000,
      lastDataAt: NOW - 10 * 60_000, // before sentAt!
      lastDataCarTimeMs: NOW - 10 * 60_000,
    });
    const t = template({ strategy: { onChange: {} } });
    const a = agent({ heldSince: NOW - 15 * 60_000 });
    const result = lastKnownStateStatus(s, signals(), a, t, NOW, 'UTC');
    expect(result).toContain('no data for');
    expect(result).not.toContain('last value');
  });

  // ── Activate: no data yet ────────────────────────────────────────────────

  it('activate: no data at all → exact started/no-data string with sentAt (B-W8)', () => {
    // sentAt is 10:06:20 PM; "now" is 10:13:20 PM.  If the mutant swaps them,
    // the string would read "Started 10:13:20 PM" instead of "Started 10:06:20 PM".
    const s = session({
      operation: 'activate',
      sentAt: NOW - 7 * 60_000, // 10:06:20 PM
      deactivateAt: NOW + 8 * 60_000,
      lastDataAt: null,
    });
    const a = agent({ heldSince: NOW - 10 * 60_000 });
    expect(lastKnownStateStatus(s, [], a, template(), NOW, 'UTC')).toBe('Started 10:06:20 PM, no data for 7 min');
  });

  it('activate: lastDataAt BEFORE sentAt → no data label (B-C1 for activate)', () => {
    // The session's lastDataAt is from a prior Get once; the activate has not received data.
    const s = session({
      operation: 'activate',
      sentAt: NOW - 2 * 60_000,    // 10:11:20 PM
      deactivateAt: NOW + 13 * 60_000,
      lastDataAt: NOW - 5 * 60_000, // 10:08:20 PM — before sentAt
    });
    const a = agent({ heldSince: NOW - 10 * 60_000 });
    expect(lastKnownStateStatus(s, signals(), a, template(), NOW, 'UTC'))
      .toBe('Started 10:11:20 PM, no data for 2 min');
  });

  // ── Deactivate (B-W3) ────────────────────────────────────────────────────
  // The builder sets watchUntil = now_ms on deactivate, so deactivateAt is the
  // stop time.  Show "Stopped at HH:MM" with no "(auto-stop)" suffix.

  it('deactivate: user stopped the watch → "Stopped at HH:MM" with no auto-stop suffix (B-W3)', () => {
    // Proper fixture: deactivateAt = sentAt (watchUntil = now_ms on deactivate).
    const stopTime = NOW - 20 * 60_000; // 09:53:20 PM
    const s = session({
      operation: 'deactivate',
      sentAt: stopTime,
      deactivateAt: stopTime,
    });
    expect(lastKnownStateStatus(s, [], agent({ heldSince: NOW - 25 * 60_000 }), template(), NOW, 'UTC'))
      .toBe('Stopped at 09:53:20 PM');
  });

  it('deactivate: heldSince > sentAt → still shows stopped label (no restart suffix) (B-W3/B-W4)', () => {
    // For deactivate, a later agent restart does not change the label.
    const stopTime = NOW - 10 * 60_000; // 10:03:20 PM
    const s = session({
      operation: 'deactivate',
      sentAt: stopTime,
      deactivateAt: stopTime,
    });
    const a = agent({ heldSince: NOW - 2 * 60_000 }); // restarted after stop — irrelevant
    expect(lastKnownStateStatus(s, [], a, template(), NOW, 'UTC')).toBe('Stopped at 10:03:20 PM');
  });

  // ── Null-safety ───────────────────────────────────────────────────────────

  it('null agent does not cause errors', () => {
    const s = session({ operation: 'activate', lastDataAt: null });
    expect(() => lastKnownStateStatus(s, [], null, template(), NOW, 'UTC')).not.toThrow();
  });

  it('null template does not cause errors', () => {
    const s = session({ operation: 'activate', lastDataAt: null });
    expect(() => lastKnownStateStatus(s, [], agent(), null, NOW, 'UTC')).not.toThrow();
  });

  it('null deactivateAt → actual string (B-W8: not just typeof check)', () => {
    // deactivateAt=null: data is fresh but we cannot form the "until HH:MM" string,
    // so we fall through to the "no data for N min" path.
    const s = session({
      operation: 'activate',
      sentAt: NOW - 2 * 60_000, // 10:11:20 PM
      deactivateAt: null,
      lastDataAt: NOW - 3_000,   // after sentAt — fresh, but no deactivateAt for label
    });
    const t = template({ strategy: { periodic: { periodMs: 5_000 } } });
    const a = agent({ heldSince: NOW - 10 * 60_000 });
    // "0 min" because lastDataAt is only 3 s ago; deactivateAt=null forces the stale path.
    expect(lastKnownStateStatus(s, signals(), a, t, NOW, 'UTC')).toBe('Started 10:11:20 PM, no data for 0 min');
  });
});

// ── Time zone is honoured, not pinned to UTC (review G4 part B cycle 2 W3) ───
describe('lastKnownStateStatus — timeZone argument', () => {
  it('formats times in the zone it is given', () => {
    const s = session({ operation: 'fetch_snapshot', sentAt: NOW - 5_000, lastDataAt: null, commandStatus: 'SENT' });
    const utc = lastKnownStateStatus(s, [], null, null, NOW, 'UTC');
    const la = lastKnownStateStatus(s, [], null, null, NOW, 'America/Los_Angeles');
    const laTime = new Date(NOW - 5_000).toLocaleTimeString('en-US', {
      hour: '2-digit', minute: '2-digit', second: '2-digit', timeZone: 'America/Los_Angeles',
    });
    expect(la).toContain(laTime);
    expect(la).not.toBe(utc);
  });
});
