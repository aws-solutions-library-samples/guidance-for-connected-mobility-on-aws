// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Red-phase tests for LifecycleView VIN de-duplication — T1.0 of spec
 * .kiro/specs/2026-10-26-fi-screens-fix-batch/tasks.md
 *
 * Encodes the acceptance criteria for T1.2:
 *   - When vehicleId === vin, the VIN appears in the cell exactly once
 *     (vehicleId text only; no secondary <Box> repeating the same string).
 *   - When vehicleId !== vin, both strings appear in the cell.
 *
 * FAILS against current HEAD because the Vehicle cell always renders both
 * `row.vehicleId` and `row.vin` regardless of whether they are equal:
 *
 *   {row.vehicleId}
 *   <Box variant="small">{row.vin}</Box>   ← always rendered, even when equal
 *
 * After T1.2:
 *   {row.vehicleId}
 *   {row.vehicleId !== row.vin && <Box variant="small">{row.vin}</Box>}
 */

import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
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
// Fixture constants
// The VIN value is chosen to be unambiguous in the DOM — 17-char NHTSA format
// not appearing elsewhere in the response.
// ---------------------------------------------------------------------------

/** vehicleId === vin — the "equal" case the fix must deduplicate */
const EQUAL_VID = "VEH-DUPTEST00001";
const EQUAL_VIN = "VEH-DUPTEST00001"; // same string

/** vehicleId !== vin — the "different" case that must still show both */
const DIFF_VID = "VEH-DIFFTEST0001";
const DIFF_VIN = "MRDAZ01S0SR03752A"; // distinct string

function makeDeduplicatedResponse() {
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
    fleetMonthlyTrend: [],
    rows: [
      {
        vehicleId: EQUAL_VID,
        vin: EQUAL_VIN, // identical
        fleetId: "flt-vin-001",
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
      {
        vehicleId: DIFF_VID,
        vin: DIFF_VIN, // different
        fleetId: "flt-vin-001",
        make: "Meridian",
        model: "Compact",
        year: 2022,
        purchasePrice: 45000,
        seriesLengthMonths: 18,
        crossoverMonth: "2027-08",
        monthsUntilCrossover: 14,
        rSquared: 0.79,
        rSquaredMeaningful: true,
        currentMonthlyMaintenance: 280,
        monthlyDepreciation: 350,
        tireStatus: "monitor" as const,
        tirePositions: [],
        provenance: "simulated" as const,
      },
    ],
    provenance: "simulated",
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

describe("LifecycleView — Zone 3 Vehicle cell VIN de-duplication (T1.2)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
  });

  it("equal_case_vehicleId_appears_once_in_cell_when_vin_matches", async () => {
    // RED: current code renders both vehicleId and vin in the cell, even when
    // they are equal.  The cell's text content is "VEH-DUPTEST00001VEH-DUPTEST00001"
    // (the vehicleId text node + the <Box> text).
    //
    // After T1.2: the <Box> renders only when vehicleId !== vin, so the cell
    // contains the vehicleId string exactly once.
    mockAuthFetch.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: () => Promise.resolve(makeDeduplicatedResponse()),
    } as unknown as Response);
    renderLifecycle();

    await waitFor(() => {
      expect(screen.getByText(EQUAL_VID)).toBeInTheDocument();
    });

    // Find the table cell for the equal row.
    // The vehicleId span is a clickable link inside the td.
    // getByText finds the Box element whose textContent === EQUAL_VIN when equal.
    // After fix getByText finds the clickable span (no Box, textContent === EQUAL_VID).
    // In both cases getByText resolves; we scope to the nearest <td>.
    const vehicleIdEl = screen.getByText(EQUAL_VID);
    const cell = vehicleIdEl.closest("td") ?? vehicleIdEl.parentElement;

    // Assert the cell textContent contains the string exactly once.
    // FAILS with current code: cell text is "VEH-DUPTEST00001VEH-DUPTEST00001".
    // PASSES after T1.2: cell text is "VEH-DUPTEST00001".
    const occurrences = (cell?.textContent ?? "").split(EQUAL_VIN).length - 1;
    expect(occurrences).toBe(1);
  });

  it("different_case_both_vehicleId_and_vin_appear_in_cell", async () => {
    // This test PASSES with current code and MUST ALSO PASS after T1.2.
    // It encodes the invariant: a row where vehicleId differs from vin still
    // shows both strings in the cell.
    mockAuthFetch.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: () => Promise.resolve(makeDeduplicatedResponse()),
    } as unknown as Response);
    renderLifecycle();

    await waitFor(() => {
      expect(screen.getByText(DIFF_VID)).toBeInTheDocument();
    });

    const vehicleIdEl = screen.getByText(DIFF_VID);
    const cell = vehicleIdEl.closest("td") ?? vehicleIdEl.parentElement;

    // vehicleId is present
    expect(cell?.textContent).toContain(DIFF_VID);
    // vin is also present (distinct string)
    expect(cell?.textContent).toContain(DIFF_VIN);
  });

  it("equal_case_no_secondary_vin_box_in_dom_for_equal_row", async () => {
    // RED: current code renders a <Box> containing the vin even when equal.
    // We detect this by checking whether the cell has duplicate text content.
    //
    // After T1.2 the secondary Box is guarded by `row.vehicleId !== row.vin`,
    // so the equal row's cell does not contain the vin a second time.
    mockAuthFetch.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: () => Promise.resolve(makeDeduplicatedResponse()),
    } as unknown as Response);
    const { container } = renderLifecycle();

    await waitFor(() => {
      expect(screen.getByText(EQUAL_VID)).toBeInTheDocument();
    });

    // Find all td elements whose text contains EQUAL_VIN.
    // With current code, the td's full textContent is "VEH-DUPTEST00001VEH-DUPTEST00001"
    // because both the outer text node AND the Box render the same string.
    // We look for cells where the string appears more than once.
    const tds = Array.from(container.querySelectorAll("td"));
    const duplicatedCell = tds.find(
      (td) => (td.textContent?.split(EQUAL_VIN).length ?? 1) - 1 > 1
    );

    // FAILS with current code (duplicatedCell is found).
    // PASSES after T1.2 (no td has the string more than once for the equal row).
    expect(duplicatedCell).toBeUndefined();
  });
});
