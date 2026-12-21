// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// FC5 tests for C2 cycle 3 warnings + suggestions.
// Spec: decisions.md 2026-10-29 ~12:15Z items 1-6 and 8.
// Probes P3a-P3g, P3j-P3l from review-cms-c2-cycle3.md become committed tests here.
//
// Reviewer probes copied from:
//   /tmp/rv-c2c3-9db6751e5/.../probe3.review.test.tsx  (P3a-P3i)
//   /tmp/rv-c2c3-9db6751e5/.../probe3b.review.test.tsx (P3j-P3l)
//
// RED (fail before FC5 fix on d543e4a7a):
//   P3a, P3b, w1-completion  — W1: decisions keyed; key change drops in-flight
//   P3c                      — W2: updatedItems cleared at fetch start
//   P3d                      — W3: nonPagedFallback (bool) blocks fleet re-fetch
//   P3l                      — Suggestion: cursor stack not truncated on page-1 re-read
//   fh-visibility-threshold  — Suggestion: FleetHealthGroupCard < 2 threshold drops last running member

import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import { within } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

// ─── Module mocks ─────────────────────────────────────────────────────────────

vi.mock("./actionQueueApi", () => ({
  fetchQueue: vi.fn(),
  approveItem: vi.fn(),
  declineItem: vi.fn(),
  NO_REASON: "AVX did not record a reason.",
  STALLED_REASON:
    "AVX recorded this approval, but the system it was sent to never reported back.",
  QueueApiError: class QueueApiError extends Error {
    constructor(
      readonly status: number,
      readonly code: string,
      readonly body: Record<string, unknown> = {},
    ) {
      super(code);
    }
  },
}));

const mockSetSelectedFleetId = vi.fn();
vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-A", setSelectedFleetId: mockSetSelectedFleetId })),
}));

vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({
    isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
  })),
}));

vi.mock("../../tco/AutoApprovalRules", () => ({
  default: () => <div data-testid="rules-stub" />,
}));

const dealerOptionsMock = vi.fn((_enabled?: boolean) => ({
  options: [
    { value: "DLR-METRO-01", label: "Metro Toyota" },
    { value: "DLR-CITY-02", label: "City Subaru" },
  ],
  status: "ready" as const,
  error: undefined as string | undefined,
}));

vi.mock("../../../hooks/useDealerOptions", () => ({
  useDealerOptions: (enabled?: boolean) => dealerOptionsMock(enabled),
  dealerPlaceholder: () => "Choose a service centre…",
}));

// ─── Imports after mocks ──────────────────────────────────────────────────────

import { approveItem, declineItem, fetchQueue, QueueApiError } from "./actionQueueApi";
import { useUserRole } from "../../../auth/useUserRole";
import { useFleetFilter } from "../../fleet-filter/FleetFilter";
import ActionQueuePanel from "./ActionQueuePanel";
import type { QueueItem, QueueResponse } from "./actionQueueApi";

// ─── Shared fixtures ──────────────────────────────────────────────────────────

function makeItem(overrides: Partial<QueueItem> = {}): QueueItem {
  return {
    findingId: "AVX-FIND-001",
    agentId: "agent-fi-cost",
    findingKind: "fleet.cost.anomaly",
    feature: "cost",
    severity: "attention",
    confidence: "high",
    headline: "Cost anomaly on VIN-001",
    detail: null,
    computedAt: "2026-10-03T02:00:00Z",
    expiresAt: null,
    agentVersion: "0.1.0",
    vin: "VIN-001",
    location: null,
    recommendedAction: {
      actionKind: "acknowledge_only",
      targetSystem: "fleet-ops",
      parameters: {},
      estimatedValueUsd: null,
      estimatedValueBasis: null,
    },
    informational: false,
    autoApprovable: false,
    operatorRequiredReason: null,
    disclosureTxt: null,
    evidence: [],
    evidenceTotal: 0,
    queueStatus: "pending",
    statusReason: null,
    errorStatus: null,
    decision: null,
    ...overrides,
  };
}

