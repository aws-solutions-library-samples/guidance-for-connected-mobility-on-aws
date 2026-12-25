// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Unit tests for campaignSyncStatus.ts (T4.1).
// All times are in UTC so results are deterministic on any machine.

import { describe, it, expect } from 'vitest';
import {
  campaignSyncLabel,
  formatTime,
  shortHash,
  type SyncStatusEntry,
  type SyncRowMeta,
  type StatusIndicatorType,
} from './campaignSyncStatus';

// Every case below displays UTC so results don't depend on the machine's zone.
const syncLabel = (e: SyncStatusEntry, m: SyncRowMeta, n: number) => campaignSyncLabel(e, m, n, 'UTC');
const fmtUTC = (t: number, n: number) => formatTime(t, n, 'UTC');

// ─── Reference timestamps (all UTC) ─────────────────────────────────────────
// 2024-05-15T14:30:00Z
const NOW = Date.UTC(2024, 4, 15, 14, 30, 0);       // "now"
const SAME_DAY_EARLY = Date.UTC(2024, 4, 15, 10, 43, 0);  // same UTC day, 10:43
const PREV_DAY       = Date.UTC(2024, 4, 14, 11, 5, 0);   // different day, May 14
const STALE          = NOW - 3 * 60 * 1000;         // 3 min ago (> 2 min)
const FRESH          = NOW - 60 * 1000;              // 1 min ago (< 2 min)
const EXACTLY_2MIN   = NOW - 2 * 60 * 1000;         // exactly 2 min (counts as stale)

const EMPTY_META: SyncRowMeta = {};
const META_WITH_SIGNALS: SyncRowMeta = {
  syncId: 'my-campaign@abc123def456',
  syncIdSince: SAME_DAY_EARLY,
  signalsToCollect: Array.from({ length: 100 }, (_, i) => i + 1),
  undecodableSignals: [301, 302, 303],
};

// ─── formatTime ──────────────────────────────────────────────────────────────

describe('formatTime', () => {
  it('returns HH:MM for a time on the same UTC day', () => {
    expect(fmtUTC(SAME_DAY_EARLY, NOW)).toBe('10:43');
  });

  it('returns HH:MM for the boundary (same UTC day)', () => {
    // Midnight UTC on NOW's day
    const midnight = Date.UTC(2024, 4, 15, 0, 0, 0);
    expect(fmtUTC(midnight, NOW)).toBe('00:00');
  });

  it('returns date and time for a different UTC day', () => {
    expect(fmtUTC(PREV_DAY, NOW)).toBe('May 14, 2024, 11:05');
  });

  it('zero-pads hours and minutes', () => {
    const t = Date.UTC(2024, 4, 15, 9, 5, 0);
    expect(fmtUTC(t, NOW)).toBe('09:05');
  });
});

// ─── shortHash ───────────────────────────────────────────────────────────────

describe('shortHash', () => {
  it('extracts the part after the last @', () => {
    expect(shortHash('my-campaign@abc123def456')).toBe('abc123def456');
  });

  it('handles a name with no @ (legacy)', () => {
    expect(shortHash('retired-base-v1')).toBe('');
  });

  it('uses the LAST @ when the hash itself cannot contain one', () => {
    // campaign names may not contain @, so only one @ exists
    expect(shortHash('name@aabbccdd1122')).toBe('aabbccdd1122');
  });

  it('returns empty string for undefined', () => {
    expect(shortHash(undefined)).toBe('');
  });

  it('returns empty string for empty string', () => {
    expect(shortHash('')).toBe('');
  });
});

// ─── No syncStatus → legacy "Pending sync" ───────────────────────────────────

describe('campaignSyncLabel — no syncStatus', () => {
  it('returns pending type and "Pending sync" text', () => {
    const label = syncLabel({}, EMPTY_META, NOW);
    expect(label.type).toBe('pending');
    expect(label.text).toBe('Pending sync');
  });

  it('no syncStatus with undecodable signals includes detail', () => {
    const label = syncLabel({}, META_WITH_SIGNALS, NOW);
    expect(label.type).toBe('pending');
    expect(label.detail).toBe('Car can\'t decode 3 of 100 signals');
  });
});

// ─── HEALTHY ─────────────────────────────────────────────────────────────────

