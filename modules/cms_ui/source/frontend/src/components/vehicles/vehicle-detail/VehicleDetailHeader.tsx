// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Vehicle detail header: identity, one status line, one attention row and one
// action bar (spec 2026-09-30-cms-vehicle-detail-ia D4, Task 4.4).
// Reworked by issue 2026-10-21-vehicle-page-no-tire-pressure: title = make/model/year;
// identity starts with the VIN; the fleet shows its type when known; one connection badge
// (Live / Live, off duty / History only, with an info link for History only); ONE Actions
// menu whose items are enabled and explained by the page's capability function.

import React from 'react';
import type { VehicleCapabilities } from './vehicleCapabilities';
import { FLEET_KIND_LABEL, HISTORY_ONLY_INFO } from './vehicleCapabilities';
import { useNavigate } from 'react-router-dom';
import {
  Badge,
  Box,
  ButtonDropdown,
  Header,
  Popover,
  SpaceBetween,
  StatusIndicator,
} from '@cloudscape-design/components';
import Link from '@cloudscape-design/components/link';
import { UI_ROUTES } from '../../../utils/constants';
import type {
  DtcSeverityCounts,
  LatestTelemetry,
  MaintenanceAlert,
  RecallLookup,
  VehicleMetadata,
} from './vehicleDetailTypes';
import { formatLastSeen, LIVE_STATE_LABEL, parseTimestampMs, type VehicleStatus, deriveSourceLine } from './vehicleStatus';
import type { VehicleDetailTabId } from './tabRedirects';

/** "Maintenance due within N days" (D4 attention pill 4). */
export const MAINTENANCE_DUE_WINDOW_DAYS = 14;

const ACTIVE_MAINTENANCE_STATUSES = new Set(['OPEN', 'IN_PROGRESS', 'SCHEDULED']);

/**
 * Not-completed maintenance items whose due date is on or before
 * now + `windowDays` (overdue items count). Items with no parseable due date are
 * not counted: nothing says when they are due.
 */
export function countMaintenanceDue(
  alerts: MaintenanceAlert[],
  nowMs: number,
  windowDays: number = MAINTENANCE_DUE_WINDOW_DAYS,
): number {
  const limit = nowMs + windowDays * 86_400_000;
  return alerts.filter((a) => {
    const status = a.status ? String(a.status).toUpperCase() : '';
    if (status && !ACTIVE_MAINTENANCE_STATUSES.has(status)) return false;
    // dueDate is epoch ms from Flink and the seeds (a DynamoDB Number), an ISO
    // string on older rows.
    const due = parseTimestampMs(a.dueDate);
    return due != null && due <= limit;
  }).length;
}

export interface AttentionInputs {
  faults: Pick<DtcSeverityCounts, 'critical' | 'high'>;
  recalls: RecallLookup;
  /** Result of showTelemetryPill: true = "not being collected" pill, null = "Couldn't verify", false/undefined = no pill. */
  telemetryCampaign: boolean | null | undefined;
  maintenanceDue: number;
}

export interface AttentionItem {
  id: 'faults' | 'recalls' | 'telemetry' | 'maintenance';
  testId: string;
  label: string;
  color: React.ComponentProps<typeof Badge>['color'];
  tab: VehicleDetailTabId;
}

function plural(n: number, one: string, many: string): string {
  return n === 1 ? one : many;
}

/** The pills to show, in D4's fixed order. Empty when nothing needs attention. */
export function computeAttentionItems(input: AttentionInputs): AttentionItem[] {
  const items: AttentionItem[] = [];
  const { critical, high } = input.faults;
  if (critical + high > 0) {
    const parts = [critical > 0 ? `${critical} critical` : '', high > 0 ? `${high} high` : ''].filter(Boolean);
    items.push({
      id: 'faults',
      testId: 'attention-faults',
      label: `${parts.join(', ')} ${plural(critical + high, 'fault', 'faults')}`,
      color: critical > 0 ? 'red' : 'severity-high',
      tab: 'diagnostics',
    });
  }
  if (input.recalls.known && input.recalls.openCount > 0) {
    const n = input.recalls.openCount;
    items.push({
      id: 'recalls',
      testId: 'attention-recalls',
      label: `${n} open ${plural(n, 'recall', 'recalls')}`,
      color: 'severity-high',
      tab: 'service-recalls',
    });
  }
  // Three states. telemetryCampaign is the result of showTelemetryPill:
  // true = pill (campaign absent), null = "Couldn't verify", false/undefined = no pill.
  if (input.telemetryCampaign === true) {
    items.push({
      id: 'telemetry',
      testId: 'attention-telemetry-missing',
      label: 'Telemetry not being collected',
      color: 'severity-medium',
      tab: 'details',
    });
  } else if (input.telemetryCampaign === null) {
    items.push({
      id: 'telemetry',
      testId: 'attention-telemetry-unknown',
      label: "Couldn't verify telemetry campaign",
      color: 'blue',
      tab: 'details',
    });
  }
  if (input.maintenanceDue > 0) {
    const n = input.maintenanceDue;
    items.push({
      id: 'maintenance',
      testId: 'attention-maintenance',
      label: `${n} maintenance ${plural(n, 'item', 'items')} due within ${MAINTENANCE_DUE_WINDOW_DAYS} days`,
      color: 'severity-medium',
      tab: 'service-recalls',
    });
  }
  return items;
}

