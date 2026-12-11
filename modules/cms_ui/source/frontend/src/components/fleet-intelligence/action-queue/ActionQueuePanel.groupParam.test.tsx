// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec .kiro/specs/2026-11-02-fi-tile-groups D5: the overview tile's group row opens its screen
// with ?group=<token>; the panel then shows only that server group card, no single rows, and a
// "Show all recommendations" button that brings everything back.

import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";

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
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-A" })),
}));
vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({
    isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
  })),
}));
vi.mock("../../tco/AutoApprovalRules", () => ({
  default: () => <div data-testid="rules-stub" />,
}));

import { fetchQueue } from "./actionQueueApi";
import ActionQueuePanel from "./ActionQueuePanel";
import type { QueueItem, QueueResponse } from "./actionQueueApi";

const mockFetchQueue = fetchQueue as Mock;

const KEY_A = "P0A0D\0dealer-portland\0book_fleet_service";
const KEY_B = "C1234\0dealer-portland\0book_fleet_service";
const TOKEN_A = "fleet_health:P0A0D~dealer-portland~book_fleet_service";

const fhGroup = (key: string, prefix: string, headline: string) => ({
  groupType: "fleet_health" as const,
  key,
  count: 2,
  memberIds: [`${prefix}-1`, `${prefix}-2`],
  members: [
    { findingId: `${prefix}-1`, vin: `${prefix}-VIN-1`, headline },
    { findingId: `${prefix}-2`, vin: `${prefix}-VIN-2`, headline },
  ],
  disclosureTxt: [],
});

const singleItem = {
  findingId: "COST-1", agentId: "agent-fi-cost", findingKind: "fleet.cost.anomaly", feature: "fleet-health",
  severity: "attention", confidence: "high", headline: "A single recommendation", detail: null,
  computedAt: "2026-11-02T09:00:00Z", expiresAt: null, agentVersion: "1.0.0", vin: "VIN-SINGLE",
  fleetId: "FLEET-A", location: null,
  recommendedAction: { actionKind: "acknowledge_only", targetSystem: "none", parameters: {},
                       estimatedValueUsd: null, estimatedValueBasis: null },
  informational: false, autoApprovable: false, operatorRequiredReason: null, disclosureTxt: null,
  evidence: [], evidenceTotal: 0, queueStatus: "pending", statusReason: null, errorStatus: null, decision: null,
} as unknown as QueueItem;

function pageResponse(): QueueResponse {
  return {
    queueState: "data",
    view: "page",
    checkedAt: "2026-11-02T10:00:00Z",
    asOf: "2026-11-02T09:52:00Z",
    fleetsChecked: 1,
    items: [singleItem],
    itemsTotal: 1,
    nextCursor: null,
    groups: [fhGroup(KEY_A, "A", "Fault P0A0D group"), fhGroup(KEY_B, "B", "Fault C1234 group")],
    summary: {
      total: 5, awaitingDecision: 5, informational: 0,
      byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null,
    },
    activity: [],
    activityTotal: 0,
    agents: [],
    neverRan: [],
  } as unknown as QueueResponse;
}

function headlines(): string[] {
  return screen.queryAllByTestId("fh-group-headline").map((h) => h.textContent ?? "");
}

describe("D5: ?group= shows only that group", () => {
  beforeEach(() => {
    mockFetchQueue.mockReset();
    mockFetchQueue.mockResolvedValue(pageResponse());
  });
  afterEach(() => {
    window.history.pushState("", "", "/");
  });

  it("only the matching card, no single rows, until Show all", async () => {
    window.history.pushState("", "", `?tab=recommendations&group=${encodeURIComponent(TOKEN_A)}`);
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await waitFor(() => expect(headlines().length).toBe(1));
    expect(headlines()[0]).toContain("Fault P0A0D group");
    expect(screen.getByTestId("queue-group-filter").textContent).toContain("Showing one group from the overview.");
    expect(screen.queryByText("A single recommendation")).toBeNull();
    expect(screen.getByTestId("queue-group-only")).toBeTruthy();

    fireEvent.click(screen.getByTestId("queue-group-filter-clear"));
    await waitFor(() => expect(headlines().length).toBe(2));
    expect(screen.getByText("A single recommendation")).toBeTruthy();
    expect(screen.queryByTestId("queue-group-filter")).toBeNull();
  });

  it("a token matching no group says so", async () => {
    window.history.pushState("", "", `?group=${encodeURIComponent("fleet_health:P9999~x~y")}`);
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await waitFor(() => expect(screen.getByTestId("queue-group-filter").textContent)
      .toContain("That group from the overview has nothing waiting now."));
    expect(headlines().length).toBe(0);
  });

  it("without ?group= every card and row shows", async () => {
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await waitFor(() => expect(headlines().length).toBe(2));
    expect(screen.getByText("A single recommendation")).toBeTruthy();
    expect(screen.queryByTestId("queue-group-filter")).toBeNull();
  });
});
