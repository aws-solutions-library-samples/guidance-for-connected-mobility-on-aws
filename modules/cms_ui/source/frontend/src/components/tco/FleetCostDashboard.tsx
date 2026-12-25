// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Fleet Cost Dashboard — reads the Fleet Intelligence /cost, /cpm/outliers, and
// /cost-actions routes (G6-D4, G6-D8). Every panel is fleet-scoped via the
// top-nav fleet filter. No /api/v1/tco/* call remains (G6-D7/D8).

import React, { useMemo } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Box,
  ColumnLayout,
  Container,
  Header,
  Link,
  SpaceBetween,
  StatusIndicator,
  Table,
  Tabs,
} from "@cloudscape-design/components";
import MixedLineBarChart from "@cloudscape-design/components/mixed-line-bar-chart";
import PieChart from "@cloudscape-design/components/pie-chart";
import { getApiEndpoint } from "../../config/api";
import { CpmModelView } from "./CpmModelView";
import { useFleetFilter } from "../fleet-filter/FleetFilter";
import { ALL_FLEETS_ID } from "../fleet-picker/useFleetSelection";
import { NO_DATA_REASON, PanelUnavailable } from "./PanelUnavailable";
import { readCost } from "../fleet-intelligence/overview/fiApiSources";
import { KpiCard, KpiCardBody, PanelBody, ShapeError, usePanel, fmtMoney, fmtMoneyWhole } from "./costPanels";
import EnergyTab from "./EnergyTab";
import { scopeFromFleetFilter } from "../fleet-intelligence/overview/FleetIntelligenceOverview";
import { fmtCpm, NO_COST_DATA } from "../fleet-intelligence/overview/overviewFormat";
import { NOT_CONNECTED_REASON } from "../fleet-intelligence/overview/overviewSources";
import { formatAsOf } from "../fleet-intelligence/overview/tileContract";
import { NO_FLEETS_REASON, useTileSource } from "../fleet-intelligence/overview/useTileSource";
import { CAUSE_LABEL, ACTION_LABEL } from "../fleet-intelligence/action-queue/queueLabels";

const chartI18n = {
  filterLabel: "Filter",
  filterPlaceholder: "Filter data",
  filterSelectedAriaLabel: "selected",
  legendAriaLabel: "Legend",
  chartAriaRoleDescription: "chart",
  xAxisAriaRoleDescription: "x axis",
  yAxisAriaRoleDescription: "y axis",
};

// ─── Money format ────────────────────────────────────────────────────────────
// Re-exported from costPanels so EnergyTab can import without creating an
// import cycle with FleetCostDashboard. Existing callers of FleetCostDashboard
// keep working unchanged.
export { fmtMoney, fmtMoneyWhole } from "./costPanels";

const isNum = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const isNonNeg = (v: unknown): v is number => isNum(v) && v >= 0;

// ─── API response shapes (G6-D4) ─────────────────────────────────────────────

interface FiCostSummary {
  yearMonth: string;
  totalCost: number;
  // null when the scope has no maintenance or no total cost (backend: maint/total or None).
  avgCostPerVehicle: number | null;
  maintenanceRatio: number | null;
  vehicleCount: number;
}

interface FiCostBreakdown {
  yearMonth: string;
  energy: number;
  maintenance: number;
  lease: number;
  insurance: number;
  // G6-D4 / call 16: the builder emits "totalCost" (not "total").
  totalCost: number;
}

interface FiCostTrendPoint {
  yearMonth: string;
  totalCost: number;
}

interface FiCostResponse {
  summary: FiCostSummary | null;
  breakdown: FiCostBreakdown | null;
  trend: FiCostTrendPoint[];
}

interface FiOutlierRow {
  vehicleId: string;
  cpm: number;
  yearMonth: string;
  fleetId: string | null;
  flag: string;
  severity: string;
  ratioCohort: number | null;
  // Per-metric energy cohort ratio. For a `flag === "energy"` row the UI
  // displays this; `ratioCohort` is the total-cost cohort ratio
  // (issues/2026-10-09-fi-cost-screen-defects/).
  ratioCohortEnergy: number | null;
  cohortMedianCpm: number | null;
  totalCost: number | null;
}

