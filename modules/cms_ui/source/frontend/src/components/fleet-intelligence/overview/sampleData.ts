// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Sample data for the Fleet Intelligence overview stub (spec
// 2026-10-01-fi-overview-dashboard, Phase 1). Loaded ONLY by the dynamic import
// in overviewSources.ts, behind the dev-server + VITE_FI_OVERVIEW_SAMPLE_DATA
// gate; a production build drops it. Never import this module anywhere else.
//
// One model feeds every tile, so the numbers agree across tiles: each tile's
// "awaiting your decision" count is the number of queue items from its feature,
// warranty "recoverable" is the sum of the pending claims, and the rebalancing
// moves add up to the 7-day demand gap.
//
// Rules (PRD Must Have 9): Meridian models and MRD VINs only, the planned demo
// fleets, no "simulated" labels, no NHTSA-format campaign IDs.

import type { TileResult } from "./tileContract";
import type {
  Feature,
  FeedEntry,
  FleetUtilizationData,
  OverviewTileData,
  QueueItem,
  TileId,
} from "./overviewTypes";
import type { ConfidenceLabel } from "./tileContract";

export const SAMPLE_FLEETS = [
  { name: "Rental / car share", vehicles: 3000 },
  { name: "Last-mile delivery", vehicles: 800 },
  { name: "Field service", vehicles: 300 },
  { name: "City / public sector", vehicles: 150 },
];

const AGENTS: Record<Feature, { name: string; version: string }> = {
  cost: { name: "Cost agent", version: "cost-agent 1.4.0" },
  rebalancing: { name: "Rebalancing agent", version: "rebalancing-agent 1.1.2" },
  recall: { name: "Recall & warranty agent", version: "recall-warranty-agent 0.9.3" },
  warranty: { name: "Recall & warranty agent", version: "recall-warranty-agent 0.9.3" },
  health: { name: "Vehicle health agent", version: "tier2-health 0.1.0" },
  "fleet-health": { name: "Fleet health agent", version: "fi-fleet-health 0.1.0" },
};

const RECALL_CAMPAIGN = "MRD-2026-014";
const CONFIRMED_BY_TELEMETRY = 41;
const MATCHED_BY_VIN_ONLY = 162;

const REBALANCE_MOVES = [
  { from: "Downtown", to: "Airport", vehicles: 40, savings: 12400, priority: "High" as const, minute: 20, confidence: "high" as ConfidenceLabel },
  { from: "Harbor", to: "University", vehicles: 12, savings: 3100, priority: "Medium" as const, minute: 21, confidence: "medium" as ConfidenceLabel },
];

// Weekly fleet cost per mile over the last 13 weeks (about 90 days), oldest first. The last
// week is the current value, and the 90-day baseline is their mean.
const WEEKLY_COST_PER_MILE = [0.381, 0.384, 0.38, 0.383, 0.385, 0.382, 0.386, 0.384, 0.387, 0.391, 0.396, 0.405, 0.412];
const FLEET_COST_PER_MILE = WEEKLY_COST_PER_MILE[WEEKLY_COST_PER_MILE.length - 1];
const BASELINE_COST_PER_MILE =
  Math.round((WEEKLY_COST_PER_MILE.reduce((a, b) => a + b, 0) / WEEKLY_COST_PER_MILE.length) * 1000) / 1000;

// Daily fleet utilization, last 7 days, oldest first; the last day is the current value.
const DAILY_UTILIZATION = [74, 73, 70, 69, 72, 70, 71];
const UTILIZATION_TARGET = 80;

// Recall vehicles whose remedy is done; completion = remedied / (remedied + open).
const REMEDIED_VEHICLES = 361;

// Recovered warranty dollars per month (Jan..Dec); only completed months of the run year count.
const RECOVERED_BY_MONTH = [14200, 15950, 13800, 17400, 16100, 18900, 15300, 17650, 19020, 16480, 15730, 17110];
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

const OUTLIERS = [
  { vin: "MRDCW4EB8PB022761", model: "Crestwind", fleet: "Field service", cost_per_mile: 0.71 },
  { vin: "MRDAZ3EA8SA310455", model: "Azimuth", fleet: "Rental / car share", cost_per_mile: 0.66 },
  { vin: "MRDWR2EB6PB118042", model: "Windrose", fleet: "Field service", cost_per_mile: 0.63 },
];

/**
 * The night the sample agents ran: today, or yesterday before 6 AM, so no
 * sample timestamp is ever in the future.
 */
function runDay(now: Date): Date {
  const d = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  if (now.getTime() - d.getTime() < 6 * 3600_000) d.setDate(d.getDate() - 1);
  return d;
}

