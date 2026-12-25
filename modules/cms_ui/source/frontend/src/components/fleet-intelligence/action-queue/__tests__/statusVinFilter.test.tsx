// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// T4.0 / T4.4 — Status (Waiting / Carried out / Declined / All) and VIN filter
// in ActionQueuePanel.
// Spec: 2026-10-26-fi-screens-fix-batch § Design § Group 4 T4.4.
//
// Mutation record (g2-mutants.md T4.4):
//   Swap `useState<...>("all")` → `useState<...>("pending")` in ActionQueuePanel.tsx:
//   the assertion that counter = "(25)" initially FAILs because only 10 pending items
//   are visible, counter shows "(10)".

import React from "react";
import { render, screen, fireEvent } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach, type Mock } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

// ─── Mocks ────────────────────────────────────────────────────────────────────

vi.mock("../actionQueueApi", () => ({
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

vi.mock("../../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({
    selectedFleetId: "FLEET-A",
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
import type { QueueItem, QueueResponse } from "../actionQueueApi";

const mockFetch = fetchQueue as Mock;

// ─── Fixture ──────────────────────────────────────────────────────────────────

function makeItem(findingId: string, vin: string, queueStatus: QueueItem["queueStatus"]): QueueItem {
  return {
    findingId, agentId: null, findingKind: "fleet.cost.optimization", feature: "cost",
    severity: "attention", confidence: "medium",
    headline: `Recommendation ${findingId}`, detail: null,
    computedAt: "2026-10-26T10:00:00Z", expiresAt: null, agentVersion: "0.1.0",
    vin, location: null, recommendedAction: null,
    informational: false, autoApprovable: false, operatorRequiredReason: null,
    disclosureTxt: null, evidence: [], evidenceTotal: 0,
    queueStatus, statusReason: null, errorStatus: null, decision: null,
  };
}

/** Mixed fixture: 10 pending + 10 executed + 5 rejected = 25 total. */
function mixedResponse(): QueueResponse {
  const items: QueueItem[] = [
    ...Array.from({ length: 10 }, (_, i) => makeItem(`P-${i}`, `VIN-P${i}`, "pending")),
    ...Array.from({ length: 10 }, (_, i) => makeItem(`E-${i}`, `VIN-E${i}`, "executed")),
    ...Array.from({ length: 5 }, (_, i) => makeItem(`R-${i}`, `VIN-R${i}`, "rejected")),
  ];
  return {
    queueState: "data",
    view: "full",
    checkedAt: "2026-10-26T10:00:00Z",
    asOf: "2026-10-26T10:00:00Z",
    fleetsChecked: 1,
    items,
    itemsTotal: 25,
    summary: { total: 25, awaitingDecision: 10, informational: 0,
      byStatus: { pending: 10, executed: 10, rejected: 5 }, byFeature: {},
      pendingEstimatedValueUsd: null },
    activity: [], activityTotal: 0, agents: [], neverRan: [],
  };
}

beforeEach(() => vi.clearAllMocks());

// ─── Tests ────────────────────────────────────────────────────────────────────

describe("Status filter (All / Waiting / Carried out / Declined)", () => {
  it("default 'All statuses' shows all 25 items in the counter", async () => {
    mockFetch.mockResolvedValueOnce(mixedResponse());
    const { container } = render(<ActionQueuePanel features={["cost"]} />);

    // Wait for data.
    await screen.findByTestId("queue-as-of");

    // Header counter = all 25 items (status filter = "all" by default).
    expect(container.textContent).toContain("(25)");
  });

  it("'Waiting' filter shows only the 10 pending items", async () => {
    mockFetch.mockResolvedValueOnce(mixedResponse());
    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("queue-as-of");

    const wrapper = createWrapper(container);
    wrapper.findSelect('[data-testid="queue-status-filter"]')?.openDropdown();
    wrapper.findSelect('[data-testid="queue-status-filter"]')?.selectOptionByValue("pending");

    expect(container.textContent).toContain("(10)");
  });

  it("'Carried out' filter shows only the 10 executed items", async () => {
    mockFetch.mockResolvedValueOnce(mixedResponse());
    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("queue-as-of");

    const wrapper = createWrapper(container);
    wrapper.findSelect('[data-testid="queue-status-filter"]')?.openDropdown();
    wrapper.findSelect('[data-testid="queue-status-filter"]')?.selectOptionByValue("executed");

    expect(container.textContent).toContain("(10)");
  });

  it("'Declined' filter shows only the 5 rejected items", async () => {
    mockFetch.mockResolvedValueOnce(mixedResponse());
    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("queue-as-of");

    const wrapper = createWrapper(container);
    wrapper.findSelect('[data-testid="queue-status-filter"]')?.openDropdown();
    wrapper.findSelect('[data-testid="queue-status-filter"]')?.selectOptionByValue("rejected");

    expect(container.textContent).toContain("(5)");
  });
});

describe("VIN substring filter", () => {
  it("narrows visible items to those whose VIN contains the query (case-insensitive)", async () => {
    mockFetch.mockResolvedValueOnce(mixedResponse());
    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("queue-as-of");

    // "VIN-P" matches all 10 pending (VIN-P0 … VIN-P9).
    fireEvent.change(container.querySelector('[data-testid="queue-vin-filter"] input') as HTMLElement,
      { target: { value: "VIN-P" } });

    expect(container.textContent).toContain("(10)");
  });

  it("VIN filter combined with Status narrows to the intersection", async () => {
    mockFetch.mockResolvedValueOnce(mixedResponse());
    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("queue-as-of");

    // Waiting + "VIN-P3" → exactly 1 item.
    const wrapper = createWrapper(container);
    wrapper.findSelect('[data-testid="queue-status-filter"]')?.openDropdown();
    wrapper.findSelect('[data-testid="queue-status-filter"]')?.selectOptionByValue("pending");

    fireEvent.change(container.querySelector('[data-testid="queue-vin-filter"] input') as HTMLElement,
      { target: { value: "VIN-P3" } });

    expect(container.textContent).toContain("(1)");
  });
});
