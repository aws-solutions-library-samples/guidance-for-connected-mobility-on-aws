// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Four headline KPIs with charts across the top of the Fleet Intelligence
// overview (user, 2026-10-01): cost per mile, utilization, recall completion
// and warranty recovered. Each card reads the SAME tile state as the tile
// below it, so the numbers always match the tile and share its "as of" time.
// A card without its trend series still shows its number, and says so in
// place of the chart.

import React from "react";
import { Box, Container, SpaceBetween, StatusIndicator } from "@cloudscape-design/components";
import BarChart from "@cloudscape-design/components/bar-chart";
import LineChart from "@cloudscape-design/components/line-chart";
import PieChart from "@cloudscape-design/components/pie-chart";
import {
  colorChartsStatusCritical,
  colorChartsStatusMedium,
  colorChartsStatusPositive,
} from "@cloudscape-design/design-tokens";
import { formatAsOf, type TileState } from "./tileContract";
import type { CostData, FleetUtilizationData, RecallData, UtilizationData, WarrantyData } from "./overviewTypes";
import { isByFleet } from "./overviewTypes";
import { FieldUnavailable, Support } from "./OverviewTile";
import { BASELINE_UNAVAILABLE, costDelta, fmtCount, fmtCpm, fmtUsd, NO_COST_DATA, targetText } from "./overviewFormat";

const CHART_HEIGHT = 90;
const NO_TREND = "No trend from this source";

const chartI18n = {
  filterLabel: "Filter",
  filterPlaceholder: "Filter data",
  filterSelectedAriaLabel: "selected",
  legendAriaLabel: "Legend",
  chartAriaRoleDescription: "chart",
  xAxisAriaRoleDescription: "x axis",
  yAxisAriaRoleDescription: "y axis",
};

const YMD = /^\d{4}-\d{2}-\d{2}$/;
/** "2026-09-28" as a local date (Date.parse would read it as UTC midnight). */
const localDate = (ymd: string) => {
  const [y, m, d] = ymd.split("-").map(Number);
  return new Date(y, m - 1, d);
};
const shortDate = (d: Date) => d.toLocaleDateString("en-US", { month: "short", day: "numeric" });
const weekday = (ymd: string) => localDate(ymd).toLocaleDateString("en-US", { weekday: "short" });
const usdK = (n: number) => (n >= 1000 ? `$${Math.round(n / 1000)}K` : fmtUsd(n));

function KpiCard<T>({
  kpiId,
  label,
  state,
  now,
  children,
}: {
  kpiId: string;
  label: string;
  state: TileState<T>;
  now?: Date;
  children: (data: T) => { value: React.ReactNode; support: React.ReactNode; chart: React.ReactNode; period?: string };
}) {
  const body = state.state === "data" ? children(state.data) : null;
  return (
    <div data-testid={`fi-kpi-${kpiId}`} data-tile-state={state.state} style={{ height: "100%" }}>
      <Container fitHeight>
        <SpaceBetween size="xxs">
          <span
            data-kpi-label={label}
            style={{ fontSize: "12px", fontWeight: 700, textTransform: "uppercase", color: "#656871", letterSpacing: "0.5px" }}
          >
            {label}
          </span>
          {state.state === "loading" && <StatusIndicator type="loading">Loading</StatusIndicator>}
          {state.state === "unavailable" && (
            <>
              <StatusIndicator type="stopped">Unavailable</StatusIndicator>
              <Support>{state.reason}</Support>
            </>
          )}
          {body && state.state === "data" && (
            <>
              <div
                data-testid={`fi-kpi-${kpiId}-value`}
                style={{ fontSize: "32px", fontWeight: 700, display: "block", lineHeight: 1.2 }}
              >
                {body.value}
              </div>
              {body.period ? (
                <span data-testid={`fi-kpi-${kpiId}-period`}>
                  <Support>{body.period}</Support>
                </span>
              ) : null}
              {body.support}
              <div data-testid={`fi-kpi-${kpiId}-chart`}>{body.chart}</div>
              <Box color="text-body-secondary" fontSize="body-s">
                <span data-testid={`fi-kpi-${kpiId}-as-of`}>{formatAsOf(state.as_of, now)}</span>
              </Box>
            </>
          )}
        </SpaceBetween>
      </Container>
    </div>
  );
}

