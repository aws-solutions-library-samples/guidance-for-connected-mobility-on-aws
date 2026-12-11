// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * SubscribersRosterView — rendered behaviour.
 *
 * Issue: issues/2026-10-02-cs-operator-screens-call-subscriber-only-routes/.
 *
 * The sibling `SubscribersRosterView.test.ts` checks source and pure functions. This
 * file renders the screen against a stubbed fetch to pin what the operator sees:
 *
 * - a truncated server response marks every count as a lower bound and says why;
 * - a complete response shows exact counts with no `≥`;
 * - each 403 cause (route not deployed vs handler refusal) reaches the error alert
 *   with its own text, rather than a message that blames the account's group.
 */

import { readFileSync } from "node:fs";
import path from "node:path";

import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { STORAGE_KEY_ID_TOKEN } from "../../../../auth";
import { getPageConfig } from "../../../commons/pageConfig";
import SubscribersRosterView from "../SubscribersRosterView";

const BASE = "https://subscriptions.example.invalid";

function sub(id: string, consumer: string, vins: string[]) {
  return {
    subscription_id: id,
    consumer_id: consumer,
    product_id: "telemetry-hifi-v1",
    vehicle_scope: vins,
    vehicle_scope_count: vins.length,
    state: "active",
    created_at: "2026-09-20T00:00:00+00:00",
    updated_at: "2026-09-20T00:00:00+00:00",
  };
}

function stubFetch(status: number, body: unknown): ReturnType<typeof vi.fn> {
  const f = vi.fn(async () => ({
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 403 ? "Forbidden" : "OK",
    json: async () => body,
  }));
  vi.stubGlobal("fetch", f);
  return f;
}

function renderRoster(entry = "/sales/subscribers") {
  const DetailProbe: React.FC = () => (
    <div data-testid="detail-probe">{useParams<{ consumerId: string }>().consumerId}</div>
  );
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route path="/sales/subscribers" element={<SubscribersRosterView />} />
        <Route path="/sales/subscribers/:consumerId" element={<DetailProbe />} />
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
  // A signed-in session: the request carries `Authorization: Bearer <idToken>`, as
  // every real portal request does. That matters for the gateway 403 below, whose body
  // text depends on whether a header was sent.
  sessionStorage.setItem(STORAGE_KEY_ID_TOKEN, "ID.TOKEN.signed-in-session");
});

afterEach(() => {
  cleanup();
  sessionStorage.clear();
  delete window.runtimeConfig;
  vi.unstubAllGlobals();
});

describe("SubscribersRosterView — data source", () => {
  it("reads GET /admin/subscriptions", async () => {
    const f = stubFetch(200, { subscriptions: [], count: 0, truncated: false });
    renderRoster();
    await screen.findByText("No subscribers");
    expect(f).toHaveBeenCalledTimes(1);
    expect(f.mock.calls[0][0]).toBe(`${BASE}/admin/subscriptions`);
  });
});

describe("SubscribersRosterView — truncation", () => {
  it("a truncated response marks every count as a lower bound and says so", async () => {
    stubFetch(200, {
      subscriptions: [sub("s1", "c1", ["V1", "V2"]), sub("s2", "c2", ["V2"])],
      count: 2,
      truncated: true,
    });
    renderRoster();

    expect(await screen.findByText("Subscription list is truncated")).toBeTruthy();
    // Subscribers 2, Subscriptions 2, VINs enrolled 2 (V1 ∪ V2) — each as "≥2".
    expect(screen.getAllByText("≥2")).toHaveLength(3);
  });

  it("a complete response shows exact counts with no lower-bound marker", async () => {
    stubFetch(200, {
      subscriptions: [sub("s1", "c1", ["V1", "V2", "V3"])],
      count: 1,
      truncated: false,
    });
    renderRoster();

    // Subscriber row rendered → load finished.
    const table = await screen.findByTestId("subscribers-roster-table");
    await within(table).findAllByText("c1");
    expect(screen.queryByText("Subscription list is truncated")).toBeNull();
    expect(screen.queryByText(/≥/)).toBeNull();
    // VINs enrolled: the KPI and the row's column both read an exact "3".
    expect(screen.getAllByText("3")).toHaveLength(2);
  });
});

