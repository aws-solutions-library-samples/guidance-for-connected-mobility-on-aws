// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Fleet Map and Geofence Events look fixes (prompt 291 stage 2; rows in
// .kiro/specs/2026-12-12-geofencing/design/look-p291.md). Map drawing needs maplibre-gl, which jsdom lacks, so
// map rows are checked on the pure helpers and the source; the events page is rendered.

import React from "react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { act, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import {
  fanOffsets, sharedNames, groupLabels, anchorKey, FenceBadge, FENCE_COLOR, FAN_STEP_PX, FENCE_LABEL_MIN_ZOOM,
} from "../vehicle-map/fenceMarkers";

const mockGet = vi.fn();
vi.mock("../../../api/criticalEventsClient", () => ({
  getGeofenceEvents: (q: unknown) => mockGet(q),
  getVehicleCriticalEvents: vi.fn(),
}));
import GeofenceEventsView from "../../analytics/GeofenceEventsView";
import { canEditFences } from "../vehicle-map/geofenceList";

const SRC = resolve(__dirname, "../../..");
const MAP = readFileSync(resolve(SRC, "components/fleets/vehicle-map/FleetVehicleMapView.tsx"), "utf8");
const EVENTS = readFileSync(resolve(SRC, "components/analytics/GeofenceEventsView.tsx"), "utf8");

describe("fence badges (M2, M4, M5)", () => {
  const A = { lat: 39.7, lng: -105 };
  const B = { lat: 47.6062, lng: -122.3321 };

  it("a lone fence stays at its centre", () => {
    expect(fanOffsets([A])).toEqual([[0, 0]]);
  });

  it("fences sharing a centre fan out around it, each at a different offset", () => {
    expect(fanOffsets([A, B, { ...A }])).toEqual([[-FAN_STEP_PX / 2, 0], [0, 0], [FAN_STEP_PX / 2, 0]]);
    const three = fanOffsets([A, A, A]).map(([x]) => x);
    expect(new Set(three).size).toBe(3);
    expect(three).toEqual([-FAN_STEP_PX, 0, FAN_STEP_PX]);
  });

  it("an undrawable fence (no anchor) gets no offset and doesn't join a group", () => {
    expect(fanOffsets([A, null, A])).toEqual([[-FAN_STEP_PX / 2, 0], [0, 0], [FAN_STEP_PX / 2, 0]]);
  });

  it("anchors about a metre apart share a key; 100 m apart don't", () => {
    expect(anchorKey({ lat: 39.700001, lng: -105 })).toBe(anchorKey(A));
    expect(anchorKey({ lat: 39.701, lng: -105 })).not.toBe(anchorKey(A));
  });

  it("the tooltip lists every fence at the same place", () => {
    expect(sharedNames([A, B, A], ["one", "two", "three"], 0)).toEqual(["one", "three"]);
    expect(sharedNames([A, B, A], ["one", "two", "three"], 1)).toEqual(["two"]);
  });

  it("the badge is an SVG, not an emoji, and shows a label only when given one", () => {
    const { container, rerender } = render(<FenceBadge label={null} />);
    expect(container.querySelector("svg")).not.toBeNull();
    expect(container.textContent).toBe("");
    rerender(<FenceBadge label="Depot North" />);
    expect(container.textContent).toBe("Depot North");
  });

  it("fences sharing a centre get one label, '<first> +N', so labels never stack (review c1 W5)", () => {
    expect(groupLabels([A, B, A, A], ["one", "two", "three", "four"])).toEqual(["one +2", "two", null, null]);
    expect(groupLabels([A, null], ["one", "two"])).toEqual(["one", null]);
  });

  it("the map draws badges with the fan offset and labels from FENCE_LABEL_MIN_ZOOM, and no 🎯", () => {
    expect(MAP).not.toMatch(/🎯\s*\n\s*<\/div>/);
    expect(MAP).toMatch(/<Marker key=\{gf\.geofenceId\} longitude=\{anchor\.lng\} latitude=\{anchor\.lat\} offset=\{fenceDraw\.fan\[i\]\}>/);
    expect(MAP).toMatch(/<FenceBadge label=\{viewState\.zoom >= FENCE_LABEL_MIN_ZOOM \? fenceDraw\.labels\[i\] : null\} \/>/);
    expect(FENCE_LABEL_MIN_ZOOM).toBe(10);
  });
});