describe('campaignSyncLabel — HEALTHY', () => {
  const entry: SyncStatusEntry = {
    syncStatus: 'HEALTHY',
    carSyncSince: SAME_DAY_EARLY,
    lastCheckinAt: FRESH,
  };

  it('type is success', () => {
    expect(syncLabel(entry, EMPTY_META, NOW).type).toBe('success');
  });

  it('text shows "On car since HH:MM" for same-day time', () => {
    expect(syncLabel(entry, EMPTY_META, NOW).text).toBe('On car since 10:43');
  });

  it('text shows "On car since date and time" for prior-day time', () => {
    const e: SyncStatusEntry = { ...entry, carSyncSince: PREV_DAY, lastCheckinAt: FRESH };
    expect(syncLabel(e, EMPTY_META, NOW).text).toBe('On car since May 14, 2024, 11:05');
  });

  it('stale check-in appends "at last check-in, HH:MM"', () => {
    const e: SyncStatusEntry = { ...entry, lastCheckinAt: STALE };
    // STALE is 3 min ago from NOW=14:30:00 → 14:27:00
    const label = syncLabel(e, EMPTY_META, NOW);
    expect(label.text).toBe('On car since 10:43, at last check-in, 14:27');
  });

  it('no lastCheckinAt → "No check-in recorded" and type info', () => {
    const e: SyncStatusEntry = { syncStatus: 'HEALTHY', carSyncSince: SAME_DAY_EARLY };
    const lbl = syncLabel(e, EMPTY_META, NOW);
    expect(lbl.text).toBe('No check-in recorded');
    expect(lbl.type).toBe('info');
  });

  it('exactly 2 minutes old is treated as stale', () => {
    const e: SyncStatusEntry = { ...entry, lastCheckinAt: EXACTLY_2MIN };
    expect(syncLabel(e, EMPTY_META, NOW).text).toContain('at last check-in');
  });

  it('no carSyncSince gives "On car" without the since part', () => {
    const e: SyncStatusEntry = { syncStatus: 'HEALTHY', lastCheckinAt: FRESH };
    expect(syncLabel(e, EMPTY_META, NOW).text).toBe('On car');
  });

  it('no detail when no undecodable signals', () => {
    expect(syncLabel(entry, EMPTY_META, NOW).detail).toBeUndefined();
  });

  it('detail present when undecodable signals exist', () => {
    const label = syncLabel(entry, META_WITH_SIGNALS, NOW);
    expect(label.detail).toBe("Car can't decode 3 of 100 signals");
  });
});

// ─── OUTDATED ────────────────────────────────────────────────────────────────

describe('campaignSyncLabel — OUTDATED', () => {
  it('shows versioned text when carSyncId has @', () => {
    const entry: SyncStatusEntry = {
      syncStatus: 'OUTDATED',
      carSyncId: 'my-campaign@oldoldhash',
      carSyncSince: SAME_DAY_EARLY,
      lastCheckinAt: FRESH,
    };
    const meta: SyncRowMeta = { syncIdSince: NOW };
    const label = syncLabel(entry, meta, NOW);
    expect(label.type).toBe('warning');
    expect(label.text).toBe('Older version on car since 10:43; current saved 14:30');
  });

  it('shows legacy text when carSyncId has no @', () => {
    const entry: SyncStatusEntry = {
      syncStatus: 'OUTDATED',
      carSyncId: 'retired-base-v1',  // bare name, no @
      lastCheckinAt: FRESH,
    };
    const label = syncLabel(entry, EMPTY_META, NOW);
    expect(label.type).toBe('warning');
    expect(label.text).toBe('Older version on car (from before versioning)');
  });

  it('stale check-in appended on versioned OUTDATED', () => {
    const entry: SyncStatusEntry = {
      syncStatus: 'OUTDATED',
      carSyncId: 'my-campaign@oldoldhash',
      carSyncSince: SAME_DAY_EARLY,
      lastCheckinAt: STALE,
    };
    const meta: SyncRowMeta = { syncIdSince: NOW };
    const label = syncLabel(entry, meta, NOW);
    expect(label.text).toContain(', at last check-in,');
  });

  it('no carSyncId treated as legacy (no @ present)', () => {
    const entry: SyncStatusEntry = { syncStatus: 'OUTDATED', lastCheckinAt: FRESH };
    const label = syncLabel(entry, EMPTY_META, NOW);
    expect(label.text).toBe('Older version on car (from before versioning)');
  });
});

// ─── PENDING ─────────────────────────────────────────────────────────────────

