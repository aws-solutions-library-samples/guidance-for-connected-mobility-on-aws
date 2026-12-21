// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Cost screen — panels read the FI API (G6-D8). Every panel is fleet-scoped;
// unavailable/null never renders as $0; month label comes from yearMonth.

import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
  isDemoMode: () => false,
}));

const ADMIN = {
  isAdmin: true,
  isOperator: false,
  isViewer: false,
  isGuest: false,
  isConnectAgent: false,
  isEngineer: false,
  isDispatcher: false,
  canWrite: true,
  fleetIds: [] as string[],
};
const role = vi.hoisted(() => ({ current: null as unknown }));
vi.mock("@/auth/useUserRole", () => ({ useUserRole: () => role.current }));

import { authFetch } from "../../utils/authFetch";
import FleetCostDashboard, { fmtMoney, fmtMoneyWhole } from "./FleetCostDashboard";
import { NO_DATA_REASON } from "./PanelUnavailable";
import { FleetFilterProvider } from "../fleet-filter/FleetFilter";
import { FleetIntelligenceOverview } from "../fleet-intelligence/overview/FleetIntelligenceOverview";
import { NOT_CONNECTED_REASON } from "../fleet-intelligence/overview/overviewSources";
import { fmtCpm, NO_COST_DATA } from "../fleet-intelligence/overview/overviewFormat";
import { COST_PERIOD_LABEL } from "../fleet-intelligence/overview/fiApiSources";
import { SOURCE_FAILED_REASON } from "../fleet-intelligence/overview/tileContract";
import { NO_FLEETS_REASON } from "../fleet-intelligence/overview/useTileSource";
import { UNEXPECTED_SHAPE_REASON } from "../fleet-intelligence/overview/fiApiSources";
import {
  cpmBody,
  FLEET_CPM,
  json,
  lifecycleBody,
  outliersBody,
  queueBody,
} from "../fleet-intelligence/overview/__tests__/fiApiFixtures";

const mockFetch = vi.mocked(authFetch);

const FI = "/api/v1/fleet-intelligence";

// Valid FI /cost body with data (G6-D4 shape).
const costBody = () => ({
  dataMonth: "2026-10",
  summary: {
    yearMonth: "2026-10",
    totalCost: 48250,
    avgCostPerVehicle: 2412.5,
    // Real fraction from the builder (2026-10: maint/total). Non-zero so the
    // format test can distinguish "0.2857..." (broken) from "28.6%" (correct).
    maintenanceRatio: 0.2857142857142857,
    vehicleCount: 20,
  },
  breakdown: {
    yearMonth: "2026-10",
    energy: 30000,
    maintenance: 18250,
    lease: 0,
    insurance: 0,
    // G6-D4 / call 16: builder emits "totalCost" (not "total"). Test fixture
    // matches the real builder output so parseFiCost doesn't reject it.
    totalCost: 48250,
  },
  trend: [
    { yearMonth: "2026-09", totalCost: 51000 },
    { yearMonth: "2026-10", totalCost: 48250 },
  ],
  computedAt: "2026-10-02T02:00:00Z",
  provenance: "generated",
});

// Valid /cpm/outliers body (new G6-D4 shape with flag/severity/ratioCohort).
const outliersBodyV2 = () => ({
  fleetMeanCpm: 1.25,
  data: [
    {
      group: "VEH-TEST-0001",
      cpm: 2.5,
      totalCost: 4200,
      totalMiles: 1680,
      yearMonth: "2026-10",
      fleetId: "FLEET-MERIDIAN-ONBOARD",
      flag: "total",
      // ADP emits "attention", "soon", or "routine" (not "high"/"critical").
      severity: "attention",
      ratioCohort: 2.0,
      cohortMedianCpm: 1.25,
      ownMeanCpm: 2.1,
      method: "iqr",
    },
  ],
  computedAt: "2026-10-02T02:00:00Z",
  provenance: "generated",
});

const costActionsBody = () => ({
  data: [
    {
      recordId: "ca-abc123",
      vehicleId: "VEH-TEST-0001",
      fleetId: "FLEET-MERIDIAN-ONBOARD",
      action: "schedule_inspection",
      month: "2026-10",
      cause: "repeat_repair",
      findingId: "AVX-FIND-001",
      createdAt: "2026-10-03T10:00:00Z",
      decidedByYou: true,
    },
  ],
});

