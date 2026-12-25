// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/**
 * PM Compliance page follows the top-nav fleet picker (issues/2026-10-01-cms-ig-capture-defects/),
 * and its KPI band is the page's first element (AVX spec 2026-10-05 fi-fleet-health-stage-d D17).
 */
import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com/" }));

const fleetFilter = { selectedFleetId: "__all__" };
vi.mock("../fleet-filter/FleetFilter", () => ({
  useFleetFilter: () => ({
    selectedFleetId: fleetFilter.selectedFleetId,
    setSelectedFleetId: () => {},
    pickerLockReason: null,
    setPickerLockReason: () => {},
  }),
}));

const role = { isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true };
vi.mock("../../auth/useUserRole", () => ({ useUserRole: () => role }));

import { authFetch } from "../../utils/authFetch";
import contract from "../fleet-health/fleetHealthApiContract.json";
import PmComplianceView from "./PmComplianceView";

const mockAuthFetch = vi.mocked(authFetch);

function ok() {
  mockAuthFetch.mockImplementation((url: RequestInfo | URL) => {
    const u = String(url);
    const body = u.includes("/pm/compliance") ? contract.pmComplianceFresh.body : contract.pmPlansList.body;
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) } as Response);
  });
}

const requests = () => mockAuthFetch.mock.calls.map(([u]) => new URL(String(u)));

describe("PmComplianceView — fleet scope", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Object.assign(role, { isAdmin: false, isOperator: true, isViewer: false, isGuest: false });
    ok();
  });

  it("sends the selected fleet on the status reads and the plans read", async () => {
    fleetFilter.selectedFleetId = "flt-mrd-fhc-001";
    render(<PmComplianceView />);
    await waitFor(() => expect(requests().some((u) => u.pathname.endsWith("/pm/plans"))).toBe(true));
    await waitFor(() => expect(requests().filter((u) => u.pathname.endsWith("/pm/compliance"))).toHaveLength(2));
    for (const u of requests()) expect(u.searchParams.get("fleetId"), u.pathname).toBe("flt-mrd-fhc-001");
    expect(requests().some((u) => u.pathname.includes("/pm/schedules"))).toBe(false);
  });

  it("with 'All fleets' reads status for every fleet in scope and asks for a fleet for plans", async () => {
    fleetFilter.selectedFleetId = "__all__";
    render(<PmComplianceView />);
    expect(await screen.findByTestId("pm-plans-choose-fleet")).toBeInTheDocument();
    await waitFor(() => expect(requests().filter((u) => u.pathname.endsWith("/pm/compliance"))).toHaveLength(2));
    for (const u of requests()) expect(u.searchParams.get("fleetId")).toBeNull();
    expect(requests().some((u) => u.pathname.endsWith("/pm/plans"))).toBe(false);
  });

  it("makes no request and says so when the caller holds no fleet", async () => {
    fleetFilter.selectedFleetId = "";
    render(<PmComplianceView />);
    expect(await screen.findByText("No fleet assigned")).toBeInTheDocument();
    expect(mockAuthFetch).not.toHaveBeenCalled();
  });

  it("puts the KPI band first, so it overlaps the page header", async () => {
    fleetFilter.selectedFleetId = "flt-mrd-fhc-001";
    const { container } = render(<PmComplianceView />);
    const root = container.firstElementChild as HTMLElement;
    await waitFor(() => expect(screen.getByText("Compliance summary")).toBeInTheDocument());
    expect(root.firstElementChild?.textContent).toMatch(/^Compliance summary/);
  });

  it("a read-only role sees no New plan, Edit or Mark done", async () => {
    Object.assign(role, { isAdmin: false, isOperator: false, isViewer: true });
    fleetFilter.selectedFleetId = "flt-mrd-fhc-001";
    render(<PmComplianceView />);
    await screen.findAllByText("MRDAZ2024FHC00001");
    await waitFor(() => expect(screen.getByText("Maintenance plans")).toBeInTheDocument());
    expect(screen.queryByTestId("pm-plan-create")).toBeNull();
    expect(screen.queryByText("Edit")).toBeNull();
    expect(screen.queryByText("Mark done")).toBeNull();
  });
});
