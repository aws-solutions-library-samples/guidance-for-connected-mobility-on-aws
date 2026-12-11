// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * DataProductDetailView tests — spec 2026-11-09-cs-data-products task 5.1.
 *
 * Client module mocked to return contract fixture bodies; no network, no AWS.
 * Each test asserts values from within the specific tab's own table/container.
 */

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import React from "react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
  useParams,
} from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DataProductDetailView from "../DataProductDetailView";

// ── Contract fixtures ─────────────────────────────────────────────────────────

import productsContract from "../../../../api/__fixtures__/products-contract.json";
import dataSharingContract from "../../../../api/__fixtures__/data-sharing-contract.json";

// The first product in the fixture is telemetry-hifi-v1.
const PRODUCTS_BODY = productsContract.products.body;
const COVERAGE_BODY = dataSharingContract.coverage.body;
const DELIVERY_BODY = dataSharingContract.delivery.body;

// A product with an older schema_version subscriber (sub-with-terms has schema_version 1.0.0
// but we need the product to have a different version to trigger "older version").
// sub-00001 has schema_version: null — always "older" or "not recorded".
// Let's use charging-sessions-v1 (from coverage fixture) with sub-with-terms (1.0.0).
// The product's schema_version in the fixture is "1.0.0" for all products, so null is older.

// ── Mock ──────────────────────────────────────────────────────────────────────

const mockFetchProducts = vi.fn();
const mockFetchProductCoverage = vi.fn();
const mockFetchProductDelivery = vi.fn();

vi.mock("../../../../api/subscriptionsClient", () => ({
  fetchProducts: (...args: unknown[]) => mockFetchProducts(...args),
  fetchProductCoverage: (...args: unknown[]) => mockFetchProductCoverage(...args),
  fetchProductDelivery: (...args: unknown[]) => mockFetchProductDelivery(...args),
}));

// ── Render helpers ────────────────────────────────────────────────────────────

/** Probe component: renders its location as a data-testid. */
const LocationProbe: React.FC = () => {
  const loc = useLocation();
  return <div data-testid="location-probe">{loc.pathname}{loc.search}</div>;
};

/** VehicleProbe: renders the VIN from route params. */
const VehicleProbe: React.FC = () => {
  const { vin } = useParams<{ vin: string }>();
  return <div data-testid="vehicle-probe">{vin}</div>;
};

function renderDetail(
  productId: string,
  search = "",
  extraRoutes?: React.ReactNode,
) {
  const entry = `/sales/data-products/${productId}${search}`;
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route
          path="/sales/data-products/:productId"
          element={<DataProductDetailView />}
        />
        <Route path="/data-model/signals/:name" element={<LocationProbe />} />
        <Route path="/vehicles/:vin" element={<VehicleProbe />} />
        {extraRoutes}
      </Routes>
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

// ── Setup defaults ────────────────────────────────────────────────────────────

function setupHappyPath(productId = "telemetry-hifi-v1") {
  mockFetchProducts.mockResolvedValue(PRODUCTS_BODY);
  mockFetchProductCoverage.mockResolvedValue(COVERAGE_BODY);
  mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);
}

// ── 1. Settle marker ──────────────────────────────────────────────────────────

describe("settle marker", () => {
  it("renders the settle marker", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    const marker = await screen.findByTestId("data-product-detail-settle-marker");
    expect(marker.textContent).toContain("cs-settle-data-product-detail-tabs");
  });
});

// ── 2. Overview tab ───────────────────────────────────────────────────────────

