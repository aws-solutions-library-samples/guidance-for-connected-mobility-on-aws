// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED tests — spec 2026-10-30-fi-queue-tile-approve, T1.2 items 3, 4, 5-UI, 6, 7 (href).
// Test bodies rewritten by the architect 2026-10-30 (rows selected before the modal opens; exact assertions).
// Each `it` must fail on a DOM assertion against today's code, not on a crash.
//
// Item 3: no selectionType="multi"; no aq-approve-selected button.
// Item 4: no aq-approve-modal; no per-row entries; no disclosure Alerts.
// Item 5-UI: modal absent; approveItem not wired; no Retry or reload trigger.
// Item 6: no VIN column; Fleet cell shows item.fleet (stale) not the fleetList name;
//         Recommendation href is FEATURE_ROUTE[feature] with no ?vin=.

import React from "react";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

// Keep QueueApiError real (used in item 5-UI error assertions); stub approveItem.
vi.mock("../../action-queue/actionQueueApi", async (importOriginal) => {
  const real = await importOriginal<typeof import("../../action-queue/actionQueueApi")>();
  return { ...real, approveItem: vi.fn() };
});
vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com" }));

const fleetCtx = vi.hoisted(() => ({
  selectedFleetId: "__all__",
  fleetList: {
    status: "loaded",
    fleets: [
      { id: "FLEET-1", name: "Acme Fleet" },
      { id: "FLEET-2", name: "Beta Fleet" },
    ],
  } as unknown,
}));
vi.mock("../../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: () => ({
    selectedFleetId: fleetCtx.selectedFleetId,
    setSelectedFleetId: () => {},
    pickerLockReason: null,
    setPickerLockReason: () => {},
    fleetList: JSON.parse(JSON.stringify(fleetCtx.fleetList ?? { status: "failed" })),
    setFleetList: () => {},
  }),
}));
const userRole = vi.hoisted(() => ({
  isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
}));
vi.mock("../../../../auth/useUserRole", () => ({
  useUserRole: () => ({ ...userRole }),
}));

import { approveItem, QueueApiError } from "../../action-queue/actionQueueApi";
import { errorSentence } from "../../action-queue/labels";
import { FleetIntelligenceOverview } from "../FleetIntelligenceOverview";
import type { OverviewSources } from "../overviewSources";
import type { ActionQueueCounts, ActionQueueData, QueueItem } from "../overviewTypes";
import type { TileResult } from "../tileContract";
import { NOT_CONNECTED_REASON } from "../overviewSources";

const mockApproveItem = approveItem as Mock;

// Item 4 disclosure strings: DISC_A contains double-quote chars, a newline, trailing space.
const DISC_A = '"This grounds the vehicle."\nFleet service required. ';
const DISC_B = 'Fleet service "booked".\nProceed. ';

// Fields added to QueueItem in T2.2 (not on the type yet → cast with `as unknown`).
function makeApprItem(
  id: string, vin: string | null, fleetId: string | null, disc: string | null,
): QueueItem {
  return {
    id, priority: "Critical", feature: "fleet-health", agent: "agent-fi-fleet-health",
    recommendation: `Recommendation ${id}`,
    fleet: "stale-fleet-name",  // item.fleet must NOT drive the Fleet column after T2.2
    estimated_value_usd: null, value_kind: null, operator_required_reason: "Needs you",
    computed_at: "2026-10-30T00:00:00Z", confidence: "high", evidence: [], agent_version: "0.1.0",
    vin, fleet_id: fleetId, action_kind: "ground_vehicle", disclosure: disc, tile_approvable: true,
  } as unknown as QueueItem;
}

function makeNonApprItem(id: string): QueueItem {
  return {
    id, priority: "High", feature: "cost", agent: "agent-fi-cost",
    recommendation: `Cost recommendation ${id}`,
    fleet: "stale-fleet-name",
    estimated_value_usd: 500, value_kind: "savings", operator_required_reason: "Evidence needed",
    computed_at: "2026-10-30T00:00:00Z", confidence: "medium", evidence: [], agent_version: "0.1.0",
    vin: null, fleet_id: null, action_kind: null, disclosure: null, tile_approvable: false,
  } as unknown as QueueItem;
}

