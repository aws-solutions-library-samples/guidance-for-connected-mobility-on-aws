// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED tests for C2: view=page server-side pagination on ActionQueuePanel.
// Spec: decisions.md 2026-10-28 ~17:50Z decisions 1–8.
//       fi-action-queue-api.md § view=page.
//
// Every test here is expected to FAIL until the C2 implementation is complete.
// Failure reasons (not syntax/import errors):
//   d1: fetchQueue is called without {view:"page", limit:10} (current call omits view)
//   d2: no cursor-based pagination controls exist; filter change does not re-fetch
//   d3: VIN changes are not debounced; no server re-fetch on VIN input
//   d4: no itemsTotal counter element; groups come from client-side, not server groups field
//   d5: recall group card rendered from client-side old key, not server groups field
//   d6: FleetHealthGroupCard shows only first member's disclosure (not all distinct ones)
//   d7: in-place merge: approved item may disappear from Waiting view instead of staying
//   d8: 400 invalid_filter has no fallback to view=full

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
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-A", setSelectedFleetId: mockSetSelectedFleetId })),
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

// useDealerOptions returns a ready roster so tests can assert dealer name lookup.
// Accepts the `enabled` param (passed through in the vi.mock below) so FC3-W4
// tests can track enabled=true call counts independently of enabled=false calls.
const dealerOptionsMock = vi.fn((_enabled?: boolean) => ({
  options: [
    { value: "DLR-METRO-01", label: "Metro Toyota" },
    { value: "DLR-CITY-02", label: "City Subaru" },
  ],
  status: "ready" as const,
  error: undefined as string | undefined,
}));

vi.mock("../../../hooks/useDealerOptions", () => ({
  // Pass enabled through so FC3-W4 tests can count enabled=true calls.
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

/** A minimal pending cost item. */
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

/**
 * Build a minimal QueueResponse for view=page tests.
 * The real QueueResponse type does not yet include nextCursor / groups / itemsTotal
 * (those are C2 additions); we cast through unknown to avoid compile-time errors.
 */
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
    // new fields injected via type override
    ...(extra as Record<string, unknown>),
  } as unknown as QueueResponse;
}

/** Ten items used to test pagination. */
function tenItems(): QueueItem[] {
  return Array.from({ length: 10 }, (_, i) =>
    makeItem({
      findingId: `FIND-${String(i).padStart(3, "0")}`,
      headline: `Item ${i}`,
      vin: `VIN-${i}`,
    }),
  );
}

// ─── d1: request carries view=page, limit=10, status, vin ─────────────────────

describe("C2 d1 — request carries view=page, limit=10, status, vin", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("sends view=page and limit=10 on mount", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makePagedResponse(tenItems()));
    render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() =>
      expect(fetchQueue).toHaveBeenCalledWith(
        expect.objectContaining({ view: "page", limit: 10 }),
      ),
    );
  });

  it("sends status param matching the Status filter (default: all)", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makePagedResponse(tenItems()));
    render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() =>
      expect(fetchQueue).toHaveBeenCalledWith(
        expect.objectContaining({ status: "all" }),
      ),
    );
  });

  it("sends trimmed non-empty vin when the VIN search has a value (after debounce)", async () => {
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse(tenItems()));
    render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1)); // initial load

    const input = screen.getByTestId("queue-vin-filter").querySelector("input")!;
    fireEvent.change(input, { target: { value: "  VIN-3  " } });

    // After the debounce interval the panel must re-fetch with the trimmed vin.
    await waitFor(
      () =>
        expect(fetchQueue).toHaveBeenCalledWith(
          expect.objectContaining({ vin: "VIN-3" }),
        ),
      { timeout: 1500 },
    );
  });

  it("does not send vin when the VIN field is empty", async () => {
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse(tenItems()));
    render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));
    const call = (fetchQueue as Mock).mock.calls[0][0] as Record<string, unknown>;
    // Either vin is absent or explicitly undefined/empty.
    expect(call.vin == null || call.vin === "").toBe(true);
  });
});

// ─── d2: next/previous by cursor ──────────────────────────────────────────────

describe("C2 d2 — cursor navigation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("next-page button triggers fetchQueue with the cursor from the previous response", async () => {
    const CURSOR = "eyJhdyI6MCwiY3QiOiIyMDI2LTEwLTAzVDE0OjAwOjAwWiIsImZpZCI6IkZJTkQtMDA5In0=";
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: CURSOR, itemsTotal: 20 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems()));
    render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));

    // The panel should render a pagination control; clicking "next page" should
    // trigger a second fetchQueue call with the cursor.
    const nextBtn = screen.getByRole("button", { name: /next page/i });
    fireEvent.click(nextBtn);

    await waitFor(() =>
      expect(fetchQueue).toHaveBeenCalledWith(
        expect.objectContaining({ cursor: CURSOR }),
      ),
    );
  });

  it("going back to page 1 triggers fetchQueue without a cursor", async () => {
    const CURSOR = "eyJhdyI6MCwiY3QiOiIyMDI2LTEwLTAzVDE0OjAwOjAwWiIsImZpZCI6IkZJTkQtMDA5In0=";
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: CURSOR, itemsTotal: 20 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: CURSOR, itemsTotal: 20 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems()));
    render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));

    fireEvent.click(screen.getByRole("button", { name: /previous page/i }));
    await waitFor(() =>
      expect(fetchQueue).toHaveBeenLastCalledWith(
        expect.not.objectContaining({ cursor: CURSOR }),
      ),
    );
  });
});

// ─── d2: filter change resets to page 1 ────────────────────────────────────────

describe("C2 d2 — filter change resets to page 1", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("changing Status filter resets cursor and re-fetches from page 1", async () => {
    const CURSOR = "eyJhdyI6MCwiY3QiOiIyMDI2LTEwLTAzVDE0OjAwOjAwWiIsImZpZCI6IkZJTkQtMDA5In0=";
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: CURSOR, itemsTotal: 20 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: CURSOR, itemsTotal: 20 }))
      .mockResolvedValue(makePagedResponse(tenItems()));
    render(<ActionQueuePanel features={["cost"]} />);
    // Navigate to page 2.
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));

    // Change the Status filter — should reset to page 1 (no cursor).
    const sel = createWrapper(document.body).findSelect('[data-testid="queue-status-filter"]')!;
    await act(async () => sel.openDropdown());
    await act(async () => sel.selectOptionByValue("pending"));

    await waitFor(() =>
      expect(fetchQueue).toHaveBeenLastCalledWith(
        expect.objectContaining({ status: "pending" }),
      ),
    );
    const lastCall = (fetchQueue as Mock).mock.lastCall?.[0] as Record<string, unknown>;
    expect(lastCall?.cursor).toBeUndefined();
  });
});

// ─── d2: invalid_cursor resets once ───────────────────────────────────────────

describe("C2 d2 — invalid_cursor resets once", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("400 invalid_cursor triggers one reset to page 1 with no cursor, not an infinite loop", async () => {
    const CURSOR = "eyJhdyI6MCwiY3QiOiIyMDI2LTEwLTAzVDE0OjAwOjAwWiIsImZpZCI6IkZJTkQtMDA5In0=";
    const err = new QueueApiError(400, "invalid_cursor");
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: CURSOR, itemsTotal: 20 }))
      // Simulates cursor becoming stale when the panel navigates to page 2.
      .mockRejectedValueOnce(err)
      // Page 1 retry after reset.
      .mockResolvedValueOnce(makePagedResponse(tenItems()));

    render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));

    // The panel should recover: re-fetch page 1 exactly once.
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3), { timeout: 2000 });
    const resetCall = (fetchQueue as Mock).mock.calls[2][0] as Record<string, unknown>;
    expect(resetCall.cursor).toBeUndefined();

    // And should not keep looping: no 4th call.
    await new Promise((r) => setTimeout(r, 200));
    expect(fetchQueue).toHaveBeenCalledTimes(3);
  });
});

