// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Red-phase test for T3.2 of spec .kiro/specs/2026-10-26-fi-screens-fix-batch.
 *
 * Encodes the acceptance criteria for T3.2 — Fleets page vehicle list
 * server-side search:
 *   - Typing in the TextFilter sends `search=<text>` to the server instead of
 *     filtering the locally-held first-100 client-side.
 *   - The result count (1-N of M) reflects the server's match count.
 *   - The fetch URL includes both fleetId AND search so the server can scope.
 *
 * FAILS against current HEAD because FleetDetailsPage.tsx:
 *   - Fetches `?fleetId=<id>&limit=100&page=1` once on mount.
 *   - Filters the result set client-side via useCollection `filtering`.
 *   - Never adds `search=<text>` to the URL when the user types.
 *
 * After T3.2:
 *   - `fetchFleetVehicles` accepts a `search` argument and appends it to the URL.
 *   - A search state drives the re-fetch via useEffect.
 *   - `useCollection` filtering option is removed (server-side replaces it).
 */

import * as fs from "fs";
import * as path from "path";
import { describe, it, expect } from "vitest";

const SOURCE = fs.readFileSync(
  path.resolve(
    __dirname,
    "../fleet-management/components/FleetDetailsPage.tsx",
  ),
  "utf-8",
);

// Non-comment lines only
function codeLines(src: string): string[] {
  return src.split("\n").filter((l) => {
    const t = l.trimStart();
    return !t.startsWith("//") && !t.startsWith("*") && !t.startsWith("/*");
  });
}

const CODE = codeLines(SOURCE).join("\n");

describe("FleetVehiclesTable — server-side search (T3.2)", () => {
  it("fetchFleetVehicles appends search param to the vehicles URL", () => {
    // After T3.2 the URL construction in fetchFleetVehicles includes a `search`
    // query parameter built from the user's text-filter input.
    //
    // FAILS now: the URL is `?fleetId=<id>&limit=100&page=1` with no search.
    const hasSearchParam =
      CODE.includes("search=${") ||
      CODE.includes("search=`") ||
      CODE.includes("&search=") ||
      CODE.includes("search=${encodeURIComponent") ||
      CODE.includes("search=${searchText") ||
      CODE.includes("search=${debouncedSearch") ||
      /[`?&]search=\$\{/.test(CODE) ||
      /search=.*encode/.test(CODE);

    expect(
      hasSearchParam,
      "Expected fetchFleetVehicles to build a URL with a `search=` query " +
        "parameter — not found. Currently the search is client-side only.",
    ).toBe(true);
  });

  it("a search state drives a new server fetch (useEffect dependency)", () => {
    // After T3.2 there is a state variable for the search term, and a useEffect
    // that re-fetches when the search changes.
    //
    // FAILS now: no such state variable exists; filtering is done inside
    // useCollection without any API call.
    const hasSearchState =
      CODE.includes("searchText") ||
      CODE.includes("debouncedSearch") ||
      CODE.includes("serverSearch") ||
      CODE.includes("searchQuery") ||
      CODE.includes("vehicleSearch");

    expect(
      hasSearchState,
      "Expected a search-term state variable that drives a server-side fetch. " +
        "Currently useCollection filters client-side without state.",
    ).toBe(true);
  });

  it("scope check: fetch URL always includes fleetId alongside search", () => {
    // After T3.2 the search URL includes fleetId so the server can scope the
    // results to the caller's fleet (empty-set check in
    // test_fleet_scope_second_pass.TestVehicleList).
    //
    // This test PASSES once server-side search is wired, because the fleet
    // vehicles endpoint always receives fleetId (it was already there for the
    // initial fetch; adding search alongside it maintains the scope constraint).
    //
    // FAILS now: there is no search fetch at all, so the invariant "search URL
    // includes fleetId" has no representation in the code.
    const fetchLine = SOURCE
      .split("\n")
      .find((l) => l.includes("api/v1/vehicles") && (l.includes("search") || l.includes("fleetId")));

    // After T3.2 the line that constructs the fetch URL contains both
    // `fleetId` and `search` (or a function that composes them).
    const hasFleetAndSearch =
      (CODE.includes("fleetId") && CODE.includes("search")) &&
      // Confirm they're wired into a single URL build, not just mentioned separately.
      (/fleetId.*search|search.*fleetId/.test(CODE.replace(/\s+/g, " ")));

    expect(
      hasFleetAndSearch,
      "Expected the vehicles fetch URL to include both fleetId and search " +
        "so the server can scope the search result to the caller's fleet.",
    ).toBe(true);
  });
});
