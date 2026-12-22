// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * CriticalEventDetailView.test.tsx
 *
 * Spec: `.kiro/specs/2026-12-08-critical-events-engine/spec.md` D11, S3,
 *       Tier classification § 4
 *
 * ## What this file covers
 *
 * ### Detail view
 *  1. Rule text renders with signal IDs resolved to catalog names.
 *  2. Inputs panel renders each signal with its unit.
 *  3. Clear rule is shown.
 *  4. Instruction sentence is shown verbatim (exact string from p0FirstSentences.json,
 *     never retyped — copied from AVX dtc_response_catalog.py at commit 325ab3a0).
 *  5. Coverage panel renders per-car rows: formInUse, form state.
 *  6. A car using `per_wheel` shows that form as the selected form.
 *  7. A car using `car_wide` shows the observed reason for `per_wheel` NOT_RECEIVED
 *     ("per-wheel tire temperatures not received").
 *  8. Read-only: no button with text Save, Edit, Delete, or Create is rendered.
 *
 * Tests import `../CriticalEventDetailView`, `../../../api/dataModelClient`
 * (for `fetchCriticalEventRules` and `fetchCriticalEventsCoverage`), and
 * Both are written by T4.6/T4.5; until then every test fails on import
 * resolution (red).
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as dataModelClient from "../../../../api/dataModelClient";
import CriticalEventDetailView from "../CriticalEventDetailView";

import RULES_FIXTURE from "./fixtures/critical-event-rules.json";
import COVERAGE_FIXTURE_JSON from "./fixtures/critical-events-coverage.json";

// JSON import types each item's forms as a union (a NOT_APPLICABLE item has only `default`), which
// TypeScript can't assign to Record<string, …>; the fixture is the route's real shape, so cast it.
const COVERAGE_FIXTURE = COVERAGE_FIXTURE_JSON as unknown as dataModelClient.CriticalEventsCoverageResponse;
// ── Sentence literals (spec S3, Tier classification §4) ───────────────────────
// Copied from AVX main df6928eb, agents/supervisor/dtc_response_catalog.py, RESPONSE_TEMPLATES
// first_sentence (unchanged since 325ab3a0). Literals on purpose: the expectation must not be read from
// src/data/p0FirstSentences.json, the copy under test (T4.6 writes it).
const PULLOVER_SAFE_LOCATION_SENTENCE =
  "This is critical — pull over at the next safe location, turn on your hazards, and shut off the vehicle.";
const PULLOVER_STOP_ENGINE_SENTENCE =
  "This is critical — pull over safely right now, turn on your hazard lights, and shut off the engine.";

// ── Setup / teardown ──────────────────────────────────────────────────────────

beforeEach(() => {
  window.runtimeConfig = {
    cognitoUserPoolId: "us-west-2_test",
    cognitoClientId: "testclientid00000001",
    cognitoDomain: "portal.example.invalid",
    connectedServicesApiEndpoint: "https://api.example.invalid",
    subscriptionsApiEndpoint: "https://subscriptions.example.invalid",
    simulationApiEndpoint: "https://simulation.example.invalid",
    simulationProductRuleName: "cms_staging_cs_product_rule",
    dataProcessingApiEndpoint: "https://data-processing.example.invalid",
    callbackOrigin: "https://connected-services.example.invalid",
  };
  sessionStorage.setItem("idToken", "test-id-token");
});

afterEach(() => {
  delete window.runtimeConfig;
  sessionStorage.clear();
  vi.restoreAllMocks();
  cleanup();
});

// ── Render helper ─────────────────────────────────────────────────────────────

