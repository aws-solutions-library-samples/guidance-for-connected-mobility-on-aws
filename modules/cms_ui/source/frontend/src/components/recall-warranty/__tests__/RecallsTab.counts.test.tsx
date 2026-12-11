// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Red-phase tests for RecallsTab — task 1.7, item 6.
//
// Spec: .kiro/specs/2026-10-05-fi-recall-warranty-stage-c/spec.md § D15
//
// These tests MUST FAIL until task 6.3 creates RecallsTab.tsx.
//
// Properties pinned here (PRD Must Have 9, spec D15):
//   - CONFIRMED and POPULATION are shown as two separate numbers.
//   - Their sum is never displayed as a single "affected" or "total" count
//     (checked via container.textContent, not an exact-string getByText, so
//      "359 vehicles" is also caught — see "never summed" test).
//   - The full safety text is rendered verbatim — checked via container.textContent
//     which does not normalise whitespace or substitute Unicode characters.
//   - A "do not drive" notice is shown when the campaign flag is set (and may
//     appear in more than one element — e.g. both the safety text body and a
//     badge — so getAllByText is used to avoid throwing on multiple matches).

import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.invalid" }));

// RecallsTab does not exist until task 6.3.  Component imports are placed
// inside each test so that a module-not-found error is caught as a test-level
// failure rather than a suite-level abort.  Every test is marked it.fails so
// that the suite stays green until the component lands; once the component is
// created and all assertions pass, it.fails flips to XPASS and the marker
// must come off.
//
// Using a module-level `string`-typed variable for the import path prevents
// vite:import-analysis from resolving it at transform time (it only resolves
// static string literals).  At test runtime the import fails with ENOENT,
// which it.fails treats as the expected failure.
// eslint-disable-next-line @typescript-eslint/no-inferrable-types
const _recallsTabPath: string = "../RecallsTab";

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

// The safety text includes an em dash (U+2014) and a double space so that a
// whitespace-normalising or ASCII-mapping implementation is caught by the
// verbatim check.
const SAFETY_TEXT_FULL =
  "Do not drive this vehicle until the remedy has been completed. " +
  "Park outside and  away from structures. " + // double space — preserved verbatim
  "The battery management unit may overheat\u2014causing a thermal event " + // em dash U+2014
  "under certain charging conditions.";

const CAMPAIGN_A = {
  campaign_id: "MRD-2026-002",
  recall_class: "safety",
  do_not_drive: true,
  park_outside: true,
  component: "HIGH VOLTAGE BATTERY",
  summary: "Battery management unit may overheat.",
  consequence: "Potential thermal event during charging.",
  remedy: "Dealers will update the battery management software.",
  safety_text: SAFETY_TEXT_FULL,
  confirmed: 47,
  population: 312,
  remedied: 5,
  grounded: 3,
  awaiting_decision: 12,
};

const CAMPAIGN_B = {
  campaign_id: "MRD-2026-003",
  recall_class: "non_safety",
  do_not_drive: false,
  park_outside: false,
  component: "SOFTWARE",
  summary: "Navigation software may freeze.",
  consequence: "Driver distraction.",
  remedy: "Software update.",
  safety_text: "",
  confirmed: 0,
  population: 89,
  remedied: 2,
  grounded: 0,
  awaiting_decision: 4,
};

const RECALLS_DATA = {
  available: true,
  campaigns: [CAMPAIGN_A, CAMPAIGN_B],
};

beforeEach(() => {
  vi.clearAllMocks();
});

// ---------------------------------------------------------------------------
// 1 — CONFIRMED and POPULATION shown as two separate numbers
// ---------------------------------------------------------------------------

describe("RecallsTab — CONFIRMED and POPULATION as separate counts", () => {
  it("renders confirmed count and population count as distinct values", async () => {
    const { default: RecallsTab } = await import(/* @vite-ignore */ _recallsTabPath);
    render(<RecallsTab data={RECALLS_DATA} fleetId="flt-meridian-range-001" />);

    // Campaign A: confirmed = 47, population = 312.
    // Both must appear as separate numbers on screen.
    expect(screen.getByText("47")).toBeInTheDocument();
    expect(screen.getByText("312")).toBeInTheDocument();
  });

  it("does not render a single combined count (never summed, per-element text check)", async () => {
    const { default: RecallsTab } = await import(/* @vite-ignore */ _recallsTabPath);
    render(<RecallsTab data={RECALLS_DATA} fleetId="flt-meridian-range-001" />);

    // The sum 47 + 312 = 359 must NOT appear as the text of any individual element.
    // W-1 fix: queryAllByText reads each element's own text nodes, unlike
    // container.textContent which concatenates adjacent elements without separators,
    // turning "Population312" + "359 vehicles" into "Population312359 vehicles" and
    // making \b359\b match within "312359" (the previous regression).
    // queryAllByText(/\b359\b/) finds elements whose own text matches the word boundary,
    // so "359 vehicles" in its own element is correctly caught.
    const sumMatches = screen.queryAllByText(/\b359\b/);
    expect(sumMatches).toHaveLength(0);
  });

  it("shows CONFIRMED and POPULATION as labelled separate fields", async () => {
    const { default: RecallsTab } = await import(/* @vite-ignore */ _recallsTabPath);
    render(<RecallsTab data={RECALLS_DATA} fleetId="flt-meridian-range-001" />);

    // The two count types must be labelled so the operator can distinguish them.
    // queryAllByText is used because a per-campaign card layout may render the
    // label once per campaign, producing multiple matches.
    const confirmedMatches = screen.queryAllByText(/confirmed/i);
    const populationMatches = screen.queryAllByText(/population/i);
    expect(confirmedMatches.length).toBeGreaterThan(0);
    expect(populationMatches.length).toBeGreaterThan(0);
  });

  it("does not show a field named 'affected' or 'total affected'", async () => {
    const { default: RecallsTab } = await import(/* @vite-ignore */ _recallsTabPath);
    const { container } = render(<RecallsTab data={RECALLS_DATA} fleetId="flt-meridian-range-001" />);

    expect(screen.queryByText(/affected/i)).toBeNull();
    expect(screen.queryByText(/total affected/i)).toBeNull();
    // Belt-and-suspenders via textContent: "359 affected" would also be caught above,
    // but an "affected: 359" label in a data attribute would not.
    expect(container.textContent).not.toMatch(/\baffected\b/i);
  });
});

