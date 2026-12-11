// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * DataProductsView tests — T6.3
 *
 * ## What this file covers
 *
 * 1. Settle marker present.
 * 2. Data products table renders.
 * 3. Consent & Privacy cross-link present.
 * 4. TableNoMatchState shown when text filter matches nothing.
 * 5. Not-configured state: empty slot shows the not-configured message.
 * 6. Live catalog: renders products from the API contract fixture.
 * 7. Catalog source states: live, not-configured, and unavailable are distinct.
 * 8. KPIs from the catalog and the operator roster; a missing source reads "—", never 0.
 * 9. Rows show labels (status badge, data category labels), never raw codes, and the
 *    vehicles in each product's active subscriptions (dp1 display fixes, item 5).
 */

import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { getPageConfig } from "../../../commons/pageConfig";
import DataProductsView, {
  categoryLabels,
  countActive,
  countExplicitConsent,
  DATA_PRODUCTS_TABLE_DESCRIPTION,
  NOT_CONFIGURED_EMPTY_TEXT,
  projectCatalogEntryToRow,
  ROSTER_TRUNCATED_CAPTION,
  ROSTER_UNAVAILABLE_CAPTION,
  rosterFigures,
} from "../DataProductsView";
import productsContract from "../../../../api/__fixtures__/products-contract.json";

afterEach(() => {
  cleanup();
  delete window.runtimeConfig;
  vi.unstubAllGlobals();
});

// ── Render helper ─────────────────────────────────────────────────────────────

function renderDataProducts() {
  return render(
    <MemoryRouter initialEntries={["/sales/data-products"]}>
      <Routes>
        <Route path="/sales/data-products" element={<DataProductsView />} />
        <Route
          path="/compliance/consent"
          element={<div data-testid="consent-page" />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

// ── 1. Settle marker ──────────────────────────────────────────────────────────

describe("settle marker", () => {
  it("renders the screen settleMarker", () => {
    renderDataProducts();
    const marker = screen.getByTestId("data-products-settle-marker");
    expect(marker).toBeTruthy();
    expect(marker.textContent).toContain("cs-settle-data-products-partner-feed-table");
  });
});

// ── 2. Data products table renders ────────────────────────────────────────────

describe("data products table", () => {
  it("renders the table element", () => {
    renderDataProducts();
    expect(screen.getByTestId("data-products-table")).toBeTruthy();
  });
});

// ── 3. Consent & Privacy cross-link ──────────────────────────────────────────

describe("Consent & Privacy cross-link", () => {
  it("renders a link to /compliance/consent", () => {
    renderDataProducts();
    const link = screen.getByTestId("consent-privacy-cross-link");
    expect(link).toBeTruthy();
    expect(link.getAttribute("href")).toBe("/compliance/consent");
  });
});

// ── 4. TableNoMatchState ──────────────────────────────────────────────────────

describe("table no-match state", () => {
  it("shows 'No matches' when text filter matches nothing on the live path", async () => {
    configureEndpoint();
    stubFetch(200, CONTRACT_CATALOG);
    const user = userEvent.setup();
    renderDataProducts();
    // Wait for the live catalog to load.
    await screen.findByText("Live catalog");
    const table = screen.getByTestId("data-products-table");
    const filterInput = within(table).getByRole("searchbox");
    await user.type(filterInput, "zzz_no_match_xyzzy");
    expect(screen.getByText("No matches")).toBeTruthy();
  });
});

// ── 5. Not-configured state ───────────────────────────────────────────────────

describe("not-configured state", () => {
  it("shows 'Not configured' badge when no endpoint is set", async () => {
    renderDataProducts();
    expect(await screen.findByText("Not configured")).toBeTruthy();
  });

  it("shows the not-configured empty message in the table empty slot", async () => {
    renderDataProducts();
    await screen.findByText("Not configured");
    const empty = screen.getByTestId("data-products-not-configured-empty");
    expect(empty.textContent).toContain(NOT_CONFIGURED_EMPTY_TEXT);
  });

  it("does not render any product rows in the not-configured state", async () => {
    renderDataProducts();
    await screen.findByText("Not configured");
    // The not-configured empty slot should appear, not product rows.
    expect(screen.getByTestId("data-products-not-configured-empty")).toBeTruthy();
    // No link to any product detail should appear.
    expect(screen.queryByTestId(/^product-detail-/)).toBeNull();
  });
});

// ── 6. Live catalog path ──────────────────────────────────────────────────────

const CONTRACT_CATALOG = {
  catalog_version: productsContract.products.body.catalog_version,
  products: productsContract.products.body.products,
};

describe("live catalog path", () => {
  it("renders all products from the API contract fixture", async () => {
    configureEndpoint();
    stubFetch(200, CONTRACT_CATALOG);
    renderDataProducts();
    expect(await screen.findByText("Live catalog")).toBeTruthy();
    // Check that at least the first product's name is shown.
    const firstName = CONTRACT_CATALOG.products[0].name;
    expect(await screen.findByText(firstName)).toBeTruthy();
  });

  it("shows all contract products in the table", async () => {
    configureEndpoint();
    stubFetch(200, CONTRACT_CATALOG);
    renderDataProducts();
    await screen.findByText("Live catalog");
    const table = screen.getByTestId("data-products-table");
    for (const product of CONTRACT_CATALOG.products) {
      expect(await within(table).findByText(product.name)).toBeTruthy();
    }
  });
});

// ── 7. Catalog source: live, not configured, and unavailable are distinct ─────
//
// issues/2026-10-02-cs-operator-screens-call-subscriber-only-routes/: a configured
// catalog that answered 403 rendered sample rows under "Fixture (subscriptions API
// not configured)", so a refusal read as missing setup and invented products read
// as the platform's catalog.

function configureEndpoint(): void {
  window.runtimeConfig = {
    cognitoUserPoolId: "<pool-id>",
    cognitoClientId: "testclientid00000001",
    cognitoDomain: "portal.example.invalid",
    connectedServicesApiEndpoint: "https://api.example.invalid",
    subscriptionsApiEndpoint: "https://subscriptions.example.invalid",
    callbackOrigin: "https://connected-services.example.invalid",
  } as typeof window.runtimeConfig;
}

const EMPTY_ROSTER = { subscriptions: [], count: 0, truncated: false };

function response(status: number, body: unknown) {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 403 ? "Forbidden" : status === 200 ? "OK" : "Error",
    json: async () => body,
    text: async () => JSON.stringify(body),
    headers: new Headers({ "content-type": "application/json" }),
  };
}

/** `GET /products` answers (status, body); `GET /admin/subscriptions` answers the roster. */
function stubFetch(
  status: number,
  body: unknown = {},
  roster: { status: number; body: unknown } = { status: 200, body: EMPTY_ROSTER },
): void {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      String(url).includes("/admin/subscriptions")
        ? response(roster.status, roster.body)
        : response(status, body),
    ),
  );
}

