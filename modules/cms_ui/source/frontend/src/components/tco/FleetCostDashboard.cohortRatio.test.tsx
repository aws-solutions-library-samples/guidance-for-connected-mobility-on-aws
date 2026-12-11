// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// FleetCostDashboard — "vs Cohort Median" column picks the ratio by `flag`.
// Guards the issue: energy outliers used to show the total-cost cohort ratio
// (×0.92–×0.98 next to a warning), contradicting the flag.
// issues/2026-10-09-fi-cost-screen-defects/.

import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

// Same mocking pattern the sibling FleetCostDashboard.unavailable.test.tsx uses.
vi.mock("../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
  isDemoMode: () => false,
}));

const ADMIN = {
  isAdmin: true, isOperator: false, isViewer: false, isGuest: false,
  isConnectAgent: false, isEngineer: false, isDispatcher: false,
  canWrite: true, fleetIds: [] as string[],
};
const role = vi.hoisted(() => ({ current: null as unknown }));
vi.mock("@/auth/useUserRole", () => ({ useUserRole: () => role.current }));

import { authFetch } from "../../utils/authFetch";
import FleetCostDashboard, { pickCohortRatio } from "./FleetCostDashboard";
import { FleetFilterProvider } from "../fleet-filter/FleetFilter";

const mockFetch = vi.mocked(authFetch);

const FI = "/api/v1/fleet-intelligence";

const COST_BODY = {
  dataMonth: "2026-09",
  summary: { yearMonth: "2026-09", totalCost: 1000, avgCostPerVehicle: 100, maintenanceRatio: 0.3, vehicleCount: 10 },
  breakdown: { yearMonth: "2026-09", energy: 400, maintenance: 300, lease: 200, insurance: 100, totalCost: 1000 },
  trend: [{ yearMonth: "2026-09", totalCost: 1000 }],
  computedAt: "2026-10-01T00:00:00Z",
  provenance: "simulated",
};

const CPM_BODY = { groupBy: "oem", data: [], provenance: "unknown", computedAt: "2026-10-01T00:00:00Z" };
const CPM_V_BODY = { groupBy: "vehicle", data: [], provenance: "unknown", computedAt: "2026-10-01T00:00:00Z" };

const ACTIONS_BODY = { data: [], truncated: false };

const outliersFor = (overrides: Record<string, unknown> = {}) => ({
  fleetMeanCpm: 1.0,
  data: [
    {
      group: "VEH-ENERGY-1",
      cpm: 0.9,
      totalCost: 900,
      totalMiles: 1000,
      yearMonth: "2026-09",
      fleetId: "flt-x",
      flag: "energy",
      severity: "attention",
      ratioCohort: 0.95,          // total-cost cohort — reading this next to a warning is the bug
      ratioCohortEnergy: 1.42,    // energy cohort — the correct ratio for `flag === "energy"`
      cohortMedianCpm: 0.95,
      method: "iqr",
      ...overrides,
    },
  ],
  computedAt: "2026-10-01T00:00:00Z",
  provenance: "simulated",
});

const json = (body: unknown) =>
  Promise.resolve({ ok: true, status: 200, json: async () => body } as Response);

function serve(h: Record<string, () => Promise<Response>>) {
  mockFetch.mockImplementation((input: RequestInfo | URL) => {
    const u = new URL(String(input));
    const key = u.pathname.endsWith("/cpm")
      ? `${u.pathname}?groupBy=${u.searchParams.get("groupBy")}`
      : u.pathname;
    const f = h[key];
    return f ? f() : Promise.reject(new Error(`unexpected ${key}`));
  });
}

const COST_SCREEN_HANDLERS = {
  [`${FI}/cost`]: () => json(COST_BODY),
  [`${FI}/cpm/outliers`]: () => json(outliersFor()),
  [`${FI}/cost-actions`]: () => json(ACTIONS_BODY),
  [`${FI}/cpm?groupBy=oem`]: () => json(CPM_BODY),
  [`${FI}/cpm?groupBy=vehicle`]: () => json(CPM_V_BODY),
};

function renderCost() {
  return render(
    <MemoryRouter>
      <FleetFilterProvider>
        <FleetCostDashboard />
      </FleetFilterProvider>
    </MemoryRouter>,
  );
}

async function settled() {
  await waitFor(() => expect(mockFetch).toHaveBeenCalled());
  // Let promise microtasks drain.
  await Promise.resolve();
  await Promise.resolve();
}

beforeEach(() => {
  mockFetch.mockReset();
  role.current = ADMIN;
});

// ─── pure helper ─────────────────────────────────────────────────────────────
describe("pickCohortRatio", () => {
  const base = {
    vehicleId: "V", cpm: 1, yearMonth: "", fleetId: null,
    severity: "", cohortMedianCpm: null, totalCost: null,
  };

  it("flag=energy → ratioCohortEnergy", () => {
    expect(pickCohortRatio({ ...base, flag: "energy", ratioCohort: 2.0, ratioCohortEnergy: 1.5 })).toBe(1.5);
  });

  it("flag=total → ratioCohort", () => {
    expect(pickCohortRatio({ ...base, flag: "total", ratioCohort: 2.0, ratioCohortEnergy: 1.5 })).toBe(2.0);
  });

  it("flag=both → prefers ratioCohortEnergy", () => {
    expect(pickCohortRatio({ ...base, flag: "both", ratioCohort: 2.0, ratioCohortEnergy: 1.5 })).toBe(1.5);
  });

  it("flag=both with no energy ratio → falls back to ratioCohort", () => {
    expect(pickCohortRatio({ ...base, flag: "both", ratioCohort: 2.0, ratioCohortEnergy: null })).toBe(2.0);
  });

  it("flag=energy with no energy ratio → null (shown as Unavailable)", () => {
    expect(pickCohortRatio({ ...base, flag: "energy", ratioCohort: 2.0, ratioCohortEnergy: null })).toBeNull();
  });
});

// ─── UI visual: energy row shows energy ratio, not total ─────────────────────
describe("outlier table: energy flag uses the energy cohort ratio", () => {
  it("renders ×<ratioCohortEnergy>, not ×<ratioCohort>, when flag=energy", async () => {
    serve(COST_SCREEN_HANDLERS);
    renderCost();
    await settled();

    const panel = await screen.findByTestId("cost-panel-outliers");
    await waitFor(() => expect(within(panel).queryByText("VEH-ENERGY-1")).not.toBeNull());

    expect(panel.textContent).toContain("×1.42");
    expect(panel.textContent).not.toContain("×0.95");
    expect(panel.textContent).toContain("vs Cohort Median");
  });

  it("header is no longer the misleading 'vs Fleet Median'", async () => {
    serve(COST_SCREEN_HANDLERS);
    renderCost();
    await settled();
    const panel = await screen.findByTestId("cost-panel-outliers");
    await waitFor(() => expect(within(panel).queryByText("VEH-ENERGY-1")).not.toBeNull());
    expect(panel.textContent).not.toContain("vs Fleet Median");
  });
});
