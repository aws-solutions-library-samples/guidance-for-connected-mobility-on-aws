// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * LifecycleView — fleet-level sell-timing and maintenance lifecycle summary,
 * combined with the ADP-wide population view on one page.
 *
 * Spec: .kiro/specs/2026-09-30-cms-adp-convergence-stage1 § D10, decisions.md
 *       "Task 2.14 started; rulings before build" and "2.14 response contract"
 *
 * Architecture:
 *   - ONE request per page load to GET /api/v1/fleet-intelligence/lifecycle
 *   - The response carries both the fleet block (summary/fleetMonthlyTrend/rows)
 *     and the population block (population / populationUnavailable).
 *   - CmsLifecycleView renders the fleet block (Zones 1-3, unchanged behavior).
 *   - AdpLifecycleView renders the population block below it.
 *   - No scope toggle, no fleet picker lock, no scope query parameter.
 *
 * Three zones (fleet block, per original spec .kiro/specs/2026-09-14…):
 *   Zone 1 — 6 KPI cards (totalVehicles, sell counts, tire count)
 *   Zone 2 — sell-status donut, crossover histogram, maintenance trend line
 *   Zone 3 — vehicle table with threshold-colored crossover column
 *
 * Key spec constraints enforced here (and mutation-tested in T3.1 gate):
 *   - Donut slice values come from summary.*Count (server), NOT a client re-tally.
 *   - Histogram bins are client-computed from rows[], BINS array exported below.
 *   - rSquaredMeaningful=false vehicles render distinctly (grey indicator).
 *   - ALL_FLEETS_ID → no fleetId param sent (identical to FleetCostDashboard).
 *   - Row click → navigate('/vehicles/management/' + vehicleId).
 *   - Reference line uses summary.avgMonthlyDepreciation, not a hardcoded value. It is
 *     drawn as a `{ type: "threshold", y }` series: Cloudscape LineChart has no
 *     `referenceLines` prop, and passing one drew nothing
 *     (issues/2026-09-26-fi-lifecycle-trend-reference-line-never-renders/).
 *
 * Labels:
 *   - The KPI cards and the donut slices both take their names from SELL_STATUS_LABELS,
 *     so one count carries one name on the page. The healthy category reads
 *     "Good Standing" so it is not confused with the tire column's "Healthy".
 *   - PieChart puts each slice's title in its visible label and its aria-label, so the
 *     words appear several times on the page; tests scope their queries to the chart
 *     or card they check (issues/2026-10-04-lifecycle-sell-status-internal-keys/).
 *   - Vehicles with too little history for a fit (rSquaredMeaningful=false, fewer than
 *     three months of maintenance cost) have ONE name on the page: "Not Enough History"
 *     on the KPI card and donut slice (Title Case, like their neighbours), "Not enough
 *     history" in the histogram bin and the table cells (sentence case, like theirs), as
 *     the ADP block below calls them. It used to be "Insufficient Data", "No R² Fit",
 *     "Insufficient data" and "Insufficient" (issues/2026-10-05-lifecycle-page-wording/).
 *     data-bin="Insufficient" is kept for attribute-based mutation tests.
 *   - The donut centre shows summary.totalVehicles; it used to show the words
 *     "total vehicles" with no number.
 */

import React, { useEffect, useState } from "react";
import { useCollection } from "@cloudscape-design/collection-hooks";
import {
  Box,
  ColumnLayout,
  Container,
  Header,
  KeyValuePairs,
  Pagination,
  PropertyFilter,
  SpaceBetween,
  StatusIndicator,
  Table,
  Alert,
} from "@cloudscape-design/components";
import BarChart from "@cloudscape-design/components/bar-chart";
import LineChart from "@cloudscape-design/components/line-chart";
import PieChart from "@cloudscape-design/components/pie-chart";
import {
  colorTextStatusError,
  colorTextLinkDefault,
} from "@cloudscape-design/design-tokens";
import { useNavigate } from "react-router-dom";
import { getApiEndpoint } from "../../config/api";
import { authFetch } from "../../utils/authFetch";
import { ProvenanceBadge } from "../provenance";
import type { ProvenanceValue } from "../provenance";
import { useFleetFilter } from "../fleet-filter/FleetFilter";
import { ALL_FLEETS_ID } from "../fleet-picker/useFleetSelection";
import { AdpLifecycleView } from "./AdpLifecycleView";
import type { PopulationBlock, PopulationUnavailable } from "./AdpLifecycleView";

