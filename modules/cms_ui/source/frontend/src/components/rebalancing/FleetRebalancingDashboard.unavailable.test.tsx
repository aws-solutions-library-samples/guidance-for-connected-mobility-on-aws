// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Rebalancing screen honesty (G7E-D9, D11, D14, G9-D5 — spec 2026-10-06-fi-rebalancing-stage-e):
// - every panel whose source fails shows "Unavailable" with the reason, never 0;
// - a real 0 (from a healthy source) still shows;
// - a depot fleet (basis==="trips") shows real figures: utilization %, vehicles, "In use yesterday";
// - depot fleet never requests /gaps;
// - the KPI band is the first element on the page (overlaps the header like every other FI page);
// - no controls, no links, no location ids rendered as markup.

import React from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../utils/authFetch", () => ({ authFetch: vi.fn() }));
// Pass-through wrapper so a test can read the props the dashboard gives the bar chart (architect,
// review c-C1 follow-up: the note alone can't show a null row was kept out of the series).
const chartProps = vi.hoisted(() => ({ last: null as null | { series: { data: { x: string; y: unknown }[] }[]; xDomain?: string[] } }));
vi.mock("@cloudscape-design/components/bar-chart", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@cloudscape-design/components/bar-chart")>();
  const { createElement } = await import("react");
  const Real = actual.default as unknown as React.FC<Record<string, unknown>>;
  return {
    ...actual,
    default: (props: Record<string, unknown>) => {
      chartProps.last = props as unknown as typeof chartProps.last;
      return createElement(Real, props);
    },
  };
});
vi.mock("react-router-dom", () => ({ useNavigate: vi.fn(() => vi.fn()) }));
vi.mock("../../auth/useUserRole", () => ({
  useUserRole: () => ({ canWrite: false, fleetIds: [] }),
}));
vi.mock("../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com/",
  isDemoMode: () => false,
}));

// Fleet filter: return the demo rental fleet so all routes are called.
const FLEET_ID = "demo-rental-carshare";
vi.mock("../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({
    selectedFleetId: FLEET_ID,
    setSelectedFleetId: () => {},
    pickerLockReason: null,
    setPickerLockReason: () => {},
  })),
}));

// Stand-in map: records markers and popups.
const mapMock = vi.hoisted(() => {
  const markers: { lngLat?: [number, number]; popup?: { dom?: HTMLElement }; label?: string }[] = [];
  let onLoad: (() => void) | null = null;
  class Map {
    addControl() {}
    on(event: string, cb: () => void) {
      if (event === "load") onLoad = cb;
    }
    remove() {}
  }
  class Popup {
    dom?: HTMLElement;
    setDOMContent(node: HTMLElement) {
      this.dom = node;
      return this;
    }
  }
  class Marker {
    rec: { lngLat?: [number, number]; popup?: { dom?: HTMLElement }; label?: string } = {};
    constructor(o: { element: HTMLElement }) {
      this.rec.label = o.element.textContent ?? "";
      markers.push(this.rec);
    }
    setLngLat(c: [number, number]) {
      this.rec.lngLat = c;
      return this;
    }
    setPopup(p: { dom?: HTMLElement }) {
      this.rec.popup = p;
      return this;
    }
    addTo() {
      return this;
    }
  }
  class NavigationControl {}
  return {
    markers,
    lib: { Map, Popup, Marker, NavigationControl },
    loaded: () => onLoad !== null,
    fireLoad: () => onLoad?.(),
    reset: () => {
      markers.length = 0;
      onLoad = null;
    },
  };
});
vi.mock("maplibre-gl", () => ({ default: mapMock.lib }));
vi.mock("maplibre-gl/dist/maplibre-gl.css", () => ({}));
vi.mock("@aws/amazon-location-utilities-auth-helper", () => ({
  withIdentityPoolId: vi.fn(async () => ({ getMapAuthenticationOptions: () => ({}) })),
}));

import { readdirSync, readFileSync } from "fs";
import { resolve } from "path";
import { act } from "@testing-library/react";

import { authFetch } from "../../utils/authFetch";
import FleetRebalancingDashboard, { ACTIVITY_UNAVAILABLE_REASON } from "./FleetRebalancingDashboard";
import RebalanceActionQueue from "./RebalanceActionQueue";
import VehicleAvailability from "./VehicleAvailability";
import RebalanceAgentFeed from "./RebalanceAgentFeed";
import { MAP_LOAD_FAILED, popupContent } from "./UtilizationHeatmap";
import type { HeatmapLocation } from "./UtilizationHeatmap";
import { withIdentityPoolId } from "@aws/amazon-location-utilities-auth-helper";
import {
  DEPOT_UNAVAILABLE_MESSAGE,
  UTILIZATION_PATH,
  GAPS_PATH,
  LOCATIONS_PATH,
} from "./rebalanceSource";
import { NOT_CONNECTED_REASON } from "../fleet-intelligence/overview/overviewSources";
import { UNEXPECTED_SHAPE_REASON } from "../fleet-intelligence/overview/fiApiSources";
import { SOURCE_FAILED_REASON } from "../fleet-intelligence/overview/tileContract";
import { json } from "../fleet-intelligence/overview/__tests__/fiApiFixtures";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { useFleetFilter } from "../fleet-filter/FleetFilter";


const mockFetch = vi.mocked(authFetch);

// ── Test IDs ───────────────────────────────────────────────────────────────────

const KPIS = [
  "rebalance-kpi-utilization",
  "rebalance-kpi-total",
  "rebalance-kpi-active",
  "rebalance-kpi-idle",
  "rebalance-kpi-surplus",
  "rebalance-kpi-deficit",
];
const PANELS = ["rebalance-panel-utilization", "rebalance-panel-locations", "rebalance-panel-heatmap"];

/** A zero in any form: 0, 0.0, 0%, (0). */
const ZERO = /(^|[^\d.,])0(\.0+)?(?![\d.,])/;

// ── Test fixtures ──────────────────────────────────────────────────────────────

const UTIL_BODY = {
  fleetId: FLEET_ID,
  fleetKind: "rental" as const, // G9-D7: /utilization carries fleetKind on every 200 answer
  dimension: "location",
  days: 7,
  dataAsOf: "2026-10-01",
  computedAt: "2026-10-02T06:40:00Z",
  cacheAgeHours: 2,
  summary: {
    utilizationPct: 75,
    onRentHours: 100,
    availableHours: 133,
    vehiclesOnRentLastDay: 9,
    vehiclesIdleLastDay: 3,
    lastDay: "2026-10-01",
  },
  rows: [
    {
      locationId: "loc-den",
      locationName: "Denver",
      metro: "Denver",
      district: "Central",
      locationType: "hub",
      vehicles: 8,
      onRentHours: 50,
      availableHours: 80,
      utilizationPct: 62.5,
    },
    {
      locationId: "loc-dal",
      locationName: "Dallas",
      metro: "Dallas",
      district: "South",
      locationType: "hub",
      vehicles: 4,
      onRentHours: 40,
      availableHours: 40,
      utilizationPct: 100,
    },
  ],
};

const GAPS_BODY = {
  fleetId: FLEET_ID,
  horizon: 7,
  dataAsOf: "2026-10-01",
  materialisedOn: "2026-10-01",
  computedAt: "2026-10-02T06:40:00Z",
  cacheAgeHours: 2,
  summary: {
    deficitLocations: 0,
    surplusLocations: 1,
    balancedLocations: 1,
    vehiclesShort: 0,
  },
  rows: [
    {
      locationId: "loc-den",
      locationName: "Denver",
      metro: "Denver",
      status: "surplus",
      forecastHours: 70,
      supplyVehicles: 8,
      forecastUtilizationPct: 62.5,
      vehiclesShort: 0,
      vehiclesSpare: 2,
    },
    {
      locationId: "loc-dal",
      locationName: "Dallas",
      metro: "Dallas",
      status: "balanced",
      forecastHours: 40,
      supplyVehicles: 4,
      forecastUtilizationPct: 100,
      vehiclesShort: 0,
      vehiclesSpare: 0,
    },
  ],
};

const LOCS_BODY = {
  fleetId: FLEET_ID,
  rebalancing: true,
  locations: [
    {
      locationId: "loc-den",
      name: "Denver",
      metro: "Denver",
      district: "Central",
      locationType: "hub",
      latitude: 39.74,
      longitude: -104.99,
      parkingSpaces: 20,
      assignedVehicles: 8,
      createdAt: "2026-01-01",
    },
    {
      locationId: "loc-dal",
      name: "Dallas",
      metro: "Dallas",
      district: "South",
      locationType: "hub",
      latitude: 32.78,
      longitude: -96.8,
      parkingSpaces: 15,
      assignedVehicles: 4,
      createdAt: "2026-01-01",
    },
  ],
  cachedAt: null,
};

