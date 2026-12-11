// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * DigitalThreadDetailView tests — live screen (stage D task 8.3e)
 *
 * Renders from contract JSON bodies (client module mocked).
 * One test per state: loading, error, ok.
 * Write control absent for a reader; present for a product engineer with draft campaign.
 * Tests exact request the Issue control sends.
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../api/populationClient", () => ({
  getThreadDetail: vi.fn(),
  issueDraft: vi.fn(),
}));

vi.mock("../../../../auth", () => ({
  canDecide: vi.fn(),
  getSession: vi.fn(),
}));

import { getThreadDetail, issueDraft } from "../../../../api/populationClient";
import { canDecide, getSession } from "../../../../auth";
import DigitalThreadDetailView from "../DigitalThreadDetailView";
import CONTRACT from "../../../../api/__fixtures__/population-contract.json";

const mockGetThreadDetail = vi.mocked(getThreadDetail);
const mockIssueDraft = vi.mocked(issueDraft);
const mockCanDecide = vi.mocked(canDecide);
const mockGetSession = vi.mocked(getSession);

/** Detail body with campaignStatus=draft to exercise the Issue button. */
const DETAIL_DRAFT = {
  ...CONTRACT.thread_detail_ok.body,
  campaignStatus: "draft",
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderView(threadId = "thr-test-001") {
  return render(
    <MemoryRouter initialEntries={[`/diagnostics/digital-thread/${threadId}`]}>
      <Routes>
        <Route
          path="/diagnostics/digital-thread/:threadId"
          element={<DigitalThreadDetailView />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

// ── Loading state ─────────────────────────────────────────────────────────────

describe("loading state", () => {
  it("shows loading indicator while fetch is in flight", () => {
    mockGetSession.mockReturnValue(null);
    mockCanDecide.mockReturnValue(false);
    mockGetThreadDetail.mockReturnValue(new Promise(() => undefined));
    renderView();
    expect(screen.getByTestId("dt-detail-loading")).toBeTruthy();
  });
});

// ── Error state ───────────────────────────────────────────────────────────────

describe("error state", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(null);
    mockCanDecide.mockReturnValue(false);
  });

  it("shows server message verbatim in error alert", async () => {
    mockGetThreadDetail.mockResolvedValue({
      kind: "error",
      status: 500,
      message: "Thread not found from test",
    });
    renderView();
    const alert = await screen.findByTestId("dt-detail-error");
    expect(alert.textContent).toContain("Thread not found from test");
  });
});

// ── OK state ──────────────────────────────────────────────────────────────────

describe("ok state — data rendered", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(null);
    mockCanDecide.mockReturnValue(false);
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: CONTRACT.thread_detail_ok.body as never,
    });
  });

  it("renders the detail content", async () => {
    renderView();
    await screen.findByTestId("dt-detail-content");
  });

  it("renders code family from contract body", async () => {
    renderView();
    await waitFor(() => {
      expect(screen.getByText("P0AA")).toBeTruthy();
    });
  });

  it("renders cause as a readable dimension and value", async () => {
    renderView();
    await waitFor(() => {
      const cells = screen.getAllByText("Supplier lot: SUP-B/L-2024-07-CGA");
      expect(cells.length).toBeGreaterThan(0);
    });
    expect(document.body.textContent).not.toMatch(/supplier_lot/);
  });

  it("sends the correct threadId to getThreadDetail", async () => {
    renderView("thr-test-001");
    await screen.findByTestId("dt-detail-content");
    expect(mockGetThreadDetail).toHaveBeenCalledWith("thr-test-001");
  });
});

// ── Write controls absent for reader ─────────────────────────────────────────

describe("write controls absent for reader", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(null);
    mockCanDecide.mockReturnValue(false);
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: DETAIL_DRAFT as never,
    });
  });

  it("does not show Issue button for a reader even when campaignStatus is draft", async () => {
    renderView();
    await screen.findByTestId("dt-detail-content");
    expect(screen.queryByTestId("dt-detail-issue-btn")).toBeNull();
  });
});

// ── Write controls present for product engineer ───────────────────────────────

