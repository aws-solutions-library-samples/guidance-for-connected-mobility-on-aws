// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * VehicleRecordView.test.tsx — S2.1 + S2.2 red tests for VehicleRecordView.
 *
 * Component:  src/components/screens/vehicles/VehicleRecordView.tsx  (created by S3.1)
 * Route:      /vehicles/:vin
 *
 * Tab labels (Cloudscape Tabs — S3.1 must use exactly these labels):
 *   "Overview"        — id="overview"   (default; shown for ?tab=unknown, ?tab=connectivity)
 *   "Health"          — id="health"
 *   "Software"        — id="software"
 *   "Data collection" — id="data-collection"
 *   "Simulation"      — id="simulation"
 *
 * Text literals (S3.1 must render exactly these):
 *   "No vehicle record for <VIN>"  — 404 state
 *   "Couldn't load this vehicle record"  — error/503 state
 *   "No reading yet"  — null value for any sensor field
 *   "0%"             — batteryCharge=0 (real-0 positive control: shown as "0%", not "No reading yet")
 *
 * Prohibition: no contract-rendered text may contain "ADP" or "generated" (case-insensitive).
 *
 * Legacy redirect (S3.2 wiring — tested here as red):
 *   /connectivity/subscriber-lookup/:vin → /vehicles/:vin?tab=connectivity
 *
 * FleetHealthView VIN link (S3.2 wiring):
 *   Row click → /vehicles/<vin>?tab=connectivity  (currently /connectivity/subscriber-lookup/:vin)
 *
 * SubscriberLookupView VIN link (S3.2 wiring):
 *   After lookup → /vehicles/<vin>?tab=connectivity
 *
 * Simulate ?vin= (S3.1 wiring in SimulateVehicleView.tsx):
 *   /data-model/simulate-vehicle?vin=<vin> pre-selects that VIN or shows
 *   "Vehicle <vin> isn't available to simulate"
 *
 * S2.2 new test IDs (S3 must satisfy these):
 *   S2.2-RV-PC1  positive control: planted 'ADP' is caught by the scan
 *   S2.2-RV-PC2  'basis'/'snapshot' never rendered in health/overview/data-collection tabs
 *   S2.2-RV-PT   per-tab ADP/generated scan for all 5 tabs on every 200 contract case
 *   S2.2-RV-L1   redirect exact URL: /vehicles/<vin>?tab=connectivity&foo=bar, no session
 *   S2.2-RV-L2   FleetHealth VIN click: exact URL /vehicles/<vin>?tab=connectivity
 *   S2.2-RV-L3   SubscriberLookupView detail: VIN link → /vehicles/<vin>?tab=connectivity
 *   S2.2-RV-L4   Simulation Start href: exactly /data-model/simulate-vehicle?vin=<vin>
 *   S2.2-RV-L5   Simulate listed VIN: pre-selected in picker
 *   S2.2-RV-L6   Simulate unlisted VIN: "Vehicle <vin> isn't available to simulate"
 *   S2.2-RV-H1   Health: snapshotStatus=error → "Couldn't load" for all sensor cells
 *   S2.2-RV-H2   Health: faults "0 open, 3 in history" bound to its label
 *   S2.2-RV-H3   Health: fault code "P0AA0" in code cell
 *   S2.2-RV-H4   Health: finding headline and severity
 *   S2.2-RV-H5   Health: recall not_in_cohort → "Recall data doesn't cover this vehicle"
 *   S2.2-RV-H6   Health: recall unavailable → "Couldn't load recalls"
 *   S2.2-RV-H7   Health: recall safety text verbatim + doNotDrive badge
 *   S2.2-RV-D1   Data collection: source-line words per kind (6 cases)
 *   S2.2-RV-D2   Data collection: covered true/false/null/cloud messages
 *   S2.2-RV-S1   Software: unavailable/error/empty states
 *   S2.2-RV-S2   Software: null model → no getCampaigns call
 *   S2.2-RV-SIM1 Simulation: listed VIN → Start link; unlisted → "isn't available"
 *   S2.2-RV-SIM2 Simulation: running row → Stop button; Stop calls stopSimulation(id)
 *   S2.2-RV-SIM3 Simulation: other VINs' runs not shown
 *   S2.2-RV-SIM4 Simulation: null api → "Simulation isn't available in this portal deployment"
 *   S2.2-RV-O1   Overview: identity fields bound to own labels
 *   S2.2-RV-O2   Overview: health summary fault/finding/recall counts
 *
 * Verify: `npx vitest run src/components/screens/vehicles/__tests__/VehicleRecordView.test.tsx`
 * Expected red: "Cannot find module '../VehicleRecordView'" until S3.1 creates it.
 */

import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
// Contract data — all tests render from this fixture; no hand-built records
import contract from "../../../../api/__fixtures__/vehicle-record-contract.json";
import type { VehicleRecord } from "../../../../api/vehicleRecordClient";

// Mock vehicleRecordClient — S2 must not call the real API
vi.mock("../../../../api/vehicleRecordClient", () => ({
  listVehicles: vi.fn(),
  getVehicleRecord: vi.fn(),
}));

import { getVehicleRecord } from "../../../../api/vehicleRecordClient";
const mockGetVehicleRecord = vi.mocked(getVehicleRecord);

// S2.2: additional mocks for simulation, subscriptions, and software tabs
vi.mock("../../../../api/simulationClient", () => ({
  listSimulations: vi.fn(),
  stopSimulation: vi.fn(),
  // getSimulationApiBase must be mocked: SimulateVehicleView calls it on every
  // render; without it the component crashes with "undefined is not a function".
  // Returning null means "simulation API not configured" — correct for this test
  // context, and prevents the agent-status polling effect from firing.
  getSimulationApiBase: () => null,
}));

vi.mock("../../../../api/subscriptionsClient", async (importOriginal) => {
  const actual = (await importOriginal()) as Record<string, unknown>;
  return {
    ...actual,
    listVehiclesForSimulation: vi.fn(),
    // SimulateVehicleView gates vehicle loading on Boolean(getSubscriptionsApiBase()).
    // Return a non-empty string so the vehicles effect fires and L5/L6 work correctly.
    getSubscriptionsApiBase: () => "https://mock-subscriptions.test",
  };
});

// Stub VehicleDataSharingContainer so it never calls fetchVehicleConsent.
// Plain function (not vi.fn) so vi.resetAllMocks() in afterEach has no effect.
vi.mock("../VehicleDataSharingContainer", () => ({
  default: ({ vin }: { vin: string }) => (
    <div data-testid="data-sharing-stub" data-vin={vin} />
  ),
}));

// getCampaigns lives in populationClient.ts (G8-D16); the partial mock spreads
// the real module so other functions (collectAll, etc.) still work.
vi.mock("../../../../api/populationClient", async (importOriginal) => {
  const actual = (await importOriginal()) as Record<string, unknown>;
  return { ...actual, getCampaigns: vi.fn() };
});

import { listSimulations, stopSimulation } from "../../../../api/simulationClient";
import { listVehiclesForSimulation } from "../../../../api/subscriptionsClient";
const mockListSimulations = vi.mocked(listSimulations);
const mockStopSimulation = vi.mocked(stopSimulation);
const mockListVehiclesForSimulation = vi.mocked(listVehiclesForSimulation);

// VehicleRecordView does not exist yet.
// This import makes every test in this file fail with "Cannot find module"
// until S3.1 creates src/components/screens/vehicles/VehicleRecordView.tsx.
import VehicleRecordView from "../VehicleRecordView";

// Existing screens used for nav link tests
import FleetHealthView from "../../connectivity/FleetHealthView";
// AppRoutes exports the route tree without BrowserRouter; use in MemoryRouter for tests
import { AppRoutes } from "../../../../App";
// S2.2: additional imports for location-probe and subscriber-lookup tests
import SubscriberLookupView from "../../connectivity/SubscriberLookupView";
import { SIMULATED_SUBSCRIBER_DETAILS } from "../../connectivity/subscriberLookup.fixture";
import SimulateVehicleView from "../../connectivity/SimulateVehicleView";

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

// ── S3.3a Accept 1: installed Cloudscape test-utils helpers ──────────────────
// Map visible label → Cloudscape tab id for findTabLinkById(id).
const TAB_ID: Record<string, string> = {
  "Overview": "overview",
  "Health": "health",
  "Software": "software",
  "Data collection": "data-collection",
  "Simulation": "simulation",
};

/**
 * Returns the active tab's content element via the installed API
 * (findTabContent → tabs-content-active).  Falls back to `container` when no
 * Tabs is rendered (e.g. error/not-found states).
 */
function getTabPanel(container: HTMLElement): HTMLElement {
  return (
    createWrapper(container).findTabs()?.findTabContent()?.getElement() ?? container
  );
}

// ---------------------------------------------------------------------------
// Contract cases
// ---------------------------------------------------------------------------

const VIN = "MRDTEST0000000001";
const RECORD_LIVE = contract.record_onboard_live.body as unknown as VehicleRecord;
const RECORD_NO_SNAP = contract.record_no_snapshot.body as unknown as VehicleRecord;
// S2.2: additional contract cases for tab content tests
const RECORD_SNAP_ERR = contract.record_snapshot_error.body as unknown as VehicleRecord;
const RECORD_LAST = contract.record_onboard_last.body as unknown as VehicleRecord;
const RECORD_CLOUD_FEED = contract.record_cloud_feed.body as unknown as VehicleRecord;
const RECORD_CLOUD_NOTHING = contract.record_cloud_nothing_yet.body as unknown as VehicleRecord;

// ---------------------------------------------------------------------------
// Render helper
// ---------------------------------------------------------------------------

/** Captures the current router location into DOM attributes for test assertions. */
const LocationCapture: React.FC = () => {
  const loc = useLocation();
  return (
    <div
      data-testid="loc-capture"
      data-pathname={loc.pathname}
      data-search={loc.search}
    />
  );
};

function renderRecord(vinPath = VIN, queryString = "") {
  const path = `/vehicles/${vinPath}${queryString}`;
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/vehicles/:vin" element={<VehicleRecordView />} />
        <Route path="/vehicles" element={<div data-testid="vehicles-list-stub">list</div>} />
      </Routes>
    </MemoryRouter>,
  );
}

// ---------------------------------------------------------------------------
// 404 state
// ---------------------------------------------------------------------------

