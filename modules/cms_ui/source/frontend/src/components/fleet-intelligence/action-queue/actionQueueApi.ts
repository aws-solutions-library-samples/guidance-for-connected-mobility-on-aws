// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Client for CMS's FI Action Queue routes (main_api `fi_action_queue.py`; route
// reference: modules/cms_ui/source/handlers/main_api/docs/fi-action-queue-api.md).
// AVX spec 2026-10-02-fi-action-queue-stage-a, Group 5.
//
// The browser calls CMS only, never AVX (decision R4). Every response is shape-
// checked: a body that doesn't match reads as "unavailable", never as an empty
// queue (PRD Must Have 6).

import { getApiEndpoint } from "../../../config/api";
import { authFetch } from "../../../utils/authFetch";

export type QueueFeature = "cost" | "recall" | "warranty" | "rebalancing" | "health" | "fleet-health";

export type QueueStatus =
  | "pending" | "expired" | "rejected" | "blocked" | "refused" | "failed" | "executed"
  | "stalled" | "approved" | "overridden" | "auto_approved" | "cancelled" | "unknown";

export type QueueState = "data" | "empty" | "agent_never_ran" | "no_fleets" | "unavailable";

/** Which lists a queue answer carries (API doc § view). Counts are complete in every view. */
export type QueueView = "full" | "summary" | "activity" | "top";

/** The overview's priorities, as the route keys `awaiting.byPriority`. */
export type QueuePriority = "critical" | "high" | "medium" | "low";

/** A feature's items awaiting a decision, broken down (route `_summary`, API doc). */
export interface AwaitingBreakdown {
  byPriority: Partial<Record<QueuePriority, { count: number; valueUsd: number }>>;
  operatorRequired: number;
  positiveValueUsd: number;
  unvalued: number;
  agentIds: (string | null)[];
}

export interface QueueEvidence {
  kind: string | null;
  source: string | null;
  value: unknown;
  computedAt: string | null;
  provenance: string | null;
  vin: string | null;
}

export interface RecommendedAction {
  actionKind: string;
  targetSystem: string | null;
  parameters: Record<string, unknown>;
  estimatedValueUsd: number | null;
  estimatedValueBasis: string | null;
}

export interface AuditEntry {
  at: string | null;
  fromStatus: string | null;
  toStatus: string | null;
  failureKind: string | null;
  failureReason: string | null;
  errorStatus: number | null;
  guardrail: string | null;
  /** The target's own refusal words (AVX contract v2.8 § 10b), already re-checked by
   * main_api; untrusted text from another system, so render it as text. */
  targetReason?: string | null;
}

export interface QueueDecision {
  actionId: string | null;
  findingId: string | null;
  actionKind: string | null;
  targetSystem: string | null;
  status: string | null;
  decision: "approved" | "overridden" | "auto_approved" | "declined" | null;
  decidedByKind: "operator" | "user" | "rule" | "simulated_fleet_operator" | null;
  decidedByYou: boolean;
  /** Resolved display name for operator/user deciders (G7). Null when unavailable. */
  decidedByName: string | null;
  createdAt: string | null;
  updatedAt: string | null;
  targetRef: string | null;
  parameters?: Record<string, unknown>;
  auditTrail: AuditEntry[];
}

export interface QueueItem {
  findingId: string;
  agentId: string | null;
  findingKind: string | null;
  feature: QueueFeature | "other";
  severity: string | null;
  confidence: string | null;
  headline: string;
  detail: string | null;
  computedAt: string | null;
  expiresAt: string | null;
  /** Tier 2 artifact field (overview PRD Must Have 5). */
  agentVersion: string | null;
  vin: string | null;
  /** The fleet whose Findings partition holds the item (main_api since 2026-10-30); absent from older answers. */
  fleetId?: string | null;
  location: { locationId: string } | { fromLocationId: string; toLocationId: string } | null;
  recommendedAction: RecommendedAction | null;
  informational: boolean;
  /** Whether an auto-approval rule could ever decide this item (CMS's pinned policy copy). */
  autoApprovable: boolean;
  /** Why a fleet operator must decide it, or null. */
  operatorRequiredReason: string | null;
  disclosureTxt: string | null;
  evidence: QueueEvidence[];
  evidenceTotal: number;
  queueStatus: QueueStatus;
  statusReason: string | null;
  errorStatus: number | null;
  decision: QueueDecision | null;
  /** Ground-and-book: paired booking for this pending fleet-health grounding (spec D2, view=page only). */
  pairedBooking?: PairedBooking | null;
  /** view=top only: present on a row that stands for a group (spec 2026-11-02-fi-tile-groups D3). */
  group?: TopQueueGroup;
}