describe("write controls present for product engineer", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue({ groups: ["product-engineer"], sub: "u1", email: "e@e.com", exp: 9999999999 } as never);
    mockCanDecide.mockReturnValue(true);
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: DETAIL_DRAFT as never,
    });
  });

  it("shows Issue button when canDecide and campaignStatus=draft", async () => {
    renderView();
    await screen.findByTestId("dt-detail-issue-btn");
  });

  it("does not show Issue button when campaignStatus is not draft", async () => {
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: { ...DETAIL_DRAFT, campaignStatus: "approved" } as never,
    });
    renderView();
    await screen.findByTestId("dt-detail-content");
    expect(screen.queryByTestId("dt-detail-issue-btn")).toBeNull();
  });
});

// ── Issue button sends correct request ────────────────────────────────────────

describe("Issue button sends correct request", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue({ groups: ["product-engineer"], sub: "u1", email: "e@e.com", exp: 9999999999 } as never);
    mockCanDecide.mockReturnValue(true);
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: DETAIL_DRAFT as never,
    });
  });

  it("calls issueDraft with the thread's threadId on click", async () => {
    mockIssueDraft.mockResolvedValue({ kind: "ok", body: { actionId: "a1", actionKind: "issue", status: "ok", decision: null } as never });
    renderView("thr-test-001");
    const btn = await screen.findByTestId("dt-detail-issue-btn");
    await userEvent.click(btn);
    expect(mockIssueDraft).toHaveBeenCalledWith("thr-test-001");
  });

  it("shows server sentence verbatim on 409", async () => {
    mockIssueDraft.mockResolvedValue({
      kind: "error",
      status: 409,
      message: "Campaign has already been issued.",
    });
    renderView("thr-test-001");
    const btn = await screen.findByTestId("dt-detail-issue-btn");
    await userEvent.click(btn);
    await waitFor(() => {
      expect(screen.getByTestId("dt-detail-issue-flash").textContent).toContain(
        "Campaign has already been issued.",
      );
    });
  });

  it("disables the button while the request is in flight", async () => {
    let resolve!: () => void;
    mockIssueDraft.mockReturnValue(
      new Promise((res) => {
        resolve = () => res({ kind: "ok", body: {} as never });
      }),
    );
    renderView("thr-test-001");
    const btn = await screen.findByTestId("dt-detail-issue-btn");
    await userEvent.click(btn);
    expect((btn as HTMLButtonElement).disabled).toBe(true);
    resolve();
  });
});

// ── Two-person rule refusals in words (issue 2026-11-10-cs-issue-refusal-wording) ──

describe("Issue refused by the two-person rule shows words, not the code", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue({ groups: ["product-engineer"], sub: "u1", email: "e@e.com", exp: 9999999999 } as never);
    mockCanDecide.mockReturnValue(true);
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: DETAIL_DRAFT as never,
    });
  });

  // The client turns the contract's 409 body into { kind: "error", status, message: body.error }
  // (populationClient.test.ts pins that for both entries).
  it.each([
    [
      "post_409_issue_second_engineer_required",
      "second_engineer_required",
      "A second engineer must issue this. You recorded the decision.",
    ],
    [
      "post_409_issue_decider_not_recorded",
      "decider_not_recorded",
      "This draft can't be issued. Its decision doesn't record which engineer made it, so a second engineer can't be confirmed.",
    ],
  ] as const)("%s", async (key, code, sentence) => {
    const entry = CONTRACT[key];
    mockIssueDraft.mockResolvedValue({ kind: "error", status: entry.status, message: entry.body.error });
    renderView("thr-test-001");
    const btn = await screen.findByTestId("dt-detail-issue-btn");
    await userEvent.click(btn);
    const flash = await screen.findByTestId("dt-detail-issue-flash");
    expect(flash.textContent).toBe(sentence);
    expect(flash.textContent).not.toContain(code);
    expect(screen.queryByText("Draft issued successfully.")).toBeNull();
  });
});

// ── Readable cause and ratio (issue 2026-11-10-cs-quality-screens-raw-keys-and-rates) ──