function makePagedResponse(
  items: QueueItem[],
  opts: { nextCursor?: string | null; itemsTotal?: number; groups?: unknown[] | null } = {},
): QueueResponse {
  const extra = {
    view: "page",
    nextCursor: opts.nextCursor ?? null,
    itemsTotal: opts.itemsTotal ?? items.length,
    groups: opts.groups ?? [],
  };
  return {
    queueState: "data",
    checkedAt: "2026-10-28T17:00:00Z",
    asOf: "2026-10-28T16:59:00Z",
    fleetsChecked: 1,
    items,
    summary: { total: opts.itemsTotal ?? items.length, awaitingDecision: 1, informational: 0, byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null },
    activity: [],
    activityTotal: 0,
    agents: [],
    neverRan: [],
    ...(extra as Record<string, unknown>),
  } as unknown as QueueResponse;
}

function fullResp(items: QueueItem[]): QueueResponse {
  return {
    queueState: "data", checkedAt: "2026-10-28T17:00:00Z", asOf: "2026-10-28T16:59:00Z", fleetsChecked: 1,
    items,
    summary: { total: items.length, awaitingDecision: 1, informational: 0, byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null },
    activity: [], activityTotal: 0, agents: [], neverRan: [],
  };
}

function tenItems(): QueueItem[] {
  return Array.from({ length: 10 }, (_, i) =>
    makeItem({ findingId: `FIND-${String(i).padStart(3, "0")}`, headline: `Item ${i}`, vin: `VIN-${i}` }),
  );
}

function recallGroup(id: string, members: Array<{ f: string; vin: string; item?: string }>) {
  const vins: string[] = [];
  for (const m of members) if (!vins.includes(m.vin)) vins.push(m.vin);
  return {
    groupType: "recall_booking",
    campaignId: id,
    dealerId: "DLR-METRO-01",
    vehicleCount: vins.length,
    vins,
    memberIds: members.map((m) => m.f),
    members: members.map((m) => ({ findingId: m.f, vin: m.vin, headline: `h ${m.f}`, item: m.item ?? "I" })),
    disclosureTxt: [],
  };
}

function fhGroup(ids: string[]) {
  return {
    groupType: "fleet_health",
    key: "P0128\0loc-a\0book_fleet_service",
    count: ids.length,
    memberIds: ids,
    members: ids.map((f, i) => ({ findingId: f, vin: `VFH-${i}`, headline: "FH at loc-a" })),
    disclosureTxt: ["STOP DRIVING"],
  };
}

/** Returns an array of resolver functions; approveItem stays pending until you call them. */
function pendingApprovals() {
  const resolvers: Array<() => void> = [];
  (approveItem as Mock).mockImplementation(
    (id: string) => new Promise((res) => resolvers.push(() => res({ decision: {}, item: makeItem({ findingId: id, queueStatus: "approved" as const }) }))),
  );
  return resolvers;
}

async function pickStatus(value: string) {
  const sel = createWrapper(document.body).findSelect('[data-testid="queue-status-filter"]')!;
  await act(async () => sel.openDropdown());
  await act(async () => sel.selectOptionByValue(value));
}

const resetMocks = () => {
  vi.clearAllMocks();
  (fetchQueue as Mock).mockReset();
  (approveItem as Mock).mockReset();
  (declineItem as Mock).mockReset();
  (useFleetFilter as Mock).mockReturnValue({ selectedFleetId: "FLEET-A", setSelectedFleetId: mockSetSelectedFleetId });
  (useUserRole as Mock).mockReturnValue({ isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true });
  dealerOptionsMock.mockReturnValue({
    options: [{ value: "DLR-METRO-01", label: "Metro Toyota" }],
    status: "ready" as const,
    error: undefined as string | undefined,
  });
};

// ─── W1: One decisions map for the panel's lifetime ───────────────────────────
// Probes P3a (recall) and P3b (fleet-health) from review-cms-c2-cycle3.md.
// Additional: W1-completion (completion under new key is still visible).
// RED before fix: decisions are keyed; a key change drops in-flight decisions.

