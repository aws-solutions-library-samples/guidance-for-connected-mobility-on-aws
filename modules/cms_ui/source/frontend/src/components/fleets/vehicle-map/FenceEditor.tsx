// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Fence editor, the Fleet Map's side panel (spec 2026-12-12-geofencing D2, D3, D11, D12).
 *
 * Name, scope (the map's picked fleet, or one car), shape (circle: click the center; polygon: click to add each
 * point), rules with their parameters and active hours, and the time zone (the browser's by default). Errors from
 * `validateFence` show inline; the commands API validates again on write. Creates with `POST /api/geofences` and
 * edits with `PUT /api/geofences/{geofenceId}` carrying the row's `version` (409 = someone else changed it).
 */

import React, { useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Checkbox,
  FormField,
  Input,
  Multiselect,
  SegmentedControl,
  Select,
  SpaceBetween,
} from '@cloudscape-design/components';
import { DISPLAY_SPEED_UNIT, KM_PER_MILE, formatDistanceKm, kphIn, toKph, type SpeedUnitName } from '../../../utils/units';
import { DAYS, FLEET_KINDS, RULE_TYPES, validateFence, type FenceDraft, type FenceRuleDraft, type FenceRuleType } from './fenceValidation';

export type SpeedInputUnit = SpeedUnitName;

/** A stored fence row as the commands API lists it (schema 1 or 2). */
export interface StoredFence {
  geofenceId: string;
  name?: string;
  scope?: string;
  fleetId?: string;
  vehicleId?: string;
  kind?: string;
  shape?: 'circle' | 'polygon';
  centerLat?: number | string;
  centerLng?: number | string;
  radiusKm?: number | string;
  polygon?: Array<[number | string, number | string]>;
  timezone?: string | null;
  rules?: FenceRuleDraft[];
  version?: number | string;
  active?: boolean;
}

/** Per rule type, the editor's form state (a rule is on when `enabled`). */
export interface RuleForm {
  enabled: boolean;
  minutes: string;
  limit: string;
  hoursOn: boolean;
  days: string[];
  start: string;
  end: string;
}

export function browserTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
}

const toNum = (v: unknown): number => (typeof v === 'number' ? v : typeof v === 'string' && v.trim() !== '' ? Number(v) : NaN);

/** The rule list the API takes, from the per-type forms. Speed limits are entered in `unit` and sent in km/h. */
export function rulesFromForms(forms: Record<FenceRuleType, RuleForm>, unit: SpeedInputUnit): FenceRuleDraft[] {
  const rules: FenceRuleDraft[] = [];
  for (const type of RULE_TYPES) {
    const f = forms[type];
    if (!f?.enabled) continue;
    if (type === 'arrival') {
      rules.push({ type, days: f.days, start: f.start, end: f.end });
      continue;
    }
    const rule: FenceRuleDraft = { type };
    if (type === 'dwell') rule.minutes = toNum(f.minutes);
    if (type === 'speed') {
      const v = toNum(f.limit);
      rule.limit_kph = Number.isFinite(v) ? Math.round(toKph(v, unit) * 100) / 100 : v;
    }
    if (f.hoursOn) rule.active_hours = { days: f.days, start: f.start, end: f.end };
    rules.push(rule);
  }
  return rules;
}

/** Per-type forms from a stored fence's rules (one rule per type, decision 46). */
export function formsFromRules(rules: FenceRuleDraft[] | undefined, unit: SpeedInputUnit): Record<FenceRuleType, RuleForm> {
  const blank = (): RuleForm => ({ enabled: false, minutes: '30', limit: String(Math.round(kphIn(40, unit))), hoursOn: false, days: [...DAYS], start: '08:00', end: '18:00' });
  const forms = Object.fromEntries(RULE_TYPES.map((t) => [t, blank()])) as Record<FenceRuleType, RuleForm>;
  for (const r of Array.isArray(rules) ? rules : []) {
    const type = r?.type as FenceRuleType;
    if (!(RULE_TYPES as readonly string[]).includes(type)) continue;
    const f = forms[type];
    f.enabled = true;
    if (r.minutes !== undefined) f.minutes = String(toNum(r.minutes));
    if (r.limit_kph !== undefined) {
      const kph = toNum(r.limit_kph);
      f.limit = String(Math.round(kphIn(kph, unit)));
    }
    const w = type === 'arrival' ? r : r.active_hours;
    if (w && w.days && w.start && w.end) {
      f.hoursOn = type !== 'arrival';
      f.days = [...w.days];
      f.start = w.start;
      f.end = w.end;
    }
  }
  return forms;
}