describe("anomaly: readable build-window cause, ratio to one decimal", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(null);
    mockCanDecide.mockReturnValue(false);
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: {
        ...CONTRACT.thread_detail_ok.body,
        causeDimension: "build_window_4m",
        causeValue: "2024-12:2025-03",
        rateRatio: 5.0625,
      } as never,
    });
  });

  it("shows the cause as a label and month range, and the rate ratio to one decimal", async () => {
    renderView();
    const anomaly = await screen.findByTestId("dt-detail-anomaly");
    expect(anomaly.textContent).toContain("Build window (4 months): Dec 2024 – Mar 2025");
    expect(anomaly.textContent).toContain("5.1×");
    expect(anomaly.textContent).not.toMatch(/build_window_|5\.06/);
  });
});

describe("detection method and diagnosis source in plain words (round 2)", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(null);
    mockCanDecide.mockReturnValue(false);
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: {
        ...CONTRACT.thread_detail_ok.body,
        detectionMethod: "poisson_bonferroni",
        diagnosisSource: "rules",
      } as never,
    });
  });

  it("names the Poisson test with its correction and the rules fallback", async () => {
    renderView();
    const anomaly = await screen.findByTestId("dt-detail-anomaly");
    expect(anomaly.textContent).toContain("Poisson test with Bonferroni correction");
    expect(anomaly.textContent).not.toContain("poisson_bonferroni");
    const evidence = screen.getByTestId("dt-detail-evidence");
    expect(evidence.textContent).toContain("Rules fallback");
    expect(evidence.textContent).not.toMatch(/rules(?! fallback)/i);
  });
});

describe("decision section in plain words (round 3)", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(null);
    mockCanDecide.mockReturnValue(false);
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: {
        ...CONTRACT.thread_detail_ok.body,
        decisionOutcome: "overridden",
        decidedByKind: "engineer",
        decidedAt: "2026-10-23T18:15:14.942438+00:00",
        notes: "Recall picked over the software update: lot SUP-B",
      } as never,
    });
  });

  it("labels the outcome and the decider, formats the date, keeps the notes as typed", async () => {
    renderView();
    const decision = await screen.findByTestId("dt-detail-decision");
    const text = decision.textContent ?? "";
    expect(text).toContain("Recommendation overridden");
    expect(text).toContain("Engineer");
    expect(text).toContain("Oct 23, 2026");
    expect(text).toContain("Recall picked over the software update: lot SUP-B");
    expect(text).not.toMatch(/Outcome\s*overridden|engineer|2026-10-23T/);
  });

  it("labels an approved recommendation", async () => {
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: { ...CONTRACT.thread_detail_ok.body, decisionOutcome: "approved", decidedByKind: "engineer" } as never,
    });
    renderView();
    const decision = await screen.findByTestId("dt-detail-decision");
    expect(decision.textContent).toContain("Recommendation approved");
  });
});

// ── Words, not ids or keys (issue 2026-11-12-cs-digital-thread-ids-and-keys) ──
// Video o1 films this page (shots S6r, W3, S8). Values as staging thread
// thread-76cab34980078cce v1 stores them (adp-staging-digital-thread, read 2026-11-12).

const O1_SHA256 = "ad439f3560e2a59d9e6266c3409f8da7a9d9ddd6f63001131a651419caa24c35";
const O1_S3_KEY = "digital-thread/staging/thread-76cab34980078cce/v1/affected-vins.json";
const O1_FINDING_ID = "FIND-d7be7a32-7f27-4a04-b3fd-73d15574e279";
const O1_THREAD = {
  ...CONTRACT.thread_detail_ok.body,
  threadId: "thread-76cab34980078cce",
  codeFamily: "P1B0",
  causeDimension: "supplier_lot",
  causeValue: "SUP-B/DUI-L05-B",
  detectionMethod: "poisson_bonferroni",
  rateRatio: 5.233276740237691,
  patternId: "1475eb51ef302264",
  evidenceRefs: [
    "quality.pattern",
    "quality.candidates",
    "quality.failure_mode",
    "quality.affected_vins",
    "quality.controls",
    "quality.vehicle_reads",
  ],
  diagnosisSource: "model",
  investigationFindingId: O1_FINDING_ID,
  rootCauseCandidateId: "1475eb51ef302264",
  failureModeId: "FM-DU-RES-01",
  optionId: "OPT-FM-DU-RES-01-A",
  optionRemedyType: "software_update",
  affectedVinsCount: 32,
  affectedVinsSha256: O1_SHA256,
  affectedVinsS3Key: O1_S3_KEY,
  softwareCampaignId: "MRD-SW-2026-6D782D",
  campaignType: "software_update",
  campaignStatus: "draft",
  decisionOutcome: "approved",
  decidedByKind: "engineer",
  decidedAt: "2026-11-12T00:49:08.083555+00:00",
};