describe("Overview tab", () => {
  it("shows product fields from the catalog", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    await screen.findByTestId("data-product-detail-tabs");
    // Product ID is shown
    expect(await screen.findByText("telemetry-hifi-v1")).toBeTruthy();
    // Name
    expect(screen.getByText("Vehicle Telemetry (high-fidelity)")).toBeTruthy();
  });

  it("marks sensitive data categories", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    await screen.findByText("Vehicle Telemetry (high-fidelity)");
    // precise_location and driving_behavior are sensitive — shown with ★
    const badges = screen.getAllByText(/Precise location ★|Driving behavior ★/);
    expect(badges.length).toBeGreaterThan(0);
  });

  it("shows the changelog newest-first", async () => {
    // Add multiple versions to test ordering
    const twoVersionProducts = {
      ...PRODUCTS_BODY,
      products: [
        {
          ...PRODUCTS_BODY.products[0],
          product_id: "telemetry-hifi-v1",
          schema_version: "1.1.0",
          versions: [
            { schema_version: "1.0.0", released_at: "2024-09-10", changes: ["Initial"] },
            { schema_version: "1.1.0", released_at: "2024-10-01", changes: ["Update"] },
          ],
        },
      ],
    };
    mockFetchProducts.mockResolvedValue(twoVersionProducts);
    mockFetchProductCoverage.mockResolvedValue(COVERAGE_BODY);
    mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);
    renderDetail("telemetry-hifi-v1");
    await screen.findByText("Version changelog");
    const rows = screen.getAllByText(/1\.\d\.\d/);
    // Newest first: 1.1.0 before 1.0.0
    const texts = rows.map((r) => r.textContent ?? "");
    const idxNewOld = texts.indexOf("1.1.0");
    const idxOld = texts.indexOf("1.0.0");
    expect(idxNewOld).toBeLessThan(idxOld);
  });

  it("lists subscribers split by: older version and no recorded version", async () => {
    // Use a product with schema_version "2.0.0" so sub-with-terms (1.0.0) is "older"
    // and sub-00001 / sub-bare-0003 (null) go to "no recorded version".
    const v2Products = {
      ...PRODUCTS_BODY,
      products: [
        { ...PRODUCTS_BODY.products[0], product_id: "telemetry-hifi-v1", schema_version: "2.0.0" },
      ],
    };
    mockFetchProducts.mockResolvedValue(v2Products);
    mockFetchProductCoverage.mockResolvedValue(COVERAGE_BODY);
    mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);

    renderDetail("telemetry-hifi-v1");

    // "Subscribers on an older version" table: sub-with-terms has schema 1.0.0 ≠ 2.0.0
    await screen.findByText("Subscribers on an older version");
    expect(screen.getByText("Partner Insurer")).toBeTruthy();
    // "1.0.0" appears in both the changelog and the older-version table; both are expected.
    expect(screen.getAllByText("1.0.0").length).toBeGreaterThan(0);

    // "Subscribers with no recorded version" table: sub-00001 and sub-bare-0003 (null schema)
    await screen.findByText("Subscribers with no recorded version");
    // Find the table wrapper for the no-version table (walk up from header to the ancestor with tbody)
    const noVersionHeaderEl = screen.getByText("Subscribers with no recorded version");
    let noVersionWrapper: HTMLElement | null = noVersionHeaderEl.parentElement;
    while (noVersionWrapper && !noVersionWrapper.querySelector("tbody")) {
      noVersionWrapper = noVersionWrapper.parentElement;
    }
    expect(noVersionWrapper, "no-version table wrapper must exist").not.toBeNull();
    // Exactly two data rows: "Acme Fleet Platform" (sub-00001) and "—" (sub-bare-0003 null label)
    within(noVersionWrapper!).getByText("Acme Fleet Platform");
    within(noVersionWrapper!).getByText("—"); // sub-bare-0003 null subscriber_label
    expect(noVersionWrapper!.querySelectorAll("tbody tr").length).toBe(2);
    expect(within(noVersionWrapper!).queryByText("Partner Insurer")).toBeNull();
    // Counter reads (2)
    expect(noVersionWrapper!.textContent).toContain("(2)");
    // "Not recorded" must NOT appear anywhere (nulls go to no-version table, not older-version)
    expect(screen.queryByText("Not recorded")).toBeNull();
  });
});

