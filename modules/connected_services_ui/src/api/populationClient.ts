// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * REST client for the CS portal's population (maker) surface.
 *
 * Spec: stage D task 8.3a; contract:
 *   modules/connected_services_ui/src/api/__fixtures__/population-contract.json
 *   modules/connected_services_ui/docs/population-api.md
 *
 * Base: getRuntimeConfig().connectedServicesApiEndpoint + /api/v1/fleet-intelligence/population/
 * Auth: sessionStorage idToken (STORAGE_KEY_ID_TOKEN), Bearer scheme — same as dataModelClient.ts.
 *
 * Every function returns a discriminated union:
 *   { kind: "ok";           body: <typed shape> }
 *   { kind: "unavailable";  reason: "not_computed" | "stale" | "unreadable";
 *                           lastComputedAt: string | null }  // 200 whose data is null
 *   { kind: "error";        status: number; message: string }
 *   { kind: "not_configured" }   // endpoint absent — no fetch attempted
 *
 * Never returns "unavailable" as an empty list — the caller must render a
 * "currently unavailable" state rather than an empty grid (G8-D5).
 */

import { getRuntimeConfig } from "../env";
import { STORAGE_KEY_ID_TOKEN } from "../auth";

// ── Result union ──────────────────────────────────────────────────────────────

export type PopResult<B> =
  | { kind: "ok"; body: B }
  | { kind: "unavailable"; reason: "not_computed" | "stale" | "unreadable"; lastComputedAt: string | null }
  | { kind: "error"; status: number; message: string }
  | { kind: "not_configured" };

// ── Shared shapes ─────────────────────────────────────────────────────────────

export interface TopCause {
  readonly cohortDimension: string | null;
  readonly cohortValue: string | null;
  readonly candidateRank: number | null;
  readonly rateRatio: number | null;
  readonly pValue: number | null;
}

export interface CandidateItem {
  readonly cohortDimension: string | null;
  readonly cohortValue: string | null;
  readonly candidateRank: number | null;
  readonly patternGroupId: string | null;
  readonly vehiclesAffected: number | null;
  readonly vehiclesInService: number | null;
  readonly rate: number | null;
  readonly rateRest: number | null;
  readonly rateRatio: number | null;
  readonly pValue: number | null;
  readonly trend: string | null;
}

export interface VinSample {
  readonly vin: string | null;
  readonly model: string | null;
  readonly modelYear: number | null;
  readonly assemblyPlant: string | null;
  readonly buildMonth: string | null;
  readonly componentLot: string | null;
}

export interface PaginatedResponse<T> {
  readonly data: readonly T[];
  readonly nextPageToken: string | null;
  readonly computedAt: string;
}

// ── Patterns ──────────────────────────────────────────────────────────────────

export interface PatternFacets {
  readonly models: readonly string[];
  readonly modelYears: readonly number[];
  readonly plants: readonly string[];
  readonly supplierIds: readonly string[];
}

export interface PatternsBody extends PaginatedResponse<PatternItem> {
  readonly facets?: PatternFacets;
}

export interface PatternItem {
  readonly patternId: string | null;
  readonly codeFamily: string | null;
  readonly topCause: TopCause | null;
  readonly candidateCount: number;
  readonly vehiclesAffected: number | null;
  readonly vehiclesInService: number | null;
  readonly rate: number | null;
  readonly firstDetectedMonth: string | null;
  readonly trend: string | null;
  readonly method: string | null;
  readonly computedAt: string | null;
  readonly parametersVersion: string | null;
}

export interface LiveInvestigation {
  readonly investigationId: string;
  readonly status: string;
  readonly requestedAt: string | null;
}

export interface PatternDetail extends PatternItem {
  readonly candidates: readonly CandidateItem[];
  readonly affectedVinsSample: readonly VinSample[];
  readonly investigation: LiveInvestigation | null;
  readonly investigationLookup: "ok" | "unavailable";
}

// ── Signals ───────────────────────────────────────────────────────────────────

export interface SignalItem {
  readonly codeFamily: string | null;
  readonly cohortDimension: string | null;
  readonly cohortValue: string | null;
  readonly rate30d: number | null;
  readonly rate90d: number | null;
  readonly riseRatio: number | null;
  readonly events30d: number | null;
  readonly vehiclesAffected30d: number | null;
  readonly firstSignalDate: string | null;
  readonly parametersVersion: string | null;
}

// ── Health rollup ─────────────────────────────────────────────────────────────

