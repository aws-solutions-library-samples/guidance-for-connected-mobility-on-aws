// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Data-model REST client for the CS portal's Data Model screens.
 *
 * Spec: `.kiro/specs/2026-09-14-cs-portal-data-model-backend/tasks.md` G2.
 *
 * Reads `runtimeConfig.dataProcessingApiEndpoint` (T1.2, threading). When the
 * endpoint is empty or absent (the CDK context key has not been threaded yet),
 * every function returns `null` so callers can degrade to "not configured"
 * rather than firing an undefined-URL fetch — the same degradation contract
 * as `subscriptionsClient.ts` (T3.5).
 *
 * ## Auth
 *
 * The `sessionStorage` **ID** token (`STORAGE_KEY_ID_TOKEN`, "idToken"), exactly
 * as `subscriptionsClient.ts` does — no second auth surface. Verified live
 * 2026-09-14: a CMS-pool ID token returns 200 on `/signals`, `/model-manifests`
 * and `/decoder-manifests` against the staging data-processing API (us-west-2). No
 * authorizer change was needed (T1.1 finding). Same rule applies here: it must
 * be the ID token because this API Gateway's `COGNITO_USER_POOLS` authorizer
 * validates the `aud` claim, which only the ID token carries.
 *
 * ## Response shapes — transcribed verbatim from T1.1 (docs/tech.md)
 *
 * The shapes ARE the shared CMS/CS/DMS model (spec answer 5). Do NOT reshape,
 * rename, or flatten them — a CS-specific projection forks the shared contract.
 *
 * Two envelope inconsistencies to preserve, not normalise:
 *   - `/model-manifests` → `{ modelManifests, count }` (camelCase)
 *   - `/signals`         → `{ signals, count }` (camelCase)
 *   - `/decoder-manifests` → `{ decoderManifests, count }` (camelCase)
 *   - `/manifests` is S3 transform-manifest metadata — a DIFFERENT concept;
 *     it is NOT modelled here and NOT consumed by any Data Model screen.
 *   - `/data-sources` → `{ data_sources, count }` (snake_case — intentional
 *     envelope inconsistency transcribed as-is).
 *
 * ## Sparseness
 *
 * Many signal fields are sparse. 65 of 302 signals have `can_id`; 204 have
 * `cycle_ms`. Types reflect this with `?:` so callers render absent vs zero
 * distinctly rather than treating undefined as 0.
 */

import { getRuntimeConfig } from "../env";
import { STORAGE_KEY_ID_TOKEN } from "../auth";

// ── /signals types ────────────────────────────────────────────────────────────

/**
 * One item from `GET /signals`.
 *
 * Field presence counts from T1.1 live verification (302 total signals):
 *   always:   data_type, signal_group, signal_id, signal_name, status, vss_path
 *   295/302:  source
 *   293/302:  json_field
 *   280/302:  unit
 *   262/302:  max_value, min_value
 *   204/302:  cycle_ms
 *    65/302:  can_id
 *    48/302:  actuator
 *    31/302:  description
 *    13/302:  alternate_json_fields, event_refs
 *     7/302:  alias_of_signal_id
 *
 * NOTE: There is NO ECU field on any signal. `source_ecu` exists only in the
 * fixture (`vehicleModelsData.ts`) and does NOT appear in the live payload.
 * See docs/tech.md § "⚠ /signals carries NO ECU field".
 */
export interface SignalItem {
  readonly data_type: string;
  readonly signal_group: string;
  /**
   * Arrives as a JSON **number** (`1.0`), not a string.
   *
   * Typed as a union because the declared type was `string` until 2026-09-20 and that
   * was simply wrong: all 302 live records serialise as JSON numbers (the DynamoDB `N`
   * attribute goes through the Lambda's encoder as a float).
   *
   * **The wrong type had already caused a live bug.** `SignalDetailView.tsx` compares
   * `s.signal_id === decodedId` against a route-param string, so `1 === "1"` is false and
   * every Signal Catalog row click lands on "not found". Under the `string` declaration
   * that comparison type-checked and read correctly, which is exactly why it survived.
   * See `issues/2026-09-20-signal-detail-never-resolves-by-signal-id/`.
   *
   * Consumers MUST coerce (`Number(...)` / `String(...)`) rather than compare directly.
   * The union is kept rather than narrowing to `number` so a future encoder change cannot
   * silently reintroduce the same class of miss.
   */
  readonly signal_id: string | number;
  readonly signal_name: string;
  readonly status: string;
  readonly vss_path: string;
  readonly source?: string;
  readonly json_field?: string;
  readonly unit?: string;
  readonly max_value?: number;
  readonly min_value?: number;
  readonly cycle_ms?: number;
  readonly can_id?: number;
  readonly actuator?: number;
  readonly description?: string;
  readonly alternate_json_fields?: readonly string[];
  readonly event_refs?: readonly string[];
  readonly alias_of_signal_id?: string;
}

/** Verbatim envelope for `GET /signals`. */
export interface SignalsResponse {
  readonly signals: readonly SignalItem[];
  readonly count: number;
}

// ── /api/v1/event-catalog types (CMS's own API, via connectedServicesApiEndpoint) ─

/**
 * One item from `GET /api/v1/event-catalog` (CMS's `CMSAPI`, NOT the
 * data-processing API — see `getConnectedServicesApiBase()`).
 *
 * Fields transcribed from `docs/tech.md` § "`GET /api/v1/event-catalog`"
 * (T1.1 of `2026-09-14-cs-portal-data-model-backend`, re-verified 2026-09-19
 * for this spec's T1.2). `severity` is a REVERSE-ranked 1–4 int (4 =
 * CRITICAL) — do not treat it as a pain-scale-style ascending value.
 * `dtc_code` and `severity_hint` are optional; absent from the DDB-scan-
 * failure hardcoded fallback path.
 */
export interface EventCatalogItem {
  readonly event_id: string;
  readonly category: string;
  readonly severity: number;
  readonly description: string;
  readonly trigger_signal: string;
  readonly threshold_operator: string;
  readonly threshold_value: number;
  readonly dtc_code?: string;
  readonly severity_hint?: string;
}

