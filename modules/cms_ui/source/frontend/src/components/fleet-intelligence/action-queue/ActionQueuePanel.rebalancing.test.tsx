// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for rebalancing move items in ActionQueuePanel:
//   step 2 – move columns (from/to, costs, net benefit, timing)
//   step 3 – vehicle picker (subset approve, empty subset refused)
//   step 4 – card-pair rule (same (from, to) twins → one card)
//
// Mutations each test is designed to catch (described inline):
//   M1 "approve sends the full list after unticking one" — tests the picker subset
//   M2 "a missing transfer cost shown as $0"            — tests fmtUsd(null) → "—"
//   M3 "the twin shown as two cards"                    — tests card-pair grouping
//   M4 "an empty subset allowed"                        — tests disabled when 0 ticked

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { fireEvent, act } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach, type Mock } from "vitest";

// ─── Module mocks ──────────────────────────────────────────────────────────────

vi.mock("./actionQueueApi", () => ({
  fetchQueue: vi.fn(),
  approveItem: vi.fn(),
  declineItem: vi.fn(),
  NO_REASON: "AVX did not record a reason.",
  STALLED_REASON:
    "AVX recorded this approval, but the system it was sent to never reported back.",
  QueueApiError: class QueueApiError extends Error {
    constructor(
      readonly status: number,
      readonly code: string,
      readonly body: Record<string, unknown> = {},
    ) {
      super(code);
    }
  },
}));

vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-RENTAL" })),
}));

vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({
    isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
  })),
}));

vi.mock("../../tco/AutoApprovalRules", () => ({
  default: () => <div data-testid="rules-stub" />,
}));

// The dealer picker is used by recall items; stub it so it doesn't interfere.
vi.mock("./RecallDealerPicker", () => ({
  RecallDealerPicker: ({ onCancel }: { onCancel: () => void }) => (
    <button data-testid="dealer-picker-cancel" onClick={onCancel}>Cancel dealer</button>
  ),
}));

// ─── Imports after mocks ───────────────────────────────────────────────────────

import { approveItem, fetchQueue } from "./actionQueueApi";
import ActionQueuePanel from "./ActionQueuePanel";
import { fmtUsd, parseMoveLocations } from "./ActionQueuePanel";
import type { QueueItem, QueueResponse } from "./actionQueueApi";

// ─── Helpers ──────────────────────────────────────────────────────────────────

const VIN_A = "MRDNAAA0000000001";
const VIN_B = "MRDNAAA0000000002";
const VIN_C = "MRDNAAA0000000003";

function makeMoveItem(overrides: Partial<QueueItem> = {}): QueueItem {
  return {
    findingId: "AVX-FIND-MOVE-01",
    agentId: "agent-fi-rebalancing",
    findingKind: "fleet.rebalance.move",
    feature: "rebalancing",
    severity: "attention",
    confidence: "high",
    headline: "Move 3 vehicles from Hub A to Downtown B: Downtown B short 2 vehicles from Mon 14 Oct",
    detail: null,
    computedAt: "2026-10-14T06:00:00Z",
    expiresAt: null,
    agentVersion: "0.1.0",
    vin: VIN_A,
    location: { fromLocationId: "LOC-HUB-A", toLocationId: "LOC-DT-B" },
    recommendedAction: {
      actionKind: "move_vehicles",
      targetSystem: "cms",
      parameters: {
        fleet_id: "FLEET-RENTAL",
        from_location_id: "LOC-HUB-A",
        to_location_id: "LOC-DT-B",
        vehicle_vins: [VIN_A, VIN_B, VIN_C],
        forecast_week: "2026-W42",
        transfer_cost_usd: 420.50,
        predicted_on_rent_hours_gain: 84.0,
        predicted_turnaways_avoided: 3,
      },
      estimatedValueUsd: 813.00,
      estimatedValueBasis: "forecast on-rent hours recovered at Downtown B less lost at Hub A, 7 days",
    },
    informational: false,
    autoApprovable: false,
    operatorRequiredReason: null,
    disclosureTxt: null,
    evidence: [],
    evidenceTotal: 0,
    queueStatus: "pending",
    statusReason: null,
    errorStatus: null,
    decision: null,
    ...overrides,
  };
}

function makeResponse(items: QueueItem[]): QueueResponse {
  return {
    queueState: "data",
    checkedAt: "2026-10-14T06:05:00Z",
    asOf: "2026-10-14T06:00:00Z",
    fleetsChecked: 1,
    items,
    summary: {
      total: items.length,
      awaitingDecision: items.filter((i) => i.queueStatus === "pending").length,
      informational: 0,
      byStatus: {},
      byFeature: {},
      pendingEstimatedValueUsd: null,
    },
    activity: [],
    activityTotal: 0,
    agents: [],
    neverRan: [],
  };
}