export interface RollupRow {
  readonly cohortValue: string | null;
  readonly kindCounts: Readonly<Record<string, Readonly<Record<string, number>>>>;
}

export interface HealthRollupBody {
  readonly cohortDimension: string;
  readonly data: readonly RollupRow[];
  readonly totalManagedVins: number | null;
  readonly computedAt: string;
}

// ── Threads ───────────────────────────────────────────────────────────────────

export interface ThreadItem {
  readonly threadId: string | null;
  readonly version: number | null;
  readonly codeFamily: string | null;
  readonly causeDimension: string | null;
  readonly causeValue: string | null;
  readonly detectionMethod: string | null;
  readonly rateRatio: number | null;
  readonly pValue: number | null;
  readonly optionId: string | null;
  readonly optionRemedyType: string | null;
  readonly decidedAt: string | null;
  readonly affectedVinsCount: number | null;
  readonly affectedVinsSha256: string | null;
  readonly affectedVinsS3Key: string | null;
  readonly softwareCampaignId: string | null;
  readonly recallCampaignId: string | null;
  readonly status: string | null;
  readonly decisionOutcome: string | null;
  readonly campaignType: string | null;
  readonly campaignStatus: string | null;
  readonly decidedByKind: string | null;
  readonly notes: string | null;
}

export interface ThreadDetail extends ThreadItem {
  readonly investigationFindingId: string | null;
  readonly rootCauseCandidateId: string | null;
  readonly failureModeId: string | null;
  readonly agentVersion: string | null;
  readonly partsCostedPerVehicleUsd: number | null;
  readonly laborHoursPerVehicle: number | null;
  readonly leadTimeWeeks: number | null;
  readonly overTheAir: boolean | null;
  readonly patternId: string | null;
  readonly evidenceRefs: readonly string[];
  readonly diagnosisSource: string | null;
  /**
   * The version that recorded the decision (an issued version's own `decidedAt` is the approval
   * time). Null when none was found; absent from a Fleet Intelligence Lambda older than prompt 458.
   */
  readonly decision?: ThreadDecision | null;
  /** One step per version up to this one, oldest first. Absent from an older Lambda. */
  readonly history?: readonly ThreadStep[];
}

export interface ThreadDecision {
  readonly version: number | null;
  readonly decidedAt: string | null;
  readonly decidedByKind: string | null;
}

/** A thread version: who acted (role) and when, and the campaign's state at that version. */
export interface ThreadStep {
  readonly version: number | null;
  /** `decided` or `issued` (`closed` is allowed but not written by ADP). */
  readonly status: string | null;
  readonly campaignType: string | null;
  /** `draft`, `issued` (a recall) or `approved` (a software campaign). */
  readonly campaignStatus: string | null;
  readonly decidedAt: string | null;
  readonly decidedByKind: string | null;
}

// ── Campaigns ─────────────────────────────────────────────────────────────────

export interface SoftwareCampaignItem {
  readonly campaignId: string | null;
  readonly campaignName: string | null;
  readonly status: string | null;
  readonly releaseVersion: string | null;
  readonly targetModels: readonly string[] | null;
  readonly targetModelYearMin: number | null;
  readonly targetModelYearMax: number | null;
  readonly targetPlants: readonly string[] | null;
  readonly targetComponentLots: readonly string[] | null;
  /** Build window, ISO dates (ADP prompt 433). Optional: older servers don't send them. */
  readonly targetBuildFrom?: string | null;
  readonly targetBuildTo?: string | null;
  /** Software versions the campaign targets (a software_version cause). Optional, as above. */
  readonly targetSoftwareVersions?: readonly string[] | null;
  readonly overTheAir: boolean | null;
  readonly leadTimeWeeks: number | null;
  readonly affectedVinsCount: number | null;
  readonly threadId: string | null;
  readonly issuedAt: string | null;
  readonly createdAt: string | null;
}

// ── Vehicle reads (spec D6/D8) ────────────────────────────────────────────────

/** Freeze-frame entry: keyed by signal name, each value is {value, unit, timestamp}. */
export type VehicleReadsFreezeFrame = Readonly<
  Record<string, Readonly<{ value: number | null; unit: string | null; timestamp: number | string | null }>>
>;

export interface VehicleReadsCode {
  readonly code: string | null;
  readonly status: string | null;
  readonly ecu: string | null;
  readonly freezeFrame: VehicleReadsFreezeFrame | null;
}

