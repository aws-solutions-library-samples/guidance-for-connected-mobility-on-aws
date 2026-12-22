// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * SoftwareCampaignsView tests — live screen (stage D task 8.3f)
 *
 * Renders from contract JSON bodies (client module mocked).
 * One test per state: loading, unavailable, error, ok.
 * No write controls (spec § f has none).
 * Fit rules: wrapLines present, ≤ 7 columns.
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../api/populationClient", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../../api/populationClient")>();
  return {
    ...actual,
    getCampaigns: vi.fn(),
  };
});

import { getCampaigns } from "../../../../api/populationClient";
import SoftwareCampaignsView from "../SoftwareCampaignsView";
import CONTRACT from "../../../../api/__fixtures__/population-contract.json";
import userEvent from "@testing-library/user-event";
import { getTableFit } from "../../tableTestHelpers";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

const mockGetCampaigns = vi.mocked(getCampaigns);

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderView(search = "") {
  return render(
    <MemoryRouter initialEntries={[`/software/campaigns${search}`]}>
      <Routes>
        <Route path="/software/campaigns" element={<SoftwareCampaignsView />} />
      </Routes>
    </MemoryRouter>,
  );
}

// ── Settle marker ─────────────────────────────────────────────────────────────

describe("settle marker", () => {
  beforeEach(() => {
    mockGetCampaigns.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.campaigns_ok.body as never,
    });
  });

  it("renders the screen's settleMarker", async () => {
    renderView();
    const marker = await screen.findByTestId("sw-campaigns-settle-marker");
    expect(marker.textContent).toContain("cs-settle-software-campaigns-rollout-list");
  });
});

// ── Loading state ─────────────────────────────────────────────────────────────

describe("loading state", () => {
  it("shows the table's loading row while fetch is in flight", () => {
    mockGetCampaigns.mockReturnValue(new Promise(() => undefined));
    renderView();
    const table = screen.getByTestId("sw-campaigns-table");
    expect(table.textContent).toContain("Loading campaigns");
    expect(createWrapper(document.body).findTable('[data-testid="sw-campaigns-table"]')!.findRows()).toHaveLength(0);
  });
});

// ── Header band: the table comes first and holds the filters ─────────────────
//
// The first visible block overlaps the page header's dark band (PageHeader.css). Until
// 2026-11-04 the filter row came first, outside any box, and its labels sat on the band in
// dark text (field video E). Now the table is first, in every state, with the filters in
// its filter slot; only the truncated note may follow it.

const FILTER_TEST_IDS = [
  "sw-campaigns-status-filter",
  "sw-campaigns-model-filter",
  "sw-campaigns-model-year-filter",
];
const FILTER_LABELS = ["Status", "Model", "Model year"];

function expectNothingAboveTheTable(container: HTMLElement): void {
  const tableEl = screen.getByTestId("sw-campaigns-table");
  for (const id of FILTER_TEST_IDS) {
    const el = container.querySelector(`[data-testid="${id}"]`);
    expect(el, `${id} is rendered`).not.toBeNull();
    expect(tableEl.contains(el), `${id} is inside the table`).toBe(true);
  }
  const inputs = Array.from(container.querySelectorAll("input"));
  expect(inputs.length, "the filter inputs exist").toBeGreaterThanOrEqual(2);
  for (const input of inputs) {
    expect(tableEl.contains(input), "every input is inside the table").toBe(true);
  }
  const labels = Array.from(container.querySelectorAll("label")).map((l) => (l.textContent ?? "").trim());
  for (const label of FILTER_LABELS) {
    const labelEl = Array.from(container.querySelectorAll("label")).find(
      (l) => (l.textContent ?? "").trim() === label,
    );
    expect(labelEl, `filter label "${label}" is rendered (labels: ${labels.join(", ")})`).toBeTruthy();
    expect(tableEl.contains(labelEl!), `filter label "${label}" is inside the table`).toBe(true);
  }
  const marker = container.querySelector("[data-settle-marker]");
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (!n.textContent?.trim() || marker?.contains(n) || tableEl.contains(n)) continue;
    expect(
      tableEl.compareDocumentPosition(n) & Node.DOCUMENT_POSITION_FOLLOWING,
      `text "${n.textContent}" sits above the table`,
    ).toBeTruthy();
  }
}

