// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED tests for spec 2026-10-29-fi-agent-activity-paging D4:
//   The /fleet-intelligence/activity screen: paged table, cursor navigation,
//   loading state, filters, states.
//
// All tests fail against the stub AgentActivityPage because:
//   R1: stub never calls fetchQueue with view=activity&limit=50
//   R2: stub renders no Pagination, Table, counter or header
//   R3: page turn logic doesn't exist → loading state, cursor, filters untested
//   R4: states (unavailable, 403, empty, no-match) not handled

import React from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

// ─── Module mocks ──────────────────────────────────────────────────────────────

vi.mock("../../action-queue/actionQueueApi", () => ({
  fetchQueue: vi.fn(),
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

vi.mock("../../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({
    selectedFleetId: "demo-rental-carshare",
    setSelectedFleetId: vi.fn(),
  })),
}));

// ─── Imports after mocks ───────────────────────────────────────────────────────

import { fetchQueue, QueueApiError } from "../../action-queue/actionQueueApi";
import { useFleetFilter } from "../../../fleet-filter/FleetFilter";
import AgentActivityPage from "../AgentActivityPage";
import type { ActivityEvent, QueueResponse } from "../../action-queue/actionQueueApi";

// ─── Fixtures ─────────────────────────────────────────────────────────────────

const AS_OF = "2026-10-29T00:00:00Z";

function makeEvent(i: number, type: "recommended" | "decided" | "status" = "recommended"): ActivityEvent {
  if (type === "recommended") {
    return {
      type: "recommended",
      at: `2026-10-29T0${String(i).padStart(1, "0")}:00:00Z`,
      findingId: `FIND-${String(i).padStart(3, "0")}`,
      feature: "cost",
      agentId: "agent-fi-cost",
      agentVersion: "0.1.0",
      headline: `Recommendation ${i}`,
    };
  }
  if (type === "decided") {
    return {
      type: "decided",
      at: `2026-10-29T0${String(i).padStart(1, "0")}:00:00Z`,
      findingId: `FIND-${String(i).padStart(3, "0")}`,
      actionId: `ACT-${i}`,
      feature: "cost",
      decision: "approved",
      decidedByKind: "operator",
      decidedByName: "Fleet Manager",
    };
  }
  // status
  return {
    type: "status",
    at: `2026-10-29T0${String(i).padStart(1, "0")}:00:00Z`,
    findingId: `FIND-${String(i).padStart(3, "0")}`,
    actionId: `ACT-${i}`,
    feature: "cost",
    fromStatus: "approved",
    toStatus: "executed",
    failureKind: null,
    failureReason: null,
    errorStatus: null,
    guardrail: null,
  };
}

function makeResponse(
  activity: ActivityEvent[],
  opts: {
    nextCursor?: string | null;
    activityTotal?: number;
    queueState?: string;
    reason?: string;
  } = {},
): QueueResponse {
  return {
    queueState: (opts.queueState ?? "data") as QueueResponse["queueState"],
    reason: opts.reason,
    checkedAt: AS_OF,
    asOf: AS_OF,
    fleetsChecked: 1,
    items: [],
    summary: {
      total: 0,
      awaitingDecision: 0,
      informational: 0,
      byStatus: {},
      byFeature: {},
      pendingEstimatedValueUsd: null,
    },
    activity,
    activityTotal: opts.activityTotal ?? activity.length,
    agents: [
      {
        agentId: "agent-fi-cost",
        label: "FI Cost Agent",
        state: "ran",
        lastRanAt: AS_OF,
        stale: false,
        components: [],
      },
    ],
    neverRan: [],
    // Inject nextCursor via type cast; the component must read it from the response.
    ...(opts.nextCursor !== undefined ? { nextCursor: opts.nextCursor } : {}),
  } as unknown as QueueResponse;
}

function fiftyEvents() {
  return Array.from({ length: 50 }, (_, i) => makeEvent(i));
}

// Render helpers
function renderPage() {
  render(
    <MemoryRouter>
      <AgentActivityPage />
    </MemoryRouter>,
  );
}

// ─── R1: Initial request ───────────────────────────────────────────────────────

describe("R1 — initial request: view=activity&limit=50 with picker fleet", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockResolvedValue(makeResponse(fiftyEvents(), { activityTotal: 200 }));
  });

  it("calls fetchQueue with view=activity and limit=50 on mount", async () => {
    renderPage();
    // R1 (red): stub never calls fetchQueue → waitFor times out.
    await waitFor(
      () =>
        expect(fetchQueue).toHaveBeenCalledWith(
          expect.objectContaining({ view: "activity", limit: 50 }),
        ),
      { timeout: 500 },
    );
  });

  it("passes the fleet picker's selectedFleetId as fleetId", async () => {
    (useFleetFilter as Mock).mockReturnValue({
      selectedFleetId: "demo-rental-carshare",
      setSelectedFleetId: vi.fn(),
    });
    renderPage();
    await waitFor(
      () =>
        expect(fetchQueue).toHaveBeenCalledWith(
          expect.objectContaining({ fleetId: "demo-rental-carshare" }),
        ),
      { timeout: 500 },
    );
  });

  it("does not send a cursor on the first request", async () => {
    renderPage();
    await waitFor(
      () => expect(fetchQueue).toHaveBeenCalledTimes(1),
      { timeout: 500 },
    );
    const call = (fetchQueue as Mock).mock.calls[0][0] as Record<string, unknown>;
    expect(call.cursor == null || call.cursor === "").toBe(true);
  });
});

// ─── R2: Table header and counter ─────────────────────────────────────────────

