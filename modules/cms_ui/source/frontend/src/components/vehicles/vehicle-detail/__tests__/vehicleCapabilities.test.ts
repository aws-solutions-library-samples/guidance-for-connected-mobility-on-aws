// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// The vehicle page's one capability function (issue 2026-10-21-vehicle-page-no-tire-pressure):
// fleet type decides business sections, the car's own connection decides live parts, the
// role decides writes. Tested directly, rule by rule.

import { describe, expect, it } from 'vitest';
import {
  AGENT_LIVE_TIER_REASON,
  AGENT_NO_CERTIFICATE_REASON,
  AGENT_ROSTER_UNKNOWN_REASON,
  SIMULATOR_CHECKING_REASON,
  SIMULATOR_OFFLINE_REASON,
  FLEET_KIND_LABEL,
  NOT_LIVE_REASON,
  OFF_DUTY_REASON,
  READ_ONLY_REASON,
  UNENROLL_NOT_OFFERED_REASON,
  fleetKindOf,
  vehicleCapabilities,
} from '../vehicleCapabilities';
import { deriveLiveState, deriveVehicleStatus, type VehicleLiveState } from '../vehicleStatus';

const ADMIN = { isAdmin: true, isOperator: false, fleetIds: [] as string[] };
const OPERATOR = { isAdmin: false, isOperator: true, fleetIds: ['demo-rental-carshare'] };
const OTHER_OPERATOR = { isAdmin: false, isOperator: true, fleetIds: ['demo-field-service'] };
const VIEWER = { isAdmin: false, isOperator: false, fleetIds: [] as string[] };

const FLEET_TYPES: unknown[] = ['rental', 'delivery', 'field', 'public', 'carshare', '', null, undefined, 7, 'RENTAL '];
const LIVE_STATES: VehicleLiveState[] = ['live', 'live-off-duty', 'history-only'];

function caps(over: Partial<Parameters<typeof vehicleCapabilities>[0]> = {}) {
  return vehicleCapabilities({
    fleetType: 'delivery',
    fleetId: 'demo-rental-carshare',
    liveState: 'live',
    role: ADMIN,
    isOEM1: false,
    ...over,
  });
}

describe('deriveLiveState: the car\'s own connection decides live', () => {
  it('connected with a roster answer is Live, on the roster or not', () => {
    expect(deriveLiveState('connected', { onRoster: true })).toBe('live');
    expect(deriveLiveState('connected', { onRoster: false })).toBe('live');
  });

  it('on the roster but not sending is Live, off duty', () => {
    expect(deriveLiveState('disconnected', { onRoster: true })).toBe('live-off-duty');
    expect(deriveLiveState(null, { onRoster: true })).toBe('live-off-duty');
  });

  it('not on the roster and not sending is History only', () => {
    expect(deriveLiveState('disconnected', { onRoster: false })).toBe('history-only');
    expect(deriveLiveState(null, { onRoster: false })).toBe('history-only');
  });

  it('a missing or malformed roster answer fails safe to History only, even when connected', () => {
    for (const answer of [undefined, null, {}, { onRoster: 'true' }, { onRoster: 1 }, 'live', []]) {
      expect(deriveLiveState('connected', answer)).toBe('history-only');
      expect(deriveLiveState('disconnected', answer)).toBe('history-only');
    }
  });

  it('deriveVehicleStatus carries the live state from the API fields', () => {
    const s = deriveVehicleStatus({ connectionStatus: 'Connected', lastSeenAt: 1_700_000_000_000, liveTier: { onRoster: true } }, null);
    expect(s.liveState).toBe('live');
    const h = deriveVehicleStatus({ connectionStatus: 'connected', lastSeenAt: 1_700_000_000_000 }, null);
    expect(h.liveState).toBe('history-only');
  });
});

describe('fleetKindOf', () => {
  it('reads the four fleet types and nothing else', () => {
    expect(fleetKindOf('rental')).toBe('rental');
    expect(fleetKindOf('delivery')).toBe('delivery');
    expect(fleetKindOf('field')).toBe('field');
    expect(fleetKindOf('public')).toBe('public');
    expect(fleetKindOf('Rental')).toBe('rental');
    for (const t of ['carshare', '', null, undefined, 7, {}, 'rental-fleet']) expect(fleetKindOf(t)).toBe('unknown');
  });

  it('labels every kind', () => {
    expect(FLEET_KIND_LABEL).toEqual({
      rental: 'Rental',
      delivery: 'Delivery',
      field: 'Field service',
      public: 'Public',
      unknown: 'Type not set',
    });
  });
});