function renderDetail(eventId = "critical_event.tire_fast_leak") {
  return render(
    <MemoryRouter initialEntries={[`/data-model/critical-events/${eventId}`]}>
      <Routes>
        <Route
          path="/data-model/critical-events/:eventId"
          element={<CriticalEventDetailView />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

function mockApis() {
  vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
  vi.spyOn(dataModelClient, "fetchCriticalEventsCoverage").mockResolvedValue(COVERAGE_FIXTURE);
}

// ── 1. Rule text with resolved signal names ───────────────────────────────────

describe("rule text", () => {
  it("resolves signal IDs to catalog names in the condition text", async () => {
    mockApis();
    renderDetail("critical_event.tire_fast_leak");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    // Signal 196 (FL pressure) must appear under its catalog name (inputs[].signal_name), not as signal(196).
    const rulePanel = screen.getByTestId("critical-event-rule-text");
    expect(rulePanel.textContent).toContain("TirePressureFrontLeft");
    expect(rulePanel.textContent).not.toContain("signal(196)");
  });

  // ── 2. Inputs with units ──────────────────────────────────────────────────────

  it("shows each input signal with its unit", async () => {
    mockApis();
    renderDetail("critical_event.tire_fast_leak");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    const inputsPanel = screen.getByTestId("critical-event-inputs");
    expect(inputsPanel.textContent).toContain("PSI");
  });

  // ── 3. Clear rule ─────────────────────────────────────────────────────────────

  it("shows clear rule with hold time and resolved pressure signal names for fast_leak", async () => {
    mockApis();
    renderDetail("critical_event.tire_fast_leak");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    const clearRule = screen.getByTestId("critical-event-clear-rule");
    // hold_ms = 120000 → 120 s
    expect(clearRule.textContent).toContain("120 s");
    // The four pressure signals resolved by name (from fixture inputs[].signal_name)
    expect(clearRule.textContent).toContain("TirePressureFrontLeft");
    expect(clearRule.textContent).toContain("TirePressureFrontRight");
    expect(clearRule.textContent).toContain("TirePressureRearLeft");
    expect(clearRule.textContent).toContain("TirePressureRearRight");
  });

  // ── 3b. Tire overheat rule text shows both forms ──────────────────────────────

  it("tire_overheat rule text shows both form names", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    vi.spyOn(dataModelClient, "fetchCriticalEventsCoverage").mockResolvedValue({ coverage: [], count: 0 });
    renderDetail("critical_event.tire_overheat");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    const rulePanel = screen.getByTestId("critical-event-rule-text");
    expect(rulePanel.textContent).toContain("per_wheel");
    expect(rulePanel.textContent).toContain("car_wide");
  });
});

// ── 4. Instruction sentence (spec S3, Tier classification §4) ────────────────

describe("instruction sentence", () => {
  it("shows the pullover_safe_location sentence verbatim for EVT_TIRE_FAST_LEAK", async () => {
    mockApis();
    renderDetail("critical_event.tire_fast_leak");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    // Sentence must appear exactly as held in p0FirstSentences.json (copied from
    // AVX dtc_response_catalog.py at commit 325ab3a0; spec S3 and Tier §4).
    expect(screen.getByTestId("critical-event-instruction").textContent).toContain(
      PULLOVER_SAFE_LOCATION_SENTENCE,
    );
  });

  it("shows the pullover_stop_engine sentence verbatim for EVT_ENGINE_OVERHEAT_FAST", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    vi.spyOn(dataModelClient, "fetchCriticalEventsCoverage").mockResolvedValue({
      coverage: [],
      count: 0,
    });
    renderDetail("critical_event.engine_overheat_fast");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    expect(screen.getByTestId("critical-event-instruction").textContent).toContain(
      PULLOVER_STOP_ENGINE_SENTENCE,
    );
  });

  it("sentence is never the raw template_name string", async () => {
    mockApis();
    renderDetail("critical_event.tire_fast_leak");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    const instruction = screen.getByTestId("critical-event-instruction").textContent ?? "";
    expect(instruction).not.toBe("pullover_safe_location");
    expect(instruction).not.toBe("pullover_stop_engine");
  });
});

// ── 5–7. Coverage panel ───────────────────────────────────────────────────────

describe("coverage panel", () => {
  it("renders a row per coverage item", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    vi.spyOn(dataModelClient, "fetchCriticalEventsCoverage").mockResolvedValue(COVERAGE_FIXTURE);
    renderDetail("critical_event.tire_overheat");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    const coveragePanel = screen.getByTestId("critical-event-coverage");
    expect(coveragePanel.textContent).toContain("VEH-TEST-000001");
    expect(coveragePanel.textContent).toContain("VEH-TEST-000002");
  });

  it("per_wheel car (VEH-TEST-000001) shows per_wheel as formInUse", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    vi.spyOn(dataModelClient, "fetchCriticalEventsCoverage").mockResolvedValue(COVERAGE_FIXTURE);
    renderDetail("critical_event.tire_overheat");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    // Scope to the row for VEH-TEST-000001 so "per_wheel" in a sibling car_wide row doesn't match
    const row1 = screen.getByTestId("critical-event-coverage-row-VEH-TEST-000001");
    expect(row1.textContent).toContain("per_wheel");
  });

  it("car_wide car (VEH-TEST-000002) shows car_wide in use and NOT_RECEIVED reason", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    vi.spyOn(dataModelClient, "fetchCriticalEventsCoverage").mockResolvedValue(COVERAGE_FIXTURE);
    renderDetail("critical_event.tire_overheat");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    const row2 = screen.getByTestId("critical-event-coverage-row-VEH-TEST-000002");
    expect(row2.textContent).toContain("car_wide");
    expect(row2.textContent).toContain("per-wheel tire temperatures not received");
  });

  it("car with TOO_SLOW per_wheel (VEH-TEST-000003) shows car_wide in use, reason, and TOO_SLOW state", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    vi.spyOn(dataModelClient, "fetchCriticalEventsCoverage").mockResolvedValue(COVERAGE_FIXTURE);
    renderDetail("critical_event.tire_overheat");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    const row3 = screen.getByTestId("critical-event-coverage-row-VEH-TEST-000003");
    expect(row3.textContent).toContain("car_wide");
    expect(row3.textContent).toContain("sent too slowly (FL 45 s)");
    expect(row3.textContent).toContain("TOO_SLOW");
  });

  // ── 8. Read-only ──────────────────────────────────────────────────────────────

  it("EV car (VEH-TEST-000004) shows NOT_APPLICABLE as its own state with reason (stage 2 D5)", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    vi.spyOn(dataModelClient, "fetchCriticalEventsCoverage").mockResolvedValue(COVERAGE_FIXTURE);
    renderDetail("critical_event.engine_overheat_fast");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    const row4 = screen.getByTestId("critical-event-coverage-row-VEH-TEST-000004");
    const cell = screen.getByTestId("critical-event-coverage-not-applicable-VEH-TEST-000004-default");
    expect(cell.textContent).toBe("Not applicable — powertrain EV");
    // Neither missing nor covered.
    expect(row4.textContent).not.toContain("SIGNAL_MISSING");
    expect(row4.textContent).not.toContain("NOT_RECEIVED");
    expect(row4.textContent).not.toContain("RUNNABLE");
    expect(row4.textContent?.toLowerCase()).not.toContain("missing");
  });

  // ── 8. Read-only ──────────────────────────────────────────────────────────────

  it("renders no Save, Edit, Delete, or Create button (read-only, D11)", async () => {
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    vi.spyOn(dataModelClient, "fetchCriticalEventsCoverage").mockResolvedValue({
      coverage: [],
      count: 0,
    });
    renderDetail("critical_event.tire_fast_leak");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    const buttons = screen.queryAllByRole("button");
    const forbidden = ["save", "edit", "delete", "create"];
    for (const btn of buttons) {
      const label = (btn.textContent ?? "").toLowerCase();
      for (const word of forbidden) {
        expect(label).not.toContain(word);
      }
    }
  });
});

