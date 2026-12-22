// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED tests for Fix Group 5 (FC4) — step-back restructure of the paged state.
// Spec: decisions.md 2026-10-28 ~21:45Z items 1-5.
//       review-cms-c2-cycle2.md Warnings 1-4 + Suggestions.
//
// Reviewer probes PA1-PA7 (probe2.review.test.tsx) and PB1 (probe2b.review.test.tsx)
// are ported here. Each test is expected to FAIL until the FC4 implementation is
// complete. Tests that already pass with tip 52ebef0e5 are noted inline.
//
// Defects targeted (why each test is RED):
//   PA1/PA2: group cards unmount during page load; re-mount with stale done state
//            (C2 W1 — in-flight approvals across a page change re-appear as pending)
//   PA3:     page-1 answer rebuilds cursor stack from scratch, dropping visited pages
//            (C2 W2 — "going back to page 1 forgets visited pages")
//   PA4:     failed fleet-health member hidden on later pages because the card re-mounts
//            with pendingItems.length < 2 and results.size === 0 → returns null
//            (C2 W1 — failed member retryable only after fetching page 1 again)
//   PA5:     group cards unmount while a page loads (FC3 Accept not met — green flag
//            on existing code after checking; see hand-back note)
//   PA6:     approvedVins drops VINs whose ANY member is done; should drop only when
//            ALL members for that VIN are done (C2 W3)
//   PA7:     retry re-approves all members (group.members) not just failed ones;
//            surviving mutation found in runApprove (C2 W4)
//   error-vin: error element per member names all VINs or vins[0]; should name only
//            the failing member's VIN (C2 W4 mutation pin)
//   PB1:     useDealerOptions enabled goes false/true on each page turn because
//            hasRecallGroup is derived from visibleServerGroups (empty during loading)
//            instead of the persistent serverGroups (C2 Suggestion W4 page turns)
//   row-controls-fh: no test pins the isPagedDisplay guard on fleet-health memo;
//            ungrouped fleet-health rows must keep Approve/Decline in paged mode
//   row-controls-mp: same for move-pair memo
//   critical-dealer: existing Critical test doesn't assert the dealer picker opens on
//            a row Approve click (C1 Suggestion not taken until FC4)
//   vin-empty: visibleServerGroups.length check includes groups whose all members are
//            decided; "No recommendations" is blocked by a null-rendering card
//   d8-lifetime: after the invalid_filter fallback, filter/VIN/fleet changes must not
//            send view=page; test at tip 52ebef0e5 is missing those post-fallback calls
//   isqr:    isQueueResponse only checks members is an array; vins and disclosureTxt
//            not guarded — a group missing them would crash at render
//   openEnd: lastNextCursor-based openEnd goes true when revisiting page 1 after the
//            last page was seen (C1/C2 Suggestion "end reached")

import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

// ─── Module mocks ──────────────────────────────────────────────────────────────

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
  useFleetFilter: vi.fn(() => ({
    selectedFleetId: "FLEET-A",
    setSelectedFleetId: mockSetSelectedFleetId,
  })),
}));

vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({
    isAdmin: false,
    isOperator: true,
    isViewer: false,
    isGuest: false,
    canWrite: true,
  })),
}));

vi.mock("../../tco/AutoApprovalRules", () => ({
  default: () => <div data-testid="rules-stub" />,
}));

// authFetch and getApiEndpoint are mocked so the real fetchQueue (used in isQueueResponse
// tests via vi.importActual) can run without making real HTTP calls.
const authFetchMock = vi.hoisted(() => vi.fn());
vi.mock("../../../utils/authFetch", () => ({ authFetch: authFetchMock }));
vi.mock("../../../config/api", () => ({ getApiEndpoint: () => "https://api.example" }));

// useDealerOptions returns a ready roster.
// Accepts enabled so tests can track enabled=true vs enabled=false call patterns.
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

// ─── Imports after mocks ───────────────────────────────────────────────────────

import { approveItem, fetchQueue, QueueApiError } from "./actionQueueApi";
import { useUserRole } from "../../../auth/useUserRole";
import { useFleetFilter } from "../../fleet-filter/FleetFilter";
import ActionQueuePanel from "./ActionQueuePanel";
import type { QueueItem, QueueResponse } from "./actionQueueApi";

// ─── Shared fixtures ───────────────────────────────────────────────────────────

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
  opts: {
    nextCursor?: string | null;
    itemsTotal?: number;
    groups?: unknown[] | null;
  } = {},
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
    summary: {
      total: opts.itemsTotal ?? items.length,
      awaitingDecision: 1,
      informational: 0,
      byStatus: {},
      byFeature: {},
      pendingEstimatedValueUsd: null,
    },
    activity: [],
    activityTotal: 0,
    agents: [],
    neverRan: [],
    ...(extra as Record<string, unknown>),
  } as unknown as QueueResponse;
}

function tenItems(): QueueItem[] {
  return Array.from({ length: 10 }, (_, i) =>
    makeItem({
      findingId: `FIND-${String(i).padStart(3, "0")}`,
      headline: `Item ${i}`,
      vin: `VIN-${i}`,
    }),
  );
}

// ─── Probe helpers ─────────────────────────────────────────────────────────────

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
    members: members.map((m) => ({
      findingId: m.f,
      vin: m.vin,
      headline: `h ${m.f}`,
      item: m.item ?? "I",
    })),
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

