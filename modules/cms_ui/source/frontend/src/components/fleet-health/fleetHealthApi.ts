// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { getApiEndpoint } from "../../config/api";
import { authFetch } from "../../utils/authFetch";

const FI_BASE = "/api/v1/fleet-intelligence";

// ── discriminated-union return types ─────────────────────────────────────────
export type ReadOk<T> = { kind: "ok" } & T;
export type ReadUnavailable = {
  kind: "unavailable";
  reason: string;
  lastComputedAt: string | null;
};
export type ReadError = { kind: "error"; status: number; message: string };
export type ReadResult<T> = ReadOk<T> | ReadUnavailable | ReadError;

export type WriteOk<T> = { ok: true } & T;
export type WriteError = { ok: false; status: number; message: string };
export type WriteResult<T> = WriteOk<T> | WriteError;

// ── exported row types ────────────────────────────────────────────────────────
export interface FaultRow {
  vin: string; vehicleId: string; code: string; fleetId: string;
  firstSeen: string; lastSeen: string; occurrences: number;
  severityBand: string; system: string; componentId: string;
  status: string; repairRef: string | null; repairedOn: string | null;
  catalogVersion: string; dataAsOf: string;
  model?: string; modelYear?: number;
}
export interface FaultSummaryRow {
  fleetId: string; code: string; severityBand: string;
  vehiclesOpen: number; vehiclesCleared: number;
  firstSeenFleet: string; lastSeenFleet: string;
  dataAsOf: string; vehiclesGrounded: number;
}
export interface VehicleFaultRow {
  code: string; firstSeen: string; lastSeen: string; occurrences: number;
  severityBand: string; system: string; componentId: string;
  status: string; repairRef: string | null; repairedOn: string | null;
  catalogVersion: string; dataAsOf: string;
}
export interface FindingEvidence {
  metric: string; value: unknown; threshold: unknown;
}
export interface FindingRow {
  findingId: string; vin: string; vehicleId: string; fleetId: string;
  kind: string; severity: string; agentId: string;
  computedAt: string; expiresAt: string; headline: string;
  evidence: FindingEvidence[];
}
export interface PmComplianceRow {
  vin: string; vehicleId: string; fleetId: string; taskCode: string;
  basis: string; intervalValue: number;
  lastDoneDate: string | null; lastDoneSource: string | null;
  nextDueDate: string | null; nextDueMiles: number | null;
  status: string; dataAsOf: string;
}
export interface PmPlanAppliesTo {
  powertrains: string[] | null; models: string[] | null;
  modelYearMin: number | null; modelYearMax: number | null;
  vehicleId: string | null;
}
export interface PmPlanCompletion {
  vehicleId: string; completedDate: string;
  completedBySub: string; source: string;
}
export interface PmPlanRow {
  planId: string; fleetId: string; taskCode: string; basis: string;
  intervalValue: number; appliesTo: PmPlanAppliesTo;
  startDate: string; completions: PmPlanCompletion[];
  createdBySub: string; updatedAt: string;
}


// ── ok-body shapes (what screens destructure from kind:'ok') ──────────────────
export interface FaultsOkBody {
  data: FaultRow[]; total: number; computedAt: string; provenance: string;
  fleetCovered: boolean | null; managedVehicles: number | null;
  dataAsOf?: string | null;
  nextPageToken?: string | null;
}
export interface FaultSummaryOkBody {
  data: FaultSummaryRow[]; groundedVehicles: number | null; computedAt: string;
  provenance: string; fleetCovered: boolean | null; managedVehicles: number | null;
  dataAsOf?: string | null;
  openVehiclesByBand: { p0: number; attention: number; soon: number; routine: number } | null;
}
export interface VehicleFaultsOkBody {
  vin: string; fleetId: string; data: VehicleFaultRow[];
  computedAt: string; dataAsOf: string; provenance: string;
}
export interface HealthFindingsOkBody {
  fleetId: string;
  summary: { p0: number; attention: number; soon: number; routine: number; informational: number };
  byKind: Record<string, number>;
  data: FindingRow[]; total: number; computedAt: string; provenance: string;
  fleetCovered: boolean | null; managedVehicles: number | null;
  nextPageToken?: string | null;
}
export interface PmComplianceOkBody {
  summary: { byStatus: Record<string, number>; byTask: Record<string, Record<string, number>> } | null;
  data: PmComplianceRow[]; total: number; dataAsOf: string;
  computedAt: string; provenance: string;
  fleetCovered: boolean | null; managedVehicles: number | null;
  nextPageToken?: string | null;
}
export type PmPlansOkBody = { data: PmPlanRow[] };
export type PmPlanCompleteOkBody = { planId: string; completion: PmPlanCompletion };

// ── low-level fetch helpers ───────────────────────────────────────────────────
function base(): string { return getApiEndpoint().replace(/\/$/, ""); }

function err(status: number, message: string): ReadError {
  return { kind: "error", status, message };
}

