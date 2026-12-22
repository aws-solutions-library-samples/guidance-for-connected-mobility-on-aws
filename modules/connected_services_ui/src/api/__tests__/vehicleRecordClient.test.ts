// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * vehicleRecordClient — contract-driven tests (task 8.2 S1.2).
 *
 * Every function is tested against the bodies in vehicle-record-contract.json
 * so assertions verify the real backend shapes, not hand-copied values.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { STORAGE_KEY_ID_TOKEN } from "../../auth";
import CONTRACT from "../__fixtures__/vehicle-record-contract.json";
import { getVehicleRecord, listVehicles } from "../vehicleRecordClient";

// ── Helpers ───────────────────────────────────────────────────────────────────

const API_BASE = "https://api.example.invalid";
const ID_TOKEN = "id-token-xyz";

function mockFetch(body: unknown, status = 200) {
  const text = JSON.stringify(body);
  return vi.fn(async (): Promise<Response> => ({
    ok: status < 400,
    status,
    text: async () => text,
  }) as unknown as Response);
}

function urlOf(fn: ReturnType<typeof mockFetch>): string {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  return (fn.mock.calls[0] as any)[0] as string;
}

function authHeader(fn: ReturnType<typeof mockFetch>): string | undefined {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const init = (fn.mock.calls[0] as any)[1] as RequestInit | undefined;
  return (init?.headers as Record<string, string> | undefined)?.Authorization;
}

// ── Setup ─────────────────────────────────────────────────────────────────────

beforeEach(() => {
  window.runtimeConfig = {
    cognitoUserPoolId: "<pool>",
    cognitoClientId: "<client>",
    cognitoDomain: "auth.example.invalid",
    connectedServicesApiEndpoint: API_BASE,
    subscriptionsApiEndpoint: "",
    simulationApiEndpoint: "",
    simulationProductRuleName: "",
    dataProcessingApiEndpoint: "",
    callbackOrigin: "",
  };
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, ID_TOKEN);
});

afterEach(() => {
  delete window.runtimeConfig;
  sessionStorage.clear();
  vi.restoreAllMocks();
});

// ── not_configured ────────────────────────────────────────────────────────────

it("getVehicleRecord: returns not_configured when endpoint is empty; makes no fetch", async () => {
  window.runtimeConfig = { ...window.runtimeConfig!, connectedServicesApiEndpoint: "" };
  const fn = vi.fn();
  expect(await getVehicleRecord("VIN123", fn)).toEqual({ kind: "not_configured" });
  expect(fn).not.toHaveBeenCalled();
});

it("listVehicles: returns not_configured when endpoint is empty; makes no fetch", async () => {
  window.runtimeConfig = { ...window.runtimeConfig!, connectedServicesApiEndpoint: "" };
  const fn = vi.fn();
  expect(await listVehicles({}, fn)).toEqual({ kind: "not_configured" });
  expect(fn).not.toHaveBeenCalled();
});

// ── Auth header ───────────────────────────────────────────────────────────────

it("sends the ID token as Bearer in Authorization", async () => {
  const fn = mockFetch(CONTRACT.record_onboard_live.body);
  await getVehicleRecord("MRDTEST0000000001", fn);
  expect(authHeader(fn)).toBe(`Bearer ${ID_TOKEN}`);
});

// Security review 8.2 cycle 1 (SEC1-M5 survived): no cookies on either fetch; the
// Bearer token is the only credential, and only to the configured base.
it("getVehicleRecord and listVehicles send credentials 'omit' to the configured base", async () => {
  for (const call of [
    (f: ReturnType<typeof mockFetch>) => getVehicleRecord("MRDTEST0000000001", f),
    (f: ReturnType<typeof mockFetch>) => listVehicles({ vin: "MRD" }, f),
  ]) {
    const fn = mockFetch(CONTRACT.record_onboard_live.body);
    await call(fn);
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const init = (fn.mock.calls[0] as any)[1] as RequestInit | undefined;
    expect(init?.credentials, "each vehicle-record fetch must set credentials: 'omit'").toBe("omit");
    expect(urlOf(fn).startsWith(`${API_BASE}/`), "the fetch goes only to the configured base").toBe(true);
  }
});

