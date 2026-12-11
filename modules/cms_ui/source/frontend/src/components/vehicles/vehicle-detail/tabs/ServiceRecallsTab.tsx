// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Service & Recalls tab (spec 2026-09-30-cms-vehicle-detail-ia D2; PRD tab 4).
// Group 4 moves the existing Service table here, offers scheduling only to
// callers who may write to this vehicle (D4), and shows the recall status from
// the page's one recall lookup (the same one the header pill and the Overview
// tile read), so the three cannot disagree. Group 5 (Task 5.1) adds the Meridian
// recall list itself, DMS repair orders and the warranty-coverage note.

import React, { useEffect, useState } from 'react';
import {
  Badge,
  Box,
  Button,
  CollectionPreferences,
  Container,
  Header,
  Link,
  Pagination,
  Popover,
  Select,
  SpaceBetween,
  StatusIndicator,
  Table,
} from '@cloudscape-design/components';
import { getApiEndpoint } from '../../../../config/api';
import { formatMiles } from '../../../../utils/units';
import { authFetch } from '../../../../utils/authFetch';
import { dmsFleetRepairOrderUrl } from '../../../../utils/dmsLinks';
import { formatCacheAge, legFromBody, type LegProvenance } from '../../../alerts/maintenance/dataProvenance';
import type { MaintenanceAlert, RecallLookup, VehicleGrounding, VehicleMetadata, CoverageLookup, SnapshotOpenItem, SnapshotRecentItem, GroundingHistoryEntry } from '../vehicleDetailTypes';
import { formatSnapshotDate } from '../vehicleDetailTypes';
import { returnedByLabel, groundedByKindLabel } from '../../../fleet-intelligence/action-queue/labels';

export interface ServiceRecallsTabProps {
  vehicleId: string;
  vehicle: VehicleMetadata;
  maintenanceAlerts: MaintenanceAlert[];
  /**
   * True when the server has more than 100 maintenance alerts for this vehicle
   * (the page carries `maintenanceAlerts[:100]` and `hasMore`). When true the
   * counter renders as `N+` so the operator knows the list is truncated.
   * Task 6: Review Cycle 10a W3.
   */
  hasMoreMaintenanceAlerts: boolean;
  recalls: RecallLookup;
  /** Coverage from the FI vehicle route (G6-5). */
  coverageLookup?: CoverageLookup;
  /** platform-admin, or fleet-operator on this vehicle's fleet. */
  canWrite: boolean;
  selectedAlerts: MaintenanceAlert[];
  onSelectionChange: (alerts: MaintenanceAlert[]) => void;
  /** Opens the scheduling modal. The page passes it only to a caller who may write. */
  onSchedule?: () => void;
}

const FILTER_LABELS: Record<string, string> = {
  ACTIVE: 'Active (Open + Scheduled)',
  ALL: 'All Records',
  OPEN: 'Open Alerts Only',
  IN_PROGRESS: 'Scheduled Only',
  COMPLETED: 'Service History',
};

// Raw values look like 'maintenance.coolant_critical_overheat', 'BRAKE_PAD_WEAR'
// or 'VSA_VOICE_TRIAGE'. Strip a dotted prefix, swap underscores for spaces and
// title-case, keeping a short allowlist of automotive acronyms in caps.
const ACRONYMS = new Set(['VSA', 'DEF', 'AC', 'DTC', 'ABS', 'ECM', 'RPM', 'EGR', 'API', 'GPS']);
function formatServiceType(item: any): string {
  const raw = String(item.serviceType || item.alertType || item.type || 'Unknown');
  return raw
    .replace(/^[^.]+\./, '')
    .replace(/_/g, ' ')
    .split(/\s+/)
    .filter(Boolean)
    .map((w) => (ACRONYMS.has(w.toUpperCase()) ? w.toUpperCase() : w.charAt(0).toUpperCase() + w.slice(1).toLowerCase()))
    .join(' ');
}

// Format an underscore_code or UPPER_CODE to sentence case for display.
// Spec 2026-10-22-vehicle-data-consistency, decisions.md 2026-10-26 ~22:25Z.
// TIRE_ROTATION → "Tire rotation"; scheduled_maintenance → "Scheduled maintenance".
// Already-sentence-cased labels ("Fleet service booking") pass through unchanged.
function formatCode(code: string | null | undefined): string {
  if (!code) return '—';
  const s = code.replace(/_/g, ' ').toLowerCase();
  return s.charAt(0).toUpperCase() + s.slice(1);
}

