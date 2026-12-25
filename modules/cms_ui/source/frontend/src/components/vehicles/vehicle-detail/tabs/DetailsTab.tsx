// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Details tab: the vehicle information grid, OEM1 enrollment, the Connected
// Services card and data-collection campaigns (spec
// 2026-09-30-cms-vehicle-detail-ia D3; PRD tab 6). Connection and last-seen are
// not repeated here: the header's status line owns them (D4).

import React from 'react';
import type { VehicleCapabilities } from '../vehicleCapabilities';
import {
  Alert,
  Badge,
  Box,
  ColumnLayout,
  Container,
  Header,
  Popover,
  SpaceBetween,
  StatusIndicator,
} from '@cloudscape-design/components';
import type { VehicleItem } from '@/types/fleet-types';
import { CLOUD_DATA_SOURCES, ONBOARD_DATA_SOURCES } from '@/types/fleet-types';
import { ClassificationBadge } from '@/components/vehicles/shared/classification-badge';
import { VehicleStatusBadge } from '../EnrollmentStatusSection';
import VehicleCampaignsTable from '../VehicleCampaignsTable';
import OEM1EnrollmentPanel from '../OEM1EnrollmentPanel';
// Connected Services card (spec 2026-09-10-cms-connected-services-consumer, D5).
// Calls CMS's proxy routes only, never the producer's API from the browser.
import ConnectedServicesCard from '../ConnectedServicesCard';
// Carmaker's connectivity platform (spec 2026-10-26-fleet-connectivity-panel D5).
// Hidden when the stage has no platform configured, when the vehicle is not a
// fleet car on the platform, or when the caller may not see this vehicle.
import ConnectivityPanelSection from '../ConnectivityPanelSection';
import { formatSnapshotDate, isEv, isOnboard, snapshotValueDisplay, type VehicleMetadata } from '../vehicleDetailTypes';
import { onFwePath, showTelemetryPill } from '../vehicleStatus';
import { floorOdometer, formatMiles, toNumber } from '../../../../utils/units';
// The Location section (issue 2026-10-21-vehicle-page-location-block): the vehicle's
// assigned rebalancing location and its move history, moved here from above the tabs.
import VehicleLocationAndMoves from '../../../rebalancing/VehicleLocationAndMoves';
import type { LocationsRead } from '../../../rebalancing/rebalanceSource';

export interface DetailsTabProps {
  vehicleId: string;
  vehicle: VehicleMetadata;
  isOEM1: boolean;
  canRefreshOEM1: boolean;
  /** platform-admin, or fleet-operator on this vehicle's fleet. */
  canWrite: boolean;
  /** The page's one /fleet-intelligence/locations read for this fleet; null while loading. */
  locations: LocationsRead | null;
  /** What the page may show and offer (vehicleCapabilities); the page always passes it. */
  capabilities?: VehicleCapabilities;
}

// Copy for the campaign states (spec 2026-09-01-cms-campaign-follows-enrollment
// § D4). The attention row in the header carries a short pill; the full
// explanation sits here, next to the campaigns it is about. Copy names UI
// actions only, never an operator script or a REST path.
export const CAMPAIGN_MISSING_TEXT =
  'This vehicle has no active data collection campaign (one whose expiry time has passed doesn\'t count), so no telemetry will be recorded and trip simulations will not run. Attach a campaign below to start collecting.';
export const CAMPAIGN_UNKNOWN_TEXT =
  'The campaign status for this vehicle could not be checked just now. Telemetry may be unaffected. Check the campaigns below to confirm.';

