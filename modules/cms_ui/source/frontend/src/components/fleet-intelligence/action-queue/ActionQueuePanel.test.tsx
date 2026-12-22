// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for ActionQueuePanel.
// Spec: AVX spec 2026-10-02-fi-action-queue-stage-a, Group 5 task 3 (Accept criteria).
//
// Verified cases:
//   - blocked item: shows statusReason
//   - refused item: shows statusReason
//   - failed item: shows statusReason AND errorStatus
//   - stalled item: shows STALLED_REASON
//   - entry with no failure_reason: shows NO_REASON
//   - entry whose note carries a sentinel: sentinel is never rendered (contract § 7)

import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach, type Mock } from "vitest";
import { act } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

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
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-A" })),
}));

vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({ isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true })),
}));

// Stub out the rules component to avoid its own fetch in panel tests.
vi.mock("../../tco/AutoApprovalRules", () => ({
  default: () => <div data-testid="rules-stub" />,
}));

// ─── Imports after mocks ───────────────────────────────────────────────────────

import { approveItem, declineItem, fetchQueue } from "./actionQueueApi";
import { fireEvent } from "@testing-library/react";
import { useUserRole } from "../../../auth/useUserRole";
import ActionQueuePanel from "./ActionQueuePanel";
import type { QueueItem, QueueResponse } from "./actionQueueApi";

// ─── Test helpers ──────────────────────────────────────────────────────────────

const NO_REASON = "AVX did not record a reason.";
const STALLED_REASON =
  "AVX recorded this approval, but the system it was sent to never reported back.";

function makeItem(overrides: Partial<QueueItem> = {}): QueueItem {
  return {
    findingId: "AVX-FIND-001",
    agentId: "agent-2-vehicle-health",
    findingKind: "health.battery",
    feature: "health",
    severity: "attention",
    confidence: "high",
    headline: "Battery at low charge",
    detail: null,
    computedAt: "2026-10-03T02:00:00Z",
    expiresAt: null,
    agentVersion: "0.1.0",
    vin: "MRDN0000000000015",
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

function makeResponse(items: QueueItem[]): QueueResponse {
  return {
    queueState: "data",
    checkedAt: "2026-10-03T15:00:00Z",
    asOf: "2026-10-03T14:51:49Z",
    fleetsChecked: 1,
    items,
    summary: {
      total: items.length,
      awaitingDecision: 0,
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

// ─── Tests ─────────────────────────────────────────────────────────────────────

describe("ActionQueuePanel — failure-reason display (contract § 3, § 14)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows statusReason for a blocked item", async () => {
    const reason = "Operator sign-off is required before this action can run.";
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([
        makeItem({
          findingId: "AVX-FIND-BLOCKED",
          headline: "Blocked item",
          queueStatus: "blocked",
          statusReason: reason,
        }),
      ]),
    );

    render(<ActionQueuePanel features={["health"]} />);
    await screen.findByText("Blocked item");
    expect(screen.getByTestId("status-reason-AVX-FIND-BLOCKED").textContent).toBe(reason);
  });

  it("shows statusReason for a refused item", async () => {
    const reason = "The target system refused the request.";
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([
        makeItem({
          findingId: "AVX-FIND-REFUSED",
          headline: "Refused item",
          queueStatus: "refused",
          statusReason: reason,
        }),
      ]),
    );

    render(<ActionQueuePanel features={["health"]} />);
    await screen.findByText("Refused item");
    expect(screen.getByTestId("status-reason-AVX-FIND-REFUSED").textContent).toBe(reason);
  });

  // AVX contract § 10b: a refused item's reason can be the target's own sentence, which
  // came from another system. It is shown word for word and only ever as text.
  it.each([
    "Vehicle MRDVEH00000000021 is grounded and can't be moved.",
    '<img src=x onerror="alert(1)"><b>bold</b>',
  ])("renders the target's own refusal sentence as text: %s", async (reason) => {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([
        makeItem({
          findingId: "AVX-FIND-OWN-WORDS",
          headline: "Refused in CMS's words",
          queueStatus: "refused",
          statusReason: reason,
          errorStatus: 409,
        }),
      ]),
    );

    render(<ActionQueuePanel features={["health"]} />);
    await screen.findByText("Refused in CMS's words");
    const cell = screen.getByTestId("status-reason-AVX-FIND-OWN-WORDS");
    expect(cell.textContent).toBe(reason);
    expect(cell.querySelector("img, b")).toBeNull();
  });

  it("shows statusReason and errorStatus for a failed item", async () => {
    const reason = "DMS did not accept the request (HTTP 400).";
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([
        makeItem({
          findingId: "AVX-FIND-FAILED",
          headline: "Failed item",
          queueStatus: "failed",
          statusReason: reason,
          errorStatus: 400,
        }),
      ]),
    );

    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Failed item");
    expect(screen.getByTestId("status-reason-AVX-FIND-FAILED").textContent).toBe(reason);
    expect(screen.getByTestId("error-status-AVX-FIND-FAILED").textContent).toBe("HTTP 400");
  });

  it("shows the § 3 stalled sentence for a stalled item", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([
        makeItem({
          findingId: "AVX-FIND-STALLED",
          headline: "Stalled item",
          queueStatus: "stalled",
          // statusReason from the server is overridden by STALLED_REASON for stalled items.
          statusReason: null,
        }),
      ]),
    );

    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText("Stalled item");
    expect(screen.getByTestId("status-reason-AVX-FIND-STALLED").textContent).toBe(STALLED_REASON);
  });

  it("shows NO_REASON when a failure entry has no statusReason", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([
        makeItem({
          findingId: "AVX-FIND-NOREASON",
          headline: "Item without reason",
          queueStatus: "blocked",
          statusReason: null,
        }),
      ]),
    );

    render(<ActionQueuePanel features={["health"]} />);
    await screen.findByText("Item without reason");
    expect(screen.getByTestId("status-reason-AVX-FIND-NOREASON").textContent).toBe(NO_REASON);
  });

  it("never renders an audit entry's note or by, even if they reach the browser (contract § 7)", async () => {
    const SENTINEL = "SENTINEL_AUDIT_NOTE_7a9f3b";
    const item = makeItem({
      findingId: "AVX-FIND-AUDIT",
      headline: "Decided item",
      queueStatus: "failed",
      statusReason: "DMS did not accept the request (HTTP 400).",
      recommendedAction: { actionKind: "book_recall_service", targetSystem: "dms", parameters: {},
        estimatedValueUsd: null, estimatedValueBasis: null },
      decision: { actionId: "A", findingId: "AVX-FIND-AUDIT", actionKind: "book_recall_service", targetSystem: "dms",
        status: "failed", decision: "approved", decidedByKind: "operator", decidedByYou: false, createdAt: null,
        updatedAt: null, targetRef: null, parameters: {}, decidedByName: null,
        auditTrail: [{ at: "2026-10-03T14:00:00Z", fromStatus: "pending_execution", toStatus: "failed",
          failureKind: "executor_terminal_error", failureReason: "DMS did not accept the request (HTTP 400).",
          errorStatus: 400, guardrail: null,
          ...({ note: SENTINEL, by: SENTINEL } as Record<string, unknown>) }] },
    });
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([item]));
    const { container } = render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText("Decided item");
    expect(container.textContent).not.toContain(SENTINEL);
  });

  it("never renders a note field even when injected onto the item (contract § 7)", async () => {
    // CMS strips `note` server-side, so the browser should never receive it.
    // This test verifies the component does not accidentally render any such field.
    const SENTINEL = "SENTINEL_NOTE_MUST_NEVER_RENDER_7a9f3b";
    const item = makeItem({
      findingId: "AVX-FIND-NOTE",
      headline: "Item with injected note",
      queueStatus: "failed",
      statusReason: "DMS did not accept the request (HTTP 400).",
    });
    // Inject the sentinel onto the item as if a rogue CMS response included it.
    (item as unknown as Record<string, unknown>)["note"] = SENTINEL;

    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([item]));

    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Item with injected note");

    expect(container.textContent).not.toContain(SENTINEL);
  });
});

