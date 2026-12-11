// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// T6.0 red-phase test — spec 2026-10-26-fi-screens-fix-batch Group 6
//
// Asserts that the five System Monitoring list screens are fully hidden:
//   policies  → DevicePolicyList  (/policy-list, /iot-policy-list)
//   users     → DeviceUserList    (/user-list,   /iot-user-list)
//   alarms    → DeviceAlarmList   (/devices/alarms, /iot-alarm-list)
//   subscriptions → DeviceSubscriptionList (/devices/subscriptions, /iot-subscription-list)
//   topics    → DeviceTopicList   (/devices/topics, /iot-topic-list)
//
// Tests in "five screens are hidden" pass after T6.1 completed.
// Tests in "surviving screens are intact" PASS both before and after T6.1 (controls).
// Tests in "no nav links to hidden screens" verify there were never nav links to them.

import { readFileSync, readdirSync } from "fs";
import { resolve } from "path";
import { describe, it, expect, vi } from "vitest";
import React from "react";
import { render, screen } from "@testing-library/react";
import { matchPath, MemoryRouter } from "react-router-dom";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { UI_ROUTES } from "../utils/constants";
import { fallbackPageTitle } from "../utils/routeTitles";
import SystemMonitoringView from "../components/system-monitoring/SystemMonitoringView";
import NotFound from "../components/common/NotFound";

// ── Mocks for SystemMonitoringView child components ───────────────────────────
// Stub out IoT leaf components so the Cloudscape Tabs render (and its tab
// labels) is testable in isolation, without iotMetricsService API calls.
vi.mock("../components/iot/DeviceStatusOverview", () => ({
  default: () => React.createElement("div", { "data-testid": "iot-status-overview-stub" }),
}));
vi.mock("../components/iot/DeviceClientList", () => ({
  default: () => React.createElement("div", { "data-testid": "iot-client-list-stub" }),
}));
vi.mock("../components/iot/DeviceRetainMessageList", () => ({
  default: () => React.createElement("div", { "data-testid": "iot-retain-stub" }),
}));
vi.mock("../components/iot/DeviceRuleList", () => ({
  default: () => React.createElement("div", { "data-testid": "iot-rule-stub" }),
}));
vi.mock("../components/iot/DeviceLogTrace", () => ({
  default: () => React.createElement("div", { "data-testid": "iot-log-stub" }),
}));
vi.mock("../components/iot/OTAManagement", () => ({
  default: () => React.createElement("div", { "data-testid": "iot-ota-stub" }),
}));

const SRC = resolve(__dirname, "..");
const read = (rel: string) => readFileSync(resolve(SRC, rel), "utf8");

/** Strip comments so assertions target code, not commentary. */
const code = (rel: string) =>
  read(rel)
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^\s*\/\/.*$/gm, "");

const APP = code("App.tsx");
const SM  = code("components/system-monitoring/SystemMonitoringView.tsx");

// ─── Route-path constants to check ───────────────────────────────────────────

/** String-literal routes in the first <Routes> block (App.tsx:1406-1440). */
const HIDDEN_STRING_ROUTES = [
  "/devices/topics",
  "/devices/subscriptions",
  "/devices/alarms",
  "/user-list",
  "/policy-list",
] as const;

/**
 * UI_ROUTES constant names used in the second <Routes> block (App.tsx:1442-1480).
 * After T6.1 these should not appear as route `path` attributes in App.tsx.
 */
const HIDDEN_CONST_ROUTES = [
  "IOT_TOPIC_LIST",
  "IOT_SUBSCRIPTION_LIST",
  "IOT_ALARM_LIST",
  "IOT_USER_LIST",
  "IOT_POLICY_LIST",
] as const;

/** Tab labels removed from SystemMonitoringView. */
const REMOVED_TAB_LABELS = [
  "Communication Channels",
  "Subscriptions",          // the IoT subscriptions tab (id: 'subscriptions')
  "System Alerts",
] as const;

/** Tab ids removed from SystemMonitoringView. */
const REMOVED_TAB_IDS = [
  "'topics'",
  "'subscriptions'",
  "'alarms'",
] as const;

// ─── Surviving string-literal routes (control set) ───────────────────────────

