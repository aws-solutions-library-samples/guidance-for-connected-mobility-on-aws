// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Words the FI Action Queue screens show for the route's codes
// (modules/cms_ui/source/handlers/main_api/docs/fi-action-queue-api.md).
// A code the screen does not know is shown as a generic sentence, never raw.

import type { AgentRun, BookingOutcome, QueueDecision } from "./actionQueueApi";
import type { UserRole } from "../../../auth/useUserRole";

/**
 * The Status column's words for each queue status. The group cards use the same map for a
 * decided member, so a member reads what its row would read (CMS
 * issues/2026-11-02-fi-group-decline-shows-approved/).
 */
export const STATUS_LABELS: Record<string, string> = {
  pending: "Waiting for a decision",
  approved: "Approved",
  overridden: "Approved with changes",
  auto_approved: "Auto-approved",
  executed: "Carried out",
  blocked: "Blocked",
  refused: "Refused",
  failed: "Failed",
  stalled: "Stalled",
  expired: "Expired",
  rejected: "Declined",
  cancelled: "Cancelled",
  unknown: "Status not recognised",
};

/** The Cloudscape StatusIndicator type the Status column uses for each queue status. */
export function statusIndicatorType(s: string): "success" | "error" | "warning" | "in-progress" | "info" | "stopped" {
  if (["approved", "overridden", "auto_approved", "executed"].includes(s)) return "success";
  if (["blocked", "refused", "failed"].includes(s)) return "error";
  if (s === "stalled") return "warning";
  if (s === "pending") return "in-progress";
  if (["expired", "rejected", "cancelled"].includes(s)) return "stopped";
  return "info";
}

/**
 * Whether the caller may approve, decline or change rules: the same rule as
 * main_api's write gate (platform-admin or fleet-operator, and not read-only).
 * Not `canWrite`, which also admits product-engineer.
 */
export const canDecideQueue = (r: Pick<UserRole, "isAdmin" | "isOperator" | "isViewer" | "isGuest">): boolean =>
  (r.isAdmin || r.isOperator) && !r.isViewer && !r.isGuest;

/** "A has", "A and B have", "A, B and C have". */
export function namesHave(labels: string[]): string {
  if (labels.length === 0) return "The agent has";
  if (labels.length === 1) return `${labels[0]} has`;
  return `${labels.slice(0, -1).join(", ")} and ${labels[labels.length - 1]} have`;
}

export const ACTION_KIND_LABELS: Record<string, string> = {
  acknowledge_only: "Acknowledge",
  book_combined_visit: "Book a service visit",
  book_recall_service: "Book recall service",
  book_fleet_service: "Book fleet service",
  schedule_inspection: "Schedule an inspection",
  update_charging_schedule: "Update the charging schedule",
  file_warranty_pre: "Prepare a warranty claim",
  surface_recall: "Tell the owner about a recall",
  submit_warranty_claim: "Send a warranty claim",
  ground_vehicle: "Ground the vehicle",
  move_vehicles: "Move vehicles",
  exempt_recall: "Exempt from a recall",
  complete_recall: "Mark a recall complete",
  apply_cost_action: "Apply a cost action",
  lead_capture: "Capture a sales lead",
  configurator_recommend: "Recommend a configuration",
};

export const actionKindLabel = (kind: string | null | undefined): string =>
  (kind && ACTION_KIND_LABELS[kind]) || "Other action";

const UNAVAILABLE: Record<string, string> = {
  queue_unreadable: "The queue couldn't be read.",
  queue_incomplete: "The queue is too large to read in full, so it isn't shown.",
  runs_unreadable: "The agents' run records couldn't be read, so an empty queue can't be confirmed.",
  rules_unreadable: "The rules couldn't be read.",
};

export const unavailableSentence = (reason: string | null | undefined): string =>
  (reason && UNAVAILABLE[reason]) || "This couldn't be loaded.";