describe('fleet type never decides live', () => {
  it('live parts depend only on the live state and the role, for every fleet type', () => {
    for (const liveState of LIVE_STATES) {
      const expected = caps({ fleetType: 'delivery', liveState });
      for (const fleetType of FLEET_TYPES) {
        const got = caps({ fleetType, liveState });
        expect(got.liveState).toBe(liveState);
        expect(got.showsLiveValues).toBe(expected.showsLiveValues);
        expect(got.liveActionsReason).toBe(expected.liveActionsReason);
        expect(got.remoteCommands).toEqual(expected.remoteCommands);
        expect(got.liveDiagnostics).toEqual(expected.liveDiagnostics);
      }
    }
  });
});

describe('live actions', () => {
  it('a live car offers remote commands and live diagnostics to a writer', () => {
    const c = caps({ liveState: 'live' });
    expect(c.showsLiveValues).toBe(true);
    expect(c.liveActionsReason).toBeNull();
    expect(c.remoteCommands).toEqual({ enabled: true, reason: null });
    expect(c.liveDiagnostics).toEqual({ enabled: true, reason: null });
  });

  it('a history-only car greys out live actions with the visible reason', () => {
    const c = caps({ liveState: 'history-only' });
    expect(c.showsLiveValues).toBe(false);
    expect(c.liveActionsReason).toBe(NOT_LIVE_REASON);
    expect(c.remoteCommands).toEqual({ enabled: false, reason: NOT_LIVE_REASON });
    expect(c.liveDiagnostics).toEqual({ enabled: false, reason: NOT_LIVE_REASON });
  });

  it('an off-duty car greys out live actions with the off-duty reason', () => {
    const c = caps({ liveState: 'live-off-duty' });
    expect(c.showsLiveValues).toBe(false);
    expect(c.liveActionsReason).toBe(OFF_DUTY_REASON);
    expect(c.remoteCommands).toEqual({ enabled: false, reason: OFF_DUTY_REASON });
    expect(c.liveDiagnostics).toEqual({ enabled: false, reason: OFF_DUTY_REASON });
  });

  it('an unknown live state value fails safe to History only', () => {
    const c = caps({ liveState: 'connected' as unknown as VehicleLiveState });
    expect(c.liveState).toBe('history-only');
    expect(c.showsLiveValues).toBe(false);
    expect(c.remoteCommands.enabled).toBe(false);
    expect(c.liveDiagnostics.enabled).toBe(false);
  });

  it('a reader is never offered live actions, even on a live car, and is told why', () => {
    for (const role of [VIEWER, OTHER_OPERATOR]) {
      const c = caps({ liveState: 'live', role });
      expect(c.canWrite).toBe(false);
      expect(c.remoteCommands).toEqual({ enabled: false, reason: READ_ONLY_REASON });
      expect(c.liveDiagnostics).toEqual({ enabled: false, reason: READ_ONLY_REASON });
    }
  });
});

describe('write actions follow the page write gate', () => {
  it('an operator of this fleet and an admin may schedule service and move fleet on any car', () => {
    for (const role of [ADMIN, OPERATOR]) {
      for (const liveState of LIVE_STATES) {
        const c = caps({ role, liveState });
        expect(c.canWrite).toBe(true);
        expect(c.scheduleService).toEqual({ enabled: true, reason: null });
        expect(c.moveFleet).toEqual({ enabled: true, reason: null });
      }
    }
  });

  it('a reader gets every write disabled with the read-only reason', () => {
    for (const role of [VIEWER, OTHER_OPERATOR]) {
      const c = caps({ role, isOEM1: true });
      expect(c.scheduleService).toEqual({ enabled: false, reason: READ_ONLY_REASON });
      expect(c.moveFleet).toEqual({ enabled: false, reason: READ_ONLY_REASON });
      expect(c.unenroll).toEqual({ enabled: false, reason: READ_ONLY_REASON });
    }
  });

  it('a fleetless car is read-only to an operator', () => {
    expect(caps({ role: OPERATOR, fleetId: '' }).canWrite).toBe(false);
    expect(caps({ role: OPERATOR, fleetId: null }).canWrite).toBe(false);
  });

  it('unenroll is offered only for OEM1 vehicles', () => {
    expect(caps({ isOEM1: true }).unenroll).toEqual({ enabled: true, reason: null });
    expect(caps({ isOEM1: false }).unenroll).toEqual({ enabled: false, reason: UNENROLL_NOT_OFFERED_REASON });
  });
});

