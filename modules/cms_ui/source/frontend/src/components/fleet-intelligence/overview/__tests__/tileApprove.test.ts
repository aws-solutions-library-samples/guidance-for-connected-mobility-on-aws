// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// T1.2 item 1: isTileApprovable set equality on TILE_APPROVABLE_KINDS; per-kind rejection.
// T1.2 item 5: runTileApprovals runner (concurrency HWM, outcomes, never-rejects, hooks).
// withVin: both route shapes, encoding, null/undefined vin.
// Spec: .kiro/specs/2026-10-30-fi-queue-tile-approve D1/D4/D5.
// Red: TILE_APPROVABLE_KINDS stub is empty; isTileApprovable returns false;
//      runTileApprovals returns empty Map; withVin returns route unchanged.

import { describe, expect, it, vi } from "vitest";
import type { QueueItem as ApiQueueItem } from "../../action-queue/actionQueueApi";
import { QueueApiError } from "../../action-queue/actionQueueApi";
import { ACTION_KIND_LABELS, errorSentence } from "../../action-queue/labels";
import {
  isTileApprovable,
  runTileApprovals,
  TILE_APPROVABLE_KINDS,
  TILE_CONCURRENCY,
  withVin,
} from "../tileApprove";

// ─── fixtures ────────────────────────────────────────────────────────────────

const fleetHealthItem = (overrides: Partial<ApiQueueItem> = {}): ApiQueueItem => ({
  findingId: "FH-001",
  agentId: "agent-fleet-health",
  findingKind: "fleet-health.booking",
  feature: "fleet-health",
  severity: "high",
  confidence: "high",
  headline: "Book service at Dealer Portland",
  detail: null,
  computedAt: "2026-10-30T00:00:00Z",
  expiresAt: null,
  agentVersion: "1.0.0",
  vin: "MRD-VIN-001",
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
  disclosureTxt: "Stop driving immediately.",
  evidence: [],
  evidenceTotal: 0,
  queueStatus: "pending",
  statusReason: null,
  errorStatus: null,
  decision: null,
  ...overrides,
});

const bookFleetItem = (dealerId: string | null | undefined): ApiQueueItem =>
  fleetHealthItem({
    recommendedAction: {
      actionKind: "book_fleet_service",
      targetSystem: null,
      parameters: dealerId !== undefined ? { dealer_id: dealerId } : {},
      estimatedValueUsd: null,
      estimatedValueBasis: null,
    },
  });

// ─── TILE_APPROVABLE_KINDS ────────────────────────────────────────────────────

describe("TILE_APPROVABLE_KINDS (D1 set equality)", () => {
  it("is exactly {book_fleet_service, ground_vehicle}", () => {
    // Red: stub exports empty set.
    expect(TILE_APPROVABLE_KINDS).toEqual(
      new Set(["book_fleet_service", "ground_vehicle"]),
    );
  });

  it("TILE_CONCURRENCY is 4", () => {
    expect(TILE_CONCURRENCY).toBe(4);
  });
});

// ─── isTileApprovable — accepted cases ───────────────────────────────────────

describe("isTileApprovable — accepted kinds", () => {
  it("accepts ground_vehicle (pending, fleet-health, recommendedAction present)", () => {
    // Red: stub returns false.
    expect(isTileApprovable(fleetHealthItem())).toBe(true);
  });

  it("accepts book_fleet_service with a non-empty dealer_id string", () => {
    expect(isTileApprovable(bookFleetItem("dealer-portland"))).toBe(true);
  });
});

// ─── isTileApprovable — dealer_id variants ───────────────────────────────────

describe("isTileApprovable — dealer_id variants for book_fleet_service", () => {
  it("rejects dealer_id null", () => {
    expect(isTileApprovable(bookFleetItem(null))).toBe(false);
  });

  it('rejects dealer_id ""', () => {
    expect(isTileApprovable(bookFleetItem(""))).toBe(false);
  });

  it('rejects dealer_id "  " (whitespace-only)', () => {
    expect(isTileApprovable(bookFleetItem("  "))).toBe(false);
  });

  it("rejects missing dealer_id (no key in parameters)", () => {
    expect(isTileApprovable(bookFleetItem(undefined))).toBe(false);
  });
});

// ─── isTileApprovable — status/informational/no-action ───────────────────────

describe("isTileApprovable — status and informational flags", () => {
  it("rejects a decided item (queueStatus=approved)", () => {
    expect(isTileApprovable(fleetHealthItem({ queueStatus: "approved" }))).toBe(false);
  });

  it("rejects an informational item", () => {
    expect(isTileApprovable(fleetHealthItem({ informational: true }))).toBe(false);
  });

  it("rejects when recommendedAction is null", () => {
    expect(isTileApprovable(fleetHealthItem({ recommendedAction: null }))).toBe(false);
  });
});

