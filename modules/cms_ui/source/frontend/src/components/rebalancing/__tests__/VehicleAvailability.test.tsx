// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for VehicleAvailability (spec G7E-D9, D11).
// Reads /utilization?dimension=vehicle; idle vehicles are rows with idleLastDay truthy.
// Unavailable never renders as a number.

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as rebalanceSource from "../rebalanceSource";
import VehicleAvailability from "../VehicleAvailability";
import { UNEXPECTED_SHAPE_REASON } from "../../fleet-intelligence/overview/fiApiSources";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

vi.mock("../rebalanceSource", async (importOriginal) => {
  const original = await importOriginal<typeof import("../rebalanceSource")>();
  return { ...original, fetchUtilization: vi.fn() };
});

const mockFetch = vi.mocked(rebalanceSource.fetchUtilization);

const FLEET_ID = "demo-rental-carshare";

const IDLE_ROWS = [
  {
    vin: "1HGBH41JXMN109186",
    vehicleId: "VEH-001",
    locationId: "ORD-AIRPORT",
    onRentHours: 0,
    availableHours: 168,
    utilizationPct: 0,
    onRentLastDay: false,
    idleLastDay: true,
  },
  {
    vin: "2HGBH41JXMN109187",
    vehicleId: "VEH-002",
    locationId: "ORD-AIRPORT",
    onRentHours: 5,
    availableHours: 163,
    utilizationPct: 3.1,
    onRentLastDay: false,
    idleLastDay: true,
  },
];

const NOT_IDLE_ROW = {
  vin: "3HGBH41JXMN109188",
  vehicleId: "VEH-003",
  locationId: "MDW-HUB",
  onRentHours: 10,
  availableHours: 158,
  utilizationPct: 6.3,
  onRentLastDay: true,
  idleLastDay: false,
};

function makeDataRead(rows: unknown[]): rebalanceSource.UtilizationRead {
  return {
    state: "data",
    fleetId: FLEET_ID,
    dimension: "vehicle",
    days: 7,
    dataAsOf: "2026-10-06",
    computedAt: "2026-10-07T06:41:00Z",
    cacheAgeHours: 1.2,
    summary: null,
    rows: rows as rebalanceSource.UtilizationRow[],
  };
}

beforeEach(() => {
  mockFetch.mockReset();
});

// ── No fleet ───────────────────────────────────────────────────────────────────

describe("VehicleAvailability: no fleet", () => {
  it("shows unavailable, no API call", async () => {
    render(<VehicleAvailability />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-availability").textContent).toContain(
        "Unavailable",
      ),
    );
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("no zero appears when no fleet is selected", async () => {
    render(<VehicleAvailability />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-availability").textContent).toContain(
        "Unavailable",
      ),
    );
    const text = screen.getByTestId("rebalance-panel-availability").textContent ?? "";
    expect(text).not.toMatch(/(^|[^\d.,])0(\.0+)?(?![\d.,])/);
  });

  it("no button rendered when no fleet", () => {
    const { container } = render(<VehicleAvailability />);
    expect(container.querySelectorAll("button")).toHaveLength(0);
  });
});

// ── Idle vehicle filtering ─────────────────────────────────────────────────────

