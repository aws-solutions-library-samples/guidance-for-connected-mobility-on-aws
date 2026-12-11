// SPDX-License-Identifier: Apache-2.0
//
// EnergyTab — unit tests against a hand fixture of the D4 response body.
// Task 1.3b: loading, non-200, 503, bad shape, noFleets, null summary,
// null ratios, outlier cell, vehicle links, client pagination.

import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
  isDemoMode: () => false,
}));

import { authFetch } from "../../utils/authFetch";
import EnergyTab, { NO_KWH_RATIO_REASON } from "./EnergyTab";
import { SOURCE_FAILED_REASON } from "../fleet-intelligence/overview/tileContract";
import { NO_DATA_REASON } from "./PanelUnavailable";
import { UNEXPECTED_SHAPE_REASON } from "../fleet-intelligence/overview/fiApiSources";
import { NO_FLEETS_REASON } from "../fleet-intelligence/overview/useTileSource";

const mock = vi.mocked(authFetch);

const json = (body: unknown, status = 200) =>
  Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );

// ─── Fixtures ─────────────────────────────────────────────────────────────────

const SUMMARY = {
  yearMonth: "2026-09",
  vehicleCount: 812,
  kwh: 1234.5,
  depotKwh: 600.0,
  publicKwh: 634.5,
  energyCost: 345.67,
  depotCost: 90.1,
  publicCost: 255.57,
  costPerKwh: 0.28,
  depotCostPerKwh: 0.15,
  publicCostPerKwh: 0.4002,
  depotKwhShare: 0.486,
};

const FLEET_ROW = {
  fleetId: "demo-rental-carshare",
  vehicleCount: 2,
  kwh: 1234.5,
  depotKwh: 600.0,
  publicKwh: 634.5,
  energyCost: 345.67,
  depotCost: 90.1,
  publicCost: 255.57,
  costPerKwh: 0.28,
  depotCostPerKwh: 0.15,
  publicCostPerKwh: 0.4002,
  depotKwhShare: 0.486,
};

const VEH_WITH_OUTLIER = {
  vehicleId: "VEH-1",
  fleetId: "demo-rental-carshare",
  kwh: 200.0,
  depotKwh: 100.0,
  publicKwh: 100.0,
  energyCost: 56.0,
  depotCost: 20.0,
  publicCost: 36.0,
  costPerKwh: 0.28,
  depotKwhShare: 0.5,
  energyOutlier: {
    flag: "energy",
    ratioCohortEnergy: 1.42,
    energyExcessUsd: 31.2,
    severity: "soon",
  },
};

const VEH_NO_OUTLIER = {
  vehicleId: "VEH-2",
  fleetId: "demo-rental-carshare",
  kwh: 50.0,
  depotKwh: 50.0,
  publicKwh: 0.0,
  energyCost: 14.0,
  depotCost: 14.0,
  publicCost: 0.0,
  costPerKwh: 0.28,
  depotKwhShare: 1.0,
  energyOutlier: null,
};

const VEH_NULL_RATIOS = {
  vehicleId: "VEH-3",
  fleetId: "demo-rental-carshare",
  kwh: 0.0,
  depotKwh: 0.0,
  publicKwh: 0.0,
  energyCost: 0.0,
  depotCost: 0.0,
  publicCost: 0.0,
  costPerKwh: null,
  depotKwhShare: null,
  energyOutlier: null,
};

/** Valid D4 body. */
const energyBody = (overrides?: Record<string, unknown>) => ({
  dataMonth: "2026-09",
  computedAt: "2026-09-02T02:00:00Z",
  provenance: "generated",
  summary: SUMMARY,
  fleets: [FLEET_ROW],
  vehicles: [VEH_WITH_OUTLIER, VEH_NO_OUTLIER],
  energyOutlierCount: 1,
  ...overrides,
});

function renderTab(props: { fleetId?: string; noFleets?: boolean } = {}) {
  return render(
    <MemoryRouter>
      <EnergyTab fleetId={props.fleetId} noFleets={props.noFleets ?? false} />
    </MemoryRouter>,
  );
}

/** Wait until all four panels have settled (no "Loading" text). */
async function settled() {
  const PANELS = [
    "energy-kpi-row",
    "energy-panel-depot-public",
    "energy-panel-fleets",
    "energy-panel-vehicles",
  ];
  await waitFor(() => {
    for (const id of PANELS) {
      expect(screen.getByTestId(id).textContent, id).not.toMatch(/Loading/);
    }
  });
}

beforeEach(() => mock.mockReset());

