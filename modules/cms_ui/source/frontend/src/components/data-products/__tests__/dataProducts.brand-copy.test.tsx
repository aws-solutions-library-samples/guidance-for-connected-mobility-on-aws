// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Proves that every Data Products screen renders only fictional producer names
// (Meridian, Halcyon, Larkspur) and never a real carmaker, real model, or
// real-WMI VIN (issue 2026-12-08-carmaker-names-in-ui-copy).
//
// Pattern source: fleet-details-brand-copy.test.tsx (REAL_BRANDS baseline).

import React from 'react';
import { render, act } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import createWrapper from '@cloudscape-design/components/test-utils/dom';

// ─── Vitest-hoisted mocks ────────────────────────────────────────────────────

vi.mock('@/auth/useUserRole', () => ({
  useUserRole: () => ({
    isAdmin: true, isOperator: false, isViewer: false, isGuest: false,
    isConnectAgent: false, isEngineer: false, isDispatcher: false,
    canWrite: true, fleetIds: [],
  }),
}));
vi.mock('@/auth/useIsEngineerTenant', () => ({ useIsEngineerTenant: () => false }));
vi.mock('../../../auth/useAuth', () => ({ useAuth: () => ({ getAuthHeaders: async () => ({}) }) }));
vi.mock('../../../utils/authFetch', () => ({
  authFetch: vi.fn(() => Promise.resolve(new Response('{}', { status: 200 }))),
}));
vi.mock('../../../utils/api-config', () => ({ getApiEndpoint: () => 'https://api.example.com/' }));
vi.mock('../../../config/api', () => ({
  getRuntimeConfig: () => ({ apiEndpoint: 'https://api.example.com/' }),
  getApiEndpoint: () => 'https://api.example.com/',
  getDataProcessingApiEndpoint: () => 'https://dp.example.com/',
  isDemoMode: () => false,
}));
vi.mock('../useDataProductFleets', () => ({
  useDataProductFleets: () => ({ fleets: [], loading: false, error: null }),
}));

// ─── Component imports (after all vi.mock calls) ─────────────────────────────

import CatalogListPage from '../CatalogListPage';
import CatalogDetailPage from '../CatalogDetailPage';
import SubscriptionsListPage from '../SubscriptionsListPage';
import SubscriptionDetailPage from '../SubscriptionDetailPage';
import AddDataProductWizard from '../AddDataProductWizard';
import EnrollVehiclesModal from '../EnrollVehiclesModal';
import { CATALOG_PRODUCTS, MOCK_SUBSCRIPTIONS } from '../mockData';

// ─── Brand patterns (from brief + fleet-details-brand-copy.test.tsx) ─────────

const REAL_BRANDS =
  /\b(ford|tesla|autonomic|toyota|honda|chevrolet|rivian|bmw|mercedes|volkswagen|hyundai|kia|nissan|stellantis|gm|cadillac|lincoln|lucid|polestar|volvo|jeep|ram)\b/i;

const REAL_MODELS =
  /\b(F-1[0-9]0|F-[2-4]50|Super Duty|E-Transit|Mach-E|Lightning|Silverado|R1T|R1S|Model [3SXY]|Cybertruck)\b/i;

const REAL_WMI_VIN =
  /\b(1FT|1FD|1FA|5YJ|7SA|1GC|1G1|JTD|WBA|1HG|YV1|4T1)[A-HJ-NPR-Z0-9]{14}\b/;

function expectNoRealBrands(text: string) {
  expect(text).not.toMatch(REAL_BRANDS);
  expect(text).not.toMatch(REAL_MODELS);
  expect(text).not.toMatch(REAL_WMI_VIN);
}

// ─── Text extraction ─────────────────────────────────────────────────────────
// container.textContent concatenates adjacent elements WITHOUT spaces, so
// "Product<div>Ford</div>" becomes "ProductFord" and \bford\b misses it.
// textFromContainer injects a space at every tag boundary so word boundaries
// work correctly.

function textFromContainer(container: Element): string {
  return container.innerHTML.replace(/<[^>]*>/g, ' ');
}

// document.body equivalent (for Cloudscape Modal portals).
function textFromBody(): string {
  return document.body.innerHTML.replace(/<[^>]*>/g, ' ');
}

// ─── Shared test setup ────────────────────────────────────────────────────────

beforeEach(() => {
  window.scrollTo = vi.fn() as unknown as typeof window.scrollTo;
  globalThis.fetch = vi.fn(() =>
    Promise.resolve(new Response('{}', { status: 200 })),
  ) as unknown as typeof fetch;
});

// ─── 1. Positive control ─────────────────────────────────────────────────────