it("omits Authorization when no token in sessionStorage", async () => {
  sessionStorage.clear();
  const fn = mockFetch(CONTRACT.record_onboard_live.body);
  await getVehicleRecord("MRDTEST0000000001", fn);
  expect(authHeader(fn)).toBeUndefined();
});

// ── URL format ────────────────────────────────────────────────────────────────

it("getVehicleRecord encodes the VIN in the URL path", async () => {
  const fn = mockFetch(CONTRACT.record_onboard_live.body);
  await getVehicleRecord("MRDTEST0000000001", fn);
  expect(urlOf(fn)).toBe(`${API_BASE}/api/v1/fleet-intelligence/population/vehicles/MRDTEST0000000001`);
});

it("getVehicleRecord encodes special characters in VIN", async () => {
  const fn = mockFetch({ error: "Invalid vin" }, 400);
  await getVehicleRecord("VIN/WITH?SPECIAL&CHARS", fn);
  expect(urlOf(fn)).toContain("VIN%2FWITH%3FSPECIAL%26CHARS");
});

it("listVehicles appends no query string when no params", async () => {
  const fn = mockFetch(CONTRACT.list_all.body);
  await listVehicles({}, fn);
  const url = urlOf(fn);
  expect(url).toBe(`${API_BASE}/api/v1/fleet-intelligence/population/vehicles`);
});

it("listVehicles encodes vin prefix as query param", async () => {
  const fn = mockFetch(CONTRACT.list_one_match.body);
  await listVehicles({ vin: "MRDTEST0000000001", limit: 2 }, fn);
  const url = urlOf(fn);
  expect(url).toContain("vin=MRDTEST0000000001");
  expect(url).toContain("limit=2");
});

it("listVehicles sends ?connection= to the route", async () => {
  const fn = mockFetch(CONTRACT.list_zero.body);
  await listVehicles({ connection: "silent_24h", limit: 25 }, fn);
  const url = new URL(urlOf(fn));
  expect(url.searchParams.get("connection")).toBe("silent_24h");
  expect(url.searchParams.get("limit")).toBe("25");
});

it("listVehicles: row connection keeps the four known values; unknown or missing → null", async () => {
  const base = CONTRACT.list_all.body.data[0];
  const body = {
    data: [
      { ...base, connection: "connected" },
      { ...base, connection: "offline" },
      { ...base, connection: "silent_24h" },
      { ...base, connection: "never" },
      { ...base, connection: "CONNECTED" },
      { ...base, connection: 3 },
      (({ connection: _c, ...rest }) => rest)(base),
    ],
    total: 7,
    nextPageToken: null,
  };
  const result = await listVehicles({}, mockFetch(body));
  expect(result.kind).toBe("ok");
  if (result.kind !== "ok") return;
  expect(result.body.data.map((r) => r.connection)).toEqual([
    "connected", "offline", "silent_24h", "never", null, null, null,
  ]);
  expect(result.body.data[0].vin).toBe(base.vin);
});

// ── getVehicleRecord — contract cases ─────────────────────────────────────────