// Descriptions range from short clauses to em-dash strings whose tail is a raw
// threshold dump. Show the head segment, clipped, with the full text on hover.
function DescriptionCell({ item }: { item: any }) {
  const fullText = String(item.description || item.message || item.notes || 'N/A');
  const head = fullText.split(/\s+—\s+|\s+--\s+/)[0];
  const MAX = 60;
  const summary = head.length > MAX ? head.slice(0, MAX).trimEnd() + '…' : head;
  const needsPopover = summary !== fullText;
  const cellSpan = (
    <span
      style={{
        display: 'inline-block', maxWidth: 320, overflow: 'hidden', textOverflow: 'ellipsis',
        whiteSpace: 'nowrap', verticalAlign: 'middle', cursor: needsPopover ? 'help' : 'default',
      }}
    >
      {summary}
    </span>
  );
  if (!needsPopover) return cellSpan;
  return (
    <Popover dismissButton={false} position="top" size="large" triggerType="text" content={<Box variant="p">{fullText}</Box>}>
      {cellSpan}
    </Popover>
  );
}

/**
 * Recall status from the page's recall lookup. "No open recalls" renders only
 * when the Meridian feed was read for this vehicle, and it names the source and
 * the check time; any other answer (including not_in_cohort and 503) says the
 * status is unavailable. Never shows "no open recalls" when available is false.
 * With open recalls: campaign id, component, match basis (CONFIRMED or POPULATION
 * as its own word), full safety_text verbatim, do-not-drive / park-outside notices,
 * and remedied ones marked done. Source: Meridian recall feed.
 */
export function RecallStatus({ recalls }: { recalls: RecallLookup }) {
  const checked = recalls.known && recalls.checkedAt ? new Date(recalls.checkedAt).toLocaleString() : null;
  const source = `Checked the Meridian recall feed ${checked ? `at ${checked}` : '(time not reported)'}.`;

  // FI route campaigns (the new path). When campaigns is absent, fall back to the
  // legacy `recalls` list so existing tests and display shapes still work.
  const campaigns = recalls.known ? (recalls.campaigns ?? null) : null;
  const legacyRecalls = recalls.known ? (recalls.recalls ?? []) : [];

  let body: React.ReactNode;
  if (recalls.known && recalls.openCount === 0 && !campaigns?.length) {
    body = <StatusIndicator type="info">{`No open recalls for this vehicle. ${source}`}</StatusIndicator>;
  } else if (recalls.known && recalls.openCount > 0 && !campaigns) {
    const n = recalls.openCount;
    body = <StatusIndicator type="warning">{`${n} open ${n === 1 ? 'recall' : 'recalls'} for this vehicle. ${source}`}</StatusIndicator>;
  } else if (recalls.known && campaigns) {
    const openCount = campaigns.filter((c) => !c.remedied).length;
    if (openCount === 0) {
      body = <StatusIndicator type="info">{`No open recalls for this vehicle. ${source}`}</StatusIndicator>;
    } else {
      body = <StatusIndicator type="warning">{`${openCount} open ${openCount === 1 ? 'recall' : 'recalls'} for this vehicle. ${source}`}</StatusIndicator>;
    }
  } else if (!recalls.known && recalls.pending) {
    body = <StatusIndicator type="loading">Checking the Meridian recall feed…</StatusIndicator>;
  } else {
    body = (
      <StatusIndicator type="info">
        Unavailable for this vehicle: the Meridian recall feed could not be read for this vehicle.
      </StatusIndicator>
    );
  }

  return (
    <Container header={<Header variant="h2">Recalls</Header>}>
      <SpaceBetween size="m">
        <span data-testid="service-recalls-status">{body}</span>
        {/* FI campaigns path */}
        {campaigns?.map((c, i) => (
          <div key={c.campaign_id || i} data-testid="recall-entry" style={{ borderTop: '1px solid #e9ebed', paddingTop: '12px' }}>
            <SpaceBetween size="xxs">
              <Box variant="h4">
                {c.campaign_id || 'Campaign id not reported'}
                {c.component ? ` · ${c.component}` : ''}
                {c.remedied && <Badge color="green" data-testid="recall-remedied"> Done</Badge>}
              </Box>
              <Box variant="small" color="text-body-secondary">
                {c.received_date ? `received ${c.received_date}` : ''}
                {c.match_basis ? ` · ${c.match_basis}` : ''}
              </Box>
              {c.do_not_drive && <Box variant="p"><strong>⛔ Do not drive.</strong></Box>}
              {c.park_outside && <Box variant="p"><strong>⚠ Park outside.</strong></Box>}
              {c.safety_text && (
                <Box variant="p" data-testid="recall-safety-text">
                  {c.safety_text.split('\n').map((line, j) => (
                    <React.Fragment key={j}>{line}{j < c.safety_text.split('\n').length - 1 && <br />}</React.Fragment>
                  ))}
                </Box>
              )}
              {c.remedy_available_from && (
                <Box variant="small">Remedy available from {c.remedy_available_from}.</Box>
              )}
            </SpaceBetween>
          </div>
        ))}
        {/* Legacy path (old RecallRecord format) */}
        {!campaigns && legacyRecalls.map((r, i) => (
          <div key={r.campaignId || i} data-testid="recall-entry" style={{ borderTop: '1px solid #e9ebed', paddingTop: '12px' }}>
            <SpaceBetween size="xxs">
              <Box variant="h4">
                {r.campaignId || 'Campaign id not reported'}
                {r.component ? ` · ${r.component}` : ''}
              </Box>
              <Box variant="small" color="text-body-secondary">
                {[r.manufacturer, formatModels(r.models), r.receivedDate ? `issued ${r.receivedDate}` : null]
                  .filter(Boolean)
                  .join(' · ')}
              </Box>
              {r.summary && <Box variant="p">{r.summary}</Box>}
              {r.consequence && <Box variant="p"><strong>Risk:</strong> {r.consequence}</Box>}
              {r.remedy && <Box variant="p"><strong>Remedy:</strong> {r.remedy}</Box>}
            </SpaceBetween>
          </div>
        ))}
      </SpaceBetween>
    </Container>
  );
}

