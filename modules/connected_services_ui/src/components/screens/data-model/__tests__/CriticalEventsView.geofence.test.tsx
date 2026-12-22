// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * CriticalEventsView.geofence.test.tsx
 *
 * Spec: `.kiro/specs/2026-12-12-geofencing/spec.md` D12 ("CS portal"), task T2.5.
 *
 *  1. The episodes list (last 24 h) shows a geofence episode with its fence name, and its
 *     event without the `@<geofenceId>` subject suffix.
 *  2. An old-style episode key (no `@`) still shows its event, with no fence name.
 *  3. The catalog list shows the six geofence rows like any other row.
 *
 * Episode shape: the main_api route returns `eventId` with the `@<gf>` stripped plus
 * `geofenceId` (see main_api `geofence_events_route_moto_cases.py`); the CS portal list also
 * receives `family` and `fenceName` (D12). Fence names and ids are literals here.
 */

import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as dataModelClient from "../../../../api/dataModelClient";
import CriticalEventsView from "../CriticalEventsView";

import RULES_FIXTURE from "./fixtures/critical-event-rules.json";

beforeEach(() => {
  window.runtimeConfig = {
    cognitoUserPoolId: "us-west-2_test",
    cognitoClientId: "testclientid00000001",
    cognitoDomain: "portal.example.invalid",
    connectedServicesApiEndpoint: "https://api.example.invalid",
    subscriptionsApiEndpoint: "https://subscriptions.example.invalid",
    simulationApiEndpoint: "https://simulation.example.invalid",
    simulationProductRuleName: "cms_staging_cs_product_rule",
    dataProcessingApiEndpoint: "https://data-processing.example.invalid",
    callbackOrigin: "https://connected-services.example.invalid",
  };
  sessionStorage.setItem("idToken", "test-id-token");
});

afterEach(() => {
  delete window.runtimeConfig;
  sessionStorage.clear();
  vi.restoreAllMocks();
  cleanup();
});

function renderAt(path = "/data-model/critical-events?window=24h&status=all") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/data-model/critical-events" element={<CriticalEventsView />} />
      </Routes>
    </MemoryRouter>,
  );
}

type Episodes = NonNullable<Awaited<ReturnType<typeof dataModelClient.fetchCriticalEventEpisodes>>>;

function mockEpisodes(episodes: ReadonlyArray<Record<string, unknown>>) {
  return vi.spyOn(dataModelClient, "fetchCriticalEventEpisodes").mockResolvedValue({
    episodes, count: episodes.length, truncated: false, window: "24h",
  } as unknown as Episodes);
}

/** The table row (tr) whose text contains the vehicle id. */
function rowFor(table: HTMLElement, vehicleId: string): HTMLElement {
  const row = Array.from(table.querySelectorAll("tbody tr")).find((tr) =>
    (tr.textContent ?? "").includes(vehicleId),
  );
  expect(row, `row for ${vehicleId}`).toBeTruthy();
  return row as HTMLElement;
}

// ── 1-2. Episodes list ────────────────────────────────────────────────────────

