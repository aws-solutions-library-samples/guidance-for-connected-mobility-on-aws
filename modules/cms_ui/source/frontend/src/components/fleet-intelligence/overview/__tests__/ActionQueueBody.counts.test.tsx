// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Stage C: Action Queue tile shows figures from counts (D6) when present, or
// from items (D7), and shows the "top N of M" note only when the list is cut.
// ActionQueueBody is not exported; render through FleetIntelligenceOverview
// with injected sources. Mutations C1 and C2.

import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

// ── mocks ─────────────────────────────────────────────────────────────────────
const fleetFilter = vi.hoisted(() => ({ selectedFleetId: "__all__" }));
// The Action Queue tile reads the user's role since spec 2026-10-30-fi-queue-tile-approve; these
// tests render without an auth provider, so give them a viewer (the tile stays read-only, as before).
vi.mock("../../../../auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: false, isOperator: false, isViewer: true, isGuest: false, isConnectAgent: false,
    isEngineer: false, isDispatcher: false, canWrite: false, fleetIds: [],
  }),
}));
vi.mock("../../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: () => ({
    selectedFleetId: fleetFilter.selectedFleetId,
    setSelectedFleetId: () => {},
    pickerLockReason: null,
    setPickerLockReason: () => {},
    fleetList: { status: "loaded", fleets: [] },
    setFleetList: () => {},
  }),
}));
vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));

import { FleetIntelligenceOverview, fmtUsd } from "../FleetIntelligenceOverview";
import type { OverviewSources } from "../overviewSources";
import { unavailable, type TileResult } from "../tileContract";
import type { ActionQueueCounts, ActionQueueData, QueueItem, TileId } from "../overviewTypes";
import { TILE_ORDER } from "../overviewTypes";
import { fmtCount } from "../overviewFormat";

const AS_OF = "2026-10-02T02:00:00Z";

// ── fixtures ──────────────────────────────────────────────────────────────────

function makeItem(id: string, overrides: Partial<QueueItem> = {}): QueueItem {
  return {
    id,
    priority: "Critical",
    feature: "cost",
    agent: "FI Cost Agent",
    recommendation: `Fix ${id}`,
    fleet: "—",
    estimated_value_usd: 100,
    value_kind: "savings",
    operator_required_reason: null,
    computed_at: AS_OF,
    evidence: [],
    agent_version: "0.1.0",
    ...overrides,
  };
}

/** 25 items, all Critical/cost/savings/$100. countsFromItems would give pending=25, savings=$2,500. */
const ITEMS_25: QueueItem[] = Array.from({ length: 25 }, (_, i) => makeItem(`item-${i}`));

/** 5 items — for the "counts.pending equals items.length" case. */
const ITEMS_5: QueueItem[] = Array.from({ length: 5 }, (_, i) => makeItem(`small-${i}`));

/**
 * Counts for 40 pending items — more than ITEMS_25. Savings and recovery differ
 * from what countsFromItems(ITEMS_25) would produce ($5,000 / $800 vs $2,500 / $0),
 * so reading counts vs reading items gives different numbers.
 */
const COUNTS_40: ActionQueueCounts = {
  pending: 40,
  needs_you: 3,
  agents: 2,
  savings_usd: 5000,
  recovery_usd: 800,
  by_priority: {
    Critical: { count: 15, value_usd: 3000 },
    High: { count: 10, value_usd: 1500 },
    Medium: { count: 10, value_usd: 500 },
    Low: { count: 5, value_usd: 0 },
  },
};

/**
 * Counts for exactly ITEMS_5.length=5 pending items.
 * items.length (5) < counts.pending (5) is false → no note.
 */
const COUNTS_5: ActionQueueCounts = {
  pending: 5,
  needs_you: 0,
  agents: 1,
  savings_usd: 500,
  recovery_usd: 0,
  by_priority: {
    Critical: { count: 5, value_usd: 500 },
    High: { count: 0, value_usd: 0 },
    Medium: { count: 0, value_usd: 0 },
    Low: { count: 0, value_usd: 0 },
  },
};

// ── helpers ───────────────────────────────────────────────────────────────────

const resolved = <T,>(r: TileResult<T>) => vi.fn(async () => r);

/** All sources except actionQueue return unavailable. */
function sourcesWithQueue(data: ActionQueueData): OverviewSources {
  const u = unavailable("test only");
  return {
    actionQueue: resolved({ state: "data", as_of: AS_OF, data }),
    recalls: resolved(u),
    cost: resolved(u),
    utilization: resolved(u),
    warranty: resolved(u),
    lifecycle: resolved(u),
    activity: resolved(u),
  } as unknown as OverviewSources;
}

function renderOverview(sources: OverviewSources) {
  render(
    <MemoryRouter initialEntries={["/fleet-intelligence/overview"]}>
      <Routes>
        <Route path="*" element={<FleetIntelligenceOverview sources={sources} />} />
      </Routes>
    </MemoryRouter>,
  );
}

const tile = (id: TileId) => screen.getByTestId(`fi-tile-${id}`);

async function settled() {
  await waitFor(() => {
    for (const id of TILE_ORDER) {
      expect(tile(id).getAttribute("data-tile-state")).not.toBe("loading");
    }
  });
}