// ---------------------------------------------------------------------------
// Types — D3 row shape
// ---------------------------------------------------------------------------

interface TirePosition {
  position: string;
  treadDepthMm: number;
  wearCategory: string;
  needsReplacement: boolean;
}

export interface LifecycleRow {
  vehicleId: string;
  vin: string;
  fleetId: string;
  make: string;
  model: string;
  year: number;
  purchasePrice: number;
  seriesLengthMonths: number;
  crossoverMonth: string | null;
  monthsUntilCrossover: number | null;
  /** Maintenance already at or above depreciation in the data month (null months). Absent from older API builds. */
  crossoverPassed?: boolean;
  rSquared: number;
  rSquaredMeaningful: boolean;
  currentMonthlyMaintenance: number;
  monthlyDepreciation: number;
  tireStatus: "healthy" | "monitor" | "needs_replacement" | "unknown";
  tirePositions: TirePosition[];
  provenance: ProvenanceValue;
}

export interface LifecycleSummary {
  totalVehicles: number;
  sellRecommendedCount: number;
  sellSoonCount: number;
  healthyCount: number;
  insufficientDataCount: number;
  /** Past-crossover vehicles; included in sellRecommendedCount. Absent from older API builds. */
  pastCrossoverCount?: number;
  tiresNeedReplacementCount: number;
  avgMonthsToCrossover: number | null;
  avgMonthlyDepreciation: number;
  horizonMonths: number;
}

export interface FleetMonthlyTrendPoint {
  yearMonth: string;
  avgMaintenance: number;
  vehicleCount: number;
}

/**
 * Unified lifecycle response — fleet block at the top level, population block
 * added per the 2.14 response contract.
 */
export interface LifecycleResponse {
  summary: LifecycleSummary;
  fleetMonthlyTrend: FleetMonthlyTrendPoint[];
  rows: LifecycleRow[];
  provenance: ProvenanceValue;
  computedAt?: string;
  /** The ADP-wide population block. null when the rollup artifact is missing. */
  population?: PopulationBlock | null;
  /** Present when population is null; gives the last known computedAt. */
  populationUnavailable?: PopulationUnavailable;
}

/**
 * Section heading for the fleet block (spec requirement, user 2026-10-02).
 * Must equal "Your fleets".
 */
export const CMS_SCOPE_HEADING = "Your fleets";

/**
 * Visible names of the four sell-status categories. The KPI cards and the
 * sell-status donut both read these, so each count has one name on the page.
 */
export const SELL_STATUS_LABELS = {
  sellRecommended: "Sell Recommended",
  sellSoon: "Sell Soon",
  healthy: "Good Standing",
  insufficientData: "Not Enough History",
} as const;

/** The same name in sentence case, for histogram labels and table cells. */
export const NOT_ENOUGH_HISTORY = "Not enough history";

/**
 * Label for a vehicle whose maintenance already exceeds its depreciation (the API's
 * crossoverPassed). It has no months until crossover; before 2026-10-07 such vehicles
 * read "one month out" (issue 2026-10-07-lifecycle-crossed-shown-as-one-month).
 */
export const PAST_CROSSOVER = "Past crossover";

// ---------------------------------------------------------------------------
// BINS — exported so mutation tests can rebind edges without monkeypatching JSX.
// Bin logic per spec § D9: helper takes (m, r, p) where
//   m = monthsUntilCrossover (number | null)
//   r = rSquaredMeaningful (boolean)
//   p = crossoverPassed (boolean; false when the API omits it)
// ---------------------------------------------------------------------------

export const BINS: Array<{
  label: string;
  test: (m: number | null, r: boolean, p: boolean) => boolean;
}> = [
  { label: PAST_CROSSOVER, test: (_m, r, p) => r && p },
  { label: "0-6",          test: (m, r, p) => r && !p && m !== null && m >= 0 && m <= 6 },
  { label: "7-12",         test: (m, r, p) => r && !p && m !== null && m >= 7 && m <= 12 },
  { label: "13-18",        test: (m, r, p) => r && !p && m !== null && m >= 13 && m <= 18 },
  { label: "19-24",        test: (m, r, p) => r && !p && m !== null && m >= 19 && m <= 24 },
  { label: "25-36",        test: (m, r, p) => r && !p && m !== null && m >= 25 && m <= 36 },
  { label: "No crossover", test: (m, r, p) => r && !p && m === null },
  { label: "Insufficient", test: (_m, r) => !r },
];

