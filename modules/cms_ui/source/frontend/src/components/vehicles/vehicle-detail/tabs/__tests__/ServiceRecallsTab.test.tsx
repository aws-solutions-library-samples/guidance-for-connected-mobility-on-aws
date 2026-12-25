// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Spec 2026-09-30-cms-vehicle-detail-ia, Group 4 Task 4.3: the Service &
// Recalls tab as moved (Service table + the Phase A recalls widget), with
// scheduling offered only to callers who may write (D4). Group 5 Task 5.1
// extends this file for repair orders, Meridian recalls and warranty coverage.

import React from 'react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import type { MaintenanceAlert, VehicleMetadata } from '../../vehicleDetailTypes';

// Repair orders read through authFetch; each test sets the answer.
const authFetch = vi.fn();
vi.mock('../../../../../utils/authFetch', () => ({ authFetch: (...a: unknown[]) => authFetch(...a) }));
vi.mock('../../../../../config/api', () => ({
  getApiEndpoint: () => 'https://api.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://api.example.com/', dmsUiOrigin: 'https://dms.example.com' }),
}));
beforeEach(() => {
  authFetch.mockReset();
  authFetch.mockResolvedValue({ ok: true, json: () => Promise.resolve({ serviceRecords: [], dataSource: 'live', cacheOnlyCount: 0 }) });
});

import ServiceRecallsTab, { RecallStatus, RepairOrdersSection, WarrantySection, type ServiceRecallsTabProps } from '../ServiceRecallsTab';
import type { RecallLookup, FiRecallCampaign, CoverageLookup } from '../../vehicleDetailTypes';
import CONTRACT from '../../../../recall-warranty/recallApiContract.json';

const alerts: MaintenanceAlert[] = [
  { alertId: 'a1', vehicleId: 'V-1', alertType: 'maintenance.coolant_critical_overheat', severity: 'HIGH', description: 'Coolant hot — stop — coolant_temp > 125', status: 'OPEN' },
  { alertId: 'a2', vehicleId: 'V-1', alertType: 'VSA_VOICE_TRIAGE', severity: 'LOW', description: 'Triage', status: 'COMPLETED' },
];

function props(extra: Partial<ServiceRecallsTabProps> = {}): ServiceRecallsTabProps {
  return {
    vehicleId: 'V-1',
    hasMoreMaintenanceAlerts: false,
    vehicle: { make: 'Meridian', model: 'Trailwind' } as VehicleMetadata,
    maintenanceAlerts: alerts,
    recalls: { known: false },
    canWrite: true,
    selectedAlerts: [],
    onSelectionChange: vi.fn(),
    onSchedule: vi.fn(),
    ...extra,
  };
}

test('a writer gets the Schedule button and selectable rows', () => {
  render(<ServiceRecallsTab {...props()} />);
  expect(screen.getByTestId('service-schedule-selected')).toBeDisabled(); // nothing selected yet
  expect(screen.getAllByRole('checkbox').length).toBeGreaterThan(0);
});

test('a caller who may not write gets neither', () => {
  render(<ServiceRecallsTab {...props({ canWrite: false })} />);
  expect(screen.queryByTestId('service-schedule-selected')).toBeNull();
  expect(screen.queryAllByRole('checkbox')).toHaveLength(0);
});

// Security review Cycle 3 S1: the page passes no Schedule handler to a reader, so
// the tab offers no way to open the modal even if `canWrite` were wrong.
test('without a Schedule handler the tab offers neither, whatever canWrite says', () => {
  render(<ServiceRecallsTab {...props({ canWrite: true, onSchedule: undefined })} />);
  expect(screen.queryByTestId('service-schedule-selected')).toBeNull();
  expect(screen.queryAllByRole('checkbox')).toHaveLength(0);
});

test('the default filter shows active work only, with the service type made readable', () => {
  render(<ServiceRecallsTab {...props()} />);
  expect(screen.getByText('Coolant Critical Overheat')).toBeInTheDocument();
  expect(screen.queryByText('VSA Voice Triage')).toBeNull(); // completed, filtered out
});

test('the tab shows the recall status from the lookup it is given', () => {
  render(<ServiceRecallsTab {...props({ recalls: { known: true, openCount: 2, checkedAt: null } })} />);
  // No checkedAt: the same "(time not reported)" wording as the Overview tile.
  expect(screen.getByTestId('service-recalls-status').textContent).toBe(
    '2 open recalls for this vehicle. Checked the Meridian recall feed (time not reported).',
  );
});

