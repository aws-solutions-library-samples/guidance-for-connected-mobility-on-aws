// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Fleet Intelligence overview page (spec 2026-10-01-fi-overview-dashboard).
//
// The load-bearing test is the first one: with the sample flag off (which is
// every deployed build), Cost, its KPI card and Lifecycle show the Fleet
// Intelligence API's numbers with the API's times, every other tile reads
// "Unavailable", and NOTHING from the sample model reaches the page. It renders
// the real page with the real registry against a stubbed API, not injected
// sources, so a leak anywhere in the default path fails.

import React from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as fs from "fs";
import * as path from "path";

/** The top-nav picker's list as the staging fleets table holds it (2026-10-21): one rental fleet. */
const RENTAL_FLEET = { id: "demo-rental-carshare", name: "Rental / car share", fleetType: "rental" };
const DELIVERY_FLEET = { id: "demo-lastmile-delivery", name: "Last-mile delivery", fleetType: "delivery" };
const DEPOT_FLEETS = [
  DELIVERY_FLEET,
  { id: "demo-field-service", name: "Field service", fleetType: "field" },
  { id: "demo-city-public", name: "City / public sector", fleetType: "public" },
  { id: "FLEET-1780002982", name: "Test Fleet" },
];
type FleetListForTest = { status: "loading" } | { status: "failed" } | { status: "loaded"; fleets: { id: string; name: string; fleetType?: string }[] };
const LOADED_FLEETS: FleetListForTest = {
  status: "loaded",
  // One rental fleet + one neither-kind fleet: "All my fleets" only asks about rental.
  // Depot-typed fleets (delivery/field/public) are now utilization fleets (G9-D5) and
  // would require depot-specific mock responses in the overview tests.
  fleets: [RENTAL_FLEET, { id: "FLEET-1780002982", name: "Test Fleet" }],
};

const fleetFilter = vi.hoisted(() => ({ selectedFleetId: "__all__", fleetList: null as unknown }));
// The Action Queue tile reads the user's role since spec 2026-10-30-fi-queue-tile-approve; these
// tests render without an auth provider, so give them a viewer (the tile stays read-only, as before).
vi.mock("../../../../auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: false, isOperator: false, isViewer: true, isGuest: false, isConnectAgent: false,
    isEngineer: false, isDispatcher: false, canWrite: false, fleetIds: [],
  }),
}));
vi.mock("../../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: () => ({
    selectedFleetId: fleetFilter.selectedFleetId,
    setSelectedFleetId: () => {},
    pickerLockReason: null,
    setPickerLockReason: () => {},
    // A fresh object each call, as a provider re-render would give: the page keys on content.
    fleetList: JSON.parse(JSON.stringify(fleetFilter.fleetList)),
    setFleetList: () => {},
  }),
}));

vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));

import { authFetch } from "../../../../utils/authFetch";
import { FleetIntelligenceOverview, fmtUsd } from "../FleetIntelligenceOverview";
import { NOT_CONNECTED_REASON, type OverviewSources } from "../overviewSources";
import { buildSampleData } from "../sampleData";
import { formatAsOf, MISSING_AS_OF_REASON, SOURCE_FAILED_REASON, type TileResult } from "../tileContract";
import { NO_FLEETS_REASON } from "../useTileSource";
import { RECALLS_RECOMMENDATIONS_ROUTE, TILE_ORDER, type OverviewTileData, type TileId } from "../overviewTypes";
import AgentActivityFeed, { AgentActivityList } from "../../../tco/AgentActivityFeed";
import { FLEET_LIST_UNAVAILABLE_REASON, NOT_AUTHORIZED_REASON, QUEUE_UNAVAILABLE_REASON, UTILIZATION_APPLIES_TO } from "../fiApiSources";
import { fmtCpm, NO_COST_DATA } from "../overviewFormat";
import { COST_PERIOD_LABEL } from "../fiApiSources";
import {
  colorChartsStatusCritical,
  colorChartsStatusMedium,
  colorChartsStatusPositive,
} from "@cloudscape-design/design-tokens";
import { cpmBody, CPM_AT, FLEET_CPM, healthyFi, json, LIFECYCLE_AT, OUTLIERS_AT, outliersBody, QUEUE_AT, RECALLS_AT, recallsBody, serveFi, WARRANTY_AT, warrantySummaryBody, depotUtilizationBody7 } from "./fiApiFixtures";
const mockFetch = vi.mocked(authFetch);
const fetchedUrls = () => mockFetch.mock.calls.map((c) => new URL(String(c[0])));
/** Tiles with a real source (spec § Phase 2 + fi-action-queue-stage-a Group 5 + fi-rebalancing-stage-e Group 7); the KPI card that reads the Cost tile is wired with it. */
const WIRED_TILES: TileId[] = ["cost", "lifecycle", "actionQueue", "activity", "recalls", "warranty", "utilization"];
const UNWIRED_TILES = TILE_ORDER.filter((id) => !WIRED_TILES.includes(id));
const UNWIRED_KPIS: readonly string[] = [] as const;

const FLAG = "VITE_FI_OVERVIEW_SAMPLE_DATA";
const NO_TREND_TEXT = "No trend from this source";
const NOW = new Date(2026, 9, 1, 10, 30); // Oct 1, 10:30 AM local

const LocationProbe = () => {
  const { pathname, search } = useLocation();
  return <div data-testid="location">{pathname + search}</div>;
};

const tree = (props: React.ComponentProps<typeof FleetIntelligenceOverview>) => (
  <MemoryRouter initialEntries={["/fleet-intelligence/overview"]}>
    <Routes>
      <Route path="*" element={<><FleetIntelligenceOverview now={NOW} {...props} /><LocationProbe /></>} />
    </Routes>
  </MemoryRouter>
);

function renderPage(props: React.ComponentProps<typeof FleetIntelligenceOverview> = {}) {
  const r = render(tree(props));
  return { ...r, rerenderPage: (p: React.ComponentProps<typeof FleetIntelligenceOverview> = props) => r.rerender(tree(p)) };
}

const tile = (id: TileId) => screen.getByTestId(`fi-tile-${id}`);
/** KPI band cards and the tile each one reads. */
const KPI_IDS = ["cost", "utilization", "recalls", "warranty"] as const;

async function settled() {
  await waitFor(() => {
    for (const id of TILE_ORDER) expect(tile(id).getAttribute("data-tile-state")).not.toBe("loading");
  });
}

/** Every string the sample model could put on screen. */
function sampleSentinels(): string[] {
  const { data } = buildSampleData(NOW);
  const s = new Set<string>();
  data.actionQueue.items.forEach((i) => {
    s.add(i.recommendation);
    s.add(i.fleet);
    s.add(i.agent);
  });
  data.cost.outliers!.forEach((o) => {
    s.add(o.vin);
    if (o.model) s.add(o.model);
  });
  data.activity.entries.forEach((e) => s.add(e.message));
  ["MRD-2026-014", "MRD", "Rental / car share", "Last-mile delivery", "Field service", "City / public sector"].forEach((x) =>
    s.add(x),
  );
  return [...s];
}

/** A source that resolves to the given result. */
const resolved = <T,>(r: TileResult<T>) => vi.fn(async () => r);

function sourcesFrom(results: { [K in TileId]: TileResult<OverviewTileData[K]> }): OverviewSources {
  return {
    actionQueue: resolved(results.actionQueue),
    recalls: resolved(results.recalls),
    cost: resolved(results.cost),
    utilization: resolved(results.utilization),
    warranty: resolved(results.warranty),
    lifecycle: resolved(results.lifecycle),
    activity: resolved(results.activity),
  };
}

function sampleSources(): OverviewSources {
  const { data, as_of } = buildSampleData(NOW);
  const r = <K extends TileId>(k: K): TileResult<OverviewTileData[K]> => ({ state: "data", as_of: as_of[k], data: data[k] });
  return sourcesFrom({
    actionQueue: r("actionQueue"),
    recalls: r("recalls"),
    cost: r("cost"),
    utilization: r("utilization"),
    warranty: r("warranty"),
    lifecycle: r("lifecycle"),
    activity: r("activity"),
  });
}

beforeEach(() => {
  fleetFilter.selectedFleetId = "__all__";
  fleetFilter.fleetList = LOADED_FLEETS;
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
  mockFetch.mockReset();
  serveFi(mockFetch as never, healthyFi());
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
});

// ─── The pin: flag off ─────────────────────────────────────────────────────

