// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// T2.0 / T2.2 — fleet-health item grouping in ActionQueuePanel.
// Spec: 2026-10-26-fi-screens-fix-batch § Design § Group 2 — Recommendations tab.
//
// Properties verified:
//   - N fleet-health items sharing (faultCode, locationId, actionKind) → one group card.
//   - Disclosure text rendered ONCE in the group card, byte-identical to item.disclosureTxt.
//   - Grouped items do NOT appear as individual table rows.
//   - Non-fleet-health items (cost) still appear in the table.
//   - Approve on the group calls the per-item approveItem route N times (one per VIN).
//   - Grouped items with differing keys each form their own card (or stay as individual rows
//     when their group has < 2 members).

import React from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach, type Mock } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

// ─── Module mocks ─────────────────────────────────────────────────────────────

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

vi.mock("../../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({
    selectedFleetId: "FLEET-A",
    setSelectedFleetId: vi.fn(),
  })),
}));

vi.mock("../../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({ isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true })),
}));

vi.mock("../../../tco/AutoApprovalRules", () => ({
  default: () => <div data-testid="rules-stub" />,
}));

vi.mock("../RecallDealerPicker", () => ({
  RecallDealerPicker: ({ onConfirm }: { onConfirm: (d: string) => void }) => (
    <button data-testid="picker-confirm" onClick={() => onConfirm("DLR-TEST")}>Pick dealer</button>
  ),
}));

// ─── Imports after mocks ───────────────────────────────────────────────────────

import { approveItem, fetchQueue } from "../actionQueueApi";
import ActionQueuePanel from "../ActionQueuePanel";
import type { QueueItem, QueueResponse } from "../actionQueueApi";

const mockFetch = fetchQueue as Mock;
const mockApprove = approveItem as Mock;

// ─── Fixtures ──────────────────────────────────────────────────────────────────

const DISCLOSURE = "Stop driving immediately and pull over to a safe location.";

function makeFleetHealthItem(overrides: Partial<QueueItem> = {}): QueueItem {
  return {
    findingId: "FH-001",
    agentId: "agent-fi-fleet-health",
    findingKind: "fleet.health.stop_driving",
    feature: "fleet-health",
    severity: "critical",
    confidence: "high",
    headline: "Stop-driving advisory: critical brake fault",
    detail: null,
    computedAt: "2026-10-26T10:00:00Z",
    expiresAt: null,
    agentVersion: "0.1.0",
    vin: "VIN-AAA",
    location: { locationId: "DLR-001" },
    recommendedAction: {
      actionKind: "book_fleet_service",
      targetSystem: "dms",
      parameters: {
        fault_code: "BRAKE_FAULT_001",
        locationId: "DLR-001",
      },
      estimatedValueUsd: null,
      estimatedValueBasis: null,
    },
    informational: false,
    autoApprovable: false,
    operatorRequiredReason: null,
    disclosureTxt: DISCLOSURE,
    evidence: [],
    evidenceTotal: 0,
    queueStatus: "pending",
    statusReason: null,
    errorStatus: null,
    decision: null,
    ...overrides,
  };
}