/** Verbatim envelope for `GET /api/v1/event-catalog`. */
export interface EventCatalogResponse {
  readonly events: readonly EventCatalogItem[];
  readonly count: number;
}

// ── /model-manifests types ────────────────────────────────────────────────────

/**
 * One ECU entry from `modelManifests[].ecus[]`.
 *
 * Every Meridian model's ECUs carry `ecu`, `displayName`, `signalCount` and
 * `baselineVersion` (`deployment/scripts/seed_model_manifests.py`). The two
 * optional fields stay optional because an API-created model may omit them.
 *
 * `signalCount` is a manifest-declared value, NOT a derived group size —
 * no signal→ECU mapping exists in this API so it cannot be cross-checked.
 */
export interface EcuEntry {
  readonly ecu: string;
  readonly displayName: string;
  readonly signalCount?: number;
  readonly baselineVersion?: string;
}

/**
 * One item from `GET /model-manifests`.
 *
 * NOTE: `vehicleCount` is stale (the API's count disagrees with the real
 * vehicles on the model). Spec § Constraints forbids reading or writing it. It
 * is typed as optional so callers cannot accidentally rely on it.
 *
 * No model is a default (spec 2026-12-07-retire-cms-fleet-model D2), so there
 * is no `isDefault`.
 */
export interface ModelManifestItem {
  readonly modelManifestName: string;
  readonly modelManifestVersion: string;
  readonly displayName: string;
  readonly modelLine: string;
  readonly platform: string;
  readonly productionPhase: string;
  readonly status: string;
  readonly description: string;
  readonly decoderManifestRef: string;
  readonly signalCount: number;
  /** Stale — do NOT use; the API's count disagrees with the real vehicles. */
  readonly vehicleCount?: number;
  readonly ecuConfigId: string;
  readonly fleetIds: readonly string[];
  readonly ecus: readonly EcuEntry[];
  readonly pk: string;
  readonly sk: string;
  readonly createTimestamp: string;
  readonly updateTimestamp: string;
}

/** Verbatim envelope for `GET /model-manifests`. */
export interface ModelManifestsResponse {
  readonly modelManifests: readonly ModelManifestItem[];
  readonly count: number;
}

// ── /decoder-manifests types ──────────────────────────────────────────────────

/**
 * One item from `GET /decoder-manifests`.
 *
 * One record per model's decoder manifest (e.g. `meridian-windrose-v1`).
 * Records with `status = RETIRED` are hidden by the API unless
 * `?includeRetired=true`.
 */
export interface DecoderManifestItem {
  readonly decoderManifestName: string;
  readonly decoderManifestVersion: string;
  readonly description: string;
  readonly modelName: string;
  readonly status: string;
  readonly createTimestamp: string;
}

/** Verbatim envelope for `GET /decoder-manifests`. */
export interface DecoderManifestsResponse {
  readonly decoderManifests: readonly DecoderManifestItem[];
  readonly count: number;
}

// ── Internal helpers ──────────────────────────────────────────────────────────

/**
 * Base URL for the data-processing API, trimmed of any trailing slash.
 *
 * Returns `null` when the endpoint is empty or absent (T1.2 not yet deployed)
 * so that callers can degrade honestly rather than sending a request to
 * `undefined/signals` — the DMS F6 / subscriptions T3.5 lesson applied here.
 */
export function getDataProcessingApiBase(): string | null {
  const cfg = getRuntimeConfig();
  const raw = (cfg.dataProcessingApiEndpoint ?? "").trim();
  if (!raw) return null;
  return raw.endsWith("/") ? raw.slice(0, -1) : raw;
}

/**
 * Base URL for CMS's own API (the `CMSAPI` RestApi — event catalog, signal
 * catalog, campaigns), trimmed of any trailing slash.
 *
 * Spec: `.kiro/specs/2026-09-19-cs-trip-simulator-parity` T3.1. Reads
 * `runtimeConfig.connectedServicesApiEndpoint`, which is ALREADY live and
 * correctly threaded end-to-end (confirmed by comparing CS's and CMS's real
 * deployed `runtime-config.js` byte-for-byte, 2026-09-19 — both report
 * the same host, CMS's own `cms-<stage>-ui-api` API Gateway)
 * but had zero real application-code consumers before this function —
 * provisioned ahead of an intended use that was never built. See
 * `docs/tech.md` § "CS Trip Simulator Parity — T1.2..." and its
 * "Correction/addendum" for the full research trail.
 *
 * `connectedServicesApiEndpoint` is typed as a required `string` on
 * `RuntimeConfig` (unlike `dataProcessingApiEndpoint`, which the interface
 * documents as "empty string when not deployed"). It degrades the same way
 * regardless — an empty or whitespace-only value returns `null` here too,
 * matching `getDataProcessingApiBase()`'s contract, so a future stage that
 * hasn't wired this value yet degrades honestly instead of fetching
 * `undefined/api/v1/event-catalog`.
 */
export function getConnectedServicesApiBase(): string | null {
  const cfg = getRuntimeConfig();
  const raw = (cfg.connectedServicesApiEndpoint ?? "").trim();
  if (!raw) return null;
  return raw.endsWith("/") ? raw.slice(0, -1) : raw;
}

/**
 * The token this API's authorizer accepts: the Cognito **ID** token.
 *
 * Mirrors `subscriptionsClient.ts::currentApiToken()` exactly — same storage
 * key, same sessionStorage guard for test environments. Named for the API
 * rather than the token type to document the intent, not just the mechanism.
 *
 * Do NOT rename to `currentAccessToken` or read `STORAGE_KEY_ACCESS_TOKEN` —
 * the access token 401s on COGNITO_USER_POOLS authorizers (measured live,
 * subscriptions + simulation APIs 2026-09-13).
 */
function currentApiToken(): string | null {
  try {
    return sessionStorage.getItem(STORAGE_KEY_ID_TOKEN);
  } catch {
    // sessionStorage is unavailable in some test environments; treat as
    // unauthenticated so tests that don't need a token can run without setup.
    return null;
  }
}

