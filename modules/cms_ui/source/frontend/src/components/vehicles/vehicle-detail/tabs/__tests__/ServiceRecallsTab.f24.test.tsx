// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// RED-PHASE TESTS — Fix Group 24 (F24.2) — Fix cycle 2
// Spec 2026-10-22-vehicle-data-consistency,
//   decisions.md 2026-10-26 ~19:55Z (contract)
//   decisions.md 2026-10-26 ~22:25Z (fix-round decisions: labels, shape, S1/S7/S8).
// Issue: issues/2026-10-26-vehicle-page-history-values-gaps/report.md
//
// Contract:
//   Service & Recalls tab lists values.service.openItems (status, task, due date
//   or miles) and values.service.recent (date, type, outcome, source label).
//   Shows "showing N of M" only when cut (openItemsTotal > openItems.length).
//   Formats task codes, ADP type/outcome enums, and FI statuses for display.
//   Uses formatSnapshotDate (M/D/YYYY UTC) for all dates on this tab.
//   Still shows CMS maintenance alerts table and dealer repair-order table.
//   Never prints "generated" or "ADP". Source labels from the contract only.

import React from 'react';
import { render, screen, waitFor, within } from '@testing-library/react';
import type { VehicleMetadata } from '../../vehicleDetailTypes';
import type { MaintenanceAlert } from '../../vehicleDetailTypes';

const authFetch = vi.fn();
vi.mock('../../../../../utils/authFetch', () => ({
  authFetch: (...a: unknown[]) => authFetch(...a),
}));
vi.mock('../../../../../config/api', () => ({
  getApiEndpoint: () => 'https://api.example.com/',
  getRuntimeConfig: () => ({
    apiEndpoint: 'https://api.example.com/',
    dmsUiOrigin: 'https://dms.example.com',
  }),
}));
beforeEach(() => {
  authFetch.mockReset();
  authFetch.mockResolvedValue({
    ok: true,
    json: () =>
      Promise.resolve({
        serviceRecords: [],
        dataSource: 'live',
        cacheOnlyCount: 0,
      }),
  });
});

import ServiceRecallsTab, { type ServiceRecallsTabProps } from '../ServiceRecallsTab';
import { formatMiles } from '../../../../../utils/units';

// ── Contract fixtures (decisions.md 2026-10-26 ~19:55Z and ~22:25Z) ─────────
// Shapes exactly as the backend sends them: plan tasks are task codes,
// FI queue tasks are already labels, FI statuses are raw enums, ADP
// type/outcome are raw enums, DMS RO has type=null and outcome=RO status.

/** Open items from the snapshot: an overdue plan row, a due plan row, one FI queue row. */
const OPEN_ITEMS = [
  {
    source: 'maintenance_plan' as const,
    task: 'OIL_CHANGE',        // raw task code — formatted to "Oil change" on page
    status: 'overdue',
    dueDate: '2026-10-01',
    dueMiles: 35000,
    lastDone: '2026-04-15',
  },
  {
    source: 'maintenance_plan' as const,
    task: 'BRAKE_INSPECTION',  // plan row in the `due` group (review cycle 2 W)
    status: 'due',
    dueDate: '2026-11-20',
    dueMiles: null,
    lastDone: null,
  },
  {
    source: 'fi_queue' as const,
    task: 'Fleet service booking', // derive already maps action_kind to a label
    status: 'auto_approved',       // raw FI status — formatted to "Auto approved" on page
    dueDate: null,                 // FI queue items have no due date
    dueMiles: null,
    lastDone: null,
  },
];

/** Recent completed service records from the snapshot. */
const RECENT_ITEMS = [
  {
    source: 'service_record' as const,
    date: '2026-09-15',
    type: 'scheduled_maintenance', // raw ADP enum — formatted to "Scheduled maintenance"
    outcome: 'resolved',           // raw ADP enum — formatted to "Resolved"
    parts: ['Oil Filter', 'Engine Oil'],
    codes: ['P0420'],              // review cycle 3 W3: codes on the service-record row
    id: 'SR-001',
  },
  {
    source: 'dealer_repair_order' as const,
    date: '2026-08-20',
    type: null,           // DMS ROs always null type
    outcome: 'Delivered', // DMS RO status; one of Ready, Delivered, Invoiced
    parts: null,
    codes: null,
    id: 'RO-567',
  },
  {
    source: 'cms_service' as const,
    date: '2026-07-10',
    type: 'routine_check',
    outcome: null,
    parts: null,
    codes: null,
    id: null,
  },
];

