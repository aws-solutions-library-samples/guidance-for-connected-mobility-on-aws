// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Data-products admin client — 5.B coverage.
 *
 * Spec: `.kiro/specs/2026-11-09-cs-data-products/` task 5.B.
 *
 * Tests per function: URL, method, Authorization header, body (POST),
 * null-when-unconfigured, error status (SubscriptionsApiError), and each
 * discriminated 4xx case from the contract fixtures.
 *
 * Also includes compile-time shape checks: each contract case body is assigned
 * to its declared TypeScript type without a type assertion, so tsc catches any
 * drift between the contract and the type declaration.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { STORAGE_KEY_ID_TOKEN } from "../../auth";
import {
  confirmGrant,
  confirmRevoke,
  fetchConsentCoverage,
  fetchConsentRequests,
  fetchProductCoverage,
  fetchProductDelivery,
  fetchVehicleConsent,
  listGrants,
  previewGrant,
  previewRevoke,
  SubscriptionsApiError,
  type ConsentCoverageResponse,
  type ConsentRequestsResponse,
  type GrantOperationResult,
  type ListGrantsResponse,
  type ProductCoverageResponse,
  type ProductDeliveryResponse,
  type ProductCatalogResponse,
  type VehicleConsentResponse,
} from "../subscriptionsClient";

// ── Compile-time contract shape checks ───────────────────────────────────────
//
// Each assignment is a structural check: if the contract body cannot be assigned
// to the declared type without a type assertion, tsc will error here, surfacing
// drift before tests run.

import grantsContract from "../__fixtures__/grants-contract.json";
import dataSharingContract from "../__fixtures__/data-sharing-contract.json";
import productsContract from "../__fixtures__/products-contract.json";

// products contract body → ProductCatalogResponse
const _productCatalog: ProductCatalogResponse = productsContract.products.body;
void _productCatalog;

// grants list → ListGrantsResponse
const _grantsList: ListGrantsResponse = grantsContract.list.body;
void _grantsList;

// grant preview (vins) → ok kind body shape
type OkGrantBody = Omit<Extract<GrantOperationResult, { kind: "ok" }>, "kind">;
const _previewVins: OkGrantBody = grantsContract.grant_preview_vins.body;
void _previewVins;
const _previewFleet: OkGrantBody = grantsContract.grant_preview_fleet.body;
void _previewFleet;
const _confirmGrant: OkGrantBody = grantsContract.grant_confirm.body;
void _confirmGrant;
const _revokePreview: OkGrantBody = grantsContract.revoke_preview.body;
void _revokePreview;
const _revokeConfirm: OkGrantBody = grantsContract.revoke_confirm.body;
void _revokeConfirm;

// discriminated 4xx
type CountChangedBody = Omit<Extract<GrantOperationResult, { kind: "count_changed" }>, "kind">;
const _countChanged: CountChangedBody = grantsContract.grant_count_changed.body;
void _countChanged;

type MalformedVinsBody = Omit<Extract<GrantOperationResult, { kind: "malformed_vins" }>, "kind">;
const _malformedVins: MalformedVinsBody = grantsContract.grant_bad_vin.body;
void _malformedVins;

// data-sharing contract bodies
const _coverage: ProductCoverageResponse = dataSharingContract.coverage.body;
void _coverage;
const _delivery: ProductDeliveryResponse = dataSharingContract.delivery.body;
void _delivery;
const _consentCoverage: ConsentCoverageResponse = dataSharingContract.consent_coverage.body;
void _consentCoverage;
const _consentOwner: VehicleConsentResponse = dataSharingContract.consent_vehicle_owner.body;
void _consentOwner;
const _consentFleet: VehicleConsentResponse = dataSharingContract.consent_vehicle_fleet.body;
void _consentFleet;
const _consentRequests: ConsentRequestsResponse = dataSharingContract.consent_requests.body;
void _consentRequests;

// ─────────────────────────────────────────────────────────────────────────────

const BASE = "https://subscriptions.example.invalid";
const ID_TOKEN = "ID.TOKEN.the-authorizer-accepts-this-one";
const ACCESS_TOKEN = "ACCESS.TOKEN.this-one-401s";

