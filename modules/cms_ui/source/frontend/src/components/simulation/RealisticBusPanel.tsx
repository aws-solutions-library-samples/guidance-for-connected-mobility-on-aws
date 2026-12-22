// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/**
 * Admin panel for the realistic CAN bus switch.
 * Rendered only when useUserRole().isAdmin.
 * Spec: .kiro/specs/2026-12-07-fwe-realistic-bus-switch/ § D9, D10.
 */
import React, { useState, useEffect, useCallback, useMemo } from 'react';
import {
  Box,
  Button,
  Container,
  FormField,
  Header,
  Input,
  Modal,
  Multiselect,
  SpaceBetween,
  StatusIndicator,
  Table,
  Toggle,
  Flashbar,
  ColumnLayout,
  Textarea,
  Pagination,
} from '@cloudscape-design/components';
import { useUserRole } from '../../auth/useUserRole';
import {
  getRealisticBus,
  putRealisticBus,
  RealisticBusState,
  RecentChange,
  RunEntry,
  PutRealisticBusResponse,
} from '../../api/realisticBus';
import {
  HARD_MAX_CONCURRENT_CARS,
  DEFAULT_MAX_CONCURRENT_CARS,
  MAX_EXPIRY_DAYS,
  MAX_WINDOWS,
  NOTE_MAX_CHARS,
  CODE_MESSAGES,
  validateSettings,
  RealisticBusSettings,
  RealisticBusScope,
  RealisticBusWindow,
  SettingsCode,
} from './realisticBusRules';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
function fmtUtc(iso: string | null | undefined): string {
  if (!iso) return '—';
  try {
    const d = new Date(iso);
    return d.toISOString().replace('T', ' ').replace('.000Z', ' UTC').replace('Z', ' UTC');
  } catch {
    return iso;
  }
}

function fmtTime(ms: number): string {
  if (!ms) return '—';
  return fmtUtc(new Date(ms).toISOString());
}

function statusLine(state: RealisticBusState): string {
  const fw = state.resolved?.fleetWide;
  if (!fw?.on) {
    const cars = state.resolved?.cars || {};
    const onCars = Object.values(cars).filter(e => e.on);
    if (onCars.length === 0) return 'Off';
    return `On for ${onCars.length} car${onCars.length > 1 ? 's' : ''}`;
  }
  return 'On fleet-wide';
}

/** Default expiry: now + 7 days at 00:00 UTC, as YYYY-MM-DDTHH:MM:SSZ */
function defaultExpiry(): string {
  const d = new Date();
  d.setUTCDate(d.getUTCDate() + 7);
  d.setUTCHours(0, 0, 0, 0);
  return d.toISOString().replace('.000Z', 'Z');
}

const DAY_OPTIONS = [
  { value: 'mon', label: 'Mon' },
  { value: 'tue', label: 'Tue' },
  { value: 'wed', label: 'Wed' },
  { value: 'thu', label: 'Thu' },
  { value: 'fri', label: 'Fri' },
  { value: 'sat', label: 'Sat' },
  { value: 'sun', label: 'Sun' },
];

// ---------------------------------------------------------------------------
// WindowsEditor — reusable sub-component for adding/removing windows
// ---------------------------------------------------------------------------
interface WindowsEditorProps {
  windows: RealisticBusWindow[];
  onChange: (windows: RealisticBusWindow[]) => void;
  testIdPrefix: string;
}

