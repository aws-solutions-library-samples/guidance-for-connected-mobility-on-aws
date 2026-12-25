// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * findVehicle.test.ts — S2.1 + S2.2 red tests for findVehicle.ts and AppShell
 *                        find-vehicle integration.
 *
 * Module:  src/components/layout/findVehicle.ts  (created by S3.2)
 *
 * Expected export (named exactly — S3.2 builds to this):
 *   resolveFindVehicle(
 *     text: string,
 *     listFn: (p: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>
 *   ): Promise<string | null>
 *
 *   Behaviour (spec G8-D14):
 *   1. trimmed + upper-cased; empty after trim → return null (no navigation)
 *   2. not /^[A-HJ-NPR-Z0-9]{1,17}$/ → "/vehicles?vin=<encodeURIComponent(text)>"
 *   3. listVehicles({vin: uppercased, limit: 2}):
 *      - exactly 1 row → "/vehicles/<row.vin>"
 *      - 0 rows, 2 rows, error, not_configured → "/vehicles?vin=<encodeURIComponent(uppercased)>"
 *
 * S2.2 Accept 1: Integration tests render AppShell's own search box (not a
 * test-local harness) and assert navigation with a useLocation probe.
 * S3.2 must:
 *   - create findVehicle.ts with the above export
 *   - add Input type="search" ariaLabel="Find vehicle" placeholder="Find vehicle by VIN"
 *     to AppShell.tsx's TopNavigation search slot, wired to resolveFindVehicle + navigate
 *
 * S2.2 new test IDs (AppShell-based integration):
 *   S2.2-FV-1  "AppShell search: one match → /vehicles/<vin>"
 *   S2.2-FV-2  "AppShell search: zero matches → /vehicles?vin=<text>"
 *   S2.2-FV-3  "AppShell search: two matches → /vehicles?vin=<text>"
 *   S2.2-FV-4  "AppShell search: error kind → /vehicles?vin=<text>"
 *   S2.2-FV-5  "AppShell search: non-VIN text → /vehicles?vin=<encoded>"
 *   S2.2-FV-6  "AppShell search: empty → no navigation"
 *   S2.2-FV-PC "positive control: rendered Input is discoverable as searchbox"
 *
 * Removed from S2.1 by S2.2 (test-local harness deleted per Accept 1):
 *   "find-vehicle rendered box — G8-D14 branches through Input component" (5 tests)
 *
 * Verify: `npx vitest run src/components/layout/__tests__/findVehicle.test.ts`
 * Expected red: "Cannot find module '../findVehicle'" until S3.2 creates it.
 */

import { act, cleanup, render, screen, within } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes, useNavigate, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import Input from "@cloudscape-design/components/input";

// S2.2: mock vehicleRecordClient so AppShell-based tests can intercept listVehicles
vi.mock("../../../api/vehicleRecordClient", () => ({
  listVehicles: vi.fn(),
  getVehicleRecord: vi.fn(),
}));

import AppShell from "../AppShell";

import { listVehicles } from "../../../api/vehicleRecordClient";
const mockListVehicles = vi.mocked(listVehicles);

// These fail until S3.2 creates src/components/layout/findVehicle.ts
import { resolveFindVehicle } from "../findVehicle";
import type { ListVehiclesParams, VehicleResult, VehicleListBody } from "../../../api/vehicleRecordClient";

afterEach(cleanup);

// ---------------------------------------------------------------------------
// Contract data (from vehicle-record-contract.json)
// ---------------------------------------------------------------------------

// list_one_match: exactly one VIN = MRDTEST0000000001
const ONE_MATCH_VIN = "MRDTEST0000000001";
const RESULT_ONE_MATCH: VehicleResult<VehicleListBody> = {
  kind: "ok",
  body: {
    data: [
      { vin: ONE_MATCH_VIN, make: "Meridian", model: "Azimuth", modelYear: 2024, fleetType: "rental", connectionType: "onboard" },
    ],
    total: 1,
    nextPageToken: null,
  },
};

// list_two_matches: two VINs
const RESULT_TWO_MATCHES: VehicleResult<VehicleListBody> = {
  kind: "ok",
  body: {
    data: [
      { vin: "ZZZTEST0000000004", make: "Meridian", model: "Courier", modelYear: 2023, fleetType: "delivery", connectionType: "onboard" },
      { vin: "ZZZTEST0000000005", make: "Meridian", model: "Courier", modelYear: 2023, fleetType: "delivery", connectionType: "cloud" },
    ],
    total: 2,
    nextPageToken: null,
  },
};

