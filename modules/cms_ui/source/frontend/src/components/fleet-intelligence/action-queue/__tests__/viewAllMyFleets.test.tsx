// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// T2.0 / T2.1 investigation result — "All my fleets" scope in ActionQueuePanel.
// Spec: 2026-10-26-fi-screens-fix-batch § Design § Group 2 T2.1 / T2.3.
//
// T2.1 finding (see g2-mutants.md): the server does NOT have a `view=all-my-fleets`
// parameter.  Valid `view` values are {full, summary, activity, top}.  "All my fleets"
// is natively supported by omitting `fleetId` (server doc: "Omitted or `all` means
// every fleet the caller can see").  The current client code already maps
// `selectedFleetId === ALL_FLEETS_ID → fleetId: undefined → no fleetId param sent`.
// T2.3 is therefore a no-op: the behaviour is already correct.  This test documents
// and regression-guards that existing behaviour.

import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach, type Mock } from "vitest";

// ─── Mocks ────────────────────────────────────────────────────────────────────

vi.mock("../actionQueueApi", () => ({
  fetchQueue: vi.fn(),
  approveItem: vi.fn(),
  declineItem: vi.fn(),
  NO_REASON: "AVX did not record a reason.",
  STALLED_REASON: "AVX recorded this approval, but the system it was sent to never reported back.",
  QueueApiError: class extends Error {
    constructor(readonly status: number, readonly code: string) { super(code); }
  },
}));

vi.mock("../../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({
    selectedFleetId: "__all__",   // ALL_FLEETS_ID
    setSelectedFleetId: vi.fn(),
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
import ActionQueuePanel from "../ActionQueuePanel";
import type { QueueResponse } from "../actionQueueApi";

const mockFetch = fetchQueue as Mock;

function emptyResponse(): QueueResponse {
  return {
    queueState: "empty",
    view: "full",
    checkedAt: "2026-10-26T10:00:00Z",
    asOf: "2026-10-26T10:00:00Z",
    fleetsChecked: 3,
    items: [],
    itemsTotal: 0,
    summary: { total: 0, awaitingDecision: 0, informational: 0, byStatus: {}, byFeature: {},
      pendingEstimatedValueUsd: null },
    activity: [],
    activityTotal: 0,
    agents: [],
    neverRan: [],
  };
}

beforeEach(() => vi.clearAllMocks());

// ─── Tests ─────────────────────────────────────────────────────────────────────

describe("All-my-fleets scope (T2.1 finding)", () => {
  it("calls fetchQueue without a fleetId when selectedFleetId === ALL_FLEETS_ID", async () => {
    mockFetch.mockResolvedValueOnce(emptyResponse());

    render(<ActionQueuePanel features={["fleet-health"]} />);
    await screen.findByTestId("queue-empty");

    // The call must have fleetId: undefined (omitted from the URL).
    expect(mockFetch).toHaveBeenCalledWith(
      expect.objectContaining({ fleetId: undefined }),
    );
  });

  it("renders the queue response (no 'queue too large' error) for all-fleets scope", async () => {
    mockFetch.mockResolvedValueOnce(emptyResponse());

    render(<ActionQueuePanel features={["fleet-health"]} />);

    // Empty state is shown — not an error.
    await screen.findByTestId("queue-empty");
    expect(screen.queryByTestId("queue-error")).toBeNull();
  });
});
