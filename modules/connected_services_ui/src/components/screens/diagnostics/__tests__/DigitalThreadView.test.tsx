// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * DigitalThreadView tests — live screen (stage D task 8.3e)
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

vi.mock("../../../../api/populationClient", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../../api/populationClient")>();
  return {
    ...actual,
    getThreads: vi.fn(),
  };
});

import { getThreads } from "../../../../api/populationClient";
import DigitalThreadView from "../DigitalThreadView";
import CONTRACT from "../../../../api/__fixtures__/population-contract.json";
import { getTableFit } from "../../tableTestHelpers";


const mockGetThreads = vi.mocked(getThreads);

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderView() {
  return render(
    <MemoryRouter initialEntries={["/diagnostics/digital-thread"]}>
      <Routes>
        <Route path="/diagnostics/digital-thread" element={<DigitalThreadView />} />
        <Route path="/diagnostics/digital-thread/:threadId" element={<div data-testid="detail-page" />} />
      </Routes>
    </MemoryRouter>,
  );
}

// ── Settle marker ─────────────────────────────────────────────────────────────

describe("settle marker", () => {
  beforeEach(() => {
    mockGetThreads.mockResolvedValue({ kind: "ok", body: CONTRACT.threads_ok.body as never });
  });

  it("renders the screen's settleMarker", async () => {
    renderView();
    const marker = await screen.findByTestId("digital-thread-settle-marker");
    expect(marker.textContent).toContain("cs-settle-digital-thread-decisions-table");
  });
});

// ── Loading state ─────────────────────────────────────────────────────────────

describe("loading state", () => {
  it("shows loading indicator while fetch is in flight", () => {
    mockGetThreads.mockReturnValue(new Promise(() => undefined));
    renderView();
    expect(screen.getByTestId("digital-thread-loading")).toBeTruthy();
  });
});

// ── Unavailable state ─────────────────────────────────────────────────────────

describe("unavailable state", () => {
  it("shows unavailable alert when server returns data=null", async () => {
    mockGetThreads.mockResolvedValue({
      kind: "unavailable",
      reason: "not_computed",
      lastComputedAt: null,
    });
    renderView();
    const alert = await screen.findByTestId("digital-thread-unavailable");
    expect(alert.textContent).toMatch(/unavailable/i);
  });

  it("shows last computed date when provided", async () => {
    mockGetThreads.mockResolvedValue({
      kind: "unavailable",
      reason: "stale",
      lastComputedAt: "2026-10-01T00:00:00Z",
    });
    renderView();
    await screen.findByTestId("digital-thread-unavailable");
    expect(screen.getByTestId("digital-thread-unavailable").textContent).toContain(
      "2026-10-01T00:00:00Z",
    );
  });

  it("shows unavailable when endpoint is not configured", async () => {
    mockGetThreads.mockResolvedValue({ kind: "not_configured" });
    renderView();
    await screen.findByTestId("digital-thread-unavailable");
  });
});

// ── Error state ───────────────────────────────────────────────────────────────

describe("error state", () => {
  it("shows server message verbatim in error alert", async () => {
    mockGetThreads.mockResolvedValue({
      kind: "error",
      status: 500,
      message: "Internal server error from test",
    });
    renderView();
    const alert = await screen.findByTestId("digital-thread-error");
    expect(alert.textContent).toContain("Internal server error from test");
  });
});

// ── OK state — data rendered ──────────────────────────────────────────────────

describe("ok state — data", () => {
  beforeEach(() => {
    mockGetThreads.mockResolvedValue({ kind: "ok", body: CONTRACT.threads_ok.body as never });
  });

  it("renders the table", async () => {
    renderView();
    await screen.findByTestId("digital-thread-table");
  });

  it("renders code family from contract body", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("P0AA")).toBeTruthy();
    });
  });

  it("renders cause as a readable dimension and value", async () => {
    renderView();
    await waitFor(() => {
      const cells = screen.getAllByText("Supplier lot: SUP-B/L-2024-07-CGA");
      expect(cells.length).toBeGreaterThan(0);
    });
    expect(document.body.textContent).not.toMatch(/supplier_lot/);
  });
});

// ── No write controls on list view ────────────────────────────────────────────

describe("no write controls on list view", () => {
  beforeEach(() => {
    mockGetThreads.mockResolvedValue({ kind: "ok", body: CONTRACT.threads_ok.body as never });
  });

  it("does not render an Issue button on the list", async () => {
    renderView();
    await screen.findByTestId("digital-thread-table");
    expect(screen.queryByTestId("dt-detail-issue-btn")).toBeNull();
  });
});

// ── Row click navigation ──────────────────────────────────────────────────────

describe("row click navigates to detail", () => {
  beforeEach(() => {
    mockGetThreads.mockResolvedValue({ kind: "ok", body: CONTRACT.threads_ok.body as never });
  });

  it("clicking a row navigates to /diagnostics/digital-thread/:threadId", async () => {
    renderView();
    await screen.findByTestId("digital-thread-table");
    const cell = await screen.findByText("P0AA");
    await userEvent.click(cell);
    await screen.findByTestId("detail-page");
  });
});

