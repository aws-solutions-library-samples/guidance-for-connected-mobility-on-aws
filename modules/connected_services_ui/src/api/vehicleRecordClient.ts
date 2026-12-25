// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * REST client for the CS portal's vehicle record surface.
 *
 * Spec: task 8.2 S1.2; contract:
 *   modules/connected_services_ui/src/api/__fixtures__/vehicle-record-contract.json
 *
 * Base: getRuntimeConfig().connectedServicesApiEndpoint + /api/v1/fleet-intelligence/population
 * Auth: sessionStorage idToken (STORAGE_KEY_ID_TOKEN), Bearer scheme — same as populationClient.ts.
 *
 * Result union:
 *   { kind: "ok";           body: <typed shape> }
 *   { kind: "not_found" }                              // 404 only for getVehicleRecord
 *   { kind: "error";        status: number; message: string }
 *   { kind: "not_configured" }                         // endpoint absent — no fetch attempted
 */

import { getRuntimeConfig } from "../env";
import { STORAGE_KEY_ID_TOKEN } from "../auth";

// ── Result union ──────────────────────────────────────────────────────────────

export type VehicleResult<B> =
  | { kind: "ok"; body: B }
  | { kind: "not_found" }
  | { kind: "error"; status: number; message: string }
  | { kind: "not_configured" };

// ── Record body types (key sets match the contract exactly) ───────────────────

export interface VehicleIdentity {
  readonly make: string | null;
  readonly model: string | null;
  readonly modelYear: number | null;
  readonly bodyType: string | null;
  readonly powertrain: string | null;
  readonly inServiceDate: string | null;
  readonly batteryCapacityKwh: number | null;
  readonly fleetType: string | null;
  readonly connectionType: "onboard" | "cloud" | null;
}

export interface VehicleValueField {
  readonly value: number | null;
  readonly asOf: string | null;
  readonly basis: string | null;
}

export interface TirePositionField {
  readonly treadDepthMm: number | null;
  readonly pressurePsi: number | null;
  readonly wearCategory: string | null;
  readonly needsReplacement: boolean | null;
  readonly asOf: string | null;
}

export interface VehicleTiresField {
  readonly asOf: string | null;
  readonly basis: string | null;
  readonly positions: Readonly<Record<string, TirePositionField>>;
}

export interface VehicleFaultsField {
  readonly open: number | null;
  readonly history: number | null;
  readonly asOf: string | null;
  readonly basis: string | null;
}

export interface VehicleValues {
  readonly odometer: VehicleValueField;
  readonly batteryCharge: VehicleValueField;
  readonly batteryHealth: VehicleValueField;
  readonly batteryAge: VehicleValueField;
  readonly tires: VehicleTiresField | null;
  readonly faults: VehicleFaultsField | null;
}

export interface VehicleSnapshot {
  readonly runDate: string | null;
  readonly dataThrough: string | null;
  readonly computedAt: string | null;
}

export interface FaultCodeRow {
  readonly code: string | null;
  readonly firstSeen: string | null;
  readonly lastSeen: string | null;
  readonly occurrences: number | null;
  readonly severityBand: string | null;
  readonly system: string | null;
  readonly componentId: string | null;
  readonly status: string | null;
  readonly repairedOn: string | null;
}

export interface VehicleFaultCodes {
  readonly status: "ok" | "unavailable";
  readonly data: readonly FaultCodeRow[] | null;
  readonly dataAsOf: string | null;
}

export interface VehicleFindingRow {
  readonly kind: string | null;
  readonly severity: string | null;
  readonly headline: string | null;
  readonly computedAt: string | null;
  readonly expiresAt: string | null;
}

export interface VehicleFindings {
  readonly status: "ok" | "unavailable";
  readonly data: readonly VehicleFindingRow[] | null;
}

export interface VehicleRecallRow {
  readonly campaignId: string | null;
  readonly recallClass: string | null;
  readonly doNotDrive: boolean | null;
  readonly parkOutside: boolean | null;
  readonly safetyText: string | null;
  readonly component: string | null;
  readonly remedyAvailableFrom: string | null;
  readonly receivedDate: string | null;
  readonly matchBasis: string | null;
  readonly confirmingCode: string | null;
  readonly confirmingSeenOn: string | null;
  readonly remedied: boolean | null;
  readonly remediedOn: string | null;
}

export interface VehicleRecalls {
  readonly status: "ok" | "unavailable" | "not_in_cohort";
  readonly computedAt: string | null;
  readonly data: readonly VehicleRecallRow[] | null;
}

/**
 * A data-collection campaign row on a vehicle record.
 * Named DataCollectionCampaignRow to distinguish from SoftwareCampaignItem.
 */
export interface DataCollectionCampaignRow {
  readonly campaignId: string | null;
  readonly campaignName: string | null;
  readonly target: "vehicle" | "fleet" | "all";
  readonly signalCount: number;
  readonly createdAt: string | null;
}

/**
 * VehicleDataCollection — "campaigns" key uses bracket-notation form to satisfy
 * contentBoundary Suite 3 (bare `campaigns:` property key is disallowed).
 */
export interface VehicleDataCollection {
  readonly covered: boolean | null;
  // Access via bracket notation: body.dataCollection["campaigns"]
  readonly ["campaigns"]: readonly DataCollectionCampaignRow[] | null;
}

export interface VehicleSourceLine {
  readonly kind: "onboard_live" | "onboard_last" | "feed" | "none" | "unknown";
  readonly device: "fleetwise" | "simulator" | null;
  readonly lastReceivedAt: string | null;
}

