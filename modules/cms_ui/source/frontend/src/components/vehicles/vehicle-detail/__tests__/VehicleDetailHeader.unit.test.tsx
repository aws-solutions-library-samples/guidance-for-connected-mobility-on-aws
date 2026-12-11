// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Red tests for the VehicleDetailHeader rework (issue 2026-10-21-vehicle-page-no-tire-pressure).
// H1: title = make/model/year (fallback 'Vehicle'), NOT "Vehicle Details:"
// H2: identity line starts with 'VIN <vin>'
// H3: fleet shows FLEET_KIND_LABEL (omitted when kind is 'unknown')
// H4-H6: status line uses LIVE_STATE_LABEL, not Connected/Offline words
// H7: ONE ButtonDropdown 'action-menu', no old 'action-schedule-service' / 'action-send-command' / 'action-more'
// H8: dropdown always has all 5 items (Schedule service, Send remote command, Move fleet, Unenroll, Edit vehicle)
// H9: items disabled per capabilities.{scheduleService,remoteCommands,moveFleet,unenroll}.enabled

import React from 'react';
import { render, screen, act, fireEvent, within } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import VehicleDetailHeader from '../VehicleDetailHeader';
import type { VehicleStatus } from '../vehicleStatus';
import { LIVE_STATE_LABEL, deriveVehicleStatus } from '../vehicleStatus';
import fixture from '../../__fixtures__/vehicle-contract-5.1.json';
import {
  AGENT_LIVE_TIER_REASON,
  AGENT_NO_CERTIFICATE_REASON,
  AGENT_ROSTER_UNKNOWN_REASON,
  FLEET_KIND_LABEL,
  HISTORY_ONLY_INFO,
  NOT_LIVE_REASON,
  OFF_DUTY_REASON,
  SIMULATOR_CHECKING_REASON,
  SIMULATOR_OFFLINE_REASON,
  UNENROLL_NOT_OFFERED_REASON,
  vehicleCapabilities,
} from '../vehicleCapabilities';
import type { LatestTelemetry } from '../vehicleDetailTypes';
import type { AttentionInputs } from '../VehicleDetailHeader';

vi.mock('react-router-dom', () => ({
  useNavigate: () => vi.fn(),
}));
vi.mock('@/utils/constants', () => ({
  UI_ROUTES: { VEHICLE_EDIT: '/vehicles/edit' },
}));

// ── Fixtures ────────────────────────────────────────────────────────────────

const VEHICLE = {
  vin: 'TEST-VIN-001',
  make: 'Meridian',
  model: 'Trailwind',
  year: 2024,
  fleetId: 'FLEET-A',
  fleetName: 'Meridian Fleet',
  connectionStatus: 'connected',
} as const;

const LIVE: VehicleStatus = { connectionStatus: 'connected', lastSeenMs: 1696000000000, source: 'lastSeenAt', liveState: 'live' };
const OFF_DUTY: VehicleStatus = { connectionStatus: 'disconnected', lastSeenMs: 1696000000000, source: 'lastSeenAt', liveState: 'live-off-duty' };
const HISTORY: VehicleStatus = { connectionStatus: null, lastSeenMs: 1696000000000, source: 'lastSeenAt', liveState: 'history-only' };

const ATTENTION: AttentionInputs = {
  faults: { critical: 0, high: 0 },
  recalls: { known: true, openCount: 0, checkedAt: null },
  telemetryCampaign: undefined,
  maintenanceDue: 0,
};

function makeAdminCaps(liveState: VehicleStatus['liveState'] = 'live', isOEM1 = false) {
  return vehicleCapabilities({
    fleetType: 'rental',
    fleetId: 'FLEET-A',
    liveState,
    role: { isAdmin: true, isOperator: false, fleetIds: [] },
    isOEM1,
  });
}

type Props = React.ComponentProps<typeof VehicleDetailHeader>;

