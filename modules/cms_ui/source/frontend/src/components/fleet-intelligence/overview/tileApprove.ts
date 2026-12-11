// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Spec: .kiro/specs/2026-10-30-fi-queue-tile-approve — T2.2 s1

import type { DecideResponse, QueueItem as ApiQueueItem, TopQueueGroup, BookingOutcome } from "../action-queue/actionQueueApi";
import { approveItem, approveGroundAndBook, NO_REASON, QueueApiError } from "../action-queue/actionQueueApi";
import { errorSentence } from "../action-queue/labels";
import type { QueueItem as TileRow } from "./overviewTypes";

/** The two action kinds the overview tile may approve in bulk. */
export const TILE_APPROVABLE_KINDS: ReadonlySet<string> = new Set<string>([
  "book_fleet_service",
  "ground_vehicle",
]);

/** Maximum concurrent approvals the runner keeps in flight. */
export const TILE_CONCURRENCY = 4;

/**
 * True when the tile may approve this item without opening the full screen.
 * Conditions: pending, not informational, recommendedAction present,
 * feature "fleet-health", actionKind in TILE_APPROVABLE_KINDS (with
 * book_fleet_service requiring a non-empty dealer_id string).
 */
export function isTileApprovable(item: ApiQueueItem): boolean {
  if (item.queueStatus !== "pending") return false;
  if (item.informational) return false;
  if (!item.recommendedAction) return false;
  if (item.feature !== "fleet-health") return false;
  const kind = item.recommendedAction.actionKind;
  if (!TILE_APPROVABLE_KINDS.has(kind)) return false;
  if (kind === "book_fleet_service") {
    const dealerId = item.recommendedAction.parameters.dealer_id;
    if (typeof dealerId !== "string" || !dealerId.trim()) return false;
  }
  return true;
}

/** Per-item result from runTileApprovals. */
export type TileApprovalOutcome =
  | { status: "approved"; booking?: BookingOutcome }
  /** `answered`: the route answered 200 and AVX recorded a decision that did not go through (blocked,
   *  refused, failed …), so the item has left the queue; absent when the request itself failed. */
  | { status: "failed"; message: string; booking?: BookingOutcome; answered?: true };

/** Optional callbacks the caller can observe during a batch run. */
export interface TileApprovalHooks {
  /** Called once per batch, with the ids being started, before the calls settle. */
  onRunning?: (ids: string[]) => void;
  /** Called once per id as soon as its outcome is known. */
  onOutcome?: (id: string, outcome: TileApprovalOutcome) => void;
}

/** The words a failed member shows: the answer's own reason, the route's code as a sentence, or a generic one. */
function failureMessage(e: unknown): string {
  if (e instanceof NotApprovedError) return e.message;
  if (e instanceof QueueApiError) return errorSentence(e.code, e.status);
  return "The request didn't go through. Try again.";
}

/** An answer's `booking`, only when it has the route's shape (status "booked" | "not_booked"). */
function bookingOf(b: unknown): BookingOutcome | undefined {
  if (!b || typeof b !== "object") return undefined;
  const status = (b as { status?: unknown }).status;
  return status === "booked" || status === "not_booked" ? (b as BookingOutcome) : undefined;
}

/**
 * Runs call(id) for each id, at most `concurrency` in flight, reporting each member as its own call
 * settles. Never rejects because a member fails (a call that throws synchronously included). A failed
 * member's message is a NotApprovedError's own text ("Blocked: <reason>"), errorSentence(code, status)
 * for a QueueApiError, or "The request didn't go through. Try again." otherwise.
 */
export async function runTileApprovals(
  ids: readonly string[],
  call: (id: string) => Promise<unknown>,
  concurrency = TILE_CONCURRENCY,
  hooks?: TileApprovalHooks,
): Promise<Map<string, TileApprovalOutcome>> {
  const outcomes = new Map<string, TileApprovalOutcome>();
  // A non-positive or fractional width would never advance; one at a time is the floor.
  const width = Math.max(1, Math.floor(concurrency) || 1);
  // Each member's outcome is recorded (and reported) as soon as its own call settles.
  const settle = (id: string): Promise<void> => {
    let p: Promise<unknown>;
    try {
      p = Promise.resolve(call(id));
    } catch (e) {
      // A call that throws before returning a promise is that member's failure, not the run's.
      p = Promise.reject(e);
    }
    return p
      .then(
        (r: unknown): TileApprovalOutcome => {
          // The ground-and-book answer's booking, when it has one (spec 2026-11-02-fi-ground-book-return 4.1).
          const booking = bookingOf((r as Partial<DecideResponse> | undefined)?.booking);
          return booking ? { status: "approved", booking } : { status: "approved" };
        },
        (e: unknown): TileApprovalOutcome => {
          if (!(e instanceof NotApprovedError)) return { status: "failed", message: failureMessage(e) };
          const booking = bookingOf(e.booking);
          return { status: "failed", message: failureMessage(e), answered: true, ...(booking ? { booking } : {}) };
        },
      )
      .then((outcome) => {
        outcomes.set(id, outcome);
        hooks?.onOutcome?.(id, outcome);
      });
  };
  for (let i = 0; i < ids.length; i += width) {
    const batch = Array.from(ids.slice(i, i + width));
    hooks?.onRunning?.(batch);
    await Promise.all(batch.map(settle));
  }
  return outcomes;
}

