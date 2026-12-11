// SPDX-License-Identifier: Apache-2.0
/**
 * transformMapVehicle: in-trip and fleet name come from server data;
 * Math.random() is never used. fleet name falls back to fleet id, not
 * an invented label. Tests render from the 5.1 contract fixture.
 */
import { describe, it, expect } from "vitest";
import { transformMapVehicle } from "../components/vehicleMapTransform";
import fixture from "../../__fixtures__/vehicle-contract-5.1.json";

const mapVehicles = (fixture as any).map.vehicles as Record<string, unknown>[];

describe("transformMapVehicle — from contract fixture", () => {
  it("reads inTrip=true from the server, never from Math.random()", () => {
    // fixture map.vehicles[0]: inTrip: true
    const result = transformMapVehicle(mapVehicles[0]);
    expect(result).not.toBeNull();
    expect(result!.in_trip).toBe(true);
  });

  it("reads inTrip=false from the server", () => {
    // fixture map.vehicles[1]: inTrip: false
    const result = transformMapVehicle(mapVehicles[1]);
    expect(result).not.toBeNull();
    expect(result!.in_trip).toBe(false);
  });

  it("uses fleetName from server data", () => {
    // fixture: fleetName: "Map Fleet"
    const result = transformMapVehicle(mapVehicles[0]);
    expect(result!.fleet_name).toBe("Map Fleet");
  });

  it("falls back to fleetId when fleetName is absent, never an invented label", () => {
    const noName = { ...mapVehicles[0] };
    delete (noName as any).fleetName;
    const result = transformMapVehicle(noName);
    // fleetId is "FLEET-MAP" — must not be "Fleet MAP" or "Fleet Unknown"
    expect(result!.fleet_name).toBe("FLEET-MAP");
  });

  it("returns null for invalid coordinates", () => {
    expect(transformMapVehicle({ vehicleId: "X", lat: "NaN", lng: "0" })).toBeNull();
  });
});
