// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * cmsHeaderBand.test.tsx — the dark page header is Cloudscape's high-contrast header.
 *
 * Replaces the hand-built `.cms-header` band (Header.css) that positioned itself with
 * `width: 100vw; left: 50%; margin-left: -50vw` and ran into the side nav on wide monitors.
 * The replacement is `AppLayout headerVariant="high-contrast"` (breadcrumbs slot) +
 * `ContentLayout headerVariant="high-contrast"` (page title).
 * See issues/2026-10-26-cms-high-contrast-header/.
 *
 * Modelled on the CS portal's pageHeaderBand.test.tsx.
 *
 * What these tests pin (source-scan level):
 *   - AppLayout carries `headerVariant="high-contrast"` and a `breadcrumbs={` slot.
 *   - ContentLayout carries `headerVariant="high-contrast"` and a `header={` slot.
 *   - The screen (routes) renders inside ContentLayout.
 * The rendered geometry (band edge at the nav, first container overlapping the band) is
 * a browser property jsdom cannot measure.
 *
 * CSS guard:
 *   - No stylesheet re-creates the viewport-arithmetic band (100vw / -50vw /
 *     --awsui-main-offset-left / `.cms-header` root selector).
 *
 * Stage 2 additions (2026-10-26):
 *   - "one h1 per page" source scan: all container headers must be h2; KPI Box
 *     values must have tagOverride="div".
 */

