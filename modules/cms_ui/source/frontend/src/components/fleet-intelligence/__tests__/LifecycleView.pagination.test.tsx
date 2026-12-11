// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Red-phase tests for LifecycleView pagination — T1.0 of spec
 * .kiro/specs/2026-10-26-fi-screens-fix-batch/tasks.md
 *
 * ALL tests in this file FAIL against current HEAD because the Zone 3 vehicle
 * table renders all rows with no pagination.  These tests encode the acceptance
 * criteria for T1.1 (add useCollection pagination with pageSize=25).
 *
 * Expected failures (red phase):
 *   - shows_only_25_rows_on_page_1: current code has all 150 in DOM
 *   - page_2_shows_rows_25_to_49: current code has no pagination control
 *   - property_filter_narrows_visible_set: no filter control exists yet
 */

import React from "react";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { PropertyFilterWrapper } from "@cloudscape-design/components/test-utils/dom";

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

function makeRow(index: number) {
  return {
    vehicleId: `VEH-${String(index).padStart(3, "0")}`,
    vin: `MRDAZ0${String(index).padStart(13, "0")}`,
    fleetId: "flt-pag-001",
    make: "Meridian",
    model: "Range",
    year: 2023,
    purchasePrice: 60000,
    seriesLengthMonths: 14,
    crossoverMonth: "2027-06",
    monthsUntilCrossover: 21,
    rSquared: 0.87,
    rSquaredMeaningful: true,
    currentMonthlyMaintenance: 320,
    monthlyDepreciation: 500,
    tireStatus: "healthy" as const,
    tirePositions: [],
    provenance: "simulated" as const,
  };
}

const ROWS_150 = Array.from({ length: 150 }, (_, i) => makeRow(i));

const PAGINATED_RESPONSE = {
  summary: {
    totalVehicles: 150,
    sellRecommendedCount: 60,
    sellSoonCount: 40,
    healthyCount: 40,
    insufficientDataCount: 10,
    tiresNeedReplacementCount: 5,
    avgMonthsToCrossover: 14.3,
    avgMonthlyDepreciation: 483.33,
    horizonMonths: 36,
  },
  fleetMonthlyTrend: [],
  rows: ROWS_150,
  provenance: "simulated",
};

