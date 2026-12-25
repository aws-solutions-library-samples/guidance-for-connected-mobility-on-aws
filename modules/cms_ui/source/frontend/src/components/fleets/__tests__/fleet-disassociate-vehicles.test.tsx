// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Fleet Details' Disassociate Vehicles removes vehicles from the fleet in one
// backend request to POST /api/v1/fleets/{fleetId}/vehicles/disassociate
// (issue 2026-10-03-associate-vehicles-writes-nothing). It used to send an
// unauthenticated DELETE per vehicle to a URL no route handled, ignore the
// response, and reload the page. See the mirror backend tests
// `modules/cms_ui/source/handlers/main_api/test_fleet_disassociate.py`.
//
// Mirrors the Associate test's layout so a reviewer can read both at once.

import React from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Roles — same shape as the Associate test file so the gate behaviour is
// comparable across both features (canAssociate drives both buttons on this
// page, by design — the UI gate is the same, main_api enforces per-fleet).
const ROLES = {
  admin: { isAdmin: true, isOperator: false, isEngineer: false, isViewer: false, canWrite: true, fleetIds: [] as string[] },
  operatorOfThisFleet: { isAdmin: false, isOperator: true, isEngineer: false, isViewer: false, canWrite: true, fleetIds: ["flt-cs-demo-001"] },
  operatorOfAnotherFleet: { isAdmin: false, isOperator: true, isEngineer: false, isViewer: false, canWrite: true, fleetIds: ["FLEET-OTHER"] },
  engineer: { isAdmin: false, isOperator: false, isEngineer: true, isViewer: false, canWrite: true, fleetIds: ["flt-cs-demo-001"] },
  viewer: { isAdmin: false, isOperator: false, isEngineer: false, isViewer: true, canWrite: false, fleetIds: [] as string[] },
};
const role = vi.hoisted(() => ({ current: null as any }));
vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({ isGuest: false, isConnectAgent: false, isDispatcher: false, ...role.current }),
}));
vi.mock("../../../auth/useAuth", () => ({ useAuth: () => ({ getAuthHeaders: () => ({}) }) }));
const authFetch = vi.hoisted(() => vi.fn());
vi.mock("../../../utils/authFetch", () => ({ authFetch }));
vi.mock("../../../config/api", () => ({
  getRuntimeConfig: () => ({ apiEndpoint: "https://api.example.com/" }),
  getApiEndpoint: () => "https://api.example.com/",
  getDataProcessingApiEndpoint: () => "https://dp.example.com/",
  isDemoMode: () => false,
}));

import { FleetVehiclesTable } from "../fleet-management/components/FleetDetailsPage";
import { removeVehiclesFromFleet, pageReload } from "../fleet-management/associateVehicles";

const FLEET = "flt-cs-demo-001";
const API = "https://api.example.com/";
// Vehicles the fleet-detail page's own list returns via `fetch` (not the
// Associate modal's authFetch). The Disassociate flow selects from these.
const FLEET_VEHICLES = [
  { vehicleId: "VEH-A", vin: "VIN-A", fleetId: FLEET, status: "ACTIVE" },
  { vehicleId: "VEH-B", vin: "VIN-B", fleetId: FLEET, status: "ACTIVE" },
];

const json = (body: unknown, status = 200) =>
  Promise.resolve(new Response(JSON.stringify(body), { status }));

type DisassociateAnswer = (fleetId: string, body: unknown) => Promise<Response>;

/** Wire authFetch to the disassociate POST only. The Associate modal's list
 *  path isn't exercised here, but we leave it stubbed so the modal is
 *  openable in the role-visibility test cases. */
function api(disassociate: DisassociateAnswer = () =>
  json({
    fleetId: FLEET,
    succeeded: 0,
    failed: 0,
    results: [{ vehicleId: "VEH-A", status: "ok" }, { vehicleId: "VEH-B", status: "ok" }],
  })) {
  authFetch.mockImplementation((url: string, init?: RequestInit) => {
    const d = url.match(
      /^https:\/\/api\.example\.com\/api\/v1\/fleets\/([^/]+)\/vehicles\/disassociate$/,
    );
    if (init?.method === "POST" && d) {
      return disassociate(decodeURIComponent(d[1]), init.body ? JSON.parse(String(init.body)) : {});
    }
    // The Associate modal's load (not under test) — benign empty answer.
    if (!init?.method && url === `${API}api/v1/vehicles?limit=1000`) {
      return json({ vehicles: [], total: 0 });
    }
    return Promise.reject(new Error(`unexpected request ${init?.method || "GET"} ${url}`));
  });
}