describe("R2 — table header and counter from activityTotal", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockResolvedValue(makeResponse(fiftyEvents(), { activityTotal: 8476 }));
  });

  it("shows the heading 'Agent activity'", async () => {
    renderPage();
    // R2 (red): stub shows no heading → test fails.
    await screen.findByRole("heading", { name: /Agent activity/i, level: 2 });
  });

  it("shows the counter (8,476) from activityTotal", async () => {
    renderPage();
    // R2 (red): stub has no counter → test fails.
    await screen.findByText("(8,476)");
  });

  it("shows the 'As of' timestamp in the description", async () => {
    renderPage();
    // R2 (red): stub has no description → test fails.
    await screen.findByText(/As of/i);
  });
});

// ─── R3: Pagination ────────────────────────────────────────────────────────────

describe("R3 — pagination: openEnd while nextCursor is set", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders a Pagination component after the first fetch", async () => {
    (fetchQueue as Mock).mockResolvedValue(
      makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: "cursor-1" }),
    );
    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });
    // R3 (red): stub renders no Pagination → test fails.
    expect(createWrapper(document.body).findPagination()).not.toBeNull();
  });

  it("next-page button is enabled (openEnd) while nextCursor is non-null", async () => {
    (fetchQueue as Mock).mockResolvedValue(
      makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: "cursor-1" }),
    );
    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });
    // R3 (red): no pagination → fails; after implementation, next button should be enabled.
    await waitFor(
      () => expect(screen.getByRole("button", { name: /next page/i })).not.toBeDisabled(),
      { timeout: 500 },
    );
  });

  it("next-page button is disabled on the last page (nextCursor=null)", async () => {
    (fetchQueue as Mock).mockResolvedValue(
      makeResponse(fiftyEvents(), { activityTotal: 50, nextCursor: null }),
    );
    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });
    // nextCursor=null → last page → openEnd=false → next button disabled.
    // R3 (red): fails because no pagination.
    await waitFor(
      () => expect(screen.getByRole("button", { name: /next page/i })).toBeDisabled(),
      { timeout: 500 },
    );
  });
});

// ─── R4: Page navigation with cursor ─────────────────────────────────────────

describe("R4 — cursor navigation: page 2 carries cursor, page 1 does not", () => {
  const C1 = "eyJhdCI6IjIwMjYtMTAtMjlUMDA6MDA6MDBaIiwiZmlkIjoiRklORC0wMDEifQ==";

  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("page 2 request carries nextCursor from page 1 response", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: C1 }))
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: null }));
    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    // Navigate to page 2.
    act(() => { fireEvent.click(screen.getByRole("button", { name: /next page/i })); });
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2), { timeout: 500 });

    // R4 (red): second call never happens (stub) → waitFor times out.
    const secondCall = (fetchQueue as Mock).mock.calls[1][0] as Record<string, unknown>;
    expect(secondCall.cursor).toBe(C1);
  });

  it("going back to page 1 re-fetches with no cursor", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: C1 }))
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: null }))
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: C1 }));
    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    act(() => { fireEvent.click(screen.getByRole("button", { name: /next page/i })); });
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2), { timeout: 500 });

    act(() => { fireEvent.click(screen.getByRole("button", { name: /previous page/i })); });
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3), { timeout: 500 });

    const thirdCall = (fetchQueue as Mock).mock.calls[2][0] as Record<string, unknown>;
    expect(thirdCall.cursor == null || thirdCall.cursor === "").toBe(true);
  });
});

// ─── R5: Loading state on page turn ───────────────────────────────────────────

describe("R5 — loading state: table shows 'Loading page 2', no rows, filters stay", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("table enters loading state with 'Loading page 2' when next-page is clicked", async () => {
    const C1 = "cursor-page1";
    let resolveP2!: (v: QueueResponse) => void;
    const p2 = new Promise<QueueResponse>((resolve) => {
      resolveP2 = resolve;
    });

    (fetchQueue as Mock)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: C1 }))
      .mockReturnValueOnce(p2);

    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    // Click next page — p2 is still pending.
    act(() => { fireEvent.click(screen.getByRole("button", { name: /next page/i })); });

    // R5 (red): no Table loading state in stub → findLoadingText() fails.
    const table = createWrapper(document.body).findTable()!;
    expect(table).not.toBeNull();
    expect(table.findLoadingText()?.getElement().textContent).toBe("Loading page 2");
    // Rows cleared during loading.
    expect(table.findRows()).toHaveLength(0);
    // Pagination stays mounted.
    expect(createWrapper(document.body).findPagination()).not.toBeNull();

    // Resolve the pending fetch so the test cleans up.
    await act(async () => {
      resolveP2(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: null }));
    });
  });
});

// ─── R6: Filters ─────────────────────────────────────────────────────────────

describe("R6 — Area and Event filters send feature / eventType", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (fetchQueue as Mock).mockResolvedValue(makeResponse(fiftyEvents(), { activityTotal: 200 }));
  });

  it("Area filter 'Cost' sends feature=cost", async () => {
    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    // R6 (red): stub has no Area filter → can't find Select → test fails before assertion.
    const wrapper = createWrapper(document.body);
    const areaSelect = wrapper.findSelect("[data-testid='activity-filter-area']");
    expect(areaSelect, "Area filter select must exist").not.toBeNull();
    areaSelect!.openDropdown();
    areaSelect!.selectOptionByValue("cost");

    await waitFor(
      () =>
        expect(fetchQueue).toHaveBeenCalledWith(
          expect.objectContaining({ features: expect.arrayContaining(["cost"]) }),
        ),
      { timeout: 500 },
    );
  });

  it("Event filter 'Decisions' sends eventType=decided", async () => {
    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    const wrapper = createWrapper(document.body);
    const eventSelect = wrapper.findSelect("[data-testid='activity-filter-event']");
    expect(eventSelect, "Event filter select must exist").not.toBeNull();
    eventSelect!.openDropdown();
    eventSelect!.selectOptionByValue("decided");

    await waitFor(
      () =>
        expect(fetchQueue).toHaveBeenCalledWith(
          expect.objectContaining({ eventType: "decided" }),
        ),
      { timeout: 500 },
    );
  });

  it("filter change resets to page 1 (cursor reset)", async () => {
    const C1 = "cursor-p1";
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: C1 }))
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: null }))
      .mockResolvedValue(makeResponse(fiftyEvents(), { activityTotal: 50 }));
    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    // Go to page 2.
    act(() => { fireEvent.click(screen.getByRole("button", { name: /next page/i })); });
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2), { timeout: 500 });

    // Change the Event filter.
    const wrapper = createWrapper(document.body);
    const eventSelect = wrapper.findSelect("[data-testid='activity-filter-event']")!;
    eventSelect.openDropdown();
    eventSelect.selectOptionByValue("recommended");

    // Third call must have no cursor (page reset).
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3), { timeout: 500 });
    const thirdCall = (fetchQueue as Mock).mock.calls[2][0] as Record<string, unknown>;
    expect(thirdCall.cursor == null || thirdCall.cursor === "").toBe(true);
  });
});