export function buildSampleData(now: Date = new Date()): {
  /** The sample's utilization is one fleet's figure. */
  data: OverviewTileData & { utilization: FleetUtilizationData };
  as_of: Record<TileId, string>;
} {
  const day = runDay(now);
  const at = (h: number, m: number) => {
    const t = new Date(day);
    t.setHours(h, m, 0, 0);
    return t.toISOString();
  };

  const item = (
    id: string,
    feature: Feature,
    fields: Omit<QueueItem, "id" | "feature" | "agent" | "agent_version">,
  ): QueueItem => ({
    id,
    feature,
    agent: AGENTS[feature].name,
    agent_version: AGENTS[feature].version,
    ...fields,
  });

  const items: QueueItem[] = [
    item("q-recall-ground", "recall", {
      priority: "Critical",
      recommendation: `Ground MRDTW2EA8RA104218 (Trailwind) until the ${RECALL_CAMPAIGN} remedy is done`,
      fleet: "Last-mile delivery",
      estimated_value_usd: null,
      value_kind: null,
      operator_required_reason: "Grounds a vehicle",
      computed_at: at(2, 41),
      confidence: "high",
      evidence: [
        "High-voltage contactor fault on 3 of the last 4 trips",
        `VIN is in the ${RECALL_CAMPAIGN} range`,
      ],
    }),
    item("q-recall-remedy", "recall", {
      priority: "Critical",
      recommendation: `Schedule the ${RECALL_CAMPAIGN} remedy for the ${CONFIRMED_BY_TELEMETRY} vehicles confirmed by telemetry`,
      fleet: "2 fleets",
      estimated_value_usd: null,
      value_kind: null,
      operator_required_reason: "Safety recall",
      computed_at: at(2, 40),
      confidence: "high",
      evidence: [`${CONFIRMED_BY_TELEMETRY} vehicles report the recalled fault code`],
    }),
    item("q-warranty-azimuth", "warranty", {
      priority: "High",
      recommendation: "File a warranty claim: Azimuth drive-unit bearing, 6 vehicles",
      fleet: "Rental / car share",
      estimated_value_usd: 18600,
      value_kind: "recovery",
      operator_required_reason: "Files a warranty claim",
      computed_at: at(2, 45),
      confidence: "high",
      evidence: ["6 bearing replacements within the 8-year drive-unit warranty"],
    }),
    item("q-warranty-windrose", "warranty", {
      priority: "Medium",
      recommendation: "File a warranty claim: Windrose charge-port actuator, 9 vehicles",
      fleet: "Field service",
      estimated_value_usd: 4050,
      value_kind: "recovery",
      operator_required_reason: "Files a warranty claim",
      computed_at: at(2, 45),
      confidence: "high",
      evidence: ["9 actuator replacements within the 3-year basic warranty"],
    }),
    item("q-cost-charging", "cost", {
      priority: "High",
      recommendation: "Move 14 delivery vans to off-peak depot charging (11 PM to 6 AM)",
      fleet: "Last-mile delivery",
      estimated_value_usd: 35280,
      value_kind: "savings",
      operator_required_reason: null,
      computed_at: at(2, 1),
      confidence: "high",
      evidence: ["68% of these vans' charging is at the peak rate"],
    }),
    item("q-cost-routes", "cost", {
      priority: "Medium",
      recommendation: "Reassign the 2 highest-cost Field service vehicles to shorter routes",
      fleet: "Field service",
      estimated_value_usd: 9600,
      value_kind: "savings",
      operator_required_reason: null,
      computed_at: at(2, 2),
      confidence: "medium",
      evidence: ["MRDCW4EB8PB022761 and MRDWR2EB6PB118042 run over 50% above fleet cost per mile"],
    }),
    item("q-cost-tariff", "cost", {
      priority: "Low",
      recommendation: "Switch City / public sector depots to the time-of-use tariff",
      fleet: "City / public sector",
      estimated_value_usd: 4800,
      value_kind: "savings",
      operator_required_reason: null,
      computed_at: at(2, 3),
      confidence: "medium",
      evidence: ["Depot load is 80% overnight"],
    }),
    ...REBALANCE_MOVES.map((m) =>
      item(`q-rebalance-${m.to.toLowerCase()}`, "rebalancing", {
        priority: m.priority,
        recommendation: `Move ${m.vehicles} vehicles from ${m.from} to ${m.to} within 7 days`,
        fleet: "Rental / car share",
        estimated_value_usd: m.savings,
        value_kind: "savings",
        operator_required_reason: null,
        computed_at: at(2, m.minute),
        confidence: m.confidence,
        evidence: [`${m.to} demand forecast exceeds its vehicles by ${m.vehicles}`],
      }),
    ),
  ];

  const countFor = (f: Feature) => items.filter((i) => i.feature === f).length;
  const recoverable = items
    .filter((i) => i.value_kind === "recovery")
    .reduce((sum, i) => sum + (i.estimated_value_usd ?? 0), 0);
  const demandGap = REBALANCE_MOVES.reduce((sum, m) => sum + m.vehicles, 0);
  const totalVehicles = SAMPLE_FLEETS.reduce((sum, f) => sum + f.vehicles, 0);

  const feedEntry = (
    id: string,
    feature: Feature,
    computed_at: string,
    message: string,
    tone: FeedEntry["tone"],
  ): FeedEntry => ({
    id,
    feature,
    agent: AGENTS[feature].name,
    agent_version: AGENTS[feature].version,
    computed_at,
    message,
    tone,
    confidence: "high",
    evidence: [],
  });

  const entries: FeedEntry[] = [
    feedEntry("f-util", "rebalancing", at(5, 30), `Utilization is ${DAILY_UTILIZATION[DAILY_UTILIZATION.length - 1]}% against an ${UTILIZATION_TARGET}% target. Airport and University are short of vehicles.`, "warning"),
    feedEntry("f-claims", "warranty", at(2, 45), `Drafted 2 warranty claims worth $${recoverable.toLocaleString("en-US")}. Filing them needs your approval.`, "warning"),
    feedEntry("f-ground", "recall", at(2, 41), `Recommended grounding MRDTW2EA8RA104218 under ${RECALL_CAMPAIGN}. Needs your decision.`, "error"),
    feedEntry("f-confirm", "recall", at(2, 40), `Telemetry confirms the ${RECALL_CAMPAIGN} fault on ${CONFIRMED_BY_TELEMETRY} vehicles. ${MATCHED_BY_VIN_ONLY} more match by VIN only.`, "error"),
    feedEntry("f-forecast", "rebalancing", at(2, 20), `Forecast ${demandGap} vehicles short at Airport and University over the next 7 days. Recommended ${REBALANCE_MOVES.length} moves.`, "info"),
    feedEntry("f-auto", "cost", at(2, 5), "Auto-approved by rule: tire rotation for 6 City / public sector vehicles ($640).", "success"),
    feedEntry("f-cpm", "cost", at(2, 0), `Cost per mile is ${((FLEET_COST_PER_MILE / BASELINE_COST_PER_MILE - 1) * 100).toFixed(1)}% above its 90-day baseline. Largest driver: peak-rate depot charging in Last-mile delivery.`, "warning"),
  ];

  const latest = (isos: string[]) => isos.reduce((a, b) => (a > b ? a : b));
  const daysBefore = (n: number) => {
    const d = new Date(day);
    d.setDate(d.getDate() - n);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  };
  const weeklyCpm = WEEKLY_COST_PER_MILE.map((v, i) => ({
    week_start: daysBefore(7 * (WEEKLY_COST_PER_MILE.length - 1 - i)),
    cost_per_mile: v,
  }));
  const dailyUtil = DAILY_UTILIZATION.map((v, i) => ({ date: daysBefore(DAILY_UTILIZATION.length - 1 - i), utilization_pct: v }));
  const recoveredByMonth = RECOVERED_BY_MONTH.slice(0, day.getMonth()).map((usd, i) => ({ month: MONTHS[i], usd }));
  const openRecallVehicles = CONFIRMED_BY_TELEMETRY + MATCHED_BY_VIN_ONLY;

  return {
    data: {
      actionQueue: { items },
      recalls: {
        open_recalls: 3,
        confirmed: CONFIRMED_BY_TELEMETRY,
        population: MATCHED_BY_VIN_ONLY,
        completion_pct: Math.round((REMEDIED_VEHICLES / (REMEDIED_VEHICLES + openRecallVehicles)) * 100),
        grounded_vehicles: 2,
        awaiting_decision: countFor("recall"),
        remedied_vehicles: REMEDIED_VEHICLES,
      },
      cost: {
        cost_per_mile: FLEET_COST_PER_MILE,
        // The headline is the latest weekly point.
        period_label: "This week",
        baseline_cost_per_mile: BASELINE_COST_PER_MILE,
        baseline_label: "90-day baseline",
        tco_this_month_usd: 1232498,
        outliers: OUTLIERS.map((o) => ({
          ...o,
          deviation_pct: Math.round((o.cost_per_mile / FLEET_COST_PER_MILE - 1) * 100),
        })),
        awaiting_decision: countFor("cost"),
        weekly_cost_per_mile: weeklyCpm,
      },
      utilization: {
        utilization_pct: DAILY_UTILIZATION[DAILY_UTILIZATION.length - 1],
        target_pct: UTILIZATION_TARGET,
        locations_too_many: 3,
        locations_too_few: 2,
        demand_gap_vehicles_7d: demandGap,
        awaiting_decision: countFor("rebalancing"),
        daily_utilization_pct: dailyUtil,
      },
      warranty: {
        recoverable_usd: recoverable,
        recovered_ytd_usd: recoveredByMonth.reduce((sum, m) => sum + m.usd, 0),
        coverage_expiring_30d_vehicles: 37,
        awaiting_decision: countFor("warranty"),
        recovered_by_month: recoveredByMonth,
      },
      lifecycle: { sell_now: 18, sell_soon: 64, total_vehicles: totalVehicles },
      activity: { entries },
    },
    as_of: {
      actionQueue: latest(items.map((i) => i.computed_at)),
      recalls: at(2, 40),
      cost: at(2, 0),
      utilization: at(5, 30),
      warranty: at(2, 45),
      lifecycle: at(3, 0),
      activity: latest(entries.map((e) => e.computed_at)),
    },
  };
}

/** The sample result for one tile. */
export function sampleResult<K extends TileId>(tile: K, now: Date = new Date()): TileResult<OverviewTileData[K]> {
  const { data, as_of } = buildSampleData(now);
  return { state: "data", as_of: as_of[tile], data: data[tile] };
}
