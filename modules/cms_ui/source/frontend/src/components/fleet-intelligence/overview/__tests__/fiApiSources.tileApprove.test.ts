// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// T1.2 item 2: readActionQueue fills vin, fleet_id, action_kind, disclosure, tile_approvable.
// fleet becomes item.fleetId ?? ctx.fleetId ?? "—".
// tile_approvable follows isTileApprovable (true for approvable, false otherwise).
// Spec: .kiro/specs/2026-10-30-fi-queue-tile-approve D5.
// Red: readActionQueue does not yet fill these fields; fleet ignores item.fleetId.

import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com/" }));

import { authFetch } from "../../../../utils/authFetch";
import { readActionQueue } from "../fiApiSources";
import { QUEUE_AT, json, serveFi } from "./fiApiFixtures";

const mockFetch = vi.mocked(authFetch);
const ctx = (fleetId?: string) => ({ fleetId, signal: new AbortController().signal });

beforeEach(() => { mockFetch.mockReset(); });

// ─── fleet-health item fixture ────────────────────────────────────────────────

/** A minimal valid pending fleet-health item with all new fields populated. */
const fhItem = (overrides: Record<string, unknown> = {}) => ({
  findingId: "FH-TILE-001",
  agentId: "agent-fleet-health",
  findingKind: "fleet-health.booking",
  feature: "fleet-health",
  severity: "high",
  confidence: "high",
  headline: "Book service at Dealer Portland",
  detail: null,
  computedAt: QUEUE_AT,
  expiresAt: null,
  agentVersion: "1.0.0",
  vin: "MRD-VIN-TILE-001",
  fleetId: "flt-from-item",       // new API field (T2.1); absent from current QueueItem type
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
  operatorRequiredReason: "Grounding needs an operator.",
  disclosureTxt: "Stop driving now. This vehicle has a critical fault.",
  evidence: [],
  evidenceTotal: 0,
  queueStatus: "pending",
  statusReason: null,
  errorStatus: null,
  decision: null,
  ...overrides,
});

/** Minimal valid queue response wrapping the given items. */
const queueBodyWith = (items: unknown[]) => ({
  queueState: "data",
  checkedAt: QUEUE_AT,
  asOf: QUEUE_AT,
  fleetsChecked: 1,
  items,
  summary: {
    total: items.length,
    awaitingDecision: items.length,
    informational: 0,
    byStatus: { pending: items.length },
    byFeature: { "fleet-health": { total: items.length, awaitingDecision: items.length, informational: 0 } },
    pendingEstimatedValueUsd: null,
  },
  activity: [],
  activityTotal: 0,
  neverRan: [],
  agents: [],
});

// ─── field mapping (item 2) ───────────────────────────────────────────────────

describe("readActionQueue — new tile fields (item 2)", () => {
  it("maps vin from item.vin", async () => {
    serveFi(mockFetch as never, { "/actions": () => json(queueBodyWith([fhItem()])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // Red: current mapping does not fill vin.
    expect(r.data.items[0].vin).toBe("MRD-VIN-TILE-001");
  });

  it("maps fleet_id from item.fleetId", async () => {
    serveFi(mockFetch as never, { "/actions": () => json(queueBodyWith([fhItem()])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // Red: current mapping does not fill fleet_id.
    expect(r.data.items[0].fleet_id).toBe("flt-from-item");
  });

  it("maps action_kind from item.recommendedAction.actionKind", async () => {
    serveFi(mockFetch as never, { "/actions": () => json(queueBodyWith([fhItem()])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // Red: current mapping does not fill action_kind.
    expect(r.data.items[0].action_kind).toBe("ground_vehicle");
  });

  it("maps disclosure from item.disclosureTxt", async () => {
    serveFi(mockFetch as never, { "/actions": () => json(queueBodyWith([fhItem()])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // Red: current mapping does not fill disclosure.
    expect(r.data.items[0].disclosure).toBe("Stop driving now. This vehicle has a critical fault.");
  });

  it("sets tile_approvable true for a ground_vehicle fleet-health item", async () => {
    serveFi(mockFetch as never, { "/actions": () => json(queueBodyWith([fhItem()])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // Red: current mapping does not fill tile_approvable (isTileApprovable stub returns false).
    expect(r.data.items[0].tile_approvable).toBe(true);
  });

  it("sets tile_approvable false for a cost item", async () => {
    const costItem = fhItem({ feature: "cost", fleetId: undefined });
    serveFi(mockFetch as never, { "/actions": () => json(queueBodyWith([costItem])) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    // Red: current mapping does not fill tile_approvable.
    expect(r.data.items[0].tile_approvable).toBe(false);
  });
});

// ─── fleet field resolution ───────────────────────────────────────────────────

describe("readActionQueue — fleet field uses item.fleetId first (item 2)", () => {
  it("fleet comes from item.fleetId when present (overrides ctx.fleetId)", async () => {
    // item.fleetId = "flt-from-item"; ctx.fleetId = "flt-from-ctx"
    // Expected: fleet === "flt-from-item"  (item level has priority)
    serveFi(mockFetch as never, { "/actions": () => json(queueBodyWith([fhItem()])) });
    const r = await readActionQueue(ctx("flt-from-ctx"));
    if (r.state !== "data") throw new Error(r.reason);
    // Red: current code uses ctx.fleetId only ("flt-from-ctx", not "flt-from-item").
    expect(r.data.items[0].fleet).toBe("flt-from-item");
  });

  it("fleet falls back to ctx.fleetId when item has no fleetId", async () => {
    const itemNoFleet = fhItem({ fleetId: undefined });
    serveFi(mockFetch as never, { "/actions": () => json(queueBodyWith([itemNoFleet])) });
    const r = await readActionQueue(ctx("flt-from-ctx"));
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items[0].fleet).toBe("flt-from-ctx");
    // The tile reads fleet_id (review cycle 1 Warning): an older API under a selected fleet still names it.
    expect(r.data.items[0].fleet_id).toBe("flt-from-ctx");
  });

  it('fleet is "—" when neither item.fleetId nor ctx.fleetId is set', async () => {
    const itemNoFleet = fhItem({ fleetId: undefined });
    serveFi(mockFetch as never, { "/actions": () => json(queueBodyWith([itemNoFleet])) });
    const r = await readActionQueue(ctx());    // no ctx.fleetId
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items[0].fleet).toBe("—");
    expect(r.data.items[0].fleet_id).toBeNull();
  });
});
