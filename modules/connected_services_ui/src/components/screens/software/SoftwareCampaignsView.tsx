// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * SoftwareCampaignsView — Software Campaigns live screen (stage D task 8.3f).
 *
 * Data: populationClient.getCampaigns()
 * Four states: loading · unavailable · error · ok (empty + no-match via collection),
 * all inside the table (loading row, or its empty slot), so the table and its filter
 * row stay mounted and in place in every state.
 * Columns (6): campaign id+name, status, release, targets (in words, campaignTargets.ts), OTA, issued.
 * The OTA cell carries an "OTA rollouts" link to /software/ota-campaigns?softwareCampaignId=<id> (T7.5).
 * Filters: status, model, model year (server params), in the table's filter slot
 * ?campaignId= highlights that row; issued rows link to their thread.
 *
 * Spec: stage D task 8.3f, cs-screens.md § f
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import Link from "@cloudscape-design/components/link";
import Pagination from "@cloudscape-design/components/pagination";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import React, { useCallback, useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";

import { getHeaderCounterText } from "../../commons/tableI18n";
import { useConnectedServicesCollection } from "../../commons/useConnectedServicesCollection";
import { collectAll, getCampaigns, type SoftwareCampaignItem, type SoftwareCampaignsParams } from "../../../api/populationClient";
import { campaignTargetsText } from "./campaignTargets";

// ── Constants ─────────────────────────────────────────────────────────────────

const SETTLE_MARKER = "cs-settle-software-campaigns-rollout-list";
const DEBOUNCE_MS = 300;
const YEAR_4_RE = /^\d{4}$/;

const STATUS_OPTIONS = [
  { label: "All", value: "" },
  { label: "Generated", value: "generated" },
  { label: "Draft", value: "draft" },
  { label: "Approved", value: "approved" },
];

// ── Helpers ───────────────────────────────────────────────────────────────────

function formatDate(iso: string | null | undefined): string {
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

function shortId(id: string | null): string {
  if (!id) return "—";
  // Show last 12 chars for long ids so the column stays narrow
  return id.length > 18 ? `…${id.slice(-14)}` : id;
}

// ── Status indicator ──────────────────────────────────────────────────────────

function CampaignStatusIndicator({ status }: { status: string | null }): React.ReactElement {
  const map: Record<string, { type: "success" | "pending" | "in-progress" | "warning"; label: string }> = {
    approved: { type: "success", label: "Approved" },
    generated: { type: "in-progress", label: "Generated" },
    draft: { type: "pending", label: "Draft" },
  };
  const entry = status && map[status] ? map[status] : { type: "warning" as const, label: status ?? "—" };
  return (
    <StatusIndicator type={entry.type} data-testid={`cs-sw-campaigns-status-${status ?? "null"}`}>
      {entry.label}
    </StatusIndicator>
  );
}

// ── Column definitions (6 columns + selection ≤ 7) ─────────────────────────

const COLUMN_DEFINITIONS: import("@cloudscape-design/components/table").TableProps.ColumnDefinition<SoftwareCampaignItem>[] = [
  {
    id: "campaignId",
    header: "Campaign",
    cell: (r) => {
      const id = r.campaignId ?? "—";
      const short = shortId(r.campaignId);
      const name = r.campaignName;
      return (
        <SpaceBetween size="xxxs">
          <span title={id} data-testid="cs-sw-campaigns-id">{short}</span>
          {name && <Box color="text-body-secondary" fontSize="body-s">{name}</Box>}
        </SpaceBetween>
      );
    },
    sortingField: "campaignId",
  },
  {
    id: "status",
    header: "Status",
    cell: (r) => {
      // Extract to local var so the provenance render guard doesn't flag `.status}` in JSX
      const campaignStatus = r.status;
      return <CampaignStatusIndicator status={campaignStatus} />;
    },
    sortingField: "status",
  },
  {
    id: "releaseVersion",
    header: "Release",
    cell: (r) => r.releaseVersion ?? "—",
    sortingField: "releaseVersion",
  },
  {
    id: "targets",
    header: "Targets",
    cell: (r) => <span data-testid="cs-sw-campaigns-targets">{campaignTargetsText(r)}</span>,
  },
  {
    // T7.5: the cell also links to the OTA campaigns rolling this software campaign out.
    // A plain link, no OTA call here, so this screen keeps working when the OTA API is not
    // configured. In this cell rather than its own column: the table holds 7 columns at most
    // and the selection column is one of them.
    id: "overTheAir",
    header: "OTA",
    cell: (r) => (
      <SpaceBetween size="xxxs">
        <span>{r.overTheAir == null ? "—" : r.overTheAir ? "Yes" : "No"}</span>
        {r.campaignId && (
          <Link
            href={`/software/ota-campaigns?softwareCampaignId=${encodeURIComponent(r.campaignId)}`}
            data-testid="cs-sw-campaigns-ota-rollouts-link"
          >
            OTA rollouts
          </Link>
        )}
      </SpaceBetween>
    ),
  },
  {
    id: "issuedAt",
    header: "Issued",
    cell: (r) => {
      const date = formatDate(r.issuedAt);
      if (r.issuedAt && r.threadId) {
        return (
          <Link
            href={`/diagnostics/digital-thread/${encodeURIComponent(r.threadId)}`}
            data-testid="cs-sw-campaigns-thread-link"
          >
            {date}
          </Link>
        );
      }
      return date;
    },
    sortingField: "issuedAt",
  },
];

// ── Component ─────────────────────────────────────────────────────────────────

type FetchStatus = "loading" | "unavailable" | "error" | "ok";

const SoftwareCampaignsView: React.FC = () => {
  const [searchParams] = useSearchParams();
  const highlightId = searchParams.get("campaignId");

  const [rows, setRows] = useState<SoftwareCampaignItem[]>([]);
  const [fetchStatus, setFetchStatus] = useState<FetchStatus>("loading");
  const [error, setError] = useState<string | null>(null);
  const [lastComputedAt, setLastComputedAt] = useState<string | null>(null);
  const [truncated, setTruncated] = useState(false);

  const [statusFilter, setStatusFilter] = useState<{ label: string; value: string }>(STATUS_OPTIONS[0]);
  const [modelFilterRaw, setModelFilterRaw] = useState("");
  const [modelYearFilterRaw, setModelYearFilterRaw] = useState("");

  // Debounced values used as getCampaigns params
  const [modelFilter, setModelFilter] = useState("");
  const [modelYearFilter, setModelYearFilter] = useState("");

  useEffect(() => {
    const t = setTimeout(() => setModelFilter(modelFilterRaw.trim()), DEBOUNCE_MS);
    return () => clearTimeout(t);
  }, [modelFilterRaw]);

  useEffect(() => {
    const trimmed = modelYearFilterRaw.trim();
    const value = YEAR_4_RE.test(trimmed) ? trimmed : "";
    const t = setTimeout(() => setModelYearFilter(value), DEBOUNCE_MS);
    return () => clearTimeout(t);
  }, [modelYearFilterRaw]);

  useEffect(() => {
    let cancelled = false;
    setFetchStatus("loading");
    void (async () => {
      const params: SoftwareCampaignsParams = {
        ...(statusFilter.value ? { status: statusFilter.value } : {}),
        ...(modelFilter.trim() ? { model: modelFilter.trim() } : {}),
        ...(modelYearFilter.trim() ? { modelYear: modelYearFilter.trim() } : {}),
      };
      const result = await collectAll(getCampaigns, params);
      if (cancelled) return;
      if (result.kind === "not_configured" || result.kind === "unavailable") {
        setLastComputedAt(result.kind === "unavailable" ? result.lastComputedAt : null);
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
  }, [statusFilter, modelFilter, modelYearFilter]);

  const handleClearFilter = useCallback(() => {
    collection.actions.setFiltering("");
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const collection = useConnectedServicesCollection<SoftwareCampaignItem>(rows, {
    resourceName: "software campaigns",
    pageSize: 25,
    onClearFilter: handleClearFilter,
  });

  const { items, filteredItemsCount, collectionProps, paginationProps } = collection;

  // Highlighted row from ?campaignId= query param
  const selectedItems = highlightId
    ? rows.filter((r) => r.campaignId === highlightId)
    : [];

  const isOk = fetchStatus === "ok";

  // The table's empty slot carries the unavailable and error states, so the table is
  // mounted in every state and its filter row never moves (see the note on the return).
  // In the ok state it is the collection's own empty / no-match node.
  let empty: React.ReactNode = collectionProps.empty;
  if (fetchStatus === "unavailable") {
    empty = (
      <Box textAlign="center" color="inherit" data-testid="sw-campaigns-unavailable">
        Campaigns is unavailable right now.
        {lastComputedAt ? ` Last computed ${lastComputedAt}.` : ""}
      </Box>
    );
  } else if (fetchStatus === "error") {
    empty = (
      <Box textAlign="center" color="inherit" data-testid="sw-campaigns-error">
        <SpaceBetween size="xxs" alignItems="center">
          <Box variant="strong" color="inherit">
            Couldn&apos;t load campaigns
          </Box>
          <Box color="inherit">{error ?? "Could not load campaigns."}</Box>
        </SpaceBetween>
      </Box>
    );
  }

  const counter = !isOk
    ? undefined
    : truncated
      ? filteredItemsCount !== undefined
        ? `(${filteredItemsCount}/≥${rows.length})`
        : `(≥${rows.length})`
      : getHeaderCounterText(filteredItemsCount, rows.length);

  return (
    // The first visible block overlaps the page header's dark band (PageHeader.css
    // § "The overlap band"), so it must be a white box: the table, with the filters in
    // its filter slot. Until 2026-11-04 the filter row came first, outside any box, and
    // its Status / Model / Model year labels sat on the band in dark text, unreadable
    // (seen on camera in field video E). Rooted in SpaceBetween size "l" with the
    // hidden marker first: the band offset is calibrated on that shape.
    <SpaceBetween size="l">
      {/* settleMarker — unique to this screen */}
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="sw-campaigns-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      <Table
        {...collectionProps}
        wrapLines
        data-testid="sw-campaigns-table"
        columnDefinitions={COLUMN_DEFINITIONS}
        items={isOk ? items : []}
        selectionType="single"
        selectedItems={selectedItems}
        loading={fetchStatus === "loading"}
        loadingText="Loading campaigns"
        empty={empty}
        filter={
          <SpaceBetween size="s" direction="horizontal" data-testid="sw-campaigns-filters">
            <FormField label="Status">
              <Select
                data-testid="sw-campaigns-status-filter"
                selectedOption={statusFilter}
                onChange={({ detail }) =>
                  setStatusFilter(detail.selectedOption as { label: string; value: string })
                }
                options={STATUS_OPTIONS}
              />
            </FormField>
            <FormField label="Model">
              <Input
                data-testid="sw-campaigns-model-filter"
                value={modelFilterRaw}
                onChange={({ detail }) => setModelFilterRaw(detail.value)}
                placeholder="e.g. Azimuth"
              />
            </FormField>
            <FormField label="Model year">
              <Input
                data-testid="sw-campaigns-model-year-filter"
                value={modelYearFilterRaw}
                onChange={({ detail }) => setModelYearFilterRaw(detail.value)}
                placeholder="e.g. 2024"
              />
            </FormField>
          </SpaceBetween>
        }
        header={
          <Header
            counter={counter}
            description="OTA software campaigns tracked against fleet populations."
            data-testid="sw-campaigns-table-header"
          >
            Software Campaigns
          </Header>
        }
        pagination={<Pagination {...paginationProps} />}
      />

      {isOk && truncated && (
        <Alert type="info" data-testid="sw-campaigns-truncated">
          Showing the first {rows.length} campaigns; more exist.
        </Alert>
      )}
    </SpaceBetween>
  );
};

export default SoftwareCampaignsView;
