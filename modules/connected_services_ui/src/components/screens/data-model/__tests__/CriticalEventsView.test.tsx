// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * CriticalEventsView.test.tsx
 *
 * Spec: `.kiro/specs/2026-12-08-critical-events-engine/spec.md` D11
 *
 * ## What this file covers
 *
 * ### List view
 *  1. Renders a row per event: event name (event_id), alert code, template name,
 *     rule version, enabled status.
 *  2. Loading state renders a spinner and not the table.
 *  3. Error state renders an error alert.
 *  4. Empty state (zero rules) renders an empty-state message.
 *  5. Read-only: no button with text Save, Edit, Delete, or Create is rendered.
 *  6. Clicking a row navigates to the detail page.
 *
 * Tests import `../CriticalEventsView` and `../../../api/dataModelClient`
 * (for `fetchCriticalEventRules`). Both are written by T4.6; until then,
 * every test here fails on import resolution (red).
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as dataModelClient from "../../../../api/dataModelClient";
import CriticalEventsView from "../CriticalEventsView";

import RULES_FIXTURE from "./fixtures/critical-event-rules.json";

// ── Setup / teardown ──────────────────────────────────────────────────────────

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
  // The episodes panel fetches on its own; no test here may reach the network.
  vi.spyOn(dataModelClient, "fetchCriticalEventEpisodes").mockResolvedValue({
    episodes: [], count: 0, truncated: false, window: "24h",
  });
});

afterEach(() => {
  delete window.runtimeConfig;
  sessionStorage.clear();
  vi.restoreAllMocks();
  cleanup();
});

// ── Render helper ─────────────────────────────────────────────────────────────

function renderCriticalEvents(initialPath = "/data-model/critical-events") {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <Routes>
        <Route path="/data-model/critical-events" element={<CriticalEventsView />} />
        <Route
          path="/data-model/critical-events/:eventId"
          element={<div data-testid="critical-event-detail-page" />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

// ── 1. Loading state ──────────────────────────────────────────────────────────

describe("loading state", () => {
  it("renders a spinner while the fetch is in flight", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockReturnValue(
      new Promise(() => {}),
    );
    renderCriticalEvents();
    expect(screen.getByTestId("critical-events-loading")).toBeTruthy();
  });
});

// ── 2. Error state ────────────────────────────────────────────────────────────

describe("error state", () => {
  it("renders an error alert when the fetch rejects", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockRejectedValue(
      new Error("network error"),
    );
    renderCriticalEvents();
    await waitFor(() =>
      expect(screen.getByTestId("critical-events-error")).toBeTruthy(),
    );
  });
});

// ── 2b. Settle marker ─────────────────────────────────────────────────────────

// Prompt 267: the settle marker used to render only in the ready state, so the registry
// P1 guard (and any settle-waiting tooling) timed out on a failed, empty or slow load.
// Each settled case waits for its own state's test id first, so the marker is asserted IN
// that state, not on the first (loading) render.
describe("settle marker", () => {
  const expectMarker = () => {
    expect(screen.getByTestId("critical-events-settle-marker").textContent).toBe(
      "cs-settle-critical-events-table",
    );
  };

  it("renders in the loading state", () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockReturnValue(new Promise(() => {}));
    renderCriticalEvents();
    expect(screen.getByTestId("critical-events-loading")).toBeTruthy();
    expectMarker();
  });

  it("renders in the error state", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockRejectedValue(new Error("x"));
    renderCriticalEvents();
    await screen.findByTestId("critical-events-error");
    expectMarker();
  });

  it("renders in the empty state", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue({ rules: [] } as never);
    renderCriticalEvents();
    await screen.findByTestId("critical-events-empty");
    expectMarker();
  });

  it("renders in the ready state", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(
      RULES_FIXTURE as never,
    );
    renderCriticalEvents();
    await screen.findByTestId("critical-events-ready");
    expectMarker();
  });
});

// ── 3. Empty state ────────────────────────────────────────────────────────────

describe("empty state", () => {
  it("renders an empty-state message when there are no rules", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue({
      rules: [],
      count: 0,
    });
    renderCriticalEvents();
    await waitFor(() =>
      expect(screen.getByTestId("critical-events-empty")).toBeTruthy(),
    );
  });
});