describe('campaignSyncLabel — PENDING', () => {
  it('type is pending, base text without reason', () => {
    const entry: SyncStatusEntry = { syncStatus: 'PENDING', lastCheckinAt: FRESH };
    const label = syncLabel(entry, EMPTY_META, NOW);
    expect(label.type).toBe('pending');
    expect(label.text).toBe('Sent, not yet on car');
  });

  it('syncReason appended with em-dash when present', () => {
    const entry: SyncStatusEntry = { syncStatus: 'PENDING', syncReason: 'manifest activating', lastCheckinAt: FRESH };
    expect(syncLabel(entry, EMPTY_META, NOW).text).toBe('Sent, not yet on car — manifest activating');
  });

  it('no lastCheckinAt → "No check-in recorded"', () => {
    const entry: SyncStatusEntry = { syncStatus: 'PENDING' };
    expect(syncLabel(entry, EMPTY_META, NOW).text).toBe('No check-in recorded');
  });
});

// ─── MISSING ─────────────────────────────────────────────────────────────────

describe('campaignSyncLabel — MISSING', () => {
  it('type is error', () => {
    const entry: SyncStatusEntry = { syncStatus: 'MISSING', syncReason: 'FWE build failed', lastCheckinAt: FRESH };
    expect(syncLabel(entry, EMPTY_META, NOW).type).toBe('error');
  });

  it('text shows "Not on car: <reason>"', () => {
    const entry: SyncStatusEntry = { syncStatus: 'MISSING', syncReason: 'FWE build failed', lastCheckinAt: FRESH };
    expect(syncLabel(entry, EMPTY_META, NOW).text).toBe('Not on car: FWE build failed');
  });

  it('text shows "Not on car" when no syncReason', () => {
    const entry: SyncStatusEntry = { syncStatus: 'MISSING', lastCheckinAt: FRESH };
    expect(syncLabel(entry, EMPTY_META, NOW).text).toBe('Not on car');
  });

  it('stale freshness appended', () => {
    const entry: SyncStatusEntry = { syncStatus: 'MISSING', syncReason: 'dropped', lastCheckinAt: STALE };
    expect(syncLabel(entry, EMPTY_META, NOW).text).toContain(', at last check-in,');
  });
});

// ─── NOT_SENT ────────────────────────────────────────────────────────────────

describe('campaignSyncLabel — NOT_SENT', () => {
  it('type is stopped', () => {
    const entry: SyncStatusEntry = { syncStatus: 'NOT_SENT', syncReason: 'INVALID: bad period', lastCheckinAt: FRESH };
    expect(syncLabel(entry, EMPTY_META, NOW).type).toBe('stopped');
  });

  it('text shows "Not sent: <reason>"', () => {
    const entry: SyncStatusEntry = { syncStatus: 'NOT_SENT', syncReason: 'MANIFEST_MISMATCH: meridian-zephyr-v1', lastCheckinAt: FRESH };
    expect(syncLabel(entry, EMPTY_META, NOW).text).toBe('Not sent: MANIFEST_MISMATCH: meridian-zephyr-v1');
  });

  it('text shows "Not sent" when no reason', () => {
    const entry: SyncStatusEntry = { syncStatus: 'NOT_SENT', lastCheckinAt: FRESH };
    expect(syncLabel(entry, EMPTY_META, NOW).text).toBe('Not sent');
  });

  it('no lastCheckinAt → "No check-in recorded" and type info', () => {
    const entry: SyncStatusEntry = { syncStatus: 'NOT_SENT', syncReason: 'DUPLICATE' };
    const lbl = syncLabel(entry, EMPTY_META, NOW);
    expect(lbl.text).toBe('No check-in recorded');
    expect(lbl.type).toBe('info');
  });
});

// ─── EXPIRED (spec 2026-12-23-campaign-schedule, Fix Group 4) ───────────────

describe('campaignSyncLabel — EXPIRED', () => {
  it('text says expired, not "Not on car", and type is stopped (not error)', () => {
    const entry: SyncStatusEntry = {
      syncStatus: 'EXPIRED', syncReason: 'schedule ended; the car no longer holds this campaign', lastCheckinAt: FRESH,
    };
    const lbl = syncLabel(entry, EMPTY_META, NOW);
    expect(lbl.text).toBe('Expired: not collecting');
    expect(lbl.type).toBe('stopped');
  });

  it('stale freshness appended', () => {
    const entry: SyncStatusEntry = { syncStatus: 'EXPIRED', lastCheckinAt: STALE };
    expect(syncLabel(entry, EMPTY_META, NOW).text).toContain('Expired: not collecting, at last check-in,');
  });
});

