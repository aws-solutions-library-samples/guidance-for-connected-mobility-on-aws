// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// T2.1: FleetCostDashboard renders the same cause/action label text as
// queueLabels.ts for every key.  Removing the local CAUSE_LABEL/ACTION_LABEL
// copies and importing from queueLabels.ts must leave this test green.

import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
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
import FleetCostDashboard from "./FleetCostDashboard";
import { CAUSE_LABEL, ACTION_LABEL } from "../fleet-intelligence/action-queue/queueLabels";
import { FleetFilterProvider } from "../fleet-filter/FleetFilter";

const mockFetch = vi.mocked(authFetch);

const FI = "/api/v1/fleet-intelligence";

const COST_BODY = {
  dataMonth: "2026-09",
  summary: { yearMonth: "2026-09", totalCost: 1000, avgCostPerVehicle: 100, maintenanceRatio: 0.3, vehicleCount: 5 },
  breakdown: { yearMonth: "2026-09", energy: 400, maintenance: 300, lease: 200, insurance: 100, totalCost: 1000 },
  trend: [{ yearMonth: "2026-09", totalCost: 1000 }],
  computedAt: "2026-10-01T00:00:00Z",
  provenance: "simulated",
};

const CPM_MODEL = { groupBy: "model", data: [], provenance: "simulated", computedAt: "2026-10-01T00:00:00Z" };
const CPM_VEH = { groupBy: "vehicle", data: [], provenance: "simulated", computedAt: "2026-10-01T00:00:00Z" };
const OUTLIERS = { fleetMeanCpm: 1.0, data: [], computedAt: "2026-10-01T00:00:00Z", provenance: "simulated" };

// One action row per cause code, cycling through action codes.
const CAUSE_KEYS = Object.keys(CAUSE_LABEL);
const ACTION_KEYS = Object.keys(ACTION_LABEL);

const ACTIONS_BODY = {
  data: CAUSE_KEYS.map((cause, i) => ({
    recordId: `r-${i}`,
    vehicleId: `VEH-${i}`,
    fleetId: "flt-x",
    action: ACTION_KEYS[i % ACTION_KEYS.length],
    month: "2026-09",
    cause,
    findingId: `f-${i}`,
    createdAt: "2026-09-15T00:00:00Z",
    decidedByYou: false,
  })),
  truncated: false,
};

const json = (body: unknown) =>
  Promise.resolve({ ok: true, status: 200, json: async () => body } as Response);

function serve(h: Record<string, () => Promise<Response>>) {
  mockFetch.mockImplementation((input: RequestInfo | URL) => {
    const inputStr = String(input);
    let u: URL;
    try {
      u = new URL(inputStr);
    } catch {
      u = new URL(inputStr, "https://api.example.com");
    }
    const key = u.pathname.endsWith("/cpm")
      ? `${u.pathname}?groupBy=${u.searchParams.get("groupBy")}`
      : u.pathname;
    const f = h[key];
    return f
      ? f()
      : Promise.resolve({ ok: false, status: 404, json: async () => ({}) } as Response);
  });
}

const HANDLERS = {
  [`${FI}/cost`]: () => json(COST_BODY),
  [`${FI}/cpm/outliers`]: () => json(OUTLIERS),
  [`${FI}/cost-actions`]: () => json(ACTIONS_BODY),
  [`${FI}/cpm?groupBy=model`]: () => json(CPM_MODEL),
  [`${FI}/cpm?groupBy=vehicle`]: () => json(CPM_VEH),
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

beforeEach(() => mockFetch.mockReset());

describe("FleetCostDashboard — T2.1: cause/action labels match queueLabels.ts", () => {
  it("renders the human-readable label for every cause key", async () => {
    serve(HANDLERS);
    renderCost();

    const panel = await screen.findByTestId("cost-panel-actions");
    await waitFor(() => expect(panel.textContent).not.toMatch(/Loading/));
    // Wait for at least one row to appear (any cause label).
    await waitFor(() => expect(within(panel).queryByText(CAUSE_LABEL[CAUSE_KEYS[0]])).not.toBeNull());

    for (const [code, label] of Object.entries(CAUSE_LABEL)) {
      expect(
        panel.textContent,
        `cause "${code}" should render as "${label}"`,
      ).toContain(label);
    }
  });

  it("renders the human-readable label for every action key", async () => {
    serve(HANDLERS);
    renderCost();

    const panel = await screen.findByTestId("cost-panel-actions");
    await waitFor(() => expect(panel.textContent).not.toMatch(/Loading/));
    await waitFor(() => expect(within(panel).queryByText(CAUSE_LABEL[CAUSE_KEYS[0]])).not.toBeNull());

    // Each action key appears in at least one row (CAUSE_KEYS.length >= ACTION_KEYS.length).
    for (const [code, label] of Object.entries(ACTION_LABEL)) {
      expect(
        panel.textContent,
        `action "${code}" should render as "${label}"`,
      ).toContain(label);
    }
  });
});
