// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Tests for VehicleLocationAndMoves (spec 2026-10-06-fi-rebalancing-stage-e D6/D9), the
// Location section of the vehicle page's Details tab (issue 2026-10-21-vehicle-page-location-block).
// The page reads /locations once and hands it to the header and to this section, so the
// section takes `locations` as a prop and never fetches it.
// Named mutations:
//   CATCHES-missing-vin-mutant: fetchMoves called with the VIN, not without it.

import { act, render, screen, waitFor, within } from "@testing-library/react";
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { LocationsRead, MovesRead, MoveRow } from "../rebalanceSource";

vi.mock("../rebalanceSource", () => ({
  fetchLocations: vi.fn(),
  fetchMoves: vi.fn(),
}));

import { fetchLocations, fetchMoves } from "../rebalanceSource";
import VehicleLocationAndMoves, { assignedLocationLabel } from "../VehicleLocationAndMoves";

const mockFetchLocations = vi.mocked(fetchLocations);
const mockFetchMoves = vi.mocked(fetchMoves);

const FLEET = "demo-rental-carshare";
const VIN = "1HGCM82633A004352";

const locData = (): LocationsRead => ({
  state: "data",
  fleetId: FLEET,
  rebalancing: true,
  locations: [
    {
      locationId: "ORD-AIRPORT",
      name: "Chicago O'Hare",
      metro: "Chicago",
      district: null,
      locationType: "airport",
      latitude: 41.9742,
      longitude: -87.9073,
      parkingSpaces: 40,
      assignedVehicles: 12,
      createdAt: null,
    },
    {
      locationId: "MDW",
      name: "City Center",
      metro: "Chicago",
      district: null,
      locationType: "urban",
      latitude: 41.7868,
      longitude: -87.7522,
      parkingSpaces: 20,
      assignedVehicles: 7,
      createdAt: null,
    },
  ],
  cachedAt: null,
});

const movesData = (rows: MoveRow[] = []): MovesRead => ({
  state: "data",
  fleetId: FLEET,
  rows,
  nextToken: null,
});

function setup(props: { locationId?: string | null } = {}) {
  mockFetchMoves.mockResolvedValue(movesData());
  render(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locationId={props.locationId} locations={locData()} showMoveHistory={true} />);
}

