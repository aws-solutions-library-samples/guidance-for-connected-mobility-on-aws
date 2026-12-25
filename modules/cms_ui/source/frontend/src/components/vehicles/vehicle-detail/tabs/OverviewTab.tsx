// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Overview tab: KPI snapshot, location, health, tires, last trip and recent
// activity (spec 2026-09-30-cms-vehicle-detail-ia D3). The 17-field information
// grid moved to Details; connection and last-seen moved to the header's single
// status line.

import React from 'react';
import type { VehicleCapabilities } from '../vehicleCapabilities';
import {
  Badge,
  Box,
  ColumnLayout,
  Container,
  Header,
  SpaceBetween,
  Spinner,
  Table,
} from '@cloudscape-design/components';
import type { SnapshotTires } from '../vehicleDetailTypes';
import { TripMap } from '../../trip-detail/TripMap';
import TirePressureWidget from '../TirePressureWidget';
import VehicleHealthScoreWidget from '../VehicleHealthScoreWidget';
import VehicleFindingsSection from './VehicleFindings';
import type {
  LatestTelemetry,
  MaintenanceAlert,
  RecallLookup,
  SafetyEvent,
  Trip,
  VehicleMetadata,
} from '../vehicleDetailTypes';
import { formatSnapshotDate, isEv, snapshotValueDisplay } from '../vehicleDetailTypes';
import type { VehicleStatus } from '../vehicleStatus';
import { floorOdometer, formatDistanceKm, formatMiles, psiToKpa, toNumber } from '../../../../utils/units';
import { plausibleTripKm } from '../../../../utils/tripSpeed';

export interface OverviewTabProps {
  vehicleId: string;
  vehicle: VehicleMetadata;
  isOEM1: boolean;
  status: VehicleStatus;
  /** What the page may show and offer (vehicleCapabilities); the page always passes it. */
  capabilities?: VehicleCapabilities;
  trips: Trip[];
  tripsTotal: number;
  safetyEvents: SafetyEvent[];
  maintenanceAlerts: MaintenanceAlert[];
  hasMoreMaintenanceAlerts: boolean;
  recalls: RecallLookup;
  latestTelemetry: LatestTelemetry;
  lastTripDetails: any;
  loadingLastTrip: boolean;
}

const KPI_LABEL: React.CSSProperties = {
  fontSize: '11px', fontWeight: 700, textTransform: 'uppercase', color: '#656871', letterSpacing: '0.5px',
};
const KPI_VALUE: React.CSSProperties = { fontSize: '24px', fontWeight: 700, display: 'block', lineHeight: 1.2 };
const KPI_SUB: React.CSSProperties = { fontSize: '12px', color: '#656871', display: 'block', marginTop: '2px' };

function epochToDate(ts: number): Date {
  return new Date(ts > 9999999999 ? ts : ts * 1000);
}

// ── TirePanel ──────────────────────────────────────────────────────────────────
// Tire Pressure Monitor section. Renders nothing when there is no reading at
// all; otherwise shows the widget with live or last-known data, and a caption
// below the container for non-live cars.
//
// Priority (decisions.md 2026-10-26 ~19:55Z):
//   1. latestTelemetry (live FWE/MQTT push)
//   2. vehicle.tire_pressure_* (last-known row-level reading)
//   3. vehicle.values.tires.positions (ADP snapshot, Fix Group 24 F24.2)

interface TirePanelProps {
  capabilities?: VehicleCapabilities;
  latestTelemetry: LatestTelemetry;
  vehicle: VehicleMetadata;
}

/** A PSI reading as kPa, the widget's unit; absent stays absent (0 stays 0). */
function psiAsKpa(psi: number | null | undefined): number | undefined {
  return psi == null ? undefined : psiToKpa(Number(psi));
}

/** Map a SnapshotTires block (ADP, PSI) to the flat `tire_fl/fr/rl/rr` kPa shape the widget expects. */
function snapshotTiresToWidget(tires: SnapshotTires): {
  tire_fl?: number; tire_fr?: number; tire_rl?: number; tire_rr?: number;
} {
  const pos = tires.positions;
  return {
    tire_fl: psiAsKpa(pos['FL']?.pressurePsi),
    tire_fr: psiAsKpa(pos['FR']?.pressurePsi),
    tire_rl: psiAsKpa(pos['RL']?.pressurePsi),
    tire_rr: psiAsKpa(pos['RR']?.pressurePsi),
  };
}

