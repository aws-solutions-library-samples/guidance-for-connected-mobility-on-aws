// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED/catch tests for spec 2026-11-02-fi-ground-book-return Fix Group 6-1 F3:
// FleetHealthGroupCard fixes from review cycle 1 frontend warnings W3, W4.
//
// RED on current code (fail for stated reason, not import error):
//   W3: fault headline is not shown in the card body or dialog for a grounding group
//       → queryByTestId("fh-group-fault-headline") is null → not.toBeNull fails
//   W4a: N in headline uses items.length (all), not pendingItems.length (pending)
//       → headline says "3 cars" when only 2 are pending → toContain("2 cars") fails
//   W4c: Approve/Decline buttons still shown after all members are done
//       → buttons present → toBeNull fails
//   W4d: no post-run summary shown after all members done
//       → queryByTestId("fh-group-post-run-booked") is null → not.toBeNull fails
//
// GREEN on current code (fail only on mutant MB):
//   MB: DecidedStatus (the "Approved"/"Refused" word) must stay visible next to a
//       member's booking outcome.
//       (FleetHealthGroupCard.tsx DecidedStatus render mutated to suppress when bk is truthy)

import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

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

import type { QueueItem, PairedBooking, BookingOutcome } from "./actionQueueApi";
import { FleetHealthGroupCard } from "./FleetHealthGroupCard";

// ─── Fixtures ─────────────────────────────────────────────────────────────────

const VIN_A = "MRDN00000000F3001";
const VIN_B = "MRDN00000000F3002";
const VIN_C = "MRDN00000000F3003";
const DEALER = "DLR-WEST-01";
const FAULT_HEADLINE = "Stop-driving fault P0AA6: ground the vehicle";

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
    headline: FAULT_HEADLINE,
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
    disclosureTxt: null,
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

/** G1 will book, G2 will book, G3 won't. */
function threeItems() {
  return [
    makeGroundItem("G1", VIN_A, willBook("BKG-001")),
    makeGroundItem("G2", VIN_B, willBook("BKG-002")),
    makeGroundItem("G3", VIN_C, wontBook("no_dealer")),
  ];
}

function bookedOutcome(findingId: string): BookingOutcome {
  return { status: "booked", reason: null, findingId, decision: null, item: null };
}
function notBookedOutcome(reason: string): BookingOutcome {
  return { status: "not_booked", reason, findingId: null, decision: null, item: null };
}

/** All three members done; G1 and G2 booked, G3 not booked (no_dealer). */
function allDoneDecisions() {
  return new Map([
    ["G1", { status: "done" as const, queueStatus: "approved" as const }],
    ["G2", { status: "done" as const, queueStatus: "approved" as const }],
    ["G3", { status: "done" as const, queueStatus: "approved" as const }],
  ]);
}

function allDoneBookings() {
  return new Map([
    ["G1", bookedOutcome("BKG-001")],
    ["G2", bookedOutcome("BKG-002")],
    ["G3", notBookedOutcome("no_dealer")],
  ]);
}

// ─── W3: fault headline shown in card body and dialog ─────────────────────────