type Handler = () => Promise<Response>;

function serve(h: Record<string, Handler>) {
  mockFetch.mockImplementation((input: RequestInfo | URL) => {
    const u = new URL(String(input));
    const key = u.pathname.endsWith("/cpm")
      ? `${u.pathname}?groupBy=${u.searchParams.get("groupBy")}`
      : u.pathname;
    const f = h[key];
    return f ? f() : Promise.reject(new Error(`unexpected ${key}`));
  });
}

// "Empty but valid" for each FI path — every field absent or null/[].
const EMPTY: Record<string, Handler> = {
  [`${FI}/cost`]: () => json({ dataMonth: null, summary: null, breakdown: null, trend: [], computedAt: "2026-10-02T02:00:00Z", provenance: "unknown" }),
  [`${FI}/cpm?groupBy=model`]: () => json({ groupBy: "model", data: [], provenance: "unknown", computedAt: cpmBody().computedAt }),
  [`${FI}/cpm?groupBy=vehicle`]: () => json({ ...cpmBody(), data: [] }),
  [`${FI}/cpm/outliers`]: () => json({ fleetMeanCpm: 0, data: [], computedAt: outliersBody().computedAt, provenance: "unknown" }),
  [`${FI}/cost-actions`]: () => json({ data: [] }),
  [`${FI}/lifecycle`]: () => json(lifecycleBody()),
  [`${FI}/actions`]: () => json(queueBody()),
};

const FAILING: Record<string, Handler> = Object.fromEntries(
  Object.keys(EMPTY).map((k) => [k, () => json({ error: "Internal error" }, 500)]),
);

const WITH_DATA: Record<string, Handler> = {
  ...EMPTY,
  [`${FI}/cost`]: () => json(costBody()),
  [`${FI}/cpm?groupBy=model`]: () =>
    json({
      groupBy: "model",
      data: [{ group: "Azimuth", cpm: 1.4, totalCost: 3500, totalMiles: 2500, vehicleCount: 3 }],
      provenance: "generated",
      computedAt: cpmBody().computedAt,
    }),
  [`${FI}/cpm?groupBy=vehicle`]: () => json(cpmBody()),
  [`${FI}/cpm/outliers`]: () => json(outliersBodyV2()),
  [`${FI}/cost-actions`]: () => json(costActionsBody()),
};

/** All panels that must settle (not show "Loading"). */
const PANELS = [
  "cost-panel-cpm-model",
  "cost-kpi-total-mtd",
  "cost-kpi-cpm",
  "cost-kpi-per-vehicle",
  "cost-kpi-maintenance",
  "cost-panel-trend",
  "cost-panel-breakdown",
  "cost-panel-outliers",
  "cost-panel-actions",
  "cost-panel-agent-activity",
  "cost-panel-fleet-comparison",
];

/**
 * Panels that must show Unavailable when ALL sources fail.
 * cost-panel-actions: Unavailable when /cost-actions returns 500.
 */
const PANELS_MUST_UNAVAIL_ON_FAIL = PANELS;

/**
 * Panels that must show Unavailable when sources return empty/null data.
 * cost-panel-actions is excluded: empty data (no recorded actions) is not "unavailable".
 */
const PANELS_MUST_UNAVAIL_ON_EMPTY = PANELS.filter((p) => p !== "cost-panel-actions");

/** A zero in any form: 0, 0.0, $0.00, 0%, (0). */
const ZERO = /(^|[^\d.,])0(\.0+)?(?![\d.,])/;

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

beforeEach(() => {
  mockFetch.mockReset();
  sessionStorage.clear();
  role.current = { ...ADMIN };
});

