// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * OtaCatalogView — OTA package catalog (SDV OTA v1a T7.2). Read-only.
 *
 * Data: otaClient.listCatalog() → registered package versions (PENDING until finalized, then FINAL).
 * States: no OTA group (no request) · loading · unavailable (endpoint not configured) · error (Retry) · ok.
 * The table is the first visible block in every state; alerts sit inside its empty slot or below it.
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table, { type TableProps } from "@cloudscape-design/components/table";
import TextFilter from "@cloudscape-design/components/text-filter";
import React, { useCallback, useEffect, useMemo, useState } from "react";

import { canReadOta, getSession, OTA_CAMPAIGN_OPERATOR_GROUP, SW_RELEASE_MANAGER_GROUP } from "../../../auth";
import { describeOtaError, listCatalog, type CatalogItem } from "../../../api/otaClient";

const SETTLE_MARKER = "cs-settle-ota-catalog-table";

type LoadState =
  | { kind: "no-group" }
  | { kind: "loading" }
  | { kind: "unavailable" }
  | { kind: "error"; message: string }
  | { kind: "ok"; items: readonly CatalogItem[]; truncated: boolean };

// ── Formatting helpers (raw values, honest gaps) ─────────────────────────────

export function isoOrDash(ms: number | undefined | null): string {
  return typeof ms === "number" && Number.isFinite(ms) ? new Date(ms).toISOString() : "—";
}

export function textOrDash(v: string | number | undefined | null): string {
  return v === undefined || v === null || v === "" ? "—" : String(v);
}

/**
 * An ISO timestamp that may break after the date. A full ISO string has no break point, so a table
 * of several of them grows wider than its container and cuts off its last columns (Catalog,
 * 2026-12-15). `<wbr>` adds a break opportunity without changing the text content.
 */
export function WrapIso({ ms, testId }: { ms: number | undefined | null; testId?: string }) {
  const s = isoOrDash(ms);
  const t = s.indexOf("T");
  if (t < 0) return <span data-testid={testId}>{s}</span>;
  return (
    <span data-testid={testId}>
      {s.slice(0, t + 1)}
      <wbr />
      {s.slice(t + 1)}
    </span>
  );
}

/** First 12 hex chars with the full digest in a title attribute; "—" when missing. */
export function ShortDigest({ value, testId }: { value?: string | null; testId?: string }) {
  if (!value) return <span data-testid={testId}>—</span>;
  return (
    <span title={value} data-testid={testId} style={{ fontFamily: "monospace" }}>
      {value.slice(0, 12)}
    </span>
  );
}

// wrapText={false}: "FINAL" wrapped mid-word ("FINA / L") in a narrow column (2026-12-15).
function catalogStatus(status: string) {
  if (status === "FINAL") return <StatusIndicator type="success" wrapText={false}>FINAL</StatusIndicator>;
  if (status === "PENDING") return <StatusIndicator type="pending" wrapText={false}>PENDING</StatusIndicator>;
  return <StatusIndicator type="info" wrapText={false}>{textOrDash(status)}</StatusIndicator>;
}

const COLUMNS: TableProps.ColumnDefinition<CatalogItem>[] = [
  { id: "packageId", header: "Package", cell: (r) => r.packageId },
  { id: "version", header: "Version", cell: (r) => r.version },
  { id: "status", header: "Status", cell: (r) => catalogStatus(r.status) },
  { id: "model", header: "Model", cell: (r) => textOrDash(r.model) },
  { id: "bankLayout", header: "Bank layout", cell: (r) => textOrDash(r.bankLayout) },
  {
    id: "size",
    header: "Size (bytes)",
    cell: (r) => (typeof r.size === "number" ? r.size.toLocaleString() : "—"),
  },
  { id: "sha256", header: "SHA-256", cell: (r) => <ShortDigest value={r.sha256} /> },
  // Paired columns keep the 12 fields inside a 1440 px window with the side navigation open
  // (the table was ~200 px wider than its container, 2026-12-15).
  {
    id: "blockRollback",
    header: "Block id / rollback counter",
    cell: (r) => `${textOrDash(r.blockId)} / ${textOrDash(r.rollbackCounter)}`,
  },
  {
    id: "hardwareIds",
    header: "Hardware ids",
    cell: (r) => (r.hardwareIds && r.hardwareIds.length > 0 ? r.hardwareIds.join(", ") : "—"),
  },
  {
    id: "registeredFinalized",
    header: "Registered / finalized",
    cell: (r) => (
      <>
        <div>
          <WrapIso ms={r.registeredAtMs} />
        </div>
        <div>
          <WrapIso ms={r.finalizedAtMs} testId="ota-catalog-finalized" />
        </div>
      </>
    ),
  },
];