describe("ActionQueuePanel — queue states", () => {
  beforeEach(() => vi.clearAllMocks());

  it("shows loading state initially", () => {
    (fetchQueue as Mock).mockReturnValue(new Promise(() => {})); // never resolves
    render(<ActionQueuePanel features={["cost"]} />);
    expect(screen.getByTestId("queue-loading")).toBeTruthy();
  });

  it("initial load draws the table with its header, filters and columns, loading inside it, above the rules (user, 2026-10-29)", () => {
    (fetchQueue as Mock).mockReturnValue(new Promise(() => {})); // never resolves
    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    const table = createWrapper(container).findTable()!;
    expect(table).not.toBeNull();
    expect(table.getElement().getAttribute("data-testid")).toBe("queue-loading");
    expect(table.findLoadingText()?.getElement().textContent).toBe("Loading recommendations");
    expect(table.findHeaderSlot()?.getElement().textContent).toContain("Recommendations");
    expect(table.findFilterSlot()?.findSelect()).not.toBeNull();
    expect(within(table.getElement()).getByTestId("queue-vin-filter")).toBeTruthy();
    expect(table.findColumnHeaders().length).toBeGreaterThan(0);
    // No loading line outside the table, and the table comes before the auto-approval rules.
    expect(document.body.textContent).not.toMatch(/Loading the queue/);
    const rules = screen.getByText("Auto-approval rules");
    expect(table.getElement().compareDocumentPosition(rules) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("the loading table has the loaded table's columns, so nothing shifts when the queue arrives", async () => {
    let resolve!: (r: QueueResponse) => void;
    (fetchQueue as Mock).mockReturnValueOnce(new Promise<QueueResponse>((r) => { resolve = r; }));
    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    const headers = () => createWrapper(container).findTable()!.findColumnHeaders().map((h) => h.getElement().textContent);
    const loading = headers();
    await act(async () => { resolve(makeResponse([makeItem()])); });
    await waitFor(() => expect(createWrapper(container).findTable()!.findLoadingText()).toBeNull());
    expect(headers()).toEqual(loading);
  });

  it("shows nothing-to-decide when queue is empty", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce({
      ...makeResponse([]),
      queueState: "empty" as const,
      asOf: "2026-10-03T14:00:00Z",
    });
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("queue-empty");
    expect(screen.getByTestId("queue-empty").textContent).toMatch(/nothing to decide/i);
  });

  it("shows agent-never-ran message when no agent has run", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce({
      ...makeResponse([]),
      queueState: "agent_never_ran" as const,
      agents: [
        {
          agentId: "agent-fi-cost",
          label: "Cost agent",
          state: "never_ran" as const,
          lastRanAt: null,
          stale: false,
          components: [],
        },
      ],
    });
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("queue-never-ran");
    expect(screen.getByTestId("queue-never-ran").textContent).toMatch(
      /cost agent.*has not run yet/i,
    );
  });

  it("renders the rules section on data state", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([]));
    render(<ActionQueuePanel features={["health"]} />);
    // The AutoApprovalRules stub renders as rules-stub regardless of state.
    await waitFor(() => expect(screen.queryByTestId("rules-stub")).not.toBeNull());
  });
});

