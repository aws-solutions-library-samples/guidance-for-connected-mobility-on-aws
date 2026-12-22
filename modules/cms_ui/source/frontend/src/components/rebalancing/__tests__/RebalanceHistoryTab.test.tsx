// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for RebalanceHistoryTab (spec G7E-D9, D6, D11).
//
// Mutation log:
//   M1 (outcome-null-as-0): rendering 0 instead of "—" when outcome is null and outcomesUnavailable
//       → CATCHES-outcome-null-as-0-mutant fails (checks for no zero and no "0 hrs").
//   M2 (review-date-skipped): returning "—" for null outcome even when reviewAvailableOn is set
//       → CATCHES-review-date-skipped-mutant fails (checks for "Review on ...").
//   M3 (history-for-depot): showing the history tab for depot fleets
//       → caught by FleetRebalancingDashboard.unavailable.test.tsx
//         "CATCHES-history-tab-on-depot-mutant" test.

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as rebalanceSource from "../rebalanceSource";
import RebalanceHistoryTab from "../RebalanceHistoryTab";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

vi.mock("../rebalanceSource", async (importOriginal) => {
  const original = await importOriginal<typeof import("../rebalanceSource")>();
  return { ...original, fetchMoves: vi.fn() };
});

const mockFetchMoves = vi.mocked(rebalanceSource.fetchMoves);

const FLEET_ID = "demo-rental-carshare";

/** Location items used to resolve names in From/To columns. */
const LOCATION_ITEMS: rebalanceSource.LocationItem[] = [
  {
    locationId: "ORD-AIRPORT",
    name: "Chicago Airport",
    metro: "Chicago",
    district: null,
    locationType: "hub",
    latitude: 41.97,
    longitude: -87.91,
    parkingSpaces: null,
    assignedVehicles: null,
    createdAt: null,
  },
  {
    locationId: "ORD-DOWNTOWN",
    name: "Chicago Downtown",
    metro: "Chicago",
    district: null,
    locationType: "hub",
    latitude: 41.88,
    longitude: -87.63,
    parkingSpaces: null,
    assignedVehicles: null,
    createdAt: null,
  },
  {
    locationId: "DTW-HUB",
    name: "Downtown Hub",
    metro: "Detroit",
    district: null,
    locationType: "hub",
    latitude: 42.33,
    longitude: -83.05,
    parkingSpaces: null,
    assignedVehicles: null,
    createdAt: null,
  },
];

/** A move with no outcome yet — reviewAvailableOn set. */
const ROW_PENDING: rebalanceSource.MoveRow = {
  moveId: "AVX-ACT-abc123",
  fromLocationId: "ORD-AIRPORT",
  toLocationId: "ORD-DOWNTOWN",
  vins: ["MRD-ABC123", "MRD-DEF456"],
  vehiclesRecommended: 4,
  vehiclesApproved: 2,
  effectiveDate: "2026-10-08",
  transferCostUsd: 84.0,
  predictedOnRentHoursGain: 28.0,
  predictedTurnawaysAvoided: 2,
  reviewAvailableOn: "2026-10-15",
  outcome: null,
  decidedByKind: "operator",
  createdAt: "2026-10-07T09:14:00Z",
};

/** A move with an outcome present. */
const ROW_WITH_OUTCOME: rebalanceSource.MoveRow = {
  moveId: "AVX-ACT-xyz789",
  fromLocationId: "ORD-AIRPORT",
  toLocationId: "DTW-HUB",
  vins: ["MRD-GHI789"],
  vehiclesRecommended: 1,
  vehiclesApproved: 1,
  effectiveDate: "2026-10-01",
  transferCostUsd: 42.0,
  predictedOnRentHoursGain: 28.0,
  predictedTurnawaysAvoided: 1,
  reviewAvailableOn: "2026-10-08",
  outcome: {
    actualOnRentHoursGain: 31.2,
    actualTurnawaysAtDestination: 1,
    sourceActualTurnaways: 0,
    ratioHours: 1.11,
    method: "8-week same-weekday mean × 4-week trend, or reservation pickup if higher",
  },
  decidedByKind: "operator",
  createdAt: "2026-10-01T09:00:00Z",
};

