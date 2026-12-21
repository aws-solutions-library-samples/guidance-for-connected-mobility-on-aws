// SPDX-License-Identifier: Apache-2.0
/**
 * issues/2026-10-01-cms-ig-capture-defects/ — staging trips store averages
 * above their max (MRDN0000000000013: 202,030 km/h over a 59.5 max) and distances
 * accrued across GPS jumps (13,412 km in 4.5 minutes). These are shown as
 * unavailable, not as numbers.
 */
import { describe, it, expect } from "vitest";
import { plausibleAverageSpeed, plausibleMaxSpeed, plausibleTripDistance, plausibleTripKm } from "../tripSpeed";

describe("plausibleAverageSpeed", () => {
  it("hides an average above the max — the live MRDN0000000000013 rows", () => {
    expect(plausibleAverageSpeed(202030.8, 59.5)).toBeNull();
    expect(plausibleAverageSpeed(162.3, 53.8)).toBeNull();
    expect(plausibleAverageSpeed(67.6, 60.6)).toBeNull();
  });

  it("keeps an average at or below the max", () => {
    expect(plausibleAverageSpeed(52.3, 62.9)).toBe(52.3);
    expect(plausibleAverageSpeed(59.5, 59.5)).toBe(59.5);
  });

  it("tolerates one-decimal rounding at the boundary", () => {
    expect(plausibleAverageSpeed(59.54, 59.5)).toBe(59.54);
  });

  it("keeps a plausible average when no max is known", () => {
    expect(plausibleAverageSpeed(40, undefined)).toBe(40);
    expect(plausibleAverageSpeed(40, 0)).toBe(40);
  });

  it("hides an implausible average even when no max is known (OEM1 rows)", () => {
    expect(plausibleAverageSpeed(54372000, 0)).toBeNull();
    expect(plausibleAverageSpeed(251, undefined)).toBeNull();
    expect(plausibleAverageSpeed(250, undefined)).toBe(250);
  });

  it("rejects non-numbers", () => {
    expect(plausibleAverageSpeed(undefined, 50)).toBeNull();
    expect(plausibleAverageSpeed(NaN, 50)).toBeNull();
    expect(plausibleAverageSpeed(-1, 50)).toBeNull();
  });
});

describe("plausibleTripDistance", () => {
  it("hides a distance accrued across a position jump", () => {
    // 13,412.77 km in 270,843 ms.
    expect(plausibleTripDistance(13412.77, 270843 / 60000)).toBeNull();
  });

  it("keeps a driveable distance", () => {
    expect(plausibleTripDistance(3.71, 270485 / 60000)).toBe(3.71);
  });

  it("keeps the distance when duration is unknown", () => {
    expect(plausibleTripDistance(12, 0)).toBe(12);
    expect(plausibleTripDistance(12, undefined)).toBe(12);
  });
});

describe("plausibleMaxSpeed", () => {
  it("keeps a real max and hides 0, missing and implausible values", () => {
    expect(plausibleMaxSpeed(59.5)).toBe(59.5);
    expect(plausibleMaxSpeed(0)).toBeNull();
    expect(plausibleMaxSpeed(undefined)).toBeNull();
    expect(plausibleMaxSpeed(300)).toBeNull();
  });
});

describe("plausibleTripKm (raw trip rows)", () => {
  it("hides the live jump row and keeps a real one", () => {
    expect(plausibleTripKm({ totalDistance: "13412.77", durationMs: "270843" })).toBeNull();
    expect(plausibleTripKm({ totalDistance: 3.71, durationMs: 270485 })).toBe(3.71);
  });
  it("falls back to distance and to duration in minutes", () => {
    expect(plausibleTripKm({ distance: 20, duration: 30 })).toBe(20);
    expect(plausibleTripKm({ distance: 2000, duration: 30 })).toBeNull();
  });
  it("missing distance is null, not 0", () => {
    expect(plausibleTripKm({})).toBeNull();
  });
});
