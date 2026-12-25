// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Pins the source registry (spec 2026-10-01-fi-overview-dashboard § Decision 3,
// § Phase 2):
// - Cost and Lifecycle read the Fleet Intelligence API in every deployed build.
// - The other five tiles return "unavailable" ("Not connected").
// - Sample data comes back only from a dev server started with
//   VITE_FI_OVERVIEW_SAMPLE_DATA=true, for every tile, and then no API call is made.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));

import { authFetch } from "../../../../utils/authFetch";
import { NOT_CONNECTED_REASON, OVERVIEW_SOURCES } from "../overviewSources";
import { TILE_ORDER, type TileId } from "../overviewTypes";
import { CPM_AT, GAPS_AT, healthyFi, LIFECYCLE_AT, OUTLIERS_AT, QUEUE_AT, RECALLS_AT, UTILIZATION_AT, WARRANTY_AT, serveFi } from "./fiApiFixtures";

const FLAG = "VITE_FI_OVERVIEW_SAMPLE_DATA";
/** Tiles that call the real API in every deployed build. */
const WIRED: TileId[] = ["cost", "lifecycle", "actionQueue", "activity", "recalls", "warranty", "utilization"];
const UNWIRED = TILE_ORDER.filter((id) => !WIRED.includes(id));
const mockFetch = vi.mocked(authFetch);
const ctx = () => ({ fleetId: "demo-fleet", signal: new AbortController().signal });

async function resultsForAllTiles() {
  return Object.fromEntries(await Promise.all(TILE_ORDER.map(async (id) => [id, await OVERVIEW_SOURCES[id](ctx())] as const)));
}

beforeEach(() => {
  mockFetch.mockReset();
  serveFi(mockFetch as never, healthyFi());
});

afterEach(() => {
  vi.unstubAllEnvs();
});

/** The deployed-build expectation: wired tiles carry the API's data and time, the rest are not connected. */
function expectDeployedResults(r: Record<string, unknown>) {
  for (const id of UNWIRED) expect(r[id], id).toEqual({ state: "unavailable", reason: NOT_CONNECTED_REASON });
  expect(r.cost).toMatchObject({ state: "data", as_of: OUTLIERS_AT }); // the older of /cpm's and /cpm/outliers' times
  expect(CPM_AT > OUTLIERS_AT).toBe(true);
  expect(r.lifecycle).toEqual({ state: "data", as_of: LIFECYCLE_AT, data: { sell_now: 3, sell_soon: 1, total_vehicles: 20 } });
  expect(r.actionQueue).toMatchObject({ state: "data", as_of: QUEUE_AT });
  expect(r.activity).toMatchObject({ state: "data", as_of: QUEUE_AT });
  expect(r.recalls).toMatchObject({ state: "data", as_of: RECALLS_AT });
  expect(r.warranty).toMatchObject({ state: "data", as_of: WARRANTY_AT });
  // utilization: as_of is the older of /utilization's and /gaps's computedAt
  expect(r.utilization).toMatchObject({ state: "data" });
  const util = r.utilization as { state: string; as_of: string; data: { target_pct: number; utilization_pct: number } };
  expect(util.data.target_pct).toBe(85);
  expect([UTILIZATION_AT, GAPS_AT]).toContain(util.as_of);
  const paths = mockFetch.mock.calls.map((c) => new URL(String(c[0])).pathname).sort();
  // /actions is called six times: readCost, actionQueue, activity, readRecalls, readWarranty, readUtilization.
  // /cost-actions once: readCost (recorded_actions).
  // /recalls once: readRecalls. /warranty/summary once: readWarranty.
  // /utilization twice (days=7 and days=1): readUtilization. /gaps once: readUtilization.
  expect(paths).toEqual([
    "/api/v1/fleet-intelligence/actions",
    "/api/v1/fleet-intelligence/actions",
    "/api/v1/fleet-intelligence/actions",
    "/api/v1/fleet-intelligence/actions",
    "/api/v1/fleet-intelligence/actions",
    "/api/v1/fleet-intelligence/actions",
    "/api/v1/fleet-intelligence/cost-actions",
    "/api/v1/fleet-intelligence/cpm",
    "/api/v1/fleet-intelligence/cpm/outliers",
    "/api/v1/fleet-intelligence/gaps",
    "/api/v1/fleet-intelligence/lifecycle",
    "/api/v1/fleet-intelligence/recalls",
    "/api/v1/fleet-intelligence/utilization",
    "/api/v1/fleet-intelligence/utilization",
    "/api/v1/fleet-intelligence/warranty/summary",
  ]);
}

describe("overview source registry", () => {
  it("has exactly one source per tile, so no tile can bypass the registry", () => {
    expect(Object.keys(OVERVIEW_SOURCES).sort()).toEqual([...TILE_ORDER].sort());
    expect(TILE_ORDER).toHaveLength(7);
  });

  it.each([
    ["unset", undefined],
    ["empty", ""],
    ["false", "false"],
    ["1", "1"],
    ["TRUE", "TRUE"],
  ])("flag %s: Cost, Lifecycle, ActionQueue and Activity read the API; the other three are not connected", async (_label, value) => {
    vi.stubEnv("DEV", true);
    vi.stubEnv(FLAG, value);
    expectDeployedResults(await resultsForAllTiles());
  });

  it("production build with the flag on: still the API for the four wired tiles, nothing for the rest", async () => {
    vi.stubEnv("DEV", false);
    vi.stubEnv("PROD", true);
    vi.stubEnv(FLAG, "true");
    expectDeployedResults(await resultsForAllTiles());
  });

  it("a failing API makes only the wired tiles unavailable, never sample data", async () => {
    vi.stubEnv("DEV", false);
    vi.stubEnv(FLAG, "true");
    mockFetch.mockReset();
    mockFetch.mockRejectedValue(new TypeError("Failed to fetch"));
    const r = await resultsForAllTiles();
    for (const id of WIRED) expect((r[id] as { state: string }).state, id).toBe("unavailable");
    for (const id of UNWIRED) expect(r[id], id).toEqual({ state: "unavailable", reason: NOT_CONNECTED_REASON });
  });

  it("dev server with the flag on: every tile returns sample data with a timestamp, and no API call is made", async () => {
    vi.stubEnv("DEV", true);
    vi.stubEnv(FLAG, "true");
    const r = await resultsForAllTiles();
    for (const id of TILE_ORDER) {
      const t = r[id] as { state: string; as_of?: string };
      expect(t.state, id).toBe("data");
      expect(Number.isNaN(Date.parse(t.as_of!)), id).toBe(false);
    }
    expect(mockFetch).not.toHaveBeenCalled();
  });
});