/**
 * Appends `?vin=<vin>` to route (or `&vin=<vin>` when the route already has a
 * query string). Returns route unchanged when vin is null or undefined.
 */
export function withVin(route: string, vin: string | null | undefined): string {
  if (!vin) return route;
  return route.includes("?")
    ? `${route}&vin=${encodeURIComponent(vin)}`
    : `${route}?vin=${encodeURIComponent(vin)}`;
}

/** Appends `?group=<token>` (or `&group=`) so the screen opens filtered to that group. */
export function withGroup(route: string, token: string): string {
  return `${route}${route.includes("?") ? "&" : "?"}group=${encodeURIComponent(token)}`;
}

/** A view=top `group` the tile can use; anything malformed is treated as no group (a single row). */
export function isTopGroup(g: unknown): g is TopQueueGroup {
  if (!g || typeof g !== "object") return false;
  const o = g as Record<string, unknown>;
  return (o.groupType === "fleet_health" || o.groupType === "recall_booking" || o.groupType === "move_pair")
    && typeof o.key === "string"
    && Array.isArray(o.memberIds) && o.memberIds.length > 0 && o.memberIds.every((m) => typeof m === "string")
    && Array.isArray(o.disclosureTxt) && o.disclosureTxt.every((d) => typeof d === "string");
}

/**
 * True when the tile may approve every member of a group row without opening its screen:
 * a fleet-health group whose row passes isTileApprovable, of a kind in TILE_APPROVABLE_KINDS,
 * and for book_fleet_service a non-empty dealer on every member (spec 2026-11-02-fi-tile-groups D6).
 * Recall and move-pair groups need the screen's pickers.
 */
export function isTileGroupApprovable(item: ApiQueueItem): boolean {
  const g = item.group;
  if (!isTopGroup(g) || g.groupType !== "fleet_health") return false;
  if (!isTileApprovable(item)) return false;
  const kind = item.recommendedAction?.actionKind;
  if (!kind || g.actionKind !== kind || !TILE_APPROVABLE_KINDS.has(kind)) return false;
  if (kind === "book_fleet_service") {
    const dealers = Array.isArray(g.dealerIds) ? g.dealerIds : [];
    if (dealers.length === 0 || !dealers.every((d) => typeof d === "string" && d.trim() !== "")) return false;
  }
  return true;
}

/** The findings a tile row's approval reaches: every member of a group row, else the row itself. */
export function tileMemberIds(row: TileRow): string[] {
  return row.group ? [...row.group.member_ids] : [row.id];
}

/**
 * Queue statuses an approve answer may carry when the approval went through (main_api
 * `queue_status()`). Anything else is not approved: AVX answers 200 with the stored Action also
 * when a guardrail blocked it ("blocked") or the target refused or failed it ("refused",
 * "failed"); issue 2026-10-30-fi-tile-approve-200-not-approved.
 */
export const APPROVED_STATUSES: ReadonlySet<string> = new Set(["approved", "overridden", "auto_approved", "executed", "stalled"]);

/** The screens' words for a status that is not an approval (ActionQueuePanel.tsx STATUS_LABELS). */
const NOT_APPROVED_LABELS: Record<string, string> = {
  pending: "Waiting for a decision",
  blocked: "Blocked",
  refused: "Refused",
  failed: "Failed",
  expired: "Expired",
  rejected: "Declined",
  cancelled: "Cancelled",
  unknown: "Status not recognised",
};

/** An approve answered 200 that did not go through; the message is "<status word>: <the answer's reason>". */
export class NotApprovedError extends Error {
  constructor(
    message: string,
    readonly queueStatus: string | undefined,
    /** The booking outcome from the response, when the answer also carried one. */
    readonly booking?: BookingOutcome,
  ) {
    super(message);
    this.name = "NotApprovedError";
  }
}

/** The answer's verdict, read the way the screens read it (`resp.item.queueStatus`). */
export function checkApproved(resp: DecideResponse): DecideResponse {
  const status = resp?.item?.queueStatus;
  if (typeof status === "string" && APPROVED_STATUSES.has(status)) return resp;
  const reason = resp?.item?.statusReason;
  const label = (typeof status === "string" && NOT_APPROVED_LABELS[status]) || NOT_APPROVED_LABELS.unknown;
  throw new NotApprovedError(
    `${label}: ${typeof reason === "string" && reason.trim() ? reason : NO_REASON}`,
    status,
    resp.booking,
  );
}

/** The tile's approve call: approve as recommended (no payload), then check what the answer says happened. */
export function approveForTile(findingId: string): Promise<DecideResponse> {
  return approveItem(findingId).then(checkApproved);
}
