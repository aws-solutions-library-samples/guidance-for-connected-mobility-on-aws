// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// What the vehicle detail page may show and offer, computed in ONE place (issue
// 2026-10-21-vehicle-page-no-tire-pressure; design approved by the user 2026-10-21).
// Every panel and action on the page asks this function rather than deciding for itself.
//
// Three inputs, each for its own job:
// - Fleet type (the fleet record's `fleetType`) decides business sections: rental cars get
//   move history; other fleets get their assigned location only. It never decides live:
//   the roster mixes fleets, and a real fleet's connectivity is per car.
// - The car's own live state (`deriveLiveState`) decides live values and live actions
//   (remote commands; live fault read, clear and diagnostic sessions).
// - The role (the page's one write gate, `canMutateEnrollment`) decides writes.
//
// Fail safe: an unknown fleet type gets no rental sections; an unknown live state is History
// only, with live actions greyed out. A greyed-out action carries the reason the page shows
// as visible text.

import { canMutateEnrollment } from './vehicleWriteGate';
import type { VehicleLiveState } from './vehicleStatus';

export type FleetKind = 'rental' | 'delivery' | 'field' | 'public' | 'unknown';

const KNOWN_FLEET_KINDS: ReadonlySet<string> = new Set(['rental', 'delivery', 'field', 'public']);
const LIVE_STATES: ReadonlySet<string> = new Set(['live', 'live-off-duty', 'history-only']);

export const FLEET_KIND_LABEL: Record<FleetKind, string> = {
  rental: 'Rental',
  delivery: 'Delivery',
  field: 'Field service',
  public: 'Public',
  unknown: 'Type not set',
};

export const NOT_LIVE_REASON = "This vehicle isn't sending live data.";
export const OFF_DUTY_REASON =
  "This vehicle isn't sending live data right now. It's on the live tier and sends while it's on duty.";
export const READ_ONLY_REASON =
  "Read-only for you. Actions are available to platform admins and to fleet operators of this vehicle's fleet.";
export const UNENROLL_NOT_OFFERED_REASON = 'Unenroll applies to partner-enrolled (OEM1) vehicles only.';

// Start/Stop agent in the Actions menu (user go 2026-10-22): the Simulation tab's Start Agent, which
// starts the car's FleetWise agent on the simulator.
export const AGENT_LIVE_TIER_REASON =
  "This vehicle is on the live tier; its drives are scheduled, so an agent can't be started by hand.";
export const AGENT_ROSTER_UNKNOWN_REASON =
  "Couldn't check whether this vehicle is on the live tier, so an agent can't be started now.";
export const AGENT_NO_CERTIFICATE_REASON =
  'This vehicle has no IoT certificate. Provision one on the Simulation tab.';
export const SIMULATOR_OFFLINE_REASON = 'Simulator is offline.';
export const SIMULATOR_CHECKING_REASON = 'Checking the simulator…';
export const AGENT_NOT_ONBOARD_REASON = "Only vehicles that report their own telemetry run an onboard agent.";

/** The text behind the header's "History only" info link. */
export const HISTORY_ONLY_INFO =
  "This vehicle isn't sending live data. Its values come from its recorded trips, service and " +
  'health history, each shown with the date it was recorded. Live values and live actions need a ' +
  'vehicle that is sending live data.';

export interface Capability {
  enabled: boolean;
  /** Why it is disabled, worded for the operator; null when enabled. */
  reason: string | null;
}

export type SimulatorState = 'checking' | 'reachable' | 'offline';

export interface AgentCapability extends Capability {
  /** Start agent when none runs for this car; Stop agent while one does. */
  action: 'start' | 'stop';
}

export interface VehicleCapabilities {
  fleetKind: FleetKind;
  liveState: VehicleLiveState;
  /** platform-admin, or a fleet-operator of this vehicle's fleet. */
  canWrite: boolean;
  /** Live values only when the car is sending now; otherwise last known values with their date. */
  showsLiveValues: boolean;
  /** The visible reason live actions are greyed out; null when the car is live. */
  liveActionsReason: string | null;
  /** Rebalancing move history: rental fleets only. */
  showMoveHistory: boolean;
  remoteCommands: Capability;
  /** Live fault read, clear and diagnostic sessions. Fault history stays readable. */
  liveDiagnostics: Capability;
  scheduleService: Capability;
  moveFleet: Capability;
  unenroll: Capability;
  /** Start/Stop agent is in the Actions menu at all: writers on onboard cars (as the Simulation tab). */
  offersAgent: boolean;
  agent: AgentCapability;
}

