// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * VehiclesListView.test.tsx — the CS Vehicles list at /vehicles.
 *
 * Component:  src/components/screens/vehicles/VehiclesListView.tsx
 * Issue:      issues/2026-10-28-vehicle-tables-match-across-portals/
 *
 * The list behaves like the CMS Vehicles table (user, 2026-10-28: "pagination, filtering,
 * etc and it should work consistently across both portals"):
 *   - filter: the table's own TextFilter ("Filter vehicles", "Find vehicles by VIN"), applied
 *     400 ms after typing, server-side; count text "N matches" over ALL matches;
 *   - Cloudscape Pagination; the route pages by cursor, so visited pages are numbered and the
 *     open-end variant shows there are more;
 *   - Preferences: page size 25/50/100 and a column chooser listing exactly the columns;
 *   - header counter "(first-last of total total)", "(0)" when nothing matches;
 *   - loading, empty, no-match, error, not-configured and invalid-filter states all inside the
 *     table.
 *
 * Kept from task 8.2: ?vin= is the filter's URL (seeds the box, in-place navigation reloads),
 * invalid ?vin= makes no call, stale responses are discarded, the URL writer drops `session`.
 *
 * Text literals:
 *   "Couldn't load vehicles"
 *   "The vehicle record service isn't configured for this portal"
 *   "Enter up to 17 VIN characters (letters except I, O and Q, and digits)"
 *
 * Verify: `npx vitest run src/components/screens/vehicles/__tests__/VehiclesListView.test.tsx`
 */

import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

// Contract rows — tests render rows from this fixture; only paging metadata is set per test.
import contract from "../../../../api/__fixtures__/vehicle-record-contract.json";
import type { VehicleListBody, VehicleListRow } from "../../../../api/vehicleRecordClient";

vi.mock("../../../../api/vehicleRecordClient", async (importOriginal) => ({
  // The real module's pure helpers (isVehicleConnection) stay; only the calls are mocked.
  ...(await importOriginal<typeof import("../../../../api/vehicleRecordClient")>()),
  listVehicles: vi.fn(),
  getVehicleRecord: vi.fn(),
}));

import { listVehicles } from "../../../../api/vehicleRecordClient";
const mockListVehicles = vi.mocked(listVehicles);

import VehiclesListView from "../VehiclesListView";

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

// ---------------------------------------------------------------------------
// Contract cases and page bodies
// ---------------------------------------------------------------------------

const LIST_ALL = contract.list_all.body as unknown as VehicleListBody;
const LIST_ZERO = contract.list_zero.body as unknown as VehicleListBody;
const ROWS: readonly VehicleListRow[] = LIST_ALL.data;
const TOKEN_P2 = contract.list_first_page.body.nextPageToken as string;
const TOKEN_P3 = "eyJvIjogNTAsICJjIjogInAzIn0";

/** A page of contract rows with the given paging metadata. */
function page(
  rows: readonly VehicleListRow[],
  total: number,
  nextPageToken: string | null,
): { kind: "ok"; body: VehicleListBody } {
  return { kind: "ok", body: { data: rows, total, nextPageToken } };
}

const PAGE1_OF_60 = page(ROWS.slice(0, 2), 60, TOKEN_P2);
const PAGE2_OF_60 = page(ROWS.slice(2, 4), 60, TOKEN_P3);

// ---------------------------------------------------------------------------
// Render helpers
// ---------------------------------------------------------------------------

let _navigateFn: (to: string) => void = () => {};

const NavigateTrigger: React.FC = () => {
  const nav = useNavigate();
  React.useEffect(() => { _navigateFn = nav; });
  return null;
};

/** Renders the current URL's ?vin= and full search into data attributes. */
const LocationProbe: React.FC = () => {
  const [sp] = useSearchParams();
  const loc = useLocation();
  return <div data-testid="loc" data-vin={sp.get("vin") ?? ""} data-search={loc.search} />;
};

function renderList(initialPath = "/vehicles") {
  const result = render(
    <MemoryRouter initialEntries={[initialPath]}>
      <>
        <Routes>
          <Route path="/vehicles" element={<VehiclesListView />} />
          <Route path="/vehicles/:vin" element={<div data-testid="vehicle-record-stub">record</div>} />
        </Routes>
        <LocationProbe />
        <NavigateTrigger />
      </>
    </MemoryRouter>,
  );
  return { navigate: (to: string) => _navigateFn(to), container: result.container };
}

function table() {
  const t = createWrapper().findTable();
  expect(t, "the Vehicles table must be rendered").not.toBeNull();
  return t!;
}

function pagination() {
  const p = table().findPagination();
  expect(p, "the table must carry a Pagination control").not.toBeNull();
  return p!;
}

function headerCounter(): string {
  return table().findHeaderSlot()?.findHeader()?.findCounter()?.getElement().textContent?.trim() ?? "";
}

function locVin(): string {
  return screen.getByTestId("loc").getAttribute("data-vin") ?? "";
}

async function typeFilter(text: string) {
  const tf = table().findTextFilter();
  expect(tf, "the table must carry a TextFilter").not.toBeNull();
  await act(async () => { tf!.findInput().setInputValue(text); });
}

function vinLinks(): string[] {
  return Array.from(document.querySelectorAll('a[href^="/vehicles/"]')).map((a) => a.textContent ?? "");
}

async function openPreferences() {
  const prefs = table().findCollectionPreferences();
  expect(prefs, "the table must carry Preferences").not.toBeNull();
  await act(async () => { prefs!.findTriggerButton().click(); });
  const modal = prefs!.findModal();
  expect(modal, "Preferences must open").not.toBeNull();
  return modal!;
}

// ---------------------------------------------------------------------------
// Settle marker (registryCompleteness P1)
// ---------------------------------------------------------------------------

describe("settle marker", () => {
  it("renders the settle marker span and the table wrapper testid", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList(); });
    expect(document.querySelector("[data-settle-marker='cs-settle-vehicles-list-table']")).not.toBeNull();
    expect(screen.getByTestId("cs-settle-vehicles-list-table")).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// Filter inside the table
// ---------------------------------------------------------------------------

describe("filter sits inside the table", () => {
  it("the filter is the table's TextFilter, 'Filter vehicles' / 'Find vehicles by VIN'", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList(); });
    const native = table().findTextFilter()!.findInput().findNativeInput().getElement();
    expect(native.getAttribute("aria-label")).toBe("Filter vehicles");
    expect(native.getAttribute("placeholder")).toBe("Find vehicles by VIN");
  });

  it("no input or text sits outside the table (nothing above it on the header band)", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    const { container } = renderList();
    await waitFor(() => expect(vinLinks().length).toBe(5));
    const tableEl = table().getElement();
    const inputs = Array.from(container.querySelectorAll("input"));
    expect(inputs.length, "the filter input must exist").toBeGreaterThan(0);
    for (const input of inputs) {
      expect(tableEl.contains(input), "every input must be inside the table").toBe(true);
    }
    const marker = container.querySelector("[data-settle-marker]");
    const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      if (!n.textContent?.trim() || marker?.contains(n) || screen.getByTestId("loc").contains(n)) continue;
      expect(tableEl.contains(n), `text "${n.textContent}" must be inside the table`).toBe(true);
    }
  });

  it("the screen roots in SpaceBetween, the shape AppShell's band offset is calibrated on", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    const { container } = renderList();
    await waitFor(() => expect(vinLinks().length).toBe(5));
    const root = createWrapper(container).findSpaceBetween();
    expect(root?.getElement()).toBe(container.firstElementChild);
    // The hidden marker comes first: its empty slot plus the row gap is part of the band
    // calibration (report.md addendum).
    const marker = container.querySelector("[data-settle-marker='cs-settle-vehicles-list-table']")!;
    expect(
      marker.compareDocumentPosition(screen.getByTestId("cs-settle-vehicles-list-table")) & Node.DOCUMENT_POSITION_FOLLOWING,
      "the marker comes before the table",
    ).toBeTruthy();
    expect(root!.getElement().className, "SpaceBetween size l (20 px gap)").toMatch(/vertical-l_/);
  });

  it("typing waits 400 ms after the last keystroke and coalesces edits into one call", async () => {
    vi.useFakeTimers();
    try {
      mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
      renderList();
      await act(async () => {});
      expect(mockListVehicles).toHaveBeenCalledTimes(1);
      await typeFilter("ZZZ");
      await act(async () => { vi.advanceTimersByTime(399); });
      expect(mockListVehicles, "no call before 400 ms").toHaveBeenCalledTimes(1);
      await typeFilter("ZZZTEST"); // a second edit inside the window restarts it
      await act(async () => { vi.advanceTimersByTime(399); });
      expect(mockListVehicles, "the second edit restarted the delay").toHaveBeenCalledTimes(1);
      await act(async () => { vi.advanceTimersByTime(1); });
      expect(mockListVehicles).toHaveBeenCalledTimes(2);
      expect(mockListVehicles).toHaveBeenNthCalledWith(2, { vin: "ZZZTEST", limit: 25 });
    } finally {
      vi.useRealTimers();
    }
  });

  it("?vin=MRDTEST seeds the filter and the first call carries it with limit 25", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList("/vehicles?vin=MRDTEST"); });
    expect(table().findTextFilter()!.findInput().getInputValue()).toBe("MRDTEST");
    expect(mockListVehicles).toHaveBeenNthCalledWith(1, { vin: "MRDTEST", limit: 25 });
  });

  it("typing filters after the debounce: ?vin= written (uppercased) and the list reloads", async () => {
    mockListVehicles
      .mockResolvedValueOnce({ kind: "ok", body: LIST_ALL })
      .mockResolvedValueOnce(page(ROWS.slice(3), 2, null));
    renderList();
    await waitFor(() => expect(mockListVehicles).toHaveBeenCalledTimes(1));
    await typeFilter("zzztest");
    // Not immediately: the call waits for the user to stop typing.
    expect(mockListVehicles).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(mockListVehicles).toHaveBeenCalledTimes(2), { timeout: 2000 });
    expect(mockListVehicles).toHaveBeenNthCalledWith(2, { vin: "ZZZTEST", limit: 25 });
    expect(locVin()).toBe("ZZZTEST");
    await waitFor(() => expect(vinLinks()).toEqual(ROWS.slice(3).map((r) => r.vin)));
    // The box keeps what the user typed.
    expect(table().findTextFilter()!.findInput().getInputValue()).toBe("zzztest");
  });

  it("the filter count reads all matches ('60 matches'), not the rows on the page", async () => {
    mockListVehicles.mockResolvedValue(PAGE1_OF_60);
    await act(async () => { renderList("/vehicles?vin=MRD"); });
    expect(table().findTextFilter()!.findResultsCount().getElement().textContent).toBe("60 matches");
  });

  it("the filter count is singular for one match ('1 match')", async () => {
    mockListVehicles.mockResolvedValue(page(ROWS.slice(0, 1), 1, null));
    await act(async () => { renderList("/vehicles?vin=MRDTEST0000000001"); });
    expect(table().findTextFilter()!.findResultsCount().getElement().textContent).toBe("1 match");
  });

  it("the filter writer drops `session` and keeps the other params", async () => {
    mockListVehicles
      .mockResolvedValueOnce({ kind: "ok", body: LIST_ZERO })
      .mockResolvedValueOnce({ kind: "ok", body: LIST_ALL });
    renderList("/vehicles?session=secret&foo=bar");
    await waitFor(() => expect(mockListVehicles).toHaveBeenCalledTimes(1));
    await typeFilter("ZZZTEST");
    await waitFor(() => expect(locVin()).toBe("ZZZTEST"), { timeout: 2000 });
    expect(screen.getByTestId("loc").getAttribute("data-search")).toBe("?foo=bar&vin=ZZZTEST");
  });

  it("in-place navigation to ?vin=B reloads page 1 with vin B and shows B in the box", async () => {
    mockListVehicles
      .mockResolvedValueOnce({ kind: "ok", body: LIST_ALL })
      .mockResolvedValueOnce({ kind: "ok", body: LIST_ZERO });
    const { navigate } = renderList("/vehicles?vin=A");
    await waitFor(() => expect(mockListVehicles).toHaveBeenNthCalledWith(1, { vin: "A", limit: 25 }));
    await act(async () => { navigate("/vehicles?vin=B"); });
    expect(mockListVehicles).toHaveBeenNthCalledWith(2, { vin: "B", limit: 25 });
    expect(table().findTextFilter()!.findInput().getInputValue()).toBe("B");
  });
});

