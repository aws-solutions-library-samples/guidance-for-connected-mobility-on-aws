// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// G7-D17 / W4 (G7F1.12): a book_fleet_service item with dealer_id: null gets
// RecallDealerPicker; confirming sends decide(item, "override", {dealer_id}).
// A book_fleet_service item with a dealer_id keeps one-click Approve (control).
// needsDealerPick back to recall-only (isRecallService alone) must fail these tests.

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach, type Mock } from "vitest";
import { fireEvent } from "@testing-library/react";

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

// Stub dealer picker: clicking "Pick dealer" calls onConfirm("DLR-TEST").
vi.mock("./RecallDealerPicker", () => ({
  RecallDealerPicker: ({ onConfirm }: { onConfirm: (d: string) => void }) => (
    <button data-testid="picker-confirm" onClick={() => onConfirm("DLR-TEST")}>
      Pick dealer
    </button>
  ),
}));

vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-A" })),
}));
vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({
    isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
  })),
}));
vi.mock("../../tco/AutoApprovalRules", () => ({ default: () => <div data-testid="rules-stub" /> }));

import { approveItem, fetchQueue } from "./actionQueueApi";
import ActionQueuePanel from "./ActionQueuePanel";
import type { QueueItem, QueueResponse } from "./actionQueueApi";

function makeItem(overrides: Partial<QueueItem> = {}): QueueItem {
  return {
    findingId: "FID-FS",
    agentId: "agent-fi-fleet-health",
    findingKind: "fleet.health.service",
    feature: "fleet-health",
    severity: "p0",
    confidence: "high",
    headline: "Book fleet service",
    detail: null,
    computedAt: "2026-10-10T02:00:00Z",
    expiresAt: null,
    agentVersion: "0.1.0",
    vin: "VIN-FS-001",
    location: null,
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
    recommendedAction: {
      actionKind: "book_fleet_service",
      targetSystem: "dms",
      parameters: { dealer_id: null },
      estimatedValueUsd: null,
      estimatedValueBasis: null,
    },
    ...overrides,
  };
}

function makeResponse(items: QueueItem[]): QueueResponse {
  return {
    queueState: "data",
    checkedAt: "2026-10-10T15:00:00Z",
    asOf: "2026-10-10T14:51:49Z",
    fleetsChecked: 1,
    items,
    summary: {
      total: items.length,
      awaitingDecision: items.length,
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

describe("ActionQueuePanel — book_fleet_service with null dealer_id (G7-D17, W4, G7F1.12)", () => {
  beforeEach(() => vi.clearAllMocks());

  it("shows RecallDealerPicker for book_fleet_service when dealer_id is null, confirm sends override with dealer_id", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([makeItem()]));
    (approveItem as Mock).mockResolvedValueOnce({
      decision: {},
      item: makeItem({ queueStatus: "overridden" }),
    });
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await screen.findByTestId("headline-FID-FS");
    // Clicking Approve opens the picker, not an immediate approve.
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    // RecallDealerPicker (stubbed) is now visible.
    expect(await screen.findByTestId("picker-confirm")).toBeInTheDocument();
    // Confirming with the stub's dealer id sends override with that dealer_id.
    fireEvent.click(screen.getByTestId("picker-confirm"));
    await waitFor(() =>
      expect(approveItem).toHaveBeenCalledWith("FID-FS", { dealer_id: "DLR-TEST" }),
    );
  });

  it("book_fleet_service with a set dealer_id keeps one-click Approve — no picker (control)", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([
        makeItem({
          findingId: "FID-FS-DEALER",
          recommendedAction: {
            actionKind: "book_fleet_service",
            targetSystem: "dms",
            parameters: { dealer_id: "DLR-001" },
            estimatedValueUsd: null,
            estimatedValueBasis: null,
          },
        }),
      ]),
    );
    (approveItem as Mock).mockResolvedValueOnce({
      decision: {},
      item: makeItem({ findingId: "FID-FS-DEALER", queueStatus: "approved" }),
    });
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await screen.findByTestId("headline-FID-FS-DEALER");
    // Clicking Approve calls approveItem directly (no picker for a set dealer_id).
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() =>
      expect(approveItem).toHaveBeenCalledWith("FID-FS-DEALER", undefined),
    );
    // The picker was never shown.
    expect(screen.queryByTestId("picker-confirm")).not.toBeInTheDocument();
  });
});