const VEHICLE_WITH_SERVICE: VehicleMetadata = {
  vin: 'VIN-SVC',
  fuelType: 'bev',
  snapshotStatus: 'ok',
  values: {
    odometer: { value: 24500, asOf: '2026-10-25', basis: 'history' },
    batteryCharge: { value: 75, asOf: '2026-10-25', basis: 'history' },
    batteryHealth: { value: 91, asOf: '2026-10-25', basis: 'history' },
    batteryAge: { value: 365, asOf: '2026-10-25', basis: 'history' },
    service: {
      open: 3,
      completed: 36,
      openAsOf: '2026-10-25',
      openItems: OPEN_ITEMS,
      openItemsTotal: 3,
      recent: RECENT_ITEMS,
    },
    tires: { asOf: '2026-10-25', basis: 'history', positions: {} },
  },
} as unknown as VehicleMetadata;

/** The Cloudscape badge colour (from its `badge-color-<name>` class) of a badge's text. */
function badgeColor(el: HTMLElement): string | undefined {
  const badge = el.closest('[class*="badge-color-"]');
  return badge?.className.match(/badge-color-([a-z-]+?)_/)?.[1];
}

/** Text of the cell in body row `row` under the column headed `header`. */
function cellText(section: HTMLElement, row: number, header: string): string {
  const headers = Array.from(section.querySelectorAll('thead th')).map(th => th.textContent?.trim());
  const col = headers.indexOf(header);
  if (col < 0) throw new Error(`no column "${header}" in ${JSON.stringify(headers)}`);
  const cells = section.querySelectorAll('tbody tr')[row].querySelectorAll('td');
  return (cells[col].textContent ?? '').trim();
}

function props(extra: Partial<ServiceRecallsTabProps> = {}): ServiceRecallsTabProps {
  return {
    vehicleId: 'VIN-SVC',
    vehicle: VEHICLE_WITH_SERVICE,
    maintenanceAlerts: [],
    hasMoreMaintenanceAlerts: false,
    recalls: { known: false },
    canWrite: false,
    selectedAlerts: [],
    onSelectionChange: vi.fn(),
    ...extra,
  };
}

// ── Open items list ──────────────────────────────────────────────────────────

describe('snapshot open items in Service & Recalls tab', () => {
  it('C1: renders the open items section heading', () => {
    // Mutation: remove the section → heading absent → fails ✓
    render(<ServiceRecallsTab {...props()} />);
    expect(screen.getByTestId('snapshot-open-items')).toBeInTheDocument();
  });

  it('C2: formats task codes for display (OIL_CHANGE → "Oil change")', () => {
    // Mutation: show raw task code → "OIL_CHANGE" present, "Oil change" absent → fails ✓
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('snapshot-open-items');
    expect(section.textContent).toContain('Oil change');
    expect(section.textContent).not.toContain('OIL_CHANGE');
    // FI queue task is already a label — shown as-is
    expect(section.textContent).toContain('Fleet service booking');
  });

  it('C3: status badges: overdue red, due blue, FI status formatted and grey', () => {
    // Review cycle 2 W: mutants FM1 (FI badge blue) and FM2 (every plan badge red)
    // fail here. Each badge is found by its exact text, so "due" can't match "overdue".
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('snapshot-open-items');
    expect(badgeColor(within(section).getByText('overdue', { exact: true }))).toBe('red');
    expect(badgeColor(within(section).getByText('due', { exact: true }))).toBe('blue');
    expect(badgeColor(within(section).getByText('Auto approved', { exact: true }))).toBe('grey');
    expect(section.textContent).not.toContain('auto_approved');
  });

  it('C3b: Last done in M/D/YYYY UTC; "—" when there is none', () => {
    // Review cycle 2 W: mutant FM3 (Last done shows the raw date) fails here.
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('snapshot-open-items');
    expect(cellText(section, 0, 'Last done')).toBe('4/15/2026');
    expect(cellText(section, 1, 'Last done')).toBe('—');
    expect(cellText(section, 1, 'Task')).toBe('Brake inspection');
    expect(cellText(section, 1, 'Due date')).toBe('11/20/2026');
  });

  it('C3c: Due at shows the due miles; "—" when there are none', () => {
    // Review cycle 3 W3: mutant FN4 (Due at always "—") fails here. Mileage-basis
    // plan tasks have no due date, so Due at is their only due indicator.
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('snapshot-open-items');
    expect(cellText(section, 0, 'Due at')).toBe(formatMiles(35000));
    expect(cellText(section, 0, 'Due at')).toContain('35,000');
    expect(cellText(section, 1, 'Due at')).toBe('—');
  });

  it('C4: shows the due date in M/D/YYYY UTC format (S8)', () => {
    // Mutation: show raw YYYY-MM-DD → "2026-10-01" present, "10/1/2026" absent → fails ✓
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('snapshot-open-items');
    // 2026-10-01 → 10/1/2026 in en-US UTC
    expect(section.textContent).toContain('10/1/2026');
    expect(section.textContent).not.toContain('2026-10-01');
  });

  it('C5: counter absent when openItemsTotal == openItems.length (not cut — S1)', () => {
    // Mutation: always show counter → "showing 3 of 3" present → fails ✓
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('snapshot-open-items');
    // total (3) == list length (3) → no "showing N of M"
    expect(section.textContent).not.toContain('showing 3 of 3');
    expect(section.textContent).not.toMatch(/showing \d+ of \d+/);
  });

  it('C6: shows "showing N of M" when total > list length (cut case)', () => {
    // Mutation: never show counter → "of 5" not found → fails ✓
    const v: VehicleMetadata = {
      ...VEHICLE_WITH_SERVICE,
      values: {
        ...VEHICLE_WITH_SERVICE.values!,
        service: {
          ...(VEHICLE_WITH_SERVICE.values!.service as any),
          openItemsTotal: 5, // total is 5, but only 3 items in the list
        },
      },
    } as unknown as VehicleMetadata;
    render(<ServiceRecallsTab {...props({ vehicle: v })} />);
    const section = screen.getByTestId('snapshot-open-items');
    expect(section.textContent).toContain('showing 3 of 5');
  });

  it('C7: null openItems → snapshot open items section absent', () => {
    // Mutation: show section even when openItems is null → present → fails ✓
    const v: VehicleMetadata = {
      ...VEHICLE_WITH_SERVICE,
      values: {
        ...VEHICLE_WITH_SERVICE.values!,
        service: {
          ...(VEHICLE_WITH_SERVICE.values!.service as any),
          openItems: null,
          openItemsTotal: null,
        },
      },
    } as unknown as VehicleMetadata;
    render(<ServiceRecallsTab {...props({ vehicle: v })} />);
    expect(screen.queryByTestId('snapshot-open-items')).toBeNull();
  });

  it('C8: no "ADP" or "generated" in the section', () => {
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('snapshot-open-items');
    expect(section.textContent).not.toMatch(/\bADP\b/);
    expect(section.textContent).not.toMatch(/generated/i);
  });
});

