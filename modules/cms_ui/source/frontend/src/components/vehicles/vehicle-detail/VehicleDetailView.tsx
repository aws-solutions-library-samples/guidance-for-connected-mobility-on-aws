// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Vehicle detail page container (spec 2026-09-30-cms-vehicle-detail-ia D3).
//
// Owns: the vehicle fetch, the header (identity, one status line, attention row,
// action bar), the active tab and its legacy `?tab=` redirect, and prop plumbing.
// Each tab's content lives in ./tabs/. The page shows 7 tabs (it had 9); see
// ./tabRedirects.ts for how every old `?tab=` value maps onto them.

import React, { useState, useEffect, useRef, useCallback } from 'react';
import { getRuntimeConfig, getApiEndpoint } from '../../../config/api';
import { useAuth } from '../../../auth/useAuth';
import { useParams, useNavigate } from 'react-router-dom';
import { Container, Box, Tabs, Button, SpaceBetween, Spinner, Alert } from '@cloudscape-design/components';
import { UI_ROUTES } from '../../../utils/constants';
import { useVehicle } from '../../../contexts/VehicleContext';
import type { RecordedDtc } from '../../../utils/dispatchDtcs';
import ScheduleServiceModal from './ScheduleServiceModal';
import './vehicle-detail-tabs-borderless.css';
import type { VehicleItem } from '@/types/fleet-types';
import { isOEM1Vehicle } from '@/types/fleet-types';
import { useUserRole } from '@/auth/useUserRole';
import { BulkUnenrollModal } from '../bulk-unenroll/BulkUnenrollModal';
import { vehicleCapabilities } from './vehicleCapabilities';
import { useSimulationAgent } from './useSimulationAgent';
import VehicleDetailHeader, { countMaintenanceDue, type AttentionInputs } from './VehicleDetailHeader';
import MoveFleetModal from './MoveFleetModal';
import { deriveVehicleStatus, vehicleTelemetryCampaign, parseTimestampMs } from './vehicleStatus';
import { resolveTabParam, rewriteTabParam, VEHICLE_DETAIL_TAB_IDS, type VehicleDetailTabId } from './tabRedirects';
import {
  isOnboard,
  type DtcSeverityCounts,
  type LatestTelemetry,
  type MaintenanceAlert,
  type RecallLookup,
  type RecallRecord,
  type SafetyEvent,
  type Trip,
  type VehicleMetadata,
  type FiRecallCampaign,
  type VehicleGrounding,
  type CoverageLookup,
  type CoverageGroup,
} from './vehicleDetailTypes';
import { fetchVehicleRecalls, fetchVehicleCoverage } from '../../recall-warranty/recallApi';
import OverviewTab from './tabs/OverviewTab';
import TripsSafetyTab from './tabs/TripsSafetyTab';
import DiagnosticsTab from './tabs/DiagnosticsTab';
import ServiceRecallsTab from './tabs/ServiceRecallsTab';
import CommandsTab from './tabs/CommandsTab';
import DetailsTab from './tabs/DetailsTab';
import SimulationTab from './tabs/SimulationTab';
// Cost tab (issues/2026-10-09-vehicle-cost-tab/) — reads per-vehicle series +
// recorded cost actions from the FI API.
import VehicleCostTab from '../../tco/VehicleCostTab';
// One /locations read feeds the header's Location value and the Details tab's Location
// section (issue 2026-10-21-vehicle-page-location-block).
import { assignedLocationLabel } from '../../rebalancing/VehicleLocationAndMoves';
import { useFleetLocations } from '../../rebalancing/useFleetLocations';
import GroundingBanner from './GroundingBanner';

const NO_DTCS: DtcSeverityCounts = { critical: 0, high: 0, medium: 0, low: 0, unknown: 0, total: 0 };

function sortNewestFirst<T extends { timestamp?: unknown; startTime?: unknown }>(items: T[]): T[] {
  return [...items].sort((a, b) => Number(b.timestamp || b.startTime || 0) - Number(a.timestamp || a.startTime || 0));
}

