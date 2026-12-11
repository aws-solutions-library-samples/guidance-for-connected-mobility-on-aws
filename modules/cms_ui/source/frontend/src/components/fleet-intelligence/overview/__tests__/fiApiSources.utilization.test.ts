// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for readUtilization in fiApiSources.ts (spec 2026-10-06-fi-rebalancing-stage-e D14;
// "All my fleets" and depot fleets: issues/2026-10-21-fi-util-tile-all-fleets/).
// Named mutations:
//   CATCHES-unavailable-as-0-mutant: depot/stale unavailable → tile unavailable, not 0%.
//   CATCHES-wrong-target-mutant: target_pct is exactly 85.
//   CATCHES-all-fleets-request-mutant: on "All my fleets", only rental fleets are asked about.
//   CATCHES-depot-request-mutant: a fleet the list says is a depot fleet is never requested.

import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com/" }));

import { authFetch } from "../../../../utils/authFetch";
import type { FleetListEntry } from "../../../fleet-filter/FleetFilter";
import {
  FLEET_LIST_UNAVAILABLE_REASON,
  UNEXPECTED_SHAPE_REASON,
  UTILIZATION_APPLIES_TO,
  UTILIZATION_TARGET_PCT,
  readUtilization,
} from "../fiApiSources";
import { isByFleet, type FleetUtilizationData, type UtilizationByFleetData, type UtilizationData } from "../overviewTypes";
import { SOURCE_FAILED_REASON, type TileResult } from "../tileContract";
import {
  GAPS_AT,
  UTILIZATION_AT,
  gapsBody,
  json,
  queueBody,
  utilizationBody1,
  utilizationBody7,
} from "./fiApiFixtures";

const mockFetch = vi.mocked(authFetch);

const RENTAL: FleetListEntry = { id: "demo-rental-carshare", name: "Rental / car share", fleetType: "rental" };
/** Depot-typed fleets (G9-D5): now included in the utilization fleet set. */
const DEPOT_UTIL_FLEETS: FleetListEntry[] = [
  { id: "demo-lastmile-delivery", name: "Last-mile delivery", fleetType: "delivery" },
  { id: "demo-field-service", name: "Field service", fleetType: "field" },
  { id: "demo-city-public", name: "City / public sector", fleetType: "public" },
];
/** Fleets of neither utilization kind: get UTILIZATION_APPLIES_TO, never requested. */
const NEITHER_FLEETS: FleetListEntry[] = [
  { id: "FLEET-DEMO-PUBLIC", name: "Public Demo Fleet", fleetType: "demo" },
  { id: "flt-cs-demo-001", name: "CS Demo Fleet", fleetType: "cs-demo" },
  { id: "FLEET-1780002982", name: "Test Fleet" },
];
const FLEETS: FleetListEntry[] = [DEPOT_UTIL_FLEETS[0], RENTAL, ...DEPOT_UTIL_FLEETS.slice(1), ...NEITHER_FLEETS];

const ctx = (fleetId?: string, fleets: readonly FleetListEntry[] | null = FLEETS) => ({
  fleetId,
  signal: new AbortController().signal,
  // null stands for "no list": an explicit undefined would take the default.
  fleets: fleets ?? undefined,
});

/** The URLs readUtilization asked for. */
const fetched = () => mockFetch.mock.calls.map((c) => new URL(String(c[0])));

/** The one-fleet figures of a data result; fails the test on anything else. */
function one(r: TileResult<UtilizationData>): FleetUtilizationData {
  if (r.state !== "data") throw new Error(`expected data, got ${JSON.stringify(r)}`);
  if (isByFleet(r.data)) throw new Error("expected one fleet's figures, got a list by fleet");
  return r.data;
}

/** The by-fleet list of a data result; fails the test on anything else. */
function byFleet(r: TileResult<UtilizationData>): UtilizationByFleetData {
  if (r.state !== "data") throw new Error(`expected data, got ${JSON.stringify(r)}`);
  if (!isByFleet(r.data)) throw new Error("expected a list by fleet");
  return r.data;
}

/**
 * Set up responses for the four parallel authFetch calls that readUtilization makes for one
 * fleet (in Promise.allSettled order): /utilization days=7, /utilization days=1, /gaps, /actions.
 */
function serve(responses: {
  util7?: Promise<Response>;
  util1?: Promise<Response>;
  gaps?: Promise<Response>;
  actions?: Promise<Response>;
}) {
  const networkError = () => Promise.reject(new Error("no handler"));
  mockFetch
    .mockImplementationOnce(() => responses.util7 ?? networkError())
    .mockImplementationOnce(() => responses.util1 ?? networkError())
    .mockImplementationOnce(() => responses.gaps ?? networkError())
    .mockImplementationOnce(() => responses.actions ?? networkError());
}

