// SPDX-License-Identifier: Apache-2.0

/**
 * vinPathEncoding.test.tsx — W2 (rev1b-M6): pin VIN encoding for paths containing '/'.
 *
 * Spec: .kiro/specs/2026-10-22-vehicle-data-consistency/g8/review-8.2-cycle1b.md W2
 *
 * Pins encodeURIComponent at four locations so a VIN containing '/' (or any
 * character that React Router 6.30 decodes from %2F in params) is preserved
 * through navigation:
 *
 *  W2-1. VinConnectivityRedirect (App.tsx) — redirect from
 *        /connectivity/subscriber-lookup/A%2FB?foo=bar&session=x must land at
 *        pathname /vehicles/A%2FB and search ?foo=bar&tab=connectivity.
 *        Without re-encoding, React Router decodes %2F → '/' in useParams and
 *        the Navigate would produce /vehicles/A/B (NotFound).
 *
 *  W2-2. VehiclesListView list-row link href built from encodeURIComponent(row.vin).
 *
 *  W2-3. FleetHealthView handleRowClick navigate call encodes vin.value.
 *
 *  W2-4. SubscriberLookupView — after typing 'A/B' and submitting, the resulting
 *        navigation pathname contains 'A%2FB' (not the raw 'A/B').
 *        W2 product fix: handleLookup now navigates to /vehicles/<encoded>?tab=connectivity
 *        directly (G8-D13) so this assertion covers the encoding property.
 */

import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";
import { MemoryRouter, Navigate, Route, Routes, useLocation, useParams } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { VehicleListBody } from "../api/vehicleRecordClient";
import { AppRoutes } from "../App";

// ---------------------------------------------------------------------------
// Mocks
// ---------------------------------------------------------------------------

// Bypass RequireAuth so the redirect test doesn't need a real session.
vi.mock("../components/RequireAuth", () => ({
  default: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));

vi.mock("../api/vehicleRecordClient", () => ({
  listVehicles: vi.fn(),
  // VehicleRecordView calls getVehicleRecord; keep it pending so no network error.
  getVehicleRecord: vi.fn(() => new Promise(() => {})),
}));

// Inject a VIN containing '/' into the FleetHealth fixture (prepend so row-0 is the slash VIN).
// Keep the original rows so subscriberLookup.fixture's degraded-row count invariant holds.
vi.mock(
  "../components/screens/connectivity/fleetHealth.fixture",
  async (importOriginal) => {
    const orig =
      await importOriginal<
        typeof import("../components/screens/connectivity/fleetHealth.fixture")
      >();
    const slashRow = {
      id: "row-slash",
      vin: { value: "A/B", provenance: "simulated" as const },
      connectivityState: { value: "connected" as const, provenance: "simulated" as const },
      market: { value: "US", provenance: "simulated" as const },
      bearer: { value: "LTE", provenance: "simulated" as const },
      signal: { value: "-70 dBm", provenance: "simulated" as const },
      lastSession: { value: "2026-01-01T00:00:00Z", provenance: "simulated" as const },
      tcuTier: { value: "TCU-1" as const, provenance: "simulated" as const },
    };
    const rows = [slashRow, ...orig.FLEET_ROWS];
    return {
      ...orig,
      FLEET_ROWS: rows,
      FLEET_HEALTH_FIXTURE: {
        rows,
        marketSummaries: orig.FLEET_HEALTH_FIXTURE.marketSummaries,
      },
    };
  }
);

// populationClient may be imported transitively; stub it to prevent fetch errors.
vi.mock("../api/populationClient", () => ({
  getConnectedVehicles: vi.fn(() => new Promise(() => {})),
  getConnectivityBreakdown: vi.fn(() => new Promise(() => {})),
}));

import { listVehicles } from "../api/vehicleRecordClient";
const mockList = vi.mocked(listVehicles);

// ---------------------------------------------------------------------------
// Shared LocationProbe — renders current router location into testid attributes.
// ---------------------------------------------------------------------------
const Probe: React.FC = () => {
  const loc = useLocation();
  return (
    <div
      data-testid="vin-enc-probe"
      data-pathname={loc.pathname}
      data-search={loc.search}
    />
  );
};

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

// ---------------------------------------------------------------------------
// W2-1: VinConnectivityRedirect re-encodes the decoded VIN param
// ---------------------------------------------------------------------------
describe("W2-1: VinConnectivityRedirect re-encodes %2F VIN param (rev1b-M6)", () => {
  it("redirect /connectivity/subscriber-lookup/A%2FB?foo=bar&session=x → pathname /vehicles/A%2FB search ?foo=bar&tab=connectivity", async () => {
    render(
      <MemoryRouter
        initialEntries={["/connectivity/subscriber-lookup/A%2FB?foo=bar&session=x"]}
      >
        <>
          <AppRoutes />
          <Probe />
        </>
      </MemoryRouter>
    );

    await waitFor(() => {
      const probe = screen.getByTestId("vin-enc-probe");
      expect(
        probe.getAttribute("data-pathname"),
        "pathname must preserve %2F encoding after redirect"
      ).toBe("/vehicles/A%2FB");
      expect(
        probe.getAttribute("data-search"),
        "search must strip session and include tab=connectivity"
      ).toBe("?foo=bar&tab=connectivity");
    });
  });
});

// ---------------------------------------------------------------------------
// W2-2: VehiclesListView list-row link href uses encodeURIComponent
// ---------------------------------------------------------------------------
import VehiclesListView from "../components/screens/vehicles/VehiclesListView";

describe("W2-2: VehiclesListView list-row VIN link href encodes '/' as %2F", () => {
  beforeEach(() => {
    const body: VehicleListBody = {
      data: [
        {
          vin: "A/B",
          make: "Make",
          model: "Model",
          modelYear: 2025,
          fleetType: "rental",
          connectionType: "onboard",
        },
      ],
      total: 1,
      nextPageToken: null,
    };
    mockList.mockResolvedValue({ kind: "ok", body });
  });

  it("row link href is /vehicles/A%2FB", async () => {
    render(
      <MemoryRouter initialEntries={["/vehicles"]}>
        <Routes>
          <Route path="/vehicles" element={<VehiclesListView />} />
        </Routes>
      </MemoryRouter>
    );
    const link = await screen.findByRole("link", { name: "A/B" });
    expect(
      link.getAttribute("href"),
      "VIN link href must encode '/' as %2F"
    ).toBe("/vehicles/A%2FB");
  });
});

// ---------------------------------------------------------------------------
// W2-3: FleetHealthView handleRowClick navigate encodes '/' in VIN
// ---------------------------------------------------------------------------
import FleetHealthView from "../components/screens/connectivity/FleetHealthView";

describe("W2-3: FleetHealthView row click navigates to /vehicles/A%2FB?tab=connectivity", () => {
  it("clicking row-0 (VIN='A/B') navigates to /vehicles/A%2FB?tab=connectivity", async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={["/connectivity/fleet-health"]}>
        <>
          <Routes>
            <Route path="/connectivity/fleet-health" element={<FleetHealthView />} />
            <Route path="*" element={<div />} />
          </Routes>
          <Probe />
        </>
      </MemoryRouter>
    );

    const row = await screen.findByTestId("cs-fleet-health-vin-row-0");
    await user.click(row);

    await waitFor(() => {
      const probe = screen.getByTestId("vin-enc-probe");
      expect(
        probe.getAttribute("data-pathname"),
        "navigate must encode '/' as %2F in pathname"
      ).toBe("/vehicles/A%2FB");
      expect(
        probe.getAttribute("data-search"),
        "navigate must include tab=connectivity"
      ).toContain("tab=connectivity");
    });
  });
});