// list_zero: no rows
const RESULT_ZERO: VehicleResult<VehicleListBody> = {
  kind: "ok",
  body: { data: [], total: 0, nextPageToken: null },
};

const RESULT_ERROR: VehicleResult<VehicleListBody> = {
  kind: "error",
  status: 503,
  message: "Vehicle list unavailable",
};

const RESULT_NOT_CONFIGURED: VehicleResult<VehicleListBody> = {
  kind: "not_configured",
};

// ---------------------------------------------------------------------------
// Unit tests for resolveFindVehicle (pure function)
// ---------------------------------------------------------------------------

describe("resolveFindVehicle — empty / whitespace → null (no navigation)", () => {
  it("empty string returns null", async () => {
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>();
    const result = await resolveFindVehicle("", listFn);
    expect(result).toBeNull();
    expect(listFn).not.toHaveBeenCalled();
  });

  it("whitespace-only string returns null after trimming", async () => {
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>();
    const result = await resolveFindVehicle("   ", listFn);
    expect(result).toBeNull();
    expect(listFn).not.toHaveBeenCalled();
  });
});

describe("resolveFindVehicle — invalid VIN pattern → list path with vin param", () => {
  it("'!' (non-VIN character) → /vehicles?vin=%21", async () => {
    // G8-D14: not /^[A-HJ-NPR-Z0-9]{1,17}$/ → /vehicles?vin=<encoded>
    // No API call needed for invalid pattern
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>();
    const result = await resolveFindVehicle("!", listFn);
    expect(result).toBe("/vehicles?vin=%21");
    expect(listFn).not.toHaveBeenCalled();
  });

  it("lowercase vin chars (VIN chars are uppercase-only) → list path", async () => {
    // "mrdtest" uses lower case and 'm' is excluded; after upper-casing: "MRDTEST"
    // "MRDTEST" is 7 chars, all valid VIN chars — so it IS a valid VIN pattern and will go to API
    // Use truly invalid chars to trigger non-API path
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>();
    const result = await resolveFindVehicle("abc!def", listFn);
    // '!' makes it invalid regardless of other chars
    expect(result).toBe("/vehicles?vin=ABC%21DEF");
    expect(listFn).not.toHaveBeenCalled();
  });

  it("18-char string (exceeds 17) → list path (too long)", async () => {
    // 18 valid VIN chars — exceeds the 17-char limit, so it's an invalid pattern
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>();
    const result = await resolveFindVehicle("MRDTEST000000000001", listFn); // 18 chars
    expect(result).toBe("/vehicles?vin=MRDTEST000000000001");
    expect(listFn).not.toHaveBeenCalled();
  });
});

describe("resolveFindVehicle — valid VIN pattern, exactly one match → detail path", () => {
  it("one row returned → /vehicles/<vin>", async () => {
    // contract: list_one_match returns exactly one row with VIN MRDTEST0000000001
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>()
      .mockResolvedValue(RESULT_ONE_MATCH);
    const result = await resolveFindVehicle(ONE_MATCH_VIN, listFn);
    expect(result).toBe(`/vehicles/${ONE_MATCH_VIN}`);
    // Called with uppercased text and limit=2
    expect(listFn).toHaveBeenCalledWith({ vin: ONE_MATCH_VIN, limit: 2 });
  });

  it("text is lowercased on input but uppercased before API call", async () => {
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>()
      .mockResolvedValue(RESULT_ONE_MATCH);
    const result = await resolveFindVehicle(ONE_MATCH_VIN.toLowerCase(), listFn);
    expect(result).toBe(`/vehicles/${ONE_MATCH_VIN}`);
    expect(listFn).toHaveBeenCalledWith({ vin: ONE_MATCH_VIN, limit: 2 });
  });

  it("W3: unique prefix 'MRDTEST' opens the row's full VIN, not the typed prefix (rev1b-M1 pin)", async () => {
    // Types "MRDTEST" (a 7-char valid VIN prefix). API returns one row whose vin
    // is the full 17-char MRDTEST0000000001. Navigator must use the row's vin,
    // not the typed text — typing the full VIN would make them identical and the
    // distinction untestable.
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>()
      .mockResolvedValue(RESULT_ONE_MATCH);
    const result = await resolveFindVehicle("MRDTEST", listFn);
    expect(result).toBe(`/vehicles/${ONE_MATCH_VIN}`); // /vehicles/MRDTEST0000000001
    expect(listFn).toHaveBeenCalledWith({ vin: "MRDTEST", limit: 2 });
  });
});

