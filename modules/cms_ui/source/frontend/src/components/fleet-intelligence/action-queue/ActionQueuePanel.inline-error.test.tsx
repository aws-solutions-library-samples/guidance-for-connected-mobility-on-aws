// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// A queue read that fails, or answers `unavailable`, shows its sentence inside the
// Recommendations table with a Retry button. The table's header, Status and VIN filters and
// (after a page turn) the page control stay, and Retry asks for the same page again.
// CMS issues/2026-11-02-fi-group-decline-shows-approved/ (review P3i, AVX spec
// 2026-10-27-avx-findings-retention review-cms-c2-cycle3.md).

import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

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

vi.mock("../../fleet-filter/FleetFilter", () => ({
  useFleetFilter: vi.fn(() => ({ selectedFleetId: "FLEET-A", setSelectedFleetId: vi.fn() })),
}));

vi.mock("../../../auth/useUserRole", () => ({
  useUserRole: vi.fn(() => ({
    isAdmin: false, isOperator: true, isViewer: false, isGuest: false, canWrite: true,
  })),
}));

vi.mock("../../tco/AutoApprovalRules", () => ({
  default: () => <div data-testid="rules-stub" />,
}));

vi.mock("../../../hooks/useDealerOptions", () => ({
  useDealerOptions: () => ({ options: [], status: "ready" as const, error: undefined }),
  dealerPlaceholder: () => "Choose a service centre…",
}));

import { fetchQueue, QueueApiError } from "./actionQueueApi";
import type { QueueItem, QueueResponse } from "./actionQueueApi";
import { useFleetFilter } from "../../fleet-filter/FleetFilter";
import ActionQueuePanel from "./ActionQueuePanel";

function makeItem(findingId: string, headline: string): QueueItem {
  return {
    findingId,
    agentId: "agent-fi-cost",
    findingKind: "fleet.cost.anomaly",
    feature: "cost",
    severity: "attention",
    confidence: "high",
    headline,
    detail: null,
    computedAt: "2026-11-02T02:00:00Z",
    expiresAt: null,
    agentVersion: "0.1.0",
    vin: `VIN-${findingId}`,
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
  };
}

const page = (n: number) =>
  Array.from({ length: 10 }, (_, i) => makeItem(`P${n}-${i}`, `Page ${n} item ${i}`));

function paged(
  items: QueueItem[],
  opts: { nextCursor?: string | null; itemsTotal?: number; groups?: unknown[]; queueState?: string; reason?: string } = {},
): QueueResponse {
  return {
    queueState: opts.queueState ?? "data",
    ...(opts.reason ? { reason: opts.reason } : {}),
    checkedAt: "2026-11-02T17:00:00Z",
    asOf: "2026-11-02T16:59:00Z",
    fleetsChecked: 1,
    items,
    summary: { total: opts.itemsTotal ?? items.length, awaitingDecision: 0, informational: 0, byStatus: {}, byFeature: {}, pendingEstimatedValueUsd: null },
    activity: [],
    activityTotal: 0,
    agents: [],
    neverRan: [],
    view: "page",
    nextCursor: opts.nextCursor ?? null,
    itemsTotal: opts.itemsTotal ?? items.length,
    groups: opts.groups ?? [],
  } as unknown as QueueResponse;
}

const fhGroup = {
  groupType: "fleet_health",
  key: "P0A0D\0dealer-portland\0book_fleet_service",
  count: 2,
  memberIds: ["G1", "G2"],
  members: [
    { findingId: "G1", vin: "VFH-1", headline: "Stop-driving fault P0A0D" },
    { findingId: "G2", vin: "VFH-2", headline: "Stop-driving fault P0A0D" },
  ],
  disclosureTxt: ["Stop driving now."],
};

const table = () => createWrapper(document.body).findTable()!;

/** The table is still the panel's body: header, both filters, and the error inside its empty slot. */
function expectTableWithInlineError(testId: "queue-error" | "queue-unavailable") {
  const t = table();
  expect(t).not.toBeNull();
  expect(t.findHeaderSlot()!.getElement().textContent).toMatch(/Recommendations/);
  expect(t.findFilterSlot()!.getElement().querySelector('[data-testid="queue-status-filter"]')).not.toBeNull();
  expect(t.findFilterSlot()!.getElement().querySelector('[data-testid="queue-vin-filter"]')).not.toBeNull();
  const empty = t.findEmptySlot();
  expect(empty).not.toBeNull();
  expect(empty!.getElement().querySelector(`[data-testid="${testId}"]`)).not.toBeNull();
  expect(empty!.getElement().querySelector('[data-testid="queue-retry"]')).not.toBeNull();
}