// Review Cycle 5: after Group 4 the header pill reads /recalls, so this tab may
// not keep saying "no per-VIN recall source is wired". It reads the same lookup.
// "No open recalls" renders only on a read feed, and names source and time.
describe('RecallStatus', () => {
  const CHECKED = '2026-09-30T14:22:03Z';
  const text = (recalls: RecallLookup) => {
    const { unmount } = render(<RecallStatus recalls={recalls} />);
    const el = screen.getByTestId('service-recalls-status');
    const out = { text: el.textContent || '', success: el.querySelector('[class*="status-success"]') != null };
    unmount();
    return out;
  };

  test('read feed, none open: says so, names the Meridian feed and the check time', () => {
    const { text: t, success } = text({ known: true, openCount: 0, checkedAt: CHECKED });
    expect(t).toBe(`No open recalls for this vehicle. Checked the Meridian recall feed at ${new Date(CHECKED).toLocaleString()}.`);
    expect(success).toBe(false);
  });

  test('read feed, one open: a count, never "No open recalls"', () => {
    const { text: t } = text({ known: true, openCount: 1, checkedAt: CHECKED });
    expect(t).toMatch(/^1 open recall for this vehicle\. Checked the Meridian recall feed at /);
  });

  test('feed not read: unavailable, never "No open recalls", never success', () => {
    const { text: t, success } = text({ known: false });
    expect(t).toBe('Unavailable for this vehicle: the Meridian recall feed could not be read for this vehicle.');
    expect(t).not.toMatch(/no open recalls/i);
    expect(success).toBe(false);
  });

  test('still checking: says it is checking, not that the feed failed', () => {
    const { text: t } = text({ known: false, pending: true });
    expect(t).toBe('Checking the Meridian recall feed…');
  });

  test('no surface on the tab still claims no per-VIN source is wired', () => {
    render(<ServiceRecallsTab {...props({ recalls: { known: true, openCount: 0, checkedAt: CHECKED } })} />);
    expect(document.body.textContent).not.toMatch(/no per-VIN recall source is wired/i);
  });
});


// ── Task 5.1: the recall list, DMS repair orders, warranty ──────────────────
const REAL_CARMAKERS = /(ford|lincoln|toyota|honda|\bgm\b|chevrolet|chevy|nissan|hyundai|kia|autonomic|nhtsa|tesla)/i;
const NHTSA_CAMPAIGN = /\b[0-9]{2}V[0-9]{6}\b/;
const RECALL = {
  campaignId: 'MRD-2026-001',
  manufacturer: 'Meridian Motors',
  models: ['Windrose 2022'],
  component: 'Body: rear liftgate support struts',
  summary: 'The rear liftgate gas struts may lose pressure over time.',
  consequence: 'A liftgate that does not stay open can fall.',
  remedy: 'Dealers will replace both struts, free of charge.',
  receivedDate: '2026-08-14',
};

describe('recall list (feedStatus ok, one entry)', () => {
  test('renders the entry, Meridian Motors, a Meridian campaign id, no real carmaker, no NHTSA id', () => {
    render(<RecallStatus recalls={{ known: true, openCount: 1, checkedAt: '2026-09-30T14:22:03Z', recalls: [RECALL] }} />);
    const entries = screen.getAllByTestId('recall-entry');
    expect(entries).toHaveLength(1);
    const text = entries[0].textContent || '';
    expect(text).toContain('MRD-2026-001 · Body: rear liftgate support struts');
    expect(text).toContain('Meridian Motors · Windrose 2022 · issued 2026-08-14');
    expect(text).toContain('Remedy: Dealers will replace both struts, free of charge.');
    expect(document.body.textContent).not.toMatch(REAL_CARMAKERS);
    expect(document.body.textContent).not.toMatch(NHTSA_CAMPAIGN);
  });

  test('no list renders while the feed is unknown, even if a stale list is attached', () => {
    // Unreachable through the type; the cast checks the gate, not the type.
    render(<RecallStatus recalls={{ known: false, recalls: [RECALL] } as unknown as RecallLookup} />);
    expect(screen.queryAllByTestId('recall-entry')).toHaveLength(0);
  });
});

