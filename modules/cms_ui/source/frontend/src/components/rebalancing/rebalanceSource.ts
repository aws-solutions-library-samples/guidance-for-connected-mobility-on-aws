// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Data source for the Fleet Rebalancing screen (Stage E, task 7.3).
// Reads five fleet-scoped Fleet Intelligence routes:
//   /utilization, /locations, /demand, /gaps, /moves
// under /api/v1/fleet-intelligence/.
//
// Each parse function returns {state:'data', ...} or {state:'unavailable', reason}.
// A body with unavailable:true is never rendered as a number:
//   reason is read from `reason`, then `depot_message`, then UNEXPECTED_SHAPE_REASON.
// A missing figure stays null, never 0 (spec D14).
// Distances are shown in miles (spec D9).

import { getApiEndpoint } from "../../config/api";
import { authFetch } from "../../utils/authFetch";
import { formatMiles } from "../../utils/units";
import { UNEXPECTED_SHAPE_REASON, UTILIZATION_APPLIES_TO } from "../fleet-intelligence/overview/fiApiSources";
import { SOURCE_FAILED_REASON } from "../fleet-intelligence/overview/tileContract";

// ── Route paths ────────────────────────────────────────────────────────────────

const FI_BASE = "/api/v1/fleet-intelligence";

export const UTILIZATION_PATH = `${FI_BASE}/utilization` as const;
export const LOCATIONS_PATH = `${FI_BASE}/locations` as const;
export const DEMAND_PATH = `${FI_BASE}/demand` as const;
export const GAPS_PATH = `${FI_BASE}/gaps` as const;
export const MOVES_PATH = `${FI_BASE}/moves` as const;

// ── Constants ──────────────────────────────────────────────────────────────────

/**
 * Shown in the depot view where the forecast and move tabs would be (G9-D5).
 * Depot fleets (delivery, field service, city) have trip-based utilization
 * (`basis === "trips"` on /utilization) but no demand forecast or moves.
 *
 * The route's `depot_message` on /demand and /gaps now carries this exact sentence
 * from the backend; use it directly when it appears (issue 2026-10-21).
 * The dashboard detects a depot fleet by `basis === "trips"` on the data response,
 * not by any unavailable message.
 */
export const DEPOT_UNAVAILABLE_MESSAGE =
  "Demand forecasts and moves apply to rental and car-share fleets.";

// ── Display helpers ────────────────────────────────────────────────────────────

/**
 * Format a distance in miles for display, e.g. formatDistance(12.4) → "12.4 mi".
 * (spec D9: distances in miles)
 */
export function formatDistance(miles: number): string {
  // utils/units owns the unit suffix (units-guard).
  return formatMiles(miles, 1);
}

// ── Internal utilities ─────────────────────────────────────────────────────────

const isFiniteNum = (v: unknown): v is number =>
  typeof v === "number" && Number.isFinite(v);

const numOrNull = (v: unknown): number | null =>
  isFiniteNum(v) ? (v as number) : null;

const strOrNull = (v: unknown): string | null =>
  typeof v === "string" && v ? v : null;

function asObj(v: unknown): Record<string, unknown> | null {
  if (!v || typeof v !== "object" || Array.isArray(v)) return null;
  return v as Record<string, unknown>;
}

const unav = (reason: string) => ({ state: "unavailable" as const, reason });

/** Backend reason codes from lifecycle_cache.py, mapped to UI sentences. */
const REBALANCING_UNAVAILABLE_SENTENCES: Record<string, string> = {
  not_computed: "Rebalancing data hasn't been computed yet.",
  stale: "Rebalancing data is out of date, so it isn't shown.",
  read_failed: "Rebalancing data couldn't be read.",
  unexpected_shape: "Rebalancing data couldn't be read.",
};

/**
 * When a route body has unavailable:true, extract the human-readable reason.
 * Prefers `reason`; a depot body with a `depot_message` uses that sentence
 * directly (the API now sends the right sentence for each route); otherwise
 * UNEXPECTED_SHAPE_REASON.
 */
function readUnavailableReason(b: Record<string, unknown>): string {
  if (typeof b.reason === "string" && b.reason) {
    return REBALANCING_UNAVAILABLE_SENTENCES[b.reason] ?? b.reason;
  }
  // Use the API's depot_message directly — it carries the right sentence per route
  // (G9-D4 backend: /demand and /gaps → "Demand forecasts…"; /utilization neither →
  //  "Fleet utilization applies to rental, car-share and depot fleets.").
  if (typeof b.depot_message === "string" && b.depot_message) return b.depot_message;
  return UNEXPECTED_SHAPE_REASON;
}

