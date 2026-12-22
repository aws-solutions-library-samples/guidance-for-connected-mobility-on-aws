// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The CMS Vehicles table's filter, pagination, counter, preferences and states.
//
// Issue: issues/2026-10-28-vehicle-tables-match-across-portals/. The CS portal's Vehicles list
// now behaves the same way (its own test: modules/connected_services_ui/src/components/screens/
// vehicles/__tests__/VehiclesListView.test.tsx pins the same strings):
//   - the filter is the table's TextFilter, and its count is every match, not the page;
//   - Cloudscape Pagination over the server's pages;
//   - Preferences: page size 25/50/100 and a column chooser listing exactly the columns;
//   - header counter "(first-last of total total)", "(0)" when nothing matches;
//   - "Loading vehicles", "No vehicles", "No matches" + Clear filter.

import React from "react";
import { act, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, it, expect, vi } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

import VehiclesTable from "../vehicles-table";
import { FleetFilterProvider } from "@/components/fleet-filter/FleetFilter";

vi.mock("@/config/api", () => ({
  getRuntimeConfig: () => ({ apiEndpoint: "https://api.example.invalid/" }),
  isDemoMode: () => false,
}));
vi.mock("@/utils/authFetch", () => ({
  authFetch: vi.fn().mockResolvedValue({ ok: true, json: async () => ({ fleets: [] }) }),
}));
vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: true,
    isOperator: false,
    isViewer: false,
    isGuest: false,
    isConnectAgent: false,
    isEngineer: false,
    isDispatcher: false,
    canWrite: true,
    fleetIds: [],
  }),
}));

const ROW = (n: number) => ({
  vehicleId: `VEH-${n}`,
  vin: `MRDN00000000000${String(n).padStart(2, "0")}`,
  make: "Meridian",
  model: "Azimuth",
  year: 2025,
  status: "active",
});

/** The pagination object content.tsx builds from the API response. */
const PAGINATION = (page: number, total: number, pageSize = 25) => ({
  currentPage: page,
  totalPages: Math.ceil(total / pageSize),
  pageSize,
  totalItems: total,
  hasNextPage: page * pageSize < total,
  hasPreviousPage: page > 1,
});

function renderTable(overrides: Record<string, unknown> = {}) {
  const props = {
    vehicles: [ROW(1), ROW(2)],
    totalVehicleCount: 2,
    selectedItems: [],
    onSelectionChange: () => {},
    onDelete: () => {},
    isLoading: false,
    error: null,
    currentPage: 1,
    pageSize: 25,
    paginationInfo: PAGINATION(1, 2),
    onPageChange: vi.fn(),
    onPageSizeChange: vi.fn(),
    onFleetFilterChange: () => {},
    searchText: "",
    onSearchChange: vi.fn(),
    sortBy: "createdAt",
    sortOrder: "desc",
    onSortChange: () => {},
    ...overrides,
  };
  const utils = render(
    <MemoryRouter>
      <FleetFilterProvider>
        <VehiclesTable {...props} />
      </FleetFilterProvider>
    </MemoryRouter>,
  );
  return { ...utils, props };
}

function table() {
  const t = createWrapper().findTable();
  expect(t, "the Vehicles table must render").not.toBeNull();
  return t!;
}

function headerCounter(): string {
  return table().findHeaderSlot()?.findHeader()?.findCounter()?.getElement().textContent?.trim() ?? "";
}

describe("filter inside the table", () => {
  it("the filter is the table's TextFilter, 'Filter vehicles' / 'Find vehicles'", () => {
    renderTable();
    const native = table().findTextFilter()!.findInput().findNativeInput().getElement();
    expect(native.getAttribute("aria-label")).toBe("Filter vehicles");
    expect(native.getAttribute("placeholder")).toBe("Find vehicles");
  });

  it("the filter count reads every match ('40 matches'), not the rows on the page", () => {
    renderTable({
      vehicles: [ROW(1), ROW(2)],
      totalVehicleCount: 40,
      paginationInfo: PAGINATION(1, 40),
      searchText: "Azi",
    });
    expect(table().findTextFilter()!.findResultsCount().getElement().textContent).toBe("40 matches");
  });

  it("the filter count is singular for one match ('1 match')", () => {
    renderTable({
      vehicles: [ROW(1)],
      totalVehicleCount: 1,
      paginationInfo: PAGINATION(1, 1),
      searchText: "MRDN0000000000001",
    });
    expect(table().findTextFilter()!.findResultsCount().getElement().textContent).toBe("1 match");
  });
});

describe("pagination and counter", () => {
  it("pages come from the server's page count", () => {
    renderTable({ vehicles: [ROW(1)], totalVehicleCount: 60, paginationInfo: PAGINATION(1, 60) });
    const p = table().findPagination()!;
    expect(p.findPageNumbers().map((b) => b.getElement().textContent)).toEqual(["1", "2", "3"]);
  });

  it("choosing page 2 asks the parent for page 2", () => {
    const { props } = renderTable({ vehicles: [ROW(1)], totalVehicleCount: 60, paginationInfo: PAGINATION(1, 60) });
    act(() => { table().findPagination()!.findNextPageButton().click(); });
    expect(props.onPageChange).toHaveBeenCalledWith(2);
  });

  it("the header counter reads '(26-50 of 60 total)' on page 2", () => {
    const rows = Array.from({ length: 25 }, (_, i) => ROW(i + 26));
    renderTable({ vehicles: rows, totalVehicleCount: 60, currentPage: 2, paginationInfo: PAGINATION(2, 60) });
    expect(headerCounter()).toBe("(26-50 of 60 total)");
  });

  it("the header counter reads '(0)' when nothing matches", () => {
    renderTable({ vehicles: [], totalVehicleCount: 0, paginationInfo: PAGINATION(1, 0), searchText: "QQQ" });
    expect(headerCounter()).toBe("(0)");
  });
});

