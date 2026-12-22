// SPDX-License-Identifier: Apache-2.0
//
// EnergyTab — reads GET /api/v1/fleet-intelligence/energy (spec D4) and renders
// four panels per D5 items 1–4: KPI row, Depot vs Public breakdown, By Fleet,
// By Vehicle (paginated client-side). Task 1.3b.

import React from "react";
import {
  Box,
  ColumnLayout,
  Container,
  Header,
  Link,
  Pagination,
  SpaceBetween,
  StatusIndicator,
  Table,
} from "@cloudscape-design/components";
import { useCollection } from "@cloudscape-design/collection-hooks";
import { getApiEndpoint } from "../../config/api";
import { KpiCard, KpiCardBody, PanelBody, ShapeError, usePanel, fmtMoney, fmtMoneyWhole } from "./costPanels";
import { NO_DATA_REASON } from "./PanelUnavailable";
import { formatAsOf } from "../fleet-intelligence/overview/tileContract";
import { useFleetFilter } from "../fleet-filter/FleetFilter";

// ─── D4 data shapes ───────────────────────────────────────────────────────────

interface EnergySummary {
  yearMonth: string;
  vehicleCount: number;
  kwh: number;
  depotKwh: number;
  publicKwh: number;
  energyCost: number;
  depotCost: number;
  publicCost: number;
  costPerKwh: number | null;
  depotCostPerKwh: number | null;
  publicCostPerKwh: number | null;
  depotKwhShare: number | null;
}

interface EnergyFleetRow {
  // null for vehicles with no CMS fleet (only in the all-fleets scope).
  fleetId: string | null;
  vehicleCount: number;
  kwh: number;
  depotKwh: number;
  publicKwh: number;
  energyCost: number;
  depotCost: number;
  publicCost: number;
  costPerKwh: number | null;
  depotCostPerKwh: number | null;
  publicCostPerKwh: number | null;
  depotKwhShare: number | null;
}

// ADP's additive outlier fields can be null; the flag alone marks the outlier.
interface EnergyOutlier {
  flag: string;
  ratioCohortEnergy: number | null;
  energyExcessUsd: number | null;
  severity: string | null;
}

export interface EnergyVehicleRow {
  vehicleId: string;
  fleetId: string | null;
  kwh: number;
  depotKwh: number;
  publicKwh: number;
  energyCost: number;
  depotCost: number;
  publicCost: number;
  costPerKwh: number | null;
  depotKwhShare: number | null;
  energyOutlier: EnergyOutlier | null;
}

interface EnergyData {
  dataMonth: string;
  computedAt: string;
  summary: EnergySummary;
  fleets: EnergyFleetRow[];
  vehicles: EnergyVehicleRow[];
  energyOutlierCount: number;
}

// ─── Helpers ──────────────────────────────────────────────────────────────────

/** Reason shown in a KPI card when the ratio is null (kWh = 0 for the scope). */
export const NO_KWH_RATIO_REASON = "No kWh recorded for this scope";

const isNum = (v: unknown): v is number =>
  typeof v === "number" && Number.isFinite(v);
const isNonNeg = (v: unknown): v is number => isNum(v) && (v as number) >= 0;

/** A required kWh/USD amount: anything but a finite non-negative number is a
 * shape error (shown as Unavailable), never a silent 0. */
function amount(v: unknown, field: string): number {
  if (!isNonNeg(v)) throw new ShapeError(`${field} is not a non-negative number`);
  return v as number;
}

const nullableNum = (v: unknown): number | null => (isNum(v) ? (v as number) : null);

const fmtKwh = (n: number): string =>
  `${n.toLocaleString("en-US", {
    minimumFractionDigits: 1,
    maximumFractionDigits: 1,
  })} kWh`;

const fmtCostPerKwh = (n: number): string =>
  `$${n.toLocaleString("en-US", {
    minimumFractionDigits: 3,
    maximumFractionDigits: 3,
  })}/kWh`;

const fmtPct = (n: number): string => `${(n * 100).toFixed(1)}%`;

function fiEnergyUrl(fleetId?: string): string {
  const base = getApiEndpoint().replace(/\/$/, "");
  const qs = fleetId ? `?fleetId=${encodeURIComponent(fleetId)}` : "";
  return `${base}/api/v1/fleet-intelligence/energy${qs}`;
}

// ─── Parser ───────────────────────────────────────────────────────────────────