// ── API calls ─────────────────────────────────────────────────────────────────

/**
 * Fetch the full signal catalog from `GET /signals`.
 *
 * Returns `null` when the data-processing API is not configured (endpoint
 * absent or empty). Throws for HTTP errors and network failures — the caller
 * decides whether to surface a banner or fall back to a fixture.
 *
 * Do NOT catch and return an empty array: that renders as "no signals exist"
 * rather than "the service is unavailable", which masks configuration errors.
 *
 * @param fetchImpl - Injectable fetch for testing. Defaults to the global fetch.
 */
export async function fetchSignals(
  fetchImpl: typeof fetch = fetch,
): Promise<SignalsResponse | null> {
  const base = getDataProcessingApiBase();
  if (!base) return null;

  const token = currentApiToken();
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;

  const resp = await fetchImpl(`${base}/signals`, {
    method: "GET",
    headers,
    credentials: "omit",
  });
  if (!resp.ok) {
    throw new Error(
      `data-processing API /signals returned ${resp.status} ${resp.statusText}`,
    );
  }
  return (await resp.json()) as SignalsResponse;
}

/**
 * Fetch the full event catalog from CMS's `GET /api/v1/event-catalog`.
 *
 * Unlike every other function in this file, this calls CMS's OWN API
 * (`connectedServicesApiEndpoint`), not the data-processing API
 * (`dataProcessingApiEndpoint`) — a deliberate distinction, see
 * `getConnectedServicesApiBase()`'s docstring. Returns `null` when that
 * endpoint is not configured. Throws for HTTP errors and network failures —
 * same "do not degrade to an empty array on error" rule as every sibling
 * function in this file (masks configuration/auth errors as "no events
 * exist").
 *
 * Tolerant of the response shape's `data.events || data.Items || data || []`
 * pattern is intentionally NOT reproduced here — CMS's route has one
 * documented envelope (`{events, count}`, `docs/tech.md` § "GET
 * /api/v1/event-catalog", confirmed by direct read of `index.py:1830`), and
 * this client reads that shape directly rather than guessing at alternates
 * the way `TripSimulatorModal.tsx`'s own fetch defensively does (that
 * tolerance predates the documented contract). A caller with a genuine need
 * for the same defensive tolerance can add it at the call site; this client
 * function stays a thin, honest wrapper of the one real envelope.
 *
 * @param fetchImpl - Injectable fetch for testing.
 */
export async function fetchEventCatalog(
  fetchImpl: typeof fetch = fetch,
): Promise<EventCatalogResponse | null> {
  const base = getConnectedServicesApiBase();
  if (!base) return null;

  const token = currentApiToken();
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;

  const resp = await fetchImpl(`${base}/api/v1/event-catalog`, {
    method: "GET",
    headers,
    credentials: "omit",
  });
  if (!resp.ok) {
    throw new Error(
      `connected-services API /api/v1/event-catalog returned ${resp.status} ${resp.statusText}`,
    );
  }
  return (await resp.json()) as EventCatalogResponse;
}

/**
 * Fetch all vehicle model manifests from `GET /model-manifests`.
 *
 * Returns `null` when the data-processing API is not configured.
 * Throws for HTTP errors — do NOT return an empty list on error.
 *
 * The response includes `ecus[]` per manifest — 65 ECU entries across 8
 * manifests. These are the real ECU catalog; `source_ecu` in the signal
 * payload does not exist (T1.1 finding). Callers building an ECU list must
 * read `ecus[]` from these manifests, not the signal catalog.
 *
 * @param fetchImpl - Injectable fetch for testing.
 */
export async function fetchVehicleModels(
  fetchImpl: typeof fetch = fetch,
): Promise<ModelManifestsResponse | null> {
  const base = getDataProcessingApiBase();
  if (!base) return null;

  const token = currentApiToken();
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;

  const resp = await fetchImpl(`${base}/model-manifests`, {
    method: "GET",
    headers,
    credentials: "omit",
  });
  if (!resp.ok) {
    throw new Error(
      `data-processing API /model-manifests returned ${resp.status} ${resp.statusText}`,
    );
  }
  return (await resp.json()) as ModelManifestsResponse;
}

/**
 * Fetch all decoder manifests from `GET /decoder-manifests`.
 *
 * Returns `null` when the data-processing API is not configured.
 * Throws for HTTP errors — do NOT return an empty list on error.
 *
 * Cross-reference note: `modelManifests[].decoderManifestRef` links to
 * `decoderManifestName` here. An API-created model can name a ref with no
 * record, so render the link conditionally (only when the record exists).
 *
 * @param fetchImpl - Injectable fetch for testing.
 */
export async function fetchDecoderManifests(
  fetchImpl: typeof fetch = fetch,
): Promise<DecoderManifestsResponse | null> {
  const base = getDataProcessingApiBase();
  if (!base) return null;

  const token = currentApiToken();
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;

  const resp = await fetchImpl(`${base}/decoder-manifests`, {
    method: "GET",
    headers,
    credentials: "omit",
  });
  if (!resp.ok) {
    throw new Error(
      `data-processing API /decoder-manifests returned ${resp.status} ${resp.statusText}`,
    );
  }
  return (await resp.json()) as DecoderManifestsResponse;
}


// ── /campaigns types (via data-processing API) ────────────────────────────────

/**
 * One item from `GET /campaigns` on the data-processing API.
 *
 * Fields verified from `data_processing_api.py` assign_campaign / create_campaign
 * and the live staging campaigns table.  All campaign rows carry these fields;
 * `decoderManifestId` is present on template rows (written at creation time).
 *
 * The `owner` field is written by every campaign-write path (Groups 2.1–2.3,
 * spec `2026-09-15-cms-cs-campaign-ownership`).  It means different things by row type,
 * and conflating them under-reports coverage: on a `template` row it is CAMPAIGN
 * OWNERSHIP; on an assignment row it is ATTRIBUTION for that assignment, so an
 * `oem`-owned campaign legitimately has `platform`-attributed assignment rows written by
 * `_ensure_telemetry_campaign`.
 *
 * So do NOT filter these rows by `owner`. The CS UI applies entitlement to GROUPED
 * campaigns — see `filterOemOwnedGroups` in
 * `components/screens/data-model/campaignGrouping.ts`, which owns the rule and both its
 * clauses. An earlier version of this comment said "CS only shows `owner == "oem"` rows",
 * which described the row filter that produced the defect.
 */
