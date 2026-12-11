// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * DiagnosisWorkbenchView tests — live screen (stage D task 8.3d).
 *
 * Renders from contract JSON bodies (client module mocked).
 * One test per state: loading, unavailable, error, ok (queued / failed / completed).
 * Write controls absent for a reader, present for a product engineer.
 * Exact request each control sends.
 * Fit rules: wrapLines, ≤ 7 columns on every table.
 */

import { cleanup, render, screen, waitFor, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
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

import {
  decideInvestigation,
  declineInvestigation,
  getInvestigation,
} from "../../../../api/populationClient";
import { getSession } from "../../../../auth";
import DiagnosisWorkbenchView from "../DiagnosisWorkbenchView";
import CONTRACT from "../../../../api/__fixtures__/population-contract.json";
import { getTableFit } from "../../tableTestHelpers";

const mockGetInvestigation = vi.mocked(getInvestigation);
const mockDecideInvestigation = vi.mocked(decideInvestigation);
const mockDeclineInvestigation = vi.mocked(declineInvestigation);
const mockGetSession = vi.mocked(getSession);

const READER = { alias: "reader@test.com", groups: ["connected-services"] as const };
const ENGINEER = { alias: "eng@test.com", groups: ["product-engineer"] as const };

const INV_ID = "3f1c2b9a-7d4e-4c1a-9b2f-5e6d7c8a9b0c";

// Pin the clock so fixture expiresAt (2026-10-12) stays in the future and
// the decide panel renders for engineer tests.  The "expired" test overrides
// the body explicitly with a 2020 date, so it still exercises the expired path.
beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-10-05T10:00:00Z") });
});

afterEach(() => { cleanup(); vi.clearAllMocks(); vi.useRealTimers(); });

function renderWorkbench(path = "/software/workbench") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/software/workbench" element={<DiagnosisWorkbenchView />} />
        <Route path="/software/workbench/:investigationId" element={<DiagnosisWorkbenchView />} />
      </Routes>
    </MemoryRouter>,
  );
}

// ── Settle marker ─────────────────────────────────────────────────────────────

describe("settle marker", () => {
  it("present on landing (no id)", () => {
    mockGetSession.mockReturnValue(READER);
    renderWorkbench();
    expect(screen.getByTestId("wb-settle-marker").textContent).toContain(
      "cs-settle-diagnosis-workbench-stepper",
    );
  });

  it("present while loading", () => {
    mockGetSession.mockReturnValue(READER);
    mockGetInvestigation.mockReturnValue(new Promise(() => undefined));
    renderWorkbench(`/software/workbench/${INV_ID}`);
    expect(screen.getByTestId("wb-settle-marker")).toBeTruthy();
  });
});

// ── Landing state ─────────────────────────────────────────────────────────────

describe("landing state (no investigationId)", () => {
  it("renders landing container with link to fault patterns", () => {
    mockGetSession.mockReturnValue(READER);
    renderWorkbench();
    expect(screen.getByTestId("wb-landing")).toBeTruthy();
    expect(screen.getByTestId("wb-landing-link")).toBeTruthy();
    expect(document.body.textContent).toContain("Investigate");
  });
});

// ── Loading state ─────────────────────────────────────────────────────────────

describe("loading state", () => {
  it("renders loading indicator while fetch is in flight", () => {
    mockGetSession.mockReturnValue(READER);
    mockGetInvestigation.mockReturnValue(new Promise(() => undefined));
    renderWorkbench(`/software/workbench/${INV_ID}`);
    expect(screen.getByTestId("wb-loading")).toBeTruthy();
  });
});

// ── Unavailable state ─────────────────────────────────────────────────────────

describe("unavailable state", () => {
  it("renders unavailable alert", async () => {
    mockGetSession.mockReturnValue(READER);
    mockGetInvestigation.mockResolvedValue({ kind: "not_configured" });
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-unavailable");
  });
});

// ── Error state ───────────────────────────────────────────────────────────────

