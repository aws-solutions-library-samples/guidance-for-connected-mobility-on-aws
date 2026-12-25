// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * OtaBundlesView tests (SDV OTA v1a T7.2, D19): SiL counted per rc manifest, publish/approve gating,
 * the two-person rule (self-request text, SAME_SUB refusal), URI-encoded paths, unconfigured/no-group states.
 */

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import OtaBundlesView, { TWO_PERSON_SELF_TEXT } from "../OtaBundlesView";
import { STORAGE_KEY_ID_TOKEN } from "../../../../auth";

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
  const token = `${b64url({ alg: "none" })}.${b64url({ sub, "cognito:groups": groups })}.sig`;
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, token);
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

const RC = "c".repeat(64);
const OTHER = "d".repeat(64);

function bundle(overrides: Record<string, unknown>) {
  return {
    bundleId: "meridian-ev-base",
    version: "1.0.0-rc",
    status: "DRAFT",
    channel: null,
    targets: [{ targetId: "zcu-front", fromVersion: "1.3.0", toVersion: "1.4.0" }],
    installOrder: ["zcu-front"],
    rollbackPolicy: "ALL_OR_NOTHING",
    rcManifestSha256: RC,
    silResults: [
      { manifestSha256: RC, suite: "boot", suiteCommit: "abc123", passed: true, recordedAtMs: Date.UTC(2026, 11, 1) },
      { manifestSha256: RC, suite: "can", suiteCommit: "abc123", passed: false, recordedAtMs: Date.UTC(2026, 11, 1) },
      { manifestSha256: OTHER, suite: "old", suiteCommit: "zzz", passed: true },
      { manifestSha256: OTHER, suite: "old2", suiteCommit: "zzz", passed: true },
    ],
    ...overrides,
  };
}

function list(items: unknown[]) {
  return jsonResponse(200, { items, truncated: false });
}

function renderView() {
  return render(
    <MemoryRouter>
      <OtaBundlesView />
    </MemoryRouter>,
  );
}

async function selectFirstRow() {
  await screen.findByText("meridian-ev-base");
  const table = createWrapper(document.body).findTable('[data-testid="ota-bundles-table"]')!;
  table.findRowSelectionArea(1)!.click();
  await screen.findByTestId("ota-bundles-detail");
}

beforeEach(() => {
  setConfig(BASE);
  signIn("manager-1", ["sw-release-manager"]);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  delete window.runtimeConfig;
});