// ─── Decisions ─────────────────────────────────────────────────────────────────

const FI_ITEM = (over: Partial<QueueItem> = {}) =>
  makeItem({
    findingId: "AVX-FIND-FI",
    agentId: "agent-fi-recall-warranty",
    feature: "recall",
    headline: "Book recall service for MRDN0000000000015",
    informational: false,
    recommendedAction: {
      actionKind: "book_recall_service",
      targetSystem: "dms",
      parameters: { dealer_id: "DLR-MRD-01" },
      estimatedValueUsd: null,
      estimatedValueBasis: null,
    },
    operatorRequiredReason: "Booking recall service needs a fleet operator.",
    ...over,
  });

// A warranty-claim item exercises the generic approve, override and refusal paths: recall
// bookings now always go through the rooftop picker (spec D15; tested in
// recall-warranty/__tests__/RecallApproval.dealer.test.tsx and below), so they no longer
// reach "Approve" directly or show "Approve with changes".
const CLAIM_ITEM = (over: Partial<QueueItem> = {}) =>
  FI_ITEM({
    headline: "Warranty claim candidate: approved — LBR-HVB-RECALL-001",
    recommendedAction: {
      actionKind: "submit_warranty_claim",
      targetSystem: "dms",
      parameters: { notes: "Coolant pump replaced under warranty." },
      estimatedValueUsd: null,
      estimatedValueBasis: null,
    },
    ...over,
  });