describe("fence colours (M3)", () => {
  it("saved fences are Cloudscape blue and solid; the draft is dashed", () => {
    expect(FENCE_COLOR).toBe("#0972d3");
    expect(MAP).not.toMatch(/#ff6b6b/);
    expect(MAP).toMatch(/<Layer id="geofence-border" type="line" paint=\{\{\s*'line-color': FENCE_COLOR, 'line-width': FENCE_LINE_WIDTH\s*\}\} \/>/);
    expect(MAP).toMatch(/id="geofence-draft-border"[^\n]*'line-dasharray': DRAFT_DASH/);
  });
});

describe("toolbar and editor (M7 labels, M8)", () => {
  it("layer toggles have no emoji in their labels", () => {
    expect(MAP).not.toMatch(/🔴|🟣/);
  });

  it("zoom buttons move left while the fence editor is open", () => {
    expect(MAP).toMatch(/<NavigationControl key=\{fenceEditorOpen \? "nav-left" : "nav-right"\} position=\{fenceEditorOpen \? "top-left" : "top-right"\} \/>/);
  });

  it("the zoom control remounts when the editor opens (react-map-gl ignores a changed position)", () => {
    // Without the key the control stays top-right over the editor panel (prompt 346 S1 shot).
    const tag = MAP.match(/<NavigationControl [^>]*\/>/g) || [];
    expect(tag).toHaveLength(1);
    expect(tag[0]).toMatch(/key=\{fenceEditorOpen \?/);
  });
});

describe("Geofence Events page (E2-E5)", () => {
  const eps = [
    { vehicleId: "MRDN0000001000031", episodeKey: "EP#a#1", eventId: "critical_event.geofence_enter", geofenceId: "gf-1",
      fenceName: "Depot North", status: "OPEN", severity: "info", openedAtCarMs: 1_765_550_000_000 },
    { vehicleId: "MRDN0000001000033", episodeKey: "EP#b#2", eventId: "critical_event.vehicle_moved", form: "moving_ignition_off",
      status: "OPEN", severity: "high", openedAtCarMs: 1_765_550_000_000 },
    { vehicleId: "MRDN0000001000035", episodeKey: "EP#c#3", eventId: "critical_event.geofence_exit", geofenceId: "gf-2",
      fenceName: "Yard", status: "CLEARED", severity: "p0", openedAtCarMs: 1_765_550_000_000 },
  ];

  function severityCell(vin: string) {
    const table = screen.getByTestId("geofence-events-table");
    const row = within(table).getAllByRole("row").find((r) => (r.textContent ?? "").includes(vin))!;
    const cells = row.querySelectorAll("td");
    return cells[cells.length - 1];
  }
  const indicatorType = (cell: Element) =>
    /awsui_status-([a-z-]+?)_/.exec(cell.querySelector('[class*="awsui_status-"]')?.className ?? "")?.[1];

  async function show() {
    mockGet.mockResolvedValue({ episodes: eps, truncated: false });
    render(<MemoryRouter><GeofenceEventsView /></MemoryRouter>);
    await act(() => Promise.resolve());
    await act(() => Promise.resolve());
  }

  it("is a Cloudscape Table, not a hand-built <table> with inline cell styles", () => {
    expect(EVENTS).not.toMatch(/<table|cellStyle/);
    // Long text wraps (table-wide wrapLines={false} pushed Status and Severity off-screen); the short columns
    // carry nowrap spans so "Closed" can't break mid-word.
    expect(EVENTS).not.toMatch(/wrapLines=\{false\}/);
    expect(EVENTS).toMatch(/<Table\s+variant="embedded"\s+wrapLines\s/);
    expect((EVENTS.match(/<span style=\{NOWRAP\}>/g) ?? []).length).toBe(3);
    expect(EVENTS).toMatch(/const NOWRAP: React\.CSSProperties = \{ whiteSpace: "nowrap" \};/);
  });

  it("each vehicle links to its detail page", async () => {
    await show();
    const link = screen.getByRole("link", { name: "MRDN0000001000031" });
    expect(link.getAttribute("href")).toBe("/vehicles/management/MRDN0000001000031");
  });

  it("severity is a status indicator: info for info, error for high and P0 (look row E5)", async () => {
    await show();
    expect(severityCell("MRDN0000001000031").textContent).toMatch(/Info/);
    expect(indicatorType(severityCell("MRDN0000001000031"))).toBe("info");
    expect(severityCell("MRDN0000001000033").textContent).toMatch(/High/);
    expect(indicatorType(severityCell("MRDN0000001000033"))).toBe("error");
    expect(severityCell("MRDN0000001000035").textContent).toMatch(/P0/);
    expect(indicatorType(severityCell("MRDN0000001000035"))).toBe("error");
  });

  it("clicking a vehicle navigates in the app (no page reload)", async () => {
    mockGet.mockResolvedValue({ episodes: eps, truncated: false });
    const Where = () => <div data-testid="where">{useLocation().pathname}</div>;
    render(
      <MemoryRouter initialEntries={["/geofence-events"]}>
        <Routes>
          <Route path="/geofence-events" element={<GeofenceEventsView />} />
          <Route path="/vehicles/management/:id" element={<Where />} />
        </Routes>
      </MemoryRouter>,
    );
    await act(() => Promise.resolve());
    await act(() => Promise.resolve());
    const link = screen.getByRole("link", { name: "MRDN0000001000031" });
    const ev = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    await act(async () => { link.dispatchEvent(ev); });
    expect(ev.defaultPrevented).toBe(true);
    expect(screen.getByTestId("where").textContent).toBe("/vehicles/management/MRDN0000001000031");
  });

  it("'Earlier events' sits in the container footer", async () => {
    await show();
    const link = screen.getByTestId("geofence-events-earlier-link");
    expect(link.closest('[class*="awsui_footer"]')).not.toBeNull();
  });

  it("'Earlier events' is a Cloudscape link, not a react-router <Link>", async () => {
    expect(EVENTS).not.toMatch(/import \{ Link \} from "react-router-dom"/);
    await show();
    const a = screen.getByTestId("geofence-events-earlier-link").querySelector("a")!;
    expect(a.className).toMatch(/awsui_link/);
  });
});

describe("fence editor role gate (security review c1, suggestion 1)", () => {
  const base = { isAdmin: false, isOperator: false };
  it("admin and operator may edit fences; a dispatcher, viewer or nobody may not", () => {
    expect(canEditFences({ ...base, isAdmin: true })).toBe(true);
    expect(canEditFences({ ...base, isOperator: true })).toBe(true);
    expect(canEditFences(base)).toBe(false);
    expect(canEditFences({ ...base, isDispatcher: true } as typeof base)).toBe(false);
  });
  it("the map uses the helper, and every editor entry point is behind it", () => {
    expect(MAP).toMatch(/const canEditFences = canEditFencesFor\(userRole\);/);
    expect(MAP).toMatch(/\{canEditFences && !fenceEditorOpen && \(\s*<Button onClick=\{\(\) => openFenceEditor\(null\)\}>New fence<\/Button>/);
    expect(MAP).toMatch(/if \(canEditFences\) openFenceEditor\(gf\);/);
    expect((MAP.match(/openFenceEditor\(/g) ?? []).length).toBe(2); // the two gated calls, no other entry point
  });
});