export interface VehicleCapabilityInputs {
  /** The vehicle response's `fleetType`. */
  fleetType: unknown;
  fleetId: string | null | undefined;
  liveState: VehicleLiveState;
  role: { isAdmin: boolean; isOperator: boolean; fleetIds: string[] };
  /** Unenroll has a handler only for OEM1 vehicles (BulkUnenrollModal). */
  isOEM1: boolean;
  /** The car reports its own telemetry (`isOnboard`), so it can run an onboard agent. */
  onboard?: boolean;
  /** The vehicle response's `hasCertificate`; only an explicit false means no certificate. */
  hasCertificate?: boolean;
  /** The vehicle response's `liveTier` (`{onRoster: boolean}`, or null when the roster read failed). */
  liveTier?: unknown;
  simulator?: SimulatorState;
  agentRunning?: boolean;
}

export function fleetKindOf(fleetType: unknown): FleetKind {
  if (typeof fleetType !== 'string') return 'unknown';
  const kind = fleetType.trim().toLowerCase();
  return KNOWN_FLEET_KINDS.has(kind) ? (kind as FleetKind) : 'unknown';
}

const ENABLED: Capability = { enabled: true, reason: null };
const disabled = (reason: string): Capability => ({ enabled: false, reason });

function agentCapability(input: VehicleCapabilityInputs, canWrite: boolean): AgentCapability {
  if (!canWrite) return { action: 'start', enabled: false, reason: READ_ONLY_REASON };
  if (input.onboard !== true) return { action: 'start', enabled: false, reason: AGENT_NOT_ONBOARD_REASON };
  const simulatorReason =
    input.simulator === 'reachable' ? null : input.simulator === 'offline' ? SIMULATOR_OFFLINE_REASON : SIMULATOR_CHECKING_REASON;
  // Stopping a running agent needs only the simulator: a car that joined the live tier after an agent
  // was started by hand can still have it stopped.
  if (input.agentRunning === true) return { action: 'stop', enabled: simulatorReason == null, reason: simulatorReason };
  const lt = input.liveTier;
  const onRoster =
    lt != null && typeof lt === 'object' && !Array.isArray(lt) && typeof (lt as { onRoster?: unknown }).onRoster === 'boolean'
      ? (lt as { onRoster: boolean }).onRoster
      : null;
  const reason =
    onRoster === null ? AGENT_ROSTER_UNKNOWN_REASON
      : onRoster ? AGENT_LIVE_TIER_REASON
        : input.hasCertificate === false ? AGENT_NO_CERTIFICATE_REASON
          : simulatorReason;
  return { action: 'start', enabled: reason == null, reason };
}

export function vehicleCapabilities(input: VehicleCapabilityInputs): VehicleCapabilities {
  const fleetKind = fleetKindOf(input.fleetType);
  const liveState: VehicleLiveState = LIVE_STATES.has(input.liveState) ? input.liveState : 'history-only';
  const canWrite = canMutateEnrollment(input.role, input.fleetId);

  const liveActionsReason =
    liveState === 'live' ? null : liveState === 'live-off-duty' ? OFF_DUTY_REASON : NOT_LIVE_REASON;
  const liveAction: Capability = !canWrite
    ? disabled(READ_ONLY_REASON)
    : liveActionsReason != null
      ? disabled(liveActionsReason)
      : ENABLED;
  const write: Capability = canWrite ? ENABLED : disabled(READ_ONLY_REASON);

  return {
    fleetKind,
    liveState,
    canWrite,
    showsLiveValues: liveState === 'live',
    liveActionsReason,
    showMoveHistory: fleetKind === 'rental',
    remoteCommands: { ...liveAction },
    liveDiagnostics: { ...liveAction },
    scheduleService: { ...write },
    moveFleet: { ...write },
    unenroll: !canWrite ? disabled(READ_ONLY_REASON) : input.isOEM1 ? { ...ENABLED } : disabled(UNENROLL_NOT_OFFERED_REASON),
    offersAgent: canWrite && input.onboard === true,
    agent: agentCapability(input, canWrite),
  };
}
