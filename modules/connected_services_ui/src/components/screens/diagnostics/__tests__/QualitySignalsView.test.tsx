// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * QualitySignalsView tests — live screen (stage D task 8.3c)
 *
 * Renders from contract JSON bodies (client module mocked).
 * One test per state per half: loading, unavailable, error, ok.
 * Tests independence: one half unavailable while the other shows.
 * Fit rules: wrapLines present, ≤ 7 columns for signals; ≤ 7 for rollup.
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../api/populationClient", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../../api/populationClient")>();
  return {
    ...actual,
    getSignals: vi.fn(),
    getHealthRollup: vi.fn(),
  };
});

import { getSignals, getHealthRollup } from "../../../../api/populationClient";
import QualitySignalsView from "../QualitySignalsView";
import CONTRACT from "../../../../api/__fixtures__/population-contract.json";
import { getTableFit } from "../../tableTestHelpers";

const mockGetSignals = vi.mocked(getSignals);
const mockGetHealthRollup = vi.mocked(getHealthRollup);

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderView() {
  return render(
    <MemoryRouter initialEntries={["/diagnostics/quality-signals"]}>
      <QualitySignalsView />
    </MemoryRouter>,
  );
}

// Helper: default ok mocks for both halves (use in tests that focus on one half)
function mockBothOk() {
  mockGetSignals.mockResolvedValue({ kind: "ok", body: CONTRACT.signals_ok.body as never });
  mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: CONTRACT.health_rollup_ok.body as never });
}

// ── Settle marker ─────────────────────────────────────────────────────────────

describe("settle marker", () => {
  it("renders the screen's settleMarker", async () => {
    mockBothOk();
    renderView();
    const marker = await screen.findByTestId("quality-signals-settle-marker");
    expect(marker.textContent).toContain("cs-settle-quality-signals-trend-panel");
  });
});

// ── Signals — loading ─────────────────────────────────────────────────────────

describe("signals loading state", () => {
  it("shows loading indicator while signals fetch is in flight", () => {
    mockGetSignals.mockReturnValue(new Promise(() => undefined));
    mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: CONTRACT.health_rollup_ok.body as never });
    renderView();
    expect(screen.getByTestId("signals-loading")).toBeTruthy();
  });
});

// ── Signals — unavailable ─────────────────────────────────────────────────────

describe("signals unavailable state", () => {
  it("shows unavailable alert when signals data is null", async () => {
    mockGetSignals.mockResolvedValue({
      kind: "unavailable",
      reason: "not_computed",
      lastComputedAt: null,
    });
    mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: CONTRACT.health_rollup_ok.body as never });
    renderView();
    const alert = await screen.findByTestId("signals-unavailable");
    expect(alert.textContent).toMatch(/unavailable/i);
  });

  it("shows last computed date in unavailable alert when provided", async () => {
    mockGetSignals.mockResolvedValue({
      kind: "unavailable",
      reason: "stale",
      lastComputedAt: "2026-10-01T00:00:00Z",
    });
    mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: CONTRACT.health_rollup_ok.body as never });
    renderView();
    const alert = await screen.findByTestId("signals-unavailable");
    expect(alert.textContent).toContain("2026-10-01T00:00:00Z");
  });

  it("shows unavailable when signals endpoint is not configured", async () => {
    mockGetSignals.mockResolvedValue({ kind: "not_configured" });
    mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: CONTRACT.health_rollup_ok.body as never });
    renderView();
    await screen.findByTestId("signals-unavailable");
  });
});

// ── Signals — error ───────────────────────────────────────────────────────────

describe("signals error state", () => {
  it("shows server message verbatim in signals error alert", async () => {
    mockGetSignals.mockResolvedValue({
      kind: "error",
      status: 500,
      message: "Signals internal error from test",
    });
    mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: CONTRACT.health_rollup_ok.body as never });
    renderView();
    const alert = await screen.findByTestId("signals-error");
    expect(alert.textContent).toContain("Signals internal error from test");
  });
});

// ── Signals — ok ─────────────────────────────────────────────────────────────

describe("signals ok state", () => {
  beforeEach(() => {
    mockGetSignals.mockResolvedValue({ kind: "ok", body: CONTRACT.signals_ok.body as never });
    mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: CONTRACT.health_rollup_ok.body as never });
  });

  it("renders the signals table", async () => {
    renderView();
    await screen.findByTestId("signals-table");
  });

  it("renders code family from contract body", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("C0561")).toBeTruthy();
    });
  });

  it("renders cohort as a readable dimension and value", async () => {
    renderView();
    await waitFor(() => {
      const cells = screen.getAllByText("Build window (2 months): Feb 2026 – Mar 2026");
      expect(cells.length).toBeGreaterThan(0);
    });
  });

  it("renders 30-day rate per 1,000 vehicles from contract (0.05 → 50.0)", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("50.0")).toBeTruthy();
    });
  });

  it("renders first signal date formatted", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("Aug 1, 2026")).toBeTruthy();
    });
  });
});