describe("ActionQueuePanel — decisions", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (useUserRole as Mock).mockReturnValue({ isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true });
  });

  it("shows a failed approve's reason as soon as the approve returns (spec D14)", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([CLAIM_ITEM()]));
    (approveItem as Mock).mockResolvedValueOnce({
      decision: {},
      item: CLAIM_ITEM({ queueStatus: "failed", statusReason: "DMS did not accept the request (HTTP 400).", errorStatus: 400,
        decision: { actionId: "A", findingId: "AVX-FIND-FI", actionKind: "submit_warranty_claim", targetSystem: "dms",
          status: "failed", decision: "approved", decidedByKind: "operator", decidedByYou: true, createdAt: null,
          updatedAt: null, targetRef: null, decidedByName: null, auditTrail: [] } }),
    });
    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    await waitFor(() =>
      expect(screen.getByTestId("status-reason-AVX-FIND-FI").textContent).toBe("DMS did not accept the request (HTTP 400)."));
    expect(screen.getByTestId("error-status-AVX-FIND-FI").textContent).toBe("HTTP 400");
    expect(screen.getByText("Approved by you")).toBeTruthy();
    expect(approveItem).toHaveBeenCalledWith("AVX-FIND-FI", undefined);
  });

  it("approve with changes sends the edited parameters", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([CLAIM_ITEM()]));
    (approveItem as Mock).mockResolvedValueOnce({ decision: {}, item: CLAIM_ITEM({ queueStatus: "overridden" }) });
    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByRole("button", { name: "Approve with changes" }));
    const input = (await screen.findByTestId("override-notes")).querySelector("input")!;
    fireEvent.change(input, { target: { value: "Replaced the pump; fault cleared." } });
    const buttons = screen.getAllByRole("button", { name: "Approve with changes" });
    fireEvent.click(buttons[buttons.length - 1]);
    await waitFor(() =>
      expect(approveItem).toHaveBeenCalledWith("AVX-FIND-FI", { notes: "Replaced the pump; fault cleared." }));
  });

  it("a recall booking that names a rooftop still opens the picker, with that rooftop chosen", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([FI_ITEM()]));
    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    expect(await screen.findByRole("button", { name: "Schedule service" })).toBeTruthy();
    expect(approveItem).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Approve with changes" })).toBeNull();
  });

  it("decline sends the reason", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([FI_ITEM()]));
    (declineItem as Mock).mockResolvedValueOnce({ decision: {}, item: FI_ITEM({ queueStatus: "rejected" }) });
    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByRole("button", { name: "Decline" }));
    const input = screen.getByTestId("decline-reason-AVX-FIND-FI").querySelector("input")!;
    fireEvent.change(input, { target: { value: "Handled offline" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm decline" }));
    await waitFor(() => expect(declineItem).toHaveBeenCalledWith("AVX-FIND-FI", "Handled offline"));
    await screen.findByText("Declined");
  });

  it("an informational item has no approve or decline", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([makeItem({ informational: true })]));
    render(<ActionQueuePanel features={["health"]} />);
    await screen.findByText("Battery at low charge");
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.getByText("Informational: nothing to approve")).toBeTruthy();
  });

  it("read-only callers see no decision controls", async () => {
    (useUserRole as Mock).mockReturnValue({ isAdmin: false, isOperator: false, isViewer: true, isGuest: false, canWrite: false });
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([FI_ITEM()]));
    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(FI_ITEM().headline);
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Decline" })).toBeNull();
  });

  it("a refused approve shows a sentence, never the raw code", async () => {
    const { QueueApiError } = await import("./actionQueueApi");
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([CLAIM_ITEM()]));
    (approveItem as Mock).mockRejectedValueOnce(new QueueApiError(409, "already_decided"));
    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    await screen.findByText(/already decided this item/);
    expect(document.body.textContent).not.toContain("already_decided");
  });

  it("says when each agent last ran, and which have not", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce({
      ...makeResponse([FI_ITEM()]),
      agents: [
        { agentId: "agent-fi-recall-warranty", label: "Recall and warranty agent", state: "never_ran", lastRanAt: null,
          stale: false, components: [] },
        { agentId: "agent-2-vehicle-health", label: "Vehicle health agent", state: "ran", lastRanAt: "2026-10-03T14:51:49Z",
          stale: true, components: [
            { component: "battery", cadence: "daily", state: "never_ran", status: null, startedAt: null, finishedAt: null, stale: false },
            { component: "diagnostics", cadence: "frequent", state: "ran", status: "completed", startedAt: "2026-10-03T14:51:49Z",
              finishedAt: "2026-10-03T14:51:49Z", stale: true }] },
      ],
    });
    render(<ActionQueuePanel features={["recall", "health"]} />);
    const runs = await screen.findByTestId("queue-agent-runs");
    expect(runs.textContent).toContain("Recall and warranty agent has not run yet.");
    expect(runs.textContent).toMatch(/Vehicle health agent last ran .*Not run yet: battery\..*Late \(missed its schedule\): diagnostics\./);
  });

  it("shows an item's evidence values", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([makeItem({
      evidence: [{ kind: "cms.dtc.active", source: "cms.dtc_history", value: { code: "P0118" }, computedAt: null, provenance: "live", vin: null }],
      evidenceTotal: 8,
    })]));
    render(<ActionQueuePanel features={["health"]} />);
    const ev = await screen.findByTestId("evidence-AVX-FIND-001");
    expect(ev.textContent).toContain("Evidence (8)");
  });

  it("names the agents that have not run when items come from the ones that have", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce({
      ...makeResponse([makeItem({ informational: true })]),
      neverRan: ["agent-fi-recall-warranty"],
      agents: [{ agentId: "agent-fi-recall-warranty", label: "Recall and warranty agent", state: "never_ran",
                 lastRanAt: null, stale: false, components: [] }],
    });
    render(<ActionQueuePanel features={["recall", "warranty", "health"]} />);
    const note = await screen.findByTestId("queue-partial");
    expect(note.textContent).toBe("Recall and warranty agent has not run yet, so this list may not be complete.");
  });

  it("in a mixed list, the never-ran message names only the agents that never ran", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce({
      ...makeResponse([]), queueState: "agent_never_ran" as const, neverRan: ["agent-fi-recall-warranty"],
      agents: [
        { agentId: "agent-fi-recall-warranty", label: "Recall and warranty agent", state: "never_ran", lastRanAt: null, stale: false, components: [] },
        { agentId: "agent-2-vehicle-health", label: "Vehicle health agent", state: "ran", lastRanAt: "2026-10-03T14:51:49Z", stale: false, components: [] },
      ],
    });
    render(<ActionQueuePanel features={["recall", "warranty", "health"]} />);
    const msg = (await screen.findByTestId("queue-never-ran")).textContent ?? "";
    expect(msg).toMatch(/^Recall and warranty agent has not run yet/);
    expect(msg).not.toContain("Vehicle health agent");
  });

  it("two agents that never ran read 'have not run yet'", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce({
      ...makeResponse([]), queueState: "agent_never_ran" as const, neverRan: ["a", "b"],
      agents: [
        { agentId: "a", label: "Cost agent", state: "never_ran", lastRanAt: null, stale: false, components: [] },
        { agentId: "b", label: "Rebalancing agent", state: "never_ran", lastRanAt: null, stale: false, components: [] },
      ],
    });
    render(<ActionQueuePanel features={["cost", "rebalancing"]} />);
    expect((await screen.findByTestId("queue-never-ran")).textContent).toMatch(/^Cost agent and Rebalancing agent have not run yet/);
  });

  it("a platform-admin who is also a fleet-viewer sees no decision controls (server: read-only)", async () => {
    (useUserRole as Mock).mockReturnValue({ isAdmin: true, isOperator: false, isViewer: true, isGuest: false, canWrite: true });
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([FI_ITEM()]));
    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(FI_ITEM().headline);
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
  });

  it("a product-engineer without an operator group sees no decision controls", async () => {
    (useUserRole as Mock).mockReturnValue({ isAdmin: false, isOperator: false, isViewer: false, isGuest: false, canWrite: true });
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([FI_ITEM()]));
    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(FI_ITEM().headline);
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
  });

  it("an unavailable queue says why, and is not an empty list", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce({ ...makeResponse([]), queueState: "unavailable", reason: "runs_unreadable" });
    render(<ActionQueuePanel features={["health"]} />);
    const el = await screen.findByTestId("queue-unavailable");
    expect(el.textContent).toMatch(/run records couldn't be read/);
    expect(el.textContent).not.toMatch(/nothing to decide/i);
  });
});



