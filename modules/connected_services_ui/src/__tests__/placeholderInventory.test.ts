// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * placeholderInventory.test.ts — content-completeness guard.
 *
 * ## Why this guard exists
 *
 * All 23 screen files were scaffolded up-front so that `vite build` has
 * something to bundle at each deploy checkpoint (decisions.md last entry).
 * That decision costs a signal: `registryCompleteness` P1 now goes green
 * as soon as every route renders its own settleMarker — which it does from
 * the moment the scaffold lands, regardless of whether the screen contains
 * real content. P1's contract is a routing assertion; content completeness
 * is a separate claim.
 *
 * This guard restores the content-completeness signal by scanning screen
 * source files for the `// SCAFFOLDING:` marker that every stub carries.
 *
 * ## Three suites
 *
 *   I1  Anti-vacuity: the scan found all 23 screen files.
 *       PASSES today. Fails if a file is accidentally deleted or the glob
 *       is wrong — either error would make the other suites vacuous.
 *
 *   I2  Inventory report: counts and lists every screen still carrying
 *       `// SCAFFOLDING:`, keyed by registry id.
 *       FAILS today (22 remain). This is intentional and correct — the
 *       failure message names each remaining id and states it clears as
 *       Groups 4-6 land. The test transitions to PASS automatically as each
 *       group replaces its scaffold, with no manual maintenance required.
 *
 *   I3  No placeholder screens: no registry entry is `availability:
 *       'placeholder'` unless its id is in PLACEHOLDER_ALLOWLIST, which is
 *       empty, and no screen module renders PlaceholderPanel itself.
 *       Rewritten 2026-10-26 (spec 2026-10-26-cs-portal-screen-drops): it
 *       used to pin Security Monitor (R155) as the one permanent placeholder.
 *       That screen was dropped, so the guard now asserts the property that
 *       replaced it, "no placeholder screens unless someone decides to add
 *       one", instead of being deleted.
 *
 * ## Detection strategy
 *
 * Each screen file carries exactly one `// SCAFFOLDING:` line comment if
 * it is a scaffold stub.
 *
 * We identify screen files via the same lazy-import pattern that
 * scaffoldingExpiry.test.ts uses: extract `import("./components/screens/…")`
 * paths from App.tsx. This avoids duplicating the path list and means any
 * future screen added to App.tsx is automatically covered.
 *
 * We match each file back to its registry entry by searching the source for
 * the registry's settleMarker string — each marker is unique (P4 asserts this)
 * so the match is unambiguous.
 *
 * Spec: .kiro/specs/2026-09-04-cms-connected-services-portal-v2/decisions.md
 *       last entry ("All 23 screen files are scaffolded up-front…")
 * Tasks: scaffold_screens (pre-Group 3), Group 2 guard suite
 */

