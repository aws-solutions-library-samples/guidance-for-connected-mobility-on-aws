// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * FaultPatternsView tests — live screen (stage D task 8.3b)
 *
 * Renders from contract JSON bodies (client module mocked).
 * One test per state: loading, unavailable, error, ok.
 * No write controls on list view.
 * Fit rules: wrapLines present, ≤ 7 columns.
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Mock the client before importing the component — keep real collectAll.
vi.mock("../../../../api/populationClient", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../../api/populationClient")>();
  return {
    ...actual,
    getPatterns: vi.fn(),
  };
});

import { getPatterns } from "../../../../api/populationClient";
import FaultPatternsView from "../FaultPatternsView";
import CONTRACT from "../../../../api/__fixtures__/population-contract.json";
import { getTableFit } from "../../tableTestHelpers";

const mockGetPatterns = vi.mocked(getPatterns);

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderView() {
  return render(
    <MemoryRouter initialEntries={["/diagnostics/fault-patterns"]}>
      <Routes>
        <Route path="/diagnostics/fault-patterns" element={<FaultPatternsView />} />
        <Route path="/diagnostics/fault-patterns/:patternId" element={<div data-testid="detail-page" />} />
      </Routes>
    </MemoryRouter>,
  );
}

// ── Settle marker ─────────────────────────────────────────────────────────────

describe("settle marker", () => {
  beforeEach(() => {
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
  });

  it("renders the screen's settleMarker", async () => {
    renderView();
    const marker = await screen.findByTestId("fault-patterns-settle-marker");
    expect(marker.textContent).toContain("cs-settle-fault-patterns-signature-table");
  });
});

// ── Loading state ─────────────────────────────────────────────────────────────

describe("loading state", () => {
  it("shows loading indicator while fetch is in flight", () => {
    mockGetPatterns.mockReturnValue(new Promise(() => undefined));
    renderView();
    expect(screen.getByTestId("fault-patterns-loading")).toBeTruthy();
  });
});

// ── Unavailable state ─────────────────────────────────────────────────────────

describe("unavailable state", () => {
  it("shows unavailable alert when server returns data=null", async () => {
    mockGetPatterns.mockResolvedValue({
      kind: "unavailable",
      reason: "not_computed",
      lastComputedAt: null,
    });
    renderView();
    const alert = await screen.findByTestId("fault-patterns-unavailable");
    expect(alert.textContent).toMatch(/unavailable/i);
  });

  it("shows last computed date when provided", async () => {
    mockGetPatterns.mockResolvedValue({
      kind: "unavailable",
      reason: "stale",
      lastComputedAt: "2026-10-01T00:00:00Z",
    });
    renderView();
    await screen.findByTestId("fault-patterns-unavailable");
    expect(screen.getByTestId("fault-patterns-unavailable").textContent).toContain(
      "2026-10-01T00:00:00Z",
    );
  });

  it("shows unavailable when endpoint is not configured", async () => {
    mockGetPatterns.mockResolvedValue({ kind: "not_configured" });
    renderView();
    await screen.findByTestId("fault-patterns-unavailable");
  });
});

// ── Error state ───────────────────────────────────────────────────────────────

describe("error state", () => {
  it("shows server message verbatim in error alert", async () => {
    mockGetPatterns.mockResolvedValue({
      kind: "error",
      status: 500,
      message: "Internal server error from test",
    });
    renderView();
    const alert = await screen.findByTestId("fault-patterns-error");
    expect(alert.textContent).toContain("Internal server error from test");
  });
});

// ── C-W1: filter row stays mounted outside status branches ───────────────────

