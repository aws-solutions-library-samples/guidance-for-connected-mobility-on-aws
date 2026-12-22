// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * A vehicle already past its cost crossover reads "Past crossover", never "N mo".
 *
 * Issue 2026-10-07-lifecycle-crossed-shown-as-one-month: 337 managed vehicles whose
 * maintenance already exceeds depreciation rendered as "<next month> (1 mo)". The API
 * now marks them `crossoverPassed: true` with null months; the page labels them and
 * bins them on their own. The fixtures use the API's real row shape.
 */
import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { MemoryRouter } from "react-router-dom";

vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com", isDemoMode: () => false }));
vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: true, isOperator: false, isViewer: false, isGuest: false, isConnectAgent: false,
    isEngineer: false, isDispatcher: false, canWrite: true, fleetIds: [],
  }),
}));
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual<typeof import("react-router-dom")>("react-router-dom");
  return { ...actual, useNavigate: () => vi.fn() };
});

import { authFetch } from "../../../utils/authFetch";
import { FleetFilterProvider } from "../../fleet-filter/FleetFilter";
import { BINS, LifecycleView, PAST_CROSSOVER } from "../LifecycleView";

const mockAuthFetch = vi.mocked(authFetch);

function row(over: Record<string, unknown>) {
  return {
    vehicleId: "VEH-X", vin: "MRDN0000000000001", fleetId: "flt-test-001", make: "Meridian",
    model: "Range", year: 2023, purchasePrice: 60000, seriesLengthMonths: 18,
    crossoverMonth: null, monthsUntilCrossover: null, crossoverPassed: false,
    rSquared: 0.8, rSquaredMeaningful: true, currentMonthlyMaintenance: 540, monthlyDepreciation: 500,
    tireStatus: "healthy", tirePositions: [], provenance: "simulated", ...over,
  };
}

const CROSSED = row({ vehicleId: "VEH-CROSSED", crossoverPassed: true });
const AHEAD = row({ vehicleId: "VEH-AHEAD", crossoverMonth: "2026-11", monthsUntilCrossover: 2, currentMonthlyMaintenance: 480 });

function respond(rows: ReturnType<typeof row>[]) {
  mockAuthFetch.mockResolvedValueOnce({
    ok: true, status: 200,
    json: () => Promise.resolve({
      summary: {
        totalVehicles: rows.length, sellRecommendedCount: rows.length, sellSoonCount: 0, healthyCount: 0,
        insufficientDataCount: 0, pastCrossoverCount: 1, tiresNeedReplacementCount: 0,
        avgMonthsToCrossover: 2, avgMonthlyDepreciation: 500, horizonMonths: 36,
      },
      fleetMonthlyTrend: [{ yearMonth: "2026-09", avgMaintenance: 510, vehicleCount: rows.length }],
      rows, provenance: "simulated", computedAt: "2026-10-07T12:00:00Z", population: null,
      populationUnavailable: { reason: "not_computed", lastComputedAt: null },
    }),
  } as unknown as Response);
}

function renderPage() {
  return render(<MemoryRouter><FleetFilterProvider><LifecycleView /></FleetFilterProvider></MemoryRouter>);
}

function binCount(label: string): number {
  const el = document.querySelector(`[data-bin="${label}"]`);
  expect(el).not.toBeNull();
  return Number(el!.getAttribute("data-count"));
}

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
});

describe("Lifecycle: vehicles already past crossover", () => {
  it("labels a crossed vehicle Past crossover, not a month count", async () => {
    respond([CROSSED, AHEAD]);
    renderPage();
    await waitFor(() => expect(screen.getAllByText(PAST_CROSSOVER).length).toBeGreaterThan(0));
    const cell = screen.getByText("VEH-CROSSED").closest("tr")!;
    expect(within(cell).getByText(PAST_CROSSOVER)).toBeInTheDocument();
    expect(cell.textContent).not.toMatch(/\bmo\)/);
    // Shown as an error (sell now), not a green "success" (review cycle 1 S1).
    const crossoverCell = within(cell).getByText(PAST_CROSSOVER).closest("td")!;
    expect(crossoverCell.querySelector('[class*="status-error"]')).not.toBeNull();
    expect(crossoverCell.querySelector('[class*="status-success"]')).toBeNull();
    // The vehicle still ahead keeps its month count.
    const ahead = screen.getByText("VEH-AHEAD").closest("tr")!;
    expect(ahead.textContent).toContain("2026-11 (2 mo)");
  });

  it("bins crossed vehicles on their own, not in 0-6, and every row in exactly one bin", async () => {
    respond([CROSSED, AHEAD]);
    renderPage();
    await waitFor(() => expect(document.querySelector('[data-bin="0-6"]')).not.toBeNull());
    expect(binCount(PAST_CROSSOVER)).toBe(1);
    expect(binCount("0-6")).toBe(1);
    expect(binCount("No crossover")).toBe(0);
    const total = BINS.reduce((n, b) => n + binCount(b.label), 0);
    expect(total).toBe(2);
  });

  it("an API without crossoverPassed keeps today's rendering", async () => {
    const legacy = row({ vehicleId: "VEH-LEGACY", crossoverMonth: "2026-10", monthsUntilCrossover: 1 });
    delete (legacy as Record<string, unknown>).crossoverPassed;
    respond([legacy]);
    renderPage();
    await waitFor(() => expect(screen.getByText("VEH-LEGACY")).toBeInTheDocument());
    expect(screen.getByText("VEH-LEGACY").closest("tr")!.textContent).toContain("2026-10 (1 mo)");
    expect(binCount(PAST_CROSSOVER)).toBe(0);
  });
});
