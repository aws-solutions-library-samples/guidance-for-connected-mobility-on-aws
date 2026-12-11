// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for rebalanceSource.ts (spec 2026-10-06-fi-rebalancing-stage-e, task 7.3).
// Bodies are shaped like D6 responses.
// Each mutation has a dedicated test named for what it catches.

import { describe, expect, it } from "vitest";
import { UNEXPECTED_SHAPE_REASON, UTILIZATION_APPLIES_TO } from "../../fleet-intelligence/overview/fiApiSources";
import {
  DEPOT_UNAVAILABLE_MESSAGE,
  formatDistance,
  parseGaps,
  parseDemand,
  parseLocations,
  parseMoves,
  parseUtilization,
} from "../rebalanceSource";

// ── formatDistance ─────────────────────────────────────────────────────────────

describe("formatDistance", () => {
  it("CATCHES-km-mutant: result contains 'mi', not 'km'", () => {
    // Mutation: 'km' instead of 'mi' — caught by the second assertion.
    const formatted = formatDistance(12.4);
    expect(formatted).toMatch(/\bmi\b|\bmiles\b/);
    expect(formatted).not.toMatch(/\bkm\b/);
    expect(formatted).toContain("12.4");
  });

  it("formats whole miles", () => {
    expect(formatDistance(5)).toMatch(/\bmi\b|\bmiles\b/);
  });
});

// ── parseUtilization ───────────────────────────────────────────────────────────