// ─── Step 2: Move columns ──────────────────────────────────────────────────────

describe("ActionQueuePanel – move columns (step 2)", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it("shows transfer cost from parameters.transfer_cost_usd", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([makeMoveItem()]));
    render(<ActionQueuePanel features={["rebalancing"]} />);
    await screen.findByText("Move 3 vehicles from Hub A to Downtown B: Downtown B short 2 vehicles from Mon 14 Oct");
    expect(screen.getByTestId("move-transfer-cost-AVX-FIND-MOVE-01").textContent)
      .toBe("Transfer cost: $420.50");
  });

  it("shows net benefit from estimatedValueUsd", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([makeMoveItem()]));
    render(<ActionQueuePanel features={["rebalancing"]} />);
    await screen.findByText("Move 3 vehicles from Hub A to Downtown B: Downtown B short 2 vehicles from Mon 14 Oct");
    expect(screen.getByTestId("move-net-benefit-AVX-FIND-MOVE-01").textContent)
      .toBe("Net benefit: $813.00");
  });

  it("shows revenue impact = net benefit + transfer cost", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([makeMoveItem()]));
    render(<ActionQueuePanel features={["rebalancing"]} />);
    await screen.findByText("Move 3 vehicles from Hub A to Downtown B: Downtown B short 2 vehicles from Mon 14 Oct");
    // revenue_impact = 813.00 + 420.50 = 1233.50
    expect(screen.getByTestId("move-revenue-impact-AVX-FIND-MOVE-01").textContent)
      .toBe("Revenue impact: $1,233.50");
  });

  /**
   * M2: "a missing transfer cost shown as $0"
   * Mutation: fmtUsd(null) → "$0.00"  (removes the null-guard and returns "$0.00")
   * This test fails on that mutation because it asserts "—".
   */
  it("M2: a null transfer_cost_usd shows as dash — never $0.00", async () => {
    const item = makeMoveItem({
      findingId: "AVX-FIND-MOVE-NULL",
      recommendedAction: {
        actionKind: "move_vehicles",
        targetSystem: "cms",
        parameters: {
          fleet_id: "FLEET-RENTAL",
          vehicle_vins: [VIN_A],
          forecast_week: "2026-W42",
          // transfer_cost_usd intentionally omitted → null/undefined
        },
        estimatedValueUsd: 500.00,
        estimatedValueBasis: "test",
      },
    });
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([item]));
    render(<ActionQueuePanel features={["rebalancing"]} />);
    await screen.findByText("Move 3 vehicles from Hub A to Downtown B: Downtown B short 2 vehicles from Mon 14 Oct");
    const cell = screen.getByTestId("move-transfer-cost-AVX-FIND-MOVE-NULL");
    // Must be dash — never "$0.00"
    expect(cell.textContent).toBe("Transfer cost: —");
    expect(cell.textContent).not.toContain("$0");
  });
});

// ─── fmtUsd unit tests (guards M2 at the formatter level) ─────────────────────

describe("fmtUsd (exported formatter)", () => {
  it("returns — for null", () => { expect(fmtUsd(null)).toBe("—"); });
  it("returns — for undefined", () => { expect(fmtUsd(undefined)).toBe("—"); });
  it("returns $0.00 for the number zero (zero is not missing)", () => {
    expect(fmtUsd(0)).toBe("$0.00");
  });
  it("formats 420.50 correctly", () => { expect(fmtUsd(420.50)).toBe("$420.50"); });
  it("formats 1233.50 with thousands separator", () => {
    expect(fmtUsd(1233.50)).toBe("$1,233.50");
  });
});

// ─── parseMoveLocations unit tests ────────────────────────────────────────────

describe("parseMoveLocations (exported helper)", () => {
  it("extracts from/to names from a standard headline", () => {
    const r = parseMoveLocations(
      "Move 3 vehicles from Hub A to Downtown B: Downtown B short 2 vehicles from Mon",
      "LOC-HUB-A",
      "LOC-DT-B",
    );
    expect(r.from).toBe("Hub A");
    expect(r.to).toBe("Downtown B");
  });

  it("falls back to IDs when the headline does not match", () => {
    const r = parseMoveLocations("Unrecognised headline", "LOC-HUB-A", "LOC-DT-B");
    expect(r.from).toBe("LOC-HUB-A");
    expect(r.to).toBe("LOC-DT-B");
  });
});

// ─── Step 3: Vehicle picker ────────────────────────────────────────────────────