function recordingFetch(body: unknown = {}) {
  return vi.fn(async (_url: string, init?: RequestInit) => {
    void _url;
    return {
      ok: true,
      status: 200,
      statusText: "OK",
      json: async () => body,
      __init: init,
    } as unknown as Response;
  });
}

function statusFetch(status: number, body: unknown = {}) {
  return vi.fn(async () => ({
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 403 ? "Forbidden" : status === 400 ? "Bad Request" : "Conflict",
    json: async () => body,
  } as unknown as Response));
}

function headersOf(mock: ReturnType<typeof recordingFetch>): Record<string, string> {
  const init = mock.mock.calls[0][1] as RequestInit;
  return (init.headers ?? {}) as Record<string, string>;
}

function urlOf(mock: ReturnType<typeof recordingFetch>): string {
  return mock.mock.calls[0][0] as string;
}

function methodOf(mock: ReturnType<typeof recordingFetch>): string {
  return ((mock.mock.calls[0][1] as RequestInit).method ?? "GET") as string;
}

function bodyOf(mock: ReturnType<typeof recordingFetch>): unknown {
  const raw = (mock.mock.calls[0][1] as RequestInit).body;
  return raw ? JSON.parse(raw as string) : undefined;
}

beforeEach(() => {
  window.runtimeConfig = {
    cognitoUserPoolId: "<pool-id>",
    cognitoClientId: "testclientid00000001",
    cognitoDomain: "portal.example.invalid",
    connectedServicesApiEndpoint: "https://api.example.invalid",
    subscriptionsApiEndpoint: BASE,
    simulationApiEndpoint: "https://simulation.example.invalid",
    simulationProductRuleName: "cms_staging_cs_product_meridian_ev_rule",
    dataProcessingApiEndpoint: "https://data-processing.example.invalid",
    callbackOrigin: "https://connected-services.example.invalid",
  };
  sessionStorage.clear();
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, ID_TOKEN);
});

afterEach(() => {
  delete window.runtimeConfig;
  sessionStorage.clear();
  vi.restoreAllMocks();
});

// ── listGrants ────────────────────────────────────────────────────────────────

describe("listGrants", () => {
  it("calls GET /admin/grants with product query param", async () => {
    const f = recordingFetch({ rows: [], next_cursor: null });
    await listGrants({ product: "charging-sessions-v1" }, f as unknown as typeof fetch);
    expect(urlOf(f)).toBe(`${BASE}/admin/grants?product=charging-sessions-v1`);
    expect(methodOf(f)).toBe("GET");
  });

  it("sends fleet_ref (not fleetRef) in the query string", async () => {
    const f = recordingFetch({ rows: [], next_cursor: null });
    await listGrants({ product: "charging-sessions-v1", fleetRef: "flt_abc123" }, f as unknown as typeof fetch);
    expect(urlOf(f)).toContain("fleet_ref=flt_abc123");
    expect(urlOf(f)).not.toContain("fleetRef=");
  });

  it("includes state in the query when provided", async () => {
    const f = recordingFetch({ rows: [], next_cursor: null });
    await listGrants({ product: "charging-sessions-v1", state: "granted" }, f as unknown as typeof fetch);
    expect(urlOf(f)).toContain("state=granted");
  });

  it("includes cursor in the query when provided", async () => {
    const f = recordingFetch({ rows: [], next_cursor: null });
    await listGrants({ product: "charging-sessions-v1", cursor: "tok123" }, f as unknown as typeof fetch);
    expect(urlOf(f)).toContain("cursor=tok123");
  });

  it("sends Bearer <idToken>", async () => {
    const f = recordingFetch({ rows: [], next_cursor: null });
    await listGrants({ product: "charging-sessions-v1" }, f as unknown as typeof fetch);
    expect(headersOf(f).Authorization).toBe(`Bearer ${ID_TOKEN}`);
  });

  it("returns null when endpoint not configured", async () => {
    window.runtimeConfig = { ...window.runtimeConfig!, subscriptionsApiEndpoint: "" };
    const f = recordingFetch();
    expect(await listGrants({ product: "charging-sessions-v1" }, f as unknown as typeof fetch)).toBeNull();
    expect(f).not.toHaveBeenCalled();
  });

  it("throws SubscriptionsApiError on 403", async () => {
    const f = statusFetch(403, { error: "Forbidden" });
    await expect(
      listGrants({ product: "charging-sessions-v1" }, f as unknown as typeof fetch),
    ).rejects.toBeInstanceOf(SubscriptionsApiError);
  });

  it("throws SubscriptionsApiError with status on non-2xx", async () => {
    const f = statusFetch(403, { error: "Forbidden" });
    const err = await listGrants({ product: "charging-sessions-v1" }, f as unknown as typeof fetch).catch((e) => e);
    expect((err as SubscriptionsApiError).status).toBe(403);
  });
});

