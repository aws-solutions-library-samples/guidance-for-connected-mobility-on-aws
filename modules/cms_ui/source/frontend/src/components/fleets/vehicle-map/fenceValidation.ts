// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Fence editor inline validation (spec 2026-12-12-geofencing D2, D3, D11, D12). Mirrors the commands API's
 * `services/commands/geofence_validation.py` (which enforces the same rules on write) so the editor can show
 * the error next to the field before the save. The API stays the authority: catalog parameter bounds are
 * read there from the catalog rows; here they are the D3 bounds.
 */

import { DISPLAY_SPEED_UNIT, formatDistanceKm, formatWholeSpeedKph } from '../../../utils/units';

export type FenceRuleType = 'enter' | 'exit' | 'dwell' | 'speed' | 'arrival';

export interface ActiveHours {
  days: string[];
  start: string;
  end: string;
}

export interface FenceRuleDraft {
  type: FenceRuleType | string;
  minutes?: number;
  limit_kph?: number;
  active_hours?: ActiveHours;
  days?: string[];
  start?: string;
  end?: string;
}

export interface FenceDraft {
  name: string;
  scope: 'fleet' | 'vehicle' | string;
  fleetId?: string;
  vehicleId?: string;
  kind?: string;
  shape: 'circle' | 'polygon' | string;
  centerLat?: number;
  centerLng?: number;
  radiusKm?: number;
  polygon?: Array<[number, number]>;
  timezone?: string;
  rules: FenceRuleDraft[];
}

/** Field -> message; `{}` means valid. Keys: name, scope, kind, shape, center, radiusKm, polygon, timezone, rules, rules.<i>. */
export type FenceValidationErrors = Record<string, string>;

export const RULE_TYPES: readonly FenceRuleType[] = ['enter', 'exit', 'dwell', 'speed', 'arrival'];
export const DAYS = ['MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN'] as const;
export const FLEET_KINDS = ['depot', 'dealer', 'site', 'zone'] as const;

const MAX_NAME_LENGTH = 40;
const MIN_RULES = 1;
const MAX_RULES = 6;
const MIN_RADIUS_KM = 0.05;
const MAX_RADIUS_KM = 100;
const MIN_VERTICES = 3;
const MAX_VERTICES = 100;
const MAX_RAW_VERTICES = 1000;
const MIN_BOX_KM = 0.05;
const MAX_BOX_KM = 200;
const DWELL_MINUTES: [number, number] = [5, 1440];
const SPEED_LIMIT_KPH: [number, number] = [5, 130];
const MAX_ARRIVAL_WINDOW_MIN = 12 * 60;
const EARTH_RADIUS_KM = 6371;
const HH_MM = /^([01][0-9]|2[0-3]):[0-5][0-9]$/;
const ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/;
const ZONE_SHAPE = /^[A-Za-z]+(?:\/[A-Za-z0-9_+-]+)+$/;
// Control, format, private-use, surrogate, line/paragraph separator characters (as the API refuses).
const NON_PRINTABLE = /[\p{Cc}\p{Cf}\p{Co}\p{Cs}\p{Zl}\p{Zp}]/u;

const isNum = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);
const validPoint = (lat: unknown, lng: unknown) => isNum(lat) && isNum(lng) && Math.abs(lat) <= 90 && Math.abs(lng) <= 180;