// ── Route dispatch helpers ─────────────────────────────────────────────────────

const routeOf = (url: unknown) => new URL(String(url)).pathname;

/** Mock all three routes with their happy-path bodies. */
const answerAll = () =>
  mockFetch.mockImplementation((url) => {
    const p = routeOf(url);
    if (p === UTILIZATION_PATH) return json(UTIL_BODY);
    if (p === GAPS_PATH) return json(GAPS_BODY);
    if (p === LOCATIONS_PATH) return json(LOCS_BODY);
    return json({ error: "unexpected" }, 500);
  });

/** Mock all three routes to fail with the given status. */
const answerError = (status = 500) =>
  mockFetch.mockImplementation(() => json({ error: "error" }, status));

async function renderScreen() {
  const view = render(<FleetRebalancingDashboard />);
  await waitFor(() => {
    for (const id of [...KPIS, ...PANELS])
      expect(
        screen.getByTestId(id).getAttribute("data-panel-state"),
        id,
      ).not.toBe("loading");
  });
  return view;
}

const text = (id: string) => screen.getByTestId(id).textContent ?? "";

beforeEach(() => {
  mockFetch.mockReset();
  mapMock.reset();
  delete (window as unknown as { runtimeConfig?: unknown }).runtimeConfig;
});

// ── Unavailability tests ───────────────────────────────────────────────────────

describe("Rebalancing screen: missing data reads Unavailable, never 0", () => {
  it.each([
    ["all routes fail (500)", () => answerError(), SOURCE_FAILED_REASON],
    ["all requests throw", () => mockFetch.mockRejectedValue(new Error("network")), SOURCE_FAILED_REASON],
    [
      "utilization body has wrong shape",
      () => mockFetch.mockImplementation((url) => {
        const p = routeOf(url);
        if (p === UTILIZATION_PATH) return json({ fleetId: 42 }); // wrong shape
        if (p === GAPS_PATH) return json(GAPS_BODY);
        if (p === LOCATIONS_PATH) return json(LOCS_BODY);
        return json({ error: "unexpected" }, 500);
      }),
      UNEXPECTED_SHAPE_REASON,
    ],
  ])(
    "%s: route failure or wrong shape → neither layout with the reason, never a zero",
    async (_label, arrange, reason) => {
      // G9-D7: when /utilization returns no fleetKind (500, network error, wrong shape),
      // the page shows the tab-less neither layout with the reason — never the rental layout.
      arrange();
      render(<FleetRebalancingDashboard />);
      await waitFor(() =>
        expect(screen.getByTestId("rebalance-neither-note").textContent).toContain(reason)
      );
      // Never a number: the page says why, not a made-up 0.
      const ZERO = /(^|[^\d.,])0(\.0+)?(?![\d.,])/;
      expect(screen.getByTestId("rebalance-neither-note").textContent).not.toMatch(ZERO);
      // No rental tabs in the neither layout.
      expect(screen.queryByRole("tab", { name: "Demand Forecast" })).toBeNull();
    },
  );

  it("when all routes fail, the neither layout shows SOURCE_FAILED_REASON", async () => {
    // G9-D7: rental layout only on explicit fleetKind=rental. A 500 has no fleetKind.
    answerError();
    render(<FleetRebalancingDashboard />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-neither-note").textContent).toContain(SOURCE_FAILED_REASON)
    );
    expect(screen.queryByRole("tab", { name: "Demand Forecast" })).toBeNull();
  });

  it("reads exactly three routes, one each", async () => {
    answerAll();
    await renderScreen();
    const urls = mockFetch.mock.calls.map((c) => routeOf(c[0]));
    // Four routes: utilization, gaps, locations (main data), and actions (activity feed).
    expect(urls.filter((u) => u === UTILIZATION_PATH)).toHaveLength(1);
    expect(urls.filter((u) => u === GAPS_PATH)).toHaveLength(1);
    expect(urls.filter((u) => u === LOCATIONS_PATH)).toHaveLength(1);
    // Actions: fetched for the activity feed; answerAll returns 500 so it fails gracefully.
    const ACTIONS_PATH = "/api/v1/fleet-intelligence/actions";
    expect(urls.filter((u) => u === ACTIONS_PATH)).toHaveLength(1);
  });

  it("with data, shows the numbers, a real zero included", async () => {
    answerAll();
    await renderScreen();
    for (const id of [...KPIS, ...PANELS])
      expect(screen.getByTestId(id).getAttribute("data-panel-state"), id).toBe("data");
    // Utilization KPI
    expect(text("rebalance-kpi-utilization-value")).toBe("75%");
    expect(text("rebalance-kpi-utilization")).toContain("Below target (80%)");
    // Vehicles from locations (8 + 4 = 12)
    expect(text("rebalance-kpi-total-value")).toBe("12");
    expect(text("rebalance-kpi-total")).toContain("Across 2 locations");
    // On rent / idle yesterday
    expect(text("rebalance-kpi-active-value")).toBe("9");
    expect(text("rebalance-kpi-idle-value")).toBe("3");
    // Surplus / deficit from gaps
    expect(text("rebalance-kpi-surplus-value")).toBe("1");
    expect(text("rebalance-kpi-deficit-value")).toBe("0"); // real zero still shows
    // Location table
    const table = screen.getByTestId("rebalance-panel-locations");
    expect(table.textContent).toContain("Denver");
    expect(table.textContent).toContain("62.5%");
  });

  it("CATCHES-M5: rebalance-kpi-active heading is 'On rent yesterday', not 'Active'", async () => {
    // Mutant M5 changes the KPI label from "On rent yesterday" to "Active".
    // The label span AND the support line both say "On rent yesterday" in the current code;
    // M5 changes only the label, leaving 1 occurrence. Asserting length=2 catches it.
    answerAll();
    await renderScreen();
    const kpiEl = screen.getByTestId("rebalance-kpi-active");
    expect(within(kpiEl).getAllByText("On rent yesterday")).toHaveLength(2);
  });

  it("a utilization pct of null is unavailable on the utilization card only", async () => {
    const noUtilBody = {
      ...UTIL_BODY,
      summary: { ...UTIL_BODY.summary, utilizationPct: null },
    };
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json(noUtilBody);
      if (p === GAPS_PATH) return json(GAPS_BODY);
      if (p === LOCATIONS_PATH) return json(LOCS_BODY);
      return json({ error: "unexpected" }, 500);
    });
    await renderScreen();
    const card = screen.getByTestId("rebalance-kpi-utilization");
    expect(card.getAttribute("data-panel-state")).toBe("unavailable");
    expect(text("rebalance-kpi-utilization")).toContain(UNEXPECTED_SHAPE_REASON);
    expect(text("rebalance-kpi-utilization")).not.toMatch(/0%|Critical/);
    // Other cards still show their data
    expect(text("rebalance-kpi-surplus-value")).toBe("1");
  });

  it("a real 0% from real rows still shows, and is flagged", async () => {
    const zeroUtil = {
      ...UTIL_BODY,
      summary: { ...UTIL_BODY.summary, utilizationPct: 0 },
    };
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json(zeroUtil);
      if (p === GAPS_PATH) return json(GAPS_BODY);
      if (p === LOCATIONS_PATH) return json(LOCS_BODY);
      return json({ error: "unexpected" }, 500);
    });
    await renderScreen();
    expect(text("rebalance-kpi-utilization-value")).toBe("0%");
    expect(text("rebalance-kpi-utilization")).toContain("Critical — below 70%");
    expect(text("rebalance-kpi-active-value")).toBe("9");
  });

  it("a figure the summary doesn't carry is unavailable on its own card only", async () => {
    const missingFigure = {
      ...UTIL_BODY,
      summary: { ...UTIL_BODY.summary, vehiclesIdleLastDay: null },
    };
    const missingGapsFigure = {
      ...GAPS_BODY,
      summary: { ...GAPS_BODY.summary, deficitLocations: "0" }, // wrong type
    };
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json(missingFigure);
      if (p === GAPS_PATH) return json(missingGapsFigure);
      if (p === LOCATIONS_PATH) return json(LOCS_BODY);
      return json({ error: "unexpected" }, 500);
    });
    await renderScreen();
    expect(screen.getByTestId("rebalance-kpi-idle").getAttribute("data-panel-state")).toBe("unavailable");
    expect(text("rebalance-kpi-idle")).toContain(UNEXPECTED_SHAPE_REASON);
    expect(text("rebalance-kpi-idle")).not.toMatch(ZERO);
    expect(screen.getByTestId("rebalance-kpi-deficit").getAttribute("data-panel-state")).toBe("unavailable");
    expect(text("rebalance-kpi-deficit")).not.toMatch(ZERO);
    // Other cards are unaffected
    expect(text("rebalance-kpi-active-value")).toBe("9");
    expect(text("rebalance-kpi-surplus-value")).toBe("1");
  });

  it("says nothing about data as of when the source is unavailable", async () => {
    // G9-D7: route failure (no fleetKind) → neither layout; snapshot-note never rendered.
    answerError();
    render(<FleetRebalancingDashboard />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-neither-note").textContent).toContain(SOURCE_FAILED_REASON)
    );
    expect(screen.queryByTestId("rebalance-snapshot-note")).toBeNull();
    expect(screen.getByTestId("rebalance-neither-note").textContent).not.toMatch(/Data as of/);
  });

  it("W-c2-1: rental fleet first frame never shows UNEXPECTED_SHAPE_REASON", async () => {
    // Before the loading branch fix, a fleet selected + utilRead.state==="loading" fell through
    // to the neither branch and rendered UNEXPECTED_SHAPE_REASON immediately.
    let resolveUtil!: (r: Response) => void;
    const utilPending = new Promise<Response>((res) => { resolveUtil = res; });
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return utilPending;
      if (p === GAPS_PATH) return json(GAPS_BODY);
      if (p === LOCATIONS_PATH) return json(LOCS_BODY);
      return json({ error: "unexpected" }, 500);
    });
    render(<FleetRebalancingDashboard />);
    // Loading frame: no reason text, no neither note; a loading indicator is visible (S-c3-1).
    expect(document.body.textContent).not.toContain(UNEXPECTED_SHAPE_REASON);
    expect(screen.queryByTestId("rebalance-neither-note")).toBeNull();
    // S-c3-1: the loading frame shows a status-loading icon, not a blank page.
    expect(document.querySelector('[class*="status-loading"]')).not.toBeNull();
    // Resolve with a valid rental body → rental layout appears
    await act(async () => {
      resolveUtil(await json(UTIL_BODY));
    });
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-kpi-utilization").getAttribute("data-panel-state")).not.toBe("loading")
    );
    expect(screen.queryByTestId("rebalance-neither-note")).toBeNull();
  });
});