// ─── R7: invalid_cursor resets to page 1 ─────────────────────────────────────

describe("R7 — invalid_cursor (400) response resets to page 1", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("resends the request with no cursor when the server returns 400 invalid_cursor", async () => {
    const C1 = "stale-cursor";
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: C1 }))
      .mockRejectedValueOnce(new QueueApiError(400, "invalid_cursor"))
      .mockResolvedValue(makeResponse(fiftyEvents(), { activityTotal: 200 }));

    renderPage();
    // Wait for page 1 fetch
    await waitFor(() => expect((fetchQueue as Mock).mock.calls.length).toBeGreaterThanOrEqual(1), { timeout: 500 });
    const callCountAfterMount = (fetchQueue as Mock).mock.calls.length;

    // Navigate to page 2 → gets invalid_cursor
    const nextBtn = await screen.findByRole("button", { name: /next page/i }, { timeout: 500 });
    act(() => { fireEvent.click(nextBtn); });

    // After the 400, the page should reset and re-fetch page 1 with no cursor.
    // The component makes: pageMount call(s), page2 call, page1-reset call.
    await waitFor(
      () => {
        const calls = (fetchQueue as Mock).mock.calls;
        const newCalls = calls.slice(callCountAfterMount);
        // At least: page2 call + page1-reset call = 2 new calls after mount
        expect(newCalls.length).toBeGreaterThanOrEqual(2);
        // The LAST call should have no cursor (page 1 reset).
        const lastCall = newCalls[newCalls.length - 1][0] as Record<string, unknown>;
        expect(lastCall.cursor == null || lastCall.cursor === "").toBe(true);
      },
      { timeout: 1000 },
    );
  });
});

// ─── R8: States ───────────────────────────────────────────────────────────────

describe("R8 — states: unavailable, 403, empty, no-match", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("unavailable queueState shows 'Couldn't load agent activity' inside the table", async () => {
    (fetchQueue as Mock).mockResolvedValue(
      makeResponse([], { queueState: "unavailable", reason: "server error", activityTotal: 0 }),
    );
    renderPage();
    // R8: check data-testid for error state.
    await waitFor(
      () => expect(document.querySelector("[data-testid='activity-error']")).not.toBeNull(),
      { timeout: 500 },
    );
    const errEl = document.querySelector("[data-testid='activity-error']")!;
    expect(errEl.textContent).toMatch(/Couldn't load agent activity/i);
  });

  it("403 error shows the not-authorized sentence", async () => {
    (fetchQueue as Mock).mockRejectedValue(new QueueApiError(403, "forbidden"));
    renderPage();
    await screen.findByText(/Your account can't see this fleet's data\./i, {}, { timeout: 500 });
  });

  it("no events (activityTotal=0) shows 'No agent activity yet.'", async () => {
    (fetchQueue as Mock).mockResolvedValue(makeResponse([], { activityTotal: 0 }));
    renderPage();
    await screen.findByText(/No agent activity yet\./i, {}, { timeout: 500 });
  });

  it("no-match (empty response after filter) shows 'No matches' and a Clear filters button", async () => {
    // activityTotal=0 because the server counts after filter (same as FX1 tests).
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200 }))
      .mockResolvedValue(makeResponse([], { activityTotal: 0 }));
    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    // Apply Area filter so the no-match state has active filters to clear.
    const eventSelect = createWrapper(document.body).findSelect("[data-testid='activity-filter-event']");
    if (eventSelect) {
      eventSelect.openDropdown();
      eventSelect.selectOptionByValue("decided");
      await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2), { timeout: 500 });
    }

    // R8: check data-testid for no-match state.
    await waitFor(
      () => expect(document.querySelector("[data-testid='activity-no-match']")).not.toBeNull(),
      { timeout: 500 },
    );
    expect(screen.getByRole("button", { name: /Clear filters/i })).toBeInTheDocument();
  });
});

// ─── FX1: no-match when server returns activityTotal=0 with active filter ─────
// Bug: activityTotal is counted AFTER the eventType/feature filter server-side.
// With zero events and activityTotal=0 but a filter active, the old logic
// (isNoMatch required activityTotal > 0) shows "No agent activity yet." instead
// of "No matches". Fix: base isNoMatch on hasActiveFilters alone.