describe("Cost screen: missing data reads Unavailable, never 0", () => {
  it.each([
    ["every source answers with no data (null/empty)", EMPTY, PANELS_MUST_UNAVAIL_ON_EMPTY],
    ["every source fails", FAILING, PANELS_MUST_UNAVAIL_ON_FAIL],
  ])(
    "%s: each panel reads Unavailable with a reason and shows no zero",
    async (_label, handlers, mustUnavail) => {
      serve(handlers as Record<string, Handler>);
      renderCost();
      await settled();

      for (const id of mustUnavail) {
        const panel = screen.getByTestId(id);
        expect(
          within(panel).getByText("Unavailable"),
          `${id} should show Unavailable`,
        ).toBeInTheDocument();
        expect(
          panel.textContent,
          `${id} shows a zero for missing data: ${panel.textContent}`,
        ).not.toMatch(ZERO);
      }

      // Reason specificity: failures → SOURCE_FAILED, empty → NO_DATA / NO_COST_DATA.
      if (handlers === FAILING) {
        for (const id of [
          "cost-panel-cpm-model",
          "cost-kpi-total-mtd",
          "cost-panel-trend",
          "cost-panel-breakdown",
          "cost-panel-outliers",
        ]) {
          expect(screen.getByTestId(id).textContent, id).toContain(SOURCE_FAILED_REASON);
        }
      } else {
        for (const id of [
          "cost-panel-cpm-model",
          "cost-kpi-total-mtd",
          "cost-panel-trend",
          "cost-panel-breakdown",
          "cost-panel-outliers",
        ]) {
          expect(screen.getByTestId(id).textContent, id).toContain(NO_DATA_REASON);
        }
        expect(screen.getByTestId("cost-kpi-cpm").textContent).toContain(NO_COST_DATA);
      }

      for (const id of ["cost-panel-agent-activity", "cost-panel-fleet-comparison"]) {
        expect(
          within(screen.getByTestId(id)).getByText(NOT_CONNECTED_REASON),
          id,
        ).toBeInTheDocument();
      }
    },
  );

  it("with data, shows the numbers and a real zero included", async () => {
    serve(WITH_DATA);
    renderCost();
    await settled();

    // No Unavailable on the data panels.
    for (const id of PANELS.filter(
      (p) =>
        !["cost-panel-agent-activity", "cost-panel-fleet-comparison"].includes(p),
    )) {
      expect(
        within(screen.getByTestId(id)).queryByText("Unavailable"),
        id,
      ).toBeNull();
    }

    // KPI headline uses fmtMoneyWhole (whole dollars, no cents).
    expect(screen.getByTestId("cost-kpi-total-mtd-value").textContent).toBe(
      fmtMoneyWhole(48250),
    );
    // Maintenance ratio of 0.2857... formatted as a percentage (C1): fraction × 100, 1 dp.
    expect(screen.getByTestId("cost-kpi-maintenance-value").textContent).toBe("28.6%");
    // Outlier row present.
    expect(screen.getByTestId("cost-panel-outliers").textContent).toContain("VEH-TEST-0001");

    // G6-D8: year-month label, not "MTD".
    expect(screen.getByTestId("cost-kpi-total-mtd").textContent).toContain("2026-10");
    expect(screen.getByTestId("cost-kpi-total-mtd").textContent).not.toMatch(
      /Month-to-date|MTD/,
    );

    // Recorded cost actions panel.
    expect(screen.getByTestId("cost-panel-actions").textContent).toContain(
      "Schedule inspection",
    );
    expect(screen.getByTestId("cost-panel-actions").textContent).toContain(
      "Repeat repair",
    );
  });

  it("outlier ratioCohort absent → shows Unavailable cell, not a zero", async () => {
    const noRatio = () => ({
      fleetMeanCpm: 1.25,
      data: [
        {
          group: "VEH-TEST-0001",
          cpm: 2.5,
          totalCost: 4200,
          totalMiles: 1680,
          yearMonth: "2026-10",
          fleetId: "FLEET-MERIDIAN-ONBOARD",
          flag: "total",
          severity: "attention",
          computedAt: "2026-10-02T02:00:00Z",
          provenance: "generated",
          // ratioCohort absent
        },
      ],
      computedAt: "2026-10-02T02:00:00Z",
      provenance: "generated",
    });
    serve({ ...WITH_DATA, [`${FI}/cpm/outliers`]: () => json(noRatio()) });
    renderCost();
    await settled();
    const panel = screen.getByTestId("cost-panel-outliers");
    expect(panel.textContent).not.toMatch(ZERO);
    // The ratio cell shows "Unavailable".
    expect(panel.textContent).toContain("Unavailable");
  });

  it("outlier ratioCohort: null (backend sends null for NULL SQL value) → shows Unavailable cell", async () => {
    const nullRatio = () => ({
      fleetMeanCpm: 1.25,
      data: [
        {
          group: "VEH-TEST-0002",
          cpm: 2.5,
          totalCost: 4200,
          totalMiles: 1680,
          yearMonth: "2026-10",
          fleetId: "FLEET-MERIDIAN-ONBOARD",
          flag: "total",
          severity: "attention",
          // Backend now sends null (not absent, not 0) for NULL ratio_cohort.
          ratioCohort: null,
          computedAt: "2026-10-02T02:00:00Z",
          provenance: "generated",
        },
      ],
      computedAt: "2026-10-02T02:00:00Z",
      provenance: "generated",
    });
    serve({ ...WITH_DATA, [`${FI}/cpm/outliers`]: () => json(nullRatio()) });
    renderCost();
    await settled();
    const panel = screen.getByTestId("cost-panel-outliers");
    expect(panel.textContent).not.toMatch(ZERO);
    expect(panel.textContent).toContain("Unavailable");
  });

  it("outlier rows with missing group are a shape error, not no-data", async () => {
    const badRow = () => ({
      fleetMeanCpm: 1.25,
      data: [{ group: "", cpm: 2.5, flag: "total", severity: "high" }],
      computedAt: "2026-10-02T02:00:00Z",
      provenance: "generated",
    });
    serve({ ...WITH_DATA, [`${FI}/cpm/outliers`]: () => json(badRow()) });
    renderCost();
    await settled();
    const panel = screen.getByTestId("cost-panel-outliers");
    expect(within(panel).getByText(UNEXPECTED_SHAPE_REASON)).toBeInTheDocument();
    expect(panel.textContent).not.toMatch(/No cost outliers/);
  });

  it("a fleetMeanCpm of 0 (no data) → outliers panel unavailable", async () => {
    serve({
      ...WITH_DATA,
      [`${FI}/cpm/outliers`]: () =>
        json({
          fleetMeanCpm: 0,
          data: [],
          computedAt: "2026-10-02T02:00:00Z",
          provenance: "unknown",
        }),
    });
    renderCost();
    await settled();
    expect(
      within(screen.getByTestId("cost-panel-outliers")).getByText("Unavailable"),
    ).toBeInTheDocument();
  });

  it("a non-zero fleetMeanCpm with empty data → real 'no outliers' with (0)", async () => {
    serve({
      ...WITH_DATA,
      [`${FI}/cpm/outliers`]: () =>
        json({
          fleetMeanCpm: 1.25,
          data: [],
          computedAt: "2026-10-02T02:00:00Z",
          provenance: "generated",
        }),
    });
    renderCost();
    await settled();
    const panel = screen.getByTestId("cost-panel-outliers");
    expect(within(panel).queryByText("Unavailable")).toBeNull();
    expect(within(panel).getByText("No cost outliers")).toBeInTheDocument();
    expect(panel.textContent).toContain("(0)");
  });

  it("carries no claim or control without anything behind it", async () => {
    serve(WITH_DATA);
    renderCost();
    await settled();
    // No stale buttons (G6-D8: no buttons without a handler).
    expect(
      screen.queryByRole("button", { name: /View All Outliers/i }),
    ).toBeNull();
    // The agent-activity link names the page it opens.
    const link = within(screen.getByTestId("cost-panel-agent-activity")).getByRole("link");
    expect(link.textContent).toBe("View cost recommendations");
    expect(link.getAttribute("href")).toBe("/fleet-costs/actions");
    // No "simulated" label anywhere (G6-D8).
    expect(
      screen.queryByText(/simulated/i),
    ).toBeNull();
  });

  it("a user with no fleets gets no portal-wide CPM by model read", async () => {
    role.current = { ...ADMIN, isAdmin: false, isOperator: true, fleetIds: [] };
    serve(WITH_DATA);
    render(
      <MemoryRouter>
        <FleetFilterProvider>
          <FleetCostDashboard />
        </FleetFilterProvider>
      </MemoryRouter>,
    );
    await settled();
    expect(
      within(screen.getByTestId("cost-panel-cpm-model")).getByText(NO_FLEETS_REASON),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("cost-kpi-cpm")).getByText(NO_FLEETS_REASON),
    ).toBeInTheDocument();
    const fi = mockFetch.mock.calls
      .map((c) => new URL(String(c[0])))
      .filter((u) => u.pathname.startsWith(FI));
    expect(fi).toEqual([]);
  });
});

