// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec: .kiro/specs/2026-11-02-fi-group-fault-codes/spec.md
// Issue: issues/2026-11-02-fi-fleet-health-groups-merge-faults/report.md
// Prompt: ~/.kiro/portfolio/briefings/2026-11-02-prompts.md § 203
//
// Non-paged `fleetHealthGroups` memo in ActionQueuePanel: live-shaped fleet-health
// items (ground_vehicle carries parameters.fault_codes; book_fleet_service carries
// parameters.needs[].need_id "fault:<code>", corrected 2026-11-07: see
// ActionQueuePanel.group-severity.test.tsx) must key on the fault codes, not on the empty
// legacy `fault_code` singular. Four groundings — two with ["P0A0D"] and two with
// ["P0AA6"], same dealer and action — must form two cards, not one.

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach, type Mock } from "vitest";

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

import { fetchQueue } from "./actionQueueApi";
import ActionQueuePanel from "./ActionQueuePanel";
import type { QueueItem, QueueResponse } from "./actionQueueApi";

/** Ground_vehicle item in the LIVE AVX shape:
 *   parameters.fault_codes = ["<DTC>", ...]  — no fault_code singular. */
function groundLive(findingId: string, faultCodes: string[]): QueueItem {
  return {
    findingId,
    agentId: "agent-fi-fleet-health",
    findingKind: "fleet.health.grounding",
    feature: "fleet-health",
    severity: "p0",
    confidence: "high",
    headline: `Ground ${findingId}: ${faultCodes.join(", ")}`,
    detail: null,
    computedAt: "2026-11-02T06:00:00Z",
    expiresAt: null,
    agentVersion: "0.1.0",
    vin: `VIN-${findingId}`,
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
      actionKind: "ground_vehicle",
      targetSystem: "cms",
      parameters: {
        fault_codes: faultCodes,
        vehicle_vin: `VIN-${findingId}`,
        // Setting dealer_id so dealer-pick doesn't fire on Approve clicks (not
        // under test, but keeps the panel path simple).
        dealer_id: "dealer-portland",
      },
      estimatedValueUsd: null,
      estimatedValueBasis: null,
    },
  };
}

function makeResponse(items: QueueItem[]): QueueResponse {
  return {
    queueState: "data",
    checkedAt: "2026-11-02T15:00:00Z",
    asOf: "2026-11-02T14:51:49Z",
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

describe("ActionQueuePanel — non-paged fleetHealthGroups keys on fault_codes (live shape)", () => {
  beforeEach(() => vi.clearAllMocks());

  it("four groundings (two P0A0D + two P0AA6) make two group cards, not one", async () => {
    const items = [
      groundLive("G-A0D-1", ["P0A0D"]),
      groundLive("G-A0D-2", ["P0A0D"]),
      groundLive("G-AA6-1", ["P0AA6"]),
      groundLive("G-AA6-2", ["P0AA6"]),
    ];
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse(items));
    render(<ActionQueuePanel features={["fleet-health"]} />);

    // Wait for first render — the panel's own loading state settles.
    await waitFor(() =>
      expect(screen.getAllByTestId("fh-group-card").length).toBeGreaterThan(0),
    );

    // Red before fix: both ["P0A0D"] and ["P0AA6"] key to the empty fault_code
    // segment, collapsing to a single group card.
    const cards = screen.getAllByTestId("fh-group-card");
    expect(cards.length).toBe(2);
  });
});