describe("catalog source states", () => {
  it("a 403 from a configured endpoint reads as unavailable, not 'Not configured'", async () => {
    configureEndpoint();
    stubFetch(403);
    renderDataProducts();

    const badge = await screen.findByText("Catalog unavailable (HTTP 403)");
    expect(badge).toBeTruthy();
    expect(screen.getByTestId("data-products-unavailable-alert")).toBeTruthy();
    expect(screen.queryByText("Not configured")).toBeNull();
    expect(screen.queryByTestId("data-products-not-configured-empty")).toBeNull();
  });

  it("a 500 says unavailable with its status, not 'Not configured'", async () => {
    configureEndpoint();
    stubFetch(500);
    renderDataProducts();
    expect(await screen.findByText("Catalog unavailable (HTTP 500)")).toBeTruthy();
    expect(screen.queryByText("Not configured")).toBeNull();
  });

  it("KPIs show em dashes, not zeroes, when the catalog is unavailable", async () => {
    configureEndpoint();
    stubFetch(403);
    renderDataProducts();
    await screen.findByText("Catalog unavailable (HTTP 403)");
    for (const label of KPI_LABELS) expect(kpiValue(label)).toBe("—");
  });

  it("a configured endpoint shows no rows while the catalog loads", async () => {
    configureEndpoint();
    // Never resolves: the screen stays in its loading state for the assertion.
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    renderDataProducts();
    expect(await screen.findByText("Loading…")).toBeTruthy();
    // No claim about the catalog's contents before it has answered.
    for (const label of KPI_LABELS) expect(kpiValue(label)).toBe("—");
  });

  it("a 200 shows the live catalog", async () => {
    configureEndpoint();
    stubFetch(200, {
      catalog_version: "1",
      products: [
        {
          product_id: "telemetry-hifi-v1",
          name: "Vehicle Telemetry (high-fidelity)",
          schema_version: "1.0.0",
          data_category: "vehicle_telemetry",
          delivery_profile: { frequency: "high", fidelity: "high" },
        },
      ],
    });
    renderDataProducts();
    expect(await screen.findByText("Live catalog")).toBeTruthy();
    await waitFor(() =>
      expect(screen.queryByText("Not configured")).toBeNull(),
    );
  });
});


