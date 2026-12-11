// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED tests for spec 2026-11-02-fi-ground-book-return D4: ground-and-book dialog
// and outcome line in ActionQueuePanel.tsx.
//
// Fails on the base because:
//   - Clicking Approve on a ground_vehicle item calls decide(item,"approve") directly;
//     no "Ground and book service" modal is rendered → findByRole("dialog") rejects.
//   - After approve the booking outcome line is never rendered.
//   - approveGroundAndBook is never called (approveItem is called instead).
//
// Task 3.1 (ground-and-book UI).

import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";

// ─── Module mocks ──────────────────────────────────────────────────────────────

vi.mock("./actionQueueApi", () => ({
  fetchQueue: vi.fn(),
  approveItem: vi.fn(),
  approveGroundAndBook: vi.fn(),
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
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-A", setSelectedFleetId: vi.fn() })),
}));

vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({
    isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
  })),
}));

vi.mock("../../tco/AutoApprovalRules", () => ({
  default: () => <div data-testid="rules-stub" />,
}));

vi.mock("../../../hooks/useDealerOptions", () => ({
  useDealerOptions: () => ({ options: [], status: "ready" as const, error: undefined }),
  dealerPlaceholder: () => "Choose a service centre…",
}));

// ─── Imports ──────────────────────────────────────────────────────────────────

import { approveItem, approveGroundAndBook, fetchQueue } from "./actionQueueApi";
import type { QueueItem, QueueResponse, DecideResponse, PairedBooking, BookingOutcome } from "./actionQueueApi";
import ActionQueuePanel from "./ActionQueuePanel";

// ─── Fixtures ─────────────────────────────────────────────────────────────────

const DISC = "Stop driving now. High-voltage isolation fault: the vehicle may not be safe to drive.";
const VIN = "MRDN0000000000015";
const DEALER = "DLR-WEST-01";
const FINDING_ID = "GND-001";

function makeGroundItem(pairedBooking?: PairedBooking): QueueItem {
  return {
    findingId: FINDING_ID,
    agentId: "agent-fi-fleet-health",
    findingKind: "fleet.health.service",
    feature: "fleet-health",
    severity: "p0",
    confidence: "low",
    headline: "Stop-driving fault P0AA6: ground the vehicle",
    detail: null,
    computedAt: "2026-11-02T05:00:00Z",
    expiresAt: null,
    agentVersion: "1.0.0",
    vin: VIN,
    location: null,
    recommendedAction: {
      actionKind: "ground_vehicle",
      targetSystem: "cms",
      parameters: { vehicle_vin: VIN, fault_codes: ["P0AA6"] },
      estimatedValueUsd: null,
      estimatedValueBasis: null,
    },
    informational: false,
    autoApprovable: false,
    operatorRequiredReason: null,
    disclosureTxt: DISC,
    evidence: [],
    evidenceTotal: 0,
    queueStatus: "pending",
    statusReason: null,
    errorStatus: null,
    decision: null,
    pairedBooking: pairedBooking ?? {
      findingId: "BKG-001",
      dealerId: DEALER,
      willBook: true,
      reason: null,
    },
  };
}

function decidedGroundItem(): QueueItem {
  return {
    ...makeGroundItem(),
    queueStatus: "approved",
    decision: {
      actionId: "ACT-GND-001",
      findingId: FINDING_ID,
      actionKind: "ground_vehicle",
      targetSystem: "cms",
      status: "approved",
      decision: "approved",
      decidedByKind: "operator",
      decidedByYou: true,
      decidedByName: null,
      createdAt: "2026-11-02T10:00:00Z",
      updatedAt: "2026-11-02T10:00:00Z",
      targetRef: null,
      auditTrail: [],
    },
  };
}