import { readFileSync, readdirSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { render, screen } from "@testing-library/react";
import React from "react";
import { describe, expect, it } from "vitest";
import Box from "@cloudscape-design/components/box";

const SRC_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");

const APP_TSX = readFileSync(resolve(SRC_ROOT, "App.tsx"), "utf8");
/** App.tsx source without comments so prose cannot satisfy a structural check. */
const APP_CODE = APP_TSX
  .replace(/\/\*[\s\S]*?\*\//g, "")
  .replace(/^\s*\/\/.*$/gm, "");

// ── Source-scan: shell uses Cloudscape high-contrast mechanism ─────────────────

describe("page header band is Cloudscape's high-contrast header", () => {
  it("AppLayout carries headerVariant high-contrast and the breadcrumbs slot", () => {
    const appLayoutOpen = APP_CODE.indexOf("<AppLayout");
    expect(appLayoutOpen, "AppLayout must be present in App.tsx").toBeGreaterThan(-1);
    // Slice up to the content= prop to stay within AppLayout's own props.
    const contentAt = APP_CODE.indexOf("content={", appLayoutOpen);
    const props = APP_CODE.slice(appLayoutOpen, contentAt);
    expect(props).toMatch(/headerVariant="high-contrast"/);
    expect(props).toMatch(/breadcrumbs=\{/);
  });

  it("ContentLayout carries headerVariant high-contrast and the header slot", () => {
    const clOpen = APP_CODE.indexOf("<ContentLayout");
    expect(clOpen, "ContentLayout must be present in App.tsx").toBeGreaterThan(-1);
    // Scan to the matching > of the ContentLayout opening tag (not a fixed indentation
    // string, which breaks after a reformat).
    let depth = 0;
    let closeAt = clOpen + "<ContentLayout".length;
    for (; closeAt < APP_CODE.length; closeAt++) {
      if (APP_CODE[closeAt] === '{') depth++;
      else if (APP_CODE[closeAt] === '}') depth--;
      else if (APP_CODE[closeAt] === '>' && depth === 0) break;
    }
    const props = APP_CODE.slice(clOpen, closeAt + 1);
    expect(props).toMatch(/headerVariant="high-contrast"/);
    expect(props).toMatch(/header=\{/);
  });

  it("ContentLayout has a data-testid for integration-test targeting", () => {
    expect(APP_TSX).toContain('data-testid="page-content-layout"');
  });

  it("the routes render inside ContentLayout, not outside it", () => {
    // ContentLayout must contain the ProtectedRoute/Routes tree as children.
    const clOpen = APP_CODE.indexOf("<ContentLayout");
    const clClose = APP_CODE.indexOf("</ContentLayout>", clOpen);
    const routesAt = APP_CODE.indexOf("<Routes>", clOpen);
    expect(routesAt).toBeGreaterThan(clOpen);
    expect(routesAt).toBeLessThan(clClose);
  });

  it("getPageConfig is defined at the component level (not inside a nested IIFE)", () => {
    // getPageConfig must appear before the App component's return statement, not inside content={}.
    // Use the App component return's unique opener (`return (\n    <>`) as the boundary.
    const getPageConfigAt = APP_CODE.indexOf("const getPageConfig = (pathname: string)");
    // The App component's return statement opens with `<>` (fragment). Earlier `return (` calls
    // are inside VehicleAwareContentHeader and switch cases — they don't open with `<>`.
    const appReturnAt = APP_CODE.indexOf("return (\n    <>");
    expect(getPageConfigAt).toBeGreaterThan(-1);
    expect(appReturnAt).toBeGreaterThan(-1);
    expect(
      getPageConfigAt,
      "getPageConfig must be hoisted to the component body so AppLayout's breadcrumbs slot can call it"
    ).toBeLessThan(appReturnAt);
  });
});

// ── CSS guard: no stylesheet re-creates the hand-built band ───────────────────
//
// Until 2026-10-26 Header.css drew the dark band with viewport arithmetic
// (`width: 100vw; left: 50%; margin-left: -50vw`). ContentLayout's high-contrast
// header owns the band now; these checks stop a stylesheet from re-creating it.

function findCssFiles(dir: string, acc: string[] = []): string[] {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name !== "node_modules" && entry.name !== "dist") findCssFiles(full, acc);
    } else if (entry.name.endsWith(".css")) {
      acc.push(full);
    }
  }
  return acc;
}

function stripComments(css: string): string {
  return css.replace(/\/\*[\s\S]*?\*\//g, "");
}

const cssFiles = findCssFiles(SRC_ROOT);

describe("no stylesheet re-creates the page header band", () => {
  it("anti-vacuity: finds at least one CSS file under src/", () => {
    expect(cssFiles.length).toBeGreaterThan(0);
  });

  it("Header.css is among the discovered stylesheets (discovery guard)", () => {
    const names = cssFiles.map((f) => f.split("/").pop());
    expect(names).toContain("Header.css");
  });

  it.each(cssFiles.map((f) => [relative(SRC_ROOT, f), f] as [string, string]))(
    "%s — does not position anything from AppLayout's internal offsets or viewport width",
    (_rel, file) => {
      const css = stripComments(readFileSync(file, "utf8"));
      expect(
        css,
        "uses AppLayout's internal --awsui-main-offset-left variable"
      ).not.toMatch(/--awsui-main-offset-left/);

      expect(
        css,
        "sizes something from the viewport width (100vw / -50vw)"
      ).not.toMatch(/-?\d+vw/);

      // .cms-header (root only, not sub-classes like .cms-header-title) re-creates the band root.
      expect(
        css,
        "styles a .cms-header band root selector"
      ).not.toMatch(/\.cms-header(?![-\w])/);
    }
  );

  it("positive control: the checks flag the removed band rule", () => {
    const removed =
      ".cms-header { background-color: #161d26; width: 100vw; left: 50%; margin-left: -50vw; }";
    expect(removed).toMatch(/--awsui-main-offset-left|(-?\d+vw)/);
    expect(removed).toMatch(/\.cms-header(?![-\w])/);
    // Sub-class is NOT blocked (only the root is):
    expect(".cms-header-title { color: red; }").not.toMatch(/\.cms-header(?![-\w])/);
  });
});

// ── CSS guard: inline <style> blocks in *.tsx files ────────────────────────
//
// App.tsx contains a <style>{`...`}</style> block. The guard above only scans
// *.css files; this extends it to template-literal style blocks so that
// band-era viewport-arithmetic rules cannot be re-introduced via JSX.

function findTsxInlineStyles(dir: string, out: Array<{ rel: string; css: string }> = []): Array<{ rel: string; css: string }> {
  for (const e of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, e.name);
    if (e.isDirectory()) {
      if (e.name !== "node_modules" && e.name !== "dist") findTsxInlineStyles(full, out);
    } else if (e.name.endsWith(".tsx") && !e.name.includes(".test.")) {
      const src = readFileSync(full, "utf8");
      // Match ALL <style...>{`...`}</style> template-literal blocks (g flag for matchAll).
      // Also matches <style> tags with attributes (e.g. <style jsx>) so they can't hide
      // viewport-arithmetic rules.
      for (const m of src.matchAll(/<style\b[^>]*>\s*\{`([\s\S]*?)`\}\s*<\/style>/g)) {
        out.push({ rel: relative(SRC_ROOT, full).split("\\").join("/"), css: m[1] });
      }
    }
  }
  return out;
}

const tsxStyleBlocks = findTsxInlineStyles(SRC_ROOT);

describe("no inline <style> block in *.tsx re-creates the page header band", () => {
  it("anti-vacuity: finds at least one inline style block (App.tsx)", () => {
    expect(tsxStyleBlocks.length).toBeGreaterThan(0);
    expect(tsxStyleBlocks.some((b) => b.rel === "App.tsx")).toBe(true);
  });

  it.each(tsxStyleBlocks.map((b) => [b.rel, b.css] as [string, string]))(
    "%s — inline style does not position anything from AppLayout's internal offsets or viewport width",
    (rel, css) => {
      const stripped = stripComments(css);
      expect(stripped, `${rel}: uses AppLayout's internal --awsui-main-offset-left variable`).not.toMatch(/--awsui-main-offset-left/);
      expect(stripped, `${rel}: sizes something from the viewport width (100vw / -50vw)`).not.toMatch(/-?\d+vw/);
      expect(stripped, `${rel}: styles a .cms-header band root selector`).not.toMatch(/\.cms-header(?![-\w])/);
    },
  );
});

// ── One h1 per page ───────────────────────────────────────────────────────────
//
// The page title (PageHeader) is the only h1 the CMS console renders.
// Container headers are h2. KPI metric values use Box variant="h1" typography
// with tagOverride="div" (Box maps variant "h1" to <h1> otherwise).
//
// Exceptions named in H1_ALLOWED:
//   - components/common/PageHeader.tsx — the page title (always h1)
//   - auth/SimpleAuthProvider.tsx — sign-in page h1
//   - index-original.tsx — backup/reference file, not in the active render tree
//
// Cloudscape Wizard allowlist: Wizard renders each step title as h1 via
// InternalHeader with no override prop. All active routed uses are inside Modals.
// EnrollWizard.tsx has no router-level importer and is excluded from the
// enroll-wizard/ directory scan below (adding it here would mask it if ever routed).
// Any new Wizard use fails this test until listed here.

const H1_ALLOWED = new Set([
  "components/common/PageHeader.tsx",
  "auth/SimpleAuthProvider.tsx",
  "index-original.tsx",
]);

const WIZARD_ALLOWED = new Set([
  "components/commons/CreateCampaignWizard.tsx",
  "components/data-processing/OEMIntegrationWizard.tsx",
  "components/data-processing/CreateDecoderManifestWizard.tsx",
  "components/data-products/AddDataProductWizard.tsx",
  // EnrollWizard uses Cloudscape Wizard (renders step titles as h1 via InternalHeader).
  // It has no router-level importer; guarded below by the import-check test (M20b).
  "components/vehicles/enroll-wizard/EnrollWizard.tsx",
]);

function cmsSourceFiles(dir: string, acc: string[] = []): string[] {
  for (const e of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, e.name);
    if (e.isDirectory()) {
      // enroll-wizard/ is now included in the scan; it is in WIZARD_ALLOWED and guarded
      // by the import-check test below so that routing it without a Modal is caught.
      if (e.name !== "node_modules" && e.name !== "__tests__") cmsSourceFiles(full, acc);
    } else if (e.name.endsWith(".tsx") && !e.name.includes(".test.")) {
      // Exclude test files outside __tests__/ (e.g. *.test.tsx in component dirs)
      acc.push(full);
    }
  }
  return acc;
}