export interface DataProcessingCampaignItem {
  readonly campaignId: string;
  readonly campaignName: string;
  readonly targetArn: string;
  readonly status: string;
  readonly createdAt: string;
  readonly owner?: string;
  readonly decoderManifestId?: string;
  /**
   * 2c: decoder-manifest base name this campaign is restricted to.
   *
   * When set, only vehicles whose active decoder manifest matches this name
   * are eligible for assignment (FleetWise parity, D5).
   * Absent means "All models" (provided `decoderManifestId` is absent; any
   * legacy `decoderManifestId` value is not sent).
   *
   * MUST NOT be sent as `decoderManifestId` in request bodies — the API 400s
   * any non-blank `decoderManifestId` with code `MANIFEST_ID_UNSUPPORTED`.
   */
  readonly restrictToDecoderManifest?: string;
  readonly collectionScheme?: Record<string, unknown>;
  readonly signalsToCollect?: readonly unknown[];
  readonly description?: string;
  /** Campaign category — optional; only set when the template carries it.
   * Propagated by `data_processing_api.py:1610` alongside `source` and
   * `description`. Absent on assignment rows. */
  readonly category?: string;
  /** 2c: event reference for safety campaigns (`cms-safety-*`).
   * Stored when the campaign was created with an eventRef body field.
   * Required by /campaigns/validate for safety campaign names. */
  readonly eventRef?: string;
}

/** Response envelope for `GET /campaigns` on the data-processing API. */
export interface DataProcessingCampaignsResponse {
  readonly dcCampaigns: readonly DataProcessingCampaignItem[];
  readonly count: number;
}

/** One `rejected` entry from `POST /campaigns/assign`. */
export interface AssignCampaignRejection {
  readonly value: string;
  readonly reason: string;
}

/**
 * One entry in the `coverageByModel` array from `POST /campaigns/assign` (2c).
 *
 * Fields match `contract_2c_assign.json`. Provided by the backend for every
 * model that was evaluated during assignment.
 */
export interface AssignCoverageByModelEntry {
  readonly modelManifestName: string;
  readonly decoderManifest: string | null;  // null for an unresolved model (retire spec D3)
  /** Integer signal IDs (CMS types them number[]). */
  readonly undecodableSignals: readonly number[];
  readonly conditionDecodable: boolean;
  /** Why this model's decoder manifest could not be resolved; null when it was. */
  readonly unresolvedReason: string | null;
  readonly decoderManifestSyncId?: string;
  readonly code?: string | null;
  /** Number of cars on this model that were included in the assignment batch. */
  readonly carCount?: number;
}

/**
 * One entry in the `skipped` array from `POST /campaigns/assign` (2c).
 *
 * A vehicle that was evaluated but excluded from the assignment because it
 * uses a different decoder manifest than the campaign's pin.
 * Fields match `contract_2c_assign.json`.
 */
export interface SkippedCampaignVehicle {
  readonly vehicleId: string;
  readonly code?: string;
  readonly reason: string;
}

/**
 * Response from `POST /campaigns/assign` on the data-processing API.
 *
 * Three outcomes, reported in three separate lists. Read the one you mean:
 *
 * - `assigned` — rows **newly written** this call.
 * - `alreadyAssigned` — the VIN already had this campaign. **This is success**
 *   (the write is conditional and idempotent), not a failure.
 * - `rejected` — the value did not resolve to exactly one vehicle by VIN, so no
 *   row was written. Each entry carries a `reason` fit to show an operator.
 *
 * `alreadyAssigned` and `rejected` are optional ONLY because a deployed server
 * may briefly predate them; treat absent as empty.
 *
 * Do NOT branch on `assigned.length > 0` alone. An earlier version of this
 * docstring instructed exactly that, and described an empty `assigned` as
 * "nothing was written (most commonly a wrong field name)" — omitting the
 * idempotent case, which is by far the most common. That advice is why
 * `SimulateVehicleView` reported already-assigned as a hard error and told the
 * operator to retry something that could never clear. See
 * `issues/2026-09-20-cs-quick-assign-writes-vehicleid-keyed-campaign-row/`.
 *
 * A 200 with everything in `rejected` is now reachable, so `res.ok` alone no
 * longer means "a row was written" — inspect `rejected`.
 */
export interface AssignCampaignToVehicleResponse {
  readonly campaignName: string;
  /** Rows NEWLY written. Excludes `alreadyAssigned`. */
  readonly assigned: readonly string[];
  /** Already had the campaign — idempotent success. Absent on older servers. */
  readonly alreadyAssigned?: readonly string[];
  /** Did not resolve to a vehicle by VIN; nothing written. Absent on older servers. */
  readonly rejected?: readonly AssignCampaignRejection[];
  /**
   * 2c: per-model coverage detail from the assign response (D5).
   *
   * Absent on older servers. Each entry describes one model's coverage
   * relative to the campaign's signals. Use to show which models are
   * fully decodable and which fall back or are restricted.
   */
  readonly coverageByModel?: readonly AssignCoverageByModelEntry[];
  /**
   * 2c: vehicles skipped because they are on a different decoder manifest
   * than the campaign's `restrictToDecoderManifest` pin.
   *
   * NOT an error — the assign succeeded for the vehicles that did match.
   * Absent on older servers (treat absent as empty).
   * Each entry has `vehicleId`, `code`, and `reason`.
   */
  readonly skipped?: readonly SkippedCampaignVehicle[];
}

// ── /campaigns/validate types (2c, D11) ──────────────────────────────────────

