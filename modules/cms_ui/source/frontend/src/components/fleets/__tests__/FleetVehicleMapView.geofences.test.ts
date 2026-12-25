// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Fleet Map fence list (spec 2026-12-12-geofencing T1.3; issues/2026-12-12-fleet-map-all-fences-read/).
 *
 * The map listed fences from `GET /api/geofences/ALL`: admins got only `ALL` rows, operators 404.
 * It now calls `GET /api/geofences[?fleetId=]`, and only admins see "Set Geofence" (it always
 * creates an `ALL` fence). Rendering needs maplibre-gl (not in jsdom), so the URL and the role
 * rule are pure functions tested here, plus source guards that the map uses them.
 *
 * Mutations (mutation-record-g1.md): map fetches `/api/geofences/ALL` again -> "does not list
 * from /ALL" fails; drop the `canDrawGeofence &&` guard on the toggle -> "toggle is gated" fails;
 * `canDrawFleetWideGeofence` returns true for operators -> "operators may not draw" fails; restore the
 * `Geofence at <lat>, <lng>` name default -> "requires a typed name" fails (review g4 ui W3).
 */

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, it, expect } from 'vitest';
import { geofenceListUrl, canDrawFleetWideGeofence } from '../vehicle-map/geofenceList';

const src = readFileSync(resolve(__dirname, '../vehicle-map/FleetVehicleMapView.tsx'), 'utf8');
const BASE = 'https://cmd.example.invalid/prod';

describe('geofenceListUrl', () => {
  it('lists every fleet the caller may see when no fleet is picked', () => {
    expect(geofenceListUrl(BASE, '')).toBe('https://cmd.example.invalid/prod/api/geofences');
    expect(geofenceListUrl(BASE, undefined)).toBe('https://cmd.example.invalid/prod/api/geofences');
    expect(geofenceListUrl(BASE, 'all')).toBe('https://cmd.example.invalid/prod/api/geofences');
    expect(geofenceListUrl(BASE, '__all__')).toBe('https://cmd.example.invalid/prod/api/geofences');
  });

  it('narrows to the picked fleet, URL-encoded', () => {
    expect(geofenceListUrl(BASE, 'demo-field-service'))
      .toBe('https://cmd.example.invalid/prod/api/geofences?fleetId=demo-field-service');
    expect(geofenceListUrl(BASE, 'a b&c'))
      .toBe('https://cmd.example.invalid/prod/api/geofences?fleetId=a%20b%26c');
  });

  it('copes with a trailing slash on the base', () => {
    expect(geofenceListUrl(`${BASE}/`, 'f1')).toBe('https://cmd.example.invalid/prod/api/geofences?fleetId=f1');
  });
});

describe('canDrawFleetWideGeofence', () => {
  it('admins may draw', () => {
    expect(canDrawFleetWideGeofence({ isAdmin: true })).toBe(true);
  });
  it('operators may not draw (the API refuses ALL fences for them)', () => {
    expect(canDrawFleetWideGeofence({ isAdmin: false })).toBe(false);
  });
});

describe('FleetVehicleMapView fence wiring (source guards)', () => {
  it('does not list from /api/geofences/ALL', () => {
    expect(src).not.toMatch(/api\/geofences\/ALL/);
  });
  it('lists through geofenceListUrl with the fleet filter, and refetches when it changes', () => {
    expect(src).toMatch(/fetch\(geofenceListUrl\(CMD_API\(\), selectedFleet\)\)/);
    expect(src).toMatch(/useEffect\(\(\) => \{ fetchGeofences\(\); \}, \[selectedFleet\]\);/);
  });
  it('toggle is gated on canDrawGeofence', () => {
    expect(src).toMatch(/\{canDrawGeofence && \(\s*<Toggle checked=\{geofenceMode\}/);
    expect(src).toMatch(/\{canDrawGeofence && geofenceMode && \(/);
    expect(src).toMatch(/const canDrawGeofence = canDrawFleetWideGeofence\(useUserRole\(\)\);/);
  });
  it('"Set Geofence" requires a typed name: no coordinate default, toggle disabled until the trimmed name is set', () => {
    // A fence name reaches episodes and the UIs that list them, so coordinates must never be the name (S18).
    expect(src).not.toMatch(/Geofence at/);
    expect(src).not.toMatch(/name:\s*geofenceName\s*\|\|/);
    expect(src).not.toMatch(/toFixed\(4\)/);
    expect(src).toMatch(/<Toggle checked=\{geofenceMode\}\s*disabled=\{!geofenceName\.trim\(\)\}/);
    expect(src).toMatch(/const name = geofenceName\.trim\(\);\s*if \(!name\) return;/);
    expect(src).toMatch(/body: JSON\.stringify\(\{\s*vehicleId: geofenceVehicle,\s*name,\s*centerLat/);
  });
});