describe("ActionQueuePanel – vehicle picker (step 3)", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  /**
   * M1: "approve sends the full list after unticking one"
   * Mutation: the picker always sends `vins` (all) regardless of the ticked state.
   * This test fails on that mutation: it unticks one VIN and asserts only 2 are sent.
   */
  it("M1: unticking one VIN sends the shorter list, not the full recommendation list", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([makeMoveItem()]));
    (approveItem as Mock).mockResolvedValueOnce({
      item: makeMoveItem({ queueStatus: "approved" }),
      decision: { actionId: "AVX-ACT-001", findingId: "AVX-FIND-MOVE-01", actionKind: "move_vehicles",
        targetSystem: null, status: "approved", decision: "approved", decidedByKind: "operator",
        decidedByYou: true, createdAt: null, updatedAt: null, targetRef: null, auditTrail: [] },
    });
    render(<ActionQueuePanel features={["rebalancing"]} />);
    await screen.findByText("Move 3 vehicles from Hub A to Downtown B: Downtown B short 2 vehicles from Mon 14 Oct");

    // Click Approve to open the picker
    const approveBtn = screen.getByRole("button", { name: /^Approve$/i });
    fireEvent.click(approveBtn);

    // Picker shows all 3 VINs checked
    await screen.findByTestId(`move-vin-${VIN_A}`);
    expect(screen.getByTestId(`move-vin-${VIN_A}`)).toBeInTheDocument();
    expect(screen.getByTestId(`move-vin-${VIN_B}`)).toBeInTheDocument();
    expect(screen.getByTestId(`move-vin-${VIN_C}`)).toBeInTheDocument();

    // Untick VIN_C by clicking its checkbox (3rd of 3)
    const checkboxes = screen.getAllByRole("checkbox");
    // checkboxes are: VIN_A (idx 0), VIN_B (idx 1), VIN_C (idx 2)
    await act(async () => { fireEvent.click(checkboxes[2]); });

    // Confirm with the remaining 2 VINs
    const confirmBtn = screen.getByTestId("move-picker-confirm");
    await act(async () => { fireEvent.click(confirmBtn); });

    await waitFor(() => {
      expect(approveItem).toHaveBeenCalledTimes(1);
      const call = (approveItem as Mock).mock.calls[0] as [string, Record<string, unknown>];
      expect(call[1]).toEqual({ vehicle_vins: [VIN_A, VIN_B] });
      // Must NOT include VIN_C
      expect((call[1].vehicle_vins as string[])).not.toContain(VIN_C);
    });
  });

  /**
   * M4: "an empty subset allowed"
   * Mutation: removes the `disabled={selected.length === 0}` guard from MoveVehiclesPicker.
   * This test fails on that mutation: the button stays disabled with 0 ticked.
   */
  it("M4: the picker's confirm button is disabled when no VINs are ticked", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([makeMoveItem()]));
    render(<ActionQueuePanel features={["rebalancing"]} />);
    await screen.findByText("Move 3 vehicles from Hub A to Downtown B: Downtown B short 2 vehicles from Mon 14 Oct");

    // Open the picker
    fireEvent.click(screen.getByRole("button", { name: /^Approve$/i }));
    await screen.findByTestId("move-picker-confirm");

    // Untick all three VINs (checkboxes appear in order: VIN_A, VIN_B, VIN_C)
    const checkboxes = screen.getAllByRole("checkbox");
    await act(async () => {
      for (const cb of checkboxes) { fireEvent.click(cb); }
    });

    // Confirm button must be disabled
    await waitFor(() => {
      const confirmBtn = screen.getByTestId("move-picker-confirm");
      expect(confirmBtn).toBeDisabled();
    });
    expect(approveItem).not.toHaveBeenCalled();
  });

  it("approves all VINs when none are unticked", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([makeMoveItem()]));
    (approveItem as Mock).mockResolvedValueOnce({
      item: makeMoveItem({ queueStatus: "approved" }),
      decision: { actionId: "AVX-ACT-001", findingId: "AVX-FIND-MOVE-01", actionKind: "move_vehicles",
        targetSystem: null, status: "approved", decision: "approved", decidedByKind: "operator",
        decidedByYou: true, createdAt: null, updatedAt: null, targetRef: null, auditTrail: [] },
    });
    render(<ActionQueuePanel features={["rebalancing"]} />);
    await screen.findByText("Move 3 vehicles from Hub A to Downtown B: Downtown B short 2 vehicles from Mon 14 Oct");

    fireEvent.click(screen.getByRole("button", { name: /^Approve$/i }));
    await screen.findByTestId("move-picker-confirm");

    // All 3 VINs ticked; confirm immediately
    fireEvent.click(screen.getByTestId("move-picker-confirm"));

    await waitFor(() => {
      const call = (approveItem as Mock).mock.calls[0] as [string, Record<string, unknown>];
      expect(call[1]).toEqual({ vehicle_vins: [VIN_A, VIN_B, VIN_C] });
    });
  });
});