// ── 8. KPIs: catalog and roster figures; a missing source reads "—" ────────────
//
// issues/2026-10-02-cs-sales-screen-honesty/: figures without a source read 0 or a
// stamped status. Each KPI now has a real source and reads "—" when it is missing.

const KPI_LABELS = ["Active products", "Active subscriptions", "Vehicles in scope", "Need explicit consent"];

/** The KPI value element: an h1 on main, `[data-kpi-value]` on the private branch's KpiCard. */
const KPI_VALUE = "h1, [data-kpi-value]";

function kpiCard(label: string): HTMLElement {
  let el: HTMLElement | null = screen.getByText(label);
  while (el && !el.querySelector(KPI_VALUE)) el = el.parentElement;
  if (!el) throw new Error(`no KPI card found for ${label}`);
  return el;
}

function kpiValue(label: string): string {
  return kpiCard(label).querySelector(KPI_VALUE)!.textContent ?? "";
}

const sub = (id: string, product: string, state: string, vins: string[]) => ({
  subscription_id: id,
  consumer_id: `c-${id}`,
  product_id: product,
  vehicle_scope: vins,
  vehicle_scope_count: vins.length,
  state,
  created_at: "2026-11-01T00:00:00.000Z",
  updated_at: "2026-11-01T00:00:00.000Z",
});

const ROSTER = {
  subscriptions: [
    sub("s1", "charging-sessions-v1", "active", ["VIN-A", "VIN-B", "VIN-C"]),
    sub("s2", "charging-sessions-v1", "active", ["VIN-B", "VIN-D"]),
    sub("s3", "driving-behavior-v1", "active", ["VIN-A", "VIN-E"]),
    sub("s4", "diagnostics-v1", "inactive", ["VIN-F", "VIN-G"]),
  ],
  count: 4,
  truncated: false,
};

async function renderLive(roster: { status: number; body: unknown } = { status: 200, body: ROSTER }) {
  configureEndpoint();
  stubFetch(200, CONTRACT_CATALOG, roster);
  renderDataProducts();
  await screen.findByText("Live catalog");
  const table = screen.getByTestId("data-products-table");
  await within(table).findByText(CONTRACT_CATALOG.products[0].name);
  return table;
}

describe("KPIs", () => {
  it("read the catalog and the roster", async () => {
    await renderLive();
    await waitFor(() => expect(kpiValue("Active subscriptions")).toBe("3"));
    expect(kpiValue("Active products")).toBe("4");
    // Distinct VINs across active subscriptions: A, B, C, D, E (s4 is inactive).
    expect(kpiValue("Vehicles in scope")).toBe("5");
    // telemetry-hifi, charging and driving-behavior need explicit consent; diagnostics doesn't.
    expect(kpiValue("Need explicit consent")).toBe("3");
  });

  it("a refused roster blanks only the roster figures, with the reason", async () => {
    await renderLive({ status: 403, body: { error: "forbidden" } });
    await waitFor(() =>
      expect(within(kpiCard("Vehicles in scope")).getByText(ROSTER_UNAVAILABLE_CAPTION)).toBeTruthy(),
    );
    expect(kpiValue("Active subscriptions")).toBe("—");
    expect(kpiValue("Vehicles in scope")).toBe("—");
    expect(kpiValue("Active products")).toBe("4");
    expect(screen.getByTestId("product-vehicles-charging-sessions-v1").textContent).toBe("—");
  });

  it("a truncated roster is not counted (it would undercount)", async () => {
    await renderLive({ status: 200, body: { ...ROSTER, truncated: true } });
    await waitFor(() =>
      expect(within(kpiCard("Vehicles in scope")).getByText(ROSTER_TRUNCATED_CAPTION)).toBeTruthy(),
    );
    expect(kpiValue("Vehicles in scope")).toBe("—");
    expect(kpiValue("Active subscriptions")).toBe("—");
  });

  it("not-configured: every KPI reads an em dash, none is green", async () => {
    renderDataProducts();
    await screen.findByText("Not configured");
    for (const label of KPI_LABELS) {
      expect(kpiValue(label)).toBe("—");
      const valueEl = kpiCard(label).querySelector(KPI_VALUE) as HTMLElement;
      expect(valueEl.className, `${label} must not be green`).not.toMatch(/text-status-success/);
    }
    expect(screen.queryByText("0")).toBeNull();
  });
});

