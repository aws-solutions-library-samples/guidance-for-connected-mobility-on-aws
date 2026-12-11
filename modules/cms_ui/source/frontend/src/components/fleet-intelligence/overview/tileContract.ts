// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The one contract every Fleet Intelligence overview tile reads through.
// Spec: .kiro/specs/2026-10-01-fi-overview-dashboard/spec.md § Decision 2.
//
// A tile source is an async function. It returns either data with the source's
// own timestamp (`as_of`), or "unavailable" with a short reason. Loading is the
// page's state while the promise is pending. Phase 2 wires a tile by replacing
// its entry in OVERVIEW_SOURCES (overviewSources.ts); the tiles don't change.

import type { FleetListEntry } from "../../fleet-filter/FleetFilter";

/**
 * AVX confidence label (Tier 2 artifact contract § confidence).
 * The raw API value — never invent a percentage from it.
 */
export type ConfidenceLabel = "low" | "medium" | "high";

/** Fields every agent-produced item carries (Tier 2 artifact contract, agentic-tiers.md). */
export interface AgentArtifact {
  /** When the agent produced this item (ISO 8601). */
  computed_at: string;
  /**
   * AVX confidence label (low, medium or high). Optional: activity-feed entries
   * and any consumer that does not carry the field may omit it.
   */
  confidence?: ConfidenceLabel;
  /** The inputs and findings behind the item. */
  evidence: string[];
  agent_version: string;
}

export type TileResult<T> =
  | { state: "data"; as_of: string; data: T }
  | { state: "unavailable"; reason: string };

export type TileState<T> = { state: "loading" } | TileResult<T>;

export interface TileContext {
  /** Undefined means every fleet the caller can see. */
  fleetId?: string;
  signal: AbortSignal;
  /**
   * The fleets the caller can see, with their types, from the top-nav fleet picker's list.
   * Only the Utilization source reads it. Undefined when that list couldn't be loaded.
   */
  fleets?: readonly FleetListEntry[];
}

export type TileSource<T> = (ctx: TileContext) => Promise<TileResult<T>>;

export const unavailable = (reason: string): TileResult<never> => ({
  state: "unavailable",
  reason,
});

/** Reason shown when a source throws or rejects. */
export const SOURCE_FAILED_REASON = "Couldn't load this source.";
/** Reason shown when a source returns data without a usable timestamp. */
export const MISSING_AS_OF_REASON = "The source returned no timestamp, so its numbers can't be shown.";

/**
 * An ISO 8601 date-time with a time and an explicit offset, e.g.
 * "2026-10-01T02:00:00Z" or "2026-10-01T02:00:00.123456+00:00". A bare date or
 * offset-less time would be read in an unknown zone, and Date.parse accepts
 * strings like "1" as a year, so neither counts as a timestamp here.
 */
const ISO_DATE_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})$/;

export function isIsoTimestamp(value: unknown): value is string {
  return typeof value === "string" && ISO_DATE_TIME.test(value) && !Number.isNaN(Date.parse(value));
}

/**
 * Checks a source's result before a tile renders it. A data result whose
 * `as_of` is missing or not an ISO date-time with an offset is shown as
 * unavailable: a number without its time makes stale data look live.
 */
export function normalizeResult<T>(result: unknown): TileResult<T> {
  if (!result || typeof result !== "object") return unavailable(SOURCE_FAILED_REASON);
  const r = result as Partial<{ state: string; as_of: unknown; data: unknown; reason: unknown }>;
  if (r.state === "unavailable") {
    const reason = typeof r.reason === "string" && r.reason.trim() ? r.reason : SOURCE_FAILED_REASON;
    return unavailable(reason);
  }
  if (r.state === "data") {
    if (!isIsoTimestamp(r.as_of)) {
      return unavailable(MISSING_AS_OF_REASON);
    }
    if (r.data === undefined || r.data === null) return unavailable(SOURCE_FAILED_REASON);
    return { state: "data", as_of: r.as_of, data: r.data as T };
  }
  return unavailable(SOURCE_FAILED_REASON);
}

/** Locale time formatting can emit a narrow no-break space before AM/PM; use a plain space. */
const plainSpaces = (s: string) => s.replace(/[\u202f\u00a0]/g, " ");

/** "2:45 AM" */
export function formatClockTime(iso: string): string {
  return plainSpaces(new Date(iso).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" }));
}

/**
 * "2:00 AM" for a timestamp from today, "Sep 30, 2:00 AM" for another day this
 * year, "Oct 1, 2025, 2:00 AM" for another year.
 */
export function formatWhen(iso: string, now: Date = new Date()): string {
  const t = new Date(iso);
  const time = formatClockTime(iso);
  const sameYear = t.getFullYear() === now.getFullYear();
  if (sameYear && t.getMonth() === now.getMonth() && t.getDate() === now.getDate()) return time;
  const date = plainSpaces(
    t.toLocaleDateString("en-US", sameYear ? { month: "short", day: "numeric" } : { month: "short", day: "numeric", year: "numeric" }),
  );
  return `${date}, ${time}`;
}

/**
 * "as of 2:00 AM", "as of Sep 30, 2:00 AM" or "as of Oct 1, 2025, 2:00 AM".
 * Always formatted from the source's timestamp, never from the page load time.
 */
export function formatAsOf(asOf: string, now: Date = new Date()): string {
  return `as of ${formatWhen(asOf, now)}`;
}
