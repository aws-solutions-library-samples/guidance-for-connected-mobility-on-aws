// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tile contract rules (spec 2026-10-01-fi-overview-dashboard § Decision 2):
// a tile never shows numbers without the source's own timestamp, and a broken
// source reads as unavailable, never as data.

import { describe, it, expect } from "vitest";
import {
  formatAsOf,
  formatWhen,
  MISSING_AS_OF_REASON,
  normalizeResult,
  SOURCE_FAILED_REASON,
} from "../tileContract";

describe("normalizeResult", () => {
  it("passes a data result with a parseable as_of through unchanged", () => {
    const r = normalizeResult({ state: "data", as_of: "2026-10-01T02:00:00Z", data: { n: 0 } });
    expect(r).toEqual({ state: "data", as_of: "2026-10-01T02:00:00Z", data: { n: 0 } });
  });

  it.each([
    ["missing", undefined],
    ["empty", ""],
    ["unparseable", "last night"],
    ["not a string", 1696000000],
    ["year-only", "1"],
    ["date-only", "2026-10-01"],
    ["offset-less", "2026-10-01T02:00:00"],
  ])("turns data with a %s as_of into unavailable", (_label, as_of) => {
    expect(normalizeResult({ state: "data", as_of, data: { n: 1 } })).toEqual({
      state: "unavailable",
      reason: MISSING_AS_OF_REASON,
    });
  });

  it.each([["2026-10-01T02:00:00Z"], ["2026-10-01T02:00:00.123456+00:00"], ["2026-10-01T02:00-04:00"]])(
    "accepts an ISO date-time with an offset (%s)",
    (as_of) => {
      expect(normalizeResult({ state: "data", as_of, data: {} }).state).toBe("data");
    },
  );

  it("turns data with no payload into unavailable", () => {
    expect(normalizeResult({ state: "data", as_of: "2026-10-01T02:00:00Z", data: null }).state).toBe(
      "unavailable",
    );
  });

  it("keeps an unavailable reason, and supplies one when it is blank", () => {
    expect(normalizeResult({ state: "unavailable", reason: "Not built" })).toEqual({
      state: "unavailable",
      reason: "Not built",
    });
    expect(normalizeResult({ state: "unavailable", reason: " " })).toEqual({
      state: "unavailable",
      reason: SOURCE_FAILED_REASON,
    });
  });

  it.each([[null], [undefined], ["data"], [{ state: "loading" }], [{}]])(
    "turns a malformed result (%j) into unavailable",
    (bad) => {
      expect(normalizeResult(bad).state).toBe("unavailable");
    },
  );
});

describe("formatAsOf", () => {
  const now = new Date(2026, 9, 1, 10, 30); // Oct 1, 10:30 AM local

  it("shows only the time for a timestamp from today", () => {
    expect(formatAsOf(new Date(2026, 9, 1, 2, 0).toISOString(), now)).toBe("as of 2:00 AM");
  });

  it("adds the date for a timestamp from another day", () => {
    expect(formatAsOf(new Date(2026, 8, 30, 2, 0).toISOString(), now)).toBe("as of Sep 30, 2:00 AM");
  });

  it("adds the year for a timestamp from another year", () => {
    expect(formatAsOf(new Date(2025, 9, 1, 2, 0).toISOString(), now)).toBe("as of Oct 1, 2025, 2:00 AM");
  });

  it("formatWhen gives feed entries a date when they are not from today", () => {
    expect(formatWhen(new Date(2026, 9, 1, 2, 45).toISOString(), now)).toBe("2:45 AM");
    expect(formatWhen(new Date(2026, 8, 30, 2, 45).toISOString(), now)).toBe("Sep 30, 2:45 AM");
  });
});