function makeDataRead(
  rows: rebalanceSource.MoveRow[],
  outcomesUnavailable?: boolean,
): rebalanceSource.MovesRead {
  const r: rebalanceSource.MovesRead = {
    state: "data",
    fleetId: FLEET_ID,
    rows,
    nextToken: null,
  };
  if (outcomesUnavailable) {
    (r as Extract<rebalanceSource.MovesRead, { state: "data" }>).outcomesUnavailable = true;
  }
  return r;
}

beforeEach(() => {
  mockFetchMoves.mockReset();
});

// ── No fleet ───────────────────────────────────────────────────────────────────

describe("RebalanceHistoryTab: no fleet", () => {
  it("shows unavailable, does not call fetchMoves", async () => {
    render(<RebalanceHistoryTab fleetId="" />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-history").textContent).toContain("Unavailable"),
    );
    expect(mockFetchMoves).not.toHaveBeenCalled();
  });
});

// ── Outcome rendering ──────────────────────────────────────────────────────────

describe("RebalanceHistoryTab: outcome rendering", () => {
  it("CATCHES-review-date-skipped-mutant: null outcome with reviewAvailableOn shows 'Review on <date>'", async () => {
    // Mutation: returning "—" even when reviewAvailableOn is set — caught by this assertion.
    mockFetchMoves.mockResolvedValue(makeDataRead([ROW_PENDING]));
    render(<RebalanceHistoryTab fleetId={FLEET_ID} locationItems={LOCATION_ITEMS} />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-history").textContent).toContain(
        "Chicago Airport",
      ),
    );
    expect(screen.getByTestId("rebalance-panel-history").textContent).toContain(
      "Review on 2026-10-15",
    );
  });

  it("present outcome shows actual hours and ratio", async () => {
    mockFetchMoves.mockResolvedValue(makeDataRead([ROW_WITH_OUTCOME]));
    render(<RebalanceHistoryTab fleetId={FLEET_ID} />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-history").textContent).toContain("31.2 hrs"),
    );
    expect(screen.getByTestId("rebalance-panel-history").textContent).toContain("1.11");
  });

  it("CATCHES-outcome-null-as-0-mutant: outcomesUnavailable=true renders dash, not 0", async () => {
    // Mutation: rendering 0 (or "0 hrs") when outcomesUnavailable is true and outcome is null.
    // Caught by: the cell must not contain "0 hrs" and must not show a zero value.
    mockFetchMoves.mockResolvedValue(makeDataRead([ROW_PENDING], true));
    render(<RebalanceHistoryTab fleetId={FLEET_ID} locationItems={LOCATION_ITEMS} />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-history").textContent).toContain(
        "Chicago Airport",
      ),
    );
    // The outcome banner tells the user outcomes are unavailable.
    expect(screen.getByTestId("history-outcomes-unavailable")).toBeInTheDocument();
    expect(screen.getByTestId("history-outcomes-unavailable").textContent).toContain(
      "unavailable",
    );
    // The cell renders "—", never "0 hrs".
    const outcomeEl = screen.getByTestId("outcome-unavailable");
    expect(outcomeEl.textContent).toBe("—");
    expect(outcomeEl.textContent).not.toMatch(/\b0\b/);
    // The full panel text must not contain "0 hrs" or "Review on" for this row.
    const text = screen.getByTestId("rebalance-panel-history").textContent ?? "";
    expect(text).not.toContain("0 hrs");
    expect(text).not.toContain("Review on");
  });

  it("null outcome without outcomesUnavailable shows 'Review on', not 0", async () => {
    mockFetchMoves.mockResolvedValue(makeDataRead([ROW_PENDING], false));
    render(<RebalanceHistoryTab fleetId={FLEET_ID} />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-history").textContent).toContain(
        "Review on 2026-10-15",
      ),
    );
    const text = screen.getByTestId("rebalance-panel-history").textContent ?? "";
    expect(text).not.toContain("0 hrs");
  });
});

// ── Unavailability ─────────────────────────────────────────────────────────────