/**
 * The group a view=top row stands for: the same groups view=page sends (`QueueGroup`), one
 * row each, the row itself being the group's first member in tile order.
 */
export interface TopQueueGroup {
  groupType: QueueGroup["groupType"];
  /** The page group's key; for a recall group `campaignId\0dealerId`. */
  key: string;
  count: number;
  /** Recall: distinct VINs; fleet health: members; move pairs: null. */
  vehicleCount: number | null;
  memberIds: string[];
  /**
   * Each member's VIN (and optionally actionKind + pairedBooking for fleet-health grounding
   * members), in memberIds order (spec 2026-11-02-fi-ground-book-return 4.1b).
   */
  members: {
    findingId: string;
    vin: string | null;
    /** Present when the member carries a pairedBooking (ground-and-book). */
    actionKind?: string | null;
    /** Present on pending ground_vehicle members (spec D2). */
    pairedBooking?: PairedBooking | null;
  }[];
  fleetIds: string[];
  actionKind: string | null;
  dealerIds: (string | null)[];
  /** Fleet health only: the fault codes every member names (sorted; [] when none). */
  faultCodes?: string[];
  /** The page group's distinct disclosure texts, verbatim. */
  disclosureTxt: string[];
  estimatedValueUsd: number | null;
}

export interface AgentComponentRun {
  component: string;
  cadence: "daily" | "frequent" | "event";
  state: "ran" | "never_ran" | "unavailable";
  status: "completed" | "aborted" | null;
  startedAt: string | null;
  finishedAt: string | null;
  stale: boolean;
}

export interface AgentRun {
  agentId: string;
  label: string;
  state: "ran" | "never_ran" | "unavailable";
  lastRanAt: string | null;
  stale: boolean;
  components: AgentComponentRun[];
}

export type ActivityEvent =
  | { type: "recommended"; at: string; findingId: string; feature: string; agentId: string | null;
      agentVersion: string | null; headline: string }
  | { type: "decided"; at: string; findingId: string; actionId: string | null; feature: string;
      decision: string | null; decidedByKind: string | null;
      /** Resolved display name for operator/user deciders (G7). Null when unavailable. */
      decidedByName: string | null }
  | ({ type: "status"; at: string; findingId: string; actionId: string | null; feature: string } & AuditEntry);

export interface QueueSummary {
  total: number;
  awaitingDecision: number;
  informational: number;
  byStatus: Partial<Record<QueueStatus, number>>;
  /** `awaiting` is absent from a main_api older than the `view` parameter. */
  byFeature: Record<string, { total: number; awaitingDecision: number; informational: number;
    awaiting?: AwaitingBreakdown }>;
  pendingEstimatedValueUsd: number | null;
}

// ─── Ground-and-book types and helpers (spec 2026-11-02-fi-ground-book-return D2/D3/D4) ──

/**
 * The pairing result for a pending fleet-health grounding item (spec D2, view=page only).
 * willBook=true → the grounding approve will also book service at dealerId.
 * willBook=false → reason explains why no booking will be made.
 */
export interface PairedBooking {
  findingId: string | null;
  dealerId: string | null;
  willBook: boolean;
  reason: string | null;
}

/**
 * Booking outcome alongside a ground_vehicle approve (spec D3).
 * Present on DecideResponse only when bookService=true was sent.
 */
export interface BookingOutcome {
  status: "booked" | "not_booked";
  reason: string | null;
  findingId: string | null;
  decision: QueueDecision | null;
  item: QueueItem | null;
}

// Re-exported from groundBookUtils so callers can import from one place.
// The components import from groundBookUtils directly to avoid vi.mock conflicts.
export { wantsGroundAndBook } from "./groundBookUtils";