function renderHeader(overrides: Partial<Props> = {}) {
  render(
    <VehicleDetailHeader
      vehicleId="TEST-VIN-001"
      vehicle={VEHICLE as Props['vehicle']}
      latestTelemetry={null as unknown as LatestTelemetry}
      status={LIVE}
      capabilities={makeAdminCaps()}
      attention={ATTENTION}
      canWrite={true}
      onSelectTab={vi.fn()}
      onScheduleService={vi.fn()}
      onUnenroll={vi.fn()}
      onMoveFleet={vi.fn()}
      {...overrides}
    />,
  );
}

// ── H1: Title ───────────────────────────────────────────────────────────────

describe('H2 — title is make/model/year', () => {
  test('title contains make, model and year', () => {
    renderHeader();
    const h1 = screen.getByRole('heading', { level: 2 });
    expect(h1.textContent).toContain('Meridian');
    expect(h1.textContent).toContain('Trailwind');
    expect(h1.textContent).toContain('2024');
  });

  test('title does NOT contain "Vehicle Details"', () => {
    renderHeader();
    const h1 = screen.getByRole('heading', { level: 2 });
    expect(h1.textContent).not.toContain('Vehicle Details');
  });

  test('title falls back to "Vehicle" when make/model/year absent', () => {
    renderHeader({
      vehicle: { ...VEHICLE, make: '', model: '', year: 0 } as Props['vehicle'],
    });
    const h1 = screen.getByRole('heading', { level: 2 });
    expect(h1.textContent).toBe('Vehicle');
  });
});

// ── H2: Identity starts with VIN ────────────────────────────────────────────

describe('H2 — identity line starts with VIN', () => {
  test('vehicle-identity begins with "VIN TEST-VIN-001"', () => {
    renderHeader();
    const id = screen.getByTestId('vehicle-identity');
    expect(id.textContent!.trimStart()).toMatch(/^VIN TEST-VIN-001/);
  });
});

// ── H3: Fleet shows kind label ───────────────────────────────────────────────

describe('H3 — fleet kind label', () => {
  test('known kind appears in the identity line', () => {
    renderHeader(); // fleetType='rental' → FLEET_KIND_LABEL.rental
    expect(screen.getByTestId('vehicle-identity').textContent).toContain(FLEET_KIND_LABEL.rental);
  });

  test('unknown kind: the label for unknown is NOT shown', () => {
    const unknownCaps = vehicleCapabilities({
      fleetType: 'mystery',
      fleetId: 'FLEET-A',
      liveState: 'live',
      role: { isAdmin: true, isOperator: false, fleetIds: [] },
      isOEM1: false,
    });
    renderHeader({ capabilities: unknownCaps });
    expect(screen.getByTestId('vehicle-identity').textContent).not.toContain(FLEET_KIND_LABEL.unknown);
  });
});

// ── H4–H6: Status line uses LIVE_STATE_LABEL ────────────────────────────────

describe('H4–H6 — status line uses liveState labels', () => {
  test('H4: live → shows LIVE_STATE_LABEL["live"], not "Connected"; has vehicle-last-seen', () => {
    renderHeader({ status: LIVE });
    const line = screen.getByTestId('vehicle-status-line');
    expect(line.textContent).toContain(LIVE_STATE_LABEL['live']);
    expect(line.textContent).not.toContain('Connected');
    expect(screen.getByTestId('vehicle-last-seen')).toBeInTheDocument();
  });

  test('H5: live-off-duty → shows LIVE_STATE_LABEL["live-off-duty"], not "Offline"; has vehicle-last-seen', () => {
    renderHeader({ status: OFF_DUTY });
    const line = screen.getByTestId('vehicle-status-line');
    expect(line.textContent).toContain(LIVE_STATE_LABEL['live-off-duty']);
    expect(line.textContent).not.toContain('Offline');
    expect(screen.getByTestId('vehicle-last-seen')).toBeInTheDocument();
  });

  test('H6: history-only → shows LIVE_STATE_LABEL["history-only"]; NO vehicle-last-seen', () => {
    renderHeader({ status: HISTORY });
    const line = screen.getByTestId('vehicle-status-line');
    expect(line.textContent).toContain(LIVE_STATE_LABEL['history-only']);
    expect(screen.queryByTestId('vehicle-last-seen')).toBeNull();
  });

  test('H6b: history-only popover contains HISTORY_ONLY_INFO when triggered', async () => {
    renderHeader({ status: HISTORY });
    // Click the info link to open the Popover
    const infoLink = within(screen.getByTestId('vehicle-status-line')).getByText('info');
    await act(async () => { fireEvent.click(infoLink); });
    // After trigger, the popover content becomes visible
    expect(document.body.textContent).toContain(HISTORY_ONLY_INFO);
  });
});

