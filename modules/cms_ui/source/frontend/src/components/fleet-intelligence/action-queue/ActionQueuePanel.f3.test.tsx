// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED/catch tests for spec 2026-11-02-fi-ground-book-return Fix Group 6-1 F3:
// ActionQueuePanel fixes from review cycle 1 frontend warnings W1, W5.
//
// RED on current code (fail for stated reason, not import error):
//   W1: panel says "Grounded." even when grounding was refused/not-approved
//       → outcome.textContent contains "Grounded." → `not.toContain` fails
//   W5: "Approve with changes" shown for a paired ground_vehicle item
//       → button IS present → `queryByRole` returns a node → `toBeNull` fails
//   server stub kind: member with pairedBooking but no actionKind uses
//       approveGroundAndBook (via "ground_vehicle" default) → dialog opens → `toBeNull` fails
//
// GREEN on current code (fail only on mutant MA):
//   MA: panel's decided line must remain visible next to the booking line
//       (ActionQueuePanel.tsx line with `decided ?? "Closed"` is mutated to
//        suppress it when bookingLine is truthy)

import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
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

// ─── Fixtures (re-used from ActionQueuePanel.ground-book.test.tsx with minimal overlap) ─────────

const DISC = "Stop driving now. High-voltage isolation fault: the vehicle may not be safe to drive.";
const VIN = "MRDN0000000000015";
const DEALER = "DLR-WEST-01";
const FINDING_ID = "GND-F3-001";

function makeGroundItem(pairedBooking?: PairedBooking | null): QueueItem {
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
    pairedBooking: pairedBooking === null ? undefined : (pairedBooking ?? {
      findingId: "BKG-F3-001",
      dealerId: DEALER,
      willBook: true,
      reason: null,
    }),
  };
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