/**
 * Returns offending snippets: JSX that renders an h1 outside the allowed files.
 * Catches: raw <h1, tagOverride="h1", variant="h1", variant="awsui-h1-sticky"
 * unless the same tag also has tagOverride="<non-h1>".
 */
function h1Offenders(code: string, rel: string): string[] {
  const out: string[] = [];
  const re = /<h1\b|tagOverride=\{?["']h1["']|variant=\{?["'](?:h1|awsui-h1-sticky)["']/g;
  for (let m = re.exec(code); m; m = re.exec(code)) {
    const start = code.lastIndexOf("<", m.index);
    const tag = code.slice(start, start + 400).split(/\/?>\s*\n/)[0];
    const overridden = /tagOverride=\{?["'](?!h1["'])[a-z0-9]+["']/.test(tag);
    if (m[0].startsWith("variant") && overridden) continue;
    out.push(`${rel}: ${tag.replace(/\s+/g, " ").slice(0, 80)}`);
  }
  return out;
}

describe("one h1 per page — source scan", () => {
  const cmsFiles = cmsSourceFiles(SRC_ROOT);

  it("anti-vacuity: the scan reads the CMS portal's screens", () => {
    expect(cmsFiles.length).toBeGreaterThan(50);
  });

  it(
    "no component outside PageHeader/SignIn renders an h1 " +
      "(Wizard screens allowlisted: Cloudscape renders step titles as h1)",
    () => {
      const offenders = cmsFiles.flatMap((f) => {
        const rel = relative(SRC_ROOT, f).split("\\").join("/");
        if (H1_ALLOWED.has(rel)) return [];
        const code = readFileSync(f, "utf8")
          .replace(/\/\*[\s\S]*?\*\//g, "")
          .replace(/^\s*\/\/.*$/gm, "");
        const usesWizard =
          /<Wizard\b|components\/wizard["']/.test(code) ||
          /import\s*\{[^}]*\bWizard\b[^}]*\}\s*from\s*["']@cloudscape-design\/components["']/.test(
            code,
          );
        const wizard =
          usesWizard && !WIZARD_ALLOWED.has(rel)
            ? [`${rel}: uses Cloudscape Wizard (renders step titles as h1)`]
            : [];
        return [...h1Offenders(code, rel), ...wizard];
      });
      expect(
        offenders,
        'use Header variant="h2" for container headers, or tagOverride="div" on a Box',
      ).toEqual([]);
    },
  );

  it("positive control: the scan flags a container header set to h1", () => {
    const sample = '<Container header={<Header variant="h1">Title</Header>}>';
    expect(h1Offenders(sample, "x.tsx")).toHaveLength(1);
    expect(h1Offenders('<Box variant="h1" tagOverride="div">5</Box>', "x.tsx")).toHaveLength(0);
    expect(
      h1Offenders('<Box variant="h1" tagOverride="h1">5</Box>', "x.tsx").length,
    ).toBeGreaterThan(0);
    expect(h1Offenders("<h1>Title</h1>", "x.tsx")).toHaveLength(1);
    expect(h1Offenders('<Header variant={"h1"}>T</Header>', "x.tsx")).toHaveLength(1);
    expect(h1Offenders('<Header variant="awsui-h1-sticky">T</Header>', "x.tsx")).toHaveLength(1);
  });

  it("a KPI metric value with tagOverride=div is not a heading", () => {
    render(
      <Box variant="h1" tagOverride="div">
        42
      </Box>,
    );
    expect(screen.queryAllByRole("heading", { level: 1 })).toHaveLength(0);
    expect(screen.getByText("42")).toBeTruthy();
  });

  it("WIZARD_ALLOWED has no stale entries (each listed file still uses Wizard)", () => {
    for (const rel of WIZARD_ALLOWED) {
      const code = readFileSync(join(SRC_ROOT, rel), "utf8");
      // Handle multi-line imports: `import { Wizard, ... } from '@cloudscape-design/components'`
      expect(
        code,
        `${rel}: listed in WIZARD_ALLOWED but no longer imports Cloudscape Wizard`,
      ).toMatch(/import\s*\{[^}]*\bWizard\b[^}]*\}\s*from\s*["']@cloudscape-design\/components["']/);
    }
  });

  it("EnrollWizard has no importer outside enroll-wizard/ and test files (M20b caught)", () => {
    // If EnrollWizard is ever routed without a Modal wrapper, it renders an h1 step
    // title per page alongside the ContentLayout h1 — two h1s. Guard this by asserting
    // no non-test file outside enroll-wizard/ imports it.
    // M20b adds an import of EnrollWizard to App.tsx; this assertion catches it.
    // Also catches React.lazy(() => import("...enroll-wizard/EnrollWizard")) patterns.
    const ENROLL_IMPORT = /(?:from\s+|import\(\s*)["'][^"']*enroll-wizard\/EnrollWizard["']/;
    const offenders: string[] = [];
    const walk = (dir: string) => {
      for (const e of readdirSync(dir, { withFileTypes: true })) {
        const full = join(dir, e.name);
        if (e.isDirectory()) {
          if (e.name !== "node_modules" && e.name !== "dist") walk(full);
        } else if (/\.(ts|tsx)$/.test(e.name) && !e.name.includes(".test.")) {
          const rel = relative(SRC_ROOT, full).split("\\").join("/");
          if (rel.startsWith("components/vehicles/enroll-wizard/")) continue;
          const code = readFileSync(full, "utf8");
          if (ENROLL_IMPORT.test(code)) offenders.push(rel);
        }
      }
    };
    walk(SRC_ROOT);
    expect(
      offenders,
      "EnrollWizard imported outside enroll-wizard/ — routing it without a Modal adds a second h1 per page",
    ).toEqual([]);
  });
});

// ── Nested containers fixed (Task 3) ──────────────────────────────────────────
//
// Three screens had tables or tabs nested inside a container of the same name,
// creating a double-border visual artifact:
//   - DriversView: <Container><Table header="Drivers"> → Table gets variant="borderless"
//   - SafetyEventsTable: <Container><Table variant="full-page"> → Table gets variant="borderless"
//   - SystemMonitoringView: <Container><Tabs> → outer Container removed (Tabs render directly)

function readCmsSrc(relPath: string): string {
  return readFileSync(join(SRC_ROOT, relPath), "utf8");
}

describe("nested containers fixed (Task 3)", () => {
  it("DriversView Table is variant=borderless inside its Container", () => {
    const src = readCmsSrc("components/drivers/DriversView.tsx");
    // Find the outer plain Container (no props), extract the content up to its
    // closing tag, then verify variant="borderless" appears on the <Table tag inside it.
    const containerAt = src.indexOf('<Container>');
    expect(containerAt, "outer plain <Container> must be present").toBeGreaterThan(-1);
    const containerClose = src.indexOf('</Container>', containerAt);
    const containerContent = src.slice(containerAt, containerClose + '</Container>'.length);
    const tableAt = containerContent.indexOf('<Table');
    expect(tableAt, "<Table must be inside outer Container").toBeGreaterThan(-1);
    // variant="borderless" must appear on the Table tag (within the container's content)
    expect(containerContent.slice(tableAt)).toMatch(/variant="borderless"/);
  });

  // SafetyEventsTable: superseded by "browser-audit follow-ups" below. The table is a
  // container table when standalone and borderless when `embedded` in a host container.

  it("SystemMonitoringView renders Tabs directly (no outer Container wrapper)", () => {
    const src = readCmsSrc("components/system-monitoring/SystemMonitoringView.tsx");
    // The outer Container was removed; the view returns Tabs directly.
    // A Container import or JSX would indicate the wrapper is back.
    const noComments = src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
    expect(noComments).not.toMatch(/return\s*\(\s*\n\s*<Container/);
  });

  it("positive control: removing borderless from DriversView Table would be flagged", () => {
    // M13 already proves the real assertion catches the mutation; this control
    // tests the Container-slice approach on sample strings.
    const withBorderless =
      '<Container>\n<Table\n  variant="borderless"\n  header={<Header>X</Header>}\n>\n</Table>\n</Container>';
    const withoutBorderless =
      '<Container>\n<Table\n  header={<Header>X</Header>}\n>\n</Table>\n</Container>';
    const cAt1 = withBorderless.indexOf('<Container>');
    const cc1 = withBorderless.slice(cAt1, withBorderless.indexOf('</Container>', cAt1) + '</Container>'.length);
    expect(cc1.slice(cc1.indexOf('<Table'))).toMatch(/variant="borderless"/);
    const cAt2 = withoutBorderless.indexOf('<Container>');
    const cc2 = withoutBorderless.slice(cAt2, withoutBorderless.indexOf('</Container>', cAt2) + '</Container>'.length);
    expect(cc2.slice(cc2.indexOf('<Table'))).not.toMatch(/variant="borderless"/);
  });
});

// ── First block in Container (Task 4) ─────────────────────────────────────────
//
// Screens whose first rendered block is a bare div/spinner must use a Container.
// VehicleDetailView's loading/error states were bare <div> elements; now they
// are wrapped in <Container>.

describe("loading/error states wrapped in Container (Task 4)", () => {
  it("VehicleDetailView loading state uses Container, not a bare div", () => {
    const src = readCmsSrc("components/vehicles/vehicle-detail/VehicleDetailView.tsx");
    const noComments = src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
    // Old: `<div style={{ padding: '20px', textAlign: 'center' }}><Spinner ...`
    // New: `<Container><Box textAlign="center" ...><Spinner ...`
    expect(noComments).not.toMatch(/if\s*\(loading\)[\s\S]{0,100}return\s*\(\s*\n\s*<div/);
    // Slice the if (loading) { ... } block up to its closing brace so the assertion
    // cannot bleed into the if (notFound) { ... } block (which also starts with <Container).
    // This prevents M14b from surviving: a bare <Box> loading return fails the slice check.
    const loadingStart = noComments.indexOf('if (loading) {');
    expect(loadingStart, 'if (loading) block must be present').toBeGreaterThan(-1);
    let depth = 0;
    let i = loadingStart;
    while (i < noComments.length) {
      if (noComments[i] === '{') depth++;
      else if (noComments[i] === '}') { if (--depth === 0) break; }
      i++;
    }
    const loadingBlock = noComments.slice(loadingStart, i + 1);
    // Assert on the first return in the loading block — M14 (an early `return <Spinner />;`
    // ahead of the Container return) survives the general toMatch because the Container
    // return still appears further in the block. Slicing from the first return prevents it.
    const firstReturnAt = loadingBlock.indexOf('return');
    expect(firstReturnAt, 'loading block must contain a return').toBeGreaterThan(-1);
    const fromFirstReturn = loadingBlock.slice(firstReturnAt);
    expect(fromFirstReturn, 'loading branch must return a Container as its first return').toMatch(
      /^return\s*\(\s*\n\s*<Container/
    );
  });

  it("VehicleDetailView not-found and error states use Container, not a bare div", () => {
    const src = readCmsSrc("components/vehicles/vehicle-detail/VehicleDetailView.tsx");
    const noComments = src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
    expect(noComments).not.toMatch(/if\s*\(notFound\)[\s\S]{0,100}return\s*\(\s*\n\s*<div/);
    expect(noComments).not.toMatch(/if\s*\(error\)[\s\S]{0,100}return\s*\(\s*\n\s*<div/);
  });

  it("positive control: a bare div loading state would be flagged; brace scan avoids notFound bleed", () => {
    // Verify the brace-scanning approach on sample strings (M14b protection).
    const extractLoadingBlock = (src: string): string => {
      const start = src.indexOf('if (loading) {');
      if (start < 0) return '';
      let depth = 0, i = start;
      while (i < src.length) {
        if (src[i] === '{') depth++;
        else if (src[i] === '}') { if (--depth === 0) break; }
        i++;
      }
      return src.slice(start, i + 1);
    };
    const bare = `if (loading) {\n    return (\n      <Box textAlign="center">\n        <Spinner />\n      </Box>\n    );\n  }\n  if (notFound) {\n    return (\n      <Container>\n        error\n      </Container>\n    );\n  }`;
    const container = `if (loading) {\n    return (\n      <Container>\n        <Box textAlign="center">\n          <Spinner />\n        </Box>\n      </Container>\n    );\n  }\n  if (notFound) {\n    return (\n      <Container>\n        error\n      </Container>\n    );\n  }`;
    // Bare <Box>: loading block does NOT match Container on first return
    const bareFirstReturnAt = extractLoadingBlock(bare).indexOf('return');
    expect(extractLoadingBlock(bare).slice(bareFirstReturnAt)).not.toMatch(/^return\s*\(\s*\n\s*<Container/);
    // With Container: loading block matches Container on first return
    const containerFirstReturnAt = extractLoadingBlock(container).indexOf('return');
    expect(extractLoadingBlock(container).slice(containerFirstReturnAt)).toMatch(/^return\s*\(\s*\n\s*<Container/);
    // Crucially: bare <Box> doesn't bleed into notFound Container (the old 200-char regex did)
    expect(bare).toMatch(/if\s*\(loading\)[\s\S]{0,200}return\s*\(\s*\n\s*<Container/); // old regex bleeds!
    expect(extractLoadingBlock(bare).slice(bareFirstReturnAt)).not.toMatch(/^return\s*\(\s*\n\s*<Container/);     // first-return check does not
  });
});

// ── Browser-audit follow-ups (orchestrator, 2026-10-26) ────────────────────────
//
// The 1440/1920px browser audit after Stage 2 still found: the Safety page's events
// table (a Container) inside the container-variant tabs, the Device Status Overview's
// two panels as Containers inside it, and System Monitoring's tab strip sitting on the
// band. These pin the fixes.

const codeOf = (rel: string) =>
  readFileSync(join(SRC_ROOT, rel), "utf8")
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^\s*\/\/.*$/gm, "");

describe("browser-audit follow-ups", () => {
  it("SafetyEventsTable has no Container of its own; it is a container table unless embedded", () => {
    const code = codeOf("components/commons/SafetyEventsTable.tsx");
    expect(code).not.toMatch(/<Container\b/);
    expect(code).toMatch(/variant=\{embedded \? "borderless" : "container"\}/);
  });

  it("the two hosts that put SafetyEventsTable inside a container pass `embedded`", () => {
    for (const rel of ["components/safety-alerts/SafetyAlertsPage.tsx", "components/drivers/DriverDetailView.tsx"]) {
      expect(codeOf(rel), `${rel} must render <SafetyEventsTable embedded ...>`).toMatch(
        /<SafetyEventsTable\s+embedded\b/,
      );
    }
  });

  it("Device Status Overview is one container with sections, not containers inside it", () => {
    const code = codeOf("components/iot/DeviceStatusOverview.tsx");
    expect((code.match(/<Container\b/g) ?? []).length).toBe(1);
  });

  it("the no-overlap screens (System Monitoring: tab strip first) are chosen by isNoOverlapRoute", () => {
    const app = codeOf("App.tsx");
    // Pin the call: App.tsx must delegate to isNoOverlapRoute (defined in utils/noOverlapRoute.ts)
    // rather than inlining the startsWith predicate. This ensures the behaviour tests in
    // noOverlapRoute.test.ts guard the predicate, not just the source format.
    expect(app).toMatch(/disableOverlap=\{isNoOverlapRoute\(location\.pathname\)\}/);
  });
});