// ── H7: ONE action-menu (no old 3-button bar) ───────────────────────────────

describe('H7 — single action-menu dropdown replaces old buttons', () => {
  test('action-menu is present for a writer', () => {
    renderHeader({ canWrite: true });
    expect(screen.getByTestId('action-menu')).toBeInTheDocument();
  });

  test('action-menu is absent for a reader', () => {
    renderHeader({ canWrite: false });
    expect(screen.queryByTestId('action-menu')).toBeNull();
  });

  test('old action-schedule-service button is gone', () => {
    renderHeader({ canWrite: true });
    expect(screen.queryByTestId('action-schedule-service')).toBeNull();
  });

  test('old action-send-command button is gone', () => {
    renderHeader({ canWrite: true });
    expect(screen.queryByTestId('action-send-command')).toBeNull();
  });

  test('old action-more dropdown is gone', () => {
    renderHeader({ canWrite: true });
    expect(screen.queryByTestId('action-more')).toBeNull();
  });
});

// ── H8: Dropdown has all 5 items ─────────────────────────────────────────────

describe('H8 — Actions dropdown contains all 5 items', () => {
  async function openMenu() {
    const menu = createWrapper(document.body).findButtonDropdown('[data-testid="action-menu"]')!;
    await act(async () => {
      menu.openDropdown();
    });
    return menu;
  }

  test('all 5 items are present when dropdown is opened', async () => {
    renderHeader();
    const menu = await openMenu();
    const texts = Array.from(document.querySelectorAll('[role="menuitem"]')).map(
      (el) => (el as HTMLElement).innerText?.trim() || el.textContent?.trim(),
    );
    expect(texts).toContain('Schedule service');
    expect(texts).toContain('Send remote command');
    expect(texts).toContain('Move fleet');
    expect(texts).toContain('Unenroll');
    expect(texts).toContain('Edit vehicle');
  });
});

// ── H9: Items disabled per capabilities ──────────────────────────────────────

describe('H9 — dropdown items disabled per capabilities', () => {
  async function openMenu() {
    const menu = createWrapper(document.body).findButtonDropdown('[data-testid="action-menu"]')!;
    await act(async () => {
      menu.openDropdown();
    });
    return menu;
  }

  test('Unenroll is disabled for a non-OEM1 vehicle', async () => {
    renderHeader({ capabilities: makeAdminCaps('live', false) }); // isOEM1=false
    const menu = await openMenu();
    const li = menu.findItemById('unenroll')!.getElement();
    const inner = li.querySelector('[role="menuitem"]') as HTMLElement;
    expect(inner.getAttribute('aria-disabled')).toBe('true');
  });

  test('Send remote command is disabled when not live', async () => {
    renderHeader({ capabilities: makeAdminCaps('history-only') });
    const menu = await openMenu();
    const li = menu.findItemById('send-command')!.getElement();
    const inner = li.querySelector('[role="menuitem"]') as HTMLElement;
    expect(inner.getAttribute('aria-disabled')).toBe('true');
  });

  test('Unenroll is enabled for an OEM1 vehicle writer', async () => {
    renderHeader({ capabilities: makeAdminCaps('live', true) }); // isOEM1=true
    const menu = await openMenu();
    const li = menu.findItemById('unenroll')!.getElement();
    const inner = li.querySelector('[role="menuitem"]') as HTMLElement;
    expect(inner.getAttribute('aria-disabled')).not.toBe('true');
  });

  test('Send remote command is enabled when live', async () => {
    renderHeader({ capabilities: makeAdminCaps('live') });
    const menu = await openMenu();
    const li = menu.findItemById('send-command')!.getElement();
    const inner = li.querySelector('[role="menuitem"]') as HTMLElement;
    expect(inner.getAttribute('aria-disabled')).not.toBe('true');
  });
});