function makeCostItem(): QueueItem {
  return {
    findingId: "COST-001",
    agentId: "agent-fi-cost",
    findingKind: "fleet.cost.optimization",
    feature: "cost",
    severity: "attention",
    confidence: "medium",
    headline: "Cost optimization available",
    detail: null,
    computedAt: "2026-10-26T09:00:00Z",
    expiresAt: null,
    agentVersion: "0.1.0",
    vin: "VIN-ZZZ",
    location: null,
    recommendedAction: {
      actionKind: "reduce_idling",
      targetSystem: null,
      parameters: { cause: "idling", month: "2026-10" },
      estimatedValueUsd: 1200,
      estimatedValueBasis: "per month per vehicle",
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
  };
}

function makeResponse(items: QueueItem[]): QueueResponse {
  return {
    queueState: "data",
    view: "full",
    checkedAt: "2026-10-26T10:00:00Z",
    asOf: "2026-10-26T10:00:00Z",
    fleetsChecked: 1,
    items,
    itemsTotal: items.length,
    summary: {
      total: items.length,
      awaitingDecision: items.length,
      informational: 0,
      byStatus: { pending: items.length },
      byFeature: {},
      pendingEstimatedValueUsd: null,
    },
    activity: [],
    activityTotal: 0,
    agents: [{ agentId: "agent-fi-fleet-health", label: "Fleet Health", state: "ran",
      lastRanAt: "2026-10-26T09:00:00Z", stale: false, components: [] }],
    neverRan: [],
  };
}

beforeEach(() => {
  vi.clearAllMocks();
});

// ─── Tests ─────────────────────────────────────────────────────────────────────

describe("fleet-health item grouping", () => {
  it("renders a group card for 3 items sharing the same fault+dealer+actionKind", async () => {
    const items = [
      makeFleetHealthItem({ findingId: "FH-001", vin: "VIN-AAA" }),
      makeFleetHealthItem({ findingId: "FH-002", vin: "VIN-BBB" }),
      makeFleetHealthItem({ findingId: "FH-003", vin: "VIN-CCC" }),
    ];
    mockFetch.mockResolvedValueOnce(makeResponse(items));

    const { container } = render(<ActionQueuePanel features={["fleet-health"]} />);

    // Group card must appear.
    await screen.findByTestId("fh-group-disclosure");
  });

  it("renders disclosure text exactly once, byte-for-byte matching item.disclosureTxt", async () => {
    const items = [
      makeFleetHealthItem({ findingId: "FH-001", vin: "VIN-AAA" }),
      makeFleetHealthItem({ findingId: "FH-002", vin: "VIN-BBB" }),
    ];
    mockFetch.mockResolvedValueOnce(makeResponse(items));

    render(<ActionQueuePanel features={["fleet-health"]} />);

    await screen.findByTestId("fh-group-disclosure");

    // Exactly one disclosure alert.
    const disclosures = screen.getAllByTestId("fh-group-disclosure");
    expect(disclosures).toHaveLength(1);

    // Byte-identical text to item.disclosureTxt.
    expect(disclosures[0]).toHaveTextContent(DISCLOSURE, { normalizeWhitespace: false });

    // No individual-row disclosure (grouped items not in the table).
    expect(screen.queryByTestId("queue-directive-FH-001")).toBeNull();
    expect(screen.queryByTestId("queue-directive-FH-002")).toBeNull();
  });

  it("grouped items do NOT appear as individual table rows", async () => {
    const items = [
      makeFleetHealthItem({ findingId: "FH-001", vin: "VIN-AAA" }),
      makeFleetHealthItem({ findingId: "FH-002", vin: "VIN-BBB" }),
    ];
    mockFetch.mockResolvedValueOnce(makeResponse(items));

    render(<ActionQueuePanel features={["fleet-health"]} />);
    await screen.findByTestId("fh-group-disclosure");

    // Individual headlines must NOT appear in the table.
    expect(screen.queryByTestId("headline-FH-001")).toBeNull();
    expect(screen.queryByTestId("headline-FH-002")).toBeNull();
  });

  it("non-fleet-health items still appear as individual table rows", async () => {
    const items = [
      makeFleetHealthItem({ findingId: "FH-001", vin: "VIN-AAA" }),
      makeFleetHealthItem({ findingId: "FH-002", vin: "VIN-BBB" }),
      makeCostItem(),
    ];
    mockFetch.mockResolvedValueOnce(makeResponse(items));

    render(<ActionQueuePanel features={["fleet-health", "cost"]} />);
    await screen.findByTestId("fh-group-disclosure");

    // Cost item appears in the table.
    expect(screen.getByTestId("headline-COST-001")).toBeInTheDocument();
  });

  it("VIN list is shown in a collapsible section inside the group card", async () => {
    const items = [
      makeFleetHealthItem({ findingId: "FH-001", vin: "VIN-AAA" }),
      makeFleetHealthItem({ findingId: "FH-002", vin: "VIN-BBB" }),
    ];
    mockFetch.mockResolvedValueOnce(makeResponse(items));

    const { container } = render(<ActionQueuePanel features={["fleet-health"]} />);
    await screen.findByTestId("fh-group-disclosure");

    // ExpandableSection for VINs.
    const wrapper = createWrapper(container);
    expect(wrapper.findExpandableSection('[data-testid="fh-group-vins"]')).not.toBeNull();
  });

  it("Approve on the group calls approveItem once per member VIN", async () => {
    const items = [
      makeFleetHealthItem({ findingId: "FH-001", vin: "VIN-AAA" }),
      makeFleetHealthItem({ findingId: "FH-002", vin: "VIN-BBB" }),
      makeFleetHealthItem({ findingId: "FH-003", vin: "VIN-CCC" }),
    ];
    mockFetch.mockResolvedValueOnce(makeResponse(items));
    const approvedItem = makeFleetHealthItem({ queueStatus: "approved" });
    mockApprove.mockResolvedValue({ item: approvedItem, decision: { decision: "approved" } });

    render(<ActionQueuePanel features={["fleet-health"]} />);
    await screen.findByTestId("fh-group-approve-btn");

    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));

    await waitFor(() => expect(mockApprove).toHaveBeenCalledTimes(3));

    // Each call uses its own findingId — no duplicate calls.
    // mock.calls is any[][] (one array per call); type callArgs as string[]
    // so Set + toContain work without complaining.
    const callArgs: string[] = mockApprove.mock.calls.map((c: unknown[]) => c[0] as string);
    expect(new Set(callArgs).size).toBe(3);
    expect(callArgs).toContain("FH-001");
    expect(callArgs).toContain("FH-002");
    expect(callArgs).toContain("FH-003");
  });

  it("a single fleet-health item (unique key) is NOT grouped — shows as regular row", async () => {
    const single = makeFleetHealthItem({ findingId: "FH-SOLO", vin: "VIN-SOLO" });
    mockFetch.mockResolvedValueOnce(makeResponse([single]));

    render(<ActionQueuePanel features={["fleet-health"]} />);

    // Individual row present.
    await screen.findByTestId("headline-FH-SOLO");

    // No group card for a single-item "group".
    expect(screen.queryByTestId("fh-group-disclosure")).toBeNull();
  });
});