describe("SubscribersRosterView — 403 causes reach the alert", () => {
  it("API Gateway's 403 for a missing route says the route may not be deployed", async () => {
    // The body staging returned on 2026-10-02 for GET /admin/subscriptions (route not
    // yet deployed) with a real-shaped Bearer token. Without a header it would say
    // "Missing Authentication Token" instead, which is why the screen keys on the
    // body's FIELD, not its text.
    const f = stubFetch(403, {
      message:
        "Invalid key=value pair (missing equal-sign) in Authorization header " +
        "(hashed with SHA-256 and encoded with Base64): 'abc='.",
    });
    renderRoster();
    expect(await screen.findByText("Could not load subscriptions")).toBeTruthy();
    expect(screen.getByText(/subscriber-list route is not deployed yet/)).toBeTruthy();
    const headers = (f.mock.calls[0][1] as RequestInit).headers as Record<string, string>;
    expect(headers.Authorization).toBe("Bearer ID.TOKEN.signed-in-session");
  });

  it("the no-header gateway body gets the same message", async () => {
    stubFetch(403, { message: "Missing Authentication Token" });
    renderRoster();
    expect(await screen.findByText(/subscriber-list route is not deployed yet/)).toBeTruthy();
  });

  it("a handler refusal says refused, and does not blame the account's group", async () => {
    stubFetch(403, { error: "Forbidden" });
    renderRoster();
    expect(
      await screen.findByText("The subscriptions API refused the subscriber list (HTTP 403)."),
    ).toBeTruthy();
    expect(screen.queryByText(/connected-services group/)).toBeNull();
  });
});


// ── Table fits the page: one short ID, low-value columns on the detail page ────
//
// issues/2026-10-02-cs-sales-screen-honesty/: the table scrolled sideways at 1440 px
// and showed the 36-character subscriber ID twice (link + Consumer ID column), next to
// an Organization column that is "—" for every real subscriber.

const UUID_ID = "8881b350-c091-70b1-91cb-723800c7f615";

describe("SubscribersRosterView — table shape", () => {
  async function renderOne() {
    stubFetch(200, {
      subscriptions: [sub("SUB-1", UUID_ID, ["V1", "V2"])],
      count: 1,
      truncated: false,
    });
    renderRoster();
    return screen.findByTestId("subscribers-roster-table");
  }

  it("has exactly the six fitted columns, none of the moved ones", async () => {
    const table = await renderOne();
    await within(table).findByText("View details");
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((h) => (h.textContent ?? "").trim());
    expect(headers).toEqual([
      "Subscriber",
      "Products",
      "VINs enrolled",
      "State",
      "First subscribed",
      "Actions",
    ]);
  });

  it("shows the subscriber ID once, short, with the full value reachable", async () => {
    const table = await renderOne();
    await within(table).findByText("View details");

    // Short form is visible; the full 36-char ID is not rendered as text anywhere.
    expect(within(table).getByText("8881b350…")).toBeTruthy();
    expect(within(table).queryByText(UUID_ID)).toBeNull();
    expect(table.textContent ?? "").not.toContain(UUID_ID);

    // Full value reachable: hover title, copy button, and the detail link.
    expect(within(table).getByTestId("subscribers-roster-short-id").getAttribute("title")).toBe(UUID_ID);
    expect(within(table).getByRole("button", { name: `Copy subscriber ID ${UUID_ID}` })).toBeTruthy();
    // Both row links open the detail page for the FULL ID; a short-ID target would
    // land on "No subscriptions for this subscriber".
    const detailHref = `/sales/subscribers/${UUID_ID}`;
    expect(within(table).getByText("8881b350…").closest("a")?.getAttribute("href")).toBe(detailHref);
    expect(within(table).getByText("View details").closest("a")?.getAttribute("href")).toBe(detailHref);
  });

  it("clicking the short ID opens the detail page for the full ID", async () => {
    // The href alone is not the navigation: Cloudscape's onFollow calls navigate()
    // separately, so the click itself must land on the full-ID route.
    const table = await renderOne();
    fireEvent.click(await within(table).findByText("8881b350…"));
    expect((await screen.findByTestId("detail-probe")).textContent).toBe(UUID_ID);
  });

  it("clicking View details opens the detail page for the full ID", async () => {
    const table = await renderOne();
    fireEvent.click(await within(table).findByText("View details"));
    expect((await screen.findByTestId("detail-probe")).textContent).toBe(UUID_ID);
  });

  it("the copy button copies the full ID, not the short one", async () => {
    const original = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    try {
      const table = await renderOne();
      await within(table).findByText("View details");
      within(table).getByRole("button", { name: `Copy subscriber ID ${UUID_ID}` }).click();
      await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith(UUID_ID));
    } finally {
      if (original) Object.defineProperty(navigator, "clipboard", original);
      else delete (navigator as { clipboard?: unknown }).clipboard;
    }
  });

  it("wraps cells, so fit does not depend on how many products a subscriber holds", () => {
    // jsdom cannot measure layout. The 1440 px fit is measured in a real browser with a
    // three-product subscriber (see the issue summary); this pins the setting it relies on.
    const src = readFileSync(path.resolve(__dirname, "..", "SubscribersRosterView.tsx"), "utf8")
      // Comments stripped, so a commented-out prop cannot satisfy the check.
      .replace(/\/\*[\s\S]*?\*\//g, "")
      .replace(/^\s*\/\/.*$/gm, "");
    const open = src.indexOf('data-testid="subscribers-roster-table"');
    const close = src.indexOf('loadingText="Loading subscribers"', open);
    expect(open).toBeGreaterThan(0);
    expect(close).toBeGreaterThan(open);
    expect(src.slice(open, close)).toMatch(/wrapLines=\{true\}/);
  });

  it("formats First subscribed as a date, never the raw timestamp", async () => {
    const table = await renderOne();
    expect(await within(table).findByText("2026-09-20")).toBeTruthy();
    expect(table.textContent ?? "").not.toContain("2026-09-20T00:00:00");
  });
});