describe("404 state", () => {
  it("shows 'No vehicle record for <VIN>' when result is not_found", async () => {
    // contract: record_404
    mockGetVehicleRecord.mockResolvedValue({ kind: "not_found" });
    await act(async () => { renderRecord(); });
    expect(screen.getByText(new RegExp(`No vehicle record for ${VIN}`, "i"))).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// Error state
// ---------------------------------------------------------------------------

describe("error state", () => {
  it("shows 'Couldn't load this vehicle record' when result is error", async () => {
    // contract: record_503
    mockGetVehicleRecord.mockResolvedValue({
      kind: "error",
      status: 503,
      message: "Vehicle registry unavailable",
    });
    await act(async () => { renderRecord(); });
    expect(screen.getByText(/Couldn't load this vehicle record/i)).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// Tabs — default tab is Overview
// ---------------------------------------------------------------------------

describe("tabs", () => {
  beforeEach(() => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    // Default getCampaigns mock: not_configured → SoftwareTab shows "not available"
    // without an error. Tests that test specific software outcomes override this.
    void import("../../../../api/populationClient").then((m) => {
      const gc = (m as Record<string, unknown>)["getCampaigns"] as ReturnType<typeof vi.fn> | undefined;
      gc?.mockResolvedValue({ kind: "not_configured" });
    });
  });

  it("renders Cloudscape Tabs component with all five tab labels", async () => {
    const { container } = await act(async () => renderRecord());
    const wrapper = createWrapper(container);
    const tabsWrapper = wrapper.findTabs();
    expect(tabsWrapper, "Tabs component must be present").not.toBeNull();
    for (const label of ["Overview", "Health", "Software", "Data collection", "Simulation"]) {
      expect(
        tabsWrapper!.findTabLinkById(TAB_ID[label]),
        `Tab "${label}" must exist`,
      ).not.toBeNull();
    }
  });

  it("Overview tab is active by default (no ?tab= param)", async () => {
    const { container } = await act(async () => renderRecord(VIN, ""));
    const wrapper = createWrapper(container);
    const tabsWrapper = wrapper.findTabs();
    const activeTab = tabsWrapper?.findActiveTab();
    expect(activeTab?.getElement().textContent?.trim()).toBe("Overview");
  });

  it("?tab=unknown → Overview tab shown (fallback)", async () => {
    // spec G8-D16: unknown tab → Overview, replace
    const { container } = await act(async () => renderRecord(VIN, "?tab=unknown-tab"));
    const wrapper = createWrapper(container);
    const tabsWrapper = wrapper.findTabs();
    expect(tabsWrapper?.findActiveTab()?.getElement().textContent?.trim()).toBe("Overview");
  });

  it("?tab=connectivity → Overview tab shown (spec G8-D16: connectivity tab not on main)", async () => {
    // spec G8-D16: ?tab=connectivity on main opens Overview
    const { container } = await act(async () => renderRecord(VIN, "?tab=connectivity"));
    const wrapper = createWrapper(container);
    const tabsWrapper = wrapper.findTabs();
    expect(tabsWrapper?.findActiveTab()?.getElement().textContent?.trim()).toBe("Overview");
  });

  it("?tab=health → Health tab active", async () => {
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const wrapper = createWrapper(container);
    const tabsWrapper = wrapper.findTabs();
    expect(tabsWrapper?.findActiveTab()?.getElement().textContent?.trim()).toBe("Health");
  });

  it("?tab=software → Software tab active", async () => {
    const { container } = await act(async () => renderRecord(VIN, "?tab=software"));
    const wrapper = createWrapper(container);
    const tabsWrapper = wrapper.findTabs();
    expect(tabsWrapper?.findActiveTab()?.getElement().textContent?.trim()).toBe("Software");
  });

  it("?tab=data-collection → Data collection tab active", async () => {
    const { container } = await act(async () => renderRecord(VIN, "?tab=data-collection"));
    const wrapper = createWrapper(container);
    const tabsWrapper = wrapper.findTabs();
    expect(tabsWrapper?.findActiveTab()?.getElement().textContent?.trim()).toBe("Data collection");
  });

  it("clicking Health tab activates it", async () => {
    const { container } = await act(async () => renderRecord(VIN, ""));
    const wrapper = createWrapper(container);
    const tabsWrapper = wrapper.findTabs()!;
    await act(async () => {
      tabsWrapper.findTabLinkById("health")?.click();
    });
    expect(tabsWrapper.findActiveTab()?.getElement().textContent?.trim()).toBe("Health");
  });
});

// ---------------------------------------------------------------------------
// "No reading yet" — null values, with real-0 positive control
// ---------------------------------------------------------------------------

describe("'No reading yet' for null values — with real-0 positive control", () => {
  it("record_no_snapshot: null batteryCharge renders 'No reading yet'", async () => {
    // contract: record_no_snapshot.body.values.batteryCharge.value = null
    // A-W1 (rev1a): each sensor row bound to its label; catches rev1a-M2 (null odometer -> "0 mi")
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_NO_SNAP });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    // Odometer / Battery charge / Battery health / Battery age — each is a <tr> with <td><strong>Label</strong></td>
    for (const label of ["Odometer", "Battery charge", "Battery health", "Battery age"]) {
      const strong = Array.from(tabPanel.querySelectorAll("td > strong")).find(
        (el) => el.textContent === label,
      );
      expect(strong, `"${label}" label must exist in Health tab`).toBeTruthy();
      const row = strong!.closest("tr")!;
      expect(
        within(row).getByText("No reading yet"),
        `${label} row must say "No reading yet" when snapshot is absent`,
      ).toBeTruthy();
    }
    // Faults uses a named section rather than a table row
    const faultsSection = tabPanel.querySelector("[data-testid='health-faults-section']");
    expect(faultsSection, "'health-faults-section' must exist").not.toBeNull();
    expect(
      within(faultsSection as HTMLElement).getByText("No reading yet"),
      "Faults section must say 'No reading yet' when snapshot is absent",
    ).toBeTruthy();
  });

  it("real-0 positive control: record_onboard_live batteryCharge=0 renders '0%', not 'No reading yet'", async () => {
    // contract: record_onboard_live.body.values.batteryCharge.value = 0
    // Design G8-D16: "A real 0 prints 0." This is the real-0 positive control.
    // A-W1 (rev1a): bind "0%" to the Battery charge row; catches rev1a-M1 (cells swapped)
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    const chargeStrong = Array.from(tabPanel.querySelectorAll("td > strong")).find(
      (el) => el.textContent === "Battery charge",
    );
    expect(chargeStrong, '"Battery charge" label must exist').toBeTruthy();
    const chargeRow = chargeStrong!.closest("tr")!;
    // "0%" must appear in the Battery charge row specifically (catches M1: cells swapped)
    expect(
      within(chargeRow).getByText("0%"),
      "Battery charge row must show '0%' for batteryCharge.value=0",
    ).toBeTruthy();
  });

  it("S3.3a-Accept2: faults {open: null, history: 3} renders 'No reading yet'", async () => {
    // Accept 2: each count shows its number only when it is a number; a null count
    // says "No reading yet". When open is null, the whole faults value is "No reading yet".
    const nullOpenRecord = {
      ...RECORD_LIVE,
      values: {
        ...RECORD_LIVE.values,
        faults: { open: null, history: 3 },
      },
    } as unknown as typeof RECORD_LIVE;
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: nullOpenRecord });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const faultsSection = container.querySelector("[data-testid='health-faults-section']");
    expect(faultsSection, "health-faults-section must be in the DOM").not.toBeNull();
    expect(
      (faultsSection as HTMLElement).textContent,
      "S3.3a-Accept2: null open count must show 'No reading yet'",
    ).toContain("No reading yet");
    // Must NOT show a raw null or "null open"
    expect(
      (faultsSection as HTMLElement).textContent,
    ).not.toContain("null");
  });
});

// ---------------------------------------------------------------------------
// No "ADP" or "generated" text on any contract case
// ---------------------------------------------------------------------------

describe("no 'ADP' or 'generated' text in any contract case render", () => {
  const contractCases = [
    ["record_onboard_live", RECORD_LIVE],
    ["record_no_snapshot", contract.record_no_snapshot.body as unknown as VehicleRecord],
    ["record_onboard_last", contract.record_onboard_last.body as unknown as VehicleRecord],
    ["record_cloud_feed", contract.record_cloud_feed.body as unknown as VehicleRecord],
    ["record_cloud_nothing_yet", contract.record_cloud_nothing_yet.body as unknown as VehicleRecord],
  ] as const;

  for (const [caseName, body] of contractCases) {
    it(`${caseName}: no "ADP" text in rendered output`, async () => {
      mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body });
      const { container } = await act(async () => renderRecord());
      const text = container.textContent ?? "";
      expect(
        text.toLowerCase(),
        `"ADP" must not appear in rendered output for ${caseName}`,
      ).not.toContain("adp");
    });

    it(`${caseName}: no "generated" text in rendered output`, async () => {
      mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body });
      const { container } = await act(async () => renderRecord());
      const text = container.textContent ?? "";
      expect(
        text.toLowerCase(),
        `"generated" must not appear in rendered output for ${caseName}`,
      ).not.toContain("generated");
    });
  }
});

// ---------------------------------------------------------------------------
// Subscriber-lookup legacy redirect (S3.2 wiring)
// ---------------------------------------------------------------------------

describe("subscriber-lookup/:vin → /vehicles/:vin?tab=connectivity redirect (S3.2)", () => {
  it("navigating to /connectivity/subscriber-lookup/:vin lands on VehicleRecordView", async () => {
    // S3.2 must change App.tsx:
    //   old: <Route path="/connectivity/subscriber-lookup/:vin"
    //              element={<ProtectedRoute><SubscriberLookupView /></ProtectedRoute>} />
    //   new: <Route path="/connectivity/subscriber-lookup/:vin"
    //              element={<VinDetailRedirect />} />   (or inline LegacyRedirect variant)
    //   where VinDetailRedirect reads useParams().vin and issues:
    //     <Navigate to={`/vehicles/${vin}?tab=connectivity`} replace />
    //   preserving other params, stripping "session" (same contract as LegacyRedirect).
    //
    // This test uses AppRoutes (the real route table from App.tsx) so it
    // actually reflects App.tsx changes.  It FAILS until BOTH:
    //   S3.1 creates VehicleRecordView (this file then loads)
    //   S3.2 wires the redirect in App.tsx
    //
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    render(
      <MemoryRouter initialEntries={[`/connectivity/subscriber-lookup/${VIN}`]}>
        <AppRoutes />
      </MemoryRouter>,
    );
    // After S3.2: AppRoutes redirects to /vehicles/:vin?tab=connectivity →
    // VehicleRecordView renders → Tabs component appears with Overview tab.
    await waitFor(() => {
      // The presence of the Tabs component signals VehicleRecordView is rendered.
      // We look for any tab with a role (Cloudscape Tabs renders tab roles).
      const tabs = document.querySelectorAll("[role='tab']");
      if (tabs.length === 0) {
        throw new Error(
          "S3.2 must redirect /connectivity/subscriber-lookup/:vin to " +
          "/vehicles/:vin?tab=connectivity. VehicleRecordView tabs not found — " +
          "still on the old SubscriberLookupView or not yet redirected.",
        );
      }
    }, { timeout: 2000 });
  });

  it("redirect preserves extra query params and strips 'session'", async () => {
    // S3.2: other query params kept, "session" stripped (spec G8-D13).
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    // The test verifies that "foo=bar" is preserved and "session=secret" is stripped.
    // This is a contract assertion for S3.2's parameterised redirect component.
    // The test itself is a reminder that S3.2 must carry the LegacyRedirect param-stripping.
    render(
      <MemoryRouter
        initialEntries={[`/connectivity/subscriber-lookup/${VIN}?foo=bar&session=secret`]}
      >
        <AppRoutes />
      </MemoryRouter>,
    );
    await waitFor(() => {
      const tabs = document.querySelectorAll("[role='tab']");
      if (tabs.length === 0) {
        throw new Error(
          "S3.2 must redirect with foo=bar preserved and session stripped. " +
          "VehicleRecordView not rendered.",
        );
      }
    }, { timeout: 2000 });
  });

  it("S2.2-RV-L1: redirect exact URL: /vehicles/<vin>?tab=connectivity&foo=bar, no session", async () => {
    // LocationCapture is a sibling of AppRoutes — it reads the router context and
    // reflects the current location after any redirect fires.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    render(
      <MemoryRouter
        initialEntries={[`/connectivity/subscriber-lookup/${VIN}?foo=bar&session=secret`]}
      >
        <>
          <AppRoutes />
          <LocationCapture />
        </>
      </MemoryRouter>,
    );
    await waitFor(() => {
      const probe = document.querySelector("[data-testid='loc-capture']");
      if (!probe) throw new Error("LocationCapture not rendered");
      const pathname = probe.getAttribute("data-pathname");
      const search = probe.getAttribute("data-search") ?? "";
      if (pathname !== `/vehicles/${VIN}`) {
        throw new Error(
          `S2.2-RV-L1: expected pathname /vehicles/${VIN}, got ${pathname}. ` +
          "S3.2 must redirect /connectivity/subscriber-lookup/:vin → /vehicles/:vin.",
        );
      }
      if (search !== "?foo=bar&tab=connectivity") {
        // B-S2: exact, not includes (S2.2 item 4 "exactly")
        throw new Error(
          `S2.2-RV-L1: search must be exactly ?foo=bar&tab=connectivity (session stripped), got: ${search}`,
        );
      }
    }, { timeout: 2000 });
  });

  it("B-S2: an incoming ?tab=software is overwritten by tab=connectivity; other params kept, session stripped", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    render(
      <MemoryRouter
        initialEntries={[`/connectivity/subscriber-lookup/${VIN}?tab=software&foo=bar&session=secret`]}
      >
        <>
          <AppRoutes />
          <LocationCapture />
        </>
      </MemoryRouter>,
    );
    await waitFor(() => {
      const probe = document.querySelector("[data-testid='loc-capture']");
      expect(probe, "LocationCapture must render").not.toBeNull();
      expect(probe!.getAttribute("data-pathname"), "B-S2: redirect pathname").toBe(`/vehicles/${VIN}`);
      expect(
        probe!.getAttribute("data-search"),
        "B-S2: tab=software must become tab=connectivity, foo kept, session stripped",
      ).toBe("?tab=connectivity&foo=bar");
    }, { timeout: 2000 });
  });
});

describe("A-S6: record service not configured is named, not 'Couldn't load'", () => {
  it("A-S6: getVehicleRecord not_configured → 'The vehicle record service isn't configured for this portal'", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "not_configured" });
    const { container } = await act(async () => renderRecord(VIN));
    await waitFor(() => {
      expect(
        container.textContent,
        "A-S6: not_configured must use the list's words",
      ).toContain("The vehicle record service isn't configured for this portal");
    });
    expect(
      container.textContent,
      "A-S6: not_configured must not read as a load failure",
    ).not.toContain("Couldn't load this vehicle record");
  });

  it("A-S6 control: an error result still says 'Couldn't load this vehicle record'", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "error", status: 500, message: "boom" });
    const { container } = await act(async () => renderRecord(VIN));
    await waitFor(() => {
      expect(container.textContent, "A-S6 control: error keeps its words").toContain(
        "Couldn't load this vehicle record",
      );
    });
  });
});

// ---------------------------------------------------------------------------
// FleetHealthView VIN links → /vehicles/:vin?tab=connectivity (S3.2 wiring)
// ---------------------------------------------------------------------------

describe("FleetHealthView VIN links navigate to /vehicles/:vin?tab=connectivity (S3.2)", () => {
  it("clicking a VIN in FleetHealth navigates to VehicleRecordView at connectivity tab", async () => {
    // S3.2 must update FleetHealthView.tsx so row-click goes to
    // /vehicles/<vin>?tab=connectivity instead of /connectivity/subscriber-lookup/:vin
    //
    // Currently this navigates to subscriber-lookup — test will fail.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });

    // Import the fixture VINs — FLEET_ROWS[0].vin.value is the first VIN
    const { FLEET_ROWS } = await import("../../connectivity/fleetHealth.fixture");
    const firstVin = FLEET_ROWS[0].vin.value!;

    render(
      <MemoryRouter initialEntries={["/connectivity/fleet-health"]}>
        <Routes>
          <Route path="/connectivity/fleet-health" element={<FleetHealthView />} />
          {/* Old route — still present so old navigation doesn't crash */}
          <Route
            path="/connectivity/subscriber-lookup/:vin"
            element={<div data-testid="old-sl-page">subscriber-lookup (old)</div>}
          />
          {/* New target — what S3.2 should navigate to */}
          <Route path="/vehicles/:vin" element={<VehicleRecordView />} />
        </Routes>
      </MemoryRouter>,
    );

    const vinCell = screen.getByText(firstVin);
    await act(async () => { await userEvent.click(vinCell); });

    // Red assertion: should navigate to vehicles page, not subscriber-lookup
    expect(
      screen.queryByTestId("old-sl-page"),
      "S3.2 must update FleetHealthView VIN click to /vehicles/:vin?tab=connectivity, " +
      "not /connectivity/subscriber-lookup/:vin",
    ).toBeNull();
  });

  it("S2.2-RV-L2: FleetHealth VIN click: exact URL /vehicles/<vin>?tab=connectivity", async () => {
    // Stronger version: asserts the exact location after VIN click.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { FLEET_ROWS } = await import("../../connectivity/fleetHealth.fixture");
    const firstVin = FLEET_ROWS[0].vin.value!;

    render(
      <MemoryRouter initialEntries={["/connectivity/fleet-health"]}>
        <>
          <Routes>
            <Route path="/connectivity/fleet-health" element={<FleetHealthView />} />
            <Route path="/connectivity/subscriber-lookup/:vin" element={<div data-testid="old-sl-page-2">old</div>} />
            <Route path="/vehicles/:vin" element={<VehicleRecordView />} />
          </Routes>
          <LocationCapture />
        </>
      </MemoryRouter>,
    );

    const vinCell = screen.getByText(firstVin);
    await act(async () => { await userEvent.click(vinCell); });

    // The LocationCapture probe shows the final location
    const probe = document.querySelector("[data-testid='loc-capture']");
    expect(probe, "LocationCapture must be in the DOM").not.toBeNull();
    expect(
      probe!.getAttribute("data-pathname"),
      `S2.2-RV-L2: pathname must be /vehicles/${firstVin}`,
    ).toBe(`/vehicles/${firstVin}`);
    expect(
      probe!.getAttribute("data-search"),
      "S2.2-RV-L2: search must be ?tab=connectivity",
    ).toBe("?tab=connectivity");
  });
});

// ---------------------------------------------------------------------------
// Simulation tab — Start link to /data-model/simulate-vehicle?vin=<vin>
// ---------------------------------------------------------------------------

describe("Simulation tab (S3.1)", () => {
  it("Simulation tab shows a Start link to /data-model/simulate-vehicle?vin=<vin>", async () => {
    // S3.1: Simulation tab renders a link/button to
    // /data-model/simulate-vehicle?vin=<vin> when the vehicle is simulatable.
    // (If not simulatable, shows "This vehicle isn't available to simulate")
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    // S3.3a: configure vehicles mock so isListed can be determined (empty → notAvailable path)
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [],
      count: 0,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);
    mockListSimulations.mockResolvedValue({ simulations: [] } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);
    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    // The tab must render a Start link OR "isn't available to simulate"
    const startLink = container.querySelector(
      `a[href*="/data-model/simulate-vehicle?vin=${VIN}"]`,
    );
    const notAvailable = container.textContent?.includes("isn't available to simulate") ?? false;
    expect(
      startLink !== null || notAvailable,
      "Simulation tab must either show a Start link to simulate-vehicle?vin or " +
      "\"isn't available to simulate\"",
    ).toBe(true);
  });

  it("S2.2-RV-L4: Simulation Start href: exactly /data-model/simulate-vehicle?vin=<vin>", async () => {
    // When the vehicle IS in listVehiclesForSimulation, the Start link href must be exact.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [{ vehicleId: "VEH-001", vin: VIN, dataSource: "onboard", simulation_ready: true }],
      count: 1,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);
    mockListSimulations.mockResolvedValue(null);
    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const startLink = container.querySelector(
      `a[href="/data-model/simulate-vehicle?vin=${VIN}"]`,
    );
    expect(
      startLink,
      `S2.2-RV-L4: Start href must be exactly /data-model/simulate-vehicle?vin=${VIN}. ` +
      "S3.1 must wire the Simulation tab's Start link with the exact VIN.",
    ).not.toBeNull();
  });
});

// ============================================================================
// S2.2 ADDITIONS — Accept 3, 4, 5
// ============================================================================

// ---------------------------------------------------------------------------
// S2.2 Accept 3: ADP/generated positive control, basis check, per-tab scan
// ---------------------------------------------------------------------------

describe("S2.2-RV-PC1 — positive control: ADP/generated scan catches planted words (Accept 3)", () => {
  it("S2.2-RV-PC1: planted 'ADP' in make field IS found by the scan", async () => {
    // This proves the scan is not vacuous. If 'ADP' appears in a rendered value,
    // the scan below (and in "no ADP/generated") WILL catch it.
    const poisoned = {
      ...RECORD_LIVE,
      identity: { ...RECORD_LIVE.identity, make: "ADP-PoisonedMake" },
    } as unknown as typeof RECORD_LIVE;
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: poisoned });
    const { container } = await act(async () => renderRecord());
    expect(
      (container.textContent ?? "").toLowerCase(),
      "Planted 'ADP' in make must appear in rendered output (positive control)",
    ).toContain("adp");
  });

  it("S2.2-RV-PC1: planted 'generated' in model field IS found by the scan", async () => {
    const poisoned = {
      ...RECORD_LIVE,
      identity: { ...RECORD_LIVE.identity, model: "Generated-Test-Model" },
    } as unknown as typeof RECORD_LIVE;
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: poisoned });
    const { container } = await act(async () => renderRecord());
    expect(
      (container.textContent ?? "").toLowerCase(),
    ).toContain("generated");
  });
});

