// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Fence editor inline validation (spec 2026-12-12-geofencing D2, D3, D11, D12; T2.5 red tests, built in T4.2).
 *
 * The editor (`FenceEditor.tsx`, fleet map side panel) shows these errors inline; the commands API (T3.5,
 * `geofence_validation.py`) enforces the same rules on write. This module is pure so it tests without maplibre.
 *
 * Expected module (does not exist yet):
 *   src/components/fleets/vehicle-map/fenceValidation.ts
 *     export type FenceRuleType = 'enter' | 'exit' | 'dwell' | 'speed' | 'arrival';
 *     export interface ActiveHours { days: string[]; start: string; end: string }   // 'MON'..'SUN', 'HH:MM'
 *     export interface FenceRuleDraft {
 *       type: FenceRuleType | string;
 *       minutes?: number;          // dwell, 5-1440
 *       limit_kph?: number;        // speed, 5-130 (the editor converts mph before validating)
 *       active_hours?: ActiveHours;
 *       days?: string[]; start?: string; end?: string;   // arrival window, <= 12 h, vehicle scope only
 *     }
 *     export interface FenceDraft {
 *       name: string;
 *       scope: 'fleet' | 'vehicle' | string;   // the editor offers fleet or one car; 'all' is refused
 *       fleetId?: string; vehicleId?: string;
 *       kind?: string;                         // 'home' is owner-route only (D11), refused here
 *       shape: 'circle' | 'polygon' | string;
 *       centerLat?: number; centerLng?: number; radiusKm?: number;
 *       polygon?: Array<[number, number]>;     // [lat, lng], closed implicitly
 *       timezone?: string;                     // IANA; required when any rule has active_hours or is arrival
 *       rules: FenceRuleDraft[];
 *     }
 *     export type FenceValidationErrors = Record<string, string>;   // field -> message; {} means valid
 *     export function validateFence(draft: FenceDraft): FenceValidationErrors;
 *   Error keys: 'name', 'scope', 'kind', 'shape', 'center', 'radiusKm', 'polygon', 'timezone', 'rules',
 *   and 'rules.<index>' for one rule's problem.
 *
 * Bounds are literals here (tasks.md global constraint).
 */

import { describe, it, expect } from 'vitest';
import { validateFence } from '../vehicle-map/fenceValidation';

const LAT = 47.6;
const LNG = -122.3;
const KM_PER_DEG_LAT = 111.32;

function circle(overrides: Record<string, unknown> = {}) {
  return {
    name: 'Depot North',
    scope: 'fleet',
    fleetId: 'demo-field-service',
    shape: 'circle',
    centerLat: LAT,
    centerLng: LNG,
    radiusKm: 1,
    rules: [{ type: 'exit' }],
    ...overrides,
  };
}

/** A square of `sideKm` per side, as [lat, lng] vertices. */
function square(sideKm: number): Array<[number, number]> {
  const dLat = sideKm / KM_PER_DEG_LAT;
  const dLng = sideKm / (KM_PER_DEG_LAT * Math.cos((LAT * Math.PI) / 180));
  return [
    [LAT, LNG],
    [LAT + dLat, LNG],
    [LAT + dLat, LNG + dLng],
    [LAT, LNG + dLng],
  ];
}

/** A regular n-gon of radius `rKm`, as [lat, lng] vertices (distinct, simple). */
function ngon(n: number, rKm: number): Array<[number, number]> {
  const out: Array<[number, number]> = [];
  for (let i = 0; i < n; i++) {
    const a = (i / n) * 2 * Math.PI;
    out.push([
      LAT + (rKm / KM_PER_DEG_LAT) * Math.cos(a),
      LNG + (rKm / (KM_PER_DEG_LAT * Math.cos((LAT * Math.PI) / 180))) * Math.sin(a),
    ]);
  }
  return out;
}

function polygon(vertices: Array<[number, number]>, overrides: Record<string, unknown> = {}) {
  return {
    name: 'Yard South',
    scope: 'fleet',
    fleetId: 'demo-field-service',
    shape: 'polygon',
    polygon: vertices,
    rules: [{ type: 'enter' }],
    ...overrides,
  };
}

const keys = (d: unknown) => Object.keys(validateFence(d as Parameters<typeof validateFence>[0]));
const valid = (d: unknown) => expect(validateFence(d as Parameters<typeof validateFence>[0])).toEqual({});
const ruleError = (d: unknown) => expect(keys(d).some((k) => k === 'rules' || k.startsWith('rules.'))).toBe(true);

describe('validateFence: baseline', () => {
  it('a 1 km fleet circle with an exit rule is valid', () => valid(circle()));
  it('a 1 km square polygon is valid', () => valid(polygon(square(1))));
  it('a one-car fence is valid', () => valid(circle({ scope: 'vehicle', fleetId: undefined, vehicleId: 'MRDN0000001000031' })));
});

describe('validateFence: shape', () => {
  it('refuses an unknown shape', () => expect(keys(circle({ shape: 'hexagon' }))).toContain('shape'));
  it('refuses a missing shape', () => expect(keys(circle({ shape: undefined }))).toContain('shape'));
});

