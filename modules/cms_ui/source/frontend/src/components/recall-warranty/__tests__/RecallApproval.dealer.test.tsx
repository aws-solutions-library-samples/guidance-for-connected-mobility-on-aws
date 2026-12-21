// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Red-phase tests for recall approval dealer picker — task 1.7, item 6.
//
// Spec: .kiro/specs/2026-10-05-fi-recall-warranty-stage-c/spec.md § D15, D11
//
// These tests MUST FAIL until task 6.3 wires the dealer picker into the
// recall action-queue approve path (components/fleet-intelligence/action-queue/).
//
// Properties pinned here:
//   - When the operator approves a book_recall_service action, the approve API
//     call includes `dealer_id` set to the dealer the operator chose via
//     ScheduleRecallServiceModal (D15 reuse of useDealerOptions + Cloudscape Select).
//   - The dealer_id is NOT hard-coded; it comes from the user's selection.
//   - Two different dealer selections produce two different dealer_id values.
//   - The action kind is `book_recall_service`, not `ground_vehicle` — D11 states
//     that ground_vehicle's body may change nothing; dealer_id belongs to
//     book_recall_service.
//
// W-5 fix: The dealer picker belongs on the action-queue approval, not on
// RecallsTab (D15 / task 6.3). Rendering RecallsTab here means:
//   - A correct implementation that leaves RecallsTab without an approve button
//     fails all 3 (no_approve_in_recalls_tab mutant).
//   - Under it.fails those 3 tests stay green on such an implementation and never
//     flip — "a recall approval sends the chosen dealer_id" is never guarded.
// The tests now render ActionQueuePanel (the component task 6.3 will extend to add
// the dealer picker for book_recall_service items). They remain it.fails until
// task 6.3 adds the ScheduleRecallServiceModal integration to ActionQueuePanel.
//
// W-4 tile fix: the tile tests render the overview and read each tile's own link
// (see section 2 below); they are it.fails until task 6.4 points them at their tabs.

import React from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, it, expect, vi, beforeEach } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.invalid" }));

// Mock useDealerOptions the same way ScheduleRecallServiceModal.dealers.test.tsx does,
// so the hook's authFetch call is suppressed and the only authFetch call the test sees
// is the approve call itself.
const dealerOptionsMock = vi.fn();
vi.mock("../../../hooks/useDealerOptions", async () => {
  const actual = await vi.importActual<typeof import("../../../hooks/useDealerOptions")>(
    "../../../hooks/useDealerOptions",
  );
  return {
    ...actual,
    useDealerOptions: (...args: unknown[]) => dealerOptionsMock(...args),
  };
});

// W-5 fix: Mock the ActionQueuePanel's required context hooks and API so the component
// renders without crashing and fetchQueue returns the book_recall_service item.
// These mocks mirror ActionQueuePanel.test.tsx.
vi.mock("../../fleet-intelligence/action-queue/actionQueueApi", () => ({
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

vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "flt-meridian-range-001" })),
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

// Stub AutoApprovalRules to avoid its own authFetch call.
vi.mock("../../tco/AutoApprovalRules", () => ({
  default: () => <div data-testid="rules-stub" />,
}));

// W-5 fix: render ActionQueuePanel (the component task 6.3 extends with the dealer picker),
// not RecallsTab. The import will fail until ActionQueuePanel exists at this path AND
// task 6.3 has wired in ScheduleRecallServiceModal for book_recall_service items.
// eslint-disable-next-line @typescript-eslint/no-inferrable-types
const _actionQueuePath: string = "../../fleet-intelligence/action-queue/ActionQueuePanel";

import { approveItem, fetchQueue } from "../../fleet-intelligence/action-queue/actionQueueApi";
import type { QueueResponse } from "../../fleet-intelligence/action-queue/actionQueueApi";

// The dealer picker's own Select. Since main's Status filter (issues/2026-10-09-fi-cost-queue-defects/)
// the queue renders another Select first, so an unscoped findSelect() drives the wrong control
// (stage C 6.6 review cycle 1 C1).
const DEALER_SELECT = '[data-testid="recall-dealer-picker-select"]';

const mockFetchQueue = fetchQueue as unknown as ReturnType<typeof vi.fn>;
const mockApproveItem = approveItem as unknown as ReturnType<typeof vi.fn>;

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const SAFETY_TEXT =
  "Do not drive this vehicle until the remedy has been completed.";

