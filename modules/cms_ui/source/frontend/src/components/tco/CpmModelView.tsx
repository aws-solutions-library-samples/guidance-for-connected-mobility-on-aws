// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * CpmModelView — CPM (cost-per-mile) breakdown grouped by vehicle model.
 *
 * Reads `GET /api/v1/fleet-intelligence/cpm?groupBy=model`, served by the
 * `services/fleet_intelligence/` handler (spec § D2). It was "CPM by OEM"
 * (groupBy=oem), which showed one bar: every managed car is a Meridian, and the
 * portal identifies cars by model (issues/2026-10-28-cpm-by-oem-shows-one-bar/).
 *
 * Bars and table rows are sorted by cost per mile, highest first. "vs. Fleet Avg"
 * compares each model with the fleet's cost per mile (all cost / all miles), not
 * with the plain mean of the model figures, which a one-car model would skew.
 *
 * Design constraints:
 *   - Every figure carries a <ProvenanceBadge> (spec § F2 + § D1). It renders
 *     nothing for "simulated", which every cost row is today
 *     (issues/2026-10-01-cms-ig-capture-defects/).
 *   - Cloudscape design tokens only — no literal hex.
 *   - A failed read or an empty one reads "Unavailable" with a reason, not an
 *     error alert or an empty chart (user, 2026-10-02).
 */

import React, { useEffect, useState } from "react";
import {
  Box,
  Container,
  Header,
  SpaceBetween,
  StatusIndicator,
  Table,
} from "@cloudscape-design/components";
import BarChart from "@cloudscape-design/components/bar-chart";
import { getApiEndpoint } from "../../config/api";
import { authFetch } from "../../utils/authFetch";
import { ProvenanceBadge } from "../provenance";
import type { ProvenanceValue } from "../provenance";
import { NO_DATA_REASON, PanelUnavailable } from "./PanelUnavailable";
import { SOURCE_FAILED_REASON } from "../fleet-intelligence/overview/tileContract";
import { COST_PERIOD_LABEL, UNEXPECTED_SHAPE_REASON } from "../fleet-intelligence/overview/fiApiSources";

const finite = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
/** A row the table and chart can draw: a named group and finite numbers. */
const isRow = (r: unknown): r is CpmModelItem => {
  const o = r as Partial<CpmModelItem> | null;
  return !!o && typeof o.group === "string" && !!o.group && finite(o.cpm) && finite(o.totalCost) && finite(o.totalMiles) && finite(o.vehicleCount);
};

class ShapeError extends Error {}

// ---------------------------------------------------------------------------
// Types matching the fleet-intelligence CPM API response (spec § D2)
// ---------------------------------------------------------------------------

export interface CpmModelItem {
  /** Group key — for groupBy=model this is the vehicle model, e.g. "Azimuth" */
  group: string;
  /** Cost per mile for this group (total cost / total miles) */
  cpm: number;
  /** Total cost across all vehicles and months in the window */
  totalCost: number;
  /** Total miles across the same window */
  totalMiles: number;
  /** Distinct vehicles contributing to this group's figure */
  vehicleCount: number;
}

export interface CpmModelResponse {
  groupBy: "model";
  yearMonth?: string;
  /**
   * The handler returns `data`, not `items`, and each row carries `group`/`cpm`.
   * Contract source of truth: services/fleet_intelligence/cpm.py::group_cpm_by,
   * pinned by services/fleet_intelligence/tests/test_cpm.py (§ D2).
   * See issues/2026-09-03-fleet-intelligence-ui-api-contract-mismatch/.
   */
  data: CpmModelItem[];
  provenance: ProvenanceValue;
}

/** Highest cost per mile first; equal figures by model name, so the order is stable. */
export const byCpmDescending = (a: CpmModelItem, b: CpmModelItem) =>
  b.cpm - a.cpm || a.group.localeCompare(b.group);

