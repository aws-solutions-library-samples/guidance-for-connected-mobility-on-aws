// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// T3.0 / T3.1 — VIN filter empty state in ActionQueuePanel.
// Spec: 2026-10-26-fi-screens-fix-batch § Design § Group 3 T3.1.
//
// Server does NOT support a `vin=` query parameter (checked in T2.1 investigation).
// Cross-fleet VIN resolution is therefore NOT available via the current server APIs.
// The implementation gracefully degrades:
//   - When VIN ≥ 3 chars and current-fleet response has no matching items:
//       "No recommendations found for VIN <X>."
//   - When a specific fleet is selected (not ALL_FLEETS_ID):
//       additionally show a "Clear fleet filter" button.
// No cross-fleet fleet-name lookup is performed (graceful degrade).

import React from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach, type Mock } from "vitest";

// ─── Mocks ────────────────────────────────────────────────────────────────────

vi.mock("../actionQueueApi", () => ({
  fetchQueue: vi.fn(),
  approveItem: vi.fn(),
  declineItem: vi.fn(),
  NO_REASON: "AVX did not record a reason.",
  STALLED_REASON: "AVX recorded this approval, but the system it was sent to never reported back.",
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

const mockSetSelectedFleetId = vi.fn();

vi.mock("../../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({
    selectedFleetId: "FLEET-A",
    setSelectedFleetId: mockSetSelectedFleetId,
  })),
}));

vi.mock("../../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({ isAdmin: false, isOperator: false, isViewer: true,
    isGuest: false, canWrite: false })),
}));

vi.mock("../../../tco/AutoApprovalRules", () => ({
  default: () => <div data-testid="rules-stub" />,
}));

// ─── Imports after mocks ───────────────────────────────────────────────────────

import { fetchQueue } from "../actionQueueApi";
import { useFleetFilter } from "../../../fleet-filter/FleetFilter";
import ActionQueuePanel from "../ActionQueuePanel";
import type { QueueItem, QueueResponse } from "../actionQueueApi";

const mockFetch = fetchQueue as Mock;
const mockUseFleetFilter = useFleetFilter as Mock;

function makeResponse(items: QueueItem[], state: "data" | "empty" = "data"): QueueResponse {
  return {
    queueState: items.length > 0 ? state : "data",
    view: "full",
    checkedAt: "2026-10-26T10:00:00Z",
    asOf: "2026-10-26T10:00:00Z",
    fleetsChecked: 1,
    items,
    itemsTotal: items.length,
    summary: { total: items.length, awaitingDecision: items.length, informational: 0,
      byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null },
    activity: [],
    activityTotal: 0,
    agents: [],
    neverRan: [],
  };
}

function makeItem(findingId: string, vin: string): QueueItem {
  return {
    findingId, agentId: null, findingKind: "fleet.cost.optimization", feature: "cost",
    severity: "attention", confidence: "medium", headline: `Recommendation ${findingId}`,
    detail: null, computedAt: "2026-10-26T10:00:00Z", expiresAt: null, agentVersion: "0.1.0",
    vin, location: null, recommendedAction: null,
    informational: false, autoApprovable: false, operatorRequiredReason: null,
    disclosureTxt: null, evidence: [], evidenceTotal: 0,
    queueStatus: "pending", statusReason: null, errorStatus: null, decision: null,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  mockUseFleetFilter.mockReturnValue({
    selectedFleetId: "FLEET-A",
    setSelectedFleetId: mockSetSelectedFleetId,
  });
});

// ─── Tests ─────────────────────────────────────────────────────────────────────

describe("VIN filter empty state", () => {
  it("shows a specific empty message when VIN ≥ 3 chars and no items match", async () => {
    // Response has items but none match the VIN the user types.
    const items = [makeItem("C-001", "VIN-AAA"), makeItem("C-002", "VIN-BBB")];
    mockFetch.mockResolvedValueOnce(makeResponse(items));

    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-C-001");

    // Type a VIN that doesn't match any item.
    fireEvent.change(container.querySelector('[data-testid="queue-vin-filter"] input') as HTMLElement,
      { target: { value: "VIN-XYZ" } });

    // Specific "no results for VIN" message.
    await screen.findByTestId("queue-vin-empty");
    expect(screen.getByTestId("queue-vin-empty")).toHaveTextContent("VIN-XYZ");
  });

  it("shows 'Clear fleet filter' button when a specific fleet is selected and VIN has no results", async () => {
    const items = [makeItem("C-001", "VIN-AAA")];
    mockFetch.mockResolvedValueOnce(makeResponse(items));

    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-C-001");

    fireEvent.change(container.querySelector('[data-testid="queue-vin-filter"] input') as HTMLElement,
      { target: { value: "VIN-NOTFOUND" } });

    await screen.findByTestId("queue-clear-fleet-filter");
  });

  it("clicking Clear fleet filter switches to ALL_FLEETS_ID", async () => {
    const items = [makeItem("C-001", "VIN-AAA")];
    mockFetch.mockResolvedValueOnce(makeResponse(items));

    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-C-001");

    fireEvent.change(container.querySelector('[data-testid="queue-vin-filter"] input') as HTMLElement,
      { target: { value: "VIN-NOTFOUND" } });

    await screen.findByTestId("queue-clear-fleet-filter");
    fireEvent.click(screen.getByTestId("queue-clear-fleet-filter"));

    expect(mockSetSelectedFleetId).toHaveBeenCalledWith("__all__");
  });

  it("does NOT show Clear fleet filter when all-fleets scope is selected", async () => {
    mockUseFleetFilter.mockReturnValue({
      selectedFleetId: "__all__",   // ALL_FLEETS_ID
      setSelectedFleetId: mockSetSelectedFleetId,
    });
    const items = [makeItem("C-001", "VIN-AAA")];
    mockFetch.mockResolvedValueOnce(makeResponse(items));

    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-C-001");

    fireEvent.change(container.querySelector('[data-testid="queue-vin-filter"] input') as HTMLElement,
      { target: { value: "VIN-NOTFOUND" } });

    await screen.findByTestId("queue-vin-empty");
    expect(screen.queryByTestId("queue-clear-fleet-filter")).toBeNull();
  });

  it("does NOT show VIN empty state when VIN query is shorter than 3 chars", async () => {
    const items = [makeItem("C-001", "VIN-AAA")];
    mockFetch.mockResolvedValueOnce(makeResponse(items));

    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-C-001");

    fireEvent.change(container.querySelector('[data-testid="queue-vin-filter"] input') as HTMLElement,
      { target: { value: "VI" } });

    // Nothing changed — items still visible, no vin-empty state.
    expect(screen.queryByTestId("queue-vin-empty")).toBeNull();
  });
});