const DEPOT_BODY = { unavailable: true, depot_message: "Unavailable until trip history arrives", data: null, rows: null, summary: null };
/** A utilization body for a depot fleet: basis:"trips", real utilization figure. */
const DEPOT_UTIL_BODY_7 = (at = UTILIZATION_AT) => ({
  fleetId: "demo-lastmile-delivery",
  basis: "trips",
  dimension: "location",
  days: 7,
  dataAsOf: "2026-10-06",
  computedAt: at,
  cacheAgeHours: 2.1,
  summary: {
    utilizationPct: 62.4,
    onRentHours: 420,
    availableHours: 672,
    vehiclesOnRentLastDay: 14,
    vehiclesIdleLastDay: 0,
    lastDay: "2026-10-06",
  },
  rows: [],
});

// Braces matter: a beforeEach that returns the mock makes vitest call it as a cleanup hook.
beforeEach(() => {
  mockFetch.mockReset();
});

// ── Happy path ─────────────────────────────────────────────────────────────────

describe("readUtilization — happy path", () => {
  it("returns data with all D14 fields from /utilization days=7 and /gaps horizon=7", async () => {
    serve({
      util7: json(utilizationBody7()),
      util1: json(utilizationBody1()),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const d = one(await readUtilization(ctx("demo-rental-carshare")));
    expect(d.utilization_pct).toBe(72.5);
    expect(d.locations_too_few).toBe(4);    // deficitLocations
    expect(d.locations_too_many).toBe(2);   // surplusLocations
    expect(d.demand_gap_vehicles_7d).toBe(11); // vehiclesShort
    // awaiting_decision from the queue's rebalancing feature (queueBody has no rebalancing items → 0)
    expect(d.awaiting_decision).toBe(0);
    // The user picked this fleet, so the figure doesn't name it again.
    expect(d.fleet_name).toBeUndefined();
    for (const u of fetched()) expect(u.searchParams.get("fleetId"), u.pathname).toBe("demo-rental-carshare");
  });

  it("CATCHES-wrong-target-mutant: target_pct is exactly 85", async () => {
    serve({
      util7: json(utilizationBody7()),
      util1: json(utilizationBody1()),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const d = one(await readUtilization(ctx("demo-rental-carshare")));
    expect(d.target_pct).toBe(UTILIZATION_TARGET_PCT);
    expect(d.target_pct).toBe(85);
  });

  it("UTILIZATION_TARGET_PCT constant equals 85", () => {
    expect(UTILIZATION_TARGET_PCT).toBe(85);
  });

  it("as_of is the older of /utilization's and /gaps's computedAt", async () => {
    serve({
      util7: json(utilizationBody7()),
      util1: json(utilizationBody1()),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const r = await readUtilization(ctx("demo-rental-carshare"));
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    expect(UTILIZATION_AT < GAPS_AT).toBe(true);
    expect(r.as_of).toBe(UTILIZATION_AT);
  });

  it("daily_utilization_pct is populated from /utilization days=1 when available", async () => {
    serve({
      util7: json(utilizationBody7()),
      util1: json(utilizationBody1()),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const d = one(await readUtilization(ctx("demo-rental-carshare")));
    expect(d.daily_utilization_pct).toEqual([{ date: "2026-10-06", utilization_pct: 71.0 }]);
  });

  it("daily_utilization_pct is omitted when /utilization days=1 is unavailable", async () => {
    serve({
      util7: json(utilizationBody7()),
      util1: json({ unavailable: true, reason: "Cache stale." }),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const d = one(await readUtilization(ctx("demo-rental-carshare")));
    expect(d.daily_utilization_pct).toBeUndefined();
  });

  it("c-W6: /actions failing leaves awaiting_decision null, not 0", async () => {
    serve({
      util7: json(utilizationBody7()),
      util1: json(utilizationBody1()),
      gaps: json(gapsBody()),
    });
    const d = one(await readUtilization(ctx("demo-rental-carshare")));
    expect(d.awaiting_decision).toBeNull();
  });
});

// ── Unavailable paths (never 0) ────────────────────────────────────────────────

describe("readUtilization — unavailable paths (never 0)", () => {
  it("CATCHES-unavailable-as-0-mutant: a depot answer → tile unavailable with the plain sentence, not 0%", async () => {
    // A fleet the list doesn't know is asked about; the route answers with its depot body.
    serve({
      util7: json(DEPOT_BODY),
      util1: json(DEPOT_BODY),
      gaps: json(DEPOT_BODY),
      actions: json(queueBody()),
    });
    const r = await readUtilization(ctx("demo-delivery-fleet"));
    expect(r.state).toBe("unavailable");
    if (r.state !== "unavailable") return;
    expect(r.reason).toBe(UTILIZATION_APPLIES_TO);
    // The route's internal wording doesn't reach the screen.
    expect(r.reason).not.toMatch(/trip history/i);
    expect(JSON.stringify(r)).not.toContain("utilization_pct");
    expect(r.reason).not.toMatch(/\d/);
  });

  it("a depot answer reads the plain sentence even when it also carries a reason", async () => {
    serve({
      util7: json({ ...DEPOT_BODY, reason: "other reason" }),
      util1: json({ unavailable: true }),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const r = await readUtilization(ctx("demo-rental-carshare"));
    expect(r.state).toBe("unavailable");
    if (r.state !== "unavailable") return;
    expect(r.reason).toBe(UTILIZATION_APPLIES_TO);
  });

  it("stale/missing cache on /utilization → tile unavailable", async () => {
    serve({
      util7: json({ unavailable: true, reason: "Cache is 28 hours old." }),
      util1: json({ unavailable: true }),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const r = await readUtilization(ctx("demo-rental-carshare"));
    expect(r.state).toBe("unavailable");
    if (r.state !== "unavailable") return;
    expect(r.reason).toBe("Cache is 28 hours old.");
  });

  it("/utilization network error → tile unavailable, not 0%", async () => {
    serve({
      util1: json(utilizationBody1()),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const r = await readUtilization(ctx("demo-rental-carshare"));
    expect(r.state).toBe("unavailable");
    expect(JSON.stringify(r)).not.toContain("utilization_pct");
  });

  it("/gaps unavailable → tile unavailable (gaps counts can't be 0 when source is absent)", async () => {
    serve({
      util7: json(utilizationBody7()),
      util1: json(utilizationBody1()),
      gaps: json({ unavailable: true, reason: "Gaps cache is stale." }),
      actions: json(queueBody()),
    });
    const r = await readUtilization(ctx("demo-rental-carshare"));
    expect(r.state).toBe("unavailable");
    if (r.state !== "unavailable") return;
    expect(r.reason).toBe("Gaps cache is stale.");
  });

  it("/utilization body missing summary → UNEXPECTED_SHAPE_REASON", async () => {
    serve({
      util7: json({ fleetId: "demo-rental-carshare", computedAt: UTILIZATION_AT }),
      util1: json(utilizationBody1()),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const r = await readUtilization(ctx("demo-rental-carshare"));
    expect(r.state).toBe("unavailable");
    if (r.state !== "unavailable") return;
    expect(r.reason).toBe(UNEXPECTED_SHAPE_REASON);
  });

  it("/utilization summary missing utilizationPct → UNEXPECTED_SHAPE_REASON", async () => {
    serve({
      util7: json({
        fleetId: "demo-rental-carshare",
        computedAt: UTILIZATION_AT,
        summary: { onRentHours: 100, availableHours: 200 },
      }),
      util1: json(utilizationBody1()),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const r = await readUtilization(ctx("demo-rental-carshare"));
    expect(r.state).toBe("unavailable");
    if (r.state !== "unavailable") return;
    expect(r.reason).toBe(UNEXPECTED_SHAPE_REASON);
  });

  it("/gaps body missing summary → UNEXPECTED_SHAPE_REASON", async () => {
    serve({
      util7: json(utilizationBody7()),
      util1: json(utilizationBody1()),
      gaps: json({ fleetId: "demo-rental-carshare", computedAt: GAPS_AT, horizon: 7 }),
      actions: json(queueBody()),
    });
    const r = await readUtilization(ctx("demo-rental-carshare"));
    expect(r.state).toBe("unavailable");
    if (r.state !== "unavailable") return;
    expect(r.reason).toBe(UNEXPECTED_SHAPE_REASON);
  });

  it("/utilization 403 → unavailable (not 0%)", async () => {
    mockFetch.mockResolvedValue({ ok: false, status: 403, json: async () => ({}) } as Response);
    const r = await readUtilization(ctx("demo-rental-carshare"));
    expect(r.state).toBe("unavailable");
    if (r.state !== "unavailable") return;
    expect([SOURCE_FAILED_REASON, "Your account can't see this fleet's data."]).toContain(r.reason);
  });

  it("FI_UNAVAILABLE_SENTENCES stale: /utilization reason stale → mapped UI sentence", async () => {
    serve({
      util7: json({ unavailable: true, reason: "stale" }),
      util1: json({ unavailable: true }),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const r = await readUtilization(ctx("demo-rental-carshare"));
    expect(r.state).toBe("unavailable");
    if (r.state !== "unavailable") return;
    expect(r.reason).toBe("Fleet intelligence data is out of date, so it isn't shown.");
  });

  it("FI_UNAVAILABLE_SENTENCES not_computed: /utilization reason not_computed → mapped UI sentence", async () => {
    serve({
      util7: json({ unavailable: true, reason: "not_computed" }),
      util1: json({ unavailable: true }),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const r = await readUtilization(ctx("demo-rental-carshare"));
    expect(r.state).toBe("unavailable");
    if (r.state !== "unavailable") return;
    expect(r.reason).toBe("Fleet intelligence data hasn't been computed yet.");
  });

  it("FI_UNAVAILABLE_SENTENCES read_failed: /gaps reason read_failed → mapped UI sentence", async () => {
    serve({
      util7: json(utilizationBody7()),
      util1: json(utilizationBody1()),
      gaps: json({ unavailable: true, reason: "read_failed" }),
      actions: json(queueBody()),
    });
    const r = await readUtilization(ctx("demo-rental-carshare"));
    expect(r.state).toBe("unavailable");
    if (r.state !== "unavailable") return;
    expect(r.reason).toBe("Fleet intelligence data couldn't be read.");
  });

  it("FI_UNAVAILABLE_SENTENCES unexpected_shape: /utilization reason unexpected_shape → mapped UI sentence", async () => {
    serve({
      util7: json({ unavailable: true, reason: "unexpected_shape" }),
      util1: json({ unavailable: true }),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const r = await readUtilization(ctx("demo-rental-carshare"));
    expect(r.state).toBe("unavailable");
    if (r.state !== "unavailable") return;
    expect(r.reason).toBe("Fleet intelligence data couldn't be read.");
  });
});

// ── Neither-kind fleets (fleet list says which) ─────────────────────────────────

describe("readUtilization — a neither-kind fleet selected (G9-D5)", () => {
  it.each(NEITHER_FLEETS.map((f) => [f.name, f] as const))(
    "CATCHES-neither-request-mutant: %s → the plain sentence, and no request",
    async (_name, fleet) => {
      const r = await readUtilization(ctx(fleet.id));
      expect(r).toEqual({ state: "unavailable", reason: UTILIZATION_APPLIES_TO });
      expect(mockFetch).not.toHaveBeenCalled();
    },
  );

  it("the sentence says what the figure applies to, in one plain sentence (now includes depot)", () => {
    expect(UTILIZATION_APPLIES_TO).toBe(
      "Fleet utilization applies to rental, car-share and depot fleets."
    );
    expect(UTILIZATION_APPLIES_TO).toContain("depot");
  });

  it("a fleet whose type reads 'Rental' in another case is still a rental fleet", async () => {
    serve({
      util7: json(utilizationBody7()),
      util1: json(utilizationBody1()),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    const fleets = [{ ...RENTAL, fleetType: " Rental " }, ...NEITHER_FLEETS];
    const d = one(await readUtilization(ctx(RENTAL.id, fleets)));
    expect(d.utilization_pct).toBe(72.5);
  });

  it("with the fleet list unavailable, a selected neither-kind fleet is asked about and the route decides", async () => {
    // A fleet not in the list is asked about; the route returns its depot_message for neither-kind.
    const neitherDepotBody = { unavailable: true, depot_message: "Fleet utilization applies to rental, car-share and depot fleets." };
    serve({ util7: json(neitherDepotBody), util1: json(neitherDepotBody), gaps: json(neitherDepotBody), actions: json(queueBody()) });
    const r = await readUtilization(ctx("fleet-unknown-id", null));
    expect(r).toEqual({ state: "unavailable", reason: UTILIZATION_APPLIES_TO });
    // Phase 1 only: unavailable response short-circuits Phase 2; exactly 1 request (S9).
    expect(fetched().length).toBe(1);
  });
});

// ── Depot-typed fleets (delivery/field/public) — now get asked (G9-D5) ──────────

/** Serve a depot fleet response: util7 with basis:"trips", then util1 (Phase 2 for depot). */
function serveDepot(responses: { util7?: Promise<Response>; util1?: Promise<Response> }) {
  const networkError = () => Promise.reject(new Error("no handler for depot"));
  mockFetch
    .mockImplementationOnce(() => responses.util7 ?? networkError())
    .mockImplementationOnce(() => responses.util1 ?? networkError());
}

describe("readUtilization — depot fleet selected (G9-D5)", () => {
  it.each(DEPOT_UTIL_FLEETS.map((f) => [f.name, f] as const))(
    "CATCHES-depot-no-request-mutant: %s → shows figures, requests /utilization (not /gaps)",
    async (_name, fleet) => {
      // Each depot fleet is a utilization fleet: it gets asked and returns figures.
      serveDepot({
        util7: json({ ...DEPOT_UTIL_BODY_7(), fleetId: fleet.id }),
        util1: json({ unavailable: true }),
      });
      const r = await readUtilization(ctx(fleet.id));
      expect(r.state).toBe("data");
      if (r.state !== "data") return;
      const d = one(r);
      expect(d.utilization_pct).toBe(62.4);
      // Gaps are N/A for depot fleets — null, never 0 (G9-D5).
      expect(d.locations_too_many).toBeNull();
      expect(d.locations_too_few).toBeNull();
      expect(d.demand_gap_vehicles_7d).toBeNull();
      expect(d.awaiting_decision).toBeNull();
      expect(d.basis).toBe("trips");
      // /gaps must NOT be requested for a depot fleet.
      const paths = fetched().map((u) => u.pathname.replace("/api/v1/fleet-intelligence", ""));
      expect(paths.filter((p) => p === "/gaps"), "/gaps requested for depot fleet").toHaveLength(0);
      expect(paths.some((p) => p === "/utilization")).toBe(true);
    },
  );

  it("CATCHES-gaps-as-0-mutant: depot fleet's gaps are null, never 0 (G9-D5)", async () => {
    serveDepot({ util7: json(DEPOT_UTIL_BODY_7()), util1: json({ unavailable: true }) });
    const r = await readUtilization(ctx("demo-lastmile-delivery"));
    const d = one(r);
    // Null, not 0 — "never shown as 0" means null, not zero.
    expect(d.locations_too_many).toBeNull();
    expect(d.locations_too_few).toBeNull();
    expect(d.demand_gap_vehicles_7d).toBeNull();
    expect(d.awaiting_decision).toBeNull();
    expect(JSON.stringify(d)).not.toContain('"locations_too_many":0');
    expect(JSON.stringify(d)).not.toContain('"locations_too_few":0');
  });

  it("depot fleet with the list unavailable: the route decides and returns figures", async () => {
    serveDepot({ util7: json(DEPOT_UTIL_BODY_7()), util1: json({ unavailable: true }) });
    const r = await readUtilization(ctx("demo-lastmile-delivery", null));
    const d = one(r);
    expect(d.utilization_pct).toBe(62.4);
  });

  it("depot fleet unavailable (neither-kind response): tile reads UTILIZATION_APPLIES_TO", async () => {
    // A fleet the list has as delivery but the route returns a neither-kind message.
    const neitherBody = { unavailable: true, depot_message: "Fleet utilization applies to rental, car-share and depot fleets." };
    mockFetch.mockResolvedValueOnce(
      new Response(JSON.stringify(neitherBody), { status: 200, headers: { "Content-Type": "application/json" } }),
    );
    const r = await readUtilization(ctx("demo-lastmile-delivery"));
    expect(r.state).toBe("unavailable");
    if (r.state !== "unavailable") return;
    expect(r.reason).toBe(UTILIZATION_APPLIES_TO);
  });
});

// ── "All my fleets" ────────────────────────────────────────────────────────────

describe("readUtilization — All my fleets", () => {
  it("CATCHES-all-fleets-request-mutant: one rental fleet → its figure, named, from requests for that fleet only", async () => {
    serve({
      util7: json(utilizationBody7()),
      util1: json(utilizationBody1()),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    // Use a fleet list with one rental + neither-kind fleets so only rental is asked.
    const r = await readUtilization(ctx(undefined, [RENTAL, ...NEITHER_FLEETS]));
    const d = one(r);
    expect(d.fleet_name).toBe("Rental / car share");
    expect(d.utilization_pct).toBe(72.5);
    expect(d.locations_too_many).toBe(2);
    expect(d.locations_too_few).toBe(4);
    expect(d.demand_gap_vehicles_7d).toBe(11);
    expect(d.awaiting_decision).toBe(0);
    expect(r.state === "data" && r.as_of).toBe(UTILIZATION_AT);
    // Every request names the rental fleet: never a fleetless or neither-kind request.
    expect(fetched().map((u) => u.pathname).sort()).toEqual([
      "/api/v1/fleet-intelligence/actions",
      "/api/v1/fleet-intelligence/gaps",
      "/api/v1/fleet-intelligence/utilization",
      "/api/v1/fleet-intelligence/utilization",
    ]);
    for (const u of fetched()) expect(u.searchParams.get("fleetId"), u.pathname).toBe(RENTAL.id);
  });

  it("no utilization-type fleet visible → the plain sentence, never 'select a fleet', and no request", async () => {
    // NEITHER_FLEETS have no rental or depot type: the sentence, no request.
    const r = await readUtilization(ctx(undefined, NEITHER_FLEETS));
    expect(r).toEqual({ state: "unavailable", reason: UTILIZATION_APPLIES_TO });
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("no fleets at all → the plain sentence, and no request", async () => {
    const r = await readUtilization(ctx(undefined, []));
    expect(r).toEqual({ state: "unavailable", reason: UTILIZATION_APPLIES_TO });
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("the fleet list couldn't be loaded → says so, never 'select a fleet', and no request", async () => {
    const r = await readUtilization(ctx(undefined, null));
    expect(r).toEqual({ state: "unavailable", reason: FLEET_LIST_UNAVAILABLE_REASON });
    expect(r.state === "unavailable" && r.reason).not.toMatch(/select a fleet/i);
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("one rental fleet whose figures are unavailable → unavailable naming the fleet, never 0%", async () => {
    serve({
      util7: json({ unavailable: true, reason: "stale" }),
      util1: json({ unavailable: true }),
      gaps: json(gapsBody()),
      actions: json(queueBody()),
    });
    // Use rental + neither-kind only so only rental is asked.
    const r = await readUtilization(ctx(undefined, [RENTAL, ...NEITHER_FLEETS]));
    expect(r).toEqual({
      state: "unavailable",
      reason: "Rental / car share: Fleet intelligence data is out of date, so it isn't shown.",
    });
  });

  describe("two or more rental fleets", () => {
    const EAST: FleetListEntry = { id: "carshare-east", name: "Car share East", fleetType: "rental" };
    // A list with two rental fleets plus a neither-kind fleet (excluded from requests).
    const TWO = [RENTAL, ...NEITHER_FLEETS.slice(0, 1), EAST];
    const eastUtil = (days: number) => ({ ...(days === 7 ? utilizationBody7("2026-10-07T06:30:00Z") : utilizationBody1()), fleetId: EAST.id,
      summary: { ...(days === 7 ? utilizationBody7() : utilizationBody1()).summary, utilizationPct: days === 7 ? 88 : 90 } });
    const eastGaps = { ...gapsBody(), fleetId: EAST.id, summary: { deficitLocations: 1, surplusLocations: 0, balancedLocations: 3, vehiclesShort: 2 } };
    const rebalancingWaiting = (n: number) =>
      json({ ...queueBody(), summary: { ...queueBody().summary, byFeature: { rebalancing: { awaitingDecision: n } } } });

    function serveByFleet(handlers: Record<string, Partial<Record<"/utilization7" | "/utilization1" | "/gaps" | "/actions", () => Promise<Response>>>>) {
      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const u = new URL(String(input));
        const route = u.pathname.replace("/api/v1/fleet-intelligence", "");
        const key = route === "/utilization" ? `/utilization${u.searchParams.get("days")}` : route;
        const h = handlers[u.searchParams.get("fleetId") ?? ""]?.[key as "/gaps"];
        return h ? h() : Promise.reject(new Error(`unexpected ${u.pathname}${u.search}`));
      });
    }

    it("each fleet's figures, named, in the list's order; no combined figure; requests name only the rental fleets", async () => {
      serveByFleet({
        [RENTAL.id]: { "/utilization7": () => json(utilizationBody7()), "/utilization1": () => json(utilizationBody1()),
          "/gaps": () => json(gapsBody()), "/actions": () => rebalancingWaiting(1) },
        [EAST.id]: { "/utilization7": () => json(eastUtil(7)), "/utilization1": () => json(eastUtil(1)),
          "/gaps": () => json(eastGaps), "/actions": () => rebalancingWaiting(2) },
      });
      const r = await readUtilization(ctx(undefined, TWO));
      const d = byFleet(r);
      expect(d.by_fleet.map((e) => [e.fleet_id, e.fleet_name, e.state])).toEqual([
        [RENTAL.id, "Rental / car share", "data"],
        [EAST.id, "Car share East", "data"],
      ]);
      const [a, b] = d.by_fleet;
      if (a.state !== "data" || b.state !== "data") throw new Error("expected data");
      expect([a.data.utilization_pct, a.data.locations_too_many, a.data.locations_too_few, a.data.demand_gap_vehicles_7d]).toEqual([72.5, 2, 4, 11]);
      expect([b.data.utilization_pct, b.data.locations_too_many, b.data.locations_too_few, b.data.demand_gap_vehicles_7d]).toEqual([88, 0, 1, 2]);
      expect(d.target_pct).toBe(85);
      expect(d.awaiting_decision).toBe(3);
      // No combined figure: the list has no fleet-wide utilization of its own.
      expect(Object.keys(d).sort()).toEqual(["awaiting_decision", "by_fleet", "has_rental", "target_pct"]);
      // The tile is as fresh as its oldest input.
      expect(r.state === "data" && r.as_of).toBe("2026-10-07T06:30:00Z");
      const asked = new Set(fetched().map((u) => u.searchParams.get("fleetId")));
      expect([...asked].sort()).toEqual([EAST.id, RENTAL.id].sort());
      expect(fetched().length).toBe(8);
    });

    it("a fleet whose figures are unavailable is listed as unavailable with its reason, never 0%", async () => {
      serveByFleet({
        [RENTAL.id]: { "/utilization7": () => json(utilizationBody7()), "/utilization1": () => json(utilizationBody1()),
          "/gaps": () => json(gapsBody()), "/actions": () => rebalancingWaiting(1) },
        [EAST.id]: { "/utilization7": () => json({ unavailable: true, reason: "stale" }), "/utilization1": () => json({ unavailable: true }),
          "/gaps": () => json(eastGaps), "/actions": () => rebalancingWaiting(2) },
      });
      const d = byFleet(await readUtilization(ctx(undefined, TWO)));
      const east = d.by_fleet[1];
      expect(east).toEqual({
        fleet_id: EAST.id,
        fleet_name: "Car share East",
        state: "unavailable",
        reason: "Fleet intelligence data is out of date, so it isn't shown.",
      });
      // A fleet without figures makes the summed queue count unknown, not a smaller number.
      expect(d.awaiting_decision).toBeNull();
    });

    it("every fleet unavailable → the tile is unavailable, naming each fleet", async () => {
      serveByFleet({
        [RENTAL.id]: { "/utilization7": () => json({ unavailable: true, reason: "stale" }), "/utilization1": () => json({ unavailable: true }),
          "/gaps": () => json(gapsBody()), "/actions": () => rebalancingWaiting(1) },
        [EAST.id]: { "/utilization7": () => json({ unavailable: true, reason: "not_computed" }), "/utilization1": () => json({ unavailable: true }),
          "/gaps": () => json(eastGaps), "/actions": () => rebalancingWaiting(2) },
      });
      const r = await readUtilization(ctx(undefined, TWO));
      expect(r).toEqual({
        state: "unavailable",
        reason:
          "Rental / car share: Fleet intelligence data is out of date, so it isn't shown. " +
          "Car share East: Fleet intelligence data hasn't been computed yet.",
      });
    });
  });
});

// ── S9 + W4 (G9-D8): depot sparkline path + mixed-list + not-applicable queue ──

const DEPOT_UTIL_BODY_1 = (fleetId = "demo-lastmile-delivery", at = UTILIZATION_AT) => ({
  fleetId,
  basis: "trips",
  dimension: "location",
  days: 1,
  dataAsOf: "2026-10-06",
  computedAt: at,
  cacheAgeHours: 2.1,
  summary: {
    utilizationPct: 65.0,
    onRentHours: 60.0,
    availableHours: 92.3,
    vehiclesOnRentLastDay: 16,
    vehiclesIdleLastDay: 0,
    lastDay: "2026-10-06",
  },
  rows: [],
});

describe("S9: depot sparkline path and exact fetch count", () => {
  it("S9-sparkline: util days=1 as data → daily_utilization_pct populated (depot sparkline path)", async () => {
    // Before fix: all depot tests use util1: unavailable, so daily_utilization_pct is never populated.
    // This test serves util1 as data to exercise the sparkline path.
    serveDepot({
      util7: json(DEPOT_UTIL_BODY_7()),
      util1: json(DEPOT_UTIL_BODY_1()),
    });
    const r = await readUtilization(ctx("demo-lastmile-delivery"));
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    const d = one(r);
    expect(d.utilization_pct).toBe(62.4);
    expect(d.daily_utilization_pct).toEqual([{ date: "2026-10-06", utilization_pct: 65.0 }]);
    expect(d.basis).toBe("trips");
  });

  it("S9-exact-count: depot fleet makes exactly 2 requests (util7 + util1), not more", async () => {
    // Pin the exact fetch count for depot: Phase 1 (util7) + Phase 2 (util1); no /gaps, /actions.
    serveDepot({
      util7: json(DEPOT_UTIL_BODY_7()),
      util1: json({ unavailable: true }),
    });
    await readUtilization(ctx("demo-lastmile-delivery"));
    expect(fetched().length).toBe(2);
    const paths = fetched().map((u) => u.pathname.replace("/api/v1/fleet-intelligence", ""));
    expect(paths).toEqual(["/utilization", "/utilization"]);
    const days = fetched().map((u) => u.searchParams.get("days"));
    expect(days).toEqual(["7", "1"]);
  });
});

describe("W4 (G9-D8): All my fleets with mixed list (rental + depot) — awaiting_decision sum", () => {
  // Serve responses for a mixed fleet list: 1 rental + 3 depot fleets.
  // The real list from staging: delivery, rental, field, public (+ neither-kind).
  function serveAllFleets(rentalWaiting: number) {
    mockFetch.mockImplementation((input: RequestInfo | URL) => {
      const u = new URL(String(input));
      const route = u.pathname.replace("/api/v1/fleet-intelligence", "");
      const fleetId = u.searchParams.get("fleetId") ?? "";
      const days = u.searchParams.get("days");
      if (fleetId === RENTAL.id) {
        if (route === "/utilization" && days === "7") return json(utilizationBody7());
        if (route === "/utilization" && days === "1") return json(utilizationBody1());
        if (route === "/gaps") return json(gapsBody());
        if (route === "/actions") {
          return json({
            ...queueBody(),
            summary: { ...queueBody().summary, byFeature: { rebalancing: { awaitingDecision: rentalWaiting } } },
          });
        }
      }
      if (DEPOT_UTIL_FLEETS.some((f) => f.id === fleetId)) {
        if (route === "/utilization" && days === "7") return json({ ...DEPOT_UTIL_BODY_7(), fleetId });
        if (route === "/utilization" && days === "1") return json({ unavailable: true });
      }
      return Promise.reject(new Error(`unexpected ${route} for ${fleetId}`));
    });
  }

  it("W4-mixed: All my fleets with rental+depot: awaiting_decision sums only rental entries (W4)", async () => {
    // RED before fix: depot's null awaiting_decision makes the sum null even when rental count is known.
    serveAllFleets(3);
    const r = await readUtilization(ctx(undefined, FLEETS));
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    const d = byFleet(r);
    // Rental entry has awaiting_decision: 3; depot entries have null (N/A).
    // Fix: sum only rental-basis entries → awaiting_decision = 3, not null.
    expect(d.awaiting_decision).toBe(3);
  });

  it("W4-mixed-zero: rental has 0 awaiting decisions, depot N/A → sum is 0 not null (W4)", async () => {
    serveAllFleets(0);
    const r = await readUtilization(ctx(undefined, FLEETS));
    if (r.state !== "data") throw new Error("expected data");
    const d = byFleet(r);
    expect(d.awaiting_decision).toBe(0);
  });

  it("W4-mixed-rental-unknown: rental awaiting_decision unknown → sum null even with depot N/A (W4)", async () => {
    // If the rental entry's count is null (failed to read), the sum stays null.
    mockFetch.mockImplementation((input: RequestInfo | URL) => {
      const u = new URL(String(input));
      const route = u.pathname.replace("/api/v1/fleet-intelligence", "");
      const fleetId = u.searchParams.get("fleetId") ?? "";
      const days = u.searchParams.get("days");
      if (fleetId === RENTAL.id) {
        if (route === "/utilization" && days === "7") return json(utilizationBody7());
        if (route === "/utilization" && days === "1") return json(utilizationBody1());
        if (route === "/gaps") return json(gapsBody());
        // /actions fails → awaiting_decision = null
        return Promise.reject(new Error("no handler"));
      }
      if (DEPOT_UTIL_FLEETS.some((f) => f.id === fleetId)) {
        if (route === "/utilization" && days === "7") return json({ ...DEPOT_UTIL_BODY_7(), fleetId });
        if (route === "/utilization" && days === "1") return json({ unavailable: true });
      }
      return Promise.reject(new Error(`unexpected ${route}`));
    });
    const r = await readUtilization(ctx(undefined, FLEETS));
    if (r.state !== "data") throw new Error("expected data");
    const d = byFleet(r);
    // Rental count is null (source failed); sum must be null.
    expect(d.awaiting_decision).toBeNull();
  });
});

// ── W-c2-2: classify by fleet list fleetType (not answer basis) ───────────────

describe("W-c2-2: classify by fleet list fleetType — unavailable depot never nulls rental sum", () => {
  const DEPOT_UNAVAIL_BODY = { unavailable: true, reason: "stale", fleetKind: "depot" };
  const DEPOT_DATA_BODY = (fleetId: string) => ({ ...DEPOT_UTIL_BODY_7(), fleetId });

  function serveW2(rentalWaiting: number) {
    mockFetch.mockImplementation((input: RequestInfo | URL) => {
      const u = new URL(String(input));
      const route = u.pathname.replace("/api/v1/fleet-intelligence", "");
      const fleetId = u.searchParams.get("fleetId") ?? "";
      const days = u.searchParams.get("days");
      if (fleetId === RENTAL.id) {
        if (route === "/utilization" && days === "7") return json(utilizationBody7());
        if (route === "/utilization" && days === "1") return json(utilizationBody1());
        if (route === "/gaps") return json(gapsBody());
        if (route === "/actions")
          return json({ ...queueBody(), summary: { ...queueBody().summary, byFeature: { rebalancing: { awaitingDecision: rentalWaiting } } } });
      }
      if (fleetId === "demo-lastmile-delivery") {
        // One depot fleet returns unavailable — must not null the rental sum.
        if (route === "/utilization" && days === "7") return json(DEPOT_UNAVAIL_BODY);
        if (route === "/utilization" && days === "1") return json({ unavailable: true });
      }
      if (DEPOT_UTIL_FLEETS.slice(1).some((f) => f.id === fleetId)) {
        if (route === "/utilization" && days === "7") return json(DEPOT_DATA_BODY(fleetId));
        if (route === "/utilization" && days === "1") return json({ unavailable: true });
      }
      return Promise.reject(new Error(`unexpected ${route} for ${fleetId}`));
    });
  }

  it("W-c2-2 mixed: unavailable depot entry does NOT null the rental awaiting_decision sum", async () => {
    // RED before fix: old filter `!(e.state === "data" && e.data.basis === "trips")` kept
    // the unavailable depot entry (state !== "data"), making the sum null.
    serveW2(5);
    const r = await readUtilization(ctx(undefined, FLEETS));
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    const d = byFleet(r);
    // Only the rental entry (awaiting_decision: 5) is classified by fleetType === "rental";
    // the unavailable depot is excluded regardless of its answer's state.
    expect(d.awaiting_decision).toBe(5);
  });

  it("W-c2-2 depot-only: depot-only list → has_rental=false, awaiting_decision=null", async () => {
    // No rental fleet in the list: has_rental should be false and awaiting_decision null.
    mockFetch.mockImplementation((input: RequestInfo | URL) => {
      const u = new URL(String(input));
      const route = u.pathname.replace("/api/v1/fleet-intelligence", "");
      const fleetId = u.searchParams.get("fleetId") ?? "";
      const days = u.searchParams.get("days");
      if (DEPOT_UTIL_FLEETS.some((f) => f.id === fleetId)) {
        if (route === "/utilization" && days === "7") return json(DEPOT_DATA_BODY(fleetId));
        if (route === "/utilization" && days === "1") return json({ unavailable: true });
      }
      return Promise.reject(new Error(`unexpected ${route} for ${fleetId}`));
    });
    const r = await readUtilization(ctx(undefined, DEPOT_UTIL_FLEETS));
    expect(r.state).toBe("data");
    if (r.state !== "data") return;
    const d = byFleet(r);
    expect(d.has_rental).toBe(false);
    // awaiting_decision is null (N/A for depot-only) — not a failure.
    expect(d.awaiting_decision).toBeNull();
  });
});