describe('positive control', () => {
  it('REAL_BRANDS catches "Ford Pro Fleet Telemetry"', () => {
    expect('Ford Pro Fleet Telemetry').toMatch(REAL_BRANDS);
  });
  it('REAL_MODELS catches "F-150 Lightning"', () => {
    expect('F-150 Lightning').toMatch(REAL_MODELS);
  });
  it('REAL_WMI_VIN catches "1FTFW1RG7NF100201"', () => {
    expect('1FTFW1RG7NF100201').toMatch(REAL_WMI_VIN);
  });
});

// ─── 2. CatalogListPage ──────────────────────────────────────────────────────

describe('CatalogListPage /data-products/catalog', () => {
  it('renders no real brands; contains Halcyon and Larkspur', () => {
    const { container } = render(
      <MemoryRouter initialEntries={['/data-products/catalog']}>
        <Routes>
          <Route path="/data-products/catalog" element={<CatalogListPage />} />
        </Routes>
      </MemoryRouter>,
    );
    const text = textFromContainer(container);
    expectNoRealBrands(text);
    expect(text).toContain('Halcyon');
    expect(text).toContain('Larkspur');
  });
});

// ─── 3. CatalogDetailPage ────────────────────────────────────────────────────

describe('CatalogDetailPage /data-products/catalog/:productId', () => {
  expect(CATALOG_PRODUCTS.length).toBeGreaterThanOrEqual(3);

  CATALOG_PRODUCTS.forEach(({ productId, productName }) => {
    it(`${productId}: no real brands; contains "${productName}"`, () => {
      const { container } = render(
        <MemoryRouter initialEntries={[`/data-products/catalog/${productId}`]}>
          <Routes>
            <Route path="/data-products/catalog/:productId" element={<CatalogDetailPage />} />
          </Routes>
        </MemoryRouter>,
      );
      const text = textFromContainer(container);
      expectNoRealBrands(text);
      expect(text).toContain(productName);
    });
  });
});

// ─── 4. SubscriptionsListPage ────────────────────────────────────────────────

describe('SubscriptionsListPage /data-products', () => {
  it('renders no real brands; contains Halcyon', () => {
    const { container } = render(
      <MemoryRouter initialEntries={['/data-products']}>
        <Routes>
          <Route path="/data-products" element={<SubscriptionsListPage />} />
        </Routes>
      </MemoryRouter>,
    );
    const text = textFromContainer(container);
    expectNoRealBrands(text);
    expect(text).toContain('Halcyon');
  });
});

// ─── 5. SubscriptionDetailPage ───────────────────────────────────────────────
// Opens the "About {producer}" ExpandableSection and, for Halcyon (which has
// invoices), expands the paid invoice ExpandableSections to check their text.
// All enrolled vehicles and billing sections render in the DOM by default
// (Containers, not tabs). The only click-needed items are ExpandableSections.
//
// Note: SubscriptionDetailPage does NOT render s.productName in its own JSX —
// that appears only in the breadcrumb built by App.tsx. We identify the
// correct subscription by asserting on s.id (shown as "Subscription ID" in
// the Overview section) and on s.producer (shown in the Producer KV row).

describe('SubscriptionDetailPage /data-products/:id', () => {
  expect(MOCK_SUBSCRIPTIONS.length).toBeGreaterThanOrEqual(3);

  MOCK_SUBSCRIPTIONS.forEach(({ id, producer, productName }) => {
    it(`${id} (${productName}): no real brands; shows producer "${producer}"`, () => {
      const { container } = render(
        <MemoryRouter initialEntries={[`/data-products/${id}`]}>
          <Routes>
            <Route path="/data-products/:id" element={<SubscriptionDetailPage />} />
          </Routes>
        </MemoryRouter>,
      );

      // Initial render (vehicles enrolled + feed health + signal availability
      // + consumption + billing if present are all rendered as Containers).
      const checkText = textFromContainer(container);
      expectNoRealBrands(checkText);
      // The subscription id and producer are always present in the Overview.
      expect(container.textContent).toContain(id);
      expect(container.textContent).toContain(producer);

      // Open "About {producer}" ExpandableSection (collapsed by default).
      // Also open any collapsed billing-invoice ExpandableSections (paid
      // invoices start collapsed; defaultExpanded={inv.status !== 'paid'}).
      const wrapper = createWrapper(container);
      const expandables = wrapper.findAllExpandableSections();
      expandables.forEach((es) => {
        if (es.findExpandedContent() === null) {
          act(() => es.findExpandButton().click());
        }
      });

      // After expanding, text must still be brand-free.
      expectNoRealBrands(textFromContainer(container));
      // Sections expanded: "About {producer}" ExpandableSection; paid invoice
      // ExpandableSections within BillingSection (Halcyon only).
    });
  });
});