describe("Cost screen headline cost per mile", () => {
  it("is the overview's Fleet Intelligence figure, with its period and time", async () => {
    serve(WITH_DATA);
    render(
      <MemoryRouter>
        <FleetIntelligenceOverview />
        <FleetCostDashboard />
      </MemoryRouter>,
    );
    await waitFor(() =>
      expect(
        screen.getByTestId("fi-tile-cost").getAttribute("data-tile-state"),
      ).toBe("data"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("cost-kpi-cpm").getAttribute("data-panel-state")).toBe(
        "data",
      ),
    );
    const overview = screen.getByTestId("cost-cpm-value").textContent;
    expect(overview).toBe(fmtCpm(FLEET_CPM));
    expect(screen.getByTestId("cost-kpi-cpm-value").textContent).toBe(overview);
    expect(screen.getByTestId("cost-kpi-cpm-period").textContent).toBe(
      COST_PERIOD_LABEL,
    );
    expect(screen.getByTestId("cost-kpi-cpm-as-of").textContent).toBe(
      screen.getByTestId("fi-tile-cost-as-of").textContent,
    );
  });

  it("follows the top-nav fleet, like the overview", async () => {
    serve(WITH_DATA);
    sessionStorage.setItem("cms-fleet-filter-id", "FLEET-MERIDIAN-ONBOARD");
    render(
      <MemoryRouter>
        <FleetFilterProvider>
          <FleetCostDashboard />
        </FleetFilterProvider>
      </MemoryRouter>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("cost-kpi-cpm").getAttribute("data-panel-state")).toBe(
        "data",
      ),
    );
    const fi = mockFetch.mock.calls
      .map((c) => new URL(String(c[0])))
      .filter((u) => u.pathname.startsWith(FI));
    const headline = fi.filter(
      (u) =>
        u.searchParams.get("groupBy") === "vehicle" ||
        u.pathname.endsWith("/cpm/outliers"),
    );
    // 3 calls: /cpm?groupBy=vehicle from readCost, /cpm/outliers from readCost,
    // and /cpm/outliers from the direct outlier panel read.
    expect(headline.length).toBeGreaterThanOrEqual(2);
    for (const u of headline) {
      expect(u.searchParams.get("fleetId"), u.pathname).toBe(
        "FLEET-MERIDIAN-ONBOARD",
      );
    }
  });
});