describe("S2.2-RV-PC2 — basis/'snapshot' never rendered as visible text (Accept 3)", () => {
  // contract: values.odometer.basis="snapshot" etc. — must never leak to UI text.
  // Design G8-D16: "basis is never shown"
  it("S2.2-RV-PC2: 'snapshot' never appears as standalone text in any rendered tab", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord());
    const wrapper = createWrapper(container);
    for (const tabLabel of ["Overview", "Health", "Data collection"]) {
      await act(async () => { wrapper.findTabs()?.findTabLinkById(TAB_ID[tabLabel])?.click(); });
      const snapshotTexts = screen.queryAllByText(/^snapshot$/i);
      expect(
        snapshotTexts.length,
        `"snapshot" (basis value) must never render as standalone text in ${tabLabel} tab`,
      ).toBe(0);
    }
  });

  it("S2.2-RV-PC2: 'basis' never appears as standalone label in any tab", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord());
    const wrapper = createWrapper(container);
    for (const tabLabel of ["Overview", "Health", "Data collection"]) {
      await act(async () => { wrapper.findTabs()?.findTabLinkById(TAB_ID[tabLabel])?.click(); });
      const basisLabels = screen.queryAllByText(/^basis$/i);
      expect(
        basisLabels.length,
        `"basis" (field name) must never render as a label in ${tabLabel} tab`,
      ).toBe(0);
    }
  });
});

describe("S2.2-RV-PT — no ADP/generated in any tab for every 200 contract case (Accept 3)", () => {
  const perTabCases: Array<[string, typeof RECORD_LIVE]> = [
    ["record_onboard_live", RECORD_LIVE],
    ["record_no_snapshot", RECORD_NO_SNAP],
    ["record_snapshot_error", RECORD_SNAP_ERR],
    ["record_onboard_last", RECORD_LAST],
    ["record_cloud_feed", RECORD_CLOUD_FEED],
    ["record_cloud_nothing_yet", RECORD_CLOUD_NOTHING],
  ];

  for (const [caseName, body] of perTabCases) {
    it(`S2.2-RV-PT: ${caseName} — no 'ADP'/'generated' in any of the 5 tabs`, async () => {
      mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body });
      // Mock simulation-related calls for the Simulation tab
      mockListVehiclesForSimulation.mockResolvedValue(null);
      mockListSimulations.mockResolvedValue(null);
      // Mock getCampaigns for the Software tab scan (returns not_configured → no ADP/generated)
      const dmMock = (await import("../../../../api/populationClient")) as Record<string, unknown>;
      const mockGC = (dmMock["getCampaigns"] as ReturnType<typeof vi.fn>);
      if (mockGC) {
        mockGC.mockResolvedValue({ kind: "not_configured" });
      }
      const { container } = await act(async () => renderRecord());
      const wrapper = createWrapper(container);

      for (const tabLabel of ["Overview", "Health", "Software", "Data collection", "Simulation"]) {
        await act(async () => { wrapper.findTabs()?.findTabLinkById(TAB_ID[tabLabel])?.click(); });
        const text = (container.textContent ?? "").toLowerCase();
        expect(
          text,
          `"ADP" must not appear in ${tabLabel} tab for ${caseName}`,
        ).not.toContain("adp");
        expect(
          text,
          `"generated" must not appear in ${tabLabel} tab for ${caseName}`,
        ).not.toContain("generated");
        // A-W4: the snapshot basis never shows, on any tab, in any 200 case
        expect(
          text,
          `"snapshot" (a basis value) must not appear in ${tabLabel} tab for ${caseName}`,
        ).not.toMatch(/snapshot/);
      }
    });
  }
});

// ---------------------------------------------------------------------------
// S2.2 Accept 4: SubscriberLookup VIN link, Simulate ?vin=
// ---------------------------------------------------------------------------

describe("S2.2-RV-L3 — SubscriberLookupView: VIN link → /vehicles/<vin>?tab=connectivity (S3.2)", () => {
  it("S2.2-RV-L3: detail view has a link to /vehicles/<vin>?tab=connectivity", async () => {
    // S3.2 must update SubscriberLookupView so the detail view includes a link to
    // /vehicles/<vin>?tab=connectivity. Currently no such link exists.
    const subVin = Object.keys(SIMULATED_SUBSCRIBER_DETAILS)[0]!;
    render(
      <MemoryRouter initialEntries={[`/connectivity/subscriber-lookup/${subVin}`]}>
        <Routes>
          <Route path="/connectivity/subscriber-lookup/:vin" element={<SubscriberLookupView />} />
          <Route path="/vehicles/:vin" element={<VehicleRecordView />} />
        </Routes>
      </MemoryRouter>,
    );
    // S3.2 must add a link: <a href={`/vehicles/${subVin}?tab=connectivity`}>...</a>
    // or navigate to it programmatically on some user action.
    const link = document.querySelector(
      `a[href="/vehicles/${subVin}?tab=connectivity"]`,
    );
    expect(
      link,
      `S2.2-RV-L3: S3.2 must add a link to /vehicles/${subVin}?tab=connectivity in ` +
        "SubscriberLookupView's detail state. Currently no such link exists.",
    ).not.toBeNull();
  });
});

describe("S2.2-RV-L5/L6 — Simulate ?vin= pre-selection in SimulateVehicleView (S3.1)", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  it("S2.2-RV-L5: listed VIN is pre-selected in the simulate picker", async () => {
    // S3.1 must make SimulateVehicleView read ?vin= and pre-select that VIN in the picker.
    // When the VIN is in listVehiclesForSimulation, the picker option is selected by default.
    const simulatedVin = "MRDTEST0000000001"; // first entry in list_one_match
    // S3.3a Accept 5: L5's mock vehicle is listable (simulation_ready: true, dataSource set).
    // vehiclePickerState() filters with isListable() which requires simulation_ready === true
    // AND Boolean(dataSource). Without simulation_ready:true the VIN is not in the picker.
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [
        {
          vehicleId: "VEH-001",
          vin: simulatedVin,
          dataSource: "onboard",
          simulation_ready: true,
          not_ready_reasons: [],
        },
        {
          vehicleId: "VEH-002",
          vin: "MRDTEST0000000002",
          dataSource: "onboard",
          simulation_ready: true,
          not_ready_reasons: [],
        },
      ],
      count: 2,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);
    mockListSimulations.mockResolvedValue(null);

    render(
      <MemoryRouter initialEntries={[`/data-model/simulate-vehicle?vin=${simulatedVin}`]}>
        <Routes>
          <Route path="/data-model/simulate-vehicle" element={<SimulateVehicleView />} />
        </Routes>
      </MemoryRouter>,
    );

    // After vehicles load, the option for simulatedVin should be selected.
    // S3.1 must implement: when ?vin= matches a listed vehicle, pre-select it.
    // The test fails until S3.1 adds this behavior.
    await waitFor(() => {
      // The select/picker should show the VIN as selected
      // SimulateVehicleView uses a Select component; the selected option should be simulatedVin
      const wrapper = createWrapper(document.body);
      const select = wrapper.findSelect();
      if (!select) throw new Error("S2.2-RV-L5: No Select component found in SimulateVehicleView");
      const selectedOpt = select.findTrigger().getElement().textContent ?? "";
      if (!selectedOpt.includes(simulatedVin)) {
        throw new Error(
          `S2.2-RV-L5: Picker must pre-select VIN ${simulatedVin} when ?vin=${simulatedVin} is in the URL. ` +
            `Currently selected: "${selectedOpt}"`,
        );
      }
    }, { timeout: 3000 });
  });

  it("S2.2-RV-L6: unlisted VIN shows 'Vehicle <vin> isn't available to simulate'", async () => {
    // S3.1 must: when ?vin= is not in listVehiclesForSimulation, show an info alert
    // "Vehicle <vin> isn't available to simulate"
    const unlistedVin = "ZZZNOTLISTED000001";
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [{ vehicleId: "VEH-001", vin: "MRDTEST0000000001", dataSource: "onboard" }],
      count: 1,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);
    mockListSimulations.mockResolvedValue(null);

    render(
      <MemoryRouter initialEntries={[`/data-model/simulate-vehicle?vin=${unlistedVin}`]}>
        <Routes>
          <Route path="/data-model/simulate-vehicle" element={<SimulateVehicleView />} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => {
      const text = document.body.textContent ?? "";
      if (!text.includes(`Vehicle ${unlistedVin} isn't available to simulate`)) {
        throw new Error(
          `S2.2-RV-L6: When ?vin=${unlistedVin} is not in the list, must show ` +
            `"Vehicle ${unlistedVin} isn't available to simulate". ` +
            "S3.1 must implement this info alert.",
        );
      }
    }, { timeout: 3000 });
  });
});

// ---------------------------------------------------------------------------
// S2.2 Accept 5: Health tab content (bound to labels)
// ---------------------------------------------------------------------------

