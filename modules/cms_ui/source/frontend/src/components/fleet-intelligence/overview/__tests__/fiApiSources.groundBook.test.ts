// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec 2026-11-02-fi-ground-book-return 4.1b:
// readActionQueue maps pairedBooking → paired_booking on single grounding rows and
// member_bookings on TileGroup members passing wantsGroundAndBookFor.
//
// Red reasons (before implementation):
//   - paired_booking is not set on grounding items → toEqual(PAIRED) fails
//   - member_bookings is not set on group TileGroup → toBeDefined() fails
//   - "absent" cases already pass (field simply absent)

import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com/" }));

import { authFetch } from "../../../../utils/authFetch";
import { readActionQueue } from "../fiApiSources";
import { QUEUE_AT, json, serveFi } from "./fiApiFixtures";

const mockFetch = vi.mocked(authFetch);
const ctx = (fleetId?: string) => ({ fleetId, signal: new AbortController().signal });

beforeEach(() => { mockFetch.mockReset(); });

// ─── shared fixtures ──────────────────────────────────────────────────────────

const PAIRED = { findingId: "BK-001", dealerId: "dealer-portland", willBook: true, reason: null };
const NOT_BOOKED = { findingId: null, dealerId: null, willBook: false, reason: "no_dealer" };

function groundingItem(overrides: Record<string, unknown> = {}) {
  return {
    findingId: "FH-GROUND-001",
    agentId: "agent-fi-fleet-health",
    findingKind: "fleet-health.grounding",
    feature: "fleet-health",
    severity: "p0",
    confidence: "high",
    headline: "Ground VIN-GROUND-001",
    detail: null,
    computedAt: QUEUE_AT,
    expiresAt: null,
    agentVersion: "1.0.0",
    vin: "VIN-GROUND-001",
    fleetId: "FLEET-1",
    location: null,
    recommendedAction: {
      actionKind: "ground_vehicle",
      targetSystem: null,
      parameters: {},
      estimatedValueUsd: null,
      estimatedValueBasis: null,
    },
    informational: false,
    autoApprovable: false,
    operatorRequiredReason: "Grounding needs operator.",
    disclosureTxt: "Stop driving now.",
    evidence: [],
    evidenceTotal: 0,
    queueStatus: "pending",
    statusReason: null,
    errorStatus: null,
    decision: null,
    ...overrides,
  };
}

function queueWith(items: unknown[]) {
  return {
    queueState: "data",
    view: "top",
    checkedAt: QUEUE_AT,
    asOf: QUEUE_AT,
    fleetsChecked: 1,
    items,
    groups: null,
    summary: {
      total: items.length,
      awaitingDecision: items.length,
      informational: 0,
      byStatus: { pending: items.length },
      byFeature: {
        "fleet-health": {
          total: items.length,
          awaitingDecision: items.length,
          informational: 0,
        },
      },
      pendingEstimatedValueUsd: null,
    },
    activity: [],
    activityTotal: 0,
    neverRan: [],
    agents: [],
  };
}

// ─── single row: paired_booking ───────────────────────────────────────────────