describe("FC5 W1 — decisions survive a query-key change", () => {
  beforeEach(resetMocks);

  it("P3a recall: a run in flight keeps approve disabled after a Status change (new key), no second submit", async () => {
    const g = recallGroup("MRD-X", [{ f: "X1", vin: "VX1" }, { f: "X2", vin: "VX2" }]);
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse(tenItems(), { nextCursor: null, groups: [g], itemsTotal: 10 }));
    const resolvers = pendingApprovals();
    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByTestId("recall-group-approve-btn"));
    fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    expect((screen.getByTestId("recall-group-approve-btn") as HTMLButtonElement).disabled).toBe(true);
    await pickStatus("pending");
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("recall-group-MRD-X-DLR-METRO-01");
    const btn = screen.getByTestId("recall-group-approve-btn") as HTMLButtonElement;
    const disabledAfterKeyChange = btn.disabled;
    if (!btn.disabled) {
      fireEvent.click(btn);
      fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
      await new Promise((r) => setTimeout(r, 50));
    }
    const calls = (approveItem as Mock).mock.calls.map((c) => c[0]);
    await act(async () => { resolvers.splice(0).forEach((r) => r()); });
    expect({ disabledAfterKeyChange, calls }).toEqual({ disabledAfterKeyChange: true, calls: ["X1", "X2"] });
  });

  it("P3b fleet-health: a run in flight keeps approve disabled after a VIN search (new key)", async () => {
    const g = fhGroup(["H1", "H2", "H3"]);
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse(tenItems(), { nextCursor: null, groups: [g], itemsTotal: 10 }));
    const resolvers = pendingApprovals();
    render(<ActionQueuePanel features={["health"]} />);
    fireEvent.click(await screen.findByTestId("fh-group-approve-btn"));
    // All members start together (4 at a time, user 2026-10-29), so the run has begun once every one was sent.
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(3));
    const input = screen.getByTestId("queue-vin-filter").querySelector("input")!;
    fireEvent.change(input, { target: { value: "VFH" } });
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2), { timeout: 2000 });
    await screen.findByTestId("fh-group-card");
    const btn = screen.getByTestId("fh-group-approve-btn") as HTMLButtonElement;
    const disabledAfterKeyChange = btn.disabled;
    if (!btn.disabled) { fireEvent.click(btn); await new Promise((r) => setTimeout(r, 20)); }
    const calls = (approveItem as Mock).mock.calls.map((c) => c[0]);
    for (let i = 0; i < 6; i++) { await act(async () => { resolvers.splice(0).forEach((r) => r()); }); }
    expect({ disabledAfterKeyChange, calls }).toEqual({ disabledAfterKeyChange: true, calls: ["H1", "H2", "H3"] });
  });

  it("W1-completion: completions that land while a new-key page-1 is loading are shown under the new key", async () => {
    // Completions fire BEFORE the new-key page-1 answer arrives.
    // Current code: callbacks write to prev.key (old key) → new key reads empty → card stays.
    // Fixed code: flat map → completions always visible → card disappears.
    let resolveNewKeyPage1!: (r: QueueResponse) => void;
    const g = recallGroup("MRD-W1", [{ f: "W1", vin: "VW1" }, { f: "W2", vin: "VW2" }]);
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse([], { groups: [g], itemsTotal: 0 }))
      .mockReturnValueOnce(new Promise<QueueResponse>((res) => { resolveNewKeyPage1 = res; }));
    const resolvers = pendingApprovals();
    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByTestId("recall-group-approve-btn"));
    fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    // Change key (status filter); the new page-1 fetch is held.
    await pickStatus("pending");
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    // Release both approvals while the new page-1 answer is still pending.
    await act(async () => { resolvers.splice(0).forEach((r) => r()); });
    // Now release the new-key page-1 answer.
    await act(async () => { resolveNewKeyPage1(makePagedResponse([], { groups: [g], itemsTotal: 0 })); });
    // After the page-1 answer: both W1 and W2 are done → card must disappear.
    await waitFor(() => expect(screen.queryByTestId("recall-group-MRD-W1-DLR-METRO-01")).toBeNull());
  });
});

// ─── W2: In-place row results survive page fetches ────────────────────────────
// Probe P3c from review-cms-c2-cycle3.md.
// Additional: W2-during-fetch, page-turn-loading (user 2026-10-29: rows cleared on a page turn).
// RED before FC5: setUpdatedItems(new Map()) cleared in-place results at fetch start.

