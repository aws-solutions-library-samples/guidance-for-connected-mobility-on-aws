// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Fleet Rebalancing dashboard — Stage E (spec 2026-10-06-fi-rebalancing-stage-e G7E-D9).
//
// Reads three fleet-scoped routes from ./rebalanceSource.ts in parallel:
//   /utilization (KPI band + chart), /gaps (surplus/deficit KPIs + map colour), /locations (map + table).
//
// Unavailable is never rendered as a number (G7E-D11, D14):
//   a null figure → "Unavailable" on its card; a real 0 still shows.
//
// Depot fleets: /utilization returns unavailable with DEPOT_UNAVAILABLE_MESSAGE.
//   Only the depot list and that message are shown; forecast/action/history tabs are hidden.

import React, { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Container,
  Header,
  Pagination,
  SpaceBetween,
  StatusIndicator,
  Table,
  Tabs,
} from "@cloudscape-design/components";
import BarChart from "@cloudscape-design/components/bar-chart";
import DemandForecastTab from "./DemandForecastTab";
import RebalanceActionQueue from "./RebalanceActionQueue";
import RebalanceHistoryTab from "./RebalanceHistoryTab";
import VehicleAvailability from "./VehicleAvailability";
import UtilizationHeatmap, { type HeatmapLocation } from "./UtilizationHeatmap";
import { PanelUnavailable } from "../tco/PanelUnavailable";
import { AgentActivityList } from "../tco/AgentActivityFeed";
import type { AgentActivityListEntry } from "../tco/AgentActivityFeed";
import { fetchQueue } from "../fleet-intelligence/action-queue/actionQueueApi";

import { UNEXPECTED_SHAPE_REASON, activityMessage, activityAgent, activityId } from "../fleet-intelligence/overview/fiApiSources";
import { formatWhen, isIsoTimestamp, SOURCE_FAILED_REASON } from "../fleet-intelligence/overview/tileContract";
import { useFleetFilter } from "../fleet-filter/FleetFilter";
import { ALL_FLEETS_ID } from "../fleet-picker/useFleetSelection";
import {
  DEPOT_UNAVAILABLE_MESSAGE,
  fetchUtilization,
  fetchGaps,
  fetchLocations,
  type GapsRead,
  type GapsRow,
  type GapsSummary,
  type LocationItem,
  type LocationsRead,
  type UtilizationRead,
  type UtilizationRow,
  type UtilizationSummary,
} from "./rebalanceSource";

/** Shown when the Stage A queue (the feed's source) couldn't be read. */
export const ACTIVITY_UNAVAILABLE_REASON = "The agent's activity couldn't be loaded.";

// ── Constants ──────────────────────────────────────────────────────────────────

const LOCATION_PAGE_SIZE = 20;

const chartI18n = {
  filterLabel: "Filter",
  filterPlaceholder: "Filter data",
  filterSelectedAriaLabel: "selected",
  legendAriaLabel: "Legend",
  chartAriaRoleDescription: "chart",
  xAxisAriaRoleDescription: "x axis",
  yAxisAriaRoleDescription: "y axis",
};

// ── Loading sentinel ────────────────────────────────────────────────────────────

const LOADING = { state: "loading" as const };
type Loading = typeof LOADING;
const NO_FLEET: { state: "unavailable"; reason: string } = {
  state: "unavailable",
  reason: "Select a fleet to view rebalancing data.",
};

// ── KPI card ───────────────────────────────────────────────────────────────────

type KpiBody =
  | { state: "loading" }
  | { state: "unavailable"; reason: string }
  | { state: "data"; value: string; support: React.ReactNode | null };