function matches(item: CatalogItem, text: string): boolean {
  const q = text.trim().toLowerCase();
  if (!q) return true;
  return [item.packageId, item.version, item.model ?? ""].some((f) => f.toLowerCase().includes(q));
}

export default function OtaCatalogView() {
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const [filterText, setFilterText] = useState("");

  const load = useCallback(async () => {
    if (!canReadOta(getSession())) {
      setState({ kind: "no-group" });
      return;
    }
    setState({ kind: "loading" });
    try {
      const resp = await listCatalog();
      if (resp === null) setState({ kind: "unavailable" });
      else setState({ kind: "ok", items: resp.items ?? [], truncated: !!resp.truncated });
    } catch (err) {
      setState({ kind: "error", message: describeOtaError(err) });
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const allItems = state.kind === "ok" ? state.items : [];
  const visible = useMemo(() => allItems.filter((i) => matches(i, filterText)), [allItems, filterText]);

  let counter: string | undefined;
  if (state.kind === "ok") {
    const total = state.truncated ? `≥${allItems.length}` : `${allItems.length}`;
    counter = filterText.trim() ? `(${visible.length}/${total})` : `(${total})`;
  }

  let empty: React.ReactNode;
  switch (state.kind) {
    case "no-group":
      empty = (
        <Alert type="info" data-testid="ota-catalog-no-ota-group">
          The package catalog needs membership in the {SW_RELEASE_MANAGER_GROUP} or{" "}
          {OTA_CAMPAIGN_OPERATOR_GROUP} group.
        </Alert>
      );
      break;
    case "unavailable":
      empty = (
        <Alert type="info" data-testid="ota-catalog-unavailable">
          OTA API not configured
        </Alert>
      );
      break;
    case "error":
      empty = (
        <Alert
          type="error"
          data-testid="ota-catalog-error"
          action={
            <Button data-testid="ota-catalog-retry" onClick={() => void load()}>
              Retry
            </Button>
          }
        >
          {state.message}
        </Alert>
      );
      break;
    default:
      empty = (
        <Box textAlign="center" color="inherit" data-testid="ota-catalog-empty">
          {allItems.length === 0 ? "No package versions registered" : "No package versions match the filter"}
        </Box>
      );
  }

  return (
    <SpaceBetween size="l">
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="ota-catalog-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      <Table
        data-testid="ota-catalog-table"
        wrapLines
        columnDefinitions={COLUMNS}
        items={visible}
        trackBy={(r) => `${r.packageId}@${r.version}`}
        loading={state.kind === "loading"}
        loadingText="Loading package catalog"
        empty={empty}
        header={
          <Header variant="h2" counter={counter} description="Registered OTA package versions. Read-only.">
            Package catalog
          </Header>
        }
        filter={
          state.kind === "ok" ? (
            <TextFilter
              data-testid="ota-catalog-filter"
              filteringText={filterText}
              filteringPlaceholder="Find by package, version or model"
              onChange={({ detail }) => setFilterText(detail.filteringText)}
            />
          ) : undefined
        }
      />

      {state.kind === "ok" && state.truncated && (
        <Alert type="info" data-testid="ota-catalog-truncated">
          Showing the first {allItems.length} rows
        </Alert>
      )}
    </SpaceBetween>
  );
}