describe("FC5 W2 — in-place results survive page fetches", () => {
  beforeEach(resetMocks);

  // User, 2026-10-29: a page turn clears the rows and shows the Table's own loading state
  // (replacing cycle 3 W2's "Loading page N…" line above the table). In-place results are
  // kept in updatedItems, so a decided row is still decided when its page comes back.

  it("P3c a row decided on page 1 is still decided when page 1 comes back with the server's older read", async () => {
    let resolveP2!: (r: QueueResponse) => void;
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 20 }))
      .mockReturnValueOnce(new Promise<QueueResponse>((r) => { resolveP2 = r; }))
      // Page 1 again: the read predates the decision, so FIND-000 is still pending.
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 20 }));
    (approveItem as Mock).mockImplementation(async (id: string) => ({ decision: {}, item: makeItem({ findingId: id, headline: "Item 0", vin: "VIN-0", queueStatus: "approved" as const }) }));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-FIND-000");
    const row = () => screen.getByTestId("headline-FIND-000").closest("tr")!;
    fireEvent.click(within(row()).getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(within(row()).queryByRole("button", { name: "Approve" })).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await act(async () => { resolveP2(makePagedResponse(tenItems().map((i) => ({ ...i, findingId: `P2-${i.findingId}` })), { nextCursor: null, itemsTotal: 20 })); });
    await screen.findByTestId("headline-P2-FIND-000");
    fireEvent.click(screen.getByRole("button", { name: /previous page/i }));
    await screen.findByTestId("headline-FIND-000");
    expect(fetchQueue).toHaveBeenCalledTimes(3);
    expect(within(row()).queryByText("Approved")).not.toBeNull();
    expect(within(row()).queryByRole("button", { name: "Approve" })).toBeNull();
    expect(within(row()).queryByText("Waiting for a decision")).toBeNull();
  });

  it("W2-during-fetch: an approve still running when the page turns is shown decided when its page comes back", async () => {
    let resolveP2!: (r: QueueResponse) => void;
    let resolveApprove!: (v: unknown) => void;
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 20 }))
      .mockReturnValueOnce(new Promise<QueueResponse>((r) => { resolveP2 = r; }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 20 }));
    (approveItem as Mock).mockReturnValueOnce(new Promise((r) => { resolveApprove = r; }));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-FIND-001");
    const row = () => screen.getByTestId("headline-FIND-001").closest("tr")!;
    fireEvent.click(within(row()).getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    // The approve completes while page 2 is loading (its row isn't on screen).
    await act(async () => { resolveApprove({ decision: {}, item: makeItem({ findingId: "FIND-001", headline: "Item 1", vin: "VIN-1", queueStatus: "approved" as const }) }); });
    await act(async () => { resolveP2(makePagedResponse(tenItems().map((i) => ({ ...i, findingId: `P2-${i.findingId}` })), { nextCursor: null, itemsTotal: 20 })); });
    await screen.findByTestId("headline-P2-FIND-001");
    fireEvent.click(screen.getByRole("button", { name: /previous page/i }));
    await screen.findByTestId("headline-FIND-001");
    expect(within(row()).queryByText("Approved")).not.toBeNull();
    expect(within(row()).queryByRole("button", { name: "Approve" })).toBeNull();
  });

  it("page-turn-loading: a page turn clears the rows and shows the Table's loading state; filters and page control stay", async () => {
    let resolveP2!: (r: QueueResponse) => void;
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 20 }))
      .mockReturnValueOnce(new Promise<QueueResponse>((r) => { resolveP2 = r; }));
    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-FIND-000");
    const table = () => createWrapper(container).findTable()!;
    expect(table().findLoadingText()).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    // Rows cleared; the Table's own loading text names the page.
    await waitFor(() => expect(table().findLoadingText()?.getElement().textContent).toBe("Loading page 2"));
    expect(screen.queryByTestId("headline-FIND-000")).toBeNull();
    expect(table().findRows()).toHaveLength(0);
    // No separate notice above the table any more.
    expect(screen.queryByTestId("queue-page-loading")).toBeNull();
    expect(screen.queryByText(/Loading page 2…/)).toBeNull();
    // The filters and the page control stay in place.
    expect(screen.getByTestId("queue-status-filter")).not.toBeNull();
    expect(screen.getByTestId("queue-vin-filter")).not.toBeNull();
    expect(table().findPagination()).not.toBeNull();
    expect(screen.getByRole("button", { name: /next page/i })).not.toBeNull();
    await act(async () => { resolveP2(makePagedResponse(tenItems().map((i) => ({ ...i, findingId: `P2-${i.findingId}` })), { nextCursor: null, itemsTotal: 20 })); });
    await screen.findByTestId("headline-P2-FIND-000");
    expect(table().findLoadingText()).toBeNull();
    expect(table().findRows()).toHaveLength(10);
  });
});

// ─── W3: Fallback belongs to a fleet and feature set ─────────────────────────
// Probes P3d, P3e from review-cms-c2-cycle3.md.
// RED before fix: nonPagedFallback is a boolean; fleet change doesn't clear it.