// ─── d3: debounced VIN ─────────────────────────────────────────────────────────

describe("C2 d3 — debounced VIN input", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
    vi.useFakeTimers();
  });
  afterEach(() => vi.useRealTimers());

  it("rapid typing does not trigger fetchQueue until the debounce delay expires", async () => {
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse(tenItems()));
    render(<ActionQueuePanel features={["cost"]} />);
    // Wait for the initial load.
    await act(async () => vi.runAllTimersAsync());
    expect(fetchQueue).toHaveBeenCalledTimes(1);

    // Type rapidly: each keystroke should NOT fire a new fetchQueue immediately.
    const input = screen.getByTestId("queue-vin-filter").querySelector("input")!;
    fireEvent.change(input, { target: { value: "V" } });
    fireEvent.change(input, { target: { value: "VI" } });
    fireEvent.change(input, { target: { value: "VIN" } });

    // Still only the 1 initial call — debounce has not fired yet.
    expect(fetchQueue).toHaveBeenCalledTimes(1);

    // Advance past the debounce threshold (~400 ms).
    await act(async () => vi.advanceTimersByTimeAsync(500));

    // Now exactly one additional call, with the final VIN value.
    expect(fetchQueue).toHaveBeenCalledTimes(2);
    const call = (fetchQueue as Mock).mock.calls[1][0] as Record<string, unknown>;
    expect(call.vin).toBe("VIN");
  });
});

// ─── d4: counter = itemsTotal ─────────────────────────────────────────────────

describe("C2 d4 — counter shows itemsTotal", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("the item count element shows itemsTotal from the server response, not items.length", async () => {
    // Server returns 10 items but says itemsTotal=47.
    (fetchQueue as Mock).mockResolvedValueOnce(
      makePagedResponse(tenItems(), { itemsTotal: 47 }),
    );
    render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() =>
      // The panel must show 47, not 10, in the header counter "(47)".
      expect(document.body.textContent).toContain("(47)"),
    );
  });
});

// ─── d4: groups kept across pages ─────────────────────────────────────────────

describe("C2 d4 — groups kept across pages", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  /** A server-side recall booking group. */
  function makeRecallGroup(): unknown {
    return {
      groupType: "recall_booking",
      campaignId: "MRD-2026-003",
      dealerId: "DLR-METRO-01",
      vehicleCount: 2,
      vins: ["VIN-A01", "VIN-A02"],
      memberIds: ["R-001", "R-002"],
      members: [
        { findingId: "R-001", vin: "VIN-A01", headline: "Book recall R-001", item: "ITEM-1" },
        { findingId: "R-002", vin: "VIN-A02", headline: "Book recall R-002", item: "ITEM-1" },
      ],
      disclosureTxt: ["Do not drive if the warning light is on."],
    };
  }

  it("groups from page 1 remain visible when viewing page 2 (page 2 sends groups:null)", async () => {
    const CURSOR = "eyJhdyI6MCwiY3QiOiIyMDI2LTEwLTAzVDE0OjAwOjAwWiIsImZpZCI6IkZJTkQtMDA5In0=";
    (fetchQueue as Mock)
      .mockResolvedValueOnce(
        makePagedResponse(tenItems(), {
          nextCursor: CURSOR,
          itemsTotal: 20,
          groups: [makeRecallGroup()],
        }),
      )
      .mockResolvedValueOnce(
        // Page 2: groups is null per spec (groups sent on first page only).
        makePagedResponse(tenItems(), { groups: null }),
      );
    render(<ActionQueuePanel features={["recall"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));
    // Group card visible on page 1.
    await waitFor(() =>
      expect(screen.getByTestId("recall-group-MRD-2026-003-DLR-METRO-01")).toBeTruthy(),
    );

    // Navigate to page 2 (server returns groups:null).
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));

    // Group card must still be visible on page 2.
    expect(screen.getByTestId("recall-group-MRD-2026-003-DLR-METRO-01")).toBeTruthy();
  });

  it("group cards hide when Status filter is not All or Waiting", async () => {
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse(tenItems(), { groups: [makeRecallGroup()] }),
    );
    render(<ActionQueuePanel features={["recall"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));
    // Group visible under "All".
    await waitFor(() =>
      expect(screen.getByTestId("recall-group-MRD-2026-003-DLR-METRO-01")).toBeTruthy(),
    );
    // Switch to "Carried out" — group should hide (decision 4: shown only under All / Waiting).
    const sel = createWrapper(document.body).findSelect('[data-testid="queue-status-filter"]')!;
    await act(async () => sel.openDropdown());
    await act(async () => sel.selectOptionByValue("executed"));
    await waitFor(() =>
      expect(
        screen.queryByTestId("recall-group-MRD-2026-003-DLR-METRO-01"),
      ).toBeNull(),
    );
  });
});

// ─── d5: recall group card ────────────────────────────────────────────────────

// ─── Recall group response builder (module-level so FC3 tests can reuse it) ───

function makeRecallGroupResponse(opts: {
  dealerId?: string | null;
  disclosures?: string[];
  vins?: string[];
} = {}): QueueResponse {
  const {
    dealerId = "DLR-METRO-01",
    disclosures = ["Do not drive if the warning light is on.", "Schedule service within 30 days."],
    vins = ["VIN-REC-01", "VIN-REC-02"],
  } = opts;
  const memberIds = vins.map((v, i) => `R-${String(i + 1).padStart(3, "0")}`);
  const group = {
    groupType: "recall_booking",
    campaignId: "MRD-2026-003",
    dealerId,
    vehicleCount: vins.length,
    vins,
    memberIds,
    members: vins.map((v, i) => ({
      findingId: memberIds[i],
      vin: v,
      headline: `Book recall for ${v}`,
      item: "ITEM-1",
    })),
    disclosureTxt: disclosures,
  };
  return makePagedResponse([], { itemsTotal: 0, groups: [group] });
}

// ──────────────────────────────────────────────────────────────────────────────

