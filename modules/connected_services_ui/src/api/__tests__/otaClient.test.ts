// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * otaClient: base URL, ID-token header, path encoding, refusal codes (SDV OTA v1a T7.2-T7.5).
 * Also the OTA session helpers in auth.ts (T7.1).
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  approveStart,
  createCampaign,
  describeOtaError,
  getOtaApiBase,
  getSoftwareHistory,
  haltCampaign,
  listCampaigns,
  listCatalog,
  OtaApiError,
} from "../otaClient";
import {
  canApproveOtaRequest,
  isOtaAdmin,
  selfApprovalLabel,
  canManageReleases,
  canOperateCampaigns,
  canReadOta,
  isAuthorized,
  isOtaOnly,
  otaAdminGroup,
  STORAGE_KEY_ACCESS_TOKEN,
  STORAGE_KEY_ID_TOKEN,
} from "../../auth";

const BASE = "https://ota.example.invalid/staging/api/v1/ota";

function setConfig(otaApiEndpoint: string | undefined) {
  window.runtimeConfig = {
    cognitoUserPoolId: "us-west-2_EXAMPLE",
    cognitoClientId: "client",
    cognitoDomain: "auth.example.invalid",
    connectedServicesApiEndpoint: "https://api.example.invalid",
    subscriptionsApiEndpoint: "",
    simulationApiEndpoint: "",
    dataProcessingApiEndpoint: "",
    simulationProductRuleName: "",
    callbackOrigin: "https://portal.example.invalid",
    ...(otaApiEndpoint === undefined ? {} : { otaApiEndpoint }),
  };
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

beforeEach(() => {
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, "id-token-value");
  sessionStorage.setItem(STORAGE_KEY_ACCESS_TOKEN, "access-token-value");
});

afterEach(() => {
  sessionStorage.clear();
  delete window.runtimeConfig;
});

describe("getOtaApiBase", () => {
  it("is null when the endpoint is absent or blank, and drops a trailing slash", () => {
    setConfig(undefined);
    expect(getOtaApiBase()).toBeNull();
    setConfig("  ");
    expect(getOtaApiBase()).toBeNull();
    setConfig(`${BASE}/`);
    expect(getOtaApiBase()).toBe(BASE);
  });

  it("makes no request when not configured", async () => {
    setConfig("");
    const fetchImpl = vi.fn();
    expect(await listCatalog(fetchImpl as unknown as typeof fetch)).toBeNull();
    expect(fetchImpl).not.toHaveBeenCalled();
  });
});

describe("requests", () => {
  it("sends the ID token, never the access token", async () => {
    setConfig(BASE);
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse(200, { items: [], truncated: false }));
    await listCatalog(fetchImpl as unknown as typeof fetch);
    const [url, init] = fetchImpl.mock.calls[0];
    expect(url).toBe(`${BASE}/catalog/packages`);
    expect((init as RequestInit).headers).toMatchObject({ Authorization: "Bearer id-token-value" });
    expect(JSON.stringify((init as RequestInit).headers)).not.toContain("access-token-value");
    expect((init as RequestInit).credentials).toBe("omit");
  });

  it("encodes path segments and the software campaign filter", async () => {
    setConfig(BASE);
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse(200, { vin: "x", items: [] }));
    await getSoftwareHistory("VIN/../x?y", fetchImpl as unknown as typeof fetch);
    expect(fetchImpl.mock.calls[0][0]).toBe(`${BASE}/vehicles/VIN%2F..%2Fx%3Fy/software-history`);
    await listCampaigns("swc 7&x=1", fetchImpl as unknown as typeof fetch);
    expect(fetchImpl.mock.calls[1][0]).toBe(`${BASE}/campaigns?softwareCampaignId=swc%207%26x%3D1`);
  });

  it("posts JSON bodies for actions", async () => {
    setConfig(BASE);
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse(200, {}));
    await haltCampaign("camp-1", 2, "operator stop", fetchImpl as unknown as typeof fetch);
    const [url, init] = fetchImpl.mock.calls[0];
    expect(url).toBe(`${BASE}/campaigns/camp-1/halt`);
    expect((init as RequestInit).method).toBe("POST");
    expect(JSON.parse((init as RequestInit).body as string)).toEqual({ wave: 2, reason: "operator stop" });
    expect((init as RequestInit).headers).toMatchObject({ "Content-Type": "application/json" });
  });

  it("throws OtaApiError with the API's code on a refusal", async () => {
    setConfig(BASE);
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse(409, { error: "SAME_SUB", message: "approver is requester" }));
    const err = (await approveStart("camp-1", fetchImpl as unknown as typeof fetch).catch((e) => e)) as OtaApiError;
    expect(err).toBeInstanceOf(OtaApiError);
    expect(err.status).toBe(409);
    expect(err.code).toBe("SAME_SUB");
    expect(describeOtaError(err)).toMatch(/two-person rule/);
  });

  it("an API Gateway 401 reads as an expired session", async () => {
    setConfig(BASE);
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse(401, { message: "Unauthorized" }));
    const err = (await listCatalog(fetchImpl as unknown as typeof fetch).catch((e) => e)) as OtaApiError;
    expect(err.code).toBe("HTTP_401");
    expect(describeOtaError(err)).toBe("Your session has expired. Sign in again.");
  });

  it("falls back to HTTP_<status> when the body is not JSON", async () => {
    setConfig(BASE);
    const fetchImpl = vi.fn().mockResolvedValue(new Response("<html>", { status: 502, statusText: "Bad Gateway" }));
    const err = (await createCampaign({} as never, fetchImpl as unknown as typeof fetch).catch((e) => e)) as OtaApiError;
    expect(err.code).toBe("HTTP_502");
  });
});