// ---------------------------------------------------------------------------
// Pagination
// ---------------------------------------------------------------------------

describe("pagination", () => {
  it("first load asks the route for 25 rows and no token", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList(); });
    expect(mockListVehicles).toHaveBeenNthCalledWith(1, { limit: 25 });
  });

  it("page 1 with a next token: pages 1 and 2 numbered, next enabled, more pages after", async () => {
    mockListVehicles.mockResolvedValue(PAGE1_OF_60);
    await act(async () => { renderList(); });
    const p = pagination();
    expect(p.findPageNumbers().map((b) => b.getElement().textContent)).toEqual(["1", "2"]);
    expect(p.findCurrentPage().getElement().textContent).toBe("1");
    expect(p.findNextPageButton().isDisabled()).toBe(false);
    // Open end: 60 rows at 25 a page is 3 pages, only 2 are reachable yet.
    expect(p.getElement().textContent ?? "").toContain("...");
  });

  it("next page fetches page 2 with page 1's token and the filter, and replaces the rows", async () => {
    mockListVehicles
      .mockResolvedValueOnce(PAGE1_OF_60)
      .mockResolvedValueOnce(PAGE2_OF_60);
    await act(async () => { renderList("/vehicles?vin=MRD"); });
    expect(vinLinks()).toEqual(ROWS.slice(0, 2).map((r) => r.vin));
    await act(async () => { pagination().findNextPageButton().click(); });
    expect(mockListVehicles).toHaveBeenNthCalledWith(2, { vin: "MRD", limit: 25, pageToken: TOKEN_P2 });
    await waitFor(() => expect(vinLinks()).toEqual(ROWS.slice(2, 4).map((r) => r.vin)));
    expect(pagination().findCurrentPage().getElement().textContent).toBe("2");
    expect(pagination().findPageNumbers().map((b) => b.getElement().textContent)).toEqual(["1", "2", "3"]);
  });

  it("going back to page 1 reloads it without a token", async () => {
    mockListVehicles
      .mockResolvedValueOnce(PAGE1_OF_60)
      .mockResolvedValueOnce(PAGE2_OF_60)
      .mockResolvedValueOnce(PAGE1_OF_60);
    await act(async () => { renderList(); });
    await act(async () => { pagination().findNextPageButton().click(); });
    await waitFor(() => expect(pagination().findCurrentPage().getElement().textContent).toBe("2"));
    await act(async () => { pagination().findPageNumberByIndex(1)!.click(); });
    expect(mockListVehicles).toHaveBeenNthCalledWith(3, { limit: 25 });
    await waitFor(() => expect(vinLinks()).toEqual(ROWS.slice(0, 2).map((r) => r.vin)));
  });

  it("the last page (no next token) disables next and shows no more pages", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList(); });
    const p = pagination();
    expect(p.findPageNumbers().map((b) => b.getElement().textContent)).toEqual(["1"]);
    expect(p.findNextPageButton().isDisabled()).toBe(true);
    expect(p.getElement().textContent ?? "").not.toContain("...");
  });

  it("a revisited page that is now the last drops the pages after it", async () => {
    mockListVehicles
      .mockResolvedValueOnce(PAGE1_OF_60)
      .mockResolvedValueOnce(PAGE2_OF_60)
      .mockResolvedValueOnce(page(ROWS.slice(4), 60, null)) // page 3: the end
      .mockResolvedValueOnce(page(ROWS.slice(2, 4), 27, null)); // page 2 again: now the end
    await act(async () => { renderList(); });
    await act(async () => { pagination().findNextPageButton().click(); });
    await act(async () => { pagination().findNextPageButton().click(); });
    await waitFor(() => expect(pagination().findCurrentPage().getElement().textContent).toBe("3"));
    await act(async () => { pagination().findPageNumberByIndex(2)!.click(); });
    expect(mockListVehicles).toHaveBeenNthCalledWith(4, { limit: 25, pageToken: TOKEN_P2 });
    await waitFor(() => expect(pagination().findPageNumbers().map((b) => b.getElement().textContent)).toEqual(["1", "2"]));
    expect(pagination().findNextPageButton().isDisabled()).toBe(true);
  });

  it("the header counter reads '(1-2 of 60 total)' on page 1 and '(26-27 of 60 total)' on page 2", async () => {
    mockListVehicles
      .mockResolvedValueOnce(PAGE1_OF_60)
      .mockResolvedValueOnce(PAGE2_OF_60);
    await act(async () => { renderList(); });
    expect(headerCounter()).toBe("(1-2 of 60 total)");
    await act(async () => { pagination().findNextPageButton().click(); });
    await waitFor(() => expect(headerCounter()).toBe("(26-27 of 60 total)"));
  });

  it("the header counter reads '(0)' when nothing matches", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ZERO });
    await act(async () => { renderList("/vehicles?vin=XXX"); });
    expect(headerCounter()).toBe("(0)");
  });
});

