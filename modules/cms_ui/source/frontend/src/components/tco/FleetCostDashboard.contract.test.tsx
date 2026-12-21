// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Contract test: renders the Cost screen, the overview Cost tile, and the
// vehicle tab from costApiContract.json (G6-D4, call 16). The contract file
// is written by the backend's test_cost_api_contract_file_matches_builders;
// if the builders' output changes by a byte, that test fails. This test
// ensures the frontend renders correctly from the canonical builder output —
// especially that parseFiCost accepts "totalCost" (not "total") in the
// breakdown (Critical 1, cycle 2). The asserted values catch the builder
// mutants B1–B8, S8, S9.

import React from "react";
import * as fs from "fs";
import * as path from "path";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
  isDemoMode: () => false,
}));
vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: true, isOperator: false, isViewer: false, isGuest: false,
    isConnectAgent: false, isEngineer: false, isDispatcher: false,
    canWrite: true, fleetIds: [],
  }),
}));

import { authFetch } from "../../utils/authFetch";
import FleetCostDashboard, { fmtMoneyWhole } from "./FleetCostDashboard";
import { FleetIntelligenceOverview } from "../fleet-intelligence/overview/FleetIntelligenceOverview";
import VehicleCostTab from "./VehicleCostTab";
import { fmtCpm } from "../fleet-intelligence/overview/overviewFormat";

const mockFetch = vi.mocked(authFetch);

// ─── Load the contract file ───────────────────────────────────────────────────

const CONTRACT_PATH = path.resolve(__dirname, "costApiContract.json");

interface ContractFile {
  snapshotReadAt: string;
  dataMonth: string;
  cost: {
    "flt-contract": {
      dataMonth: string;
      summary: {
        yearMonth: string;
        totalCost: number;
        avgCostPerVehicle: number;
        maintenanceRatio: number;
        vehicleCount: number;
      };
      breakdown: {
        yearMonth: string;
        energy: number;
        maintenance: number;
        lease: number;
        insurance: number;
        totalCost: number;
      };
      trend: Array<{
        yearMonth: string;
        energy: number;
        maintenance: number;
        lease: number;
        insurance: number;
        totalCost: number;
        vehicleCount: number;
      }>;
      provenance: string;
    };
    "unknown-fleet": null;
  };
  cpmOutliers: {
    "flt-contract": {
      data: Array<{
        group: string;
        cpm: number;
        totalCost: number;
        totalMiles: number;
        ratioCohort: number | null;
        severity: string;
        yearMonth: string;
        fleetId: string;
        flag: string;
        ratioOwn: number;
        ownMeanCpm: number;
        cohortMedianCpm: number;
        energyExcessUsd: number | null;
        energyMethod: string | null;
        method: string;
      }>;
      fleetMeanCpm: number;
      provenance: string;
    };
  };
  costActions: {
    data: Array<{
      recordId: string;
      vehicleId: string;
      fleetId: string;
      action: string;
      month: string;
      cause: string;
      findingId: string;
      createdAt: string;
      decidedByYou: boolean;
    }>;
  };
}

const CONTRACT: ContractFile = JSON.parse(fs.readFileSync(CONTRACT_PATH, "utf8"));
const FLEET_COST = CONTRACT.cost["flt-contract"];
const FLEET_OUTLIERS = CONTRACT.cpmOutliers["flt-contract"];

const json = (body: unknown, status = 200) =>
  Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );

const FI = "/api/v1/fleet-intelligence";

// ─── Full handlers for the Cost screen ───────────────────────────────────────

// The Cost screen reads:
//   GET /cost            → FLEET_COST (the flt-contract entry from the contract)
//   GET /cpm/outliers    → FLEET_OUTLIERS
//   GET /cost-actions    → CONTRACT.costActions
//   GET /cpm?groupBy=vehicle → cpm body for the headline KPI (not from contract)
//   GET /cpm?groupBy=model → for CpmModelView
//   GET /lifecycle       → for overview tile (not rendered by the Cost screen)
//   GET /actions         → empty queue

const cpmVehicleBody = () => ({
  groupBy: "vehicle",
  data: [
    { group: "VEH-C1", cpm: FLEET_OUTLIERS.fleetMeanCpm, totalCost: 500, totalMiles: 1000 },
  ],
  provenance: "simulated",
  computedAt: CONTRACT.snapshotReadAt,
});