// ─── Undecodable signals detail ───────────────────────────────────────────────

describe('undecodable signals detail', () => {
  it('detail is undefined when no undecodable signals', () => {
    const entry: SyncStatusEntry = { syncStatus: 'HEALTHY', carSyncSince: SAME_DAY_EARLY, lastCheckinAt: FRESH };
    const meta: SyncRowMeta = { signalsToCollect: [1, 2, 3] };
    expect(syncLabel(entry, meta, NOW).detail).toBeUndefined();
  });

  it('detail is undefined when undecodableSignals is empty array', () => {
    const entry: SyncStatusEntry = { syncStatus: 'HEALTHY', lastCheckinAt: FRESH };
    const meta: SyncRowMeta = { undecodableSignals: [] };
    expect(syncLabel(entry, meta, NOW).detail).toBeUndefined();
  });

  it('detail string uses signalsToCollect.length as M', () => {
    const entry: SyncStatusEntry = { syncStatus: 'HEALTHY', lastCheckinAt: FRESH };
    const meta: SyncRowMeta = {
      signalsToCollect: Array.from({ length: 293 }, (_, i) => i + 1),
      undecodableSignals: Array.from({ length: 24 }, (_, i) => 300 + i),
    };
    expect(syncLabel(entry, meta, NOW).detail).toBe("Car can't decode 24 of 293 signals");
  });

  it('M is 0 when signalsToCollect is undefined', () => {
    const entry: SyncStatusEntry = { syncStatus: 'HEALTHY', lastCheckinAt: FRESH };
    const meta: SyncRowMeta = { undecodableSignals: [301] };
    expect(syncLabel(entry, meta, NOW).detail).toBe("Car can't decode 1 of 0 signals");
  });
});

// ─── Mutation guard: type must match syncStatus ───────────────────────────────
// These tests catch the class of mutation where the wrong type is returned.

describe('type correctness (mutation guards)', () => {
  const cases: Array<[string, SyncStatusEntry, StatusIndicatorType]> = [
    ['HEALTHY',  { syncStatus: 'HEALTHY',  lastCheckinAt: FRESH }, 'success'],
    ['OUTDATED', { syncStatus: 'OUTDATED', carSyncId: 'name@old', lastCheckinAt: FRESH }, 'warning'],
    ['PENDING',  { syncStatus: 'PENDING',  lastCheckinAt: FRESH }, 'pending'],
    ['MISSING',  { syncStatus: 'MISSING',  lastCheckinAt: FRESH }, 'error'],
    ['NOT_SENT', { syncStatus: 'NOT_SENT', lastCheckinAt: FRESH }, 'stopped'],
    ['EXPIRED',  { syncStatus: 'EXPIRED',  lastCheckinAt: FRESH }, 'stopped'],
    // No lastCheckinAt → type is always 'info' regardless of syncStatus
    ['HEALTHY no-checkin',  { syncStatus: 'HEALTHY'  }, 'info'],
    ['NOT_SENT no-checkin', { syncStatus: 'NOT_SENT' }, 'info'],
  ] as const;

  for (const [status, entry, expectedType] of cases) {
    it(`${status} → type=${expectedType}`, () => {
      expect(syncLabel(entry, EMPTY_META, NOW).type).toBe(expectedType);
    });
  }
});



// ─── Display zone ─────────────────────────────────────────────────────────────

describe('display time zone', () => {
  it('formats in the given zone, not UTC', () => {
    // 10:43Z on 2024-05-15 is 03:43 in Los Angeles (PDT, UTC-7).
    expect(formatTime(SAME_DAY_EARLY, NOW, 'America/Los_Angeles')).toBe('03:43');
  });

  it('decides "same day" in the given zone', () => {
    // 2024-05-15T02:00Z is still May 14 in Los Angeles, while NOW (14:30Z) is May 15 there.
    const t = Date.UTC(2024, 4, 15, 2, 0, 0);
    expect(formatTime(t, NOW, 'America/Los_Angeles')).toBe('May 14, 2024, 19:00');
    expect(formatTime(t, NOW, 'UTC')).toBe('02:00');
  });

  it('campaignSyncLabel passes the zone through', () => {
    const e: SyncStatusEntry = { syncStatus: 'HEALTHY', carSyncSince: SAME_DAY_EARLY, lastCheckinAt: FRESH };
    expect(campaignSyncLabel(e, EMPTY_META, NOW, 'America/Los_Angeles').text).toBe('On car since 03:43');
  });
});