/** The v2 body for POST/PUT: name trimmed, only the shape's fields, the zone only when set. */
export function fenceRequestBody(draft: FenceDraft, version?: number): Record<string, unknown> {
  const body: Record<string, unknown> = { name: draft.name.trim(), scope: draft.scope, shape: draft.shape, rules: draft.rules };
  if (draft.scope === 'fleet') body.fleetId = draft.fleetId;
  if (draft.scope === 'vehicle') body.vehicleId = draft.vehicleId;
  if (draft.shape === 'circle') {
    body.centerLat = draft.centerLat;
    body.centerLng = draft.centerLng;
    body.radiusKm = draft.radiusKm;
  } else {
    body.polygon = draft.polygon;
  }
  if (draft.kind) body.kind = draft.kind;
  if (draft.timezone) body.timezone = draft.timezone;
  if (version !== undefined) body.version = version;
  return body;
}

/** Create (no `existing`) or update a fence. Resolves to null on success, else a message for the panel. */
export async function saveFence(commandsApiBase: string, draft: FenceDraft, existing?: StoredFence | null): Promise<string | null> {
  const base = `${commandsApiBase.replace(/\/+$/, '')}/api/geofences`;
  const version = existing ? toNum(existing.version) : undefined;
  const url = existing ? `${base}/${encodeURIComponent(existing.geofenceId)}` : base;
  const r = await fetch(url, {
    method: existing ? 'PUT' : 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(fenceRequestBody(draft, Number.isFinite(version) ? version : undefined)),
  });
  if (r.ok) return null;
  if (r.status === 409) return 'Someone else changed this fence. Close the editor and open it again.';
  if (r.status === 403) return "You can't edit fences for this fleet or vehicle.";
  const body = await r.json().catch(() => null);
  const msg = body && typeof body === 'object' && typeof (body as { error?: unknown }).error === 'string' ? (body as { error: string }).error : null;
  return msg ? `Not saved: ${msg}` : `Not saved (error ${r.status}).`;
}

// ── The panel ────────────────────────────────────────────────────────────────

export interface MapClick {
  lat: number;
  lng: number;
  /** Increments on every click so the same point twice still counts. */
  seq: number;
}

export interface FenceEditorProps {
  commandsApiBase: string;
  /** The map's picked fleet; null when "All fleets" is picked (fleet scope then needs a fleet picked first). */
  fleetId: string | null;
  fleetName?: string;
  vehicles: Array<{ id: string; label: string }>;
  /** The fence being edited, or null for a new one. */
  existing?: StoredFence | null;
  lastMapClick?: MapClick | null;
  /** The unit speed limits are entered in; defaults to the app's display unit. */
  speedUnit?: SpeedInputUnit;
  onDraftChange?: (draft: FenceDraft) => void;
  onSaved: () => void;
  onCancel: () => void;
}

const RULE_LABELS: Record<FenceRuleType, string> = {
  enter: 'Entering the fence',
  exit: 'Leaving the fence',
  dwell: 'Staying inside longer than',
  speed: 'Speeding inside',
  arrival: 'Not arriving by (one car only)',
};

const DAY_OPTIONS = DAYS.map((d) => ({ label: d, value: d }));