/** A utilization body for a depot fleet: basis:"trips", fleetKind:"depot", real figures. */
const DEPOT_UTIL_BODY = {
  fleetId: "demo-lastmile-delivery",
  fleetKind: "depot" as const, // G9-D7: always present on 200 answers
  basis: "trips",
  dimension: "location",
  days: 7,
  dataAsOf: "2026-10-01",
  computedAt: "2026-10-02T06:40:00Z",
  cacheAgeHours: 2,
  summary: {
    utilizationPct: 62.4,
    onRentHours: 420,
    availableHours: 672,
    vehiclesOnRentLastDay: 14,
    vehiclesIdleLastDay: 0,
    lastDay: "2026-10-01",
  },
  rows: [
    {
      locationId: "depot-north",
      locationName: "North Depot",
      metro: "Chicago",
      district: "North",
      locationType: "depot",
      vehicles: 10,
      onRentHours: 200,
      availableHours: 320,
      utilizationPct: 62.5,
    },
  ],
};

/** Fleet IDs for depot fleet mock */
const DEPOT_FLEET_ID = "demo-lastmile-delivery";

async function setDepotFleetId() {
  vi.mocked(useFleetFilter).mockReturnValue({
    selectedFleetId: DEPOT_FLEET_ID,
    setSelectedFleetId: () => {},
    pickerLockReason: null,
    setPickerLockReason: () => {},
    fleetList: { status: "loading" },
    setFleetList: () => {},
  });
}

async function renderDepotScreen() {
  mockFetch.mockImplementation((url) => {
    const p = routeOf(url);
    if (p === UTILIZATION_PATH) return json(DEPOT_UTIL_BODY);
    if (p === LOCATIONS_PATH) return json({ ...LOCS_BODY, fleetId: DEPOT_FLEET_ID });
    return json({ error: "unexpected" }, 500);
  });
  const view = render(<FleetRebalancingDashboard />);
  await waitFor(() => {
    // Depot view: wait for the 3 applicable KPIs and the locations panel.
    expect(
      screen.getByTestId("rebalance-kpi-utilization").getAttribute("data-panel-state"),
    ).not.toBe("loading");
    expect(
      screen.getByTestId("rebalance-kpi-total").getAttribute("data-panel-state"),
    ).not.toBe("loading");
    expect(
      screen.getByTestId("rebalance-kpi-active").getAttribute("data-panel-state"),
    ).not.toBe("loading");
    expect(
      screen.getByTestId("rebalance-panel-locations").getAttribute("data-panel-state"),
    ).not.toBe("loading");
  });
  return view;
}

describe("Rebalancing: depot fleet (basis === 'trips')", () => {
  beforeEach(() => {
    vi.mocked(useFleetFilter).mockReturnValue({
      selectedFleetId: DEPOT_FLEET_ID,
      setSelectedFleetId: () => {},
      pickerLockReason: null,
      setPickerLockReason: () => {},
      fleetList: { status: "loading" },
      setFleetList: () => {},
    });
  });

  it("CATCHES-basis-ignored-mutant: depot fleet shows actual utilization figure, not unavailable", async () => {
    // Mutation: if basis check is ignored, the depot view would not render and the
    // rental view would show with an unavailable utilization card.
    await renderDepotScreen();
    const utilKpi = screen.getByTestId("rebalance-kpi-utilization");
    expect(utilKpi.getAttribute("data-panel-state")).toBe("data");
    expect(text("rebalance-kpi-utilization")).toContain("62.4%");
    expect(text("rebalance-kpi-utilization")).not.toMatch(ZERO);
    expect(text("rebalance-kpi-utilization")).not.toContain("Unavailable");
  });

  it("depot fleet: 'In use yesterday' (not 'On rent yesterday') label for the count KPI", async () => {
    // G9-D5: rental keeps 'On rent yesterday'; depot uses 'In use yesterday'.
    // CATCHES-label-mutant: a mutant that uses 'On rent yesterday' for depot would fail.
    await renderDepotScreen();
    const activeKpi = screen.getByTestId("rebalance-kpi-active");
    expect(activeKpi.getAttribute("data-panel-state")).toBe("data");
    expect(text("rebalance-kpi-active")).toContain("14"); // vehiclesOnRentLastDay
    expect(text("rebalance-kpi-active")).toContain("In use yesterday");
    // The rental label must not appear for depot.
    expect(text("rebalance-kpi-active")).not.toContain("On rent yesterday");
  });

  it("depot fleet: shows Depot Locations panel with utilization column; no forecast/move tabs", async () => {
    await renderDepotScreen();
    expect(screen.getByText("Depot Locations")).toBeInTheDocument();
    // No rental-specific tabs
    expect(screen.queryByRole("tab", { name: "Demand Forecast" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Rebalance Actions" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Rebalance History" })).toBeNull();
    // The depot message appears where tabs would be
    expect(screen.getByTestId("rebalance-depot-forecast-note").textContent).toContain(
      DEPOT_UNAVAILABLE_MESSAGE,
    );
  });

  it("CATCHES-gaps-request-mutant: depot fleet never requests /gaps (G9-D5)", async () => {
    // Mutation: if the depot path still fetches /gaps, the fleet makes a request it should not.
    await renderDepotScreen();
    const urls = mockFetch.mock.calls.map((c) => routeOf(c[0]));
    // Utilization and locations are requested; gaps must not be.
    expect(urls.filter((u) => u === UTILIZATION_PATH)).toHaveLength(1);
    expect(urls.filter((u) => u === LOCATIONS_PATH)).toHaveLength(1);
    expect(urls.filter((u) => u === GAPS_PATH), "depot fleet must not request /gaps").toHaveLength(0);
  });
});

// ── Heatmap ────────────────────────────────────────────────────────────────────

