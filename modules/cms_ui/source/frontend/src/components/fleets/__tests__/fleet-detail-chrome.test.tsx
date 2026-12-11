// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Fleet detail page chrome: the shell's ContentLayout provides the one h1 (via PageHeader).
// Everything FleetDetailsPage renders sits in ONE outer Container, the page's first block, so
// it overlaps the header band like the other screens. Inside it, the fleet-name header sits
// directly in the outer box and every section has its own box.
//
// User, 2026-10-29 (re-check of FG8.3, which had stripped every inner box): "the fleet detail
// is strange looking, looks like we messed up the subcontainers perhaps? there are no kpi
// containers, no overview container, no campaign container, etc." This replaces FG8.3's
// "exactly one Container, nothing boxed inside" rule (PO note H, the PO's reading of the
// user's 2026-10-28 "fleet detail fix needs a container"). The layout follows the two pages
// the user has passed: the CMS vehicle page (outer Container with the header and Tabs; the
// Overview tab's KPI cards and sections are Containers) and the CS vehicle record (outer
// Container, sections as Containers). Issue: issues/2026-10-29-fleet-detail-container-recheck/.
//
// Pinned here:
//   - the outer box is the page body's first block and holds every text node (nothing on the
//     dark band, no box outside it);
//   - the fleet-name h2 is directly in the outer box (the page header, like VehicleDetailHeader);
//   - Fleet Overview, Details, Fleet Campaigns, Data products and Fleet Vehicles each have their
//     own box, one level inside the outer box, holding that section's heading and content;
//   - the four KPIs are one card (box) each, inside the Fleet Overview box;
//   - the data products table sits in its section's box without a box of its own.

import React from "react";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

// ── Mocks ────────────────────────────────────────────────────────────────────
vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: false, isOperator: false, isViewer: true, isGuest: false,
    isConnectAgent: false, isEngineer: false, isDispatcher: false,
    canWrite: false, fleetIds: [],
  }),
}));
vi.mock("@/auth/useIsEngineerTenant", () => ({ useIsEngineerTenant: () => false }));
vi.mock("../../../auth/useAuth", () => ({
  useAuth: () => ({ getAuthHeaders: async () => ({}) }),
}));
vi.mock("../../data-products/useDataProductFleets", () => ({
  useDataProductFleets: () => ({ fleets: [], loading: false, error: null }),
}));
vi.mock("../../../utils/authFetch", () => ({
  authFetch: vi.fn(() => Promise.resolve(new Response("{}", { status: 200 }))),
}));
vi.mock("../../../utils/api-config", () => ({
  getApiEndpoint: () => "https://api.example.com/",
}));
vi.mock("../../../config/api", () => ({
  getRuntimeConfig: () => ({ apiEndpoint: "https://api.example.com/" }),
  getApiEndpoint: () => "https://api.example.com/",
  getDataProcessingApiEndpoint: () => "https://dp.example.com/",
  isDemoMode: () => false,
}));

// ── Imports (after mocks) ────────────────────────────────────────────────────
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import Container from "@cloudscape-design/components/container";
import Table from "@cloudscape-design/components/table";
import { FleetDetailsPage } from "../fleet-management/components/FleetDetailsPage";
import {
  assignDataProductToFleet,
  unassignDataProductFromFleet,
} from "../../data-products/mockData";
import { PageHeader } from "../../common/PageHeader";

// ── Cloudscape Container class constants ─────────────────────────────────────
// Read from the installed package source (same technique as globalContainerRule.test.ts)
// so the checks survive a Cloudscape upgrade that renames the hash — the test would
// then fail loudly on a no-match, not silently pass against stale DOM.
const _srcDir = dirname(fileURLToPath(import.meta.url));
// 4 levels up from src/components/fleets/__tests__/ reaches the frontend/ root where
// node_modules lives (same resolution strategy as globalContainerRule.test.ts uses).
const _containerSrc = readFileSync(
  resolve(_srcDir, "../../../../node_modules/@cloudscape-design/components/container/styles.selectors.js"),
  "utf8",
);

function _extractClass(key: string): string {
  const m = _containerSrc.match(new RegExp(`"${key}":\\s*"([^"]+)"`));
  if (!m) throw new Error(`Could not find Container "${key}" class in styles.selectors.js`);
  return m[1];
}

/** Container root class, e.g. "awsui_root_14iqq_1vhb3_189" */
const CONTAINER_ROOT = _extractClass("root");
/** Container variant-default class (visible bordered container) */
const VARIANT_DEFAULT = _extractClass("variant-default");
/** Container variant-stacked class (stacked layout) */
const VARIANT_STACKED = _extractClass("variant-stacked");