describe("VehicleLocationAndMoves", () => {
  // ── VIN filter (mutation target) ───────────────────────────────────────────

  it("CATCHES-missing-vin-mutant: fetchMoves called with the vehicle's vin", async () => {
    // Mutation: calling fetchMoves({ fleetId }) without vin.
    // Caught by the vin assertion below.
    setup({ locationId: "ORD-AIRPORT" });
    await waitFor(() => expect(mockFetchMoves).toHaveBeenCalled());
    const call = mockFetchMoves.mock.calls[0][0];
    expect(call.vin).toBe(VIN);
    expect(call.fleetId).toBe(FLEET);
  });

  // ── Location match ─────────────────────────────────────────────────────────

  it("shows the matched location as one value, never the raw type word", async () => {
    setup({ locationId: "ORD-AIRPORT" });
    const value = await screen.findByTestId("vehicle-location-value");
    // The name already carries the metro ("Chicago"), so it isn't repeated.
    expect(value.textContent).toBe("Chicago O'Hare");
    // The stored enum ("airport") is not a label (issue 2026-10-21-vehicle-page-location-block).
    expect(screen.queryByText(/\bairport\b/)).toBeNull();
    // The other location is NOT shown
    expect(screen.queryByText(/City Center/)).toBeNull();
  });

  it("shows a not-found message when locationId has no match in the fleet's locations", async () => {
    setup({ locationId: "UNKNOWN-LOC" });
    await screen.findByText(/UNKNOWN-LOC.*not found/i);
  });

  it("shows 'No location assigned' when locationId is absent", async () => {
    setup();
    await screen.findByText(/No location assigned/i);
  });

  // ── Moves section ──────────────────────────────────────────────────────────

  it("shows 'No moves on record' when the moves list is empty", async () => {
    setup({ locationId: "ORD-AIRPORT" });
    await screen.findByText(/No moves on record/i);
  });

  it("renders a move row with from, to and effective date", async () => {
    mockFetchMoves.mockResolvedValue(
      movesData([
        {
          moveId: "MOVE-001",
          fromLocationId: "MDW",
          toLocationId: "ORD-AIRPORT",
          vins: [VIN],
          vehiclesRecommended: 3,
          vehiclesApproved: 2,
          effectiveDate: "2026-10-10",
          transferCostUsd: 400,
          predictedOnRentHoursGain: 14,
          predictedTurnawaysAvoided: 2,
          reviewAvailableOn: "2026-10-17",
          outcome: null,
          decidedByKind: "operator",
          createdAt: "2026-10-08T09:00:00Z",
        },
      ]),
    );
    render(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locationId="MDW" locations={locData()} showMoveHistory={true} />);
    const row = await screen.findByText(/MDW.*ORD-AIRPORT/);
    expect(row).toBeDefined();
    expect(screen.getByText(/2026-10-10/)).toBeDefined();
  });

  // ── Unavailable path (never 0) ─────────────────────────────────────────────

  it("unavailable locations: shows reason string, not a zero count", async () => {
    mockFetchMoves.mockResolvedValue(movesData());
    render(
      <VehicleLocationAndMoves
        fleetId="demo-delivery-fleet"
        vin={VIN}
        locations={{ state: "unavailable", reason: "Rebalancing data couldn't be read." }}
        showMoveHistory={false}
      />,
    );
    await screen.findByText("Rebalancing data couldn't be read.");
    // 0 must not appear (spec D6: unavailable is never 0)
    expect(screen.queryByText(/^0$/)).toBeNull();
    expect(screen.queryByText("0%")).toBeNull();
  });

  it("unavailable moves: shows reason string, not 0 rows", async () => {
    mockFetchMoves.mockResolvedValue({
      state: "unavailable",
      reason: "Couldn't load this source.",
    });
    render(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locationId="ORD-AIRPORT" locations={locData()} showMoveHistory={true} />);
    await screen.findByText("Couldn't load this source.");
    expect(screen.queryByText(/No moves on record/)).toBeNull();
  });
});


// ── Load more for vehicle moves (c-W9) ─────────────────────────────────────────

describe("VehicleLocationAndMoves: nextToken / Load more", () => {
  it("c-W9: shows Load-more note and button when moves nextToken is non-null", async () => {
    mockFetchMoves.mockResolvedValue({
      state: "data", fleetId: FLEET, rows: [], nextToken: "tok1",
    });
    render(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locations={locData()} showMoveHistory={true} />);
    await screen.findByText(/No moves on record/i);
    expect(screen.getByTestId("moves-load-more-note")).toBeDefined();
    expect(screen.getByTestId("moves-load-more-btn")).toBeDefined();
  });

  it("c-W9: no Load-more button when nextToken is null", async () => {
    setup();
    await screen.findByText(/No moves on record/i);
    expect(screen.queryByTestId("moves-load-more-btn")).toBeNull();
  });

  it("c-W9: clicking Load more fetches with token and appends rows", async () => {
    mockFetchMoves
      .mockResolvedValueOnce({ state: "data", fleetId: FLEET, rows: [], nextToken: "tok1" })
      .mockResolvedValueOnce({
        state: "data", fleetId: FLEET,
        rows: [{
          moveId: "M1", fromLocationId: "MDW", toLocationId: "ORD-AIRPORT",
          vins: [VIN], vehiclesRecommended: 1, vehiclesApproved: 1,
          effectiveDate: "2026-10-01", transferCostUsd: 100,
          predictedOnRentHoursGain: 10, predictedTurnawaysAvoided: 0,
          reviewAvailableOn: null, outcome: null, decidedByKind: null, createdAt: null,
        }],
        nextToken: null,
      });
    render(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locations={locData()} showMoveHistory={true} />);
    await screen.findByTestId("moves-load-more-btn");
    screen.getByTestId("moves-load-more-btn").click();
    await screen.findByText(/MDW.*ORD-AIRPORT/);
    expect(screen.queryByTestId("moves-load-more-btn")).toBeNull();
    // The Load-more call (last fetchMoves call) must include the nextToken.
    const lastCall = mockFetchMoves.mock.calls.at(-1)![0];
    expect(lastCall.nextToken).toBe("tok1");
  });
});



