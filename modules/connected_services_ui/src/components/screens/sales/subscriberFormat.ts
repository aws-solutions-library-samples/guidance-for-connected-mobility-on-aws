// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Display helpers for the Subscribers roster and Subscriber detail screens.
 *
 * issues/2026-10-02-cs-sales-screen-honesty/: subscriber IDs are Cognito `sub`
 * UUIDs (36 characters), too wide to show in full in a table column. The table
 * shows a short form and offers the full value through a copy button and the
 * detail page.
 */

import { SubscriptionsApiError } from "../../../api/subscriptionsClient";

/** Badge colour per subscription state, shared by the roster and detail page. */
export const STATE_COLOR: Readonly<Record<string, "green" | "blue" | "red">> = {
  active: "green",
  pending: "blue",
  suspended: "red",
  revoked: "red",
};

/**
 * Plain-language text for a failed subscriptions read. `what` names the thing
 * that could not be loaded ("the subscriber list", "this subscriber's details").
 *
 * Two different things answer 403. API Gateway answers for a route the deployed
 * API does not have (the portal deployed ahead of the subscriptions stack),
 * writing `{"message": ...}`; the handler answers for a caller outside
 * `connected-services`, writing `{"error": ...}`. `SubscriptionsApiError.bodySource`
 * records which. The text never blames the account's group: every portal session
 * already holds it, because the route guard requires it.
 */
export function describeLoadError(e: unknown, what = "the subscriber list"): string {
  if (e instanceof SubscriptionsApiError && e.status === 403) {
    if (e.bodySource === "gateway") {
      return (
        "API Gateway refused the request before it reached the subscriptions service " +
        "(HTTP 403). On a stage that was just updated, this usually means the " +
        "subscriber-list route is not deployed yet: deploy the subscriptions stack, " +
        "then reload."
      );
    }
    return `The subscriptions API refused ${what} (HTTP 403).`;
  }
  return e instanceof Error ? e.message : String(e);
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/**
 * Short, readable form of an ID: the first UUID group plus an ellipsis, or
 * the ID unchanged when it is short or not a UUID. Never empty for a non-empty
 * input, and never hides that it was shortened.
 */
export function shortId(id: string): string {
  if (UUID.test(id)) return `${id.slice(0, 8)}…`;
  if (id.length > 14) return `${id.slice(0, 12)}…`;
  return id;
}

/** `YYYY-MM-DD` in UTC, or "—" for a missing or unparseable timestamp. */
export function formatUtcDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  const pad = (n: number): string => String(n).padStart(2, "0");
  return `${String(d.getUTCFullYear())}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
}

/** `YYYY-MM-DD HH:MM UTC`, or "—" for a missing or unparseable timestamp. */
export function formatUtcDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  const pad = (n: number): string => String(n).padStart(2, "0");
  return `${formatUtcDate(iso)} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`;
}