/** CSS attribute selector that matches any element whose class carries a Container variant. */
const CONTAINER_VARIANT_SEL = `[class*="${VARIANT_DEFAULT}"], [class*="${VARIANT_STACKED}"]`;

// ── Fixture ──────────────────────────────────────────────────────────────────
// Distinct KPI values so a card can be told apart by its number.
const FLEET = {
  fleetId: "chrome-fleet-1",
  id: "chrome-fleet-1",
  name: "Chrome Test Fleet",
  status: "active",
  vehicleCount: 7,
  connectedVehicles: 5,
};

beforeEach(() => {
  window.scrollTo = vi.fn() as unknown as typeof window.scrollTo;
  globalThis.fetch = vi.fn(() =>
    Promise.resolve(
      new Response(
        JSON.stringify({ fleet: FLEET, campaigns: [], vehicles: [], items: [] }),
        { status: 200 },
      ),
    ),
  ) as unknown as typeof fetch;
});

// ── Helpers ──────────────────────────────────────────────────────────────────

/** The nearest box (Container root carrying a variant class) at or above `el`, or null. */
function boxOf(el: Element | null): Element | null {
  return el ? el.closest(CONTAINER_VARIANT_SEL) : null;
}

/** The box enclosing `box` (its parent box), or null when `box` is outermost. */
function parentBoxOf(box: Element): Element | null {
  return boxOf(box.parentElement);
}

function headingStartingWith(name: string): HTMLElement {
  const h = screen.getAllByRole("heading").find((el) => el.textContent?.trim().startsWith(name));
  expect(h, `section heading "${name}" must render`).toBeDefined();
  return h!;
}

// ── Tests ────────────────────────────────────────────────────────────────────