function WindowsEditor({ windows, onChange, testIdPrefix }: WindowsEditorProps): React.ReactElement {
  const [newStart, setNewStart] = useState('');
  const [newEnd, setNewEnd] = useState('');
  const [newDays, setNewDays] = useState<string[]>([]);

  function addWindow() {
    const HMS = /^\d{2}:\d{2}$/;
    if (!HMS.test(newStart) || !HMS.test(newEnd)) return;
    if (newStart === newEnd) return;
    if (windows.length >= MAX_WINDOWS) return;
    const w: RealisticBusWindow = {
      start: newStart,
      end: newEnd,
      ...(newDays.length > 0 ? { days: [...newDays] } : {}),
    };
    onChange([...windows, w]);
    setNewStart('');
    setNewEnd('');
    setNewDays([]);
  }

  return (
    <SpaceBetween size="xs">
      {windows.map((w, idx) => (
        <ColumnLayout key={idx} columns={4}>
          <span data-testid={`${testIdPrefix}-win-${idx}-times`}>{w.start}–{w.end}</span>
          <span data-testid={`${testIdPrefix}-win-${idx}-days`}>
            {w.days && w.days.length > 0 ? w.days.join(', ') : 'every day'}
          </span>
          <span />
          <Button
            variant="inline-link"
            data-testid={`${testIdPrefix}-win-${idx}-remove`}
            onClick={() => onChange(windows.filter((_, i) => i !== idx))}
          >
            Remove window
          </Button>
        </ColumnLayout>
      ))}
      {windows.length < MAX_WINDOWS && (
        <ColumnLayout columns={4}>
          <Input
            data-testid={`${testIdPrefix}-win-start`}
            value={newStart}
            onChange={({ detail }) => setNewStart(detail.value)}
            placeholder="HH:MM"
          />
          <Input
            data-testid={`${testIdPrefix}-win-end`}
            value={newEnd}
            onChange={({ detail }) => setNewEnd(detail.value)}
            placeholder="HH:MM"
          />
          <Multiselect
            data-testid={`${testIdPrefix}-win-days`}
            selectedOptions={DAY_OPTIONS.filter(o => newDays.includes(o.value))}
            options={DAY_OPTIONS}
            onChange={({ detail }) => setNewDays(detail.selectedOptions.map((o: any) => o.value))}
            placeholder="All days"
          />
          <Button
            data-testid={`${testIdPrefix}-win-add`}
            onClick={addWindow}
            disabled={windows.length >= MAX_WINDOWS}
          >
            Add window
          </Button>
        </ColumnLayout>
      )}
    </SpaceBetween>
  );
}

// ---------------------------------------------------------------------------
// Edit-form state shape
// ---------------------------------------------------------------------------
interface CarEntry {
  vin: string;
  enabled: boolean; // false = excluded
  expiresAt: string;
  windows: RealisticBusWindow[];
}

interface EditState {
  fleetWideEnabled: boolean;
  fleetWideExpiry: string;
  fleetWideWindows: RealisticBusWindow[];
  cars: CarEntry[];
  cap: number;
  note: string; // change/audit note — goes to PUT body note, NOT settings.note
}

function editStateFromSettings(s: RealisticBusSettings | null): EditState {
  if (!s) {
    return {
      fleetWideEnabled: false,
      fleetWideExpiry: defaultExpiry(),
      fleetWideWindows: [],
      cars: [],
      cap: DEFAULT_MAX_CONCURRENT_CARS,
      note: '', // audit note starts empty
    };
  }
  const fw = s.fleetWide;
  const cars: CarEntry[] = Object.entries(s.cars || {}).map(([vin, scope]) => ({
    vin,
    enabled: scope.enabled,
    expiresAt: scope.expiresAt || defaultExpiry(),
    windows: scope.windows || [],
  }));
  return {
    fleetWideEnabled: fw?.enabled ?? false,
    fleetWideExpiry: fw?.expiresAt || defaultExpiry(),
    fleetWideWindows: fw?.windows || [],
    cars,
    cap: s.maxConcurrentCars ?? DEFAULT_MAX_CONCURRENT_CARS,
    note: '', // S8: audit note always starts empty; settings.note is preserved separately
  };
}

/** Rows per page in the view-mode Car entries table. */
export const CAR_ROWS_PAGE_SIZE = 10;

/**
 * Order the view-mode Car entries rows: cars that are on first, then cars with their own
 * setting (excluded, or a per-car entry), then every other car, each group by VIN. The
 * GET returns a resolved entry for every car the switch can reach (thousands on staging),
 * so the table pages these rows instead of listing them all (prompt 346 S1).
 */