// book_recall_service is the action kind that carries dealer_id (D11 / D15).
// ground_vehicle's body may change nothing per D11.
const RECALL_QUEUE_ITEM = {
  findingId: "FINDING-RECALL-001",
  agentId: "agent-fi-recall-warranty",
  findingKind: "fleet.recall.vehicle",
  feature: "recall" as const,
  severity: "critical",
  confidence: "high",
  headline: "Safety recall: HIGH VOLTAGE BATTERY",
  detail: "Vehicle confirmed with fault code P0B77.",
  computedAt: "2026-10-05T10:00:00Z",
  expiresAt: null,
  agentVersion: "0.1.0",
  vin: "MRDNAZ2024000001",
  location: null,
  recommendedAction: {
    actionKind: "book_recall_service",
    targetSystem: "dms",
    parameters: {
      vehicle_id: "MRDN0000000000001",
      campaign_id: "MRD-2026-002",
    },
    estimatedValueUsd: null,
    estimatedValueBasis: null,
  },
  informational: false,
  autoApprovable: false,
  operatorRequiredReason: "Safety recall — operator must confirm service appointment.",
  disclosureTxt: SAFETY_TEXT,
  evidence: [],
  evidenceTotal: 0,
  queueStatus: "pending" as const,
  statusReason: null,
  errorStatus: null,
  decision: null,
};

const QUEUE_RESPONSE: QueueResponse = {
  queueState: "data",
  checkedAt: "2026-10-05T12:00:00Z",
  asOf: "2026-10-05T11:00:00Z",
  fleetsChecked: 1,
  items: [RECALL_QUEUE_ITEM],
  summary: {
    total: 1,
    awaitingDecision: 1,
    informational: 0,
    byStatus: { pending: 1 },
    byFeature: { recall: { total: 1, awaitingDecision: 1, informational: 0 } },
    pendingEstimatedValueUsd: null,
  },
  activity: [],
  activityTotal: 0,
  agents: [
    {
      agentId: "agent-fi-recall-warranty",
      label: "Recall and warranty agent",
      state: "ran",
      lastRanAt: "2026-10-05T11:00:00Z",
      stale: false,
      components: [],
    },
  ],
  neverRan: [],
};

const DEALER_OPTIONS = [
  { value: "DMS-RTX-001", label: "Meridian East Bay", description: "district-east" },
  { value: "DMS-RTX-002", label: "Meridian South Shore", description: "district-south" },
];

function dealerReadyState() {
  return {
    options: DEALER_OPTIONS,
    status: "ready" as const,
    errorMessage: "",
    reload: vi.fn(),
  };
}

beforeEach(() => {
  mockFetchQueue.mockReset();
  mockApproveItem.mockReset();
  dealerOptionsMock.mockReset();
  // Default: useDealerOptions returns ready with the two rooftops.
  dealerOptionsMock.mockReturnValue(dealerReadyState());
  // Default: fetchQueue returns the recall action item.
  mockFetchQueue.mockResolvedValue(QUEUE_RESPONSE);
  // Default: approveItem returns success.
  mockApproveItem.mockResolvedValue({ status: "approved", actionId: "ACTION-RECALL-001" });
});

// ---------------------------------------------------------------------------
// 1 — Recall approval sends the chosen dealer_id
// ---------------------------------------------------------------------------