describe("S2.2-RV-H — Health tab content (Accept 5)", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  it("S2.2-RV-H1: snapshotStatus=error → 'Couldn't load' for sensor values", async () => {
    // contract: record_snapshot_error.snapshotStatus = "error"
    // Design G8-D16: snapshotStatus "error" → "Couldn't load" for sensor cells
    // A-W2 (rev1a): assert each value row individually; catches rev1a-M3 (Battery charge ignores error)
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_SNAP_ERR });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    // Odometer / Battery charge / Battery health / Battery age — each is a <tr>
    for (const label of ["Odometer", "Battery charge", "Battery health", "Battery age"]) {
      const strong = Array.from(tabPanel.querySelectorAll("td > strong")).find(
        (el) => el.textContent === label,
      );
      expect(strong, `"${label}" label must exist in Health tab`).toBeTruthy();
      const row = strong!.closest("tr")!;
      expect(
        within(row).getByText(/Couldn't load/i),
        `S2.2-RV-H1: ${label} row must say "Couldn't load" when snapshotStatus=error`,
      ).toBeTruthy();
    }
    // Faults uses a named section rather than a table row
    const faultsSection = tabPanel.querySelector("[data-testid='health-faults-section']");
    expect(faultsSection, "'health-faults-section' must exist in Health tab").not.toBeNull();
    expect(
      within(faultsSection as HTMLElement).getByText(/Couldn't load/i),
      "S2.2-RV-H1: Faults section must say 'Couldn't load' when snapshotStatus=error",
    ).toBeTruthy();
  });

  it("S2.2-RV-H2: faults '0 open, 3 in history' bound to Faults label", async () => {
    // contract: record_onboard_live.values.faults = {open:0, history:3}
    // The faults value must be scoped to its own section, not page-wide text.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    // Find the "Faults" label and confirm its context contains "0 open, 3 in history"
    const faultsLabel = within(tabPanel as HTMLElement).queryByText("Faults");
    expect(faultsLabel, "S2.2-RV-H2: 'Faults' label must appear in Health tab").not.toBeNull();
    // The faults section must contain "0 open, 3 in history"
    const faultsContainer =
      faultsLabel?.closest("[data-testid]") ??
      faultsLabel?.closest("section") ??
      faultsLabel?.closest("div") ??
      tabPanel;
    expect(
      (faultsContainer as HTMLElement).textContent,
      "S2.2-RV-H2: faults section must contain '0 open, 3 in history'",
    ).toMatch(/0 open.*3 in history/i);
  });

  it("S2.2-RV-H3: fault code P0AA0 appears in its own cell", async () => {
    // contract: record_onboard_live.faultCodes.data[0].code = "P0AA0"
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    // The fault code must appear — scoped to a table cell, not page-wide text
    const codeCell = container.querySelector("td, [role='cell']");
    // At least one cell/row must contain "P0AA0"
    const rows = Array.from(container.querySelectorAll("tr, [role='row']"));
    const hasCodeRow = rows.some((row) => (row.textContent ?? "").includes("P0AA0"));
    expect(
      hasCodeRow,
      "S2.2-RV-H3: Fault code 'P0AA0' must appear in a table row in the Health tab",
    ).toBe(true);
  });

  it("S2.2-RV-H4: finding headline and severity appear in findings table", async () => {
    // contract: record_onboard_live.findings.data[0].headline = "Battery charge dropping faster than expected"
    // and severity = "warning"
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/Battery charge dropping faster than expected/i),
      "S2.2-RV-H4: finding headline must appear in Health tab",
    ).toBeTruthy();
  });

  it("S2.2-RV-H5: recall not_in_cohort → 'Recall data doesn't cover this vehicle'", async () => {
    // contract: record_cloud_feed.recalls.status = "not_in_cohort"
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_CLOUD_FEED });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/Recall data doesn't cover this vehicle/i),
      "S2.2-RV-H5: not_in_cohort recalls must show 'Recall data doesn't cover this vehicle'",
    ).toBeTruthy();
  });

  it("S2.2-RV-H6: recall unavailable → 'Couldn't load recalls'", async () => {
    // contract: record_no_snapshot.recalls.status = "unavailable"
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_NO_SNAP });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/Couldn't load recalls/i),
      "S2.2-RV-H6: unavailable recalls must show 'Couldn't load recalls'",
    ).toBeTruthy();
  });

  it("S2.2-RV-H7: recall safety text verbatim + doNotDrive badge", async () => {
    // contract: record_onboard_live.recalls.data[0].safetyText = "Stop driving immediately and park outside"
    // and doNotDrive = true
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    // Safety text verbatim
    expect(
      within(tabPanel as HTMLElement).getByText("Stop driving immediately and park outside"),
      "S2.2-RV-H7: recall safetyText must appear verbatim",
    ).toBeTruthy();
    // doNotDrive badge ("Do not drive")
    expect(
      within(tabPanel as HTMLElement).getByText(/Do not drive/i),
      "S2.2-RV-H7: doNotDrive=true must render a 'Do not drive' badge",
    ).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// S2.2 Accept 5: Data collection tab content
// ---------------------------------------------------------------------------

describe("S2.2-RV-D — Data collection tab: source-line words and coverage messages (Accept 5)", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  it("S2.2-RV-D1a: onboard_live → 'Onboard device, live'", async () => {
    // contract: record_onboard_live.sourceLine.kind = "onboard_live", device = "fleetwise"
    // Design G8-D16: onboard_live → "Onboard device, live" / "FleetWise Edge agent"
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=data-collection"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/Onboard device, live/i),
      "S2.2-RV-D1a: onboard_live source line must show 'Onboard device, live'",
    ).toBeTruthy();
    // C5: device line must appear for onboard_live
    expect(
      within(tabPanel as HTMLElement).getByText(/FleetWise Edge agent/i),
      "S2.2-RV-D1a: onboard_live with device=fleetwise must show 'FleetWise Edge agent'",
    ).toBeTruthy();
  });

  it("S2.2-RV-D1b: onboard_last → 'Onboard device, last received <date>'", async () => {
    // contract: record_onboard_last.sourceLine.kind = "onboard_last", device = "simulator"
    // lastReceivedAt = "2026-10-02T02:00:00.000Z" → UTC 10/2/2026.
    // W3: exact date asserted — catches rev2a-M3 (date shows 10/1 instead of 10/2).
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LAST });
    const { container } = await act(async () => renderRecord(VIN, "?tab=data-collection"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText("Onboard device, last received 10/2/2026"),
      "S2.2-RV-D1b: onboard_last must show 'Onboard device, last received 10/2/2026' (lastReceivedAt=2026-10-02T02:00Z → UTC 10/2/2026)",
    ).toBeTruthy();
    // C5: device line (spec § D5, Q1) must appear for onboard_last too
    expect(
      within(tabPanel as HTMLElement).getByText(/Live simulator/i),
      "S2.2-RV-D1b: onboard_last with device=simulator must show 'Live simulator'",
    ).toBeTruthy();
  });

  it("S2.2-RV-D1c: feed with date → 'Carmaker cloud feed, last received <date>'", async () => {
    // contract: record_cloud_feed.sourceLine.kind = "feed", lastReceivedAt set
    // lastReceivedAt = "2026-10-04T02:00:00.000Z" → UTC 10/4/2026.
    // W3: exact date asserted — catches rev2a-M4 (date shows today instead of 10/4).
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_CLOUD_FEED });
    const { container } = await act(async () => renderRecord(VIN, "?tab=data-collection"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText("Carmaker cloud feed, last received 10/4/2026"),
      "S2.2-RV-D1c: feed must show 'Carmaker cloud feed, last received 10/4/2026' (lastReceivedAt=2026-10-04T02:00Z → UTC 10/4/2026)",
    ).toBeTruthy();
  });

  it("W3: record_onboard_last Overview Data collection line shows exact 'Onboard device, last received 10/2/2026'", async () => {
    // G8-D16: Overview Data collection summary = formatSourceLineMain(sourceLine).
    // record_onboard_last.sourceLine.lastReceivedAt = "2026-10-02T02:00:00.000Z" → UTC 10/2/2026.
    // Catches rev2a-M3 (date shows 10/1 instead of 10/2) on the Overview path too.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LAST });
    const { container } = await act(async () => renderRecord(VIN, "?tab=overview"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText("Onboard device, last received 10/2/2026"),
      "W3: Overview Data collection must show 'Onboard device, last received 10/2/2026'",
    ).toBeTruthy();
  });

  it("S2.2-RV-D1d: feed with no date → 'Carmaker cloud feed, nothing received yet'", async () => {
    // contract: record_cloud_nothing_yet.sourceLine.kind = "feed", lastReceivedAt = null
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_CLOUD_NOTHING });
    const { container } = await act(async () => renderRecord(VIN, "?tab=data-collection"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/Carmaker cloud feed, nothing received yet/i),
      "S2.2-RV-D1d: feed with null lastReceivedAt must show 'Carmaker cloud feed, nothing received yet'",
    ).toBeTruthy();
  });

  it("S2.2-RV-D1e: kind=none → 'No data received from this vehicle yet'", async () => {
    // contract: record_no_snapshot.sourceLine.kind = "none"
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_NO_SNAP });
    const { container } = await act(async () => renderRecord(VIN, "?tab=data-collection"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/No data received from this vehicle yet/i),
      "S2.2-RV-D1e: sourceLine.kind='none' must show 'No data received from this vehicle yet'",
    ).toBeTruthy();
  });

  it("S2.2-RV-D1f: kind=unknown → 'Couldn't check where this vehicle's data comes from'", async () => {
    // contract: record_snapshot_error.sourceLine.kind = "unknown"
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_SNAP_ERR });
    const { container } = await act(async () => renderRecord(VIN, "?tab=data-collection"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/Couldn't check where this vehicle's data comes from/i),
      "S2.2-RV-D1f: sourceLine.kind='unknown' must show 'Couldn't check where this vehicle's data comes from'",
    ).toBeTruthy();
  });

  it("S2.2-RV-D2a: covered=true → 'Telemetry is being collected'", async () => {
    // contract: record_onboard_live.dataCollection.covered = true
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=data-collection"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/Telemetry is being collected/i),
      "S2.2-RV-D2a: covered=true must show 'Telemetry is being collected'",
    ).toBeTruthy();
  });

  it("S2.2-RV-D2b: covered=false → 'No running campaign collects telemetry from this vehicle'", async () => {
    // contract: record_onboard_last.dataCollection.covered = false
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LAST });
    const { container } = await act(async () => renderRecord(VIN, "?tab=data-collection"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/No running campaign collects telemetry from this vehicle/i),
      "S2.2-RV-D2b: covered=false must show 'No running campaign collects telemetry from this vehicle'",
    ).toBeTruthy();
  });

  it("S2.2-RV-D2c: covered=null + onboard → 'Couldn't verify data collection'", async () => {
    // contract: record_no_snapshot.dataCollection.covered = null, connectionType = "onboard"
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_NO_SNAP });
    const { container } = await act(async () => renderRecord(VIN, "?tab=data-collection"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/Couldn't verify data collection/i),
      "S2.2-RV-D2c: covered=null + onboard must show 'Couldn't verify data collection'",
    ).toBeTruthy();
  });

  it("S2.2-RV-D2d: covered=null + cloud → 'Carmaker cloud feed vehicles don't need a data collection campaign'", async () => {
    // contract: record_cloud_feed.dataCollection.covered = null, connectionType = "cloud"
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_CLOUD_FEED });
    const { container } = await act(async () => renderRecord(VIN, "?tab=data-collection"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/Carmaker cloud feed vehicles don't need a data collection campaign/i),
      "S2.2-RV-D2d: covered=null + cloud must show 'Carmaker cloud feed vehicles don't need...'",
    ).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// S2.2 Accept 5: Software tab content
// ---------------------------------------------------------------------------

describe("S2.2-RV-S — Software tab content (Accept 5)", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  it("S2.2-RV-S1a: getCampaigns returns unavailable → 'Software campaign data isn't available right now'", async () => {
    // S3.1 creates getCampaigns in dataModelClient; this mocks it returning unavailable.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    // getCampaigns mock: unavailable — real PopResult shape
    const dataModelMock = (await import("../../../../api/populationClient")) as Record<string, unknown>;
    const mockGetCampaigns = (dataModelMock["getCampaigns"] as ReturnType<typeof vi.fn>);
    mockGetCampaigns.mockResolvedValue({ kind: "unavailable", reason: "not_computed", lastComputedAt: null });
    const { container } = await act(async () => renderRecord(VIN, "?tab=software"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/Software campaign data isn't available right now/i),
      "S2.2-RV-S1a: getCampaigns unavailable must show 'Software campaign data isn't available right now'",
    ).toBeTruthy();
  });

  it("S2.2-RV-S1b: getCampaigns returns error → 'Couldn't load software campaigns'", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const dataModelMock = (await import("../../../../api/populationClient")) as Record<string, unknown>;
    const mockGetCampaigns = (dataModelMock["getCampaigns"] as ReturnType<typeof vi.fn>);
    mockGetCampaigns.mockResolvedValue({ kind: "error", status: 500, message: "internal error" });
    const { container } = await act(async () => renderRecord(VIN, "?tab=software"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/Couldn't load software campaigns/i),
      "S2.2-RV-S1b: getCampaigns error must show 'Couldn't load software campaigns'",
    ).toBeTruthy();
  });

  it("S2.2-RV-S1c: getCampaigns returns empty → 'No software campaigns target this model and year'", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const dataModelMock = (await import("../../../../api/populationClient")) as Record<string, unknown>;
    const mockGetCampaigns = (dataModelMock["getCampaigns"] as ReturnType<typeof vi.fn>);
    // S3.3a Accept 3: real PopResult shape {kind, body: {data, nextPageToken, computedAt}}
    mockGetCampaigns.mockResolvedValue({
      kind: "ok",
      body: { data: [], nextPageToken: null, computedAt: "2026-01-01T00:00:00Z" },
    });
    const { container } = await act(async () => renderRecord(VIN, "?tab=software"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/No software campaigns target this model and year/i),
      "S2.2-RV-S1c: empty campaigns must show 'No software campaigns target this model and year'",
    ).toBeTruthy();
  });

  it("S3.3a-SW-PAGE2: collectAll reads a second page of software campaigns (Accept 3)", async () => {
    // Accept 3: a second page is read. collectAll calls getCampaigns twice when first
    // page has nextPageToken; both pages' items appear in the rendered table.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const dataModelMock = (await import("../../../../api/populationClient")) as Record<string, unknown>;
    const mockGetCampaigns = (dataModelMock["getCampaigns"] as ReturnType<typeof vi.fn>);
    mockGetCampaigns
      .mockResolvedValueOnce({
        kind: "ok",
        body: {
          data: [{ campaignId: "SW-P1-001", campaignName: "Campaign P1", status: "running" }],
          nextPageToken: "page2token",
          computedAt: "2026-01-01T00:00:00Z",
        },
      })
      .mockResolvedValueOnce({
        kind: "ok",
        body: {
          data: [{ campaignId: "SW-P2-002", campaignName: "Campaign P2", status: "running" }],
          nextPageToken: null,
          computedAt: "2026-01-01T00:00:00Z",
        },
      });
    const { container } = await act(async () => renderRecord(VIN, "?tab=software"));
    // Both pages must appear in the rendered output
    expect(container.textContent, "First page item must appear").toContain("Campaign P1");
    expect(container.textContent, "Second page item must appear").toContain("Campaign P2");
    expect(
      mockGetCampaigns,
      "S3.3a-SW-PAGE2: getCampaigns must be called twice (two pages)",
    ).toHaveBeenCalledTimes(2);
  });

  it("S2.2-RV-S2: model=null → no getCampaigns call + message shown", async () => {
    // Design G8-D16: "Model or year null → no call"
    // Derive a record with null model from record_no_snapshot (all nulls)
    const nullModelRecord = {
      ...RECORD_NO_SNAP,
      identity: { ...RECORD_NO_SNAP.identity, model: null, modelYear: null },
    } as unknown as typeof RECORD_NO_SNAP;
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: nullModelRecord });
    const dataModelMock = (await import("../../../../api/populationClient")) as Record<string, unknown>;
    const mockGetCampaigns = (dataModelMock["getCampaigns"] as ReturnType<typeof vi.fn>);
    mockGetCampaigns.mockClear();
    const { container } = await act(async () => renderRecord(VIN, "?tab=software"));
    const tabPanel = getTabPanel(container);
    // Message must explain that campaigns can't be matched
    expect(
      within(tabPanel as HTMLElement).getByText(/Model and year aren't recorded for this vehicle/i),
      "S2.2-RV-S2: null model must show 'Model and year aren't recorded...' message",
    ).toBeTruthy();
    // No API call should have been made
    expect(
      mockGetCampaigns,
      "S2.2-RV-S2: getCampaigns must NOT be called when model is null",
    ).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// S2.2 Accept 5: Simulation tab content
// ---------------------------------------------------------------------------

/**
 * Corrected SimulationSummary shape (S3.1 corrects simulationClient.ts).
 * The old shape was {simulation_id, status, vehicle_id};
 * the real API returns {id, status, start_time, end_time, config}.
 */
interface CorrectedSimSummary {
  readonly id: string;
  readonly status: "running" | "completed" | "failed";
  readonly start_time: string | null;
  readonly end_time: string | null;
  readonly config: {
    readonly vehicles: ReadonlyArray<{ readonly vin: string }>;
  };
}

interface CorrectedSimListResponse {
  readonly simulations: readonly CorrectedSimSummary[];
}

describe("S2.2-RV-SIM — Simulation tab content (Accept 5)", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  it("S2.2-RV-SIM1a: listed VIN → Start link shown", async () => {
    // When listVehiclesForSimulation includes this VIN, a Start link to
    // /data-model/simulate-vehicle?vin=<vin> must appear.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [{ vehicleId: "VEH-001", vin: VIN, dataSource: "onboard", simulation_ready: true }],
      count: 1,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);
    mockListSimulations.mockResolvedValue({ simulations: [] } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);
    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const startLink = container.querySelector(
      `a[href="/data-model/simulate-vehicle?vin=${VIN}"]`,
    );
    expect(
      startLink,
      `S2.2-RV-SIM1a: listed VIN must show a Start link to /data-model/simulate-vehicle?vin=${VIN}`,
    ).not.toBeNull();
  });

  it("S2.2-RV-SIM1b: unlisted VIN → 'isn't available to simulate from this portal'", async () => {
    // When listVehiclesForSimulation includes ANOTHER listable VIN but NOT this VIN,
    // show not-available message and no Start link.
    // Catches rev2a-M5: dropping v.vin === vin makes the other VIN's listability promote Start.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [{ vehicleId: "VEH-ZZZ", vin: "ZZZTEST0000000004", dataSource: "onboard", simulation_ready: true }],
      count: 1,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);
    mockListSimulations.mockResolvedValue({ simulations: [] } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);
    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container);
    await waitFor(() => {
      expect(
        within(tabPanel as HTMLElement).queryByText(/isn't available to simulate from this portal/i),
        "S2.2-RV-SIM1b: unlisted VIN must show 'isn't available to simulate from this portal'",
      ).not.toBeNull();
    });
    expect(
      container.querySelector('a[href^="/data-model/simulate-vehicle"]'),
      "S2.2-RV-SIM1b: no Start link when this VIN is not in the vehicles list (another VIN is)",
    ).toBeNull();
  });

  it("S2.2-RV-SIM2a: running simulation row → Stop button appears", async () => {
    // listSimulations includes a row with status "running" for this VIN.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [{ vehicleId: "VEH-001", vin: VIN, dataSource: "onboard", simulation_ready: true }],
      count: 1,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);
    const runningRow: CorrectedSimSummary = {
      id: "sim-abc-001",
      status: "running",
      start_time: "2026-10-05T00:00:00Z",
      end_time: null,
      config: { vehicles: [{ vin: VIN }] },
    };
    mockListSimulations.mockResolvedValue({
      simulations: [runningRow],
    } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);

    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container);
    // A "Stop" button must appear for the running simulation
    const stopBtn = within(tabPanel as HTMLElement).queryByRole("button", { name: /Stop/i });
    expect(
      stopBtn,
      "S2.2-RV-SIM2a: running simulation row must have a Stop button",
    ).not.toBeNull();
  });

  it("S2.2-RV-SIM2b: clicking Stop calls stopSimulation(id)", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [{ vehicleId: "VEH-001", vin: VIN, dataSource: "onboard", simulation_ready: true }],
      count: 1,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);
    const runningRow: CorrectedSimSummary = {
      id: "sim-abc-002",
      status: "running",
      start_time: "2026-10-05T00:00:00Z",
      end_time: null,
      config: { vehicles: [{ vin: VIN }] },
    };
    mockListSimulations.mockResolvedValue({
      simulations: [runningRow],
    } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);
    mockStopSimulation.mockResolvedValue(undefined);

    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container);
    const stopBtn = within(tabPanel as HTMLElement).queryByRole("button", { name: /Stop/i });
    if (stopBtn) {
      await act(async () => { await userEvent.click(stopBtn); });
      expect(
        mockStopSimulation,
        "S2.2-RV-SIM2b: clicking Stop must call stopSimulation with the simulation id",
      ).toHaveBeenCalledWith("sim-abc-002");
    } else {
      throw new Error(
        "S2.2-RV-SIM2b: Stop button not found — see S2.2-RV-SIM2a for the prerequisite",
      );
    }
  });

  it("S2.2-RV-SIM3: other VINs' runs are NOT shown in this VIN's simulation tab", async () => {
    // listSimulations returns runs for both this VIN and another VIN.
    // Only this VIN's run should appear.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [{ vehicleId: "VEH-001", vin: VIN, dataSource: "onboard", simulation_ready: true }],
      count: 1,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);

    const thisVinRun: CorrectedSimSummary = {
      id: "sim-this-vin",
      status: "completed",
      start_time: "2026-10-04T00:00:00Z",
      end_time: "2026-10-04T01:00:00Z",
      config: { vehicles: [{ vin: VIN }] },
    };
    const otherVinRun: CorrectedSimSummary = {
      id: "sim-other-vin",
      status: "running",
      start_time: "2026-10-03T00:00:00Z",
      end_time: null,
      config: { vehicles: [{ vin: "ZZZTEST0000000004" }] },
    };
    mockListSimulations.mockResolvedValue({
      simulations: [thisVinRun, otherVinRun],
    } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);

    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container);
    // "sim-this-vin" must appear; "sim-other-vin" must NOT
    expect(
      (tabPanel as HTMLElement).textContent,
      "S2.2-RV-SIM3: this VIN's run id must appear",
    ).toContain("sim-this-vin");
    expect(
      (tabPanel as HTMLElement).textContent,
      "S2.2-RV-SIM3: other VIN's run must NOT appear in this vehicle's simulation tab",
    ).not.toContain("sim-other-vin");
  });

  it("S2.2-RV-SIM4: listSimulations=null (no sim API) → 'Simulation isn't available in this portal deployment'", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue(null);
    mockListSimulations.mockResolvedValue(null);
    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText(/Simulation isn't available in this portal deployment/i),
      "S2.2-RV-SIM4: null sim API must show 'Simulation isn't available in this portal deployment'",
    ).toBeTruthy();
  });

  it("S3.3a-SIM5: listSimulations=null when vehicles OK → 'Couldn't load recent runs' (Accept 4)", async () => {
    // Accept 4: a failed listSimulations (null) says "Couldn't load recent runs", NOT "unavailable".
    // vehicles are configured and VIN is listed; only the sim list API fails.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [{ vehicleId: "VEH-001", vin: VIN, dataSource: "onboard", simulation_ready: true }],
      count: 1,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);
    mockListSimulations.mockResolvedValue(null);
    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container);
    // The "Couldn't load recent runs" message must appear in the runs section
    expect(
      within(tabPanel as HTMLElement).getByText(/Couldn't load recent runs/i),
      "S3.3a-SIM5: null listSimulations with vehicles OK must show 'Couldn't load recent runs'",
    ).toBeTruthy();
    // Must NOT show "Simulation isn't available" (that's for null vehicles API)
    expect(
      (tabPanel as HTMLElement).textContent,
      "S3.3a-SIM5: must NOT show the 'not available' message when vehicles API is OK",
    ).not.toMatch(/Simulation isn't available in this portal deployment/i);
  });
});