// ─── perCarSyncRows ───────────────────────────────────────────────────────────

import {
  perCarSyncRows,
  type CampaignRowForSync,
} from './campaignSyncStatus';

const VIN1 = 'MRDN0000000000001';  // RUNNING vehicle row + in carSync
const VIN2 = 'MRDN0000000000002';  // SUSPENDED vehicle row + in carSync
const VIN3 = 'MRDN0000000000003';  // only in carSync, carries undecodableSignals

const SYNC_ID = 'my-campaign@abc123def456';

// Template row (targetArn === 'template') — must not appear in output
const TEMPLATE_ROW: CampaignRowForSync = {
  campaignName: 'gps',
  targetArn: 'template',
  status: 'RUNNING',
  syncId: SYNC_ID,
  signalsToCollect: [1, 2, 3],
};

// RUNNING vehicle: row for VIN1
const RUNNING_ROW: CampaignRowForSync = {
  campaignName: 'gps',
  targetArn: `vehicle:${VIN1}`,
  status: 'RUNNING',
  syncId: SYNC_ID,
  syncIdSince: SAME_DAY_EARLY,
  signalsToCollect: [1, 2, 3],
  syncStatus: 'HEALTHY',
  carSyncSince: SAME_DAY_EARLY,
  lastCheckinAt: FRESH,
};

// SUSPENDED vehicle: row for VIN2
const SUSPENDED_ROW: CampaignRowForSync = {
  campaignName: 'gps',
  targetArn: `vehicle:${VIN2}`,
  status: 'SUSPENDED',
  syncId: SYNC_ID,
  signalsToCollect: [1, 2, 3],
  syncStatus: 'HEALTHY',
  carSyncSince: SAME_DAY_EARLY,
  lastCheckinAt: FRESH,
};

// `all` row with carSync for VIN1, VIN2, VIN3
const ALL_ROW: CampaignRowForSync = {
  campaignName: 'gps',
  targetArn: 'all',
  status: 'RUNNING',
  // retire D4: `all` rows carry only syncIdByManifest (no top-level syncId).
  syncIdByManifest: { 'meridian-azimuth-v1': { syncId: SYNC_ID, since: SAME_DAY_EARLY } },
  signalsToCollect: [1, 2, 3],
  carSync: {
    [VIN1]: { syncStatus: 'HEALTHY', carSyncSince: SAME_DAY_EARLY, lastCheckinAt: FRESH },
    [VIN2]: { syncStatus: 'NOT_SENT', syncReason: 'MANIFEST_MISMATCH', lastCheckinAt: FRESH },
    [VIN3]: { syncStatus: 'MISSING', syncReason: 'check failed', lastCheckinAt: FRESH,
              undecodableSignals: [301, 302] },
  },
};

const ALL_CAMPAIGNS = [TEMPLATE_ROW, RUNNING_ROW, SUSPENDED_ROW, ALL_ROW];