describe('validateFence: circle bounds (radius 0.05-100 km)', () => {
  it('accepts 0.05 km and 100 km', () => {
    valid(circle({ radiusKm: 0.05 }));
    valid(circle({ radiusKm: 100 }));
  });
  it('refuses 0.049 km, 100.1 km, 0, negative, NaN', () => {
    for (const r of [0.049, 100.1, 0, -1, Number.NaN]) {
      expect(keys(circle({ radiusKm: r })), String(r)).toContain('radiusKm');
    }
  });
  it('refuses a center off the globe or not finite', () => {
    expect(keys(circle({ centerLat: 91 }))).toContain('center');
    expect(keys(circle({ centerLng: -181 }))).toContain('center');
    expect(keys(circle({ centerLat: Number.POSITIVE_INFINITY }))).toContain('center');
    expect(keys(circle({ centerLat: undefined }))).toContain('center');
  });
});

describe('validateFence: polygon (3-100 distinct vertices, simple, no antimeridian, box 50 m-200 km)', () => {
  it('accepts 3 and 100 vertices', () => {
    valid(polygon(ngon(3, 1)));
    valid(polygon(ngon(100, 1)));
  });
  it('refuses 2 and 101 vertices', () => {
    expect(keys(polygon(ngon(2, 1)))).toContain('polygon');
    expect(keys(polygon(ngon(101, 1)))).toContain('polygon');
  });
  it('counts distinct vertices: [a, b, a] has 2', () => {
    const [a, b] = square(1);
    expect(keys(polygon([a, b, a]))).toContain('polygon');
  });
  it('refuses a self-intersecting (bow-tie) polygon', () => {
    const [p0, , p2, ] = square(1);
    const p1: [number, number] = [p2[0], LNG];
    const p3: [number, number] = [LAT, p2[1]];
    // p0 -> p2 -> p1 -> p3: the edges p0-p2 and p1-p3 cross.
    expect(keys(polygon([p0, p2, p1, p3]))).toContain('polygon');
  });
  it('refuses a polygon crossing the antimeridian', () => {
    expect(keys(polygon([[10, 179.99], [10.01, -179.99], [10.02, 179.99]]))).toContain('polygon');
  });
  it('refuses a polygon under 50 m across', () => {
    expect(keys(polygon(square(0.01)))).toContain('polygon');
  });
  it('refuses a polygon over 200 km across', () => {
    expect(keys(polygon(square(250)))).toContain('polygon');
  });
  it('refuses a vertex off the globe', () => {
    const v = square(1);
    v[1] = [95, LNG];
    expect(keys(polygon(v))).toContain('polygon');
  });
});

describe('validateFence: name (1-40 printable, trimmed, no <>{} and no URL)', () => {
  it('accepts 40 characters and a name with surrounding spaces', () => {
    valid(circle({ name: 'x'.repeat(40) }));
    valid(circle({ name: '  Depot North  ' }));
  });
  it('refuses empty, blank and 41 characters', () => {
    for (const name of ['', '   ', 'x'.repeat(41)]) {
      expect(keys(circle({ name })), JSON.stringify(name)).toContain('name');
    }
  });
  it('refuses each of < > { }', () => {
    for (const name of ['Depot <b', 'Depot b>', 'Depot {x', 'Depot x}']) {
      expect(keys(circle({ name })), name).toContain('name');
    }
  });
  it('refuses a URL (://)', () => {
    expect(keys(circle({ name: 'see https://example.invalid' }))).toContain('name');
    expect(keys(circle({ name: 'ftp://depot' }))).toContain('name');
  });
  it('refuses a control character', () => {
    expect(keys(circle({ name: 'Depot\u0007North' }))).toContain('name');
    expect(keys(circle({ name: 'Depot\nNorth' }))).toContain('name');
  });
});

describe('validateFence: scope and kind', () => {
  it('refuses scope all in the editor (fleet or one car only)', () => {
    expect(keys(circle({ scope: 'all', fleetId: undefined, vehicleId: 'ALL' }))).toContain('scope');
  });
  it('refuses a fleet fence with no fleet and a car fence with no car', () => {
    expect(keys(circle({ scope: 'fleet', fleetId: '' }))).toContain('scope');
    expect(keys(circle({ scope: 'vehicle', fleetId: undefined, vehicleId: '' }))).toContain('scope');
  });
  it('refuses kind home (owner route only)', () => {
    expect(keys(circle({ kind: 'home' }))).toContain('kind');
  });
  it('accepts kind depot', () => valid(circle({ kind: 'depot' })));
});