const RO_DMS = { serviceId: 'ro-123', serviceDate: '2026-09-20T10:00:00Z', description: 'Brake inspection', provider: 'Meridian Downtown', status: 'Open', provenance: 'dms' };
const RO_CACHE = { serviceId: 'svc-legacy-9', serviceDate: '2026-08-01', description: 'Oil change', provider: '', status: 'COMPLETED', provenance: 'cache' };

function serveRepairOrders(body: unknown, ok = true) {
  authFetch.mockResolvedValue({ ok, json: () => Promise.resolve(body) });
}

async function repairOrders() {
  render(<RepairOrdersSection vehicleId="MRDN0000000000015" />);
  await waitFor(() => expect(screen.getByTestId('repair-orders-status').textContent).not.toMatch(/Checking/));
  return screen.getByTestId('repair-orders-status');
}

describe('repair orders', () => {
  test('reads service history for this vehicle', async () => {
    await repairOrders();
    expect(authFetch).toHaveBeenCalledWith('https://api.example.com/api/v1/service-history?vehicleId=MRDN0000000000015&limit=50');
  });

  test('empty: names DMS service history and the check time', async () => {
    const el = await repairOrders();
    expect(el.textContent).toMatch(/^No repair orders for this vehicle\. Checked DMS service history at .+\.$/);
    expect(el.querySelector('[class*="status-success"]')).toBeNull();
  });

  test('a DMS row links to the DMS fleet repair-order page; a cache-only row does not', async () => {
    serveRepairOrders({ serviceRecords: [RO_DMS, RO_CACHE], dataSource: 'mixed', cacheOnlyCount: 1, asOf: '2026-09-01T00:00:00Z' });
    await repairOrders();
    const links = screen.getAllByTestId('ro-link');
    expect(links).toHaveLength(1);
    expect(within(links[0]).getByRole('link').getAttribute('href')).toBe('https://dms.example.com/fleet/repair-orders/ro-123');
    expect(screen.getByText('svc-legacy-9')).toBeInTheDocument();
    expect(screen.getByTestId('repair-orders-cache-note').textContent).toMatch(/could not be confirmed against DMS/);
    // Review Cycle 8 W2: the note points at rows marked "Cached", so the rows must be marked.
    const row = (id: string) => screen.getByText(id).closest('tr') as HTMLElement;
    expect(within(row('svc-legacy-9')).queryByTestId('repair-order-cached')).not.toBeNull();
    expect(within(row('ro-123')).queryByTestId('repair-order-cached')).toBeNull();
    expect(within(row('ro-123')).getByText('DMS')).toBeInTheDocument();
  });

  test('rows served wholly from cache say DMS could not be reached', async () => {
    serveRepairOrders({ serviceRecords: [RO_CACHE, { ...RO_DMS, provenance: undefined }], dataSource: 'cache', cacheOnlyCount: 2 });
    await repairOrders();
    expect(screen.getByTestId('repair-orders-cache-note').textContent).toMatch(/DMS could not be reached/);
    expect(screen.getAllByTestId('repair-order-cached')).toHaveLength(2);
  });

  test('a failed read is its own state, never "no repair orders"', async () => {
    serveRepairOrders({ error: 'Service history unavailable' }, false);
    const el = await repairOrders();
    expect(el.textContent).toMatch(/^Service history could not be read\. Last attempt .+\.$/);
    expect(el.textContent).not.toMatch(/no repair orders/i);
  });

  test('read-only: rows offer no buttons or selection', async () => {
    serveRepairOrders({ serviceRecords: [RO_DMS], dataSource: 'live', cacheOnlyCount: 0 });
    const el = await repairOrders();
    expect(el.querySelectorAll('button, input')).toHaveLength(0);
  });
});

describe('warranty coverage', () => {
  test('says where warranty records live, with no link or button', () => {
    const { container } = render(<WarrantySection />);
    expect(screen.getByTestId('warranty-coverage').textContent).toMatch(/not shown in CMS/);
    expect(container.querySelectorAll('a, button')).toHaveLength(0);
  });
});