// ─── Server-side group types (view=page, spec C1/C2) ──────────────────────────

/** Member shape inside a recall_booking group. */
export interface RecallGroupMember {
  findingId: string;
  vin: string | null;
  headline: string;
  item: string | null;
}

/** Member shape inside a fleet_health group. */
export interface FleetHealthGroupMember {
  findingId: string;
  vin: string | null;
  headline: string;
  /** Ground-and-book: the item's recommendedAction.actionKind. Present when pairedBooking is present (3.1c). */
  actionKind?: string | null;
  /** Ground-and-book: pairedBooking for this member. Present on pending grounding members (spec D2). */
  pairedBooking?: PairedBooking | null;
}

/** Member shape inside a move_pair group. */
export interface MovePairGroupMember {
  findingId: string;
  vin: string | null;
  headline: string;
  computedAt: string | null;
  confidence: string | null;
  recommendedAction: RecommendedAction | null;
  informational: boolean;
  location: QueueItem["location"];
}

/** Recall booking group from the server (view=page, spec fi-action-queue-api.md). */
export interface RecallBookingGroup {
  groupType: "recall_booking";
  campaignId: string;
  dealerId: string | null;
  vehicleCount: number;
  vins: string[];
  memberIds: string[];
  members: RecallGroupMember[];
  /** All distinct disclosureTxt values across members, verbatim. */
  disclosureTxt: string[];
}

/** Fleet-health group from the server. */
export interface FleetHealthGroup {
  groupType: "fleet_health";
  key: string;
  count: number;
  /** The fault codes every member names (sorted; [] for PM/Agent 2 bookings). Absent before 2026-11-02. */
  faultCodes?: string[];
  memberIds: string[];
  members: FleetHealthGroupMember[];
  disclosureTxt: string[];
}

/** Move-pair / gap group from the server. */
export interface MovePairGroup {
  groupType: "move_pair";
  key: string;
  count: number;
  memberIds: string[];
  members: MovePairGroupMember[];
  disclosureTxt: string[];
}

export type QueueGroup = RecallBookingGroup | FleetHealthGroup | MovePairGroup;

// ──────────────────────────────────────────────────────────────────────────────

export interface QueueResponse {
  queueState: QueueState;
  /** Absent from a main_api older than the `view` parameter. */
  view?: QueueView | "page";
  reason?: string;
  checkedAt: string;
  asOf: string | null;
  fleetsChecked: number;
  items: QueueItem[];
  /** How many items the view's list is drawn from (absent from an older main_api). */
  itemsTotal?: number;
  /** Cursor for the next page (view=page only; null on the last page). */
  nextCursor?: string | null;
  /**
   * Server-side groups (view=page, first page only; null on subsequent pages).
   * Recall booking, fleet-health, and move-pair groups over the pending set.
   */
  groups?: QueueGroup[] | null;
  summary: QueueSummary;
  activity: ActivityEvent[];
  activityTotal: number;
  agents: AgentRun[];
  /** Relevant agents with no run record: the queue is "nothing to do" only when this is empty. */
  neverRan: string[];
}

/** Group member decision state held by the panel (FC4, decisions.md 2026-10-28 ~21:45Z item 2).
 *  Cards read this on every render via the groupDecisions prop; they hold no copy.
 *  `done` carries the decided item's `queueStatus` as the API returned it, so a card labels
 *  the member with what was recorded (a decline reads "Declined"), never a fixed word
 *  (CMS issues/2026-11-02-fi-group-decline-shows-approved/). */
export type GroupDecision =
  | { status: 'running' }
  | { status: 'done'; queueStatus: QueueStatus }
  | { status: 'error'; msg: string };

export interface ApprovalRule {
  fleetId: string | null;
  ruleId: string | null;
  actionKind: string | null;
  enabled: boolean;
  limit: number | null;
  updatedAt: string | null;
}

export interface RulesResponse {
  fleetId: string;
  checkedAt: string;
  rulesState: "data" | "empty" | "unavailable";
  reason?: string;
  rules: ApprovalRule[];
  ruleableKinds: string[];
  neverAutoApproved: { actionKind: string; guardrail: string | null; reason: string }[];
  evaluator: AgentRun | null;
}

