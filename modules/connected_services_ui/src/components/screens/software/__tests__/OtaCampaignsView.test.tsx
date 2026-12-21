// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * OtaCampaignsView (SDV OTA v1a T7.3): list, detail, and the campaign actions.
 * The API enforces groups and the two-person rule; these tests pin what the
 * screen offers and which URL/method each action calls.
 */

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import OtaCampaignsView from "../OtaCampaignsView";
import { STORAGE_KEY_ID_TOKEN } from "../../../../auth";
import type { OtaCampaignDetail, CampaignListItem } from "../../../../api/otaClient";

const BASE = "https://ota.example.invalid/staging/api/v1/ota";

function setConfig(otaApiEndpoint: string | undefined) {
  window.runtimeConfig = {
    cognitoUserPoolId: "us-west-2_EXAMPLE",
    cognitoClientId: "client",
    cognitoDomain: "auth.example.invalid",
    connectedServicesApiEndpoint: "https://api.example.invalid",
    subscriptionsApiEndpoint: "",
    simulationApiEndpoint: "",
    dataProcessingApiEndpoint: "",
    simulationProductRuleName: "",
    callbackOrigin: "https://portal.example.invalid",
    ...(otaApiEndpoint === undefined ? {} : { otaApiEndpoint }),
  };
}

function b64url(obj: unknown): string {
  return btoa(JSON.stringify(obj)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function signIn(sub: string, groups: string[]) {
  const token = `${b64url({ alg: "none" })}.${b64url({ sub, "cognito:groups": groups, exp: 9_999_999_999 })}.sig`;
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, token);
}

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

const LIST: CampaignListItem[] = [
  {
    campaignId: "camp/one",
    status: "RUNNING",
    channel: "QA",
    bundleId: "bdl",
    bundleVersion: "1.2.0",
    model: "M1",
    softwareCampaignId: "sw campaign&1",
    createdAtMs: Date.UTC(2026, 11, 1),
  },
  { campaignId: "camp-sil", status: "CREATED", silRun: true },
];

const DIGEST = "a".repeat(64);

function detailOf(patch: Partial<OtaCampaignDetail>): OtaCampaignDetail {
  return {
    campaignId: "camp-1",
    status: "CREATED",
    channel: "QA",
    bundleId: "bdl",
    bundleVersion: "1.2.0",
    model: "M1",
    manifestSha256: DIGEST,
    cohort: { model: "M1", currentVersions: { ZCU: "1.0" }, vins: ["V1", "V2"] },
    waves: [{ wave: 1, size: 10, ratePerSecond: 1 }, { wave: 2, size: 90, ratePerSecond: 5 }],
    rules: { minSocPct: 40, requireParked: true },
    thresholds: { maxFailureRate: "0.05" },
    watchWindowMs: 30 * 60_000,
    includeLateJoiners: false,
    haltHistory: [],
    ...patch,
  };
}

type Call = { url: string; method: string; body: unknown };
let calls: Call[];
let fetchSpy: MockInstance;

/** Route fetches: GET list, GET detail, POST actions (answered by `postAnswer`). */
function mockApi(detail: OtaCampaignDetail | null, postAnswer: () => Response = () => json(200, {})) {
  calls = [];
  fetchSpy = vi.spyOn(global, "fetch").mockImplementation(async (input, init) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ url, method, body });
    if (method === "POST") return postAnswer();
    if (url === `${BASE}/campaigns` || url.startsWith(`${BASE}/campaigns?`)) return json(200, { items: LIST, truncated: false });
    if (detail && url === `${BASE}/campaigns/${encodeURIComponent(detail.campaignId)}`) return json(200, detail);
    return json(404, { error: "NOT_FOUND", message: "no" });
  });
}

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/software/ota-campaigns" element={<OtaCampaignsView />} />
        <Route path="/software/ota-campaigns/:campaignId" element={<OtaCampaignsView />} />
      </Routes>
    </MemoryRouter>,
  );
}

const posts = () => calls.filter((c) => c.method === "POST");