describe("error state", () => {
  it("renders server message verbatim", async () => {
    mockGetSession.mockReturnValue(READER);
    mockGetInvestigation.mockResolvedValue({
      kind: "error", status: 404, message: "Investigation not found in test",
    });
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const el = await screen.findByTestId("wb-error");
    expect(el.textContent).toContain("Investigation not found in test");
  });
});

// ── Queued state ──────────────────────────────────────────────────────────────

describe("queued/running state", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(READER);
    mockGetInvestigation.mockResolvedValue({
      kind: "ok", body: CONTRACT.investigation_queued.body as never,
    });
  });

  it("renders in-flight banner with requestedAt", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-in-flight");
    expect(screen.getByTestId("wb-in-flight").textContent).toMatch(/Investigating since/);
  });

  it("calls getInvestigation with the investigationId from the route", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-in-flight");
    expect(mockGetInvestigation).toHaveBeenCalledWith(INV_ID);
  });
});

// ── Failed state ──────────────────────────────────────────────────────────────

describe("failed state", () => {
  it("renders failureReason verbatim", async () => {
    mockGetSession.mockReturnValue(READER);
    mockGetInvestigation.mockResolvedValue({
      kind: "ok", body: CONTRACT.investigation_failed_stale.body as never,
    });
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const el = await screen.findByTestId("wb-failure-reason");
    expect(el.textContent).toContain("The investigation could not finish.");
  });
});

// ── Completed state — data rendered ──────────────────────────────────────────

describe("completed state — data", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(READER);
    mockGetInvestigation.mockResolvedValue({
      kind: "ok", body: CONTRACT.investigation_completed.body as never,
    });
  });

  it("renders headline", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const el = await screen.findByTestId("wb-result-headline");
    expect(el.textContent).toContain("P0AA");
  });

  it("renders diagnosis source", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-result-headline");
    expect(screen.getByTestId("wb-result-diagnosis-source").textContent).toBe("Agent");
  });

  it("renders root cause reasoning", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const el = await screen.findByTestId("wb-root-cause-reasoning");
    expect(el.textContent).toContain("coolant pump");
  });

  it("renders options table", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-options-table");
  });

  it("renders affected VINs table", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-affected-vin-table");
  });

  it("renders control sample table", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-controls-vin-table");
  });
});

// ── resultLookup unavailable ──────────────────────────────────────────────────

describe("resultLookup unavailable", () => {
  it("renders 'The result couldn't be loaded.'", async () => {
    mockGetSession.mockReturnValue(READER);
    const body = { ...CONTRACT.investigation_completed.body, resultLookup: "unavailable" as const };
    mockGetInvestigation.mockResolvedValue({ kind: "ok", body: body as never });
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const el = await screen.findByTestId("wb-result-unavailable");
    expect(el.textContent).toContain("couldn't be loaded");
  });
});

// ── Write controls — reader has NO decide panel ────────────────────────────────

describe("write controls absent for a reader", () => {
  it("decide panel not rendered for reader", async () => {
    mockGetSession.mockReturnValue(READER);
    mockGetInvestigation.mockResolvedValue({
      kind: "ok", body: CONTRACT.investigation_completed.body as never,
    });
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-result-headline");
    expect(screen.queryByTestId("wb-decide-panel")).toBeNull();
  });
});

// ── Write controls — engineer HAS decide panel ────────────────────────────────