describe("F3 W3: fault headline shown in the grounding group card and dialog", () => {
  it("RED: fault headline appears in the card body (below the count sentence)", () => {
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={new Map()}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    // Count sentence is shown (existing behaviour)
    expect(screen.getByTestId("fh-group-card").textContent).toContain(
      "Ground 3 cars and book service for 2 of them",
    );
    // F3 fix: fault headline must also appear
    // RED on current code: no element with this testid → not.toBeNull fails
    expect(screen.queryByTestId("fh-group-fault-headline")).not.toBeNull();
    expect(screen.getByTestId("fh-group-fault-headline").textContent).toContain(
      "Stop-driving fault P0AA6",
    );
  });

  it("RED: fault headline appears in the group confirmation dialog", () => {
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    screen.getByRole("dialog"); // confirm dialog opened
    // F3 fix: fault headline must appear in the dialog
    // RED on current code: no "Stop-driving fault P0AA6" in dialog → toContain fails
    expect(screen.getByRole("dialog").textContent).toContain("Stop-driving fault P0AA6");
  });

  it("control: a non-grounding group (no pairedBooking) still shows the regular headline, no fault testid", () => {
    const plainItems = [
      makeGroundItem("P1", VIN_A, undefined),
      makeGroundItem("P2", VIN_B, undefined),
    ];
    render(
      <FleetHealthGroupCard
        items={plainItems}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={new Map()}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    // Non-grounding group: shows item[0].headline as the main header
    expect(screen.getByTestId("fh-group-headline").textContent).toContain(FAULT_HEADLINE);
    // No separate fault headline element (only shown for grounding groups)
    expect(screen.queryByTestId("fh-group-fault-headline")).toBeNull();
  });
});

// ─── W4a: N, K counts over pending members ────────────────────────────────────

describe("F3 W4a: headline N and K are over pending members (not total)", () => {
  it("RED: after G1 is done, headline says '2 cars' and 'for 1 of them' (G2 will book)", () => {
    const items = threeItems(); // G1 will book, G2 will book, G3 won't
    const groupDecisions = new Map([
      ["G1", { status: "done" as const, queueStatus: "approved" as const }],
    ]);
    render(
      <FleetHealthGroupCard
        items={items}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={groupDecisions}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    const headline = screen.getByTestId("fh-group-headline");
    // Current code: "Ground 3 cars and book service for 2 of them" (uses items.length)
    // After fix: "Ground 2 cars and book service for 1 of them" (uses pendingItems)
    // RED: headline still says "3 cars" → toContain("2 cars") fails
    expect(headline.textContent).toContain("Ground 2 cars and book service for 1 of them");
    // Should NOT say "3 cars" anymore
    expect(headline.textContent).not.toContain("Ground 3 cars");
  });

  it("control: with no members done, N=3 and K=2 (total == pending)", () => {
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={new Map()}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    const headline = screen.getByTestId("fh-group-headline");
    expect(headline.textContent).toContain("Ground 3 cars and book service for 2 of them");
  });
});

// ─── W4c: Approve and Decline hidden when all members are done ────────────────

describe("F3 W4c: Approve and Decline hidden when all members are done in paged mode", () => {
  it("RED: Approve button absent when all members are done (paged mode)", () => {
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={allDoneDecisions()}
        bookingOutcomes={allDoneBookings()}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    // Card stays visible (members have booking outcomes).
    expect(screen.getByTestId("fh-group-card")).toBeTruthy();
    // RED: Approve still present on current code → toBeNull fails
    expect(screen.queryByTestId("fh-group-approve-btn")).toBeNull();
  });

  it("RED: Decline button absent when all members are done (paged mode)", () => {
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={allDoneDecisions()}
        bookingOutcomes={allDoneBookings()}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    // RED: Decline still present on current code → toBeNull fails
    expect(screen.queryByTestId("fh-group-decline-btn")).toBeNull();
  });

  it("control: Approve shown while some members are still pending", () => {
    // G1 done, G2 and G3 still pending → Approve still shown
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={new Map([
          ["G1", { status: "done" as const, queueStatus: "approved" as const }],
        ])}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("fh-group-approve-btn")).not.toBeNull();
  });
});

// ─── W4d: post-run summary after all members done ─────────────────────────────

describe("F3 W4d: post-run 'Booked service for b of G' summary in paged mode", () => {
  it("RED: summary 'Booked service for 2 of 3' appears after all done", () => {
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={allDoneDecisions()}
        bookingOutcomes={allDoneBookings()}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    // RED: no post-run summary on current code → not.toBeNull fails
    expect(screen.queryByTestId("fh-group-post-run-booked")).not.toBeNull();
    expect(screen.getByTestId("fh-group-post-run-booked").textContent).toBe(
      "Booked service for 2 of 3",
    );
  });

  it("RED: not-booked reason count appears in post-run summary", () => {
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={allDoneDecisions()}
        bookingOutcomes={allDoneBookings()}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    // G3 has not_booked reason "no_dealer"
    // RED: no reason summary on current code → not.toBeNull fails
    expect(screen.queryByTestId("fh-group-post-run-reason-no_dealer")).not.toBeNull();
    expect(screen.getByTestId("fh-group-post-run-reason-no_dealer").textContent).toContain(
      "1 car not booked:",
    );
    expect(screen.getByTestId("fh-group-post-run-reason-no_dealer").textContent).toContain(
      "No service centre is assigned to the booking.",
    );
  });

  it("control: no post-run summary while members are still pending", () => {
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={new Map()}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("fh-group-post-run-booked")).toBeNull();
  });
});

// ─── MB catch: DecidedStatus visible next to booking outcome ──────────────────

describe("F3 MB: DecidedStatus visible alongside a member's booking outcome (paged mode)", () => {
  it("GREEN (MB catch): 'Approved' word stays visible next to 'Booked at'", () => {
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={new Map([
          ["G1", { status: "done" as const, queueStatus: "approved" as const }],
        ])}
        bookingOutcomes={new Map([
          ["G1", bookedOutcome("BKG-001")],
        ])}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    // G1's row: must show BOTH the DecidedStatus ("Approved") and the booking outcome.
    // MB mutant: hides DecidedStatus when bk is truthy → "Approved" absent → test fails.
    const g1Row = screen.getByTestId("fh-group-vin-G1");
    expect(g1Row.textContent).toContain("Approved");   // DecidedStatus
    expect(g1Row.textContent).toContain("Booked at");  // booking outcome
  });

  it("GREEN (MB catch): 'Approved' word stays visible next to 'No booking made:'", () => {
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={new Map([
          ["G3", { status: "done" as const, queueStatus: "approved" as const }],
        ])}
        bookingOutcomes={new Map([
          ["G3", notBookedOutcome("no_dealer")],
        ])}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    const g3Row = screen.getByTestId("fh-group-vin-G3");
    expect(g3Row.textContent).toContain("Approved");         // DecidedStatus
    expect(g3Row.textContent).toContain("No booking made:"); // booking outcome
  });

  it("control: without a booking outcome, only DecidedStatus appears (no booking line)", () => {
    render(
      <FleetHealthGroupCard
        items={threeItems()}
        canWrite
        onUpdated={vi.fn()}
        groupDecisions={new Map([
          ["G1", { status: "done" as const, queueStatus: "approved" as const }],
        ])}
        onMemberRunning={vi.fn()}
        onMemberDone={vi.fn()}
        onMemberError={vi.fn()}
      />,
    );
    const g1Row = screen.getByTestId("fh-group-vin-G1");
    expect(g1Row.textContent).toContain("Approved");       // DecidedStatus present
    expect(g1Row.textContent).not.toContain("Booked at");  // no booking line
  });
});
