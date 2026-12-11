// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * DataProductsView — outbound telemetry data products.
 *
 * Spec: .kiro/specs/2026-09-04-cms-connected-services-portal-v2/tasks.md T6.3
 *       UX spec § 6.3 "scoped to third-party telemetry pushes"
 *
 * ## Scope (2026-09-04 decision)
 *
 * Outbound telemetry pushes ONLY — this OEM sending telemetry out to a
 * third-party partner. Inbound data purchases, bidirectional exchanges,
 * and general data-marketplace products are explicitly out of scope.
 *
 * ## Screen layout
 *
 * 1. KPI strip — active products and products needing explicit consent (from the
 *    catalog), active subscriptions and vehicles in scope (from the operator roster,
 *    `GET /admin/subscriptions`). A figure whose source is missing reads "—", never 0.
 *
 * 2. Product table — Product Name, Data categories (labels), Status (badge),
 *    Vehicles (distinct VINs across the product's active subscriptions).
 *
 * 3. Cross-link to Consent & Privacy for consent management.
 *
 * ## ProvenanceField constraint
 *
 * Every row value rendered in JSX is passed through ProvenanceField. The status
 * badge uses assertProvenance + reading `.value` in a conditional — permitted by
 * spec D4 (non-display access).
 */

import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import Pagination from "@cloudscape-design/components/pagination";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import TextFilter from "@cloudscape-design/components/text-filter";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";

import KpiCard from "../../commons/KpiCard";
import KpiCardGrid from "../../commons/KpiCardGrid";
import ProvenanceField from "../../commons/ProvenanceField";
import {
  ConnectedServicesTablePreferences,
  type ConnectedServicesPreferences,
  type ContentDisplayOption,
} from "../../commons/ConnectedServicesTablePreferences";
import type {} from "../../commons/tableStates";
import { useConnectedServicesCollection } from "../../commons/useConnectedServicesCollection";
import {
  getHeaderCounterText,
  getTextFilterCounterText,
} from "../../commons/tableI18n";
import { assertProvenance, type ProvenanceValue } from "../../../types";
import {
  fetchProducts,
  getSubscriptionsApiBase,
  SubscriptionsApiError,
  fetchAllSubscriptions,
  type AdminListSubscriptionsResponse,
  type ProductCatalogEntry,
  type ProductCatalogResponse,
} from "../../../api/subscriptionsClient";
import { DATA_CATEGORY_LABELS, PRODUCT_STATUS_LABELS, labelFor } from "./dataSharingFormat";

// ── Domain types ───────────────────────────────────────────────────────────────

export interface DataProductRow {
  /** Structural id — exempt from provenance wrapping per spec D4. */
  id: string;
  name: ProvenanceValue<string>;
  /** The catalog's product `status` code (`active`, `inactive`, `suspended`). */
  status: ProvenanceValue<string | null>;
  /** The product's data categories as labels, comma-separated. */
  dataCategory: ProvenanceValue<string>;
  /** Distinct VINs across the product's active subscriptions; absent without a usable roster. */
  vehicleCount: ProvenanceValue<number | null>;
}

/** Message shown in the table empty slot when the subscriptions API is not configured. */
export const NOT_CONFIGURED_EMPTY_TEXT =
  "Subscriptions API not configured — no product catalog available for this stage.";

// ── Constants ─────────────────────────────────────────────────────────────────

/** settleMarker — unique to this screen, asserted by registry-completeness P1. */
const SETTLE_MARKER = "cs-settle-data-products-partner-feed-table";

const STATUS_BADGE_COLORS: Readonly<Record<string, "green" | "red" | "grey">> = {
  active: "green",
  inactive: "grey",
  suspended: "red",
};

// ── Column definitions ────────────────────────────────────────────────────────

function buildColumnDefinitions(
  navigate: (path: string) => void,
): import("@cloudscape-design/components/table").TableProps.ColumnDefinition<DataProductRow>[] {
  return [
    {
      id: "name",
      header: "Product Name",
      cell: (item) => (
        <Link
          onFollow={(e) => {
            e.preventDefault();
            void navigate(`/sales/data-products/${item.id}`);
          }}
          href={`/sales/data-products/${item.id}`}
        >
          <ProvenanceField field={item.name} label="product_name" />
        </Link>
      ),
      sortingComparator: (a, b) => (a.name.value ?? "").localeCompare(b.name.value ?? ""),
    },
    {
      id: "dataCategory",
      header: "Data categories",
      cell: (item) => (
        <ProvenanceField field={item.dataCategory} label="product_data_category" />
      ),
    },
    {
      id: "status",
      header: "Status",
      cell: (item) => {
        assertProvenance(item.status, "product_status");
        if (item.status.provenance === "absent") {
          return <Box color="text-status-inactive"><em>—</em></Box>;
        }
        const status = item.status.value;
        if (status === null) return null;
        return (
          <Badge color={STATUS_BADGE_COLORS[status] ?? "grey"} data-testid={`product-status-${item.id}`}>
            {labelFor(PRODUCT_STATUS_LABELS, status)}
          </Badge>
        );
      },
    },
    {
      id: "vehicleCount",
      header: "Vehicles",
      cell: (item) => (
        <span data-testid={`product-vehicles-${item.id}`}>
          <ProvenanceField
            field={item.vehicleCount}
            label="product_vehicle_count"
            render={(v) => (v != null ? v.toLocaleString("en-US") : "—")}
          />
        </span>
      ),
      // Sort on the number, absent values last (sortingField would compare the wrapper objects).
      sortingComparator: (a, b) =>
        (a.vehicleCount.value ?? Number.POSITIVE_INFINITY) -
        (b.vehicleCount.value ?? Number.POSITIVE_INFINITY),
    },
    {
      id: "actions",
      header: "Actions",
      cell: (item) => (
        <SpaceBetween size="xs" direction="horizontal">
          <Link
            onFollow={(e) => {
              e.preventDefault();
              void navigate(`/sales/data-products/${item.id}`);
            }}
            href={`/sales/data-products/${item.id}`}
            data-testid={`product-detail-${item.id}`}
          >
            View
          </Link>
          <Link
            onFollow={(e) => {
              e.preventDefault();
              void navigate(`/sales/subscribers?product_id=${item.id}`);
            }}
            href={`/sales/subscribers?product_id=${item.id}`}
            data-testid={`product-subscribers-${item.id}`}
          >
            Subscribers
          </Link>
        </SpaceBetween>
      ),
    },
  ];
}

// ── Component ─────────────────────────────────────────────────────────────────

/** The product's data categories as labels ("Charging sessions, Precise location"). Exported for test. */
export function categoryLabels(entry: Pick<ProductCatalogEntry, "data_categories" | "data_category">): string {
  const codes =
    entry.data_categories && entry.data_categories.length > 0
      ? entry.data_categories
      : [entry.data_category];
  return codes.map((c) => labelFor(DATA_CATEGORY_LABELS, c)).join(", ");
}

/**
 * Project a live catalog entry into the row shape the table renders.
 *
 * `vehicles` is the product's distinct in-scope VIN count from the roster, or null
 * when the roster is unavailable or truncated; the row then marks it absent and the
 * cell reads "—", never 0. Exported for test.
 */
export function projectCatalogEntryToRow(
  entry: ProductCatalogEntry,
  vehicles: number | null = null,
): DataProductRow {
  const absent = <T,>(): { value: T | null; provenance: "absent" } => ({
    value: null,
    provenance: "absent" as const,
  });
  return {
    id: entry.product_id,
    name: { value: entry.name, provenance: "live" as const },
    status: entry.status ? { value: entry.status, provenance: "live" as const } : absent<string>(),
    dataCategory: { value: categoryLabels(entry), provenance: "live" as const },
    vehicleCount:
      vehicles === null ? absent<number>() : { value: vehicles, provenance: "live" as const },
  };
}

/**
 * Distinct VINs per product across active subscriptions, plus the platform-wide
 * distinct count and the active-subscription count. Null when there is no roster or
 * the server cut it short (`truncated`): a partial roster would undercount. Exported
 * for test.
 */
export function rosterFigures(
  roster: AdminListSubscriptionsResponse | null,
): { byProduct: ReadonlyMap<string, number>; vehicles: number; activeSubscriptions: number } | null {
  if (roster === null || roster.truncated) return null;
  const perProduct = new Map<string, Set<string>>();
  const all = new Set<string>();
  let activeSubscriptions = 0;
  for (const sub of roster.subscriptions) {
    if (sub.state !== "active") continue;
    activeSubscriptions += 1;
    const vins = perProduct.get(sub.product_id) ?? new Set<string>();
    for (const vin of sub.vehicle_scope ?? []) {
      vins.add(vin);
      all.add(vin);
    }
    perProduct.set(sub.product_id, vins);
  }
  const byProduct = new Map<string, number>();
  for (const [pid, vins] of perProduct) byProduct.set(pid, vins.size);
  return { byProduct, vehicles: all.size, activeSubscriptions };
}

/** Products whose catalog status is `active`, or null when any status is absent. Exported for test. */
export function countActive(rows: readonly DataProductRow[]): number | null {
  if (rows.some((r) => r.status.value === null || r.status.value === undefined)) return null;
  return rows.filter((r) => r.status.value === "active").length;
}

/** Products whose consent requirement is explicit purpose consent (spec D7). Exported for test. */
export function countExplicitConsent(entries: readonly ProductCatalogEntry[]): number {
  return entries.filter((e) => e.consent_requirement === "explicit_purpose").length;
}

/** Caption on a roster KPI when the roster can't be read. */
export const ROSTER_UNAVAILABLE_CAPTION = "Subscriber roster unavailable";

/** Caption on a roster KPI when the server cut the roster short. */
export const ROSTER_TRUNCATED_CAPTION = "Roster too large to count here";

/** Table description: what every row carries. */
export const DATA_PRODUCTS_TABLE_DESCRIPTION =
  "The data products this platform offers to subscribers, with each product's data categories, status and the vehicles in its active subscriptions.";

/**
 * DataProductsView renders:
 * - KPI strip (active products, active subscriptions, vehicles in scope, products
 *   needing explicit consent).
 * - Product table with filterable, paginated data products.
 * - Cross-link to Consent & Privacy.
 */
const DataProductsView: React.FC = () => {
  const navigate = useNavigate();

  // ── Live catalog fetch ────────────────────────────────────────────────────
  //
  // `null` = not yet fetched or unavailable; `[]` is legitimate (empty
  // catalog). Sample rows appear only when no endpoint is configured; a
  // configured stage shows the table's loading state until the read settles.

  const [catalogEntries, setCatalogEntries] = useState<readonly ProductCatalogEntry[] | null>(null);
  // Operator roster for the vehicle and subscription figures. "unavailable" when the
  // read failed; a truncated roster is kept and treated as unusable by rosterFigures.
  const [roster, setRoster] = useState<AdminListSubscriptionsResponse | null>(null);
  const [rosterState, setRosterState] = useState<"loading" | "ready" | "unavailable">("loading");
  // "fixture"     — no subscriptions endpoint configured for this stage.
  // "unavailable" — an endpoint IS configured and the read failed (e.g. a 403).
  // The two used to share one "not configured" badge, so a refused call read as
  // missing setup. issues/2026-10-02-cs-operator-screens-call-subscriber-only-routes/.
  const [dataSource, setDataSource] = useState<
    "live" | "fixture" | "loading" | "unavailable"
  >("loading");
  // HTTP status of the failed read, when there was one (null for a network error).
  const [unavailableStatus, setUnavailableStatus] = useState<number | null>(null);


  // Table preferences — page size + column visibility. Persists in local state
  // for the session; wired spec will hoist to a shared preferences store.
  const [preferences, setPreferences] = useState<ConnectedServicesPreferences>({
    pageSize: 25,
    contentDisplay: [
      { id: "name", visible: true },
      { id: "dataCategory", visible: true },
      { id: "status", visible: true },
      { id: "vehicleCount", visible: true },
      { id: "actions", visible: true },
    ],
  });

  const visibleContentOptions: ContentDisplayOption[] = useMemo(
    () => [
      { id: "name", label: "Product Name", alwaysVisible: true },
      { id: "dataCategory", label: "Data categories" },
      { id: "status", label: "Status" },
      { id: "vehicleCount", label: "Vehicles" },
      { id: "actions", label: "Actions" },
    ],
    [],
  );

  useEffect(() => {
    let cancelled = false;
    (async () => {
      // Decide "configured?" before fetching, so a missing runtime config (the
      // only way getRuntimeConfig throws) reads as not configured, and every
      // failure after this point reads as unavailable.
      let configured: boolean;
      try {
        configured = getSubscriptionsApiBase() !== null;
      } catch {
        configured = false;
      }
      if (!configured) {
        if (!cancelled) {
          setDataSource("fixture");
          setRosterState("unavailable");
        }
        return;
      }
      // The roster is read alongside the catalog; its failure only blanks the
      // vehicle and subscription figures, never the catalog.
      void fetchAllSubscriptions()
        .then((r) => {
          if (cancelled) return;
          setRoster(r);
          setRosterState(r === null ? "unavailable" : "ready");
        })
        .catch(() => {
          if (!cancelled) setRosterState("unavailable");
        });
      try {
        const catalog: ProductCatalogResponse | null = await fetchProducts();
        if (cancelled) return;
        if (catalog === null) {
          // No endpoint configured — degrade to fixture without error.
          setDataSource("fixture");
          return;
        }
        setCatalogEntries(catalog.products);
        setDataSource("live");
      } catch (e) {
        if (cancelled) return;
        // A configured catalog that cannot be read is reported as such. It does
        // NOT fall back to the fixture: sample rows under a configured endpoint
        // would present invented products as this platform's catalog.
        setUnavailableStatus(e instanceof SubscriptionsApiError ? e.status : null);
        setDataSource("unavailable");
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const unavailable = dataSource === "unavailable";
  // When no endpoint is configured (`dataSource === "fixture"`), rowSource is
  // empty; the table shows the not-configured message in its empty slot.
  const figures = useMemo(
    () => (rosterState === "ready" ? rosterFigures(roster) : null),
    [roster, rosterState],
  );
  const rowSource: DataProductRow[] = useMemo(
    () =>
      (catalogEntries ?? []).map((e) =>
        projectCatalogEntryToRow(e, figures ? (figures.byProduct.get(e.product_id) ?? 0) : null),
      ),
    [catalogEntries, figures],
  );

  const unavailableLabel =
    unavailableStatus !== null
      ? `Catalog unavailable (HTTP ${unavailableStatus})`
      : "Catalog unavailable";

  /** KPI text: an em dash while loading, unavailable, or not configured — never a zero. */
  const kpi = (value: string): string =>
    unavailable || dataSource === "loading" || dataSource === "fixture" ? "—" : value;

  // ── KPI derivations ───────────────────────────────────────────────────────

  const settled = !unavailable && dataSource !== "loading" && dataSource !== "fixture";
  const activeCount = countActive(rowSource);
  const explicitCount = countExplicitConsent(catalogEntries ?? []);
  const rosterSettled = settled && rosterState !== "loading";

  /** Caption for a roster KPI: why it has no figure, or its usual caption. */
  const rosterCaption = (usual: string): string => {
    if (!rosterSettled || figures !== null) return usual;
    if (rosterState === "ready" && roster?.truncated) return ROSTER_TRUNCATED_CAPTION;
    return ROSTER_UNAVAILABLE_CAPTION;
  };
  const rosterValue = (n: number | undefined): string =>
    rosterSettled && figures !== null && n !== undefined ? n.toLocaleString("en-US") : "—";

  // ── Collection ────────────────────────────────────────────────────────────

  const handleClearFilter = useCallback(() => {
    collection.actions.setFiltering("");
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const collection = useConnectedServicesCollection<DataProductRow>(
    rowSource,
    {
      resourceName: "data products",
      pageSize: preferences.pageSize ?? 25,
      onClearFilter: handleClearFilter,
    },
  );

  const { items, filteredItemsCount, collectionProps, filterProps, paginationProps } =
    collection;

  // ── Column definitions ────────────────────────────────────────────────────

  const columnDefs = useMemo(() => buildColumnDefinitions(navigate), [navigate]);

  // Apply column-visibility preferences to the underlying column definitions.
  const visibleColumnDefs = useMemo(() => {
    const displayIds = new Set(
      (preferences.contentDisplay ?? []).filter((c) => c.visible).map((c) => c.id),
    );
    // If no preferences are set yet, show every column.
    if (displayIds.size === 0) return columnDefs;
    return columnDefs.filter((col) => col.id && displayIds.has(col.id));
  }, [columnDefs, preferences.contentDisplay]);

  // ── Render ────────────────────────────────────────────────────────────────

  return (
    <SpaceBetween size="l">
      {/* settleMarker — unique to this screen, required by registry-completeness P1.
          A portal-wide CSS rule ([data-settle-marker] + *) neutralises the top
          margin SpaceBetween would otherwise apply to the next visible child;
          see PageHeader.css for the rationale. */}
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="data-products-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      {/* KPI strip */}
      <KpiCardGrid>
        <KpiCard
          label="Active products"
          value={settled && activeCount !== null ? kpi(String(activeCount)) : "—"}
          color={settled && activeCount !== null ? "text-status-success" : "text-body-secondary"}
          captions={["Products in the catalog that subscribers can use"]}
        />
        <KpiCard
          label="Active subscriptions"
          value={rosterValue(figures?.activeSubscriptions)}
          color={rosterSettled && figures !== null ? "text-status-info" : "text-body-secondary"}
          captions={[rosterCaption("Subscriptions in the active state")]}
        />
        <KpiCard
          label="Vehicles in scope"
          value={rosterValue(figures?.vehicles)}
          color={rosterSettled && figures !== null ? "text-status-info" : "text-body-secondary"}
          captions={[rosterCaption("Distinct vehicles across active subscriptions")]}
        />
        <KpiCard
          label="Need explicit consent"
          value={settled ? kpi(String(explicitCount)) : "—"}
          color="text-body-secondary"
          captions={["Products whose data needs explicit consent for its purpose"]}
        />
      </KpiCardGrid>

      {unavailable && (
        <Alert
          type="error"
          header="Could not read the product catalog"
          data-testid="data-products-unavailable-alert"
        >
          {unavailableStatus === 403
            ? "The subscriptions API refused this account (HTTP 403). No products are shown rather than sample ones."
            : `The subscriptions API could not be read${unavailableStatus !== null ? ` (HTTP ${unavailableStatus})` : ""}. No products are shown rather than sample ones.`}
        </Alert>
      )}

      {/* Product table */}
      <Table
        {...collectionProps}
        empty={
          dataSource === "fixture"
            ? (
              <Box
                textAlign="center"
                data-testid="data-products-not-configured-empty"
              >
                {NOT_CONFIGURED_EMPTY_TEXT}
              </Box>
            )
            : collectionProps.empty
        }
        variant="container"
        data-testid="data-products-table"
        columnDefinitions={visibleColumnDefs}
        items={items}
        loading={dataSource === "loading"}
        loadingText="Loading data products"
        stickyHeader={true}
        resizableColumns={true}
        // Wrap rather than truncate: product names and category lists ("Vehicle telemetry,
        // Precise location, Driving behavior") are cut off at the default column widths.
        wrapLines={true}
        enableKeyboardNavigation={true}
        header={
          <Header
            counter={getHeaderCounterText(
              filteredItemsCount,
              rowSource.length,
            )}
            description={DATA_PRODUCTS_TABLE_DESCRIPTION}
            actions={
              <SpaceBetween size="xs" direction="horizontal">
                <Badge
                  color={
                    dataSource === "live" ? "green" : unavailable ? "red" : "grey"
                  }
                  data-testid="data-products-datasource-indicator"
                >
                  {dataSource === "live"
                    ? "Live catalog"
                    : dataSource === "loading"
                    ? "Loading…"
                    : unavailable
                    ? unavailableLabel
                    : "Not configured"}
                </Badge>
              </SpaceBetween>
            }
            data-testid="data-products-table-header"
          >
            Data Products
          </Header>
        }
        filter={
          <TextFilter
            {...filterProps}
            filteringPlaceholder="Find data products"
            countText={getTextFilterCounterText(
              filteredItemsCount ?? rowSource.length,
              rowSource.length,
            )}
          />
        }
        pagination={<Pagination {...paginationProps} />}
        preferences={
          <ConnectedServicesTablePreferences
            preferences={preferences}
            onConfirm={setPreferences}
            visibleContentOptions={visibleContentOptions}
            resourceName="data products"
          />
        }
        footer={
          <Box textAlign="center">
            <Link
              href="/compliance/consent"
              data-testid="consent-privacy-cross-link"
            >
              Manage consent for third-party data sharing →
            </Link>
          </Box>
        }
      />


    </SpaceBetween>
  );
};

export default DataProductsView;