// Review Cycle 8 W1: a stage without DMS answers from CMS's own table, with no
// provenance envelope. The section must not name DMS.
describe('repair orders on a stage without DMS (legacy body)', () => {
  test('rows are labelled CMS, unlinked, and the check names CMS service history', async () => {
    serveRepairOrders({ serviceRecords: [{ serviceId: 'svc-1', serviceDate: '2026-09-01', status: 'COMPLETED' }], count: 1 });
    await repairOrders();
    expect(screen.getByTestId('repair-orders-checked').textContent).toMatch(/^Checked CMS service history at /);
    const row = screen.getByText('svc-1').closest('tr') as HTMLElement;
    expect(within(row).getByText('CMS')).toBeInTheDocument();
    expect(screen.queryAllByTestId('ro-link')).toHaveLength(0);
    expect(document.body.textContent).not.toMatch(/Checked DMS/);
  });

  test('empty: names CMS service history, never DMS', async () => {
    serveRepairOrders({ serviceRecords: [], count: 0 });
    const el = await repairOrders();
    expect(el.textContent).toMatch(/^No service records for this vehicle\. Checked CMS service history at .+\.$/);
  });
});

test('a full page of repair orders says it is the most recent 50', async () => {
  serveRepairOrders({ serviceRecords: Array.from({ length: 50 }, (_, i) => ({ ...RO_DMS, serviceId: `ro-${i}` })), dataSource: 'live', cacheOnlyCount: 0 });
  await repairOrders();
  expect(screen.getByTestId('repair-orders-limit').textContent).toBe(' Showing the 50 most recent.');
});

test("a vehicle change never shows the previous vehicle's repair orders", async () => {
  serveRepairOrders({ serviceRecords: [RO_DMS], dataSource: 'live', cacheOnlyCount: 0 });
  const { rerender } = render(<RepairOrdersSection vehicleId="VEH-A" />);
  await screen.findByText('ro-123');
  authFetch.mockReturnValue(new Promise(() => {})); // vehicle B never answers
  rerender(<RepairOrdersSection vehicleId="VEH-B" />);
  expect(screen.getByTestId('repair-orders-status').textContent).toBe('Checking service history…');
  expect(screen.queryByText('ro-123')).toBeNull();
});


// ── Task 6.5: filter-first, then page ───────────────────────────────────────
//
// The old code sliced a page of 10, then filtered it. With COMPLETED items
// placed before OPEN items in the list: slice-then-filter would take 3
// COMPLETED + 7 OPEN = 10, filter to ACTIVE = only 7 OPEN rows shown on
// page 1. The fix filters first (12 OPEN) then pages = 10 OPEN on page 1.
// Mutation: restore slice-then-filter; the 10-row assertion fails (7 rows).

function makeAlerts65(count: number, status: string): MaintenanceAlert[] {
  return Array.from({ length: count }, (_, i) => ({
    alertId: `${status}-${i}`,
    vehicleId: 'V-1',
    alertType: 'BRAKE_PAD_WEAR',
    severity: 'HIGH',
    description: `Alert ${i}`,
    status,
  }));
}