describe('validateFence: rules (1-6, catalog bounds)', () => {
  it('refuses no rules and 7 rules; accepts one of each type (5, decision 46)', () => {
    expect(keys(circle({ rules: [] }))).toContain('rules');
    const five = [
      { type: 'enter', active_hours: { days: ['MON'], start: '08:00', end: '17:00' } },
      { type: 'exit', active_hours: { days: ['SAT', 'SUN'], start: '20:00', end: '06:00' } },
      { type: 'dwell', minutes: 30 },
      { type: 'speed', limit_kph: 40 },
      { type: 'arrival', days: ['MON'], start: '08:00', end: '18:00' },
    ];
    valid(circle({ rules: five, scope: 'vehicle', fleetId: undefined, vehicleId: 'MRDN0000001000031', timezone: 'America/Los_Angeles' }));
    const seven = [{ type: 'enter' }, { type: 'exit' }, { type: 'dwell', minutes: 30 }, { type: 'speed', limit_kph: 40 },
      { type: 'enter' }, { type: 'exit' }, { type: 'dwell', minutes: 60 }];
    expect(keys(circle({ rules: seven, timezone: 'America/Los_Angeles' }))).toContain('rules');
  });
  it('refuses a second rule of the same type (decision 46: one per type)', () => {
    expect(keys(circle({ rules: [{ type: 'exit' }, { type: 'exit', active_hours: { days: ['MON'], start: '20:00', end: '06:00' } }], timezone: 'America/Los_Angeles' })))
      .toContain('rules.1');
  });
  it('refuses an unknown rule type', () => ruleError(circle({ rules: [{ type: 'teleport' }] })));
  it('dwell minutes: 5 and 1440 accepted, 4 and 1441 refused', () => {
    valid(circle({ rules: [{ type: 'dwell', minutes: 5 }] }));
    valid(circle({ rules: [{ type: 'dwell', minutes: 1440 }] }));
    ruleError(circle({ rules: [{ type: 'dwell', minutes: 4 }] }));
    ruleError(circle({ rules: [{ type: 'dwell', minutes: 1441 }] }));
    ruleError(circle({ rules: [{ type: 'dwell' }] }));
  });
  it('speed limit_kph: 5 and 130 accepted, 4.9 and 131 refused', () => {
    valid(circle({ rules: [{ type: 'speed', limit_kph: 5 }] }));
    valid(circle({ rules: [{ type: 'speed', limit_kph: 130 }] }));
    ruleError(circle({ rules: [{ type: 'speed', limit_kph: 4.9 }] }));
    ruleError(circle({ rules: [{ type: 'speed', limit_kph: 131 }] }));
    ruleError(circle({ rules: [{ type: 'speed' }] }));
  });
  it('names the failing rule by index', () => {
    expect(keys(circle({ rules: [{ type: 'exit' }, { type: 'dwell', minutes: 2 }] }))).toContain('rules.1');
  });
});

describe('validateFence: active hours and time zone', () => {
  const hours = { days: ['MON', 'TUE'], start: '20:00', end: '06:00' };
  it('active hours crossing midnight with a zone is valid', () => {
    valid(circle({ rules: [{ type: 'exit', active_hours: hours }], timezone: 'America/Los_Angeles' }));
  });
  it('active hours need a time zone', () => {
    expect(keys(circle({ rules: [{ type: 'exit', active_hours: hours }] }))).toContain('timezone');
  });
  it('refuses a zone that is not an IANA zone', () => {
    expect(keys(circle({ rules: [{ type: 'exit', active_hours: hours }], timezone: 'Mars/Olympus' })))
      .toContain('timezone');
  });
  it('refuses a bad time, no days, and an unknown day', () => {
    for (const ah of [
      { ...hours, start: '25:00' },
      { ...hours, end: '6pm' },
      { ...hours, days: [] },
      { ...hours, days: ['FUNDAY'] },
    ]) {
      ruleError(circle({ rules: [{ type: 'exit', active_hours: ah }], timezone: 'America/Los_Angeles' }));
    }
  });
});

describe('validateFence: arrival (vehicle scope only, window <= 12 h)', () => {
  const car = { scope: 'vehicle', fleetId: undefined, vehicleId: 'MRDN0000001000031', timezone: 'America/New_York' };
  it('a 10 h window on a one-car fence is valid', () => {
    valid(circle({ ...car, rules: [{ type: 'arrival', days: ['MON'], start: '08:00', end: '18:00' }] }));
  });
  it('refuses a 13 h window', () => {
    ruleError(circle({ ...car, rules: [{ type: 'arrival', days: ['MON'], start: '08:00', end: '21:00' }] }));
  });
  it('accepts exactly 12 h and refuses 12 h 1 min (review arrival-offer c1 S5)', () => {
    valid(circle({ ...car, rules: [{ type: 'arrival', days: ['MON'], start: '08:00', end: '20:00' }] }));
    ruleError(circle({ ...car, rules: [{ type: 'arrival', days: ['MON'], start: '08:00', end: '20:01' }] }));
  });
  it('accepts a window crossing midnight', () => {
    valid(circle({ ...car, rules: [{ type: 'arrival', days: ['FRI'], start: '22:00', end: '06:00' }] }));
  });
  it('refuses arrival on a fleet fence', () => {
    ruleError(circle({ timezone: 'America/New_York', rules: [{ type: 'arrival', days: ['MON'], start: '08:00', end: '18:00' }] }));
  });
  it('arrival needs a time zone', () => {
    expect(keys(circle({ ...car, timezone: undefined, rules: [{ type: 'arrival', days: ['MON'], start: '08:00', end: '18:00' }] })))
      .toContain('timezone');
  });
});