interface FiOutliersResponse {
  rows: FiOutlierRow[];
  fleetMeanCpm: number;
}

interface CostActionRow {
  recordId: string;
  vehicleId: string;
  fleetId: string;
  action: string;
  month: string;
  cause: string;
  findingId: string;
  createdAt: string;
  decidedByYou: boolean;
}

// ─── URL helpers ─────────────────────────────────────────────────────────────

function fiUrl(path: string, fleetId?: string): string {
  const base = getApiEndpoint().replace(/\/$/, "");
  const qs = fleetId ? `?fleetId=${encodeURIComponent(fleetId)}` : "";
  return `${base}/api/v1/fleet-intelligence${path}${qs}`;
}

// ─── Parsers (G6-D8: unavailable/null → never $0) ───────────────────────────

function parseFiCost(body: Record<string, unknown>): FiCostResponse | null {
  const raw = body.summary;
  let summary: FiCostSummary | null = null;
  if (raw !== null && raw !== undefined && typeof raw === "object" && !Array.isArray(raw)) {
    const s = raw as Record<string, unknown>;
    if (typeof s.yearMonth === "string" && isNum(s.totalCost) && isNum(s.vehicleCount) && (s.vehicleCount as number) > 0) {
      summary = {
        yearMonth: s.yearMonth,
        totalCost: s.totalCost as number,
        // avgCostPerVehicle / maintenanceRatio are nullable (null when denominator is 0).
        avgCostPerVehicle: isNum(s.avgCostPerVehicle) ? (s.avgCostPerVehicle as number) : null,
        maintenanceRatio: isNum(s.maintenanceRatio) ? (s.maintenanceRatio as number) : null,
        vehicleCount: s.vehicleCount as number,
      };
    }
  }

  const rb = body.breakdown;
  let breakdown: FiCostBreakdown | null = null;
  if (rb !== null && rb !== undefined && typeof rb === "object" && !Array.isArray(rb)) {
    const b = rb as Record<string, unknown>;
    // G6-D4 / call 16: builder emits "totalCost", not "total".
    if (typeof b.yearMonth === "string" && isNum(b.energy) && isNum(b.maintenance) && isNum(b.lease) && isNum(b.insurance) && isNum(b.totalCost) && (b.totalCost as number) > 0) {
      breakdown = {
        yearMonth: b.yearMonth,
        energy: b.energy as number,
        maintenance: b.maintenance as number,
        lease: b.lease as number,
        insurance: b.insurance as number,
        totalCost: b.totalCost as number,
      };
    }
  }

  const rt = body.trend;
  const trend: FiCostTrendPoint[] = [];
  if (Array.isArray(rt)) {
    for (const p of rt as unknown[]) {
      const pt = p as Record<string, unknown> | null;
      if (pt && typeof pt.yearMonth === "string" && isNum(pt.totalCost)) {
        trend.push({ yearMonth: pt.yearMonth, totalCost: pt.totalCost as number });
      }
    }
  }

  if (summary === null && breakdown === null && trend.length === 0) return null;
  return { summary, breakdown, trend };
}

