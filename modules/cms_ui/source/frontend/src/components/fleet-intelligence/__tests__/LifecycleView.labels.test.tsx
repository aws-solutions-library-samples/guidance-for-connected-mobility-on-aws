// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// issues/2026-10-09-lifecycle-count-and-labels/
//
// Verifies the KPI card is labelled "Lifecycle Population", not "Total
// Vehicles" (which disagreed with Cost per mile's 290 for the same fleet),
// and that the trend chart's x-axis renders month labels through a provided
// xTickFormatter.

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));
vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: () => ({ selectedFleetId: "demo-field-service" }),
}));
vi.mock("../../fleet-picker/useFleetSelection", () => ({ ALL_FLEETS_ID: "__all__" }));

// Capture the props LineChart receives so we can assert `xTickFormatter`
// is passed and returns a readable label (not the default auto-pick behavior
// that collapsed labels to zero in pass 1).
const capturedLineChartProps: Array<Record<string, unknown>> = [];
vi.mock("@cloudscape-design/components/line-chart", () => ({
  default: (props: Record<string, unknown>) => {
    capturedLineChartProps.push(props);
    return <div data-testid="line-chart-stub" />;
  },
}));

// Stub subcomponents that make their own network calls or carry heavy deps.
vi.mock("../AdpLifecycleView", () => ({ AdpLifecycleView: () => <div data-testid="adp-stub" /> }));
vi.mock("../../provenance", () => ({
  ProvenanceBadge: () => <span data-testid="prov-badge" />,
}));

import { authFetch } from "../../../utils/authFetch";
import LifecycleView from "../LifecycleView";

const mock = vi.mocked(authFetch);

const RESPONSE_BODY = {
  summary: {
    totalVehicles: 274,
    sellRecommendedCount: 1,
    sellSoonCount: 2,
    healthyCount: 268,
    insufficientDataCount: 3,
    tiresNeedReplacementCount: 10,
    avgMonthsToCrossover: 12,
    avgMonthlyDepreciation: 400,
    horizonMonths: 36,
  },
  fleetMonthlyTrend: [
    { yearMonth: "2026-07", avgMaintenance: 100, vehicleCount: 20 },
    { yearMonth: "2026-08", avgMaintenance: 110, vehicleCount: 20 },
    { yearMonth: "2026-09", avgMaintenance: 125, vehicleCount: 20 },
  ],
  rows: [],
  provenance: "simulated",
};

const json = (body: unknown, status = 200) =>
  Promise.resolve(new Response(JSON.stringify(body), { status }));

beforeEach(() => {
  mock.mockReset();
  capturedLineChartProps.length = 0;
  mock.mockImplementation(() => json(RESPONSE_BODY));
});

describe("LifecycleView — KPI label (issues/2026-10-09-lifecycle-count-and-labels/)", () => {
  it("renders the Lifecycle Population KPI and does NOT use 'Total Vehicles'", async () => {
    render(
      <MemoryRouter>
        <LifecycleView />
      </MemoryRouter>,
    );

    const kpiCards = await screen.findByTestId("kpi-cards");
    await waitFor(() => expect(kpiCards.textContent).toContain("274"));
    expect(kpiCards.textContent).toContain("Lifecycle Population");
    // The old label would conflate with Cost per mile's 290.
    expect(kpiCards.textContent).not.toContain("Total Vehicles");
  });
});

describe("LifecycleView — trend chart month tick labels", () => {
  it("passes an xTickFormatter that formats a Date as a 'short-month short-year' string", async () => {
    render(
      <MemoryRouter>
        <LifecycleView />
      </MemoryRouter>,
    );
    await waitFor(() => expect(capturedLineChartProps.length).toBeGreaterThan(0));
    const props = capturedLineChartProps[capturedLineChartProps.length - 1];
    expect(typeof props.xTickFormatter).toBe("function");

    const fmt = props.xTickFormatter as (d: Date) => string;
    // A known date must come out formatted; the exact string depends on the
    // runtime's locale, but it must contain the three-letter month abbrev.
    const label = fmt(new Date("2026-10-15T00:00:00Z"));
    expect(label).toMatch(/Oct/);
    expect(label).toMatch(/26/); // 2-digit year
  });
});