const GV1 = makeApprItem("FID-GV1", "VIN-001", "FLEET-1", DISC_A);
const GV2 = makeApprItem("FID-GV2", "VIN-002", "FLEET-2", DISC_A);  // same disclosure as GV1
const BFS = makeApprItem("FID-BFS", "VIN-003", "FLEET-1", DISC_B);
const NA1 = makeNonApprItem("FID-NA1");
const NOVIN = makeApprItem("FID-NOVIN", null, null, null);

function makeResult(items: QueueItem[]): TileResult<ActionQueueData> {
  const critCount = items.filter((i) => i.priority === "Critical").length;
  const highCount = items.filter((i) => i.priority === "High").length;
  const counts: ActionQueueCounts = {
    pending: items.length, needs_you: items.length, agents: 1, savings_usd: 0, recovery_usd: 0,
    by_priority: {
      Critical: { count: critCount, value_usd: 0 }, High: { count: highCount, value_usd: 0 },
      Medium: { count: 0, value_usd: 0 }, Low: { count: 0, value_usd: 0 },
    },
  };
  return { state: "data", as_of: "2026-10-30T10:00:00Z", data: { items, counts } };
}

function sourcesFrom(aqFn: () => Promise<TileResult<ActionQueueData>>): OverviewSources {
  const unavail = async () => ({ state: "unavailable" as const, reason: NOT_CONNECTED_REASON });
  return {
    cost: unavail, lifecycle: unavail, recalls: unavail, warranty: unavail,
    utilization: () => new Promise<never>(() => {}), activity: unavail,
    actionQueue: aqFn,
  };
}

function renderWith(items: QueueItem[]) {
  render(
    <MemoryRouter>
      <FleetIntelligenceOverview sources={sourcesFrom(async () => makeResult(items))} />
    </MemoryRouter>
  );
}

function tileTable() {
  const tileEl = document.querySelector('[data-testid="fi-tile-actionQueue"]')!;
  return createWrapper(tileEl).findTable()!;
}

// ─── Helpers (architect rewrite, 2026-10-30: rows are selected before the modal opens) ──

const OK = { item: { findingId: "x", queueStatus: "approved" }, decision: { status: "approved" } };

async function rendered(items: QueueItem[]) {
  renderWith(items);
  await screen.findByTestId("aq-pending");
  return tileTable();
}

/** Row n (1-based, priority order) selection control. */
function selectionArea(n: number) {
  return tileTable().findRowSelectionArea(n);
}

function selectionInput(n: number): HTMLInputElement | null {
  return (selectionArea(n)?.getElement().querySelector("input") as HTMLInputElement | null) ?? null;
}

function selectRow(n: number) {
  const area = selectionArea(n);
  if (!area) throw new Error(`row ${n} has no selection control`);
  act(() => {
    area.click();
  });
}

function modalEl(): HTMLElement | null {
  return document.querySelector('[data-testid="aq-approve-modal"]');
}

/** The Cloudscape Modal is open (it may stay mounted, hidden, after closing). */
function modalOpen(): boolean {
  const m = createWrapper(document.body).findModal();
  return !!m && m.isVisible();
}

function inModal(testId: string): HTMLElement {
  const el = modalEl()?.querySelector(`[data-testid="${testId}"]`);
  if (!el) throw new Error(`${testId} is not in the modal`);
  return el as HTMLElement;
}

function openModal() {
  fireEvent.click(screen.getByTestId("aq-approve-selected"));
}

/** 1-based column index of a header (the selection column counts when present). */
function colIndex(header: string): number {
  const hs = tileTable().findColumnHeaders().map((h) => h.getElement().textContent?.trim());
  const i = hs.indexOf(header);
  if (i < 0) throw new Error(`no "${header}" column: ${hs.join(" | ")}`);
  return i + 1;
}

function cellText(row: number, header: string): string {
  return tileTable().findBodyCell(row, colIndex(header))?.getElement().textContent?.trim() ?? "";
}

function selectedTexts(): string[] {
  return tileTable().findSelectedRows().map((r) => r.getElement().textContent ?? "");
}

const resetRole = () =>
  Object.assign(userRole, { isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true });

beforeEach(() => {
  mockApproveItem.mockReset();
  resetRole();
});

// ─── Item 3: selection column and approve button ──────────────────────────────

