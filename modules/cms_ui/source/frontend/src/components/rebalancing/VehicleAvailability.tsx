// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Vehicle Availability tab for the Fleet Rebalancing dashboard (spec G7E-D9, D11).
//
// Reads /utilization?dimension=vehicle via rebalanceSource.fetchUtilization.
// Shows idle vehicles per location (rows with idleLastDay truthy).
// Unavailable is never rendered as a number (spec D11).
// No buttons or links — only <Pagination onChange>.

import React, { useEffect, useMemo, useState } from "react";
import {
  Box,
  Container,
  Header,
  Pagination,
  StatusIndicator,
  Table,
} from "@cloudscape-design/components";
import { fetchUtilization, type UtilizationRead, type UtilizationRow } from "./rebalanceSource";
import { PanelUnavailable } from "../tco/PanelUnavailable";

// ── Constants ──────────────────────────────────────────────────────────────────

const PAGE_SIZE = 25;

const NO_FLEET_REASON = "Select a fleet to view vehicle availability.";

// ── Row type (vehicle dimension extends UtilizationRow) ────────────────────────

interface VehicleRow extends UtilizationRow {
  vin: string | null;
  vehicleId: string | null;
  locationId: string | null;
  idleLastDay: boolean | number | null;
}

// ── Loading sentinel ────────────────────────────────────────────────────────────

const LOADING = { state: "loading" as const };
type Loading = typeof LOADING;

// ── Component ──────────────────────────────────────────────────────────────────

export interface VehicleAvailabilityProps {
  /** Fleet to fetch data for. Empty string → show "Select a fleet" message. */
  fleetId?: string;
}

const VehicleAvailability: React.FC<VehicleAvailabilityProps> = ({ fleetId = "" }) => {
  const [read, setRead] = useState<UtilizationRead | Loading>(LOADING);
  const [page, setPage] = useState(1);

  useEffect(() => {
    if (!fleetId) {
      setRead({ state: "unavailable", reason: NO_FLEET_REASON });
      return;
    }
    let live = true;
    setRead(LOADING);
    void fetchUtilization({ fleetId, dimension: "vehicle" }).then((r) => {
      if (live) setRead(r);
    });
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fleetId]);

  useEffect(() => {
    setPage(1);
  }, [fleetId]);

  // Idle vehicles: dimension=vehicle rows where idleLastDay is truthy.
  const idleRows: VehicleRow[] = useMemo(() => {
    if (read.state !== "data") return [];
    return (read.rows as VehicleRow[]).filter((r) => r.idleLastDay);
  }, [read]);

  const pagedRows = useMemo(() => {
    const start = (page - 1) * PAGE_SIZE;
    return idleRows.slice(start, start + PAGE_SIZE);
  }, [idleRows, page]);

  return (
    <div data-testid="rebalance-panel-availability">
      <Container
        header={
          <Header
            variant="h2"
            description="Idle vehicles that could be moved to another location."
          >
            Vehicle Availability
          </Header>
        }
      >
        {read.state === "loading" && (
          <StatusIndicator type="loading">Loading</StatusIndicator>
        )}
        {read.state === "unavailable" && <PanelUnavailable reason={read.reason} />}
        {read.state === "data" && idleRows.length === 0 && (
          <Box color="text-body-secondary" padding={{ vertical: "s" }}>
            No idle vehicles.
          </Box>
        )}
        {read.state === "data" && idleRows.length > 0 && (
          <Table
            // Inline, as in the tco tables: the no-fabricated-records guard reads a
            // top-level `const X = [ {` as a hardcoded record array.
            columnDefinitions={[
              {
                id: "vehicle",
                header: "Vehicle",
                cell: (r: VehicleRow) => r.vehicleId ?? r.vin ?? "—",
              },
              {
                id: "location",
                header: "Location",
                cell: (r: VehicleRow) =>
                  typeof r.locationId === "string" && r.locationId ? r.locationId : "—",
              },
              {
                id: "availableHours",
                header: "Available Hrs",
                cell: (r: VehicleRow) => (r.availableHours !== null ? String(r.availableHours) : "—"),
              },
            ]}
            items={pagedRows}
            variant="embedded"
            pagination={
              idleRows.length > PAGE_SIZE ? (
                <Pagination
                  currentPageIndex={page}
                  pagesCount={Math.ceil(idleRows.length / PAGE_SIZE)}
                  onChange={({ detail }) => setPage(detail.currentPageIndex)}
                />
              ) : undefined
            }
          />
        )}
      </Container>
    </div>
  );
};

export default VehicleAvailability;
