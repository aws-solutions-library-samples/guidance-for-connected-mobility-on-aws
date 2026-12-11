// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * vehicleFormat.test.ts — S2.1 red tests for vehicleFormat.ts.
 *
 * Module:   src/components/screens/vehicles/vehicleFormat.ts  (created by S3.1)
 *
 * Expected exports (all must be named exactly as listed below — S3.1 builds to these):
 *   formatOdometer(value: number | null): string
 *     → Math.floor + en-US grouping + " mi"; null → "No reading yet"; 0 → "0 mi"
 *   formatBatteryCharge(value: number | null): string
 *     → one decimal max + "%"; null → "No reading yet"; 0 → "0%" (real-0 positive control)
 *   formatBatteryHealth(value: number | null): string
 *     → one decimal max + "%"; null → "No reading yet"
 *   formatBatteryAge(value: number | null): string
 *     → integer + " days"; null → "No reading yet"
 *   formatUsage(fleetType: string | null): string
 *     → "Rental" | "Delivery" | "Field service" | "Public" | "City" | "Not recorded"
 *     Note: "field" and "field_service" both → "Field service"
 *   formatConnectionType(connectionType: string | null): string
 *     → "Onboard device" | "Carmaker cloud feed" | "Not recorded"
 *
 * Contract: every contract case in vehicle-record-contract.json renders
 * without the words "ADP" or "generated" (case-insensitive).
 *
 * Verify: `npx vitest run src/components/screens/vehicles/__tests__/vehicleFormat.test.ts`
 * Expected red: "Cannot find module '../vehicleFormat'" until S3.1 creates it.
 */

import { describe, expect, it } from "vitest";

// This import fails until S3.1 creates src/components/screens/vehicles/vehicleFormat.ts
import {
  formatOdometer,
  formatBatteryCharge,
  formatBatteryHealth,
  formatBatteryAge,
  formatUsage,
  formatConnectionType,
} from "../vehicleFormat";

// ---------------------------------------------------------------------------
// formatOdometer
// ---------------------------------------------------------------------------

describe("formatOdometer", () => {
  it("formats a positive float as Math.floor + en-US grouping + ' mi'", () => {
    // contract: record_onboard_live.body.values.odometer.value = 21406.7
    expect(formatOdometer(21406.7)).toBe("21,406 mi");
  });

  it("formats integer odometer correctly", () => {
    expect(formatOdometer(1000)).toBe("1,000 mi");
  });

  it("formats zero odometer as '0 mi' — real 0 is shown, not 'No reading yet'", () => {
    // positive control for real-0 handling
    expect(formatOdometer(0)).toBe("0 mi");
  });

  it("returns 'No reading yet' for null", () => {
    // contract: record_no_snapshot.body.values.odometer.value = null
    expect(formatOdometer(null)).toBe("No reading yet");
  });
});

// ---------------------------------------------------------------------------
// formatBatteryCharge — critical: real 0 must print "0%", not "No reading yet"
// ---------------------------------------------------------------------------

describe("formatBatteryCharge", () => {
  it("formats a positive float as one decimal max + '%'", () => {
    expect(formatBatteryCharge(91.5)).toBe("91.5%");
  });

  it("rounds to one decimal: 91.56 → '91.6%' (A-S8: one decimal max, not toFixed(2))", () => {
    expect(formatBatteryCharge(91.56)).toBe("91.6%");
  });

  it("formats an integer charge as percentage with no trailing decimal", () => {
    expect(formatBatteryCharge(50)).toBe("50%");
  });

  it("real-0 positive control: formats 0 as '0%', not 'No reading yet'", () => {
    // contract: record_onboard_live.body.values.batteryCharge.value = 0
    // Design G8-D16: "A real 0 prints 0."
    expect(formatBatteryCharge(0)).toBe("0%");
    // Confirm it is NOT the null-placeholder
    expect(formatBatteryCharge(0)).not.toBe("No reading yet");
    expect(formatBatteryCharge(0)).not.toBe("");
  });

  it("returns 'No reading yet' for null", () => {
    // contract: record_no_snapshot.body.values.batteryCharge.value = null
    expect(formatBatteryCharge(null)).toBe("No reading yet");
  });
});

// ---------------------------------------------------------------------------
// formatBatteryHealth
// ---------------------------------------------------------------------------