describe("header band: nothing sits above the table", () => {
  it("loading", () => {
    mockGetCampaigns.mockReturnValue(new Promise(() => undefined));
    const { container } = renderView();
    expectNothingAboveTheTable(container);
  });

  it("unavailable: the message is inside the table", async () => {
    mockGetCampaigns.mockResolvedValue({ kind: "unavailable", reason: "stale", lastComputedAt: "2026-10-01T00:00:00Z" });
    const { container } = renderView();
    const msg = await screen.findByTestId("sw-campaigns-unavailable");
    expect(screen.getByTestId("sw-campaigns-table").contains(msg)).toBe(true);
    expectNothingAboveTheTable(container);
  });

  it("error: the message is inside the table", async () => {
    mockGetCampaigns.mockResolvedValue({ kind: "error", status: 500, message: "err" });
    const { container } = renderView();
    const msg = await screen.findByTestId("sw-campaigns-error");
    expect(screen.getByTestId("sw-campaigns-table").contains(msg)).toBe(true);
    expect(msg.textContent).toContain("Couldn't load campaigns");
    expectNothingAboveTheTable(container);
  });

  it("ok", async () => {
    mockGetCampaigns.mockResolvedValue({ kind: "ok", body: CONTRACT.campaigns_ok.body as never });
    const { container } = renderView();
    await screen.findByText("MRD-SW-2026-001");
    expectNothingAboveTheTable(container);
  });

  it("ok and truncated: the note follows the table", async () => {
    mockGetCampaigns.mockResolvedValue({
      kind: "ok",
      body: {
        data: [CONTRACT.campaigns_ok.body.data[0] as never],
        nextPageToken: "always-more",
        computedAt: "2026-10-05T01:00:00Z",
      } as never,
    });
    const { container } = renderView();
    const note = await screen.findByTestId("sw-campaigns-truncated");
    expect(
      screen.getByTestId("sw-campaigns-table").compareDocumentPosition(note) & Node.DOCUMENT_POSITION_FOLLOWING,
      "the truncated note comes after the table",
    ).toBeTruthy();
    expectNothingAboveTheTable(container);
  });

  it.each([
    ["loading", () => mockGetCampaigns.mockReturnValue(new Promise(() => undefined)), null],
    ["error", () => mockGetCampaigns.mockResolvedValue({ kind: "error", status: 500, message: "err" }), "sw-campaigns-error"],
    ["unavailable", () => mockGetCampaigns.mockResolvedValue({ kind: "unavailable", reason: "stale", lastComputedAt: null }), "sw-campaigns-unavailable"],
  ] as const)("no counter in the %s state", async (_state, arrange, waitFor_) => {
    arrange();
    renderView();
    if (waitFor_) await screen.findByTestId(waitFor_);
    const header = screen.getByTestId("sw-campaigns-table-header").textContent ?? "";
    expect(header).toContain("Software Campaigns");
    // No counter of any form: "(11)", "(0)", "(3/≥25)", "(≥25)".
    expect(header).not.toContain("(");
  });

  it.each([
    ["error", { kind: "error", status: 500, message: "refetch failed" }, "sw-campaigns-error"],
    ["unavailable", { kind: "unavailable", reason: "stale", lastComputedAt: null }, "sw-campaigns-unavailable"],
  ] as const)("a refetch that ends %s shows no stale rows, only the message, inside the table", async (_state, result, testId) => {
    mockGetCampaigns.mockResolvedValue({ kind: "ok", body: CONTRACT.campaigns_ok.body as never });
    renderView();
    await screen.findByText("MRD-SW-2026-001");
    const table = () => createWrapper(document.body).findTable('[data-testid="sw-campaigns-table"]')!;
    expect(table().findRows()).toHaveLength(1);
    mockGetCampaigns.mockResolvedValue(result as never);
    const modelInput = document.querySelector('[data-testid="sw-campaigns-model-filter"] input') as HTMLInputElement;
    await userEvent.type(modelInput, "Azimuth");
    const msg = await screen.findByTestId(testId);
    expect(table().findRows(), "the previous ok load's rows are gone").toHaveLength(0);
    expect(screen.queryByText("MRD-SW-2026-001")).toBeNull();
    expect(table().getElement().contains(msg)).toBe(true);
  });

  it("ok with zero campaigns shows the empty state inside the table, with a (0) counter", async () => {
    mockGetCampaigns.mockResolvedValue({
      kind: "ok",
      body: { data: [], nextPageToken: null, computedAt: "2026-10-05T01:00:00Z" } as never,
    });
    renderView();
    const tableEl = screen.getByTestId("sw-campaigns-table");
    await waitFor(() => expect(tableEl.textContent).toContain("No software campaigns"));
    expect(screen.getByTestId("sw-campaigns-table-header").textContent).toContain("(0)");
  });

  it("the screen roots in SpaceBetween size l with the hidden marker first (the band offset's calibration)", async () => {
    mockGetCampaigns.mockResolvedValue({ kind: "ok", body: CONTRACT.campaigns_ok.body as never });
    const { container } = renderView();
    await screen.findByText("MRD-SW-2026-001");
    const root = createWrapper(container).findSpaceBetween();
    expect(root?.getElement()).toBe(container.firstElementChild);
    expect(root!.getElement().className, "SpaceBetween size l (20 px gap)").toMatch(/vertical-l_/);
    const slots = Array.from(root!.getElement().children);
    expect(slots[0].querySelector("[data-settle-marker]"), "the marker is the first slot").not.toBeNull();
    expect(slots[1].contains(screen.getByTestId("sw-campaigns-table")), "the table is the second slot").toBe(true);
  });
});

