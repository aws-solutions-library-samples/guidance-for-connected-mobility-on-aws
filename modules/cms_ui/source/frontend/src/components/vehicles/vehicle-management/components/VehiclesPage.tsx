// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { useState } from "react";
import { Box, Container, Flashbar, Grid, Header, SpaceBetween } from "@cloudscape-design/components";
import VehiclesTable from "./vehicles-table";
import VehicleMapView from "./VehicleMapView";
import type { VehicleListSummary } from "../vehicleListSummary";

/** "—" for a figure the API couldn't supply; never a guessed 0. */
const fmt = (n: number | null | undefined) => (typeof n === "number" ? String(n) : "—");

export function VehiclesPage({
  vehicles,
  totalVehicleCount,
  summary,
  selectedItems,
  setSelectedItems,
  onDeleteInit,
  notifications,
  isLoading,
  error,
  currentPage,
  pageSize,
  paginationInfo,
  onPageChange,
  onPageSizeChange,
  onFleetFilterChange,
  searchText,
  onSearchChange,
  sortBy,
  sortOrder,
  onSortChange,
  onRetry,
  viewMode = 'table',
}: any) {
  // Both counts come from the API over every vehicle matching the filters.
  // Counting the loaded rows here showed "Connected 0" whenever the connected
  // vehicle was on another page. issues/2026-10-01-cms-ig-capture-defects/
  const fleetSummary = summary as VehicleListSummary | null | undefined;
  const connectedCount = fleetSummary?.connected ?? null;
  const needsServiceCount = fleetSummary?.needsService ?? null;
  const needsServiceUnknown = fleetSummary?.needsServiceUnknown ?? null;
  const avgMileage = fleetSummary?.avgMileage ?? null;
  const avgMileageCount = fleetSummary?.avgMileageCount ?? null;
  const avgMileageAsOf = fleetSummary?.avgMileageAsOf ?? null;

  // S5: source filter state — survives sort/pagination changes (C7)
  const [sourceFilter, setSourceFilter] = useState<'cms' | 'oem1' | null>(null);

  return (
    <SpaceBetween size="l">
      {notifications.length > 0 && <Flashbar items={notifications} stackItems={true} />}

      <Grid gridDefinition={[{ colspan: 3 }, { colspan: 3 }, { colspan: 3 }, { colspan: 3 }]}>
        <Container header={<Header variant="h2">Total Vehicles</Header>}>
          <Box variant="h1" color="text-status-info" tagOverride="div" data-testid="kpi-total">{error ? "—" : totalVehicleCount}</Box>
          <div><Box variant="small" color="text-body-secondary">Registered in fleet</Box></div>
        </Container>
        <Container header={<Header variant="h2">Connected</Header>}>
          <Box variant="h1" color="text-status-success" data-testid="kpi-connected" tagOverride="div">{fmt(connectedCount)}</Box>
          <div><Box variant="small" color="text-body-secondary">Live device connection</Box></div>
          <div><Box variant="small" color="text-status-info">{!error && connectedCount !== null && totalVehicleCount > 0 ? `${Math.round(connectedCount / totalVehicleCount * 100)}% of fleet` : "—"}</Box></div>
        </Container>
        <Container header={<Header variant="h2">Needs Service</Header>}>
          <Box variant="h1" tagOverride="div" color="text-status-warning" data-testid="kpi-needs-service">{fmt(needsServiceCount)}</Box>
          <div><Box variant="small" color="text-body-secondary">Open service items or alerts</Box></div>
          {needsServiceUnknown !== null && (
            <div><Box variant="small" color="text-body-secondary" data-testid="kpi-needs-service-unknown">{needsServiceUnknown} unknown</Box></div>
          )}
        </Container>
        <Container header={<Header variant="h2">Avg. Mileage</Header>}>
          {avgMileage !== null ? (
            <Box variant="h1" tagOverride="div" color="text-status-info" data-testid="kpi-avg-mileage">{avgMileage.toLocaleString()}</Box>
          ) : fleetSummary == null ? (
            <Box variant="h1" tagOverride="div" color="text-body-secondary" data-testid="kpi-avg-mileage-no-reading">—</Box>
          ) : avgMileageCount === 0 ? (
            <Box variant="h1" tagOverride="div" color="text-body-secondary" data-testid="kpi-avg-mileage-no-reading">No reading yet</Box>
          ) : (
            <Box variant="h1" tagOverride="div" color="text-body-secondary" data-testid="kpi-avg-mileage-no-reading">Couldn&apos;t load</Box>
          )}
          <div><Box variant="small" color="text-body-secondary">Miles across fleet</Box></div>
          {avgMileage !== null && avgMileageAsOf !== null && (
            <div><Box variant="small" color="text-body-secondary" data-testid="kpi-avg-mileage-as-of">as of {avgMileageAsOf}</Box></div>
          )}
        </Container>
      </Grid>

      {viewMode === 'map' ? (
        <Container>
          <VehicleMapView />
        </Container>
      ) : (
        <Container>
          <VehiclesTable
            vehicles={vehicles}
            totalVehicleCount={totalVehicleCount}
            selectedItems={selectedItems}
            onSelectionChange={(event: any) =>
              setSelectedItems(event.detail.selectedItems)
            }
            onDelete={onDeleteInit}
            isLoading={isLoading}
            error={error}
            currentPage={currentPage}
            pageSize={pageSize}
            paginationInfo={paginationInfo}
            onPageChange={onPageChange}
            onPageSizeChange={onPageSizeChange}
            onFleetFilterChange={onFleetFilterChange}
            searchText={searchText}
            onSearchChange={onSearchChange}
            sortBy={sortBy}
            sortOrder={sortOrder}
            onSortChange={onSortChange}
            onRetry={onRetry}
            sourceFilter={sourceFilter}
            onSourceFilterChange={setSourceFilter}
          />
        </Container>
      )}
    </SpaceBetween>
  );
}