const cursorOf = (call: number) => (fetchQueue as Mock).mock.calls[call][0].cursor;

beforeEach(() => {
  vi.clearAllMocks();
  (fetchQueue as Mock).mockReset();
  (useFleetFilter as Mock).mockReturnValue({ selectedFleetId: "FLEET-A", setSelectedFleetId: vi.fn() });
});

afterEach(() => vi.restoreAllMocks());

describe("a failed page turn shows the error inside the table, with Retry", () => {
  it("keeps the header, filters, page control and group cards; Retry asks for the same page", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(paged(page(1), { nextCursor: "c2", itemsTotal: 20, groups: [fhGroup] }))
      .mockRejectedValueOnce(new QueueApiError(503, "avx_error"))
      .mockResolvedValueOnce(paged(page(2), { itemsTotal: 20 }));
    render(<ActionQueuePanel features={["cost", "health"]} />);
    await screen.findByText("Page 1 item 0");
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await screen.findByTestId("queue-error");

    expectTableWithInlineError("queue-error");
    expect(screen.queryByText("Page 1 item 0")).toBeNull(); // page 1's rows aren't shown as page 2
    expect(table().findHeaderSlot()!.getElement().textContent).toMatch(/\(20\)/);
    const pager = table().findPagination()!;
    expect(pager.findCurrentPage().getElement().textContent).toBe("2");
    expect(screen.getByTestId("fh-group-card")).toBeTruthy();
    expect(screen.getByTestId("rules-stub")).toBeTruthy();

    fireEvent.click(screen.getByTestId("queue-retry"));
    await screen.findByText("Page 2 item 0");
    expect(fetchQueue).toHaveBeenCalledTimes(3);
    expect(cursorOf(1)).toBe("c2");
    expect(cursorOf(2)).toBe("c2");
    expect(screen.queryByTestId("queue-error")).toBeNull();
  });

  it("an unavailable answer to a page turn shows its sentence inside the table, and Retry asks for that page", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(paged(page(1), { nextCursor: "c2", itemsTotal: 20 }))
      .mockResolvedValueOnce(paged([], { itemsTotal: 0, queueState: "unavailable", reason: "runs_unreadable" }))
      .mockResolvedValueOnce(paged(page(2), { itemsTotal: 20 }));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Page 1 item 0");
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    const sentence = await screen.findByTestId("queue-unavailable");
    expect(sentence.textContent).toMatch(/run records couldn't be read/);

    expectTableWithInlineError("queue-unavailable");
    expect(table().findPagination()!.findCurrentPage().getElement().textContent).toBe("2");

    fireEvent.click(screen.getByTestId("queue-retry"));
    await screen.findByText("Page 2 item 0");
    expect(cursorOf(2)).toBe("c2");
  });

  it("going to another page after a failed one clears the error", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(paged(page(1), { nextCursor: "c2", itemsTotal: 20 }))
      .mockRejectedValueOnce(new QueueApiError(503, "avx_error"))
      .mockResolvedValueOnce(paged(page(1), { nextCursor: "c2", itemsTotal: 20 }));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Page 1 item 0");
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    await screen.findByTestId("queue-error");
    fireEvent.click(screen.getByRole("button", { name: "Page 1" }));
    await screen.findByText("Page 1 item 0");
    expect(cursorOf(2)).toBeUndefined();
    expect(screen.queryByTestId("queue-error")).toBeNull();
  });
});

