// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * What the assistant knows about where the user is, and what it suggests.
 *
 * The chat sends `screenContext` (page, label, IDs) with every turn so the agent
 * can read "this vehicle" / "this fleet" correctly. The server treats it as
 * information only: tenant, persona and vehicle scope are still decided by the
 * CVX `/assistant/chat` Lambda from verified claims, and it sanitizes the
 * context before it reaches the model (CVX `agents/supervisor/screen_context.py`).
 *
 * Pure functions so the rules are unit-tested without rendering the chat.
 * See CVX issues/2026-09-29-web-chat-triage-401-claimless-callers/.
 */

export interface ScreenContext {
  /** Page slug, `^[a-z][a-z0-9-]{0,39}$` (the server drops anything else). */
  page: string;
  /** Human-readable page name. */
  label: string;
  /** IDs for what is on the page. The server keeps only fleetId and tripId. */
  entities?: Record<string, string>;
}

export type ChatAudience = 'driver' | 'fleet' | 'general';

export interface ChatContext {
  screen: ScreenContext;
  /** VIN to send, only when a vehicle page is on screen. */
  vin?: string;
  audience: ChatAudience;
  roleLabel: string;
  /** Persona hint to send; the server honours `fleet_manager` only for fleet groups. */
  personaId?: string;
  chips: string[];
  contextLine: string;
  title: string;
  subtitle: string;
  placeholder: string;
}

/** Groups the CVX handler allows to request the `fleet_manager` persona. */
const FLEET_GROUPS = ['platform-admin', 'fleet-operator', 'fleet-viewer'];
const DRIVER_GROUPS = ['fleet-driver', 'vehicle-owner'];

const ROLE_LABELS: Array<[string, string]> = [
  ['platform-admin', 'Platform admin'],
  ['fleet-operator', 'Fleet operator'],
  ['fleet-viewer', 'Fleet viewer'],
  ['dispatcher', 'Dispatcher'],
  ['fleet-driver', 'Driver'],
  ['vehicle-owner', 'Vehicle owner'],
];

const PAGE_LABELS: Record<string, string> = {
  home: 'Home',
  fleets: 'Fleets',
  vehicles: 'Vehicles',
  drivers: 'Drivers',
  charging: 'Charging',
  warranty: 'Recalls and warranty',
  'recall-warranty': 'Recalls and warranty',
  'fleet-costs': 'Fleet costs',
  'fleet-intelligence': 'Fleet intelligence',
  'fleet-rebalancing': 'Fleet rebalancing',
  alerts: 'Alerts',
  campaigns: 'Campaigns',
  devices: 'Devices',
  admin: 'Admin',
  analytics: 'Analytics',
  'data-products': 'Data products',
};

const slug = (s: string): string =>
  s.toLowerCase().replace(/[^a-z0-9-]+/g, '-').replace(/^[^a-z]+/, '').slice(0, 40) || 'other';

const titleCase = (s: string): string =>
  s.split('-').filter(Boolean).map(w => w[0].toUpperCase() + w.slice(1)).join(' ');

/** Map a route to the page the user is on. Vehicle pages are the only ones that count as "a vehicle is on screen". */
export function deriveScreenContext(pathname: string): ScreenContext & { vehiclePage: boolean } {
  const path = pathname.replace(/\/+$/, '') || '/';
  let m = path.match(/^\/vehicles\/management\/([^/]+)\/trips\/([^/]+)$/);
  if (m) return { page: 'trip-detail', label: 'Trip detail', entities: { tripId: decodeURIComponent(m[2]) }, vehiclePage: true };
  m = path.match(/^\/vehicles\/management\/([^/]+)$/);
  if (m) return { page: 'vehicle-detail', label: 'Vehicle detail', vehiclePage: true };
  m = path.match(/^\/fleets\/management\/([^/]+)$/);
  if (m) return { page: 'fleet-detail', label: 'Fleet detail', entities: { fleetId: decodeURIComponent(m[1]) }, vehiclePage: false };
  m = path.match(/^\/drivers\/([^/]+)$/);
  if (m) return { page: 'driver-detail', label: 'Driver detail', vehiclePage: false };
  if (path === '/') return { page: 'home', label: 'Home', vehiclePage: false };
  const first = slug(path.split('/')[1] ?? '');
  return { page: first, label: PAGE_LABELS[first] ?? titleCase(first), vehiclePage: false };
}