describe('H10 — the Actions menu fails closed and explains a disabled item', () => {
  async function openMenu() {
    const menu = createWrapper(document.body).findButtonDropdown('[data-testid="action-menu"]')!;
    await act(async () => {
      menu.openDropdown();
    });
    return menu;
  }
  type MenuWrapper = NonNullable<ReturnType<ReturnType<typeof createWrapper>['findButtonDropdown']>>;
  const isDisabled = (menu: MenuWrapper, id: string) =>
    (menu.findItemById(id)!.getElement().querySelector('[role="menuitem"]') as HTMLElement).getAttribute('aria-disabled') === 'true';

  test('without capabilities every action except Edit vehicle is disabled', async () => {
    renderHeader({ capabilities: undefined });
    const menu = await openMenu();
    for (const id of ['schedule-service', 'send-command', 'move-fleet', 'unenroll']) expect(isDisabled(menu, id)).toBe(true);
    expect(isDisabled(menu, 'edit')).toBe(false);
  });

  test('clicking a refused action runs no handler', async () => {
    const onSelectTab = vi.fn();
    const onUnenroll = vi.fn();
    renderHeader({ capabilities: makeAdminCaps('history-only', false), onSelectTab, onUnenroll });
    const menu = await openMenu();
    await act(async () => {
      fireEvent.click(menu.findItemById('send-command')!.getElement().querySelector('[role="menuitem"]')!);
      fireEvent.click(menu.findItemById('unenroll')!.getElement().querySelector('[role="menuitem"]')!);
    });
    expect(onSelectTab).not.toHaveBeenCalled();
    expect(onUnenroll).not.toHaveBeenCalled();
  });

  test('a live writer can open the Commands tab from the menu', async () => {
    const onSelectTab = vi.fn();
    renderHeader({ capabilities: makeAdminCaps('live'), onSelectTab });
    const menu = await openMenu();
    await act(async () => {
      fireEvent.click(menu.findItemById('send-command')!.getElement().querySelector('[role="menuitem"]')!);
    });
    expect(onSelectTab).toHaveBeenCalledWith('commands');
  });
});

// ── H10b: Each greyed-out menu item shows its reason ─────────────────────────
// W1 fix: the disabledReason spread is present and carries the right text.
// Without the spread (mutant R1), isDisabledWithReason is false in the
// Cloudscape item, aria-describedby is not set, and the assertion below fails.

describe('H10b — greyed-out menu items carry their disabled reason', () => {
  type MenuWrapper = NonNullable<ReturnType<ReturnType<typeof createWrapper>['findButtonDropdown']>>;

  async function openMenu() {
    const menu = createWrapper(document.body).findButtonDropdown('[data-testid="action-menu"]')!;
    await act(async () => { menu.openDropdown(); });
    return menu;
  }

  /** Returns the text of the hidden description associated with the item via aria-describedby. */
  function getItemDisabledReason(menu: MenuWrapper, itemId: string): string | null {
    const li = menu.findItemById(itemId)!.getElement();
    const menuItem = li.querySelector('[role="menuitem"]') as HTMLElement;
    const descId = menuItem?.getAttribute('aria-describedby');
    if (!descId) return null;
    return document.getElementById(descId)?.textContent ?? null;
  }

  test('history-only car: Send remote command shows NOT_LIVE_REASON', async () => {
    renderHeader({ capabilities: makeAdminCaps('history-only') });
    const menu = await openMenu();
    expect(getItemDisabledReason(menu, 'send-command')).toBe(NOT_LIVE_REASON);
  });

  test('off-duty car: Send remote command shows OFF_DUTY_REASON', async () => {
    renderHeader({ capabilities: makeAdminCaps('live-off-duty') });
    const menu = await openMenu();
    expect(getItemDisabledReason(menu, 'send-command')).toBe(OFF_DUTY_REASON);
  });

  test('non-OEM1 car: Unenroll shows UNENROLL_NOT_OFFERED_REASON', async () => {
    renderHeader({ capabilities: makeAdminCaps('live', false) }); // isOEM1=false
    const menu = await openMenu();
    expect(getItemDisabledReason(menu, 'unenroll')).toBe(UNENROLL_NOT_OFFERED_REASON);
  });
});