const VehicleDetailView: React.FC<{ vehicleIdProp?: string }> = ({ vehicleIdProp }) => {
  const params = useParams<{ vehicleId: string }>();
  const vehicleId = vehicleIdProp || params.vehicleId;
  const vid = vehicleId ?? '';
  const navigate = useNavigate();
  const { setVehicleVin } = useVehicle();
  const { getAuthHeaders } = useAuth();

  // The raw `?tab=` value, read once. It is resolved against the tabs this
  // vehicle and caller are offered once the vehicle has loaded (below).
  const [requestedTab] = useState<string | null>(() => new URLSearchParams(window.location.search).get('tab'));
  const [activeTab, setActiveTab] = useState<VehicleDetailTabId | null>(null);
  const [scheduleModalVisible, setScheduleModalVisible] = useState(false);
  const [unenrollVisible, setUnenrollVisible] = useState(false);
  const [moveFleetVisible, setMoveFleetVisible] = useState(false);
  // The vehicle whose certificate the Simulation tab just provisioned. The capability reads it as
  // certified from the 201 on, so the menu and the tab agree before and after the re-fetch.
  const [certificateProvisionedFor, setCertificateProvisionedFor] = useState<string | null>(null);
  const [selectedServiceAlerts, setSelectedServiceAlerts] = useState<MaintenanceAlert[]>([]);

  const [vehicleData, setVehicleData] = useState<VehicleMetadata | null>(null);
  const [trips, setTrips] = useState<Trip[]>([]);
  const [tripsTotal, setTripsTotal] = useState(0);
  const [safetyEvents, setSafetyEvents] = useState<SafetyEvent[]>([]);
  const [maintenanceAlerts, setMaintenanceAlerts] = useState<MaintenanceAlert[]>([]);
  const [hasMoreMaintenanceAlerts, setHasMoreMaintenanceAlerts] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  // True iff the API answered 404 for this vehicleId, so the page can say "this
  // vehicle does not exist" rather than render a quiet-looking empty vehicle
  // (issue 2026-08-04-vehicle-detail-404-ambiguous).
  const [notFound, setNotFound] = useState(false);
  const [lastTripDetails, setLastTripDetails] = useState<any>(null);
  const [loadingLastTrip, setLoadingLastTrip] = useState(false);
  const [latestTelemetry, setLatestTelemetry] = useState<LatestTelemetry>(null);
  const inFlight = useRef<Set<string>>(new Set());

  // Active DTC severity counts drive the attention row's fault pill. Fetched at
  // page load so the signal shows without opening Diagnostics.
  // Kept with the vehicle they belong to, like the recorded DTCs below, so a
  // failed fetch after navigating cannot leave the previous vehicle's pill up.
  const [dtcCountsFor, setDtcCountsFor] = useState<{ vehicleId: string; counts: DtcSeverityCounts } | undefined>(undefined);
  const activeDtcSeverityCounts = dtcCountsFor && dtcCountsFor.vehicleId === vehicleId ? dtcCountsFor.counts : NO_DTCS;
  // The same ACTIVE rows, kept for the Diagnostics tab's dispatch evidence
  // (FG3). Stored with the vehicle they belong to and passed on only while that
  // vehicle is shown, so neither a late response nor a failed fetch after
  // navigating can put one vehicle's codes in another's dispatch.
  const [recordedActiveDtcsFor, setRecordedActiveDtcsFor] = useState<
    { vehicleId: string; dtcs: RecordedDtc[] } | undefined
  >(undefined);
  const recordedActiveDtcs =
    recordedActiveDtcsFor && recordedActiveDtcsFor.vehicleId === vehicleId ? recordedActiveDtcsFor.dtcs : undefined;

  // Per-VIN recall lookup (Group 3 route, D8), kept with its vehicle like the
  // DTCs above. Unknown unless the Meridian feed was read.
  const [recallsFor, setRecallsFor] = useState<{ vehicleId: string; lookup: RecallLookup } | undefined>(undefined);
  const recalls: RecallLookup =
    recallsFor && recallsFor.vehicleId === vehicleId ? recallsFor.lookup : { known: false, pending: true };

  // Per-VIN coverage lookup (FI route G6-5). Unknown until read.
  const [coverageLookup, setCoverageLookup] = useState<CoverageLookup>({ available: false, pending: true });

  // The provisioned override holds for this car's page: the 201 is authoritative, and the re-fetch
  // after it can be stale (the vehicle GET reads the certificate row without a consistent read). It
  // clears when the page moves to another car, so a later visit reads the response.
  useEffect(() => {
    setCertificateProvisionedFor(null);
  }, [vid]);

  useEffect(() => {
    if (vehicleId && vehicleId !== 'undefined') {
      void fetchVehicleData();
    } else {
      setError('Invalid vehicle identifier');
      setLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [vehicleId]);

  // Active DTCs: up to 200 ACTIVE rows, tallied by severity client-side.
  // `getAuthHeaders` is deliberately not a dependency: useAuth() returns a fresh
  // closure on every render, so depending on it re-fetches in a loop.
  useEffect(() => {
    if (!vehicleId) return;
    const apiEndpoint = getApiEndpoint();
    if (!apiEndpoint) return;
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(`${apiEndpoint}api/v1/vehicles/${vehicleId}/dtcs?status=ACTIVE&limit=200`, {
          headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
        });
        if (!res.ok) return;
        const data = await res.json();
        const dtcs: Array<{ severity?: string; code?: unknown; description?: unknown; source?: unknown }> = data.dtcs || [];
        const counts = { ...NO_DTCS, total: dtcs.length };
        for (const d of dtcs) {
          const sev = (d.severity || '').toUpperCase();
          if (sev === 'CRITICAL') counts.critical += 1;
          else if (sev === 'HIGH') counts.high += 1;
          else if (sev === 'MEDIUM') counts.medium += 1;
          else if (sev === 'LOW') counts.low += 1;
          else counts.unknown += 1;
        }
        if (!cancelled) {
          setDtcCountsFor({ vehicleId, counts });
          setRecordedActiveDtcsFor({
            vehicleId,
            dtcs: dtcs
              .filter((d) => typeof d.code === 'string' && d.code.trim() !== '')
              .map((d) => ({
                code: d.code as string,
                ...(typeof d.description === 'string' && d.description ? { description: d.description } : {}),
                ...(typeof d.source === 'string' && d.source ? { source: d.source } : {}),
              })),
          });
        }
      } catch {
        // Soft-fail: the page works without the fault pill.
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [vehicleId]);

  // Recall lookup via the FI vehicle route (G6-5). Only `available: true` with
  // a campaigns array is a known answer; available: false for any reason
  // (including not_in_cohort and 503) stays unknown, never "no open recalls".
  // Runs after vehicleData loads so the VIN is available.
  useEffect(() => {
    if (!vehicleData?.vin || !vehicleId) return;
    const vin = vehicleData.vin;
    let cancelled = false;
    const settle = (lookup: RecallLookup) => {
      if (!cancelled) setRecallsFor({ vehicleId, lookup });
    };
    settle({ known: false, pending: true });
    (async () => {
      try {
        const body = await fetchVehicleRecalls(vin) as Record<string, unknown>;
        const grounding = (body?.grounding as VehicleGrounding | null) ?? undefined;
        if (body?.available !== true || !Array.isArray(body?.campaigns)) return settle({ known: false, grounding });
        const rawCmps = body.campaigns as Record<string, unknown>[];
        const valid = rawCmps.every((c) =>
          typeof c.campaign_id === "string" && typeof c.remedied === "boolean" &&
          typeof c.do_not_drive === "boolean" && typeof c.safety_text === "string"
        );
        if (!valid) return settle({ known: false, grounding });
        const cmp = rawCmps as unknown as FiRecallCampaign[];
        settle({ known: true, openCount: cmp.filter((c) => !c.remedied).length, checkedAt: (body.computed_at as string | null) ?? null, campaigns: cmp, grounding: grounding ?? { grounded: false, open: [] } });
      } catch {
        settle({ known: false });
      }
    })();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [vehicleData?.vin, vehicleId]);

  // Coverage lookup via the FI vehicle route (G6-5).
  useEffect(() => {
    if (!vehicleData?.vin) return;
    const vin = vehicleData.vin;
    let cancelled = false;
    (async () => {
      try {
        const body = await fetchVehicleCoverage(vin) as Record<string, unknown>;
        if (!cancelled) {
          setCoverageLookup(
            body?.available === true && Array.isArray(body?.coverage)
              ? {
                  available: true,
                  computed_at: body.computed_at as string | undefined,
                  groups: (body.coverage as Record<string, unknown>[]).map((r) => ({
                    group: r.coverage_group as string,
                    ends_on: typeof r.ends_on === "string" ? r.ends_on : null,
                    miles_left: typeof r.miles_left === "number" ? r.miles_left : null,
                  } satisfies CoverageGroup)),
                }
              : { available: false },
          );
        }
      } catch {
        if (!cancelled) setCoverageLookup({ available: false });
      }
    })();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [vehicleData?.vin]);

  useEffect(() => {
    document.title = `${vehicleData?.vin || vehicleId} - Vehicle Details`;
  }, [vehicleData, vehicleId]);

  // `silent` re-fetches without the full-page spinner, so the open tab stays mounted (the
  // Simulation tab's "Certificate provisioned" confirmation; spec 2026-10-09-provision-vehicle-certificate).
  const fetchVehicleData = async (opts?: { silent?: boolean }) => {
    const requestKey = `vehicle-${vehicleId}`;
    if (inFlight.current.has(requestKey)) return;
    inFlight.current.add(requestKey);
    try {
      if (!opts?.silent) setLoading(true);
      setError(null);
      setNotFound(false);
      const response = await fetch(`${getRuntimeConfig().apiEndpoint}api/v1/vehicles/${vehicleId}`, {
        headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
      });
      if (!response.ok) {
        if (response.status === 404) {
          setNotFound(true);
          setLoading(false);
          return;
        }
        throw new Error(`Failed to fetch vehicle: ${response.status} ${response.statusText}`);
      }
      const data = await response.json();
      if (data.vehicle) {
        setVehicleData(data.vehicle);
        setVehicleVin(data.vehicle.vin || null);
        if (data.trips) {
          setTrips(sortNewestFirst(data.trips.items || []));
          setTripsTotal(data.trips.total || 0);
        }
        if (data.safetyAlerts) setSafetyEvents(data.safetyAlerts.items || []);
        if (data.maintenanceAlerts) {
          // The response merges maintenance_alerts (uppercase status) with
          // service_history, whose newer rows (the voice agent's book() tool)
          // write lowercase "scheduled". Every comparison on this page is
          // against uppercase values, so normalise once here. Falsy statuses
          // pass through: an alert with no status counts as open.
          const rawAlerts = data.maintenanceAlerts.items || data.maintenanceAlerts.alerts || [];
          const alerts = rawAlerts.map((a: any) => ({ ...a, status: a.status ? String(a.status).toUpperCase() : a.status }));
          setMaintenanceAlerts(alerts);
          setHasMoreMaintenanceAlerts(data.maintenanceAlerts.hasMore || false);
        }
        // Prefer the server-assembled lastTrip (it carries the route); fall back
        // to the newest trip in the list (no route, so no map).
        if (data.lastTrip) setLastTripDetails(data.lastTrip);
        else if (data.trips?.items?.length > 0) setLastTripDetails(sortNewestFirst(data.trips.items)[0]);
        setLoadingLastTrip(false);
        setLatestTelemetry(data.latestTelemetry || null);
      } else {
        // Older response shapes: a vehicles list, or the vehicle itself.
        const vehicle = Array.isArray(data.vehicles)
          ? data.vehicles.find((v: any) => v.vehicleId === vehicleId)
          : data.vehicleId || data.vin ? data : null;
        if (!vehicle) {
          setError(`Vehicle with ID ${vehicleId} not found`);
          setLoading(false);
          return;
        }
        setVehicleData(vehicle);
        setVehicleVin(vehicle.vin || null);
      }
      setLoading(false);
    } catch (err) {
      console.error('Error fetching vehicle data:', err);
      setError(err instanceof Error ? err.message : 'Failed to fetch vehicle data');
      setLoading(false);
    } finally {
      inFlight.current.delete(requestKey);
    }
  };

  // Scoped telemetry refresh for Vehicle State on the Commands tab: reuses the
  // vehicle endpoint but sets ONLY `latestTelemetry` (issue
  // 2026-08-03-vehicle-state-panel-not-polled). useCallback keeps the child's
  // interval stable across parent renders.
  const refreshLatestTelemetry = useCallback(async () => {
    if (!vehicleId || vehicleId === 'undefined') return;
    try {
      const apiEndpoint = getRuntimeConfig().apiEndpoint;
      if (!apiEndpoint) return;
      const response = await fetch(`${apiEndpoint}api/v1/vehicles/${vehicleId}`, {
        headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
      });
      if (!response.ok) return;
      const data = await response.json();
      if (data && Object.prototype.hasOwnProperty.call(data, 'latestTelemetry')) {
        setLatestTelemetry(data.latestTelemetry || null);
      }
    } catch {
      // The next tick retries.
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [vehicleId]);

  // Hooks are called unconditionally, above every early return.
  const fleetLocations = useFleetLocations(vehicleData?.fleetId);
  const role = useUserRole();
  const { isAdmin, isOperator } = role;
  const isOEM1 = vehicleData != null && isOEM1Vehicle(vehicleData as unknown as VehicleItem);
  const status = deriveVehicleStatus(vehicleData, latestTelemetry);
  // What the page may show and offer, from ONE function (issue
  // 2026-10-21-vehicle-page-no-tire-pressure): fleet type -> business sections, the car's live
  // state -> live parts, the role -> writes. Its `canWrite` is the page's one write gate
  // (canMutateEnrollment: platform-admin, or a fleet-operator of this vehicle's fleet; D4),
  // the same function that gates the Connected Services card's Enroll/Unenroll.
  const capabilityInputs = {
    fleetType: vehicleData?.fleetType,
    fleetId: vehicleData?.fleetId,
    liveState: status.liveState,
    role,
    isOEM1,
    onboard: isOnboard(vehicleData),
    hasCertificate: certificateProvisionedFor != null && certificateProvisionedFor === vid ? true : vehicleData?.hasCertificate,
    liveTier: vehicleData?.liveTier,
  };
  // The page's one simulation agent, shared by the Actions menu and the Simulation tab. It polls
  // only when Start/Stop agent is offered (writers on onboard cars); the capability function then
  // takes its simulator and running state for the menu item.
  const agent = useSimulationAgent({
    vin: vehicleData?.vin,
    vehicleId: vid,
    enabled: vehicleCapabilities(capabilityInputs).offersAgent,
  });
  const capabilities = vehicleCapabilities({
    ...capabilityInputs,
    simulator: agent.simulator,
    agentRunning: agent.running,
  });
  const canWrite = vehicleData != null && capabilities.canWrite;
  const canRefreshOEM1 = isOEM1 && canWrite;
  // Simulation starts a real onboard FWE agent for this VIN, so it is offered
  // only for an onboard vehicle (fail-closed on 'unknown'/absent;
  // issues/2026-09-18-start-agent-button-shown-for-offboard-vehicles/) and only
  // to a caller who may write to it (D12).
  // The same rule as Start/Stop agent in the Actions menu, read from one place.
  const showSimulation = vehicleData != null && capabilities.offersAgent;
  const availableTabs = VEHICLE_DETAIL_TAB_IDS.filter((id) => id !== 'simulation' || showSimulation);
  const currentTab: VehicleDetailTabId =
    activeTab != null && availableTabs.includes(activeTab) ? activeTab : resolveTabParam(requestedTab, availableTabs);

  // Once the vehicle has loaded, rewrite a legacy or unavailable `?tab=` value
  // in the address bar to the tab actually opened.
  const tabResolved = vehicleData != null && !loading;
  useEffect(() => {
    if (!tabResolved || activeTab != null) return;
    rewriteTabParam(currentTab);
    setActiveTab(currentTab);
  }, [tabResolved, activeTab, currentTab]);

  const attention: AttentionInputs = {
    faults: activeDtcSeverityCounts,
    recalls,
    // Use the exported function so header and Details share the exact same logic (W1/S1).
    telemetryCampaign: vehicleData ? vehicleTelemetryCampaign(vehicleData) : undefined,
    maintenanceDue: countMaintenanceDue(maintenanceAlerts, Date.now()),
  };

  if (loading) {
    return (
      <Container>
        <Box textAlign="center" padding="xxl">
          <Spinner size="large" />
          <Box variant="p" margin={{ top: 'm' }}>Loading vehicle details...</Box>
        </Box>
      </Container>
    );
  }

  if (notFound) {
    return (
      <Container>
        <Alert
          type="error"
          header="Vehicle not found"
          action={<Button onClick={() => navigate(UI_ROUTES.VEHICLE_MANAGEMENT)}>Back to Vehicles</Button>}
        >
          No vehicle exists with id <strong>{vehicleId}</strong>. It may have been deleted, or the id may be mistyped.
          Downstream panels (state, trips, DTCs, commands) are hidden because there is no vehicle to render — they
          would otherwise show blank rows that look like a quiet-but-present vehicle.
        </Alert>
      </Container>
    );
  }

  if (error) {
    return (
      <Container>
        <Alert type="error" header="Error loading vehicle">{error}</Alert>
      </Container>
    );
  }

  if (!vehicleData) {
    return (
      <Container>
        <Box variant="p">No vehicle data available</Box>
      </Container>
    );
  }

  const tabContent: Record<VehicleDetailTabId, { label: string; content: React.ReactNode }> = {
    overview: {
      label: 'Overview',
      content: (
        <OverviewTab
          vehicleId={vid}
          vehicle={vehicleData}
          isOEM1={isOEM1}
          status={status}
          capabilities={capabilities}
          trips={trips}
          tripsTotal={tripsTotal}
          safetyEvents={safetyEvents}
          maintenanceAlerts={maintenanceAlerts}
          hasMoreMaintenanceAlerts={hasMoreMaintenanceAlerts}
          recalls={recalls}
          latestTelemetry={latestTelemetry}
          lastTripDetails={lastTripDetails}
          loadingLastTrip={loadingLastTrip}
        />
      ),
    },
    'trips-safety': { label: 'Trips & Safety', content: <TripsSafetyTab vehicleId={vid} tripsTotal={tripsTotal} /> },
    diagnostics: {
      label: 'Diagnostics',
      content: (
        <DiagnosticsTab
          vehicleId={vid}
          vehicle={vehicleData}
          recordedActiveDtcs={recordedActiveDtcs}
          capabilities={capabilities}
          isAdmin={isAdmin}
          isOperator={isOperator}
          maintenanceAlerts={maintenanceAlerts}
        />
      ),
    },
    'service-recalls': {
      label: 'Service & Recalls',
      content: (
        <ServiceRecallsTab
          vehicleId={vid}
          vehicle={vehicleData}
          maintenanceAlerts={maintenanceAlerts}
          hasMoreMaintenanceAlerts={hasMoreMaintenanceAlerts}
          recalls={recalls}
          coverageLookup={coverageLookup}
          canWrite={canWrite}
          selectedAlerts={selectedServiceAlerts}
          onSelectionChange={setSelectedServiceAlerts}
          // Security review Cycle 3 S1: a reader's tab gets no handler that opens
          // the scheduling modal, not only a hidden button.
          onSchedule={canWrite ? () => setScheduleModalVisible(true) : undefined}
        />
      ),
    },
    cost: {
      label: 'Cost',
      content: <VehicleCostTab vehicleIdProp={vid} />,
    },
    commands: {
      label: 'Remote Commands',
      content: (
        <CommandsTab
          vehicleId={vid}
          vehicle={vehicleData}
          isOEM1={isOEM1}
          canWrite={canWrite}
          capabilities={capabilities}
          latestTelemetry={latestTelemetry}
          onRefreshTelemetry={refreshLatestTelemetry}
        />
      ),
    },
    details: {
      label: 'Details',
      content: (
        <DetailsTab vehicleId={vid} vehicle={vehicleData} isOEM1={isOEM1} canRefreshOEM1={canRefreshOEM1} canWrite={canWrite} locations={fleetLocations} capabilities={capabilities} />
      ),
    },
    simulation: { label: 'Simulation', content: <SimulationTab vehicleId={vid} vehicle={vehicleData} onCertificateProvisioned={() => { setCertificateProvisionedFor(vid); void fetchVehicleData({ silent: true }); }} agent={agent} agentCapability={capabilities.agent} /> },
  };

  return (
    <Container>
      <SpaceBetween size="l">
        <VehicleDetailHeader
          vehicleId={vid}
          vehicle={vehicleData}
          latestTelemetry={latestTelemetry}
          status={status}
          capabilities={capabilities}
          attention={attention}
          canWrite={canWrite}
          onSelectTab={setActiveTab}
          onScheduleService={() => setScheduleModalVisible(true)}
          onUnenroll={() => setUnenrollVisible(true)}
          onMoveFleet={canWrite ? () => setMoveFleetVisible(true) : undefined}
          onToggleAgent={() => void agent.toggle()}
          agentBusy={agent.loading}
          locationLabel={assignedLocationLabel(fleetLocations, vehicleData.locationId)}
          lastTripEndedAt={trips.length > 0 ? (parseTimestampMs(trips[0]?.endTime) ?? null) : null}
        />
        {capabilities.offersAgent && agent.error && (
          <Alert type="error" dismissible onDismiss={agent.clearError} data-testid="agent-error">
            {agent.error}
          </Alert>
        )}
        <GroundingBanner
          recalls={recalls}
          vehicleId={vid}
          canReturnToService={canWrite}
          onReturned={() => void fetchVehicleData()}
        />
        <Tabs
          activeTabId={currentTab}
          onChange={({ detail }) => setActiveTab(detail.activeTabId as VehicleDetailTabId)}
          tabs={availableTabs.map((id) => ({ id, label: tabContent[id].label, content: tabContent[id].content }))}
        />
        {canWrite && (
          <ScheduleServiceModal
            visible={scheduleModalVisible}
            onDismiss={() => setScheduleModalVisible(false)}
            vehicleId={vid}
            vin={vehicleData.vin}
            selectedAlerts={selectedServiceAlerts}
            onScheduled={() => { setSelectedServiceAlerts([]); void fetchVehicleData({ silent: true }); }}
          />
        )}
        {/* Mounted only while open: the modal renders its body (SKU, counts)
            even when hidden, and opening it fresh resets its state. */}
        {canWrite && isOEM1 && unenrollVisible && (
          <BulkUnenrollModal
            visible={unenrollVisible}
            vehicles={[vehicleData as unknown as VehicleItem]}
            fleetId={vehicleData.fleetId}
            fleetName={vehicleData.fleetName || vehicleData.fleetId}
            onDismiss={() => setUnenrollVisible(false)}
            onSuccess={() => {
              setUnenrollVisible(false);
              void fetchVehicleData();
            }}
          />
        )}
        {canWrite && moveFleetVisible && (
          <MoveFleetModal
            visible={moveFleetVisible}
            vehicleId={vid}
            currentFleetId={vehicleData.fleetId}
            // Admins may move to any fleet; an operator only into fleets they hold.
            allowedTargetFleetIds={isAdmin ? null : role.fleetIds}
            onDismiss={() => setMoveFleetVisible(false)}
            onSuccess={() => {
              setMoveFleetVisible(false);
              void fetchVehicleData();
            }}
          />
        )}
      </SpaceBetween>
    </Container>
  );
};

export default VehicleDetailView;
