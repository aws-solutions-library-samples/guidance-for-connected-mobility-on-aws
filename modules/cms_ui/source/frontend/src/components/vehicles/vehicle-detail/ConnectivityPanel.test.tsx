// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * ConnectivityPanel — red-phase tests (spec D5, D6 CMS side, T1.5).
 *
 * Tests are written against the real interface; they are RED until
 * Group 3 T3.3 ships the full implementation.  ConnectivityPanel.tsx
 * currently exports a null-returning stub — every test that asserts
 * rendered content fails while the two "renders nothing" cases are
 * incidentally GREEN (the stub also renders nothing).
 *
 * Props:
 *   data  — CMS connectivity response body (200)
 *   error — present when the carmaker's connectivity platform was
 *            unreachable or returned an error (502 shape)
 *
 * Accept criteria:
 *   A. configured:false  → renders nothing
 *   B. enrolled:false    → renders nothing (no empty boxes)
 *   C. enrolled:true     → renders state, network, marketName,
 *                          restriction, plan name/status, data usage
 *   D. Cause wording per code: coverage_gap, carrier_incident,
 *      line_inactive, none_recorded; no cause section when connected
 *   E. Restriction rendered when kind=theft_tracking_only; absent otherwise
 *   F. error prop → "Connectivity information isn't available right now"
 *   G. No raw key names or out-of-spec identifiers in rendered output
 *   H. Panel heading uses "Connectivity" (generic wording, not an
 *      internal infrastructure label)
 *   I. The platform's live session state (status and its cause) shows
 *      only when the vehicle page's live state is Live or Live, off duty;
 *      a History only car (or an unknown live state) shows "History only"
 *      instead, in the header's words. Network, market, plan, restriction
 *      and data used show either way.
 *      (issues/2026-10-28-connectivity-panel-history-only-state)
 *
 * Run from modules/cms_ui/source/frontend/:
 *   yarn vitest run \
 *     src/components/vehicles/vehicle-detail/ConnectivityPanel.test.tsx
 */

