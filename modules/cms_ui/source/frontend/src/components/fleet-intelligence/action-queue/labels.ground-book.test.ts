// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED tests for spec 2026-11-02-fi-ground-book-return D4: labels.ts additions.
//
// Fails on the base because:
//   `bookingNotMadeSentence` is not yet exported from labels.ts → "is not a function"
//   `returnedByLabel`        is not yet exported from labels.ts → "is not a function"
//
// Task 3.1 (ground-and-book UI).

import { describe, expect, it } from "vitest";
import { bookingNotMadeSentence, groundCarsSentence, groundedCarsSentence, returnedByLabel } from "./labels";
import { bookingItemUpdate } from "./groundBookUtils";

// ── bookingNotMadeSentence ────────────────────────────────────────────────────

describe("bookingNotMadeSentence — each reason maps to its sentence", () => {
  // F3 stricter: booking_failed sentence updated to "The booking failed." (review W3 suggestion);
  //              grounding_not_made added (F1 backend new reason, F3 UI label requirement).
  it.each([
    ["not_fleet_health",      "This grounding isn't from the fleet-health agent; service wasn't booked."],
    ["no_booking_item",       "No service booking recommendation was found for this vehicle."],
    ["already_decided",       "The service booking was already decided."],
    ["no_dealer",             "No service centre is assigned to the booking."],
    ["disclosure_differs",    "The booking's safety notice differs from the grounding's; it stays in the queue."],
    ["booking_lookup_failed", "The service booking couldn't be read."],
    ["booking_refused",       "The booking was refused."],
    // F3: was "The booking was not confirmed." — changed to "The booking failed." to distinguish
    // from booking_unconfirmed (which means the booking may have been made).
    ["booking_failed",        "The booking failed."],
    ["booking_unconfirmed",   "The booking result is unconfirmed; check back soon."],
    // F3 new reason from F1 backend: AVX answered 200 but the grounding status was not made.
    ["grounding_not_made",    "The grounding hasn't gone through, so service wasn't booked."],
  ] as [string, string][])("%s", (reason, expected) => {
    expect(bookingNotMadeSentence(reason)).toBe(expected);
  });

  it("unknown reason → 'No booking was made.'", () => {
    expect(bookingNotMadeSentence("some_new_code")).toBe("No booking was made.");
    expect(bookingNotMadeSentence(null)).toBe("No booking was made.");
    expect(bookingNotMadeSentence(undefined)).toBe("No booking was made.");
    expect(bookingNotMadeSentence("")).toBe("No booking was made.");
  });

  it("all ten known reasons return non-generic sentences", () => {
    // F3 stricter: booking_failed sentence and grounding_not_made added.
    const known = [
      "not_fleet_health", "no_booking_item", "already_decided", "no_dealer",
      "disclosure_differs", "booking_lookup_failed", "booking_refused",
      "booking_failed", "booking_unconfirmed", "grounding_not_made",
    ];
    for (const r of known) {
      const s = bookingNotMadeSentence(r);
      expect(s, `${r} must not fall through to generic`).not.toBe("No booking was made.");
      expect(s.length, `${r} sentence must be non-empty`).toBeGreaterThan(0);
    }
  });
});

// ── returnedByLabel ───────────────────────────────────────────────────────────

describe("returnedByLabel — simulated fleet operator vs real operator", () => {
  it("simulated_fleet_operator → 'Simulated fleet operator'", () => {
    expect(returnedByLabel("simulated_fleet_operator")).toBe("Simulated fleet operator");
  });

  it("operator → 'Fleet operator'", () => {
    expect(returnedByLabel("operator")).toBe("Fleet operator");
  });

  it("null and undefined → 'Fleet operator'", () => {
    expect(returnedByLabel(null)).toBe("Fleet operator");
    expect(returnedByLabel(undefined)).toBe("Fleet operator");
  });

  it("any other kind → 'Fleet operator'", () => {
    expect(returnedByLabel("user")).toBe("Fleet operator");
    expect(returnedByLabel("rule")).toBe("Fleet operator");
    expect(returnedByLabel("some_new_kind")).toBe("Fleet operator");
  });

  it("simulated_fleet_operator label is not the sub value 'simulated-fleet-operator'", () => {
    // The label must never be the sub string (which contains a hyphen, not spaces).
    expect(returnedByLabel("simulated_fleet_operator")).not.toBe("simulated-fleet-operator");
    expect(returnedByLabel("simulated_fleet_operator")).not.toContain("-fleet-operator");
  });

  it("simulated_fleet_operator never shows a person's name", () => {
    // A name would be a string with spaces that isn't exactly the label.
    const label = returnedByLabel("simulated_fleet_operator");
    expect(label).toBe("Simulated fleet operator");
  });
});

// ── Fix Group 6-2 G2 (review cycle 2 frontend) ───────────────────────────────

describe("bookingNotMadeSentence — own properties only (G2)", () => {
  it.each(["constructor", "toString", "__proto__", "hasOwnProperty"])("%s reads the generic sentence", (k) => {
    expect(bookingNotMadeSentence(k)).toBe("No booking was made.");
  });
  it("a known reason still maps (control)", () => {
    expect(bookingNotMadeSentence("no_dealer")).toBe("No service centre is assigned to the booking.");
  });
});

describe("groundCarsSentence / groundedCarsSentence (G2 W3)", () => {
  it.each([
    [3, 2, "Ground 3 cars and book service for 2 of them"],
    [2, 0, "Ground 2 cars and book service for 0 of them"],
    [1, 1, "Ground 1 car and book its service"],
    [1, 0, "Ground 1 car; its service won't be booked"],
  ])("ground %i, book %i", (n, k, want) => expect(groundCarsSentence(n, k)).toBe(want));
  it.each([
    [2, 2, "Grounded 2 cars"],
    [1, 1, "Grounded 1 car"],
    [1, 2, "Grounded 1 of 2 cars"],
    [0, 3, "Grounded 0 of 3 cars"],
  ])("grounded %i of %i", (g, t, want) => expect(groundedCarsSentence(g, t)).toBe(want));
});

describe("bookingItemUpdate — only an item for the booking's own finding (G2 W4)", () => {
  const item = { findingId: "BKG-1", queueStatus: "approved" };
  it("returns the booking's item (control)", () => {
    expect(bookingItemUpdate({ findingId: "BKG-1", item })).toBe(item);
  });
  it.each([
    ["no booking", null],
    ["no findingId", { findingId: null, item }],
    ["no item", { findingId: "BKG-1", item: null }],
    ["item for another finding", { findingId: "BKG-2", item }],
    ["item without a queue status", { findingId: "BKG-1", item: { findingId: "BKG-1" } }],
    ["item not an object", { findingId: "BKG-1", item: "BKG-1" }],
  ])("%s → null", (_label, booking) => {
    expect(bookingItemUpdate(booking as never)).toBeNull();
  });
});