describe("FX1 — no-match: activityTotal=0 with active filter shows 'No matches'", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("zero events with activityTotal=0 and an active filter shows 'No matches', not 'No agent activity yet.'", async () => {
    // activityTotal=0 because the server counts after filter; no events match.
    // Without fix: (activityTotal ?? 0) > 0 === false → isNoMatch stays false → empty state shown.
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200 }))
      .mockResolvedValue(makeResponse([], { activityTotal: 0 }));
    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    const eventSelect = createWrapper(document.body).findSelect("[data-testid='activity-filter-event']");
    expect(eventSelect, "Event filter must exist").not.toBeNull();
    eventSelect!.openDropdown();
    eventSelect!.selectOptionByValue("decided");
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2), { timeout: 500 });

    // Must show "No matches" + Clear filters, not "No agent activity yet."
    await waitFor(
      () => {
        expect(document.querySelector("[data-testid='activity-no-match']")).not.toBeNull();
        expect(document.querySelector("[data-testid='activity-empty']")).toBeNull();
      },
      { timeout: 500 },
    );
    expect(screen.getByRole("button", { name: /Clear filters/i })).toBeInTheDocument();
  });
});

// ─── FX2: error states inside the table's empty slot ─────────────────────────
// Bug: errorContent is rendered as a sibling <Box> before the <Table>. Spec D4
// says states render inside the table. Fix: put errorReason content in the
// Table's empty prop so findTable().findEmptySlot() contains it.

describe("FX2 — error inside table: unavailable and 403 render in the table's empty slot", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("unavailable error is inside findTable().findEmptySlot(), not a sibling preceding the table", async () => {
    (fetchQueue as Mock).mockResolvedValue(
      makeResponse([], { queueState: "unavailable", reason: "server error", activityTotal: 0 }),
    );
    renderPage();
    // Without fix: errorContent is a sibling before the <Table>. The Table's empty
    // prop is null when there's an error, so findEmptySlot() returns null.
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });
    const table = createWrapper(document.body).findTable()!;
    expect(table, "Table must be rendered").not.toBeNull();
    await waitFor(
      () => {
        const slot = table.findEmptySlot();
        expect(slot, "Error must be in the table empty slot, not a sibling").not.toBeNull();
        expect(slot!.getElement().textContent).toMatch(/Couldn't load agent activity/i);
      },
      { timeout: 500 },
    );
  });

  it("403 error is inside the table's empty slot", async () => {
    (fetchQueue as Mock).mockRejectedValue(new QueueApiError(403, "forbidden"));
    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });
    const table = createWrapper(document.body).findTable()!;
    await waitFor(
      () => {
        const slot = table.findEmptySlot();
        expect(slot, "403 error must be in the table empty slot").not.toBeNull();
        expect(slot!.getElement().textContent).toMatch(/Your account can't see this fleet's data/i);
      },
      { timeout: 500 },
    );
  });
});

// ─── FX3: handlePageChange guard ─────────────────────────────────────────────
// Bug: handlePageChange accepts any index. Clicking while page N's cursor is
// not yet in the stack uses index N-1 => cursors[N-1] === undefined => the
// component fetches page 1's data but displays it as page N.
// Fix: ignore newIdx < 0 or >= cursors.length (as ActionQueuePanel does).

describe("FX3 — handlePageChange guard: clicking beyond known cursor stack is ignored", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });
  it("a next-page click with no cursor for that index triggers no extra fetch", async () => {
    const C1 = "cursor-known-p1";
    let resolveP2!: (v: QueueResponse) => void;
    const p2 = new Promise<QueueResponse>((resolve) => { resolveP2 = resolve; });

    (fetchQueue as Mock)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: C1 }))
      .mockImplementationOnce(() => p2)   // page 2 hangs
      .mockResolvedValue(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: null })); // catch-all

    renderPage();
    // Fetch #1: page 1 with no cursor. Cursor stack becomes [undefined, C1].
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    // Click next → page 2 (index 1, valid: 1 < cursors.length 2)
    // Fetch #2 starts with cursor C1; cursor stack still [undefined, C1].
    act(() => { fireEvent.click(screen.getByRole("button", { name: /next page/i })); });
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2), { timeout: 500 });

    // Click next again while page 2 is still loading:
    //   newIdx = 2, cursors.length = 2 → 2 >= 2 → should be IGNORED by the guard.
    // Without fix: setPagedState changes pageIdx to 2, currentCursor becomes
    //   undefined (cursors[2] doesn't exist), effect fires fetch #3 with no cursor.
    act(() => { fireEvent.click(screen.getByRole("button", { name: /next page/i })); });
    await act(async () => {}); // flush microtasks

    // Resolve page 2 to let the component settle.
    await act(async () => {
      resolveP2(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: null }));
    });

    // Guard: exactly 2 fetches. Without fix: 3.
    expect(fetchQueue).toHaveBeenCalledTimes(2);
  });
});

// ─── R9: Route and page header ─────────────────────────────────────────────────

describe("R9 — page header: route renders AgentActivityPage with correct config", () => {
  it("shows 'Agent activity' table heading text", async () => {
    renderPage();
    // R9: finds the Table heading, not a breadcrumb (breadcrumbs live in App shell, not here).
    await screen.findByText("Agent activity", {}, { timeout: 500 });
  });

  // W4 fix: the full sentence lives in App.tsx's getPageConfig, not in the table's
  // own header description. After the fix, the table description is "As of <time>." only.
  it("table header description shows 'As of' timestamp (not the full page-header sentence)", async () => {
    (fetchQueue as Mock).mockResolvedValue(makeResponse(fiftyEvents(), { activityTotal: 50 }));
    renderPage();
    await screen.findByText(/As of/i, {}, { timeout: 500 });
  });
});

// ─── C1: pagesCount regression ────────────────────────────────────────────────
// Bug: pagesCount = Math.max(pageIdx+1, cursors.length-1). On a two-page feed after
// page 2 (endReached=true) and back to page 1: Math.max(0+1, 2-1)=1, so Pagination
// shows only page 1 and next is disabled. Page 2 can't be reached again until a
// filter/fleet change. Fix: pagesCount = currentCursors.length.