// ── previewGrant ──────────────────────────────────────────────────────────────

describe("previewGrant", () => {
  const PREVIEW_BODY = { product_id: "charging-sessions-v1", vins: ["MRDN0000001000003"] };

  it("POSTs to /admin/grants", async () => {
    const f = recordingFetch(grantsContract.grant_preview_vins.body);
    await previewGrant(PREVIEW_BODY, f as unknown as typeof fetch);
    expect(urlOf(f)).toBe(`${BASE}/admin/grants`);
    expect(methodOf(f)).toBe("POST");
  });

  it("does NOT include confirm in the body", async () => {
    const f = recordingFetch(grantsContract.grant_preview_vins.body);
    await previewGrant(PREVIEW_BODY, f as unknown as typeof fetch);
    expect(bodyOf(f)).not.toHaveProperty("confirm");
  });

  it("sends Bearer <idToken>", async () => {
    const f = recordingFetch(grantsContract.grant_preview_vins.body);
    await previewGrant(PREVIEW_BODY, f as unknown as typeof fetch);
    expect(headersOf(f).Authorization).toBe(`Bearer ${ID_TOKEN}`);
  });

  it("sends Content-Type application/json", async () => {
    const f = recordingFetch(grantsContract.grant_preview_vins.body);
    await previewGrant(PREVIEW_BODY, f as unknown as typeof fetch);
    expect(headersOf(f)["Content-Type"]).toBe("application/json");
  });

  it("returns null when endpoint not configured", async () => {
    window.runtimeConfig = { ...window.runtimeConfig!, subscriptionsApiEndpoint: "" };
    const f = recordingFetch();
    expect(await previewGrant(PREVIEW_BODY, f as unknown as typeof fetch)).toBeNull();
    expect(f).not.toHaveBeenCalled();
  });

  it("returns {kind: 'ok'} with preview fields on 200", async () => {
    const f = recordingFetch(grantsContract.grant_preview_vins.body);
    const result = await previewGrant(PREVIEW_BODY, f as unknown as typeof fetch);
    expect(result).toMatchObject({ kind: "ok", planned: 1, unchanged: 0 });
  });

  it("returns {kind: 'malformed_vins'} on 400 malformed_vins (contract: grant_bad_vin)", async () => {
    const f = statusFetch(400, grantsContract.grant_bad_vin.body);
    const result = await previewGrant(PREVIEW_BODY, f as unknown as typeof fetch);
    expect(result).toMatchObject({ kind: "malformed_vins", vins: ["BAD-VIN!!"] });
  });

  it("throws SubscriptionsApiError on 403", async () => {
    const f = statusFetch(403, grantsContract.forbidden.body);
    await expect(previewGrant(PREVIEW_BODY, f as unknown as typeof fetch)).rejects.toBeInstanceOf(
      SubscriptionsApiError,
    );
  });
});

// ── confirmGrant ──────────────────────────────────────────────────────────────

