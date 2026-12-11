// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tile sources that read the Fleet Intelligence API (services/fleet_intelligence/index.py
// for cost/lifecycle; CMS fi_action_queue.py for the queue and activity).
// Spec 2026-10-01-fi-overview-dashboard § Phase 2; queue/activity wiring: 2026-10-02-fi-action-queue-stage-a Group 5.
//
// - Cost: GET /cpm?groupBy=vehicle and GET /cpm/outliers.
// - Lifecycle: GET /lifecycle (the same request the Lifecycle screen makes).
// - ActionQueue: GET /actions?view=top — queueState, asOf, the summary's counts and the top items.
// - Activity: GET /actions?view=activity — the activity events, no items.
// - Cost, Utilization, Recalls, Warranty: GET /actions?feature=<f>&view=summary — the summary only, no items.
//   (Issue 2026-10-24-fi-queue-incomplete-carshare, overview-followup/brief.md D4.)
//
// Each response's `computedAt` (or `asOf`) becomes the tile's `as_of`. Bodies
// are checked field by field: a body that doesn't match reads "unavailable",
// never as zeros. Fields the API doesn't provide are null.

import { getApiEndpoint } from "../../../config/api";
import { authFetch } from "../../../utils/authFetch";
import type { FleetListEntry } from "../../fleet-filter/FleetFilter";
import { fetchQueue, QueueApiError } from "../action-queue/actionQueueApi";
import { groupToken } from "../action-queue/groupToken";
import type { ActivityEvent, QueuePriority, QueueResponse, QueueSummary, PairedBooking } from "../action-queue/actionQueueApi";
import { namesHave, deciderLabel } from "../action-queue/labels";
import { wantsGroundAndBookFor } from "../action-queue/groundBookUtils";
import { isTileApprovable, isTileGroupApprovable, isTopGroup } from "./tileApprove";
import { isIsoTimestamp, SOURCE_FAILED_REASON, unavailable, type TileContext, type TileResult } from "./tileContract";
import type { ConfidenceLabel } from "./tileContract";
import { PRIORITY_ORDER } from "./overviewTypes";
import type {
  ActionQueueCounts,
  ActionQueueData,
  ActivityFeedData,
  CostData,
  CostOutlier,
  Feature,
  FeedEntry,
  FleetUtilizationData,
  FleetUtilizationEntry,
  LifecycleTileData,
  Priority,
  QueueItem,
  RecallData,
  TileGroup,
  UtilizationData,
  WarrantyData,
} from "./overviewTypes";

const FI_BASE = "/api/v1/fleet-intelligence";

/**
 * The months of cost history `/cpm` and `/cpm/outliers` read: the Lambda's
 * `FI_WINDOW_MONTHS`, set in deployment/stacks/ui_stack.py and counted back from
 * today (adp_source.fetch_cost_rows). The API doesn't return it, so it is pinned
 * here and a test fails if ui_stack.py's value changes without this one.
 */
export const FI_COST_WINDOW_MONTHS = 12;
export const COST_PERIOD_LABEL = `Last ${FI_COST_WINDOW_MONTHS} months`;

/** Reason shown when the API refuses the caller's fleet scope (403). */
export const NOT_AUTHORIZED_REASON = "Your account can't see this fleet's data.";
/** Reason shown when a 2xx body doesn't have the expected fields. */
export const UNEXPECTED_SHAPE_REASON = "The source returned data in an unexpected shape.";

/** Backend reason codes from lifecycle_cache.py, mapped to UI sentences. */
const FI_UNAVAILABLE_SENTENCES: Record<string, string> = {
  not_computed: "Fleet intelligence data hasn't been computed yet.",
  stale: "Fleet intelligence data is out of date, so it isn't shown.",
  read_failed: "Fleet intelligence data couldn't be read.",
  unexpected_shape: "Fleet intelligence data couldn't be read.",
};

class SourceError extends Error {
  constructor(readonly reason: string) {
    super(reason);
  }
}

function url(path: string, params: Record<string, string>, fleetId: string | undefined): string {
  const qs = new URLSearchParams(params);
  // No fleetId means every fleet the caller can see; the "All my fleets"
  // sentinel never reaches here (scopeFromFleetFilter maps it to undefined).
  if (fleetId !== undefined) qs.set("fleetId", fleetId);
  const q = qs.toString();
  return `${getApiEndpoint().replace(/\/$/, "")}${FI_BASE}${path}${q ? `?${q}` : ""}`;
}

/** GET a Fleet Intelligence route; throws SourceError with a tile reason on any failure. */
async function getJson(path: string, params: Record<string, string>, ctx: TileContext): Promise<Record<string, unknown>> {
  let resp: Response;
  try {
    resp = await authFetch(url(path, params, ctx.fleetId), { signal: ctx.signal });
  } catch {
    throw new SourceError(SOURCE_FAILED_REASON);
  }
  if (resp.status === 403) throw new SourceError(NOT_AUTHORIZED_REASON);
  if (!resp.ok) throw new SourceError(SOURCE_FAILED_REASON);
  let body: unknown;
  try {
    body = await resp.json();
  } catch {
    throw new SourceError(UNEXPECTED_SHAPE_REASON);
  }
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
  return body as Record<string, unknown>;
}

const isNonNegative = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v) && v >= 0;
const isCount = (v: unknown): v is number => isNonNegative(v) && Number.isInteger(v);