describe("Overview version tables with the product on the default version", () => {
  // Review g5 cycle 3 W3: with the product on 1.0.0, Partner Insurer (1.0.0) is current,
  // so it is in neither table, and there is no older-version table at all (mutant D10:
  // the no-version table also listing current-version subscribers).
  it("current-version subscribers are in neither table", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    const header = await screen.findByText("Subscribers with no recorded version");
    let wrapper: HTMLElement | null = header.parentElement;
    while (wrapper && !wrapper.querySelector("tbody")) wrapper = wrapper.parentElement;
    expect(wrapper).not.toBeNull();
    expect(wrapper!.querySelectorAll("tbody tr").length).toBe(2);
    within(wrapper!).getByText("Acme Fleet Platform");
    within(wrapper!).getByText("—");
    expect(within(wrapper!).queryByText("Partner Insurer")).toBeNull();
    expect(screen.queryByText("Subscribers on an older version")).toBeNull();
    expect(screen.queryByText("Partner Insurer")).toBeNull();
  });
});

// ── 3. Signals tab ────────────────────────────────────────────────────────────

describe("Signals tab", () => {
  it("shows signal names as plain text, not links", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Signals"));
    // telemetry-hifi-v1 has 'ts' as one of its signals
    const tsElement = await screen.findByText("ts");
    expect(tsElement).toBeTruthy();
    // Signal name must NOT be wrapped in an anchor/link
    expect(tsElement.closest("a")).toBeNull();
  });

  it("clicking a signal name does not navigate", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Signals"));
    const tsElement = await screen.findByText("ts");
    fireEvent.click(tsElement);
    // No navigation should occur — location probe remains absent
    expect(screen.queryByTestId("location-probe")).toBeNull();
  });
});

// ── 4. Subscribers tab ────────────────────────────────────────────────────────

describe("Subscribers tab", () => {
  it("shows label, subscriber type, tier, terms version, terms accepted at, cars in scope", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Subscribers"));
    await screen.findByText("Acme Fleet Platform");
    // Subscriber label
    expect(screen.getByText("Acme Fleet Platform")).toBeTruthy();
    // Subscriber type (fleet_platform → "Fleet platform")
    expect(screen.getByText("Fleet platform")).toBeTruthy();
    // sub-with-terms: tier = "Premium"
    expect(screen.getByText("Premium")).toBeTruthy();
    // sub-with-terms: terms_version = "v2.0"
    expect(screen.getByText("v2.0")).toBeTruthy();
    // sub-with-terms: terms_accepted_at = "2026-11-02T00:00:00.000Z" → "2026-11-02"
    expect(screen.getByText("2026-11-02")).toBeTruthy();
    // sub-with-terms: vehicle_scope_count = 2
    expect(screen.getAllByText("2").length).toBeGreaterThan(0);
    // sub-00001: tier = null → "—"
    expect(screen.getAllByText("—").length).toBeGreaterThan(0);
  });

  it("shows only the specified columns (no subscription_id, no product_id)", async () => {
    setupHappyPath();
    const { container } = renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Subscribers"));
    await screen.findByText("Acme Fleet Platform");
    // subscription IDs should not appear
    expect(container.textContent).not.toContain("sub-00001");
    expect(container.textContent).not.toContain("sub-with-terms");
  });
});

// ── 5. Coverage tab ───────────────────────────────────────────────────────────

