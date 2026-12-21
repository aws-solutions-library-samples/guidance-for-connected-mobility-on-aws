// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * AppShell.test.tsx — T3.3 shell tests.
 *
 * Spec: .kiro/specs/2026-09-04-cms-connected-services-portal-v2/tasks.md T3.3
 *
 * Verify contract:
 *   `npx vitest run src/components/layout`
 *
 * Key assertion required by spec T3.3:
 *   "assert in a test that the nav item count equals getNavSections()'s total
 *   entry count, so a hardcoded second list fails"
 *
 * Additional assertions per AC1–AC6:
 *   AC1  <header id="h"> is rendered
 *   AC1  TopNavigation identity title is "Connected Services"
 *   AC1  Find vehicle search box in the top bar (spec G8-D14)
 *   AC1  No approvals button, count or badge in the top bar; stop-ship stays in the nav
 *   AC2  Nav item count equals getNavSections() total entry count
 *   AC4  SimulatedDataBanner is rendered (non-dismissible: no dismiss button)
 *   AC5  PlaceholderPanel appears for placeholder-availability entries (synthetic
 *        entry since 2026-10-26; no real placeholder screen remains)
 *   AC6  NotFound renders for unknown routes
 */

import { render, screen, within } from "@testing-library/react";
import React from "react";
import Input from "@cloudscape-design/components/input";
import TopNavigation from "@cloudscape-design/components/top-navigation";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { cleanup } from "@testing-library/react";

import AppShell from "../AppShell";
import NotFound from "../NotFound";
import { SCREEN_REGISTRY, getNavSections, type ScreenEntry } from "../../../screenRegistry";

// ---------------------------------------------------------------------------
// Helper — render AppShell at a given path via MemoryRouter
// ---------------------------------------------------------------------------

function renderShellAt(pathname: string, children?: React.ReactNode) {
  return render(
    <MemoryRouter initialEntries={[pathname]}>
      <Routes>
        <Route
          path="*"
          element={
            <AppShell>
              {children ?? (
                <div data-testid="shell-child">Shell child content</div>
              )}
            </AppShell>
          }
        />
      </Routes>
    </MemoryRouter>
  );
}

afterEach(cleanup);

/** Matches the dot Cloudscape renders for a TopNavigation utility with `badge: true`. */
const BADGE_SELECTOR = '[class*="badge"]';

/** Any text-like field: what a search box in the top bar would render. */
const TOP_BAR_INPUT_SELECTOR = "input, textarea, [contenteditable='true']";

// ---------------------------------------------------------------------------
// AC1 — header, identity, no search box, no approvals utility
// ---------------------------------------------------------------------------