// ── 4. Ready state: list columns ──────────────────────────────────────────────

describe("ready state", () => {
  it("renders a row per rule with event_id, alert_code, template_name, rule_version, enabled", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    renderCriticalEvents();

    await waitFor(() =>
      expect(screen.getByTestId("critical-events-ready")).toBeTruthy(),
    );

    // First rule
    expect(screen.getByText("critical_event.tire_fast_leak")).toBeTruthy();
    expect(screen.getByText("EVT_TIRE_FAST_LEAK")).toBeTruthy();
    // Fast leak and tire overheating share the template.
    expect(screen.getAllByText("pullover_safe_location").length).toBe(2);
    // rule_version 1 must appear (may be in a cell)
    expect(screen.getAllByText("1").length).toBeGreaterThan(0);

    // Second rule
    expect(screen.getByText("critical_event.engine_overheat_fast")).toBeTruthy();
    expect(screen.getByText("EVT_ENGINE_OVERHEAT_FAST")).toBeTruthy();
    expect(screen.getByText("pullover_stop_engine")).toBeTruthy();

    // Third rule
    expect(screen.getByText("critical_event.tire_overheat")).toBeTruthy();
    expect(screen.getByText("EVT_TIRE_OVERHEAT")).toBeTruthy();
  });

  // ── 5. Read-only: no write buttons ───────────────────────────────────────────

  it("renders no Save, Edit, Delete, or Create button (read-only, D11)", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    renderCriticalEvents();
    await waitFor(() => screen.getByTestId("critical-events-ready"));

    const buttons = screen.queryAllByRole("button");
    const forbidden = ["save", "edit", "delete", "create"];
    for (const btn of buttons) {
      const label = (btn.textContent ?? "").toLowerCase();
      for (const word of forbidden) {
        expect(label).not.toContain(word);
      }
    }
  });

  // ── 6. Navigation ─────────────────────────────────────────────────────────────

  it("clicking a row navigates to the event detail page", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    renderCriticalEvents();
    await waitFor(() => screen.getByTestId("critical-events-ready"));

    await userEvent.click(screen.getByText("critical_event.tire_fast_leak"));
    expect(screen.getByTestId("critical-event-detail-page")).toBeTruthy();
  });
});

// ── 7. Episodes panel (Command Center spec § D7, answer 2) ─────────────────

import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { act } from "@testing-library/react";
import { useLocation } from "react-router-dom";