// ── Rollup — loading ──────────────────────────────────────────────────────────

describe("rollup loading state", () => {
  it("shows loading indicator while rollup fetch is in flight", () => {
    mockGetSignals.mockResolvedValue({ kind: "ok", body: CONTRACT.signals_ok.body as never });
    mockGetHealthRollup.mockReturnValue(new Promise(() => undefined));
    renderView();
    expect(screen.getByTestId("rollup-loading")).toBeTruthy();
  });
});

// ── Rollup — unavailable ──────────────────────────────────────────────────────

describe("rollup unavailable state", () => {
  it("shows unavailable alert when rollup data is null", async () => {
    mockGetSignals.mockResolvedValue({ kind: "ok", body: CONTRACT.signals_ok.body as never });
    mockGetHealthRollup.mockResolvedValue({
      kind: "unavailable",
      reason: "not_computed",
      lastComputedAt: null,
    });
    renderView();
    const alert = await screen.findByTestId("rollup-unavailable");
    expect(alert.textContent).toMatch(/unavailable/i);
  });

  it("shows last computed date in rollup unavailable alert", async () => {
    mockGetSignals.mockResolvedValue({ kind: "ok", body: CONTRACT.signals_ok.body as never });
    mockGetHealthRollup.mockResolvedValue({
      kind: "unavailable",
      reason: "stale",
      lastComputedAt: "2026-09-30T00:00:00Z",
    });
    renderView();
    const alert = await screen.findByTestId("rollup-unavailable");
    expect(alert.textContent).toContain("2026-09-30T00:00:00Z");
  });
});

// ── Rollup — error ────────────────────────────────────────────────────────────

describe("rollup error state", () => {
  it("shows server message verbatim in rollup error alert", async () => {
    mockGetSignals.mockResolvedValue({ kind: "ok", body: CONTRACT.signals_ok.body as never });
    mockGetHealthRollup.mockResolvedValue({
      kind: "error",
      status: 500,
      message: "Rollup internal error from test",
    });
    renderView();
    const alert = await screen.findByTestId("rollup-error");
    expect(alert.textContent).toContain("Rollup internal error from test");
  });
});

// ── Rollup — ok ───────────────────────────────────────────────────────────────

describe("rollup ok state", () => {
  beforeEach(() => {
    mockGetSignals.mockResolvedValue({ kind: "ok", body: CONTRACT.signals_ok.body as never });
    mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: CONTRACT.health_rollup_ok.body as never });
  });

  it("renders the rollup table", async () => {
    renderView();
    await screen.findByTestId("rollup-table");
  });

  it("renders cohort value from contract body", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getAllByText("Azimuth").length).toBeGreaterThan(0);
    });
  });

  it("renders kind from contract body as a label", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("Brakes")).toBeTruthy();
    });
  });

  it("renders severity from contract body as a label", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("Soon")).toBeTruthy();
    });
  });

  it("renders managed-vehicle total from contract body", async () => {
    renderView();
    await waitFor(() => {
      const box = screen.getByTestId("rollup-total-vins");
      expect(box.textContent).toContain("2,500");
    });
  });
});

// ── Independence: one half unavailable, other ok ──────────────────────────────

describe("independence — halves are independent", () => {
  it("signals unavailable does not suppress rollup ok", async () => {
    mockGetSignals.mockResolvedValue({ kind: "unavailable", reason: "not_computed", lastComputedAt: null });
    mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: CONTRACT.health_rollup_ok.body as never });
    renderView();
    await screen.findByTestId("signals-unavailable");
    await screen.findByTestId("rollup-table");
  });

  it("rollup unavailable does not suppress signals ok", async () => {
    mockGetSignals.mockResolvedValue({ kind: "ok", body: CONTRACT.signals_ok.body as never });
    mockGetHealthRollup.mockResolvedValue({ kind: "unavailable", reason: "not_computed", lastComputedAt: null });
    renderView();
    await screen.findByTestId("signals-table");
    await screen.findByTestId("rollup-unavailable");
  });
});

// ── Fit rules ─────────────────────────────────────────────────────────────────

