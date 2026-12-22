// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// ActionQueue — savings display format and cost item rendering (G6-D8).
// causeFromFindingKind was removed: AVX emits finding_kind "fleet.cost.anomaly",
// not the cost.* subtypes the old function mapped. Cost items now read cause,
// month, and saving from recommendedAction.parameters and estimatedValueBasis.

import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { fmtSavingDisplay } from "./ActionQueue";
import ActionQueue from "./ActionQueue";

vi.mock("../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
  isDemoMode: () => false,
}));
vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: true, isOperator: false, isViewer: false, isGuest: false,
    isConnectAgent: false, isEngineer: false, isDispatcher: false, canWrite: true, fleetIds: [],
  }),
}));

import { authFetch } from "../../utils/authFetch";
// ActionQueuePanel is imported for the W1 (F_cost_branch_all_features) test
// which needs to render with both cost and rebalancing features.
import ActionQueuePanel from "../fleet-intelligence/action-queue/ActionQueuePanel";

const mockFetch = vi.mocked(authFetch);

const json = (body: unknown, status = 200) =>
  Promise.resolve(new Response(JSON.stringify(body), { status }));

// A minimal queue response with one fleet.cost.anomaly cost item.
// Uses AVX's real action shape: actionKind "apply_cost_action", targetSystem "cms",
// parameters carrying cost_action, vehicle_vin, month, and cause (call 11/W1).
const costQueueBody = () => ({
  queueState: "data",
  checkedAt: "2026-10-03T15:00:00Z",
  asOf: "2026-10-03T02:00:00Z",
  fleetsChecked: 1,
  items: [
    {
      findingId: "AVX-FIND-COST-001",
      agentId: "agent-fi-cost",
      findingKind: "fleet.cost.anomaly",
      feature: "cost",
      severity: "attention",
      confidence: "high",
      headline: "High-cost vehicle identified",
      detail: null,
      computedAt: "2026-10-03T02:00:00Z",
      expiresAt: null,
      agentVersion: "0.1.0",
      vin: "VEH-MRDN-0042",
      location: null,
      recommendedAction: {
        // W1/call 11: real AVX action shape.
        actionKind: "apply_cost_action",
        targetSystem: "cms",
        parameters: {
          cause: "repeat_repair",
          // W1: month is 2026-10; the basis below uses 2026-09 so the only
          // occurrence of "2026-10" in the row body is the Month cell.
          month: "2026-10",
          cost_action: "schedule_inspection",
          vehicle_vin: "VEH-MRDN-0042",
        },
        estimatedValueUsd: 1234.56,
        // W1: basis month is 2026-09, not 2026-10, so the Month cell is the
        // only source of "2026-10" and the data-testid assertion is the only
        // pin on the Month line.
        estimatedValueBasis: "maintenance above fleet-model median, 2026-09",
      },
      informational: false,
      autoApprovable: false,
      disclosureTxt: null,
      evidence: [],
      evidenceTotal: 0,
      queueStatus: "pending",
      statusReason: null,
      errorStatus: null,
      decision: null,
    },
  ],
  summary: {
    total: 1, awaitingDecision: 1, informational: 0,
    byStatus: { pending: 1 },
    byFeature: { cost: { total: 1, awaitingDecision: 1, informational: 0 } },
    pendingEstimatedValueUsd: 1234.56,
  },
  activity: [],
  activityTotal: 0,
  neverRan: [],
  agents: [
    { agentId: "agent-fi-cost", label: "FI Cost Agent", state: "ran", lastRanAt: "2026-10-03T02:00:00Z", stale: false, components: [] },
  ],
});

// A queue body with the cost item above plus a non-cost (rebalancing) item.
// Used to test F_cost_branch_all_features: if the cost-cell branch fires for
// every feature, the rebalancing item would show "$800.00 per month" instead of
// "Est. $800".
const mixedQueueBody = () => ({
  ...costQueueBody(),
  items: [
    ...costQueueBody().items,
    {
      findingId: "AVX-FIND-REBAL-001",
      agentId: "agent-fi-rebalancing",
      findingKind: "rebalancing.imbalance",
      feature: "rebalancing",
      severity: "soon",
      confidence: "medium",
      headline: "Shift vehicles to balance supply",
      detail: null,
      computedAt: "2026-10-03T02:00:00Z",
      expiresAt: null,
      agentVersion: "0.1.0",
      vin: null,
      location: null,
      recommendedAction: {
        actionKind: "acknowledge_only",
        targetSystem: null,
        parameters: {},
        estimatedValueUsd: 800,
        estimatedValueBasis: null,
      },
      informational: false,
      autoApprovable: true,
      disclosureTxt: null,
      evidence: [],
      evidenceTotal: 0,
      queueStatus: "pending",
      statusReason: null,
      errorStatus: null,
      decision: null,
    },
  ],
  summary: {
    total: 2, awaitingDecision: 2, informational: 0,
    byStatus: { pending: 2 },
    byFeature: {
      cost: { total: 1, awaitingDecision: 1, informational: 0 },
      rebalancing: { total: 1, awaitingDecision: 1, informational: 0 },
    },
    pendingEstimatedValueUsd: 2034.56,
  },
});

beforeEach(() => mockFetch.mockReset());

