// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Unified lifecycle response — population block tests (task 2.14 of spec
 * .kiro/specs/2026-09-30-cms-adp-convergence-stage1).
 *
 * Converted from the scope-toggle test file. The toggle is removed; there is
 * now ONE request per page load and the response carries both the fleet block
 * and the population block.
 *
 * Covers:
 *   - No scope toggle is visible to any user (admin or non-admin)
 *   - Single request, no scope parameter in the URL
 *   - Population section renders from the unified response's `population` field
 *   - Population section says it is not filtered by fleet
 *   - Population has its own "as of" timestamp independent of the fleet block
 *   - Loading indicator while request is in flight (not "Unavailable")
 *   - Request failed: Unavailable, "Couldn't load the population summary."
 *   - 200 with no population key (older Lambda): Unavailable, server message
 *   - population null + reason "not_computed" + time: Unavailable, out-of-date message
 *   - population null + reason "not_computed" + null time: Unavailable, not-computed message
 *   - population null + reason "unexpected_shape": Unavailable, unexpected-format message
 *   - population object without numeric totalVehicles: Unavailable, unexpected-format message
 *   - population.summary.totalVehicles === 0: Unavailable, no-vehicles message
 *   - Fleet filter applies to the request (fleetId param) but not to the population section
 *   - CMS_SCOPE_HEADING and ADP_SCOPE_HEADING text values are correct
 *   - Fetch effect ignores a response arriving after the fleet filter changed
 *   - Static: the forbidden scope parameter "scope" + "=" + "adp" does not appear in
 *     any non-test source file under src/
 */

import React from "react";
import { render, screen, waitFor, within, act } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { MemoryRouter } from "react-router-dom";
import * as fs from "node:fs";
import * as path from "node:path";

// ---------------------------------------------------------------------------
// Mocks
// ---------------------------------------------------------------------------

vi.mock("../../../utils/authFetch", () => ({
  authFetch: vi.fn(),
}));

vi.mock("../../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
  isDemoMode: () => false,
}));

// The current role; a test may swap it (see "no toggle for any role").
const roleMock = vi.hoisted(() => ({
  current: {
    isAdmin: true,
    isOperator: false,
    isViewer: false,
    isGuest: false,
    isConnectAgent: false,
    isEngineer: false,
    isDispatcher: false,
    canWrite: true,
    fleetIds: [] as string[],
  } as Record<string, unknown>,
}));
vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => roleMock.current,
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual<typeof import("react-router-dom")>("react-router-dom");
  return { ...actual, useNavigate: () => vi.fn() };
});

// ---------------------------------------------------------------------------
// Imports — after vi.mock
// ---------------------------------------------------------------------------

import { authFetch } from "../../../utils/authFetch";
import { FleetFilterProvider, useFleetFilter } from "../../fleet-filter/FleetFilter";
import { LifecycleView, CMS_SCOPE_HEADING } from "../LifecycleView";
import { ADP_SCOPE_HEADING, ADP_NOT_FLEET_FILTERED_NOTE } from "../AdpLifecycleView";

const mockAuthFetch = vi.mocked(authFetch);
const SESSION_KEY = "cms-fleet-filter-id";

// ---------------------------------------------------------------------------
// Role shapes
// ---------------------------------------------------------------------------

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

const OPERATOR = { ...ADMIN, isAdmin: false, isOperator: true, fleetIds: ["fleet-a"] };
const VIEWER   = { ...ADMIN, isAdmin: false, isViewer: true, canWrite: false };

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const FLEET_SUMMARY = {
  totalVehicles: 10,
  sellRecommendedCount: 2,
  sellSoonCount: 3,
  healthyCount: 4,
  insufficientDataCount: 1,
  tiresNeedReplacementCount: 5,
  avgMonthsToCrossover: 14.3,
  avgMonthlyDepreciation: 483.33,
  horizonMonths: 36,
};