/** The fleet's cost per mile over the drawn rows: all cost / all miles (null with no miles). */
export const fleetCpm = (rows: CpmModelItem[]): number | null => {
  const miles = rows.reduce((s, r) => s + r.totalMiles, 0);
  return miles > 0 ? rows.reduce((s, r) => s + r.totalCost, 0) / miles : null;
};

// ---------------------------------------------------------------------------
// Formatting helpers
// ---------------------------------------------------------------------------

const fmtCpm = (n: number) => `$${n.toFixed(3)}/mi`;
const fmtMoney = (n: number) => {
  if (n >= 1_000_000) return `$${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `$${(n / 1_000).toFixed(1)}K`;
  return `$${n.toFixed(2)}`;
};

const chartI18n = {
  filterLabel: "Filter",
  filterPlaceholder: "Filter data",
  filterSelectedAriaLabel: "selected",
  legendAriaLabel: "Legend",
  chartAriaRoleDescription: "bar chart",
  xAxisAriaRoleDescription: "x axis",
  yAxisAriaRoleDescription: "y axis",
};

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

interface CpmModelViewProps {
  /** Optional fleet filter — forwarded as query param if provided */
  fleetId?: string;
  /** Set when the panel must not read at all (e.g. a user with no fleets); shown as the reason. */
  unavailableReason?: string;
}

export const CpmModelView: React.FC<CpmModelViewProps> = ({ fleetId, unavailableReason }) => {
  const [data, setData] = useState<CpmModelResponse | null>(null);
  const [loading, setLoading] = useState(true);
  /** The reason shown when the read failed: a failed source, or a body it can't draw. */
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (unavailableReason) return;
    // A response that lands after the fleet changed is dropped, not shown under the new fleet.
    let live = true;
    setLoading(true);
    setError(null);

    const base = getApiEndpoint().replace(/\/$/, "");
    const params = new URLSearchParams({ groupBy: "model" });
    if (fleetId) params.set("fleetId", fleetId);

    authFetch(`${base}/api/v1/fleet-intelligence/cpm?${params.toString()}`)
      .then((r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.json();
      })
      .then((d: CpmModelResponse) => {
        // A 200 without a data array, or with rows none of which can be drawn, is a broken
        // response, not "no records". Rows that can't be drawn are dropped.
        if (!d || !Array.isArray(d.data)) throw new ShapeError();
        const rows = (d.data as unknown[]).filter(isRow).sort(byCpmDescending);
        if (d.data.length > 0 && rows.length === 0) throw new ShapeError();
        if (live) setData({ ...d, data: rows });
      })
      .catch((e: unknown) => {
        if (live) setError(e instanceof ShapeError ? UNEXPECTED_SHAPE_REASON : SOURCE_FAILED_REASON);
      })
      .finally(() => {
        if (live) setLoading(false);
      });
    return () => {
      live = false;
    };
  }, [fleetId, unavailableReason]);

  const items = data?.data ?? [];
  const panelProvenance: ProvenanceValue = data?.provenance ?? null;
  const fleetAvg = fleetCpm(items);

  // Build bar-chart series from the items
  // Series title names the unit of the plotted number. The data is already in
  // ¢/mi (cpm * 100 converts $/mi → ¢/mi), so "× 100" is an implementation
  // detail, not a unit. issues/2026-10-09-fi-cost-screen-defects/.
  const chartSeries =
    items.length > 0
      ? [
          {
            title: "Cost per mile (¢/mi)",
            type: "bar" as const,
            data: items.map((item) => ({
              x: item.group,
              y: Math.round(item.cpm * 100),
            })),
          },
        ]
      : [];
  const chartXDomain = items.map((item) => item.group);
  const chartYMax =
    items.length > 0
      ? Math.ceil(Math.max(...items.map((i) => i.cpm * 100)) * 1.25)
      : 100;

  return (
    <Container
      header={
        <Header
          variant="h2"
          description={
            <SpaceBetween size="xs" direction="horizontal">
              <span data-testid="cpm-model-description">Cost per mile for each model · {COST_PERIOD_LABEL}</span>
              {/* Panel-level badge: gate on !loading so null provenance during loading
                  does not render "Provenance unknown" (T1.4 audit fix). */}
              {!loading && <ProvenanceBadge provenance={panelProvenance} variant="panel" />}
            </SpaceBetween>
          }
        >
          CPM by model
        </Header>
      }
    >
      {unavailableReason ? (
        <PanelUnavailable reason={unavailableReason} />
      ) : error ? (
        <PanelUnavailable reason={error} />
      ) : !loading && items.length === 0 ? (
        <PanelUnavailable reason={NO_DATA_REASON} />
      ) : (
        <SpaceBetween size="l">
          {/* Bar chart — visual comparison across models, highest cost per mile first */}
          <BarChart
            height={240}
            statusType={loading ? "loading" : "finished"}
            loadingText="Loading CPM data…"
            xDomain={chartXDomain}
            xScaleType="categorical"
            xTitle="Model"
            yTitle="Cost (¢/mi)"
            series={chartSeries}
            hideFilter
            ariaLabel="CPM by model"
            i18nStrings={chartI18n}
            detailPopoverSeriesContent={({ series, y }) => ({
              key: series.title,
              value: `$${(y / 100).toFixed(3)}/mi`,
            })}
            empty={
              <Box textAlign="center" color="inherit">
                <b>No CPM data available</b>
              </Box>
            }
            noMatch={
              <Box textAlign="center" color="inherit">
                <b>No matching data</b>
              </Box>
            }
          />

          {/* Detail table */}
          <Table<CpmModelItem>
            loading={loading}
            loadingText="Loading CPM breakdown…"
            items={items}
            empty={
              <Box textAlign="center" padding="l" color="text-body-secondary">
                No CPM data available
              </Box>
            }
            columnDefinitions={[
              {
                id: "model",
                header: "Model",
                cell: (item) => item.group,
                sortingField: "group",
              },
              {
                id: "avgCpm",
                header: "Avg CPM",
                cell: (item) => (
                  <SpaceBetween size="xs" direction="horizontal">
                    <span>{fmtCpm(item.cpm)}</span>
                    {/* Row-level badge: each figure is labelled at the row */}
                    <ProvenanceBadge
                      provenance={panelProvenance}
                      variant="row"
                    />
                  </SpaceBetween>
                ),
                sortingField: "cpm",
              },
              {
                id: "totalCost",
                header: "Total Cost",
                cell: (item) => fmtMoney(item.totalCost),
                sortingField: "totalCost",
              },
              {
                id: "totalMiles",
                header: "Total Miles",
                // Miles are an odometer rollup; the ADP float carries a precision
                // tail ("3,481,839.405") that reads as a bug. Round to the whole mile.
                // issues/2026-10-09-fi-cost-screen-defects/.
                cell: (item) => Math.round(item.totalMiles).toLocaleString(),
                sortingField: "totalMiles",
              },
              {
                id: "vehicleCount",
                header: "Vehicles",
                cell: (item) => item.vehicleCount,
                sortingField: "vehicleCount",
              },
              {
                id: "status",
                header: "vs. Fleet Avg",
                cell: (item) => {
                  if (items.length < 2 || !fleetAvg) return "—";
                  const pct = ((item.cpm - fleetAvg) / fleetAvg) * 100;
                  if (Math.abs(pct) < 1) return <StatusIndicator type="success">At avg</StatusIndicator>;
                  return (
                    <StatusIndicator type={pct > 0 ? "warning" : "success"}>
                      {pct > 0 ? "+" : ""}
                      {pct.toFixed(1)}%
                    </StatusIndicator>
                  );
                },
              },
            ]}
            variant="embedded"
            // Rows come sorted by cost per mile; the headers offered a sort that did nothing.
            sortingDisabled
          />
        </SpaceBetween>
      )}
    </Container>
  );
};

export default CpmModelView;