describe("Cost screen money format (G6-D8: $X,XXX.XX)", () => {
  it("fmtMoney always 2 dp with commas", () => {
    expect(fmtMoney(116)).toBe("$116.00");
    expect(fmtMoney(1234.56)).toBe("$1,234.56");
    expect(fmtMoney(48250)).toBe("$48,250.00");
    expect(fmtMoney(0)).toBe("$0.00");
  });
});

// ─── W2: Severity bands pinned (F_severity_attention_info) ────────────────────

describe("Cost screen outlier severity bands (W2)", () => {
  /** Builds an outliers body with exactly one row of the given severity. */
  const oneOutlierOfSeverity = (severity: string, ratioCohort: number | null = 2.0) => ({
    fleetMeanCpm: 1.25,
    data: [
      {
        group: "VEH-SV-001",
        cpm: 2.5,
        totalCost: 4200,
        totalMiles: 1680,
        yearMonth: "2026-10",
        fleetId: "FLEET-MERIDIAN-ONBOARD",
        flag: "total",
        severity,
        ratioCohort,
        cohortMedianCpm: 1.25,
        ownMeanCpm: 2.1,
        method: "iqr",
      },
    ],
    computedAt: "2026-10-02T02:00:00Z",
    provenance: "generated",
  });

  it.each([
    ["attention", "status-error"],
    ["soon", "status-warning"],
    ["routine", "status-info"],
  ] as const)(
    "severity '%s' → indicator class contains '%s'",
    async (severity, expectedClass) => {
      serve({
        ...WITH_DATA,
        [`${FI}/cpm/outliers`]: () => json(oneOutlierOfSeverity(severity, null)),
        // null ratioCohort so the ratio column doesn't add its own "warning" StatusIndicator.
      });
      renderCost();
      await settled();
      const panel = screen.getByTestId("cost-panel-outliers");
      // F_severity_attention_info: if "attention" maps to "info" not "error",
      // querySelectorAll('[class*="status-error"]') returns 0.
      const indicators = panel.querySelectorAll(`[class*="${expectedClass}"]`);
      expect(
        indicators.length,
        `severity="${severity}" should render a StatusIndicator with class containing "${expectedClass}"`,
      ).toBeGreaterThan(0);
    },
  );
});