const ERRORS: Record<string, string> = {
  read_only: "Your account can view this queue but can't decide items.",
  fleet_not_in_scope: "Your account can't act on this fleet.",
  not_a_fleet_user: "Your account isn't set up for fleet queues.",
  not_a_queue_item: "This item has no recommended action to approve.",
  already_decided: "Someone has already decided this item. Reload to see the decision.",
  approvals_unavailable: "Approvals aren't set up on this environment.",
  queue_unreadable: "The item couldn't be read. Try again.",
  avx_unreachable: "AVX didn't answer. The decision may have been recorded, so reload before trying again.",
  avx_error: "AVX had a problem with the request. It may have recorded the decision, so reload before trying again.",
  avx_bad_response: "AVX answered in an unexpected shape. Reload to check the item.",
  avx_refused: "AVX refused the request.",
  rules_are_created_disabled: "Rules are created switched off. Switch the rule on once it exists.",
  guarded_kind: "This kind of action can never be auto-approved.",
  kind_not_auto_approvable: "This kind of action can't be auto-approved yet.",
  rule_changed_concurrently: "Someone changed this rule at the same time. Reload and try again.",
  insufficient_scope: "AVX refused: your account can't change this fleet's rules.",
  no_token: "Your sign-in has expired. Sign in again.",
  invalid_body: "The request wasn't accepted.",
};

/** A sentence for a failed request; never the raw code. */
export function errorSentence(code: string, status: number): string {
  const known = ERRORS[code];
  if (known) return known;
  if (status === 403) return "AVX refused: your account can't decide this fleet's items.";
  // API Gateway's own timeout carries no error code; AVX may still have recorded it.
  if (status === 504) return ERRORS.avx_unreachable;
  return `The request didn't go through (HTTP ${status}).`;
}

const DECISION_VERBS: Record<string, string> = {
  approved: "Approved",
  overridden: "Approved with changes",
  auto_approved: "Approved",
  declined: "Declined",
};

/** Map a decidedByKind value to a one-word display label (spec D10f). */
export const deciderLabel = (kind: string | null | undefined): string => {
  if (kind === "rule") return "Auto-approval rule";
  if (kind === "operator") return "Fleet operator";
  if (kind === "simulated_fleet_operator") return "Simulated fleet operator";
  return "User";
};

/** "Approved by you", "Approved by Alice Arora", "Declined by a fleet operator", etc. */
export function decidedBySentence(d: QueueDecision | null): string | null {
  if (!d || !d.decision) return null;
  const verb = DECISION_VERBS[d.decision] ?? "Decided";
  let who: string;
  if (d.decidedByYou) {
    who = "you";
  } else if (d.decidedByKind === "simulated_fleet_operator") {
    // Never show a name for the simulated kind — no person to attribute.
    who = "the simulated fleet operator";
  } else if (d.decidedByName && d.decidedByKind !== "rule") {
    // G7: show the resolved display name for operator/user deciders.
    who = d.decidedByName;
  } else if (d.decidedByKind === "rule") {
    who = "an auto-approval rule";
  } else if (d.decidedByKind === "operator") {
    who = "a fleet operator";
  } else {
    who = "a user";
  }
  return `${verb} by ${who}`;
}

