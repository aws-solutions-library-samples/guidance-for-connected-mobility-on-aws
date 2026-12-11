// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia, Tasks 2.1-2.3 (Phase A items A1-A3).
//
// Source guards for the three honesty defects the vehicle detail page carried
// on the public CMS URL. Each assertion names the specific construct that
// produced a false answer, so reintroducing it fails here.
//
// Phase B (Task 4.3) split the page into a container, a header and one file per
// tab. The guards scan all of them: a guard that read only the container would
// pass vacuously once the content it guards had moved into a tab.

import { describe, it, expect } from 'vitest';
import * as fs from 'fs';
import * as path from 'path';

const DIR = path.resolve(__dirname, '..');
const PAGE_FILES = [
  'VehicleDetailView.tsx',
  'VehicleDetailHeader.tsx',
  'tabRedirects.ts',
  ...fs.readdirSync(path.join(DIR, 'tabs')).filter((f) => f.endsWith('.tsx')).map((f) => path.join('tabs', f)),
];
const PAGE_SRC = PAGE_FILES.map((f) => fs.readFileSync(path.join(DIR, f), 'utf8')).join('\n');

describe('VehicleDetailView — Phase A honesty guards', () => {
  it('scans the container, the header and every tab file', () => {
    // Anti-vacuity: the seven tab files of D3 must all be in the scan.
    for (const tab of ['Overview', 'TripsSafety', 'Diagnostics', 'ServiceRecalls', 'Commands', 'Details', 'Simulation']) {
      expect(PAGE_FILES).toContain(path.join('tabs', `${tab}Tab.tsx`));
    }
  });

  // A1 — recalls
  it('does not import the retired recall data file (A1)', () => {
    expect(PAGE_SRC).not.toMatch(/nhtsaRecall/);
  });

  // A2 — warranty
  it('carries no hardcoded warranty vehicle list (A2)', () => {
    expect(PAGE_SRC).not.toMatch(/warrantyVehicles/);
  });

  it('carries no array literal keyed on vehicle ids (A2)', () => {
    // The warranty hardcode was ['VEH-0049', 'VEH-0026', ...]. Any array whose
    // first element is a VEH- id literal is the same defect class.
    expect(PAGE_SRC).not.toMatch(/\[\s*['"]VEH-[A-Za-z0-9-]+['"]/);
  });

  it('has no "Warranty Claims" tile or Warranty tab (A2)', () => {
    expect(PAGE_SRC).not.toMatch(/Warranty Claims/);
    expect(PAGE_SRC).not.toMatch(/['"]warranty['"]\s*:\s*\{\s*label/);
    expect(PAGE_SRC).not.toMatch(/id:\s*["']warranty["']/);
    expect(PAGE_SRC).not.toMatch(/VehicleWarrantyWidget/);
  });

  it('VehicleWarrantyWidget.tsx no longer exists (A2)', () => {
    expect(fs.existsSync(path.join(DIR, 'VehicleWarrantyWidget.tsx'))).toBe(false);
  });

  it('redirects an old ?tab=warranty bookmark to Service & Recalls (A2, Task 4.2)', () => {
    expect(PAGE_SRC).toMatch(/warranty:\s*['"]service-recalls['"]/);
  });

  // A3 — dead link
  it('has no dead "off-board signal coverage" link (A3)', () => {
    expect(PAGE_SRC).not.toMatch(/off-board signal coverage/i);
    expect(PAGE_SRC).not.toMatch(/#signal-coverage/);
  });
});


// ── Group 6, Task 6.1 — dropped surfaces deleted (D13) ──────────────────────
//
// Each file listed in the task was removed. These assertions prevent silent
// reintroduction via a rename or a new create.

describe('VehicleDetailView — Group 6 dropped-surface guards (D13)', () => {
  const DROPPED_FILES = [
    'VehicleFinancialWidget.tsx',
    'GeofenceWidget.tsx',
    'GeofenceMapModal.tsx',
    'RouteMapModal.tsx',
    'SimulationLogViewer.tsx',
    'VehicleRecallWidget.tsx',
  ];

  it.each(DROPPED_FILES)('%s no longer exists on disk (Task 6.1)', (filename) => {
    expect(fs.existsSync(path.join(DIR, filename))).toBe(false);
  });

  it('OverviewTab.tsx no longer imports VehicleFinancialWidget (Task 6.1)', () => {
    const src = fs.readFileSync(path.join(DIR, 'tabs', 'OverviewTab.tsx'), 'utf8');
    expect(src).not.toContain('VehicleFinancialWidget');
  });

  it('index.ts no longer re-exports RouteMapModal (Task 6.1)', () => {
    const src = fs.readFileSync(path.join(DIR, 'index.ts'), 'utf8');
    expect(src).not.toContain('RouteMapModal');
  });
});


// ── Group 6, Task 6.1b — dead vehicle affordances removed ───────────────────

describe('VehicleDetailView — Task 6.1b dead-affordance guards', () => {
  const APP_SRC = (() => {
    const srcDir = path.resolve(__dirname, '..', '..', '..', '..'); // src/
    return fs.readFileSync(path.join(srcDir, 'App.tsx'), 'utf8');
  })();

  it('getPageConfig vehicle branch (with ungated Delete) is gone from App.tsx', () => {
    // The removed branch used pathname.startsWith('/vehicles/management/').
    // The trip-summary branch uses pathname.match( so it is not accidentally caught.
    // VehicleAwareContentHeader (Stage 2) also uses startsWith, but it is defined OUTSIDE
    // the getPageConfig function body — the slice below ends at the Route context comment.
    const gpcStart = APP_SRC.indexOf('const getPageConfig = (pathname: string)');
    expect(gpcStart).toBeGreaterThan(-1);
    const markerIdx = APP_SRC.indexOf('// ── Route context for VehicleAwareContentHeader', gpcStart);
    expect(markerIdx, 'Route context comment must follow getPageConfig in App.tsx').toBeGreaterThan(-1);
    const gpcBody = APP_SRC.slice(gpcStart, markerIdx);
    // The removed vehicle branch was: pathname.startsWith('/vehicles/management/')
    expect(gpcBody).not.toMatch(/pathname\.startsWith\(['"]\/vehicles\/management\//);
  });

  it('no authFetch call with a delete-method option inside getPageConfig body (6.1b ungated Delete removed)', () => {
    // The removed branch called authFetch(url, { method: 'delete' }) (case-insensitive).
    // Mutation R2: restoring the branch with authFetch+delete (lowercase) survived the
    // old "not.toContain('DELETE')" guard. This guard catches it.
    const gpcStart = APP_SRC.indexOf('const getPageConfig = (pathname: string)');
    expect(gpcStart).toBeGreaterThan(-1);
    const markerIdx = APP_SRC.indexOf('// ── Route context for VehicleAwareContentHeader', gpcStart);
    expect(markerIdx, 'Route context comment must follow getPageConfig in App.tsx').toBeGreaterThan(-1);
    const gpcBody = APP_SRC.slice(gpcStart, markerIdx);
    // Review Cycle 11 C1: no shape assumption about the call (a `)` inside the URL
    // expression defeated `[^)]*`). Any delete method, and the removed branch's title,
    // fail the guard wherever they appear in getPageConfig.
    expect(gpcBody).not.toMatch(/['"]?method['"]?:\s*['"`]delete['"`]/i);
    expect(gpcBody).not.toContain("'Delete Vehicle'"); // review Cycle 12 S2; 'Delete Fleet' is legitimate
    expect(gpcBody).not.toContain('Vehicle Details - ');
  });

  it('"Retry enrollment" button no longer exists in OEM1EnrollmentPanel.tsx', () => {
    const src = fs.readFileSync(path.join(DIR, 'OEM1EnrollmentPanel.tsx'), 'utf8');
    expect(src).not.toContain('retry-enrollment-btn');
    // Check there's no JSX button rendering the text (comments don't count)
    expect(src).not.toMatch(/<Button[^>]*>\s*Retry enrollment\s*<\/Button>/);
  });

  it('"View enrollment history" link no longer exists in OEM1EnrollmentPanel.tsx', () => {
    const src = fs.readFileSync(path.join(DIR, 'OEM1EnrollmentPanel.tsx'), 'utf8');
    expect(src).not.toContain('enrollment-history-link');
    // The original link anchored to #enrollment-history-*. Check for the href attribute form
    // to avoid firing on the comment that documents the removal.
    // Mutation R3 (R3 cycle-10a): restoring the link without data-testid survived
    // the old test-id check. This guard catches the href form.
    expect(src).not.toMatch(/href=.*#enrollment-history/);
    // Belt-and-suspenders: no JSX link rendering the text (comments excluded)
    expect(src).not.toMatch(/>View enrollment history</);
  });
});
