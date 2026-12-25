// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Every safety severity on trip detail renders a Badge Cloudscape can color.
//
// Trip detail rendered MEDIUM as <Badge color="yellow">. Badge has no yellow, so it got no
// color class and its white text was near-invisible on white. The check here is the class
// Cloudscape adds for a supported color (`awsui_badge-color-<c>_…`); an unsupported color
// adds none. issues/2026-10-07-trip-medium-severity-badge-invisible/

import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { Badge } from "@cloudscape-design/components";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/contexts/VehicleContext", () => ({ useVehicle: () => ({ setVehicleVin: vi.fn(), vehicleVin: null }) }));
vi.mock("@/components/vehicles/trip-detail/TripMap", () => ({ TripMap: () => null }));
vi.mock("../TripMap", () => ({ TripMap: () => null }));
vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn(() => Promise.resolve(new Response("{}", { status: 404 }))) }));
vi.mock("../../../../config/api", () => ({ getRuntimeConfig: () => ({ apiEndpoint: "https://api.example.com/" }) }));

import TripDetailView from "../TripDetailView";
import { severityBadgeColor, type SeverityLabel } from "../../../../utils/severity";

const LABELS: SeverityLabel[] = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN"];
const COLOR_CLASS = /awsui_badge-color-/;

function badgeClass(el: HTMLElement): string {
  // The text node's nearest element carrying the Badge root class.
  const root = el.closest('[class*="awsui_badge_"]') as HTMLElement | null;
  expect(root).not.toBeNull();
  return root!.className;
}

describe("severityBadgeColor", () => {
  it("the color-class check catches an unsupported color (positive control)", () => {
    render(<Badge color={"yellow" as never}>control-yellow</Badge>);
    expect(badgeClass(screen.getByText("control-yellow"))).not.toMatch(COLOR_CLASS);
  });

  it.each(LABELS)("%s maps to a color Badge supports", (label) => {
    render(<Badge color={severityBadgeColor(label)}>{`badge-${label}`}</Badge>);
    expect(badgeClass(screen.getByText(`badge-${label}`))).toMatch(COLOR_CLASS);
  });

  it("MEDIUM is the severity-medium color", () => {
    expect(severityBadgeColor("MEDIUM")).toBe("severity-medium");
  });

  // The other levels keep the colors trip detail used before (review cycle 1 S2).
  it.each([
    ["CRITICAL", "red"], ["HIGH", "red"], ["MEDIUM", "severity-medium"], ["LOW", "green"], ["UNKNOWN", "grey"],
  ] as const)("%s is %s", (label, color) => {
    expect(severityBadgeColor(label)).toBe(color);
  });
});

describe("trip detail safety badges", () => {
  // One event per severity, in the shapes the trip-detail API sends (catalog numerics as strings
  // plus a canonical label), so both the summary row and each table cell render.
  const EVENTS = [
    { eventId: "e4", severity: "4", eventType: "hard_brake", timestamp: 1791303470400 },
    { eventId: "e3", severity: "3", eventType: "hard_brake", timestamp: 1791303470401 },
    { eventId: "e2", severity: "2", eventType: "hard_brake", timestamp: 1791303470402 },
    { eventId: "e1", severity: "1", eventType: "hard_brake", timestamp: 1791303470403 },
    { eventId: "ex", severity: "weird", eventType: "hard_brake", timestamp: 1791303470404 },
  ];
  const TRIP = {
    tripId: "VEH-1-1791303470397-cc9805",
    vehicleId: "VEH-1",
    startTime: 1791303470,
    endTime: 1791304470,
    status: "completed",
    driverName: "Test Driver",
    driverScore: 80,
    safetyEvents: EVENTS,
  };

  beforeEach(() => {
    globalThis.fetch = vi.fn(() => Promise.resolve(new Response(JSON.stringify(TRIP), { status: 200 }))) as unknown as typeof fetch;
  });

  it("renders every summary badge and every Severity cell with a color class", async () => {
    render(
      <MemoryRouter initialEntries={[`/vehicles/VEH-1/trips/${TRIP.tripId}`]}>
        <Routes>
          <Route path="/vehicles/:vehicleId/trips/:tripId" element={<TripDetailView />} />
        </Routes>
      </MemoryRouter>,
    );
    // Summary row: one badge per non-empty bucket.
    for (const text of ["1 critical", "1 high", "1 medium", "1 low", "1 unknown"]) {
      expect(badgeClass(await screen.findByText(text))).toMatch(COLOR_CLASS);
    }
    // Table Severity cells.
    for (const label of LABELS) {
      const cells = screen.getAllByText(label);
      expect(cells.length).toBeGreaterThan(0);
      for (const cell of cells) expect(badgeClass(cell)).toMatch(COLOR_CLASS);
    }
  });
});