/**
 * Missed arrival ("Not arriving by", one car only): the engine evaluates `arrival` rules since
 * geofencing Group 7 (T7.1, live-checked by T7.5), so the editor offers it. Until then it was hidden
 * (prompt 376); `offeredRuleTypes` still shows it on a fence that already has one if this is ever
 * turned off again, so an edit keeps it visibly and the user can remove it.
 */
export const ARRIVAL_RULE_OFFERED = true;

/** The rule types the editor shows for a fence whose stored rules are `existingRules`. */
export function offeredRuleTypes(existingRules?: FenceRuleDraft[] | null): FenceRuleType[] {
  const hasArrival = Array.isArray(existingRules) && existingRules.some((r) => r?.type === 'arrival');
  return RULE_TYPES.filter((t) => t !== 'arrival' || ARRIVAL_RULE_OFFERED || hasArrival);
}

function initialDraft(p: FenceEditorProps): FenceDraft {
  const e = p.existing;
  if (e) {
    return {
      name: e.name ?? '',
      scope: e.scope === 'vehicle' ? 'vehicle' : e.scope === 'fleet' ? 'fleet' : String(e.scope ?? 'fleet'),
      fleetId: e.fleetId,
      vehicleId: e.scope === 'vehicle' ? e.vehicleId : undefined,
      kind: e.kind,
      shape: e.shape === 'polygon' ? 'polygon' : 'circle',
      centerLat: e.centerLat !== undefined ? toNum(e.centerLat) : undefined,
      centerLng: e.centerLng !== undefined ? toNum(e.centerLng) : undefined,
      radiusKm: e.radiusKm !== undefined ? toNum(e.radiusKm) : 1,
      polygon: Array.isArray(e.polygon) ? e.polygon.map((v) => [toNum(v[0]), toNum(v[1])] as [number, number]) : [],
      timezone: e.timezone || browserTimeZone(),
      rules: Array.isArray(e.rules) ? e.rules : [],
    };
  }
  return {
    name: '',
    scope: p.fleetId ? 'fleet' : 'vehicle',
    fleetId: p.fleetId ?? undefined,
    shape: 'circle',
    radiusKm: 1,
    polygon: [],
    timezone: browserTimeZone(),
    rules: [],
  };
}