describe("a failed first read draws the table with the error inside it, with Retry", () => {
  it("shows the header and filters with the error; Retry asks for page 1 again", async () => {
    (fetchQueue as Mock)
      .mockRejectedValueOnce(new QueueApiError(503, "avx_error"))
      .mockResolvedValueOnce(paged(page(1), { itemsTotal: 10 }));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("queue-error");
    expectTableWithInlineError("queue-error");
    expect(screen.getByTestId("rules-stub")).toBeTruthy();

    fireEvent.click(screen.getByTestId("queue-retry"));
    await screen.findByText("Page 1 item 0");
    expect(fetchQueue).toHaveBeenCalledTimes(2);
    expect(cursorOf(1)).toBeUndefined();
    expect((fetchQueue as Mock).mock.calls[1][0].view).toBe("page");
  });

  it("an unavailable first answer shows its sentence in the table; Retry asks view=page again", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(paged([], { itemsTotal: 0, queueState: "unavailable", reason: "queue_unreadable" }))
      .mockResolvedValueOnce(paged(page(1), { itemsTotal: 10 }));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("queue-unavailable");
    expectTableWithInlineError("queue-unavailable");

    fireEvent.click(screen.getByTestId("queue-retry"));
    await screen.findByText("Page 1 item 0");
    expect((fetchQueue as Mock).mock.calls[1][0].view).toBe("page");
  });

  it("an unavailable answer without view=page doesn't switch the panel off paging: Retry still asks view=page", async () => {
    const noView = paged([], { itemsTotal: 0, queueState: "unavailable", reason: "runs_unreadable" }) as unknown as Record<string, unknown>;
    delete noView.view;
    (fetchQueue as Mock)
      .mockResolvedValueOnce(noView)
      .mockResolvedValueOnce(paged(page(1), { itemsTotal: 10 }));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("queue-unavailable");
    fireEvent.click(screen.getByTestId("queue-retry"));
    await screen.findByText("Page 1 item 0");
    expect((fetchQueue as Mock).mock.calls[1][0].view).toBe("page");
  });

  it("view=full fallback: a failed read shows the table with Retry, and Retry asks view=full again", async () => {
    (fetchQueue as Mock)
      .mockRejectedValueOnce(new QueueApiError(400, "invalid_filter"))
      .mockRejectedValueOnce(new QueueApiError(503, "avx_error"))
      .mockResolvedValueOnce({ ...paged(page(1)), view: undefined });
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("queue-error");
    expectTableWithInlineError("queue-error");
    fireEvent.click(screen.getByTestId("queue-retry"));
    await screen.findByText("Page 1 item 0");
    expect(fetchQueue).toHaveBeenCalledTimes(3);
    expect((fetchQueue as Mock).mock.calls[2][0].view).toBeUndefined();
  });

  it("changing a filter after a failed first read asks again for the new query", async () => {
    (fetchQueue as Mock)
      .mockRejectedValueOnce(new QueueApiError(503, "avx_error"))
      .mockResolvedValueOnce(paged(page(1), { itemsTotal: 10 }));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("queue-error");
    const sel = createWrapper(document.body).findSelect('[data-testid="queue-status-filter"]')!;
    await act(async () => sel.openDropdown());
    await act(async () => sel.selectOptionByValue("pending"));
    await screen.findByText("Page 1 item 0");
    await waitFor(() => expect((fetchQueue as Mock).mock.calls[1][0].status).toBe("pending"));
  });
});