// ---------------------------------------------------------------------------
// Preferences: page size and columns
// ---------------------------------------------------------------------------

describe("preferences", () => {
  it("page sizes are 25, 50 and 100", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList(); });
    const modal = await openPreferences();
    const labels = modal.findPageSizePreference()!.findOptions().map((o) => o.findLabel().getElement().textContent);
    expect(labels).toEqual(["25", "50", "100"]);
  });

  it("choosing 50 reloads page 1 with limit 50 and the filter", async () => {
    mockListVehicles
      .mockResolvedValueOnce(PAGE1_OF_60)
      .mockResolvedValueOnce(PAGE2_OF_60)
      .mockResolvedValueOnce(page(ROWS.slice(0, 4), 60, TOKEN_P2));
    await act(async () => { renderList("/vehicles?vin=MRD"); });
    await act(async () => { pagination().findNextPageButton().click(); });
    await waitFor(() => expect(pagination().findCurrentPage().getElement().textContent).toBe("2"));
    const modal = await openPreferences();
    await act(async () => { modal.findPageSizePreference()!.findOptions()[1].findNativeInput().click(); });
    await act(async () => { modal.findConfirmButton()!.click(); });
    expect(mockListVehicles).toHaveBeenNthCalledWith(3, { vin: "MRD", limit: 50 });
    await waitFor(() => expect(pagination().findCurrentPage().getElement().textContent).toBe("1"));
    // Tokens from the 25-row pages are dropped: 60 at 50 a page = pages 1 and 2 only.
    expect(pagination().findPageNumbers().map((b) => b.getElement().textContent)).toEqual(["1", "2"]);
    expect(headerCounter()).toBe("(1-4 of 60 total)");
  });

  it("the column chooser lists exactly the table's columns, VIN always shown", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList(); });
    const modal = await openPreferences();
    const options = modal.findContentDisplayPreference()!.findOptions();
    expect(options.map((o) => o.findLabel().getElement().textContent)).toEqual([
      "VIN", "Make", "Model", "Model year", "Usage", "Connection", "Connection status",
    ]);
    expect(options[0].findVisibilityToggle().findNativeInput().getElement().disabled).toBe(true);
  });

  it("hiding Make removes the Make column", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList(); });
    const modal = await openPreferences();
    const make = modal.findContentDisplayPreference()!.findOptions()[1];
    await act(async () => { make.findVisibilityToggle().findNativeInput().click(); });
    await act(async () => { modal.findConfirmButton()!.click(); });
    expect(screen.queryByRole("columnheader", { name: "Make" })).toBeNull();
    expect(screen.getByRole("columnheader", { name: "Model" })).toBeTruthy();
  });

  const LABELS = ["Make", "Model", "Model year", "Usage", "Connection", "Connection status"];
  it.each(LABELS)("hiding %s removes exactly that column", async (label) => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList(); });
    const modal = await openPreferences();
    const option = modal.findContentDisplayPreference()!.findOptions()
      .find((o) => o.findLabel().getElement().textContent === label)!;
    await act(async () => { option.findVisibilityToggle().findNativeInput().click(); });
    await act(async () => { modal.findConfirmButton()!.click(); });
    const headers = screen.getAllByRole("columnheader").map((h) => h.textContent?.trim() ?? "");
    expect(headers).toEqual(["VIN", ...LABELS].filter((l) => l !== label));
  });
});