/** "Tread FL 5.8 · FR 4.6 · RL 8.8 · RR 6.9 mm" from the positions that have a tread depth, else null. */
function snapshotTreadLine(tires: SnapshotTires): string | null {
  const parts = (['FL', 'FR', 'RL', 'RR'] as const)
    .map((k) => {
      const t = tires.positions?.[k]?.treadDepthMm;
      return t != null ? `${k} ${Math.round(t * 10) / 10}` : null;
    })
    .filter((x): x is string => x != null);
  return parts.length ? `Tread ${parts.join(' · ')} mm` : null;
}

/** True when a SnapshotTires block has at least one position with a pressure reading. */
function hasSnapshotTirePositions(tires: SnapshotTires | null | undefined): boolean {
  if (!tires) return false;
  return Object.values(tires.positions ?? {}).some((p) => p?.pressurePsi != null);
}

const TirePanel: React.FC<TirePanelProps> = ({ capabilities, latestTelemetry, vehicle }) => {
  // VSS 6.1 (3D.2c): MQTT and FleetWise both report pressure as tire_pressure_*
  // (the catalog's emitted names). With no Redis state, latestTelemetry is the raw
  // newest DynamoDB row, and a pre-rename FleetWise row still carries the retired
  // tires*Pressure (D-4), so each is the last fallback until the stores are rewritten.
  // VSS 6.1 (3D.4 U6, D11): the widget takes kPa. tire_pressure_* arrives in kPa
  // (196/199/202/205); the retired tires*Pressure is a pre-switch row, so PSI.
  const telePressureFL =
    latestTelemetry?.tire_pressure_fl ??
    // history until vss_rename --rewrite-stores (T3.3)
    psiAsKpa(latestTelemetry?.tiresFLPressure);
  const telePressureFR =
    latestTelemetry?.tire_pressure_fr ??
    // history until vss_rename --rewrite-stores (T3.3)
    psiAsKpa(latestTelemetry?.tiresFRPressure);
  const telePressureRL =
    latestTelemetry?.tire_pressure_rl ??
    // history until vss_rename --rewrite-stores (T3.3)
    psiAsKpa(latestTelemetry?.tiresRLPressure);
  const telePressureRR =
    latestTelemetry?.tire_pressure_rr ??
    // history until vss_rename --rewrite-stores (T3.3)
    psiAsKpa(latestTelemetry?.tiresRRPressure);

  const hasTelemetryReading = !!(latestTelemetry && (telePressureFL || telePressureFR));
  const hasVehicleReading = !!(vehicle.tire_pressure_fl);
  const snapshotTires = vehicle.values?.tires ?? null;
  const hasSnapshotReading = hasSnapshotTirePositions(snapshotTires);

  if (!hasTelemetryReading && !hasVehicleReading && !hasSnapshotReading) return null;

  let tirePressure: {
    tire_fl?: number; tire_fr?: number; tire_rl?: number; tire_rr?: number; tire_temp_max?: number;
  };
  let caption: string | null = null;

  // S2 (decisions.md 2026-10-26 ~22:25Z): for non-live cars, a dated snapshot
  // beats an undated row-level reading. Live telemetry always wins.
  const preferSnapshot =
    !capabilities?.showsLiveValues &&
    hasSnapshotReading &&
    !!snapshotTires?.asOf;

  if (hasTelemetryReading || (hasVehicleReading && !preferSnapshot)) {
    // Live telemetry or row-level reading.
    // Pressure: live tire_pressure_* (kPa), then row-level (PSI, converted).
    tirePressure = {
      tire_fl: (telePressureFL ?? undefined) || psiAsKpa(vehicle.tire_pressure_fl),
      tire_fr: (telePressureFR ?? undefined) || psiAsKpa(vehicle.tire_pressure_fr),
      tire_rl: (telePressureRL ?? undefined) || psiAsKpa(vehicle.tire_pressure_rl),
      tire_rr: (telePressureRR ?? undefined) || psiAsKpa(vehicle.tire_pressure_rr),
      tire_temp_max: latestTelemetry?.tire_temp_max,
    };
    if (!capabilities?.showsLiveValues) {
      if (hasTelemetryReading && latestTelemetry?.timestamp) {
        caption = `Last known reading · ${epochToDate(latestTelemetry.timestamp).toLocaleDateString()}`;
      } else {
        caption = 'Last known reading · date not recorded';
      }
    } else {
      // F25.2 / decision 1 (2026-10-30 ~16:30Z): the live tread line shows only
      // FleetWise campaign tread. MQTT-only cars carry a flat 10.0 constant and
      // show no tread line rather than the constant. VSS 6.1 (3D.2c): FleetWise
      // tread now arrives as tire_tread_* (the emitted name, retired
      // tires*TreadDepth), the same name the MQTT simulator sends, so the line is
      // gated on the message source instead of on the name. A pre-rename FleetWise
      // DynamoDB row (no Redis state) still carries tires*TreadDepth, a name only
      // FleetWise ever sent, so it is the last fallback, ungated (D-4).
      const fleetwiseTread = latestTelemetry?.source === 'fleetwise';
      const treadFL =
        (fleetwiseTread ? latestTelemetry?.tire_tread_fl : undefined) ??
        // history until vss_rename --rewrite-stores (T3.3)
        latestTelemetry?.tiresFLTreadDepth;
      const treadFR =
        (fleetwiseTread ? latestTelemetry?.tire_tread_fr : undefined) ??
        // history until vss_rename --rewrite-stores (T3.3)
        latestTelemetry?.tiresFRTreadDepth;
      const treadRL =
        (fleetwiseTread ? latestTelemetry?.tire_tread_rl : undefined) ??
        // history until vss_rename --rewrite-stores (T3.3)
        latestTelemetry?.tiresRLTreadDepth;
      const treadRR =
        (fleetwiseTread ? latestTelemetry?.tire_tread_rr : undefined) ??
        // history until vss_rename --rewrite-stores (T3.3)
        latestTelemetry?.tiresRRTreadDepth;
      const treadParts = (
        [['FL', treadFL], ['FR', treadFR], ['RL', treadRL], ['RR', treadRR]] as const
      )
        .filter(([, t]) => t != null)
        .map(([k, t]) => `${k} ${Math.round(Number(t) * 10) / 10}`);
      if (treadParts.length > 0) {
        caption = `Tread ${treadParts.join(' · ')} mm`;
      }
    }
  } else {
    // Snapshot-only tires (history-only car with values.tires, Fix Group 24 F24.2)
    tirePressure = snapshotTiresToWidget(snapshotTires!);
    const asOf = snapshotTires!.asOf;
    const tread = snapshotTreadLine(snapshotTires!);
    caption = (asOf ? `as of ${formatSnapshotDate(asOf)}` : 'date not recorded') + (tread ? ` · ${tread}` : '');
  }

  // Live: pass lastUpdated only when the vehicle is live (data is current).
  const lastUpdated = capabilities?.showsLiveValues && latestTelemetry?.timestamp
    ? epochToDate(latestTelemetry.timestamp).toISOString()
    : undefined;

  const description = capabilities?.showsLiveValues
    ? undefined
    : 'Last known tire pressure readings';
  return (
    <>
      <TirePressureWidget tirePressure={tirePressure} lastUpdated={lastUpdated} description={description} />
      {caption && (
        <Box
          data-testid="tire-last-known-caption"
          variant="small"
          color="text-body-secondary"
          margin={{ top: 'xxs' }}
        >
          {caption}
        </Box>
      )}
    </>
  );
};


