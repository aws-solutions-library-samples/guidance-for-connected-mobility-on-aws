// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// W5: panel-level test — a group with 1 success + 1 failure stays mounted.
// The group component tracks itemErrors, so it does not unmount when only one
// item in the group was approved; the failure reason stays visible.

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach, type Mock } from "vitest";
import { fireEvent } from "@testing-library/react";

vi.mock("./actionQueueApi", () => ({
  fetchQueue: vi.fn(),
  approveItem: vi.fn(),
  declineItem: vi.fn(),
  NO_REASON: "AVX did not record a reason.",
  STALLED_REASON: "AVX recorded this approval, but the system it was sent to never reported back.",
  QueueApiError: class QueueApiError extends Error {
    constructor(readonly status: number, readonly code: string,
      readonly body: Record<string, unknown> = {}) { super(code); }
  },
}));

// Stub out the dealer picker so the test doesn't need a network call.
vi.mock("./RecallDealerPicker", () => ({
  RecallDealerPicker: ({ onConfirm }: { onConfirm: (d: string) => void }) =>
    <button data-testid="picker-confirm" onClick={() => onConfirm("DLR-TEST")}>Pick dealer</button>,
}));

vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-A" })),
}));
vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({ isAdmin: false, isOperator: true, isViewer: false,
    isGuest: false, canWrite: true })),
}));
vi.mock("../../tco/AutoApprovalRules", () => ({ default: () => <div data-testid="rules-stub" /> }));

import { approveItem, fetchQueue, QueueApiError } from "./actionQueueApi";
import ActionQueuePanel from "./ActionQueuePanel";
import type { QueueItem, QueueResponse } from "./actionQueueApi";

function makeItem(overrides: Partial<QueueItem> = {}): QueueItem {
  return {
    findingId: "ID", agentId: "a", findingKind: "recall.item", feature: "recall",
    severity: "attention", confidence: "high", headline: "Recall", detail: null,
    computedAt: "2026-10-03T02:00:00Z", expiresAt: null, agentVersion: "0.1.0",
    vin: "VIN-001", location: null, recommendedAction: {
      actionKind: "book_recall_service", targetSystem: "dms",
      parameters: { dealer_id: "DLR-001" }, estimatedValueUsd: null, estimatedValueBasis: null,
    },
    informational: false, autoApprovable: false, operatorRequiredReason: null,
    disclosureTxt: null, evidence: [], evidenceTotal: 0,
    queueStatus: "pending", statusReason: null, errorStatus: null, decision: null,
    ...overrides,
  };
}

// Distinct VINs: a recall group spans vehicles (G3-23); two members on one VIN with the
// same (campaign, item, slot, attempt) is a state AVX can't produce and the queue dedups.
function recallGroupItem(findingId: string, vin: string): QueueItem {
  return makeItem({
    findingId, vin, headline: `Book recall ${findingId}`,
    evidence: [{ kind: "recall.item",
      value: { campaign_id: "MRD-2024-001", item: "ITEM-A", attempt: 1 },
      source: null, computedAt: null as never, provenance: null, vin: null }],
  });
}

function makeResponse(items: QueueItem[]): QueueResponse {
  return {
    queueState: "data", checkedAt: "2026-10-03T15:00:00Z", asOf: "2026-10-03T14:51:49Z",
    fleetsChecked: 1, items,
    summary: { total: items.length, awaitingDecision: 0, informational: 0,
      byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null },
    activity: [], activityTotal: 0, agents: [], neverRan: [],
  };
}

describe("W5: group stays mounted after 1-success/1-failure partial approval", () => {
  beforeEach(() => vi.clearAllMocks());

  it("group-err for the failed item is present after one item approves and the other errors", async () => {
    const item1 = recallGroupItem("FIND-A", "MRDN0000000000101");
    const item2 = recallGroupItem("FIND-B", "MRDN0000000000102");
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([item1, item2]));
    (approveItem as Mock)
      .mockResolvedValueOnce({ decision: {}, item: { ...item1, queueStatus: "approved" as const } })
      .mockRejectedValueOnce(new QueueApiError(409, "already_decided"));

    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByTestId("recall-group-label");
    // Select both items in the group (first occurrence is in RecallGroupApprove).
    fireEvent.click(screen.getAllByText(item1.headline)[0]);
    fireEvent.click(screen.getAllByText(item2.headline)[0]);
    fireEvent.click(screen.getByTestId("group-approve-btn"));
    fireEvent.click(await screen.findByTestId("picker-confirm"));
    // The failed item's error alert must still be visible (group not unmounted).
    await waitFor(() =>
      expect(screen.queryByTestId(`group-err-${item2.findingId}`)).toBeInTheDocument());
  });
});
