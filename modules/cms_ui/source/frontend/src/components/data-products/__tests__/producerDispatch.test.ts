// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The Data Products demo keys its stubbed catalogs, vehicle offers and fleet pool on the producer
// name (issue 2026-12-08-carmaker-names-in-ui-copy renamed Ford -> Halcyon, Tesla -> Larkspur).
// A typo in one switch key (`case 'Halycon':`) empties that producer's signal picker with every
// rendered-text test still green, so this pins each lookup for every producer the mock data names.

import { describe, expect, it } from "vitest";

import { CATALOG_PRODUCTS, MOCK_SUBSCRIPTIONS, getFleetVehiclePool, getFleetVehiclesEligibleFor, getProducerVehicleOffer } from "../mockData";
import {
  GENERIC_PRODUCER_EVENTS,
  GENERIC_PRODUCER_SIGNALS,
  getProducerEvents,
  getProducerEventsOrGeneric,
  getProducerSignals,
  getProducerSignalsOrGeneric,
  isProducerStubbed,
} from "../signalMapping";

const PRODUCERS = [...new Set([...CATALOG_PRODUCTS, ...MOCK_SUBSCRIPTIONS].map((x) => x.producer))].sort();

describe("producer-keyed demo lookups", () => {
  it("the mock data names exactly the three demo producers", () => {
    expect(PRODUCERS).toEqual(["Halcyon", "Larkspur", "Meridian"]);
  });

  it.each(PRODUCERS)("%s has its own stubbed signal and event catalog", (p) => {
    expect(isProducerStubbed(p)).toBe(true);
    expect(getProducerSignals(p).length).toBeGreaterThan(0);
    expect(getProducerEvents(p).length).toBeGreaterThan(0);
    expect(getProducerSignalsOrGeneric(p)).not.toBe(GENERIC_PRODUCER_SIGNALS);
    expect(getProducerEventsOrGeneric(p)).not.toBe(GENERIC_PRODUCER_EVENTS);
  });

  it.each(PRODUCERS)("%s offers producer-side vehicles that aren't in the CMS fleet, and has eligible fleet cars", (p) => {
    const poolVins = new Set(getFleetVehiclePool().map((v) => v.vin));
    expect(getProducerVehicleOffer(p).filter((o) => !poolVins.has(o.vin)).length).toBeGreaterThan(0);
    expect(getFleetVehiclesEligibleFor(p).length).toBeGreaterThan(0);
  });

  it("every fleet car's compatible producer is one of the demo producers", () => {
    const named = new Set(getFleetVehiclePool().flatMap((v) => v.compatibleProducers));
    expect([...named].filter((p) => !PRODUCERS.includes(p))).toEqual([]);
  });

  it("the old producer keys are gone from every lookup", () => {
    for (const old of ["Ford", "Tesla"]) {
      expect(isProducerStubbed(old)).toBe(false);
      expect(getProducerSignals(old)).toEqual([]);
      expect(getProducerEvents(old)).toEqual([]);
      expect(getFleetVehiclesEligibleFor(old)).toEqual([]);
    }
  });
});