/** The `computedAt` of a body, or a SourceError. */
function computedAt(body: Record<string, unknown>): string {
  if (!isIsoTimestamp(body.computedAt)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
  return body.computedAt;
}

interface CpmRow {
  group: string;
  cpm: number;
  totalCost: number;
  totalMiles: number;
}

function cpmRows(body: Record<string, unknown>): CpmRow[] {
  if (!Array.isArray(body.data)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
  return body.data.map((r: unknown) => {
    const row = r as Partial<Record<keyof CpmRow, unknown>> | null;
    if (
      !row ||
      typeof row.group !== "string" ||
      !row.group ||
      !isNonNegative(row.cpm) ||
      !isNonNegative(row.totalCost) ||
      !isNonNegative(row.totalMiles)
    ) {
      throw new SourceError(UNEXPECTED_SHAPE_REASON);
    }
    return { group: row.group, cpm: row.cpm, totalCost: row.totalCost, totalMiles: row.totalMiles };
  });
}

/**
 * The API picks the outliers: vehicles ADP has flagged as total-cost or
 * energy-cost outliers for the latest complete month. The ratio column is the
 * same-month fleet-model median ratio (`ratioCohort`), not a deviation from the
 * fleet mean. A listed vehicle can read negative or below +50% against the fleet
 * mean.
 */
function outliersFrom(body: Record<string, unknown>): CostOutlier[] {
  const mean = body.fleetMeanCpm;
  if (!isNonNegative(mean)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
  if (!Array.isArray(body.data)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
  return (body.data as unknown[]).map((r: unknown) => {
    const row = r as Partial<Record<string, unknown>> | null;
    if (
      !row ||
      typeof row.group !== "string" ||
      !row.group ||
      !isNonNegative(row.cpm)
    ) {
      throw new SourceError(UNEXPECTED_SHAPE_REASON);
    }
    const rc = row.ratioCohort;
    const ratio_cohort = typeof rc === "number" && isFinite(rc) ? rc : null;
    return {
      vin: row.group as string,
      model: null,
      fleet: null,
      cost_per_mile: row.cpm as number,
      // deviation_pct kept for backwards compat with the overview's sort, but
      // the displayed column uses ratio_cohort instead.
      deviation_pct: (mean as number) > 0 ? ((row.cpm as number) / (mean as number) - 1) * 100 : null,
      ratio_cohort,
    };
  });
}

/** The older of two ISO timestamps: a tile never claims to be fresher than its oldest input. */
const older = (a: string, b: string) => (Date.parse(b) < Date.parse(a) ? b : a);

/**
 * Count recorded cost actions from a /cost-actions response body.
 * Returns null when the body doesn't carry a readable `data` array.
 * Returns { count, capped: true } when the route applied its 200-item cap
 * (body carries `truncated: true`).
 * G6-D8: "the overview Cost tile gets … recorded actions".
 */
function costRecordedActions(body: Record<string, unknown>): { count: number; capped: boolean } | null {
  if (!Array.isArray(body.data)) return null;
  const count = (body.data as unknown[]).length;
  const capped = body.truncated === true;
  return { count, capped };
}

/**
 * Cost tile (and the Cost per mile KPI card, which reads the same state).
 * `/cpm` is required; `/cpm/outliers`, `/actions`, and `/cost-actions` failing
 * leave the tile up with those sub-fields null.
 * G6-D8: `awaiting_decision` from the action queue; `recorded_actions` from /cost-actions.
 */
export async function readCost(ctx: TileContext): Promise<TileResult<CostData>> {
  const [cpm, outl, queue, costActions] = await Promise.allSettled([
    getJson("/cpm", { groupBy: "vehicle" }, ctx),
    getJson("/cpm/outliers", {}, ctx),
    // Queue provides awaiting_decision; failure leaves it null, not unavailable. Counts only:
    // the cost feature's summary (issue 2026-10-24-fi-queue-incomplete-carshare, D4).
    getJson("/actions", { feature: "cost", view: "summary" }, ctx),
    // /cost-actions provides recorded_actions count; failure leaves it null.
    getJson("/cost-actions", {}, ctx),
  ]);
  try {
    if (cpm.status === "rejected") throw cpm.reason;
    const rows = cpmRows(cpm.value);
    let asOf = computedAt(cpm.value);
    const totalCost = rows.reduce((s, r) => s + r.totalCost, 0);
    const totalMiles = rows.reduce((s, r) => s + r.totalMiles, 0);
    // Weighted fleet figure: total cost over total miles (what cpm.group_cpm_by computes per group).
    const fleetCpm = totalMiles > 0 ? totalCost / totalMiles : null;
    let outliers: CostOutlier[] | null = null;
    if (outl.status === "fulfilled") {
      try {
        outliers = outliersFrom(outl.value);
        asOf = older(asOf, computedAt(outl.value));
      } catch {
        outliers = null;
      }
    }
    // awaiting_decision: from the queue's cost feature summary.
    let awaitingDecision: number | null = null;
    if (queue.status === "fulfilled") {
      awaitingDecision = featureAwaitingDecision(queue.value, "cost");
    }
    // recorded_actions: count from /cost-actions.
    let recordedActions: number | null = null;
    let recordedActionsCapped = false;
    if (costActions.status === "fulfilled") {
      const result = costRecordedActions(costActions.value);
      if (result !== null) {
        recordedActions = result.count;
        recordedActionsCapped = result.capped;
      }
    }
    return {
      state: "data",
      as_of: asOf,
      data: {
        cost_per_mile: fleetCpm,
        period_label: COST_PERIOD_LABEL,
        baseline_cost_per_mile: null,
        baseline_label: "",
        tco_this_month_usd: null,
        outliers,
        awaiting_decision: awaitingDecision,
        recorded_actions: recordedActions,
        recorded_actions_capped: recordedActionsCapped || undefined,
      },
    };
  } catch (e) {
    return unavailable(e instanceof SourceError ? e.reason : SOURCE_FAILED_REASON);
  }
}

/** Lifecycle tile: the fleet summary's sell counts. */
export async function readLifecycle(ctx: TileContext): Promise<TileResult<LifecycleTileData>> {
  try {
    const body = await getJson("/lifecycle", {}, ctx);
    const s = body.summary as Record<string, unknown> | null | undefined;
    if (!s || typeof s !== "object" || !isCount(s.sellRecommendedCount) || !isCount(s.sellSoonCount) || !isCount(s.totalVehicles)) {
      throw new SourceError(UNEXPECTED_SHAPE_REASON);
    }
    return {
      state: "data",
      as_of: computedAt(body),
      data: { sell_now: s.sellRecommendedCount, sell_soon: s.sellSoonCount, total_vehicles: s.totalVehicles },
    };
  } catch (e) {
    return unavailable(e instanceof SourceError ? e.reason : SOURCE_FAILED_REASON);
  }
}


// ─── Action Queue and Activity (CMS fi_action_queue.py GET /actions) ──────

/** Shown when the relevant agent has never run. */
export const AGENT_NEVER_RAN_REASON = "The agent has not run yet.";
/** Shown when the caller holds no fleets (CMS returns queueState: no_fleets). */
export const NO_FLEETS_REASON = "No fleets are assigned to your account.";
/** Shown when CMS reports the queue is unreadable or the request fails. */
export const QUEUE_UNAVAILABLE_REASON = "Couldn't load the action queue.";

/** AVX confidence label strings the API emits; anything else is omitted. */
const CONFIDENCE_LABELS: ReadonlySet<string> = new Set<ConfidenceLabel>(["low", "medium", "high"]);

function toConfidenceLabel(s: string | null | undefined): ConfidenceLabel | undefined {
  if (typeof s === "string" && CONFIDENCE_LABELS.has(s)) return s as ConfidenceLabel;
  return undefined;
}

/**
 * Map AVX severity to the overview tile's priority. AVX's Finding schema allows
 * p0, attention, soon, routine and informational (most urgent first).
 */
function severityToPriority(severity: string | null): Priority {
  switch ((severity ?? "").toLowerCase()) {
    case "p0": return "Critical";
    case "attention": return "High";
    case "soon": return "Medium";
    default: return "Low";
  }
}

/** One evidence entry as a short line: "kind: value" with objects flattened. */
function evidenceLine(e: { kind: string | null; source: string | null; value: unknown }): string {
  const fmt = (v: unknown): string => {
    if (v === null || v === undefined) return "";
    if (Array.isArray(v)) return v.map(fmt).join(", ");
    if (typeof v === "object") {
      return Object.entries(v as Record<string, unknown>)
        .map(([k, x]) => `${k}: ${typeof x === "object" && x !== null ? JSON.stringify(x) : String(x)}`)
        .join(", ");
    }
    return String(v);
  };
  const label = e.kind ?? e.source ?? "evidence";
  const value = fmt(e.value);
  return value ? `${label}: ${value}` : label;
}

/** Infer value kind from an item's feature (cost/rebalancing → savings; warranty → recovery). */
function valueKindFromFeature(feature: Feature): "savings" | "recovery" | null {
  if (feature === "cost" || feature === "rebalancing") return "savings";
  if (feature === "warranty") return "recovery";
  return null;  // recall, health
}

/** Features the overview knows. Health items are informational, so they are never pending. */
const VALID_FEATURES: ReadonlySet<string> = new Set<Feature>(["cost", "rebalancing", "recall", "warranty", "health", "fleet-health"]);

function isValidFeature(f: unknown): f is Feature {
  return typeof f === "string" && VALID_FEATURES.has(f);
}

/** Labels of the agents with no run record, other than the (informational) vehicle health agent. */
function fiAgentsNotRun(response: QueueResponse): string[] {
  return response.agents
    .filter((a) => a.state === "never_ran" && a.agentId !== "agent-2-vehicle-health")
    .map((a) => a.label);
}

const PRIORITY_OF_KEY = new Map<string, Priority>(
  (["critical", "high", "medium", "low"] as QueuePriority[]).map((k, n) => [k, PRIORITY_ORDER[n]]),
);
const isMoney = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);

/**
 * The Action Queue tile's figures from the route's `summary.byFeature[*].awaiting`, over the
 * overview's features (issue 2026-10-24-fi-queue-incomplete-carshare, D6): the same numbers
 * `countsFromItems` counts from every pending item, without the items. undefined when a
 * feature's entry has no `awaiting` (a main_api older than `view`, which sends every item, so
 * the tile counts those instead, D7). A malformed breakdown is a SourceError.
 */
export function countsFromSummary(summary: QueueSummary, agentLabels: Map<string, string>): ActionQueueCounts | undefined {
  const byFeature = (summary as unknown as Record<string, unknown> | null)?.byFeature;
  if (!byFeature || typeof byFeature !== "object" || Array.isArray(byFeature)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
  const by_priority = Object.fromEntries(
    PRIORITY_ORDER.map((p) => [p, { count: 0, value_usd: 0 }]),
  ) as ActionQueueCounts["by_priority"];
  const counts: ActionQueueCounts = { pending: 0, needs_you: 0, agents: 0, savings_usd: 0, recovery_usd: 0, by_priority, by_feature: {} };
  const agents = new Set<string>();
  for (const [feature, raw] of Object.entries(byFeature as Record<string, unknown>)) {
    if (!isValidFeature(feature)) continue;
    const entry = raw as Record<string, unknown> | null;
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
    if (entry.awaiting === undefined) return undefined;
    const a = entry.awaiting as Record<string, unknown> | null;
    const cells = a?.byPriority as Record<string, unknown> | null | undefined;
    if (!a || typeof a !== "object" || !isCount(entry.awaitingDecision) || !isCount(a.operatorRequired)
      || !isMoney(a.positiveValueUsd) || !Array.isArray(a.agentIds)
      || !cells || typeof cells !== "object" || Array.isArray(cells)) {
      throw new SourceError(UNEXPECTED_SHAPE_REASON);
    }
    let counted = 0;
    for (const [key, raw_cell] of Object.entries(cells)) {
      const p = PRIORITY_OF_KEY.get(key);
      const cell = raw_cell as Record<string, unknown> | null;
      if (!p || !cell || typeof cell !== "object" || !isCount(cell.count) || !isMoney(cell.valueUsd)) {
        throw new SourceError(UNEXPECTED_SHAPE_REASON);
      }
      by_priority[p].count += cell.count;
      by_priority[p].value_usd += cell.valueUsd;
      counted += cell.count;
    }
    // The breakdown must account for every item the feature counts as awaiting.
    if (counted !== entry.awaitingDecision) throw new SourceError(UNEXPECTED_SHAPE_REASON);
    counts.pending += entry.awaitingDecision;
    counts.by_feature![feature] = entry.awaitingDecision;
    counts.needs_you += a.operatorRequired;
    const kind = valueKindFromFeature(feature);
    if (kind === "savings") counts.savings_usd += a.positiveValueUsd;
    if (kind === "recovery") counts.recovery_usd += a.positiveValueUsd;
    for (const id of a.agentIds as unknown[]) {
      if (id !== null && typeof id !== "string") throw new SourceError(UNEXPECTED_SHAPE_REASON);
      // As the tile labels an item: the agent's label, else its id, else "".
      agents.add(agentLabels.get(id ?? "") ?? id ?? "");
    }
  }
  counts.agents = agents.size;
  return counts;
}

/**
 * When the tile can't show the response, the reason; null when it can.
 *
 * `agent_never_ran` with a valid asOf means nothing matched and some agent has not
 * run, while another has (that is where asOf comes from): the tile shows its data
 * and names the agents that have not run, as with `empty`. Only when no agent has
 * run at all (asOf null) is the tile unavailable, and then the reason names them.
 */
function queueStateToUnavailable(response: QueueResponse, unavailableReason: string): TileResult<never> | null {
  const { queueState, asOf } = response;
  if (queueState === "no_fleets") return unavailable(NO_FLEETS_REASON);
  if (queueState !== "data" && queueState !== "empty" && queueState !== "agent_never_ran") {
    return unavailable(unavailableReason);
  }
  if (!isIsoTimestamp(asOf)) {
    // A run record that couldn't be read is a read failure, not "has not run":
    // naming agents here would hide it (review Cycle 14 S1).
    if (response.agents.some((a) => a.state === "unavailable")) return unavailable(unavailableReason);
    const labels = response.agents.filter((a) => a.state === "never_ran").map((a) => a.label);
    return unavailable(labels.length ? `${namesHave(labels)} not run yet.` : AGENT_NEVER_RAN_REASON);
  }
  return null;  // caller proceeds
}

/**
 * Action Queue overview tile: the pending FI items, and the FI agents that have
 * not run. Uses fetchQueue (CMS GET /actions); asOf comes from the response.
 * data, empty and agent_never_ran with a valid asOf are shown (the tile names the
 * agents that have not run); no_fleets, unavailable, or no asOf at all make the
 * tile unavailable with an honest reason, never zero.
 */
export async function readActionQueue(ctx: TileContext): Promise<TileResult<ActionQueueData>> {
  try {
    // Counts over every pending item plus the highest-priority ones (issue
    // 2026-10-24-fi-queue-incomplete-carshare, D4/D6).
    const response = await fetchQueue({ fleetId: ctx.fleetId, view: "top", signal: ctx.signal });
    const early = queueStateToUnavailable(response, QUEUE_UNAVAILABLE_REASON);
    if (early) return early;
    // asOf is a valid ISO timestamp at this point (checked above)
    const validAsOf = response.asOf as string;

    const agentLabels = new Map(response.agents.map((a) => [a.agentId, a.label]));

    // The tile counts recommendations waiting on a decision: pending FI items only.
    // Decided, failed, expired and informational items are not "pending".
    const items: QueueItem[] = response.items
      .filter((item) => !item.informational && item.queueStatus === "pending" && isValidFeature(item.feature))
      .map((item): QueueItem => {
        const feature = item.feature as Feature;
        const estimatedValueUsd = item.recommendedAction?.estimatedValueUsd ?? null;
        // Older main_api answers carry no fleetId; then the selected fleet, if any, is the item's.
        const itemFleetId = item.fleetId ?? ctx.fleetId;
        // A row standing for a group (view=top `group`, spec 2026-11-02-fi-tile-groups D3-D4).
        const g = isTopGroup(item.group) ? item.group : undefined;
        const groupFleets = g && Array.isArray(g.fleetIds) ? g.fleetIds.filter((f) => typeof f === "string" && f) : [];
        const rowFleetId = g ? (groupFleets.length === 1 ? groupFleets[0] : groupFleets.length === 0 ? ctx.fleetId ?? null : null) : itemFleetId;
        const rowValue = g ? (typeof g.estimatedValueUsd === "number" ? g.estimatedValueUsd : null) : estimatedValueUsd;
        const rowHasPositiveValue = rowValue !== null && rowValue > 0;
        const group: TileGroup | null = g ? {
          type: g.groupType,
          token: groupToken(g.groupType, g.key),
          count: g.memberIds.length,
          vehicle_count: typeof g.vehicleCount === "number" ? g.vehicleCount : null,
          member_ids: [...g.memberIds],
          member_vins: Object.fromEntries(
            (Array.isArray(g.members) ? g.members : [])
              .filter((m) => m && typeof m.findingId === "string")
              .map((m) => [m.findingId, typeof m.vin === "string" ? m.vin : null]),
          ),
          fleet_ids: groupFleets,
          disclosures: [...g.disclosureTxt],
          ...(g.groupType === "fleet_health" && Array.isArray(g.faultCodes)
            ? { fault_codes: g.faultCodes.filter((c) => typeof c === "string" && c) }
            : {}),
          // Ground-and-book: pairings for members that pass wantsGroundAndBookFor (4.1b).
          ...(() => {
            const memberBookings: Record<string, PairedBooking> = Object.fromEntries(
              (Array.isArray(g.members) ? g.members : [])
                .filter((m) => {
                  if (!m || typeof m.findingId !== "string") return false;
                  const raw = m as Record<string, unknown>;
                  return wantsGroundAndBookFor(
                    raw.actionKind as string | null | undefined,
                    raw.pairedBooking as PairedBooking | null | undefined,
                  );
                })
                .map((m) => {
                  const raw = m as Record<string, unknown>;
                  return [m.findingId, raw.pairedBooking as PairedBooking];
                }),
            );
            return Object.keys(memberBookings).length > 0 ? { member_bookings: memberBookings } : {};
          })(),
        } : null;
        return {
          id: group ? `group:${group.token}` : item.findingId,
          priority: severityToPriority(item.severity),
          feature,
          agent: agentLabels.get(item.agentId ?? "") ?? item.agentId ?? "",
          recommendation: item.headline,
          // item.fleetId (T2.1 API field) takes priority; fall back to scope fleet.
          fleet: group && groupFleets.length > 1 ? `${groupFleets.length} fleets` : rowFleetId ?? "—",
          estimated_value_usd: rowValue,
          value_kind: rowHasPositiveValue ? valueKindFromFeature(feature) : null,
          // From CMS's pinned copy of AVX's policy table (fi_action_queue.py).
          operator_required_reason: item.operatorRequiredReason ?? null,
          computed_at: item.computedAt ?? validAsOf,
          confidence: toConfidenceLabel(item.confidence),
          evidence: item.evidence.slice(0, 10).map(evidenceLine),
          agent_version: item.agentVersion ?? "",
          vin: group ? null : item.vin ?? null,
          fleet_id: rowFleetId ?? null,  // the tile names it from the fleet picker's list
          action_kind: item.recommendedAction?.actionKind ?? null,
          disclosure: group ? null : item.disclosureTxt ?? null,
          tile_approvable: group ? isTileGroupApprovable(item) : isTileApprovable(item),
          group,
          // Ground-and-book: paired_booking only on single (non-group) grounding rows (4.1b).
          ...(!group && wantsGroundAndBookFor(item.recommendedAction?.actionKind, item.pairedBooking) && item.pairedBooking
            ? { paired_booking: item.pairedBooking as PairedBooking }
            : {}),
        };
      });

    // FI agents (the ones that produce decisions) with no run record. The vehicle
    // health agent's items are informational, so its run does not make "0 pending" true.
    const counts = countsFromSummary(response.summary, agentLabels);
    return {
      state: "data",
      as_of: validAsOf,
      data: { items, not_run: fiAgentsNotRun(response), ...(counts ? { counts } : {}) },
    };
  } catch (e) {
    if (e instanceof QueueApiError && e.status === 403) return unavailable(NOT_AUTHORIZED_REASON);
    return unavailable(QUEUE_UNAVAILABLE_REASON);
  }
}

/** Map an ActivityEvent to a FeedEntry tone. */
function activityTone(event: ActivityEvent): FeedEntry["tone"] {
  if (event.type === "recommended") return "info";
  if (event.type === "decided") {
    return event.decision === "declined" ? "warning" : "success";
  }
  // type === "status"
  const st = event.toStatus ?? "";
  if (st === "failed" || st === "expired") return "error";
  if (st === "refused" || st === "blocked") return "warning";
  if (st === "executed" || st === "approved" || st === "overridden" || st === "auto_approved") return "success";
  return "info";
}

const DECISION_WORDS: Record<string, string> = {
  approved: "Approved",
  overridden: "Approved with changes",
  auto_approved: "Approved by an auto-approval rule",
  declined: "Declined",
};

const STATUS_WORDS: Record<string, string> = {
  executed: "Carried out",
  completed: "Carried out",
  in_progress: "In progress",
  failed: "Failed",
  declined: "Did not go through",
};

/** Build a human-readable message for an ActivityEvent. */
export function activityMessage(event: ActivityEvent): string {
  if (event.type === "recommended") return event.headline;
  if (event.type === "decided") return DECISION_WORDS[event.decision ?? ""] ?? "Decided";
  // type === "status": the § 10a reason when there is one, else the transition.
  const word = STATUS_WORDS[event.toStatus ?? ""] ?? "Status changed";
  return event.failureReason ? `${word}: ${event.failureReason}` : word;
}

/** Who an event is from: the agent for a recommendation, the decider or AVX otherwise. */
export function activityAgent(event: ActivityEvent, agentLabels: Map<string, string>): string {
  if (event.type === "recommended") return agentLabels.get(event.agentId ?? "") ?? event.agentId ?? "Agent";
  if (event.type === "decided") {
    return deciderLabel(event.decidedByKind);
  }
  return "AVX";
}

/** Unique id for an activity event within the response's list.
 *
 * T4.5: A "decided" (approved) and a "status" (carried out) event for the SAME
 * action share the same `actionId`. Using actionId alone as the key produces
 * duplicate React keys. Compose from `findingId + decision/toStatus` instead so
 * that every event in the activity feed gets a distinct key:
 *   recommended  → findingId                       (e.g. "AVX-FIND-TEST-001")
 *   decided      → findingId + "-" + decision      (e.g. "AVX-FIND-TEST-001-approved")
 *   status       → findingId + "-" + toStatus      (e.g. "AVX-FIND-TEST-001-executed")
 */
export function activityId(event: ActivityEvent): string {
  if (event.type === "recommended") return event.findingId;
  if (event.type === "decided") return `${event.findingId}-${event.decision ?? "decided"}`;
  // type === "status": use toStatus to distinguish sequential transitions
  // (e.g. approved → executed; approved → failed all share the same actionId).
  return `${event.findingId}-${event.toStatus ?? event.type}`;
}

/**
 * Agent activity feed tile: maps the activity events from GET /actions into
 * FeedEntry values, from its own `view=activity` request (no items).
 * Events with features outside the overview's Feature set are excluded.
 */
export async function readActivity(ctx: TileContext): Promise<TileResult<ActivityFeedData>> {
  try {
    // The feed only: no items (issue 2026-10-24-fi-queue-incomplete-carshare, D4).
    // limit=10: the tile is a short preview; the full screen uses limit=50 directly.
    // spec 2026-10-29-fi-agent-activity-paging D3.
    const response = await fetchQueue({ fleetId: ctx.fleetId, view: "activity", limit: 10, signal: ctx.signal });
    const early = queueStateToUnavailable(response, QUEUE_UNAVAILABLE_REASON);
    if (early) return early;
    const validAsOf = response.asOf as string;

    const agentLabels = new Map(response.agents.map((a) => [a.agentId, a.label]));

    const entries: FeedEntry[] = response.activity
      .filter((event) => isValidFeature(event.feature))
      .map((event): FeedEntry => {
        const feature = event.feature as Feature;
        const agent = activityAgent(event, agentLabels);
        return {
          id: activityId(event),
          agent,
          feature,
          message: activityMessage(event),
          tone: activityTone(event),
          computed_at: event.at,
          evidence: [],
          agent_version: event.type === "recommended" ? event.agentVersion ?? "" : "",
        };
      });

    return { state: "data", as_of: validAsOf, data: { entries, total: response.activityTotal } };
  } catch (e) {
    if (e instanceof QueueApiError && e.status === 403) return unavailable(NOT_AUTHORIZED_REASON);
    return unavailable(QUEUE_UNAVAILABLE_REASON);
  }
}


/**
 * Reads the Fleet Intelligence utilization and gaps routes to build the overview's
 * Utilization tile (spec 2026-10-06-fi-rebalancing-stage-e D14).
 *
 * Per fleet: GET /utilization?days=7 (summary) and GET /gaps?horizon=7 (summary counts) are
 * required; GET /utilization?days=1 (daily_utilization_pct) and GET /actions
 * (awaiting_decision for the rebalancing feature) are optional. All four need a fleetId.
 *
 * Which fleets (issues/2026-10-21-fi-util-tile-all-fleets/): utilization is on-rent hours
 * over available hours, for rental and car-share fleets only (stage E D4, U5). The fleet
 * picker's list (`ctx.fleets`) gives each fleet's type, so:
 * - "All my fleets" asks about each rental fleet in the list, by id, and names it; with none,
 *   the tile says what the figure applies to. It never asks the user to pick a fleet.
 * - A selected fleet the list says isn't a rental fleet is never requested.
 * - A selected fleet the list doesn't know (or no list) is asked about; a depot answer
 *   (`depot_message`) reads the same plain sentence.
 * Unavailable is never shown as 0 (spec D14: "unavailable never 0").
 */

/** Target utilization percentage — hardcoded per spec D14. */
export const UTILIZATION_TARGET_PCT = 85;

/** What the tile says for a fleet, or a view, with no rental, car-share or depot fleet in it. */
export const UTILIZATION_APPLIES_TO =
  "Fleet utilization applies to rental, car-share and depot fleets.";
/** "All my fleets" when the fleet picker's list couldn't be loaded. */
export const FLEET_LIST_UNAVAILABLE_REASON = "Couldn't load your fleets, so fleet utilization can't be shown.";

/**
 * Fleet types whose utilization the FI API computes. The two sets that the frontend
 * must equal are defined on the backend at:
 *   rebalance_source.REBALANCE_FLEET_TYPES = {"rental"}
 *   rebalance_source.DEPOT_FLEET_TYPES = {"delivery", "field", "public"}
 * Combined, they are the types this tile asks about (G9-D5).
 * The staging demo fleets:
 *   rental → "Rental / car share" (fleetType: rental)
 *   depot  → "Last-mile delivery" (delivery), "Field service" (field), "City / public sector" (public)
 */
const UTILIZATION_FLEET_TYPES: ReadonlySet<string> = new Set([
  "rental",
  "delivery",
  "field",
  "public",
]);

/**
 * S-c3-2: The rental subset of UTILIZATION_FLEET_TYPES — used to classify entries as rental
 * for the awaiting_decision sum. Exported so the parity test can pin it to the backend's
 * REBALANCE_FLEET_TYPES; adding a future type here but not to the backend silently drops it.
 */
export const RENTAL_FLEET_TYPES: ReadonlySet<string> = new Set([
  "rental",
]);

export const isUtilizationFleet = (f: FleetListEntry): boolean =>
  typeof f.fleetType === "string" && UTILIZATION_FLEET_TYPES.has(f.fleetType.trim().toLowerCase());

export async function readUtilization(ctx: TileContext): Promise<TileResult<UtilizationData>> {
  if (ctx.fleetId !== undefined) {
    const known = ctx.fleets?.find((f) => f.id === ctx.fleetId);
    // A fleet the list says isn't a rental fleet: say so, and don't ask the routes.
    if (known && !isUtilizationFleet(known)) return unavailable(UTILIZATION_APPLIES_TO);
    return readFleetUtilization({ ...ctx, fleetId: ctx.fleetId });
  }

  // "All my fleets": the routes need a fleetId, so ask about each rental fleet by id.
  if (ctx.fleets === undefined) return unavailable(FLEET_LIST_UNAVAILABLE_REASON);
  const fleets = ctx.fleets.filter(isUtilizationFleet);
  if (fleets.length === 0) return unavailable(UTILIZATION_APPLIES_TO);

  const results = await Promise.all(fleets.map((f) => readFleetUtilization({ ...ctx, fleetId: f.id })));
  if (fleets.length === 1) {
    const r = results[0];
    return r.state === "data"
      ? { ...r, data: { ...r.data, fleet_name: fleets[0].name } }
      : unavailable(`${fleets[0].name}: ${r.reason}`);
  }

  const entries: FleetUtilizationEntry[] = fleets.map((f, i) => {
    const r = results[i];
    return r.state === "data"
      ? { fleet_id: f.id, fleet_name: f.name, state: "data", as_of: r.as_of, data: r.data }
      : { fleet_id: f.id, fleet_name: f.name, state: "unavailable", reason: r.reason };
  });
  const shown = entries.filter((e): e is Extract<FleetUtilizationEntry, { state: "data" }> => e.state === "data");
  if (shown.length === 0) {
    return unavailable(entries.map((e) => `${e.fleet_name}: ${e.state === "unavailable" ? e.reason : ""}`).join(" "));
  }
  // G9-D8: sum awaiting_decision over rental-basis entries only.
  // W-c2-2: classify by the fleet list's fleetType (not the answer's basis field) so that
  // an unavailable depot entry (state !== "data", no basis) is never mistaken for a rental.
  // S-c3-2: use the exported RENTAL_FLEET_TYPES set (not a raw === "rental" literal) so the
  // parity test can pin it to the backend's REBALANCE_FLEET_TYPES.
  const rentalEntries = entries.filter(
    (_, i) =>
      typeof fleets[i]?.fleetType === "string" &&
      RENTAL_FLEET_TYPES.has(fleets[i].fleetType!.trim().toLowerCase()),
  );
  const counts = rentalEntries.map((e) => (e.state === "data" ? e.data.awaiting_decision : null));
  const awaitingDecision =
    rentalEntries.length === 0 || !counts.every((n): n is number => n !== null)
      ? null
      : counts.reduce((s, n) => s + n, 0);
  return {
    state: "data",
    as_of: shown.map((e) => e.as_of).reduce(older),
    data: {
      by_fleet: entries,
      target_pct: UTILIZATION_TARGET_PCT,
      awaiting_decision: awaitingDecision,
      // W-c2-2: tells the UI whether the list has any rental fleet so InQueue can
      // say "Not applicable" (depot-only list) instead of "Unavailable" (failure).
      has_rental: rentalEntries.length > 0,
    },
  };
}

/** One fleet's figures from the four per-fleet routes. */
async function readFleetUtilization(ctx: TileContext & { fleetId: string }): Promise<TileResult<FleetUtilizationData>> {
  function unavailableReason(b: Record<string, unknown>): string {
    // The route's depot_message is now the right sentence from the API (G9-D4).
    // For the overview tile, any depot_message reads UTILIZATION_APPLIES_TO:
    // a neither-kind fleet sends its sentence; a depot fleet returns data (basis:"trips"),
    // not unavailable, so depot_message only appears for "neither" fleets.
    if (typeof b.depot_message === "string" && b.depot_message) return UTILIZATION_APPLIES_TO;
    if (typeof b.reason === "string" && b.reason) {
      return FI_UNAVAILABLE_SENTENCES[b.reason] ?? b.reason;
    }
    return UNEXPECTED_SHAPE_REASON;
  }

  // Phase 1: fetch /utilization days=7 to detect fleet kind (G9-D5).
  let b7: Record<string, unknown>;
  try {
    b7 = await getJson("/utilization", { days: "7" }, ctx);
  } catch (e) {
    return unavailable(e instanceof SourceError ? e.reason : SOURCE_FAILED_REASON);
  }

  try {
    if (b7.unavailable === true) throw new SourceError(unavailableReason(b7));
    if (!isIsoTimestamp(b7.computedAt)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
    const s7 = b7.summary;
    if (!s7 || typeof s7 !== "object" || Array.isArray(s7)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
    const sum7 = s7 as Record<string, unknown>;
    const utilizationPct = typeof sum7.utilizationPct === "number" && Number.isFinite(sum7.utilizationPct)
      ? (sum7.utilizationPct as number)
      : null;
    if (utilizationPct === null) throw new SourceError(UNEXPECTED_SHAPE_REASON);
    let asOf = b7.computedAt as string;

    const isDepotFleet = b7.basis === "trips";

    if (isDepotFleet) {
      // Depot fleet: trip-based utilization; gaps and queue do not apply (G9-D5).
      // /utilization days=1 is optional for the sparkline.
      const util1Res = await Promise.allSettled([
        getJson("/utilization", { days: "1" }, ctx),
      ]);
      let dailyUtilizationPct: FleetUtilizationData["daily_utilization_pct"];
      if (util1Res[0].status === "fulfilled") {
        const b1 = util1Res[0].value;
        if (b1.unavailable !== true && isIsoTimestamp(b1.computedAt)) {
          const s1 = b1.summary;
          if (s1 && typeof s1 === "object" && !Array.isArray(s1)) {
            const sum1 = s1 as Record<string, unknown>;
            const pct1 = typeof sum1.utilizationPct === "number" && Number.isFinite(sum1.utilizationPct)
              ? (sum1.utilizationPct as number) : null;
            const day1 = typeof sum1.lastDay === "string" && sum1.lastDay ? sum1.lastDay : null;
            if (pct1 !== null && day1 !== null) {
              dailyUtilizationPct = [{ date: day1, utilization_pct: pct1 }];
            }
          }
        }
      }
      return {
        state: "data",
        as_of: asOf,
        data: {
          utilization_pct: utilizationPct,
          target_pct: UTILIZATION_TARGET_PCT,
          // Gaps analysis does not apply to depot fleets — shown as N/A (null), never 0 (G9-D5).
          locations_too_many: null,
          locations_too_few: null,
          demand_gap_vehicles_7d: null,
          awaiting_decision: null,
          basis: "trips",
          ...(dailyUtilizationPct !== undefined ? { daily_utilization_pct: dailyUtilizationPct } : {}),
        },
      };
    }

    // Rental fleet: fetch gaps, util days=1, and queue in parallel.
    const [util1Res, gapsRes, queueRes] = await Promise.allSettled([
      getJson("/utilization", { days: "1" }, ctx),
      getJson("/gaps", { horizon: "7" }, ctx),
      getJson("/actions", { feature: "rebalancing", view: "summary" }, ctx),
    ]);

    // /gaps horizon=7 is required for the location counts
    if (gapsRes.status === "rejected") throw gapsRes.reason;
    const bg = gapsRes.value;
    if (bg.unavailable === true) throw new SourceError(unavailableReason(bg));
    if (!isIsoTimestamp(bg.computedAt)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
    const sg = bg.summary;
    if (!sg || typeof sg !== "object" || Array.isArray(sg)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
    const sumg = sg as Record<string, unknown>;
    const locationsTooMany = isCount(sumg.surplusLocations) ? (sumg.surplusLocations as number) : null;
    const locationsTooFew = isCount(sumg.deficitLocations) ? (sumg.deficitLocations as number) : null;
    const demandGapVehicles7d = isCount(sumg.vehiclesShort) ? (sumg.vehiclesShort as number) : null;
    if (locationsTooMany === null || locationsTooFew === null || demandGapVehicles7d === null) {
      throw new SourceError(UNEXPECTED_SHAPE_REASON);
    }
    asOf = older(asOf, bg.computedAt as string);

    // /actions for awaiting_decision (optional; null on failure, never 0)
    let awaitingDecision: number | null = null;
    if (queueRes.status === "fulfilled") {
      const n = featureAwaitingDecision(queueRes.value, "rebalancing");
      if (n !== null) awaitingDecision = n;
    }

    // /utilization days=1 for daily_utilization_pct (optional; omitted when unavailable)
    let dailyUtilizationPct: FleetUtilizationData["daily_utilization_pct"];
    if (util1Res.status === "fulfilled") {
      const b1 = util1Res.value;
      if (b1.unavailable !== true && isIsoTimestamp(b1.computedAt)) {
        const s1 = b1.summary;
        if (s1 && typeof s1 === "object" && !Array.isArray(s1)) {
          const sum1 = s1 as Record<string, unknown>;
          const pct1 = typeof sum1.utilizationPct === "number" && Number.isFinite(sum1.utilizationPct)
            ? (sum1.utilizationPct as number)
            : null;
          const day1 = typeof sum1.lastDay === "string" && sum1.lastDay ? sum1.lastDay : null;
          if (pct1 !== null && day1 !== null) {
            dailyUtilizationPct = [{ date: day1, utilization_pct: pct1 }];
          }
        }
      }
    }

    return {
      state: "data",
      as_of: asOf,
      data: {
        utilization_pct: utilizationPct,
        target_pct: UTILIZATION_TARGET_PCT,
        locations_too_many: locationsTooMany,
        locations_too_few: locationsTooFew,
        demand_gap_vehicles_7d: demandGapVehicles7d,
        awaiting_decision: awaitingDecision,
        ...(dailyUtilizationPct !== undefined ? { daily_utilization_pct: dailyUtilizationPct } : {}),
      },
    };
  } catch (e) {
    return unavailable(e instanceof SourceError ? e.reason : SOURCE_FAILED_REASON);
  }
}



/**
 * Whether a queue answer's counts can be read. `agent_never_ran` is the route's state for a
 * complete read in which nothing matched, so its counts are real zeros: with a feature filter,
 * a feature whose agent has no run record answers it whenever none of its items exist
 * (issue 2026-10-24-fi-queue-incomplete-carshare, D5). `unavailable` and `no_fleets` are not.
 */
export function countableQueueState(qs: unknown): boolean {
  return qs === "data" || qs === "empty" || qs === "agent_never_ran";
}

/**
 * Extract the count of items awaiting a decision for a given feature from the
 * queue response body.
 * Returns 0 when the feature key is absent (agent ran, nothing pending).
 */
function featureAwaitingDecision(body: Record<string, unknown>, feature: string): number | null {
  if (!countableQueueState(body.queueState)) return null;
  const summary = body.summary;
  if (!summary || typeof summary !== "object" || Array.isArray(summary)) return null;
  const s = summary as Record<string, unknown>;
  const byFeature = s.byFeature;
  if (!byFeature || typeof byFeature !== "object" || Array.isArray(byFeature)) return null;
  const bf = byFeature as Record<string, unknown>;
  if (!(feature in bf)) return 0;
  const feat = bf[feature];
  if (!feat || typeof feat !== "object" || Array.isArray(feat)) return null;
  const f = feat as Record<string, unknown>;
  const n = f.awaitingDecision;
  return typeof n === "number" && Number.isInteger(n) && n >= 0 ? n : null;
}

/**
 * Sum estimatedValueUsd for pending warranty items in the raw queue body.
 * Returns null when any pending warranty item has a null estimatedValueUsd
 * (we cannot claim a dollar figure if any contribution is unknown).
 * From the warranty summary's `awaiting` breakdown when the route sends one (the tile asks
 * for no items), else from the items (a main_api older than `view`; issue
 * 2026-10-24-fi-queue-incomplete-carshare, D7).
 */
function warrantyRecoverableUsd(body: Record<string, unknown>): number | null {
  if (!countableQueueState(body.queueState)) return null;
  const summary = body.summary as Record<string, unknown> | null | undefined;
  const byFeature = summary?.byFeature as Record<string, unknown> | null | undefined;
  if (!byFeature || typeof byFeature !== "object" || Array.isArray(byFeature)) return null;
  if (!("warranty" in byFeature)) return 0;
  const w = byFeature.warranty as Record<string, unknown> | null;
  if (!w || typeof w !== "object" || Array.isArray(w)) return null;
  if (w.awaiting !== undefined) {
    const a = w.awaiting as Record<string, unknown> | null;
    const cells = a?.byPriority as Record<string, unknown> | null | undefined;
    if (!a || typeof a !== "object" || !isCount(a.unvalued) || !isCount(w.informational)
      || !cells || typeof cells !== "object" || Array.isArray(cells)) return null;
    // An informational pending item carries no value either: today's rule makes the sum unknown.
    if (a.unvalued > 0 || w.informational > 0) return null;
    let total = 0;
    for (const raw of Object.values(cells)) {
      const cell = raw as Record<string, unknown> | null;
      if (!cell || typeof cell !== "object" || !isMoney(cell.valueUsd)) return null;
      total += cell.valueUsd;
    }
    return total;
  }
  if (!Array.isArray(body.items)) return null;
  let total = 0;
  for (const raw of body.items as unknown[]) {
    const item = raw as Record<string, unknown> | null;
    if (!item) continue;
    if (item.feature !== "warranty" || item.queueStatus !== "pending") continue;
    const act = item.recommendedAction as Record<string, unknown> | null;
    const val = act?.estimatedValueUsd;
    if (val === null || val === undefined) return null;
    if (typeof val !== "number") return null;
    total += val;
  }
  return total;
}

/**
 * Recalls tile: fleet recall summary from GET /recalls + awaiting_decision
 * from GET /actions. The /recalls route is required; an /actions failure leaves
 * awaiting_decision null, not unavailable.
 */
export async function readRecalls(ctx: TileContext): Promise<TileResult<RecallData>> {
  const [recallsResp, queueResp] = await Promise.allSettled([
    getJson("/recalls", {}, ctx),
    getJson("/actions", { feature: "recall", view: "summary" }, ctx),
  ]);
  try {
    if (recallsResp.status === "rejected") throw recallsResp.reason;
    const body = recallsResp.value;
    if (body.available === false) throw new SourceError(SOURCE_FAILED_REASON);
    if (!isIsoTimestamp(body.computed_at)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
    if (!Array.isArray(body.campaigns)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
    if (!isCount(body.grounded_vehicles)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
    const campaigns = body.campaigns as Record<string, unknown>[];
    let totalConfirmed = 0, totalPopulation = 0, totalRemedied = 0;
    for (const c of campaigns) {
      if (!isCount(c.confirmed) || !isCount(c.population) || !isCount(c.remedied)) {
        throw new SourceError(UNEXPECTED_SHAPE_REASON);
      }
      totalConfirmed += c.confirmed as number;
      totalPopulation += c.population as number;
      totalRemedied += c.remedied as number;
    }
    const totalOpen = totalConfirmed + totalPopulation;
    const completionPct = (totalRemedied + totalOpen) > 0
      ? Math.round(totalRemedied / (totalRemedied + totalOpen) * 100)
      : 0;
    const awaitingDecision = queueResp.status === "fulfilled"
      ? featureAwaitingDecision(queueResp.value, "recall")
      : null;
    return {
      state: "data",
      as_of: body.computed_at as string,
      data: {
        open_recalls: campaigns.filter((c) => (c.confirmed as number) > 0 || (c.population as number) > 0).length,
        confirmed: totalConfirmed,
        population: totalPopulation,
        remedied_vehicles: totalRemedied,
        completion_pct: completionPct,
        grounded_vehicles: body.grounded_vehicles as number,
        awaiting_decision: awaitingDecision,
      },
    };
  } catch (e) {
    return unavailable(e instanceof SourceError ? e.reason : SOURCE_FAILED_REASON);
  }
}

// ─── Warranty tile (GET /warranty/summary + GET /actions) ─────────────────────

/**
 * Warranty tile: recovery summary from GET /warranty/summary + awaiting_decision
 * and recoverable_usd from GET /actions. /warranty/summary is required; an /actions
 * failure leaves awaiting_decision and recoverable_usd null.
 */
export async function readWarranty(ctx: TileContext): Promise<TileResult<WarrantyData>> {
  const [summaryResp, queueResp] = await Promise.allSettled([
    getJson("/warranty/summary", {}, ctx),
    getJson("/actions", { feature: "warranty", view: "summary" }, ctx),
  ]);
  try {
    if (summaryResp.status === "rejected") throw summaryResp.reason;
    const body = summaryResp.value;
    if (body.available === false) throw new SourceError(SOURCE_FAILED_REASON);
    if (!isIsoTimestamp(body.computed_at)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
    if (!isNonNegative(body.recovered_ytd_usd)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
    if (!isCount(body.coverage_expiring_30d_vehicles)) throw new SourceError(UNEXPECTED_SHAPE_REASON);
    // recovered_by_month is optional; validate shape when present.
    let recoveredByMonth: { month: string; usd: number }[] | undefined;
    if (Array.isArray(body.recovered_by_month)) {
      recoveredByMonth = (body.recovered_by_month as unknown[]).map((m) => {
        const row = m as Record<string, unknown>;
        if (typeof row.month !== "string" || !isNonNegative(row.usd)) {
          throw new SourceError(UNEXPECTED_SHAPE_REASON);
        }
        return { month: row.month, usd: row.usd as number };
      });
    }
    const awaitingDecision = queueResp.status === "fulfilled"
      ? featureAwaitingDecision(queueResp.value, "warranty")
      : null;
    const recoverableUsd = queueResp.status === "fulfilled"
      ? warrantyRecoverableUsd(queueResp.value)
      : null;
    return {
      state: "data",
      as_of: body.computed_at as string,
      data: {
        recoverable_usd: recoverableUsd,
        recovered_ytd_usd: body.recovered_ytd_usd as number,
        coverage_expiring_30d_vehicles: body.coverage_expiring_30d_vehicles as number,
        awaiting_decision: awaitingDecision,
        recovered_by_month: recoveredByMonth,
      },
    };
  } catch (e) {
    return unavailable(e instanceof SourceError ? e.reason : SOURCE_FAILED_REASON);
  }
}