describe("FC5 W3 — nonPagedFallback belongs to fleet+features, not panel lifetime", () => {
  beforeEach(resetMocks);

  it("P3d after a 200 answer without view=page, a fleet change re-reads the queue", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(fullResp([makeItem({ findingId: "A-1", headline: "Fleet A item" })]))
      .mockResolvedValueOnce(fullResp([makeItem({ findingId: "B-1", headline: "Fleet B item" })]));
    const { rerender } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Fleet A item");
    (useFleetFilter as Mock).mockReturnValue({ selectedFleetId: "FLEET-B", setSelectedFleetId: mockSetSelectedFleetId });
    rerender(<ActionQueuePanel features={["cost"]} />);
    await new Promise((r) => setTimeout(r, 200));
    expect({ calls: (fetchQueue as Mock).mock.calls.length, showsA: !!screen.queryByText("Fleet A item") })
      .toEqual({ calls: 2, showsA: false });
  });

  it("P3e after the invalid_filter fallback: Status filters locally with no fetch; a fleet change fetches view=full", async () => {
    const pend = makeItem({ findingId: "FP", headline: "Pending one", vin: "VIN-P" });
    const exe = makeItem({ findingId: "FE", headline: "Executed one", vin: "VIN-E", queueStatus: "executed" as const });
    (fetchQueue as Mock)
      .mockRejectedValueOnce(new QueueApiError(400, "invalid_filter"))
      .mockResolvedValue(fullResp([pend, exe]));
    const { rerender } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Pending one");
    await screen.findByText("Executed one");
    await pickStatus("executed");
    await new Promise((r) => setTimeout(r, 50));
    const afterStatus = { calls: (fetchQueue as Mock).mock.calls.length, pending: !!screen.queryByText("Pending one"), executed: !!screen.queryByText("Executed one") };
    const input = screen.getByTestId("queue-vin-filter").querySelector("input")!;
    fireEvent.change(input, { target: { value: "VIN-E" } });
    await new Promise((r) => setTimeout(r, 600));
    const afterVin = (fetchQueue as Mock).mock.calls.length;
    (useFleetFilter as Mock).mockReturnValue({ selectedFleetId: "FLEET-B", setSelectedFleetId: mockSetSelectedFleetId });
    rerender(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    const third = (fetchQueue as Mock).mock.calls[2][0] as Record<string, unknown>;
    expect({ afterStatus, afterVin, thirdView: third.view ?? null, thirdFleet: third.fleetId })
      .toEqual({ afterStatus: { calls: 2, pending: false, executed: true }, afterVin: 2, thirdView: null, thirdFleet: "FLEET-B" });
  });
});

// ─── W4: Tests for rewritten group decision paths ────────────────────────────
// P3g (retry), fh-decline-retry (M6), m7-page1-during-run, m8-move-pair-paged.
// P3g, M6, M7, M8 pass on tip (logic correct); tests pin the mutations.

