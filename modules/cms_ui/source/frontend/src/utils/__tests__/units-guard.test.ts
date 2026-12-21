// SPDX-License-Identifier: Apache-2.0
/**
 * Distance and speed reach the screen only through utils/units.ts.
 *
 * issues/2026-10-01-cms-ig-capture-defects/ — trips store km and km/h, and
 * TripsTable printed them as "mi" and "mph" while TripDetailView printed the
 * same fields as km. The user chose miles for display (2026-10-01).
 *
 * 1. The formatters convert: a km value labelled miles comes out converted.
 * 2. Source guard: no screen appends a distance/speed unit to a number itself.
 *    Any `${x} mi`, `{x} mph</div>`, `x + " km"` outside units.ts fails.
 * 3. Screens that render trip or telemetry fields (stored metric) must not use
 *    the miles-INPUT formatters, which would show km labelled as miles.
 */
import { describe, it, expect } from "vitest";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import {
  formatWithUnit,
  formatWhPerKm,
  formatDistanceKm,
  formatSpeedKmh,
  formatMiles,
  kmToMiles,
  KM_PER_MILE,
} from "../units";

const SRC = join(__dirname, "..", "..");

describe("units formatters", () => {
  it("shows a km distance in miles", () => {
    expect(formatDistanceKm(KM_PER_MILE)).toBe("1.0 mi");
    expect(formatDistanceKm(10)).toBe("6.2 mi");
  });

  it("shows a km/h speed in mph", () => {
    expect(formatSpeedKmh(100)).toBe("62.1 mph");
    expect(formatSpeedKmh(59.5)).toBe("37.0 mph");
  });

  it("never prints the km number with a miles label", () => {
    // The defect this exists for: 13.4 km shown as "13.4 mi".
    expect(formatDistanceKm(13.4)).not.toBe("13.4 mi");
    expect(kmToMiles(13.4)).toBeCloseTo(8.326, 3);
  });

  it("formatMiles does no conversion (for values stored in miles)", () => {
    expect(formatMiles(12000)).toBe("12,000 mi");
  });

  it("values carrying their own unit convert metric distance and speed only", () => {
    expect(formatWithUnit(88, "km/h")).toBe("54.7 mph");
    expect(formatWithUnit("10", "km")).toBe("6.2 mi");
    expect(formatWithUnit(92, "°C")).toBe("92 °C");
    expect(formatWithUnit("on", "")).toBe("on");
  });

  it("energy per km is shown per mile", () => {
    expect(formatWhPerKm(175)).toBe("282 Wh/mi");
  });

  it("non-numbers render as a dash, not as 0", () => {
    expect(formatDistanceKm(undefined)).toBe("—");
    expect(formatSpeedKmh(NaN)).toBe("—");
  });
});

// ---------------------------------------------------------------------------
// Source guard
// ---------------------------------------------------------------------------

function sourceFiles(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) {
      if (name === "__tests__" || name === "node_modules" || name === "mock-data-provider") continue;
      sourceFiles(p, out);
    } else if (/\.(ts|tsx)$/.test(name) && !/\.test\.(ts|tsx)$/.test(name)) {
      out.push(p);
    }
  }
  return out;
}

const UNIT = String.raw`(?:mi|mph|miles|km\/h|kph|km)(?![A-Za-z/])`;
const RAW_UNIT_PATTERNS: RegExp[] = [
  // `${value} mi`  `${value}km`
  new RegExp(String.raw`\$\{[^}]*\}\s*${UNIT}`, "gi"),
  // {value} mph</div>   {value} miles<
  new RegExp(String.raw`\}\s*${UNIT}\s*<`, "gi"),
  // value + " km"
  new RegExp(String.raw`\+\s*['"\`]\s*${UNIT}['"\`]`, "gi"),
  // a bare unit literal rendered beside a value: {cond ? 'mi' : ''}
  new RegExp(String.raw`['"\`]\s?${UNIT}['"\`]`, "gi"),
  // a unit in a sibling element: <small>mi</small>
  new RegExp(String.raw`>\s*${UNIT}\s*<`, "gi"),
  // a unit in a header or label over a raw value: 'Distance (mi)', "(km/h)"
  new RegExp(String.raw`['"\`][^'"\`]*\s\(\s*${UNIT}\s*\)`, "gi"),
  // {value} km   (JSX text ending the line)
  new RegExp(String.raw`\}\s*${UNIT}\s*$`, "gi"),
];

