// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for spec 2026-11-02-fi-ground-book-return D4: ground-and-book group card
// changes in FleetHealthGroupCard.tsx.
//
// Task 3.1b (ground-and-book UI fix).

import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";

vi.mock("./actionQueueApi", () => ({
  approveItem: vi.fn(),
  approveGroundAndBook: vi.fn(),
  declineItem: vi.fn(),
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

import { approveItem, approveGroundAndBook } from "./actionQueueApi";
import type { QueueItem, PairedBooking, BookingOutcome } from "./actionQueueApi";
import { FleetHealthGroupCard } from "./FleetHealthGroupCard";

// ─── Fixtures ─────────────────────────────────────────────────────────────────

const VIN_A = "MRDN0000000000015";
const VIN_B = "MRDN0000000000016";
const VIN_C = "MRDN0000000000017";
const DEALER = "DLR-WEST-01";
const DISC = "Stop driving now. High-voltage isolation fault.";

function makeGroundItem(
  findingId: string,
  vin: string,
  pairedBooking: PairedBooking | undefined,
): QueueItem {
  return {
    findingId,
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
    vin,
    location: null,
    recommendedAction: {
      actionKind: "ground_vehicle",
      targetSystem: "cms",
      parameters: { vehicle_vin: vin, fault_codes: ["P0AA6"] },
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
    pairedBooking,
  };
}

function willBook(findingId: string): PairedBooking {
  return { findingId, dealerId: DEALER, willBook: true, reason: null };
}
function wontBook(reason: string): PairedBooking {
  return { findingId: null, dealerId: null, willBook: false, reason };
}

/** Three-item group: two will be booked, one won't. */
function threeItems(): QueueItem[] {
  return [
    makeGroundItem("G1", VIN_A, willBook("BKG-001")),
    makeGroundItem("G2", VIN_B, willBook("BKG-002")),
    makeGroundItem("G3", VIN_C, wontBook("no_dealer")),
  ];
}

/** Two-item group: ground_vehicle items WITHOUT pairedBooking (no new backend yet). */
function twoPlainGroundItems(): QueueItem[] {
  return [
    makeGroundItem("G1", VIN_A, undefined),
    makeGroundItem("G2", VIN_B, undefined),
  ];
}

function successResponse(id: string): { decision: Record<string, unknown>; item: QueueItem; booking?: BookingOutcome } {
  const item = makeGroundItem(id, VIN_A, willBook(`BKG-${id}`));
  return {
    decision: { actionId: `ACT-${id}`, findingId: id, status: "approved", decision: "approved" },
    item: { ...item, queueStatus: "approved" },
    booking: { status: "booked", reason: null, findingId: `BKG-${id}`, decision: null, item: null },
  };
}

function approveItemResponse(id: string, vin: string): { decision: Record<string, unknown>; item: QueueItem } {
  return {
    decision: { actionId: `ACT-${id}`, findingId: id, status: "approved", decision: "approved" },
    item: { ...makeGroundItem(id, vin, undefined), queueStatus: "approved" },
  };
}

/** Click the confirm button in the group confirmation dialog. */
function confirmGroupDialog() {
  const btn = screen.getByTestId("fh-group-confirm-btn");
  fireEvent.click(btn);
}

// ─── Setup ────────────────────────────────────────────────────────────────────

beforeEach(() => {
  vi.clearAllMocks();
  (approveItem as Mock).mockReset();
  (approveGroundAndBook as Mock).mockReset();
});

afterEach(() => vi.restoreAllMocks());

// ─── Tests ────────────────────────────────────────────────────────────────────

describe("grounding group card header text", () => {
  it("shows 'Ground N cars and book service for K of them' (N=3, K=2)", () => {
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
      />,
    );
    const card = screen.getByTestId("fh-group-card");
    expect(card.textContent).toMatch(/Ground 3 cars and book service for 2 of them/);
  });

  it("shows 'Ground N cars and book service for N of them' when all will be booked", () => {
    const items = [
      makeGroundItem("G1", VIN_A, willBook("BKG-001")),
      makeGroundItem("G2", VIN_B, willBook("BKG-002")),
    ];
    render(<FleetHealthGroupCard items={items} canWrite onUpdated={vi.fn()} />);
    const card = screen.getByTestId("fh-group-card");
    expect(card.textContent).toMatch(/Ground 2 cars and book service for 2 of them/);
  });

  it("shows 'Ground N cars and book service for 0 of them' when none will be booked", () => {
    const items = [
      makeGroundItem("G1", VIN_A, wontBook("no_booking_item")),
      makeGroundItem("G2", VIN_B, wontBook("no_booking_item")),
    ];
    render(<FleetHealthGroupCard items={items} canWrite onUpdated={vi.fn()} />);
    const card = screen.getByTestId("fh-group-card");
    expect(card.textContent).toMatch(/Ground 2 cars and book service for 0 of them/);
  });

  it("ground_vehicle items WITHOUT pairedBooking show the regular headline — not the grounding summary (control)", () => {
    // When no item has pairedBooking, wantsGroundAndBook is false for all → isGroundingGroup=false
    // → regular headline shown, no dialog opened.
    render(<FleetHealthGroupCard items={twoPlainGroundItems()} canWrite onUpdated={vi.fn()} />);
    const card = screen.getByTestId("fh-group-card");
    expect(card.textContent).not.toMatch(/Ground \d+ cars and book service/);
    expect(card.textContent).toContain("Stop-driving fault P0AA6: ground the vehicle");
  });

  it("a non-grounding group (no pairedBooking, book_fleet_service) still shows the regular headline (control)", () => {
    const bookItems: QueueItem[] = [VIN_A, VIN_B].map((vin) => ({
      findingId: `B-${vin}`,
      agentId: "agent-fi-fleet-health",
      findingKind: "fleet.health.service",
      feature: "fleet-health" as const,
      severity: "p0",
      confidence: "low",
      headline: "Stop-driving fault P0A0D: book service at dealer-portland",
      detail: null,
      computedAt: "2026-11-02T05:00:00Z",
      expiresAt: null,
      agentVersion: "1.0.0",
      vin,
      location: null,
      recommendedAction: {
        actionKind: "book_fleet_service",
        targetSystem: "dms",
        parameters: { fault_code: "P0A0D", dealer_id: "dealer-portland" },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
      informational: false,
      autoApprovable: false,
      operatorRequiredReason: null,
      disclosureTxt: null,
      evidence: [],
      evidenceTotal: 0,
      queueStatus: "pending" as const,
      statusReason: null,
      errorStatus: null,
      decision: null,
      // pairedBooking absent: not a grounding group
    }));
    render(<FleetHealthGroupCard items={bookItems} canWrite onUpdated={vi.fn()} />);
    const card = screen.getByTestId("fh-group-card");
    expect(card.textContent).not.toMatch(/Ground \d+ cars/);
    expect(card.textContent).toContain("Stop-driving fault P0A0D: book service at dealer-portland");
  });
});

describe("grounding group card: confirmation dialog before approve", () => {
  it("clicking Approve opens the 'Ground and book service' confirmation dialog", () => {
    render(<FleetHealthGroupCard items={threeItems()} canWrite onUpdated={vi.fn()} />);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(screen.getByRole("dialog").textContent).toMatch(/Ground and book service/i);
  });

  it("dialog shows the summary line with N and K", () => {
    render(<FleetHealthGroupCard items={threeItems()} canWrite onUpdated={vi.fn()} />);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    const summary = screen.getByTestId("fh-group-dialog-summary");
    expect(summary.textContent).toBe("Ground 3 cars and book service for 2 of them");
  });

  it("dialog shows not-booked reasons counted (one line per reason, count + sentence)", () => {
    // G3 has reason=no_dealer
    render(<FleetHealthGroupCard items={threeItems()} canWrite onUpdated={vi.fn()} />);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    const reasonLine = screen.getByTestId("fh-group-dialog-reason-no_dealer");
    expect(reasonLine.textContent).toBe("1 car: No service centre is assigned to the booking.");
  });

  it("dialog shows each distinct disclosure text verbatim", () => {
    render(<FleetHealthGroupCard items={threeItems()} canWrite onUpdated={vi.fn()} />);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    expect(screen.getByRole("dialog").textContent).toContain(DISC);
  });

  // Fix Group 6-3 (review cycle 3 Suggestion): the confirm button names what it does. One car is
  // the paged retry (a view=full card needs two members), so that case renders in paged mode.
  it.each([
    ["any member will be booked", () => threeItems(), false, "Ground and book service"],
    ["several cars, none booked", () => [makeGroundItem("G1", VIN_A, wontBook("no_dealer")),
      makeGroundItem("G2", VIN_B, wontBook("no_dealer"))], false, "Ground vehicles"],
    ["one car, not booked (paged)", () => [makeGroundItem("G3", VIN_C, wontBook("no_dealer"))], true, "Ground the vehicle"],
  ])("confirm button when %s", (_case, build, paged, label) => {
    const pagedProps = paged
      ? { groupDecisions: new Map(), bookingOutcomes: new Map(), onMemberRunning: vi.fn(), onMemberDone: vi.fn(), onMemberError: vi.fn() }
      : {};
    render(<FleetHealthGroupCard items={build()} canWrite onUpdated={vi.fn()} {...pagedProps} />);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    expect(screen.getByTestId("fh-group-confirm-btn").textContent).toBe(label);
  });

  it("cancelling the dialog makes no API call", async () => {
    render(<FleetHealthGroupCard items={threeItems()} canWrite onUpdated={vi.fn()} />);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    screen.getByRole("dialog"); // ensure dialog opened
    // click Cancel (link button inside dialog)
    const cancelBtn = screen.getByRole("button", { name: /cancel/i });
    fireEvent.click(cancelBtn);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(approveGroundAndBook).not.toHaveBeenCalled();
    expect(approveItem).not.toHaveBeenCalled();
  });
});

describe("grounding group card approve: calls approveGroundAndBook after confirm", () => {
  it("clicking Approve then confirming calls approveGroundAndBook for each member, not approveItem", async () => {
    (approveGroundAndBook as Mock).mockImplementation(async (id: string) =>
      successResponse(id),
    );
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    screen.getByRole("dialog"); // wait for dialog
    confirmGroupDialog();
    await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalledTimes(3));
    expect(approveItem).not.toHaveBeenCalled();
  });

  it("a non-grounding group approve (no pairedBooking) goes straight to approveItem with no dialog (control)", async () => {
    const bookItems: QueueItem[] = [VIN_A, VIN_B].map((vin) => ({
      findingId: `B-${vin}`,
      agentId: null,
      findingKind: null,
      feature: "fleet-health" as const,
      severity: null,
      confidence: null,
      headline: "book service",
      detail: null,
      computedAt: null,
      expiresAt: null,
      agentVersion: null,
      vin,
      location: null,
      recommendedAction: {
        actionKind: "book_fleet_service",
        targetSystem: "dms",
        parameters: {},
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
      informational: false,
      autoApprovable: false,
      operatorRequiredReason: null,
      disclosureTxt: null,
      evidence: [],
      evidenceTotal: 0,
      queueStatus: "pending" as const,
      statusReason: null,
      errorStatus: null,
      decision: null,
    }));
    (approveItem as Mock).mockImplementation(async (id: string) => ({
      decision: {}, item: { ...bookItems[0], findingId: id, queueStatus: "approved" },
    }));
    render(<FleetHealthGroupCard items={bookItems} canWrite onUpdated={vi.fn()} />);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    // No dialog for non-grounding
    expect(screen.queryByRole("dialog")).toBeNull();
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    expect(approveGroundAndBook).not.toHaveBeenCalled();
  });

  it("ground_vehicle group WITHOUT pairedBooking: approveItem called directly, no dialog (control)", async () => {
    // wantsGroundAndBook returns false → no dialog → plain approveItem path
    (approveItem as Mock).mockImplementation(async (id: string) =>
      approveItemResponse(id, id === "G1" ? VIN_A : VIN_B),
    );
    render(<FleetHealthGroupCard items={twoPlainGroundItems()} canWrite onUpdated={vi.fn()} />);
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    // No dialog
    expect(screen.queryByRole("dialog")).toBeNull();
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    expect(approveGroundAndBook).not.toHaveBeenCalled();
  });
});

describe("grounding group card: per-member booking outcome after approve", () => {
  it("after confirm, each approved member shows 'Booked at <dealer>' when booking.status==booked", async () => {
    (approveGroundAndBook as Mock).mockImplementation(async (id: string) =>
      successResponse(id),
    );
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    confirmGroupDialog();
    await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalledTimes(3));
    // G1 and G2 have willBook=true → successResponse returns booking.status=booked
    // The dealer comes from item.pairedBooking.dealerId (since booking.item is null in successResponse)
    const outcome1 = screen.getByTestId("fh-member-booking-G1");
    expect(outcome1.textContent).toMatch(/Booked at/i);
    const outcome2 = screen.getByTestId("fh-member-booking-G2");
    expect(outcome2.textContent).toMatch(/Booked at/i);
  });

  it("after confirm, a member with booking.status==not_booked shows 'No booking made: <sentence>'", async () => {
    (approveGroundAndBook as Mock).mockImplementation(async (id: string) => {
      const item = threeItems().find((i) => i.findingId === id)!;
      const booking: BookingOutcome = item.pairedBooking?.willBook
        ? { status: "booked", reason: null, findingId: `BKG-${id}`, decision: null, item: null }
        : { status: "not_booked", reason: "no_dealer", findingId: null, decision: null, item: null };
      return {
        decision: { actionId: `ACT-${id}` },
        item: { ...item, queueStatus: "approved" },
        booking,
      };
    });
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    confirmGroupDialog();
    await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalledTimes(3));
    const outcome3 = screen.getByTestId("fh-member-booking-G3");
    expect(outcome3.textContent).toMatch(/No booking made/i);
    expect(outcome3.textContent).toContain("No service centre is assigned to the booking.");
  });
});

describe("grounding group card with paged-mode groupDecisions", () => {
  it("header shows 'Ground N cars and book service for K of them' in paged mode", () => {
    const items = threeItems();
    render(
      <FleetHealthGroupCard
        items={items}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={new Map()}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    expect(screen.getByTestId("fh-group-card").textContent).toMatch(
      /Ground 3 cars and book service for 2 of them/,
    );
  });

  it("paged mode: Approve opens a dialog; confirming calls approveGroundAndBook per member", async () => {
    (approveGroundAndBook as Mock).mockImplementation(async (id: string) =>
      successResponse(id),
    );
    const onMemberRunning = vi.fn();
    const onMemberDone = vi.fn();
    const onMemberError = vi.fn();
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={new Map()}
        onMemberRunning={onMemberRunning}
        onMemberDone={onMemberDone}
        onMemberError={onMemberError}
      />,
    );
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    screen.getByRole("dialog"); // ensure dialog rendered
    confirmGroupDialog();
    await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalledTimes(3));
    expect(approveItem).not.toHaveBeenCalled();
  });

  it("paged mode: ground_vehicle items WITHOUT pairedBooking call approveItem, no dialog (control)", async () => {
    (approveItem as Mock).mockImplementation(async (id: string) =>
      approveItemResponse(id, id === "G1" ? VIN_A : VIN_B),
    );
    render(
      <FleetHealthGroupCard
        items={twoPlainGroundItems()}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={new Map()}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    expect(screen.queryByRole("dialog")).toBeNull();
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    expect(approveGroundAndBook).not.toHaveBeenCalled();
  });
});

// ─── S2: grounds dialog derives from groupActionKind (group key), not pending members ───
// When paged stubs have null recommendedAction (no pairedBooking), the group key is the
// authoritative source of the actionKind. Without groupActionKind prop the dialog says
// "This books service" instead of "This grounds".
// Spec 2026-11-02-fi-ground-book-return review-g10-frontend-cycle1 Suggestion 2.
describe("FleetHealthGroupCard paged: grounds dialog uses groupActionKind (S2)", () => {
  function makeStubItem(id: string): QueueItem {
    return {
      findingId: id, agentId: null, findingKind: "fleet.health" as const,
      feature: "fleet-health" as const, severity: null, confidence: null,
      headline: `Ground ${id}`, detail: null, computedAt: null, expiresAt: null,
      agentVersion: null, vin: `VIN${id}`, location: null,
      // null recommendedAction — simulates a paged stub with no pairedBooking
      recommendedAction: null,
      informational: false, autoApprovable: false, operatorRequiredReason: null,
      disclosureTxt: null, evidence: [], evidenceTotal: 0,
      queueStatus: "pending" as const, statusReason: null, errorStatus: null, decision: null,
    };
  }

  it("11 stubs with null recommendedAction + groupActionKind=ground_vehicle → 'This grounds 11 cars' (S2)", () => {
    // Fails on current code: pendingItems.some(i => actionKind === 'ground_vehicle') = false
    // → dialog says "This books service for 11 cars".
    const items = Array.from({ length: 11 }, (_, i) => makeStubItem(`s${i}`));
    const noop = vi.fn();
    render(
      <FleetHealthGroupCard
        items={items}
        canWrite
        onUpdated={noop}
        groupDecisions={new Map()}
        bookingOutcomes={new Map()}
        onMemberRunning={noop}
        onMemberDone={noop}
        onMemberError={noop}
        groupActionKind="ground_vehicle"
      />,
    );
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByTestId("fh-group-count-sentence").textContent)
      .toBe("This grounds 11 cars, one approval each.");
  });
});
