// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Fleet details page copy names only the fictional producer, never a real carmaker
// (issue 2026-10-07-fleet-vehicle-counts-single-scan-page). The Data products card's empty
// state said "e.g. Meridian, Ford Pro, Tesla". The repo's brand test
// (deployment/scripts/tests/test_no_brand_literals_in_runtime_code.py) only matches a
// quoted literal such as 'Ford', so it never saw JSX text; this test checks what renders.

import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: true, isOperator: false, isViewer: false, isGuest: false, isConnectAgent: false,
    isEngineer: false, isDispatcher: false, canWrite: true, fleetIds: [],
  }),
}));
vi.mock("@/auth/useIsEngineerTenant", () => ({ useIsEngineerTenant: () => false }));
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

// Real carmakers and the OEM1 vendor; whole words, any case. (The repo's customer canaries
// are covered by the publish scanner, which this file must not trip.)
const REAL_BRANDS = /\b(ford|tesla|autonomic|toyota|honda|chevrolet|rivian|bmw|mercedes|volkswagen|hyundai|kia|nissan|stellantis)\b/i;

const FLEET = { fleetId: "demo-city-public", id: "demo-city-public", name: "City Public Fleet", status: "active" };

beforeEach(() => {
  window.scrollTo = vi.fn() as unknown as typeof window.scrollTo;
  globalThis.fetch = vi.fn(() =>
    Promise.resolve(new Response(JSON.stringify({ fleet: FLEET, campaigns: [], vehicles: [], items: [] }), { status: 200 })),
  ) as unknown as typeof fetch;
});

describe("fleet details page copy", () => {
  it("the brand check catches the old copy (positive control)", () => {
    expect("receiving external telemetry (e.g. Meridian, Ford Pro, Tesla)").toMatch(REAL_BRANDS);
  });

  it("the Data products empty state names only the fictional producer", async () => {
    const { container } = render(
      <MemoryRouter initialEntries={["/fleets/management/demo-city-public"]}>
        <Routes>
          <Route path="/fleets/management/:fleetId" element={<FleetDetailsPage fleetId="demo-city-public" />} />
        </Routes>
      </MemoryRouter>,
    );
    await screen.findAllByText("City Public Fleet");
    const copy = await screen.findByText(/receiving external telemetry/);
    expect(copy.textContent).toContain("Meridian");
    expect(copy.textContent).not.toMatch(REAL_BRANDS);
    expect(container.textContent ?? "").not.toMatch(REAL_BRANDS);
  });
});
