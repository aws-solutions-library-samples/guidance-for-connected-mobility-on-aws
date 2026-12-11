// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// useFleetLocations: the vehicle page's one /locations read (issue
// 2026-10-21-vehicle-page-location-block). A read kept for one fleet must never be
// handed out for another, e.g. after navigating to a vehicle in a different fleet.

import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { LocationsRead } from "../rebalanceSource";

vi.mock("../rebalanceSource", () => ({ fetchLocations: vi.fn() }));

import { fetchLocations } from "../rebalanceSource";
import { useFleetLocations } from "../useFleetLocations";

const mockFetch = vi.mocked(fetchLocations);
const readFor = (fleetId: string): LocationsRead => ({ state: "data", fleetId, rebalancing: false, locations: [], cachedAt: null });

describe("useFleetLocations", () => {
  beforeEach(() => vi.clearAllMocks());

  it("asks once for the fleet and returns that fleet's read", async () => {
    mockFetch.mockResolvedValue(readFor("fleet-a"));
    const { result } = renderHook(() => useFleetLocations("fleet-a"));
    expect(result.current).toBeNull();
    await waitFor(() => expect(result.current).toEqual(readFor("fleet-a")));
    expect(mockFetch).toHaveBeenCalledTimes(1);
    expect(mockFetch).toHaveBeenCalledWith("fleet-a");
  });

  it("no fleet: no request and nothing to show", async () => {
    const { result } = renderHook(() => useFleetLocations(undefined));
    await act(async () => {});
    expect(result.current).toBeNull();
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("after a fleet change, fleet A's read is not returned while fleet B's is pending", async () => {
    let resolveB!: (r: LocationsRead) => void;
    mockFetch
      .mockResolvedValueOnce(readFor("fleet-a"))
      .mockImplementationOnce(() => new Promise<LocationsRead>((res) => { resolveB = res; }));
    const { result, rerender } = renderHook(({ id }) => useFleetLocations(id), { initialProps: { id: "fleet-a" } });
    await waitFor(() => expect(result.current).toEqual(readFor("fleet-a")));

    rerender({ id: "fleet-b" });
    expect(result.current).toBeNull();

    await act(async () => resolveB(readFor("fleet-b")));
    expect(result.current).toEqual(readFor("fleet-b"));
  });

  it("fleet A answering after fleet B does not replace B's read", async () => {
    let resolveA!: (r: LocationsRead) => void;
    mockFetch
      .mockImplementationOnce(() => new Promise<LocationsRead>((res) => { resolveA = res; }))
      .mockResolvedValueOnce(readFor("fleet-b"));
    const { result, rerender } = renderHook(({ id }) => useFleetLocations(id), { initialProps: { id: "fleet-a" } });
    rerender({ id: "fleet-b" });
    await waitFor(() => expect(result.current).toEqual(readFor("fleet-b")));
    await act(async () => resolveA(readFor("fleet-a")));
    expect(result.current).toEqual(readFor("fleet-b"));
  });

  it("a late answer for the previous fleet is not shown for the new one", async () => {
    let resolveA!: (r: LocationsRead) => void;
    mockFetch
      .mockImplementationOnce(() => new Promise<LocationsRead>((res) => { resolveA = res; }))
      .mockImplementationOnce(() => new Promise<LocationsRead>(() => {}));
    const { result, rerender } = renderHook(({ id }) => useFleetLocations(id), { initialProps: { id: "fleet-a" } });
    rerender({ id: "fleet-b" });
    await act(async () => resolveA(readFor("fleet-a")));
    expect(result.current).toBeNull();
  });
});