// ── Unavailable state ─────────────────────────────────────────────────────────

describe("unavailable state", () => {
  it("shows unavailable alert when server returns data=null", async () => {
    mockGetCampaigns.mockResolvedValue({
      kind: "unavailable",
      reason: "not_computed",
      lastComputedAt: null,
    });
    renderView();
    const alert = await screen.findByTestId("sw-campaigns-unavailable");
    expect(alert.textContent).toMatch(/unavailable/i);
  });

  it("shows last computed date when provided", async () => {
    mockGetCampaigns.mockResolvedValue({
      kind: "unavailable",
      reason: "stale",
      lastComputedAt: "2026-10-01T00:00:00Z",
    });
    renderView();
    const alert = await screen.findByTestId("sw-campaigns-unavailable");
    expect(alert.textContent).toContain("2026-10-01T00:00:00Z");
  });

  it("shows unavailable when endpoint is not configured", async () => {
    mockGetCampaigns.mockResolvedValue({ kind: "not_configured" });
    renderView();
    await screen.findByTestId("sw-campaigns-unavailable");
  });
});

// ── Error state ───────────────────────────────────────────────────────────────

describe("error state", () => {
  it("shows server message verbatim in error alert", async () => {
    mockGetCampaigns.mockResolvedValue({
      kind: "error",
      status: 500,
      message: "Internal server error from test",
    });
    renderView();
    const alert = await screen.findByTestId("sw-campaigns-error");
    expect(alert.textContent).toContain("Internal server error from test");
  });
});

// ── OK state — data rendered ──────────────────────────────────────────────────

describe("ok state — data", () => {
  beforeEach(() => {
    mockGetCampaigns.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.campaigns_ok.body as never,
    });
  });

  it("renders the table with the contract's row", async () => {
    renderView();
    await screen.findByText("MRD-SW-2026-001");
    expect(createWrapper(document.body).findTable('[data-testid="sw-campaigns-table"]')!.findRows()).toHaveLength(1);
  });

  it("renders campaign id from contract body", async () => {
    renderView();
    await waitFor(() => {
      // Contract body has campaignId "MRD-SW-2026-001" (≤18 chars, shown as-is)
      expect(screen.getByText("MRD-SW-2026-001")).toBeTruthy();
    });
  });

  it("renders approved status indicator", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("Approved")).toBeTruthy();
    });
  });
});

// ── Targets cell, in words (CMS PO prompt 442) ────────────────────────────────
//
// o1's software campaign draft (ADP prompt 433): every model, ADP's every-year range 0–9999,
// narrowed by one component lot. The cell names the lot and shows no year numbers.