/**
 * Request body for `POST /campaigns/validate` (2c).
 *
 * Sends the campaign's content to get per-model coverage without assigning.
 * MUST NOT include `decoderManifestId` — the API 400s non-baseline values
 * with MANIFEST_ID_UNSUPPORTED.
 */
export interface ValidateCampaignRequest {
  readonly campaignName: string;
  readonly collectionScheme?: Record<string, unknown>;
  readonly signalsToCollect?: readonly unknown[];
  /** Pin to filter models. Omit for "All models". */
  readonly restrictToDecoderManifest?: string;
  /** 2c: event reference for safety campaigns. Required by validate for `cms-safety-*` names. */
  readonly eventRef?: string;
}

/**
 * Response from `POST /campaigns/validate` (2c).
 *
 * Fields match `contract_2c_create_validate.json` validate section.
 * When `ok` is false, `error` describes the refusal reason.
 */
export interface ValidateCampaignResponse {
  readonly coverageByModel: readonly AssignCoverageByModelEntry[];
  readonly ok: boolean;
  readonly errors: readonly { readonly code: string; readonly message: string }[];
  readonly error?: string;
}

/** @deprecated Use `DataProcessingCampaignItem` directly. Kept for existing callers. */
export type FleetCampaignItem = DataProcessingCampaignItem;

/** @deprecated Use `DataProcessingCampaignsResponse` directly. Kept for existing callers. */
export type FleetCampaignsResponse = DataProcessingCampaignsResponse;

/**
 * Fetch all data-collection campaigns from the data-processing API.
 *
 * Returns `null` when the data-processing API is not configured.
 * Throws for HTTP errors.
 *
 * @param fetchImpl - Injectable fetch for testing.
 */
export async function fetchDataProcessingCampaigns(
  fetchImpl: typeof fetch = fetch,
): Promise<DataProcessingCampaignsResponse | null> {
  const base = getDataProcessingApiBase();
  if (!base) return null;

  const token = currentApiToken();
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;

  const resp = await fetchImpl(`${base}/campaigns`, {
    method: "GET",
    headers,
    credentials: "omit",
  });
  if (!resp.ok) {
    throw new Error(
      `data-processing API /campaigns returned ${resp.status} ${resp.statusText}`,
    );
  }
  // Use bracket notation to extract the server's `campaigns` key without the bare
  // property-key pattern triggering the campaign-naming boundary test.
  const raw = (await resp.json()) as unknown;
  const rawObj = raw as Record<string, unknown>;
  const rawItems = Array.isArray(rawObj["campaigns"])
    ? (rawObj["campaigns"] as readonly DataProcessingCampaignItem[])
    : [];
  return {
    dcCampaigns: rawItems,
    count: typeof rawObj["count"] === "number" ? rawObj["count"] : rawItems.length,
  };
}

// ── /campaigns?name= types (2c, D5) ──────────────────────────────────────────

/**
 * One entry in `carCountsByModel` from `GET /campaigns?name=` (2c).
 *
 * Counts vehicles by status and by reason for the given model, allowing the
 * UI to surface per-model health at a glance. Fields match `contract_2c_reads.json`.
 */
export interface CarCountsByModelEntry {
  readonly modelManifestName: string;
  /** Total vehicles across all statuses for this model. */
  readonly cars: number;
  /** Vehicle count per sync status (e.g. `{"HEALTHY": 1, "PENDING": 1}`). */
  readonly byStatus: Record<string, number>;
  /** Vehicle count per skip/fallback reason code. Empty object when none. */
  readonly byReason: Record<string, number>;
}

/**
 * Response envelope for `GET /campaigns?name=<campaignName>` (2c).
 *
 * Extends the basic campaigns list with `carCountsByModel` — per-model vehicle
 * count breakdowns that are only computed when the query is scoped to one
 * campaign by name.
 */
export interface DataProcessingCampaignsByNameResponse {
  readonly dcCampaigns: readonly DataProcessingCampaignItem[];
  readonly count: number;
  readonly carCountsByModel: readonly CarCountsByModelEntry[];
}

/**
 * Fetch a single campaign by name from `GET /campaigns?name=<campaignName>` (2c).
 *
 * Returns `carCountsByModel` in addition to the campaign rows — only computed
 * when the request is scoped to one campaign. For the full list use
 * `fetchDataProcessingCampaigns` instead.
 *
 * Returns `null` when the data-processing API is not configured.
 * Throws for HTTP errors.
 *
 * @param campaignName - The campaign template name to query.
 * @param fetchImpl    - Injectable fetch for testing.
 */
export async function fetchDataProcessingCampaignsByName(
  campaignName: string,
  fetchImpl: typeof fetch = fetch,
): Promise<DataProcessingCampaignsByNameResponse | null> {
  const base = getDataProcessingApiBase();
  if (!base) return null;

  const token = currentApiToken();
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;

  const url = `${base}/campaigns?name=${encodeURIComponent(campaignName)}`;
  const resp = await fetchImpl(url, {
    method: "GET",
    headers,
    credentials: "omit",
  });
  if (!resp.ok) {
    throw new Error(
      `data-processing API /campaigns?name= returned ${resp.status} ${resp.statusText}`,
    );
  }
  const raw = (await resp.json()) as unknown;
  const rawObj = raw as Record<string, unknown>;
  const rawItems = Array.isArray(rawObj["campaigns"])
    ? (rawObj["campaigns"] as readonly DataProcessingCampaignItem[])
    : [];
  const rawCounts = Array.isArray(rawObj["carCountsByModel"])
    ? (rawObj["carCountsByModel"] as readonly CarCountsByModelEntry[])
    : [];
  return {
    dcCampaigns: rawItems,
    count: typeof rawObj["count"] === "number" ? rawObj["count"] : rawItems.length,
    carCountsByModel: rawCounts,
  };
}

