// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Tests for CpmModelView — the Cost per mile page's "CPM by model" panel.
 *
 * It was "CPM by OEM" (T4.1 of spec 2026-09-02-cms-fleet-intelligence-v1), which
 * showed one bar because every managed car is a Meridian. It now reads
 * `GET /cpm?groupBy=model` (issues/2026-10-28-cpm-by-oem-shows-one-bar/).
 *
 * Coverage:
 *   - Reads groupBy=model, with the fleet picker's fleetId
 *   - One row per model, sorted by cost per mile, highest first
 *   - "vs. Fleet Avg" compares with the fleet's cost per mile (all cost / all miles)
 *   - No Simulated label; empty, error and broken-response states read Unavailable
 *   - A response for a fleet no longer selected is dropped
 */

import React from "react";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { CpmModelView } from "./CpmModelView";
import { NO_DATA_REASON } from "./PanelUnavailable";
import { SOURCE_FAILED_REASON } from "../fleet-intelligence/overview/tileContract";
import { COST_PERIOD_LABEL, UNEXPECTED_SHAPE_REASON } from "../fleet-intelligence/overview/fiApiSources";
import type { CpmModelResponse } from "./CpmModelView";

// ---------------------------------------------------------------------------
// Mock authFetch + api config
// ---------------------------------------------------------------------------

vi.mock("../../utils/authFetch", () => ({
  authFetch: vi.fn(),
}));

vi.mock("../../config/api", () => ({
  getApiEndpoint: () => "https://api.example.com",
}));

import { authFetch } from "../../utils/authFetch";
const mockAuthFetch = vi.mocked(authFetch);

function mockFetchSuccess(data: CpmModelResponse) {
  mockAuthFetch.mockResolvedValueOnce({
    ok: true,
    json: () => Promise.resolve(data),
  } as unknown as Response);
}

function mockFetchError(status = 500) {
  mockAuthFetch.mockResolvedValueOnce({
    ok: false,
    status,
    json: () => Promise.resolve({}),
  } as unknown as Response);
}

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

/**
 * Shape of services/fleet_intelligence/cpm.py::group_cpm_by. Deliberately NOT in
 * CPM order, and Zephyr ahead of Azimuth (an equal figure), so the panel's sort
 * and its tie-break by name are what put Trailwind, Azimuth, Zephyr in order.
 *
 * Fleet cost per mile = (12,000 + 1,500 + 3,000) / (10,000 + 500 + 2,500) = 16,500 / 13,000 ≈ $1.269/mi.
 * The plain mean of the three model figures would be (1.2 + 3.0 + 1.2) / 3 = $1.80/mi, which a
 * 1-car model with a high figure drags up.
 */
const SAMPLE_RESPONSE: CpmModelResponse = {
  groupBy: "model",
  provenance: "simulated",
  data: [
    { group: "Zephyr", cpm: 1.2, totalCost: 3000, totalMiles: 2500, vehicleCount: 5 },
    { group: "Trailwind", cpm: 3.0, totalCost: 1500, totalMiles: 500, vehicleCount: 1 },
    { group: "Azimuth", cpm: 1.2, totalCost: 12000, totalMiles: 10000, vehicleCount: 40 },
  ],
};

const EMPTY_RESPONSE: CpmModelResponse = {
  groupBy: "model",
  provenance: null,
  data: [],
};

