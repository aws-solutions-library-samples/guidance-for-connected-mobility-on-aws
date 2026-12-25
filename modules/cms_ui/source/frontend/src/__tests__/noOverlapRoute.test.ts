// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Behavioural unit tests for isNoOverlapRoute(). These tests import the function
// directly, so they are decoupled from App.tsx's heavy dependency graph and from
// the literal format of NO_OVERLAP_ROUTES. They catch:
//
//   M5  — /system-monitoring removed from NO_OVERLAP_ROUTES: its behaviour test fails.
//   M7  — predicate changed from `startsWith` to `===`: /system-monitoring/detail
//          now returns false when it should return true.
//   M17 — the fleet detail route put back in NO_OVERLAP_ROUTES (T8.1's first fix): the
//          fleet detail page starts with its one Container and must overlap the band
//          like every other screen (user, 2026-10-28), so its test fails.

import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { isNoOverlapRoute } from "../utils/noOverlapRoute";

const _srcDir = dirname(fileURLToPath(import.meta.url));
const _appSrc = readFileSync(resolve(_srcDir, "../App.tsx"), "utf8");

// ── Direct cases ─────────────────────────────────────────────────────────────

describe("isNoOverlapRoute — named cases", () => {
  it("/system-monitoring → true", () => {
    expect(isNoOverlapRoute("/system-monitoring")).toBe(true);
  });

  it("/system-monitoring/detail (subpath of system-monitoring) → true", () => {
    // startsWith matches any subpath, not just the exact route.
    expect(isNoOverlapRoute("/system-monitoring/detail")).toBe(true);
  });

  it("/fleets/management/x (fleet detail, starts with its one Container) → false", () => {
    expect(isNoOverlapRoute("/fleets/management/x")).toBe(false);
  });

  it("/fleets/management (list page) → false", () => {
    expect(isNoOverlapRoute("/fleets/management")).toBe(false);
  });
});

// ── The FleetDetailsWrapper route overlaps the band ──────────────────────────

describe("isNoOverlapRoute — the FleetDetailsWrapper route overlaps the band", () => {
  it("the Route rendering FleetDetailsWrapper in App.tsx returns false for a real fleet id", () => {
    // Find the path of the Route whose element is <FleetDetailsWrapper /> and assert that,
    // with a fleet id filled in, it is NOT a no-overlap route: the page roots in one
    // Container (fleet-detail-chrome.test.tsx), which overlaps the band.
    const appCode = _appSrc
      .replace(/\/\*[\s\S]*?\*\//g, "")
      .replace(/^\s*\/\/.*$/gm, "");
    const routeMatch = appCode.match(
      /path=(?:"([^"]+)"|'([^']+)'|\{[^}]*\})[^<]*element=\{<FleetDetailsWrapper/s,
    );
    expect(routeMatch, "App.tsx must have a Route whose element is <FleetDetailsWrapper />").not.toBeNull();
    const rawPath = routeMatch![1] ?? routeMatch![2];
    expect(rawPath, "FleetDetailsWrapper route must use a quoted path (not a constant)").toBeDefined();
    const resolvedPath = rawPath.replace(/:[\w]+/g, "fleet-1");
    expect(
      isNoOverlapRoute(resolvedPath),
      `isNoOverlapRoute("${resolvedPath}") must be false — the fleet detail page starts with a Container`,
    ).toBe(false);
  });
});

// ── All other Route paths from App.tsx → false ───────────────────────────────

describe("isNoOverlapRoute — every other App.tsx Route path returns false", () => {
  // Parse literal Route paths from App.tsx source and assert each returns false.
  // Parameterised segments (:xxx) are replaced with "x".
  // This ensures a newly added route that accidentally starts with a no-overlap
  // prefix is caught here before it silently gets the wrong ContentLayout treatment.

  const appCode = _appSrc
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^\s*\/\/.*$/gm, "");

  // Extract all path="..." and path='...' literal Route props
  const literalPaths: string[] = [];
  for (const m of appCode.matchAll(/\bpath=(?:"([^"]+)"|'([^']+)')/g)) {
    const p = m[1] ?? m[2];
    if (p && p !== "*") literalPaths.push(p);
  }

  // The paths that ARE supposed to return true — skip them in the "all others false" sweep.
  const trueRoutes = new Set(["/system-monitoring"]);

  // Build testable paths: replace :param with x
  const resolveParams = (p: string) => p.replace(/:[\w]+/g, "x");

  const othersToCheck = literalPaths
    .map(resolveParams)
    .filter((p) => !Array.from(trueRoutes).some((r) => p.startsWith(r)));

  // Anti-vacuity: we must find at least 10 other routes
  it("anti-vacuity: at least 10 other Route paths were found in App.tsx", () => {
    expect(othersToCheck.length, "must find other Route paths to test").toBeGreaterThanOrEqual(10);
  });

  it.each(othersToCheck.map((p) => [p] as [string]))(
    "%s → false",
    (path) => {
      expect(isNoOverlapRoute(path)).toBe(false);
    },
  );
});