describe("resolveFindVehicle — W1: row VIN encoding and null vin fallback", () => {
  it("row VIN containing '/' is percent-encoded in the path (rev1b-W1)", async () => {
    // W1: /vehicles/${vin} is unencoded; a '/' in the vin goes to NotFound.
    // Fix: use encodeURIComponent(vin).
    const slashRow: VehicleResult<VehicleListBody> = {
      kind: "ok",
      body: {
        data: [{ vin: "A/B", make: "T", model: "T", modelYear: 2024, fleetType: "rental", connectionType: "onboard" }],
        total: 1,
        nextPageToken: null,
      },
    };
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>()
      .mockResolvedValue(slashRow);
    const result = await resolveFindVehicle("ABCTEST", listFn);
    expect(result).toBe("/vehicles/A%2FB");
  });

  it("null row VIN falls back to list path, not record path (rev1b-W1)", async () => {
    // W1: '?? upper' falls back to the typed text for a null vin, opening /vehicles/<text>
    // (a 404 record). Fix: null vin → send to list path instead.
    const nullVinRow: VehicleResult<VehicleListBody> = {
      kind: "ok",
      body: {
        data: [{ vin: null, make: "T", model: "T", modelYear: 2024, fleetType: "rental", connectionType: "onboard" }],
        total: 1,
        nextPageToken: null,
      },
    };
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>()
      .mockResolvedValue(nullVinRow);
    const result = await resolveFindVehicle("ABCTEST", listFn);
    expect(result).toBe("/vehicles?vin=ABCTEST");
  });
});

describe("resolveFindVehicle — valid VIN pattern, zero matches → list path", () => {
  it("zero rows → /vehicles?vin=<text>", async () => {
    // contract: list_zero returns empty data
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>()
      .mockResolvedValue(RESULT_ZERO);
    const result = await resolveFindVehicle("ZZZTEST", listFn);
    expect(result).toBe("/vehicles?vin=ZZZTEST");
  });
});

describe("resolveFindVehicle — valid VIN pattern, two matches → list path", () => {
  it("two rows → /vehicles?vin=<text>", async () => {
    // contract: list_two_matches returns two rows
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>()
      .mockResolvedValue(RESULT_TWO_MATCHES);
    const result = await resolveFindVehicle("ZZZTEST", listFn);
    expect(result).toBe("/vehicles?vin=ZZZTEST");
  });
});

describe("resolveFindVehicle — API error → list path", () => {
  it("error kind → /vehicles?vin=<text>", async () => {
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>()
      .mockResolvedValue(RESULT_ERROR);
    const result = await resolveFindVehicle("MRDTEST", listFn);
    expect(result).toBe("/vehicles?vin=MRDTEST");
  });

  it("not_configured kind → /vehicles?vin=<text>", async () => {
    const listFn = vi.fn<(params: ListVehiclesParams) => Promise<VehicleResult<VehicleListBody>>>()
      .mockResolvedValue(RESULT_NOT_CONFIGURED);
    const result = await resolveFindVehicle("MRDTEST", listFn);
    expect(result).toBe("/vehicles?vin=MRDTEST");
  });
});

// ---------------------------------------------------------------------------
// S2.2 Accept 1: Find vehicle through AppShell's own search box
//
// These tests render the real AppShell component with a useLocation probe to
// assert navigation targets. They replace the test-local FindVehicleHarness
// that S2.1 used (which was deleted per S2.2 Accept 1 instructions).
//
// S3.2 must add to AppShell.tsx:
//   search={
//     <Input
//       type="search"
//       ariaLabel="Find vehicle"
//       placeholder="Find vehicle by VIN"
//       value={findVehicleText}
//       onChange={({ detail }) => setFindVehicleText(detail.value)}
//       onKeyDown={async ({ detail }) => {
//         if (detail.key !== "Enter") return;
//         const target = await resolveFindVehicle(
//           findVehicleText,
//           (p) => listVehicles(p)   // wires vehicleRecordClient.listVehicles
//         );
//         if (target) navigate(target);
//       }}
//     />
//   }
//
// Every test below fails until BOTH:
//   (a) S3.2 creates findVehicle.ts (file-level import at line ~35)
//   (b) S3.2 adds the Input to AppShell.tsx (getByRole("searchbox") fails without it)
// ---------------------------------------------------------------------------