describe("FC5 W4 — group decision path mutations caught", () => {
  beforeEach(resetMocks);

  it("fh-group-concurrency: a fleet-health group approves 4 members at a time, not one by one (user, 2026-10-29: slow approve)", async () => {
    const ids = ["C1", "C2", "C3", "C4", "C5", "C6"];
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse([], { groups: [fhGroup(ids)], itemsTotal: 0 }));
    const held = new Map<string, (v: unknown) => void>();
    (approveItem as Mock).mockImplementation((id: string) => new Promise((r) => { held.set(id, r); }));
    render(<ActionQueuePanel features={["health"]} />);
    fireEvent.click(await screen.findByTestId("fh-group-approve-btn"));
    // The first four are in flight together; the fifth waits for them.
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(4));
    await new Promise((r) => setTimeout(r, 20));
    expect((approveItem as Mock).mock.calls.map((c) => c[0])).toEqual(["C1", "C2", "C3", "C4"]);
    await act(async () => {
      for (const id of ["C1", "C2", "C3", "C4"]) held.get(id)!({ decision: {}, item: makeItem({ findingId: id, queueStatus: "approved" as const }) });
    });
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(6));
    await act(async () => {
      for (const id of ["C5", "C6"]) held.get(id)!({ decision: {}, item: makeItem({ findingId: id, queueStatus: "approved" as const }) });
    });
    await waitFor(() => expect(screen.queryByTestId("fh-group-card")).toBeNull());
    expect((approveItem as Mock).mock.calls.map((c) => c[0])).toEqual(ids);
  });

  it("P3g fleet-health retry sends only the failed member; card closes after success", async () => {
    const g = fhGroup(["F1", "F2", "F3"]);
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse([], { groups: [g], itemsTotal: 0 }));
    let fail = true;
    (approveItem as Mock).mockImplementation(async (id: string) => {
      if (id === "F2" && fail) throw new QueueApiError(503, "avx_error");
      return { decision: {}, item: makeItem({ findingId: id, queueStatus: "approved" as const }) };
    });
    render(<ActionQueuePanel features={["health"]} />);
    fireEvent.click(await screen.findByTestId("fh-group-approve-btn"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(3));
    await waitFor(() => expect((screen.getByTestId("fh-group-approve-btn") as HTMLButtonElement).disabled).toBe(false));
    fail = false;
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(4));
    await new Promise((r) => setTimeout(r, 20));
    expect((approveItem as Mock).mock.calls.map((c) => c[0])).toEqual(["F1", "F2", "F3", "F2"]);
    await waitFor(() => expect(screen.queryByTestId("fh-group-card")).toBeNull());
  });

  it("M6 fleet-health decline retry sends only the failed member; card closes after success", async () => {
    const g = fhGroup(["D1", "D2", "D3"]);
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse([], { groups: [g], itemsTotal: 0 }));
    let fail = true;
    (declineItem as Mock).mockImplementation(async (id: string) => {
      if (id === "D2" && fail) throw new QueueApiError(503, "avx_error");
      return { decision: {}, item: makeItem({ findingId: id, queueStatus: "rejected" as const }) };
    });
    render(<ActionQueuePanel features={["health"]} />);
    fireEvent.click(await screen.findByTestId("fh-group-decline-btn"));
    fireEvent.click(await screen.findByTestId("fh-group-decline-confirm"));
    await waitFor(() => expect(declineItem).toHaveBeenCalledTimes(3));
    await waitFor(() => expect((screen.getByTestId("fh-group-decline-btn") as HTMLButtonElement | null) || (screen.queryByTestId("fh-group-approve-btn") as HTMLButtonElement | null))
      .not.toBeNull(), { timeout: 3000 });
    fail = false;
    fireEvent.click(screen.getByTestId("fh-group-decline-btn"));
    fireEvent.click(await screen.findByTestId("fh-group-decline-confirm"));
    await waitFor(() => expect(declineItem).toHaveBeenCalledTimes(4));
    await new Promise((r) => setTimeout(r, 20));
    expect((declineItem as Mock).mock.calls.map((c) => c[0])).toEqual(["D1", "D2", "D3", "D2"]);
    await waitFor(() => expect(screen.queryByTestId("fh-group-card")).toBeNull());
  });

  it("M7 going back to page 1 during a run keeps the running decisions", async () => {
    // 2-page setup; fleet-health group visible on both pages (serverGroups from page 1).
    // Navigate to page 2, start approve, navigate back to page 1 → decisions survive.
    const g = fhGroup(["G1", "G2", "G3"]);
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse(tenItems(), { nextCursor: "c2", groups: [g], itemsTotal: 20 }));
    const resolvers = pendingApprovals();
    render(<ActionQueuePanel features={["health"]} />);
    await screen.findByTestId("fh-group-card");
    // Navigate to page 2.
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("fh-group-card");
    // Start approve on the group (still visible from serverGroups).
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    // All members start together (4 at a time, user 2026-10-29), so the run has begun once every one was sent.
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(3));
    expect((screen.getByTestId("fh-group-approve-btn") as HTMLButtonElement).disabled).toBe(true);
    // Navigate back to page 1 (same key, triggers page-1 fetch).
    fireEvent.click(screen.getByRole("button", { name: "Page 1" }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    await new Promise((r) => setTimeout(r, 20));
    // Approve button must still be disabled (running state survived the page-1 answer).
    const btnAfterP1 = screen.getByTestId("fh-group-approve-btn") as HTMLButtonElement;
    await act(async () => { resolvers.splice(0).forEach((r) => r()); });
    expect(btnAfterP1.disabled).toBe(true);
  });

  it("M8 paged move-pair: a decided member's Approve and Decline stay off", async () => {    // move_pair group with two members; approve one; verify its buttons are gone.
    const mpGroup = {
      groupType: "move_pair",
      key: "LOC-A\0LOC-B",
      count: 2,
      memberIds: ["MP1", "MP2"],
      members: [
        {
          findingId: "MP1",
          vin: "VMP1",
          headline: "Move week 42",
          computedAt: "2026-10-14T06:00:00Z",
          confidence: "high" as const,
          informational: false,
          location: { fromLocationId: "LOC-A", toLocationId: "LOC-B" },
          recommendedAction: {
            actionKind: "move_vehicles" as const,
            targetSystem: "cms",
            parameters: { vehicle_vins: ["VMP1"] },
            estimatedValueUsd: null,
            estimatedValueBasis: null,
          },
        },
        {
          findingId: "MP2",
          vin: "VMP2",
          headline: "Move week 43",
          computedAt: "2026-10-21T06:00:00Z",
          confidence: "high" as const,
          informational: false,
          location: { fromLocationId: "LOC-A", toLocationId: "LOC-B" },
          recommendedAction: {
            actionKind: "move_vehicles" as const,
            targetSystem: "cms",
            parameters: { vehicle_vins: ["VMP2"] },
            estimatedValueUsd: null,
            estimatedValueBasis: null,
          },
        },
      ],
      disclosureTxt: [],
    };
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse([], { groups: [mpGroup], itemsTotal: 0 }));
    (approveItem as Mock).mockResolvedValue({
      decision: {},
      item: makeItem({ findingId: "MP1", queueStatus: "approved" as const }),
    });
    render(<ActionQueuePanel features={["rebalancing"]} />);
    await screen.findByTestId("pair-approve-MP1");
    // Click Approve on MP1 (shows vehicle picker with all VINs ticked; confirm is "Approve").
    fireEvent.click(screen.getByTestId("pair-approve-MP1"));
    // Move vehicle picker appears.
    await screen.findByTestId("move-picker-confirm");
    fireEvent.click(screen.getByTestId("move-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(1));
    await new Promise((r) => setTimeout(r, 20));
    // MP1's approve button must be gone; MP2's must still be there.
    expect({
      mp1Approve: !!screen.queryByTestId("pair-approve-MP1"),
      mp2Approve: !!screen.queryByTestId("pair-approve-MP2"),
    }).toEqual({ mp1Approve: false, mp2Approve: true });
  });
});