function haversineKm(lat1: number, lng1: number, lat2: number, lng2: number): number {
  const rad = Math.PI / 180;
  const dLat = (lat2 - lat1) * rad;
  const dLng = (lng2 - lng1) * rad;
  const a = Math.sin(dLat / 2) ** 2 + Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(dLng / 2) ** 2;
  return 2 * EARTH_RADIUS_KM * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

/** java.awt.geom.Line2D.relativeCCW, as the API and engine use it. */
function relativeCcw(x1: number, y1: number, x2: number, y2: number, px: number, py: number): number {
  x2 -= x1;
  y2 -= y1;
  px -= x1;
  py -= y1;
  let ccw = px * y2 - py * x2;
  if (ccw === 0) {
    ccw = px * x2 + py * y2;
    if (ccw > 0) {
      px -= x2;
      py -= y2;
      ccw = px * x2 + py * y2;
      if (ccw < 0) ccw = 0;
    }
  }
  return ccw < 0 ? -1 : ccw > 0 ? 1 : 0;
}

function linesIntersect(x1: number, y1: number, x2: number, y2: number, x3: number, y3: number, x4: number, y4: number) {
  return (
    relativeCcw(x1, y1, x2, y2, x3, y3) * relativeCcw(x1, y1, x2, y2, x4, y4) <= 0 &&
    relativeCcw(x3, y3, x4, y4, x1, y1) * relativeCcw(x3, y3, x4, y4, x2, y2) <= 0
  );
}

/** The polygon's problem, or null. Consecutive and closing repeats are dropped before counting. */
export function polygonError(raw: unknown): string | null {
  if (!Array.isArray(raw) || raw.length > MAX_RAW_VERTICES) return 'A polygon needs 3 to 100 distinct points.';
  const pts: Array<[number, number]> = [];
  for (const v of raw) {
    if (!Array.isArray(v) || v.length !== 2 || !validPoint(v[0], v[1])) return 'Every point must be a valid latitude and longitude.';
    const last = pts[pts.length - 1];
    if (last && last[0] === v[0] && last[1] === v[1]) continue;
    pts.push([v[0], v[1]]);
  }
  while (pts.length > 1 && pts[0][0] === pts[pts.length - 1][0] && pts[0][1] === pts[pts.length - 1][1]) pts.pop();
  const n = pts.length;
  if (n < MIN_VERTICES || n > MAX_VERTICES) return 'A polygon needs 3 to 100 distinct points.';
  const lats = pts.map((p) => p[0]);
  const lngs = pts.map((p) => p[1]);
  for (let i = 0; i < n; i++) {
    if (Math.abs(lngs[(i + 1) % n] - lngs[i]) > 180) return "A polygon can't cross the 180° meridian.";
  }
  const minLat = Math.min(...lats);
  const maxLat = Math.max(...lats);
  const minLng = Math.min(...lngs);
  const maxLng = Math.max(...lngs);
  const mid = (minLat + maxLat) / 2;
  const across = Math.max(haversineKm(minLat, minLng, maxLat, minLng), haversineKm(mid, minLng, mid, maxLng));
  if (across < MIN_BOX_KM || across > MAX_BOX_KM) return 'A polygon must be 50 m to 200 km across.';
  for (let i = 0; i < n; i++) {
    const i2 = (i + 1) % n;
    for (let k = i + 1; k < n; k++) {
      const k2 = (k + 1) % n;
      if (k === i2 || k2 === i) continue;
      if (linesIntersect(lngs[i], lats[i], lngs[i2], lats[i2], lngs[k], lats[k], lngs[k2], lats[k2])) {
        return "The polygon's edges cross each other.";
      }
    }
  }
  return null;
}

/** The trimmed name's problem, or null (1-40 printable characters, no <>{}, no URL). */
export function nameError(raw: unknown): string | null {
  if (typeof raw !== 'string') return 'Enter a name.';
  const name = raw.trim();
  if (!name) return 'Enter a name.';
  if (name.length > MAX_NAME_LENGTH) return 'Use at most 40 characters.';
  if (NON_PRINTABLE.test(name)) return 'Use printable characters only.';
  if (/[<>{}]/.test(name)) return "Don't use < > { or }.";
  if (name.includes('://')) return "Don't put a web address in the name.";
  return null;
}

/** True when the browser knows the IANA zone (Intl throws RangeError on an unknown zone). */
export function isValidTimeZone(tz: unknown): boolean {
  if (typeof tz !== 'string' || tz.length < 1 || tz.length > 64) return false;
  if (tz !== 'UTC' && !ZONE_SHAPE.test(tz)) return false;
  try {
    new Intl.DateTimeFormat('en-US', { timeZone: tz });
    return true;
  } catch {
    return false;
  }
}

function minutesOf(hhmm: string): number {
  return Number(hhmm.slice(0, 2)) * 60 + Number(hhmm.slice(3));
}

function windowError(w: { days?: unknown; start?: unknown; end?: unknown }, what: string): string | null {
  const days = w.days;
  if (!Array.isArray(days) || days.length === 0 || days.some((d) => !(DAYS as readonly string[]).includes(d as string))) {
    return `Pick at least one day for the ${what}.`;
  }
  if (typeof w.start !== 'string' || !HH_MM.test(w.start) || typeof w.end !== 'string' || !HH_MM.test(w.end)) {
    return `Enter the ${what} as HH:MM.`;
  }
  if (w.start === w.end) return `The ${what} start and end must differ.`;
  return null;
}

/** One rule's problem (or null) and whether it needs the fence's time zone. */
function ruleError(rule: FenceRuleDraft, scope: string): { error: string | null; needsZone: boolean } {
  if (!rule || typeof rule !== 'object' || !(RULE_TYPES as readonly string[]).includes(rule.type)) {
    return { error: 'Pick a rule type.', needsZone: false };
  }
  let needsZone = false;
  if (rule.type === 'arrival') {
    if (scope !== 'vehicle') return { error: 'Arrival rules are for one-car fences only.', needsZone: false };
    const err = windowError(rule, 'arrival window');
    if (err) return { error: err, needsZone: true };
    const span = (minutesOf(rule.end as string) - minutesOf(rule.start as string) + 1440) % 1440;
    if (span > MAX_ARRIVAL_WINDOW_MIN) return { error: 'The arrival window can be at most 12 hours.', needsZone: true };
    needsZone = true;
  } else if (rule.type === 'dwell') {
    if (!isNum(rule.minutes) || rule.minutes < DWELL_MINUTES[0] || rule.minutes > DWELL_MINUTES[1]) {
      return { error: 'Dwell time must be 5 to 1440 minutes.', needsZone: false };
    }
  } else if (rule.type === 'speed') {
    if (!isNum(rule.limit_kph) || rule.limit_kph < SPEED_LIMIT_KPH[0] || rule.limit_kph > SPEED_LIMIT_KPH[1]) {
      return { error: `The speed limit must be ${formatWholeSpeedKph(SPEED_LIMIT_KPH[0], DISPLAY_SPEED_UNIT)} to ${formatWholeSpeedKph(SPEED_LIMIT_KPH[1], DISPLAY_SPEED_UNIT)}.`, needsZone: false };
    }
  }
  if (rule.active_hours !== undefined) {
    const err = windowError(rule.active_hours ?? {}, 'active hours');
    if (err) return { error: err, needsZone: true };
    needsZone = true;
  }
  return { error: null, needsZone };
}

/** Validate a fence draft the way the commands API will (D2, D3, D11). `{}` means valid. */
export function validateFence(draft: FenceDraft): FenceValidationErrors {
  const errors: FenceValidationErrors = {};
  const d = (draft ?? {}) as FenceDraft;

  if (d.scope === 'fleet') {
    if (typeof d.fleetId !== 'string' || !ID_RE.test(d.fleetId)) errors.scope = 'Pick a fleet.';
  } else if (d.scope === 'vehicle') {
    if (typeof d.vehicleId !== 'string' || !ID_RE.test(d.vehicleId) || d.vehicleId === 'ALL') errors.scope = 'Pick a vehicle.';
  } else {
    errors.scope = 'A fence applies to a fleet or to one vehicle.';
  }

  const nErr = nameError(d.name);
  if (nErr) errors.name = nErr;

  if (d.shape === 'circle') {
    if (!isNum(d.radiusKm) || d.radiusKm < MIN_RADIUS_KM || d.radiusKm > MAX_RADIUS_KM) {
      errors.radiusKm = `The radius must be ${formatDistanceKm(MIN_RADIUS_KM, 2)} to ${formatDistanceKm(MAX_RADIUS_KM, 0)}.`;
    }
    if (!validPoint(d.centerLat, d.centerLng)) errors.center = 'Pick a center on the map.';
  } else if (d.shape === 'polygon') {
    const pErr = polygonError(d.polygon);
    if (pErr) errors.polygon = pErr;
  } else {
    errors.shape = 'Pick a circle or a polygon.';
  }

  if (d.kind !== undefined && d.kind !== null && d.kind !== '') {
    if (d.kind === 'home') errors.kind = 'Home fences are set by the car owner in the app.';
    else if (!(FLEET_KINDS as readonly string[]).includes(d.kind)) errors.kind = 'Pick depot, dealer, site or zone.';
  }

  let needsZone = false;
  const rules = d.rules;
  if (!Array.isArray(rules) || rules.length < MIN_RULES || rules.length > MAX_RULES) {
    errors.rules = 'Add at least one rule (one of each type at most).';
  } else {
    const seen = new Set<string>();
    rules.forEach((rule, i) => {
      const { error, needsZone: nz } = ruleError(rule, String(d.scope));
      needsZone = needsZone || nz;
      if (error) {
        errors[`rules.${i}`] = error;
      } else if (seen.has(rule.type)) {
        // One episode per (event, fence) (D4): a fence holds one rule of each type (decision 46).
        errors[`rules.${i}`] = 'This fence already has a rule of this type.';
      }
      if (rule && typeof rule.type === 'string') seen.add(rule.type);
    });
  }

  if (d.timezone !== undefined && d.timezone !== null && d.timezone !== '') {
    if (!isValidTimeZone(d.timezone)) errors.timezone = 'Pick a time zone from the list.';
  } else if (needsZone) {
    errors.timezone = 'Active hours and arrival windows need a time zone.';
  }
  return errors;
}