describe("flag off (every deployed build)", () => {
  it.each([
    ["dev server, flag unset", { DEV: true, flag: undefined }],
    ["production build, flag on", { DEV: false, flag: "true" }],
  ])("%s: Cost, Lifecycle, ActionQueue, Activity, Recalls, Warranty and Utilization show the API's numbers and times", async (_label, env) => {
    vi.stubEnv("DEV", env.DEV);
    vi.stubEnv(FLAG, env.flag);
    // The sample's fleet names are the demo fleets' real names, and this test bans every sample
    // string from the page; the Utilization tile names the real rental fleet, so it gets a
    // name the sample never uses.
    // Neither-kind fleet padded to confirm the tile only asks about the rental fleet.
    fleetFilter.fleetList = { status: "loaded", fleets: [{ ...RENTAL_FLEET, name: "Airport rentals" }, { id: "FLEET-1780002982", name: "Test Fleet" }] };
    const { container } = renderPage();
    await settled();
    expect(within(tile("utilization")).getByText("Fleet: Airport rentals")).toBeInTheDocument();
    expect(screen.getByTestId("util-pct-value").textContent).toBe("72.5%");

    for (const id of UNWIRED_TILES) {
      const t = tile(id);
      expect(t.getAttribute("data-tile-state"), id).toBe("unavailable");
      expect(within(t).getByText("Unavailable"), id).toBeInTheDocument();
      expect(within(t).getByText(NOT_CONNECTED_REASON), id).toBeInTheDocument();
      expect(within(t).queryByTestId(`fi-tile-${id}-as-of`), id).toBeNull();
      // No unwired tile renders any number at all.
      expect(t.textContent, id).not.toMatch(/\d|\$/);
    }
    for (const id of UNWIRED_KPIS) {
      const k = screen.getByTestId(`fi-kpi-${id}`);
      expect(k.getAttribute("data-tile-state"), id).toBe("unavailable");
      expect(within(k).getByText("Unavailable"), id).toBeInTheDocument();
      expect(within(k).queryByTestId(`fi-kpi-${id}-chart`), id).toBeNull();
      expect(k.textContent, id).not.toMatch(/\d|\$/);
    }

    // Cost: the API's weighted cost per mile, as of the older of its two responses.
    const cost = tile("cost");
    expect(cost.getAttribute("data-tile-state")).toBe("data");
    expect(screen.getByTestId("fi-tile-cost-as-of").textContent).toBe(formatAsOf(OUTLIERS_AT, NOW));
    expect(screen.getByTestId("cost-cpm-value").textContent).toBe(fmtCpm(FLEET_CPM));
    // Fields the API doesn't provide read Unavailable, never 0 or a sample value.
    expect(within(screen.getByTestId("cost-cpm")).getByText("Baseline unavailable")).toBeInTheDocument();
    expect(within(screen.getByTestId("cost-tco")).getByText("Unavailable")).toBeInTheDocument();
    expect(screen.getByTestId("cost-tco").textContent).not.toMatch(/\d|\$/);
    expect(within(cost).getByText(/In the Action Queue/).textContent).toMatch(/In the Action Queue:\s*1\b/);
    const rows = within(cost).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(1);
    expect(rows[0].textContent).toContain("VEH-B");
    expect(rows[0].textContent).toContain("Model and fleet unavailable");
    // Against the mean the API picked it by ($2.000 vs $1.250), so an outlier reads at least +50%.
    // Now shows ratio_cohort (×1.60 from the fixture) instead of deviation_pct.
    expect(rows[0].textContent).toContain("×1.60");
    // The headline says which period it covers (the API's 12-month window), on the tile and the card.
    expect(screen.getByTestId("cost-cpm-period").textContent).toBe(COST_PERIOD_LABEL);

    // The Cost per mile KPI card reads the same state: same number, same time, no trend from this source.
    const card = screen.getByTestId("fi-kpi-cost");
    expect(card.getAttribute("data-tile-state")).toBe("data");
    expect(screen.getByTestId("fi-kpi-cost-value").textContent).toBe(fmtCpm(FLEET_CPM));
    expect(screen.getByTestId("fi-kpi-cost-as-of").textContent).toBe(formatAsOf(OUTLIERS_AT, NOW));
    expect(screen.getByTestId("fi-kpi-cost-chart").textContent).toBe(NO_TREND_TEXT);
    expect(within(card).getByText("Baseline unavailable")).toBeInTheDocument();
    expect(screen.getByTestId("fi-kpi-cost-period").textContent).toBe(COST_PERIOD_LABEL);

    // Lifecycle: the summary's sell counts, as of its computedAt.
    expect(tile("lifecycle").getAttribute("data-tile-state")).toBe("data");
    expect(screen.getByTestId("fi-tile-lifecycle-as-of").textContent).toBe(formatAsOf(LIFECYCLE_AT, NOW));
    expect(screen.getByTestId("lc-now-value").textContent).toBe("3");
    expect(screen.getByTestId("lc-soon-value").textContent).toBe("1");
    expect(within(tile("lifecycle")).getByText(/of 20 vehicles/)).toBeInTheDocument();

    // Action Queue: the API's items, as of QUEUE_AT.
    expect(tile("actionQueue").getAttribute("data-tile-state")).toBe("data");
    expect(screen.getByTestId("fi-tile-actionQueue-as-of").textContent).toBe(formatAsOf(QUEUE_AT, NOW));
    expect(within(screen.getByTestId("aq-pending")).getByText("1")).toBeInTheDocument();

    // Activity: the API's events, as of QUEUE_AT.
    expect(tile("activity").getAttribute("data-tile-state")).toBe("data");
    expect(screen.getByTestId("fi-tile-activity-as-of").textContent).toBe(formatAsOf(QUEUE_AT, NOW));

    // Recalls: API data, as of RECALLS_AT (contract fixture).
    expect(tile("recalls").getAttribute("data-tile-state")).toBe("data");
    expect(screen.getByTestId("fi-tile-recalls-as-of").textContent).toBe(formatAsOf(RECALLS_AT, NOW));
    expect(screen.getByTestId("rc-open-value").textContent).toBe("1");      // 1 campaign
    expect(screen.getByTestId("rc-confirmed-value").textContent).toBe("3");
    expect(screen.getByTestId("rc-vin-only-value").textContent).toBe("7");

    // Warranty: API data, as of WARRANTY_AT (contract fixture).
    expect(tile("warranty").getAttribute("data-tile-state")).toBe("data");
    expect(screen.getByTestId("fi-tile-warranty-as-of").textContent).toBe(formatAsOf(WARRANTY_AT, NOW));
    expect(screen.getByTestId("wty-ytd-value").textContent).toBe("$750");
    expect(screen.getByTestId("wty-expiring-value").textContent).toBe("1");

    const text = container.textContent ?? "";
    for (const s of sampleSentinels()) expect(text, `sample string on page: ${s}`).not.toContain(s);
  });

  it("with only informational items and FI agents that never ran, the Action Queue tile names them, never 'Nothing pending'", async () => {
    mockFetch.mockReset();
    const base = healthyFi();
    serveFi(mockFetch as never, {
      ...base,
      "/actions": () => json({
        queueState: "data", checkedAt: QUEUE_AT, asOf: QUEUE_AT, fleetsChecked: 1,
        items: [{ findingId: "H1", agentId: "agent-2-vehicle-health", findingKind: "health.battery", feature: "health",
          severity: "attention", confidence: "high", headline: "Battery health", detail: null, computedAt: QUEUE_AT,
          expiresAt: null, agentVersion: "0.1.0", vin: "MRDN0000000000015", location: null, recommendedAction: null,
          informational: true, autoApprovable: false, operatorRequiredReason: null, disclosureTxt: null, evidence: [],
          evidenceTotal: 0, queueStatus: "pending", statusReason: null, errorStatus: null, decision: null }],
        summary: { total: 1, awaitingDecision: 0, informational: 1, byStatus: { pending: 1 }, byFeature: {},
          pendingEstimatedValueUsd: null },
        activity: [], activityTotal: 0,
        neverRan: ["agent-fi-cost", "agent-fi-recall-warranty", "agent-fi-rebalancing"],
        agents: [
          { agentId: "agent-fi-cost", label: "Cost agent", state: "never_ran", lastRanAt: null, stale: false, components: [] },
          { agentId: "agent-fi-recall-warranty", label: "Recall and warranty agent", state: "never_ran", lastRanAt: null, stale: false, components: [] },
          { agentId: "agent-fi-rebalancing", label: "Rebalancing agent", state: "never_ran", lastRanAt: null, stale: false, components: [] },
          { agentId: "agent-2-vehicle-health", label: "Vehicle health agent", state: "ran", lastRanAt: QUEUE_AT, stale: false, components: [] },
        ],
      }),
    });
    renderPage();
    await settled();
    const t = tile("actionQueue");
    expect(within(t).getByTestId("aq-not-run").textContent).toBe(
      "Cost agent, Recall and warranty agent and Rebalancing agent have not run yet, so nothing from them is waiting.");
    expect(t.textContent).not.toMatch(/Nothing pending|Nothing needs you/);
    expect(within(t).queryByTestId("aq-pending")).toBeNull();
  });

  it("an API that fails makes Cost, its KPI card, Lifecycle, ActionQueue, Activity, Recalls and Warranty unavailable, with no numbers", async () => {
    mockFetch.mockReset();
    serveFi(mockFetch as never, {
      "/cpm": () => json({ error: "Internal error: ValueError" }, 500),
      "/cpm/outliers": () => json({ error: "Internal error: ValueError" }, 500),
      "/lifecycle": () => Promise.reject(new TypeError("Failed to fetch")),
      "/actions": () => json({ error: "Internal error" }, 500),
      "/recalls": () => json({ error: "Internal error" }, 500),
      "/warranty/summary": () => json({ error: "Internal error" }, 500),
    });
    const { container } = renderPage();
    await settled();
    for (const [el, reason] of [
      [tile("cost"), SOURCE_FAILED_REASON],
      [tile("lifecycle"), SOURCE_FAILED_REASON],
      [screen.getByTestId("fi-kpi-cost"), SOURCE_FAILED_REASON],
      [tile("actionQueue"), QUEUE_UNAVAILABLE_REASON],
      [tile("activity"), QUEUE_UNAVAILABLE_REASON],
      [tile("recalls"), SOURCE_FAILED_REASON],
      [tile("warranty"), SOURCE_FAILED_REASON],
    ] as const) {
      expect(el.getAttribute("data-tile-state")).toBe("unavailable");
      expect(within(el).getByText("Unavailable")).toBeInTheDocument();
      expect(within(el).getByText(reason)).toBeInTheDocument();
      expect(el.textContent).not.toMatch(/\d|\$/);
    }
    expect(container.querySelector("[data-testid$='-as-of']")).toBeNull();
  });

  it("a 403 for the fleet reads unavailable with its own reason", async () => {
    fleetFilter.selectedFleetId = "someone-elses-fleet";
    mockFetch.mockReset();
    mockFetch.mockImplementation(() => json({ error: "Not authorized for the requested fleet scope" }, 403));
    renderPage();
    await settled();
    for (const id of WIRED_TILES) {
      expect(tile(id).getAttribute("data-tile-state"), id).toBe("unavailable");
      expect(within(tile(id)).getByText(NOT_AUTHORIZED_REASON), id).toBeInTheDocument();
    }
  });

  it("an outlier list that fails leaves the rest of the Cost tile and its time from /cpm", async () => {
    mockFetch.mockReset();
    serveFi(mockFetch as never, { ...healthyFi(), "/cpm/outliers": () => json({ error: "x" }, 500) });
    renderPage();
    await settled();
    expect(tile("cost").getAttribute("data-tile-state")).toBe("data");
    expect(screen.getByTestId("cost-cpm-value").textContent).toBe(fmtCpm(FLEET_CPM));
    expect(within(screen.getByTestId("cost-outliers-unavailable")).getByText("Unavailable")).toBeInTheDocument();
    expect(within(tile("cost")).queryAllByRole("row")).toHaveLength(0);
    expect(screen.getByTestId("fi-tile-cost-as-of").textContent).toBe(formatAsOf(cpmBody().computedAt, NOW));
  });

  it("a cost read with no miles is empty, not unavailable and not $0", async () => {
    mockFetch.mockReset();
    serveFi(mockFetch as never, {
      ...healthyFi(),
      "/cpm": () => json({ ...cpmBody(), data: [] }),
      "/cpm/outliers": () => json({ ...outliersBody(), fleetMeanCpm: 0, threshold: 0, data: [] }),
    });
    renderPage();
    await settled();
    expect(tile("cost").getAttribute("data-tile-state")).toBe("data");
    for (const id of ["cost-cpm", "fi-kpi-cost"]) {
      const el = screen.getByTestId(id);
      expect(within(el).getByText(NO_COST_DATA), id).toBeInTheDocument();
      expect(el.textContent, id).not.toMatch(/\$0/);
    }
    expect(screen.getByTestId("cost-cpm-value").textContent).toBe("—");
    expect(within(tile("cost")).getByText("No cost outlier vehicles identified.")).toBeInTheDocument();
  });
});

// ─── Flag on: the screenshot ───────────────────────────────────────────────