describe("C1 — pagesCount: reaching the end and going back keeps next enabled", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it("after reaching page 2 (endReached) and going back to page 1, next is still enabled and page 2 re-fetches with its cursor", async () => {
    const C1 = "cursor-p1";
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: C1 }))  // page 1
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: null })) // page 2 (end)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: C1 }))  // page 1 again
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: null })); // page 2 again

    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    act(() => { fireEvent.click(screen.getByRole("button", { name: /next page/i })); });
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2), { timeout: 500 });
    await screen.findByText("Recommendation 0");

    act(() => { fireEvent.click(screen.getByRole("button", { name: /previous page/i })); });
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3), { timeout: 500 });

    // C1: after going back, next must NOT be disabled (page 2 is still in the cursor stack).
    // Before fix: pagesCount = Math.max(0+1, 2-1) = 1 → Pagination shows 1 page → next disabled.
    // After fix: pagesCount = currentCursors.length = 2 → next enabled.
    expect(screen.getByRole("button", { name: /next page/i })).not.toBeDisabled();

    // Forward again: must request with cursor C1 (page 2's stored cursor), not undefined.
    act(() => { fireEvent.click(screen.getByRole("button", { name: /next page/i })); });
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(4), { timeout: 500 });
    const call4 = (fetchQueue as Mock).mock.calls[3][0] as Record<string, unknown>;
    expect(call4.cursor).toBe(C1);
  });
  // Mutation for C1: restore `Math.max(currentPageIdx + 1, currentCursors.length - 1)`.
  // After mutation: back to page 1 → pagesCount = max(1,1)=1 → next disabled → test fails.
});

// ─── W1: Area column label for recall / warranty events ──────────────────────
// Bug: featureLabel("recall") → no option matches value "recall" (option value is
// "recall,warranty") → returns "recall" raw. Fix: find options where the feature is
// contained in the comma-separated value.

describe("W1 — Area column: recall and warranty events show 'Recalls & warranty'", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it.each([
    ["recall" as const, "Recalls & warranty"],
    ["warranty" as const, "Recalls & warranty"],
  ])("feature '%s' renders label '%s' in the Area column", async (feat, expectedLabel) => {
    // Create the event directly (not via spread) to avoid closure-capture ambiguity.
    const ev: ActivityEvent = {
      type: "recommended",
      at: AS_OF,
      findingId: `FIND-W1-${feat}`,
      feature: feat,
      agentId: "agent-fi-test",
      agentVersion: "0.1.0",
      headline: `Rec W1 ${feat}`,
    };
    (fetchQueue as Mock).mockResolvedValue(makeResponse([ev], { activityTotal: 1 }));
    renderPage();
    await screen.findByText(`Rec W1 ${feat}`);
    const table = createWrapper(document.body).findTable()!;
    // Column 4 is "Area" (time=1, agent=2, what happened=3, area=4, open=5).
    expect(table.findBodyCell(1, 4)!.getElement().textContent).toBe(expectedLabel);
  });
  // Mutation for W1: revert featureLabel to exact-match only (`o.value === feat`).
  // With mutation: featureLabel("recall") → "recall" ≠ "Recalls & warranty" → test fails.
});

// ─── W2: unavailable reason codes → sentence, not raw code ──────────────────
// Bug: `response.reason ?? QUEUE_UNAVAILABLE_REASON` passes the raw server code
// (e.g. "queue_incomplete") to errorReason and therefore to the UI. Fix: route
// through unavailableSentence() from labels.ts.

describe("W2 — unavailable reason codes map to sentences, not raw codes", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it.each([
    ["queue_incomplete", /too large to read/i],
    ["queue_unreadable", /couldn't be read/i],
    ["runs_unreadable", /run records couldn't be read/i],
  ])("reason '%s' shows a human-readable sentence, not the raw code", async (code, fragment) => {
    (fetchQueue as Mock).mockResolvedValue(
      makeResponse([], { queueState: "unavailable", reason: code, activityTotal: 0 }),
    );
    renderPage();
    await waitFor(() => expect(document.querySelector("[data-testid='activity-error']")).not.toBeNull(), { timeout: 500 });
    const txt = document.querySelector("[data-testid='activity-error']")!.textContent!;
    // Before fix: raw code appears in the error text.
    // After fix: code is mapped through unavailableSentence() → sentence appears instead.
    expect(txt).not.toMatch(new RegExp(code));
    expect(txt).toMatch(fragment);
  });
  // Mutation for W2: revert to `response.reason ?? QUEUE_UNAVAILABLE_REASON`.
  // With mutation: txt contains "queue_incomplete" → first expect fails.

  // W2-catch: rejected fetchQueue (network or 5xx) must not show "action queue" text.
  it.each([
    ["network error", () => new Error("Failed to fetch")],
    ["500 error", () => new QueueApiError(500, "internal")],
  ])(
    "a rejected fetchQueue (%s) does not show 'action queue' in the error text",
    async (_label, makeErr) => {
      (fetchQueue as Mock).mockRejectedValue(makeErr());
      renderPage();
      await waitFor(
        () => expect(document.querySelector("[data-testid='activity-error']")).not.toBeNull(),
        { timeout: 500 },
      );
      const txt = document.querySelector("[data-testid='activity-error']")!.textContent!;
      // Before fix: reason = QUEUE_UNAVAILABLE_REASON → "Couldn't load the action queue." visible.
      // After fix: reason = ACTIVITY_CATCH_REASON → "Agent activity couldn't be loaded." visible.
      expect(txt).not.toMatch(/action queue/i);
      expect(txt).toMatch(/Agent activity couldn't be loaded\./);
    },
  );
  // Mutation: restore QUEUE_UNAVAILABLE_REASON in the catch block.
  // → txt contains "action queue" → first expect fails.
});

// ─── W3: no_fleets queueState: not an error ──────────────────────────────────
// Bug: queueState "no_fleets" falls through the generic error path, showing
// "Couldn't load agent activity" heading. Fix: handle no_fleets as its own state
// showing NO_FLEETS_REASON without the error heading.

describe("W3 — no_fleets queueState is not shown as a load error", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it("server no_fleets answer does not show 'Couldn't load agent activity'", async () => {
    (fetchQueue as Mock).mockResolvedValue(
      makeResponse([], { queueState: "no_fleets" as unknown as QueueResponse["queueState"], activityTotal: 0 }),
    );
    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });
    // Before fix: no_fleets falls into the generic error path → activity-error node appears.
    // After fix: no_fleets is handled as a distinct state → no error node.
    await waitFor(() => {
      expect(document.querySelector("[data-testid='activity-error']")).toBeNull();
    }, { timeout: 500 });
    // A no-fleets message must be present (not the raw error heading).
    await screen.findByText(/No fleets are assigned/i, {}, { timeout: 500 });
  });
  // Mutation for W3: remove the queueState === "no_fleets" guard so it falls into the error path.
  // With mutation: activity-error appears → first waitFor fails.
});

