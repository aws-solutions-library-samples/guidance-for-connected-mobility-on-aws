// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Dead controls and overclaiming copy (issue 2026-10-02-fi-dead-controls-and-overclaiming-copy):
// - pages with no source say they aren't connected, with no counts, no made-up figures and no
//   buttons;
// - pages show their name once;
// - the nav calls /fleet-rebalancing "Rebalancing".
// Page headers (titles, subtitles, header buttons) are checked in App.pageHeaders.test.ts.

import React from "react";
import { readFileSync } from "fs";
import { resolve } from "path";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("../utils/authFetch", () => ({ authFetch: vi.fn(() => Promise.reject(new Error("offline"))) }));
vi.mock("../config/api", () => ({ getApiEndpoint: () => "https://api.example.com/", isDemoMode: () => false }));

import AnalyticsView from "../components/analytics/AnalyticsView";
import DriverBehaviorView from "../components/analytics/DriverBehaviorView";
import GeofenceEventsView from "../components/analytics/GeofenceEventsView";
import { PmComplianceRollup } from "../components/pm/PmComplianceRollup";
import { NOT_CONNECTED_REASON } from "../components/fleet-intelligence/overview/overviewSources";

const SRC = resolve(__dirname, "..");
const read = (rel: string) => readFileSync(resolve(SRC, rel), "utf8");
/** Source without comments, so a check reads the code, not the notes about what was removed. */
const code = (rel: string) => read(rel).replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");

describe("pages with no source say so", () => {
  it.each([
    // Cost recommendations is now wired to the FI action-queue API.
    ["Analytics & Reports", () => <AnalyticsView />, ["analytics-reports"]],
    ["Driver Behavior", () => <DriverBehaviorView />, ["driver-behavior"]],
    // A stub: it showed 28 geofences, 156 events and 7 violations, all made up
    // (issue 2026-10-02-placeholder-pages-and-edit-fleet-load).
    ["Geofence Events", () => <GeofenceEventsView />, ["geofence-events"]],
  ])("%s: not connected, no count, no figure, no button, no tab", (_name, ui, ids) => {
    const { container } = render(ui());
    for (const id of ids) {
      const panel = screen.getByTestId(id);
      expect(panel.textContent, id).toContain(NOT_CONNECTED_REASON);
      // No count and no made-up figure (Driver Behavior showed 342, 87.5 and 12).
      expect(panel.textContent, id).not.toMatch(/\d/);
      expect(panel.textContent, id).not.toMatch(/coming soon|will be displayed|not yet deployed/i);
    }
    expect(container.querySelectorAll("button, [role='tab'], a")).toHaveLength(0);
    // The page header comes from the shell; the body adds no heading of its own.
    expect(container.querySelectorAll("h1")).toHaveLength(0);
  });

  it("the Telemetry Dashboard and Trip Analytics placeholders, and the unused route table, are gone", () => {
    for (const f of ["components/analytics/TelemetryDashboard.tsx", "components/analytics/TripAnalyticsView.tsx", "routes/UnifiedRoutes.tsx"]) {
      expect(() => read(f), f).toThrow();
    }
  });

  it("the Upload CSV component is gone; AutoApprovalRules is now mounted on the queue screens", () => {
    const tco = read("components/tco/index.ts");
    // AutoApprovalRules is used directly by ActionQueuePanel; it is NOT exported from tco/index.ts.
    expect(tco).not.toMatch(/CsvUpload/);
    // CsvUpload was removed and must not exist.
    expect(() => read("components/tco/CsvUpload.tsx"), "CsvUpload.tsx").toThrow();
    // AutoApprovalRules is now recreated and mounted on the queue screens.
    expect(() => read("components/tco/AutoApprovalRules.tsx"), "AutoApprovalRules.tsx exists").not.toThrow();
  });
});

describe("pages show their name once", () => {
  it("PM Compliance's rollup panel has its own heading, not the page name", async () => {
    render(<PmComplianceRollup />);
    await waitFor(() => expect(screen.getByText("Compliance summary")).toBeInTheDocument());
    expect(screen.queryByText("PM Compliance")).toBeNull();
  });

  it.each([
    ["Edit Fleet", "components/fleets/edit-fleet/EditFleetPage.tsx", "components/fleets/edit-fleet/components/form.tsx"],
  ])("%s renders only its form: no second app chrome, heading or help panel", (_name, page, form) => {
    const p = code(page);
    // The shell supplies the top navigation, breadcrumbs and page title.
    expect(p).not.toMatch(/\b(TopNavigation|AppLayout|BreadcrumbGroup|HelpPanel)\b|TODO/);
    expect(p).not.toMatch(/\bFormHeader\b/);
    const f = code(form);
    expect(f).not.toMatch(/variant="h1"/);
    // The Info link opened the help panel, which is gone.
    expect(f).not.toMatch(/\bInfoLink\b/);
  });
});

describe("nav", () => {
  it("calls /fleet-rebalancing Rebalancing in both nav branches", () => {
    const app = read("App.tsx");
    expect(app).not.toMatch(/Deadhead/);
    const links = [...app.matchAll(/\{ type: 'link' as const, text: '([^']+)', href: '\/fleet-rebalancing' \}/g)].map((m) => m[1]);
    expect(links).toEqual(["Rebalancing", "Rebalancing"]);
  });
});