// ---------------------------------------------------------------------------
// States inside the table
// ---------------------------------------------------------------------------

describe("states inside the table", () => {
  it("loading: the table shows 'Loading vehicles'", async () => {
    let resolve!: (v: { kind: "ok"; body: VehicleListBody }) => void;
    mockListVehicles.mockReturnValue(new Promise((res) => { resolve = res; }));
    await act(async () => { renderList(); });
    expect(table().findLoadingText()?.getElement().textContent).toBe("Loading vehicles");
    await act(async () => { resolve({ kind: "ok", body: LIST_ZERO }); });
  });

  it("no filter and no rows: 'No vehicles', no Clear filter", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ZERO });
    await act(async () => { renderList(); });
    const empty = table().findEmptySlot()!.getElement();
    expect(empty.textContent).toContain("No vehicles");
    expect(screen.queryByRole("button", { name: "Clear filter" })).toBeNull();
  });

  it("a filter matching nothing: 'No matches' + Clear filter, which clears ?vin= and reloads", async () => {
    mockListVehicles
      .mockResolvedValueOnce({ kind: "ok", body: LIST_ZERO })
      .mockResolvedValueOnce({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList("/vehicles?vin=XXX"); });
    expect(table().findEmptySlot()!.getElement().textContent).toContain("No matches");
    await act(async () => { screen.getByRole("button", { name: "Clear filter" }).click(); });
    expect(locVin()).toBe("");
    expect(mockListVehicles).toHaveBeenNthCalledWith(2, { limit: 25 });
    expect(table().findTextFilter()!.findInput().getInputValue()).toBe("");
  });

  it("error: 'Couldn't load vehicles' inside the table; Retry repeats the call", async () => {
    mockListVehicles
      .mockResolvedValueOnce({ kind: "error", status: 503, message: "Vehicle list unavailable" })
      .mockResolvedValueOnce({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList("/vehicles?vin=MRDTEST"); });
    const err = screen.getByTestId("vehicles-list-error");
    expect(table().findEmptySlot()!.getElement().contains(err)).toBe(true);
    expect(err.textContent).toContain("Couldn't load vehicles");
    await act(async () => { screen.getByRole("button", { name: "Retry" }).click(); });
    expect(mockListVehicles).toHaveBeenNthCalledWith(2, { vin: "MRDTEST", limit: 25 });
    await waitFor(() => expect(vinLinks().length).toBe(5));
  });

  it("a failed page 2 (503): Retry refetches page 2 with its token", async () => {
    mockListVehicles
      .mockResolvedValueOnce(PAGE1_OF_60)
      .mockResolvedValueOnce({ kind: "error", status: 503, message: "Vehicle list unavailable" })
      .mockResolvedValueOnce(PAGE2_OF_60);
    await act(async () => { renderList(); });
    await act(async () => { pagination().findNextPageButton().click(); });
    await waitFor(() => expect(screen.getByTestId("vehicles-list-error")).toBeTruthy());
    await act(async () => { screen.getByRole("button", { name: "Retry" }).click(); });
    expect(mockListVehicles).toHaveBeenNthCalledWith(3, { limit: 25, pageToken: TOKEN_P2 });
  });

  it("a rejected page token (400): Retry starts again from page 1", async () => {
    mockListVehicles
      .mockResolvedValueOnce(PAGE1_OF_60)
      .mockResolvedValueOnce({ kind: "error", status: 400, message: "Invalid pageToken" })
      .mockResolvedValueOnce(PAGE1_OF_60);
    await act(async () => { renderList(); });
    await act(async () => { pagination().findNextPageButton().click(); });
    await waitFor(() => expect(screen.getByTestId("vehicles-list-error")).toBeTruthy());
    await act(async () => { screen.getByRole("button", { name: "Retry" }).click(); });
    expect(mockListVehicles).toHaveBeenNthCalledWith(3, { limit: 25 });
    await waitFor(() => expect(pagination().findCurrentPage().getElement().textContent).toBe("1"));
  });

  it("not configured: the message sits inside the table", async () => {
    mockListVehicles.mockResolvedValue({ kind: "not_configured" });
    await act(async () => { renderList(); });
    const nc = screen.getByTestId("vehicles-list-not-configured");
    expect(table().findEmptySlot()!.getElement().contains(nc)).toBe(true);
    expect(nc.textContent).toContain("The vehicle record service isn't configured for this portal");
  });

  it("invalid ?vin=: validation message, no call, no rows, no empty/no-match copy; filter still editable", async () => {
    await act(async () => { renderList("/vehicles?vin=BAD!"); });
    expect(mockListVehicles).not.toHaveBeenCalled();
    expect(screen.getByText("Enter up to 17 VIN characters (letters except I, O and Q, and digits)")).toBeTruthy();
    expect(screen.queryByText(/No matches/)).toBeNull();
    expect(screen.queryByText(/No vehicles/)).toBeNull();
    expect(vinLinks()).toEqual([]);
    expect(table().findTextFilter()!.findInput().getInputValue()).toBe("BAD!");
  });

  it("typing invalid text shows the validation message and makes no call", async () => {
    mockListVehicles.mockResolvedValueOnce({ kind: "ok", body: LIST_ALL });
    renderList();
    await waitFor(() => expect(vinLinks().length).toBe(5));
    await typeFilter("AB-C");
    await waitFor(() => expect(screen.getByText(/Enter up to 17 VIN characters/)).toBeTruthy(), { timeout: 2000 });
    expect(mockListVehicles).toHaveBeenCalledTimes(1);
    expect(vinLinks()).toEqual([]);
  });
});