describe("Rebalancing heatmap with the map available", () => {
  it("places a marker for each location with coordinates, with a popup built from text", async () => {
    (window as unknown as { runtimeConfig: unknown }).runtimeConfig = {
      awsRegion: "us-west-2",
      awsCredentials: { identityPoolId: "us-west-2:pool" },
    };
    // Locations: three with lat/lng (placed), one without (unplaced)
    const locsWithCoords = {
      fleetId: FLEET_ID,
      rebalancing: true,
      locations: [
        {
          locationId: "chicago",
          name: "Chicago",
          metro: "Chicago",
          district: "Midwest",
          locationType: "hub",
          latitude: 41.88,
          longitude: -87.63,
          parkingSpaces: 10,
          assignedVehicles: 8,
          createdAt: "2026-01-01",
        },
        {
          locationId: "new_york",
          name: "New York",
          metro: "New York",
          district: "Northeast",
          locationType: "hub",
          latitude: 40.71,
          longitude: -74.01,
          parkingSpaces: 10,
          assignedVehicles: 8,
          createdAt: "2026-01-01",
        },
        {
          locationId: "Las Vegas",
          name: "Las Vegas",
          metro: "Las Vegas",
          district: "Southwest",
          locationType: "hub",
          latitude: 36.17,
          longitude: -115.14,
          parkingSpaces: 10,
          assignedVehicles: 4,
          createdAt: "2026-01-01",
        },
        {
          locationId: "atlantis",
          name: "Atlantis",
          metro: null,
          district: null,
          locationType: null,
          latitude: null,
          longitude: null,
          parkingSpaces: null,
          assignedVehicles: 4,
          createdAt: "2026-01-01",
        },
      ],
      cachedAt: null,
    };
    const utilWithCoords = {
      ...UTIL_BODY,
      rows: [
        { ...UTIL_BODY.rows[0], locationId: "chicago", utilizationPct: 62.5 },
        { ...UTIL_BODY.rows[1], locationId: "new_york", utilizationPct: 91 },
        { ...UTIL_BODY.rows[0], locationId: "Las Vegas", utilizationPct: 100 },
        { ...UTIL_BODY.rows[1], locationId: "atlantis", utilizationPct: 50 },
      ],
    };
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json(utilWithCoords);
      if (p === GAPS_PATH) return json(GAPS_BODY);
      if (p === LOCATIONS_PATH) return json(locsWithCoords);
      return json({ error: "unexpected" }, 500);
    });
    await renderScreen();
    await waitFor(() => expect(mapMock.loaded()).toBe(true), { timeout: 3000 });
    act(() => mapMock.fireLoad());
    // Markers placed at lat/lng from the locations route
    expect(mapMock.markers.map((m) => m.lngLat)).toEqual([
      [-87.63, 41.88],
      [-74.01, 40.71],
      [-115.14, 36.17],
    ]);
    // Labels show utilization %
    expect(mapMock.markers.map((m) => m.label)).toEqual(["62.5%", "91%", "100%"]);
    // Popups contain the location id (text, not markup)
    for (const [i, id] of ["chicago", "new_york", "Las Vegas"].entries()) {
      expect(mapMock.markers[i].popup?.dom?.textContent, id).toContain(id);
    }
    // Unplaced note names atlantis
    expect(text("rebalance-map-unplaced")).toBe("Not on the map, no known position: atlantis.");
    expect(text("rebalance-panel-heatmap")).toContain("Select a marker for details.");
  });

  it("a map that fails to load says so without the error's own text", async () => {
    (window as unknown as { runtimeConfig: unknown }).runtimeConfig = {
      awsRegion: "us-west-2",
      awsCredentials: { identityPoolId: "us-west-2:pool" },
    };
    vi.mocked(withIdentityPoolId).mockRejectedValueOnce(
      new Error("AccessDenied: arn:aws:iam::123456789012:role/internal"),
    );
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    answerAll();
    await renderScreen();
    await waitFor(() =>
      expect(text("rebalance-panel-heatmap")).toContain(`Map unavailable: ${MAP_LOAD_FAILED}`),
    );
    expect(text("rebalance-panel-heatmap")).not.toMatch(/AccessDenied|arn:aws/);
    errors.mockRestore();
  });

  it("offers no marker details when no location has coordinates, or the map can't load", async () => {
    // All unplaced: no markers.
    (window as unknown as { runtimeConfig: unknown }).runtimeConfig = {
      awsRegion: "us-west-2",
      awsCredentials: { identityPoolId: "us-west-2:pool" },
    };
    const noCoords = {
      ...LOCS_BODY,
      locations: LOCS_BODY.locations.map((l) => ({ ...l, latitude: null, longitude: null })),
    };
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json(UTIL_BODY);
      if (p === GAPS_PATH) return json(GAPS_BODY);
      if (p === LOCATIONS_PATH) return json(noCoords);
      return json({ error: "unexpected" }, 500);
    });
    const first = await renderScreen();
    await waitFor(() => expect(mapMock.loaded()).toBe(true), { timeout: 3000 });
    expect(text("rebalance-panel-heatmap")).not.toContain("Map unavailable");
    expect(text("rebalance-panel-heatmap")).not.toContain("Select a marker");
    first.unmount();

    // No runtimeConfig: the map can't load.
    delete (window as unknown as { runtimeConfig?: unknown }).runtimeConfig;
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json(UTIL_BODY);
      if (p === GAPS_PATH) return json(GAPS_BODY);
      if (p === LOCATIONS_PATH) return json(LOCS_BODY);
      return json({ error: "unexpected" }, 500);
    });
    await renderScreen();
    await waitFor(() =>
      expect(text("rebalance-panel-heatmap")).toContain("Map unavailable"),
    );
    expect(text("rebalance-panel-heatmap")).not.toContain("Select a marker");
  });

  it("doesn't mention unplaced locations when every location has coordinates", async () => {
    answerAll();
    await renderScreen();
    expect(screen.queryByTestId("rebalance-map-unplaced")).toBeNull();
  });
});

// ── Tabs with no source ────────────────────────────────────────────────────────