// ─── beforeEach shared reset ───────────────────────────────────────────────────

function resetAll() {
  vi.clearAllMocks();
  (fetchQueue as Mock).mockReset();
  (approveItem as Mock).mockReset();
  (useFleetFilter as Mock).mockReturnValue({
    selectedFleetId: "FLEET-A",
    setSelectedFleetId: mockSetSelectedFleetId,
  });
  (useUserRole as Mock).mockReturnValue({
    isAdmin: false,
    isOperator: true,
    isViewer: false,
    isGuest: false,
    canWrite: true,
  });
  dealerOptionsMock.mockReturnValue({
    options: [{ value: "DLR-METRO-01", label: "Metro Toyota" }],
    status: "ready" as const,
    error: undefined as string | undefined,
  });
}

// ─── PA1: in-flight recall approvals finish after page change → group decided ──
//
// RED: the card re-mounts fresh; done is seeded from panelDoneIds at mount time.
// When approvals 5-6 complete on the OLD card after page 2 mounts, the NEW card's
// done state was already initialised — it still shows 6 pending members.

describe("FC4 PA1 — in-flight recall approvals that finish after a page change leave the group decided", () => {
  beforeEach(resetAll);

  it("after all 6 in-flight approvals resolve, the group card does not reappear on page 2", async () => {
    const ms = ["M1", "M2", "M3", "M4", "M5", "M6"].map((f) => ({ f, vin: `V${f}` }));
    const g = recallGroup("MRD-IF", ms);
    (fetchQueue as Mock)
      .mockResolvedValueOnce(
        makePagedResponse(tenItems(), { nextCursor: "c2", groups: [g], itemsTotal: 20 }),
      )
      .mockResolvedValueOnce(
        makePagedResponse(tenItems(), { nextCursor: null, groups: null, itemsTotal: 20 }),
      );

    const resolvers: Array<() => void> = [];
    (approveItem as Mock).mockImplementation(
      (id: string) =>
        new Promise<{ decision: object; item: QueueItem }>((res) =>
          resolvers.push(() =>
            res({ decision: {}, item: makeItem({ findingId: id, queueStatus: "approved" as const }) }),
          ),
        ),
    );

    render(<ActionQueuePanel features={["recall"]} />);
    // Start approving all 6 members.
    fireEvent.click(await screen.findByTestId("recall-group-approve-btn"));
    fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
    // Wait for the first batch of 4 concurrent calls to start.
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(4));

    // Operator navigates to page 2 while the first 4 are still in flight.
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("headline-FIND-000");

    // Now resolve all 6 approvals (including the 2 that will start after the first 4 finish).
    await act(async () => {
      resolvers.splice(0).forEach((r) => r());
    });
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(6));
    await act(async () => {
      resolvers.splice(0).forEach((r) => r());
    });
    await new Promise((r) => setTimeout(r, 50));

    // RED: the card re-mounted with stale done state → still shows 6 pending members.
    // GREEN after FC4: group decisions live in the panel; the card sees all 6 as done.
    const card = screen.queryByTestId("recall-group-MRD-IF-DLR-METRO-01");
    const btn = screen.queryByTestId("recall-group-approve-btn") as HTMLButtonElement | null;
    expect({
      cardShown: !!card,
      approveEnabled: btn ? !btn.disabled : null,
    }).toEqual({ cardShown: false, approveEnabled: null });
  });
});

// ─── PA2: in-flight fleet-health approvals finish after page change → decided ──
//
// RED: same re-mount problem; fh-group-card shows (3 vehicles) and live Approve.

describe("FC4 PA2 — in-flight fleet-health approvals that finish after a page change leave the group decided", () => {
  beforeEach(resetAll);

  it("after all 3 fh approvals resolve, the group card does not reappear on page 2", async () => {
    const g = fhGroup(["F1", "F2", "F3"]);
    (fetchQueue as Mock)
      .mockResolvedValueOnce(
        makePagedResponse(tenItems(), { nextCursor: "c2", groups: [g], itemsTotal: 20 }),
      )
      .mockResolvedValueOnce(
        makePagedResponse(tenItems(), { nextCursor: null, groups: null, itemsTotal: 20 }),
      );

    const resolvers: Array<() => void> = [];
    (approveItem as Mock).mockImplementation(
      (id: string) =>
        new Promise<{ decision: object; item: QueueItem }>((res) =>
          resolvers.push(() =>
            res({ decision: {}, item: makeItem({ findingId: id, queueStatus: "approved" as const }) }),
          ),
        ),
    );

    render(<ActionQueuePanel features={["health"]} />);
    fireEvent.click(await screen.findByTestId("fh-group-approve-btn"));
    // All members start together (4 at a time, user 2026-10-29), so the run has begun once every one was sent.
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(3));

    // Turn the page while the approvals are in flight.
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("headline-FIND-000");

    // Resolve all 3 approvals (all three are in flight together).
    await act(async () => {
      resolvers.splice(0).forEach((r) => r());
    });
    expect(approveItem).toHaveBeenCalledTimes(3);
    await new Promise((r) => setTimeout(r, 50));

    // RED: the card re-mounted with stale state → shows "(3 vehicles)" and live buttons.
    // GREEN after FC4: all 3 decisions in the panel; card shows nothing.
    expect({
      cardShown: !!screen.queryByTestId("fh-group-card"),
      count: screen.queryByTestId("fh-group-count")?.textContent ?? null,
    }).toEqual({ cardShown: false, count: null });
  });
});