// ─── W3: Capped recorded-actions count (F_capped_ignored / F_capped_not_rendered) ────────────

describe("Cost screen recorded-actions capped count (W3)", () => {
  it("truncated: false → counter shows (N) without ≥", async () => {
    serve({
      ...WITH_DATA,
      [`${FI}/cost-actions`]: () =>
        json({
          data: [costActionsBody().data[0]],
          truncated: false,
        }),
    });
    renderCost();
    await settled();
    const panel = screen.getByTestId("cost-panel-actions");
    // Counter "(1)" without "≥".
    expect(panel.textContent).toContain("(1)");
    expect(panel.textContent).not.toContain("≥");
  });

  it("truncated: true → counter shows (≥N) (F_capped_ignored / F_capped_not_rendered)", async () => {
    serve({
      ...WITH_DATA,
      [`${FI}/cost-actions`]: () =>
        json({
          data: [costActionsBody().data[0]],
          truncated: true,
        }),
    });
    renderCost();
    await settled();
    const panel = screen.getByTestId("cost-panel-actions");
    // F_capped_ignored (truncated always false) → shows "(1)" not "(≥1)".
    // F_capped_not_rendered (drops ≥) → shows "(1)" not "(≥1)".
    expect(panel.textContent).toContain("(≥1)");
    expect(panel.textContent).not.toMatch(/\((?!≥)1\)/);
  });
});


// ─── Null KPI paths: avgCostPerVehicle and maintenanceRatio ────────────────────
// (G6-D8: null KPIs show Unavailable, not $0 or 0%)
// Suggestion: F_ratio_null_shows_zero and F_avg_null_parsed_zero.

describe("Cost screen KPI null paths: avgCostPerVehicle and maintenanceRatio show Unavailable", () => {
  it("avgCostPerVehicle:null and maintenanceRatio:null → both KPIs show Unavailable (F_ratio_null_shows_zero, F_avg_null_parsed_zero)", async () => {
    // Serve a /cost body where the two nullable KPIs are null. The builder emits
    // null when the denominator is 0 (totalCost=0 for ratio, no vehicle ids for avg).
    serve({
      ...WITH_DATA,
      [`${FI}/cost`]: () =>
        json({
          ...costBody(),
          summary: {
            ...costBody().summary,
            avgCostPerVehicle: null,
            maintenanceRatio: null,
          },
        }),
    });
    renderCost();
    await settled();

    // F_avg_null_parsed_zero: if null parses as 0, the KPI shows "$0" instead of "Unavailable".
    const avgKpi = screen.getByTestId("cost-kpi-per-vehicle");
    expect(
      within(avgKpi).getByText("Unavailable"),
      "avgCostPerVehicle: null → KPI must show Unavailable",
    ).toBeInTheDocument();
    expect(avgKpi.textContent, "avgCostPerVehicle: null → KPI must not show $0").not.toMatch(ZERO);

    // F_ratio_null_shows_zero: if null parses as 0, the KPI shows "0.0%" instead of "Unavailable".
    const ratioKpi = screen.getByTestId("cost-kpi-maintenance");
    expect(
      within(ratioKpi).getByText("Unavailable"),
      "maintenanceRatio: null → KPI must show Unavailable",
    ).toBeInTheDocument();
    expect(ratioKpi.textContent, "maintenanceRatio: null → KPI must not show 0.0%").not.toContain("0.0%");
  });
});


// ─── G6-S1 fix 1: outlier vehicleId link is percent-encoded (S1-encodeURI) ────
// Security review Suggestion 1: encodeURIComponent(item.vehicleId) in the href.
// A vehicleId like "../../admin" must NOT resolve to /admin; the prefix
// /vehicles/management/ must be preserved after browser resolution.