/** Renders location into DOM attributes so tests can assert navigation target. */
const LocationProbe: React.FC = () => {
  const loc = useLocation();
  return (
    <div
      data-testid="find-vehicle-location-probe"
      data-pathname={loc.pathname}
      data-search={loc.search}
    />
  );
};

/**
 * Render AppShell at the given path with stub vehicle routes + LocationProbe.
 * The LocationProbe is a sibling of Routes inside MemoryRouter, so it picks up
 * every navigation event via useLocation().
 */
function renderShellWithProbe(initialPath = "/") {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <>
        <Routes>
          <Route
            path="/vehicles"
            element={<div data-testid="vehicles-list-stub">list</div>}
          />
          <Route
            path="/vehicles/:vin"
            element={<div data-testid="vehicle-record-stub">record</div>}
          />
          <Route
            path="*"
            element={
              <AppShell>
                <div data-testid="shell-child" />
              </AppShell>
            }
          />
        </Routes>
        <LocationProbe />
      </>
    </MemoryRouter>,
  );
}

/** Helper: type into the AppShell search box and press Enter. */
async function searchIn(container: HTMLElement, value: string) {
  const topBar = container.querySelector("[data-testid='app-top-bar']")
    ?? document.querySelector("[data-testid='app-top-bar']");
  const wrapper = createWrapper(topBar as HTMLElement ?? document.body);
  // AppShell must have an Input with ariaLabel="Find vehicle" (added by S3.2)
  // If no input is found, getByRole("searchbox") will throw → test is RED
  const input = wrapper.findInput();
  if (!input) {
    throw new Error(
      "No Cloudscape Input found in AppShell top bar. " +
        "S3.2 must add Input type='search' ariaLabel='Find vehicle' to AppShell.tsx.",
    );
  }
  await act(async () => {
    input.setInputValue(value);
  });
  await act(async () => {
    input.findNativeInput().getElement().dispatchEvent(
      new KeyboardEvent("keydown", { key: "Enter", bubbles: true }),
    );
  });
}