export default function FenceEditor(props: FenceEditorProps): React.JSX.Element {
  const speedUnit: SpeedInputUnit = props.speedUnit ?? DISPLAY_SPEED_UNIT;
  const [base, setBase] = useState<FenceDraft>(() => initialDraft(props));
  const [forms, setForms] = useState(() => formsFromRules(props.existing?.rules, speedUnit));
  // The radius is entered in miles (the app's display unit) and stored in km (D2).
  const [radiusText, setRadiusText] = useState(() =>
    String(props.existing && Number.isFinite(base.radiusKm) ? Math.round(((base.radiusKm as number) / KM_PER_MILE) * 1000) / 1000 : 1),
  );
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [touched, setTouched] = useState(false);

  const draft: FenceDraft = useMemo(
    () => ({ ...base, radiusKm: Math.round(toNum(radiusText) * KM_PER_MILE * 10000) / 10000, rules: rulesFromForms(forms, speedUnit) }),
    [base, radiusText, forms, speedUnit],
  );
  const errors = useMemo(() => validateFence(draft), [draft]);
  const valid = Object.keys(errors).length === 0;

  useEffect(() => {
    props.onDraftChange?.(draft);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draft]);

  // A map click sets the circle's center or adds a polygon point.
  useEffect(() => {
    const c = props.lastMapClick;
    if (!c) return;
    setBase((d) =>
      d.shape === 'polygon'
        ? { ...d, polygon: [...(d.polygon ?? []), [c.lat, c.lng]] }
        : { ...d, centerLat: c.lat, centerLng: c.lng },
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.lastMapClick?.seq]);

  const setRule = (type: FenceRuleType, patch: Partial<RuleForm>) =>
    setForms((f) => ({ ...f, [type]: { ...f[type], ...patch } }));

  const err = (key: string) => (touched ? errors[key] : undefined);
  const ruleErr = (type: FenceRuleType) => {
    const i = draft.rules.findIndex((r) => r.type === type);
    return i >= 0 ? err(`rules.${i}`) : undefined;
  };

  const save = async () => {
    setTouched(true);
    if (!valid) return;
    setSaving(true);
    setSaveError(null);
    try {
      const msg = await saveFence(props.commandsApiBase, draft, props.existing ?? null);
      if (msg) setSaveError(msg);
      else props.onSaved();
    } catch {
      setSaveError('Not saved: the commands service could not be reached.');
    } finally {
      setSaving(false);
    }
  };

  const vehicleOptions = props.vehicles.map((v) => ({ label: v.label, value: v.id }));
  const selectedVehicle = vehicleOptions.find((o) => o.value === draft.vehicleId) ?? null;
  const points = draft.polygon?.length ?? 0;

  return (
    <SpaceBetween size="s">
      <Box variant="h3">{props.existing ? 'Edit fence' : 'New fence'}</Box>
      <FormField label="Name" errorText={err('name')}>
        <Input value={draft.name} onChange={({ detail }) => setBase((d) => ({ ...d, name: detail.value }))} placeholder="Depot North" />
      </FormField>

      <FormField label="Applies to" errorText={err('scope')}>
        <SegmentedControl
          selectedId={draft.scope === 'vehicle' ? 'vehicle' : 'fleet'}
          onChange={({ detail }) =>
            setBase((d) =>
              detail.selectedId === 'fleet'
                ? { ...d, scope: 'fleet', fleetId: props.fleetId ?? undefined, vehicleId: undefined }
                : { ...d, scope: 'vehicle', fleetId: undefined },
            )
          }
          options={[
            { id: 'fleet', text: props.fleetName ? `Fleet: ${props.fleetName}` : 'The picked fleet' },
            { id: 'vehicle', text: 'One vehicle' },
          ]}
        />
      </FormField>
      {draft.scope === 'fleet' && !draft.fleetId && <Box color="text-status-warning">Pick a fleet in the fleet filter first.</Box>}
      {draft.scope === 'vehicle' && (
        <FormField label="Vehicle">
          <Select
            selectedOption={selectedVehicle}
            onChange={({ detail }) => setBase((d) => ({ ...d, vehicleId: detail.selectedOption.value }))}
            options={vehicleOptions}
            filteringType="auto"
            placeholder="Pick a vehicle"
          />
        </FormField>
      )}

      <FormField label="Kind (optional)" errorText={err('kind')}>
        <Select
          selectedOption={draft.kind ? { label: draft.kind, value: draft.kind } : { label: 'None', value: '' }}
          onChange={({ detail }) => setBase((d) => ({ ...d, kind: detail.selectedOption.value || undefined }))}
          options={[{ label: 'None', value: '' }, ...FLEET_KINDS.map((k) => ({ label: k, value: k }))]}
        />
      </FormField>

      <FormField label="Shape" errorText={err('shape')}>
        <SegmentedControl
          selectedId={draft.shape === 'polygon' ? 'polygon' : 'circle'}
          onChange={({ detail }) => setBase((d) => ({ ...d, shape: detail.selectedId as 'circle' | 'polygon' }))}
          options={[{ id: 'circle', text: 'Circle' }, { id: 'polygon', text: 'Polygon' }]}
        />
      </FormField>
      {draft.shape === 'circle' ? (
        <>
          <FormField label="Center" errorText={err('center')}>
            <Box>
              {Number.isFinite(draft.centerLat) && Number.isFinite(draft.centerLng)
                ? `${(draft.centerLat as number).toFixed(5)}, ${(draft.centerLng as number).toFixed(5)}`
                : 'Click the map to place the center.'}
            </Box>
          </FormField>
          <FormField label="Radius" errorText={err('radiusKm')} constraintText={`From ${formatDistanceKm(0.05, 2)} to ${formatDistanceKm(100, 0)}`}>
            <Input type="number" value={radiusText} onChange={({ detail }) => setRadiusText(detail.value)} />
          </FormField>
        </>
      ) : (
        <FormField label="Points" errorText={points > 0 ? errors.polygon : undefined} constraintText="Click the map to add each point (3 to 100).">
          <SpaceBetween size="xs" direction="horizontal">
            <Box>{points} point{points === 1 ? '' : 's'}</Box>
            <Button variant="inline-link" disabled={points === 0} onClick={() => setBase((d) => ({ ...d, polygon: (d.polygon ?? []).slice(0, -1) }))}>
              Undo point
            </Button>
            <Button variant="inline-link" disabled={points === 0} onClick={() => setBase((d) => ({ ...d, polygon: [] }))}>
              Clear
            </Button>
          </SpaceBetween>
        </FormField>
      )}

      <FormField label="Alert me on" errorText={err('rules')}>
        <SpaceBetween size="xs">
          {offeredRuleTypes(props.existing?.rules).map((type) => {
            const f = forms[type];
            // a ticked box stays enabled after a switch to the fleet, so it can be unticked (review arrival-offer c1 W1)
            const disabled = type === 'arrival' && draft.scope !== 'vehicle' && !f.enabled;
            return (
              <SpaceBetween size="xxs" key={type}>
                <Checkbox checked={f.enabled} disabled={disabled} onChange={({ detail }) => setRule(type, { enabled: detail.checked })}>
                  {RULE_LABELS[type]}
                </Checkbox>
                {f.enabled && (
                  <FormField
                    errorText={ruleErr(type)}
                    constraintText={type === 'arrival'
                      ? 'Alerts at the end time if the car was never inside the fence between start and end (at most 12 hours). After you save the fence, windows are skipped until the car next reports.'
                      : undefined}
                  >
                    <SpaceBetween size="xxs">
                      {type === 'dwell' && (
                        <Input type="number" value={f.minutes} onChange={({ detail }) => setRule(type, { minutes: detail.value })} ariaLabel="Minutes" />
                      )}
                      {type === 'speed' && (
                        <Input type="number" value={f.limit} onChange={({ detail }) => setRule(type, { limit: detail.value })} ariaLabel={`Limit (${speedUnit})`} />
                      )}
                      {type !== 'arrival' && (
                        <Checkbox checked={f.hoursOn} onChange={({ detail }) => setRule(type, { hoursOn: detail.checked })}>
                          Only during set hours
                        </Checkbox>
                      )}
                      {(type === 'arrival' || f.hoursOn) && (
                        <SpaceBetween size="xxs" direction="horizontal">
                          <Multiselect
                            selectedOptions={DAY_OPTIONS.filter((o) => f.days.includes(o.value))}
                            onChange={({ detail }) => setRule(type, { days: detail.selectedOptions.map((o) => String(o.value)) })}
                            options={DAY_OPTIONS}
                            placeholder="Days"
                          />
                          <Input value={f.start} onChange={({ detail }) => setRule(type, { start: detail.value })} ariaLabel="Start (HH:MM)" />
                          <Input value={f.end} onChange={({ detail }) => setRule(type, { end: detail.value })} ariaLabel="End (HH:MM)" />
                        </SpaceBetween>
                      )}
                    </SpaceBetween>
                  </FormField>
                )}
              </SpaceBetween>
            );
          })}
        </SpaceBetween>
      </FormField>

      <FormField label="Time zone" errorText={err('timezone')} constraintText="Used for set hours and arrival windows.">
        <Input value={draft.timezone ?? ''} onChange={({ detail }) => setBase((d) => ({ ...d, timezone: detail.value }))} />
      </FormField>

      {saveError && <Alert type="error">{saveError}</Alert>}
      <SpaceBetween size="xs" direction="horizontal">
        <Button variant="primary" loading={saving} onClick={save}>
          {props.existing ? 'Save changes' : 'Create fence'}
        </Button>
        <Button variant="link" onClick={props.onCancel}>
          Cancel
        </Button>
      </SpaceBetween>
    </SpaceBetween>
  );
}