export function orderCarRows<T extends { vin: string; on: boolean; hasSetting: boolean }>(rows: T[]): T[] {
  const rank = (r: T) => (r.on ? 0 : r.hasSetting ? 1 : 2);
  return [...rows].sort((a, b) => rank(a) - rank(b) || a.vin.localeCompare(b.vin));
}

/** Build settings from edit state.
 *  loadedNote: the existing settings.note from the loaded state — preserved as-is (S8).
 */
function editStateToSettings(edit: EditState, loadedNote?: string | null): RealisticBusSettings {
  const fleetWide: RealisticBusScope = {
    enabled: edit.fleetWideEnabled,
    ...(edit.fleetWideEnabled ? { expiresAt: edit.fleetWideExpiry } : {}),
    ...(edit.fleetWideWindows.length > 0 ? { windows: edit.fleetWideWindows } : {}),
  };
  const cars: Record<string, RealisticBusScope> = {};
  for (const c of edit.cars) {
    const scope: RealisticBusScope = {
      enabled: c.enabled,
      ...(c.enabled ? { expiresAt: c.expiresAt } : {}),
      ...(c.windows.length > 0 ? { windows: c.windows } : {}),
    };
    cars[c.vin] = scope;
  }
  return {
    schemaVersion: 1,
    fleetWide,
    ...(Object.keys(cars).length > 0 ? { cars } : {}),
    maxConcurrentCars: edit.cap,
    // S8: keep settings.note as loaded; don't store the form's audit note in the settings doc
    ...(loadedNote ? { note: loadedNote } : {}),
  };
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------
export default function RealisticBusPanel(): React.ReactElement | null {
  // S1: useUserRole BEFORE any other hook — the early return comes after all hooks.
  const { isAdmin } = useUserRole();

  const [state, setState] = useState<RealisticBusState | null>(null);
  const [carRowsPage, setCarRowsPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [editing, setEditing] = useState(false);
  const [editState, setEditState] = useState<EditState | null>(null);
  const [saving, setSaving] = useState(false);
  const [flash, setFlash] = useState<any[]>([]);
  const [fieldError, setFieldError] = useState<string | null>(null);
  const [expiryError, setExpiryError] = useState<string | null>(null);
  const [confirmOff, setConfirmOff] = useState(false);
  const [newVin, setNewVin] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const s = await getRealisticBus();
      setState(s);
    } catch {
      setFlash([{ type: 'error', content: 'Failed to load realistic bus settings.', dismissible: true, onDismiss: () => setFlash([]) }]);
    } finally {
      setLoading(false);
    }
  }, []);

  // S1: gate the effect on isAdmin so non-admins make no API calls
  useEffect(() => {
    if (isAdmin) {
      load();
    }
  }, [load, isAdmin]);

  // S1: Rules of Hooks satisfied — early return after ALL hooks
  // Sorted once per loaded state, not on every render (about 4,300 rows on staging).
  const carRows = useMemo(() => orderCarRows(Object.entries(state?.resolved?.cars || {}).map(([vin, entry]) => ({
    vin,
    on: entry.on,
    hasSetting: Boolean(state?.settings?.cars?.[vin]),
    source: entry.source,
    reason: entry.reason,
    untilMs: entry.untilMs,
    expiry: (state?.settings?.cars?.[vin]?.expiresAt) || null,
    windows: (state?.settings?.cars?.[vin]?.windows) || [],
  }))), [state]);

  if (!isAdmin) return null;

  function startEdit() {
    if (!state) return;
    setEditState(editStateFromSettings(state.settings));
    setFieldError(null);
    setExpiryError(null);
    setEditing(true);
  }

  function cancelEdit() {
    setEditing(false);
    setEditState(null);
    setFieldError(null);
    setExpiryError(null);
  }

  // S8: changeNote = the form's note → PUT body note (audit); NOT settings.note.
  async function doSave(settings: RealisticBusSettings | null, changeNote?: string) {
    if (!state) return;
    setSaving(true);
    setFieldError(null);
    try {
      const resp: PutRealisticBusResponse = await putRealisticBus({
        expectedVersion: state.version,
        settings,
        ...(changeNote ? { note: changeNote } : {}),
      });
      if ('stateUnavailable' in resp && resp.stateUnavailable) {
        // Server committed the write but cannot return full state inline — close
        // the edit, show a banner, then reload (GET) so the panel reflects reality.
        setEditing(false);
        setEditState(null);
        setFlash([{
          type: 'success',
          content: `Saved as version ${resp.version}; reload to see the state`,
          dismissible: true,
          onDismiss: () => setFlash([]),
        }]);
        load();
      } else {
        setState(resp as RealisticBusState);
        setEditing(false);
        setEditState(null);
        setFlash([{ type: 'success', content: 'Settings saved.', dismissible: true, onDismiss: () => setFlash([]) }]);
      }
    } catch (err: any) {
      if (err?.status === 409) {
        // W6: do NOT call load() — keep state.version so a second Save sends the original
        // expectedVersion (not the winner's). Show flash with a Reload button.
        setFlash([{
          type: 'warning',
          content: 'Changed by someone else; reload.',
          action: (
            <Button
              data-testid="flash-reload-btn"
              onClick={() => { cancelEdit(); load(); }}
            >
              Reload
            </Button>
          ),
          dismissible: true,
          onDismiss: () => setFlash([]),
        }]);
      } else if (err?.status === 403) {
        setFlash([{ type: 'error', content: 'Requires platform-admin.', dismissible: true, onDismiss: () => setFlash([]) }]);
      } else if (err?.status === 400 && err?.reason) {
        const msg = CODE_MESSAGES[err.reason as SettingsCode] || err.reason;
        setFieldError(msg);
      } else {
        setFlash([{ type: 'error', content: 'An error occurred saving settings. Please try again.', dismissible: true, onDismiss: () => setFlash([]) }]);
      }
    } finally {
      setSaving(false);
    }
  }

  function handleSave() {
    if (!editState) return;
    // S8: preserve settings.note from loaded state; pass form note as the change audit note
    const loadedNote = state?.settings?.note ?? null;
    const settings = editStateToSettings(editState, loadedNote);
    // Fix 4: pass loaded settings as baseDoc so unchanged expired scopes don't block Save
    const code = validateSettings(settings, new Date(), state?.settings);
    if (code) {
      setFieldError(CODE_MESSAGES[code]);
      return;
    }
    doSave(settings, editState.note || undefined);
  }

  function handleTurnOff() {
    setConfirmOff(false);
    doSave(null, editState?.note || undefined);
  }

  function validateExpiry(value: string): boolean {
    if (!value) { setExpiryError('Expiry is required when enabled.'); return false; }
    const d = new Date(value);
    if (isNaN(d.getTime())) { setExpiryError('Invalid date/time.'); return false; }
    const now = new Date();
    if (d <= now) { setExpiryError('Expiry must be in the future.'); return false; }
    const ceiling = new Date(now.getTime() + MAX_EXPIRY_DAYS * 24 * 3600 * 1000);
    if (d > ceiling) { setExpiryError(`Expiry may be at most ${MAX_EXPIRY_DAYS} days from now.`); return false; }
    setExpiryError(null);
    return true;
  }

  function updateCarEntry(idx: number, patch: Partial<CarEntry>) {
    setEditState(e => {
      if (!e) return e;
      const cars = [...e.cars];
      cars[idx] = { ...cars[idx], ...patch };
      return { ...e, cars };
    });
  }

  // ---------------------------------------------------------------------------
  // Render
  // ---------------------------------------------------------------------------
  const st = state;
  const resolvedCars = st?.resolved?.cars || {};

  const carPages = Math.max(1, Math.ceil(carRows.length / CAR_ROWS_PAGE_SIZE));
  const carPage = Math.min(carRowsPage, carPages);
  const carRowsShown = carRows.slice((carPage - 1) * CAR_ROWS_PAGE_SIZE, carPage * CAR_ROWS_PAGE_SIZE);

  const running = st?.running;

  return (
    <Container
      header={
        <Header
          variant="h2"
          description="Controls whether simulation drives replay CAN bus data at realistic signal rates."
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              {!editing && (
                <>
                  <Button onClick={load} loading={loading}>Refresh</Button>
                  <Button variant="primary" onClick={startEdit} disabled={loading}>Edit</Button>
                </>
              )}
              {editing && (
                <>
                  <Button onClick={() => setConfirmOff(true)} disabled={saving}>Turn everything off</Button>
                  <Button onClick={cancelEdit} disabled={saving}>Cancel</Button>
                  <Button variant="primary" onClick={handleSave} loading={saving}>Save</Button>
                </>
              )}
            </SpaceBetween>
          }
        >
          Realistic CAN Bus
        </Header>
      }
    >
      <SpaceBetween size="m">
        {flash.length > 0 && <Flashbar items={flash} />}

        {/* Status line */}
        {st && (
          <Box data-testid="status-line">
            <StatusIndicator type={
              st.resolved?.fleetWide?.on || Object.values(resolvedCars).some(e => e.on)
                ? 'success'
                : 'stopped'
            }>
              {statusLine(st)}
              {st.nextChange && ` — next change ${fmtUtc(st.nextChange)}`}
            </StatusIndicator>
          </Box>
        )}

        {/* Fleet-wide scope (view mode) */}
        {st && !editing && (
          <Box data-testid="fleet-wide-scope">
            <strong>Fleet-wide:</strong>{' '}
            {st.settings?.fleetWide?.enabled ? (
              <>
                On, expires {fmtUtc(st.settings.fleetWide.expiresAt)}
                {st.settings.fleetWide.windows && st.settings.fleetWide.windows.length > 0
                  ? ` (${st.settings.fleetWide.windows.length} window${st.settings.fleetWide.windows.length > 1 ? 's' : ''})`
                  : ''}
                {st.resolved?.fleetWide?.on
                  ? ` (inside window until ${fmtTime(st.resolved.fleetWide.untilMs)})`
                  : st.resolved?.fleetWide?.reason === 'outside_window'
                    ? ` — next window ${st.resolved.fleetWide.nextChange ? fmtUtc(st.resolved.fleetWide.nextChange) : '—'}`
                    : ''}
              </>
            ) : (
              'Off'
            )}
          </Box>
        )}

        {/* Edit form */}
        {editing && editState && (
          <SpaceBetween size="s" data-testid="edit-form">
            {fieldError && (
              <Flashbar items={[{ type: 'error', content: fieldError, dismissible: true, onDismiss: () => setFieldError(null) }]} />
            )}

            {/* Fleet-wide toggle */}
            <FormField label="Fleet-wide" data-testid="fleet-wide-toggle-field">
              <Toggle
                checked={editState.fleetWideEnabled}
                onChange={({ detail }) => {
                  setEditState(e => e && ({ ...e, fleetWideEnabled: detail.checked }));
                }}
              >
                {editState.fleetWideEnabled ? 'On' : 'Off'}
              </Toggle>
            </FormField>

            {/* Fleet-wide expiry */}
            {editState.fleetWideEnabled && (
              <FormField
                label="Fleet-wide expiry (UTC)"
                errorText={expiryError || undefined}
                constraintText={`At most ${MAX_EXPIRY_DAYS} days from now. Default is +7 days.`}
              >
                <Input
                  data-testid="fleet-wide-expiry"
                  value={editState.fleetWideExpiry}
                  onChange={({ detail }) => {
                    setEditState(e => e && ({ ...e, fleetWideExpiry: detail.value }));
                    validateExpiry(detail.value);
                  }}
                  placeholder="YYYY-MM-DDTHH:MM:SSZ"
                />
              </FormField>
            )}

            {/* W5: Fleet-wide windows editor */}
            {editState.fleetWideEnabled && (
              <FormField
                label={`Fleet-wide windows (≤ ${MAX_WINDOWS})`}
                constraintText="Each window: start HH:MM, end HH:MM, optional days. Leave empty for all-day."
                data-testid="fleet-wide-windows-field"
              >
                <WindowsEditor
                  testIdPrefix="fw"
                  windows={editState.fleetWideWindows}
                  onChange={(w) => setEditState(e => e && ({ ...e, fleetWideWindows: w }))}
                />
              </FormField>
            )}

            {/* Cap */}
            <FormField label={`Cap (1–${HARD_MAX_CONCURRENT_CARS})`} constraintText={`Max concurrent realistic cars. Hard max: ${HARD_MAX_CONCURRENT_CARS}.`}>
              <Input
                data-testid="cap-input"
                type="number"
                value={String(editState.cap)}
                onChange={({ detail }) => {
                  const v = parseInt(detail.value, 10);
                  if (!isNaN(v) && v >= 1 && v <= HARD_MAX_CONCURRENT_CARS) {
                    setEditState(e => e && ({ ...e, cap: v }));
                  }
                }}
              />
            </FormField>

            {/* S8: Note field → goes to PUT body note (audit note) */}
            <FormField label={`Change note (≤ ${NOTE_MAX_CHARS} chars)`}>
              <Textarea
                data-testid="note-input"
                value={editState.note}
                onChange={({ detail }) => setEditState(e => e && ({ ...e, note: detail.value }))}
                placeholder="Optional audit note for this change"
                rows={2}
              />
            </FormField>

            {/* Car entries */}
            <FormField label="Car entries">
              <SpaceBetween size="s">
                {editState.cars.map((car, idx) => (
                  <Box key={car.vin} padding="s" data-testid={`car-entry-${car.vin}`}>
                    <SpaceBetween size="xs">
                      <ColumnLayout columns={3}>
                        <Box data-testid={`car-vin-${car.vin}`}><strong>{car.vin}</strong></Box>
                        <Toggle
                          checked={car.enabled}
                          onChange={({ detail }) => updateCarEntry(idx, { enabled: detail.checked })}
                        >
                          {car.enabled ? 'On' : 'Excluded'}
                        </Toggle>
                        <Button
                          variant="inline-link"
                          data-testid={`car-remove-${car.vin}`}
                          onClick={() => setEditState(e => {
                            if (!e) return e;
                            return { ...e, cars: e.cars.filter((_, i) => i !== idx) };
                          })}
                        >
                          Remove
                        </Button>
                      </ColumnLayout>

                      {/* W5: Per-car expiry input (shown when enabled) */}
                      {car.enabled && (
                        <FormField
                          label={`Expiry for ${car.vin} (UTC)`}
                          constraintText={`At most ${MAX_EXPIRY_DAYS} days from now.`}
                        >
                          <Input
                            data-testid={`car-expiry-${car.vin}`}
                            value={car.expiresAt}
                            onChange={({ detail }) => updateCarEntry(idx, { expiresAt: detail.value })}
                            placeholder="YYYY-MM-DDTHH:MM:SSZ"
                          />
                        </FormField>
                      )}

                      {/* W5: Per-car windows editor */}
                      <FormField label={`Windows for ${car.vin}`}>
                        <WindowsEditor
                          testIdPrefix={`car-${car.vin}`}
                          windows={car.windows}
                          onChange={(w) => updateCarEntry(idx, { windows: w })}
                        />
                      </FormField>
                    </SpaceBetween>
                  </Box>
                ))}

                {/* Add car row */}
                <ColumnLayout columns={2}>
                  <Input
                    data-testid="new-vin-input"
                    value={newVin}
                    onChange={({ detail }) => setNewVin(detail.value.toUpperCase())}
                    placeholder="VIN (17 chars)"
                  />
                  <Button
                    onClick={() => {
                      if (/^[A-HJ-NPR-Z0-9]{17}$/.test(newVin) && !editState.cars.some(c => c.vin === newVin)) {
                        setEditState(e => e && ({
                          ...e,
                          cars: [...e.cars, { vin: newVin, enabled: true, expiresAt: defaultExpiry(), windows: [] }],
                        }));
                        setNewVin('');
                      }
                    }}
                  >
                    Add car
                  </Button>
                </ColumnLayout>
              </SpaceBetween>
            </FormField>
          </SpaceBetween>
        )}

        {/* Car entries table (view mode) — W5: add windows column */}
        {st && !editing && carRows.length > 0 && (
          <Table
            data-testid="car-entries-table"
            items={carRowsShown}
            columnDefinitions={[
              { id: 'vin', header: 'VIN', cell: r => r.vin },
              { id: 'status', header: 'Status', cell: r => r.on ? 'On' : (r.reason === 'car_excluded' ? 'Excluded' : 'Off') },
              { id: 'expiry', header: 'Expiry', cell: r => fmtUtc(r.expiry) },
              { id: 'windows', header: 'Windows', cell: r => r.windows.length > 0 ? `${r.windows.length} window${r.windows.length !== 1 ? 's' : ''}` : '—' },
              { id: 'active', header: 'Active now', cell: r => r.on ? '✓' : '—' },
            ]}
            header={<Header variant="h3" counter={`(${carRows.length})`}>Car entries</Header>}
            pagination={carPages > 1 ? (
              <Pagination
                currentPageIndex={carPage}
                pagesCount={carPages}
                onChange={({ detail }) => setCarRowsPage(detail.currentPageIndex)}
                ariaLabels={{ nextPageLabel: 'Next page', previousPageLabel: 'Previous page', pageLabel: n => `Page ${n} of car entries` }}
              />
            ) : undefined}
          />
        )}

        {/* Running cars */}
        {running && (
          <Box data-testid="running-section">
            <strong>Realistic cars running: </strong>
            <span data-testid="running-count">{running.count} of {running.cap} (hard max {running.hardMax})</span>
            {running.runs.length > 0 && (
              <Table
                data-testid="running-table"
                items={running.runs}
                columnDefinitions={[
                  { id: 'vin', header: 'VIN', cell: (r: RunEntry) => r.vin },
                  { id: 'kind', header: 'Kind', cell: (r: RunEntry) => r.kind },
                  { id: 'requestedAt', header: 'Started', cell: (r: RunEntry) => fmtUtc(r.requestedAt) },
                  { id: 'untilMs', header: 'Until', cell: (r: RunEntry) => fmtTime(r.untilMs) },
                ]}
              />
            )}
          </Box>
        )}

        {/* Version / who / when */}
        {st && (
          <Box data-testid="version-section">
            Version {st.version}
            {st.updatedBy && ` — changed by ${st.updatedBy.name} (${st.updatedBy.source})`}
            {st.updatedAt && ` at ${fmtUtc(st.updatedAt)}`}
          </Box>
        )}

        {/* Recent changes — W5: add expiry column */}
        {st && st.recentChanges.length > 0 && (
          <Table
            data-testid="recent-changes-table"
            items={st.recentChanges}
            columnDefinitions={[
              { id: 'version', header: 'Version', cell: (r: RecentChange) => r.version },
              { id: 'when', header: 'When (UTC)', cell: (r: RecentChange) => fmtUtc(r.when) },
              { id: 'who', header: 'Who', cell: (r: RecentChange) => `${r.who.name} (${r.who.source})` },
              { id: 'summary', header: 'What changed', cell: (r: RecentChange) => r.summary },
              {
                id: 'expiry',
                header: 'Expiry',
                cell: (r: RecentChange) => {
                  const exps = Object.entries(r.expiries || {})
                    .filter(([, v]) => v)
                    .map(([k, v]) => `${k}: ${fmtUtc(v as string)}`);
                  return exps.length > 0 ? exps.join('; ') : '—';
                },
              },
              { id: 'note', header: 'Note', cell: (r: RecentChange) => r.note || '—' },
            ]}
            header={<Header variant="h3">Recent changes</Header>}
          />
        )}
      </SpaceBetween>

      {/* Confirm "turn everything off" modal */}
      <Modal
        visible={confirmOff}
        onDismiss={() => setConfirmOff(false)}
        header="Turn everything off?"
        footer={
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={() => setConfirmOff(false)}>Cancel</Button>
            <Button variant="primary" onClick={handleTurnOff} loading={saving}>Turn off</Button>
          </SpaceBetween>
        }
      >
        This will disable realistic bus for all cars and fleets. Are you sure?
      </Modal>
    </Container>
  );
}