describe("formatBatteryHealth", () => {
  it("formats health as one decimal max + '%'", () => {
    // contract: record_onboard_live.body.values.batteryHealth.value = 91.5
    expect(formatBatteryHealth(91.5)).toBe("91.5%");
  });

  it("formats a round health value with no trailing decimal", () => {
    expect(formatBatteryHealth(100)).toBe("100%");
  });

  it("real-0 positive control: formats 0 as '0%', not 'No reading yet'", () => {
    expect(formatBatteryHealth(0)).toBe("0%");
    expect(formatBatteryHealth(0)).not.toBe("No reading yet");
  });

  it("returns 'No reading yet' for null", () => {
    expect(formatBatteryHealth(null)).toBe("No reading yet");
  });
});

// ---------------------------------------------------------------------------
// formatBatteryAge
// ---------------------------------------------------------------------------

describe("formatBatteryAge", () => {
  it("formats age as integer + ' days'", () => {
    // contract: record_onboard_live.body.values.batteryAge.value = 412
    expect(formatBatteryAge(412)).toBe("412 days");
  });

  it("real-0 positive control: formats 0 as '0 days', not 'No reading yet'", () => {
    expect(formatBatteryAge(0)).toBe("0 days");
    expect(formatBatteryAge(0)).not.toBe("No reading yet");
  });

  it("returns 'No reading yet' for null", () => {
    expect(formatBatteryAge(null)).toBe("No reading yet");
  });
});

// ---------------------------------------------------------------------------
// formatUsage
// ---------------------------------------------------------------------------

describe("formatUsage", () => {
  it("'rental' → 'Rental'", () => {
    // contract: record_onboard_live.body.identity.fleetType = "rental"
    expect(formatUsage("rental")).toBe("Rental");
  });

  it("'delivery' → 'Delivery'", () => {
    // contract: record_no_snapshot.body.identity.fleetType = "delivery"
    expect(formatUsage("delivery")).toBe("Delivery");
  });

  it("'field' → 'Field service'", () => {
    // contract: record_onboard_last.body.identity.fleetType = "field"
    expect(formatUsage("field")).toBe("Field service");
  });

  it("'field_service' → 'Field service'", () => {
    expect(formatUsage("field_service")).toBe("Field service");
  });

  it("'public' → 'Public'", () => {
    // contract: record_cloud_feed.body.identity.fleetType = "public"
    expect(formatUsage("public")).toBe("Public");
  });

  it("'city' → 'City'", () => {
    // contract: record_cloud_nothing_yet.body.identity.fleetType = "city"
    expect(formatUsage("city")).toBe("City");
  });

  it("null → 'Not recorded'", () => {
    expect(formatUsage(null)).toBe("Not recorded");
  });
});

// ---------------------------------------------------------------------------
// formatConnectionType
// ---------------------------------------------------------------------------

describe("formatConnectionType", () => {
  it("'onboard' → 'Onboard device'", () => {
    // contract: record_onboard_live.body.identity.connectionType = "onboard"
    expect(formatConnectionType("onboard")).toBe("Onboard device");
  });

  it("'cloud' → 'Carmaker cloud feed'", () => {
    // contract: record_cloud_feed.body.identity.connectionType = "cloud"
    expect(formatConnectionType("cloud")).toBe("Carmaker cloud feed");
  });

  it("null → 'Not recorded'", () => {
    expect(formatConnectionType(null)).toBe("Not recorded");
  });
});

// ---------------------------------------------------------------------------
// "ADP" and "generated" prohibition — no format output may contain either word
// ---------------------------------------------------------------------------

describe("no 'ADP' or 'generated' in format outputs (spec G8-D16)", () => {
  const allOutputs: string[] = [
    formatOdometer(21406.7),
    formatOdometer(0),
    formatOdometer(null),
    formatBatteryCharge(0),
    formatBatteryCharge(91.5),
    formatBatteryCharge(null),
    formatBatteryHealth(91.5),
    formatBatteryHealth(null),
    formatBatteryAge(412),
    formatBatteryAge(null),
    formatUsage("rental"),
    formatUsage("delivery"),
    formatUsage("field"),
    formatUsage("public"),
    formatUsage("city"),
    formatUsage(null),
    formatConnectionType("onboard"),
    formatConnectionType("cloud"),
    formatConnectionType(null),
  ];

  it("none of the format outputs contain 'ADP' (case-insensitive)", () => {
    for (const output of allOutputs) {
      expect(output.toLowerCase()).not.toContain("adp");
    }
  });

  it("none of the format outputs contain 'generated' (case-insensitive)", () => {
    for (const output of allOutputs) {
      expect(output.toLowerCase()).not.toContain("generated");
    }
  });
});
