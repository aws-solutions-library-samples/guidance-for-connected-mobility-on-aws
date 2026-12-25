// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * commandCenterClient tests (spec 2026-12-11-command-center § D1, § D6).
 *
 * Route responses are built inline by `routeBody()`. The one exception is the
 * cross-contract test at the bottom, which reads `__fixtures__/command-center-contract.json`
 * (a real `api.handler` response written by a backend test) so the client and the
 * backend contract cannot drift. The screen never imports that file (importGraph.test.ts).
 */

import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { STORAGE_KEY_ID_TOKEN } from "../../auth";
import { fetchCommandCenter } from "../commandCenterClient";

const API_BASE = "https://api.example.invalid";
const ID_TOKEN = "id-token-cc";

const IDS = [
  "safety", "ota", "connectivity", "data_collection", "quality",
  "recall", "warranty", "service", "build", "order",
];

function tile(id: string, overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id,
    label: id,
    state: "ok",
    stale: false,
    headline: { value: 3, unit: "cars", text: "3 cars" },
    supporting: [],
    computed_at: "2026-12-12T01:00:00Z",
    snapshot_at: "2026-12-12T01:00:05Z",
    expected_refresh_s: 300,
    source: { kind: "ddb", ref: "cms-staging-storage-vehicles", owner: "CMS" },
    rule: { id: `${id}.v1`, attention: "", action: "", hover: "" },
    link: { path: "", app: "none" },
    integration_point: null,
    managed_in: null,
    ...overrides,
  };
}

function routeBody(tiles = IDS.map((id) => tile(id))): Record<string, unknown> {
  return { generation_id: "g-1", snapshot_at: "2026-12-12T01:00:05Z", tiles };
}

function mockFetch(body: unknown, status = 200) {
  const text = typeof body === "string" ? body : JSON.stringify(body);
  return vi.fn(async (): Promise<Response> => ({
    ok: status >= 200 && status < 300,
    status,
    text: async () => text,
  }) as unknown as Response);
}

beforeEach(() => {
  window.runtimeConfig = {
    cognitoUserPoolId: "<pool>",
    cognitoClientId: "<client>",
    cognitoDomain: "auth.example.invalid",
    connectedServicesApiEndpoint: `${API_BASE}/`,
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

describe("fetchCommandCenter", () => {
  it("GETs /api/v1/command-center once with the bearer token", async () => {
    const f = mockFetch(routeBody());
    await fetchCommandCenter(f as unknown as typeof fetch);
    expect(f).toHaveBeenCalledTimes(1);
    const [url, init] = f.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe(`${API_BASE}/api/v1/command-center`);
    expect((init.headers as Record<string, string>).Authorization).toBe(`Bearer ${ID_TOKEN}`);
  });

  it("returns ok with the parsed body for a well-formed response", async () => {
    const r = await fetchCommandCenter(mockFetch(routeBody()) as unknown as typeof fetch);
    expect(r.ok).toBe(true);
    if (r.ok) {
      expect(r.data.tiles).toHaveLength(10);
      expect(r.data.generation_id).toBe("g-1");
    }
  });

  it("returns ok:false with status 403 for a caller without a Command Center role", async () => {
    const r = await fetchCommandCenter(
      mockFetch({ error: "Not authorized for the Command Center" }, 403) as unknown as typeof fetch,
    );
    expect(r).toMatchObject({ ok: false, status: 403 });
  });

  it("returns ok:false for a 500", async () => {
    const r = await fetchCommandCenter(mockFetch({ error: "x" }, 500) as unknown as typeof fetch);
    expect(r).toMatchObject({ ok: false, status: 500 });
  });

  it("returns ok:false for a network failure", async () => {
    const f = vi.fn(async () => { throw new TypeError("offline"); });
    const r = await fetchCommandCenter(f as unknown as typeof fetch);
    expect(r).toMatchObject({ ok: false, status: 0 });
  });

  it("returns ok:false without fetching when the endpoint is not configured", async () => {
    window.runtimeConfig = { ...window.runtimeConfig!, connectedServicesApiEndpoint: "" };
    const f = mockFetch(routeBody());
    const r = await fetchCommandCenter(f as unknown as typeof fetch);
    expect(r.ok).toBe(false);
    expect(f).not.toHaveBeenCalled();
  });

  it.each([
    ["non-JSON body", "<html>"],
    ["nine tiles", routeBody(IDS.slice(0, 9).map((id) => tile(id)))],
    ["unknown state", routeBody(IDS.map((id) => tile(id, id === "ota" ? { state: "green" } : {})))],
    ["unknown tile id", routeBody(IDS.map((id) => tile(id === "order" ? "stock" : id)))],
    ["duplicate tile id", routeBody(IDS.map((id) => tile(id === "order" ? "build" : id)))],
    ["tiles not an array", { generation_id: "g", snapshot_at: null, tiles: {} }],
    ["headline value a string", routeBody(IDS.map((id) => tile(id, { headline: { value: "3", unit: "", text: "" } })))],
    ["supporting not an array", routeBody(IDS.map((id) => tile(id, { supporting: null })))],
    ["supporting value an object", routeBody(IDS.map((id) => tile(id, { supporting: [{ label: "x", value: {}, unit: "" }] })))],
  ])("returns ok:false for a malformed body (%s)", async (_name, body) => {
    const r = await fetchCommandCenter(mockFetch(body) as unknown as typeof fetch);
    expect(r.ok).toBe(false);
  });

  it("accepts a string supporting value (Quality's Top code family)", async () => {
    const quality = tile("quality", {
      state: "attention",
      supporting: [
        { label: "Signals above threshold", value: 2, unit: "" },
        { label: "Top code family", value: "P04", unit: "" },
        { label: "Cars affected", value: null, unit: "cars" },
      ],
    });
    const body = routeBody(IDS.map((id) => (id === "quality" ? quality : tile(id))));
    const r = await fetchCommandCenter(mockFetch(body) as unknown as typeof fetch);
    expect(r.ok).toBe(true);
    if (r.ok) {
      const q = r.data.tiles.find((t) => t.id === "quality")!;
      expect(q.supporting[1].value).toBe("P04");
    }
  });
});

// ── Cross-contract: a real backend response ───────────────────────────────────

const CONTRACT_FILE = path.resolve(import.meta.dirname, "..", "__fixtures__", "command-center-contract.json");
const HAS_CONTRACT = existsSync(CONTRACT_FILE);
if (!HAS_CONTRACT) {
  console.warn(
    `SKIP command-center cross-contract test: ${CONTRACT_FILE} is absent. ` +
      "It is written by the backend contract test in services/command_center/tests.",
  );
}

describe.skipIf(!HAS_CONTRACT)("fetchCommandCenter against the backend contract file", () => {
  it("parses a real api.handler response: ok with ten tiles", async () => {
    const raw = JSON.parse(readFileSync(CONTRACT_FILE, "utf8")) as Record<string, unknown>;
    // The file holds either the API Gateway proxy result ({statusCode, body}) or the body itself.
    const body = typeof raw.body === "string" ? raw.body : JSON.stringify(raw);
    const r = await fetchCommandCenter(mockFetch(body) as unknown as typeof fetch);
    expect(r.ok).toBe(true);
    if (r.ok) expect(r.data.tiles).toHaveLength(10);
  });
});
