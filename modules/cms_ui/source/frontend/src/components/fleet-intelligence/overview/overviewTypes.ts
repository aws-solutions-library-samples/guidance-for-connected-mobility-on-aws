// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Data shape of each Fleet Intelligence overview tile. A tile source returns
// one of these inside TileResult (tileContract.ts).

import type { AgentArtifact } from "./tileContract";
import type { PairedBooking } from "../action-queue/actionQueueApi";

/** Same priority names as the existing action-queue screens. */
export type Priority = "Critical" | "High" | "Medium" | "Low";
export const PRIORITY_ORDER: Priority[] = ["Critical", "High", "Medium", "Low"];

/** Which feature, and so which full screen, an agent item belongs to. */
/**
 * "health" is AVX's vehicle health agent (Agent 2). Its Findings are informational in
 * Stage A (no recommended action), so they never count as pending; they appear in the
 * activity feed and on the Recalls & Coverage queue (AVX spec 2026-10-02-fi-action-queue-stage-a).
 */
export type Feature = "cost" | "rebalancing" | "recall" | "warranty" | "health" | "fleet-health";

/** Full screens the overview links to (existing routes in App.tsx). */
export const SCREEN_ROUTES = {
  costs: "/fleet-costs",
  costActions: "/fleet-costs/actions",
  rebalancing: "/fleet-rebalancing",
  rebalancingActions: "/fleet-rebalancing/actions",
  recallsAndCoverage: "/warranty",
  lifecycle: "/fleet-intelligence/lifecycle",
} as const;

/**
 * The Recommendations tab of Recalls & Coverage (WarrantyPage reads `?tab=`). Kept out of
 * SCREEN_ROUTES, which lists route paths (App.pageHeaders.test.ts reads it as such).
 */
export const RECALLS_RECOMMENDATIONS_ROUTE = `${SCREEN_ROUTES.recallsAndCoverage}?tab=recommendations`;

/**
 * The Service page's tabs (ServiceDashboard reads `?tab=`; AVX spec 2026-10-05
 * fi-fleet-health-stage-d D17). Agent 2's informational health items moved here from
 * Recalls & Coverage; the fleet-health agent's items are its Recommendations tab.
 */
export const SERVICE_ROUTE = "/alerts/maintenance";
export const SERVICE_HEALTH_ROUTE = `${SERVICE_ROUTE}?tab=health`;
export const SERVICE_RECOMMENDATIONS_ROUTE = `${SERVICE_ROUTE}?tab=recommendations`;

/** The full screen each feature's items open. */
export const FEATURE_ROUTE: Record<Feature, string> = {
  cost: SCREEN_ROUTES.costActions,
  rebalancing: SCREEN_ROUTES.rebalancingActions,
  recall: RECALLS_RECOMMENDATIONS_ROUTE,
  warranty: RECALLS_RECOMMENDATIONS_ROUTE,
  health: SERVICE_HEALTH_ROUTE,
  "fleet-health": SERVICE_RECOMMENDATIONS_ROUTE,
};

export interface QueueItem extends AgentArtifact {
  id: string;
  priority: Priority;
  feature: Feature;
  agent: string;
  recommendation: string;
  fleet: string;
  /** Estimated dollars, or null when the item's value isn't measured in dollars (safety). */
  estimated_value_usd: number | null;
  value_kind: "savings" | "recovery" | null;
  /**
   * Set when a guardrail forbids auto-approving the item (safety recall,
   * grounding a vehicle, filing a warranty claim). The operator must decide.
   */
  operator_required_reason: string | null;
  /** Vehicle identification number; null when the API item has none. Optional: absent from sample data. */
  vin?: string | null;
  /** Fleet the finding belongs to (item.fleetId from the API); null when absent. Optional: absent from sample data. */
  fleet_id?: string | null;
  /** Recommended action kind (item.recommendedAction.actionKind). Optional: absent from sample data. */
  action_kind?: string | null;
  /** Verbatim disclosure text from the API; null when absent. Optional: absent from sample data. */
  disclosure?: string | null;
  /** True when isTileApprovable passes for this item. Optional: absent from sample data. */
  tile_approvable?: boolean;
  /**
   * Ground-and-book: pairing for this single grounding row (set only when
   * wantsGroundAndBook passes; absent for old main_api answers without the field).
   * Spec 2026-11-02-fi-ground-book-return 4.1b.
   */
  paired_booking?: PairedBooking;
  /**
   * Set when the row stands for a group of recommendations (view=top `group`, spec
   * 2026-11-02-fi-tile-groups). `id` is then `group:<token>`, not a findingId.
   */
  group?: TileGroup | null;
}

