// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * OTA API client for the Software screens (SDV OTA v1a T7.2-T7.5, D19, D32).
 *
 * Calls OtaStack's REST API (`cms-<stage>-ota-rest-api`) at
 * `runtimeConfig.otaApiEndpoint`, which ends in `/api/v1/ota`. When the endpoint
 * is empty (OtaStack not deployed or not threaded), `getOtaApiBase()` returns
 * `null` and every call returns `null`, so a screen says "not configured"
 * instead of fetching `undefined/...`.
 *
 * Authorization is the Cognito **ID** token (the authorizer takes ID tokens on
 * user routes; access tokens 401), attached explicitly here, as
 * `dataModelClient` does.
 *
 * The API enforces every rule that matters: the caller's group, the two-person
 * rule (an approver's `sub` must differ from the requester's), state
 * transitions. The screens only gate buttons for clarity; a refusal comes back
 * as an `OtaApiError` whose `code` is the API's stable reason (for example
 * `SAME_SUB`, `NOT_ELIGIBLE`, `ILLEGAL_TRANSITION`) and the screens show it.
 */

import { getRuntimeConfig } from "../env";
import { STORAGE_KEY_ID_TOKEN } from "../auth";

// ── Types (mirror services/ota/listing.py and api.py responses) ─────────────

export type Channel = "DEV" | "QA" | "PROD";

/** A stored request (start, promotion, resume): who asked and for which content. */
export interface OtaRequestRecord {
  readonly sub: string;
  readonly contentHash?: string;
  readonly requestedAtMs?: number;
}

/** A stored approval: the second person's `sub`. */
export interface OtaApprovalRecord {
  readonly approvalId?: string;
  readonly sub: string;
  readonly approvedAtMs?: number;
  readonly requestedAtMs?: number;
  readonly kind?: string;
  readonly waves?: readonly number[];
  /** D34: a platform admin approved their own request. */
  readonly selfApproved?: boolean;
  readonly approverGroups?: readonly string[];
}

export interface CatalogItem {
  readonly packageId: string;
  readonly version: string;
  readonly status: string; // PENDING | FINAL
  readonly model?: string;
  readonly bankLayout?: string;
  readonly sha256?: string;
  readonly size?: number;
  readonly blockId?: number;
  readonly rollbackCounter?: number;
  readonly hardwareIds?: readonly string[];
  readonly registeredBy?: string;
  readonly registeredAtMs?: number;
  readonly finalizedBy?: string;
  readonly finalizedAtMs?: number;
}

export interface BundleTarget {
  readonly targetId: string;
  readonly fromVersion?: string;
  readonly toVersion?: string;
  readonly [key: string]: unknown;
}

export interface SilResult {
  readonly manifestSha256: string;
  readonly suite: string;
  readonly suiteCommit: string;
  readonly passed: boolean;
  readonly recordedAtMs?: number;
  readonly evidenceKey?: string;
}

export interface BundleItem {
  readonly bundleId: string;
  readonly version: string;
  readonly status: string; // DRAFT | DEV | QA | PROD_REQUESTED | PROD
  readonly channel?: Channel | null;
  readonly model?: string;
  readonly targets?: readonly BundleTarget[];
  readonly installOrder?: readonly string[];
  readonly rollbackPolicy?: string;
  readonly silResults?: readonly SilResult[];
  readonly rcManifestSha256?: string;
  readonly prodManifestSha256?: string;
  readonly promotionRequest?: OtaRequestRecord | null;
  readonly promotionApproval?: OtaApprovalRecord | null;
  readonly createdBy?: string;
  readonly createdAtMs?: number;
}

export interface OtaCampaignWave {
  readonly wave: number;
  readonly size: number;
  readonly ratePerSecond?: number;
}

export interface HaltEntry {
  readonly wave: number;
  readonly kind: string; // SYSTEM | OPERATOR
  readonly sub?: string;
  readonly reason?: string;
  readonly decidedAtMs?: number;
  /** Set when a resume cleared this halt (services/ota/transitions.py _resume); absent = still open. */
  readonly clearedAtMs?: number;
  readonly [key: string]: unknown;
}

export interface CampaignListItem {
  readonly campaignId: string;
  readonly status: string; // CREATED | START_REQUESTED | RUNNING | HALTED | CANCELLED
  readonly channel?: Channel;
  readonly bundleId?: string;
  readonly bundleVersion?: string;
  readonly model?: string;
  readonly softwareCampaignId?: string;
  readonly recallCampaignId?: string;
  readonly createdBy?: string;
  readonly createdAtMs?: number;
  readonly silRun?: boolean;
}

