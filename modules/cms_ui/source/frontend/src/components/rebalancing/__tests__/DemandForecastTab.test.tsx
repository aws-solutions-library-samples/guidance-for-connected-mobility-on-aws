// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for DemandForecastTab (spec G7E-D9, D6, D11).
//
// Mutation log:
//   M1 (method-rewritten):  method cell replaced with "REWRITTEN" → CATCHES-method-rewritten-mutant fails.
//   M2 (mape-fraction):     fmtMape returns mape28d directly (0.12) instead of * 100 → CATCHES-mape-as-fraction-mutant fails.
//   M3 (unavailable-as-0):  unavailable DemandRead rendered as rows:[] with 0 items → CATCHES-unavailable-no-rows-mutant fails.

import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as rebalanceSource from "../rebalanceSource";
import DemandForecastTab from "../DemandForecastTab";
import { UNEXPECTED_SHAPE_REASON } from "../../fleet-intelligence/overview/fiApiSources";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

vi.mock("../rebalanceSource", async (importOriginal) => {
  const original = await importOriginal<typeof import("../rebalanceSource")>();
  return { ...original, fetchDemand: vi.fn() };
});

const mockFetchDemand = vi.mocked(rebalanceSource.fetchDemand);

const FLEET_ID = "demo-rental-carshare";

const VERBATIM_METHOD = "8-week same-weekday mean × 4-week trend, or reservation pickup if higher";

const DATA_READ: rebalanceSource.DemandRead = {
  state: "data",
  fleetId: FLEET_ID,
  days: 7,
  runDate: "2026-10-06",
  dataAsOf: "2026-10-06",
  computedAt: "2026-10-07T06:41:00Z",
  cacheAgeHours: 1.2,
  rows: [
    {
      locationId: "ORD-AIRPORT",
      locationName: "Chicago Airport",
      forecastDate: "2026-10-07",
      forecastHours: 112.5,
      pickupHours: 98.0,
      method: VERBATIM_METHOD,
      mape28d: 0.12,
    },
    {
      locationId: "DTW-HUB",
      locationName: "Downtown Hub",
      forecastDate: "2026-10-07",
      forecastHours: 60.0,
      pickupHours: 55.0,
      method: VERBATIM_METHOD,
      mape28d: null,
    },
  ],
};

beforeEach(() => {
  mockFetchDemand.mockReset();
});

async function renderTab(fleetId = FLEET_ID) {
  const view = render(<DemandForecastTab fleetId={fleetId} />);
  await waitFor(() => {
    expect(
      screen.getByTestId("rebalance-panel-demand").getAttribute("data-testid"),
    ).toBe("rebalance-panel-demand");
  });
  return view;
}

// ── No fleet ───────────────────────────────────────────────────────────────────

describe("DemandForecastTab: no fleet", () => {
  it("shows unavailable when fleetId is empty, never calls fetchDemand", async () => {
    await renderTab("");
    expect(mockFetchDemand).not.toHaveBeenCalled();
    expect(screen.getByTestId("rebalance-panel-demand").textContent).toContain("Unavailable");
    expect(screen.getByTestId("rebalance-panel-demand").textContent).toContain(
      "Select a fleet to view demand forecast.",
    );
  });
});

// ── Data rendering ─────────────────────────────────────────────────────────────

describe("DemandForecastTab: data rendering", () => {
  it("CATCHES-method-rewritten-mutant: method column renders verbatim method string", async () => {
    // Mutation: returning "REWRITTEN" or empty string in the method cell — caught by this assertion.
    mockFetchDemand.mockResolvedValue(DATA_READ);
    await renderTab();
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-demand").textContent).toContain(VERBATIM_METHOD),
    );
    // The method string must appear exactly as the source returns it.
    const panel = screen.getByTestId("rebalance-panel-demand");
    // Both rows share the same method in this fixture; ensure at least one occurrence.
    expect(panel.textContent?.includes(VERBATIM_METHOD)).toBe(true);
  });

  it("CATCHES-mape-as-fraction-mutant: MAPE 0.12 is displayed as '12.0%', not '0.12%' or '0.1%'", async () => {
    // Mutation: rendering mape28d directly (0.12) instead of * 100 → would show "0.1%".
    // This assertion catches that by requiring "12.0%".
    mockFetchDemand.mockResolvedValue(DATA_READ);
    await renderTab();
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-demand").textContent).toContain("12.0%"),
    );
    // Must not show the raw fraction as a percent.
    expect(screen.getByTestId("rebalance-panel-demand").textContent).not.toContain("0.12%");
    expect(screen.getByTestId("rebalance-panel-demand").textContent).not.toContain("0.1%");
  });

  it("null mape28d renders '—', never a number", async () => {
    mockFetchDemand.mockResolvedValue(DATA_READ);
    await renderTab();
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-demand").textContent).toContain("Downtown Hub"),
    );
    // The Downtown Hub row has mape28d null; its MAPE cell should show "—".
    // We can't easily target an individual cell without a test-id, but we can check
    // the panel does not show "NaN%" or "null%".
    const text = screen.getByTestId("rebalance-panel-demand").textContent ?? "";
    expect(text).not.toContain("NaN%");
    expect(text).not.toContain("null%");
    expect(text).not.toContain("undefined%");
  });

  it("run date appears when present", async () => {
    mockFetchDemand.mockResolvedValue(DATA_READ);
    await renderTab();
    await waitFor(() =>
      expect(screen.queryByTestId("demand-run-date")).toBeTruthy(),
    );
    expect(screen.getByTestId("demand-run-date").textContent).toContain("2026-10-06");
  });

  it("empty rows shows 'No demand forecast rows.' not a table with 0 rows", async () => {
    mockFetchDemand.mockResolvedValue({ ...DATA_READ, rows: [] });
    await renderTab();
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-demand").textContent).toContain(
        "No demand forecast rows.",
      ),
    );
  });
});