export interface VehicleReadsEcuIdentity {
  readonly sw: string | null;
  readonly hw: string | null;
  readonly expectedSw: string | null;
  readonly expectedHw: string | null;
}

export interface VehicleReadsCar {
  readonly vin: string | null;
  readonly role: string | null;
  readonly answered: boolean | null;
  readonly answerStatus: string | null;
  readonly readAt: string | null;
  readonly codes: readonly VehicleReadsCode[];
  readonly identity: Readonly<Record<string, VehicleReadsEcuIdentity>>;
}

export interface VehicleReadsSummary {
  readonly affectedAsked: number | null;
  readonly affectedAnswered: number | null;
  readonly affectedWithCode: number | null;
  readonly controlsAsked: number | null;
  readonly controlsAnswered: number | null;
  readonly controlsWithCode: number | null;
}

export interface VehicleReads {
  readonly askedAt: string | null;
  readonly sample: string | null;
  readonly wanted: Readonly<{ affected: number | null; controls: number | null }> | null;
  readonly candidatesOffline: Readonly<{ affected: number | null; controls: number | null }> | null;
  readonly cars: readonly VehicleReadsCar[];
  readonly summary: VehicleReadsSummary | null;
  readonly codesMatched: boolean | null;
  readonly sentence: string | null;
  readonly notAskedReason: string | null;
}

// ── Investigations ────────────────────────────────────────────────────────────

export interface VinList {
  readonly count: number | null;
  readonly sample: readonly VinSample[];
}

export interface RemedyOption {
  readonly remedyOptionId: string | null;
  readonly remedyType: string | null;
  readonly partsCostPerVehicleUsd: number | null;
  readonly laborHoursPerVehicle: number | null;
  readonly totalVehicles: number | null;
  readonly totalRemedyCostUsd: number | null;
  readonly leadTimeWeeks: number | null;
  readonly overTheAir: boolean | null;
  readonly recommended: boolean;
  readonly tradeoffs: string | null;
}

export interface InvestigationResult {
  readonly findingId: string | null;
  readonly headline: string | null;
  readonly severity: string | null;
  readonly confidence: string | null;
  readonly computedAt: string | null;
  readonly expiresAt: string | null;
  readonly diagnosisSource: string | null;
  readonly rootCause: Readonly<{ candidateId: string | null; failureModeId: string | null; reasoning: string | null; confidence: string | null }>;
  readonly failureMode: Readonly<{ failureModeId: string | null; component: string | null; mechanism: string | null; symptomCodes: readonly string[] | null }>;
  readonly candidates: readonly CandidateItem[];
  readonly options: readonly RemedyOption[];
  readonly affectedVins: VinList;
  readonly controls: VinList;
  readonly recommendedOptionId: string | null;
  readonly vehicleReads: VehicleReads | null;
}

export interface InvestigationBody {
  readonly investigationId: string;
  readonly patternId: string | null;
  readonly status: string | null;
  readonly requestedAt: string | null;
  readonly startedAt: string | null;
  readonly completedAt: string | null;
  readonly findingId: string | null;
  readonly failureReason: string | null;
  readonly result: InvestigationResult | null;
  readonly resultLookup: "ok" | "not_found" | "unavailable" | null;
}

export interface InvestigationStarted {
  readonly investigationId: string;
  readonly patternId: string;
  readonly status: string | null;
  readonly requestedAt: string | null;
  readonly existing: boolean;
}

export interface InvestigationAction {
  readonly actionId: string | null;
  readonly actionKind: string | null;
  readonly status: string | null;
  readonly decision: string | null;
}

// ── Internal helpers ──────────────────────────────────────────────────────────

/**
 * Base URL for the population surface, or null when the endpoint is not configured.
 * Trims trailing slash; appends the fixed sub-path.
 */
function getBase(): string | null {
  const cfg = getRuntimeConfig();
  const raw = (cfg.connectedServicesApiEndpoint ?? "").trim();
  if (!raw) return null;
  const ep = raw.endsWith("/") ? raw.slice(0, -1) : raw;
  return `${ep}/api/v1/fleet-intelligence/population`;
}

/** The ID token from sessionStorage, or null when absent. */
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

function writeHeaders(): Record<string, string> {
  return { ...headers(), "Content-Type": "application/json" };
}

/**
 * Fetch a URL and read the response body ONCE as text, then try JSON.parse.
 * Handles network rejections by returning a sentinel.
 */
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
    text = await resp.text();  // inside try: body streaming can reject after headers resolve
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
  // A 2xx body that isn't a JSON object is flagged so callers can return an error.
  const malformed = resp.ok && raw === null;
  return { networkError: false, resp, raw, malformed };
}

