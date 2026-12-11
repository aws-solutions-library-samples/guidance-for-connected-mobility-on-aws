// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Remote Commands tab (spec 2026-09-30-cms-vehicle-detail-ia D3).
//
// The panels are mounted only for a caller who may write to this vehicle (D4):
// platform-admin, or a fleet-operator whose `custom:fleetIds` holds its fleet.
// `OEM1RemoteCommandsPanel` has no persona gate of its own, and
// `RemoteCommandsPanel`'s gate checks the group but not the fleet, so without
// this gate a fleet-viewer saw Lock / Unlock / Remote Start on OEM1 vehicles and
// an operator of another fleet got the command palette (review Cycle 5).
//
// `onRefreshTelemetry` keeps Vehicle State fresh on a 5s cadence only while this
// tab is mounted (issue 2026-08-03-vehicle-state-panel-not-polled). The poll is
// owned HERE — not inside the individual panels — so both the OEM1 and non-OEM1
// paths share the same interval, and both pause when the browser page is hidden
// (document.visibilityState !== 'visible'). Unmounting the tab (tab-switch)
// clears the interval via the effect's cleanup. Task 6.2.

import React, { useEffect, useState } from 'react';
import type { VehicleCapabilities } from '../vehicleCapabilities';
import { NOT_LIVE_REASON } from '../vehicleCapabilities';
import { Alert, SpaceBetween } from '@cloudscape-design/components';
import RemoteCommandsPanel from '../RemoteCommandsPanel';
import OEM1RemoteCommandsPanel from '../OEM1RemoteCommandsPanel';
import type { LatestTelemetry, VehicleMetadata } from '../vehicleDetailTypes';
import LastKnownStateSection from './LastKnownStateSection';

export const TELEMETRY_POLL_MS = 5_000;

export interface CommandsTabProps {
  vehicleId: string;
  vehicle: VehicleMetadata;
  isOEM1: boolean;
  /** platform-admin, or fleet-operator on this vehicle's fleet. */
  canWrite: boolean;
  /** What the page may show and offer (vehicleCapabilities); the page always passes it. */
  capabilities?: VehicleCapabilities;
  latestTelemetry: LatestTelemetry;
  onRefreshTelemetry: () => Promise<void>;
}

export const COMMANDS_READ_ONLY_TEXT =
  "Remote commands are available to platform admins and to fleet operators of this vehicle's fleet. This view is read-only for you.";

const CommandsTab: React.FC<CommandsTabProps> = ({ vehicleId, vehicle, isOEM1, canWrite, capabilities, latestTelemetry, onRefreshTelemetry }) => {
  const [refreshing, setRefreshing] = useState(false);

  // Remote commands are enabled only when the vehicle is live (connected + on roster)
  // AND the caller may write. Missing capabilities is treated as not enabled (fail-closed).
  const remoteEnabled = capabilities?.remoteCommands.enabled === true;

  // 5-second Vehicle State poll while this tab is mounted.
  //
  // Design: CommandsTab owns the poll so the same interval, pause logic, and
  // cleanup serve both the OEM1 and non-OEM1 paths. RemoteCommandsPanel
  // receives `latestTelemetry` (state held by VehicleDetailView) and the
  // `refreshing` flag driven by this effect.
  //
  // OEM1 vehicles: the Vehicle State panel is NOT shown for OEM1 vehicles and
  // the poll is NOT started. None of the fields the panel reads are populated
  // by the OEM1 ingestion path (`allDoorsLocked`, `door*Locked`, etc.), so the
  // panel always renders its "no live state" empty state, and the simulation
  // prompt it carries is unreachable for offboard vehicles.
  // Review Cycle 10b W1 / spec 2026-09-30-cms-vehicle-detail-ia.
  //
  // Capabilities gate: the poll runs only when remote commands are enabled
  // (live vehicle on the roster). A history-only or off-duty vehicle cannot
  // receive commands, so polling is wasteful and misleading.
  //
  // Visibility pause: when the browser page is backgrounded the interval still
  // fires but tick() short-circuits. When visible again, the visibilitychange
  // handler fires one immediate tick.
  useEffect(() => {
    if (!canWrite || isOEM1 || !remoteEnabled) return;
    let cancelled = false;

    const tick = async () => {
      if (cancelled || document.visibilityState !== 'visible') return;
      setRefreshing(true);
      try {
        await onRefreshTelemetry();
      } finally {
        if (!cancelled) setRefreshing(false);
      }
    };

    // Immediate refresh on mount so the panel is fresh on tab-switch-in
    // (mount-time telemetry may be seconds to minutes old).
    tick();
    const id = setInterval(tick, TELEMETRY_POLL_MS);

    // Resume immediately when the page becomes visible again, so the
    // operator sees fresh state without waiting up to 5s.
    const onVisibilityChange = () => {
      if (!cancelled && document.visibilityState === 'visible') tick();
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    return () => {
      cancelled = true;
      clearInterval(id);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  // onRefreshTelemetry is a stable useCallback from VehicleDetailView; canWrite,
  // isOEM1, and remoteEnabled are primitive derivations from the vehicle record.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [canWrite, isOEM1, remoteEnabled, onRefreshTelemetry]);

  if (!canWrite) {
    return (
      <SpaceBetween size="m">
        <Alert type="info" data-testid="commands-read-only">
          {COMMANDS_READ_ONLY_TEXT}
        </Alert>
        {/* Read-only callers still see template status and signal values (spec D11). */}
        <LastKnownStateSection vehicleId={vehicleId} canWrite={false} />
      </SpaceBetween>
    );
  }

  // Writer, but vehicle is not live (history-only or off-duty): show the reason
  // and render the panel with every command button disabled. Vehicle State (last
  // known values) remains visible so the operator has context.
  if (!remoteEnabled) {
    const reason = capabilities?.remoteCommands.reason ?? NOT_LIVE_REASON;
    // OEM1 vehicles do not use FWE, so no LKS section.
    if (isOEM1) {
      return (
        <SpaceBetween size="m">
          <Alert type="info" data-testid="commands-not-live">
            {reason}
          </Alert>
          <OEM1RemoteCommandsPanel vin={vehicle.vin || vehicleId} disabled={true} />
        </SpaceBetween>
      );
    }
    return (
      <SpaceBetween size="m">
        <Alert type="info" data-testid="commands-not-live">
          {reason}
        </Alert>
        <RemoteCommandsPanel
          vehicleId={vehicleId}
          connectionStatus={vehicle.connectionStatus}
          latestTelemetry={latestTelemetry}
          refreshing={refreshing}
          disabled={true}
        />
        <LastKnownStateSection vehicleId={vehicleId} canWrite={canWrite} />
      </SpaceBetween>
    );
  }

  if (isOEM1) {
    return (
      <OEM1RemoteCommandsPanel vin={vehicle.vin || vehicleId} />
    );
  }

  return (
    <SpaceBetween size="l">
      <RemoteCommandsPanel
        vehicleId={vehicleId}
        connectionStatus={vehicle.connectionStatus}
        latestTelemetry={latestTelemetry}
        refreshing={refreshing}
      />
      <LastKnownStateSection vehicleId={vehicleId} canWrite={canWrite} />
    </SpaceBetween>
  );
};

export default CommandsTab;