// ── H11: Start/Stop agent (user go 2026-10-22; issue 2026-10-22-stop-agent-stops-every-agent) ──
// Writers on onboard cars only. Greyed out with the capability's reason; a refused click calls nothing.

describe('H11 — Start/Stop agent in the Actions menu', () => {
  type MenuWrapper = NonNullable<ReturnType<ReturnType<typeof createWrapper>['findButtonDropdown']>>;

  type AgentInputs = Pick<
    Parameters<typeof vehicleCapabilities>[0],
    'onboard' | 'hasCertificate' | 'liveTier' | 'simulator' | 'agentRunning'
  >;
  const READY: AgentInputs = {
    onboard: true,
    hasCertificate: true,
    liveTier: { onRoster: false },
    simulator: 'reachable',
    agentRunning: false,
  };

  function caps(inputs: Partial<AgentInputs> = {}, role = { isAdmin: true, isOperator: false, fleetIds: [] as string[] }) {
    return vehicleCapabilities({
      fleetType: 'rental',
      fleetId: 'FLEET-A',
      liveState: 'live',
      role,
      isOEM1: false,
      ...READY,
      ...inputs,
    });
  }

  async function openMenu() {
    const menu = createWrapper(document.body).findButtonDropdown('[data-testid="action-menu"]')!;
    await act(async () => { menu.openDropdown(); });
    return menu;
  }

  function agentItem(menu: MenuWrapper) {
    return menu.findItemById('agent');
  }

  function reasonOf(menu: MenuWrapper): string | null {
    const menuItem = agentItem(menu)!.getElement().querySelector('[role="menuitem"]') as HTMLElement;
    const descId = menuItem?.getAttribute('aria-describedby');
    if (!descId) return null;
    return document.getElementById(descId)?.textContent ?? null;
  }

  async function clickAgent(menu: MenuWrapper) {
    await act(async () => {
      fireEvent.click(agentItem(menu)!.getElement().querySelector('[role="menuitem"]')!);
    });
  }

  test('a writer on an onboard car off the live tier gets Start agent, and a click starts it', async () => {
    const onToggleAgent = vi.fn();
    renderHeader({ capabilities: caps(), onToggleAgent });
    const menu = await openMenu();
    expect(agentItem(menu)!.getElement().textContent).toContain('Start agent');
    expect(reasonOf(menu)).toBeNull();
    await clickAgent(menu);
    expect(onToggleAgent).toHaveBeenCalledTimes(1);
  });

  test.each([
    ['the roster is unknown', { liveTier: undefined }, AGENT_ROSTER_UNKNOWN_REASON],
    ['the car is on the live tier', { liveTier: { onRoster: true } }, AGENT_LIVE_TIER_REASON],
    ['the car has no certificate', { hasCertificate: false }, AGENT_NO_CERTIFICATE_REASON],
    ['the simulator is offline', { simulator: 'offline' as const }, SIMULATOR_OFFLINE_REASON],
    ['the simulator is still being checked', { simulator: 'checking' as const }, SIMULATOR_CHECKING_REASON],
  ])('greyed out with its reason when %s, and a click calls nothing', async (_name, inputs, reason) => {
    const onToggleAgent = vi.fn();
    renderHeader({ capabilities: caps(inputs), onToggleAgent });
    const menu = await openMenu();
    expect(agentItem(menu)!.getElement().textContent).toContain('Start agent');
    expect(reasonOf(menu)).toBe(reason);
    await clickAgent(menu);
    expect(onToggleAgent).not.toHaveBeenCalled();
  });

  test('a running agent on a live-tier car can still be stopped', async () => {
    const onToggleAgent = vi.fn();
    renderHeader({ capabilities: caps({ agentRunning: true, liveTier: { onRoster: true } }), onToggleAgent });
    const menu = await openMenu();
    expect(agentItem(menu)!.getElement().textContent).toContain('Stop agent');
    expect(reasonOf(menu)).toBeNull();
    await clickAgent(menu);
    expect(onToggleAgent).toHaveBeenCalledTimes(1);
  });

  test('while a start is in flight the item is greyed out and a click calls nothing', async () => {
    const onToggleAgent = vi.fn();
    renderHeader({ capabilities: caps(), onToggleAgent, agentBusy: true });
    const menu = await openMenu();
    expect(reasonOf(menu)).toBe('Starting the agent…');
    await clickAgent(menu);
    expect(onToggleAgent).not.toHaveBeenCalled();
  });

  test('an offboard car has no agent item', async () => {
    renderHeader({ capabilities: caps({ onboard: false }), onToggleAgent: vi.fn() });
    const menu = await openMenu();
    expect(agentItem(menu)).toBeNull();
    // The other items are still there, so the menu itself rendered.
    expect(menu.findItemById('edit')).not.toBeNull();
  });

  test('a reader gets no Actions menu, so no agent item', () => {
    renderHeader({
      capabilities: caps({}, { isAdmin: false, isOperator: false, fleetIds: [] }),
      canWrite: false,
      onToggleAgent: vi.fn(),
    });
    expect(screen.queryByTestId('action-menu')).toBeNull();
    expect(screen.queryByText('Start agent')).toBeNull();
  });
});