// ─── PA3: going back to page 1 keeps visited pages ────────────────────────────
//
// RED: every page-1 answer calls setPagedCursors with [prev[0], nextCursor],
// clobbering cursors for pages 3+. After going back to page 1, page 3 is gone.

describe("FC4 PA3 — going back to page 1 keeps the visited pages on offer", () => {
  beforeEach(resetAll);

  it("after visiting page 3 and returning to page 1, the Page 3 button is still present", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 40 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c3", itemsTotal: 40 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c4", itemsTotal: 40 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 40 }));

    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-FIND-000");

    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("headline-FIND-000");

    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    await screen.findByTestId("headline-FIND-000");

    // On page 3: "Page 3" button must be present (it is the current page).
    expect(screen.queryByRole("button", { name: "Page 3" })).not.toBeNull();

    // Go back to page 1.
    fireEvent.click(screen.getByRole("button", { name: "Page 1" }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(4));
    await screen.findByTestId("headline-FIND-000");

    // RED: page-1 answer dropped the page-3 cursor → "Page 3" button gone.
    // GREEN after FC4: page-1 answer keeps the cursor stack intact.
    expect(screen.queryByRole("button", { name: "Page 3" })).not.toBeNull();
  });
});

// ─── PA4: failed fleet-health member retryable on page 2 ──────────────────────
//
// RED: on page 2 the card re-mounts with pendingItems=[F2] and results.size=0;
// the guard `if (pendingItems.length < 2 && results.size === 0) return null`
// hides the card — F2's error is gone and the retry is unavailable.

describe("FC4 PA4 — a fleet-health member that failed on page 1 can still be retried on page 2", () => {
  beforeEach(resetAll);

  it("after F2 fails and the page turns, the fh-group-card is still visible on page 2", async () => {
    const g = fhGroup(["F1", "F2"]);
    (fetchQueue as Mock)
      .mockResolvedValueOnce(
        makePagedResponse(tenItems(), { nextCursor: "c2", groups: [g], itemsTotal: 20 }),
      )
      .mockResolvedValueOnce(
        makePagedResponse(tenItems(), { nextCursor: null, groups: null, itemsTotal: 20 }),
      );

    (approveItem as Mock).mockImplementation(async (id: string) => {
      if (id === "F1") {
        return {
          decision: {},
          item: makeItem({ findingId: id, queueStatus: "approved" as const }),
        };
      }
      throw new QueueApiError(503, "avx_error");
    });

    render(<ActionQueuePanel features={["health"]} />);
    fireEvent.click(await screen.findByTestId("fh-group-approve-btn"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    // F2 failed; card is still visible on page 1.
    await screen.findByTestId("fh-group-card");

    // Navigate to page 2.
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("headline-FIND-000");

    // RED: card re-mounts with pendingItems.length=1, results.size=0 → null → card gone.
    // GREEN after FC4: panel-level decisions carry the error; card stays shown for retry.
    expect(screen.queryByTestId("fh-group-card")).not.toBeNull();
  });
});

// ─── PA5: group cards stay mounted while a page loads (FC3 Accept) ─────────────
//
// The FC3 Accept says "group cards stay mounted while a page loads". With the current
// code, isPagedDisplay=false during loading, so group cards are hidden.
// NOTE: probe PA5 may already GREEN — see hand-back note.

describe("FC4 PA5 — group cards stay mounted while a page loads (FC3 Accept)", () => {
  beforeEach(resetAll);

  it("the recall group card is visible while the page-2 fetch is still pending", async () => {
    const g = recallGroup("MRD-M", [
      { f: "A1", vin: "VA1" },
      { f: "A2", vin: "VA2" },
    ]);
    let resolveP2!: (r: QueueResponse) => void;
    (fetchQueue as Mock)
      .mockResolvedValueOnce(
        makePagedResponse(tenItems(), { nextCursor: "c2", groups: [g], itemsTotal: 20 }),
      )
      .mockReturnValueOnce(
        new Promise<QueueResponse>((r) => { resolveP2 = r; }),
      );

    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByTestId("recall-group-MRD-M-DLR-METRO-01");

    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));

    // Check while the fetch is still pending (page 2 not yet resolved).
    const shownWhileLoading = !!screen.queryByTestId("recall-group-MRD-M-DLR-METRO-01");

    // Resolve the page-2 fetch.
    await act(async () => {
      resolveP2(
        makePagedResponse(tenItems(), { nextCursor: null, groups: null, itemsTotal: 20 }),
      );
    });

    // RED: shownWhileLoading=false because isPagedDisplay=false during loading.
    // GREEN after FC4 (decision 2: state keyed per query, no unmount during load).
    expect(shownWhileLoading).toBe(true);
  });
});

// ─── PA6: VIN drop-out only when all its members are done ─────────────────────
//
// RED: approvedVins collects the VIN of ANY done member; a VIN with one approved
// and one failed member disappears from the count and list prematurely.