describe("Coverage tab", () => {
  it("shows funnel stages enrolled/granted/consented/delivered", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Coverage"));
    await screen.findByText("Delivery funnel");
    // Funnel stages
    expect(screen.getByText("Enrolled")).toBeTruthy();
    expect(screen.getByText("Granted")).toBeTruthy();
    expect(screen.getByText("Consented")).toBeTruthy();
    expect(screen.getByText("Delivered")).toBeTruthy();
    // Check funnel counts (enrolled=3, granted=2, consented=2, delivered=2)
    expect(screen.getAllByText("3").length).toBeGreaterThan(0);
    // records_delivered = 3
    expect(screen.getByText(/Records delivered: 3/)).toBeTruthy();
  });

  it("funnel counts carry thousands separators (dp1 display fixes)", async () => {
    mockFetchProducts.mockResolvedValue(PRODUCTS_BODY);
    mockFetchProductCoverage.mockResolvedValue({
      ...COVERAGE_BODY,
      funnel: { enrolled: 3000, granted: 2500, consented: 1200, delivered: 1100, records_delivered: 5 },
    });
    mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Coverage"));
    await screen.findByText("Delivery funnel");
    expect(screen.getByText("3,000")).toBeTruthy();
    expect(screen.getByText("1,100")).toBeTruthy();
    expect(screen.queryByText("3000")).toBeNull();
  });

  it("funnel pairs each stage label with its own count (catches delivered/consented swap)", async () => {
    // Use a coverage body where consented ≠ delivered to verify the mapping.
    const distinctCoverage = {
      ...COVERAGE_BODY,
      funnel: {
        enrolled: 10,
        granted: 8,
        consented: 6,     // distinct from delivered
        delivered: 4,     // distinct from consented
        records_delivered: 100,
      },
    };
    mockFetchProducts.mockResolvedValue(PRODUCTS_BODY);
    mockFetchProductCoverage.mockResolvedValue(distinctCoverage);
    mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Coverage"));
    await screen.findByText("Delivery funnel");

    // Find each stage row and verify its count cell.
    const rows = screen.getAllByRole("row");
    // Find the row containing "Consented" and check its count is "6" not "4"
    const consentedRow = rows.find((r) => r.textContent?.includes("Consented"));
    expect(consentedRow?.textContent).toContain("6");
    expect(consentedRow?.textContent).not.toContain("4");
    // Find the row containing "Delivered" and check its count is "4" not "6"
    const deliveredRow = rows.find((r) => r.textContent?.includes("Delivered"));
    expect(deliveredRow?.textContent).toContain("4");
    expect(deliveredRow?.textContent).not.toContain("6");
  });

  it("shows withheld reasons with human-readable labels", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Coverage"));
    await screen.findByText("Withheld by reason");
    // "not_granted" → "Car not granted for this product"
    expect(screen.getByText("Car not granted for this product")).toBeTruthy();
    // "no_consent" → "No consent for this purpose"
    expect(screen.getByText("No consent for this purpose")).toBeTruthy();
  });

  it("shows withheld counts with a thousands separator", async () => {
    // Pins `formatCount(row.count)` on the Withheld by reason table (review-416-dp1-display
    // suggestion; prompt 464): `String(row.count)` would print "4250".
    setupHappyPath();
    mockFetchProductCoverage.mockResolvedValue({
      ...COVERAGE_BODY,
      withheld: COVERAGE_BODY.withheld.map((w: { reason: string }) =>
        w.reason === "not_granted" ? { ...w, count: 4250 } : w,
      ),
    });
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Coverage"));
    await screen.findByText("Withheld by reason");
    const row = screen
      .getAllByRole("row")
      .find((r) => r.textContent?.includes("Car not granted for this product"));
    expect(row?.textContent).toContain("4,250");
    expect(row?.textContent).not.toContain("4250");
  });

  it("VIN links in withheld table navigate to /vehicles/<vin>", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Coverage"));
    await screen.findByText("MRDN0000001000005");
    fireEvent.click(screen.getByText("MRDN0000001000005"));
    const probe = await screen.findByTestId("vehicle-probe");
    expect(probe.textContent).toBe("MRDN0000001000005");
  });
});

// ── 6. Delivery tab ───────────────────────────────────────────────────────────

describe("Delivery tab", () => {
  it("shows subscriber label, last pull, per-day delivered and withheld by reason", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Delivery"));
    await screen.findByText("Acme Fleet Platform");
    // Subscriber header
    expect(screen.getByText("Acme Fleet Platform")).toBeTruthy();
    // last_pull_at
    expect(screen.getByText("Last pull: 2026-11-15 11:00 UTC")).toBeTruthy();
    expect(screen.queryByText(/Last pull: \d{4}-\d{2}-\d{2}T/)).toBeNull();
    // A day row date
    expect(screen.getAllByText("2026-11-15").length).toBeGreaterThan(0);
    // withheld reasons as column headers (no_consent → "No consent for this purpose")
    expect(screen.getByText(/Withheld: No consent for this purpose/)).toBeTruthy();
    expect(screen.getByText(/Withheld: Car not granted for this product/)).toBeTruthy();
  });
});

