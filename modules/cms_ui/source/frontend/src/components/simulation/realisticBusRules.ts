// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/**
 * Client-side mirror of services/_shared/sim_realistic_bus.py constants and codes.
 * Parity test M25: test_realistic_bus_rules_sync.py compares these with the Python module.
 * Spec: .kiro/specs/2026-12-07-fwe-realistic-bus-switch/ § D2, D10.
 */

// ---------------------------------------------------------------------------
// Constants — mirror Python module exactly (parity test M25)
// ---------------------------------------------------------------------------
export const SCHEMA_VERSION = 1;
export const DEFAULT_MAX_CONCURRENT_CARS = 3;
export const HARD_MAX_CONCURRENT_CARS = 5;
export const MAX_EXPIRY_DAYS = 14;
export const MAX_SETTINGS_BYTES = 8192;
export const NOTE_MAX_CHARS = 200;
export const MAX_WINDOWS = 8;
export const MAX_CARS = 25;

// Refusal codes — same strings, same order as Python CODES tuple (parity test M25).
export const CODES = [
  "settings_json_invalid",
  "settings_not_object",
  "schema_version_invalid",
  "unknown_key",
  "scope_invalid",
  "enabled_invalid",
  "expires_required",
  "expires_invalid",
  "expires_in_past",
  "expires_too_far",
  "windows_invalid",
  "window_time_invalid",
  "window_empty",
  "window_days_invalid",
  "too_many_windows",
  "car_vin_invalid",
  "too_many_cars",
  "max_cars_invalid",
  "note_invalid",
  "note_too_long",
  "note_invalid_chars",
  "settings_too_large",
] as const;

export type SettingsCode = typeof CODES[number];

export const CODE_MESSAGES: Record<SettingsCode, string> = {
  settings_json_invalid: "Settings is not valid JSON.",
  settings_not_object: "Settings must be a JSON object.",
  schema_version_invalid: `Settings must have schemaVersion: ${SCHEMA_VERSION}.`,
  unknown_key: "Settings contains an unrecognised key.",
  scope_invalid: "A scope (fleetWide or car entry) is not a valid object.",
  enabled_invalid: "The 'enabled' field must be true or false.",
  expires_required: "An enabled scope requires an expiry date.",
  expires_invalid: "The expiry date is not a valid ISO-8601 UTC datetime (YYYY-MM-DDTHH:MM:SSZ).",
  expires_in_past: "The expiry date is in the past.",
  expires_too_far: `The expiry date may be at most ${MAX_EXPIRY_DAYS} days from now.`,
  windows_invalid: "The windows field must be a list of {start, end[, days]} objects.",
  window_time_invalid: "Window start and end must be HH:MM (24-hour UTC).",
  window_empty: "Window start and end cannot be the same time (use no windows for all-day).",
  window_days_invalid: "Window days must be a list from mon, tue, wed, thu, fri, sat, sun.",
  too_many_windows: `At most ${MAX_WINDOWS} windows are allowed per scope.`,
  car_vin_invalid: "Car VINs must be 17-character uppercase alphanumeric (no I, O, Q).",
  too_many_cars: `At most ${MAX_CARS} car entries are allowed.`,
  max_cars_invalid: `maxConcurrentCars must be between 1 and ${HARD_MAX_CONCURRENT_CARS}.`,
  note_invalid: "The note must be a string.",
  note_too_long: `The note may be at most ${NOTE_MAX_CHARS} characters.`,
  note_invalid_chars: "The note contains disallowed control or format characters.",
  settings_too_large: `The settings document exceeds ${MAX_SETTINGS_BYTES} bytes when stored.`,
};

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------
export interface RealisticBusWindow {
  start: string;
  end: string;
  days?: string[];
}

export interface RealisticBusScope {
  enabled: boolean;
  expiresAt?: string;
  windows?: RealisticBusWindow[];
}