describe("write controls present for a product engineer", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(ENGINEER);
    mockGetInvestigation.mockResolvedValue({
      kind: "ok", body: CONTRACT.investigation_completed.body as never,
    });
  });

  it("renders decide panel for a product engineer", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-decide-panel");
  });

  it("Accept button calls decideInvestigation with investigationId", async () => {
    mockDecideInvestigation.mockResolvedValue({
      kind: "ok", body: CONTRACT.decision_ok.body as never,
    });
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const btn = await screen.findByTestId("wb-accept-btn");
    await userEvent.click(btn);
    expect(mockDecideInvestigation).toHaveBeenCalledWith(
      INV_ID,
      expect.objectContaining({ optionId: expect.any(String) }),
    );
  });

  it("Decline button calls declineInvestigation with investigationId", async () => {
    mockDeclineInvestigation.mockResolvedValue({
      kind: "ok", body: CONTRACT.decline_ok.body as never,
    });
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const btn = await screen.findByTestId("wb-decline-btn");
    await userEvent.click(btn);
    expect(mockDeclineInvestigation).toHaveBeenCalledWith(INV_ID, expect.any(Object));
  });

  it("shows success flash on successful accept", async () => {
    mockDecideInvestigation.mockResolvedValue({
      kind: "ok", body: CONTRACT.decision_ok.body as never,
    });
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const btn = await screen.findByTestId("wb-accept-btn");
    await userEvent.click(btn);
    await waitFor(() => {
      expect(screen.getByTestId("wb-decide-flash").textContent).toMatch(/approved/i);
    });
  });

  it("409 shows 'already decided' message verbatim", async () => {
    mockDecideInvestigation.mockResolvedValue({
      kind: "error", status: 409, message: "already_decided",
    });
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const btn = await screen.findByTestId("wb-accept-btn");
    await userEvent.click(btn);
    await waitFor(() => {
      expect(screen.getByTestId("wb-decide-flash").textContent).toContain(
        "This investigation has already been decided.",
      );
    });
  });
});

// ── Expired result — no decide controls ──────────────────────────────────────

describe("expired result — no decide controls", () => {
  it("does not render decide panel when expiresAt is in the past", async () => {
    mockGetSession.mockReturnValue(ENGINEER);
    const expiredBody = {
      ...CONTRACT.investigation_completed.body,
      result: {
        ...CONTRACT.investigation_completed.body.result,
        expiresAt: "2020-01-01T00:00:00+00:00",
      },
    };
    mockGetInvestigation.mockResolvedValue({ kind: "ok", body: expiredBody as never });
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-result-expired-banner");
    expect(screen.queryByTestId("wb-decide-panel")).toBeNull();
  });
});

// ── Fit rules ─────────────────────────────────────────────────────────────────

describe("fit rules", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(READER);
    mockGetInvestigation.mockResolvedValue({
      kind: "ok", body: CONTRACT.investigation_completed.body as never,
    });
  });

  it("candidates table has wrapLines and ≤ 7 columns", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const { columnCount, wrapLines } = await getTableFit("wb-candidates-table");
    expect(wrapLines).toBe(true);
    expect(columnCount).toBeLessThanOrEqual(7);
  });

  it("options table has wrapLines and ≤ 7 columns", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const { columnCount, wrapLines } = await getTableFit("wb-options-table");
    expect(wrapLines).toBe(true);
    expect(columnCount).toBeLessThanOrEqual(7);
  });

  it("VIN tables have wrapLines and ≤ 7 columns", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const { columnCount, wrapLines } = await getTableFit("wb-affected-vin-table");
    expect(wrapLines).toBe(true);
    expect(columnCount).toBeLessThanOrEqual(7);
  });
});


// ── C-W7 + M-c4: three options, the recommended one in the middle (neither first nor last); exact optionId ──

const TWO_OPTION_BODY = {
  ...CONTRACT.investigation_completed.body,
  result: {
    ...CONTRACT.investigation_completed.body.result,
    options: [
      {
        remedyOptionId: "opt-0",
        remedyType: "monitor",
        partsCostPerVehicleUsd: null,
        laborHoursPerVehicle: null,
        totalVehicles: 42,
        totalRemedyCostUsd: null,
        leadTimeWeeks: null,
        overTheAir: false,
        recommended: false,
        tradeoffs: "Watch the rate for another quarter.",
      },
      {
        remedyOptionId: "opt-1",
        remedyType: "hardware_recall",
        partsCostPerVehicleUsd: 480,
        laborHoursPerVehicle: 2.5,
        totalVehicles: 42,
        totalRemedyCostUsd: 20160,
        leadTimeWeeks: 8,
        overTheAir: false,
        recommended: true,
        tradeoffs: "Replaces the pump entirely.",
      },
      {
        remedyOptionId: "opt-2",
        remedyType: "software_update",
        partsCostPerVehicleUsd: 0,
        laborHoursPerVehicle: 0.5,
        totalVehicles: 42,
        totalRemedyCostUsd: 0,
        leadTimeWeeks: 2,
        overTheAir: true,
        recommended: false,
        tradeoffs: "OTA only — may recur.",
      },
    ],
    recommendedOptionId: "opt-1",
  },
};