const POPULATION_BLOCK = {
  computedAt: "2026-09-26T12:08:00.123456+00:00",
  windowMonths: 36,
  horizonMonths: 36,
  assumptions: { purchasePriceUsd: 60000, straightLineLifeMonths: 120 },
  summary: {
    totalVehicles: 4669034,
    sellRecommendedCount: 5923,
    sellSoonCount: 2942,
    healthyCount: 3673577,
    insufficientDataCount: 986592,
    avgMonthsToCrossover: 26.8,
  },
  monthlyTrend: [
    { yearMonth: "2026-07", avgMaintenance: 210.5, vehicleCount: 1200 },
    { yearMonth: "2026-08", avgMaintenance: 220.25, vehicleCount: 1300 },
  ],
  cohorts: [
    {
      model: "Aurora",
      modelYear: 2021,
      vehicles: 1234,
      sellRecommendedCount: 11,
      sellSoonCount: 22,
      healthyCount: 1000,
      insufficientDataCount: 201,
      avgMonthlyMaintenance: 180.4,
      avgCostPerMile: null,
    },
  ],
  provenance: "simulated",
};

/** Full unified response with a healthy population block. */
const UNIFIED_RESPONSE = {
  summary: FLEET_SUMMARY,
  fleetMonthlyTrend: [],
  rows: [],
  provenance: "simulated",
  population: POPULATION_BLOCK,
};

/** Response where the server set population to null with a reason (index.py `_load_population`). */
const UNIFIED_NULL_POPULATION = (
  reason: "not_computed" | "stale" | "read_failed" | "unexpected_shape" | "something_new",
  lastComputedAt: string | null
) => ({
  summary: FLEET_SUMMARY,
  fleetMonthlyTrend: [],
  rows: [],
  provenance: "simulated",
  population: null,
  populationUnavailable: { reason, lastComputedAt },
});

/**
 * Response where population is present but totalVehicles is zero.
 */
const UNIFIED_ZERO_POPULATION = {
  summary: FLEET_SUMMARY,
  fleetMonthlyTrend: [],
  rows: [],
  provenance: "simulated",
  population: {
    ...POPULATION_BLOCK,
    summary: { ...POPULATION_BLOCK.summary, totalVehicles: 0 },
  },
};

/**
 * Response from an older Lambda that does not include the population key.
 */
const UNIFIED_NO_POPULATION_KEY = {
  summary: FLEET_SUMMARY,
  fleetMonthlyTrend: [],
  rows: [],
  provenance: "simulated",
  // Intentionally no population key
};

const mkOk = (body: unknown) =>
  ({
    ok: true,
    status: 200,
    json: async () => body,
  }) as unknown as Response;

const mkErr = (status: number) =>
  ({
    ok: false,
    status,
    json: async () => ({}),
  }) as unknown as Response;

const requestedUrls = () => mockAuthFetch.mock.calls.map((c) => String(c[0]));

const renderView = () =>
  render(
    <MemoryRouter>
      <FleetFilterProvider>
        <LifecycleView />
      </FleetFilterProvider>
    </MemoryRouter>
  );

// ---------------------------------------------------------------------------
// Fleet-switcher: helper that exposes setSelectedFleetId from context
// so tests can programmatically change the fleet filter and verify that
// the stale-response guard fires correctly.
// ---------------------------------------------------------------------------
const FleetSwitcher: React.FC<{
  onReady: (setter: (id: string) => void) => void;
}> = ({ onReady }) => {
  const { setSelectedFleetId } = useFleetFilter();
  React.useEffect(() => {
    onReady(setSelectedFleetId);
    // onReady is stable in every test (a closure set once), so this fires once.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return null;
};

beforeEach(() => {
  mockAuthFetch.mockReset();
  sessionStorage.clear();
});

// ---------------------------------------------------------------------------
// No toggle for any user
// ---------------------------------------------------------------------------

describe("no scope toggle", () => {
  it("admin sees no lifecycle scope toggle", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_RESPONSE));
    renderView();
    await waitFor(() => expect(mockAuthFetch).toHaveBeenCalled());
    expect(screen.queryByTestId("lifecycle-scope-toggle")).toBeNull();
  });

  it.each([
    ["fleet-operator", OPERATOR],
    ["fleet-viewer", VIEWER],
  ])("a %s also sees no toggle, and gets both sections", async (_name, role) => {
    const saved = roleMock.current;
    roleMock.current = role as Record<string, unknown>;
    try {
      mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_RESPONSE));
      renderView();
      await waitFor(() => expect(mockAuthFetch).toHaveBeenCalled());
      expect(screen.queryByTestId("lifecycle-scope-toggle")).toBeNull();
      expect(await screen.findByText(ADP_SCOPE_HEADING)).toBeTruthy();
      expect(screen.getByText(CMS_SCOPE_HEADING)).toBeTruthy();
    } finally {
      roleMock.current = saved;
    }
  });
});