describe("Rebalancing tabs with no source", () => {
  it(
    "Agent Activity with no entries shows empty feed state, no count, no zero and no button",
    async () => {
      const ACTIONS_PATH = "/api/v1/fleet-intelligence/actions";
      // queueState:"empty" + one non-rebalancing health event; the tab's feature filter must exclude it.
      mockFetch.mockImplementation((url) => {
        const p = routeOf(url);
        if (p === UTILIZATION_PATH) return json(UTIL_BODY);
        if (p === GAPS_PATH) return json(GAPS_BODY);
        if (p === LOCATIONS_PATH) return json(LOCS_BODY);
        if (p === ACTIONS_PATH)
          return json({
            queueState: "empty",
            asOf: "2026-10-07T06:00:00Z",
            checkedAt: "2026-10-07T06:00:00Z",
            fleetsChecked: 1,
            items: [],
            summary: { total: 0, awaitingDecision: 0, informational: 0, byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: 0 },
            activity: [
              { type: "recommended", at: "2026-10-07T06:00:00Z", findingId: "AVX-FIND-HEALTH-001",
                feature: "health", agentId: "agent-fi-health", agentVersion: "0.1.0", headline: "Battery health nominal" },
            ],
            activityTotal: 1,
            neverRan: [],
            agents: [],
          });
        return json({ error: "unexpected" }, 500);
      });
      await renderScreen();
      fireEvent.click(screen.getByRole("tab", { name: "Agent Activity" }));
      await waitFor(() =>
        expect(
          screen.getByTestId("rebalance-panel-agent-activity").getAttribute("data-panel-state"),
        ).toBe("data"),
      );
      const panel = screen.getByTestId("rebalance-panel-agent-activity");
      // Empty-feed reason shown; non-rebalancing health event must not appear
      expect(panel.textContent).toContain("No agent activity yet.");
      expect(panel.textContent).not.toContain("Battery health nominal");
      expect(panel.textContent).not.toMatch(ZERO);
      expect(panel.querySelectorAll("button")).toHaveLength(0);
    },
  );

  it(
    "c-W7: Agent Activity tab shows rebalancing activity entries from GET /actions",
    async () => {
      const ACTIONS_PATH = "/api/v1/fleet-intelligence/actions";
      const activityBody = {
        queueState: "data",
        asOf: "2026-10-07T06:00:00Z",
        checkedAt: "2026-10-07T06:00:00Z",
        fleetsChecked: 1,
        items: [],
        summary: {
          total: 0, awaitingDecision: 0, informational: 0,
          byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: 0,
        },
        activity: [
          {
            type: "recommended",
            at: "2026-10-07T06:00:00Z",
            findingId: "AVX-FIND-REBAL-001",
            feature: "rebalancing",
            agentId: "agent-fi-rebalancing",
            agentVersion: "0.1.0",
            headline: "Move 3 vehicles from loc-den to loc-dal",
          },
        ],
        activityTotal: 1,
        neverRan: [],
        agents: [{ agentId: "agent-fi-rebalancing", label: "Rebalancing Agent", state: "ran", lastRanAt: "2026-10-07T06:00:00Z", stale: false }],
      };
      mockFetch.mockImplementation((url) => {
        const p = routeOf(url);
        if (p === UTILIZATION_PATH) return json(UTIL_BODY);
        if (p === GAPS_PATH) return json(GAPS_BODY);
        if (p === LOCATIONS_PATH) return json(LOCS_BODY);
        if (p === ACTIONS_PATH) return json(activityBody);
        return json({ error: "unexpected" }, 500);
      });
      await renderScreen();
      fireEvent.click(screen.getByRole("tab", { name: "Agent Activity" }));
      // The feed entry's message should appear (not the NOT_CONNECTED placeholder).
      expect(
        await screen.findByText("Move 3 vehicles from loc-den to loc-dal"),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(NOT_CONNECTED_REASON),
      ).toBeNull();
    },
  );

  it(
    "Vehicle Availability with no fleet selected shows unavailable, no button, no zero",
    () => {
      // VehicleAvailability now fetches /utilization?dimension=vehicle.
      // With no fleetId prop it shows "Unavailable" with a "Select a fleet" message.
      const { container } = render(<VehicleAvailability />);
      expect(screen.getByTestId("rebalance-panel-availability")).toBeInTheDocument();
      expect(text("rebalance-panel-availability")).toContain("Unavailable");
      expect(text("rebalance-panel-availability")).not.toMatch(ZERO);
      expect(container.querySelectorAll("button")).toHaveLength(0);
    },
  );

  it("the screen's tabs show those panels", async () => {
    answerAll();
    await renderScreen();
    // Rebalance Actions tab: authFetch returns UTIL_BODY for the actions route → parse error → queue-error
    fireEvent.click(screen.getByRole("tab", { name: "Rebalance Actions" }));
    expect(await screen.findByTestId("queue-error")).toBeInTheDocument();
    expect(screen.queryByTestId("queue-empty")).toBeNull();

    // Vehicle Availability: now fetches /utilization?dimension=vehicle.
    // answerAll() returns UTIL_BODY (location rows, no idleLastDay) → "No idle vehicles."
    fireEvent.click(screen.getByRole("tab", { name: "Vehicle Availability" }));
    expect(await screen.findByTestId("rebalance-panel-availability")).toBeInTheDocument();
    // Either shows data or "No idle vehicles." — either way, NOT_CONNECTED_REASON is gone.
    expect(text("rebalance-panel-availability")).not.toContain(NOT_CONNECTED_REASON);

    // Agent Activity: answerAll() returns 500 for /actions, so the feed's source failed. Architect fix
    // (stage E group7-notes, review c-W7 follow-up): a failed read is Unavailable with its reason,
    // never the empty state "No agent activity yet.", which would say the agent did nothing.
    fireEvent.click(screen.getByRole("tab", { name: "Agent Activity" }));
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-agent-activity").getAttribute("data-panel-state")).toBe("unavailable"),
    );
    expect(text("rebalance-panel-agent-activity")).toContain(ACTIVITY_UNAVAILABLE_REASON);
    expect(text("rebalance-panel-agent-activity")).not.toContain("No agent activity yet.");
    expect(text("rebalance-panel-agent-activity")).not.toContain(NOT_CONNECTED_REASON);
  });

  // ── W1 tests ──────────────────────────────────────────────────────────────────

  it("w1-a: fetchQueue is called with feature=rebalancing query param", async () => {
    const ACTIONS_PATH = "/api/v1/fleet-intelligence/actions";
    answerAll();
    await renderScreen();
    await waitFor(() =>
      expect(mockFetch.mock.calls.some((c) => routeOf(c[0]) === ACTIONS_PATH)).toBe(true),
    );
    const actCalls = mockFetch.mock.calls.filter((c) => routeOf(c[0]) === ACTIONS_PATH);
    expect(actCalls).toHaveLength(1);
    const url = new URL(String(actCalls[0][0]));
    expect(url.searchParams.get("feature")).toBe("rebalancing");
  });

  it.each([
    ["empty", "empty" as const],
    ["agent_never_ran", "agent_never_ran" as const],
  ])(
    "w1-b: queueState %s is shown as data, not unavailable",
    async (_label, queueState) => {
      const ACTIONS_PATH = "/api/v1/fleet-intelligence/actions";
      const emptyBody = {
        queueState,
        asOf: "2026-10-07T06:00:00Z",
        checkedAt: "2026-10-07T06:00:00Z",
        fleetsChecked: 1,
        items: [],
        summary: { total: 0, awaitingDecision: 0, informational: 0, byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: 0 },
        activity: [],
        activityTotal: 0,
        neverRan: [],
        agents: [],
      };
      mockFetch.mockImplementation((url) => {
        const p = routeOf(url);
        if (p === UTILIZATION_PATH) return json(UTIL_BODY);
        if (p === GAPS_PATH) return json(GAPS_BODY);
        if (p === LOCATIONS_PATH) return json(LOCS_BODY);
        if (p === ACTIONS_PATH) return json(emptyBody);
        return json({ error: "unexpected" }, 500);
      });
      await renderScreen();
      fireEvent.click(screen.getByRole("tab", { name: "Agent Activity" }));
      await waitFor(() =>
        expect(
          screen.getByTestId("rebalance-panel-agent-activity").getAttribute("data-panel-state"),
        ).not.toBe("loading"),
      );
      expect(
        screen.getByTestId("rebalance-panel-agent-activity").getAttribute("data-panel-state"),
      ).toBe("data");
      expect(text("rebalance-panel-agent-activity")).not.toContain(ACTIVITY_UNAVAILABLE_REASON);
    },
  );

  it("w1-c: with no fleet selected the Activity tab shows NO_FLEET, not empty feed", async () => {
    vi.mocked(useFleetFilter).mockReturnValue({
      selectedFleetId: "__all__",
      setSelectedFleetId: () => {},
      pickerLockReason: null,
      setPickerLockReason: () => {},
      fleetList: { status: "loading" },
      setFleetList: () => {},
    });
    render(<FleetRebalancingDashboard />);
    fireEvent.click(screen.getByRole("tab", { name: "Agent Activity" }));
    await waitFor(() =>
      expect(
        screen.getByTestId("rebalance-panel-agent-activity").getAttribute("data-panel-state"),
      ).not.toBe("loading"),
    );
    expect(
      screen.getByTestId("rebalance-panel-agent-activity").getAttribute("data-panel-state"),
    ).toBe("unavailable");
    expect(text("rebalance-panel-agent-activity")).toContain("Select a fleet");
    expect(text("rebalance-panel-agent-activity")).not.toContain("No agent activity yet.");
    vi.mocked(useFleetFilter).mockReturnValue({
      selectedFleetId: FLEET_ID,
      setSelectedFleetId: () => {},
      pickerLockReason: null,
      setPickerLockReason: () => {},
      fleetList: { status: "loading" },
      setFleetList: () => {},
    });
  });

  // ── W2 test ───────────────────────────────────────────────────────────────────

  it("w2: decided and status events render their sentence and a formatted time", async () => {
    const ACTIONS_PATH = "/api/v1/fleet-intelligence/actions";
    const DECIDED_AT = "2026-10-07T12:30:00Z";
    const activityBody = {
      queueState: "data",
      asOf: DECIDED_AT,
      checkedAt: DECIDED_AT,
      fleetsChecked: 1,
      items: [],
      summary: {
        total: 0, awaitingDecision: 0, informational: 0,
        byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: 0,
      },
      activity: [
        {
          type: "decided",
          at: DECIDED_AT,
          findingId: "AVX-FIND-W2-001",
          feature: "rebalancing",
          actionId: "ACT-W2-001",
          decision: "approved",
          decidedByKind: "operator",
        },
        {
          type: "status",
          at: "2026-10-07T12:45:00Z",
          findingId: "AVX-FIND-W2-001",
          feature: "rebalancing",
          actionId: "ACT-W2-002",
          toStatus: "executed",
        },
      ],
      activityTotal: 2,
      neverRan: [],
      agents: [{ agentId: "agent-fi-rebalancing", label: "Rebalancing Agent", state: "ran", lastRanAt: DECIDED_AT, stale: false }],
    };
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json(UTIL_BODY);
      if (p === GAPS_PATH) return json(GAPS_BODY);
      if (p === LOCATIONS_PATH) return json(LOCS_BODY);
      if (p === ACTIONS_PATH) return json(activityBody);
      return json({ error: "unexpected" }, 500);
    });
    await renderScreen();
    fireEvent.click(screen.getByRole("tab", { name: "Agent Activity" }));
    // decided event renders its DECISION_WORDS sentence, not a blank headline.
    expect(await screen.findByText("Approved")).toBeInTheDocument();
    // status event renders its STATUS_WORDS sentence, not a blank headline.
    expect(await screen.findByText("Carried out")).toBeInTheDocument();
    // time is formatted, not the raw ISO string.
    expect(text("rebalance-panel-agent-activity")).not.toContain(DECIDED_AT);
  });

  it("w2-ids: one action's decided and status events each render under their own key", async () => {
    // Real shape (fi_action_queue._activity): an action's decided event and every
    // audit-trail status event carry the SAME actionId. The cycle 2 W2 test gave its two
    // events different actionIds, so it could not see duplicate React keys (fx2-cW2-id).
    const ACTIONS_PATH = "/api/v1/fleet-intelligence/actions";
    const ACTION = "AVX-ACT-3f6c2a10-5b7e-4d21-9c0a-1e2f3a4b5c6d";
    const FINDING = "AVX-FIND-W2-IDS-001";
    const activityBody = {
      queueState: "data",
      asOf: "2026-10-07T13:00:00Z",
      checkedAt: "2026-10-07T13:00:00Z",
      fleetsChecked: 1,
      items: [],
      summary: {
        total: 0, awaitingDecision: 0, informational: 0,
        byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: 0,
      },
      activity: [
        { type: "status", at: "2026-10-07T12:50:00Z", findingId: FINDING, feature: "rebalancing",
          actionId: ACTION, fromStatus: "in_progress", toStatus: "executed", failureKind: null,
          failureReason: null, errorStatus: null, guardrail: null },
        { type: "status", at: "2026-10-07T12:45:00Z", findingId: FINDING, feature: "rebalancing",
          actionId: ACTION, fromStatus: "pending_execution", toStatus: "in_progress", failureKind: null,
          failureReason: null, errorStatus: null, guardrail: null },
        { type: "decided", at: "2026-10-07T12:30:00Z", findingId: FINDING, feature: "rebalancing",
          actionId: ACTION, decision: "approved", decidedByKind: "operator" },
      ],
      activityTotal: 3,
      neverRan: [],
      agents: [{ agentId: "agent-fi-rebalancing", label: "Rebalancing Agent", state: "ran", lastRanAt: "2026-10-07T12:00:00Z", stale: false }],
    };
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json(UTIL_BODY);
      if (p === GAPS_PATH) return json(GAPS_BODY);
      if (p === LOCATIONS_PATH) return json(LOCS_BODY);
      if (p === ACTIONS_PATH) return json(activityBody);
      return json({ error: "unexpected" }, 500);
    });
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      await renderScreen();
      fireEvent.click(screen.getByRole("tab", { name: "Agent Activity" }));
      expect(await screen.findByText("Approved")).toBeInTheDocument();
      const panel = screen.getByTestId("rebalance-panel-agent-activity");
      expect(panel.querySelectorAll("li")).toHaveLength(3);
      const keyWarnings = errors.mock.calls
        .map((c) => c.map(String).join(" "))
        .filter((m) => /same key/i.test(m));
      expect(keyWarnings, "each activity entry must have a unique React key").toEqual([]);
    } finally {
      errors.mockRestore();
    }
  });

  it("w2-rows: each Agent Activity entry shows its agent, its sentence and a formatted time (cycle 3 fe-W1)", async () => {
    // Agent names and times were unpinned: agent "" and time "—" both passed (fe3-agent-blank,
    // fe3-time-dash). Expected strings are literals, not the module's own formatter.
    const ACTIONS_PATH = "/api/v1/fleet-intelligence/actions";
    const ACTION = "AVX-ACT-7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d";
    const FINDING = "AVX-FIND-W2-ROWS-001";
    const activityBody = {
      queueState: "data",
      asOf: "2026-10-07T13:00:00Z",
      checkedAt: "2026-10-07T13:00:00Z",
      fleetsChecked: 1,
      items: [],
      summary: {
        total: 0, awaitingDecision: 0, informational: 0,
        byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: 0,
      },
      activity: [
        { type: "status", at: "2026-10-07T12:50:00Z", findingId: FINDING, feature: "rebalancing",
          actionId: ACTION, fromStatus: "in_progress", toStatus: "executed", failureKind: null,
          failureReason: null, errorStatus: null, guardrail: null },
        { type: "status", at: "2026-10-07T12:45:00Z", findingId: FINDING, feature: "rebalancing",
          actionId: ACTION, fromStatus: "pending_execution", toStatus: "in_progress", failureKind: null,
          failureReason: null, errorStatus: null, guardrail: null },
        { type: "decided", at: "2026-10-07T12:30:00Z", findingId: FINDING, feature: "rebalancing",
          actionId: ACTION, decision: "approved", decidedByKind: "operator" },
        { type: "recommended", at: "2026-10-07T12:00:00Z", findingId: FINDING, feature: "rebalancing",
          agentId: "agent-fi-rebalancing", agentVersion: "1.0.0",
          headline: "Move 2 vehicles from O'Hare to Downtown" },
      ],
      activityTotal: 4,
      neverRan: [],
      agents: [{ agentId: "agent-fi-rebalancing", label: "Rebalancing Agent", state: "ran", lastRanAt: "2026-10-07T12:00:00Z", stale: false }],
    };
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json(UTIL_BODY);
      if (p === GAPS_PATH) return json(GAPS_BODY);
      if (p === LOCATIONS_PATH) return json(LOCS_BODY);
      if (p === ACTIONS_PATH) return json(activityBody);
      return json({ error: "unexpected" }, 500);
    });
    await renderScreen();
    fireEvent.click(screen.getByRole("tab", { name: "Agent Activity" }));
    expect(await screen.findByText("Approved")).toBeInTheDocument();
    const rows = Array.from(screen.getByTestId("rebalance-panel-agent-activity").querySelectorAll("li"));
    expect(rows).toHaveLength(4);
    const expected = [
      "AVX: Carried out",
      "AVX: In progress",
      "Fleet operator: Approved",
      "Rebalancing Agent: Move 2 vehicles from O'Hare to Downtown",
    ];
    rows.forEach((li, i) => {
      const time = (li.children[0]?.textContent ?? "").trim();
      expect(time, `row ${i} time`).toMatch(/^Oct 7, (2026, )?\d{1,2}:\d{2}\s?(AM|PM)$/);
      expect((li.textContent ?? "").replace(/\s+/g, " "), `row ${i} agent and sentence`).toContain(expected[i]);
    });
  });
});