/**
 * One horizontal band of pills. Renders nothing at all when no pill applies:
 * an empty row is not an "all clear", and the page never says one.
 */
export const AttentionRow: React.FC<{
  input: AttentionInputs;
  onSelectTab: (tab: VehicleDetailTabId) => void;
}> = ({ input, onSelectTab }) => {
  const items = computeAttentionItems(input);
  if (items.length === 0) return null;
  return (
    <div data-testid="attention-row" style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
      {items.map((item) => (
        <span
          key={item.testId}
          data-testid={item.testId}
          role="button"
          tabIndex={0}
          onClick={() => onSelectTab(item.tab)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') onSelectTab(item.tab);
          }}
          style={{ cursor: 'pointer' }}
        >
          <Badge color={item.color}>{item.label}</Badge>
        </span>
      ))}
    </div>
  );
};

/**
 * Status badge from status.liveState (LIVE_STATE_LABEL).
 * - live / live-off-duty: badge + "Last seen <time>" (data-testid="vehicle-last-seen")
 * - history-only: badge + small Popover with HISTORY_ONLY_INFO (no vehicle-last-seen)
 */
export const VehicleStatusLine: React.FC<{
  status: VehicleStatus;
  /** End time of the newest trip (spec § D2). Renders "Last trip ended <date>"
   *  for history-only cars. Nothing shown when null/absent. Must never be the
   *  device last-seen time — that is not a trip end. */
  lastTripEndedAt?: string | number | null;
}> = ({ status, lastTripEndedAt }) => {
  const liveState = status.liveState;
  const label = LIVE_STATE_LABEL[liveState];

  if (liveState === 'history-only') {
    return (
      <span data-testid="vehicle-status-line">
        <StatusIndicator type="stopped">{label}</StatusIndicator>
        {lastTripEndedAt != null && (
          <>
            {' · '}
            <span data-testid="vehicle-last-trip-ended">
              Last trip ended {new Date(lastTripEndedAt).toLocaleDateString()}
            </span>
          </>
        )}
        {' '}
        <span data-testid="history-only-info"><Popover
          content={HISTORY_ONLY_INFO}
          position="right"
          size="small"
          dismissButton={false}
          triggerType="custom"
        >
          <Link variant="info">info</Link>
        </Popover></span>
      </span>
    );
  }

  return (
    <span data-testid="vehicle-status-line">
      <StatusIndicator type={liveState === 'live' ? 'success' : 'pending'}>
        {label}
      </StatusIndicator>
      {' · '}
      <span data-testid="vehicle-last-seen">Last seen {formatLastSeen(status.lastSeenMs)}</span>
    </span>
  );
};

interface VehicleDetailHeaderProps {
  vehicleId: string;
  vehicle: VehicleMetadata;
  latestTelemetry: LatestTelemetry;
  status: VehicleStatus;
  /** What the page may show and offer (vehicleCapabilities); the page always passes it. */
  capabilities: VehicleCapabilities;
  attention: AttentionInputs;
  /** platform-admin, or fleet-operator on this vehicle's fleet. */
  canWrite: boolean;
  onSelectTab: (tab: VehicleDetailTabId) => void;
  onScheduleService: () => void;
  onUnenroll: () => void;
  /** Open the Move Fleet modal. Present only when `canWrite` is true. */
  onMoveFleet?: () => void;
  /** Start or stop this car's simulation agent (the page's useSimulationAgent). */
  onToggleAgent?: () => void;
  /** A start or stop is in flight: the item is greyed out until it answers. */
  agentBusy?: boolean;
  /**
   * The vehicle's assigned rebalancing location, named for the summary line
   * (VehicleLocationAndMoves `assignedLocationLabel`); nothing is shown when absent.
   */
  locationLabel?: string | null;
  /**
   * End time of the newest trip (`trips[0].endTime` from the page, sorted newest-first).
   * Renders "Last trip ended <date>" in the status line for history-only cars.
   * Nothing is shown when null/absent. Never the device last-seen time.
   */
  lastTripEndedAt?: string | number | null;
}