describe("C-W1: filter row mounted outside status branches", () => {
  it("fp-plant-filter is in the DOM in the error state (not gated by status===ok)", async () => {
    mockGetPatterns.mockResolvedValue({
      kind: "error",
      status: 500,
      message: "Server error for W1 test",
    });
    renderView();
    await screen.findByTestId("fault-patterns-error");
    expect(document.querySelector('[data-testid="fp-plant-filter"]')).not.toBeNull();
  });

  it("code family: typing lowercase sends upper-cased param after debounce", async () => {
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
    renderView();
    // Wait for initial load so facets are populated
    await screen.findByTestId("fault-patterns-table");
    mockGetPatterns.mockClear();
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
    const inputWrapper = document.querySelector('[data-testid="fp-code-family-filter"]') as Element;
    const inputEl = (inputWrapper.querySelector("input") ?? inputWrapper) as HTMLElement;
    const user = userEvent.setup();
    await user.type(inputEl, "p0aa");
    // debounce fires within 300 ms; waitFor timeout is 1000 ms
    await waitFor(() => {
      expect(mockGetPatterns).toHaveBeenCalledWith(
        expect.objectContaining({ codeFamily: "P0AA" }),
      );
    });
  });

  it("code family: a value the backend rejects (dash, 9 characters) is never sent (cycle 3 c-W1, c-M1)", async () => {
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
    renderView();
    await screen.findByTestId("fault-patterns-table");
    const inputWrapper = document.querySelector('[data-testid="fp-code-family-filter"]') as Element;
    const inputEl = (inputWrapper.querySelector("input") ?? inputWrapper) as HTMLElement;
    const user = userEvent.setup();
    const sentCodeFamilies = () =>
      mockGetPatterns.mock.calls
        .map((c) => (c[0] as Record<string, unknown> | undefined)?.codeFamily)
        .filter((v) => v !== undefined);
    for (const bad of ["p0-aa", "P0AA12345"]) {
      mockGetPatterns.mockClear();
      await user.clear(inputEl);
      await user.type(inputEl, bad);
      await new Promise((r) => setTimeout(r, 600)); // twice the 300 ms debounce
      expect(sentCodeFamilies()).toEqual([]);
    }
    // Control: the same input path does send a valid value, so the waits above weren't too short.
    mockGetPatterns.mockClear();
    await user.clear(inputEl);
    await user.type(inputEl, "p0aa");
    await waitFor(() => {
      expect(sentCodeFamilies()).toContain("P0AA");
    });
  });
});



describe("ok state — data", () => {
  beforeEach(() => {
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
  });

  it("renders the table", async () => {
    renderView();
    await screen.findByTestId("fault-patterns-table");
  });

  it("renders code family from contract body", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("P0AA")).toBeTruthy();
    });
  });

  it("renders the top cause as a readable dimension and value", async () => {
    renderView();
    await waitFor(() => {
      const cells = screen.getAllByText("Supplier lot: SUP-B/L-2024-07-CGA");
      expect(cells.length).toBeGreaterThan(0);
    });
  });

  it("renders affected vehicle count", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("42")).toBeTruthy();
    });
  });
});

// ── No write controls ─────────────────────────────────────────────────────────

describe("no write controls on list view", () => {
  beforeEach(() => {
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
  });

  it("does not render an Investigate button on the list", async () => {
    renderView();
    await screen.findByTestId("fault-patterns-table");
    expect(screen.queryByTestId("fp-detail-investigate-btn")).toBeNull();
  });
});

// ── Row click navigation ──────────────────────────────────────────────────────

describe("row click navigates to detail", () => {
  beforeEach(() => {
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
  });

  it("clicking a row navigates to /diagnostics/fault-patterns/:patternId", async () => {
    renderView();
    await screen.findByTestId("fault-patterns-table");
    const cell = await screen.findByText("P0AA");
    await userEvent.click(cell);
    await screen.findByTestId("detail-page");
  });
});

// ── Fit rules ─────────────────────────────────────────────────────────────────

describe("fit rules", () => {
  beforeEach(() => {
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
  });

  it("table has wrapLines and ≤ 7 columns", async () => {
    renderView();
    const { columnCount, wrapLines } = await getTableFit("fault-patterns-table");
    expect(wrapLines).toBe(true);
    expect(columnCount).toBeLessThanOrEqual(7);
  });
});


// ── C-W6 (FP half): each filter param reaches the request (MC2 guard) ────────