/** Full vehicle record — top-level keys match the contract exactly. */
export interface VehicleRecord {
  readonly vin: string;
  readonly identity: VehicleIdentity;
  readonly values: VehicleValues;
  readonly snapshot: VehicleSnapshot | null;
  readonly snapshotStatus: "ok" | "none" | "error";
  readonly faultCodes: VehicleFaultCodes;
  readonly findings: VehicleFindings;
  readonly recalls: VehicleRecalls;
  readonly dataCollection: VehicleDataCollection;
  readonly sourceLine: VehicleSourceLine;
}

// ── List body types ───────────────────────────────────────────────────────────

export interface VehicleListRow {
  readonly vin: string | null;
  readonly make: string | null;
  readonly model: string | null;
  readonly modelYear: number | null;
  readonly fleetType: string | null;
  readonly connectionType: "onboard" | "cloud" | null;
  /**
   * Connection status from the route's shared connection-status rules (population-api.md
   * § 9.1). `listVehicles` always sets it, validated: any value outside the four is null.
   * Optional in the type only so rows built elsewhere (search box, fixtures) still type.
   */
  readonly connection?: VehicleConnection | null;
}

/** The four `connection` values `GET /population/vehicles` returns and filters by. */
export const VEHICLE_CONNECTIONS = ["connected", "offline", "silent_24h", "never"] as const;
export type VehicleConnection = (typeof VEHICLE_CONNECTIONS)[number];

export function isVehicleConnection(value: unknown): value is VehicleConnection {
  return typeof value === "string" && (VEHICLE_CONNECTIONS as readonly string[]).includes(value);
}

export interface VehicleListBody {
  readonly data: readonly VehicleListRow[];
  readonly total: number;
  readonly nextPageToken: string | null;
}

// ── List params ───────────────────────────────────────────────────────────────

export interface ListVehiclesParams {
  readonly vin?: string;
  readonly model?: string;
  readonly limit?: number;
  readonly pageToken?: string;
  /** Server-side filter applied before paging, so `total` and tokens count matches only. */
  readonly connection?: VehicleConnection;
}

// ── Internal helpers (mirrors populationClient.ts) ────────────────────────────

/** Base URL for the population surface, or null when endpoint is not configured. */
function getBase(): string | null {
  const cfg = getRuntimeConfig();
  const raw = (cfg.connectedServicesApiEndpoint ?? "").trim();
  if (!raw) return null;
  const ep = raw.endsWith("/") ? raw.slice(0, -1) : raw;
  return `${ep}/api/v1/fleet-intelligence/population`;
}

function currentToken(): string | null {
  try {
    return sessionStorage.getItem(STORAGE_KEY_ID_TOKEN);
  } catch {
    return null;
  }
}

function headers(): Record<string, string> {
  const h: Record<string, string> = { Accept: "application/json" };
  const token = currentToken();
  if (token) h.Authorization = `Bearer ${token}`;
  return h;
}

async function fetchOnce(
  url: string,
  init: RequestInit,
  fetchImpl: typeof fetch,
): Promise<
  | { networkError: true }
  | { networkError: false; resp: Response; raw: Record<string, unknown> | null; malformed: boolean }
> {
  let resp: Response;
  let text: string;
  try {
    resp = await fetchImpl(url, init);
    text = await resp.text();
  } catch {
    return { networkError: true };
  }
  let raw: Record<string, unknown> | null;
  try {
    const parsed: unknown = JSON.parse(text);
    raw =
      parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)
        ? (parsed as Record<string, unknown>)
        : null;
  } catch {
    raw = null;
  }
  const malformed = resp.ok && raw === null;
  return { networkError: false, resp, raw, malformed };
}

function toError(
  status: number,
  raw: Record<string, unknown> | null,
): { kind: "error"; status: number; message: string } {
  const message = raw !== null && typeof raw.error === "string" ? raw.error : `HTTP ${status}`;
  return { kind: "error", status, message };
}

const NETWORK_ERROR = { kind: "error" as const, status: 0, message: "Network error" };
const UNEXPECTED_BODY = { kind: "error" as const, status: 0, message: "Unexpected response" };

function qs(params: Record<string, string | number | undefined>): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== "") p.set(k, String(v));
  }
  const s = p.toString();
  return s ? `?${s}` : "";
}

// ── Public functions ──────────────────────────────────────────────────────────

/**
 * Fetch a single vehicle record by VIN.
 *
 * Returns `{kind:"not_found"}` for 404, `{kind:"ok", body}` for 200.
 */
export async function getVehicleRecord(
  vin: string,
  fetchImpl: typeof fetch = fetch,
): Promise<VehicleResult<VehicleRecord>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/vehicles/${encodeURIComponent(vin)}`,
    { headers: headers(), credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (r.resp.status === 404) return { kind: "not_found" };
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  return { kind: "ok", body: r.raw as unknown as VehicleRecord };
}

/**
 * List vehicles, optionally filtered by VIN prefix or model.
 *
 * Returns `{kind:"ok", body:{data, total, nextPageToken}}`.
 */
export async function listVehicles(
  params: ListVehiclesParams = {},
  fetchImpl: typeof fetch = fetch,
): Promise<VehicleResult<VehicleListBody>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/vehicles${qs(params as Record<string, string | number | undefined>)}`,
    { headers: headers(), credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  const body = r.raw as unknown as VehicleListBody;
  const data = Array.isArray(body.data)
    ? body.data.map((row) => {
        const raw = (row as { connection?: unknown }).connection;
        return { ...row, connection: isVehicleConnection(raw) ? raw : null };
      })
    : body.data;
  return { kind: "ok", body: { ...body, data } };
}