describe("o1's thread shows words, not ids or keys", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue({ groups: ["product-engineer"], sub: "u1", email: "e@e.com", exp: 9999999999 } as never);
    mockCanDecide.mockReturnValue(true);
    mockGetThreadDetail.mockResolvedValue({ kind: "ok", body: O1_THREAD as never });
  });

  it("names the fault pattern link by code family and cause; the id stays in the href only", async () => {
    renderView("thread-76cab34980078cce");
    const link = await screen.findByTestId("dt-detail-pattern-link");
    expect(link.textContent).toBe("P1B0 · Supplier lot SUP-B/DUI-L05-B");
    expect(link.getAttribute("href")).toBe("/diagnostics/fault-patterns/1475eb51ef302264");
  });

  it("names the evidence references", async () => {
    renderView();
    const evidence = await screen.findByTestId("dt-detail-evidence");
    expect(evidence.textContent).toContain(
      "Fault pattern, candidate causes, failure mode, affected cars, matched cars, cars asked",
    );
    expect(evidence.textContent).not.toContain("quality.");
  });

  it("shows no investigation finding id", async () => {
    renderView();
    const links = await screen.findByTestId("dt-detail-links");
    expect(links.textContent).not.toMatch(/Investigation finding/);
    expect(screen.queryByTestId("dt-detail-finding-id")).toBeNull();
  });

  it("labels the SHA-256 as a shortened integrity check, full value on hover", async () => {
    renderView();
    const vins = await screen.findByTestId("dt-detail-vins");
    expect(vins.textContent).toContain("Integrity check");
    expect(vins.textContent).not.toContain("SHA-256");
    const integrity = screen.getByTestId("dt-detail-integrity");
    expect(integrity.textContent).toBe("ad439f…");
    expect(integrity.getAttribute("title")).toBe(O1_SHA256);
  });

  it("says the full list is stored in the data lake instead of showing the S3 key", async () => {
    renderView();
    const vins = await screen.findByTestId("dt-detail-vins");
    expect(vins.textContent).toContain("Full list");
    expect(vins.textContent).toContain("Stored in the data lake");
    expect(vins.textContent).not.toMatch(/S3 key|digital-thread\/|staging/);
  });

  it("puts no id, key or storage path anywhere on the page, the Issue panel included", async () => {
    renderView("thread-76cab34980078cce");
    await screen.findByTestId("dt-detail-issue-btn");
    const text = screen.getByTestId("dt-detail-content").textContent ?? "";
    expect(text).not.toContain("1475eb51ef302264");
    expect(text).not.toContain(O1_FINDING_ID);
    expect(text).not.toContain("thread-76cab34980078cce");
    expect(text).not.toContain(O1_S3_KEY.slice(0, 20));
    expect(text).not.toContain(O1_SHA256.slice(0, 7));
    expect(text).not.toMatch(/\b[0-9a-f]{16}\b/);
    expect(text).not.toMatch(/\b(FIND|FM|OPT)-/);
    expect(text).not.toMatch(/\b[a-z]+_[a-z_]+\b/);
    expect(text).not.toMatch(/\bstaging\b/i);
    // The campaign number is the campaign's name on Software Campaigns; it stays.
    expect(text).toContain("MRD-SW-2026-6D782D");
  });
});