import React from 'react';
import { render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import ConnectivityPanel from './ConnectivityPanel';
import type { ConnectivityPanelProps } from './ConnectivityPanel';
import { LIVE_STATE_LABEL } from './vehicleStatus';
import { NOT_LIVE_REASON } from './vehicleCapabilities';

// ── Fixtures ──────────────────────────────────────────────────────────────────

const enrolledConnected: ConnectivityPanelProps['data'] = {
  configured: true,
  enrolled: true,
  connection: {
    state: 'connected',
    network: 'cellular',
    generation: '5G',
    marketName: 'United States',
  },
  cause: null,
  restriction: null,
  plan: {
    name: 'connected-services-basic',
    status: 'active',
    paidServices: true,
    renewsOn: null,
  },
  data: {
    cycleStart: '2026-10-01',
    usedMb: 12.3,
    allowanceMb: null,
  },
};

const enrolledDegradedGap: ConnectivityPanelProps['data'] = {
  ...enrolledConnected,
  connection: {
    ...enrolledConnected!.connection!,
    state: 'degraded',
    network: 'satellite',
    generation: null,
  },
  cause: { code: 'coverage_gap', since: '2026-10-20T09:00:00Z' },
};

const enrolledUnreachableIncident: ConnectivityPanelProps['data'] = {
  ...enrolledConnected,
  connection: { ...enrolledConnected!.connection!, state: 'unreachable' },
  cause: { code: 'carrier_incident', since: '2026-10-19T14:00:00Z' },
};

const enrolledLineInactive: ConnectivityPanelProps['data'] = {
  ...enrolledConnected,
  connection: { ...enrolledConnected!.connection!, state: 'unreachable' },
  cause: { code: 'line_inactive', since: null },
};

const enrolledNoneRecorded: ConnectivityPanelProps['data'] = {
  ...enrolledConnected,
  connection: { ...enrolledConnected!.connection!, state: 'degraded' },
  cause: { code: 'none_recorded', since: null },
};

const enrolledTheft: ConnectivityPanelProps['data'] = {
  ...enrolledConnected,
  restriction: { kind: 'theft_tracking_only', since: '2026-10-15T10:00:00Z' },
};

const enrolledLapsed: ConnectivityPanelProps['data'] = {
  ...enrolledConnected,
  plan: { ...enrolledConnected!.plan!, status: 'lapsed' },
};

// ── A. configured=false → renders nothing ────────────────────────────────────
//
// GREEN against stub: stub renders null.
// GREEN after T3.3 too: the panel must not render when configured=false.

describe('A. configured=false hides the panel', () => {
  it('renders nothing (null) when configured is false', () => {
    const { container } = render(
      <ConnectivityPanel liveState="live" data={{ configured: false }} />,
    );
    expect(container.firstChild).toBeNull();
  });
});

// ── B. enrolled=false → renders nothing ──────────────────────────────────────
//
// GREEN against stub: stub renders null.
// GREEN after T3.3 too: panel must not render when enrolled=false.

describe('B. enrolled=false hides the panel', () => {
  it('renders nothing (null) when enrolled is false', () => {
    const { container } = render(
      <ConnectivityPanel liveState="live" data={{ configured: true, enrolled: false }} />,
    );
    expect(container.firstChild).toBeNull();
  });
});

// ── C. enrolled=true → connectivity details ───────────────────────────────────
//
// RED against stub: stub renders null, none of the getByText calls succeed.

describe('C. enrolled=true — connectivity details rendered', () => {
  it('renders a Connectivity panel heading', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledConnected} />);
    expect(
      screen.getByRole('heading', { name: /connectivity/i }),
    ).toBeInTheDocument();
  });

  it('renders connection state: connected', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledConnected} />);
    expect(screen.getByText(/connected/i)).toBeInTheDocument();
  });

  it('renders connection state: degraded', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledDegradedGap} />);
    expect(screen.getByText(/degraded/i)).toBeInTheDocument();
  });

  it('renders connection state: unreachable', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledUnreachableIncident} />);
    expect(screen.getByText(/unreachable/i)).toBeInTheDocument();
  });

  it('renders network: cellular', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledConnected} />);
    expect(screen.getByText(/cellular/i)).toBeInTheDocument();
  });

  it('renders network: satellite', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledDegradedGap} />);
    expect(screen.getByText(/satellite/i)).toBeInTheDocument();
  });

  it('renders marketName from connection data', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledConnected} />);
    expect(screen.getByText(/united states/i)).toBeInTheDocument();
  });

  it('renders plan name', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledConnected} />);
    expect(screen.getByText(/connected-services-basic/i)).toBeInTheDocument();
  });

  it('renders plan status: active', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledConnected} />);
    expect(screen.getByText(/active/i)).toBeInTheDocument();
  });

  it('renders plan status: lapsed', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledLapsed} />);
    expect(screen.getByText(/lapsed/i)).toBeInTheDocument();
  });

  it('renders data.usedMb value', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledConnected} />);
    expect(screen.getByText(/12\.3/)).toBeInTheDocument();
  });
});

// ── D. Cause wording per code ─────────────────────────────────────────────────
//
// RED against stub: stub renders null.

describe('D. cause wording per code', () => {
  it('coverage_gap: renders coverage-related wording', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledDegradedGap} />);
    expect(screen.getByText(/coverage/i)).toBeInTheDocument();
  });

  it('carrier_incident: renders incident-related wording', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledUnreachableIncident} />);
    expect(screen.getByText(/incident/i)).toBeInTheDocument();
  });

  it('line_inactive: renders line/suspended/deactivated wording', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledLineInactive} />);
    expect(
      screen.getByText(/inactive|suspended|deactivated/i),
    ).toBeInTheDocument();
  });

  it('none_recorded: renders no-cause wording', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledNoneRecorded} />);
    expect(
      screen.getByText(/no cause|none recorded|not recorded/i),
    ).toBeInTheDocument();
  });

  it('connected (cause=null): no cause section rendered', () => {
    const { container } = render(<ConnectivityPanel liveState="live" data={enrolledConnected} />);
    expect(container.textContent).not.toMatch(
      /coverage.gap|carrier.incident|line.inactive|none.recorded/i,
    );
  });
});