describe("item 3: selection and approve button", () => {
  it("an approvable row has an enabled checkbox; a non-approvable row's is disabled and keeps its Approval text", async () => {
    await rendered([GV1, NA1]); // GV1 Critical = row 1, NA1 High = row 2
    expect(selectionInput(1), "row 1 checkbox").not.toBeNull();
    expect(selectionInput(1)!.disabled, "approvable row must be selectable").toBe(false);
    expect(selectionInput(2), "row 2 checkbox").not.toBeNull();
    expect(selectionInput(2)!.disabled, "non-approvable row must be disabled").toBe(true);
    expect(screen.getByText("Evidence needed")).toBeInTheDocument();
  });

  it("row labels: approvable 'Select <vin>', disabled 'Decide this one on its screen' (also the hover title)", async () => {
    await rendered([GV1, NA1]);
    expect(selectionArea(1)!.getElement().getAttribute("title") ?? "").toContain("Select VIN-001");
    expect(selectionArea(2)!.getElement().getAttribute("title") ?? "").toContain("Decide this one on its screen");
  });

  for (const role of ["viewer", "guest"] as const) {
    it(`${role}: no selection column and no approve button`, async () => {
      Object.assign(userRole, role === "viewer"
        ? { isOperator: false, isViewer: true, canWrite: false }
        : { isOperator: false, isGuest: true, canWrite: false });
      await rendered([GV1, NA1]);
      expect(screen.queryByTestId("aq-approve-selected")).toBeNull();
      expect(selectionArea(1)).toBeNull();
      expect(tileTable().findSelectAllTrigger()).toBeNull();
    });
  }

  it("the button reads 'Approve selected (n)', disabled at 0, enabled after a selection", async () => {
    await rendered([GV1, GV2, NA1]);
    const btn = screen.getByTestId("aq-approve-selected");
    expect(btn).toBeDisabled();
    expect(btn.textContent).toContain("Approve selected (0)");
    selectRow(1);
    selectRow(2);
    expect(screen.getByTestId("aq-approve-selected")).not.toBeDisabled();
    expect(screen.getByTestId("aq-approve-selected").textContent).toContain("Approve selected (2)");
  });

  it("selecting rows alone approves nothing and opens nothing", async () => {
    await rendered([GV1, GV2]);
    selectRow(1);
    selectRow(2);
    await new Promise((r) => setTimeout(r, 30));
    expect(mockApproveItem).not.toHaveBeenCalled();
    expect(modalOpen()).toBe(false);
  });

  it("the button only opens the modal; no approve call until confirm", async () => {
    await rendered([GV1]);
    selectRow(1);
    openModal();
    await new Promise((r) => setTimeout(r, 30));
    expect(modalOpen(), "modal open").toBe(true);
    expect(mockApproveItem).not.toHaveBeenCalled();
  });
});

// ─── Item 4: modal content ────────────────────────────────────────────────────

describe("item 4: modal content, disclosure, cancel", () => {
  it("lists each selected row with VIN, fleet label and headline; '—' for a row with no VIN or fleet", async () => {
    await rendered([GV1, GV2, NOVIN]); // all Critical: rows in input order
    selectRow(1);
    selectRow(3);
    openModal();
    const r1 = inModal("aq-approve-row-FID-GV1");
    expect(r1.textContent).toContain("VIN-001");
    expect(r1.textContent).toContain("Acme Fleet");
    expect(r1.textContent).toContain("Recommendation FID-GV1");
    const r3 = inModal("aq-approve-row-FID-NOVIN");
    expect(r3.textContent).toContain("—");
    expect(r3.textContent).toContain("Recommendation FID-NOVIN");
    expect(modalEl()!.querySelector('[data-testid="aq-approve-row-FID-GV2"]'), "unselected row not listed").toBeNull();
  });

  it("each distinct disclosure appears once, byte for byte, as an error Alert", async () => {
    await rendered([GV1, GV2, BFS]); // GV1 and GV2 share DISC_A; BFS has DISC_B
    selectRow(1);
    selectRow(2);
    selectRow(3);
    openModal();
    const alerts = Array.from(modalEl()!.querySelectorAll('[data-testid="aq-approve-disclosure"]')) as HTMLElement[];
    expect(alerts.length, "two distinct texts, once each").toBe(2);
    const texts = alerts.map((el) => el.textContent ?? "");
    expect(texts).toContain(DISC_A); // quotes, a newline and a trailing space, unchanged
    expect(texts).toContain(DISC_B);
    for (const el of alerts) expect(el.outerHTML, "error Alert").toMatch(/type-error/);
  });

  it("a disclosure is rendered as text, never as HTML", async () => {
    const html = '<img src="x" data-probe="1"> Stop driving <b>now</b>. ';
    await rendered([makeApprItem("FID-H", "VIN-H", "FLEET-1", html)]);
    selectRow(1);
    openModal();
    const el = inModal("aq-approve-disclosure");
    expect(el.textContent).toBe(html);
    expect(el.querySelector("img, b"), "no element parsed from the disclosure").toBeNull();
  });

  it("Cancel calls nothing, closes the modal and keeps the selection", async () => {
    await rendered([GV1, GV2]);
    selectRow(1);
    openModal();
    fireEvent.click(inModal("aq-approve-cancel"));
    await waitFor(() => expect(modalOpen()).toBe(false));
    expect(mockApproveItem).not.toHaveBeenCalled();
    expect(selectedTexts().some((t) => t.includes("Recommendation FID-GV1"))).toBe(true);
  });
});