describe("AC1 — top bar", () => {
  it("renders <header id='h'>", () => {
    renderShellAt("/");
    const header = document.getElementById("h");
    expect(header, "<header id='h'> must be present").not.toBeNull();
    expect(header!.tagName.toLowerCase()).toBe("header");
  });

  it("renders TopNavigation identity title 'Connected Services'", () => {
    renderShellAt("/");
    // TopNavigation renders the identity title multiple times (virtual + real
    // variants for responsive sizing) — use getAllByText.
    const matches = screen.getAllByText("Connected Services");
    expect(matches.length).toBeGreaterThan(0);
  });

  it("carries a 'Find vehicle by VIN' search box in the top bar (spec G8-D14)", () => {
    // S2.1 replacement — the old "no search box" assertion is superseded by spec G8-D14,
    // which adds a Cloudscape Input (type="search", ariaLabel="Find vehicle",
    // placeholder="Find vehicle by VIN") to AppShell.tsx's TopNavigation search slot.
    //
    // S3.2 must add to AppShell.tsx:
    //   search={
    //     <Input
    //       type="search"
    //       ariaLabel="Find vehicle"
    //       placeholder="Find vehicle by VIN"
    //       value={findVehicleText}
    //       onChange={({ detail }) => setFindVehicleText(detail.value)}
    //       onKeyDown={...}  // Enter triggers resolveFindVehicle + navigate
    //     />
    //   }
    //
    // This test FAILS until S3.2 adds the Input to AppShell.tsx.
    renderShellAt("/");
    const topBar = screen.getByTestId("app-top-bar");

    // The search box must be a searchbox-role input (type="search")
    const searchBoxes = within(topBar).queryAllByRole("searchbox");
    expect(
      searchBoxes.length,
      'TopNavigation must include a Find vehicle search box (spec G8-D14). ' +
        'S3.2 adds Input type="search" ariaLabel="Find vehicle" placeholder="Find vehicle by VIN" ' +
        'to AppShell.tsx TopNavigation search slot.',
    ).toBeGreaterThan(0);

    // The placeholder must be exactly "Find vehicle by VIN"
    const byPlaceholder = within(topBar).queryAllByPlaceholderText("Find vehicle by VIN");
    expect(
      byPlaceholder.length,
      'Search box placeholder must be "Find vehicle by VIN" (spec G8-D14).',
    ).toBeGreaterThan(0);

    // The ariaLabel must be exactly "Find vehicle" (spec G8-D14, S10)
    const byAriaLabel = within(topBar).queryAllByRole("searchbox", { name: "Find vehicle" });
    expect(
      byAriaLabel.length,
      'Search box aria-label must be "Find vehicle" (spec G8-D14). ' +
        'AppShell.tsx Input must have ariaLabel="Find vehicle".',
    ).toBeGreaterThan(0);

    // Positive control: the account menu is still present
    expect(within(topBar).getAllByRole("button", { name: "Account and sign out" }).length).toBeGreaterThan(0);
  });

  it("positive control: the search-box checks do find a search slot in a real TopNavigation", () => {
    // Without this, a Cloudscape markup change could make the absence check above
    // pass on any input.
    const { container } = render(
      <TopNavigation
        identity={{ title: "x", href: "/" }}
        search={<Input value="" onChange={() => undefined} placeholder="Search by VIN" type="search" />}
      />,
    );
    expect(container.querySelectorAll(TOP_BAR_INPUT_SELECTOR).length).toBeGreaterThan(0);
    expect(within(container).queryAllByRole("searchbox").length).toBeGreaterThan(0);
    expect(within(container).queryAllByPlaceholderText(/search|vin/i).length).toBeGreaterThan(0);
    cleanup();
    // An untyped Input renders a textbox, not a searchbox: the textbox check can fire too.
    const untyped = render(
      <TopNavigation
        identity={{ title: "x", href: "/" }}
        search={<Input value="" onChange={() => undefined} placeholder="Find a vehicle" />}
      />,
    );
    expect(within(untyped.container).queryAllByRole("textbox").length).toBeGreaterThan(0);
  });

  it("carries no approvals button, count or badge", () => {
    // "Pending (3)" was a hardcoded constant with no data behind it; with the number
    // gone the button only duplicated the nav's Stop-Ship / Stop-Sale entry, so it was
    // removed (issues/2026-10-02-cs-sales-screen-honesty/).
    renderShellAt("/");
    const topBar = screen.getByTestId("app-top-bar");
    expect(within(topBar).queryByRole("button", { name: /approval|pending/i })).toBeNull();
    expect(within(topBar).queryByText(/approval|pending/i)).toBeNull();
    expect(within(topBar).queryByText(/\(\d+\)/)).toBeNull();
    // Cloudscape draws a utility's notification badge as a dot next to the icon.
    expect(topBar.querySelector(BADGE_SELECTOR)).toBeNull();
    // Positive control for the queries above: the account menu is still there.
    expect(within(topBar).getAllByRole("button", { name: "Account and sign out" }).length).toBeGreaterThan(0);
  });

  it("the stop-ship holds screen stays reachable from the nav", () => {
    renderShellAt("/");
    const link = screen.getAllByRole("link", { name: "Stop-Ship / Stop-Sale" })[0];
    expect(link.getAttribute("href")).toBe("/manufacturing/stop-ship");
  });

  it("positive control: the badge selector does find a real TopNavigation badge", () => {
    // Without this, a Cloudscape class rename would make the absence check above
    // pass on any input.
    const { container } = render(
      <TopNavigation
        identity={{ title: "x", href: "/" }}
        utilities={[{ type: "button", text: "Alerts", iconName: "notification", badge: true }]}
      />,
    );
    expect(container.querySelector(BADGE_SELECTOR)).not.toBeNull();
  });

});