// ---------------------------------------------------------------------------
// Single request, no scope param
// ---------------------------------------------------------------------------

describe("single request per page load", () => {
  it("makes exactly one request and it has no scope param", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_RESPONSE));
    renderView();
    await waitFor(() => expect(mockAuthFetch).toHaveBeenCalled());

    expect(mockAuthFetch).toHaveBeenCalledTimes(1);
    const urls = requestedUrls();
    expect(urls).toHaveLength(1);
    // Build the forbidden string from parts so this file does not contain it as a literal.
    const SCOPE_PARAM = ["scope", "="].join("");
    expect(urls[0]).not.toContain(SCOPE_PARAM);
  });

  it("passes fleetId when a fleet is selected", async () => {
    sessionStorage.setItem(SESSION_KEY, "fleet-a");
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_RESPONSE));
    renderView();
    await waitFor(() => expect(mockAuthFetch).toHaveBeenCalled());
    expect(requestedUrls()[0]).toContain("fleetId=fleet-a");
  });

  it("omits fleetId when no fleet is selected", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_RESPONSE));
    renderView();
    await waitFor(() => expect(mockAuthFetch).toHaveBeenCalled());
    expect(requestedUrls()[0]).not.toContain("fleetId");
  });
});

// ---------------------------------------------------------------------------
// Section headings (spec requirement: keep both headings)
// ---------------------------------------------------------------------------

describe("section headings", () => {
  it("CMS_SCOPE_HEADING equals 'Your fleets'", () => {
    expect(CMS_SCOPE_HEADING).toBe("Your fleets");
  });

  it("ADP_SCOPE_HEADING equals 'All Meridian vehicles (ADP)'", () => {
    expect(ADP_SCOPE_HEADING).toBe("All Meridian vehicles (ADP)");
  });

  it("both headings render in the page", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_RESPONSE));
    renderView();
    await waitFor(() => screen.getByTestId("adp-as-of"));
    expect(screen.getByText(CMS_SCOPE_HEADING)).toBeTruthy();
    expect(screen.getByText(ADP_SCOPE_HEADING)).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// Population section states
// ---------------------------------------------------------------------------

describe("population loading state", () => {
  it("shows a loading indicator while the request is in flight, not Unavailable", async () => {
    let settle: (r: Response) => void;
    mockAuthFetch.mockReturnValueOnce(
      new Promise<Response>(res => { settle = res!; })
    );
    renderView();
    // Synchronous check — still loading, no response yet
    expect(screen.getByTestId("adp-population-loading")).toBeTruthy();
    expect(screen.queryByTestId("adp-population-unavailable")).toBeNull();
    // Clean up: settle to avoid dangling promise
    await act(async () => { settle!(mkOk(UNIFIED_RESPONSE)); });
  });
});

describe("population request failed", () => {
  it("shows Unavailable with the failed message when the request errors", async () => {
    mockAuthFetch.mockResolvedValue(mkErr(503));
    renderView();
    const panel = await screen.findByTestId("adp-population-unavailable");
    expect(within(panel).getByText("Unavailable")).toBeTruthy();
    expect(panel.textContent).toContain("Couldn't load the population summary.");
  });
});

describe("population not in response (older Lambda)", () => {
  it("shows Unavailable with the server-not-returning message when the key is absent", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_NO_POPULATION_KEY));
    renderView();
    const panel = await screen.findByTestId("adp-population-unavailable");
    expect(within(panel).getByText("Unavailable")).toBeTruthy();
    expect(panel.textContent).toContain(
      "The server doesn't return the population summary yet."
    );
  });
});