describe("thread detail with the affected-VIN record or pattern words missing", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(null);
    mockCanDecide.mockReturnValue(false);
  });

  it("reads dashes when the thread has no affected-VIN record", async () => {
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: { ...O1_THREAD, affectedVinsSha256: null, affectedVinsS3Key: null } as never,
    });
    renderView();
    const vins = await screen.findByTestId("dt-detail-vins");
    expect(screen.queryByTestId("dt-detail-integrity")).toBeNull();
    expect(vins.textContent).toContain("Integrity check—");
    expect(vins.textContent).toContain("Full list—");
    expect(vins.textContent).not.toContain("Stored in the data lake");
    expect(vins.textContent).not.toContain("…");
  });

  it("names a pattern link with no code family or cause in words", async () => {
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: { ...O1_THREAD, codeFamily: null, causeDimension: null, causeValue: null } as never,
    });
    renderView();
    const link = await screen.findByTestId("dt-detail-pattern-link");
    expect(link.textContent).toBe("View pattern");
  });

  it("reads a dash for evidence when none is cited", async () => {
    mockGetThreadDetail.mockResolvedValue({ kind: "ok", body: { ...O1_THREAD, evidenceRefs: [] } as never });
    renderView();
    const evidence = await screen.findByTestId("dt-detail-evidence");
    expect(evidence.textContent).toContain("Evidence references—");
  });
});

// ── The approval as its own step (issue 2026-11-12-cs-digital-thread-approval, prompt 458) ──

const O1_DECIDED_AT = "2026-11-12T00:49:08.083555+00:00";
const O1_APPROVED_AT = "2026-11-12T14:13:53.413037+00:00";

/** o1's thread v2 as the Fleet Intelligence route returns it after the second engineer issued. */
const O1_THREAD_V2 = {
  ...O1_THREAD,
  version: 2,
  status: "issued",
  campaignStatus: "approved",
  decidedAt: O1_APPROVED_AT,
  decision: { version: 1, decidedAt: O1_DECIDED_AT, decidedByKind: "engineer" },
  history: [
    { version: 1, status: "decided", campaignType: "software_update", campaignStatus: "draft",
      decidedAt: O1_DECIDED_AT, decidedByKind: "engineer" },
    { version: 2, status: "issued", campaignType: "software_update", campaignStatus: "approved",
      decidedAt: O1_APPROVED_AT, decidedByKind: "engineer" },
  ],
};

/** A history table's body rows, each as its cells' text. */
function historyRows(): string[][] {
  const table = screen.getByTestId("dt-detail-history");
  return Array.from(table.querySelectorAll("tbody tr")).map((tr) =>
    Array.from(tr.querySelectorAll("td")).map((td) => (td.textContent ?? "").trim()),
  );
}