// ── FC1 (coverage shape) and FW2 (unresolved signal) ─────────────────────────

describe("FC1: coverage row from CMS-shaped item", () => {
  it("renders coverage row for a CMS-shaped item (episodeKey + eventId)", async () => {
    // The API returns items with both the stored episodeKey and the derived eventId.
    // The portal must filter on eventId. Mutant: filtering on a missing field (e.g. event_id)
    // would make the row vanish.
    const cmsCoverageItem = {
      vehicleId: "VEH-FC1-001",
      episodeKey: "COV#critical_event.tire_overheat",
      eventId: "critical_event.tire_overheat",
      ruleVersion: 1,
      formInUse: "per_wheel",
      writtenAtMs: 1700000000000,
      forms: {
        per_wheel: {
          state: "RUNNABLE",
          reason: null,
          lastSeenAtCarMs: { "196": 1700000000000 },
          medianIntervalMs: { "196": 15000 },
        },
      },
    };
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
    vi.spyOn(dataModelClient, "fetchCriticalEventsCoverage").mockResolvedValue({
      coverage: [cmsCoverageItem],
      count: 1,
    });
    renderDetail("critical_event.tire_overheat");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    const coveragePanel = screen.getByTestId("critical-event-coverage");
    expect(coveragePanel.textContent).toContain("VEH-FC1-001");
  });
});