describe("OTA session helpers", () => {
  const rm = { alias: "a", groups: ["sw-release-manager"], sub: "sub-a" };
  const op = { alias: "b", groups: ["ota-campaign-operator"], sub: "sub-b" };
  const cs = { alias: "c", groups: ["connected-services"], sub: "sub-c" };

  it("admits either OTA group to the portal", () => {
    expect(isAuthorized(rm)).toBe(true);
    expect(isAuthorized(op)).toBe(true);
    expect(isAuthorized({ alias: "x", groups: ["fleet-viewer"] })).toBe(false);
  });

  it("gates reads and actions by group", () => {
    expect(canReadOta(rm) && canReadOta(op)).toBe(true);
    expect(canReadOta(cs)).toBe(false);
    expect(canManageReleases(rm)).toBe(true);
    expect(canManageReleases(op)).toBe(false);
    expect(canOperateCampaigns(op)).toBe(true);
    expect(canOperateCampaigns(rm)).toBe(false);
    expect(canReadOta(null) || canManageReleases(null) || canOperateCampaigns(null)).toBe(false);
  });

  it("offers approval only to another person in an OTA group", () => {
    expect(canApproveOtaRequest(rm, { sub: "sub-b" })).toBe(true);
    expect(canApproveOtaRequest(op, { sub: "sub-b" })).toBe(false);
    expect(canApproveOtaRequest(cs, { sub: "sub-b" })).toBe(false);
    expect(canApproveOtaRequest({ alias: "n", groups: ["sw-release-manager"] }, { sub: "sub-b" })).toBe(false);
    expect(canApproveOtaRequest(rm, null)).toBe(false);
    expect(canApproveOtaRequest(rm, {})).toBe(false);
  });

  it("D34: a platform admin reads, does both personas' actions and may approve their own request", () => {
    const admin = { alias: "p", groups: ["platform-admin"], sub: "sub-p" };
    expect(isOtaAdmin(admin) && canReadOta(admin)).toBe(true);
    expect(canManageReleases(admin) && canOperateCampaigns(admin)).toBe(true);
    expect(canApproveOtaRequest(admin, { sub: "sub-p" })).toBe(true);
    expect(canApproveOtaRequest(admin, { sub: "sub-b" })).toBe(true);
    expect(canApproveOtaRequest({ alias: "n", groups: ["platform-admin"] }, { sub: "sub-p" })).toBe(false);
    expect(isOtaAdmin(rm) || isOtaAdmin(null)).toBe(false);
    expect(selfApprovalLabel({ selfApproved: true })).toBe("Approved by the requester (platform admin)");
    expect(selfApprovalLabel({ selfApproved: false }) ?? selfApprovalLabel(null)).toBeNull();
  });

  it("security g7a c1 W1: the OTA admin group comes from runtime config; platform-admin alone then gets nothing", () => {
    window.runtimeConfig = { ...window.runtimeConfig!, otaAdminGroup: "ota-admin" };
    expect(otaAdminGroup()).toBe("ota-admin");
    const employee = { alias: "e", groups: ["platform-admin"], sub: "sub-e" };
    expect(isOtaAdmin(employee) || canReadOta(employee) || canManageReleases(employee)).toBe(false);
    expect(canOperateCampaigns(employee) || canApproveOtaRequest(employee, { sub: "sub-e" })).toBe(false);
    expect(isAuthorized(employee)).toBe(true);   // still admitted to the portal's other screens
    const admin = { alias: "a", groups: ["ota-admin"], sub: "sub-a" };
    expect(isOtaAdmin(admin) && canManageReleases(admin) && canOperateCampaigns(admin)).toBe(true);
    expect(canApproveOtaRequest(admin, { sub: "sub-a" })).toBe(true);
    expect(isAuthorized(admin) && isOtaOnly(admin)).toBe(true);   // ota-admin alone: the Software screens only
  });

  it("the OTA admin group defaults to platform-admin when runtime config doesn't name one", () => {
    window.runtimeConfig = { ...window.runtimeConfig!, otaAdminGroup: undefined };
    expect(otaAdminGroup()).toBe("platform-admin");
    window.runtimeConfig = { ...window.runtimeConfig!, otaAdminGroup: "" };
    expect(otaAdminGroup()).toBe("platform-admin");
    delete window.runtimeConfig;
    expect(otaAdminGroup()).toBe("platform-admin");
  });
});
