// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * VehicleRecordView.layout.test.tsx — the vehicle record at /vehicles/:vin sits in a container.
 *
 * Issue: issues/2026-10-28-vehicle-tables-match-across-portals/
 * User, 2026-10-28 walk 8.3 step 2: "it needs to be in a container as the tabs are overlapping
 * the top header". AppShell pulls the first element of every screen up into the header band
 * (PageHeader.css § "The overlap band"), so the record's first element must be a Container,
 * as on CMS's vehicle page, and every state (loading, not found, not configured, error, the
 * tabs) renders inside it.
 *
 * Verify: `npx vitest run src/components/screens/vehicles/__tests__/VehicleRecordView.layout.test.tsx`
 */

import { act, cleanup, render } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

import contract from "../../../../api/__fixtures__/vehicle-record-contract.json";
import type { VehicleRecord } from "../../../../api/vehicleRecordClient";

vi.mock("../../../../api/vehicleRecordClient", () => ({
  listVehicles: vi.fn(),
  getVehicleRecord: vi.fn(),
}));
vi.mock("../../../../api/simulationClient", () => ({
  listSimulations: vi.fn(),
  stopSimulation: vi.fn(),
  getSimulationApiBase: () => null,
}));
vi.mock("../../../../api/subscriptionsClient", async (importOriginal) => {
  const actual = (await importOriginal()) as Record<string, unknown>;
  return { ...actual, listVehiclesForSimulation: vi.fn(), getSubscriptionsApiBase: () => null };
});
vi.mock("../../../../api/populationClient", async (importOriginal) => {
  const actual = (await importOriginal()) as Record<string, unknown>;
  return { ...actual, getCampaigns: vi.fn() };
});

import { getVehicleRecord } from "../../../../api/vehicleRecordClient";
const mockGetVehicleRecord = vi.mocked(getVehicleRecord);

import VehicleRecordView from "../VehicleRecordView";

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const RECORD = contract.record_onboard_live.body as unknown as VehicleRecord;
const VIN = RECORD.vin;

function renderRecord() {
  return render(
    <MemoryRouter initialEntries={[`/vehicles/${VIN}`]}>
      <Routes>
        <Route path="/vehicles/:vin" element={<VehicleRecordView />} />
      </Routes>
    </MemoryRouter>,
  );
}

/**
 * The screen roots in SpaceBetween (the shape AppShell's band offset is calibrated on), its
 * only visible content is the record Container, and every text node sits inside it.
 * Returns the container wrapper.
 */
function recordContainer(container: HTMLElement) {
  const root = createWrapper(container).findSpaceBetween();
  expect(root?.getElement(), "the screen must root in SpaceBetween").toBe(container.firstElementChild);
  expect(root!.getElement().className, "SpaceBetween size l (20 px gap)").toMatch(/vertical-l_/);
  // Standard screen shape: a hidden settle marker first, then the content (the band offset
  // in PageHeader.css is calibrated on it).
  const marker = container.querySelector<HTMLElement>("[data-settle-marker='cs-settle-vehicle-record']");
  expect(marker, "the record's settle marker must render").not.toBeNull();
  expect(marker!.style.display).toBe("none");
  const box = container.querySelector<HTMLElement>('[data-testid="vehicle-record-container"]');
  expect(box, "the record container must render").not.toBeNull();
  expect(
    marker!.compareDocumentPosition(box!) & Node.DOCUMENT_POSITION_FOLLOWING,
    "the marker comes before the container",
  ).toBeTruthy();
  const wrapper = createWrapper(container).findContainer();
  expect(wrapper, "the record container must be a Cloudscape Container").not.toBeNull();
  expect(wrapper!.getElement(), "the record container must be the first Container").toBe(box);
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (!n.textContent?.trim() || marker!.contains(n)) continue;
    expect(box!.contains(n), `text "${n.textContent}" must be inside the record container`).toBe(true);
  }
  return wrapper!;
}

describe("vehicle record sits in a container", () => {
  it("a loaded record: the tabs render inside the container", async () => {
    mockGetVehicleRecord.mockResolvedValue({ kind: "ok", body: RECORD });
    const { container } = renderRecord();
    await act(async () => {});
    const box = recordContainer(container);
    const tabs = box.findContent().findTabs();
    expect(tabs, "Tabs must be inside the container").not.toBeNull();
    expect(tabs!.findTabLinkById("overview")).not.toBeNull();
  });

  it("loading: the spinner is inside the container", async () => {
    mockGetVehicleRecord.mockReturnValue(new Promise(() => {}));
    const { container } = renderRecord();
    await act(async () => {});
    expect(recordContainer(container).findContent().findSpinner()).not.toBeNull();
  });

  it.each([
    ["not found", { kind: "not_found" as const }, `No vehicle record for ${VIN}`],
    ["not configured", { kind: "not_configured" as const }, "The vehicle record service isn't configured for this portal"],
    ["error", { kind: "error" as const, status: 503, message: "x" }, "Couldn't load this vehicle record"],
  ])("%s: the alert is inside the container", async (_label, result, text) => {
    mockGetVehicleRecord.mockResolvedValue(result);
    const { container } = renderRecord();
    await act(async () => {});
    const alert = recordContainer(container).findContent().findAlert();
    expect(alert, "Alert must be inside the container").not.toBeNull();
    expect(alert!.getElement().textContent).toContain(text);
  });
});