describe("KPIs: product status", () => {
  it("Active products leaves out inactive, suspended and unknown-status products; badges read labels", async () => {
    const [a, b, c, d] = CONTRACT_CATALOG.products;
    const catalog = {
      ...CONTRACT_CATALOG,
      products: [a, { ...b, status: "inactive" }, { ...c, status: "suspended" }, { ...d, status: "retired_beta" }],
    };
    configureEndpoint();
    stubFetch(200, catalog, { status: 200, body: ROSTER });
    renderDataProducts();
    await screen.findByText("Live catalog");
    await screen.findByText(a.name);
    expect(kpiValue("Active products")).toBe("1");
    expect(screen.getByTestId(`product-status-${b.product_id}`).textContent).toBe("Inactive");
    expect(screen.getByTestId(`product-status-${c.product_id}`).textContent).toBe("Suspended");
    // An unknown code reads as such and is never coloured as healthy.
    const unknown = screen.getByTestId(`product-status-${d.product_id}`);
    expect(unknown.textContent).toBe("Unknown (retired_beta)");
    expect(unknown.className).not.toMatch(/badge-color-green/);
    expect(screen.getByTestId(`product-status-${a.product_id}`).className).toMatch(/badge-color-green/);
  });
});

// ── 9. Rows: labels, not codes; vehicles from the roster ─────────────────────

describe("product rows", () => {
  it("show the status badge, data category labels and vehicles in scope", async () => {
    const table = await renderLive();
    await waitFor(() =>
      expect(screen.getByTestId("product-vehicles-charging-sessions-v1").textContent).toBe("4"),
    );
    expect(screen.getByTestId("product-vehicles-driving-behavior-v1").textContent).toBe("2");
    // Only an inactive subscription: no vehicles in scope, a true 0.
    expect(screen.getByTestId("product-vehicles-diagnostics-v1").textContent).toBe("0");
    expect(screen.getByTestId("product-status-charging-sessions-v1").textContent).toBe("Active");
    expect(within(table).getByText("Charging sessions, Precise location")).toBeTruthy();
    for (const raw of ["vehicle_telemetry", "charging_sessions", "precise_location", "driving_behavior"]) {
      expect(table.textContent ?? "").not.toContain(raw);
    }
  });
});

describe("product rows: sorting", () => {
  // Pins the Vehicles column's comparator (review-416-dp-list suggestion; prompt 464):
  // `sortingField: "vehicleCount"` would compare the provenance wrappers and leave the
  // rows in catalog order.
  it("sorts by the vehicle count, ascending then descending", async () => {
    const table = await renderLive();
    await waitFor(() =>
      expect(screen.getByTestId("product-vehicles-charging-sessions-v1").textContent).toBe("4"),
    );
    const counts = () =>
      Array.from(table.querySelectorAll('[data-testid^="product-vehicles-"]')).map((e) =>
        Number((e.textContent ?? "").replace(/,/g, "")),
      );
    const before = counts();
    const ascending = [...before].sort((a, b) => a - b);
    expect(before).not.toEqual(ascending); // the fixture must start unsorted, or this proves nothing
    const wrapper = createWrapper(document.body).findTable()!;
    const headers = wrapper.findColumnHeaders();
    const col = headers.findIndex((h) => h.getElement().textContent?.includes("Vehicles")) + 1;
    expect(col).toBeGreaterThan(0);
    wrapper.findColumnSortingArea(col)!.click();
    await waitFor(() => expect(counts()).toEqual(ascending));
    wrapper.findColumnSortingArea(col)!.click();
    await waitFor(() => expect(counts()).toEqual([...ascending].reverse()));
  });
});

