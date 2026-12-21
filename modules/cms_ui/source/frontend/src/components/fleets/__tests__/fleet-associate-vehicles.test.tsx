// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Fleet Details' Associate Vehicles adds vehicles to the fleet (issue
// 2026-10-03-associate-vehicles-writes-nothing). It used to POST to a route main_api answered with a
// 200 stub that wrote nothing, and it listed only vehicles with no fleet (none in staging).
// - It lists the vehicles the caller can see that aren't in this fleet, with their current fleet.
// - It adds each one with the vehicle update route (the same request as Move to fleet).
// - It reports success only when every request succeeded, names each vehicle that wasn't added
//   with the server's reason, and shows a failed list load as a failure.
// - It shows to the same roles as Move to fleet: platform admins, and fleet operators who hold this
//   fleet. The separate Associate Vehicles page is gone.

import React from "react";
import { existsSync, readdirSync, readFileSync, statSync } from "fs";
import { join, resolve } from "path";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Roles as useUserRole builds them (canWrite = admin, operator or engineer).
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
import { addVehiclesToFleet, pageReload } from "../fleet-management/associateVehicles";

const FLEET = "flt-cs-demo-001";
const API = "https://api.example.com/";
const VEHICLES = [
  { vehicleId: "VEH-IN", vin: "VIN-IN-THIS-FLEET", fleetId: FLEET, status: "ACTIVE" },
  { vehicleId: "VEH-OTHER", vin: "VIN-IN-OTHER-FLEET", fleetId: "FLEET-OTHER", status: "ACTIVE" },
  { vehicleId: "VEH-NONE", vin: "VIN-NO-FLEET", status: "ACTIVE" },
];

const json = (body: unknown, status = 200) => Promise.resolve(new Response(JSON.stringify(body), { status }));
type PutAnswer = (vehicleId: string) => Promise<Response>;

/** authFetch: the vehicle list, then PUT /api/v1/vehicles/{id} answered by `put`. Anything else fails the test. */
function api(put: PutAnswer = () => json({ vehicle: {} }), list: () => Promise<Response> = () => json({ vehicles: VEHICLES, total: 3 })) {
  authFetch.mockImplementation((url: string, init?: RequestInit) => {
    if (!init?.method && url === `${API}api/v1/vehicles?limit=1000`) return list();
    const m = url.match(/^https:\/\/api\.example\.com\/api\/v1\/vehicles\/([^/?]+)$/);
    if (init?.method === "PUT" && m) return put(decodeURIComponent(m[1]));
    return Promise.reject(new Error(`unexpected request ${init?.method || "GET"} ${url}`));
  });
}
const puts = () => authFetch.mock.calls.filter(([, i]) => i?.method === "PUT");

let reload: { mockRestore: () => void } & ReturnType<typeof vi.fn>;
beforeEach(() => {
  role.current = ROLES.admin;
  authFetch.mockReset();
  reload = vi.spyOn(pageReload, "run").mockImplementation(() => {}) as unknown as typeof reload;
  // The fleet's own vehicle table (not the modal) reads through fetch.
  globalThis.fetch = vi.fn(() => json({ vehicles: [], totalCount: 0 })) as unknown as typeof fetch;
});
afterEach(() => reload.mockRestore());

/** As FleetDetailsPage renders it, which owns the table's loading flag. */
function TableAsThePageRendersIt() {
  const [loading, setLoading] = React.useState(true);
  return <FleetVehiclesTable fleetId={FLEET} vehiclesLoading={loading} setVehiclesLoading={setLoading} />;
}

function renderTable() {
  return render(
    <MemoryRouter>
      <TableAsThePageRendersIt />
    </MemoryRouter>,
  );
}

async function openModal() {
  fireEvent.click(await screen.findByRole("button", { name: "Associate Vehicles" }));
  return screen.findByRole("dialog");
}

function select(dialog: HTMLElement, vin: string) {
  fireEvent.click(within(within(dialog).getByText(vin).closest("tr")!).getByRole("checkbox"));
}