// Review cycle 1 Warning (review-cycle1.md, probes P1/P2/P2f): a re-read of a query whose page 1
// was answered earlier must not keep ANOTHER query's failure on screen as "the last answer".
describe("going back to an earlier query after another query failed", () => {
  function deferred() {
    let reject!: (e: unknown) => void;
    let resolve!: (v: unknown) => void;
    const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
    return { promise, resolve, reject };
  }
  async function pickStatus(value: string) {
    const sel = createWrapper(document.body).findSelect('[data-testid="queue-status-filter"]')!;
    await act(async () => sel.openDropdown());
    await act(async () => sel.selectOptionByValue(value));
  }
  const UNAVAILABLE = /run records couldn't be read/;

  it("fleet X → fleet Y unavailable → X: loading while X reads, then X's own failure, not Y's sentence", async () => {
    const xAgain = deferred();
    (fetchQueue as Mock)
      .mockResolvedValueOnce(paged(page(1), { itemsTotal: 10 }))
      .mockResolvedValueOnce(paged([], { itemsTotal: 0, queueState: "unavailable", reason: "runs_unreadable" }))
      .mockImplementationOnce(() => xAgain.promise);
    const { rerender } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Page 1 item 0");
    (useFleetFilter as Mock).mockReturnValue({ selectedFleetId: "FLEET-B", setSelectedFleetId: vi.fn() });
    rerender(<ActionQueuePanel features={["cost"]} />);
    expect((await screen.findByTestId("queue-unavailable")).textContent).toMatch(UNAVAILABLE);

    (useFleetFilter as Mock).mockReturnValue({ selectedFleetId: "FLEET-A", setSelectedFleetId: vi.fn() });
    rerender(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    await screen.findByTestId("queue-loading");
    expect(screen.queryByTestId("queue-unavailable")).toBeNull();
    expect(screen.queryByTestId("queue-retry")).toBeNull();

    await act(async () => xAgain.reject(new QueueApiError(503, "avx_error")));
    expect((await screen.findByTestId("queue-error")).textContent).toBe("The queue couldn't be loaded.");
    expect(screen.queryByTestId("queue-unavailable")).toBeNull();
  });

  it("All → Waiting unavailable → All (Status filter): All's failure shows All's sentence", async () => {
    (fetchQueue as Mock)
      .mockResolvedValueOnce(paged(page(1), { itemsTotal: 10 }))
      .mockResolvedValueOnce(paged([], { itemsTotal: 0, queueState: "unavailable", reason: "runs_unreadable" }))
      .mockRejectedValueOnce(new QueueApiError(503, "avx_error"));
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Page 1 item 0");
    await pickStatus("pending");
    await screen.findByTestId("queue-unavailable");
    await pickStatus("all");
    expect((await screen.findByTestId("queue-error")).textContent).toBe("The queue couldn't be loaded.");
    expect(screen.queryByTestId("queue-unavailable")).toBeNull();
  });

  it("All → Waiting fails → All: the table loads (no Waiting error, no Retry) until All answers", async () => {
    const allAgain = deferred();
    (fetchQueue as Mock)
      .mockResolvedValueOnce(paged(page(1), { itemsTotal: 10 }))
      .mockRejectedValueOnce(new QueueApiError(503, "avx_error"))
      .mockImplementationOnce(() => allAgain.promise);
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Page 1 item 0");
    await pickStatus("pending");
    await screen.findByTestId("queue-error");
    await pickStatus("all");
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(3));
    expect((fetchQueue as Mock).mock.calls[2][0].status).toBe("all");
    await screen.findByTestId("queue-loading");
    expect(screen.queryByTestId("queue-error")).toBeNull();
    expect(screen.queryByTestId("queue-retry")).toBeNull();

    await act(async () => allAgain.resolve(paged(page(1), { itemsTotal: 10 })));
    await screen.findByText("Page 1 item 0");
  });

  it("fleet X → no fleets → X: X's read shows loading, not the no-fleets line (that answer has no query key)", async () => {
    const xAgain = deferred();
    (fetchQueue as Mock)
      .mockResolvedValueOnce(paged(page(1), { itemsTotal: 10 }))
      .mockImplementationOnce(() => xAgain.promise);
    const { rerender } = render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Page 1 item 0");
    (useFleetFilter as Mock).mockReturnValue({ selectedFleetId: "", setSelectedFleetId: vi.fn() });
    rerender(<ActionQueuePanel features={["cost"]} />);
    await screen.findByTestId("queue-no-fleets");
    (useFleetFilter as Mock).mockReturnValue({ selectedFleetId: "FLEET-A", setSelectedFleetId: vi.fn() });
    rerender(<ActionQueuePanel features={["cost"]} />);
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(2));
    await screen.findByTestId("queue-loading");
    expect(screen.queryByTestId("queue-no-fleets")).toBeNull();
    await act(async () => xAgain.reject(new QueueApiError(503, "avx_error")));
    expect((await screen.findByTestId("queue-error")).textContent).toBe("The queue couldn't be loaded.");
  });

  it("Retry after this query answered unavailable shows loading, then the retry's own failure", async () => {
    const retryRead = deferred();
    (fetchQueue as Mock)
      .mockResolvedValueOnce(paged(page(1), { itemsTotal: 10 }))
      .mockRejectedValueOnce(new QueueApiError(503, "avx_error"))
      .mockResolvedValueOnce(paged([], { itemsTotal: 0, queueState: "unavailable", reason: "runs_unreadable" }))
      .mockImplementationOnce(() => retryRead.promise);
    render(<ActionQueuePanel features={["cost"]} />);
    await screen.findByText("Page 1 item 0");
    await pickStatus("pending");
    await screen.findByTestId("queue-error");
    await pickStatus("all");
    expect((await screen.findByTestId("queue-unavailable")).textContent).toMatch(UNAVAILABLE);
    fireEvent.click(screen.getByTestId("queue-retry"));
    await waitFor(() => expect(fetchQueue).toHaveBeenCalledTimes(4));
    await screen.findByTestId("queue-loading");
    expect(screen.queryByTestId("queue-unavailable")).toBeNull();
    await act(async () => retryRead.reject(new QueueApiError(503, "avx_error")));
    expect((await screen.findByTestId("queue-error")).textContent).toBe("The queue couldn't be loaded.");
    expect(screen.queryByTestId("queue-unavailable")).toBeNull();
  });
});
