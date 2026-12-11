// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * SignalDetailView resolves the route param against the catalog.
 *
 * Issue: issues/2026-09-20-signal-detail-never-resolves-by-signal-id/. The Signal Catalog
 * links by `signal_id`, which arrives as a JSON NUMBER (live: `1.0` for all 302 records),
 * while the route param is a string, so a strict `===` never matched and every row click
 * landed on "Signal not found". The fixture below uses the wire type (a number) on purpose;
 * it is not built by the catalog test's factory, which inherited the test's own type.
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { SignalItem, SignalsResponse } from "../../../../api/dataModelClient";

const fetchSignals = vi.fn<() => Promise<SignalsResponse | null>>();

vi.mock("../../../../api/dataModelClient", () => ({
  fetchSignals: () => fetchSignals(),
}));

import SignalDetailView from "../SignalDetailView";

const ABS: SignalItem = {
  signal_id: 1, // JSON number, as the live API sends it
  signal_name: "AbsIsActive",
  status: "ACTIVE",
  vss_path: "Vehicle.ADAS.ABS.IsActive",
  data_type: "BOOLEAN",
  signal_group: "adas",
} as SignalItem;

const SPEED: SignalItem = {
  signal_id: 12,
  signal_name: "VehicleSpeed",
  status: "ACTIVE",
  vss_path: "Vehicle.Speed",
  data_type: "FLOAT",
  signal_group: "powertrain",
} as SignalItem;

function renderAt(param: string) {
  fetchSignals.mockResolvedValue({ signals: [ABS, SPEED], count: 2 });
  return render(
    <MemoryRouter initialEntries={[`/data-model/signals/${encodeURIComponent(param)}`]}>
      <Routes>
        <Route path="/data-model/signals/:signalId" element={<SignalDetailView />} />
      </Routes>
    </MemoryRouter>,
  );
}

async function settled() {
  await waitFor(() => expect(screen.queryByText("Loading signal…")).toBeNull());
}

afterEach(() => {
  cleanup();
  fetchSignals.mockReset();
});

describe("SignalDetailView route resolution", () => {
  it("resolves the catalog's numeric signal_id link to that signal", async () => {
    renderAt(String(SPEED.signal_id)); // what SignalCatalogView links to: /data-model/signals/12
    await settled();
    expect(screen.queryByTestId("signal-detail-not-found")).toBeNull();
    expect(screen.queryByText("Signal specification")).not.toBeNull();
    expect(screen.queryByText("VehicleSpeed")).not.toBeNull();
  });

  it("still resolves a VSS path", async () => {
    renderAt(ABS.vss_path);
    await settled();
    expect(screen.queryByText("Signal specification")).not.toBeNull();
    expect(screen.queryByText("AbsIsActive")).not.toBeNull();
  });

  it("shows not found for an id the catalog does not have", async () => {
    renderAt("999");
    await settled();
    expect(screen.queryByTestId("signal-detail-not-found")).not.toBeNull();
    expect(screen.queryByText("Signal specification")).toBeNull();
  });
});
