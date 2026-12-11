// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Source-text guards for VehicleMapView.tsx (M7 sentinel).
 *
 * Rendering VehicleMapView needs maplibre-gl which is not available in jsdom,
 * so these guards operate on the source file directly.  They fail on any
 * edit that:
 *   - injects Math.random data (the old V16 pattern), or
 *   - rebuilds fleet_name from the id string (`` `Fleet ${...}` ``), or
 *   - spreads the transformMapVehicle result into an override object.
 *
 * M7 mutant: keeps the transformMapVehicle call but overrides its result with
 *   fleet_name: `Fleet ${id}` and in_trip: Math.random() > 0.7
 * Checks 1 and 2 catch M7 directly; check 3 catches a spread-override variant.
 */

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const src = readFileSync(
  resolve(__dirname, '../components/VehicleMapView.tsx'),
  'utf8',
);

describe('VehicleMapView source guards (M7 sentinel)', () => {
  it('does not contain Math.random', () => {
    expect(src).not.toMatch(/Math\.random/);
  });

  it('does not build fleet name from the id string', () => {
    // `` `Fleet ${...}` `` was the V16 bug; transformMapVehicle supplies fleet_name from the server.
    expect(src).not.toMatch(/`Fleet \$\{/);
  });

  it('passes each fetched entry through transformMapVehicle unchanged (no spread override)', () => {
    // transform must be called
    expect(src).toMatch(/transformMapVehicle\(/);
    // result must not be spread-overridden inline: { ...transformMapVehicle(...), ... }
    expect(src).not.toMatch(/\.\.\.\s*transformMapVehicle\(/);
    // result must not be stored then spread-overridden: { ...tv, fleet_name: or { ...tv, in_trip:
    expect(src).not.toMatch(/\.\.\.[a-zA-Z_]\w*\s*,\s*(fleet_name|in_trip)\s*:/);
  });
});
