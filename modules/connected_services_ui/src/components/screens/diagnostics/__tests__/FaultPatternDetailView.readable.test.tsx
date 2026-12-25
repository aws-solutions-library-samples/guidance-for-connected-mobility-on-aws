// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * FaultPatternDetailView — readable labels and rates
 * (issue 2026-11-10-cs-quality-screens-raw-keys-and-rates).
 *
 * Values shaped like the live P1B0 pattern o1 filmed on 2026-11-10: ranked causes
 * showed `supplier_lot` and "0.1000". The BarChart is replaced by a stub that
 * records its props, because jsdom renders no axis tick text (so a chart test
 * reading the DOM would pass with raw rates).
 */

import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const chartProps = vi.hoisted(() => [] as Record<string, unknown>[]);

vi.mock("@cloudscape-design/components/bar-chart", () => ({
  default: (props: Record<string, unknown>) => {
    chartProps.push(props);
    return <div data-testid="bar-chart-stub" />;
  },
}));

vi.mock("../../../../api/populationClient", () => ({
  getPatternDetail: vi.fn(),
  startInvestigation: vi.fn(),
}));

vi.mock("../../../../auth", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../../auth")>();
  return { ...actual, getSession: vi.fn() };
});

import { getPatternDetail } from "../../../../api/populationClient";
import { getSession } from "../../../../auth";
import FaultPatternDetailView from "../FaultPatternDetailView";

const mockGetPatternDetail = vi.mocked(getPatternDetail);
const mockGetSession = vi.mocked(getSession);

const LIVE_DETAIL = {
  patternId: "1475eb51ef302264",
  codeFamily: "P1B0",
  topCause: { cohortDimension: "supplier_lot", cohortValue: "SUP-B/DUI-L05-B", candidateRank: 1, rateRatio: 5.0625, pValue: 0.0000001 },
  candidateCount: 3,
  vehiclesAffected: 31,
  vehiclesInService: 310,
  rate: 0.1,
  firstDetectedMonth: "2026-08-01",
  trend: "stable",
  method: "poisson_bonferroni",
  computedAt: "2026-11-10T01:00:00+00:00",
  parametersVersion: "1.0.0",
  candidates: [
    {
      cohortDimension: "supplier_lot", cohortValue: "SUP-B/DUI-L05-B", candidateRank: 1, patternGroupId: "1475eb51ef302264",
      vehiclesAffected: 31, vehiclesInService: 310, rate: 0.1, rateRest: 0.0198, rateRatio: 5.0625, pValue: 0.0000001, trend: "stable",
    },
    {
      cohortDimension: "build_window_4m", cohortValue: "2024-09:2024-12", candidateRank: 2, patternGroupId: "1475eb51ef302264",
      vehiclesAffected: 33, vehiclesInService: 605, rate: 0.0545, rateRest: 0.021, rateRatio: 2.618, pValue: 0.0004, trend: "falling",
    },
    {
      cohortDimension: "assembly_plant", cohortValue: null, candidateRank: 3, patternGroupId: "1475eb51ef302264",
      vehiclesAffected: 2, vehiclesInService: 900, rate: 0.0006, rateRest: 0.0002, rateRatio: 3.0, pValue: 0.03, trend: "rising",
    },
  ],
  affectedVinsSample: [
    { vin: "MRDAZ01S0RC016R1T", model: "Azimuth", modelYear: 2024, assemblyPlant: "CGA", buildMonth: "2024-10", componentLot: "DUI-L05-B" },
    { vin: "MRDAZ01S0RR01W9DK", model: "Azimuth", modelYear: 2024, assemblyPlant: "RNO", buildMonth: "2024-09", componentLot: "DUI-L05-B" },
  ],
  investigation: null,
  investigationLookup: "ok",
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  chartProps.length = 0;
});

beforeEach(() => {
  mockGetSession.mockReturnValue({ alias: "reader@test.com", groups: ["connected-services"] as const });
  mockGetPatternDetail.mockResolvedValue({ kind: "ok", body: LIVE_DETAIL as never });
});

function renderDetail() {
  return render(
    <MemoryRouter initialEntries={["/diagnostics/fault-patterns/1475eb51ef302264"]}>
      <Routes>
        <Route path="/diagnostics/fault-patterns/:patternId" element={<FaultPatternDetailView />} />
      </Routes>
    </MemoryRouter>,
  );
}

async function candidatesText(): Promise<string> {
  const table = await screen.findByTestId("fp-detail-candidates-table");
  await waitFor(() => {
    expect(table.querySelectorAll("tbody tr").length).toBe(3);
  });
  return table.textContent ?? "";
}