describe("Cost screen outlier link: vehicleId is percent-encoded (G6-S1-fix1)", () => {
  it("a vehicleId of '../../admin' produces an href that keeps the /vehicles/management/ prefix (F_outlier_vehicleId_unencoded)", async () => {
    const traversalId = "../../admin";
    serve({
      ...WITH_DATA,
      [`${FI}/cpm/outliers`]: () =>
        json({
          fleetMeanCpm: 1.25,
          data: [
            {
              group: traversalId,
              cpm: 2.5,
              totalCost: 4200,
              totalMiles: 1680,
              yearMonth: "2026-10",
              fleetId: "FLEET-MERIDIAN-ONBOARD",
              flag: "total",
              severity: "attention",
              ratioCohort: 2.0,
              cohortMedianCpm: 1.25,
              ownMeanCpm: 2.1,
              method: "iqr",
            },
          ],
          computedAt: "2026-10-02T02:00:00Z",
          provenance: "generated",
        }),
    });
    renderCost();
    await settled();

    const panel = screen.getByTestId("cost-panel-outliers");
    // F_outlier_vehicleId_unencoded: if encodeURIComponent is absent, the href
    // is /vehicles/management/../../admin, which the browser resolves to /admin
    // — stripping the prefix. Encoded: /vehicles/management/..%2F..%2Fadmin.
    const link = within(panel).getByRole("link");
    const href = link.getAttribute("href") ?? "";
    // The href must start with /vehicles/management/.
    expect(href, "href must keep /vehicles/management/ prefix").toMatch(
      /^\/vehicles\/management\//,
    );
    // The href must not contain a literal unencoded slash after the prefix,
    // which would allow path traversal.  Encoded slashes appear as %2F.
    const afterPrefix = href.slice("/vehicles/management/".length);
    expect(
      afterPrefix,
      "vehicleId portion must not contain a literal slash (use %2F)",
    ).not.toContain("/");
  });
});

// ─── G6-S1 fix 2: summary with vehicleCount 0 → Unavailable, never "$0 · 0 vehicles" ─
// Security review Suggestion 2: parseFiCost must treat vehicleCount === 0 as
// Unavailable so a backend regression sends "Unavailable" rather than "$0 · 0 vehicles".

describe("Cost screen summary with vehicleCount 0 → Unavailable (G6-S1-fix2)", () => {
  it("a summary with vehicleCount 0 renders the KPI as Unavailable, not '$0 · 0 vehicles' (F_zero_vehicle_count_shows_data)", async () => {
    serve({
      ...WITH_DATA,
      [`${FI}/cost`]: () =>
        json({
          ...costBody(),
          // F_zero_vehicle_count_shows_data: if the vehicleCount > 0 guard is
          // absent, parseFiCost accepts this as valid data and the Total-Fleet-Cost
          // KPI shows "$0 · 0 vehicles" — violating the "never $0" invariant.
          summary: {
            yearMonth: "2026-10",
            totalCost: 0,
            avgCostPerVehicle: null,
            maintenanceRatio: null,
            vehicleCount: 0,
          },
        }),
    });
    renderCost();
    await settled();

    const kpi = screen.getByTestId("cost-kpi-total-mtd");
    // Must show Unavailable, not a dollar figure or "0 vehicles".
    expect(
      within(kpi).getByText("Unavailable"),
      "vehicleCount 0 → Total-Fleet-Cost KPI must show Unavailable",
    ).toBeInTheDocument();
    expect(
      kpi.textContent,
      "vehicleCount 0 → KPI must not show any digit (no '$0', no '0 vehicles')",
    ).not.toMatch(ZERO);
    expect(
      kpi.textContent,
      "vehicleCount 0 → KPI must not mention '0 vehicles'",
    ).not.toContain("0 vehicles");
  });
});



// ── issues/2026-10-09-lifecycle-count-and-labels/ ──

describe("Cost screen — 'N vehicles billed' support text", () => {
  it("Total Fleet Cost card reads 'vehicles billed', not just 'vehicles'", async () => {
    serve(WITH_DATA);
    renderCost();
    await settled();
    const kpi = screen.getByTestId("cost-kpi-total-mtd");
    expect(kpi.textContent).toMatch(/\d+\s+vehicles billed/);
    // Mutation guard: a plain " N vehicles" string (no "billed") would match
    // "vehicles" but not the specific "vehicles billed" phrase.
    // issues/2026-10-09-lifecycle-count-and-labels/.
  });
});
