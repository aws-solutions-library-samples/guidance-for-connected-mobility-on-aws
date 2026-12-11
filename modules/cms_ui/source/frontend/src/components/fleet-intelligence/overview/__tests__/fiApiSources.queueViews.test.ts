// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Stage B: request shapes and count rules for the overview's /actions calls.
// Design: brief.md D3-D7; issue 2026-10-24-fi-queue-incomplete-carshare.
// Mutations B1-B4: mutants-frontend.md.

import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com/" }));

import { authFetch } from "../../../../utils/authFetch";
import type { QueueSummary } from "../../action-queue/actionQueueApi";
import {
  countsFromSummary,
  readActionQueue,
  readActivity,
  readCost,
  readRecalls,
  readUtilization,
  readWarranty,
} from "../fiApiSources";
import {
  QUEUE_AT,
  cpmBody,
  gapsBody,
  json,
  outliersBody,
  queueBody,
  queueBodyWarranty,
  recallsBody,
  serveFi,
  utilizationBody7,
  warrantySummaryBody,
} from "./fiApiFixtures";

const mockFetch = vi.mocked(authFetch);
const serve = (handlers: Parameters<typeof serveFi>[1]) => serveFi(mockFetch as never, handlers);
const ctx = (fleetId?: string) => ({ fleetId, signal: new AbortController().signal });
/** ctx with one rental fleet in the list — readUtilization takes the direct-fleet path. */
const ctxRental = (fleetId: string) => ({
  fleetId,
  signal: new AbortController().signal,
  fleets: [{ id: fleetId, name: "Rental Fleet", fleetType: "rental" }],
});
const urls = () => mockFetch.mock.calls.map((c) => new URL(String(c[0])));
/** The first call that ends with /actions (not /cost-actions). */
const actionsUrl = () => urls().find((u) => u.pathname.endsWith("/actions"))!;
/** Every query param of a URL, sorted: an extra or missing param changes it. */
const exactQuery = (u: URL) => [...u.searchParams].sort();

beforeEach(() => { mockFetch.mockReset(); });

// ─── /actions query params per tile (D4) ─────────────────────────────────────

