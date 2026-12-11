// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED tests for spec 2026-10-29-fi-agent-activity-paging D1-D2 frontend side:
//   readActivity sends view=activity&limit=10 and maps activityTotal → data.total.
//
// Failure reasons (not import errors, not syntax errors):
//   P1: readActivity does not send limit=10 → URL searchParam "limit" is absent/wrong
//   P2: readActivity does not map activityTotal to data.total → data.total is undefined

import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.com/" }));

import { authFetch } from "../../../../utils/authFetch";
import { readActivity } from "../fiApiSources";
import { json, queueBody, serveFi, QUEUE_AT } from "./fiApiFixtures";

const mockFetch = vi.mocked(authFetch);
const serve = (handlers: Parameters<typeof serveFi>[1]) => serveFi(mockFetch as never, handlers);
const ctx = (fleetId?: string) => ({ fleetId, signal: new AbortController().signal });

beforeEach(() => {
  mockFetch.mockReset();
});

// ─── P1: readActivity sends limit=10 ─────────────────────────────────────────

describe("readActivity — P1: sends view=activity&limit=10 (D3 preview tile)", () => {
  it("includes limit=10 in the /actions request URL", async () => {
    const body = queueBody();
    serve({ "/actions": () => json(body) });
    await readActivity(ctx());
    expect(mockFetch).toHaveBeenCalledTimes(1);
    const url = new URL(String(mockFetch.mock.calls[0][0]));
    expect(url.searchParams.get("view")).toBe("activity");
    // P1 (red): readActivity currently sends no limit param → fails here.
    expect(url.searchParams.get("limit")).toBe("10");
  });

  it("sends limit=10 even when activityTotal is 0 (no events)", async () => {
    // The limit should still be 10 even for an empty feed: it is always the tile default.
    const body = { ...queueBody(), activity: [], activityTotal: 0 };
    serve({ "/actions": () => json(body) });
    await readActivity(ctx());
    const url = new URL(String(mockFetch.mock.calls[0][0]));
    // P1 (red): same failure — limit is missing.
    expect(url.searchParams.get("limit")).toBe("10");
  });

  it("passes fleetId when the context has one", async () => {
    serve({ "/actions": () => json(queueBody()) });
    await readActivity(ctx("demo-rental-carshare"));
    const url = new URL(String(mockFetch.mock.calls[0][0]));
    expect(url.searchParams.get("fleetId")).toBe("demo-rental-carshare");
    // Also confirm limit is present (combined check; will fail on limit before fleetId).
    expect(url.searchParams.get("limit")).toBe("10");
  });
});

// ─── P2: readActivity maps activityTotal → data.total ────────────────────────

describe("readActivity — P2: maps activityTotal to data.total (D3 tile total count)", () => {
  it("returns data.total equal to response activityTotal", async () => {
    // queueBody() has activityTotal: 1
    const body = queueBody();
    serve({ "/actions": () => json(body) });
    const result = await readActivity(ctx());
    expect(result.state).toBe("data");
    if (result.state !== "data") return;
    // P2 (red): data.total is not set → undefined !== 1.
    expect(result.data.total).toBe(body.activityTotal);
  });

  it("returns data.total = 8476 for a large feed", async () => {
    const body = { ...queueBody(), activityTotal: 8476 };
    serve({ "/actions": () => json(body) });
    const result = await readActivity(ctx());
    expect(result.state).toBe("data");
    if (result.state !== "data") return;
    // P2 (red): data.total is undefined → fails here.
    expect(result.data.total).toBe(8476);
  });

  it("returns data.total = 0 for an empty feed", async () => {
    const body = { ...queueBody(), activity: [], activityTotal: 0 };
    serve({ "/actions": () => json(body) });
    const result = await readActivity(ctx());
    expect(result.state).toBe("data");
    if (result.state !== "data") return;
    // P2 (red): data.total is undefined → undefined !== 0.
    expect(result.data.total).toBe(0);
  });

  it("data.total is consistent with activityTotal even when entries are filtered", async () => {
    // The overview filters entries to known features; total must come from activityTotal
    // (the server's full count), not from entries.length after client filtering.
    const body = {
      ...queueBody(QUEUE_AT),
      activityTotal: 42,
      activity: [
        // one valid entry + one unknown-feature entry (filtered out by readActivity)
        queueBody().activity[0],
        { ...queueBody().activity[0], findingId: "X", feature: "other" },
      ],
    };
    serve({ "/actions": () => json(body) });
    const result = await readActivity(ctx());
    expect(result.state).toBe("data");
    if (result.state !== "data") return;
    // P2 (red): data.total is undefined; also data.entries.length would be 1 (not 42).
    expect(result.data.total).toBe(42);
  });
});

// ─── S5: fetchQueue sends eventType as a URL param ───────────────────────────
// S5: The `eventType` pass-through in `fetchQueue` has no URL-level test. The
// AgentActivityPage tests mock `fetchQueue`, so a renamed param would pass every
// UI test. This describe calls `fetchQueue` directly to check the URL.

import { fetchQueue } from "../../action-queue/actionQueueApi";

describe("S5: fetchQueue sends eventType as a URL query parameter", () => {
  beforeEach(() => {
    mockFetch.mockReset();
  });

  it("fetchQueue with eventType='decided' sends eventType=decided in the URL", async () => {
    serve({ "/actions": () => json(queueBody()) });
    await fetchQueue({ view: "activity", limit: 50, eventType: "decided" });
    expect(mockFetch).toHaveBeenCalledTimes(1);
    const url = new URL(String(mockFetch.mock.calls[0][0]));
    // S5: if actionQueueApi renames the param, this check catches it.
    expect(url.searchParams.get("eventType")).toBe("decided");
  });

  it("fetchQueue without eventType sends no eventType param", async () => {
    serve({ "/actions": () => json(queueBody()) });
    await fetchQueue({ view: "activity", limit: 50 });
    const url = new URL(String(mockFetch.mock.calls[0][0]));
    expect(url.searchParams.has("eventType")).toBe(false);
  });
});