const KpiCard: React.FC<{ testId: string; label: string; body: KpiBody }> = ({
  testId,
  label,
  body,
}) => (
  <div data-testid={testId} data-panel-state={body.state} style={{ height: "100%" }}>
    <Container fitHeight>
      <SpaceBetween size="xxs">
        <span
          style={{
            fontSize: "12px",
            fontWeight: 700,
            textTransform: "uppercase",
            color: "#656871",
            letterSpacing: "0.5px",
          }}
        >
          {label}
        </span>
        {body.state === "loading" && <StatusIndicator type="loading">Loading</StatusIndicator>}
        {body.state === "unavailable" && <PanelUnavailable reason={body.reason} />}
        {body.state === "data" && (
          <>
            <span
              data-testid={`${testId}-value`}
              style={{ fontSize: "32px", fontWeight: 700, display: "block", lineHeight: 1.2 }}
            >
              {body.value}
            </span>
            {body.support}
          </>
        )}
      </SpaceBetween>
    </Container>
  </div>
);

// ── KPI derivation helpers ─────────────────────────────────────────────────────

function utilizationKpi(util: UtilizationRead | Loading, opts: { noTarget?: boolean } = {}): KpiBody {
  if (util.state === "loading") return LOADING;
  if (util.state === "unavailable") return { state: "unavailable", reason: util.reason };
  const pct = util.summary?.utilizationPct ?? null;
  if (pct === null) return { state: "unavailable", reason: UNEXPECTED_SHAPE_REASON };
  if (opts.noTarget) {
    // G9-D8: trips basis — no target or status wording.
    return { state: "data", value: `${pct}%`, support: null };
  }
  const type: "success" | "warning" | "error" =
    pct >= 80 ? "success" : pct >= 70 ? "warning" : "error";
  const text =
    pct >= 80 ? "Healthy range" : pct >= 70 ? "Below target (80%)" : "Critical — below 70%";
  return {
    state: "data",
    value: `${pct}%`,
    support: <StatusIndicator type={type}>{text}</StatusIndicator>,
  };
}

function utilSummaryKpi(
  util: UtilizationRead | Loading,
  pick: (s: UtilizationSummary) => number | null,
  support: React.ReactNode,
): KpiBody {
  if (util.state === "loading") return LOADING;
  if (util.state === "unavailable") return { state: "unavailable", reason: util.reason };
  const s = util.summary;
  if (!s) return { state: "unavailable", reason: UNEXPECTED_SHAPE_REASON };
  const v = pick(s);
  if (v === null) return { state: "unavailable", reason: UNEXPECTED_SHAPE_REASON };
  return { state: "data", value: String(v), support };
}

function vehiclesKpi(locs: LocationsRead | Loading): KpiBody {
  if (locs.state === "loading") return LOADING;
  if (locs.state === "unavailable") return { state: "unavailable", reason: locs.reason };
  const total = locs.locations.reduce<number | null>((acc, l) => {
    if (l.assignedVehicles === null) return acc;
    return (acc ?? 0) + l.assignedVehicles;
  }, null);
  if (total === null) return { state: "unavailable", reason: UNEXPECTED_SHAPE_REASON };
  const n = locs.locations.length;
  return {
    state: "data",
    value: String(total),
    support: (
      <Box color="text-body-secondary" fontSize="body-s">
        Across {n} {n === 1 ? "location" : "locations"}
      </Box>
    ),
  };
}

function gapsSummaryKpi(
  gaps: GapsRead | Loading,
  pick: (s: GapsSummary) => number | null,
  support: React.ReactNode,
): KpiBody {
  if (gaps.state === "loading") return LOADING;
  if (gaps.state === "unavailable") return { state: "unavailable", reason: gaps.reason };
  const s = gaps.summary;
  if (!s) return { state: "unavailable", reason: UNEXPECTED_SHAPE_REASON };
  const v = pick(s);
  if (v === null) return { state: "unavailable", reason: UNEXPECTED_SHAPE_REASON };
  return { state: "data", value: String(v), support };
}

// ── Location table row (joined) ────────────────────────────────────────────────

interface TableRow {
  locationId: string;
  name: string;
  metro: string | null;
  locationType: string | null;
  assignedVehicles: number | null;
  availableHours: number | null;
  utilizationPct: number | null;
  forecastHours: number | null;
  gapStatus: string | null;
  vehiclesShort: number | null;
  vehiclesSpare: number | null;
}