export function parseEnergy(body: Record<string, unknown>): EnergyData | null {
  if (
    typeof body.dataMonth !== "string" ||
    typeof body.computedAt !== "string"
  ) {
    throw new ShapeError("missing dataMonth or computedAt");
  }
  if (!Array.isArray(body.vehicles) || !Array.isArray(body.fleets)) {
    throw new ShapeError("vehicles or fleets not an array");
  }
  if (typeof body.energyOutlierCount !== "number") {
    throw new ShapeError("energyOutlierCount not a number");
  }

  // Null summary → no data for this scope (never renders as $0).
  if (body.summary === null || body.summary === undefined) {
    return null;
  }

  const raw = body.summary as Record<string, unknown>;
  if (
    typeof raw.yearMonth !== "string" ||
    !isNonNeg(raw.kwh) ||
    !isNonNeg(raw.depotKwh) ||
    !isNonNeg(raw.publicKwh) ||
    !isNonNeg(raw.energyCost) ||
    !isNonNeg(raw.depotCost) ||
    !isNonNeg(raw.publicCost) ||
    !isNonNeg(raw.vehicleCount)
  ) {
    throw new ShapeError("summary has unexpected shape");
  }

  const summary: EnergySummary = {
    yearMonth: raw.yearMonth as string,
    vehicleCount: raw.vehicleCount as number,
    kwh: raw.kwh as number,
    depotKwh: raw.depotKwh as number,
    publicKwh: raw.publicKwh as number,
    energyCost: raw.energyCost as number,
    depotCost: raw.depotCost as number,
    publicCost: raw.publicCost as number,
    costPerKwh: isNum(raw.costPerKwh) ? (raw.costPerKwh as number) : null,
    depotCostPerKwh: isNum(raw.depotCostPerKwh)
      ? (raw.depotCostPerKwh as number)
      : null,
    publicCostPerKwh: isNum(raw.publicCostPerKwh)
      ? (raw.publicCostPerKwh as number)
      : null,
    depotKwhShare: isNum(raw.depotKwhShare) ? (raw.depotKwhShare as number) : null,
  };

  const fleets: EnergyFleetRow[] = (body.fleets as unknown[]).map((r) => {
    const row = r as Record<string, unknown>;
    if (!row || (typeof row.fleetId !== "string" && row.fleetId !== null)) {
      throw new ShapeError("fleet row fleetId is neither a string nor null");
    }
    return {
      fleetId: row.fleetId as string | null,
      vehicleCount: amount(row.vehicleCount, "fleet vehicleCount"),
      kwh: amount(row.kwh, "fleet kwh"),
      depotKwh: amount(row.depotKwh, "fleet depotKwh"),
      publicKwh: amount(row.publicKwh, "fleet publicKwh"),
      energyCost: amount(row.energyCost, "fleet energyCost"),
      depotCost: amount(row.depotCost, "fleet depotCost"),
      publicCost: amount(row.publicCost, "fleet publicCost"),
      costPerKwh: isNum(row.costPerKwh) ? (row.costPerKwh as number) : null,
      depotCostPerKwh: isNum(row.depotCostPerKwh)
        ? (row.depotCostPerKwh as number)
        : null,
      publicCostPerKwh: isNum(row.publicCostPerKwh)
        ? (row.publicCostPerKwh as number)
        : null,
      depotKwhShare: isNum(row.depotKwhShare)
        ? (row.depotKwhShare as number)
        : null,
    };
  });

  const vehicles: EnergyVehicleRow[] = (body.vehicles as unknown[]).map((r) => {
    const row = r as Record<string, unknown>;
    if (
      !row || typeof row.vehicleId !== "string" || !row.vehicleId ||
      (typeof row.fleetId !== "string" && row.fleetId !== null)
    ) {
      throw new ShapeError("vehicle row missing vehicleId, or fleetId neither string nor null");
    }

    let energyOutlier: EnergyOutlier | null = null;
    if (row.energyOutlier !== null && row.energyOutlier !== undefined) {
      const eo = row.energyOutlier as Record<string, unknown>;
      if (typeof eo.flag !== "string") {
        throw new ShapeError("energyOutlier has no flag");
      }
      energyOutlier = {
        flag: eo.flag as string,
        ratioCohortEnergy: nullableNum(eo.ratioCohortEnergy),
        energyExcessUsd: nullableNum(eo.energyExcessUsd),
        severity: typeof eo.severity === "string" ? (eo.severity as string) : null,
      };
    }

    return {
      vehicleId: row.vehicleId as string,
      fleetId: row.fleetId as string | null,
      kwh: amount(row.kwh, "vehicle kwh"),
      depotKwh: amount(row.depotKwh, "vehicle depotKwh"),
      publicKwh: amount(row.publicKwh, "vehicle publicKwh"),
      energyCost: amount(row.energyCost, "vehicle energyCost"),
      depotCost: amount(row.depotCost, "vehicle depotCost"),
      publicCost: amount(row.publicCost, "vehicle publicCost"),
      costPerKwh: isNum(row.costPerKwh) ? (row.costPerKwh as number) : null,
      depotKwhShare: isNum(row.depotKwhShare)
        ? (row.depotKwhShare as number)
        : null,
      energyOutlier,
    };
  });

  return {
    dataMonth: body.dataMonth as string,
    computedAt: body.computedAt as string,
    summary,
    fleets,
    vehicles,
    energyOutlierCount: body.energyOutlierCount as number,
  };
}