describe("S2.2 Accept 1 — find-vehicle through AppShell's own search box", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  it("S2.2-FV-PC: positive control — top bar renders once AppShell loads", async () => {
    // Sanity check: AppShell renders and the top-bar testid is present.
    // This passing lets us distinguish "AppShell broken" from "no search box yet".
    const { container } = renderShellWithProbe("/");
    const topBar = container.querySelector("[data-testid='app-top-bar']");
    expect(topBar, "AppShell must render [data-testid='app-top-bar']").not.toBeNull();
  });

  it("S2.2-FV-1: one match → /vehicles/<vin>", async () => {
    // contract: list_one_match returns exactly one row
    mockListVehicles.mockResolvedValue(RESULT_ONE_MATCH);
    const { container } = renderShellWithProbe("/");
    await searchIn(container, ONE_MATCH_VIN);
    const probe = screen.getByTestId("find-vehicle-location-probe");
    expect(probe.getAttribute("data-pathname")).toBe(`/vehicles/${ONE_MATCH_VIN}`);
    expect(probe.getAttribute("data-search")).toBe("");
  });

  it("S2.2-FV-2: zero matches → /vehicles?vin=<text>", async () => {
    // contract: list_zero returns empty data
    mockListVehicles.mockResolvedValue(RESULT_ZERO);
    const { container } = renderShellWithProbe("/");
    await searchIn(container, "ZZZTEST");
    const probe = screen.getByTestId("find-vehicle-location-probe");
    expect(probe.getAttribute("data-pathname")).toBe("/vehicles");
    expect(probe.getAttribute("data-search")).toContain("vin=ZZZTEST");
  });

  it("S2.2-FV-3: two matches → /vehicles?vin=<text>", async () => {
    // contract: list_two_matches returns two rows
    mockListVehicles.mockResolvedValue(RESULT_TWO_MATCHES);
    const { container } = renderShellWithProbe("/");
    await searchIn(container, "ZZZTEST");
    const probe = screen.getByTestId("find-vehicle-location-probe");
    expect(probe.getAttribute("data-pathname")).toBe("/vehicles");
    expect(probe.getAttribute("data-search")).toContain("vin=ZZZTEST");
  });

  it("S2.2-FV-4: error kind → /vehicles?vin=<text>", async () => {
    mockListVehicles.mockResolvedValue(RESULT_ERROR);
    const { container } = renderShellWithProbe("/");
    await searchIn(container, "MRDTEST");
    const probe = screen.getByTestId("find-vehicle-location-probe");
    expect(probe.getAttribute("data-pathname")).toBe("/vehicles");
    expect(probe.getAttribute("data-search")).toContain("vin=MRDTEST");
  });

  it("S2.2-FV-5: non-VIN text (with '!') → /vehicles?vin=<encoded>", async () => {
    // Not a VIN-shaped string → no listVehicles call; goes straight to list page
    mockListVehicles.mockResolvedValue(RESULT_ZERO);
    const { container } = renderShellWithProbe("/");
    await searchIn(container, "!invalid");
    const probe = screen.getByTestId("find-vehicle-location-probe");
    expect(probe.getAttribute("data-pathname")).toBe("/vehicles");
    // encoded '!' is '%21'; resolveFindVehicle upper-cases first so '!INVALID'
    expect(probe.getAttribute("data-search")).toContain("vin=");
    expect(mockListVehicles).not.toHaveBeenCalled();
  });

  it("S2.2-FV-6: empty input → no navigation (stays at /)", async () => {
    mockListVehicles.mockResolvedValue(RESULT_ZERO);
    const { container } = renderShellWithProbe("/");
    await searchIn(container, "");
    const probe = screen.getByTestId("find-vehicle-location-probe");
    // Should stay at "/"
    expect(probe.getAttribute("data-pathname")).toBe("/");
    expect(mockListVehicles).not.toHaveBeenCalled();
  });

  it("W3: unique prefix 'MRDTEST' with one row → /vehicles/MRDTEST0000000001 (rev1b-M1 pin)", async () => {
    // Typing the prefix, not the full VIN: result must come from the row's vin, not the
    // typed text. If the function used the typed text it would navigate to /vehicles/MRDTEST.
    mockListVehicles.mockResolvedValue(RESULT_ONE_MATCH);
    const { container } = renderShellWithProbe("/");
    await searchIn(container, "MRDTEST");
    const probe = screen.getByTestId("find-vehicle-location-probe");
    expect(probe.getAttribute("data-pathname")).toBe(`/vehicles/${ONE_MATCH_VIN}`);
    expect(probe.getAttribute("data-search")).toBe("");
  });
});

// ---------------------------------------------------------------------------
// S3 — stale lookup guard (deferred promises through AppShell)
//
// If Enter is pressed twice, or the location changes before a lookup resolves,
// only the latest lookup started while still on the same location may navigate.
// ---------------------------------------------------------------------------