// ── Fit rules ─────────────────────────────────────────────────────────────────

describe("fit rules", () => {
  beforeEach(() => {
    mockGetThreads.mockResolvedValue({ kind: "ok", body: CONTRACT.threads_ok.body as never });
  });

  it("table has ≤ 7 columns", async () => {
    renderView();
    const { columnCount } = await getTableFit("digital-thread-table");
    expect(columnCount).toBeLessThanOrEqual(7);
  });
});


// ── C-W3: status options and filter always visible ────────────────────────────

describe("status filter uses correct backend values (C-W3)", () => {
  it("selecting Issued sends status=issued and does not show an error", async () => {
    mockGetThreads.mockResolvedValue({ kind: "ok", body: CONTRACT.threads_ok.body as never });
    renderView();
    await screen.findByTestId("digital-thread-table");
    // Select "Issued" — must be an option (fails if STATUS_OPTIONS lacks "issued")
    const selectWrapper = document.querySelector('[data-testid="digital-thread-status-filter"]');
    const trigger = selectWrapper?.querySelector("button") ?? selectWrapper;
    await userEvent.click(trigger as Element);
    const issuedOption = await screen.findByText("Issued");
    mockGetThreads.mockResolvedValue({ kind: "ok", body: CONTRACT.threads_ok.body as never });
    await userEvent.click(issuedOption);
    await waitFor(() => {
      expect(mockGetThreads).toHaveBeenCalledWith(
        expect.objectContaining({ status: "issued" }),
        expect.anything(),
      );
    });
  });

  it("filter is visible in the loading state (not inside ok branch)", async () => {
    // If the filter is inside {fetchStatus === "ok"} it unmounts on error/loading.
    // This test checks it's present before the fetch resolves.
    mockGetThreads.mockReturnValue(new Promise(() => undefined)); // never resolves
    renderView();
    // Initial status is loading — filter must still be present
    await screen.findByTestId("digital-thread-status-filter");
  });
});


// ── C-W9 (rev1): truncated flag — ≥ counter and info alert ───────────────────

describe("C-W9 (rev1): truncated flag — ≥ counter and info alert", () => {
  it("shows ≥ counter and info alert when collectAll returns truncated=true", async () => {
    // Always return nextPageToken → real collectAll hits maxPages=10 → truncated=true
    mockGetThreads.mockResolvedValue({
      kind: "ok",
      body: {
        data: [CONTRACT.threads_ok.body.data[0] as never],
        nextPageToken: "always-more",
        computedAt: "2026-10-05T01:00:00Z",
      } as never,
    });
    renderView();
    const alert = await screen.findByTestId("digital-thread-truncated");
    expect(alert.textContent).toContain("more exist");
    const header = await screen.findByTestId("digital-thread-table-header");
    expect(header.textContent).toMatch(/≥/);
  });

  it("shows no ≥ and no truncated alert when not truncated", async () => {
    mockGetThreads.mockResolvedValue({ kind: "ok", body: CONTRACT.threads_ok.body as never });
    renderView();
    await screen.findByTestId("digital-thread-table");
    expect(screen.queryByTestId("digital-thread-truncated")).toBeNull();
    expect(screen.getByTestId("digital-thread-table-header").textContent).not.toMatch(/≥/);
  });
});

// ── Decision, remedy and campaign in plain words (round 3, S11) ──────────────

describe("thread list: decision, remedy type and campaign in plain words", () => {
  beforeEach(() => {
    const row = CONTRACT.threads_ok.body.data[0];
    mockGetThreads.mockResolvedValue({
      kind: "ok",
      body: {
        ...CONTRACT.threads_ok.body,
        data: [{ ...row, decisionOutcome: "overridden", optionRemedyType: "hardware_recall", campaignType: "hardware_recall", campaignStatus: "draft" }],
      } as never,
    });
  });

  it("labels the row's decision, remedy and campaign", async () => {
    renderView();
    const table = await screen.findByTestId("digital-thread-table");
    await waitFor(() => {
      expect(table.textContent).toContain("Recommendation overridden");
    });
    expect(table.textContent).toContain("Hardware recall · Draft");
    expect(table.textContent).not.toMatch(/hardware_recall|·\s*draft/);
  });
});

// ── An approved software campaign keeps its status (issue 2026-11-12-cs-digital-thread-approval) ──

describe("thread list: o1's approved software campaign", () => {
  it("reads Software update · Approved in the Campaign column", async () => {
    const row = CONTRACT.threads_ok.body.data[0];
    mockGetThreads.mockResolvedValue({
      kind: "ok",
      body: {
        ...CONTRACT.threads_ok.body,
        data: [{ ...row, status: "issued", optionRemedyType: "software_update",
                 campaignType: "software_update", campaignStatus: "approved" }],
      } as never,
    });
    renderView();
    const table = await screen.findByTestId("digital-thread-table");
    await waitFor(() => {
      expect(table.textContent).toContain("Software update · Approved");
    });
    expect(table.textContent).not.toMatch(/software_update|·\s*approved/);
  });
});
