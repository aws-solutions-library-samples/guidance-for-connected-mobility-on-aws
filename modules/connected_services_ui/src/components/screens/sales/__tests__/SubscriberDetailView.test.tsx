// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * SubscriberDetailView — real data for the subscriber in the route, nothing invented.
 *
 * Issue: issues/2026-10-02-cs-sales-screen-honesty/. The page was a stub that rendered
 * one invented subscriber (organisation, contact, quota, consumption, VINs) for every
 * ID. It now shows only what `GET /admin/subscriptions` carries for that ID.
 */

import { readFileSync } from "node:fs";
import path from "node:path";

import { cleanup, render, screen, within } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { STORAGE_KEY_ID_TOKEN } from "../../../../auth";
import SubscriberDetailView, { summarizeSubscriber } from "../SubscriberDetailView";

const BASE = "https://subscriptions.example.invalid";
const ME = "8881b350-c091-70b1-91cb-723800c7f615";
const OTHER = "58718310-20a1-7036-d2a2-4cfc36b3ebaf";

function sub(id: string, consumer: string, product: string, vins: string[], created: string) {
  return {
    subscription_id: id,
    consumer_id: consumer,
    product_id: product,
    vehicle_scope: vins,
    vehicle_scope_count: vins.length,
    state: "active",
    created_at: created,
    updated_at: created,
  };
}

const BODY = {
  subscriptions: [
    sub("01HSUBAAAAAAAAAAAAAAAAAAAA", ME, "telemetry-hifi-v1", ["MRDN0000000000001", "MRDN0000000000002"], "2026-09-20T10:15:00+00:00"),
    sub("01HSUBBBBBBBBBBBBBBBBBBBBB", ME, "charging-v1", ["MRDN0000000000002"], "2026-09-25T08:00:00+00:00"),
    sub("01HSUBCCCCCCCCCCCCCCCCCCCC", OTHER, "diagnostics-v1", ["MRDN0000000000099"], "2026-09-01T00:00:00+00:00"),
  ],
  count: 3,
  truncated: false,
};

function stubFetch(status: number, body: unknown) {
  const f = vi.fn(async (_url: string) => {
    void _url;
    return {
      ok: status >= 200 && status < 300,
      status,
      statusText: status === 403 ? "Forbidden" : "OK",
      json: async () => body,
    };
  });
  vi.stubGlobal("fetch", f);
  return f;
}

/** Value text of the KeyValuePairs item labelled `label`. */
function kv(label: string): string {
  const dt = [...document.querySelectorAll("dt")].find((d) => (d.textContent ?? "").trim() === label);
  if (!dt) throw new Error(`no key-value item labelled ${label}`);
  let dd = dt.nextElementSibling;
  while (dd && dd.tagName !== "DD") dd = dd.nextElementSibling;
  if (!dd) throw new Error(`no value for ${label}`);
  return (dd.textContent ?? "").trim();
}

function renderDetail(id: string) {
  return render(
    <MemoryRouter initialEntries={[`/sales/subscribers/${id}`]}>
      <Routes>
        <Route path="/sales/subscribers/:consumerId" element={<SubscriberDetailView />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  window.runtimeConfig = {
    cognitoUserPoolId: "<pool-id>",
    cognitoClientId: "testclientid00000001",
    cognitoDomain: "portal.example.invalid",
    connectedServicesApiEndpoint: "https://api.example.invalid",
    subscriptionsApiEndpoint: BASE,
    callbackOrigin: "https://connected-services.example.invalid",
  } as typeof window.runtimeConfig;
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, "ID.TOKEN.signed-in-session");
});

afterEach(() => {
  cleanup();
  sessionStorage.clear();
  delete window.runtimeConfig;
  vi.unstubAllGlobals();
});