const CostChart: React.FC<{ data: CostData }> = ({ data }) => {
  // Points with a malformed date or value are dropped rather than drawn as "Invalid Date".
  const weeks = (Array.isArray(data.weekly_cost_per_mile) ? data.weekly_cost_per_mile : []).filter(
    (w) => YMD.test(w?.week_start) && Number.isFinite(w?.cost_per_mile),
  );
  if (weeks.length === 0) return <Support>{NO_TREND}</Support>;
  const baseline = data.baseline_cost_per_mile;
  const hasBaseline = baseline !== null && baseline > 0;
  // The baseline only widens the axis when there is one; a 0 would pin the floor at $0.
  const values = [...weeks.map((w) => w.cost_per_mile), ...(hasBaseline ? [baseline] : [])];
  const lo = Math.min(...values);
  const hi = Math.max(...values);
  const pad = Math.max((hi - lo) * 0.15, 0.002);
  return (
    <LineChart
      height={CHART_HEIGHT}
      hideFilter
      hideLegend
      statusType="finished"
      xScaleType="time"
      xTickFormatter={(d) => shortDate(d as Date)}
      yTickFormatter={(v) => `$${v.toFixed(2)}`}
      yDomain={[Math.max(0, lo - pad), hi + pad]}
      series={[
        {
          title: "Cost per mile",
          type: "line",
          data: weeks.map((w) => ({ x: localDate(w.week_start), y: w.cost_per_mile })),
          valueFormatter: (v) => `$${v.toFixed(3)}`,
        },
        ...(hasBaseline
          ? [{ title: data.baseline_label, type: "threshold" as const, y: baseline, valueFormatter: (v: number) => `$${v.toFixed(3)}` }]
          : []),
      ]}
      ariaLabel={`Weekly cost per mile, last ${weeks.length} weeks`}
      i18nStrings={chartI18n}
    />
  );
};

const UtilizationChart: React.FC<{ data: FleetUtilizationData }> = ({ data }) => {
  // Weekday labels are only unique for 7 days, so the chart shows the last 7.
  const days = (Array.isArray(data.daily_utilization_pct) ? data.daily_utilization_pct : [])
    .filter((d) => YMD.test(d?.date) && Number.isFinite(d?.utilization_pct))
    .slice(-7);
  if (days.length === 0) return <Support>{NO_TREND}</Support>;
  return (
    <BarChart
      height={CHART_HEIGHT}
      hideFilter
      hideLegend
      statusType="finished"
      xScaleType="categorical"
      yDomain={[0, 100]}
      yTickFormatter={(v) => `${v}%`}
      series={[
        {
          title: "Utilization",
          type: "bar",
          data: days.map((d) => ({ x: weekday(d.date), y: d.utilization_pct })),
          valueFormatter: (v) => `${v}%`,
        },
        // W-c2-3: omit Target threshold for trips-basis fleets — no rental target applies.
        ...(data.basis !== "trips"
          ? [{ title: "Target", type: "threshold" as const, y: data.target_pct, valueFormatter: (v: number) => `${v}%` }]
          : []),
      ]}
      ariaLabel={`Daily utilization, last ${days.length} days`}
      i18nStrings={chartI18n}
    />
  );
};

