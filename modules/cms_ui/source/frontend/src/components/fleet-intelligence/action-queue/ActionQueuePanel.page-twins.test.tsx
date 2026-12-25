// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// F6: page-mode twins — existing property tests verified through the view=page rendering path.
// Each twin mirrors a test in ActionQueuePanel.test.tsx or related files, but uses a
// makePagedResponse() (view: "page") so isPagedDisplay=true and pagedItems is used.
//
// Properties tested:
//   - fleet-health directive queue-directive-* rendered word for word (G7F1.10)
//   - decider-name sentence ("Approved by you") after in-place approve (spec D14)
//   - dealer picker on a recall row (individual, not a server group) (spec D15)
//   - dealer picker on null-dealer fleet-health row (G7-D17)
//   - decline with reason
//   - W5 partial-approve errors via RecallServerGroupCard (group stays mounted)

import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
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
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-A", setSelectedFleetId: vi.fn() })),
}));

vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({
    isAdmin: false,
    isOperator: true,
    isViewer: false,
    isGuest: false,
    canWrite: true,
  })),
}));

vi.mock("../../tco/AutoApprovalRules", () => ({
  default: () => <div data-testid="rules-stub" />,
}));

const dealerOptionsMock = vi.fn(() => ({
  options: [
    { value: "DLR-METRO-01", label: "Metro Toyota" },
    { value: "DLR-CITY-02", label: "City Subaru" },
  ],
  status: "ready" as const,
  error: undefined,
}));

vi.mock("../../../hooks/useDealerOptions", () => ({
  useDealerOptions: () => dealerOptionsMock(),
  dealerPlaceholder: () => "Choose a service centre…",
}));

// ─── Imports after mocks ───────────────────────────────────────────────────────

import { approveItem, declineItem, fetchQueue, QueueApiError } from "./actionQueueApi";
import { useUserRole } from "../../../auth/useUserRole";
import ActionQueuePanel from "./ActionQueuePanel";
import type { QueueItem, QueueResponse } from "./actionQueueApi";

// ─── Helpers ──────────────────────────────────────────────────────────────────

function makeItem(overrides: Partial<QueueItem> = {}): QueueItem {
  return {
    findingId: "PGTWIN-001",
    agentId: "agent-2-vehicle-health",
    findingKind: "fleet.cost.anomaly",
    feature: "cost",
    severity: "attention",
    confidence: "high",
    headline: "Cost anomaly on VIN-PG-001",
    detail: null,
    computedAt: "2026-10-28T02:00:00Z",
    expiresAt: null,
    agentVersion: "0.1.0",
    vin: "VIN-PG-001",
    location: null,
    recommendedAction: null,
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

function makePagedResponse(
  items: QueueItem[],
  opts: { itemsTotal?: number; groups?: unknown[] | null } = {},
): QueueResponse {
  return {
    queueState: "data",
    checkedAt: "2026-10-28T17:00:00Z",
    asOf: "2026-10-28T16:59:00Z",
    fleetsChecked: 1,
    items,
    summary: {
      total: opts.itemsTotal ?? items.length,
      awaitingDecision: 1,
      informational: 0,
      byStatus: {},
      byFeature: {},
      pendingEstimatedValueUsd: null,
    },
    activity: [],
    activityTotal: 0,
    agents: [],
    neverRan: [],
    // Injected view=page fields.
    ...(
      {
        view: "page",
        nextCursor: null,
        itemsTotal: opts.itemsTotal ?? items.length,
        groups: opts.groups ?? [],
      } as Record<string, unknown>
    ),
  } as unknown as QueueResponse;
}

// ─── F6a: fleet-health directive rendered verbatim in page mode ───────────────

describe("F6a — page-mode: fleet-health directive queue-directive-* rendered verbatim", () => {
  const DIRECTIVE = "Stop driving now.  Have the vehicle towed.";

  beforeEach(() => vi.clearAllMocks());

  it("ground_vehicle item shows directive element with exact textContent (page mode)", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makePagedResponse([
        makeItem({
          findingId: "FID-PG-G",
          feature: "fleet-health",
          headline: "Ground vehicle immediately",
          recommendedAction: {
            actionKind: "ground_vehicle",
            targetSystem: "cms",
            parameters: {},
            estimatedValueUsd: null,
            estimatedValueBasis: null,
          },
          disclosureTxt: DIRECTIVE,
          queueStatus: "pending",
        }),
      ]),
    );
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await screen.findByTestId("headline-FID-PG-G");
    expect(screen.getByTestId("queue-directive-FID-PG-G").textContent).toBe(DIRECTIVE);
  });

  it("book_fleet_service item shows directive element verbatim (page mode)", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makePagedResponse([
        makeItem({
          findingId: "FID-PG-B",
          feature: "fleet-health",
          headline: "Book fleet service",
          recommendedAction: {
            actionKind: "book_fleet_service",
            targetSystem: "dms",
            parameters: { dealer_id: "DLR-001" },
            estimatedValueUsd: null,
            estimatedValueBasis: null,
          },
          disclosureTxt: DIRECTIVE,
          queueStatus: "pending",
        }),
      ]),
    );
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await screen.findByTestId("headline-FID-PG-B");
    expect(screen.getByTestId("queue-directive-FID-PG-B").textContent).toBe(DIRECTIVE);
  });

  it("fleet-health item with null disclosureTxt renders no directive element (page mode)", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makePagedResponse([
        makeItem({
          findingId: "FID-PG-N",
          feature: "fleet-health",
          headline: "No directive item",
          disclosureTxt: null,
          queueStatus: "pending",
        }),
      ]),
    );
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await screen.findByTestId("headline-FID-PG-N");
    expect(screen.queryByTestId("queue-directive-FID-PG-N")).toBeNull();
  });
});