describe("request shapes — /actions query params per tile (D4)", () => {
  it("Cost tile sends feature=cost&view=summary (B1 mutation guard)", async () => {
    serve({
      "/cpm": () => json(cpmBody()),
      "/cpm/outliers": () => json(outliersBody()),
      "/actions": () => json(queueBody()),
      "/cost-actions": () => json({ data: [] }),
    });
    await readCost(ctx());
    const u = actionsUrl();
    // Exactly these params, nothing else (review cycle 1 W3).
    expect(exactQuery(u)).toEqual([["feature", "cost"], ["view", "summary"]]);
    expect(u.searchParams.get("feature")).toBe("cost");
    expect(u.searchParams.get("view")).toBe("summary");
  });

  it("Cost tile: fleetId appended alongside feature and view (B1 guard)", async () => {
    serve({
      "/cpm": () => json(cpmBody()),
      "/cpm/outliers": () => json(outliersBody()),
      "/actions": () => json(queueBody()),
      "/cost-actions": () => json({ data: [] }),
    });
    await readCost(ctx("flt-1"));
    const u = actionsUrl();
    // Exactly these params, nothing else (review cycle 1 W3).
    expect(exactQuery(u)).toEqual([["feature", "cost"], ["fleetId", "flt-1"], ["view", "summary"]]);
    expect(u.searchParams.get("feature")).toBe("cost");
    expect(u.searchParams.get("view")).toBe("summary");
    expect(u.searchParams.get("fleetId")).toBe("flt-1");
  });

  it("Recalls tile sends feature=recall&view=summary", async () => {
    serve({
      "/recalls": () => json(recallsBody()),
      "/actions": () => json(queueBody()),
    });
    await readRecalls(ctx());
    const u = actionsUrl();
    // Exactly these params, nothing else (review cycle 1 W3).
    expect(exactQuery(u)).toEqual([["feature", "recall"], ["view", "summary"]]);
    expect(u.searchParams.get("feature")).toBe("recall");
    expect(u.searchParams.get("view")).toBe("summary");
  });

  it("Warranty tile sends feature=warranty&view=summary", async () => {
    serve({
      "/warranty/summary": () => json(warrantySummaryBody()),
      "/actions": () => json(queueBodyWarranty()),
    });
    await readWarranty(ctx());
    const u = actionsUrl();
    // Exactly these params, nothing else (review cycle 1 W3).
    expect(exactQuery(u)).toEqual([["feature", "warranty"], ["view", "summary"]]);
    expect(u.searchParams.get("feature")).toBe("warranty");
    expect(u.searchParams.get("view")).toBe("summary");
  });

  it("Activity tile sends view=activity, limit=10 and no feature param", async () => {
    serve({ "/actions": () => json(queueBody()) });
    await readActivity(ctx());
    const u = actionsUrl();
    // Exactly these params, sorted, nothing else (review cycle 1 W3; limit=10 added spec 2026-10-29 D3).
    expect(exactQuery(u)).toEqual([["limit", "10"], ["view", "activity"]]);
    expect(u.searchParams.get("view")).toBe("activity");
    expect(u.searchParams.get("limit")).toBe("10");
    expect(u.searchParams.has("feature")).toBe(false);
  });

  it("Action Queue tile sends view=top and no feature param", async () => {
    serve({ "/actions": () => json(queueBody()) });
    await readActionQueue(ctx());
    const u = actionsUrl();
    // Exactly these params, nothing else (review cycle 1 W3).
    expect(exactQuery(u)).toEqual([["view", "top"]]);
    expect(u.searchParams.get("view")).toBe("top");
    expect(u.searchParams.has("feature")).toBe(false);
  });

  it("Action Queue tile: fleetId appended when context has one", async () => {
    serve({ "/actions": () => json(queueBody()) });
    await readActionQueue(ctx("flt-2"));
    const u = actionsUrl();
    // Exactly these params, nothing else (review cycle 1 W3).
    expect(exactQuery(u)).toEqual([["fleetId", "flt-2"], ["view", "top"]]);
    expect(u.searchParams.get("view")).toBe("top");
    expect(u.searchParams.get("fleetId")).toBe("flt-2");
  });

  it("Utilization tile (rental fleet) sends feature=rebalancing&view=summary", async () => {
    serve({
      "/utilization": () => json(utilizationBody7()),
      "/gaps": () => json(gapsBody()),
      "/actions": () => json(queueBody()),
    });
    await readUtilization(ctxRental("flt-rental"));
    const u = actionsUrl();
    // Exactly these params, nothing else (review cycle 1 W3).
    expect(exactQuery(u)).toEqual([["feature", "rebalancing"], ["fleetId", "flt-rental"], ["view", "summary"]]);
    expect(u.searchParams.get("feature")).toBe("rebalancing");
    expect(u.searchParams.get("view")).toBe("summary");
  });
});

// ─── agent_never_ran and unavailable awaiting counts (D5) ────────────────────

