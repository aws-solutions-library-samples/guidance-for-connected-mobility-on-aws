// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Page headers from App.tsx's getPageConfig switch (spec 2026-10-01-fi-overview-dashboard, follow-on
// "FI page headers", user 2026-10-02):
// - every Fleet Intelligence route has its own title, not the shell default;
// - Lifecycle has its own title, subheading and breadcrumb;
// - FI headers carry no false counts, no claim of an agentic pipeline on Costs, and no button
//   without a handler (PageHeader renders onClick={button.onClick}, so one without does nothing);
// - every other route either has a title or is on the known list of routes that keep the default.
// getPageConfig is inline in App.tsx, so this reads the source, like App.routes.test.tsx.

import { readFileSync } from "fs";
import { resolve } from "path";
import { describe, expect, it } from "vitest";
import { UI_ROUTES } from "./utils/constants";
import { SCREEN_ROUTES } from "./components/fleet-intelligence/overview/overviewTypes";
import { fallbackPageTitle, UNTITLED_ROUTE_PATTERNS } from "./utils/routeTitles";

const SOURCE = readFileSync(resolve(__dirname, "./App.tsx"), "utf8");
const DEFAULT_TITLE = "Connected Mobility Intelligence";
const ROUTE_VALUES = UI_ROUTES as Record<string, string>;

const BODY = (() => {
  const start = SOURCE.indexOf("const getPageConfig = (pathname: string)");
  const end = SOURCE.indexOf("// ── Route context for VehicleAwareContentHeader", start);
  if (start < 0 || end < 0) throw new Error("getPageConfig not found in App.tsx");
  return SOURCE.slice(start, end);
})();

/** Every `case` label in getPageConfig with where it starts, resolved to its path. */
const CASES = [...BODY.matchAll(/case (?:'([^']+)'|UI_ROUTES\.([A-Z_][A-Z0-9_]*)):/g)].map((m) => ({
  path: m[1] ?? ROUTE_VALUES[m[2]],
  at: m.index!,
}));

interface Header {
  title: string;
  description: string;
  breadcrumbs: string;
  buttons: string;
}

/**
 * The header the switch returns for a path: from the first `return {` after its case (stacked
 * cases share one) to the next case or `default:` after that.
 */