describe("C2 d5 — recall group card from server groups field", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
    dealerOptionsMock.mockReturnValue({
      options: [
        { value: "DLR-METRO-01", label: "Metro Toyota" },
        { value: "DLR-CITY-02", label: "City Subaru" },
      ],
      status: "ready" as const,
      error: undefined,
    });
  });

  it("recall group card shows the dealer's name from useDealerOptions", async () => {
    (fetchQueue as Mock).mockResolvedValue(makeRecallGroupResponse());
    render(<ActionQueuePanel features={["recall"]} />);
    // The card should show "Metro Toyota" (name), not "DLR-METRO-01" (id).
    await waitFor(() => expect(screen.getByText(/metro toyota/i)).toBeTruthy());
  });

  it("recall group card shows vehicle count", async () => {
    (fetchQueue as Mock).mockResolvedValue(makeRecallGroupResponse({ vins: ["V1", "V2", "V3"] }));
    render(<ActionQueuePanel features={["recall"]} />);
    await waitFor(() =>
      expect(screen.getByTestId("recall-group-vehicle-count").textContent).toMatch(/3/),
    );
  });

  it("recall group card shows the VIN list", async () => {
    (fetchQueue as Mock).mockResolvedValue(
      makeRecallGroupResponse({ vins: ["VIN-REC-01", "VIN-REC-02"] }),
    );
    render(<ActionQueuePanel features={["recall"]} />);
    await waitFor(() => {
      expect(screen.getByText("VIN-REC-01")).toBeTruthy();
      expect(screen.getByText("VIN-REC-02")).toBeTruthy();
    });
  });

  it("recall group card shows each distinct disclosureTxt verbatim", async () => {
    const d1 = "Do not drive if the warning light is on.";
    const d2 = "Schedule service within 30 days.";
    (fetchQueue as Mock).mockResolvedValue(
      makeRecallGroupResponse({ disclosures: [d1, d2] }),
    );
    render(<ActionQueuePanel features={["recall"]} />);
    await waitFor(() => {
      expect(screen.getByText(d1)).toBeTruthy();
      expect(screen.getByText(d2)).toBeTruthy();
    });
  });

  it("recall group card approve opens RecallDealerPicker preselected to the group's dealer", async () => {
    (fetchQueue as Mock).mockResolvedValue(makeRecallGroupResponse());
    render(<ActionQueuePanel features={["recall"]} />);
    await waitFor(() => screen.findByText(/metro toyota/i));

    // Click the group-level "Approve" / "Schedule service" button.
    const approveBtn = screen.getByTestId("recall-group-approve-btn");
    fireEvent.click(approveBtn);

    // The RecallDealerPicker should appear pre-selected to DLR-METRO-01 (Metro Toyota).
    await waitFor(() =>
      expect(screen.getByTestId("recall-dealer-picker-selected").textContent).toMatch(
        /metro toyota/i,
      ),
    );
    // approveItem must not have been called yet.
    expect(approveItem).not.toHaveBeenCalled();
  });

  it("recall group confirm calls approveItem with dealer_id for each member", async () => {
    (fetchQueue as Mock).mockResolvedValue(
      makeRecallGroupResponse({ vins: ["V1", "V2"] }),
    );
    (approveItem as Mock).mockResolvedValue({
      decision: {},
      item: makeItem({ queueStatus: "approved" }),
    });
    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(/metro toyota/i);

    fireEvent.click(screen.getByTestId("recall-group-approve-btn"));
    await screen.findByTestId("recall-dealer-picker-selected");
    // Confirm the picker — simulated by clicking the confirm button.
    fireEvent.click(screen.getByTestId("recall-dealer-picker-confirm"));

    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    expect(approveItem).toHaveBeenCalledWith("R-001", { dealer_id: "DLR-METRO-01" });
    expect(approveItem).toHaveBeenCalledWith("R-002", { dealer_id: "DLR-METRO-01" });
  });

  it("recall group approve fires at most 4 concurrent approveItem calls", async () => {
    const VINS = Array.from({ length: 6 }, (_, i) => `VIN-${i}`);
    (fetchQueue as Mock).mockResolvedValue(
      makeRecallGroupResponse({ vins: VINS }),
    );

    let activeCalls = 0;
    let maxConcurrent = 0;
    (approveItem as Mock).mockImplementation(async () => {
      activeCalls++;
      maxConcurrent = Math.max(maxConcurrent, activeCalls);
      await new Promise<void>((r) => setTimeout(r, 20));
      activeCalls--;
      return { decision: {}, item: makeItem({ queueStatus: "approved" }) };
    });

    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(/metro toyota/i);

    fireEvent.click(screen.getByTestId("recall-group-approve-btn"));
    await screen.findByTestId("recall-dealer-picker-selected");
    fireEvent.click(screen.getByTestId("recall-dealer-picker-confirm"));

    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(6), { timeout: 2000 });
    expect(maxConcurrent).toBeLessThanOrEqual(4);
  });

  it("recall group shows per-VIN error for a failed member without hiding the others", async () => {
    const err = new QueueApiError(503, "avx_error");
    (fetchQueue as Mock).mockResolvedValue(
      makeRecallGroupResponse({ vins: ["V1", "V2"] }),
    );
    (approveItem as Mock)
      .mockResolvedValueOnce({ decision: {}, item: makeItem({ queueStatus: "approved" }) })
      .mockRejectedValueOnce(err);

    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(/metro toyota/i);
    fireEvent.click(screen.getByTestId("recall-group-approve-btn"));
    await screen.findByTestId("recall-dealer-picker-selected");
    fireEvent.click(screen.getByTestId("recall-dealer-picker-confirm"));

    // The error for V2 should appear keyed to its VIN.
    await waitFor(() =>
      expect(screen.getByTestId("recall-member-error-R-002")).toBeTruthy(),
    );
    // The group card remains visible (not hidden) so the operator can see the error.
    expect(screen.getByTestId("recall-group-MRD-2026-003-DLR-METRO-01")).toBeTruthy();
  });

  it("recall group approve button is hidden when canWrite is false", async () => {
    (useUserRole as Mock).mockReturnValue({
      isAdmin: false,
      isOperator: false,
      isViewer: true,
      isGuest: false,
      canWrite: false,
    });
    (fetchQueue as Mock).mockResolvedValue(makeRecallGroupResponse());
    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(/metro toyota/i);
    expect(screen.queryByTestId("recall-group-approve-btn")).toBeNull();
  });

  it("recall group null dealer shows 'no service centre assigned' label", async () => {
    (fetchQueue as Mock).mockResolvedValue(makeRecallGroupResponse({ dealerId: null }));
    render(<ActionQueuePanel features={["recall"]} />);
    await waitFor(() =>
      expect(screen.getByText(/no service centre assigned/i)).toBeTruthy(),
    );
  });
});

// ─── d4: VIN query hides group cards with no matching member VIN ───────────────

describe("C2 d4 — VIN query filters group cards client-side (decision 4)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
    vi.useFakeTimers();
  });
  afterEach(() => vi.useRealTimers());

  function makeRecallGroupFor(vins: string[]) {
    return {
      groupType: "recall_booking",
      campaignId: "MRD-2026-003",
      dealerId: "DLR-METRO-01",
      vehicleCount: vins.length,
      vins,
      memberIds: vins.map((_, i) => `R-${String(i + 1).padStart(3, "0")}`),
      members: vins.map((v, i) => ({
        findingId: `R-${String(i + 1).padStart(3, "0")}`,
        vin: v,
        headline: `Book recall for ${v}`,
        item: "ITEM-1",
      })),
      disclosureTxt: ["Do not drive if the warning light is on."],
    };
  }

  it("a recall group with a member VIN containing the query stays visible", async () => {
    const group = makeRecallGroupFor(["VIN-REC-01", "VIN-REC-02"]);
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([], { itemsTotal: 0, groups: [group] }),
    );
    render(<ActionQueuePanel features={["recall"]} />);
    // Initial load: advance all timers (fires debounce + initial fetch).
    await act(async () => vi.runAllTimersAsync());
    expect(fetchQueue).toHaveBeenCalledTimes(1);
    // Group visible before VIN query.
    expect(screen.getByTestId("recall-group-MRD-2026-003-DLR-METRO-01")).toBeTruthy();

    const input = screen.getByTestId("queue-vin-filter").querySelector("input")!;
    fireEvent.change(input, { target: { value: "VIN-REC" } });
    // Advance past the 400ms debounce.
    await act(async () => vi.advanceTimersByTimeAsync(500));

    // Debounce fired; fetchQueue called again with vin="VIN-REC".
    expect(fetchQueue).toHaveBeenCalledTimes(2);
    // Group card must still show: "VIN-REC" matches "VIN-REC-01" and "VIN-REC-02".
    expect(screen.getByTestId("recall-group-MRD-2026-003-DLR-METRO-01")).toBeTruthy();
  });

  it("a recall group with no member VIN containing the query is hidden", async () => {
    const group = makeRecallGroupFor(["VIN-A01", "VIN-A02"]);
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([], { itemsTotal: 0, groups: [group] }),
    );
    render(<ActionQueuePanel features={["recall"]} />);
    await act(async () => vi.runAllTimersAsync());
    expect(fetchQueue).toHaveBeenCalledTimes(1);
    // Group visible before VIN query.
    expect(screen.getByTestId("recall-group-MRD-2026-003-DLR-METRO-01")).toBeTruthy();

    const input = screen.getByTestId("queue-vin-filter").querySelector("input")!;
    fireEvent.change(input, { target: { value: "VIN-X" } });
    await act(async () => vi.advanceTimersByTimeAsync(500));

    // Debounce fired; fetchQueue called again; "VIN-X" matches neither member.
    expect(fetchQueue).toHaveBeenCalledTimes(2);
    // Group card must be hidden because no member VIN contains "VIN-X".
    expect(
      screen.queryByTestId("recall-group-MRD-2026-003-DLR-METRO-01"),
    ).toBeNull();
  });

  it("shows the VIN empty state when itemsTotal is 0 and no group passes the VIN filter", async () => {
    const group = makeRecallGroupFor(["VIN-A01", "VIN-A02"]);
    // Server returns 0 items + a group whose members don't match "VIN-X".
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([], { itemsTotal: 0, groups: [group] }),
    );
    render(<ActionQueuePanel features={["recall"]} />);
    await act(async () => vi.runAllTimersAsync());
    expect(fetchQueue).toHaveBeenCalledTimes(1);

    const input = screen.getByTestId("queue-vin-filter").querySelector("input")!;
    fireEvent.change(input, { target: { value: "VIN-X" } });
    await act(async () => vi.advanceTimersByTimeAsync(500));

    // After re-fetch: itemsTotal=0, no group visible → empty state shows.
    expect(fetchQueue).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("queue-vin-empty")).toBeTruthy();
  });
});