// ── issues/2026-10-09-fi-cost-queue-defects/ ──

function costItem(overrides: Partial<QueueItem> = {}): QueueItem {
  return makeItem({
    findingId: "AVX-COST-001",
    agentId: "agent-fi-cost",
    findingKind: "fleet.cost.anomaly",
    feature: "cost",
    headline: "Cost anomaly on MRDN0000000000008",
    vin: "VIN-MRDN-0008",
    recommendedAction: {
      actionKind: "schedule_inspection",
      targetSystem: "fleet-ops",
      parameters: { cause: "charging_rate", month: "2026-10" },
      estimatedValueUsd: 400,
      estimatedValueBasis: "Monthly maintenance saving",
    },
    ...overrides,
  });
}

describe("ActionQueuePanel — cost cause label translation", () => {
  beforeEach(() => vi.clearAllMocks());

  it("renders 'Cause: Charging rate', not the raw code 'charging_rate'", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([costItem()]));
    render(<ActionQueuePanel features={["cost"]} />);
    const causeEl = await screen.findByTestId("cost-cause-AVX-COST-001");
    expect(causeEl.textContent).toContain("Cause: Charging rate");
    expect(causeEl.textContent).not.toContain("charging_rate");
  });

  it("falls back to the raw code when the cause isn't in the map", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([costItem({
        recommendedAction: {
          actionKind: "schedule_inspection",
          targetSystem: "fleet-ops",
          parameters: { cause: "a_novel_cause", month: "2026-10" },
          estimatedValueUsd: 0,
          estimatedValueBasis: null,
        },
      })]),
    );
    render(<ActionQueuePanel features={["cost"]} />);
    const causeEl = await screen.findByTestId("cost-cause-AVX-COST-001");
    expect(causeEl.textContent).toContain("a_novel_cause");
  });
});

describe("ActionQueuePanel — Status chip can't wrap mid-word", () => {
  beforeEach(() => vi.clearAllMocks());

  it("wraps the Status label in whiteSpace: nowrap so 'Waiting for a decision' is one line", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([costItem()]));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Cost anomaly on MRDN0000000000008");
    const statusLabel = screen.getByText("Waiting for a decision");
    // The label is nested inside the StatusIndicator chip, inside a span
    // that pins white-space to nowrap. Check both the parent chain and the
    // computed style.
    expect(statusLabel.closest("span")?.style.whiteSpace).toBe("nowrap");
  });
});

describe("ActionQueuePanel — Status filter and VIN search (issues/2026-10-09-fi-cost-queue-defects/)", () => {
  beforeEach(() => vi.clearAllMocks());

  it("renders a Status filter Select and a VIN search Input above the table", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([costItem()]));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Cost anomaly on MRDN0000000000008");

    // Both controls present with testids.
    expect(screen.getByTestId("queue-status-filter")).not.toBeNull();
    expect(screen.getByTestId("queue-vin-filter")).not.toBeNull();

    // Default label on the Select mirrors "All statuses".
    expect(screen.getByTestId("queue-status-filter").textContent).toContain("All statuses");
  });

  it("VIN search narrows the list", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([
      costItem({ findingId: "AVX-COST-A", vin: "VIN-A-0001", headline: "A row" }),
      costItem({ findingId: "AVX-COST-B", vin: "VIN-B-0002", headline: "B row" }),
    ]));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("A row");
    await screen.findByText("B row");

    const input = screen.getByTestId("queue-vin-filter").querySelector("input");
    if (!input) throw new Error("search input not found");
    fireEvent.change(input, { target: { value: "A-0001" } });

    await waitFor(() => {
      expect(screen.queryByText("B row")).toBeNull();
      expect(screen.getByText("A row")).not.toBeNull();
    });
  });
});