const VehicleDetailHeader: React.FC<VehicleDetailHeaderProps> = ({
  vehicleId,
  vehicle,
  latestTelemetry,
  status,
  capabilities,
  attention,
  canWrite,
  onSelectTab,
  onScheduleService,
  onUnenroll,
  onMoveFleet,
  onToggleAgent,
  agentBusy,
  locationLabel,
  lastTripEndedAt,
}) => {
  const navigate = useNavigate();
  const driverName = vehicle.currentDriverName || vehicle.driverAssigned || null;
  const driverId = vehicle.currentDriverId || null;
  const makeModel = [vehicle.year, vehicle.make, vehicle.model].filter(Boolean).join(' ');
  const cap = capabilities;

  // One Actions menu (issue 2026-10-21-vehicle-page-no-tire-pressure): every item is present;
  // an item that doesn't apply is disabled with the capability's reason. Without
  // capabilities nothing is enabled (fail closed); the page always passes them.
  const allowed = (c: { enabled: boolean } | undefined) => c?.enabled === true;
  const actionItems = [
    {
      id: 'schedule-service',
      text: 'Schedule service',
      disabled: !allowed(cap?.scheduleService),
      ...(cap?.scheduleService.reason ? { disabledReason: cap.scheduleService.reason } : {}),
    },
    {
      id: 'send-command',
      text: 'Send remote command',
      disabled: !allowed(cap?.remoteCommands),
      ...(cap?.remoteCommands.reason ? { disabledReason: cap.remoteCommands.reason } : {}),
    },
    {
      id: 'move-fleet',
      text: 'Move fleet',
      disabled: !allowed(cap?.moveFleet),
      ...(cap?.moveFleet.reason ? { disabledReason: cap.moveFleet.reason } : {}),
    },
    {
      id: 'unenroll',
      text: 'Unenroll',
      disabled: !allowed(cap?.unenroll),
      ...(cap?.unenroll.reason ? { disabledReason: cap.unenroll.reason } : {}),
    },
    // Start/Stop agent (user go 2026-10-22): only for writers on onboard cars, as the Simulation tab.
    ...(cap?.offersAgent
      ? [{
          id: 'agent',
          text: cap.agent.action === 'stop' ? 'Stop agent' : 'Start agent',
          disabled: !allowed(cap.agent) || agentBusy === true,
          ...(agentBusy
            ? { disabledReason: cap.agent.action === 'stop' ? 'Stopping the agent…' : 'Starting the agent…' }
            : cap.agent.reason ? { disabledReason: cap.agent.reason } : {}),
        }]
      : []),
    { id: 'edit', text: 'Edit vehicle' },
  ];

  return (
    <SpaceBetween size="s">
      <Header
        variant="h2"
        description={<VehicleStatusLine status={status} lastTripEndedAt={lastTripEndedAt} />}
        actions={
          canWrite ? (
            <ButtonDropdown
              data-testid="action-menu"
              items={actionItems}
              onItemClick={({ detail }) => {
                // A disabled item never fires; checked again here so a handler can't run
                // for an action the capability function refused.
                if (detail.id === 'schedule-service' && allowed(cap?.scheduleService)) onScheduleService();
                if (detail.id === 'send-command' && allowed(cap?.remoteCommands)) onSelectTab('commands');
                if (detail.id === 'move-fleet' && allowed(cap?.moveFleet)) onMoveFleet?.();
                if (detail.id === 'unenroll' && allowed(cap?.unenroll)) onUnenroll();
                if (detail.id === 'agent' && cap?.offersAgent && allowed(cap.agent) && agentBusy !== true) onToggleAgent?.();
                if (detail.id === 'edit')
                  navigate(`${UI_ROUTES.VEHICLE_EDIT}?vehicleId=${encodeURIComponent(vehicleId)}`);
              }}
            >
              Actions
            </ButtonDropdown>
          ) : undefined
        }
      >
        {makeModel || 'Vehicle'}
      </Header>
      <Box color="text-body-secondary" fontSize="body-s">
        <span data-testid="vehicle-identity">
          {'VIN '}
          {vehicle.vin || vehicleId}
          {vehicle.licensePlate ? <>{' · Plate '}{vehicle.licensePlate}</> : null}
          {' · Fleet '}
          {vehicle.fleetName || 'Unassigned'}
          {cap && cap.fleetKind !== 'unknown'
            ? <>{' · '}{FLEET_KIND_LABEL[cap.fleetKind]}</>
            : null}
          {locationLabel ? <>{' · Location '}{locationLabel}</> : null}
          {' · Driver '}
          {driverName && driverId ? (
            <Link
              data-testid="vehicle-driver-link"
              href={`/drivers/${encodeURIComponent(driverId)}`}
              onFollow={(e) => {
                e.preventDefault();
                navigate(`/drivers/${encodeURIComponent(driverId)}`);
              }}
            >
              {driverName}
            </Link>
          ) : (
            driverName || 'Unassigned'
          )}
          {/* Source line (spec 2026-10-22-vehicle-data-consistency § D5).
              Shown only when a data source is actively delivering; history-only
              cars show no source line — the connection badge already says so. */}
          {(() => {
            const sl = deriveSourceLine({
              dataSource: vehicle.dataSource,
              liveTier: vehicle.liveTier,
              onboardLastMsgAt: vehicle.onboardLastMsgAt,
              onboardLastMsgSource: vehicle.onboardLastMsgSource,
              feedLastMsgAt: vehicle.feedLastMsgAt,
            });
            if (!sl) return null;
            return (
              <span data-testid="vehicle-source-line">
                {' · '}{sl.primary}
                {sl.secondary ? ` · ${sl.secondary}` : null}
              </span>
            );
          })()}
        </span>
      </Box>
      <AttentionRow input={attention} onSelectTab={onSelectTab} />
    </SpaceBetween>
  );
};

export default VehicleDetailHeader;