/** The table's rows as [model, cost per mile] pairs, in display order. */
function tableRows(container: HTMLElement): string[][] {
  const table = container.querySelector("table");
  if (!table) return [];
  return Array.from(table.querySelectorAll("tbody tr")).map((tr) => {
    const cells = Array.from(tr.querySelectorAll("td")).map((td) => td.textContent ?? "");
    return [cells[0], cells[1]];
  });
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("CpmModelView — model grouping", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("calls the fleet-intelligence CPM endpoint with groupBy=model", async () => {
    mockFetchSuccess(SAMPLE_RESPONSE);
    render(<CpmModelView />);

    await waitFor(() => {
      expect(mockAuthFetch).toHaveBeenCalled();
    });

    const calledUrl = new URL(mockAuthFetch.mock.calls[0][0] as string);
    expect(calledUrl.pathname).toBe("/api/v1/fleet-intelligence/cpm");
    expect(calledUrl.searchParams.get("groupBy")).toBe("model");
  });

  it("includes fleetId query param when provided", async () => {
    mockFetchSuccess(SAMPLE_RESPONSE);
    render(<CpmModelView fleetId="fleet-123" />);

    await waitFor(() => {
      const calledUrl = new URL(mockAuthFetch.mock.calls[0][0] as string);
      expect(calledUrl.searchParams.get("fleetId")).toBe("fleet-123");
    });
  });

  it("is titled CPM by model and describes the panel and its period", async () => {
    mockFetchSuccess(SAMPLE_RESPONSE);
    render(<CpmModelView />);
    const description = await screen.findByTestId("cpm-model-description");
    expect(description.textContent).toBe(`Cost per mile for each model · ${COST_PERIOD_LABEL}`);
    expect(screen.getByRole("heading", { name: "CPM by model" })).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/OEM|PRD|payoff/);
  });

  it("shows one row per model, sorted by cost per mile, highest first", async () => {
    mockFetchSuccess(SAMPLE_RESPONSE);
    const { container } = render(<CpmModelView />);

    await waitFor(() => expect(tableRows(container)).toHaveLength(3));
    // Trailwind first; the tie between Azimuth and Zephyr breaks by name.
    expect(tableRows(container).map(([model]) => model)).toEqual(["Trailwind", "Azimuth", "Zephyr"]);
    expect(tableRows(container)[0][1]).toContain("$3.000/mi");
    const header = container.querySelector("table thead") as HTMLElement;
    expect(within(header).getByText("Model")).toBeInTheDocument();
    // The order is the panel's; no header offers a sort that does nothing.
    expect(container.querySelectorAll("table thead th[aria-sort]")).toHaveLength(0);
  });

  it("compares each model with the fleet's cost per mile, not the mean of the model figures", async () => {
    mockFetchSuccess(SAMPLE_RESPONSE);
    const { container } = render(<CpmModelView />);
    await waitFor(() => expect(tableRows(container)).toHaveLength(3));

    const rows = Array.from(container.querySelectorAll("table tbody tr"));
    const vsAvg = (model: string) => {
      const tr = rows.find((r) => r.querySelector("td")?.textContent === model)!;
      const cells = tr.querySelectorAll("td");
      return cells[cells.length - 1].textContent;
    };
    // Fleet $16,500 / 13,000 mi: Trailwind (3.0 − 1.2692) / 1.2692 = +136.4%,
    // Azimuth (1.2 − 1.2692) / 1.2692 = −5.5%. Against the plain mean $1.80 they
    // would read +66.7% and −33.3%.
    expect(vsAvg("Trailwind")).toBe("+136.4%");
    expect(vsAvg("Azimuth")).toBe("-5.5%");
  });
});

// Simulated data carries no badge: every figure in CMS is simulated, so the
// label said nothing (user direction 2026-09-30;
// issues/2026-10-01-cms-ig-capture-defects/). Wait for real content first so
// the absence is checked against a rendered panel, not a loading spinner.
describe("CpmModelView — no 'Simulated' label", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders the model rows with no Simulated badge at panel or row level", async () => {
    mockFetchSuccess(SAMPLE_RESPONSE);
    render(<CpmModelView />);

    await waitFor(() => {
      expect(screen.getAllByText("Azimuth").length).toBeGreaterThanOrEqual(1);
    });
    expect(document.querySelector('[data-provenance="simulated"]')).toBeNull();
    expect(document.body.textContent).not.toMatch(/Simulated/);
  });
});

describe("CpmModelView — empty state", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("reads Unavailable, not an empty chart, when the API returns no items", async () => {
    mockFetchSuccess(EMPTY_RESPONSE);
    const { container } = render(<CpmModelView />);

    await waitFor(() => {
      expect(screen.getByText("Unavailable")).toBeInTheDocument();
    });
    expect(screen.getByText(NO_DATA_REASON)).toBeInTheDocument();
    expect(container.querySelector("table")).toBeNull();
  });
});

