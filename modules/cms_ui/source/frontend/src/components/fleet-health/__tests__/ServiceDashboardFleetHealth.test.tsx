// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for ServiceDashboard fleet-health additions (spec fi-health-d D17):
//  - KPI band is the FIRST child of the page (DOM-order test)
//  - ?tab=faults selects Faults tab; ?tab=unknown falls back to Alerts
//  - ?tab=recommendations renders ActionQueuePanel with features ['fleet-health']

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, it, expect, vi, beforeEach } from "vitest";
import type { Mock } from "vitest";

// ── module mocks (must precede imports) ────────────────────────────────────────
vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../config/api", () => ({ getApiEndpoint: () => "https://api.test.invalid" }));

const fleetState = { selectedFleetId: "flt-test-001" };
vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({
    selectedFleetId: fleetState.selectedFleetId,
    setSelectedFleetId: () => {},
    pickerLockReason: null,
    setPickerLockReason: () => {},
  })),
}));

vi.mock("../../fleet-picker/useFleetSelection", () => ({
  ALL_FLEETS_ID: "__all__",
}));

// Stub ServiceKpiBand so it doesn't make real API calls in these tests
vi.mock("../../fleet-health/ServiceKpiBand", () => ({
  default: ({ fleetId }: { fleetId: string }) => (
    <div data-testid="service-kpi-band" data-fleet-id={fleetId}>KPI Band</div>
  ),
}));

// Stub FaultsTab
vi.mock("../../fleet-health/FaultsTab", () => ({
  default: ({ fleetId }: { fleetId: string }) => (
    <div data-testid="faults-tab" data-fleet-id={fleetId}>Faults Tab</div>
  ),
}));

// Stub HealthFindingsTab
vi.mock("../../fleet-health/HealthFindingsTab", () => ({
  default: ({ fleetId }: { fleetId: string }) => (
    <div data-testid="health-findings-tab" data-fleet-id={fleetId}>Health Tab</div>
  ),
}));

// Stub ActionQueuePanel — capture features prop
const capturedFeatures: string[][] = [];
vi.mock("../../fleet-intelligence/action-queue/ActionQueuePanel", () => ({
  default: ({ features }: { features: string[] }) => {
    capturedFeatures.push(features);
    return <div data-testid="action-queue-panel" data-features={features.join(",")}>Queue Panel</div>;
  },
}));

// Stub hooks required by ServiceDashboard alert table
vi.mock("../../../hooks/useDealerOptions", () => ({
  useDealerOptions: vi.fn(() => ({ options: [], status: "loading", errorMessage: null, reload: vi.fn() })),
  dealerPlaceholder: { label: "—", value: "" },
}));

vi.mock("../../alerts/maintenance/dataProvenance", () => ({
  describeProvenance: vi.fn(() => null),
  failedLeg: vi.fn(() => ({ status: "error", source: "test" })),
  legFromBody: vi.fn(() => ({ status: "ok", source: "test" })),
  liveLeg: vi.fn(() => ({ status: "ok", source: "live" })),
}));

vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({ isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true })),
}));

// Stub the alerts API call
const mockAuthFetch = vi.fn();

// ── imports after mocks ────────────────────────────────────────────────────────
import { authFetch } from "../../../utils/authFetch";
import ServiceDashboard from "../../alerts/maintenance/ServiceDashboard";

const mockFetch = authFetch as unknown as Mock;

function alertsResp() {
  mockFetch.mockResolvedValue({
    ok: true,
    json: async () => ({ alerts: [], serviceHistory: [] }),
  } as unknown as Response);
}

function renderAt(search = "") {
  return render(
    <MemoryRouter initialEntries={[`/alerts/maintenance${search}`]}>
      <Routes>
        <Route path="/alerts/maintenance" element={<ServiceDashboard />} />
      </Routes>
    </MemoryRouter>
  );
}

beforeEach(() => {
  fleetState.selectedFleetId = "flt-test-001";
  mockFetch.mockReset();
  capturedFeatures.length = 0;
  alertsResp();
});