describe("C-W7 + M-c4: the recommended option is neither first nor last", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(ENGINEER);
    mockGetInvestigation.mockResolvedValue({ kind: "ok", body: TWO_OPTION_BODY as never });
  });

  it("Accept sends exactly the recommendedOptionId (opt-1, not first opt-0 or last opt-2)", async () => {
    mockDecideInvestigation.mockResolvedValue({
      kind: "ok", body: CONTRACT.decision_ok.body as never,
    });
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const btn = await screen.findByTestId("wb-accept-btn");
    await userEvent.click(btn);
    expect(mockDecideInvestigation).toHaveBeenCalledWith(
      INV_ID,
      expect.objectContaining({ optionId: "opt-1" }),
    );
  });

  it("trade-offs text is rendered in the options table", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-options-table");
    expect(screen.getByText("Replaces the pump entirely.")).toBeTruthy();
  });

  it("lead time (8 wks) is rendered as 'Shop · 8 wks' in the options table (W3)", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-options-table");
    expect(screen.getByText("Shop · 8 wks")).toBeTruthy();
  });

  it("pValue column is rendered in the candidates table (not 'Trend' or 'Rate' or 'Affected')", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-candidates-table");
    // MC4: p-value header must be present — removing the pValue column must fail this assertion
    expect(screen.getByRole("columnheader", { name: "p-value" })).toBeTruthy();
    expect(screen.queryByRole("columnheader", { name: /affected/i })).toBeNull();
    expect(screen.queryByRole("columnheader", { name: /^trend$/i })).toBeNull();
  });

  it("recommended badge renders on the recommended option row only (MC5)", async () => {
    renderWorkbench(`/software/workbench/${INV_ID}`);
    await screen.findByTestId("wb-options-table");
    // TWO_OPTION_BODY has 3 options; only opt-1 is recommended
    const badges = screen.getAllByTestId("wb-option-recommended-badge");
    expect(badges).toHaveLength(1);
  });
});

describe("C-W8 + M-c8: decline sends exact reason", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(ENGINEER);
    mockGetInvestigation.mockResolvedValue({
      kind: "ok", body: CONTRACT.investigation_completed.body as never,
    });
  });

  it("Decline button sends the typed decline reason verbatim (not undefined)", async () => {
    mockDeclineInvestigation.mockResolvedValue({
      kind: "ok", body: CONTRACT.decline_ok.body as never,
    });
    renderWorkbench(`/software/workbench/${INV_ID}`);
    const reasonInput = await screen.findByTestId("wb-decide-decline-reason");
    const textarea = reasonInput.querySelector("textarea") ?? reasonInput;
    await userEvent.type(textarea as Element, "Too expensive");
    const btn = screen.getByTestId("wb-decline-btn");
    await userEvent.click(btn);
    expect(mockDeclineInvestigation).toHaveBeenCalledWith(
      INV_ID,
      expect.objectContaining({ reason: "Too expensive" }),
    );
  });
});


// ── W7: per-run cancel token — id change drops in-flight response ─────────────