export interface RealisticBusSettings {
  schemaVersion: number;
  fleetWide?: RealisticBusScope;
  cars?: Record<string, RealisticBusScope>;
  maxConcurrentCars?: number;
  note?: string;
}

// ---------------------------------------------------------------------------
// Canonical size check (mirrors Python canonical())
// Sort keys recursively and stringify with compact separators.
// Count bytes as Python json.dumps(ensure_ascii=True) would:
// non-ASCII chars are encoded as \uXXXX (6 ASCII bytes each),
// JS surrogate pairs (astral chars) become two \uXXXX → 12 bytes.
// ---------------------------------------------------------------------------
function sortedKeys(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(sortedKeys);
  if (value !== null && typeof value === 'object') {
    return Object.fromEntries(
      Object.keys(value as Record<string, unknown>)
        .sort()
        .map((k) => [k, sortedKeys((value as Record<string, unknown>)[k])])
    );
  }
  return value;
}

export function canonicalBytes(doc: RealisticBusSettings): number {
  const json = JSON.stringify(sortedKeys(doc));
  // Count bytes like Python's json.dumps with ensure_ascii=True:
  // each ASCII char (< 0x80) = 1 byte; each non-ASCII char = \uXXXX = 6 bytes.
  let count = 0;
  for (let i = 0; i < json.length; i++) {
    count += json.charCodeAt(i) < 0x80 ? 1 : 6;
  }
  return count;
}

// ---------------------------------------------------------------------------
// Client-side validator — same rules as server for early feedback.
// Returns the first SettingsCode on violation, or null when valid.
// writeTime: when provided, enforces the 14-day expiry ceiling.
// baseDoc: when provided, skips the in-past/too-far time checks for
//   enabled scopes whose enabled+expiresAt is unchanged vs the loaded doc
//   (mirrors FG6.1c's Python fix; structural checks always apply).
// ---------------------------------------------------------------------------
const VIN_RE = /^[A-HJ-NPR-Z0-9]{17}$/;
const HM_RE = /^(\d{2}):(\d{2})$/;
const ISO_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/;
const VALID_DAYS = new Set(["mon", "tue", "wed", "thu", "fri", "sat", "sun"]);
const TOP_KEYS = new Set(["schemaVersion", "fleetWide", "cars", "maxConcurrentCars", "note"]);
const SCOPE_KEYS = new Set(["enabled", "expiresAt", "windows"]);
const WINDOW_KEYS = new Set(["start", "end", "days"]);

function validateNote(note: unknown): SettingsCode | null {
  if (typeof note !== "string") return "note_invalid";
  if (note.length > NOTE_MAX_CHARS) return "note_too_long";
  for (const ch of note) {
    const cp = ch.codePointAt(0) ?? 0;
    if (cp < 0x20 && cp !== 0x09 && cp !== 0x0A) return "note_invalid_chars";
    if (cp >= 0x200B && cp <= 0x200F) return "note_invalid_chars";
    if (cp >= 0x202A && cp <= 0x202E) return "note_invalid_chars";
    if (cp >= 0x2066 && cp <= 0x2069) return "note_invalid_chars";
    if (cp === 0xFEFF) return "note_invalid_chars";
  }
  return null;
}