describe("targets cell (prompt 442)", () => {
  const O1_ROW = {
    campaignId: "MRD-SW-2026-ABC123",
    campaignName: null,
    status: "approved",
    releaseVersion: null,
    targetModels: ["Trailwind", "Azimuth", "Windrose", "Crestwind", "Zephyr", "Sirocco", "Mistral"],
    targetModelYearMin: 0,
    targetModelYearMax: 9999,
    targetPlants: null,
    targetComponentLots: ["SUP-B/DUI-L05-B"],
    targetBuildFrom: null,
    targetBuildTo: null,
    targetSoftwareVersions: null,
    overTheAir: true,
    leadTimeWeeks: 2,
    affectedVinsCount: 32,
    threadId: "thread-0123456789abcdef",
    issuedAt: "2026-11-12T00:20:00+00:00",
    createdAt: "2026-11-12T00:10:00+00:00",
  };

  beforeEach(() => {
    mockGetCampaigns.mockResolvedValue({
      kind: "ok",
      body: { data: [O1_ROW], nextPageToken: null, computedAt: "2026-11-12T00:52:00+00:00" } as never,
    });
  });

  it("names the lot that narrows o1's campaign, with no year range", async () => {
    renderView();
    const cell = await screen.findByTestId("cs-sw-campaigns-targets");
    expect(cell.textContent).toBe(
      "Trailwind, Azimuth, Windrose, Crestwind, Zephyr, Sirocco, Mistral · all model years · component lot SUP-B/DUI-L05-B",
    );
    const table = screen.getByTestId("sw-campaigns-table");
    expect(table.textContent).not.toContain("9999");
  });

  it("the column is headed Targets", async () => {
    renderView();
    await screen.findByTestId("cs-sw-campaigns-targets");
    const headers = createWrapper(document.body)
      .findTable('[data-testid="sw-campaigns-table"]')!
      .findColumnHeaders()
      .map((h) => h.getElement().textContent);
    expect(headers).toContain("Targets");
    expect(headers).not.toContain("Target models / years");
  });
});

// ── No write controls (no canDecide-gated buttons for this screen) ────────────

describe("no write controls", () => {
  beforeEach(() => {
    mockGetCampaigns.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.campaigns_ok.body as never,
    });
  });

  it("does not render an Investigate button", async () => {
    renderView();
    await screen.findByText("MRD-SW-2026-001"); // a row: the table itself is mounted from the first render
    expect(screen.queryByRole("button", { name: /investigate/i })).toBeNull();
  });
});

// ── ?campaignId= highlighting ─────────────────────────────────────────────────

describe("?campaignId= highlighting", () => {
  beforeEach(() => {
    mockGetCampaigns.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.campaigns_ok.body as never,
    });
  });

  it("renders table when ?campaignId= is present", async () => {
    renderView("?campaignId=MRD-SW-2026-001");
    await screen.findByText("MRD-SW-2026-001"); // a row: the table itself is mounted from the first render
    // The row for this campaignId is in selectedItems — table renders without error
    await waitFor(() => {
      expect(screen.getByText("MRD-SW-2026-001")).toBeTruthy();
    });
  });
});

// ── Fit rules ─────────────────────────────────────────────────────────────────

describe("fit rules", () => {
  beforeEach(() => {
    mockGetCampaigns.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.campaigns_ok.body as never,
    });
  });

  it("table has wrapLines and ≤ 7 columns", async () => {
    renderView();
    const { columnCount, wrapLines } = await getTableFit("sw-campaigns-table");
    expect(wrapLines).toBe(true);
    expect(columnCount).toBeLessThanOrEqual(7);
  });
});


// ── C-W4: filters always mounted, debounced, 4-digit modelYear only ───────────