const RecallChart: React.FC<{ data: RecallData }> = ({ data }) => {
  if (typeof data.remedied_vehicles !== "number") return <Support>{NO_TREND}</Support>;
  // Telemetry-confirmed and VIN-only vehicles stay separate slices: never one combined number.
  // Fixed status colours, so the compact key below can name each slice without Cloudscape's
  // full-height legend (which made every card in the band taller).
  const slices = [
    { title: "Remedied", key: "Remedied", value: data.remedied_vehicles, color: colorChartsStatusPositive },
    { title: "Open, confirmed", key: "Confirmed", value: data.confirmed, color: colorChartsStatusCritical },
    { title: "Open, population (VIN only)", key: "VIN only", value: data.population, color: colorChartsStatusMedium },
  ];
  return (
    <div style={{ display: "flex", alignItems: "center", gap: "12px" }}>
      {/* The chart fills its parent's width, so the parent gets a fixed width or the key is pushed out. */}
      <div style={{ flex: "0 0 128px", width: 128 }}>
        <PieChart
          size="small"
          variant="donut"
          hideFilter
          hideTitles
          hideDescriptions
          hideLegend
          statusType="finished"
          innerMetricValue={`${data.completion_pct}%`}
          data={slices.map(({ title, value, color }) => ({ title, value, color }))}
          ariaLabel="Recall vehicles: remedied, open confirmed by telemetry, open matched by VIN only"
          i18nStrings={{ ...chartI18n, detailsValue: "Vehicles", detailsPercentage: "Share" }}
        />
      </div>
      <ul data-testid="fi-kpi-recalls-key" style={{ listStyle: "none", margin: 0, padding: 0, flex: "1 1 auto", minWidth: 0 }}>
        {slices.map((s) => (
          <li key={s.key} style={{ display: "flex", alignItems: "center", gap: "6px", fontSize: "12px", lineHeight: "20px" }}>
            <span aria-hidden style={{ width: 10, height: 10, borderRadius: 2, background: s.color, display: "inline-block" }} />
            {s.key}
          </li>
        ))}
      </ul>
    </div>
  );
};

const WarrantyChart: React.FC<{ data: WarrantyData }> = ({ data }) => {
  const months = data.recovered_by_month;
  if (!Array.isArray(months)) return <Support>{NO_TREND}</Support>;
  if (months.length === 0) return <Support>No completed months yet this year</Support>;
  return (
    <BarChart
      height={CHART_HEIGHT}
      hideFilter
      hideLegend
      statusType="finished"
      xScaleType="categorical"
      yTickFormatter={(v) => usdK(v)}
      series={[{ title: "Recovered", type: "bar", data: months.map((m) => ({ x: m.month, y: m.usd })), valueFormatter: (v) => fmtUsd(v) }]}
      ariaLabel={`Warranty dollars recovered per month, ${months.length} months`}
      i18nStrings={chartI18n}
    />
  );
};