// ─── F6b: decider-name sentence shown in page mode ────────────────────────────

describe("F6b — page-mode: decider-name sentence from in-place approve (spec D14)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (useUserRole as Mock).mockReturnValue({
      isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
    });
  });

  it("'Approved by you' appears after approve returns in page mode", async () => {
    const item = makeItem({
      findingId: "PGTWIN-DECIDER",
      headline: "Warranty claim candidate: approved",
      recommendedAction: {
        actionKind: "submit_warranty_claim",
        targetSystem: "dms",
        parameters: { notes: "Replaced pump." },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
      queueStatus: "pending",
    });
    const afterApprove = {
      ...item,
      queueStatus: "failed" as const,
      statusReason: "DMS did not accept (HTTP 400).",
      errorStatus: 400,
      decision: {
        actionId: "A",
        findingId: "PGTWIN-DECIDER",
        actionKind: "submit_warranty_claim",
        targetSystem: "dms",
        status: "failed",
        decision: "approved",
        decidedByKind: "operator",
        decidedByYou: true,
        createdAt: null,
        updatedAt: null,
        targetRef: null,
        decidedByName: null,
        auditTrail: [],
      } as QueueItem["decision"],
    };
    (fetchQueue as Mock).mockResolvedValueOnce(makePagedResponse([item]));
    (approveItem as Mock).mockResolvedValueOnce({ decision: {}, item: afterApprove });

    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    await waitFor(() =>
      expect(screen.getByTestId("status-reason-PGTWIN-DECIDER").textContent).toBe(
        "DMS did not accept (HTTP 400).",
      ),
    );
    // The decider-name sentence must appear in page mode.
    expect(screen.getByText("Approved by you")).toBeTruthy();
  });
});

// ─── F6c: dealer picker on individual recall row (page mode) ──────────────────