describe("agent_never_ran and unavailable awaiting counts (D5)", () => {
  /** Minimal /actions body for getJson-based tiles — only queueState and byFeature needed. */
  const neverRan = (feature: string) => ({
    queueState: "agent_never_ran",
    summary: { byFeature: { [feature]: { total: 0, awaitingDecision: 0, informational: 0 } } },
  });
  const unavailableBody = (feature: string) => ({
    queueState: "unavailable",
    summary: { byFeature: { [feature]: { total: 0, awaitingDecision: 0, informational: 0 } } },
  });

  it("Cost: agent_never_ran → awaiting_decision=0 (B2 mutation guard)", async () => {
    serve({
      "/cpm": () => json(cpmBody()),
      "/cpm/outliers": () => json(outliersBody()),
      "/actions": () => json(neverRan("cost")),
      "/cost-actions": () => json({ data: [] }),
    });
    const r = await readCost(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.awaiting_decision).toBe(0);
  });

  it("Cost: unavailable → awaiting_decision=null (B2 guard)", async () => {
    serve({
      "/cpm": () => json(cpmBody()),
      "/cpm/outliers": () => json(outliersBody()),
      "/actions": () => json(unavailableBody("cost")),
      "/cost-actions": () => json({ data: [] }),
    });
    const r = await readCost(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.awaiting_decision).toBeNull();
  });

  it("Recalls: agent_never_ran → awaiting_decision=0 (B2 guard)", async () => {
    serve({
      "/recalls": () => json(recallsBody()),
      "/actions": () => json(neverRan("recall")),
    });
    const r = await readRecalls(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.awaiting_decision).toBe(0);
  });

  it("Recalls: unavailable → awaiting_decision=null", async () => {
    serve({
      "/recalls": () => json(recallsBody()),
      "/actions": () => json(unavailableBody("recall")),
    });
    const r = await readRecalls(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.awaiting_decision).toBeNull();
  });

  it("Warranty: agent_never_ran → awaiting_decision=0, recoverable_usd=0 (B2 guard)", async () => {
    // No warranty key in byFeature → recoverable_usd falls through to 0 ("no entry" rule)
    serve({
      "/warranty/summary": () => json(warrantySummaryBody()),
      "/actions": () => json(neverRan("recall")),
    });
    const r = await readWarranty(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.awaiting_decision).toBe(0);
    expect(r.data.recoverable_usd).toBe(0);
  });

  it("Warranty: unavailable → awaiting_decision=null, recoverable_usd=null (B2 guard)", async () => {
    serve({
      "/warranty/summary": () => json(warrantySummaryBody()),
      "/actions": () => json(unavailableBody("warranty")),
    });
    const r = await readWarranty(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.awaiting_decision).toBeNull();
    expect(r.data.recoverable_usd).toBeNull();
  });

  it("Utilization (rental): agent_never_ran → awaiting_decision=0 (B2 guard)", async () => {
    serve({
      "/utilization": () => json(utilizationBody7()),
      "/gaps": () => json(gapsBody()),
      "/actions": () => json(neverRan("rebalancing")),
    });
    const r = await readUtilization(ctxRental("flt-rental"));
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.awaiting_decision).toBe(0);
  });

  it("Utilization (rental): unavailable → awaiting_decision=null", async () => {
    serve({
      "/utilization": () => json(utilizationBody7()),
      "/gaps": () => json(gapsBody()),
      "/actions": () => json(unavailableBody("rebalancing")),
    });
    const r = await readUtilization(ctxRental("flt-rental"));
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.awaiting_decision).toBeNull();
  });
});

// ─── warrantyRecoverableUsd (summary breakdown path, D3/D7) ──────────────────

