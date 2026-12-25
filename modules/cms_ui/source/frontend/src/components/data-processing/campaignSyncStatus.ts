// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Pure helpers (no React, no I/O) for rendering campaign sync-status labels.
// T4.1 — spec D7/D8: status entries, freshness rule, undecodable-signal detail.
//
// All epoch-ms times are JS numbers.  `now` is passed in so callers (and tests)
// control the reference point.  Times display in the browser's zone; tests pass
// an explicit zone so they are deterministic on any machine.

export type StatusIndicatorType =
  | 'success'
  | 'warning'
  | 'pending'
  | 'error'
  | 'stopped'
  | 'info';

/** Fields that come from the per-vehicle top-level row OR from carSync[vin]. */
export interface SyncStatusEntry {
  syncStatus?: string;
  carSyncSince?: number;   // epoch ms
  carSyncId?: string;      // the ID the car holds (OUTDATED rows)
  syncReason?: string;     // PENDING / MISSING / NOT_SENT reason string
  lastCheckinAt?: number;  // epoch ms
}

/** Row-level metadata fields. */
export interface SyncRowMeta {
  syncId?: string;             // current scheme ID, e.g. "name@abc123def456"
  syncIdSince?: number;        // epoch ms when this ID was first published
  signalsToCollect?: number[];
  undecodableSignals?: number[];
}

/** What the UI renders for one (car, campaign) pair. */
export interface SyncLabel {
  type: StatusIndicatorType;
  text: string;
  detail?: string;
}

// ─── Internal helpers ────────────────────────────────────────────────────────

const TWO_MINUTES_MS = 2 * 60 * 1000;

/** Returns the part of a sync ID after the last '@', or '' if none. */
export function shortHash(syncId?: string): string {
  if (!syncId) return '';
  const idx = syncId.lastIndexOf('@');
  return idx >= 0 ? syncId.slice(idx + 1) : '';
}

/** True when syncId was written by the versioned processor (contains '@'). */
function isVersioned(id?: string): boolean {
  return typeof id === 'string' && id.includes('@');
}

/** Format an epoch-ms timestamp in `timeZone` (default: the browser's zone).
 *
 * Same calendar day as `now` → "HH:MM" (24-hour); otherwise "Mon D, YYYY, HH:MM". Tests pass `'UTC'` so the
 * output doesn't depend on the machine's zone; the UI passes nothing, so users see their local time.
 */