// ─── d6: fleet-health card shows every distinct disclosure ─────────────────────

describe("C2 d6 — fleet-health group card shows every distinct disclosure from server groups", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("fleet-health group card renders all distinct disclosureTxt values verbatim", async () => {
    const d1 = "STOP DRIVING: battery thermal event.";
    const d2 = "Do not charge indoors.";
    const fhGroup = {
      groupType: "fleet_health",
      key: "P0128\0loc-airport\0book_fleet_service",
      count: 2,
      memberIds: ["FH-001", "FH-002"],
      members: [
        { findingId: "FH-001", vin: "VIN-FH-1", headline: "Fleet health P0128 at airport" },
        { findingId: "FH-002", vin: "VIN-FH-2", headline: "Fleet health P0128 at airport" },
      ],
      // Server sends distinct disclosures; C2's FleetHealthGroupCard must render both.
      disclosureTxt: [d1, d2],
    };
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([], { itemsTotal: 0, groups: [fhGroup] }),
    );
    render(<ActionQueuePanel features={["health"]} />);
    await waitFor(() => {
      // Both disclosures must be shown (today only the first member's disclosure is shown).
      expect(screen.getByText(d1)).toBeTruthy();
      expect(screen.getByText(d2)).toBeTruthy();
    });
  });
});

// ─── d7: in-place merge ────────────────────────────────────────────────────────

describe("C2 d7 — approve/decline merges item in place, page cursor stays valid", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
    // Restore useUserRole to default (canWrite: true) since d5 overrides it for one test.
    (useUserRole as Mock).mockReturnValue({
      isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
    });
  });

  it("an approved item stays in the Waiting view with its new status; no re-fetch triggered by approve", async () => {
    const item = makeItem({ findingId: "FIND-TO-APPROVE" });
    const approved = { ...item, queueStatus: "approved" as const };
    // Provide a second response for the re-fetch that happens when the status filter changes.
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse([item], { itemsTotal: 1, groups: [] }))
      .mockResolvedValueOnce(makePagedResponse([item], { itemsTotal: 1, groups: [] })); // re-fetch on filter
    (approveItem as Mock).mockResolvedValueOnce({ decision: {}, item: approved });

    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Cost anomaly on VIN-001");

    // With Status filter = "Waiting" (pending only), the item is visible.
    // F1 fix: switching status triggers a server re-fetch (call #2).
    const sel = createWrapper(document.body).findSelect('[data-testid="queue-status-filter"]')!;
    await act(async () => sel.openDropdown());
    await act(async () => sel.selectOptionByValue("pending"));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));

    fireEvent.click(await screen.findByRole("button", { name: /^approve$/i }));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(1));

    // After approve: item should still be in the DOM with new status (not removed).
    // Decision 7: "a row decided under Waiting shows its new status until the next fetch".
    await waitFor(() =>
      expect(screen.getByText("Cost anomaly on VIN-001")).toBeTruthy(),
    );
    // Suggestion: also assert the item shows its new "Approved" status text.
    await waitFor(() =>
      expect(screen.getByText(/approved/i)).toBeTruthy(),
    );
    // No 3rd fetchQueue call — approve is in-place merge only (no re-fetch from approve).
    expect(fetchQueue).toHaveBeenCalledTimes(2);
  });
});

// ─── d8: fallback to view=full on 400 invalid_filter ─────────────────────────

describe("C2 d8 — fallback to view=full when view=page returns 400 invalid_filter", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
    (useUserRole as Mock).mockReturnValue({
      isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
    });
  });

  it("a 400 invalid_filter response causes the panel to fall back to view=full for its lifetime", async () => {
    const errInvalidFilter = new QueueApiError(400, "invalid_filter");
    // Full-view response (no nextCursor, no itemsTotal from server):
    const fullResp: QueueResponse = {
      queueState: "data",
      checkedAt: "2026-10-28T17:00:00Z",
      asOf: "2026-10-28T16:59:00Z",
      fleetsChecked: 1,
      items: [makeItem()],
      summary: {
        total: 1,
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
    (fetchQueue as Mock)
      .mockRejectedValueOnce(errInvalidFilter) // view=page attempt
      .mockResolvedValue(fullResp);            // view=full fallback

    const { rerender } = render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));

    // Second call must NOT have view=page.
    const fallbackCall = (fetchQueue as Mock).mock.calls[1][0] as Record<string, unknown>;
    expect(fallbackCall.view).not.toBe("page");

    // The panel renders the full-view item.
    await waitFor(() => screen.getByText("Cost anomaly on VIN-001"));

    // d8-lifetime (invalid_filter path, P3e): after the invalid_filter fallback, the panel
    // stays on view=full for its lifetime for the same fleet+features. Status filter and VIN
    // filter changes are client-side only (no new fetch). A fleet change fetches view=full for
    // the new fleet (not view=page). The FC4 d8-lifetime test covers the nonPagedFallback
    // (200 without view:page) path. FC5 W3 fix: nonPagedFallback is scoped to fleet+features.
    // Status filter: local filtering, no new fetch.
    const sel = createWrapper(document.body).findSelect('[data-testid="queue-status-filter"]')!;
    await act(async () => sel.openDropdown());
    await act(async () => sel.selectOptionByValue("executed"));
    await new Promise((r) => setTimeout(r, 50));
    const afterStatus = (fetchQueue as Mock).mock.calls.length;
    // VIN filter: client-side filtering, no new fetch after debounce.
    const vinInput = screen.getByTestId("queue-vin-filter").querySelector("input")!;
    fireEvent.change(vinInput, { target: { value: "VIN-001" } });
    await new Promise((r) => setTimeout(r, 600));
    const afterVin = (fetchQueue as Mock).mock.calls.length;
    // Fleet change: must trigger a view=full (not view=page) fetch for FLEET-B.
    (useFleetFilter as Mock).mockReturnValue({ selectedFleetId: "FLEET-B", setSelectedFleetId: mockSetSelectedFleetId });
    rerender(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    const thirdCall = (fetchQueue as Mock).mock.calls[2][0] as Record<string, unknown>;
    expect({ afterStatus, afterVin, thirdView: thirdCall.view ?? null, thirdFleet: thirdCall.fleetId })
      .toEqual({ afterStatus: 2, afterVin: 2, thirdView: null, thirdFleet: "FLEET-B" });
  });
});

// ─── F5: remove hidden queue-items-total span (tests read Header counter) ────