/** Locale date and time, or "unknown". */
export function fmtWhen(ts: string | null | undefined): string {
  if (!ts) return "unknown";
  const ms = Date.parse(ts);
  if (!Number.isFinite(ms)) return "unknown";
  return new Date(ms).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

/**
 * One line per agent: when it last ran, that it hasn't, or that it is late.
 * Components of the vehicle health agent are listed when they differ.
 */
export function agentRunLine(a: AgentRun): string {
  if (a.state === "unavailable") return `${a.label}: its run record couldn't be read.`;
  if (a.state === "never_ran") return `${a.label} has not run yet.`;
  const late = a.components.filter((c) => c.stale).map((c) => c.component);
  const notYet = a.components.filter((c) => c.state === "never_ran").map((c) => c.component);
  let line = `${a.label} last ran ${fmtWhen(a.lastRanAt)}.`;
  if (notYet.length) line += ` Not run yet: ${notYet.join(", ")}.`;
  if (late.length) line += ` Late (missed its schedule): ${late.join(", ")}.`;
  return line;
}

/** Evidence value as text: "code: P0118, status: ACTIVE". */
export function evidenceValue(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (Array.isArray(value)) return value.map(evidenceValue).join(", ");
  if (typeof value === "object") {
    return Object.entries(value as Record<string, unknown>)
      .map(([k, v]) => `${k}: ${typeof v === "object" && v !== null ? JSON.stringify(v) : String(v)}`)
      .join(", ");
  }
  return String(value);
}

// ── Ground-and-book labels (spec 2026-11-02-fi-ground-book-return D4) ─────────

/** Sentences for each pairing / booking-step reason (spec D1/D3). */
const BOOKING_NOT_MADE: Record<string, string> = {
  not_fleet_health:
    "This grounding isn't from the fleet-health agent; service wasn't booked.",
  no_booking_item:
    "No service booking recommendation was found for this vehicle.",
  already_decided:
    "The service booking was already decided.",
  no_dealer:
    "No service centre is assigned to the booking.",
  disclosure_differs:
    "The booking's safety notice differs from the grounding's; it stays in the queue.",
  booking_lookup_failed:
    "The service booking couldn't be read.",
  booking_refused:
    "The booking was refused.",
  // F3: was "The booking was not confirmed." — changed to distinguish from booking_unconfirmed
  // (which means the booking *may* have been made).
  booking_failed:
    "The booking failed.",
  booking_unconfirmed:
    "The booking result is unconfirmed; check back soon.",
  // F1 backend reason: AVX answered 2xx but the grounding wasn't made (refused, declined, or
  // recorded and not yet sent, which reads "Approved"; G2 wording fits both).
  grounding_not_made:
    "The grounding hasn't gone through, so service wasn't booked.",
};

/**
 * A sentence explaining why no service booking was made alongside a grounding.
 * Unknown or absent reasons fall back to the generic "No booking was made."
 * Own-property lookup only, so a crafted reason ("constructor") can't reach the prototype.
 * `Object.prototype.hasOwnProperty.call`, not `Object.hasOwn`: the build targets es2020 and
 * nothing polyfills the ES2022 method (G2, review cycle 2 frontend Suggestion).
 */
export const bookingNotMadeSentence = (reason: string | null | undefined): string =>
  (reason && Object.prototype.hasOwnProperty.call(BOOKING_NOT_MADE, reason) ? BOOKING_NOT_MADE[reason] : null) ??
  "No booking was made.";

/**
 * The fault-code line under a fleet-health group's title: "Fault codes: P0A7F, P1AB0", or null when the
 * group names no codes or its title already names every one. Groups split by fault-code set (issue
 * 2026-11-07-fi-booking-groups-mix-severities), and an attention or soon booking's title names no code,
 * so without this line two cards at one dealer read the same.
 */
export function groupFaultCodesLine(codes: readonly string[] | null | undefined, title: string | null | undefined): string | null {
  const list = (codes ?? []).filter((c) => typeof c === "string" && c.length > 0);
  if (list.length === 0) return null;
  const t = title ?? "";
  if (list.every((c) => t.includes(c))) return null;
  return `Fault codes: ${list.join(", ")}`;
}

/**
 * A grounding group's count sentence before approving: n cars to ground, k of them to book.
 * Singular for one car (G2, review cycle 2 frontend W3).
 */
export function groundCarsSentence(n: number, k: number): string {
  if (n === 1) return k >= 1 ? "Ground 1 car and book its service" : "Ground 1 car; its service won't be booked";
  return `Ground ${n} cars and book service for ${k} of them`;
}

/**
 * A grounding group's first line once no member is left to send (past tense; G2 W3):
 * `grounded` of `total` members were grounded (`wasGrounded`).
 */
export function groundedCarsSentence(grounded: number, total: number): string {
  if (grounded === total) return `Grounded ${total} car${total === 1 ? "" : "s"}`;
  return `Grounded ${grounded} of ${total} car${total === 1 ? "" : "s"}`;
}

/**
 * The dealer text for a booked outcome: item's dealer_id → fallbackDealer → "the service centre".
 * Shared by all four ground-and-book outcome surfaces (F3 suggestion S1).
 */
function bookingDealerText(
  booking: BookingOutcome,
  fallbackDealer: string | null | undefined,
): string {
  const fromItem = booking.item?.recommendedAction?.parameters?.dealer_id;
  if (typeof fromItem === "string" && fromItem) return fromItem;
  if (typeof fallbackDealer === "string" && fallbackDealer) return fallbackDealer;
  return "the service centre";
}

/**
 * Whether the grounding went through, read from the grounding's queue status (main_api
 * `queue_status`: AVX `in_progress` reads as the decision, `executed`/`completed` as "executed").
 * One rule for every ground-and-book surface (architect, Fix Group 6-1).
 */
export const groundingWentThrough = (queueStatus: string | null | undefined): boolean =>
  queueStatus === "approved" || queueStatus === "overridden" || queueStatus === "auto_approved"
  || queueStatus === "executed";

/**
 * Whether a ground-and-book grounding was made: its queue status went through
 * (`groundingWentThrough`) and the approve route didn't answer `grounding_not_made` for it.
 * A grounding AVX answers `pending_execution` reads "approved" but wasn't made, and the route says
 * so in the booking's reason. The group card's count and every outcome line use this one rule
 * (Fix Group 6-3, review cycle 3 frontend W1: the count used the queue status alone).
 *
 * @param queueStatus  The grounding's queue status after the approve.
 * @param booking      The approve answer's booking, if it carried one.
 */
export const wasGrounded = (
  queueStatus: string | null | undefined,
  booking: BookingOutcome | null | undefined,
): boolean => groundingWentThrough(queueStatus) && booking?.reason !== "grounding_not_made";

/**
 * The booking outcome line shown after a ground-and-book approve.
 * "Grounded." prefix only when the grounding went through (`grounded`) and the route didn't say
 * otherwise (`grounding_not_made`: AVX recorded the grounding without making it, e.g.
 * `pending_execution`, which reads as "approved").
 * Used by ActionQueuePanel, FleetHealthGroupCard (both paths) and TileApproveModal (F3).
 *
 * @param booking   The booking outcome from the decide response.
 * @param grounded  `wasGrounded(<the grounding's queue status>, booking)`.
 * @param fallbackDealer  Dealer id from the pairedBooking (used when the item's own dealer is absent).
 */
export function bookingOutcomeLine(
  booking: BookingOutcome,
  grounded: boolean,
  fallbackDealer: string | null | undefined,
): string {
  if (booking.status === "booked") {
    return `Booked at ${bookingDealerText(booking, fallbackDealer)}.`;
  }
  const sentence = bookingNotMadeSentence(booking.reason);
  return grounded && booking.reason !== "grounding_not_made"
    ? `Grounded. No booking made: ${sentence}` : `No booking made: ${sentence}`;
}

/**
 * Who returned the vehicle (spec D4 and D8):
 *   simulated_fleet_operator → "Simulated fleet operator"  (never shows the stand-in's sub/name)
 *   operator_override        → "Fleet operator (override)"
 *   anything else            → "Fleet operator"
 */
export const returnedByLabel = (returnedByKind: string | null | undefined): string => {
  if (returnedByKind === "simulated_fleet_operator") return "Simulated fleet operator";
  if (returnedByKind === "operator_override") return "Fleet operator (override)";
  return "Fleet operator";
};

/**
 * Who grounded the vehicle (spec D10f):
 *   simulated_fleet_operator → "Simulated fleet operator"
 *   anything else / null     → "Fleet operator"
 * Never shows a resolved person's name for the simulated kind.
 */
export const groundedByKindLabel = (kind: string | null | undefined): string => {
  if (kind === "simulated_fleet_operator") return "Simulated fleet operator";
  return "Fleet operator";
};
