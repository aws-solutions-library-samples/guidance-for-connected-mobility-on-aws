// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * droppedScreens.test.tsx — five screens removed from the portal (user decisions 2026-10-26).
 *
 * Spec: .kiro/specs/2026-10-26-cs-portal-screen-drops/spec.md § Decision
 *
 * Available Vehicles, Signal Detection, Security Monitor (R155), Build & Order and Feature
 * Catalog are removed completely. Their old URLs redirect, query string kept (minus `session`, which
 * LegacyRedirect strips), to the nearest live screen so bookmarks and guide links land
 * somewhere real:
 *
 *   /connectivity/available-vehicles → /sales/subscribers
 *   /software/signals                → /diagnostics/quality-signals
 *   /software/security               → /
 *   /manufacturing/build-order       → /manufacturing/factory-registration
 *   /sales/feature-catalog           → /sales/connectivity-plans
 *
 * The redirect cases render the REAL route table (AppRoutes) and read where the router
 * actually lands, plus the target screen's own settle marker in the content area. A
 * redirect pointed at the wrong screen, a bare <Navigate> (drops the query string), or the
 * old route left in place each fails here.
 */

import { existsSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";

import { AppRoutes } from "../App";
import AppShell from "../components/layout/AppShell";
import { getPageConfig } from "../components/commons/pageConfig";
import { SCREEN_REGISTRY, getAllPaths, getNavSections } from "../screenRegistry";

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = resolve(HERE, "..");

interface DroppedScreen {
  id: string;
  label: string;
  path: string;
  /** Settle marker the removed view rendered; must not appear after the redirect. */
  oldMarker: string;
  /** Screens folder under src/components/screens/. */
  folder: string;
  /** Module stem: the view was `<stem>View.tsx`, a fixture `<camelStem>.fixture.ts`. */
  stem: string;
  hadFixture: boolean;
  redirectTo: string;
}

// Module names are assembled from their stems rather than written out, so the task's
// leftover-reference grep (`grep -rn "<Name>View\|<name>.fixture" src`) finds only real
// references, never this guard.
const viewName = (d: DroppedScreen): string => `${d.stem}View`;
const fixtureName = (d: DroppedScreen): string =>
  `${d.stem.charAt(0).toLowerCase()}${d.stem.slice(1)}.fixture`;
/** View and fixture files that must be gone (paths relative to src/). */
const filesOf = (d: DroppedScreen): string[] => [
  `components/screens/${d.folder}/${viewName(d)}.tsx`,
  ...(d.hadFixture ? [`components/screens/${d.folder}/${fixtureName(d)}.ts`] : []),
];

const DROPPED: DroppedScreen[] = [
  {
    id: "available-vehicles",
    label: "Available Vehicles",
    path: "/connectivity/available-vehicles",
    oldMarker: "cs-settle-available-vehicles-list",
    folder: "connectivity",
    stem: "AvailableVehicles",
    hadFixture: false,
    redirectTo: "/sales/subscribers",
  },
  {
    id: "signal-detection",
    label: "Signal Detection",
    path: "/software/signals",
    oldMarker: "cs-settle-signal-detection-card-feed",
    folder: "software",
    stem: "SignalDetection",
    hadFixture: true,
    redirectTo: "/diagnostics/quality-signals",
  },
  {
    id: "security-monitor",
    label: "Security Monitor (R155)",
    path: "/software/security",
    oldMarker: "cs-settle-security-monitor-placeholder-panel",
    folder: "software",
    stem: "SecurityMonitor",
    hadFixture: false,
    redirectTo: "/",
  },
  {
    id: "build-order",
    label: "Build & Order",
    path: "/manufacturing/build-order",
    oldMarker: "cs-settle-build-order-configuration-summary",
    folder: "manufacturing",
    stem: "BuildOrder",
    hadFixture: true,
    redirectTo: "/manufacturing/factory-registration",
  },
  {
    // Added by user decision 2026-10-26, while the first four were being built.
    id: "feature-catalog",
    label: "Feature Catalog",
    path: "/sales/feature-catalog",
    oldMarker: "cs-settle-feature-catalog-capability-grid",
    folder: "sales",
    stem: "FeatureCatalog",
    hadFixture: true,
    redirectTo: "/sales/connectivity-plans",
  },
];

/** Settle marker of the registry entry at `path` (the redirect target's own body). */
function markerFor(path: string): string {
  const entry = SCREEN_REGISTRY.find((e) => e.path === path);
  if (!entry) throw new Error(`redirect target ${path} is not a registry path`);
  return entry.settleMarker;
}

afterEach(cleanup);

// ---------------------------------------------------------------------------
// Registry, nav, page config, files
// ---------------------------------------------------------------------------

describe("dropped screens are gone from the registry, nav, page config and disk", () => {
  it("anti-vacuity: the drop table names five screens and the registry is non-empty", () => {
    expect(DROPPED).toHaveLength(5);
    expect(SCREEN_REGISTRY.length).toBeGreaterThan(0);
  });

  it.each(DROPPED)("$id has no registry entry (by id or path)", ({ id, path }) => {
    expect(SCREEN_REGISTRY.find((e) => e.id === id), `registry still has id=${id}`).toBeUndefined();
    expect(getAllPaths(), `registry still has path ${path}`).not.toContain(path);
  });

  it.each(DROPPED)("$id is in no nav section", ({ path, label }) => {
    const entries = getNavSections().flatMap((s) => s.entries);
    expect(entries.map((e) => e.path)).not.toContain(path);
    expect(entries.map((e) => e.label)).not.toContain(label);
  });

  it("the rendered side nav links to none of the dropped paths or labels", () => {
    render(
      <MemoryRouter initialEntries={["/"]}>
        <AppShell>
          <div />
        </AppShell>
      </MemoryRouter>,
    );
    const nav = screen.getByTestId("side-navigation");
    const anchors = Array.from(nav.querySelectorAll<HTMLAnchorElement>("a[href]"));
    // Positive control: the nav did render screen links.
    expect(anchors.length).toBeGreaterThan(10);
    const hrefs = anchors.map((a) => a.getAttribute("href"));
    const texts = anchors.map((a) => a.textContent?.trim());
    for (const d of DROPPED) {
      expect(hrefs, `side nav still links ${d.path}`).not.toContain(d.path);
      expect(texts, `side nav still shows "${d.label}"`).not.toContain(d.label);
    }
  });

  it.each(DROPPED)("$id has no page config of its own", ({ path }) => {
    // A path with its own ROUTE_MAP entry carries a self-referential crumb; the fallback
    // carries only the root crumb (same detection as pageConfig.test.ts).
    const cfg = getPageConfig(path);
    expect(cfg.breadcrumbs.find((c) => c.href === path)).toBeUndefined();
  });

  it("no page config breadcrumb points at a dropped path, and every crumb is a registry path", () => {
    const registryPaths = new Set(getAllPaths());
    const bad: string[] = [];
    for (const p of getAllPaths()) {
      for (const crumb of getPageConfig(p).breadcrumbs) {
        const href = crumb.href ?? "";
        if (DROPPED.some((d) => d.path === href) || !registryPaths.has(href)) {
          bad.push(`${p}: "${crumb.text}" → ${href}`);
        }
      }
    }
    expect(bad, `breadcrumbs pointing outside the registry:\n${bad.join("\n")}`).toHaveLength(0);
  });

  it("each section crumb links to a screen in that crumb's own section", () => {
    // Repointing a section crumb is only right if it stays in its section: the Software
    // crumb on its old target would have redirected into Population Diagnostics.
    const sections = getNavSections();
    const bad: string[] = [];
    let checked = 0;
    for (const entry of SCREEN_REGISTRY.filter((e) => e.path !== "/")) {
      const section = sections.find((s) => s.section === entry.section)!;
      const crumb = getPageConfig(entry.path).breadcrumbs.find((c) => c.text === section.label);
      if (!crumb) continue; // a section whose label is not used as a crumb text
      checked++;
      if (!section.entries.some((e) => e.path === crumb.href)) {
        bad.push(`${entry.path}: "${crumb.text}" → ${crumb.href} (not a ${section.label} screen)`);
      }
    }
    // Anti-vacuity: most registry paths carry their section crumb.
    expect(checked).toBeGreaterThan(20);
    expect(bad, bad.join("\n")).toHaveLength(0);
  });

  it.each(DROPPED)("$id: view and fixture files are deleted", (d) => {
    for (const rel of filesOf(d)) {
      expect(existsSync(resolve(SRC, rel)), `${rel} still exists`).toBe(false);
    }
  });

  it("App.tsx no longer imports any dropped view", () => {
    const app = readFileSync(resolve(SRC, "App.tsx"), "utf8");
    for (const d of DROPPED) {
      expect(app, `App.tsx still references ${viewName(d)}`).not.toContain(viewName(d));
    }
  });

  it("positive control: the assembled names match real module names", () => {
    // A typo in a stem would make the two checks above pass vacuously.
    const app = readFileSync(resolve(SRC, "App.tsx"), "utf8");
    expect(app).toContain(viewName({ ...DROPPED[0], stem: "FleetHealth" }));
    expect(
      existsSync(resolve(SRC, filesOf({ ...DROPPED[0], folder: "sales", stem: "ConnectivityPlans", hadFixture: true })[1])),
    ).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// Old URLs redirect, query string kept
// ---------------------------------------------------------------------------

describe("old URLs redirect to the nearest live screen, query string kept", () => {
  const LocationProbe: React.FC = () => {
    const { pathname, search } = useLocation();
    return <div data-testid="landed">{`${pathname}${search}`}</div>;
  };

  // Under machine load the lazy chunk plus RequireAuth can take seconds; the test budget
  // must exceed the three waits below, or a red run reports a timeout instead of the
  // assertion that failed.
  const WAIT_MS = 8000;
  const TEST_MS = 30000;

  it.each(DROPPED)("$path → $redirectTo", async ({ path, redirectTo, oldMarker }) => {
    render(
      <MemoryRouter initialEntries={[`${path}?probe=1&session=x:y&tab=detail`]}>
        <AppRoutes />
        <LocationProbe />
      </MemoryRouter>,
    );

    await waitFor(
      () => {
        expect(screen.getByTestId("landed").textContent).toBe(
          `${redirectTo}?probe=1&tab=detail`,
        );
      },
      { timeout: WAIT_MS },
    );

    const main = await screen.findByTestId("app-main-content", {}, { timeout: WAIT_MS });
    const targetMarker = markerFor(redirectTo);
    await waitFor(
      () => {
        expect(main.textContent, `target screen ${redirectTo} did not render`).toContain(
          targetMarker,
        );
      },
      { timeout: WAIT_MS },
    );
    expect(document.body.textContent).not.toContain(oldMarker);
  }, TEST_MS);

  it("positive control: the probe reports the old path when nothing redirects it", () => {
    // Without a redirect route the probe stays on the requested URL, so the assertion
    // above can tell "redirected" from "stayed".
    render(
      <MemoryRouter initialEntries={["/software/signals?probe=1"]}>
        <Routes>
          <Route path="*" element={<div />} />
        </Routes>
        <LocationProbe />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("landed").textContent).toBe("/software/signals?probe=1");
  });
});
