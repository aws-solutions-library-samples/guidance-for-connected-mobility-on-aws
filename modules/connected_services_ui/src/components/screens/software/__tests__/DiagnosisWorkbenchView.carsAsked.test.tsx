// SPDX-License-Identifier: Apache-2.0

/**
 * DiagnosisWorkbenchView — Cars asked section (spec D8, task 4.1).
 *
 * Tests MUSTs 1-5:
 *   MUST 1: vehicleReads null → no Cars asked section, no crash.
 *   MUST 2: Shows askedAt (formatDate) and sentence verbatim.
 *   MUST 3: One row per car with non-null vin; null-vin car not rendered.
 *   MUST 4: Columns: Role, VIN, Answer, Codes, Freeze frame, Versions.
 *   MUST 5: Versions raw — no comparison wording.
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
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

import { getInvestigation } from "../../../../api/populationClient";
import { getSession } from "../../../../auth";
import DiagnosisWorkbenchView from "../DiagnosisWorkbenchView";
import CONTRACT from "../../../../api/__fixtures__/population-contract.json";
import type { VehicleReads } from "../../../../api/populationClient";

const mockGetInvestigation = vi.mocked(getInvestigation);
const mockGetSession = vi.mocked(getSession);

const INV_ID = "3f1c2b9a-7d4e-4c1a-9b2f-5e6d7c8a9b0c";

const SENTENCE =
  "Asked 1 affected car and 1 matched car: 1 of 1 affected cars that answered hold a P1AB code, 0 of 1 matched cars do.";

const READS: VehicleReads = {
  askedAt: "2026-11-01T12:00:00Z",
  sample: "online_only",
  wanted: { affected: 10, controls: 5 },
  candidatesOffline: { affected: 2, controls: 1 },
  cars: [
    {
      vin: "VIN1AFFECTED0001A",
      role: "affected",
      answered: true,
      answerStatus: "answered",
      readAt: "2026-11-01T12:01:00Z",
      codes: [
        {
          code: "P1AB0",
          status: "active",
          ecu: "ECU_A",
          freezeFrame: { engineSpeed: { value: 2500, unit: "rpm", timestamp: null } },
        },
      ],
      identity: {
        ECU_A: { sw: "1.2.3", hw: "A1", expectedSw: "1.2.4", expectedHw: "A1" },
      },
    },
    {
      vin: "VIN2CONTROL00001B",
      role: "control",
      answered: false,
      answerStatus: "timeout",
      readAt: null,
      codes: [],
      identity: {},
    },
    {
      vin: null,
      role: "affected",
      answered: true,
      answerStatus: "answered",
      readAt: null,
      codes: [],
      identity: {},
    },
  ],
  summary: {
    affectedAsked: 1,
    affectedAnswered: 1,
    affectedWithCode: 1,
    controlsAsked: 1,
    controlsAnswered: 0,
    controlsWithCode: 0,
  },
  codesMatched: true,
  sentence: SENTENCE,
  notAskedReason: null,
};

const COMPLETED = CONTRACT.investigation_completed.body;

function makeBody(vehicleReads: VehicleReads | null) {
  return {
    ...COMPLETED,
    result: {
      ...COMPLETED.result,
      vehicleReads,
    },
  };
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-11-10T10:00:00Z") });
  mockGetSession.mockReturnValue({ alias: "eng@test.com", groups: ["connected-services"] as const });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.useRealTimers();
});

function renderWorkbench() {
  return render(
    <MemoryRouter initialEntries={[`/software/workbench/${INV_ID}`]}>
      <Routes>
        <Route
          path="/software/workbench/:investigationId"
          element={<DiagnosisWorkbenchView />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

// ── MUST 1: null guard ────────────────────────────────────────────────────────

describe("MUST 1 — vehicleReads null: no Cars asked section, no crash", () => {
  it("renders without crash when vehicleReads is null", async () => {
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: makeBody(null) as never,
    });
    renderWorkbench();
    await screen.findByTestId("wb-result-headline-container");
    expect(screen.queryByTestId("wb-cars-asked")).toBeNull();
  });
});

// ── MUST 2: asked date + sentence verbatim ────────────────────────────────────

describe("MUST 2 — shows asked date and sentence verbatim", () => {
  it("shows formatted askedAt and the sentence unchanged", async () => {
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: makeBody(READS) as never,
    });
    renderWorkbench();
    await screen.findByTestId("wb-cars-asked");
    const askedAt = screen.getByTestId("wb-cars-asked-at");
    expect(askedAt.textContent).toBe("Nov 1, 2026, 12:00 UTC");
    const sentenceEl = screen.getByTestId("wb-cars-asked-sentence");
    expect(sentenceEl.textContent).toBe(SENTENCE);
  });
});

// ── MUST 3: one row per non-null VIN ─────────────────────────────────────────

describe("MUST 3 — one row per non-null VIN; null-VIN car not rendered", () => {
  it("renders exactly 2 rows for 3 cars where 1 has null vin", async () => {
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: makeBody(READS) as never,
    });
    renderWorkbench();
    const table = await screen.findByTestId("wb-cars-asked-table");
    await waitFor(() => {
      expect(table.querySelectorAll("tbody tr").length).toBe(2);
    });
  });
});

// ── MUST 4: columns ───────────────────────────────────────────────────────────

describe("MUST 4 — column content", () => {
  it("shows Role as Affected for affected cars and Matched for control cars", async () => {
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: makeBody(READS) as never,
    });
    renderWorkbench();
    const table = await screen.findByTestId("wb-cars-asked-table");
    const text = table.textContent ?? "";
    expect(text).toContain("Affected");
    expect(text).toContain("Matched");
  });

  it("shows Answered for answered cars and No answer for unanswered — never blank", async () => {
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: makeBody(READS) as never,
    });
    renderWorkbench();
    const table = await screen.findByTestId("wb-cars-asked-table");
    const text = table.textContent ?? "";
    expect(text).toContain("Answered");
    expect(text).toContain("No answer");
  });

  it("shows codes as code-space-status in parens: P1AB0 (active)", async () => {
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: makeBody(READS) as never,
    });
    renderWorkbench();
    const table = await screen.findByTestId("wb-cars-asked-table");
    const text = table.textContent ?? "";
    expect(text).toContain("P1AB0 (active)");
  });

  it("shows None for an answered car with no codes", async () => {
    const readsWithNoCodeCar: VehicleReads = {
      ...READS,
      cars: [
        READS.cars[0]!,
        {
          vin: "VIN3ANSWERED00003",
          role: "affected",
          answered: true,
          answerStatus: "answered",
          readAt: null,
          codes: [],
          identity: {},
        },
      ],
    };
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: makeBody(readsWithNoCodeCar) as never,
    });
    renderWorkbench();
    const table = await screen.findByTestId("wb-cars-asked-table");
    const text = table.textContent ?? "";
    expect(text).toContain("None");
  });

  it("shows freeze frame as signal: value unit", async () => {
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: makeBody(READS) as never,
    });
    renderWorkbench();
    const table = await screen.findByTestId("wb-cars-asked-table");
    const text = table.textContent ?? "";
    expect(text).toContain("engineSpeed");
    expect(text).toContain("2500");
    expect(text).toContain("rpm");
  });

  it("shows raw version data for ECU identity", async () => {
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: makeBody(READS) as never,
    });
    renderWorkbench();
    const table = await screen.findByTestId("wb-cars-asked-table");
    const text = table.textContent ?? "";
    expect(text).toContain("1.2.3");
    expect(text).toContain("1.2.4");
    expect(text).toContain(
      "ECU_A: software 1.2.3, hardware A1 (expected software 1.2.4, hardware A1)",
    );
  });
});

// ── MUST 5: versions raw, no comparison wording ───────────────────────────────

describe("MUST 5 — versions raw: no comparison wording", () => {
  it("versions column contains no comparison wording", async () => {
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: makeBody(READS) as never,
    });
    renderWorkbench();
    const table = await screen.findByTestId("wb-cars-asked-table");
    const text = table.textContent ?? "";
    expect(text).not.toMatch(/\bmatches\b/i);
    expect(text).not.toMatch(/\bdiffers\b/i);
    expect(text).not.toMatch(/mismatch/i);
    expect(text).not.toMatch(/same as/i);
  });
});


// ── Review 412 c1: not-asked path, role words, freeze frames by code ──────────

const NOT_ASKED_SENTENCE = "No car was asked: none of the sampled cars was online.";

describe("review 412 c1 — Cars asked edge cases", () => {
  it("not-asked: shows the sentence and no empty table", async () => {
    // Mutant: always render the table → an empty "Cars (0)" table appears → FAILS.
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: makeBody({
        ...READS, cars: [], summary: null, sentence: NOT_ASKED_SENTENCE, notAskedReason: "none_online",
      }) as never,
    });
    renderWorkbench();
    const sentenceEl = await screen.findByTestId("wb-cars-asked-sentence");
    expect(sentenceEl.textContent).toBe(NOT_ASKED_SENTENCE);
    expect(screen.queryByTestId("wb-cars-asked-table")).toBeNull();
  });

  it("a role other than affected or control shows a dash, not Matched", async () => {
    // Mutant: every non-affected role reads "Matched" → FAILS.
    mockGetInvestigation.mockResolvedValue({
      kind: "ok",
      body: makeBody({
        ...READS,
        cars: [{ ...READS.cars[1], vin: "VIN3UNKNOWNROLE1C", role: null }],
      }) as never,
    });
    renderWorkbench();
    const table = await screen.findByTestId("wb-cars-asked-table");
    const text = table.textContent ?? "";
    expect(text).not.toContain("Matched");
    expect(text).toContain("VIN3UNKNOWNROLE1C");
  });

  it("freeze-frame values are prefixed with their code", async () => {
    // Mutant: drop the code prefix → FAILS.
    mockGetInvestigation.mockResolvedValue({ kind: "ok", body: makeBody(READS) as never });
    renderWorkbench();
    const table = await screen.findByTestId("wb-cars-asked-table");
    expect(table.textContent ?? "").toContain("P1AB0: engineSpeed: 2500 rpm");
  });
});