type Handler = () => Promise<Response>;
function serve(h: Record<string, Handler>) {
  mockFetch.mockImplementation((input: RequestInfo | URL) => {
    const inputStr = String(input);
    // Handle relative URLs by prepending a base — some callers may pass relative paths.
    let u: URL;
    try {
      u = new URL(inputStr);
    } catch {
      // Relative URL — prepend the mock API base.
      u = new URL(inputStr, "https://api.example.com");
    }
    const key = u.pathname.endsWith("/cpm")
      ? `${u.pathname}?groupBy=${u.searchParams.get("groupBy") ?? ""}`
      : u.pathname;
    const f = h[key];
    return f
      ? f()
      : Promise.resolve(
          new Response(JSON.stringify({ error: "unexpected" }), { status: 500 }),
        );
  });
}

const COST_SCREEN_HANDLERS: Record<string, Handler> = {
  [`${FI}/cost`]: () => json(FLEET_COST),
  // W1: the route adds computedAt; serve it here so readCost (overview) can read the body.
  [`${FI}/cpm/outliers`]: () => json({ ...FLEET_OUTLIERS, computedAt: CONTRACT.snapshotReadAt }),
  [`${FI}/cost-actions`]: () => json(CONTRACT.costActions),
  [`${FI}/cpm?groupBy=vehicle`]: () => json(cpmVehicleBody()),
  [`${FI}/cpm?groupBy=model`]: () =>
    json({
      groupBy: "model",
      data: [],
      provenance: "simulated",
      computedAt: CONTRACT.snapshotReadAt,
    }),
  [`${FI}/actions`]: () =>
    json({ queueState: "empty", asOf: CONTRACT.snapshotReadAt, items: [], summary: {}, activity: [], agents: [], neverRan: [], fleetsChecked: 0 }),
  [`${FI}/lifecycle`]: () =>
    json({
      summary: { totalVehicles: 0, sellRecommendedCount: 0, sellSoonCount: 0 },
      fleetMonthlyTrend: [],
      rows: [],
      computedAt: CONTRACT.snapshotReadAt,
      provenance: "simulated",
    }),
};

const PANELS = [
  "cost-panel-cpm-model", "cost-kpi-total-mtd", "cost-kpi-cpm", "cost-kpi-per-vehicle",
  "cost-kpi-maintenance", "cost-panel-trend", "cost-panel-breakdown",
  "cost-panel-outliers", "cost-panel-actions", "cost-panel-agent-activity",
  "cost-panel-fleet-comparison",
];

const renderCost = () =>
  render(
    <MemoryRouter>
      <FleetCostDashboard />
    </MemoryRouter>,
  );

async function settled() {
  await waitFor(() => {
    for (const id of PANELS) {
      expect(screen.getByTestId(id).textContent, id).not.toMatch(/Loading/);
    }
  });
}

beforeEach(() => mockFetch.mockReset());

// ─── Cost screen from contract ────────────────────────────────────────────────