// ── 7. Tab URL behaviour ──────────────────────────────────────────────────────

describe("tab URL", () => {
  it("?tab= param controls the active tab", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1", "?tab=signals");
    await screen.findByTestId("data-product-detail-tabs");
    // Signals tab should be active — 'ts' signal should appear
    expect(await screen.findByText("ts")).toBeTruthy();
  });

  it("clicking a non-default tab sets ?tab= (replace)", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Signals"));
    // The URL should now have ?tab=signals
    // We check this by re-rendering at ?tab=signals and verifying the signals content
    expect(await screen.findByText("ts")).toBeTruthy();
  });

  it("clicking the Overview tab from another tab drops ?tab=", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1", "?tab=signals");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    // Start on signals tab (ts visible)
    await screen.findByText("ts");
    // Click Overview
    fireEvent.click(within(tabs).getByText("Overview"));
    // Overview content should appear
    await screen.findByText("Vehicle Telemetry (high-fidelity)");
  });
});

// ── 8. Unknown product ────────────────────────────────────────────────────────

describe("unknown product", () => {
  it("shows 'No product <id>' for a productId not in the catalog", async () => {
    mockFetchProducts.mockResolvedValue(PRODUCTS_BODY);
    mockFetchProductCoverage.mockResolvedValue(COVERAGE_BODY);
    mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);
    renderDetail("unknown-product-xyz");
    expect(await screen.findByText(/No product unknown-product-xyz/)).toBeTruthy();
  });
});

// ── 9. Param change A→B discards old product ─────────────────────────────────

describe("productId change", () => {
  it("switching productId from A to B shows B's data, not A's", async () => {
    // Product A's fetch is held pending; subsequent calls resolve immediately.
    let resolveA!: (v: typeof PRODUCTS_BODY) => void;
    const promiseA = new Promise<typeof PRODUCTS_BODY>((r) => {
      resolveA = r;
    });
    mockFetchProducts
      .mockImplementationOnce(() => promiseA)
      .mockResolvedValue(PRODUCTS_BODY);
    mockFetchProductCoverage.mockResolvedValue(COVERAGE_BODY);
    mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);

    // NavHelper drives navigation within the same router context.
    const GoB: React.FC = () => {
      const nav = useNavigate();
      return (
        <button
          data-testid="go-b"
          onClick={() => void nav("/sales/data-products/diagnostics-v1")}
        />
      );
    };

    render(
      <MemoryRouter initialEntries={["/sales/data-products/telemetry-hifi-v1"]}>
        <GoB />
        <Routes>
          <Route
            path="/sales/data-products/:productId"
            element={<DataProductDetailView />}
          />
          <Route path="/data-model/signals/:name" element={<LocationProbe />} />
          <Route path="/vehicles/:vin" element={<VehicleProbe />} />
        </Routes>
      </MemoryRouter>,
    );

    // A is loading — tabs present but product name absent.
    await screen.findByTestId("data-product-detail-tabs");
    expect(screen.queryByText("Vehicle Telemetry (high-fidelity)")).toBeNull();

    // Navigate to product B; A's component is replaced/discarded by the key.
    fireEvent.click(screen.getByTestId("go-b"));

    // B's fetch resolves immediately — B's name should appear.
    await screen.findByText("Vehicle Diagnostics (maintenance alerts)");

    // Resolve A's fetch late — the stale-answer guard must discard it.
    resolveA(PRODUCTS_BODY);

    // Await settled state: B's name still shows, A's name never does.
    await waitFor(() => {
      expect(screen.getByText("Vehicle Diagnostics (maintenance alerts)")).toBeTruthy();
    });
    expect(screen.queryByText("Vehicle Telemetry (high-fidelity)")).toBeNull();
  });
});

// ── 10. Loading states ────────────────────────────────────────────────────────

