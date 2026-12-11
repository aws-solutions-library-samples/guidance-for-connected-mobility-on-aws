// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The CMS Vehicles page end to end (Content → VehiclesPage → VehiclesTable) with a mocked
// authFetch: a failed load shows "Couldn't load vehicles" with Retry, never "No vehicles",
// and Retry repeats the same request.
// issues/2026-10-28-vehicle-tables-match-across-portals/ (review cycle 2, W2).

import React from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

vi.mock("@/config/api", () => ({
  getRuntimeConfig: () => ({ apiEndpoint: "https://api.example.invalid/" }),
  isDemoMode: () => false,
}));
vi.mock("@/utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: true, isOperator: false, isViewer: false, isGuest: false, isConnectAgent: false,
    isEngineer: false, isDispatcher: false, canWrite: true, fleetIds: [],
  }),
}));
vi.mock("../components/VehicleMapView", () => ({ default: () => <div /> }));
vi.mock("../components/vehicle-dashboard/VehicleDashboardView", () => ({ default: () => <div /> }));

import { authFetch } from "@/utils/authFetch";
import { FleetFilterProvider } from "@/components/fleet-filter/FleetFilter";
import { Content } from "../content";

const mockFetch = vi.mocked(authFetch);

const ROW = (n: number) => ({
  vehicleId: `VEH-${n}`, vin: `MRDN00000000000${String(n).padStart(2, "0")}`,
  make: "Meridian", model: "Azimuth", year: 2025, status: "active",
});
const ok = (body: unknown) => ({ ok: true, status: 200, json: async () => body }) as unknown as Response;
const fail = (status: number) => ({ ok: false, status, json: async () => ({ error: "boom" }) }) as unknown as Response;

/** Routes the fleets call to an empty list and vehicle-list calls to `vehicles` in order. */
function serve(...vehicles: Response[]) {
  const queue = [...vehicles];
  mockFetch.mockImplementation(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/api/v1/vehicles?")) {
      const next = queue.shift();
      if (!next) throw new Error(`unexpected vehicles call ${url}`);
      return next;
    }
    return ok({ fleets: [] });
  });
}

const vehicleCalls = () =>
  mockFetch.mock.calls.map((c) => String(c[0])).filter((u) => u.includes("/api/v1/vehicles?"));

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/vehicles/management"]}>
      <FleetFilterProvider>
        <Content />
      </FleetFilterProvider>
    </MemoryRouter>,
  );
}

const table = () => createWrapper().findTable()!;

afterEach(() => vi.resetAllMocks());

describe("Vehicles page: failed loads", () => {
  it("a failed first load shows the error; Retry repeats the request and a success clears it", async () => {
    serve(fail(500), ok({ vehicles: [ROW(1), ROW(2)], total: 2, totalPages: 1 }));
    renderPage();
    await waitFor(() => expect(screen.getByText("Couldn't load vehicles")).toBeTruthy());
    expect(screen.queryByText(/No vehicles/)).toBeNull();
    expect(screen.getByTestId("kpi-total").textContent).toBe("—");
    await act(async () => { screen.getByRole("button", { name: "Retry" }).click(); });
    await waitFor(() => expect(screen.getByText(ROW(1).vin)).toBeTruthy());
    const calls = vehicleCalls();
    expect(calls.length, "one load, one Retry").toBe(2);
    expect(calls[calls.length - 1]).toBe(calls[0]);
    expect(screen.queryByText("Couldn't load vehicles")).toBeNull();
  });

  it("a failed page change clears the rows, shows the error, keeps the pages; Retry refetches that page", async () => {
    serve(
      ok({ vehicles: [ROW(1), ROW(2)], total: 60, totalPages: 3 }),
      fail(503),
      ok({ vehicles: [ROW(26)], total: 60, totalPages: 3 }),
    );
    renderPage();
    await waitFor(() => expect(screen.getByText(ROW(1).vin)).toBeTruthy());
    await act(async () => { table().findPagination()!.findNextPageButton().click(); });
    await waitFor(() => expect(screen.getByText("Couldn't load vehicles")).toBeTruthy());
    expect(screen.queryByText(ROW(1).vin), "the previous page's rows must go").toBeNull();
    expect(table().findPagination()!.findPageNumbers().map((b) => b.getElement().textContent)).toEqual(["1", "2", "3"]);
    await act(async () => { screen.getByRole("button", { name: "Retry" }).click(); });
    await waitFor(() => expect(screen.getByText(ROW(26).vin)).toBeTruthy());
    const calls = vehicleCalls();
    expect(calls[calls.length - 1]).toContain("&page=2&");
    expect(calls[calls.length - 2]).toContain("&page=2&");
  });

  it("a failed search drops the previous query's pages, so no page leads to a false empty state", async () => {
    serve(
      ok({ vehicles: [ROW(1), ROW(2)], total: 60, totalPages: 3 }),
      fail(500),
    );
    renderPage();
    await waitFor(() => expect(screen.getByText(ROW(1).vin)).toBeTruthy());
    expect(table().findPagination()!.findPageNumbers().map((b) => b.getElement().textContent)).toEqual(["1", "2", "3"]);
    await act(async () => { table().findTextFilter()!.findInput().setInputValue("Azi"); });
    await waitFor(() => expect(screen.getByText("Couldn't load vehicles")).toBeTruthy(), { timeout: 3000 });
    expect(vehicleCalls()[1]).toContain("&search=Azi");
    expect(table().findPagination()!.findPageNumbers().map((b) => b.getElement().textContent)).toEqual(["1"]);
    expect(screen.queryByText(/No matches/)).toBeNull();
  });
});