describe("SubscriberDetailView — real subscriber", () => {
  it("reads GET /admin/subscriptions and shows only this subscriber's rows", async () => {
    const f = stubFetch(200, BODY);
    renderDetail(ME);

    const subs = await screen.findByTestId("subscriber-detail-subscriptions-table");
    expect(f.mock.calls[0][0]).toBe(`${BASE}/admin/subscriptions`);
    expect(within(subs).getByText("telemetry-hifi-v1")).toBeTruthy();
    expect(within(subs).getByText("charging-v1")).toBeTruthy();
    // The other subscriber's subscription and VIN never appear.
    expect(screen.queryByText("diagnostics-v1")).toBeNull();
    expect(screen.queryByText("MRDN0000000000099")).toBeNull();
  });

  it("carries the values moved off the roster: full ID, subscription count, dates", async () => {
    stubFetch(200, BODY);
    renderDetail(ME);
    await screen.findByTestId("subscriber-detail-subscriptions-table");

    expect(screen.getByText(ME)).toBeTruthy(); // full subscriber ID, with copy
    expect(kv("Subscriptions")).toBe("2");
    // VINs: a union, so MRDN…002 in both subscriptions counts once → 2, not 3.
    expect(kv("VINs enrolled")).toBe("2");
    expect(kv("First subscribed")).toBe("2026-09-20");
    expect(kv("Products")).toBe("charging-v1, telemetry-hifi-v1");
    // Created and Updated, formatted (equal in this fixture, so two cells).
    expect(screen.getAllByText("2026-09-25 08:00 UTC")).toHaveLength(2);
    expect(document.body.textContent ?? "").not.toContain("2026-09-25T08:00:00");
  });

  it("lists each VIN once, with every product covering it", async () => {
    stubFetch(200, BODY);
    renderDetail(ME);
    const scope = await screen.findByTestId("subscriber-detail-scope-table");
    expect(within(scope).getAllByText("MRDN0000000000002")).toHaveLength(1);
    expect(within(scope).getAllByText("MRDN0000000000001")).toHaveLength(1);
    expect(within(scope).getByText("charging-v1, telemetry-hifi-v1")).toBeTruthy();
  });

  it("the scope table's count equals VINs enrolled (one row per distinct VIN)", async () => {
    stubFetch(200, BODY);
    renderDetail(ME);
    const scope = await screen.findByTestId("subscriber-detail-scope-table");
    // MRDN…002 is in both subscriptions; counting (VIN, subscription) pairs would say 3.
    expect(kv("VINs enrolled")).toBe("2");
    expect(within(scope).getByText("(2)")).toBeTruthy();
    expect(within(scope).queryByText("(3)")).toBeNull();
  });

  it("no endpoint configured says so, and does not claim the subscriber has nothing", async () => {
    window.runtimeConfig = { ...window.runtimeConfig!, subscriptionsApiEndpoint: "" };
    const f = stubFetch(200, BODY);
    renderDetail(ME);
    expect(await screen.findByText("Subscriptions API not configured")).toBeTruthy();
    expect(screen.queryByTestId("subscriber-detail-not-found")).toBeNull();
    expect(f).not.toHaveBeenCalled();
  });

  it("a truncated list shows the alert and marks every count as a lower bound", async () => {
    stubFetch(200, { ...BODY, truncated: true });
    renderDetail(ME);
    expect(await screen.findByTestId("subscriber-detail-truncated")).toBeTruthy();
    expect(kv("Subscriptions")).toBe("≥2");
    expect(kv("VINs enrolled")).toBe("≥2");
    expect(within(screen.getByTestId("subscriber-detail-subscriptions-table")).getByText("(≥2)")).toBeTruthy();
    expect(within(screen.getByTestId("subscriber-detail-scope-table")).getByText("(≥2)")).toBeTruthy();
  });

  it("not found in a truncated list says it may exist beyond the row limit", async () => {
    stubFetch(200, { ...BODY, truncated: true });
    renderDetail("00000000-0000-0000-0000-000000000000");
    const alert = await screen.findByTestId("subscriber-detail-not-found");
    expect(alert.textContent ?? "").toMatch(/truncated, so it may exist beyond the row limit/);
  });

  it("not found in a complete list carries no truncation qualifier", async () => {
    stubFetch(200, BODY);
    renderDetail("00000000-0000-0000-0000-000000000000");
    const alert = await screen.findByTestId("subscriber-detail-not-found");
    expect(alert.textContent ?? "").not.toMatch(/truncated/);
  });

  it("with 30 VINs the scope count still equals VINs enrolled while the page shows 25", async () => {
    const vins = Array.from({ length: 30 }, (_, i) => `MRDN00000000001${String(i).padStart(2, "0")}`);
    stubFetch(200, {
      subscriptions: [sub("01HSUBDDDDDDDDDDDDDDDDDDDD", ME, "telemetry-hifi-v1", vins, "2026-09-20T10:15:00+00:00")],
      count: 1,
      truncated: false,
    });
    renderDetail(ME);
    const scope = await screen.findByTestId("subscriber-detail-scope-table");
    expect(kv("VINs enrolled")).toBe("30");
    expect(within(scope).getByText("(30)")).toBeTruthy();
    expect(within(scope).getAllByText(/^MRDN00000000001\d\d$/)).toHaveLength(25);
  });

  it("State shows each subscription's real state, not a constant", async () => {
    stubFetch(200, {
      subscriptions: [{ ...BODY.subscriptions[0], state: "suspended" }],
      count: 1,
      truncated: false,
    });
    renderDetail(ME);
    await screen.findByTestId("subscriber-detail-subscriptions-table");
    expect(kv("State")).toBe("suspended");
  });

  it("a complete list carries no lower-bound marker", async () => {
    stubFetch(200, BODY);
    renderDetail(ME);
    await screen.findByTestId("subscriber-detail-subscriptions-table");
    expect(screen.queryByTestId("subscriber-detail-truncated")).toBeNull();
    expect(document.body.textContent ?? "").not.toContain("≥");
  });

  it("an ID with no subscriptions says so instead of inventing a subscriber", async () => {
    stubFetch(200, BODY);
    renderDetail("00000000-0000-0000-0000-000000000000");
    expect(await screen.findByTestId("subscriber-detail-not-found")).toBeTruthy();
    expect(screen.queryByTestId("subscriber-detail-subscriptions-table")).toBeNull();
  });

  it("a gateway 403 reaches the error alert", async () => {
    stubFetch(403, { message: "Invalid key=value pair (missing equal-sign) in Authorization header" });
    renderDetail(ME);
    expect(await screen.findByText("Could not load this subscriber")).toBeTruthy();
    expect(screen.getByText(/subscriber-list route is not deployed yet/)).toBeTruthy();
  });
});