describe("warrantyRecoverableUsd via readWarranty (D3/D7)", () => {
  /**
   * Build a minimal /actions body with a warranty summary breakdown.
   * `informational` lives on the feature entry (byFeature.warranty.informational = w.informational).
   */
  const warrantyActions = (opts: {
    byPriority: Record<string, { count: number; valueUsd: number }>;
    unvalued?: number;
    informational?: number;
    awaitingDecision?: number;
  }) => ({
    queueState: "data",
    asOf: QUEUE_AT,
    checkedAt: QUEUE_AT,
    items: [],
    activity: [],
    activityTotal: 0,
    neverRan: [],
    agents: [],
    summary: {
      total: 0,
      awaitingDecision: opts.awaitingDecision ?? 0,
      informational: 0,
      byStatus: {},
      byFeature: {
        warranty: {
          total: 0,
          awaitingDecision: opts.awaitingDecision ?? 0,
          informational: opts.informational ?? 0,   // w.informational in warrantyRecoverableUsd
          awaiting: {
            byPriority: opts.byPriority,
            operatorRequired: 0,
            positiveValueUsd: 0,
            unvalued: opts.unvalued ?? 0,
            agentIds: [],
          },
        },
      },
      pendingEstimatedValueUsd: null,
    },
  });

  it("B3 guard: null when informational > 0, even with non-empty byPriority", async () => {
    serve({
      "/warranty/summary": () => json(warrantySummaryBody()),
      "/actions": () => json(warrantyActions({
        byPriority: { medium: { count: 1, valueUsd: 180 } },
        awaitingDecision: 1,
        informational: 1,   // must produce null
      })),
    });
    const r = await readWarranty(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.recoverable_usd).toBeNull();
  });

  it("null when awaiting.unvalued > 0", async () => {
    serve({
      "/warranty/summary": () => json(warrantySummaryBody()),
      "/actions": () => json(warrantyActions({
        byPriority: { medium: { count: 1, valueUsd: 180 } },
        awaitingDecision: 1,
        unvalued: 1,
      })),
    });
    const r = await readWarranty(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.recoverable_usd).toBeNull();
  });

  it("sums byPriority[*].valueUsd including a negative value", async () => {
    serve({
      "/warranty/summary": () => json(warrantySummaryBody()),
      "/actions": () => json(warrantyActions({
        byPriority: { medium: { count: 2, valueUsd: 200 }, low: { count: 1, valueUsd: -50 } },
        awaitingDecision: 3,
      })),
    });
    const r = await readWarranty(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.recoverable_usd).toBe(150);
  });

  it("0 when no warranty entry in byFeature (agent ran, nothing pending)", async () => {
    const noWarranty = {
      queueState: "data",
      asOf: QUEUE_AT,
      checkedAt: QUEUE_AT,
      items: [],
      activity: [],
      activityTotal: 0,
      neverRan: [],
      agents: [],
      summary: {
        total: 0,
        awaitingDecision: 0,
        informational: 0,
        byStatus: {},
        byFeature: { recall: { total: 0, awaitingDecision: 0, informational: 0 } },
        pendingEstimatedValueUsd: null,
      },
    };
    serve({
      "/warranty/summary": () => json(warrantySummaryBody()),
      "/actions": () => json(noWarranty),
    });
    const r = await readWarranty(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.recoverable_usd).toBe(0);
  });

  it("falls back to items when awaiting is absent (old main_api, D7)", async () => {
    // warranty entry present but NO awaiting field → warrantyRecoverableUsd uses items
    const itemsFallback = {
      queueState: "data",
      asOf: QUEUE_AT,
      checkedAt: QUEUE_AT,
      items: [
        {
          findingId: "W-01",
          feature: "warranty",
          queueStatus: "pending",
          recommendedAction: { estimatedValueUsd: 120 },
        },
      ],
      activity: [],
      activityTotal: 0,
      neverRan: [],
      agents: [],
      summary: {
        total: 1,
        awaitingDecision: 1,
        informational: 0,
        byStatus: {},
        byFeature: { warranty: { total: 1, awaitingDecision: 1, informational: 0 } },  // no awaiting
        pendingEstimatedValueUsd: 120,
      },
    };
    serve({
      "/warranty/summary": () => json(warrantySummaryBody()),
      "/actions": () => json(itemsFallback),
    });
    const r = await readWarranty(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.recoverable_usd).toBe(120);
  });
});

// ─── countsFromSummary (D3/D6) ────────────────────────────────────────────────