describe("preferences", () => {
  it("page sizes are 25, 50 and 100", async () => {
    renderTable();
    await act(async () => { screen.getByRole("button", { name: "Preferences" }).click(); });
    const select = createWrapper().findModal()!.findContent().findSelect()!;
    act(() => { select.openDropdown(); });
    const labels = select.findDropdown().findOptions().map((o) => o.getElement().textContent);
    expect(labels).toEqual(["25 vehicles", "50 vehicles", "100 vehicles"]);
  });

  it("the column chooser lists exactly the table's columns, VIN always shown", async () => {
    renderTable();
    await act(async () => { screen.getByRole("button", { name: "Preferences" }).click(); });
    const checkboxes = createWrapper().findModal()!.findContent().findAllCheckboxes();
    const labels = checkboxes.map((c) => c.findLabel().getElement().textContent);
    // Same order as the table's columns.
    expect(labels).toEqual(["VIN", "Status", "Make", "Model", "Year", "License Plate", "Source"]);
    const vin = checkboxes[0];
    expect(vin.findNativeInput().getElement().disabled).toBe(true);
    expect(vin.findNativeInput().getElement().checked).toBe(true);
    for (const c of checkboxes) {
      expect(c.findNativeInput().getElement().checked, `${c.findLabel().getElement().textContent} shown by default`).toBe(true);
    }
  });

  it("hiding Make removes the Make column", async () => {
    renderTable();
    await act(async () => { screen.getByRole("button", { name: "Preferences" }).click(); });
    const modal = createWrapper().findModal()!;
    const make = modal.findContent().findAllCheckboxes().find((c) => c.findLabel().getElement().textContent === "Make")!;
    act(() => { make.findNativeInput().click(); });
    await act(async () => { screen.getByRole("button", { name: "Confirm" }).click(); });
    expect(screen.queryByRole("columnheader", { name: /^Make/ })).toBeNull();
    expect(screen.getByRole("columnheader", { name: /^Model/ })).toBeTruthy();
  });
});

describe("states inside the table", () => {
  it("loading: 'Loading vehicles'", () => {
    renderTable({ isLoading: true });
    expect(table().findLoadingText()?.getElement().textContent).toBe("Loading vehicles");
  });

  it("no filter and no rows: 'No vehicles'", () => {
    renderTable({ vehicles: [], totalVehicleCount: 0, paginationInfo: PAGINATION(1, 0) });
    expect(table().findEmptySlot()!.getElement().textContent).toContain("No vehicles");
    expect(screen.queryByRole("button", { name: "Clear filter" })).toBeNull();
  });

  it("a filter matching nothing: 'No matches' + Clear filter", () => {
    renderTable({ vehicles: [], totalVehicleCount: 0, paginationInfo: PAGINATION(1, 0), searchText: "QQQ" });
    expect(table().findEmptySlot()!.getElement().textContent).toContain("No matches");
    expect(screen.getByRole("button", { name: "Clear filter" })).toBeTruthy();
  });

  it("a failed load: 'Couldn't load vehicles' + Retry inside the table, not 'No vehicles'", () => {
    const onRetry = vi.fn();
    renderTable({ vehicles: [], totalVehicleCount: 0, paginationInfo: null, error: Object.assign(new Error("x"), { name: "500" }), onRetry });
    const empty = table().findEmptySlot()!.getElement();
    expect(empty.textContent).toContain("Couldn't load vehicles");
    expect(empty.textContent).not.toContain("No vehicles");
    expect(screen.queryByRole("button", { name: /Create vehicle/i })).toBeNull();
    expect(headerCounter(), "no counter while the load failed").toBe("");
    act(() => { screen.getByRole("button", { name: "Retry" }).click(); });
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("a failed load with a filter still shows the error, not 'No matches', and no match count", () => {
    renderTable({ vehicles: [], totalVehicleCount: 0, paginationInfo: null, searchText: "Azi", error: new Error("x") });
    expect(table().findEmptySlot()!.getElement().textContent).toContain("Couldn't load vehicles");
    expect(table().findEmptySlot()!.getElement().textContent).not.toContain("No matches");
    expect(table().findTextFilter()!.findResultsCount()?.getElement().textContent ?? "").toBe("");
  });
});

describe("column chooser controls the column it names", () => {
  const LABELS = ["Status", "Make", "Model", "Year", "License Plate", "Source"];
  const headers = () =>
    screen.getAllByRole("columnheader").map((h) => h.textContent?.trim() ?? "").filter((t) => t !== "");

  it.each(LABELS)("hiding %s removes exactly that column", async (label) => {
    renderTable();
    await act(async () => { screen.getByRole("button", { name: "Preferences" }).click(); });
    const box = createWrapper().findModal()!.findContent().findAllCheckboxes()
      .find((c) => c.findLabel().getElement().textContent === label)!;
    act(() => { box.findNativeInput().click(); });
    await act(async () => { screen.getByRole("button", { name: "Confirm" }).click(); });
    expect(headers()).toEqual(["VIN", ...LABELS].filter((l) => l !== label));
  });
});