// ---------------------------------------------------------------------------
// W2-4: SubscriberLookupView — type 'A/B', submit, navigation encodes %2F
//
// Before the W2 fix (handleLookup navigates to subscriber-lookup sub-route),
// data-pathname would be /connectivity/subscriber-lookup/A%2FB.
// After fix (navigates directly to /vehicles/A%2FB?tab=connectivity),
// data-pathname is /vehicles/A%2FB — the assertion checks the encoding property
// (no raw '/' in the pathname) which holds in both cases, and the destination
// path is pinned by W8.
// ---------------------------------------------------------------------------
import SubscriberLookupView from "../components/screens/connectivity/SubscriberLookupView";

describe("W2-4: SubscriberLookupView navigation encodes '/' VIN as %2F", () => {
  it("type 'A/B' and submit → pathname contains A%2FB (no raw slash)", async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={["/connectivity/subscriber-lookup"]}>
        <>
          <Routes>
            <Route
              path="/connectivity/subscriber-lookup"
              element={<SubscriberLookupView />}
            />
            <Route path="*" element={<div />} />
          </Routes>
          <Probe />
        </>
      </MemoryRouter>
    );

    const inputWrapper = screen.getByTestId("cs-subscriber-search-input");
    const nativeInput = inputWrapper.querySelector("input") ?? inputWrapper;
    await user.type(nativeInput, "A/B");
    await user.click(screen.getByTestId("cs-subscriber-search-button"));

    await waitFor(() => {
      const probe = screen.getByTestId("vin-enc-probe");
      const pathname = probe.getAttribute("data-pathname") ?? "";
      expect(
        pathname,
        "pathname must not contain raw '/' from the VIN"
      ).not.toContain("A/B");
      expect(
        pathname,
        "pathname must contain URL-encoded A%2FB"
      ).toContain("A%2FB");
    });
  });
});
