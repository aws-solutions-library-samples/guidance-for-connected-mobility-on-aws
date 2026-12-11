// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * App.vehicle-header.test.ts — Stage 2: VehicleAwareContentHeader shows the
 * vehicle VIN / driver name as the page title, reads from VehicleContext, and
 * carries no page-level write buttons (those live in VehicleDetailHeader,
 * spec 2026-09-30-cms-vehicle-detail-ia D4).
 *
 * Stage 1 left a static "Vehicle Details" string in the ContentLayout header;
 * Stage 2 replaces that with VehicleAwareContentHeader which calls useVehicle()
 * and renders vehicleVin (or vehicleId fallback) as the title.
 *
 * Reads App.tsx as a string, like App.routes.test.tsx. Rendering the full App
 * needs the whole provider tree; the structural properties here are literals in
 * the source that are faster and less flaky to pin this way.
 */

import { readFileSync } from 'fs';
import { resolve } from 'path';
import { describe, expect, it } from 'vitest';

const SRC = readFileSync(resolve(__dirname, './App.tsx'), 'utf8');
// VehicleAwareContentHeader and VehicleAwareBreadcrumbs are now in their own module.
const HEADER_SRC = readFileSync(resolve(__dirname, './components/common/VehicleAwareHeader.tsx'), 'utf8');

/** Extract the VehicleAwareContentHeader component source. */
function vehicleAwareContentHeaderSource(): string {
  const start = HEADER_SRC.indexOf('export const VehicleAwareContentHeader:');
  expect(start, 'VehicleAwareContentHeader must be defined in VehicleAwareHeader.tsx').toBeGreaterThan(-1);
  const end = HEADER_SRC.indexOf('\n};', start) + 3;
  return HEADER_SRC.slice(start, end);
}

/** Extract the VehicleAwareBreadcrumbs component source. */
function vehicleAwareBreadcrumbsSource(): string {
  const start = HEADER_SRC.indexOf('export const VehicleAwareBreadcrumbs:');
  expect(start, 'VehicleAwareBreadcrumbs must be defined in VehicleAwareHeader.tsx').toBeGreaterThan(-1);
  const end = HEADER_SRC.indexOf('\n};', start) + 3;
  return HEADER_SRC.slice(start, end);
}

/** Extract the App body's route variables + headerActions computation. */
function appContextSection(): string {
  const start = SRC.indexOf('const isVehicleDetail = ');
  expect(start, 'Route context block must be present in App.tsx').toBeGreaterThan(-1);
  const end = SRC.indexOf('headerActions}', start) + 'headerActions}'.length;
  return SRC.slice(start, end);
}

describe('VehicleAwareContentHeader — vehicle detail branch', () => {
  it('reads vehicleVin from useVehicle() — title is never static "Vehicle Details"', () => {
    const src = vehicleAwareContentHeaderSource();
    expect(src).toContain('useVehicle()');
    expect(src).toContain('vehicleVin');
    // No static string "Vehicle Details" — must use the dynamic VIN
    const codeNoComments = src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
    expect(codeNoComments).not.toContain('"Vehicle Details"');
  });

  it('renders no page-level write buttons for vehicle detail (VehicleDetailHeader owns those)', () => {
    const src = vehicleAwareContentHeaderSource();
    const codeNoComments = src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
    for (const label of ['Edit Vehicle', 'View Trips', 'Delete Vehicle']) {
      expect(codeNoComments, `should not contain removed button "${label}"`).not.toContain(label);
    }
  });

  it('App body computes headerActions from config.buttons', () => {
    // The buttons value is computed in App body using config.buttons so
    // App.headerButtons.test scanner can validate it via the `config.` exclusion.
    const section = appContextSection();
    const code = section.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
    expect(code).toContain('renderHeaderButtons(config.buttons)');
    expect(code).toContain('headerActions');
  });
});

describe('VehicleAwareContentHeader — driver detail branch', () => {
  it('reads driverName from useVehicle() for driver detail pages', () => {
    const src = vehicleAwareContentHeaderSource();
    expect(src).toContain('driverName');
    expect(src).toContain('driverIdFromPath');
  });
});

describe('VehicleAwareBreadcrumbs — breadcrumb trail uses vehicleVin/driverName', () => {
  it('reads vehicleVin and driverName from useVehicle()', () => {
    const src = vehicleAwareBreadcrumbsSource();
    expect(src).toContain('useVehicle()');
    expect(src).toContain('vehicleVin');
    expect(src).toContain('driverName');
  });

  it('vehicle detail trail includes the vehicles route and the VIN', () => {
    const src = vehicleAwareBreadcrumbsSource();
    expect(src).toContain('VEHICLE_MANAGEMENT');
    expect(src).toContain('vehicleVin ?? vehicleIdFromPath');
  });

  it('driver detail trail includes /drivers and the driver name', () => {
    const src = vehicleAwareBreadcrumbsSource();
    expect(src).toContain("href: '/drivers'");
    expect(src).toContain('driverName ?? driverIdFromPath');
  });
});

describe('ContentLayout header uses VehicleAwareContentHeader (not static "Vehicle Details")', () => {
  it('ContentLayout header renders VehicleAwareContentHeader component', () => {
    expect(SRC).toContain('<VehicleAwareContentHeader');
  });

  it('ContentLayout header does not contain a static "Vehicle Details" string in the header prop', () => {
    const clOpen = SRC.indexOf('<ContentLayout');
    const clClose = SRC.indexOf('</ContentLayout>', clOpen);
    const clSource = SRC.slice(clOpen, clClose);
    const code = clSource.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
    expect(code).not.toContain('"Vehicle Details"');
  });
});

describe('App.tsx — onHelpClick wiring (Warning fix, catches M6 and M7)', () => {
  it('VehicleAwareContentHeader receives onHelpClick prop from App.tsx (M6 caught)', () => {
    // M6 drops `onHelpClick={onHelpClick}\n` from the JSX; this source scan catches it.
    expect(SRC).toContain('onHelpClick={onHelpClick}');
  });

  it('onHelpClick calls setToolsContent so the tools panel gets content (M7 caught)', () => {
    // M7 drops `setToolsContent(helpContent);\n` from the onHelpClick body.
    // Extract the onHelpClick function body up to its closing `};`
    const start = SRC.indexOf('const onHelpClick = () => {');
    expect(start, 'onHelpClick must be defined in App.tsx').toBeGreaterThan(-1);
    const end = SRC.indexOf('\n  };', start);
    const body = SRC.slice(start, end);
    expect(body).toContain('setToolsContent(helpContent)');
    expect(body).toContain('setToolsOpen(true)');
  });
});

describe('App.tsx — /drivers/ trailing-slash fix (Suggestion, catches M21)', () => {
  it('isDriverDetail check uses filter(Boolean) to exclude a trailing-slash path (M21 caught)', () => {
    // M21 reverts `filter(Boolean).length > 1` to `length > 2`.
    // A path '/drivers/' split('/').filter(Boolean) = ['drivers'] (length 1, not > 1)
    // without filter(Boolean): ['', 'drivers', ''] (length 3, which is > 2 — a false positive).
    expect(SRC).toMatch(/location\.pathname\.split\('\/'\)\.filter\(Boolean\)\.length > 1/);
  });
});