describe("confirmGrant", () => {
  const CONFIRM_BODY = {
    product_id: "charging-sessions-v1",
    vins: ["MRDN0000001000003"],
    expected_count: 1,
  };

  it("POSTs to /admin/grants", async () => {
    const f = recordingFetch(grantsContract.grant_confirm.body);
    await confirmGrant(CONFIRM_BODY, f as unknown as typeof fetch);
    expect(urlOf(f)).toBe(`${BASE}/admin/grants`);
    expect(methodOf(f)).toBe("POST");
  });

  it("includes confirm: true in the body", async () => {
    const f = recordingFetch(grantsContract.grant_confirm.body);
    await confirmGrant(CONFIRM_BODY, f as unknown as typeof fetch);
    expect(bodyOf(f)).toMatchObject({ confirm: true });
  });

  it("includes expected_count in the body", async () => {
    const f = recordingFetch(grantsContract.grant_confirm.body);
    await confirmGrant(CONFIRM_BODY, f as unknown as typeof fetch);
    expect(bodyOf(f)).toMatchObject({ expected_count: 1 });
  });

  it("sends Bearer <idToken>", async () => {
    const f = recordingFetch(grantsContract.grant_confirm.body);
    await confirmGrant(CONFIRM_BODY, f as unknown as typeof fetch);
    expect(headersOf(f).Authorization).toBe(`Bearer ${ID_TOKEN}`);
  });

  it("returns null when endpoint not configured", async () => {
    window.runtimeConfig = { ...window.runtimeConfig!, subscriptionsApiEndpoint: "" };
    const f = recordingFetch();
    expect(await confirmGrant(CONFIRM_BODY, f as unknown as typeof fetch)).toBeNull();
    expect(f).not.toHaveBeenCalled();
  });

  it("returns {kind: 'ok', written} on 200 (contract: grant_confirm)", async () => {
    const f = recordingFetch(grantsContract.grant_confirm.body);
    const result = await confirmGrant(CONFIRM_BODY, f as unknown as typeof fetch);
    expect(result).toMatchObject({ kind: "ok", planned: 1, written: 1 });
  });

  it("returns {kind: 'count_changed', planned} on 409 count_changed (contract: grant_count_changed)", async () => {
    const f = statusFetch(409, grantsContract.grant_count_changed.body);
    const result = await confirmGrant(CONFIRM_BODY, f as unknown as typeof fetch);
    expect(result).toMatchObject({ kind: "count_changed", planned: 1 });
  });

  // Review g5 cycle 1 A-W3: the client fails closed on a 4xx it doesn't recognise.
  it.each([
    ["409 count_changed without a numeric planned", 409, { error: "count_changed" }],
    ["409 count_changed with planned as a string", 409, { error: "count_changed", planned: "1" }],
    ["409 with another error and a numeric planned", 409, { error: "other", planned: 1 }],
    ["409 grant_conflict without a numeric written", 409, { error: "grant_conflict" }],
    ["400 malformed_vins without a vins array", 400, { error: "malformed_vins", vins: "BAD" }],
    ["409 malformed_vins (wrong status)", 409, { error: "malformed_vins", vins: ["BAD"] }],
    ["400 count_changed (wrong status)", 400, { error: "count_changed", planned: 1 }],
  ])("throws SubscriptionsApiError on %s", async (_name, status, body) => {
    const f = statusFetch(status, body);
    const err = await confirmGrant(CONFIRM_BODY, f as unknown as typeof fetch).catch((e) => e);
    expect(err).toBeInstanceOf(SubscriptionsApiError);
    expect((err as SubscriptionsApiError).status).toBe(status);
  });

  it("throws SubscriptionsApiError on a 2xx whose body isn't JSON", async () => {
    const f = vi.fn(async () => ({
      ok: true, status: 200, statusText: "OK",
      json: async () => { throw new SyntaxError("not json"); },
    } as unknown as Response));
    const err = await confirmGrant(CONFIRM_BODY, f as unknown as typeof fetch).catch((e) => e);
    expect(err).toBeInstanceOf(SubscriptionsApiError);
  });

  it("a body key named kind can't change the result type", async () => {
    const f = recordingFetch({ ...grantsContract.grant_confirm.body, kind: "count_changed" });
    expect(await confirmGrant(CONFIRM_BODY, f as unknown as typeof fetch)).toMatchObject({ kind: "ok" });
  });

  it("returns {kind: 'grant_conflict', written} on 409 grant_conflict", async () => {
    const f = statusFetch(409, { error: "grant_conflict", written: 2 });
    const result = await confirmGrant(CONFIRM_BODY, f as unknown as typeof fetch);
    expect(result).toMatchObject({ kind: "grant_conflict", written: 2 });
  });

  it("throws SubscriptionsApiError on 403", async () => {
    const f = statusFetch(403, grantsContract.forbidden.body);
    await expect(confirmGrant(CONFIRM_BODY, f as unknown as typeof fetch)).rejects.toBeInstanceOf(
      SubscriptionsApiError,
    );
  });
});