describe("ServiceDashboard — KPI band is first element", () => {
  it("the KPI band is the page's first element, so it overlaps the header", async () => {
    const { container } = renderAt();
    const band = await screen.findByTestId("service-kpi-band");
    const root = container.firstElementChild as HTMLElement;
    expect(root.firstElementChild?.contains(band)).toBe(true);
    // Nothing with text comes before it (a notice above the band takes the overlap zone).
    const before = (root.firstElementChild as HTMLElement).textContent?.replace("KPI Band", "").trim();
    expect(before).toBe("");
  });

  it("with All fleets the band is still first and reads every fleet in scope", async () => {
    fleetState.selectedFleetId = "__all__";
    const { container } = renderAt();
    const band = await screen.findByTestId("service-kpi-band");
    expect((container.firstElementChild as HTMLElement).firstElementChild?.contains(band)).toBe(true);
    expect(band.dataset["fleetId"]).toBe("");
  });

  it("KPI band appears before the tabs in DOM order", async () => {
    renderAt();
    await waitFor(() => expect(screen.getByTestId("service-kpi-band")).toBeInTheDocument());
    const band = screen.getByTestId("service-kpi-band");
    // The Tabs element comes after the band; band.compareDocumentPosition with
    // DOCUMENT_POSITION_FOLLOWING (4) means band is BEFORE it
    const tabs = screen.getByRole("tablist");
    expect(band.compareDocumentPosition(tabs) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});

describe("ServiceDashboard — tab routing", () => {
  it("no ?tab param shows Alerts tab active", async () => {
    renderAt();
    await waitFor(() => expect(screen.getByRole("tab", { name: /Alerts/i })).toHaveAttribute("aria-selected", "true"));
  });

  it("?tab=faults selects the Faults tab and shows FaultsTab content", async () => {
    renderAt("?tab=faults");
    await waitFor(() => expect(screen.getByTestId("faults-tab")).toBeInTheDocument());
    expect(screen.getByRole("tab", { name: /Faults/i })).toHaveAttribute("aria-selected", "true");
  });

  it("?tab=health selects the Health findings tab", async () => {
    renderAt("?tab=health");
    await waitFor(() => expect(screen.getByTestId("health-findings-tab")).toBeInTheDocument());
    expect(screen.getByRole("tab", { name: "Health findings" })).toHaveAttribute("aria-selected", "true");
  });

  it("has the four tabs D17 names, in order", async () => {
    renderAt();
    const names = (await screen.findAllByRole("tab")).map((t) => t.textContent?.replace(/\s*\(\d+\)$/, ""));
    expect(names).toEqual(["Alerts", "Faults", "Health findings", "Recommendations"]);
  });

  it("unknown ?tab value falls back to Alerts", async () => {
    renderAt("?tab=xyzzy");
    await waitFor(() => expect(screen.getByRole("tab", { name: /Alerts/i })).toHaveAttribute("aria-selected", "true"));
  });

  // W5 (G7F1.13): tab label carries a count ONLY after a successful read;
  // while loading or when the read failed it says "Alerts" with no count at all.
  it("Alerts tab label is 'Alerts' (no count) while loading", () => {
    // A promise that never resolves keeps the component in loading state.
    mockFetch.mockReturnValue(new Promise(() => {}));
    renderAt();
    // The tab renders immediately from synchronous render.
    const tab = screen.getByRole("tab", { name: /Alerts/i });
    expect(tab.textContent, "should show 'Alerts' not 'Alerts (0)' while loading").toBe("Alerts");
  });

  it("Alerts tab label is 'Alerts' (no count) after a failed read (W3 G7F1.13)", async () => {
    mockFetch.mockResolvedValue({ ok: false, status: 503, json: async () => ({}) } as unknown as Response);
    renderAt();
    // fetchAlerts fires two parallel calls via Promise.allSettled (maintenance-alerts +
    // service-history); fetchVehicleVinMap fires a third.  All three use the same mock, so
    // exactly 3 calls are made.  Only after both allSettled calls settle does loading become
    // false — waiting for the count to reach 3 ensures we are past the loading state and can
    // see the post-failure label, not the loading-state "Alerts" that would vacuously pass N1.
    await waitFor(() => expect(mockFetch).toHaveBeenCalledTimes(3));
    // Under N1 (`loading ? "Alerts" : count`), loading is now false so the label reads
    // "Alerts (0)" — caught by toBe.
    const tab = screen.getByRole("tab", { name: /Alerts/i });
    expect(tab.textContent, "should show 'Alerts' not 'Alerts (0)' after failed read").toBe("Alerts");
  });

  it("Alerts tab label is 'Alerts (2)' after a successful read with 2 open alerts (W3 G7F1.13)", async () => {
    // N6 mutant (label always 'Alerts', never a count) survives the negative tests above but
    // fails here: it shows 'Alerts' where the count 'Alerts (2)' is expected.
    mockFetch.mockResolvedValue({
      ok: true,
      json: async () => ({
        alerts: [
          { alertId: "ALT-001", vehicleId: "VEH-001", status: "OPEN" },
          { alertId: "ALT-002", vehicleId: "VEH-002", status: "OPEN" },
        ],
      }),
    } as unknown as Response);
    renderAt();
    // Wait for all 3 fetches to settle (loading=false, provenance.alerts.status="ok").
    await waitFor(() => expect(mockFetch).toHaveBeenCalledTimes(3));
    const tab = screen.getByRole("tab", { name: /Alerts/i });
    expect(tab.textContent, "should show 'Alerts (2)' with N open alerts after a successful read").toBe("Alerts (2)");
  });

  it("?tab=recommendations renders ActionQueuePanel", async () => {
    renderAt("?tab=recommendations");
    await waitFor(() => expect(screen.getByTestId("action-queue-panel")).toBeInTheDocument());
  });

  it("Recommendations panel receives features=['fleet-health']", async () => {
    renderAt("?tab=recommendations");
    await waitFor(() => expect(screen.getByTestId("action-queue-panel")).toBeInTheDocument());
    const panel = screen.getByTestId("action-queue-panel");
    expect(panel.dataset["features"]).toBe("fleet-health");
  });
});