// ── W4 (vehicle page half): Load-more cancellation / vin still sent / failed page ──

describe("VehicleLocationAndMoves: W4 Load-more guards", () => {
  beforeEach(() => vi.clearAllMocks());

  it("W4-vin: Load-more call carries the vehicle's vin", async () => {
    mockFetchMoves
      .mockResolvedValueOnce({ state: "data", fleetId: FLEET, rows: [], nextToken: "tok1" } as MovesRead)
      .mockResolvedValueOnce({ state: "data", fleetId: FLEET, rows: [], nextToken: null } as MovesRead);

    render(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locations={locData()} showMoveHistory={true} />);
    await screen.findByTestId("moves-load-more-btn");
    screen.getByTestId("moves-load-more-btn").click();
    await waitFor(() => expect(mockFetchMoves).toHaveBeenCalledTimes(2));

    const loadMoreCall = mockFetchMoves.mock.calls[1][0];
    // The Load-more call must still carry the vehicle's vin so it lists this
    // vehicle's moves, not the fleet's full history.
    expect(loadMoreCall.vin).toBe(VIN);
    expect(loadMoreCall.nextToken).toBe("tok1");
  });

  it("W4-cancel: vin change during in-flight Load-more does not append old-vin rows or keep stale token", async () => {
    const VIN2 = "2HGCM82633B999999";
    let resolveOldLoadMore!: (v: MovesRead) => void;

    mockFetchMoves
      // page 1 for VIN (has next token)
      .mockResolvedValueOnce({ state: "data", fleetId: FLEET, rows: [], nextToken: "old-tok" } as MovesRead)
      // in-flight Load-more for VIN — deferred, not yet resolved
      .mockImplementationOnce(
        () => new Promise<MovesRead>((res) => { resolveOldLoadMore = res; }),
      )
      // page 1 for VIN2
      .mockResolvedValueOnce({ state: "data", fleetId: FLEET, rows: [], nextToken: null } as MovesRead);

    const { rerender } = render(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locations={locData()} showMoveHistory={true} />);

    await screen.findByTestId("moves-load-more-btn");

    // Start Load-more (in flight).
    screen.getByTestId("moves-load-more-btn").click();

    // Change vin before Load-more resolves.
    rerender(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN2} locations={locData()} showMoveHistory={true} />);

    // movesNextToken cleared synchronously by the vin-change effect → button gone.
    await waitFor(() =>
      expect(screen.queryByTestId("moves-load-more-btn")).toBeNull(),
    );

    // Resolve the stale Load-more with a row whose text is distinctive.
    await act(async () => {
      resolveOldLoadMore({
        state: "data", fleetId: FLEET,
        rows: [{
          moveId: "OLD-M-999", fromLocationId: "OLD-LOC", toLocationId: "ORD-AIRPORT",
          vins: [VIN], vehiclesRecommended: 1, vehiclesApproved: 1,
          effectiveDate: "2026-01-01", transferCostUsd: 100,
          predictedOnRentHoursGain: 5, predictedTurnawaysAvoided: 0,
          reviewAvailableOn: null, outcome: null, decidedByKind: null, createdAt: null,
        }],
        nextToken: "stale-token",
      });
    });

    // Old-vin row must not appear.
    expect(screen.queryByText(/OLD-LOC/)).toBeNull();
    // Stale token must not re-enable the Load-more button.
    expect(screen.queryByTestId("moves-load-more-btn")).toBeNull();
  });

  it("W4-error: a failed Load-more surfaces its reason", async () => {
    mockFetchMoves
      .mockResolvedValueOnce({ state: "data", fleetId: FLEET, rows: [], nextToken: "tok1" } as MovesRead)
      .mockResolvedValueOnce({ state: "unavailable", reason: "Upstream error." } as MovesRead);

    render(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locations={locData()} showMoveHistory={true} />);
    await screen.findByTestId("moves-load-more-btn");
    screen.getByTestId("moves-load-more-btn").click();

    await waitFor(() =>
      expect(screen.getByTestId("moves-load-more-error").textContent).toContain("Upstream error."),
    );
  });

  it("fe3-v-error-noreset: vin change resets loadMoreError; vin B does not show vin A's error", async () => {
    const VIN2 = "VIN-B-NORESET-99999";
    mockFetchMoves
      .mockResolvedValueOnce({ state: "data", fleetId: FLEET, rows: [], nextToken: "tok1" } as MovesRead)
      .mockResolvedValueOnce({ state: "unavailable", reason: "Vin A load-more failure." } as MovesRead)
      .mockResolvedValueOnce({ state: "data", fleetId: FLEET, rows: [], nextToken: null } as MovesRead);

    const { rerender } = render(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locations={locData()} showMoveHistory={true} />);
    await screen.findByTestId("moves-load-more-btn");
    screen.getByTestId("moves-load-more-btn").click();
    // Vin A: error appears — prevents vacuous pass
    await waitFor(() =>
      expect(screen.getByTestId("moves-load-more-error").textContent).toContain("Vin A load-more failure."),
    );

    rerender(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN2} locations={locData()} showMoveHistory={true} />);

    // Vin B: vin A's error must be absent
    await waitFor(() => expect(screen.queryByTestId("moves-load-more-error")).toBeNull());
  });
});