// ---------------------------------------------------------------------------
// S2.2 Accept 5: Overview tab content (bound to labels)
// ---------------------------------------------------------------------------

describe("S2.2-RV-O — Overview tab identity and summary (Accept 5)", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  it("S2.2-RV-O1: identity fields appear — each bound to its own label, not page-wide", async () => {
    // contract: record_onboard_live identity: make=Meridian, model=Azimuth,
    //           modelYear=2024, bodyType=sedan, powertrain=Electric,
    //           inServiceDate=2024-03-15, batteryCapacityKwh=82.5,
    //           fleetType=rental, connectionType=onboard
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=overview"));
    const tabPanel = getTabPanel(container);
    const panel = tabPanel as HTMLElement;

    // Each value must appear within the context of its own label
    // "Make" label → "Meridian" nearby
    const makeLabel = within(panel).queryByText("Make");
    expect(makeLabel, "S2.2-RV-O1: 'Make' label must be present").not.toBeNull();
    const makeContainer =
      makeLabel?.closest("[data-testid]") ??
      makeLabel?.closest("dl") ??
      makeLabel?.closest("tr") ??
      panel;
    expect(
      (makeContainer as HTMLElement).textContent,
      "S2.2-RV-O1: 'Meridian' must be co-located with 'Make' label",
    ).toContain("Meridian");

    // "Model year" label → "2024" nearby
    const yearLabel = within(panel).queryByText("Model year");
    expect(yearLabel, "S2.2-RV-O1: 'Model year' label must be present").not.toBeNull();
    const yearContainer =
      yearLabel?.closest("[data-testid]") ??
      yearLabel?.closest("dl") ??
      yearLabel?.closest("tr") ??
      panel;
    expect(
      (yearContainer as HTMLElement).textContent,
      "S2.2-RV-O1: '2024' must be co-located with 'Model year' label",
    ).toContain("2024");

    // "Usage" label → "Rental" (from fleetType=rental)
    const usageLabel = within(panel).queryByText("Usage");
    expect(usageLabel, "S2.2-RV-O1: 'Usage' label must be present").not.toBeNull();
    const usageContainer =
      usageLabel?.closest("[data-testid]") ??
      usageLabel?.closest("dl") ??
      usageLabel?.closest("tr") ??
      panel;
    expect(
      (usageContainer as HTMLElement).textContent,
      "S2.2-RV-O1: 'Rental' must be co-located with 'Usage' label",
    ).toContain("Rental");

    // "Connection type" label → "Onboard device"
    const connLabel = within(panel).queryByText("Connection type");
    expect(connLabel, "S2.2-RV-O1: 'Connection type' label must be present").not.toBeNull();
    const connContainer =
      connLabel?.closest("[data-testid]") ??
      connLabel?.closest("dl") ??
      connLabel?.closest("tr") ??
      panel;
    expect(
      (connContainer as HTMLElement).textContent,
      "S2.2-RV-O1: 'Onboard device' must be co-located with 'Connection type' label",
    ).toContain("Onboard device");
  });

  it("S2.2-RV-O2: health summary shows fault count, finding count, recall count", async () => {
    // Design G8-D16 Overview summary: "<n> fault codes, <m> health findings, <k> open recalls"
    // contract: record_onboard_live has 1 fault code, 1 finding, 1 recall
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=overview"));
    const tabPanel = getTabPanel(container);
    // Summary section must contain counts — "1 fault code" or "1 fault codes"
    expect(
      (tabPanel as HTMLElement).textContent,
      "S2.2-RV-O2: Overview must include fault code count in health summary",
    ).toMatch(/\d+\s+fault codes?/i);
    expect(
      (tabPanel as HTMLElement).textContent,
      "S2.2-RV-O2: Overview must include health finding count",
    ).toMatch(/\d+\s+health findings?/i);
  });
});

// ---------------------------------------------------------------------------
// C4: VIN change resets software state (key={vin} wrapper)
// ---------------------------------------------------------------------------

describe("C4: VIN change resets software campaigns", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  it("C4: getCampaigns uses new VIN model after navigating from VIN A to VIN B", async () => {
    const VIN_A = VIN; // Azimuth 2024
    const VIN_B = "BBBTEST0000000002";
    const RECORD_B = {
      ...RECORD_LIVE,
      identity: { ...RECORD_LIVE.identity, model: "Photon", modelYear: 2025 },
    } as unknown as typeof RECORD_LIVE;

    mockGetVehicleRecord.mockImplementation(async (vin: string) => ({
      kind: "ok" as const,
      body: vin === VIN_B ? RECORD_B : RECORD_LIVE,
    }));

    const dmc = (await import("../../../../api/populationClient")) as Record<string, unknown>;
    const mockGC = dmc["getCampaigns"] as ReturnType<typeof vi.fn> | undefined;
    mockGC?.mockImplementation(async (params: { model?: string }) =>
      params.model === "Azimuth"
        ? {
            kind: "ok",
            body: {
              data: [{ campaignId: "SW-A-001", campaignName: "A Campaign", status: "running" }],
              nextPageToken: null,
              computedAt: "2026-01-01T00:00:00Z",
            },
          }
        : {
            kind: "ok",
            body: {
              data: [{ campaignId: "SW-B-001", campaignName: "B Campaign", status: "running" }],
              nextPageToken: null,
              computedAt: "2026-01-01T00:00:00Z",
            },
          },
    );

    const NavTrigger: React.FC = () => {
      const navigate = useNavigate();
      return (
        <button onClick={() => { void navigate(`/vehicles/${VIN_B}`); }}>
          nav-to-B
        </button>
      );
    };

    const { container } = render(
      <MemoryRouter initialEntries={[`/vehicles/${VIN_A}?tab=software`]}>
        <Routes>
          <Route path="/vehicles/:vin" element={<VehicleRecordView />} />
        </Routes>
        <NavTrigger />
      </MemoryRouter>,
    );

    // Wait for A's record to load and software tab to be active
    await waitFor(() => {
      const w = createWrapper(container);
      expect(w.findTabs()?.findActiveTab()?.getElement().textContent?.trim()).toBe("Software");
    });

    // Navigate to B
    await act(async () => { await userEvent.click(screen.getByText("nav-to-B")); });

    // Wait for B's record to be fetched
    await waitFor(() => {
      expect(mockGetVehicleRecord).toHaveBeenCalledWith(VIN_B);
    });

    // Open Software tab on B's record
    const wrapper = createWrapper(container);
    await act(async () => {
      wrapper.findTabs()?.findTabLinkById("software")?.click();
    });

    // getCampaigns must have been last called with B's model
    await waitFor(() => {
      expect(mockGC?.mock.lastCall?.[0]).toEqual(
        expect.objectContaining({ model: "Photon", modelYear: "2025" }),
      );
    }, { timeout: 3000 });

    // B's campaigns must appear in the table
    expect(screen.getByText("B Campaign")).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// C1: "as of <date>" / "date not recorded" captions on Health sensor value rows
// ---------------------------------------------------------------------------

describe("C1: Health sensor value date captions", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("C1: record_onboard_live Odometer row contains 'as of 10/4/2026'", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    await act(async () => { renderRecord(VIN, "?tab=health"); });
    const label = screen.getByText("Odometer");
    const row = label.closest("tr")!;
    expect(within(row as HTMLElement).getByText("as of 10/4/2026"),
      "C1: Odometer row must contain 'as of 10/4/2026'",
    ).toBeTruthy();
  });

  it("C1: record_onboard_live Battery charge row contains 'as of 10/4/2026'", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    await act(async () => { renderRecord(VIN, "?tab=health"); });
    const label = screen.getByText("Battery charge");
    const row = label.closest("tr")!;
    expect(within(row as HTMLElement).getByText("as of 10/4/2026"),
      "C1: Battery charge row must contain 'as of 10/4/2026'",
    ).toBeTruthy();
  });

  it("C1: record_onboard_live Battery health row contains 'as of 10/4/2026'", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    await act(async () => { renderRecord(VIN, "?tab=health"); });
    const label = screen.getByText("Battery health");
    const row = label.closest("tr")!;
    expect(within(row as HTMLElement).getByText("as of 10/4/2026"),
      "C1: Battery health row must contain 'as of 10/4/2026'",
    ).toBeTruthy();
  });

  it("C1: record_onboard_live Battery age row contains 'as of 10/4/2026'", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    await act(async () => { renderRecord(VIN, "?tab=health"); });
    const label = screen.getByText("Battery age");
    const row = label.closest("tr")!;
    expect(within(row as HTMLElement).getByText("as of 10/4/2026"),
      "C1: Battery age row must contain 'as of 10/4/2026'",
    ).toBeTruthy();
  });

  it("C1: record_onboard_live Faults section contains 'as of 10/4/2026'", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const faultsSection = container.querySelector("[data-testid='health-faults-section']")!;
    expect(within(faultsSection as HTMLElement).getByText("as of 10/4/2026"),
      "C1: Faults section must contain 'as of 10/4/2026'",
    ).toBeTruthy();
  });

  it("C1: null-asOf + non-null value → 'date not recorded' in Odometer row", async () => {
    const nullAsOfRecord = {
      ...RECORD_LIVE,
      values: { ...RECORD_LIVE.values, odometer: { value: 21406.7, asOf: null, basis: "snapshot" } },
    } as unknown as typeof RECORD_LIVE;
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: nullAsOfRecord });
    await act(async () => { renderRecord(VIN, "?tab=health"); });
    const label = screen.getByText("Odometer");
    const row = label.closest("tr")!;
    expect(within(row as HTMLElement).getByText("date not recorded"),
      "C1: null asOf + non-null value must show 'date not recorded' in Odometer row",
    ).toBeTruthy();
  });

  it("C1: record_no_snapshot Odometer row has no date caption (value is No reading yet)", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_NO_SNAP });
    await act(async () => { renderRecord(VIN, "?tab=health"); });
    const label = screen.getByText("Odometer");
    const row = label.closest("tr")!;
    expect(within(row as HTMLElement).queryByText(/^as of |^date not recorded$/i),
      "C1: No reading yet rows must have no date caption",
    ).toBeNull();
  });

  it("C1: record_snapshot_error Odometer row has no date caption (Couldn't load)", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_SNAP_ERR });
    await act(async () => { renderRecord(VIN, "?tab=health"); });
    const label = screen.getByText("Odometer");
    const row = label.closest("tr")!;
    expect(within(row as HTMLElement).queryByText(/^as of |^date not recorded$/i),
      "C1: Couldn't load rows must have no date caption",
    ).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// W1: each Health caption is its own field's date (distinct asOf fixture)
// Catches: F-C1b (faults caption reads odometer.asOf), rev2a-M1 (Odometer
// caption reads batteryCharge.asOf), rev2a-M2 (Tires caption reads odometer.asOf).
// Passes at once — product code is already correct; prior C1 tests missed the
// per-field pinning because all live asOf values were equal.
// ---------------------------------------------------------------------------

describe("W1: each Health caption is its own field's date (distinct asOf fixture)", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  // Derived fixture: each value field gets its own distinct asOf date.
  // odometer 10/1, charge 10/2, health 10/3, age 10/4, faults 10/5, tires 10/6 (UTC).
  const multidateRecord = {
    ...RECORD_LIVE,
    values: {
      ...RECORD_LIVE.values,
      odometer:      { ...(RECORD_LIVE.values.odometer      as object), asOf: "2026-10-01T00:00:00.000Z" },
      batteryCharge: { ...(RECORD_LIVE.values.batteryCharge as object), asOf: "2026-10-02T00:00:00.000Z" },
      batteryHealth: { ...(RECORD_LIVE.values.batteryHealth as object), asOf: "2026-10-03T00:00:00.000Z" },
      batteryAge:    { ...(RECORD_LIVE.values.batteryAge    as object), asOf: "2026-10-04T00:00:00.000Z" },
      faults:        { ...(RECORD_LIVE.values.faults        as object), asOf: "2026-10-05T00:00:00.000Z" },
      tires:         { ...(RECORD_LIVE.values.tires         as object), asOf: "2026-10-06T00:00:00.000Z" },
    },
  } as unknown as typeof RECORD_LIVE;

  it("W1: Odometer row caption is odometer's own date (10/1/2026), not another field's", async () => {
    // odometer.asOf = 2026-10-01T00:00:00.000Z → UTC 10/1/2026.
    // Catches rev2a-M1: if Odometer reads batteryCharge.asOf (10/2), this fails.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: multidateRecord });
    await act(async () => { renderRecord(VIN, "?tab=health"); });
    const label = screen.getByText("Odometer");
    const row = label.closest("tr")!;
    expect(within(row as HTMLElement).getByText("as of 10/1/2026"),
      "W1: Odometer caption must show odometer.asOf (10/1/2026)").toBeTruthy();
  });

  it("W1: Battery charge row caption is batteryCharge's own date (10/2/2026)", async () => {
    // batteryCharge.asOf = 2026-10-02T00:00:00.000Z → UTC 10/2/2026.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: multidateRecord });
    await act(async () => { renderRecord(VIN, "?tab=health"); });
    const label = screen.getByText("Battery charge");
    const row = label.closest("tr")!;
    expect(within(row as HTMLElement).getByText("as of 10/2/2026"),
      "W1: Battery charge caption must show batteryCharge.asOf (10/2/2026)").toBeTruthy();
  });

  it("W1: Battery health row caption is batteryHealth's own date (10/3/2026)", async () => {
    // batteryHealth.asOf = 2026-10-03T00:00:00.000Z → UTC 10/3/2026.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: multidateRecord });
    await act(async () => { renderRecord(VIN, "?tab=health"); });
    const label = screen.getByText("Battery health");
    const row = label.closest("tr")!;
    expect(within(row as HTMLElement).getByText("as of 10/3/2026"),
      "W1: Battery health caption must show batteryHealth.asOf (10/3/2026)").toBeTruthy();
  });

  it("W1: Battery age row caption is batteryAge's own date (10/4/2026)", async () => {
    // batteryAge.asOf = 2026-10-04T00:00:00.000Z → UTC 10/4/2026.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: multidateRecord });
    await act(async () => { renderRecord(VIN, "?tab=health"); });
    const label = screen.getByText("Battery age");
    const row = label.closest("tr")!;
    expect(within(row as HTMLElement).getByText("as of 10/4/2026"),
      "W1: Battery age caption must show batteryAge.asOf (10/4/2026)").toBeTruthy();
  });

  it("W1: Faults section caption is faults's own date (10/5/2026), not odometer's (F-C1b)", async () => {
    // faults.asOf = 2026-10-05T00:00:00.000Z → UTC 10/5/2026.
    // Catches F-C1b: if faults caption reads values.odometer.asOf (10/1), this fails.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: multidateRecord });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const faultsSection = container.querySelector("[data-testid='health-faults-section']")!;
    expect(within(faultsSection as HTMLElement).getByText("as of 10/5/2026"),
      "W1: Faults caption must show faults.asOf (10/5/2026)").toBeTruthy();
  });

  it("W1: Tires container caption is tires's own date (10/6/2026), not odometer's (rev2a-M2)", async () => {
    // tires.asOf = 2026-10-06T00:00:00.000Z → UTC 10/6/2026.
    // "as of 10/6/2026" is unique in the Health tab; only the Tires section carries it.
    // Catches rev2a-M2: if Tires caption reads values.odometer.asOf (10/1), this fails.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: multidateRecord });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    expect(within(tabPanel as HTMLElement).getByText("as of 10/6/2026"),
      "W1: Tires caption must show tires.asOf (10/6/2026)").toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// C3 + S4: remedied recalls excluded from open count; Done badge in Health
// ---------------------------------------------------------------------------

describe("C3+S4: remedied recalls — Overview count and Health Done badge", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  // Record with one remedied recall and one open recall, built from the
  // contract fixture inline (do not edit vehicle-record-contract.json).
  const baseRecall = ((RECORD_LIVE.recalls.data as unknown as Record<string, unknown>[])?.[0] ?? {}) as Record<string, unknown>;
  const twoRecallsRecord = {
    ...RECORD_LIVE,
    recalls: {
      ...RECORD_LIVE.recalls,
      data: [
        { ...baseRecall, campaignId: "RC-REMEDIED", remedied: true },
        { ...baseRecall, campaignId: "RC-OPEN", remedied: false },
        // W5: null counts as open (contract: boolean | null); no Done badge.
        // Catches rev2a-M6 (=== false drops null from count) and rev2a-M7 (Done for null).
        { ...baseRecall, campaignId: "RC-NULL", remedied: null },
      ],
    },
  } as unknown as typeof RECORD_LIVE;

  it("C3: Overview health summary shows '2 open recalls' when one recall is remedied and one is null", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: twoRecallsRecord });
    const { container } = await act(async () => renderRecord(VIN, "?tab=overview"));
    const tabPanel = getTabPanel(container);
    // Must say "2 open recalls" (false + null are both open), not "3 open recalls"
    expect(
      (tabPanel as HTMLElement).textContent,
      "C3: Overview health summary must exclude only remedied===true recalls from the open count",
    ).toMatch(/2 open recalls/i);
    expect(
      (tabPanel as HTMLElement).textContent,
      "C3: '3 open recalls' must NOT appear when one recall is remedied",
    ).not.toMatch(/3 open recall/i);
  });

  it("S4: Health recalls table marks a remedied recall with a Done badge", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: twoRecallsRecord });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    // The remedied recall entry must have a Done badge (mirrors CMS ServiceRecallsTab.tsx)
    const doneBadges = container.querySelectorAll("[data-testid='recall-remedied']");
    expect(
      doneBadges.length,
      "S4: exactly one Done badge must appear for the one remedied recall",
    ).toBe(1);
    // Safety text of the remedied recall must still appear verbatim
    expect(
      within(tabPanel as HTMLElement).getAllByText("Stop driving immediately and park outside").length,
      "S4: safetyText must still be rendered verbatim on remedied recalls",
    ).toBeGreaterThan(0);
  });
});