// ─── W5: recall group stability and M2 prevention ────────────────────────────

function makeRecallBookingItem(findingId: string, campaignId = "MRD-2024-001", item = "ITEM-A",
  vin = `VIN-${findingId}`): QueueItem {
  // One VIN per finding by default: groups span vehicles (G3-23).
  return makeItem({
    findingId, vin, feature: "recall", headline: `Book recall service ${findingId}`,
    recommendedAction: { actionKind: "book_recall_service", targetSystem: "dms",
      parameters: { dealer_id: "DLR-001" }, estimatedValueUsd: null, estimatedValueBasis: null },
    evidence: [{ kind: "recall.item", value: { campaign_id: campaignId, item, attempt: 1 }, source: null, computedAt: null as any, provenance: null, vin: null }],
  });
}

describe("W5: recall groups — M2 prevention (grouping key is recall.item, not recall.campaign)", () => {
  it("two items sharing recall.item form a group; their table rows have no Approve button", async () => {
    const item1 = makeRecallBookingItem("FIND-A");
    const item2 = makeRecallBookingItem("FIND-B");
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([item1, item2]));
    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findAllByText(item1.headline);
    // Both headlines visible (in group component and table); no row-level Approve buttons
    expect(screen.getAllByText(item1.headline).length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText(item2.headline).length).toBeGreaterThanOrEqual(1);
    // No row-level "Approve" buttons (they are inside the group component)
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
  });

  it("M2: items sharing only recall.campaign but different recall.item do NOT form a group", async () => {
    const item1 = makeRecallBookingItem("FIND-C", "MRD-2024-001", "ITEM-A");
    const item2 = makeRecallBookingItem("FIND-D", "MRD-2024-001", "ITEM-B");
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([item1, item2]));
    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(item1.headline);
    // No group component rendered; items show individual Approve buttons
    const approveBtns = screen.getAllByRole("button", { name: "Approve" });
    expect(approveBtns.length).toBeGreaterThanOrEqual(1);
  });
});

// ─── G3-23a: slot as part of the group-approval key ─────────────────────────

describe("G3-23a: slot separates exhausted items into distinct groups", () => {
  beforeEach(() => vi.clearAllMocks());

  function makeExhaustedItem(findingId: string, slot: "book" | "ground"): QueueItem {
    return makeItem({
      // One VIN per finding: groups span vehicles (G3-23).
      findingId, vin: `VIN-${findingId}`, feature: "recall", headline: `Recall exhausted ${findingId}`,
      recommendedAction: { actionKind: "book_recall_service", targetSystem: "dms",
        parameters: { dealer_id: "DLR-001" }, estimatedValueUsd: null, estimatedValueBasis: null },
      evidence: [{ kind: "recall.item",
        value: { campaign_id: "MRD-2024-001", item: "attempts_exhausted", slot, attempt: 1 },
        source: null, computedAt: null as never, provenance: null, vin: null }],
    });
  }

  it("two items with same (campaign,item) but different slot stay two groups (not one)", async () => {
    const bookItem1 = makeExhaustedItem("FIND-BOOK-A", "book");
    const bookItem2 = makeExhaustedItem("FIND-BOOK-B", "book");
    const groundItem1 = makeExhaustedItem("FIND-GROUND-A", "ground");
    const groundItem2 = makeExhaustedItem("FIND-GROUND-B", "ground");
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([bookItem1, bookItem2, groundItem1, groundItem2]));
    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findAllByText(bookItem1.headline);
    // Two groups: one for slot:book, one for slot:ground.
    expect(screen.queryAllByTestId("recall-group-label").length).toBe(2);
  });
});

// ─── G3-23b: deduplication — newest attempt per (vin, campaign, item, slot) ─

