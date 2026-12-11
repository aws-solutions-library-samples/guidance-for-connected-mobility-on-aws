// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Health findings on Overview (spec 2026-09-30-cms-vehicle-detail-ia D11, Task
// 5.3.alt). AVX's vehicle health agent is a Tier 2 agent: it reasons on a
// schedule and writes each conclusion with its evidence. This section narrates
// those conclusions as written, through CMS's own route
// (`GET /api/v1/vehicles/{id}/findings`), never AVX's endpoint directly.
//
// Two rules carry the section:
//   * Each finding says when it was computed: "As of <relative>, <absolute>",
//     from the finding's own `computedAt`. A finding without one reads
//     "As of unknown". The current time is never substituted: that would present
//     a days-old conclusion as fresh.
//   * "No health findings" renders only when the route read every finding for
//     the vehicle (`findingsStatus: "ok"`). Any other answer is its own state.

import React, { useEffect, useState } from 'react';
import { Badge, Box, Container, ExpandableSection, Header, SpaceBetween, StatusIndicator } from '@cloudscape-design/components';
import { getApiEndpoint } from '../../../../config/api';
import { authFetch } from '../../../../utils/authFetch';

export interface FindingEvidence {
  kind?: string | null;
  source?: string | null;
  sourceRef?: string | null;
  value?: unknown;
  computedAt?: string | null;
}

export interface VehicleFinding {
  findingId: string;
  kind?: string | null;
  headline: string;
  detail?: string | null;
  severity?: string | null;
  confidence?: string | null;
  computedAt?: string | null;
  evidence?: FindingEvidence[];
  evidenceTotal?: number;
}

type FindingsState =
  | { vehicleId: string; kind: 'unavailable'; at: string; reason: string | null }
  | { vehicleId: string; kind: 'ok'; at: string; findings: VehicleFinding[] };