describe("Subscribers subtitles", () => {
  // Pinned exactly, so any new promise fails here until someone checks the page shows it.
  it("the roster subtitle is exactly what the page shows", () => {
    expect(getPageConfig("/sales/subscribers").description).toBe(
      "Every subscriber holding a subscription on this platform, with the products they hold and their enrolled VINs",
    );
  });

  it("the detail subtitle is exactly what the page shows", () => {
    const { title, description } = getPageConfig(`/sales/subscribers/${UUID_ID}`);
    expect(title).toBe("Subscriber detail");
    expect(description).toBe("One subscriber's subscriptions and the vehicles in their scope");
  });
});


// ── Empty states and filters ──────────────────────────────────────────────────
//
// Cycle-2 review W1: when a filter hid every row, the table said "No one subscribes to a
// data product on this platform yet" while the cards above counted subscribers.

describe("SubscribersRosterView — empty states", () => {
  const ONE = { subscriptions: [sub("SUB-1", UUID_ID, ["V1"])], count: 1, truncated: false };

  it("a product filter that matches nobody says no MATCH, not no subscribers", async () => {
    stubFetch(200, ONE);
    renderRoster("/sales/subscribers?product_id=charging-sessions-v1");
    const empty = await screen.findByTestId("subscribers-roster-empty");
    expect(within(empty).getByText("No matching subscribers")).toBeTruthy();
    expect(screen.queryByText(/No one holds a subscription/)).toBeNull();
    expect(empty.textContent ?? "").not.toMatch(/no one/i);
    expect(screen.getByText("Subscribers holding: charging-sessions-v1")).toBeTruthy();
  });

  it("a text filter that matches nobody says no match", async () => {
    stubFetch(200, ONE);
    renderRoster();
    const table = await screen.findByTestId("subscribers-roster-table");
    await within(table).findByText("View details");
    fireEvent.change(within(table).getByRole("searchbox"), { target: { value: "zzz-no-match" } });
    expect(await within(table).findByText("No matching subscribers")).toBeTruthy();
    expect(screen.queryByText(/No one holds a subscription/)).toBeNull();
    expect(screen.getByTestId("subscribers-roster-empty").textContent ?? "").not.toMatch(/no one/i);
  });

  it("a platform with no subscriptions says so", async () => {
    stubFetch(200, { subscriptions: [], count: 0, truncated: false });
    renderRoster();
    expect(await screen.findByText("No one holds a subscription on this platform yet.")).toBeTruthy();
    expect(screen.queryByText("No matching subscribers")).toBeNull();
  });

  it("a truncated list marks the table counter as a lower bound too", async () => {
    stubFetch(200, { ...ONE, truncated: true });
    renderRoster();
    const table = await screen.findByTestId("subscribers-roster-table");
    await within(table).findByText("View details");
    expect(within(table).getByText("(≥1)")).toBeTruthy();
  });
});