/** A tile row's group: what the tile shows and which findings an approval reaches. */
export interface TileGroup {
  type: "fleet_health" | "recall_booking" | "move_pair";
  /** `?group=` token (groupToken) the screens filter on. */
  token: string;
  /** Recommendations in the group. */
  count: number;
  /** Vehicles, as the screen's group card counts them; null for move pairs. */
  vehicle_count: number | null;
  member_ids: string[];
  /** Member VINs by findingId (null when a member has none). */
  member_vins: Record<string, string | null>;
  fleet_ids: string[];
  /** Each distinct disclosure, verbatim. */
  disclosures: string[];
  /** Fleet health: the fault codes every member names; absent or [] when none (issue 2026-11-07). */
  fault_codes?: string[];
  /**
   * Ground-and-book: pairings keyed by findingId for group members that pass
   * wantsGroundAndBookFor (ground_vehicle + non-null pairedBooking). Absent when
   * no members have pairings or when the API answer predates this field.
   * Spec 2026-11-02-fi-ground-book-return 4.1b.
   */
  member_bookings?: Record<string, PairedBooking>;
}

/**
 * The Action Queue tile's figures over every item awaiting a decision, from the route's
 * `summary.byFeature[*].awaiting` (issue 2026-10-24-fi-queue-incomplete-carshare,
 * overview-followup D6). `items` then holds only the highest-priority ones.
 */
export interface ActionQueueCounts {
  pending: number;
  needs_you: number;
  agents: number;
  savings_usd: number;
  recovery_usd: number;
  by_priority: Record<Priority, { count: number; value_usd: number }>;
  /**
   * Items awaiting a decision per feature (`summary.byFeature[f].awaitingDecision`). The tile
   * names each Action Queue screen's share when it shows only the top items. Absent from
   * sample data.
   */
  by_feature?: Partial<Record<Feature, number>>;
}

export interface ActionQueueData {
  items: QueueItem[];
  /** Absent (sample data, or a main_api older than `view`): the tile counts `items`. */
  counts?: ActionQueueCounts;
  /**
   * Agents that could put items in this queue and have never run. With none pending
   * and some not run, the tile says which have not run rather than "Nothing pending"
   * (PRD Must Have 4: empty only when the source was read).
   */
  not_run?: string[];
}

export interface RecallData {
  open_recalls: number;
  /**
   * Vehicles whose service record has the fault code associated with the recall
   * (a fault code on file — may come from a service visit, not live telemetry).
   */
  confirmed: number;
  /**
   * Vehicles in the recall's VIN range that have no confirming fault code on record.
   * Shown separately because the risk profile differs from confirmed vehicles.
   */
  population: number;
  /** 0..100 */
  completion_pct: number;
  grounded_vehicles: number;
  awaiting_decision: number | null;
  /** Vehicles whose recall remedy is done. Optional: drives the KPI band's donut. */
  remedied_vehicles?: number;
}

// In CostData and CostOutlier, `null` means the source does not provide the field: the tile shows
// "Unavailable" in its place, never 0 or a made-up value (spec § Phase 2, Decision 3).

export interface CostOutlier {
  /** The vehicle's identifier as the source names it (a VIN in the sample, a vehicleId from the API). */
  vin: string;
  model: string | null;
  fleet: string | null;
  cost_per_mile: number;
  /** Percent above the fleet's cost per mile (used for sorting; display uses ratio_cohort). */
  deviation_pct: number | null;
  /** Ratio of this vehicle's CPM to the fleet-model median (ratioCohort from /cpm/outliers). */
  ratio_cohort?: number | null;
}

export interface CostData {
  /** Null when the source was read but the scope has no miles: shown as empty, not unavailable. */
  cost_per_mile: number | null;
  /** The period cost_per_mile covers, e.g. "Last 12 months". Optional; shown under the number. */
  period_label?: string;
  baseline_cost_per_mile: number | null;
  baseline_label: string;
  tco_this_month_usd: number | null;
  /** Null when the outlier source didn't load; the rest of the tile still shows. */
  outliers: CostOutlier[] | null;
  awaiting_decision: number | null;
  /** Count of recorded cost actions from GET /cost-actions. Null when unavailable. G6-D8. */
  recorded_actions?: number | null;
  /** True when GET /cost-actions applied its 200-row cap; show "≥200" in that case. */
  recorded_actions_capped?: boolean;
  /** Weekly fleet cost per mile, oldest first; the last point is the current value. Optional. */
  weekly_cost_per_mile?: { week_start: string; cost_per_mile: number }[];
}