// ─── S2: Pagination disabled during error / no-fleets state ──────────────────
// S2: After a page-1 error or in the no_fleets state, the Pagination Next button
// is enabled but does nothing (pagedState.key never matches). Fix: add
// `disabled={fetchState.status !== "ok" && !isLoading}` to Pagination.

describe("S2 — Pagination disabled in error and no-fleets states", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it("next-page button is disabled after a fetch error (not just closed-ended)", async () => {
    (fetchQueue as Mock).mockRejectedValue(new Error("network failure"));
    renderPage();
    await waitFor(
      () => expect(document.querySelector("[data-testid='activity-error']")).not.toBeNull(),
      { timeout: 500 },
    );
    // S2 fix: Pagination is disabled during error; next button therefore disabled.
    // Before fix: next button was enabled (no disabled prop) → not.toBeDisabled() would pass.
    expect(screen.getByRole("button", { name: /next page/i })).toBeDisabled();
  });

  it("next-page button is disabled in the no-fleets state", async () => {
    (fetchQueue as Mock).mockResolvedValue(
      makeResponse([], {
        queueState: "no_fleets" as unknown as QueueResponse["queueState"],
        activityTotal: 0,
      }),
    );
    renderPage();
    await waitFor(
      () => expect(document.querySelector("[data-testid='activity-no-fleets']")).not.toBeNull(),
      { timeout: 500 },
    );
    expect(screen.getByRole("button", { name: /next page/i })).toBeDisabled();
  });

  it("previous-page button is enabled after a page-2 error and re-fetches page 1 on click", async () => {
    const C1 = "cursor-page1";
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: C1 }))
      .mockRejectedValueOnce(new QueueApiError(500, "server_error"))
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: C1 }));

    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    // Navigate to page 2.
    act(() => { fireEvent.click(screen.getByRole("button", { name: /next page/i })); });
    // Wait for the page-2 error state.
    await waitFor(
      () => expect(document.querySelector("[data-testid='activity-error']")).not.toBeNull(),
      { timeout: 500 },
    );

    // Previous must be enabled: pagedState.key === queryKey (page 1 stored cursors),
    // so handlePageChange won't return prev — a click is meaningful.
    // With the unfixed predicate (status !== "ok" && !isLoading) Previous is disabled.
    expect(screen.getByRole("button", { name: /previous page/i })).not.toBeDisabled();

    // Clicking Previous re-fetches page 1 with no cursor.
    act(() => { fireEvent.click(screen.getByRole("button", { name: /previous page/i })); });
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3), { timeout: 500 });

    const thirdCall = (fetchQueue as Mock).mock.calls[2][0] as Record<string, unknown>;
    expect(thirdCall.cursor == null || thirdCall.cursor === "").toBe(true);

    // Page 1's rows are visible.
    await waitFor(
      () => expect(createWrapper(document.body).findTable()!.findRows().length).toBeGreaterThan(0),
      { timeout: 500 },
    );
  });
  // Mutation for S2 (Warning fix): restore `disabled={fetchState.status !== "ok" && !isLoading}`.
  // → Previous is disabled after a page-2 error → not.toBeDisabled() fails.
});

// ─── S3 / P-D2: client-side no-fleets (selectedFleetId="") ───────────────────
// The client-side branch at AgentActivityPage.tsx:153-158 that sets no_fleets
// when selectedFleetId === "" has no test (W3 covers only the server answer).
// This test verifies the client path: no fetch, no error node, no-fleets slot.

describe("S3 / P-D2 — client-side no-fleets: selectedFleetId='' shows no-fleets state without fetching", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  afterEach(() => {
    // Restore default so subsequent tests see the real fleet.
    (useFleetFilter as Mock).mockReturnValue({
      selectedFleetId: "demo-rental-carshare",
      setSelectedFleetId: vi.fn(),
    });
  });

  it("selectedFleetId='' shows no-fleets text and never calls fetchQueue", async () => {
    (useFleetFilter as Mock).mockReturnValue({
      selectedFleetId: "",
      setSelectedFleetId: vi.fn(),
    });
    renderPage();
    // Client-side no_fleets: component never calls fetchQueue.
    await waitFor(
      () => expect(document.querySelector("[data-testid='activity-no-fleets']")).not.toBeNull(),
      { timeout: 500 },
    );
    expect(fetchQueue).not.toHaveBeenCalled();
    expect(document.querySelector("[data-testid='activity-error']")).toBeNull();
  });
  // Mutation: revert the fleetId === null guard (e.g. change `setFetchState({ status: "no_fleets" })`
  // to `setFetchState({ status: "loading" })` in the client-side branch).
  // → activity-no-fleets never appears → waitFor times out.
});

