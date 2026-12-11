// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The Fleet Intelligence API readers behind the Cost, Lifecycle, Action Queue and
// Activity tiles (spec 2026-10-01-fi-overview-dashboard § Phase 2;
// queue/activity: 2026-10-02-fi-action-queue-stage-a Group 5). Fixtures: fiApiFixtures.ts.

import { readFileSync } from "fs";
import { resolve } from "path";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com/" }));

import { authFetch } from "../../../../utils/authFetch";
import contract from "../../../recall-warranty/recallApiContract.json";
import {
  AGENT_NEVER_RAN_REASON,
  COST_PERIOD_LABEL,
  FI_COST_WINDOW_MONTHS,
  NOT_AUTHORIZED_REASON,
  NO_FLEETS_REASON,
  QUEUE_UNAVAILABLE_REASON,
  readActionQueue,
  readActivity,
  readCost,
  readLifecycle,
  readRecalls,
  readWarranty,
  UNEXPECTED_SHAPE_REASON,
} from "../fiApiSources";
import { SOURCE_FAILED_REASON } from "../tileContract";
import { FEATURE_ROUTE } from "../overviewTypes";
import {
  CPM_AT,
  cpmBody,
  FLEET_CPM,
  json,
  lifecycleBody,
  LIFECYCLE_AT,
  OUTLIERS_AT,
  outliersBody,
  QUEUE_AT,
  queueBody,
  queueBodyMixed,
  queueBodyWarranty,
  queueBodyWarrantyNullValue,
  RECALLS_AT,
  recallsBody,
  WARRANTY_AT,
  warrantySummaryBody,
  serveFi,
} from "./fiApiFixtures";

const mockFetch = vi.mocked(authFetch);
const serve = (handlers: Parameters<typeof serveFi>[1]) => serveFi(mockFetch as never, handlers);

const ctx = (fleetId?: string) => ({ fleetId, signal: new AbortController().signal });
const urls = () => mockFetch.mock.calls.map((c) => new URL(String(c[0])));

beforeEach(() => {
  mockFetch.mockReset();
});