/** Routes that must still be present in App.tsx after the five are removed. */
const SURVIVING_STRING_ROUTES = [
  "/devices/overview",         // Status Overview
  "/devices/connections",      // Connected Devices
  "/devices/retain-messages",  // Message Analytics
  "/devices/rules",            // Rules & Processing
  "/devices/logs",             // Diagnostics & Logging
] as const;

/** Tab labels that must still exist in SystemMonitoringView. */
const SURVIVING_TAB_LABELS = [
  "Status Overview",
  "Connected Devices",
  "Message Analytics",
  "Rules & Processing",
  "Diagnostics & Logging",
  "OTA Updates",
] as const;

// ─── Tests ────────────────────────────────────────────────────────────────────

describe("five System Monitoring screens are hidden", () => {

  // ── String-literal routes in the first <Routes> block ─────────────────────

  it.each(HIDDEN_STRING_ROUTES)(
    "App.tsx has no <Route path=%s> (first route block)",
    (route) => {
      expect(APP).not.toContain(`"${route}"`);
    }
  );

  // ── UI_ROUTES constant paths in the second <Routes> block ─────────────────

  it.each(HIDDEN_CONST_ROUTES)(
    "App.tsx has no route using UI_ROUTES.%s (second route block)",
    (constant) => {
      // After removal there must be no `path={UI_ROUTES.IOT_...}` usage.
      expect(APP).not.toContain(`UI_ROUTES.${constant}`);
    }
  );

  // ── Component imports must be gone from App.tsx ───────────────────────────

  it.each([
    "DeviceTopicList",
    "DeviceSubscriptionList",
    "DeviceAlarmList",
    "DeviceUserList",
    "DevicePolicyList",
  ] as const)(
    "App.tsx does not import %s",
    (component) => {
      expect(APP).not.toContain(component);
    }
  );

  // ── SystemMonitoringView tabs ─────────────────────────────────────────────

  it.each(REMOVED_TAB_LABELS)(
    "SystemMonitoringView has no %s tab label",
    (label) => {
      expect(SM).not.toContain(label);
    }
  );

  it.each(REMOVED_TAB_IDS)(
    "SystemMonitoringView has no tab with id %s",
    (tabId) => {
      // Tab definition shape: `id: 'topics'`
      expect(SM).not.toContain(`id: ${tabId}`);
    }
  );

  it.each([
    "DeviceTopicList",
    "DeviceSubscriptionList",
    "DeviceAlarmList",
  ] as const)(
    "SystemMonitoringView does not import %s",
    (component) => {
      expect(SM).not.toContain(component);
    }
  );
});

// ─── Controls: surviving screens must stay intact ─────────────────────────────

describe("surviving System Monitoring screens are intact (controls)", () => {

  it.each(SURVIVING_STRING_ROUTES)(
    "App.tsx retains <Route path=%s>",
    (route) => {
      expect(APP).toContain(`"${route}"`);
    }
  );

  it.each(SURVIVING_TAB_LABELS)(
    "SystemMonitoringView retains %s tab",
    (label) => {
      expect(SM).toContain(label);
    }
  );
});

// ─── Nav: no links to the hidden routes were present ─────────────────────────

describe("side-nav and breadcrumbs have no links to the hidden screens", () => {
  it("side-nav items array has no href to /devices/topics, /devices/subscriptions, or /devices/alarms", () => {
    // Only the string routes that were standalone screen hrefs, not tab paths.
    for (const path of ["/devices/topics", "/devices/subscriptions", "/devices/alarms"]) {
      expect(APP).not.toContain(`href: '${path}'`);
    }
  });

  it("side-nav items array has no href to /user-list or /policy-list", () => {
    expect(APP).not.toContain("href: '/user-list'");
    expect(APP).not.toContain("href: '/policy-list'");
  });

  it("getPageConfig (breadcrumbs) has no case for /user-list or /policy-list", () => {
    // The breadcrumb switch currently has no case for these paths; they'd fall to
    // default. After T6.1, the routes are gone so there's no breadcrumb surface
    // to worry about. This assertion should pass before and after T6.1.
    const switchBody = (() => {
      const start = APP.indexOf("const getPageConfig = (pathname: string)");
      const end   = APP.indexOf("const navActiveHref", start);
      return start > -1 && end > -1 ? APP.slice(start, end) : "";
    })();
    expect(switchBody).not.toContain("'/user-list'");
    expect(switchBody).not.toContain("'/policy-list'");
  });
});