describe("RebalanceHistoryTab: unavailability", () => {
  it("unavailable source shows Unavailable with reason, no table", async () => {
    mockFetchMoves.mockResolvedValue({ state: "unavailable", reason: "Cache stale." });
    render(<RebalanceHistoryTab fleetId={FLEET_ID} />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-history").textContent).toContain("Unavailable"),
    );
    expect(screen.getByTestId("rebalance-panel-history").textContent).toContain("Cache stale.");
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("no zero appears in unavailable state", async () => {
    mockFetchMoves.mockResolvedValue({ state: "unavailable", reason: "No data." });
    render(<RebalanceHistoryTab fleetId={FLEET_ID} />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-history").textContent).toContain("Unavailable"),
    );
    const text = screen.getByTestId("rebalance-panel-history").textContent ?? "";
    expect(text).not.toMatch(/(^|[^\d.,])0(\.0+)?(?![\d.,])/);
  });
});

// ── Empty moves ────────────────────────────────────────────────────────────────

describe("RebalanceHistoryTab: empty", () => {
  it("empty rows shows 'No moves recorded.', no table", async () => {
    mockFetchMoves.mockResolvedValue(makeDataRead([]));
    render(<RebalanceHistoryTab fleetId={FLEET_ID} />);
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-history").textContent).toContain(
        "No moves recorded.",
      ),
    );
    expect(screen.queryByRole("table")).toBeNull();
  });
});

// ── Fetch params ───────────────────────────────────────────────────────────────

describe("RebalanceHistoryTab: fetch params", () => {
  it("calls fetchMoves with the correct fleetId", async () => {
    mockFetchMoves.mockResolvedValue(makeDataRead([]));
    render(<RebalanceHistoryTab fleetId={FLEET_ID} />);
    await waitFor(() => expect(mockFetchMoves).toHaveBeenCalled());
    expect(mockFetchMoves.mock.calls[0][0].fleetId).toBe(FLEET_ID);
  });
});


// ── Pagination token (c-W9) ───────────────────────────────────────────────────

describe("RebalanceHistoryTab: nextToken / Load more", () => {
  it("c-W9: shows a Load-more button when nextToken is non-null and says list is cut", async () => {
    mockFetchMoves.mockResolvedValueOnce({
      state: "data", fleetId: FLEET_ID, rows: [ROW_PENDING], nextToken: "tok1",
    });
    render(<RebalanceHistoryTab fleetId={FLEET_ID} locationItems={LOCATION_ITEMS} />);
    await waitFor(() => screen.getByText("Chicago Airport"));
    // A note saying the list is cut and a Load more button must be present.
    expect(screen.getByTestId("history-load-more-note")).toBeDefined();
    expect(screen.getByTestId("history-load-more-btn")).toBeDefined();
  });

  it("c-W9: no Load-more button when nextToken is null", async () => {
    mockFetchMoves.mockResolvedValueOnce(makeDataRead([ROW_PENDING]));
    render(<RebalanceHistoryTab fleetId={FLEET_ID} locationItems={LOCATION_ITEMS} />);
    await waitFor(() => screen.getByText("Chicago Airport"));
    expect(screen.queryByTestId("history-load-more-btn")).toBeNull();
  });

  it("c-W9: clicking Load more appends next page and hides button when no further token", async () => {
    mockFetchMoves
      .mockResolvedValueOnce({
        state: "data", fleetId: FLEET_ID, rows: [ROW_PENDING], nextToken: "tok1",
      })
      .mockResolvedValueOnce({
        state: "data", fleetId: FLEET_ID, rows: [ROW_WITH_OUTCOME], nextToken: null,
      });
    const { getByTestId, queryByTestId } = render(
      <RebalanceHistoryTab fleetId={FLEET_ID} locationItems={LOCATION_ITEMS} />,
    );
    await waitFor(() => getByTestId("history-load-more-btn"));
    getByTestId("history-load-more-btn").click();
    // After loading, the second-page row appears and the button is gone.
    await waitFor(() => screen.getByTestId("outcome-actual"));
    expect(queryByTestId("history-load-more-btn")).toBeNull();
    // second fetchMoves call used the token.
    expect(mockFetchMoves.mock.calls[1][0].nextToken).toBe("tok1");
  });
});


// ── W4: Load-more cancellation / later-page outcomesUnavailable / failed load ──

import { act } from "@testing-library/react";