// ─── Item 5-UI: approval execution ───────────────────────────────────────────

describe("item 5-UI: confirm, concurrency, failure/retry, source reload", () => {
  it("confirm calls approveItem once per selected id, with exactly one argument", async () => {
    mockApproveItem.mockResolvedValue(OK);
    await rendered([GV1, GV2, BFS]);
    selectRow(1);
    selectRow(2);
    openModal();
    fireEvent.click(inModal("aq-approve-confirm"));
    await waitFor(() => expect(inModal("aq-approve-row-FID-GV2").textContent).toContain("Approved"));
    expect(mockApproveItem.mock.calls.map((c) => c[0]).sort()).toEqual(["FID-GV1", "FID-GV2"]);
    for (const c of mockApproveItem.mock.calls) expect(c.length, "no payload argument").toBe(1);
  });

  it("never more than 4 approve calls in flight (6 rows)", async () => {
    let inFlight = 0;
    let hwm = 0;
    const holds: Array<() => void> = [];
    mockApproveItem.mockImplementation(() => {
      inFlight++;
      hwm = Math.max(hwm, inFlight);
      return new Promise((resolve) => holds.push(() => { inFlight--; resolve(OK); }));
    });
    const six = ["01", "02", "03", "04", "05", "06"].map((n) => makeApprItem(`FID-C${n}`, `VIN-C${n}`, "FLEET-1", DISC_A));
    await rendered(six);
    for (let n = 1; n <= 6; n++) selectRow(n);
    openModal();
    fireEvent.click(inModal("aq-approve-confirm"));
    await waitFor(() => expect(mockApproveItem).toHaveBeenCalledTimes(4));
    await new Promise((r) => setTimeout(r, 30));
    expect(mockApproveItem, "the 5th waits for a slot").toHaveBeenCalledTimes(4);
    for (let i = 0; i < 20 && (holds.length > 0 || mockApproveItem.mock.calls.length < 6); i++) {
      await act(async () => {
        holds.splice(0).forEach((release) => release());
        await new Promise((r) => setTimeout(r, 10));
      });
    }
    expect(mockApproveItem).toHaveBeenCalledTimes(6);
    expect(hwm).toBe(4);
    await waitFor(() => expect(inModal("aq-approve-row-FID-C06").textContent).toContain("Approved"));
  });

  it("one failure shows its sentence and stays selected; the others are approved and leave the selection", async () => {
    mockApproveItem.mockImplementation(async (id: string) => {
      if (id === "FID-BFS") throw new QueueApiError(500, "system_error");
      return OK;
    });
    await rendered([GV1, BFS]);
    selectRow(1);
    selectRow(2);
    openModal();
    fireEvent.click(inModal("aq-approve-confirm"));
    await waitFor(() => expect(inModal("aq-approve-row-FID-BFS").textContent).toContain(errorSentence("system_error", 500)));
    expect(inModal("aq-approve-row-FID-GV1").textContent).toContain("Approved");
    expect(inModal("aq-approve-row-FID-GV1").textContent).not.toContain(errorSentence("system_error", 500));
    expect(inModal("aq-approve-retry").textContent).toContain("Retry failed (1)");
    await waitFor(() => {
      const sel = selectedTexts();
      expect(sel.some((t) => t.includes("Recommendation FID-BFS")), "failed row stays selected").toBe(true);
      expect(sel.some((t) => t.includes("Recommendation FID-GV1")), "approved row leaves the selection").toBe(false);
    });
  });

  it("Retry calls approveItem only for the failed id", async () => {
    let failNext = true;
    mockApproveItem.mockImplementation(async (id: string) => {
      if (id === "FID-BFS" && failNext) {
        failNext = false;
        throw new QueueApiError(503, "service_unavailable");
      }
      return OK;
    });
    await rendered([GV1, BFS]);
    selectRow(1);
    selectRow(2);
    openModal();
    fireEvent.click(inModal("aq-approve-confirm"));
    await waitFor(() => inModal("aq-approve-retry"));
    mockApproveItem.mockClear();
    fireEvent.click(inModal("aq-approve-retry"));
    await waitFor(() => expect(inModal("aq-approve-row-FID-BFS").textContent).toContain("Approved"));
    expect(mockApproveItem.mock.calls).toEqual([["FID-BFS"]]);
  });

  it("the tile re-reads once after a run that approved a row, and the modal stays open", async () => {
    mockApproveItem.mockResolvedValue(OK);
    let calls = 0;
    render(
      <MemoryRouter>
        <FleetIntelligenceOverview sources={sourcesFrom(async () => { calls++; return makeResult([GV1, GV2]); })} />
      </MemoryRouter>,
    );
    await screen.findByTestId("aq-pending");
    expect(calls).toBe(1);
    selectRow(1);
    openModal();
    fireEvent.click(inModal("aq-approve-confirm"));
    await waitFor(() => expect(calls, "source called again").toBe(2));
    await new Promise((r) => setTimeout(r, 30));
    expect(calls, "exactly one re-read").toBe(2);
    expect(modalOpen(), "modal stays open").toBe(true);
    expect(inModal("aq-approve-row-FID-GV1").textContent, "results survive the re-read").toContain("Approved");
    fireEvent.click(inModal("aq-approve-close"));
    await waitFor(() => expect(modalOpen()).toBe(false));
  });

  it("a run where every row failed does not re-read the tile", async () => {
    mockApproveItem.mockRejectedValue(new QueueApiError(409, "already_decided"));
    let calls = 0;
    render(
      <MemoryRouter>
        <FleetIntelligenceOverview sources={sourcesFrom(async () => { calls++; return makeResult([GV1]); })} />
      </MemoryRouter>,
    );
    await screen.findByTestId("aq-pending");
    selectRow(1);
    openModal();
    fireEvent.click(inModal("aq-approve-confirm"));
    await waitFor(() => inModal("aq-approve-retry"));
    await new Promise((r) => setTimeout(r, 30));
    expect(calls).toBe(1);
  });
});

