// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * VehicleSoftwareHistoryView tests (SDV OTA v1a T7.4): rows newest first, empty text, VIN lookup
 * navigates with the encoded uppercased VIN, a bad VIN blocks, unconfigured / no OTA group make no request.
 */

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import VehicleSoftwareHistoryView from "../VehicleSoftwareHistoryView";
import { STORAGE_KEY_ID_TOKEN } from "../../../../auth";

const BASE = "https://ota.example.invalid/staging/api/v1/ota";

function setConfig(otaApiEndpoint: string | undefined) {
  window.runtimeConfig = {
    cognitoUserPoolId: "us-west-2_EXAMPLE",
    cognitoClientId: "client",
    cognitoDomain: "auth.example.invalid",
    connectedServicesApiEndpoint: "https://api.example.invalid",
    subscriptionsApiEndpoint: "",
    simulationApiEndpoint: "",
    dataProcessingApiEndpoint: "",
    simulationProductRuleName: "",
    callbackOrigin: "https://portal.example.invalid",
    ...(otaApiEndpoint === undefined ? {} : { otaApiEndpoint }),
  };
}

function b64url(obj: unknown): string {
  return btoa(JSON.stringify(obj)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function signIn(sub: string, groups: string[]) {
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, `${b64url({ alg: "none" })}.${b64url({ sub, "cognito:groups": groups })}.sig`);
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

const VIN = "1MERI00001TRW00001";
const T = Date.UTC(2026, 11, 10, 12, 0, 0);

// Deliberately out of order: middle, oldest, newest.
const ITEMS = [
  {
    vin: VIN, campaignId: "camp-mid", wave: 1, state: "INSTALLED", updatedAtMs: T + 1000,
    perTarget: [{ targetId: "zcu-front", state: "INSTALLED", fromVersion: "1.0.0", toVersion: "1.1.0" }],
  },
  { vin: VIN, campaignId: "camp-old", wave: 2, state: "ROLLED_BACK", reasonCode: "BOOT_FAIL", updatedAtMs: T },
  {
    vin: VIN, campaignId: "camp new/1", wave: 1, state: "DOWNLOADING", updatedAtMs: T + 2000,
    perTarget: [
      { targetId: "ecu-brake", state: "DOWNLOADING", fromVersion: "2.0.0", toVersion: "2.1.0" },
      { targetId: "zcu-rear", state: "PENDING", fromVersion: "3.0.0", toVersion: "3.0.1" },
    ],
  },
];

function LocationProbe() {
  const loc = useLocation();
  return <span data-testid="location">{loc.pathname}</span>;
}

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        {["/software/history", "/software/history/:vin"].map((p) => (
          <Route
            key={p}
            path={p}
            element={
              <>
                <VehicleSoftwareHistoryView />
                <LocationProbe />
              </>
            }
          />
        ))}
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  setConfig(BASE);
  signIn("user-a", ["sw-release-manager"]);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  delete window.runtimeConfig;
});