// ─── Step 4: Card-pair rule ────────────────────────────────────────────────────

describe("ActionQueuePanel – card-pair rule (step 4)", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  /**
   * M3: "the twin shown as two cards"
   * Mutation: the movePairs computation skips the < 2 check so items are never grouped,
   * OR the movePairIds exclusion is removed so both items appear as table rows with buttons.
   * This test fails on that mutation because it asserts exactly ONE pair card.
   */
  it("M3: two pending items for the same (from, to) show as one pair card, not two table rows", async () => {
    const item1 = makeMoveItem({
      findingId: "AVX-FIND-MOVE-W42",
      recommendedAction: {
        actionKind: "move_vehicles",
        targetSystem: "cms",
        parameters: {
          fleet_id: "FLEET-RENTAL",
          vehicle_vins: [VIN_A, VIN_B],
          forecast_week: "2026-W42",
          transfer_cost_usd: 420.50,
          predicted_on_rent_hours_gain: 56.0,
          predicted_turnaways_avoided: 2,
        },
        estimatedValueUsd: 542.00,
        estimatedValueBasis: "test",
      },
    });
    const item2 = makeMoveItem({
      findingId: "AVX-FIND-MOVE-W43",
      headline: "Move 1 vehicle from Hub A to Downtown B: Downtown B short 1 vehicle from Mon 21 Oct",
      recommendedAction: {
        actionKind: "move_vehicles",
        targetSystem: "cms",
        parameters: {
          fleet_id: "FLEET-RENTAL",
          vehicle_vins: [VIN_C],
          forecast_week: "2026-W43",
          transfer_cost_usd: 140.17,
          predicted_on_rent_hours_gain: 28.0,
          predicted_turnaways_avoided: 1,
        },
        estimatedValueUsd: 271.00,
        estimatedValueBasis: "test",
      },
    });

    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([item1, item2]));
    render(<ActionQueuePanel features={["rebalancing"]} />);

    // Wait for data to load
    await screen.findByTestId("pair-headline-AVX-FIND-MOVE-W42");

    // ONE pair card must exist — the mutation would create 0 pair cards
    const pairCards = screen.getAllByTestId("move-pair");
    expect(pairCards).toHaveLength(1);

    // Both item headlines appear inside the single pair card
    expect(screen.getByTestId("pair-headline-AVX-FIND-MOVE-W42")).toBeInTheDocument();
    expect(screen.getByTestId("pair-headline-AVX-FIND-MOVE-W43")).toBeInTheDocument();

    // The items must NOT have standalone Approve buttons in the main table
    // (movePairIds excludes them from the actions column).
    // The pair-approve buttons inside the pair card are present instead.
    expect(screen.getByTestId("pair-approve-AVX-FIND-MOVE-W42")).toBeInTheDocument();
    expect(screen.getByTestId("pair-approve-AVX-FIND-MOVE-W43")).toBeInTheDocument();

    // c-W2: assert NO standalone Approve buttons in the table for paired items.
    // M1 deletes `if (movePairIds.has(item.findingId)) return null;` and this test
    // would produce 4 Approve buttons (2 table + 2 card) instead of 2 (card only).
    const allApproveButtons = screen.getAllByRole("button", { name: /^Approve$/i });
    // Exactly 2 Approve buttons — the pair-card ones; none from the main table.
    expect(allApproveButtons).toHaveLength(2);
  });

  it("a single pending move item (no twin) is NOT wrapped in a pair card", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([makeMoveItem()]));
    render(<ActionQueuePanel features={["rebalancing"]} />);
    await screen.findByText("Move 3 vehicles from Hub A to Downtown B: Downtown B short 2 vehicles from Mon 14 Oct");
    expect(screen.queryAllByTestId("move-pair")).toHaveLength(0);
  });

  it("two items for different locations (from, to) do NOT pair", async () => {
    const item1 = makeMoveItem({ findingId: "AVX-FIND-MOVE-X1" });
    const item2 = makeMoveItem({
      findingId: "AVX-FIND-MOVE-X2",
      location: { fromLocationId: "LOC-HUB-A", toLocationId: "LOC-DIFFERENT" },
    });
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([item1, item2]));
    render(<ActionQueuePanel features={["rebalancing"]} />);
    // Both items have the same headline text; wait for the first one
    await screen.findByTestId("headline-AVX-FIND-MOVE-X1");
    // No pair card — different locations
    expect(screen.queryAllByTestId("move-pair")).toHaveLength(0);
  });
});