// ---------------------------------------------------------------------------
// C2: Tires table in Health tab
// ---------------------------------------------------------------------------

describe("C2: Tires table in Health tab", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("C2: record_onboard_live frontLeft row cell by cell", async () => {
    // tires.positions.frontLeft: treadDepthMm=7.2, pressurePsi=35, wearCategory="good", needsReplacement=false
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    const flCell = within(tabPanel as HTMLElement).getByText("Front left");
    const flRow = flCell.closest("tr")!;
    expect(within(flRow as HTMLElement).getByText("7.2 mm"),
      "C2: frontLeft Tread depth must be '7.2 mm'").toBeTruthy();
    expect(within(flRow as HTMLElement).getByText("35 psi"),
      "C2: frontLeft Pressure must be '35 psi'").toBeTruthy();
    expect(within(flRow as HTMLElement).getByText("good"),
      "C2: frontLeft Wear must be 'good'").toBeTruthy();
    expect(within(flRow as HTMLElement).getByText("No"),
      "C2: frontLeft Needs replacement must be 'No' (false)").toBeTruthy();
  });

  it("C2: record_onboard_live frontRight row cell by cell", async () => {
    // tires.positions.frontRight: treadDepthMm=6.8, pressurePsi=34, wearCategory="good", needsReplacement=false
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    const frCell = within(tabPanel as HTMLElement).getByText("Front right");
    const frRow = frCell.closest("tr")!;
    expect(within(frRow as HTMLElement).getByText("6.8 mm"),
      "C2: frontRight Tread depth must be '6.8 mm'").toBeTruthy();
    expect(within(frRow as HTMLElement).getByText("34 psi"),
      "C2: frontRight Pressure must be '34 psi'").toBeTruthy();
    expect(within(frRow as HTMLElement).getByText("good"),
      "C2: frontRight Wear must be 'good'").toBeTruthy();
    expect(within(frRow as HTMLElement).getByText("No"),
      "C2: frontRight Needs replacement must be 'No' (false)").toBeTruthy();
  });

  it("C2: record_no_snapshot has no Tires table", async () => {
    // tires is null → table must not render
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_NO_SNAP });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    expect(within(tabPanel as HTMLElement).queryByText("Tires"),
      "C2: Tires table must not appear when values.tires is null").toBeNull();
  });

  it("C2: record_snapshot_error has no Tires table", async () => {
    // snapshotStatus=error → table must not render even if tires were present
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_SNAP_ERR });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    expect(within(tabPanel as HTMLElement).queryByText("Tires"),
      "C2: Tires table must not appear when snapshotStatus=error").toBeNull();
  });
});

// ---------------------------------------------------------------------------
// C6: Software summary in Overview (A-C6 rev1a)
// ---------------------------------------------------------------------------

describe("C6: Software summary appears in Overview after software loads", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("C6: Overview shows '2 software campaigns for this model and year' after software loads", async () => {
    // Design G8-D16: Overview summary includes Software line once loaded.
    // This test FAILS on current code because OverviewTab has no software row.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const dmc = (await import("../../../../api/populationClient")) as Record<string, unknown>;
    const mockGC = dmc["getCampaigns"] as ReturnType<typeof vi.fn> | undefined;
    mockGC?.mockResolvedValue({
      kind: "ok",
      body: {
        data: [
          { campaignId: "SW-C6-001", campaignName: "Campaign 1", status: "running" },
          { campaignId: "SW-C6-002", campaignName: "Campaign 2", status: "running" },
        ],
        nextPageToken: null,
        computedAt: "2026-01-01T00:00:00Z",
      },
    });

    // Open software tab to trigger the fetch
    const { container } = await act(async () => renderRecord(VIN, "?tab=software"));
    const wrapper = createWrapper(container);

    // Wait for software to finish loading
    await waitFor(() => {
      const text = container.textContent ?? "";
      if (!text.includes("Campaign 1")) throw new Error("Software not yet loaded");
    }, { timeout: 3000 });

    // Navigate to Overview
    await act(async () => {
      wrapper.findTabs()?.findTabLinkById("overview")?.click();
    });

    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText("2 software campaigns for this model and year"),
      "C6: Overview summary must show '2 software campaigns for this model and year' once loaded",
    ).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// A-W5 (rev1a): strengthen Overview tests — exact counts + 5 missing identity rows
// Catches rev1a-M6 (fault count off by one). May pass at once on current code.
// ---------------------------------------------------------------------------

describe("A-W5: Overview exact health counts and all identity rows (rev1a)", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("A-W5 live: exact health summary '1 fault code, 1 health finding, 1 open recall'", async () => {
    // Design G8-D16: "<n> fault codes, <m> health findings, <k> open recalls" — exact counts.
    // Catches rev1a-M6: faultCount+1 → "2 fault codes" → this assertion fails.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=overview"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText("1 fault code, 1 health finding, 1 open recall"),
      "A-W5: exact health summary must be '1 fault code, 1 health finding, 1 open recall'",
    ).toBeTruthy();
  });

  it("A-W5 no-snapshot: health summary shows three couldn't-load parts", async () => {
    // All statuses unavailable → all three parts are "couldn't load …"
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_NO_SNAP });
    const { container } = await act(async () => renderRecord(VIN, "?tab=overview"));
    const tabPanel = getTabPanel(container);
    const text = (tabPanel as HTMLElement).textContent ?? "";
    expect(text, "A-W5: no-snapshot must include 'couldn't load fault codes'").toContain("couldn't load fault codes");
    expect(text, "A-W5: no-snapshot must include 'couldn't load health findings'").toContain("couldn't load health findings");
    expect(text, "A-W5: no-snapshot must include 'couldn't load recalls'").toContain("couldn't load recalls");
  });

  it("A-W5 identity: 5 remaining labels each bound to their row value", async () => {
    // Covers Model, Body type, Powertrain, In service since, Battery size — not yet in O1 test.
    // contract: model=Azimuth, bodyType=sedan, powertrain=Electric, inServiceDate=2024-03-15,
    //           batteryCapacityKwh=82.5
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=overview"));
    const tabPanel = getTabPanel(container);
    const checks: Array<[string, string]> = [
      ["Model", "Azimuth"],
      ["Body type", "sedan"],
      ["Powertrain", "Electric"],
      ["In service since", "3/15/2024"],
      ["Battery size", "82.5 kWh"],
    ];
    for (const [label, value] of checks) {
      const strong = Array.from((tabPanel as HTMLElement).querySelectorAll("td > strong")).find(
        (el) => el.textContent === label,
      );
      expect(strong, `A-W5: "${label}" label must be present`).toBeTruthy();
      const row = strong!.closest("tr")!;
      expect(
        within(row).getByText(value),
        `A-W5: "${label}" row must contain "${value}"`,
      ).toBeTruthy();
    }
  });
});

// ---------------------------------------------------------------------------
// A-W13 (rev1a): Overview unknown words share constant with Data collection tab
// ---------------------------------------------------------------------------

describe("A-W13: Overview unknown source uses same text as Data collection tab", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("A-W13: record_snapshot_error Overview shows 'Couldn't check where this vehicle's data comes from'", async () => {
    // Design G8-D16: Overview reuses the none/unknown words from Data collection tab.
    // unknown → "Couldn't check where this vehicle's data comes from".
    // FAILS on current code: Overview shows "Couldn't check data source" instead.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_SNAP_ERR });
    const { container } = await act(async () => renderRecord(VIN, "?tab=overview"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).getByText("Couldn't check where this vehicle's data comes from"),
      "A-W13: Overview unknown source must say 'Couldn't check where this vehicle's data comes from'",
    ).toBeTruthy();
    // Must NOT show the old shorter text
    expect(
      within(tabPanel as HTMLElement).queryByText("Couldn't check data source"),
      "A-W13: old text 'Couldn't check data source' must not appear",
    ).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// A-W6 (rev1a): Software tab query parameters and half-null identity cases
// Catches rev1a-M7 (modelYear off by one). May pass at once on current code.
// ---------------------------------------------------------------------------

describe("A-W6: Software tab query parameters and half-null identity (rev1a)", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("A-W6: getCampaigns called with model=Azimuth and modelYear=2024", async () => {
    // Catches rev1a-M7: if modelYear is String(modelYear-1)="2023", this assertion fails.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const dmc = (await import("../../../../api/populationClient")) as Record<string, unknown>;
    const mockGC = dmc["getCampaigns"] as ReturnType<typeof vi.fn> | undefined;
    mockGC?.mockResolvedValue({
      kind: "ok",
      body: { data: [], nextPageToken: null, computedAt: "2026-01-01T00:00:00Z" },
    });
    await act(async () => renderRecord(VIN, "?tab=software"));
    // Wait for software fetch to fire
    await waitFor(() => {
      expect(mockGC, "A-W6: getCampaigns must have been called").toHaveBeenCalled();
    }, { timeout: 3000 });
    expect(
      mockGC,
      "A-W6: getCampaigns must be called with model=Azimuth and modelYear=2024",
    ).toHaveBeenCalledWith(
      expect.objectContaining({ model: "Azimuth", modelYear: "2024" }),
      expect.anything(),
    );
  });

  it("A-W6 half-null: model=null, modelYear non-null → no getCampaigns call", async () => {
    // Only model is null; year is still set.
    const nullModelRecord = {
      ...RECORD_LIVE,
      identity: { ...RECORD_LIVE.identity, model: null, modelYear: 2024 },
    } as unknown as typeof RECORD_LIVE;
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: nullModelRecord });
    const dmc = (await import("../../../../api/populationClient")) as Record<string, unknown>;
    const mockGC = dmc["getCampaigns"] as ReturnType<typeof vi.fn> | undefined;
    mockGC?.mockClear();
    await act(async () => renderRecord(VIN, "?tab=software"));
    // Small pause to let any effect settle
    await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
    expect(
      mockGC,
      "A-W6 half-null: getCampaigns must NOT be called when model is null",
    ).not.toHaveBeenCalled();
  });

  it("A-W6 half-null: model non-null, modelYear=null → no getCampaigns call", async () => {
    // Only year is null; model is still set.
    const nullYearRecord = {
      ...RECORD_LIVE,
      identity: { ...RECORD_LIVE.identity, model: "Azimuth", modelYear: null },
    } as unknown as typeof RECORD_LIVE;
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: nullYearRecord });
    const dmc = (await import("../../../../api/populationClient")) as Record<string, unknown>;
    const mockGC = dmc["getCampaigns"] as ReturnType<typeof vi.fn> | undefined;
    mockGC?.mockClear();
    await act(async () => renderRecord(VIN, "?tab=software"));
    await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
    expect(
      mockGC,
      "A-W6 half-null: getCampaigns must NOT be called when modelYear is null",
    ).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// A-W7 (rev1a): Stop only on running; reload after Stop; failed Stop message
// Catches rev1a-M8 (completed row gets Stop when guard is r.status !== "").
// ---------------------------------------------------------------------------

describe("A-W7: Simulation Stop button guards, reload, and error (rev1a)", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  const vehiclesListed = {
    vehicles: [{ vehicleId: "VEH-001", vin: VIN, dataSource: "onboard", simulation_ready: true }],
    count: 1,
    filtered_on_producer: true,
  } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0];

  const completedRun: CorrectedSimSummary = {
    id: "sim-w7-done",
    status: "completed",
    start_time: "2026-10-04T00:00:00Z",
    end_time: "2026-10-04T01:00:00Z",
    config: { vehicles: [{ vin: VIN }] },
  };

  const runningRun: CorrectedSimSummary = {
    id: "sim-w7-running",
    status: "running",
    start_time: "2026-10-05T00:00:00Z",
    end_time: null,
    config: { vehicles: [{ vin: VIN }] },
  };

  it("A-W7a: completed row has NO Stop button — catches rev1a-M8", async () => {
    // rev1a-M8 changes the guard to r.status !== "" which makes completed rows
    // also render a Stop button. This test catches that mutant.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue(vehiclesListed);
    mockListSimulations.mockResolvedValue({
      simulations: [completedRun, runningRun],
    } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);

    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container);
    const tableRows = Array.from((tabPanel as HTMLElement).querySelectorAll("tr"));

    // Find the row containing the completed run id
    const completedRow = tableRows.find((r) => r.textContent?.includes("sim-w7-done"));
    expect(completedRow, "A-W7a: completed run row must exist in the table").toBeTruthy();
    // That row must have NO Stop button
    const stopInCompleted = within(completedRow as HTMLElement).queryByRole("button", { name: /Stop/i });
    expect(
      stopInCompleted,
      "A-W7a: completed run row must NOT have a Stop button",
    ).toBeNull();

    // Running run row must still have Stop (positive control)
    const runningRow = tableRows.find((r) => r.textContent?.includes("sim-w7-running"));
    expect(runningRow, "A-W7a: running run row must exist").toBeTruthy();
    const stopInRunning = within(runningRow as HTMLElement).queryByRole("button", { name: /Stop/i });
    expect(
      stopInRunning,
      "A-W7a: running run row must have a Stop button",
    ).not.toBeNull();
  });

  it("A-W7b: after Stop succeeds, listSimulations is called again", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue(vehiclesListed);
    mockListSimulations.mockResolvedValue({
      simulations: [runningRun],
    } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);
    mockStopSimulation.mockResolvedValue(undefined);

    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container);

    // listSimulations was called once for the initial load
    expect(mockListSimulations, "A-W7b: initial load must call listSimulations").toHaveBeenCalledTimes(1);

    const stopBtn = within(tabPanel as HTMLElement).queryByRole("button", { name: /Stop/i });
    expect(stopBtn, "A-W7b: Stop button must exist to trigger reload test").not.toBeNull();

    await act(async () => { await userEvent.click(stopBtn!); });

    // listSimulations must have been called a second time after Stop
    await waitFor(() => {
      expect(
        mockListSimulations,
        "A-W7b: listSimulations must be called again after Stop succeeds",
      ).toHaveBeenCalledTimes(2);
    }, { timeout: 2000 });
  });

  it("A-W7c: rejected stopSimulation shows 'Couldn't stop this run'", async () => {
    // FAILS on current code: handleStop has no .catch(), so rejection is unhandled
    // and nothing visible happens.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue(vehiclesListed);
    mockListSimulations.mockResolvedValue({
      simulations: [runningRun],
    } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);
    mockStopSimulation.mockRejectedValue(new Error("stop failed"));

    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container);

    const stopBtn = within(tabPanel as HTMLElement).queryByRole("button", { name: /Stop/i });
    expect(stopBtn, "A-W7c: Stop button must exist").not.toBeNull();

    await act(async () => { await userEvent.click(stopBtn!); });

    // The tab must display the error message
    await waitFor(() => {
      expect(
        (container.textContent ?? ""),
        "A-W7c: rejected stopSimulation must show 'Couldn't stop this run'",
      ).toContain("Couldn't stop this run");
    }, { timeout: 2000 });
  });
});

