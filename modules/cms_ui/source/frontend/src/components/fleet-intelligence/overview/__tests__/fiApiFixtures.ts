// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Fleet Intelligence API response fixtures for the overview's tests. Shapes copy
// the live responses recorded in the spec's decisions.md (2026-10-02).

import type { Mock } from "vitest";

export const CPM_AT = "2026-10-02T02:00:00.123456+00:00";
export const OUTLIERS_AT = "2026-10-02T01:40:00+00:00";
export const LIFECYCLE_AT = "2026-10-02T02:10:00.5+00:00";
export const QUEUE_AT = "2026-10-03T02:00:00Z";
export const UTILIZATION_AT = "2026-10-07T06:42:00Z";
export const GAPS_AT = "2026-10-07T06:43:00Z";

export const cpmBody = (at = CPM_AT) => ({
  groupBy: "vehicle",
  data: [
    { group: "VEH-A", cpm: 0.5, totalCost: 500, totalMiles: 1000, vehicleCount: 1 },
    { group: "VEH-B", cpm: 2, totalCost: 3000, totalMiles: 1500, vehicleCount: 1 },
    { group: "VEH-C", cpm: 0, totalCost: 0, totalMiles: 0, vehicleCount: 1 },
  ],
  provenance: "simulated",
  computedAt: at,
});
/** Weighted: (500 + 3000 + 0) / (1000 + 1500 + 0) = 1.4. The unweighted mean of rows with miles is 1.25. */
export const FLEET_CPM = 1.4;

export const outliersBody = (at = OUTLIERS_AT) => ({
  threshold: 1.875,
  fleetMeanCpm: 1.25,
  outlierMultiple: 1.5,
  data: [{ group: "VEH-B", cpm: 2, totalCost: 3000, totalMiles: 1500, vehicleCount: 1, ratioCohort: 1.6 }],
  provenance: "simulated",
  computedAt: at,
});

export const lifecycleBody = (at = LIFECYCLE_AT) => ({
  summary: { totalVehicles: 20, sellRecommendedCount: 3, sellSoonCount: 1, healthyCount: 16, insufficientDataCount: 0 },
  fleetMonthlyTrend: [],
  rows: [],
  provenance: "simulated",
  computedAt: at,
});

/**
 * Minimal valid queue response. Uses agent label "FI Cost Agent" (≠ "Cost agent"
 * in sampleData.ts) so it does not match any sample sentinel in the page-level tests.
 * VINs are MRD-prefixed per the spec constraint.
 */
export const queueBody = (at = QUEUE_AT) => ({
  queueState: "data",
  checkedAt: "2026-10-03T15:00:00Z",
  asOf: at,
  fleetsChecked: 1,
  items: [
    {
      findingId: "AVX-FIND-TEST-001",
      agentId: "agent-fi-cost",
      findingKind: "cost.charging",
      feature: "cost",
      severity: "attention",
      confidence: "high",
      headline: "Shift depot charging to off-peak hours",
      detail: null,
      computedAt: at,
      expiresAt: null,
      agentVersion: "0.1.0",
      vin: null,
      location: null,
      recommendedAction: {
        actionKind: "acknowledge_only",
        targetSystem: null,
        parameters: {},
        estimatedValueUsd: 4200,
        estimatedValueBasis: "Annual savings estimate",
      },
      informational: false,
      disclosureTxt: null,
      evidence: [],
      evidenceTotal: 0,
      queueStatus: "pending",
      statusReason: null,
      errorStatus: null,
      decision: null,
    },
  ],
  summary: {
    total: 1,
    awaitingDecision: 1,
    informational: 0,
    byStatus: { pending: 1 },
    byFeature: { cost: { total: 1, awaitingDecision: 1, informational: 0 } },
    pendingEstimatedValueUsd: 4200,
  },
  activity: [
    {
      type: "recommended",
      at,
      findingId: "AVX-FIND-TEST-001",
      feature: "cost",
      agentId: "agent-fi-cost",
      agentVersion: "0.1.0",
      headline: "Shift depot charging to off-peak hours",
    },
  ],
  activityTotal: 1,
  neverRan: [],
  agents: [
    {
      agentId: "agent-fi-cost",
      label: "FI Cost Agent",
      state: "ran",
      lastRanAt: at,
      stale: false,
      components: [],
    },
  ],
});

