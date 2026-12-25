// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * RolloutMonitorView tests (SDV OTA v1a T7.4): live OTA rollout state.
 *
 * Campaign picker sets ?campaign=; per-wave failure rate over terminal cars against the campaign's own
 * thresholds (maxFailureRate, minTerminal); "—" with no terminal car; VIN link encoded; Refresh
 * refetches both calls; no hardcoded data source; unconfigured / no OTA group make no request.
 */

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import React from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import RolloutMonitorView from "../RolloutMonitorView";
import { STORAGE_KEY_ID_TOKEN } from "../../../../auth";

const BASE = "https://ota.example.invalid/staging/api/v1/ota";
const CAMPAIGN = "camp 1/a";
const ENC = encodeURIComponent(CAMPAIGN);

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

const T = Date.UTC(2026, 11, 10, 12, 0, 0);

function car(vin: string, wave: number, state: string, extra: Record<string, unknown> = {}) {
  return { vin, campaignId: CAMPAIGN, wave, state, updatedAtMs: T, ...extra };
}

/*
 * Thresholds: maxFailureRate 0.30, minTerminal 2.
 * Wave 1: 4 cars, 3 terminal (2 INSTALLED, 1 FAILED) + 1 DOWNLOADING → rate 1/3 = 33.3% > 30%, terminal 3 >= 2 → over.
 *   (Over all 4 cars it would be 25.0% → within: catches "rate over all cars".)
 * Wave 2: 3 cars, 1 terminal (ROLLED_BACK) + 2 in progress → rate 100.0% but terminal 1 < 2 → within.
 * Wave 3: 2 cars, none terminal → "—".
 * Wave 4: 5 cars, 4 terminal (3 INSTALLED, 1 FAILED) + 1 in progress → rate 25.0%: within at 30%,
 *   over against any hardcoded 5% threshold.
 */
const VEHICLES = [
  car("VIN/A 1", 1, "INSTALLED", {
    progressPct: 100,
    perTarget: [
      { targetId: "zcu-front", state: "INSTALLED", fromVersion: "1.0", toVersion: "1.1" },
      { targetId: "ecu-brake", state: "INSTALLED" },
    ],
  }),
  car("VINA2", 1, "INSTALLED"),
  car("VINA3", 1, "FAILED", { reasonCode: "HASH_MISMATCH" }),
  car("VINA4", 1, "DOWNLOADING", { progressPct: 40 }),
  car("VINB1", 2, "ROLLED_BACK"),
  car("VINB2", 2, "ACTIVATING"),
  car("VINB3", 2, "DOWNLOADING"),
  car("VINC1", 3, "OFFERED"),
  car("VINC2", 3, "DOWNLOADING"),
  car("VIND1", 4, "INSTALLED"),
  car("VIND2", 4, "INSTALLED"),
  car("VIND3", 4, "INSTALLED"),
  car("VIND4", 4, "FAILED"),
  car("VIND5", 4, "STAGING"),
];

const WAVES = [
  { wave: 1, size: 4 },
  { wave: 2, size: 10 },
  { wave: 3, size: 20 },
  { wave: 4, size: 5 },
];

const DETAIL = {
  campaignId: CAMPAIGN,
  status: "RUNNING",
  channel: "PROD",
  bundleId: "meridian-ev-base",
  bundleVersion: "2.1.0",
  expiresAtMs: Date.UTC(2027, 0, 31, 0, 0, 0),
  waves: WAVES,
  thresholds: { maxFailureRate: "0.30", maxCriticalEvents: 0, minTerminal: 2 },
  haltHistory: [
    { wave: 1, kind: "SYSTEM", reason: "failure rate", decidedAtMs: T, clearedAtMs: T + 60_000 },
    { wave: 2, kind: "OPERATOR", reason: "checking logs", decidedAtMs: T + 120_000 },
  ],
};

const ROLLOUT = {
  "campaign": { campaignId: CAMPAIGN, status: "RUNNING", channel: "PROD", bundleId: "meridian-ev-base",
    bundleVersion: "2.1.0", waves: WAVES },
  wave: null,
  counts: {},
  vehicles: VEHICLES,
};

/** Answers by URL so the order of the two parallel calls does not matter. */
function mockOta(overrides: { detail?: unknown; rollout?: unknown; list?: unknown } = {}) {
  return vi.spyOn(global, "fetch").mockImplementation(async (input) => {
    const url = String(input);
    if (url === `${BASE}/campaigns/${ENC}/rollout`) return jsonResponse(200, overrides.rollout ?? ROLLOUT);
    if (url === `${BASE}/campaigns/${ENC}`) return jsonResponse(200, overrides.detail ?? DETAIL);
    if (url === `${BASE}/campaigns`) return jsonResponse(200, overrides.list ?? { items: [], truncated: false });
    return jsonResponse(404, { error: "NOT_FOUND", message: url });
  });
}

function LocationProbe() {
  const loc = useLocation();
  return <span data-testid="location">{loc.pathname + loc.search}</span>;
}

