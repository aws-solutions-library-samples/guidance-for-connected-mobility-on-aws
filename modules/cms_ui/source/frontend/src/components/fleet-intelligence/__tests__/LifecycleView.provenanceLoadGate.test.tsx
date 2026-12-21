// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Red-phase tests for LifecycleView ProvenanceBadge load gate — T1.0 of spec
 * .kiro/specs/2026-10-26-fi-screens-fix-batch/tasks.md
 *
 * Encodes the acceptance criteria for T1.3:
 *   - While loading (authFetch pending), the four ProvenanceBadge call sites
 *     in CmsLifecycleView render ZERO badges.
 *   - After loading completes with provenance=null, all four badges render
 *     showing the "Provenance unknown" state.
 *
 * FAILS against current HEAD because:
 *   const provenance: ProvenanceValue = data?.provenance ?? null;
 *   ...
 *   <ProvenanceBadge provenance={provenance} variant="panel" />
 *
 * With data=null (loading), provenance=null → badge renders as
 * "Provenance unknown" (data-provenance="unknown").  Fix: wrap each badge in
 * `{!loading && <ProvenanceBadge ... />}`.
 *
 * After T1.3: badges are absent while loading; present (and showing unknown)
 * when loading=false and provenance=null.
 */

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { MemoryRouter } from "react-router-dom";

// ---------------------------------------------------------------------------
// Mocks — hoisted
// ---------------------------------------------------------------------------

vi.mock("../../../utils/authFetch", () => ({
  authFetch: vi.fn(),
}));

vi.mock("../../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
  isDemoMode: () => false,
}));

vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: true,
    isOperator: false,
    isViewer: false,
    isGuest: false,
    isConnectAgent: false,
    isEngineer: false,
    isDispatcher: false,
    canWrite: true,
    fleetIds: [],
  }),
}));

const mockNavigate = vi.fn();
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual<typeof import("react-router-dom")>(
    "react-router-dom"
  );
  return { ...actual, useNavigate: () => mockNavigate };
});

// ---------------------------------------------------------------------------
// Imports after vi.mock
// ---------------------------------------------------------------------------

import { authFetch } from "../../../utils/authFetch";
import { FleetFilterProvider } from "../../fleet-filter/FleetFilter";
import { LifecycleView } from "../LifecycleView";

const mockAuthFetch = vi.mocked(authFetch);

// ---------------------------------------------------------------------------
// Fixture helpers
// ---------------------------------------------------------------------------

function makeBaseResponse(provenance: string | null = null) {
  return {
    summary: {
      totalVehicles: 2,
      sellRecommendedCount: 1,
      sellSoonCount: 1,
      healthyCount: 0,
      insufficientDataCount: 0,
      tiresNeedReplacementCount: 0,
      avgMonthsToCrossover: 10.0,
      avgMonthlyDepreciation: 400,
      horizonMonths: 36,
    },
    fleetMonthlyTrend: [
      { yearMonth: "2026-09", avgMaintenance: 300, vehicleCount: 2 },
    ],
    rows: [
      {
        vehicleId: "VEH-PG-001",
        vin: "MRDAZ01S0SR03752P",
        fleetId: "flt-prov-001",
        make: "Meridian",
        model: "Range",
        year: 2023,
        purchasePrice: 55000,
        seriesLengthMonths: 12,
        crossoverMonth: "2027-04",
        monthsUntilCrossover: 10,
        rSquared: 0.81,
        rSquaredMeaningful: true,
        currentMonthlyMaintenance: 310,
        monthlyDepreciation: 400,
        tireStatus: "healthy" as const,
        tirePositions: [],
        provenance: "simulated" as const,
      },
    ],
    provenance: provenance,
  };
}

function renderLifecycle() {
  return render(
    <MemoryRouter>
      <FleetFilterProvider>
        <LifecycleView />
      </FleetFilterProvider>
    </MemoryRouter>
  );
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("LifecycleView — ProvenanceBadge load gate (T1.3)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
  });

  it("zero_provenance_badges_while_loading", async () => {
    // RED: current code renders the badge with provenance=null during loading.
    // ProvenanceBadge(null) → key="unknown" → renders "Provenance unknown" badge
    // with data-provenance="unknown".
    //
    // After T1.3: badges are wrapped in {!loading && ...}, so no badge renders
    // while authFetch is pending.
    //
    // We hold authFetch in a pending state (never resolves) to observe the
    // loading phase.
    let resolvePromise!: () => void;
    const pendingPromise = new Promise<Response>((resolve) => {
      resolvePromise = () =>
        resolve({
          ok: true,
          status: 200,
          json: () => Promise.resolve(makeBaseResponse(null)),
        } as unknown as Response);
    });
    mockAuthFetch.mockReturnValueOnce(pendingPromise);

    renderLifecycle();

    // Small delay to let the component reach its loading state
    // (authFetch called but not yet resolved)
    await new Promise((r) => setTimeout(r, 0));

    // While loading, NO provenance badges should be rendered.
    // Provenance badges use data-provenance="unknown" (for null provenance).
    // FAILS with current code: 4 badges with data-provenance="unknown" are in DOM.
    const badges = document.querySelectorAll("[data-provenance]");
    expect(badges).toHaveLength(0);

    // Clean up: resolve the promise so the component doesn't log errors
    resolvePromise();
  });

  it("four_provenance_unknown_badges_after_load_with_null_provenance", async () => {
    // PASSES with or without T1.3: once loading is complete with provenance=null,
    // all 4 badge sites render "Provenance unknown".
    //
    // This test encodes the contract that a loaded null provenance is STILL shown
    // (it is a valid "unknown" state, not a hide-the-badge state).
    mockAuthFetch.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: () => Promise.resolve(makeBaseResponse(null)),
    } as unknown as Response);

    renderLifecycle();

    // Wait for data to load
    await waitFor(() => {
      expect(screen.getByText("VEH-PG-001")).toBeInTheDocument();
    });

    // After loading, 4 ProvenanceBadge sites render (Zone 1 header, Zone 2a
    // donut, Zone 2b histogram, Zone 2c trend).  Each renders the "unknown"
    // badge when provenance is null.
    const unknownBadges = document.querySelectorAll('[data-provenance="unknown"]');
    expect(unknownBadges.length).toBeGreaterThanOrEqual(4);
  });

  it("zero_badges_while_loading_via_provenance_attribute_count", async () => {
    // A variation of the first test using a resolving promise but checking
    // the badge count immediately before the response settles.
    //
    // We use a delayed resolution to catch the loading window.
    let resolveResponse!: () => void;
    const delayedPromise = new Promise<Response>((resolve) => {
      resolveResponse = () =>
        resolve({
          ok: true,
          status: 200,
          json: () => Promise.resolve(makeBaseResponse(null)),
        } as unknown as Response);
    });
    mockAuthFetch.mockReturnValueOnce(delayedPromise);

    const { container } = renderLifecycle();

    // Yield to let the useEffect run and set loading=true
    await new Promise((r) => setTimeout(r, 0));

    // During loading, check for any element with data-testid matching
    // "provenance-badge-*" (the pattern used by ProvenanceBadge.tsx).
    // FAILS with current code: 4 badges present.
    // PASSES after T1.3: 0 badges present during loading.
    const provBadges = container.querySelectorAll('[data-testid^="provenance-badge-"]');
    expect(provBadges).toHaveLength(0);

    // Resolve to avoid unhandled promise rejection
    resolveResponse();
  });
});