// ─── Behavioural additions ────────────────────────────────────────────────────
//
// Three layers that the source-text grep tests above cannot provide:
//
//  B1. Render SystemMonitoringView with Cloudscape test-utils and enumerate
//      the actual rendered tab labels. A refactor that moves a label into a
//      variable or import still causes the rendered output to carry the string
//      while the source-text grep passes — this test catches that.
//
//  B2. Call fallbackPageTitle() directly: the 10 hidden paths must return
//      'Page not found'; the surviving /devices/* and /iot-* paths must
//      return the shell title.  Guards against someone adding a hidden path
//      back to UNTITLED_ROUTE_PATTERNS (which would make it silently get the
//      shell title instead of the 404 title).
//
//  B3. Apply React Router's matchPath() to every non-wildcard route extracted
//      from App.tsx source: none must match the 10 hidden paths; the control
//      path /devices/overview must match.  Uses matchPath — the same function
//      React Router uses internally — so this is a behavioural routing check,
//      not a string search.
//
// Mutation probes (run before committing; revert after):
//  M1. Re-add a hidden route via UI_ROUTES constant in App.tsx
//      → turns B3 red (and the grep test above red too).
//  M2. Re-add the alarms tab with a variable/computed label in SystemMonitoringView
//      e.g. `const parts = ['System', 'Alerts']; label: parts.join(' ')`
//      → turns B1 red; the grep test ("SystemMonitoringView has no System Alerts
//        tab label") stays GREEN, proving B1 is needed.

// ─── B1: SystemMonitoringView — Cloudscape tab labels ────────────────────────

describe("B1 — SystemMonitoringView tab labels (Cloudscape test-utils)", () => {
  it("renders exactly 6 tab links; hidden labels absent; 6 surviving labels present", () => {
    render(React.createElement(SystemMonitoringView));

    const tabsWrapper = createWrapper(document.body).findTabs();
    expect(
      tabsWrapper,
      "Cloudscape Tabs component not found in SystemMonitoringView render",
    ).not.toBeNull();

    const tabLinks = tabsWrapper!.findTabLinks();
    const labels = tabLinks.map((link) => link.getElement().textContent?.trim() ?? "");

    // ── Hidden labels must not appear ─────────────────────────────────────
    expect(
      labels,
      `hidden label present; all tabs: ${JSON.stringify(labels)}`,
    ).not.toContain("Communication Channels");
    expect(
      labels,
      `hidden label present; all tabs: ${JSON.stringify(labels)}`,
    ).not.toContain("Subscriptions");
    expect(
      labels,
      `hidden label present; all tabs: ${JSON.stringify(labels)}`,
    ).not.toContain("System Alerts");

    // ── All six surviving labels must appear ──────────────────────────────
    for (const expected of [
      "Status Overview",
      "Connected Devices",
      "Message Analytics",
      "Rules & Processing",
      "Diagnostics & Logging",
      "OTA Updates",
    ] as const) {
      expect(
        labels,
        `expected tab "${expected}" not found; all tabs: ${JSON.stringify(labels)}`,
      ).toContain(expected);
    }

    // ── Exactly 6 tabs (no hidden ones re-added) ──────────────────────────
    expect(
      labels.length,
      `expected 6 tabs, got ${labels.length}: ${JSON.stringify(labels)}`,
    ).toBe(6);
  });
});

// ─── B2: fallbackPageTitle — 10 hidden paths return 'Page not found' ─────────

