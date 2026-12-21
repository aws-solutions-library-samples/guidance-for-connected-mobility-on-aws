// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * FaultPatternDetailView tests — live screen (stage D task 8.3b)
 *
 * Renders from contract JSON bodies (client module mocked).
 * One test per state: loading, unavailable, error, ok.
 * Write control (Investigate) absent for a reader, present for a product engineer.
 * Exact request each control sends.
 * Fit rules: wrapLines, ≤ 7 columns on every table.
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Mock client and auth before importing the component.
vi.mock("../../../../api/populationClient", () => ({
  getPatternDetail: vi.fn(),
  startInvestigation: vi.fn(),
}));

vi.mock("../../../../auth", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../../auth")>();
  return {
    ...actual,
    getSession: vi.fn(),
  };
});

import { getPatternDetail, startInvestigation } from "../../../../api/populationClient";
import { getSession } from "../../../../auth";
import FaultPatternDetailView from "../FaultPatternDetailView";
import CONTRACT from "../../../../api/__fixtures__/population-contract.json";
import { getTableFit } from "../../tableTestHelpers";

const mockGetPatternDetail = vi.mocked(getPatternDetail);
const mockStartInvestigation = vi.mocked(startInvestigation);
const mockGetSession = vi.mocked(getSession);

const READER_SESSION = { alias: "reader@test.com", groups: ["connected-services"] as const };
const ENGINEER_SESSION = { alias: "eng@test.com", groups: ["product-engineer"] as const };

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderDetail(patternId = "pat-test-001") {
  return render(
    <MemoryRouter initialEntries={[`/diagnostics/fault-patterns/${patternId}`]}>
      <Routes>
        <Route path="/diagnostics/fault-patterns/:patternId" element={<FaultPatternDetailView />} />
        <Route path="/software/workbench/:investigationId" element={<div data-testid="workbench-page" />} />
      </Routes>
    </MemoryRouter>,
  );
}

// ── Settle marker ─────────────────────────────────────────────────────────────

describe("settle marker", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(READER_SESSION);
    mockGetPatternDetail.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.pattern_detail_ok.body as never,
    });
  });

  it("renders the screen's settleMarker", async () => {
    renderDetail();
    const marker = await screen.findByTestId("fp-detail-settle-marker");
    expect(marker.textContent).toContain("cs-settle-fault-pattern-detail-causes-table");
  });
});

// ── Loading state ─────────────────────────────────────────────────────────────

describe("loading state", () => {
  it("shows loading indicator while fetch is in flight", () => {
    mockGetSession.mockReturnValue(READER_SESSION);
    mockGetPatternDetail.mockReturnValue(new Promise(() => undefined));
    renderDetail();
    expect(screen.getByTestId("fp-detail-loading")).toBeTruthy();
  });
});

// ── Unavailable state ─────────────────────────────────────────────────────────

