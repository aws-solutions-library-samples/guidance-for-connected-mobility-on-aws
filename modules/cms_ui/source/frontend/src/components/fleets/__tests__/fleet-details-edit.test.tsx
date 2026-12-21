// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Fleet details page: one Edit, and it works (issue 2026-10-02-fleet-details-edit-does-nothing).
// - The page's Edit opens Edit Fleet for this fleet and shows only to platform admins (main_api
//   refuses fleet updates from anyone else). The page has no Delete; the Fleets list's works.
// - The shell header for fleet details has no buttons (its Edit Fleet, Associate Vehicles and
//   Delete Fleet had no handlers), and its title doesn't repeat the fleet's name.

import React from "react";
import { readFileSync } from "fs";
import { resolve } from "path";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const role = vi.hoisted(() => ({ isAdmin: true }));
// Roles as useUserRole builds them: a fleet operator has canWrite too, so only an isAdmin gate
// (matching main_api) hides Edit from them.
vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: role.isAdmin, isOperator: !role.isAdmin, isViewer: false, isGuest: false, isConnectAgent: false,
    isEngineer: false, isDispatcher: false, canWrite: true, fleetIds: ["flt-cs-demo-001"],
  }),
}));
vi.mock("../../../auth/useAuth", () => ({ useAuth: () => ({ getAuthHeaders: async () => ({}) }) }));
vi.mock("../../data-products/useDataProductFleets", () => ({ useDataProductFleets: () => ({ fleets: [], loading: false, error: null }) }));
vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn(() => Promise.resolve(new Response("{}", { status: 200 }))) }));
vi.mock("../../../utils/api-config", () => ({ getApiEndpoint: () => "https://api.example.com/" }));
vi.mock("../../../config/api", () => ({
  getRuntimeConfig: () => ({ apiEndpoint: "https://api.example.com/" }),
  getApiEndpoint: () => "https://api.example.com/",
  getDataProcessingApiEndpoint: () => "https://dp.example.com/",
  isDemoMode: () => false,
}));

import { FleetDetailsPage } from "../fleet-management/components/FleetDetailsPage";
import { UI_ROUTES } from "@/utils/constants";

const FLEET = { fleetId: "flt-cs-demo-001", id: "flt-cs-demo-001", name: "CS Demo Fleet", status: "active" };

function EditFleetStandIn() {
  const { pathname, hash } = useLocation();
  return <div>EDIT PAGE {pathname}{hash}</div>;
}

/** As the /fleets/management/:fleetId route renders it (App.tsx FleetDetailsWrapper): no delete flow. */
function renderPage(onDeleteInit?: () => void) {
  return render(
    <MemoryRouter initialEntries={["/fleets/management/flt-cs-demo-001"]}>
      <Routes>
        <Route path="/fleets/management/:fleetId" element={<FleetDetailsPage fleetId="flt-cs-demo-001" onDeleteInit={onDeleteInit} />} />
        <Route path={UI_ROUTES.FLEET_EDIT} element={<EditFleetStandIn />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  role.isAdmin = true;
  window.scrollTo = vi.fn() as unknown as typeof window.scrollTo;
  globalThis.fetch = vi.fn(() =>
    Promise.resolve(new Response(JSON.stringify({ fleet: FLEET, ...FLEET, campaigns: [], vehicles: [], items: [] }), { status: 200 })),
  ) as unknown as typeof fetch;
});

describe("fleet details page", () => {
  it("has one Edit, and it opens Edit Fleet for this fleet", async () => {
    renderPage();
    await screen.findAllByText("CS Demo Fleet");
    const edits = screen.getAllByRole("button", { name: /^edit( fleet)?$/i });
    expect(edits).toHaveLength(1);
    fireEvent.click(edits[0]);
    expect(await screen.findByText("EDIT PAGE /fleets/edit#flt-cs-demo-001")).toBeInTheDocument();
  });

  it("shows the fleet's name as a section heading, not a second page title", async () => {
    const { container } = renderPage();
    await screen.findAllByText("CS Demo Fleet");
    expect(container.querySelectorAll("h1")).toHaveLength(0);
    expect(screen.getByRole("heading", { name: /CS Demo Fleet/, level: 2 })).toBeInTheDocument();
  });

  it("shows Edit only to platform admins, not to a fleet operator who can write", async () => {
    role.isAdmin = false;
    renderPage();
    await screen.findAllByText("CS Demo Fleet");
    expect(screen.queryByRole("button", { name: /^edit( fleet)?$/i })).toBeNull();
  });

  it("has no Delete, even when a delete flow is passed in (delete from the Fleets list)", async () => {
    // The route passes none, and the one caller that passes a flow (content.tsx) is unreachable and
    // would delete /fleets/undefined; a Delete here did nothing.
    renderPage(() => undefined);
    await screen.findAllByText("CS Demo Fleet");
    expect(screen.queryByRole("button", { name: /^delete( fleet)?$/i })).toBeNull();
  });
});

describe("fleet details shell header", () => {
  const app = readFileSync(resolve(__dirname, "../../../App.tsx"), "utf8");
  const block = (() => {
    const i = app.indexOf("if (pathname.startsWith('/fleets/management/') && pathname !== '/fleets/management') {");
    expect(i).toBeGreaterThan(0);
    return app.slice(i, app.indexOf("};", i) + 2);
  })();

  it("has no buttons, and its title doesn't repeat the fleet's name", () => {
    // Code only: the block's comment names the removed buttons (a wording change to it on
    // 2026-10-02, d0e51cdc, made this test fail on main until comments were stripped here).
    const code = block.replace(/\/\/.*$/gm, "");
    expect(code).toMatch(/buttons:\s*\[\]/);
    expect(code).not.toMatch(/Edit Fleet|Delete Fleet|Associate Vehicles/);
    expect(code).toMatch(/title:\s*'Fleet Details',/);
  });
});