describe("readCost", () => {
  it("computes the weighted fleet cost per mile and takes the older computedAt as as_of", async () => {
    serve({ "/cpm": () => json(cpmBody()), "/cpm/outliers": () => json(outliersBody()) });
    const r = await readCost(ctx());
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    expect(r.as_of).toBe(OUTLIERS_AT); // older of the two
    expect(r.data.cost_per_mile).toBeCloseTo(FLEET_CPM, 10);
    // Stated against the mean the API picked it by (2.000 / 1.250 - 1 = +60%), so a listed outlier
    // always reads at least +50%; not against the weighted headline (2.000 / 1.400 - 1 = +42.9%).
    expect(r.data.outliers).toEqual([
      { vin: "VEH-B", model: null, fleet: null, cost_per_mile: 2, deviation_pct: expect.closeTo(60, 9), ratio_cohort: 1.6 },
    ]);
    expect(r.data.period_label).toBe(COST_PERIOD_LABEL);
  });

  it("states the period the API's FI_WINDOW_MONTHS covers, pinned to ui_stack.py", () => {
    // __tests__ is nine levels below the repo root.
    const stack = readFileSync(resolve(__dirname, "../../../../../../../../../deployment/stacks/ui_stack.py"), "utf8");
    const m = /'FI_WINDOW_MONTHS':\s*'(\d+)'/.exec(stack);
    expect(m, "FI_WINDOW_MONTHS not found in ui_stack.py").not.toBeNull();
    expect(Number(m![1])).toBe(FI_COST_WINDOW_MONTHS);
    expect(COST_PERIOD_LABEL).toBe(`Last ${FI_COST_WINDOW_MONTHS} months`);
  });

  it("takes /cpm's computedAt when it is the older one", async () => {
    serve({
      "/cpm": () => json(cpmBody("2026-10-01T23:00:00Z")),
      "/cpm/outliers": () => json(outliersBody("2026-10-02T03:00:00Z")),
    });
    const r = await readCost(ctx());
    expect(r.state === "data" && r.as_of).toBe("2026-10-01T23:00:00Z");
  });

  it("leaves every field the API doesn't provide null, never 0 or a made-up value", async () => {
    // /actions is served here so awaiting_decision populates to null (no byFeature.cost).
    serve({ "/cpm": () => json(cpmBody()), "/cpm/outliers": () => json(outliersBody()), "/actions": () => json({}) });
    const r = await readCost(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.tco_this_month_usd).toBeNull();
    expect(r.data.baseline_cost_per_mile).toBeNull();
    expect(r.data.awaiting_decision).toBeNull();  // /actions body has no byFeature.cost
    expect(r.data.weekly_cost_per_mile).toBeUndefined();
  });

  it("populates awaiting_decision from the queue's cost feature count (G6-D8)", async () => {
    serve({
      "/cpm": () => json(cpmBody()),
      "/cpm/outliers": () => json(outliersBody()),
      "/actions": () => json(queueBody()),  // queueBody has byFeature.cost.awaitingDecision = 1
    });
    const r = await readCost(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.awaiting_decision).toBe(1);
  });

  it("/actions failing leaves awaiting_decision null without making the tile unavailable", async () => {
    serve({ "/cpm": () => json(cpmBody()), "/cpm/outliers": () => json(outliersBody()) });
    // /actions rejects (not in serve map).
    const r = await readCost(ctx());
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    expect(r.data.awaiting_decision).toBeNull();
    expect(r.data.cost_per_mile).toBeCloseTo(FLEET_CPM, 10);  // tile still usable
  });

  it("sends no fleetId for all fleets, and the selected fleet to all four routes otherwise", async () => {
    serve({ "/cpm": () => json(cpmBody()), "/cpm/outliers": () => json(outliersBody()), "/actions": () => json(queueBody()), "/cost-actions": () => json({ data: [] }) });
    await readCost(ctx());
    for (const u of urls()) expect(u.searchParams.has("fleetId"), u.pathname).toBe(false);
    expect(urls().find((u) => u.pathname.endsWith("/cpm"))!.searchParams.get("groupBy")).toBe("vehicle");

    mockFetch.mockClear();
    await readCost(ctx("flt meridian&x=1"));
    expect(urls().map((u) => u.pathname).sort()).toEqual([
      "/api/v1/fleet-intelligence/actions",
      "/api/v1/fleet-intelligence/cost-actions",
      "/api/v1/fleet-intelligence/cpm",
      "/api/v1/fleet-intelligence/cpm/outliers",
    ]);
    for (const u of urls()) expect(u.searchParams.get("fleetId"), u.pathname).toBe("flt meridian&x=1");
    for (const u of urls()) expect(u.searchParams.has("x"), u.pathname).toBe(false);
  });

  it("passes the tile's abort signal to every request", async () => {
    serve({ "/cpm": () => json(cpmBody()), "/cpm/outliers": () => json(outliersBody()), "/actions": () => json(queueBody()), "/cost-actions": () => json({ data: [] }) });
    const c = ctx();
    await readCost(c);
    for (const call of mockFetch.mock.calls) expect(call[1]?.signal).toBe(c.signal);
  });

  it("populates recorded_actions from /cost-actions data length (G6-D8)", async () => {
    serve({
      "/cpm": () => json(cpmBody()),
      "/cpm/outliers": () => json(outliersBody()),
      "/actions": () => json(queueBody()),
      "/cost-actions": () => json({ data: [{ recordId: "ca-1" }, { recordId: "ca-2" }] }),
    });
    const r = await readCost(ctx());
    if (r.state !== "data") throw new Error("expected data");
    expect(r.data.recorded_actions).toBe(2);
  });

  it("/cost-actions failing leaves recorded_actions null without making the tile unavailable", async () => {
    serve({ "/cpm": () => json(cpmBody()), "/cpm/outliers": () => json(outliersBody()), "/actions": () => json(queueBody()) });
    // /cost-actions rejects (not in serve map)
    const r = await readCost(ctx());
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    expect(r.data.recorded_actions).toBeNull();
  });

  // ─── W3 guard (F_capped_ignored / F_capped_not_rendered) ─────────────────────
  // W3: truncated: true on /cost-actions → recorded_actions_capped = true so
  // the overview shows "≥200" not "200". Both mutants fail this test.
  it("W3: truncated: true on /cost-actions → recorded_actions_capped true", async () => {
    serve({
      "/cpm": () => json(cpmBody()),
      "/cpm/outliers": () => json(outliersBody()),
      "/actions": () => json(queueBody()),
      "/cost-actions": () =>
        json({ data: Array.from({ length: 200 }, (_, i) => ({ recordId: `ca-${i}` })), truncated: true }),
    });
    const r = await readCost(ctx());
    if (r.state !== "data") throw new Error("expected data");
    expect(r.data.recorded_actions).toBe(200);
    expect(r.data.recorded_actions_capped).toBe(true);
  });

  it("W3: truncated: false → recorded_actions_capped falsy", async () => {
    serve({
      "/cpm": () => json(cpmBody()),
      "/cpm/outliers": () => json(outliersBody()),
      "/cost-actions": () => json({ data: [{ recordId: "ca-1" }], truncated: false }),
    });
    const r = await readCost(ctx());
    if (r.state !== "data") throw new Error("expected data");
    expect(r.data.recorded_actions).toBe(1);
    // falsy (undefined or false) means not capped.
    expect(r.data.recorded_actions_capped).toBeFalsy();
  });

  // ─── M4 guard ────────────────────────────────────────────────────────────────
  // M4 mutant: reads summary.awaitingDecision (all features) instead of
  // summary.byFeature.cost.awaitingDecision (cost only). Passes when the
  // queue has nothing but cost items (the two values are equal). This test
  // adds a non-cost pending item so the totals diverge.
  it("M4: awaiting_decision reads byFeature.cost, not the all-feature total", async () => {
    serve({
      "/cpm": () => json(cpmBody()),
      "/cpm/outliers": () => json(outliersBody()),
      "/actions": () => json(queueBodyMixed()),  // 2 total, 1 cost
    });
    const r = await readCost(ctx());
    if (r.state !== "data") throw new Error("expected data");
    // Only cost items count; the rebalancing item must not be included.
    expect(r.data.awaiting_decision).toBe(1);
  });

  // ─── M5 guard ────────────────────────────────────────────────────────────────
  // M5 mutant: returns 0 instead of null for a 200 /cost-actions body with no
  // readable data. Currently passes because the only failure test rejects the
  // request outright; no test sends a 200 body without data.
  it("M5: a 200 /cost-actions body without a data array → recorded_actions null, not 0", async () => {
    serve({
      "/cpm": () => json(cpmBody()),
      "/cpm/outliers": () => json(outliersBody()),
      // Valid 200 but no data field.
      "/cost-actions": () => json({ truncated: false }),
    });
    const r = await readCost(ctx());
    if (r.state !== "data") throw new Error("expected data");
    expect(r.data.recorded_actions).toBeNull();
  });

  // ─── W3 guard ────────────────────────────────────────────────────────────────
  // "In the Action Queue" is 0 when the queue ran but has no cost items,
  // not null (which would show "Unavailable").
  it("W3: awaiting_decision is 0 when byFeature exists but has no cost key", async () => {
    serve({
      "/cpm": () => json(cpmBody()),
      "/cpm/outliers": () => json(outliersBody()),
      // Queue ran but only has rebalancing items; no cost key in byFeature.
      "/actions": () => json({
        ...queueBody(),
        summary: {
          total: 1, awaitingDecision: 1, informational: 0,
          byStatus: { pending: 1 },
          byFeature: { rebalancing: { total: 1, awaitingDecision: 1, informational: 0 } },
          pendingEstimatedValueUsd: null,
        },
      }),
    });
    const r = await readCost(ctx());
    if (r.state !== "data") throw new Error("expected data");
    // 0 = "no cost items" (a real zero), not null = "couldn't read the queue".
    expect(r.data.awaiting_decision).toBe(0);
  });

  it("an empty read is empty (no cost per mile), not unavailable", async () => {
    serve({
      "/cpm": () => json({ ...cpmBody(), data: [] }),
      "/cpm/outliers": () => json({ ...outliersBody(), fleetMeanCpm: 0, threshold: 0, data: [] }),
      "/actions": () => json(queueBody()),
    });
    const r = await readCost(ctx("empty-fleet"));
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    expect(r.data.cost_per_mile).toBeNull();
    expect(r.data.outliers).toEqual([]);
  });

  it.each([
    ["a 500", () => json({ error: "Internal error: ValueError" }, 500), SOURCE_FAILED_REASON],
    ["a 403", () => json({ error: "Not authorized for the requested fleet scope" }, 403), NOT_AUTHORIZED_REASON],
    ["a network failure", () => Promise.reject(new TypeError("Failed to fetch")), SOURCE_FAILED_REASON],
    ["a non-JSON body", () => Promise.resolve(new Response("<html>", { status: 200 })), UNEXPECTED_SHAPE_REASON],
    ["a body without computedAt", () => json({ ...cpmBody(), computedAt: undefined }), UNEXPECTED_SHAPE_REASON],
    ["a body with an offset-less computedAt", () => json({ ...cpmBody(), computedAt: "2026-10-02T02:00:00" }), UNEXPECTED_SHAPE_REASON],
    ["a body without data", () => json({ ...cpmBody(), data: undefined }), UNEXPECTED_SHAPE_REASON],
    ["a row with a non-numeric cost", () => json({ ...cpmBody(), data: [{ group: "VEH-A", cpm: 1, totalCost: "5", totalMiles: 5 }] }), UNEXPECTED_SHAPE_REASON],
    ["a row with negative miles", () => json({ ...cpmBody(), data: [{ group: "VEH-A", cpm: 1, totalCost: 5, totalMiles: -5 }] }), UNEXPECTED_SHAPE_REASON],
    ["a row with an empty vehicle id", () => json({ ...cpmBody(), data: [{ group: "", cpm: 1, totalCost: 5, totalMiles: 5 }] }), UNEXPECTED_SHAPE_REASON],
  ])("/cpm with %s makes the tile unavailable", async (_label, respond, reason) => {
    serve({ "/cpm": respond, "/cpm/outliers": () => json(outliersBody()) });
    expect(await readCost(ctx())).toEqual({ state: "unavailable", reason });
  });

  it.each([
    ["a 500", () => json({ error: "x" }, 500)],
    ["a network failure", () => Promise.reject(new TypeError("Failed to fetch"))],
    ["a row with a string cpm", () => json({ ...outliersBody(), data: [{ group: "VEH-B", cpm: "2", totalCost: 3000, totalMiles: 1500 }] })],
    ["a row with a null cpm", () => json({ ...outliersBody(), data: [{ group: "VEH-B", cpm: null, totalCost: 3000, totalMiles: 1500 }] })],
    ["a body without data", () => json({ ...outliersBody(), data: undefined })],
    ["a body without fleetMeanCpm", () => json({ ...outliersBody(), fleetMeanCpm: undefined })],
    ["a body without computedAt", () => json({ ...outliersBody(), computedAt: "" })],
  ])("/cpm/outliers with %s leaves the tile up, its outliers unavailable and its time from /cpm", async (_label, respond) => {
    serve({ "/cpm": () => json(cpmBody()), "/cpm/outliers": respond });
    const r = await readCost(ctx());
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    expect(r.data.outliers).toBeNull();
    expect(r.data.cost_per_mile).toBeCloseTo(FLEET_CPM, 10);
    expect(r.as_of).toBe(CPM_AT);
  });
});