describe("parseUtilization", () => {
  it("c-W4: backend reason codes are mapped to sentences, not shown raw", () => {
    // Backend sends reason ∈ {not_computed, stale, read_failed, unexpected_shape}
    // (lifecycle_cache.py:101-104). A raw code like "stale" must not reach the UI.
    const staleResult = parseUtilization({ unavailable: true, reason: "stale" });
    expect(staleResult.state).toBe("unavailable");
    if (staleResult.state === "unavailable") {
      // "stale" is a raw code — must be mapped to a sentence.
      expect(staleResult.reason).not.toBe("stale");
      expect(staleResult.reason.length).toBeGreaterThan(10);
    }
    const notComputed = parseUtilization({ unavailable: true, reason: "not_computed" });
    expect(notComputed.state).toBe("unavailable");
    if (notComputed.state === "unavailable") {
      expect(notComputed.reason).not.toBe("not_computed");
    }
  });

  it("CATCHES-unavailable-as-0-mutant: unavailable body → unavailable state, no utilizationPct", () => {
    // Mutation: returning {state:'data', utilizationPct:0} on unavailable:true.
    // Caught by the state check and the utilizationPct-undefined check.
    // Use real backend reason code "stale".
    const result = parseUtilization({ unavailable: true, reason: "stale" });
    expect(result.state).toBe("unavailable");
    expect((result as { utilizationPct?: number }).utilizationPct).toBeUndefined();
    expect(JSON.stringify(result)).not.toContain("0%");
  });

  it("CATCHES-depot_message-ignored-mutant: reads reason from depot_message when reason is absent", () => {
    // Mutation: reading only b.reason, ignoring b.depot_message.
    // Caught by the reason assertion when body only carries depot_message.
    const result = parseUtilization({
      unavailable: true,
      depot_message: DEPOT_UNAVAILABLE_MESSAGE,
    });
    expect(result.state).toBe("unavailable");
    if (result.state === "unavailable") {
      expect(result.reason).toBe(DEPOT_UNAVAILABLE_MESSAGE);
    }
  });

  it("prefers reason over depot_message when both present", () => {
    const result = parseUtilization({
      unavailable: true,
      reason: "read_failed",
      depot_message: DEPOT_UNAVAILABLE_MESSAGE,
    });
    expect(result.state).toBe("unavailable");
    if (result.state === "unavailable") {
      // reason wins; the code is mapped to a sentence.
      expect(result.reason).not.toBe(DEPOT_UNAVAILABLE_MESSAGE);
      expect(result.reason).not.toBe("read_failed");
    }
  });

  it("D6-shaped data body → data state with correct fields", () => {
    const body = {
      fleetId: "demo-rental-carshare",
      dimension: "location",
      days: 7,
      dataAsOf: "2026-10-06",
      computedAt: "2026-10-07T06:41:00Z",
      cacheAgeHours: 1.2,
      summary: {
        utilizationPct: 85.3,
        onRentHours: 4200.0,
        availableHours: 4920.0,
        vehiclesOnRentLastDay: 94,
        vehiclesIdleLastDay: 26,
        lastDay: "2026-10-06",
      },
      rows: [
        {
          locationId: "ORD-AIRPORT",
          locationName: "Chicago Airport",
          metro: "Chicago",
          district: "district-central",
          onRentHours: 840.0,
          availableHours: 980.0,
          utilizationPct: 85.7,
        },
      ],
    };
    const result = parseUtilization(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      expect(result.fleetId).toBe("demo-rental-carshare");
      expect(result.dimension).toBe("location");
      expect(result.days).toBe(7);
      expect(result.dataAsOf).toBe("2026-10-06");
      expect(result.cacheAgeHours).toBe(1.2);
      expect(result.rows).toHaveLength(1);
      expect(result.rows[0].utilizationPct).toBe(85.7);
      expect(result.rows[0].onRentHours).toBe(840.0);
      expect(result.summary?.utilizationPct).toBe(85.3);
      expect(result.summary?.vehiclesOnRentLastDay).toBe(94);
      // No basis field → undefined (rental default)
      expect(result.basis).toBeUndefined();
    }
  });

  it("basis:'trips' parsed from a depot fleet response (G9-D4)", () => {
    const body = {
      fleetId: "demo-lastmile-delivery",
      basis: "trips",
      dimension: "location",
      days: 7,
      summary: {
        utilizationPct: 62.4,
        onRentHours: 420,
        availableHours: 672,
        vehiclesOnRentLastDay: 14,
        vehiclesIdleLastDay: 0,
        lastDay: "2026-10-01",
      },
      rows: [],
    };
    const result = parseUtilization(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      expect(result.basis).toBe("trips");
      expect(result.summary?.utilizationPct).toBe(62.4);
    }
  });

  it("basis:'on_rent' parsed from an explicit rental response", () => {
    const body = { fleetId: "demo-rental-carshare", basis: "on_rent", rows: [], summary: { utilizationPct: 72 } };
    const result = parseUtilization(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      expect(result.basis).toBe("on_rent");
    }
  });

  it("a row with utilizationPct null keeps null, not 0", () => {
    const body = {
      fleetId: "demo-rental-carshare",
      rows: [{ locationId: "X", onRentHours: 0, availableHours: 0, utilizationPct: null }],
    };
    const result = parseUtilization(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      expect(result.rows[0].utilizationPct).toBeNull();
    }
  });

  it("missing rows field defaults to empty array, not unavailable", () => {
    const result = parseUtilization({ fleetId: "demo-rental-carshare" });
    expect(result.state).toBe("data");
    if (result.state === "data") {
      expect(result.rows).toEqual([]);
    }
  });

  it("malformed body (not an object) → UNEXPECTED_SHAPE_REASON", () => {
    const result = parseUtilization("not-an-object");
    expect(result.state).toBe("unavailable");
    if (result.state === "unavailable") {
      expect(result.reason).toBe(UNEXPECTED_SHAPE_REASON);
    }
  });

  it("malformed body (missing fleetId) → UNEXPECTED_SHAPE_REASON", () => {
    const result = parseUtilization({ rows: [] });
    expect(result.state).toBe("unavailable");
    if (result.state === "unavailable") {
      expect(result.reason).toBe(UNEXPECTED_SHAPE_REASON);
    }
  });
});

// ── parseLocations ─────────────────────────────────────────────────────────────

describe("parseLocations", () => {
  it("D6-shaped body → data state with location items", () => {
    const body = {
      fleetId: "demo-rental-carshare",
      locations: [
        {
          locationId: "ORD-AIRPORT",
          name: "Chicago Airport",
          metro: "Chicago",
          district: "district-central",
          locationType: "airport",
          latitude: 41.9742,
          longitude: -87.9073,
          parkingSpaces: 182,
          assignedVehicles: 140,
          createdAt: "2026-10-07T00:00:00Z",
        },
      ],
      cachedAt: null,
    };
    const result = parseLocations(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      expect(result.fleetId).toBe("demo-rental-carshare");
      expect(result.locations).toHaveLength(1);
      expect(result.locations[0].locationId).toBe("ORD-AIRPORT");
      expect(result.locations[0].latitude).toBe(41.9742);
      expect(result.locations[0].assignedVehicles).toBe(140);
      expect(result.cachedAt).toBeNull();
    }
  });

  it("empty locations array → data with 0 items, not unavailable", () => {
    const result = parseLocations({ fleetId: "demo-rental-carshare", locations: [], cachedAt: null });
    expect(result.state).toBe("data");
    if (result.state === "data") {
      expect(result.locations).toHaveLength(0);
    }
  });

  it("malformed body → UNEXPECTED_SHAPE_REASON", () => {
    expect(parseLocations(null).state).toBe("unavailable");
    expect(parseLocations({ fleetId: "x" }).state).toBe("unavailable"); // missing locations
  });
});