describe("VehicleSoftwareHistoryView", () => {
  it("fetches the VIN's history and lists it newest first", async () => {
    const fetchSpy = vi.spyOn(global, "fetch").mockResolvedValue(jsonResponse(200, { vin: VIN, items: ITEMS }));
    const { container } = renderAt(`/software/history/${VIN}`);
    await screen.findByText("camp-old");
    expect(container.querySelector('[data-settle-marker="cs-settle-vehicle-software-history"]')).toBeTruthy();
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(String(fetchSpy.mock.calls[0][0])).toBe(`${BASE}/vehicles/${VIN}/software-history`);
    expect((fetchSpy.mock.calls[0][1] as RequestInit).method).toBe("GET");
    const links = screen.getAllByTestId("sw-history-campaign-link");
    expect(links.map((l) => l.textContent)).toEqual(["camp new/1", "camp-mid", "camp-old"]);
    expect(links[0].getAttribute("href")).toBe("/software/ota-campaigns/camp%20new%2F1");
    expect(screen.getAllByTestId("sw-history-updated").map((c) => c.textContent)).toEqual([
      new Date(T + 2000).toISOString(),
      new Date(T + 1000).toISOString(),
      new Date(T).toISOString(),
    ]);
    expect(screen.getByText("ecu-brake 2.0.0→2.1.0 (DOWNLOADING)")).toBeTruthy();
    expect(screen.getByText("zcu-rear 3.0.0→3.0.1 (PENDING)")).toBeTruthy();
    expect(screen.getByText("BOOT_FAIL")).toBeTruthy();
  });

  it("a VIN from the address keeps its case (the table key is case-sensitive)", async () => {
    const fetchSpy = vi.spyOn(global, "fetch").mockResolvedValue(jsonResponse(200, { vin: "mrdn1", items: [] }));
    renderAt("/software/history/mrdn1");
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1));
    expect(String(fetchSpy.mock.calls[0][0])).toBe(`${BASE}/vehicles/mrdn1/software-history`);
  });

  it("empty history says no OTA campaign has reached the vehicle", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(jsonResponse(200, { vin: VIN, items: [] }));
    renderAt(`/software/history/${VIN}`);
    expect((await screen.findByTestId("sw-history-empty")).textContent).toBe(
      "No OTA campaign has reached this vehicle.",
    );
  });

  it("lookup navigates with the encoded, uppercased VIN and loads it", async () => {
    const fetchSpy = vi.spyOn(global, "fetch").mockResolvedValue(jsonResponse(200, { vin: "MRD/01", items: [] }));
    const { container } = renderAt("/software/history");
    expect(fetchSpy).not.toHaveBeenCalled();
    const input = container.querySelector('[data-testid="sw-history-vin-input"] input') as HTMLInputElement;
    fireEvent.change(input, { target: { value: "  mrd/01 " } });
    fireEvent.click(screen.getByTestId("sw-history-lookup-button"));
    await waitFor(() => expect(screen.getByTestId("location").textContent).toBe("/software/history/MRD%2F01"));
    await screen.findByTestId("sw-history-empty");
    expect(String(fetchSpy.mock.calls[0][0])).toBe(`${BASE}/vehicles/MRD%2F01/software-history`);
  });

  it("a bad VIN blocks the lookup", async () => {
    const fetchSpy = vi.spyOn(global, "fetch");
    const { container } = renderAt("/software/history");
    const input = container.querySelector('[data-testid="sw-history-vin-input"] input') as HTMLInputElement;
    for (const bad of ["", "has space", "x".repeat(65), "VIN\u00e9"]) {
      fireEvent.change(input, { target: { value: bad } });
      fireEvent.click(screen.getByTestId("sw-history-lookup-button"));
      await screen.findByText("Enter a VIN of 1 to 64 printable ASCII characters, no spaces.");
      expect(screen.getByTestId("location").textContent).toBe("/software/history");
    }
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("a bad VIN in the address shows an error and makes no request", async () => {
    const fetchSpy = vi.spyOn(global, "fetch");
    renderAt(`/software/history/${"x".repeat(65)}`);
    await screen.findByTestId("sw-history-bad-vin");
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("unconfigured endpoint: unavailable alert, no fetch, no count", async () => {
    setConfig(undefined);
    const fetchSpy = vi.spyOn(global, "fetch");
    const { container } = renderAt(`/software/history/${VIN}`);
    expect((await screen.findByTestId("sw-history-unavailable")).textContent).toContain("OTA API not configured");
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(container.textContent).not.toMatch(/\(0\)|0 items/);
  });

  it("no OTA group: alert naming both groups and no request", async () => {
    signIn("user-b", ["connected-services"]);
    const fetchSpy = vi.spyOn(global, "fetch");
    renderAt(`/software/history/${VIN}`);
    const alert = await screen.findByTestId("sw-history-no-ota-group");
    expect(alert.textContent).toContain("sw-release-manager");
    expect(alert.textContent).toContain("ota-campaign-operator");
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("error: error alert with Retry that refetches", async () => {
    const fetchSpy = vi
      .spyOn(global, "fetch")
      .mockResolvedValueOnce(jsonResponse(500, { error: "INTERNAL", message: "boom" }))
      .mockResolvedValueOnce(jsonResponse(200, { vin: VIN, items: ITEMS }));
    renderAt(`/software/history/${VIN}`);
    expect((await screen.findByTestId("sw-history-error")).textContent).toContain("INTERNAL: boom");
    fireEvent.click(screen.getByTestId("sw-history-retry"));
    await screen.findByText("camp-old");
    expect(fetchSpy).toHaveBeenCalledTimes(2);
  });
});