/** "5 minutes ago", "2 days ago". Empty input or a future time is handled by the caller. */
export function formatRelativeAge(thenMs: number, nowMs: number): string {
  const seconds = Math.max(0, Math.floor((nowMs - thenMs) / 1000));
  if (seconds < 60) return 'less than a minute ago';
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} minute${minutes === 1 ? '' : 's'} ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} hour${hours === 1 ? '' : 's'} ago`;
  const days = Math.floor(hours / 24);
  return `${days} day${days === 1 ? '' : 's'} ago`;
}

/** "As of 2 days ago, 9/29/2026, 10:00:00 AM", or "As of unknown" with no usable `computedAt`. */
export function asOfText(computedAt: string | null | undefined, nowMs: number = Date.now()): string {
  const ms = typeof computedAt === 'string' ? Date.parse(computedAt) : NaN;
  if (!Number.isFinite(ms)) return 'As of unknown';
  return `As of ${formatRelativeAge(ms, nowMs)}, ${new Date(ms).toLocaleString()}`;
}

// AVX's Finding schema allows five severities; its writers emit attention, soon and routine today.
const SEVERITY: Record<string, { label: string; color: 'red' | 'blue' | 'grey' }> = {
  p0: { label: 'Urgent', color: 'red' },
  attention: { label: 'Attention', color: 'red' },
  soon: { label: 'Soon', color: 'blue' },
  routine: { label: 'Routine', color: 'grey' },
  informational: { label: 'Info', color: 'grey' },
};

function formatValue(value: unknown): string {
  if (value == null) return '—';
  if (typeof value === 'object') {
    if (Array.isArray(value)) return value.map(formatValue).join(', ');
    return Object.entries(value as Record<string, unknown>)
      .map(([k, v]) => `${k}: ${typeof v === 'object' && v !== null ? JSON.stringify(v) : String(v)}`)
      .join(', ');
  }
  return String(value);
}

function FindingRow({ finding, nowMs }: { finding: VehicleFinding; nowMs: number }) {
  const sev = SEVERITY[(finding.severity || '').toLowerCase()];
  const evidence = Array.isArray(finding.evidence) ? finding.evidence : [];
  const total = typeof finding.evidenceTotal === 'number' ? finding.evidenceTotal : evidence.length;
  return (
    <div data-testid="finding-row" style={{ borderTop: '1px solid #e9ebed', paddingTop: '12px' }}>
      <SpaceBetween size="xxs">
        <SpaceBetween direction="horizontal" size="xs">
          <Box variant="h4">{finding.headline}</Box>
          <Badge color={sev?.color ?? 'grey'}>{sev?.label ?? (finding.severity || 'Unrated')}</Badge>
        </SpaceBetween>
        <Box variant="small" color="text-body-secondary">
          <span data-testid="finding-as-of">{asOfText(finding.computedAt, nowMs)}</span>
          {finding.confidence ? ` · Confidence: ${finding.confidence}` : ''}
        </Box>
        {finding.detail && finding.detail !== finding.headline && (
          <Box variant="p">
            <span style={{ whiteSpace: 'pre-line' }}>{finding.detail}</span>
          </Box>
        )}
        {total > 0 && (
          <span data-testid="finding-evidence">
            <ExpandableSection headerText={`Evidence (${total})`} variant="footer">
              <ul style={{ margin: 0, paddingLeft: '18px' }}>
                {evidence.map((e, i) => (
                  <li key={i}>
                    {`${e.sourceRef || e.kind || 'evidence'}: ${formatValue(e.value)}`}
                  </li>
                ))}
              </ul>
              {total > evidence.length && (
                <Box variant="small" color="text-body-secondary">
                  {`Showing ${evidence.length} of ${total} evidence items.`}
                </Box>
              )}
            </ExpandableSection>
          </span>
        )}
      </SpaceBetween>
    </div>
  );
}

export function VehicleFindingsSection({ vehicleId }: { vehicleId: string }) {
  const [state, setState] = useState<FindingsState | undefined>(undefined);

  useEffect(() => {
    let cancelled = false;
    const settle = (s: FindingsState) => {
      if (!cancelled) setState(s);
    };
    (async () => {
      const attempted = new Date().toISOString();
      const unavailable = (at: string = attempted, reason: string | null = null) =>
        settle({ vehicleId, kind: 'unavailable', at, reason });
      const apiEndpoint = getApiEndpoint();
      if (!apiEndpoint) return unavailable();
      try {
        const res = await authFetch(`${apiEndpoint}api/v1/vehicles/${encodeURIComponent(vehicleId)}/findings`);
        const body = res.ok ? await res.json() : null;
        const at = typeof body?.checkedAt === 'string' ? body.checkedAt : attempted;
        if (body?.findingsStatus !== 'ok' || !Array.isArray(body.findings)) {
          return unavailable(at, typeof body?.reason === 'string' ? body.reason : null);
        }
        const findings = (body.findings as unknown[]).filter(
          (f): f is VehicleFinding =>
            typeof f === 'object' && f !== null && typeof (f as VehicleFinding).headline === 'string',
        );
        // A finding that cannot be shown might be the only one; never turn it into "none".
        if (findings.length !== body.findings.length) return unavailable(at);
        settle({ vehicleId, kind: 'ok', at, findings });
      } catch {
        unavailable();
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [vehicleId]);

  const current = state && state.vehicleId === vehicleId ? state : undefined;
  const nowMs = Date.now();
  let body: React.ReactNode;
  if (!current) {
    body = <StatusIndicator type="loading">Checking for health findings…</StatusIndicator>;
  } else if (current.kind === 'unavailable') {
    body =
      current.reason === 'vehicle_has_no_vin' ? (
        <StatusIndicator type="info">Health findings can't be looked up: this vehicle has no VIN.</StatusIndicator>
      ) : current.reason === 'findings_incomplete' ? (
        <StatusIndicator type="warning">
          {`Findings could not be read in full. Last check ${new Date(current.at).toLocaleString()}.`}
        </StatusIndicator>
      ) : (
        <StatusIndicator type="warning">
          {`Findings service unreachable. Last check ${new Date(current.at).toLocaleString()}.`}
        </StatusIndicator>
      );
  } else if (current.findings.length === 0) {
    body = (
      <StatusIndicator type="info">
        {`No health findings for this vehicle. Checked at ${new Date(current.at).toLocaleString()}.`}
      </StatusIndicator>
    );
  } else {
    body = (
      <SpaceBetween size="s">
        {current.findings.map((f) => (
          <FindingRow key={f.findingId} finding={f} nowMs={nowMs} />
        ))}
      </SpaceBetween>
    );
  }

  return (
    <Container
      header={
        <Header variant="h2" description="Conclusions from the vehicle health agent, with the evidence behind each.">
          Health findings
        </Header>
      }
    >
      <div data-testid="findings-status">{body}</div>
    </Container>
  );
}

export default VehicleFindingsSection;
