// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * DiagnosisWorkbenchView — readable candidate dimensions and ratios
 * (issue 2026-11-10-cs-quality-screens-raw-keys-and-rates).
 *
 * The contract fixture's completed investigation has no candidates, so this file
 * adds live-shaped ones (o1's P1B0 pattern, 2026-11-10).
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../api/populationClient", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../../api/populationClient")>();
  return {
    ...actual,
    getInvestigation: vi.fn(),
    decideInvestigation: vi.fn(),
    declineInvestigation: vi.fn(),
  };
});

vi.mock("../../../../auth", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../../auth")>();
  return { ...actual, getSession: vi.fn() };
});

import { decideInvestigation, getInvestigation } from "../../../../api/populationClient";
import { getSession } from "../../../../auth";
import DiagnosisWorkbenchView from "../DiagnosisWorkbenchView";
import CONTRACT from "../../../../api/__fixtures__/population-contract.json";

const mockGetInvestigation = vi.mocked(getInvestigation);
const mockGetSession = vi.mocked(getSession);
const mockDecideInvestigation = vi.mocked(decideInvestigation);

const INV_ID = "3f1c2b9a-7d4e-4c1a-9b2f-5e6d7c8a9b0c";

const COMPLETED = CONTRACT.investigation_completed.body;
const BODY = {
  ...COMPLETED,
  result: {
    ...COMPLETED.result,
    severity: "attention",
    confidence: "low",
    diagnosisSource: "rules",
    rootCause: { ...COMPLETED.result.rootCause, confidence: "low" },
    failureMode: { failureModeId: "FM-COMM-01", component: "telematics_unit", mechanism: "firmware_communication_fault", symptomCodes: ["U0073", "U0074"] },
    affectedVins: {
      count: 2,
      sample: [
        { vin: "MRDAZ01S0RC016R1T", model: "Azimuth", modelYear: 2024, assemblyPlant: "CGA", buildMonth: "2024-10", componentLot: "DUI-L05-B" },
        { vin: "MRDAZ01S0RR01W9DK", model: "Azimuth", modelYear: 2024, assemblyPlant: "RNO", buildMonth: "2024-09", componentLot: "DUI-L05-B" },
      ],
    },
    candidates: [
      {
        cohortDimension: "supplier_lot", cohortValue: "SUP-B/DUI-L05-B", candidateRank: 1, patternGroupId: "1475eb51ef302264",
        vehiclesAffected: 31, vehiclesInService: 310, rate: 0.1, rateRest: 0.0198, rateRatio: 5.0625, pValue: 0.0000001, trend: "stable",
      },
      {
        cohortDimension: "build_window_3m", cohortValue: "2024-09:2024-11", candidateRank: 2, patternGroupId: "1475eb51ef302264",
        vehiclesAffected: 33, vehiclesInService: 605, rate: 0.0545, rateRest: 0.021, rateRatio: 2.618, pValue: 0.0004, trend: "falling",
      },
    ],
  },
};

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-10-05T10:00:00Z") });
  mockGetSession.mockReturnValue({ alias: "reader@test.com", groups: ["connected-services"] as const });
  mockGetInvestigation.mockResolvedValue({ kind: "ok", body: BODY as never });
});

afterEach(() => { cleanup(); vi.clearAllMocks(); vi.useRealTimers(); });