// ── previewRevoke ─────────────────────────────────────────────────────────────

describe("previewRevoke", () => {
  const REVOKE_BODY = { product_id: "charging-sessions-v1", vins: ["REVTEST0000000001"] };

  it("POSTs to /admin/grants/revoke", async () => {
    const f = recordingFetch(grantsContract.revoke_preview.body);
    await previewRevoke(REVOKE_BODY, f as unknown as typeof fetch);
    expect(urlOf(f)).toBe(`${BASE}/admin/grants/revoke`);
    expect(methodOf(f)).toBe("POST");
  });

  it("does NOT include confirm in the body", async () => {
    const f = recordingFetch(grantsContract.revoke_preview.body);
    await previewRevoke(REVOKE_BODY, f as unknown as typeof fetch);
    expect(bodyOf(f)).not.toHaveProperty("confirm");
  });

  it("sends Bearer <idToken>", async () => {
    const f = recordingFetch(grantsContract.revoke_preview.body);
    await previewRevoke(REVOKE_BODY, f as unknown as typeof fetch);
    expect(headersOf(f).Authorization).toBe(`Bearer ${ID_TOKEN}`);
  });

  it("returns null when endpoint not configured", async () => {
    window.runtimeConfig = { ...window.runtimeConfig!, subscriptionsApiEndpoint: "" };
    const f = recordingFetch();
    expect(await previewRevoke(REVOKE_BODY, f as unknown as typeof fetch)).toBeNull();
    expect(f).not.toHaveBeenCalled();
  });

  it("returns {kind: 'ok'} on 200 (contract: revoke_preview)", async () => {
    const f = recordingFetch(grantsContract.revoke_preview.body);
    const result = await previewRevoke(REVOKE_BODY, f as unknown as typeof fetch);
    expect(result).toMatchObject({ kind: "ok", planned: 1 });
  });

  it("throws SubscriptionsApiError on 403", async () => {
    const f = statusFetch(403, grantsContract.forbidden.body);
    await expect(previewRevoke(REVOKE_BODY, f as unknown as typeof fetch)).rejects.toBeInstanceOf(
      SubscriptionsApiError,
    );
  });
});

// ── confirmRevoke ─────────────────────────────────────────────────────────────

describe("confirmRevoke", () => {
  const REVOKE_BODY = { product_id: "charging-sessions-v1", vins: ["REVTEST0000000001"], expected_count: 1 };

  it("POSTs to /admin/grants/revoke", async () => {
    const f = recordingFetch(grantsContract.revoke_confirm.body);
    await confirmRevoke(REVOKE_BODY, f as unknown as typeof fetch);
    expect(urlOf(f)).toBe(`${BASE}/admin/grants/revoke`);
    expect(methodOf(f)).toBe("POST");
  });

  it("includes confirm: true in the body", async () => {
    const f = recordingFetch(grantsContract.revoke_confirm.body);
    await confirmRevoke(REVOKE_BODY, f as unknown as typeof fetch);
    expect(bodyOf(f)).toMatchObject({ confirm: true });
  });

  it("includes expected_count in the body", async () => {
    const f = recordingFetch(grantsContract.revoke_confirm.body);
    await confirmRevoke(REVOKE_BODY, f as unknown as typeof fetch);
    expect(bodyOf(f)).toMatchObject({ expected_count: 1 });
  });

  it("sends Bearer <idToken>", async () => {
    const f = recordingFetch(grantsContract.revoke_confirm.body);
    await confirmRevoke(REVOKE_BODY, f as unknown as typeof fetch);
    expect(headersOf(f).Authorization).toBe(`Bearer ${ID_TOKEN}`);
  });

  it("returns null when endpoint not configured", async () => {
    window.runtimeConfig = { ...window.runtimeConfig!, subscriptionsApiEndpoint: "" };
    const f = recordingFetch();
    expect(await confirmRevoke(REVOKE_BODY, f as unknown as typeof fetch)).toBeNull();
    expect(f).not.toHaveBeenCalled();
  });

  it("returns {kind: 'ok', written} on 200 (contract: revoke_confirm)", async () => {
    const f = recordingFetch(grantsContract.revoke_confirm.body);
    const result = await confirmRevoke(REVOKE_BODY, f as unknown as typeof fetch);
    expect(result).toMatchObject({ kind: "ok", planned: 1, written: 1 });
  });

  it("returns {kind: 'count_changed'} on 409 count_changed", async () => {
    const f = statusFetch(409, grantsContract.grant_count_changed.body);
    const result = await confirmRevoke(REVOKE_BODY, f as unknown as typeof fetch);
    expect(result).toMatchObject({ kind: "count_changed", planned: 1 });
  });

  it("throws SubscriptionsApiError on 403", async () => {
    const f = statusFetch(403, grantsContract.forbidden.body);
    await expect(confirmRevoke(REVOKE_BODY, f as unknown as typeof fetch)).rejects.toBeInstanceOf(
      SubscriptionsApiError,
    );
  });
});