// ── tests ─────────────────────────────────────────────────────────────────────

beforeEach(() => {
  fleetFilter.selectedFleetId = "__all__";
});

describe("ActionQueueBody — counts from summary (D6, C1/C2 mutation guards)", () => {
  it(
    "with counts (pending=40) and 25 items: Pending is 40, figures from counts, note shows (C1+C2)",
    async () => {
      renderOverview(sourcesWithQueue({ items: ITEMS_25, counts: COUNTS_40 }));
      await settled();
      const t = tile("actionQueue");

      // C1 guard: Pending comes from counts.pending (40), not items.length (25).
      expect(within(t).getByTestId("aq-pending-value").textContent).toBe(fmtCount(40));

      // Savings and recovery from counts, not from countsFromItems(ITEMS_25).
      expect(within(t).getByTestId("aq-savings-value").textContent).toBe(fmtUsd(5000));
      expect(within(t).getByTestId("aq-recovery-value").textContent).toBe(fmtUsd(800));

      // Per-priority counts from counts.by_priority.
      expect(within(t).getByTestId("aq-group-Critical").textContent).toContain(fmtCount(15));
      expect(within(t).getByTestId("aq-group-High").textContent).toContain(fmtCount(10));
      expect(within(t).getByTestId("aq-group-Medium").textContent).toContain(fmtCount(10));
      expect(within(t).getByTestId("aq-group-Low").textContent).toContain(fmtCount(5));

      // Needs you, the agent count and each group's dollar value come from counts too (review
      // cycle 1 W1): from ITEMS_25 they would read 0, 1 agent and $2,500 for Critical.
      expect(within(t).getByTestId("aq-needs-you-value").textContent).toBe(fmtCount(3));
      expect(within(t).getByTestId("aq-pending").textContent).toContain("From 2 agents");
      expect(within(t).getByTestId("aq-group-Critical").textContent).toContain(`${fmtUsd(3000)} est. value`);
      expect(within(t).getByTestId("aq-group-High").textContent).toContain(`${fmtUsd(1500)} est. value`);
      expect(within(t).getByTestId("aq-group-Medium").textContent).toContain(`${fmtUsd(500)} est. value`);
      expect(within(t).getByTestId("aq-group-Low").textContent).toContain("No dollar value");

      // C2 guard: note present because items.length (25) < counts.pending (40).
      const note = within(t).getByTestId("aq-top-note");
      expect(note.textContent).toContain(
        `Showing the ${fmtCount(25)} highest-priority of ${fmtCount(40)}.`,
      );
    },
  );

  it("the cut list names each Action Queue screen with its count and links to it (user, 2026-10-29)", async () => {
    // 40 awaiting: cost 20, recall 5 + warranty 3 (one screen), rebalancing 2, fleet health 10.
    const counts: ActionQueueCounts = {
      ...COUNTS_40,
      by_feature: { cost: 20, recall: 5, warranty: 3, rebalancing: 2, "fleet-health": 10 },
    };
    renderOverview(sourcesWithQueue({ items: ITEMS_25, counts }));
    await settled();
    const note = within(tile("actionQueue")).getByTestId("aq-top-note");

    expect(note.textContent).toBe(
      `Showing the ${fmtCount(25)} highest-priority of ${fmtCount(40)}. By screen: `
      + "Cost actions (20), Rebalancing actions (2), Recall & warranty actions (8), Fleet health actions (10).",
    );
    expect(note.textContent).not.toContain("lists them all");
    const links = within(note).getAllByRole("link");
    expect(links.map((a) => [a.textContent, a.getAttribute("href")])).toEqual([
      ["Cost actions (20)", "/fleet-costs/actions"],
      ["Rebalancing actions (2)", "/fleet-rebalancing/actions"],
      ["Recall & warranty actions (8)", "/warranty?tab=recommendations"],
      ["Fleet health actions (10)", "/alerts/maintenance?tab=recommendations"],
    ]);
  });

  it("with no counts: Pending and figures from items, no note", async () => {
    // No counts → countsFromItems(ITEMS_25): pending=25, savings=$2,500, recovery=$0.
    renderOverview(sourcesWithQueue({ items: ITEMS_25 }));
    await settled();
    const t = tile("actionQueue");

    expect(within(t).getByTestId("aq-pending-value").textContent).toBe(fmtCount(25));
    expect(within(t).getByTestId("aq-savings-value").textContent).toBe(fmtUsd(25 * 100));
    expect(within(t).getByTestId("aq-recovery-value").textContent).toBe(fmtUsd(0));

    // countsFromItems.pending === items.length, so items.length < pending is false.
    expect(within(t).queryByTestId("aq-top-note")).toBeNull();
  });

  it("with counts.pending equal to items.length: no note", async () => {
    // items.length (5) < counts.pending (5) is false.
    renderOverview(sourcesWithQueue({ items: ITEMS_5, counts: COUNTS_5 }));
    await settled();
    const t = tile("actionQueue");

    expect(within(t).getByTestId("aq-pending-value").textContent).toBe(fmtCount(5));
    expect(within(t).queryByTestId("aq-top-note")).toBeNull();
  });
});