describe("G3-23b: queue shows only the newest attempt per (vin,campaign,item,slot)", () => {
  beforeEach(() => vi.clearAllMocks());

  function makeAttemptItem(findingId: string, vin: string, attempt: number, slot = "book"): QueueItem {
    return makeItem({
      findingId, vin, headline: `Attempt ${attempt} ${slot} for ${vin}`,
      feature: "recall",
      evidence: [{ kind: "recall.item",
        value: { campaign_id: "MRD-2024-001", item: "ITEM-A", slot, attempt },
        source: null, computedAt: null as never, provenance: null, vin: null }],
    });
  }

  it("attempt 2 hides attempt 1 for the same (vin,campaign,item,slot)", async () => {
    const a1 = makeAttemptItem("FIND-A1", "VIN-X", 1);
    const a2 = makeAttemptItem("FIND-A2", "VIN-X", 2);
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([a1, a2]));
    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(a2.headline);
    expect(screen.queryByText(a1.headline)).toBeNull();
  });

  it("attempt 2 for slot:book does NOT hide attempt 1 for slot:ground (different key)", async () => {
    const bookA1 = makeAttemptItem("BOOK-A1", "VIN-X", 1, "book");
    const groundA1 = makeAttemptItem("GROUND-A1", "VIN-X", 1, "ground");
    const bookA2 = makeAttemptItem("BOOK-A2", "VIN-X", 2, "book");
    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([bookA1, groundA1, bookA2]));
    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(bookA2.headline);
    expect(screen.queryByText(bookA1.headline)).toBeNull();       // hidden — same slot
    expect(screen.queryByText(groundA1.headline)).not.toBeNull(); // different slot, kept
  });
});

// ─── Merge of G3-23b with the Status filter (stage C 6.6 review cycle 1 W1) ──
// The queue de-duplicates recall attempts BEFORE the Status filter runs. Filtering first would
// let "Declined" bring back an attempt G3-23b hides (attempt 1 declined, attempt 2 waiting).

describe("G3-23b + Status filter: the filter sees only the newest attempt", () => {
  beforeEach(() => vi.clearAllMocks());

  function attempt(findingId: string, n: number, queueStatus: QueueItem["queueStatus"]): QueueItem {
    return makeItem({
      findingId, vin: "VIN-ORDER", headline: `Order check attempt ${n}`, feature: "recall", queueStatus,
      evidence: [{ kind: "recall.item",
        value: { campaign_id: "MRD-2024-001", item: "ITEM-A", slot: "book", attempt: n },
        source: null, computedAt: null as never, provenance: null, vin: null }],
    });
  }

  async function renderWithStatus(value: "pending" | "rejected") {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([attempt("ORDER-A1", 1, "rejected"), attempt("ORDER-A2", 2, "pending")]),
    );
    render(<ActionQueuePanel features={["recall"]} />);
    // Control: unfiltered, only the newest attempt shows.
    await screen.findByText("Order check attempt 2");
    expect(screen.queryByText("Order check attempt 1")).toBeNull();
    const status = createWrapper(document.body).findSelect('[data-testid="queue-status-filter"]')!;
    await act(async () => status.openDropdown());
    await act(async () => status.selectOptionByValue(value));
  }

  it("'Declined' shows neither attempt: the declined one is an older attempt, hidden", async () => {
    await renderWithStatus("rejected");
    await waitFor(() => expect(screen.queryByText("Order check attempt 2")).toBeNull());
    expect(screen.queryByText("Order check attempt 1")).toBeNull();
  });

  it("'Waiting' shows only the newest attempt", async () => {
    await renderWithStatus("pending");
    expect(await screen.findByText("Order check attempt 2")).not.toBeNull();
    expect(screen.queryByText("Order check attempt 1")).toBeNull();
  });
});

// ─── G7F1.10: disclosureTxt rendered verbatim in Recommendation cell (C1) ────