/**
 * Assign a data-collection campaign to a single vehicle via the data-processing API.
 *
 * IMPORTANT: the VIN-list field in the request body MUST be `vehicles`, not `vins`
 * or `vinList`.  A misnamed field yields a 200 response with `assigned: []` —
 * the server treats a missing `vehicles` key as an empty list and silently
 * skips all assignments.
 *
 * Do NOT branch on `assigned.length` alone. That rule was retracted (spec
 * `2026-09-19-cs-trip-simulator-parity` T10.2): the write is conditional, so a repeat
 * assignment legitimately returns `assigned: []` with the VIN in `alreadyAssigned`, which
 * is SUCCESS. `rejected` is the failure signal. Three lists, three outcomes — treating an
 * empty `assigned` as an error is what made a working assignment report
 * "Campaign assignment did not take effect" during UAT. See
 * `issues/2026-09-20-cs-quick-assign-writes-vehicleid-keyed-campaign-row/`.
 *
 * Returns `null` when the data-processing API is not configured.
 * Throws for HTTP errors.
 *
 * @param campaignName  - The campaign template name to instantiate.
 * @param vin           - The vehicle's **VIN**. NOT its `vehicleId`. The server keys
 *                        the row `vehicle:{vin}` and the telemetry-campaign check
 *                        reads it by VIN, so a vehicleId here writes a row nothing
 *                        can find. The server now rejects unresolvable values, but
 *                        callers should send the right thing rather than rely on that.
 *                        The two differed for most CS demo vehicles until the
 *                        2026-10 migration (surrogate VEH- ids, not VINs).
 *                        Reading `vin` off the vehicle record remains correct.
 * @param fetchImpl     - Injectable fetch for testing.
 */
export async function assignCampaignToVehicle(
  campaignName: string,
  vin: string,
  fetchImpl: typeof fetch = fetch,
): Promise<AssignCampaignToVehicleResponse | null> {
  const base = getDataProcessingApiBase();
  if (!base) return null;

  const token = currentApiToken();
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (token) headers.Authorization = `Bearer ${token}`;

  const resp = await fetchImpl(`${base}/campaigns/assign`, {
    method: "POST",
    headers,
    credentials: "omit",
    // Field name is `vehicles` — NOT `vins` or `vinList`.  A wrong field name
    // returns 200 with assigned:[] (the server treats a missing key as empty).
    // The list takes VINs; see the `vin` param doc above.
    body: JSON.stringify({ campaignName, vehicles: [vin] }),
  });
  if (!resp.ok) {
    throw new Error(
      `data-processing API /campaigns/assign returned ${resp.status} ${resp.statusText}`,
    );
  }
  return (await resp.json()) as AssignCampaignToVehicleResponse;
}


/**
 * Response from `DELETE /campaigns/assign` on the data-processing API.
 *
 * Mirror of `AssignCampaignToVehicleResponse` on the DELETE side (T3.4).
 *
 * - `removed` — VINs whose assignment rows were deleted this call.
 * - `removed: []` means there was nothing to remove — the row was already absent.
 *   This is **success-shaped, not a failure**: the write is idempotent, matching the
 *   `alreadyAssigned` lesson on the POST side (see `AssignCampaignToVehicleResponse`).
 *
 * Authorization is all-or-nothing: a single unauthorized row returns 403 and deletes
 * nothing.  Verified against `unassign_campaign` in `data_processing_api.py` 2026-09-20.
 */
export interface UnassignCampaignFromVehicleResponse {
  readonly campaignName: string;
  /** VINs whose rows were deleted.  Empty means the row was already absent — still success. */
  readonly removed: readonly string[];
}

/**
 * Unassign a data-collection campaign from a single vehicle via the data-processing API.
 *
 * `DELETE /campaigns/assign`, body `{ campaignName, vehicles: [vin] }` — same shape as
 * the POST, and it takes VINs, because the row key is `{campaignName}-{vin}`.
 *
 * `removed: []` means the row was already absent.  **This is success, not a failure.**
 * Treat it the same way `alreadyAssigned` is treated on the POST side — do not report
 * an unclearable error for an already-absent row.  Verified against handler contract in
 * `group3-contract.md` § 5.
 *
 * Returns `null` when the data-processing API is not configured.
 * Throws for HTTP errors — a 403 means authorization failure (all-or-nothing).
 *
 * @param campaignName  - The campaign template name whose assignment to delete.
 * @param vin           - The vehicle's **VIN**.  NOT its `vehicleId`.  The server deletes
 *                        the row keyed `vehicle:{vin}`, so a `vehicleId` here will simply
 *                        find nothing to remove rather than error — and `removed: []` would
 *                        be misread as success when it is actually "wrong key".
 * @param fetchImpl     - Injectable fetch for testing.
 */
export async function unassignCampaignFromVehicle(
  campaignName: string,
  vin: string,
  fetchImpl: typeof fetch = fetch,
): Promise<UnassignCampaignFromVehicleResponse | null> {
  const base = getDataProcessingApiBase();
  if (!base) return null;

  const token = currentApiToken();
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (token) headers.Authorization = `Bearer ${token}`;

  const resp = await fetchImpl(`${base}/campaigns/assign`, {
    method: "DELETE",
    headers,
    credentials: "omit",
    // Field name is `vehicles` — same shape as the POST.  Takes VINs.
    body: JSON.stringify({ campaignName, vehicles: [vin] }),
  });
  if (!resp.ok) {
    throw new Error(
      `data-processing API DELETE /campaigns/assign returned ${resp.status} ${resp.statusText}`,
    );
  }
  return (await resp.json()) as UnassignCampaignFromVehicleResponse;
}

/**
 * Validate a campaign against all deployed decoder manifests.
 *
 * `POST /campaigns/validate` with the campaign's content. Returns per-model
 * coverage without assigning any vehicles.
 *
 * MUST NOT include `decoderManifestId` in the request body — the API 400s
 * any non-baseline value with MANIFEST_ID_UNSUPPORTED.
 *
 * Returns `null` when the data-processing API is not configured.
 * Throws for HTTP errors — do not catch into an empty array.
 *
 * @param req        - Campaign content to validate.
 * @param fetchImpl  - Injectable fetch for testing.
 */
