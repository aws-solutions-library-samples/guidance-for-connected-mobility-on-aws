// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * FaultPatternsView — live fault-signature list (stage D task 8.3b).
 *
 * Data: populationClient.getPatterns()
 * Four states: loading · unavailable · error · ok (empty + no-match via collection)
 * Columns (6): code family, top cause, ratio, affected vehicles, first detected, trend
 * Row → /diagnostics/fault-patterns/:patternId
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Container from "@cloudscape-design/components/container";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import Pagination from "@cloudscape-design/components/pagination";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import TextFilter from "@cloudscape-design/components/text-filter";
import React, { useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";

import { getHeaderCounterText, getTextFilterCounterText } from "../../commons/tableI18n";
import { useConnectedServicesCollection } from "../../commons/useConnectedServicesCollection";
import { collectAll, getPatterns, type PatternFacets, type PatternItem, type PatternsParams } from "../../../api/populationClient";
import { formatCohort, formatRatio, trendLabel } from "../../commons/qualityFormat";

// ── Constants ─────────────────────────────────────────────────────────────────

const SETTLE_MARKER = "cs-settle-fault-patterns-signature-table";
const DEBOUNCE_MS = 300;
const CODE_FAMILY_RE = /^[A-Z0-9]{1,8}$/;

// ── Helpers ───────────────────────────────────────────────────────────────────

/** Format "2026-08-01" → "Aug 2026" (first-of-month marker, shown as month). */
function formatDetectedMonth(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(`${iso}T00:00:00Z`);
  if (isNaN(d.getTime())) return iso;
  return d.toLocaleDateString("en-US", { month: "short", year: "numeric", timeZone: "UTC" });
}

// The API's trend vocabulary is rising / stable / falling (maker.py TRENDS);
// "declining" is kept for older cached payloads.
const TREND_TYPE: Record<string, "error" | "warning" | "success"> = {
  rising:    "error",
  stable:    "warning",
  falling:   "success",
  declining: "success",
};

// ── Column definitions (6 columns ≤ 7) ───────────────────────────────────────

const COLUMN_DEFINITIONS: import("@cloudscape-design/components/table").TableProps.ColumnDefinition<PatternItem>[] = [
  {
    id: "codeFamily",
    header: "Code family",
    cell: (row) => row.codeFamily ?? "—",
    sortingField: "codeFamily",
  },
  {
    id: "topCause",
    header: "Top cause",
    cell: (row) => {
      const tc = row.topCause;
      if (!tc) return "—";
      const display = formatCohort(tc.cohortDimension, tc.cohortValue);
      return <span title={display}>{display}</span>;
    },
  },
  {
    id: "ratio",
    header: "Ratio",
    cell: (row) => formatRatio(row.topCause?.rateRatio),
  },
  {
    id: "vehiclesAffected",
    header: "Affected vehicles",
    cell: (row) =>
      row.vehiclesAffected != null ? row.vehiclesAffected.toLocaleString("en-US") : "—",
    sortingField: "vehiclesAffected",
  },
  {
    id: "firstDetected",
    header: "First detected",
    cell: (row) => formatDetectedMonth(row.firstDetectedMonth),
    sortingField: "firstDetectedMonth",
  },
  {
    id: "trend",
    header: "Trend",
    cell: (row) => {
      const t = row.trend;
      if (!t) return <Box color="text-status-inactive">—</Box>;
      const type = TREND_TYPE[t];
      if (!type) return trendLabel(t);
      return (
        <StatusIndicator type={type} data-testid={`fp-trend-${t}`}>
          {trendLabel(t)}
        </StatusIndicator>
      );
    },
  },
];

// ── Component ─────────────────────────────────────────────────────────────────

type FetchStatus = "loading" | "unavailable" | "error" | "ok";

function toSelectOpts(values: readonly string[]): { value: string; label: string }[] {
  return [{ value: "", label: "All" }, ...values.map((v) => ({ value: v, label: v }))];
}
function toYearOpts(values: readonly number[]): { value: string; label: string }[] {
  return [{ value: "", label: "All" }, ...values.map((v) => ({ value: String(v), label: String(v) }))];
}

const FaultPatternsView: React.FC = () => {
  const navigate = useNavigate();
  const [rows, setRows] = useState<PatternItem[]>([]);
  const [facets, setFacets] = useState<PatternFacets | null>(null);
  const [status, setStatus] = useState<FetchStatus>("loading");
  const [error, setError] = useState<string | null>(null);
  const [lastComputedAt, setLastComputedAt] = useState<string | null>(null);
  const [truncated, setTruncated] = useState(false);

  // Filter state (server params)
  const [modelFilter, setModelFilter] = useState({ value: "", label: "All" });
  const [modelYearFilter, setModelYearFilter] = useState({ value: "", label: "All" });
  const [plantFilter, setPlantFilter] = useState({ value: "", label: "All" });
  const [supplierFilter, setSupplierFilter] = useState({ value: "", label: "All" });
  const [codeFamilyRaw, setCodeFamilyRaw] = useState("");
  const [codeFamilyFilter, setCodeFamilyFilter] = useState("");

  // Debounce + validate code family: trim, upper-case, require ^[A-Z0-9]{1,8}$
  useEffect(() => {
    const trimmed = codeFamilyRaw.trim().toUpperCase();
    const value = CODE_FAMILY_RE.test(trimmed) ? trimmed : "";
    const t = setTimeout(() => setCodeFamilyFilter(value), DEBOUNCE_MS);
    return () => clearTimeout(t);
  }, [codeFamilyRaw]);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const params: PatternsParams = {
        ...(modelFilter.value ? { model: modelFilter.value } : {}),
        ...(modelYearFilter.value ? { modelYear: modelYearFilter.value } : {}),
        ...(plantFilter.value ? { plant: plantFilter.value } : {}),
        ...(supplierFilter.value ? { supplierId: supplierFilter.value } : {}),
        ...(codeFamilyFilter ? { codeFamily: codeFamilyFilter } : {}),
      };
      // Collect all pages; preserve facets from the first page
      const firstResult = await getPatterns(params);
      if (cancelled) return;
      if (firstResult.kind === "not_configured") { setStatus("unavailable"); return; }
      if (firstResult.kind === "unavailable") { setLastComputedAt(firstResult.lastComputedAt); setStatus("unavailable"); return; }
      if (firstResult.kind === "error") { setError(firstResult.message); setStatus("error"); return; }
      if (firstResult.body.facets) setFacets(firstResult.body.facets);
      if (!firstResult.body.nextPageToken) {
        setRows([...firstResult.body.data]);
        setTruncated(false);
        setStatus("ok");
        return;
      }
      // More pages: collect remaining
      const moreResult = await collectAll(getPatterns, { ...params, pageToken: firstResult.body.nextPageToken });
      if (cancelled) return;
      if (moreResult.kind !== "ok") {
        // Later page failed: error state, never show a partial list as whole (C-W9)
        const message = moreResult.kind === "error"
          ? moreResult.message
          : "The rest of the list couldn't be loaded.";
        setError(message);
        setStatus("error");
        return;
      }
      setRows([...firstResult.body.data, ...moreResult.body.items]);
      setTruncated(moreResult.body.truncated);
      setStatus("ok");
    })();
    return () => { cancelled = true; };
  }, [modelFilter, modelYearFilter, plantFilter, supplierFilter, codeFamilyFilter]);

  const handleClearFilter = useCallback(() => {
    collection.actions.setFiltering("");
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const collection = useConnectedServicesCollection<PatternItem>(rows, {
    resourceName: "fault patterns",
    pageSize: 25,
    onClearFilter: handleClearFilter,
  });

  const { items, filteredItemsCount, collectionProps, filterProps, paginationProps } = collection;

  const handleRowClick = (row: PatternItem): void => {
    if (row.patternId) {
      navigate(`/diagnostics/fault-patterns/${encodeURIComponent(row.patternId)}`);
    }
  };

  return (
    <SpaceBetween size="l">
      {/* settleMarker — unique to this screen, asserted by registry-completeness P1 */}
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="fault-patterns-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      {/* Filters — first visible block, inside a Container, outside the status branches.
          The page body is pulled up into the bottom of the dark page-header band
          (PageHeader.css, `.cs-header + .cs-page-body`), so whatever this screen shows
          first sits partly on that band. As a bare row the FormField labels were dark
          text on the dark band and unreadable (issue
          2026-11-10-cs-fault-patterns-filter-labels-contrast). The Container gives them
          a white card, and putting it before the loading / unavailable / error blocks
          keeps it first in every state. It stays mounted in error / unavailable (C-W1). */}
      <Container data-testid="fault-patterns-filters">
        <SpaceBetween size="s" direction="horizontal">
          <FormField label="Model">
            <Select
              data-testid="fp-model-filter"
              selectedOption={modelFilter}
              onChange={({ detail }) => setModelFilter(detail.selectedOption as { value: string; label: string })}
              options={toSelectOpts(facets?.models ?? [])}
            />
          </FormField>
          <FormField label="Model year">
            <Select
              data-testid="fp-model-year-filter"
              selectedOption={modelYearFilter}
              onChange={({ detail }) => setModelYearFilter(detail.selectedOption as { value: string; label: string })}
              options={toYearOpts(facets?.modelYears ?? [])}
            />
          </FormField>
          <FormField label="Plant">
            <Select
              data-testid="fp-plant-filter"
              selectedOption={plantFilter}
              onChange={({ detail }) => setPlantFilter(detail.selectedOption as { value: string; label: string })}
              options={toSelectOpts(facets?.plants ?? [])}
            />
          </FormField>
          <FormField label="Supplier">
            <Select
              data-testid="fp-supplier-filter"
              selectedOption={supplierFilter}
              onChange={({ detail }) => setSupplierFilter(detail.selectedOption as { value: string; label: string })}
              options={toSelectOpts(facets?.supplierIds ?? [])}
            />
          </FormField>
          <FormField label="Code family">
            <Input
              data-testid="fp-code-family-filter"
              value={codeFamilyRaw}
              onChange={({ detail }) => setCodeFamilyRaw(detail.value)}
              placeholder="e.g. P0AA"
            />
          </FormField>
        </SpaceBetween>
      </Container>

      {status === "loading" && (
        <Box data-testid="fault-patterns-loading">
          <Spinner /> Loading fault patterns…
        </Box>
      )}

      {status === "unavailable" && (
        <Alert type="info" data-testid="fault-patterns-unavailable">
          Fault patterns is unavailable right now.
          {lastComputedAt ? ` Last computed ${lastComputedAt}.` : ""}
        </Alert>
      )}

      {status === "error" && (
        <Alert type="error" data-testid="fault-patterns-error">
          {error ?? "Could not load fault patterns."}
        </Alert>
      )}


      {status === "ok" && (
        <SpaceBetween size="m">
          {truncated && (
            <Alert type="info" data-testid="fault-patterns-truncated">
              Showing the first {rows.length} fault patterns; more exist.
            </Alert>
          )}
          <Table
          {...collectionProps}
          wrapLines
          data-testid="fault-patterns-table"
          columnDefinitions={COLUMN_DEFINITIONS}
          items={items}
          loadingText="Loading fault patterns"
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
              description="Fault-code clusters across the vehicle population."
              data-testid="fault-patterns-table-header"
            >
              Fault Patterns
            </Header>
          }
          filter={
            <TextFilter
              {...filterProps}
              filteringPlaceholder="Find fault patterns"
              countText={getTextFilterCounterText(filteredItemsCount ?? rows.length, rows.length)}
            />
          }
          pagination={<Pagination {...paginationProps} />}
        />
        </SpaceBetween>
      )}
    </SpaceBetween>
  );
};

export default FaultPatternsView;