function headerFor(path: string): Header | undefined {
  const c = CASES.find((x) => x.path === path);
  if (!c) return undefined;
  const ret = BODY.indexOf("return {", c.at);
  const next = [...CASES.filter((x) => x.at > ret).map((x) => x.at), BODY.indexOf("default:", ret)].filter((n) => n > 0);
  const block = BODY.slice(ret, Math.min(...next));
  const str = (key: string) => {
    const m = new RegExp(`${key}:\\s*(?:'((?:[^'\\\\]|\\\\.)*)'|"((?:[^"\\\\]|\\\\.)*)"|\`([^\`]*)\`)`).exec(block);
    return m ? (m[1] ?? m[2] ?? m[3]).replace(/\\'/g, "'") : "";
  };
  const list = (key: string) => {
    const i = block.indexOf(`${key}: [`);
    if (i < 0) return "";
    let depth = 0;
    for (let j = i + key.length + 2; j < block.length; j++) {
      if (block[j] === "[") depth++;
      if (block[j] === "]" && --depth === 0) return block.slice(i + key.length + 3, j);
    }
    return "";
  };
  return { title: str("title"), description: str("description"), breadcrumbs: list("breadcrumbs"), buttons: list("buttons") };
}

/** Fleet Intelligence routes: the overview, every full screen it links to, and PM Compliance. */
const FI_ROUTES = [UI_ROUTES.FI_OVERVIEW, ...Object.values(SCREEN_ROUTES), UI_ROUTES.PM_COMPLIANCE];

describe("page headers", () => {
  it("finds the switch and its cases (guards against a parser that matches nothing)", () => {
    expect(CASES.length).toBeGreaterThan(20);
    expect(headerFor("/drivers")?.title).toBe("Driver Management");
  });

  it("gives each Fleet Intelligence route its own title", () => {
    expect(FI_ROUTES.length).toBe(8);
    const titles = FI_ROUTES.map((path) => {
      const h = headerFor(path);
      expect(h, `no getPageConfig case for ${path}`).toBeDefined();
      expect(h!.title, path).not.toBe("");
      expect(h!.title, path).not.toBe(DEFAULT_TITLE);
      return h!.title;
    });
    expect(new Set(titles).size, titles.join(", ")).toBe(titles.length);
  });

  it("gives Lifecycle its own title, subheading and breadcrumb", () => {
    const h = headerFor("/fleet-intelligence/lifecycle")!;
    expect(h.title).toBe("Lifecycle");
    expect(h.description).toBe("When to sell each vehicle: the month its rising maintenance cost overtakes its falling value.");
    const crumbs = [...h.breadcrumbs.matchAll(/text:\s*'([^']+)'(?:,\s*href:\s*([^\s}]+))?/g)].map((m) => [m[1], m[2] ?? null]);
    expect(crumbs).toEqual([
      ["Home", "'/'"],
      ["Fleet Intelligence", "UI_ROUTES.FI_OVERVIEW"],
      ["Lifecycle", null],
    ]);
  });

  it("puts no false or dead content in Fleet Intelligence headers", () => {
    for (const path of FI_ROUTES) {
      const h = headerFor(path)!;
      // No counts in a subtitle: they went stale (the cost queue said "4 pending" while empty).
      expect(h.description, path).not.toMatch(/\d/);
      expect(h.buttons, path).not.toMatch(/Export Report|Configure Auto-Approval|onClick:\s*\(\)\s*=>\s*\{\s*\}/);
      // Every button has a handler.
      const buttons = [...h.buttons.matchAll(/\{[^{}]*text:[^{}]*\}/g)].map((m) => m[0]);
      for (const b of buttons) expect(b, `${path}: ${b}`).toMatch(/onClick:/);
    }
    expect(headerFor("/fleet-costs")!.description).not.toMatch(/agentic/i);
    expect(headerFor("/fleet-costs/actions")!.description).not.toMatch(/agentic|pipeline|pending approval|auto-approved \|/i);
    // Rebalancing reads a daily snapshot; nothing forecasts demand or scores moves yet
    // (issue 2026-10-02-rebalancing-no-data-shown-as-findings).
    // The /fleet-rebalancing/actions page is now wired to the FI action-queue API.
    for (const path of ["/fleet-rebalancing", "/fleet-rebalancing/actions"]) {
      const d = headerFor(path)!.description;
      expect(d, path).not.toMatch(/real-time|forecast|agent-recommended|confidence|revenue impact/i);
      expect(d, path).not.toMatch(/\bapprov|carried out|executed|\btrack|waiting|pending/i);
    }
    // Cost recommendations is now wired to the FI action-queue API.
    const costQueue = headerFor("/fleet-costs/actions")!;
    expect(costQueue.title).not.toMatch(/agent/i);
    expect(costQueue.breadcrumbs).not.toMatch(/agent/i);
    expect(costQueue.description).not.toMatch(/\bapprov|auto-approv|waiting|pending|\btrack|agent/i);
    // Recalls & Coverage carries the FI recall/warranty queue (Recommendations tab). Stage D
    // moved vehicle-health items to the Service page, so the subtitle must not name them, and
    // must not claim open recalls (no tab lists them) or anything waiting on approval.
    const recalls = headerFor("/warranty")!.description;
    expect(recalls).toMatch(/recommendations on recall and warranty items/);
    expect(recalls).not.toMatch(/vehicle-health|open recalls|\bapprov|waiting|pending|agent/i);
    // The Service page (Stage D D17) names its four tabs and promises nothing live.
    const service = headerFor("/alerts/maintenance")!;
    expect(service.title).toBe("Service");
    expect(service.description).toMatch(/open faults/);
    expect(service.description).toMatch(/health findings/);
    expect(service.description).not.toMatch(/real-time|monitoring|predict/i);
  });

  it("gives Analytics & Reports, Driver Behavior and Geofence Events no dead buttons, no claims and no '#' crumb", () => {
    // Geofence Events was a stub (issue 2026-10-02-placeholder-pages-and-edit-fleet-load). Since spec
    // 2026-12-12-geofencing it lists real episodes, so its header must not say it has no data source
    // (prompt 291 look row E1); the other two are still stubs and must say so.
    expect(headerFor(UI_ROUTES.GEOFENCE_EVENTS)?.title).toBe("Geofence Events");
    expect(headerFor(UI_ROUTES.GEOFENCE_EVENTS)!.description).not.toMatch(/not connected|data source/i);
    for (const path of ["/analytics", UI_ROUTES.DRIVER_BEHAVIOR, UI_ROUTES.GEOFENCE_EVENTS]) {
      const h = headerFor(path)!;
      expect(h, path).toBeDefined();
      expect(h.buttons.trim(), path).toBe("");
      if (path !== UI_ROUTES.GEOFENCE_EVENTS) expect(h.description, path).toMatch(/not connected/i);
      expect(h.description, path).not.toMatch(/\banalyze|comprehensive|insights/i);
      expect(h.breadcrumbs, path).not.toMatch(/href:\s*'#'/);
    }
  });

  it("has no Telemetry Dashboard or Trip Analytics page, and no Refresh on the Signal & Event Catalog", () => {
    // Placeholders with made-up figures, removed: the real views are each vehicle's Overview and
    // Trips & Safety tabs, the Fleet Map and the Safety page.
    expect(SOURCE).not.toMatch(/TelemetryDashboard|TripAnalyticsView|TELEMETRY_DASHBOARD|TRIP_ANALYTICS|telemetry-dashboard|trip-analytics/);
    expect(ROUTE_VALUES).not.toHaveProperty("TELEMETRY_DASHBOARD");
    expect(ROUTE_VALUES).not.toHaveProperty("TRIP_ANALYTICS");
    expect(headerFor("/signal-catalog")!.buttons.trim()).toBe("");
  });

  it("gives every other real page a title; only listed routes keep the default", () => {
    // Routes that still show the shell default, and why each is not a real page today: none has a
    // nav entry or an in-app link (checked 2026-10-02). Adding a route here needs a reason.
    const KNOWN_DEFAULT = new Set([
      "*", // NotFound: the body says the page doesn't exist.
      "/vehicles/:vehicleId/costs", // VehicleCostTab: no link to it.
      "/vehicle-models", // legacy; the Signal & Event Catalog has a Vehicle Models tab.
      // Legacy IoT device-management pages, reachable only by URL.
      // Five list screens (topics, subscriptions, alarms, user-list, policy-list) removed
      // in spec 2026-10-26-fi-screens-fix-batch Group 6 — iot_api_function not behind API
      // Gateway; screens would throw after phase1.
      "/devices/overview", "/devices/connections",
      "/devices/retain-messages", "/devices/rules", "/devices/logs",
      "/iot-status-overview", "/iot-client-list",
      "/iot-retain-message-list", "/iot-rule-list",
      "/iot-log-trace",
    ]);
    const routes = [...SOURCE.matchAll(/<Route\s+path=(?:"([^"]+)"|\{UI_ROUTES\.([A-Z_][A-Z0-9_]*)\})/g)].map(
      (m) => m[1] ?? ROUTE_VALUES[m[2]] ?? `UI_ROUTES.${m[2]}`,
    );
    const prefixes = [...BODY.matchAll(/pathname\.startsWith\('([^']+)'\)/g)].map((m) => m[1]);
    const handled = (r: string) =>
      r === UI_ROUTES.ROOT ||
      CASES.some((c) => c.path === r) ||
      prefixes.some((p) => r.startsWith(p)) ||
      /^\/vehicles\/management\/|^\/drivers\//.test(r); // ReactivePageHeader
    const defaulted = [...new Set(routes.filter((r) => !handled(r)))];
    expect(defaulted.filter((r) => !KNOWN_DEFAULT.has(r)), "routes with the default title").toEqual([]);
    // The list stays honest: every listed route still exists and still has no title.
    for (const r of KNOWN_DEFAULT) expect(defaulted, r).toContain(r);
    // The real pages this follow-on titled.
    for (const r of [UI_ROUTES.AGENT_WORKSPACE, UI_ROUTES.FLEET_CREATE, UI_ROUTES.FLEET_EDIT]) {
      expect(headerFor(r)?.title, r).toMatch(/\S/);
    }
  });

  it('known routes that fall through to the default title do NOT show "Page not found" (M12 caught)', () => {
    // M12 reverts the final fallback `title: 'Page not found'` to `title: 'Connected Mobility Intelligence'`.
    // The fallback section must:
    // (1) contain "Page not found" exactly once;
    // (2) call fallbackPageTitle(pathname) before the "Page not found" return so that
    //     registered-but-untitled routes (e.g. /devices/overview) don't reach the 404 branch.
    const fallbackSection = BODY.slice(BODY.lastIndexOf('default:'));
    const notFoundOccurrences = (fallbackSection.match(/'Page not found'/g) ?? []).length;
    expect(notFoundOccurrences, '"Page not found" must appear exactly once in the getPageConfig fallback').toBe(1);
    const notFoundAt = fallbackSection.indexOf("'Page not found'");
    const guardAt = fallbackSection.indexOf('fallbackPageTitle(pathname)');
    expect(guardAt, 'fallbackPageTitle(pathname) must be called in the default branch').toBeGreaterThan(-1);
    expect(guardAt, 'fallbackPageTitle guard must precede "Page not found"').toBeLessThan(notFoundAt);
  });

  it("pins the Charging nav label and the energy mention in /fleet-costs description (D5 regression guard)", () => {
    // The nav entry for /charging must carry text 'Charging' (D5: Charging in the Cost nav group).
    // A rebase that renames this would silently break the nav without any type error.
    expect(SOURCE).toMatch(/\btext:\s*'Charging'[^}]*href:\s*'\/charging'/);
    // The /fleet-costs page header must mention energy (D5: Energy tab lives on this page).
    expect(headerFor("/fleet-costs")!.description).toMatch(/energy/i);
  });
});

describe('fallbackPageTitle — behaviour (W1; catches X2/X3/X13)', () => {
  it('every routed-but-untitled route in App.tsx gets the shell title, not "Page not found"', () => {
    // Derived from App.tsx's <Route> table, not from UNTITLED_ROUTE_PATTERNS, so
    // dropping a pattern from routeTitles.ts (X3) fails here instead of silently
    // dropping its own test case.
    const routes = [...SOURCE.matchAll(/<Route\s+path=(?:"([^"]+)"|\{UI_ROUTES\.([A-Z_][A-Z0-9_]*)\})/g)].map(
      (m) => m[1] ?? ROUTE_VALUES[m[2]] ?? `UI_ROUTES.${m[2]}`,
    );
    const prefixes = [...BODY.matchAll(/pathname\.startsWith\('([^']+)'\)/g)].map((m) => m[1]);
    const handled = (r: string) =>
      r === "*" ||
      r === UI_ROUTES.ROOT ||
      CASES.some((c) => c.path === r) ||
      prefixes.some((p) => r.startsWith(p)) ||
      /^\/vehicles\/management\/|^\/drivers\//.test(r);
    const untitled = [...new Set(routes.filter((r) => !handled(r)))];
    expect(untitled.length, "anti-vacuity: App.tsx has routed-but-untitled pages").toBeGreaterThan(10);
    for (const r of untitled) {
      const filled = r.replace(/:[A-Za-z]+/g, "any-id");
      expect(fallbackPageTitle(filled), `${r} (as ${filled})`).toBe('Connected Mobility Intelligence');
    }
    expect([...untitled].sort(), "UNTITLED_ROUTE_PATTERNS must list exactly the routed-but-untitled pages").toEqual(
      [...UNTITLED_ROUTE_PATTERNS].sort(),
    );
  });

  it('every pattern in UNTITLED_ROUTE_PATTERNS returns the shell title (params filled)', () => {
    for (const pattern of UNTITLED_ROUTE_PATTERNS) {
      const filled = pattern.replace(/:vehicleId/g, 'any-vehicle');
      const result = fallbackPageTitle(filled);
      expect(result, `pattern "${pattern}" filled as "${filled}"`).toBe('Connected Mobility Intelligence');
    }
  });

  it('fallbackPageTitle returns "Page not found" for an unknown path', () => {
    expect(fallbackPageTitle('/no-such-page')).toBe('Page not found');
  });

  it('fallbackPageTitle returns "Page not found" for /vehicles/no-such (over-broad prefix no longer matches)', () => {
    expect(fallbackPageTitle('/vehicles/no-such')).toBe('Page not found');
  });

  it('fallbackPageTitle returns "Page not found" for /devices/no-such (over-broad prefix no longer matches)', () => {
    expect(fallbackPageTitle('/devices/no-such')).toBe('Page not found');
  });

  it('fallbackPageTitle returns the shell title for /devices/overview (exact pattern still matches)', () => {
    expect(fallbackPageTitle('/devices/overview')).toBe('Connected Mobility Intelligence');
  });
});