function parseFiOutliers(body: Record<string, unknown>): FiOutliersResponse | null {
  // fleetMeanCpm > 0 is required: a zero mean means no vehicles with miles → route
  // had no data to work from. An empty data array with a positive mean IS "no outliers".
  if (!isNonNeg(body.fleetMeanCpm) || (body.fleetMeanCpm as number) === 0) return null;
  if (!Array.isArray(body.data)) return null;
  const raw = body.data as unknown[];
  if (raw.length === 0) {
    return { rows: [], fleetMeanCpm: body.fleetMeanCpm as number };
  }
  const rows: FiOutlierRow[] = [];
  for (const r of raw) {
    const row = r as Record<string, unknown> | null;
    if (!row || typeof row.group !== "string" || !row.group || !isNonNeg(row.cpm)) {
      // A body with rows that can't be read is a shape error (signal to caller).
      throw new ShapeError();
    }
    rows.push({
      vehicleId: row.group as string,
      cpm: row.cpm as number,
      yearMonth: typeof row.yearMonth === "string" ? row.yearMonth : "",
      fleetId: typeof row.fleetId === "string" ? row.fleetId : null,
      flag: typeof row.flag === "string" ? row.flag : "",
      severity: typeof row.severity === "string" ? row.severity : "",
      ratioCohort: isNum(row.ratioCohort) ? row.ratioCohort as number : null,
      ratioCohortEnergy: isNum(row.ratioCohortEnergy) ? row.ratioCohortEnergy as number : null,
      cohortMedianCpm: isNum(row.cohortMedianCpm) ? row.cohortMedianCpm as number : null,
      totalCost: isNum(row.totalCost) ? row.totalCost as number : null,
    });
  }
  return { rows, fleetMeanCpm: body.fleetMeanCpm as number };
}

interface CostActionsResult {
  data: CostActionRow[];
  truncated: boolean;
}

function parseCostActions(body: Record<string, unknown>): CostActionsResult | null {
  if (!Array.isArray(body.data)) return null;
  const rows: CostActionRow[] = [];
  for (const r of body.data as unknown[]) {
    const row = r as Record<string, unknown> | null;
    if (row && typeof row.recordId === "string" && typeof row.vehicleId === "string") {
      rows.push({
        recordId: row.recordId as string,
        vehicleId: row.vehicleId as string,
        fleetId: typeof row.fleetId === "string" ? row.fleetId : "",
        action: typeof row.action === "string" ? row.action : "",
        month: typeof row.month === "string" ? row.month : "",
        cause: typeof row.cause === "string" ? row.cause : "",
        findingId: typeof row.findingId === "string" ? row.findingId : "",
        createdAt: typeof row.createdAt === "string" ? row.createdAt : "",
        decidedByYou: row.decidedByYou === true,
      });
    }
  }
  // W3/call 12: carry the truncated flag so the UI can show "≥200" (not 200) when the
  // backend applied its 200-item cap.
  return { data: rows, truncated: body.truncated === true };
}

// ─── ID shortening (G6-D8: short IDs with full value in a title) ─────────────
function shortId(id: string, max = 14): string {
  if (id.length <= max) return id;
  return `${id.slice(0, 5)}…${id.slice(-5)}`;
}

// ─── Flag label ───────────────────────────────────────────────────────────────
const FLAG_LABEL: Record<string, string> = {
  total: "Total cost",
  energy: "Energy",
  both: "Total + Energy",
};

/** Pick the cohort ratio for the metric that flagged this row. Energy outliers use
 * the energy-cost cohort ratio, which the ADP view carries alongside the total
 * cohort ratio; `both` prefers the energy ratio when present (an energy flag is
 * strictly narrower than the composite total flag). Falls back to the total
 * cohort ratio if the energy ratio is missing. See issues/
 * 2026-10-09-fi-cost-screen-defects/. */
export function pickCohortRatio(row: FiOutlierRow): number | null {
  if (row.flag === "energy") return row.ratioCohortEnergy;
  if (row.flag === "both") return row.ratioCohortEnergy ?? row.ratioCohort;
  return row.ratioCohort;
}

// ─── Tab selection ────────────────────────────────────────────────────────────

const TAB_IDS = ["cpm", "energy"] as const;
type TabId = (typeof TAB_IDS)[number];
const isTabId = (v: string | null): v is TabId =>
  v !== null && (TAB_IDS as readonly string[]).includes(v);

// ─── FleetCostDashboard component ─────────────────────────────────────────────

