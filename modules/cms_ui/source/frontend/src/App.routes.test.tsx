// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * App.routes.test.tsx — static Navigate/Route consistency lint.
 *
 * Regression guard authored under spec `2026-09-14-cms-fleet-lifecycle-view`
 * T1.7 in response to `issues/2026-09-10-fleet-intelligence-lifecycle-redirect-target-has-no-route/`:
 * `<Navigate to="/fleet-intelligence/lifecycle" replace />` at App.tsx:1361
 * had no matching `<Route path=... />`. Every fresh visit to `/` hit a 404.
 *
 * ## Scope
 *
 * Reads `App.tsx` as a string. For every `<Navigate to="X" replace />` or
 * `<Navigate to={UI_ROUTES.KEY} replace />` occurrence, asserts that a
 * matching `<Route path=... />` exists — either
 * as a literal `<Route path="X" ...>` or as `<Route path={UI_ROUTES.KEY} ...>`
 * where `UI_ROUTES.KEY === X` (resolved via static import of
 * `./utils/constants`).
 *
 * ## Known scope limits (documented, not asserted)
 *
 * - Extracts literal-string and `UI_ROUTES.KEY` `<Navigate to=...>` forms
 *   (the UI_ROUTES form added under spec 2026-10-01-fi-overview-dashboard,
 *   when the root redirect moved to `UI_ROUTES.FI_OVERVIEW`). Other
 *   expression forms (e.g. `<Navigate to={someVar}>`) are NOT asserted — they are
 *   known false-negatives.
 * - Extracts literal-string OR `UI_ROUTES.SOMETHING` `<Route path=...>`.
 *   Other computed forms (`path={base + '/x'}`) are known false-negatives.
 * - Ignores `<Link to=...>`, `history.push()`, `navigate()`, and other
 *   navigation primitives. Extending to those is a separate lint scope,
 *   filed as a follow-on.
 * - Only one file is scanned (`App.tsx`). Nested route configs in other
 *   files would need explicit inclusion here.
 *
 * The lint over-collects on Navigate (all literal Navigates asserted) and
 * under-collects on Route (variable-expression paths not evaluated). That
 * bias is intentional: false negatives are acceptable; the failure mode
 * we're guarding against (Navigate → nowhere) is only surfaced by
 * over-collecting on the Navigate side.
 */

import { existsSync, readdirSync, readFileSync, statSync } from "fs";
import { resolve } from "path";
import { describe, it, expect } from "vitest";
import { UI_ROUTES } from "./utils/constants";
import { SCREEN_ROUTES } from "./components/fleet-intelligence/overview/overviewTypes";
import { LANDING_ROUTES, landingRouteFor, type NavRole } from "./utils/landingRoute";

const APP_TSX_PATH = resolve(__dirname, "./App.tsx");

/** Extract every Navigate target from App.tsx source: literal strings, and
 *  `UI_ROUTES.KEY` references resolved to their values. A key that does not
 *  resolve is returned as `UI_ROUTES.KEY` so it reports as an orphan. */
function extractNavigateTargets(source: string): string[] {
  const targets: string[] = [];
  let m: RegExpExecArray | null;
  // Form 1: <Navigate to="/path" ... />
  const literalRe = /<Navigate\s+to="([^"]+)"/g;
  while ((m = literalRe.exec(source)) !== null) {
    targets.push(m[1]);
  }
  // Form 2: <Navigate to={UI_ROUTES.KEY} ... />
  const routesRe = /<Navigate\s+to=\{UI_ROUTES\.([A-Z_][A-Z0-9_]*)\}/g;
  while ((m = routesRe.exec(source)) !== null) {
    const resolved = (UI_ROUTES as Record<string, unknown>)[m[1]];
    targets.push(typeof resolved === "string" ? resolved : `UI_ROUTES.${m[1]}`);
  }
  // Form 3: <RootRedirect /> navigates to one of LANDING_ROUTES, depending on the user's role.
  if (/<RootRedirect\s*\/>/.test(source)) targets.push(...LANDING_ROUTES);
  return targets;
}

/**
 * Extract every Route path from App.tsx source, resolving UI_ROUTES.KEY
 * references to their literal values.
 */