// ─── W5: Status change on page 2 reads page 1 of the new query ───────────────
// Probe P3j from review-cms-c2-cycle3.md (probe3b.review.test.tsx).
// Passes on current tip; pins W2a mutant.

describe("FC5 W5 — filter change on page N lands on page 1 of the new query", () => {
  beforeEach(resetMocks);

  it("P3j a Status change on page 2 reads page 1 of the new query and stays on page 1", async () => {
    (fetchQueue as Mock).mockImplementation(async (q: { cursor?: string }) =>
      makePagedResponse(tenItems(), { nextCursor: q.cursor ? "c3" : "c2", itemsTotal: 30 }));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-FIND-000");
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await new Promise((r) => setTimeout(r, 20));
    await pickStatus("pending");
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    await new Promise((r) => setTimeout(r, 150));
    const calls = (fetchQueue as Mock).mock.calls.map((c) => ({ cursor: (c[0] as { cursor?: string }).cursor ?? null, status: (c[0] as { status?: string }).status }));
    expect({ calls, page1Current: screen.getByRole("button", { name: "Page 1" }).getAttribute("aria-current") })
      .toEqual({ calls: [{ cursor: null, status: "all" }, { cursor: "c2", status: "all" }, { cursor: null, status: "pending" }], page1Current: "true" });
  });
});

// ─── Suggestions ──────────────────────────────────────────────────────────────
// P3k: recall card stays while last member runs (passes — < 1 already in RecallServerGroupCard).
// fh-visibility-threshold: fleet-health card must stay while last member runs (RED — < 2 in FHGroupCard).
// P3l: cursor stack truncated on page-1 re-read (RED).
// P3f: endReached is sticky (passes — M1 caught).

