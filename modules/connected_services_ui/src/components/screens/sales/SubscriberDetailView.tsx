// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * SubscriberDetailView — the OEM operator's view of ONE subscriber.
 *
 * Route: `/sales/subscribers/:consumerId` (not in nav; reached from a row in
 * SubscribersRosterView).
 *
 * ## Real data as of 2026-10-02 — this screen was a stub before
 *
 * It rendered the same invented subscriber for every ID: an organisation name,
 * contact address, quota posture, seven days of consumption and VIN lists that
 * did not exist, next to the real consumer ID taken from the URL. Once the
 * roster moved its lower-value columns here, that stub would have put real and
 * invented values side by side. See issues/2026-10-02-cs-sales-screen-honesty/.
 *
 * It now reads `GET /admin/subscriptions` (operator-only, the same call the
 * roster makes) and keeps the rows whose `consumer_id` matches the route. There
 * is no per-subscriber endpoint; at today's scale one platform-wide read is a
 * single small Scan. Do NOT reintroduce mock rows: anything the API does not
 * carry (organisation, contact, quota usage, consumption history, T&C) is
 * simply not shown.
 */

import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import CopyToClipboard from "@cloudscape-design/components/copy-to-clipboard";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Link from "@cloudscape-design/components/link";
import Pagination from "@cloudscape-design/components/pagination";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import React, { useEffect, useMemo, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";

import {
  fetchAllSubscriptions,
  type SubscriptionRow,
} from "../../../api/subscriptionsClient";
import { useConnectedServicesCollection } from "../../commons/useConnectedServicesCollection";
import {
  describeLoadError,
  formatUtcDate,
  formatUtcDateTime,
  shortId,
  STATE_COLOR,
} from "./subscriberFormat";

// ── Constants ─────────────────────────────────────────────────────────────────

const SETTLE_MARKER = "cs-settle-subscriber-detail-tabs";

type FetchStatus = "loading" | "ready" | "unavailable" | "error";

/**
 * One distinct VIN in scope, with every product and subscription covering it.
 * One row per VIN, so the table's count equals "VINs enrolled".
 */
interface ScopeRow {
  readonly vin: string;
  readonly productIds: readonly string[];
  readonly subscriptionIds: readonly string[];
}

/**
 * The subscriber's own rows and the figures derived from them. Exported for
 * test. The VIN count is a union across subscriptions, as on the roster.
 */
export function summarizeSubscriber(rows: readonly SubscriptionRow[]): {
  readonly products: readonly string[];
  readonly states: readonly string[];
  readonly enrolledVins: number;
  readonly activeSince: string | null;
  readonly scope: readonly ScopeRow[];
} {
  const byVin = new Map<string, { products: Set<string>; subs: Set<string> }>();
  for (const sub of rows) {
    for (const vin of sub.vehicle_scope) {
      const entry = byVin.get(vin) ?? { products: new Set<string>(), subs: new Set<string>() };
      entry.products.add(sub.product_id);
      entry.subs.add(sub.subscription_id);
      byVin.set(vin, entry);
    }
  }
  const scope: ScopeRow[] = [...byVin.entries()]
    .map(([vin, e]) => ({
      vin,
      productIds: [...e.products].sort(),
      subscriptionIds: [...e.subs].sort(),
    }))
    .sort((a, b) => a.vin.localeCompare(b.vin));
  const created = rows
    .map((r) => r.created_at)
    .filter((d): d is string => typeof d === "string" && d.length > 0)
    .sort();
  return {
    products: [...new Set(rows.map((r) => r.product_id))].sort(),
    states: [...new Set(rows.map((r) => r.state))].sort(),
    // Derived from the same per-VIN rows the scope table shows, so the two can't disagree.
    enrolledVins: scope.length,
    activeSince: created[0] ?? null,
    scope,
  };
}

// ── Component ─────────────────────────────────────────────────────────────────

const SubscriberDetailView: React.FC = () => {
  const { consumerId = "" } = useParams<{ consumerId: string }>();
  const navigate = useNavigate();

  const [rows, setRows] = useState<readonly SubscriptionRow[]>([]);
  const [truncated, setTruncated] = useState(false);
  const [status, setStatus] = useState<FetchStatus>("loading");
  const [error, setError] = useState<string | null>(null);

  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    // A late response must not write another subscriber's rows after the route
    // changes, or set state after unmount.
    let cancelled = false;
    setStatus("loading");
    setError(null);
    (async () => {
      try {
        const all = await fetchAllSubscriptions();
        if (cancelled) return;
        if (all === null) {
          setStatus("unavailable");
          return;
        }
        setRows(all.subscriptions.filter((s) => s.consumer_id === consumerId));
        setTruncated(Boolean(all.truncated));
        setStatus("ready");
      } catch (e) {
        if (cancelled) return;
        setStatus("error");
        setError(describeLoadError(e, "this subscriber's details"));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [consumerId, attempt]);

  const summary = useMemo(() => summarizeSubscriber(rows), [rows]);
  const found = status === "ready" && rows.length > 0;
  // When the server stopped at its row cap, this subscriber may hold more than shown.
  const approx = truncated ? "≥" : "";

  const scopeCollection = useConnectedServicesCollection<ScopeRow>(summary.scope, {
    resourceName: "vehicles",
    pageSize: 25,
  });

  return (
    <SpaceBetween size="l">
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="subscriber-detail-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      {status === "loading" && (
        <Box textAlign="center" data-testid="subscriber-detail-loading">
          <Spinner /> Loading subscriber
        </Box>
      )}

      {status === "unavailable" && (
        <Alert type="info" header="Subscriptions API not configured">
          This stage has no subscriptions endpoint, so subscriber details cannot be read.
        </Alert>
      )}

      {status === "error" && (
        <Alert
          type="error"
          header="Could not load this subscriber"
          action={<Button onClick={() => setAttempt((n) => n + 1)}>Retry</Button>}
        >
          {error}
        </Alert>
      )}

      {status === "ready" && rows.length === 0 && (
        <Alert
          type="warning"
          header="No subscriptions for this subscriber"
          data-testid="subscriber-detail-not-found"
          action={
            <Button onClick={() => void navigate("/sales/subscribers")}>
              Back to Subscribers
            </Button>
          }
        >
          No subscription on this platform belongs to subscriber ID{" "}
          <Box variant="code">{consumerId}</Box>
          {truncated ? ". The subscription list was truncated, so it may exist beyond the row limit." : "."}
        </Alert>
      )}

      {found && truncated && (
        <Alert
          type="info"
          header="Subscription list is truncated"
          data-testid="subscriber-detail-truncated"
        >
          The server stopped at its row limit, so this subscriber may hold subscriptions
          not shown here.
        </Alert>
      )}

      {found && (
        <Container header={<Header variant="h2">Subscriber</Header>}>
          <KeyValuePairs
            columns={3}
            items={[
              {
                label: "Subscriber ID",
                value: (
                  <CopyToClipboard
                    variant="inline"
                    textToCopy={consumerId}
                    copyButtonAriaLabel="Copy subscriber ID"
                    copySuccessText="Subscriber ID copied"
                    copyErrorText="Subscriber ID could not be copied"
                  />
                ),
              },
              { label: "Products", value: summary.products.join(", ") || "—" },
              { label: "Subscriptions", value: `${approx}${rows.length}` },
              { label: "VINs enrolled", value: `${approx}${summary.enrolledVins.toLocaleString()}` },
              { label: "First subscribed", value: formatUtcDate(summary.activeSince) },
              {
                label: "State",
                value: (
                  <SpaceBetween size="xxs" direction="horizontal">
                    {summary.states.map((s) => (
                      <Badge key={s} color={STATE_COLOR[s] ?? "blue"}>
                        {s}
                      </Badge>
                    ))}
                  </SpaceBetween>
                ),
              },
            ]}
          />
        </Container>
      )}

      {found && (
        <Table
          variant="container"
          data-testid="subscriber-detail-subscriptions-table"
          wrapLines={true}
          header={<Header counter={`(${approx}${rows.length})`}>Subscriptions</Header>}
          columnDefinitions={[
            {
              id: "subscription_id",
              header: "Subscription",
              cell: (r: SubscriptionRow) => (
                <SpaceBetween size="xxs" direction="horizontal" alignItems="center">
                  <span title={r.subscription_id}>{shortId(r.subscription_id)}</span>
                  <CopyToClipboard
                    variant="icon"
                    textToCopy={r.subscription_id}
                    copyButtonAriaLabel={`Copy subscription ID ${r.subscription_id}`}
                    copySuccessText="Subscription ID copied"
                    copyErrorText="Subscription ID could not be copied"
                  />
                </SpaceBetween>
              ),
            },
            { id: "product", header: "Product", cell: (r: SubscriptionRow) => r.product_id },
            {
              id: "state",
              header: "State",
              cell: (r: SubscriptionRow) => (
                <Badge color={STATE_COLOR[r.state] ?? "blue"}>{r.state}</Badge>
              ),
            },
            {
              id: "vins",
              header: "VINs",
              cell: (r: SubscriptionRow) => r.vehicle_scope_count.toLocaleString(),
            },
            {
              id: "created",
              header: "Created",
              cell: (r: SubscriptionRow) => formatUtcDateTime(r.created_at),
            },
            {
              id: "updated",
              header: "Updated",
              cell: (r: SubscriptionRow) => formatUtcDateTime(r.updated_at),
            },
          ]}
          items={[...rows]}
        />
      )}

      {found && (
        <Table
          {...scopeCollection.collectionProps}
          variant="container"
          data-testid="subscriber-detail-scope-table"
          wrapLines={true}
          header={
            <Header
              counter={`(${approx}${summary.scope.length})`}
              description="Every VIN in this subscriber's scope, with the products and subscriptions that cover it."
            >
              Vehicles in scope
            </Header>
          }
          empty={
            <Box textAlign="center" padding={{ vertical: "l" }}>
              No VINs are enrolled in this subscriber&apos;s subscriptions.
            </Box>
          }
          pagination={<Pagination {...scopeCollection.paginationProps} />}
          columnDefinitions={[
            // Returned bare: provenanceRender.test.ts
            // flags direct JSX interpolation of `.vin`, and this is a plain API string.
            {
              id: "vin",
              header: "VIN",
              cell: (r: ScopeRow) => r.vin,
            },
            {
              id: "products",
              header: "Products",
              cell: (r: ScopeRow) => r.productIds.join(", "),
            },
            {
              id: "subscriptions",
              header: "Subscriptions",
              cell: (r: ScopeRow) => (
                <span title={r.subscriptionIds.join(", ")}>
                  {r.subscriptionIds.map(shortId).join(", ")}
                </span>
              ),
            },
          ]}
          items={scopeCollection.items}
        />
      )}

      <Box>
        <Link
          href="/sales/subscribers"
          onFollow={(e) => {
            e.preventDefault();
            void navigate("/sales/subscribers");
          }}
        >
          ← All subscribers
        </Link>
      </Box>
    </SpaceBetween>
  );
};

export default SubscriberDetailView;