describe("unavailable state", () => {
  it("shows unavailable alert", async () => {
    mockGetSession.mockReturnValue(READER_SESSION);
    mockGetPatternDetail.mockResolvedValue({
      kind: "unavailable",
      reason: "not_computed",
      lastComputedAt: null,
    });
    renderDetail();
    const alert = await screen.findByTestId("fp-detail-unavailable");
    expect(alert.textContent).toMatch(/unavailable/i);
  });

  it("shows unavailable alert from contract pattern_detail_unavailable body", async () => {
    mockGetSession.mockReturnValue(READER_SESSION);
    // Render through the real client; only stub fetch so MC1a (remove checkUnavailable) is caught.
    const prevConfig = window.runtimeConfig;
    window.runtimeConfig = { ...window.runtimeConfig!, connectedServicesApiEndpoint: "https://api.test.invalid" } as typeof window.runtimeConfig;
    const fetchSpy = vi.spyOn(global, "fetch").mockResolvedValueOnce(
      new Response(JSON.stringify(CONTRACT.pattern_detail_unavailable.body), { status: 200 }),
    );
    const { getPatternDetail: realGetPatternDetail } = await vi.importActual<
      typeof import("../../../../api/populationClient")
    >("../../../../api/populationClient");
    mockGetPatternDetail.mockImplementationOnce(realGetPatternDetail as typeof getPatternDetail);
    renderDetail();
    const alert = await screen.findByTestId("fp-detail-unavailable");
    expect(alert.textContent).toMatch(/unavailable/i);
    fetchSpy.mockRestore();
    window.runtimeConfig = prevConfig;
  });

  it("says when the data was last computed (cycle 3 c-W2, c-M2)", async () => {
    mockGetSession.mockReturnValue(READER_SESSION);
    const prevConfig = window.runtimeConfig;
    window.runtimeConfig = { ...window.runtimeConfig!, connectedServicesApiEndpoint: "https://api.test.invalid" } as typeof window.runtimeConfig;
    const body = {
      ...CONTRACT.pattern_detail_unavailable.body,
      unavailableReason: "stale",
      lastComputedAt: "2026-10-01T00:00:00+00:00",
    };
    const fetchSpy = vi.spyOn(global, "fetch").mockResolvedValueOnce(
      new Response(JSON.stringify(body), { status: 200 }),
    );
    try {
      const { getPatternDetail: realGetPatternDetail } = await vi.importActual<
        typeof import("../../../../api/populationClient")
      >("../../../../api/populationClient");
      mockGetPatternDetail.mockImplementationOnce(realGetPatternDetail as typeof getPatternDetail);
      renderDetail();
      const alert = await screen.findByTestId("fp-detail-unavailable");
      expect(alert.textContent).toContain("Last computed");
      expect(alert.textContent).toContain("2026-10-01T00:00:00+00:00");
    } finally {
      fetchSpy.mockRestore();
      window.runtimeConfig = prevConfig;
    }
  });
});

// ── Error state ───────────────────────────────────────────────────────────────

describe("error state", () => {
  it("shows server message verbatim", async () => {
    mockGetSession.mockReturnValue(READER_SESSION);
    mockGetPatternDetail.mockResolvedValue({
      kind: "error",
      status: 404,
      message: "Pattern not found in test",
    });
    renderDetail();
    const alert = await screen.findByTestId("fp-detail-error");
    expect(alert.textContent).toContain("Pattern not found in test");
  });
});

// ── OK state — data rendered ──────────────────────────────────────────────────

describe("ok state — data", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(READER_SESSION);
    mockGetPatternDetail.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.pattern_detail_ok.body as never,
    });
  });

  it("renders candidates table", async () => {
    renderDetail();
    await screen.findByTestId("fp-detail-candidates-table");
  });

  it("renders VIN sample table", async () => {
    renderDetail();
    await screen.findByTestId("fp-detail-vin-sample-table");
  });

  it("renders VIN from sample (first 16 chars, no raw sub)", async () => {
    renderDetail();
    await screen.findByTestId("fp-detail-vin-sample-table");
    // VIN is "MRDNAZ2024000001" — 16 chars, shown in full
    await waitFor(() => {
      expect(screen.getAllByText("MRDNAZ2024000001").length).toBeGreaterThan(0);
    });
  });

  it("renders investigation section", async () => {
    renderDetail();
    await screen.findByTestId("fp-detail-investigation-section");
  });

  it("calls getPatternDetail with the patternId from the route", async () => {
    renderDetail("pat-test-001");
    await screen.findByTestId("fp-detail-candidates-table");
    expect(mockGetPatternDetail).toHaveBeenCalledWith("pat-test-001");
  });
});

// ── Write controls — reader has NO Investigate button ────────────────────────

describe("write controls absent for a reader (connected-services group)", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(READER_SESSION);
    mockGetPatternDetail.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.pattern_detail_ok.body as never,
    });
  });

  it("does not render Investigate button for a reader", async () => {
    renderDetail();
    await screen.findByTestId("fp-detail-investigation-section");
    expect(screen.queryByTestId("fp-detail-investigate-btn")).toBeNull();
  });
});