// ── Stage 2 D7 (T7.2): car column ────────────────────────────────────────────

function carItem(vehicleId: string, car: dataModelClient.CriticalEventCarCoverage | null | undefined) {
  return {
    vehicleId,
    episodeKey: "COV#critical_event.tire_overheat",
    eventId: "critical_event.tire_overheat",
    ruleVersion: 1,
    formInUse: "per_wheel",
    writtenAtMs: 1700000000000,
    forms: { per_wheel: { state: "RUNNABLE", reason: null } },
    ...(car === undefined ? {} : { car }),
  };
}

async function renderCar(resp: dataModelClient.CriticalEventsCoverageResponse) {
  vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(RULES_FIXTURE);
  vi.spyOn(dataModelClient, "fetchCriticalEventsCoverage").mockResolvedValue(resp);
  renderDetail("critical_event.tire_overheat");
  await waitFor(() => screen.getByTestId("critical-event-detail-ready"));
}

describe("car column (stage 2 D7)", () => {
  it("shows both columns, cloud and car, on each row", async () => {
    await renderCar({ coverage: [carItem("V-A", { state: "ACTIVE", reason: null })], count: 1 });
    const row = screen.getByTestId("critical-event-coverage-row-V-A");
    expect(row.textContent).toContain("Cloud");
    expect(row.textContent).toContain("RUNNABLE");
    expect(row.textContent).toContain("Car");
    expect(screen.getByTestId("critical-event-coverage-car-V-A").textContent).toBe("Runs on the car ACTIVE");
  });

  it.each([
    ["COULD_RUN", "no campaign on this car yet", "Could run on the car COULD_RUN — no campaign on this car yet"],
    ["NOT_DECODED", "MERIDIAN-ZEPHYR does not decode WheelVibration (1401)",
      "Not decoded NOT_DECODED — MERIDIAN-ZEPHYR does not decode WheelVibration (1401)"],
    ["NOT_CAR_EXPRESSIBLE", "rule_type hold runs only in the cloud",
      "Cloud only NOT_CAR_EXPRESSIBLE — rule_type hold runs only in the cloud"],
    ["AGENT_TOO_OLD", "window-only car condition needs FWE patch 6",
      "Agent too old AGENT_TOO_OLD — window-only car condition needs FWE patch 6"],
    ["NOT_APPLICABLE", "powertrain EV not in [ICE]", "Not applicable NOT_APPLICABLE — powertrain EV not in [ICE]"],
  ])("shows %s with its reason", async (state, reason, text) => {
    await renderCar({ coverage: [carItem("V-B", { state, reason })], count: 1 });
    expect(screen.getByTestId("critical-event-coverage-car-V-B").textContent).toBe(text);
  });

  it("an event with no car form (car null) says so; an older server (no car key) is Unknown", async () => {
    await renderCar({ coverage: [carItem("V-N", null), carItem("V-O", undefined)], count: 2 });
    expect(screen.getByTestId("critical-event-coverage-car-V-N").textContent).toBe("No car form");
    expect(screen.getByTestId("critical-event-coverage-car-V-O").textContent).toBe("Unknown — not read");
  });

  it("an unread vehicle row shows Unknown with the reason", async () => {
    await renderCar({
      coverage: [carItem("V-U", { state: null, reason: "vehicle model not read" })], count: 1, carTruncated: true,
    });
    expect(screen.getByTestId("critical-event-coverage-car-V-U").textContent).toBe("Unknown — vehicle model not read");
    expect(screen.getByTestId("critical-event-coverage-car-truncated")).toBeTruthy();
  });

  it("carUnavailable shows a warning; no banner otherwise", async () => {
    await renderCar({ coverage: [carItem("V-X", null)], count: 1, carUnavailable: true });
    expect(screen.getByTestId("critical-event-coverage-car-unavailable").textContent).toContain(
      "Couldn't read where this event runs on the car",
    );
    // The cell must not claim the event has no car side when the read failed.
    expect(screen.getByTestId("critical-event-coverage-car-V-X").textContent).toBe("Unknown — not read");
    cleanup();
    vi.restoreAllMocks();
    await renderCar({ coverage: [carItem("V-Y", { state: "ACTIVE", reason: null })], count: 1 });
    expect(screen.queryByTestId("critical-event-coverage-car-unavailable")).toBeNull();
    expect(screen.queryByTestId("critical-event-coverage-car-truncated")).toBeNull();
  });
});