// ── The Details tab's Location section (issue 2026-10-21-vehicle-page-location-block) ──

const loc = (name: string, metro: string | null) => ({
  locationId: "L1", name, metro, district: null, locationType: "depot",
  latitude: null, longitude: null, parkingSpaces: null, assignedVehicles: null, createdAt: null,
});
const read = (...locations: ReturnType<typeof loc>[]): LocationsRead => ({
  state: "data", fleetId: FLEET, rebalancing: true, locations, cachedAt: null,
});

describe("assignedLocationLabel: name, plus the metro only when the name lacks it", () => {
  it("a name that already carries its metro is shown alone (staging: 'Atlanta Depot', metro 'Atlanta')", () => {
    expect(assignedLocationLabel(read(loc("Atlanta Depot", "Atlanta")), "L1")).toBe("Atlanta Depot");
  });
  it("the metro check ignores case", () => {
    expect(assignedLocationLabel(read(loc("atlanta car-share hub 1", "Atlanta")), "L1")).toBe("atlanta car-share hub 1");
  });
  it("a name without its metro gets ', <metro>'", () => {
    expect(assignedLocationLabel(read(loc("City Center", "Chicago")), "L1")).toBe("City Center, Chicago");
  });
  it("no metro: the name alone", () => {
    expect(assignedLocationLabel(read(loc("City Center", null)), "L1")).toBe("City Center");
  });
  it("nothing to name: no locationId, an unknown id, a nameless row, loading or unavailable", () => {
    expect(assignedLocationLabel(read(loc("Atlanta Depot", "Atlanta")), undefined)).toBeNull();
    expect(assignedLocationLabel(read(loc("Atlanta Depot", "Atlanta")), null)).toBeNull();
    expect(assignedLocationLabel(read(loc("Atlanta Depot", "Atlanta")), "L2")).toBeNull();
    expect(assignedLocationLabel(read(loc("", "Atlanta")), "L1")).toBeNull();
    expect(assignedLocationLabel(null, "L1")).toBeNull();
    expect(assignedLocationLabel({ state: "unavailable", reason: "x" }, "L1")).toBeNull();
  });
});