describe("G7F1.10: disclosureTxt rendered verbatim for fleet-health items", () => {
  const DIRECTIVE = "Stop driving now.  Have the vehicle towed.";

  beforeEach(() => vi.clearAllMocks());

  it("ground_vehicle item shows directive element with exact textContent", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([
        makeItem({
          findingId: "FID-G",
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
    await screen.findByTestId("headline-FID-G");
    const el = screen.getByTestId("queue-directive-FID-G");
    expect(el.textContent).toBe(DIRECTIVE);
  });

  it("book_fleet_service item shows directive element with exact textContent", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([
        makeItem({
          findingId: "FID-B",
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
    await screen.findByTestId("headline-FID-B");
    const el = screen.getByTestId("queue-directive-FID-B");
    expect(el.textContent).toBe(DIRECTIVE);
  });

  it("item with disclosureTxt null renders no directive element", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([
        makeItem({
          findingId: "FID-N",
          feature: "fleet-health",
          headline: "No directive item",
          disclosureTxt: null,
          queueStatus: "pending",
        }),
      ]),
    );
    render(<ActionQueuePanel features={["fleet-health"]} />);
    await screen.findByTestId("headline-FID-N");
    expect(screen.queryByTestId("queue-directive-FID-N")).toBeNull();
  });
});


// ─── G7F2.3 W1: directive Alert shown only for fleet-health feature ─────────

describe("G7F2.3 W1: disclosureTxt rendered only for fleet-health items, never for recall/warranty", () => {
  const WARRANTY_TXT = "Coverage group B: 36 months.  DMS decides coverage when the claim is filed.";
  const RECALL_TXT = "Brake fluid degradation detected.\n\nContinued driving may reduce stopping distance.\n\nVisit a dealer immediately.";

  beforeEach(() => vi.clearAllMocks());

  it("a warranty item with disclosureTxt renders no queue-directive element (W1 G7F2.3)", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([
        makeItem({
          findingId: "FID-W",
          feature: "warranty",
          headline: "Submit warranty claim",
          recommendedAction: {
            actionKind: "submit_warranty_claim",
            targetSystem: "dms",
            parameters: {},
            estimatedValueUsd: null,
            estimatedValueBasis: null,
          },
          disclosureTxt: WARRANTY_TXT,
          queueStatus: "pending",
        }),
      ]),
    );
    render(<ActionQueuePanel features={["warranty"]} />);
    await screen.findByTestId("headline-FID-W");
    expect(screen.queryByTestId("queue-directive-FID-W")).toBeNull();
  });

  it("a recall item with disclosureTxt renders no queue-directive element (W1 G7F2.3)", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(
      makeResponse([
        makeItem({
          findingId: "FID-R",
          feature: "recall",
          headline: "Book recall service",
          recommendedAction: {
            actionKind: "book_recall_service",
            targetSystem: "dms",
            parameters: {},
            estimatedValueUsd: null,
            estimatedValueBasis: null,
          },
          disclosureTxt: RECALL_TXT,
          queueStatus: "pending",
        }),
      ]),
    );
    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByTestId("headline-FID-R");
    expect(screen.queryByTestId("queue-directive-FID-R")).toBeNull();
  });
});

// ─── T2.2: pending filter excludes informational items ───────────────────────
// The "pending" status filter uses the same predicate as the sort:
// queueStatus === "pending" AND !item.informational.
// Without the fix, an informational pending item leaks through the filter.

describe("ActionQueuePanel — T2.2: pending filter excludes informational items", () => {
  beforeEach(() => vi.clearAllMocks());

  it("informational pending item is absent under 'pending', present under 'all'", async () => {
    const infoItem = makeItem({
      findingId: "INFO-PEND-1",
      queueStatus: "pending",
      informational: true,
      headline: "Informational pending headline",
      recommendedAction: null,
    });
    const normalItem = makeItem({
      findingId: "REAL-PEND-1",
      queueStatus: "pending",
      informational: false,
      headline: "Normal pending headline",
    });

    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([infoItem, normalItem]));
    render(<ActionQueuePanel features={["health"]} />);

    // Both visible under "all" (default)
    await screen.findByText("Informational pending headline");
    await screen.findByText("Normal pending headline");

    // Switch to "pending" filter
    const sel = createWrapper(document.body).findSelect('[data-testid="queue-status-filter"]')!;
    await act(async () => sel.openDropdown());
    await act(async () => sel.selectOptionByValue("pending"));

    // Informational item must be absent; normal pending item must stay
    await waitFor(() => {
      expect(screen.queryByText("Informational pending headline")).toBeNull();
      expect(screen.getByText("Normal pending headline")).not.toBeNull();
    });

    // Switch back to "all": informational item returns
    await act(async () => sel.openDropdown());
    await act(async () => sel.selectOptionByValue("all"));

    await waitFor(() => {
      expect(screen.getByText("Informational pending headline")).not.toBeNull();
    });
  });
});

// ─── T2.2: Confirm decline disabled while in flight ──────────────────────────
// The "Confirm decline" button has disabled={!!busy}, so it must be disabled
// while the decline request is unresolved and re-enabled after it settles.

describe("ActionQueuePanel — T2.2: Confirm decline disabled while in flight", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (useUserRole as Mock).mockReturnValue({
      isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
    });
  });

  it("Confirm decline is disabled while unresolved and enabled after an error settlement", async () => {
    let doReject!: (e: Error) => void;
    const pendingDecline = new Promise<{ decision: object; item: QueueItem }>((_res, rej) => {
      doReject = rej;
    });

    (fetchQueue as Mock).mockResolvedValueOnce(makeResponse([CLAIM_ITEM()]));
    (declineItem as Mock).mockReturnValueOnce(pendingDecline);

    render(<ActionQueuePanel features={["recall"]} />);

    // Open the decline form
    fireEvent.click(await screen.findByRole("button", { name: "Decline" }));

    // Before submit: Confirm decline exists and is not disabled
    const confirmBtn = await screen.findByRole("button", { name: "Confirm decline" });
    expect(confirmBtn).not.toBeDisabled();

    // Submit — request is now unresolved
    fireEvent.click(confirmBtn);

    // While unresolved: Confirm decline must be disabled
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Confirm decline" })).toBeDisabled();
    });

    // Settle with an error: Confirm decline must re-appear enabled
    const { QueueApiError } = await import("./actionQueueApi");
    await act(async () => {
      doReject(new QueueApiError(500, "server_error"));
    });

    await waitFor(() => {
      const btn = screen.queryByRole("button", { name: "Confirm decline" });
      expect(btn).not.toBeNull();
      expect(btn).not.toBeDisabled();
    });
  });
});
