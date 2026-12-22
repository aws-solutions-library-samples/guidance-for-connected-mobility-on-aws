// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// One CMS map (prompt 291, spec .kiro/specs/2026-12-14-one-cms-map/). The Fleet Map is the only map: the old
// Vehicles-page map (`?view=map`) redirects to it, every nav link names and targets it, and it draws the shared
// type-glyph pins for small fleets at any zoom, as the retired Vehicle Map did.

import React from "react";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { resolve } from "node:path";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useNavigationType } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

vi.mock("@/config/api", () => ({
  getRuntimeConfig: () => ({ apiEndpoint: "https://api.example.invalid/" }),
  isDemoMode: () => false,
}));
vi.mock("@/utils/authFetch", () => ({
  authFetch: vi.fn(async () => ({ ok: true, status: 200, json: async () => ({ vehicles: [], fleets: [], total: 0, totalPages: 1 }) })),
}));
vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: true, isOperator: false, isViewer: false, isGuest: false, isConnectAgent: false,
    isEngineer: false, isDispatcher: false, canWrite: true, fleetIds: [],
  }),
}));
vi.mock("../../vehicles/vehicle-management/components/vehicle-dashboard/VehicleDashboardView", () => ({ default: () => <div /> }));

import { FleetFilterProvider } from "@/components/fleet-filter/FleetFilter";
import { Content } from "../../vehicles/vehicle-management/content";
import { UI_ROUTES } from "@/utils/constants";
import { drawsPins, pinConnected, PIN_LIMIT, DOT_OFFLINE } from "../vehicle-map/mapMarkers";

const SRC = resolve(__dirname, "../../..");
const read = (rel: string) => readFileSync(resolve(SRC, rel), "utf8");
const APP = read("App.tsx");
const MAP = read("components/fleets/vehicle-map/FleetVehicleMapView.tsx");

function walk(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    if (name === "node_modules") continue;
    const full = resolve(dir, name);
    if (statSync(full).isDirectory()) walk(full, out);
    else if (/\.(ts|tsx|js|jsx)$/.test(name)) out.push(full);
  }
  return out;
}

function NavType() {
  return <div>FLEET MAP PAGE <span data-testid="nav-type">{useNavigationType()}</span></div>;
}

describe("one map: routing", () => {
  it("/vehicles/management?view=map redirects to the Fleet Map", async () => {
    render(
      <MemoryRouter initialEntries={["/vehicles/management?view=map"]}>
        <FleetFilterProvider>
          <Routes>
            <Route path="/vehicles/management" element={<Content />} />
            <Route path={UI_ROUTES.FLEET_VEHICLES_MAP} element={<NavType />} />
          </Routes>
        </FleetFilterProvider>
      </MemoryRouter>,
    );
    await waitFor(() => expect(screen.getByText(/FLEET MAP PAGE/)).toBeTruthy());
    // replace, not push: Back must not return to ?view=map, which would redirect forward again.
    expect(screen.getByTestId("nav-type").textContent).toBe("REPLACE");
  });

  it("/vehicles/management without ?view=map stays on the vehicle list", async () => {
    render(
      <MemoryRouter initialEntries={["/vehicles/management"]}>
        <FleetFilterProvider>
          <Routes>
            <Route path="/vehicles/management" element={<Content />} />
            <Route path={UI_ROUTES.FLEET_VEHICLES_MAP} element={<div>FLEET MAP PAGE</div>} />
          </Routes>
        </FleetFilterProvider>
      </MemoryRouter>,
    );
    await waitFor(() => expect(screen.getByTestId("kpi-total")).toBeTruthy());
    expect(screen.queryByText("FLEET MAP PAGE")).toBeNull();
  });

  it("no nav link, button or header uses ?view=map or the name Vehicle Map", () => {
    expect(APP).not.toMatch(/view=map/);
    expect(APP).not.toMatch(/['"]Vehicle Map['"]/);
    expect(APP).not.toMatch(/isMapView/);
  });

  it("every nav branch links the Fleet Map by one name", () => {
    const links = [...APP.matchAll(/\{ type: 'link' as const, text: '([^']+)', href: UI_ROUTES\.FLEET_VEHICLES_MAP \}/g)];
    // dispatcher, engineer and the default nav
    expect(links.length).toBe(3);
    expect(new Set(links.map((m) => m[1]))).toEqual(new Set(["Fleet Map"]));
  });

  it("the Vehicles page Map View button opens the Fleet Map, and the Fleet Map links back", () => {
    expect(APP).toMatch(/text: 'Map View', iconName: 'view-full', onClick: \(\) => navigate\(UI_ROUTES\.FLEET_VEHICLES_MAP\)/);
    expect(APP).toMatch(/text: 'Vehicle list', iconName: 'view-full', onClick: \(\) => navigate\(UI_ROUTES\.VEHICLE_MANAGEMENT\)/);
    expect(APP).toMatch(/case UI_ROUTES\.FLEET_VEHICLES_MAP:\s*return \{\s*title: 'Fleet Map',/);
  });
});

describe("one map: the Vehicle Map is gone", () => {
  it("VehicleMapView.tsx is deleted and nothing imports it", () => {
    expect(existsSync(resolve(SRC, "components/vehicles/vehicle-management/components/VehicleMapView.tsx"))).toBe(false);
    const offenders = walk(SRC).filter((f) => !f.endsWith("oneMap.test.tsx") && /[/\s]VehicleMapView['"]/.test(readFileSync(f, "utf8")));
    expect(offenders).toEqual([]);
  });

  it("the Fleet Map has one title (no inner Fleet Vehicles Map / Vehicle Map Dashboard headers)", () => {
    expect(MAP).not.toMatch(/Fleet Vehicles Map|Vehicle Map Dashboard/);
    expect(MAP).toMatch(/data-testid="fleet-map-toolbar"/);
    expect(MAP).toMatch(/data-testid="fleet-map-count-badge"/);
  });
});

describe("one map: vehicle markers", () => {
  it("draws pins up to PIN_LIMIT vehicles and clusters above it", () => {
    expect(PIN_LIMIT).toBe(100);
    expect(drawsPins(0)).toBe(true);
    expect(drawsPins(100)).toBe(true);
    expect(drawsPins(101)).toBe(false);
  });

  it("a pin is connected unless the car is offline", () => {
    expect(pinConnected("CONNECTED")).toBe(true);
    expect(pinConnected("MAINTENANCE")).toBe(true);
    expect(pinConnected("OFFLINE")).toBe(false);
  });

  it("the map gates pins on drawsPins at any zoom, not on a zoom level", () => {
    expect(MAP).toMatch(/\{drawsPins\(filteredVehicles\.length\) &&\s*filteredVehicles\.map\(createVehicleMarker\)/);
    expect(MAP).toMatch(/\{!drawsPins\(filteredVehicles\.length\) && \(\s*<Source\s+id="vehicles"/);
    expect(MAP).not.toMatch(/viewState\.zoom >= 14/);
    expect(MAP).toMatch(/connected=\{pinConnected\(vehicle\.status\)\}/);
  });

  it("offline dots in cluster mode are grey, not red", () => {
    expect(DOT_OFFLINE).toBe("#8d99a8");
    expect(MAP).toMatch(/\['==', \['get', 'status'\], 'OFFLINE'\], DOT_OFFLINE/);
    expect(MAP).not.toMatch(/#dc2626'\s*\/\/ AWS Red-600\s*\]/);
  });
});