describe("C-W6 FP: server-side filter params reach getPatterns (MC2 guard)", () => {
  async function waitForOk() {
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
    renderView();
    await screen.findByTestId("fault-patterns-table");
    mockGetPatterns.mockClear();
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
  }

  async function clickSelect(testId: string, label: string) {
    const wrapper = document.querySelector(`[data-testid="${testId}"]`) as Element;
    const trigger = wrapper.querySelector("button") ?? wrapper;
    await userEvent.click(trigger as Element);
    await userEvent.click(screen.getByText(label));
  }

  it("plant filter sends plant param (MC2: renaming to supplierId must fail this)", async () => {
    await waitForOk();
    await clickSelect("fp-plant-filter", "CGA");
    await waitFor(() => {
      expect(mockGetPatterns).toHaveBeenCalledWith(
        expect.objectContaining({ plant: "CGA" }),
      );
    });
  });

  it("supplierId filter sends supplierId param", async () => {
    await waitForOk();
    await clickSelect("fp-supplier-filter", "SUP-B");
    await waitFor(() => {
      expect(mockGetPatterns).toHaveBeenCalledWith(
        expect.objectContaining({ supplierId: "SUP-B" }),
      );
    });
  });

  it("modelYear filter sends modelYear param", async () => {
    await waitForOk();
    await clickSelect("fp-model-year-filter", "2024");
    await waitFor(() => {
      expect(mockGetPatterns).toHaveBeenCalledWith(
        expect.objectContaining({ modelYear: "2024" }),
      );
    });
  });

  it("codeFamily filter sends codeFamily param after debounce", async () => {
    await waitForOk();
    const inputWrapper = document.querySelector('[data-testid="fp-code-family-filter"]') as Element;
    const inputEl = (inputWrapper.querySelector("input") ?? inputWrapper) as HTMLElement;
    const user = userEvent.setup();
    await user.type(inputEl, "P0AA");
    await waitFor(() => {
      expect(mockGetPatterns).toHaveBeenCalledWith(
        expect.objectContaining({ codeFamily: "P0AA" }),
      );
    });
  });
});



describe("C-W6: fault-pattern filters use server params from facets", () => {
  beforeEach(() => {
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
  });

  it("model filter Select renders and selecting a value calls getPatterns with model param", async () => {
    renderView();
    await screen.findByTestId("fault-patterns-table");
    const selectWrapper = document.querySelector('[data-testid="fp-model-filter"]');
    expect(selectWrapper).not.toBeNull();
    const trigger = selectWrapper?.querySelector("button") ?? selectWrapper;
    mockGetPatterns.mockClear();
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
    await userEvent.click(trigger as Element);
    await userEvent.click(screen.getByText("Azimuth"));
    await waitFor(() => {
      expect(mockGetPatterns).toHaveBeenCalledWith(
        expect.objectContaining({ model: "Azimuth" }),
      );
    });
  });

  it("code family Input renders", async () => {
    renderView();
    await screen.findByTestId("fault-patterns-table");
    expect(document.querySelector('[data-testid="fp-code-family-filter"]')).not.toBeNull();
  });
});

// ── C-W10 / M-c7: rendered column headers ≤ 7, wrapLines present ─────────────

describe("M-c7 fix: rendered column header count (C-W10)", () => {
  beforeEach(() => {
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
  });

  it("fault-patterns table renders exactly 6 column headers in the DOM (no extras)", async () => {
    const { container } = renderView();
    await screen.findByTestId("fault-patterns-table");
    // Cloudscape doesn't add data-column-id; use plain th count
    const headers = container.querySelectorAll("th");
    expect(headers.length).toBeGreaterThan(0);
    // 6 declared columns; M-c7 mutant adds 2 → 8; this catches the mutant
    expect(headers.length).toBe(6);
  });
});


// ── C-W9: collectAll follows nextPageToken ────────────────────────────────────

describe("C-W9: fault-patterns list follows nextPageToken", () => {
  it("renders items from both pages when nextPageToken is present on page 1", async () => {
    // Page 1: one item, non-null nextPageToken
    // Page 2: one different item, nextPageToken null
    const PAGE1 = {
      data: [{ ...CONTRACT.patterns_ok.body.data[0], codeFamily: "P0AA-PAGE1" }],
      nextPageToken: "token-p2",
      computedAt: "2026-10-05T01:00:00Z",
      facets: CONTRACT.patterns_ok.body.facets,
    };
    const PAGE2 = {
      data: [{ ...CONTRACT.patterns_ok.body.data[0], codeFamily: "P0BB-PAGE2" }],
      nextPageToken: null,
      computedAt: "2026-10-05T01:00:00Z",
      facets: CONTRACT.patterns_ok.body.facets,
    };
    mockGetPatterns
      .mockResolvedValueOnce({ kind: "ok", body: PAGE1 as never })
      .mockResolvedValueOnce({ kind: "ok", body: PAGE2 as never });
    renderView();
    await screen.findByTestId("fault-patterns-table");
    // Both pages must be rendered (fails on broken code that only shows page 1)
    await waitFor(() => {
      expect(screen.getByText("P0AA-PAGE1")).toBeTruthy();
      expect(screen.getByText("P0BB-PAGE2")).toBeTruthy();
    });
  });
});