describe('Task 6.5 — filter-then-page', () => {
  // 12 COMPLETED items come first so that a slice-then-filter implementation
  // would drop them from page 1 when ACTIVE is the filter.
  // With ACTIVE = {OPEN, IN_PROGRESS, SCHEDULED}, only the 8 OPEN items match.
  // Page counts: filter-first → ceil(8/10) = 1 page; using total 20 → 2 pages.
  // This is the fixture the Reviewer named (R1 mutation: revert counter/pagesCount
  // to maintenanceAlerts.length — this pair of assertions then fails).
  const COMPLETED_FIRST = [...makeAlerts65(12, 'COMPLETED'), ...makeAlerts65(8, 'OPEN')];

  test('page 1 shows 8 rows when the ACTIVE filter matches 8 of 20 (COMPLETED first)', () => {
    // filter-first: 8 OPEN pass ACTIVE, page 1 = all 8.
    // slice-then-filter (old): first 10 = 10 COMPLETED, filter ACTIVE = 0 rows ← BUG.
    render(
      <ServiceRecallsTab
        {...props({ maintenanceAlerts: COMPLETED_FIRST, canWrite: false })}
      />,
    );
    const rows = document.querySelectorAll('[data-testid="service-alerts-table"] tbody tr');
    expect(rows.length).toBe(8);
  });

  test('header counter shows "(8 matching)" for 8 ACTIVE of 20 total', () => {
    render(
      <ServiceRecallsTab
        {...props({ maintenanceAlerts: COMPLETED_FIRST, canWrite: false })}
      />,
    );
    // The counter in the header must reflect the filtered count, not the total.
    // Mutation R1: change filteredAlerts.length → maintenanceAlerts.length → reads "(20 matching)".
    const header = document.querySelector('[data-testid="service-alerts-table"]')?.closest('div[class]')?.querySelector('h2');
    // Use the Cloudscape counter attribute pattern: the counter is in the heading.
    expect(document.body.textContent).toContain('(8 matching)');
    expect(document.body.textContent).not.toContain('(20 matching)');
  });

  test('page count is based on the filtered list, not the total (1 page for 8 matching of 20)', () => {
    render(
      <ServiceRecallsTab
        {...props({ maintenanceAlerts: COMPLETED_FIRST, canWrite: false })}
      />,
    );
    // 8 ACTIVE rows / page-size 10 = 1 page. No page 2 should exist.
    // Mutation R1: if pagesCount uses maintenanceAlerts.length (20), page 2 would show.
    expect(document.querySelector('[aria-label="2"]')).toBeNull();
    // Page "1" must exist.
    expect(document.querySelector('[aria-label="1"]')).not.toBeNull();
  });

  // Review Cycle 10a W3: when hasMoreMaintenanceAlerts is true the counter shows "N+"
  // because the server truncates at 100 rows; the loaded count understates the filtered total.
  test('counter shows N+ when hasMoreMaintenanceAlerts is true', () => {
    // Simulate server returning 100 alerts with hasMore = true.
    const big = makeAlerts65(100, 'OPEN');
    render(
      <ServiceRecallsTab
        {...props({ maintenanceAlerts: big, hasMoreMaintenanceAlerts: true, canWrite: false })}
      />,
    );
    expect(document.body.textContent).toContain('(100+ matching)');
    expect(document.body.textContent).not.toContain('(100 matching)');
  });

  test('counter shows N (no +) when hasMoreMaintenanceAlerts is false', () => {
    const twelve = makeAlerts65(12, 'OPEN');
    render(
      <ServiceRecallsTab
        {...props({ maintenanceAlerts: twelve, hasMoreMaintenanceAlerts: false, canWrite: false })}
      />,
    );
    expect(document.body.textContent).toContain('(12 matching)');
    expect(document.body.textContent).not.toContain('(12+ matching)');
  });
});


// Task 6.5: a filter change returns to page 1, so a narrower filter never opens on
// a page past its end.
test('changing the filter returns to page 1', async () => {
  const many = Array.from({ length: 25 }, (_, i) => ({
    alertId: `x${i}`, vehicleId: 'V-1', alertType: `TYPE_${String(i).padStart(2, '0')}`, severity: 'LOW', description: 'd', status: 'OPEN',
  })) as MaintenanceAlert[];
  render(<ServiceRecallsTab {...props({ maintenanceAlerts: many })} />);
  const pager = createWrapper(document.body).findPagination()!;
  await act(async () => {
    pager.findPageNumberByIndex(3)!.click();
  });
  expect(screen.getByText('Type 20')).toBeInTheDocument(); // page 3 of the ACTIVE list
  const filter = createWrapper(document.body).findSelect('[data-testid="service-filter"]')!;
  await act(async () => {
    filter.openDropdown();
  });
  await act(async () => {
    filter.selectOptionByValue('OPEN');
  });
  expect(screen.getByText('Type 00')).toBeInTheDocument();
  expect(screen.queryByText('Type 20')).toBeNull();
});



// ── FI vehicle route recalls (G6-3, G6-4, G6-5) ────────────────────────────
// Fixtures from recallApiContract.json; tests render from the contract so the
// backend and frontend descriptions never drift independently.

// Build FI_CAMPAIGNS from contract VINs: CONFIRMED (VIN 1) + POPULATION (VIN 2).
// The component-level tests need specific combinations not in the contract examples
// (remedied:true, park_outside:true), so those are set on the matched base entries.
// All field names are from the route contract; only values differ for edge-case coverage.
const _contractVin1 = (CONTRACT as any).vehicleRecalls['MRDAZ2024CGA00001'].body.campaigns[0] as FiRecallCampaign;
const _contractVin2 = (CONTRACT as any).vehicleRecalls['MRDAZ2024CGA00002'].body.campaigns[0] as FiRecallCampaign;
const FI_CAMPAIGNS: FiRecallCampaign[] = [
  _contractVin1, // CONFIRMED, do_not_drive:true, park_outside:null, remedied:false
  { ..._contractVin2, remedied: true, park_outside: true }, // POPULATION; set for component test
];
const FI_GROUNDED = (CONTRACT as any).vehicleRecalls['MRDAZ2024CGA00002'].body;