describe("population null: stale", () => {
  it("shows Unavailable with the out-of-date message including the formatted time", async () => {
    mockAuthFetch.mockResolvedValue(
      mkOk(UNIFIED_NULL_POPULATION("stale", "2026-09-24T09:30:00+00:00"))
    );
    renderView();
    const panel = await screen.findByTestId("adp-population-unavailable");
    expect(within(panel).getByText("Unavailable")).toBeTruthy();
    expect(panel.textContent).toContain(
      "The population summary is out of date. Last computed 2026-09-24 09:30 UTC."
    );
    // Fleet block is still present
    expect(screen.queryByText("Failed to load fleet lifecycle data")).toBeNull();
  });
});

describe("population null: stale without a time", () => {
  it("says out of date without inventing a time", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_NULL_POPULATION("stale", null)));
    renderView();
    const panel = await screen.findByTestId("adp-population-unavailable");
    expect(within(panel).getByTestId("adp-population-reason").textContent).toBe(
      "The population summary is out of date."
    );
  });
});

describe("population null: read_failed", () => {
  it("says the server couldn't read it, not that it was never computed", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_NULL_POPULATION("read_failed", null)));
    renderView();
    const panel = await screen.findByTestId("adp-population-unavailable");
    expect(within(panel).getByText("Unavailable")).toBeTruthy();
    expect(within(panel).getByTestId("adp-population-reason").textContent).toBe(
      "Couldn't read the population summary."
    );
    expect(screen.getByTestId("kpi-cards")).toBeTruthy();
  });
});

describe("population null: not_computed", () => {
  it("shows the not-yet-computed message even when a time is present", async () => {
    mockAuthFetch.mockResolvedValue(
      mkOk(UNIFIED_NULL_POPULATION("not_computed", "2026-09-24T09:30:00+00:00"))
    );
    renderView();
    const panel = await screen.findByTestId("adp-population-unavailable");
    expect(within(panel).getByTestId("adp-population-reason").textContent).toBe(
      "The population summary hasn't been computed yet."
    );
  });

  it("shows Unavailable with the not-yet-computed message", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_NULL_POPULATION("not_computed", null)));
    renderView();
    const panel = await screen.findByTestId("adp-population-unavailable");
    expect(within(panel).getByText("Unavailable")).toBeTruthy();
    expect(panel.textContent).toContain("The population summary hasn't been computed yet.");
  });

  it("still renders the fleet block when population is null", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_NULL_POPULATION("not_computed", null)));
    renderView();
    await waitFor(() => screen.getByTestId("adp-population-unavailable"));
    expect(screen.getByTestId("kpi-cards")).toBeTruthy();
    expect(screen.getByText(CMS_SCOPE_HEADING)).toBeTruthy();
  });
});

describe("population null: unexpected_shape or unknown reason", () => {
  it("shows Unavailable with the unexpected-format message when reason is unexpected_shape", async () => {
    mockAuthFetch.mockResolvedValue(
      mkOk(UNIFIED_NULL_POPULATION("unexpected_shape", null))
    );
    renderView();
    const panel = await screen.findByTestId("adp-population-unavailable");
    expect(within(panel).getByText("Unavailable")).toBeTruthy();
    expect(panel.textContent).toContain(
      "The population summary came back in an unexpected format."
    );
  });

  it("an unknown reason reads as unexpected format, never as not computed or out of date", async () => {
    mockAuthFetch.mockResolvedValue(
      mkOk(UNIFIED_NULL_POPULATION("something_new", "2026-09-24T09:30:00+00:00"))
    );
    renderView();
    const panel = await screen.findByTestId("adp-population-unavailable");
    expect(within(panel).getByTestId("adp-population-reason").textContent).toBe(
      "The population summary came back in an unexpected format."
    );
  });

  it("shows Unavailable with the unexpected-format message when population is a block without numeric totalVehicles", async () => {
    mockAuthFetch.mockResolvedValue(
      mkOk({
        ...UNIFIED_RESPONSE,
        population: {
          ...POPULATION_BLOCK,
          summary: {
            ...POPULATION_BLOCK.summary,
            totalVehicles: "not-a-number" as unknown as number,
          },
        },
      })
    );
    renderView();
    const panel = await screen.findByTestId("adp-population-unavailable");
    expect(within(panel).getByText("Unavailable")).toBeTruthy();
    expect(panel.textContent).toContain(
      "The population summary came back in an unexpected format."
    );
  });
});

