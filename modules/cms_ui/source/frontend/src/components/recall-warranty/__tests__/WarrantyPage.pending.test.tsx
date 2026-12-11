// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// T2.4: each tab on Recalls & Coverage renders when its own data loads; a pending or failing
// /warranty-claims fetch must not block the Recalls or Recommendations tab.
// F1.5: M2 guard (warrantyReady=true), M3 guard (recallsReady gated on warrantyLoading),
//        stale-response guard (cleanup ignore flag).

import React from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

// ── mocks ─────────────────────────────────────────────────────────────────────
vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));

// useFleetFilterMock is hoisted so it's usable inside the vi.mock factory below.
const useFleetFilterMock = vi.hoisted(() => vi.fn());

vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: useFleetFilterMock,
}));
vi.mock("../../fleet-intelligence/action-queue/ActionQueuePanel", () => ({
  default: () => <div data-testid="recall-queue">recall queue</div>,
}));
vi.mock("../RecallsTab", () => ({
  default: ({ data }: { data: { available: boolean; campaigns: unknown[] } }) => (
    <div data-testid="recalls-tab" data-available={String(data.available)}>recalls</div>
  ),
}));
vi.mock("../WarrantyTab", () => ({
  default: ({ data }: { data: { available: boolean } }) => (
    <div data-testid="warranty-tab" data-available={String(data.available)}>warranty</div>
  ),
}));

import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { authFetch } from "../../../utils/authFetch";
import WarrantyPage from "../WarrantyPage";

const mockFetch = vi.mocked(authFetch);

const DEFAULT_FLEET_FILTER = {
  selectedFleetId: "__all__",
  setSelectedFleetId: () => {},
  pickerLockReason: null as string | null,
  setPickerLockReason: () => {},
  fleetList: { status: "loaded" as const, fleets: [] },
  setFleetList: () => {},
};

const RECALLS_BODY = {
  available: true,
  campaigns: [{ campaign_id: "C-001", recall_class: "safety", component: "Brakes",
    do_not_drive: false, park_outside: null, safety_text: "", remedy_available_from: null,
    received_date: "2026-01-01", catalog_version: "1",
    confirmed: 1, population: 2, remedied: 0, completion_pct: 0, grounded: 0 }],
};
const ACTIONS_BODY = { queueState: "data", items: [], summary: {} };

function makeNeverResolving(): Promise<Response> {
  return new Promise(() => { /* never resolves */ });
}

function renderAt(url: string) {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route path="/warranty" element={<WarrantyPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  mockFetch.mockReset();
  useFleetFilterMock.mockReturnValue(DEFAULT_FLEET_FILTER);
});