// ─── Sub-components ───────────────────────────────────────────────────────────

const PAGE_SIZE = 25;

/** Vehicle table inner component; always receives non-null data. */
const VehicleTable: React.FC<{ vehicles: EnergyVehicleRow[] }> = ({
  vehicles,
}) => {
  const { items, paginationProps, collectionProps } = useCollection(vehicles, {
    pagination: { pageSize: PAGE_SIZE },
  });

  return (
    <Table
      {...collectionProps}
      items={items}
      pagination={<Pagination {...paginationProps} />}
      empty={<Box color="text-body-secondary">No vehicles.</Box>}
      columnDefinitions={[
        {
          id: "vehicleId",
          header: "Vehicle",
          cell: (v) => (
            <Link href={`/vehicles/management/${encodeURIComponent(v.vehicleId)}`}>
              {v.vehicleId}
            </Link>
          ),
        },
        {
          id: "kwh",
          header: "kWh",
          cell: (v) => fmtKwh(v.kwh),
        },
        {
          id: "energyCost",
          header: "Energy cost",
          cell: (v) => fmtMoney(v.energyCost),
        },
        {
          id: "costPerKwh",
          header: "Cost per kWh",
          cell: (v) =>
            v.costPerKwh === null ? "Unavailable" : fmtCostPerKwh(v.costPerKwh),
        },
        {
          id: "depotKwhShare",
          header: "Depot share",
          cell: (v) =>
            v.depotKwhShare === null ? "Unavailable" : fmtPct(v.depotKwhShare),
        },
        {
          id: "outlier",
          header: "Energy outlier",
          cell: (v) => {
            if (!v.energyOutlier) return "—";
            const ratio = v.energyOutlier.ratioCohortEnergy;
            return (
              <StatusIndicator type="warning">
                {ratio === null ? "Energy outlier" : `×${ratio.toFixed(2)} vs cohort`}
              </StatusIndicator>
            );
          },
        },
      ]}
      variant="embedded"
      stripedRows
      stickyHeader
    />
  );
};

// ─── Props ────────────────────────────────────────────────────────────────────

interface EnergyTabProps {
  fleetId?: string;
  noFleets: boolean;
}

// ─── Main component ───────────────────────────────────────────────────────────