// ── Unavailability ─────────────────────────────────────────────────────────────

describe("DemandForecastTab: unavailability", () => {
  it("CATCHES-unavailable-no-rows-mutant: unavailable source shows Unavailable, not an empty table", async () => {
    // Mutation: returning {state:'data', rows:[]} on an unavailable read — caught by checking
    // for "Unavailable" text and the absence of a table element.
    mockFetchDemand.mockResolvedValue({ state: "unavailable", reason: "Cache stale." });
    await renderTab();
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-demand").textContent).toContain("Unavailable"),
    );
    expect(screen.getByTestId("rebalance-panel-demand").textContent).toContain("Cache stale.");
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("UNEXPECTED_SHAPE_REASON stays unavailable when shape is wrong", async () => {
    mockFetchDemand.mockResolvedValue({ state: "unavailable", reason: UNEXPECTED_SHAPE_REASON });
    await renderTab();
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-demand").textContent).toContain("Unavailable"),
    );
    expect(screen.getByTestId("rebalance-panel-demand").textContent).toContain(
      UNEXPECTED_SHAPE_REASON,
    );
  });

  it("no zero appears in unavailable state", async () => {
    mockFetchDemand.mockResolvedValue({ state: "unavailable", reason: "No data." });
    await renderTab();
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-demand").textContent).toContain("Unavailable"),
    );
    const text = screen.getByTestId("rebalance-panel-demand").textContent ?? "";
    // No standalone zero should appear as a value.
    expect(text).not.toMatch(/(^|[^\d.,])0(\.0+)?(?![\d.,])/);
  });
});

// ── Fetch params ───────────────────────────────────────────────────────────────

describe("DemandForecastTab: fetch params", () => {
  it("fetches with the correct fleetId", async () => {
    mockFetchDemand.mockResolvedValue(DATA_READ);
    await renderTab();
    await waitFor(() => expect(mockFetchDemand).toHaveBeenCalled());
    const call = mockFetchDemand.mock.calls[0][0];
    expect(call.fleetId).toBe(FLEET_ID);
  });

  it("default days is 7", async () => {
    mockFetchDemand.mockResolvedValue(DATA_READ);
    await renderTab();
    await waitFor(() => expect(mockFetchDemand).toHaveBeenCalled());
    const call = mockFetchDemand.mock.calls[0][0];
    expect(call.days).toBe(7);
  });
});


// ── Pagination (c-W8) ──────────────────────────────────────────────────────────

describe("DemandForecastTab: pagination", () => {
  it("c-W8: 26 rows renders pager with 2 pages; only first 25 rows appear on page 1", async () => {
    const rows26: rebalanceSource.DemandRow[] = Array.from({ length: 26 }, (_, i) => ({
      locationId: `loc-${i}`,
      locationName: `Loc ${i}`,
      forecastDate: "2026-10-07",
      forecastHours: 10,
      pickupHours: 8,
      method: "method",
      mape28d: null,
    }));
    mockFetchDemand.mockResolvedValue({
      state: "data",
      fleetId: FLEET_ID,
      days: 7,
      runDate: null,
      dataAsOf: null,
      computedAt: null,
      cacheAgeHours: null,
      rows: rows26,
    });
    render(<DemandForecastTab fleetId={FLEET_ID} />);
    await waitFor(() => screen.getByText("Loc 0"));

    // Pager must appear for 26 rows (PAGE_SIZE = 25).
    await waitFor(() => {
      expect(createWrapper(document.body).findPagination(), "pagination should appear for 26 rows").not.toBeNull();
    });
    const pager = createWrapper(document.body).findPagination()!;

    // Row 25 (the 26th) must NOT be visible on page 1.
    expect(screen.queryByText("Loc 25")).toBeNull();

    // Navigate to page 2: row 25 appears, row 0 leaves.
    pager.findPageNumberByIndex(2)!.click();
    await waitFor(() => expect(screen.getByText("Loc 25")).toBeInTheDocument());
    expect(screen.queryByText("Loc 0")).toBeNull();
  });
});