describe('business sections follow the fleet type', () => {
  it('move history only for a rental fleet', () => {
    expect(caps({ fleetType: 'rental' }).showMoveHistory).toBe(true);
    for (const fleetType of FLEET_TYPES.filter((t) => t !== 'rental' && t !== 'RENTAL ')) {
      expect(caps({ fleetType }).showMoveHistory).toBe(false);
    }
  });

  it('an unknown fleet type fails safe: no rental sections', () => {
    const c = caps({ fleetType: undefined });
    expect(c.fleetKind).toBe('unknown');
    expect(c.showMoveHistory).toBe(false);
  });

  it('move history does not depend on the live state or the role', () => {
    for (const liveState of LIVE_STATES) {
      for (const role of [ADMIN, VIEWER]) {
        expect(caps({ fleetType: 'rental', liveState, role }).showMoveHistory).toBe(true);
      }
    }
  });
});

// ── Start/Stop agent (user go 2026-10-22) ────────────────────────────────────
// Offered to writers on onboard cars, as the Simulation tab is. Greyed out with the reason when the
// car has no certificate, is on the live tier (or that can't be checked), or the simulator is offline.

describe('Start/Stop agent', () => {
  type AgentInput = Partial<Parameters<typeof vehicleCapabilities>[0]>;
  const agent = (over: AgentInput = {}) =>
    caps({
      onboard: true,
      hasCertificate: true,
      liveTier: { onRoster: false },
      simulator: 'reachable',
      agentRunning: false,
      ...over,
    });

  it('a writer on an onboard car with a certificate, off the live tier, simulator up: Start agent enabled', () => {
    const c = agent();
    expect(c.offersAgent).toBe(true);
    expect(c.agent).toEqual({ action: 'start', enabled: true, reason: null });
  });

  it('only writers on onboard cars are offered it', () => {
    expect(agent({ onboard: false }).offersAgent).toBe(false);
    expect(agent({ onboard: false }).agent.enabled).toBe(false);
    for (const role of [VIEWER, OTHER_OPERATOR]) {
      const c = agent({ role });
      expect(c.offersAgent).toBe(false);
      expect(c.agent).toEqual({ action: 'start', enabled: false, reason: READ_ONLY_REASON });
    }
    expect(agent({ role: OPERATOR }).offersAgent).toBe(true);
  });

  it('a car on the live tier: greyed out, its drives are scheduled', () => {
    expect(agent({ liveTier: { onRoster: true } }).agent).toEqual({
      action: 'start', enabled: false, reason: AGENT_LIVE_TIER_REASON,
    });
  });

  it('a roster answer that is missing or malformed fails safe: greyed out', () => {
    for (const liveTier of [undefined, null, {}, { onRoster: 'false' }, []]) {
      expect(agent({ liveTier }).agent).toEqual({
        action: 'start', enabled: false, reason: AGENT_ROSTER_UNKNOWN_REASON,
      });
    }
  });

  it('no certificate: greyed out with the provisioning reason', () => {
    expect(agent({ hasCertificate: false }).agent).toEqual({
      action: 'start', enabled: false, reason: AGENT_NO_CERTIFICATE_REASON,
    });
  });

  it('a certificate the server did not report is not treated as missing (as on the Simulation tab)', () => {
    expect(agent({ hasCertificate: undefined }).agent.enabled).toBe(true);
  });

  it('simulator offline or still being checked: greyed out', () => {
    expect(agent({ simulator: 'offline' }).agent).toEqual({
      action: 'start', enabled: false, reason: SIMULATOR_OFFLINE_REASON,
    });
    expect(agent({ simulator: 'checking' }).agent).toEqual({
      action: 'start', enabled: false, reason: SIMULATOR_CHECKING_REASON,
    });
  });

  it('the live tier is named before the certificate and the simulator', () => {
    const c = agent({ liveTier: { onRoster: true }, hasCertificate: false, simulator: 'offline' });
    expect(c.agent.reason).toBe(AGENT_LIVE_TIER_REASON);
    expect(agent({ hasCertificate: false, simulator: 'offline' }).agent.reason).toBe(AGENT_NO_CERTIFICATE_REASON);
  });

  it('a running agent offers Stop agent, which needs only the simulator', () => {
    expect(agent({ agentRunning: true, liveTier: { onRoster: true }, hasCertificate: false }).agent).toEqual({
      action: 'stop', enabled: true, reason: null,
    });
    expect(agent({ agentRunning: true, simulator: 'offline' }).agent).toEqual({
      action: 'stop', enabled: false, reason: SIMULATOR_OFFLINE_REASON,
    });
  });

  it('the fleet type and the live state never decide it', () => {
    const expected = agent();
    for (const fleetType of FLEET_TYPES) {
      for (const liveState of LIVE_STATES) {
        expect(agent({ fleetType, liveState }).agent).toEqual(expected.agent);
      }
    }
  });
});