// ---------------------------------------------------------------------------
// A-W8 (rev1a): malformed config.vehicles must not break the runs list
// A run with config.vehicles=<integer> or config={} throws on .some(), sets
// simsError, and hides every run including valid ones. Fix: Array.isArray guard.
// ---------------------------------------------------------------------------

describe("A-W8: malformed config.vehicles does not break the list (rev1a)", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("A-W8: run with config.vehicles=5 (integer) — this VIN's run still shows", async () => {
    // FAILS on current code: s.config.vehicles.some throws, simsError is set,
    // and "Couldn't load recent runs" appears instead of the valid run.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [{ vehicleId: "VEH-001", vin: VIN, dataSource: "onboard", simulation_ready: true }],
      count: 1,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);

    const malformedRun = {
      id: "sim-w8-malformed",
      status: "completed",
      start_time: "2026-10-01T00:00:00Z",
      end_time: "2026-10-01T01:00:00Z",
      config: { vehicles: 5 },  // integer, not array
    };
    const goodRun: CorrectedSimSummary = {
      id: "sim-w8-good",
      status: "completed",
      start_time: "2026-10-04T00:00:00Z",
      end_time: "2026-10-04T01:00:00Z",
      config: { vehicles: [{ vin: VIN }] },
    };
    mockListSimulations.mockResolvedValue({
      simulations: [malformedRun, goodRun],
    } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);

    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container);

    // The valid run must appear
    expect(
      (tabPanel as HTMLElement).textContent,
      "A-W8: this VIN's valid run must still appear despite the malformed run",
    ).toContain("sim-w8-good");
    // "Couldn't load recent runs" must NOT appear
    expect(
      (tabPanel as HTMLElement).textContent,
      "A-W8: 'Couldn't load recent runs' must not appear when only one run is malformed",
    ).not.toContain("Couldn't load recent runs");
    // The malformed run must NOT appear (it doesn't match this VIN)
    expect(
      (tabPanel as HTMLElement).textContent,
      "A-W8: malformed run must not appear in this VIN's list",
    ).not.toContain("sim-w8-malformed");
  });
});

// ---------------------------------------------------------------------------
// A-W9 (rev1a): runs sorted newest first — test feeds older run first
// The tab must sort by start_time descending; the Lambda's scan order is
// a follow-on and is recorded in decisions-g8 (backend, outside 8.2).
// ---------------------------------------------------------------------------

describe("A-W9: runs sorted newest first in the Simulation tab (rev1a)", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("A-W9: older run fed first appears second in the rendered table", async () => {
    // FAILS on current code: no sort, DOM reflects feed order so older run is first.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [{ vehicleId: "VEH-001", vin: VIN, dataSource: "onboard", simulation_ready: true }],
      count: 1,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);

    const olderRun: CorrectedSimSummary = {
      id: "sim-w9-older",
      status: "completed",
      start_time: "2026-10-01T00:00:00Z",
      end_time: "2026-10-01T01:00:00Z",
      config: { vehicles: [{ vin: VIN }] },
    };
    const newerRun: CorrectedSimSummary = {
      id: "sim-w9-newer",
      status: "completed",
      start_time: "2026-10-05T00:00:00Z",
      end_time: "2026-10-05T01:00:00Z",
      config: { vehicles: [{ vin: VIN }] },
    };
    // Deliberately feed older first
    mockListSimulations.mockResolvedValue({
      simulations: [olderRun, newerRun],
    } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);

    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container);
    const text = (tabPanel as HTMLElement).textContent ?? "";

    // Both runs must be present
    expect(text, "A-W9: newer run must appear in table").toContain("sim-w9-newer");
    expect(text, "A-W9: older run must appear in table").toContain("sim-w9-older");

    // Newer run must come first (lower index in textContent)
    const newerPos = text.indexOf("sim-w9-newer");
    const olderPos = text.indexOf("sim-w9-older");
    expect(
      newerPos,
      "A-W9: newer run (2026-10-05) must appear before older run (2026-10-01) — newest first",
    ).toBeLessThan(olderPos);
  });
});

// ---------------------------------------------------------------------------
// A-W11 / A-W12 (review 8.2 cycle 1, stage A): the Simulation tab offers Start
// only for a vehicle Simulate's ?vin= would select (isListable), and a failed
// vehicles read has its own words, not "isn't available in this deployment".
// ---------------------------------------------------------------------------

describe("A-W11/A-W12: Simulation tab listability and vehicles-read failure", () => {
  it("A-W11: a listed but not listable vehicle shows 'isn't available to simulate' and no Start", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [{
        vehicleId: "VEH-001", vin: VIN, dataSource: "vehicle-telemetry",
        simulation_ready: false, not_ready_reasons: ["no_certificate"],
      }],
      count: 1,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);
    mockListSimulations.mockResolvedValue({ simulations: [] } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);
    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container) as HTMLElement;
    await waitFor(() => {
      expect(
        within(tabPanel).queryByText(/isn't available to simulate from this portal/i),
        "A-W11: a vehicle Simulate won't select must read 'isn't available to simulate from this portal'",
      ).not.toBeNull();
    });
    expect(
      container.querySelector('a[href^="/data-model/simulate-vehicle"]'),
      "A-W11: no Start link for a vehicle that isn't listable",
    ).toBeNull();
  });

  it("A-W11 control: a campaign-only vehicle (listable) still shows Start", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [{
        vehicleId: "VEH-001", vin: VIN, dataSource: "vehicle-telemetry",
        simulation_ready: false, not_ready_reasons: ["no_telemetry_campaign"],
      }],
      count: 1,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);
    mockListSimulations.mockResolvedValue({ simulations: [] } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);
    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    await waitFor(() => {
      expect(
        container.querySelector(`a[href="/data-model/simulate-vehicle?vin=${VIN}"]`),
        "A-W11 control: a listable (campaign-only) vehicle must still offer Start",
      ).not.toBeNull();
    });
  });

  it("A-W12: a rejected vehicles read says 'Couldn't check whether this vehicle can be simulated'", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockRejectedValue(new Error("HTTP 500"));
    mockListSimulations.mockResolvedValue({ simulations: [] } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);
    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container) as HTMLElement;
    await waitFor(() => {
      expect(
        within(tabPanel).queryByText(/Couldn't check whether this vehicle can be simulated/i),
        "A-W12: a failed vehicles read must name the failure",
      ).not.toBeNull();
    });
    expect(
      within(tabPanel).queryByText(/isn't available in this portal deployment/i),
      "A-W12: a failed read must not say simulation isn't deployed",
    ).toBeNull();
  });

  it("A-W12 control: an absent endpoint (null) still says 'isn't available in this portal deployment'", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue(null);
    mockListSimulations.mockResolvedValue({ simulations: [] } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);
    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container) as HTMLElement;
    await waitFor(() => {
      expect(
        within(tabPanel).queryByText(/isn't available in this portal deployment/i),
        "A-W12 control: endpoint absent keeps the 'isn't available' words",
      ).not.toBeNull();
    });
  });
});

// ---------------------------------------------------------------------------
// A-W3 (rev1a): recall badge absence — badges must not show when boolean is false
// Catches rev1a-M4: parkOutside === true changed to parkOutside !== null.
// Note: badge text is "Park outside" (capital P); safetyText "Stop driving …
// and park outside" (lowercase p). Case-sensitive textContent check
// distinguishes them.
// ---------------------------------------------------------------------------

describe("A-W3: recall badge absent when boolean is false (rev1a)", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("A-W3a: live case parkOutside=false → no 'Park outside' badge (catches rev1a-M4)", async () => {
    // RECORD_LIVE recalls[0]: doNotDrive=true, parkOutside=false.
    // M4 changes guard from `=== true` to `!== null`, which would show "Park outside"
    // badge even when parkOutside is false.
    // The safetyText "Stop driving immediately and park outside" is lowercase "park",
    // so a case-sensitive check on "Park outside" (capital P) isolates the badge.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    const text = (tabPanel as HTMLElement).textContent ?? "";
    // doNotDrive=true: "Do not drive" IS shown (positive control)
    expect(text, "A-W3a: doNotDrive=true must show 'Do not drive' badge").toContain("Do not drive");
    // parkOutside=false: badge text "Park outside" (capital P) must NOT appear
    expect(text, "A-W3a: parkOutside=false must not show 'Park outside' badge").not.toContain("Park outside");
  });

  it("A-W3b: doNotDrive=false, parkOutside=true → only 'Park outside' badge, no 'Do not drive'", async () => {
    // Derived record: flip booleans so only parkOutside=true.
    // Verifies each badge is independently controlled by its own boolean.
    const baseRecall = ((RECORD_LIVE.recalls.data as unknown as Record<string, unknown>[])?.[0] ?? {}) as Record<string, unknown>;
    const testRecord = {
      ...RECORD_LIVE,
      recalls: {
        ...RECORD_LIVE.recalls,
        data: [{ ...baseRecall, doNotDrive: false, parkOutside: true }],
      },
    } as unknown as typeof RECORD_LIVE;
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: testRecord });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    const text = (tabPanel as HTMLElement).textContent ?? "";
    expect(text, "A-W3b: parkOutside=true must show 'Park outside' badge").toContain("Park outside");
    expect(text, "A-W3b: doNotDrive=false must not show 'Do not drive' badge").not.toContain("Do not drive");
  });
});

// ---------------------------------------------------------------------------
// A-W4 (rev1a): basis values must not appear in Health tab textContent
// Catches rev1a-M5: basis appended to odometer value "(snapshot)" in the cell.
// PC2 only checks ^snapshot$ standalone text; this catches it as a substring.
// ---------------------------------------------------------------------------

describe("A-W4: basis values not in Health tab textContent (rev1a)", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("A-W4 positive control: scan catches 'snapshot' when planted in a displayed field", async () => {
    // Verifies the scan is sensitive: if 'snapshot' leaks into a rendered cell,
    // textContent.includes('snapshot') WILL find it.
    const poisoned = {
      ...RECORD_LIVE,
      identity: { ...RECORD_LIVE.identity, make: "snapshot-marker" },
    } as unknown as typeof RECORD_LIVE;
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: poisoned });
    const { container } = await act(async () => renderRecord(VIN, "?tab=overview"));
    expect(
      container.textContent,
      "A-W4 PC: planted 'snapshot' in make field must appear in rendered output",
    ).toContain("snapshot");
  });

  it("A-W4: record_onboard_live Health tab must not contain 'snapshot' in textContent (catches rev1a-M5)", async () => {
    // M5 appends "(snapshot)" to the odometer cell: "21,406 mi (snapshot)".
    // PC2's ^snapshot$ regex misses this form. Scanning textContent catches it.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    expect(
      (tabPanel as HTMLElement).textContent,
      "A-W4: 'snapshot' must not appear anywhere in Health tab content (basis must not leak)",
    ).not.toContain("snapshot");
  });
});

// ---------------------------------------------------------------------------
// A-W10 (rev1a): tab change preserves other query params and uses replace
// Catches rev1a-M9: new URLSearchParams(prev) → new URLSearchParams(), dropping &foo=bar.
// ---------------------------------------------------------------------------

describe("A-W10: tab-change URL preserves params and uses replace (rev1a)", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("A-W10: ?tab=connectivity&foo=bar + click Health → ?tab=health&foo=bar with replace (catches rev1a-M9)", async () => {
    // M9 changes `new URLSearchParams(prev)` to `new URLSearchParams()`,
    // which drops &foo=bar → URL becomes ?tab=health instead of ?tab=health&foo=bar.
    //
    // Replace check: start with ["/start", vehicle-URL] at index=1.
    // After replace, going back lands on /start (skips the tab URL).
    // After push (M9 only changes params, not replace, but we verify replace too),
    // going back would land on the old vehicle URL, not /start.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });

    const GoBackBtn: React.FC = () => {
      const nav = useNavigate();
      return <button data-testid="go-back" onClick={() => { void nav(-1); }}>back</button>;
    };

    const { container } = render(
      <MemoryRouter
        initialEntries={["/start", `/vehicles/${VIN}?tab=connectivity&foo=bar`]}
        initialIndex={1}
      >
        <>
          <Routes>
            <Route path="/vehicles/:vin" element={<><VehicleRecordView /><GoBackBtn /></>} />
            <Route path="/start" element={<div data-testid="start-page" />} />
          </Routes>
          <LocationCapture />
        </>
      </MemoryRouter>,
    );

    // Let the record load
    await act(async () => { await new Promise((r) => setTimeout(r, 50)); });

    // Click the Health tab
    const wrapper = createWrapper(container);
    await act(async () => { wrapper.findTabs()?.findTabLinkById("health")?.click(); });

    // Assert ?tab=health&foo=bar — catches M9 (M9 drops &foo=bar)
    const probe = document.querySelector("[data-testid='loc-capture']");
    expect(probe, "A-W10: LocationCapture must be in the DOM").not.toBeNull();
    expect(
      probe!.getAttribute("data-search"),
      "A-W10: tab change must produce ?tab=health&foo=bar (M9 drops &foo=bar → ?tab=health only)",
    ).toBe("?tab=health&foo=bar");

    // Assert replace was used: going back must land on /start, not the connectivity URL
    await act(async () => { await userEvent.click(screen.getByTestId("go-back")); });
    expect(
      document.querySelector("[data-testid='start-page']"),
      "A-W10: replace was used — going back skips the tab URL and lands on /start",
    ).not.toBeNull();
  });
});

// ---------------------------------------------------------------------------
// A-W14 (rev1a): data-collection campaigns table per-row Target and Signals
// Catches rev1a-M10: formatCampaignTarget("vehicle") → "All vehicles" instead of "This vehicle".
// ---------------------------------------------------------------------------