// ─── Item 6 / 7: VIN and Fleet columns, Recommendation href ──────────────────

describe("item 6: VIN column, fleet from the picker's list, Recommendation href", () => {
  it("VIN column shows the VIN, or '—' without one", async () => {
    await rendered([GV1, NOVIN]);
    expect(cellText(1, "VIN")).toBe("VIN-001");
    expect(cellText(2, "VIN")).toBe("—");
  });

  it("fleet line: the picker's name, else the id, else '—' (never the source's `fleet` text)", async () => {
    const unknownFleet = makeApprItem("FID-UNK", "VIN-099", "UNKNOWN-FLEET", null);
    await rendered([GV1, unknownFleet, NOVIN]); // all Critical: input order
    expect(cellText(1, "Fleet and agent")).toContain("Acme Fleet");
    expect(cellText(2, "Fleet and agent")).toContain("UNKNOWN-FLEET");
    expect(cellText(3, "Fleet and agent").startsWith("—"), cellText(3, "Fleet and agent")).toBe(true);
    for (const r of [1, 2, 3]) expect(cellText(r, "Fleet and agent")).not.toContain("stale-fleet-name");
  });

  it("a fleet list that failed to load shows the fleet id", async () => {
    fleetCtx.fleetList = { status: "failed" };
    try {
      await rendered([GV1]);
      expect(cellText(1, "Fleet and agent")).toContain("FLEET-1");
    } finally {
      fleetCtx.fleetList = { status: "loaded", fleets: [{ id: "FLEET-1", name: "Acme Fleet" }, { id: "FLEET-2", name: "Beta Fleet" }] };
    }
  });

  it("Recommendation href carries the VIN: &vin= on a route with a query, ?vin= otherwise, unchanged without one", async () => {
    const costWithVin = { ...makeNonApprItem("FID-CV"), vin: "VIN-C 1/2" } as unknown as QueueItem;
    await rendered([GV1, NOVIN, costWithVin]);
    const href = (name: RegExp) => screen.getByRole("link", { name }).getAttribute("href");
    expect(href(/Recommendation FID-GV1/)).toBe("/alerts/maintenance?tab=recommendations&vin=VIN-001");
    expect(href(/Recommendation FID-NOVIN/)).toBe("/alerts/maintenance?tab=recommendations");
    expect(href(/Cost recommendation FID-CV/)).toBe("/fleet-costs/actions?vin=VIN-C%201%2F2");
  });
});