// ── Write controls — product engineer HAS Investigate button ─────────────────

describe("write controls present for a product engineer", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(ENGINEER_SESSION);
    mockGetPatternDetail.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.pattern_detail_ok.body as never,
    });
  });

  it("renders Investigate button for a product engineer", async () => {
    renderDetail();
    await screen.findByTestId("fp-detail-investigate-btn");
  });

  it("Investigate button sends startInvestigation with the patternId", async () => {
    mockStartInvestigation.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.start_investigation_ok.body as never,
    });
    renderDetail("pat-test-001");
    const btn = await screen.findByTestId("fp-detail-investigate-btn");
    await userEvent.click(btn);
    expect(mockStartInvestigation).toHaveBeenCalledWith("pat-test-001");
  });

  it("navigates to workbench on successful start", async () => {
    mockStartInvestigation.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.start_investigation_ok.body as never,
    });
    renderDetail("pat-test-001");
    const btn = await screen.findByTestId("fp-detail-investigate-btn");
    await userEvent.click(btn);
    await screen.findByTestId("workbench-page");
  });

  it("shows error flash verbatim when startInvestigation returns an error", async () => {
    mockStartInvestigation.mockResolvedValue({
      kind: "error",
      status: 403,
      message: "Not authorized for the requested population scope",
    });
    renderDetail("pat-test-001");
    const btn = await screen.findByTestId("fp-detail-investigate-btn");
    await userEvent.click(btn);
    await waitFor(() => {
      expect(screen.getByTestId("fp-detail-inv-flash").textContent).toContain(
        "Not authorized for the requested population scope",
      );
    });
  });
});

// ── Investigation already in progress ────────────────────────────────────────

describe("investigation already in progress (from detail body)", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(ENGINEER_SESSION);
    mockGetPatternDetail.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.pattern_detail_with_investigation.body as never,
    });
  });

  it("shows 'Investigating since' when investigation is queued", async () => {
    renderDetail();
    await waitFor(() => {
      expect(screen.getByTestId("fp-detail-inv-status").textContent).toMatch(/Investigating since/);
    });
  });

  it("shows workbench link", async () => {
    renderDetail();
    await screen.findByTestId("fp-detail-inv-workbench-link");
  });

  it("does not render Investigate button when investigation is set", async () => {
    renderDetail();
    await screen.findByTestId("fp-detail-inv-workbench-link");
    expect(screen.queryByTestId("fp-detail-investigate-btn")).toBeNull();
  });
});

// ── investigationLookup unavailable ──────────────────────────────────────────

describe("investigationLookup unavailable", () => {
  it("shows lookup-unavailable note and still renders Investigate for an engineer", async () => {
    mockGetSession.mockReturnValue(ENGINEER_SESSION);
    const bodyWithUnavailableLookup = {
      ...CONTRACT.pattern_detail_ok.body,
      investigationLookup: "unavailable" as const,
      investigation: null,
    };
    mockGetPatternDetail.mockResolvedValue({ kind: "ok", body: bodyWithUnavailableLookup as never });
    renderDetail();
    await screen.findByTestId("fp-detail-inv-lookup-unavailable");
    await screen.findByTestId("fp-detail-investigate-btn");
  });
});

// ── Fit rules ─────────────────────────────────────────────────────────────────

describe("fit rules", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(READER_SESSION);
    mockGetPatternDetail.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.pattern_detail_ok.body as never,
    });
  });

  it("candidates table has wrapLines and ≤ 7 columns", async () => {
    renderDetail();
    const { columnCount, wrapLines } = await getTableFit("fp-detail-candidates-table");
    expect(wrapLines).toBe(true);
    expect(columnCount).toBeLessThanOrEqual(7);
  });

  it("VIN sample table has wrapLines and ≤ 7 columns", async () => {
    renderDetail();
    const { columnCount, wrapLines } = await getTableFit("fp-detail-vin-sample-table");
    expect(wrapLines).toBe(true);
    expect(columnCount).toBeLessThanOrEqual(7);
  });
});