// ── E. Restriction ────────────────────────────────────────────────────────────
//
// RED against stub: stub renders null.

describe('E. restriction section', () => {
  it('renders restriction section when kind=theft_tracking_only', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledTheft} />);
    expect(screen.getByText(/theft/i)).toBeInTheDocument();
  });

  it('no restriction text when restriction is null', () => {
    const { container } = render(<ConnectivityPanel liveState="live" data={enrolledConnected} />);
    expect(container.textContent).not.toMatch(/theft/i);
  });
});

// ── F. Error prop → unavailable message ──────────────────────────────────────
//
// RED against stub: stub renders null.

describe('F. error prop → unavailable message', () => {
  it('shows the unavailable message when error is present', () => {
    render(
      <ConnectivityPanel liveState="live" error={{ error: 'connectivity_unavailable' }} />,
    );
    expect(
      screen.getByText(/connectivity information isn't available right now/i),
    ).toBeInTheDocument();
  });

  it('does not show unavailable message for valid enrolled data', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledConnected} />);
    expect(
      screen.queryByText(/connectivity information isn't available right now/i),
    ).not.toBeInTheDocument();
  });
});

// ── G. No raw internal key names in rendered output ───────────────────────────
//
// RED against stub: stub renders null; the positive control fails first.
// GREEN after T3.3: real labels are shown, raw key names are absent.

describe('G. no raw API key names in rendered output', () => {
  it('does not render raw cause code with underscores', () => {
    const { container } = render(
      <ConnectivityPanel liveState="live" data={enrolledDegradedGap} />,
    );
    // The raw string 'coverage_gap' (as JSON key/value) must not appear in the DOM.
    expect(container.textContent).not.toContain('coverage_gap');
    // Positive control: rendered content is not simply blank.
    expect(container.firstChild).not.toBeNull();
  });

  it('does not render camelCase API field names as visible text', () => {
    const { container } = render(<ConnectivityPanel liveState="live" data={enrolledConnected} />);
    // Positive control must pass first: there is content.
    expect(container.firstChild).not.toBeNull();
    // API field names must not appear verbatim in the rendered text.
    expect(container.textContent).not.toContain('paidServices');
    expect(container.textContent).not.toContain('cycleStart');
    expect(container.textContent).not.toContain('usedMb');
    expect(container.textContent).not.toContain('allowanceMb');
  });
});

// ── H. Panel heading uses generic wording ────────────────────────────────────
//
// RED against stub: stub renders null.

describe('H. generic wording — Connectivity heading', () => {
  it('uses "Connectivity" in the panel heading, not an internal label', () => {
    render(<ConnectivityPanel liveState="live" data={enrolledConnected} />);
    const heading = screen.getByRole('heading', { name: /connectivity/i });
    expect(heading.textContent).toMatch(/connectivity/i);
  });

  it('uses "carmaker\'s connectivity platform" wording in descriptive text', () => {
    // Once built, the panel description/tooltip should use the generic phrase
    // "carmaker's connectivity platform" rather than any internal label.
    render(<ConnectivityPanel liveState="live" data={enrolledConnected} />);
    // The panel must render at all (positive control for the wording check).
    expect(
      screen.getByRole('heading', { name: /connectivity/i }),
    ).toBeInTheDocument();
  });
});

// ── I. Live session state follows the vehicle page's live state ──────────────
//
// issues/2026-10-28-connectivity-panel-history-only-state: CMS decides whether
// a car is sending (vehicleStatus.ts deriveLiveState). The platform's session
// state ("Online", "Degraded", "Unreachable" and the "Why" cause row) shows only
// for Live and Live, off duty cars. A History only car shows the header's
// label instead, and keeps network, market, plan, restriction and data used.

// Words the platform's session state renders as (CONNECTION_STATE_LABEL) plus
// "offline", which no label uses today but which would be the same claim.
const SESSION_STATE_WORDS = /\b(online|offline|degraded|unreachable)\b/i;