export interface OtaCampaignDetail extends CampaignListItem {
  readonly manifestSha256?: string;
  readonly cohort?: {
    readonly model?: string;
    readonly currentVersions?: Record<string, string>;
    readonly vins?: readonly string[];
  };
  readonly waves?: readonly OtaCampaignWave[];
  readonly rules?: Record<string, unknown>;
  readonly thresholds?: Record<string, unknown>;
  readonly watchWindowMs?: number;
  readonly includeLateJoiners?: boolean;
  readonly ratePerSecond?: number;
  readonly startRequest?: OtaRequestRecord | null;
  readonly startApproval?: OtaApprovalRecord | null;
  readonly resumeRequest?: OtaRequestRecord | null;
  readonly resumeApprovals?: readonly OtaApprovalRecord[];
  readonly haltHistory?: readonly HaltEntry[];
  readonly cancellation?: { readonly sub?: string; readonly cancelledAtMs?: number } | null;
  readonly expiresAtMs?: number;
  readonly fromVersions?: Record<string, string>;
}

export interface ListResponse<T> {
  readonly items: readonly T[];
  readonly truncated: boolean;
}

/** One car's row in `cms-<stage>-storage-ota-vehicle-status` (written by OtaStatusProcessor). */
export interface VehicleStatusRow {
  readonly vin: string;
  readonly campaignId: string;
  readonly state?: string;
  readonly wave?: number;
  readonly [key: string]: unknown;
}

export interface RolloutResponse {
  readonly "campaign": {
    readonly campaignId: string;
    readonly status?: string;
    readonly channel?: Channel;
    readonly bundleId?: string;
    readonly bundleVersion?: string;
    readonly waves?: readonly OtaCampaignWave[];
    readonly haltHistory?: readonly HaltEntry[];
    readonly expiresAtMs?: number;
  };
  readonly wave: number | null;
  readonly counts: Record<string, number>;
  readonly vehicles: readonly VehicleStatusRow[];
}

export interface SoftwareHistoryResponse {
  readonly vin: string;
  readonly items: readonly VehicleStatusRow[];
}

/** Body of `POST /campaigns` (services/ota/transitions.py create_campaign). */
export interface CreateCampaignBody {
  readonly campaignId: string;
  readonly bundleId: string;
  readonly bundleVersion: string;
  readonly model: string;
  readonly channel: Channel;
  readonly manifestSha256: string;
  readonly cohort: OtaCampaignDetail["cohort"];
  readonly waves: readonly OtaCampaignWave[];
  readonly rules: Record<string, unknown>;
  readonly thresholds: Record<string, unknown>;
  readonly watchWindowMs: number;
  readonly includeLateJoiners: boolean;
  readonly ratePerSecond?: number;
  readonly softwareCampaignId?: string;
  readonly recallCampaignId?: string;
}

// ── Errors ───────────────────────────────────────────────────────────────────

/** A non-2xx answer from the OTA API. `code` is the API's `error` field (or `HTTP_<status>`). */
export class OtaApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "OtaApiError";
    this.status = status;
    this.code = code;
  }
}

/** Plain-language text for the refusals a screen is most likely to see. Falls back to the API's message. */
export function describeOtaError(err: unknown): string {
  if (err instanceof OtaApiError) {
    // API Gateway's own 401 (expired or missing token) carries no `error` field.
    if (err.status === 401) return "Your session has expired. Sign in again.";
    switch (err.code) {
      case "SAME_SUB":
      case "SAME_FEDERATED_IDENTITY":
        return "Refused: the two-person rule needs a different person to approve this request.";
      case "NOT_ELIGIBLE":
      case "FORBIDDEN":
        return "Refused: your account is not in a group that may do this.";
      case "NOT_FEDERATED":
        return "Refused: sign in with your corporate (federated) account to do this.";
      case "CONTENT_CHANGED":
        return "Refused: the content changed after the request was made. Request it again.";
      case "ILLEGAL_TRANSITION":
        return `Refused: not allowed in the current state. ${err.message}`;
      default:
        return `${err.code}: ${err.message}`;
    }
  }
  return err instanceof Error ? err.message : String(err);
}

// ── Base URL and token ───────────────────────────────────────────────────────

/** `runtimeConfig.otaApiEndpoint` without a trailing slash, or `null` when not configured. */
export function getOtaApiBase(): string | null {
  const cfg = getRuntimeConfig();
  const raw = (cfg.otaApiEndpoint ?? "").trim();
  if (!raw) return null;
  return raw.endsWith("/") ? raw.slice(0, -1) : raw;
}

function currentApiToken(): string | null {
  try {
    return sessionStorage.getItem(STORAGE_KEY_ID_TOKEN);
  } catch {
    return null;
  }
}

/** Join path segments, each URI-encoded (VINs, campaign ids and versions are caller data). */
export function otaPath(...segments: readonly (string | number)[]): string {
  return "/" + segments.map((s) => encodeURIComponent(String(s))).join("/");
}