describe("fit rules", () => {
  beforeEach(() => { mockBothOk(); });

  it("signals table has wrapLines and ≤ 7 columns", async () => {
    renderView();
    const { columnCount, wrapLines } = await getTableFit("signals-table");
    expect(wrapLines).toBe(true);
    expect(columnCount).toBeLessThanOrEqual(7);
  });

  it("rollup table has wrapLines and ≤ 7 columns", async () => {
    renderView();
    const { columnCount, wrapLines } = await getTableFit("rollup-table");
    expect(wrapLines).toBe(true);
    expect(columnCount).toBeLessThanOrEqual(7);
  });
});

// ── No write controls ─────────────────────────────────────────────────────────

describe("no write controls (counts only, no Investigate/Accept/Decline/Issue)", () => {
  it("renders no Investigate button", async () => {
    mockBothOk();
    renderView();
    await screen.findByTestId("signals-table");
    expect(screen.queryByRole("button", { name: /investigate/i })).toBeNull();
  });

  it("renders no Accept button", async () => {
    mockBothOk();
    renderView();
    await screen.findByTestId("signals-table");
    expect(screen.queryByRole("button", { name: /accept/i })).toBeNull();
  });
});


// ── C-W2: rollup dimension sends assembly_plant (not plant) ───────────────────

import userEvent from "@testing-library/user-event";

describe("rollup dimension Select sends correct server params (C-W2)", () => {
  beforeEach(() => { mockBothOk(); });

  it("selecting Plant sends assembly_plant as the cohortDimension", async () => {
    renderView();
    await screen.findByTestId("rollup-table");
    // Find trigger button inside the Select wrapper
    const wrapper = document.querySelector('[data-testid="rollup-dimension-select"]');
    const trigger = wrapper?.querySelector("button") ?? wrapper;
    expect(trigger).not.toBeNull();
    await userEvent.click(trigger as Element);
    // Option appears in the dropdown (may be in a portal)
    const plantOption = await screen.findByText("Plant");
    await userEvent.click(plantOption);
    await waitFor(() => {
      expect(mockGetHealthRollup).toHaveBeenCalledWith("assembly_plant");
    });
  });
});


// ── C-W9 (rev1): signals truncated flag — ≥ counter and info alert ────────────

describe("C-W9 (rev1): signals truncated flag — ≥ counter and info alert", () => {
  it("shows ≥ counter and info alert when collectAll returns truncated=true for signals", async () => {
    // Always return nextPageToken → real collectAll hits maxPages=10 → truncated=true
    mockGetSignals.mockResolvedValue({
      kind: "ok",
      body: {
        data: [CONTRACT.signals_ok.body.data[0] as never],
        nextPageToken: "always-more",
        computedAt: "2026-10-05T01:00:00Z",
      } as never,
    });
    mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: CONTRACT.health_rollup_ok.body as never });
    renderView();
    const alert = await screen.findByTestId("signals-truncated");
    expect(alert.textContent).toContain("more exist");
    // The signals table header must show ≥
    await screen.findByTestId("signals-table");
    const headers = document.querySelectorAll("[data-testid='signals-table'] header, [data-testid='signals-table'] .awsui-header");
    // Counter is inside the Table's header element; find it by checking the nearby text
    const tableEl = screen.getByTestId("signals-table");
    expect(tableEl.textContent).toMatch(/≥/);
  });

  it("shows no ≥ and no truncated alert when signals not truncated", async () => {
    mockGetSignals.mockResolvedValue({ kind: "ok", body: CONTRACT.signals_ok.body as never });
    mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: CONTRACT.health_rollup_ok.body as never });
    renderView();
    await screen.findByTestId("signals-table");
    expect(screen.queryByTestId("signals-truncated")).toBeNull();
    expect(screen.getByTestId("signals-table").textContent).not.toMatch(/≥/);
  });
});

// ── Readable labels and rates (issue 2026-11-10-cs-quality-screens-raw-keys-and-rates) ──
// Values shaped like the live staging rows o1 filmed on 2026-11-10.

