// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// AgentActivityFeed: placeholder — the cost-optimization agent (Monitor / Diagnose /
// Recommend / Learn / Lifecycle) is designed but not yet deployed. A Tier 2 spec will
// build the agents and the artifact contract; until then this panel renders an
// explicit "not yet available" state rather than fabricated agent messages.
// See spec 2026-09-02-cms-fleet-intelligence-v1 § D2 / § D7 and decisions.md.
//
// AgentActivityList (named export) renders a feed from entries supplied by the
// caller. It holds no data of its own; the Fleet Intelligence overview passes
// entries read through its tile contract (spec 2026-10-01-fi-overview-dashboard).

import React from 'react';
import {
  Box,
  Container,
  Header,
  Link,
  StatusIndicator,
} from '@cloudscape-design/components';

export interface AgentActivityListEntry {
  id: string;
  /** Already formatted from the entry's own timestamp, e.g. "2:45 AM" or "Sep 30, 2:45 AM". */
  time: string;
  agent: string;
  message: string;
  tone: 'error' | 'warning' | 'success' | 'info';
  /** Full screen for the entry's feature. */
  href?: string;
}

/** Only in-app paths ("/x"), never another origin ("//host", "https://..."). */
export const isInAppPath = (href: string | undefined): href is string =>
  typeof href === 'string' && href.startsWith('/') && !href.startsWith('//');

export const AgentActivityList: React.FC<{
  entries: AgentActivityListEntry[];
  /** In-app navigation for an entry's link (a full page reload would drop the session). */
  onOpen: (href: string) => void;
}> = ({ entries, onOpen }) => {
  if (entries.length === 0) {
    return (
      <Box color="text-body-secondary" padding={{ vertical: 's' }}>
        No agent activity yet.
      </Box>
    );
  }
  return (
    // One grid for the whole list (rows use display: contents), so the time
    // column lines up whether or not an entry carries a date.
    <ul
      style={{
        listStyle: 'none', margin: 0, padding: 0, display: 'grid',
        gridTemplateColumns: 'minmax(72px, max-content) 1fr auto', columnGap: '12px', rowGap: '12px',
      }}
    >
      {entries.map((e) => (
        <li key={e.id} style={{ display: 'contents' }}>
          <Box color="text-body-secondary" fontSize="body-s">{e.time}</Box>
          <StatusIndicator type={e.tone}>
            <b>{e.agent}:</b> {e.message}
          </StatusIndicator>
          {isInAppPath(e.href) ? (
            <Link
              href={e.href}
              onFollow={(ev) => {
                ev.preventDefault();
                onOpen(e.href as string);
              }}
            >
              Open
            </Link>
          ) : <span />}
        </li>
      ))}
    </ul>
  );
};

const AgentActivityFeed: React.FC = () => {
  return (
    <Container header={<Header variant="h2">Agent Activity</Header>}>
      <Box
        textAlign="center"
        padding="l"
        color="text-body-secondary"
      >
        Cost optimization agents are not yet deployed. A Tier 2 spec will build
        the Monitor, Diagnose, Recommend, Learn, and Lifecycle agents and surface
        their activity here.
      </Box>
    </Container>
  );
};

export default AgentActivityFeed;