describe("FW2: unresolved signal name keeps signal(<id>) token", () => {
  it("renders signal(<id>) when signal_name is empty string", async () => {
    // FW2: the route returns signal_name: "" for unknown signal ids. The portal
    // must keep the original signal(<id>) token — not substitute empty string.
    // Mutant: reverting the undefined-only check makes this test fail because
    // the token is replaced with "".
    const rulesWithUnknown = {
      ...RULES_FIXTURE,
      rules: [
        {
          ...RULES_FIXTURE.rules[0],
          any_of: [{ label: "FL", condition: "signal(9999) >= 10" }],
          inputs: [
            {
              signal_id: 9999,
              unit: "PSI",
              max_interval_ms: 30000,
              valid_min: 0,
              valid_max: 100,
              signal_name: "",
              vss_path: "",
            },
          ],
          clear: {
            condition: "signal(9999) >= 28",
            hold_ms: 120000,
            max_open_ms: 86400000,
          },
        },
      ],
    };
    vi.spyOn(dataModelClient, "fetchCriticalEventRules").mockResolvedValue(rulesWithUnknown);
    vi.spyOn(dataModelClient, "fetchCriticalEventsCoverage").mockResolvedValue({ coverage: [], count: 0 });
    renderDetail("critical_event.tire_fast_leak");
    await waitFor(() => screen.getByTestId("critical-event-detail-ready"));

    const rulePanel = screen.getByTestId("critical-event-rule-text");
    expect(rulePanel.textContent).toContain("signal(9999)");
  });
});

// ── 9. AVX commit parity (spec S3) ────────────────────────────────────────────
// The AVX_COMMIT constant in CriticalEventDetailView.tsx must stay in sync with
// src/data/p0FirstSentences.avx-commit so the UI label and the check script
// (scripts/check-p0-sentence-copies.sh) cannot drift independently.

import { readFileSync } from "fs";
import { resolve } from "path";
import { AVX_COMMIT } from "../../../../data/p0FirstSentencesAvxCommit";

describe("avx-commit file parity", () => {
  it("src/data/p0FirstSentences.avx-commit equals AVX_COMMIT + newline", () => {
    // AVX_COMMIT is the constant the screen labels the text with (spec S3); imported,
    // not restated, so the label and the check script's file can't drift (prompt 104).
    expect(AVX_COMMIT).toMatch(/^[0-9a-f]{8,40}$/);
    const filePath = resolve(
      __dirname,
      "../../../../data/p0FirstSentences.avx-commit",
    );
    const content = readFileSync(filePath, "utf-8");
    expect(content).toBe(AVX_COMMIT + "\n");
  });
});

describe("heading on the header band (p426)", () => {
  // The first block sits on the portal's dark header band; a bare <Header> there rendered
  // black on dark (p409). The event id must be the first Container's header, as an h2: the
  // page's only h1 is AppShell's PageHeader title, so the view renders no h1 at all.
  it("the event id is an h2 in the first Container's header, and the view has no h1", async () => {
    mockApis();
    renderDetail("critical_event.tire_fast_leak");
    const ready = await waitFor(() => screen.getByTestId("critical-event-detail-ready"));
    expect(document.querySelectorAll("h1").length).toBe(0);
    const rulePanel = screen.getByTestId("critical-event-rule-text");
    const h2 = Array.from(rulePanel.querySelectorAll("h2")).find((h) =>
      (h.textContent ?? "").includes("critical_event.tire_fast_leak"),
    );
    expect(h2, "event id h2 inside the first Container").toBeTruthy();
    expect(ready.firstElementChild!.contains(rulePanel)).toBe(true);
  });
});