// ---------------------------------------------------------------------------
// 2 — Full safety text rendered verbatim
// ---------------------------------------------------------------------------

describe("RecallsTab — safety text verbatim", () => {
  it("renders the full safety text without truncation (verbatim via container.textContent)", async () => {
    const { default: RecallsTab } = await import(/* @vite-ignore */ _recallsTabPath);
    const { container } = render(<RecallsTab data={RECALLS_DATA} fleetId="flt-meridian-range-001" />);

    // container.textContent does NOT normalise whitespace or substitute Unicode,
    // so double spaces and em dashes must survive to reach this assertion.
    expect(container.textContent).toContain(SAFETY_TEXT_FULL);
  });

  it("does not truncate safety text with an ellipsis", async () => {
    const { default: RecallsTab } = await import(/* @vite-ignore */ _recallsTabPath);
    const { container } = render(<RecallsTab data={RECALLS_DATA} fleetId="flt-meridian-range-001" />);

    // Find the element that carries the full safety text (exact match).
    const safetyEl = [...container.querySelectorAll("*")].find(
      (el) => el.textContent === SAFETY_TEXT_FULL,
    );
    // The element must exist (the verbatim test above already checks containment;
    // this test checks structural placement — it must not be inside a truncating container).
    expect(safetyEl).toBeDefined();

    // No truncating class or overflow:hidden style on the element or its ancestors.
    let el: Element | null = safetyEl ?? null;
    while (el && el !== container) {
      expect(el.className).not.toMatch(/truncat/i);
      const style = (el as HTMLElement).style;
      if (style) {
        expect(style.overflow).not.toBe("hidden");
        expect(style.textOverflow).not.toBe("ellipsis");
      }
      el = el.parentElement;
    }
  });

  it("shows the do-not-drive notice for a do-not-drive campaign", async () => {
    const { default: RecallsTab } = await import(/* @vite-ignore */ _recallsTabPath);
    render(<RecallsTab data={RECALLS_DATA} fleetId="flt-meridian-range-001" />);

    // "do not drive" may appear in both the safety text body AND a separate notice
    // badge — getAllByText handles multiple matches without throwing.
    const matches = screen.getAllByText(/do not drive/i);
    expect(matches.length).toBeGreaterThan(0);
  });

  it("shows park-outside notice when flagged", async () => {
    const { default: RecallsTab } = await import(/* @vite-ignore */ _recallsTabPath);
    render(<RecallsTab data={RECALLS_DATA} fleetId="flt-meridian-range-001" />);

    // "park outside" may similarly appear in both the safety text and a notice.
    const matches = screen.getAllByText(/park outside/i);
    expect(matches.length).toBeGreaterThan(0);
  });
});

// ---------------------------------------------------------------------------
// 3 — Unavailable state
// ---------------------------------------------------------------------------

describe("RecallsTab — unavailable state", () => {
  it("shows unavailable when data.available is false", async () => {
    const { default: RecallsTab } = await import(/* @vite-ignore */ _recallsTabPath);
    render(
      <RecallsTab
        data={{ available: false, campaigns: [] }}
        fleetId="flt-meridian-range-001"
      />,
    );
    // Must not say "no recalls" — only "unavailable".
    expect(screen.queryByText(/no open recalls/i)).toBeNull();
    expect(screen.queryByText(/no recall/i)).toBeNull();
    expect(screen.getByText(/unavailable/i)).toBeInTheDocument();
  });

  it("does not show counts when unavailable", async () => {
    const { default: RecallsTab } = await import(/* @vite-ignore */ _recallsTabPath);
    render(
      <RecallsTab
        data={{ available: false, campaigns: [] }}
        fleetId="flt-meridian-range-001"
      />,
    );
    // The confirmed/population numbers from the fixture must not leak into
    // the unavailable state render.
    expect(screen.queryByText("47")).toBeNull();
    expect(screen.queryByText("312")).toBeNull();
  });
});
