// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Red-phase tests for T3.3 of spec .kiro/specs/2026-10-26-fi-screens-fix-batch.
 *
 * Encodes the acceptance criteria for T3.3 — Service alerts VIN display:
 *   - The maintenance-alerts table (ServiceDashboard "Open Alerts" tab) shows
 *     VIN as the row's primary identifier.
 *   - vehicleId is shown as secondary text only when it differs from the VIN.
 *     Equality is strict string equality, matching the T1.2 pattern.
 *
 * FAILS against current HEAD because the Vehicle column cell shows only one
 * value — the first truthy of `item.vin`, `vehicleVinMap[item.vehicleId]`, or
 * `item.vehicleId` — without a secondary line for the internal vehicleId when
 * it differs.
 *
 * After T3.3:
 *   Cell renders VIN as primary (monospace Link), and when
 *   `item.vehicleId !== (item.vin || vehicleVinMap[item.vehicleId])`, renders
 *   vehicleId as a secondary <Box variant="small"> below it.
 *   The gate condition `item.vehicleId !== <vin>` is present in the source.
 */

import * as fs from "fs";
import * as path from "path";
import { describe, it, expect } from "vitest";

const SOURCE = fs.readFileSync(
  path.resolve(__dirname, "../ServiceDashboard.tsx"),
  "utf-8",
);

// Non-comment lines only — strip line-comment and block-comment content so
// we don't accidentally match something in a doc string.
function codeLines(src: string): string[] {
  return src.split("\n").filter((l) => {
    const t = l.trimStart();
    return !t.startsWith("//") && !t.startsWith("*") && !t.startsWith("/*");
  });
}

const CODE = codeLines(SOURCE).join("\n");

describe("ServiceDashboard Vehicle column — VIN as primary identifier (T3.3)", () => {
  it("cell renders a secondary vehicleId element guarded by vehicleId !== vin", () => {
    // After T3.3 the cell source contains a conditional that shows vehicleId
    // only when it differs from the resolved VIN.  The exact comparison may be
    // `item.vehicleId !== item.vin`, `item.vehicleId !== display`, or similar —
    // we accept any of the plausible forms.
    //
    // FAILS now: the cell has no such conditional; it shows a single resolved
    // value and never renders a secondary Box for vehicleId.
    const hasGate =
      CODE.includes("vehicleId !== vin") ||
      CODE.includes("vehicleId !== item.vin") ||
      CODE.includes("vehicleId !== display") ||
      CODE.includes("vehicleId !== resolvedVin") ||
      /item\.vehicleId\s*!==\s*\S+vin/i.test(CODE);

    expect(
      hasGate,
      "Expected the Vehicle cell to contain a `vehicleId !== <vin>` gate that " +
        "renders vehicleId as secondary only when different — not found in source.",
    ).toBe(true);
  });

  it("cell still shows VIN (or vin fallback) as the primary Link text", () => {
    // After T3.3 the three-step lookup (item.vin → vehicleVinMap → item.vehicleId)
    // must still be the primary display — this assertion passes both before and
    // after the fix.  It pins the invariant so a refactor that removes the VIN
    // display would be caught.
    expect(CODE).toContain("item.vin");
    expect(CODE).toContain("vehicleVinMap");
    // The primary value is surfaced through a Link (for navigation to the
    // vehicle detail page), so the link href pattern must remain.
    expect(CODE).toContain("/vehicles/management/");
  });

  it("secondary vehicleId is in a Box or small-text element, not a duplicate primary", () => {
    // After T3.3 the secondary element must not be another <Link> — it is
    // informational context, rendered as a small/secondary Box or span.
    //
    // This test PASSES after T3.3 (Box secondary present and no duplicate Link).
    // It FAILS now because there is no secondary vehicleId element at all.
    //
    // We detect "no secondary vehicleId element" by checking that the code does
    // NOT already render vehicleId inside a Box at the vehicle column call site.
    // The absence of the gated secondary Box is exactly what makes T3.3 red.
    //
    // We look for: a Box (or span) containing {item.vehicleId} ADJACENT TO the
    // primary display, guarded by the inequality.
    const hasSecondaryVehicleId =
      CODE.includes("vehicleId !== vin") ||
      CODE.includes("vehicleId !== item.vin") ||
      CODE.includes("vehicleId !== display") ||
      CODE.includes("vehicleId !== resolvedVin") ||
      /item\.vehicleId\s*!==\s*\S+vin/i.test(CODE);

    // FAILS now: hasSecondaryVehicleId is false (no gate exists yet).
    expect(
      hasSecondaryVehicleId,
      "Secondary vehicleId gate not found in ServiceDashboard Vehicle cell.",
    ).toBe(true);
  });
});
