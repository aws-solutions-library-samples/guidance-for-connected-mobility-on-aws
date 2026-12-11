// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// fetchVehiclePage must THROW on a failed request so the Vehicles table can show its error
// state; it used to return an empty page, which read "No vehicles".
// issues/2026-10-28-vehicle-tables-match-across-portals/ (review cycle 1, W1).

import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../config/api", () => ({
  getRuntimeConfig: () => ({ apiEndpoint: "https://api.example.invalid/" }),
}));
vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));

import { authFetch } from "../../../../utils/authFetch";
import { fetchVehiclePage } from "../fetchVehiclePage";

const mockFetch = vi.mocked(authFetch);
const resp = (status: number, body: unknown) =>
  ({ ok: status >= 200 && status < 300, status, json: async () => body }) as unknown as Response;

afterEach(() => vi.resetAllMocks());

describe("fetchVehiclePage", () => {
  it("returns the page, total and the fallback pagination on 200", async () => {
    mockFetch.mockResolvedValue(resp(200, { vehicles: [{ vehicleId: "V1" }], total: 60, totalPages: 3 }));
    const page = await fetchVehiclePage(2, 25, undefined, " Azi ", "vin", "asc");
    expect(mockFetch).toHaveBeenCalledWith(
      "https://api.example.invalid/api/v1/vehicles?limit=25&page=2&sortBy=vin&sortOrder=asc&search=Azi",
    );
    expect(page.total).toBe(60);
    expect(page.vehicles).toHaveLength(1);
    expect(page.pagination).toMatchObject({ currentPage: 2, totalPages: 3, pageSize: 25, totalItems: 60 });
  });

  it("throws with the status as name on a non-2xx response", async () => {
    mockFetch.mockResolvedValue(resp(500, { error: "boom" }));
    await expect(fetchVehiclePage()).rejects.toMatchObject({ name: "500" });
  });

  it("throws '403' on a forbidden response", async () => {
    mockFetch.mockResolvedValue(resp(403, { error: "forbidden" }));
    await expect(fetchVehiclePage()).rejects.toMatchObject({ name: "403" });
  });

  it("throws 'network' when the request fails", async () => {
    mockFetch.mockRejectedValue(new TypeError("Failed to fetch"));
    await expect(fetchVehiclePage()).rejects.toMatchObject({ name: "network" });
  });

  it("throws when a 200 body is unreadable", async () => {
    mockFetch.mockResolvedValue({ ok: true, status: 200, json: async () => { throw new SyntaxError("x"); } } as unknown as Response);
    await expect(fetchVehiclePage()).rejects.toBeInstanceOf(Error);
  });
});