function base(path: string): string {
  return `${getApiEndpoint().replace(/\/$/, "")}${path}`;
}

async function getFiJson(
  path: string,
  qs: URLSearchParams,
): Promise<Record<string, unknown> | null> {
  const url = qs.toString() ? `${base(path)}?${qs}` : base(path);
  const r = await authFetch(url);
  if (!r.ok) return null;
  const body: unknown = await r.json();
  return asObj(body);
}

// ── Utilization ────────────────────────────────────────────────────────────────

export interface UtilizationSummary {
  utilizationPct: number | null;
  onRentHours: number | null;
  availableHours: number | null;
  vehiclesOnRentLastDay: number | null;
  vehiclesIdleLastDay: number | null;
  lastDay: string | null;
}

export interface UtilizationRow {
  onRentHours: number | null;
  availableHours: number | null;
  /** null when availableHours is 0; never a synthesised 0. */
  utilizationPct: number | null;
  [key: string]: unknown;
}

export type UtilizationRead =
  | {
      state: "unavailable";
      reason: string;
      /**
       * The fleet's kind when known: `"rental"`, `"depot"` or `"neither"`.
       * Present on every 200 answer from /utilization (G9-D7); absent when the fleet
       * record itself is unreadable (network error, 500).
       */
      fleetKind?: "rental" | "depot" | "neither";
    }
  | {
      state: "data";
      fleetId: string;
      dimension: string;
      days: number;
      dataAsOf: string | null;
      computedAt: string | null;
      cacheAgeHours: number | null;
      summary: UtilizationSummary | null;
      rows: UtilizationRow[];
      /**
       * How the utilization was computed: `"on_rent"` (rental fleet — on-rent hours over
       * available hours) or `"trips"` (depot fleet — trip hours inside the duty window).
       * Absent for older cached responses, treated as `"on_rent"`.
       */
      basis?: string;
      /**
       * The fleet's kind: `"rental"`, `"depot"` or `"neither"` (G9-D7).
       * Present on every 200 answer from /utilization that carries a readable kind.
       * The page renders the rental layout only when this is `"rental"`.
       */
      fleetKind?: "rental" | "depot" | "neither";
    };

function parseUtilizationSummary(s: unknown): UtilizationSummary | null {
  const o = asObj(s);
  if (!o) return null;
  return {
    utilizationPct: numOrNull(o.utilizationPct),
    onRentHours: numOrNull(o.onRentHours),
    availableHours: numOrNull(o.availableHours),
    vehiclesOnRentLastDay: numOrNull(o.vehiclesOnRentLastDay),
    vehiclesIdleLastDay: numOrNull(o.vehiclesIdleLastDay),
    lastDay: strOrNull(o.lastDay),
  };
}

function parseUtilizationRow(r: unknown): UtilizationRow {
  const o = asObj(r) ?? {};
  return {
    ...o,
    onRentHours: numOrNull(o.onRentHours),
    availableHours: numOrNull(o.availableHours),
    utilizationPct: numOrNull(o.utilizationPct),
  };
}

function parseFleetKind(v: unknown): "rental" | "depot" | "neither" | undefined {
  return v === "rental" || v === "depot" || v === "neither"
    ? (v as "rental" | "depot" | "neither")
    : undefined;
}

export function parseUtilization(body: unknown): UtilizationRead {
  const b = asObj(body);
  if (!b) return unav(UNEXPECTED_SHAPE_REASON);
  const fleetKind = parseFleetKind(b.fleetKind);
  if (b.unavailable === true) {
    const unavResult = unav(readUnavailableReason(b));
    return fleetKind !== undefined ? { ...unavResult, fleetKind } : unavResult;
  }
  if (typeof b.fleetId !== "string" || !b.fleetId) return unav(UNEXPECTED_SHAPE_REASON);
  return {
    state: "data",
    fleetId: b.fleetId,
    dimension: typeof b.dimension === "string" ? b.dimension : "location",
    days: isFiniteNum(b.days) ? (b.days as number) : 7,
    dataAsOf: strOrNull(b.dataAsOf),
    computedAt: strOrNull(b.computedAt),
    cacheAgeHours: numOrNull(b.cacheAgeHours),
    summary: parseUtilizationSummary(b.summary),
    rows: Array.isArray(b.rows) ? (b.rows as unknown[]).map(parseUtilizationRow) : [],
    ...(typeof b.basis === "string" && b.basis ? { basis: b.basis } : {}),
    ...(fleetKind !== undefined ? { fleetKind } : {}),
  };
}