describe("table layout", () => {
  it("wraps long names and category lists instead of truncating them", async () => {
    const table = await renderLive();
    const cell = within(table).getByText("Vehicle telemetry, Precise location, Driving behavior").closest("td");
    expect(cell).not.toBeNull();
    // Cloudscape marks the cell's content div when the table wraps lines.
    expect(cell!.querySelector('[class*="awsui_body-cell-wrap_"]')).not.toBeNull();
  });
});

describe("pure helpers", () => {
  it("rosterFigures counts distinct VINs per product and overall, active subscriptions only", () => {
    const f = rosterFigures(ROSTER as never)!;
    expect(f.byProduct.get("charging-sessions-v1")).toBe(4);
    expect(f.byProduct.get("driving-behavior-v1")).toBe(2);
    expect(f.byProduct.has("diagnostics-v1")).toBe(false);
    expect(f.vehicles).toBe(5);
    expect(f.activeSubscriptions).toBe(3);
  });

  it("rosterFigures is null without a roster or when it is truncated", () => {
    expect(rosterFigures(null)).toBeNull();
    expect(rosterFigures({ ...ROSTER, truncated: true } as never)).toBeNull();
  });

  it("countActive is null when any product lacks a status", () => {
    const entry = CONTRACT_CATALOG.products[0] as never;
    const row = projectCatalogEntryToRow(entry);
    expect(countActive([row])).toBe(1);
    const noStatus = projectCatalogEntryToRow({ ...(entry as object), status: "" } as never);
    expect(noStatus.status.provenance).toBe("absent");
    expect(countActive([row, noStatus])).toBeNull();
    expect(countActive([])).toBe(0);
  });

  it("countExplicitConsent counts explicit-purpose products", () => {
    expect(countExplicitConsent(CONTRACT_CATALOG.products as never)).toBe(3);
  });

  it("categoryLabels uses data_categories, falling back to data_category", () => {
    expect(categoryLabels({ data_categories: ["charging_sessions", "precise_location"], data_category: "x" })).toBe(
      "Charging sessions, Precise location",
    );
    expect(categoryLabels({ data_categories: [], data_category: "vehicle_telemetry" })).toBe("Vehicle telemetry");
  });

  it("a row without a roster marks vehicles absent, never 0", () => {
    const row = projectCatalogEntryToRow(CONTRACT_CATALOG.products[0] as never, null);
    expect(row.vehicleCount.provenance).toBe("absent");
    expect(row.vehicleCount.value).toBeNull();
  });
});


// ── Wording and actions say only what the page does ───────────────────────────
//
// Cycle-2 review W2/W3: the subtitle and table description promised signal
// definitions, access management, delivery to subscriber groups and composition from
// the Signal Catalog; a "Create data product" button opened a stub that created nothing.

describe("Data Products wording and actions", () => {
  it("the page subtitle is exactly what the page shows", () => {
    expect(getPageConfig("/sales/data-products").description).toBe(
      "The data products available to subscribers on this platform",
    );
  });

  it("the table description is exactly what every row carries", async () => {
    expect(DATA_PRODUCTS_TABLE_DESCRIPTION).toBe(
      "The data products this platform offers to subscribers, with each product's data categories, status and the vehicles in its active subscriptions.",
    );
    configureEndpoint();
    stubFetch(200, CONTRACT_CATALOG);
    renderDataProducts();
    expect(await screen.findByText(DATA_PRODUCTS_TABLE_DESCRIPTION)).toBeTruthy();
    for (const promise of [/Signal Catalog/, /subscriber groups/, /cadence/, /access management/]) {
      expect(document.body.textContent ?? "").not.toMatch(promise);
    }
  });

  it("offers no Create data product action (no create API exists)", async () => {
    configureEndpoint();
    stubFetch(200, CONTRACT_CATALOG);
    renderDataProducts();
    await screen.findByText("Live catalog");
    expect(screen.queryByText("Create data product")).toBeNull();
    expect(screen.queryByTestId("data-products-create-button")).toBeNull();
  });
});