describe("readable cohort labels and rates per 1,000 vehicles", () => {
  const LIVE_SIGNALS = {
    data: [
      {
        codeFamily: "P1AB", cohortDimension: "supplier_lot", cohortValue: "SUP-A/DUI-L06-A",
        rate30d: 0.0159, rate90d: 0.0032, riseRatio: 5.0, events30d: 5, vehiclesAffected30d: 5,
        firstSignalDate: "2026-10-01", parametersVersion: "1.0.0",
      },
      {
        codeFamily: "P0A7", cohortDimension: "build_window_4m", cohortValue: "2024-12:2025-03",
        rate30d: 0.0161, rate90d: 0.0018, riseRatio: 9.0, events30d: 6, vehiclesAffected30d: 6,
        firstSignalDate: "2026-10-01", parametersVersion: "1.0.0",
      },
      {
        codeFamily: "P1AB", cohortDimension: "assembly_plant", cohortValue: "RNO",
        rate30d: 0.0086, rate90d: 0.0019, riseRatio: 4.5, events30d: 9, vehiclesAffected30d: 9,
        firstSignalDate: "2026-10-01", parametersVersion: "1.0.0",
      },
    ],
    nextPageToken: null,
    computedAt: "2026-11-10T01:00:00+00:00",
  };
  const LIVE_ROLLUP = {
    cohortDimension: "model",
    data: [
      { cohortValue: "Azimuth", kindCounts: { diagnostics: { p0: 2 }, brakes: { attention: 457 } } },
    ],
    totalManagedVins: 2500,
    computedAt: "2026-11-10T01:00:00+00:00",
  };

  beforeEach(() => {
    mockGetSignals.mockResolvedValue({ kind: "ok", body: LIVE_SIGNALS as never });
    mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: LIVE_ROLLUP as never });
  });

  async function tableText(testId: string): Promise<string> {
    const table = await screen.findByTestId(testId);
    await waitFor(() => {
      expect(table.querySelectorAll("tbody tr").length).toBeGreaterThan(0);
    });
    return table.textContent ?? "";
  }

  it("shows each cohort's dimension as a label, never the key", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("Supplier lot: SUP-A/DUI-L06-A")).toBeTruthy();
      expect(screen.getByText("Build window (4 months): Dec 2024 – Mar 2025")).toBeTruthy();
      expect(screen.getByText("Plant: RNO")).toBeTruthy();
    });
    const text = await tableText("signals-table");
    expect(text).not.toMatch(/supplier_lot|build_window_|assembly_plant/);
  });

  it("shows 30- and 90-day rates per 1,000 vehicles to one decimal, ratios to one decimal", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("16.1")).toBeTruthy(); // 0.0161
      expect(screen.getByText("1.8")).toBeTruthy();  // 0.0018
      expect(screen.getByText("15.9")).toBeTruthy(); // 0.0159
      expect(screen.getByText("9.0×")).toBeTruthy();
    });
    const text = await tableText("signals-table");
    expect(text).toContain("30-day rate per 1,000 vehicles");
    expect(text).toContain("90-day rate per 1,000 vehicles");
    expect(text).not.toMatch(/0\.\d{4}/);
  });

  it("shows the rollup's kind and severity as labels (p0 → Urgent)", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("Urgent")).toBeTruthy();
      expect(screen.getByText("Diagnostics")).toBeTruthy();
      expect(screen.getByText("Attention")).toBeTruthy();
    });
    const text = await tableText("rollup-table");
    expect(text).not.toMatch(/p0|diagnostics|attention|brakes/);
  });
});

// ── ?minRise= (Command Center spec § D7: the Quality tile's click-through) ─────────

import createWrapper from "@cloudscape-design/components/test-utils/dom";

describe("?minRise= filters signals by rise ratio", () => {
  const sig = (codeFamily: string, riseRatio: number | null) => ({
    codeFamily, cohortDimension: "model", cohortValue: "Azimuth",
    rate30d: 0.01, rate90d: 0.005, riseRatio, events30d: 3, vehiclesAffected30d: 3,
    firstSignalDate: "2026-10-01", parametersVersion: "1.0.0",
  });
  const BODY = {
    data: [sig("P1AA", 1.5), sig("P2BB", 2.0), sig("P3CC", 3.4), sig("P4DD", null)],
    nextPageToken: null,
    computedAt: "2026-12-11T01:00:00+00:00",
  };

  function renderAt(path: string) {
    mockGetSignals.mockResolvedValue({ kind: "ok", body: BODY as never });
    mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: CONTRACT.health_rollup_ok.body as never });
    return render(
      <MemoryRouter initialEntries={[path]}>
        <QualitySignalsView />
      </MemoryRouter>,
    );
  }

  async function shownFamilies(): Promise<string[]> {
    const table = await screen.findByTestId("signals-table");
    await waitFor(() => expect(table.querySelectorAll("tbody tr").length).toBeGreaterThan(0));
    return ["P1AA", "P2BB", "P3CC", "P4DD"].filter((f) => (table.textContent ?? "").includes(f));
  }

  it("?minRise=2 keeps signals with riseRatio >= 2 (2.0 included) and shows a filter token", async () => {
    renderAt("/diagnostics/quality-signals?minRise=2");
    expect(await shownFamilies()).toEqual(["P2BB", "P3CC"]);
    const tokens = createWrapper().findTokenGroup('[data-testid="signals-min-rise-filter"]');
    expect(tokens, "minRise filter token").not.toBeNull();
    expect(tokens!.findTokens()[0].getElement().textContent).toContain("2");
  });

  it("clearing the token shows every signal again", async () => {
    renderAt("/diagnostics/quality-signals?minRise=2");
    expect(await shownFamilies()).toEqual(["P2BB", "P3CC"]);
    const tokens = createWrapper().findTokenGroup('[data-testid="signals-min-rise-filter"]')!;
    tokens.findToken(1)!.findDismiss().click();
    await waitFor(async () => expect(await shownFamilies()).toEqual(["P1AA", "P2BB", "P3CC", "P4DD"]));
    expect(createWrapper().findTokenGroup('[data-testid="signals-min-rise-filter"]')).toBeNull();
  });

  it.each(["abc", "", "NaN", "-"])("an invalid ?minRise=%s is ignored: every signal, no token", async (v) => {
    renderAt(`/diagnostics/quality-signals?minRise=${v}`);
    expect(await shownFamilies()).toEqual(["P1AA", "P2BB", "P3CC", "P4DD"]);
    expect(createWrapper().findTokenGroup('[data-testid="signals-min-rise-filter"]')).toBeNull();
  });
});