async function otaRequest<T>(
  method: "GET" | "POST" | "PATCH",
  path: string,
  body: unknown,
  fetchImpl: typeof fetch,
): Promise<T | null> {
  const base = getOtaApiBase();
  if (!base) return null;
  const headers: Record<string, string> = { Accept: "application/json" };
  const token = currentApiToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  const init: RequestInit = { method, headers, credentials: "omit" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const resp = await fetchImpl(`${base}${path}`, init);
  let parsed: unknown = null;
  try {
    parsed = await resp.json();
  } catch {
    parsed = null;
  }
  if (!resp.ok) {
    const obj = (parsed && typeof parsed === "object" ? parsed : {}) as { error?: unknown; message?: unknown };
    const code = typeof obj.error === "string" ? obj.error : `HTTP_${resp.status}`;
    const message = typeof obj.message === "string" ? obj.message : resp.statusText || "request failed";
    throw new OtaApiError(resp.status, code, message);
  }
  return parsed as T;
}

// ── Reads ────────────────────────────────────────────────────────────────────

export function listCatalog(fetchImpl: typeof fetch = fetch) {
  return otaRequest<ListResponse<CatalogItem>>("GET", "/catalog/packages", undefined, fetchImpl);
}

export function listBundles(fetchImpl: typeof fetch = fetch) {
  return otaRequest<ListResponse<BundleItem>>("GET", "/bundles", undefined, fetchImpl);
}

/** All OTA campaigns, or those rolling out one ADP software campaign (T7.5). */
export function listCampaigns(softwareCampaignId?: string, fetchImpl: typeof fetch = fetch) {
  const q = softwareCampaignId ? `?softwareCampaignId=${encodeURIComponent(softwareCampaignId)}` : "";
  return otaRequest<ListResponse<CampaignListItem>>("GET", `/campaigns${q}`, undefined, fetchImpl);
}

export function getCampaign(campaignId: string, fetchImpl: typeof fetch = fetch) {
  return otaRequest<OtaCampaignDetail>("GET", otaPath("campaigns", campaignId), undefined, fetchImpl);
}

export function getRollout(campaignId: string, wave?: number, fetchImpl: typeof fetch = fetch) {
  const path = wave == null
    ? otaPath("campaigns", campaignId, "rollout")
    : otaPath("campaigns", campaignId, "waves", wave, "rollout");
  return otaRequest<RolloutResponse>("GET", path, undefined, fetchImpl);
}

export function getVehicleCampaignStatus(campaignId: string, vin: string, fetchImpl: typeof fetch = fetch) {
  return otaRequest<VehicleStatusRow>("GET", otaPath("campaigns", campaignId, "vehicles", vin), undefined, fetchImpl);
}

export function getSoftwareHistory(vin: string, fetchImpl: typeof fetch = fetch) {
  return otaRequest<SoftwareHistoryResponse>("GET", otaPath("vehicles", vin, "software-history"), undefined,
    fetchImpl);
}

// ── Bundle actions (sw-release-manager; approval: either OTA group, another person) ──

export function publishBundle(bundleId: string, version: string, channel: "DEV" | "QA",
  fetchImpl: typeof fetch = fetch) {
  return otaRequest<unknown>("POST", otaPath("bundles", bundleId, "versions", version, "publish"), { channel },
    fetchImpl);
}

export function requestPromotion(bundleId: string, version: string, fetchImpl: typeof fetch = fetch) {
  return otaRequest<OtaRequestRecord>("POST", otaPath("bundles", bundleId, "versions", version,
    "promotion-request"), {}, fetchImpl);
}

export function approvePromotion(bundleId: string, version: string, fetchImpl: typeof fetch = fetch) {
  return otaRequest<unknown>("POST", otaPath("bundles", bundleId, "versions", version, "promotion-approval"), {},
    fetchImpl);
}

// ── Campaign actions (ota-campaign-operator; approval: either OTA group, another person) ──

export function createCampaign(body: CreateCampaignBody, fetchImpl: typeof fetch = fetch) {
  return otaRequest<OtaCampaignDetail>("POST", "/campaigns", body, fetchImpl);
}

export function requestStart(campaignId: string, fetchImpl: typeof fetch = fetch) {
  return otaRequest<unknown>("POST", otaPath("campaigns", campaignId, "start-request"), {}, fetchImpl);
}

export function approveStart(campaignId: string, fetchImpl: typeof fetch = fetch) {
  return otaRequest<unknown>("POST", otaPath("campaigns", campaignId, "start-approval"), {}, fetchImpl);
}

export function haltCampaign(campaignId: string, wave: number, reason: string, fetchImpl: typeof fetch = fetch) {
  return otaRequest<unknown>("POST", otaPath("campaigns", campaignId, "halt"), { wave, reason }, fetchImpl);
}

/** Resume after an operator halt (one operator). A system halt needs requestResume + approveResume. */
export function resumeCampaign(campaignId: string, fetchImpl: typeof fetch = fetch) {
  return otaRequest<unknown>("POST", otaPath("campaigns", campaignId, "resume"), {}, fetchImpl);
}

export function requestResume(campaignId: string, fetchImpl: typeof fetch = fetch) {
  return otaRequest<unknown>("POST", otaPath("campaigns", campaignId, "resume-request"), {}, fetchImpl);
}

export function approveResume(campaignId: string, fetchImpl: typeof fetch = fetch) {
  return otaRequest<unknown>("POST", otaPath("campaigns", campaignId, "resume-approval"), {}, fetchImpl);
}

export function cancelCampaign(campaignId: string, fetchImpl: typeof fetch = fetch) {
  return otaRequest<unknown>("POST", otaPath("campaigns", campaignId, "cancel"), {}, fetchImpl);
}