describe("readLifecycle", () => {
  it("maps the summary's sell counts, with computedAt as as_of", async () => {
    serve({ "/lifecycle": () => json(lifecycleBody()) });
    expect(await readLifecycle(ctx())).toEqual({
      state: "data",
      as_of: LIFECYCLE_AT,
      data: { sell_now: 3, sell_soon: 1, total_vehicles: 20 },
    });
    expect(urls()[0].searchParams.has("fleetId")).toBe(false);
    expect(urls()[0].searchParams.has("scope")).toBe(false);
  });

  it("sends the selected fleet", async () => {
    serve({ "/lifecycle": () => json(lifecycleBody()) });
    await readLifecycle(ctx("FLEET-MERIDIAN-ONBOARD"));
    expect(urls()[0].searchParams.get("fleetId")).toBe("FLEET-MERIDIAN-ONBOARD");
  });

  it("shows a fleet with no vehicles as real zeros", async () => {
    serve({
      "/lifecycle": () => json({ ...lifecycleBody(), summary: { totalVehicles: 0, sellRecommendedCount: 0, sellSoonCount: 0 } }),
    });
    const r = await readLifecycle(ctx("empty-fleet"));
    expect(r).toEqual({ state: "data", as_of: LIFECYCLE_AT, data: { sell_now: 0, sell_soon: 0, total_vehicles: 0 } });
  });

  it.each([
    ["a 503", () => json({ error: "x" }, 503), SOURCE_FAILED_REASON],
    ["a 403", () => json({ error: "x" }, 403), NOT_AUTHORIZED_REASON],
    ["a network failure", () => Promise.reject(new TypeError("Failed to fetch")), SOURCE_FAILED_REASON],
    ["no summary", () => json({ ...lifecycleBody(), summary: undefined }), UNEXPECTED_SHAPE_REASON],
    ["a fractional count", () => json({ ...lifecycleBody(), summary: { totalVehicles: 2, sellRecommendedCount: 1.5, sellSoonCount: 0 } }), UNEXPECTED_SHAPE_REASON],
    ["a missing count", () => json({ ...lifecycleBody(), summary: { totalVehicles: 2, sellRecommendedCount: 1 } }), UNEXPECTED_SHAPE_REASON],
    ["no computedAt", () => json({ ...lifecycleBody(), computedAt: null }), UNEXPECTED_SHAPE_REASON],
  ])("%s makes the tile unavailable", async (_label, respond, reason) => {
    serve({ "/lifecycle": respond });
    expect(await readLifecycle(ctx())).toEqual({ state: "unavailable", reason });
  });
});