// ── fetchProductCoverage ──────────────────────────────────────────────────────

describe("fetchProductCoverage", () => {
  it("calls GET /admin/products/{productId}/coverage (encodes path param)", async () => {
    const f = recordingFetch(dataSharingContract.coverage.body);
    await fetchProductCoverage("charging-sessions-v1", undefined, f as unknown as typeof fetch);
    expect(urlOf(f)).toBe(`${BASE}/admin/products/charging-sessions-v1/coverage`);
    expect(methodOf(f)).toBe("GET");
  });

  it("appends ?days=N when days is provided", async () => {
    const f = recordingFetch(dataSharingContract.coverage.body);
    await fetchProductCoverage("charging-sessions-v1", 14, f as unknown as typeof fetch);
    expect(urlOf(f)).toBe(`${BASE}/admin/products/charging-sessions-v1/coverage?days=14`);
  });

  it("sends Bearer <idToken>", async () => {
    const f = recordingFetch(dataSharingContract.coverage.body);
    await fetchProductCoverage("charging-sessions-v1", undefined, f as unknown as typeof fetch);
    expect(headersOf(f).Authorization).toBe(`Bearer ${ID_TOKEN}`);
  });

  it("returns null when endpoint not configured", async () => {
    window.runtimeConfig = { ...window.runtimeConfig!, subscriptionsApiEndpoint: "" };
    const f = recordingFetch();
    expect(await fetchProductCoverage("charging-sessions-v1", undefined, f as unknown as typeof fetch)).toBeNull();
    expect(f).not.toHaveBeenCalled();
  });

  it("throws SubscriptionsApiError on 403", async () => {
    const f = statusFetch(403, dataSharingContract.forbidden.body);
    await expect(
      fetchProductCoverage("charging-sessions-v1", undefined, f as unknown as typeof fetch),
    ).rejects.toBeInstanceOf(SubscriptionsApiError);
  });

  it("throws SubscriptionsApiError with correct path and status", async () => {
    const f = statusFetch(403, dataSharingContract.forbidden.body);
    const err = await fetchProductCoverage("charging-sessions-v1", undefined, f as unknown as typeof fetch).catch((e) => e);
    expect((err as SubscriptionsApiError).status).toBe(403);
    expect((err as SubscriptionsApiError).path).toBe("/admin/products/charging-sessions-v1/coverage");
  });

  it("encodes a product_id containing slashes", async () => {
    const f = recordingFetch(dataSharingContract.coverage.body);
    await fetchProductCoverage("a/b", undefined, f as unknown as typeof fetch);
    expect(urlOf(f)).toContain("a%2Fb");
  });
});

// ── fetchProductDelivery ──────────────────────────────────────────────────────

