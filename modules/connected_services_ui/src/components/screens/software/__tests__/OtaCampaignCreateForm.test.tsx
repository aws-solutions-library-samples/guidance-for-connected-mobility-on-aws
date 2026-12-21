// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * OtaCampaignCreateForm (SDV OTA v1a T7.3): the exact CreateCampaignBody it sends,
 * client validation, optional ids omitted when blank, and one POST per submit.
 */

import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock, type MockInstance } from "vitest";

import OtaCampaignCreateForm from "../OtaCampaignCreateForm";
import { STORAGE_KEY_ID_TOKEN } from "../../../../auth";

const BASE = "https://ota.example.invalid/staging/api/v1/ota";
const DIGEST = "0123456789abcdef".repeat(4);

function setConfig(otaApiEndpoint: string) {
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
    otaApiEndpoint,
  };
}

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

const w = () => createWrapper(document.body);
const input = (key: string) => w().findInput(`[data-testid="ota-campaign-form-${key}"]`)!;
const set = (key: string, v: string) => act(() => input(key).setInputValue(v));
const setArea = (key: string, v: string) =>
  act(() => w().findTextarea(`[data-testid="ota-campaign-form-${key}"]`)!.setTextareaValue(v));
const check = (key: string) =>
  act(() => w().findCheckbox(`[data-testid="ota-campaign-form-${key}"]`)!.findNativeInput().click());
const submit = () => act(() => w().findButton('[data-testid="ota-campaign-form-submit"]')!.click());

function fillValid({ links = true }: { links?: boolean } = {}) {
  set("campaignId", "camp-9");
  set("bundleId", "bdl");
  set("bundleVersion", "2.0.0");
  set("model", "M1");
  const sel = w().findSelect('[data-testid="ota-campaign-form-channel"]')!;
  act(() => sel.openDropdown());
  act(() => sel.selectOptionByValue("QA"));
  set("manifestSha256", DIGEST);
  set("cohortModel", "M1");
  setArea("currentVersions", "ZCU=1.0\nECU_A = 3.1\n");
  setArea("vins", "VIN1\n\nVIN2\n");
  set("wave-0-size", "10");
  set("wave-0-rate", "1");
  act(() => w().findButton('[data-testid="ota-campaign-form-add-wave"]')!.click());
  set("wave-1-size", "90");
  set("wave-1-rate", "2.5");
  set("minSocPct", "40");
  set("maxSpeedKph", "5");
  check("requireParked");
  set("maxFailureRate", "0.05");
  set("maxCriticalEvents", "0");
  set("minTerminal", "8");
  set("watchWindowMin", "30");
  check("includeLateJoiners");
  if (links) {
    set("softwareCampaignId", "sw-1");
    set("recallCampaignId", "R-22");
  }
}

let onCreated: Mock<(id: string) => void>;
let onCancel: Mock<() => void>;

function renderForm() {
  onCreated = vi.fn<(id: string) => void>();
  onCancel = vi.fn<() => void>();
  render(<OtaCampaignCreateForm onCreated={onCreated} onCancel={onCancel} />);
}

const postBodies = (spy: MockInstance<typeof fetch>) =>
  spy.mock.calls.map(([, init]) => JSON.parse(String((init as RequestInit).body)));

beforeEach(() => {
  setConfig(BASE);
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, "x.y.z");
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  delete window.runtimeConfig;
});