// ── W1 — source line + last-trip-ended, one test per fixture case ────────────
// Pinned 10 min after case (b)'s onboardLastMsgAt so case (b) reads "live".
const PINNED_NOW = 1761177600999 + 10 * 60 * 1000; // 1761178200999

describe('W1 — source-line and last-trip-ended per fixture case', () => {
  beforeAll(() => { vi.useFakeTimers(); vi.setSystemTime(PINNED_NOW); });
  afterAll(() => { vi.useRealTimers(); });

  const CASES = [
    { key: 'a_history_only' as const,  expectSL: false as false,                                expectTrip: false },
    { key: 'b_live_fwe_fresh' as const, expectSL: 'Onboard device, live' as string,             expectTrip: false },
    { key: 'c_onboard_stale' as const, expectSL: 'Onboard device, last received' as string,     expectTrip: false },
    { key: 'd_cloud_feed' as const,    expectSL: 'Carmaker cloud feed, last received' as string, expectTrip: false },
    { key: 'e_no_snapshot' as const,   expectSL: false as false,                                expectTrip: false },
    { key: 'f_snap_error' as const,    expectSL: false as false,                                expectTrip: false },
  ] as const;

  test.each(CASES)(
    'fixture $key: source-line present=$expectSL lastTripEnded=$expectTrip',
    ({ key, expectSL, expectTrip }) => {
      const v = (fixture as Record<string, unknown>)[key] as Props['vehicle'];
      const status = deriveVehicleStatus(v, null);
      renderHeader({ vehicle: v, status });
      if (expectSL === false) {
        expect(screen.queryByTestId('vehicle-source-line')).toBeNull();
      } else {
        expect(screen.getByTestId('vehicle-source-line').textContent).toContain(expectSL);
      }
      if (expectTrip) {
        expect(screen.getByTestId('vehicle-last-trip-ended').textContent).toContain('Last trip ended');
      } else {
        expect(screen.queryByTestId('vehicle-last-trip-ended')).toBeNull();
      }
    },
  );

  test('history-only car with lastTripEndedAt renders "Last trip ended <date>", never "Last seen"', () => {
    const v = (fixture as Record<string, unknown>)['a_history_only'] as Props['vehicle'];
    const status = deriveVehicleStatus(v, null);
    renderHeader({ vehicle: v, status, lastTripEndedAt: '2025-10-21T10:00:00Z' });
    const el = screen.getByTestId('vehicle-last-trip-ended');
    expect(el.textContent).toContain('Last trip ended');
    expect(el.textContent).not.toContain('Last seen');
  });
});