export interface DecideResponse {
  decision: QueueDecision;
  item: QueueItem;
  /** Ground-and-book: booking outcome when bookService=true was sent (spec D3). */
  booking?: BookingOutcome;
}

/** A failed request: the HTTP status and the route's `error` code (see the API doc's table). */
export class QueueApiError extends Error {
  constructor(readonly status: number, readonly code: string, readonly body: Record<string, unknown> = {}) {
    super(code);
  }
}

/** Fixed sentences the route uses (fi_action_queue.py); exported so screens and tests share them. */
export const NO_REASON = "AVX did not record a reason.";
export const STALLED_REASON =
  "AVX recorded this approval, but the system it was sent to never reported back.";

const BASE = "/api/v1/fleet-intelligence";

function url(path: string, params: Record<string, string | undefined> = {}): string {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== "") qs.set(k, v);
  const q = qs.toString();
  return `${getApiEndpoint().replace(/\/$/, "")}${BASE}${path}${q ? `?${q}` : ""}`;
}

async function request(path: string, init: RequestInit = {}, params: Record<string, string | undefined> = {}) {
  const resp = await authFetch(url(path, params), {
    ...init,
    headers: { ...(init.body ? { "Content-Type": "application/json" } : {}), ...(init.headers || {}) },
  });
  if (resp.status === 204) return null;
  let body: unknown = null;
  try {
    body = await resp.json();
  } catch {
    body = null;
  }
  if (!resp.ok) {
    const b = (body && typeof body === "object" ? body : {}) as Record<string, unknown>;
    throw new QueueApiError(resp.status, typeof b.error === "string" ? b.error : "request_failed", b);
  }
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new QueueApiError(resp.status, "unexpected_shape");
  return body as Record<string, unknown>;
}

const QUEUE_STATES: QueueState[] = ["data", "empty", "agent_never_ran", "no_fleets", "unavailable"];

function isQueueResponse(b: Record<string, unknown>): b is Record<string, unknown> & QueueResponse {
  return (
    QUEUE_STATES.includes(b.queueState as QueueState) &&
    typeof b.checkedAt === "string" &&
    Array.isArray(b.items) &&
    Array.isArray(b.activity) &&
    Array.isArray(b.agents) &&
    Array.isArray(b.neverRan) &&
    !!b.summary && typeof b.summary === "object" &&
    // Suggestion (review-cms-c2-cycle1): guard against malformed groups that would
    // throw during render (e.g. a group with no members).
    // FC4 (review-cms-c2-cycle2): also check disclosureTxt array for all groups,
    // and vins array for recall_booking groups (they'd crash at render otherwise).
    (b.groups == null || (Array.isArray(b.groups) &&
      (b.groups as unknown[]).every((g) => {
        if (!g || typeof g !== "object") return false;
        const gr = g as Record<string, unknown>;
        if (!Array.isArray(gr.members)) return false;
        if (!Array.isArray(gr.disclosureTxt)) return false;
        if (gr.groupType === "recall_booking" && !Array.isArray(gr.vins)) return false;
        return true;
      }))) &&
    (b.items as unknown[]).every(
      (i) => !!i && typeof i === "object" && typeof (i as QueueItem).findingId === "string"
        && typeof (i as QueueItem).headline === "string" && typeof (i as QueueItem).queueStatus === "string",
    )
  );
}

export interface QueueQuery {
  /** Undefined means every fleet the caller can see. */
  fleetId?: string;
  features?: QueueFeature[];
  statuses?: QueueStatus[];
  location?: string;
  /** Omitted means `full`. */
  view?: QueueView | "page";
  /** view=page / view=activity: items per page (1–200). */
  limit?: number;
  /** view=page / view=activity: opaque cursor from a previous page's nextCursor. */
  cursor?: string;
  /** view=page: status bucket ("all" | "pending" | "executed" | "rejected"). */
  status?: string;
  /** view=page: case-insensitive VIN substring filter. */
  vin?: string;
  /** view=activity: optional csv of recommended,decided,status (spec 2026-10-29 D2). */
  eventType?: string;
  signal?: AbortSignal;
}