// ---------------------------------------------------------------------------
// G8-D13 nav order (S2.2 Accept 2) — Vehicles first, then Command Center
//
// New test IDs added by S2.2 (S3.2 must satisfy these):
//   S2.2-AS-1  "Vehicles is the first side-nav link, href /vehicles (spec G8-D13)"
//   S2.2-AS-2  "Command Center is the second side-nav link (spec G8-D13)"
// ---------------------------------------------------------------------------

describe("G8-D13 — nav order: Vehicles first, then Command Center (S2.2 Accept 2)", () => {
  it("S2.2-AS-1: Vehicles is the first side-nav link, href /vehicles (spec G8-D13)", () => {
    // S3.2 must:
    //   1. Add "vehicles" as the first element of SECTION_ORDER in screenRegistry.ts
    //   2. Add a SCREEN_REGISTRY entry { section: "vehicles", path: "/vehicles", label: "Vehicles", … }
    //   3. Add "vehicles": "Vehicles" to SECTION_LABELS
    //   4. Update ScreenSection type to include "vehicles"
    //
    // The SideNavigation renders each registered entry as an <a>.
    // This test fails until S3.2 adds the Vehicles section as the first in SECTION_ORDER.
    renderShellAt("/connectivity/fleet-health");
    const sideNav = document.querySelector("[data-testid='side-navigation']");
    expect(sideNav, "SideNavigation must be in the DOM").not.toBeNull();

    // All <a> links in the side nav; the first is the header ("Connected Services")
    const allLinks = Array.from(sideNav!.querySelectorAll("a"));
    // Filter out the header link
    const screenLinks = allLinks.filter(
      (a) => a.textContent?.trim() !== "Connected Services"
    );

    expect(
      screenLinks.length,
      "SideNavigation must have at least one screen link",
    ).toBeGreaterThan(0);

    const firstLink = screenLinks[0];
    expect(
      firstLink.textContent?.trim(),
      'First side-nav link must be "Vehicles" (spec G8-D13). ' +
        'S3.2 must put "vehicles" first in SECTION_ORDER.',
    ).toBe("Vehicles");
    expect(
      firstLink.getAttribute("href"),
      'First side-nav link href must be "/vehicles".',
    ).toBe("/vehicles");
  });

  it("S2.2-AS-2: Command Center link follows Vehicles (spec G8-D13)", () => {
    renderShellAt("/");
    const sideNav = document.querySelector("[data-testid='side-navigation']");
    expect(sideNav).not.toBeNull();

    const allLinks = Array.from(sideNav!.querySelectorAll("a"));
    const screenLinks = allLinks.filter(
      (a) => a.textContent?.trim() !== "Connected Services"
    );

    // After Vehicles (index 0), Command Center should be next
    expect(screenLinks.length).toBeGreaterThan(1);
    const secondLink = screenLinks[1];
    expect(
      secondLink.textContent?.trim(),
      'Second side-nav link must be "Command Center" (spec G8-D13). ' +
        'Command Center section ("command-center") must follow "vehicles" in SECTION_ORDER.',
    ).toBe("Command Center");
    expect(secondLink.getAttribute("href")).toBe("/");
  });
});

// ---------------------------------------------------------------------------
// AC2 — nav item count equals getNavSections() total entry count
// ---------------------------------------------------------------------------

describe("AC2 — nav item count matches registry (hardcoded second list would fail)", () => {
  it("total link items in <nav> equals the total entries across all sections", () => {
    renderShellAt("/connectivity/fleet-health");

    // Count the total entries across all seven sections.
    const expectedCount = getNavSections().reduce(
      (acc, section) => acc + section.entries.length,
      0
    );

    // All 23 entries are in the registry.
    expect(expectedCount).toBe(SCREEN_REGISTRY.length);

    // Count rendered nav links. SideNavigation renders each link as an <a>
    // inside the nav landmark. We query the nav landmark and count its links.
    // We use getAllByRole('navigation') → pick the SideNavigation one.
    // Use querySelector on the container because Cloudscape's nav has no
    // accessible name we can rely on.
    const navEl = document.querySelector("[data-testid='app-main-content']")
      ?.closest("[data-testid='app-layout']")
      // AppLayout does not surface a test-id for the nav pane; query the nav
      // landmark directly.
      ?? document.body;

    // Find all <a> elements inside the side-navigation.
    // Cloudscape's SideNavigation renders each link item as an <a>.
    const sideNavEl = document.querySelector("[data-testid='side-navigation']");
    expect(sideNavEl, "SideNavigation must be in the DOM").not.toBeNull();

    const navLinks = sideNavEl!.querySelectorAll("a");
    // The SideNavigation header also has an <a>; subtract it.
    // The header link text is "Connected Services" (the identity/header prop).
    const headerLinks = Array.from(navLinks).filter(
      (a) => a.textContent?.trim() === "Connected Services"
    );
    const screenLinks = navLinks.length - headerLinks.length;

    // The screen link count must equal the registry entry count.
    // A hardcoded second list would inflate this number above expectedCount.
    expect(
      screenLinks,
      `Nav link count (${screenLinks}) must equal registry entry count (${expectedCount}). ` +
        `A hardcoded second nav list would produce a higher count and fail this assertion.`
    ).toBe(expectedCount);
  });

  it("getNavSections() and SCREEN_REGISTRY are the sole source — no second registry", () => {
    // If a second nav list existed, the nav section count would exceed the registry's.
    // This test confirms the two counts are in sync.
    const sections = getNavSections();
    const totalFromSections = sections.reduce(
      (acc, s) => acc + s.entries.length,
      0
    );
    expect(totalFromSections).toBe(SCREEN_REGISTRY.length);
  });
});