// Visible histogram labels: the "Insufficient" bin is shown as NOT_ENOUGH_HISTORY.
const HISTOGRAM_VISIBLE_LABELS: Record<string, string> = {
  "Insufficient": NOT_ENOUGH_HISTORY,
};
const histogramXDomain = BINS.map((b) => HISTOGRAM_VISIBLE_LABELS[b.label] ?? b.label);

// ---------------------------------------------------------------------------
// Formatting helpers
// ---------------------------------------------------------------------------

const fmtMoney = (n: number) =>
  `$${n.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: 0 })}`;

const chartI18n = {
  filterLabel: "Filter",
  filterPlaceholder: "Filter data",
  filterSelectedAriaLabel: "selected",
  legendAriaLabel: "Legend",
  chartAriaRoleDescription: "chart",
  xAxisAriaRoleDescription: "x axis",
  yAxisAriaRoleDescription: "y axis",
  detailPopoverDismissAriaLabel: "Dismiss",
};

// ---------------------------------------------------------------------------
// CmsLifecycleView props — receives pre-fetched data from LifecycleView
// ---------------------------------------------------------------------------

interface CmsLifecycleViewProps {
  data: LifecycleResponse | null;
  loading: boolean;
  error: string | null;
}

// ---------------------------------------------------------------------------
// CmsLifecycleView — the fleet block (Zones 1-3, unchanged behavior)
// ---------------------------------------------------------------------------