// ── Layout ─────────────────────────────────────────────────────────────────────

describe("Rebalancing layout", () => {
  it("puts the KPI row first, so it overlaps the page header like every other FI page", async () => {
    answerAll();
    const { container } = await renderScreen();
    const page = container.firstElementChild as HTMLElement;
    const firstBlock = page.firstElementChild as HTMLElement;
    expect(within(firstBlock).getByTestId("rebalance-kpi-utilization")).toBeInTheDocument();
    expect(within(firstBlock).queryByTestId("rebalance-snapshot-note")).toBeNull();
    for (const id of KPIS) expect(within(firstBlock).getByTestId(id), id).toBeInTheDocument();
    const note = screen.getByTestId("rebalance-snapshot-note");
    const after = (a: Element, b: Element) =>
      (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
    expect(after(screen.getByTestId("rebalance-kpi-deficit"), note)).toBe(true);
    expect(after(note, screen.getByTestId("rebalance-panel-utilization"))).toBe(true);
  });

  it("c-W8: tablePage resets to 1 when the fleet changes", async () => {
    // Build 21 location + util rows so the table has 2 pages.
    const loc21 = Array.from({ length: 21 }, (_, i) => ({
      locationId: `loc-${i}`,
      name: `Location ${i}`,
      metro: "Metro", district: null, locationType: "hub",
      latitude: 39 + i * 0.1, longitude: -100 + i * 0.1,
      parkingSpaces: 10, assignedVehicles: 4, createdAt: "2026-01-01",
    }));
    const rows21 = loc21.map((l) => ({
      locationId: l.locationId, locationName: l.name, metro: l.metro,
      district: null, locationType: "hub", vehicles: 4,
      onRentHours: 10, availableHours: 16, utilizationPct: 62.5,
    }));
    const locsBody21 = { ...LOCS_BODY, locations: loc21 };
    const utilBody21 = { ...UTIL_BODY, rows: rows21 };

    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json(utilBody21);
      if (p === GAPS_PATH) return json(GAPS_BODY);
      if (p === LOCATIONS_PATH) return json(locsBody21);
      return json({ error: "unexpected" }, 500);
    });
    const { rerender } = render(<FleetRebalancingDashboard />);
    await waitFor(() => screen.getByText("Location 0")); // first row visible on page 1

    // Navigate to page 2 via the Cloudscape Pagination.
    await waitFor(() => {
      const pager = createWrapper(document.body).findPagination();
      expect(pager, "pagination should appear for 21 rows").not.toBeNull();
    });
    const pager = createWrapper(document.body).findPagination()!;
    pager.findPageNumberByIndex(2)!.click();
    await waitFor(() => {
      // Page 2: row 20 visible, row 0 not in table.
      expect(screen.getByText("Location 20")).toBeInTheDocument();
    });
    expect(screen.queryByText("Location 0")).toBeNull();

    // Change the fleet — tablePage must reset to 1.
    vi.mocked(useFleetFilter).mockReturnValue({
      selectedFleetId: "another-fleet",
      setSelectedFleetId: () => {},
      pickerLockReason: null,
      setPickerLockReason: () => {},
      fleetList: { status: "loading" },
      setFleetList: () => {},
    });
    rerender(<FleetRebalancingDashboard />);
    await waitFor(() => {
      expect(screen.getByText("Location 0")).toBeInTheDocument();
    });
    expect(screen.queryByText("Location 20")).toBeNull();
  });
});