/** GET /actions. Throws QueueApiError on an HTTP error or a body that isn't a queue. */
export async function fetchQueue(q: QueueQuery = {}): Promise<QueueResponse> {
  const body = await request("/actions", { signal: q.signal }, {
    fleetId: q.fleetId,
    feature: q.features?.join(","),
    // `statuses` is the multi-value list used by view=full callers; `status` is the
    // single bucket used by view=page callers. Both map to the `status` query param.
    status: q.statuses?.join(",") || q.status,
    location: q.location,
    view: q.view,
    limit: q.limit != null ? String(q.limit) : undefined,
    cursor: q.cursor,
    vin: q.vin,
    eventType: q.eventType,
  });
  if (!body || !isQueueResponse(body)) throw new QueueApiError(200, "unexpected_shape");
  return body;
}

function isDecideResponse(b: Record<string, unknown> | null): b is Record<string, unknown> & DecideResponse {
  const item = b?.item as QueueItem | undefined;
  return !!item && typeof item.findingId === "string" && typeof item.queueStatus === "string"
    && !!b?.decision && typeof b.decision === "object";
}

/** POST /actions/{id}/approve. Omit `parameters` to approve as recommended. */
export async function approveItem(findingId: string, parameters?: Record<string, unknown>): Promise<DecideResponse> {
  const body = await request(`/actions/${encodeURIComponent(findingId)}/approve`, {
    method: "POST",
    body: JSON.stringify(parameters === undefined ? {} : { parameters }),
  });
  if (!isDecideResponse(body)) throw new QueueApiError(200, "unexpected_shape");
  return body;
}

/**
 * POST /actions/{id}/approve with {bookService: true}.
 * Used by fleet-health grounding items to ground the vehicle AND book service in one
 * operator request (spec 2026-11-02-fi-ground-book-return D3).
 */
export async function approveGroundAndBook(findingId: string, parameters?: Record<string, unknown>): Promise<DecideResponse> {
  const bodyObj: Record<string, unknown> = { bookService: true };
  if (parameters !== undefined) bodyObj.parameters = parameters;
  const body = await request(`/actions/${encodeURIComponent(findingId)}/approve`, {
    method: "POST",
    body: JSON.stringify(bodyObj),
  });
  if (!isDecideResponse(body)) throw new QueueApiError(200, "unexpected_shape");
  return body;
}

/** POST /actions/{id}/decline. */
export async function declineItem(findingId: string, reason?: string): Promise<DecideResponse> {
  const body = await request(`/actions/${encodeURIComponent(findingId)}/decline`, {
    method: "POST",
    body: JSON.stringify(reason ? { reason } : {}),
  });
  if (!isDecideResponse(body)) throw new QueueApiError(200, "unexpected_shape");
  return body;
}

/** GET /approval-rules?fleetId=. */
export async function fetchRules(fleetId: string, signal?: AbortSignal): Promise<RulesResponse> {
  const body = await request("/approval-rules", { signal }, { fleetId });
  if (!body || typeof body.fleetId !== "string" || !Array.isArray(body.rules) || !Array.isArray(body.ruleableKinds)
      || !Array.isArray(body.neverAutoApproved)) {
    throw new QueueApiError(200, "unexpected_shape");
  }
  return body as unknown as RulesResponse;
}

/** PUT /approval-rules/{fleetId}/{ruleId}: `{actionKind}` creates (always off); `{enabled}` switches. */
export async function putRule(
  fleetId: string, ruleId: string, change: { actionKind?: string; enabled?: boolean },
): Promise<ApprovalRule> {
  const body = await request(`/approval-rules/${encodeURIComponent(fleetId)}/${encodeURIComponent(ruleId)}`, {
    method: "PUT",
    body: JSON.stringify(change),
  });
  const rule = body?.rule as ApprovalRule | undefined;
  if (!rule || typeof rule.enabled !== "boolean") throw new QueueApiError(200, "unexpected_shape");
  return rule;
}

/** DELETE /approval-rules/{fleetId}/{ruleId}. */
export async function deleteRule(fleetId: string, ruleId: string): Promise<void> {
  await request(`/approval-rules/${encodeURIComponent(fleetId)}/${encodeURIComponent(ruleId)}`, { method: "DELETE" });
}