describe('perCarSyncRows', () => {
  it('returns one row for the RUNNING vehicle row (VIN1)', () => {
    const rows = perCarSyncRows('gps', ALL_CAMPAIGNS, NOW, 'UTC');
    const vin1Row = rows.find(r => r.vin === VIN1);
    expect(vin1Row).toBeDefined();
    expect(vin1Row!.campaignStatus).toBe('RUNNING');
    expect(vin1Row!.syncText).toBe('On car since 10:43');
    expect(vin1Row!.syncType).toBe('success');
    expect(vin1Row!.hash).toBe('abc123def456');
  });

  it('SUSPENDED vehicle row VIN2 is not shown directly — the all carSync entry is shown instead', () => {
    const rows = perCarSyncRows('gps', ALL_CAMPAIGNS, NOW, 'UTC');
    // VIN2 appears exactly once: from the all row's carSync (NOT from the SUSPENDED vehicle row)
    const vin2Rows = rows.filter(r => r.vin === VIN2);
    expect(vin2Rows).toHaveLength(1);
    // The all row's carSync entry for VIN2 has NOT_SENT
    expect(vin2Rows[0].syncType).not.toBe('success');  // not from the SUSPENDED row's HEALTHY
    expect(vin2Rows[0].campaignStatus).toBe('RUNNING'); // from the all row's status
  });

  it('VIN3 (only in carSync) is shown with undecodableSignals detail', () => {
    const rows = perCarSyncRows('gps', ALL_CAMPAIGNS, NOW, 'UTC');
    const vin3Row = rows.find(r => r.vin === VIN3);
    expect(vin3Row).toBeDefined();
    expect(vin3Row!.syncType).toBe('error');  // MISSING
    expect(vin3Row!.detail).toMatch(/decode 2/);
  });

  it('total row count is 3 (VIN1 from RUNNING row, VIN2 and VIN3 from all carSync)', () => {
    const rows = perCarSyncRows('gps', ALL_CAMPAIGNS, NOW, 'UTC');
    expect(rows).toHaveLength(3);
  });

  it('template row is not in the output', () => {
    const rows = perCarSyncRows('gps', ALL_CAMPAIGNS, NOW, 'UTC');
    expect(rows.every(r => r.vin !== 'template')).toBe(true);
  });

  it('S1 mutant guard — all carSync undecodableSignals come from carSync[vin], not from the row', () => {
    // VIN3's all carSync entry has undecodableSignals; the row-level field is undefined.
    // A mutant that reads row.undecodableSignals (undefined) instead of entry.undecodableSignals
    // would produce no detail for VIN3.
    const rows = perCarSyncRows('gps', ALL_CAMPAIGNS, NOW, 'UTC');
    const vin3Row = rows.find(r => r.vin === VIN3);
    expect(vin3Row!.detail).toBeTruthy();
  });

  it('S2 mutant guard — all rows contribute entries (dropping all rows removes VIN2 and VIN3)', () => {
    // Without all rows, only RUNNING vehicle rows would appear: just VIN1.
    const rows = perCarSyncRows('gps', ALL_CAMPAIGNS, NOW, 'UTC');
    expect(rows.some(r => r.vin === VIN3)).toBe(true);
  });

  it('S3 mutant guard — VIN1 appears exactly once (not from both RUNNING row and all carSync)', () => {
    const rows = perCarSyncRows('gps', ALL_CAMPAIGNS, NOW, 'UTC');
    const vin1Rows = rows.filter(r => r.vin === VIN1);
    expect(vin1Rows).toHaveLength(1);
  });
});

describe('perCarSyncRows — a SUSPENDED assignment with no other coverage (review G4 c2)', () => {
  it('is listed once, with its campaign status', () => {
    const rows = perCarSyncRows('gps', [TEMPLATE_ROW, SUSPENDED_ROW], NOW, 'UTC');
    expect(rows).toHaveLength(1);
    expect(rows[0].vin).toBe(VIN2);
    expect(rows[0].campaignStatus).toBe('SUSPENDED');
  });

  it('is still left out when an all row already lists its VIN', () => {
    const rows = perCarSyncRows('gps', ALL_CAMPAIGNS, NOW, 'UTC');
    expect(rows.filter((r) => r.vin === VIN2)).toHaveLength(1);
  });
});

describe('perCarSyncRows — `all` row scheme ID comes from syncIdByManifest (retire D4)', () => {
  const OLDER = SAME_DAY_EARLY - 60_000;
  const multiBase = (carSyncId?: string): CampaignRowForSync => ({
    campaignName: 'gps',
    targetArn: 'all',
    status: 'RUNNING',
    // A stale top-level syncId (pre-retire item) must not be read.
    syncId: 'gps@toplevel00000',
    syncIdSince: NOW - 1000,
    syncIdByManifest: {
      'meridian-azimuth-v1': { syncId: 'gps@azimuth11111', since: OLDER },
      'meridian-zenith-v1': { syncId: 'gps@zenith222222', since: SAME_DAY_EARLY },
    },
    signalsToCollect: [1],
    carSync: {
      [VIN3]: { syncStatus: 'OUTDATED', carSyncId, carSyncSince: OLDER, lastCheckinAt: FRESH },
    },
  });

  it('VIN3 hash is the syncIdByManifest entry (ALL_ROW has no top-level syncId)', () => {
    const rows = perCarSyncRows('gps', ALL_CAMPAIGNS, NOW, 'UTC');
    expect(rows.find(r => r.vin === VIN3)!.hash).toBe('abc123def456');
  });

  it('uses the base whose syncId the car holds', () => {
    const rows = perCarSyncRows('gps', [multiBase('gps@azimuth11111')], NOW, 'UTC');
    expect(rows[0].hash).toBe('azimuth11111');
  });

  it('otherwise the base with the most recent since, and its since as "current saved"', () => {
    const rows = perCarSyncRows('gps', [multiBase('gps@other0000000')], NOW, 'UTC');
    expect(rows[0].hash).toBe('zenith222222');
    expect(rows[0].syncText).toContain('current saved 10:43');
  });
});