describe("VehicleAvailability: idle filtering", () => {
  it("shows idle vehicles; non-idle rows are excluded", async () => {
    mockFetch.mockResolvedValue(makeDataRead([...IDLE_ROWS, NOT_IDLE_ROW]));
    render(<VehicleAvailability fleetId={FLEET_ID} />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-availability").textContent).toContain("VEH-001"),
    );
    const text = screen.getByTestId("rebalance-panel-availability").textContent ?? "";
    expect(text).toContain("VEH-001");
    expect(text).toContain("VEH-002");
    // VEH-003 is not idle — must not appear.
    expect(text).not.toContain("VEH-003");
  });

  it("no idle vehicles shows 'No idle vehicles.', not a zero or empty table", async () => {
    mockFetch.mockResolvedValue(makeDataRead([NOT_IDLE_ROW]));
    render(<VehicleAvailability fleetId={FLEET_ID} />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-availability").textContent).toContain(
        "No idle vehicles.",
      ),
    );
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("all-rows idle shows the table", async () => {
    mockFetch.mockResolvedValue(makeDataRead(IDLE_ROWS));
    render(<VehicleAvailability fleetId={FLEET_ID} />);
    await waitFor(() =>
      expect(screen.queryByRole("table")).toBeTruthy(),
    );
  });

  it("availableHours null renders '—', not 0", async () => {
    const rowNullHours = { ...IDLE_ROWS[0], availableHours: null };
    mockFetch.mockResolvedValue(makeDataRead([rowNullHours]));
    render(<VehicleAvailability fleetId={FLEET_ID} />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-availability").textContent).toContain("VEH-001"),
    );
    // The table should not render "0" for the null availableHours.
    const text = screen.getByTestId("rebalance-panel-availability").textContent ?? "";
    expect(text).not.toMatch(/\b0\b/);
  });
});

// ── Unavailability ─────────────────────────────────────────────────────────────

describe("VehicleAvailability: unavailability", () => {
  it("unavailable source shows Unavailable with reason, no table", async () => {
    mockFetch.mockResolvedValue({ state: "unavailable", reason: "Cache stale." });
    render(<VehicleAvailability fleetId={FLEET_ID} />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-availability").textContent).toContain(
        "Unavailable",
      ),
    );
    expect(screen.getByTestId("rebalance-panel-availability").textContent).toContain(
      "Cache stale.",
    );
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("UNEXPECTED_SHAPE_REASON propagates", async () => {
    mockFetch.mockResolvedValue({ state: "unavailable", reason: UNEXPECTED_SHAPE_REASON });
    render(<VehicleAvailability fleetId={FLEET_ID} />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-availability").textContent).toContain(
        UNEXPECTED_SHAPE_REASON,
      ),
    );
  });

  it("no zero in unavailable state", async () => {
    mockFetch.mockResolvedValue({ state: "unavailable", reason: "Depot fleet." });
    render(<VehicleAvailability fleetId={FLEET_ID} />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-availability").textContent).toContain(
        "Unavailable",
      ),
    );
    const text = screen.getByTestId("rebalance-panel-availability").textContent ?? "";
    expect(text).not.toMatch(/(^|[^\d.,])0(\.0+)?(?![\d.,])/);
  });
});

// ── Fetch params ───────────────────────────────────────────────────────────────

describe("VehicleAvailability: fetch params", () => {
  it("calls fetchUtilization with dimension=vehicle", async () => {
    mockFetch.mockResolvedValue(makeDataRead([]));
    render(<VehicleAvailability fleetId={FLEET_ID} />);
    await waitFor(() => expect(mockFetch).toHaveBeenCalled());
    const args = mockFetch.mock.calls[0][0];
    expect(args.fleetId).toBe(FLEET_ID);
    expect(args.dimension).toBe("vehicle");
  });
});


// ── Pagination (c-W8) ──────────────────────────────────────────────────────────

describe("VehicleAvailability: pagination", () => {
  it("c-W8: 26 idle rows renders pager with 2 pages; only first 25 rows appear on page 1", async () => {
    const rows26 = Array.from({ length: 26 }, (_, i) => ({
      vehicleId: `VEH-P${String(i).padStart(3, "0")}`,
      vin: null,
      locationId: "ORD-AIRPORT",
      onRentHours: 0,
      availableHours: 168,
      utilizationPct: 0,
      onRentLastDay: false,
      idleLastDay: true,
    }));
    mockFetch.mockResolvedValue(makeDataRead(rows26));
    render(<VehicleAvailability fleetId={FLEET_ID} />);
    await waitFor(() => screen.getByText("VEH-P000"));

    // Pager must appear for 26 idle rows (PAGE_SIZE = 25).
    await waitFor(() => {
      expect(createWrapper(document.body).findPagination(), "pagination should appear for 26 idle rows").not.toBeNull();
    });
    const pager = createWrapper(document.body).findPagination()!;

    // Row 25 (VEH-P025) must NOT be visible on page 1.
    expect(screen.queryByText("VEH-P025")).toBeNull();

    // Navigate to page 2: VEH-P025 appears, VEH-P000 leaves.
    pager.findPageNumberByIndex(2)!.click();
    await waitFor(() => expect(screen.getByText("VEH-P025")).toBeInTheDocument());
    expect(screen.queryByText("VEH-P000")).toBeNull();
  });
});