describe("OtaBundlesView", () => {
  it("SiL counts only results recorded against this row's rc manifest", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(
      list([bundle({}), bundle({ bundleId: "no-sil", rcManifestSha256: "e".repeat(64) })]),
    );
    const { container } = renderView();
    await screen.findByText("no-sil");
    const sil = screen.getAllByTestId("ota-bundles-sil").map((c) => c.textContent);
    expect(sil).toEqual(["1 passed / 1 failed", "Not run"]);
    expect(container.querySelector('[data-settle-marker="cs-settle-ota-bundles-table"]')).toBeTruthy();
    expect(screen.getAllByTitle(RC)[0].textContent).toBe(RC.slice(0, 12));
  });

  it("publish QA calls POST .../bundles/<id>/versions/<v>/publish with channel QA, reloads, keeps selection", async () => {
    const fetchSpy = vi
      .spyOn(global, "fetch")
      .mockResolvedValueOnce(list([bundle({ status: "DEV" })]))
      .mockResolvedValueOnce(jsonResponse(200, { ok: true }))
      .mockResolvedValueOnce(list([bundle({ status: "QA", channel: "QA" })]));
    renderView();
    await selectFirstRow();
    expect((screen.getByTestId("ota-bundles-publish-dev") as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByTestId("ota-bundles-publish-qa"));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(3));
    const [url, init] = fetchSpy.mock.calls[1];
    expect(url).toBe(`${BASE}/bundles/meridian-ev-base/versions/1.0.0-rc/publish`);
    expect((init as RequestInit).method).toBe("POST");
    expect((init as RequestInit).body).toBe(JSON.stringify({ channel: "QA" }));
    expect(fetchSpy.mock.calls[2][0]).toBe(`${BASE}/bundles`);
    // Same row still selected, now in QA: request promotion is offered.
    expect(await screen.findByTestId("ota-bundles-request-promotion")).toBeTruthy();
  });

  it("publish buttons are disabled for a non -rc version", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(list([bundle({ version: "1.0.0" })]));
    renderView();
    await selectFirstRow();
    expect((screen.getByTestId("ota-bundles-publish-dev") as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId("ota-bundles-publish-qa") as HTMLButtonElement).disabled).toBe(true);
  });

  it("request promotion calls POST .../promotion-request", async () => {
    const fetchSpy = vi
      .spyOn(global, "fetch")
      .mockResolvedValueOnce(list([bundle({ status: "QA" })]))
      .mockResolvedValueOnce(jsonResponse(200, { sub: "manager-1" }))
      .mockResolvedValueOnce(list([bundle({ status: "PROD_REQUESTED", promotionRequest: { sub: "manager-1" } })]));
    renderView();
    await selectFirstRow();
    fireEvent.click(screen.getByTestId("ota-bundles-request-promotion"));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(3));
    expect(fetchSpy.mock.calls[1][0]).toBe(`${BASE}/bundles/meridian-ev-base/versions/1.0.0-rc/promotion-request`);
    expect(await screen.findByText(TWO_PERSON_SELF_TEXT)).toBeTruthy();
  });

  it("publish buttons are absent for an operator-only session", async () => {
    signIn("operator-1", ["ota-campaign-operator"]);
    vi.spyOn(global, "fetch").mockResolvedValue(list([bundle({ status: "DRAFT" })]));
    renderView();
    await selectFirstRow();
    expect(screen.queryByTestId("ota-bundles-publish-dev")).toBeNull();
    expect(screen.queryByTestId("ota-bundles-publish-qa")).toBeNull();
    expect(screen.queryByText("Publish to QA")).toBeNull();
  });

  it("approve is hidden for the requester and the two-person text is shown", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(
      list([bundle({ status: "PROD_REQUESTED", promotionRequest: { sub: "manager-1" } })]),
    );
    renderView();
    await selectFirstRow();
    expect(screen.queryByTestId("ota-bundles-approve-promotion")).toBeNull();
    expect(screen.getByTestId("ota-bundles-self-requested").textContent).toBe(
      "You requested this promotion; another person must approve it.",
    );
  });

  it("approve is shown for a different OTA user; a 409 SAME_SUB shows the two-person refusal", async () => {
    signIn("operator-2", ["ota-campaign-operator"]);
    const fetchSpy = vi
      .spyOn(global, "fetch")
      .mockResolvedValueOnce(list([bundle({ status: "PROD_REQUESTED", promotionRequest: { sub: "manager-1" } })]))
      .mockResolvedValueOnce(jsonResponse(409, { error: "SAME_SUB", message: "same person" }));
    renderView();
    await selectFirstRow();
    expect(screen.queryByTestId("ota-bundles-self-requested")).toBeNull();
    fireEvent.click(screen.getByTestId("ota-bundles-approve-promotion"));
    const flash = await screen.findByTestId("ota-bundles-flash");
    expect(flash.textContent).toContain("two-person rule needs a different person");
    const [url, init] = fetchSpy.mock.calls[1];
    expect(url).toBe(`${BASE}/bundles/meridian-ev-base/versions/1.0.0-rc/promotion-approval`);
    expect((init as RequestInit).method).toBe("POST");
  });

  it("URI-encodes path segments (a version containing /)", async () => {
    const fetchSpy = vi
      .spyOn(global, "fetch")
      .mockResolvedValueOnce(list([bundle({ bundleId: "meridian-ev-base", version: "1.0/beta-rc" })]))
      .mockResolvedValueOnce(jsonResponse(200, {}))
      .mockResolvedValueOnce(list([bundle({ bundleId: "meridian-ev-base", version: "1.0/beta-rc", status: "DEV" })]));
    renderView();
    await selectFirstRow();
    fireEvent.click(screen.getByTestId("ota-bundles-publish-dev"));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(2));
    expect(fetchSpy.mock.calls[1][0]).toBe(`${BASE}/bundles/meridian-ev-base/versions/1.0%2Fbeta-rc/publish`);
    expect((fetchSpy.mock.calls[1][1] as RequestInit).body).toBe(JSON.stringify({ channel: "DEV" }));
  });

  it("detail lists only matching SiL evidence with evidence key text", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(
      list([
        bundle({
          silResults: [
            { manifestSha256: RC, suite: "boot", suiteCommit: "abc123", passed: true, evidenceKey: "sil/run-1.json" },
            { manifestSha256: OTHER, suite: "stale", suiteCommit: "zzz", passed: true },
          ],
        }),
      ]),
    );
    renderView();
    await selectFirstRow();
    const ev = screen.getByTestId("ota-bundles-evidence");
    expect(ev.textContent).toContain("boot @ abc123: passed");
    expect(ev.textContent).toContain("sil/run-1.json");
    expect(ev.textContent).not.toContain("stale");
  });

  it("unconfigured endpoint: unavailable alert, no fetch, no 0 count", async () => {
    setConfig(undefined);
    const fetchSpy = vi.spyOn(global, "fetch");
    const { container } = renderView();
    const alert = await screen.findByTestId("ota-bundles-unavailable");
    expect(alert.textContent).toContain("OTA API not configured");
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(container.textContent).not.toMatch(/\(0\)|0 items/);
  });

  it("no OTA group: alert naming both groups and no request", async () => {
    signIn("someone", ["connected-services"]);
    const fetchSpy = vi.spyOn(global, "fetch");
    renderView();
    const alert = await screen.findByTestId("ota-bundles-no-ota-group");
    expect(alert.textContent).toContain("sw-release-manager");
    expect(alert.textContent).toContain("ota-campaign-operator");
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("error: error alert with Retry that refetches", async () => {
    const fetchSpy = vi
      .spyOn(global, "fetch")
      .mockResolvedValueOnce(jsonResponse(503, { error: "UNAVAILABLE", message: "down" }))
      .mockResolvedValueOnce(list([bundle({})]));
    renderView();
    expect((await screen.findByTestId("ota-bundles-error")).textContent).toContain("UNAVAILABLE: down");
    fireEvent.click(screen.getByTestId("ota-bundles-retry"));
    await screen.findByText("meridian-ev-base");
    expect(fetchSpy).toHaveBeenCalledTimes(2);
  });

  it("D34: a platform admin who requested the promotion sees Approve, not the another-person text", async () => {
    signIn("admin-1", ["platform-admin"]);
    vi.spyOn(global, "fetch").mockResolvedValue(
      list([bundle({ status: "PROD_REQUESTED", promotionRequest: { sub: "admin-1" } })]),
    );
    renderView();
    await selectFirstRow();
    expect(screen.getByTestId("ota-bundles-approve-promotion")).toBeTruthy();
    expect(screen.queryByTestId("ota-bundles-self-requested")).toBeNull();
  });

  it("D34: a platform admin sees the release-manager publish actions", async () => {
    signIn("admin-1", ["platform-admin"]);
    vi.spyOn(global, "fetch").mockResolvedValue(list([bundle({ status: "DRAFT" })]));
    renderView();
    await selectFirstRow();
    expect(screen.getByTestId("ota-bundles-publish-dev")).toBeTruthy();
  });

  it("D34: a self-approved promotion is labelled in the detail", async () => {
    signIn("admin-1", ["platform-admin"]);
    vi.spyOn(global, "fetch").mockResolvedValue(list([bundle({ status: "PROD",
      promotionRequest: { sub: "admin-1", requestedAtMs: 1 },
      promotionApproval: { sub: "admin-1", approvedAtMs: 2, selfApproved: true } })]));
    renderView();
    await selectFirstRow();
    expect(screen.getAllByText(/Approved by the requester \(platform admin\)/).length).toBeGreaterThan(0);
  });
});

describe("status column layout (p426)", () => {
  // p409's shots showed PROD_REQUESTED breaking mid-word in the Status column. wrapText={false}
  // puts the StatusIndicator's text in Cloudscape's no-wrap (overflow-ellipsis) span.
  it("every Status cell renders its text in a no-wrap StatusIndicator", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(
      list([
        bundle({ status: "PROD_REQUESTED", promotionRequest: { sub: "manager-1" } }),
        bundle({ bundleId: "second", status: "PROD" }),
      ]),
    );
    renderView();
    await screen.findByText("second");
    const tableEl = createWrapper(document.body).findTable('[data-testid="ota-bundles-table"]')!.getElement();
    for (const status of ["PROD_REQUESTED", "PROD"]) {
      // Deepest span holding exactly this text (the StatusIndicator root also matches).
      const text = Array.from(tableEl.querySelectorAll("span"))
        .filter((s) => s.textContent === status)
        .pop();
      expect(text, `${status} must render in the table`).toBeTruthy();
      expect(
        text!.closest('[class*="awsui_overflow-ellipsis"]'),
        `${status} must sit in a no-wrap StatusIndicator`,
      ).not.toBeNull();
    }
  });
});
