// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// VehicleCostTab: per-vehicle cost view.
//
// Reads two FI routes:
//   GET /api/v1/fleet-intelligence/lifecycle/{vehicleId}?horizonMonths=12
//     → carries `series[{yearMonth, maintenanceCost, provenance}]` plus
//       the lifecycle summary (we only read `series` here; the Lifecycle screen
//       owns the sell-timing conclusions).
//   GET /api/v1/fleet-intelligence/cost-actions?vehicleId=<id>
//     → operator-recorded cost actions for this vehicle (G6-D8).
//
// Mounted in two places:
//   - as the "Cost" tab inside VehicleDetailView (vehicleIdProp)
//   - as the standalone route /vehicles/:vehicleId/costs (useParams)
//
// issues/2026-10-09-vehicle-cost-tab/ removed the placeholder prose and wired
// the Monthly Maintenance panel to the live route.

import React, { useEffect, useState } from "react";
import { useParams } from "react-router-dom";
import {
  Box,
  ColumnLayout,
  Container,
  Header,
  SpaceBetween,
  StatusIndicator,
  Table,
} from "@cloudscape-design/components";
import { getApiEndpoint } from "../../config/api";
import { authFetch } from "../../utils/authFetch";
import { NO_DATA_REASON, PanelUnavailable } from "./PanelUnavailable";
import { SOURCE_FAILED_REASON } from "../fleet-intelligence/overview/tileContract";
import { fmtMoney } from "./FleetCostDashboard";
import { CAUSE_LABEL, ACTION_LABEL } from "../fleet-intelligence/action-queue/queueLabels";

// Local re-exports retained so existing imports elsewhere continue to work.
// The maps themselves live in queueLabels.ts — one place, one definition.
export { CAUSE_LABEL, ACTION_LABEL };

// ─── Types ────────────────────────────────────────────────────────────────────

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

interface SeriesPoint {
  yearMonth: string;
  maintenanceCost: number;
}

type Panel<T> =
  | { state: "loading" }
  | { state: "unavailable"; reason: string }
  | { state: "data"; data: T };

const isFiniteNumber = (v: unknown): v is number =>
  typeof v === "number" && Number.isFinite(v);

// ─── Readers ──────────────────────────────────────────────────────────────────

async function fetchCostActions(vehicleId: string): Promise<Panel<CostActionRow[]>> {
  try {
    const base = getApiEndpoint().replace(/\/$/, "");
    const url = `${base}/api/v1/fleet-intelligence/cost-actions?vehicleId=${encodeURIComponent(vehicleId)}`;
    const r = await authFetch(url);
    if (!r.ok) return { state: "unavailable", reason: SOURCE_FAILED_REASON };
    const body: unknown = await r.json();
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return { state: "unavailable", reason: SOURCE_FAILED_REASON };
    }
    const b = body as Record<string, unknown>;
    if (!Array.isArray(b.data)) return { state: "unavailable", reason: SOURCE_FAILED_REASON };
    const rows: CostActionRow[] = (b.data as unknown[]).flatMap((r) => {
      const row = r as Record<string, unknown> | null;
      if (!row || typeof row.recordId !== "string" || typeof row.vehicleId !== "string") return [];
      return [{
        recordId: row.recordId as string,
        vehicleId: row.vehicleId as string,
        fleetId: typeof row.fleetId === "string" ? row.fleetId : "",
        action: typeof row.action === "string" ? row.action : "",
        month: typeof row.month === "string" ? row.month : "",
        cause: typeof row.cause === "string" ? row.cause : "",
        findingId: typeof row.findingId === "string" ? row.findingId : "",
        createdAt: typeof row.createdAt === "string" ? row.createdAt : "",
        decidedByYou: row.decidedByYou === true,
      }];
    });
    return { state: "data", data: rows };
  } catch {
    return { state: "unavailable", reason: SOURCE_FAILED_REASON };
  }
}

async function fetchMonthlyMaintenance(vehicleId: string): Promise<Panel<SeriesPoint[]>> {
  try {
    const base = getApiEndpoint().replace(/\/$/, "");
    const url = `${base}/api/v1/fleet-intelligence/lifecycle/${encodeURIComponent(vehicleId)}?horizonMonths=12`;
    const r = await authFetch(url);
    // 404 means the FI route has no history for this vehicle: show "no data"
    // instead of a scary "source failed", because an empty response IS the
    // honest answer when the ADP snapshot has no cost history for the vehicle.
    if (r.status === 404) return { state: "unavailable", reason: NO_DATA_REASON };
    if (!r.ok) return { state: "unavailable", reason: SOURCE_FAILED_REASON };
    const body: unknown = await r.json();
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return { state: "unavailable", reason: SOURCE_FAILED_REASON };
    }
    const b = body as Record<string, unknown>;
    if (!Array.isArray(b.series)) return { state: "unavailable", reason: SOURCE_FAILED_REASON };
    const rows: SeriesPoint[] = (b.series as unknown[]).flatMap((p) => {
      const pt = p as Record<string, unknown> | null;
      if (!pt || typeof pt.yearMonth !== "string" || !isFiniteNumber(pt.maintenanceCost)) {
        return [];
      }
      return [{ yearMonth: pt.yearMonth as string, maintenanceCost: pt.maintenanceCost as number }];
    });
    if (rows.length === 0) return { state: "unavailable", reason: NO_DATA_REASON };
    // Ensure ascending.
    rows.sort((a, b) => a.yearMonth.localeCompare(b.yearMonth));
    return { state: "data", data: rows };
  } catch {
    return { state: "unavailable", reason: SOURCE_FAILED_REASON };
  }
}