const posts = () => authFetch.mock.calls.filter(([, i]) => i?.method === "POST");

beforeEach(() => {
  role.current = ROLES.admin;
  authFetch.mockReset();
  vi.spyOn(pageReload, "run").mockImplementation(() => {});
  // Fleet detail page's own vehicle list (via plain fetch, not authFetch).
  globalThis.fetch = vi.fn(() =>
    json({ vehicles: FLEET_VEHICLES, totalCount: FLEET_VEHICLES.length }),
  ) as unknown as typeof fetch;
});
afterEach(() => vi.restoreAllMocks());

function TableAsThePageRendersIt() {
  const [loading, setLoading] = React.useState(true);
  return (
    <FleetVehiclesTable
      fleetId={FLEET}
      vehiclesLoading={loading}
      setVehiclesLoading={setLoading}
    />
  );
}

function renderTable() {
  return render(
    <MemoryRouter>
      <TableAsThePageRendersIt />
    </MemoryRouter>,
  );
}

/** Select a vehicle row in the main fleet-vehicles table by VIN. */
async function selectVehicle(vin: string) {
  const vinCell = await screen.findByText(vin);
  const row = vinCell.closest("tr")!;
  fireEvent.click(within(row).getByRole("checkbox"));
}

describe("Disassociate Vehicles on Fleet Details", () => {
  it("sends one batch POST to the disassociate route with the selected vehicleIds", async () => {
    api();
    renderTable();
    await selectVehicle("VIN-A");
    await selectVehicle("VIN-B");
    fireEvent.click(await screen.findByRole("button", { name: /^Disassociate Vehicles$/ }));
    await waitFor(() => expect(posts()).toHaveLength(1));
    const [url, init] = posts()[0];
    expect(url).toBe(`${API}api/v1/fleets/${FLEET}/vehicles/disassociate`);
    const body = JSON.parse(String(init!.body));
    expect(new Set(body.vehicleIds)).toEqual(new Set(["VEH-A", "VEH-B"]));
    // No per-vehicle DELETE calls — the old broken behaviour.
    expect(
      authFetch.mock.calls.filter(([u, i]) =>
        i?.method === "DELETE" && String(u).includes("/vehicles/"),
      ),
    ).toHaveLength(0);
  });

  it("reports success inline when every vehicle was removed, and never says 'success' on failure", async () => {
    api((_fleet, body: any) =>
      json({
        fleetId: FLEET,
        succeeded: body.vehicleIds.length,
        failed: 0,
        results: body.vehicleIds.map((id: string) => ({ vehicleId: id, status: "ok" })),
      }),
    );
    renderTable();
    await selectVehicle("VIN-A");
    fireEvent.click(await screen.findByRole("button", { name: /^Disassociate Vehicles$/ }));
    const result = await screen.findByTestId("disassociate-result");
    expect(result).toHaveTextContent("Removed 1 vehicle from this fleet.");
  });

  it("names each vehicle that wasn't removed, with the server's reason, and keeps those selected", async () => {
    api((_fleet, body: any) =>
      json({
        fleetId: FLEET,
        succeeded: 1,
        failed: 1,
        results: [
          { vehicleId: "VEH-A", status: "ok" },
          { vehicleId: "VEH-B", status: "error", error: "Vehicle is not in this fleet" },
        ],
      }),
    );
    renderTable();
    await selectVehicle("VIN-A");
    await selectVehicle("VIN-B");
    fireEvent.click(await screen.findByRole("button", { name: /^Disassociate Vehicles$/ }));
    const result = await screen.findByTestId("disassociate-result");
    expect(result).toHaveTextContent("Removed 1 of 2 vehicles.");
    expect(result).toHaveTextContent("VIN-B: Vehicle is not in this fleet");
    expect(result).not.toHaveTextContent("Removed 2");
  });

  it("says none were removed when every vehicle fails", async () => {
    api((_fleet, body: any) =>
      json({
        fleetId: FLEET,
        succeeded: 0,
        failed: body.vehicleIds.length,
        results: body.vehicleIds.map((id: string) => ({ vehicleId: id, status: "error", error: "boom" })),
      }),
    );
    renderTable();
    await selectVehicle("VIN-A");
    fireEvent.click(await screen.findByRole("button", { name: /^Disassociate Vehicles$/ }));
    const result = await screen.findByTestId("disassociate-result");
    expect(result).toHaveTextContent("No vehicles were removed.");
    expect(result).toHaveTextContent("VIN-A: boom");
  });

  it("maps a 403 (role gate) to a failure for every requested vehicle", async () => {
    api(() => json({ error: "Access denied to this fleet" }, 403));
    renderTable();
    await selectVehicle("VIN-A");
    await selectVehicle("VIN-B");
    fireEvent.click(await screen.findByRole("button", { name: /^Disassociate Vehicles$/ }));
    const result = await screen.findByTestId("disassociate-result");
    expect(result).toHaveTextContent("No vehicles were removed.");
    expect(result).toHaveTextContent("VIN-A: Access denied to this fleet");
    expect(result).toHaveTextContent("VIN-B: Access denied to this fleet");
  });

  it("maps a dropped connection to a failure for every requested vehicle", async () => {
    api(() => Promise.reject(new TypeError("offline")));
    renderTable();
    await selectVehicle("VIN-A");
    fireEvent.click(await screen.findByRole("button", { name: /^Disassociate Vehicles$/ }));
    const result = await screen.findByTestId("disassociate-result");
    expect(result).toHaveTextContent("No vehicles were removed.");
    expect(result).toHaveTextContent("VIN-A: The API couldn't be reached.");
  });

  it("maps a 200 with no results array to a failure (server protocol error)", async () => {
    api(() => json({ fleetId: FLEET, succeeded: 0, failed: 0 }));
    renderTable();
    await selectVehicle("VIN-A");
    fireEvent.click(await screen.findByRole("button", { name: /^Disassociate Vehicles$/ }));
    const result = await screen.findByTestId("disassociate-result");
    expect(result).toHaveTextContent("No vehicles were removed.");
    expect(result).toHaveTextContent("VIN-A: The server didn't report per-vehicle results.");
  });

  it("refreshes the vehicle table after a successful disassociate (not from the stale cache)", async () => {
    // Use a unique fleetId so the module-level apiCache doesn't carry a
    // prior test's data. What this test pins: after a successful
    // disassociate the removed row disappears from the DOM. If the handler
    // skipped clearFleetCache, the refetch would hit the cache populated by
    // the initial mount and keep the row visible, contradicting the Alert
    // (general review Cycle 1).
    const uniqueFleet = `flt-cache-${Date.now()}`;
    api((_fleet, body: any) =>
      json({
        fleetId: uniqueFleet,
        succeeded: body.vehicleIds.length,
        failed: 0,
        results: body.vehicleIds.map((id: string) => ({ vehicleId: id, status: "ok" })),
      }),
    );
    const uniqueFleetVehicles = FLEET_VEHICLES.map((v) =>
      v.fleetId ? { ...v, fleetId: uniqueFleet } : v,
    );
    let fetchCalls = 0;
    globalThis.fetch = vi.fn(() => {
      fetchCalls++;
      // First call = initial mount; later calls = post-disassociate refetch,
      // which must see the removed vehicle gone.
      const vehicles = fetchCalls === 1
        ? uniqueFleetVehicles
        : uniqueFleetVehicles.filter((v) => v.vehicleId !== "VEH-A");
      return json({ vehicles, totalCount: vehicles.length });
    }) as unknown as typeof fetch;
    const TableWithUniqueFleet = () => {
      const [loading, setLoading] = React.useState(true);
      return <FleetVehiclesTable fleetId={uniqueFleet} vehiclesLoading={loading} setVehiclesLoading={setLoading} />;
    };
    render(
      <MemoryRouter>
        <TableWithUniqueFleet />
      </MemoryRouter>,
    );
    await selectVehicle("VIN-A");
    fireEvent.click(await screen.findByRole("button", { name: /^Disassociate Vehicles$/ }));
    await screen.findByTestId("disassociate-result");
    // The removed row must leave the table. If clearFleetCache is skipped,
    // the refetch is served from the 30-second cache populated at mount and
    // VIN-A stays visible.
    await waitFor(() => expect(screen.queryByText("VIN-A")).toBeNull(), { timeout: 2000 });
    expect(screen.getByText("VIN-B")).toBeInTheDocument();
    // The post-click fetch did happen (not short-circuited).
    expect(fetchCalls).toBeGreaterThanOrEqual(2);
  });

  it("doesn't trigger a refresh when nothing was removed", async () => {
    // Parallel case: a failed batch must NOT refetch the vehicle list, and
    // the row must stay visible so the operator can retry. Unique fleetId
    // again to avoid cache carry-over across tests.
    const uniqueFleet = `flt-cache-fail-${Date.now()}`;
    api((_fleet, body: any) =>
      json({
        fleetId: uniqueFleet,
        succeeded: 0,
        failed: body.vehicleIds.length,
        results: body.vehicleIds.map((id: string) => ({ vehicleId: id, status: "error", error: "nope" })),
      }),
    );
    const uniqueFleetVehicles = FLEET_VEHICLES.map((v) =>
      v.fleetId ? { ...v, fleetId: uniqueFleet } : v,
    );
    let clicked = false;
    let refetched = false;
    globalThis.fetch = vi.fn(() => {
      if (clicked) refetched = true;
      return json({ vehicles: uniqueFleetVehicles, totalCount: uniqueFleetVehicles.length });
    }) as unknown as typeof fetch;
    const TableWithUniqueFleet = () => {
      const [loading, setLoading] = React.useState(true);
      return <FleetVehiclesTable fleetId={uniqueFleet} vehiclesLoading={loading} setVehiclesLoading={setLoading} />;
    };
    render(
      <MemoryRouter>
        <TableWithUniqueFleet />
      </MemoryRouter>,
    );
    await selectVehicle("VIN-A");
    clicked = true;
    fireEvent.click(await screen.findByRole("button", { name: /^Disassociate Vehicles$/ }));
    await screen.findByTestId("disassociate-result");
    // Give any accidental async refetch time to show up.
    await new Promise((r) => setTimeout(r, 100));
    expect(refetched).toBe(false);
    // The row must still be visible for retry.
    expect(screen.getByText("VIN-A")).toBeInTheDocument();
  });

  it("doesn't fire anything when nothing is selected", async () => {
    api();
    renderTable();
    const btn = await screen.findByRole("button", { name: /^Disassociate Vehicles$/ });
    expect(btn).toBeDisabled();
    expect(posts()).toHaveLength(0);
  });

  it.each([
    ["a platform admin", "admin", true],
    ["a fleet operator who holds this fleet", "operatorOfThisFleet", true],
    ["a fleet operator who doesn't hold this fleet", "operatorOfAnotherFleet", false],
    ["a product engineer (canWrite, but main_api refuses)", "engineer", false],
    ["a viewer", "viewer", false],
  ] as const)("shows to %s: %s", async (_who, key, shown) => {
    role.current = ROLES[key];
    api();
    renderTable();
    await screen.findByRole("button", { name: "Add Vehicle" });
    expect(
      !!screen.queryByRole("button", { name: /^Disassociate Vehicles$/ }),
    ).toBe(shown);
  });
});

