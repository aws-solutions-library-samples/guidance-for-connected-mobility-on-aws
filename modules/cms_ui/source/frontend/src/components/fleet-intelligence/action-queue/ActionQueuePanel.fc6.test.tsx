// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// FC6 tests (decisions.md 2026-10-29 ~13:30Z): the cycle 4 reviewer probes P4a, P4b, P4c, P4f, P4h, P4i
// from /tmp/rv-c2c4-b82225cb3/.../probe4.review.test.tsx, committed as tests.
// P4a/P4b/P4h/P4i pin FC5 W1; P4f pins the drop half of the W2 prune; P4c pins cycle 4 S1
// (keep an in-place result for a row absent from the answer). RED on b82225cb3: P4c only.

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

// ─── Reviewer cycle-4 probes (P4*) ────────────────────────────────────────────

function mpGroup() {
  const mk = (f: string, wk: string) => ({
    findingId: f, vin: `V${f}`, headline: `Move week ${wk}`, computedAt: "2026-10-14T06:00:00Z",
    confidence: "high" as const, informational: false,
    location: { fromLocationId: "LOC-A", toLocationId: "LOC-B" },
    recommendedAction: { actionKind: "move_vehicles" as const, targetSystem: "cms",
      parameters: { vehicle_vins: [`V${f}`] }, estimatedValueUsd: null, estimatedValueBasis: null },
  });
  return { groupType: "move_pair", key: "LOC-A\0LOC-B", count: 2, memberIds: ["MP1", "MP2"],
    members: [mk("MP1", "42"), mk("MP2", "43")], disclosureTxt: [] };
}

