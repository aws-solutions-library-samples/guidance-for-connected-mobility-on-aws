// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// OTA management screen labels must name only the fictional brand,
// never a real carmaker. (issue 2026-12-08-carmaker-names-in-ui-copy)
//
// Pattern follows src/components/fleets/__tests__/fleet-details-brand-copy.test.tsx.

import React from "react";
import { render, screen, act, fireEvent } from "@testing-library/react";
import { describe, expect, it, beforeEach, vi } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import OTAManagement from "../OTAManagement";

// Real carmakers including those previously hardcoded in OTAManagement.tsx;
// whole words, any case. Copied from fleet-details-brand-copy.test.tsx and
// extended with gm and autopilot.
const REAL_BRANDS =
  /\b(ford|tesla|autonomic|toyota|honda|chevrolet|rivian|bmw|mercedes|volkswagen|hyundai|kia|nissan|stellantis|gm|autopilot)\b/i;

// Real model names previously hardcoded in OTAManagement.tsx.
const REAL_MODELS =
  /\b(R1T|R1S|Silverado|Model [3SXY]|F-150|E-Transit|Mach-E)\b/i;

beforeEach(() => {
  window.scrollTo = vi.fn() as unknown as typeof window.scrollTo;
});

describe("OTAManagement brand copy", () => {
  // ── Positive controls ─────────────────────────────────────────────────────

  it("positive control: old Rivian R1T label matches REAL_BRANDS", () => {
    expect("VIN123456789 - Rivian R1T (v2.4.1)").toMatch(REAL_BRANDS);
  });

  it("positive control: Tesla Model Y matches REAL_MODELS", () => {
    expect("Tesla Model Y").toMatch(REAL_MODELS);
  });

  // ── Render: table rows always in DOM ─────────────────────────────────────

  it("rendered output names only the fictional brand — not a real carmaker (table + modal + dropdowns)", async () => {
    const { container } = render(<OTAManagement />);

    // The otaUpdates table renders vehicleModel values directly in the DOM.
    // After the rename these are "Meridian Trailwind" and "Meridian Azimuth".
    // Anti-vacuity: at least "Meridian Trailwind" must be present so an
    // empty render cannot pass by accident.
    expect(container.textContent).toContain("Meridian Trailwind");
    expect(container.textContent).not.toMatch(REAL_BRANDS);
    expect(container.textContent).not.toMatch(REAL_MODELS);

    // ── Open the Schedule OTA Update modal ───────────────────────────────
    fireEvent.click(screen.getByRole("button", { name: /Schedule OTA Update/i }));
    // Modal is portaled to document.body in Cloudscape.
    await screen.findByRole("dialog");
    expect(document.body.textContent).not.toMatch(REAL_BRANDS);
    expect(document.body.textContent).not.toMatch(REAL_MODELS);

    // ── Open the update-package Select dropdown ───────────────────────────
    // availableUpdates includes "Driver Assist v4.5.2" (was "Autopilot v4.5.2").
    const selectW = createWrapper(document.body).findSelect();
    expect(selectW).not.toBeNull();
    await act(async () => selectW!.openDropdown());
    expect(document.body.textContent).not.toMatch(REAL_BRANDS);
    // Also check the actual rendered option labels via test-utils so the
    // check reaches the portaled option text (document.body.textContent
    // may not include it in jsdom).
    const updateOptions = (selectW!.findDropdown()?.findOptions() ?? []).map(
      (o) => o.getElement().textContent ?? "",
    );
    expect(updateOptions.join(" ")).not.toMatch(REAL_BRANDS);

    // ── Open the vehicles Multiselect dropdown ────────────────────────────
    // vehicleOptions labels: "VIN123456789 - Meridian Trailwind (v2.4.1)",
    // "VIN987654321 - Halcyon Stratus (v2.3.8)",
    // "VIN456789123 - Meridian Azimuth (v1.9.2)",
    // "VIN111222333 - Meridian Windrose (v2024.20.9)".
    const multiselectW = createWrapper(document.body).findMultiselect();
    expect(multiselectW).not.toBeNull();
    await act(async () => multiselectW!.openDropdown());
    expect(document.body.textContent).not.toMatch(REAL_BRANDS);
    expect(document.body.textContent).not.toMatch(REAL_MODELS);
    // Anti-vacuity with open dropdowns: fictional vehicle label is present.
    expect(document.body.textContent).toContain("Meridian Trailwind");
  });
});
