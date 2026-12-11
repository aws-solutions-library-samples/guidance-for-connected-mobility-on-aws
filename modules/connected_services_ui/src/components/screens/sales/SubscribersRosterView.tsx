// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * SubscribersRosterView — the subscribers consuming data products from this platform,
 * with their real enrolled-VIN counts.
 *
 * Route: `/sales/subscribers` (nav: Sales & Subscriptions).
 *
 * ## Real data as of 2026-09-14 — this screen was entirely fabricated before
 *
 * It shipped with a hardcoded `STUB_SUBSCRIBERS` array of five invented organisations
 * (Acme Fleet Analytics, Northwind Insurance Group, Trailhead Charging Networks, Meridian
 * Research Institute, Wayfarer Logistics) carrying invented VIN counts, `last_pull`
 * timestamps and quota states. Meanwhile the real subscription plane already existed in
 * `api/subscriptionsClient.ts` and was already being consumed by DataProductsView.
 * This view now reads it.
 *
 * ## The data source: `GET /admin/subscriptions` (changed 2026-10-02)
 *
 * This screen first read `GET /subscriptions` and `GET /vehicles/available`. Both are
 * caller-scoped and accept only the `subscriber` group, while every portal user holds
 * `connected-services`. So an operator was refused (a visible 403), and a user holding
 * both groups saw only their OWN subscriptions — never the platform's. See
 * issues/2026-10-02-cs-operator-screens-call-subscriber-only-routes/.
 *
 * It now reads the operator-only `GET /admin/subscriptions`, which lists every
 * subscription on the platform. Do NOT add invented rows to make it look fuller — that
 * is the defect the 2026-09-14 rewrite removed.
 *
 * ## The counts
 *
 * - **VINs enrolled** — the union of `vehicle_scope` across all subscriptions. A union,
 *   not a sum of `vehicle_scope_count`, because two subscriptions to different products
 *   can cover the same VIN and summing would double-count it.
 * - "Available to enroll" and "VINs produced" were removed with the move. They came from
 *   `GET /vehicles/available`, which is scoped to one subscriber's `custom:customerIds`
 *   claim, so they have no meaning on a platform-wide roster.
 *
 * When the server stops at its row cap it says `truncated: true`; the screen then marks
 * every count as a lower bound (`≥`) rather than presenting a partial roster as complete.
 */

import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import CopyToClipboard from "@cloudscape-design/components/copy-to-clipboard";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import TextFilter from "@cloudscape-design/components/text-filter";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";

import KpiCard from "../../commons/KpiCard";
import { describeLoadError, formatUtcDate, shortId, STATE_COLOR } from "./subscriberFormat";
import KpiCardGrid from "../../commons/KpiCardGrid";
import {
  fetchAllSubscriptions,
  type SubscriptionRow,
} from "../../../api/subscriptionsClient";

// ── Constants ─────────────────────────────────────────────────────────────────

const SETTLE_MARKER = "cs-settle-subscribers-roster-table";

type FetchStatus = "loading" | "ready" | "unavailable" | "error";

// ── Derived row shape ─────────────────────────────────────────────────────────

interface SubscriberRow {
  /** Real consumer identifier (a Cognito `sub`) from the subscriptions API. */
  readonly consumerId: string;
  /** Distinct product ids across this consumer's subscriptions. */
  readonly products: readonly string[];
  /** Distinct VINs across this consumer's subscriptions — a union, not a sum. */
  readonly enrolledVins: number;
  /** Distinct subscription states, e.g. ["active"] or ["active","suspended"]. */
  readonly states: readonly string[];
  /** Earliest `created_at` across this consumer's subscriptions. */
  readonly activeSince: string;
}

/**
 * Group subscription rows into one row per consumer.
 *
 * Exported for test: this is the only logic in the screen worth asserting directly, and
 * asserting it through the rendered table would make the VIN-union property (the part
 * that is easy to get wrong) hard to see.
 */
export function groupSubscriptionsByConsumer(
  subscriptions: readonly SubscriptionRow[],
): readonly SubscriberRow[] {
  const byConsumer = new Map<string, SubscriptionRow[]>();
  for (const sub of subscriptions) {
    const existing = byConsumer.get(sub.consumer_id);
    if (existing) existing.push(sub);
    else byConsumer.set(sub.consumer_id, [sub]);
  }

  const rows: SubscriberRow[] = [];
  for (const [consumerId, subs] of byConsumer) {
    // Union, not sum: two products may cover the same VIN.
    const vins = new Set<string>();
    for (const sub of subs) for (const vin of sub.vehicle_scope) vins.add(vin);

    const created = subs
      .map((s) => s.created_at)
      .filter((d): d is string => typeof d === "string" && d.length > 0)
      .sort();

    rows.push({
      consumerId,
      products: [...new Set(subs.map((s) => s.product_id))].sort(),
      enrolledVins: vins.size,
      states: [...new Set(subs.map((s) => s.state))].sort(),
      activeSince: created[0] ?? "—",
    });
  }
  return rows.sort((a, b) => a.consumerId.localeCompare(b.consumerId));
}