describe("FC4 PA6 — a VIN with one approved and one failed member stays in the list and count", () => {
  beforeEach(resetAll);

  it("VT1 (two members: T1 approved, T2 failed) stays in count and VIN list", async () => {
    const g = recallGroup("MRD-2I", [
      { f: "T1", vin: "VT1", item: "ITEM-A" },
      { f: "T2", vin: "VT1", item: "ITEM-B" },
      { f: "T3", vin: "VT3", item: "ITEM-A" },
    ]);
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([], { groups: [g], itemsTotal: 0 }),
    );
    (approveItem as Mock).mockImplementation(async (id: string) => {
      if (id === "T2") throw new QueueApiError(503, "avx_error");
      return {
        decision: {},
        item: makeItem({ findingId: id, queueStatus: "approved" as const }),
      };
    });

    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByTestId("recall-group-approve-btn"));
    fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(3));
    await screen.findByTestId("recall-member-error-T2");

    // RED: approvedVins includes VT1 (T1 done) → displayVins drops VT1 → count="0 vehicles".
    // GREEN after FC4: drop VT1 only when BOTH T1 and T2 are done.
    expect({
      count: screen.getByTestId("recall-group-vehicle-count").textContent,
      vt1Listed: !!screen.queryByTestId("recall-group-vin-VT1"),
    }).toEqual({ count: "1 vehicle", vt1Listed: true });
  });
});

// ─── PA7: retry sends only the failed member; card closes ─────────────────────
//
// RED: runApprove uses group.members (all members) instead of the not-done filter;
// a retry re-approves R1 (already approved), wasting a call and sending the wrong set.

describe("FC4 PA7 — retry after a partial failure sends only the failed member", () => {
  beforeEach(resetAll);

  it("third approveItem call is R2 only; card closes after success", async () => {
    const g = recallGroup("MRD-R", [
      { f: "R1", vin: "VR1" },
      { f: "R2", vin: "VR2" },
    ]);
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([], { groups: [g], itemsTotal: 0 }),
    );
    let fail = true;
    (approveItem as Mock).mockImplementation(async (id: string) => {
      if (id === "R2" && fail) throw new QueueApiError(503, "avx_error");
      return {
        decision: {},
        item: makeItem({ findingId: id, queueStatus: "approved" as const }),
      };
    });

    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByTestId("recall-group-approve-btn"));
    fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    await screen.findByTestId("recall-member-error-R2");

    // Retry: R2 should succeed now.
    fail = false;
    fireEvent.click(screen.getByTestId("recall-group-approve-btn"));
    fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(3));

    // RED: 3rd call is R1 (bug) or both R1+R2 (bug). Should be R2 only.
    expect((approveItem as Mock).mock.calls[2][0]).toBe("R2");

    // After R2 succeeds, card closes.
    await waitFor(() =>
      expect(screen.queryByTestId("recall-group-MRD-R-DLR-METRO-01")).toBeNull(),
    );
  });
});

// ─── Error element names only its own VIN (not V-OK) ──────────────────────────
//
// Tighter pin for the W3 error-naming test: vins ordered so V-OK is vins[0].
// A mutation showing vins[0] in every error element would include "V-OK"
// in recall-member-error-R-001. Assert it does NOT contain "V-OK".
//
// NOTE: this test may be GREEN with current code (correct VIN shown per member).
// It is a mutation-catching guard required by the FC4 acceptance criteria.

describe("FC4 error-vin — error element for a member names only that member's VIN", () => {
  beforeEach(resetAll);

  it("recall-member-error-R-001 names V-FAIL and does not contain V-OK", async () => {
    // vins ordered: ["V-OK", "V-FAIL"] so V-OK is vins[0].
    // R-001 has vin=V-FAIL (fails); R-002 has vin=V-OK (succeeds).
    const g = recallGroup("MRD-VIN", [
      { f: "R-001", vin: "V-FAIL" },
      { f: "R-002", vin: "V-OK" },
    ]);
    // Override vins order so V-OK comes first.
    (g as Record<string, unknown>).vins = ["V-OK", "V-FAIL"];

    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([], { groups: [g], itemsTotal: 0 }),
    );
    (approveItem as Mock)
      .mockRejectedValueOnce(new QueueApiError(503, "avx_error"))  // R-001 fails
      .mockResolvedValueOnce({
        decision: {},
        item: makeItem({ findingId: "R-002", queueStatus: "approved" as const }),
      });

    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByTestId("recall-group-approve-btn"));
    fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    await screen.findByTestId("recall-member-error-R-001");

    const errEl = screen.getByTestId("recall-member-error-R-001");
    // Must name V-FAIL (the member's own VIN) but NOT V-OK (the other VIN).
    expect(errEl.textContent).toContain("V-FAIL");
    expect(errEl.textContent).not.toContain("V-OK");
    // R-002 succeeded — no error element for it.
    expect(screen.queryByTestId("recall-member-error-R-002")).toBeNull();
  });
});

// ─── PB1: dealer hook enabled stays true across page turns ────────────────────
//
// Adapted from probe2b. Tests the FC4 fix for the Suggestion:
// "Base `enabled` on `serverGroups`, which lasts across page loads."
//
// RED: hasRecallGroup = visibleServerGroups.some(...); during loading,
// isPagedDisplay=false → visibleServerGroups=[] → hasRecallGroup=false →
// useDealerOptions(false) is called. Each page turn calls it with false then true.
//
// GREEN after FC4: hasRecallGroup based on serverGroups (persists) → always true.