beforeEach(() => {
  setConfig(BASE);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  delete window.runtimeConfig;
});

describe("OtaCampaignsView list", () => {
  it("renders rows with an encoded software-campaign link and hides SiL runs by default", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    mockApi(null);
    renderAt("/software/ota-campaigns");
    const link = await screen.findByTestId("ota-campaigns-software-campaign-link");
    expect(link.getAttribute("href")).toBe(`/software/campaigns?campaignId=${encodeURIComponent("sw campaign&1")}`);
    expect(screen.getByTestId("ota-campaigns-detail-link").getAttribute("href"))
      .toBe(`/software/ota-campaigns/${encodeURIComponent("camp/one")}`);
    expect(screen.getByText("bdl@1.2.0")).toBeTruthy();
    expect(screen.getByText(new Date(Date.UTC(2026, 11, 1)).toISOString())).toBeTruthy();
    expect(screen.queryByText("camp-sil")).toBeNull();
    createWrapper(document.body).findToggle('[data-testid="ota-campaigns-show-sil"]')!.findNativeInput().click();
    expect(await screen.findByText("camp-sil")).toBeTruthy();
    expect(calls[0]).toMatchObject({ url: `${BASE}/campaigns`, method: "GET" });
    expect(screen.queryByTestId("ota-campaigns-sw-filter")).toBeNull();
  });

  it("filters by ?softwareCampaignId= from the Software Campaigns link (T7.5)", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    mockApi(null);
    renderAt(`/software/ota-campaigns?softwareCampaignId=${encodeURIComponent("sw campaign&1")}`);
    expect(await screen.findByTestId("ota-campaigns-sw-filter")).toBeTruthy();
    expect(screen.getByTestId("ota-campaigns-sw-filter").textContent).toContain("sw campaign&1");
    expect(calls[0]).toMatchObject({
      url: `${BASE}/campaigns?softwareCampaignId=${encodeURIComponent("sw campaign&1")}`, method: "GET" });
  });

  it("hides Create campaign for a release-manager-only session", async () => {
    signIn("rm-1", ["sw-release-manager"]);
    mockApi(null);
    renderAt("/software/ota-campaigns");
    await screen.findByTestId("ota-campaigns-software-campaign-link");
    expect(screen.queryByTestId("ota-campaigns-create")).toBeNull();
  });

  it("shows Create campaign for an operator and opens the form below the table", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    mockApi(null);
    renderAt("/software/ota-campaigns");
    fireEvent.click(await screen.findByTestId("ota-campaigns-create"));
    expect(screen.getByTestId("ota-campaign-form")).toBeTruthy();
  });

  it("says not configured and makes no request when the OTA endpoint is empty", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    setConfig("");
    fetchSpy = vi.spyOn(global, "fetch");
    renderAt("/software/ota-campaigns");
    expect(await screen.findByTestId("ota-campaigns-unavailable")).toBeTruthy();
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(screen.queryByText(/\b0 items\b/)).toBeNull();
  });

  it("names both OTA groups and makes no request without an OTA group", async () => {
    signIn("cs-1", ["connected-services"]);
    fetchSpy = vi.spyOn(global, "fetch");
    renderAt("/software/ota-campaigns/camp-1");
    const alert = await screen.findByTestId("ota-campaigns-no-ota-group");
    expect(alert.textContent).toContain("sw-release-manager");
    expect(alert.textContent).toContain("ota-campaign-operator");
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("shows an error with Retry when the list call fails", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    calls = [];
    let n = 0;
    vi.spyOn(global, "fetch").mockImplementation(async () => {
      n += 1;
      return n === 1 ? json(500, { error: "BOOM", message: "down" }) : json(200, { items: LIST, truncated: false });
    });
    renderAt("/software/ota-campaigns");
    const err = await screen.findByTestId("ota-campaigns-error");
    expect(err.textContent).toContain("BOOM: down");
    fireEvent.click(screen.getByTestId("ota-campaigns-retry"));
    expect(await screen.findByTestId("ota-campaigns-software-campaign-link")).toBeTruthy();
  });
});