// ── Controls and markup ────────────────────────────────────────────────────────

describe("Rebalancing controls and markup", () => {
  it("no Rebalancing component renders a navigation button or link (Load-more buttons excepted)", () => {
    const dir = resolve(__dirname);
    const sources = readdirSync(dir).filter(
      (f) => /\.tsx$/.test(f) && !/\.test\.tsx$/.test(f),
    );
    expect(sources.length).toBeGreaterThanOrEqual(5);
    for (const f of sources) {
      const src = readFileSync(resolve(dir, f), "utf8");
      // Strip load-more Button blocks (the only intentional Buttons in this layer).
      // Each block spans from <Button ... data-testid="*-load-more-btn" to </Button>.
      const stripped = src.replace(
        /<Button[^>]*data-testid="[^"]*-load-more-btn"[\s\S]*?<\/Button>/g,
        "",
      );
      expect(stripped, f).not.toMatch(
        /<(Button\w*|ToggleButton|SegmentedControl|Link)\b|<button\b|<a[\s>]|role=["']button|onClick/,
      );
      expect(stripped, f).not.toMatch(
        /\b(Button\w*|ToggleButton|SegmentedControl|Link)\s+as\s+\w+/,
      );
      expect(stripped, f).not.toMatch(
        /@cloudscape-design\/components\/(button-dropdown|link|toggle-button|segmented-control)["']/,
      );
    }
  });

  it("has no control without a handler", async () => {
    answerAll();
    await renderScreen();
    expect(
      screen.queryByRole("button", {
        name: /Refresh|Approve All|Assign|Move vehicles out|Request vehicles|View details/i,
      }),
    ).toBeNull();
    // Location names are text, not links.
    expect(
      screen.getByTestId("rebalance-panel-locations").querySelectorAll("a"),
    ).toHaveLength(0);
  });

  it("c-C1: a utilization row with null pct is excluded from the chart, not drawn as 0", async () => {
    // One row with a real pct, one with null — null must not become a 0 bar.
    const withNullRow = {
      ...UTIL_BODY,
      rows: [
        { ...UTIL_BODY.rows[0], locationId: "loc-den", utilizationPct: 62.5 },
        {
          ...UTIL_BODY.rows[1],
          locationId: "loc-null",
          utilizationPct: null as unknown as number,
          availableHours: 0,
        },
      ],
    };
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json(withNullRow);
      if (p === GAPS_PATH) return json(GAPS_BODY);
      if (p === LOCATIONS_PATH) return json(LOCS_BODY);
      return json({ error: "unexpected" }, 500);
    });
    await renderScreen();
    // The chart panel is still in "data" state (summary pct is not null).
    const panel = screen.getByTestId("rebalance-panel-utilization");
    expect(panel.getAttribute("data-panel-state")).toBe("data");
    // The null location id appears in the chart note, not as a 0-value bar.
    const note = within(panel).getByTestId("rebalance-chart-null-note");
    expect(note.textContent).toContain("loc-null");
    // loc-den is still in the chart (its id appears somewhere in the panel but not in the note).
    expect(note.textContent).not.toContain("loc-den");
    // The chart itself: exactly the real row, and no null or 0 bar for loc-null.
    const series = chartProps.last?.series?.[0]?.data ?? [];
    expect(series.map((d) => d.x)).toEqual(["loc-den"]);
    expect(series.every((d) => typeof d.y === "number" && d.y > 0)).toBe(true);
    expect(chartProps.last?.xDomain).toEqual(["loc-den"]);
  });

  it("builds the marker popup from text, so a location id is never markup", () => {
    const evil = "<img src=x onerror=alert(1)>";
    const loc: HeatmapLocation = {
      locationId: evil,
      latitude: 39.74,
      longitude: -104.99,
      utilizationPct: 62.5,
      gapStatus: "surplus",
      vehiclesShort: null,
      vehiclesSpare: 2,
    };
    const node = popupContent(loc);
    expect(node.querySelector("img")).toBeNull();
    expect(node.textContent).toContain(evil);
    expect(node.textContent).toContain("62.5% utilization");
  });

  it("CATCHES-M7: surplus popup label is blue, deficit is red (not swapped)", () => {
    // Mutant M7 swaps surplus ("#0972d3") and deficit ("#d91515") in GAP_COLOR.
    // The last child of popupContent is the gap-label line whose color = gapColor(gapStatus).
    const surplus: HeatmapLocation = {
      locationId: "loc-s", latitude: 0, longitude: 0,
      utilizationPct: 80, gapStatus: "surplus", vehiclesShort: null, vehiclesSpare: 2,
    };
    const deficit: HeatmapLocation = {
      locationId: "loc-d", latitude: 0, longitude: 0,
      utilizationPct: 40, gapStatus: "deficit", vehiclesShort: 3, vehiclesSpare: null,
    };
    const surplusColor = (popupContent(surplus).lastChild as HTMLElement).style.color;
    const deficitColor = (popupContent(deficit).lastChild as HTMLElement).style.color;
    // surplus = blue, deficit = red — M7 swaps them, failing both assertions.
    expect(surplusColor).toBe("rgb(9, 114, 211)");   // #0972d3 blue
    expect(deficitColor).toBe("rgb(217, 21, 21)");   // #d91515 red
  });
});

// ── G9-D7: layout by fleetKind (W1 fix) ───────────────────────────────────────
// The page renders the rental layout only when fleetKind === "rental"; depot gets
// the tab-less depot layout (with figure or unavailable reason); neither/no-kind
// gets a tab-less layout with the reason. These are the six per-state screen tests.
//
// Before the fix: the page uses basis === "trips" which only fires on data state.
// A depot unavailable, neither, or no-kind body all fall to the rental branch.
// Tests for depot-unavail, neither, and no-kind are the red-phase assertions.

