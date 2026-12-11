// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * populationClient — contract-driven tests.
 *
 * Every function is tested against the bodies in population-contract.json so
 * the assertions verify the real backend shapes, not hand-copied values.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { STORAGE_KEY_ID_TOKEN } from "../../auth";
import CONTRACT from "../__fixtures__/population-contract.json";
import {
  getCampaigns,
  getHealthRollup,
  getInvestigation,
  getPatternDetail,
  getPatterns,
  getSignals,
  getThreadDetail,
  getThreads,
  startInvestigation,
  decideInvestigation,
  declineInvestigation,
  issueDraft,
  type SoftwareCampaignItem,    // named export; rename keeps Campaign* naming rule
} from "../populationClient";

// ── Helpers ───────────────────────────────────────────────────────────────────

const API_BASE = "https://api.example.invalid";
const ID_TOKEN = "id-token-xyz";

function mockFetch(body: unknown, status = 200, ok = status < 400) {
  const text = JSON.stringify(body);
  return vi.fn(async (): Promise<Response> => ({
    ok, status,
    text: async () => text,
  }) as unknown as Response);
}

function urlOf(fn: ReturnType<typeof mockFetch>): string {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  return (fn.mock.calls[0] as any)[0] as string;
}

function authHeader(fn: ReturnType<typeof mockFetch>): string | undefined {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const init = (fn.mock.calls[0] as any)[1] as RequestInit | undefined;
  return (init?.headers as Record<string, string> | undefined)?.Authorization;
}

// ── Setup ─────────────────────────────────────────────────────────────────────

beforeEach(() => {
  window.runtimeConfig = {
    cognitoUserPoolId: "<pool>",
    cognitoClientId: "<client>",
    cognitoDomain: "auth.example.invalid",
    connectedServicesApiEndpoint: API_BASE,
    subscriptionsApiEndpoint: "",
    simulationApiEndpoint: "",
    simulationProductRuleName: "",
    dataProcessingApiEndpoint: "",
    callbackOrigin: "",
  };
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, ID_TOKEN);
});

afterEach(() => {
  delete window.runtimeConfig;
  sessionStorage.clear();
  vi.restoreAllMocks();
});

// ── not_configured ────────────────────────────────────────────────────────────

it("returns not_configured when endpoint is empty; makes no fetch", async () => {
  window.runtimeConfig = { ...window.runtimeConfig!, connectedServicesApiEndpoint: "" };
  const fn = vi.fn();
  expect(await getPatterns({}, fn)).toEqual({ kind: "not_configured" });
  expect(fn).not.toHaveBeenCalled();
});

// ── Auth header ───────────────────────────────────────────────────────────────

it("sends the ID token as Bearer in Authorization", async () => {
  const fn = mockFetch(CONTRACT.patterns_ok.body);
  await getPatterns({}, fn);
  expect(authHeader(fn)).toBe(`Bearer ${ID_TOKEN}`);
});

it("omits Authorization when no token in sessionStorage", async () => {
  sessionStorage.clear();
  const fn = mockFetch(CONTRACT.patterns_ok.body);
  await getPatterns({}, fn);
  expect(authHeader(fn)).toBeUndefined();
});

// ── getPatterns ───────────────────────────────────────────────────────────────