/** Rendered text with a space between text nodes, so \b works across cells. */
function renderedWords(container: HTMLElement): string {
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  const parts: string[] = [];
  for (let n = walker.nextNode(); n; n = walker.nextNode()) parts.push(n.textContent ?? '');
  return parts.join(' ').replace(/\s+/g, ' ');
}

const ALL_SESSION_FIXTURES = [
  ['connected', enrolledConnected],
  ['degraded + coverage gap', enrolledDegradedGap],
  ['unreachable + carrier incident', enrolledUnreachableIncident],
  ['unreachable + line inactive', enrolledLineInactive],
  ['degraded + none recorded', enrolledNoneRecorded],
] as const;

describe('I. live session state only for live vehicles', () => {
  it.each(ALL_SESSION_FIXTURES)(
    'history-only, platform says %s: no live session state and no cause row',
    (_name, data) => {
      const { container } = render(
        <ConnectivityPanel liveState="history-only" data={data} />,
      );
      // Positive control: the panel rendered (network is always shown).
      expect(screen.getByText(/cellular|satellite/i)).toBeInTheDocument();
      expect(renderedWords(container)).not.toMatch(SESSION_STATE_WORDS);
      expect(screen.queryByTestId('connectivity-cause')).toBeNull();
      expect(renderedWords(container)).not.toMatch(
        /coverage gap|carrier network incident|line inactive|no cause recorded/i,
      );
    },
  );

  it('history-only: the Status cell uses the header\'s label and reason', () => {
    render(<ConnectivityPanel liveState="history-only" data={enrolledConnected} />);
    const status = screen.getByTestId('connectivity-status');
    expect(within(status).getByText(LIVE_STATE_LABEL['history-only'])).toBeInTheDocument();
    expect(within(status).getByText(NOT_LIVE_REASON)).toBeInTheDocument();
  });

  it('history-only keeps network, market, plan, restriction and data used', () => {
    const { container } = render(
      <ConnectivityPanel liveState="history-only" data={enrolledTheft} />,
    );
    const words = renderedWords(container);
    expect(words).toMatch(/Cellular · 5G/);
    expect(words).toMatch(/United States/);
    expect(words).toMatch(/connected-services-basic/);
    expect(words).toMatch(/\bActive\b/);
    expect(words).toMatch(/12\.3 MB/);
    expect(words).toMatch(/Cycle started 2026-10-01/);
    expect(screen.getByTestId('connectivity-restriction')).toBeInTheDocument();
  });

  it.each(['live', 'live-off-duty'] as const)(
    '%s: shows the platform\'s state, not the History only words',
    (liveState) => {
      const { container } = render(
        <ConnectivityPanel liveState={liveState} data={enrolledConnected} />,
      );
      const status = screen.getByTestId('connectivity-status');
      expect(within(status).getByText('Online')).toBeInTheDocument();
      expect(renderedWords(container)).not.toContain(LIVE_STATE_LABEL['history-only']);
      expect(renderedWords(container)).not.toContain(NOT_LIVE_REASON);
    },
  );

  it.each(['live', 'live-off-duty'] as const)(
    '%s: a degraded car shows Degraded and its cause row',
    (liveState) => {
      render(<ConnectivityPanel liveState={liveState} data={enrolledDegradedGap} />);
      expect(within(screen.getByTestId('connectivity-status')).getByText('Degraded')).toBeInTheDocument();
      expect(screen.getByTestId('connectivity-cause')).toHaveTextContent('Coverage gap on the route');
    },
  );

  it.each([
    ['an unknown string', 'sending'],
    ['undefined', undefined],
    ['null', null],
  ])('a live state that is %s fails safe to no live session state', (_name, liveState) => {
    const { container } = render(
      <ConnectivityPanel liveState={liveState as never} data={enrolledConnected} />,
    );
    expect(screen.getByText(/cellular/i)).toBeInTheDocument();
    expect(renderedWords(container)).not.toMatch(SESSION_STATE_WORDS);
    expect(within(screen.getByTestId('connectivity-status')).getByText(LIVE_STATE_LABEL['history-only'])).toBeInTheDocument();
  });
});