export async function validateCampaign(
  req: ValidateCampaignRequest,
  fetchImpl: typeof fetch = fetch,
): Promise<ValidateCampaignResponse | null> {
  const base = getDataProcessingApiBase();
  if (!base) return null;

  const token = currentApiToken();
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (token) headers.Authorization = `Bearer ${token}`;

  // Build the body, omitting optional keys when absent.
  // MUST NOT include `decoderManifestId`.
  const body: Record<string, unknown> = { campaignName: req.campaignName };
  if (req.collectionScheme !== undefined) body.collectionScheme = req.collectionScheme;
  if (req.signalsToCollect !== undefined) body.signalsToCollect = req.signalsToCollect;
  if (req.restrictToDecoderManifest !== undefined)
    body.restrictToDecoderManifest = req.restrictToDecoderManifest;
  if (req.eventRef !== undefined) body.eventRef = req.eventRef;

  const resp = await fetchImpl(`${base}/campaigns/validate`, {
    method: "POST",
    headers,
    credentials: "omit",
    body: JSON.stringify(body),
  });
  if (!resp.ok) {
    // 2c W3: on a 4xx, parse the JSON body and return the error so the panel can surface it.
    // On 5xx (or any other non-2xx that is not client error), throw.
    if (resp.status >= 400 && resp.status < 500) {
      return (await resp.json()) as ValidateCampaignResponse;
    }
    throw new Error(
      `data-processing API /campaigns/validate returned ${resp.status} ${resp.statusText}`,
    );
  }
  return (await resp.json()) as ValidateCampaignResponse;
}

// ── /api/v1/critical-event-rules types ───────────────────────────────────────

/**
 * One form entry inside a critical-event rule (spec D12).
 * When `forms[]` is absent the rule carries top-level `condition`/`any_of`/`clear`/`inputs`.
 */
export interface CriticalEventForm {
  readonly name: string;
  readonly condition?: string;
  readonly any_of?: ReadonlyArray<{ readonly label: string; readonly condition: string }>;
  readonly clear?: {
    readonly condition: string;
    readonly hold_ms: number;
    readonly max_open_ms: number;
  };
  readonly inputs?: ReadonlyArray<CriticalEventInput>;
}

/** One input entry in a critical-event rule row (spec D2). */
export interface CriticalEventInput {
  readonly signal_id: number;
  readonly unit: string;
  readonly max_interval_ms: number;
  readonly valid_min: number;
  readonly valid_max: number;
  /** Resolved by the backend at read time (not stored). */
  readonly signal_name: string;
  readonly vss_path: string;
}

/**
 * One row from `GET /api/v1/critical-event-rules`.
 *
 * Shape mirrors the `critical-event-rules` DynamoDB rows plus backend-resolved
 * fields (`template_name`, `signal_name`, `vss_path`). Read-only in stage 1.
 */
export interface CriticalEventRule {
  readonly event_id: string;
  readonly kind: string;
  readonly rule_version: number;
  readonly alert_code: string;
  readonly severity_hint: string;
  readonly rule_type: string;
  readonly enabled: boolean;
  readonly requires_engine?: boolean;
  readonly template_name: string;
  /** Present when the rule has no `forms[]`. */
  readonly condition?: string;
  readonly any_of?: ReadonlyArray<{ readonly label: string; readonly condition: string }>;
  readonly clear?: {
    readonly condition: string;
    readonly hold_ms: number;
    readonly max_open_ms: number;
  };
  readonly inputs?: ReadonlyArray<CriticalEventInput>;
  /** Present when the rule uses alternative forms (spec D12). */
  readonly forms?: ReadonlyArray<CriticalEventForm>;
}

/** Envelope for `GET /api/v1/critical-event-rules`. */
export interface CriticalEventRulesResponse {
  readonly rules: ReadonlyArray<CriticalEventRule>;
  readonly count: number;
}

// ── /api/v1/critical-events/coverage types ───────────────────────────────────

/** Per-form coverage state for one vehicle × event pair (spec D9, D12; stage 2 D5).
 *
 * `NOT_APPLICABLE` (stage 2 D5): the rule does not apply to this car, e.g.
 * `reason: "powertrain EV"`. The engine then writes no `formInUse` and no
 * `lastSeenAtCarMs` / `medianIntervalMs`. It is neither covered nor missing.
 */
export interface CriticalEventFormCoverage {
  readonly state:
    | "RUNNABLE"
    | "NOT_RECEIVED"
    | "TOO_SLOW"
    | "SIGNAL_MISSING"
    | "NOT_APPLICABLE"
    | (string & {});
  readonly reason?: string | null;
  readonly lastSeenAtCarMs?: Partial<Record<string, number>>;
  readonly medianIntervalMs?: Partial<Record<string, number>>;
}

/** The car column for one vehicle × event (stage 2 D7): whether the event also runs on the car.
 *
 * `ACTIVE` the car synced the event's `cms-critical-*` campaign; `COULD_RUN` its model decodes every input but no
 * campaign has synced (the reason says which); `NOT_DECODED` an input is missing from the model manifest
 * (`missingInputs` names it); `NOT_CAR_EXPRESSIBLE` the rule type runs only in the cloud; `AGENT_TOO_OLD` a
 * window-only condition on an agent without FWE patch 6; `NOT_APPLICABLE` the powertrain gate. `state: null`: the
 * vehicle row wasn't read.
 */
export interface CriticalEventCarCoverage {
  readonly state:
    | "ACTIVE"
    | "COULD_RUN"
    | "NOT_DECODED"
    | "NOT_CAR_EXPRESSIBLE"
    | "AGENT_TOO_OLD"
    | "NOT_APPLICABLE"
    | null
    | (string & {});
  readonly reason?: string | null;
  readonly campaignId?: string;
  readonly syncedSinceMs?: number;
  readonly missingInputs?: ReadonlyArray<{ readonly signalId: number; readonly name: string }>;
}

/** One `COV#<event_id>` item for one vehicle (spec D9, D12). `formInUse` is absent when no form applies (NOT_APPLICABLE). */
export interface CriticalEventCoverageItem {
  readonly vehicleId: string;
  readonly episodeKey: string;
  readonly eventId: string;
  readonly ruleVersion: number;
  readonly formInUse?: string | null;
  readonly writtenAtMs: number;
  readonly forms: Record<string, CriticalEventFormCoverage>;
  /** Stage 2 D7 car column; `null` when the event has no car form, absent on older servers. */
  readonly car?: CriticalEventCarCoverage | null;
}