describe("RebalanceHistoryTab: W4 Load-more guards", () => {
  it("W4-cancel: fleet change during in-flight Load-more does not append old-fleet rows or keep its token", async () => {
    const FLEET2 = "other-fleet";
    let resolvePage2!: (v: rebalanceSource.MovesRead) => void;

    mockFetchMoves
      .mockResolvedValueOnce({
        state: "data", fleetId: FLEET_ID, rows: [ROW_PENDING], nextToken: "tok1",
      })
      .mockImplementationOnce(
        () => new Promise<rebalanceSource.MovesRead>((res) => { resolvePage2 = res; }),
      )
      .mockResolvedValueOnce({ state: "data", fleetId: FLEET2, rows: [], nextToken: null });

    const { rerender } = render(
      <RebalanceHistoryTab fleetId={FLEET_ID} locationItems={LOCATION_ITEMS} />,
    );

    // Wait for page 1 to load and show Load-more button.
    await waitFor(() => screen.getByTestId("history-load-more-btn"));

    // Start the Load-more request (page2Promise deferred — not yet resolved).
    screen.getByTestId("history-load-more-btn").click();

    // Fleet changes before Load-more resolves.
    rerender(<RebalanceHistoryTab fleetId={FLEET2} locationItems={LOCATION_ITEMS} />);

    // Wait for new-fleet data to be shown (empty).
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-history").textContent).toContain("No moves recorded."),
    );

    // Resolve the old fleet's Load-more with a row whose outcome text is distinctive.
    await act(async () => {
      resolvePage2({ state: "data", fleetId: FLEET_ID, rows: [ROW_WITH_OUTCOME], nextToken: "stale-tok" });
    });

    // Old-fleet row must not appear: "31.2 hrs" (ROW_WITH_OUTCOME's outcome text).
    const text = screen.getByTestId("rebalance-panel-history").textContent ?? "";
    expect(text).not.toContain("31.2 hrs");
    // Stale token must not be set: no Load-more button should appear.
    expect(screen.queryByTestId("history-load-more-btn")).toBeNull();
  });

  it("W4-outunavail: later page outcomesUnavailable=true renders dash, not 'Review on', for that page's rows", async () => {
    const ROW_LATER: rebalanceSource.MoveRow = {
      ...ROW_PENDING,
      moveId: "AVX-ACT-later",
      reviewAvailableOn: "2026-11-01",
    };

    mockFetchMoves
      .mockResolvedValueOnce({
        state: "data", fleetId: FLEET_ID, rows: [ROW_PENDING], nextToken: "tok1",
      } as rebalanceSource.MovesRead)
      .mockResolvedValueOnce({
        state: "data", fleetId: FLEET_ID, rows: [ROW_LATER], nextToken: null, outcomesUnavailable: true,
      } as rebalanceSource.MovesRead);

    render(<RebalanceHistoryTab fleetId={FLEET_ID} locationItems={LOCATION_ITEMS} />);

    // Page 1 loaded — Load-more button present.
    await waitFor(() => screen.getByTestId("history-load-more-btn"));

    screen.getByTestId("history-load-more-btn").click();

    // Wait for Load-more to finish (button gone).
    await waitFor(() => expect(screen.queryByTestId("history-load-more-btn")).toBeNull());

    // Page 2's row has reviewAvailableOn "2026-11-01"; because outcomesUnavailable was true on
    // that page, the cell must render "—", not "Review on 2026-11-01".
    const text = screen.getByTestId("rebalance-panel-history").textContent ?? "";
    expect(text).not.toContain("Review on 2026-11-01");
  });

  it("fe3-h-outunavail-noreset: fleet change resets extraOutcomesUnavail; fleet B shows 'Review on <date>', not banner", async () => {
    const FLEET2 = "fleet-b-outunavail";
    mockFetchMoves
      .mockResolvedValueOnce({
        state: "data", fleetId: FLEET_ID, rows: [ROW_PENDING], nextToken: "tok1",
      } as rebalanceSource.MovesRead)
      .mockResolvedValueOnce({
        state: "data", fleetId: FLEET_ID,
        rows: [{ ...ROW_PENDING, moveId: "AVX-ACT-page2" }],
        nextToken: null, outcomesUnavailable: true,
      } as rebalanceSource.MovesRead)
      .mockResolvedValueOnce({
        state: "data", fleetId: FLEET2, rows: [ROW_PENDING], nextToken: null,
      } as rebalanceSource.MovesRead);

    const { rerender } = render(
      <RebalanceHistoryTab fleetId={FLEET_ID} locationItems={LOCATION_ITEMS} />,
    );
    await waitFor(() => screen.getByTestId("history-load-more-btn"));
    screen.getByTestId("history-load-more-btn").click();
    // Fleet A: banner appears — prevents vacuous pass
    await waitFor(() =>
      expect(screen.getByTestId("history-outcomes-unavailable").textContent).toContain(
        "Outcome data is currently unavailable.",
      ),
    );

    rerender(<RebalanceHistoryTab fleetId={FLEET2} locationItems={LOCATION_ITEMS} />);

    // Fleet B: pending row shows "Review on 2026-10-15"; banner must be absent
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-history").textContent).toContain("Review on 2026-10-15"),
    );
    expect(screen.queryByTestId("history-outcomes-unavailable")).toBeNull();
  });

  it("W4-error: a failed Load-more shows the reason, not silent", async () => {
    mockFetchMoves
      .mockResolvedValueOnce({
        state: "data", fleetId: FLEET_ID, rows: [ROW_PENDING], nextToken: "tok1",
      })
      .mockResolvedValueOnce({ state: "unavailable", reason: "Upstream failed." });

    render(<RebalanceHistoryTab fleetId={FLEET_ID} locationItems={LOCATION_ITEMS} />);

    await waitFor(() => screen.getByTestId("history-load-more-btn"));
    screen.getByTestId("history-load-more-btn").click();

    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-history").textContent).toContain("Upstream failed."),
    );
  });

  it("fe3-h-error-noreset: fleet change resets loadMoreError; fleet B does not show fleet A's error", async () => {
    const FLEET2 = "fleet-b-error";
    mockFetchMoves
      .mockResolvedValueOnce({
        state: "data", fleetId: FLEET_ID, rows: [ROW_PENDING], nextToken: "tok1",
      } as rebalanceSource.MovesRead)
      .mockResolvedValueOnce({ state: "unavailable", reason: "Fleet A load-more failure." } as rebalanceSource.MovesRead)
      .mockResolvedValueOnce({
        state: "data", fleetId: FLEET2, rows: [], nextToken: null,
      } as rebalanceSource.MovesRead);

    const { rerender } = render(
      <RebalanceHistoryTab fleetId={FLEET_ID} locationItems={LOCATION_ITEMS} />,
    );
    await waitFor(() => screen.getByTestId("history-load-more-btn"));
    screen.getByTestId("history-load-more-btn").click();
    // Fleet A: error appears — prevents vacuous pass
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-history").textContent).toContain("Fleet A load-more failure."),
    );

    rerender(<RebalanceHistoryTab fleetId={FLEET2} locationItems={LOCATION_ITEMS} />);

    // Fleet B: no moves; fleet A's error must be absent
    await waitFor(() =>
      expect(screen.getByTestId("rebalance-panel-history").textContent).toContain("No moves recorded."),
    );
    expect(screen.queryByTestId("history-load-more-error")).toBeNull();
  });
});