// ─── isTileApprovable — non-fleet-health feature ─────────────────────────────

describe("isTileApprovable — non-fleet-health features", () => {
  for (const feature of ["cost", "rebalancing", "recall", "warranty", "health"] as const) {
    it(`rejects feature "${feature}" even with ground_vehicle`, () => {
      expect(isTileApprovable(fleetHealthItem({ feature }))).toBe(false);
    });
  }
});

// ─── isTileApprovable — other ACTION_KIND_LABELS kinds ───────────────────────

describe("isTileApprovable — every ACTION_KIND_LABELS kind outside the approvable set is rejected", () => {
  const nonApprovable = Object.keys(ACTION_KIND_LABELS).filter(
    (k) => k !== "book_fleet_service" && k !== "ground_vehicle",
  );

  for (const kind of nonApprovable) {
    it(`rejects ${kind}`, () => {
      const item = fleetHealthItem({
        recommendedAction: {
          actionKind: kind,
          targetSystem: null,
          parameters: {},
          estimatedValueUsd: null,
          estimatedValueBasis: null,
        },
      });
      expect(isTileApprovable(item)).toBe(false);
    });
  }
});

// ─── isTileApprovable — NEVER_AUTO_APPROVED kinds not in the tile set ─────────

describe("isTileApprovable — NEVER_AUTO_APPROVED kinds outside the approvable set are rejected", () => {
  // From fi_action_queue.py NEVER_AUTO_APPROVED — book_fleet_service/ground_vehicle tested above.
  const neverAuto = [
    "exempt_recall",
    "submit_warranty_claim",
    "complete_recall",
    "book_recall_service",
    "move_vehicles",
    "apply_cost_action",
  ];

  for (const kind of neverAuto) {
    it(`rejects ${kind}`, () => {
      const item = fleetHealthItem({
        recommendedAction: {
          actionKind: kind,
          targetSystem: null,
          parameters: {},
          estimatedValueUsd: null,
          estimatedValueBasis: null,
        },
      });
      expect(isTileApprovable(item)).toBe(false);
    });
  }
});

// ─── runTileApprovals (item 5) ────────────────────────────────────────────────

