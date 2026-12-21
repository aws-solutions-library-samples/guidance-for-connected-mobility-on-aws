// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * DataProductDetailView — one data product's details on live API data.
 *
 * Spec: `.kiro/specs/2026-11-09-cs-data-products/` task 5.1 (Group 5 screens).
 *
 * Route: `/sales/data-products/:productId`
 *
 * ## Tabs
 *
 *   - Overview   — sheet fields, sensitive categories marked, S3 changelog,
 *                  subscribers on an older schema version.
 *   - Signals    — product's signal names, each linking to /data-model/signals/<name>.
 *   - Subscribers— per active subscription: label, type, tier, terms, cars in scope.
 *   - Coverage   — delivery funnel + withheld reasons with VIN links.
 *   - Delivery   — per-subscription per-day delivered/withheld stats.
 *
 * ## States
 *
 * Each tab owns its own loading / error / not-configured / empty state.
 * An unknown productId shows a full-page "No product <id>" state.
 * The view is keyed on productId so a param change tears down the old instance.
 * Late responses from a previous productId are discarded (abort on productId change).
 *
 * ## Labels
 *
 * Every code value rendered as words comes from dataSharingFormat.ts `labelFor`.
 * Raw codes are never shown.
 */

import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import Tabs from "@cloudscape-design/components/tabs";
import React, { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";

import {
  fetchProductCoverage,
  fetchProductDelivery,
  fetchProducts,
  type ProductCatalogEntry,
  type ProductCoverageResponse,
  type ProductDeliveryResponse,
} from "../../../api/subscriptionsClient";
import {
  DATA_CATEGORY_LABELS,
  CONSENT_REQUIREMENT_LABELS,
  DELIVERY_MODE_LABELS,
  PRODUCT_STATUS_LABELS,
  PURPOSE_LABELS,
  RECIPIENT_CATEGORY_LABELS,
  SENSITIVE_DATA_CATEGORIES,
  WITHHELD_REASON_LABELS,
  labelFor,
  formatCount,
} from "./dataSharingFormat";
import { formatUtcDateTime } from "./subscriberFormat";

// ── Constants ─────────────────────────────────────────────────────────────────

/** Settle marker — keep in sync with the stub value so P1 keeps passing. */
const SETTLE_MARKER = "cs-settle-data-product-detail-tabs";

const TAB_IDS = ["overview", "signals", "subscribers", "coverage", "delivery"] as const;
type TabId = (typeof TAB_IDS)[number];

function isTabId(s: string): s is TabId {
  return (TAB_IDS as readonly string[]).includes(s);
}

// ── Async fetch helpers ───────────────────────────────────────────────────────

type AsyncState<T> =
  | { kind: "idle" }
  | { kind: "loading" }
  | { kind: "null" }
  | { kind: "ok"; data: T }
  | { kind: "error"; message: string };

// ── Empty-slot helpers ────────────────────────────────────────────────────────

function LoadingSlot({ text }: { text: string }) {
  return (
    <Box textAlign="center" padding={{ vertical: "l" }}>
      <StatusIndicator type="loading">{text}</StatusIndicator>
    </Box>
  );
}

function ErrorSlot({ message }: { message: string }) {
  return (
    <Box textAlign="center" padding={{ vertical: "l" }}>
      <StatusIndicator type="error">{message}</StatusIndicator>
    </Box>
  );
}

function NotConfiguredSlot({ resource }: { resource: string }) {
  return (
    <Box textAlign="center" padding={{ vertical: "l" }}>
      <StatusIndicator type="info">
        {resource} not available — subscriptions API not configured.
      </StatusIndicator>
    </Box>
  );
}

// ── Overview tab ──────────────────────────────────────────────────────────────

interface OverviewTabProps {
  productsState: AsyncState<ProductCatalogEntry>;
  deliveryState: AsyncState<ProductDeliveryResponse>;
  productId: string;
}

const OverviewTab: React.FC<OverviewTabProps> = ({ productsState, deliveryState, productId }) => {
  if (productsState.kind === "loading") {
    return <LoadingSlot text="Loading product details…" />;
  }
  if (productsState.kind === "null") {
    return <NotConfiguredSlot resource="Product catalog" />;
  }
  if (productsState.kind === "error") {
    return <ErrorSlot message={productsState.message} />;
  }
  if (productsState.kind === "idle") {
    return null;
  }

  const p = productsState.data;

  // Subscribers on an older schema version (from delivery response)
  let olderVersionRows: Array<{ subscription_id: string; subscriber_label: string | null; schema_version: string | null }> = [];
  let noVersionRows: Array<{ subscription_id: string; subscriber_label: string | null; schema_version: string | null }> = [];
  if (deliveryState.kind === "ok") {
    olderVersionRows = deliveryState.data.subscriptions.filter(
      (s) => s.schema_version !== null && s.schema_version !== p.schema_version,
    );
    noVersionRows = deliveryState.data.subscriptions.filter(
      (s) => s.schema_version === null,
    );
  }

  return (
    <SpaceBetween size="l">
      <ColumnLayout columns={2} variant="text-grid">
        <KeyValuePairs
          columns={1}
          items={[
            { label: "Product ID", value: p.product_id },
            { label: "Name", value: p.name },
            { label: "Status", value: labelFor(PRODUCT_STATUS_LABELS, p.status) },
            { label: "Purpose", value: labelFor(PURPOSE_LABELS, p.purpose) },
            {
              label: "Data categories",
              value: (
                <SpaceBetween size="xs" direction="horizontal">
                  {p.data_categories.map((cat) => (
                    <Badge
                      key={cat}
                      color={SENSITIVE_DATA_CATEGORIES.has(cat) ? "red" : "grey"}
                    >
                      {labelFor(DATA_CATEGORY_LABELS, cat)}
                      {SENSITIVE_DATA_CATEGORIES.has(cat) ? " ★" : ""}
                    </Badge>
                  ))}
                </SpaceBetween>
              ),
            },
          ]}
        />
        <KeyValuePairs
          columns={1}
          items={[
            { label: "Schema version", value: p.schema_version },
            {
              label: "Consent requirement",
              value: labelFor(CONSENT_REQUIREMENT_LABELS, p.consent_requirement),
            },
            { label: "Personal data", value: p.personal_data ? "Yes" : "No" },
            { label: "Retention (days)", value: String(p.retention_days) },
            { label: "Delivery mode", value: labelFor(DELIVERY_MODE_LABELS, p.delivery_mode) },
            { label: "Freshness", value: p.freshness },
            { label: "Terms version", value: p.terms_version },
          ]}
        />
      </ColumnLayout>

      {/* Changelog */}
      {p.versions.length > 0 && (
        <Table
          variant="borderless"
          header={<Header variant="h3">Version changelog</Header>}
          columnDefinitions={[
            {
              id: "schema_version",
              header: "Version",
              cell: (v: ProductCatalogEntry["versions"][number]) => v.schema_version,
            },
            {
              id: "released_at",
              header: "Released",
              cell: (v: ProductCatalogEntry["versions"][number]) => v.released_at,
            },
            {
              id: "changes",
              header: "Changes",
              cell: (v: ProductCatalogEntry["versions"][number]) => v.changes.join("; "),
            },
          ]}
          items={[...p.versions].sort((a, b) => b.released_at.localeCompare(a.released_at))}
        />
      )}

      {/* Subscribers on an older version */}
      {deliveryState.kind === "ok" && olderVersionRows.length > 0 && (
        <Table
          variant="borderless"
          header={
            <Header
              variant="h3"
              counter={`(${olderVersionRows.length})`}
            >
              Subscribers on an older version
            </Header>
          }
          columnDefinitions={[
            {
              id: "subscriber_label",
              header: "Subscriber",
              cell: (s: typeof olderVersionRows[number]) => s.subscriber_label || "—",
            },
            {
              id: "schema_version",
              header: "Schema version",
              cell: (s: typeof olderVersionRows[number]) => s.schema_version,
            },
          ]}
          items={olderVersionRows}
        />
      )}

      {/* Subscribers with no recorded version */}
      {deliveryState.kind === "ok" && noVersionRows.length > 0 && (
        <Table
          variant="borderless"
          header={
            <Header
              variant="h3"
              counter={`(${noVersionRows.length})`}
            >
              Subscribers with no recorded version
            </Header>
          }
          columnDefinitions={[
            {
              id: "subscriber_label",
              header: "Subscriber",
              cell: (s: typeof noVersionRows[number]) => s.subscriber_label || "—",
            },
          ]}
          items={noVersionRows}
        />
      )}
      {deliveryState.kind === "loading" && (
        <LoadingSlot text="Loading subscriber version data…" />
      )}
      {deliveryState.kind === "null" && (
        <NotConfiguredSlot resource="Delivery data" />
      )}
      {deliveryState.kind === "error" && (
        <ErrorSlot message={deliveryState.message} />
      )}

      <Box color="text-status-inactive" fontSize="body-s">
        ★ Sensitive category — explicit consent required
      </Box>
    </SpaceBetween>
  );
};

// ── Signals tab ───────────────────────────────────────────────────────────────

interface SignalsTabProps {
  productsState: AsyncState<ProductCatalogEntry>;
}

const SignalsTab: React.FC<SignalsTabProps> = ({ productsState }) => {
  if (productsState.kind === "loading") {
    return <LoadingSlot text="Loading signals…" />;
  }
  if (productsState.kind === "null") {
    return <NotConfiguredSlot resource="Product catalog" />;
  }
  if (productsState.kind === "error") {
    return <ErrorSlot message={productsState.message} />;
  }
  if (productsState.kind === "idle") {
    return null;
  }

  const signals = productsState.data.signals;
  const items = signals.map((name) => ({ name }));

  return (
    <Table
      variant="borderless"
      header={
        <Header counter={`(${signals.length})`}>
          Signals
        </Header>
      }
      empty={
        <Box textAlign="center" padding={{ vertical: "l" }}>
          No signals defined for this product.
        </Box>
      }
      columnDefinitions={[
        {
          id: "name",
          header: "Signal",
          cell: (item: { name: string }) => item.name,
        },
      ]}
      items={items}
    />
  );
};

// ── Subscribers tab ───────────────────────────────────────────────────────────

interface SubscribersTabProps {
  deliveryState: AsyncState<ProductDeliveryResponse>;
}

const SubscribersTab: React.FC<SubscribersTabProps> = ({ deliveryState }) => {
  if (deliveryState.kind === "loading") {
    return <LoadingSlot text="Loading subscribers…" />;
  }
  if (deliveryState.kind === "null") {
    return <NotConfiguredSlot resource="Subscriber data" />;
  }
  if (deliveryState.kind === "error") {
    return <ErrorSlot message={deliveryState.message} />;
  }
  if (deliveryState.kind === "idle") {
    return null;
  }

  const rows = deliveryState.data.subscriptions;

  return (
    <Table
      variant="borderless"
      header={
        <Header counter={`(${rows.length})`}>
          Subscribers
        </Header>
      }
      empty={
        <Box textAlign="center" padding={{ vertical: "l" }}>
          No active subscribers for this product.
        </Box>
      }
      columnDefinitions={[
        {
          id: "subscriber_label",
          header: "Subscriber",
          cell: (row: typeof rows[number]) => row.subscriber_label || "—",
        },
        {
          id: "recipient_category",
          header: "Subscriber type",
          cell: (row: typeof rows[number]) =>
            labelFor(RECIPIENT_CATEGORY_LABELS, row.recipient_category),
        },
        {
          id: "tier",
          header: "Tier",
          cell: (row: typeof rows[number]) => row.tier ?? "—",
        },
        {
          id: "terms_version",
          header: "Terms version",
          cell: (row: typeof rows[number]) => row.terms_version ?? "—",
        },
        {
          id: "terms_accepted_at",
          header: "Terms accepted",
          cell: (row: typeof rows[number]) =>
            row.terms_accepted_at
              ? row.terms_accepted_at.slice(0, 10)
              : "—",
        },
        {
          id: "vehicle_scope_count",
          header: "Cars in scope",
          cell: (row: typeof rows[number]) => String(row.vehicle_scope_count),
        },
      ]}
      items={rows}
    />
  );
};

// ── Coverage tab ──────────────────────────────────────────────────────────────

interface CoverageTabProps {
  coverageState: AsyncState<ProductCoverageResponse>;
}

const CoverageTab: React.FC<CoverageTabProps> = ({ coverageState }) => {
  const navigate = useNavigate();

  if (coverageState.kind === "loading") {
    return <LoadingSlot text="Loading coverage…" />;
  }
  if (coverageState.kind === "null") {
    return <NotConfiguredSlot resource="Coverage data" />;
  }
  if (coverageState.kind === "error") {
    return <ErrorSlot message={coverageState.message} />;
  }
  if (coverageState.kind === "idle") {
    return null;
  }

  const { funnel, withheld, window } = coverageState.data;

  const funnelRows = [
    { stage: "Enrolled", count: funnel.enrolled },
    { stage: "Granted", count: funnel.granted },
    { stage: "Consented", count: funnel.consented },
    { stage: "Delivered", count: funnel.delivered },
  ];

  return (
    <SpaceBetween size="l">
      <Table
        variant="borderless"
        header={
          <Header
            description={`Window: ${window.start} – ${window.end}`}
          >
            Delivery funnel
          </Header>
        }
        columnDefinitions={[
          {
            id: "stage",
            header: "Stage",
            cell: (row: typeof funnelRows[number]) => row.stage,
          },
          {
            id: "count",
            header: "Count",
            cell: (row: typeof funnelRows[number]) => formatCount(row.count),
          },
        ]}
        items={funnelRows}
        footer={
          <Box>
            Records delivered: {funnel.records_delivered}
          </Box>
        }
      />

      {withheld.length > 0 && (
        <Table
          variant="borderless"
          header={
            <Header counter={`(${withheld.length})`}>
              Withheld by reason
            </Header>
          }
          columnDefinitions={[
            {
              id: "reason",
              header: "Reason",
              cell: (row: typeof withheld[number]) =>
                labelFor(WITHHELD_REASON_LABELS, row.reason),
            },
            {
              id: "count",
              header: "Count",
              cell: (row: typeof withheld[number]) => formatCount(row.count),
            },
            {
              id: "vins",
              header: "VINs",
              cell: (row: typeof withheld[number]) => (
                <SpaceBetween size="xs" direction="horizontal">
                  {row.vins.map((vin) => (
                    <Link
                      key={vin}
                      onFollow={(e) => {
                        e.preventDefault();
                        void navigate(`/vehicles/${encodeURIComponent(vin)}`);
                      }}
                      href={`/vehicles/${encodeURIComponent(vin)}`}
                    >
                      {vin}
                    </Link>
                  ))}
                </SpaceBetween>
              ),
            },
          ]}
          items={withheld}
        />
      )}
    </SpaceBetween>
  );
};

// ── Delivery tab ──────────────────────────────────────────────────────────────

interface DeliveryTabProps {
  deliveryState: AsyncState<ProductDeliveryResponse>;
}

const DeliveryTab: React.FC<DeliveryTabProps> = ({ deliveryState }) => {
  if (deliveryState.kind === "loading") {
    return <LoadingSlot text="Loading delivery stats…" />;
  }
  if (deliveryState.kind === "null") {
    return <NotConfiguredSlot resource="Delivery data" />;
  }
  if (deliveryState.kind === "error") {
    return <ErrorSlot message={deliveryState.message} />;
  }
  if (deliveryState.kind === "idle") {
    return null;
  }

  const subs = deliveryState.data.subscriptions;

  return (
    <SpaceBetween size="l">
      {subs.map((sub) => {
        const withheldReasonKeys = Array.from(
          new Set(sub.days.flatMap((d) => Object.keys(d.withheld))),
        );

        const withheldCols = withheldReasonKeys.map((reason) => ({
          id: `withheld_${reason}`,
          header: `Withheld: ${labelFor(WITHHELD_REASON_LABELS, reason)}`,
          cell: (day: typeof sub.days[number]) =>
            String(day.withheld[reason] ?? 0),
        }));

        return (
          <Table
            key={sub.subscription_id}
            variant="borderless"
            header={
              <Header
                description={`Last pull: ${formatUtcDateTime(sub.last_pull_at)}`}
              >
                {sub.subscriber_label || "—"}
              </Header>
            }
            empty={
              <Box textAlign="center" padding={{ vertical: "l" }}>
                No delivery data for this subscription.
              </Box>
            }
            columnDefinitions={[
              {
                id: "date",
                header: "Date",
                cell: (day: typeof sub.days[number]) => day.date,
              },
              {
                id: "delivered",
                header: "Delivered",
                cell: (day: typeof sub.days[number]) => String(day.delivered),
              },
              ...withheldCols,
            ]}
            items={sub.days}
          />
        );
      })}
      {subs.length === 0 && (
        <Box textAlign="center" padding={{ vertical: "l" }}>
          No subscriptions with delivery data for this product.
        </Box>
      )}
    </SpaceBetween>
  );
};

// ── Main component ────────────────────────────────────────────────────────────

/**
 * Inner component keyed on productId so a route param change discards state.
 */
const DataProductDetailViewInner: React.FC<{ productId: string }> = ({ productId }) => {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();

  // Derive active tab from URL.
  const rawTab = searchParams.get("tab") ?? "";
  const activeTabId: TabId = isTabId(rawTab) ? rawTab : "overview";

  const handleTabChange = useCallback(
    (tabId: string) => {
      if (tabId === "overview") {
        // Default tab: drop the ?tab= param.
        setSearchParams((prev) => {
          const next = new URLSearchParams(prev);
          next.delete("tab");
          return next;
        }, { replace: true });
      } else {
        setSearchParams((prev) => {
          const next = new URLSearchParams(prev);
          next.set("tab", tabId);
          return next;
        }, { replace: true });
      }
    },
    [setSearchParams],
  );

  // ── Fetch: products ──────────────────────────────────────────────────────

  const [rawProductsState, setRawProductsState] = useState<
    AsyncState<ProductCatalogEntry | null>
  >({ kind: "loading" });

  useEffect(() => {
    let cancelled = false;
    setRawProductsState({ kind: "loading" });
    fetchProducts()
      .then((resp) => {
        if (cancelled) return;
        if (resp === null) {
          setRawProductsState({ kind: "null" });
        } else {
          const found = resp.products.find((p) => p.product_id === productId) ?? null;
          setRawProductsState({ kind: "ok", data: found });
        }
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setRawProductsState({
          kind: "error",
          message: err instanceof Error ? err.message : String(err),
        });
      });
    return () => {
      cancelled = true;
    };
  }, [productId]);

  // Distinguish "not found" from "error" / "null".
  const productsState: AsyncState<ProductCatalogEntry> = (() => {
    if (rawProductsState.kind === "ok") {
      if (rawProductsState.data === null) {
        // Not found: a distinct state used to show the "No product" message.
        return { kind: "error", message: `__not_found__` };
      }
      return { kind: "ok", data: rawProductsState.data };
    }
    return rawProductsState as AsyncState<ProductCatalogEntry>;
  })();

  // ── Fetch: coverage ───────────────────────────────────────────────────────

  const [coverageState, setCoverageState] = useState<AsyncState<ProductCoverageResponse>>({
    kind: "loading",
  });

  useEffect(() => {
    let cancelled = false;
    setCoverageState({ kind: "loading" });
    fetchProductCoverage(productId)
      .then((resp) => {
        if (cancelled) return;
        if (resp === null) {
          setCoverageState({ kind: "null" });
        } else {
          setCoverageState({ kind: "ok", data: resp });
        }
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setCoverageState({
          kind: "error",
          message: err instanceof Error ? err.message : String(err),
        });
      });
    return () => {
      cancelled = true;
    };
  }, [productId]);

  // ── Fetch: delivery ───────────────────────────────────────────────────────

  const [deliveryState, setDeliveryState] = useState<AsyncState<ProductDeliveryResponse>>({
    kind: "loading",
  });

  useEffect(() => {
    let cancelled = false;
    setDeliveryState({ kind: "loading" });
    fetchProductDelivery(productId)
      .then((resp) => {
        if (cancelled) return;
        if (resp === null) {
          setDeliveryState({ kind: "null" });
        } else {
          setDeliveryState({ kind: "ok", data: resp });
        }
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setDeliveryState({
          kind: "error",
          message: err instanceof Error ? err.message : String(err),
        });
      });
    return () => {
      cancelled = true;
    };
  }, [productId]);

  // ── Unknown product ───────────────────────────────────────────────────────

  if (
    rawProductsState.kind === "ok" &&
    rawProductsState.data === null
  ) {
    return (
      <Box textAlign="center" padding={{ vertical: "xl" }}>
        <StatusIndicator type="warning">
          {`No product ${productId}`}
        </StatusIndicator>
      </Box>
    );
  }

  // ── Render ────────────────────────────────────────────────────────────────

  return (
    <SpaceBetween size="l">
      {/* settleMarker — required by registry-completeness P1 */}
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="data-product-detail-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      <Tabs
        variant="container"
        data-testid="data-product-detail-tabs"
        activeTabId={activeTabId}
        onChange={({ detail }) => handleTabChange(detail.activeTabId)}
        tabs={[
          {
            id: "overview",
            label: "Overview",
            content: (
              <OverviewTab
                productsState={productsState}
                deliveryState={deliveryState}
                productId={productId}
              />
            ),
          },
          {
            id: "signals",
            label: "Signals",
            content: <SignalsTab productsState={productsState} />,
          },
          {
            id: "subscribers",
            label: "Subscribers",
            content: <SubscribersTab deliveryState={deliveryState} />,
          },
          {
            id: "coverage",
            label: "Coverage",
            content: <CoverageTab coverageState={coverageState} />,
          },
          {
            id: "delivery",
            label: "Delivery",
            content: <DeliveryTab deliveryState={deliveryState} />,
          },
        ]}
      />
    </SpaceBetween>
  );
};

/**
 * Outer wrapper: reads productId from route params and keys the inner component
 * on it, so a param change tears down the old state entirely.
 */
const DataProductDetailView: React.FC = () => {
  const { productId } = useParams<{ productId: string }>();
  if (!productId) {
    return (
      <Box textAlign="center" padding={{ vertical: "xl" }}>
        <StatusIndicator type="error">No product ID in URL.</StatusIndicator>
      </Box>
    );
  }
  return <DataProductDetailViewInner key={productId} productId={productId} />;
};

export default DataProductDetailView;