function extractRoutePaths(source: string): Set<string> {
  const paths = new Set<string>();

  // Form 1: <Route path="/literal" ...>
  const literalRe = /<Route\s+path="([^"]+)"/g;
  let m: RegExpExecArray | null;
  while ((m = literalRe.exec(source)) !== null) {
    paths.add(m[1]);
  }

  // Form 2: <Route path={UI_ROUTES.KEY} ...>
  const routesRe = /<Route\s+path=\{UI_ROUTES\.([A-Z_][A-Z0-9_]*)\}/g;
  while ((m = routesRe.exec(source)) !== null) {
    const key = m[1] as keyof typeof UI_ROUTES;
    const resolved = UI_ROUTES[key];
    if (typeof resolved === "string") {
      paths.add(resolved);
    }
  }

  return paths;
}

describe("App.tsx Navigate/Route consistency", () => {
  it("extraction functions find non-zero matches", () => {
    // Sanity check: if the regexes silently match nothing, every assertion
    // below passes vacuously. Pin non-emptiness so a broken regex is loud.
    const source = readFileSync(APP_TSX_PATH, "utf8");
    const navigates = extractNavigateTargets(source);
    const routes = extractRoutePaths(source);
    expect(navigates.length).toBeGreaterThan(0);
    expect(routes.size).toBeGreaterThan(5);
  });

  it("every_Navigate_to_has_matching_Route_path", () => {
    const source = readFileSync(APP_TSX_PATH, "utf8");
    const navigates = extractNavigateTargets(source);
    const routes = extractRoutePaths(source);

    const orphans = navigates.filter((target) => !routes.has(target));

    // Descriptive message names the missing target so debugging is one
    // read of the failure message, not a re-derivation of what the lint
    // is checking.
    expect(orphans, `Navigate targets with no matching Route path in App.tsx: ${JSON.stringify(orphans)}. Fix: add a <Route path="..." element={...} /> for each, OR change the <Navigate to="..."> to point at an existing route.`).toEqual([]);
  });

  it("mutation gate — injecting a fake orphan Navigate makes the lint fail", () => {
    // Verify the lint asserts the property, not just the current state.
    // A future refactor that silently narrows the extractor would let real
    // defects through; this test catches the extractor's mutation surface.
    const source = readFileSync(APP_TSX_PATH, "utf8");
    const mutated = source + '\n<Navigate to="/does-not-exist-anywhere" replace />';
    const navigates = extractNavigateTargets(mutated);
    const routes = extractRoutePaths(mutated);
    const orphans = navigates.filter((target) => !routes.has(target));
    expect(orphans).toContain("/does-not-exist-anywhere");
  });

  it("mutation gate — an orphan UI_ROUTES Navigate also fails the lint", () => {
    const source = readFileSync(APP_TSX_PATH, "utf8");
    const mutated = source + "\n<Navigate to={UI_ROUTES.NOT_A_REAL_ROUTE_KEY} replace />";
    const orphans = extractNavigateTargets(mutated).filter(
      (target) => !extractRoutePaths(mutated).has(target),
    );
    expect(orphans).toContain("UI_ROUTES.NOT_A_REAL_ROUTE_KEY");
  });

  it("root goes through RootRedirect; the overview is in the nav with a page title; Lifecycle keeps its route and link", () => {
    // Spec 2026-10-01-fi-overview-dashboard Phase 2: the overview became the landing page with the
    // deploy that wired its Cost and Lifecycle tiles, and gained its nav entry in the same change.
    // Follow-on P6.2: `/` goes through RootRedirect, which sends narrowed roles to their own first
    // nav item (utils/landingRoute.ts; per-role tests in utils/__tests__/landingRoute.test.tsx).
    const source = readFileSync(APP_TSX_PATH, "utf8");
    expect(source).toMatch(/<Route\s+path=\{UI_ROUTES\.ROOT\}\s+element=\{<RootRedirect\s*\/>\}\s*\/>/);
    expect(source).not.toMatch(/<Navigate\s+to="\/fleet-intelligence\/lifecycle"/);
    expect(source).toMatch(
      /<Route\s+path=\{UI_ROUTES\.FI_OVERVIEW\}\s+element=\{<FleetIntelligenceOverview\s*\/>\}\s*\/>/,
    );
    expect(UI_ROUTES.FI_OVERVIEW).toBe("/fleet-intelligence/overview");
    // Exactly one nav link to the overview, by constant, under the same predicate that decides
    // whether the main nav shows the Fleet Intelligence sections.
    expect(source.match(/\{ type: 'link' as const,[^}]*href:\s*UI_ROUTES\.FI_OVERVIEW/g) ?? []).toHaveLength(1);
    expect(source).not.toMatch(/href:\s*['"]\/fleet-intelligence\/overview['"]/);
    expect(source).toMatch(
      /\.\.\.\(showsFleetIntelligence\(role\) \? \[\s*\{ type: 'link' as const, text: 'Overview', href: UI_ROUTES\.FI_OVERVIEW \},\s*\] : \[\]\),/,
    );
    // The page header has its own title rather than the shell default.
    expect(source).toMatch(/case UI_ROUTES\.FI_OVERVIEW:\s*return \{\s*title: 'Fleet Intelligence',/);
    // Every full screen the overview links to still has a route.
    const routes = extractRoutePaths(source);
    for (const [name, href] of Object.entries(SCREEN_ROUTES)) expect(routes.has(href), `${name} ${href}`).toBe(true);
    // Every landing route has a route.
    for (const href of LANDING_ROUTES) expect(routes.has(href), href).toBe(true);
    // Lifecycle keeps its own route (tile 6) and its nav link.
    expect(source).toMatch(/<Route\s+path="\/fleet-intelligence\/lifecycle"\s+element=\{<LifecycleView\s*\/>\}/);
    expect(source).toMatch(/\{ type: 'link' as const, text: 'Lifecycle', href: '\/fleet-intelligence\/lifecycle' \}/);
  });

  it("each narrowed nav's first link is where `/` sends that role", () => {
    const source = readFileSync(APP_TSX_PATH, "utf8");
    const resolve = (raw: string) => {
      const m = /^UI_ROUTES\.([A-Z_][A-Z0-9_]*)$/.exec(raw);
      return m ? (UI_ROUTES as Record<string, string>)[m[1]] : raw.replace(/^['"`]|['"`]$/g, "");
    };
    const HREF = /href:\s*(UI_ROUTES\.[A-Z_][A-Z0-9_]*|'[^']*'|"[^"]*"|`[^`]*`)/g;
    /** The first `href:` after `marker` (which must appear exactly once). */
    const firstHrefAfter = (marker: string) => {
      expect(source.split(marker).length - 1, marker).toBe(1);
      HREF.lastIndex = source.indexOf(marker) + marker.length;
      const m = HREF.exec(source);
      return m ? resolve(m[1]) : undefined;
    };
    const base: NavRole = { isAdmin: false, isOperator: false, isEngineer: false, isDispatcher: false, isConnectAgent: false, canWrite: false };
    // The branch order in App.tsx: dispatcher nav, then engineer nav, then the main nav.
    const dispatcherAt = source.indexOf("usesDispatcherNav(role)\n");
    const engineerAt = source.indexOf("usesEngineerNav(role)\n");
    expect(dispatcherAt).toBeGreaterThan(0);
    expect(engineerAt).toBeGreaterThan(dispatcherAt);
    expect(firstHrefAfter("usesDispatcherNav(role)\n")).toBe(landingRouteFor({ ...base, isDispatcher: true }));
    expect(firstHrefAfter("usesEngineerNav(role)\n")).toBe(landingRouteFor({ ...base, isEngineer: true, canWrite: true }));
    // Main nav: Overview first (for those who see it), then the first item a read-only connect agent sees.
    const overviewGate = /\.\.\.\(showsFleetIntelligence\(role\) \? \[\s*\{ type: 'link' as const, text: 'Overview'/g;
    const gates = [...source.matchAll(overviewGate)];
    expect(gates).toHaveLength(1);
    const overviewAt = gates[0].index!;
    expect(overviewAt).toBeGreaterThan(engineerAt);
    HREF.lastIndex = overviewAt;
    expect(resolve(HREF.exec(source)![1])).toBe(landingRouteFor({ ...base, isOperator: true, canWrite: true }));
    const afterOverview = source.indexOf("] : []),", overviewAt);
    HREF.lastIndex = afterOverview;
    const firstAfter = HREF.exec(source)!;
    expect(resolve(firstAfter[1])).toBe(landingRouteFor({ ...base, isConnectAgent: true }));
    // ...and nothing between the Overview gate and that link can hide it from a read-only connect agent.
    const between = source.slice(afterOverview + "] : []),".length, firstAfter.index);
    expect(between, between).not.toMatch(/\.\.\.\(|\?\s*\[|&&/);
    // One predicate gates every operator item of the main nav: no inline copy is left to drift.
    expect(source).not.toMatch(/!isConnectAgent\s*\|\|\s*isAdmin\s*\|\|\s*canWrite/);
    expect(source.match(/\.\.\.\(showsFleetIntelligence\(role\) \? \[/g) ?? []).toHaveLength(4);
  });
});


describe("Task 7.5 retirements — engineer routes gone; engineer nav valid", () => {
  /**
   * The engineer-persona screens were retired in task 7.5 (spec
   * 2026-10-05-fi-fleet-health-stage-d § D17). Their routes no longer exist
   * in App.tsx, so a visit to any of these paths must render the catch-all
   * <NotFound /> (path="*"), not the screen they once led to.
   *
   * The assertion here is the complement: none of these paths appears as a
   * registered <Route path=...> in App.tsx, so React Router falls through to
   * path="*" for each.
   */
  it("engineer screen paths are NOT registered as routes — they fall through to NotFound", () => {
    const source = readFileSync(APP_TSX_PATH, "utf8");
    const routes = extractRoutePaths(source);
    expect(routes.size, "route extraction found nothing; the check would pass vacuously").toBeGreaterThan(20);

    // Any route under the retired prefixes, not just the four paths that existed: a route like
    // /engineering/investigate/:caseId or a new /engineering/insights must fail too.
    const retiredPrefixes = ["/engineering", "/digital-thread"];
    const stillPresent = [...routes].filter((p) =>
      retiredPrefixes.some((pre) => p === pre || p.startsWith(`${pre}/`)));
    expect(
      stillPresent,
      `Retired engineer route(s) still registered in App.tsx: ${JSON.stringify(stillPresent)}. Remove the corresponding <Route path="..." /> elements.`,
    ).toEqual([]);

    // Nothing imports the retired screens, and their folders are gone.
    expect(source).not.toMatch(/from\s+["']\.\/components\/(engineering|digital-thread)\//);
    for (const dir of ["components/engineering", "components/digital-thread"]) {
      expect(existsSync(resolve(__dirname, dir)), `${dir} should be deleted`).toBe(false);
    }
  });

  /**
   * The usesEngineerNav branch (and landingRoute.ts) are intentionally kept:
   * engineer@example.com is a CS product engineer whose landing is
   * /fleets/management and whose nav shows Fleets, Vehicles, Vehicle Map,
   * Drivers, Settings. Every one of those links must have a matching Route.
   *
   * This guards against the class of defect in
   * issues/2026-09-10-fleet-intelligence-lifecycle-redirect-target-has-no-route/
   * applied to the engineer nav: a nav link that has no Route silently
   * 404-pages the engineer on first click.
   */
  it("every link in the engineer nav has a registered Route", () => {
    const source = readFileSync(APP_TSX_PATH, "utf8");
    const routes = extractRoutePaths(source);

    // Read the links from the usesEngineerNav branch itself, so a link added there without a
    // Route fails here (a fixed list would not see it).
    const branch = source.match(/usesEngineerNav\(role\)\s*\?\s*\[([\s\S]*?)\n\s*\]\s*\n\s*:\s*\[/);
    expect(branch, "usesEngineerNav branch not found in App.tsx").not.toBeNull();
    const hrefs = [...branch![1].matchAll(/href:\s*(UI_ROUTES\.(\w+)|'([^']*)'|"([^"]*)"|`\$\{UI_ROUTES\.(\w+)\}([^`]*)`)/g)]
      .map((m) => {
        const key = m[2] ?? m[5];
        const base = key ? (UI_ROUTES as Record<string, string>)[key] : (m[3] ?? m[4]);
        expect(base, `unknown UI_ROUTES key ${key}`).toBeTypeOf("string");
        return `${base}${m[6] ?? ""}`.split("?")[0];
      });
    // Fleets, Vehicles, Vehicle Map, Drivers, Settings.
    expect(hrefs.length, `engineer nav links found: ${JSON.stringify(hrefs)}`).toBeGreaterThanOrEqual(5);
    expect(hrefs).toContain(UI_ROUTES.FLEET_MANAGEMENT);

    const missing = hrefs.filter((href) => !routes.has(href));
    expect(
      missing,
      `Engineer nav link(s) have no matching <Route> in App.tsx: ${JSON.stringify(missing)}. Add a Route for each, or remove the nav entry.`,
    ).toEqual([]);
  });

  it("nothing in src imports a retired engineer folder (a dangling import breaks the build)", () => {
    const retired = /(^|\/)(mock-data-provider\/engineering|components\/engineering|components\/digital-thread)(\/|$)/;
    const offenders: string[] = [];
    let scanned = 0;
    const walk = (dir: string) => {
      for (const name of readdirSync(dir)) {
        if (name === "node_modules") continue;
        const full = resolve(dir, name);
        if (statSync(full).isDirectory()) { walk(full); continue; }
        if (!/\.(ts|tsx)$/.test(name)) continue;
        scanned += 1;
        const text = readFileSync(full, "utf8");
        for (const m of text.matchAll(/(?:from\s+|import\s*\(\s*|vi\.mock\(\s*)["']([^"']+)["']/g)) {
          if (retired.test(m[1])) offenders.push(`${full.slice(__dirname.length + 1)}: ${m[1]}`);
        }
      }
    };
    walk(__dirname);
    expect(scanned, "source walk found too few files; the check would pass vacuously").toBeGreaterThan(200);
    expect(offenders).toEqual([]);
  });

  it("every link to the Service page is labelled 'Service' (spec D17: the nav label stays)", () => {
    const source = readFileSync(APP_TSX_PATH, "utf8");
    // Count every href that points at ALERTS_MAINTENANCE (any quote style, any context).
    const hrefCount = (source.match(/href:\s*UI_ROUTES\.ALERTS_MAINTENANCE\b/g) ?? []).length;
    // Extract the text of every object whose text key is adjacent (before or after)
    // the ALERTS_MAINTENANCE href — both single and double quotes.
    const labels = [...source.matchAll(/text:\s*['"]([^'"]+)['"]\s*,\s*href:\s*UI_ROUTES\.ALERTS_MAINTENANCE\b/g)].map((m) => m[1]);
    expect(labels.length, `found ${labels.length} labelled ALERTS_MAINTENANCE links but ${hrefCount} total hrefs`).toBe(hrefCount);
    expect(labels.filter((l) => l !== "Service")).toEqual([]);
  });

  /**
   * A pure product engineer (isEngineer, not also admin/operator) still lands
   * on /fleets/management. This is tested more thoroughly in
   * utils/__tests__/landingRoute.test.tsx; this assertion pins the constant so
   * that a rename of FLEET_MANAGEMENT would fail here, not silently.
   */
  it("a pure product engineer lands on FLEET_MANAGEMENT", () => {
    // landingRouteFor is the authoritative function — landingRoute.test.tsx
    // tests it end-to-end with RootRedirect. This test is a cheap static pin.
    expect(landingRouteFor({ isAdmin: false, isOperator: false, isEngineer: true, isDispatcher: false, isConnectAgent: false, canWrite: true })).toBe(
      UI_ROUTES.FLEET_MANAGEMENT,
    );
  });
});

// ─── S4: ACTIVITY_ROUTE page config ──────────────────────────────────────────
// S4: No test exercises the App.tsx route or getPageConfig case for the activity
// page. This describe pins both the route existence and the page config description.
// W4 context: the full sentence must live in getPageConfig (App.tsx), NOT in the
// table's own header description. This test is the regression guard for that.

describe("S4 — ACTIVITY_ROUTE: route and getPageConfig", () => {
  it("ACTIVITY_ROUTE has a registered Route in App.tsx (path={ACTIVITY_ROUTE} element={<AgentActivityPage />})", () => {
    const source = readFileSync(APP_TSX_PATH, "utf8");
    // extractRoutePaths only handles literals and UI_ROUTES.KEY patterns; ACTIVITY_ROUTE
    // is a separate named import, so we check the raw source.
    expect(source).toMatch(/path=\{ACTIVITY_ROUTE\}/);
    expect(source).toMatch(/element=\{<AgentActivityPage/);
  });

  it("getPageConfig for ACTIVITY_ROUTE has title 'Agent activity' and the full description sentence", () => {
    const source = readFileSync(APP_TSX_PATH, "utf8");
    // The full sentence must be in App.tsx's getPageConfig, NOT in the table header description.
    // (W4 fix moved it here from AgentActivityPage.tsx's headerDescription.)
    expect(source).toMatch(/title: 'Agent activity'/);
    expect(source).toMatch(/What each Fleet Intelligence agent detected, recommended and did, newest first\./);
  });
});
