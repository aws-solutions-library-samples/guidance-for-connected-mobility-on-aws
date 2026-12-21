// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Demand Forecast tab for the Fleet Rebalancing dashboard (spec G7E-D9, D6, D11).
//
// Reads /demand?fleetId&days via rebalanceSource.fetchDemand.
// Method string is shown verbatim (spec D6).
// MAPE is displayed as a percent: 0.12 → "12.0%" (spec D9).
// Unavailable is never rendered as a number (spec D11).
// No buttons or links — the days selector uses <Select onChange> only.

import React, { useEffect, useMemo, useState } from "react";
import {
  Box,
  Container,
  Header,
  Pagination,
  Select,
  SpaceBetween,
  StatusIndicator,
  Table,
} from "@cloudscape-design/components";
import { fetchDemand, type DemandRead, type DemandRow } from "./rebalanceSource";
import { PanelUnavailable } from "../tco/PanelUnavailable";

// ── Constants ──────────────────────────────────────────────────────────────────

const PAGE_SIZE = 25;

const DAYS_OPTIONS: ReadonlyArray<{ value: string; label: string }> = [
  { value: "7", label: "7 days" },
  { value: "30", label: "30 days" },
];

const NO_FLEET_REASON = "Select a fleet to view demand forecast.";

// ── Column helpers ─────────────────────────────────────────────────────────────

/** Format MAPE as a percent: 0.12 → "12.0%". Null → "—". */
function fmtMape(mape28d: number | null): string {
  if (mape28d === null) return "—";
  return `${(mape28d * 100).toFixed(1)}%`;
}

// ── Column definitions (stable reference; no closures) ─────────────────────────

const COLUMN_DEFS = [
  {
    id: "location",
    header: "Location",
    cell: (r: DemandRow) => r.locationName ?? r.locationId ?? "—",
  },
  {
    id: "forecastDate",
    header: "Forecast Date",
    cell: (r: DemandRow) => r.forecastDate ?? "—",
  },
  {
    id: "forecastHours",
    header: "Forecast Hrs",
    cell: (r: DemandRow) => (r.forecastHours !== null ? String(r.forecastHours) : "—"),
  },
  {
    id: "pickupHours",
    header: "Pickup Hrs",
    cell: (r: DemandRow) => (r.pickupHours !== null ? String(r.pickupHours) : "—"),
  },
  {
    id: "method",
    header: "Method",
    // Verbatim from the source — never translated or shortened (spec D6).
    cell: (r: DemandRow) => r.method ?? "—",
  },
  {
    id: "mape",
    header: "MAPE",
    cell: (r: DemandRow) => fmtMape(r.mape28d),
  },
];

// ── Loading sentinel ────────────────────────────────────────────────────────────

const LOADING = { state: "loading" as const };
type Loading = typeof LOADING;

// ── Component ──────────────────────────────────────────────────────────────────

export interface DemandForecastTabProps {
  fleetId: string;
}

const DemandForecastTab: React.FC<DemandForecastTabProps> = ({ fleetId }) => {
  const [days, setDays] = useState<7 | 30>(7);
  const [read, setRead] = useState<DemandRead | Loading>(LOADING);
  const [page, setPage] = useState(1);

  // Fetch on fleet or horizon change.
  useEffect(() => {
    if (!fleetId) {
      setRead({ state: "unavailable", reason: NO_FLEET_REASON });
      return;
    }
    let live = true;
    setRead(LOADING);
    void fetchDemand({ fleetId, days }).then((r) => {
      if (live) setRead(r);
    });
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fleetId, days]);

  // Reset page when fleet or horizon changes.
  useEffect(() => {
    setPage(1);
  }, [fleetId, days]);

  const rows: DemandRow[] = read.state === "data" ? read.rows : [];

  const pagedRows = useMemo(() => {
    const start = (page - 1) * PAGE_SIZE;
    return rows.slice(start, start + PAGE_SIZE);
  }, [rows, page]);

  const selectedOption = days === 30 ? DAYS_OPTIONS[1] : DAYS_OPTIONS[0];

  return (
    <div data-testid="rebalance-panel-demand">
      <Container
        header={
          <Header
            variant="h2"
            actions={
              <Select
                selectedOption={selectedOption}
                onChange={({ detail }) => {
                  setDays(detail.selectedOption.value === "30" ? 30 : 7);
                }}
                options={DAYS_OPTIONS as Array<{ value: string; label: string }>}
                ariaLabel="Forecast horizon"
              />
            }
          >
            Demand Forecast
          </Header>
        }
      >
        {read.state === "loading" && (
          <StatusIndicator type="loading">Loading</StatusIndicator>
        )}
        {read.state === "unavailable" && <PanelUnavailable reason={read.reason} />}
        {read.state === "data" && rows.length === 0 && (
          <Box color="text-body-secondary" padding={{ vertical: "s" }}>
            No demand forecast rows.
          </Box>
        )}
        {read.state === "data" && rows.length > 0 && (
          <SpaceBetween size="xs">
            {read.runDate && (
              <Box color="text-body-secondary" fontSize="body-s" data-testid="demand-run-date">
                Run date: {read.runDate}
              </Box>
            )}
            <Table
              columnDefinitions={COLUMN_DEFS}
              items={pagedRows}
              variant="embedded"
              pagination={
                rows.length > PAGE_SIZE ? (
                  <Pagination
                    currentPageIndex={page}
                    pagesCount={Math.ceil(rows.length / PAGE_SIZE)}
                    onChange={({ detail }) => setPage(detail.currentPageIndex)}
                  />
                ) : undefined
              }
            />
          </SpaceBetween>
        )}
      </Container>
    </div>
  );
};

export default DemandForecastTab;
