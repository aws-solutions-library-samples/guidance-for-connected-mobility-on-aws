// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Fence rows as GeoJSON for the Fleet Map (spec 2026-12-12-geofencing D2, D12). Circles become a ring of points on
 * the radius; polygons a closed ring. Positions are [lng, lat]. Pure, so it tests without maplibre.
 */

import type { Feature, FeatureCollection, Polygon } from 'geojson';

export interface GeofenceRow {
  geofenceId: string;
  name?: string;
  active?: boolean;
  /** Absent on schema 1 rows: a circle. */
  shape?: 'circle' | 'polygon';
  centerLat?: number | string;
  centerLng?: number | string;
  radiusKm?: number | string;
  /** [lat, lng] vertices, closed implicitly. */
  polygon?: Array<[number, number]>;
}

export interface GeofenceFeatureProps {
  id: string;
  name: string;
  shape: 'circle' | 'polygon';
}

const EARTH_RADIUS_KM = 6371;
const CIRCLE_STEPS = 64;

const num = (v: unknown): number => (typeof v === 'number' ? v : typeof v === 'string' && v.trim() !== '' ? Number(v) : NaN);

function circleRing(lat: number, lng: number, radiusKm: number): Array<[number, number]> {
  const rad = Math.PI / 180;
  const d = radiusKm / EARTH_RADIUS_KM;
  const lat1 = lat * rad;
  const lng1 = lng * rad;
  const ring: Array<[number, number]> = [];
  for (let i = 0; i < CIRCLE_STEPS; i++) {
    const brg = (i / CIRCLE_STEPS) * 2 * Math.PI;
    const lat2 = Math.asin(Math.sin(lat1) * Math.cos(d) + Math.cos(lat1) * Math.sin(d) * Math.cos(brg));
    const lng2 = lng1 + Math.atan2(Math.sin(brg) * Math.sin(d) * Math.cos(lat1), Math.cos(d) - Math.sin(lat1) * Math.sin(lat2));
    ring.push([lng2 / rad, lat2 / rad]);
  }
  ring.push([ring[0][0], ring[0][1]]);
  return ring;
}

function polygonRing(vertices: unknown): Array<[number, number]> | null {
  if (!Array.isArray(vertices)) return null;
  const ring: Array<[number, number]> = [];
  for (const v of vertices) {
    if (!Array.isArray(v) || v.length !== 2) return null;
    const lat = num(v[0]);
    const lng = num(v[1]);
    if (!Number.isFinite(lat) || !Number.isFinite(lng)) return null;
    ring.push([lng, lat]);
  }
  if (ring.length > 1 && ring[0][0] === ring[ring.length - 1][0] && ring[0][1] === ring[ring.length - 1][1]) ring.pop();
  if (ring.length < 3) return null;
  ring.push([ring[0][0], ring[0][1]]);
  return ring;
}

/** One fence as a Polygon feature, or null when the row can't be drawn. Never throws. */
export function geofenceToFeature(gf: GeofenceRow): Feature<Polygon, GeofenceFeatureProps> | null {
  if (!gf || typeof gf !== 'object') return null;
  const shape: 'circle' | 'polygon' = gf.shape === 'polygon' ? 'polygon' : 'circle';
  let ring: Array<[number, number]> | null;
  if (shape === 'polygon') {
    ring = polygonRing(gf.polygon);
  } else {
    const lat = num(gf.centerLat);
    const lng = num(gf.centerLng);
    const r = num(gf.radiusKm);
    ring = Number.isFinite(lat) && Number.isFinite(lng) && Number.isFinite(r) && r > 0 ? circleRing(lat, lng, r) : null;
  }
  if (!ring) return null;
  return {
    type: 'Feature',
    properties: { id: gf.geofenceId, name: gf.name ?? '', shape },
    geometry: { type: 'Polygon', coordinates: [ring] },
  };
}

/** Active, drawable fences as a FeatureCollection. */
export function geofencesToFeatureCollection(rows: GeofenceRow[]): FeatureCollection<Polygon, GeofenceFeatureProps> {
  const features: Array<Feature<Polygon, GeofenceFeatureProps>> = [];
  for (const row of Array.isArray(rows) ? rows : []) {
    if (!row || row.active === false) continue;
    const f = geofenceToFeature(row);
    if (f) features.push(f);
  }
  return { type: 'FeatureCollection', features };
}

/** A point to put a fence's marker on: the circle center, or the polygon's vertex average. Null if undrawable. */
export function geofenceAnchor(gf: GeofenceRow): { lat: number; lng: number } | null {
  const f = geofenceToFeature(gf);
  if (!f) return null;
  if (f.properties.shape === 'circle') return { lat: num(gf.centerLat), lng: num(gf.centerLng) };
  const ring = f.geometry.coordinates[0].slice(0, -1);
  const lng = ring.reduce((s, p) => s + p[0], 0) / ring.length;
  const lat = ring.reduce((s, p) => s + p[1], 0) / ring.length;
  return { lat, lng };
}
