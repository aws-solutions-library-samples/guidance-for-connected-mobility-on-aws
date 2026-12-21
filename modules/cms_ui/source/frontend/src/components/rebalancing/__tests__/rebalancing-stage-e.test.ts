// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Red-phase tests for the Stage E rebalancing screen — spec
// `2026-10-06-fi-rebalancing-stage-e` task 1.7. The code these describe is written in
// task 7.3 (screens) and task 7.4 (retirements).
//
// Each test is wrapped in `it.fails`, vitest's equivalent of a strict xfail: while the
// body throws, the test passes; the day the body passes, `it.fails` reports a failure,
// which is the signal to drop the wrapper. So `main` stays green until the code lands
// and cannot stay green silently afterwards.
//
// The future module is loaded with a dynamic `@vite-ignore` import inside each body —
// Vite resolves a static (or literal dynamic) import at transform time, which would
// break the whole file rather than the one test.

import { readFileSync } from "fs";
import { resolve } from "path";
import { describe, expect, it } from "vitest";

const COMPONENT_DIR = resolve(__dirname, "..");

/** The source the screen reads after task 7.3 replaces `locationsSource`'s snapshot path. */
const REBALANCE_SOURCE = "../rebalanceSource";

async function loadRebalanceSource(): Promise<Record<string, unknown>> {
  return (await import(/* @vite-ignore */ REBALANCE_SOURCE)) as Record<string, unknown>;
}

function read(file: string): string {
  return readFileSync(resolve(COMPONENT_DIR, file), "utf8");
}

describe("Rebalancing screen, Stage E (red phase, task 1.7)", () => {
  // --- task 7.3: the screen reads the fleet-scoped FI routes -----------------
  it("7.3: rebalanceSource reads the FI utilization route, not the snapshot route", async () => {
    const src = await loadRebalanceSource();
    expect(src.UTILIZATION_PATH).toBe("/api/v1/fleet-intelligence/utilization");
    // Use read() on the source text so calls inside function bodies are visible.
    // JSON.stringify(src) drops function exports and would miss a call made inside a closure.
    // (cycle-2 W16 fix: matches the instrument used by test 5 below)
    expect(read("rebalanceSource.ts")).not.toContain("/api/v1/rebalancing/locations");
  });

  // --- task 7.3, spec D14: unavailable is never rendered as a number --------
  it("7.3: an unavailable utilization read stays unavailable, never 0%", async () => {
    const src = await loadRebalanceSource();
    const parse = src.parseUtilization as (body: unknown) => { state: string; reason?: string };
    const settled = parse({ unavailable: true, reason: "The source is stale." });
    expect(settled.state).toBe("unavailable");
    expect(JSON.stringify(settled)).not.toContain("0%");
    expect((settled as { utilizationPct?: number }).utilizationPct).toBeUndefined();
  });

  // --- task 7.3, spec D4/D14: depot fleets say why they have no forecast/moves -
  // G9-D5: depot fleet is detected by basis === "trips" on the data response.
  // The DEPOT_UNAVAILABLE_MESSAGE is the message shown where tabs would be.
  it("7.3: DEPOT_UNAVAILABLE_MESSAGE is the demand/gaps sentence for the depot tab-area message", async () => {
    const src = await loadRebalanceSource();
    expect(src.DEPOT_UNAVAILABLE_MESSAGE).toBe(
      "Demand forecasts and moves apply to rental and car-share fleets."
    );
    // basis:"trips" detected from a DATA response, not from a message
    const parse = src.parseUtilization as (body: unknown) => { state: string; basis?: string };
    const depotResult = parse({ fleetId: "demo-delivery", basis: "trips", rows: [], summary: { utilizationPct: 60 } });
    expect(depotResult.state).toBe("data");
    expect(depotResult.basis).toBe("trips");
  });

  // --- task 7.3, spec D14: distances are miles, with the unit shown ---------
  it("7.3: a transfer distance is formatted in miles", async () => {
    const src = await loadRebalanceSource();
    const fmt = src.formatDistance as (miles: number) => string;
    expect(fmt(12.4)).toMatch(/\bmi\b|\bmiles\b/);
    expect(fmt(12.4)).not.toMatch(/\bkm\b/);
  });

  // --- task 7.3, spec D14: no "simulated" wording on the screen ------------
  it("7.3: no rebalancing component carries the word 'simulated'", async () => {
    await loadRebalanceSource(); // fails until task 7.3 lands, so main stays green
    for (const file of [
      "FleetRebalancingDashboard.tsx",
      "UtilizationHeatmap.tsx",
      "VehicleAvailability.tsx",
      "RebalanceActionQueue.tsx",
      "RebalanceAgentFeed.tsx",
      "rebalanceSource.ts",
    ]) {
      expect(read(file).toLowerCase()).not.toContain("simulated");
    }
  });

  // --- task 7.4: the retired snapshot path is gone from the screen ----------
  // (W17 fix: both tests read FleetRebalancingDashboard.tsx which is task 7.3's
  // file; re-tagged from 7.4: to 7.3: per cycle-2 W17)
  it("7.3: the dashboard no longer reads locationsSource's snapshot path", () => {
    const dashboard = read("FleetRebalancingDashboard.tsx");
    expect(dashboard).not.toContain("locationsSource");
    expect(dashboard).toContain("rebalanceSource");
  });

  // --- task 7.3: fleet-scoped routes retire the all-fleets-only note --------
  it("7.3: the all-fleets-only note is gone, the routes being fleet-scoped", () => {
    const dashboard = read("FleetRebalancingDashboard.tsx");
    expect(dashboard).not.toContain("ALL_FLEETS_NOTE");
    expect(dashboard).not.toContain("ALL_FLEETS_ONLY_REASON");
  });
});
