// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The Fleets list offers fleet create, edit and delete only to platform admins, the only role
// main_api lets do them (issue 2026-10-03-fleets-list-admin-actions-shown-to-every-role):
// - Edit, Delete and the row checkboxes that feed them, and the empty state's Create fleet;
// - the Fleet Management header's Create Fleet. That header has no Refresh, which had no handler.

import React from "react";
import { readFileSync } from "fs";
import { resolve } from "path";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

// Roles as useUserRole builds them: operators and engineers have canWrite, so only an isAdmin gate
// matches main_api.
const ROLES = {
  admin: { isAdmin: true, isOperator: false, isEngineer: false, isViewer: false, canWrite: true },
  operator: { isAdmin: false, isOperator: true, isEngineer: false, isViewer: false, canWrite: true },
  engineer: { isAdmin: false, isOperator: false, isEngineer: true, isViewer: false, canWrite: true },
  viewer: { isAdmin: false, isOperator: false, isEngineer: false, isViewer: true, canWrite: false },
};
const role = vi.hoisted(() => ({ current: null as any }));
vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({ isGuest: false, isConnectAgent: false, isDispatcher: false, fleetIds: [], ...role.current }),
}));

import FleetsTable from "../fleet-management/components/fleets-table";

const FLEETS = [
  { id: "FLEET-A", fleetId: "FLEET-A", name: "Alpha Fleet", status: "active", vehicleCount: 3 },
  { id: "FLEET-B", fleetId: "FLEET-B", name: "Bravo Fleet", status: "active", vehicleCount: 1 },
];

function Location() {
  return <div data-testid="location">{useLocation().pathname}</div>;
}

function renderTable(fleets = FLEETS) {
  return render(
    <MemoryRouter initialEntries={["/fleets/management"]}>
      <Location />
      <FleetsTable fleets={fleets} selectedItems={[]} onSelectionChange={() => {}} onEdit={() => {}} onDelete={() => {}} isLoading={false} error={null} />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  role.current = ROLES.admin;
});

describe("Fleets list actions", () => {
  it("offers a platform admin Edit, Delete, row selection and Create fleet", async () => {
    const { container } = renderTable();
    await screen.findByText("Alpha Fleet");
    expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Delete" })).toBeInTheDocument();
    expect(container.querySelectorAll('input[type="checkbox"]').length).toBeGreaterThan(0);
    renderTable([]);
    expect(await screen.findByRole("button", { name: "Create fleet" })).toBeInTheDocument();
  });

  it.each(["operator", "engineer", "viewer"] as const)("offers a %s none of them, and still lists the fleets", async (key) => {
    role.current = ROLES[key];
    const { container } = renderTable();
    expect(await screen.findByText("Alpha Fleet")).toBeInTheDocument();
    expect(screen.getByText("Bravo Fleet")).toBeInTheDocument();
    // A fleet's name still opens its page (an href-less Cloudscape Link renders as a button).
    fireEvent.click(screen.getByRole("button", { name: "Alpha Fleet" }));
    expect(screen.getByTestId("location")).toHaveTextContent("/fleets/management/FLEET-A");
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete" })).toBeNull();
    expect(container.querySelectorAll('input[type="checkbox"], input[type="radio"]')).toHaveLength(0);
    renderTable([]);
    expect(await screen.findByText("No fleets found.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create fleet" })).toBeNull();
  });
});

describe("Fleet Management header", () => {
  const app = readFileSync(resolve(__dirname, "../../../App.tsx"), "utf8");
  const block = (() => {
    const i = app.indexOf("case UI_ROUTES.FLEET_MANAGEMENT:");
    expect(i).toBeGreaterThan(0);
    return app.slice(i, app.indexOf("case UI_ROUTES.FLEET_VEHICLES_MAP:", i)).replace(/\/\/.*$/gm, "");
  })();

  it("offers Create Fleet only to platform admins", () => {
    expect(block).toMatch(/buttons:\s*isAdmin\s*\?\s*\[\s*\{\s*text:\s*'Create Fleet'[^}]*onClick:[^}]*\}\s*\]\s*:\s*\[\]/);
  });

  it("has no button without a handler (the Refresh had none)", () => {
    const buttons = [...block.slice(block.indexOf("buttons:")).matchAll(/\{\s*text:\s*'([^']+)'[^}]*\}/g)];
    expect(buttons.map((m) => m[1])).toEqual(["Create Fleet"]);
    for (const m of buttons) expect(m[0], m[1]).toMatch(/onClick:/);
  });
});