// ─── Request URL ──────────────────────────────────────────────────────────────

describe("EnergyTab — request URL", () => {
  it("fetches /api/v1/fleet-intelligence/energy with fleetId query param", async () => {
    mock.mockReturnValue(json(energyBody()));

    renderTab({ fleetId: "demo-rental-carshare" });
    await settled();

    expect(mock).toHaveBeenCalledOnce();
    const url = new URL(String(mock.mock.calls[0][0]));
    expect(url.pathname).toBe("/api/v1/fleet-intelligence/energy");
    expect(url.searchParams.get("fleetId")).toBe("demo-rental-carshare");
  });

  it("fetches /energy without fleetId when no fleet selected", async () => {
    mock.mockReturnValue(json(energyBody()));

    renderTab(); // no fleetId
    await settled();

    const url = new URL(String(mock.mock.calls[0][0]));
    expect(url.pathname).toBe("/api/v1/fleet-intelligence/energy");
    expect(url.searchParams.has("fleetId")).toBe(false);
  });
});

// ─── noFleets — unavailable without request ───────────────────────────────────

describe("EnergyTab — noFleets", () => {
  it("shows Unavailable with NO_FLEETS_REASON and makes no request", async () => {
    renderTab({ noFleets: true });

    await waitFor(() =>
      expect(screen.getByTestId("energy-kpi-kwh").textContent).not.toMatch(
        /Loading/,
      ),
    );

    expect(mock).not.toHaveBeenCalled();

    // All four panel containers show "Unavailable"
    for (const id of [
      "energy-kpi-kwh",
      "energy-panel-depot-public",
      "energy-panel-fleets",
      "energy-panel-vehicles",
    ]) {
      expect(
        screen.getByTestId(id).textContent,
        `${id} should contain Unavailable`,
      ).toContain("Unavailable");
    }

    // Reason text should appear somewhere in the tab
    expect(screen.getByTestId("energy-tab").textContent).toContain(
      NO_FLEETS_REASON,
    );
  });
});

// ─── HTTP errors → SOURCE_FAILED_REASON ──────────────────────────────────────

describe("EnergyTab — non-200 responses", () => {
  it.each([
    ["500 Internal Server Error", 500],
    ["503 Service Unavailable", 503],
    ["404 Not Found", 404],
  ])("%s → Unavailable with SOURCE_FAILED_REASON", async (_label, status) => {
    mock.mockReturnValue(json({ error: "server error" }, status));

    renderTab({ fleetId: "fleet-a" });
    await settled();

    expect(screen.getByTestId("energy-tab").textContent).toContain(
      SOURCE_FAILED_REASON,
    );
    expect(screen.getByTestId("energy-kpi-kwh").textContent).toContain(
      "Unavailable",
    );
  });
});

// ─── Bad shape → UNEXPECTED_SHAPE_REASON ─────────────────────────────────────

describe("EnergyTab — bad response shape", () => {
  it("missing vehicles array → Unavailable with UNEXPECTED_SHAPE_REASON", async () => {
    const badBody = energyBody({ vehicles: undefined });
    mock.mockReturnValue(json(badBody));

    renderTab({ fleetId: "fleet-a" });
    await settled();

    expect(screen.getByTestId("energy-tab").textContent).toContain(
      UNEXPECTED_SHAPE_REASON,
    );
  });

  it("missing dataMonth → Unavailable with UNEXPECTED_SHAPE_REASON", async () => {
    const badBody = energyBody({ dataMonth: undefined });
    mock.mockReturnValue(json(badBody));

    renderTab({ fleetId: "fleet-a" });
    await settled();

    expect(screen.getByTestId("energy-tab").textContent).toContain(
      UNEXPECTED_SHAPE_REASON,
    );
  });
});

// ─── Null summary → NO_DATA_REASON ───────────────────────────────────────────

describe("EnergyTab — null summary", () => {
  it("null summary → Unavailable with NO_DATA_REASON", async () => {
    mock.mockReturnValue(
      json(energyBody({ summary: null, fleets: [], vehicles: [], energyOutlierCount: 0 })),
    );

    renderTab({ fleetId: "fleet-a" });
    await settled();

    expect(screen.getByTestId("energy-tab").textContent).toContain(
      NO_DATA_REASON,
    );
    expect(screen.getByTestId("energy-kpi-kwh").textContent).toContain(
      "Unavailable",
    );
  });
});

// ─── Data renders correctly ───────────────────────────────────────────────────