/** Build an error variant from a pre-read (possibly null) body. */
function toError(
  status: number,
  raw: Record<string, unknown> | null,
): { kind: "error"; status: number; message: string } {
  const message = raw !== null && typeof raw.error === "string" ? raw.error : `HTTP ${status}`;
  return { kind: "error", status, message };
}

const NETWORK_ERROR = { kind: "error" as const, status: 0, message: "Network error" };
const UNEXPECTED_BODY = { kind: "error" as const, status: 0, message: "Unexpected response" };

/** Return the "unavailable" variant if body.data is null; otherwise null. */
function checkUnavailable(raw: Record<string, unknown>): PopResult<never> | null {
  if (raw.data !== null) return null;
  return {
    kind: "unavailable",
    reason: (raw.unavailableReason as "not_computed" | "stale" | "unreadable") ?? "unreadable",
    lastComputedAt: (raw.lastComputedAt as string | null) ?? null,
  };
}

// ── Query-param helpers ───────────────────────────────────────────────────────

function qs(params: Record<string, string | number | undefined>): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== "") p.set(k, String(v));
  }
  const s = p.toString();
  return s ? `?${s}` : "";
}

// ── Patterns ──────────────────────────────────────────────────────────────────

export interface PatternsParams {
  readonly codeFamily?: string;
  readonly model?: string;
  readonly modelYear?: string;
  readonly plant?: string;
  readonly supplierId?: string;
  readonly trend?: string;
  readonly pageToken?: string;
  readonly limit?: number;
}

export async function getPatterns(
  params: PatternsParams = {},
  fetchImpl: typeof fetch = fetch,
): Promise<PopResult<PatternsBody>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/patterns${qs(params as Record<string, string | number | undefined>)}`,
    { headers: headers(), credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  return checkUnavailable(r.raw ?? {}) ?? { kind: "ok", body: r.raw as unknown as PatternsBody };
}

export async function getPatternDetail(
  patternId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<PopResult<PatternDetail>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/patterns/${encodeURIComponent(patternId)}`,
    { headers: headers(), credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  return checkUnavailable(r.raw ?? {}) ?? { kind: "ok", body: r.raw as unknown as PatternDetail };
}

// ── Signals ───────────────────────────────────────────────────────────────────

export interface SignalsParams {
  readonly codeFamily?: string;
  readonly cohortDimension?: string;
  readonly pageToken?: string;
  readonly limit?: number;
}

export async function getSignals(
  params: SignalsParams = {},
  fetchImpl: typeof fetch = fetch,
): Promise<PopResult<PaginatedResponse<SignalItem>>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/signals${qs(params as Record<string, string | number | undefined>)}`,
    { headers: headers(), credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  return checkUnavailable(r.raw ?? {}) ?? { kind: "ok", body: r.raw as unknown as PaginatedResponse<SignalItem> };
}

// ── Health rollup ─────────────────────────────────────────────────────────────

export async function getHealthRollup(
  cohortDimension?: string,
  fetchImpl: typeof fetch = fetch,
): Promise<PopResult<HealthRollupBody>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/health-rollup${qs({ cohortDimension })}`,
    { headers: headers(), credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  return checkUnavailable(r.raw ?? {}) ?? { kind: "ok", body: r.raw as unknown as HealthRollupBody };
}

// ── Threads ───────────────────────────────────────────────────────────────────

export interface ThreadsParams {
  readonly status?: string;
  readonly codeFamily?: string;
  readonly pageToken?: string;
  readonly limit?: number;
}

export async function getThreads(
  params: ThreadsParams = {},
  fetchImpl: typeof fetch = fetch,
): Promise<PopResult<PaginatedResponse<ThreadItem>>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/threads${qs(params as Record<string, string | number | undefined>)}`,
    { headers: headers(), credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  return checkUnavailable(r.raw ?? {}) ?? { kind: "ok", body: r.raw as unknown as PaginatedResponse<ThreadItem> };
}

export async function getThreadDetail(
  threadId: string,
  version?: number,
  fetchImpl: typeof fetch = fetch,
): Promise<PopResult<ThreadDetail>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/threads/${encodeURIComponent(threadId)}${qs({ version })}`,
    { headers: headers(), credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  return { kind: "ok", body: r.raw as unknown as ThreadDetail };
}

// ── Campaigns ─────────────────────────────────────────────────────────────────