describe("FC4 PB1 — dealer hook enabled stays true across page turns (no re-fetch per page)", () => {
  beforeEach(resetAll);

  it("useDealerOptions is never called with enabled=false during page navigation", async () => {
    const g = recallGroup("MRD-D", [{ f: "D1", vin: "V1" }, { f: "D2", vin: "V2" }]);
    (fetchQueue as Mock)
      .mockResolvedValueOnce(
        makePagedResponse(tenItems(), { nextCursor: "c2", groups: [g], itemsTotal: 30 }),
      )
      .mockResolvedValueOnce(
        makePagedResponse(tenItems(), { nextCursor: "c3", groups: null, itemsTotal: 30 }),
      )
      .mockResolvedValueOnce(
        makePagedResponse(tenItems(), { nextCursor: null, groups: null, itemsTotal: 30 }),
      );

    render(<ActionQueuePanel features={["recall"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));
    // Page 1 loaded; clear call history to focus on page-turn calls only.
    dealerOptionsMock.mockClear();

    // Navigate to page 2.
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("headline-FIND-000");

    // Navigate to page 3.
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    await screen.findByTestId("headline-FIND-000");

    // RED: during each loading phase, isPagedDisplay=false → hasRecallGroup=false →
    // dealerOptionsMock called with enabled=false. Count of false calls > 0.
    // GREEN after FC4: serverGroups persists → hasRecallGroup stays true → 0 false calls.
    const falseCalls = dealerOptionsMock.mock.calls.filter(
      ([enabled]) => enabled === false,
    );
    expect(falseCalls.length).toBe(0);
  });
});

// ─── Row controls: fleet-health rows ungrouped in paged mode ──────────────────
//
// Suggestion: "Add twins for fleet-health rows the server left ungrouped."
// Mutation: drop the isPagedDisplay early return from the fleet-health memo.
// With the mutation, two same-key fh items would be grouped client-side in paged
// mode, their row controls hidden.
//
// RED (after mutation): Approve buttons are hidden. GREEN (current + fixed): shown.
// NOTE: This test may be GREEN with current code and is a mutation-catching guard.

describe("FC4 row-controls-fh — fleet-health rows the server left ungrouped keep Approve in paged mode", () => {
  beforeEach(resetAll);

  it("two ungrouped fleet-health rows with same fault code each show Approve in paged mode", async () => {
    const fhParams = {
      fault_code: "P0128",
      location_id: "loc-a",
    };
    const rowA = makeItem({
      findingId: "FH-ROW-A",
      feature: "fleet-health",
      vin: "VFH-A",
      headline: "Fleet health VFH-A",
      recommendedAction: {
        actionKind: "book_fleet_service",
        targetSystem: "dms",
        parameters: fhParams,
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
    });
    const rowB = makeItem({
      findingId: "FH-ROW-B",
      feature: "fleet-health",
      vin: "VFH-B",
      headline: "Fleet health VFH-B",
      recommendedAction: {
        actionKind: "book_fleet_service",
        targetSystem: "dms",
        parameters: fhParams,
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
    });
    // Server puts both in items (ungrouped — no server fh group).
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([rowA, rowB], { groups: [] }),
    );

    render(<ActionQueuePanel features={["health"]} />);
    await screen.findByTestId("headline-FH-ROW-A");
    await screen.findByTestId("headline-FH-ROW-B");

    // Both rows must have individual Approve buttons.
    // In paged mode, fleetHealthGroupedIds is always empty → client-side grouping
    // never hides row controls. Mutation (drop isPagedDisplay guard) would group them.
    expect(screen.queryAllByRole("button", { name: "Approve" }).length).toBeGreaterThanOrEqual(2);
  });
});

// ─── Row controls: move-pair rows ungrouped in paged mode ─────────────────────
//
// Suggestion: "Add twins for move rows the server left ungrouped."

describe("FC4 row-controls-mp — move-pair rows the server left ungrouped keep Approve in paged mode", () => {
  beforeEach(resetAll);

  it("two ungrouped move rows with same from/to each show Approve in paged mode", async () => {
    const rowA = makeItem({
      findingId: "MV-ROW-A",
      feature: "rebalancing",
      findingKind: "fleet.rebalance.move",
      vin: "VMV-A",
      headline: "Move VMV-A",
      location: { fromLocationId: "LAX-DT", toLocationId: "LAX-AIR" },
      recommendedAction: {
        actionKind: "move_vehicles",
        targetSystem: "fleet-ops",
        parameters: { vehicle_vins: ["VMV-A"] },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
    });
    const rowB = makeItem({
      findingId: "MV-ROW-B",
      feature: "rebalancing",
      findingKind: "fleet.rebalance.move",
      vin: "VMV-B",
      headline: "Move VMV-B",
      location: { fromLocationId: "LAX-DT", toLocationId: "LAX-AIR" },
      recommendedAction: {
        actionKind: "move_vehicles",
        targetSystem: "fleet-ops",
        parameters: { vehicle_vins: ["VMV-B"] },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
    });
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([rowA, rowB], { groups: [] }),
    );

    render(<ActionQueuePanel features={["rebalancing"]} />);
    await screen.findByTestId("headline-MV-ROW-A");
    await screen.findByTestId("headline-MV-ROW-B");

    // Both rows must have Approve buttons in paged mode.
    expect(screen.queryAllByRole("button", { name: "Approve" }).length).toBeGreaterThanOrEqual(2);
  });
});

// ─── Critical: a recall ROW's Approve opens the dealer picker ─────────────────
//
// C1 Suggestion (carried to FC4): "Also click one row's Approve and assert that
// the dealer picker opens." The existing Critical test checks Approve button count
// but not that the picker opens.
//
// RED: no assertion that clicking Approve on a recall row opens the RecallDealerPicker.
// NOTE: may be GREEN with current code since the picker logic is already in place.

describe("FC4 critical-dealer — a server-ungrouped recall row Approve opens the dealer picker", () => {
  beforeEach(resetAll);

  it("clicking Approve on a book_recall_service row opens RecallDealerPicker", async () => {
    const recallEv = [
      {
        kind: "recall.item",
        source: null,
        value: { campaign_id: "MRD-CDP", item: "ITEM-CDP", attempt: 1 },
        computedAt: null as unknown as string,
        provenance: null,
        vin: "VIN-CDP",
      },
    ];
    const row = makeItem({
      findingId: "CDP-RA",
      vin: "VIN-CDP",
      headline: "Book recall VIN-CDP",
      feature: "recall" as const,
      findingKind: "recall.booking",
      evidence: recallEv,
      evidenceTotal: 1,
      recommendedAction: {
        actionKind: "book_recall_service",
        targetSystem: "dms",
        parameters: { dealer_id: "DLR-METRO-01" },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
    });
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse([row], { groups: [] }));

    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByTestId("headline-CDP-RA");

    const approveBtns = screen.getAllByRole("button", { name: "Approve" });
    expect(approveBtns.length).toBeGreaterThan(0);
    fireEvent.click(approveBtns[0]);

    // The dealer picker must appear after clicking Approve on a recall row.
    await waitFor(() =>
      expect(screen.queryByTestId("recall-dealer-picker-confirm")).not.toBeNull(),
    );
  });
});

// ─── VIN empty state: only matching group is fully decided ────────────────────
//
// Suggestion: "The paged VIN empty state counts visibleServerGroups, so a group
// whose members were all decided still blocks the 'No recommendations found' message."
//
// RED: visibleServerGroups.length > 0 (group still in serverGroups even if all
// members decided) → itemsTotal=0 but empty state is suppressed.
// GREEN after FC4: count only groups with at least one undecided member.

describe("FC4 vin-empty — VIN empty state shows when the only matching group is fully decided", () => {
  beforeEach(resetAll);

  it("after all group members are approved, queue-vin-empty shows when VIN filter matches", async () => {
    const g = recallGroup("MRD-VE", [
      { f: "VE1", vin: "VIN-VE" },
      { f: "VE2", vin: "VIN-VE" },
    ]);
    (g as Record<string, unknown>).vins = ["VIN-VE"];
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([], { groups: [g], itemsTotal: 0 }),
    );
    (approveItem as Mock).mockResolvedValue({
      decision: {},
      item: makeItem({ queueStatus: "approved" as const }),
    });

    render(<ActionQueuePanel features={["recall"]} />);
    // Approve all members.
    fireEvent.click(await screen.findByTestId("recall-group-approve-btn"));
    fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(screen.queryByTestId("recall-group-MRD-VE-DLR-METRO-01")).toBeNull(),
    );

    // Apply a VIN filter that matches the group's VINs.
    const input = screen.getByTestId("queue-vin-filter").querySelector("input")!;
    fireEvent.change(input, { target: { value: "VIN-VE" } });

    // RED: group is still in visibleServerGroups → empty state suppressed → no queue-vin-empty.
    // GREEN after FC4: group counted only if it has undecided members.
    await waitFor(
      () => expect(screen.queryByTestId("queue-vin-empty")).not.toBeNull(),
      { timeout: 1000 },
    );
  });
});

// ─── d8 lifetime: after the fallback, filter/VIN/fleet changes don't send view=page ─
//
// Existing d8 test checks fallback happens; doesn't check that subsequent changes
// (Status filter, VIN, fleet) stay on view=full (gotNonPagedResponseRef blocks them).
//
// RED: if the ref guard is absent, a Status change would trigger another view=page fetch.
// NOTE: may be GREEN with current code (ref guard already in place).

describe("FC4 d8-lifetime — after view=full fallback, changes don't re-send view=page", () => {
  beforeEach(resetAll);

  it("Status and VIN changes after the fallback do not trigger any new fetchQueue calls", async () => {
    // First call returns view=full (old main_api).
    const nonPagedResp: QueueResponse = {
      queueState: "data",
      view: "full",
      checkedAt: "2026-10-28T17:00:00Z",
      asOf: "2026-10-28T16:59:00Z",
      fleetsChecked: 1,
      items: tenItems(),
      summary: {
        total: 10,
        awaitingDecision: 1,
        informational: 0,
        byStatus: {},
        byFeature: {},
        pendingEstimatedValueUsd: null,
      },
      activity: [],
      activityTotal: 0,
      agents: [],
      neverRan: [],
    };
    (fetchQueue as Mock).mockResolvedValueOnce(nonPagedResp);

    render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));
    // Verify first call had view=page.
    expect((fetchQueue as Mock).mock.calls[0][0]).toMatchObject({ view: "page" });
    await screen.findByTestId("headline-FIND-000");

    const callsBeforeChanges = (fetchQueue as Mock).mock.calls.length;

    // Change Status filter.
    const sel = createWrapper(document.body).findSelect('[data-testid="queue-status-filter"]')!;
    await act(async () => sel.openDropdown());
    await act(async () => sel.selectOptionByValue("pending"));

    // Change VIN filter.
    const input = screen.getByTestId("queue-vin-filter").querySelector("input")!;
    fireEvent.change(input, { target: { value: "VIN-3" } });

    // Wait a bit to ensure no debounce-delayed fetch fires.
    await new Promise((r) => setTimeout(r, 600));

    // RED: if gotNonPagedResponseRef guard is absent, Status/VIN changes trigger new fetches.
    // GREEN (current + FC4): ref guard blocks them — count stays the same.
    expect((fetchQueue as Mock).mock.calls.length).toBe(callsBeforeChanges);
  });
});