describe("population totalVehicles 0", () => {
  it("shows Unavailable with the no-vehicles message and does not render the zero as a count", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_ZERO_POPULATION));
    renderView();
    const panel = await screen.findByTestId("adp-population-unavailable");
    expect(within(panel).getByText("Unavailable")).toBeTruthy();
    expect(panel.textContent).toContain("The population summary has no vehicles.");
    // adp-kpi-total must NOT be rendered (no zero count in the UI)
    expect(screen.queryByTestId("adp-kpi-total")).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Population block renders from the unified response (normal state)
// ---------------------------------------------------------------------------

describe("population section renders from unified response", () => {
  it("shows bucket counts from population.summary", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_RESPONSE));
    renderView();
    await waitFor(() => expect(screen.getByTestId("adp-kpi-total")).toBeTruthy());

    const kpi = (id: string) => screen.getByTestId(id).textContent;
    expect(kpi("adp-kpi-total")).toBe("4,669,034");
    expect(kpi("adp-kpi-sell-recommended")).toBe("5,923");
    expect(kpi("adp-kpi-sell-soon")).toBe("2,942");
    expect(kpi("adp-kpi-healthy")).toBe("3,673,577");
    expect(kpi("adp-kpi-insufficient")).toBe("986,592");
    expect(kpi("adp-kpi-avg-months")).toBe("26.8");
  });

  it("shows population's own as-of timestamp", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_RESPONSE));
    renderView();
    // Population computedAt is "2026-09-26T12:08:00.123456+00:00"
    expect((await screen.findByTestId("adp-as-of")).textContent).toBe(
      "As of 2026-09-26 12:08 UTC"
    );
  });

  it("states it is not filtered by fleet", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_RESPONSE));
    renderView();
    await waitFor(() => screen.getByTestId("adp-not-fleet-filtered"));
    expect(screen.getByTestId("adp-not-fleet-filtered").textContent).toBe(
      ADP_NOT_FLEET_FILTERED_NOTE
    );
  });

  it("shows cohort rows from population.cohorts", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_RESPONSE));
    renderView();
    await waitFor(() => screen.getByTestId("adp-cohort-table"));
    const cohortRow = within(screen.getByText("1,234").closest("tr")!)
      .getAllByRole("cell")
      .map((c) => c.textContent);
    expect(cohortRow[0]).toBe("Aurora");
    expect(cohortRow[1]).toBe("2021");
    expect(cohortRow[2]).toBe("1,234");
  });

  it("shows trend chart with correct point count and threshold", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_RESPONSE));
    renderView();
    await waitFor(() => screen.getByTestId("adp-trend"));
    expect(screen.getByTestId("adp-trend").getAttribute("data-point-count")).toBe("2");
    // threshold = 60000 / 120 = 500
    expect(screen.getByTestId("adp-trend").getAttribute("data-threshold")).toBe("500");
  });

  it("shows the purchase-price assumption from the response (not a constant)", async () => {
    mockAuthFetch.mockResolvedValue(
      mkOk({
        ...UNIFIED_RESPONSE,
        population: {
          ...POPULATION_BLOCK,
          assumptions: { purchasePriceUsd: 54000, straightLineLifeMonths: 90 },
        },
      })
    );
    renderView();
    expect(
      (await screen.findByTestId("adp-assumption-summary")).textContent
    ).toContain("$54,000 purchase price, depreciated straight-line over 90 months ($600/mo)");
    expect(screen.getByTestId("adp-trend").getAttribute("data-threshold")).toBe("600");
  });
});

