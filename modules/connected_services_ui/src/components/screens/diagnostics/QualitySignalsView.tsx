// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * QualitySignalsView — live quality signals + health rollup (stage D task 8.3c).
 *
 * Data:
 *   getSignals()      → signals table (code family, cohort, 30d/90d rate, rise ratio,
 *                        events 30d, first signal)
 *   getHealthRollup() → cohort-dimension Select + flat rollup table + managed-vehicle total
 *
 * Four states per half: loading · unavailable · error · ok
 * The two halves are independent — one can show while the other is unavailable.
 *
 * `?minRise=<number>` (Command Center spec § D7, the Quality tile's click-through) keeps
 * only signals with `riseRatio >= minRise`, shown as a dismissible token beside the text
 * filter. A value that is not a finite number is ignored.
 *
 * `?minAffected=<int>` keeps only signals with `vehiclesAffected30d >= minAffected` (a null
 * count is excluded), with its own token. The Quality tile links with both
 * (`?minRise=2&minAffected=10`) so the list matches the headline's rule. A value that is not
 * a non-negative integer is ignored.
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import Pagination from "@cloudscape-design/components/pagination";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import TextFilter from "@cloudscape-design/components/text-filter";
import TokenGroup from "@cloudscape-design/components/token-group";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";

import { getHeaderCounterText, getTextFilterCounterText } from "../../commons/tableI18n";
import { useConnectedServicesCollection } from "../../commons/useConnectedServicesCollection";
import {
  collectAll,
  getHealthRollup,
  getSignals,
  type HealthRollupBody,
  type SignalItem,
} from "../../../api/populationClient";
import {
  formatCohort,
  formatRatePer1000,
  formatRatio,
  healthKindLabel,
  severityLabel,
} from "../../commons/qualityFormat";

// ── Constants ─────────────────────────────────────────────────────────────────

const SETTLE_MARKER = "cs-settle-quality-signals-trend-panel";

const DIMENSION_OPTIONS = [
  { value: "model", label: "Model" },
  { value: "model_year", label: "Model year" },
  { value: "assembly_plant", label: "Plant" },
  { value: "fleet_type", label: "Fleet type" },
] as const;

// ── Helpers ───────────────────────────────────────────────────────────────────

function formatDate(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  return d.toLocaleDateString("en-US", {
    month: "short", day: "numeric", year: "numeric", timeZone: "UTC",
  });
}

/** `?minRise=` as a number, or null when absent or not a finite number. */
export function parseMinRise(raw: string | null): number | null {
  if (raw === null || raw.trim() === "") return null;
  const n = Number(raw);
  return Number.isFinite(n) ? n : null;
}

/** `?minAffected=` as a non-negative integer, or null when absent or not one. */
export function parseMinAffected(raw: string | null): number | null {
  if (raw === null || !/^\d+$/.test(raw.trim())) return null;
  return Number(raw.trim());
}

// ── Signals columns (7 ≤ 7) ──────────────────────────────────────────────────

const SIGNALS_COLUMNS: import("@cloudscape-design/components/table").TableProps.ColumnDefinition<SignalItem>[] = [
  {
    id: "codeFamily",
    header: "Code family",
    cell: (row) => row.codeFamily ?? "—",
    sortingField: "codeFamily",
  },
  {
    id: "cohort",
    header: "Cohort",
    cell: (row) => formatCohort(row.cohortDimension, row.cohortValue),
  },
  {
    id: "rate30d",
    header: "30-day rate per 1,000 vehicles",
    cell: (row) => formatRatePer1000(row.rate30d),
    sortingField: "rate30d",
  },
  {
    id: "rate90d",
    header: "90-day rate per 1,000 vehicles",
    cell: (row) => formatRatePer1000(row.rate90d),
    sortingField: "rate90d",
  },
  {
    id: "riseRatio",
    header: "Rise ratio",
    cell: (row) => formatRatio(row.riseRatio),
    sortingField: "riseRatio",
  },
  {
    id: "events30d",
    header: "Events (30 d)",
    cell: (row) => row.events30d != null ? row.events30d.toLocaleString("en-US") : "—",
    sortingField: "events30d",
  },
  {
    id: "firstSignal",
    header: "First signal",
    cell: (row) => formatDate(row.firstSignalDate),
    sortingField: "firstSignalDate",
  },
];

// ── Rollup flat rows ──────────────────────────────────────────────────────────

interface FlatRollupRow {
  cohortValue: string;
  kind: string;
  severity: string;
  count: number;
}

function flattenRollup(body: HealthRollupBody): FlatRollupRow[] {
  const rows: FlatRollupRow[] = [];
  for (const row of body.data) {
    const cv = row.cohortValue ?? "—";
    for (const [kind, severityCounts] of Object.entries(row.kindCounts)) {
      for (const [severity, count] of Object.entries(severityCounts)) {
        rows.push({ cohortValue: cv, kind, severity, count });
      }
    }
  }
  return rows;
}

const ROLLUP_COLUMNS: import("@cloudscape-design/components/table").TableProps.ColumnDefinition<FlatRollupRow>[] = [
  { id: "cohortValue", header: "Cohort",   cell: (r) => r.cohortValue },
  { id: "kind",        header: "Kind",     cell: (r) => healthKindLabel(r.kind) },
  { id: "severity",    header: "Severity", cell: (r) => severityLabel(r.severity) },
  { id: "count",       header: "Count",    cell: (r) => r.count.toLocaleString("en-US"), sortingField: "count" },
];

// ── Component ─────────────────────────────────────────────────────────────────

type FetchStatus = "loading" | "unavailable" | "error" | "ok";

const QualitySignalsView: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const minRise = parseMinRise(searchParams.get("minRise"));
  const minAffected = parseMinAffected(searchParams.get("minAffected"));
  // ── Signals state ──────────────────────────────────────────────────────────
  const [signalRows, setSignalRows]       = useState<SignalItem[]>([]);
  const [sigStatus, setSigStatus]         = useState<FetchStatus>("loading");
  const [sigError, setSigError]           = useState<string | null>(null);
  const [sigLastAt, setSigLastAt]         = useState<string | null>(null);
  const [sigTruncated, setSigTruncated]   = useState(false);

  // ── Rollup state ───────────────────────────────────────────────────────────
  const [flatRollup, setFlatRollup]       = useState<FlatRollupRow[]>([]);
  const [rollupTotalVins, setRollupTotalVins] = useState<number | null>(null);
  const [rollupStatus, setRollupStatus]   = useState<FetchStatus>("loading");
  const [rollupError, setRollupError]     = useState<string | null>(null);
  const [rollupLastAt, setRollupLastAt]   = useState<string | null>(null);
  const [dimension, setDimension]         = useState("model");

  // ── Fetch signals ──────────────────────────────────────────────────────────
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      setSigStatus("loading");
      const result = await collectAll(getSignals, {});
      if (cancelled) return;
      if (result.kind === "not_configured") {
        setSigStatus("unavailable");
      } else if (result.kind === "unavailable") {
        setSigLastAt(result.lastComputedAt);
        setSigStatus("unavailable");
      } else if (result.kind === "error") {
        setSigError(result.message);
        setSigStatus("error");
      } else {
        setSignalRows([...result.body.items]);
        setSigTruncated(result.body.truncated);
        setSigStatus("ok");
      }
    })();
    return () => { cancelled = true; };
  }, []);

  // ── Fetch rollup ───────────────────────────────────────────────────────────
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      setRollupStatus("loading");
      const result = await getHealthRollup(dimension);
      if (cancelled) return;
      if (result.kind === "not_configured") {
        setRollupStatus("unavailable");
      } else if (result.kind === "unavailable") {
        setRollupLastAt(result.lastComputedAt);
        setRollupStatus("unavailable");
      } else if (result.kind === "error") {
        setRollupError(result.message);
        setRollupStatus("error");
      } else {
        setFlatRollup(flattenRollup(result.body));
        setRollupTotalVins(result.body.totalManagedVins);
        setRollupStatus("ok");
      }
    })();
    return () => { cancelled = true; };
  }, [dimension]);

  // ── Collections ────────────────────────────────────────────────────────────
  const handleClearSignals = useCallback(() => {
    sigCollection.actions.setFiltering("");
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const shownSignals = useMemo(
    () =>
      signalRows.filter(
        (r) =>
          (minRise === null || (r.riseRatio !== null && r.riseRatio >= minRise)) &&
          (minAffected === null ||
            (r.vehiclesAffected30d !== null && r.vehiclesAffected30d >= minAffected)),
      ),
    [signalRows, minRise, minAffected],
  );

  const clearParam = useCallback(
    (name: string) => {
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          next.delete(name);
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );
  const clearMinRise = useCallback(() => clearParam("minRise"), [clearParam]);
  const clearMinAffected = useCallback(() => clearParam("minAffected"), [clearParam]);

  const sigCollection = useConnectedServicesCollection<SignalItem>(shownSignals, {
    resourceName: "quality signals",
    pageSize: 25,
    onClearFilter: handleClearSignals,
  });

  const handleClearRollup = useCallback(() => {
    rollupCollection.actions.setFiltering("");
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const rollupCollection = useConnectedServicesCollection<FlatRollupRow>(flatRollup, {
    resourceName: "rollup rows",
    pageSize: 25,
    onClearFilter: handleClearRollup,
  });

  const selectedDimension = DIMENSION_OPTIONS.find((o) => o.value === dimension) ?? DIMENSION_OPTIONS[0];

  return (
    <SpaceBetween size="l">
      {/* settleMarker — unique to this screen, asserted by registry-completeness P1 */}
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="quality-signals-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      {/* ── Signals table ─────────────────────────────────────────────────── */}
      {sigStatus === "loading" && (
        <Box data-testid="signals-loading">
          <Spinner /> Loading quality signals…
        </Box>
      )}

      {sigStatus === "unavailable" && (
        <Alert type="info" data-testid="signals-unavailable">
          Quality signals is unavailable right now.
          {sigLastAt ? ` Last computed ${sigLastAt}.` : ""}
        </Alert>
      )}

      {sigStatus === "error" && (
        <Alert type="error" data-testid="signals-error">
          {sigError ?? "Could not load quality signals."}
        </Alert>
      )}

      {sigStatus === "ok" && sigTruncated && (
        <Alert type="info" data-testid="signals-truncated">
          Showing the first {signalRows.length} quality signals; more exist.
        </Alert>
      )}

      {sigStatus === "ok" && (
        <Table
          {...sigCollection.collectionProps}
          wrapLines
          data-testid="signals-table"
          columnDefinitions={SIGNALS_COLUMNS}
          items={sigCollection.items}
          loadingText="Loading signals"
          header={
            <Header
              counter={
                sigTruncated
                  ? sigCollection.filteredItemsCount !== undefined
                    ? `(${sigCollection.filteredItemsCount}/≥${shownSignals.length})`
                    : `(≥${shownSignals.length})`
                  : getHeaderCounterText(sigCollection.filteredItemsCount, shownSignals.length)
              }
              description="Rising quality signals across the vehicle population."
            >
              Quality Signals
            </Header>
          }
          filter={
            <SpaceBetween size="xs">
              <TextFilter
                {...sigCollection.filterProps}
                filteringPlaceholder="Find signals"
                countText={getTextFilterCounterText(
                  sigCollection.filteredItemsCount ?? shownSignals.length,
                  shownSignals.length,
                )}
              />
              {minRise !== null && (
                <TokenGroup
                  data-testid="signals-min-rise-filter"
                  items={[
                    {
                      label: `Rise ratio ≥ ${String(minRise)}`,
                      dismissLabel: "Remove the rise ratio filter",
                    },
                  ]}
                  onDismiss={clearMinRise}
                />
              )}
              {minAffected !== null && (
                <TokenGroup
                  data-testid="signals-min-affected-filter"
                  items={[
                    {
                      label: `Cars affected ≥ ${String(minAffected)}`,
                      dismissLabel: "Remove the cars affected filter",
                    },
                  ]}
                  onDismiss={clearMinAffected}
                />
              )}
            </SpaceBetween>
          }
          pagination={<Pagination {...sigCollection.paginationProps} />}
        />
      )}

      {/* ── Health rollup ──────────────────────────────────────────────────── */}
      <Container
        header={
          <Header
            variant="h2"
            description="Health rollup counts by cohort, kind, and severity."
          >
            Health Rollup
          </Header>
        }
        data-testid="rollup-container"
      >
        <SpaceBetween size="m">
          <Select
            data-testid="rollup-dimension-select"
            selectedOption={selectedDimension}
            onChange={({ detail }) => {
              setDimension(detail.selectedOption.value ?? "model");
            }}
            options={[...DIMENSION_OPTIONS]}
            ariaLabel="Cohort dimension"
          />

          {rollupStatus === "loading" && (
            <Box data-testid="rollup-loading">
              <Spinner /> Loading health rollup…
            </Box>
          )}

          {rollupStatus === "unavailable" && (
            <Alert type="info" data-testid="rollup-unavailable">
              Health rollup is unavailable right now.
              {rollupLastAt ? ` Last computed ${rollupLastAt}.` : ""}
            </Alert>
          )}

          {rollupStatus === "error" && (
            <Alert type="error" data-testid="rollup-error">
              {rollupError ?? "Could not load health rollup."}
            </Alert>
          )}

          {rollupStatus === "ok" && (
            <SpaceBetween size="s">
              <Table
                {...rollupCollection.collectionProps}
                wrapLines
                data-testid="rollup-table"
                columnDefinitions={ROLLUP_COLUMNS}
                items={rollupCollection.items}
                loadingText="Loading rollup"
                header={
                  <Header
                    counter={getHeaderCounterText(
                      rollupCollection.filteredItemsCount,
                      flatRollup.length,
                    )}
                  >
                    Cohort breakdown
                  </Header>
                }
                pagination={<Pagination {...rollupCollection.paginationProps} />}
              />
              {rollupTotalVins != null && (
                <Box data-testid="rollup-total-vins">
                  Managed vehicles: {rollupTotalVins.toLocaleString("en-US")}
                </Box>
              )}
            </SpaceBetween>
          )}
        </SpaceBetween>
      </Container>
    </SpaceBetween>
  );
};

export default QualitySignalsView;