describe("B2 — fallbackPageTitle: hidden paths return 'Page not found'", () => {
  /** All 10 paths whose routes were removed in spec 2026-10-26-fi-screens-fix-batch G6. */
  const HIDDEN_PATHS = [
    // String-literal paths removed from App.tsx's first <Routes> block
    "/devices/topics",
    "/devices/subscriptions",
    "/devices/alarms",
    "/user-list",
    "/policy-list",
    // UI_ROUTES constant paths removed from App.tsx's second <Routes> block
    "/iot-topic-list",
    "/iot-subscription-list",
    "/iot-alarm-list",
    "/iot-user-list",
    "/iot-policy-list",
  ] as const;

  /** A representative sample of routes that ARE registered and have no
   *  getPageConfig case — they receive the shell title, not the 404 title. */
  const SURVIVING_PATHS = [
    "/devices/overview",
    "/devices/connections",
    "/devices/retain-messages",
    "/devices/rules",
    "/devices/logs",
    "/iot-status-overview",
    "/iot-client-list",
    "/iot-retain-message-list",
    "/iot-rule-list",
    "/iot-log-trace",
  ] as const;

  it.each(HIDDEN_PATHS)(
    "fallbackPageTitle('%s') is 'Page not found' (hidden path has no registered route)",
    (path) => {
      expect(fallbackPageTitle(path)).toBe("Page not found");
    },
  );

  it.each(SURVIVING_PATHS)(
    "fallbackPageTitle('%s') is shell title (surviving route still registered)",
    (path) => {
      expect(fallbackPageTitle(path)).toBe("Connected Mobility Intelligence");
    },
  );
});

// ─── B3: App.tsx routes — no non-wildcard Route matches any hidden path ───────

describe("B3 — App.tsx routes: hidden paths fall through to path='*' (NotFound)", () => {
  /**
   * Extracts every <Route path="..."> literal string and every
   * <Route path={UI_ROUTES.KEY}> resolved value from a source string.
   * Mirrors extractRoutePaths from App.routes.test.tsx; kept local so
   * this file has no cross-test-file dependency.
   */
  function extractRoutePaths(source: string): Set<string> {
    const paths = new Set<string>();
    // Form 1: <Route path="/literal" ...>
    for (const m of source.matchAll(/<Route\s+path="([^"]+)"/g)) paths.add(m[1]);
    // Form 2: <Route path={UI_ROUTES.KEY} ...>
    for (const m of source.matchAll(/<Route\s+path=\{UI_ROUTES\.([A-Z_][A-Z0-9_]*)\}/g)) {
      const v = (UI_ROUTES as Record<string, string>)[m[1]];
      if (typeof v === "string") paths.add(v);
    }
    return paths;
  }

  const appSource = read("App.tsx"); // `read` is the module-scope helper above
  const registeredPaths = extractRoutePaths(appSource);
  const nonWildcard = [...registeredPaths].filter((r) => r !== "*");

  it("extracts > 20 non-wildcard routes (guards against silent empty extraction)", () => {
    expect(
      nonWildcard.length,
      `extractRoutePaths found only ${nonWildcard.length} routes; the extraction may be broken`,
    ).toBeGreaterThan(20);
  });

  const ALL_HIDDEN = [
    "/devices/topics",
    "/devices/subscriptions",
    "/devices/alarms",
    "/user-list",
    "/policy-list",
    "/iot-topic-list",
    "/iot-subscription-list",
    "/iot-alarm-list",
    "/iot-user-list",
    "/iot-policy-list",
  ] as const;

  it.each(ALL_HIDDEN)(
    "no non-wildcard route in App.tsx matches '%s' → falls through to path='*' (NotFound)",
    (hiddenPath) => {
      const matched = nonWildcard.filter((r) => matchPath(r, hiddenPath) !== null);
      expect(
        matched,
        `Route(s) matching "${hiddenPath}" still present in App.tsx: ${JSON.stringify(matched)}. ` +
          `Remove the corresponding <Route path="..." /> entry.`,
      ).toHaveLength(0);
    },
  );

  it("control: '/devices/overview' HAS a registered non-wildcard route", () => {
    const matched = nonWildcard.filter((r) => matchPath(r, "/devices/overview") !== null);
    expect(
      matched.length,
      "'/devices/overview' should have a registered route — check if the control route was removed",
    ).toBeGreaterThan(0);
    expect(matched).toContain("/devices/overview");
  });

  // ── DOM confirmation: the catch-all renders NotFound content ─────────────
  //
  // Proves that the wildcard route in App.tsx is wired to a component that
  // shows "Page Not Found" text — so "falls through to path='*'" means the
  // user sees a 404 page, not a blank.
  it("App.tsx has path='*' wired to <NotFound /> and NotFound renders 'Page Not Found' text", () => {
    // Wildcard route is registered (catches hidden paths rather than rendering blank).
    expect(registeredPaths.has("*")).toBe(true);
    expect(APP).toContain(`path="*" element={<NotFound />}`);
    // NotFound uses useNavigate; wrap in MemoryRouter.
    // NotFound itself provides HelpPanelProvider, so no extra wrapper is needed.
    const { unmount } = render(
      React.createElement(MemoryRouter, null, React.createElement(NotFound)),
    );
    expect(screen.getByText("Page Not Found")).toBeInTheDocument();
    expect(screen.getByText("404")).toBeInTheDocument();
    unmount();
  });
});