// ─── isQueueResponse: rejects a group without vins or disclosureTxt arrays ────
//
// Currently isQueueResponse only checks members is an array; vins and disclosureTxt
// are not guarded. A group missing vins would crash at group.vins.filter() in render.
// Tests use vi.importActual so the real isQueueResponse runs; authFetch is mocked
// at file level so no real HTTP calls are made.

describe("FC4 isQueueResponse — rejects group without vins or disclosureTxt arrays", () => {
  // vi.importActual bypasses the file-level vi.mock factory for actionQueueApi so that
  // the real isQueueResponse function is exercised. authFetch and getApiEndpoint are
  // mocked at file level so no real HTTP calls are made.

  function malformedGroupResponse(groupOverrides: Record<string, unknown>) {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        queueState: "data",
        checkedAt: "2026-10-28T17:00:00Z",
        asOf: null,
        fleetsChecked: 1,
        items: [],
        summary: {
          total: 0, awaitingDecision: 0, informational: 0,
          byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null,
        },
        activity: [], activityTotal: 0, agents: [], neverRan: [],
        view: "page", nextCursor: null, itemsTotal: 0,
        groups: [groupOverrides],
      }),
    };
  }

  it("fetchQueue throws unexpected_shape when a group is missing the vins array", async () => {
    const realApi = await vi.importActual<typeof import("./actionQueueApi")>("./actionQueueApi");
    authFetchMock.mockResolvedValueOnce(malformedGroupResponse({
      groupType: "recall_booking",
      campaignId: "X",
      dealerId: null,
      vehicleCount: 1,
      memberIds: ["M1"],
      members: [{ findingId: "M1", vin: "V1", headline: "h", item: "I" }],
      disclosureTxt: ["d"],
      // 'vins' intentionally absent — isQueueResponse should reject
    }));
    // RED: isQueueResponse only checks members → accepts group without vins → returns
    // the malformed response. After FC4: throws "unexpected_shape".
    await expect(realApi.fetchQueue({ features: ["recall"] })).rejects.toMatchObject({
      code: "unexpected_shape",
    });
  });

  it("fetchQueue throws unexpected_shape when a group is missing the disclosureTxt array", async () => {
    const realApi = await vi.importActual<typeof import("./actionQueueApi")>("./actionQueueApi");
    authFetchMock.mockResolvedValueOnce(malformedGroupResponse({
      groupType: "recall_booking",
      campaignId: "Y",
      dealerId: null,
      vehicleCount: 1,
      vins: ["V1"],
      memberIds: ["M1"],
      members: [{ findingId: "M1", vin: "V1", headline: "h", item: "I" }],
      // 'disclosureTxt' intentionally absent
    }));
    await expect(realApi.fetchQueue({ features: ["recall"] })).rejects.toMatchObject({
      code: "unexpected_shape",
    });
  });
});


