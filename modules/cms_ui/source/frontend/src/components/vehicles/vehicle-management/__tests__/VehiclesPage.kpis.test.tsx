// SPDX-License-Identifier: Apache-2.0
/**
 * Vehicles page KPI cards read the API's fleet-wide summary.
 *
 * issues/2026-10-01-cms-ig-capture-defects/ — the page showed "Connected 0"
 * with a connected vehicle on another page, and "Needs Service" as
 * total - connected (every offline vehicle "needed service").
 */
import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

vi.mock("../components/vehicles-table", () => ({ default: () => <div data-testid="table" /> }));
vi.mock("../components/VehicleMapView", () => ({ default: () => <div /> }));

import { VehiclesPage } from "../components/VehiclesPage";
import { parseVehicleListSummary } from "../vehicleListSummary";

const disconnectedPage = Array.from({ length: 25 }, (_, i) => ({
  vehicleId: `VEH-${i}`,
  connectionStatus: "disconnected",
  activityStatus: "active",
}));

function renderPage(summary: unknown) {
  return render(
    <VehiclesPage
      vehicles={disconnectedPage}
      totalVehicleCount={100}
      summary={summary}
      notifications={[]}
      selectedItems={[]}
      setSelectedItems={() => {}}
    />
  );
}

describe("VehiclesPage KPI cards", () => {
  it("shows the API's fleet-wide connected count, not the loaded page's", () => {
    // Every loaded row is disconnected; the fleet has 1 connected elsewhere.
    renderPage({ connected: 1, needsService: 9 });
    expect(screen.getByTestId("kpi-connected")).toHaveTextContent(/^1$/);
    expect(screen.getByText("1% of fleet")).toBeInTheDocument();
  });

  it("shows Needs Service from open alerts, not total minus connected", () => {
    renderPage({ connected: 1, needsService: 9 });
    expect(screen.getByTestId("kpi-needs-service")).toHaveTextContent(/^9$/);
  });

  it("shows — rather than 0 when the API couldn't supply needs-service", () => {
    renderPage({ connected: 3, needsService: null });
    expect(screen.getByTestId("kpi-needs-service")).toHaveTextContent("—");
  });

  it("shows — for both figures when the API sent no summary", () => {
    renderPage(null);
    expect(screen.getByTestId("kpi-connected")).toHaveTextContent("—");
    expect(screen.getByTestId("kpi-needs-service")).toHaveTextContent("—");
    // W2: a null summary (loading or failed fetch) shows "—" on Avg. Mileage too,
    // not "Couldn't load" (that text is reserved for a sent summary whose snapshot read failed).
    expect(screen.getByTestId("kpi-avg-mileage-no-reading")).toHaveTextContent("—");
  });
});

describe("parseVehicleListSummary", () => {
  it("passes valid counts through", () => {
    expect(parseVehicleListSummary({ connected: 2, needsService: 0 })).toEqual({
      connected: 2,
      needsService: 0,
      needsServiceUnknown: null,
      avgMileage: null,
      avgMileageCount: null,
      avgMileageAsOf: null,
    });
  });

  it("maps absent or malformed fields to null", () => {
    expect(parseVehicleListSummary(undefined)).toBeNull();
    expect(parseVehicleListSummary({ connected: "2", needsService: -1 })).toEqual({
      connected: null,
      needsService: null,
      needsServiceUnknown: null,
      avgMileage: null,
      avgMileageCount: null,
      avgMileageAsOf: null,
    });
  });

  it("rejects malformed avgMileage values", () => {
    expect(parseVehicleListSummary({ avgMileage: "15000" })).toEqual(
      expect.objectContaining({ avgMileage: null })
    );
    expect(parseVehicleListSummary({ avgMileage: -1 })).toEqual(
      expect.objectContaining({ avgMileage: null })
    );
    expect(parseVehicleListSummary({ avgMileage: NaN })).toEqual(
      expect.objectContaining({ avgMileage: null })
    );
  });

  it("rejects malformed avgMileageAsOf values", () => {
    expect(parseVehicleListSummary({ avgMileageAsOf: "" })).toEqual(
      expect.objectContaining({ avgMileageAsOf: null })
    );
    expect(parseVehicleListSummary({ avgMileageAsOf: 5 })).toEqual(
      expect.objectContaining({ avgMileageAsOf: null })
    );
  });

  it("passes valid avgMileageCount through (0 and positive)", () => {
    // W1: 0 means the read succeeded but no vehicles had an odometer.
    // The count() validator must not discard 0 — catches mutant M11.
    expect(parseVehicleListSummary({ avgMileageCount: 0 })).toEqual(
      expect.objectContaining({ avgMileageCount: 0 })
    );
    expect(parseVehicleListSummary({ avgMileageCount: 3 })).toEqual(
      expect.objectContaining({ avgMileageCount: 3 })
    );
  });

  it("rejects malformed avgMileageCount values", () => {
    expect(parseVehicleListSummary({ avgMileageCount: "2" })).toEqual(
      expect.objectContaining({ avgMileageCount: null })
    );
    expect(parseVehicleListSummary({ avgMileageCount: -1 })).toEqual(
      expect.objectContaining({ avgMileageCount: null })
    );
  });
});

