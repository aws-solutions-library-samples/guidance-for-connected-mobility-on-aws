// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for HealthFindingsTab (spec fi-health-d D17).

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import type { Mock } from "vitest";

vi.mock("../fleetHealthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../fleetHealthApi")>()),
  fetchHealthFindings: vi.fn(),
}));

import { fetchHealthFindings } from "../fleetHealthApi";
import contract from "../fleetHealthApiContract.json";
import HealthFindingsTab from "../HealthFindingsTab";

const mockFetch = fetchHealthFindings as Mock;
const FRESH = contract.healthFindingsFresh.body;
const ROW = FRESH.data[0];

beforeEach(() => mockFetch.mockReset());

describe("HealthFindingsTab — ok data from contract", () => {
  it("renders the VIN, linked to the vehicle page", async () => {
    mockFetch.mockResolvedValue({ kind: "ok", ...FRESH });
    render(<HealthFindingsTab fleetId="flt-1" />);
    const vin = await screen.findByText(ROW.vin);
    expect(vin.closest("a")?.getAttribute("href")).toBe(`/vehicles/management/${ROW.vehicleId}`);
  });

  it("renders finding kind", async () => {
    mockFetch.mockResolvedValue({ kind: "ok", ...FRESH });
    render(<HealthFindingsTab fleetId="flt-1" />);
    // kind is tire_wear → rendered as "tire wear" (may appear in summary and/or table)
    await waitFor(() => expect(screen.getAllByText("tire wear").length).toBeGreaterThan(0));
  });

  it("renders severity badge", async () => {
    mockFetch.mockResolvedValue({ kind: "ok", ...FRESH });
    render(<HealthFindingsTab fleetId="flt-1" />);
    await waitFor(() => expect(screen.getByText("ATTENTION")).toBeInTheDocument());
  });

  it("renders headline", async () => {
    mockFetch.mockResolvedValue({ kind: "ok", ...FRESH });
    render(<HealthFindingsTab fleetId="flt-1" />);
    await waitFor(() => expect(screen.getByText(ROW.headline)).toBeInTheDocument());
  });

  it("shows summary counts", async () => {
    mockFetch.mockResolvedValue({ kind: "ok", ...FRESH });
    render(<HealthFindingsTab fleetId="flt-1" />);
    // attention: 1 from contract
    await waitFor(() => expect(screen.getByText("1")).toBeInTheDocument());
  });
});

describe("HealthFindingsTab — unavailable never empty table", () => {
  it("unavailable shows reason text, not empty table", async () => {
    mockFetch.mockResolvedValue({ kind: "unavailable", reason: "stale", lastComputedAt: null });
    render(<HealthFindingsTab fleetId="flt-1" />);
    expect(await screen.findByTestId("findings-unavailable")).toHaveTextContent("out of date");
    expect(screen.queryByText(/No live health findings/i)).not.toBeInTheDocument();
  });

  it("error shows message, not empty table", async () => {
    mockFetch.mockResolvedValue({ kind: "error", status: 503, message: "service_down" });
    render(<HealthFindingsTab fleetId="flt-1" />);
    expect(await screen.findByText("Health findings couldn't be loaded.")).toBeInTheDocument();
    expect(screen.queryByText(/No live health findings/i)).not.toBeInTheDocument();
  });
});