// ── Recent completed service list ────────────────────────────────────────────

describe('snapshot recent completed service in Service & Recalls tab', () => {
  it('D1: renders the recent service section', () => {
    // Mutation: remove the section → absent → fails ✓
    render(<ServiceRecallsTab {...props()} />);
    expect(screen.getByTestId('snapshot-recent-service')).toBeInTheDocument();
  });

  it('D2: lists the date for each recent item in M/D/YYYY UTC format (S8)', () => {
    // Mutation: show raw YYYY-MM-DD → "9/15/2026" absent → fails ✓
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('snapshot-recent-service');
    // 2026-09-15 → 9/15/2026 in en-US UTC
    expect(section.textContent).toContain('9/15/2026');
    expect(section.textContent).not.toContain('2026-09-15');
  });

  it('D3: formats ADP type enum for display (scheduled_maintenance → "Scheduled maintenance")', () => {
    // Mutation: show raw enum → "scheduled_maintenance" present → fails ✓
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('snapshot-recent-service');
    expect(section.textContent).toContain('Scheduled maintenance');
    expect(section.textContent).not.toContain('scheduled_maintenance');
    // CMS service has type 'routine_check' → "Routine check"
    expect(section.textContent).toContain('Routine check');
  });

  it('D3b: DMS RO shows "—" under Type and the RO status under Outcome', () => {
    // Review cycle 2 W: mutant FM4 (RO status under Type as well) fails here.
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('snapshot-recent-service');
    // Row 1 is the DMS RO, row 0 the ADP service record.
    expect(cellText(section, 1, 'Source')).toBe('Dealer repair order');
    expect(cellText(section, 1, 'Type')).toBe('—');
    expect(cellText(section, 1, 'Outcome')).toBe('Delivered');
    expect(cellText(section, 0, 'Type')).toBe('Scheduled maintenance');
    expect(cellText(section, 0, 'Outcome')).toBe('Resolved');
  });

  it('D4: source labels are human-readable ("Service record", "Dealer repair order", "CMS service")', () => {
    // Mutation: show raw source key → "service_record" appears → fails on label check ✓
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('snapshot-recent-service');
    const hasSomeLabel =
      section.textContent!.match(/Service record|Dealer repair order|CMS service/i);
    expect(hasSomeLabel).not.toBeNull();
  });

  it('D5: null recent → snapshot recent section absent', () => {
    // Mutation: show section even when recent is null → present → fails ✓
    const v: VehicleMetadata = {
      ...VEHICLE_WITH_SERVICE,
      values: {
        ...VEHICLE_WITH_SERVICE.values!,
        service: {
          ...(VEHICLE_WITH_SERVICE.values!.service as any),
          recent: null,
        },
      },
    } as unknown as VehicleMetadata;
    render(<ServiceRecallsTab {...props({ vehicle: v })} />);
    expect(screen.queryByTestId('snapshot-recent-service')).toBeNull();
  });

  it('D7: each recent record shows its parts and codes', () => {
    // Review cycle 3 W3: mutant FN2 (`recentDetails` drops codes) fails here; so does
    // dropping parts or the column.
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('snapshot-recent-service');
    expect(cellText(section, 0, 'Parts and codes')).toBe('Oil Filter, Engine Oil, P0420');
    // DMS RO has no parts or codes: "—"
    expect(cellText(section, 1, 'Parts and codes')).toBe('—');
  });

  it('D6: no "ADP" or "generated" in the recent section', () => {
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('snapshot-recent-service');
    expect(section.textContent).not.toMatch(/\bADP\b/);
    expect(section.textContent).not.toMatch(/generated/i);
  });
});