describe("getVehicleRecord", () => {
  it("record_onboard_live: body equals contract body", async () => {
    const entry = CONTRACT.record_onboard_live;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("record_onboard_live: batteryCharge value is 0 (not null)", async () => {
    // Real-zero positive control: value=0 must not be treated as absent.
    const entry = CONTRACT.record_onboard_live;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body));
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.values.batteryCharge.value).toBe(0);
  });

  it("record_onboard_live: sourceLine is onboard_live/fleetwise", async () => {
    const entry = CONTRACT.record_onboard_live;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body));
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.sourceLine.kind).toBe("onboard_live");
    expect(result.body.sourceLine.device).toBe("fleetwise");
  });

  it("record_onboard_live: dataCollection covered=true with two campaigns", async () => {
    const entry = CONTRACT.record_onboard_live;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body));
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.dataCollection.covered).toBe(true);
    // bracket notation required by contentBoundary Suite 3
    expect(result.body.dataCollection["campaigns"]).toHaveLength(2);
    expect(result.body.dataCollection["campaigns"]![0].target).toBe("vehicle");
    expect(result.body.dataCollection["campaigns"]![1].target).toBe("all");
  });

  it("record_no_snapshot: body equals contract body", async () => {
    const entry = CONTRACT.record_no_snapshot;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("record_no_snapshot: snapshotStatus=none, snapshot=null, dataCollection campaigns=null", async () => {
    const entry = CONTRACT.record_no_snapshot;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body));
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.snapshotStatus).toBe("none");
    expect(result.body.snapshot).toBeNull();
    expect(result.body.dataCollection["campaigns"]).toBeNull();
    expect(result.body.sourceLine.kind).toBe("none");
  });

  it("record_snapshot_error: body equals contract body", async () => {
    const entry = CONTRACT.record_snapshot_error;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("record_snapshot_error: snapshotStatus=error, sourceLine=unknown", async () => {
    const entry = CONTRACT.record_snapshot_error;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body));
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.snapshotStatus).toBe("error");
    expect(result.body.sourceLine.kind).toBe("unknown");
  });

  it("record_onboard_last: body equals contract body", async () => {
    const entry = CONTRACT.record_onboard_last;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("record_onboard_last: sourceLine=onboard_last/simulator, covered=false", async () => {
    const entry = CONTRACT.record_onboard_last;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body));
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.sourceLine.kind).toBe("onboard_last");
    expect(result.body.sourceLine.device).toBe("simulator");
    expect(result.body.dataCollection.covered).toBe(false);
  });

  it("record_cloud_feed: body equals contract body", async () => {
    const entry = CONTRACT.record_cloud_feed;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("record_cloud_feed: sourceLine=feed, recalls=not_in_cohort, campaigns=[]", async () => {
    const entry = CONTRACT.record_cloud_feed;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body));
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.sourceLine.kind).toBe("feed");
    expect(result.body.sourceLine.lastReceivedAt).toBeTruthy();
    expect(result.body.recalls.status).toBe("not_in_cohort");
    expect(result.body.dataCollection["campaigns"]).toEqual([]);
    expect(result.body.dataCollection.covered).toBeNull();
  });

  it("record_cloud_nothing_yet: body equals contract body", async () => {
    const entry = CONTRACT.record_cloud_nothing_yet;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("record_cloud_nothing_yet: sourceLine=feed with null lastReceivedAt", async () => {
    const entry = CONTRACT.record_cloud_nothing_yet;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body));
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.sourceLine.kind).toBe("feed");
    expect(result.body.sourceLine.lastReceivedAt).toBeNull();
  });

  it("record_404: returns {kind:'not_found'}", async () => {
    const entry = CONTRACT.record_404;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "not_found" });
  });

  it("record_400: returns error with 400 status and server message", async () => {
    const entry = CONTRACT.record_400;
    const result = await getVehicleRecord("INVALID!VIN", mockFetch(entry.body, entry.status));
    expect(result).toEqual({
      kind: "error",
      status: 400,
      message: (entry.body as { error: string }).error,
    });
  });

  it("record_503: returns error with 503 status", async () => {
    const entry = CONTRACT.record_503;
    const result = await getVehicleRecord("MRDTEST0000000001", mockFetch(entry.body, entry.status));
    expect(result).toMatchObject({ kind: "error", status: 503 });
  });
});

// ── listVehicles — contract cases ─────────────────────────────────────────────