// ---------------------------------------------------------------------------
// Stale responses are discarded
// ---------------------------------------------------------------------------

describe("stale responses are discarded", () => {
  it("a page-2 response landing after a newer filter does not show", async () => {
    let resolvePage2!: (v: { kind: "ok"; body: VehicleListBody }) => void;
    mockListVehicles
      .mockResolvedValueOnce(PAGE1_OF_60)
      .mockReturnValueOnce(new Promise((res) => { resolvePage2 = res; }))
      .mockResolvedValueOnce({ kind: "ok", body: LIST_ZERO });
    const { navigate } = renderList();
    await waitFor(() => expect(vinLinks().length).toBe(2));
    await act(async () => { pagination().findNextPageButton().click(); });
    await act(async () => { navigate("/vehicles?vin=ZZZ"); });
    await act(async () => { resolvePage2(PAGE2_OF_60); });
    expect(vinLinks()).toEqual([]);
    expect(table().findEmptySlot()!.getElement().textContent).toContain("No matches");
    expect(pagination().findCurrentPage().getElement().textContent).toBe("1");
  });

  it("two searches: the first resolving last does not show", async () => {
    let resolveFirst!: (v: { kind: "ok"; body: VehicleListBody }) => void;
    mockListVehicles
      .mockReturnValueOnce(new Promise((res) => { resolveFirst = res; }))
      .mockResolvedValueOnce({ kind: "ok", body: LIST_ZERO });
    const { navigate } = renderList("/vehicles?vin=MRDTEST");
    await waitFor(() => expect(mockListVehicles).toHaveBeenCalledTimes(1));
    await act(async () => { navigate("/vehicles?vin=ZZZ"); });
    await waitFor(() => expect(mockListVehicles).toHaveBeenCalledTimes(2));
    await act(async () => { resolveFirst(page(ROWS.slice(0, 2), 2, null)); });
    expect(vinLinks()).toEqual([]);
    expect(table().findTextFilter()!.findInput().getInputValue()).toBe("ZZZ");
  });

  it("an in-flight load does not land after moving to an invalid ?vin=", async () => {
    let resolveLoad!: (v: { kind: "ok"; body: VehicleListBody }) => void;
    mockListVehicles.mockReturnValueOnce(new Promise((res) => { resolveLoad = res; }));
    const { navigate } = renderList();
    await waitFor(() => expect(mockListVehicles).toHaveBeenCalledTimes(1));
    await act(async () => { navigate("/vehicles?vin=AB-C"); });
    await act(async () => { resolveLoad({ kind: "ok", body: LIST_ALL }); });
    expect(vinLinks()).toEqual([]);
    expect(screen.getByText(/Enter up to 17 VIN characters/)).toBeTruthy();
    expect(mockListVehicles).toHaveBeenCalledTimes(1);
  });
});