describe("F5 — no hidden queue-items-total span; header shows itemsTotal", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("the hidden queue-items-total span must not exist (F5 span removal)", async () => {
    (fetchQueue as Mock).mockResolvedValueOnce(makePagedResponse(tenItems(), { itemsTotal: 47 }));
    render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() =>
      expect(document.body.textContent).toContain("(47)"),
    );
    // The span should NOT exist after F5 fix; test is RED while span is still present.
    expect(document.querySelector('[data-testid="queue-items-total"]')).toBeNull();
  });
});

// ─── F5: openEnd while nextCursor is non-null (decision 2) ───────────────────
// openEnd=true adds a "..." ellipsis indicator beyond the last numbered page.
// With cursor pre-loading the navigation button is already available via pagesCount;
// the "..." is a visual-only hint.  We verify the derived behaviour indirectly:
// after the last page (nextCursor=null) the next-page button must be DISABLED.
// Mutation coverage: see mutations-C2.md entry for openEnd.

describe("F5 — openEnd: next-page button disabled on last page (nextCursor=null)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
    (useUserRole as Mock).mockReturnValue({
      isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
    });
  });

  it("next-page button is disabled after fetching the last page (nextCursor=null)", async () => {
    const C1 = "cursor-p1";
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: C1, itemsTotal: 20 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: null, itemsTotal: 20 }));
    render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));

    // Navigate to page 2 (last page: nextCursor=null).
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));

    // On page 2 = pagesCount=2, nextCursor=null → openEnd=false, last page.
    // Cloudscape shows the arrow as disabled (not absent).
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /next page/i })).toBeDisabled(),
    );
  });
});

// ─── F3: paged VIN empty state includes "Clear fleet filter" button ──────────

describe("F3 — paged VIN empty state includes 'Clear fleet filter' when a fleet is selected", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
    mockSetSelectedFleetId.mockReset();
    vi.useFakeTimers();
  });
  afterEach(() => vi.useRealTimers());

  it("shows queue-clear-fleet-filter button in page mode when VIN finds nothing and a fleet is selected", async () => {
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([], { itemsTotal: 0, groups: [] }),
    );
    render(<ActionQueuePanel features={["cost"]} />);
    await act(async () => vi.runAllTimersAsync());
    expect(fetchQueue).toHaveBeenCalledTimes(1);

    // Type a VIN that returns 0 results.
    const input = screen.getByTestId("queue-vin-filter").querySelector("input")!;
    fireEvent.change(input, { target: { value: "NOMATCH" } });
    await act(async () => vi.advanceTimersByTimeAsync(500));
    // Flush the async fetchQueue promise.
    await act(async () => {});

    // After debounce: re-fetch with vin=NOMATCH returns 0 items.
    // Switch to real timers so we can use waitFor safely.
    vi.useRealTimers();
    await waitFor(() => screen.getByTestId("queue-vin-empty"));
    // The "Clear fleet filter" button must appear (F3 fix).
    expect(screen.getByTestId("queue-clear-fleet-filter")).toBeTruthy();
  });
});

// ─── F4: MoveLocationPairCard gets "from → to" label, not raw NUL key ────────

describe("F4 — move-pair group card label is 'from → to', not the raw NUL-joined key", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("move-pair group card shows 'LOC-ALPHA → LOC-BETA', not 'LOC-ALPHA\\0LOC-BETA'", async () => {
    const mpGroup = {
      groupType: "move_pair",
      key: "LOC-ALPHA\0LOC-BETA",
      count: 2,
      memberIds: ["MP-001", "MP-002"],
      members: [
        {
          findingId: "MP-001",
          vin: null,
          headline: "Move 2 vehicles from Alpha Hub to Beta Depot: week 44",
          computedAt: "2026-10-28T10:00:00Z",
          confidence: "high",
          location: { fromLocationId: "LOC-ALPHA", toLocationId: "LOC-BETA" },
          recommendedAction: {
            actionKind: "move_vehicles",
            targetSystem: "fleet-ops",
            parameters: { forecast_week: "2026-W44", vehicle_vins: ["VIN-1"] },
            estimatedValueUsd: 100,
            estimatedValueBasis: null,
          },
          informational: false,
        },
        {
          findingId: "MP-002",
          vin: null,
          headline: "Move 3 vehicles from Alpha Hub to Beta Depot: week 45",
          computedAt: "2026-10-28T10:00:00Z",
          confidence: "high",
          location: { fromLocationId: "LOC-ALPHA", toLocationId: "LOC-BETA" },
          recommendedAction: {
            actionKind: "move_vehicles",
            targetSystem: "fleet-ops",
            parameters: { forecast_week: "2026-W45", vehicle_vins: ["VIN-2", "VIN-3"] },
            estimatedValueUsd: 120,
            estimatedValueBasis: null,
          },
          informational: false,
        },
      ],
      disclosureTxt: [],
    };
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([], { itemsTotal: 0, groups: [mpGroup] }),
    );
    render(<ActionQueuePanel features={["rebalancing"]} />);
    await waitFor(() =>
      expect(screen.getByTestId("move-pair-label")).toBeTruthy(),
    );
    const label = screen.getByTestId("move-pair-label");
    // Must show "LOC-ALPHA → LOC-BETA", never the raw NUL-joined key.
    expect(label.textContent).toBe("LOC-ALPHA → LOC-BETA");
    expect(label.textContent).not.toContain("\0");
  });

  it("gap group label shows the locationId (no fromLocationId)", async () => {
    const gapGroup = {
      groupType: "move_pair",
      key: "GAP-LOC-01",
      count: 2,
      memberIds: ["GAP-001", "GAP-002"],
      members: [
        {
          findingId: "GAP-001",
          vin: null,
          headline: "Rebalancing gap at GAP-LOC-01: week 44",
          computedAt: "2026-10-28T10:00:00Z",
          confidence: "high",
          location: { locationId: "GAP-LOC-01" },
          recommendedAction: null,
          informational: true,
        },
        {
          findingId: "GAP-002",
          vin: null,
          headline: "Rebalancing gap at GAP-LOC-01: week 45",
          computedAt: "2026-10-28T10:00:00Z",
          confidence: "high",
          location: { locationId: "GAP-LOC-01" },
          recommendedAction: null,
          informational: true,
        },
      ],
      disclosureTxt: [],
    };
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([], { itemsTotal: 0, groups: [gapGroup] }),
    );
    render(<ActionQueuePanel features={["rebalancing"]} />);
    await waitFor(() => expect(screen.getByTestId("move-pair-label")).toBeTruthy());
    // Gap label: locationId, not the raw key.
    expect(screen.getByTestId("move-pair-label").textContent).toBe("GAP-LOC-01");
  });
});

// ─── F1: statusFilter on page 1 must trigger a server re-fetch (not client-side only) ──

describe("F1 — status filter on page 1 triggers server re-fetch with new status", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("changing Status filter on page 1 sends a new fetch with the updated status (not client-side only)", async () => {
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse(tenItems(), { itemsTotal: 10 }));
    render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));

    // Change status filter — must trigger a re-fetch (not just client-side filter).
    const sel = createWrapper(document.body).findSelect('[data-testid="queue-status-filter"]')!;
    await act(async () => sel.openDropdown());
    await act(async () => sel.selectOptionByValue("pending"));

    await waitFor(() =>
      expect(fetchQueue).toHaveBeenCalledWith(
        expect.objectContaining({ status: "pending" }),
      ),
    );
    // Must be exactly 2 calls (initial + filter change).
    expect(fetchQueue).toHaveBeenCalledTimes(2);
  });

  it("status filter change on page 1 resets cursor stack (no stale cursor)", async () => {
    // Even on page 1, any pre-loaded cursors should be cleared on filter change.
    const CURSOR = "pre-loaded-cursor";
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: CURSOR, itemsTotal: 20 }))
      .mockResolvedValue(makePagedResponse(tenItems(), { itemsTotal: 10 }));
    render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));

    const sel = createWrapper(document.body).findSelect('[data-testid="queue-status-filter"]')!;
    await act(async () => sel.openDropdown());
    await act(async () => sel.selectOptionByValue("pending"));

    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    const lastCall = (fetchQueue as Mock).mock.lastCall?.[0] as Record<string, unknown>;
    // Re-fetch from page 1 — must have no cursor.
    expect(lastCall?.cursor).toBeUndefined();
    expect(lastCall?.status).toBe("pending");
  });
});