function renderView(search = `?campaign=${ENC}`) {
  return render(
    <MemoryRouter initialEntries={[`/software/rollout${search}`]}>
      <Routes>
        <Route
          path="/software/rollout"
          element={
            <>
              <RolloutMonitorView />
              <LocationProbe />
            </>
          }
        />
      </Routes>
    </MemoryRouter>,
  );
}

async function waveCell(wave: number, kind: "rate" | "threshold"): Promise<string> {
  const el = await screen.findByTestId(`rollout-wave-${wave}-${kind}`);
  return el.textContent ?? "";
}

beforeEach(() => {
  setConfig(BASE);
  signIn("user-a", ["ota-campaign-operator"]);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  delete window.runtimeConfig;
});

describe("RolloutMonitorView — campaign picker", () => {
  it("without ?campaign= lists non-SIL OTA campaigns and choosing one sets ?campaign=", async () => {
    const fetchSpy = mockOta({
      list: {
        items: [
          { campaignId: CAMPAIGN, status: "RUNNING", bundleId: "meridian-ev-base", bundleVersion: "2.1.0" },
          { campaignId: "sil-run-1", status: "RUNNING", silRun: true },
        ],
        truncated: false,
      },
    });
    const { container } = renderView("");
    expect(container.querySelector('[data-settle-marker="cs-settle-rollout-monitor-progress-table"]')).toBeTruthy();
    const select = createWrapper(container).findSelect('[data-testid="rollout-campaign-select"]')!;
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1));
    expect(String(fetchSpy.mock.calls[0][0])).toBe(`${BASE}/campaigns`);
    select.openDropdown();
    await waitFor(() => expect(select.findDropdown().findOptions()).toHaveLength(1));
    expect(select.findDropdown().findOption(1)!.getElement().textContent).toContain(CAMPAIGN);
    select.selectOption(1);
    await waitFor(() =>
      expect(screen.getByTestId("location").textContent).toBe(`/software/rollout?campaign=${ENC.replace(/%20/g, "+")}`),
    );
    await screen.findByTestId("rollout-waves-table");
  });
});