const CmsLifecycleView: React.FC<CmsLifecycleViewProps> = ({ data, loading, error }) => {
  const navigate = useNavigate();

  const summary = data?.summary;
  const rows = data?.rows ?? [];
  const trend = data?.fleetMonthlyTrend ?? [];
  const provenance: ProvenanceValue = data?.provenance ?? null;

  // -------------------------------------------------------------------------
  // T1.1 — useCollection for Zone 3 vehicle table: pagination (page size 25),
  // property filtering on 6 fields, default sort on Vehicle column.
  // Pattern: same as ActionQueuePanel (spec constraint T1.1).
  // -------------------------------------------------------------------------
  const {
    items: tableItems,
    paginationProps,
    propertyFilterProps,
    collectionProps,
  } = useCollection(rows, {
    pagination: { pageSize: 25 },
    sorting: {
      defaultState: {
        sortingColumn: { sortingField: "vehicleId" },
        isDescending: false,
      },
    },
    propertyFiltering: {
      filteringProperties: [
        { key: "vehicleId", propertyLabel: "Vehicle ID",   groupValuesLabel: "Vehicle IDs" },
        { key: "vin",       propertyLabel: "VIN",          groupValuesLabel: "VINs" },
        { key: "fleetId",   propertyLabel: "Fleet",        groupValuesLabel: "Fleets" },
        { key: "make",      propertyLabel: "Make",         groupValuesLabel: "Makes" },
        { key: "model",     propertyLabel: "Model",        groupValuesLabel: "Models" },
        { key: "tireStatus",propertyLabel: "Tire Status",  groupValuesLabel: "Tire statuses" },
      ],
    },
  });

  // -------------------------------------------------------------------------
  // Histogram bin computation — client-side from rows[] (spec D9)
  // -------------------------------------------------------------------------
  const binCounts = BINS.map((bin) =>
    rows.filter((row) =>
      bin.test(row.monthsUntilCrossover, row.rSquaredMeaningful, row.crossoverPassed === true)
    ).length
  );

  // -------------------------------------------------------------------------
  // Donut slices — from summary.*Count (server, NOT a client re-tally per spec D9).
  // PieChart shows each slice's title as its label and in its aria-label.
  // -------------------------------------------------------------------------
  const donutSlices = summary
    ? [
        {
          title: SELL_STATUS_LABELS.sellRecommended,
          value: summary.sellRecommendedCount,
          sliceKey: "sell-recommended",
        },
        {
          title: SELL_STATUS_LABELS.sellSoon,
          value: summary.sellSoonCount,
          sliceKey: "sell-soon",
        },
        {
          title: SELL_STATUS_LABELS.healthy,
          value: summary.healthyCount,
          sliceKey: "healthy",
        },
        {
          title: SELL_STATUS_LABELS.insufficientData,
          value: summary.insufficientDataCount,
          sliceKey: "insufficient-data",
        },
      ]
    : [];

  const pieChartData = donutSlices.map((s) => ({
    title: s.title,
    value: s.value,
  }));

  // -------------------------------------------------------------------------
  // Trend line data — from fleetMonthlyTrend (server)
  // -------------------------------------------------------------------------
  const avgDepreciation = summary?.avgMonthlyDepreciation ?? 0;
  const maintenanceSeriesTitle = "Avg maintenance ($/mo)";

  const trendSeries =
    trend.length > 0
      ? [
          {
            title: maintenanceSeriesTitle,
            type: "line" as const,
            data: trend.map((pt) => ({
              x: new Date(pt.yearMonth + "-01"),
              y: pt.avgMaintenance,
            })),
          },
          ...(avgDepreciation > 0
            ? [
                {
                  title: `Avg monthly depreciation (${fmtMoney(avgDepreciation)}/mo)`,
                  type: "threshold" as const,
                  y: avgDepreciation,
                  color: colorTextStatusError,
                },
              ]
            : []),
        ]
      : [];

  // Test marker read from the series the chart actually draws.
  const thresholdSeries = trendSeries.find((s) => s.type === "threshold") as
    | { y: number }
    | undefined;
  const thresholdY = thresholdSeries?.y ?? 0;

  // Error state
  if (error) {
    return (
      <Container>
        <Alert type="error" header="Failed to load fleet lifecycle data">
          {error}
        </Alert>
      </Container>
    );
  }

  // -------------------------------------------------------------------------
  // Crossover threshold color helper (spec D4)
  // -------------------------------------------------------------------------
  const crossoverStatusType = (
    months: number | null,
    meaningful: boolean,
    passed: boolean
  ): "error" | "warning" | "success" | "stopped" => {
    if (!meaningful) return "stopped";
    if (passed) return "error";
    if (months === null) return "success";
    if (months <= 6) return "error";
    if (months <= 12) return "warning";
    return "success";
  };

  return (
    <SpaceBetween size="l">
      {/* ------------------------------------------------------------------ */}
      {/* Zone 1: KPI Cards                                                    */}
      {/* ------------------------------------------------------------------ */}
      <Container
        header={
          <Header
            variant="h2"
            description={
              <SpaceBetween size="xs" direction="horizontal">
                <span>Fleet sell-timing and maintenance lifecycle summary</span>
                {/* T1.3: gate on !loading — null provenance during load = "Provenance unknown"
                    which is misleading. A loaded null is a valid unknown state. */}
                {!loading && <ProvenanceBadge provenance={provenance} variant="panel" />}
              </SpaceBetween>
            }
          >
            {CMS_SCOPE_HEADING}
          </Header>
        }
      >
        <div data-testid="kpi-cards">
          <KeyValuePairs
            columns={6}
            items={[
              {
                // issues/2026-10-09-lifecycle-count-and-labels/: Cost per mile
                // shows a larger "vehicles billed" count. The lifecycle number
                // is the subset with enough history for a sell-timing fit.
                // Label it so the two numbers don't contradict each other
                // across the IG shots.
                label: "Lifecycle Population",
                info: (
                  <Box variant="small" color="text-body-secondary">
                    Vehicles with enough cost history for a sell-timing fit
                  </Box>
                ),
                value: loading ? "—" : String(summary?.totalVehicles ?? 0),
              },
              {
                label: SELL_STATUS_LABELS.sellRecommended,
                value: loading ? "—" : String(summary?.sellRecommendedCount ?? 0),
              },
              {
                label: SELL_STATUS_LABELS.sellSoon,
                value: loading ? "—" : String(summary?.sellSoonCount ?? 0),
              },
              {
                label: SELL_STATUS_LABELS.healthy,
                value: loading ? "—" : String(summary?.healthyCount ?? 0),
              },
              {
                label: SELL_STATUS_LABELS.insufficientData,
                value: loading ? "—" : String(summary?.insufficientDataCount ?? 0),
              },
              {
                label: "Tires Need Replacement",
                value: loading ? "—" : String(summary?.tiresNeedReplacementCount ?? 0),
              },
            ]}
          />
        </div>
      </Container>

      {/* ------------------------------------------------------------------ */}
      {/* Zone 2: Three charts                                                  */}
      {/* ------------------------------------------------------------------ */}
      <ColumnLayout columns={3} borders="vertical">
        {/* Zone 2a: Sell-status donut */}
        <div data-testid="sell-status-donut">
          <SpaceBetween size="s">
            <Header
              variant="h3"
              description={
                /* T1.3: gate on !loading — badge hides while loading, shows after */
                !loading && <ProvenanceBadge provenance={provenance} variant="row" />
              }
            >
              Sell Status
            </Header>

            {/* Data-slice markers for mutation-gate test assertions: each
                slice's server count, readable without driving the chart. */}
            <div>
              {donutSlices.map((slice) => (
                <span
                  key={slice.sliceKey}
                  data-slice={slice.sliceKey}
                  data-value={String(slice.value)}
                  style={{ display: "none" }}
                />
              ))}
            </div>

            <PieChart
              variant="donut"
              statusType={loading ? "loading" : "finished"}
              loadingText="Loading…"
              data={pieChartData}
              innerMetricValue={summary ? String(summary.totalVehicles) : undefined}
              innerMetricDescription="total vehicles"
              ariaLabel="Sell-status donut chart"
              hideFilter
              hideLegend
              empty={
                <Box textAlign="center" color="inherit">
                  <b>No data</b>
                </Box>
              }
              noMatch={
                <Box textAlign="center" color="inherit">
                  <b>No matching data</b>
                </Box>
              }
              i18nStrings={{
                filterLabel: "Filter displayed data",
                filterPlaceholder: "Filter data",
                filterSelectedAriaLabel: "selected",
                detailPopoverDismissAriaLabel: "Dismiss",
                legendAriaLabel: "Legend",
                chartAriaRoleDescription: "pie chart",
                segmentAriaRoleDescription: "segment",
              }}
            />
          </SpaceBetween>
        </div>

        {/* Zone 2b: Crossover histogram */}
        <div
          data-testid="crossover-histogram"
          data-total-vehicles={String(rows.length)}
        >
          <SpaceBetween size="s">
            <Header
              variant="h3"
              description={
                /* T1.3: gate on !loading */
                !loading && <ProvenanceBadge provenance={provenance} variant="row" />
              }
            >
              Months Until Crossover
            </Header>
            {/* Bin data markers for mutation-gate test assertions.
                data-bin uses canonical BINS labels ("Insufficient");
                the BarChart shows that bin as NOT_ENOUGH_HISTORY. */}
            <div style={{ display: "none" }}>
              {BINS.map((bin, idx) => (
                <span
                  key={bin.label}
                  data-bin={bin.label}
                  data-count={String(binCounts[idx])}
                />
              ))}
            </div>
            <BarChart
              height={200}
              statusType={loading ? "loading" : "finished"}
              loadingText="Loading…"
              xDomain={histogramXDomain}
              xScaleType="categorical"
              xTitle="Months until crossover"
              yTitle="Vehicle count"
              series={[
                {
                  title: "Vehicles",
                  type: "bar",
                  data: BINS.map((bin, idx) => ({
                    x: HISTOGRAM_VISIBLE_LABELS[bin.label] ?? bin.label,
                    y: binCounts[idx],
                  })),
                },
              ]}
              hideFilter
              ariaLabel="Crossover histogram"
              i18nStrings={chartI18n}
              empty={
                <Box textAlign="center" color="inherit">
                  <b>No data</b>
                </Box>
              }
              noMatch={
                <Box textAlign="center" color="inherit">
                  <b>No matching data</b>
                </Box>
              }
            />
          </SpaceBetween>
        </div>

        {/* Zone 2c: Maintenance trend line */}
        <div
          data-testid="maintenance-trend"
          data-point-count={String(trend.length)}
          data-ref-line={String(thresholdY)}
        >
          <SpaceBetween size="s">
            <Header
              variant="h3"
              description={
                /* T1.3: gate on !loading */
                !loading && <ProvenanceBadge provenance={provenance} variant="row" />
              }
            >
              Fleet Maintenance Trend
            </Header>
            <LineChart
              height={200}
              statusType={loading ? "loading" : "finished"}
              loadingText="Loading…"
              series={trendSeries}
              xScaleType="time"
              xTitle="Month"
              yTitle="Avg maintenance ($/mo)"
              ariaLabel="Fleet maintenance trend line chart"
              hideFilter
              i18nStrings={chartI18n}
              // Pin a readable month-year on each tick. Without this, Cloudscape's
              // time-scale auto-picker labels at most 1 of the 3 ticks on a short
              // series, which captured as a blank x-axis in pass 1.
              // issues/2026-10-09-lifecycle-count-and-labels/.
              xTickFormatter={(d: Date) =>
                d.toLocaleDateString("en-US", { month: "short", year: "2-digit" })
              }
              detailPopoverSeriesContent={({ series, y }) => {
                if (series.title === maintenanceSeriesTitle && trend.length > 0) {
                  const pt = trend.find((p) => Math.abs(p.avgMaintenance - y) < 0.01);
                  if (pt) {
                    return {
                      key: series.title,
                      value: `${fmtMoney(y)}/mo (${pt.vehicleCount} vehicles)`,
                    };
                  }
                }
                return { key: series.title, value: fmtMoney(y) };
              }}
              empty={
                <Box textAlign="center" color="inherit">
                  <b>No trend data</b>
                </Box>
              }
              noMatch={
                <Box textAlign="center" color="inherit">
                  <b>No matching data</b>
                </Box>
              }
            />
          </SpaceBetween>
        </div>
      </ColumnLayout>

      {/* ------------------------------------------------------------------ */}
      {/* Zone 3: Vehicle table                                                 */}
      {/* ------------------------------------------------------------------ */}
      <Container
        header={
          <Header variant="h2" counter={`(${rows.length})`}>
            Vehicles
          </Header>
        }
      >
        <Table<LifecycleRow>
          {...collectionProps}
          loading={loading}
          loadingText="Loading vehicle data…"
          items={tableItems}
          onRowClick={({ detail }) => {
            navigate("/vehicles/management/" + detail.item.vehicleId);
          }}
          empty={
            <Box textAlign="center" padding="l" color="text-body-secondary">
              No vehicle data available
            </Box>
          }
          filter={
            <PropertyFilter
              {...propertyFilterProps}
              i18nStrings={{
                filteringAriaLabel: "Filter vehicles",
                filteringPlaceholder: "Filter vehicles",
                groupValuesText: "Values",
                groupPropertiesText: "Properties",
                operatorsText: "Operators",
                operationAndText: "and",
                operationOrText: "or",
                operatorLessText: "less than",
                operatorLessOrEqualText: "less than or equal",
                operatorGreaterText: "greater than",
                operatorGreaterOrEqualText: "greater than or equal",
                operatorContainsText: "contains",
                operatorDoesNotContainText: "does not contain",
                operatorEqualsText: "equals",
                operatorDoesNotEqualText: "does not equal",
                editTokenHeader: "Edit filter",
                propertyText: "Property",
                operatorText: "Operator",
                valueText: "Value",
                cancelActionText: "Cancel",
                applyActionText: "Apply",
                allPropertiesLabel: "All properties",
                tokenLimitShowMore: "Show more",
                tokenLimitShowFewer: "Show fewer",
                clearFiltersText: "Clear filters",
                removeTokenButtonAriaLabel: (token) =>
                  `Remove token ${token.propertyKey} ${token.operator} ${token.value}`,
                enteredTextLabel: (text) => `Use: "${text}"`,
              }}
            />
          }
          pagination={
            <Pagination
              {...paginationProps}
              ariaLabels={{
                nextPageLabel: "Next page",
                previousPageLabel: "Previous page",
                pageLabel: (n) => `Page ${n}`,
              }}
            />
          }
          columnDefinitions={[
            {
              id: "vehicle",
              header: "Vehicle",
              sortingField: "vehicleId",
              cell: (row) => (
                <span
                  style={{ cursor: "pointer", color: colorTextLinkDefault }}
                  onClick={() => navigate("/vehicles/management/" + row.vehicleId)}
                >
                  {row.vehicleId}
                  {/* T1.2: only show VIN when it differs from vehicleId.
                      The data has identical strings in 4,022 of 4,042 rows;
                      showing both when equal adds visual noise with no information.
                      String equality check (not substring) per spec constraint. */}
                  {row.vehicleId !== row.vin && (
                    <Box variant="small" color="text-body-secondary">
                      {row.vin}
                    </Box>
                  )}
                </span>
              ),
            },
            {
              id: "fleet",
              header: "Fleet",
              cell: (row) => row.fleetId,
            },
            {
              id: "makeModelYear",
              header: "Make / Model / Year",
              cell: (row) => `${row.make} ${row.model} ${row.year}`,
            },
            {
              id: "crossover",
              header: "Crossover",
              cell: (row) => {
                const passed = row.crossoverPassed === true;
                const type = crossoverStatusType(
                  row.monthsUntilCrossover,
                  row.rSquaredMeaningful,
                  passed
                );
                const label = row.rSquaredMeaningful
                  ? passed
                    ? PAST_CROSSOVER
                    : row.crossoverMonth
                      ? `${row.crossoverMonth} (${row.monthsUntilCrossover} mo)`
                      : "None in horizon"
                  : NOT_ENOUGH_HISTORY;
                return (
                  <span
                    data-insufficient={!row.rSquaredMeaningful ? "true" : undefined}
                    data-testid={!row.rSquaredMeaningful ? "insufficient-data-row" : undefined}
                  >
                    <StatusIndicator type={type}>{label}</StatusIndicator>
                  </span>
                );
              },
            },
            {
              id: "rSquared",
              header: "R²",
              cell: (row) =>
                row.rSquaredMeaningful
                  ? row.rSquared.toFixed(2)
                  : (
                    <StatusIndicator type="stopped">{NOT_ENOUGH_HISTORY}</StatusIndicator>
                  ),
            },
            {
              id: "maintenance",
              header: "Maintenance $/mo",
              cell: (row) => fmtMoney(row.currentMonthlyMaintenance),
            },
            {
              id: "depreciation",
              header: "Depreciation $/mo",
              cell: (row) => fmtMoney(row.monthlyDepreciation),
            },
            {
              id: "tireStatus",
              header: "Tire Status",
              cell: (row) => {
                const statusMap: Record<string, "error" | "warning" | "success" | "stopped"> = {
                  needs_replacement: "error",
                  monitor: "warning",
                  healthy: "success",
                  unknown: "stopped",
                };
                const statusType = statusMap[row.tireStatus] ?? "stopped";
                const labelMap: Record<string, string> = {
                  needs_replacement: "Needs replacement",
                  monitor: "Monitor",
                  healthy: "Healthy",
                  unknown: "Unknown",
                };
                return (
                  <StatusIndicator type={statusType}>
                    {labelMap[row.tireStatus] ?? row.tireStatus}
                  </StatusIndicator>
                );
              },
            },
          ]}
          variant="full-page"
          stickyHeader
        />
      </Container>
    </SpaceBetween>
  );
};