// ─── W1: src-wide scan — no production file imports the five hidden list components ──
//
// Guards against P4-style refactors: any non-test file that adds a static
// import or dynamic import() of one of the five hidden components is caught,
// regardless of whether it is rendered from App.tsx or from another component.
//
// Limit: specifiers built at runtime or matched by a glob pattern (e.g.
// `import.meta.glob('./*List.tsx')` or `import(\`./\${name}.tsx\`)`) are not
// seen by a name scan and are not caught here.
//
// Anti-vacuity: (a) the walk covers > 100 non-test files, and (b) all five
// component files are found — proving the iot/ directory is reached.

describe("W1 — no production file imports the five hidden list components", () => {
  const HIDDEN_COMPONENT_NAMES = [
    "DeviceTopicList",
    "DeviceSubscriptionList",
    "DeviceAlarmList",
    "DeviceUserList",
    "DevicePolicyList",
  ] as const;

  /** All JS/TS source files under src/ (paths relative to SRC). */
  const allRelPaths = (readdirSync(SRC, { recursive: true }) as string[]).filter(
    (p) => /\.[cm]?[jt]sx?$/.test(p),
  );

  /** The five hidden component files (excluded from the import check; used for anti-vacuity). */
  const componentFilePaths = allRelPaths.filter((p) =>
    HIDDEN_COMPONENT_NAMES.some((c) => p.endsWith(`/${c}.tsx`)),
  );

  /** Subject files: non-test, non-component-file source files. */
  const subjectPaths = allRelPaths.filter((p) => {
    if (p.startsWith("__tests__/") || p.includes("/__tests__/")) return false;
    if (p.includes(".test.") || p.includes(".spec.")) return false;
    if (HIDDEN_COMPONENT_NAMES.some((c) => p.endsWith(`/${c}.tsx`))) return false;
    return true;
  });

  /**
   * Matches a static `from '...ComponentName'` or dynamic `import('...ComponentName')`.
   * Catches both relative and absolute specifiers that end with one of the five names,
   * with or without a file extension (e.g. `'./DeviceAlarmList.tsx'`).
   * The import() alternative accepts single quotes, double quotes, and backticks.
   */
  const IMPORT_PATTERN =
    /(?:from\s+['"][^'"]*Device(?:Topic|Subscription|Alarm|User|Policy)List(?:\.[cm]?[jt]sx?)?['"]|import\s*\(\s*['"`][^'"`]*Device(?:Topic|Subscription|Alarm|User|Policy)List(?:\.[cm]?[jt]sx?)?['"`]\s*\))/;

  it("scans > 100 non-test source files (anti-vacuity: src/ walk is not empty)", () => {
    expect(
      subjectPaths.length,
      `Only found ${subjectPaths.length} non-test source files; the readdirSync walk may be broken`,
    ).toBeGreaterThan(100);
  });

  it("finds all five hidden component files in the full scan (anti-vacuity: iot/ directory is reached)", () => {
    expect(componentFilePaths.length).toBe(5);
    for (const name of HIDDEN_COMPONENT_NAMES) {
      expect(
        componentFilePaths.some((p) => p.endsWith(`/${name}.tsx`)),
        `${name}.tsx was not found in the src/ walk`,
      ).toBe(true);
    }
  });

  it("no non-component non-test source file statically or dynamically imports any hidden list component", () => {
    const violators: string[] = [];
    for (const rel of subjectPaths) {
      const src = read(rel);
      if (IMPORT_PATTERN.test(src)) violators.push(rel);
    }
    expect(
      violators,
      `These files import a hidden list component:\n${violators.join("\n")}`,
    ).toHaveLength(0);
  });
});