export async function fetchUtilization(params: {
  fleetId: string;
  dimension?: string;
  days?: number;
  locationId?: string;
}): Promise<UtilizationRead> {
  try {
    const qs = new URLSearchParams({ fleetId: params.fleetId });
    if (params.dimension) qs.set("dimension", params.dimension);
    if (params.days !== undefined) qs.set("days", String(params.days));
    if (params.locationId) qs.set("locationId", params.locationId);
    const b = await getFiJson(UTILIZATION_PATH, qs);
    if (!b) return unav(SOURCE_FAILED_REASON);
    return parseUtilization(b);
  } catch {
    return unav(SOURCE_FAILED_REASON);
  }
}

// ── Locations ──────────────────────────────────────────────────────────────────

export interface LocationItem {
  locationId: string;
  name: string;
  metro: string | null;
  district: string | null;
  locationType: string | null;
  latitude: number | null;
  longitude: number | null;
  parkingSpaces: number | null;
  assignedVehicles: number | null;
  createdAt: string | null;
}

export type LocationsRead =
  | { state: "unavailable"; reason: string }
  | {
      state: "data";
      fleetId: string;
      /**
       * The route's `rebalancing` flag: true only when the FI Lambda says rebalancing applies
       * to this fleet (a rental fleet). Anything but a literal true reads false.
       */
      rebalancing: boolean;
      locations: LocationItem[];
      cachedAt: string | null;
    };

function parseLocationItem(r: unknown): LocationItem {
  const o = asObj(r) ?? {};
  return {
    locationId: strOrNull(o.locationId) ?? "",
    name: strOrNull(o.name) ?? strOrNull(o.locationName) ?? "",
    metro: strOrNull(o.metro),
    district: strOrNull(o.district),
    locationType: strOrNull(o.locationType),
    latitude: numOrNull(o.latitude),
    longitude: numOrNull(o.longitude),
    parkingSpaces: numOrNull(o.parkingSpaces),
    assignedVehicles: numOrNull(o.assignedVehicles),
    createdAt: strOrNull(o.createdAt),
  };
}

export function parseLocations(body: unknown): LocationsRead {
  const b = asObj(body);
  if (!b) return unav(UNEXPECTED_SHAPE_REASON);
  if (b.unavailable === true) return unav(readUnavailableReason(b));
  if (typeof b.fleetId !== "string" || !b.fleetId) return unav(UNEXPECTED_SHAPE_REASON);
  if (!Array.isArray(b.locations)) return unav(UNEXPECTED_SHAPE_REASON);
  return {
    state: "data",
    fleetId: b.fleetId,
    rebalancing: b.rebalancing === true,
    locations: (b.locations as unknown[]).map(parseLocationItem),
    cachedAt: strOrNull(b.cachedAt),
  };
}

export async function fetchLocations(fleetId: string): Promise<LocationsRead> {
  try {
    const qs = new URLSearchParams({ fleetId });
    const b = await getFiJson(LOCATIONS_PATH, qs);
    if (!b) return unav(SOURCE_FAILED_REASON);
    return parseLocations(b);
  } catch {
    return unav(SOURCE_FAILED_REASON);
  }
}

// ── Demand ────────────────────────────────────────────────────────────────────

export interface DemandRow {
  locationId: string | null;
  locationName: string | null;
  forecastDate: string | null;
  forecastHours: number | null;
  pickupHours: number | null;
  /** Verbatim method string from the source (spec D6). */
  method: string | null;
  /** null for NaN (spec D6). */
  mape28d: number | null;
}

export type DemandRead =
  | { state: "unavailable"; reason: string }
  | {
      state: "data";
      fleetId: string;
      days: number;
      runDate: string | null;
      dataAsOf: string | null;
      computedAt: string | null;
      cacheAgeHours: number | null;
      rows: DemandRow[];
    };

function parseDemandRow(r: unknown): DemandRow {
  const o = asObj(r) ?? {};
  return {
    locationId: strOrNull(o.locationId),
    locationName: strOrNull(o.locationName),
    forecastDate: strOrNull(o.forecastDate),
    forecastHours: numOrNull(o.forecastHours),
    pickupHours: numOrNull(o.pickupHours),
    method: strOrNull(o.method),
    mape28d: numOrNull(o.mape28d),
  };
}