describe("OtaCampaignCreateForm", () => {
  it("sends exactly the CreateCampaignBody shape for a filled form", async () => {
    const spy = vi.spyOn(global, "fetch").mockResolvedValue(json(201, { campaignId: "camp-9", status: "CREATED" }));
    renderForm();
    fillValid();
    submit();
    await waitFor(() => expect(onCreated).toHaveBeenCalledWith("camp-9"));
    expect(spy).toHaveBeenCalledTimes(1);
    const [url, init] = spy.mock.calls[0];
    expect(url).toBe(`${BASE}/campaigns`);
    expect((init as RequestInit).method).toBe("POST");
    expect(postBodies(spy)[0]).toEqual({
      campaignId: "camp-9",
      bundleId: "bdl",
      bundleVersion: "2.0.0",
      model: "M1",
      channel: "QA",
      manifestSha256: DIGEST,
      cohort: { model: "M1", currentVersions: { ZCU: "1.0", ECU_A: "3.1" }, vins: ["VIN1", "VIN2"] },
      waves: [
        { wave: 1, size: 10, ratePerSecond: 1 },
        { wave: 2, size: 90, ratePerSecond: 2.5 },
      ],
      rules: { minSocPct: 40, maxSpeedKph: 5, requireParked: true },
      thresholds: { maxFailureRate: "0.05", maxCriticalEvents: 0, minTerminal: 8 },
      watchWindowMs: 30 * 60_000,
      includeLateJoiners: true,
      softwareCampaignId: "sw-1",
      recallCampaignId: "R-22",
    });
  });

  it("a bad digest blocks submit with no fetch and a field error", async () => {
    const spy = vi.spyOn(global, "fetch");
    renderForm();
    fillValid();
    set("manifestSha256", DIGEST.toUpperCase());
    submit();
    expect(await screen.findByText("Manifest SHA-256 must be 64 lowercase hex characters.")).toBeTruthy();
    expect(spy).not.toHaveBeenCalled();
  });

  it("omits the software campaign and recall ids when blank", async () => {
    const spy = vi.spyOn(global, "fetch").mockResolvedValue(json(201, { campaignId: "camp-9", status: "CREATED" }));
    renderForm();
    fillValid({ links: false });
    set("softwareCampaignId", "   ");
    submit();
    await waitFor(() => expect(spy).toHaveBeenCalledTimes(1));
    const body = postBodies(spy)[0];
    expect("softwareCampaignId" in body).toBe(false);
    expect("recallCampaignId" in body).toBe(false);
  });

  it("a double submit sends one POST", async () => {
    let resolve!: (r: Response) => void;
    const spy = vi.spyOn(global, "fetch").mockImplementation(
      () => new Promise<Response>((r) => { resolve = r; }),
    );
    renderForm();
    fillValid();
    act(() => {
      w().findButton('[data-testid="ota-campaign-form-submit"]')!.click();
      w().findButton('[data-testid="ota-campaign-form-submit"]')!.click();
    });
    submit();
    expect(spy).toHaveBeenCalledTimes(1);
    await act(async () => resolve(json(201, { campaignId: "camp-9" })));
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
  });

  it("a server 400 shows describeOtaError text", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(json(400, { error: "BAD_COHORT", message: "unknown target" }));
    renderForm();
    fillValid();
    submit();
    expect(await screen.findByText("BAD_COHORT: unknown target")).toBeTruthy();
    expect(onCreated).not.toHaveBeenCalled();
  });

  it("D-223f: the Recall id field carries the ADP check hint", () => {
    renderForm();
    expect(screen.getByText("Checked against ADP's recalls: the recall must exist and cover this model."))
      .toBeTruthy();
  });

  it("D-223f: a recall refusal shows the API's message as returned", async () => {
    vi.spyOn(global, "fetch").mockResolvedValue(
      json(409, { error: "RECALL_MODEL_MISMATCH", message: "recall R-22 does not cover MERIDIAN-M1" }));
    renderForm();
    fillValid();
    submit();
    expect(await screen.findByText("RECALL_MODEL_MISMATCH: recall R-22 does not cover MERIDIAN-M1")).toBeTruthy();
    expect(onCreated).not.toHaveBeenCalled();
  });

  it("Cancel calls onCancel and sends nothing", () => {
    const spy = vi.spyOn(global, "fetch");
    renderForm();
    act(() => w().findButton('[data-testid="ota-campaign-form-cancel"]')!.click());
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(spy).not.toHaveBeenCalled();
  });
});