const DetailsTab: React.FC<DetailsTabProps> = ({ vehicleId, vehicle, isOEM1, canRefreshOEM1, canWrite, locations, capabilities }) => {
  const onboard = isOnboard(vehicle);
  const fuelLabel = isEv(vehicle.fuelType) ? 'Battery' : 'Fuel';
  const fleetMismatch = vehicle.classificationWarnings?.find((w) => w.code === 'fleet_disagreement');

  return (
    <SpaceBetween size="l">
      <Container header={<Header variant="h2">Vehicle Information</Header>}>
        <ColumnLayout columns={4} variant="text-grid">
          <div>
            <Box variant="awsui-key-label">VIN</Box>
            <div>{vehicle.vin || vehicleId}</div>
          </div>
          <div>
            <Box variant="awsui-key-label">Make & Model</Box>
            <div>{vehicle.make} {vehicle.model} ({vehicle.year})</div>
          </div>
          <div>
            <Box variant="awsui-key-label">License Plate</Box>
            <div>{vehicle.licensePlate || 'N/A'}</div>
          </div>
          <div>
            <Box variant="awsui-key-label">Color</Box>
            <div>{vehicle.color || 'N/A'}</div>
          </div>
          <div>
            <Box variant="awsui-key-label">Vehicle Type</Box>
            <div>{vehicle.vehicleType || 'N/A'}</div>
          </div>
          <div>
            <Box variant="awsui-key-label">Source</Box>
            <SpaceBetween direction="horizontal" size="xs">
              {/* spec 2026-08-29-cms-vehicle-classification § D7: ClassificationBadge
                  is authoritative — reads the backend field, never re-derives. */}
              <span data-testid="classification-badge-wrapper">
                <ClassificationBadge classification={vehicle.classification} />
              </span>
              {fleetMismatch && (
                <Popover dismissButton={false} position="top" size="medium" content={fleetMismatch.message ?? ''}>
                  <span data-testid="fleet-mismatch-badge-wrapper">
                    <Badge color="severity-medium">Fleet mismatch</Badge>
                  </span>
                </Popover>
              )}
            </SpaceBetween>
          </div>
          <div>
            <Box variant="awsui-key-label">Fleet</Box>
            <div>{vehicle.fleetName || 'Unassigned'}</div>
          </div>
          <div>
            {/* Connection type: the fleet's expected data-source type on this vehicle record.
                §D5: "appears only as 'Connection type' in Details". DataSourceBadge removed (G6.1a).
                W3: legacy 'cloud-oem1' / 'onboard-fwe' handled via shared constants (fleet-types.ts). */}
            <Box variant="awsui-key-label">Connection type</Box>
            <div data-testid="connection-type">{
              ONBOARD_DATA_SOURCES.has(vehicle.dataSource ?? '') ? 'Onboard device'
              : CLOUD_DATA_SOURCES.has(vehicle.dataSource ?? '') ? 'Carmaker cloud feed'
              : vehicle.dataSource === 'cs-meridian' ? 'Connected Services'
              : vehicle.dataSource ?? '—'
            }</div>
          </div>
          {vehicle.defaultVehicleModelId && (
            <div>
              <Box variant="awsui-key-label">Vehicle Model</Box>
              <div style={{ fontFamily: 'monospace' }}>{vehicle.defaultVehicleModelId}</div>
            </div>
          )}
          <div>
            <Box variant="awsui-key-label">Driver Assigned</Box>
            <div>{vehicle.currentDriverName || vehicle.driverAssigned || 'Unassigned'}</div>
          </div>
          <SpaceBetween direction="vertical" size="xs">
            <Box variant="awsui-key-label">Enrollment Status</Box>
            {(() => {
              // OEM1: enrolledAt present means enrolled; status drives active/inactive.
              if (isOEM1) {
                if (!vehicle.enrolledAt) return <Badge color="grey">Not enrolled</Badge>;
                if (vehicle.status === 'Connected' || vehicle.status === 'Active') return <Badge color="green">Enrolled</Badge>;
                return <Badge color="blue">Enrolled</Badge>;
              }
              return (
                <Badge
                  color={
                    vehicle.enrollmentStatus === 'ACTIVE' ? 'green'
                      : vehicle.enrollmentStatus === 'ENROLLED' || vehicle.enrollmentStatus === 'PENDING_ACTIVATION' ? 'blue'
                        : vehicle.enrollmentStatus === 'INACTIVE' ? 'red' : 'grey'
                  }
                >
                  {vehicle.enrollmentStatus || 'NOT_ENROLLED'}
                </Badge>
              );
            })()}
          </SpaceBetween>
          {isOEM1 ? (
            <StatusIndicator type="success">Enrolled</StatusIndicator>
          ) : (
            <VehicleStatusBadge vehicleStatus={vehicle.vehicleStatus || vehicle.status || 'UNKNOWN'} />
          )}
          <div>
            <Box variant="awsui-key-label">{fuelLabel}</Box>
            {/* OEM1 follows same rule: 0 is a real reading (W5). Electric uses dated snapshot;
                non-electric uses top-level fuelLevel (undated — decisions ~17:15Z C1). */}
            <div>{(() => {
              const d = isEv(vehicle.fuelType)
                ? snapshotValueDisplay(vehicle.snapshotStatus, vehicle.values?.batteryCharge, vehicle.fuelLevel)
                : snapshotValueDisplay(null, null, vehicle.fuelLevel);
              if (d.kind === 'error') return "Couldn't load";
              if (d.kind === 'no-reading') return 'No reading yet';
              const pct = `${Math.round(d.num * 10) / 10}%`;
              const dateStr = d.asOf ? `as of ${formatSnapshotDate(d.asOf)}` : 'date not recorded';
              return <>{pct} <span style={{ fontSize: '11px', color: '#656871' }}>· {dateStr}</span></>;
            })()}</div>
          </div>
          <div>
            <Box variant="awsui-key-label">Odometer</Box>
            {/* calculatedOdometer dropped from chain (§ S1). */}
            <div>{(() => {
              const d = snapshotValueDisplay(vehicle.snapshotStatus, vehicle.values?.odometer, vehicle.odometer);
              if (d.kind === 'error') return "Couldn't load";
              if (d.kind === 'no-reading') return 'No reading yet';
              const floored = floorOdometer(d.num);
              const val = floored != null ? formatMiles(floored) : 'No reading yet';
              const dateStr = d.asOf ? `as of ${formatSnapshotDate(d.asOf)}` : 'date not recorded';
              return <>{val} <span style={{ fontSize: '11px', color: '#656871' }}>· {dateStr}</span></>;
            })()}</div>
          </div>
        </ColumnLayout>
      </Container>

      {/* Needs the fleet (locations and moves are per fleet) and the VIN (the move
          history is filtered by it; without one /moves would list the whole fleet's). */}
      {vehicle.fleetId && vehicle.vin && (
        <VehicleLocationAndMoves
          fleetId={vehicle.fleetId}
          vin={vehicle.vin}
          locationId={vehicle.locationId}
          locations={locations}
          showMoveHistory={capabilities?.showMoveHistory}
        />
      )}

      {/* Spec 2026-10-26-fleet-connectivity-panel: self-hides when the stage
          has no platform configured, when the vehicle is not a fleet car on
          the platform, or when the caller may not see this vehicle. It shows
          the platform's session state only for Live / Live, off duty cars;
          without capabilities it is told History only
          (issues/2026-10-28-connectivity-panel-history-only-state). */}
      <ConnectivityPanelSection vehicleId={vehicleId} liveState={capabilities?.liveState ?? 'history-only'} />

      {isOEM1 && (
        <OEM1EnrollmentPanel
          vehicle={vehicle as unknown as VehicleItem & { [k: string]: unknown }}
          vin={vehicle.vin || vehicleId}
          canRefresh={canRefreshOEM1}
        />
      )}

      {/* Offboard vehicles get the full card. Every other vehicle gets
          `staleEnrollmentOnly`, which renders nothing unless the VIN is still in
          CMS's subscription scope, and then offers only Unenroll
          (issues/2026-09-30-cs-feed-rejected-onboard-vehicle-in-scope/). The
          card gates Enroll/Unenroll itself on `canMutateEnrollment`. */}
      <ConnectedServicesCard
        vin={vehicle.vin}
        fleetId={vehicle.fleetId ?? null}
        mode={vehicle.classification === 'offboard' ? 'full' : 'staleEnrollmentOnly'}
      />

      {/* Data-collection campaigns: onboard vehicles only, since offboard
          (cloud-telemetry) vehicles do not use FleetWise campaigns. */}
      {onboard && (
        <SpaceBetween size="m">
          {showTelemetryPill({
            hasCertificate: vehicle.hasCertificate,
            liveTierMode: vehicle.liveTier?.mode,
            onboardLastMsgSource: vehicle.onboardLastMsgSource,
            hasCampaign: vehicle.hasCampaign,
          }) && (
            <Alert type="warning" data-testid="campaign-missing-alert" header="Telemetry is not being collected">
              {CAMPAIGN_MISSING_TEXT}
            </Alert>
          )}
          {vehicle.hasCampaign === null && onFwePath({
            hasCertificate: vehicle.hasCertificate,
            liveTierMode: vehicle.liveTier?.mode,
            onboardLastMsgSource: vehicle.onboardLastMsgSource,
          }) && (
            <Alert type="info" data-testid="campaign-unknown-alert" header="Couldn't verify telemetry campaign">
              {CAMPAIGN_UNKNOWN_TEXT}
            </Alert>
          )}
          <VehicleCampaignsTable vehicleId={vehicle.vin || ''} canWrite={canWrite} />
        </SpaceBetween>
      )}
    </SpaceBetween>
  );
};

export default DetailsTab;