describe("readActionQueue", () => {
  it("maps items and uses asOf as as_of", async () => {
    serve({ "/actions": () => json(queueBody()) });
    const r = await readActionQueue(ctx());
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    expect(r.as_of).toBe(QUEUE_AT);
    expect(r.data.items).toHaveLength(1);
    const item = r.data.items[0];
    expect(item.id).toBe("AVX-FIND-TEST-001");
    expect(item.priority).toBe("High");
    expect(item.feature).toBe("cost");
    expect(item.agent).toBe("FI Cost Agent");
    expect(item.recommendation).toBe("Shift depot charging to off-peak hours");
    expect(item.estimated_value_usd).toBe(4200);
    expect(item.value_kind).toBe("savings"); // cost feature → savings
    expect(item.confidence).toBe("high");
    expect(item.agent_version).toBe("0.1.0");
    expect(Array.isArray(item.evidence)).toBe(true);
  });

  it("uses asOf as computed_at when computedAt is null", async () => {
    const body = queueBody();
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    body.items[0] = { ...body.items[0], computedAt: null as any };
    serve({ "/actions": () => json(body) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items[0].computed_at).toBe(QUEUE_AT);
  });

  it("filters out informational items", async () => {
    const body = {
      ...queueBody(),
      items: [
        { ...queueBody().items[0], informational: true, recommendedAction: null },
        queueBody().items[0],
      ],
    };
    serve({ "/actions": () => json(body) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items).toHaveLength(1);
  });

  it("filters out informational health items and unknown features", async () => {
    const body = {
      ...queueBody(),
      items: [
        { ...queueBody().items[0], findingId: "H", feature: "health", informational: true, recommendedAction: null },
        { ...queueBody().items[0], findingId: "X", feature: "other" },
        queueBody().items[0],
      ],
    };
    serve({ "/actions": () => json(body) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items.map((i) => i.id)).toEqual(["AVX-FIND-TEST-001"]);
  });

  it("keeps the fleet-health agent's pending items (FI Stage D), routed to the Service page", async () => {
    const body = {
      ...queueBody(),
      items: [{ ...queueBody().items[0], findingId: "FH", feature: "fleet-health", agentId: "agent-fi-fleet-health" }],
    };
    serve({ "/actions": () => json(body) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items.map((i) => [i.id, i.feature])).toEqual([["FH", "fleet-health"]]);
    expect(FEATURE_ROUTE["fleet-health"]).toBe("/alerts/maintenance?tab=recommendations");
  });

  it("counts only pending items: decided, failed and expired items are not waiting", async () => {
    const base = queueBody().items[0];
    const body = {
      ...queueBody(),
      items: ["pending", "approved", "failed", "blocked", "expired", "stalled", "rejected"].map((queueStatus) => ({
        ...base, findingId: `F-${queueStatus}`, queueStatus,
      })),
    };
    serve({ "/actions": () => json(body) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items.map((i) => i.id)).toEqual(["F-pending"]);
  });

  it("takes operator_required_reason from the item, so a guarded kind never reads 'A rule can approve'", async () => {
    const base = queueBody().items[0];
    const body = {
      ...queueBody(),
      items: [
        { ...base, findingId: "G", autoApprovable: false, operatorRequiredReason: "Grounding a vehicle needs a fleet operator." },
        { ...base, findingId: "A", autoApprovable: true, operatorRequiredReason: null },
      ],
    };
    serve({ "/actions": () => json(body) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    const byId = Object.fromEntries(r.data.items.map((i) => [i.id, i.operator_required_reason]));
    expect(byId).toEqual({ G: "Grounding a vehicle needs a fleet operator.", A: null });
  });

  it("formats evidence values as text, never [object Object]", async () => {
    const base = queueBody().items[0];
    const body = {
      ...queueBody(),
      items: [{ ...base, evidence: [{ kind: "cms.dtc.active", source: "cms.dtc_history", value: { code: "P0118", status: "ACTIVE" },
                                      computedAt: null, provenance: "live", vin: null }] }],
    };
    serve({ "/actions": () => json(body) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.items[0].evidence).toEqual(["cms.dtc.active: code: P0118, status: ACTIVE"]);
  });

  it("returns an empty items list for queueState: empty with a valid asOf", async () => {
    serve({ "/actions": () => json({ ...queueBody(), queueState: "empty", items: [] }) });
    const r = await readActionQueue(ctx());
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    expect(r.as_of).toBe(QUEUE_AT);
    expect(r.data.items).toHaveLength(0);
  });

  it("sends the fleetId when scoped", async () => {
    serve({ "/actions": () => json(queueBody()) });
    await readActionQueue(ctx("FLEET-MERIDIAN"));
    const u = new URL(String(mockFetch.mock.calls[0][0]));
    expect(u.searchParams.get("fleetId")).toBe("FLEET-MERIDIAN");
  });

  it("sends no fleetId for all-fleets scope", async () => {
    serve({ "/actions": () => json(queueBody()) });
    await readActionQueue(ctx());
    const u = new URL(String(mockFetch.mock.calls[0][0]));
    expect(u.searchParams.has("fleetId")).toBe(false);
  });

  it("passes the abort signal", async () => {
    serve({ "/actions": () => json(queueBody()) });
    const c = ctx();
    await readActionQueue(c);
    expect(mockFetch.mock.calls[0][1]?.signal).toBe(c.signal);
  });

  it.each([
    ["agent_never_ran with no asOf", { ...queueBody(), queueState: "agent_never_ran", asOf: null }, AGENT_NEVER_RAN_REASON],
    ["no_fleets", { ...queueBody(), queueState: "no_fleets" }, NO_FLEETS_REASON],
    ["unavailable", { ...queueBody(), queueState: "unavailable" }, QUEUE_UNAVAILABLE_REASON],
    ["data with null asOf", { ...queueBody(), asOf: null }, AGENT_NEVER_RAN_REASON],
    ["empty with null asOf", { ...queueBody(), queueState: "empty", asOf: null }, AGENT_NEVER_RAN_REASON],
  ])("queueState %s makes the tile unavailable with the right reason", async (_label, body, reason) => {
    serve({ "/actions": () => json(body) });
    expect(await readActionQueue(ctx())).toEqual({ state: "unavailable", reason });
  });

  it("a 403 returns NOT_AUTHORIZED_REASON", async () => {
    serve({ "/actions": () => json({ error: "fleet_not_in_scope" }, 403) });
    expect(await readActionQueue(ctx())).toEqual({ state: "unavailable", reason: NOT_AUTHORIZED_REASON });
  });

  it("a 500 returns QUEUE_UNAVAILABLE_REASON", async () => {
    serve({ "/actions": () => json({ error: "internal" }, 500) });
    expect(await readActionQueue(ctx())).toEqual({ state: "unavailable", reason: QUEUE_UNAVAILABLE_REASON });
  });

  it("a network failure returns QUEUE_UNAVAILABLE_REASON", async () => {
    serve({ "/actions": () => Promise.reject(new TypeError("Failed to fetch")) });
    expect(await readActionQueue(ctx())).toEqual({ state: "unavailable", reason: QUEUE_UNAVAILABLE_REASON });
  });

  it("maps confidence label to the item (not a number)", async () => {
    for (const label of ["low", "medium", "high"] as const) {
      mockFetch.mockReset();
      serve({ "/actions": () => json({ ...queueBody(), items: [{ ...queueBody().items[0], confidence: label }] }) });
      const r = await readActionQueue(ctx());
      if (r.state !== "data") throw new Error(r.reason);
      expect(r.data.items[0].confidence).toBe(label);
      // Mutation guard: the label is NOT a number
      expect(typeof r.data.items[0].confidence).not.toBe("number");
    }
  });

  it("null or unknown confidence is omitted (not defaulted to a number)", async () => {
    for (const bad of [null, "unknown", 0.9]) {
      mockFetch.mockReset();
      serve({ "/actions": () => json({ ...queueBody(), items: [{ ...queueBody().items[0], confidence: bad }] }) });
      const r = await readActionQueue(ctx());
      if (r.state !== "data") throw new Error(r.reason);
      expect(r.data.items[0].confidence).toBeUndefined();
    }
  });

  it("maps severity to priority correctly", async () => {
    // AVX's Finding severities, most urgent first.
    const cases: Array<[string | null, string]> = [
      ["p0", "Critical"],
      ["attention", "High"],
      ["soon", "Medium"],
      ["routine", "Low"],
      ["informational", "Low"],
      [null, "Low"],
    ];
    for (const [severity, priority] of cases) {
      mockFetch.mockReset();
      serve({ "/actions": () => json({ ...queueBody(), items: [{ ...queueBody().items[0], severity }] }) });
      const r = await readActionQueue(ctx());
      if (r.state !== "data") throw new Error(r.reason);
      expect(r.data.items[0].priority, `severity ${severity}`).toBe(priority);
    }
  });

  it("maps value_kind by feature (cost/rebalancing→savings, warranty→recovery, recall→null)", async () => {
    const cases: Array<[string, string | null]> = [
      ["cost", "savings"],
      ["rebalancing", "savings"],
      ["warranty", "recovery"],
      ["recall", null],
    ];
    for (const [feature, expectedKind] of cases) {
      mockFetch.mockReset();
      serve({
        "/actions": () =>
          json({
            ...queueBody(),
            items: [{ ...queueBody().items[0], feature, recommendedAction: { ...queueBody().items[0].recommendedAction, estimatedValueUsd: 1000 } }],
          }),
      });
      const r = await readActionQueue(ctx());
      if (r.state !== "data") throw new Error(r.reason);
      expect(r.data.items[0].value_kind, `feature ${feature}`).toBe(expectedKind);
    }
  });
});

describe("readActivity", () => {
  it("maps recommended events into feed entries and uses asOf as as_of", async () => {
    serve({ "/actions": () => json(queueBody()) });
    const r = await readActivity(ctx());
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    expect(r.as_of).toBe(QUEUE_AT);
    expect(r.data.entries).toHaveLength(1);
    const e = r.data.entries[0];
    expect(e.id).toBe("AVX-FIND-TEST-001");
    expect(e.agent).toBe("FI Cost Agent");
    expect(e.feature).toBe("cost");
    expect(e.message).toBe("Shift depot charging to off-peak hours");
    expect(e.tone).toBe("info");
    expect(e.computed_at).toBe(QUEUE_AT);
  });

  it("maps a decided event with decision and tone", async () => {
    const body = {
      ...queueBody(),
      activity: [
        {
          type: "decided",
          at: QUEUE_AT,
          findingId: "AVX-FIND-TEST-001",
          actionId: "AVX-ACT-001",
          feature: "cost",
          decision: "approved",
          decidedByKind: "operator",
        },
      ],
    };
    serve({ "/actions": () => json(body) });
    const r = await readActivity(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.entries[0].message).toBe("Approved");
    expect(r.data.entries[0].agent).toBe("Fleet operator");
    expect(r.data.entries[0].tone).toBe("success");
    // T4.5: key is composed from findingId + decision so a same-action "approved"
    // and "executed" entry get distinct React keys. Mutant: revert activityId to
    // `return event.actionId ?? …` → id would be "AVX-ACT-001" → this assertion FAILs.
    expect(r.data.entries[0].id).toBe("AVX-FIND-TEST-001-approved");
  });

  it("T4.5: decided (approved) and status (carried out) entries for the same action have distinct React keys", async () => {
    // Both events share actionId "AVX-ACT-001". The OLD activityId returns actionId
    // for both → duplicate React keys. The NEW activityId returns
    // findingId+decision and findingId+toStatus → distinct keys.
    const body = {
      ...queueBody(),
      activity: [
        {
          type: "decided",
          at: QUEUE_AT,
          findingId: "AVX-FIND-TEST-001",
          actionId: "AVX-ACT-001",
          feature: "cost",
          decision: "approved",
          decidedByKind: "operator",
        },
        {
          type: "status",
          at: QUEUE_AT,
          findingId: "AVX-FIND-TEST-001",
          actionId: "AVX-ACT-001",  // same actionId — old code gave duplicate key
          feature: "cost",
          fromStatus: "approved",
          toStatus: "executed",
          failureKind: null,
          failureReason: null,
          errorStatus: null,
          guardrail: null,
        },
      ],
    };
    serve({ "/actions": () => json(body) });
    const r = await readActivity(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.entries).toHaveLength(2);
    const [approvedId, executedId] = r.data.entries.map((e) => e.id);
    // Keys must be distinct so React doesn't warn about duplicates.
    // Mutant (old code: return event.actionId ?? …): both = "AVX-ACT-001" → not.toBe FAILs.
    expect(approvedId).not.toBe(executedId);
    expect(approvedId).toBe("AVX-FIND-TEST-001-approved");
    expect(executedId).toBe("AVX-FIND-TEST-001-executed");
  });

  it("maps a declined event with warning tone", async () => {
    const body = {
      ...queueBody(),
      activity: [
        {
          type: "decided",
          at: QUEUE_AT,
          findingId: "AVX-FIND-TEST-001",
          actionId: null,
          feature: "cost",
          decision: "declined",
          decidedByKind: "operator",
        },
      ],
    };
    serve({ "/actions": () => json(body) });
    const r = await readActivity(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.entries[0].tone).toBe("warning");
    expect(r.data.entries[0].message).toBe("Declined");
  });

  it("maps a status event using failure reason when present", async () => {
    const body = {
      ...queueBody(),
      activity: [
        {
          type: "status",
          at: QUEUE_AT,
          findingId: "AVX-FIND-TEST-001",
          actionId: "AVX-ACT-001",
          feature: "cost",
          fromStatus: "approved",
          toStatus: "failed",
          failureKind: "executor_terminal_error",
          failureReason: "DMS did not accept the request (HTTP 400).",
          errorStatus: 400,
          guardrail: null,
        },
      ],
    };
    serve({ "/actions": () => json(body) });
    const r = await readActivity(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.entries[0].tone).toBe("error");
    expect(r.data.entries[0].message).toBe("Failed: DMS did not accept the request (HTTP 400).");
    expect(r.data.entries[0].agent).toBe("AVX");
  });

  it("keeps the vehicle health agent's events and drops unknown features", async () => {
    const body = {
      ...queueBody(),
      agents: [...queueBody().agents, { agentId: "agent-2-vehicle-health", label: "Vehicle health agent", state: "ran",
                                        lastRanAt: QUEUE_AT, stale: false, components: [] }],
      activity: [
        { ...queueBody().activity[0], findingId: "H", feature: "health", agentId: "agent-2-vehicle-health" },
        { ...queueBody().activity[0], findingId: "X", feature: "other" },
        queueBody().activity[0],
      ],
    };
    serve({ "/actions": () => json(body) });
    const r = await readActivity(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.entries.map((e) => [e.id, e.agent])).toEqual([
      ["H", "Vehicle health agent"], ["AVX-FIND-TEST-001", "FI Cost Agent"]]);
  });

  it.each([
    ["agent_never_ran with no asOf", { ...queueBody(), queueState: "agent_never_ran", asOf: null }, AGENT_NEVER_RAN_REASON],
    ["no_fleets", { ...queueBody(), queueState: "no_fleets" }, NO_FLEETS_REASON],
    ["unavailable", { ...queueBody(), queueState: "unavailable" }, QUEUE_UNAVAILABLE_REASON],
    ["null asOf", { ...queueBody(), asOf: null }, AGENT_NEVER_RAN_REASON],
  ])("queueState %s makes the activity tile unavailable", async (_label, body, reason) => {
    serve({ "/actions": () => json(body) });
    expect(await readActivity(ctx())).toEqual({ state: "unavailable", reason });
  });

  it("a 403 returns NOT_AUTHORIZED_REASON", async () => {
    serve({ "/actions": () => json({ error: "fleet_not_in_scope" }, 403) });
    expect(await readActivity(ctx())).toEqual({ state: "unavailable", reason: NOT_AUTHORIZED_REASON });
  });

  it("a network failure returns QUEUE_UNAVAILABLE_REASON", async () => {
    serve({ "/actions": () => Promise.reject(new TypeError("Failed to fetch")) });
    expect(await readActivity(ctx())).toEqual({ state: "unavailable", reason: QUEUE_UNAVAILABLE_REASON });
  });

  it("empty state with valid asOf returns data with empty entries", async () => {
    serve({ "/actions": () => json({ ...queueBody(), queueState: "empty", activity: [] }) });
    const r = await readActivity(ctx());
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    expect(r.data.entries).toHaveLength(0);
    expect(r.as_of).toBe(QUEUE_AT);
  });
});


// ─── agent_never_ran with a valid asOf (review Cycle 13 W1) ─────────────────

const NEVER_RAN_BODY = () => ({
  ...queueBody(),
  queueState: "agent_never_ran",
  items: [],
  activity: [],
  activityTotal: 0,
  neverRan: ["agent-fi-cost", "agent-fi-recall-warranty", "agent-fi-rebalancing"],
  agents: [
    { agentId: "agent-fi-cost", label: "Cost agent", state: "never_ran", lastRanAt: null, stale: false, components: [] },
    { agentId: "agent-fi-recall-warranty", label: "Recall and warranty agent", state: "never_ran", lastRanAt: null, stale: false, components: [] },
    { agentId: "agent-fi-rebalancing", label: "Rebalancing agent", state: "never_ran", lastRanAt: null, stale: false, components: [] },
    { agentId: "agent-2-vehicle-health", label: "Vehicle health agent", state: "ran", lastRanAt: QUEUE_AT, stale: false, components: [] },
  ],
});

describe("a scope with no Findings while the FI agents have never run", () => {
  it("the Action Queue tile shows data naming the FI agents, never 'unavailable'", async () => {
    serve({ "/actions": () => json(NEVER_RAN_BODY()) });
    const r = await readActionQueue(ctx());
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    expect(r.as_of).toBe(QUEUE_AT);
    expect(r.data.items).toEqual([]);
    // The vehicle health agent ran and is informational: it is not listed.
    expect(r.data.not_run).toEqual(["Cost agent", "Recall and warranty agent", "Rebalancing agent"]);
  });

  it("the Activity tile shows its (empty) data, as of the run that did happen", async () => {
    serve({ "/actions": () => json(NEVER_RAN_BODY()) });
    const r = await readActivity(ctx());
    expect(r).toEqual({ state: "data", as_of: QUEUE_AT, data: { entries: [], total: 0 } });
  });

  it("with no agent run at all, the reason names the agents", async () => {
    const body = { ...NEVER_RAN_BODY(), asOf: null,
      agents: NEVER_RAN_BODY().agents.map((a) => ({ ...a, state: "never_ran", lastRanAt: null })) };
    serve({ "/actions": () => json(body) });
    expect(await readActionQueue(ctx())).toEqual({ state: "unavailable",
      reason: "Cost agent, Recall and warranty agent, Rebalancing agent and Vehicle health agent have not run yet." });
  });

  it("unreadable run records read as a load failure, not as agents that never ran", async () => {
    const body = { ...NEVER_RAN_BODY(), queueState: "data", asOf: null,
      items: queueBody().items.map((i) => ({ ...i, informational: true, recommendedAction: null })),
      agents: NEVER_RAN_BODY().agents.map((a) => a.agentId === "agent-2-vehicle-health"
        ? { ...a, state: "unavailable", lastRanAt: null } : a) };
    serve({ "/actions": () => json(body) });
    expect(await readActionQueue(ctx())).toEqual({ state: "unavailable", reason: QUEUE_UNAVAILABLE_REASON });
  });

  it("the tile's not-run list leaves out the vehicle health agent even when it never ran", async () => {
    const body = { ...NEVER_RAN_BODY(), agents: [...NEVER_RAN_BODY().agents.slice(0, 3),
      { agentId: "agent-2-vehicle-health", label: "Vehicle health agent", state: "never_ran", lastRanAt: null, stale: false, components: [] },
      { agentId: "agent-x", label: "Other agent", state: "ran", lastRanAt: QUEUE_AT, stale: false, components: [] }] };
    serve({ "/actions": () => json(body) });
    const r = await readActionQueue(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.not_run).toEqual(["Cost agent", "Recall and warranty agent", "Rebalancing agent"]);
  });

  it("a response without neverRan is not a queue", async () => {
    const { neverRan: _drop, ...body } = queueBody();
    serve({ "/actions": () => json(body) });
    expect(await readActionQueue(ctx())).toEqual({ state: "unavailable", reason: QUEUE_UNAVAILABLE_REASON });
  });

  it("a recommended event carries the Finding's agent version", async () => {
    const body = { ...queueBody(), activity: [{ ...queueBody().activity[0], agentVersion: "1.2.3" }] };
    serve({ "/actions": () => json(body) });
    const r = await readActivity(ctx());
    if (r.state !== "data") throw new Error(r.reason);
    expect(r.data.entries[0].agent_version).toBe("1.2.3");
  });
});


// ─── readRecalls (task 6.4) ────────────────────────────────────────────────────

describe("readRecalls", () => {
  it("maps campaign counts from contract body: confirmed, population, remedied, grounded_vehicles", async () => {
    serve({ "/recalls": () => json(recallsBody()), "/actions": () => json(queueBody()) });
    const r = await readRecalls(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.as_of).toBe(RECALLS_AT);
    expect(r.data.open_recalls).toBe(1);
    expect(r.data.confirmed).toBe(3);
    expect(r.data.population).toBe(7);
    expect(r.data.remedied_vehicles).toBe(1);
    expect(r.data.grounded_vehicles).toBe(0);
  });

  it("computes completion_pct as remedied/(remedied+confirmed+population)*100, rounded", async () => {
    serve({ "/recalls": () => json(recallsBody()), "/actions": () => json(queueBody()) });
    const r = await readRecalls(ctx());
    if (r.state !== "data") throw new Error(String(r));
    // remedied=1, open=10 → 1/11 ≈ 9%
    expect(r.data.completion_pct).toBe(Math.round(1 / 11 * 100));
  });

  it("uses byFeature.recall.awaitingDecision for awaiting_decision, 0 when missing", async () => {
    const qWithRecall = {
      ...queueBody(),
      summary: { ...queueBody().summary,
        byFeature: { recall: { total: 2, awaitingDecision: 2, informational: 0 } } },
    };
    serve({ "/recalls": () => json(recallsBody()), "/actions": () => json(qWithRecall) });
    const r = await readRecalls(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.awaiting_decision).toBe(2);
  });

  it("awaiting_decision is 0 when byFeature has no recall key (agent ran, nothing pending)", async () => {
    serve({ "/recalls": () => json(recallsBody()), "/actions": () => json(queueBody()) });
    const r = await readRecalls(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.awaiting_decision).toBe(0);
  });

  it("M-recall-unavailable: /recalls returning available:false → unavailable with SOURCE_FAILED_REASON, not zeros", async () => {
    serve({ "/recalls": () => json({ available: false, reason: "stale" }), "/actions": () => json(queueBody()) });
    const r = await readRecalls(ctx());
    expect(r.state).toBe("unavailable");
    if (r.state === "unavailable") expect(r.reason).toBe(SOURCE_FAILED_REASON);
  });

  it("M-recall-missing-field: missing grounded_vehicles → unavailable, not 0", async () => {
    const noGrounded = { ...recallsBody(), grounded_vehicles: undefined };
    serve({ "/recalls": () => json(noGrounded), "/actions": () => json(queueBody()) });
    const r = await readRecalls(ctx());
    expect(r.state).toBe("unavailable");
    if (r.state === "unavailable") expect(r.reason).toBe(UNEXPECTED_SHAPE_REASON);
  });

  it("/actions failure leaves awaiting_decision null without making the tile unavailable", async () => {
    serve({ "/recalls": () => json(recallsBody()), "/actions": () => Promise.reject(new Error("net")) });
    const r = await readRecalls(ctx());
    expect(r.state).toBe("data");
    if (r.state === "data") expect(r.data.awaiting_decision).toBeNull();
  });

  it("a 503 from /recalls → unavailable", async () => {
    serve({ "/recalls": () => json({ error: "stale" }, 503), "/actions": () => json(queueBody()) });
    const r = await readRecalls(ctx());
    expect(r.state).toBe("unavailable");
  });

  it("W2: queueState:unavailable → awaiting_decision null, not 0", async () => {
    // Handler 200 + queueState:unavailable means CMS can't read its tables.
    // The summary has empty byFeature, so the old code returned 0 for the missing key.
    const unavailableQueue = { ...queueBody(), queueState: "unavailable",
      items: [], summary: { ...queueBody().summary, byFeature: {} } };
    serve({ "/recalls": () => json(recallsBody()), "/actions": () => json(unavailableQueue) });
    const r = await readRecalls(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.awaiting_decision).toBeNull();
  });

  it("W2: queueState:unavailable → recoverable_usd null, not 0", async () => {
    const unavailableQueue = { ...queueBody(), queueState: "unavailable",
      items: [], summary: { ...queueBody().summary, byFeature: {} } };
    serve({ "/warranty/summary": () => json(warrantySummaryBody()), "/actions": () => json(unavailableQueue) });
    const r = await readWarranty(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.awaiting_decision).toBeNull();
    expect(r.data.recoverable_usd).toBeNull();
  });
});

// ─── readWarranty (task 6.4) ──────────────────────────────────────────────────

describe("readWarranty", () => {
  it("maps all fields from contract body and action queue", async () => {
    serve({ "/warranty/summary": () => json(warrantySummaryBody()), "/actions": () => json(queueBodyWarranty()) });
    const r = await readWarranty(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.as_of).toBe(WARRANTY_AT);
    expect(r.data.recovered_ytd_usd).toBe(750);
    expect(r.data.coverage_expiring_30d_vehicles).toBe(1);
    expect(r.data.recovered_by_month).toEqual([{ month: "2026-01", usd: 750 }, { month: "2026-02", usd: 0 }]);
    expect(r.data.awaiting_decision).toBe(1);
    expect(r.data.recoverable_usd).toBe(180);
  });

  it("recoverable_usd sums pending warranty items' estimatedValueUsd", async () => {
    serve({ "/warranty/summary": () => json(warrantySummaryBody()), "/actions": () => json(queueBodyWarranty()) });
    const r = await readWarranty(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.recoverable_usd).toBe(180);
  });

  it("M-recoverable-null: recoverable_usd is null (not 0) when any item has null estimatedValueUsd", async () => {
    serve({ "/warranty/summary": () => json(warrantySummaryBody()), "/actions": () => json(queueBodyWarrantyNullValue()) });
    const r = await readWarranty(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.recoverable_usd).toBeNull();
  });

  it("M-warranty-unavailable: /warranty/summary returning available:false → unavailable with SOURCE_FAILED_REASON, not zeros", async () => {
    serve({ "/warranty/summary": () => json({ available: false, reason: "stale" }), "/actions": () => json(queueBodyWarranty()) });
    const r = await readWarranty(ctx());
    expect(r.state).toBe("unavailable");
    if (r.state === "unavailable") expect(r.reason).toBe(SOURCE_FAILED_REASON);
  });

  it("/actions failure leaves awaiting_decision null and recoverable_usd null without making the tile unavailable", async () => {
    serve({ "/warranty/summary": () => json(warrantySummaryBody()), "/actions": () => Promise.reject(new Error("net")) });
    const r = await readWarranty(ctx());
    expect(r.state).toBe("data");
    if (r.state === "data") {
      expect(r.data.awaiting_decision).toBeNull();
      expect(r.data.recoverable_usd).toBeNull();
    }
  });

  it("a 503 from /warranty/summary → unavailable", async () => {
    serve({ "/warranty/summary": () => json({ error: "stale" }, 503), "/actions": () => json(queueBodyWarranty()) });
    const r = await readWarranty(ctx());
    expect(r.state).toBe("unavailable");
  });
});


// ─── W9 open_recalls counts only unremedied campaigns ────────────────────────
describe("readRecalls open_recalls", () => {
  it("W9: a fully remedied campaign (confirmed=0, population=0) is not counted", async () => {
    const body = {
      ...recallsBody(),
      campaigns: [
        { ...recallsBody().campaigns[0], confirmed: 3, population: 7, remedied: 1 },
        { ...recallsBody().campaigns[0], campaign_id: "MRD-REMEDIED", confirmed: 0, population: 0, remedied: 5 },
      ],
    };
    serve({ "/recalls": () => json(body), "/actions": () => json(queueBody()) });
    const r = await readRecalls(ctx());
    if (r.state !== "data") throw new Error(String(r));
    expect(r.data.open_recalls).toBe(1);
  });
});

// ─── C1 contract: readRecalls/readWarranty accept contract bodies unchanged ──
describe("C1: contract bodies accepted by readRecalls and readWarranty", () => {
  it("readRecalls accepts recallApiContract.recalls[flt-contract].body", async () => {
    const body = (contract.recalls as Record<string, { status: number; body: unknown }>)["flt-contract"].body;
    serve({ "/recalls": () => json(body), "/actions": () => json(queueBody()) });
    const r = await readRecalls(ctx());
    expect(r.state).toBe("data");
  });

  it("readWarranty accepts recallApiContract.warrantySummary[flt-contract].body", async () => {
    const body = (contract.warrantySummary as Record<string, { status: number; body: unknown }>)["flt-contract"].body;
    serve({ "/warranty/summary": () => json(body), "/actions": () => json(queueBodyWarranty()) });
    const r = await readWarranty(ctx());
    expect(r.state).toBe("data");
  });
});