function mockFetchSuccess(data = PAGINATED_RESPONSE) {
  mockAuthFetch.mockResolvedValueOnce({
    ok: true,
    status: 200,
    json: () => Promise.resolve(data),
  } as unknown as Response);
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

describe("LifecycleView — Zone 3 pagination (T1.1)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
  });

  it("shows_only_25_rows_on_page_1_of_150", async () => {
    // RED: current code has no pagination, renders all 150 rows.
    // After T1.1: useCollection with pageSize=25 renders only 25.
    mockFetchSuccess();
    renderLifecycle();

    await waitFor(() => {
      // Row 0 must be visible (first page)
      expect(screen.getByText("VEH-000")).toBeInTheDocument();
    });

    // Row 24 is the last row on page 1 (0-indexed, page size 25)
    expect(screen.getByText("VEH-024")).toBeInTheDocument();

    // Row 25 is on page 2 — must NOT be in DOM on page 1.
    // FAILS with current code: all 150 rows are in the DOM.
    expect(screen.queryByText("VEH-025")).not.toBeInTheDocument();
  });

  it("page_2_shows_rows_25_to_49_after_next_click", async () => {
    // RED: current code has no pagination control; clicking "next" does nothing.
    // After T1.1: clicking the Cloudscape Pagination next-page button
    // replaces rows 0-24 with rows 25-49.
    // T1.0 Accept #3: "Next cycles 6 pages" — loop asserts all 6 pages reachable,
    // ending with the next button disabled on page 6.
    mockFetchSuccess();
    renderLifecycle();

    await waitFor(() => {
      expect(screen.getByText("VEH-000")).toBeInTheDocument();
    });

    // Find and click the "next page" button.
    // Cloudscape Pagination renders a button with aria-label "next page".
    const nextButton = screen.queryByLabelText(/next page/i);
    // FAILS with current code: no pagination control exists → nextButton is null.
    expect(nextButton).not.toBeNull();
    if (nextButton) {
      // Page 2: rows 25-49
      fireEvent.click(nextButton);
      await waitFor(() => {
        expect(screen.getByText("VEH-025")).toBeInTheDocument();
      });
      expect(screen.queryByText("VEH-000")).not.toBeInTheDocument();

      // Pages 3-6 (each click advances one page; 150 rows / 25 per page = 6 pages total).
      const remainingPages = [
        { first: "VEH-050", last: "VEH-074", absent: "VEH-025" },
        { first: "VEH-075", last: "VEH-099", absent: "VEH-050" },
        { first: "VEH-100", last: "VEH-124", absent: "VEH-075" },
        { first: "VEH-125", last: "VEH-149", absent: "VEH-100" },
      ];
      for (const { first, last, absent } of remainingPages) {
        fireEvent.click(nextButton);
        await waitFor(() => {
          expect(screen.getByText(first)).toBeInTheDocument();
        });
        expect(screen.getByText(last)).toBeInTheDocument();
        expect(screen.queryByText(absent)).not.toBeInTheDocument();
      }

      // On page 6 (final page), the next-page button must be disabled.
      expect(nextButton).toBeDisabled();
    }
  });

  it("page_1_covers_exactly_25_rows_matching_page_size", async () => {
    // RED: current code renders 150 rows on "page 1".
    // After T1.1: exactly 25 rows from VEH-000 to VEH-024.
    mockFetchSuccess();
    renderLifecycle();

    await waitFor(() => {
      expect(screen.getByText("VEH-000")).toBeInTheDocument();
    });

    // Count vehicleId cells: each row contributes exactly one vehicleId text.
    // With 150 rows in DOM, there would be 150 VEH-NNN texts.
    // With pagination (page size 25), exactly 25.
    //
    // A simple proxy: row 26 (VEH-025) must not be in the DOM.
    expect(screen.queryByText("VEH-025")).not.toBeInTheDocument();
  });

  it("property_filter_narrows_visible_rows", async () => {
    // After T1.1: typing a VIN into the PropertyFilter and confirming the token
    // must narrow the table to only the row whose VIN matches.
    mockFetchSuccess();
    renderLifecycle();

    await waitFor(() => {
      expect(screen.getByText("VEH-000")).toBeInTheDocument();
    });

    // Find the Cloudscape PropertyFilter component.
    // PropertyFilterWrapper.rootSelector is a CSS class name (no leading dot);
    // querySelector needs the dot prefix.
    const propertyFilterEl = document.querySelector<HTMLElement>(`.${PropertyFilterWrapper.rootSelector}`);
    expect(propertyFilterEl).not.toBeNull();
    const pfWrapper = new PropertyFilterWrapper(propertyFilterEl!);

    // Row 50's VIN: "MRDAZ0" + "0000000000050" = "MRDAZ00000000000050".
    // The free-text ':' (contains) operator matches only row 50 across all 150 rows.
    const targetVin = `MRDAZ0${String(50).padStart(13, "0")}`; // MRDAZ00000000000050

    // Focus the input, type the VIN to open the dropdown with the entered-text option.
    pfWrapper.focus();
    pfWrapper.setInputValue(targetVin);

    // Wait for the dropdown to show the "entered text" option, then select it.
    // The entered text option is always the first item (index 1, 1-based) in the
    // PropertyFilter dropdown when no property or operator has been typed.
    await waitFor(() => {
      expect(pfWrapper.findEnteredTextOption()).not.toBeNull();
    });
    // selectSuggestion fires mouseup on the option at the given 1-based index,
    // which triggers Cloudscape's onSelectItem → onOptionClick → PropertyFilter's
    // handleSelected → createToken → useCollection re-filters rows.
    pfWrapper.selectSuggestion(1);

    // After filtering: VEH-050 (matching row) is in the DOM; VEH-000 is not.
    await waitFor(() => {
      expect(screen.getByText("VEH-050")).toBeInTheDocument();
    });
    expect(screen.queryByText("VEH-000")).not.toBeInTheDocument();
  });
});