describe("VehicleLocationAndMoves as the Details tab's Location section", () => {
  beforeEach(() => vi.clearAllMocks());

  it("is one 'Location' container with 'Assigned location' and 'Move history' values", async () => {
    setup({ locationId: "ORD-AIRPORT" });
    const section = await screen.findByTestId("vehicle-location-section");
    expect(within(section).getByRole("heading", { name: "Location" })).toBeInTheDocument();
    expect(within(section).getByText("Assigned location")).toBeInTheDocument();
    expect(within(section).getByText("Move history")).toBeInTheDocument();
    expect(within(section).getByTestId("vehicle-location-value").textContent).toBe("Chicago O'Hare");
  });

  it("with no moves, the history is one short line", async () => {
    setup({ locationId: "ORD-AIRPORT" });
    const moves = await screen.findByTestId("vehicle-moves");
    expect(moves.textContent).toBe("No moves on record.");
    expect(screen.queryByText(/for this vehicle/)).toBeNull();
  });

  it("never fetches /locations itself: the page reads it once for the header and this section", async () => {
    setup({ locationId: "ORD-AIRPORT" });
    await screen.findByTestId("vehicle-location-section");
    expect(mockFetchLocations).not.toHaveBeenCalled();
  });

  it("renders nothing, and reads no moves, while the page's locations read is still loading", async () => {
    mockFetchMoves.mockResolvedValue(movesData());
    const { container } = render(
      <VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locationId="ORD-AIRPORT" locations={null} />,
    );
    await act(async () => {});
    expect(container.textContent).toBe("");
    expect(mockFetchMoves).not.toHaveBeenCalled();
  });
});

// User, 2026-10-21: move history only for cars in rental fleets; other fleets show just
// the assigned location. "Rental" is the /locations route's rebalancing flag.
describe("VehicleLocationAndMoves: move history only for a rental fleet", () => {
  beforeEach(() => vi.clearAllMocks());

  const depot = (): LocationsRead => ({ ...locData(), rebalancing: false } as LocationsRead);

  it("a non-rental fleet shows the assigned location only, and reads no moves", async () => {
    mockFetchMoves.mockResolvedValue(movesData());
    render(<VehicleLocationAndMoves fleetId="demo-field-service" vin={VIN} locationId="ORD-AIRPORT" locations={depot()} showMoveHistory={true} />);
    const section = await screen.findByTestId("vehicle-location-section");
    expect(within(section).getByTestId("vehicle-location-value").textContent).toBe("Chicago O'Hare");
    expect(within(section).queryByText("Move history")).toBeNull();
    expect(within(section).queryByTestId("vehicle-moves")).toBeNull();
    expect(within(section).queryByText(/No moves on record/)).toBeNull();
    await act(async () => {});
    expect(mockFetchMoves).not.toHaveBeenCalled();
  });

  it("an unavailable locations read shows its reason and no move history (fail closed)", async () => {
    mockFetchMoves.mockResolvedValue(movesData());
    render(
      <VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locationId="ORD-AIRPORT"
        locations={{ state: "unavailable", reason: "Rebalancing data couldn't be read." }} />,
    );
    const section = await screen.findByTestId("vehicle-location-section");
    expect(within(section).getByText("Rebalancing data couldn't be read.")).toBeInTheDocument();
    expect(within(section).queryByText("Move history")).toBeNull();
    await act(async () => {});
    expect(mockFetchMoves).not.toHaveBeenCalled();
  });

  it("a rental fleet shows the move history and reads it once, for this VIN", async () => {
    mockFetchMoves.mockResolvedValue(movesData());
    render(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locationId="ORD-AIRPORT" locations={locData()} showMoveHistory={true} />);
    const section = await screen.findByTestId("vehicle-location-section");
    expect(within(section).getByText("Move history")).toBeInTheDocument();
    expect(within(section).getByTestId("vehicle-moves").textContent).toBe("No moves on record.");
    expect(mockFetchMoves).toHaveBeenCalledTimes(1);
    expect(mockFetchMoves.mock.calls[0][0]).toEqual({ fleetId: FLEET, vin: VIN });
  });

  it("a fleet change between two rental fleets never shows the old fleet's moves", async () => {
    const FLEET_B = "rental-fleet-b";
    mockFetchMoves
      .mockResolvedValueOnce(movesData([{
        moveId: "A-1", fromLocationId: "FLEET-A-FROM", toLocationId: "ORD-AIRPORT", vins: [VIN],
        vehiclesRecommended: 1, vehiclesApproved: 1, effectiveDate: "2026-10-01", transferCostUsd: 100,
        predictedOnRentHoursGain: 1, predictedTurnawaysAvoided: 0, reviewAvailableOn: null,
        outcome: null, decidedByKind: null, createdAt: null,
      }]))
      .mockImplementationOnce(() => new Promise<MovesRead>(() => {}));
    const { rerender } = render(
      <VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locationId="ORD-AIRPORT" locations={locData()} showMoveHistory={true} />,
    );
    await screen.findByText(/FLEET-A-FROM/);
    rerender(
      <VehicleLocationAndMoves fleetId={FLEET_B} vin={VIN} locationId="ORD-AIRPORT"
        locations={{ ...locData(), fleetId: FLEET_B } as LocationsRead} showMoveHistory={true} />,
    );
    await waitFor(() => expect(mockFetchMoves).toHaveBeenCalledTimes(2));
    expect(screen.queryByText(/FLEET-A-FROM/)).toBeNull();
  });

  it("the flag turning on later (a re-read) starts the history read", async () => {
    mockFetchMoves.mockResolvedValue(movesData());
    const { rerender } = render(
      <VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locationId="ORD-AIRPORT" locations={depot()} showMoveHistory={true} />,
    );
    await screen.findByTestId("vehicle-location-section");
    expect(mockFetchMoves).not.toHaveBeenCalled();
    rerender(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locationId="ORD-AIRPORT" locations={locData()} showMoveHistory={true} />);
    await screen.findByTestId("vehicle-moves");
    expect(mockFetchMoves).toHaveBeenCalledTimes(1);
  });
});