describe("W7: per-run cancel — id change does not render old response (MC8)", () => {
  it("old fetch result never lands after investigationId changes", async () => {
    mockGetSession.mockReturnValue(READER);
    const OLD_ID = "old-00000000-0000-0000-0000-000000000000";
    const NEW_ID = "new-00000000-0000-0000-0000-000000000000";

    let resolveOld!: (v: unknown) => void;
    mockGetInvestigation
      .mockReturnValueOnce(new Promise((r) => { resolveOld = r; }) as never)
      .mockResolvedValue({ kind: "ok", body: CONTRACT.investigation_completed.body as never });

    let nav!: (to: string) => void;
    function NavCapture() { nav = useNavigate(); return null; }

    render(
      <MemoryRouter initialEntries={[`/software/workbench/${OLD_ID}`]}>
        <NavCapture />
        <Routes>
          <Route path="/software/workbench/:investigationId" element={<DiagnosisWorkbenchView />} />
        </Routes>
      </MemoryRouter>,
    );
    await screen.findByTestId("wb-loading");

    // Navigate to new id — cleanup for OLD_ID fires, new effect for NEW_ID starts
    await act(async () => { nav(`/software/workbench/${NEW_ID}`); });
    await screen.findByTestId("wb-result-headline");  // new id's completed result

    const setTimeoutSpy = vi.spyOn(global, "setTimeout");
    try {
      resolveOld({ kind: "ok", body: CONTRACT.investigation_queued.body });
      await waitFor(() => { /* drain microtasks */ });
      // Old id's in-flight banner must NOT appear
      expect(screen.queryByTestId("wb-in-flight"), "old in-flight banner must not render").toBeNull();
      // No poll timer must be started for the old id
      const pollCall = setTimeoutSpy.mock.calls.find(([, d]) => d === 15_000);
      expect(pollCall, "no poll timer must start for old id after cancel").toBeUndefined();
    } finally {
      setTimeoutSpy.mockRestore();
    }
  });
});

// ── C-W8 + M-c5: polling fires after 15s, cancelled on unmount ───────────────
describe("C-W8 + M-c5: polling scheduled and cancelled correctly", () => {
  it("schedules a 15s poll while status is queued (M-c5 fix)", async () => {
    mockGetSession.mockReturnValue(READER);
    mockGetInvestigation.mockResolvedValueOnce({
      kind: "ok", body: CONTRACT.investigation_queued.body as never,
    });
    const setTimeoutSpy = vi.spyOn(global, "setTimeout");
    try {
      renderWorkbench(`/software/workbench/${INV_ID}`);
      await screen.findByTestId("wb-in-flight");
      // After a queued load, a 15s poll must be scheduled
      const pollCall = setTimeoutSpy.mock.calls.find(([, delay]) => delay === 15_000);
      expect(pollCall, "setTimeout(fn, 15000) must be called after a queued load").toBeTruthy();
    } finally {
      setTimeoutSpy.mockRestore();
    }
  });

  it("does NOT set a poll timer when fetch resolves after unmount (cancelled ref)", async () => {
    mockGetSession.mockReturnValue(READER);
    // Defer the fetch resolution so we can unmount first
    let resolveLoad!: (v: unknown) => void;
    const deferred = new Promise((res) => { resolveLoad = res; });
    mockGetInvestigation.mockReturnValueOnce(deferred as never);
    const { unmount } = renderWorkbench(`/software/workbench/${INV_ID}`);
    // Component is loading; unmount BEFORE the fetch resolves
    await screen.findByTestId("wb-loading");
    unmount();
    // Now spy on setTimeout; resolve the fetch
    const setTimeoutSpy = vi.spyOn(global, "setTimeout");
    try {
      resolveLoad({ kind: "ok", body: CONTRACT.investigation_queued.body });
      await waitFor(() => { /* drain microtasks */ });
      // On broken code: no cancelled check → setTimeout(fn, 15000) IS called → FAIL
      // On fixed code: cancelled ref → setTimeout(fn, 15000) NOT called → PASS
      const pollCall = setTimeoutSpy.mock.calls.find(([, delay]) => delay === 15_000);
      expect(pollCall, "setTimeout(fn,15000) must NOT be called after unmount").toBeUndefined();
    } finally {
      setTimeoutSpy.mockRestore();
    }
  });
});