describe("episodes panel", () => {
  const EPISODES = [
    {
      vehicleId: "veh-test-001", eventId: "critical_event.engine_overheat_fast", status: "OPEN",
      openedAt: "2026-12-11T10:00:00.000Z", closedAt: null, notified: true,
    },
    {
      vehicleId: "veh-test-002", eventId: "critical_event.tire_overheat", status: "CLOSED",
      openedAt: "2026-12-11T08:00:00.000Z", closedAt: "2026-12-11T09:30:00.000Z", notified: false,
    },
  ];

  const LocationProbe: React.FC = () => {
    const loc = useLocation();
    return <div data-testid="loc" data-search={loc.search} />;
  };

  function renderAt(path: string) {
    return render(
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/data-model/critical-events" element={<><CriticalEventsView /><LocationProbe /></>} />
        </Routes>
      </MemoryRouter>,
    );
  }

  function mockEpisodes(body: Awaited<ReturnType<typeof dataModelClient.fetchCriticalEventEpisodes>>) {
    return vi.spyOn(dataModelClient, "fetchCriticalEventEpisodes").mockResolvedValue(body);
  }

  it("?status=open asks for open episodes in the 24 h window and renders the table", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    const spy = mockEpisodes({ episodes: EPISODES, count: 2, truncated: false, window: "24h" });
    renderAt("/data-model/critical-events?window=24h&status=open");
    const table = await screen.findByTestId("critical-events-episodes-table");
    expect(spy).toHaveBeenCalledWith({ window: "24h", status: "open" });
    await waitFor(() => expect(table.textContent).toContain("veh-test-001"));
    const headers = Array.from(table.querySelectorAll("th")).map((h) => h.textContent?.trim());
    // Geofencing spec D12: a Fence column after Event (fence name; "—" for non-fence episodes).
    expect(headers).toEqual(["Vehicle", "Event", "Fence", "Status", "Opened", "Closed", "Alerted"]);
    expect(table.textContent).toContain("veh-test-002");
    expect(screen.getByText("Open episodes")).toBeTruthy();
    expect(screen.queryByText("Episodes opened in the last 24 h")).toBeNull();
  });

  it("the Safety tile's link ?window=24h&status=all asks for all and titles the panel by the 24 h window", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    const spy = mockEpisodes({ episodes: EPISODES, count: 2, truncated: false, window: "24h" });
    renderAt("/data-model/critical-events?window=24h&status=all");
    await screen.findByTestId("critical-events-episodes-table");
    expect(spy).toHaveBeenCalledWith({ window: "24h", status: "all" });
    expect(screen.getByText("Episodes opened in the last 24 h")).toBeTruthy();
    expect(screen.queryByText("Open episodes")).toBeNull();
  });

  it("no ?status= (or any other value) asks for all", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    const spy = mockEpisodes({ episodes: [], count: 0, truncated: false, window: "24h" });
    renderAt("/data-model/critical-events?status=bogus&window=7d");
    await screen.findByTestId("critical-events-episodes-table");
    expect(spy).toHaveBeenCalledWith({ window: "24h", status: "all" });
  });

  it("the Open / All control writes ?status= and refetches", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    const spy = mockEpisodes({ episodes: [], count: 0, truncated: false, window: "24h" });
    renderAt("/data-model/critical-events");
    await screen.findByTestId("critical-events-episodes-table");
    const seg = createWrapper().findSegmentedControl('[data-testid="critical-events-episodes-status"]');
    expect(seg, "Open / All segmented control").not.toBeNull();
    await act(async () => { seg!.findSegmentById("open")!.click(); });
    await waitFor(() => expect(spy).toHaveBeenLastCalledWith({ window: "24h", status: "open" }));
    expect(new URLSearchParams(screen.getByTestId("loc").getAttribute("data-search") ?? "").get("status"))
      .toBe("open");
  });

  it("truncated: true shows the incomplete-list notice and no complete count", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    mockEpisodes({ episodes: EPISODES, count: 2, truncated: true, window: "24h" });
    renderAt("/data-model/critical-events?window=24h&status=all");
    const notice = await screen.findByTestId("critical-events-episodes-truncated");
    expect(notice.textContent).toContain(
      "This list is incomplete: too many episodes to read in one pass.",
    );
    const table = screen.getByTestId("critical-events-episodes-table");
    expect(table.textContent).not.toContain("(2)");
  });

  it("not truncated shows the count and no notice", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    mockEpisodes({ episodes: EPISODES, count: 2, truncated: false, window: "24h" });
    renderAt("/data-model/critical-events?status=all");
    const table = await screen.findByTestId("critical-events-episodes-table");
    await waitFor(() => expect(table.textContent).toContain("(2)"));
    expect(screen.queryByTestId("critical-events-episodes-truncated")).toBeNull();
  });

  it("the rules list still renders beside the episodes table", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    mockEpisodes({ episodes: EPISODES, count: 2, truncated: false, window: "24h" });
    renderAt("/data-model/critical-events?status=open");
    await waitFor(() => expect(screen.getByTestId("critical-events-ready")).toBeTruthy());
    expect(screen.getByText("EVT_TIRE_FAST_LEAK")).toBeTruthy();
    expect(screen.getByText("Critical Events")).toBeTruthy();
    await screen.findByTestId("critical-events-episodes-table");
  });

  it("an episodes error shows inside the panel and leaves the rules list", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    vi.spyOn(dataModelClient, "fetchCriticalEventEpisodes").mockRejectedValue(new Error("HTTP 500"));
    renderAt("/data-model/critical-events");
    await screen.findByTestId("critical-events-episodes-error");
    expect(screen.getByText("EVT_TIRE_FAST_LEAK")).toBeTruthy();
  });
});