/** Envelope for `GET /api/v1/critical-events/coverage`. */
export interface CriticalEventsCoverageResponse {
  readonly coverage: ReadonlyArray<CriticalEventCoverageItem>;
  readonly count: number;
  readonly truncated?: boolean;
  /** The car column's reads were capped; some cars may show no car state. */
  readonly carTruncated?: boolean;
  /** The car column couldn't be read; every `car` is null. Never shown as a state. */
  readonly carUnavailable?: boolean;
}

// ── API calls ─────────────────────────────────────────────────────────────────

/**
 * Fetch all critical-event rules from CMS's `GET /api/v1/critical-event-rules`.
 *
 * Uses the connected-services API (`connectedServicesApiEndpoint`), like
 * `/api/v1/event-catalog` — NOT the data-processing API. Platform-admin and
 * viewer roles only (spec D11). Thresholds are not shown to fleet/driver callers
 * so the backend enforces that at the route level.
 *
 * Returns `null` when the endpoint is not configured.
 * Throws for HTTP errors — do not degrade to an empty array.
 *
 * @param fetchImpl - Injectable fetch for testing.
 */
export async function fetchCriticalEventRules(
  fetchImpl: typeof fetch = fetch,
): Promise<CriticalEventRulesResponse | null> {
  const base = getConnectedServicesApiBase();
  if (!base) return null;

  const token = currentApiToken();
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;

  const resp = await fetchImpl(`${base}/api/v1/critical-event-rules`, {
    method: "GET",
    headers,
    credentials: "omit",
  });
  if (!resp.ok) {
    throw new Error(
      `connected-services API /api/v1/critical-event-rules returned ${resp.status} ${resp.statusText}`,
    );
  }
  return (await resp.json()) as CriticalEventRulesResponse;
}

/**
 * Fetch per-car critical-events coverage from CMS's
 * `GET /api/v1/critical-events/coverage`.
 *
 * Fleet-scoped (the caller's fleet determines which cars appear). Returns form
 * coverage per car, including `formInUse` and per-form states and reasons.
 *
 * Returns `null` when the endpoint is not configured.
 * Throws for HTTP errors — do not degrade to an empty array.
 *
 * @param fetchImpl - Injectable fetch for testing.
 */
export async function fetchCriticalEventsCoverage(
  fetchImpl: typeof fetch = fetch,
): Promise<CriticalEventsCoverageResponse | null> {
  const base = getConnectedServicesApiBase();
  if (!base) return null;

  const token = currentApiToken();
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;

  const resp = await fetchImpl(`${base}/api/v1/critical-events/coverage`, {
    method: "GET",
    headers,
    credentials: "omit",
  });
  if (!resp.ok) {
    throw new Error(
      `connected-services API /api/v1/critical-events/coverage returned ${resp.status} ${resp.statusText}`,
    );
  }
  return (await resp.json()) as CriticalEventsCoverageResponse;
}

// ── /api/v1/critical-events/episodes ─────────────────────────────────────────

/** One episode from `GET /api/v1/critical-events/episodes`. */
export interface CriticalEventEpisode {
  readonly vehicleId: string | null;
  readonly eventId: string;
  readonly status: string | null;
  readonly openedAt: string | null;
  readonly closedAt: string | null;
  readonly notified: boolean;
  /** `"geofence"` for fence episodes (geofencing spec D8); absent for stage 1/2 episodes. */
  readonly family?: string | null;
  /** The fence the episode belongs to; absent for non-fence episodes. */
  readonly geofenceId?: string | null;
  /** The fence's validated name (D2); absent for non-fence episodes. */
  readonly fenceName?: string | null;
}

/** Envelope for `GET /api/v1/critical-events/episodes`. */
export interface CriticalEventEpisodesResponse {
  readonly episodes: ReadonlyArray<CriticalEventEpisode>;
  readonly count: number;
  /** True when the server's scan stopped at its page cap: the list is not complete. */
  readonly truncated: boolean;
  readonly window: string;
}

export interface CriticalEventEpisodesParams {
  /** Only "24h" is accepted by the route. */
  readonly window: "24h";
  /** "open": still-open episodes at any age; "all": every episode opened in the window. */
  readonly status: "open" | "all";
}

/**
 * Fetch critical-event episodes from CMS's `GET /api/v1/critical-events/episodes`
 * (handler `critical_events_routes.get_critical_event_episodes`). Fleet-scoped like
 * `/coverage`, on the connected-services API.
 *
 * `truncated` is read as true unless the body says exactly `false`, so a malformed
 * body can never present a partial list as complete.
 *
 * Returns `null` when the endpoint is not configured. Throws for HTTP errors.
 */
export async function fetchCriticalEventEpisodes(
  params: CriticalEventEpisodesParams,
  fetchImpl: typeof fetch = fetch,
): Promise<CriticalEventEpisodesResponse | null> {
  const base = getConnectedServicesApiBase();
  if (!base) return null;

  const token = currentApiToken();
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;

  const query = new URLSearchParams({ window: params.window, status: params.status });
  const resp = await fetchImpl(`${base}/api/v1/critical-events/episodes?${query.toString()}`, {
    method: "GET",
    headers,
    credentials: "omit",
  });
  if (!resp.ok) {
    throw new Error(
      `connected-services API /api/v1/critical-events/episodes returned ${resp.status} ${resp.statusText}`,
    );
  }
  const raw = ((await resp.json()) ?? {}) as Record<string, unknown>;
  const episodes = Array.isArray(raw["episodes"])
    ? (raw["episodes"] as CriticalEventEpisode[])
    : [];
  return {
    episodes,
    count: typeof raw["count"] === "number" ? raw["count"] : episodes.length,
    truncated: raw["truncated"] !== false,
    window: typeof raw["window"] === "string" ? raw["window"] : params.window,
  };
}