// ---------------------------------------------------------------------------
// Simulated-data disclosure — amended 2026-09-05
//
// T3.3 AC4 originally required a non-dismissible SimulatedDataBanner inside the
// content area. It rendered on all 26 screens and, together with 227 per-value
// badges, made the portal unreadable, so the banner was removed 2026-09-05.
//
// A compact top-bar chip was added in its place. That was an UNREQUESTED deviation:
// the user's instruction was "remove all the simulated stuff … maybe on the login page
// one time", and a standing chip on all 26 screens is not that. It was flagged as such
// in decisions.md when added, and the user asked for it gone on 2026-09-07.
//
// So the disclosure now appears EXACTLY ONCE, on the sign-in screen (SignIn.tsx,
// data-testid="simulated-data-notice"), which is what was asked for. These tests pin
// that shape: nothing in the shell, and no chip in the top bar.
//
// Honesty of the data itself does not rest on any of this. It is carried by the
// provenance contract that stayed: ProvenanceValue<T>, assertProvenance()'s runtime
// throw, the fixture guard, the render guard, and the `-simulated` testid suffixes.
// The badge was always the least load-bearing part.
// ---------------------------------------------------------------------------

describe("simulated-data disclosure", () => {
  it("no longer renders the full-width banner inside the content area", () => {
    renderShellAt("/");
    expect(screen.queryByTestId("simulated-data-banner")).toBeNull();
  });

  it("does NOT put a standing simulated-data chip in the top bar", () => {
    renderShellAt("/");
    const header = document.querySelector("#h");
    expect(header, "top bar must render").toBeTruthy();
    expect(
      header?.textContent?.toLowerCase().includes("simulated data") ?? false,
      "the top bar must NOT carry a simulated-data chip — the disclosure belongs on " +
        "the sign-in screen only, per the user's 2026-09-07 instruction. An earlier " +
        "revision of this test asserted the opposite, encoding an unrequested " +
        "deviation as a requirement."
    ).toBe(false);
  });

  it("renders no dismissible controls in the top bar", () => {
    renderShellAt("/");
    const header = document.querySelector("#h");
    const dismissables = Array.from(header?.querySelectorAll("button") ?? []).filter(
      (btn) => btn.getAttribute("aria-label")?.toLowerCase().includes("dismiss") ?? false
    );
    expect(dismissables.length).toBe(0);
  });
});

// ---------------------------------------------------------------------------
// AC5 — PlaceholderPanel renders for placeholder entries
//
// No real placeholder screen exists since 2026-10-26: Security Monitor (R155), the only
// one, was dropped (spec 2026-10-26-cs-portal-screen-drops), and placeholderInventory I3
// refuses a new one unless allowlisted. AppShell keeps the placeholder branch, so these
// cases exercise it with a synthetic entry pushed onto the real registry for each test
// and removed after it. AppShell reads SCREEN_REGISTRY at render time, so the entry is
// seen by the code under test, not by a test-local copy.
// ---------------------------------------------------------------------------

const PROBE_ENTRY: ScreenEntry = {
  id: "placeholder-probe",
  label: "Placeholder Probe",
  path: "/__placeholder-probe",
  section: "software",
  settleMarker: "cs-settle-placeholder-probe-panel",
  availability: "placeholder",
  dataSource: "fixture",
};

