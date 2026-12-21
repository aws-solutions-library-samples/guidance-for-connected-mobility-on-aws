// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * CommandCenterView tests (spec 2026-12-11-command-center § D1, D2, D6, D7, D10).
 *
 * The client module is mocked; every route response is built inline by
 * `routeBody()` / `tile()` below. Nothing is loaded from `__fixtures__/`.
 */

import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../api/commandCenterClient", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../../api/commandCenterClient")>();
  return { ...actual, fetchCommandCenter: vi.fn() };
});

import {
  fetchCommandCenter,
  type CommandCenterResponse,
  type CommandCenterTile,
} from "../../../../api/commandCenterClient";
import CommandCenterView from "../CommandCenterView";

const mockFetch = vi.mocked(fetchCommandCenter);

// ── Inline route-response builder ─────────────────────────────────────────────

const LABELS: Record<string, string> = {
  safety: "Safety", ota: "OTA", connectivity: "Connectivity", data_collection: "Data collection",
  quality: "Quality", recall: "Recall", warranty: "Warranty", service: "Service", build: "Build",
  order: "Order",
};
const IDS = Object.keys(LABELS);

function tile(id: string, overrides: Partial<CommandCenterTile> = {}): CommandCenterTile {
  return {
    id,
    label: LABELS[id] ?? id,
    state: "ok",
    stale: false,
    headline: { value: 7, unit: "cars", text: `7 ${id} things` },
    supporting: [],
    computed_at: "2026-12-12T01:00:00Z",
    snapshot_at: "2026-12-12T01:00:05Z",
    expected_refresh_s: 300,
    source: { kind: "ddb", ref: "cms-staging-x", owner: "CMS" },
    rule: { id: `${id}.v1`, attention: "", action: "", hover: `hover for ${id}` },
    link: { path: "", app: "none" },
    integration_point: null,
    managed_in: null,
    ...overrides,
  };
}

function routeBody(overrides: Record<string, Partial<CommandCenterTile>> = {}, order = IDS): CommandCenterResponse {
  return {
    generation_id: "gen-1",
    snapshot_at: "2026-12-12T01:00:05Z",
    tiles: order.map((id) => tile(id, overrides[id])),
  };
}

function ok(body: CommandCenterResponse) {
  return { ok: true as const, data: body };
}

// ── Render helpers ────────────────────────────────────────────────────────────

let lastPath = "";
function LocationCapture(): React.ReactElement {
  const loc = useLocation();
  lastPath = loc.pathname + loc.search;
  return <span data-testid="elsewhere" />;
}

function renderView() {
  lastPath = "/";
  return render(
    <MemoryRouter initialEntries={["/"]}>
      <Routes>
        <Route path="/" element={<CommandCenterView />} />
        <Route path="*" element={<LocationCapture />} />
      </Routes>
    </MemoryRouter>,
  );
}

async function tilesRendered(): Promise<HTMLElement[]> {
  await waitFor(() => expect(screen.getAllByTestId(/^cc-tile-[a-z_]+$/)).toHaveLength(10));
  return screen.getAllByTestId(/^cc-tile-[a-z_]+$/);
}

function setVisibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
}