describe("Recall approval — dealer_id in approve call", () => {
  it("approve sends the selected dealer_id in the request body", async () => {
    const { default: ActionQueuePanel } = await import(/* @vite-ignore */ _actionQueuePath);
    render(<ActionQueuePanel features={["recall", "warranty", "health"]} />);

    // Wait for the queue to load and show the approve button for the recall action.
    const approveBtn = await screen.findByRole("button", { name: /^(approve|book service)$/i });
    fireEvent.click(approveBtn);

    // The dealer picker (ScheduleRecallServiceModal) should appear.
    // useDealerOptions is mocked to return ready state, so the Cloudscape Select
    // is enabled.  Drive it with Cloudscape test utils (Select exposes no combobox
    // role and ignores fireEvent.change on the trigger).
    const select = createWrapper(document.body).findSelect(DEALER_SELECT)!;
    await act(async () => select.openDropdown());
    // Select "Meridian South Shore" (index 2, 1-based).
    await act(async () => select.selectOption(2));

    // Confirm the selection.
    const scheduleBtn = await screen.findByRole("button", { name: /schedule|confirm|submit/i });
    fireEvent.click(scheduleBtn);

    await waitFor(() => expect(mockApproveItem).toHaveBeenCalled());

    // approveItem(findingId, parameters) — the parameters must include dealer_id.
    const approveCalls = mockApproveItem.mock.calls;
    expect(approveCalls.length).toBeGreaterThan(0);

    const lastCall = approveCalls[approveCalls.length - 1];
    // approveItem(findingId: string, parameters?: Record<string, unknown>)
    const params: Record<string, unknown> = lastCall[1] ?? {};
    expect(params).toHaveProperty("dealer_id", "DMS-RTX-002");
  });

  it("approve with first dealer sends first dealer_id", async () => {
    const { default: ActionQueuePanel } = await import(/* @vite-ignore */ _actionQueuePath);
    render(<ActionQueuePanel features={["recall", "warranty", "health"]} />);

    const approveBtn = await screen.findByRole("button", { name: /^(approve|book service)$/i });
    fireEvent.click(approveBtn);

    const select = createWrapper(document.body).findSelect(DEALER_SELECT)!;
    await act(async () => select.openDropdown());
    // Select "Meridian East Bay" (index 1, 1-based).
    await act(async () => select.selectOption(1));

    const scheduleBtn = await screen.findByRole("button", { name: /schedule|confirm|submit/i });
    fireEvent.click(scheduleBtn);

    await waitFor(() => expect(mockApproveItem).toHaveBeenCalled());

    const approveCalls = mockApproveItem.mock.calls;
    expect(approveCalls.length).toBeGreaterThan(0);

    const lastCall = approveCalls[approveCalls.length - 1];
    const params: Record<string, unknown> = lastCall[1] ?? {};
    expect(params).toHaveProperty("dealer_id", "DMS-RTX-001");
  });

  it("different dealer selections produce different dealer_id values", async () => {
    // First render: select DMS-RTX-001.
    const { default: ActionQueuePanel } = await import(/* @vite-ignore */ _actionQueuePath);
    const { unmount } = render(<ActionQueuePanel features={["recall", "warranty", "health"]} />);

    let approveBtn = await screen.findByRole("button", { name: /^(approve|book service)$/i });
    fireEvent.click(approveBtn);
    let select = createWrapper(document.body).findSelect(DEALER_SELECT)!;
    await act(async () => select.openDropdown());
    await act(async () => select.selectOption(1)); // DMS-RTX-001
    let scheduleBtn = await screen.findByRole("button", { name: /schedule|confirm|submit/i });
    fireEvent.click(scheduleBtn);
    await waitFor(() => expect(mockApproveItem).toHaveBeenCalledTimes(1));
    const dealer1 = (mockApproveItem.mock.calls[0][1] ?? {}).dealer_id as string;

    unmount();
    mockApproveItem.mockReset();
    mockFetchQueue.mockReset();
    dealerOptionsMock.mockReturnValue(dealerReadyState());
    mockFetchQueue.mockResolvedValue(QUEUE_RESPONSE);
    mockApproveItem.mockResolvedValue({ status: "approved", actionId: "ACTION-RECALL-001" });

    // Second render: select DMS-RTX-002.
    render(<ActionQueuePanel features={["recall", "warranty", "health"]} />);

    approveBtn = await screen.findByRole("button", { name: /^(approve|book service)$/i });
    fireEvent.click(approveBtn);
    select = createWrapper(document.body).findSelect(DEALER_SELECT)!;
    await act(async () => select.openDropdown());
    await act(async () => select.selectOption(2)); // DMS-RTX-002
    scheduleBtn = await screen.findByRole("button", { name: /schedule|confirm|submit/i });
    fireEvent.click(scheduleBtn);
    await waitFor(() => expect(mockApproveItem).toHaveBeenCalledTimes(1));
    const dealer2 = (mockApproveItem.mock.calls[0][1] ?? {}).dealer_id as string;

    expect(dealer1).toBe("DMS-RTX-001");
    expect(dealer2).toBe("DMS-RTX-002");
    expect(dealer1).not.toBe(dealer2);
  });

  it("approve body contains no recall_id or vehicle_vin", async () => {
    const { default: ActionQueuePanel } = await import(/* @vite-ignore */ _actionQueuePath);
    render(<ActionQueuePanel features={["recall", "warranty", "health"]} />);

    const approveBtn = await screen.findByRole("button", { name: /^(approve|book service)$/i });
    fireEvent.click(approveBtn);

    const select = createWrapper(document.body).findSelect(DEALER_SELECT)!;
    await act(async () => select.openDropdown());
    await act(async () => select.selectOption(1));

    const scheduleBtn = await screen.findByRole("button", { name: /schedule|confirm|submit/i });
    fireEvent.click(scheduleBtn);

    await waitFor(() => expect(mockApproveItem).toHaveBeenCalled());

    const lastCall = mockApproveItem.mock.calls[mockApproveItem.mock.calls.length - 1];
    const params: Record<string, unknown> = lastCall[1] ?? {};
    expect(params).not.toHaveProperty("recall_id");
    expect(params).not.toHaveProperty("vehicle_vin");
  });
});

