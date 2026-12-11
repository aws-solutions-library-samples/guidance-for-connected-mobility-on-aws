// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Source-text guards for FleetVehicleMapView.tsx (W5).
 *
 * FleetVehicleMapView is the nav "Fleet Map" page.  Before this fix it built
 * fleet_name from the id string and set speed, fuel_level, driver_score,
 * maintenance_status and in_trip from Math.random() — the same V16 defect as
 * VehicleMapView, plus mock readings that violated § D6.  Rendering needs
 * maplibre-gl (not available in jsdom), so guards are source-based.
 *
 * The W4 fix moves the entry builder into buildFleetMapEntry (./fleetMapEntry.ts)
 * and tests fleet_name / in_trip directly on the contract fixture (catches M13).
 */

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, it, expect } from 'vitest';
import { buildFleetMapEntry } from '../vehicle-map/fleetMapEntry';
import fixture from '../../vehicles/__fixtures__/vehicle-contract-5.1.json';

const src = readFileSync(
  resolve(__dirname, '../vehicle-map/FleetVehicleMapView.tsx'),
  'utf8',
);

const mapVehicles = (fixture as any).map.vehicles as Record<string, unknown>[];

describe('FleetVehicleMapView source guards (W5)', () => {
  it('does not contain Math.random (no mock speed / fuel / driver / maintenance)', () => {
    expect(src).not.toMatch(/Math\.random/);
  });

  it('does not build fleet name from the id string', () => {
    // `` `Fleet ${...}` `` was the V16 bug; buildFleetMapEntry supplies fleet_name.
    expect(src).not.toMatch(/`Fleet \$\{/);
  });

  it('uses buildFleetMapEntry for fleet name and in-trip', () => {
    expect(src).toMatch(/buildFleetMapEntry\(/);
  });

  it('does not spread-override buildFleetMapEntry result (no spread override, N3 sentinel)', () => {
    // N3 mutant: return e && { ...e, fleet_name: 'Fleet ' + e.fleet_id.replace('FLEET-', '') }
    // Catches the inline spread-then-override pattern.
    expect(src).not.toMatch(/\.\.\.[a-zA-Z_]\w*\s*,\s*(fleet_name|in_trip)\s*:/);
  });
});

describe('buildFleetMapEntry — from contract fixture (M13 sentinel)', () => {
  it('uses fleet_name from server data (Map Fleet)', () => {
    // fixture map.vehicles[0]: fleetName: "Map Fleet"
    // M13 sets fleet_name: "Fleet " + id.replace("FLEET-","") = "Fleet MAP" — caught here.
    const result = buildFleetMapEntry(mapVehicles[0]);
    expect(result).not.toBeNull();
    expect(result!.fleet_name).toBe('Map Fleet');
  });

  it('reads in_trip=true from server (first map vehicle)', () => {
    // fixture map.vehicles[0]: inTrip: true
    const result = buildFleetMapEntry(mapVehicles[0]);
    expect(result!.in_trip).toBe(true);
  });

  it('reads in_trip=false from server (second map vehicle)', () => {
    // fixture map.vehicles[1]: inTrip: false
    const result = buildFleetMapEntry(mapVehicles[1]);
    expect(result).not.toBeNull();
    expect(result!.in_trip).toBe(false);
  });
});