describe("countsFromSummary (D3/D6)", () => {
  const validAwaiting = {
    byPriority: { critical: { count: 1, valueUsd: 100 } },
    operatorRequired: 0,
    positiveValueUsd: 100,
    unvalued: 0,
    agentIds: ["agent-cost"],
  };
  const validCostEntry = {
    total: 1,
    awaitingDecision: 1,
    informational: 0,
    awaiting: validAwaiting,
  };

  const toSummary = (byFeature: Record<string, unknown>): QueueSummary =>
    ({
      total: 0,
      awaitingDecision: 0,
      informational: 0,
      byStatus: {},
      pendingEstimatedValueUsd: null,
      byFeature,
    } as unknown as QueueSummary);

  const labels = new Map([["agent-cost", "Cost Agent"], ["agent-rebal", "Rebalancing Agent"]]);

  it("savings add cost and rebalancing; recall counts toward Pending and its priority group, not savings or recovery (review cycle 1 W2)", () => {
    const aw = (byPriority: Record<string, unknown>, operatorRequired: number, positiveValueUsd: number) =>
      ({ byPriority, operatorRequired, positiveValueUsd, unvalued: 0, agentIds: [] });
    const summary = toSummary({
        cost: { total: 2, awaitingDecision: 2, informational: 0, awaiting: aw({ high: { count: 2, valueUsd: 30 } }, 0, 30) },
        rebalancing: { total: 1, awaitingDecision: 1, informational: 0, awaiting: aw({ medium: { count: 1, valueUsd: 7.5 } }, 0, 7.5) },
        recall: { total: 1, awaitingDecision: 1, informational: 0, awaiting: aw({ critical: { count: 1, valueUsd: 99 } }, 0, 99) },
        warranty: { total: 1, awaitingDecision: 1, informational: 0, awaiting: aw({ low: { count: 1, valueUsd: 4 } }, 0, 4) },
    });
    const c = countsFromSummary(summary, new Map());
    expect(c).toBeDefined();
    expect(c!.pending).toBe(5);
    expect(c!.savings_usd).toBe(37.5);
    expect(c!.recovery_usd).toBe(4);
    expect(c!.by_priority.Critical).toEqual({ count: 1, value_usd: 99 });
    // Per feature, for the tile's per-screen counts (user, 2026-10-29).
    expect(c!.by_feature).toEqual({ cost: 2, rebalancing: 1, recall: 1, warranty: 1 });
  });

  it("features outside the overview's set (e.g. other) are silently ignored", () => {
    const summary = toSummary({
      cost: validCostEntry,
      other: {
        total: 5,
        awaitingDecision: 5,
        informational: 0,
        awaiting: {
          byPriority: { critical: { count: 5, valueUsd: 500 } },
          operatorRequired: 3,
          positiveValueUsd: 500,
          unvalued: 0,
          agentIds: ["other-agent"],
        },
      },
    });
    const counts = countsFromSummary(summary, labels);
    expect(counts).toBeDefined();
    expect(counts!.pending).toBe(1);        // cost only; other's 5 ignored
    expect(counts!.savings_usd).toBe(100);  // cost's positiveValueUsd only
    expect(counts!.needs_you).toBe(0);      // other's operatorRequired=3 ignored
  });

  it("B4 guard: breakdown whose counts don't sum to awaitingDecision throws", () => {
    const summary = toSummary({
      cost: {
        ...validCostEntry,
        awaitingDecision: 3,   // claims 3
        awaiting: {
          ...validAwaiting,
          byPriority: { critical: { count: 2, valueUsd: 200 } },  // 2 ≠ 3
        },
      },
    });
    expect(() => countsFromSummary(summary, labels)).toThrow();
  });

  it("priority key 'constructor' or 'urgent' makes the breakdown invalid (B4 guard)", () => {
    for (const badKey of ["constructor", "urgent", "p0"]) {
      const summary = toSummary({
        cost: {
          ...validCostEntry,
          awaitingDecision: 1,
          awaiting: {
            ...validAwaiting,
            byPriority: { [badKey]: { count: 1, valueUsd: 100 } },
          },
        },
      });
      expect(() => countsFromSummary(summary, labels), `key '${badKey}'`).toThrow();
    }
  });

  it("string count makes the breakdown invalid (B4 guard)", () => {
    const summary = toSummary({
      cost: {
        ...validCostEntry,
        awaiting: {
          ...validAwaiting,
          // eslint-disable-next-line @typescript-eslint/no-explicit-any
          byPriority: { critical: { count: "1" as any, valueUsd: 100 } },
        },
      },
    });
    expect(() => countsFromSummary(summary, labels)).toThrow();
  });

  it("non-array agentIds makes the breakdown invalid", () => {
    const summary = toSummary({
      cost: {
        ...validCostEntry,
        awaiting: {
          ...validAwaiting,
          // eslint-disable-next-line @typescript-eslint/no-explicit-any
          agentIds: "agent-cost" as any,
        },
      },
    });
    expect(() => countsFromSummary(summary, labels)).toThrow();
  });

  it("two ids with the same label count once; null id counts as one agent", () => {
    // agent-1 and agent-2 → both "Cost Agent" → 1 unique label
    // null → id ?? "" = "" → labels.get("") = undefined → id ?? "" = "" → adds ""
    // total = 2 distinct entries in the agents set
    const agentLabels = new Map([["agent-1", "Cost Agent"], ["agent-2", "Cost Agent"]]);
    const summary = toSummary({
      cost: {
        total: 3,
        awaitingDecision: 3,
        informational: 0,
        awaiting: {
          byPriority: { critical: { count: 3, valueUsd: 300 } },
          operatorRequired: 0,
          positiveValueUsd: 300,
          unvalued: 0,
          agentIds: ["agent-1", "agent-2", null],
        },
      },
    });
    const counts = countsFromSummary(summary, agentLabels);
    expect(counts).toBeDefined();
    expect(counts!.agents).toBe(2);  // "Cost Agent" + ""
  });
});