describe("OtaCampaignsView detail and actions", () => {
  it("loads the detail for the route param", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    mockApi(detailOf({}));
    renderAt("/software/ota-campaigns/camp-1");
    const d = await screen.findByTestId("ota-campaigns-detail");
    await waitFor(() => expect(d.textContent).toContain("ZCU=1.0"));
    expect(calls.some((c) => c.url === `${BASE}/campaigns/camp-1` && c.method === "GET")).toBe(true);
    expect(screen.getByTitle(DIGEST).textContent).toBe(DIGEST.slice(0, 12));
    expect(screen.getByTestId("ota-campaigns-rollout-link").getAttribute("href"))
      .toBe("/software/rollout?campaign=camp-1");
  });

  it("Request start POSTs /campaigns/<id>/start-request and reloads", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    mockApi(detailOf({ status: "CREATED" }));
    renderAt("/software/ota-campaigns/camp-1");
    fireEvent.click(await screen.findByTestId("ota-campaigns-request-start"));
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0].url).toBe(`${BASE}/campaigns/camp-1/start-request`);
    await waitFor(() =>
      expect(calls.filter((c) => c.method === "GET" && c.url === `${BASE}/campaigns/camp-1`).length).toBe(2));
  });

  it("the requester sees the another-person text and no Approve start", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    mockApi(detailOf({ status: "START_REQUESTED", startRequest: { sub: "op-1", requestedAtMs: 1 } }));
    renderAt("/software/ota-campaigns/camp-1");
    const self = await screen.findByTestId("ota-campaigns-start-self");
    expect(self.textContent).toBe("You requested this start; another person must approve it.");
    expect(screen.queryByTestId("ota-campaigns-approve-start")).toBeNull();
  });

  it("another OTA user sees Approve start; a 409 SAME_SUB shows the two-person refusal", async () => {
    signIn("rm-2", ["sw-release-manager"]);
    mockApi(detailOf({ status: "START_REQUESTED", startRequest: { sub: "op-1", requestedAtMs: 1 } }),
      () => json(409, { error: "SAME_SUB", message: "same" }));
    renderAt("/software/ota-campaigns/camp-1");
    fireEvent.click(await screen.findByTestId("ota-campaigns-approve-start"));
    const err = await screen.findByTestId("ota-campaigns-action-error");
    expect(err.textContent).toContain("two-person rule");
    expect(posts()[0].url).toBe(`${BASE}/campaigns/camp-1/start-approval`);
  });

  it("D-223f: Approve start shows the recall id, the remedy note, and the software campaign", async () => {
    signIn("rm-2", ["sw-release-manager"]);
    mockApi(detailOf({
      status: "START_REQUESTED", startRequest: { sub: "op-1", requestedAtMs: 1 },
      recallCampaignId: "R-22", softwareCampaignId: "sw-1",
    }));
    renderAt("/software/ota-campaigns/camp-1");
    await screen.findByTestId("ota-campaigns-approve-start");
    const recall = screen.getByTestId("ota-campaigns-start-recall");
    expect(recall.textContent).toContain("R-22");
    expect(recall.textContent).toBe(
      "Recall: R-22. Cars that install every target of this campaign count as remedied for recall R-22.");
    expect(screen.getByTestId("ota-campaigns-start-software-campaign").textContent).toContain("sw-1");
    expect(screen.getByTestId("ota-campaigns-actions").contains(screen.getByTestId("ota-campaigns-start-links")))
      .toBe(true);
  });

  it("D-223f: only a software campaign link shows it without the remedy note", async () => {
    signIn("rm-2", ["sw-release-manager"]);
    mockApi(detailOf({
      status: "START_REQUESTED", startRequest: { sub: "op-1", requestedAtMs: 1 }, softwareCampaignId: "sw-1",
    }));
    renderAt("/software/ota-campaigns/camp-1");
    await screen.findByTestId("ota-campaigns-approve-start");
    expect(screen.getByTestId("ota-campaigns-start-software-campaign").textContent).toContain("sw-1");
    expect(screen.queryByTestId("ota-campaigns-start-recall")).toBeNull();
    expect(screen.queryByText(/count as remedied/)).toBeNull();
  });

  it("D-223f: no links means nothing beside Approve start", async () => {
    signIn("rm-2", ["sw-release-manager"]);
    mockApi(detailOf({ status: "START_REQUESTED", startRequest: { sub: "op-1", requestedAtMs: 1 } }));
    renderAt("/software/ota-campaigns/camp-1");
    await screen.findByTestId("ota-campaigns-approve-start");
    expect(screen.queryByTestId("ota-campaigns-start-links")).toBeNull();
    expect(screen.queryByText(/count as remedied/)).toBeNull();
  });

  it("Halt stays disabled until a wave and a reason are set, then POSTs {wave, reason}", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    mockApi(detailOf({ status: "RUNNING" }));
    renderAt("/software/ota-campaigns/camp-1");
    const w = createWrapper(document.body);
    await screen.findByTestId("ota-campaigns-halt");
    const halt = () => w.findButton('[data-testid="ota-campaigns-halt"]')!;
    expect(halt().isDisabled()).toBe(true);

    const select = w.findSelect('[data-testid="ota-campaigns-halt-wave"]')!;
    act(() => select.openDropdown());
    act(() => select.selectOptionByValue("2"));
    expect(halt().isDisabled()).toBe(true);
    halt().click();
    expect(posts()).toHaveLength(0);

    act(() => w.findInput('[data-testid="ota-campaigns-halt-reason"]')!.setInputValue("bad batch"));
    expect(halt().isDisabled()).toBe(false);
    act(() => halt().click());
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0]).toMatchObject({ url: `${BASE}/campaigns/camp-1/halt`, body: { wave: 2, reason: "bad batch" } });
  });

  it("HALTED with a SYSTEM halt offers Request resume, not Resume", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    mockApi(detailOf({
      status: "HALTED",
      haltHistory: [
        { wave: 1, kind: "OPERATOR", decidedAtMs: 1 },
        { wave: 1, kind: "SYSTEM", reason: "failure rate", decidedAtMs: 2 },
      ],
    }));
    renderAt("/software/ota-campaigns/camp-1");
    fireEvent.click(await screen.findByTestId("ota-campaigns-request-resume"));
    expect(screen.queryByTestId("ota-campaigns-resume")).toBeNull();
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0].url).toBe(`${BASE}/campaigns/camp-1/resume-request`);
  });

  it("HALTED with only operator halts offers Resume", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    mockApi(detailOf({
      status: "HALTED",
      haltHistory: [
        { wave: 1, kind: "SYSTEM", decidedAtMs: 1, clearedAtMs: 2 },
        { wave: 2, kind: "OPERATOR", decidedAtMs: 3 },
      ],
    }));
    renderAt("/software/ota-campaigns/camp-1");
    fireEvent.click(await screen.findByTestId("ota-campaigns-resume"));
    expect(screen.queryByTestId("ota-campaigns-request-resume")).toBeNull();
    await waitFor(() => expect(posts()[0]?.url).toBe(`${BASE}/campaigns/camp-1/resume`));
  });

  it("a stored resume request: requester sees the text, another user sees Approve resume", async () => {
    const d = detailOf({
      status: "HALTED",
      haltHistory: [{ wave: 1, kind: "SYSTEM", decidedAtMs: 1 }],
      resumeRequest: { sub: "op-1", requestedAtMs: 5 },
    });
    signIn("op-1", ["ota-campaign-operator"]);
    mockApi(d);
    renderAt("/software/ota-campaigns/camp-1");
    expect((await screen.findByTestId("ota-campaigns-resume-self")).textContent)
      .toBe("You requested this resume; another person must approve it.");
    expect(screen.queryByTestId("ota-campaigns-approve-resume")).toBeNull();
    cleanup();
    vi.restoreAllMocks();

    signIn("op-2", ["ota-campaign-operator"]);
    mockApi(d);
    renderAt("/software/ota-campaigns/camp-1");
    fireEvent.click(await screen.findByTestId("ota-campaigns-approve-resume"));
    await waitFor(() => expect(posts()[0]?.url).toBe(`${BASE}/campaigns/camp-1/resume-approval`));
  });

  it("a stored resume request can be requested again by an operator (stale request)", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    mockApi(detailOf({ status: "HALTED", haltHistory: [{ wave: 1, kind: "SYSTEM", decidedAtMs: 1 }],
      resumeRequest: { sub: "op-1", requestedAtMs: 5 } }));
    renderAt("/software/ota-campaigns/camp-1");
    fireEvent.click(await screen.findByTestId("ota-campaigns-request-resume-again"));
    await waitFor(() => expect(posts()[0]?.url).toBe(`${BASE}/campaigns/camp-1/resume-request`));
  });

  it("a cleared halt is not open: only the newer SYSTEM halt decides the resume path", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    mockApi(detailOf({ status: "HALTED", haltHistory: [
      { wave: 1, kind: "SYSTEM", decidedAtMs: 1, clearedAtMs: 2 },
      { wave: 1, kind: "OPERATOR", decidedAtMs: 3 }] }));
    renderAt("/software/ota-campaigns/camp-1");
    expect(await screen.findByTestId("ota-campaigns-resume")).toBeTruthy();
    expect(screen.queryByTestId("ota-campaigns-request-resume")).toBeNull();
  });

  it("Cancel needs the confirm click; the first click sends nothing", async () => {
    signIn("op-1", ["ota-campaign-operator"]);
    mockApi(detailOf({ status: "RUNNING" }));
    renderAt("/software/ota-campaigns/camp-1");
    fireEvent.click(await screen.findByTestId("ota-campaigns-cancel"));
    await new Promise((r) => setTimeout(r, 20));
    expect(posts()).toHaveLength(0);
    fireEvent.click(screen.getByTestId("ota-campaigns-confirm-cancel"));
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0].url).toBe(`${BASE}/campaigns/camp-1/cancel`);
  });

  it("D34: a platform admin who requested the start sees Approve start, not the another-person text", async () => {
    signIn("admin-1", ["platform-admin"]);
    mockApi(detailOf({ status: "START_REQUESTED", startRequest: { sub: "admin-1", requestedAtMs: 1 } }));
    renderAt("/software/ota-campaigns/camp-1");
    expect(await screen.findByTestId("ota-campaigns-approve-start")).toBeTruthy();
    expect(screen.queryByTestId("ota-campaigns-start-self")).toBeNull();
  });

  it("D34: a platform admin sees Request start on a CREATED campaign", async () => {
    signIn("admin-1", ["platform-admin"]);
    mockApi(detailOf({ status: "CREATED" }));
    renderAt("/software/ota-campaigns/camp-1");
    expect(await screen.findByTestId("ota-campaigns-request-start")).toBeTruthy();
  });

  it("D34: a self-approved start is labelled", async () => {
    signIn("admin-1", ["platform-admin"]);
    mockApi(detailOf({ status: "RUNNING", startRequest: { sub: "admin-1", requestedAtMs: 1 },
      startApproval: { sub: "admin-1", approvedAtMs: 2, selfApproved: true } }));
    renderAt("/software/ota-campaigns/camp-1");
    expect(await screen.findByText(/Approved by the requester \(platform admin\)/)).toBeTruthy();
  });

  it("D34: a platform admin who requested a system-halt resume sees Approve resume", async () => {
    signIn("admin-1", ["platform-admin"]);
    mockApi(detailOf({ status: "HALTED", haltHistory: [{ wave: 1, kind: "SYSTEM", decidedAtMs: 1 }],
      resumeRequest: { sub: "admin-1", requestedAtMs: 5 } }));
    renderAt("/software/ota-campaigns/camp-1");
    expect(await screen.findByTestId("ota-campaigns-approve-resume")).toBeTruthy();
    expect(screen.queryByTestId("ota-campaigns-resume-self")).toBeNull();
  });
});