// ── parseDemand ────────────────────────────────────────────────────────────────

describe("parseDemand", () => {
  it("D6-shaped data body → data state with rows", () => {
    const body = {
      fleetId: "demo-rental-carshare",
      days: 7,
      runDate: "2026-10-06",
      dataAsOf: "2026-10-06",
      computedAt: "2026-10-07T06:41:00Z",
      cacheAgeHours: 1.2,
      rows: [
        {
          locationId: "ORD-AIRPORT",
          locationName: "Chicago Airport",
          forecastDate: "2026-10-07",
          forecastHours: 112.5,
          pickupHours: 98.0,
          method: "8-week same-weekday mean × 4-week trend, or reservation pickup if higher",
          mape28d: 0.12,
        },
      ],
    };
    const result = parseDemand(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      expect(result.fleetId).toBe("demo-rental-carshare");
      expect(result.days).toBe(7);
      expect(result.rows).toHaveLength(1);
      expect(result.rows[0].forecastHours).toBe(112.5);
      // method is verbatim (spec D6)
      expect(result.rows[0].method).toBe(
        "8-week same-weekday mean × 4-week trend, or reservation pickup if higher",
      );
      expect(result.rows[0].mape28d).toBe(0.12);
    }
  });

  it("mape28d null when NaN in source", () => {
    const body = {
      fleetId: "demo-rental-carshare",
      rows: [{ locationId: "X", forecastDate: "2026-10-07", forecastHours: 50, mape28d: null }],
    };
    const result = parseDemand(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      expect(result.rows[0].mape28d).toBeNull();
    }
  });

  it("unavailable body → unavailable state", () => {
    const result = parseDemand({
      unavailable: true,
      reason: "Cache stale.",
    });
    expect(result.state).toBe("unavailable");
    if (result.state === "unavailable") {
      expect(result.reason).toBe("Cache stale.");
    }
  });

  it("depot_message in demand unavailable body is read", () => {
    const result = parseDemand({ unavailable: true, depot_message: DEPOT_UNAVAILABLE_MESSAGE });
    expect(result.state).toBe("unavailable");
    if (result.state === "unavailable") {
      expect(result.reason).toBe(DEPOT_UNAVAILABLE_MESSAGE);
    }
  });
});

// ── parseGaps ──────────────────────────────────────────────────────────────────

describe("parseGaps", () => {
  it("D6-shaped body → data state with summary and rows", () => {
    const body = {
      fleetId: "demo-rental-carshare",
      horizon: 7,
      dataAsOf: "2026-10-06",
      materialisedOn: "2026-10-06",
      computedAt: "2026-10-07T06:41:00Z",
      cacheAgeHours: 1.2,
      summary: {
        deficitLocations: 3,
        surplusLocations: 9,
        balancedLocations: 48,
        vehiclesShort: 12,
      },
      rows: [
        {
          locationId: "ORD-AIRPORT",
          locationName: "Chicago Airport",
          metro: "Chicago",
          status: "deficit",
          forecastUtilizationPct: 96.2,
          supplyVehicles: 138,
          vehiclesShort: 4,
          vehiclesSpare: 0,
        },
      ],
    };
    const result = parseGaps(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      expect(result.horizon).toBe(7);
      expect(result.summary?.deficitLocations).toBe(3);
      expect(result.summary?.surplusLocations).toBe(9);
      expect(result.rows).toHaveLength(1);
      expect(result.rows[0].status).toBe("deficit");
      expect(result.rows[0].vehiclesShort).toBe(4);
    }
  });

  it("vehiclesSpare stays null when missing, not 0", () => {
    const body = {
      fleetId: "demo-rental-carshare",
      rows: [{ locationId: "X", status: "surplus" }],
    };
    const result = parseGaps(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      expect(result.rows[0].vehiclesSpare).toBeNull();
    }
  });

  it("unavailable body → unavailable state", () => {
    const result = parseGaps({ unavailable: true, reason: "Gaps data not materialised." });
    expect(result.state).toBe("unavailable");
  });
});

// ── parseMoves ─────────────────────────────────────────────────────────────────