describe("listVehicles", () => {
  it("list_all: body equals contract body", async () => {
    const entry = CONTRACT.list_all;
    const result = await listVehicles({}, mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("list_all: 5 rows, mixed fleetType and connectionType, nextPageToken=null", async () => {
    const entry = CONTRACT.list_all;
    const result = await listVehicles({}, mockFetch(entry.body));
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.data).toHaveLength(5);
    expect(result.body.total).toBe(5);
    expect(result.body.nextPageToken).toBeNull();
    // Row keys exactly match the contract
    const row = result.body.data[0];
    expect(Object.keys(row).sort()).toEqual(
      ["vin", "make", "model", "modelYear", "fleetType", "connectionType", "connection"].sort(),
    );
  });

  it("list_first_page: body equals contract body", async () => {
    const entry = CONTRACT.list_first_page;
    const result = await listVehicles({ limit: 2 }, mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("list_first_page: 2 rows, nextPageToken is non-null string", async () => {
    const entry = CONTRACT.list_first_page;
    const result = await listVehicles({ limit: 2 }, mockFetch(entry.body));
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.data).toHaveLength(2);
    expect(result.body.total).toBe(5);
    expect(typeof result.body.nextPageToken).toBe("string");
    expect(result.body.nextPageToken).not.toBeNull();
  });

  it("list_one_match: body equals contract body", async () => {
    const entry = CONTRACT.list_one_match;
    const result = await listVehicles(
      { vin: "MRDTEST0000000001", limit: 2 },
      mockFetch(entry.body, entry.status),
    );
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("list_one_match: total=1, nextPageToken=null", async () => {
    const entry = CONTRACT.list_one_match;
    const result = await listVehicles({ vin: "MRDTEST0000000001", limit: 2 }, mockFetch(entry.body));
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.total).toBe(1);
    expect(result.body.nextPageToken).toBeNull();
  });

  it("list_two_matches: body equals contract body", async () => {
    const entry = CONTRACT.list_two_matches;
    const result = await listVehicles(
      { vin: "ZZZTEST", limit: 2 },
      mockFetch(entry.body, entry.status),
    );
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("list_two_matches: total=2, nextPageToken=null", async () => {
    const entry = CONTRACT.list_two_matches;
    const result = await listVehicles({ vin: "ZZZTEST", limit: 2 }, mockFetch(entry.body));
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.total).toBe(2);
    expect(result.body.nextPageToken).toBeNull();
  });

  it("list_zero: body equals contract body", async () => {
    const entry = CONTRACT.list_zero;
    const result = await listVehicles(
      { vin: "AAATTT", limit: 2 },
      mockFetch(entry.body, entry.status),
    );
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("list_zero: data=[], total=0", async () => {
    const entry = CONTRACT.list_zero;
    const result = await listVehicles({ vin: "AAATTT", limit: 2 }, mockFetch(entry.body));
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.data).toHaveLength(0);
    expect(result.body.total).toBe(0);
  });

  it("list_400: returns error with 400 status and server message", async () => {
    const entry = CONTRACT.list_400;
    const result = await listVehicles({ vin: "!bad" }, mockFetch(entry.body, entry.status));
    expect(result).toEqual({
      kind: "error",
      status: 400,
      message: (entry.body as { error: string }).error,
    });
  });

  it("list_503: returns error with 503 status", async () => {
    const entry = CONTRACT.list_503;
    const result = await listVehicles({}, mockFetch(entry.body, entry.status));
    expect(result).toMatchObject({ kind: "error", status: 503 });
  });
});

// ── Network / body edge cases ─────────────────────────────────────────────────

describe("network and body edge cases", () => {
  it("fetch rejection returns {kind:'error', status:0} for getVehicleRecord", async () => {
    const fn = vi.fn().mockRejectedValueOnce(new TypeError("Failed to fetch"));
    const result = await getVehicleRecord("VIN", fn);
    expect(result).toMatchObject({ kind: "error", status: 0 });
  });

  it("fetch rejection returns {kind:'error', status:0} for listVehicles", async () => {
    const fn = vi.fn().mockRejectedValueOnce(new TypeError("Failed to fetch"));
    const result = await listVehicles({}, fn);
    expect(result).toMatchObject({ kind: "error", status: 0 });
  });

  it("text() rejection is treated as network error", async () => {
    const fn = vi.fn().mockResolvedValueOnce({
      ok: true, status: 200,
      text: () => Promise.reject(new TypeError("body closed")),
    } as unknown as Response);
    const result = await getVehicleRecord("VIN", fn).catch(() => ({ kind: "ok" }) as never);
    expect(result).toMatchObject({ kind: "error", status: 0 });
  });

  it("2xx null body returns {kind:'error', message:'Unexpected response'}", async () => {
    const fn = vi.fn().mockResolvedValueOnce(new Response("null", { status: 200 }));
    const result = await getVehicleRecord("VIN", fn);
    expect(result).toMatchObject({ kind: "error", message: "Unexpected response" });
  });

  it("HTML 502 body returns error without throwing", async () => {
    const fn = vi.fn().mockResolvedValueOnce(
      new Response("<html>Bad Gateway</html>", { status: 502 }),
    );
    const result = await getVehicleRecord("VIN", fn);
    expect(result).toEqual({ kind: "error", status: 502, message: "HTTP 502" });
  });
});