describe("AC5 — PlaceholderPanel for placeholder-availability screens", () => {
  beforeEach(() => {
    SCREEN_REGISTRY.push(PROBE_ENTRY);
  });
  afterEach(() => {
    const i = SCREEN_REGISTRY.indexOf(PROBE_ENTRY);
    if (i >= 0) SCREEN_REGISTRY.splice(i, 1);
  });

  it("renders PlaceholderPanel for a placeholder route", () => {
    renderShellAt(PROBE_ENTRY.path);
    // PlaceholderPanel has data-testid="placeholder-panel"
    expect(screen.getByTestId("placeholder-panel")).toBeTruthy();
    // ...in place of the routed screen.
    expect(screen.queryByTestId("shell-child")).toBeNull();
  });

  it("PlaceholderPanel carries the screen's settleMarker", () => {
    renderShellAt(PROBE_ENTRY.path);
    expect(screen.getByText(PROBE_ENTRY.settleMarker)).toBeTruthy();
  });

  it("names the screen label in the placeholder panel heading", () => {
    renderShellAt(PROBE_ENTRY.path);
    // The panel heading is an h2 inside PlaceholderPanel.
    // (h1 is the PageHeader title; h2 is the PlaceholderPanel header)
    const heading = screen.getByRole("heading", {
      level: 2,
      name: PROBE_ENTRY.label,
    });
    expect(heading).toBeTruthy();
  });

  it("positive control: the same path as an active entry renders children, not the panel", () => {
    PROBE_ENTRY.availability = "active";
    try {
      renderShellAt(PROBE_ENTRY.path);
      expect(document.querySelector("[data-testid='placeholder-panel']")).toBeNull();
      expect(screen.getByTestId("shell-child")).toBeTruthy();
    } finally {
      PROBE_ENTRY.availability = "placeholder";
    }
  });

  it("does NOT render PlaceholderPanel for an active route", () => {
    renderShellAt("/connectivity/fleet-health");
    // PlaceholderPanel should not be rendered for active screens.
    const panel = document.querySelector("[data-testid='placeholder-panel']");
    expect(panel, "PlaceholderPanel must not appear for active routes").toBeNull();
  });

  it("renders children for active routes instead of PlaceholderPanel", () => {
    renderShellAt(
      "/connectivity/fleet-health",
      <div data-testid="active-child">Active screen content</div>
    );
    expect(screen.getByTestId("active-child")).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// AC6 — NotFound renders standalone
// ---------------------------------------------------------------------------

describe("AC6 — NotFound", () => {
  it("renders the not-found view when mounted standalone", () => {
    render(
      <MemoryRouter initialEntries={["/totally-unknown-path"]}>
        <Routes>
          <Route path="*" element={<NotFound />} />
        </Routes>
      </MemoryRouter>
    );
    expect(screen.getByTestId("not-found-view")).toBeTruthy();
  });

  it("not-found view contains guidance text", () => {
    render(
      <MemoryRouter initialEntries={["/another-unknown"]}>
        <Routes>
          <Route path="*" element={<NotFound />} />
        </Routes>
      </MemoryRouter>
    );
    expect(screen.getByText(/page not found/i)).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// AppLayout props — headerSelector, navigationWidth, toolsHide
// ---------------------------------------------------------------------------

describe("AppLayout wiring", () => {
  it("renders the AppLayout element", () => {
    renderShellAt("/");
    expect(screen.getByTestId("app-layout")).toBeTruthy();
  });

  it("renders <main> inside AppLayout content", () => {
    renderShellAt("/");
    expect(screen.getByTestId("app-main-content")).toBeTruthy();
  });

  it("PageHeader title is derived from pageConfig for the current path", () => {
    renderShellAt("/connectivity/fleet-health");
    // getPageConfig("/connectivity/fleet-health") returns title "Fleet Health"
    const h1 = screen.getByRole("heading", { level: 1 });
    expect(h1.textContent).toBe("Fleet Health");
  });

  it("Command Center path renders 'Command Center' as the page title", () => {
    renderShellAt("/");
    const h1 = screen.getByRole("heading", { level: 1 });
    expect(h1.textContent).toBe("Command Center");
  });
});