// fixture: list_summary
import fixture from "../../__fixtures__/vehicle-contract-5.1.json";
const listSummary = (fixture as any).list_summary;

describe("VehiclesPage Avg. Mileage KPI — from contract fixture", () => {
  it("shows the floored mileage with its as-of date", () => {
    // fixture: avgMileage: 15000, avgMileageAsOf: "2025-10-21"
    renderPage(listSummary);
    expect(screen.getByTestId("kpi-avg-mileage")).toHaveTextContent("15,000");
    expect(screen.getByTestId("kpi-avg-mileage-as-of")).toHaveTextContent("as of 2025-10-21");
  });

  it("shows no figure (kpi-avg-mileage absent) when avgMileage is null", () => {
    renderPage({ connected: 1, needsService: 0, avgMileage: null, needsServiceUnknown: null });
    expect(screen.queryByTestId("kpi-avg-mileage")).toBeNull();
  });

  it("shows the API mileage integer as-is (backend sends rounded value)", () => {
    // Backend sends round(mean); no floor in the UI.
    renderPage({ connected: 0, needsService: 0, avgMileage: 21268, avgMileageAsOf: "2025-10-01", needsServiceUnknown: 0 });
    expect(screen.getByTestId("kpi-avg-mileage")).toHaveTextContent("21,268");
  });

  it("shows 'No reading yet' when avgMileageCount is 0 (read worked, no odometers)", () => {
    renderPage({ connected: 0, needsService: 0, avgMileage: null, avgMileageCount: 0, needsServiceUnknown: null });
    expect(screen.queryByTestId("kpi-avg-mileage")).toBeNull();
    expect(screen.getByTestId("kpi-avg-mileage-no-reading")).toHaveTextContent("No reading yet");
  });

  it("shows 'Couldn't load' when avgMileageCount is null (snapshot read failed)", () => {
    renderPage({ connected: 0, needsService: 0, avgMileage: null, avgMileageCount: null, needsServiceUnknown: null });
    expect(screen.queryByTestId("kpi-avg-mileage")).toBeNull();
    expect(screen.getByTestId("kpi-avg-mileage-no-reading")).toHaveTextContent(/Couldn/);
  });

  it("shows 'No reading yet' for count 0 through the parser (W1+W2 pipe)", () => {
    // Goes through parseVehicleListSummary so the parser must preserve avgMileageCount: 0
    // (catches mutant M11 which sets avgMileageCount: null in the parser).
    renderPage(parseVehicleListSummary({ ...listSummary, avgMileage: null, avgMileageCount: 0 }));
    expect(screen.queryByTestId("kpi-avg-mileage")).toBeNull();
    expect(screen.getByTestId("kpi-avg-mileage-no-reading")).toHaveTextContent("No reading yet");
  });
});

describe("VehiclesPage Needs Service unknown — from contract fixture", () => {
  it("shows the unknown count from the fixture", () => {
    // fixture: needsServiceUnknown: 1
    renderPage(listSummary);
    expect(screen.getByTestId("kpi-needs-service-unknown")).toHaveTextContent("1 unknown");
  });

  it("omits the unknown line when needsServiceUnknown is null", () => {
    renderPage({ connected: 0, needsService: 1, needsServiceUnknown: null });
    expect(screen.queryByTestId("kpi-needs-service-unknown")).toBeNull();
  });
});

// W3: assert Connected and Needs Service from the real fixture (catches a backend rename of
// either field: after UPDATE_FIXTURE=1 regen, the field would be absent → parsed null → "—").
describe("VehiclesPage Connected + Needs Service — from contract fixture", () => {
  it("shows fixture's connected and needsService through the parser", () => {
    // fixture: connected: 0, needsService: 1
    renderPage(parseVehicleListSummary(listSummary));
    expect(screen.getByTestId("kpi-connected")).toHaveTextContent(/^0$/);
    expect(screen.getByTestId("kpi-needs-service")).toHaveTextContent(/^1$/);
  });

  it("shows fixture's avgMileage and needsServiceUnknown through the parser (W1 pipe test)", () => {
    renderPage(parseVehicleListSummary(listSummary));
    expect(screen.getByTestId("kpi-avg-mileage")).toHaveTextContent("15,000");
    expect(screen.getByTestId("kpi-needs-service-unknown")).toHaveTextContent("1 unknown");
  });
});