describe("runTileApprovals", () => {
  it("returns approved for each id when all calls resolve", async () => {
    const call = vi.fn(async () => ({}));
    // Red: stub returns empty Map.
    const outcomes = await runTileApprovals(["id-1", "id-2"], call);
    expect(outcomes.get("id-1")).toEqual({ status: "approved" });
    expect(outcomes.get("id-2")).toEqual({ status: "approved" });
  });

  it("calls each id exactly once", async () => {
    const call = vi.fn(async () => ({}));
    await runTileApprovals(["a", "b", "c"], call);
    // Red: stub never calls `call`.
    expect(call).toHaveBeenCalledTimes(3);
    expect(call).toHaveBeenCalledWith("a");
    expect(call).toHaveBeenCalledWith("b");
    expect(call).toHaveBeenCalledWith("c");
  });

  it("never rejects when a member fails", async () => {
    const call = vi.fn().mockRejectedValue(new Error("boom"));
    await expect(runTileApprovals(["x"], call)).resolves.toBeDefined();
  });

  it("uses errorSentence for a QueueApiError", async () => {
    const err = new QueueApiError(403, "fleet_not_in_scope");
    const call = vi.fn().mockRejectedValue(err);
    // Red: stub returns empty Map.
    const outcomes = await runTileApprovals(["q1"], call);
    expect(outcomes.get("q1")).toEqual({
      status: "failed",
      message: errorSentence("fleet_not_in_scope", 403),
    });
  });

  it('uses "The request didn\'t go through. Try again." for a non-QueueApiError', async () => {
    const call = vi.fn().mockRejectedValue(new Error("network timeout"));
    const outcomes = await runTileApprovals(["q2"], call);
    expect(outcomes.get("q2")).toEqual({
      status: "failed",
      message: "The request didn't go through. Try again.",
    });
  });

  it("keeps at most 4 calls in flight (HWM test with 9 ids)", async () => {
    let inFlight = 0;
    let hwm = 0;
    const holds: Array<() => void> = [];
    const call = vi.fn((_id: string) => {
      inFlight++;
      hwm = Math.max(hwm, inFlight);
      return new Promise<void>((resolve) => holds.push(() => { inFlight--; resolve(); }));
    });
    const ids = ["i1", "i2", "i3", "i4", "i5", "i6", "i7", "i8", "i9"];
    let settled = false;
    const run = runTileApprovals(ids, call, 4).then((m) => { settled = true; return m; });
    await new Promise<void>((r) => setTimeout(r, 0));
    // Red: the stub never calls `call`.
    expect(call, "4 start at once").toHaveBeenCalledTimes(4);
    for (let i = 0; i < 20 && !settled; i++) {
      holds.splice(0).forEach((release) => release());
      await new Promise<void>((r) => setTimeout(r, 0));
    }
    const outcomes = await run;
    expect(hwm).toBe(4);
    expect(call).toHaveBeenCalledTimes(9);
    expect(new Set(call.mock.calls.map((c) => c[0]))).toEqual(new Set(ids));
    expect(outcomes.size).toBe(9);
  });

  it("honours a smaller concurrency argument", async () => {
    let inFlight = 0;
    let hwm = 0;
    const call = vi.fn(async () => {
      inFlight++;
      hwm = Math.max(hwm, inFlight);
      await new Promise<void>((r) => setTimeout(r, 1));
      inFlight--;
    });
    await runTileApprovals(["a", "b", "c", "d", "e"], call, 2);
    expect(call).toHaveBeenCalledTimes(5);
    expect(hwm).toBe(2);
  });

  it("a failure in one batch does not stop later batches; each failed id keeps its own outcome", async () => {
    const call = vi.fn(async (id: string) => {
      if (id === "b" || id === "f") throw new QueueApiError(409, "already_decided");
    });
    const outcomes = await runTileApprovals(["a", "b", "c", "d", "e", "f"], call);
    expect(call).toHaveBeenCalledTimes(6);
    expect(outcomes.get("b")).toEqual({ status: "failed", message: errorSentence("already_decided", 409) });
    expect(outcomes.get("f")).toEqual({ status: "failed", message: errorSentence("already_decided", 409) });
    for (const id of ["a", "c", "d", "e"]) expect(outcomes.get(id)).toEqual({ status: "approved" });
  });

  it("calls onRunning before any call in the first batch settles", async () => {
    const onRunning = vi.fn();
    const call = vi.fn(async () => ({}));
    const run = runTileApprovals(["a", "b"], call, 4, { onRunning });
    await new Promise<void>((r) => setTimeout(r, 0));
    // Red: stub never calls onRunning.
    expect(onRunning).toHaveBeenCalledTimes(1);
    await run;
  });

  it("calls onOutcome for each settled id", async () => {
    const onOutcome = vi.fn();
    const call = vi.fn(async () => ({}));
    await runTileApprovals(["p", "q"], call, 4, { onOutcome });
    // Red: stub never calls onOutcome.
    expect(onOutcome).toHaveBeenCalledTimes(2);
    expect(onOutcome).toHaveBeenCalledWith("p", { status: "approved" });
    expect(onOutcome).toHaveBeenCalledWith("q", { status: "approved" });
  });

  it("a call that throws synchronously is that member's failure; the run still resolves", async () => {
    const call = vi.fn((id: string): Promise<unknown> => {
      if (id === "boom") throw new QueueApiError(400, "invalid_request");
      return Promise.resolve({});
    });
    const outcomes = await runTileApprovals(["ok", "boom", "ok2"], call);
    expect(outcomes.get("boom")).toEqual({ status: "failed", message: errorSentence("invalid_request", 400) });
    expect(outcomes.get("ok")).toEqual({ status: "approved" });
    expect(outcomes.get("ok2")).toEqual({ status: "approved" });
  });

  it("returns an empty Map without calling call when ids is empty", async () => {
    const call = vi.fn();
    const outcomes = await runTileApprovals([], call);
    expect(outcomes.size).toBe(0);
    expect(call).not.toHaveBeenCalled();
  });
});

// ─── withVin ─────────────────────────────────────────────────────────────────

describe("withVin", () => {
  it("appends ?vin=X to a route with no query string", () => {
    // Red: stub returns route unchanged.
    expect(withVin("/a", "X")).toBe("/a?vin=X");
  });

  it("appends &vin=X when the route already has a query string", () => {
    expect(withVin("/a?tab=t", "X")).toBe("/a?tab=t&vin=X");
  });

  it("percent-encodes special characters in the VIN", () => {
    expect(withVin("/a", "1JK/AB")).toBe("/a?vin=1JK%2FAB");
  });

  it("returns route unchanged when vin is null", () => {
    expect(withVin("/a", null)).toBe("/a");
  });

  it("returns route unchanged when vin is undefined", () => {
    expect(withVin("/a", undefined)).toBe("/a");
  });
});