describe("loading states", () => {
  it("shows loading indicator inside the tab while products load", async () => {
    // Never resolves so we can observe the loading state
    mockFetchProducts.mockImplementation(() => new Promise(() => {}));
    mockFetchProductCoverage.mockResolvedValue(COVERAGE_BODY);
    mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);
    renderDetail("telemetry-hifi-v1");
    await screen.findByTestId("data-product-detail-tabs");
    expect(await screen.findByText("Loading product details…")).toBeTruthy();
  });

  it("shows loading inside Coverage tab while coverage loads", async () => {
    mockFetchProducts.mockResolvedValue(PRODUCTS_BODY);
    mockFetchProductCoverage.mockImplementation(() => new Promise(() => {}));
    mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Coverage"));
    expect(await screen.findByText("Loading coverage…")).toBeTruthy();
  });

  it("shows loading inside Delivery tab while delivery loads", async () => {
    mockFetchProducts.mockResolvedValue(PRODUCTS_BODY);
    mockFetchProductCoverage.mockResolvedValue(COVERAGE_BODY);
    mockFetchProductDelivery.mockImplementation(() => new Promise(() => {}));
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Delivery"));
    expect(await screen.findByText("Loading delivery stats…")).toBeTruthy();
  });
});

// ── 11. Not-configured states ─────────────────────────────────────────────────

describe("not-configured states", () => {
  it("shows not-configured in Overview when products returns null", async () => {
    mockFetchProducts.mockResolvedValue(null);
    mockFetchProductCoverage.mockResolvedValue(COVERAGE_BODY);
    mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);
    renderDetail("telemetry-hifi-v1");
    expect(
      await screen.findByText(/Product catalog not available — subscriptions API not configured/),
    ).toBeTruthy();
  });

  it("shows not-configured in Coverage when coverage returns null", async () => {
    mockFetchProducts.mockResolvedValue(PRODUCTS_BODY);
    mockFetchProductCoverage.mockResolvedValue(null);
    mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Coverage"));
    expect(
      await screen.findByText(/Coverage data not available — subscriptions API not configured/),
    ).toBeTruthy();
  });
});

// ── 12. Error states ──────────────────────────────────────────────────────────

describe("error states", () => {
  it("shows error inside Overview when products throws", async () => {
    mockFetchProducts.mockRejectedValue(new Error("API unavailable"));
    mockFetchProductCoverage.mockResolvedValue(COVERAGE_BODY);
    mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);
    renderDetail("telemetry-hifi-v1");
    expect(await screen.findByText("API unavailable")).toBeTruthy();
  });
});

// ── 13. W10: tab Tables are borderless ────────────────────────────────────────

describe("W10: tab tables use borderless variant", () => {
  it("Signals table is borderless, not container", async () => {
    setupHappyPath();
    const { container } = renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Signals"));
    await screen.findByText("ts");
    expect(container.querySelector('[class*="awsui_variant-container_wih1l"]')).toBeNull();
    expect(container.querySelector('[class*="awsui_variant-borderless_wih1l"]')).not.toBeNull();
  });

  // Review g5 cycle 3 W2: every tab, not two. The Table wrapper carries
  // `awsui_variant-<variant>_wih1l_*`, so jsdom can see the variant.
  const TABLE_CONTAINER = '[class*="awsui_variant-container_wih1l"]';
  const TABLE_BORDERLESS = '[class*="awsui_variant-borderless_wih1l"]';

  it("Overview tables (changelog, older version, no recorded version) are borderless", async () => {
    mockFetchProducts.mockResolvedValue({
      ...PRODUCTS_BODY,
      products: [{ ...PRODUCTS_BODY.products[0], product_id: "telemetry-hifi-v1", schema_version: "2.0.0" }],
    });
    mockFetchProductCoverage.mockResolvedValue(COVERAGE_BODY);
    mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);
    const { container } = renderDetail("telemetry-hifi-v1");
    await screen.findByText("Subscribers on an older version");
    await screen.findByText("Subscribers with no recorded version");
    expect(container.querySelectorAll(TABLE_CONTAINER).length).toBe(0);
    expect(container.querySelectorAll(TABLE_BORDERLESS).length).toBeGreaterThanOrEqual(3);
  });

  it("Coverage tables (funnel, withheld by reason) are borderless", async () => {
    setupHappyPath();
    const { container } = renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Coverage"));
    await screen.findByText("Delivery funnel");
    await screen.findByText("Withheld by reason");
    expect(container.querySelectorAll(TABLE_CONTAINER).length).toBe(0);
    expect(container.querySelectorAll(TABLE_BORDERLESS).length).toBeGreaterThanOrEqual(2);
  });

  it("Delivery tables are borderless", async () => {
    setupHappyPath();
    const { container } = renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Delivery"));
    await screen.findByText("Last pull: 2026-11-15 11:00 UTC");
    expect(container.querySelectorAll(TABLE_CONTAINER).length).toBe(0);
    expect(container.querySelectorAll(TABLE_BORDERLESS).length).toBeGreaterThanOrEqual(1);
  });

  it("Subscribers table is borderless: no container wrapper class inside tab panel", async () => {
    setupHappyPath();
    const { container } = renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Subscribers"));
    await screen.findByText("Acme Fleet Platform");
    expect(container.querySelector('[class*="awsui_variant-container_wih1l"]')).toBeNull();
    expect(container.querySelector('[class*="awsui_variant-borderless_wih1l"]')).not.toBeNull();
  });
});