const OverviewTab: React.FC<OverviewTabProps> = ({
  vehicleId,
  vehicle,
  isOEM1,
  status,
  capabilities,
  trips,
  tripsTotal,
  safetyEvents,
  maintenanceAlerts,
  hasMoreMaintenanceAlerts,
  recalls,
  latestTelemetry,
  lastTripDetails,
  loadingLastTrip,
}) => {
  const recentActivity = [
    ...trips.slice(0, 3).map((trip) => ({
      type: 'Trip',
      date: epochToDate(trip.startTime).toLocaleDateString(),
      // Jump-inflated rows show as — rather than thousands of miles (utils/tripSpeed.ts).
      description: `${trip.driverName || 'Unknown Driver'} - ${formatDistanceKm(plausibleTripKm(trip))}`,
    })),
    ...maintenanceAlerts.slice(0, 2).map((alert) => ({
      type: 'Maintenance',
      date: alert.dueDate ? new Date(alert.dueDate).toLocaleDateString() : 'N/A',
      description: `${alert.alertType} - ${alert.severity}`,
    })),
  ];

  // Service counts from snapshot (§ D3, decisions ~15:40Z C3).
  // Same null/error rule as other snapshot values (P2 helper).
  const svcSnapshot = vehicle.values?.service ?? null;
  const svcKind = vehicle.snapshotStatus === 'error'
    ? 'error' as const
    : svcSnapshot == null
      ? 'no-reading' as const
      : 'value' as const;
  const svcOpen = svcKind === 'value' ? (svcSnapshot!.open ?? null) : null;
  // User 2026-10-27 (N11 W1): the KPI shows the Open service items section's own count
  // (openItemsTotal). main_api's `open` also adds the vehicle's OPEN CMS telemetry alerts;
  // those get their own line. An item without openItemsTotal (written before Fix Group 24)
  // falls back to `open` and shows no alerts line.
  const svcItemsTotal = svcKind === 'value' ? (svcSnapshot!.openItemsTotal ?? null) : null;
  const svcOpenItems = svcOpen === null ? null : (svcItemsTotal ?? svcOpen);
  const svcTelemetryAlertsOpen =
    svcOpen !== null && svcItemsTotal !== null ? Math.max(0, svcOpen - svcItemsTotal) : 0;
  const svcCompleted = svcKind === 'value' ? (svcSnapshot!.completed ?? null) : null;

  // Whether any tire pressure reading exists; used for column count below
  // (a boolean is needed separately because TirePanel is a React element, always truthy).
  // Fix Group 24 F24.2: also check values.tires positions (snapshot-only cars).
  // VSS 6.1 (3D.2c): the retired tires*Pressure is the last fallback (see TirePanel, D-4).
  const snapshotTiresForCount = vehicle.values?.tires ?? null;
  const hasTireReading = !!(latestTelemetry && (
    (latestTelemetry.tire_pressure_fl ??
      // history until vss_rename --rewrite-stores (T3.3)
      latestTelemetry.tiresFLPressure) ||
    (latestTelemetry.tire_pressure_fr ??
      // history until vss_rename --rewrite-stores (T3.3)
      latestTelemetry.tiresFRPressure)
  )) || !!(vehicle.tire_pressure_fl) || hasSnapshotTirePositions(snapshotTiresForCount);

  // Snapshot-driven odometer and battery values (§ D3, decisions ~15:40Z).
  // calculatedOdometer is dropped from the chain (S1). OEM1 follows the same rule (W5).
  // Electric cars use values.batteryCharge (dated snapshot); non-electric use top-level
  // fuelLevel directly (undated — see decisions ~17:15Z C1).
  const odoDisplay = snapshotValueDisplay(vehicle.snapshotStatus, vehicle.values?.odometer, vehicle.odometer);
  const electric = isEv(vehicle.fuelType);
  const battDisplay = electric
    ? snapshotValueDisplay(vehicle.snapshotStatus, vehicle.values?.batteryCharge, vehicle.fuelLevel)
    : snapshotValueDisplay(null, null, vehicle.fuelLevel);

  return (
    <SpaceBetween size="l">
      {/* Quick Status KPI Cards */}
      <div style={{ display: 'grid', gridTemplateColumns: `repeat(${electric ? 6 : 5}, 1fr)`, gap: '12px' }}>
        <Container>
          <SpaceBetween size="xxs">
            <span style={KPI_LABEL}>Odometer</span>
            {/* calculatedOdometer dropped (§ S1). Value + "as of" date from snapshot. */}
            {odoDisplay.kind === 'error' ? (
              <span style={KPI_VALUE}>Couldn&apos;t load</span>
            ) : odoDisplay.kind === 'no-reading' ? (
              <span style={KPI_VALUE}>No reading yet</span>
            ) : (
              <>
                <span style={KPI_VALUE}>
                  {(() => { const f = floorOdometer(odoDisplay.num); return f != null ? formatMiles(f) : 'No reading yet'; })()}
                </span>
                <span data-testid="odometer-date" style={KPI_SUB}>
                  {odoDisplay.asOf ? `as of ${formatSnapshotDate(odoDisplay.asOf)}` : 'date not recorded'}
                </span>
              </>
            )}
          </SpaceBetween>
        </Container>
        <Container>
          <SpaceBetween size="xxs">
            <span style={KPI_LABEL}>Trips</span>
            <span style={KPI_VALUE}>{tripsTotal}</span>
          </SpaceBetween>
        </Container>
        <Container>
          <SpaceBetween size="xxs">
            <span style={KPI_LABEL}>Open service items</span>
            {svcKind === 'error' ? (
              <span style={KPI_VALUE}>Couldn&apos;t load</span>
            ) : svcKind === 'no-reading' ? (
              <span style={KPI_VALUE}>No reading yet</span>
            ) : (
              /* Each count rendered on its own so a null open never hides a real
                 completed count (W1; decisions ~17:15Z C2 "each count follows value rule"). */
              <>
                {/* open count: null → "No reading yet"; number → "N open" + optional "as of" (C2). */}
                {svcOpenItems === null ? (
                  <span style={KPI_VALUE}>No reading yet</span>
                ) : (
                  <>
                    <span data-testid="kpi-service-open" style={{ ...KPI_VALUE, color: svcOpenItems > 0 ? '#8D6605' : undefined }}>
                      {svcOpenItems} <span style={{ fontSize: '12px', fontWeight: 500, color: '#656871' }}>open</span>
                    </span>
                    {/* openAsOf: when non-null show "as of <date>" in UTC (C2). */}
                    {svcSnapshot?.openAsOf && (
                      <span data-testid="service-open-asof" style={KPI_SUB}>
                        {`as of ${formatSnapshotDate(svcSnapshot.openAsOf)}`}
                      </span>
                    )}
                    {svcTelemetryAlertsOpen > 0 && (
                      /* Amber above 0, the same rule as the open count (user, 2026-10-27 N12): a car
                         whose only open items are telemetry alerts must not read as a calm "0 open". */
                      <span data-testid="kpi-service-telemetry-alerts" style={{ ...KPI_SUB, color: '#8D6605' }}>
                        {`${svcTelemetryAlertsOpen} open telemetry alert${svcTelemetryAlertsOpen === 1 ? '' : 's'}`}
                      </span>
                    )}
                  </>
                )}
                {/* completed count: null → "Completed: No reading yet"; number → "N completed" (W1). */}
                {(svcCompleted ?? null) !== null ? (
                  <span style={KPI_SUB}>{svcCompleted} completed</span>
                ) : (
                  <span style={KPI_SUB}>Completed: No reading yet</span>
                )}
              </>
            )}
          </SpaceBetween>
        </Container>
        <Container>
          <SpaceBetween size="xxs">
            <span style={KPI_LABEL}>Active Recalls</span>
            {/* A count only when the Meridian recall feed was read for this
                vehicle (`feedStatus: "ok"`). Any other answer is unknown, shown
                as "—", never as 0. Spec 2026-09-30-cms-vehicle-detail-ia A1/D8. */}
            <span data-testid="kpi-active-recalls" style={KPI_VALUE}>
              {recalls.known ? recalls.openCount : '—'}
            </span>
            <span data-testid="kpi-active-recalls-sub" style={KPI_SUB}>
              {recalls.known
                ? `Checked ${recalls.checkedAt ? new Date(recalls.checkedAt).toLocaleString() : '(time not reported)'}`
                : recalls.pending
                  ? 'Checking…'
                  : 'Not available'}
            </span>
          </SpaceBetween>
        </Container>
        <Container>
          <SpaceBetween size="xxs">
            {/* Label follows fuelType so BEVs don't show "Fuel Level" over SOC. */}
            <span style={KPI_LABEL}>{isEv(vehicle.fuelType) ? 'Battery' : 'Fuel Level'}</span>
            {/* OEM1 follows the same rule as non-OEM1: 0 is a real reading (W5). */}
            {battDisplay.kind === 'error' ? (
              <span style={KPI_VALUE}>Couldn&apos;t load</span>
            ) : battDisplay.kind === 'no-reading' ? (
              <span style={KPI_VALUE}>No reading yet</span>
            ) : (
              <>
                <span style={KPI_VALUE}>{`${Math.round(battDisplay.num * 10) / 10}%`}</span>
                {/* Date caption shown for all cars (live included, decisions ~17:15Z W3). */}
                <span data-testid="fuel-last-reported" style={KPI_SUB}>
                  {battDisplay.asOf ? `as of ${formatSnapshotDate(battDisplay.asOf)}` : 'date not recorded'}
                </span>
              </>
            )}
          </SpaceBetween>
        </Container>
        {/* Battery Health card (Fix Group 24 F24.2): electric cars only.
            Shows values.batteryHealth with "as of" date, or "No reading yet".
            Follows the same snapshotValueDisplay rule as other snapshot values. */}
        {electric && (
          <Container data-testid="battery-health-card">
            <SpaceBetween size="xxs">
              <span style={KPI_LABEL}>Battery Health</span>
              {(() => {
                const bhDisplay = snapshotValueDisplay(
                  vehicle.snapshotStatus,
                  vehicle.values?.batteryHealth,
                  null,
                );
                if (bhDisplay.kind === 'error') {
                  return <span style={KPI_VALUE}>Couldn&apos;t load</span>;
                }
                if (bhDisplay.kind === 'no-reading') {
                  return <span style={KPI_VALUE}>No reading yet</span>;
                }
                return (
                  <>
                    <span style={KPI_VALUE}>{`${Math.round(bhDisplay.num * 10) / 10}%`}</span>
                    <span data-testid="battery-health-asof" style={KPI_SUB}>
                      {bhDisplay.asOf
                        ? `as of ${formatSnapshotDate(bhDisplay.asOf)}`
                        : 'date not recorded'}
                    </span>
                  </>
                );
              })()}
            </SpaceBetween>
          </Container>
        )}
      </div>

      {/* Health findings from AVX's vehicle health agent (D11, Task 5.3.alt). */}
      <VehicleFindingsSection vehicleId={vehicleId} />

      {(vehicle.currentLocation || vehicle.lastKnownLocation) && (
        <Container header={<Header variant="h2">Vehicle Location</Header>}>
          <TripMap
            route={[]}
            startLocation={
              vehicle.currentLocation
                ? { lat: vehicle.currentLocation.latitude, lng: vehicle.currentLocation.longitude, address: vehicle.currentLocation.address }
                : vehicle.lastKnownLocation
                  ? { lat: vehicle.lastKnownLocation.lat, lng: vehicle.lastKnownLocation.lng }
                  : undefined
            }
            vehicleType={vehicle.vehicleType || 'Sedan'}
            safetyEvents={safetyEvents.map((event) => ({
              latitude: event.lat || 0,
              longitude: event.lng || 0,
              eventType: event.eventType || event.message || 'Unknown',
              timestamp: event.timestamp,
              severity: event.severity,
            }))}
            height="400px"
          />
          <Box margin={{ top: 's' }} variant="small" color="text-body-secondary">
            {vehicle.currentLocation
              ? `Current location: ${vehicle.currentLocation.address || `${vehicle.currentLocation.latitude?.toFixed(4)}, ${vehicle.currentLocation.longitude?.toFixed(4)}`} (Updated: ${epochToDate(vehicle.currentLocation.lastUpdated).toLocaleString()})`
              : `Last known location: ${vehicle.lastKnownLocation!.lat.toFixed(4)}, ${vehicle.lastKnownLocation!.lng.toFixed(4)}`}
          </Box>
        </Container>
      )}

      {/* Vehicle Health Score (server-computed by main_api). Its connection tile
          reads the page's one status source, so it cannot disagree with the
          header (spec D4); there is no override any more. */}
      <VehicleHealthScoreWidget vehicleId={vehicleId} status={status} />

      {/* The tire panel is not rendered at all without a reading, and the row closes up
          (issue 2026-10-21-vehicle-page-no-tire-pressure). */}
      <ColumnLayout columns={hasTireReading ? 3 : 2} variant="text-grid">
        {hasTireReading && (
          <div style={{ minHeight: '420px' }}>
            <TirePanel capabilities={capabilities} latestTelemetry={latestTelemetry} vehicle={vehicle} />
          </div>
        )}

        <div style={{ minHeight: '420px' }}>
          <Container header={<Header variant="h3">Last Trip</Header>}>
            {loadingLastTrip ? (
              <Box textAlign="center" padding="xl">
                <Spinner size="normal" />
                <Box variant="p" color="text-body-secondary">Loading trip details...</Box>
              </Box>
            ) : trips.length > 0 && lastTripDetails ? (
              <SpaceBetween size="m">
                <TripMap
                  route={lastTripDetails.route || []}
                  startLocation={
                    lastTripDetails.startLocation ||
                    (lastTripDetails.route && lastTripDetails.route.length > 0
                      ? { lat: parseFloat(lastTripDetails.route[0].lat), lng: parseFloat(lastTripDetails.route[0].lng) }
                      : undefined)
                  }
                  endLocation={
                    lastTripDetails.endLocation ||
                    (lastTripDetails.route && lastTripDetails.route.length > 0
                      ? {
                          lat: parseFloat(lastTripDetails.route[lastTripDetails.route.length - 1].lat),
                          lng: parseFloat(lastTripDetails.route[lastTripDetails.route.length - 1].lng),
                        }
                      : undefined)
                  }
                  showStartEndMarkers={true}
                  safetyEvents={safetyEvents
                    .filter((event) => event.tripId === trips[0].tripId)
                    .map((event) => ({
                      latitude: event.lat || 0,
                      longitude:
                        event.lng ||
                        (lastTripDetails.route && lastTripDetails.route.length > 0 ? parseFloat(lastTripDetails.route[0].lng) : -74.0),
                      eventType: event.eventType || event.message || 'Unknown',
                      timestamp: event.timestamp,
                      severity: event.severity,
                    }))}
                  height="300px"
                />
                <Box variant="small" color="text-body-secondary">
                  {epochToDate(trips[0].startTime).toLocaleDateString()} -
                  {trips[0].driverName || 'Unknown Driver'} -
                  {formatDistanceKm(plausibleTripKm(trips[0]))}
                </Box>
              </SpaceBetween>
            ) : trips.length > 0 ? (
              <Box textAlign="center" padding="xl" color="text-body-secondary">
                <Box variant="strong" color="inherit">Trip route not available</Box>
                <Box variant="p" color="inherit">Route data for the last trip could not be loaded.</Box>
              </Box>
            ) : (
              <Box textAlign="center" padding="xl" color="text-body-secondary">
                <Box variant="strong" color="inherit">No trips available</Box>
                <Box variant="p" color="inherit">Trip routes will appear here when trips are recorded.</Box>
              </Box>
            )}
          </Container>
        </div>

        <div style={{ minHeight: '420px' }}>
          <Table
            variant="container"
            items={recentActivity}
            header={<Header variant="h3">Recent Activity</Header>}
            columnDefinitions={[
              {
                id: 'type',
                header: 'Type',
                cell: (item) => <Badge color={item.type === 'Trip' ? 'blue' : 'grey'}>{item.type}</Badge>,
                width: 110,
              },
              {
                id: 'description',
                header: 'Description',
                cell: (item) => (
                  <span>
                    <span style={{ color: '#666', fontSize: '12px', marginRight: 6 }}>{item.date}</span>
                    {item.description}
                  </span>
                ),
              },
            ]}
            empty={<Box textAlign="center" color="text-body-secondary">No recent activity</Box>}
          />
        </div>
      </ColumnLayout>
    </SpaceBetween>
  );
};

export default OverviewTab;