// ─── F2: fleet / features change resets cursor stack before fetching ──────────

describe("F2 — fleet or features change resets cursor stack to page 1 immediately", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("features change while on page 2 resets to page 1 (no stale cursor in first new fetch)", async () => {
    const CURSOR = "page2-cursor";
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: CURSOR, itemsTotal: 20 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: CURSOR, itemsTotal: 20 }))
      .mockResolvedValue(makePagedResponse(tenItems(), { itemsTotal: 10 }));
    const { rerender } = render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));

    // Navigate to page 2.
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));

    // Change features → should reset cursor and fetch page 1 for new features.
    rerender(<ActionQueuePanel features={["recall"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));

    // The first fetch after the features change must NOT carry the stale page-2 cursor.
    const call3 = (fetchQueue as Mock).mock.calls[2][0] as Record<string, unknown>;
    expect(call3.cursor).toBeUndefined();
  });

  it("fleet change while on page 2 resets to page 1 (no stale cursor sent)", async () => {
    const CURSOR = "page2-cursor-fleet";
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: CURSOR, itemsTotal: 20 }))
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: CURSOR, itemsTotal: 20 }))
      .mockResolvedValue(makePagedResponse(tenItems(), { itemsTotal: 10 }));

    // Render with initial fleet FLEET-A.
    (useFleetFilter as Mock).mockReturnValue({
      selectedFleetId: "FLEET-A",
      setSelectedFleetId: mockSetSelectedFleetId,
    });
    const { rerender } = render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));

    // Navigate to page 2.
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));

    // Simulate fleet change: update mock and rerender.
    (useFleetFilter as Mock).mockReturnValue({
      selectedFleetId: "FLEET-B",
      setSelectedFleetId: mockSetSelectedFleetId,
    });
    rerender(<ActionQueuePanel features={["cost"]} />);

    // The first fetch after the fleet change must NOT carry the stale page-2 cursor.
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    const call3 = (fetchQueue as Mock).mock.calls[2][0] as Record<string, unknown>;
    expect(call3.cursor).toBeUndefined();
  });
});

// ─── FC3 Critical — ungrouped recall rows each offer Approve in paged mode ───
//
// RED before fix: groupedIds (client-side key) contains both ids because they
// share (campaign_id, item). actionsColumn returns null for both → 0 Approve buttons.
// GREEN after fix: in paged mode the client-side group-id sets are empty.

describe("FC3 Critical — server-ungrouped recall rows in paged mode each show Approve", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("two ungrouped recall rows with same campaign/item but different dealers each show Approve", async () => {
    // Both share the client-side recall key (campaign_id, item) but have different
    // dealer_ids. The server sent them in `items` (not `groups`) — it decided NOT
    // to group them. In paged mode the panel must NOT apply its own grouping and
    // must show an individual Approve button for each row.
    const recallEv = (vin: string) => [
      {
        kind: "recall.item",
        source: null,
        value: { campaign_id: "MRD-X", item: "ITEM-X", attempt: 1 },
        computedAt: null as unknown as string,
        provenance: null,
        vin,
      },
    ];
    const rowA = makeItem({
      findingId: "FC3-RA",
      vin: "VIN-RA",
      headline: "Book recall VIN-RA",
      feature: "recall",
      findingKind: "recall.booking",
      agentId: "agent-fi-recall-warranty",
      evidence: recallEv("VIN-RA"),
      evidenceTotal: 1,
      recommendedAction: {
        actionKind: "book_recall_service",
        targetSystem: "dms",
        parameters: { dealer_id: "DLR-ALPHA" },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
    });
    const rowB = makeItem({
      findingId: "FC3-RB",
      vin: "VIN-RB",
      headline: "Book recall VIN-RB",
      feature: "recall",
      findingKind: "recall.booking",
      agentId: "agent-fi-recall-warranty",
      evidence: recallEv("VIN-RB"),
      evidenceTotal: 1,
      recommendedAction: {
        actionKind: "book_recall_service",
        targetSystem: "dms",
        parameters: { dealer_id: "DLR-BETA" },
        estimatedValueUsd: null,
        estimatedValueBasis: null,
      },
    });
    // Server sends both in `items` (ungrouped). `groups` is empty — the server
    // already handled grouping; there are no groups for these two items.
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse([rowA, rowB], { groups: [] }));
    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByTestId("headline-FC3-RA");
    await screen.findByTestId("headline-FC3-RB");
    // Both rows must render their individual Approve button.
    expect(screen.queryAllByRole("button", { name: "Approve" }).length).toBe(2);
  });
});

// ─── FC3 W2 — fleet change on page 1 resets the cursor stack ──────────────────
//
// RED before fix: page 1 response's cursor stack update is guarded by
// `prev.length < 2`; if the previous fleet already populated index 1, it's kept.
// The "Next page" button remains enabled with a stale cursor from the prior fleet.
// GREEN after fix: page 1 always rebuilds the stack from the fresh response.

describe("FC3 W2 — fleet change on page 1 trims the stale cursor stack", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("after a fleet change on page 1, a one-page fleet offers no next page", async () => {
    // FLEET-A: 10 items with a next-page cursor (implies ≥2 pages).
    // FLEET-B: 3 items, no next-page cursor (only one page).
    // After switching to FLEET-B while still on page 1, the Pagination must
    // offer only 1 page (no "Next page" button, or the button must be disabled).
    const CURSOR_A = "fleetA-page2-cursor";
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(tenItems(), { nextCursor: CURSOR_A, itemsTotal: 20 }))
      .mockResolvedValue(makePagedResponse(tenItems().slice(0, 3), { nextCursor: null, itemsTotal: 3 }));

    (useFleetFilter as Mock).mockReturnValue({
      selectedFleetId: "FLEET-A",
      setSelectedFleetId: mockSetSelectedFleetId,
    });
    const { rerender } = render(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1));
    await screen.findByTestId("headline-FIND-000");

    // Simulate fleet change to FLEET-B (still on page 1).
    (useFleetFilter as Mock).mockReturnValue({
      selectedFleetId: "FLEET-B",
      setSelectedFleetId: mockSetSelectedFleetId,
    });
    rerender(<ActionQueuePanel features={["cost"]} />);

    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("headline-FIND-000");

    // FLEET-B returned nextCursor=null: only 1 page.
    // The stale page-2 cursor from FLEET-A must be gone; Next must be disabled.
    const nextBtn = screen.getByRole("button", { name: /next page/i });
    expect((nextBtn as HTMLButtonElement).disabled).toBe(true);
  });
});

// ─── FC3 W1 — approved group state persists across page changes ───────────────
//
// RED before fix: loading early-return unmounts group cards; their local `done`
// state is lost; page 2 remounts the card from stale serverGroups with all
// members pending again.
// GREEN after fix: panel-level decidedGroupMemberIds set persists; serverGroups
// members are filtered by it before the card is rendered.