function buildTableRows(
  locations: LocationItem[],
  utilRows: UtilizationRow[],
  gapsRows: GapsRow[],
): TableRow[] {
  const utilByLoc = new Map<string, UtilizationRow>();
  for (const r of utilRows) {
    const id = (r as Record<string, unknown>).locationId;
    if (typeof id === "string") utilByLoc.set(id, r);
  }
  const gapsByLoc = new Map<string, GapsRow>();
  for (const r of gapsRows) {
    if (r.locationId) gapsByLoc.set(r.locationId, r);
  }
  return locations.map((loc) => {
    const ur = utilByLoc.get(loc.locationId);
    const gr = gapsByLoc.get(loc.locationId);
    return {
      locationId: loc.locationId,
      name: loc.name || loc.locationId,
      metro: loc.metro,
      locationType: loc.locationType,
      assignedVehicles: loc.assignedVehicles,
      availableHours: ur?.availableHours ?? null,
      utilizationPct: ur?.utilizationPct ?? null,
      forecastHours: gr?.forecastHours ?? null,
      gapStatus: gr?.status ?? null,
      vehiclesShort: gr?.vehiclesShort ?? null,
      vehiclesSpare: gr?.vehiclesSpare ?? null,
    };
  });
}

function buildHeatmapLocations(
  locations: LocationItem[],
  utilRows: UtilizationRow[],
  gapsRows: GapsRow[],
): HeatmapLocation[] {
  const utilByLoc = new Map<string, UtilizationRow>();
  for (const r of utilRows) {
    const id = (r as Record<string, unknown>).locationId;
    if (typeof id === "string") utilByLoc.set(id, r);
  }
  const gapsByLoc = new Map<string, GapsRow>();
  for (const r of gapsRows) {
    if (r.locationId) gapsByLoc.set(r.locationId, r);
  }
  return locations
    .filter((l) => l.latitude !== null && l.longitude !== null)
    .map((l) => {
      const ur = utilByLoc.get(l.locationId);
      const gr = gapsByLoc.get(l.locationId);
      return {
        locationId: l.locationId,
        latitude: l.latitude as number,
        longitude: l.longitude as number,
        utilizationPct: ur?.utilizationPct ?? null,
        gapStatus: gr?.status ?? null,
        vehiclesShort: gr?.vehiclesShort ?? null,
        vehiclesSpare: gr?.vehiclesSpare ?? null,
      };
    });
}

// ── Panel state helper ─────────────────────────────────────────────────────────

type PanelState = { state: "loading" } | { state: "unavailable"; reason: string } | { state: "data" };

function panelState(read: { state: string; reason?: string } | Loading): PanelState {
  if (read.state === "loading") return { state: "loading" };
  if (read.state === "unavailable") return { state: "unavailable", reason: (read as { reason: string }).reason };
  return { state: "data" };
}

// ── Main dashboard ─────────────────────────────────────────────────────────────