// ─── Props ────────────────────────────────────────────────────────────────────

/** Optional prop so the component works both when mounted as a tab under
 * `/vehicles/management/:vehicleId` (prop) and when hit as a standalone route
 * `/vehicles/:vehicleId/costs` (useParams). */
interface VehicleCostTabProps {
  vehicleIdProp?: string;
}

// ─── Component ────────────────────────────────────────────────────────────────

const VehicleCostTab: React.FC<VehicleCostTabProps> = ({ vehicleIdProp }) => {
  const { vehicleId: paramId } = useParams<{ vehicleId: string }>();
  const vehicleId = vehicleIdProp ?? paramId;

  const [actions, setActions] = useState<Panel<CostActionRow[]>>({ state: "loading" });
  const [series, setSeries] = useState<Panel<SeriesPoint[]>>({ state: "loading" });

  useEffect(() => {
    if (!vehicleId) {
      setActions({ state: "unavailable", reason: NO_DATA_REASON });
      setSeries({ state: "unavailable", reason: NO_DATA_REASON });
      return;
    }
    let live = true;
    setActions({ state: "loading" });
    setSeries({ state: "loading" });
    fetchCostActions(vehicleId).then((p) => { if (live) setActions(p); });
    fetchMonthlyMaintenance(vehicleId).then((p) => { if (live) setSeries(p); });
    return () => { live = false; };
  }, [vehicleId]);

  const latest =
    series.state === "data" && series.data.length > 0
      ? series.data[series.data.length - 1]
      : null;
  const totalWindow =
    series.state === "data"
      ? series.data.reduce((s, p) => s + p.maintenanceCost, 0)
      : null;

  return (
    <SpaceBetween size="l">
      {/* Monthly maintenance from the FI lifecycle route */}
      <Container
        data-testid="vehicle-cost-series"
        header={
          <Header variant="h2" description={vehicleId ?? "Vehicle"}>
            Monthly Maintenance
          </Header>
        }
      >
        {series.state === "loading" && (
          <StatusIndicator type="loading">Loading</StatusIndicator>
        )}
        {series.state === "unavailable" && (
          <PanelUnavailable reason={series.reason} />
        )}
        {series.state === "data" && (
          <SpaceBetween size="m">
            <ColumnLayout columns={2}>
              <div>
                <Box variant="awsui-key-label">Latest month</Box>
                <Box variant="h3" color="text-status-info" data-testid="vcost-latest">
                  {latest ? fmtMoney(latest.maintenanceCost) : "—"}
                </Box>
                <Box variant="small" color="text-body-secondary">
                  {latest ? latest.yearMonth : "—"}
                </Box>
              </div>
              <div>
                <Box variant="awsui-key-label">12-month total</Box>
                <Box variant="h3" color="text-status-info" data-testid="vcost-total">
                  {totalWindow !== null ? fmtMoney(totalWindow) : "—"}
                </Box>
                <Box variant="small" color="text-body-secondary">
                  {series.data.length} months
                </Box>
              </div>
            </ColumnLayout>
            <Table
              variant="embedded"
              items={series.data}
              empty={
                <Box textAlign="center" padding="l" color="text-body-secondary">
                  No cost history for this vehicle.
                </Box>
              }
              columnDefinitions={[
                { id: "month", header: "Month", cell: (item: SeriesPoint) => item.yearMonth },
                {
                  id: "maintenance",
                  header: "Maintenance",
                  cell: (item: SeriesPoint) => fmtMoney(item.maintenanceCost),
                },
              ]}
            />
          </SpaceBetween>
        )}
      </Container>

      {/* Recorded cost actions for this vehicle (G6-D8) */}
      <Container
        data-testid="vehicle-cost-actions"
        header={
          <Header
            variant="h2"
            counter={
              actions.state === "data" ? `(${actions.data.length})` : undefined
            }
          >
            Recorded Cost Actions
          </Header>
        }
      >
        {actions.state === "loading" && (
          <StatusIndicator type="loading">Loading</StatusIndicator>
        )}
        {actions.state === "unavailable" && (
          <PanelUnavailable reason={actions.reason} />
        )}
        {actions.state === "data" && (
          actions.data.length === 0 ? (
            <Box textAlign="center" padding="l" color="text-body-secondary">
              No cost actions recorded for this vehicle.
            </Box>
          ) : (
            <Table
              wrapLines
              items={actions.data}
              columnDefinitions={[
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
        )}
      </Container>
    </SpaceBetween>
  );
};

export default VehicleCostTab;