describe("getPatterns", () => {
  it("ok: body equals contract patterns_ok.body", async () => {
    const entry = CONTRACT.patterns_ok;
    const result = await getPatterns({}, mockFetch(entry.body));
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("unavailable: returns unavailable result from contract body", async () => {
    const entry = CONTRACT.patterns_unavailable;
    const result = await getPatterns({}, mockFetch(entry.body));
    expect(result).toEqual({
      kind: "unavailable",
      reason: entry.body.unavailableReason,
      lastComputedAt: entry.body.lastComputedAt,
    });
  });

  it("encodes query params in the URL", async () => {
    const fn = mockFetch(CONTRACT.patterns_ok.body);
    await getPatterns({ codeFamily: "P0AA", model: "Azimuth" }, fn);
    const url = urlOf(fn);
    expect(url).toContain("codeFamily=P0AA");
    expect(url).toContain("model=Azimuth");
  });

  it("403 maps to error with the server's message", async () => {
    const entry = CONTRACT.post_403_start_investigation;
    const result = await getPatterns({}, mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "error", status: 403, message: entry.body.error });
  });
});

// ── getPatternDetail ──────────────────────────────────────────────────────────

describe("getPatternDetail", () => {
  it("ok: body equals contract pattern_detail_ok.body", async () => {
    const entry = CONTRACT.pattern_detail_ok;
    const result = await getPatternDetail("pat-test-001", mockFetch(entry.body));
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("encodes patternId with special characters", async () => {
    const fn = mockFetch(CONTRACT.pattern_detail_ok.body);
    await getPatternDetail("pat/with?special&chars", fn);
    expect(urlOf(fn)).toContain("pat%2Fwith%3Fspecial%26chars");
  });

  it("with_investigation body matches contract", async () => {
    const entry = CONTRACT.pattern_detail_with_investigation;
    const result = await getPatternDetail("pat-test-001", mockFetch(entry.body));
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("unavailable: returns unavailable from pattern_detail_unavailable contract body", async () => {
    const entry = CONTRACT.pattern_detail_unavailable;
    const result = await getPatternDetail("pat-test-001", mockFetch(entry.body));
    expect(result).toEqual({
      kind: "unavailable",
      reason: entry.body.unavailableReason,
      lastComputedAt: entry.body.lastComputedAt,
    });
  });
});

// ── getSignals ────────────────────────────────────────────────────────────────

describe("getSignals", () => {
  it("ok: body equals contract signals_ok.body", async () => {
    const entry = CONTRACT.signals_ok;
    expect(await getSignals({}, mockFetch(entry.body))).toEqual({ kind: "ok", body: entry.body });
  });

  it("unavailable stays unavailable (not empty list)", async () => {
    const entry = CONTRACT.signals_unavailable;
    const result = await getSignals({}, mockFetch(entry.body));
    expect(result.kind).toBe("unavailable");
  });
});

// ── getHealthRollup ───────────────────────────────────────────────────────────

describe("getHealthRollup", () => {
  it("ok: body equals contract health_rollup_ok.body", async () => {
    const entry = CONTRACT.health_rollup_ok;
    expect(await getHealthRollup(undefined, mockFetch(entry.body))).toEqual({
      kind: "ok", body: entry.body,
    });
  });

  it("unavailable stays unavailable", async () => {
    const entry = CONTRACT.health_rollup_unavailable;
    const r = await getHealthRollup(undefined, mockFetch(entry.body));
    expect(r.kind).toBe("unavailable");
  });

  it("passes cohortDimension as query param", async () => {
    const fn = mockFetch(CONTRACT.health_rollup_ok.body);
    await getHealthRollup("model_year", fn);
    expect(urlOf(fn)).toContain("cohortDimension=model_year");
  });
});

// ── getThreads ────────────────────────────────────────────────────────────────

describe("getThreads", () => {
  it("ok: body equals contract threads_ok.body", async () => {
    const entry = CONTRACT.threads_ok;
    expect(await getThreads({}, mockFetch(entry.body))).toEqual({ kind: "ok", body: entry.body });
  });

  it("unavailable stays unavailable", async () => {
    const entry = CONTRACT.threads_unavailable;
    expect((await getThreads({}, mockFetch(entry.body))).kind).toBe("unavailable");
  });
});

// ── getThreadDetail ───────────────────────────────────────────────────────────

describe("getThreadDetail", () => {
  it("ok: body equals contract thread_detail_ok.body", async () => {
    const entry = CONTRACT.thread_detail_ok;
    expect(await getThreadDetail("thr-test-001", undefined, mockFetch(entry.body))).toEqual({
      kind: "ok", body: entry.body,
    });
  });

  it("encodes threadId in the URL", async () => {
    const fn = mockFetch(CONTRACT.thread_detail_ok.body);
    await getThreadDetail("thr/abc&def", undefined, fn);
    expect(urlOf(fn)).toContain("thr%2Fabc%26def");
  });
});

// ── getCampaigns ──────────────────────────────────────────────────────────────

describe("getCampaigns", () => {
  it("ok: body equals contract campaigns_ok.body", async () => {
    const entry = CONTRACT.campaigns_ok;
    expect(await getCampaigns({}, mockFetch(entry.body))).toEqual({ kind: "ok", body: entry.body });
  });

  it("unavailable stays unavailable", async () => {
    const entry = CONTRACT.campaigns_unavailable;
    expect((await getCampaigns({}, mockFetch(entry.body))).kind).toBe("unavailable");
  });
});

// ── getInvestigation ──────────────────────────────────────────────────────────

describe("getInvestigation", () => {
  it("queued: body equals contract investigation_queued.body", async () => {
    const entry = CONTRACT.investigation_queued;
    expect(await getInvestigation("id", mockFetch(entry.body))).toEqual({
      kind: "ok", body: entry.body,
    });
  });

  it("failed_stale: body equals contract investigation_failed_stale.body", async () => {
    const entry = CONTRACT.investigation_failed_stale;
    expect(await getInvestigation("id", mockFetch(entry.body))).toEqual({
      kind: "ok", body: entry.body,
    });
  });

  it("completed: body equals contract investigation_completed.body", async () => {
    const entry = CONTRACT.investigation_completed;
    expect(await getInvestigation("id", mockFetch(entry.body))).toEqual({
      kind: "ok", body: entry.body,
    });
  });

  it("encodes investigationId in the URL", async () => {
    const fn = mockFetch(CONTRACT.investigation_queued.body);
    await getInvestigation("uuid/with?special", fn);
    expect(urlOf(fn)).toContain("uuid%2Fwith%3Fspecial");
  });
});

// ── startInvestigation ────────────────────────────────────────────────────────

describe("startInvestigation", () => {
  it("ok: body equals contract start_investigation_ok.body", async () => {
    const entry = CONTRACT.start_investigation_ok;
    expect(await startInvestigation("pat-test-001", mockFetch(entry.body, entry.status))).toEqual({
      kind: "ok", body: entry.body,
    });
  });

  it("403: maps to error with the server's message", async () => {
    const entry = CONTRACT.post_403_start_investigation;
    const result = await startInvestigation("pat", mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "error", status: 403, message: entry.body.error });
  });

  it("encodes patternId in the POST URL", async () => {
    const fn = mockFetch(CONTRACT.start_investigation_ok.body, 202);
    await startInvestigation("pat/id&x", fn);
    expect(urlOf(fn)).toContain("pat%2Fid%26x");
  });
});

// ── decideInvestigation ───────────────────────────────────────────────────────

describe("decideInvestigation", () => {
  it("ok: body equals contract decision_ok.body", async () => {
    const entry = CONTRACT.decision_ok;
    const result = await decideInvestigation("id", { optionId: "opt-1" }, mockFetch(entry.body));
    expect(result).toEqual({ kind: "ok", body: entry.body });
  });

  it("409 maps to error with server's message", async () => {
    const entry = CONTRACT.post_409_issue_no_draft;
    const result = await decideInvestigation("id", {}, mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "error", status: 409, message: entry.body.error });
  });
});

// ── declineInvestigation ──────────────────────────────────────────────────────

describe("declineInvestigation", () => {
  it("ok: body equals contract decline_ok.body", async () => {
    const entry = CONTRACT.decline_ok;
    expect(await declineInvestigation("id", { reason: "Not reproducible" }, mockFetch(entry.body))).toEqual({
      kind: "ok", body: entry.body,
    });
  });
});

// ── issueDraft ────────────────────────────────────────────────────────────────

describe("issueDraft", () => {
  it("ok: body equals contract issue_ok.body", async () => {
    const entry = CONTRACT.issue_ok;
    expect(await issueDraft("thr-test-001", mockFetch(entry.body))).toEqual({
      kind: "ok", body: entry.body,
    });
  });

  it("409 maps to error when draft not ready", async () => {
    const entry = CONTRACT.post_409_issue_no_draft;
    const result = await issueDraft("thr-no-draft-001", mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "error", status: 409, message: entry.body.error });
  });

  it("encodes threadId in URL", async () => {
    const fn = mockFetch(CONTRACT.issue_ok.body);
    await issueDraft("thr/a&b", fn);
    expect(urlOf(fn)).toContain("thr%2Fa%26b");
  });

  // CMS issue 2026-11-10-cs-issue-refusal-wording: the two-person-rule code arrives as message.
  it.each([
    ["post_409_issue_second_engineer_required", "second_engineer_required"],
    ["post_409_issue_decider_not_recorded", "decider_not_recorded"],
  ] as const)("409 %s returns the code as message", async (key, code) => {
    const entry = CONTRACT[key];
    const result = await issueDraft("thr-test-001", mockFetch(entry.body, entry.status));
    expect(result).toEqual({ kind: "error", status: 409, message: code });
  });
});

// ── C-W1: body read once, resp.ok checked first ───────────────────────────────

describe("C-W1 — body read once with text(); resp.ok checked first", () => {
  it("403 returns the server sentence verbatim (real Response, body readable only once)", async () => {
    const fn = vi.fn().mockResolvedValueOnce(
      new Response(
        JSON.stringify({ error: "Not authorized for the requested population scope" }),
        { status: 403 },
      ),
    );
    const result = await getPatterns({}, fn);
    expect(result).toEqual({
      kind: "error",
      status: 403,
      message: "Not authorized for the requested population scope",
    });
  });

  it("HTML 502 body returns error without throwing (real Response, non-JSON)", async () => {
    const fn = vi.fn().mockResolvedValueOnce(
      new Response("<html><body>Bad Gateway</body></html>", { status: 502 }),
    );
    const result = await getPatterns({}, fn);
    expect(result).toEqual({ kind: "error", status: 502, message: "HTTP 502" });
  });

  it("fetch rejection (network failure) returns {kind:error, status:0}", async () => {
    const fn = vi.fn().mockRejectedValueOnce(new TypeError("Failed to fetch"));
    const result = await getPatterns({}, fn);
    expect(result).toMatchObject({ kind: "error", status: 0 });
  });
});

// ── C-W8: text() rejection and 2xx non-object body ───────────────────────────

describe("C-W8 — text() rejection and 2xx non-object body", () => {
  it("text() rejection returns network-error result (body streaming fails after headers)", async () => {
    const fn = vi.fn().mockResolvedValueOnce({
      ok: true,
      status: 200,
      text: () => Promise.reject(new TypeError("body closed")),
    } as unknown as Response);
    // .catch ensures a rejection surfaces as assertion failure, not TypeError
    const result = await getPatterns({}, fn).catch(() => ({ kind: "ok" }) as never);
    expect(result).toMatchObject({ kind: "error", status: 0 });
  });

  it("2xx null body returns {kind:'error', message:'Unexpected response'}", async () => {
    const fn = vi.fn().mockResolvedValueOnce(
      new Response("null", { status: 200 }),
    );
    const result = await getPatterns({}, fn);
    expect(result).toMatchObject({ kind: "error", message: "Unexpected response" });
  });

  it("2xx array body returns {kind:'error', message:'Unexpected response'}", async () => {
    const fn = vi.fn().mockResolvedValueOnce(
      new Response("[1,2,3]", { status: 200 }),
    );
    const result = await getPatterns({}, fn);
    expect(result).toMatchObject({ kind: "error", message: "Unexpected response" });
  });
});

// ── C-W9: collectAll ──────────────────────────────────────────────────────────

import { collectAll } from "../populationClient";

describe("collectAll", () => {
  const baseItem = CONTRACT.patterns_ok.body.data[0];
  const computedAt = CONTRACT.patterns_ok.body.computedAt;

  function okPage(ids: string[], nextPageToken: string | null) {
    return {
      kind: "ok" as const,
      body: {
        data: ids.map((patternId) => ({ ...baseItem, patternId })),
        nextPageToken,
        computedAt,
      },
    };
  }

  it("follows nextPageToken across 3 pages and returns all items (truncated: false)", async () => {
    const listFn = vi.fn()
      .mockResolvedValueOnce(okPage(["p1"], "tok1"))
      .mockResolvedValueOnce(okPage(["p2"], "tok2"))
      .mockResolvedValueOnce(okPage(["p3"], null));

    const result = await collectAll(listFn as Parameters<typeof collectAll>[0], {});
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.items.map((x) => (x as typeof baseItem & { patternId: string }).patternId)).toEqual(["p1", "p2", "p3"]);
    expect(result.body.truncated).toBe(false);
    // second call must pass tok1, third must pass tok2
    expect((listFn.mock.calls[1] as unknown[])[0]).toMatchObject({ pageToken: "tok1" });
    expect((listFn.mock.calls[2] as unknown[])[0]).toMatchObject({ pageToken: "tok2" });
  });

  it("cap reached → truncated: true and items collected up to cap", async () => {
    const listFn = vi.fn().mockResolvedValue(okPage(["px"], "tokX"));

    const result = await collectAll(listFn as Parameters<typeof collectAll>[0], {}, { maxPages: 2 });
    expect(result.kind).toBe("ok");
    if (result.kind !== "ok") return;
    expect(result.body.truncated).toBe(true);
    expect(result.body.items).toHaveLength(2);
    expect(listFn).toHaveBeenCalledTimes(2);
  });

  it("error mid-way → returns the error result", async () => {
    const listFn = vi.fn()
      .mockResolvedValueOnce(okPage(["p1"], "tok1"))
      .mockResolvedValueOnce({ kind: "error", status: 403, message: "Forbidden" });

    const result = await collectAll(listFn as Parameters<typeof collectAll>[0], {});
    expect(result).toEqual({ kind: "error", status: 403, message: "Forbidden" });
  });
});
