// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec 2026-11-02-fi-ground-book-return 4.1b:
// TileApproveModal modal text before/after approve for ground-and-book rows, and the
// end-to-end approve-body assertion (authFetch body is {"bookService":true} for paired
// ids, {} for others).
//
// Red reasons:
//   - "before approve" booking text not present → textContent assertion fails
//   - "Booked at …" / "Grounded. No booking made:" text not shown after approve → fails
//   - authFetch body for paired ids is {} (approveForTile), not {"bookService":true} → fails

import React from "react";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi, type Mock } from "vitest";

// Mock authFetch so we can assert request bodies without a real server.
// We do NOT mock actionQueueApi; the real approveItem/approveGroundAndBook run through authFetch.
vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));

import { authFetch } from "../../../../utils/authFetch";
import { readActionQueue } from "../fiApiSources";
import { TileApproveModal } from "../TileApproveModal";
import type { QueueItem } from "../overviewTypes";
import type { BookingOutcome, PairedBooking } from "../../action-queue/actionQueueApi";
import { bookingNotMadeSentence } from "../../action-queue/labels";

const mockFetch = vi.mocked(authFetch);

// ─── authFetch helpers ────────────────────────────────────────────────────────

const jsonResp = (body: unknown, status = 200) =>
  Promise.resolve(new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));

/** A minimal approve POST response (queueStatus=approved). */
function approveAnswer(id: string, extra: Record<string, unknown> = {}) {
  return jsonResp({
    decision: {
      actionId: "act-1", findingId: id, actionKind: "ground_vehicle", targetSystem: null,
      status: "approved", decision: "approved", decidedByKind: "operator", decidedByYou: true,
      decidedByName: null, createdAt: null, updatedAt: null, targetRef: null, auditTrail: [],
    },
    item: {
      findingId: id, agentId: "agent-fi-fleet-health", findingKind: null, feature: "fleet-health",
      severity: "p0", confidence: "high", headline: `Ground ${id}`, detail: null,
      computedAt: "2026-11-02T06:00:00Z", expiresAt: null, agentVersion: "1.0.0", vin: null,
      location: null,
      recommendedAction: {
        actionKind: "ground_vehicle", targetSystem: null,
        parameters: { dealer_id: "dealer-from-item" },
        estimatedValueUsd: null, estimatedValueBasis: null,
      },
      informational: false, autoApprovable: false, operatorRequiredReason: null, disclosureTxt: null,
      evidence: [], evidenceTotal: 0, queueStatus: "approved", statusReason: null, errorStatus: null,
      decision: null,
    },
    ...extra,
  });
}

/** A blocking approve response (grounding not approved). */
function blockedAnswer(id: string, reason = "Grounding needs operator.", extra: Record<string, unknown> = {}) {
  return jsonResp({
    decision: {
      actionId: "act-1", findingId: id, actionKind: "ground_vehicle", targetSystem: null,
      status: "blocked", decision: null, decidedByKind: null, decidedByYou: false,
      decidedByName: null, createdAt: null, updatedAt: null, targetRef: null, auditTrail: [],
    },
    item: {
      findingId: id, agentId: "agent-fi-fleet-health", findingKind: null, feature: "fleet-health",
      severity: "p0", confidence: "high", headline: `Ground ${id}`, detail: null,
      computedAt: "2026-11-02T06:00:00Z", expiresAt: null, agentVersion: "1.0.0", vin: null,
      location: null, recommendedAction: null,
      informational: false, autoApprovable: false, operatorRequiredReason: null, disclosureTxt: null,
      evidence: [], evidenceTotal: 0, queueStatus: "blocked", statusReason: reason,
      errorStatus: null, decision: null,
    },
    ...extra,
  });
}

// ─── tile row fixtures ────────────────────────────────────────────────────────