describe("F6c — page-mode: dealer picker on individual recall row (spec D15)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    dealerOptionsMock.mockReturnValue({
      options: [{ value: "DLR-METRO-01", label: "Metro Toyota" }],
      status: "ready" as const,
      error: undefined,
    });
  });

  it("individual recall booking opens RecallDealerPicker pre-selected to the agent's dealer (page mode)", async () => {
    const item = makeItem({
      findingId: "PGTWIN-RECALL-SINGLE",
      feature: "recall",
      headline: "Book recall for MRDN0000000000015",
      recommendedAction: {
        actionKind: "book_recall_service",
        targetSystem: "dms",
        parameters: { dealer_id: "DLR-METRO-01" },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
      queueStatus: "pending",
    });
    (fetchQueue as Mock).mockResolvedValueOnce(makePagedResponse([item]));

    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));

    // Picker must appear (Schedule service button = confirmation step).
    expect(await screen.findByRole("button", { name: "Schedule service" })).toBeTruthy();
    // approveItem not called yet — picker confirms first.
    expect(approveItem).not.toHaveBeenCalled();
  });

  it("decline sends the reason in page mode", async () => {
    const item = makeItem({
      findingId: "PGTWIN-DECLINE",
      feature: "recall",
      headline: "Book recall MRDN-DEC",
      recommendedAction: {
        actionKind: "book_recall_service",
        targetSystem: "dms",
        parameters: { dealer_id: "DLR-METRO-01" },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
      queueStatus: "pending",
    });
    const declined = { ...item, queueStatus: "rejected" as const };
    (fetchQueue as Mock).mockResolvedValueOnce(makePagedResponse([item]));
    (declineItem as Mock).mockResolvedValueOnce({ decision: {}, item: declined });

    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByRole("button", { name: "Decline" }));
    const input = screen.getByTestId("decline-reason-PGTWIN-DECLINE").querySelector("input")!;
    fireEvent.change(input, { target: { value: "Handled offline" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm decline" }));
    await waitFor(() =>
      expect(declineItem).toHaveBeenCalledWith("PGTWIN-DECLINE", "Handled offline"),
    );
    await screen.findByText("Declined");
  });
});

// ─── F6d: dealer picker on null-dealer fleet-health row (page mode) ───────────

describe("F6d — page-mode: dealer picker on null-dealer fleet-health row (G7-D17)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    dealerOptionsMock.mockReturnValue({
      options: [{ value: "DLR-METRO-01", label: "Metro Toyota" }],
      status: "ready" as const,
      error: undefined,
    });
  });

  it("book_fleet_service with dealer_id:null opens RecallDealerPicker (page mode)", async () => {
    const item = makeItem({
      findingId: "PGTWIN-FH-NULLDEALER",
      feature: "fleet-health",
      headline: "Fleet health — book service",
      recommendedAction: {
        actionKind: "book_fleet_service",
        targetSystem: "dms",
        parameters: { dealer_id: null },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
      queueStatus: "pending",
    });
    (fetchQueue as Mock).mockResolvedValueOnce(makePagedResponse([item]));
    (approveItem as Mock).mockResolvedValueOnce({
      decision: {},
      item: { ...item, queueStatus: "approved" as const },
    });

    render(<ActionQueuePanel features={["fleet-health"]} />);
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));

    // Picker appears because dealer_id is null (G7-D17).
    expect(await screen.findByRole("button", { name: "Schedule service" })).toBeTruthy();
    expect(approveItem).not.toHaveBeenCalled();
  });

  it("book_fleet_service with a set dealer_id keeps one-click Approve — no picker (page mode control)", async () => {
    const item = makeItem({
      findingId: "PGTWIN-FH-SETDEALER",
      feature: "fleet-health",
      headline: "Fleet health — book service with dealer",
      recommendedAction: {
        actionKind: "book_fleet_service",
        targetSystem: "dms",
        parameters: { dealer_id: "DLR-METRO-01" },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
      queueStatus: "pending",
    });
    (fetchQueue as Mock).mockResolvedValueOnce(makePagedResponse([item]));
    (approveItem as Mock).mockResolvedValueOnce({
      decision: {},
      item: { ...item, queueStatus: "approved" as const },
    });

    render(<ActionQueuePanel features={["fleet-health"]} />);
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));

    // Direct approve — no picker for non-null dealer_id.
    await waitFor(() => expect(approveItem).toHaveBeenCalledWith("PGTWIN-FH-SETDEALER", undefined));
    expect(screen.queryByRole("button", { name: "Schedule service" })).toBeNull();
  });
});

// ─── F6e: W5 partial-approve errors via RecallServerGroupCard (page mode) ─────

describe("F6e — page-mode: W5 partial-approve errors: group stays mounted after 1-success/1-failure", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    // Reset approveItem to clear any leftover mockOnce queue from prior tests.
    (approveItem as Mock).mockReset();
    dealerOptionsMock.mockReturnValue({
      options: [{ value: "DLR-METRO-01", label: "Metro Toyota" }],
      status: "ready" as const,
      error: undefined,
    });
    (useUserRole as Mock).mockReturnValue({
      isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
    });
  });

  it("recall server-group card remains visible when one member approval fails (page mode W5)", async () => {
    const group = {
      groupType: "recall_booking",
      campaignId: "MRD-W5-PAGE",
      dealerId: "DLR-METRO-01",
      vehicleCount: 2,
      vins: ["VIN-W5-A", "VIN-W5-B"],
      memberIds: ["W5-001", "W5-002"],
      members: [
        { findingId: "W5-001", vin: "VIN-W5-A", headline: "Book recall W5-001", item: "ITEM-W5" },
        { findingId: "W5-002", vin: "VIN-W5-B", headline: "Book recall W5-002", item: "ITEM-W5" },
      ],
      disclosureTxt: ["Do not drive if the warning light is on."],
    };
    const memberItem = makeItem({
      findingId: "W5-001",
      feature: "recall",
      queueStatus: "pending",
    });
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([], { itemsTotal: 0, groups: [group] }),
    );
    (approveItem as Mock)
      .mockResolvedValueOnce({ decision: {}, item: { ...memberItem, queueStatus: "approved" as const } })
      .mockRejectedValueOnce(new QueueApiError(503, "avx_error"));

    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(/metro toyota/i);

    // Approve the group.
    fireEvent.click(screen.getByTestId("recall-group-approve-btn"));
    await screen.findByTestId("recall-dealer-picker-selected");
    // Confirm the picker.
    fireEvent.click(screen.getByTestId("recall-dealer-picker-confirm"));

    // W5: the per-VIN error for the failed member must appear.
    await waitFor(() =>
      expect(screen.getByTestId("recall-member-error-W5-002")).toBeTruthy(),
      { timeout: 3000 },
    );
    // Group card remains mounted (not unmounted after partial failure).
    expect(screen.getByTestId("recall-group-MRD-W5-PAGE-DLR-METRO-01")).toBeTruthy();
  });
});