describe("Associate Vehicles on Fleet Details", () => {
  it("lists the vehicles not in this fleet, with their current fleet", async () => {
    api();
    renderTable();
    const dialog = await openModal();
    expect(await within(dialog).findByText("VIN-IN-OTHER-FLEET")).toBeInTheDocument();
    const other = within(dialog).getByText("VIN-IN-OTHER-FLEET").closest("tr")!;
    expect(within(other).getByText("FLEET-OTHER")).toBeInTheDocument();
    const none = within(dialog).getByText("VIN-NO-FLEET").closest("tr")!;
    expect(within(none).getByText("None")).toBeInTheDocument();
    expect(within(dialog).queryByText("VIN-IN-THIS-FLEET")).toBeNull();
    expect(within(dialog).getByText(/adding a vehicle that is in another fleet moves it out of that fleet/i)).toBeInTheDocument();
  });

  it("adds each selected vehicle with the vehicle update route, then reloads", async () => {
    api();
    renderTable();
    const dialog = await openModal();
    await within(dialog).findByText("VIN-IN-OTHER-FLEET");
    select(dialog, "VIN-IN-OTHER-FLEET");
    select(dialog, "VIN-NO-FLEET");
    fireEvent.click(within(dialog).getByRole("button", { name: "Add 2 vehicles to this fleet" }));
    await waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
    expect(puts().map(([u]) => u).sort()).toEqual([`${API}api/v1/vehicles/VEH-NONE`, `${API}api/v1/vehicles/VEH-OTHER`]);
    for (const [, init] of puts()) expect(JSON.parse(String(init!.body))).toEqual({ entry: { fleetId: FLEET } });
    expect(authFetch.mock.calls.some(([u]) => String(u).includes("associate-vehicles"))).toBe(false);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("names each vehicle that wasn't added, with the server's reason, and doesn't report success", async () => {
    api((id) => (id === "VEH-OTHER" ? json({ error: "Access denied to the target fleet" }, 403) : json({ vehicle: {} })));
    renderTable();
    const dialog = await openModal();
    await within(dialog).findByText("VIN-IN-OTHER-FLEET");
    select(dialog, "VIN-IN-OTHER-FLEET");
    select(dialog, "VIN-NO-FLEET");
    fireEvent.click(within(dialog).getByRole("button", { name: "Add 2 vehicles to this fleet" }));
    const result = await within(dialog).findByTestId("associate-result");
    expect(result).toHaveTextContent("Added 1 of 2 vehicles.");
    expect(result).toHaveTextContent("VIN-IN-OTHER-FLEET: Access denied to the target fleet");
    expect(result).not.toHaveTextContent("VIN-NO-FLEET");
    // The added vehicle leaves the list; the one that wasn't stays, still selected.
    expect(within(dialog).queryByText("VIN-NO-FLEET")).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Add 1 vehicle to this fleet" })).toBeEnabled();
    expect(reload).not.toHaveBeenCalled();
    // Closing re-reads the page, because one vehicle did move.
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("says none were added when every request fails, and closing doesn't reload", async () => {
    api(() => json({ error: "boom" }, 500));
    renderTable();
    const dialog = await openModal();
    await within(dialog).findByText("VIN-NO-FLEET");
    select(dialog, "VIN-NO-FLEET");
    fireEvent.click(within(dialog).getByRole("button", { name: "Add 1 vehicle to this fleet" }));
    const result = await within(dialog).findByTestId("associate-result");
    expect(result).toHaveTextContent("No vehicles were added.");
    expect(result).toHaveTextContent("VIN-NO-FLEET: boom");
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    expect(reload).not.toHaveBeenCalled();
  });

  it("shows a failed vehicle list as a failure, not as an empty list", async () => {
    api(undefined, () => json({ error: "nope" }, 500));
    renderTable();
    const dialog = await openModal();
    expect(await within(dialog).findByTestId("associate-load-error")).toHaveTextContent("Vehicles couldn't be loaded (HTTP 500).");
    expect(within(dialog).queryByText(/already in this fleet/i)).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Add 0 vehicles to this fleet" })).toBeDisabled();
  });

  it.each([
    ["the API can't be reached", () => Promise.reject(new TypeError("offline")), "the API couldn't be reached"],
    ["the answer isn't JSON", () => Promise.resolve(new Response("<html>", { status: 200 })), "the response wasn't readable"],
    ["the answer has no vehicle list", () => json({ items: [] }), "the response had no vehicle list"],
  ] as const)("shows a failed list load as a failure when %s", async (_why, list, message) => {
    api(undefined, list as () => Promise<Response>);
    renderTable();
    const dialog = await openModal();
    expect(await within(dialog).findByTestId("associate-load-error")).toHaveTextContent(message);
    expect(within(dialog).queryByText(/already in this fleet/i)).toBeNull();
  });

  it("says when the server has more vehicles than one list request returns", async () => {
    api(undefined, () => json({ vehicles: VEHICLES, total: 1200 }));
    renderTable();
    const dialog = await openModal();
    expect(await within(dialog).findByText("Only the first 3 of 1200 vehicles were loaded.")).toBeInTheDocument();
  });

  it("ignores a vehicle list that arrives after the modal was closed and opened again", async () => {
    let first!: (r: Response) => void;
    const firstList = new Promise<Response>((r) => (first = r));
    let calls = 0;
    api(undefined, () => (++calls === 1 ? firstList : json({ vehicles: [VEHICLES[2]], total: 1 })));
    renderTable();
    let dialog = await openModal();
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    dialog = await openModal();
    await within(dialog).findByText("VIN-NO-FLEET");
    first(new Response(JSON.stringify({ vehicles: VEHICLES, total: 3 }), { status: 200 }));
    await new Promise((r) => setTimeout(r, 50));
    expect(within(dialog).queryByText("VIN-IN-OTHER-FLEET")).toBeNull();
    expect(within(dialog).getByText("VIN-NO-FLEET")).toBeInTheDocument();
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
    expect(!!screen.queryByRole("button", { name: "Associate Vehicles" })).toBe(shown);
  });

  it("can't be closed while vehicles are being added, so the results land in it", async () => {
    let answer!: (r: Response) => void;
    api(() => new Promise<Response>((r) => (answer = r)));
    renderTable();
    const dialog = await openModal();
    await within(dialog).findByText("VIN-NO-FLEET");
    select(dialog, "VIN-NO-FLEET");
    fireEvent.click(within(dialog).getByRole("button", { name: "Add 1 vehicle to this fleet" }));
    await waitFor(() => expect(puts()).toHaveLength(1));
    // The X button; Esc and an outside click call the same onDismiss.
    fireEvent.click(within(dialog).getByRole("button", { name: "Close dialog" }));
    expect(screen.getByRole("dialog")).toBe(dialog);
    answer(new Response(JSON.stringify({ error: "Access denied to the target fleet" }), { status: 403 }));
    expect(await within(dialog).findByTestId("associate-result")).toHaveTextContent("VIN-NO-FLEET: Access denied to the target fleet");
  });
});

describe("addVehiclesToFleet", () => {
  it("reports a vehicle as added only on a 2xx, keeps the request order, sends each id once", async () => {
    api((id) =>
      id === "B" ? json({ message: "Vehicle B not found" }, 404) : id === "C" ? Promise.reject(new TypeError("offline")) : json({}),
    );
    const r = await addVehiclesToFleet(FLEET, ["A", "B", "C", "A", "D"]);
    expect(r.added).toEqual(["A", "D"]);
    expect(r.failed).toEqual([
      { vehicleId: "B", reason: "Vehicle B not found" },
      { vehicleId: "C", reason: "The API couldn't be reached." },
    ]);
    expect(puts()).toHaveLength(4);
  });
});

describe("the separate Associate Vehicles page", () => {
  const SRC = resolve(__dirname, "../../..");
  const files = (dir: string): string[] =>
    readdirSync(dir).flatMap((f) => {
      const p = join(dir, f);
      return statSync(p).isDirectory() ? (f === "node_modules" ? [] : files(p)) : /\.(ts|tsx)$/.test(f) ? [p] : [];
    });

  it("is gone, and nothing sends the stubbed request", () => {
    expect(existsSync(join(SRC, "components/fleets/associate-vehicles"))).toBe(false);
    expect(readFileSync(join(SRC, "utils/constants.ts"), "utf8")).not.toMatch(/FLEET_ASSOCIATE_VEHICLES|associate-vehicles/);
    const callers = files(SRC).filter(
      (p) => !p.includes("__tests__") && /fleets\/associate-vehicles['"`]/.test(readFileSync(p, "utf8")),
    );
    expect(callers).toEqual([]);
  });
});
