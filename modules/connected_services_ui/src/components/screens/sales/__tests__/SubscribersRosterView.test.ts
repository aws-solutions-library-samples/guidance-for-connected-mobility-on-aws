// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * SubscribersRosterView — grouping logic and de-fabrication guard.
 *
 * Two things are worth asserting here and they are different in kind.
 *
 * 1. `groupSubscriptionsByConsumer` collapses subscription rows into one row per consumer.
 *    The property that is easy to get wrong is the VIN count: it must be a UNION across a
 *    consumer's subscriptions, not a sum of `vehicle_scope_count`, because two
 *    subscriptions to different products can cover the same VIN. A sum reports a fleet
 *    larger than it is, and it does so plausibly — the number just looks high.
 *
 * 2. The five fabricated organisations this screen used to ship are gone and must not
 *    come back. That is a source-level assertion because the failure it guards is someone
 *    re-adding a "demo texture" row to make a sparse screen look fuller, which is exactly
 *    how the screen got that way.
 *
 * Deliberately NOT tested here: the rendered table. Rendering it needs the subscriptions
 * client stubbed, and a stub cannot fail the way the real endpoint fails — the endpoint is
 * caller-scoped, so what it returns for an OEM operator versus a fleet-portal principal is
 * exactly the thing worth knowing and exactly what a stub decides for you. That check
 * belongs against the deployed API, not here.
 */