function formatModels(models: unknown): string | null {
  if (!Array.isArray(models)) return null;
  const names = models.filter((m): m is string => typeof m === 'string' && m.trim() !== '');
  return names.length > 0 ? names.join(', ') : null;
}

/** One row of `GET /api/v1/service-history?vehicleId=` (DMS-backed on staging). */
interface ServiceRecord {
  serviceId?: string;
  serviceDate?: string;
  serviceType?: string;
  description?: string;
  provider?: string;
  status?: string;
  /** 'dms' when the row came from DMS's own answer; 'cache' when only CMS's copy has it. */
  provenance?: string;
}

type RepairOrdersState =
  | { vehicleId: string; kind: 'failed'; at: string }
  | { vehicleId: string; kind: 'ok'; at: string; records: ServiceRecord[]; leg: LegProvenance; fromDms: boolean };

/** The route asks for this many; it returns no total, so a full page may not be all of them. */
const REPAIR_ORDERS_LIMIT = 50;

/**
 * Repair orders for this vehicle from DMS (spec D9, Task 5.1). Read-only. A row
 * links to DMS's fleet repair-order page only when it came from DMS: a cache-only
 * row's id need not be a DMS repair-order id. A failed read is its own state,
 * never "no repair orders"; rows served from CMS's cache are labelled so.
 *
 * On a stage without DMS (`DMS_API_ENDPOINT` unset) the route reads CMS's own
 * service-history table and its body carries no `dataSource`/`cacheOnlyCount`.
 * The section then names CMS's service history as the source, never DMS.
 */