describe("fetchProductDelivery", () => {
  it("calls GET /admin/products/{productId}/delivery", async () => {
    const f = recordingFetch(dataSharingContract.delivery.body);
    await fetchProductDelivery("charging-sessions-v1", undefined, f as unknown as typeof fetch);
    expect(urlOf(f)).toBe(`${BASE}/admin/products/charging-sessions-v1/delivery`);
    expect(methodOf(f)).toBe("GET");
  });

  it("appends ?days=N when days is provided", async () => {
    const f = recordingFetch(dataSharingContract.delivery.body);
    await fetchProductDelivery("charging-sessions-v1", 7, f as unknown as typeof fetch);
    expect(urlOf(f)).toBe(`${BASE}/admin/products/charging-sessions-v1/delivery?days=7`);
  });

  it("sends Bearer <idToken>", async () => {
    const f = recordingFetch(dataSharingContract.delivery.body);
    await fetchProductDelivery("charging-sessions-v1", undefined, f as unknown as typeof fetch);
    expect(headersOf(f).Authorization).toBe(`Bearer ${ID_TOKEN}`);
  });

  it("returns null when endpoint not configured", async () => {
    window.runtimeConfig = { ...window.runtimeConfig!, subscriptionsApiEndpoint: "" };
    const f = recordingFetch();
    expect(await fetchProductDelivery("charging-sessions-v1", undefined, f as unknown as typeof fetch)).toBeNull();
    expect(f).not.toHaveBeenCalled();
  });

  it("throws SubscriptionsApiError on non-2xx", async () => {
    const f = statusFetch(403, dataSharingContract.forbidden.body);
    await expect(
      fetchProductDelivery("charging-sessions-v1", undefined, f as unknown as typeof fetch),
    ).rejects.toBeInstanceOf(SubscriptionsApiError);
  });
});

// ── fetchConsentCoverage ──────────────────────────────────────────────────────

describe("fetchConsentCoverage", () => {
  it("calls GET /admin/consent/coverage", async () => {
    const f = recordingFetch(dataSharingContract.consent_coverage.body);
    await fetchConsentCoverage(f as unknown as typeof fetch);
    expect(urlOf(f)).toBe(`${BASE}/admin/consent/coverage`);
    expect(methodOf(f)).toBe("GET");
  });

  it("sends Bearer <idToken>", async () => {
    const f = recordingFetch(dataSharingContract.consent_coverage.body);
    await fetchConsentCoverage(f as unknown as typeof fetch);
    expect(headersOf(f).Authorization).toBe(`Bearer ${ID_TOKEN}`);
  });

  it("returns null when endpoint not configured", async () => {
    window.runtimeConfig = { ...window.runtimeConfig!, subscriptionsApiEndpoint: "" };
    const f = recordingFetch();
    expect(await fetchConsentCoverage(f as unknown as typeof fetch)).toBeNull();
    expect(f).not.toHaveBeenCalled();
  });

  it("throws SubscriptionsApiError on non-2xx", async () => {
    const f = statusFetch(403, dataSharingContract.forbidden.body);
    await expect(fetchConsentCoverage(f as unknown as typeof fetch)).rejects.toBeInstanceOf(
      SubscriptionsApiError,
    );
  });
});

// ── fetchVehicleConsent ───────────────────────────────────────────────────────

describe("fetchVehicleConsent", () => {
  it("calls GET /admin/consent/vehicles/{vin} (encodes VIN)", async () => {
    const f = recordingFetch(dataSharingContract.consent_vehicle_owner.body);
    await fetchVehicleConsent("MRDN0000001000006", f as unknown as typeof fetch);
    expect(urlOf(f)).toBe(`${BASE}/admin/consent/vehicles/MRDN0000001000006`);
    expect(methodOf(f)).toBe("GET");
  });

  it("encodes a VIN that contains a special character", async () => {
    const f = recordingFetch(dataSharingContract.consent_vehicle_owner.body);
    await fetchVehicleConsent("VIN/WITH/SLASHES", f as unknown as typeof fetch);
    expect(urlOf(f)).toContain("VIN%2FWITH%2FSLASHES");
  });

  it("sends Bearer <idToken>", async () => {
    const f = recordingFetch(dataSharingContract.consent_vehicle_owner.body);
    await fetchVehicleConsent("MRDN0000001000006", f as unknown as typeof fetch);
    expect(headersOf(f).Authorization).toBe(`Bearer ${ID_TOKEN}`);
  });

  it("returns null when endpoint not configured", async () => {
    window.runtimeConfig = { ...window.runtimeConfig!, subscriptionsApiEndpoint: "" };
    const f = recordingFetch();
    expect(await fetchVehicleConsent("MRDN0000001000006", f as unknown as typeof fetch)).toBeNull();
    expect(f).not.toHaveBeenCalled();
  });

  it("throws SubscriptionsApiError on non-2xx", async () => {
    const f = statusFetch(403, dataSharingContract.forbidden.body);
    await expect(
      fetchVehicleConsent("MRDN0000001000006", f as unknown as typeof fetch),
    ).rejects.toBeInstanceOf(SubscriptionsApiError);
  });

  it("throws SubscriptionsApiError with correct path", async () => {
    const f = statusFetch(403, dataSharingContract.forbidden.body);
    const err = await fetchVehicleConsent("MRDN0000001000006", f as unknown as typeof fetch).catch((e) => e);
    expect((err as SubscriptionsApiError).path).toBe("/admin/consent/vehicles/MRDN0000001000006");
  });
});