// ---------------------------------------------------------------------------
// Columns, rows and links
// ---------------------------------------------------------------------------

describe("columns and rows", () => {
  it("renders VIN, Make, Model, Model year, Usage, Connection columns", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList(); });
    for (const col of ["VIN", "Make", "Model", "Model year", "Usage", "Connection"]) {
      expect(screen.getByRole("columnheader", { name: col }), `column "${col}"`).toBeTruthy();
    }
  });

  it("each VIN is a link to /vehicles/<vin>, in the route's order", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList(); });
    expect(vinLinks()).toEqual(ROWS.map((r) => r.vin));
    for (const row of ROWS) {
      expect(screen.getByRole("link", { name: row.vin! }).getAttribute("href")).toBe(`/vehicles/${row.vin}`);
    }
  });

  it("row 0 (Rental/Onboard) and row 4 (Delivery/Cloud feed) cells match their columns", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList(); });
    const headerNames = screen.getAllByRole("columnheader").map((h) => h.textContent?.trim() ?? "");
    const colIndex = (name: string): number => {
      const i = headerNames.indexOf(name);
      expect(i, `column "${name}" must exist`).toBeGreaterThanOrEqual(0);
      return i;
    };
    const cell = (vin: string, col: string) =>
      (screen.getByRole("link", { name: vin }).closest("tr") as HTMLTableRowElement).cells[colIndex(col)]
        ?.textContent?.trim();
    expect(cell("MRDTEST0000000001", "Make")).toBe("Meridian");
    expect(cell("MRDTEST0000000001", "Model")).toBe("Azimuth");
    expect(cell("MRDTEST0000000001", "Model year")).toBe("2024");
    expect(cell("MRDTEST0000000001", "Usage")).toBe("Rental");
    expect(cell("MRDTEST0000000001", "Connection")).toBe("Onboard device");
    expect(cell("ZZZTEST0000000005", "Model")).toBe("Courier");
    expect(cell("ZZZTEST0000000005", "Model year")).toBe("2023");
    expect(cell("ZZZTEST0000000005", "Usage")).toBe("Delivery");
    expect(cell("ZZZTEST0000000005", "Connection")).toBe("Carmaker cloud feed");
  });
});