function makeBookingOutcome(
  status: "booked" | "not_booked",
  reason?: string | null,
): BookingOutcome {
  return {
    status,
    reason: reason ?? null,
    findingId: status === "booked" ? "BKG-F3-001" : null,
    decision: null,
    item: status === "booked" ? {
      findingId: "BKG-F3-001",
      agentId: "agent-fi-fleet-health",
      findingKind: "fleet.health.service",
      feature: "fleet-health",
      severity: "p0",
      confidence: "low",
      headline: "Stop-driving fault P0AA6: book service at " + DEALER,
      detail: null,
      computedAt: "2026-11-02T05:00:00Z",
      expiresAt: null,
      agentVersion: "1.0.0",
      vin: VIN,
      location: null,
      recommendedAction: {
        actionKind: "book_fleet_service",
        targetSystem: "dms",
        parameters: { dealer_id: DEALER },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
      informational: false,
      autoApprovable: false,
      operatorRequiredReason: null,
      disclosureTxt: null,
      evidence: [],
      evidenceTotal: 0,
      queueStatus: "approved",
      statusReason: null,
      errorStatus: null,
      decision: null,
    } : null,
  };
}

function approvedDecision() {
  return {
    actionId: "ACT-F3-001",
    findingId: FINDING_ID,
    actionKind: "ground_vehicle" as const,
    targetSystem: "cms" as const,
    status: "approved" as const,
    decision: "approved" as const,
    decidedByKind: "operator" as const,
    decidedByYou: true,
    decidedByName: null,
    createdAt: "2026-11-02T10:00:00Z",
    updatedAt: "2026-11-02T10:00:00Z",
    targetRef: null,
    auditTrail: [],
  };
}

async function clickApprove() {
  const btn = await screen.findByRole("button", { name: /^approve$/i });
  fireEvent.click(btn);
}

function confirmGroundAndBookDialog() {
  const btn = screen.getByRole("button", { name: /ground and book service/i });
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

// ─── W1: outcome must not say "Grounded." when grounding was not approved ─────

describe("F3 W1: panel does not say 'Grounded.' when grounding was not approved", () => {
  it(
    "RED: refused grounding + not_booked booking → outcome says 'No booking made:' not 'Grounded.'",
    async () => {
      // Queue starts pending, so Approve button shows.
      (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
      // Approve call returns a refused item with grounding_not_made booking.
      (approveGroundAndBook as Mock).mockResolvedValue({
        decision: {
          actionId: "ACT-F3-001",
          findingId: FINDING_ID,
          actionKind: "ground_vehicle",
          targetSystem: "cms",
          status: "refused",
          decision: null,
          decidedByKind: null,
          decidedByYou: false,
          decidedByName: null,
          createdAt: "2026-11-02T10:00:00Z",
          updatedAt: "2026-11-02T10:00:00Z",
          targetRef: null,
          auditTrail: [],
        },
        item: { ...makeGroundItem(), queueStatus: "refused" as const },
        booking: makeBookingOutcome("not_booked", "grounding_not_made"),
      } satisfies DecideResponse);
      render(<ActionQueuePanel features={["health"]} />);
      await clickApprove();
      await screen.findByRole("dialog", {}, { timeout: 2000 });
      confirmGroundAndBookDialog();
      await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalled());
      const outcome = await screen.findByTestId(
        `booking-outcome-${FINDING_ID}`, {}, { timeout: 2000 },
      );
      // After fix: "No booking made: The grounding hasn't gone through, so service wasn't booked."
      // Before fix (current code): "Grounded. No booking made: ..." → this assertion fails
      expect(outcome.textContent).not.toContain("Grounded.");
      expect(outcome.textContent).toContain("No booking made:");
    },
  );

  it(
    "control: approved grounding + booked booking → outcome says 'Booked at <dealer>.'",
    async () => {
      (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
      (approveGroundAndBook as Mock).mockResolvedValue({
        decision: approvedDecision(),
        item: { ...makeGroundItem(), queueStatus: "approved" as const },
        booking: makeBookingOutcome("booked"),
      } satisfies DecideResponse);
      render(<ActionQueuePanel features={["health"]} />);
      await clickApprove();
      await screen.findByRole("dialog", {}, { timeout: 2000 });
      confirmGroundAndBookDialog();
      await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalled());
      const outcome = await screen.findByTestId(
        `booking-outcome-${FINDING_ID}`, {}, { timeout: 2000 },
      );
      expect(outcome.textContent).toContain(`Booked at ${DEALER}.`);
    },
  );

  it(
    "control: approved grounding + not_booked booking → outcome says 'Grounded. No booking made:'",
    async () => {
      (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
      (approveGroundAndBook as Mock).mockResolvedValue({
        decision: approvedDecision(),
        item: { ...makeGroundItem(), queueStatus: "approved" as const },
        booking: makeBookingOutcome("not_booked", "no_dealer"),
      } satisfies DecideResponse);
      render(<ActionQueuePanel features={["health"]} />);
      await clickApprove();
      await screen.findByRole("dialog", {}, { timeout: 2000 });
      confirmGroundAndBookDialog();
      await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalled());
      const outcome = await screen.findByTestId(
        `booking-outcome-${FINDING_ID}`, {}, { timeout: 2000 },
      );
      // An approved grounding still says "Grounded."
      expect(outcome.textContent).toContain("Grounded. No booking made:");
      expect(outcome.textContent).toContain("No service centre is assigned to the booking.");
    },
  );
});

// ─── MA catch: decided line stays visible next to the booking outcome ──────────
// These tests are GREEN on current code (both lines render) and RED on MA mutant
// (which hides the decided line whenever a booking line is shown).

function decidedGroundItem(): QueueItem {
  return {
    ...makeGroundItem(),
    queueStatus: "approved" as const,
    decision: approvedDecision() as QueueItem["decision"],
  };
}

describe("F3 MA: decided line visible alongside booking outcome", () => {
  it(
    "GREEN (MA catch): 'Approved by you' stays visible next to 'Booked at <dealer>'",
    async () => {
      (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
      (approveGroundAndBook as Mock).mockResolvedValue({
        decision: approvedDecision(),
        item: decidedGroundItem(),
        booking: makeBookingOutcome("booked"),
      } satisfies DecideResponse);
      render(<ActionQueuePanel features={["health"]} />);
      await clickApprove();
      await screen.findByRole("dialog", {}, { timeout: 2000 });
      confirmGroundAndBookDialog();
      await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalled());
      // Both the grounding's decided text and the booking line must be present.
      // MA mutant: hides the decided line when bookingLine is truthy.
      await screen.findByTestId(`booking-outcome-${FINDING_ID}`, {}, { timeout: 2000 });
      const body = document.body.textContent ?? "";
      expect(body).toMatch(/Approved by you/i);
      expect(body).toContain(`Booked at ${DEALER}`);
    },
  );

  it(
    "GREEN (MA catch): 'Approved by you' stays visible next to 'Grounded. No booking made:'",
    async () => {
      (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
      (approveGroundAndBook as Mock).mockResolvedValue({
        decision: approvedDecision(),
        item: decidedGroundItem(),
        booking: makeBookingOutcome("not_booked", "no_dealer"),
      } satisfies DecideResponse);
      render(<ActionQueuePanel features={["health"]} />);
      await clickApprove();
      await screen.findByRole("dialog", {}, { timeout: 2000 });
      confirmGroundAndBookDialog();
      await waitFor(() => expect(approveGroundAndBook).toHaveBeenCalled());
      await screen.findByTestId(`booking-outcome-${FINDING_ID}`, {}, { timeout: 2000 });
      const body = document.body.textContent ?? "";
      expect(body).toMatch(/Approved by you/i);
      expect(body).toContain("Grounded. No booking made:");
    },
  );
});

// ─── W5: "Approve with changes" must be hidden for a paired ground_vehicle item ──

describe("F3 W5: 'Approve with changes' hidden for paired ground_vehicle", () => {
  it(
    "RED: 'Approve with changes' does NOT appear for a pending item with pairedBooking",
    async () => {
      (fetchQueue as Mock).mockResolvedValue(pageWith(makeGroundItem()));
      render(<ActionQueuePanel features={["health"]} />);
      await screen.findByRole("button", { name: /^approve$/i }, { timeout: 2000 });
      // Before fix: button IS present (hasParameters=true, no guard for wantsGroundAndBook)
      // → this assertion fails (RED)
      expect(
        screen.queryByRole("button", { name: /approve with changes/i }),
      ).toBeNull();
    },
  );

  it(
    "control: 'Approve with changes' still shows for a ground_vehicle item WITHOUT pairedBooking",
    async () => {
      // A plain ground_vehicle item (old backend, no pairedBooking) should still show
      // "Approve with changes" since parameters is non-empty.
      const plainGround = makeGroundItem(null);
      (fetchQueue as Mock).mockResolvedValue(pageWith(plainGround));
      render(<ActionQueuePanel features={["health"]} />);
      await screen.findByRole("button", { name: /^approve$/i }, { timeout: 2000 });
      // Plain ground item has parameters but no pairedBooking → should show "Approve with changes"
      expect(
        screen.queryByRole("button", { name: /approve with changes/i }),
      ).not.toBeNull();
    },
  );
});

// ─── Server stub kind: member with pairedBooking but no actionKind ────────────

describe("F3 server stub: group member with pairedBooking but no actionKind uses approveItem", () => {
  it(
    "RED: server member with pairedBooking + no actionKind → no dialog, approveItem called",
    async () => {
      // A view=page fleet_health group where members have pairedBooking but no actionKind.
      // In ActionQueuePanel the stub is built with m.actionKind ?? "ground_vehicle".
      // After fix: m.actionKind ?? null → wantsGroundAndBook = false → no dialog, approveItem.
      const FIND_A = "GND-STUB-A";
      const FIND_B = "GND-STUB-B";
      const groupResp: QueueResponse = {
        queueState: "data",
        checkedAt: "2026-11-02T12:00:00Z",
        asOf: "2026-11-02T11:59:00Z",
        fleetsChecked: 1,
        items: [],
        view: "page",
        nextCursor: null,
        itemsTotal: 0,
        groups: [{
          groupType: "fleet_health",
          key: "stub-key",
          count: 2,
          memberIds: [FIND_A, FIND_B],
          members: [
            // Members have pairedBooking but NO actionKind field
            {
              findingId: FIND_A,
              vin: "V-A",
              headline: "Fleet health fault",
              // actionKind: deliberately omitted
              pairedBooking: { findingId: "BK-A", dealerId: DEALER, willBook: true, reason: null },
            },
            {
              findingId: FIND_B,
              vin: "V-B",
              headline: "Fleet health fault",
              // actionKind: deliberately omitted
              pairedBooking: { findingId: "BK-B", dealerId: DEALER, willBook: true, reason: null },
            },
          ],
          disclosureTxt: [],
        }],
        summary: {
          total: 0, awaitingDecision: 0, informational: 0,
          byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null,
        },
        activity: [], activityTotal: 0, agents: [], neverRan: [],
      } as unknown as QueueResponse;

      (fetchQueue as Mock).mockResolvedValue(groupResp);
      (approveItem as Mock).mockImplementation(async (id: string) => ({
        decision: { actionId: `ACT-${id}`, findingId: id, status: "approved", decision: "approved" },
        item: { findingId: id, queueStatus: "approved" },
      }));

      render(<ActionQueuePanel features={["health"]} />);
      const btn = await screen.findByTestId("fh-group-approve-btn", {}, { timeout: 3000 });
      fireEvent.click(btn);

      // With current code (m.actionKind ?? "ground_vehicle"): the stub has actionKind=
      // "ground_vehicle" + pairedBooking → isGroundingGroup=true → dialog opens.
      // After fix (m.actionKind ?? null): no ground_vehicle actionKind → no dialog.
      // RED: dialog IS present on current code → toBeNull fails.
      expect(screen.queryByRole("dialog")).toBeNull();

      // After no-dialog: approveItem should be called (not approveGroundAndBook).
      await waitFor(() => expect(approveItem).toHaveBeenCalled(), { timeout: 2000 });
      expect(approveGroundAndBook).not.toHaveBeenCalled();
    },
  );

  it(
    "control: server member with pairedBooking AND actionKind='ground_vehicle' → dialog opens, approveGroundAndBook",
    async () => {
      const FIND_A = "GND-STUB-C";
      const FIND_B = "GND-STUB-D";
      const groupResp: QueueResponse = {
        queueState: "data",
        checkedAt: "2026-11-02T12:00:00Z",
        asOf: "2026-11-02T11:59:00Z",
        fleetsChecked: 1,
        items: [],
        view: "page",
        nextCursor: null,
        itemsTotal: 0,
        groups: [{
          groupType: "fleet_health",
          key: "stub-key-2",
          count: 2,
          memberIds: [FIND_A, FIND_B],
          members: [
            {
              findingId: FIND_A,
              vin: "V-C",
              headline: "Fleet health fault",
              actionKind: "ground_vehicle",
              pairedBooking: { findingId: "BK-C", dealerId: DEALER, willBook: true, reason: null },
            },
            {
              findingId: FIND_B,
              vin: "V-D",
              headline: "Fleet health fault",
              actionKind: "ground_vehicle",
              pairedBooking: { findingId: "BK-D", dealerId: DEALER, willBook: true, reason: null },
            },
          ],
          disclosureTxt: [],
        }],
        summary: {
          total: 0, awaitingDecision: 0, informational: 0,
          byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null,
        },
        activity: [], activityTotal: 0, agents: [], neverRan: [],
      } as unknown as QueueResponse;

      (fetchQueue as Mock).mockResolvedValue(groupResp);
      render(<ActionQueuePanel features={["health"]} />);
      const btn = await screen.findByTestId("fh-group-approve-btn", {}, { timeout: 3000 });
      fireEvent.click(btn);
      // Dialog opens because actionKind IS "ground_vehicle" + pairedBooking
      await screen.findByRole("dialog", {}, { timeout: 2000 });
      expect(screen.getByRole("dialog").textContent).toMatch(/ground and book service/i);
    },
  );
});
