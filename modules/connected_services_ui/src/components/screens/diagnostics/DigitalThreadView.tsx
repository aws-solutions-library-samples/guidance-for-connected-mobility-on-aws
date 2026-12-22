// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * DigitalThreadView — live digital thread list (stage D task 8.3e).
 *
 * Data: populationClient.getThreads()
 * Four states: loading · unavailable · error · ok (empty + no-match via collection)
 * Columns (6): code family, cause, decision, option remedy type, campaign, decided
 * Filter: status (server param via Select)
 * Row → /diagnostics/digital-thread/:threadId
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Container from "@cloudscape-design/components/container";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Pagination from "@cloudscape-design/components/pagination";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import React, { useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";

import { getHeaderCounterText } from "../../commons/tableI18n";
import { useConnectedServicesCollection } from "../../commons/useConnectedServicesCollection";
import { collectAll, getThreads, type ThreadItem, type ThreadsParams } from "../../../api/populationClient";
import { campaignStatusLabel, decisionOutcomeLabel, formatCohort, remedyTypeLabel } from "../../commons/qualityFormat";

// ── Constants ─────────────────────────────────────────────────────────────────

const SETTLE_MARKER = "cs-settle-digital-thread-decisions-table";

const STATUS_OPTIONS = [
  { label: "All", value: "" },
  { label: "Decided", value: "decided" },
  { label: "Issued", value: "issued" },
  { label: "Closed", value: "closed" },
];

// ── Helpers ───────────────────────────────────────────────────────────────────

function formatDate(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  return d.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });
}

// ── Column definitions (6 columns ≤ 7) ───────────────────────────────────────

const COLUMN_DEFINITIONS: import("@cloudscape-design/components/table").TableProps.ColumnDefinition<ThreadItem>[] = [
  {
    id: "codeFamily",
    header: "Code family",
    cell: (r) => r.codeFamily ?? "—",
    sortingField: "codeFamily",
  },
  {
    id: "cause",
    header: "Cause",
    cell: (r) => {
      const display = formatCohort(r.causeDimension, r.causeValue);
      return <span title={display}>{display}</span>;
    },
  },
  {
    id: "decision",
    header: "Decision",
    cell: (r) => decisionOutcomeLabel(r.decisionOutcome),
    sortingField: "decisionOutcome",
  },
  {
    id: "optionRemedyType",
    header: "Remedy type",
    cell: (r) => remedyTypeLabel(r.optionRemedyType),
    sortingField: "optionRemedyType",
  },
  {
    id: "campaign",
    header: "Campaign",
    cell: (r) => {
      const type = r.campaignType;
      const status = r.campaignStatus;
      if (!type && !status) return "—";
      return [type ? remedyTypeLabel(type) : null, status ? campaignStatusLabel(status) : null]
        .filter(Boolean)
        .join(" · ");
    },
  },
  {
    id: "decidedAt",
    header: "Decided",
    cell: (r) => formatDate(r.decidedAt),
    sortingField: "decidedAt",
  },
];

// ── Component ─────────────────────────────────────────────────────────────────

type FetchStatus = "loading" | "unavailable" | "error" | "ok";

const DigitalThreadView: React.FC = () => {
  const navigate = useNavigate();
  const [rows, setRows] = useState<ThreadItem[]>([]);
  const [fetchStatus, setFetchStatus] = useState<FetchStatus>("loading");
  const [error, setError] = useState<string | null>(null);
  const [lastComputedAt, setLastComputedAt] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState<{ label: string; value: string }>(STATUS_OPTIONS[0]);
  const [truncated, setTruncated] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setFetchStatus("loading");
    void (async () => {
      const params: ThreadsParams = statusFilter.value ? { status: statusFilter.value } : {};
      const result = await collectAll(getThreads, params);
      if (cancelled) return;
      if (result.kind === "not_configured") {
        setFetchStatus("unavailable");
      } else if (result.kind === "unavailable") {
        setLastComputedAt(result.lastComputedAt);
        setFetchStatus("unavailable");
      } else if (result.kind === "error") {
        setError(result.message);
        setFetchStatus("error");
      } else {
        setRows([...result.body.items]);
        setTruncated(result.body.truncated);
        setFetchStatus("ok");
      }
    })();
    return () => { cancelled = true; };
  }, [statusFilter]);

  const handleClearFilter = useCallback(() => {
    collection.actions.setFiltering("");
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const collection = useConnectedServicesCollection<ThreadItem>(rows, {
    resourceName: "digital threads",
    pageSize: 25,
    onClearFilter: handleClearFilter,
  });

  const { items, filteredItemsCount, collectionProps, paginationProps } = collection;

  const handleRowClick = (row: ThreadItem): void => {
    if (row.threadId) {
      navigate(`/diagnostics/digital-thread/${encodeURIComponent(row.threadId)}`);
    }
  };

  return (
    <SpaceBetween size="l">
      {/* settleMarker — unique to this screen */}
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="digital-thread-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      {/* Status filter — first visible block, inside a Container. The page body is
          pulled up into the bottom of the dark page-header band (PageHeader.css,
          `.cs-header + .cs-page-body`), so a bare FormField here put its label, dark
          text, on the dark band. Same defect and fix as Fault Patterns (issue
          2026-11-10-cs-fault-patterns-filter-labels-contrast). */}
      <Container data-testid="digital-thread-filters">
        <FormField label="Status">
          <Select
            data-testid="digital-thread-status-filter"
            selectedOption={statusFilter}
            onChange={({ detail }) =>
              setStatusFilter(detail.selectedOption as { label: string; value: string })
            }
            options={STATUS_OPTIONS}
          />
        </FormField>
      </Container>

      {fetchStatus === "loading" && (
        <Box data-testid="digital-thread-loading">
          <Spinner /> Loading digital threads…
        </Box>
      )}

      {fetchStatus === "unavailable" && (
        <Alert type="info" data-testid="digital-thread-unavailable">
          Digital Thread is unavailable right now.
          {lastComputedAt ? ` Last computed ${lastComputedAt}.` : ""}
        </Alert>
      )}

      {fetchStatus === "error" && (
        <Alert type="error" data-testid="digital-thread-error">
          {error ?? "Could not load digital threads."}
        </Alert>
      )}

      {fetchStatus === "ok" && truncated && (
        <Alert type="info" data-testid="digital-thread-truncated">
          Showing the first {rows.length} digital threads; more exist.
        </Alert>
      )}

      {fetchStatus === "ok" && (
        <Table
          {...collectionProps}
          wrapLines
          data-testid="digital-thread-table"
          columnDefinitions={COLUMN_DEFINITIONS}
          items={items}
          loadingText="Loading digital threads"
          onRowClick={({ detail }) => { handleRowClick(detail.item); }}
          header={
            <Header
              counter={
                truncated
                  ? filteredItemsCount !== undefined
                    ? `(${filteredItemsCount}/≥${rows.length})`
                    : `(≥${rows.length})`
                  : getHeaderCounterText(filteredItemsCount, rows.length)
              }
              description="Engineering decisions linking fault patterns to remediation campaigns."
              data-testid="digital-thread-table-header"
            >
              Digital Thread
            </Header>
          }
          pagination={<Pagination {...paginationProps} />}
        />
      )}
    </SpaceBetween>
  );
};

export default DigitalThreadView;