const PAIRED_BOOKING: PairedBooking = {
  findingId: "BK-001", dealerId: "dealer-portland", willBook: true, reason: null,
};
const NOT_BOOKED_BOOKING: PairedBooking = {
  findingId: null, dealerId: null, willBook: false, reason: "no_dealer",
};
const UNKNOWN_REASON_BOOKING: PairedBooking = {
  findingId: null, dealerId: null, willBook: false, reason: "totally_unknown_reason",
};

function singleRow(id: string, pb?: PairedBooking): QueueItem {
  return {
    id, priority: "Critical", feature: "fleet-health", agent: "Fleet health agent",
    recommendation: `Ground ${id}`, fleet: "FLEET-1", estimated_value_usd: null, value_kind: null,
    operator_required_reason: "Needs you", computed_at: "2026-11-02T06:00:00Z", confidence: "high",
    evidence: [], agent_version: "1.0.0", vin: `VIN-${id}`, fleet_id: "FLEET-1",
    action_kind: "ground_vehicle", disclosure: null, tile_approvable: true,
    group: null,
    ...(pb ? { paired_booking: pb } : {}),
  } as unknown as QueueItem;
}

function groupRow(memberBookings: Record<string, PairedBooking>): QueueItem {
  const ids = ["GRP-001", "GRP-002", "GRP-003"];
  return {
    id: "group:token-1", priority: "Critical", feature: "fleet-health", agent: "Fleet health agent",
    recommendation: "Ground 3 vehicles", fleet: "FLEET-1", estimated_value_usd: null, value_kind: null,
    operator_required_reason: "Needs you", computed_at: "2026-11-02T06:00:00Z", confidence: "high",
    evidence: [], agent_version: "1.0.0", vin: null, fleet_id: "FLEET-1",
    action_kind: "ground_vehicle", disclosure: null, tile_approvable: true,
    group: {
      type: "fleet_health", token: "token-1", count: 3, vehicle_count: 3,
      member_ids: ids,
      member_vins: { "GRP-001": "VIN-G1", "GRP-002": "VIN-G2", "GRP-003": "VIN-G3" },
      fleet_ids: ["FLEET-1"], disclosures: [],
      ...(Object.keys(memberBookings).length > 0 ? { member_bookings: memberBookings } : {}),
    },
  } as unknown as QueueItem;
}

function renderModal(rows: QueueItem[], getFleetLabel = (_id: string | null | undefined) => "Acme Fleet") {
  const onRunComplete = vi.fn();
  render(
    <TileApproveModal
      visible={true}
      rows={rows}
      getFleetLabel={getFleetLabel}
      onCancel={vi.fn()}
      onClose={vi.fn()}
      onRunComplete={onRunComplete}
    />,
  );
  return { onRunComplete };
}

function modal(): HTMLElement {
  return document.querySelector('[data-testid="aq-approve-modal"]') as HTMLElement;
}

function rowEl(id: string): HTMLElement {
  return modal().querySelector(`[data-testid="aq-approve-row-${id}"]`) as HTMLElement;
}

beforeEach(() => { mockFetch.mockReset(); });

// ─── before approve: single row booking text ──────────────────────────────────