export interface SoftwareCampaignsParams {
  readonly status?: string;
  readonly model?: string;
  readonly modelYear?: string;
  readonly pageToken?: string;
  readonly limit?: number;
}

export async function getCampaigns(
  params: SoftwareCampaignsParams = {},
  fetchImpl: typeof fetch = fetch,
): Promise<PopResult<PaginatedResponse<SoftwareCampaignItem>>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/campaigns/software${qs(params as Record<string, string | number | undefined>)}`,
    { headers: headers(), credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  return checkUnavailable(r.raw ?? {}) ?? { kind: "ok", body: r.raw as unknown as PaginatedResponse<SoftwareCampaignItem> };
}

// ── Investigations ────────────────────────────────────────────────────────────

export async function getInvestigation(
  investigationId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<PopResult<InvestigationBody>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/investigations/${encodeURIComponent(investigationId)}`,
    { headers: headers(), credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  return { kind: "ok", body: r.raw as unknown as InvestigationBody };
}

// ── Writes ────────────────────────────────────────────────────────────────────

export async function startInvestigation(
  patternId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<PopResult<InvestigationStarted>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/patterns/${encodeURIComponent(patternId)}/investigations`,
    { method: "POST", headers: writeHeaders(), body: "{}", credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  return { kind: "ok", body: r.raw as unknown as InvestigationStarted };
}

export async function decideInvestigation(
  investigationId: string,
  params: { readonly optionId?: string; readonly notes?: string },
  fetchImpl: typeof fetch = fetch,
): Promise<PopResult<InvestigationAction>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/investigations/${encodeURIComponent(investigationId)}/decision`,
    { method: "POST", headers: writeHeaders(), body: JSON.stringify(params), credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  return { kind: "ok", body: r.raw as unknown as InvestigationAction };
}

export async function declineInvestigation(
  investigationId: string,
  params: { readonly reason?: string },
  fetchImpl: typeof fetch = fetch,
): Promise<PopResult<InvestigationAction>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/investigations/${encodeURIComponent(investigationId)}/decline`,
    { method: "POST", headers: writeHeaders(), body: JSON.stringify(params), credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  return { kind: "ok", body: r.raw as unknown as InvestigationAction };
}

export async function issueDraft(
  threadId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<PopResult<InvestigationAction>> {
  const base = getBase();
  if (!base) return { kind: "not_configured" };
  const r = await fetchOnce(
    `${base}/threads/${encodeURIComponent(threadId)}/issue`,
    { method: "POST", headers: writeHeaders(), body: "{}", credentials: "omit" },
    fetchImpl,
  );
  if (r.networkError) return NETWORK_ERROR;
  if (!r.resp.ok) return toError(r.resp.status, r.raw);
  if (r.malformed) return UNEXPECTED_BODY;
  return { kind: "ok", body: r.raw as unknown as InvestigationAction };
}


// ── collectAll ────────────────────────────────────────────────────────────────

export interface CollectAllResult<T> {
  readonly items: readonly T[];
  readonly truncated: boolean;
}

/**
 * Collect all pages from a paginated list function, following `nextPageToken`.
 *
 * @param listFn   - A population list function (getPatterns, getCampaigns, …).
 * @param params   - Base params; `pageToken` is injected per page.
 * @param options  - `maxPages` (default 10); when the cap is hit, returns `truncated: true`.
 * @param fetchImpl - Injected fetch (for testing).
 */
export async function collectAll<T, P extends { readonly pageToken?: string }>(
  listFn: (params: P, fetchImpl?: typeof fetch) => Promise<PopResult<PaginatedResponse<T>>>,
  params: P,
  options: { readonly maxPages?: number } = {},
  fetchImpl: typeof fetch = fetch,
): Promise<PopResult<CollectAllResult<T>>> {
  const maxPages = options.maxPages ?? 10;
  const allItems: T[] = [];
  let token: string | null = null;

  for (let i = 0; i < maxPages; i++) {
    const pageParams: P = token ? { ...params, pageToken: token } : params;
    const result = await listFn(pageParams, fetchImpl);
    if (result.kind !== "ok") return result as unknown as PopResult<CollectAllResult<T>>;
    allItems.push(...(result.body.data as T[]));
    if (!result.body.nextPageToken) {
      return { kind: "ok", body: { items: allItems, truncated: false } };
    }
    token = result.body.nextPageToken;
  }

  return { kind: "ok", body: { items: allItems, truncated: true } };
}