// ── One story on the tab (user, 2026-10-27, 7.5 browser check) ─────────────────

describe('Service & Recalls tab opens on the open items', () => {
  /** The tab's h2 section titles in page order (counters stripped). */
  function sectionTitles(): string[] {
    return Array.from(document.querySelectorAll('h2')).map(h => {
      const counter = h.querySelector('[class*="counter"]')?.textContent ?? '';
      return (h.textContent ?? '').replace(counter, '').trim();
    });
  }

  it('G1: Open service items and Recent service come first, then the telemetry/CMS records table, then Recalls', () => {
    // Mutation: put the snapshot sections back below Recalls -> order differs -> fails.
    render(<ServiceRecallsTab {...props()} />);
    const titles = sectionTitles();
    expect(titles.slice(0, 3)).toEqual(['Open service items', 'Recent service', 'Telemetry alerts and CMS service records']);
    expect(titles.indexOf('Recalls')).toBeGreaterThan(titles.indexOf('Telemetry alerts and CMS service records'));
  });

  it('G2: the table title and description name all three kinds of row it lists (user, N11 W2)', () => {
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('maintenance-alerts-section');
    expect(within(section).getByRole('heading', { level: 2 }).textContent).toMatch(/^Telemetry alerts and CMS service records/);
    expect(section.textContent).toContain(
      "Alerts raised from the vehicle's telemetry, and service history and bookings recorded in CMS (such as bookings made with Schedule service or by the voice agent)",
    );
    expect(sectionTitles()).not.toContain('Service');
    expect(sectionTitles()).not.toContain('Maintenance alerts');
  });

  it('G2b: a CMS booking (service history, SCHEDULED) is a row in that table', () => {
    // Review cycle 1 W2: the table holds CMS service-history rows too, so the copy must say so.
    // Shape main_api sends for a CMS service-history row (review cycle 2 S3): a voice-agent
    // booking written by AVX api-book (status scheduled, serviceType VSA_NATIVE_BOOKING).
    const booking = {
      alertId: 'svc-1', vehicleId: 'VIN-SVC', _recordType: 'SERVICE_HISTORY', serviceType: 'BRAKE_INSPECTION',
      status: 'SCHEDULED', provider: 'Voice assistant', serviceDate: '2026-10-30',
    } as unknown as MaintenanceAlert;
    render(<ServiceRecallsTab {...props({ maintenanceAlerts: [booking] })} />);
    const section = screen.getByTestId('maintenance-alerts-section');
    expect(section.querySelectorAll('tbody tr')).toHaveLength(1);
    expect(section.textContent).toContain('Brake Inspection');
    expect(section.textContent).not.toContain('No matching records');
  });

  it('G3: the empty table says nothing matches the filter, not that nothing is due', () => {
    // The user read "No maintenance alerts recorded for this vehicle" as "nothing is due"
    // while two open items were listed further down (7.5); N11 W2 wording.
    render(<ServiceRecallsTab {...props()} />);
    const section = screen.getByTestId('maintenance-alerts-section');
    expect(section.textContent).toContain('No matching records');
    expect(section.textContent).toContain('No telemetry alerts, CMS service history or CMS bookings match this filter.');
    expect(section.textContent).not.toMatch(/No maintenance alerts recorded/);
    expect(section.textContent).not.toMatch(/telemetry only/);
  });
});

// ── CMS maintenance alerts table still appears ───────────────────────────────

describe('CMS maintenance alerts still present alongside snapshot lists', () => {
  const alert: MaintenanceAlert = {
    alertId: 'a1',
    vehicleId: 'VIN-SVC',
    alertType: 'BRAKE_PAD_WEAR',
    severity: 'HIGH',
    description: 'Brake pads worn',
    status: 'OPEN',
  };

  it('E1: CMS maintenance alerts table still renders when snapshot openItems is present', async () => {
    render(<ServiceRecallsTab {...props({ maintenanceAlerts: [alert] })} />);
    expect(screen.getByTestId('service-alerts-table')).toBeInTheDocument();
    expect(screen.getByText('Brake Pad Wear')).toBeInTheDocument();
  });
});