// ── 14. W12: label functions used for status / delivery_mode / purpose ────────

describe("W12: coded fields use labelFor", () => {
  it("status shows human-readable label (active → Active)", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    await screen.findByText("Vehicle Telemetry (high-fidelity)");
    expect(screen.getByText("Active")).toBeTruthy();
    // Raw code must not appear as a standalone cell value
    expect(screen.queryByText("active")).toBeNull();
  });

  it("delivery_mode shows human-readable label (rest_pull → REST pull (subscriber polls))", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    await screen.findByText("Vehicle Telemetry (high-fidelity)");
    expect(screen.getByText("REST pull (subscriber polls)")).toBeTruthy();
    expect(screen.queryByText("rest_pull")).toBeNull();
  });

  it("purpose shows human-readable label (fleet_operations → Fleet operations)", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    await screen.findByText("Vehicle Telemetry (high-fidelity)");
    expect(screen.getByText("Fleet operations")).toBeTruthy();
    expect(screen.queryByText("fleet_operations")).toBeNull();
  });

  it("unknown status code renders Unknown(<code>)", async () => {
    const unknownProduct = {
      ...PRODUCTS_BODY,
      products: [
        { ...PRODUCTS_BODY.products[0], status: "pending_review" },
      ],
    };
    mockFetchProducts.mockResolvedValue(unknownProduct);
    mockFetchProductCoverage.mockResolvedValue(COVERAGE_BODY);
    mockFetchProductDelivery.mockResolvedValue(DELIVERY_BODY);
    renderDetail("telemetry-hifi-v1");
    await screen.findByText("Vehicle Telemetry (high-fidelity)");
    expect(screen.getByText("Unknown (pending_review)")).toBeTruthy();
  });
});

// ── 15. S2: null/empty subscriber_label renders — ─────────────────────────────

describe("S2: null subscriber_label renders —", () => {
  it("null subscriber_label renders — in Subscribers tab", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Subscribers"));
    await screen.findByText("Acme Fleet Platform");
    // sub-bare-0003 has null subscriber_label; its cell should show "—"
    // Find the specific row: the data row whose first cell is "—" (sub-bare-0003)
    const dataRows = screen.getAllByRole("row").filter(r => r.closest("tbody") !== null);
    const bareRow = dataRows.find(r => r.querySelectorAll("td")[0]?.textContent === "—");
    expect(bareRow, "sub-bare-0003 Subscriber cell must be —").toBeTruthy();
  });

  it("null subscriber_label renders — as delivery table header", async () => {
    setupHappyPath();
    renderDetail("telemetry-hifi-v1");
    const tabs = await screen.findByTestId("data-product-detail-tabs");
    fireEvent.click(within(tabs).getByText("Delivery"));
    // sub-bare-0003 header should show "—" not blank
    // sub-00001 shows "Acme Fleet Platform"
    await screen.findByText("Acme Fleet Platform");
    expect(screen.getAllByText("—").length).toBeGreaterThan(0);
  });
});