// ---------------------------------------------------------------------------
// Nav section order — Vehicles first (spec G8-D13)
// ---------------------------------------------------------------------------

describe("nav section order — Vehicles is the first link (spec G8-D13)", () => {
  it("the first nav section is vehicles", async () => {
    const { getNavSections } = await import("../../../../screenRegistry");
    expect(getNavSections()[0].section).toBe("vehicles");
  });
});

// ---------------------------------------------------------------------------
// Connection status column and ?connection= filter (Command Center spec § D7, answer 1)
// ---------------------------------------------------------------------------

describe("connection status column and filter", () => {
  function rowsWith(connections: readonly (string | null)[]): VehicleListRow[] {
    return ROWS.slice(0, connections.length).map((r, i) => ({
      ...r,
      connection: connections[i] as VehicleListRow["connection"],
    }));
  }

  function connectionSelect() {
    const s = createWrapper().findSelect('[data-testid="vehicles-list-connection-filter"]');
    expect(s, "the Connection filter Select must be rendered").not.toBeNull();
    return s!;
  }

  it("the Connection status column names each value in words", async () => {
    mockListVehicles.mockResolvedValue(
      page(rowsWith(["connected", "offline", "silent_24h", "never", null]), 5, null),
    );
    await act(async () => { renderList(); });
    const headerNames = screen.getAllByRole("columnheader").map((h) => h.textContent?.trim() ?? "");
    const i = headerNames.indexOf("Connection status");
    expect(i, "Connection status column").toBeGreaterThanOrEqual(0);
    const cellOf = (vin: string) =>
      (screen.getByRole("link", { name: vin }).closest("tr") as HTMLTableRowElement).cells[i]
        ?.textContent?.trim();
    expect(cellOf("MRDTEST0000000001")).toBe("Connected");
    expect(cellOf("MRDTEST0000000002")).toBe("Offline");
    expect(cellOf("MRDTEST0000000003")).toBe("Silent over 24 h");
    expect(cellOf("ZZZTEST0000000004")).toBe("Never connected");
    expect(cellOf("ZZZTEST0000000005")).toBe("—");
  });

  it("?connection=silent_24h from the URL reaches the route and shows selected", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList("/vehicles?connection=silent_24h"); });
    expect(mockListVehicles).toHaveBeenNthCalledWith(1, { connection: "silent_24h", limit: 25 });
    expect(connectionSelect().findTrigger().getElement().textContent).toContain("Silent over 24 h");
  });

  it("an unknown ?connection= value is not sent and the filter shows All", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList("/vehicles?connection=bogus"); });
    expect(mockListVehicles).toHaveBeenNthCalledWith(1, { limit: 25 });
    expect(connectionSelect().findTrigger().getElement().textContent).toContain("All");
  });

  it("choosing a value writes ?connection=, keeps ?vin=, and reloads page 1", async () => {
    mockListVehicles.mockResolvedValueOnce(PAGE1_OF_60).mockResolvedValueOnce(PAGE2_OF_60)
      .mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList("/vehicles?vin=MRD"); });
    await act(async () => { pagination().findNextPageButton().click(); });
    expect(mockListVehicles).toHaveBeenNthCalledWith(2, { vin: "MRD", limit: 25, pageToken: TOKEN_P2 });
    const sel = connectionSelect();
    await act(async () => { sel.openDropdown(); });
    await act(async () => { sel.selectOptionByValue("offline"); });
    await waitFor(() => expect(mockListVehicles).toHaveBeenCalledTimes(3));
    expect(mockListVehicles).toHaveBeenNthCalledWith(3, { vin: "MRD", connection: "offline", limit: 25 });
    const search = screen.getByTestId("loc").getAttribute("data-search") ?? "";
    expect(new URLSearchParams(search).get("connection")).toBe("offline");
    expect(new URLSearchParams(search).get("vin")).toBe("MRD");
    expect(pagination().findCurrentPage().getElement().textContent).toBe("1");
  });

  it("choosing All removes ?connection= and stops sending it", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList("/vehicles?connection=never"); });
    const sel = connectionSelect();
    await act(async () => { sel.openDropdown(); });
    await act(async () => { sel.selectOptionByValue("all"); });
    await waitFor(() => expect(mockListVehicles).toHaveBeenCalledTimes(2));
    expect(mockListVehicles).toHaveBeenNthCalledWith(2, { limit: 25 });
    expect(screen.getByTestId("loc").getAttribute("data-search") ?? "").not.toContain("connection");
  });
});

describe("connection filter layout (p426)", () => {
  // p409's shots showed the inline label "Connection" breaking mid-word: in the horizontal
  // SpaceBetween the Select shrank to its content. A minWidth wrapper keeps it on one line.
  it("the connection Select sits in a wrapper at least 260 px wide", async () => {
    mockListVehicles.mockResolvedValue({ kind: "ok", body: LIST_ALL });
    await act(async () => { renderList(); });
    const wrap = screen.getByTestId("vehicles-list-connection-filter-wrap");
    expect(parseInt(wrap.style.minWidth, 10)).toBeGreaterThanOrEqual(260);
    expect(wrap.querySelector('[data-testid="vehicles-list-connection-filter"]')).not.toBeNull();
  });
});