export const OverviewKpiBand: React.FC<{
  cost: TileState<CostData>;
  utilization: TileState<UtilizationData>;
  recalls: TileState<RecallData>;
  warranty: TileState<WarrantyData>;
  now?: Date;
}> = ({ cost, utilization, recalls, warranty, now }) => (
  <div
    data-testid="fi-kpi-band"
    style={{ display: "grid", gridTemplateColumns: "repeat(4, minmax(0, 1fr))", gap: "20px" }}
  >
    <KpiCard kpiId="cost" label="Cost per mile" state={cost} now={now}>
      {(d) => {
        const delta = costDelta(d);
        return {
          value: d.cost_per_mile === null ? "—" : fmtCpm(d.cost_per_mile),
          period: d.period_label,
          support:
            d.cost_per_mile === null ? (
              <Support>{NO_COST_DATA}</Support>
            ) : d.baseline_cost_per_mile === null ? (
              <FieldUnavailable text={BASELINE_UNAVAILABLE} />
            ) : delta ? (
              <StatusIndicator type={delta.above ? "warning" : "success"}>{delta.text}</StatusIndicator>
            ) : (
              <Support>No baseline yet</Support>
            ),
          chart: <CostChart data={d} />,
        };
      }}
    </KpiCard>
    <KpiCard kpiId="utilization" label={
        utilization.state === "data" && (
          (!isByFleet(utilization.data) && utilization.data.basis === "trips") ||
          (isByFleet(utilization.data) &&
            utilization.data.by_fleet.length > 0 &&
            // S-c3-3(b): label "Trip utilization (duty hours)" when every data entry is trips.
            utilization.data.by_fleet.every((e) => e.state === "data" && e.data.basis === "trips"))
        )
          ? "Trip utilization (duty hours)"
          : "Fleet utilization"
      } state={utilization} now={now}>
      {(d) =>
        isByFleet(d)
          ? {
              // Two or more fleets on "All my fleets": one named line each, no combined figure.
              // W-c2-3: trips lines use a neutral indicator with "(trips)" label;
              // on-rent lines keep success/warning against the target (G9-D8).
              // S-c3-3(a): "info" (neutral choice) instead of "pending" (clock icon implies waiting).
              value: (
                <ul style={{ listStyle: "none", margin: 0, padding: 0, fontSize: "14px", fontWeight: 400, lineHeight: "22px" }}>
                  {d.by_fleet.map((e) => (
                    <li key={e.fleet_id} data-testid={`fi-kpi-utilization-fleet-${e.fleet_id}`}>
                      {e.state === "data" ? (
                        e.data.basis === "trips" ? (
                          <StatusIndicator type="info">
                            {`${e.fleet_name} (trips): `}<b>{`${e.data.utilization_pct}%`}</b>
                          </StatusIndicator>
                        ) : (
                          <StatusIndicator type={e.data.utilization_pct >= d.target_pct ? "success" : "warning"}>
                            {`${e.fleet_name}: `}<b>{`${e.data.utilization_pct}%`}</b>
                          </StatusIndicator>
                        )
                      ) : (
                        <StatusIndicator type="stopped">{`${e.fleet_name}: Unavailable`}</StatusIndicator>
                      )}
                    </li>
                  ))}
                </ul>
              ),
              // Show Target only when at least one on-rent entry exists (W-c2-3).
              support: d.by_fleet.some((e) => e.state === "data" && e.data.basis !== "trips")
                ? <Support>{targetText(d.target_pct)}</Support>
                : null,
              chart: null,
            }
          : {
              value: `${d.utilization_pct}%`,
              // S-c3-3(c): trips basis — keep the "Fleet: <name>" line (G9-D5 doc § 10),
              // drop only the target indicator (no depot target per G9-D8).
              support: d.basis === "trips" ? (
                d.fleet_name ? (
                  <span data-testid="fi-kpi-utilization-fleet">
                    <Support>{`Fleet: ${d.fleet_name}`}</Support>
                  </span>
                ) : null
              ) : (
                <>
                  {d.fleet_name ? (
                    <span data-testid="fi-kpi-utilization-fleet">
                      <Support>{`Fleet: ${d.fleet_name}`}</Support>
                    </span>
                  ) : null}
                  <StatusIndicator type={d.utilization_pct >= d.target_pct ? "success" : "warning"}>{targetText(d.target_pct)}</StatusIndicator>
                </>
              ),
              chart: <UtilizationChart data={d} />,
            }
      }
    </KpiCard>
    <KpiCard kpiId="recalls" label="Recall completion" state={recalls} now={now}>
      {(d) => ({
        value: `${d.completion_pct}%`,
        support: <Support>{`Open: ${fmtCount(d.confirmed)} confirmed · ${fmtCount(d.population)} population`}</Support>,
        chart: <RecallChart data={d} />,
      })}
    </KpiCard>
    <KpiCard kpiId="warranty" label="Warranty recovered YTD" state={warranty} now={now}>
      {(d) => ({
        value: fmtUsd(d.recovered_ytd_usd),
        support: <Support>{`Recoverable now: ${d.recoverable_usd === null ? "Unavailable" : fmtUsd(d.recoverable_usd)}`}</Support>,
        chart: <WarrantyChart data={d} />,
      })}
    </KpiCard>
  </div>
);