import { readFileSync, existsSync } from "node:fs";
import { resolve, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { SCREEN_REGISTRY } from "../screenRegistry";

// ---------------------------------------------------------------------------
// Path constants
// ---------------------------------------------------------------------------

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = resolve(HERE, "..");
const APP_TSX = resolve(SRC, "App.tsx");

/**
 * Registry ids allowed to be `availability: "placeholder"`. Empty: Security Monitor
 * (R155), the only placeholder, was dropped 2026-10-26. A new placeholder screen is a
 * product decision; add its id here in the same change, with the decision it rests on.
 */
const PLACEHOLDER_ALLOWLIST: ReadonlySet<string> = new Set<string>([]);

/** Matches a source line importing PlaceholderPanel. */
const PLACEHOLDER_PANEL_IMPORT_RE = /import\s+[^;]*\bPlaceholderPanel\b[^;]*from\s+["']/;

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * Extract the relative screen-module import paths declared in App.tsx's lazy
 * import() calls.  Returns paths like "./components/screens/software/RolloutMonitorView".
 */
function screenImportPaths(appSource: string): string[] {
  const matches = appSource.matchAll(
    /import\(\s*["'](\.\/components\/screens\/[^"']+)["']\s*\)/g
  );
  return Array.from(matches, (m) => m[1]);
}

/** Resolve an App.tsx-relative import path to an absolute filesystem path. */
function resolveScreenFile(relativeFromSrc: string): string | null {
  const base = resolve(SRC, relativeFromSrc);
  for (const ext of [".tsx", ".ts"]) {
    const full = `${base}${ext}`;
    if (existsSync(full)) return full;
  }
  return null;
}

interface ScreenFileInfo {
  /** Registry id matched by settleMarker lookup.  null if no match found. */
  registryId: string | null;
  /** Absolute path to the source file. */
  filePath: string;
  /** Raw source text. */
  source: string;
  /** True if the file contains the `// SCAFFOLDING:` line comment. */
  hasScaffoldingMarker: boolean;
  /** Registry availability ('active' | 'placeholder' | null if unmatched). */
  availability: "active" | "placeholder" | null;
}

/**
 * For each screen file path (from App.tsx), read the source and attempt to
 * match it to a registry entry by searching for the entry's settleMarker.
 */
function buildScreenInventory(importPaths: string[]): ScreenFileInfo[] {
  return importPaths.map((rel) => {
    const filePath = resolveScreenFile(rel);
    if (!filePath) {
      return {
        registryId: null,
        filePath: rel,
        source: "",
        hasScaffoldingMarker: false,
        availability: null,
      };
    }

    const source = readFileSync(filePath, "utf8");

    // Detect `// SCAFFOLDING:` on its own line (any column, any trailing text).
    const hasScaffoldingMarker = /^\/\/ SCAFFOLDING:/m.test(source);

    // Match this file to a registry entry by finding which settleMarker
    // appears in the source.  Each marker is unique (P4 asserts this), so the
    // first match is unambiguous.
    const matchedEntry = SCREEN_REGISTRY.find((e) => source.includes(e.settleMarker));

    return {
      registryId: matchedEntry?.id ?? null,
      filePath,
      source,
      hasScaffoldingMarker,
      availability: matchedEntry?.availability ?? null,
    };
  });
}

// ---------------------------------------------------------------------------
// I1 — Anti-vacuity: all 23 screen files present
// ---------------------------------------------------------------------------

/**
 * I1 confirms the scan found every file the registry requires.  Without this,
 * I2's "all active screens have markers" assertion would pass vacuously on an
 * empty or incomplete file list.
 */
describe("I1 — anti-vacuity: scan found every screen file", () => {
  const appSource = readFileSync(APP_TSX, "utf8");
  const importPaths = screenImportPaths(appSource);
  const inventory = buildScreenInventory(importPaths);

  it("App.tsx lazily imports exactly 44 screen modules", () => {
    // 23 from spec 2026-09-04-cms-connected-services-portal-v2 + 2 lazy imports
    // added by spec 2026-09-10-cms-connected-services-subscriptions:
    //   * Available Vehicles view   (T3.6; removed 2026-10-26)
    //   * "SubscriptionsListView"   (T4.3)
    // + 1 added by spec 2026-09-12-cs-simulator-oem2-manifest-path:
    //   * "SimulateVehicleView"     (T7.8)
    // + 4 added by stub pass 2026-09-14-cs-portal-persona-lenses-stub:
    //   * "SubscribersRosterView"   (OEM lens — roster)
    //   * "SubscriberDetailView"    (OEM lens — per-subscriber detail with tabs)
    //   * "GrantsView"              (OEM lens — VIN availability grants)
    //   [SubscriptionsListView + SubscriptionDetailView removed 2026-09-14 —
    //   My Subscriptions is a 3P subscriber-persona surface, doesn't belong
    //   in this OEM-facing portal.]
    // + 3 added by stub-pass extension (Signal Catalog + Data Product Detail):
    //   * "SignalCatalogView"       (atomic telemetry channels)
    //   * "SignalDetailView"        (parameterised signal detail)
    //   * "DataProductDetailView"   (parameterised product detail)
    // + 5 added by stub-pass Data Model extension (Vehicle Models, ECUs, Decoder Manifests):
    //   * "VehicleModelsView"           (Data Model — vehicle platform catalog)
    //   * "VehicleModelDetailView"      (parameterised vehicle model detail)
    //   * "ECUsView"                    (Data Model — ECU catalog, list-only)
    //   * "DecoderManifestsView"        (Data Model — decoder manifest list)
    //   * "DecoderManifestDetailView"   (parameterised decoder manifest detail)
    // + 1 added by spec 2026-09-14-cs-portal-data-model-backend T5.2:
    //   * "DataCollectionCampaignsView" (Data Model — data-collection campaigns)
    // + 1 added by spec 2026-09-20-cs-campaigns-screen-restructure T3.1:
    //   * "CampaignDetailView"          (parameterised campaign detail — row-click only)
    // + 1 added by stage D task 8.3b:
    //   * "FaultPatternDetailView"      (parameterised fault pattern detail — row-click only)
    // + 2 added by stage D task 8.3e:
    //   * "DigitalThreadView"          (digital thread list)
    //   * "DigitalThreadDetailView"    (parameterised digital thread detail — row-click only)
    // − 5 removed by spec 2026-10-26-cs-portal-screen-drops (user decisions 2026-10-26):
    //   * the Available Vehicles, Signal Detection, Security Monitor (R155),
    //     Build & Order and Feature Catalog views (old URLs redirect; see App.tsx)
    // + 2 added by spec 8.2 task S3.2 (2026-10-27):
    //   * "VehiclesListView"    (Vehicles list — registry-backed)
    //   * "VehicleRecordView"   (Vehicle record detail — parameterised, detail-only)  (38)
    // + 2 added by critical events T4.6 (9518bddc5, 2026-12-09; pin re-set by prompt 267):
    //   * "CriticalEventsView"      (registry-backed list)
    //   * "CriticalEventDetailView" (parameterised rule detail — row-click only)
    // + 4 added by SDV OTA v1a T7.2-T7.5 (097461678, 2026-12-12; pin re-set by prompt 267):
    //   * "OtaCatalogView", "OtaBundlesView", "OtaCampaignsView", "VehicleSoftwareHistoryView"
    //     (all registry-backed; their :param routes reuse the same modules)
    expect(
      importPaths.length,
      `Expected 44 lazy screen imports in App.tsx, found ${importPaths.length}. ` +
        "If this fails, App.tsx's route table has drifted from the registry."
    ).toBe(44);
  });

  it("every imported screen file exists on disk", () => {
    const missing = inventory.filter((info) => !existsSync(info.filePath));
    expect(
      missing.map((info) => info.filePath),
      "These screen files were imported by App.tsx but do not exist on disk:\n" +
        missing.map((info) => `  ${info.filePath}`).join("\n")
    ).toHaveLength(0);
  });

  it("every screen file matches exactly one registry entry via settleMarker", () => {
    // Parameterised-detail-only screen files that deliberately have no registry
    // entry (reached only via a parent list row click, not the sidebar).
    // Added by stub pass 2026-09-14-cs-portal-persona-lenses-stub — see
    // scaffoldingExpiry.test.ts for the counterpart allowlist.
    // CampaignDetailView added by spec 2026-09-20-cs-campaigns-screen-restructure T3.1
    // (reached only by clicking a row in DataCollectionCampaignsView).
    const PARAMETERIZED_DETAIL_ONLY_FILES = new Set([
      "SubscriberDetailView.tsx",
      "SignalDetailView.tsx",
      "DataProductDetailView.tsx",
      "VehicleModelDetailView.tsx",
      "DecoderManifestDetailView.tsx",
      "CampaignDetailView.tsx",
      "FaultPatternDetailView.tsx",
      "DigitalThreadDetailView.tsx",
      "VehicleRecordView.tsx",
      // critical events T4.6 (9518bddc5); added by prompt 267
      "CriticalEventDetailView.tsx",
    ]);

    const unmatched = inventory.filter(
      (info) => {
        if (info.registryId !== null) return false;
        const basename = (info.filePath.split("/").pop() ?? "");
        return !PARAMETERIZED_DETAIL_ONLY_FILES.has(basename);
      },
    );
    expect(
      unmatched.map((info) => info.filePath),
      "These screen files could not be matched to a registry entry.\n" +
        "Each screen file must contain its registry entry's settleMarker in the source.\n" +
        unmatched.map((info) => `  ${info.filePath}`).join("\n")
    ).toHaveLength(0);
  });
});

// ---------------------------------------------------------------------------
// I2 — Inventory report: active screens with remaining scaffolding
// ---------------------------------------------------------------------------

/**
 * I2 counts screens still carrying `// SCAFFOLDING:` among those with
 * `availability: 'active'`, lists them by registry id, and FAILS while any
 * remain.
 *
 * Expected state right now (before Groups 4-6):
 *   22 active screens carry `// SCAFFOLDING:`.  The test is RED and the
 *   failure message names every remaining id.
 *
 * As Groups 4-6 replace scaffold content with real implementations, the
 * count shrinks and the test transitions to GREEN automatically once it
 * reaches zero.
 *
 * Placeholder entries are excluded from this count; I3 asserts that there are
 * none outside PLACEHOLDER_ALLOWLIST (empty since Security Monitor was dropped
 * 2026-10-26).
 */
describe("I2 — active screens must not carry a scaffolding marker", () => {
  const appSource = readFileSync(APP_TSX, "utf8");
  const importPaths = screenImportPaths(appSource);
  const inventory = buildScreenInventory(importPaths);

  // Report count and list in the test output regardless of pass/fail so the
  // shrinking set is visible as Groups 4-6 land.
  const scaffoldedActive = inventory.filter(
    (info) =>
      info.availability === "active" &&
      info.hasScaffoldingMarker
  );
  const scaffoldedIds = scaffoldedActive
    .map((info) => info.registryId ?? "<unmatched>")
    .sort();

  const placeholderActive = inventory.filter(
    (info) => info.availability === "placeholder"
  );

  it(
    `scaffolding inventory: ${scaffoldedActive.length} of ${
      inventory.filter((i) => i.availability === "active").length
    } active screens still carry // SCAFFOLDING:`,
    () => {
      // This test always passes — it is the inventory report.  Its sole
      // purpose is to surface the count and list in the test runner output.
      //
      // vitest prints the description string in the test tree, so the count
      // in the description is visible even when the suite is green.
      //
      // The assertion below is vacuously true and intentionally so.
      expect(
        true,
        // Detailed list printed as the assertion message so it appears in the
        // vitest output regardless of pass/fail.
        scaffoldedActive.length === 0
          ? "All active screens have had their scaffolding replaced — spec content completeness reached."
          : `Remaining scaffolded active screens (${scaffoldedActive.length}):\n` +
            scaffoldedIds.map((id) => `  ${id}`).join("\n") +
            "\n\nThese will clear as Groups 4-6 land.  Placeholder entries are excluded" +
            " (none exist outside PLACEHOLDER_ALLOWLIST — see I3)."
      ).toBe(true);
    }
  );

  it(
    "FAIL while scaffolding remains — no active screen may carry // SCAFFOLDING: (clears as Groups 4-6 land)",
    () => {
      // This is the sentinel that keeps the content-completeness signal red
      // until all active screens are implemented.  The message is designed so
      // the developer immediately knows both how many remain and what action
      // clears it.
      expect(
        scaffoldedIds,
        `${scaffoldedActive.length} active screen(s) still carry a // SCAFFOLDING: marker.\n` +
          "The spec is not content-complete until this list is empty.\n" +
          "This clears as Groups 4-6 replace the scaffold content.\n" +
          `Remaining ids:\n${scaffoldedIds.map((id) => `  ${id}`).join("\n")}\n` +
          `\nPlaceholder screens (excluded from this check): ` +
          placeholderActive.map((i) => i.registryId ?? "<unmatched>").join(", ")
      ).toHaveLength(0);
    }
  );
});

// ---------------------------------------------------------------------------
// I3 — No placeholder screens outside the allowlist
// ---------------------------------------------------------------------------

/**
 * I3 used to pin Security Monitor (R155) as the one permanent placeholder (T5.6 of
 * spec 2026-09-04-cms-connected-services-portal-v2). That screen was dropped on
 * 2026-10-26 (spec 2026-10-26-cs-portal-screen-drops), so the property becomes:
 *
 *   (a) no registry entry is `availability: "placeholder"` unless its id is in
 *       PLACEHOLDER_ALLOWLIST (empty);
 *   (b) the allowlist names only real placeholder entries, so it cannot carry a
 *       stale id that would let a later entry with that id through unexamined;
 *   (c) no screen module App.tsx imports renders PlaceholderPanel itself unless its
 *       entry is allowlisted. The Security Monitor view did exactly that, so a screen
 *       could be a placeholder in practice while its registry entry said "active".
 */
describe("I3 — no placeholder screens outside the allowlist", () => {
  const appSource = readFileSync(APP_TSX, "utf8");
  const inventory = buildScreenInventory(screenImportPaths(appSource));

  it("anti-vacuity: every registry entry declares an availability this guard reads", () => {
    expect(SCREEN_REGISTRY.length).toBeGreaterThan(0);
    for (const entry of SCREEN_REGISTRY) {
      expect(["active", "placeholder"], `id=${entry.id}`).toContain(entry.availability);
    }
  });

  it("no registry entry is availability 'placeholder' unless allowlisted", () => {
    const unlisted = SCREEN_REGISTRY.filter(
      (e) => e.availability === "placeholder" && !PLACEHOLDER_ALLOWLIST.has(e.id),
    ).map((e) => `${e.id} (${e.path})`);
    expect(
      unlisted,
      "These registry entries are placeholders but not in PLACEHOLDER_ALLOWLIST. The " +
        "portal has no placeholder screens since 2026-10-26; adding one is a product " +
        `decision, recorded by adding its id to the allowlist:\n${unlisted.join("\n")}`,
    ).toHaveLength(0);
  });

  it("every allowlisted id is a placeholder entry in the registry (no stale allowlist)", () => {
    const stale = [...PLACEHOLDER_ALLOWLIST].filter(
      (id) => SCREEN_REGISTRY.find((e) => e.id === id)?.availability !== "placeholder",
    );
    expect(stale, "allowlisted ids with no placeholder registry entry").toHaveLength(0);
  });

  it("no screen module renders PlaceholderPanel itself unless its entry is allowlisted", () => {
    // Anti-vacuity: the scan read real sources.
    expect(inventory.filter((info) => info.source.length > 0).length).toBeGreaterThan(20);
    const offenders = inventory
      .filter((info) => PLACEHOLDER_PANEL_IMPORT_RE.test(info.source))
      .filter((info) => !(info.registryId && PLACEHOLDER_ALLOWLIST.has(info.registryId)))
      .map((info) => `${info.filePath} (registry id: ${info.registryId ?? "none"})`);
    expect(
      offenders,
      `Screen modules importing PlaceholderPanel without an allowlisted entry:\n${offenders.join("\n")}`,
    ).toHaveLength(0);
  });

  it("positive control: the import check matches a real PlaceholderPanel import line", () => {
    expect(
      PLACEHOLDER_PANEL_IMPORT_RE.test('import PlaceholderPanel from "../../commons/PlaceholderPanel";'),
    ).toBe(true);
    expect(PLACEHOLDER_PANEL_IMPORT_RE.test('import PageHeader from "../commons/PageHeader";')).toBe(
      false,
    );
  });
});