describe("ranked causes: readable dimension, value, rate, ratio and trend", () => {
  it("shows each dimension as a label and a build window as month names", async () => {
    renderDetail();
    const text = await candidatesText();
    const table = within(screen.getByTestId("fp-detail-candidates-table"));
    expect(table.getByText("Supplier lot")).toBeTruthy();
    expect(table.getByText("Build window (4 months)")).toBeTruthy();
    expect(table.getByText("Sep 2024 – Dec 2024")).toBeTruthy();
    expect(table.getByText("Plant")).toBeTruthy();
    expect(text).not.toMatch(/supplier_lot|build_window_|assembly_plant|2024-09:2024-12/);
  });

  it("shows the rate per 1,000 vehicles to one decimal and the ratio to one decimal", async () => {
    renderDetail();
    const text = await candidatesText();
    expect(text).toContain("Rate per 1,000 vehicles");
    expect(screen.getByText("100.0")).toBeTruthy(); // 0.1
    expect(screen.getByText("54.5")).toBeTruthy();  // 0.0545
    expect(screen.getByText("0.6")).toBeTruthy();   // 0.0006
    expect(screen.getByText("5.1×")).toBeTruthy();
    expect(screen.getByText("2.6×")).toBeTruthy();
    expect(text).not.toMatch(/0\.\d{4}/);
  });

  it("shows the trend as a word with a capital, not the API value", async () => {
    renderDetail();
    const text = await candidatesText();
    expect(screen.getByText("Stable")).toBeTruthy();
    expect(screen.getByText("Falling")).toBeTruthy();
    expect(screen.getByText("Rising")).toBeTruthy();
    expect(text).not.toMatch(/stable|falling|rising/);
  });
});

describe("rate comparison chart: per 1,000 vehicles, readable categories", () => {
  async function lastChart(): Promise<Record<string, unknown>> {
    await screen.findByTestId("bar-chart-stub");
    const props = chartProps[chartProps.length - 1];
    if (!props) throw new Error("BarChart was not rendered");
    return props;
  }

  type Series = { title: string; data: { x: string; y: number }[]; valueFormatter?: (v: number) => string };

  it("plots both series per 1,000 vehicles", async () => {
    renderDetail();
    const props = await lastChart();
    const series = props.series as Series[];
    const cohort = series.find((s) => s.title === "Cohort rate");
    const rest = series.find((s) => s.title === "Rest of population");
    expect(cohort?.data.map((d) => d.y)).toEqual([
      expect.closeTo(100, 6), expect.closeTo(54.5, 6), expect.closeTo(0.6, 6),
    ]);
    expect(rest?.data.map((d) => d.y)).toEqual([
      expect.closeTo(19.8, 6), expect.closeTo(21, 6), expect.closeTo(0.2, 6),
    ]);
    expect(props.yTitle).toBe("Rate per 1,000 vehicles");
  });

  it("labels categories with readable values (and Rank N when a value is missing)", async () => {
    renderDetail();
    const props = await lastChart();
    const series = props.series as Series[];
    expect(series[0].data.map((d) => d.x)).toEqual(["SUP-B/DUI-L05-B", "Sep 2024 – Dec 2024", "Rank 3"]);
  });

  it("formats ticks and popover values without four-decimal fractions", async () => {
    renderDetail();
    const props = await lastChart();
    const tick = props.yTickFormatter as (v: number) => string;
    expect(tick(20)).toBe("20");
    expect(tick(54.5)).toBe("54.5");
    const series = props.series as Series[];
    for (const s of series) {
      expect(s.valueFormatter?.(54.5)).toBe("54.5 per 1,000 vehicles");
    }
  });
});

describe("affected VIN sample: full 17-character VINs (round 2)", () => {
  it("shows every VIN whole, with no ellipsis", async () => {
    renderDetail();
    const table = await screen.findByTestId("fp-detail-vin-sample-table");
    await waitFor(() => {
      expect(table.querySelectorAll("tbody tr").length).toBe(2);
    });
    const vinTable = within(table);
    expect(vinTable.getByText("MRDAZ01S0RC016R1T")).toBeTruthy();
    expect(vinTable.getByText("MRDAZ01S0RR01W9DK")).toBeTruthy();
    for (const row of table.querySelectorAll("tbody tr")) {
      const vinCell = row.querySelector("td");
      expect(vinCell?.textContent ?? "").toMatch(/^[A-HJ-NPR-Z0-9]{17}$/);
    }
  });
});