export const json = (body: unknown, status = 200) =>
  Promise.resolve(new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));

export type FiRoute = "/cpm" | "/cpm/outliers" | "/lifecycle" | "/actions" | "/cost-actions" | "/recalls" | "/warranty/summary" | "/utilization" | "/gaps";

/** Utilization body for days=7. utilizationPct 72.5 (not 0, not null). */
export const utilizationBody7 = (at = UTILIZATION_AT) => ({
  fleetId: "demo-rental-carshare",
  dimension: "location",
  days: 7,
  dataAsOf: "2026-10-06",
  computedAt: at,
  cacheAgeHours: 2.1,
  summary: {
    utilizationPct: 72.5,
    onRentHours: 3584.0,
    availableHours: 4944.0,
    vehiclesOnRentLastDay: 87,
    vehiclesIdleLastDay: 33,
    lastDay: "2026-10-06",
  },
  rows: [],
});

/** Utilization body for days=1 (for the daily_utilization_pct optional field). */
export const utilizationBody1 = (at = UTILIZATION_AT) => ({
  fleetId: "demo-rental-carshare",
  dimension: "location",
  days: 1,
  dataAsOf: "2026-10-06",
  computedAt: at,
  cacheAgeHours: 2.1,
  summary: {
    utilizationPct: 71.0,
    onRentHours: 568.0,
    availableHours: 800.0,
    vehiclesOnRentLastDay: 87,
    vehiclesIdleLastDay: 33,
    lastDay: "2026-10-06",
  },
  rows: [],
});

/** Gaps body for horizon=7. */
export const gapsBody = (at = GAPS_AT) => ({
  fleetId: "demo-rental-carshare",
  horizon: 7,
  dataAsOf: "2026-10-06",
  materialisedOn: "2026-10-06T04:30:00Z",
  computedAt: at,
  cacheAgeHours: 3.0,
  summary: {
    deficitLocations: 4,
    surplusLocations: 2,
    balancedLocations: 6,
    vehiclesShort: 11,
  },
  rows: [],
});

/** Utilization body for a depot fleet with basis:"trips" (G9-D5). */
export const depotUtilizationBody7 = (fleetId = "demo-lastmile-delivery", at = UTILIZATION_AT) => ({
  fleetId,
  basis: "trips",
  dimension: "location",
  days: 7,
  dataAsOf: "2026-10-06",
  computedAt: at,
  cacheAgeHours: 2.1,
  summary: {
    utilizationPct: 62.4,
    onRentHours: 420.0,
    availableHours: 672.0,
    vehiclesOnRentLastDay: 14,
    vehiclesIdleLastDay: 0,
    lastDay: "2026-10-06",
  },
  rows: [],
});
export function serveFi(mock: Mock, handlers: Partial<Record<FiRoute, () => Promise<Response>>>) {
  mock.mockImplementation((input: RequestInfo | URL) => {
    const u = new URL(String(input));
    const route = u.pathname.replace("/api/v1/fleet-intelligence", "") as FiRoute;
    const h = handlers[route];
    return h ? h() : Promise.reject(new Error(`unexpected ${u.pathname}`));
  });
}

/** Healthy responses on all nine routes. */
export const healthyFi = () => ({
  "/cpm": () => json(cpmBody()),
  "/cpm/outliers": () => json(outliersBody()),
  "/lifecycle": () => json(lifecycleBody()),
  "/actions": () => json(queueBody()),
  "/cost-actions": () => json({ data: [] }),
  "/recalls": () => json(recallsBody()),
  "/warranty/summary": () => json(warrantySummaryBody()),
  "/utilization": () => json(utilizationBody7()),
  "/gaps": () => json(gapsBody()),
});


/**
 * A mixed queue body with one cost item and one rebalancing item, both pending.
 * Used to test M4 (summary.awaitingDecision vs byFeature.cost.awaitingDecision):
 *   summary.awaitingDecision = 2, byFeature.cost.awaitingDecision = 1.
 */