export function audienceFor(groups: string[]): ChatAudience {
  if (groups.some(g => FLEET_GROUPS.includes(g))) return 'fleet';
  if (groups.some(g => DRIVER_GROUPS.includes(g))) return 'driver';
  return 'general';
}

export function roleLabelFor(groups: string[]): string {
  for (const [g, label] of ROLE_LABELS) if (groups.includes(g)) return label;
  return 'Signed in';
}

export function buildChatContext(opts: {
  pathname: string;
  vin?: string | null;
  groups: string[];
  personaIdOverride?: string;
}): ChatContext {
  const { vehiclePage, ...screen } = deriveScreenContext(opts.pathname);
  // The VIN in VehicleContext is not cleared when the user leaves a vehicle
  // page, so it only counts while a vehicle page is actually on screen.
  const vin = vehiclePage && opts.vin ? opts.vin : undefined;
  const audience = audienceFor(opts.groups);
  const roleLabel = roleLabelFor(opts.groups);

  // Fleet users away from a vehicle get the fleet tools. On a vehicle page they
  // keep their claim-derived persona, which has triage and booking.
  const personaId = opts.personaIdOverride ?? (audience === 'fleet' && !vin ? 'fleet_manager' : undefined);

  let chips: string[];
  let title: string;
  let subtitle: string;
  let placeholder: string;

  if (audience === 'driver') {
    chips = [
      'My brake warning light just came on and the pedal feels soft.',
      'Are there any open recalls on my vehicle?',
      'Book service for my vehicle next Tuesday.',
    ];
    title = 'How can I help with your vehicle?';
    subtitle = 'Describe a warning light or symptom, ask about recalls, or book service.';
    placeholder = 'Describe what your vehicle is doing…';
  } else if (vin) {
    chips = [
      `What's the current health of ${vin}?`,
      `Are there any open recalls for ${vin}?`,
      `Book service for ${vin} next Tuesday.`,
    ];
    title = 'Ask about this vehicle';
    subtitle = 'Health, active trouble codes, recalls, or a service booking for the vehicle on this page.';
    placeholder = `Ask about ${vin}…`;
  } else if (audience === 'fleet') {
    // Answerable by the fleet_manager tools (CVX fleet_lifecycle and
    // fleet_cost_outliers, reading CMS Fleet Intelligence). The earlier
    // briefing/health/actions chips called CMS routes removed on 2026-09-06
    // (CVX issues/2026-09-29-fleet-manager-tools-call-removed-cms-routes/).
    chips = [
      'Which vehicles should we replace soon?',
      'Which vehicles cost the most per mile?',
      'How many vehicles need new tires?',
    ];
    title = 'How can I help with your fleet today?';
    subtitle = 'Ask about replacement timing, tires, or cost per mile. Open a vehicle to ask about one vehicle.';
    placeholder = 'Ask about your fleet…';
  } else {
    chips = ['What can you help me with?'];
    title = 'How can I help today?';
    subtitle = 'Open a vehicle to ask about one vehicle.';
    placeholder = 'Ask a question…';
  }

  const scope = vin ? `Vehicle ${vin}` : audience === 'fleet' ? `${screen.label} · Fleet-wide` : screen.label;
  const contextLine = `${roleLabel} · ${scope}`;

  return { screen, vin, audience, roleLabel, personaId, chips, contextLine, title, subtitle, placeholder };
}
