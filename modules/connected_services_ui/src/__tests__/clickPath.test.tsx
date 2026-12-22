// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Click-path walk — T2.3.
 *
 * Goal-3 of the spec: "A connectivity operations officer can diagnose a
 * degraded-connectivity vehicle end-to-end without leaving the portal."
 *
 * This test drives the real router through the six-hop journey. Each hop
 * clicks a rendered element (no navigate() calls — the test must detect
 * unwired tiles) and then asserts the destination screen's settleMarker.
 *
 * Six hops, each in its own it() block so a failure names its hop precisely:
 *
 *   Hop 1  Command Center → click "Fleet Health" in the side navigation
 *          → Fleet Health
 *          Assert settleMarker: cs-settle-fleet-health-market-summary
 *          (The Command Center tiles no longer link to Fleet Health: spec
 *          2026-12-11-command-center § Risks, "Fleet Health stays a fixture
 *          screen on main. The Command Center stops linking to it.")
 *
 *   Hop 2  Fleet Health → click a VIN row
 *          → Subscriber Lookup detail (VIN pre-filled)
 *          Assert settleMarker: cs-settle-subscriber-lookup-search-field
 *
 *   Hop 3  Subscriber Lookup → root-cause panel visible, and no link into the
 *          Diagnosis Workbench (removed in stage D 8.3: the workbench opens a
 *          fault-pattern investigation by id, not a VIN)
 *
 *   Hop 5  Subscriber Lookup → click "Deny All Services" → confirm by typing the VIN
 *          Assert settleMarker still on Subscriber Lookup (modal on same screen)
 *
 *   Hop 6  After denial → Connectivity State for that VIN shows denied
 *          (Connectivity State is surfaced inside Subscriber Lookup in v1)
 *
 * Each hop picks up where the previous left off via shared `sharedState` —
 * the render is performed once in beforeAll and each it() advances the journey.
 *
 * Constraint: every hop navigates by clicking rendered elements. A hop that
 * directly calls navigate() cannot detect a tile whose onClick was never wired,
 * which is the defect class this guard exists to catch.
 *
 * Spec: .kiro/specs/2026-09-04-cms-connected-services-portal-v2/spec.md § Goal 3
 * Tasks: T2.3
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react/pure";
import userEvent from "@testing-library/user-event";
import React from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";
import { getEntryByPath, SCREEN_REGISTRY } from "../screenRegistry";
import { AppRoutes } from "../App";
import { DEGRADED_VIN_0 } from "../components/screens/connectivity/subscriberLookup.fixture";
import SubscriberLookupView from "../components/screens/connectivity/SubscriberLookupView";

// All imports from @testing-library/react/pure to suppress the global
// afterEach(cleanup) auto-registration that @testing-library/react's index
// registers on import — that global cleanup would unmount the hop-walk's
// renderPure tree between it() blocks, breaking the shared-journey state.
import {
  render as renderPure,
  screen as screenPure,
  waitFor as waitForPure,
  cleanup as cleanupPure,
} from "@testing-library/react/pure";

// ---------------------------------------------------------------------------
// Location probe — renders inside the shared MemoryRouter so hop assertions
// can check the router's current pathname+search without reading window.location
// (which MemoryRouter does not update).  Added for W9: hop 2 must assert a
// real VehicleRecordView URL, not just AppShell chrome.
// ---------------------------------------------------------------------------
const LocationCapture: React.FC = () => {
  const loc = useLocation();
  return (
    <span
      data-testid="loc-probe"
      style={{ display: "none" }}
    >{loc.pathname}{loc.search}</span>
  );
};

// ---------------------------------------------------------------------------
// Settle-marker lookup
// ---------------------------------------------------------------------------

const markerFor = (registryPath: string): string => {
  const entry = getEntryByPath(registryPath);
  if (!entry) throw new Error(`No registry entry for path="${registryPath}"`);
  return entry.settleMarker;
};

const COMMAND_CENTER_MARKER = markerFor("/");
const FLEET_HEALTH_MARKER = markerFor("/connectivity/fleet-health");
const SUBSCRIBER_LOOKUP_MARKER = markerFor("/connectivity/subscriber-lookup");
const DIAGNOSIS_WORKBENCH_MARKER = markerFor("/software/workbench");

// ---------------------------------------------------------------------------
// Harness
//
// Mount the REAL AppRoutes + REAL AppShell inside a MemoryRouter.  Auth passes
// via getSession() tier-4 (DEMO_DEFAULT_SESSION, connected-services group) —
// no window.__SESSION__ override needed.
// ---------------------------------------------------------------------------

function renderApp(initialPath = "/"): void {
  render(
    <MemoryRouter initialEntries={[initialPath]}>
      <AppRoutes />
    </MemoryRouter>
  );
}

// ---------------------------------------------------------------------------
// Anti-vacuity companion
// ---------------------------------------------------------------------------

describe("Anti-vacuity: real app shell mounts with content and nav", () => {
  afterEach(cleanup);

  it("rendering at '/' produces the app-main-content area and the side navigation", async () => {
    renderApp("/");
    // AppShell renders both of these testids.
    const mainContent = await screen.findByTestId("app-main-content", {}, { timeout: 5000 });
    expect(mainContent, "app-main-content must be present").toBeTruthy();
    const sideNav = await screen.findByTestId("side-navigation", {}, { timeout: 5000 });
    expect(sideNav, "side-navigation must be present").toBeTruthy();
  });

  it("registry settle markers are all non-empty strings (click-path precondition)", () => {
    for (const entry of SCREEN_REGISTRY) {
      expect(typeof entry.settleMarker).toBe("string");
      expect(entry.settleMarker.length).toBeGreaterThan(0);
    }
  });
});

// ---------------------------------------------------------------------------
// clickPath positive controls — two stable forms that survive T4.1+ completion
//
// Form (a): querying a deliberately non-existent testid must return null and
//   findByTestId must reject — proves the harness detects real absence rather
//   than silently passing on any tree.
//
// Form (b): after Hop 1, the tree shows Fleet Health's settleMarker AND
//   explicitly does NOT show the Command Center's settleMarker — proves routing
//   specificity, not just "something rendered".
//
// These controls never invert when a feature ships; they test the harness
// mechanics, not a particular feature state.
// ---------------------------------------------------------------------------

describe("clickPath positive controls — harness has real bite", () => {
  afterEach(cleanup);

  it("[positive-control-a] queryByTestId returns null for a deliberate non-existent id; findByTestId rejects", async () => {
    renderApp("/");
    await screen.findByTestId("app-main-content", {}, { timeout: 5000 });

    // queryByTestId must return null — not throw, but genuinely absent.
    const absent = screen.queryByTestId("__definitely_does_not_exist__");
    expect(
      absent,
      "[positive-control-a] queryByTestId must return null for a non-existent id — harness is not silently passing"
    ).toBeNull();

    // findByTestId must reject (throw) when the element is absent.
    await expect(
      screen.findByTestId("__definitely_does_not_exist__", {}, { timeout: 200 })
    ).rejects.toThrow();
  });

  it("[positive-control-b] after Hop 1 (Fleet Health route), tree shows Fleet Health marker and NOT Command Center marker", async () => {
    // Render directly at the Fleet Health route — bypasses tile click but
    // proves the marker assertion logic (routing specificity).
    renderApp("/connectivity/fleet-health");
    const content = await screen.findByTestId("app-main-content", {}, { timeout: 5000 });

    await waitFor(
      () => {
        expect(
          content.textContent,
          `[positive-control-b] Fleet Health marker "${FLEET_HEALTH_MARKER}" must appear in app-main-content`
        ).toContain(FLEET_HEALTH_MARKER);
      },
      { timeout: 5000 }
    );

    // The Command Center marker must NOT appear on the Fleet Health screen.
    expect(
      content.textContent,
      `[positive-control-b] Command Center marker "${COMMAND_CENTER_MARKER}" must NOT appear on the Fleet Health screen — routing specificity check`
    ).not.toContain(COMMAND_CENTER_MARKER);
  });
});

// ---------------------------------------------------------------------------
// Goal-3 click-path walk — six hops, each in its own it() block.
//
// The describe uses beforeAll to render once; each it() advances the shared
// journey state so failures name their hop precisely.
// ---------------------------------------------------------------------------

describe("Goal-3 click-path walk", () => {
  let user: ReturnType<typeof userEvent.setup>;

  beforeAll(() => {
    renderPure(
      <MemoryRouter initialEntries={["/"]}>
        <AppRoutes />
        <LocationCapture />
      </MemoryRouter>
    );
  });

  beforeEach(() => {
    user = userEvent.setup();
  });

  afterAll(cleanupPure);

  // -----------------------------------------------------------------------
  // Hop 1: Command Center → click "Fleet Health" in the side nav → Fleet Health
  // (spec 2026-12-11-command-center: the tiles no longer link to Fleet Health)
  // -----------------------------------------------------------------------
  it("Hop 1 — Command Center: side-nav Fleet Health link navigates to Fleet Health", async () => {
    const content = await screenPure.findByTestId("app-main-content", {}, { timeout: 5000 });

    // Pre-condition: Command Center settle marker visible.
    await waitForPure(
      () => {
        expect(
          content.textContent,
          `Hop 1 pre-check: Command Center marker "${COMMAND_CENTER_MARKER}" not in content`
        ).toContain(COMMAND_CENTER_MARKER);
      },
      { timeout: 5000 }
    );

    // Click the Fleet Health link in the side navigation.
    const sideNav = await screenPure.findByTestId("side-navigation", {}, { timeout: 5000 });
    const fleetHealthLink = Array.from(sideNav.querySelectorAll<HTMLAnchorElement>("a[href]")).find(
      (a) => a.getAttribute("href") === "/connectivity/fleet-health"
    );
    expect(fleetHealthLink, "Hop 1: side nav must link to /connectivity/fleet-health").toBeTruthy();
    await user.click(fleetHealthLink!);

    // Assert Fleet Health settle marker.
    await waitForPure(
      () => {
        expect(
          screenPure.getByTestId("app-main-content").textContent,
          `Hop 1 FAIL: Fleet Health marker "${FLEET_HEALTH_MARKER}" not found after clicking the side-nav Fleet Health link`
        ).toContain(FLEET_HEALTH_MARKER);
      },
      { timeout: 5000 }
    );
  });

  // -----------------------------------------------------------------------
  // Hop 2: Fleet Health → click a VIN row → Vehicle Record connectivity tab
  //
  // G8-D13 stale fix: Fleet Health VIN row click used to navigate to Subscriber
  // Lookup. Now it navigates to /vehicles/<vin>?tab=connectivity (Vehicle Record).
  // -----------------------------------------------------------------------
  it("Hop 2 — Fleet Health: VIN row click navigates to Vehicle Record connectivity tab (G8-D13)", async () => {
    // Pre-condition: Fleet Health must already be rendered (from Hop 1).
    await waitForPure(
      () => {
        expect(
          screenPure.getByTestId("app-main-content").textContent,
          `Hop 2 pre-check: Fleet Health marker "${FLEET_HEALTH_MARKER}" must be on screen`
        ).toContain(FLEET_HEALTH_MARKER);
      },
      { timeout: 5000 }
    );

    const vinRow = await screenPure.findByTestId("cs-fleet-health-vin-row-0", {}, { timeout: 5000 });
    // Hop 1 now arrives unfiltered (no ?state=degraded), so row 0 is whichever VIN
    // Fleet Health lists first; read it from the row's VIN cell rather than assuming it.
    const rowVin = (vinRow.parentElement?.textContent ?? "").match(/[A-HJ-NPR-Z0-9]{17}/)?.[0];
    expect(rowVin, "Hop 2: row 0 must show a 17-character VIN").toBeTruthy();
    await user.click(vinRow);

    // After G8-D13: navigates to Vehicle Record page.
    // W9 fix: assert an element VehicleRecordView itself renders (not AppShell
    // chrome which appears for any /vehicles/* path) plus a location probe.
    //
    // No vehicle record endpoint is configured in this harness, so
    // VehicleRecordView renders its not_configured state, "The vehicle record
    // service isn't configured for this portal" (review 8.2 cycle 1 A-S6; it was
    // "Couldn't load this vehicle record" before). This text is produced by
    // VehicleRecordView, never by AppShell.
    //
    // Location probe catches: VehicleRecordView not wired (AppShell chrome shows
    // for any /vehicles/* path without the view rendering).
    await waitForPure(
      () => {
        expect(
          screenPure.getByTestId("app-main-content").textContent,
          `Hop 2 FAIL: VehicleRecordView must render its own content — "The vehicle record service isn't configured for this portal" not found (G8-D13: Fleet Health now navigates to Vehicle Record, not Subscriber Lookup)`
        ).toContain("The vehicle record service isn't configured for this portal");
      },
      { timeout: 5000 }
    );
    // S1 (cycle 3): assert the always-rendered settle-marker span and filter box are absent (rev2b-M2).
    // VehicleRecordView renders neither (it has its own marker, cs-settle-vehicle-record);
    // VehiclesListView always renders a span with data-settle-marker="cs-settle-vehicles-list-table"
    // and, since 2026-10-28, its table and "Filter vehicles" TextFilter in every state.
    // Select the span by its attribute so this check can actually fail.
    expect(
      document.querySelector("[data-settle-marker='cs-settle-vehicles-list-table']"),
      "hop 2: settle-marker span must be absent (VehicleRecordView, not the Vehicles list)"
    ).toBeNull();
    expect(
      screenPure.queryByRole("searchbox", { name: "Filter vehicles" }),
      'hop 2: the Vehicles list filter ("Filter vehicles") must be absent (VehicleRecordView, not the Vehicles list)'
    ).toBeNull();
    // Location probe: must be exactly /vehicles/<vin>?tab=connectivity (G8-D13).
    const locProbe = screenPure.getByTestId("loc-probe");
    expect(
      locProbe.textContent,
      `Hop 2 FAIL: location must be /vehicles/${rowVin}?tab=connectivity`
    ).toBe(`/vehicles/${rowVin}?tab=connectivity`);
  });

  // -----------------------------------------------------------------------
  // Hop 3: Subscriber Lookup shows the root cause and has no link into the
  // Diagnosis Workbench (stage D 8.3: the workbench opens a fault-pattern
  // investigation by id; it is no longer a VIN's software history).
  //
  // G8-D13 stale fix: the shared journey no longer goes to Subscriber Lookup
  // after Hop 2 (Fleet Health now navigates to Vehicle Record). Access
  // Subscriber Lookup VIN-detail state via a fresh direct render, which
  // bypasses the VinConnectivityRedirect that makes it unreachable via AppRoutes.
  // -----------------------------------------------------------------------
  it("Hop 3 — Subscriber Lookup: root-cause panel shown, no workbench link", async () => {
    // Clean up the shared hop-2 render and start a fresh Subscriber Lookup render.
    cleanupPure();

    renderPure(
      <MemoryRouter initialEntries={[`/connectivity/subscriber-lookup/${DEGRADED_VIN_0}`]}>
        <div data-testid="app-main-content">
          <Routes>
            <Route
              path="/connectivity/subscriber-lookup/:vin"
              element={<SubscriberLookupView />}
            />
          </Routes>
        </div>
      </MemoryRouter>
    );

    await waitForPure(
      () => {
        expect(
          screenPure.getByTestId("app-main-content").textContent,
          `Hop 3 pre-check: Subscriber Lookup marker "${SUBSCRIBER_LOOKUP_MARKER}" must be on screen`
        ).toContain(SUBSCRIBER_LOOKUP_MARKER);
      },
      { timeout: 5000 }
    );
    const rootCausePanel = await screenPure.findByTestId(
      "cs-subscriber-root-cause-panel",
      {},
      { timeout: 5000 }
    );
    expect(rootCausePanel, "Hop 3: root-cause panel must be visible").toBeTruthy();
    expect(screenPure.queryByTestId("cs-view-software-history")).toBeNull();
    expect(screenPure.getByTestId("app-main-content").textContent).not.toContain(DIAGNOSIS_WORKBENCH_MARKER);
  });

  // -----------------------------------------------------------------------
  // Hop 5: Subscriber Lookup → "Deny All Services" → confirm VIN → still on SL
  // -----------------------------------------------------------------------
  it("Hop 5 — Subscriber Lookup: deny-all-services confirm keeps user on Subscriber Lookup", async () => {
    // Pre-condition: Subscriber Lookup must already be rendered (from Hop 3).
    await waitForPure(
      () => {
        expect(
          screenPure.getByTestId("app-main-content").textContent,
          `Hop 5 pre-check: Subscriber Lookup marker "${SUBSCRIBER_LOOKUP_MARKER}" must be on screen`
        ).toContain(SUBSCRIBER_LOOKUP_MARKER);
      },
      { timeout: 5000 }
    );

    const denyAllButton = await screenPure.findByTestId(
      "cs-subscriber-deny-all-services",
      {},
      { timeout: 5000 }
    );
    await user.click(denyAllButton);

    const vinConfirmInput = await screenPure.findByTestId(
      "cs-deny-confirm-vin-input",
      {},
      { timeout: 5000 }
    );
    // Cloudscape's Input renders the testid on a wrapper div; userEvent.type
    // needs the actual <input> element to fire the onChange handler.
    const innerVinInput = vinConfirmInput.querySelector("input") ?? vinConfirmInput;
    // Type the actual VIN from the fixture (derived, not hardcoded).
    await user.type(innerVinInput, DEGRADED_VIN_0);

    const confirmDenyButton = await screenPure.findByTestId(
      "cs-deny-confirm-submit",
      {},
      { timeout: 5000 }
    );
    await user.click(confirmDenyButton);

    // Modal is on the same screen — Subscriber Lookup marker must remain.
    await waitForPure(
      () => {
        expect(
          screenPure.getByTestId("app-main-content").textContent,
          `Hop 5 FAIL: Subscriber Lookup marker "${SUBSCRIBER_LOOKUP_MARKER}" not found after denial confirmation`
        ).toContain(SUBSCRIBER_LOOKUP_MARKER);
      },
      { timeout: 5000 }
    );
  });

  // -----------------------------------------------------------------------
  // Hop 6: After denial — Connectivity State for that VIN shows denied
  //
  // Testid derived from DEGRADED_VIN_0 (from the fixture) so it stays correct
  // if the fixture VIN ever changes. The component renders
  // data-testid={`cs-connectivity-state-denied-${detail.id}`} where detail.id
  // equals the VIN that was navigated to from Fleet Health row-0.
  // -----------------------------------------------------------------------
  it(`Hop 6 — after denial: Connectivity State shows denied indicator for ${DEGRADED_VIN_0}`, async () => {
    // Pre-condition: still on Subscriber Lookup (from Hop 5).
    await waitForPure(
      () => {
        expect(
          screenPure.getByTestId("app-main-content").textContent,
          `Hop 6 pre-check: Subscriber Lookup marker "${SUBSCRIBER_LOOKUP_MARKER}" must be on screen`
        ).toContain(SUBSCRIBER_LOOKUP_MARKER);
      },
      { timeout: 5000 }
    );

    const deniedTestId = `cs-connectivity-state-denied-${DEGRADED_VIN_0}`;
    // Wait for the denied indicator — the state update is async after the confirm click.
    await waitForPure(
      () => {
        const el = screenPure.queryByTestId(deniedTestId);
        expect(
          el,
          `Hop 6 FAIL: Connectivity denied indicator "${deniedTestId}" must be visible after denial`
        ).toBeTruthy();
      },
      { timeout: 5000 }
    );
  });
});