describe("CpmModelView — error state", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("reads Unavailable, not an HTTP error, when the API returns a non-ok status", async () => {
    // A 503 is what the route answers before the first refresh with models has run.
    mockFetchError(503);
    const { container } = render(<CpmModelView />);

    await waitFor(() => {
      expect(screen.getByText("Unavailable")).toBeInTheDocument();
    });
    expect(screen.getByText(SOURCE_FAILED_REASON)).toBeInTheDocument();
    expect(container.textContent).not.toMatch(/503|HTTP|Failed to load/);
  });

  it("reads a 200 without a data array as a broken response, not as no records", async () => {
    mockFetchSuccess({ groupBy: "model", provenance: "simulated" } as never);
    render(<CpmModelView />);
    await waitFor(() => {
      expect(screen.getByText(UNEXPECTED_SHAPE_REASON)).toBeInTheDocument();
    });
    expect(screen.queryByText(NO_DATA_REASON)).toBeNull();
  });

  it("drops rows it can't draw, and reads rows none of which it can draw as a broken response", async () => {
    mockFetchSuccess({
      groupBy: "model",
      provenance: "simulated",
      data: [
        { group: "Azimuth", cpm: 1.2, totalCost: 100, totalMiles: 80, vehicleCount: 2 },
        { group: "Broken", cpm: 1.5, totalCost: 100, vehicleCount: 2 } as never,
      ],
    });
    const first = render(<CpmModelView />);
    await waitFor(() => expect(screen.getAllByText("Azimuth").length).toBeGreaterThan(0));
    expect(screen.queryAllByText("Broken")).toHaveLength(0);
    first.unmount();

    mockFetchSuccess({ groupBy: "model", provenance: "simulated", data: [{ group: "Broken", cpm: 1.5 } as never] });
    render(<CpmModelView />);
    await waitFor(() => expect(screen.getByText(UNEXPECTED_SHAPE_REASON)).toBeInTheDocument());
  });

  it("drops a failed read that arrives after the fleet changed", async () => {
    const row = { groupBy: "model", provenance: "simulated", data: [{ group: "New fleet's model", cpm: 1, totalCost: 1, totalMiles: 1, vehicleCount: 1 }] };
    let failOld!: () => void;
    mockAuthFetch.mockImplementation((input: RequestInfo | URL) =>
      new URL(String(input)).searchParams.get("fleetId") === "A"
        ? new Promise<Response>((_res, rej) => (failOld = () => rej(new Error("Network error"))))
        : Promise.resolve({ ok: true, json: () => Promise.resolve(row) } as unknown as Response),
    );
    const view = render(<CpmModelView fleetId="A" />);
    view.rerender(<CpmModelView fleetId="B" />);
    await waitFor(() => expect(screen.getAllByText("New fleet's model").length).toBeGreaterThan(0));
    await act(async () => failOld());
    expect(screen.getAllByText("New fleet's model").length).toBeGreaterThan(0);
    expect(screen.queryByText("Unavailable")).toBeNull();
  });

  it("does not draw a row without a group name", async () => {
    mockFetchSuccess({
      groupBy: "model",
      provenance: "simulated",
      data: [
        { group: "Azimuth", cpm: 1.2, totalCost: 100, totalMiles: 80, vehicleCount: 2 },
        { group: "", cpm: 9.9, totalCost: 100, totalMiles: 80, vehicleCount: 2 },
      ],
    });
    render(<CpmModelView />);
    await waitFor(() => expect(screen.getAllByText("Azimuth").length).toBeGreaterThan(0));
    expect(screen.queryAllByText("$9.900/mi")).toHaveLength(0);
  });

  it("drops a response that arrives after the fleet changed", async () => {
    const row = (group: string) => ({ groupBy: "model", provenance: "simulated", data: [{ group, cpm: 1, totalCost: 1, totalMiles: 1, vehicleCount: 1 }] });
    let releaseOld!: () => void;
    mockAuthFetch.mockImplementation((input: RequestInfo | URL) => {
      const fleet = new URL(String(input)).searchParams.get("fleetId");
      const resp = { ok: true, json: () => Promise.resolve(row(fleet === "A" ? "Old fleet's model" : "New fleet's model")) } as unknown as Response;
      return fleet === "A" ? new Promise<Response>((res) => (releaseOld = () => res(resp))) : Promise.resolve(resp);
    });
    const view = render(<CpmModelView fleetId="A" />);
    view.rerender(<CpmModelView fleetId="B" />);
    await waitFor(() => expect(screen.getAllByText("New fleet's model").length).toBeGreaterThan(0));
    await act(async () => releaseOld());
    expect(screen.getAllByText("New fleet's model").length).toBeGreaterThan(0);
    expect(screen.queryAllByText("Old fleet's model")).toHaveLength(0);
  });

  it("does not read at all when told the panel is unavailable", async () => {
    render(<CpmModelView unavailableReason="No fleets are assigned to your account." />);
    expect(screen.getByText("No fleets are assigned to your account.")).toBeInTheDocument();
    expect(mockAuthFetch).not.toHaveBeenCalled();
  });

  it("reads Unavailable when the fetch rejects", async () => {
    mockAuthFetch.mockRejectedValueOnce(new Error("Network error"));
    const { container } = render(<CpmModelView />);

    await waitFor(() => {
      expect(screen.getByText("Unavailable")).toBeInTheDocument();
    });
    expect(container.textContent).not.toMatch(/Network error/);
  });
});