describe("G9-D7: layout by fleetKind", () => {
  const NEITHER_FLEET_ID = "demo-neither-fleet";

  beforeEach(() => {
    vi.mocked(useFleetFilter).mockReturnValue({
      selectedFleetId: FLEET_ID,
      setSelectedFleetId: () => {},
      pickerLockReason: null,
      setPickerLockReason: () => {},
      fleetList: { status: "loading" },
      setFleetList: () => {},
    });
  });

  it("depot data: fleetKind=depot + basis=trips → depot layout (figure, Depot Locations, no rental tabs)", async () => {
    // Screen test for the depot-data state (G9-D7). Existing CATCHES-basis-ignored-mutant covers
    // the figure; this one pins the absence of rental tabs per-state.
    vi.mocked(useFleetFilter).mockReturnValue({
      selectedFleetId: DEPOT_FLEET_ID, setSelectedFleetId: () => {},
      pickerLockReason: null, setPickerLockReason: () => {},
      fleetList: { status: "loading" }, setFleetList: () => {},
    });
    await renderDepotScreen();
    expect(screen.queryByRole("tab", { name: "Demand Forecast" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Rebalance Actions" })).toBeNull();
    expect(screen.getByText("Depot Locations")).toBeInTheDocument();
    expect(text("rebalance-kpi-utilization")).toContain("62.4%");
  });

  it("depot unavailable: fleetKind=depot on unavailable body → depot layout, no rental tabs (W1)", async () => {
    // RED before fix: no fleetKind parsing → rental layout with Demand Forecast tab.
    vi.mocked(useFleetFilter).mockReturnValue({
      selectedFleetId: DEPOT_FLEET_ID, setSelectedFleetId: () => {},
      pickerLockReason: null, setPickerLockReason: () => {},
      fleetList: { status: "loading" }, setFleetList: () => {},
    });
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json({ unavailable: true, fleetKind: "depot", reason: "stale" });
      if (p === LOCATIONS_PATH) return json({ ...LOCS_BODY, fleetId: DEPOT_FLEET_ID });
      return json({ error: "unexpected" }, 500);
    });
    render(<FleetRebalancingDashboard />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-kpi-utilization").getAttribute("data-panel-state")).not.toBe("loading"),
    );
    // No rental tabs — G9-D7: depot fleets never show forecast/move tabs.
    expect(screen.queryByRole("tab", { name: "Demand Forecast" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Rebalance Actions" })).toBeNull();
    // Util KPI reflects the unavailable reason (stale).
    expect(screen.getByTestId("rebalance-kpi-utilization").getAttribute("data-panel-state")).toBe("unavailable");
    // Depot forecast note still shows where tabs would be.
    expect(screen.getByTestId("rebalance-depot-forecast-note")).toBeInTheDocument();
  });

  it("neither: fleetKind=neither → tab-less neither layout with the sentence (W1)", async () => {
    // RED before fix: no fleetKind parsing → rental layout.
    vi.mocked(useFleetFilter).mockReturnValue({
      selectedFleetId: NEITHER_FLEET_ID, setSelectedFleetId: () => {},
      pickerLockReason: null, setPickerLockReason: () => {},
      fleetList: { status: "loading" }, setFleetList: () => {},
    });
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json({
        unavailable: true,
        fleetKind: "neither",
        depot_message: "Fleet utilization applies to rental, car-share and depot fleets.",
      });
      return json({ error: "unexpected" }, 500);
    });
    render(<FleetRebalancingDashboard />);
    // The neither layout renders rebalance-neither-note immediately (no async fetches).
    await waitFor(() => expect(screen.getByTestId("rebalance-neither-note")).toBeInTheDocument());
    expect(screen.queryByRole("tab", { name: "Demand Forecast" })).toBeNull();
    expect(screen.queryByText("Depot Locations")).toBeNull();
    expect(screen.getByTestId("rebalance-neither-note").textContent).toContain(
      "Fleet utilization applies to rental, car-share and depot fleets.",
    );
    // No /gaps, /locations were requested.
    const urls = mockFetch.mock.calls.map((c) => routeOf(c[0]));
    expect(urls.filter((u) => u === GAPS_PATH)).toHaveLength(0);
  });

  it("no kind: missing fleetKind on unavailable body → tab-less layout, no rental/depot elements (W1)", async () => {
    // RED before fix: no fleetKind → rental layout.
    // G9-D7: an unreadable fleet record gives unavailable with no fleetKind.
    vi.mocked(useFleetFilter).mockReturnValue({
      selectedFleetId: NEITHER_FLEET_ID, setSelectedFleetId: () => {},
      pickerLockReason: null, setPickerLockReason: () => {},
      fleetList: { status: "loading" }, setFleetList: () => {},
    });
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json({ unavailable: true, reason: "not_computed" });
      return json({ error: "unexpected" }, 500);
    });
    render(<FleetRebalancingDashboard />);
    await waitFor(() => expect(screen.getByTestId("rebalance-neither-note")).toBeInTheDocument());
    expect(screen.queryByRole("tab", { name: "Demand Forecast" })).toBeNull();
    expect(screen.queryByText("Depot Locations")).toBeNull();
  });

  it("rental data: fleetKind=rental → rental layout with all tabs (G9-D7, per-state screen test)", async () => {
    // UTIL_BODY now carries fleetKind: "rental" (G9-D7). Green both before and after fix.
    answerAll();
    await renderScreen();
    expect(screen.getByRole("tab", { name: "Demand Forecast" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Rebalance Actions" })).toBeInTheDocument();
    expect(screen.getByTestId("rebalance-kpi-utilization").getAttribute("data-panel-state")).toBe("data");
    expect(screen.queryByText("Depot Locations")).toBeNull();
  });

  it("rental unavailable: fleetKind=rental on unavailable body → rental layout kept (G9-D7)", async () => {
    // Rental layout even when util is unavailable (correct today; G9-D7 makes it explicit).
    mockFetch.mockImplementation((url) => {
      const p = routeOf(url);
      if (p === UTILIZATION_PATH) return json({ unavailable: true, fleetKind: "rental", reason: "stale" });
      if (p === GAPS_PATH) return json(GAPS_BODY);
      if (p === LOCATIONS_PATH) return json(LOCS_BODY);
      return json({ error: "unexpected" }, 500);
    });
    await renderScreen();
    expect(screen.getByRole("tab", { name: "Demand Forecast" })).toBeInTheDocument();
    expect(screen.getByTestId("rebalance-kpi-utilization").getAttribute("data-panel-state")).toBe("unavailable");
    expect(screen.queryByText("Depot Locations")).toBeNull();
  });
});

// ── W5: label by basis (trip utilization, no target wording) ─────────────────

describe("W5 (G9-D8): utilization KPI label and support by basis", () => {
  it("depot fleet (basis=trips): KPI label is 'Trip utilization (duty hours)', no rental wording (W5)", async () => {
    // RED before fix: label is 'Fleet Utilization 7 days'; support says 'Below target' or 'Healthy range'.
    vi.mocked(useFleetFilter).mockReturnValue({
      selectedFleetId: DEPOT_FLEET_ID, setSelectedFleetId: () => {},
      pickerLockReason: null, setPickerLockReason: () => {},
      fleetList: { status: "loading" }, setFleetList: () => {},
    });
    await renderDepotScreen();
    const kpi = screen.getByTestId("rebalance-kpi-utilization");
    // Label must name the basis.
    expect(kpi.textContent).toContain("Trip utilization (duty hours)");
    expect(kpi.textContent).not.toContain("Fleet Utilization 7 days");
    // No rental target wording.
    expect(kpi.textContent).not.toMatch(/Below target|Critical|Healthy range/);
    // Figure still shows.
    expect(kpi.textContent).toContain("62.4%");
  });

  it("rental fleet: KPI label is 'Fleet Utilization 7 days' with target wording (not trips label) (W5)", async () => {
    // Rental must keep its own label and target wording.
    answerAll();
    await renderScreen();
    const kpi = screen.getByTestId("rebalance-kpi-utilization");
    expect(kpi.textContent).toContain("Fleet Utilization 7 days");
    // At 75%, label should say "Below target (80%)" (from UTIL_BODY.utilizationPct = 75).
    expect(kpi.textContent).toMatch(/Below target|Healthy range|Critical/);
    expect(kpi.textContent).not.toContain("Trip utilization (duty hours)");
  });

  it("CATCHES-trips-shows-target-mutant: a trips figure never shows 'Critical' or 'Below target' (W5)", async () => {
    // Mutation: trips figure gets rental target check. Caught: "Critical" or "Below target" in KPI.
    // DEPOT_UTIL_BODY has utilizationPct: 62.4, which would be "Critical — below 70%" if target applied.
    vi.mocked(useFleetFilter).mockReturnValue({
      selectedFleetId: DEPOT_FLEET_ID, setSelectedFleetId: () => {},
      pickerLockReason: null, setPickerLockReason: () => {},
      fleetList: { status: "loading" }, setFleetList: () => {},
    });
    await renderDepotScreen();
    expect(screen.getByTestId("rebalance-kpi-utilization").textContent).not.toMatch(
      /Critical|Below target/,
    );
  });
});