describe("o1's approved software campaign, the decision and the approval as two steps", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(null);
    mockCanDecide.mockReturnValue(false);
    mockGetThreadDetail.mockResolvedValue({ kind: "ok", body: O1_THREAD_V2 as never });
  });

  it("lists version 1 as the decision with the draft and version 2 as the approval", async () => {
    renderView("thread-76cab34980078cce");
    await screen.findByTestId("dt-detail-history");
    expect(historyRows()).toEqual([
      ["1", "Decision recorded", "Engineer", "Nov 12, 2026, 00:49 UTC", "Software update · Draft"],
      ["2", "Campaign approved", "Engineer", "Nov 12, 2026, 14:13 UTC", "Software update · Approved"],
    ]);
  });

  it("heads the table History with the five column names", async () => {
    renderView();
    const table = await screen.findByTestId("dt-detail-history");
    expect(table.textContent).toContain("History");
    const headers = Array.from(table.querySelectorAll("thead th")).map((th) => (th.textContent ?? "").trim());
    expect(headers).toEqual(["Version", "Step", "By", "When", "Campaign"]);
  });

  it("keeps the decision's time in the Decision panel, not the approval's", async () => {
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      // v1 a day earlier than the approval, so a date from v2 would show.
      body: {
        ...O1_THREAD_V2,
        decision: { version: 1, decidedAt: "2026-11-11T23:10:00+00:00", decidedByKind: "engineer" },
      } as never,
    });
    renderView();
    const decision = await screen.findByTestId("dt-detail-decision");
    expect(decision.textContent).toContain("Nov 11, 2026");
    expect(decision.textContent).not.toContain("Nov 12, 2026");
    expect(decision.textContent).toContain("Engineer");
  });

  it("reads dashes for who and when when the route found no deciding version", async () => {
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: { ...O1_THREAD_V2, decision: null } as never,
    });
    renderView();
    const decision = await screen.findByTestId("dt-detail-decision");
    const text = decision.textContent ?? "";
    expect(text).not.toContain("Nov 12, 2026");
    expect(text).not.toContain("Engineer");
    expect(text).toMatch(/Decided by\s*—/);
    expect(text).toMatch(/Decided at\s*—/);
  });

  it("shows no Issue panel once approved, even for a product engineer", async () => {
    mockGetSession.mockReturnValue({ groups: ["product-engineer"], sub: "u1", email: "e@e.com", exp: 9999999999 } as never);
    mockCanDecide.mockReturnValue(true);
    renderView();
    await screen.findByTestId("dt-detail-history");
    expect(screen.queryByTestId("dt-detail-issue-btn")).toBeNull();
  });

  it("puts no id, key or raw status on the page", async () => {
    renderView("thread-76cab34980078cce");
    await screen.findByTestId("dt-detail-history");
    const text = screen.getByTestId("dt-detail-content").textContent ?? "";
    expect(text).not.toMatch(/\b[0-9a-f]{16}\b/);
    expect(text).not.toMatch(/\b(FIND|FM|OPT)-/);
    expect(text).not.toMatch(/\b[a-z]+_[a-z_]+\b/);
    expect(text).not.toContain("thread-76cab34980078cce");
  });
});

describe("history on a thread still in draft, and from an older route", () => {
  beforeEach(() => {
    mockGetSession.mockReturnValue(null);
    mockCanDecide.mockReturnValue(false);
  });

  it("lists the one decision step for a draft", async () => {
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: { ...O1_THREAD, decision: O1_THREAD_V2.decision, history: [O1_THREAD_V2.history[0]] } as never,
    });
    renderView();
    await screen.findByTestId("dt-detail-history");
    expect(historyRows()).toEqual([
      ["1", "Decision recorded", "Engineer", "Nov 12, 2026, 00:49 UTC", "Software update · Draft"],
    ]);
  });

  it("shows no history table and the version's own decision when the route sends no history", async () => {
    // A Fleet Intelligence route older than prompt 458 sends neither field.
    const { decision: _decision, history: _history, ...older } = O1_THREAD as typeof O1_THREAD & {
      decision?: unknown;
      history?: unknown;
    };
    mockGetThreadDetail.mockResolvedValue({ kind: "ok", body: older as never });
    renderView();
    const decision = await screen.findByTestId("dt-detail-decision");
    expect(screen.queryByTestId("dt-detail-history")).toBeNull();
    expect(decision.textContent).toContain("Nov 12, 2026");
    expect(decision.textContent).toContain("Engineer");
  });

  it("names a recall's issue step and reads dashes for a step's missing values", async () => {
    mockGetThreadDetail.mockResolvedValue({
      kind: "ok",
      body: {
        ...O1_THREAD_V2,
        history: [
          { version: 2, status: "issued", campaignType: "hardware_recall", campaignStatus: "issued",
            decidedAt: O1_APPROVED_AT, decidedByKind: "engineer" },
          { version: null, status: null, campaignType: null, campaignStatus: null,
            decidedAt: null, decidedByKind: null },
        ],
      } as never,
    });
    renderView();
    await screen.findByTestId("dt-detail-history");
    expect(historyRows()).toEqual([
      ["2", "Campaign issued", "Engineer", "Nov 12, 2026, 14:13 UTC", "Hardware recall · Issued"],
      ["—", "—", "—", "—", "—"],
    ]);
  });
});