describe("SubscriberDetailView — shows exactly the API's fields", () => {
  // Allowlist: a new label or column fails here until someone adds it on purpose,
  // with a source in GET /admin/subscriptions.
  it("renders only these key-value labels and column headers", async () => {
    stubFetch(200, BODY);
    renderDetail(ME);
    await screen.findByTestId("subscriber-detail-scope-table");

    const labels = [...document.querySelectorAll("dt")].map((d) => (d.textContent ?? "").trim());
    expect(labels).toEqual([
      "Subscriber ID",
      "Products",
      "Subscriptions",
      "VINs enrolled",
      "First subscribed",
      "State",
    ]);
    // Section headers too, so a new section with invented content also fails here.
    const sections = [...document.querySelectorAll("h2")].map((h) =>
      (h.textContent ?? "").replace(/\s*\(.*\)\s*$/, "").trim(),
    );
    expect(sections).toEqual(["Subscriber", "Subscriptions", "Vehicles in scope"]);
    const headersOf = (testid: string) =>
      within(screen.getByTestId(testid))
        .getAllByRole("columnheader")
        .map((h) => (h.textContent ?? "").trim());
    expect(headersOf("subscriber-detail-subscriptions-table")).toEqual([
      "Subscription",
      "Product",
      "State",
      "VINs",
      "Created",
      "Updated",
    ]);
    expect(headersOf("subscriber-detail-scope-table")).toEqual(["VIN", "Products", "Subscriptions"]);
  });
});

describe("SubscriberDetailView — no invented content", () => {
  const SOURCE = readFileSync(path.resolve(__dirname, "..", "SubscriberDetailView.tsx"), "utf8");
  // Comments stripped: the docstring describes what was removed, on purpose.
  const CODE = SOURCE.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");

  it("anti-vacuity: the code survived comment stripping", () => {
    expect(CODE).toMatch(/fetchAllSubscriptions\(/);
    expect(CODE).toMatch(/columnDefinitions/);
  });

  it("holds no stub data or fabricated fields", () => {
    for (const forbidden of [
      "STUB_",
      "Northwind",
      "northwind",
      "quota",
      "monthly_",
      "contact_email",
      "Consumption",
      "1FA6P8",
    ]) {
      expect(CODE, `"${forbidden}" belongs to the removed stub`).not.toContain(forbidden);
    }
  });
});

describe("summarizeSubscriber", () => {
  it("unions VINs across subscriptions and takes the earliest creation", () => {
    const mine = BODY.subscriptions.filter((s) => s.consumer_id === ME);
    const out = summarizeSubscriber(mine);
    expect(out.enrolledVins).toBe(2);
    expect(out.activeSince).toBe("2026-09-20T10:15:00+00:00");
    expect(out.scope).toHaveLength(2);
    expect(out.scope.map((r) => r.vin)).toEqual(["MRDN0000000000001", "MRDN0000000000002"]);
  });
});
