// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// G3-23 (review cycle 3, area F): the group-approval key is (campaign_id, item, slot)
// ACROSS vehicles, with no VIN. A VIN in the key turns every group into one-vehicle
// groups, which `arr.length < 2` drops, so group approval silently disappears. Every
// earlier group fixture put all members on one VIN, so that mutant passed.

import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";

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

import { approveItem, fetchQueue } from "./actionQueueApi";
import { useUserRole } from "../../../auth/useUserRole";
import ActionQueuePanel from "./ActionQueuePanel";
import type { QueueItem, QueueResponse } from "./actionQueueApi";

function booking(findingId: string, vin: string): QueueItem {
  return {
    findingId, agentId: "fi_recall_warranty", findingKind: "recall.item", feature: "recall",
    severity: "attention", confidence: "high", headline: `Book recall ${findingId}`, detail: null,
    computedAt: "2026-10-03T02:00:00Z", expiresAt: null, agentVersion: "0.1.0",
    vin, location: null, recommendedAction: {
      actionKind: "book_recall_service", targetSystem: "dms",
      parameters: { dealer_id: "DLR-001" }, estimatedValueUsd: null, estimatedValueBasis: null,
    },
    informational: false, autoApprovable: false, operatorRequiredReason: null,
    disclosureTxt: null,
    evidence: [{ kind: "recall.item",
      value: { campaign_id: "MRD-2024-001", item: "book_recall_service", slot: "book", attempt: 1 },
      source: null, computedAt: null as never, provenance: null, vin: null }],
    evidenceTotal: 1,
    queueStatus: "pending", statusReason: null, errorStatus: null, decision: null,
  };
}

function response(items: QueueItem[]): QueueResponse {
  return {
    queueState: "data", checkedAt: "2026-10-03T15:00:00Z", asOf: "2026-10-03T14:51:49Z",
    fleetsChecked: 1, items,
    summary: { total: items.length, awaitingDecision: items.length, informational: 0,
      byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null },
    activity: [], activityTotal: 0, agents: [], neverRan: [],
  };
}

describe("G3-23: one recall group spans vehicles (no VIN in the group key)", () => {
  beforeEach(() => vi.clearAllMocks());

  it("bookings on two VINs sharing (campaign, item, slot) form one group and approve together", async () => {
    const a = booking("FIND-V1", "MRDN0000000000101");
    const b = booking("FIND-V2", "MRDN0000000000102");
    (fetchQueue as Mock).mockResolvedValueOnce(response([a, b]));
    (approveItem as Mock).mockImplementation(async (id: string) =>
      ({ decision: {}, item: { ...(id === a.findingId ? a : b), queueStatus: "approved" as const } }));

    render(<ActionQueuePanel features={["recall"]} />);
    expect(await screen.findAllByTestId("recall-group-label")).toHaveLength(1);
    // Grouped members carry no row-level Approve button.
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();

    fireEvent.click(screen.getAllByText(a.headline)[0]);
    fireEvent.click(screen.getAllByText(b.headline)[0]);
    fireEvent.click(screen.getByTestId("group-approve-btn"));
    fireEvent.click(await screen.findByTestId("picker-confirm"));

    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    const approved = (approveItem as Mock).mock.calls.map((c) => c[0]).sort();
    expect(approved).toEqual([a.findingId, b.findingId]);
    for (const call of (approveItem as Mock).mock.calls) {
      expect(call[1]).toEqual({ dealer_id: "DLR-TEST" });
    }
  });
});

// Security review cycle 1 (area F) W1: the group card is a write control, so it takes the
// same gate as the per-row Approve/Decline (`canDecideQueue`). Read-only callers still see
// the items in the table, without any way to approve them.
describe("read-only callers get no recall group card", () => {
  const WRITER = { isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true };
  beforeEach(() => { vi.clearAllMocks(); (useUserRole as Mock).mockReturnValue(WRITER); });
  afterEach(() => { (useUserRole as Mock).mockReturnValue(WRITER); });

  const READ_ONLY = {
    "fleet-viewer": { isAdmin: false, isOperator: false, isViewer: true, isGuest: false, canWrite: false },
    "platform-admin who is also a fleet-viewer": { isAdmin: true, isOperator: false, isViewer: true, isGuest: false, canWrite: true },
    "guest": { isAdmin: false, isOperator: false, isViewer: false, isGuest: true, canWrite: false },
    "no operator group": { isAdmin: false, isOperator: false, isViewer: false, isGuest: false, canWrite: true },
  };

  it("control: an operator gets the group card", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(response([
      booking("FIND-V1", "MRDN0000000000101"), booking("FIND-V2", "MRDN0000000000102")]));
    render(<ActionQueuePanel features={["recall"]} />);
    expect(await screen.findAllByTestId("recall-group-label")).toHaveLength(1);
    expect(screen.getByTestId("group-approve-btn")).toBeInTheDocument();
  });

  for (const [who, role] of Object.entries(READ_ONLY)) {
    it(`${who}: no group card, no approve control, items still listed`, async () => {
      (useUserRole as Mock).mockReturnValue(role);
      const a = booking("FIND-V1", "MRDN0000000000101");
      const b = booking("FIND-V2", "MRDN0000000000102");
      (fetchQueue as Mock).mockResolvedValueOnce(response([a, b]));
      render(<ActionQueuePanel features={["recall"]} />);
      await screen.findAllByText(a.headline);
      expect(screen.queryByTestId("recall-group-label")).toBeNull();
      expect(screen.queryByTestId("group-approve-btn")).toBeNull();
      expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
      expect(screen.queryByRole("checkbox")).toBeNull();
      // Both items are still listed, once each (in the table).
      expect(screen.getAllByText(a.headline)).toHaveLength(1);
      expect(screen.getAllByText(b.headline)).toHaveLength(1);
    });
  }
});