describe("RolloutMonitorView — one campaign", () => {
  it("fetches the rollout and the campaign, and shows the summary", async () => {
    const fetchSpy = mockOta();
    const { container } = renderView();
    await screen.findByTestId("rollout-waves-table");
    const urls = fetchSpy.mock.calls.map((c) => String(c[0])).sort();
    expect(urls).toEqual([`${BASE}/campaigns/${ENC}`, `${BASE}/campaigns/${ENC}/rollout`]);
    for (const c of fetchSpy.mock.calls) expect((c[1] as RequestInit).method).toBe("GET");
    const summary = screen.getByTestId("rollout-summary");
    expect(summary.textContent).toContain("RUNNING");
    expect(summary.textContent).toContain("meridian-ev-base@2.1.0");
    expect(summary.textContent).toContain("PROD");
    expect(summary.textContent).toContain("2027-01-31T00:00:00.000Z");
    expect(screen.getByTestId("rollout-campaign-link").getAttribute("href")).toBe(`/software/ota-campaigns/${ENC}`);
    expect(container.querySelector('[data-settle-marker="cs-settle-rollout-monitor-progress-table"]')).toBeTruthy();
  });

  it("failure rate is over terminal cars and judged against the campaign thresholds", async () => {
    mockOta();
    renderView();
    // Wave 1: 1/3 terminal = 33.3% (not 25.0% over all cars), above 30% with 3 >= 2 terminal.
    expect(await waveCell(1, "rate")).toBe("33.3%");
    expect(await waveCell(1, "threshold")).toContain("over threshold");
    // Wave 2: 100% but only 1 terminal car, below minTerminal 2.
    expect(await waveCell(2, "rate")).toBe("100.0%");
    expect(await waveCell(2, "threshold")).toContain("within threshold");
    // Wave 4: 25.0% is within the campaign's 30%.
    expect(await waveCell(4, "rate")).toBe("25.0%");
    expect(await waveCell(4, "threshold")).toContain("within threshold");
    const text = screen.getByTestId("rollout-threshold-text").textContent ?? "";
    expect(text).toContain("30.0%");
    expect(text).toContain("at least 2 terminal cars");
  });

  it("a stricter campaign threshold flips the same wave to over threshold", async () => {
    mockOta({ detail: { ...DETAIL, thresholds: { maxFailureRate: "0.20", maxCriticalEvents: 0, minTerminal: 2 } } });
    renderView();
    expect(await waveCell(4, "threshold")).toContain("over threshold");
    expect(screen.getByTestId("rollout-threshold-text").textContent).toContain("20.0%");
  });

  it("a wave with no terminal car shows — and is within threshold", async () => {
    mockOta();
    renderView();
    expect(await waveCell(3, "rate")).toBe("—");
    expect(await waveCell(3, "threshold")).toContain("within threshold");
  });

  it("per-wave counts and sizes come from the cars and campaign.waves", async () => {
    mockOta();
    renderView();
    await screen.findByTestId("rollout-waves-table");
    const table = createWrapper(document.body).findTable('[data-testid="rollout-waves-table"]')!;
    const row1 = Array.from({ length: 8 }, (_, i) => table.findBodyCell(1, i + 1)!.getElement().textContent);
    // wave, size, seen, INSTALLED, FAILED, ROLLED_BACK, in progress
    expect(row1.slice(0, 7)).toEqual(["1", "4", "4", "2", "1", "0", "1"]);
    expect(table.findBodyCell(2, 2)!.getElement().textContent).toBe("10");
  });

  it("halt history shows decided / resumed ISO, or open", async () => {
    mockOta();
    renderView();
    const halts = await screen.findByTestId("rollout-halts-table");
    expect(halts.textContent).toContain("SYSTEM");
    expect(halts.textContent).toContain(new Date(T + 60_000).toISOString());
    expect(halts.textContent).toContain("OPERATOR");
    expect(halts.textContent).toContain("open");
  });

  it("cars: VIN links to the encoded software history, per-target states joined, filter by VIN/state", async () => {
    mockOta();
    const { container } = renderView();
    const cars = await screen.findByTestId("rollout-cars-table");
    const links = within(cars).getAllByTestId("rollout-vin-link");
    expect(links[0].getAttribute("href")).toBe("/software/history/VIN%2FA%201");
    expect(cars.textContent).toContain("zcu-front: INSTALLED, ecu-brake: INSTALLED");
    expect(cars.textContent).toContain("HASH_MISMATCH");
    expect(cars.textContent).toContain(new Date(T).toISOString());
    const input = container.querySelector('[data-testid="rollout-cars-filter"] input') as HTMLInputElement;
    fireEvent.change(input, { target: { value: "rolled_back" } });
    await waitFor(() => expect(within(cars).getAllByTestId("rollout-vin-link")).toHaveLength(1));
    expect(within(cars).getByTestId("rollout-vin-link").textContent).toBe("VINB1");
  });

  it("Refresh refetches both calls", async () => {
    const fetchSpy = mockOta();
    renderView();
    await screen.findByTestId("rollout-waves-table");
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByTestId("rollout-refresh"));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(4));
    const urls = fetchSpy.mock.calls.slice(2).map((c) => String(c[0])).sort();
    expect(urls).toEqual([`${BASE}/campaigns/${ENC}`, `${BASE}/campaigns/${ENC}/rollout`]);
  });

  it("error: error alert with the API's text and a Retry that refetches", async () => {
    let n = 0;
    const fetchSpy = vi.spyOn(global, "fetch").mockImplementation(async (input) => {
      n += 1;
      if (n <= 2) return jsonResponse(500, { error: "INTERNAL", message: "boom" });
      return String(input).endsWith("/rollout") ? jsonResponse(200, ROLLOUT) : jsonResponse(200, DETAIL);
    });
    renderView();
    const alert = await screen.findByTestId("rollout-error");
    expect(alert.textContent).toContain("INTERNAL: boom");
    fireEvent.click(screen.getByTestId("rollout-retry"));
    await screen.findByTestId("rollout-waves-table");
    expect(fetchSpy).toHaveBeenCalledTimes(4);
  });

  it("unconfigured endpoint: unavailable alert, no fetch, no tables", async () => {
    setConfig(undefined);
    const fetchSpy = vi.spyOn(global, "fetch");
    const { container } = renderView();
    expect((await screen.findByTestId("rollout-unavailable")).textContent).toContain("OTA API not configured");
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(screen.queryByTestId("rollout-cars-table")).toBeNull();
    expect(container.textContent).not.toMatch(/\(0\)|0 items/);
  });

  it("unconfigured endpoint without a campaign selected, unavailable alert, no fetch", async () => {
    setConfig(undefined);
    const fetchSpy = vi.spyOn(global, "fetch");
    renderView("");
    expect((await screen.findByTestId("rollout-unavailable")).textContent).toContain("OTA API not configured");
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("no OTA group: alert naming both groups and no request (with or without a campaign)", async () => {
    signIn("user-b", ["connected-services"]);
    const fetchSpy = vi.spyOn(global, "fetch");
    renderView();
    const alert = await screen.findByTestId("rollout-no-ota-group");
    expect(alert.textContent).toContain("sw-release-manager");
    expect(alert.textContent).toContain("ota-campaign-operator");
    cleanup();
    renderView("");
    await screen.findByTestId("rollout-no-ota-group");
    expect(fetchSpy).not.toHaveBeenCalled();
  });
});

describe("RolloutMonitorView — source", () => {
  it("has no hardcoded data source: the word fixture does not appear in the view", () => {
    const here = dirname(fileURLToPath(import.meta.url));
    const source = readFileSync(resolve(here, "../RolloutMonitorView.tsx"), "utf8");
    expect(source.length).toBeGreaterThan(1000);
    expect(source).not.toMatch(/fixture/i);
  });
});