// ─── W4: table header description is "As of <time>" only ─────────────────────
// Bug: headerDescription duplicates the App.tsx page-header sentence. D4 says the
// page header (from getPageConfig) carries the sentence; the table header description
// is "As of <asOf>" only. Fix: set headerDescription = `As of ${formatWhen(asOf)}.`.

describe("W4 — table header description is 'As of <time>' only", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it("table header description does not repeat the page-header sentence", async () => {
    (fetchQueue as Mock).mockResolvedValue(makeResponse(fiftyEvents(), { activityTotal: 50 }));
    renderPage();
    await screen.findByText(/As of/i, {}, { timeout: 500 });
    const headerSlot = createWrapper(document.body).findTable()!.findHeaderSlot()!.getElement().textContent!;
    // Before fix: headerDescription includes the full sentence → match fails.
    // After fix: headerDescription is "As of <time>." only → no-match succeeds.
    expect(headerSlot).not.toMatch(/What each Fleet Intelligence agent detected, recommended and did/i);
    expect(headerSlot).toMatch(/As of/i);
  });
  // Mutation for W4: restore `"What each Fleet Intelligence agent detected… As of ${formatWhen(asOf)}."`
  // With mutation: headerSlot contains the sentence → first expect fails.
});

// ─── W5 / M1: fleet picker change resets to cursor-less page 1 ───────────────
// M1 mutation: fleetId removed from queryKey. With M1, switching fleet does not
// change queryKey → page-turn state is not reset → old cursor is carried on the
// next request → the user sees a different fleet's page N without a page reset.
// This test passes on correct code and fails on the M1 mutant.

describe("W5 / M1 — fleet picker change resets to cursor-less page 1", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  afterEach(() => {
    // S5: restore the default so W6, W7, S4 don't run under fleet-B.
    (useFleetFilter as Mock).mockReturnValue({
      selectedFleetId: "demo-rental-carshare",
      setSelectedFleetId: vi.fn(),
    });
  });

  it("changing selectedFleetId sends a cursor-less request and carries the new fleet's id", async () => {
    const C1 = "cursor-fleet-a-p1";
    const fleetMock = useFleetFilter as Mock;
    fleetMock.mockReturnValue({ selectedFleetId: "fleet-A", setSelectedFleetId: vi.fn() });

    (fetchQueue as Mock)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: C1 }))
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: null }))
      .mockResolvedValue(makeResponse(fiftyEvents(), { activityTotal: 200 }));

    const { rerender } = render(<MemoryRouter><AgentActivityPage /></MemoryRouter>);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    // Go to page 2.
    act(() => { fireEvent.click(screen.getByRole("button", { name: /next page/i })); });
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2), { timeout: 500 });

    // Switch fleet.
    fleetMock.mockReturnValue({ selectedFleetId: "fleet-B", setSelectedFleetId: vi.fn() });
    rerender(<MemoryRouter><AgentActivityPage /></MemoryRouter>);

    // Third call: must have no cursor (page 1 reset) and the new fleet's id.
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3), { timeout: 500 });
    const call3 = (fetchQueue as Mock).mock.calls[2][0] as Record<string, unknown>;
    expect(call3.cursor == null || call3.cursor === "").toBe(true);
    expect(call3.fleetId).toBe("fleet-B");
  });
  // Mutation M1: `queryKey = \`${areaFilter}|${eventFilter}\`` (no fleetId).
  // With M1: fleet change doesn't update queryKey → no third fetch → waitFor times out.
});

// ─── W6 / M2: filters stay mounted during a page turn ────────────────────────
// M2 mutation: `filter={isLoading ? undefined : <SpaceBetween...>}`.
// With M2, the filter selects unmount while loading. This test is an extension of R5
// that asserts the filter selects are present during the loading state.
// (R5's original assertions about loadingText and Pagination remain intact.)

// Note: We extend the existing R5 test below by adding the filter assertions. This
// describe is here to document the mutation separately.
describe("W6 / M2 — filter selects stay mounted while a page turn is loading", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it("both filter selects are present while the table is in the page-turn loading state", async () => {
    const C1 = "cursor-page1";
    let resolveP2!: (v: QueueResponse) => void;
    const p2 = new Promise<QueueResponse>((resolve) => { resolveP2 = resolve; });

    (fetchQueue as Mock)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: C1 }))
      .mockReturnValueOnce(p2);

    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    act(() => { fireEvent.click(screen.getByRole("button", { name: /next page/i })); });

    // While p2 is pending, the table is loading.
    const wrapper = createWrapper(document.body);
    const table = wrapper.findTable()!;
    expect(table.findLoadingText()?.getElement().textContent).toBe("Loading page 2");

    // W6: both selects must remain mounted during loading.
    // Before M2 fix: `filter={isLoading ? undefined : ...}` → selects unmount → null.
    // After fix (correct code): selects always mounted.
    expect(wrapper.findSelect("[data-testid='activity-filter-area']")).not.toBeNull();
    expect(wrapper.findSelect("[data-testid='activity-filter-event']")).not.toBeNull();

    await act(async () => {
      resolveP2(makeResponse(fiftyEvents(), { activityTotal: 200, nextCursor: null }));
    });
  });
  // Mutation M2: `filter={isLoading ? undefined : <SpaceBetween...>}`.
  // With M2: selects are null during loading → both not-null expects fail.
});

// ─── W7: Clear filters clicks resets selects and sends unfiltered request ─────
// Bug: no test covers clicking Clear filters and verifying the outcome.