// ── Pagination (c-W8) ──────────────────────────────────────────────────────────

describe("RebalanceHistoryTab: pagination", () => {
  it("c-W8: 26 rows renders pager with 2 pages; only first 25 rows appear on page 1", async () => {
    const rows26: rebalanceSource.MoveRow[] = Array.from({ length: 26 }, (_, i) => ({
      moveId: `move-${i}`,
      fromLocationId: `from-loc-${i}`,
      toLocationId: "to-loc",
      vins: [],
      vehiclesRecommended: 1,
      vehiclesApproved: 1,
      effectiveDate: "2026-10-08",
      transferCostUsd: null,
      predictedOnRentHoursGain: null,
      predictedTurnawaysAvoided: null,
      reviewAvailableOn: null,
      outcome: null,
      decidedByKind: "operator",
      createdAt: null,
    }));
    // nextToken null: no load-more button, all 26 rows available immediately.
    mockFetchMoves.mockResolvedValue(makeDataRead(rows26));
    render(<RebalanceHistoryTab fleetId={FLEET_ID} />);
    // No locationItems: fromLocationId falls back as the display text.
    await waitFor(() => screen.getByText("from-loc-0"));

    // Pager must appear for 26 rows (PAGE_SIZE = 25).
    await waitFor(() => {
      expect(createWrapper(document.body).findPagination(), "pagination should appear for 26 rows").not.toBeNull();
    });
    const pager = createWrapper(document.body).findPagination()!;

    // Row 25 (the 26th) must NOT be visible on page 1.
    expect(screen.queryByText("from-loc-25")).toBeNull();

    // Navigate to page 2: row 25 appears, row 0 leaves.
    pager.findPageNumberByIndex(2)!.click();
    await waitFor(() => expect(screen.getByText("from-loc-25")).toBeInTheDocument());
    expect(screen.queryByText("from-loc-0")).toBeNull();
  });
});