export function parseDemand(body: unknown): DemandRead {
  const b = asObj(body);
  if (!b) return unav(UNEXPECTED_SHAPE_REASON);
  if (b.unavailable === true) return unav(readUnavailableReason(b));
  if (typeof b.fleetId !== "string" || !b.fleetId) return unav(UNEXPECTED_SHAPE_REASON);
  return {
    state: "data",
    fleetId: b.fleetId,
    days: isFiniteNum(b.days) ? (b.days as number) : 7,
    runDate: strOrNull(b.runDate),
    dataAsOf: strOrNull(b.dataAsOf),
    computedAt: strOrNull(b.computedAt),
    cacheAgeHours: numOrNull(b.cacheAgeHours),
    rows: Array.isArray(b.rows) ? (b.rows as unknown[]).map(parseDemandRow) : [],
  };
}

export async function fetchDemand(params: {
  fleetId: string;
  days?: number;
  locationId?: string;
}): Promise<DemandRead> {
  try {
    const qs = new URLSearchParams({ fleetId: params.fleetId });
    if (params.days !== undefined) qs.set("days", String(params.days));
    if (params.locationId) qs.set("locationId", params.locationId);
    const b = await getFiJson(DEMAND_PATH, qs);
    if (!b) return unav(SOURCE_FAILED_REASON);
    return parseDemand(b);
  } catch {
    return unav(SOURCE_FAILED_REASON);
  }
}

// ── Gaps ──────────────────────────────────────────────────────────────────────

export interface GapsSummary {
  deficitLocations: number | null;
  surplusLocations: number | null;
  balancedLocations: number | null;
  vehiclesShort: number | null;
}

export interface GapsRow {
  locationId: string | null;
  locationName: string | null;
  metro: string | null;
  status: string | null;
  forecastHours: number | null;
  supplyVehicles: number | null;
  forecastUtilizationPct: number | null;
  vehiclesShort: number | null;
  vehiclesSpare: number | null;
}

export type GapsRead =
  | { state: "unavailable"; reason: string }
  | {
      state: "data";
      fleetId: string;
      horizon: number;
      dataAsOf: string | null;
      materialisedOn: string | null;
      computedAt: string | null;
      cacheAgeHours: number | null;
      summary: GapsSummary | null;
      rows: GapsRow[];
    };

function parseGapsSummary(s: unknown): GapsSummary | null {
  const o = asObj(s);
  if (!o) return null;
  return {
    deficitLocations: numOrNull(o.deficitLocations),
    surplusLocations: numOrNull(o.surplusLocations),
    balancedLocations: numOrNull(o.balancedLocations),
    vehiclesShort: numOrNull(o.vehiclesShort),
  };
}

function parseGapsRow(r: unknown): GapsRow {
  const o = asObj(r) ?? {};
  return {
    locationId: strOrNull(o.locationId),
    locationName: strOrNull(o.locationName),
    metro: strOrNull(o.metro),
    status: strOrNull(o.status),
    forecastHours: numOrNull(o.forecastHours),
    supplyVehicles: numOrNull(o.supplyVehicles),
    forecastUtilizationPct: numOrNull(o.forecastUtilizationPct),
    vehiclesShort: numOrNull(o.vehiclesShort),
    vehiclesSpare: numOrNull(o.vehiclesSpare),
  };
}

export function parseGaps(body: unknown): GapsRead {
  const b = asObj(body);
  if (!b) return unav(UNEXPECTED_SHAPE_REASON);
  if (b.unavailable === true) return unav(readUnavailableReason(b));
  if (typeof b.fleetId !== "string" || !b.fleetId) return unav(UNEXPECTED_SHAPE_REASON);
  return {
    state: "data",
    fleetId: b.fleetId,
    horizon: isFiniteNum(b.horizon) ? (b.horizon as number) : 7,
    dataAsOf: strOrNull(b.dataAsOf),
    materialisedOn: strOrNull(b.materialisedOn),
    computedAt: strOrNull(b.computedAt),
    cacheAgeHours: numOrNull(b.cacheAgeHours),
    summary: parseGapsSummary(b.summary),
    rows: Array.isArray(b.rows) ? (b.rows as unknown[]).map(parseGapsRow) : [],
  };
}

export async function fetchGaps(params: {
  fleetId: string;
  horizon?: number;
}): Promise<GapsRead> {
  try {
    const qs = new URLSearchParams({ fleetId: params.fleetId });
    if (params.horizon !== undefined) qs.set("horizon", String(params.horizon));
    const b = await getFiJson(GAPS_PATH, qs);
    if (!b) return unav(SOURCE_FAILED_REASON);
    return parseGaps(b);
  } catch {
    return unav(SOURCE_FAILED_REASON);
  }
}

