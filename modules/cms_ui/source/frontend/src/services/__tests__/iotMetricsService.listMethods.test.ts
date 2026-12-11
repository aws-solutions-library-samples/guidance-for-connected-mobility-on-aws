// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// spec 2026-10-27-fi-sweep-sm T2.3 / F1.4
//
// listPolicies / listUsers / listAlarms / listSubscriptions / listTopics must
// throw on !response.ok and on network errors (F1.4 fix: no swallow).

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

const notOk = () =>
  Promise.resolve({ ok: false, status: 503 } as Response);

// ─── listPolicies ─────────────────────────────────────────────────────────────

describe("iotMetricsService.listPolicies", () => {
  it("returns items from the API unchanged", async () => {
    const items = [
      { uid: "pol-001", name: "FleetReadOnly", description: "Read-only access", related_user_count: 2 },
    ];
    g.fetch.mockReturnValue(okJson({ items, total: 1 }));
    const result = await iotMetricsService.listPolicies();
    expect(result.items).toEqual(items);
  });

  it("throws when the API returns 503", async () => {
    g.fetch.mockReturnValue(notOk());
    await expect(iotMetricsService.listPolicies()).rejects.toThrow();
  });

  it("throws on network error", async () => {
    g.fetch.mockRejectedValue(new Error("Network failure"));
    await expect(iotMetricsService.listPolicies()).rejects.toThrow("Network failure");
  });
});

// ─── listUsers ────────────────────────────────────────────────────────────────

describe("iotMetricsService.listUsers", () => {
  it("returns items from the API unchanged", async () => {
    const items = [
      { uid: "usr-001", name: "fleet_agent", status: "ENABLED" },
    ];
    g.fetch.mockReturnValue(okJson({ items, total: 1 }));
    const result = await iotMetricsService.listUsers();
    expect(result.items).toEqual(items);
  });

  it("throws when the API returns 503", async () => {
    g.fetch.mockReturnValue(notOk());
    await expect(iotMetricsService.listUsers()).rejects.toThrow();
  });

  it("throws on network error", async () => {
    g.fetch.mockRejectedValue(new Error("Network failure"));
    await expect(iotMetricsService.listUsers()).rejects.toThrow("Network failure");
  });
});

// ─── listAlarms ───────────────────────────────────────────────────────────────

describe("iotMetricsService.listAlarms", () => {
  it("returns items from the API unchanged", async () => {
    const items = [
      { alarm_name: "RealAlarm", alarm_description: "Real", new_state_value: "OK", old_state_value: "OK" },
    ];
    g.fetch.mockReturnValue(okJson({ items, total: 1 }));
    const result = await iotMetricsService.listAlarms();
    expect(result.items).toEqual(items);
  });

  it("throws when the API returns 503", async () => {
    g.fetch.mockReturnValue(notOk());
    await expect(iotMetricsService.listAlarms()).rejects.toThrow();
  });

  it("throws on network error", async () => {
    g.fetch.mockRejectedValue(new Error("Network failure"));
    await expect(iotMetricsService.listAlarms()).rejects.toThrow("Network failure");
  });
});

// ─── listSubscriptions ────────────────────────────────────────────────────────

describe("iotMetricsService.listSubscriptions", () => {
  it("returns items from the API unchanged", async () => {
    const items = [
      { client_id: "veh-real-001", topic_name: "fleet/data", status: "SUBSCRIBED" },
    ];
    g.fetch.mockReturnValue(okJson({ items, total: 1 }));
    const result = await iotMetricsService.listSubscriptions();
    expect(result.items).toEqual(items);
  });

  it("throws when the API returns 503", async () => {
    g.fetch.mockReturnValue(notOk());
    await expect(iotMetricsService.listSubscriptions()).rejects.toThrow();
  });

  it("throws on network error", async () => {
    g.fetch.mockRejectedValue(new Error("Network failure"));
    await expect(iotMetricsService.listSubscriptions()).rejects.toThrow("Network failure");
  });
});

// ─── listTopics ───────────────────────────────────────────────────────────────

describe("iotMetricsService.listTopics", () => {
  it("returns items from the API unchanged", async () => {
    const items = [
      { name: "fleet/real/topic", created_at: "2026-01-01T00:00:00Z" },
    ];
    g.fetch.mockReturnValue(okJson({ items, total: 1 }));
    const result = await iotMetricsService.listTopics();
    expect(result.items).toEqual(items);
  });

  it("throws when the API returns 503", async () => {
    g.fetch.mockReturnValue(notOk());
    await expect(iotMetricsService.listTopics()).rejects.toThrow();
  });

  it("throws on network error", async () => {
    g.fetch.mockRejectedValue(new Error("Network failure"));
    await expect(iotMetricsService.listTopics()).rejects.toThrow("Network failure");
  });
});
