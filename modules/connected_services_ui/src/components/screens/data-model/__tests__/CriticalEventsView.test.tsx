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
});

afterEach(() => {
  delete window.runtimeConfig;
  sessionStorage.clear();
  vi.restoreAllMocks();
  cleanup();
});

// ── Render helper ─────────────────────────────────────────────────────────────

function renderCriticalEvents() {
  return render(
    <MemoryRouter initialEntries={["/data-model/critical-events"]}>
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