// ── fetchConsentRequests ──────────────────────────────────────────────────────

describe("fetchConsentRequests", () => {
  it("calls GET /admin/consent/requests", async () => {
    const f = recordingFetch(dataSharingContract.consent_requests.body);
    await fetchConsentRequests(f as unknown as typeof fetch);
    expect(urlOf(f)).toBe(`${BASE}/admin/consent/requests`);
    expect(methodOf(f)).toBe("GET");
  });

  it("sends Bearer <idToken>", async () => {
    const f = recordingFetch(dataSharingContract.consent_requests.body);
    await fetchConsentRequests(f as unknown as typeof fetch);
    expect(headersOf(f).Authorization).toBe(`Bearer ${ID_TOKEN}`);
  });

  it("returns null when endpoint not configured", async () => {
    window.runtimeConfig = { ...window.runtimeConfig!, subscriptionsApiEndpoint: "" };
    const f = recordingFetch();
    expect(await fetchConsentRequests(f as unknown as typeof fetch)).toBeNull();
    expect(f).not.toHaveBeenCalled();
  });

  it("throws SubscriptionsApiError on non-2xx", async () => {
    const f = statusFetch(403, dataSharingContract.forbidden.body);
    await expect(fetchConsentRequests(f as unknown as typeof fetch)).rejects.toBeInstanceOf(
      SubscriptionsApiError,
    );
  });
});

// ── No Authorization header when only access token is stored ──────────────────

describe("no Authorization when only access token is stored (all new functions)", () => {
  const noop = () => Promise.resolve() as unknown as Promise<unknown>;
  const cases: ReadonlyArray<{ name: string; invoke: (f: typeof fetch) => Promise<unknown> }> = [
    { name: "listGrants", invoke: (f) => listGrants({ product: "p" }, f) },
    {
      name: "previewGrant",
      invoke: (f) => previewGrant({ product_id: "p", vins: ["V1"] }, f),
    },
    {
      name: "confirmGrant",
      invoke: (f) => confirmGrant({ product_id: "p", vins: ["V1"], expected_count: 1 }, f),
    },
    { name: "previewRevoke", invoke: (f) => previewRevoke({ product_id: "p", vins: ["V1"] }, f) },
    {
      name: "confirmRevoke",
      invoke: (f) => confirmRevoke({ product_id: "p", vins: ["V1"], expected_count: 1 }, f),
    },
    {
      name: "fetchProductCoverage",
      invoke: (f) => fetchProductCoverage("p", undefined, f),
    },
    { name: "fetchProductDelivery", invoke: (f) => fetchProductDelivery("p", undefined, f) },
    { name: "fetchConsentCoverage", invoke: (f) => fetchConsentCoverage(f) },
    { name: "fetchVehicleConsent", invoke: (f) => fetchVehicleConsent("VIN1", f) },
    { name: "fetchConsentRequests", invoke: (f) => fetchConsentRequests(f) },
  ];

  void noop; // suppress lint

  for (const { name, invoke } of cases) {
    it(`${name}: no Authorization header when only access token is stored`, async () => {
      sessionStorage.clear();
      sessionStorage.setItem("authToken", ACCESS_TOKEN); // access token only

      const f = recordingFetch({});
      await invoke(f as unknown as typeof fetch).catch(() => void 0);
      expect(headersOf(f).Authorization).toBeUndefined();
    });
  }
});