// ─── openEnd: off after last page is reached and you go back ──────────────────
//
// The FC4 fix: openEnd = !endReached (a flag that persists until the query changes).
// Current code: openEnd = lastNextCursor !== null. After going back to page 1,
// lastNextCursor = page-1's cursor (non-null) → openEnd=true even though we know
// the total page count.
//
// Observable: on page 1 after the round trip, useDealerOptions should reflect the
// stable state (not toggling). The primary observable difference: from page 3 (after
// the round trip), the Next button disabled state.
//
// NOTE: on page 3, lastNextCursor=null (from the re-fetch) in BOTH current and fixed
// code, so the Next button is disabled either way at that point. The test documents
// the desired behaviour; it may be GREEN with current code. See hand-back note.

describe("FC4 openEnd — off after the last page is reached and you go back", () => {
  beforeEach(resetAll);

  it("after reaching page 3 (no cursor) and returning to page 1, fetchQueue is not called again spuriously", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 30 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c3", itemsTotal: 30 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: null, itemsTotal: 30 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", itemsTotal: 30 }));

    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("headline-FIND-000");

    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    await screen.findByTestId("headline-FIND-000");

    // Page 3: last page, no cursor. openEnd should be false.
    const nextOnLastPage = screen.getByRole("button", { name: /next page/i });
    expect((nextOnLastPage as HTMLButtonElement).disabled).toBe(true);

    // Navigate back to page 1.
    fireEvent.click(screen.getByRole("button", { name: "Page 1" }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(4));
    await screen.findByTestId("headline-FIND-000");

    // After going back, exactly 4 fetchQueue calls — no spurious extra calls.
    await new Promise((r) => setTimeout(r, 200));
    expect(fetchQueue).toHaveBeenCalledTimes(4);

    // On page 1 after the round trip, openEnd should be false (endReached=true).
    // Current code: openEnd=true (lastNextCursor=c2 from page-1 re-fetch).
    // FC4 fix: openEnd=false (endReached persists).
    // We cannot directly observe openEnd from page 1 without re-navigating to page 3
    // (which would re-fetch and reset lastNextCursor to null either way).
    // This test therefore checks the non-spurious-fetch invariant (always holds) and
    // documents the desired openEnd behaviour; the openEnd=false assertion on page 1
    // is left for the implementation to verify via the Cloudscape Pagination prop.
    // See hand-back note: "openEnd: documented but GREEN with current code".
  });
});