describe("W7 — Clear filters: clicking it resets both selects and sends unfiltered cursor-less request", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it("clicking Clear filters resets both Area and Event selects and sends a fully unfiltered request", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 200 }))       // 1: initial
      .mockResolvedValueOnce(makeResponse(fiftyEvents(), { activityTotal: 100 }))       // 2: after area filter
      .mockResolvedValueOnce(makeResponse([], { activityTotal: 0 }))                   // 3: area+event (no-match)
      .mockResolvedValue(makeResponse(fiftyEvents(), { activityTotal: 200 }));           // 4+: after clear

    renderPage();
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(1), { timeout: 500 });

    const wrapper = createWrapper(document.body);

    // Set Area filter = "Cost".
    const areaSelect = wrapper.findSelect("[data-testid='activity-filter-area']")!;
    areaSelect.openDropdown();
    areaSelect.selectOptionByValue("cost");
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2), { timeout: 500 });

    // Set Event filter = "Decisions" (reaches no-match with both filters active).
    const eventSelect = wrapper.findSelect("[data-testid='activity-filter-event']")!;
    eventSelect.openDropdown();
    eventSelect.selectOptionByValue("decided");
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3), { timeout: 500 });
    await waitFor(() => expect(document.querySelector("[data-testid='activity-no-match']")).not.toBeNull(), { timeout: 500 });

    // Click Clear filters.
    act(() => { fireEvent.click(screen.getByRole("button", { name: /Clear filters/i })); });

    // Fourth call must have no features and no eventType (full reset).
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(4), { timeout: 500 });
    const call4 = (fetchQueue as Mock).mock.calls[3][0] as Record<string, unknown>;
    expect(call4.features == null).toBe(true);
    expect(call4.eventType == null || call4.eventType === "").toBe(true);
    expect(call4.cursor == null || call4.cursor === "").toBe(true);

    // Both selects must show their all-items default.
    await waitFor(() => {
      expect(wrapper.findSelect("[data-testid='activity-filter-area']")!.findTrigger().getElement().textContent)
        .toContain("All areas");
      expect(wrapper.findSelect("[data-testid='activity-filter-event']")!.findTrigger().getElement().textContent)
        .toContain("All events");
    }, { timeout: 500 });
  });
  // Mutation for W7 Area: drop setAreaFilter("") from clearFilters.
  // → Area trigger still shows "Cost"; call4.features = ["cost"] ≠ null → test fails.
});

// ─── S4: Initial load text ────────────────────────────────────────────────────
// S4: No test checks the first-load loadingText "Loading agent activity".

describe("S4 — initial load: table shows 'Loading agent activity'", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it("table loadingText is 'Loading agent activity' during the initial fetch", () => {
    let resolve!: (v: QueueResponse) => void;
    const p = new Promise<QueueResponse>((res) => { resolve = res; });
    (fetchQueue as Mock).mockReturnValueOnce(p);
    renderPage();
    const table = createWrapper(document.body).findTable()!;
    expect(table.findLoadingText()?.getElement().textContent).toBe("Loading agent activity");
    act(() => { resolve(makeResponse(fiftyEvents(), { activityTotal: 50 })); });
  });
});

// ─── Layout: long messages wrap (issues/2026-10-30-cms-narrow-layout) ──────────
//
// Unwrapped, "What happened" grew to its longest message: the table was 1,226 px wide at every window
// width and Area and Open sat off-screen on laptop widths. Cloudscape's `wrapLines` puts its
// body-cell-wrap class on each cell's content div; without it the content is `white-space: nowrap`.

describe("Layout — long messages wrap instead of widening the table", () => {
  const LONG =
    "Move 9 vehicles from Austin Downtown to Austin Airport: Austin Airport short 44 vehicles from 2026-11-01, Downtown has 12 spare";

  beforeEach(() => {
    vi.clearAllMocks();
    const event = { ...makeEvent(1), headline: LONG } as ActivityEvent;
    (fetchQueue as Mock).mockResolvedValue(makeResponse([event], { activityTotal: 1 }));
  });

  it("the What happened cell holds the message and wraps it", async () => {
    renderPage();
    await screen.findByText(LONG);
    const table = createWrapper(document.body).findTable()!;
    const cell = table.findBodyCell(1, 3)!;
    // Precondition: column 3 is What happened and holds this message.
    expect(cell.getElement().textContent).toBe(LONG);
    const content = cell.getElement().querySelector('[class*="body-cell-content"]');
    expect(content).not.toBeNull();
    expect(content!.className).toMatch(/body-cell-wrap/);
  });

  // Only the message wraps. Time ("Sep 1, 1:45 PM" for an older event), Agent ("Vehicle health
  // agent") and Area stay on one line, so those columns size to their text as they did before.
  it("Time, Agent and Area stay on one line; What happened does not", async () => {
    const event = {
      ...makeEvent(1),
      at: "2026-09-01T13:45:00Z",
      agentId: "agent-2-vehicle-health",
      feature: "health",
      headline: LONG,
    } as ActivityEvent;
    (fetchQueue as Mock).mockResolvedValue(makeResponse([event], { activityTotal: 1 }));
    renderPage();
    await screen.findByText(LONG);
    const table = createWrapper(document.body).findTable()!;
    const oneLine = (col: number) => {
      const cell = table.findBodyCell(1, col)!.getElement();
      const span = [...cell.querySelectorAll("span")].find((s) => s.style.whiteSpace === "nowrap");
      return { text: cell.textContent, nowrapText: span?.textContent ?? null };
    };
    const time = oneLine(1);
    // Precondition: the dated form ("Sep 1, …"; the day depends on the test machine's timezone),
    // not today's time-only form.
    expect(time.text).toMatch(/^[A-Z][a-z]{2} \d{1,2}, /);
    expect(time.nowrapText).toBe(time.text);
    const agent = oneLine(2);
    expect(agent.text).not.toBe("");
    expect(agent.nowrapText).toBe(agent.text);
    const area = oneLine(4);
    expect(area.text).not.toBe("");
    expect(area.nowrapText).toBe(area.text);
    expect(oneLine(3).nowrapText).toBeNull();
  });
});