// ─── Architect additions after stage 2 (2026-10-30): A4b, stale selection, run guards ──

describe("additions: shared-prefix disclosures, stale selection, one run at a time", () => {
  it("two disclosures sharing a long prefix both appear (no prefix de-duplication)", async () => {
    const longer = DISC_A + "Second sentence only on this one.";
    await rendered([GV1, makeApprItem("FID-PX", "VIN-PX", "FLEET-1", longer)]);
    selectRow(1);
    selectRow(2);
    openModal();
    const texts = Array.from(modalEl()!.querySelectorAll('[data-testid="aq-approve-disclosure"]')).map((el) => el.textContent);
    expect(texts).toEqual([DISC_A, longer]);
  });

  it("a selected row that is gone after the re-read no longer counts", async () => {
    mockApproveItem.mockImplementation(async (id: string) => {
      if (id === "FID-BFS") throw new QueueApiError(500, "system_error");
      return OK;
    });
    let calls = 0;
    render(
      <MemoryRouter>
        <FleetIntelligenceOverview
          sources={sourcesFrom(async () => { calls++; return makeResult(calls === 1 ? [GV1, BFS, GV2] : [GV2]); })}
        />
      </MemoryRouter>,
    );
    await screen.findByTestId("aq-pending");
    selectRow(1);
    selectRow(2);
    openModal();
    fireEvent.click(inModal("aq-approve-confirm"));
    await waitFor(() => expect(calls).toBe(2));
    await waitFor(() => expect(screen.getByTestId("aq-approve-selected").textContent).toContain("Approve selected (0)"));
    expect(screen.getByTestId("aq-approve-selected")).toBeDisabled();
  });

  it("a double click on Approve starts one run; Cancel and Close are disabled while it runs", async () => {
    const holds: Array<() => void> = [];
    mockApproveItem.mockImplementation(() => new Promise((resolve) => holds.push(() => resolve(OK))));
    await rendered([GV1, GV2]);
    selectRow(1);
    selectRow(2);
    openModal();
    const confirm = inModal("aq-approve-confirm");
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    await waitFor(() => expect(mockApproveItem).toHaveBeenCalledTimes(2));
    await new Promise((r) => setTimeout(r, 30));
    expect(mockApproveItem).toHaveBeenCalledTimes(2);
    expect(inModal("aq-approve-cancel")).toBeDisabled();
    await act(async () => {
      holds.splice(0).forEach((release) => release());
      await new Promise((r) => setTimeout(r, 10));
    });
    await waitFor(() => expect(inModal("aq-approve-close")).not.toBeDisabled());
    expect(mockApproveItem).toHaveBeenCalledTimes(2);
  });
});

// ─── Fix Group 1 F1.1 (review cycle 1 Critical): a 200 that AVX blocked is not "Approved" ──