export function RepairOrdersSection({ vehicleId }: { vehicleId: string }) {
  const [state, setState] = useState<RepairOrdersState | undefined>(undefined);

  useEffect(() => {
    let cancelled = false;
    const settle = (s: RepairOrdersState) => {
      if (!cancelled) setState(s);
    };
    (async () => {
      const at = new Date().toISOString();
      const apiEndpoint = getApiEndpoint();
      if (!apiEndpoint) return settle({ vehicleId, kind: 'failed', at });
      try {
        const res = await authFetch(
          `${apiEndpoint}api/v1/service-history?vehicleId=${encodeURIComponent(vehicleId)}&limit=${REPAIR_ORDERS_LIMIT}`,
        );
        const body = res.ok ? await res.json() : null;
        if (!body || !Array.isArray(body.serviceRecords)) return settle({ vehicleId, kind: 'failed', at });
        // The DMS-backed path always declares its provenance; the legacy path never does.
        const fromDms = typeof body.cacheOnlyCount === 'number' || typeof body.dataSource === 'string';
        settle({ vehicleId, kind: 'ok', at, records: body.serviceRecords as ServiceRecord[], leg: legFromBody(body), fromDms });
      } catch {
        settle({ vehicleId, kind: 'failed', at });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [vehicleId]);

  const current = state && state.vehicleId === vehicleId ? state : undefined;
  let body: React.ReactNode;
  if (!current) {
    body = <StatusIndicator type="loading">Checking service history…</StatusIndicator>;
  } else if (current.kind === 'failed') {
    body = (
      <StatusIndicator type="warning">
        {`Service history could not be read. Last attempt ${new Date(current.at).toLocaleString()}.`}
      </StatusIndicator>
    );
  } else {
    const fromDms = current.fromDms;
    const checked = `Checked ${fromDms ? 'DMS' : 'CMS'} service history at ${new Date(current.at).toLocaleString()}.`;
    if (current.records.length === 0) {
      body = (
        <StatusIndicator type="info">
          {fromDms ? `No repair orders for this vehicle. ${checked}` : `No service records for this vehicle. ${checked}`}
        </StatusIndicator>
      );
    } else {
      const leg = current.leg;
      const age = formatCacheAge(leg.asOf);
      const note =
        leg.freshness === 'cached'
          ? `DMS could not be reached; these rows are CMS's last copy${age ? ` (${age})` : ''}.`
          : leg.freshness === 'partial'
            ? `Rows marked "Cached" could not be confirmed against DMS${age ? ` (oldest ${age})` : ''}.`
            : null;
      body = (
        <SpaceBetween size="s">
          <Box variant="small" color="text-body-secondary">
            <span data-testid="repair-orders-checked">{checked}</span>
            {note && <span data-testid="repair-orders-cache-note">{` ${note}`}</span>}
            {current.records.length >= REPAIR_ORDERS_LIMIT && (
              <span data-testid="repair-orders-limit">{` Showing the ${REPAIR_ORDERS_LIMIT} most recent.`}</span>
            )}
          </Box>
          <Table
            data-testid="repair-orders-table"
            variant="embedded"
            items={current.records}
            columnDefinitions={[
              {
                id: 'ro',
                header: 'Repair order',
                cell: (r) => {
                  const url = r.provenance === 'dms' ? dmsFleetRepairOrderUrl(r.serviceId) : null;
                  if (url) {
                    return (
                      <span data-testid="ro-link">
                        <Link href={url} external>{r.serviceId}</Link>
                      </span>
                    );
                  }
                  return r.serviceId || '—';
                },
              },
              { id: 'date', header: 'Opened', cell: (r) => (r.serviceDate ? String(r.serviceDate).slice(0, 10) : '—'), width: 120 },
              { id: 'description', header: 'Description', cell: (r) => r.description || '—' },
              { id: 'dealer', header: 'Dealer', cell: (r) => r.provider || '—' },
              { id: 'status', header: 'Status', cell: (r) => r.status || '—', width: 130 },
              {
                id: 'source',
                header: 'Source',
                cell: (r) =>
                  r.provenance === 'cache' || leg.freshness === 'cached' ? (
                    <span data-testid="repair-order-cached">
                      <Badge color="grey">Cached</Badge>
                    </span>
                  ) : fromDms ? (
                    'DMS'
                  ) : (
                    'CMS'
                  ),
                width: 100,
              },
            ]}
          />
        </SpaceBetween>
      );
    }
  }
  return (
    <Container
      header={
        <Header variant="h2" description="Service work recorded for this vehicle by dealers and in CMS.">
          Repair orders
        </Header>
      }
    >
      <div data-testid="repair-orders-status">{body}</div>
    </Container>
  );
}

/**
 * Grounding history table (spec D8, Group 9): returned groundings for this vehicle,
 * newest first, at most 20. Shows only when `grounding.history` is present and non-empty.
 * Columns: grounded (date), for (codes or campaign), returned (date), returned by, note.
 * Exported for testing alongside VehicleGrounding.override.test.tsx.
 */
export function GroundingHistorySection({ grounding }: { grounding?: VehicleGrounding }) {
  const history = grounding?.history;
  if (!history || history.length === 0) return null;

  // Newest first by returned_at (null entries sort as epoch 0, i.e. oldest)
  const sorted = [...history].sort((a, b) => {
    const ta = Date.parse(a.returned_at ?? '') || 0;
    const tb = Date.parse(b.returned_at ?? '') || 0;
    return tb - ta;
  });

  function forCell(entry: GroundingHistoryEntry): string {
    if (entry.reason === 'fault' && entry.fault_codes?.length) {
      return entry.fault_codes.join(', ');
    }
    return entry.campaign_id ?? '—';
  }

  // D9b: booking cancellation summary for override rows.
  function bookingsCell(entry: GroundingHistoryEntry): string {
    const bk = entry.bookings;
    if (!bk) return '—';
    if (bk.status === 'failed') return 'Not checked';
    // S4: null or unrecognised status → not yet known (show '—', not 'No open booking').
    if (bk.status !== 'done' && bk.status !== 'partial') return '—';
    // done or partial (partial: cancelled, the dealer system's notice still pending)
    const parts: string[] = [];
    if (bk.cancelled > 0) parts.push(`${bk.cancelled} cancelled`);
    if (bk.kept.length > 0) {
      // W3: aggregate all kept entries by their kept_because label.
      // S4: null kept_because maps to '—'.
      const reasonCounts = new Map<string, number>();
      for (const k of bk.kept) {
        const label = k.kept_because ? k.kept_because.replace(/_/g, ' ') : '—';
        reasonCounts.set(label, (reasonCounts.get(label) ?? 0) + 1);
      }
      const total = bk.kept.length;
      const labels = [...reasonCounts.keys()];
      parts.push(total > 1 ? `Kept ${total}: ${labels.join(', ')}` : `Kept: ${labels[0]}`);
    }
    if (parts.length === 0) return 'No open booking';
    return parts.join('; ');
  }

  return (
    <Container
      data-testid="grounding-history-section"
      header={
        <Header variant="h2" description="Closed grounding records for this vehicle, most recent first.">
          Grounding history
        </Header>
      }
    >
      <Table<GroundingHistoryEntry>
        data-testid="grounding-history-table"
        variant="embedded"
        items={sorted}
        columnDefinitions={[
          {
            id: 'grounded',
            header: 'Grounded',
            cell: (e) => formatSnapshotDate(e.grounded_at),
            width: 120,
          },
          {
            id: 'groundedBy',
            header: 'Grounded by',
            cell: (e) => groundedByKindLabel(e.grounded_by_kind),
            width: 210,
          },
          {
            id: 'for',
            header: 'For',
            cell: (e) => forCell(e),
          },
          {
            id: 'returned',
            header: 'Returned',
            cell: (e) => formatSnapshotDate(e.returned_at),
            width: 120,
          },
          {
            id: 'returnedBy',
            header: 'Returned by',
            cell: (e) => returnedByLabel(e.returned_by_kind),
            width: 210,
          },
          {
            id: 'note',
            header: 'Note',
            cell: (e) => e.override_reason ?? '—',
          },
          {
            id: 'serviceBooking',
            header: 'Service booking',
            cell: (e) => bookingsCell(e),
            width: 180,
          },
        ]}
      />
    </Container>
  );
}

/**
 * Warranty coverage (spec D6/D9, Task 5.1). DMS has no fleet-facing coverage read,
 * and its warranty module admits dealer roles only, so a link would open a page
 * no CMS fleet persona can use (decisions.md, Group 5). Text only.
 */
export function WarrantySection({ coverage }: { coverage?: CoverageLookup }) {
  if (!coverage) {
    return (
      <Container header={<Header variant="h2">Warranty coverage</Header>}>
        <Box variant="p" data-testid="warranty-coverage">
          Warranty coverage is not shown in CMS. Warranty records are kept in the dealer management
          system (DMS), which does not offer a fleet-facing view of them.
        </Box>
      </Container>
    );
  }
  return (
    <Container header={<Header variant="h2">Warranty coverage</Header>}>
      <div data-testid="warranty-coverage">
        {coverage.available ? (
          coverage.groups.length === 0 ? (
            <StatusIndicator type="info">No coverage records for this vehicle.</StatusIndicator>
          ) : (
            <Table
              data-testid="coverage-table"
              variant="embedded"
              items={coverage.groups}
              columnDefinitions={[
                { id: 'group', header: 'Group', cell: (g) => g.group },
                { id: 'ends_on', header: 'Ends on', cell: (g) => g.ends_on ?? '—' },
                { id: 'miles_left', header: 'Miles left', cell: (g) => g.miles_left != null ? formatMiles(g.miles_left) : '—' },
              ]}
            />
          )
        ) : (
          <StatusIndicator type="info">
            {coverage.pending ? 'Checking coverage…' : 'Unavailable for this vehicle.'}
          </StatusIndicator>
        )}
      </div>
    </Container>
  );
}

// ── Snapshot open items (Fix Group 24 F24.2) ────────────────────────────────
// Shows values.service.openItems from the snapshot when present.
// Hidden when openItems is null (null exactly when the open count is null).
// Fix cycle 2 (decisions.md 2026-10-26 ~22:25Z):
//   - Plan task codes formatted to sentence case (TIRE_ROTATION → "Tire rotation").
//   - FI queue tasks are already labels from derive.
//   - FI statuses formatted to sentence case with grey badge.
//   - Plan statuses (overdue, due) keep colored badges.
//   - Dates formatted via formatSnapshotDate (M/D/YYYY UTC).
//   - Counter shown only when cut (openItemsTotal > openItems.length).

const OPEN_ITEM_SOURCE_LABEL: Record<SnapshotOpenItem['source'], string> = {
  maintenance_plan: 'Maintenance plan',
  fi_queue: 'Service booking',
};

/** Status badge for an open item. Plan statuses → colored; FI queue → grey. */
function OpenItemStatusBadge({ item }: { item: SnapshotOpenItem }) {
  if (item.source === 'maintenance_plan') {
    const color = item.status === 'overdue' ? 'red' : 'blue';
    return <Badge color={color}>{item.status}</Badge>;
  }
  // FI queue status: format code → "Auto approved", "Pending", etc.
  return <Badge color="grey">{formatCode(item.status)}</Badge>;
}

/**
 * The snapshot's open maintenance-plan items and service bookings for this
 * vehicle (up to 10; the header shows how many of the total are listed when cut).
 * Never prints "ADP" or "generated".
 */
export function SnapshotOpenItemsSection({ vehicle }: { vehicle: VehicleMetadata }) {
  const service = vehicle.values?.service;
  const openItems = service?.openItems ?? null;
  if (!openItems) return null;

  const total = service?.openItemsTotal ?? openItems.length;
  // S1: show counter only when the list is cut (total exceeds what's shown).
  const counter = total > openItems.length ? `(showing ${openItems.length} of ${total})` : undefined;

  return (
    <Container
      data-testid="snapshot-open-items"
      header={
        <Header
          variant="h2"
          counter={counter}
          description="Open maintenance items and service bookings from the vehicle's service history"
        >
          Open service items
        </Header>
      }
    >
      {openItems.length === 0 ? (
        <StatusIndicator type="info">No open service items.</StatusIndicator>
      ) : (
        <Table<SnapshotOpenItem>
          variant="embedded"
          items={openItems}
          columnDefinitions={[
            {
              id: 'task',
              header: 'Task',
              // Plan tasks are task codes (TIRE_ROTATION → "Tire rotation").
              // FI queue tasks are already sentence-case labels from derive.
              cell: item => formatCode(item.task),
            },
            {
              id: 'status',
              header: 'Status',
              cell: item => <OpenItemStatusBadge item={item} />,
              width: 140,
            },
            {
              id: 'due',
              header: 'Due date',
              // S8: M/D/YYYY UTC via formatSnapshotDate.
              cell: item => item.dueDate ? formatSnapshotDate(item.dueDate) : '—',
              width: 130,
            },
            {
              id: 'dueMiles',
              header: 'Due at',
              cell: item => (item.dueMiles != null ? formatMiles(item.dueMiles) : '—'),
              width: 120,
            },
            {
              id: 'lastDone',
              header: 'Last done',
              // S8: M/D/YYYY UTC via formatSnapshotDate.
              cell: item => item.lastDone ? formatSnapshotDate(item.lastDone) : '—',
              width: 130,
            },
            {
              id: 'source',
              header: 'Source',
              cell: item => OPEN_ITEM_SOURCE_LABEL[item.source] ?? item.source,
              width: 150,
            },
          ]}
        />
      )}
    </Container>
  );
}

// ── Snapshot recent service (Fix Group 24 F24.2) ─────────────────────────────
// Shows values.service.recent from the snapshot when present.
// Hidden when recent is null (null exactly when the completed count is null).
// Fix cycle 2 (decisions.md 2026-10-26 ~22:25Z):
//   - ADP type/outcome enums formatted via formatCode.
//   - DMS RO: type is null → "—"; outcome = RO status shown as-is.
//   - Dates formatted via formatSnapshotDate (M/D/YYYY UTC).

const RECENT_SOURCE_LABEL: Record<SnapshotRecentItem['source'], string> = {
  service_record: 'Service record',
  dealer_repair_order: 'Dealer repair order',
  cms_service: 'CMS service',
};

function recentDetails(item: SnapshotRecentItem): string {
  const parts = item.parts?.filter(Boolean) ?? [];
  const codes = item.codes?.filter(Boolean) ?? [];
  const bits = [...parts, ...codes];
  return bits.length > 0 ? bits.join(', ') : '—';
}

/**
 * The snapshot's latest completed service records for this vehicle
 * (up to 10, newest first). Never prints "ADP" or "generated".
 */
export function SnapshotRecentServiceSection({ vehicle }: { vehicle: VehicleMetadata }) {
  const service = vehicle.values?.service;
  const recent = service?.recent ?? null;
  if (!recent) return null;

  return (
    <Container
      data-testid="snapshot-recent-service"
      header={
        <Header
          variant="h2"
          description="Latest completed service records from the vehicle's service history"
        >
          Recent service
        </Header>
      }
    >
      {recent.length === 0 ? (
        <StatusIndicator type="info">No recent service records.</StatusIndicator>
      ) : (
        <Table<SnapshotRecentItem>
          variant="embedded"
          items={recent}
          columnDefinitions={[
            {
              id: 'date',
              header: 'Date',
              // S8: M/D/YYYY UTC via formatSnapshotDate.
              cell: item => formatSnapshotDate(item.date),
              width: 120,
            },
            {
              id: 'type',
              header: 'Type',
              // ADP enum → formatCode; DMS RO type is null → "—".
              cell: item => item.type ? formatCode(item.type) : '—',
            },
            {
              id: 'outcome',
              header: 'Outcome',
              // ADP enum → formatCode; DMS RO outcome is the raw RO status string.
              // DMS status values (Ready, Delivered, Invoiced) are proper nouns,
              // so formatCode still works (lowercase then capitalise first).
              cell: item => item.outcome ? formatCode(item.outcome) : '—',
            },
            { id: 'details', header: 'Parts and codes', cell: item => recentDetails(item) },
            {
              id: 'source',
              header: 'Source',
              cell: item => RECENT_SOURCE_LABEL[item.source] ?? item.source,
              width: 170,
            },
          ]}
        />
      )}
    </Container>
  );
}

function formatServiceDate(item: any): string {
  const d = item.serviceDate || item.dueDate || item.scheduledDate;
  if (!d) return 'N/A';
  if (typeof d === 'string' && d.includes('T')) return d.slice(0, 10);
  const n = Number(d);
  if (!isNaN(n) && n > 0) return new Date(n > 9999999999 ? n : n * 1000).toLocaleDateString();
  return String(d).slice(0, 10);
}

const ServiceRecallsTab: React.FC<ServiceRecallsTabProps> = ({
  vehicleId,
  vehicle,
  maintenanceAlerts,
  hasMoreMaintenanceAlerts,
  recalls,
  coverageLookup,
  canWrite,
  selectedAlerts,
  onSelectionChange,
  onSchedule,
}) => {
  const [serviceFilter, setServiceFilter] = useState('ACTIVE');
  const [currentPage, setCurrentPage] = useState(1);
  const pageSize = 10;

  // Filter first, then page. The old order (slice then filter) caused "Active"
  // to show fewer rows than exist and the page count to count every status.
  // Spec 2026-09-30-cms-vehicle-detail-ia Task 6.5 (PO addition).
  const filteredAlerts = maintenanceAlerts.filter((a) => {
    if (serviceFilter === 'ALL') return true;
    if (serviceFilter === 'ACTIVE') return !a.status || a.status === 'OPEN' || a.status === 'IN_PROGRESS' || a.status === 'SCHEDULED';
    if (serviceFilter === 'OPEN') return a.status === 'OPEN' || !a.status;
    if (serviceFilter === 'COMPLETED') return a.status === 'COMPLETED';
    if (serviceFilter === 'IN_PROGRESS') return a.status === 'IN_PROGRESS' || a.status === 'SCHEDULED';
    return true;
  });
  const pageItems = filteredAlerts.slice((currentPage - 1) * pageSize, currentPage * pageSize);

  // Changing the filter resets to page 1 so a filter-switch never shows an
  // empty page when fewer filtered rows exist than the current page implies.
  const handleFilterChange = (value: string) => {
    setServiceFilter(value);
    setCurrentPage(1);
  };

  return (
    <SpaceBetween size="l">
      {/* Open service items and recent service first, so the tab opens on what the
          Overview "Open service items" KPI counts (user, 2026-10-27, 7.5 browser check). */}
      <SnapshotOpenItemsSection vehicle={vehicle} />
      <SnapshotRecentServiceSection vehicle={vehicle} />
      <Container data-testid="maintenance-alerts-section">
        <SpaceBetween size="s">
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'nowrap', minHeight: '40px' }}>
            <Header
              variant="h2"
              counter={`(${filteredAlerts.length}${hasMoreMaintenanceAlerts ? '+' : ''} matching)`}
              description="Alerts raised from the vehicle's telemetry, and service history and bookings recorded in CMS (such as bookings made with Schedule service or by the voice agent)"
            >
              Telemetry alerts and CMS service records
            </Header>
            <div style={{ display: 'flex', alignItems: 'center', gap: '8px', flexShrink: 0 }}>
              <Select
                data-testid="service-filter"
                selectedOption={{ value: serviceFilter, label: FILTER_LABELS[serviceFilter] ?? FILTER_LABELS.ACTIVE }}
                onChange={({ detail }) => handleFilterChange(detail.selectedOption.value || 'ACTIVE')}
                options={Object.entries(FILTER_LABELS).map(([value, label]) => ({ value, label }))}
              />
              {canWrite && onSchedule && (
                <Button data-testid="service-schedule-selected" variant="primary" disabled={selectedAlerts.length === 0} onClick={onSchedule}>
                  Schedule ({selectedAlerts.length})
                </Button>
              )}
              <CollectionPreferences
                title="Preferences"
                confirmLabel="Confirm"
                cancelLabel="Cancel"
                preferences={{ pageSize }}
                pageSizePreference={{
                  title: 'Page size',
                  options: [
                    { value: 10, label: '10 items' },
                    { value: 20, label: '20 items' },
                    { value: 50, label: '50 items' },
                  ],
                }}
              />
              <Pagination
                currentPageIndex={currentPage}
                pagesCount={Math.max(1, Math.ceil(filteredAlerts.length / pageSize))}
                onChange={({ detail }) => setCurrentPage(detail.currentPageIndex)}
              />
            </div>
          </div>
          <Table
            data-testid="service-alerts-table"
            loadingText="Loading service records..."
            enableKeyboardNavigation={true}
            selectionType={canWrite && onSchedule ? 'multi' : undefined}
            selectedItems={selectedAlerts}
            onSelectionChange={({ detail }) => onSelectionChange(detail.selectedItems as MaintenanceAlert[])}
            items={pageItems}
            columnDefinitions={[
              {
                id: 'type',
                header: 'Type',
                // Completed (work done), Scheduled (booked) or Alert (open).
                cell: (item: any) => {
                  if (item.status === 'COMPLETED') return <Badge color="green">Completed</Badge>;
                  if (item.status === 'SCHEDULED' || item.status === 'IN_PROGRESS') return <Badge color="blue">Scheduled</Badge>;
                  const isUrgent = item.severity === 'CRITICAL' || item.severity === 'HIGH';
                  return <Badge color={isUrgent ? 'red' : 'blue'}>Alert</Badge>;
                },
                width: 110,
              },
              { id: 'alertType', header: 'Service Type', cell: (item: any) => formatServiceType(item) },
              {
                id: 'severity',
                header: 'Severity',
                cell: (item: any) =>
                  item.status === 'COMPLETED' ? (
                    <Badge color="grey">{item.category || '—'}</Badge>
                  ) : (
                    <Badge color={item.severity === 'HIGH' || item.severity === 'CRITICAL' ? 'red' : item.severity === 'MEDIUM' ? 'blue' : 'grey'}>
                      {item.severity || 'Unknown'}
                    </Badge>
                  ),
                width: 100,
              },
              { id: 'description', header: 'Description', cell: (item: any) => <DescriptionCell item={item} /> },
              {
                id: 'cost',
                header: 'Cost',
                cell: (item: any) => {
                  const cost = item.cost || item.estimatedCost;
                  return cost ? `$${parseFloat(cost).toLocaleString()}` : '—';
                },
                width: 80,
              },
              { id: 'provider', header: 'Provider', cell: (item: any) => item.provider || '—', width: 180 },
              { id: 'date', header: 'Date', cell: (item: any) => formatServiceDate(item), width: 100 },
              {
                id: 'status',
                header: 'Status',
                cell: (item: any) => (
                  <StatusIndicator
                    type={
                      item.status === 'COMPLETED' ? 'success'
                        : item.status === 'IN_PROGRESS' || item.status === 'SCHEDULED' ? 'in-progress'
                          : item.status === 'OPEN' ? 'warning' : 'pending'
                    }
                  >
                    {item.status || 'Pending'}
                  </StatusIndicator>
                ),
                width: 110,
              },
            ]}
            variant="full-page"
            stickyHeader={true}
            empty={
              <Box textAlign="center" color="inherit">
                <Box variant="strong" textAlign="center" color="inherit">No matching records</Box>
                <Box variant="p" padding={{ bottom: 's' }} color="inherit">
                  No telemetry alerts, CMS service history or CMS bookings match this filter.
                </Box>
              </Box>
            }
          />
        </SpaceBetween>
      </Container>
      <RecallStatus recalls={recalls} />
      <GroundingHistorySection grounding={recalls.grounding} />
      <RepairOrdersSection vehicleId={vehicleId} />
      <WarrantySection coverage={coverageLookup} />
    </SpaceBetween>
  );
};

export default ServiceRecallsTab;
