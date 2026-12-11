// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// VehicleCostTab — recorded cost actions panel (G6-D8).

import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
  isDemoMode: () => false,
}));

import { authFetch } from "../../utils/authFetch";
import VehicleCostTab from "./VehicleCostTab";

const mock = vi.mocked(authFetch);

const json = (body: unknown, status = 200) =>
  Promise.resolve(new Response(JSON.stringify(body), { status }));

const ACTION_ROW = {
  recordId: "ca-abc123",
  vehicleId: "MRDN0000000000008",
  fleetId: "FLEET-MERIDIAN-ONBOARD",
  action: "schedule_inspection",
  month: "2026-10",
  cause: "repeat_repair",
  findingId: "AVX-FIND-001",
  createdAt: "2026-10-03T10:00:00Z",
  decidedByYou: true,
};

function renderTab(vehicleId = "MRDN0000000000008") {
  return render(
    <MemoryRouter initialEntries={[`/vehicles/management/${vehicleId}/cost`]}>
      <Routes>
        <Route path="/vehicles/management/:vehicleId/cost" element={<VehicleCostTab />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => mock.mockReset());

describe("VehicleCostTab — recorded cost actions (G6-D8)", () => {
  it("fetches /cost-actions?vehicleId=... and shows recorded rows", async () => {
    mock.mockImplementation(() => json({ data: [ACTION_ROW] }));

    renderTab();

    await waitFor(() =>
      expect(screen.getByTestId("vehicle-cost-actions").textContent).not.toMatch(
        /Loading/,
      ),
    );

    const panel = screen.getByTestId("vehicle-cost-actions");
    expect(panel.textContent).toContain("Schedule inspection");
    expect(panel.textContent).toContain("Repeat repair");
    expect(panel.textContent).toContain("2026-10");
    expect(within(panel).getByText("You")).toBeInTheDocument();

    // Request had vehicleId query param.
    const url = new URL(String(mock.mock.calls[0][0]));
    expect(url.pathname).toBe("/api/v1/fleet-intelligence/cost-actions");
    expect(url.searchParams.get("vehicleId")).toBe("MRDN0000000000008");
  });

  it("shows empty state when no actions recorded", async () => {
    mock.mockImplementation(() => json({ data: [] }));

    renderTab();

    await waitFor(() =>
      expect(screen.getByTestId("vehicle-cost-actions").textContent).not.toMatch(
        /Loading/,
      ),
    );
    expect(screen.getByTestId("vehicle-cost-actions").textContent).toContain(
      "No cost actions recorded",
    );
  });

  it("shows Unavailable when the request fails", async () => {
    mock.mockImplementation(() => json({ error: "Internal error" }, 500));

    renderTab();

    await waitFor(() =>
      expect(screen.getByTestId("vehicle-cost-actions").textContent).not.toMatch(
        /Loading/,
      ),
    );
    expect(
      within(screen.getByTestId("vehicle-cost-actions")).getByText("Unavailable"),
    ).toBeInTheDocument();
  });

  it("never shows a zero for a missing field", async () => {
    mock.mockImplementation(() => json({ data: [ACTION_ROW] }));

    renderTab();

    await waitFor(() =>
      expect(screen.getByTestId("vehicle-cost-actions").textContent).not.toMatch(
        /Loading/,
      ),
    );
    // Recorded panel exists and no raw $0 digits appear.
    expect(screen.getByTestId("vehicle-cost-actions").textContent).not.toMatch(
      /\$0(?:\.0+)?(?!\d)/,
    );
  });
});




// ── issues/2026-10-09-vehicle-cost-tab/ : Monthly maintenance panel ──

const SERIES_BODY = {
  summary: { totalVehicles: 1 },
  series: [
    { yearMonth: "2026-07", maintenanceCost: 120.0, provenance: "simulated" },
    { yearMonth: "2026-08", maintenanceCost: 95.5, provenance: "simulated" },
    { yearMonth: "2026-09", maintenanceCost: 210.25, provenance: "simulated" },
  ],
  computedAt: "2026-10-01T00:00:00Z",
};

/** Route the mock by URL so both panels get the right body. */
function serveByUrl(perUrl: Record<string, { status?: number; body: unknown }>) {
  mock.mockImplementation((input: unknown) => {
    const s = input == null ? "" : String(input);
    if (!s || s === "undefined") {
      // React strict mode or MemoryRouter can trigger a stray fetch call with
      // no input during the double-mount sequence; return a benign 404 rather
      // than throwing — the component's effect will issue a real fetch next
      // tick with the proper URL.
      return json({ error: "no_input" }, 404);
    }
    let u: URL;
    try {
      u = new URL(s);
    } catch {
      return json({ error: "bad_url" }, 400);
    }
    const key = u.pathname.startsWith("/api/v1/fleet-intelligence/lifecycle/")
      ? "/api/v1/fleet-intelligence/lifecycle"
      : u.pathname;
    const r = perUrl[key];
    if (!r) return Promise.reject(new Error(`unexpected ${u.pathname}`));
    return json(r.body, r.status ?? 200);
  });
}

describe("VehicleCostTab — Monthly Maintenance from /lifecycle (issues/2026-10-09-vehicle-cost-tab/)", () => {
  it("renders KPIs and a monthly row from series[]", async () => {
    serveByUrl({
      "/api/v1/fleet-intelligence/cost-actions": { body: { data: [] } },
      "/api/v1/fleet-intelligence/lifecycle": { body: SERIES_BODY },
    });
    renderTab();

    await waitFor(() =>
      expect(screen.getByTestId("vehicle-cost-series").textContent).not.toMatch(/Loading/),
    );

    // Latest month is the newest point in the series (2026-09, $210.25).
    expect(screen.getByTestId("vcost-latest").textContent).toContain("$210.25");
    // 12-month total = 120 + 95.5 + 210.25 = $425.75
    expect(screen.getByTestId("vcost-total").textContent).toContain("$425.75");

    // Table rows cover each month in the series — the "July 2026 row" is readable.
    const panel = screen.getByTestId("vehicle-cost-series");
    expect(panel.textContent).toContain("2026-07");
    expect(panel.textContent).toContain("2026-08");
    expect(panel.textContent).toContain("2026-09");
  });

  it("placeholder prose is gone — replaced by the real series panel", async () => {
    serveByUrl({
      "/api/v1/fleet-intelligence/cost-actions": { body: { data: [] } },
      "/api/v1/fleet-intelligence/lifecycle": { body: SERIES_BODY },
    });
    renderTab();

    await waitFor(() =>
      expect(screen.getByTestId("vehicle-cost-series").textContent).not.toMatch(/Loading/),
    );
    // The old placeholder sentence that said the breakdown is "available once
    // the fleet-intelligence cost endpoint supports vehicle-level grouping" is
    // gone; its FI endpoint already exists and is what we read here.
    expect(document.body.textContent).not.toMatch(
      /Per-vehicle cost breakdown is available once/,
    );
  });

  it("series endpoint 404 → Unavailable with NO_DATA_REASON, not an error", async () => {
    serveByUrl({
      "/api/v1/fleet-intelligence/cost-actions": { body: { data: [] } },
      "/api/v1/fleet-intelligence/lifecycle": { status: 404, body: { error: "No cost history" } },
    });
    renderTab();

    await waitFor(() =>
      expect(screen.getByTestId("vehicle-cost-series").textContent).not.toMatch(/Loading/),
    );
    expect(screen.getByTestId("vehicle-cost-series").textContent).toContain("Unavailable");
  });

  it("accepts vehicleIdProp when mounted as a tab (not via route params)", async () => {
    serveByUrl({
      "/api/v1/fleet-intelligence/cost-actions": { body: { data: [] } },
      "/api/v1/fleet-intelligence/lifecycle": { body: SERIES_BODY },
    });
    // Mount WITHOUT a vehicleId route param; drive from the prop.
    render(
      <MemoryRouter>
        <VehicleCostTab vehicleIdProp="VEH-FROM-PROP" />
      </MemoryRouter>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("vehicle-cost-series").textContent).not.toMatch(/Loading/),
    );
    // The actions and lifecycle reads both used VEH-FROM-PROP.
    const calls = mock.mock.calls.map((c) => String(c[0]));
    expect(calls.some((u) => u.includes("vehicleId=VEH-FROM-PROP"))).toBe(true);
    expect(calls.some((u) => u.includes("/lifecycle/VEH-FROM-PROP"))).toBe(true);
  });
});