// ── ?minAffected= (Command Center review cycle 1: the Quality headline also needs ≥ 10 cars) ──

describe("?minAffected= filters signals by cars affected", () => {
  const sig = (codeFamily: string, riseRatio: number | null, vehiclesAffected30d: number | null) => ({
    codeFamily, cohortDimension: "model", cohortValue: "Azimuth",
    rate30d: 0.01, rate90d: 0.005, riseRatio, events30d: 3, vehiclesAffected30d,
    firstSignalDate: "2026-10-01", parametersVersion: "1.0.0",
  });
  const FAMILIES = ["A1AA", "B2BB", "C3CC", "D4DD", "E5EE"];
  const BODY = {
    data: [
      sig("A1AA", 3.0, 9),     // rise ok, too few cars
      sig("B2BB", 3.0, 10),    // both ok (10 included)
      sig("C3CC", 1.5, 40),    // too little rise
      sig("D4DD", 2.5, null),  // no car count: excluded
      sig("E5EE", 2.0, 25),    // both ok
    ],
    nextPageToken: null,
    computedAt: "2026-12-11T01:00:00+00:00",
  };

  function renderAt(path: string) {
    mockGetSignals.mockResolvedValue({ kind: "ok", body: BODY as never });
    mockGetHealthRollup.mockResolvedValue({ kind: "ok", body: CONTRACT.health_rollup_ok.body as never });
    return render(
      <MemoryRouter initialEntries={[path]}>
        <QualitySignalsView />
      </MemoryRouter>,
    );
  }

  async function shownFamilies(): Promise<string[]> {
    const table = await screen.findByTestId("signals-table");
    await waitFor(() => expect(table.querySelectorAll("tbody tr").length).toBeGreaterThan(0));
    return FAMILIES.filter((f) => (table.textContent ?? "").includes(f));
  }

  const token = () => createWrapper().findTokenGroup('[data-testid="signals-min-affected-filter"]');

  it("?minAffected=10 keeps vehiclesAffected30d >= 10, drops null counts, and shows a token", async () => {
    renderAt("/diagnostics/quality-signals?minAffected=10");
    expect(await shownFamilies()).toEqual(["B2BB", "C3CC", "E5EE"]);
    expect(token(), "minAffected filter token").not.toBeNull();
    expect(token()!.findTokens()[0].getElement().textContent).toContain("10");
  });

  it("the tile's link ?minRise=2&minAffected=10 applies both filters (matches the headline)", async () => {
    renderAt("/diagnostics/quality-signals?minRise=2&minAffected=10");
    expect(await shownFamilies()).toEqual(["B2BB", "E5EE"]);
  });

  it("clearing the token shows every signal again", async () => {
    renderAt("/diagnostics/quality-signals?minAffected=10");
    expect(await shownFamilies()).toEqual(["B2BB", "C3CC", "E5EE"]);
    token()!.findToken(1)!.findDismiss().click();
    await waitFor(async () => expect(await shownFamilies()).toEqual(FAMILIES));
    expect(token()).toBeNull();
  });

  it.each(["abc", "", "2.5", "-"])("an invalid ?minAffected=%s is ignored: every signal, no token", async (v) => {
    renderAt(`/diagnostics/quality-signals?minAffected=${v}`);
    expect(await shownFamilies()).toEqual(FAMILIES);
    expect(token()).toBeNull();
  });
});