/**
 * Strip what cannot render: block comments on one line (`/** … *\/`), line
 * comments (not `https://`) and `unit: '…'` dictionary values. Only the comment
 * span goes: code after a closing `*\/` is still checked.
 */
function codeOf(line: string): string {
  return line
    .replace(/\/\*.*?\*\//g, "")
    .replace(/(^|[^:])\/\/.*$/, "$1")
    .replace(/["']?\bunit["']?\s*:\s*["'][^"']*["']/g, "");
}

/**
 * Files exempt from the guard, each with the reason. Keep this short: a new
 * entry needs a reason a reviewer can check.
 */
const ALLOWED: Record<string, string> = {
  "utils/units.ts": "the formatter module itself",
  "components/vehicles/vehicle-management/components/vehicle-dashboard/components/widgets/vehicle-speed_old/index.tsx":
    "not rendered: superseded widget, imported nowhere",
};

describe("no screen labels a number with a distance or speed unit itself", () => {
  it("finds every raw unit suffix outside utils/units.ts", () => {
    const offenders: string[] = [];
    for (const file of sourceFiles(SRC)) {
      const rel = relative(SRC, file).split("\\").join("/");
      if (ALLOWED[rel]) continue;
      const lines = readFileSync(file, "utf8").split("\n");
      lines.forEach((line, i) => {
        if (/^\s*\*/.test(line)) return;
        // codeOf drops `unit: 'mph'` data-dictionary values (signal catalogs,
        // the OEM mapping wizard): they name a signal's unit and render no value.
        const code = codeOf(line);
        for (const re of RAW_UNIT_PATTERNS) {
          re.lastIndex = 0;
          if (re.test(code)) offenders.push(`${rel}:${i + 1}: ${line.trim()}`);
        }
      });
    }
    expect(offenders, offenders.join("\n")).toEqual([]);
  });

  it("the guard catches the shapes it is meant to (positive control)", () => {
    const bad = [
      "return `${distance.toFixed(1)} mi`;",
      "<div>{selectedVehicle.speed} mph</div>",
      "label + ' km'",
      "{!isOEM1 || vehicle.odometer ? 'mi' : ''}",
      "header: 'Distance (mi)',",
      "<b>{d}</b><small>mi</small>",
      "`${v} MPH`",
      "{(trips[0].distance || 0).toFixed(1)} km",
      "`${r}km radius`",
    ];
    for (const b of bad) {
      expect(RAW_UNIT_PATTERNS.some((re) => { re.lastIndex = 0; return re.test(b); }), b).toBe(true);
    }
    expect(RAW_UNIT_PATTERNS.some((re) => { re.lastIndex = 0; return re.test("`${formatDistanceKm(r)} radius`"); })).toBe(false);
    // A URL is not a comment: text after https:// is still checked.
    expect(codeOf("const u = `https://x.example/${d} mi`;")).toContain("mi`");
    // A dictionary unit is dropped, but a value on the same line is not.
    expect(codeOf("{ unit: 'mph', label: `${v} mph` }")).toContain("mph`");
    // A one-line block comment is dropped; code after it on the line is not.
    expect(codeOf('/** Unit from the catalog (e.g. "km/h"). */')).not.toMatch(/km\/h/);
    expect(codeOf("/* note */ return `${d} mi`;")).toContain("mi`");
    expect(RAW_UNIT_PATTERNS.some((re) => { re.lastIndex = 0; return re.test(codeOf("/* x */ return `${d} mi`;")); })).toBe(true);
  });

  it("allowlisted files exist (a stale entry would hide nothing and mislead)", () => {
    for (const rel of Object.keys(ALLOWED)) {
      expect(() => statSync(join(SRC, rel)), rel).not.toThrow();
    }
  });
});

describe("km never reaches a miles-input formatter", () => {
  it("no formatMiles/formatMilesPerHour call is handed a trip, speed or radius field", () => {
    const misuse = /\bformatMiles(?:PerHour)?\(([^)]*)\)/g;
    const metricArg = /distance|speed|radius|km\b|Km\b|kmh/i;
    const offenders: string[] = [];
    for (const file of sourceFiles(SRC)) {
      const rel = relative(SRC, file).split("\\").join("/");
      if (rel === "utils/units.ts") continue;
      readFileSync(file, "utf8").split("\n").forEach((line, i) => {
        for (const m of line.matchAll(misuse)) {
          if (metricArg.test(m[1])) offenders.push(`${rel}:${i + 1}: ${line.trim()}`);
        }
      });
    }
    expect(offenders, offenders.join("\n")).toEqual([]);
  });
});

// Screens whose distance/speed come from trips or telemetry (stored km, km/h).
const METRIC_SOURCE_SCREENS = [
  "components/commons/TripsTable.tsx",
  "components/vehicles/trip-detail/TripDetailView.tsx",
  "components/drivers/DriverDetailView.tsx",
  "components/fleets/vehicle-map/FleetVehicleMapView.tsx",
  "components/vehicles/vehicle-detail/RemoteCommandsPanel.tsx",
];

describe("metric-source screens use the km-input formatters", () => {
  it.each(METRIC_SOURCE_SCREENS)("%s does not pass km to a miles-input formatter", (rel) => {
    const src = readFileSync(join(SRC, rel), "utf8");
    expect(src).not.toMatch(/\bformatMiles\(|\bformatMilesPerHour\(/);
    expect(src).toMatch(/\bformat(DistanceKm|SpeedKmh)\(/);
  });

});

describe("unit-label constants are used only where the value is in that unit", () => {
  // Writing `${km.toFixed(1)} ${DISTANCE_UNIT}` shows km labelled as miles and
  // matches none of the suffix patterns above, so the constants are pinned to
  // the label sites that exist today. Each one labels an input or axis whose
  // value is in miles. A new use must be added here with its reason.
  const ALLOWED_CONSTANT_USES: Record<string, number> = {
    // geofence radius input: the user types miles; it is converted to km on save
    "components/fleets/vehicle-map/FleetVehicleMapView.tsx": 1,
    // PM plan interval input (mileage basis): authored and stored in miles
    "components/pm/PmScheduleForm.tsx": 1,
    // y-axis title over the `miles` series main_api converts from trip km
    "components/dashboard/components/widgets/vehicle-distance-driven/index.tsx": 1,
  };
  const CONSTANT = /\b(DISTANCE_UNIT|DISTANCE_UNIT_NAME|DISTANCE_UNIT_TITLE|SPEED_UNIT)\b/g;

  it("matches the allowlist exactly", () => {
    const found: Record<string, number> = {};
    for (const file of sourceFiles(SRC)) {
      const rel = relative(SRC, file).split("\\").join("/");
      if (rel === "utils/units.ts") continue;
      for (const line of readFileSync(file, "utf8").split("\n")) {
        if (/^\s*import\b/.test(line)) continue;
        const n = (codeOf(line).match(CONSTANT) ?? []).length;
        if (n) found[rel] = (found[rel] ?? 0) + n;
      }
    }
    expect(found).toEqual(ALLOWED_CONSTANT_USES);
  });
});

describe("OverviewTab trip distances pass the jump guard", () => {
  it("both trip-distance sites use plausibleTripKm", () => {
    const src = readFileSync(join(SRC, "components/vehicles/vehicle-detail/tabs/OverviewTab.tsx"), "utf8");
    expect((src.match(/formatDistanceKm\(plausibleTripKm\(/g) ?? []).length).toBe(2);
  });
});