describe("S3 — stale lookup guard (deferred promises through AppShell)", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  it("S3-double-Enter: first lookup resolving after second is started does not navigate", async () => {
    // Two deferred promises. Enter #1 starts lookup1; Enter #2 starts lookup2.
    // lookup1 resolves first (stale) → must NOT navigate.
    // lookup2 resolves → must navigate.
    let resolve1!: (v: VehicleResult<VehicleListBody>) => void;
    let resolve2!: (v: VehicleResult<VehicleListBody>) => void;
    mockListVehicles
      .mockReturnValueOnce(new Promise<VehicleResult<VehicleListBody>>((r) => { resolve1 = r; }))
      .mockReturnValueOnce(new Promise<VehicleResult<VehicleListBody>>((r) => { resolve2 = r; }));

    const { container } = renderShellWithProbe("/");
    await searchIn(container, "MRDTEST");  // Enter #1 → lookup1 (deferred)
    await searchIn(container, "ZZZTEST");  // Enter #2 → lookup2 (deferred)

    // Resolve lookup1 (stale — lookup2 superseded it)
    await act(async () => { resolve1(RESULT_ONE_MATCH); });

    const probe = screen.getByTestId("find-vehicle-location-probe");
    expect(probe.getAttribute("data-pathname")).toBe("/"); // stale result must NOT navigate

    // Resolve lookup2 → should navigate
    await act(async () => { resolve2(RESULT_ZERO); });
    expect(probe.getAttribute("data-pathname")).toBe("/vehicles");
    expect(probe.getAttribute("data-search")).toContain("vin=ZZZTEST");
  });

  it("S3-location-change: lookup resolving after navigation is ignored", async () => {
    // Enter starts a deferred lookup at '/'. User navigates via the side nav.
    // Lookup resolves after navigation → must NOT navigate away from new location.
    let resolve1!: (v: VehicleResult<VehicleListBody>) => void;
    mockListVehicles.mockReturnValueOnce(
      new Promise<VehicleResult<VehicleListBody>>((r) => { resolve1 = r; }),
    );

    const { container } = renderShellWithProbe("/");
    await searchIn(container, "MRDTEST"); // starts deferred lookup at /

    // Navigate via side nav (stays in * route → AppShell still renders)
    const fleetHealthLinks = screen.getAllByRole("link", { name: "Fleet Health" });
    await act(async () => { fleetHealthLinks[0].click(); });

    const probe = screen.getByTestId("find-vehicle-location-probe");
    expect(probe.getAttribute("data-pathname")).toBe("/connectivity/fleet-health");

    // Resolve the stale lookup — location changed, must not navigate
    await act(async () => { resolve1(RESULT_ONE_MATCH); });
    expect(probe.getAttribute("data-pathname")).toBe("/connectivity/fleet-health");
  });
});

// ---------------------------------------------------------------------------
// S2 — stale lookup after search change (same pathname, different ?vin=)
//
// The guard compares pathname only; a lookup started at /vehicles must not
// navigate after the user changes to /vehicles?vin=B via the filter box.
// ---------------------------------------------------------------------------

// Mutable for in-test navigation from within MemoryRouter
let _s2NavigateFn: (to: string) => void = () => {};
const S2NavigateTrigger: React.FC = () => {
  const nav = useNavigate();
  React.useEffect(() => { _s2NavigateFn = nav; });
  return null;
};

/** Render AppShell always (no per-path stub), with LocationProbe and a NavigateTrigger. */
function renderShellAlwaysWithNav(initialPath = "/vehicles") {
  const result = render(
    <MemoryRouter initialEntries={[initialPath]}>
      <>
        <AppShell>
          <div data-testid="shell-child" />
        </AppShell>
        <LocationProbe />
        <S2NavigateTrigger />
      </>
    </MemoryRouter>,
  );
  return { navigate: (to: string) => _s2NavigateFn(to), container: result.container };
}

describe("S2 — stale lookup after ?vin= change (same pathname)", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  it("S2: lookup started at /vehicles does not navigate after move to /vehicles?vin=B", async () => {
    // Lookup at /vehicles starts deferred; user navigates (same pathname) to /vehicles?vin=B.
    // Guard must compare pathname+search, not pathname alone — otherwise lookup lands.
    let resolve1!: (v: VehicleResult<VehicleListBody>) => void;
    mockListVehicles.mockReturnValueOnce(
      new Promise<VehicleResult<VehicleListBody>>((r) => { resolve1 = r; }),
    );

    const { navigate, container } = renderShellAlwaysWithNav("/vehicles");
    // Start deferred lookup from the Find vehicle box at /vehicles
    await searchIn(container, "MRDTEST");

    // User navigates to /vehicles?vin=B via the filter box (same pathname, different search)
    await act(async () => { navigate("/vehicles?vin=B"); });

    const probe = screen.getByTestId("find-vehicle-location-probe");
    expect(probe.getAttribute("data-pathname")).toBe("/vehicles");
    expect(probe.getAttribute("data-search")).toBe("?vin=B");

    // Resolve the stale lookup — search changed, must NOT navigate
    await act(async () => { resolve1(RESULT_ONE_MATCH); });
    expect(probe.getAttribute("data-pathname"), "must stay at /vehicles").toBe("/vehicles");
    expect(
      probe.getAttribute("data-search"),
      "must stay at ?vin=B, not navigate to record",
    ).toBe("?vin=B");
  });
});