describe("F1.1: the answer decides the row's outcome, not the HTTP status", () => {
  const BLOCKED_REASON = "Grounding a vehicle needs a fleet operator.";
  const blocked = { item: { findingId: "x", queueStatus: "blocked", statusReason: BLOCKED_REASON }, decision: { status: "declined" } };

  it("a blocked 200 shows 'Blocked: <reason>', offers Retry, and re-reads the tile (the item left the queue)", async () => {
    mockApproveItem.mockResolvedValue(blocked);
    let calls = 0;
    render(
      <MemoryRouter>
        <FleetIntelligenceOverview sources={sourcesFrom(async () => { calls++; return makeResult(calls === 1 ? [GV1, GV2] : [GV2]); })} />
      </MemoryRouter>,
    );
    await screen.findByTestId("aq-pending");
    selectRow(1);
    openModal();
    fireEvent.click(inModal("aq-approve-confirm"));
    await waitFor(() => expect(inModal("aq-approve-row-FID-GV1").textContent).toContain(`Blocked: ${BLOCKED_REASON}`));
    expect(inModal("aq-approve-row-FID-GV1").textContent).not.toContain("Approved");
    expect(inModal("aq-approve-retry").textContent).toContain("Retry failed (1)");
    // Review cycle 2: a blocked-only run must not leave the tile stale (the row still "Needs you", still counted).
    await waitFor(() => expect(calls, "re-read after a 200 that AVX decided").toBe(2));
    await waitFor(() => expect(screen.getByTestId("aq-approve-selected").textContent).toContain("Approve selected (0)"));
    expect(inModal("aq-approve-row-FID-GV1").textContent, "the modal keeps the result").toContain(BLOCKED_REASON);
  });

  it("a retried row shows Approving again, without its old error, until the new answer lands", async () => {
    let first = true;
    const holds: Array<() => void> = [];
    mockApproveItem.mockImplementation(async (id: string) => {
      if (first) { first = false; throw new QueueApiError(503, "service_unavailable"); }
      return new Promise((resolve) => holds.push(() => resolve(OK)));
    });
    await rendered([GV1]);
    selectRow(1);
    openModal();
    fireEvent.click(inModal("aq-approve-confirm"));
    const oldError = errorSentence("service_unavailable", 503);
    await waitFor(() => expect(inModal("aq-approve-row-FID-GV1").textContent).toContain(oldError));
    fireEvent.click(inModal("aq-approve-retry"));
    await waitFor(() => expect(inModal("aq-approve-row-FID-GV1").textContent).toContain("Approving"));
    expect(inModal("aq-approve-row-FID-GV1").textContent).not.toContain(oldError);
    await act(async () => {
      holds.splice(0).forEach((release) => release());
      await new Promise((r) => setTimeout(r, 10));
    });
    await waitFor(() => expect(inModal("aq-approve-row-FID-GV1").textContent).toContain("Approved"));
  });

  it("approved and blocked in one run: only the approved row reads Approved and leaves the selection", async () => {
    mockApproveItem.mockImplementation(async (id: string) => (id === "FID-GV2" ? blocked : OK));
    await rendered([GV1, GV2]);
    selectRow(1);
    selectRow(2);
    openModal();
    fireEvent.click(inModal("aq-approve-confirm"));
    await waitFor(() => expect(inModal("aq-approve-row-FID-GV2").textContent).toContain(BLOCKED_REASON));
    expect(inModal("aq-approve-row-FID-GV1").textContent).toContain("Approved");
    await waitFor(() => {
      const sel = selectedTexts();
      expect(sel.some((t) => t.includes("Recommendation FID-GV2"))).toBe(true);
      expect(sel.some((t) => t.includes("Recommendation FID-GV1"))).toBe(false);
    });
  });

  it("each row shows its result as soon as it lands, before the rest of the run ends", async () => {
    const holds: Array<() => void> = [];
    mockApproveItem.mockImplementation((id: string) =>
      id === "FID-GV1" ? Promise.resolve(OK) : new Promise((resolve) => holds.push(() => resolve(OK))));
    const six = ["01", "02", "03", "04", "05"].map((n) => makeApprItem(`FID-W${n}`, `VIN-W${n}`, "FLEET-1", null));
    await rendered([GV1, ...six]);
    for (let n = 1; n <= 6; n++) selectRow(n);
    openModal();
    fireEvent.click(inModal("aq-approve-confirm"));
    // GV1 is in the first batch with three held calls: its result shows while they are still held.
    await waitFor(() => expect(inModal("aq-approve-row-FID-GV1").textContent).toContain("Approved"));
    expect(inModal("aq-approve-row-FID-W01").textContent).toContain("Approving");
    expect(inModal("aq-approve-row-FID-W05").textContent, "not started yet").not.toContain("Approving");
    for (let i = 0; i < 20 && (holds.length > 0 || mockApproveItem.mock.calls.length < 6); i++) {
      await act(async () => {
        holds.splice(0).forEach((release) => release());
        await new Promise((r) => setTimeout(r, 10));
      });
    }
    await waitFor(() => expect(inModal("aq-approve-row-FID-W05").textContent).toContain("Approved"));
  });
});