// ── Moves ──────────────────────────────────────────────────────────────────────

export interface MoveOutcome {
  actualOnRentHoursGain: number | null;
  actualTurnawaysAtDestination: number | null;
  sourceActualTurnaways: number | null;
  ratioHours: number | null;
  method: string | null;
}

export interface MoveRow {
  moveId: string | null;
  fromLocationId: string | null;
  toLocationId: string | null;
  vins: string[];
  vehiclesRecommended: number | null;
  vehiclesApproved: number | null;
  effectiveDate: string | null;
  transferCostUsd: number | null;
  predictedOnRentHoursGain: number | null;
  predictedTurnawaysAvoided: number | null;
  reviewAvailableOn: string | null;
  /** null for moves younger than 7 days; never zeros (spec D6). */
  outcome: MoveOutcome | null;
  decidedByKind: string | null;
  createdAt: string | null;
}

export type MovesRead =
  | { state: "unavailable"; reason: string }
  | {
      state: "data";
      fleetId: string;
      rows: MoveRow[];
      nextToken: string | null;
      /** true when the outcomes cache couldn't be read; outcomes are null, never zeros. */
      outcomesUnavailable?: boolean;
    };

function parseMoveOutcome(o: unknown): MoveOutcome | null {
  const obj = asObj(o);
  if (!obj) return null;
  return {
    actualOnRentHoursGain: numOrNull(obj.actualOnRentHoursGain),
    actualTurnawaysAtDestination: numOrNull(obj.actualTurnawaysAtDestination),
    sourceActualTurnaways: numOrNull(obj.sourceActualTurnaways),
    ratioHours: numOrNull(obj.ratioHours),
    method: strOrNull(obj.method),
  };
}

function parseMoveRow(r: unknown): MoveRow {
  const o = asObj(r) ?? {};
  return {
    moveId: strOrNull(o.moveId),
    fromLocationId: strOrNull(o.fromLocationId),
    toLocationId: strOrNull(o.toLocationId),
    vins: Array.isArray(o.vins) ? (o.vins as unknown[]).filter((v) => typeof v === "string") as string[] : [],
    vehiclesRecommended: numOrNull(o.vehiclesRecommended),
    vehiclesApproved: numOrNull(o.vehiclesApproved),
    effectiveDate: strOrNull(o.effectiveDate),
    transferCostUsd: numOrNull(o.transferCostUsd),
    predictedOnRentHoursGain: numOrNull(o.predictedOnRentHoursGain),
    predictedTurnawaysAvoided: numOrNull(o.predictedTurnawaysAvoided),
    reviewAvailableOn: strOrNull(o.reviewAvailableOn),
    outcome: o.outcome !== undefined && o.outcome !== null ? parseMoveOutcome(o.outcome) : null,
    decidedByKind: strOrNull(o.decidedByKind),
    createdAt: strOrNull(o.createdAt),
  };
}

export function parseMoves(body: unknown): MovesRead {
  const b = asObj(body);
  if (!b) return unav(UNEXPECTED_SHAPE_REASON);
  if (b.unavailable === true) return unav(readUnavailableReason(b));
  if (typeof b.fleetId !== "string" || !b.fleetId) return unav(UNEXPECTED_SHAPE_REASON);
  const result: MovesRead = {
    state: "data",
    fleetId: b.fleetId,
    rows: Array.isArray(b.rows) ? (b.rows as unknown[]).map(parseMoveRow) : [],
    nextToken: strOrNull(b.nextToken),
  };
  if (b.outcomesUnavailable === true) {
    (result as { state: "data"; fleetId: string; rows: MoveRow[]; nextToken: string | null; outcomesUnavailable?: boolean }).outcomesUnavailable = true;
  }
  return result;
}

export async function fetchMoves(params: {
  fleetId: string;
  vin?: string;
  locationId?: string;
  limit?: number;
  nextToken?: string;
}): Promise<MovesRead> {
  try {
    const qs = new URLSearchParams({ fleetId: params.fleetId });
    if (params.vin) qs.set("vin", params.vin);
    if (params.locationId) qs.set("locationId", params.locationId);
    if (params.limit !== undefined) qs.set("limit", String(params.limit));
    if (params.nextToken) qs.set("nextToken", params.nextToken);
    const b = await getFiJson(MOVES_PATH, qs);
    if (!b) return unav(SOURCE_FAILED_REASON);
    return parseMoves(b);
  } catch {
    return unav(SOURCE_FAILED_REASON);
  }
}
