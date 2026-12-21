// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Stage C: WarrantyPage sends feature=recall&status=pending to GET /actions
// (issue 2026-10-24-fi-queue-incomplete-carshare, D4/D5). Mutations C3 and C4.

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

// ── mocks ─────────────────────────────────────────────────────────────────────
const mockFleetId = vi.hoisted(() => ({ value: "__all__" }));
vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: () => ({
    selectedFleetId: mockFleetId.value,
    setSelectedFleetId: () => {},
    pickerLockReason: null,
    setPickerLockReason: () => {},
    fleetList: { status: "loaded", fleets: [] },
    setFleetList: () => {},
  }),
}));
vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));

// Smart RecallsTab: records awaiting_decision per campaign via data-attribute.
vi.mock("../RecallsTab", () => ({
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  default: ({ data }: any) => (
    <div
      data-testid="recalls-tab"
      data-awaiting={JSON.stringify(
        (data?.campaigns ?? []).map((c: { awaiting_decision?: number | null }) => c.awaiting_decision),
      )}
    >
      recalls
    </div>
  ),
}));
vi.mock("../WarrantyTab", () => ({
  default: () => <div data-testid="warranty-tab">warranty</div>,
}));
vi.mock("../../fleet-intelligence/action-queue/ActionQueuePanel", () => ({
  default: () => <div data-testid="recall-queue">queue</div>,
}));

import { authFetch } from "../../../utils/authFetch";
import WarrantyPage from "../WarrantyPage";

const mockFetch = vi.mocked(authFetch);

// ── fixtures ──────────────────────────────────────────────────────────────────

const json = (body: unknown) =>
  Promise.resolve({ ok: true, json: async () => body } as Response);

/** Minimal recalls body with one campaign. */
const minimalRecalls = {
  available: true,
  campaigns: [
    {
      campaign_id: "C-TEST-001",
      recall_class: "safety",
      component: "Brake system",
      do_not_drive: false,
      park_outside: null,
      safety_text: "",
      remedy_available_from: null,
      received_date: "2026-01-01",
      catalog_version: "1",
      confirmed: 1,
      population: 2,
      remedied: 0,
      completion_pct: 0,
      grounded: 0,
    },
  ],
};

const minimalWarranty = { available: true, claims: [], candidates: [] };

/**
 * Route authFetch calls by URL path. The actions response varies per test.
 * fetchRecalls → /fleet-intelligence/recalls
 * fetchWarrantyClaims → /fleet-intelligence/warranty/claims
 * WarrantyPage actions → /fleet-intelligence/actions
 */
function setup(actionsBody: unknown) {
  mockFetch.mockImplementation((input) => {
    const url = String(input);
    if (url.includes("/recalls") && !url.includes("/actions")) return json(minimalRecalls);
    if (url.includes("/warranty/claims")) return json(minimalWarranty);
    if (url.includes("/actions")) return json(actionsBody);
    return Promise.reject(new Error(`Unexpected URL: ${url}`));
  });
}

function renderPage() {
  render(
    <MemoryRouter initialEntries={["/warranty"]}>
      <Routes>
        <Route path="/warranty" element={<WarrantyPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

/** Wait for the page to finish loading (spinner gone, tabs rendered). */
const loaded = () =>
  waitFor(() =>
    expect(screen.getByRole("tab", { name: "Recommendations" })).toBeInTheDocument(),
  );

// ── tests ─────────────────────────────────────────────────────────────────────

beforeEach(() => {
  mockFetch.mockReset();
  mockFleetId.value = "__all__";
});

describe("WarrantyPage queue request (D4, C3/C4 mutation guards)", () => {
  it(
    "sends feature=recall&status=pending to /actions with no fleet (C3 guard)",
    async () => {
      setup({ queueState: "data", items: [], summary: { byFeature: {}, total: 0, awaitingDecision: 0, informational: 0, byStatus: {}, pendingEstimatedValueUsd: null } });
      renderPage();
      await loaded();

      const actionsCall = mockFetch.mock.calls.find(([url]) =>
        String(url).includes("/actions"),
      );
      expect(actionsCall).toBeDefined();
      const rawUrl = String(actionsCall![0]);
      const params = new URLSearchParams(rawUrl.includes("?") ? rawUrl.split("?")[1] : "");
      // C3 guard: feature=recall and status=pending must both be present.
      expect(params.get("feature")).toBe("recall");
      expect(params.get("status")).toBe("pending");
      // Exactly these params (review cycle 1 W3): an added `view=top` would cap each count at 25.
      expect([...params].sort()).toEqual([["feature", "recall"], ["status", "pending"]]);
      expect(params.has("fleetId")).toBe(false);
    },
  );

  it("appends fleetId to the request when a fleet is selected", async () => {
    mockFleetId.value = "fleet-123";
    setup({ queueState: "data", items: [], summary: { byFeature: {}, total: 0, awaitingDecision: 0, informational: 0, byStatus: {}, pendingEstimatedValueUsd: null } });
    renderPage();
    await loaded();

    const actionsCall = mockFetch.mock.calls.find(([url]) =>
      String(url).includes("/actions"),
    );
    expect(actionsCall).toBeDefined();
    const rawUrl = String(actionsCall![0]);
    const params = new URLSearchParams(rawUrl.includes("?") ? rawUrl.split("?")[1] : "");
    expect(params.get("feature")).toBe("recall");
    expect(params.get("status")).toBe("pending");
    expect(params.get("fleetId")).toBe("fleet-123");
    expect([...params].sort()).toEqual([["feature", "recall"], ["fleetId", "fleet-123"], ["status", "pending"]]);
  });

  it("agent_never_ran response → each campaign awaiting_decision=0 (C4 guard)", async () => {
    // agent_never_ran means the read completed and nothing matched: every campaign = 0.
    setup({ queueState: "agent_never_ran", items: [] });
    renderPage();
    await loaded();

    const tab = await screen.findByTestId("recalls-tab");
    const awaiting: (number | null)[] = JSON.parse(tab.getAttribute("data-awaiting") ?? "[]");
    // One campaign in minimalRecalls; it gets 0, not null (C4 guard).
    expect(awaiting).toHaveLength(1);
    expect(awaiting[0]).toBe(0);
  });

  it("unavailable response → each campaign awaiting_decision=null", async () => {
    // unavailable: countAwaitingByCampaign returns null; campaign gets null.
    setup({ queueState: "unavailable", items: [] });
    renderPage();
    await loaded();

    const tab = await screen.findByTestId("recalls-tab");
    const awaiting: (number | null)[] = JSON.parse(tab.getAttribute("data-awaiting") ?? "[]");
    expect(awaiting).toHaveLength(1);
    expect(awaiting[0]).toBeNull();
  });
});