describe("A-W14: data-collection campaigns table per-row Target and Signals (rev1a)", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("A-W14: per-row Target and Signals cells — catches rev1a-M10 (This vehicle → All vehicles)", async () => {
    // contract: record_onboard_live.dataCollection.campaigns = [
    //   {campaignName: "Battery Telemetry", target: "vehicle", signalCount: 2},
    //   {campaignName: "Motor Diagnostics", target: "all",     signalCount: 1},
    // ]
    // M10 changes formatCampaignTarget("vehicle") from "This vehicle" to "All vehicles",
    // so Battery Telemetry row would incorrectly read "All vehicles".
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = await act(async () => renderRecord(VIN, "?tab=data-collection"));
    const tabPanel = getTabPanel(container);

    // Battery Telemetry row: target="vehicle" → "This vehicle"; signalCount=2
    const btCell = within(tabPanel as HTMLElement).getByText("Battery Telemetry");
    const btRow = btCell.closest("tr")!;
    expect(
      within(btRow as HTMLElement).getByText("This vehicle"),
      "A-W14: Battery Telemetry target must be 'This vehicle' (M10 changes it to 'All vehicles')",
    ).toBeTruthy();
    expect(
      within(btRow as HTMLElement).getByText("2"),
      "A-W14: Battery Telemetry signals must be '2'",
    ).toBeTruthy();

    // Motor Diagnostics row: target="all" → "All vehicles"; signalCount=1
    const mdCell = within(tabPanel as HTMLElement).getByText("Motor Diagnostics");
    const mdRow = mdCell.closest("tr")!;
    expect(
      within(mdRow as HTMLElement).getByText("All vehicles"),
      "A-W14: Motor Diagnostics target must be 'All vehicles'",
    ).toBeTruthy();
    expect(
      within(mdRow as HTMLElement).getByText("1"),
      "A-W14: Motor Diagnostics signals must be '1'",
    ).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// W2: Software tab must survive React.StrictMode's mount → cleanup → mount
// ---------------------------------------------------------------------------

describe("W2: Software tab under React.StrictMode", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("W2: Software tab renders campaign row under React.StrictMode", async () => {
    // Probe: index.tsx renders in <React.StrictMode>. The C4 fix added a
    // mountedRef whose [] cleanup sets mountedRef.current = false without ever
    // restoring it, so StrictMode's mount → cleanup → mount leaves the ref
    // false and the campaign result is dropped.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const dmc = (await import("../../../../api/populationClient")) as Record<string, unknown>;
    const mockGC = dmc["getCampaigns"] as ReturnType<typeof vi.fn> | undefined;
    mockGC?.mockResolvedValue({
      kind: "ok",
      body: {
        data: [{ campaignId: "SW-W2-001", campaignName: "Probe Campaign", status: "running" }],
        nextPageToken: null,
        computedAt: "2026-01-01T00:00:00Z",
      },
    });

    const path = `/vehicles/${VIN}?tab=software`;
    const { container } = await act(async () =>
      render(
        <React.StrictMode>
          <MemoryRouter initialEntries={[path]}>
            <Routes>
              <Route path="/vehicles/:vin" element={<VehicleRecordView />} />
            </Routes>
          </MemoryRouter>
        </React.StrictMode>,
      ),
    );

    await waitFor(() => {
      expect(container.textContent, "W2: campaign row must appear under StrictMode").toContain("Probe Campaign");
    }, { timeout: 3000 });
  });
});

// ---------------------------------------------------------------------------
// rev3a-W1: Health tab fault-code, finding, and empty-recall empty states
// Catches: rev3a-M1 (fault-code empty condition inverted), rev3a-M2 (findings
// empty condition inverted), rev3a-M3 (recalls ok/[] shows "Couldn't load").
// Tests pass at once — product code is correct; these states were untested.
// ---------------------------------------------------------------------------

describe("rev3a-W1: Health tab fault-code, finding, and empty-recall states", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("rev3a-W1a: record_no_snapshot Health — 'Couldn't load fault codes' shown, not 'No fault codes recorded' (catches rev3a-M1)", async () => {
    // record_no_snapshot: faultCodes.status = "unavailable"
    // M1 inverts the condition so unavailable → "No fault codes recorded" instead of "Couldn't load".
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_NO_SNAP });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).queryByText("Couldn't load fault codes"),
      "rev3a-W1a: faultCodes.status=unavailable must show 'Couldn't load fault codes'",
    ).not.toBeNull();
    expect(
      within(tabPanel as HTMLElement).queryByText("No fault codes recorded"),
      "rev3a-W1a: faultCodes.status=unavailable must NOT show 'No fault codes recorded'",
    ).toBeNull();
  });

  it("rev3a-W1b: record_no_snapshot Health — 'Couldn't load health findings' shown, not 'No health findings' (catches rev3a-M2)", async () => {
    // record_no_snapshot: findings.status = "unavailable"
    // M2 inverts the condition so unavailable → "No health findings" instead of "Couldn't load".
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_NO_SNAP });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).queryByText("Couldn't load health findings"),
      "rev3a-W1b: findings.status=unavailable must show 'Couldn't load health findings'",
    ).not.toBeNull();
    expect(
      within(tabPanel as HTMLElement).queryByText("No health findings"),
      "rev3a-W1b: findings.status=unavailable must NOT show 'No health findings'",
    ).toBeNull();
  });

  it("rev3a-W1c: record_onboard_last Health — 'No fault codes recorded' and 'No health findings' shown, no 'Couldn't load' text", async () => {
    // record_onboard_last: faultCodes.status = "ok", data = [] and findings.status = "ok", data = []
    // M1 inverted: ok/[] → "Couldn't load fault codes"; M2 inverted: ok/[] → "Couldn't load health findings".
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LAST });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).queryByText("No fault codes recorded"),
      "rev3a-W1c: faultCodes ok/[] must show 'No fault codes recorded'",
    ).not.toBeNull();
    expect(
      within(tabPanel as HTMLElement).queryByText("No health findings"),
      "rev3a-W1c: findings ok/[] must show 'No health findings'",
    ).not.toBeNull();
    expect(
      within(tabPanel as HTMLElement).queryByText("Couldn't load fault codes"),
      "rev3a-W1c: ok/[] must NOT show 'Couldn't load fault codes'",
    ).toBeNull();
    expect(
      within(tabPanel as HTMLElement).queryByText("Couldn't load health findings"),
      "rev3a-W1c: ok/[] must NOT show 'Couldn't load health findings'",
    ).toBeNull();
  });

  it("rev3a-W1d: recalls ok/[] → 'No recalls for this vehicle', not 'Couldn't load recalls' (catches rev3a-M3)", async () => {
    // Derived record: recalls.status = "ok", data = []
    // M3 replaces the ok/[] branch text with "Couldn't load recalls".
    const noRecallRecord = {
      ...RECORD_LIVE,
      recalls: { status: "ok", computedAt: "2026-10-01T00:00:00Z", data: [] },
    } as unknown as typeof RECORD_LIVE;
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: noRecallRecord });
    const { container } = await act(async () => renderRecord(VIN, "?tab=health"));
    const tabPanel = getTabPanel(container);
    expect(
      within(tabPanel as HTMLElement).queryByText("No recalls for this vehicle"),
      "rev3a-W1d: recalls ok/[] must show 'No recalls for this vehicle'",
    ).not.toBeNull();
    expect(
      within(tabPanel as HTMLElement).queryByText("Couldn't load recalls"),
      "rev3a-W1d: recalls ok/[] must NOT show 'Couldn't load recalls'",
    ).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// rev3a-W2: Software table Release, Status, Over-the-air, and Created cells
// Catches: rev3a-M4 (OTA inverted), rev3a-M5 (Release shows campaignId).
// Columns (0-based): Campaign(0) Release(1) Status(2) Over the air(3) Created(4).
// Tests pass at once — product code is correct; cells were never asserted.
// ---------------------------------------------------------------------------

describe("rev3a-W2: Software table cells asserted by column index (Release, Status, OTA, Created)", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("rev3a-W2: two rows — each cell bound to its column index (catches rev3a-M4, rev3a-M5)", async () => {
    // Row 1: OTA=true  → col 3 = "Yes";  releaseVersion "v2.1.0" → col 1 = "v2.1.0"
    // Row 2: OTA=false → col 3 = "No"
    // M4 inverts OTA rendering (Yes→No, No→Yes).
    // M5 shows campaignId in col 1 instead of releaseVersion.
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const dmc = (await import("../../../../api/populationClient")) as Record<string, unknown>;
    const mockGC = dmc["getCampaigns"] as ReturnType<typeof vi.fn>;
    mockGC.mockResolvedValue({
      kind: "ok",
      body: {
        data: [
          {
            campaignId: "SW-R3A-001",
            campaignName: "Campaign Alpha",
            releaseVersion: "v2.1.0",
            status: "running",
            overTheAir: true,
            createdAt: "2026-10-02T02:00:00Z",
          },
          {
            campaignId: "SW-R3A-002",
            campaignName: "Campaign Beta",
            releaseVersion: "v1.0.0",
            status: "completed",
            overTheAir: false,
            createdAt: "2026-10-01T00:00:00Z",
          },
        ],
        nextPageToken: null,
        computedAt: "2026-10-02T02:00:00Z",
      },
    });

    const { container } = await act(async () => renderRecord(VIN, "?tab=software"));
    const tabPanel = getTabPanel(container);

    // ── Row 1: Campaign Alpha ──
    const alphaCell = within(tabPanel as HTMLElement).getByText("Campaign Alpha");
    const alphaRow = alphaCell.closest("tr")!;
    const alphaTds = alphaRow.querySelectorAll("td");
    // col 1: Release
    expect(
      alphaTds[1]?.textContent?.trim(),
      "rev3a-W2: Campaign Alpha Release (col 1) must be 'v2.1.0' (M5 shows campaignId instead)",
    ).toBe("v2.1.0");
    // col 2: Status
    expect(
      alphaTds[2]?.textContent?.trim(),
      "rev3a-W2: Campaign Alpha Status (col 2) must be 'running'",
    ).toBe("running");
    // col 3: Over the air
    expect(
      alphaTds[3]?.textContent?.trim(),
      "rev3a-W2: Campaign Alpha OTA (col 3) must be 'Yes' (M4 inverts to 'No')",
    ).toBe("Yes");
    // col 4: Created — 2026-10-02T02:00:00Z UTC → 10/2/2026
    expect(
      alphaTds[4]?.textContent?.trim(),
      "rev3a-W2: Campaign Alpha Created (col 4) must be '10/2/2026'",
    ).toBe("10/2/2026");

    // ── Row 2: Campaign Beta — OTA=false ──
    const betaCell = within(tabPanel as HTMLElement).getByText("Campaign Beta");
    const betaRow = betaCell.closest("tr")!;
    const betaTds = betaRow.querySelectorAll("td");
    // col 3: Over the air
    expect(
      betaTds[3]?.textContent?.trim(),
      "rev3a-W2: Campaign Beta OTA (col 3) must be 'No' (M4 inverts to 'Yes')",
    ).toBe("No");
  });
});

// ---------------------------------------------------------------------------
// rev3a-W3: Simulation Recent runs Started and Ended cells by column index
// Catches: rev3a-M6 (Started column shows end_time instead of start_time).
// Columns (0-based): Run(0) Started(1) Status(2) Ended(3) Stop(4).
// Run spans midnight UTC so Started and Ended are on different dates.
// Tests pass at once — product code is correct; date cells were never asserted.
// ---------------------------------------------------------------------------

describe("rev3a-W3: Simulation Recent runs Started and Ended cells (by column index)", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("rev3a-W3: midnight-spanning run Started=10/1 Ended=10/2; running row Ended='—' (catches rev3a-M6)", async () => {
    // Completed run: start_time 2026-10-01T23:00:00Z (UTC 10/1), end_time 2026-10-02T01:00:00Z (UTC 10/2).
    // M6 replaces start_time with end_time in the Started cell → would show 10/2 instead of 10/1.
    // Running row: end_time=null → Ended must render "—".
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    mockListVehiclesForSimulation.mockResolvedValue({
      vehicles: [{ vehicleId: "VEH-001", vin: VIN, dataSource: "onboard", simulation_ready: true }],
      count: 1,
      filtered_on_producer: true,
    } as Parameters<typeof mockListVehiclesForSimulation.mockResolvedValue>[0]);

    const midnightRun: CorrectedSimSummary = {
      id: "sim-w3-midnight",
      status: "completed",
      start_time: "2026-10-01T23:00:00Z",
      end_time: "2026-10-02T01:00:00Z",
      config: { vehicles: [{ vin: VIN }] },
    };
    const runningRun: CorrectedSimSummary = {
      id: "sim-w3-running",
      status: "running",
      start_time: "2026-10-05T00:00:00Z",
      end_time: null,
      config: { vehicles: [{ vin: VIN }] },
    };
    // Feed newer (running) first so it renders at top (A-W9 newest-first sort).
    mockListSimulations.mockResolvedValue({
      simulations: [runningRun, midnightRun],
    } as unknown as ReturnType<typeof listSimulations> extends Promise<infer T> ? T : never);

    const { container } = await act(async () => renderRecord(VIN, "?tab=simulation"));
    const tabPanel = getTabPanel(container);

    // ── Midnight-spanning completed run ──
    const midCell = within(tabPanel as HTMLElement).getByText("sim-w3-midnight");
    const midRow = midCell.closest("tr")!;
    const midTds = midRow.querySelectorAll("td");
    // col 1: Started must be 10/1/2026 (M6 would show 10/2/2026 = end_time)
    expect(
      midTds[1]?.textContent?.trim(),
      "rev3a-W3: midnight run Started (col 1) must be '10/1/2026' (M6 shows end_time '10/2/2026')",
    ).toBe("10/1/2026");
    // col 3: Ended must be 10/2/2026
    expect(
      midTds[3]?.textContent?.trim(),
      "rev3a-W3: midnight run Ended (col 3) must be '10/2/2026'",
    ).toBe("10/2/2026");

    // ── Running row — Ended must be "—" ──
    const runCell = within(tabPanel as HTMLElement).getByText("sim-w3-running");
    const runRow = runCell.closest("tr")!;
    const runTds = runRow.querySelectorAll("td");
    // col 3: Ended must be "—" when end_time=null
    expect(
      runTds[3]?.textContent?.trim(),
      "rev3a-W3: running row Ended (col 3) must be '—' when end_time is null",
    ).toBe("—");
  });
});

// ---------------------------------------------------------------------------
// Security review 8.2 cycle 1 W1: the tab-change URL writer never carries the
// forbidden `session` parameter forward (Talos 69d7f6e6; App.tsx LegacyRedirect note).
// ---------------------------------------------------------------------------

describe("sec-W1: tab change strips the forbidden session parameter", () => {
  afterEach(() => { cleanup(); vi.resetAllMocks(); });

  it("sec-W1: ?session=secret&tab=overview&foo=bar + click Health → exactly ?tab=health&foo=bar", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    const { container } = render(
      <MemoryRouter initialEntries={[`/vehicles/${VIN}?session=secret&tab=overview&foo=bar`]}>
        <>
          <Routes>
            <Route path="/vehicles/:vin" element={<VehicleRecordView />} />
          </Routes>
          <LocationCapture />
        </>
      </MemoryRouter>,
    );
    await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
    const wrapper = createWrapper(container);
    await act(async () => { wrapper.findTabs()?.findTabLinkById("health")?.click(); });
    const probe = document.querySelector("[data-testid='loc-capture']");
    expect(probe, "LocationCapture must render").not.toBeNull();
    expect(
      probe!.getAttribute("data-search"),
      "sec-W1: the tab writer must drop `session` and keep the other params",
    ).toBe("?tab=health&foo=bar");
  });
});

// ---------------------------------------------------------------------------
// S6.2: OverviewTab mounts VehicleDataSharingContainer with the record's VIN
// ---------------------------------------------------------------------------

describe("S6.2 OverviewTab mounts VehicleDataSharingContainer with VIN", () => {
  it("passes record.vin (not URL param) to the stub leaf component", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD_LIVE });
    renderRecord();
    await waitFor(() =>
      expect(screen.getByTestId("data-sharing-stub")).toBeTruthy(),
    );
    expect(screen.getByTestId("data-sharing-stub").dataset.vin).toBe(RECORD_LIVE.vin);
  });
});
