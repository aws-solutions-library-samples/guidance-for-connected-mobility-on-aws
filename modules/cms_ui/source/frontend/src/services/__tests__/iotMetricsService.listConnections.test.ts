// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// issues/2026-10-09-system-monitoring-zero-connections/
//
// `listConnections` used to strip rows whose client_id contained the substring
// 'vehicle-001'/'vehicle-002' or whose ip_address started with '192.168.1.'.
// That dropped the 3-vehicle simulator connections during pass 1, which left
// /system-monitoring reading 0 connections while 3 were visibly connected.
// This test pins the pass-through behavior and would catch the regression if
// anyone restored the old substring filter.

import { describe, expect, it, vi, beforeEach } from "vitest";

vi.mock("../../utils/simulation-config", () => ({
  getSimulationApiBase: () => "https://sim.example.com",
}));

import iotMetricsService from "../iotMetricsService";

const g = globalThis as unknown as { fetch: ReturnType<typeof vi.fn> };

beforeEach(() => {
  g.fetch = vi.fn();
});

const okJson = (body: unknown) =>
  Promise.resolve({ ok: true, status: 200, json: async () => body } as Response);

describe("iotMetricsService.listConnections — pass-through, no client-side filter", () => {
  it("returns every item the API returned, unchanged", async () => {
    const items = [
      { client_id: "veh-mrdn-0009", ip_address: "10.0.0.1", status: "CONNECTED" },
      { client_id: "veh-mrdn-0004", ip_address: "10.0.0.2", status: "CONNECTED" },
      { client_id: "veh-mrdn-0008", ip_address: "10.0.0.3", status: "CONNECTED" },
    ];
    g.fetch.mockReturnValue(okJson({ items, totalCount: 3 }));

    const result = await iotMetricsService.listConnections();
    expect(result.items).toEqual(items);
    expect(result.totalCount).toBe(3);
  });

  it("does NOT drop rows whose client_id contains 'vehicle-001' or ip starts with 192.168.1.", async () => {
    // These three rows exactly match the OLD filter's conditions — a regression
    // of the filter would make this test fail.
    const items = [
      { client_id: "veh-vehicle-001-prefix", ip_address: "10.0.0.1", status: "CONNECTED" },
      { client_id: "demo-vehicle-002", ip_address: "10.0.0.2", status: "CONNECTED" },
      { client_id: "lab-rig", ip_address: "192.168.1.42", status: "CONNECTED" },
    ];
    g.fetch.mockReturnValue(okJson({ items, totalCount: items.length }));

    const result = await iotMetricsService.listConnections();
    expect(result.items.length).toBe(items.length);
    const ids = result.items.map((i: any) => i.client_id);
    expect(ids).toContain("veh-vehicle-001-prefix");
    expect(ids).toContain("demo-vehicle-002");
    expect(ids).toContain("lab-rig");
  });

  it("returns empty + totalCount 0 when the API is unavailable (not a fabricated set)", async () => {
    g.fetch.mockReturnValue(Promise.resolve({ ok: false, status: 500 } as Response));
    const result = await iotMetricsService.listConnections();
    expect(result).toEqual({ items: [], totalCount: 0 });
  });
});
