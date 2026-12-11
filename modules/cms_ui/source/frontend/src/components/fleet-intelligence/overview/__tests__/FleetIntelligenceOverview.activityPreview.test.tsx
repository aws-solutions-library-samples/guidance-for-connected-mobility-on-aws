// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED tests for spec 2026-10-29-fi-agent-activity-paging D3:
//   The Activity tile shows "Showing the newest N of M." when total > entries,
//   and has a header link "All agent activity" → /fleet-intelligence/activity.
//
// Failure reasons (not import/syntax errors):
//   Q1: ActivityBody does not render the "Showing the newest N of M." sentence
//   Q2: OverviewTile for activity has links=[], so "All agent activity" link is absent

import React from "react";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

// Minimal mocks so the page can mount.
vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));

const fleetFilter = vi.hoisted(() => ({ selectedFleetId: "__all__", fleetList: null as unknown }));
vi.mock("../../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: () => ({
    selectedFleetId: fleetFilter.selectedFleetId,
    setSelectedFleetId: () => {},
    pickerLockReason: null,
    setPickerLockReason: () => {},
    fleetList: JSON.parse(JSON.stringify(fleetFilter.fleetList ?? { status: "failed" })),
    setFleetList: () => {},
  }),
}));

import { FleetIntelligenceOverview } from "../FleetIntelligenceOverview";
import { ACTIVITY_ROUTE } from "../overviewTypes";
import type { TileResult } from "../tileContract";
import type { ActivityFeedData, FeedEntry, OverviewTileData } from "../overviewTypes";
import type { OverviewSources } from "../overviewSources";
import { NOT_CONNECTED_REASON } from "../overviewSources";

const NOW = new Date(2026, 9, 29, 10, 0);

/** A minimal FeedEntry for testing. */
function makeEntry(id: string): FeedEntry {
  return {
    id,
    agent: "FI Cost Agent",
    feature: "cost",
    message: `Recommendation ${id}`,
    tone: "info",
    computed_at: "2026-10-29T00:00:00Z",
    evidence: [],
    agent_version: "0.1.0",
  };
}

/** Tile helper from the existing test pattern: get a tile by its tileId. */
function tile(id: keyof OverviewTileData): HTMLElement {
  return document.querySelector(`[data-testid="fi-tile-${id}"]`) as HTMLElement;
}

/** Build a sources override where all tiles return unavailable except activity. */
function sourcesWithActivity(activityResult: TileResult<ActivityFeedData>): OverviewSources {
  const never = () => new Promise<never>(() => {});
  const unavail = async () => ({ state: "unavailable" as const, reason: NOT_CONNECTED_REASON });
  return {
    cost: unavail,
    lifecycle: unavail,
    actionQueue: unavail,
    recalls: unavail,
    warranty: unavail,
    utilization: never,
    activity: async () => activityResult,
  };
}

function renderPage(sources: OverviewSources) {
  fleetFilter.selectedFleetId = "__all__";
  fleetFilter.fleetList = { status: "failed" };
  render(
    <MemoryRouter>
      <FleetIntelligenceOverview sources={sources} now={NOW} />
    </MemoryRouter>,
  );
}

// ─── Q1: "Showing the newest N of M." sentence ───────────────────────────────

describe("Activity tile — Q1: 'Showing the newest N of M.' sentence", () => {
  it("shows the sentence when data.total (8476) is greater than entries count (10)", async () => {
    const entries = Array.from({ length: 10 }, (_, i) => makeEntry(`E${i}`));
    const sources = sourcesWithActivity({
      state: "data",
      as_of: "2026-10-29T00:00:00Z",
      data: { entries, total: 8476 },
    });
    renderPage(sources);

    // Wait for the tile to reach data state.
    await screen.findByTestId("fi-tile-activity-as-of");

    // Q1 (red): ActivityBody doesn't render this sentence → test fails here.
    expect(
      within(tile("activity")).queryByText(/Showing the newest 10 of 8,476\./),
    ).toBeInTheDocument();
  });

  it("does not show the sentence when total <= entries.length", async () => {
    const entries = [makeEntry("E0"), makeEntry("E1"), makeEntry("E2")];
    const sources = sourcesWithActivity({
      state: "data",
      as_of: "2026-10-29T00:00:00Z",
      data: { entries, total: 3 },
    });
    renderPage(sources);
    await screen.findByTestId("fi-tile-activity-as-of");

    // This should pass (no sentence for total <= entries.length).
    // We assert it's absent; this should still pass once Q1 is implemented correctly.
    expect(
      within(tile("activity")).queryByText(/Showing the newest/),
    ).not.toBeInTheDocument();
  });

  it("does not show the sentence when total is absent (older main_api)", async () => {
    // total is optional (ActivityFeedData.total?); absent = the old 100-cap behaviour.
    const entries = Array.from({ length: 10 }, (_, i) => makeEntry(`E${i}`));
    const sources = sourcesWithActivity({
      state: "data",
      as_of: "2026-10-29T00:00:00Z",
      data: { entries },  // no total field
    });
    renderPage(sources);
    await screen.findByTestId("fi-tile-activity-as-of");

    expect(
      within(tile("activity")).queryByText(/Showing the newest/),
    ).not.toBeInTheDocument();
  });
});

// ─── Q2: "All agent activity" header link ────────────────────────────────────

describe("Activity tile — Q2: header link 'All agent activity' → ACTIVITY_ROUTE", () => {
  it("renders a link with text 'All agent activity' pointing to ACTIVITY_ROUTE", async () => {
    const entries = Array.from({ length: 10 }, (_, i) => makeEntry(`E${i}`));
    const sources = sourcesWithActivity({
      state: "data",
      as_of: "2026-10-29T00:00:00Z",
      data: { entries, total: 8476 },
    });
    renderPage(sources);
    await screen.findByTestId("fi-tile-activity-as-of");

    const actTile = tile("activity");
    // Q2 (red): OverviewTile's links=[] for activity → the link doesn't exist yet.
    const link = within(actTile).queryByRole("link", { name: "All agent activity" });
    expect(link).toBeInTheDocument();
    expect(link!.getAttribute("href")).toBe(ACTIVITY_ROUTE);
  });

  it("ACTIVITY_ROUTE is /fleet-intelligence/activity", () => {
    // Pin the constant so a rename doesn't silently change the link destination.
    expect(ACTIVITY_ROUTE).toBe("/fleet-intelligence/activity");
  });
});