// ---------------------------------------------------------------------------
// LifecycleView — makes ONE request, renders fleet block + population block
//
// Spec decision (decisions.md "Task 2.14 started; rulings before build"):
//   "The fleet block stays where it is: the top-level fields of today's response
//    (summary, fleetMonthlyTrend, rows, provenance, computedAt). population is
//    added next to them."
//
//   No scope toggle, no fleet picker lock, no scope query parameter.
//   Every authorized caller gets both blocks.
// ---------------------------------------------------------------------------

export const LifecycleView: React.FC = () => {
  const { selectedFleetId } = useFleetFilter();
  const [data, setData] = useState<LifecycleResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    // Guard: ignore responses that arrive after the fleet filter changed or
    // the component unmounted.  Set to true in the cleanup function; checked
    // before every state update so a late-settling promise cannot clobber the
    // result of a newer request.
    let aborted = false;

    setLoading(true);
    setError(null);

    const base = getApiEndpoint().replace(/\/$/, "");
    const params = new URLSearchParams();
    // ALL_FLEETS_ID → no fleetId param (spec D4 + mutation gate #1)
    if (selectedFleetId && selectedFleetId !== ALL_FLEETS_ID) {
      params.set("fleetId", selectedFleetId);
    }
    const qs = params.toString();
    const url = `${base}/api/v1/fleet-intelligence/lifecycle${qs ? `?${qs}` : ""}`;

    authFetch(url)
      .then((r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.json();
      })
      .then((d: LifecycleResponse) => {
        if (!aborted) setData(d);
      })
      .catch((e: unknown) => {
        if (!aborted) setError(e instanceof Error ? e.message : String(e));
      })
      .finally(() => {
        if (!aborted) setLoading(false);
      });

    return () => {
      aborted = true;
    };
  }, [selectedFleetId]);

  return (
    <SpaceBetween size="l">
      {/* Fleet block — Zones 1-3 */}
      <CmsLifecycleView data={data} loading={loading} error={error} />

      {/* Population block — ADP-wide, from the same response */}
      <AdpLifecycleView
        loading={loading}
        requestFailed={error !== null}
        population={data?.population}
        populationUnavailable={data?.populationUnavailable}
      />
    </SpaceBetween>
  );
};

export default LifecycleView;