// ─── 6. AddDataProductWizard ─────────────────────────────────────────────────
// AddDataProductWizard renders inside a Cloudscape Modal, which portals its
// content to document.body. Use document.body for text assertions and
// createWrapper(document.body) for Cloudscape test-utils interactions.
//
// Step 0 (Basic info): no real brands.
// Step 2 (Signal & event mapping): contains "Halcyon" (the alert text names
// only Meridian, Halcyon, and Larkspur as stubbed catalogs). Reached by:
//   • filling productName + producer (non-stubbed 'Acme') on step 0 → Next
//   • filling endpointUrl on step 1 (connectionType + authType already default)
//     → Next

describe('AddDataProductWizard', () => {
  it('step 0 (Basic info) renders no real brands', () => {
    render(<AddDataProductWizard visible onDismiss={() => {}} onAdded={() => {}} />);
    // Modal portals to document.body — read from body, not container.
    expectNoRealBrands(textFromBody());
  });

  // Step 2's static copy ("only Meridian, Halcyon, and Larkspur do") is checked by
  // src/__tests__/no-real-brands-in-jsx-text.test.ts. This file can't reach that step: the step 1
  // endpoint input doesn't take typed text under jsdom (Cloudscape Modal focus lock), so Next stays
  // disabled.
});

// ─── 7. EnrollVehiclesModal ──────────────────────────────────────────────────
// EnrollVehiclesModal renders inside a Cloudscape Modal (portal to document.body).
// Use document.body for text assertions; createWrapper(document.body) for
// Cloudscape test-utils interactions.
//
// Tests both Halcyon and Larkspur subscriptions. For each:
//   • "From my fleet" tab (default): check no real brands, model names present.
//   • "Auto-import from producer" tab: switch via TabsWrapper, check same.
// The fleet tab shows CMS-side vehicles (Halcyon Stratus / Larkspur Aster);
// the producer tab shows producer-side extra VINs (not already in CMS fleet).

describe('EnrollVehiclesModal', () => {
  const halcyonSub = MOCK_SUBSCRIPTIONS.find((s) => s.producer === 'Halcyon')!;
  const larkspurSub = MOCK_SUBSCRIPTIONS.find((s) => s.producer === 'Larkspur')!;

  it('Halcyon: fleet tab → no real brands, contains "Halcyon Stratus"', () => {
    render(
      <EnrollVehiclesModal
        visible
        subscription={halcyonSub}
        currentlyEnrolledCount={halcyonSub.enrolledVehicles.length}
        onDismiss={() => {}}
        onEnrolled={() => {}}
      />,
    );
    // Modal portals to document.body — use body for assertions.
    const text = textFromBody();
    expectNoRealBrands(text);
    expect(text).toContain('Halcyon Stratus');
  });

  it('Halcyon: producer tab → no real brands, contains "Halcyon"', () => {
    render(
      <EnrollVehiclesModal
        visible
        subscription={halcyonSub}
        currentlyEnrolledCount={halcyonSub.enrolledVehicles.length}
        onDismiss={() => {}}
        onEnrolled={() => {}}
      />,
    );

    // Switch to the "Auto-import from producer" tab (id: 'producer').
    const tabsWrapper = createWrapper(document.body).findTabs();
    act(() => tabsWrapper?.findTabLinkById('producer')?.click());

    const text = textFromBody();
    expectNoRealBrands(text);
    expect(text).toContain('Halcyon');
  });

  it('Larkspur: fleet tab → no real brands, contains "Larkspur Aster"', () => {
    render(
      <EnrollVehiclesModal
        visible
        subscription={larkspurSub}
        currentlyEnrolledCount={larkspurSub.enrolledVehicles.length}
        onDismiss={() => {}}
        onEnrolled={() => {}}
      />,
    );
    const text = textFromBody();
    expectNoRealBrands(text);
    expect(text).toContain('Larkspur Aster');
  });

  it('Larkspur: producer tab → no real brands, contains "Larkspur"', () => {
    render(
      <EnrollVehiclesModal
        visible
        subscription={larkspurSub}
        currentlyEnrolledCount={larkspurSub.enrolledVehicles.length}
        onDismiss={() => {}}
        onEnrolled={() => {}}
      />,
    );

    const tabsWrapper = createWrapper(document.body).findTabs();
    act(() => tabsWrapper?.findTabLinkById('producer')?.click());

    const text = textFromBody();
    expectNoRealBrands(text);
    expect(text).toContain('Larkspur');
  });
});