describe("before approve — single row booking info", () => {
  it("shows 'Service will be booked at <dealer>.' when willBook is true", () => {
    renderModal([singleRow("R1", PAIRED_BOOKING)]);
    // Red: modal doesn't show paired_booking info
    expect(rowEl("R1").textContent).toContain("Service will be booked at dealer-portland.");
  });

  it("shows 'No booking will be made: <sentence>' when willBook is false (no_dealer)", () => {
    renderModal([singleRow("R1", NOT_BOOKED_BOOKING)]);
    // Red: modal doesn't show paired_booking info
    expect(rowEl("R1").textContent).toContain(
      `No booking will be made: ${bookingNotMadeSentence("no_dealer")}`,
    );
  });

  it("shows 'No booking will be made: No booking was made.' for unknown reason", () => {
    renderModal([singleRow("R1", UNKNOWN_REASON_BOOKING)]);
    // Red: modal doesn't show paired_booking info
    expect(rowEl("R1").textContent).toContain("No booking will be made: No booking was made.");
  });

  it("shows nothing booking-related when paired_booking is absent", () => {
    renderModal([singleRow("R1")]);
    // No booking info expected — already passes on base
    expect(rowEl("R1").textContent).not.toContain("Service will be booked");
    expect(rowEl("R1").textContent).not.toContain("No booking will be made");
  });

  it("hides the booking-intent line after the run starts", async () => {
    // Use a held promise so we can check mid-run state
    const holds: Array<() => void> = [];
    mockFetch.mockImplementation(() =>
      new Promise((resolve) => holds.push(() => resolve(approveAnswer("R1") as never))),
    );
    renderModal([singleRow("R1", PAIRED_BOOKING)]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    // After clicking confirm, the "before approve" booking line should be gone
    await new Promise<void>((r) => setTimeout(r, 10));
    // Release the held call
    holds.splice(0).forEach((release) => release());
    await waitFor(() => expect(rowEl("R1").textContent).not.toContain("Service will be booked"));
  });
});

// ─── before approve: group row booking text ────────────────────────────────────

describe("before approve — group row booking summary", () => {
  it("shows 'Ground G cars and book service for K of them' with K=willBook count", () => {
    // GRP-001: willBook=true, GRP-002: willBook=false, GRP-003: not in member_bookings
    const mb: Record<string, PairedBooking> = {
      "GRP-001": { findingId: null, dealerId: "dp", willBook: true, reason: null },
      "GRP-002": { findingId: null, dealerId: null, willBook: false, reason: "no_dealer" },
    };
    renderModal([groupRow(mb)]);
    // Red: modal doesn't show group booking summary
    expect(modal().textContent).toContain("Ground 2 cars and book service for 1 of them");
  });

  it("one member to ground and book reads singular (Fix Group 6-3, review cycle 3 mutant O1)", () => {
    renderModal([groupRow({ "GRP-001": { findingId: null, dealerId: "dp", willBook: true, reason: null } })]);
    const line = modal().querySelector('[data-testid="aq-approve-pre-group-booking-group:token-1"]');
    expect(line?.textContent).toBe("Ground 1 car and book its service");
  });

  it("shows one '<n> car(s): <sentence>' line per distinct not-booked reason", () => {
    const mb: Record<string, PairedBooking> = {
      "GRP-001": { findingId: null, dealerId: "dp", willBook: true, reason: null },
      "GRP-002": { findingId: null, dealerId: null, willBook: false, reason: "no_dealer" },
    };
    renderModal([groupRow(mb)]);
    // Red: not-booked reason line not shown
    expect(modal().textContent).toContain(
      `1 car: ${bookingNotMadeSentence("no_dealer")}`,
    );
  });

  it("shows nothing booking-related for a group with no member_bookings", () => {
    renderModal([groupRow({})]);
    // Already passes on base
    expect(modal().textContent).not.toContain("and book service");
  });
});

// ─── after approve: single row outcomes ───────────────────────────────────────

describe("after approve — single row booking outcomes", () => {
  it("shows 'Booked at <dealer>.' using booking.item.recommendedAction.parameters.dealer_id", async () => {
    const booking: BookingOutcome = {
      status: "booked", reason: null, findingId: "BK-001",
      decision: null,
      item: {
        findingId: "BK-001", agentId: null, findingKind: null, feature: "fleet-health",
        severity: null, confidence: null, headline: "Book service", detail: null,
        computedAt: null, expiresAt: null, agentVersion: null, vin: null, location: null,
        recommendedAction: {
          actionKind: "book_fleet_service", targetSystem: null,
          parameters: { dealer_id: "dealer-from-booking" },
          estimatedValueUsd: null, estimatedValueBasis: null,
        },
        informational: false, autoApprovable: false, operatorRequiredReason: null,
        disclosureTxt: null, evidence: [], evidenceTotal: 0, queueStatus: "approved",
        statusReason: null, errorStatus: null, decision: null,
      } as never,
    };
    mockFetch.mockImplementation(() => approveAnswer("R1", { booking }) as never);
    renderModal([singleRow("R1", PAIRED_BOOKING)]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    // Red: "Booked at ..." not shown after approve
    await waitFor(() =>
      expect(rowEl("R1").textContent).toContain("Booked at dealer-from-booking."),
    );
  });

  it("falls back to paired_booking.dealerId when booking.item has no dealer_id", async () => {
    const booking: BookingOutcome = {
      status: "booked", reason: null, findingId: "BK-001",
      decision: null,
      item: {
        findingId: "BK-001", agentId: null, findingKind: null, feature: "fleet-health",
        severity: null, confidence: null, headline: "Book", detail: null,
        computedAt: null, expiresAt: null, agentVersion: null, vin: null, location: null,
        recommendedAction: {
          actionKind: "book_fleet_service", targetSystem: null,
          parameters: {},  // no dealer_id
          estimatedValueUsd: null, estimatedValueBasis: null,
        },
        informational: false, autoApprovable: false, operatorRequiredReason: null,
        disclosureTxt: null, evidence: [], evidenceTotal: 0, queueStatus: "approved",
        statusReason: null, errorStatus: null, decision: null,
      } as never,
    };
    mockFetch.mockImplementation(() => approveAnswer("R1", { booking }) as never);
    renderModal([singleRow("R1", PAIRED_BOOKING)]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    // paired_booking.dealerId = "dealer-portland"
    // Red: fallback not implemented
    await waitFor(() =>
      expect(rowEl("R1").textContent).toContain("Booked at dealer-portland."),
    );
  });

  it("falls back to 'the service centre' when neither booking.item nor paired_booking has a dealerId", async () => {
    const booking: BookingOutcome = {
      status: "booked", reason: null, findingId: "BK-001", decision: null,
      item: null,
    };
    // Paired booking with no dealerId
    const pb: PairedBooking = { findingId: null, dealerId: null, willBook: true, reason: null };
    mockFetch.mockImplementation(() => approveAnswer("R1", { booking }) as never);
    renderModal([singleRow("R1", pb)]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    // Red: "the service centre" fallback not shown
    await waitFor(() =>
      expect(rowEl("R1").textContent).toContain("Booked at the service centre."),
    );
  });

  it("shows 'Grounded. No booking made: <sentence>' when booking.status=not_booked (grounding approved)", async () => {
    const booking: BookingOutcome = {
      status: "not_booked", reason: "no_dealer", findingId: null, decision: null, item: null,
    };
    mockFetch.mockImplementation(() => approveAnswer("R1", { booking }) as never);
    renderModal([singleRow("R1", PAIRED_BOOKING)]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    // Red: "Grounded. No booking made: ..." not shown
    await waitFor(() =>
      expect(rowEl("R1").textContent).toContain(
        `Grounded. No booking made: ${bookingNotMadeSentence("no_dealer")}`,
      ),
    );
  });

  it("shows 'Grounded. No booking made: No booking was made.' for unknown reason", async () => {
    const booking: BookingOutcome = {
      status: "not_booked", reason: "totally_unknown_xyz", findingId: null, decision: null, item: null,
    };
    mockFetch.mockImplementation(() => approveAnswer("R1", { booking }) as never);
    renderModal([singleRow("R1", PAIRED_BOOKING)]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    // Red: unknown-reason fallback not shown
    await waitFor(() =>
      expect(rowEl("R1").textContent).toContain("Grounded. No booking made: No booking was made."),
    );
  });

  it("shows 'Approved' when the response carries no booking", async () => {
    // Row has paired_booking but the server sends no booking field
    mockFetch.mockImplementation(() => approveAnswer("R1") as never);
    renderModal([singleRow("R1", PAIRED_BOOKING)]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    // This case should still say "Approved" — already passes on base if booking info
    // otherwise absent; only fails if we regress the no-booking path
    await waitFor(() =>
      expect(rowEl("R1").textContent).toContain("Approved"),
    );
  });

  it("shows the grounding's refusal and 'No booking made: <sentence>' when NotApprovedError carries a booking", async () => {
    const booking: BookingOutcome = {
      status: "not_booked", reason: "booking_refused", findingId: null, decision: null, item: null,
    };
    mockFetch.mockImplementation(() => blockedAnswer("R1", "needs operator.", { booking }) as never);
    renderModal([singleRow("R1", PAIRED_BOOKING)]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    await waitFor(() =>
      expect(rowEl("R1").textContent).toContain(
        `No booking made: ${bookingNotMadeSentence("booking_refused")}`,
      ),
    );
    // Architect (4.1): the grounding's own outcome is never hidden by the booking line.
    expect(rowEl("R1").textContent).toContain("Blocked: needs operator.");
    expect(rowEl("R1").textContent).not.toContain("Grounded.");
  });

  it("says 'Booked at' (never 'No booking made') when the grounding was not approved but the booking was", async () => {
    const booking: BookingOutcome = {
      status: "booked", reason: null, findingId: "BK-001", decision: null, item: null,
    };
    mockFetch.mockImplementation(() => blockedAnswer("R1", "needs operator.", { booking }) as never);
    renderModal([singleRow("R1", PAIRED_BOOKING)]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    await waitFor(() => expect(rowEl("R1").textContent).toContain("Booked at dealer-portland."));
    expect(rowEl("R1").textContent).toContain("Blocked: needs operator.");
    expect(rowEl("R1").textContent).not.toContain("No booking made");
  });

  it("keeps 'Approved' beside the booking line", async () => {
    const booking: BookingOutcome = {
      status: "not_booked", reason: "no_dealer", findingId: null, decision: null, item: null,
    };
    mockFetch.mockImplementation(() => approveAnswer("R1", { booking }) as never);
    renderModal([singleRow("R1", PAIRED_BOOKING)]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    await waitFor(() => expect(screen.getByTestId("aq-approve-booking-outcome-R1")).toBeTruthy());
    expect(rowEl("R1").textContent).toContain("Approved");
  });

  it("ignores a booking field that isn't the route's shape", async () => {
    mockFetch.mockImplementation(() => approveAnswer("R1", { booking: { status: "weird" } }) as never);
    renderModal([singleRow("R1", PAIRED_BOOKING)]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    await waitFor(() => expect(rowEl("R1").textContent).toContain("Approved"));
    expect(screen.queryByTestId("aq-approve-booking-outcome-R1")).toBeNull();
  });
});

// ─── after approve: group row booking summary ─────────────────────────────────

describe("after approve — group row booking outcomes", () => {
  it("shows 'Booked service for b of G' and not-booked reason lines", async () => {
    // GRP-001, GRP-002 have pairings; GRP-003 does not
    const mb: Record<string, PairedBooking> = {
      "GRP-001": { findingId: null, dealerId: "dp", willBook: true, reason: null },
      "GRP-002": { findingId: null, dealerId: null, willBook: false, reason: "no_dealer" },
    };
    // GRP-001 gets approved+booked; GRP-002 gets approved+not_booked; GRP-003 gets approved (no booking)
    mockFetch.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("GRP-001")) {
        const booking: BookingOutcome = { status: "booked", reason: null, findingId: null, decision: null, item: null };
        return approveAnswer("GRP-001", { booking }) as never;
      }
      if (url.includes("GRP-002")) {
        const booking: BookingOutcome = { status: "not_booked", reason: "no_dealer", findingId: null, decision: null, item: null };
        return approveAnswer("GRP-002", { booking }) as never;
      }
      return approveAnswer("GRP-003") as never;
    });
    renderModal([groupRow(mb)]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    // Red: "Booked service for ..." not shown
    await waitFor(() =>
      expect(modal().textContent).toContain("Booked service for 1 of 2"),
    );
    await waitFor(() =>
      expect(modal().textContent).toContain(
        `1 car not booked: ${bookingNotMadeSentence("no_dealer")}`,
      ),
    );
    // Architect (4.1): the groundings' own count still shows beside the booking summary.
    expect(modal().textContent).toContain("Approved 3 of 3");
  });

  it("keeps a member's grounding failure line when its answer also carried a booking", async () => {
    const mb: Record<string, PairedBooking> = {
      "GRP-001": { findingId: null, dealerId: "dp", willBook: true, reason: null },
      "GRP-002": { findingId: null, dealerId: "dp", willBook: true, reason: null },
    };
    mockFetch.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      const booking: BookingOutcome = { status: "booked", reason: null, findingId: null, decision: null, item: null };
      if (url.includes("GRP-002")) return blockedAnswer("GRP-002", "needs operator.", { booking }) as never;
      return approveAnswer(url.includes("GRP-001") ? "GRP-001" : "GRP-003", { booking }) as never;
    });
    renderModal([groupRow(mb)]);
    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    await waitFor(() => expect(modal().textContent).toContain("Booked service for 2 of 2"));
    expect(screen.getByTestId("aq-approve-member-failed-GRP-002").textContent)
      .toBe("VIN-G2: Blocked: needs operator.");
    expect(modal().textContent).toContain("Approved 2 of 3");
  });
});

// ─── end-to-end: authFetch body assertion ─────────────────────────────────────

describe("end-to-end: readActionQueue → modal approve bodies", () => {
  it("sends {bookService:true} for paired ids and {} for non-paired ids", async () => {
    const QUEUE_AT = "2026-11-02T06:00:00Z";
    const PAIRED = { findingId: "BK-001", dealerId: "dealer-portland", willBook: true, reason: null };

    // Queue response: one single grounding with pairedBooking + one group with two members
    // (one paired, one not)
    const queueResp = {
      queueState: "data", view: "top",
      checkedAt: QUEUE_AT, asOf: QUEUE_AT, fleetsChecked: 1,
      items: [
        // Single grounding row with pairedBooking
        {
          findingId: "SINGLE-001",
          agentId: "agent-fi-fleet-health", findingKind: "fleet-health.grounding",
          feature: "fleet-health", severity: "p0", confidence: "high",
          headline: "Ground SINGLE-001", detail: null, computedAt: QUEUE_AT,
          expiresAt: null, agentVersion: "1.0.0", vin: "VIN-S1", fleetId: "FLEET-1",
          location: null,
          recommendedAction: { actionKind: "ground_vehicle", targetSystem: null, parameters: {}, estimatedValueUsd: null, estimatedValueBasis: null },
          informational: false, autoApprovable: false, operatorRequiredReason: null,
          disclosureTxt: null, evidence: [], evidenceTotal: 0,
          queueStatus: "pending", statusReason: null, errorStatus: null, decision: null,
          pairedBooking: PAIRED,
        },
        // Group row with a mix of paired and non-paired members
        {
          findingId: "GRP-ROW",
          agentId: "agent-fi-fleet-health", findingKind: "fleet-health.grounding",
          feature: "fleet-health", severity: "p0", confidence: "high",
          headline: "Ground group", detail: null, computedAt: QUEUE_AT,
          expiresAt: null, agentVersion: "1.0.0", vin: null, fleetId: "FLEET-1",
          location: null,
          recommendedAction: { actionKind: "ground_vehicle", targetSystem: null, parameters: {}, estimatedValueUsd: null, estimatedValueBasis: null },
          informational: false, autoApprovable: false, operatorRequiredReason: null,
          disclosureTxt: null, evidence: [], evidenceTotal: 0,
          queueStatus: "pending", statusReason: null, errorStatus: null, decision: null,
          group: {
            groupType: "fleet_health",
            key: "P0A0D~ground_vehicle",
            count: 2,
            vehicleCount: 2,
            memberIds: ["GRP-PAIRED", "GRP-PLAIN"],
            members: [
              { findingId: "GRP-PAIRED", vin: "VIN-P", actionKind: "ground_vehicle", pairedBooking: PAIRED },
              { findingId: "GRP-PLAIN", vin: "VIN-Q" },  // no pairedBooking
            ],
            fleetIds: ["FLEET-1"],
            actionKind: "ground_vehicle",
            dealerIds: [null],
            disclosureTxt: [],
            estimatedValueUsd: null,
          },
        },
      ],
      groups: null,
      summary: {
        total: 2, awaitingDecision: 2, informational: 0,
        byStatus: { pending: 2 },
        byFeature: { "fleet-health": { total: 2, awaitingDecision: 2, informational: 0 } },
        pendingEstimatedValueUsd: null,
      },
      activity: [], activityTotal: 0, neverRan: [], agents: [],
    };

    // Capture all POST bodies; return approved for every approve call
    const postBodies: Array<{ id: string; body: Record<string, unknown> }> = [];
    mockFetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/actions") && (!init?.method || init.method === "GET")) {
        return new Response(JSON.stringify(queueResp), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      // POST /actions/{id}/approve — capture body
      const idMatch = url.match(/\/actions\/([^/]+)\/approve/);
      const id = idMatch ? decodeURIComponent(idMatch[1]) : url;
      const body = init?.body ? JSON.parse(init.body as string) : {};
      postBodies.push({ id, body });
      return new Response(JSON.stringify({
        decision: {
          actionId: "a", findingId: id, actionKind: "ground_vehicle", targetSystem: null,
          status: "approved", decision: "approved", decidedByKind: "operator", decidedByYou: true,
          decidedByName: null, createdAt: null, updatedAt: null, targetRef: null, auditTrail: [],
        },
        item: {
          findingId: id, agentId: null, findingKind: null, feature: "fleet-health",
          severity: null, confidence: null, headline: `Ground ${id}`, detail: null,
          computedAt: QUEUE_AT, expiresAt: null, agentVersion: null, vin: null,
          location: null, recommendedAction: null,
          informational: false, autoApprovable: false, operatorRequiredReason: null,
          disclosureTxt: null, evidence: [], evidenceTotal: 0, queueStatus: "approved",
          statusReason: null, errorStatus: null, decision: null,
        },
      }), { status: 200, headers: { "Content-Type": "application/json" } });
    });

    // Step 1: readActionQueue maps pairedBooking → paired_booking / member_bookings
    const ctx = { fleetId: undefined, signal: new AbortController().signal };
    const result = await readActionQueue(ctx);
    if (result.state !== "data") throw new Error("expected data: " + result.reason);

    const tileRows = result.data.items;
    // There should be 2 rows: the single grounding + the group
    expect(tileRows).toHaveLength(2);

    // Step 2: render the modal with both rows selected, confirm
    await act(async () => {
      render(
        <TileApproveModal
          visible={true}
          rows={tileRows}
          getFleetLabel={(_id) => "Fleet"}
          onCancel={vi.fn()}
          onClose={vi.fn()}
          onRunComplete={vi.fn()}
        />,
      );
    });

    fireEvent.click(screen.getByTestId("aq-approve-confirm"));
    await waitFor(() => expect(postBodies).toHaveLength(3), { timeout: 5000 });

    // Step 3: assert bodies
    const byId = Object.fromEntries(postBodies.map(({ id, body }) => [id, body]));

    // Paired ids: SINGLE-001 and GRP-PAIRED → {"bookService": true}
    // Red: approveForTile sends {} for all
    expect(byId["SINGLE-001"]).toEqual({ bookService: true });
    expect(byId["GRP-PAIRED"]).toEqual({ bookService: true });

    // Non-paired id: GRP-PLAIN → {}
    expect(byId["GRP-PLAIN"]).toEqual({});
  });
});