describe("dev server with the flag on", () => {
  beforeEach(() => {
    vi.stubEnv("DEV", true);
    vi.stubEnv(FLAG, "true");
  });

  it("renders all seven tiles with data, in the PRD's order, each with its source's as-of time", async () => {
    const { container } = renderPage();
    await settled();
    const { as_of } = buildSampleData(NOW);

    const order = [...container.querySelectorAll("[data-testid^='fi-tile-'][data-tile-state]")].map((el) =>
      el.getAttribute("data-testid")!.replace("fi-tile-", ""),
    );
    expect(order).toEqual(TILE_ORDER);
    for (const id of TILE_ORDER) {
      expect(tile(id).getAttribute("data-tile-state"), id).toBe("data");
      expect(within(tile(id)).getByTestId(`fi-tile-${id}-as-of`).textContent, id).toBe(formatAsOf(as_of[id], NOW));
    }
  });

  it("keeps the numbers consistent across tiles", async () => {
    renderPage();
    await settled();
    const { data } = buildSampleData(NOW);
    const kpi = (id: string) => screen.getByTestId(`${id}-value`).textContent;
    const inQueue = (t: TileId) => Number(within(tile(t)).getByText(/In the Action Queue/).textContent!.replace(/\D/g, ""));

    const pending = Number(kpi("aq-pending"));
    expect(pending).toBe(data.actionQueue.items.length);
    // Each tile's queue count is the number of queue rows from its feature, and they sum to the total.
    const rows = (f: string) => data.actionQueue.items.filter((i) => i.feature === f).length;
    expect(inQueue("recalls")).toBe(rows("recall"));
    expect(inQueue("cost")).toBe(rows("cost"));
    expect(inQueue("utilization")).toBe(rows("rebalancing"));
    expect(inQueue("warranty")).toBe(rows("warranty"));
    expect(inQueue("recalls") + inQueue("cost") + inQueue("utilization") + inQueue("warranty")).toBe(pending);
    expect(kpi("aq-needs-you")).toBe(String(data.actionQueue.items.filter((i) => i.operator_required_reason).length));
    // Warranty recoverable is the sum of the claims waiting in the queue.
    expect(kpi("wty-recoverable")).toBe(kpi("aq-recovery"));
    // The rebalancing moves close the 7-day gap.
    const moved = data.actionQueue.items
      .filter((i) => i.feature === "rebalancing")
      .reduce((s, i) => s + Number(/Move (\d+)/.exec(i.recommendation)![1]), 0);
    expect(kpi("util-gap")).toBe(String(moved));
    // Savings total adds up from the items.
    const savings = data.actionQueue.items
      .filter((i) => i.value_kind === "savings")
      .reduce((s, i) => s + (i.estimated_value_usd ?? 0), 0);
    expect(kpi("aq-savings")).toBe(fmtUsd(savings));
  });

  it("shows recall vehicles confirmed (service record) next to population (VIN-only), never one combined number", async () => {
    const { container } = renderPage();
    await settled();
    const { recalls } = buildSampleData(NOW).data;
    expect(within(screen.getByTestId("rc-confirmed")).getByText(String(recalls.confirmed))).toBeInTheDocument();
    expect(within(screen.getByTestId("rc-vin-only")).getByText(String(recalls.population))).toBeInTheDocument();
    const combined = String(recalls.confirmed + recalls.population);
    expect(within(tile("recalls")).queryByText(new RegExp(`\\b${combined}\\b`))).toBeNull();
    // Nowhere on the page, KPI band included: not in text, and not in any accessible name
    // (the donut's slice values exist only in their aria-labels).
    expect(container.textContent).not.toMatch(new RegExp(`\\b${combined}\\b`));
    const labels = [...container.querySelectorAll("[aria-label]")].map((e) => e.getAttribute("aria-label") ?? "");
    for (const l of labels) expect(l, l).not.toMatch(new RegExp(`\\b${combined}\\b`));
    // The donut has exactly the three slices, open vehicles split by how they were matched.
    const slices = [...screen.getByTestId("fi-kpi-recalls-chart").querySelectorAll("[aria-label]")]
      .map((e) => e.getAttribute("aria-label") ?? "")
      .filter((l) => /\(\d[\d,]*\)$/.test(l));
    expect(slices).toEqual([
      `Remedied (${recalls.remedied_vehicles})`,
      `Open, confirmed (${recalls.confirmed})`,
      `Open, population (VIN only) (${recalls.population})`,
    ]);
    expect(container.textContent).not.toMatch(/affected/i);
  });

  it("marks every item a guardrail forbids auto-approving as needing the operator", async () => {
    renderPage();
    await settled();
    const { items } = buildSampleData(NOW).data.actionQueue;
    const reasons = items.filter((i) => i.operator_required_reason).map((i) => i.operator_required_reason);
    expect(new Set(reasons)).toEqual(new Set(["Grounds a vehicle", "Safety recall", "Files a warranty claim"]));
    for (const i of items) {
      const row = within(tile("actionQueue")).getByText(i.recommendation).closest("tr")!;
      if (i.operator_required_reason) {
        expect(within(row).getByText("Needs you")).toBeInTheDocument();
        expect(within(row).getByText(i.operator_required_reason)).toBeInTheDocument();
      } else {
        expect(within(row).getByText("A rule can approve")).toBeInTheDocument();
      }
    }
  });

  it("follows the sample rules: Meridian VINs only, no simulated labels, no real carmakers", async () => {
    const { container } = renderPage();
    await settled();
    const text = container.textContent ?? "";
    expect(text).not.toMatch(/simulated|synthetic|demo data|sample/i);
    // Every VIN the sample model can show: outlier rows plus VINs inside recommendation and feed text.
    const { data } = buildSampleData(NOW);
    const vins = new Set(JSON.stringify(data).match(/[A-HJ-NPR-Z0-9]{17}/g) ?? []);
    expect(vins.size).toBeGreaterThanOrEqual(4);
    // Recall campaign IDs use the Meridian recall feed's format, MRD-YYYY-NNN.
    const campaigns = JSON.stringify(data).match(/\b[A-Z]{2,4}-\d{4}-\d{3}\b/g) ?? [];
    expect(campaigns.length).toBeGreaterThan(0);
    for (const c of campaigns) expect(c, c).toMatch(/^MRD-\d{4}-\d{3}$/);
    for (const vin of vins) expect(vin.startsWith("MRD"), vin).toBe(true);
    for (const o of data.cost.outliers!) expect(text).toContain(o.vin);
    const src = fs.readFileSync(path.resolve(__dirname, "../sampleData.ts"), "utf8");
    expect(src).not.toMatch(/\b(Ford|Tesla|Toyota|Chevrolet|Honda|Nissan|Rivian|Lucid|Volvo)\b/);
    expect(src).not.toMatch(/\b\d{2}V\d{3}\b/); // NHTSA campaign-number shape
  });
});

// ─── KPI band ──────────────────────────────────────────────────────────────