describe("fmtSavingDisplay — $X,XXX.XX per month with basis (G6-D8)", () => {
  it("formats a typical value", () => {
    const node = fmtSavingDisplay(116.0, "monthly kWh moved to depot off-peak x price difference, 2026-08");
    const { getByTestId } = render(<>{node}</>);
    expect(getByTestId("saving-amount").textContent).toBe("$116.00 per month");
    expect(getByTestId("saving-basis").textContent).toContain("2026-08");
  });

  it("formats a zero value (real zero, not missing)", () => {
    const node = fmtSavingDisplay(0.0, "monthly kWh moved to depot off-peak x price difference, 2026-08");
    const { getByTestId } = render(<>{node}</>);
    expect(getByTestId("saving-amount").textContent).toBe("$0.00 per month");
  });

  it("formats a value with comma separator", () => {
    const node = fmtSavingDisplay(1234.56, "maintenance above fleet-model median, 2026-08");
    const { getByTestId } = render(<>{node}</>);
    expect(getByTestId("saving-amount").textContent).toBe("$1,234.56 per month");
  });

  it("returns '—' for null", () => {
    const node = fmtSavingDisplay(null, "basis text");
    const { container } = render(<>{node}</>);
    expect(container.textContent).toBe("—");
  });

  it("returns '—' for undefined", () => {
    const node = fmtSavingDisplay(undefined, "basis text");
    const { container } = render(<>{node}</>);
    expect(container.textContent).toBe("—");
  });

  it("returns '—' for NaN", () => {
    const node = fmtSavingDisplay(NaN, "basis text");
    const { container } = render(<>{node}</>);
    expect(container.textContent).toBe("—");
  });
});

describe("ActionQueue — cost item rendering (C3/call 11)", () => {
  it("shows cause, month, and saving amount+basis from the queue item's parameters", async () => {
    mockFetch.mockImplementation(() => json(costQueueBody()));

    render(
      <MemoryRouter>
        <ActionQueue />
      </MemoryRouter>,
    );

    // Wait for the queue to load (no loading text in the table).
    await waitFor(() =>
      expect(document.body.textContent).not.toMatch(/Loading recommendations/),
    );

    // Cause from parameters.cause — rendered through the label map.
    expect(document.body.textContent).toContain("Repeat repair");
    // Month from parameters.month — assert via data-testid so the assertion
    // cannot be met by the basis text (which uses 2026-09, not 2026-10).
    const monthCell = document.querySelector("[data-testid='cost-month-AVX-FIND-COST-001']");
    expect(monthCell, "cost-month cell missing").not.toBeNull();
    expect(monthCell!.textContent).toContain("2026-10");
    // Cause cell via data-testid.
    const causeCell = document.querySelector("[data-testid='cost-cause-AVX-FIND-COST-001']");
    expect(causeCell, "cost-cause cell missing").not.toBeNull();
    // issues/2026-10-09-fi-cost-queue-defects/: the panel now translates the
    // cause code to a readable label. "repeat_repair" → "Repeat repair".
    expect(causeCell!.textContent).toContain("Repeat repair");
    expect(causeCell!.textContent).not.toContain("repeat_repair");
    // Saving cell via data-testid.
    const savingCell = document.querySelector("[data-testid='cost-saving-AVX-FIND-COST-001']");
    expect(savingCell, "cost-saving cell missing").not.toBeNull();
    expect(savingCell!.textContent).toContain("$1,234.56 per month");
    // Basis text (month 2026-09 is in the basis, not 2026-10).
    expect(savingCell!.textContent).toContain("maintenance above fleet-model median, 2026-09");
    // No "Est. $" old format for cost items.
    expect(document.body.textContent).not.toMatch(/Est\. \$/);
  });

  it("saving amount uses fmtSavingDisplay, not toLocaleString rounding", async () => {
    // Mutant: if the old Est. $${v.toLocaleString()} path is used, 1234.56 becomes "1,234.56"
    // without " per month". This test catches that mutant because it requires " per month".
    mockFetch.mockImplementation(() => json(costQueueBody()));
    render(
      <MemoryRouter>
        <ActionQueue />
      </MemoryRouter>,
    );
    await waitFor(() =>
      expect(document.body.textContent).not.toMatch(/Loading recommendations/),
    );
    // The amount must include " per month" — old format never did.
    expect(document.body.textContent).toContain("per month");
  });

  // W1: F_cost_branch_all_features — if item.feature === "cost" is changed to
  // `true` (applies to every feature), a rebalancing item would show
  // "$800.00 per month" instead of "Est. $800". This test catches that mutant.
  it("W1: cost branch only fires for cost items, not for non-cost features", async () => {
    mockFetch.mockImplementation(() => json(mixedQueueBody()));
    render(
      <MemoryRouter>
        <ActionQueuePanel features={["cost", "rebalancing"]} />
      </MemoryRouter>,
    );
    await waitFor(() =>
      expect(document.body.textContent).not.toMatch(/Loading recommendations/),
    );
    // The cost item shows "$1,234.56 per month".
    expect(document.body.textContent).toContain("$1,234.56 per month");
    // The rebalancing item shows "Est. $800" in the old format,
    // not "$800.00 per month" (which would appear if the cost branch fired for every feature).
    expect(document.body.textContent).toContain("Est. $800");
    expect(document.body.textContent).not.toContain("$800.00 per month");
  });
});