/**
 * One fleet's utilization: on-rent hours over available hours for rental fleets,
 * or trip hours inside the duty window for depot fleets (G9-D5).
 */
export interface FleetUtilizationData {
  /** 0..100 */
  utilization_pct: number;
  target_pct: number;
  /**
   * Surplus-location count from /gaps. Null for depot fleets (no gaps analysis applies).
   * Never 0 when the source is absent — shown as N/A for depot fleets (G9-D5).
   */
  locations_too_many: number | null;
  /**
   * Deficit-location count from /gaps. Null for depot fleets.
   */
  locations_too_few: number | null;
  /**
   * Vehicles short at under-supplied locations. Null for depot fleets.
   */
  demand_gap_vehicles_7d: number | null;
  awaiting_decision: number | null;
  /** Daily fleet utilization for the last 7 days, oldest first. Optional. */
  daily_utilization_pct?: { date: string; utilization_pct: number }[];
  /**
   * The fleet these figures are for. Set on "All my fleets"; absent when the user picked the fleet.
   */
  fleet_name?: string;
  /**
   * How utilization was computed: `"on_rent"` (rental) or `"trips"` (depot).
   * Absent for rental fleets (backward compat).
   */
  basis?: string;
}

/** One rental or car-share fleet's figures on "All my fleets", named. */
export type FleetUtilizationEntry = { fleet_id: string; fleet_name: string } & (
  | { state: "data"; as_of: string; data: FleetUtilizationData }
  | { state: "unavailable"; reason: string }
);

/**
 * "All my fleets" when the user can see two or more rental or car-share fleets: each fleet's
 * figures, named, in the fleet list's order. There is no combined figure.
 */
export interface UtilizationByFleetData {
  by_fleet: FleetUtilizationEntry[];
  target_pct: number;
  /** Rebalancing items waiting, summed over the fleets; null when any fleet's count is unknown. */
  awaiting_decision: number | null;
  /**
   * True when the fleet list includes at least one rental-typed fleet.
   * False (depot-only list): awaiting_decision is N/A, not unknown (W-c2-2).
   */
  has_rental?: boolean;
}

export type UtilizationData = FleetUtilizationData | UtilizationByFleetData;

export function isByFleet(d: UtilizationData): d is UtilizationByFleetData {
  return Array.isArray((d as Partial<UtilizationByFleetData>).by_fleet);
}

export interface WarrantyData {
  /**
   * Dollars potentially recoverable from pending warranty queue items.
   * Null when any pending item has no estimated value (shown as "Unavailable",
   * never as $0, so the operator knows the figure is incomplete).
   */
  recoverable_usd: number | null;
  recovered_ytd_usd: number;
  coverage_expiring_30d_vehicles: number;
  awaiting_decision: number | null;
  /** Recovered dollars per completed month this year, oldest first; they sum to recovered_ytd_usd. Optional. */
  recovered_by_month?: { month: string; usd: number }[];
}

export interface LifecycleTileData {
  sell_now: number;
  sell_soon: number;
  total_vehicles: number;
}

export interface FeedEntry extends AgentArtifact {
  id: string;
  agent: string;
  feature: Feature;
  message: string;
  tone: "error" | "warning" | "success" | "info";
}

export interface ActivityFeedData {
  entries: FeedEntry[];
  /** Total matching events across all pages (activityTotal from the API; absent from
   * older main_api that caps at 100 with no total). */
  total?: number;
}

/** Full paged Agent activity screen (spec 2026-10-29-fi-agent-activity-paging D4). */
export const ACTIVITY_ROUTE = '/fleet-intelligence/activity';

export interface OverviewTileData {
  actionQueue: ActionQueueData;
  recalls: RecallData;
  cost: CostData;
  utilization: UtilizationData;
  warranty: WarrantyData;
  lifecycle: LifecycleTileData;
  activity: ActivityFeedData;
}

export type TileId = keyof OverviewTileData;

/** Top-to-bottom order (PRD Must Have 1). */
export const TILE_ORDER: TileId[] = [
  "actionQueue",
  "recalls",
  "cost",
  "utilization",
  "warranty",
  "lifecycle",
  "activity",
];