describe("FC3 W1 — approved group does not re-appear after page change", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
    (approveItem as Mock).mockReset();
    (useUserRole as Mock).mockReturnValue({
      isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
    });
    dealerOptionsMock.mockReturnValue({
      options: [{ value: "DLR-METRO-01", label: "Metro Toyota" }],
      status: "ready" as const,
      error: undefined as string | undefined,
    });
  });

  it("a recall group approved on page 1 stays hidden after navigating to page 2", async () => {
    const group = {
      groupType: "recall_booking",
      campaignId: "MRD-1",
      dealerId: "DLR-METRO-01",
      vehicleCount: 2,
      vins: ["V1", "V2"],
      memberIds: ["FC3-G1", "FC3-G2"],
      members: [
        { findingId: "FC3-G1", vin: "V1", headline: "Recall V1", item: "ITEM-1" },
        { findingId: "FC3-G2", vin: "V2", headline: "Recall V2", item: "ITEM-1" },
      ],
      disclosureTxt: [],
    };
    const ten = tenItems();
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(ten, { nextCursor: "c2", groups: [group], itemsTotal: 20 }))
      .mockResolvedValueOnce(makePagedResponse(ten, { nextCursor: null, groups: null, itemsTotal: 20 }));
    (approveItem as Mock).mockResolvedValue({
      decision: {},
      item: makeItem({ queueStatus: "approved" as const }),
    });

    render(<ActionQueuePanel features={["recall"]} />);

    // Approve the group (both members).
    fireEvent.click(await screen.findByTestId("recall-group-approve-btn"));
    fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));
    // Card disappears once all members are approved.
    await waitFor(() =>
      expect(screen.queryByTestId("recall-group-MRD-1-DLR-METRO-01")).toBeNull(),
    );

    // Navigate to page 2.
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("headline-FIND-000");

    // The approved group must NOT reappear on page 2 even though serverGroups
    // is reused (page 2 sends groups:null) with the approved members still in it.
    expect(screen.queryByTestId("recall-group-MRD-1-DLR-METRO-01")).toBeNull();
  });

  it("a partly approved recall group keeps only its undecided members after a page change", async () => {
    // Pins the one source of truth: the card's done state is seeded from the panel's
    // decided set, so a member approved on page 1 doesn't come back on page 2.
    const group = {
      groupType: "recall_booking",
      campaignId: "MRD-1",
      dealerId: "DLR-METRO-01",
      vehicleCount: 3,
      vins: ["V1", "V2", "V3"],
      memberIds: ["FC3-P1", "FC3-P2", "FC3-P3"],
      members: [
        { findingId: "FC3-P1", vin: "V1", headline: "Recall V1", item: "ITEM-1" },
        { findingId: "FC3-P2", vin: "V2", headline: "Recall V2", item: "ITEM-1" },
        { findingId: "FC3-P3", vin: "V3", headline: "Recall V3", item: "ITEM-1" },
      ],
      disclosureTxt: [],
    };
    const ten = tenItems();
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makePagedResponse(ten, { nextCursor: "c2", groups: [group], itemsTotal: 20 }))
      .mockResolvedValueOnce(makePagedResponse(ten, { nextCursor: null, groups: null, itemsTotal: 20 }));
    (approveItem as Mock).mockImplementation(async (id: string) => {
      if (id === "FC3-P1") return { decision: {}, item: makeItem({ findingId: id, vin: "V1", queueStatus: "approved" as const }) };
      throw new QueueApiError(503, "avx_error");
    });

    render(<ActionQueuePanel features={["recall"]} />);
    fireEvent.click(await screen.findByTestId("recall-group-approve-btn"));
    fireEvent.click(await screen.findByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(3));
    await waitFor(() =>
      expect(screen.getByTestId("recall-group-vehicle-count").textContent).toMatch(/\b2\b/),
    );

    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("headline-FIND-000");

    expect(screen.getByTestId("recall-group-vehicle-count").textContent).toMatch(/\b2\b/);
    expect(screen.queryByTestId("recall-group-vin-V1")).toBeNull();
    expect(screen.getByTestId("recall-group-vin-V2")).toBeTruthy();
    expect(screen.getByTestId("recall-group-vin-V3")).toBeTruthy();
  });
});

// ─── FC3 W3 — recall group error names the VIN; approved drops from count ─────
//
// RED before fix: errors show only errorSentence text (no VIN); approved members
// stay in the count; "Approve all vehicles" is disabled when 1 member remains.
// GREEN after fix: error includes VIN; approved VINs leave the count;
// button stays enabled for a single-member retry.

describe("FC3 W3 — recall group error shows VIN, approved drops from count, single-member retry", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
    (approveItem as Mock).mockReset();
    dealerOptionsMock.mockReturnValue({
      options: [{ value: "DLR-METRO-01", label: "Metro Toyota" }],
      status: "ready" as const,
      error: undefined as string | undefined,
    });
  });

  it("an error names the failed member's VIN", async () => {
    const err = new QueueApiError(503, "avx_error");
    // Members: R-001 = VIN "V-FAIL" (will fail), R-002 = VIN "V-OK" (will succeed).
    (fetchQueue as Mock).mockResolvedValue(
      makeRecallGroupResponse({ vins: ["V-FAIL", "V-OK"] }),
    );
    // First approveItem call (for R-001 / V-FAIL) rejects; second (R-002) succeeds.
    (approveItem as Mock)
      .mockRejectedValueOnce(err)
      .mockResolvedValueOnce({ decision: {}, item: makeItem({ queueStatus: "approved" as const }) });

    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(/metro toyota/i);
    fireEvent.click(screen.getByTestId("recall-group-approve-btn"));
    fireEvent.click(screen.getByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));

    // The error for the failed member must include the VIN "V-FAIL".
    await waitFor(() => {
      const errEls = document.querySelectorAll('[data-testid^="recall-member-error-"]');
      expect(errEls.length).toBeGreaterThan(0);
      const errText = Array.from(errEls).map((el) => el.textContent ?? "").join(" ");
      expect(errText).toContain("V-FAIL");
    });
  });

  it("approved member drops from the vehicle count", async () => {
    // R-001 (VA) approves; R-002 (VB) fails.
    (fetchQueue as Mock).mockResolvedValue(
      makeRecallGroupResponse({ vins: ["VA", "VB"] }),
    );
    (approveItem as Mock)
      .mockResolvedValueOnce({ decision: {}, item: makeItem({ vin: "VA", queueStatus: "approved" as const }) })
      .mockRejectedValueOnce(new QueueApiError(503, "avx_error"));

    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(/metro toyota/i);
    fireEvent.click(screen.getByTestId("recall-group-approve-btn"));
    fireEvent.click(screen.getByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));

    // After R-001 approves, the vehicle count should drop to 1 (VA approved, VB pending).
    await waitFor(() =>
      expect(screen.getByTestId("recall-group-vehicle-count").textContent).toMatch(/\b1\b/),
    );
  });

  it("approve button stays enabled when exactly one failed member remains (retry path)", async () => {
    // R-001 (VA) approves; R-002 (VB) fails. The card should stay with 1 member
    // and the approve button must be enabled for a retry.
    (fetchQueue as Mock).mockResolvedValue(
      makeRecallGroupResponse({ vins: ["VA", "VB"] }),
    );
    (approveItem as Mock)
      .mockResolvedValueOnce({ decision: {}, item: makeItem({ queueStatus: "approved" as const }) })
      .mockRejectedValueOnce(new QueueApiError(503, "avx_error"));

    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByText(/metro toyota/i);
    fireEvent.click(screen.getByTestId("recall-group-approve-btn"));
    fireEvent.click(screen.getByTestId("recall-dealer-picker-confirm"));
    await waitFor(() => expect(approveItem).toHaveBeenCalledTimes(2));

    // "Approve all vehicles" must still be visible and enabled for the retry.
    await waitFor(() => {
      const btn = screen.queryByTestId("recall-group-approve-btn");
      expect(btn).not.toBeNull();
      expect((btn as HTMLButtonElement).disabled).toBe(false);
    });
  });
});