export function formatTime(epochMs: number, now: number, timeZone?: string): string {
  const day = new Intl.DateTimeFormat('en-US', { timeZone, year: 'numeric', month: '2-digit', day: '2-digit' });
  const time = new Intl.DateTimeFormat('en-US', { timeZone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  const hm = time.format(new Date(epochMs));
  if (day.format(new Date(epochMs)) === day.format(new Date(now))) return hm;
  const date = new Intl.DateTimeFormat('en-US', { timeZone, month: 'short', day: 'numeric', year: 'numeric' });
  return `${date.format(new Date(epochMs))}, ${hm}`;
}

// ─── Freshness suffix ────────────────────────────────────────────────────────

type FreshnessResult =
  | { kind: 'fresh' }
  | { kind: 'stale'; timeText: string }
  | { kind: 'none' };

function freshnessOf(lastCheckinAt: number | undefined, now: number, timeZone?: string): FreshnessResult {
  if (lastCheckinAt === undefined || lastCheckinAt === null) return { kind: 'none' };
  if (now - lastCheckinAt >= TWO_MINUTES_MS) {
    return { kind: 'stale', timeText: formatTime(lastCheckinAt, now, timeZone) };
  }
  return { kind: 'fresh' };
}

function withFreshness(baseText: string, f: FreshnessResult): string {
  if (f.kind === 'none') return 'No check-in recorded';
  if (f.kind === 'stale') return `${baseText}, at last check-in, ${f.timeText}`;
  return baseText;
}

/** When there is no check-in record, degrade the type to neutral 'info'
 *  regardless of the computed sync status.  A HEALTHY label with no
 *  check-in is the old processor's value — the car may not actually be
 *  current.
 */
function applyNoCheckinType(label: SyncLabel, f: FreshnessResult): SyncLabel {
  if (f.kind === 'none') return { ...label, type: 'info' };
  return label;
}

// ─── Undecodable-signal detail ───────────────────────────────────────────────

function undecodableDetail(meta: SyncRowMeta): string | undefined {
  if (!meta.undecodableSignals?.length) return undefined;
  const n = meta.undecodableSignals.length;
  const m = meta.signalsToCollect?.length ?? 0;
  return `Car can't decode ${n} of ${m} signals`;
}

// ─── Main exported function ──────────────────────────────────────────────────

/**
 * Turn one (status entry, row metadata) pair into a Cloudscape StatusIndicator
 * descriptor.
 *
 * @param entry  Top-level per-vehicle fields OR carSync[vin] from an `all` row.
 * @param meta   Row-level fields: syncId, syncIdSince, signalsToCollect, undecodableSignals.
 * @param now    Current epoch ms (passed in for deterministic tests).
 * @param timeZone  IANA zone for displayed times; omit for the browser's zone.
 */
export function campaignSyncLabel(
  entry: SyncStatusEntry,
  meta: SyncRowMeta,
  now: number,
  timeZone?: string,
): SyncLabel {
  const detail = undecodableDetail(meta);
  const f = freshnessOf(entry.lastCheckinAt, now, timeZone);
  const fmt = (t: number) => formatTime(t, now, timeZone);

  if (!entry.syncStatus) {
    // Legacy / not-yet-evaluated rows: preserve the existing "Pending sync" text.
    return { type: 'pending', text: 'Pending sync', detail };
  }

  switch (entry.syncStatus) {
    case 'HEALTHY': {
      const since = entry.carSyncSince != null ? ` since ${fmt(entry.carSyncSince)}` : '';
      const baseText = `On car${since}`;
      return applyNoCheckinType({ type: 'success', text: withFreshness(baseText, f), detail }, f);
    }

    case 'OUTDATED': {
      let baseText: string;
      if (isVersioned(entry.carSyncId)) {
        const sincePart  = entry.carSyncSince != null ? ` since ${fmt(entry.carSyncSince)}` : '';
        const savedPart  = meta.syncIdSince   != null ? `; current saved ${fmt(meta.syncIdSince)}` : '';
        baseText = `Older version on car${sincePart}${savedPart}`;
      } else {
        baseText = 'Older version on car (from before versioning)';
      }
      return applyNoCheckinType({ type: 'warning', text: withFreshness(baseText, f), detail }, f);
    }

    case 'PENDING': {
      const baseText = entry.syncReason
        ? `Sent, not yet on car — ${entry.syncReason}`
        : 'Sent, not yet on car';
      return applyNoCheckinType({ type: 'pending', text: withFreshness(baseText, f), detail }, f);
    }

    case 'MISSING': {
      const baseText = `Not on car${entry.syncReason ? `: ${entry.syncReason}` : ''}`;
      return applyNoCheckinType({ type: 'error', text: withFreshness(baseText, f), detail }, f);
    }

    case 'NOT_SENT': {
      const baseText = `Not sent${entry.syncReason ? `: ${entry.syncReason}` : ''}`;
      // NOT_SENT is the processor's current decision; still apply freshness so the
      // UI can show when the row was last evaluated.
      return applyNoCheckinType({ type: 'stopped', text: withFreshness(baseText, f), detail }, f);
    }

    case 'EXPIRED': {
      // The schedule ended and the car dropped the scheme, as it should (spec 2026-12-23-campaign-schedule,
      // Fix Group 4). Not an error: shown stopped, never as behind.
      return applyNoCheckinType({ type: 'stopped', text: withFreshness('Expired: not collecting', f), detail }, f);
    }

    default:
      return { type: 'info', text: entry.syncStatus, detail };
  }
}

// ─── Per-car sync rows (pure, exported for CampaignViewer) ──────────────────

/** Minimal campaign-row shape needed by perCarSyncRows. */
export interface CampaignRowForSync {
  campaignName: string;
  targetArn: string;
  status: string;
  // row-level sync fields
  syncId?: string;
  syncIdSince?: number;
  signalsToCollect?: number[];
  undecodableSignals?: number[];
  // `all` rows carry no top-level syncId: one {syncId, since} per manifest base (retire D3/D4).
  syncIdByManifest?: Record<string, { syncId?: string; since?: number }>;
  // per-vehicle entry fields (top-level on vehicle: rows)
  syncStatus?: string;
  carSyncSince?: number;
  carSyncId?: string;
  syncReason?: string;
  lastCheckinAt?: number;
  // per-car map on `all` rows
  carSync?: Record<string, {
    syncStatus?: string;
    carSyncSince?: number;
    carSyncId?: string;
    syncReason?: string;
    lastCheckinAt?: number;
    undecodableSignals?: number[];
  }>;
}

export interface PerCarRow {
  vin: string;
  /** FWE campaign status of the source row ('RUNNING', 'SUSPENDED', or the all row's status). */
  campaignStatus: string;
  syncText: string;
  syncType: StatusIndicatorType;
  hash: string;
  detail?: string;
}

/**
 * The current scheme ID an `all` row holds for one car. `all` rows carry one ID per manifest base in
 * `syncIdByManifest` and carSync[vin] doesn't name the car's base, so: the base whose syncId the car holds;
 * otherwise the base with the most recent `since`.
 */
export function allRowSyncIdFor(
  row: Pick<CampaignRowForSync, 'syncIdByManifest'>,
  carSyncId?: string,
): { syncId?: string; syncIdSince?: number } {
  const entries = Object.values(row.syncIdByManifest ?? {}).filter(e => e?.syncId);
  const pick = entries.find(e => carSyncId != null && e.syncId === carSyncId)
    ?? entries.reduce<(typeof entries)[number] | undefined>(
      (best, e) => (best == null || (e.since ?? 0) > (best.since ?? 0) ? e : best), undefined);
  return { syncId: pick?.syncId, syncIdSince: pick?.since };
}

/**
 * Build the per-car sync rows for a template name from a flat list of
 * campaign rows (as returned by GET /campaigns).
 *
 * Rules (D7, FG4.2):
 * - RUNNING `vehicle:` rows come first; their VINs form the de-duplication
 *   set, so the matching `all` row entry is suppressed.
 * - `all` rows contribute carSync[vin] entries for every VIN not already
 *   covered by a RUNNING vehicle: row.
 * - A non-RUNNING (e.g. SUSPENDED) `vehicle:` row is listed, with its campaign
 *   status, only when nothing above covers its VIN (one line per assigned car,
 *   D8). Its sync label is the last one the processor wrote: it no longer
 *   evaluates that row.
 *
 * @param templateName  The campaign name to filter on.
 * @param campaigns     Flat list from GET /campaigns.
 * @param now           Current epoch ms.
 * @param tz            IANA time zone; omit for the browser's zone.
 */
export function perCarSyncRows(
  templateName: string,
  campaigns: CampaignRowForSync[],
  now: number,
  tz?: string,
): PerCarRow[] {
  const runningVehicleRows = campaigns.filter(
    c => c.campaignName === templateName &&
         c.targetArn.startsWith('vehicle:') &&
         c.status === 'RUNNING',
  );
  const allRows = campaigns.filter(
    c => c.campaignName === templateName && c.targetArn === 'all',
  );

  // VINs already covered by a RUNNING vehicle: row
  const vinSet = new Set(runningVehicleRows.map(r => r.targetArn.replace(/^vehicle:/, '')));

  const rows: PerCarRow[] = [];
  const covered = new Set(vinSet);  // VINs already listed

  // 1. RUNNING vehicle: rows
  for (const r of runningVehicleRows) {
    const lbl = campaignSyncLabel(
      { syncStatus: r.syncStatus, carSyncSince: r.carSyncSince, carSyncId: r.carSyncId,
        syncReason: r.syncReason, lastCheckinAt: r.lastCheckinAt },
      { syncId: r.syncId, syncIdSince: r.syncIdSince,
        signalsToCollect: r.signalsToCollect, undecodableSignals: r.undecodableSignals },
      now, tz,
    );
    rows.push({
      vin: r.targetArn.replace(/^vehicle:/, ''),
      campaignStatus: r.status,
      syncText: lbl.text,
      syncType: lbl.type,
      hash: shortHash(r.syncId),
      detail: lbl.detail,
    });
  }

  // 2. `all` rows: carSync entries for VINs not covered by RUNNING vehicle: rows
  for (const r of allRows) {
    for (const [vin, entry] of Object.entries(r.carSync ?? {})) {
      if (vinSet.has(vin)) continue;
      // The all row keeps undecodableSignals per car inside carSync[vin] (D7); its scheme IDs are per base.
      const cur = allRowSyncIdFor(r, entry.carSyncId);
      const lbl = campaignSyncLabel(
        { syncStatus: entry.syncStatus, carSyncSince: entry.carSyncSince,
          carSyncId: entry.carSyncId, syncReason: entry.syncReason,
          lastCheckinAt: entry.lastCheckinAt },
        { syncId: cur.syncId, syncIdSince: cur.syncIdSince,
          signalsToCollect: r.signalsToCollect, undecodableSignals: entry.undecodableSignals },
        now, tz,
      );
      rows.push({
        vin,
        campaignStatus: r.status,
        syncText: lbl.text,
        syncType: lbl.type,
        hash: shortHash(cur.syncId),
        detail: lbl.detail,
      });
      covered.add(vin);
    }
  }

  // 3. Non-RUNNING vehicle: rows (e.g. SUSPENDED) for cars nothing above covers: still one line per assigned car
  //    (D8), with its campaign status, so a suspended assignment doesn't vanish (review G4 c2).
  for (const r of campaigns) {
    if (r.campaignName !== templateName || !r.targetArn.startsWith('vehicle:') || r.status === 'RUNNING') continue;
    const vin = r.targetArn.replace(/^vehicle:/, '');
    if (covered.has(vin)) continue;
    const lbl = campaignSyncLabel(
      { syncStatus: r.syncStatus, carSyncSince: r.carSyncSince, carSyncId: r.carSyncId,
        syncReason: r.syncReason, lastCheckinAt: r.lastCheckinAt },
      { syncId: r.syncId, syncIdSince: r.syncIdSince,
        signalsToCollect: r.signalsToCollect, undecodableSignals: r.undecodableSignals },
      now, tz,
    );
    rows.push({
      vin,
      campaignStatus: r.status,
      syncText: lbl.text,
      syncType: lbl.type,
      hash: shortHash(r.syncId),
      detail: lbl.detail,
    });
    covered.add(vin);
  }

  return rows;
}