describe("FC5 suggestions — visibility threshold, cursor stack, endReached", () => {
  beforeEach(resetMocks);

  it("P3k recall: the card stays shown, approve disabled, while the last single-member batch runs", async () => {
    const g = recallGroup("MRD-5", ["K1", "K2", "K3", "K4", "K5"].map((f) => ({ f, vin: `V${f}` })));
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse([], { groups: [g], itemsTotal: 0 }));
    const resolvers = pendingApprovals();
    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByTestId("recall-group-approve-btn"));
    fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(4));
    await act(async () => { resolvers.splice(0).forEach((r) => r()); });
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(5));
    const btn = screen.queryByTestId("recall-group-approve-btn") as HTMLButtonElement | null;
    const state = { card: !!screen.queryByTestId("recall-group-MRD-5-DLR-METRO-01"), disabled: btn ? btn.disabled : null,
      count: screen.queryByTestId("recall-group-vehicle-count")?.textContent ?? null };
    await act(async () => { resolvers.splice(0).forEach((r) => r()); });
    expect(state).toEqual({ card: true, disabled: true, count: "1 vehicle" });
  });

  it("fh-visibility-threshold: fleet-health card stays while the last single member is still running", async () => {
    // Scenario: 3 members — T1 and T3 succeed on first approve, T2 errors.
    // After first approve: T1=done, T2=errored, T3=done; card stays (hasErrors=true).
    // Retry starts: T2 transitions to "running" (T1/T3 skipped as done).
    // State: T1=done, T2=running, T3=done; pendingItems=[T2]; hasErrors=false.
    // Old threshold (< 2): 1 < 2 = true → return null → card disappears (BUG).
    // New threshold (< 1): 1 < 1 = false → card stays.
    const g = fhGroup(["T1", "T2", "T3"]);
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse([], { groups: [g], itemsTotal: 0 }));
    let retryResolver: (() => void) | null = null;
    let attempt = 0;
    (approveItem as Mock).mockImplementation(async (id: string) => {
      if (id === "T2") {
        attempt++;
        if (attempt === 1) throw new QueueApiError(503, "avx_error"); // first attempt errors
        // Retry: hold the promise until we've checked card visibility.
        return new Promise<{ decision: object; item: QueueItem }>((res) => {
          retryResolver = () => res({ decision: {}, item: makeItem({ findingId: id, queueStatus: "approved" as const }) });
        });
      }
      return { decision: {}, item: makeItem({ findingId: id, queueStatus: "approved" as const }) };
    });
    render(<ActionQueuePanel features={["health"]} />);
    // First approve: T1 ok, T2 errors, T3 ok (sequential, T3 runs after T2 errors).
    fireEvent.click(await screen.findByTestId("fh-group-approve-btn"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(3));
    await new Promise((r) => setTimeout(r, 20));
    // Card visible with T2 error.
    expect(screen.queryByTestId("fh-group-card")).not.toBeNull();
    // Retry: T2 transitions to "running" (onMemberRunning fires synchronously before approveItem awaits).
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(4));
    await new Promise((r) => setTimeout(r, 20));
    // T2 is running; T1 and T3 are done. pendingItems=[T2], hasErrors=false.
    // Old threshold (< 2): card disappears. New threshold (< 1): card stays.
    const cardVisible = !!screen.queryByTestId("fh-group-card");
    const approveDisabled = (screen.queryByTestId("fh-group-approve-btn") as HTMLButtonElement | null)?.disabled ?? null;
    // Clean up: resolve the T2 retry.
    await act(async () => { retryResolver?.(); });
    expect({ cardVisible, approveDisabled }).toEqual({ cardVisible: true, approveDisabled: true });
  });

  it("P3f after reaching the end and going back to page 1, the pagination isn't open-ended", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 30 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c3", itemsTotal: 30 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: null, itemsTotal: 30 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 30 }));
    const { container } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-FIND-000");
    const dotsShown = () => Array.from(container.querySelectorAll("li")).some((li) => li.textContent === "...");
    const beforeEnd = dotsShown();
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    await new Promise((r) => setTimeout(r, 20));
    fireEvent.click(screen.getByRole("button", { name: "Page 1" }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(4));
    await new Promise((r) => setTimeout(r, 20));
    expect({ beforeEnd, afterRoundTrip: dotsShown() }).toEqual({ beforeEnd: true, afterRoundTrip: false });
  });

  it("P3l when a same-key page-1 re-read says there is no next page, pages 2 and 3 aren't offered", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 30 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c3", itemsTotal: 30 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: null, itemsTotal: 30 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: null, itemsTotal: 10 }));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-FIND-000");
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    await new Promise((r) => setTimeout(r, 20));
    fireEvent.click(screen.getByRole("button", { name: "Page 1" }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(4));
    await new Promise((r) => setTimeout(r, 20));
    expect({ page2: !!screen.queryByRole("button", { name: "Page 2" }), page3: !!screen.queryByRole("button", { name: "Page 3" }),
      next: (screen.getByRole("button", { name: /next page/i }) as HTMLButtonElement).disabled })
      .toEqual({ page2: false, page3: false, next: true });
  });
});
