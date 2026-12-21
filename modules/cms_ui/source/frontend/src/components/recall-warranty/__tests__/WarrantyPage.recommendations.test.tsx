// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Recalls & Coverage shows the Fleet Intelligence recommendations queue for recall, warranty and
// health items (AVX spec 2026-10-02-fi-action-queue-stage-a, Group 5). Until 2026-10-04 that
// queue was mounted only in the unrouted RecallDashboard, so no page showed it, and the
// overview's recall/warranty/health links opened a page without it. These tests pin both halves:
// the page has the tab, and every overview link for those features lands on a queue that shows
// that feature.

import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation, useNavigationType } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
// The panel is tested in ActionQueuePanel.test.tsx. Here the real RecallActionQueue mounts it, so
// the stub records which features the page's queue reads.
vi.mock("../../fleet-intelligence/action-queue/ActionQueuePanel", () => ({
  default: ({ features }: { features: string[] }) => (
    <div data-testid="recall-queue" data-features={features.join(",")}>recall queue</div>
  ),
}));
vi.mock("../RecallsTab", () => ({
  default: () => <div data-testid="recalls-tab">recalls</div>,
}));
vi.mock("../WarrantyTab", () => ({
  default: () => <div data-testid="warranty-tab">warranty</div>,
}));

import { authFetch } from "../../../utils/authFetch";
import WarrantyPage from "../WarrantyPage";
import { FEATURE_ROUTE } from "../../fleet-intelligence/overview/overviewTypes";

const mockFetch = authFetch as unknown as ReturnType<typeof vi.fn>;

const LocationProbe = () => {
  const { pathname, search } = useLocation();
  return (
    <>
      <div data-testid="location">{pathname + search}</div>
      <div data-testid="nav-type">{useNavigationType()}</div>
    </>
  );
};

function renderAt(url: string) {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route path="/warranty" element={<><WarrantyPage /><LocationProbe /></>} />
      </Routes>
    </MemoryRouter>,
  );
}

const loaded = () => waitFor(() => expect(screen.getByRole("tab", { name: "Recommendations" })).toBeInTheDocument());

beforeEach(() => {
  mockFetch.mockReset();
  mockFetch.mockResolvedValue({ ok: true, json: async () => ({ claims: [], summary: null }) });
});

describe("Recalls & Coverage, Recommendations tab", () => {
  it("has a Recommendations tab; the recalls tab is the default and the queue isn't mounted", async () => {
    renderAt("/warranty");
    await loaded();
    expect(screen.getByTestId("recalls-tab")).toBeInTheDocument();
    expect(screen.queryByTestId("recall-queue")).toBeNull();
  });

  it("?tab=recommendations opens the queue", async () => {
    renderAt("/warranty?tab=recommendations");
    await loaded();
    expect(screen.getByTestId("recall-queue")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Recommendations" })).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByTestId("recalls-tab")).toBeNull();
  });

  it("clicking the tab shows the queue and replaces the URL with the tab in it", async () => {
    renderAt("/warranty");
    await loaded();
    act(() => {
      fireEvent.click(screen.getByRole("tab", { name: "Recommendations" }));
    });
    expect(screen.getByTestId("recall-queue")).toBeInTheDocument();
    expect(screen.getByTestId("location").textContent).toBe("/warranty?tab=recommendations");
    // Switching tabs doesn't add history entries.
    expect(screen.getByTestId("nav-type").textContent).toBe("REPLACE");
  });

  it("going back to Recalls tab removes the tab from the URL and keeps other params", async () => {
    renderAt("/warranty?tab=recommendations&vin=MRDN0000000000101");
    await loaded();
    act(() => {
      fireEvent.click(screen.getByRole("tab", { name: /^Recalls/ }));
    });
    expect(screen.getByTestId("recalls-tab")).toBeInTheDocument();
    expect(screen.getByTestId("location").textContent).toBe("/warranty?vin=MRDN0000000000101");
    expect(screen.getByTestId("nav-type").textContent).toBe("REPLACE");
  });

  it("an unknown tab falls back to the recalls tab", async () => {
    renderAt("/warranty?tab=nope");
    await loaded();
    expect(screen.getByTestId("recalls-tab")).toBeInTheDocument();
    expect(screen.queryByTestId("recall-queue")).toBeNull();
  });

  it("its queue reads recall and warranty items only (health items moved to the Service page)", async () => {
    renderAt(FEATURE_ROUTE.recall);
    await loaded();
    const features = screen.getByTestId("recall-queue").getAttribute("data-features")!.split(",");
    expect(features).toEqual(["recall", "warranty"]);
    expect(FEATURE_ROUTE.health).toBe("/alerts/maintenance?tab=health");
    expect(FEATURE_ROUTE["fleet-health"]).toBe("/alerts/maintenance?tab=recommendations");
  });

  it.each(["recall", "warranty"] as const)(
    "the overview's %s link opens a queue that reads %s items",
    async (feature) => {
      renderAt(FEATURE_ROUTE[feature]);
      await loaded();
      const features = screen.getByTestId("recall-queue").getAttribute("data-features")!.split(",");
      expect(features).toContain(feature);
    },
  );
});