describe("EnergyTab — data state", () => {
  it("renders KPI values from summary", async () => {
    mock.mockReturnValue(json(energyBody()));

    renderTab({ fleetId: "demo-rental-carshare" });
    await settled();

    // D5 item 1: Energy used (kWh)
    const kwhKpi = screen.getByTestId("energy-kpi-kwh-value");
    expect(kwhKpi.textContent).toContain("kWh");
    // 1234.5 kWh formatted with 1dp
    expect(kwhKpi.textContent).toContain("1,234.5");

    // Energy cost (whole-dollar)
    const costKpi = screen.getByTestId("energy-kpi-cost-value");
    expect(costKpi.textContent).toContain("$346"); // fmtMoneyWhole(345.67) = $346

    // Cost per kWh (3dp — fmtCostPerKwh uses minimumFractionDigits: 3)
    const cpkKpi = screen.getByTestId("energy-kpi-cost-per-kwh-value");
    expect(cpkKpi.textContent).toContain("$0.280");

    // Depot share (percentage, 1dp)
    const dsKpi = screen.getByTestId("energy-kpi-depot-share-value");
    expect(dsKpi.textContent).toContain("48.6%");
  });

  it("renders depot vs public panel (D5 item 2)", async () => {
    mock.mockReturnValue(json(energyBody()));

    renderTab({ fleetId: "demo-rental-carshare" });
    await settled();

    const panel = screen.getByTestId("energy-panel-depot-public");
    expect(panel.textContent).toContain("Depot");
    expect(panel.textContent).toContain("Public");
    // Depot kWh appears
    expect(panel.textContent).toContain("600.0 kWh");
    // Depot cost in fmtMoney format
    expect(panel.textContent).toContain("$90.10");
  });

  it("renders by-fleet panel (D5 item 3)", async () => {
    mock.mockReturnValue(json(energyBody()));

    renderTab({ fleetId: "demo-rental-carshare" });
    await settled();

    const panel = screen.getByTestId("energy-panel-fleets");
    expect(panel.textContent).toContain("demo-rental-carshare");
  });

  it("renders vehicle links to /vehicles/management/<id> (D5 item 4)", async () => {
    mock.mockReturnValue(json(energyBody()));

    renderTab({ fleetId: "demo-rental-carshare" });
    await settled();

    const panel = screen.getByTestId("energy-panel-vehicles");
    const veh1Link = within(panel).getByRole("link", { name: "VEH-1" });
    expect(veh1Link).toHaveAttribute("href", "/vehicles/management/VEH-1");
  });

  it("shows outlier warning for VEH-1 and dash for VEH-2", async () => {
    mock.mockReturnValue(json(energyBody()));

    renderTab({ fleetId: "demo-rental-carshare" });
    await settled();

    const panel = screen.getByTestId("energy-panel-vehicles");
    // VEH-1 has energyOutlier → ×1.42 vs cohort
    expect(panel.textContent).toContain("×1.42 vs cohort");
    // VEH-2 has no outlier → "—"
    expect(panel.textContent).toContain("—");
  });
});

// ─── Null ratios render "Unavailable" ────────────────────────────────────────

describe("EnergyTab — null ratios", () => {
  it("null costPerKwh and depotKwhShare in summary → 'Unavailable' in KPI cards", async () => {
    const summaryNullRatios = { ...SUMMARY, costPerKwh: null, depotKwhShare: null };
    mock.mockReturnValue(json(energyBody({ summary: summaryNullRatios })));

    renderTab({ fleetId: "fleet-a" });
    await settled();

    // Cards show "Unavailable" text
    expect(screen.getByTestId("energy-kpi-cost-per-kwh").textContent).toContain(
      "Unavailable",
    );
    expect(screen.getByTestId("energy-kpi-depot-share").textContent).toContain(
      "Unavailable",
    );
    // Cards are in the unavailable panel state, not "data"
    expect(
      screen.getByTestId("energy-kpi-cost-per-kwh").getAttribute("data-panel-state"),
    ).toBe("unavailable");
    expect(
      screen.getByTestId("energy-kpi-depot-share").getAttribute("data-panel-state"),
    ).toBe("unavailable");
    // The reason explains why the ratio is missing
    expect(screen.getByTestId("energy-kpi-cost-per-kwh").textContent).toContain(
      NO_KWH_RATIO_REASON,
    );
    // kWh and cost are still in data state
    expect(
      screen.getByTestId("energy-kpi-kwh-value").textContent,
    ).not.toContain("Unavailable");
  });

  it("null costPerKwh in vehicle row → 'Unavailable' in vehicle table cell", async () => {
    mock.mockReturnValue(json(energyBody({ vehicles: [VEH_NULL_RATIOS] })));

    renderTab({ fleetId: "fleet-a" });
    await settled();

    const panel = screen.getByTestId("energy-panel-vehicles");
    // Two "Unavailable" cells (costPerKwh and depotKwhShare for VEH_NULL_RATIOS)
    const count = (panel.textContent?.match(/Unavailable/g) ?? []).length;
    expect(count).toBeGreaterThanOrEqual(2);
  });
});