function validateScope(
  scope: unknown,
  writeTime?: Date,
  loadedScope?: RealisticBusScope | null,
): SettingsCode | null {
  if (!scope || typeof scope !== "object" || Array.isArray(scope)) return "scope_invalid";
  const s = scope as Record<string, unknown>;
  for (const k of Object.keys(s)) {
    if (!SCOPE_KEYS.has(k)) return "unknown_key";
  }
  if (typeof s.enabled !== "boolean") return "enabled_invalid";
  if (s.enabled) {
    if (!s.expiresAt) return "expires_required";
    if (typeof s.expiresAt !== "string" || !ISO_RE.test(s.expiresAt)) return "expires_invalid";
    const exp = new Date(s.expiresAt);
    if (isNaN(exp.getTime())) return "expires_invalid";
    if (writeTime) {
      // Skip in-past/too-far for an enabled scope whose enabled+expiresAt is unchanged.
      const isUnchanged =
        loadedScope != null &&
        loadedScope.enabled === true &&
        loadedScope.expiresAt === (s.expiresAt as string);
      if (!isUnchanged) {
        if (exp <= writeTime) return "expires_in_past";
        const ceiling = new Date(writeTime.getTime() + MAX_EXPIRY_DAYS * 24 * 3600 * 1000);
        if (exp > ceiling) return "expires_too_far";
      }
    }
  }
  if (s.windows !== undefined) {
    if (!Array.isArray(s.windows)) return "windows_invalid";
    if (s.windows.length > MAX_WINDOWS) return "too_many_windows";
    for (const w of s.windows) {
      if (!w || typeof w !== "object" || Array.isArray(w)) return "windows_invalid";
      const win = w as Record<string, unknown>;
      for (const k of Object.keys(win)) {
        if (!WINDOW_KEYS.has(k)) return "windows_invalid";
      }
      if (typeof win.start !== "string" || typeof win.end !== "string") return "window_time_invalid";
      const ms = HM_RE.exec(win.start);
      const me = HM_RE.exec(win.end);
      if (!ms || !me) return "window_time_invalid";
      const sh = Number(ms[1]), sm = Number(ms[2]);
      const eh = Number(me[1]), em = Number(me[2]);
      if (sh > 23 || sm > 59 || eh > 23 || em > 59) return "window_time_invalid";
      if (sh * 60 + sm === eh * 60 + em) return "window_empty";
      if (win.days !== undefined) {
        if (!Array.isArray(win.days)) return "window_days_invalid";
        // S9: empty days list is invalid (mirrors Python)
        if (win.days.length === 0) return "window_days_invalid";
        // S9: duplicate days are invalid (mirrors Python)
        if (new Set(win.days).size !== win.days.length) return "window_days_invalid";
        for (const d of win.days) {
          if (typeof d !== "string" || !VALID_DAYS.has(d)) return "window_days_invalid";
        }
      }
    }
  }
  return null;
}

export function validateSettings(
  doc: unknown,
  writeTime?: Date,
  baseDoc?: RealisticBusSettings | null,
): SettingsCode | null {
  if (!doc || typeof doc !== "object" || Array.isArray(doc)) return "settings_not_object";
  const d = doc as Record<string, unknown>;
  for (const k of Object.keys(d)) {
    if (!TOP_KEYS.has(k)) return "unknown_key";
  }
  if (d.schemaVersion !== SCHEMA_VERSION) return "schema_version_invalid";

  if (d.fleetWide !== undefined) {
    const loadedFw = baseDoc?.fleetWide ?? null;
    const err = validateScope(d.fleetWide, writeTime, loadedFw);
    if (err) return err;
  }

  if (d.cars !== undefined) {
    if (!d.cars || typeof d.cars !== "object" || Array.isArray(d.cars)) return "scope_invalid";
    const cars = d.cars as Record<string, unknown>;
    const vinKeys = Object.keys(cars);
    if (vinKeys.length > MAX_CARS) return "too_many_cars";
    for (const vin of vinKeys) {
      if (!VIN_RE.test(vin)) return "car_vin_invalid";
      const loadedCar = baseDoc?.cars?.[vin] ?? null;
      const err = validateScope(cars[vin], writeTime, loadedCar);
      if (err) return err;
    }
  }

  if (d.maxConcurrentCars !== undefined) {
    const cap = d.maxConcurrentCars;
    if (typeof cap !== "number" || !Number.isInteger(cap) || cap < 1 || cap > HARD_MAX_CONCURRENT_CARS) {
      return "max_cars_invalid";
    }
  }

  if (d.note !== undefined) {
    const err = validateNote(d.note);
    if (err) return err;
  }

  if (canonicalBytes(doc as RealisticBusSettings) > MAX_SETTINGS_BYTES) {
    return "settings_too_large";
  }

  return null;
}