// ─── FC3 W4 — useDealerOptions called once by panel, not once per card ────────
//
// RED before fix: each RecallServerGroupCard calls useDealerOptions(true)
// independently; with 2 groups, the hook is called 2× per render cycle.
// With first call → full roster, second call → empty roster, card 2 shows the
// id fallback rather than the dealer name.
// GREEN after fix: panel calls useDealerOptions once; both cards receive the
// same dealer options as a prop.

describe("FC3 W4 — useDealerOptions is called from the panel, not from each card", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("both recall group cards show the dealer name even when only the first enabled=true call returns options", async () => {
    // Track enabled=true invocations; second+ such call returns empty options.
    // This discriminates "one panel call" (both cards get same result) from
    // "one call per card" (card 2 gets empty → shows id fallback).
    let enabledTrueCount = 0;
    dealerOptionsMock.mockImplementation((enabled?: boolean) => {
      if (enabled !== false) {
        enabledTrueCount++;
        if (enabledTrueCount > 1) {
          // Second enabled=true call: return empty roster.
          return { options: [], status: "ready" as const, error: undefined as string | undefined };
        }
      }
      return { options: [{ value: "DLR-METRO-01", label: "Metro Toyota" }], status: "ready" as const, error: undefined as string | undefined };
    });

    const g1 = {
      groupType: "recall_booking", campaignId: "MRD-W4A", dealerId: "DLR-METRO-01",
      vehicleCount: 2, vins: ["V1", "V2"], memberIds: ["W4-1", "W4-2"],
      members: [
        { findingId: "W4-1", vin: "V1", headline: "h1", item: "I" },
        { findingId: "W4-2", vin: "V2", headline: "h2", item: "I" },
      ],
      disclosureTxt: [],
    };
    const g2 = {
      groupType: "recall_booking", campaignId: "MRD-W4B", dealerId: "DLR-METRO-01",
      vehicleCount: 2, vins: ["V3", "V4"], memberIds: ["W4-3", "W4-4"],
      members: [
        { findingId: "W4-3", vin: "V3", headline: "h3", item: "J" },
        { findingId: "W4-4", vin: "V4", headline: "h4", item: "J" },
      ],
      disclosureTxt: [],
    };
    (fetchQueue as Mock).mockResolvedValue(makePagedResponse([], { groups: [g1, g2], itemsTotal: 0 }));

    render(<ActionQueuePanel features={["recall"]} />);

    // Both cards must show "Metro Toyota", not "DLR-METRO-01" (id fallback).
    // If useDealerOptions is called per-card, card 2 gets empty options → shows id.
    // If called once from panel, both get the first result → show "Metro Toyota".
    await waitFor(() => {
      const dealerEls = screen.queryAllByTestId("recall-group-dealer");
      expect(dealerEls.length).toBe(2);
      dealerEls.forEach((el) =>
        expect(el.textContent).toBe("Metro Toyota"),
      );
    });
  });
});

// ─── FC3 W5 — superseded VIN query answer is not shown ────────────────────────
//
// The `if (ctrl.signal.aborted) return;` guard in the paged fetch effect prevents
// a slow response from overwriting the result of a more recent request.
// This test pins that guard: without it, the test would show items from the stale
// fleet-A response even after fleet-B's response has rendered.

describe("FC3 W5 — stale (aborted) response does not overwrite the current page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("a response that arrives after its request was aborted (fleet changed) is discarded", async () => {
    // Slow fetch for FLEET-A: will resolve AFTER FLEET-B's response.
    let resolveSlowA!: (r: QueueResponse) => void;
    const slowA = new Promise<QueueResponse>((r) => { resolveSlowA = r; });

    const fastBItems = [
      makeItem({ findingId: "FLEET-B-ITEM", headline: "Fleet B headline" }),
    ];
    const fastBResp = makePagedResponse(fastBItems, { itemsTotal: 1, groups: [] });

    (fetchQueue as Mock)
      .mockReturnValueOnce(slowA)       // FLEET-A fetch (will be aborted by the signal)
      .mockResolvedValueOnce(fastBResp); // FLEET-B fetch

    (useFleetFilter as Mock).mockReturnValue({
      selectedFleetId: "FLEET-A",
      setSelectedFleetId: mockSetSelectedFleetId,
    });
    const { rerender } = render(<ActionQueuePanel features={["cost"]} />);

    // While FLEET-A's fetch is in-flight, switch to FLEET-B.
    (useFleetFilter as Mock).mockReturnValue({
      selectedFleetId: "FLEET-B",
      setSelectedFleetId: mockSetSelectedFleetId,
    });
    rerender(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));

    // FLEET-B renders; now resolve FLEET-A's slow fetch (stale, already aborted).
    resolveSlowA(
      makePagedResponse(
        [makeItem({ findingId: "FLEET-A-STALE", headline: "Fleet A stale headline" })],
        { itemsTotal: 1, groups: [] },
      ),
    );

    // Give any spurious state update a chance to render.
    await waitFor(() => screen.findByTestId("headline-FLEET-B-ITEM"));
    await new Promise<void>((r) => setTimeout(r, 50));

    // FLEET-B's item must show; the stale FLEET-A item must NOT appear.
    expect(screen.getByTestId("headline-FLEET-B-ITEM")).toBeTruthy();
    expect(screen.queryByTestId("headline-FLEET-A-STALE")).toBeNull();
  });
});

// ─── FC3 W6 — group-card disclosures pinned with textContent (verbatim) ───────
//
// Prior tests used getByText() which normalises whitespace: a mutation that
// renders {txt.replace(/\s+/g," ").trim()} passes getByText but fails textContent.toBe.
// These tests use fixtures with intentional double-spaces and trailing spaces.

describe("FC3 W6 — recall group disclosure textContent is byte-for-byte verbatim", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
    dealerOptionsMock.mockReturnValue({
      options: [{ value: "DLR-METRO-01", label: "Metro Toyota" }],
      status: "ready" as const,
      error: undefined as string | undefined,
    });
  });

  it("recall group disclosures render byte-for-byte including double spaces and trailing space", async () => {
    // Fixtures contain intentional double spaces and trailing space.
    const d1 = "Do not  drive if the warning  light is on.";
    const d2 = "Schedule  service within 30 days. ";
    (fetchQueue as Mock).mockResolvedValue(
      makeRecallGroupResponse({ disclosures: [d1, d2] }),
    );
    render(<ActionQueuePanel features={["recall"]} />);
    await screen.findByTestId("recall-group-disclosure");
    const el0 = screen.getByTestId("recall-group-disclosure");
    const el1 = screen.getByTestId("recall-group-disclosure-1");
    expect(el0.textContent).toBe(d1);
    expect(el1.textContent).toBe(d2);
  });
});

describe("FC3 W6 — fleet-health group disclosure textContent is byte-for-byte verbatim", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockReset();
  });

  it("fleet-health group disclosures render byte-for-byte including double spaces and trailing space", async () => {
    const d1 = "STOP  DRIVING: battery thermal event.";
    const d2 = "Do not charge  indoors. ";
    const fhGroup = {
      groupType: "fleet_health",
      key: "P0128\0loc-airport\0book_fleet_service",
      count: 2,
      memberIds: ["FH-FC3-1", "FH-FC3-2"],
      members: [
        { findingId: "FH-FC3-1", vin: "VIN-FH-1", headline: "FH at airport" },
        { findingId: "FH-FC3-2", vin: "VIN-FH-2", headline: "FH at airport" },
      ],
      disclosureTxt: [d1, d2],
    };
    (fetchQueue as Mock).mockResolvedValue(
      makePagedResponse([], { itemsTotal: 0, groups: [fhGroup] }),
    );
    render(<ActionQueuePanel features={["health"]} />);
    await screen.findByTestId("fh-group-disclosure");
    const el0 = screen.getByTestId("fh-group-disclosure");
    const el1 = screen.getByTestId("fh-group-disclosure-1");
    expect(el0.textContent).toBe(d1);
    expect(el1.textContent).toBe(d2);
  });
});