describe("parseMoves", () => {
  it("D6-shaped body → data state, null outcome for recent move", () => {
    const body = {
      fleetId: "demo-rental-carshare",
      rows: [
        {
          moveId: "AVX-ACT-abc123",
          fromLocationId: "ORD-AIRPORT",
          toLocationId: "ORD-DOWNTOWN",
          vins: ["MRD-ABC123", "MRD-DEF456"],
          vehiclesRecommended: 4,
          vehiclesApproved: 2,
          effectiveDate: "2026-10-08",
          transferCostUsd: 84.0,
          predictedOnRentHoursGain: 28.0,
          predictedTurnawaysAvoided: 2,
          reviewAvailableOn: "2026-10-15",
          outcome: null,
          decidedByKind: "operator",
          createdAt: "2026-10-07T09:14:00Z",
        },
      ],
      nextToken: null,
    };
    const result = parseMoves(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      expect(result.rows).toHaveLength(1);
      const row = result.rows[0];
      expect(row.outcome).toBeNull();
      expect(row.reviewAvailableOn).toBe("2026-10-15");
      expect(row.transferCostUsd).toBe(84.0);
      expect(row.vins).toEqual(["MRD-ABC123", "MRD-DEF456"]);
      expect(result.nextToken).toBeNull();
    }
  });

  it("D6-shaped body with outcome → outcome fields, not zeros", () => {
    const body = {
      fleetId: "demo-rental-carshare",
      rows: [
        {
          moveId: "AVX-ACT-xyz789",
          fromLocationId: "ORD-AIRPORT",
          toLocationId: "ORD-DOWNTOWN",
          effectiveDate: "2026-10-01",
          outcome: {
            actualOnRentHoursGain: 31.2,
            actualTurnawaysAtDestination: 1,
            sourceActualTurnaways: 0,
            ratioHours: 1.11,
            method: "8-week same-weekday mean × 4-week trend, or reservation pickup if higher",
          },
        },
      ],
      nextToken: null,
    };
    const result = parseMoves(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      const outcome = result.rows[0].outcome;
      expect(outcome).not.toBeNull();
      expect(outcome?.actualOnRentHoursGain).toBe(31.2);
      expect(outcome?.ratioHours).toBe(1.11);
    }
  });

  it("outcomesUnavailable flag propagated; outcomes remain null, not zeros", () => {
    const body = {
      fleetId: "demo-rental-carshare",
      outcomesUnavailable: true,
      rows: [{ moveId: "m1", outcome: null }],
      nextToken: null,
    };
    const result = parseMoves(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      expect((result as { outcomesUnavailable?: boolean }).outcomesUnavailable).toBe(true);
      expect(result.rows[0].outcome).toBeNull();
    }
  });

  it("malformed body → UNEXPECTED_SHAPE_REASON", () => {
    expect(parseMoves([]).state).toBe("unavailable");
    expect(parseMoves({ unavailable: false }).state).toBe("unavailable"); // missing fleetId
  });

  it("c-W3: outcome uses backend field names actualTurnawaysAtDestination and sourceActualTurnaways", () => {
    // Backend sends actualTurnawaysAtDestination / sourceActualTurnaways (moves.py:356).
    // The old code read actualTurnaways, which is never sent → always null.
    const body = {
      fleetId: "demo-rental-carshare",
      rows: [
        {
          moveId: "AVX-ACT-xyz789",
          fromLocationId: "ORD-AIRPORT",
          toLocationId: "ORD-DOWNTOWN",
          effectiveDate: "2026-10-01",
          outcome: {
            actualOnRentHoursGain: 31.2,
            actualTurnawaysAtDestination: 2,
            sourceActualTurnaways: 1,
            ratioHours: 1.11,
            method: "8-week same-weekday mean × 4-week trend, or reservation pickup if higher",
          },
        },
      ],
      nextToken: null,
    };
    const result = parseMoves(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      const outcome = result.rows[0].outcome;
      expect(outcome).not.toBeNull();
      // These must not be null — they would be null if the old field name was kept.
      expect(outcome?.actualTurnawaysAtDestination).toBe(2);
      expect(outcome?.sourceActualTurnaways).toBe(1);
    }
  });

  it("c-W3: parseMoveRow does not invent fromLocationName / toLocationName", () => {
    // Backend never sends these fields (moves.py:243-262).
    const body = {
      fleetId: "fleet-a",
      rows: [
        {
          moveId: "AVX-ACT-abc",
          fromLocationId: "LOC-1",
          toLocationId: "LOC-2",
          vins: [],
          outcome: null,
        },
      ],
      nextToken: null,
    };
    const result = parseMoves(body);
    expect(result.state).toBe("data");
    if (result.state === "data") {
      const row = result.rows[0];
      // The MoveRow type must not have name fields that silently fall back to ids.
      expect(row.fromLocationId).toBe("LOC-1");
      expect(row.toLocationId).toBe("LOC-2");
      // Confirm the interface no longer carries invented name fields.
      expect("fromLocationName" in row).toBe(false);
      expect("toLocationName" in row).toBe(false);
    }
  });
});

