// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * AdpLifecycleView — the "All Meridian vehicles (ADP)" section of the lifecycle screen.
 *
 * Spec: .kiro/specs/2026-09-30-cms-adp-convergence-stage1 § D10, decisions.md "2.14 response contract"
 *       and "2.14 contract amendment" (reason field, per-state messages).
 *
 * This component is PROPS-BASED. It does not make its own request. It receives
 * state from the parent `LifecycleView` which fetches the unified lifecycle response.
 *
 * Population section states (one of):
 *   - loading:              show a loading indicator (not "Unavailable")
 *   - requestFailed:        Unavailable — "Couldn't load the population summary."
 *   - population undefined: Unavailable — "The server doesn't return the population summary yet."
 *                           (older Lambda that predates this field)
 *   - not_computed:         Unavailable — "The population summary hasn't been computed yet."
 *   - stale:                Unavailable — "The population summary is out of date. Last computed <t>."
 *   - read_failed:          Unavailable — "Couldn't read the population summary."
 *   - unexpected shape:     Unavailable — "The population summary came back in an unexpected format."
 *                           (also covers unknown reason and missing numeric totalVehicles)
 *   - totalVehicles 0:      Unavailable — "The population summary has no vehicles."
 *   - normal:               summary counts, trend chart, cohorts table
 *
 * Layout (normal state):
 *   - Section heading "All Meridian vehicles (ADP)" (ADP_SCOPE_HEADING)
 *   - Note: not filtered by fleet
 *   - "As of <computedAt>" (population's own timestamp)
 *   - Bucket counts (totalVehicles, sellRecommended, sellSoon, healthy, insufficient, avgMonths)
 *   - Monthly maintenance trend chart
 *   - Cohorts table (model × model year)
 *   - NO top-crossovers table, NO drill-down, NO scope query param
 *
 * Text constants:
 *   `ADP_SCOPE_HEADING` must equal "All Meridian vehicles (ADP)".
 */

import React from "react";
import {
  Box,
  Container,
  Header,
  KeyValuePairs,
  SpaceBetween,
  StatusIndicator,
  Table,
} from "@cloudscape-design/components";
import LineChart from "@cloudscape-design/components/line-chart";
import { ProvenanceBadge } from "../provenance";
import type { ProvenanceValue } from "../provenance";

// ---------------------------------------------------------------------------
// Types — population block from the unified lifecycle response contract
// ---------------------------------------------------------------------------

export interface PopulationSummary {
  totalVehicles: number;
  sellRecommendedCount: number;
  sellSoonCount: number;
  healthyCount: number;
  insufficientDataCount: number;
  avgMonthsToCrossover: number | null;
}

export interface AdpTrendPoint {
  yearMonth: string;
  avgMaintenance: number;
  vehicleCount: number;
}

export interface AdpCohortRow {
  model: string;
  modelYear: number | null;
  vehicles: number;
  sellRecommendedCount: number;
  sellSoonCount: number;
  healthyCount: number;
  insufficientDataCount: number;
  avgMonthlyMaintenance: number;
  avgCostPerMile: number | null;
}

/**
 * The `population` block inside the unified lifecycle response.
 *
 * `topCrossovers`, `evidence`, and `scope` are NOT carried (spec decision 3,
 * "Task 2.14 started; rulings before build").
 */
export interface PopulationBlock {
  computedAt: string;
  windowMonths: number;
  horizonMonths: number;
  assumptions: { purchasePriceUsd: number; straightLineLifeMonths: number };
  summary: PopulationSummary;
  monthlyTrend: AdpTrendPoint[];
  cohorts: AdpCohortRow[];
  provenance: ProvenanceValue;
}

/**
 * Present in the response when population is null (index.py `_load_population`).
 * reason: "not_computed"     no population summary exists yet.
 * reason: "stale"            the latest one is more than 26 hours old; lastComputedAt is its time.
 * reason: "read_failed"      the server could not read it (for example, access denied).
 * reason: "unexpected_shape" it exists but could not be used (bad time, field or type).
 */
export interface PopulationUnavailable {
  reason: "not_computed" | "stale" | "read_failed" | "unexpected_shape";
  lastComputedAt: string | null;
}

// ---------------------------------------------------------------------------
// Formatting helpers (exported for tests)
// ---------------------------------------------------------------------------

const fmtMoney = (n: number) =>
  `$${n.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: 0 })}`;

const fmtInt = (n: number) => n.toLocaleString("en-US");

/** ISO timestamp → "YYYY-MM-DD HH:MM UTC"; an unparseable value is shown as-is. */
export const fmtComputedAt = (iso: string): string => {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return `${d.toISOString().slice(0, 16).replace("T", " ")} UTC`;
};

/** The assumption sentence, built from what the server says it used. */
export const assumptionText = (a: PopulationBlock["assumptions"]): string => {
  const monthly = a.straightLineLifeMonths > 0 ? a.purchasePriceUsd / a.straightLineLifeMonths : 0;
  return (
    `Crossover assumes a ${fmtMoney(a.purchasePriceUsd)} purchase price, ` +
    `depreciated straight-line over ${a.straightLineLifeMonths} months ` +
    `(${fmtMoney(monthly)}/mo). ADP has no vehicle price.`
  );
};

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

/** Section heading — must equal "All Meridian vehicles (ADP)" (spec requirement). */
export const ADP_SCOPE_HEADING = "All Meridian vehicles (ADP)";

/** Sub-heading confirming this view is not filtered by fleet. */
export const ADP_NOT_FLEET_FILTERED_NOTE =
  "Covers every Meridian vehicle in ADP. Not filtered by fleet.";

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

interface AdpLifecycleViewProps {
  /** True while the parent lifecycle request is in flight. */
  loading: boolean;
  /** True when the lifecycle request completed with a non-OK status or threw. */
  requestFailed: boolean;
  /**
   * The `population` field from the unified lifecycle response.
   *   undefined — response not yet received, or received but the key is absent
   *               (an older Lambda that predates this field)
   *   null      — server explicitly set population to null; check populationUnavailable
   *   PopulationBlock — normal case
   */
  population: PopulationBlock | null | undefined;
  /** Present in the response when population is null. */
  populationUnavailable?: PopulationUnavailable;
}

export const AdpLifecycleView: React.FC<AdpLifecycleViewProps> = ({
  loading,
  requestFailed,
  population,
  populationUnavailable,
}) => {
  // -------------------------------------------------------------------------
  // Loading state — show a loading indicator, NOT "Unavailable"
  // -------------------------------------------------------------------------
  if (loading) {
    return (
      <Container header={<Header variant="h2">{ADP_SCOPE_HEADING}</Header>}>
        <div data-testid="adp-population-loading">
          <StatusIndicator type="loading">Loading population summary…</StatusIndicator>
        </div>
      </Container>
    );
  }

  // -------------------------------------------------------------------------
  // Request failed — HTTP error or network failure
  // -------------------------------------------------------------------------
  if (requestFailed) {
    return (
      <Container header={<Header variant="h2">{ADP_SCOPE_HEADING}</Header>}>
        <div data-testid="adp-population-unavailable">
          <SpaceBetween size="xs">
            <StatusIndicator type="pending">Unavailable</StatusIndicator>
            <Box
              variant="small"
              color="text-body-secondary"
              data-testid="adp-population-reason"
            >
              {"Couldn't load the population summary."}
            </Box>
          </SpaceBetween>
        </div>
      </Container>
    );
  }

  // -------------------------------------------------------------------------
  // Determine unavailable message (null or undefined population, or bad shape)
  // -------------------------------------------------------------------------
  let unavailableMessage: string | null = null;

  if (population === undefined) {
    // 200 with no population key — older Lambda that predates this field
    unavailableMessage = "The server doesn't return the population summary yet.";
  } else if (population === null) {
    const reason = populationUnavailable?.reason;
    const lastAt = populationUnavailable?.lastComputedAt;
    if (reason === "not_computed") {
      unavailableMessage = "The population summary hasn't been computed yet.";
    } else if (reason === "stale") {
      unavailableMessage = lastAt
        ? `The population summary is out of date. Last computed ${fmtComputedAt(lastAt)}.`
        : "The population summary is out of date.";
    } else if (reason === "read_failed") {
      unavailableMessage = "Couldn't read the population summary.";
    } else {
      // unexpected_shape, unknown reason, or populationUnavailable absent
      unavailableMessage = "The population summary came back in an unexpected format.";
    }
  } else {
    // population is a PopulationBlock — validate shape
    const totalVehicles = population.summary?.totalVehicles;
    if (typeof totalVehicles !== "number") {
      unavailableMessage = "The population summary came back in an unexpected format.";
    } else if (totalVehicles === 0) {
      unavailableMessage = "The population summary has no vehicles.";
    }
  }

  if (unavailableMessage !== null) {
    return (
      <Container header={<Header variant="h2">{ADP_SCOPE_HEADING}</Header>}>
        <div data-testid="adp-population-unavailable">
          <SpaceBetween size="xs">
            <StatusIndicator type="pending">Unavailable</StatusIndicator>
            <Box
              variant="small"
              color="text-body-secondary"
              data-testid="adp-population-reason"
            >
              {unavailableMessage}
            </Box>
          </SpaceBetween>
        </div>
      </Container>
    );
  }

  // -------------------------------------------------------------------------
  // Normal render — population is a valid PopulationBlock with totalVehicles > 0
  // -------------------------------------------------------------------------
  // Use a typed alias so all subsequent property accesses are safe.
  const pop = population as PopulationBlock;
  const { summary, assumptions, monthlyTrend, cohorts } = pop;
  const assumption = assumptionText(assumptions);
  const asOf = `As of ${fmtComputedAt(pop.computedAt)}`;

  const depreciation =
    assumptions.straightLineLifeMonths > 0
      ? assumptions.purchasePriceUsd / assumptions.straightLineLifeMonths
      : 0;

  const trendSeries =
    monthlyTrend.length > 0
      ? [
          {
            title: "Avg maintenance ($/mo)",
            type: "line" as const,
            data: monthlyTrend.map((pt) => ({
              x: new Date(pt.yearMonth + "-01"),
              y: pt.avgMaintenance,
            })),
          },
          ...(depreciation > 0
            ? [
                {
                  title: `Assumed monthly depreciation (${fmtMoney(depreciation)}/mo)`,
                  type: "threshold" as const,
                  y: depreciation,
                },
              ]
            : []),
        ]
      : [];

  const thresholdSeries = trendSeries.find((s) => s.type === "threshold") as
    | { y: number }
    | undefined;
  const thresholdY = thresholdSeries?.y ?? 0;

  return (
    <SpaceBetween size="l">
      {/* Summary: as-of, not-fleet-filtered note, assumption, bucket counts */}
      <Container
        header={
          <Header
            variant="h2"
            description={
              <>
                <span data-testid="adp-not-fleet-filtered">{ADP_NOT_FLEET_FILTERED_NOTE}</span>
                {" · "}
                <span data-testid="adp-as-of">{asOf}</span>{" "}
                <ProvenanceBadge provenance={pop.provenance} variant="panel" />
                <br />
                <span data-testid="adp-assumption-summary">{assumption}</span>
              </>
            }
          >
            {ADP_SCOPE_HEADING}
          </Header>
        }
      >
        <div data-testid="adp-kpi-cards">
          <KeyValuePairs
            columns={3}
            items={[
              {
                label: "Vehicles",
                value: <span data-testid="adp-kpi-total">{fmtInt(summary.totalVehicles)}</span>,
              },
              {
                label: "Sell recommended (≤ 6 mo)",
                value: (
                  <span data-testid="adp-kpi-sell-recommended">
                    {fmtInt(summary.sellRecommendedCount)}
                  </span>
                ),
              },
              {
                label: "Sell soon (7–12 mo)",
                value: (
                  <span data-testid="adp-kpi-sell-soon">{fmtInt(summary.sellSoonCount)}</span>
                ),
              },
              {
                label: "Good standing",
                value: (
                  <span data-testid="adp-kpi-healthy">{fmtInt(summary.healthyCount)}</span>
                ),
              },
              {
                label: "Not enough history",
                value: (
                  <span data-testid="adp-kpi-insufficient">
                    {fmtInt(summary.insufficientDataCount)}
                  </span>
                ),
              },
              {
                label: "Avg months to crossover",
                value: (
                  <span data-testid="adp-kpi-avg-months">
                    {summary.avgMonthsToCrossover === null
                      ? "—"
                      : summary.avgMonthsToCrossover.toFixed(1)}
                  </span>
                ),
              },
            ]}
          />
        </div>
      </Container>

      {/* Monthly maintenance trend */}
      <Container
        header={
          <Header
            variant="h3"
            description={`Average monthly maintenance across vehicles with service that month, trailing ${pop.windowMonths} months`}
          >
            Maintenance trend
          </Header>
        }
      >
        <div
          data-testid="adp-trend"
          data-point-count={String(monthlyTrend.length)}
          data-threshold={String(thresholdY)}
        >
          <LineChart
            height={200}
            statusType="finished"
            series={trendSeries}
            xScaleType="time"
            xTitle="Month"
            yTitle="Avg maintenance ($/mo)"
            ariaLabel="All ADP vehicles maintenance trend line chart"
            hideFilter
            i18nStrings={chartI18n}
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
        </div>
      </Container>

      {/* Cohorts: model × model year */}
      <Table<AdpCohortRow>
        data-testid="adp-cohort-table"
        header={
          <Header variant="h3" counter={`(${cohorts.length})`}>
            Cohorts by model and model year
          </Header>
        }
        items={cohorts}
        trackBy={(c) => `${c.model}|${c.modelYear ?? ""}`}
        empty={
          <Box textAlign="center" padding="l" color="text-body-secondary">
            No cohorts
          </Box>
        }
        columnDefinitions={[
          { id: "model", header: "Model", cell: (c) => c.model },
          { id: "modelYear", header: "Model year", cell: (c) => (c.modelYear ?? "—") },
          { id: "vehicles", header: "Vehicles", cell: (c) => fmtInt(c.vehicles) },
          { id: "sr", header: "Sell recommended", cell: (c) => fmtInt(c.sellRecommendedCount) },
          { id: "ss", header: "Sell soon", cell: (c) => fmtInt(c.sellSoonCount) },
          { id: "healthy", header: "Good standing", cell: (c) => fmtInt(c.healthyCount) },
          {
            id: "insufficient",
            header: "Not enough history",
            cell: (c) => fmtInt(c.insufficientDataCount),
          },
          {
            id: "maint",
            header: "Avg maintenance $/mo",
            cell: (c) => fmtMoney(c.avgMonthlyMaintenance),
          },
          {
            id: "cpm",
            header: "Avg cost per mile",
            cell: (c) => (c.avgCostPerMile === null ? "—" : `$${c.avgCostPerMile.toFixed(3)}`),
          },
        ]}
      />
    </SpaceBetween>
  );
};

export default AdpLifecycleView;