describe("readActionQueue — paired_booking on single grounding rows (4.1b)", () => {
  it("sets paired_booking when a ground_vehicle item carries pairedBooking", async () => {
    const item = groundingItem({ pairedBooking: PAIRED });
    serveFi(mockFetch as never, { "/actions": () => json(queueWith([item])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // Red: paired_booking not yet mapped
    expect(r.data.items[0].paired_booking).toEqual(PAIRED);
  });

  it("sets paired_booking when willBook is false (not-booked pairing)", async () => {
    const item = groundingItem({ pairedBooking: NOT_BOOKED });
    serveFi(mockFetch as never, { "/actions": () => json(queueWith([item])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // Red: paired_booking not yet mapped
    expect(r.data.items[0].paired_booking).toEqual(NOT_BOOKED);
  });

  it("leaves paired_booking absent when item has no pairedBooking field", async () => {
    const item = groundingItem();   // no pairedBooking
    serveFi(mockFetch as never, { "/actions": () => json(queueWith([item])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // Already absent — this case passes on base
    expect(r.data.items[0].paired_booking).toBeUndefined();
  });

  it("leaves paired_booking absent when pairedBooking is null", async () => {
    const item = groundingItem({ pairedBooking: null });
    serveFi(mockFetch as never, { "/actions": () => json(queueWith([item])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items[0].paired_booking).toBeUndefined();
  });

  it("leaves paired_booking absent for a book_fleet_service row even with pairedBooking", async () => {
    // actionKind !== "ground_vehicle" → wantsGroundAndBookFor returns false
    const item = groundingItem({
      findingId: "FH-BOOK-001",
      pairedBooking: PAIRED,
      recommendedAction: {
        actionKind: "book_fleet_service",
        targetSystem: null,
        parameters: { dealer_id: "dealer-portland" },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
    });
    serveFi(mockFetch as never, { "/actions": () => json(queueWith([item])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // book_fleet_service row never gets paired_booking
    expect(r.data.items[0].paired_booking).toBeUndefined();
  });
});

// ─── group row: member_bookings ───────────────────────────────────────────────

function groupItemWith(memberPairings: Array<{ findingId: string; vin: string; actionKind?: string; pairedBooking?: unknown }>) {
  const memberIds = memberPairings.map((m) => m.findingId);
  return groundingItem({
    findingId: "GRP-ROW",
    group: {
      groupType: "fleet_health",
      key: "P0A0D~dealer-portland~ground_vehicle",
      count: memberIds.length,
      vehicleCount: memberIds.length,
      memberIds,
      members: memberPairings.map(({ findingId, vin, actionKind, pairedBooking }) => ({
        findingId,
        vin,
        ...(actionKind !== undefined ? { actionKind } : {}),
        ...(pairedBooking !== undefined ? { pairedBooking } : {}),
      })),
      fleetIds: ["FLEET-1"],
      actionKind: "ground_vehicle",
      dealerIds: [null],
      disclosureTxt: ["Stop driving now."],
      estimatedValueUsd: null,
    },
  });
}

describe("readActionQueue — member_bookings on group rows (4.1b)", () => {
  it("maps member_bookings for members passing wantsGroundAndBookFor", async () => {
    const item = groupItemWith([
      { findingId: "GRP-001", vin: "VIN-G1", actionKind: "ground_vehicle", pairedBooking: PAIRED },
      { findingId: "GRP-002", vin: "VIN-G2", actionKind: "ground_vehicle", pairedBooking: NOT_BOOKED },
      { findingId: "GRP-003", vin: "VIN-G3" },   // no actionKind / pairedBooking
    ]);
    serveFi(mockFetch as never, { "/actions": () => json(queueWith([item])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // Red: member_bookings not yet mapped
    const mb = r.data.items[0].group?.member_bookings;
    expect(mb).toBeDefined();
    expect(mb!["GRP-001"]).toEqual(PAIRED);
    expect(mb!["GRP-002"]).toEqual(NOT_BOOKED);
    // GRP-003 has no pairedBooking → not in member_bookings
    expect(mb!["GRP-003"]).toBeUndefined();
  });

  it("maps member_bookings with only the passing members when some lack pairings", async () => {
    const item = groupItemWith([
      { findingId: "GRP-A", vin: "VIN-A", actionKind: "ground_vehicle", pairedBooking: PAIRED },
      { findingId: "GRP-B", vin: "VIN-B", actionKind: "book_fleet_service" }, // wrong kind, no pairedBooking
    ]);
    serveFi(mockFetch as never, { "/actions": () => json(queueWith([item])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // Red: member_bookings not yet mapped
    const mb = r.data.items[0].group?.member_bookings;
    expect(mb).toBeDefined();
    expect(Object.keys(mb!)).toEqual(["GRP-A"]);
  });

  it("leaves member_bookings absent when no members have ground_vehicle+pairedBooking", async () => {
    const item = groupItemWith([
      { findingId: "GRP-N1", vin: "VIN-N1" },
      { findingId: "GRP-N2", vin: "VIN-N2" },
    ]);
    serveFi(mockFetch as never, { "/actions": () => json(queueWith([item])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // Already absent — this case passes on base
    expect(r.data.items[0].group?.member_bookings).toBeUndefined();
  });

  it("a group row itself does not get paired_booking even when the item has pairedBooking", async () => {
    // Group rows are identified by group:token id; they never carry paired_booking directly
    const item = groupItemWith([
      { findingId: "GRP-001", vin: "VIN-G1", actionKind: "ground_vehicle", pairedBooking: PAIRED },
    ]);
    // Simulate item also carrying pairedBooking (shouldn't happen but guard it)
    (item as Record<string, unknown>).pairedBooking = PAIRED;
    serveFi(mockFetch as never, { "/actions": () => json(queueWith([item])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // Group rows never get paired_booking on themselves
    expect(r.data.items[0].paired_booking).toBeUndefined();
  });
});
