// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * OtaCatalogView tests (SDV OTA v1a T7.2): rows, unconfigured, no OTA group, error + Retry, missing finalize time.
 */

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import OtaCatalogView from "../OtaCatalogView";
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
  const token = `${b64url({ alg: "none" })}.${b64url({ sub, "cognito:groups": groups })}.sig`;
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, token);
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

const SHA_A = "a".repeat(12) + "0123456789abcdef".repeat(3) + "0123";
const ITEMS = [
  {
    packageId: "zcu-front",
    version: "1.4.0",
    status: "FINAL",
    model: "meridian-ev",
    bankLayout: "A/B",
    sha256: SHA_A,
    size: 1048576,
    blockId: 7,
    rollbackCounter: 3,
    hardwareIds: ["hw-1", "hw-2"],
    registeredAtMs: Date.UTC(2026, 11, 1, 10, 0, 0),
    finalizedAtMs: Date.UTC(2026, 11, 2, 10, 0, 0),
  },
  {
    packageId: "ecu-brake",
    version: "2.0.0-rc",
    status: "PENDING",
    model: "meridian-ev",
    registeredAtMs: Date.UTC(2026, 11, 3, 10, 0, 0),
  },
];

function renderView() {
  return render(
    <MemoryRouter>
      <OtaCatalogView />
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

describe("OtaCatalogView", () => {
  it("renders the settle marker and one row per catalog item", async () => {
    const fetchSpy = vi.spyOn(global, "fetch").mockResolvedValue(jsonResponse(200, { items: ITEMS, truncated: false }));
    const { container } = renderView();
    await screen.findByText("zcu-front");
    expect(screen.getByText("ecu-brake")).toBeTruthy();
    expect(screen.getByText("1,048,576")).toBeTruthy();
    expect(screen.getByText("hw-1, hw-2")).toBeTruthy();
    expect(screen.getByText("2026-12-01T10:00:00.000Z")).toBeTruthy();
    const digest = screen.getByTitle(SHA_A);
    expect(digest.textContent).toBe(SHA_A.slice(0, 12));
    expect(container.querySelector('[data-settle-marker="cs-settle-ota-catalog-table"]')).toBeTruthy();
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const [url, init] = fetchSpy.mock.calls[0];
    expect(url).toBe(`${BASE}/catalog/packages`);
    expect((init as RequestInit).method).toBe("GET");
    expect(screen.getByText("(2)")).toBeTruthy();
  });

  it("shows — for a missing finalize time, never a 1970 date", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(jsonResponse(200, { items: ITEMS, truncated: false }));
    renderView();
    await screen.findByText("ecu-brake");
    const cells = screen.getAllByTestId("ota-catalog-finalized").map((c) => c.textContent);
    expect(cells).toEqual(["2026-12-02T10:00:00.000Z", "—"]);
  });

  it("lets timestamps break after the date so the table fits its container", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(jsonResponse(200, { items: ITEMS, truncated: false }));
    renderView();
    await screen.findByText("ecu-brake");
    const finalized = screen.getAllByTestId("ota-catalog-finalized");
    expect(finalized[0].querySelector("wbr")).not.toBeNull();
    expect(finalized[0].innerHTML.indexOf("<wbr>")).toBe("2026-12-02T".length);
    expect(finalized[1].querySelector("wbr")).toBeNull();
  });

  it("pairs block id with rollback counter and registered with finalized (fits 1440 px with the nav open)", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(jsonResponse(200, { items: ITEMS, truncated: false }));
    renderView();
    await screen.findByText("ecu-brake");
    expect(screen.getAllByRole("columnheader").length).toBe(10);
    expect(screen.getByText("7 / 3")).toBeTruthy();
  });

  it("filters on package, version and model text", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(jsonResponse(200, { items: ITEMS, truncated: false }));
    const { container } = renderView();
    await screen.findByText("zcu-front");
    const input = container.querySelector('[data-testid="ota-catalog-filter"] input') as HTMLInputElement;
    fireEvent.change(input, { target: { value: "2.0.0-rc" } });
    await waitFor(() => expect(screen.queryByText("zcu-front")).toBeNull());
    expect(screen.getByText("ecu-brake")).toBeTruthy();
  });

  it("shows the truncation counter and info line", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(jsonResponse(200, { items: ITEMS, truncated: true }));
    renderView();
    await screen.findByText("zcu-front");
    expect(screen.getByText("(≥2)")).toBeTruthy();
    expect(screen.getByTestId("ota-catalog-truncated").textContent).toContain("Showing the first 2 rows");
  });

  it("shows the empty state for no items", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(jsonResponse(200, { items: [], truncated: false }));
    renderView();
    expect(await screen.findByText("No package versions registered")).toBeTruthy();
  });

  it("unconfigured endpoint: unavailable alert, no fetch, no count", async () => {
    setConfig(undefined);
    const fetchSpy = vi.spyOn(global, "fetch");
    const { container } = renderView();
    const alert = await screen.findByTestId("ota-catalog-unavailable");
    expect(alert.textContent).toContain("OTA API not configured");
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(container.textContent).not.toMatch(/\(0\)|0 items/);
    expect(screen.queryByText("No package versions registered")).toBeNull();
  });

  it("no OTA group: alert naming both groups and no request", async () => {
    signIn("user-b", ["connected-services"]);
    const fetchSpy = vi.spyOn(global, "fetch");
    renderView();
    const alert = await screen.findByTestId("ota-catalog-no-ota-group");
    expect(alert.textContent).toContain("sw-release-manager");
    expect(alert.textContent).toContain("ota-campaign-operator");
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("error: error alert with Retry that refetches", async () => {
    const fetchSpy = vi
      .spyOn(global, "fetch")
      .mockResolvedValueOnce(jsonResponse(500, { error: "INTERNAL", message: "boom" }))
      .mockResolvedValueOnce(jsonResponse(200, { items: ITEMS, truncated: false }));
    renderView();
    const alert = await screen.findByTestId("ota-catalog-error");
    expect(alert.textContent).toContain("INTERNAL: boom");
    fireEvent.click(screen.getByTestId("ota-catalog-retry"));
    await screen.findByText("zcu-front");
    expect(fetchSpy).toHaveBeenCalledTimes(2);
  });
});