function renderWorkbench() {
  return render(
    <MemoryRouter initialEntries={[`/software/workbench/${INV_ID}`]}>
      <Routes>
        <Route path="/software/workbench/:investigationId" element={<DiagnosisWorkbenchView />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("workbench candidates: readable dimension and value, ratio to one decimal", () => {
  it("shows labels, never the dimension keys", async () => {
    renderWorkbench();
    const table = await screen.findByTestId("wb-candidates-table");
    await waitFor(() => {
      expect(table.querySelectorAll("tbody tr").length).toBe(2);
    });
    const text = table.textContent ?? "";
    expect(text).toContain("Supplier lot");
    expect(text).toContain("Build window (3 months)");
    expect(text).toContain("Sep 2024 – Nov 2024");
    expect(text).toContain("5.1×");
    expect(text).toContain("2.6×");
    expect(text).not.toMatch(/supplier_lot|build_window_|2024-09:2024-11/);
  });
});

describe("workbench: tiny p-values, diagnosis source and confidence in plain words (round 2)", () => {
  it("shows a tiny p-value as < 0.0001, never 0.0000", async () => {
    renderWorkbench();
    const table = await screen.findByTestId("wb-candidates-table");
    await waitFor(() => {
      expect(table.querySelectorAll("tbody tr").length).toBe(2);
    });
    const text = table.textContent ?? "";
    expect(text).toContain("< 0.0001");
    expect(text).toContain("0.0004");
    expect(text).not.toContain("0.0000");
  });

  it("labels the rules path and its confidence", async () => {
    renderWorkbench();
    await screen.findByTestId("wb-result-diagnosis-source");
    expect(screen.getByTestId("wb-result-diagnosis-source").textContent).toBe("Rules fallback");
    expect(screen.getByTestId("wb-result-confidence").textContent).toBe("Low");
    expect(screen.getByTestId("wb-root-cause-confidence").textContent).toBe("Low");
  });

  it("labels the agent path", async () => {
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: { ...BODY, result: { ...BODY.result, diagnosisSource: "model", confidence: "high" } } as never,
    });
    renderWorkbench();
    await screen.findByTestId("wb-result-diagnosis-source");
    expect(screen.getByTestId("wb-result-diagnosis-source").textContent).toBe("Agent");
    expect(screen.getByTestId("wb-result-confidence").textContent).toBe("High");
  });
});

describe("workbench: full VINs and a labelled severity (round 2, same defects on S5)", () => {
  it("shows affected VINs whole (17 characters, no ellipsis)", async () => {
    renderWorkbench();
    const table = await screen.findByTestId("wb-affected-vin-table");
    await waitFor(() => {
      expect(table.querySelectorAll("tbody tr").length).toBe(2);
    });
    for (const row of table.querySelectorAll("tbody tr")) {
      expect(row.querySelector("td")?.textContent ?? "").toMatch(/^[A-HJ-NPR-Z0-9]{17}$/);
    }
    expect(table.textContent).toContain("MRDAZ01S0RC016R1T");
    expect(table.textContent).not.toContain("…");
  });

  it("shows the result's severity as a label", async () => {
    renderWorkbench();
    const sev = await screen.findByTestId("wb-result-severity");
    expect(sev.textContent).toBe("Attention");
  });
});

describe("workbench: failure mode in plain words (round 3)", () => {
  it("shows the component and mechanism keys as words", async () => {
    renderWorkbench();
    const mech = await screen.findByTestId("wb-failure-mode-mechanism");
    expect(mech.textContent).toBe("Firmware communication fault");
    expect(screen.getByTestId("wb-failure-mode-component").textContent).toBe("Telematics unit");
    expect(screen.getByTestId("wb-failure-mode-container").textContent).not.toMatch(/_/);
  });

  it("shows an abbreviation in capitals and a missing component as a dash", async () => {
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: { ...BODY, result: { ...BODY.result, failureMode: { ...BODY.result.failureMode, component: null, mechanism: "igbt_thermal_fatigue" } } } as never,
    });
    renderWorkbench();
    const mech = await screen.findByTestId("wb-failure-mode-mechanism");
    expect(mech.textContent).toBe("IGBT thermal fatigue");
    expect(screen.getByTestId("wb-failure-mode-component").textContent).toBe("—");
  });
});

describe("workbench: remedy types and the decision flash in plain words (round 3, S6)", () => {
  const WITH_OPTIONS = {
    ...BODY,
    result: {
      ...BODY.result,
      options: [
        { ...COMPLETED.result.options[0], remedyOptionId: "opt-1", remedyType: "software_update", recommended: true },
        { ...COMPLETED.result.options[0], remedyOptionId: "opt-2", remedyType: "hardware_recall", recommended: false },
      ],
      recommendedOptionId: "opt-1",
    },
  };

  beforeEach(() => {
    mockGetSession.mockReturnValue({ alias: "eng@test.com", groups: ["product-engineer"] as const });
    mockGetInvestigation.mockResolvedValue({ kind: "ok", body: WITH_OPTIONS as never });
  });

  it("labels each option's remedy in the options table", async () => {
    renderWorkbench();
    const table = await screen.findByTestId("wb-options-table");
    await waitFor(() => {
      expect(table.querySelectorAll("tbody tr").length).toBe(2);
    });
    expect(table.textContent).toContain("Software update");
    expect(table.textContent).toContain("Hardware recall");
    expect(table.textContent).not.toMatch(/software_update|hardware_recall/);
  });

  it("labels the decide panel's option picker", async () => {
    renderWorkbench();
    const select = await screen.findByTestId("wb-decide-option-select");
    expect(select.textContent).toContain("Software update ★ recommended");
    await userEvent.click(select.querySelector("button") ?? select);
    await waitFor(() => {
      expect(document.body.textContent).toContain("Hardware recall");
    });
    expect(document.body.textContent).not.toMatch(/software_update|hardware_recall/);
  });

  it("names the recorded decision in words", async () => {
    mockDecideInvestigation.mockResolvedValue({
      kind: "ok",
      body: { actionId: "act-002", actionKind: "record_engineering_decision", status: "overridden", decision: "overridden", failureReason: null } as never,
    });
    renderWorkbench();
    await userEvent.click(await screen.findByTestId("wb-accept-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("wb-decide-flash").textContent).toContain("Decision recorded: Recommendation overridden.");
    });
  });
});