// ---------------------------------------------------------------------------
// 2 — Overview tiles link to the matching /warranty tab (task 1.7 item 6; D15; task 6.4)
//
// Review cycle 2 W-4: the tile's own rendered link is what the operator clicks, so these
// tests render the overview and read the link inside each tile (the pattern of
// FleetIntelligenceOverview.test.tsx "each tile links to its full screen").
// FEATURE_ROUTE is the queue-item route, not the tile link, so it is not asserted here.
// The recalls tile links to the Recalls tab (?tab=recalls) and the warranty recovery
// tile links to the Recommendations tab (?tab=recommendations).
// ---------------------------------------------------------------------------

async function tileHrefs(tileId: "recalls" | "warranty"): Promise<(string | null)[]> {
  const overviewPath: string = "../../fleet-intelligence/overview/FleetIntelligenceOverview";
  const { FleetIntelligenceOverview } = await import(/* @vite-ignore */ overviewPath);
  const pending = () => new Promise<never>(() => {});
  const sources = {
    actionQueue: vi.fn(pending), recalls: vi.fn(pending), cost: vi.fn(pending),
    utilization: vi.fn(pending), warranty: vi.fn(pending), lifecycle: vi.fn(pending),
    activity: vi.fn(pending),
  };
  render(
    <MemoryRouter initialEntries={["/fleet-intelligence/overview"]}>
      <FleetIntelligenceOverview sources={sources} now={new Date(2026, 9, 1, 10, 30)} />
    </MemoryRouter>,
  );
  const tile = await screen.findByTestId(`fi-tile-${tileId}`);
  return within(tile).getAllByRole("link").map((a) => a.getAttribute("href"));
}

describe("Overview tile links to Recalls & Coverage tab", () => {
  it("the recalls tile links to the Recalls tab", async () => {
    expect(await tileHrefs("recalls")).toContain("/warranty?tab=recalls");
  });

  it("the warranty tile links to the Recommendations tab", async () => {
    expect(await tileHrefs("warranty")).toContain("/warranty?tab=recommendations");
  });

  it("today both tiles render a link into Recalls & Coverage (guards the probe itself)", async () => {
    // Not red: proves tileHrefs() finds the tiles' links, so the two tests above fail
    // only on the tab, never because the probe found nothing.
    expect((await tileHrefs("recalls")).some((h) => h?.startsWith("/warranty"))).toBe(true);
  });
});


// ---------------------------------------------------------------------------
// 3 — The agent's rooftop is preselected only when the roster has it (Group 6)
// ---------------------------------------------------------------------------

describe("Recall approval — the agent's rooftop", () => {
  const withDealer = (dealerId: string): QueueResponse => ({
    ...QUEUE_RESPONSE,
    items: [{
      ...RECALL_QUEUE_ITEM,
      recommendedAction: {
        ...RECALL_QUEUE_ITEM.recommendedAction,
        parameters: { ...RECALL_QUEUE_ITEM.recommendedAction.parameters, dealer_id: dealerId },
      },
    }],
  });

  it("a roster rooftop named by the agent is preselected and sent unchanged", async () => {
    mockFetchQueue.mockResolvedValue(withDealer("DMS-RTX-002"));
    const { default: ActionQueuePanel } = await import(/* @vite-ignore */ _actionQueuePath);
    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByRole("button", { name: /^approve$/i }));
    fireEvent.click(await screen.findByRole("button", { name: /schedule service/i }));
    await waitFor(() => expect(mockApproveItem).toHaveBeenCalled());
    expect((mockApproveItem.mock.calls[0][1] ?? {}).dealer_id).toBe("DMS-RTX-002");
  });

  it("a rooftop outside the roster is not preselected, so nothing is sent until one is chosen", async () => {
    mockFetchQueue.mockResolvedValue(withDealer("DMS-RTX-999"));
    const { default: ActionQueuePanel } = await import(/* @vite-ignore */ _actionQueuePath);
    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByRole("button", { name: /^approve$/i }));
    const schedule = await screen.findByRole("button", { name: /schedule service/i });
    expect(schedule.hasAttribute("disabled") || schedule.getAttribute("aria-disabled") === "true").toBe(true);
    fireEvent.click(schedule);
    expect(mockApproveItem).not.toHaveBeenCalled();
  });
});