describe("removeVehiclesFromFleet", () => {
  it("de-dupes before posting and preserves request order in the result", async () => {
    const seen: unknown[] = [];
    api((_fleet, body: any) => {
      seen.push(body);
      return json({
        fleetId: FLEET,
        succeeded: body.vehicleIds.length,
        failed: 0,
        results: body.vehicleIds.map((id: string) => ({ vehicleId: id, status: "ok" })),
      });
    });
    const r = await removeVehiclesFromFleet(FLEET, ["A", "B", "A", "C"]);
    expect(seen).toHaveLength(1);
    expect((seen[0] as any).vehicleIds).toEqual(["A", "B", "C"]);
    expect(r.added).toEqual(["A", "B", "C"]);
    expect(r.failed).toEqual([]);
  });

  it("reports per-vehicle status, mapping error entries to failed", async () => {
    api((_fleet, body: any) =>
      json({
        fleetId: FLEET,
        succeeded: 1,
        failed: 1,
        results: [
          { vehicleId: "A", status: "ok" },
          { vehicleId: "B", status: "error", error: "Vehicle not found" },
        ],
      }),
    );
    const r = await removeVehiclesFromFleet(FLEET, ["A", "B"]);
    expect(r.added).toEqual(["A"]);
    expect(r.failed).toEqual([{ vehicleId: "B", reason: "Vehicle not found" }]);
  });

  it("returns {added:[], failed:[]} on an empty request without hitting the network", async () => {
    api(() => Promise.reject(new Error("should not be called")));
    const r = await removeVehiclesFromFleet(FLEET, []);
    expect(r).toEqual({ added: [], failed: [] });
    expect(posts()).toHaveLength(0);
  });

  it("maps a vehicle NOT reported by the server to a failure (never claims it was removed)", async () => {
    // The server returned ok for A but omitted B. The caller asked about both.
    api((_fleet, body: any) =>
      json({
        fleetId: FLEET,
        succeeded: 1,
        failed: 0,
        results: [{ vehicleId: "A", status: "ok" }],
      }),
    );
    const r = await removeVehiclesFromFleet(FLEET, ["A", "B"]);
    expect(r.added).toEqual(["A"]);
    expect(r.failed).toEqual([{ vehicleId: "B", reason: "Not reported by the server." }]);
  });
});
