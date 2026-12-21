// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Diagnostics tab: computes the fleet-scoped write gate then mounts
// VehicleDiagnosticsPanel (spec 2026-09-30-cms-vehicle-detail-ia D3).
//
// Group 8 (spec 2026-09-29-dtc-clear-and-injection-truth-model):
//   canWrite = canMutateEnrollment(useUserRole(), vehicle.fleetId)
//   Passed to VehicleDiagnosticsPanel which threads it to DiagnosticsHealthStrip
//   and VehicleDTCsTable. The tab is the right place for this computation because
//   it already has vehicle.fleetId (VehicleMetadata) and useUserRole() gives the
//   fleet-scoped operator check that callerGroups alone could not express.
//   VehicleDetailView.tsx is NOT touched: isAdmin/isOperator props are kept for
//   backward compat but unused for the write gate (useUserRole() re-derives them).

import React from 'react';
import Alert from '@cloudscape-design/components/alert';
import type { VehicleCapabilities } from '../vehicleCapabilities';
import { NOT_LIVE_REASON } from '../vehicleCapabilities';
import VehicleDiagnosticsPanel from '../VehicleDiagnosticsPanel';
import CriticalEventsSection from './CriticalEventsSection';
import { useUserRole } from '@/auth/useUserRole';
import { canMutateEnrollment } from '../vehicleWriteGate';
import type { RecordedDtc } from '../../../../utils/dispatchDtcs';
import type { VehicleMetadata, MaintenanceAlert } from '../vehicleDetailTypes';

export interface DiagnosticsTabProps {
  vehicleId: string;
  vehicle: VehicleMetadata;
  /** This vehicle's ACTIVE DTCs, for dispatch evidence (FG3); undefined until loaded. */
  recordedActiveDtcs: RecordedDtc[] | undefined;
  /** What the page may show and offer (vehicleCapabilities); the page always passes it. */
  capabilities?: VehicleCapabilities;
  /** Kept for backward compat with VehicleDetailView.tsx — not used for the write gate. */
  isAdmin?: boolean;
  /** Kept for backward compat with VehicleDetailView.tsx — not used for the write gate. */
  isOperator?: boolean;
  /** The vehicle's maintenance alerts; CriticalEventsSection groups a P2 low-pressure alert
   *  under the open tire episode for the same wheel (critical events stage 2 D4). */
  maintenanceAlerts?: readonly MaintenanceAlert[];
}

const DiagnosticsTab: React.FC<DiagnosticsTabProps> = ({ vehicleId, vehicle, recordedActiveDtcs, capabilities, maintenanceAlerts }) => {
  const role = useUserRole();
  const canWrite = canMutateEnrollment(role, vehicle.fleetId);

  // Live fault read, clear and diagnostic sessions (issue
  // 2026-10-21-vehicle-page-no-tire-pressure). Gate on live state only — NOT on the
  // role. "Run diagnostic scan" and INERT "Run routine" are reads / non-destructive
  // tests, not writer-only commands. A reader (fleet-viewer) on a live connected car
  // must see them enabled; a writer on a history-only car sees them disabled.
  // Fail closed: absent capabilities → liveActions=false (not sending live data
  // is the safer default).
  const liveActions: boolean = capabilities != null && capabilities.liveActionsReason === null;
  // The reason to surface in the writer-only alert.
  const notLiveReason = capabilities?.liveActionsReason ?? NOT_LIVE_REASON;

  return (
    <>
      {/* A writer whose live controls are greyed out is told why, as visible text.
          Readers see no alert: they're offered no write controls at all. */}
      {canWrite && !liveActions && (
        <Alert type="info" data-testid="diagnostics-not-live">
          {notLiveReason}
        </Alert>
      )}
      <VehicleDiagnosticsPanel
        vehicleId={vehicleId}
        connectionStatus={vehicle.connectionStatus}
        vin={vehicle.vin}
        recordedActiveDtcs={recordedActiveDtcs}
        vehicleDataSource={vehicle.dataSource}
        canWrite={canWrite}
        liveActions={liveActions}
      />
      {/* Critical events (spec 2026-12-08-critical-events-engine T4.5): open episodes, the
          last 30 days and per-event input coverage. A read for every role; the route
          applies the vehicle routes' fleet scoping. */}
      <CriticalEventsSection vehicleId={vehicleId} maintenanceAlerts={maintenanceAlerts} />
    </>
  );
};

export default DiagnosticsTab;