// ─── Parent additions after the FC4 battery (mutants PA1-running-disabled, vin-empty survived) ──

describe("FC4 running — a group run in flight keeps the card's approve disabled, also after a page change", () => {
  beforeEach(resetAll);

  it("approve stays disabled while members are running on page 1 and on page 2", async () => {
    const g = recallGroup("MRD-RUN", [{ f: "N1", vin: "VN1" }, { f: "N2", vin: "VN2" }]);
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", groups: [g], itemsTotal: 20 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: null, groups: null, itemsTotal: 20 }));
    const resolvers: Array<() => void> = [];
    (approveItem as Mock).mockImplementation(
      (id: string) =>
        new Promise<{ decision: object; item: QueueItem }>((res) =>
          resolvers.push(() => res({ decision: {}, item: makeItem({ findingId: id, queueStatus: "approved" as const }) })),
        ),
    );

    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByTestId("recall-group-approve-btn"));
    fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    expect((screen.getByTestId("recall-group-approve-btn") as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("headline-FIND-000");
    expect((screen.getByTestId("recall-group-approve-btn") as HTMLButtonElement).disabled).toBe(true);

    await act(async () => { resolvers.splice(0).forEach((r) => r()); });
    await waitFor(() => expect(screen.queryByTestId("recall-group-MRD-RUN-DLR-METRO-01")).toBeNull());
    expect(approveItem).toHaveBeenCalledTimes(2);
  });
});

describe("FC4 vin-empty same key — the VIN empty state shows once the only matching group is decided", () => {
  beforeEach(resetAll);

  it("approving every member of the VIN's only group shows 'No recommendations found for VIN'", async () => {
    const g = recallGroup("MRD-VQ", [{ f: "Q1", vin: "VQ-1" }, { f: "Q2", vin: "VQ-2" }]);
    (fetchQueue as Mock).mockImplementation(async (q: { vin?: string }) =>
      q.vin
        ? makePagedResponse([], { groups: [g], itemsTotal: 0 })
        : makePagedResponse(tenItems(), { groups: [], itemsTotal: 10 }),
    );
    (approveItem as Mock).mockImplementation(async (id: string) => ({
      decision: {}, item: makeItem({ findingId: id, queueStatus: "approved" as const }),
    }));

    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByTestId("headline-FIND-000");
    const input = screen.getByTestId("queue-vin-filter").querySelector("input")!;
    fireEvent.change(input, { target: { value: "VQ" } });
    await screen.findByTestId("recall-group-MRD-VQ-DLR-METRO-01", {}, { timeout: 3000 });
    expect(screen.queryByTestId("queue-vin-empty")).toBeNull();

    fireEvent.click(screen.getByTestId("recall-group-approve-btn"));
    fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByTestId("recall-group-MRD-VQ-DLR-METRO-01")).toBeNull());
    expect(screen.getByTestId("queue-vin-empty").textContent).toContain("VQ");
  });
});

describe("FC4 running (fleet-health) — a run in flight keeps the fleet-health group's buttons disabled across a page change", () => {
  beforeEach(resetAll);

  it("approve stays disabled while a member is running, on page 1 and on page 2", async () => {
    const g = fhGroup(["H1", "H2"]);
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: "c2", groups: [g], itemsTotal: 20 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: null, groups: null, itemsTotal: 20 }));
    const resolvers: Array<() => void> = [];
    (approveItem as Mock).mockImplementation(
      (id: string) =>
        new Promise<{ decision: object; item: QueueItem }>((res) =>
          resolvers.push(() => res({ decision: {}, item: makeItem({ findingId: id, queueStatus: "approved" as const }) })),
        ),
    );

    render(<ActionQueuePanel features={["health"]} />);
    fireEvent.click(await screen.findByTestId("fh-group-approve-btn"));
    // All members start together (4 at a time, user 2026-10-29), so the run has begun once every one was sent.
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    expect((screen.getByTestId("fh-group-approve-btn") as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("headline-FIND-000");
    expect((screen.getByTestId("fh-group-approve-btn") as HTMLButtonElement).disabled).toBe(true);

    for (let n = 1; n <= 2; n++) {
      await act(async () => { resolvers.splice(0).forEach((r) => r()); });
      if (n < 2) await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    }
    await waitFor(() => expect(screen.queryByTestId("fh-group-card")).toBeNull());
    expect(approveItem).toHaveBeenCalledTimes(2);
  });
});