export const queueBodyMixed = (at = QUEUE_AT) => {
  const base = queueBody(at);
  const rebalItem = {
    ...base.items[0],
    findingId: "AVX-FIND-TEST-002",
    feature: "rebalancing" as const,
    findingKind: "rebalancing.imbalance",
    headline: "Shift vehicles to short location",
    recommendedAction: {
      actionKind: "acknowledge_only",
      targetSystem: null,
      parameters: {},
      estimatedValueUsd: 800,
      estimatedValueBasis: null,
    },
  };
  return {
    ...base,
    items: [...base.items, rebalItem],
    summary: {
      ...base.summary,
      total: 2,
      awaitingDecision: 2,   // both items
      byStatus: { pending: 2 },
      byFeature: {
        cost: { total: 1, awaitingDecision: 1, informational: 0 },
        rebalancing: { total: 1, awaitingDecision: 1, informational: 0 },
      },
      pendingEstimatedValueUsd: 5000,
    },
  };
};


// ─── Recalls and Warranty fixtures (task 6.4) ────────────────────────────────

export const RECALLS_AT = "2026-10-10T10:00:00+00:00";
export const WARRANTY_AT = "2026-10-10T10:00:00+00:00";

/** Minimal /recalls body — one campaign, no open groundings. */
export const recallsBody = (at = RECALLS_AT) => ({
  available: true,
  computed_at: at,
  managed_as_of: "2026-10-09",
  fleet_id: "flt-contract",
  grounded_vehicles: 0,
  campaigns: [{
    campaign_id: "MRD-2024-001",
    recall_class: "safety",
    component: "High-voltage battery module",
    do_not_drive: true,
    safety_text: "Do not drive.",
    remedy_available_from: "2026-09-01",
    received_date: "2026-08-15",
    catalog_version: "3",
    confirmed: 3,
    population: 7,
    remedied: 1,
    completion_pct: 0.333,
    grounded: 0,
  }],
});

/** /warranty/summary body. */
export const warrantySummaryBody = (at = WARRANTY_AT) => ({
  available: true,
  computed_at: at,
  recovered_ytd_usd: 750,
  recovered_by_month: [
    { month: "2026-01", usd: 750 },
    { month: "2026-02", usd: 0 },
  ],
  coverage_expiring_30d_vehicles: 1,
});

/** Queue body with one pending warranty item (estimatedValueUsd=180). */
export const queueBodyWarranty = (at = QUEUE_AT) => ({
  queueState: "data",
  checkedAt: "2026-10-10T15:00:00Z",
  asOf: at,
  fleetsChecked: 1,
  items: [
    {
      findingId: "AVX-FIND-WTY-001",
      agentId: "agent-fi-recall-warranty",
      findingKind: "warranty.candidate",
      feature: "warranty",
      severity: "soon",
      confidence: "medium",
      headline: "File warranty claim for part replacement",
      detail: null,
      computedAt: at,
      expiresAt: null,
      agentVersion: "0.1.0",
      vin: null,
      location: null,
      recommendedAction: {
        actionKind: "file_warranty_claim",
        targetSystem: null,
        parameters: {},
        estimatedValueUsd: 180,
        estimatedValueBasis: "Candidate estimate",
      },
      informational: false,
      disclosureTxt: null,
      evidence: [],
      evidenceTotal: 0,
      queueStatus: "pending",
      statusReason: null,
      errorStatus: null,
      decision: null,
      autoApprovable: false,
      operatorRequiredReason: "Files a warranty claim",
    },
  ],
  summary: {
    total: 1,
    awaitingDecision: 1,
    informational: 0,
    byStatus: { pending: 1 },
    byFeature: {
      recall: { total: 0, awaitingDecision: 0, informational: 0 },
      warranty: { total: 1, awaitingDecision: 1, informational: 0 },
    },
    pendingEstimatedValueUsd: 180,
  },
  activity: [],
  activityTotal: 0,
  neverRan: [],
  agents: [
    { agentId: "agent-fi-recall-warranty", label: "Recall and warranty agent",
      state: "ran", lastRanAt: at, stale: false, components: [] },
  ],
});

/** A queue body where one warranty item has null estimatedValueUsd. */
export const queueBodyWarrantyNullValue = (at = QUEUE_AT) => {
  const base = queueBodyWarranty(at);
  return {
    ...base,
    items: base.items.map((i) => ({
      ...i,
      recommendedAction: { ...i.recommendedAction, estimatedValueUsd: null },
    })),
  };
};