async function parseJson(resp: Response): Promise<Record<string, unknown> | null> {
  try { return await resp.json() as Record<string, unknown>; } catch { return null; }
}

async function fiGet(
  path: string,
  params: Record<string, string | number | undefined>,
): Promise<Record<string, unknown> | ReadError> {
  const qs = new URLSearchParams();
  // A blank value is "all fleets" to the route; send nothing rather than `fleetId=`.
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== "") qs.set(k, String(v));
  }
  const qstr = qs.toString();
  const url = `${base()}${FI_BASE}${path}${qstr ? "?" + qstr : ""}`;
  let resp: Response;
  try { resp = await authFetch(url); }
  catch { return err(0, "network_error"); }
  const body = await parseJson(resp) ?? {};
  if (!resp.ok) {
    const msg = (body?.error ?? body?.message ?? resp.statusText) as string;
    return err(resp.status, msg || "server_error");
  }
  return body;
}

async function fiWrite(
  method: "POST" | "PUT",
  path: string,
  payload: unknown,
): Promise<Record<string, unknown> | WriteError> {
  const url = `${base()}${FI_BASE}${path}`;
  let resp: Response;
  try {
    resp = await authFetch(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  } catch { return { ok: false, status: 0, message: "network_error" }; }
  const body = await parseJson(resp) ?? {};
  if (!resp.ok) {
    const msg = (body?.error ?? body?.message ?? resp.statusText) as string;
    return { ok: false, status: resp.status, message: msg || "server_error" };
  }
  return body;
}

// ── unavailable detection ─────────────────────────────────────────────────────
function asUnavailable(b: Record<string, unknown>): ReadUnavailable | null {
  if (b.data === null && typeof b.unavailableReason === "string") {
    return {
      kind: "unavailable",
      reason: b.unavailableReason,
      lastComputedAt: (b.lastComputedAt as string | null) ?? null,
    };
  }
  return null;
}


// ── read: faults ─────────────────────────────────────────────────────────────
export interface FetchFaultsParams {
  fleetId: string;
  code?: string;
  severity?: string;
  pageToken?: string;
  limit?: number;
}
export async function fetchFaults(
  params: FetchFaultsParams,
): Promise<ReadResult<FaultsOkBody>> {
  const raw = await fiGet("/faults", params as unknown as Record<string, string | number | undefined>);
  if ("kind" in raw) return raw as ReadError;
  const u = asUnavailable(raw);
  if (u) return u;
  if (!Array.isArray(raw.data)) return err(200, "missing_required_field:data");
  if (typeof raw.computedAt !== "string") return err(200, "missing_required_field:computedAt");
  return { kind: "ok", ...(raw as unknown as FaultsOkBody) };
}

// ── read: fault summary ───────────────────────────────────────────────────────
export async function fetchFaultSummary(
  fleetId: string,
): Promise<ReadResult<FaultSummaryOkBody>> {
  const raw = await fiGet("/faults/summary", { fleetId });
  if ("kind" in raw) return raw as ReadError;
  const u = asUnavailable(raw);
  if (u) return u;
  if (!Array.isArray(raw.data)) return err(200, "missing_required_field:data");
  if (typeof raw.computedAt !== "string") return err(200, "missing_required_field:computedAt");
  return { kind: "ok", ...(raw as unknown as FaultSummaryOkBody) };
}

// ── read: vehicle faults ──────────────────────────────────────────────────────
export async function fetchVehicleFaults(
  vin: string,
  fleetId: string,
): Promise<ReadResult<VehicleFaultsOkBody>> {
  const raw = await fiGet(`/vehicles/${encodeURIComponent(vin)}/faults`, { fleetId });
  if ("kind" in raw) return raw as ReadError;
  const u = asUnavailable(raw);
  if (u) return u;
  if (typeof raw.vin !== "string") return err(200, "missing_required_field:vin");
  if (!Array.isArray(raw.data)) return err(200, "missing_required_field:data");
  return { kind: "ok", ...(raw as unknown as VehicleFaultsOkBody) };
}

// ── read: health findings ─────────────────────────────────────────────────────
export interface FetchFindingsParams {
  fleetId: string;
  severity?: string;
  pageToken?: string;
  limit?: number;
}
export async function fetchHealthFindings(
  params: FetchFindingsParams,
): Promise<ReadResult<HealthFindingsOkBody>> {
  const raw = await fiGet("/health-findings", params as unknown as Record<string, string | number | undefined>);
  if ("kind" in raw) return raw as ReadError;
  const u = asUnavailable(raw);
  if (u) return u;
  if (!Array.isArray(raw.data)) return err(200, "missing_required_field:data");
  if (typeof raw.summary !== "object" || raw.summary === null)
    return err(200, "missing_required_field:summary");
  return { kind: "ok", ...(raw as unknown as HealthFindingsOkBody) };
}


// ── read: PM compliance ───────────────────────────────────────────────────────
export interface FetchPmComplianceParams {
  fleetId: string;
  taskCode?: string;
  status?: string;
  pageToken?: string;
  limit?: number;
}
export async function fetchPmCompliance(
  params: FetchPmComplianceParams,
): Promise<ReadResult<PmComplianceOkBody>> {
  const raw = await fiGet("/pm/compliance", params as unknown as Record<string, string | number | undefined>);
  if ("kind" in raw) return raw as ReadError;
  const u = asUnavailable(raw);
  if (u) return u;
  if (!Array.isArray(raw.data)) return err(200, "missing_required_field:data");
  const summary = raw.summary as Record<string, unknown> | null | undefined;
  // summary === null means no rows + not covered / unknown coverage (cycle 3 W2). A missing
  // summary is a malformed body, not "unknown"; a present one needs all four status counts.
  if (summary === undefined) return err(200, "missing_required_field:summary");
  if (summary !== null) {
    if (typeof summary !== "object" || !summary.byStatus || typeof summary.byStatus !== "object")
      return err(200, "missing_required_field:summary");
    const bs = summary.byStatus as Record<string, unknown>;
    const PM_STATUS_KEYS = ["overdue", "due", "current", "no_history"] as const;
    if (!PM_STATUS_KEYS.every((k) => typeof bs[k] === "number" && Number.isInteger(bs[k]) && (bs[k] as number) >= 0))
      return err(200, "missing_required_field:pm_status_count");
  }
  return { kind: "ok", ...(raw as unknown as PmComplianceOkBody) };
}

// ── read: PM plans ────────────────────────────────────────────────────────────
export async function fetchPmPlans(
  fleetId: string,
  vehicleId?: string,
): Promise<ReadResult<PmPlansOkBody>> {
  const raw = await fiGet("/pm/plans", { fleetId, vehicleId });
  if ("kind" in raw) return raw as ReadError;
  const u = asUnavailable(raw);
  if (u) return u;
  if (!Array.isArray(raw.data)) return err(200, "missing_required_field:data");
  return { kind: "ok", ...(raw as unknown as PmPlansOkBody) };
}

// ── write: create PM plan ─────────────────────────────────────────────────────
export async function createPmPlan(body: unknown): Promise<WriteResult<PmPlanRow>> {
  const raw = await fiWrite("POST", "/pm/plans", body);
  if ("ok" in raw && raw.ok === false) return raw as WriteError;
  return { ok: true, ...(raw as unknown as PmPlanRow) };
}

// ── write: update PM plan ─────────────────────────────────────────────────────
export async function updatePmPlan(
  planId: string,
  fleetId: string,
  body: unknown,
): Promise<WriteResult<PmPlanRow>> {
  const path = `/pm/plans/${encodeURIComponent(planId)}?fleetId=${encodeURIComponent(fleetId)}`;
  const raw = await fiWrite("PUT", path, body);
  if ("ok" in raw && raw.ok === false) return raw as WriteError;
  return { ok: true, ...(raw as unknown as PmPlanRow) };
}

// ── write: complete PM plan ───────────────────────────────────────────────────
export async function completePmPlan(
  planId: string,
  body: unknown,
): Promise<WriteResult<PmPlanCompleteOkBody>> {
  const raw = await fiWrite("POST", `/pm/plans/${encodeURIComponent(planId)}/complete`, body);
  if ("ok" in raw && raw.ok === false) return raw as WriteError;
  return { ok: true, ...(raw as unknown as PmPlanCompleteOkBody) };
}

// ── helper: 409 fault-not-repaired message (for return-to-service flow) ───────
export function faultRefusalMessage(body: unknown): string {
  const b = body as Record<string, unknown> | null;
  return (b?.message as string | undefined) ?? "Cannot return vehicle to service.";
}

// ── helper: what an unavailable read says on screen ───────────────────────────
const UNAVAILABLE_SENTENCES: Record<string, string> = {
  not_computed: "Fleet-health data hasn't been computed yet.",
  stale: "Fleet-health data is out of date, so it isn't shown.",
  read_failed: "Fleet-health data couldn't be read.",
  unexpected_shape: "Fleet-health data couldn't be read.",
};

/** The sentence for an `unavailableReason` (never a figure), with when it was last computed. */
export function unavailableSentence(reason: string, lastComputedAt: string | null = null): string {
  const base = UNAVAILABLE_SENTENCES[reason] ?? "Fleet-health data is unavailable.";
  if (!lastComputedAt) return base;
  const ms = Date.parse(lastComputedAt);
  if (!Number.isFinite(ms)) return base;
  return `${base} Last computed ${new Date(ms).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}.`;
}

/** Shown when the fleet's vehicles aren't in ADP's fleet history yet (`fleetCovered: false`). */
export const NOT_IN_FLEET_HISTORY =
  "This fleet's vehicles aren't in the fleet history yet, so faults and service status can't be shown for them.";