const FleetRebalancingDashboard: React.FC = () => {
  const { selectedFleetId } = useFleetFilter();
  const navigate = useNavigate();
  const fleetId =
    selectedFleetId && selectedFleetId !== ALL_FLEETS_ID ? selectedFleetId : "";

  const [utilRead, setUtilRead] = useState<UtilizationRead | Loading>(LOADING);
  const [gapsRead, setGapsRead] = useState<GapsRead | Loading>(LOADING);
  const [locRead, setLocRead] = useState<LocationsRead | Loading>(LOADING);
  // A failed or unreadable queue is "Unavailable", never "No agent activity yet." (review c-W7 fix).
  const [activity, setActivity] = useState<
    { state: "loading" } | { state: "unavailable"; reason: string } | { state: "data"; entries: AgentActivityListEntry[] }
  >({ state: "loading" });

  useEffect(() => {
    if (!fleetId) {
      setUtilRead(NO_FLEET);
      setGapsRead(NO_FLEET);
      setLocRead(NO_FLEET);
      return;
    }
    let live = true;
    setUtilRead(LOADING);
    setGapsRead(LOADING);
    setLocRead(LOADING);
    // Phase 1: fetch utilization to determine fleet kind (G9-D7: fleetKind on every 200 answer).
    void fetchUtilization({ fleetId, dimension: "location", days: 7 }).then(async (util) => {
      if (!live) return;
      setUtilRead(util);
      // Fleet kind determined from fleetKind field (present on data and unavailable bodies).
      // Rental layout only on an explicit "rental" signal (G9-D7).
      const fleetKind = (util as { fleetKind?: string }).fleetKind;
      if (fleetKind === "depot") {
        // Phase 2a: depot — only locations needed; no gaps request (G9-D5/G9-D7).
        const locs = await fetchLocations(fleetId);
        if (!live) return;
        setLocRead(locs);
        setGapsRead({ state: "unavailable", reason: DEPOT_UNAVAILABLE_MESSAGE });
      } else if (fleetKind === "rental") {
        // Phase 2b: rental — gaps + locations in parallel.
        const [gaps, locs] = await Promise.all([
          fetchGaps({ fleetId, horizon: 7 }),
          fetchLocations(fleetId),
        ]);
        if (!live) return;
        setGapsRead(gaps);
        setLocRead(locs);
      } else {
        // neither kind or kind unknown — never fetch /gaps, /demand or /moves (G9-D7).
        setGapsRead({ state: "unavailable", reason: DEPOT_UNAVAILABLE_MESSAGE } as GapsRead);
        setLocRead({ state: "unavailable", reason: DEPOT_UNAVAILABLE_MESSAGE } as LocationsRead);
      }
    }).catch(() => {
      if (!live) return;
      setUtilRead({ state: "unavailable", reason: SOURCE_FAILED_REASON } as UtilizationRead);
      setGapsRead({ state: "unavailable", reason: SOURCE_FAILED_REASON } as GapsRead);
      setLocRead({ state: "unavailable", reason: SOURCE_FAILED_REASON } as LocationsRead);
    });
    return () => {
      live = false;
    };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fleetId]);

  // Agent Activity feed: fetch /actions and extract rebalancing-feature events.
  useEffect(() => {
    if (!fleetId) {
      setActivity(NO_FLEET);
      return;
    }
    let live = true;
    setActivity({ state: "loading" });
    void fetchQueue({ fleetId, features: ["rebalancing"] }).then((response) => {
      if (!live) return;
      if (response.queueState !== "data" && response.queueState !== "empty" && response.queueState !== "agent_never_ran") {
        setActivity({ state: "unavailable", reason: ACTIVITY_UNAVAILABLE_REASON });
        return;
      }
      const agentLabels = new Map(response.agents.map((a) => [a.agentId, a.label]));
      const entries: AgentActivityListEntry[] = response.activity
        .filter((e) => e.feature === "rebalancing")
        .map((e, i) => ({
          // An action's decided event and each of its status events share one actionId,
          // so activityId alone repeats; the entry key adds the event's type, time and
          // position so every entry renders under its own React key.
          id: `${e.type}:${activityId(e)}:${e.at}:${i}`,
          time: isIsoTimestamp(e.at) ? formatWhen(e.at) : "—",
          agent: activityAgent(e, agentLabels),
          message: activityMessage(e),
          tone: "info" as const,
        }));
      setActivity({ state: "data", entries });
    }).catch(() => {
      if (live) setActivity({ state: "unavailable", reason: ACTIVITY_UNAVAILABLE_REASON });
    });
    return () => { live = false; };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fleetId]);

  // Depot detection: fleetKind === "depot" on the utilization response (G9-D7).
  // Works for both data and unavailable states; rental layout only on explicit "rental" signal.
  // Exception: no fleet selected (!fleetId) keeps the rental layout so the tabs are visible.
  const fleetKind = (utilRead as { fleetKind?: string }).fleetKind;
  const isDepot = fleetKind === "depot";
  const isRental = fleetKind === "rental" || !fleetId;

  const utilRows: UtilizationRow[] = useMemo(
    () => (utilRead.state === "data" ? utilRead.rows : []),
    [utilRead],
  );
  const gapsRows: GapsRow[] = useMemo(
    () => (gapsRead.state === "data" ? (gapsRead.rows ?? []) : []),
    [gapsRead],
  );
  const locationItems: LocationItem[] = useMemo(
    () => (locRead.state === "data" ? locRead.locations : []),
    [locRead],
  );

  const tableRows = useMemo(
    () => buildTableRows(locationItems, utilRows, gapsRows),
    [locationItems, utilRows, gapsRows],
  );
  const [tablePage, setTablePage] = useState(1);
  useEffect(() => { setTablePage(1); }, [fleetId]);
  const pagedRows = useMemo(() => {
    const start = (tablePage - 1) * LOCATION_PAGE_SIZE;
    return tableRows.slice(start, start + LOCATION_PAGE_SIZE);
  }, [tableRows, tablePage]);

  const heatmapLocations = useMemo(
    () => buildHeatmapLocations(locationItems, utilRows, gapsRows),
    [locationItems, utilRows, gapsRows],
  );

  /** Rows whose utilizationPct is null — excluded from the bar chart to avoid drawing a false 0. */
  const nullUtilIds = useMemo(
    () =>
      utilRows
        .filter((r) => r.utilizationPct === null)
        .map((r) => (r as Record<string, unknown>).locationId as string),
    [utilRows],
  );
  /** Rows that have a real utilization figure — the only rows fed to the bar chart. */
  const chartRows = useMemo(
    () => utilRows.filter((r) => r.utilizationPct !== null),
    [utilRows],
  );

  /** Location ids whose /locations row has no lat/lng — shown as a note below the map. */
  const unplacedIds = useMemo(
    () =>
      locationItems
        .filter((l) => l.latitude === null || l.longitude === null)
        .map((l) => l.locationId),
    [locationItems],
  );

  const locPanelState = panelState(locRead);
  const chartPanelState = panelState(utilRead);
  const heatmapPanelState = panelState(locRead);

  // W-c2-1: loading branch — no layout decision yet while utilization is in flight.
  // Without this, loading falls through to the neither branch and shows UNEXPECTED_SHAPE_REASON.
  // Must be after all hooks (useMemo/useState/useEffect) to satisfy the Rules of Hooks.
  // S-c3-1: return a kind-neutral loading frame so the page is not blank and a screen reader
  // sees a loading signal. (The layout still unmounts while loading, so the uncontrolled Tabs
  // reopen on their first tab after a fleet change, as since cycle 1's W1 fix.)
  if (utilRead.state === "loading" && fleetId) {
    return (
      <Container>
        <StatusIndicator type="loading">Loading</StatusIndicator>
      </Container>
    );
  }

  // ── Depot view ──────────────────────────────────────────────────────────────
  if (isDepot) {
    // fleetKind === "depot": tab-less depot layout. utilRead may be data or unavailable.
    // G9-D8: label by basis — "Trip utilization (duty hours)"; no rental target wording.
    return (
      <SpaceBetween size="l">
        {/* KPI band: utilization %, Vehicles, In use yesterday (G9-D5). */}
        <div
          style={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: "16px" }}
        >
          <KpiCard
            testId="rebalance-kpi-utilization"
            label="Trip utilization (duty hours)"
            body={utilizationKpi(utilRead, { noTarget: true })}
          />
          <KpiCard testId="rebalance-kpi-total" label="Vehicles" body={vehiclesKpi(locRead)} />
          <KpiCard
            testId="rebalance-kpi-active"
            label="In use yesterday"
            body={utilSummaryKpi(
              utilRead,
              (s) => s.vehiclesOnRentLastDay,
              <Box color="text-body-secondary" fontSize="body-s">
                Vehicles with a trip on the last day
              </Box>,
            )}
          />
        </div>

        {utilRead.state === "data" && (
          <Box
            color="text-body-secondary"
            fontSize="body-s"
            data-testid="rebalance-snapshot-note"
          >
            {utilRead.dataAsOf ? `Data as of ${utilRead.dataAsOf} · ` : ""}
            Fleet: {fleetId || "none selected"}
          </Box>
        )}

        <div data-testid="rebalance-panel-locations" data-panel-state={locPanelState.state}>
          <Container header={<Header variant="h2">Depot Locations</Header>}>
            {locPanelState.state === "loading" && (
              <StatusIndicator type="loading">Loading</StatusIndicator>
            )}
            {locPanelState.state === "unavailable" && (
              <PanelUnavailable reason={locPanelState.reason} />
            )}
            {locPanelState.state === "data" && (
              <Table
                columnDefinitions={[
                  {
                    id: "name",
                    header: "Name",
                    cell: (row: TableRow) => <Box fontWeight="bold">{row.name}</Box>,
                  },
                  {
                    id: "metro",
                    header: "Metro",
                    cell: (row: TableRow) => row.metro ?? "—",
                  },
                  {
                    id: "type",
                    header: "Type",
                    cell: (row: TableRow) => row.locationType ?? "—",
                  },
                  {
                    id: "vehicles",
                    header: "Vehicles",
                    cell: (row: TableRow) =>
                      row.assignedVehicles !== null ? String(row.assignedVehicles) : "—",
                  },
                  {
                    id: "util",
                    header: "Utilization",
                    cell: (row: TableRow) => {
                      if (row.utilizationPct === null) return <span>—</span>;
                      return <span>{row.utilizationPct}%</span>;
                    },
                  },
                ]}
                items={pagedRows}
                variant="embedded"
                pagination={
                  tableRows.length > LOCATION_PAGE_SIZE ? (
                    <Pagination
                      currentPageIndex={tablePage}
                      pagesCount={Math.ceil(tableRows.length / LOCATION_PAGE_SIZE)}
                      onChange={({ detail }) => setTablePage(detail.currentPageIndex)}
                    />
                  ) : undefined
                }
              />
            )}
          </Container>
        </div>

        {/* Where forecast and move tabs would be: the plain sentence (G9-D5). */}
        <Container>
          <Box color="text-body-secondary" data-testid="rebalance-depot-forecast-note">
            {DEPOT_UNAVAILABLE_MESSAGE}
          </Box>
        </Container>

        {/* Depot fleets: no forecast, gaps or move tabs (G9-D5). */}
      </SpaceBetween>
    );
  }

  // ── Neither / unknown kind ──────────────────────────────────────────────────
  // fleetKind is absent or "neither": tab-less layout with the reason (G9-D7).
  // Never fetches /gaps, /demand or /moves.
  if (!isRental) {
    const neitherReason =
      utilRead.state === "unavailable" ? utilRead.reason : UNEXPECTED_SHAPE_REASON;
    return (
      <Container>
        <Box color="text-body-secondary" data-testid="rebalance-neither-note">
          {neitherReason}
        </Box>
      </Container>
    );
  }

  // ── Full rental-fleet view ──────────────────────────────────────────────────
  return (
    <SpaceBetween size="l">
      {/* KPI band first — overlaps the page header like every other FI page */}
      <div
        style={{ display: "grid", gridTemplateColumns: "repeat(6, 1fr)", gap: "16px" }}
      >
        <KpiCard
          testId="rebalance-kpi-utilization"
          label="Fleet Utilization 7 days"
          body={utilizationKpi(utilRead)}
        />
        <KpiCard testId="rebalance-kpi-total" label="Vehicles" body={vehiclesKpi(locRead)} />
        <KpiCard
          testId="rebalance-kpi-active"
          label="On rent yesterday"
          body={utilSummaryKpi(
            utilRead,
            (s) => s.vehiclesOnRentLastDay,
            <Box color="text-body-secondary" fontSize="body-s">
              On rent yesterday
            </Box>,
          )}
        />
        <KpiCard
          testId="rebalance-kpi-idle"
          label="Idle yesterday"
          body={utilSummaryKpi(
            utilRead,
            (s) => s.vehiclesIdleLastDay,
            <StatusIndicator type="warning">Not generating revenue</StatusIndicator>,
          )}
        />
        <KpiCard
          testId="rebalance-kpi-surplus"
          label="Surplus Locations"
          body={gapsSummaryKpi(
            gapsRead,
            (s) => s.surplusLocations,
            <StatusIndicator type="info">Move vehicles out</StatusIndicator>,
          )}
        />
        <KpiCard
          testId="rebalance-kpi-deficit"
          label="Deficit Locations next 7 days"
          body={gapsSummaryKpi(
            gapsRead,
            (s) => s.deficitLocations,
            <StatusIndicator type="error">Need vehicles</StatusIndicator>,
          )}
        />
      </div>

      <Box
        color="text-body-secondary"
        fontSize="body-s"
        data-testid="rebalance-snapshot-note"
      >
        {utilRead.state === "data" && utilRead.dataAsOf
          ? `Data as of ${utilRead.dataAsOf} · `
          : ""}
        Fleet: {fleetId || "none selected"}
      </Box>

      <div data-testid="rebalance-panel-utilization" data-panel-state={chartPanelState.state}>
        <Container header={<Header variant="h2">Utilization by Location</Header>}>
          {chartPanelState.state === "loading" && (
            <StatusIndicator type="loading">Loading</StatusIndicator>
          )}
          {chartPanelState.state === "unavailable" && (
            <PanelUnavailable reason={chartPanelState.reason} />
          )}
          {chartPanelState.state === "data" && (
            <>
            <BarChart
              series={[
                {
                  title: "Utilization %",
                  type: "bar",
                  data: chartRows.map((r) => ({
                    x: (r as Record<string, unknown>).locationId as string,
                    y: r.utilizationPct as number,
                  })),
                  color: "#0972d3",
                },
              ]}
              xDomain={chartRows.map(
                (r) => (r as Record<string, unknown>).locationId as string,
              )}
              yDomain={[0, 100]}
              xTitle="Location"
              yTitle="Utilization %"
              height={280}
              hideFilter
              i18nStrings={chartI18n}
              additionalFilters={
                <Box color="text-body-secondary" fontSize="body-s">
                  Target: 80–90% · Below 70% = surplus · Above 90% = deficit
                </Box>
              }
            />
            {nullUtilIds.length > 0 && (
              <Box
                color="text-body-secondary"
                fontSize="body-s"
                margin={{ top: "xs" }}
                data-testid="rebalance-chart-null-note"
              >
                Not in chart, no available hours:{" "}
                {nullUtilIds.join(", ")}.
              </Box>
            )}
          </>
          )}
        </Container>
      </div>

      <div data-testid="rebalance-panel-locations" data-panel-state={locPanelState.state}>
        <Container header={<Header variant="h2">Location Status</Header>}>
          {locPanelState.state === "loading" && (
            <StatusIndicator type="loading">Loading</StatusIndicator>
          )}
          {locPanelState.state === "unavailable" && (
            <PanelUnavailable reason={locPanelState.reason} />
          )}
          {locPanelState.state === "data" && (
            <>
              <Table
                columnDefinitions={[
                  {
                    id: "name",
                    header: "Name",
                    cell: (row: TableRow) => <Box fontWeight="bold">{row.name}</Box>,
                  },
                  {
                    id: "metro",
                    header: "Metro",
                    cell: (row: TableRow) => row.metro ?? "—",
                  },
                  {
                    id: "type",
                    header: "Type",
                    cell: (row: TableRow) => row.locationType ?? "—",
                  },
                  {
                    id: "vehicles",
                    header: "Vehicles",
                    cell: (row: TableRow) =>
                      row.assignedVehicles !== null ? String(row.assignedVehicles) : "—",
                  },
                  {
                    id: "available",
                    header: "Available hrs",
                    cell: (row: TableRow) =>
                      row.availableHours !== null ? String(row.availableHours) : "—",
                  },
                  {
                    id: "util",
                    header: "Utilization",
                    cell: (row: TableRow) => {
                      if (row.utilizationPct === null) return <span>—</span>;
                      const type: "success" | "warning" | "error" =
                        row.gapStatus === "deficit"
                          ? "error"
                          : row.gapStatus === "surplus"
                            ? "warning"
                            : "success";
                      return (
                        <StatusIndicator type={type}>
                          {row.utilizationPct}%
                        </StatusIndicator>
                      );
                    },
                  },
                  {
                    id: "forecast",
                    header: "7-day forecast hrs",
                    cell: (row: TableRow) =>
                      row.forecastHours !== null ? String(row.forecastHours) : "—",
                  },
                  {
                    id: "gap",
                    header: "Gap",
                    cell: (row: TableRow) => {
                      if (!row.gapStatus) return <span>—</span>;
                      if (row.gapStatus === "deficit" && row.vehiclesShort !== null)
                        return (
                          <span style={{ color: "#d91515" }}>
                            {row.vehiclesShort} short
                          </span>
                        );
                      if (row.gapStatus === "surplus" && row.vehiclesSpare !== null)
                        return (
                          <span style={{ color: "#0972d3" }}>
                            +{row.vehiclesSpare} spare
                          </span>
                        );
                      return <span>{row.gapStatus}</span>;
                    },
                  },
                ]}
                items={pagedRows}
                variant="embedded"
                pagination={
                  tableRows.length > LOCATION_PAGE_SIZE ? (
                    <Pagination
                      currentPageIndex={tablePage}
                      pagesCount={Math.ceil(tableRows.length / LOCATION_PAGE_SIZE)}
                      onChange={({ detail }) => setTablePage(detail.currentPageIndex)}
                    />
                  ) : undefined
                }
              />
            </>
          )}
        </Container>
      </div>

      <Tabs
        tabs={[
          {
            label: "Supply-Demand Map",
            id: "heatmap",
            content: (
              <div
                data-testid="rebalance-panel-heatmap"
                data-panel-state={heatmapPanelState.state}
              >
                {heatmapPanelState.state === "loading" && (
                  <Container header={<Header variant="h2">Fleet Map</Header>}>
                    <StatusIndicator type="loading">Loading</StatusIndicator>
                  </Container>
                )}
                {heatmapPanelState.state === "unavailable" && (
                  <Container header={<Header variant="h2">Fleet Map</Header>}>
                    <PanelUnavailable reason={heatmapPanelState.reason} />
                  </Container>
                )}
                {heatmapPanelState.state === "data" && (
                  <>
                    <UtilizationHeatmap locations={heatmapLocations} />
                    {unplacedIds.length > 0 && (
                      <Box
                        color="text-body-secondary"
                        fontSize="body-s"
                        margin={{ top: "xs" }}
                        data-testid="rebalance-map-unplaced"
                      >
                        Not on the map, no known position:{" "}
                        {unplacedIds.join(", ")}.
                      </Box>
                    )}
                  </>
                )}
              </div>
            ),
          },
          {
            label: "Demand Forecast",
            id: "demand",
            content: <DemandForecastTab fleetId={fleetId} />,
          },
          {
            label: "Rebalance Actions",
            id: "actions",
            content: <RebalanceActionQueue />,
          },
          {
            label: "Vehicle Availability",
            id: "availability",
            content: <VehicleAvailability fleetId={fleetId} />,
          },
          {
            label: "Agent Activity",
            id: "agent",
            content: (
              <Container header={<Header variant="h2">Agent Activity</Header>}>
                <div data-testid="rebalance-panel-agent-activity" data-panel-state={activity.state}>
                  {activity.state === "loading" && <StatusIndicator type="loading">Loading</StatusIndicator>}
                  {activity.state === "unavailable" && <PanelUnavailable reason={activity.reason} />}
                  {activity.state === "data" && (
                    <AgentActivityList
                      entries={activity.entries}
                      onOpen={(href) => navigate(href)}
                    />
                  )}
                </div>
              </Container>
            ),
          },
          {
            label: "Rebalance History",
            id: "history",
            content: <RebalanceHistoryTab fleetId={fleetId} locationItems={locationItems} />,
          },
        ]}
      />
    </SpaceBetween>
  );
};

export default FleetRebalancingDashboard;