describe("fleet detail page chrome — one outer box, each section in its own box", () => {
  /** The shell's PageHeader (the page's one h1) and FleetDetailsPage under a marked body. */
  function renderPage(fleetId: string) {
    return render(
      <MemoryRouter initialEntries={[`/fleets/management/${fleetId}`]}>
        <Routes>
          <Route
            path="/fleets/management/:fleetId"
            element={
              <>
                <PageHeader title="Fleet Details" />
                <div data-testid="page-body">
                  <FleetDetailsPage fleetId={fleetId} />
                </div>
              </>
            }
          />
        </Routes>
      </MemoryRouter>,
    );
  }

  /**
   * The outer box is the page body's first block (so ContentLayout overlaps it with the band
   * like the other screens), every box on the page is inside it, and every non-blank text
   * node the page renders is inside it. Returns the outer box.
   */
  function expectOuterBoxAroundEverything(where: string): Element {
    const body = screen.getByTestId("page-body");
    const first = body.firstElementChild;
    expect(first, `${where}: the page renders a first block`).not.toBeNull();
    expect(first!.matches(CONTAINER_VARIANT_SEL), `${where}: the page's first block is a box`).toBe(true);
    expect(first!.matches(`[class*="${CONTAINER_ROOT}"]`), `${where}: the first block is a Container root`).toBe(true);
    const outer = first!;
    for (const b of Array.from(body.querySelectorAll(CONTAINER_VARIANT_SEL))) {
      expect(b === outer || outer.contains(b), `${where}: every box is inside the outer box`).toBe(true);
    }
    const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
    let texts = 0;
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      if (!n.textContent?.trim()) continue;
      texts += 1;
      expect(outer.contains(n), `${where}: text "${n.textContent.trim().slice(0, 40)}" must be inside the outer box`).toBe(true);
    }
    expect(texts, `${where}: the page must render text`).toBeGreaterThan(0);
    return outer;
  }

  /** The section's own box: holds the heading, is not the outer box, and sits one level inside it. */
  function expectSectionBox(name: string, outer: Element): Element {
    const h = headingStartingWith(name);
    const box = boxOf(h);
    expect(box, `"${name}": the heading is in a box`).not.toBeNull();
    expect(box, `"${name}": the section has its own box, not the outer one`).not.toBe(outer);
    expect(parentBoxOf(box!), `"${name}": the section box sits directly in the outer box`).toBe(outer);
    return box!;
  }

  it("a loaded fleet: fleet header in the outer box, each section in its own box", async () => {
    const { container } = renderPage("chrome-fleet-1");

    // First render (fleet still loading): already one outer box around everything.
    expectOuterBoxAroundEverything("loading");

    const fleetNameH2 = await screen.findByRole("heading", { level: 2, name: "Chrome Test Fleet" });
    expect(container.querySelectorAll("h1")).toHaveLength(1);
    await screen.findByText("Fleet ID");

    const outer = expectOuterBoxAroundEverything("loaded");
    // The fleet name is the page header: directly in the outer box, not in a section box.
    expect(boxOf(fleetNameH2), "the fleet-name header sits directly in the outer box").toBe(outer);

    const names = ["Fleet Overview", "Details", "Fleet Campaigns", "Data products", "Fleet Vehicles"];
    const boxes = new Map(names.map((n) => [n, expectSectionBox(n, outer)]));
    expect(new Set(boxes.values()).size, "five sections, five different boxes").toBe(names.length);

    // Each section's content is in that section's box.
    const details = boxes.get("Details")!;
    expect(boxOf(within(details as HTMLElement).getByText("Fleet ID")), "Details: its fields are in its box").toBe(details);
    for (const name of ["Fleet Campaigns", "Fleet Vehicles"]) {
      const box = boxes.get(name)!;
      const table = box.querySelector("table");
      expect(table, `${name}: its table renders`).not.toBeNull();
      expect(boxOf(table), `${name}: its table is in the section's box`).toBe(box);
    }
    const products = boxes.get("Data products")!;
    expect(
      boxOf(within(products as HTMLElement).getByText(/no data product subscriptions/)),
      "Data products: its empty state is in its box",
    ).toBe(products);
  });

  it("the four KPIs are one card each, inside the Fleet Overview box", async () => {
    renderPage("chrome-fleet-1");
    await screen.findByRole("heading", { level: 2, name: "Chrome Test Fleet" });
    await screen.findByText("Fleet ID");
    const outer = expectOuterBoxAroundEverything("loaded");
    const overview = expectSectionBox("Fleet Overview", outer);

    // Details repeats some of these labels, so look only inside the Overview box.
    const kpis: Array<[string, string]> = [
      ["Total Vehicles", "7"],
      ["Connected Vehicles", "5"],
      ["Active Campaigns", "0"],
      ["Fleet Status", "active"],
    ];
    const cards = kpis.map(([label, value]) => {
      const labelEl = within(overview as HTMLElement).getByText(label);
      const card = boxOf(labelEl);
      expect(card, `KPI "${label}": in a card of its own, not loose in the Overview box`).not.toBe(overview);
      expect(parentBoxOf(card!), `KPI "${label}": its card sits directly in the Overview box`).toBe(overview);
      expect(card!.textContent, `KPI "${label}": its card shows its value`).toContain(value);
      return card!;
    });
    expect(new Set(cards).size, "four KPIs, four different cards").toBe(kpis.length);
  });

  it("a fleet with a data product: the products table is in the Data products box, with no box of its own", async () => {
    // Session overlay (mockData), the same one the auto-seed fills on staging.
    assignDataProductToFleet("chrome-fleet-products", "prd_meridian_fleet");
    try {
      renderPage("chrome-fleet-products");
      await screen.findByRole("heading", { level: 2, name: "Chrome Test Fleet" });
      // The products Table rendered (its Producer column and the row), not the empty state.
      const row = await screen.findByText("Meridian Fleet Telemetry");
      expect(screen.getAllByText("Producer").length).toBeGreaterThan(0);
      const outer = expectOuterBoxAroundEverything("with data products");
      const products = expectSectionBox("Data products", outer);
      expect(boxOf(row), "the products table adds no box inside the section's box").toBe(products);
    } finally {
      unassignDataProductFromFleet("chrome-fleet-products", "prd_meridian_fleet");
    }
  });

  it("a fleet that fails to load: no empty Details box", async () => {
    globalThis.fetch = vi.fn(() =>
      Promise.resolve(new Response(JSON.stringify({}), { status: 404 })),
    ) as unknown as typeof fetch;
    renderPage("chrome-fleet-missing");
    expect(await screen.findByText("No fleet data available")).toBeTruthy();
    const outer = expectOuterBoxAroundEverything("fleet failed to load");
    expectSectionBox("Fleet Overview", outer);
    expect(
      screen.getAllByRole("heading").some((el) => el.textContent?.trim() === "Details"),
      "no Details box when there is no fleet to describe",
    ).toBe(false);
  });

  it("no fleet selected: the message is inside one box, the page's first block", () => {
    renderPage(" ");
    expect(screen.getByText(/No fleet selected/)).toBeTruthy();
    const outer = expectOuterBoxAroundEverything("no fleet");
    expect(screen.getByTestId("page-body").querySelectorAll(CONTAINER_VARIANT_SEL)).toHaveLength(1);
    expect(boxOf(screen.getByText(/No fleet selected/))).toBe(outer);
  });

  // The page starts with a Container, so it is NOT a no-overlap route: ContentLayout overlaps
  // it with the band like every other screen. The behavioural tests for isNoOverlapRoute live
  // in src/__tests__/noOverlapRoute.test.ts; the call site is pinned by cmsHeaderBand.test.tsx.

  // ── Positive controls ────────────────────────────────────────────────────────

  it("positive control: closest() finds a Container when an h2 is deliberately nested inside one", () => {
    // Verifies CONTAINER_ROOT is not stale: that the Container root class matches what
    // Cloudscape renders and that closest() can navigate to it. If this fails after a
    // Cloudscape upgrade, CONTAINER_ROOT needs refreshing. Note: the main nesting check
    // uses CONTAINER_VARIANT_SEL; this positive control uses CONTAINER_ROOT to ensure
    // both class constants resolve correctly from the same styles.selectors.js source.
    const { container: ctrl } = render(
      <MemoryRouter>
        <Container>
          <h2>inside</h2>
        </Container>
      </MemoryRouter>,
    );
    const h2 = ctrl.querySelector("h2");
    expect(h2, "positive control: h2 must render").not.toBeNull();
    expect(
      h2!.closest(`[class*="${CONTAINER_ROOT}"]`),
      "positive control: h2 inside Container must have a Container ancestor",
    ).not.toBeNull();
  });

  it("positive control: Container-nesting detection catches a Container inside a Container", () => {
    // Proves that the no-nesting assertion in the main test is not vacuous.
    // If VARIANT_DEFAULT or VARIANT_STACKED are stale, this test fails loudly here
    // rather than silently passing a broken nesting check in the main test.
    const { container: ctrl } = render(
      <MemoryRouter>
        <Container>
          <Container>
            <h2>double-nested</h2>
          </Container>
        </Container>
      </MemoryRouter>,
    );
    const allVariants = ctrl.querySelectorAll(CONTAINER_VARIANT_SEL);
    expect(allVariants.length, "positive control: must render Container variant elements").toBeGreaterThan(0);
    const hasNested = Array.from(allVariants).some(
      (el) => el.parentElement?.closest(CONTAINER_VARIANT_SEL) !== null,
    );
    expect(hasNested, "positive control: nested Container must be detected by the variant selector").toBe(true);
  });

  it("positive control: embedded Table inside a Container does not count as a nested Container", () => {
    // An embedded Table inside a Container does not satisfy CONTAINER_VARIANT_SEL
    // (variant-default / variant-stacked). The page's tables are borderless; the control
    // below covers that variant and the default one.
    // If a Cloudscape upgrade changes the embedded-Table class structure, this test is where
    // the breakage will show up rather than a silent false-positive in the main test.
    const { container: ctrl } = render(
      <MemoryRouter>
        <Container>
          <Table variant="embedded" items={[]} columnDefinitions={[]} />
        </Container>
        <Container>
          <p>sibling container</p>
        </Container>
      </MemoryRouter>,
    );
    const allVariantRoots = ctrl.querySelectorAll(CONTAINER_VARIANT_SEL);
    // The two outer Containers render as variant roots; the embedded Table must not.
    expect(allVariantRoots.length, "positive control: exactly 2 Container variant roots").toBe(2);
    const hasNested = Array.from(allVariantRoots).some(
      (el) => el.parentElement?.closest(CONTAINER_VARIANT_SEL) !== null,
    );
    expect(hasNested, "positive control: embedded Table must not count as a nested Container").toBe(false);
  });

  it("positive control: a container-variant Table counts as a Container, a borderless one does not", () => {
    // The section checks above rely on this: Fleet Campaigns and Fleet Vehicles are
    // container-variant Tables, so each is its own box with its header inside it; the data
    // products table is borderless, so it adds no box inside its section's Container.
    const { container: withBox } = render(
      <MemoryRouter>
        <Table items={[]} columnDefinitions={[]} header={<h2>default</h2>} />
      </MemoryRouter>,
    );
    expect(withBox.querySelectorAll(CONTAINER_VARIANT_SEL).length, "default Table renders a Container").toBe(1);
    expect(
      boxOf(withBox.querySelector("h2")),
      "a default Table's header is inside the Table's own box",
    ).toBe(withBox.querySelector(CONTAINER_VARIANT_SEL));
    const { container: noBox } = render(
      <MemoryRouter>
        <Table variant="borderless" items={[]} columnDefinitions={[]} header={<span>borderless</span>} />
      </MemoryRouter>,
    );
    expect(noBox.querySelectorAll(CONTAINER_VARIANT_SEL).length, "borderless Table renders no Container").toBe(0);
  });
});