function makeBookingOutcome(status: "booked" | "not_booked", reason?: string | null): BookingOutcome {
  return {
    status,
    reason: reason ?? null,
    findingId: "BKG-001",
    decision: status === "booked" ? {
      actionId: "ACT-BKG-001",
      findingId: "BKG-001",
      actionKind: "book_fleet_service",
      targetSystem: "dms",
      status: "in_progress",
      decision: "approved",
      decidedByKind: "operator",
      decidedByYou: true,
      decidedByName: null,
      createdAt: "2026-11-02T10:00:00Z",
      updatedAt: "2026-11-02T10:00:00Z",
      targetRef: null,
      auditTrail: [],
    } : null,
    item: status === "booked" ? {
      findingId: "BKG-001",
      agentId: "agent-fi-fleet-health",
      findingKind: "fleet.health.service",
      feature: "fleet-health",
      severity: "p0",
      confidence: "low",
      headline: "Stop-driving fault P0AA6: book service at DLR-WEST-01",
      detail: null,
      computedAt: "2026-11-02T05:00:00Z",
      expiresAt: null,
      agentVersion: "1.0.0",
      vin: VIN,
      location: null,
      recommendedAction: {
        actionKind: "book_fleet_service",
        targetSystem: "dms",
        parameters: { vehicle_vin: VIN, dealer_id: DEALER, urgency: "this_week", needs: [] },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
      informational: false,
      autoApprovable: false,
      operatorRequiredReason: null,
      disclosureTxt: DISC,
      evidence: [],
      evidenceTotal: 0,
      queueStatus: "approved",
      statusReason: null,
      errorStatus: null,
      decision: null,
    } : null,
  };
}

function decideResponse(booking?: BookingOutcome): DecideResponse {
  return { decision: decidedGroundItem().decision!, item: decidedGroundItem(), booking };
}

function pageWith(item: QueueItem): QueueResponse {
  return {
    queueState: "data",
    checkedAt: "2026-11-02T12:00:00Z",
    asOf: "2026-11-02T11:59:00Z",
    fleetsChecked: 1,
    items: [item],
    view: "page",
    nextCursor: null,
    itemsTotal: 1,
    groups: [],
    summary: {
      total: 1, awaitingDecision: 1, informational: 0,
      byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null,
    },
    activity: [], activityTotal: 0, agents: [], neverRan: [],
  } as unknown as QueueResponse;
}

// ─── Helpers ──────────────────────────────────────────────────────────────────

/** Wait for any "Approve" button to appear (panel loads asynchronously) then click it. */
async function clickApprove() {
  const btn = await screen.findByRole("button", { name: /^approve$/i });
  fireEvent.click(btn);
}

function confirmDialog() {
  // The confirm button inside the "Ground and book service" dialog.
  const btn = screen.queryByRole("button", { name: /ground and book service/i });
  if (!btn) throw new Error("Ground and book service confirm button not found");
  fireEvent.click(btn);
}

// ─── Setup ────────────────────────────────────────────────────────────────────

beforeEach(() => {
  vi.clearAllMocks();
  (fetchQueue as Mock).mockReset();
  (approveItem as Mock).mockReset();
  (approveGroundAndBook as Mock).mockReset();
});

afterEach(() => vi.restoreAllMocks());

// ─── Tests ────────────────────────────────────────────────────────────────────

describe("ground-and-book: dialog opens before sending the approve", () => {
  it("clicking Approve on a pending ground_vehicle item opens the 'Ground and book service' dialog", async () => {
    (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    // RED: no dialog is rendered yet → this assertion fails
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    expect(screen.getByRole("dialog").textContent).toMatch(/ground and book service/i);
  });

  it("approveGroundAndBook is NOT called when the user only opens the dialog (no confirm yet)", async () => {
    (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    expect(approveGroundAndBook).not.toHaveBeenCalled();
    expect(approveItem).not.toHaveBeenCalled();
  });

  it("cancelling the dialog makes no API call", async () => {
    (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    fireEvent.click(screen.getByRole("button", { name: /cancel/i }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(approveGroundAndBook).not.toHaveBeenCalled();
  });
});

describe("ground-and-book: dialog content", () => {
  it("dialog names the fault (item headline)", async () => {
    (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    expect(screen.getByRole("dialog").textContent).toContain("Stop-driving fault P0AA6");
  });

  it("dialog shows the dealer when willBook=true", async () => {
    (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem({
      findingId: "BKG-001", dealerId: DEALER, willBook: true, reason: null,
    })));
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    expect(screen.getByRole("dialog").textContent).toContain(DEALER);
  });

  it("dialog shows a reason sentence when willBook=false", async () => {
    (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem({
      findingId: null, dealerId: null, willBook: false, reason: "no_booking_item",
    })));
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    // The exact sentence for no_booking_item is checked in labels.ground-book.test.ts.
    expect(screen.getByRole("dialog").textContent).toContain(
      "No service booking recommendation was found for this vehicle.",
    );
  });

  it("dialog confirm button says 'Ground and book service' when willBook=true", async () => {
    (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem({
      findingId: "BKG-001", dealerId: DEALER, willBook: true, reason: null,
    })));
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    // The confirm button label must be exactly this phrase when a booking will be made.
    expect(screen.getByRole("button", { name: /^ground and book service$/i })).toBeTruthy();
  });

  it("dialog confirm button says 'Ground the vehicle' when willBook=false", async () => {
    (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem({
      findingId: null, dealerId: null, willBook: false, reason: "no_dealer",
    })));
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    // When no booking will be made, the confirm button label is "Ground the vehicle" (not
    // "Ground and book service"). The title still says "Ground and book service".
    expect(screen.getByRole("button", { name: /^ground the vehicle$/i })).toBeTruthy();
    // No "Ground and book service" confirm button (title text matches but button must not).
    expect(screen.queryByRole("button", { name: /^ground and book service$/i })).toBeNull();
  });

  it("dialog shows the disclosureTxt verbatim", async () => {
    (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    expect(screen.getByRole("dialog").textContent).toContain(DISC);
  });
});

describe("ground-and-book: confirm sends bookService=true via approveGroundAndBook", () => {
  it("confirming calls approveGroundAndBook, not approveItem", async () => {
    (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
    (approveGroundAndBook as Mock).mockResolvedValue(decideResponse(makeBookingOutcome("booked")));
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    confirmDialog();
    await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalledWith(FINDING_ID));
    expect(approveItem).not.toHaveBeenCalled();
  });
});

describe("ground-and-book: booking outcome shown after approve", () => {
  it("shows 'Booked at <dealer>' when booking.status==booked", async () => {
    (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
    (approveGroundAndBook as Mock).mockResolvedValue(decideResponse(makeBookingOutcome("booked")));
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    confirmDialog();
    await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalled());
    // RED: no booking outcome line is rendered yet
    await screen.findByText(new RegExp(`Booked at ${DEALER}`, "i"), {}, { timeout: 2000 });
  });

  it("shows 'Grounded. No booking made:' + reason sentence when booking.status==not_booked", async () => {
    (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
    (approveGroundAndBook as Mock).mockResolvedValue(
      decideResponse(makeBookingOutcome("not_booked", "no_dealer")),
    );
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    confirmDialog();
    await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalled());
    // RED: no outcome line rendered
    await screen.findByText(/Grounded\. No booking made:/i, {}, { timeout: 2000 });
    const txt = document.body.textContent ?? "";
    expect(txt).toContain("No service centre is assigned to the booking.");
  });

  it("a non-grounding item's Approve calls approveItem as today (control)", async () => {
    // A book_fleet_service item still uses the existing path.
    const bookItem: QueueItem = {
      ...makeGroundItem(),
      findingId: "BKG-001",
      recommendedAction: {
        actionKind: "book_fleet_service",
        targetSystem: "dms",
        parameters: { vehicle_vin: VIN, dealer_id: DEALER, needs: [] },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
      pairedBooking: undefined,
    };
    (fetchQueue as Mock).mockResolvedValue(pageWith(bookItem));
    (approveItem as Mock).mockResolvedValue({
      decision: { ...decidedGroundItem().decision, actionKind: "book_fleet_service" },
      item: { ...bookItem, queueStatus: "approved" },
    } as DecideResponse);
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    await waitFor(() => expect(approveItem).toHaveBeenCalled());
    expect((approveItem as Mock).mock.calls[0][0]).toBe("BKG-001");
    expect(approveGroundAndBook).not.toHaveBeenCalled();
    // No "Ground and book service" dialog.
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("a ground_vehicle item WITHOUT pairedBooking calls approveItem directly — no dialog, no flag (control)", async () => {
    // Spec D3: "bookService is accepted only when the Finding's recommended_action.action_kind
    // == 'ground_vehicle' AND agent_id == 'agent-fi-fleet-health'"; an item without pairedBooking
    // came from the old backend and must NOT open the dialog or send the flag.
    const plainGroundItem: QueueItem = {
      ...makeGroundItem(),
      pairedBooking: undefined, // ← no pairedBooking → wantsGroundAndBook returns false
    };
    (fetchQueue as Mock).mockResolvedValue(pageWith(plainGroundItem));
    (approveItem as Mock).mockResolvedValue({
      decision: decidedGroundItem().decision!,
      item: { ...plainGroundItem, queueStatus: "approved" },
    } as DecideResponse);
    render(<ActionQueuePanel features={["health"]} />);
    await clickApprove();
    // No dialog should have appeared
    expect(screen.queryByRole("dialog")).toBeNull();
    await waitFor(() => expect(approveItem).toHaveBeenCalled());
    expect((approveItem as Mock).mock.calls[0][0]).toBe(FINDING_ID);
    expect(approveGroundAndBook).not.toHaveBeenCalled();
  });
});

// ─── 3.1c: view=page fleet_health group with pairedBooking members ─────────────
//
// The panel reconstructs QueueItem stubs from server group members that now carry
// actionKind + pairedBooking. The group card must:
//   - open the group confirm dialog on Approve
//   - call approveGroundAndBook per member after confirm
//   - show each member's booking outcome once all are done
//   - control: members without pairedBooking go through approveItem

const VIN2 = "MRDN0000000000099";
const FINDING_ID_2 = "GND-002";
const BKG_ID = "BKG-001";
const BKG_ID_2 = "BKG-002";

function makePagedGroupResponse(opts: {
  memberPairedBookings?: boolean;  // if true, members carry actionKind + pairedBooking
} = {}): QueueResponse {
  const withPaired = opts.memberPairedBookings ?? true;
  const members = withPaired
    ? [
        {
          findingId: FINDING_ID,
          vin: VIN,
          headline: "Stop-driving fault P0AA6: ground the vehicle",
          actionKind: "ground_vehicle",
          pairedBooking: { findingId: BKG_ID, dealerId: DEALER, willBook: true, reason: null },
        },
        {
          findingId: FINDING_ID_2,
          vin: VIN2,
          headline: "Stop-driving fault P0AA6: ground the vehicle",
          actionKind: "ground_vehicle",
          pairedBooking: { findingId: BKG_ID_2, dealerId: DEALER, willBook: true, reason: null },
        },
      ]
    : [
        { findingId: FINDING_ID,   vin: VIN,  headline: "Fleet health fault at depot" },
        { findingId: FINDING_ID_2, vin: VIN2, headline: "Fleet health fault at depot" },
      ];

  return {
    queueState: "data",
    checkedAt: "2026-11-03T10:00:00Z",
    asOf: "2026-11-03T09:59:00Z",
    fleetsChecked: 1,
    items: [],
    view: "page",
    nextCursor: null,
    itemsTotal: 0,
    groups: [
      {
        groupType: "fleet_health",
        key: `P0AA6\0${DEALER}\0${withPaired ? "ground_vehicle" : "book_fleet_service"}`,
        count: 2,
        memberIds: [FINDING_ID, FINDING_ID_2],
        members,
        disclosureTxt: [DISC],
      },
    ],
    summary: {
      total: 0, awaitingDecision: 0, informational: 0,
      byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null,
    },
    activity: [], activityTotal: 0, agents: [], neverRan: [],
  } as unknown as QueueResponse;
}

function makeGroupDecideResponse(findingId: string, bkgId: string): DecideResponse {
  const base = decidedGroundItem();
  return {
    decision: { ...base.decision!, findingId },
    item: { ...base, findingId, vin: findingId === FINDING_ID ? VIN : VIN2, queueStatus: "approved" as const },
    booking: makeBookingOutcome("booked"),
  };
}

describe("3.1c — view=page fleet_health group with pairedBooking members: end-to-end", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
    (approveItem as Mock).mockReset();
    (approveGroundAndBook as Mock).mockReset();
  });

  it("control: group members without pairedBooking call approveItem, not approveGroundAndBook", async () => {
    (fetchQueue as Mock).mockResolvedValue(makePagedGroupResponse({ memberPairedBookings: false }));
    (approveItem as Mock).mockResolvedValue(makeGroupDecideResponse(FINDING_ID, BKG_ID));
    (approveItem as Mock).mockResolvedValue(makeGroupDecideResponse(FINDING_ID_2, BKG_ID_2));
    render(<ActionQueuePanel features={["health"]} />);
    // The group card renders (find the Approve button).
    const btn = await screen.findByTestId("fh-group-approve-btn", {}, { timeout: 3000 });
    fireEvent.click(btn);
    // No confirmation dialog: plain approve proceeds without ground-and-book dialog.
    expect(screen.queryByRole("dialog")).toBeNull();
    await waitFor(() => expect(approveItem).toHaveBeenCalled());
    expect(approveGroundAndBook).not.toHaveBeenCalled();
  });

  it("clicking Approve on a server group with pairedBooking members opens the group confirm dialog", async () => {
    (fetchQueue as Mock).mockResolvedValue(makePagedGroupResponse());
    render(<ActionQueuePanel features={["health"]} />);
    const btn = await screen.findByTestId("fh-group-approve-btn", {}, { timeout: 3000 });
    fireEvent.click(btn);
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    expect(screen.getByRole("dialog").textContent).toMatch(/ground and book service/i);
  });

  it("confirming calls approveGroundAndBook once per member (never approveItem)", async () => {
    (fetchQueue as Mock).mockResolvedValue(makePagedGroupResponse());
    (approveGroundAndBook as Mock)
      .mockResolvedValueOnce(makeGroupDecideResponse(FINDING_ID, BKG_ID))
      .mockResolvedValueOnce(makeGroupDecideResponse(FINDING_ID_2, BKG_ID_2));
    render(<ActionQueuePanel features={["health"]} />);
    const btn = await screen.findByTestId("fh-group-approve-btn", {}, { timeout: 3000 });
    fireEvent.click(btn);
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    // Click confirm
    const confirmBtn = screen.getByTestId("fh-group-confirm-btn");
    fireEvent.click(confirmBtn);
    await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalledTimes(2));
    expect(approveItem).not.toHaveBeenCalled();
    // Each member's ID was passed.
    const calledIds = (approveGroundAndBook as Mock).mock.calls.map((c) => c[0] as string);
    expect(calledIds).toContain(FINDING_ID);
    expect(calledIds).toContain(FINDING_ID_2);
  });

  it("after confirming, each member's booking outcome is shown", async () => {
    (fetchQueue as Mock).mockResolvedValue(makePagedGroupResponse());
    (approveGroundAndBook as Mock)
      .mockResolvedValueOnce(makeGroupDecideResponse(FINDING_ID, BKG_ID))
      .mockResolvedValueOnce(makeGroupDecideResponse(FINDING_ID_2, BKG_ID_2));
    render(<ActionQueuePanel features={["health"]} />);
    const btn = await screen.findByTestId("fh-group-approve-btn", {}, { timeout: 3000 });
    fireEvent.click(btn);
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    fireEvent.click(screen.getByTestId("fh-group-confirm-btn"));
    await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalledTimes(2));
    // Both members' booking outcomes must appear (status=booked → "Booked at <dealer>").
    await screen.findByTestId(`fh-member-booking-${FINDING_ID}`, {}, { timeout: 2000 });
    await screen.findByTestId(`fh-member-booking-${FINDING_ID_2}`, {}, { timeout: 2000 });
    const body = document.body.textContent ?? "";
    expect(body).toContain(`Booked at ${DEALER}`);
  });

  it("card remains visible while members still have outcomes", async () => {
    (fetchQueue as Mock).mockResolvedValue(makePagedGroupResponse());
    (approveGroundAndBook as Mock)
      .mockResolvedValueOnce(makeGroupDecideResponse(FINDING_ID, BKG_ID))
      .mockResolvedValueOnce(makeGroupDecideResponse(FINDING_ID_2, BKG_ID_2));
    render(<ActionQueuePanel features={["health"]} />);
    const btn = await screen.findByTestId("fh-group-approve-btn", {}, { timeout: 3000 });
    fireEvent.click(btn);
    await screen.findByRole("dialog", {}, { timeout: 2000 });
    fireEvent.click(screen.getByTestId("fh-group-confirm-btn"));
    await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalledTimes(2));
    // The card should still be in the DOM (members have outcomes).
    const card = await screen.findByTestId("fh-group-card", {}, { timeout: 2000 });
    expect(card).toBeTruthy();
  });
});
