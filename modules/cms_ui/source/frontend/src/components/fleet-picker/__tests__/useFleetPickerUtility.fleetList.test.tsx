// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The top-nav fleet picker publishes the fleet list it loaded (with each fleet's type) into
 * the fleet filter context, so a page reads it without loading it again. The FI overview's
 * Utilization tile uses the types (issues/2026-10-21-fi-util-tile-all-fleets/).
 */

import React from "react";
import { render, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const selection = vi.hoisted(() => ({
  value: {} as {
    options: { id: string; name: string }[];
    rawFleets: Record<string, unknown>[];
    loading: boolean;
    error: string | null;
  },
}));

vi.mock("../useFleetSelection", async () => {
  const actual = await vi.importActual<typeof import("../useFleetSelection")>("../useFleetSelection");
  return {
    ...actual,
    useFleetSelection: () => ({ ...selection.value, selectedId: actual.ALL_FLEETS_ID, setSelectedId: () => {} }),
  };
});

vi.mock("@/auth/useUserRole", () => ({
  useUserRole: () => ({
    isAdmin: true,
    isOperator: false,
    isViewer: false,
    isGuest: false,
    isConnectAgent: false,
    isEngineer: false,
    isDispatcher: false,
    canWrite: true,
    fleetIds: [],
  }),
}));

import { FleetFilterProvider, useFleetFilter, type FleetListState } from "../../fleet-filter/FleetFilter";
import { ALL_FLEETS_ID } from "../useFleetSelection";
import { useFleetPickerUtility } from "../useFleetPickerUtility";

let seen: FleetListState[] = [];

const Picker: React.FC = () => {
  useFleetPickerUtility();
  return null;
};
const Page: React.FC = () => {
  seen.push(useFleetFilter().fleetList);
  return null;
};

const tree = () => (
  <FleetFilterProvider>
    <Picker />
    <Page />
  </FleetFilterProvider>
);

beforeEach(() => {
  sessionStorage.clear();
  seen = [];
});

describe("the fleet picker publishes its fleet list", () => {
  it("loaded: the menu's fleets, without the 'All my fleets' entry, each with its type", async () => {
    selection.value = {
      options: [
        { id: ALL_FLEETS_ID, name: "All my fleets" },
        { id: "demo-rental-carshare", name: "Rental / car share" },
        { id: "demo-lastmile-delivery", name: "Last-mile delivery" },
        { id: "FLEET-1780002982", name: "Test Fleet" },
      ],
      rawFleets: [
        { fleetId: "demo-rental-carshare", id: "demo-rental-carshare", name: "Rental / car share", fleetType: "rental" },
        { fleetId: "demo-lastmile-delivery", id: "demo-lastmile-delivery", name: "Last-mile delivery", fleetType: "delivery" },
        { fleetId: "FLEET-1780002982", id: "FLEET-1780002982", name: "Test Fleet" },
        // A fleet the menu doesn't offer is not published.
        { fleetId: "someone-else", id: "someone-else", name: "Not mine", fleetType: "rental" },
      ],
      loading: false,
      error: null,
    };
    render(tree());
    await waitFor(() => expect(seen[seen.length - 1].status).toBe("loaded"));
    expect(seen[seen.length - 1]).toEqual({
      status: "loaded",
      fleets: [
        { id: "demo-rental-carshare", name: "Rental / car share", fleetType: "rental" },
        { id: "demo-lastmile-delivery", name: "Last-mile delivery", fleetType: "delivery" },
        { id: "FLEET-1780002982", name: "Test Fleet" },
      ],
    });
  });

  it("loading: the page sees loading, not an empty list", () => {
    selection.value = { options: [{ id: ALL_FLEETS_ID, name: "All my fleets" }], rawFleets: [], loading: true, error: null };
    render(tree());
    expect(seen.length).toBeGreaterThan(0);
    for (const s of seen) expect(s).toEqual({ status: "loading" });
  });

  it("failed: the page sees failed, not an empty list", async () => {
    selection.value = { options: [{ id: ALL_FLEETS_ID, name: "All my fleets" }], rawFleets: [], loading: false, error: "Failed to load fleets (500): " };
    render(tree());
    await waitFor(() => expect(seen[seen.length - 1]).toEqual({ status: "failed" }));
  });

  it("follows the picker: loading, then loaded, then a changed list; an unchanged list isn't published again", async () => {
    const all = { id: ALL_FLEETS_ID, name: "All my fleets" };
    const rental = { fleetId: "demo-rental-carshare", id: "demo-rental-carshare", name: "Rental / car share", fleetType: "rental" };
    const delivery = { fleetId: "demo-lastmile-delivery", id: "demo-lastmile-delivery", name: "Last-mile delivery", fleetType: "delivery" };
    const opt = (f: { id: string; name: string }) => ({ id: f.id, name: f.name });

    selection.value = { options: [all], rawFleets: [], loading: true, error: null };
    const view = render(tree());
    expect(seen[seen.length - 1]).toEqual({ status: "loading" });

    selection.value = { options: [all, opt(rental)], rawFleets: [rental], loading: false, error: null };
    view.rerender(tree());
    await waitFor(() =>
      expect(seen[seen.length - 1]).toEqual({ status: "loaded", fleets: [{ id: rental.id, name: rental.name, fleetType: "rental" }] }),
    );

    selection.value = { options: [all, opt(rental), opt(delivery)], rawFleets: [rental, delivery], loading: false, error: null };
    view.rerender(tree());
    await waitFor(() =>
      expect(seen[seen.length - 1]).toEqual({
        status: "loaded",
        fleets: [
          { id: rental.id, name: rental.name, fleetType: "rental" },
          { id: delivery.id, name: delivery.name, fleetType: "delivery" },
        ],
      }),
    );

    // The same list again, as fresh arrays (as a role resolving late would give): no new publish,
    // so the page doesn't re-run its Utilization tile.
    const before = seen[seen.length - 1];
    const rendersBefore = seen.length;
    selection.value = { options: [all, opt(rental), opt(delivery)], rawFleets: [{ ...rental }, { ...delivery }], loading: false, error: null };
    view.rerender(tree());
    expect(seen[seen.length - 1]).toBe(before);
    // One render for the rerender itself; a re-publish would add another.
    expect(seen.length - rendersBefore).toBe(1);
  });
});