import { readFileSync } from "node:fs";
import { resolve, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import {
  describeLoadError,
  groupSubscriptionsByConsumer,
} from "../SubscribersRosterView";
import {
  SubscriptionsApiError,
  type SubscriptionRow,
} from "../../../../api/subscriptionsClient";

const SOURCE = readFileSync(
  resolve(dirname(fileURLToPath(import.meta.url)), "..", "SubscribersRosterView.tsx"),
  "utf8",
);

/**
 * Source with comments stripped.
 *
 * The absence assertions below MUST run against this, not against SOURCE. The screen's own
 * docstring documents what was removed — it names `STUB_SUBSCRIBERS` and the five invented
 * organisations, deliberately, so the next reader knows this screen was fabricated and
 * what that looked like. Asserting absence over raw source makes that history trip the
 * guard, i.e. the only way to pass would be to delete the explanation.
 *
 * Same shape as the trap in `~/.kiro/steering/public-mirror-publish.md`: a denylist
 * written in terms of the thing it forbids embeds that thing. Caught here by the guard
 * failing on first run against a correctly-rewritten file.
 */
const CODE = SOURCE.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");

/** Minimal SubscriptionRow factory — only the fields the grouping reads. */
function sub(over: Partial<SubscriptionRow> & Pick<SubscriptionRow, "consumer_id">): SubscriptionRow {
  return {
    subscription_id: "sub-1",
    product_id: "telemetry-hifi-v1",
    vehicle_scope: [],
    vehicle_scope_count: 0,
    state: "active",
    created_at: "2026-09-01T00:00:00Z",
    updated_at: "2026-09-01T00:00:00Z",
    ...over,
  };
}

describe("SubscribersRosterView — corpus sanity", () => {
  it("read a non-trivial source file", () => {
    expect(SOURCE.length).toBeGreaterThan(2000);
  });

  it("the grouping function is exported and callable", () => {
    expect(typeof groupSubscriptionsByConsumer).toBe("function");
    expect(groupSubscriptionsByConsumer([])).toEqual([]);
  });
});

describe("groupSubscriptionsByConsumer", () => {
  it("collapses several subscriptions from one consumer into a single row", () => {
    const rows = groupSubscriptionsByConsumer([
      sub({ consumer_id: "cms", subscription_id: "s1", product_id: "telemetry-hifi-v1" }),
      sub({ consumer_id: "cms", subscription_id: "s2", product_id: "diagnostics-v1" }),
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0].products).toEqual(["diagnostics-v1", "telemetry-hifi-v1"]);
  });

  it("counts VINs as a UNION across subscriptions, not a sum", () => {
    // Two products covering an overlapping VIN set: {A,B} and {B,C} = 3 distinct VINs.
    // Summing vehicle_scope_count would report 4.
    const rows = groupSubscriptionsByConsumer([
      sub({
        consumer_id: "cms",
        subscription_id: "s1",
        product_id: "telemetry-hifi-v1",
        vehicle_scope: ["VIN-A", "VIN-B"],
        vehicle_scope_count: 2,
      }),
      sub({
        consumer_id: "cms",
        subscription_id: "s2",
        product_id: "diagnostics-v1",
        vehicle_scope: ["VIN-B", "VIN-C"],
        vehicle_scope_count: 2,
      }),
    ]);
    expect(rows[0].enrolledVins).toBe(3);
  });

  it("keeps distinct consumers as separate rows, sorted by consumer id", () => {
    const rows = groupSubscriptionsByConsumer([
      sub({ consumer_id: "zeta-analytics" }),
      sub({ consumer_id: "cms" }),
    ]);
    expect(rows.map((r) => r.consumerId)).toEqual(["cms", "zeta-analytics"]);
  });

  it("gives no consumer a label or organisation the API does not carry", () => {
    // The CMS-alias heuristic (consumer ids containing "cms") was removed 2026-10-02:
    // real consumer ids are Cognito sub UUIDs, which it could never match, and the
    // label it produced hid the ID once the Consumer ID column was dropped.
    const [row] = groupSubscriptionsByConsumer([sub({ consumer_id: "meridian-cms-staging" })]);
    expect(Object.keys(row).sort()).toEqual(
      ["activeSince", "consumerId", "enrolledVins", "products", "states"],
    );
  });

  it("reports the EARLIEST created_at as activeSince", () => {
    const rows = groupSubscriptionsByConsumer([
      sub({ consumer_id: "cms", subscription_id: "s1", created_at: "2026-09-10T00:00:00Z" }),
      sub({ consumer_id: "cms", subscription_id: "s2", created_at: "2026-06-01T00:00:00Z" }),
    ]);
    expect(rows[0].activeSince).toBe("2026-06-01T00:00:00Z");
  });

  it("collapses duplicate states and preserves several when they differ", () => {
    const one = groupSubscriptionsByConsumer([
      sub({ consumer_id: "cms", subscription_id: "s1", state: "active" }),
      sub({ consumer_id: "cms", subscription_id: "s2", state: "active" }),
    ]);
    expect(one[0].states).toEqual(["active"]);

    const two = groupSubscriptionsByConsumer([
      sub({ consumer_id: "cms", subscription_id: "s1", state: "active" }),
      sub({ consumer_id: "cms", subscription_id: "s2", state: "suspended" }),
    ]);
    expect(two[0].states).toEqual(["active", "suspended"]);
  });
});

describe("SubscribersRosterView — no fabricated subscribers", () => {
  it("anti-vacuity: comment stripping leaves the code it should", () => {
    // If CODE were over-stripped, every absence assertion below would pass trivially.
    expect(CODE).toMatch(/const SubscribersRosterView/);
    expect(CODE).toMatch(/columnDefinitions/);
  });

  it("none of the five invented organisations remain in the code", () => {
    for (const name of [
      "Acme Fleet Analytics",
      "Northwind Insurance",
      "Trailhead Charging",
      "Meridian Research Institute",
      "Wayfarer Logistics",
    ]) {
      expect(
        CODE,
        `"${name}" was invented demo data. This screen reads the real subscriptions API; ` +
          "do not re-add rows to make a sparse roster look fuller."
      ).not.toContain(name);
    }
  });

  it("holds no hardcoded subscriber array", () => {
    expect(CODE).not.toMatch(/STUB_SUBSCRIBERS/);
    expect(
      CODE,
      "invented last_pull / quota_state columns were removed with the stub rows — the API " +
        "exposes neither, and a column with no source is a fabricated column"
    ).not.toMatch(/last_pull|quota_state/);
  });

  it("reads the real subscriptions client", () => {
    // Positive control for the two assertions above: proving the fabrications are absent
    // is worthless if the screen simply renders nothing.
    expect(CODE).toMatch(/fetchAllSubscriptions\(/);
  });

  it("does not read the caller-scoped, subscriber-only routes", () => {
    // issues/2026-10-02-cs-operator-screens-call-subscriber-only-routes/: this operator
    // screen read GET /subscriptions and GET /vehicles/available, which refuse every
    // operator (403) and show a dual-group user only their own rows.
    expect(CODE).not.toMatch(/fetchMySubscriptions/);
    expect(CODE).not.toMatch(/fetchAvailableVehicles/);
  });

  it("distinguishes an unconfigured API from an empty roster", () => {
    // Reporting 0 subscribers when the endpoint is absent is the failure mode worth
    // guarding: it reads as a fact about the platform rather than about the config.
    expect(CODE).toMatch(/unavailable/);
    expect(
      CODE,
      "a null response from either endpoint means the API is not configured and must not " +
        "be rendered as zero"
    ).toMatch(/=== null/);
  });

  it("carries no per-subscriber availability counts", () => {
    // "Available to enroll" and "VINs produced" came from GET /vehicles/available, which
    // is scoped to one subscriber's custom:customerIds claim. On a platform-wide roster
    // they would be numbers about nobody in particular.
    expect(CODE).not.toMatch(/availableTotal|producedTotal|candidates_total/);
  });

});


describe("SubscribersRosterView — load error text", () => {
  it("a gateway-written 403 says the route may not be deployed, whatever its text", () => {
    for (const text of [
      "Missing Authentication Token",
      "Invalid key=value pair (missing equal-sign) in Authorization header",
      "Authorization header requires 'Credential' parameter.",
    ]) {
      const msg = describeLoadError(
        new SubscriptionsApiError("/admin/subscriptions", 403, "Forbidden", text, "gateway"),
      );
      expect(msg).toContain("route is not deployed yet");
      expect(msg).toContain("HTTP 403");
    }
  });

  it("a handler 403 says refused and does not blame the account's group", () => {
    // Every portal session already holds connected-services (the route guard requires
    // it), so a message telling the user to join that group would misdirect them.
    const text = describeLoadError(
      new SubscriptionsApiError("/admin/subscriptions", 403, "Forbidden", "Forbidden", "handler"),
    );
    expect(text).toBe("The subscriptions API refused the subscriber list (HTTP 403).");
    expect(text).not.toContain("group");
  });

  it("any other failure keeps its raw message", () => {
    expect(
      describeLoadError(new SubscriptionsApiError("/admin/subscriptions", 500, "Error")),
    ).toBe("subscriptions API /admin/subscriptions returned 500 Error");
    expect(describeLoadError(new TypeError("Failed to fetch"))).toBe("Failed to fetch");
  });
});