// ── C-W9 (rev1): truncated flag — ≥ counter and info alert ───────────────────

describe("C-W9 (rev1): truncated flag — ≥ counter and info alert", () => {
  it("shows ≥ counter and info alert when collectAll returns truncated=true", async () => {
    // Always return nextPageToken so real collectAll hits maxPages=10 and sets truncated=true
    mockGetPatterns.mockResolvedValue({
      kind: "ok",
      body: {
        data: [CONTRACT.patterns_ok.body.data[0] as never],
        nextPageToken: "always-more",
        computedAt: "2026-10-05T01:00:00Z",
        facets: CONTRACT.patterns_ok.body.facets,
      } as never,
    });
    renderView();
    const alert = await screen.findByTestId("fault-patterns-truncated");
    expect(alert.textContent).toContain("more exist");
    const header = await screen.findByTestId("fault-patterns-table-header");
    expect(header.textContent).toMatch(/≥/);
  });

  it("shows no ≥ and no truncated alert when not truncated", async () => {
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: CONTRACT.patterns_ok.body as never });
    renderView();
    await screen.findByTestId("fault-patterns-table");
    expect(screen.queryByTestId("fault-patterns-truncated")).toBeNull();
    expect(screen.getByTestId("fault-patterns-table-header").textContent).not.toMatch(/≥/);
  });
});

// ── C-W9 (rev1): later-page failure → error state, no table ──────────────────

describe("C-W9 (rev1): later-page failure → error state, no table", () => {
  it("sets error state when a page after the first fails, does not show table", async () => {
    const page1Body = {
      data: [CONTRACT.patterns_ok.body.data[0] as never],
      nextPageToken: "token-p2",
      computedAt: "2026-10-05T01:00:00Z",
      facets: CONTRACT.patterns_ok.body.facets,
    };
    mockGetPatterns
      .mockResolvedValueOnce({ kind: "ok", body: page1Body as never })
      .mockResolvedValue({ kind: "error", status: 503, message: "The rest of the list couldn't be loaded." });
    renderView();
    const alert = await screen.findByTestId("fault-patterns-error");
    expect(alert.textContent).toContain("The rest of the list couldn't be loaded.");
    expect(screen.queryByTestId("fault-patterns-table")).toBeNull();
  });
});

// ── Readable labels (issue 2026-11-10-cs-quality-screens-raw-keys-and-rates) ──

describe("readable top cause, ratio and trend", () => {
  const LIVE_PATTERNS = {
    data: [
      {
        patternId: "1475eb51ef302264", codeFamily: "P1B0",
        topCause: { cohortDimension: "supplier_lot", cohortValue: "SUP-B/DUI-L05-B", candidateRank: 1, rateRatio: 5.0625, pValue: 0.0000001 },
        vehiclesAffected: 31, vehiclesInService: 310, rate: 0.1, firstDetectedMonth: "2026-08-01", trend: "falling",
      },
      {
        patternId: "aa00bb11cc22dd33", codeFamily: "P0A7",
        topCause: { cohortDimension: "build_window_4m", cohortValue: "2024-12:2025-03", candidateRank: 1, rateRatio: 9.0, pValue: 0.001 },
        vehiclesAffected: 6, vehiclesInService: 370, rate: 0.0161, firstDetectedMonth: "2026-10-01", trend: "rising",
      },
    ],
    nextPageToken: null,
    computedAt: "2026-11-10T01:00:00+00:00",
  };

  beforeEach(() => {
    mockGetPatterns.mockResolvedValue({ kind: "ok", body: LIVE_PATTERNS as never });
  });

  it("shows the top cause's dimension as a label, never the key", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("Supplier lot: SUP-B/DUI-L05-B")).toBeTruthy();
      expect(screen.getByText("Build window (4 months): Dec 2024 – Mar 2025")).toBeTruthy();
    });
    const table = screen.getByTestId("fault-patterns-table");
    expect(table.textContent).not.toMatch(/supplier_lot|build_window_/);
  });

  it("shows the ratio to one decimal", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("5.1×")).toBeTruthy();
      expect(screen.getByText("9.0×")).toBeTruthy();
    });
  });

  it("shows the API's 'falling' trend as a status, not the raw word", async () => {
    renderView();
    const falling = await screen.findByTestId("fp-trend-falling");
    expect(falling.textContent).toContain("Falling");
    expect(screen.getByTestId("fault-patterns-table").textContent).not.toMatch(/falling/);
  });
});