// ── depot_message is shown directly from the API (G9-D4) ──────────────────────
// G9-D4 backend (cms-backend-notes.md Item 1): removed DEPOT_MESSAGE
// ("Unavailable until trip history arrives"); depot_response() now carries
// route-specific sentences:
//   /demand and /gaps: "Demand forecasts and moves apply to rental and car-share fleets."
//   /utilization (neither kind): "Fleet utilization applies to rental, car-share and depot fleets."
// The screen shows the API's own sentence directly.
// Depot-typed fleets (delivery/field/public) get data with basis:"trips" — not unavailable.

/** The API's new /demand and /gaps depot_message (G9-D4). */
const DEMAND_DEPOT_MSG = "Demand forecasts and moves apply to rental and car-share fleets.";
/** The API's new /utilization neither-kind depot_message (G9-D4). */
const UTIL_NEITHER_MSG = "Fleet utilization applies to rental, car-share and depot fleets.";

describe("depot_message is shown directly from the API (G9-D4)", () => {
  it("CATCHES-depot_message-mapping-mutant: parseDemand shows the API's demand sentence directly", () => {
    const result = parseDemand({ unavailable: true, depot_message: DEMAND_DEPOT_MSG });
    expect(result.state).toBe("unavailable");
    if (result.state === "unavailable") {
      expect(result.reason).toBe(DEMAND_DEPOT_MSG);
      expect(result.reason).toContain("Demand forecasts");
    }
  });

  it("parseGaps shows the API's demand sentence directly for a non-rental fleet", () => {
    const result = parseGaps({ unavailable: true, depot_message: DEMAND_DEPOT_MSG });
    expect(result.state).toBe("unavailable");
    if (result.state === "unavailable") {
      expect(result.reason).toBe(DEMAND_DEPOT_MSG);
    }
  });

  it("parseUtilization shows the neither-kind sentence directly when that is what the API sends", () => {
    const result = parseUtilization({ unavailable: true, depot_message: UTIL_NEITHER_MSG });
    expect(result.state).toBe("unavailable");
    if (result.state === "unavailable") {
      expect(result.reason).toBe(UTIL_NEITHER_MSG);
    }
  });

  it("CATCHES-depot-basis-mismatch-mutant: DEPOT_UNAVAILABLE_MESSAGE is the demand/gaps sentence, not UTILIZATION_APPLIES_TO", () => {
    // Mutation: swapping DEPOT_UNAVAILABLE_MESSAGE and UTILIZATION_APPLIES_TO.
    // Caught by checking they differ and that DEPOT_UNAVAILABLE_MESSAGE contains 'Demand forecasts'.
    expect(DEPOT_UNAVAILABLE_MESSAGE).toBe(DEMAND_DEPOT_MSG);
    expect(DEPOT_UNAVAILABLE_MESSAGE).toContain("Demand forecasts");
    // After G9-D4 both items land, the two constants are different strings.
    expect(DEPOT_UNAVAILABLE_MESSAGE).not.toBe(UTILIZATION_APPLIES_TO);
  });

  it("the two depot messages are distinct strings", () => {
    expect(UTIL_NEITHER_MSG).not.toBe(DEMAND_DEPOT_MSG);
  });
});

// ── /locations rebalancing flag (issue 2026-10-21-vehicle-page-location-block) ──
// The vehicle page shows move history only when the route says rebalancing applies.

describe("parseLocations: the rebalancing flag is true only for a literal true", () => {
  const body = (rebalancing: unknown) => ({ fleetId: "f", locations: [], cachedAt: null, rebalancing });
  it("true → true", () => {
    const r = parseLocations(body(true));
    expect(r.state === "data" && r.rebalancing).toBe(true);
  });
  it.each([[false], ["true"], [1], [null], [undefined], [{}]])("%j → false", (v) => {
    const r = parseLocations(body(v));
    expect(r.state).toBe("data");
    expect(r.state === "data" && r.rebalancing).toBe(false);
  });
  it("an absent flag → false", () => {
    const r = parseLocations({ fleetId: "f", locations: [], cachedAt: null });
    expect(r.state === "data" && r.rebalancing).toBe(false);
  });
});