const FleetCostDashboard: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const requested = searchParams.get("tab");
  const activeTabId: TabId = isTabId(requested) ? requested : "cpm";

  const selectTab = (id: string) => {
    const next = new URLSearchParams(searchParams);
    if (id === "cpm") next.delete("tab"); else next.set("tab", id);
    setSearchParams(next, { replace: true });
  };

  const { selectedFleetId } = useFleetFilter();
  const fleetId =
    selectedFleetId && selectedFleetId !== ALL_FLEETS_ID ? selectedFleetId : undefined;

  // All FI panels use the same fleet scope (G6-D8: every panel fleet-scoped).
  const costUrl = fiUrl("/cost", fleetId);
  const outliersUrl = fiUrl("/cpm/outliers", fleetId);
  const actionsUrl = fleetId
    ? fiUrl("/cost-actions", fleetId)
    : `${getApiEndpoint().replace(/\/$/, "")}/api/v1/fleet-intelligence/cost-actions`;

  const scope = useMemo(() => scopeFromFleetFilter(selectedFleetId), [selectedFleetId]);
  // No-fleets: skip all direct FI reads (same rule as CpmModelView.unavailableReason).
  const noFleets = scope.kind === "no-fleets";

  const cost = usePanel(noFleets ? "" : costUrl, parseFiCost);
  const outliers = usePanel(noFleets ? "" : outliersUrl, parseFiOutliers);
  const actions = usePanel(noFleets ? "" : actionsUrl, parseCostActions);

  // Headline cost per mile: Fleet Intelligence /cpm (same reader as the overview).
  const fiCost = useTileSource(readCost, scope);
  const cpmCard =
    fiCost.state !== "data"
      ? fiCost
      : fiCost.data.cost_per_mile === null
        ? { state: "unavailable" as const, reason: NO_COST_DATA }
        : {
            state: "data" as const,
            value: fmtCpm(fiCost.data.cost_per_mile),
            support: (
              <>
                <span data-testid="cost-kpi-cpm-period">{fiCost.data.period_label}</span>
                {" · "}
                <span data-testid="cost-kpi-cpm-as-of">{formatAsOf(fiCost.as_of)}</span>
              </>
            ),
          };

  // KPI cards from the /cost summary (G6-D8: label from yearMonth, never "MTD").
  const summaryCard = (
    value: (s: FiCostSummary) => string,
    support: (s: FiCostSummary) => React.ReactNode,
  ): KpiCardBody => {
    if (cost.state === "loading") return { state: "loading" as const };
    if (cost.state === "unavailable") return cost;  // propagate exact reason
    if (cost.data.summary === null) return { state: "unavailable" as const, reason: NO_DATA_REASON };
    return { state: "data" as const, value: value(cost.data.summary), support: support(cost.data.summary) };
  };

  return (
    <Container data-testid="fleet-cost-tabs-container">
      <Tabs
        activeTabId={activeTabId}
        onChange={({ detail }) => selectTab(detail.activeTabId)}
        tabs={[
          {
            label: "Cost per mile",
            id: "cpm",
            content: (
              <SpaceBetween size="l">
                {/* CPM by model (ADP-backed; fleet-scoped) */}
      <div data-testid="cost-panel-cpm-model">
        <CpmModelView
          fleetId={fleetId}
          unavailableReason={scope.kind === "no-fleets" ? NO_FLEETS_REASON : undefined}
        />
      </div>

      {/* KPI row: total cost, cost per mile, per-vehicle avg, maintenance ratio */}
      <div
        style={{ display: "grid", gridTemplateColumns: "repeat(4, minmax(0, 1fr))", gap: "20px" }}
      >
        <KpiCard
          testId="cost-kpi-total-mtd"
          label="Total Fleet Cost"
          body={summaryCard(
            (s) => fmtMoneyWhole(s.totalCost),
            (s) => (
              <Box color="text-body-secondary" fontSize="body-s">
                {/* "vehicles billed" so the figure can't be mistaken for the
                    Lifecycle screen's "lifecycle population" — they count
                    different sets by design.
                    issues/2026-10-09-lifecycle-count-and-labels/. */}
                {s.yearMonth} · {s.vehicleCount} vehicles billed
              </Box>
            ),
          )}
        />
        <KpiCard testId="cost-kpi-cpm" label="Cost per mile" body={cpmCard} />
        <KpiCard
          testId="cost-kpi-per-vehicle"
          label="Avg Cost/Vehicle"
          body={summaryCard(
            (s) => s.avgCostPerVehicle === null ? "Unavailable" : fmtMoneyWhole(s.avgCostPerVehicle),
            (s) => <span>{s.yearMonth}</span>,
          )}
        />
        <KpiCard
          testId="cost-kpi-maintenance"
          label="Maintenance Ratio"
          body={summaryCard(
            // C1: backend returns a fraction (0–1); multiply by 100, round to 1 dp.
            (s) => s.maintenanceRatio === null ? "Unavailable" : `${(s.maintenanceRatio * 100).toFixed(1)}%`,
            (s) => <span>{s.yearMonth}</span>,
          )}
        />
      </div>

      {/* Trend + Breakdown */}
      <ColumnLayout columns={2}>
        <div data-testid="cost-panel-trend" style={{ minWidth: 0, overflow: "hidden" }}>
          <Container
            header={
              <Header variant="h2">
                {cost.state === "data" && cost.data.trend.length > 0
                  ? `Cost Trend (${cost.data.trend.length} months)`
                  : "Cost Trend"}
              </Header>
            }
          >
            <PanelBody
              panel={
                cost.state === "loading"
                  ? { state: "loading" as const }
                  : cost.state === "unavailable"
                    ? cost
                    : cost.data.trend.length === 0
                      ? { state: "unavailable" as const, reason: NO_DATA_REASON }
                      : { state: "data" as const, data: cost.data.trend }
              }
            >
              {(points: FiCostTrendPoint[]) => (
                // Wrapper constrains the chart to the ColumnLayout cell width:
                // without it, MixedLineBarChart sizes to its natural categorical
                // width (one tick per month) and spills past the cell at 1440px,
                // clipping the last bar in a page capture. issues/
                // 2026-10-09-fi-cost-screen-defects/.
                <div style={{ width: "100%", minWidth: 0, overflow: "hidden" }}>
                <MixedLineBarChart
                  height={280}
                  statusType="finished"
                  xDomain={points.map((t) => t.yearMonth)}
                  xScaleType="categorical"
                  xTitle="Month"
                  yTitle="Total Cost ($)"
                  series={[
                    {
                      title: "Monthly Cost",
                      type: "bar",
                      data: points.map((t) => ({ x: t.yearMonth, y: t.totalCost })),
                    },
                  ]}
                  hideFilter
                  ariaLabel="Cost Trend"
                  i18nStrings={chartI18n}
                  detailPopoverSeriesContent={({ series, y }) => ({
                    key: series.title,
                    value: fmtMoney(y),
                  })}
                />
                </div>
              )}
            </PanelBody>
          </Container>
        </div>

        <div data-testid="cost-panel-breakdown" style={{ minWidth: 0, overflow: "hidden" }}>
          <Container
            header={
              <Header variant="h2">
                {cost.state === "data" && cost.data.breakdown !== null
                  ? `Cost Breakdown — ${cost.data.breakdown.yearMonth}`
                  : "Cost Breakdown"}
              </Header>
            }
          >
            <PanelBody
              panel={
                cost.state === "loading"
                  ? { state: "loading" as const }
                  : cost.state === "unavailable"
                    ? cost
                    : cost.data.breakdown === null
                      ? { state: "unavailable" as const, reason: NO_DATA_REASON }
                      : { state: "data" as const, data: cost.data.breakdown }
              }
            >
              {(b: FiCostBreakdown) => {
                const slices = [
                  { title: "Energy", value: b.energy },
                  { title: "Maintenance", value: b.maintenance },
                  { title: "Lease", value: b.lease },
                  { title: "Insurance", value: b.insurance },
                ].filter((s) => s.value > 0);
                return (
                  // Donut labels were truncated to "…" at the medium donut size
                  // in the ColumnLayout cell. Show a visible legend and hide
                  // the in-slice label text (segmentDescription keeps the aria
                  // description for screen readers). issues/
                  // 2026-10-09-fi-cost-screen-defects/.
                  <PieChart
                    variant="donut"
                    size="medium"
                    statusType="finished"
                    hideFilter
                    hideTitles
                    hideDescriptions
                    fitHeight
                    data={slices}
                    innerMetricValue={fmtMoney(b.totalCost)}
                    innerMetricDescription={b.yearMonth}
                    detailPopoverContent={(datum, sum) => [
                      { key: "Amount", value: fmtMoney(datum.value) },
                      {
                        key: "Percentage",
                        value: `${((datum.value / sum) * 100).toFixed(0)}%`,
                      },
                    ]}
                    segmentDescription={(datum, sum) =>
                      `${fmtMoney(datum.value)}, ${((datum.value / sum) * 100).toFixed(0)}%`
                    }
                    ariaLabel="Cost Breakdown"
                    i18nStrings={{
                      ...chartI18n,
                      detailsValue: "Value",
                      detailsPercentage: "Percentage",
                      chartAriaRoleDescription: "pie chart",
                    }}
                  />
                );
              }}
            </PanelBody>
          </Container>
        </div>
      </ColumnLayout>

      {/* Outliers + Agent Activity */}
      <ColumnLayout columns={2}>
        <div data-testid="cost-panel-outliers">
          <Container
            header={
              <Header
                variant="h2"
                counter={
                  outliers.state === "data"
                    ? `(${outliers.data.rows.length})`
                    : undefined
                }
              >
                Cost Outliers
              </Header>
            }
          >
            <PanelBody
              panel={
                outliers.state === "data"
                  ? { state: "data" as const, data: outliers.data.rows }
                  : outliers
              }
            >
              {(rows: FiOutlierRow[]) => (
                <Table
                  wrapLines
                  items={rows}
                  empty={
                    <Box textAlign="center" padding="l" color="text-body-secondary">
                      No cost outliers
                    </Box>
                  }
                  columnDefinitions={[
                    {
                      id: "vehicle",
                      header: "Vehicle",
                      cell: (item: FiOutlierRow) => (
                        <Link href={`/vehicles/management/${encodeURIComponent(item.vehicleId)}`}>
                          <span title={item.vehicleId}>{shortId(item.vehicleId)}</span>
                        </Link>
                      ),
                    },
                    {
                      id: "month",
                      header: "Month",
                      cell: (item: FiOutlierRow) => item.yearMonth,
                    },
                    {
                      id: "cpm",
                      header: "Cost/Mile",
                      cell: (item: FiOutlierRow) => fmtCpm(item.cpm),
                    },
                    {
                      id: "ratio",
                      header: "vs Cohort Median",
                      cell: (item: FiOutlierRow) => {
                        // The ratio for the metric that flagged the row — not a
                        // single total-cost ratio that reads ×0.92 next to an
                        // energy warning (issues/2026-10-09-fi-cost-screen-defects/).
                        const r = pickCohortRatio(item);
                        return r === null ? (
                          "Unavailable"
                        ) : (
                          <StatusIndicator type="warning">
                            {`×${r.toFixed(2)}`}
                          </StatusIndicator>
                        );
                      },
                    },
                    {
                      id: "flag",
                      header: "Category",
                      cell: (item: FiOutlierRow) =>
                        FLAG_LABEL[item.flag] ?? (item.flag || "—"),
                    },
                    {
                      id: "severity",
                      header: "Severity",
                      // Short column + wrapLines on the Table was breaking the
                      // one-word labels mid-word ("Routi/ne"). Pin the column
                      // width and the chip text so neither can wrap.
                      // issues/2026-10-09-fi-cost-screen-defects/.
                      minWidth: 120,
                      cell: (item: FiOutlierRow) =>
                        item.severity ? (
                          <StatusIndicator
                            type={
                              item.severity === "attention"
                                ? "error"
                                : item.severity === "soon"
                                  ? "warning"
                                  : "info"
                            }
                          >
                            <span style={{ whiteSpace: "nowrap" }}>
                              {item.severity.charAt(0).toUpperCase() + item.severity.slice(1)}
                            </span>
                          </StatusIndicator>
                        ) : (
                          "—"
                        ),
                    },
                  ]}
                  variant="embedded"
                />
              )}
            </PanelBody>
          </Container>
        </div>

        <div data-testid="cost-panel-agent-activity">
          <Container
            header={
              <Header
                variant="h2"
                actions={
                  <Link href="/fleet-costs/actions">View cost recommendations</Link>
                }
              >
                Agent Activity
              </Header>
            }
          >
            <PanelUnavailable reason={NOT_CONNECTED_REASON} />
          </Container>
        </div>
      </ColumnLayout>

      {/* Recorded cost actions (G6-D8) */}
      <div data-testid="cost-panel-actions">
        <Container
          header={
            <Header
              variant="h2"
              counter={
                actions.state === "data"
                  ? actions.data.truncated
                    ? `(≥${actions.data.data.length})`
                    : `(${actions.data.data.length})`
                  : undefined
              }
            >
              Recorded Cost Actions
            </Header>
          }
        >
          <PanelBody panel={actions}>
            {(result: CostActionsResult) =>
              result.data.length === 0 ? (
                <Box
                  textAlign="center"
                  padding="l"
                  color="text-body-secondary"
                >
                  No cost actions recorded yet.
                </Box>
              ) : (
                <Table
                  wrapLines
                  items={result.data}
                  columnDefinitions={[
                    {
                      id: "vehicle",
                      header: "Vehicle",
                      cell: (item: CostActionRow) => (
                        <span title={item.vehicleId}>{shortId(item.vehicleId)}</span>
                      ),
                    },
                    {
                      id: "month",
                      header: "Month",
                      cell: (item: CostActionRow) => item.month,
                    },
                    {
                      id: "action",
                      header: "Action",
                      cell: (item: CostActionRow) =>
                        ACTION_LABEL[item.action] ?? item.action,
                    },
                    {
                      id: "cause",
                      header: "Cause",
                      cell: (item: CostActionRow) =>
                        CAUSE_LABEL[item.cause] ?? item.cause,
                    },
                    {
                      id: "by",
                      header: "Decided by",
                      cell: (item: CostActionRow) =>
                        item.decidedByYou ? (
                          <StatusIndicator type="success">You</StatusIndicator>
                        ) : (
                          "Another operator"
                        ),
                    },
                    {
                      id: "at",
                      header: "Recorded",
                      cell: (item: CostActionRow) => {
                        const d = new Date(item.createdAt);
                        return isNaN(d.getTime())
                          ? item.createdAt
                          : d.toLocaleDateString("en-US", {
                              year: "numeric",
                              month: "short",
                              day: "numeric",
                            });
                      },
                    },
                  ]}
                  variant="embedded"
                />
              )
            }
          </PanelBody>
        </Container>
      </div>

      {/* Fleet comparison: placeholder */}
      <div data-testid="cost-panel-fleet-comparison">
        <Container header={<Header variant="h2">Fleet Comparison</Header>}>
          <PanelUnavailable reason={NOT_CONNECTED_REASON} />
        </Container>
      </div>
            </SpaceBetween>
          ),
        },
        {
          label: "Energy",
          id: "energy",
          content: <EnergyTab fleetId={fleetId} noFleets={noFleets} />,
        },
      ]}
    />
  </Container>
  );
};

export default FleetCostDashboard;