beforeEach(() => {
  mockFetch.mockReset();
  setVisibility("visible");
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

// ── Fetch cadence ─────────────────────────────────────────────────────────────

describe("fetch cadence (§ D6)", () => {
  it("calls the route once on mount, once more after 5 minutes, never per tile", async () => {
    vi.useFakeTimers();
    mockFetch.mockResolvedValue(ok(routeBody()));
    renderView();
    await act(async () => { await Promise.resolve(); });
    expect(mockFetch).toHaveBeenCalledTimes(1);

    await act(async () => { vi.advanceTimersByTime(4 * 60 * 1000); });
    expect(mockFetch).toHaveBeenCalledTimes(1);

    await act(async () => { vi.advanceTimersByTime(60 * 1000); });
    expect(mockFetch).toHaveBeenCalledTimes(2);
  });

  it("does not poll while the document is hidden", async () => {
    vi.useFakeTimers();
    mockFetch.mockResolvedValue(ok(routeBody()));
    renderView();
    await act(async () => { await Promise.resolve(); });
    expect(mockFetch).toHaveBeenCalledTimes(1);

    setVisibility("hidden");
    await act(async () => { vi.advanceTimersByTime(15 * 60 * 1000); });
    expect(mockFetch).toHaveBeenCalledTimes(1);
  });
});

// ── Tiles ─────────────────────────────────────────────────────────────────────

describe("tiles from the route", () => {
  it("renders the settle marker and ten tiles in the response order", async () => {
    const order = ["warranty", "safety", "ota", "connectivity", "data_collection",
      "quality", "recall", "service", "build", "order"];
    mockFetch.mockResolvedValue(ok(routeBody({}, order)));
    const { container } = renderView();
    expect(container.textContent).toContain("cs-settle-command-center-overview-grid");
    const tiles = await tilesRendered();
    expect(tiles.map((t) => t.getAttribute("data-testid"))).toEqual(order.map((id) => `cc-tile-${id}`));
    expect(within(tiles[0]).getByText("Warranty")).toBeTruthy();
  });

  it("shows each state's indicator text", async () => {
    mockFetch.mockResolvedValue(ok(routeBody({
      safety: { state: "action" },
      ota: { state: "not_connected", headline: { value: null, unit: "", text: "not connected" }, integration_point: "x" },
      connectivity: { state: "attention" },
      quality: { state: "not_in_role", headline: { value: null, unit: "", text: "Not available for your role" } },
      recall: { state: "unavailable", headline: { value: null, unit: "", text: "unavailable" } },
    })));
    renderView();
    await tilesRendered();
    expect(within(screen.getByTestId("cc-tile-safety")).getByText("Action needed")).toBeTruthy();
    expect(within(screen.getByTestId("cc-tile-connectivity")).getByText("Attention")).toBeTruthy();
    expect(within(screen.getByTestId("cc-tile-data_collection")).getByText("OK")).toBeTruthy();
    expect(within(screen.getByTestId("cc-tile-ota")).getByText("Not connected")).toBeTruthy();
    expect(within(screen.getByTestId("cc-tile-recall")).getByText("Unavailable")).toBeTruthy();
    expect(within(screen.getByTestId("cc-tile-quality")).getAllByText("Not available for your role").length)
      .toBeGreaterThan(0);
  });

  it("renders the headline number and text from the response", async () => {
    mockFetch.mockResolvedValue(ok(routeBody({
      connectivity: { headline: { value: 41, unit: "cars", text: "41 cars silent for over 24 hours" } },
    })));
    renderView();
    await tilesRendered();
    const headline = screen.getByTestId("cc-tile-connectivity-headline");
    expect(headline.textContent).toContain("41");
    expect(headline.textContent).toContain("41 cars silent for over 24 hours");
  });

  it("unavailable shows its text and no number", async () => {
    mockFetch.mockResolvedValue(ok(routeBody({
      ota: {
        state: "unavailable",
        headline: { value: null, unit: "cars", text: "unavailable since 2026-12-11T22:00:00Z" },
        supporting: [],
      },
    })));
    renderView();
    await tilesRendered();
    const headline = screen.getByTestId("cc-tile-ota-headline");
    expect(headline.textContent).toBe("unavailable since 2026-12-11T22:00:00Z");
    expect(screen.queryByTestId("cc-tile-ota-value")).toBeNull();
  });

  it("not_connected shows the integration point", async () => {
    mockFetch.mockResolvedValue(ok(routeBody({
      build: {
        state: "not_connected",
        headline: { value: null, unit: "", text: "not connected" },
        integration_point: "Factory registration events (CMP)",
      },
    })));
    renderView();
    await tilesRendered();
    expect(within(screen.getByTestId("cc-tile-build")).getByText(/Factory registration events \(CMP\)/))
      .toBeTruthy();
    expect(screen.queryByTestId("cc-tile-build-value")).toBeNull();
  });

  it("stale shows 'as of' and the stale style", async () => {
    mockFetch.mockResolvedValue(ok(routeBody({
      quality: { state: "attention", stale: true, computed_at: "2026-12-10T03:00:00Z" },
    })));
    renderView();
    await tilesRendered();
    const t = screen.getByTestId("cc-tile-quality");
    expect(t.getAttribute("data-stale")).toBe("true");
    expect(t.textContent).toContain("as of 2026-12-10T03:00:00Z");
    expect(screen.getByTestId("cc-tile-safety").getAttribute("data-stale")).toBe("false");
  });

  it("Recall and Warranty have no link and don't show the route's managed_in text", async () => {
    mockFetch.mockResolvedValue(ok(routeBody({
      recall: { managed_in: "Managed in Fleet Intelligence" },
      warranty: { managed_in: "Managed in Fleet Intelligence" },
    })));
    renderView();
    await tilesRendered();
    for (const id of ["recall", "warranty"]) {
      const t = screen.getByTestId(`cc-tile-${id}`);
      expect(t.textContent).not.toContain("Managed in");
      expect(t.textContent).not.toContain("Fleet Intelligence");
      expect(screen.queryByTestId(`cc-tile-${id}-link`)).toBeNull();
      expect(within(t).queryByRole("link")).toBeNull();
    }
  });

  it("a tile with link.path renders a link button that navigates to it", async () => {
    mockFetch.mockResolvedValue(ok(routeBody({
      connectivity: { link: { path: "/vehicles?connection=silent_24h", app: "cs" } },
    })));
    renderView();
    await tilesRendered();
    expect(screen.queryByTestId("cc-tile-safety-link")).toBeNull();
    await userEvent.click(screen.getByTestId("cc-tile-connectivity-link"));
    await waitFor(() => expect(screen.getByTestId("elsewhere")).toBeTruthy());
    expect(lastPath).toBe("/vehicles?connection=silent_24h");
  });

  it("renders Safety's supporting figures, including the Alerted label, from the response", async () => {
    mockFetch.mockResolvedValue(ok(routeBody({
      safety: {
        supporting: [
          { label: "Open now", value: 2, unit: "events" },
          { label: "Alerted (sent to the driver's assistant)", value: 5, unit: "events" },
          { label: "History only", value: 1, unit: "events" },
        ],
      },
    })));
    renderView();
    await tilesRendered();
    const t = screen.getByTestId("cc-tile-safety");
    expect(within(t).getByText("Alerted (sent to the driver's assistant)")).toBeTruthy();
    expect(t.textContent).toContain("5 events");
    expect(within(t).getAllByTestId(/^cc-tile-safety-supporting-\d$/)).toHaveLength(3);
  });

  it("renders a string supporting value (Quality's Top code family) as text", async () => {
    mockFetch.mockResolvedValue(ok(routeBody({
      quality: {
        state: "attention",
        supporting: [
          { label: "Top code family", value: "P04", unit: "" },
          { label: "Cars affected", value: 1234, unit: "cars" },
        ],
      },
    })));
    renderView();
    await tilesRendered();
    expect(screen.getByTestId("cc-tile-quality-supporting-0").textContent).toBe("Top code family: P04");
    expect(screen.getByTestId("cc-tile-quality-supporting-1").textContent).toBe("Cars affected: 1,234 cars");
  });

  it("renders the rule hover text", async () => {
    mockFetch.mockResolvedValue(ok(routeBody({ safety: { rule: { id: "s", attention: "", action: "", hover: "Action when 1 or more events are open" } } })));
    renderView();
    await tilesRendered();
    expect(within(screen.getByTestId("cc-tile-safety")).getByText("Action when 1 or more events are open"))
      .toBeTruthy();
  });

  it("has no activity feed", async () => {
    mockFetch.mockResolvedValue(ok(routeBody()));
    renderView();
    await tilesRendered();
    expect(screen.queryByText(/Recent Activity/i)).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
  });
});

// ── Failures ──────────────────────────────────────────────────────────────────

describe("route failures", () => {
  it.each([
    ["500", { ok: false as const, status: 500, reason: "HTTP 500" }],
    ["malformed", { ok: false as const, status: 200, reason: "malformed" }],
    ["network", { ok: false as const, status: 0, reason: "network" }],
  ])("%s → ten unavailable tiles in D2 order with no number", async (_name, result) => {
    mockFetch.mockResolvedValue(result);
    renderView();
    const tiles = await tilesRendered();
    expect(tiles.map((t) => t.getAttribute("data-testid"))).toEqual(IDS.map((id) => `cc-tile-${id}`));
    for (const id of IDS) {
      const t = screen.getByTestId(`cc-tile-${id}`);
      expect(within(t).getByText(LABELS[id])).toBeTruthy();
      expect(within(t).getByText("Unavailable")).toBeTruthy();
      expect(screen.getByTestId(`cc-tile-${id}-headline`).textContent).toBe("unavailable");
      expect(t.textContent).not.toMatch(/\d/);
    }
  });

  it("403 → a single access alert and no tiles", async () => {
    mockFetch.mockResolvedValue({ ok: false, status: 403, reason: "forbidden" });
    renderView();
    await waitFor(() => expect(screen.getByText("You don't have access to the Command Center")).toBeTruthy());
    expect(screen.queryAllByTestId(/^cc-tile-/)).toHaveLength(0);
  });
});