describe("Cost screen renders from costApiContract.json (C1 / call 16)", () => {
  it("breakdown panel shows data, not Unavailable (Critical 1: totalCost not total)", async () => {
    serve(COST_SCREEN_HANDLERS);
    renderCost();
    await settled();
    const bd = screen.getByTestId("cost-panel-breakdown");
    // The breakdown must NOT be unavailable: it must render the pie chart.
    expect(within(bd).queryByText("Unavailable")).toBeNull();
    // The pie chart's inner metric is the total cost formatted as money.
    // fmtMoney(1205.0) = "$1,205.00"
    expect(bd.textContent).toContain("$1,205.00");
  });

  it("summary KPIs match the contract builders' output (B1–B5, S8, S9)", async () => {
    serve(COST_SCREEN_HANDLERS);
    renderCost();
    await settled();

    // B4: totalCost = 1205.0 → fmtMoneyWhole = "$1,205"
    expect(screen.getByTestId("cost-kpi-total-mtd-value").textContent).toBe(
      fmtMoneyWhole(FLEET_COST.summary.totalCost),
    );

    // B1: avgCostPerVehicle = 1205/2 = 602.5 → fmtMoneyWhole = "$603"
    expect(screen.getByTestId("cost-kpi-per-vehicle-value").textContent).toBe(
      fmtMoneyWhole(FLEET_COST.summary.avgCostPerVehicle!),
    );

    // B5: maintenanceRatio = 0.1743... → "17.4%"
    const expectedRatio = `${(FLEET_COST.summary.maintenanceRatio * 100).toFixed(1)}%`;
    expect(screen.getByTestId("cost-kpi-maintenance-value").textContent).toBe(expectedRatio);

    // S8: year-month from summary (not "MTD" or a future month)
    expect(screen.getByTestId("cost-kpi-total-mtd").textContent).toContain(
      FLEET_COST.summary.yearMonth,
    );

    // vehicleCount: "2 vehicles"
    expect(screen.getByTestId("cost-kpi-total-mtd").textContent).toContain(
      `${FLEET_COST.summary.vehicleCount} vehicles`,
    );
  });

  it("trend panel shows the contract's trend points (B3 trend order)", async () => {
    serve(COST_SCREEN_HANDLERS);
    renderCost();
    await settled();

    const trendPanel = screen.getByTestId("cost-panel-trend");
    expect(within(trendPanel).queryByText("Unavailable")).toBeNull();
    // Trend has 2 months: 2026-08 and 2026-09
    for (const pt of FLEET_COST.trend) {
      expect(trendPanel.textContent).toContain(pt.yearMonth);
    }
  });

  it("outlier panel shows the contract's outlier VEH-C1 with ratioCohort, month, category, and severity", async () => {
    serve(COST_SCREEN_HANDLERS);
    renderCost();
    await settled();

    const outliersPanel = screen.getByTestId("cost-panel-outliers");
    expect(within(outliersPanel).queryByText("Unavailable")).toBeNull();

    // Map flag values to their display labels (mirrors FLAG_LABEL in FleetCostDashboard.tsx).
    const FLAG_LABEL: Record<string, string> = {
      total: "Total cost",
      energy: "Energy",
      both: "Total + Energy",
    };

    for (const row of FLEET_OUTLIERS.data) {
      expect(outliersPanel.textContent).toContain(row.group);
      // issues/2026-10-09-fi-cost-screen-defects/ : the UI picks the ratio by
      // flag, so an energy outlier shows ratioCohortEnergy, not ratioCohort.
      type R = typeof row & { ratioCohortEnergy?: number | null };
      const r = row as R;
      const expected =
        r.flag === "energy"
          ? r.ratioCohortEnergy ?? null
          : r.flag === "both"
            ? r.ratioCohortEnergy ?? r.ratioCohort
            : r.ratioCohort;
      if (expected !== null && expected !== undefined) {
        expect(outliersPanel.textContent).toContain(`×${expected.toFixed(2)}`);
      }
      // W1: assert optional fields so CJ_outlier_severity_renamed and flag/yearMonth renames fail.
      // yearMonth column (falls back to "" when missing → row shows "—").
      expect(outliersPanel.textContent).toContain(row.yearMonth);
      // Category column: FLAG_LABEL[flag] or raw flag (falls back to "" when missing → "—").
      const expectedFlagLabel = FLAG_LABEL[row.flag] ?? (row.flag || "—");
      expect(outliersPanel.textContent).toContain(expectedFlagLabel);
    }
    // Severity column: the contract's outlier has severity "attention" → renders "Attention"
    // via StatusIndicator type="error". When CJ_outlier_severity_renamed renames "severity" → "",
    // the renderer falls back to "—" and no error-type StatusIndicator is emitted.
    // Do NOT guard on row.severity from the contract: the contract file is the mutated artifact,
    // so row.severity becomes undefined and a guard would be vacuous.
    // Assert the expected rendered severity StatusIndicator directly.
    // Note: the ratio column uses type="warning"; severity "attention" uses type="error".
    const severityErrorIndicators = outliersPanel.querySelectorAll('[class*="status-error"]');
    expect(
      severityErrorIndicators.length,
      "outlier panel should have at least one status-error StatusIndicator for severity 'attention' (catches CJ_outlier_severity_renamed)",
    ).toBeGreaterThan(0);
  });

  it("S9: unknown-fleet scope → summary null → KPI shows Unavailable", async () => {
    // The contract has cost["unknown-fleet"] = null.
    // Serve that as the /cost response.
    serve({
      ...COST_SCREEN_HANDLERS,
      [`${FI}/cost`]: () => json({ dataMonth: null, summary: null, breakdown: null, trend: [], provenance: "generated" }),
    });
    renderCost();
    await settled();
    expect(
      within(screen.getByTestId("cost-kpi-total-mtd")).getByText("Unavailable"),
    ).toBeInTheDocument();
  });

  it("B8: vehicleCount is the distinct vehicle count from summary, not row count", async () => {
    // The contract fixture has vehicleCount: 2 (distinct VINs), not just rows count.
    // This test ensures the KPI reads summary.vehicleCount, not data.length or similar.
    serve(COST_SCREEN_HANDLERS);
    renderCost();
    await settled();
    expect(screen.getByTestId("cost-kpi-total-mtd").textContent).toContain("2 vehicles");
  });
});