// ── showMoveHistory prop: capabilities gate (issue 2026-10-21-vehicle-page-no-tire-pressure) ──
// The Details tab passes capabilities.showMoveHistory. Only an explicit true shows move history;
// absent fails closed, even when the /locations read says rebalancing applies.
// Delivery and unknown fleet types set capabilities.showMoveHistory = false.

describe("VehicleLocationAndMoves: showMoveHistory prop — capabilities gate", () => {
  beforeEach(() => vi.clearAllMocks());

  it("rental fleet (showMoveHistory=true): move history shown and /moves fetched once", async () => {
    mockFetchMoves.mockResolvedValue(movesData());
    render(
      <VehicleLocationAndMoves
        fleetId={FLEET}
        vin={VIN}
        locationId="ORD-AIRPORT"
        locations={locData()}
        showMoveHistory={true}
      />,
    );
    const section = await screen.findByTestId("vehicle-location-section");
    expect(within(section).getByText("Move history")).toBeInTheDocument();
    expect(mockFetchMoves).toHaveBeenCalledTimes(1);
  });

  it("delivery fleet (showMoveHistory=false): move history NOT shown, /moves never fetched", async () => {
    mockFetchMoves.mockResolvedValue(movesData());
    render(
      <VehicleLocationAndMoves
        fleetId="demo-delivery-fleet"
        vin={VIN}
        locationId="ORD-AIRPORT"
        locations={locData()}
        showMoveHistory={false}
      />,
    );
    const section = await screen.findByTestId("vehicle-location-section");
    expect(within(section).queryByText("Move history")).toBeNull();
    expect(within(section).queryByTestId("vehicle-moves")).toBeNull();
    await act(async () => {});
    expect(mockFetchMoves).not.toHaveBeenCalled();
  });

  it("prop absent with rebalancing: true locations: fails closed, no move history, /moves never fetched", async () => {
    mockFetchMoves.mockResolvedValue(movesData());
    render(<VehicleLocationAndMoves fleetId={FLEET} vin={VIN} locationId="ORD-AIRPORT" locations={locData()} />);
    const section = await screen.findByTestId("vehicle-location-section");
    expect(within(section).queryByText("Move history")).toBeNull();
    expect(within(section).queryByTestId("vehicle-moves")).toBeNull();
    await act(async () => {});
    expect(mockFetchMoves).not.toHaveBeenCalled();
  });

  it("unknown fleet type (showMoveHistory=false): move history NOT shown, /moves never fetched", async () => {
    mockFetchMoves.mockResolvedValue(movesData());
    render(
      <VehicleLocationAndMoves
        fleetId="demo-unknown-fleet"
        vin={VIN}
        locationId="ORD-AIRPORT"
        locations={locData()}
        showMoveHistory={false}
      />,
    );
    const section = await screen.findByTestId("vehicle-location-section");
    expect(within(section).queryByText("Move history")).toBeNull();
    await act(async () => {});
    expect(mockFetchMoves).not.toHaveBeenCalled();
  });
});