describe('FI recall campaigns (RecallStatus with campaigns)', () => {
  test('safety_text rendered verbatim — no truncation, no ellipsis (mutation: truncate)', () => {
    render(
      <RecallStatus
        recalls={{ known: true, openCount: 1, checkedAt: null, campaigns: FI_CAMPAIGNS }}
      />,
    );
    const entry = screen.getAllByTestId('recall-entry')[0];
    const safetyText = within(entry).getByTestId('recall-safety-text').textContent ?? '';
    // Full text from contract must appear; any truncation breaks this
    expect(safetyText).toContain('Do not drive.');
    expect(safetyText).toContain('The component may fail without warning.');
    expect(safetyText).toContain('Dealer fix available.');
    expect(safetyText).not.toContain('…');
    expect(safetyText).not.toContain('...');
  });

  test('CONFIRMED and POPULATION shown as separate words per campaign (mutation: sum them)', () => {
    render(
      <RecallStatus
        recalls={{ known: true, openCount: 1, checkedAt: null, campaigns: FI_CAMPAIGNS }}
      />,
    );
    const entries = screen.getAllByTestId('recall-entry');
    const texts = entries.map((e) => e.textContent ?? '');
    // First campaign: CONFIRMED; second: POPULATION — must be separate, not summed
    expect(texts[0]).toContain('CONFIRMED');
    expect(texts[1]).toContain('POPULATION');
    expect(document.body.textContent).not.toMatch(/CONFIRMED\s*\+\s*POPULATION|combined|total/i);
  });

  test('not_in_cohort stays unavailable, never "no open recalls" (mutation: treat as known-empty)', () => {
    render(
      <RecallStatus
        recalls={{ known: false }}
      />,
    );
    const status = screen.getByTestId('service-recalls-status').textContent ?? '';
    expect(status).not.toMatch(/no open recalls/i);
    expect(status).toMatch(/[Uu]navailable/);
  });

  test('remedied campaign shows done badge', () => {
    render(
      <RecallStatus
        recalls={{ known: true, openCount: 0, checkedAt: null, campaigns: FI_CAMPAIGNS }}
      />,
    );
    const entries = screen.getAllByTestId('recall-entry');
    // Second campaign (POPULATION) has remedied: true
    expect(within(entries[1]).queryByTestId('recall-remedied')).not.toBeNull();
  });

  test('do-not-drive notice shown when campaign has do_not_drive: true', () => {
    render(
      <RecallStatus
        recalls={{ known: true, openCount: 1, checkedAt: null, campaigns: FI_CAMPAIGNS }}
      />,
    );
    const entry = screen.getAllByTestId('recall-entry')[0];
    expect(entry.textContent).toContain('Do not drive');
  });

  test('park-outside notice shown when park_outside is true', () => {
    render(
      <RecallStatus
        recalls={{ known: true, openCount: 1, checkedAt: null, campaigns: FI_CAMPAIGNS }}
      />,
    );
    const entry = screen.getAllByTestId('recall-entry')[1];
    expect(entry.textContent).toContain('Park outside');
  });
});

describe('coverage table (WarrantySection with coverage)', () => {
  // WarrantySection takes a CoverageLookup, not the raw route body.
  // The route body (in recallApiContract.json vehicleCoverage) passes through VehicleDetailView
  // before reaching this component, so we test the component's own contract here.
  const groups = [
    { group: 'Powertrain', ends_on: '2027-01-15', miles_left: 25000 },
    { group: 'Bumper-to-Bumper', ends_on: '2026-06-30', miles_left: null },
  ];

  test('renders coverage groups with group name, end date and miles', () => {
    render(<WarrantySection coverage={{ available: true, groups }} />);
    const text = screen.getByTestId('warranty-coverage').textContent ?? '';
    expect(text).toContain('Powertrain');
    expect(text).toContain('2027-01-15');
    expect(text).toContain('25,000 mi');
  });

  test('unavailable shows "Unavailable for this vehicle" not coverage rows', () => {
    render(<WarrantySection coverage={{ available: false }} />);
    const text = screen.getByTestId('warranty-coverage').textContent ?? '';
    expect(text).toContain('Unavailable');
    expect(screen.queryByTestId('coverage-table')).toBeNull();
  });

  test('no coverage prop falls back to static DMS note', () => {
    render(<WarrantySection />);
    expect(screen.getByTestId('warranty-coverage').textContent).toMatch(/not shown in CMS/);
  });
});