describe("campaign filters always mounted (C-W4)", () => {
  it("model-year filter is mounted in the loading state", () => {
    mockGetCampaigns.mockReturnValue(new Promise(() => undefined)); // never resolves
    renderView();
    expect(document.querySelector('[data-testid="sw-campaigns-model-year-filter"]')).not.toBeNull();
  });

  it("model-year filter is mounted in the error state", async () => {
    mockGetCampaigns.mockResolvedValue({ kind: "error", status: 500, message: "err" });
    renderView();
    await screen.findByTestId("sw-campaigns-error");
    expect(document.querySelector('[data-testid="sw-campaigns-model-year-filter"]')).not.toBeNull();
  });

  it("typing 4 digits into modelYear sends modelYear to getCampaigns", async () => {
    mockGetCampaigns.mockResolvedValue({ kind: "ok", body: CONTRACT.campaigns_ok.body as never });
    renderView();
    await screen.findByText("MRD-SW-2026-001"); // a row: the table itself is mounted from the first render
    const yearInput = document.querySelector('[data-testid="sw-campaigns-model-year-filter"] input') as HTMLInputElement | null;
    if (!yearInput) throw new Error("modelYear input not found");
    mockGetCampaigns.mockClear();
    await userEvent.type(yearInput, "2024");
    // After typing 4 digits, getCampaigns must be called with modelYear="2024"
    await waitFor(() => {
      expect(mockGetCampaigns).toHaveBeenCalledWith(
        expect.objectContaining({ modelYear: "2024" }),
        expect.anything(),
      );
    });
  });

  it("typing fewer than 4 digits does not send modelYear param (MC3 guard)", async () => {
    mockGetCampaigns.mockResolvedValue({ kind: "ok", body: CONTRACT.campaigns_ok.body as never });
    renderView();
    await screen.findByText("MRD-SW-2026-001"); // a row: the table itself is mounted from the first render
    const yearInput = document.querySelector('[data-testid="sw-campaigns-model-year-filter"] input') as HTMLInputElement | null;
    if (!yearInput) throw new Error("modelYear input not found");
    mockGetCampaigns.mockClear();
    await userEvent.type(yearInput, "202");
    // Advance past the 300 ms debounce; with the 4-digit gate the value stays ""
    // so no new getCampaigns call should carry modelYear.
    await new Promise<void>(resolve => setTimeout(resolve, 400));
    expect(mockGetCampaigns).not.toHaveBeenCalledWith(
      expect.objectContaining({ modelYear: expect.anything() }),
      expect.anything(),
    );
  });
});


// ── C-W9 (rev1): truncated flag — ≥ counter and info alert ───────────────────

describe("C-W9 (rev1): truncated flag — ≥ counter and info alert", () => {
  it("shows ≥ counter and info alert when collectAll returns truncated=true", async () => {
    // Always return nextPageToken → real collectAll hits maxPages=10 → truncated=true
    mockGetCampaigns.mockResolvedValue({
      kind: "ok",
      body: {
        data: [CONTRACT.campaigns_ok.body.data[0] as never],
        nextPageToken: "always-more",
        computedAt: "2026-10-05T01:00:00Z",
      } as never,
    });
    renderView();
    const alert = await screen.findByTestId("sw-campaigns-truncated");
    expect(alert.textContent).toContain("more exist");
    const header = await screen.findByTestId("sw-campaigns-table-header");
    expect(header.textContent).toMatch(/≥/);
  });

  it("shows no ≥ and no truncated alert when not truncated", async () => {
    mockGetCampaigns.mockResolvedValue({ kind: "ok", body: CONTRACT.campaigns_ok.body as never });
    renderView();
    await screen.findByText("MRD-SW-2026-001"); // a row: the table itself is mounted from the first render
    expect(screen.queryByTestId("sw-campaigns-truncated")).toBeNull();
    expect(screen.getByTestId("sw-campaigns-table-header").textContent).not.toMatch(/≥/);
  });
});

// ── T7.5: OTA rollouts link ───────────────────────────────────────────────────

describe("OTA rollouts link (SDV OTA v1a T7.5)", () => {
  it("links each row to the OTA campaigns filtered by its encoded campaignId, without calling the OTA API", async () => {
    const fetchSpy = vi.spyOn(global, "fetch");
    const row = { ...(CONTRACT.campaigns_ok.body.data[0] as Record<string, unknown>), campaignId: "SW A/1&x" };
    mockGetCampaigns.mockResolvedValue({
      kind: "ok",
      body: { ...CONTRACT.campaigns_ok.body, data: [row] } as never,
    });
    renderView();
    const link = await screen.findByTestId("cs-sw-campaigns-ota-rollouts-link");
    expect(link.getAttribute("href")).toBe("/software/ota-campaigns?softwareCampaignId=SW%20A%2F1%26x");
    expect(link.textContent).toBe("OTA rollouts");
    expect(fetchSpy).not.toHaveBeenCalled();
    fetchSpy.mockRestore();
  });
});