// Shared with SubscriberDetailView; re-exported so existing imports keep working.
export { describeLoadError };


// ── Component ─────────────────────────────────────────────────────────────────

const SubscribersRosterView: React.FC = () => {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const [filterText, setFilterText] = useState("");

  const [subscriptions, setSubscriptions] = useState<readonly SubscriptionRow[]>([]);
  const [truncated, setTruncated] = useState(false);
  const [status, setStatus] = useState<FetchStatus>("loading");
  const [error, setError] = useState<string | null>(null);

  const productFilter = searchParams.get("product_id");

  const reload = useCallback(async () => {
    setStatus("loading");
    setError(null);
    try {
      const all = await fetchAllSubscriptions();
      // null means the subscriptions API is not configured for this stage. Surface that
      // as its own state — reporting zeroes would read as "no subscribers".
      if (all === null) {
        setStatus("unavailable");
        return;
      }
      setSubscriptions([...all.subscriptions]);
      setTruncated(Boolean(all.truncated));
      setStatus("ready");
    } catch (e) {
      setStatus("error");
      setError(describeLoadError(e));
    }
  }, []);

  useEffect(() => {
    void reload();
  }, [reload]);

  const rows = useMemo(
    () => groupSubscriptionsByConsumer(subscriptions),
    [subscriptions],
  );

  const enrolledTotal = useMemo(() => {
    const vins = new Set<string>();
    for (const sub of subscriptions) for (const vin of sub.vehicle_scope) vins.add(vin);
    return vins.size;
  }, [subscriptions]);


  const filtered = useMemo(() => {
    let out: readonly SubscriberRow[] = rows;
    if (productFilter) out = out.filter((s) => s.products.includes(productFilter));
    const q = filterText.trim().toLowerCase();
    if (!q) return out;
    return out.filter(
      (s) =>
        s.consumerId.toLowerCase().includes(q) ||
        s.products.some((p) => p.toLowerCase().includes(q)),
    );
  }, [rows, filterText, productFilter]);

  const clearProductFilter = () => {
    const next = new URLSearchParams(searchParams);
    next.delete("product_id");
    setSearchParams(next);
  };

  const approx = truncated ? "≥" : "";

  return (
    <SpaceBetween size="l">
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="subscribers-roster-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      <KpiCardGrid>
        <KpiCard
          label="Subscribers"
          value={status === "ready" ? `${approx}${rows.length}` : "—"}
          color="text-status-info"
          captions={["Consumers holding at least one subscription"]}
        />
        <KpiCard
          label="Subscriptions"
          value={status === "ready" ? `${approx}${subscriptions.length}` : "—"}
          color="text-status-info"
          captions={["Across every subscriber and product"]}
        />
        <KpiCard
          label="VINs enrolled"
          value={status === "ready" ? `${approx}${enrolledTotal.toLocaleString()}` : "—"}
          color={enrolledTotal > 0 ? "text-status-success" : "text-status-info"}
          captions={["Distinct VINs across all subscriptions"]}
        />
      </KpiCardGrid>

      {status === "unavailable" && (
        <Alert type="info" header="Subscriptions API not configured">
          This stage has no subscriptions endpoint, so subscriber and VIN counts cannot be
          read. Set <Box variant="code">csSubscriptionsApiEndpoint</Box> for this stage.
          Nothing below is populated — the counts show as em dashes rather than zeroes,
          which would read as "no subscribers".
        </Alert>
      )}

      {status === "error" && (
        <Alert
          type="error"
          header="Could not load subscriptions"
          action={<Button onClick={() => void reload()}>Retry</Button>}
        >
          {error}
        </Alert>
      )}

      {truncated && status === "ready" && (
        <Alert type="info" header="Subscription list is truncated">
          The server stopped at its row limit, so this is not every subscription. The
          counts above are lower bounds, shown with a ≥.
        </Alert>
      )}

      {productFilter && (
        <Box data-testid="subscribers-roster-product-filter">
          <SpaceBetween size="xs" direction="horizontal">
            {/* The filter selects subscribers; each row's figures still cover all of that subscriber's products. */}
            <Badge color="blue">Subscribers holding: {productFilter}</Badge>
            <Link
              onFollow={(e) => {
                e.preventDefault();
                clearProductFilter();
              }}
              href="/sales/subscribers"
            >
              Clear filter
            </Link>
          </SpaceBetween>
        </Box>
      )}

      <Table
        variant="container"
        data-testid="subscribers-roster-table"
        // Cells wrap, so a subscriber holding many products grows the row's height,
        // not the table's width: fit at 1440 px must not depend on the data.
        wrapLines={true}
        loading={status === "loading"}
        loadingText="Loading subscribers"
        header={
          <Header
            counter={status === "ready" ? `(${approx}${filtered.length})` : undefined}
            description="Every subscriber holding a subscription on this platform, with their enrolled-VIN counts. Each row covers all of that subscriber's products."
            actions={
              <Button onClick={() => void reload()} iconName="refresh">
                Refresh
              </Button>
            }
          >
            Subscribers
          </Header>
        }
        filter={
          <TextFilter
            filteringText={filterText}
            filteringPlaceholder="Filter by subscriber ID or product"
            onChange={({ detail }) => setFilterText(detail.filteringText)}
          />
        }
        empty={
          <Box textAlign="center" padding={{ vertical: "l" }} data-testid="subscribers-roster-empty">
            {status === "ready" && rows.length > 0 ? (
              // Rows exist but the product filter or text filter hides them all. Saying
              // "no one subscribes" here would contradict the cards above.
              <SpaceBetween size="xs">
                <b>No matching subscribers</b>
                <Box variant="p" color="text-body-secondary">
                  No subscriber matches the current filter.
                </Box>
              </SpaceBetween>
            ) : (
              <SpaceBetween size="xs">
                <b>No subscribers</b>
                <Box variant="p" color="text-body-secondary">
                  {status === "ready"
                    ? "No one holds a subscription on this platform yet."
                    : "Counts unavailable — see the message above."}
                </Box>
              </SpaceBetween>
            )}
          </Box>
        }
        columnDefinitions={[
          {
            // One ID column. The short form keeps the table inside the page width;
            // the copy button and the detail page carry the full value.
            id: "subscriber",
            header: "Subscriber",
            cell: (row: SubscriberRow) => (
              <SpaceBetween size="xxs" direction="horizontal" alignItems="center">
                <span title={row.consumerId} data-testid="subscribers-roster-short-id">
                  <Link
                    onFollow={(e) => {
                      e.preventDefault();
                      void navigate(`/sales/subscribers/${encodeURIComponent(row.consumerId)}`);
                    }}
                    href={`/sales/subscribers/${encodeURIComponent(row.consumerId)}`}
                  >
                    {shortId(row.consumerId)}
                  </Link>
                </span>
                <CopyToClipboard
                  variant="icon"
                  textToCopy={row.consumerId}
                  copyButtonAriaLabel={`Copy subscriber ID ${row.consumerId}`}
                  copySuccessText="Subscriber ID copied"
                  copyErrorText="Subscriber ID could not be copied"
                />
              </SpaceBetween>
            ),
          },
          {
            id: "products",
            header: "Products",
            cell: (row: SubscriberRow) => row.products.join(", ") || "—",
          },
          {
            id: "enrolled_vins",
            header: "VINs enrolled",
            cell: (row: SubscriberRow) => row.enrolledVins.toLocaleString(),
          },
          {
            id: "state",
            header: "State",
            cell: (row: SubscriberRow) => (
              <SpaceBetween size="xxs" direction="horizontal">
                {row.states.map((s) => (
                  <Badge key={s} color={STATE_COLOR[s] ?? "blue"}>
                    {s}
                  </Badge>
                ))}
              </SpaceBetween>
            ),
          },
          {
            id: "active_since",
            // Earliest created_at across the subscriber's subscriptions, whatever their state.
            header: "First subscribed",
            cell: (row: SubscriberRow) => formatUtcDate(row.activeSince),
          },
          {
            id: "actions",
            header: "Actions",
            cell: (row: SubscriberRow) => (
              <Link
                onFollow={(e) => {
                  e.preventDefault();
                  void navigate(`/sales/subscribers/${encodeURIComponent(row.consumerId)}`);
                }}
                href={`/sales/subscribers/${encodeURIComponent(row.consumerId)}`}
              >
                View details
              </Link>
            ),
          },
        ]}
        items={filtered}
      />

      {status === "loading" && (
        <Box textAlign="center" data-testid="subscribers-roster-loading">
          <Spinner /> Loading subscription data
        </Box>
      )}
    </SpaceBetween>
  );
};

export default SubscribersRosterView;