describe("KPI band (four headline KPIs with charts)", () => {
  beforeEach(() => {
    vi.stubEnv("DEV", true);
    vi.stubEnv(FLAG, "true");
  });

  it("sits above the Action Queue and matches the tiles' numbers and as-of times", async () => {
    const { container } = renderPage();
    await settled();
    await waitFor(() => expect(screen.getByTestId("fi-kpi-warranty").getAttribute("data-tile-state")).toBe("data"));
    const band = screen.getByTestId("fi-kpi-band");
    // DOM order: band first, then the Action Queue tile.
    expect(band.compareDocumentPosition(tile("actionQueue")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect([...band.querySelectorAll("[data-testid^='fi-kpi-'][data-tile-state]")].map((e) => e.getAttribute("data-testid"))).toEqual(
      KPI_IDS.map((id) => `fi-kpi-${id}`),
    );
    const v = (id: string) => screen.getByTestId(id).textContent;
    expect(v("fi-kpi-cost-value")).toBe(v("cost-cpm-value"));
    expect(v("fi-kpi-utilization-value")).toBe(v("util-pct-value"));
    expect(v("fi-kpi-recalls-value")).toBe(v("rc-completion-value"));
    expect(v("fi-kpi-warranty-value")).toBe(v("wty-ytd-value"));
    const tileFor = { cost: "cost", utilization: "utilization", recalls: "recalls", warranty: "warranty" } as const;
    for (const id of KPI_IDS) {
      expect(v(`fi-kpi-${id}-as-of`), id).toBe(v(`fi-tile-${tileFor[id]}-as-of`));
      expect(screen.getByTestId(`fi-kpi-${id}-chart`).querySelector("svg"), `${id} chart`).not.toBeNull();
    }
    expect(container.textContent).not.toContain(NO_TREND_TEXT);
  });

  it("builds the trends from the same numbers the tiles show", () => {
    const { data } = buildSampleData(NOW);
    const weeks = data.cost.weekly_cost_per_mile!;
    expect(weeks[weeks.length - 1].cost_per_mile).toBe(data.cost.cost_per_mile);
    const mean = weeks.reduce((a, w) => a + w.cost_per_mile, 0) / weeks.length;
    expect(data.cost.baseline_cost_per_mile).toBe(Math.round(mean * 1000) / 1000);
    const days = data.utilization.daily_utilization_pct!;
    expect(days).toHaveLength(7);
    expect(days[days.length - 1].utilization_pct).toBe(data.utilization.utilization_pct);
    const r = data.recalls;
    expect(r.completion_pct).toBe(
      Math.round((r.remedied_vehicles! / (r.remedied_vehicles! + r.confirmed + r.population)) * 100),
    );
    const months = data.warranty.recovered_by_month!;
    expect(months).toHaveLength(NOW.getMonth()); // completed months this year
    expect(months.reduce((a, m) => a + m.usd, 0)).toBe(data.warranty.recovered_ytd_usd);
  });

  it("shows the number without a chart when a source has no trend", async () => {
    const { data, as_of } = buildSampleData(NOW);
    const { weekly_cost_per_mile: _w, ...costNoTrend } = data.cost;
    const { daily_utilization_pct: _d, ...utilNoTrend } = data.utilization;
    const { remedied_vehicles: _r, ...recallsNoTrend } = data.recalls;
    const { recovered_by_month: _m, ...warrantyNoTrend } = data.warranty;
    const sources = {
      ...sampleSources(),
      cost: resolved({ state: "data", as_of: as_of.cost, data: costNoTrend }),
      utilization: resolved({ state: "data", as_of: as_of.utilization, data: utilNoTrend }),
      recalls: resolved({ state: "data", as_of: as_of.recalls, data: recallsNoTrend }),
      warranty: resolved({ state: "data", as_of: as_of.warranty, data: warrantyNoTrend }),
    } as OverviewSources;
    renderPage({ sources });
    await settled();
    const tileValue = { cost: "cost-cpm", utilization: "util-pct", recalls: "rc-completion", warranty: "wty-ytd" } as const;
    for (const id of KPI_IDS) {
      const chart = screen.getByTestId(`fi-kpi-${id}-chart`);
      expect(chart.textContent, id).toBe(NO_TREND_TEXT);
      expect(chart.querySelector("svg"), id).toBeNull();
      expect(screen.getByTestId(`fi-kpi-${id}-value`).textContent, id).toBe(screen.getByTestId(`${tileValue[id]}-value`).textContent);
    }
  });

  it.each([
    ["null", null],
    ["an empty list", []],
  ])("treats a trend sent as %s as no trend, without breaking the page", async (_label, empty) => {
    const { data, as_of } = buildSampleData(NOW);
    const sources = {
      ...sampleSources(),
      cost: resolved({ state: "data", as_of: as_of.cost, data: { ...data.cost, weekly_cost_per_mile: empty as never } }),
      utilization: resolved({ state: "data", as_of: as_of.utilization, data: { ...data.utilization, daily_utilization_pct: empty as never } }),
      recalls: resolved({ state: "data", as_of: as_of.recalls, data: { ...data.recalls, remedied_vehicles: (empty === null ? null : undefined) as never } }),
      warranty: resolved({ state: "data", as_of: as_of.warranty, data: { ...data.warranty, recovered_by_month: empty as never } }),
    } as OverviewSources;
    renderPage({ sources });
    await settled();
    for (const id of ["cost", "utilization", "recalls"] as const) {
      expect(screen.getByTestId(`fi-kpi-${id}-chart`).textContent, id).toBe(NO_TREND_TEXT);
    }
    expect(screen.getByTestId("fi-kpi-warranty-chart").textContent).toBe(
      empty === null ? NO_TREND_TEXT : "No completed months yet this year",
    );
    expect(tile("activity").getAttribute("data-tile-state")).toBe("data"); // the rest of the page still rendered
  });

  it("drops trend points with a malformed date or value instead of drawing them", async () => {
    // jsdom draws no axis labels, so "Invalid Date" can't show either way; the charts' accessible
    // names count the points they draw.
    const { data, as_of } = buildSampleData(NOW);
    const weeks = data.cost.weekly_cost_per_mile!;
    const weekly = [...weeks, { week_start: "not-a-date", cost_per_mile: 0.5 }, { week_start: "2026-09-28", cost_per_mile: Number.NaN }];
    const days = [
      ...data.utilization.daily_utilization_pct!.slice(-3),
      { date: "yesterday", utilization_pct: 50 },
      { date: "2026-10-01", utilization_pct: "70" as never },
    ];
    const sources = {
      ...sampleSources(),
      cost: resolved({ state: "data", as_of: as_of.cost, data: { ...data.cost, weekly_cost_per_mile: weekly } }),
      utilization: resolved({ state: "data", as_of: as_of.utilization, data: { ...data.utilization, daily_utilization_pct: days } }),
    } as OverviewSources;
    const { container } = renderPage({ sources });
    await settled();
    const label = (id: string, prefix: string) =>
      screen.getByTestId(id).querySelector(`[aria-label^="${prefix}"]`)?.getAttribute("aria-label");
    expect(label("fi-kpi-cost-chart", "Weekly cost per mile")).toBe(`Weekly cost per mile, last ${weeks.length} weeks`);
    expect(label("fi-kpi-utilization-chart", "Daily utilization")).toBe("Daily utilization, last 3 days");
    expect(container.textContent).not.toMatch(/Invalid Date|NaN/);
  });

  it("drops a malformed day before keeping the last 7, so 7 good days still chart as 7", async () => {
    const { data, as_of } = buildSampleData(NOW);
    const days = [...data.utilization.daily_utilization_pct!, { date: "today", utilization_pct: 60 }];
    const sources = {
      ...sampleSources(),
      utilization: resolved({ state: "data", as_of: as_of.utilization, data: { ...data.utilization, daily_utilization_pct: days } }),
    } as OverviewSources;
    renderPage({ sources });
    await settled();
    expect(
      screen.getByTestId("fi-kpi-utilization-chart").querySelector('[aria-label^="Daily utilization"]')?.getAttribute("aria-label"),
    ).toBe("Daily utilization, last 7 days");
  });

  it("keys the recall donut's slices in order, each swatch the colour of its segment", async () => {
    renderPage({ sources: sampleSources() });
    await settled();
    const items = [...screen.getByTestId("fi-kpi-recalls-key").querySelectorAll("li")];
    expect(items.map((li) => li.textContent)).toEqual(["Remedied", "Confirmed", "VIN only"]);
    const colours = items.map((li) => (li.querySelector("span") as HTMLElement).style.background);
    expect(colours).toEqual([colorChartsStatusPositive, colorChartsStatusCritical, colorChartsStatusMedium]);
    // Each swatch matches the donut segment it names (segments are labelled "<title> (<value>)").
    const { recalls } = buildSampleData(NOW).data;
    const chart = screen.getByTestId("fi-kpi-recalls-chart");
    const segmentFill = (title: string, value: number) =>
      chart.querySelector(`[aria-label="${title} (${value})"] path`)?.getAttribute("fill");
    const hex = (c: string | null | undefined) => /#[0-9a-f]{6}/i.exec(c ?? "")?.[0]?.toLowerCase();
    expect([
      segmentFill("Remedied", recalls.remedied_vehicles!),
      segmentFill("Open, confirmed", recalls.confirmed),
      segmentFill("Open, population (VIN only)", recalls.population),
    ].map(hex)).toEqual(colours.map(hex));
    expect(new Set(colours.map(hex)).size).toBe(3);
  });

  it("in January, before any month has completed, shows no bars and a zero YTD", () => {
    const jan = new Date(2027, 0, 15, 10, 0);
    const { data } = buildSampleData(jan);
    expect(data.warranty.recovered_by_month).toEqual([]);
    expect(data.warranty.recovered_ytd_usd).toBe(0);
  });

  it("states the cost delta and the utilization target exactly as the tiles do", async () => {
    renderPage();
    await settled();
    await waitFor(() => expect(screen.getByTestId("fi-kpi-cost").getAttribute("data-tile-state")).toBe("data"));
    const cardDelta = within(screen.getByTestId("fi-kpi-cost")).getByText(/vs 90-day baseline/).textContent!;
    const tileDelta = within(screen.getByTestId("cost-cpm")).getByText(/vs 90-day baseline/).textContent!;
    expect(tileDelta.startsWith(cardDelta)).toBe(true);
    expect(within(screen.getByTestId("fi-kpi-utilization")).getByText(/^Target/).textContent).toBe(
      within(screen.getByTestId("util-pct")).getByText(/^Target/).textContent,
    );
  });

  it("follows each tile's state: loading and unavailable show no number and no chart", async () => {
    const pending = () => new Promise<never>(() => {});
    const sources = {
      ...sampleSources(),
      cost: vi.fn(pending),
      warranty: resolved({ state: "unavailable", reason: "Not built" }),
    } as OverviewSources;
    renderPage({ sources });
    await waitFor(() => expect(screen.getByTestId("fi-kpi-warranty").getAttribute("data-tile-state")).toBe("unavailable"));
    const cost = screen.getByTestId("fi-kpi-cost");
    expect(cost.getAttribute("data-tile-state")).toBe("loading");
    expect(within(cost).getByText("Loading")).toBeInTheDocument();
    const warranty = screen.getByTestId("fi-kpi-warranty");
    expect(within(warranty).getByText("Not built")).toBeInTheDocument();
    for (const [id, k] of [["cost", cost], ["warranty", warranty]] as const) {
      expect(k.textContent).not.toMatch(/\$|\d/);
      expect(within(k).queryByTestId(`fi-kpi-${id}-chart`)).toBeNull();
      expect(within(k).queryByTestId(`fi-kpi-${id}-as-of`)).toBeNull();
    }
  });
});

// ─── The three states ──────────────────────────────────────────────────────

describe("loading, unavailable and data stay separate", () => {
  it("shows Loading while a source is pending, with no numbers and no Unavailable", async () => {
    const pending = () => new Promise<never>(() => {});
    const sources = { ...sampleSources(), cost: vi.fn(pending) } as OverviewSources;
    renderPage({ sources });
    await waitFor(() => expect(tile("recalls").getAttribute("data-tile-state")).toBe("data"));
    const cost = tile("cost");
    expect(cost.getAttribute("data-tile-state")).toBe("loading");
    expect(within(cost).getByText("Loading")).toBeInTheDocument();
    expect(within(cost).queryByText("Unavailable")).toBeNull();
    expect(cost.textContent).not.toMatch(/\$|\d/);
  });

  it("shows a real zero as 0, not as unavailable", async () => {
    const sources = {
      ...sampleSources(),
      recalls: resolved({
        state: "data",
        as_of: new Date(2026, 9, 1, 2, 40).toISOString(),
        data: { open_recalls: 0, confirmed: 0, population: 0, completion_pct: 0, grounded_vehicles: 0, awaiting_decision: 0 },
      }),
    } as OverviewSources;
    renderPage({ sources });
    await settled();
    const t = tile("recalls");
    expect(t.getAttribute("data-tile-state")).toBe("data");
    expect(within(t).queryByText("Unavailable")).toBeNull();
    expect(within(screen.getByTestId("rc-grounded")).getByText("0")).toBeInTheDocument();
    expect(within(screen.getByTestId("rc-confirmed")).getByText("0")).toBeInTheDocument();
  });

  it("ranks cost outliers by ratioCohort from the fleet-model median, and says so when there is no baseline", async () => {
    const base = buildSampleData(NOW).data.cost;
    const sources = {
      ...sampleSources(),
      cost: resolved({
        state: "data",
        as_of: new Date(2026, 9, 1, 2, 0).toISOString(),
        data: {
          ...base,
          baseline_cost_per_mile: 0,
          outliers: [
            // ratioCohort order (2, 4, 1, 3) differs from cost-per-mile order (4, 2, 3, 1)
            // and from deviation_pct order: vehicle 3 has the highest deviation (200) but the
            // lowest ratioCohort (1.2), so F_overview_pick_by_deviation mutant (top-3 by
            // deviation then sort by ratio) would return [3,2,4] not [2,4,1] — caught.
            { vin: "MRDAAAAAAAAAAAAA1", model: "Zephyr", fleet: "City / public sector", cost_per_mile: 0.5, deviation_pct: 21, ratio_cohort: 1.5 },
            { vin: "MRDAAAAAAAAAAAAA2", model: "Zephyr", fleet: "Field service", cost_per_mile: 0.8, deviation_pct: 118, ratio_cohort: 3.0 },
            { vin: "MRDAAAAAAAAAAAAA3", model: "Zephyr", fleet: "Rental / car share", cost_per_mile: 0.6, deviation_pct: 200, ratio_cohort: 1.2 },
            { vin: "MRDAAAAAAAAAAAAA4", model: "Zephyr", fleet: "Last-mile delivery", cost_per_mile: 0.9, deviation_pct: 70, ratio_cohort: 2.0 },
          ],
        },
      }),
    } as OverviewSources;
    renderPage({ sources });
    await settled();
    const rows = within(tile("cost")).getAllByRole("row").slice(1).map((r) => r.textContent ?? "");
    expect(rows.map((r) => r.slice(0, 17))).toEqual(["MRDAAAAAAAAAAAAA2", "MRDAAAAAAAAAAAAA4", "MRDAAAAAAAAAAAAA1"]);
    expect(within(tile("cost")).getByText("No baseline yet")).toBeInTheDocument();
    expect(tile("cost").textContent).not.toMatch(/Infinity|NaN/);
  });

  it("shows an empty queue as empty only when the source was read", async () => {
    const sources = {
      ...sampleSources(),
      actionQueue: resolved({ state: "data", as_of: new Date(2026, 9, 1, 2, 45).toISOString(), data: { items: [] } }),
    } as OverviewSources;
    renderPage({ sources });
    await settled();
    expect(within(tile("actionQueue")).getByText("No recommendations are waiting.")).toBeInTheDocument();
    expect(within(screen.getByTestId("aq-pending")).getByText("0")).toBeInTheDocument();
    expect(within(screen.getByTestId("aq-needs-you")).getByText("Nothing needs you")).toBeInTheDocument();
    expect(within(screen.getByTestId("aq-pending")).getByText("Nothing pending")).toBeInTheDocument();
    expect(within(tile("actionQueue")).queryByText("No rule may approve these")).toBeNull();
  });

  it.each([
    ["rejects", () => Promise.reject(new Error("boom")), SOURCE_FAILED_REASON],
    ["throws synchronously", () => { throw new Error("boom"); }, SOURCE_FAILED_REASON],
    ["returns data with no as_of", async () => ({ state: "data", data: { sell_now: 1, sell_soon: 2, total_vehicles: 3 } }), MISSING_AS_OF_REASON],
  ])("a source that %s reads Unavailable with a reason", async (_label, impl, reason) => {
    const sources = { ...sampleSources(), lifecycle: vi.fn(impl as never) } as OverviewSources;
    renderPage({ sources });
    await settled();
    const t = tile("lifecycle");
    expect(t.getAttribute("data-tile-state")).toBe("unavailable");
    expect(within(t).getByText("Unavailable")).toBeInTheDocument();
    expect(within(t).getByText(reason)).toBeInTheDocument();
    expect(t.textContent).not.toMatch(/\d/);
  });

  it("shows a feed entry with a bad timestamp without a time, never 'Invalid Date'", async () => {
    const entries = buildSampleData(NOW).data.activity.entries.map((e, i) => (i === 0 ? { ...e, computed_at: "soon" } : e));
    const sources = {
      ...sampleSources(),
      activity: resolved({ state: "data", as_of: new Date(2026, 9, 1, 5, 30).toISOString(), data: { entries } }),
    } as OverviewSources;
    renderPage({ sources });
    await settled();
    expect(tile("activity").textContent).not.toMatch(/Invalid Date/);
    expect(within(tile("activity")).getByText(entries[0].message, { exact: false })).toBeInTheDocument();
  });

  it("formats as-of from the source's timestamp, not from the page load time", async () => {
    const sources = {
      ...sampleSources(),
      lifecycle: resolved({ state: "data", as_of: new Date(2026, 8, 30, 2, 0).toISOString(), data: { sell_now: 1, sell_soon: 2, total_vehicles: 3 } }),
    } as OverviewSources;
    renderPage({ sources });
    await settled();
    expect(screen.getByTestId("fi-tile-lifecycle-as-of").textContent).toBe("as of Sep 30, 2:00 AM");
  });
});

// ─── Fleet scope ───────────────────────────────────────────────────────────

describe("fleet scope follows the ambient fleet filter", () => {
  it("passes no fleetId for all fleets, and the selected fleet otherwise", async () => {
    const sources = sampleSources();
    const { rerenderPage } = renderPage({ sources });
    await settled();
    for (const id of TILE_ORDER) expect(vi.mocked(sources[id]).mock.calls[0][0].fleetId, id).toBeUndefined();
    // A re-render with the same fleet does not call the sources again.
    rerenderPage();
    await settled();
    for (const id of TILE_ORDER) expect(sources[id], id).toHaveBeenCalledTimes(1);

    fleetFilter.selectedFleetId = "demo-lastmile-delivery";
    rerenderPage();
    await settled();
    for (const id of TILE_ORDER) {
      const calls = vi.mocked(sources[id]).mock.calls;
      expect(calls[calls.length - 1][0].fleetId, id).toBe("demo-lastmile-delivery");
    }
  });

  it("through the real registry, sends the API no fleetId for all fleets and the selected fleet otherwise", async () => {
    const { rerenderPage } = renderPage();
    await settled();
    // 11 calls without a fleetId: /cpm, /cpm/outliers, /actions (readCost), /cost-actions (readCost),
    //            /lifecycle, /actions (actionQueue), /actions (activity),
    //            /recalls, /actions (readRecalls), /warranty/summary, /actions (readWarranty).
    // Utilization's routes need a fleet, so on all fleets it asks about the one rental fleet
    // in the picker's list, by id: /utilization ×2, /gaps, /actions.
    const fleetless = fetchedUrls().filter((u) => !u.searchParams.has("fleetId"));
    const perFleet = fetchedUrls().filter((u) => u.searchParams.has("fleetId"));
    expect(fleetless.length).toBe(11);
    expect(perFleet.map((u) => u.pathname).sort()).toEqual([
      "/api/v1/fleet-intelligence/actions",
      "/api/v1/fleet-intelligence/gaps",
      "/api/v1/fleet-intelligence/utilization",
      "/api/v1/fleet-intelligence/utilization",
    ]);
    for (const u of perFleet) expect(u.searchParams.get("fleetId"), u.pathname).toBe("demo-rental-carshare");
    for (const u of fleetless) expect(u.pathname, u.pathname).not.toMatch(/\/(utilization|gaps)$/);

    mockFetch.mockClear();
    fleetFilter.selectedFleetId = "FLEET-MERIDIAN-ONBOARD";
    rerenderPage();
    await settled();
    await waitFor(() => expect(tile("cost").getAttribute("data-tile-state")).toBe("data"));
    expect(fetchedUrls().map((u) => u.pathname).sort()).toEqual([
      "/api/v1/fleet-intelligence/actions",
      "/api/v1/fleet-intelligence/actions",
      "/api/v1/fleet-intelligence/actions",
      "/api/v1/fleet-intelligence/actions",
      "/api/v1/fleet-intelligence/actions",
      "/api/v1/fleet-intelligence/actions",
      "/api/v1/fleet-intelligence/cost-actions",
      "/api/v1/fleet-intelligence/cpm",
      "/api/v1/fleet-intelligence/cpm/outliers",
      "/api/v1/fleet-intelligence/gaps",
      "/api/v1/fleet-intelligence/lifecycle",
      "/api/v1/fleet-intelligence/recalls",
      "/api/v1/fleet-intelligence/utilization",
      "/api/v1/fleet-intelligence/utilization",
      "/api/v1/fleet-intelligence/warranty/summary",
    ]);
    for (const u of fetchedUrls()) expect(u.searchParams.get("fleetId"), u.pathname).toBe("FLEET-MERIDIAN-ONBOARD");
  });

  it("through the real registry, calls the API not at all for a user with no fleets", async () => {
    fleetFilter.selectedFleetId = "";
    renderPage();
    await settled();
    expect(mockFetch).not.toHaveBeenCalled();
    for (const id of WIRED_TILES) expect(within(tile(id)).getByText(NO_FLEETS_REASON), id).toBeInTheDocument();
  });

  it("calls no source for a user with no fleets, even with the sample flag on", async () => {
    vi.stubEnv("DEV", true);
    vi.stubEnv(FLAG, "true");
    fleetFilter.selectedFleetId = "";
    const sources = sampleSources();
    const { container } = renderPage({ sources });
    await settled();
    for (const id of TILE_ORDER) {
      expect(sources[id], id).not.toHaveBeenCalled();
      expect(within(tile(id)).getByText(NO_FLEETS_REASON), id).toBeInTheDocument();
    }
    expect(container.textContent).not.toMatch(/\$/);
  });

  it("ignores a result that arrives after the fleet changed", async () => {
    let releaseFirst!: () => void;
    const first = new Promise<TileResult<OverviewTileData["lifecycle"]>>((res) => {
      releaseFirst = () =>
        res({ state: "data", as_of: new Date(2026, 9, 1, 3, 0).toISOString(), data: { sell_now: 111, sell_soon: 0, total_vehicles: 0 } });
    });
    const lifecycle = vi.fn((ctx: { fleetId?: string }) =>
      ctx.fleetId === undefined
        ? first
        : Promise.resolve({ state: "data" as const, as_of: new Date(2026, 9, 1, 3, 0).toISOString(), data: { sell_now: 7, sell_soon: 0, total_vehicles: 0 } }),
    );
    const sources = { ...sampleSources(), lifecycle } as OverviewSources;
    const { rerenderPage } = renderPage({ sources });
    expect(lifecycle).toHaveBeenCalledTimes(1);
    fleetFilter.selectedFleetId = "demo-field-service";
    rerenderPage();
    await waitFor(() => expect(within(screen.getByTestId("lc-now")).getByText("7")).toBeInTheDocument());
    await act(async () => releaseFirst());
    expect(within(screen.getByTestId("lc-now")).getByText("7")).toBeInTheDocument();
    expect(screen.queryByText("111")).toBeNull();
  });
});

// ─── Links ─────────────────────────────────────────────────────────────────

describe("each tile links to its full screen", () => {
  // T2.5: Safety recalls tile links to the Recalls tab (?tab=recalls), which lists open recall
  // campaigns — the count the tile's headline shows. Warranty recovery tile links to the
  // Recommendations tab (RECALLS_RECOMMENDATIONS_ROUTE), where warranty actions await decisions.
  it("safety-recalls tile links to the Recalls tab; warranty-recovery tile links to Recommendations", async () => {
    renderPage();
    await settled();
    const recallsHrefs = within(tile("recalls")).getAllByRole("link").map((a) => a.getAttribute("href"));
    expect(recallsHrefs).toEqual(["/warranty?tab=recalls"]);
    const warrantyHrefs = within(tile("warranty")).getAllByRole("link").map((a) => a.getAttribute("href"));
    expect(warrantyHrefs).toEqual([RECALLS_RECOMMENDATIONS_ROUTE]);
  });

  const expected: Record<TileId, string[]> = {
    actionQueue: ["/fleet-costs/actions", "/fleet-rebalancing/actions", "/warranty?tab=recommendations",
      "/alerts/maintenance?tab=recommendations"],
    recalls: ["/warranty?tab=recalls"],
    cost: ["/fleet-costs"],
    utilization: ["/fleet-rebalancing"],
    warranty: ["/warranty?tab=recommendations"],
    lifecycle: ["/fleet-intelligence/lifecycle"],
    activity: ["/fleet-costs/actions", "/fleet-rebalancing/actions", "/warranty?tab=recommendations"],
  };

  it("in every state, including unavailable", async () => {
    renderPage(); // flag off
    await settled();
    for (const id of TILE_ORDER) {
      if (id === "activity") continue; // the feed's links are per entry; checked below
      const hrefs = within(tile(id)).getAllByRole("link").map((a) => a.getAttribute("href"));
      for (const h of expected[id]) expect(hrefs, id).toContain(h);
    }
    expect(within(tile("utilization")).getByRole("link", { name: "View on map" }).getAttribute("href")).toBe("/fleet-rebalancing");
  });

  it("feed entries link to their feature's screen, and links navigate in-app", async () => {
    vi.stubEnv("DEV", true);
    vi.stubEnv(FLAG, "true");
    renderPage();
    await settled();
    const hrefs = within(tile("activity")).getAllByRole("link").map((a) => a.getAttribute("href"));
    for (const h of expected.activity) expect(hrefs).toContain(h);

    fireEvent.click(within(tile("lifecycle")).getByRole("link", { name: "View lifecycle" }));
    expect(screen.getByTestId("location").textContent).toBe("/fleet-intelligence/lifecycle");

    // A feed entry's Open link also navigates in-app (no full page reload).
    const open = within(tile("activity")).getAllByRole("link", { name: "Open" });
    const target = open[open.length - 1].getAttribute("href")!;
    const click = new MouseEvent("click", { bubbles: true, cancelable: true });
    act(() => {
      open[open.length - 1].dispatchEvent(click);
    });
    expect(click.defaultPrevented).toBe(true);
    expect(screen.getByTestId("location").textContent).toBe(target);
  });
});

describe("reused AgentActivityFeed", () => {
  it("default export still renders its placeholder unchanged", () => {
    render(<AgentActivityFeed />);
    expect(screen.getByText(/Cost optimization agents are not yet deployed/)).toBeInTheDocument();
  });

  it("the shared list links only to in-app paths", () => {
    const entry = { time: "2:00 AM", agent: "Cost agent", message: "m", tone: "info" as const };
    render(
      <MemoryRouter>
        <AgentActivityList
          onOpen={() => {}}
          entries={[
            { ...entry, id: "a", href: "/fleet-costs/actions" },
            { ...entry, id: "b", href: "https://example.com/x" },
            { ...entry, id: "c", href: "//example.com/x" },
            { ...entry, id: "d", href: "javascript:alert(1)" },
          ]}
        />
      </MemoryRouter>,
    );
    expect(screen.getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["/fleet-costs/actions"]);
  });
});


// ─── W3: Capped count shown on overview Cost tile ────────────────────────────

describe("Overview Cost tile — capped recorded-actions count (W3)", () => {
  beforeEach(() => {
    mockFetch.mockReset();
    fleetFilter.selectedFleetId = "__all__";
  });

  it("truncated: true → overview shows ≥N (F_capped_ignored / F_capped_not_rendered)", async () => {
    serveFi(mockFetch as never, {
      ...healthyFi(),
      "/cost-actions": () =>
        json({
          data: Array.from({ length: 3 }, (_, i) => ({ recordId: `ca-${i}` })),
          truncated: true,
        }),
    });
    renderPage();
    await settled();
    const costTile = tile("cost");
    // F_capped_ignored (capped always false) → shows "3" not "≥3".
    // F_capped_not_rendered (drops ≥) → shows "3" not "≥3".
    expect(costTile.textContent).toContain("≥3");
  });

  it("truncated: false → overview shows plain N, not ≥N", async () => {
    serveFi(mockFetch as never, {
      ...healthyFi(),
      "/cost-actions": () => json({ data: [{ recordId: "ca-1" }], truncated: false }),
    });
    renderPage();
    await settled();
    const costTile = tile("cost");
    expect(costTile.textContent).toContain("Recorded cost actions");
    // Should not show "≥1" when not truncated.
    expect(costTile.textContent).not.toContain("≥1");
  });
});

// ─── W4: Overview top outliers sorted by ratioCohort descending, nulls last ──

describe("Overview Cost tile — top outliers order (W4)", () => {
  beforeEach(() => {
    mockFetch.mockReset();
    fleetFilter.selectedFleetId = "__all__";
  });

  it("top 3 outliers are picked and ordered by ratioCohort descending (not deviation_pct)", async () => {
    // Three outliers with intentionally different ratioCohort and deviation_pct:
    //   VEH-A: ratioCohort 3.0, deviation_pct 20% (high ratio, low deviation)
    //   VEH-B: ratioCohort 2.0, deviation_pct 60% (medium ratio, high deviation)
    //   VEH-C: ratioCohort 1.5, deviation_pct 50%
    // byDeviation order would be: VEH-B, VEH-C, VEH-A (wrong).
    // byRatioCohort order should be: VEH-A, VEH-B, VEH-C (correct).
    const fleetMeanCpm = 1.25;
    serveFi(mockFetch as never, {
      ...healthyFi(),
      "/cpm": () =>
        json({
          ...cpmBody(),
          data: [
            { group: "VEH-A", cpm: 1.50, totalCost: 1500, totalMiles: 1000 },
            { group: "VEH-B", cpm: 2.00, totalCost: 2000, totalMiles: 1000 },
            { group: "VEH-C", cpm: 1.875, totalCost: 1875, totalMiles: 1000 },
          ],
        }),
      "/cpm/outliers": () =>
        json({
          fleetMeanCpm,
          data: [
            { group: "VEH-A", cpm: 1.50, totalCost: 1500, totalMiles: 1000, ratioCohort: 3.0, computedAt: CPM_AT },
            { group: "VEH-B", cpm: 2.00, totalCost: 2000, totalMiles: 1000, ratioCohort: 2.0, computedAt: CPM_AT },
            { group: "VEH-C", cpm: 1.875, totalCost: 1875, totalMiles: 1000, ratioCohort: 1.5, computedAt: CPM_AT },
          ],
          computedAt: CPM_AT,
          provenance: "simulated",
        }),
    });
    renderPage();
    await settled();

    const costTile = tile("cost");
    // The top-outliers table rows should appear in ratioCohort-descending order:
    //   VEH-A (3.0) first, VEH-B (2.0) second, VEH-C (1.5) third.
    const rows = costTile.querySelectorAll("tr");
    // Header + 3 data rows = 4 total.
    expect(rows.length).toBeGreaterThanOrEqual(4);
    const texts = Array.from(rows).map((r) => r.textContent ?? "");
    const vehicleRowTexts = texts.slice(1); // skip header
    // VEH-A must appear before VEH-B and VEH-C.
    const idxA = vehicleRowTexts.findIndex((t) => t.includes("VEH-A"));
    const idxB = vehicleRowTexts.findIndex((t) => t.includes("VEH-B"));
    const idxC = vehicleRowTexts.findIndex((t) => t.includes("VEH-C"));
    expect(idxA, "VEH-A (ratio 3.0) should be first").toBeLessThan(idxB);
    expect(idxB, "VEH-B (ratio 2.0) should be before VEH-C (ratio 1.5)").toBeLessThan(idxC);
  });

  it("null ratioCohort shows — (not ×0.00) and sorts last (F_overview_ratio_null_to_zero)", async () => {
    const fleetMeanCpm = 1.25;
    serveFi(mockFetch as never, {
      ...healthyFi(),
      "/cpm": () =>
        json({
          ...cpmBody(),
          data: [
            { group: "VEH-KNOWN", cpm: 2.5, totalCost: 2500, totalMiles: 1000 },
            { group: "VEH-NULL-RATIO", cpm: 3.0, totalCost: 3000, totalMiles: 1000 },
          ],
        }),
      "/cpm/outliers": () =>
        json({
          fleetMeanCpm,
          data: [
            // VEH-KNOWN has a real ratioCohort, VEH-NULL-RATIO has null.
            { group: "VEH-KNOWN", cpm: 2.5, totalCost: 2500, totalMiles: 1000, ratioCohort: 2.0, computedAt: CPM_AT },
            { group: "VEH-NULL-RATIO", cpm: 3.0, totalCost: 3000, totalMiles: 1000, ratioCohort: null, computedAt: CPM_AT },
          ],
          computedAt: CPM_AT,
          provenance: "simulated",
        }),
    });
    renderPage();
    await settled();

    const costTile = tile("cost");
    // VEH-KNOWN should appear before VEH-NULL-RATIO (nulls sort last).
    const rows = Array.from(costTile.querySelectorAll("tr")).map((r) => r.textContent ?? "");
    const dataRows = rows.slice(1);
    const idxKnown = dataRows.findIndex((t) => t.includes("VEH-KNOWN"));
    const idxNull = dataRows.findIndex((t) => t.includes("VEH-NULL-RATIO"));
    expect(idxKnown, "VEH-KNOWN (non-null ratio) should come before VEH-NULL-RATIO").toBeLessThan(idxNull);

    // F_overview_ratio_null_to_zero: if null maps to ×0.00 instead of Unavailable,
    // the VEH-NULL-RATIO row shows "×0.00" — this assertion catches that mutant.
    const nullRow = costTile.textContent;
    expect(nullRow).not.toContain("×0.00");
    // The null-ratio row shows the FieldUnavailable text instead.
    expect(costTile.textContent).toContain("Unavailable");
  });
});

// ─── Utilization on "All my fleets" and on depot fleets ─────────────────────
// issues/2026-10-21-fi-util-tile-all-fleets/: the default view showed "Select a fleet to view
// utilization data." The tile now uses the picker's fleet list to ask about the rental and
// car-share fleets only, and says what the figure applies to when there is none.

describe("Utilization on all fleets and on depot fleets", () => {
  const card = () => screen.getByTestId("fi-kpi-utilization");
  const utilUrls = () => fetchedUrls().filter((u) => /\/(utilization|gaps)$/.test(u.pathname));

  it("All my fleets: the card and the tile show the rental fleet's figure, named, with its location counts", async () => {
    const { container } = renderPage();
    await settled();
    expect(card().getAttribute("data-tile-state")).toBe("data");
    expect(screen.getByTestId("fi-kpi-utilization-value").textContent).toBe("72.5%");
    expect(within(card()).getByText("Fleet: Rental / car share")).toBeInTheDocument();
    const t = tile("utilization");
    expect(t.getAttribute("data-tile-state")).toBe("data");
    expect(screen.getByTestId("util-pct-value").textContent).toBe("72.5%");
    expect(screen.getByTestId("util-locations-value").textContent).toBe("6");
    expect(within(t).getByText("2 too many · 4 too few")).toBeInTheDocument();
    expect(screen.getByTestId("util-gap-value").textContent).toBe("11");
    expect(within(t).getByText("Fleet: Rental / car share")).toBeInTheDocument();
    expect(within(t).getByText(/In the Action Queue/).textContent).toMatch(/In the Action Queue:\s*0\b/);
    expect(screen.getByTestId("fi-tile-utilization-as-of").textContent).toBe(screen.getByTestId("fi-kpi-utilization-as-of").textContent);
    expect(container.textContent).not.toMatch(/select a fleet/i);
  });

  it("All my fleets with no utilization-type fleet visible: one plain sentence on the card and the tile, and no utilization request", async () => {
    // Neither-kind fleets only (no rental or depot types): the sentence, no request.
    fleetFilter.fleetList = { status: "loaded", fleets: [{ id: "FLEET-1780002982", name: "Test Fleet" }] };
    const { container } = renderPage();
    await settled();
    for (const el of [card(), tile("utilization")]) {
      expect(el.getAttribute("data-tile-state")).toBe("unavailable");
      expect(within(el).getByText(UTILIZATION_APPLIES_TO)).toBeInTheDocument();
      expect(el.textContent).not.toMatch(/\d/);
    }
    expect(utilUrls()).toEqual([]);
    for (const u of fetchedUrls()) expect(u.searchParams.has("fleetId"), u.pathname).toBe(false);
    expect(container.textContent).not.toMatch(/select a fleet/i);
  });

  it("a delivery fleet selected: shows trip-based utilization figures; /gaps is never requested (G9-D5)", async () => {
    // Delivery fleet is now a utilization fleet: it is asked about and returns basis:"trips".
    fleetFilter.selectedFleetId = DELIVERY_FLEET.id;
    // Override /utilization to return a depot body for the delivery fleet.
    serveFi(mockFetch, {
      ...healthyFi(),
      "/utilization": () => json(depotUtilizationBody7(DELIVERY_FLEET.id)),
    });
    const { container } = renderPage();
    await settled();
    const t = tile("utilization");
    expect(t.getAttribute("data-tile-state")).toBe("data");
    // Depot figure is shown, not the sentence.
    expect(screen.getByTestId("util-pct-value").textContent).toContain("62.4");
    // Gaps N/A for depot fleets: shows "—" (never 0, never "Unavailable"-as-error).
    expect(within(t).getByTestId("util-locations-value").textContent).toBe("—");
    expect(within(t).getByTestId("util-gap-value").textContent).toBe("—");
    // /gaps is not requested for a depot fleet.
    expect(utilUrls().filter((u) => /\/gaps$/.test(u.pathname))).toHaveLength(0);
    // The other tiles still read the selected fleet.
    expect(fetchedUrls().some((u) => u.searchParams.get("fleetId") === DELIVERY_FLEET.id)).toBe(true);
    expect(container.textContent).not.toMatch(/trip history/i);
  });

  it("while the picker's list loads, the tile waits and asks nothing; then it shows the figure", async () => {
    fleetFilter.fleetList = { status: "loading" };
    const { rerenderPage } = renderPage();
    await waitFor(() => expect(tile("cost").getAttribute("data-tile-state")).toBe("data"));
    expect(tile("utilization").getAttribute("data-tile-state")).toBe("loading");
    expect(card().getAttribute("data-tile-state")).toBe("loading");
    expect(utilUrls()).toEqual([]);

    fleetFilter.fleetList = LOADED_FLEETS;
    rerenderPage();
    await waitFor(() => expect(tile("utilization").getAttribute("data-tile-state")).toBe("data"));
    expect(screen.getByTestId("util-pct-value").textContent).toBe("72.5%");
    for (const u of utilUrls()) expect(u.searchParams.get("fleetId")).toBe(RENTAL_FLEET.id);
  });

  it("the picker's list couldn't load: on all fleets the tile says so, never 'select a fleet'", async () => {
    fleetFilter.fleetList = { status: "failed" };
    renderPage();
    await settled();
    for (const el of [card(), tile("utilization")]) {
      expect(el.getAttribute("data-tile-state")).toBe("unavailable");
      expect(within(el).getByText(FLEET_LIST_UNAVAILABLE_REASON)).toBeInTheDocument();
    }
    expect(utilUrls()).toEqual([]);
  });

  it("two rental fleets: each figure named, an unavailable fleet reads Unavailable with no number, no combined figure", async () => {
    const at = new Date(2026, 9, 1, 6, 42).toISOString();
    const sources = {
      ...sampleSources(),
      utilization: resolved({
        state: "data",
        as_of: at,
        data: {
          target_pct: 85,
          awaiting_decision: null,
          by_fleet: [
            { fleet_id: "fleet-a", fleet_name: "Rental / car share", state: "data", as_of: at,
              data: { utilization_pct: 72.5, target_pct: 85, locations_too_many: 2, locations_too_few: 4, demand_gap_vehicles_7d: 11, awaiting_decision: 1 } },
            { fleet_id: "fleet-b", fleet_name: "Car share East", state: "unavailable",
              reason: "Fleet intelligence data is out of date, so it isn't shown." },
          ],
        },
      }),
    } as OverviewSources;
    renderPage({ sources });
    await settled();

    const a = screen.getByTestId("util-fleet-fleet-a");
    expect(within(a).getByText("Rental / car share")).toBeInTheDocument();
    expect(within(a).getByTestId("util-pct-fleet-a-value").textContent).toBe("72.5%");
    expect(within(a).getByTestId("util-locations-fleet-a-value").textContent).toBe("6");
    expect(within(a).getByTestId("util-gap-fleet-a-value").textContent).toBe("11");
    const b = screen.getByTestId("util-fleet-fleet-b");
    expect(within(b).getByText("Car share East")).toBeInTheDocument();
    expect(within(b).getByText("Unavailable")).toBeInTheDocument();
    expect(within(b).getByText("Fleet intelligence data is out of date, so it isn't shown.")).toBeInTheDocument();
    expect(b.textContent).not.toMatch(/\d/);
    // One fleet's count is unknown, so the tile's queue count is too.
    expect(within(tile("utilization")).getByText(/In the Action Queue/).textContent).toMatch(/Unavailable/);

    // The card lists both fleets by name, the unavailable one without a number.
    const ka = screen.getByTestId("fi-kpi-utilization-fleet-fleet-a");
    expect(ka.textContent).toContain("72.5%");
    expect(ka.textContent).toContain("Rental / car share");
    const kb = screen.getByTestId("fi-kpi-utilization-fleet-fleet-b");
    expect(kb.textContent).toContain("Car share East");
    expect(kb.textContent).toContain("Unavailable");
    expect(kb.textContent).not.toMatch(/\d/);
    // No combined figure anywhere on the card.
    const percents = card().textContent!.match(/\d+(\.\d+)?%/g) ?? [];
    expect(percents.sort()).toEqual(["72.5%", "85%"].sort());
  });
});

// ── W5 (G9-D8): label by basis ─────────────────────────────────────────────────

describe("W5 (G9-D8): utilization tile and KPI card label by basis", () => {
  const depotUtil = {
    state: "data" as const,
    as_of: "2026-10-07T06:42:00Z",
    data: {
      utilization_pct: 62.4,
      target_pct: 85,
      locations_too_many: null,
      locations_too_few: null,
      demand_gap_vehicles_7d: null,
      awaiting_decision: null,
      basis: "trips" as const,
    },
  };

  const kpiCard = () => screen.getByTestId("fi-kpi-utilization");

  it("trips basis: tile label is 'Trip utilization (duty hours)', not 'Utilization' (W5)", async () => {
    const sources = { ...sampleSources(), utilization: resolved(depotUtil) };
    renderPage({ sources });
    await settled();
    const t = tile("utilization");
    expect(t.getAttribute("data-tile-state")).toBe("data");
    // Overview tile Kpi label should say "Trip utilization (duty hours)".
    expect(t.textContent).toContain("Trip utilization (duty hours)");
  });

  it("trips basis: KPI card label is 'Trip utilization (duty hours)' (W5)", async () => {
    const sources = { ...sampleSources(), utilization: resolved(depotUtil) };
    renderPage({ sources });
    await settled();
    const c = kpiCard();
    expect(c.textContent).toContain("Trip utilization (duty hours)");
    expect(c.textContent).not.toContain("Fleet utilization");
  });

  it("CATCHES-trips-shows-target-mutant: trips figure never shows 'Below target' or 'Critical' (W5)", async () => {
    // Depot fleet: 62.4% would be "Critical — below 70%" under rental rules.
    // Fix: no target/status wording for trips figures.
    const sources = { ...sampleSources(), utilization: resolved(depotUtil) };
    renderPage({ sources });
    await settled();
    const c = kpiCard();
    const t = tile("utilization");
    for (const el of [c, t]) {
      expect(el.textContent).not.toMatch(/Below target|Critical|Healthy range/);
      // Target pct (85) must not appear as a target label.
      expect(el.textContent).not.toMatch(/Target 85/);
    }
  });

  it("on_rent basis (rental): tile and card still say 'Utilization' and show target (W5)", async () => {
    const rentalUtil = {
      state: "data" as const,
      as_of: "2026-10-07T06:42:00Z",
      data: {
        utilization_pct: 72.5,
        target_pct: 85,
        locations_too_many: 2,
        locations_too_few: 4,
        demand_gap_vehicles_7d: 11,
        awaiting_decision: 0,
        // no basis field = on_rent default
      },
    };
    const sources = { ...sampleSources(), utilization: resolved(rentalUtil) };
    renderPage({ sources });
    await settled();
    const c = kpiCard();
    const t = tile("utilization");
    // Card header must NOT say trips label.
    expect(c.textContent).not.toContain("Trip utilization (duty hours)");
    // Tile must show target wording.
    expect(t.textContent).toMatch(/Target 85|Below target|Healthy range/);
    expect(t.textContent).not.toContain("Trip utilization (duty hours)");
  });
});

// ── W4 (G9-D8): depot InQueue shows "Not applicable" not "Unavailable" ─────────

describe("W4 (G9-D8): depot entry InQueue renders not-applicable, not Unavailable", () => {
  const depotUtilFleet = {
    state: "data" as const,
    as_of: "2026-10-07T06:42:00Z",
    data: {
      utilization_pct: 62.4,
      target_pct: 85,
      locations_too_many: null,
      locations_too_few: null,
      demand_gap_vehicles_7d: null,
      awaiting_decision: null,  // null = N/A for depot, not a failure
      basis: "trips" as const,
    },
  };

  it("W4-not-applicable: depot entry InQueue says 'Not applicable for this fleet type', not 'Unavailable'", async () => {
    // RED before fix: InQueue renders null as "Unavailable" for both failure and N/A.
    const sources = { ...sampleSources(), utilization: resolved(depotUtilFleet) };
    renderPage({ sources });
    await settled();
    const t = tile("utilization");
    expect(t.getAttribute("data-tile-state")).toBe("data");
    // Must NOT say "Unavailable" for a null that means N/A.
    expect(t.textContent).not.toContain("Unavailable");
    // Must say "Not applicable for this fleet type".
    expect(t.textContent).toContain("Not applicable for this fleet type");
  });
});

// ── W-c2-2: demand-gap "Not applicable" text for depot fleet ──────────────────

describe("W-c2-2: demand-gap support text for depot (trips) fleet", () => {
  it("W-c2-2 demand-gap: single depot fleet shows 'Not applicable for this fleet type', not 'Vehicles short'", async () => {
    // A single depot fleet: demand_gap_vehicles_7d is null (N/A, not a failure).
    // The support text under util-gap must say "Not applicable..." not "Vehicles short at busy locations".
    const depotSingle = {
      state: "data" as const,
      as_of: "2026-10-07T06:42:00Z",
      data: {
        utilization_pct: 62.4,
        target_pct: 85,
        locations_too_many: null,
        locations_too_few: null,
        demand_gap_vehicles_7d: null,
        awaiting_decision: null,
        basis: "trips" as const,
      },
    };
    const sources = { ...sampleSources(), utilization: resolved(depotSingle) };
    renderPage({ sources });
    await settled();
    const t = tile("utilization");
    expect(t.getAttribute("data-tile-state")).toBe("data");
    // Support text must say "Not applicable" and must NOT say "Vehicles short at busy locations".
    expect(t.textContent).toContain("Not applicable for this fleet type");
    expect(t.textContent).not.toContain("Vehicles short at busy locations");
    // Value is "—" (null)
    expect(screen.getByTestId("util-gap-value").textContent).toBe("—");
  });

  it("W-c2-2 rental-gap: rental fleet still shows 'Vehicles short at busy locations'", async () => {
    // Rental fleet (no basis field): demand-gap support must stay as "Vehicles short at busy locations".
    const rentalSingle = {
      state: "data" as const,
      as_of: "2026-10-07T06:42:00Z",
      data: {
        utilization_pct: 72.5,
        target_pct: 85,
        locations_too_many: 2,
        locations_too_few: 4,
        demand_gap_vehicles_7d: 11,
        awaiting_decision: 0,
      },
    };
    const sources = { ...sampleSources(), utilization: resolved(rentalSingle) };
    renderPage({ sources });
    await settled();
    const t = tile("utilization");
    expect(t.textContent).toContain("Vehicles short at busy locations");
    expect(t.textContent).not.toContain("Not applicable for this fleet type");
  });
});

// ── W-c2-3: by-fleet trips lines neutral indicator + no chart Target for trips ──

describe("W-c2-3: by-fleet trips lines neutral + Target scoped to on-rent; chart no Target for trips", () => {
  const EAST: typeof RENTAL_FLEET = { id: "depot-east", name: "East Depot", fleetType: "delivery" };

  it("W-c2-3 by-fleet: trips line shows '(trips)' and no success/warning; rental shows success/warning; Target shows for rental", async () => {
    // By-fleet with one rental + one depot (trips): trips line must use neutral "pending"
    // indicator with "(trips)" label; rental gets success/warning; Target only shown for rental side.
    const at = "2026-10-07T06:42:00Z";
    const sources = {
      ...sampleSources(),
      utilization: resolved({
        state: "data",
        as_of: at,
        data: {
          target_pct: 85,
          awaiting_decision: null,
          has_rental: true,
          by_fleet: [
            { fleet_id: RENTAL_FLEET.id, fleet_name: "Rental / car share", state: "data" as const, as_of: at,
              data: { utilization_pct: 72.5, target_pct: 85, locations_too_many: 2, locations_too_few: 4, demand_gap_vehicles_7d: 11, awaiting_decision: 1 } },
            { fleet_id: EAST.id, fleet_name: "East Depot", state: "data" as const, as_of: at,
              data: { utilization_pct: 62.4, target_pct: 85, locations_too_many: null, locations_too_few: null, demand_gap_vehicles_7d: null, awaiting_decision: null, basis: "trips" as const } },
          ],
        },
      }),
    } as OverviewSources;
    renderPage({ sources });
    await settled();
    const depotLine = screen.getByTestId(`fi-kpi-utilization-fleet-${EAST.id}`);
    const rentalLine = screen.getByTestId(`fi-kpi-utilization-fleet-${RENTAL_FLEET.id}`);
    // Depot/trips line: contains "(trips)" and the value, neutral "pending" icon — no success/warning.
    // textContent never carries the icon type; the DOM class is the only reliable check.
    expect(depotLine.textContent).toContain("(trips)");
    expect(depotLine.textContent).toContain("62.4%");
    expect(depotLine.querySelector('[class*="status-warning"],[class*="status-success"]')).toBeNull();
    // S-c3-3(a): trips line uses neutral info icon, not pending — icon class query, not textContent.
    expect(depotLine.querySelector('[class*="status-info"]')).not.toBeNull();
    // Rental line: no "(trips)" label; has a success/warning status icon.
    expect(rentalLine.textContent).not.toContain("(trips)");
    expect(rentalLine.textContent).toContain("72.5%");
    expect(rentalLine.querySelector('[class*="status-warning"],[class*="status-success"]')).not.toBeNull();
    // Target shown for rental side (there is a rental entry) — the card shows "Target ..."
    const card = screen.getByTestId("fi-kpi-utilization");
    expect(card.textContent).toContain("Target");
  });

  it("W-c2-3 depot-only-no-target: depot-only by-fleet — Target not shown", async () => {
    // Depot-only list: no rental entry → Target text must not appear on the card.
    const at = "2026-10-07T06:42:00Z";
    const sources = {
      ...sampleSources(),
      utilization: resolved({
        state: "data",
        as_of: at,
        data: {
          target_pct: 85,
          awaiting_decision: null,
          has_rental: false,
          by_fleet: [
            { fleet_id: EAST.id, fleet_name: "East Depot", state: "data" as const, as_of: at,
              data: { utilization_pct: 62.4, target_pct: 85, locations_too_many: null, locations_too_few: null, demand_gap_vehicles_7d: null, awaiting_decision: null, basis: "trips" as const } },
          ],
        },
      }),
    } as OverviewSources;
    renderPage({ sources });
    await settled();
    const card = screen.getByTestId("fi-kpi-utilization");
    expect(card.getAttribute("data-tile-state")).toBe("data");
    // No Target text — depot-only list.
    expect(card.textContent).not.toContain("Target 85");
    // The line contains "(trips)".
    expect(card.textContent).toContain("(trips)");
  });

  it("W-c2-3 chart-no-target: single depot fleet — KPI card shows no Target percentage", async () => {
    // A single depot fleet: support is null (no "Target X%"), so the KPI card must
    // not show any "Target" wording. Also verifies the chart renders (no-trend test
    // would catch an empty daily series). The chart series fix (no threshold) is what
    // removes Target from the rendered chart; without a chartProps spy we verify the
    // card-level effect: no Target text in the card at all.
    const depotWithDaily = {
      state: "data" as const,
      as_of: "2026-10-07T06:42:00Z",
      data: {
        utilization_pct: 62.4,
        target_pct: 85,
        locations_too_many: null,
        locations_too_few: null,
        demand_gap_vehicles_7d: null,
        awaiting_decision: null,
        basis: "trips" as const,
        daily_utilization_pct: [
          { date: "2026-10-01", utilization_pct: 60 },
          { date: "2026-10-02", utilization_pct: 63 },
          { date: "2026-10-03", utilization_pct: 62.4 },
        ],
      },
    };
    const sources = { ...sampleSources(), utilization: resolved(depotWithDaily) };
    renderPage({ sources });
    await settled();
    const card = screen.getByTestId("fi-kpi-utilization");
    expect(card.getAttribute("data-tile-state")).toBe("data");
    // The value shows the trips figure.
    expect(screen.getByTestId("fi-kpi-utilization-value").textContent).toBe("62.4%");
    // The chart renders and has NO [aria-label="Target"] element (threshold series omitted for trips-basis).
    // Note: textContent never holds "Target" even with a threshold; the DOM query is the correct check.
    const chartEl = screen.getByTestId("fi-kpi-utilization-chart");
    expect(chartEl.querySelector('[aria-label="Target"]')).toBeNull();
    expect(chartEl.textContent).not.toBe("No trend from this source");
    expect(chartEl.querySelector("svg")).not.toBeNull();
  });

  it("W-c2-3 chart-has-target-for-rental: rental fleet with daily series — chart has Target threshold", async () => {
    // Rental fleet with a daily series: the threshold series is included, so the chart
    // must render a [aria-label="Target"] group element. This is the counterpart of
    // chart-no-target: trips omits it, on-rent includes it.
    const rentalWithDaily = {
      state: "data" as const,
      as_of: "2026-10-07T06:42:00Z",
      data: {
        utilization_pct: 72.5,
        target_pct: 85,
        locations_too_many: 2,
        locations_too_few: 4,
        demand_gap_vehicles_7d: 11,
        awaiting_decision: 1,
        daily_utilization_pct: [
          { date: "2026-10-01", utilization_pct: 70 },
          { date: "2026-10-02", utilization_pct: 73 },
          { date: "2026-10-03", utilization_pct: 72.5 },
        ],
      },
    };
    const sources = { ...sampleSources(), utilization: resolved(rentalWithDaily) };
    renderPage({ sources });
    await settled();
    const chartEl = screen.getByTestId("fi-kpi-utilization-chart");
    // Rental fleet with daily series: chart MUST include the Target threshold element.
    expect(chartEl.querySelector('[aria-label="Target"]')).not.toBeNull();
  });
});

// ── W-c3-2: depot-only by-fleet tile — queue line "Not applicable", not "Unavailable" ──────────

describe("W-c3-2: depot-only All-my-fleets tile — queue line shows Not applicable", () => {
  const EAST2: typeof RENTAL_FLEET = { id: "depot-east", name: "East Depot", fleetType: "delivery" };
  const WEST2: typeof RENTAL_FLEET = { id: "depot-west", name: "West Depot", fleetType: "field" };

  it("W-c3-2 depot-only-queue-na: depot-only list (has_rental=false) → queue reads 'Not applicable…', not 'Unavailable'", async () => {
    // Two depot entries, has_rental: false, awaiting_decision: null.
    // InQueue must render "Not applicable for this fleet type" because has_rental === false.
    // With the mutant W2c-byfleet-queue-na-dropped (notApplicable={false}), null count renders
    // FieldUnavailable = "Unavailable", so this test fails and catches the mutant.
    // Keep the existing mixed-fleet test (:1226) as the "Unavailable" counterpart.
    const at = "2026-10-07T06:42:00Z";
    const sources = {
      ...sampleSources(),
      utilization: resolved({
        state: "data",
        as_of: at,
        data: {
          target_pct: 85,
          awaiting_decision: null,
          has_rental: false,
          by_fleet: [
            { fleet_id: EAST2.id, fleet_name: "East Depot", state: "data" as const, as_of: at,
              data: { utilization_pct: 62.4, target_pct: 85, locations_too_many: null, locations_too_few: null, demand_gap_vehicles_7d: null, awaiting_decision: null, basis: "trips" as const } },
            { fleet_id: WEST2.id, fleet_name: "West Depot", state: "data" as const, as_of: at,
              data: { utilization_pct: 78.1, target_pct: 85, locations_too_many: null, locations_too_few: null, demand_gap_vehicles_7d: null, awaiting_decision: null, basis: "trips" as const } },
          ],
        },
      }),
    } as OverviewSources;
    renderPage({ sources });
    await settled();
    const t = tile("utilization");
    // The queue line must say "Not applicable for this fleet type" — not "Unavailable".
    const queueLine = within(t).getByText(/In the Action Queue/);
    expect(queueLine.textContent).toContain("Not applicable for this fleet type");
    expect(queueLine.textContent).not.toContain("Unavailable");
  });
});

// ── S-c3-3(b) + S-c3-3(c): trips label on all-trips by-fleet; fleet name kept for single depot ─────

describe("S-c3-3(b): depot-only by-fleet card label is 'Trip utilization (duty hours)'", () => {
  const SOUTH: typeof RENTAL_FLEET = { id: "depot-south", name: "South Depot", fleetType: "delivery" };
  const NORTH: typeof RENTAL_FLEET = { id: "depot-north", name: "North Depot", fleetType: "field" };

  it("S-c3-3(b) all-trips-by-fleet: every entry trips → label is Trip utilization (duty hours)", async () => {
    // When every data entry of a by-fleet list has basis==="trips", the KPI card's label
    // should read "Trip utilization (duty hours)" instead of "Fleet utilization".
    // Asserted via [data-kpi-label] attribute on the label span — not textContent.
    // Before the fix: label span carries data-kpi-label="Fleet utilization" → query fails.
    // After fix (label condition extended + data-kpi-label added to span): query succeeds.
    const at = "2026-10-07T06:42:00Z";
    const sources = {
      ...sampleSources(),
      utilization: resolved({
        state: "data",
        as_of: at,
        data: {
          target_pct: 85,
          awaiting_decision: null,
          has_rental: false,
          by_fleet: [
            { fleet_id: SOUTH.id, fleet_name: "South Depot", state: "data" as const, as_of: at,
              data: { utilization_pct: 55.0, target_pct: 85, locations_too_many: null, locations_too_few: null, demand_gap_vehicles_7d: null, awaiting_decision: null, basis: "trips" as const } },
            { fleet_id: NORTH.id, fleet_name: "North Depot", state: "data" as const, as_of: at,
              data: { utilization_pct: 70.0, target_pct: 85, locations_too_many: null, locations_too_few: null, demand_gap_vehicles_7d: null, awaiting_decision: null, basis: "trips" as const } },
          ],
        },
      }),
    } as OverviewSources;
    renderPage({ sources });
    await settled();
    const card = screen.getByTestId("fi-kpi-utilization");
    // The label span must carry data-kpi-label="Trip utilization (duty hours)" — attribute query, not textContent.
    expect(card.querySelector('[data-kpi-label="Trip utilization (duty hours)"]')).not.toBeNull();
    // Counter-check: when there is a rental entry, label stays "Fleet utilization".
    // (The existing W-c2-3 by-fleet test covers the mixed case; this test is all-trips-only.)
  });
});

describe("S-c3-3(c): single depot fleet — Fleet name line kept, no target indicator", () => {
  it("S-c3-3(c) depot-single-fleet-name: trips basis + fleet_name → fleet name span exists", async () => {
    // For a single depot fleet with a fleet_name, the KPI card support must show the
    // 'Fleet: <name>' line (fi-kpi-utilization-fleet testid) even though there is no target indicator.
    // Before the fix: support=null for trips drops the whole support block including the fleet name span.
    // After fix: fleet name span is kept; only the target StatusIndicator is dropped.
    const depotWithName = {
      state: "data" as const,
      as_of: "2026-10-07T06:42:00Z",
      data: {
        utilization_pct: 62.4,
        target_pct: 85,
        locations_too_many: null,
        locations_too_few: null,
        demand_gap_vehicles_7d: null,
        awaiting_decision: null,
        basis: "trips" as const,
        fleet_name: "East Depot",
      },
    };
    const sources = { ...sampleSources(), utilization: resolved(depotWithName) };
    renderPage({ sources });
    await settled();
    const card = screen.getByTestId("fi-kpi-utilization");
    expect(card.getAttribute("data-tile-state")).toBe("data");
    // S-c3-3(c): fleet name span is present — DOM testid query, not textContent.
    expect(screen.queryByTestId("fi-kpi-utilization-fleet")).not.toBeNull();
    // S-c3-3(c): no target StatusIndicator (no warning or success icon outside the chart).
    const chartEl = screen.getByTestId("fi-kpi-utilization-chart");
    const cardWithoutChart = document.createElement("div");
    // Check the card itself: strip chart and look for no warning/success icon in support area
    // The target indicator (warning/success) must be absent — only the fleet-name span is in support.
    expect(card.querySelector('[class*="status-warning"],[class*="status-success"]')).toBeNull();
  });
});
