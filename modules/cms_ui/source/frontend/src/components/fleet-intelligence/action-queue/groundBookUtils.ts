// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Pure helpers for ground-and-book (spec 2026-11-02-fi-ground-book-return D3/D4).
// Kept in a separate file so test suites that vi.mock("./actionQueueApi") can still
// call wantsGroundAndBook without adding it to every mock factory.

import type { PairedBooking, QueueItem } from "./actionQueueApi";

/**
 * True when actionKind and pairedBooking together indicate a ground-and-book request.
 * Used for checking group members (where we only have the raw fields, not a full QueueItem).
 * Spec 2026-11-02-fi-ground-book-return 4.1b.
 */
export function wantsGroundAndBookFor(
  actionKind: string | null | undefined,
  pairedBooking: PairedBooking | null | undefined,
): boolean {
  return (
    actionKind === "ground_vehicle" &&
    pairedBooking != null &&
    typeof pairedBooking === "object"
  );
}

/**
 * True only when this item should open the ground-and-book dialog and send
 * `{"bookService": true}` on confirm.
 *
 * Conditions (spec D3/D4):
 *   - recommendedAction.actionKind === "ground_vehicle"
 *   - pairedBooking is a non-null object (only the new backend sends this field;
 *     an old bundle without it keeps today's plain approve path — spec D3 D4)
 *
 * When false the item uses plain `approveItem`/`decide` — no dialog, no flag.
 */
export function wantsGroundAndBook(item: QueueItem): boolean {
  return wantsGroundAndBookFor(
    item.recommendedAction?.actionKind,
    item.pairedBooking,
  );
}

/**
 * The booking's own queue item from a ground-and-book answer, when the route sent one
 * (`booking.item`, spec D3), so the panel can show the booking row as decided. The answer's
 * `booking` isn't shape-checked by actionQueueApi, so anything that isn't an item for
 * `booking.findingId` is ignored (Fix Group 6-2 G2, review cycle 2 frontend W4).
 */
export function bookingItemUpdate(
  booking: { findingId?: unknown; item?: unknown } | null | undefined,
): QueueItem | null {
  if (!booking || typeof booking.findingId !== "string" || !booking.findingId) return null;
  const item = booking.item as QueueItem | null | undefined;
  if (!item || typeof item !== "object") return null;
  if (item.findingId !== booking.findingId || typeof item.queueStatus !== "string") return null;
  return item;
}
