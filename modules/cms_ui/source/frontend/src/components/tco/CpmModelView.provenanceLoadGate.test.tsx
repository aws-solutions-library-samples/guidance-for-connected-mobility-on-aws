// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * T1.4 audit test for CpmModelView (was CpmOemView) — ProvenanceBadge load gate.
 *
 * Found AFFECTED during the T1.4 audit: the panel-level ProvenanceBadge in
 * the Container header description renders during loading with
 * `panelProvenance = null`, showing "Provenance unknown" before data arrives.
 *
 * Fix applied: `{!loading && <ProvenanceBadge provenance={panelProvenance} variant="panel" />}`
 *
 * Mutation: restoring the unguarded form causes this test to FAIL.
 * Mutation record in decisions.md § "T1.4 ProvenanceBadge consumer audit".
 */

import React from "react";
import { render, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

// ---------------------------------------------------------------------------
// Mocks
// ---------------------------------------------------------------------------

vi.mock("../../utils/authFetch", () => ({
  authFetch: vi.fn(),
}));

vi.mock("../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
}));

import { authFetch } from "../../utils/authFetch";
import { CpmModelView } from "./CpmModelView";

const mockAuthFetch = vi.mocked(authFetch);

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("CpmModelView — ProvenanceBadge load gate (T1.4)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("no_provenance_badge_while_fetch_is_in_flight", async () => {
    // Hold the fetch in-flight so we can observe the loading state.
    let resolveResponse!: () => void;
    const pendingPromise = new Promise<Response>((resolve) => {
      resolveResponse = () =>
        resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              groupBy: "model" as const,
              data: [{ group: "TestModel", cpm: 0.123, totalCost: 5000, totalMiles: 40000, vehicleCount: 10 }],
              provenance: "derived",
            }),
        } as unknown as Response);
    });
    mockAuthFetch.mockReturnValueOnce(pendingPromise);

    const { container } = render(<CpmModelView />);

    // Yield to let the useEffect fire and set loading=true
    await new Promise((r) => setTimeout(r, 0));

    // During loading, the panel-level badge must NOT be present.
    // FAILS without the !loading guard because panelProvenance=null renders "Provenance unknown".
    const provBadges = container.querySelectorAll('[data-testid^="provenance-badge-"]');
    expect(provBadges).toHaveLength(0);

    // Clean up
    resolveResponse();
  });

  it("badge_appears_after_fetch_resolves_with_non_simulated_provenance", async () => {
    // After data arrives with provenance="derived", the panel badge renders.
    mockAuthFetch.mockResolvedValueOnce({
      ok: true,
      json: () =>
        Promise.resolve({
          groupBy: "model" as const,
          data: [{ group: "TestModel", cpm: 0.123, totalCost: 5000, totalMiles: 40000, vehicleCount: 10 }],
          provenance: "derived",
        }),
    } as unknown as Response);

    const { container } = render(<CpmModelView />);

    await waitFor(() => {
      // Data loaded — the panel badge should now render (provenance="derived")
      const badge = container.querySelector('[data-provenance="derived"]');
      expect(badge).not.toBeNull();
    });
  });

  it("mutation_guard_documented", () => {
    // Mutation evidence lives in decisions.md (T1.4 entry for CpmOemView, now CpmModelView).
    // Stub removed — see review-g1-cycle1.md Suggestion S1.
  });
});
