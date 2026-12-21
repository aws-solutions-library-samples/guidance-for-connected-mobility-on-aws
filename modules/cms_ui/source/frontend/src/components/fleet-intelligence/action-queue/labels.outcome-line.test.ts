// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec 2026-11-02-fi-ground-book-return Fix Group 6-1 (architect): the one rule every
// ground-and-book surface uses to say "Grounded." (labels.ts groundingWentThrough +
// bookingOutcomeLine). AVX `in_progress` reads as the decision ("approved", "overridden",
// "auto_approved") and `executed`/`completed` as "executed" (main_api queue_status), so a
// successful grounding is any of those four; a refused, blocked, failed, stalled or cancelled
// one is not. `grounding_not_made` never says "Grounded.", whatever the status reads.

import { describe, expect, it } from "vitest";
import type { BookingOutcome } from "./actionQueueApi";
import { bookingNotMadeSentence, bookingOutcomeLine, groundingWentThrough, wasGrounded } from "./labels";

const notBooked = (reason: string): BookingOutcome =>
  ({ status: "not_booked", reason, findingId: null, decision: null, item: null });

describe("groundingWentThrough", () => {
  it.each(["approved", "overridden", "auto_approved", "executed"])("%s went through", (s) => {
    expect(groundingWentThrough(s)).toBe(true);
  });
  it.each(["refused", "blocked", "failed", "stalled", "cancelled", "pending", "rejected", "unknown", "", null, undefined])(
    "%s did not", (s) => {
      expect(groundingWentThrough(s as string | null | undefined)).toBe(false);
    });
});

describe("wasGrounded (Fix Group 6-3: the card's count and every outcome line)", () => {
  it("a grounding that went through, with or without a booking answer, was grounded", () => {
    expect(wasGrounded("executed", notBooked("no_dealer"))).toBe(true);
    expect(wasGrounded("approved", null)).toBe(true);
    expect(wasGrounded("executed", undefined)).toBe(true);
  });
  it("grounding_not_made overrides a status that reads approved (pending_execution)", () => {
    expect(wasGrounded("approved", notBooked("grounding_not_made"))).toBe(false);
  });
  it("a status that didn't go through wasn't grounded, whatever the booking says", () => {
    expect(wasGrounded("refused", notBooked("no_dealer"))).toBe(false);
    expect(wasGrounded("refused", null)).toBe(false);
  });
});

describe("bookingOutcomeLine", () => {
  it("says Grounded. for a grounding that went through and a booking not made", () => {
    expect(bookingOutcomeLine(notBooked("no_dealer"), groundingWentThrough("executed"), null))
      .toBe(`Grounded. No booking made: ${bookingNotMadeSentence("no_dealer")}`);
  });

  it("never says Grounded. for grounding_not_made, even when the status reads approved", () => {
    expect(bookingOutcomeLine(notBooked("no_dealer"), true, null)).toContain("Grounded.");  // control
    const line = bookingOutcomeLine(notBooked("grounding_not_made"), groundingWentThrough("approved"), null);
    expect(line).toBe(`No booking made: ${bookingNotMadeSentence("grounding_not_made")}`);
    expect(line).not.toContain("Grounded.");
  });

  it("names the dealer for a booked outcome, falling back to the pairing's, then a generic one", () => {
    const booked = (dealer?: string): BookingOutcome => ({
      status: "booked", reason: null, findingId: "BKG", decision: null,
      item: dealer ? { recommendedAction: { parameters: { dealer_id: dealer } } } as never : null,
    });
    expect(bookingOutcomeLine(booked("DLR-ITEM"), true, "DLR-PAIR")).toBe("Booked at DLR-ITEM.");
    expect(bookingOutcomeLine(booked(), true, "DLR-PAIR")).toBe("Booked at DLR-PAIR.");
    expect(bookingOutcomeLine(booked(), true, null)).toBe("Booked at the service centre.");
  });
});