describe("FC6: cycle 4 probes as tests", () => {
  beforeEach(resetMocks);

  it("P4a move-pair: a run in flight keeps the pair's buttons off after a Status change, no second send", async () => {
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse([], { groups: [mpGroup()], itemsTotal: 0 }));
    const resolvers = pendingApprovals();
    render(<ActionQueuePanel features={["rebalancing"]} />);
    fireEvent.click(await screen.findByTestId("pair-approve-MP1"));
    fireEvent.click(await screen.findByTestId("move-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(1));
    await pickStatus("pending");
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("pair-approve-MP1");
    await new Promise((r) => setTimeout(r, 20));
    const b1 = screen.getByTestId("pair-approve-MP1") as HTMLButtonElement;
    const b2 = screen.getByTestId("pair-approve-MP2") as HTMLButtonElement;
    const state = { mp1Disabled: b1.disabled, mp2Disabled: b2.disabled };
    if (!b1.disabled) {
      fireEvent.click(b1);
      const c = await screen.findByTestId("move-picker-confirm");
      fireEvent.click(c);
      await new Promise((r) => setTimeout(r, 20));
    }
    const calls = (approveItem as Mock).mock.calls.map((c) => c[0]);
    await act(async () => { resolvers.splice(0).forEach((r) => r()); });
    expect({ ...state, calls }).toEqual({ mp1Disabled: true, mp2Disabled: true, calls: ["MP1"] });
  });

  it("P4b move-pair: a member's error is still shown after a Status change", async () => {
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse([], { groups: [mpGroup()], itemsTotal: 0 }));
    (approveItem as Mock).mockRejectedValue(new QueueApiError(503, "avx_error"));
    render(<ActionQueuePanel features={["rebalancing"]} />);
    fireEvent.click(await screen.findByTestId("pair-approve-MP1"));
    fireEvent.click(await screen.findByTestId("move-picker-confirm"));
    await screen.findByTestId("pair-err-MP1");
    await pickStatus("pending");
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("pair-approve-MP1");
    await new Promise((r) => setTimeout(r, 20));
    expect(!!screen.queryByTestId("pair-err-MP1")).toBe(true);
  });

  it("P4c a row decided on page 1 still reads as decided when page 1 is read again and the read lags", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 20 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems().map((i) => ({ ...i, findingId: `P2-${i.findingId}`, headline: `P2 ${i.headline}` })), { nextCursor: null, itemsTotal: 20 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 20 }));
    (approveItem as Mock).mockImplementation(async (id: string) => ({ decision: {}, item: makeItem({ findingId: id, headline: "Item 0", vin: "VIN-0", queueStatus: "approved" as const }) }));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-FIND-000");
    const row = () => screen.getByTestId("headline-FIND-000").closest("tr")!;
    fireEvent.click(within(row()).getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(within(row()).queryByRole("button", { name: "Approve" })).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await screen.findByTestId("headline-P2-FIND-000");
    fireEvent.click(screen.getByRole("button", { name: "Page 1" }));
    await screen.findByTestId("headline-FIND-000");
    await new Promise((r) => setTimeout(r, 20));
    expect({ approveShown: !!within(row()).queryByRole("button", { name: "Approve" }) }).toEqual({ approveShown: false });
  });

  it("P4f the server's newer copy wins over an in-place result when the row is read again", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: null, itemsTotal: 10 }))
      .mockResolvedValueOnce(makePagedResponse([makeItem({ findingId: "FIND-000", headline: "Item 0", vin: "VIN-0", queueStatus: "executed" as const })], { nextCursor: null, itemsTotal: 1 }));
    (approveItem as Mock).mockImplementation(async (id: string) => ({ decision: {}, item: makeItem({ findingId: id, headline: "Item 0", vin: "VIN-0", queueStatus: "approved" as const }) }));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-FIND-000");
    const row = () => screen.getByTestId("headline-FIND-000").closest("tr")!;
    fireEvent.click(within(row()).getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(within(row()).queryByRole("button", { name: "Approve" })).toBeNull());
    await pickStatus("executed");
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("headline-FIND-000");
    await new Promise((r) => setTimeout(r, 20));
    expect({ carriedOut: !!within(row()).queryByText("Carried out"), approved: !!within(row()).queryByText("Approved") })
      .toEqual({ carriedOut: true, approved: false });
  });

  it("P4h M7 strict: going back to page 1 during a run keeps approve disabled right after the page-1 answer", async () => {
    const g = fhGroup(["G1", "G2", "G3"]);
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse(tenItems(), { nextCursor: "c2", groups: [g], itemsTotal: 20 }));
    const resolvers = pendingApprovals();
    render(<ActionQueuePanel features={["health"]} />);
    await screen.findByTestId("fh-group-card");
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByTestId("fh-group-approve-btn"));
    // All members start together (4 at a time, user 2026-10-29), so the run has begun once every one was sent.
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(3));
    fireEvent.click(screen.getByRole("button", { name: "Page 1" }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    await new Promise((r) => setTimeout(r, 20));
    const disabled = (screen.getByTestId("fh-group-approve-btn") as HTMLButtonElement).disabled;
    for (let i = 0; i < 4; i++) { await act(async () => { resolvers.splice(0).forEach((r) => r()); }); }
    expect(disabled).toBe(true);
  });
  it("P4i an invalid_cursor reset during a run keeps the group's approve off, no second send", async () => {
    const g = fhGroup(["J1", "J2", "J3"]);
    (fetchQueue as Mock).mockImplementation(async (q: { cursor?: string }) => {
      if (q.cursor === "c2") throw new QueueApiError(400, "invalid_cursor");
      return makePagedResponse(tenItems(), { nextCursor: "c2", groups: [g], itemsTotal: 20 });
    });
    const resolvers = pendingApprovals();
    render(<ActionQueuePanel features={["health"]} />);
    fireEvent.click(await screen.findByTestId("fh-group-approve-btn"));
    // All members start together (4 at a time, user 2026-10-29), so the run has begun once every one was sent.
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(3));
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    await screen.findByTestId("fh-group-card");
    await new Promise((r) => setTimeout(r, 20));
    const btn = screen.getByTestId("fh-group-approve-btn") as HTMLButtonElement;
    const disabled = btn.disabled;
    if (!btn.disabled) { fireEvent.click(btn); await new Promise((r) => setTimeout(r, 20)); }
    const calls = (approveItem as Mock).mock.calls.map((c) => c[0]);
    for (let i = 0; i < 6; i++) { await act(async () => { resolvers.splice(0).forEach((r) => r()); }); }
    expect({ disabled, calls }).toEqual({ disabled: true, calls: ["J1", "J2", "J3"] });
  });
});
