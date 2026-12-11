// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for MoveLocationPairCard:
//   c-C2 – pair card picker: unticking a VIN sends the shorter vehicle_vins list
//   c-W1 – done-set: after an approve/decline the item no longer offers buttons;
//           a viewer sees "Awaiting decision" not "Closed" for pending items

import React from "react";
import { render, screen, waitFor, act } from "@testing-library/react";
import { fireEvent } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach, type Mock } from "vitest";

vi.mock("./actionQueueApi", () => ({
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

import { approveItem, declineItem } from "./actionQueueApi";
import { MoveLocationPairCard } from "./MoveLocationPairCard";
import type { QueueItem } from "./actionQueueApi";

const VIN_A = "MRDNAAA0000000001";
const VIN_B = "MRDNAAA0000000002";
const VIN_C = "MRDNAAA0000000003";

function makeMoveItem(overrides: Partial<QueueItem> = {}): QueueItem {
  return {
    findingId: "AVX-FIND-MOVE-W42",
    agentId: "agent-fi-rebalancing",
    findingKind: "fleet.rebalance.move",
    feature: "rebalancing",
    severity: "attention",
    confidence: "high",
    headline: "Move 3 vehicles from Hub A to Downtown B: week 42",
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
      },
      estimatedValueUsd: 813.00,
      estimatedValueBasis: "test",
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

function makePair(): [QueueItem, QueueItem] {
  const item1 = makeMoveItem({ findingId: "AVX-FIND-MOVE-W42" });
  const item2 = makeMoveItem({
    findingId: "AVX-FIND-MOVE-W43",
    headline: "Move 1 vehicle from Hub A to Downtown B: week 43",
    recommendedAction: {
      actionKind: "move_vehicles",
      targetSystem: "cms",
      parameters: {
        fleet_id: "FLEET-RENTAL",
        vehicle_vins: [VIN_A],
        forecast_week: "2026-W43",
      },
      estimatedValueUsd: 271.00,
      estimatedValueBasis: "test",
    },
  });
  return [item1, item2];
}

// ─── c-C2: pair card picker sends the ticked subset ──────────────────────────

describe("MoveLocationPairCard – pair-card picker (c-C2)", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  /**
   * c-C2: Mutation M2 changes runApprove(item, vins) → runApprove(item).
   * This test fails on M2 because it asserts approveItem received the shorter list.
   * The test guards the vehicle-subset path for the pair card's own picker, which no
   * prior test exercised (the table picker is guarded by M1 in ActionQueuePanel tests).
   */
  it("c-C2: unticking one VIN in the pair-card picker sends the shorter vehicle_vins list", async () => {
    const [item1, item2] = makePair();
    const onUpdated = vi.fn();
    (approveItem as Mock).mockResolvedValueOnce({
      item: makeMoveItem({ findingId: "AVX-FIND-MOVE-W42", queueStatus: "approved" }),
      decision: {
        actionId: "ACT-1", findingId: "AVX-FIND-MOVE-W42", actionKind: "move_vehicles",
        targetSystem: null, status: "approved", decision: "approved",
        decidedByKind: "operator", decidedByYou: true,
        createdAt: null, updatedAt: null, targetRef: null, auditTrail: [],
      },
    });

    render(
      <MoveLocationPairCard
        items={[item1, item2]}
        pairLabel="Hub A → Downtown B"
        canWrite={true}
        onUpdated={onUpdated}
      />,
    );

    // Click Approve on the first item in the pair card to open the picker
    const approveBtn = screen.getByTestId("pair-approve-AVX-FIND-MOVE-W42");
    fireEvent.click(approveBtn);

    // Picker renders — all 3 VINs ticked
    await screen.findByTestId(`move-vin-${VIN_A}`);

    // Untick VIN_C (3rd checkbox: VIN_A idx 0, VIN_B idx 1, VIN_C idx 2)
    const checkboxes = screen.getAllByRole("checkbox");
    await act(async () => { fireEvent.click(checkboxes[2]); });

    // Confirm with the remaining 2
    const confirmBtn = screen.getByTestId("move-picker-confirm");
    await act(async () => { fireEvent.click(confirmBtn); });

    await waitFor(() => {
      expect(approveItem).toHaveBeenCalledTimes(1);
      const call = (approveItem as Mock).mock.calls[0] as [string, Record<string, unknown>];
      expect(call[0]).toBe("AVX-FIND-MOVE-W42");
      // Must be the shorter list, not the full recommendation
      expect(call[1]).toEqual({ vehicle_vins: [VIN_A, VIN_B] });
      expect((call[1].vehicle_vins as string[])).not.toContain(VIN_C);
    });
  });
});


// ─── c-W1: done-set prevents double-submit; viewer sees correct text ──────────

describe("MoveLocationPairCard – done-set (c-W1)", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  /**
   * c-W1a: After approving item 1, its Approve button must disappear.
   * Without the done-set, items prop still has queueStatus=pending and the button stays.
   * Failing assertion: expect(queryByTestId("pair-approve-AVX-FIND-MOVE-W42")).not.toBeInTheDocument()
   */
  it("c-W1a: after approving item 1, its Approve button disappears and item 2 still has one", async () => {
    const [item1, item2] = makePair();
    const onUpdated = vi.fn();
    (approveItem as Mock).mockResolvedValueOnce({
      item: makeMoveItem({ findingId: "AVX-FIND-MOVE-W42", queueStatus: "approved" }),
      decision: {
        actionId: "ACT-1", findingId: "AVX-FIND-MOVE-W42", actionKind: "move_vehicles",
        targetSystem: null, status: "approved", decision: "approved",
        decidedByKind: "operator", decidedByYou: true,
        createdAt: null, updatedAt: null, targetRef: null, auditTrail: [],
      },
    });

    render(
      <MoveLocationPairCard
        items={[item1, item2]}
        pairLabel="Hub A → Downtown B"
        canWrite={true}
        onUpdated={onUpdated}
      />,
    );

    // Open picker for item 1 and confirm immediately (all VINs)
    fireEvent.click(screen.getByTestId("pair-approve-AVX-FIND-MOVE-W42"));
    await screen.findByTestId("move-picker-confirm");
    await act(async () => { fireEvent.click(screen.getByTestId("move-picker-confirm")); });

    await waitFor(() => {
      // Item 1: done-set gates isActionable → Approve button must be gone
      expect(screen.queryByTestId("pair-approve-AVX-FIND-MOVE-W42")).not.toBeInTheDocument();
    });

    // Item 2 still pending — Approve button still shown
    expect(screen.getByTestId("pair-approve-AVX-FIND-MOVE-W43")).toBeInTheDocument();
    expect(onUpdated).toHaveBeenCalledWith(
      "AVX-FIND-MOVE-W42",
      expect.objectContaining({ queueStatus: "approved" }),
    );
  });

  /**
   * c-W1b: A viewer (canWrite=false) seeing two pending items must NOT see "Closed".
   * Without the fix the else branch shows "Closed" for any !isActionable pending item.
   * Failing assertion: expect(queryAllByText("Closed")).toHaveLength(0)
   */
  it("c-W1b: a viewer seeing two pending items does not see 'Closed'", () => {
    const [item1, item2] = makePair();

    render(
      <MoveLocationPairCard
        items={[item1, item2]}
        pairLabel="Hub A → Downtown B"
        canWrite={false}
        onUpdated={vi.fn()}
      />,
    );

    // Pending items must not be labelled "Closed"
    expect(screen.queryAllByText("Closed")).toHaveLength(0);
    // Pending items must be labelled "Awaiting decision" (cW1b-viewer-says-decided pins this)
    expect(screen.getAllByText("Awaiting decision")).toHaveLength(2);
  });

  /**
   * c-W1c: After declining item 1, both its Approve and Decline buttons must disappear
   * (done-set gates isActionable for the decline path, same as approve). A second click
   * cannot re-post because the buttons are gone.
   * Without the done-set, items prop still has queueStatus=pending and the buttons stay.
   * Failing assertion: expect(queryByTestId("pair-decline-AVX-FIND-MOVE-W42")).not.toBeInTheDocument()
   */
  it("c-W1c: after declining item 1, its Approve and Decline buttons disappear; a second click cannot re-post", async () => {
    const [item1, item2] = makePair();
    const onUpdated = vi.fn();
    (declineItem as Mock).mockResolvedValueOnce({
      item: makeMoveItem({ findingId: "AVX-FIND-MOVE-W42", queueStatus: "rejected" }),
      decision: {
        actionId: "ACT-1", findingId: "AVX-FIND-MOVE-W42", actionKind: "move_vehicles",
        targetSystem: null, status: "declined", decision: "declined",
        decidedByKind: "operator", decidedByYou: true,
        createdAt: null, updatedAt: null, targetRef: null, auditTrail: [],
      },
    });

    render(
      <MoveLocationPairCard
        items={[item1, item2]}
        pairLabel="Hub A → Downtown B"
        canWrite={true}
        onUpdated={onUpdated}
      />,
    );

    // Click Decline on item 1 to open the reason input
    fireEvent.click(screen.getByTestId("pair-decline-AVX-FIND-MOVE-W42"));

    // Confirm decline (no reason)
    const confirmBtn = await screen.findByText("Confirm decline");
    await act(async () => { fireEvent.click(confirmBtn); });

    await waitFor(() => {
      // Item 1: done-set gates isActionable → both buttons must be gone
      expect(screen.queryByTestId("pair-approve-AVX-FIND-MOVE-W42")).not.toBeInTheDocument();
      expect(screen.queryByTestId("pair-decline-AVX-FIND-MOVE-W42")).not.toBeInTheDocument();
    });

    // declineItem was called exactly once; no second call possible (buttons gone)
    expect(declineItem).toHaveBeenCalledTimes(1);
    expect(declineItem).toHaveBeenCalledWith("AVX-FIND-MOVE-W42", undefined);

    // Item 2 still pending — its buttons still shown
    expect(screen.getByTestId("pair-approve-AVX-FIND-MOVE-W43")).toBeInTheDocument();
    expect(screen.getByTestId("pair-decline-AVX-FIND-MOVE-W43")).toBeInTheDocument();
    expect(onUpdated).toHaveBeenCalledWith(
      "AVX-FIND-MOVE-W42",
      expect.objectContaining({ queueStatus: "rejected" }),
    );
  });
});