// ─── Pagination ───────────────────────────────────────────────────────────────

describe("EnergyTab — pagination", () => {
  it("shows only first 25 vehicles when count exceeds PAGE_SIZE", async () => {
    const manyVehicles = Array.from({ length: 30 }, (_, i) => ({
      ...VEH_NO_OUTLIER,
      vehicleId: `VEH-${String(i + 1).padStart(3, "0")}`,
    }));
    mock.mockReturnValue(
      json(energyBody({ vehicles: manyVehicles, energyOutlierCount: 0 })),
    );

    renderTab({ fleetId: "fleet-a" });
    await settled();

    const panel = screen.getByTestId("energy-panel-vehicles");
    // Visible vehicle links should be PAGE_SIZE (25), not 30
    const links = within(panel).getAllByRole("link");
    expect(links.length).toBe(25);

    // Header reports total count
    expect(panel.textContent).toContain("30");
  });
});

// ─── Contract edges the backend can emit ─────────────────────────────────────

describe("EnergyTab — nullable backend fields", () => {
  it("a fleetless vehicle and fleet row (all-fleets scope) render, not a shape error", async () => {
    mock.mockReturnValue(
      json(energyBody({
        fleets: [{ ...FLEET_ROW, fleetId: null }],
        vehicles: [{ ...VEH_NO_OUTLIER, fleetId: null }],
      })),
    );
    renderTab();
    await settled();
    expect(screen.getByTestId("energy-panel-fleets").textContent).toContain("No fleet");
    expect(screen.getByTestId("energy-tab").textContent).not.toContain(UNEXPECTED_SHAPE_REASON);
  });

  it("an energy outlier whose ADP ratio is null still shows the flag", async () => {
    mock.mockReturnValue(
      json(energyBody({
        vehicles: [{
          ...VEH_WITH_OUTLIER,
          energyOutlier: { flag: "both", ratioCohortEnergy: null, energyExcessUsd: null, severity: null },
        }],
      })),
    );
    renderTab({ fleetId: "demo-rental-carshare" });
    await settled();
    expect(screen.getByTestId("energy-panel-vehicles").textContent).toContain("Energy outlier");
  });

  it("a non-numeric amount is a shape error, never shown as 0", async () => {
    mock.mockReturnValue(json(energyBody({ vehicles: [{ ...VEH_NO_OUTLIER, kwh: "12.0" }] })));
    renderTab({ fleetId: "demo-rental-carshare" });
    await settled();
    expect(screen.getByTestId("energy-tab").textContent).toContain(UNEXPECTED_SHAPE_REASON);
  });
});

// ─── Never shows $0 ───────────────────────────────────────────────────────────

describe("EnergyTab — never shows $0 for missing data", () => {
  it("unavailable panels show no raw $0", async () => {
    mock.mockReturnValue(json({ error: "fail" }, 500));

    renderTab({ fleetId: "fleet-a" });
    await settled();

    const tab = screen.getByTestId("energy-tab");
    expect(tab.textContent).not.toMatch(/(^|[^\d.,])0(\.0+)?(?![\d.,])/);
  });
});

// ─── Loading state (last: the deferred mock is resolved at end for clean teardown) ──

describe("EnergyTab — loading", () => {
  it("shows loading indicators before the response arrives", async () => {
    // Deferred promise — resolveResponse() is called at end so the promise chain
    // drains before RTL's cleanup, preventing "setState after unmount" warnings.
    // Pattern from CpmModelView.provenanceLoadGate.test.tsx.
    let resolveResponse!: () => void;
    const pendingPromise = new Promise<Response>((resolve) => {
      resolveResponse = () =>
        resolve({
          ok: true,
          json: async () => energyBody(),
        } as unknown as Response);
    });
    mock.mockReturnValueOnce(pendingPromise);

    renderTab({ fleetId: "demo-rental-carshare" });

    // Yield to let the useEffect fire and set panel to loading.
    await new Promise((r) => setTimeout(r, 0));

    expect(screen.getByTestId("energy-kpi-kwh").textContent).toMatch(/Loading/);

    // Resolve so the promise chain drains before teardown.
    resolveResponse();
  });
});