describe("WarrantyPage — per-tab independent loading (T2.4)", () => {
  it("?tab=recommendations renders its content while /warranty-claims is still pending", async () => {
    // recalls and /actions resolve; warranty-claims never resolves
    mockFetch.mockImplementation((input) => {
      const url = String(input);
      if (url.includes("/recalls") && !url.includes("/actions"))
        return Promise.resolve({ ok: true, json: async () => RECALLS_BODY } as Response);
      if (url.includes("/actions") && !url.includes("/claims"))
        return Promise.resolve({ ok: true, json: async () => ACTIONS_BODY } as Response);
      if (url.includes("/warranty/claims"))
        return makeNeverResolving();
      return Promise.reject(new Error(`Unexpected: ${url}`));
    });

    renderAt("/warranty?tab=recommendations");

    // The recommendations tab content must appear even though warranty-claims is still in flight.
    await waitFor(
      () => expect(screen.getByTestId("recall-queue")).toBeInTheDocument(),
      { timeout: 3000 },
    );
    // No full-page spinner blocking the page (there is no page-level loading gate).
    // Note: Cloudscape Spinner renders a span with no ARIA role, so queryByRole("progressbar")
    // is not a reliable assertion here and is intentionally omitted.
  });

  it("warranty tab shows a spinner in its panel while /warranty-claims is pending", async () => {
    // recalls and /actions resolve; warranty-claims never resolves
    mockFetch.mockImplementation((input) => {
      const url = String(input);
      if (url.includes("/recalls") && !url.includes("/actions"))
        return Promise.resolve({ ok: true, json: async () => RECALLS_BODY } as Response);
      if (url.includes("/actions") && !url.includes("/claims"))
        return Promise.resolve({ ok: true, json: async () => ACTIONS_BODY } as Response);
      if (url.includes("/warranty/claims"))
        return makeNeverResolving();
      return Promise.reject(new Error(`Unexpected: ${url}`));
    });

    const { container } = renderAt("/warranty?tab=warranty");

    // The tab strip must be visible first (tabs rendered, not blocked by a full-page spinner).
    await waitFor(
      () => expect(screen.getByRole("tab", { name: "Warranty" })).toBeInTheDocument(),
      { timeout: 3000 },
    );
    // The recalls tab is selectable (tab strip is present).
    expect(screen.getByRole("tab", { name: "Recalls" })).toBeInTheDocument();
    // The active warranty panel must show a Spinner (not null) while claims are pending.
    // With N3 (not-ready branch renders null instead of <Spinner>), this assertion fails.
    expect(
      createWrapper(container).findTabs()!.findTabContent()!.findSpinner(),
      "warranty panel should have a Spinner while /warranty-claims is pending",
    ).not.toBeNull();
  });

  it("warranty tab shows no WarrantyTab content while /warranty-claims is pending (M2 guard)", async () => {
    // recalls and /actions resolve; warranty-claims never resolves.
    // If warrantyReady were true (M2), WarrantyTab would render even with claims pending.
    mockFetch.mockImplementation((input) => {
      const url = String(input);
      if (url.includes("/recalls") && !url.includes("/actions"))
        return Promise.resolve({ ok: true, json: async () => RECALLS_BODY } as Response);
      if (url.includes("/actions") && !url.includes("/claims"))
        return Promise.resolve({ ok: true, json: async () => ACTIONS_BODY } as Response);
      if (url.includes("/warranty/claims"))
        return makeNeverResolving();
      return Promise.reject(new Error(`Unexpected: ${url}`));
    });

    renderAt("/warranty?tab=warranty");

    // Tab strip must be visible: proves the page rendered and the fetch for recalls completed.
    await waitFor(
      () => expect(screen.getByRole("tab", { name: "Warranty" })).toBeInTheDocument(),
      { timeout: 3000 },
    );
    // WarrantyTab must NOT have rendered: claims are still pending → warrantyReady is false.
    // With M2 (warrantyReady = true), warranty-tab would appear here and the test would fail.
    expect(screen.queryByTestId("warranty-tab")).toBeNull();
  });

  it("a failure in /warranty-claims does not prevent the recalls tab from showing its data", async () => {
    mockFetch.mockImplementation((input) => {
      const url = String(input);
      if (url.includes("/recalls") && !url.includes("/actions"))
        return Promise.resolve({ ok: true, json: async () => RECALLS_BODY } as Response);
      if (url.includes("/actions") && !url.includes("/claims"))
        return Promise.resolve({ ok: true, json: async () => ACTIONS_BODY } as Response);
      if (url.includes("/warranty/claims"))
        return Promise.reject(new Error("network error"));
      return Promise.reject(new Error(`Unexpected: ${url}`));
    });

    renderAt("/warranty");

    // Recalls tab renders and shows available=true (its own fetch succeeded).
    await waitFor(
      () => {
        const tab = screen.queryByTestId("recalls-tab");
        expect(tab).not.toBeNull();
        expect(tab!.getAttribute("data-available")).toBe("true");
      },
      { timeout: 3000 },
    );
    expect(screen.getByTestId("recalls-tab").getAttribute("data-available")).toBe("true");
  });

  it("recalls tab shows its data while /warranty-claims is pending (M3 guard)", async () => {
    // recalls and /actions resolve; warranty-claims never resolves.
    // If recallsReady were gated on !warrantyLoading (M3), the recalls tab would never appear.
    mockFetch.mockImplementation((input) => {
      const url = String(input);
      if (url.includes("/recalls") && !url.includes("/actions") && !url.includes("/claims"))
        return Promise.resolve({ ok: true, json: async () => RECALLS_BODY } as Response);
      if (url.includes("/actions") && !url.includes("/claims"))
        return Promise.resolve({ ok: true, json: async () => ACTIONS_BODY } as Response);
      if (url.includes("/claims"))
        return makeNeverResolving();
      return Promise.reject(new Error(`Unexpected: ${url}`));
    });

    renderAt("/warranty?tab=recalls");

    // With the correct code, recallsReady is NOT gated on warrantyLoading, so recalls-tab
    // appears as soon as recalls + actions have settled. With M3 (also gates on !warrantyLoading),
    // this waitFor would time out and the test would fail.
    await waitFor(
      () => expect(screen.getByTestId("recalls-tab").getAttribute("data-available")).toBe("true"),
      { timeout: 3000 },
    );
  });

  it("ignores responses for a previous fleetId when fleet changes (stale-response guard)", async () => {
    // Stores the resolve functions for fleet-a's pending fetches so they can be
    // released after the fleet changes — proving the ignore flag prevents stale writes.
    const fleetAResolvers: Array<(r: Response) => void> = [];

    useFleetFilterMock.mockReturnValue({
      ...DEFAULT_FLEET_FILTER,
      selectedFleetId: "fleet-a",
    });

    mockFetch.mockImplementation((input) => {
      const url = String(input);
      // Fleet-a: all three fetches never resolve; store their resolve functions.
      if (url.includes("fleet-a")) {
        return new Promise<Response>((resolve) => { fleetAResolvers.push(resolve); });
      }
      // Fleet-b: all three fetches resolve with recall data available.
      if (url.includes("fleet-b")) {
        if (url.includes("/recalls") && !url.includes("/claims"))
          return Promise.resolve({ ok: true, json: async () => RECALLS_BODY } as Response);
        if (url.includes("/claims"))
          return Promise.resolve({ ok: true, json: async () => ({ available: true, claims: [] }) } as Response);
        if (url.includes("/actions"))
          return Promise.resolve({ ok: true, json: async () => ACTIONS_BODY } as Response);
      }
      return Promise.reject(new Error(`Unexpected: ${url}`));
    });

    const { rerender } = renderAt("/warranty");

    // Switch to fleet-b. React re-renders, useEffect cleanup sets ignore=true for fleet-a's
    // effect scope, then starts fleet-b's fetches.
    await act(async () => {
      useFleetFilterMock.mockReturnValue({
        ...DEFAULT_FLEET_FILTER,
        selectedFleetId: "fleet-b",
      });
      rerender(
        <MemoryRouter initialEntries={["/warranty"]}>
          <Routes>
            <Route path="/warranty" element={<WarrantyPage />} />
          </Routes>
        </MemoryRouter>,
      );
    });

    // Fleet-b's recalls data should appear (available=true from RECALLS_BODY).
    await waitFor(
      () => expect(screen.getByTestId("recalls-tab").getAttribute("data-available")).toBe("true"),
      { timeout: 3000 },
    );

    // Now release fleet-a's pending responses. Because ignore=true in fleet-a's effect scope,
    // these should not call setState and should not overwrite fleet-b's data.
    await act(async () => {
      for (const resolve of fleetAResolvers) {
        resolve({
          ok: true,
          json: async () => ({ available: false, campaigns: [] }),
        } as Response);
      }
    });

    // Fleet-b's data (available=true) must still be shown, not overwritten by fleet-a's
    // available=false response.
    expect(screen.getByTestId("recalls-tab").getAttribute("data-available")).toBe("true");
  });

  it("all three sources resolved: recommendations tab available (baseline for mutation guard)", async () => {
    // All three resolve immediately — recommendations tab available from the start.
    mockFetch.mockImplementation((input) => {
      const url = String(input);
      if (url.includes("/recalls") && !url.includes("/actions"))
        return Promise.resolve({ ok: true, json: async () => RECALLS_BODY } as Response);
      if (url.includes("/actions") && !url.includes("/claims"))
        return Promise.resolve({ ok: true, json: async () => ACTIONS_BODY } as Response);
      if (url.includes("/warranty/claims"))
        return Promise.resolve({ ok: true, json: async () => ({ available: true, claims: [] }) } as Response);
      return Promise.reject(new Error(`Unexpected: ${url}`));
    });

    renderAt("/warranty?tab=recommendations");

    await waitFor(
      () => expect(screen.getByTestId("recall-queue")).toBeInTheDocument(),
      { timeout: 3000 },
    );
  });

});
