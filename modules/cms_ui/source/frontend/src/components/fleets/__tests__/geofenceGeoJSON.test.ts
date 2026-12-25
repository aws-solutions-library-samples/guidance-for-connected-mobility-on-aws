// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Fleet Map fence drawing: circles and polygons as GeoJSON (spec 2026-12-12-geofencing D2, D12; T2.5 red tests,
 * built in T4.2).
 *
 * maplibre-gl doesn't load in jsdom, so, as with `geofenceList.ts`, the GeoJSON is built by pure functions tested
 * here, plus source guards that the map uses them. Today the map builds circle rings inline
 * (`geofenceToGeoJSON` in FleetVehicleMapView.tsx) and has no polygon support.
 *
 * Expected module (does not exist yet):
 *   src/components/fleets/vehicle-map/geofenceGeoJSON.ts
 *     export interface GeofenceRow {
 *       geofenceId: string; name?: string; active?: boolean;
 *       shape?: 'circle' | 'polygon';          // absent on schema 1 rows = circle (D10 migration sets it)
 *       centerLat?: number | string; centerLng?: number | string; radiusKm?: number | string;
 *       polygon?: Array<[number, number]>;     // [lat, lng] (D2), closed implicitly
 *     }
 *     export function geofenceToFeature(gf: GeofenceRow): GeoJSON.Feature<GeoJSON.Polygon> | null;
 *       // null for a row it can't draw (never throws)
 *     export function geofencesToFeatureCollection(rows: GeofenceRow[]): GeoJSON.FeatureCollection<GeoJSON.Polygon>;
 *       // drops inactive (active === false) and undrawable rows
 *   Feature properties: { id: geofenceId, name, shape }.
 *   GeoJSON positions are [lng, lat]; rings are closed (first position repeated last).
 */

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, it, expect } from 'vitest';
import { geofenceToFeature, geofencesToFeatureCollection } from '../vehicle-map/geofenceGeoJSON';

const src = readFileSync(resolve(__dirname, '../vehicle-map/FleetVehicleMapView.tsx'), 'utf8');

function haversineKm(lat1: number, lng1: number, lat2: number, lng2: number): number {
  const R = 6371;
  const toRad = (d: number) => (d * Math.PI) / 180;
  const dLat = toRad(lat2 - lat1);
  const dLng = toRad(lng2 - lng1);
  const a = Math.sin(dLat / 2) ** 2 + Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLng / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(a));
}

const TRIANGLE: Array<[number, number]> = [
  [47.6, -122.3],
  [47.61, -122.3],
  [47.605, -122.29],
];

describe('geofenceToFeature: polygons', () => {
  it('draws a polygon fence as a closed ring in [lng, lat] order', () => {
    const f = geofenceToFeature({ geofenceId: 'gf-0123456789ab', name: 'Yard South', shape: 'polygon', polygon: TRIANGLE });
    expect(f).not.toBeNull();
    expect(f!.type).toBe('Feature');
    expect(f!.geometry.type).toBe('Polygon');
    expect(f!.geometry.coordinates).toEqual([
      [
        [-122.3, 47.6],
        [-122.3, 47.61],
        [-122.29, 47.605],
        [-122.3, 47.6],
      ],
    ]);
    expect(f!.properties).toMatchObject({ id: 'gf-0123456789ab', name: 'Yard South', shape: 'polygon' });
  });

  it('does not repeat the closing vertex when the row is already closed', () => {
    const closed = [...TRIANGLE, TRIANGLE[0]];
    const f = geofenceToFeature({ geofenceId: 'gf-1', shape: 'polygon', polygon: closed });
    expect(f!.geometry.coordinates[0]).toHaveLength(4);
  });

  it('returns null for a polygon it cannot draw (under 3 vertices, non-finite, missing)', () => {
    expect(geofenceToFeature({ geofenceId: 'gf-1', shape: 'polygon', polygon: TRIANGLE.slice(0, 2) })).toBeNull();
    expect(geofenceToFeature({ geofenceId: 'gf-1', shape: 'polygon', polygon: [[47.6, Number.NaN], ...TRIANGLE.slice(1)] }))
      .toBeNull();
    expect(geofenceToFeature({ geofenceId: 'gf-1', shape: 'polygon' })).toBeNull();
  });
});

describe('geofenceToFeature: circles', () => {
  it('draws a circle as a closed ring whose points lie on the radius', () => {
    const f = geofenceToFeature({ geofenceId: 'gf-c', name: 'Depot', shape: 'circle', centerLat: 47.6, centerLng: -122.3, radiusKm: 1 });
    expect(f).not.toBeNull();
    const ring = f!.geometry.coordinates[0];
    expect(ring.length).toBeGreaterThanOrEqual(33);
    expect(ring[0]).toEqual(ring[ring.length - 1]);
    for (const [lng, lat] of ring) {
      expect(haversineKm(47.6, -122.3, lat, lng)).toBeGreaterThan(0.97);
      expect(haversineKm(47.6, -122.3, lat, lng)).toBeLessThan(1.03);
    }
    expect(f!.properties).toMatchObject({ id: 'gf-c', name: 'Depot', shape: 'circle' });
  });

  it('a schema 1 row (no shape, numbers as strings) is a circle', () => {
    const f = geofenceToFeature({ geofenceId: 'gf-old', centerLat: '47.6', centerLng: '-122.3', radiusKm: '1.609' });
    expect(f).not.toBeNull();
    expect(f!.properties).toMatchObject({ shape: 'circle' });
    const [lng, lat] = f!.geometry.coordinates[0][0];
    expect(haversineKm(47.6, -122.3, lat, lng)).toBeCloseTo(1.609, 1);
  });

  it('returns null for a circle with a non-finite center or radius', () => {
    expect(geofenceToFeature({ geofenceId: 'gf-1', shape: 'circle', centerLat: 'x', centerLng: -122.3, radiusKm: 1 })).toBeNull();
    expect(geofenceToFeature({ geofenceId: 'gf-1', shape: 'circle', centerLat: 47.6, centerLng: -122.3 })).toBeNull();
  });
});

describe('geofencesToFeatureCollection', () => {
  it('keeps active circles and polygons, drops inactive and undrawable rows', () => {
    const fc = geofencesToFeatureCollection([
      { geofenceId: 'gf-c', shape: 'circle', centerLat: 47.6, centerLng: -122.3, radiusKm: 1 },
      { geofenceId: 'gf-p', shape: 'polygon', polygon: TRIANGLE },
      { geofenceId: 'gf-off', shape: 'polygon', polygon: TRIANGLE, active: false },
      { geofenceId: 'gf-bad', shape: 'polygon', polygon: TRIANGLE.slice(0, 1) },
    ]);
    expect(fc.type).toBe('FeatureCollection');
    expect(fc.features.map((f) => f.properties?.id)).toEqual(['gf-c', 'gf-p']);
  });

  it('an empty list is an empty collection', () => {
    expect(geofencesToFeatureCollection([])).toEqual({ type: 'FeatureCollection', features: [] });
  });
});

describe('FleetVehicleMapView fence drawing (source guards)', () => {
  it('builds the fence layer through geofencesToFeatureCollection', () => {
    expect(src).toMatch(/from '\.\/geofenceGeoJSON'/);
    expect(src).toMatch(/geofencesToFeatureCollection\(geofences\)/);
  });
  it('no longer builds circle rings inline', () => {
    expect(src).not.toMatch(/const geofenceToGeoJSON = /);
  });
});