describe("episodes list: geofence episodes", () => {
  const GEOFENCE_EPISODE = {
    vehicleId: "veh-gf-001",
    eventId: "critical_event.geofence_enter",
    episodeKey: "EP#critical_event.geofence_enter@gf-n01#1700000000000",
    family: "geofence",
    geofenceId: "gf-n01",
    fenceName: "North depot",
    severity: "info",
    status: "OPEN",
    openedAt: "2026-12-12T10:00:00.000Z",
    closedAt: null,
    notified: false,
  };
  const OLD_STYLE_EPISODE = {
    vehicleId: "veh-old-002",
    eventId: "critical_event.tire_overheat",
    episodeKey: "EP#critical_event.tire_overheat#1700000000000",
    status: "CLOSED",
    openedAt: "2026-12-12T08:00:00.000Z",
    closedAt: "2026-12-12T09:00:00.000Z",
    notified: true,
  };

  it("shows the geofence episode's fence name in its row", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    mockEpisodes([GEOFENCE_EPISODE, OLD_STYLE_EPISODE]);
    renderAt();
    const table = await screen.findByTestId("critical-events-episodes-table");
    await waitFor(() => expect(table.textContent).toContain("veh-gf-001"));
    const row = rowFor(table, "veh-gf-001");
    expect(within(row).getByText("North depot")).toBeTruthy();
  });

  it("shows the geofence episode's event without the @<geofenceId> suffix", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    mockEpisodes([GEOFENCE_EPISODE]);
    renderAt();
    const table = await screen.findByTestId("critical-events-episodes-table");
    await waitFor(() => expect(table.textContent).toContain("veh-gf-001"));
    const row = rowFor(table, "veh-gf-001");
    expect(row.textContent).toContain("critical_event.geofence_enter");
    expect(row.textContent).not.toContain("@gf-n01");
    expect(row.textContent).not.toContain("1700000000000");
  });

  it("has a Fence column after Event", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    mockEpisodes([GEOFENCE_EPISODE]);
    renderAt();
    const table = await screen.findByTestId("critical-events-episodes-table");
    await waitFor(() => expect(table.textContent).toContain("veh-gf-001"));
    const headers = Array.from(table.querySelectorAll("th")).map((h) => h.textContent?.trim());
    expect(headers.slice(0, 3)).toEqual(["Vehicle", "Event", "Fence"]);
  });

  it("an old-style episode key still shows its event and no fence name", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    mockEpisodes([GEOFENCE_EPISODE, OLD_STYLE_EPISODE]);
    renderAt();
    const table = await screen.findByTestId("critical-events-episodes-table");
    await waitFor(() => expect(table.textContent).toContain("veh-old-002"));
    const row = rowFor(table, "veh-old-002");
    expect(row.textContent).toContain("critical_event.tire_overheat");
    expect(row.textContent).not.toContain("North depot");
  });
});

// ── 3. Catalog list ───────────────────────────────────────────────────────────

describe("catalog list: geofence rows", () => {
  const GEOFENCE_ROWS: ReadonlyArray<[string, string]> = [
    ["critical_event.geofence_enter", "EVT_GEOFENCE_ENTER"],
    ["critical_event.geofence_exit", "EVT_GEOFENCE_EXIT"],
    ["critical_event.geofence_dwell", "EVT_GEOFENCE_DWELL"],
    ["critical_event.geofence_speed", "EVT_GEOFENCE_SPEEDING"],
    ["critical_event.geofence_missed_arrival", "EVT_GEOFENCE_MISSED_ARRIVAL"],
    ["critical_event.vehicle_moved", "EVT_VEHICLE_MOVED"],
  ];

  function geofenceRule(eventId: string, alertCode: string) {
    return {
      event_id: eventId,
      kind: "event",
      rule_version: 1,
      alert_code: alertCode,
      severity_hint: "info",
      rule_type: "geofence",
      enabled: true,
      template_name: "geofence_notice",
      family: "geofence",
    };
  }

  it("lists the six geofence rows beside the stage 1 rows", async () => {
    const rules = [
      ...RULES_FIXTURE.rules,
      ...GEOFENCE_ROWS.map(([id, code]) => geofenceRule(id, code)),
    ];
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue({
      rules, count: rules.length,
    } as unknown as Awaited<ReturnType<typeof dataModelClient.fetchCriticalEventRules>>);
    mockEpisodes([]);
    renderAt();
    await waitFor(() => expect(screen.getByTestId("critical-events-ready")).toBeTruthy());
    for (const [id, code] of GEOFENCE_ROWS) {
      expect(screen.getByText(id)).toBeTruthy();
      expect(screen.getByText(code)).toBeTruthy();
    }
    expect(screen.getByText("EVT_TIRE_FAST_LEAK")).toBeTruthy();
    expect(screen.getByText(`(${String(rules.length)})`)).toBeTruthy();
  });
});
