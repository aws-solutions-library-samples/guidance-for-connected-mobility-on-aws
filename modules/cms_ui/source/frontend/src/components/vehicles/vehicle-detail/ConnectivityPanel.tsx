// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * ConnectivityPanel — the vehicle page's "Connectivity" section.
 *
 * Spec: 2026-10-26-fleet-connectivity-panel D5, D6 CMS side.
 *
 * The panel reads one data shape from
 * ``GET /api/v1/vehicles/{vehicleId}/connectivity``:
 *   - ``{configured: false}`` → the stage has no connectivity platform
 *     wired; the panel renders nothing.
 *   - ``{configured: true, enrolled: false}`` → the vehicle is not a
 *     fleet car on the platform; the panel renders nothing (no empty
 *     boxes: a car we have no data for shows no panel).
 *   - ``{configured: true, enrolled: true, connection, cause,
 *     restriction, plan, data}`` → the connectivity panel renders.
 *
 * When the route returns 502, the parent passes ``error`` instead of
 * ``data``: the panel shows a one-line "unavailable" message rather
 * than a half-filled grid.
 *
 * Every string the panel renders comes from this file: the API's enum
 * codes (``coverage_gap``, ``theft_tracking_only``) are mapped to
 * reader wording here so a carrier, zone or city name from the
 * platform can never reach the DOM. The platform's own times are shown
 * as reported (spec D8: the platform's demo clock).
 *
 * CMS, not the platform, decides whether a car is sending
 * (``vehicleStatus.ts`` ``deriveLiveState``). The platform's live session
 * state (the Status cell and the "Why" cause row) shows only when the
 * page's live state is Live or Live, off duty. For a History only car,
 * or an unknown live state, the Status cell carries the header's
 * "History only" label and reason instead; network, market, plan,
 * restriction and data used show either way
 * (issues/2026-10-28-connectivity-panel-history-only-state).
 */

import React from 'react';
import {
  Box,
  ColumnLayout,
  Container,
  Header,
  SpaceBetween,
  StatusIndicator,
} from '@cloudscape-design/components';

import { LIVE_STATE_LABEL, type VehicleLiveState } from './vehicleStatus';
import { NOT_LIVE_REASON } from './vehicleCapabilities';

// ── Data shape (matches the CMS D6 response) ─────────────────────────────────

export type ConnectivityData = {
  configured: boolean;
  enrolled?: boolean;
  connection?: {
    state: 'connected' | 'degraded' | 'unreachable';
    network: 'cellular' | 'satellite';
    generation: string | null;
    marketName: string;
  };
  cause?: {
    code: 'coverage_gap' | 'carrier_incident' | 'line_inactive' | 'none_recorded';
    since: string | null;
  } | null;
  restriction?: {
    kind: 'theft_tracking_only';
    since: string | null;
  } | null;
  plan?: {
    name: string;
    status: 'active' | 'lapsed';
    paidServices: boolean;
    renewsOn: string | null;
  };
  data?: {
    cycleStart: string;
    usedMb: number;
    allowanceMb: number | null;
  };
};

export type ConnectivityPanelProps = {
  data?: ConnectivityData;
  error?: { error: string } | boolean;
  /** The vehicle page's live state (capabilities.liveState). Only Live and
   *  Live, off duty show the platform's session state; anything else is
   *  treated as History only. */
  liveState: VehicleLiveState;
};

/** The platform's session state shows only for cars CMS has as live. */
function showsSessionState(liveState: unknown): boolean {
  return liveState === 'live' || liveState === 'live-off-duty';
}

// ── Enum → reader wording tables ─────────────────────────────────────────────

// Pinned reader wording per enum. The platform's own free text is never
// rendered: the API returns a code, and this file maps it to a label.
const CONNECTION_STATE_LABEL: Record<
  NonNullable<ConnectivityData['connection']>['state'], string
> = {
  connected: 'Online',
  degraded: 'Degraded',
  unreachable: 'Unreachable',
};

const NETWORK_LABEL: Record<
  NonNullable<ConnectivityData['connection']>['network'], string
> = {
  cellular: 'Cellular',
  satellite: 'Satellite',
};

const CAUSE_WORDING: Record<
  NonNullable<ConnectivityData['cause']>['code'], string
> = {
  coverage_gap: 'Coverage gap on the route',
  carrier_incident: 'Carrier network incident',
  line_inactive: 'Line inactive (suspended or deactivated)',
  none_recorded: 'No cause recorded',
};

const RESTRICTION_WORDING: Record<
  NonNullable<ConnectivityData['restriction']>['kind'], string
> = {
  theft_tracking_only: 'Theft recovery mode — connectivity limited to tracking',
};

const PLAN_STATUS_INDICATOR: Record<
  NonNullable<ConnectivityData['plan']>['status'],
  'success' | 'warning'
> = {
  active: 'success',
  lapsed: 'warning',
};

const UNAVAILABLE_MESSAGE =
  "Connectivity information isn't available right now from the carmaker's connectivity platform.";

// ── Component ────────────────────────────────────────────────────────────────

function KeyLabel({ children }: { children: React.ReactNode }) {
  return <Box variant="awsui-key-label">{children}</Box>;
}

function PanelContainer({ children }: { children: React.ReactNode }) {
  return (
    <Container
      header={
        <Header
          variant="h2"
          description="Connection reported by the carmaker's connectivity platform."
        >
          Connectivity
        </Header>
      }
    >
      {children}
    </Container>
  );
}

export default function ConnectivityPanel(
  props: ConnectivityPanelProps,
): React.ReactElement | null {
  const { data, error, liveState } = props;

  // D5: the error branch renders a one-line unavailable message, never a
  // half-filled grid. The route uses 502 for timeouts, redirects, 5xx,
  // malformed bodies and VIN mismatches, so this is also what a scoped
  // caller sees for everything on the far side of the fleet-scope guard.
  if (error) {
    return (
      <PanelContainer>
        <StatusIndicator type="warning">{UNAVAILABLE_MESSAGE}</StatusIndicator>
      </PanelContainer>
    );
  }

  // A + B: nothing to say → render nothing. "No empty boxes" per the vehicle
  // page modes: a car with no connectivity data at all shows no panel.
  if (!data || data.configured === false || data.enrolled !== true) {
    return null;
  }

  const { connection, cause, restriction, plan, data: usage } = data;
  if (!connection || !plan || !usage) {
    // The handler fails closed on partial bodies, so this is defence-in-
    // depth; a browser-side partial is treated the same as the 502 path.
    return (
      <PanelContainer>
        <StatusIndicator type="warning">{UNAVAILABLE_MESSAGE}</StatusIndicator>
      </PanelContainer>
    );
  }

  const sessionShown = showsSessionState(liveState);
  const stateLabel = CONNECTION_STATE_LABEL[connection.state];
  const stateType =
    connection.state === 'connected'
      ? 'success'
      : connection.state === 'degraded'
      ? 'warning'
      : 'error';
  const networkLabel = NETWORK_LABEL[connection.network];
  const generationText = connection.generation ? ` · ${connection.generation}` : '';
  const marketLabel = connection.marketName;

  // The cause explains the session state, so it goes with it.
  const causeText = sessionShown && cause ? CAUSE_WORDING[cause.code] : null;
  const causeSince = cause?.since || null;

  const restrictionText = restriction ? RESTRICTION_WORDING[restriction.kind] : null;
  const restrictionSince = restriction?.since || null;

  // Data usage: always this cycle's used MB; the allowance line is hidden
  // when the plan has no allowance (spec Q2 answer).
  const usedMb = usage.usedMb;
  const allowanceMb = usage.allowanceMb;
  const cycleStart = usage.cycleStart;

  // Plan: renewal date is null for every current plan in the model (spec
  // Q1 answer); the renewal row is hidden rather than showing "null".
  const renewsOn = plan.renewsOn;

  return (
    <PanelContainer>
      <SpaceBetween size="l">
        <ColumnLayout columns={3} variant="text-grid">
          <div data-testid="connectivity-status">
            <KeyLabel>Status</KeyLabel>
            {sessionShown ? (
              <StatusIndicator type={stateType}>{stateLabel}</StatusIndicator>
            ) : (
              <>
                {/* Same label and indicator as the page header's status line. */}
                <StatusIndicator type="stopped">{LIVE_STATE_LABEL['history-only']}</StatusIndicator>
                <Box variant="small" color="text-body-secondary">
                  {NOT_LIVE_REASON}
                </Box>
              </>
            )}
          </div>
          <div>
            <KeyLabel>Network</KeyLabel>
            <div>
              {networkLabel}
              {generationText}
            </div>
          </div>
          <div>
            <KeyLabel>Market</KeyLabel>
            <div>{marketLabel}</div>
          </div>
        </ColumnLayout>

        {causeText && (
          <div data-testid="connectivity-cause">
            <KeyLabel>Why</KeyLabel>
            <div>{causeText}</div>
            {causeSince && (
              <Box variant="small" color="text-body-secondary">
                Reported {causeSince}
              </Box>
            )}
          </div>
        )}

        {restrictionText && (
          <div data-testid="connectivity-restriction">
            <KeyLabel>Restriction</KeyLabel>
            <StatusIndicator type="warning">{restrictionText}</StatusIndicator>
            {restrictionSince && (
              <Box variant="small" color="text-body-secondary">
                In effect since {restrictionSince}
              </Box>
            )}
          </div>
        )}

        <ColumnLayout columns={2} variant="text-grid">
          <div>
            <KeyLabel>Plan</KeyLabel>
            <div>{plan.name}</div>
            <StatusIndicator type={PLAN_STATUS_INDICATOR[plan.status]}>
              {plan.status === 'active' ? 'Active' : 'Lapsed'}
            </StatusIndicator>
            {renewsOn && (
              <Box variant="small" color="text-body-secondary">
                Renews {renewsOn}
              </Box>
            )}
          </div>
          <div>
            <KeyLabel>Data used this cycle</KeyLabel>
            <div>
              {usedMb.toFixed(1)} MB
              {allowanceMb != null && (
                <span>{' '}of {allowanceMb.toFixed(1)} MB</span>
              )}
            </div>
            <Box variant="small" color="text-body-secondary">
              Cycle started {cycleStart}
            </Box>
          </div>
        </ColumnLayout>
      </SpaceBetween>
    </PanelContainer>
  );
}