// ---------------------------------------------------------------------------
// No top-crossovers table, no drill-down
// ---------------------------------------------------------------------------

describe("no top-crossovers or drill-down", () => {
  it("does not render a top-crossovers table or drill-down section", async () => {
    mockAuthFetch.mockResolvedValue(mkOk(UNIFIED_RESPONSE));
    renderView();
    await waitFor(() => screen.getByTestId("adp-cohort-table"));
    expect(screen.queryByTestId("adp-top-crossovers")).toBeNull();
    expect(screen.queryByTestId("adp-drilldown")).toBeNull();
    expect(screen.queryByText("Soonest crossovers")).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Fetch effect stale-response guard
// ---------------------------------------------------------------------------

describe("fetch effect stale-response guard", () => {
  it("ignores a response that arrives after the fleet filter changed", async () => {
    // First request (no fleet selected) is held pending.
    // Second request (fleet-b) resolves immediately with UNIFIED_RESPONSE.
    // After the second request resolves, the first is settled with different
    // population data — the UI must still show the second request's data.
    let resolveFirst: (r: Response) => void;
    const firstPending = new Promise<Response>(res => { resolveFirst = res!; });

    // Stale population with a distinct totalVehicles count
    const stalePopulation = {
      ...POPULATION_BLOCK,
      summary: { ...POPULATION_BLOCK.summary, totalVehicles: 9_999_999 },
    };

    mockAuthFetch
      .mockReturnValueOnce(firstPending)
      .mockResolvedValueOnce(mkOk(UNIFIED_RESPONSE));

    let setFleet!: (id: string) => void;

    render(
      <MemoryRouter>
        <FleetFilterProvider>
          <FleetSwitcher onReady={(fn) => { setFleet = fn; }} />
          <LifecycleView />
        </FleetFilterProvider>
      </MemoryRouter>
    );

    // First request is in flight
    await waitFor(() => expect(mockAuthFetch).toHaveBeenCalledTimes(1));

    // Changing the fleet triggers the effect cleanup (aborts the first request)
    // and re-runs the effect, firing the second request.
    act(() => setFleet("fleet-b"));

    // Wait for the second request to resolve and the KPIs to appear
    await waitFor(() => screen.getByTestId("adp-kpi-total"));
    expect(screen.getByTestId("adp-kpi-total").textContent).toBe("4,669,034");

    // Now late-settle the first (aborted) request with stale data
    await act(async () => {
      resolveFirst!(mkOk({ ...UNIFIED_RESPONSE, population: stalePopulation }));
    });

    // The stale count (9,999,999) must never appear; the second request's count remains
    expect(screen.getByTestId("adp-kpi-total").textContent).toBe("4,669,034");
    expect(screen.queryByText("9,999,999")).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Static: forbidden scope parameter does not appear in non-test source files
// ---------------------------------------------------------------------------

describe("static source check", () => {
  it("the forbidden scope parameter does not appear in any non-test source file", () => {
    // Assemble the forbidden string at runtime so this file does not contain
    // it as a literal — the grep check must print nothing.
    const forbidden = ["scope", "=", "adp"].join("");

    const srcRoot = path.resolve(__dirname, "../../.."); // frontend/src

    const collectFiles = (dir: string, acc: string[] = []): string[] => {
      for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) {
          if (entry.name === "node_modules" || entry.name === "__tests__") continue;
          collectFiles(full, acc);
        } else if (/\.(ts|tsx)$/.test(entry.name) && !entry.name.includes(".test.")) {
          acc.push(full);
        }
      }
      return acc;
    };

    const files = collectFiles(srcRoot);
    // Anti-vacuity: the walk must actually reach the source tree.
    expect(files.length).toBeGreaterThan(200);
    expect(files.some((f) => f.endsWith(path.join("fleet-intelligence", "LifecycleView.tsx")))).toBe(true);
    const violations: string[] = [];
    for (const f of files) {
      const content = fs.readFileSync(f, "utf8");
      if (content.includes(forbidden)) {
        violations.push(path.relative(srcRoot, f));
      }
    }
    expect(violations).toEqual([]);
  });
});
