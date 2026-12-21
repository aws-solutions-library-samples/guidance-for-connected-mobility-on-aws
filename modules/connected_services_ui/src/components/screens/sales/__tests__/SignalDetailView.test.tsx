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

import renames from "@vss/renames-6.1.json";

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

function renderAt(param: string, signals: SignalItem[] = [ABS, SPEED]) {
  fetchSignals.mockResolvedValue({ signals, count: signals.length });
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

// Old paths come from the renames file (the same alias the view uses), never literals:
// deployment/scripts/tests/test_vss_no_old_paths.py scans tracked .ts/.tsx for them.
// Pick a rename whose new path is not itself an old path, so the expectation is one hop.
const [OLD_PATH, NEW_PATH] = Object.entries(renames).find(([, to]) => !(to in renames))!;

const RENAMED: SignalItem = {
  signal_id: 40,
  signal_name: "RenamedSignal",
  status: "ACTIVE",
  vss_path: NEW_PATH,
  data_type: "BOOLEAN",
  signal_group: "adas",
} as SignalItem;

// A catalog row still carrying the old path (e.g. not yet migrated). A param equal to it
// must resolve to this row directly, never be remapped to RENAMED.
const STILL_OLD: SignalItem = {
  signal_id: 41,
  signal_name: "StillOldSignal",
  status: "ACTIVE",
  vss_path: OLD_PATH,
  data_type: "BOOLEAN",
  signal_group: "adas",
} as SignalItem;

describe("SignalDetailView old VSS path alias", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("shows the renamed row and a renamed notice for an old path", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    renderAt(OLD_PATH, [ABS, SPEED, RENAMED]);
    await settled();
    expect(screen.queryByTestId("signal-detail-not-found")).toBeNull();
    expect(screen.queryByText("RenamedSignal")).not.toBeNull();
    const alert = screen.getByTestId("signal-detail-renamed");
    expect(alert.textContent).toContain(OLD_PATH);
    expect(alert.textContent).toContain(NEW_PATH);
    expect(alert.textContent).toContain("VSS 6.1");
    expect(warn).toHaveBeenCalledWith(expect.stringContaining(OLD_PATH));
  });

  it("never remaps a param that matches a row directly", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    renderAt(OLD_PATH, [ABS, SPEED, RENAMED, STILL_OLD]);
    await settled();
    expect(screen.queryByText("StillOldSignal")).not.toBeNull();
    expect(screen.queryByText("RenamedSignal")).toBeNull();
    expect(screen.queryByTestId("signal-detail-renamed")).toBeNull();
    expect(warn).not.toHaveBeenCalled();
  });

  it("shows no renamed notice for a direct new-path match", async () => {
    renderAt(NEW_PATH, [ABS, SPEED, RENAMED]);
    await settled();
    expect(screen.queryByText("RenamedSignal")).not.toBeNull();
    expect(screen.queryByTestId("signal-detail-renamed")).toBeNull();
  });

  it("shows not found for an old path whose new path is not in the catalog", async () => {
    renderAt(OLD_PATH, [ABS, SPEED]);
    await settled();
    expect(screen.queryByTestId("signal-detail-not-found")).not.toBeNull();
    expect(screen.queryByTestId("signal-detail-renamed")).toBeNull();
    expect(screen.queryByText("Signal specification")).toBeNull();
  });

  it("still resolves an ID param with the renamed catalog loaded", async () => {
    renderAt(String(RENAMED.signal_id), [ABS, SPEED, RENAMED]);
    await settled();
    expect(screen.queryByText("RenamedSignal")).not.toBeNull();
    expect(screen.queryByTestId("signal-detail-renamed")).toBeNull();
  });
});