describe("Overview Cost tile renders from costApiContract.json (call 16)", () => {
  it("renders the outlier VEH-C1 with ×1.78 and exact recorded-actions count from the contract body", async () => {
    serve(COST_SCREEN_HANDLERS);
    render(
      <MemoryRouter>
        <FleetIntelligenceOverview />
      </MemoryRouter>,
    );
    await waitFor(() =>
      expect(
        screen.getByTestId("fi-tile-cost").getAttribute("data-tile-state"),
      ).toBe("data"),
    );
    // The tile is in "data" state (not fully unavailable) and shows recorded actions.
    const tileEl = screen.getByTestId("fi-tile-cost");
    expect(tileEl.getAttribute("data-tile-state")).toBe("data");

    // W1: overview outlier rows must render from the contract body (computedAt now present).
    // CJ_outlier_severity_renamed would leave outliers unavailable in the overview if the
    // overview parsed severity; here it would leave the tile missing VEH-C1 entirely.
    // F_overview_count_rendered_wrong: exact string pins the count to 1.
    for (const row of FLEET_OUTLIERS.data) {
      expect(tileEl.textContent, `outlier VIN ${row.group} should appear in overview tile`).toContain(
        row.group,
      );
      if (row.ratioCohort !== null) {
        expect(tileEl.textContent, `ratioCohort ×${row.ratioCohort.toFixed(2)} should appear`).toContain(
          `×${row.ratioCohort.toFixed(2)}`,
        );
      }
    }
    // Exact count: "Recorded cost actions: 1" (not "Recorded cost actions: 2" or any other N).
    expect(tileEl.textContent).toContain("Recorded cost actions:");
    // The rendered count from fmtCount(1) must equal "1" — so the full string reads "…: 1".
    const countMatch = tileEl.textContent?.match(/Recorded cost actions:[\s\u00a0]+(\d+)/);
    expect(countMatch, "count should be readable from the tile text").toBeTruthy();
    expect(countMatch![1], "recorded-actions count").toBe(
      String(CONTRACT.costActions.data.length),
    );
  });
});

// ─── VehicleCostTab from contract ────────────────────────────────────────────

describe("VehicleCostTab renders from costApiContract.json (call 16)", () => {
  it("shows the contract's cost action rows with month, action label, and cause label", async () => {
    mockFetch.mockImplementation(() => json(CONTRACT.costActions));
    render(
      <MemoryRouter initialEntries={["/vehicles/management/VEH-C1/cost"]}>
        <Routes>
          <Route path="/vehicles/management/:vehicleId/cost" element={<VehicleCostTab />} />
        </Routes>
      </MemoryRouter>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("vehicle-cost-actions").textContent).not.toMatch(/Loading/),
    );
    const panel = screen.getByTestId("vehicle-cost-actions");
    expect(within(panel).queryByText("Unavailable")).toBeNull();

    // Mirrors CAUSE_LABEL and ACTION_LABEL in VehicleCostTab.tsx.
    const CAUSE_LABEL: Record<string, string> = {
      charging_rate: "Charging rate",
      charging_mix: "Charging mix",
      repeat_repair: "Repeat repair",
      low_utilisation: "Low utilisation",
      efficiency: "Efficiency",
      unclear: "Unclear",
    };
    const ACTION_LABEL: Record<string, string> = {
      shift_to_depot_off_peak: "Shift to depot off-peak",
      schedule_inspection: "Schedule inspection",
      review_driver_behaviour: "Review driver behaviour",
      schedule_maintenance: "Schedule maintenance",
    };

    for (const row of CONTRACT.costActions.data) {
      // month column (raw string, always rendered).
      expect(panel.textContent).toContain(row.month);
      // cause column: label or raw value.
      // W1: CJ_costActions_cause_renamed renames "cause" in the file → parseCostActions
      // sees "" → CAUSE_LABEL[""] = undefined → renders "". If the test asserts the label,
      // a missing cause field is caught.
      const expectedCause = CAUSE_LABEL[row.cause] ?? row.cause;
      expect(panel.textContent, `cause label for "${row.cause}" should be visible`).toContain(
        expectedCause,
      );
      // action column: label or raw value.
      const expectedAction = ACTION_LABEL[row.action] ?? row.action;
      expect(panel.textContent, `action label for "${row.action}" should be visible`).toContain(
        expectedAction,
      );
    }
  });
});