const EnergyTab: React.FC<EnergyTabProps> = ({ fleetId, noFleets }) => {
  // Pass "" when no fleets so usePanel returns NO_FLEETS_REASON without fetching.
  const url = noFleets ? "" : fiEnergyUrl(fleetId);
  const panel = usePanel(url, parseEnergy);
  // Fleet names from the top-nav picker's list (no extra request); the id when
  // the list hasn't loaded or doesn't name the fleet.
  const { fleetList } = useFleetFilter();
  const fleetName = (id: string | null): string => {
    if (id === null) return "No fleet";
    if (fleetList.status !== "loaded") return id;
    return fleetList.fleets.find((f) => f.id === id)?.name ?? id;
  };

  // Derive KPI card bodies from the panel state.
  // value returns null → card is unavailable with unavailableReason (e.g. no kWh data).
  const kpiCard = (
    value: (s: EnergySummary) => string | null,
    support: (s: EnergySummary, computedAt: string) => React.ReactNode,
    unavailableReason = NO_KWH_RATIO_REASON,
  ): KpiCardBody => {
    if (panel.state === "loading") return { state: "loading" };
    if (panel.state === "unavailable") return panel;
    const v = value(panel.data.summary);
    if (v === null) return { state: "unavailable", reason: unavailableReason };
    return {
      state: "data",
      value: v,
      support: support(panel.data.summary, panel.data.computedAt),
    };
  };

  return (
    <SpaceBetween size="l" data-testid="energy-tab">
      {/* D5 item 1 — KPI row */}
      <div
        data-testid="energy-kpi-row"
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(4, minmax(0, 1fr))",
          gap: "20px",
        }}
      >
        <KpiCard
          testId="energy-kpi-kwh"
          label="Energy used"
          body={kpiCard(
            (s) => fmtKwh(s.kwh),
            (s, computedAt) => <><span>{s.yearMonth}</span>{" · "}<span>{formatAsOf(computedAt)}</span></>,
          )}
        />
        <KpiCard
          testId="energy-kpi-cost"
          label="Energy cost"
          body={kpiCard(
            (s) => fmtMoneyWhole(s.energyCost),
            (s, computedAt) => <><span>{s.yearMonth}</span>{" · "}<span>{formatAsOf(computedAt)}</span></>,
          )}
        />
        <KpiCard
          testId="energy-kpi-cost-per-kwh"
          label="Cost per kWh"
          body={kpiCard(
            (s) => s.costPerKwh === null ? null : fmtCostPerKwh(s.costPerKwh),
            (s, computedAt) => <><span>{s.yearMonth}</span>{" · "}<span>{formatAsOf(computedAt)}</span></>,
          )}
        />
        <KpiCard
          testId="energy-kpi-depot-share"
          label="Depot share (kWh)"
          body={kpiCard(
            (s) => s.depotKwhShare === null ? null : fmtPct(s.depotKwhShare),
            (s, computedAt) => <><span>{s.yearMonth}</span>{" · "}<span>{formatAsOf(computedAt)}</span></>,
          )}
        />
      </div>

      {/* D5 item 2 — Depot vs Public */}
      <div data-testid="energy-panel-depot-public">
        <Container header={<Header variant="h2">Depot vs Public</Header>}>
          <PanelBody panel={panel}>
            {(data: EnergyData) => (
              <Table
                items={[
                  {
                    channel: "Depot",
                    kwh: data.summary.depotKwh,
                    cost: data.summary.depotCost,
                    costPerKwh: data.summary.depotCostPerKwh,
                  },
                  {
                    channel: "Public",
                    kwh: data.summary.publicKwh,
                    cost: data.summary.publicCost,
                    costPerKwh: data.summary.publicCostPerKwh,
                  },
                ]}
                columnDefinitions={[
                  {
                    id: "channel",
                    header: "Channel",
                    cell: (r) => r.channel,
                  },
                  {
                    id: "kwh",
                    header: "kWh",
                    cell: (r) => fmtKwh(r.kwh),
                  },
                  {
                    id: "cost",
                    header: "Cost",
                    cell: (r) => fmtMoney(r.cost),
                  },
                  {
                    id: "costPerKwh",
                    header: "Cost per kWh",
                    cell: (r) =>
                      r.costPerKwh === null
                        ? "Unavailable"
                        : fmtCostPerKwh(r.costPerKwh),
                  },
                ]}
                variant="embedded"
                stripedRows
              />
            )}
          </PanelBody>
        </Container>
      </div>

      {/* D5 item 3 — By Fleet */}
      <div data-testid="energy-panel-fleets">
        <Container header={<Header variant="h2">By Fleet</Header>}>
          <PanelBody panel={panel}>
            {(data: EnergyData) =>
              data.fleets.length === 0 ? (
                <Box color="text-body-secondary">No fleet rows.</Box>
              ) : (
                <Table
                  items={data.fleets}
                  columnDefinitions={[
                    {
                      id: "fleetId",
                      header: "Fleet",
                      cell: (r) => fleetName(r.fleetId),
                    },
                    {
                      id: "vehicleCount",
                      header: "Vehicles",
                      cell: (r) => r.vehicleCount.toLocaleString("en-US"),
                    },
                    {
                      id: "kwh",
                      header: "kWh",
                      cell: (r) => fmtKwh(r.kwh),
                    },
                    {
                      id: "energyCost",
                      header: "Energy cost",
                      cell: (r) => fmtMoney(r.energyCost),
                    },
                    {
                      id: "costPerKwh",
                      header: "Cost per kWh",
                      cell: (r) =>
                        r.costPerKwh === null
                          ? "Unavailable"
                          : fmtCostPerKwh(r.costPerKwh),
                    },
                    {
                      id: "depotKwhShare",
                      header: "Depot share",
                      cell: (r) =>
                        r.depotKwhShare === null
                          ? "Unavailable"
                          : fmtPct(r.depotKwhShare),
                    },
                  ]}
                  variant="embedded"
                  stripedRows
                />
              )
            }
          </PanelBody>
        </Container>
      </div>

      {/* D5 item 4 — By Vehicle (paginated) */}
      <div data-testid="energy-panel-vehicles">
        <Container
          header={
            <Header variant="h2">
              {panel.state === "data"
                ? `By Vehicle (${panel.data.vehicles.length})`
                : "By Vehicle"}
            </Header>
          }
        >
          <PanelBody panel={panel}>
            {(data: EnergyData) => <VehicleTable vehicles={data.vehicles} />}
          </PanelBody>
        </Container>
      </div>
    </SpaceBetween>
  );
};

export default EnergyTab;
