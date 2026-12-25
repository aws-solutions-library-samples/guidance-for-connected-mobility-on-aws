import React, { useState, useEffect } from 'react';
import {
  Table, Box, Header, Button, SpaceBetween, StatusIndicator, Modal,
  KeyValuePairs, Pagination, TextFilter, Select, Tabs, FormField,
  Input, Textarea, Multiselect, ColumnLayout, Alert, Toggle,
} from '@cloudscape-design/components';
import { getDataProcessingApiEndpoint, getRuntimeConfig } from '../../config/api';
import { authFetch } from '../../utils/authFetch';
import CreateCampaignWizard from '../commons/CreateCampaignWizard';
import { perCarSyncRows } from './campaignSyncStatus';
import { scheduleLabel, scheduleStateText, scheduleStatusType } from '../commons/campaign-schedule';
import { validateMinInterval } from './campaignCondition';
import { schemeSummary, optionsText, partitionsText } from '../commons/campaign-condition/campaignOptionsText';
import ConditionBuilder from '../commons/campaign-condition/ConditionBuilder';
import AlarmTriggerBuilder from '../commons/campaign-condition/AlarmTriggerBuilder';
import { ConditionExpressionEditor } from '../commons/campaign-condition/ConditionExpressionEditor';
import {
  initialConditionState,
  effectiveExpression,
  withTriggerNamesSignal,
  triggerNamesSignalError,
  conditionSubmitError,
  type ConditionState,
} from '../commons/campaign-condition/conditionSection';
import EventCaptureOptions from '../commons/campaign-condition/EventCaptureOptions';
import {
  defaultEventCapture,
  eventCaptureSchemeFields,
  eventCaptureError,
  mergeSignalOptions,
  type AgentFeatures,
  type EventCaptureValue,
  type FetchEntry,
  formatFetchEntry,
  FWE_MIN_FETCH_INTERVAL_MS,
} from '../commons/campaign-condition/eventCaptureFields';
import StoreAndForwardPartitions from '../commons/campaign-condition/StoreAndForwardPartitions';
import {
  defaultSnf,
  snfSchemeFields,
  snfError,
  type SnfValue,
} from '../commons/campaign-condition/snfFields';
import {
  eventCaptureFromScheme,
  snfFromScheme,
} from '../commons/campaign-condition/schemeToForm';
import EstimatePanel from '../commons/campaign-condition/EstimatePanel';

const api = () => getDataProcessingApiEndpoint().replace(/\/$/, '');
const mainApi = () => getRuntimeConfig().apiEndpoint;

/** Stringify an object with keys sorted at every level (for key-order-independent comparison). */
function sortedStringify(val: unknown): string {
  if (typeof val !== 'object' || val === null) return JSON.stringify(val);
  if (Array.isArray(val)) return '[' + val.map(sortedStringify).join(',') + ']';
  const keys = Object.keys(val as object).sort();
  return '{' + keys.map(k => JSON.stringify(k) + ':' + sortedStringify((val as Record<string, unknown>)[k])).join(',') + '}';
}

interface CarCountByModel {
  modelManifestName: string;
  cars: number;
  byStatus: Record<string, number>;
  byReason: Record<string, number>;
}

/** Returns the "Vehicle models" display label for a campaign. */
function vehicleModelsLabel(c: { restrictToDecoderManifest?: string | null; decoderManifestId?: string }): string {
  if (c.restrictToDecoderManifest) return `Only cars using ${c.restrictToDecoderManifest}`;
  // Retire D8: absent = All models; any other legacy value (the retired baseline included) is not sent.
  if (!c.decoderManifestId || !c.decoderManifestId.trim()) return 'All models';
  return `Legacy manifest ${c.decoderManifestId} (not sent; set a model restriction)`;
}

interface Campaign {
  campaignId: string;
  campaignName: string;
  status: string;
  targetArn: string;
  decoderManifestId?: string;
  restrictToDecoderManifest?: string | null;
  description?: string;
  collectionScheme?: any;
  signalsToCollect?: number[];
  eventRef?: string;
  createdAt?: string;
  syncStatus?: string;
  syncId?: string;
  syncIdSince?: number;
  carSyncSince?: number;
  carSyncId?: string;
  syncReason?: string;
  lastCheckinAt?: number;
  undecodableSignals?: number[];
  /** T6.1b: fetch queries for DTC data. */
  signalsToFetch?: FetchEntry[];
  /** Spec 2026-12-23-campaign-schedule: epoch seconds; absent = default (start when assigned / no expiry). */
  startTime?: number;
  expiryTime?: number;
  scheduleState?: string;
  carSync?: Record<string, {
    syncStatus?: string;
    carSyncSince?: number;
    carSyncId?: string;
    syncReason?: string;
    lastCheckinAt?: number;
    undecodableSignals?: number[];
  }>;
}

interface TemplateRow extends Campaign {
  vehicleCount: number;
}

const statusType = (s: string): 'success' | 'warning' | 'info' | 'stopped' | 'loading' => {
  switch (s) {
    case 'RUNNING': return 'success';
    case 'SUSPENDED': return 'stopped';
    case 'WAITING_FOR_APPROVAL': return 'warning';
    case 'CREATING': return 'loading';
    case 'ACTIVE': return 'info';
    default: return 'info';
  }
};

const schemeLabel = (cs: any, sigMap?: Record<number, any>) => {
  const names: Record<number, string> = {};
  if (sigMap) {
    for (const [k, v] of Object.entries(sigMap)) {
      if ((v as any)?.signal_name) names[Number(k)] = (v as any).signal_name;
    }
  }
  return schemeSummary(cs ?? {}, names);
};

// Signal IDs a save merges into signalsToCollect for Read DTCs entries (F6): only properly-shaped entries
// (with params); old-format stored entries without params contribute nothing.
const fetchEntrySignalIds = (entries: readonly FetchEntry[]): number[] =>
  entries.filter(e => Array.isArray((e as any).params)).map(e => Number(e.signalId));

const sortedIdSet = (ids: readonly unknown[]): number[] =>
  Array.from(new Set(ids.map(id => Number(id)))).sort((a, b) => a - b);

const CampaignViewer: React.FC = () => {
  const [templates, setTemplates] = useState<TemplateRow[]>([]);
  const [allCampaigns, setAllCampaigns] = useState<Campaign[]>([]);
  const [loading, setLoading] = useState(true);
  const [selected, setSelected] = useState<TemplateRow | null>(null);
  const [showDetail, setShowDetail] = useState(false);
  const [schemeDetail, setSchemeDetail] = useState<any>(null);
  const [showWizard, setShowWizard] = useState(false);
  const [showAssign, setShowAssign] = useState(false);
  const [assignMode, setAssignMode] = useState('vehicles');
  const [vehicles, setVehicles] = useState<any[]>([]);
  const [fleets, setFleets] = useState<any[]>([]);
  const [selectedVehicles, setSelectedVehicles] = useState<any[]>([]);
  const [selectedFleet, setSelectedFleet] = useState<any>(null);
  const [assigning, setAssigning] = useState(false);
  const [signalPage, setSignalPage] = useState(1);
  const [signalFilter, setSignalFilter] = useState('');
  const [signalMap, setSignalMap] = useState<Record<number, any>>({});
  const [carCountsByModel, setCarCountsByModel] = useState<CarCountByModel[]>([]);
  // S-stale: per-open token for carCountsByModel fetch; async callback drops its result
  // when the user has opened a different campaign before the response lands.
  const carCountsTokenRef = React.useRef(0);
  const PAGE_SIZE = 20;

  // ── Edit-template form state ──────────────────────────────────────────────
  const [showEdit, setShowEdit] = useState(false);
  const [editDesc, setEditDesc] = useState('');
  const [editManifest, setEditManifest] = useState<any>(null);
  const [editSchemeType, setEditSchemeType] = useState<string>('TIME_BASED');
  const [editPeriodMs, setEditPeriodMs] = useState('10000');

  // Condition state — drives the three-tab builder (Group 7)
  const [editConditionState, setEditConditionState] = useState<ConditionState>(() =>
    initialConditionState(undefined, ''),
  );
  const [editConditionDirty, setEditConditionDirty] = useState(false);

  // Trigger mode / interval (condition-based extras; dirty tracked with editConditionDirty)
  const [editTriggerMode, setEditTriggerMode] = useState<any>({ value: 'RISING_EDGE', label: 'Rising Edge' });
  const [editMinIntervalMs, setEditMinIntervalMs] = useState('1000');

  // Event capture
  const [editCapture, setEditCapture] = useState<EventCaptureValue>(defaultEventCapture);
  const [editCaptureDirty, setEditCaptureDirty] = useState(false);

  // Store and forward
  const [editSnfValue, setEditSnfValue] = useState<SnfValue>(defaultSnf);
  const [editSnfDirty, setEditSnfDirty] = useState(false);

  // Diagnostics mode (feature: include_active_dtcs)
  const [editDiagnosticsMode, setEditDiagnosticsMode] = useState(false);
  const [editDiagnosticsDirty, setEditDiagnosticsDirty] = useState(false);

  // T6.1b: signalsToFetch edit state
  const [editFetchEntries, setEditFetchEntries] = useState<FetchEntry[]>([]);
  const [editFetchDirty, setEditFetchDirty] = useState(false);
  const [editFetchPendingEcu, setEditFetchPendingEcu] = useState(1);
  const [editFetchPendingSubFunc, setEditFetchPendingSubFunc] = useState(2);
  const [editFetchPendingType, setEditFetchPendingType] = useState<'time' | 'condition'>('time');
  const [editFetchPendingSecs, setEditFetchPendingSecs] = useState('30');
  const [editFetchPendingExpr, setEditFetchPendingExpr] = useState('');
  const [editFetchPendingTrigMode, setEditFetchPendingTrigMode] = useState<'RISING_EDGE' | 'ALWAYS'>('RISING_EDGE');

  // Agent features (loaded once per form open)
  const [editFeatures, setEditFeatures] = useState<AgentFeatures | null>(null);
  const [editFeaturesLoadFailed, setEditFeaturesLoadFailed] = useState(false);

  // Stored collection scheme (verbatim, for no-op sections)
  const [editStoredScheme, setEditStoredScheme] = useState<any>(null);
  // Stored expression text (verbatim) and the builder shape seeded from /validate.
  // When the condition section emits the same expression it emitted when seeded,
  // the stored text is sent, so a non-canonical stored expression is kept
  // (e.g. "signal(7)>0" must not become "signal(7) > 0").
  const [editStoredExpression, setEditStoredExpression] = useState('');
  const [editSeededBuilderShape, setEditSeededBuilderShape] = useState<unknown>(null);

  // S&F save confirmation modal.
  // W-stale: we do NOT store a pendingPutBody; instead we re-run handleEdit at
  // confirm time (skipSnfConfirmRef=true) so the body is always built from the
  // current form state at the moment the operator clicks "Delete stored data and save".
  const [showSnfConfirm, setShowSnfConfirm] = useState(false);
  const skipSnfConfirmRef = React.useRef(false);

  // Signal selection
  const [editSignals, setEditSignals] = useState<any[]>([]);
  // Decoder manifests
  const [editDecoderManifests, setEditDecoderManifests] = useState<any[]>([]);
  // Result / error
  const [editResult, setEditResult] = useState<any>(null);
  const [editError, setEditError] = useState('');
  const [editSubmitting, setEditSubmitting] = useState(false);

  // W2: Per-open token, which drops a /validate answer or a PUT response that lands after
  // the form was reopened, and dirty-state mirrors (readable from async callbacks without
  // stale closure values).
  const editOpenTokenRef = React.useRef(0);
  const editConditionDirtyRef = React.useRef(false);
  const editSnfDirtyRef = React.useRef(false);

  const load = () => {
    setLoading(true);
    authFetch(`${api()}/campaigns`)
      .then(r => r.json())
      .then(data => {
        const all: Campaign[] = data.campaigns || [];
        const tpls = all.filter(c => c.targetArn === 'template');
        const assigns = all.filter(c => c.targetArn !== 'template');
        const counts: Record<string, number> = {};
        assigns.forEach(a => { counts[a.campaignName] = (counts[a.campaignName] || 0) + 1; });
        setTemplates(tpls.map(t => ({ ...t, vehicleCount: counts[t.campaignName] || 0 })));
        setAllCampaigns(all);
        setLoading(false);
      })
      .catch(() => setLoading(false));
  };

  useEffect(() => {
    load();
    authFetch(`${mainApi()}api/v1/signal-catalog`).then(r => r.json())
      .then(d => {
        const m: Record<number, any> = {};
        (d.signals || []).forEach((s: any) => { m[s.signal_id] = s; });
        setSignalMap(m);
      }).catch(() => {});
  }, []);

  const viewCampaign = (c: TemplateRow) => {
    setSelected(c);
    setShowDetail(true);
    setSchemeDetail(null);
    setCarCountsByModel([]);
    setSignalPage(1);
    setSignalFilter('');
    authFetch(`${api()}/campaigns/collection-scheme?name=${c.campaignId}`)
      .then(r => r.json())
      .then(data => setSchemeDetail(data.collectionScheme || null))
      .catch(() => {});
    // S-stale: increment token so responses for a previously-opened campaign are dropped.
    const myToken = ++carCountsTokenRef.current;
    void (async () => {
      try {
        const r = await authFetch(`${api()}/campaigns?name=${encodeURIComponent(c.campaignName)}`);
        const data = await r.json();
        if (carCountsTokenRef.current === myToken) {
          setCarCountsByModel(data.carCountsByModel ?? []);
        }
      } catch { /* carCountsByModel stays empty */ }
    })();
  };

  const openAssign = () => {
    setShowAssign(true);
    setSelectedVehicles([]);
    setSelectedFleet(null);
    setAssignMode('vehicles');
    if (vehicles.length === 0) {
      authFetch(`${mainApi()}api/v1/vehicles?limit=200`).then(r => r.json())
        .then(d => setVehicles(d.vehicles || [])).catch(() => {});
    }
    if (fleets.length === 0) {
      authFetch(`${mainApi()}api/v1/fleets`).then(r => r.json())
        .then(d => setFleets(d.fleets || [])).catch(() => {});
    }
  };

  // ── Signal catalog helpers ─────────────────────────────────────────────────

  /**
   * W2: OBD-filtered signal list (fail-closed: obd_pids must be === true). Used by every picker.
   * OBD IDs are 1000-1255 and 2000-6095, inclusive (spec 2026-12-07-vss-6-1-signal-alignment D9,
   * deployment/config/obd/obd_default_block.json).
   */
  const isObdSignalId = (id: number) => (id >= 1000 && id <= 1255) || (id >= 2000 && id <= 6095);
  const visibleEditSignals = Object.values(signalMap).filter(
    (s: any) => editFeatures?.features?.obd_pids === true || !isObdSignalId(s.signal_id),
  );

  /** Signal options in {value, label} format for ConditionBuilder / AlarmTriggerBuilder */
  const builderSignalOptions = visibleEditSignals.map((s: any) => ({
    value: String(s.signal_id),
    label: `${s.signal_name} (${s.signal_id})`,
  }));

  /** Signal catalog as a flat array for conditionSection helpers */
  const sigCatalog = Object.values(signalMap).map((s: any) => ({
    signal_id: s.signal_id as number,
    vss_path: (s.vss_path as string) || '',
  }));

  // ── Edit template ─────────────────────────────────────────────────────────

  const openEdit = () => {
    if (!selected) return;

    const cs = selected.collectionScheme ?? {};
    const storedExpr = (cs.conditionExpression || '').trim();
    const schType = cs.type || 'TIME_BASED';

    // W2: increment per-open token; async callbacks compare against this value
    editOpenTokenRef.current += 1;
    const myToken = editOpenTokenRef.current;

    // Seed state from stored scheme immediately (before async calls complete)
    setEditDesc(selected.description || '');
    // 2c: use restrictToDecoderManifest (the pin); no pin = All models (null).
    const currentPin = selected.restrictToDecoderManifest ?? null;
    setEditManifest(
      currentPin
        ? { value: currentPin, label: `Only cars using ${currentPin}` }
        : { value: null, label: 'All models' },
    );
    setEditStoredScheme(cs);
    setEditSchemeType(schType);
    setEditStoredExpression(storedExpr);
    setEditSeededBuilderShape(null); // set after /validate returns
    setEditPeriodMs(String(cs.periodMs ?? 10000));
    setEditTriggerMode(
      cs.triggerMode === 'ALWAYS'
        ? { value: 'ALWAYS', label: 'Always' }
        : { value: 'RISING_EDGE', label: 'Rising Edge' },
    );
    setEditMinIntervalMs(String(cs.minimumIntervalMs ?? 1000));

    // Seed condition in expression mode (validate will upgrade to builder if tree fits)
    setEditConditionState(initialConditionState(undefined, storedExpr));
    setEditConditionDirty(false); editConditionDirtyRef.current = false;

    // Seed capture and S&F from stored scheme
    setEditCapture(eventCaptureFromScheme(cs));
    setEditCaptureDirty(false);
    setEditSnfValue(snfFromScheme(cs));
    setEditSnfDirty(false); editSnfDirtyRef.current = false;

    // Seed diagnostics mode from stored scheme
    setEditDiagnosticsMode(cs.diagnosticsMode === 'SEND_ACTIVE_DTCS');
    setEditDiagnosticsDirty(false);

    // T6.1b: seed fetch entries from stored campaign
    setEditFetchEntries(selected.signalsToFetch ?? []);
    setEditFetchDirty(false);
    setEditFetchPendingEcu(1);
    setEditFetchPendingSubFunc(2);
    setEditFetchPendingType('time');
    setEditFetchPendingSecs('30');
    setEditFetchPendingExpr('');
    setEditFetchPendingTrigMode('RISING_EDGE');

    // Reset agent features
    setEditFeatures(null);
    setEditFeaturesLoadFailed(false);

    const sigIds: number[] = Array.from(new Set(selected.signalsToCollect || []));
    setEditSignals(
      sigIds.map(id => ({
        value: String(id),
        label: signalMap[id]?.signal_name
          ? `${signalMap[id].signal_name} (${signalMap[id].signal_group || ''})`
          : `signal_${id}`,
      })),
    );

    setEditResult(null);
    setEditError('');
    setShowSnfConfirm(false);
    skipSnfConfirmRef.current = false;
    setShowDetail(false);
    setShowEdit(true);

    // Load decoder manifests
    if (editDecoderManifests.length === 0) {
      authFetch(`${api()}/decoder-manifests`).then(r => r.json())
        .then(d => setEditDecoderManifests(d.decoderManifests || d.manifests || []))
        .catch(() => {});
    }

    // Load agent features
    authFetch(`${api()}/campaigns/agent-features`)
      .then(r => {
        if (!r.ok) { setEditFeaturesLoadFailed(true); return null; }
        return r.json();
      })
      .then(d => {
        if (!d) return;
        if (d && typeof d === 'object' && 'features' in d) {
          setEditFeatures(d as AgentFeatures);
        } else {
          setEditFeaturesLoadFailed(true);
        }
      })
      .catch(() => setEditFeaturesLoadFailed(true));

    // W1: POST validate for CONDITION_BASED schemes, or any scheme with dataPartitions
    // (TIME_BASED S&F campaigns need uploadTrees too).
    // Always include campaignName; include eventRef when the row has one.
    const hasPartitions = Array.isArray(cs.dataPartitions) && cs.dataPartitions.length > 0;
    if (schType === 'CONDITION_BASED' || hasPartitions) {
      const validateBody: Record<string, unknown> = {
        campaignName: selected.campaignName,
        collectionScheme: cs,
        signalsToCollect: selected.signalsToCollect ?? [],
        ...(selected.restrictToDecoderManifest
          ? { restrictToDecoderManifest: selected.restrictToDecoderManifest }
          : {}),
      };
      if (selected.eventRef) {
        validateBody.eventRef = selected.eventRef;
      }
      authFetch(`${api()}/campaigns/validate`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(validateBody),
      })
        .then(r => (r.ok ? r.json() : null))
        .then(data => {
          // W2: drop stale responses (form closed/reopened for a different campaign)
          if (editOpenTokenRef.current !== myToken) return;
          if (!data) return;
          const tree = data.tree;
          const uploadTrees = (data.partitions ?? []).map((p: any) => p.uploadTree);
          // W2: only re-seed condition if the section hasn't been touched yet
          if (!editConditionDirtyRef.current) {
            setEditConditionState(initialConditionState(tree, storedExpr));
            // Remember the seeded builder shape so we can detect a "net no-op"
            // condition edit and preserve the stored expression text verbatim.
            setEditSeededBuilderShape(tree);
          }
          // W2: only re-seed S&F if that section hasn't been touched yet
          if (!editSnfDirtyRef.current) {
            setEditSnfValue(snfFromScheme(cs, uploadTrees));
          }
        })
        .catch(() => {});
    }
  };

  // ── Execute PUT (called directly or after S&F confirmation) ───────────────

  const executePut = async (putBody: Record<string, unknown>) => {
    const openToken = editOpenTokenRef.current;
    setEditSubmitting(true);
    setEditError('');
    try {
      const res = await authFetch(`${api()}/campaigns`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(putBody),
      });
      const data = await res.json();
      if (editOpenTokenRef.current !== openToken) { setEditSubmitting(false); load(); return; }
      if (!res.ok) {
        const msgs: string[] =
          Array.isArray(data.errors) && data.errors.length > 0
            ? data.errors.map((e: any) => e.message || e.code || String(e))
            : [data.error || `Update failed (${res.status})`];
        setEditError(msgs.join(' | '));
      } else {
        setEditResult(data);
        // Update the baseline so a second Save compares against what was just saved.
        if (data.collectionScheme !== undefined || putBody.collectionScheme !== undefined) {
          const updatedCs = (putBody.collectionScheme ?? selected?.collectionScheme) as any;
          setSelected(prev =>
            prev
              ? {
                  ...prev,
                  description: putBody.description as string,
                  collectionScheme: updatedCs ?? prev.collectionScheme,
                  signalsToCollect: putBody.signalsToCollect as number[] ?? prev.signalsToCollect,
                  signalsToFetch: putBody.signalsToFetch as FetchEntry[] ?? prev.signalsToFetch,
                  // 2c: track restrictToDecoderManifest (null = All models)
                  restrictToDecoderManifest: 'restrictToDecoderManifest' in putBody
                    ? putBody.restrictToDecoderManifest as string | null
                    : prev.restrictToDecoderManifest,
                }
              : prev,
          );
        } else {
          // description-only path
          setSelected(prev =>
            prev ? { ...prev, description: putBody.description as string } : prev,
          );
        }
        setEditStoredScheme(putBody.collectionScheme ?? editStoredScheme);
        load();
      }
    } catch (e: any) {
      // A failure that lands after the form was closed belongs to the earlier campaign, not the open one.
      if (editOpenTokenRef.current === openToken) setEditError(e.message || 'Network error');
    }
    setEditSubmitting(false);
  };

  // ── Save handler ──────────────────────────────────────────────────────────

  // Builds the edit save's collectionScheme and signalsToCollect from the edit state (no checks, no I/O).
  // Shared by handleEdit and the estimate panel, so the estimate prices exactly what a save would send.
  const buildEditScheme = () => {
    // Signals (deduplicated)
    const baseCollected = Array.from(new Set(editSignals.map((s: any) => Number(s.value))));
    // In alarms mode, add the MRET signal (same as wizard)
    const enrichedCollected = withTriggerNamesSignal(baseCollected, editConditionState, sigCatalog);
    const collectedIds = enrichedCollected.map(id => Number(id));

    // ── W6: Build newScheme always (value-based content comparison) ───────────
    // Start with the stored scheme; overlay each dirty section.
    // Sections the operator didn't touch are carried verbatim.
    let newScheme: Record<string, unknown> = { ...(editStoredScheme ?? {}) };

    if (editConditionDirty) {
      if (editSchemeType === 'TIME_BASED') {
        newScheme.type = 'TIME_BASED';
        newScheme.periodMs = Number(editPeriodMs);
        delete newScheme.conditionExpression;
        delete newScheme.triggerMode;
        delete newScheme.minimumIntervalMs;
        delete newScheme.postTriggerCollectionDuration;
      } else {
        newScheme.type = 'CONDITION_BASED';
        // Stored-text rule: if the builder's current output equals what /validate seeded
        // (operator made a net-zero change), send the original stored expression so
        // non-canonical forms are preserved verbatim.
        const rawExpr = effectiveExpression(editConditionState);
        const seededExpr = editSeededBuilderShape !== null
          ? effectiveExpression(initialConditionState(editSeededBuilderShape, editStoredExpression))
          : null;
        newScheme.conditionExpression =
          seededExpr !== null && rawExpr === seededExpr ? editStoredExpression : rawExpr;
        newScheme.triggerMode = editTriggerMode?.value ?? 'RISING_EDGE';
        newScheme.minimumIntervalMs = Number(editMinIntervalMs);
        delete newScheme.periodMs;
      }
    }

    if (editCaptureDirty) {
      delete newScheme.postTriggerCollectionDuration;
      delete newScheme.spoolingMode;
      delete newScheme.compression;
      const capFields = eventCaptureSchemeFields(editCapture, editSchemeType, collectedIds);
      const { signalOptions: capSigOpts, ...otherCapFields } = capFields;
      Object.assign(newScheme, otherCapFields);
      if (capSigOpts && Object.keys(capSigOpts).length > 0) {
        const existing = (newScheme.signalOptions ?? {}) as Record<string, Record<string, unknown>>;
        newScheme.signalOptions = mergeSignalOptions(
          existing,
          capSigOpts as Record<string, Record<string, unknown>>,
        );
      }
    }

    if (editSnfDirty) {
      const snfResult = snfSchemeFields(editSnfValue, collectedIds);
      if (snfResult.dataPartitions) {
        newScheme.dataPartitions = snfResult.dataPartitions;
      } else {
        delete newScheme.dataPartitions;
      }
      const rawExisting = (newScheme.signalOptions ?? {}) as Record<string, Record<string, unknown>>;
      const stripped: Record<string, Record<string, unknown>> = {};
      for (const [k, v] of Object.entries(rawExisting)) {
        const { dataPartitionId: _, ...rest } = v as Record<string, unknown> & { dataPartitionId?: unknown };
        if (Object.keys(rest).length > 0) stripped[k] = rest;
      }
      const newSnfSigOpts = (snfResult.signalOptions ?? {}) as Record<string, Record<string, unknown>>;
      const merged = mergeSignalOptions(stripped, newSnfSigOpts);
      if (Object.keys(merged).length > 0) {
        newScheme.signalOptions = merged;
      } else {
        delete newScheme.signalOptions;
      }
    }

    // Diagnostics mode (feature: include_active_dtcs)
    if (editDiagnosticsDirty) {
      if (editDiagnosticsMode) {
        newScheme.diagnosticsMode = 'SEND_ACTIVE_DTCS';
      } else {
        delete newScheme.diagnosticsMode;
      }
    }

    // W3: Drop signalOptions entries for signals no longer collected.
    // Server refuses PUT with SIGNAL_OPTION_NOT_COLLECTED if stale keys remain.
    if (newScheme.signalOptions && typeof newScheme.signalOptions === 'object') {
      const prunedOpts: Record<string, Record<string, unknown>> = {};
      for (const [k, v] of Object.entries(newScheme.signalOptions as Record<string, unknown>)) {
        if (collectedIds.includes(Number(k))) {
          prunedOpts[k] = v as Record<string, unknown>;
        }
      }
      if (Object.keys(prunedOpts).length > 0) {
        newScheme.signalOptions = prunedOpts;
      } else {
        delete newScheme.signalOptions;
      }
    }
    return { newScheme, collectedIds };
  };

  const handleEdit = async () => {
    const snfConfirmed = skipSnfConfirmRef.current;
    skipSnfConfirmRef.current = false;
    if (!selected) return;
    // 2c: null means "All models" — always valid; no manifest-required guard needed.

    const { newScheme, collectedIds } = buildEditScheme();

    // ── W6: Value-based content check (replaces dirty-flag check) ────────────
    // If scheme, signals and manifest all deep-equal what was loaded, this is a
    // description-only save — no content change, no assignment-row rewrite.
    // 2c: compare pins (restrictToDecoderManifest); no pin = All models = null.
    const currentPin = selected.restrictToDecoderManifest ?? null;
    const manifestSame = (editManifest?.value ?? null) === currentPin;
    // Both sides include the Read DTCs signals: the PUT merges each fetch entry's signalId into
    // signalsToCollect (F6, below), the stored row carries it there, and the multiselect may not show it.
    // Comparing the multiselect alone made every Save after adding a query a content PUT, which rewrites
    // every assignment row (issue 2026-12-07-campaign-edit-second-save-rewrites-rows).
    const curSigs = sortedIdSet([
      ...editSignals.map((s: any) => Number(s.value)),
      ...fetchEntrySignalIds(editFetchEntries),
    ]);
    const origSigs = sortedIdSet([
      ...(selected.signalsToCollect ?? []),
      ...fetchEntrySignalIds(selected.signalsToFetch ?? []),
    ]);
    const sigsSame = JSON.stringify(origSigs) === JSON.stringify(curSigs);
    // W6: compare scheme values regardless of key order (key order changes when a
    // section is rebuilt even if the values are identical). sortedStringify recurses
    // through the object and serialises keys in sorted order at every level.
    const schemeEqual = sortedStringify(newScheme) === sortedStringify(editStoredScheme ?? {});
    // C3: compare fetch entries by value so a fetch-only add/remove is not lost.
    const origFetch = selected.signalsToFetch ?? [];
    const fetchSame = sortedStringify(editFetchEntries) === sortedStringify(origFetch);
    const contentUnchanged = schemeEqual && manifestSame && sigsSame && fetchSame;

    // ── Suggestion P2-INVALID: validate dirty sections BEFORE the value-based
    // content check. A dirty field that fails validation (e.g. post-trigger -5)
    // must show an error rather than being silently dropped by the content check.
    const preCheckErrors: string[] = [];

    if (editConditionDirty) {
      if (editSchemeType === 'CONDITION_BASED') {
        const condErr = conditionSubmitError(editConditionState);
        if (condErr) preCheckErrors.push(condErr);
        const mretErr = triggerNamesSignalError(editConditionState, sigCatalog);
        if (mretErr) preCheckErrors.push(mretErr);
        const intervalErr = validateMinInterval(editMinIntervalMs);
        if (intervalErr) preCheckErrors.push(`Trigger interval: ${intervalErr}`);
      }
    }

    if (editCaptureDirty) {
      const capErr = eventCaptureError(editCapture, editSchemeType);
      if (capErr) preCheckErrors.push(capErr);
    }

    if (editSnfDirty) {
      const snfErr = snfError(editSnfValue, editFeatures?.storeAndForward?.maxPartitionBytes ?? 0);
      if (snfErr) preCheckErrors.push(snfErr);
    }

    if (preCheckErrors.length > 0) {
      setEditError(preCheckErrors.join(' | '));
      return;
    }

    if (contentUnchanged) {
      // W4: Wrap description-only path in try/catch with editSubmitting guard
      const putBody = { campaignId: selected.campaignId, description: editDesc };
      const descToken = editOpenTokenRef.current;
      setEditSubmitting(true);
      setEditError('');
      try {
        const res = await authFetch(`${api()}/campaigns`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(putBody),
        });
        const data = await res.json();
        if (editOpenTokenRef.current !== descToken) { setEditSubmitting(false); load(); return; }
        if (!res.ok) {
          const msgs: string[] =
            Array.isArray(data.errors) && data.errors.length > 0
              ? data.errors.map((e: any) => e.message || e.code || String(e))
              : [data.error || `Update failed (${res.status})`];
          setEditError(msgs.join(' | '));
        } else {
          setEditResult({ ...data, descriptionOnly: true });
          setSelected(prev => prev ? { ...prev, description: editDesc } : prev);
          load();
        }
      } catch (e: any) {
        if (editOpenTokenRef.current === descToken) setEditError(e.message || 'Network error');
      }
      setEditSubmitting(false);
      return;
    }

    // ── Content path: build PUT body field by field — now includes signalsToFetch (T6.1b)
    // F6: also merge fetched DTC_INFO signals into signalsToCollect when fetch entries exist.
    // Only include signal IDs from properly-shaped entries (those with params); old-format
    // stored rows that lack params should not pollute signalsToCollect.
    const fetchSignalIds = fetchEntrySignalIds(editFetchEntries);
    const finalCollectedIds = [
      ...collectedIds,
      ...fetchSignalIds.filter(id => !collectedIds.includes(id)),
    ];
    const putBody: Record<string, unknown> = {
      campaignId: selected.campaignId,
      description: editDesc,
      collectionScheme: newScheme,
      signalsToCollect: finalCollectedIds,
      // 2c: send restrictToDecoderManifest (null = clear pin / All models); never decoderManifestId.
      restrictToDecoderManifest: editManifest?.value ?? null,
      ...(editFetchDirty ? { signalsToFetch: editFetchEntries } : {}),
    };

    // ── Critical: S&F confirmation ────────────────────────────────────────────
    // Confirm when the stored scheme OR the new scheme has dataPartitions:
    // turning S&F off removes the user's stored data too.
    // Skip when already confirmed (operator clicked "Delete stored data and save").
    const storedHasSnf =
      Array.isArray((editStoredScheme as any)?.dataPartitions) &&
      ((editStoredScheme as any)?.dataPartitions as unknown[]).length > 0;
    const newHasSnf =
      Array.isArray((newScheme as any).dataPartitions) &&
      ((newScheme as any).dataPartitions as unknown[]).length > 0;
    if ((storedHasSnf || newHasSnf) && !snfConfirmed) {
      setShowSnfConfirm(true);
      return;
    }

    await executePut(putBody);
  };

  const handleAssign = async () => {
    if (!selected) return;
    setAssigning(true);
    try {
      const body: any = { campaignName: selected.campaignName };
      if (assignMode === 'fleet' && selectedFleet) {
        body.fleetId = selectedFleet.value;
      } else {
        const withoutVin = selectedVehicles.filter((v: any) => !v.vin);
        if (withoutVin.length > 0) {
          alert(
            `${withoutVin.length} selected vehicle(s) have no VIN on record and ` +
            `cannot be assigned: ${withoutVin.map((v: any) => v.vehicleId).join(', ')}`
          );
          setAssigning(false);
          return;
        }
        body.vehicles = selectedVehicles.map((v: any) => v.vin);
      }
      const res = await authFetch(`${api()}/campaigns/assign`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      });
      if (!res.ok) throw new Error((await res.json()).error || 'Assignment failed');
      const data = await res.json();
      setShowAssign(false);
      setShowDetail(false);
      load();
      const newly = data.assigned?.length || 0;
      const already = data.alreadyAssigned?.length || 0;
      const refused = data.rejected ?? [];
      // m5: show each skipped car's VIN and reason (not VIN alone)
      const skipped: Array<{ vehicleId: string; reason?: string; code?: string }> = data.skipped ?? [];
      const parts: string[] = [];
      if (newly > 0) parts.push(`Assigned to ${newly} vehicle(s)`);
      if (already > 0) parts.push(`${already} already had this campaign`);
      if (refused.length > 0) {
        parts.push(
          `${refused.length} refused: ${refused[0].reason ?? 'no reason given'}`
        );
      }
      skipped.forEach(s => {
        parts.push(`Skipped ${s.vehicleId}: ${s.reason ?? s.code ?? 'no reason given'}`);
      });
      if (parts.length === 0) parts.push('No vehicles were assigned');
      alert(parts.join('. ') + '.');
    } catch (e: any) { alert(e.message); }
    setAssigning(false);
  };

  // ── Alarms tab gate ───────────────────────────────────────────────────────
  const editAlarmsTabEnabled = editFeatures?.features?.custom_function_examples === true;
  const editAlarmsTabDisabledReason: string =
    editFeatures === null
      ? editFeaturesLoadFailed
        ? "Couldn't read this deployment's agent features"
        : 'Loading agent features…'
      : editFeatures?.reasons?.custom_function_examples ?? "Couldn't read this deployment's agent features";

  return (
    <>
      <Table loading={loading} resizableColumns
        header={
          <Header counter={`(${templates.length})`}
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                <Button variant="primary" onClick={() => setShowWizard(true)}>Create campaign</Button>
                <Button iconName="refresh" onClick={load} />
              </SpaceBetween>
            }>
            Campaigns
          </Header>
        }
        columnDefinitions={[
          { id: 'name', header: 'Campaign Name', cell: (c: TemplateRow) =>
            <Button variant="link" onClick={() => viewCampaign(c)}>{c.campaignName}</Button>, minWidth: 180, width: 260 },
          { id: 'type', header: 'Type', cell: (c: TemplateRow) =>
              c.collectionScheme?.type === 'CONDITION_BASED' ? 'Condition' : 'Time-based', minWidth: 100, width: 110 },
          { id: 'scheme', header: 'Collection Scheme', cell: (c: TemplateRow) => schemeLabel(c.collectionScheme, signalMap), minWidth: 150, width: 280 },
          { id: 'status', header: 'Status', cell: (c: TemplateRow) =>
            <StatusIndicator type={statusType(c.status)}>{c.status}</StatusIndicator>, minWidth: 100, width: 130 },
          { id: 'schedule', header: 'Schedule', cell: (c: TemplateRow) => {
            const sched = scheduleLabel(c);
            return (
              <div data-testid={`schedule-${c.campaignName}`}>
                <StatusIndicator type={scheduleStatusType(sched.state)}>{scheduleStateText(sched.state)}</StatusIndicator>
                <Box variant="small" color="text-status-inactive">{sched.text}</Box>
              </div>
            );
          }, minWidth: 150, width: 220 },
          { id: 'vehicles', header: 'Vehicles', cell: (c: TemplateRow) => c.vehicleCount, minWidth: 80, width: 90 },
          { id: 'signals', header: 'Signals', cell: (c: TemplateRow) => c.signalsToCollect?.length || 0, minWidth: 70, width: 80 },
          { id: 'eventRef', header: 'Event Ref', cell: (c: TemplateRow) => c.eventRef || '—', minWidth: 120, width: 180 },
          { id: 'desc', header: 'Description', cell: (c: TemplateRow) => c.description || '—', minWidth: 150 },
        ]}
        items={templates}
        empty={<Box textAlign="center"><b>No campaigns</b><br/>Create a campaign to get started.</Box>}
      />

      {/* Detail Modal */}
      <Modal visible={showDetail} onDismiss={() => setShowDetail(false)}
        header={selected?.campaignName} size="large"
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button data-testid="campaign-edit-btn" onClick={openEdit}>Edit</Button>
              <Button variant="primary" onClick={openAssign}>Assign vehicles</Button>
            </SpaceBetween>
          </Box>
        }>
        {selected && (
          <SpaceBetween size="l">
            {(() => {
              const names: Record<number, string> = {};
              for (const [k, v] of Object.entries(signalMap)) {
                if ((v as any)?.signal_name) names[Number(k)] = (v as any).signal_name;
              }
              const cs = selected.collectionScheme ?? {};
              const optLines = optionsText(cs, names);
              const partLines = partitionsText(cs, names);
              const baseItems: Array<{ label: string; value: React.ReactNode }> = [
                { label: 'Campaign ID', value: selected.campaignId },
                { label: 'Status', value: <StatusIndicator type={statusType(selected.status)}>{selected.status}</StatusIndicator> },
                { label: 'Vehicles assigned', value: String(selected.vehicleCount) },
                { label: 'Vehicle models', value: vehicleModelsLabel(selected) },
                { label: 'Type', value: selected.collectionScheme?.type || '—' },
                { label: 'Collection Scheme', value: schemeLabel(selected.collectionScheme, signalMap) },
                { label: 'Event Reference', value: selected.eventRef || '—' },
                { label: 'Signals', value: String(selected.signalsToCollect?.length || 0) },
                { label: 'Created', value: selected.createdAt || '—' },
                {
                  label: 'Options',
                  value: optLines.length > 0
                    ? optLines.map((l, i) => <div key={i}>{l}</div>)
                    : 'Defaults',
                },
              ];
              if (partLines.length > 0) {
                baseItems.push({
                  label: 'Store and forward',
                  value: partLines.map((l, i) => <div key={i}>{l}</div>),
                });
              }
              // T6.1b: show fetch entries in words
              if (selected.signalsToFetch && selected.signalsToFetch.length > 0) {
                baseItems.push({
                  label: 'DTC queries',
                  value: (
                    <SpaceBetween size="xs">
                      {selected.signalsToFetch.map((entry, i) => (
                        // MUTANT: changing formatFetchEntry to always show frequency would make
                        // the condition-entry test fail (expects "when", not "every")
                        <div key={i} data-testid={`fetch-entry-${i}`}>{formatFetchEntry(entry)}</div>
                      ))}
                    </SpaceBetween>
                  ),
                });
              }
              // Show "Includes active DTCs" when diagnosticsMode is SEND_ACTIVE_DTCS
              if (selected.collectionScheme?.diagnosticsMode === 'SEND_ACTIVE_DTCS') {
                baseItems.push({ label: 'Diagnostics', value: 'Includes active DTCs' });
              }
              return <KeyValuePairs columns={3} items={baseItems} />;
            })()}
            {schemeDetail?.signalsToCollect && (() => {
              const allSignals = (schemeDetail.signalsToCollect as any[]).map((s: any) => {
                const id = s.signalId ?? s;
                const cat = signalMap[id];
                return { id, name: cat?.signal_name || `signal_${id}`, group: cat?.signal_group || '—', unit: cat?.unit || '—' };
              });
              const filtered = signalFilter
                ? allSignals.filter(s => `${s.name} ${s.group}`.toLowerCase().includes(signalFilter.toLowerCase()))
                : allSignals;
              const pageItems = filtered.slice((signalPage - 1) * PAGE_SIZE, signalPage * PAGE_SIZE);
              return (
                <Table
                  header={<Header variant="h3" counter={`(${filtered.length})`}>Signals</Header>}
                  items={pageItems}
                  columnDefinitions={[
                    { id: 'name', header: 'Signal Name', cell: s => s.name },
                    { id: 'group', header: 'Group', cell: s => s.group },
                    { id: 'unit', header: 'Unit', cell: s => s.unit },
                  ]}
                  filter={
                    <TextFilter filteringText={signalFilter}
                      onChange={({ detail }) => { setSignalFilter(detail.filteringText); setSignalPage(1); }}
                      filteringPlaceholder="Find signal" />
                  }
                  pagination={
                    <Pagination currentPageIndex={signalPage}
                      pagesCount={Math.ceil(filtered.length / PAGE_SIZE) || 1}
                      onChange={({ detail }) => setSignalPage(detail.currentPageIndex)} />
                  }
                  empty={<Box textAlign="center">No signals</Box>}
                />
              );
            })()}
            {(() => {
              const rows = perCarSyncRows(selected.campaignName, allCampaigns, Date.now());
              if (rows.length === 0) return null;
              return (
                <Table
                  header={<Header variant="h3" counter={`(${rows.length})`}>Sync status per vehicle</Header>}
                  items={rows}
                  columnDefinitions={[
                    { id: 'vin',    header: 'VIN',             cell: (r) => r.vin,  width: 200 },
                    { id: 'status', header: 'Campaign status', cell: (r) => <StatusIndicator type={r.campaignStatus === 'RUNNING' ? 'success' : r.campaignStatus === 'SUSPENDED' ? 'stopped' : 'info'}>{r.campaignStatus}</StatusIndicator>, width: 160 },
                    { id: 'sync',   header: 'Sync status',     cell: (r) => (
                      <StatusIndicator type={r.syncType as any}>
                        {r.syncText}
                        {r.detail && <> · {r.detail}</>}
                      </StatusIndicator>
                    )},
                    { id: 'hash',   header: 'Version',         cell: (r) => r.hash || '—', width: 160 },
                  ]}
                  empty={<Box textAlign="center">No assigned vehicles</Box>}
                />
              );
            })()}
            {carCountsByModel.length > 0 && (
              <Table
                data-testid="car-counts-by-model"
                header={<Header variant="h3">Cars per model</Header>}
                items={carCountsByModel}
                columnDefinitions={[
                  { id: 'model', header: 'Model', cell: (m: CarCountByModel) => m.modelManifestName },
                  { id: 'cars', header: 'Cars', cell: (m: CarCountByModel) => m.cars },
                  { id: 'byStatus', header: 'By status', cell: (m: CarCountByModel) =>
                    Object.entries(m.byStatus).map(([k, v]) => (
                      <div key={k}>{k}: {v}</div>
                    ))
                  },
                  { id: 'byReason', header: 'Skipped by reason', cell: (m: CarCountByModel) =>
                    Object.keys(m.byReason).length === 0
                      ? '—'
                      : Object.entries(m.byReason).map(([k, v]) => (
                          <div key={k}>{k}: {v}</div>
                        ))
                  },
                ]}
                empty={<Box textAlign="center">No model data</Box>}
              />
            )}
          </SpaceBetween>
        )}
      </Modal>

      {/* Assign Vehicles/Fleet Modal */}
      <Modal visible={showAssign} onDismiss={() => setShowAssign(false)}
        header={`Assign: ${selected?.campaignName}`} size="large"
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button onClick={() => setShowAssign(false)}>Cancel</Button>
              <Button variant="primary" loading={assigning} onClick={handleAssign}
                disabled={assignMode === 'vehicles' ? selectedVehicles.length === 0 : !selectedFleet}>
                {assignMode === 'fleet' ? `Assign to fleet` : `Assign to ${selectedVehicles.length} vehicle(s)`}
              </Button>
            </SpaceBetween>
          </Box>
        }>
        <Tabs tabs={[
          {
            id: 'vehicles', label: 'By vehicle',
            content: (
              <Table selectionType="multi" selectedItems={selectedVehicles}
                onSelectionChange={({ detail }) => { setSelectedVehicles(detail.selectedItems); setAssignMode('vehicles'); }}
                items={vehicles}
                columnDefinitions={[
                  { id: 'vin', header: 'VIN', cell: (v: any) => v.vin || v.vehicleId },
                  { id: 'make', header: 'Make/Model', cell: (v: any) => `${v.make || ''} ${v.model || ''}`.trim() || '—' },
                  { id: 'fleet', header: 'Fleet', cell: (v: any) => v.fleet_name || v.fleetName || '—' },
                ]}
                empty={<Box textAlign="center">No vehicles found</Box>}
              />
            ),
          },
          {
            id: 'fleet', label: 'By fleet',
            content: (
              <SpaceBetween size="s">
                <Select selectedOption={selectedFleet}
                  onChange={({ detail }) => { setSelectedFleet(detail.selectedOption); setAssignMode('fleet'); }}
                  options={fleets.map((f: any) => ({ value: f.fleetId, label: f.name || f.fleetId, description: `${f.fleetType || ''} · ${f.operationalCity || ''}` }))}
                  placeholder="Select fleet" filteringType="auto" />
                {selectedFleet && <Box>All vehicles in this fleet will be assigned to the campaign.</Box>}
              </SpaceBetween>
            ),
          },
        ]} />
      </Modal>

      {/* Create Campaign Wizard */}
      {showWizard && (
        <Modal visible={true} onDismiss={() => setShowWizard(false)} header="Create Campaign" size="large">
          <CreateCampaignWizard
            visible={true}
            onDismiss={() => setShowWizard(false)}
            onCreated={() => { setShowWizard(false); load(); }}
          />
        </Modal>
      )}

      {/* Edit Template Modal (D8) — includes inline S&F confirm (W5) */}
      {/* Review g8 cycle 4 Critical: the form can't be closed while a PUT is in flight, so its response can't land in
          another campaign's form (the open-token check in executePut stays as a second guard). */}
      <Modal visible={showEdit} onDismiss={() => { if (editSubmitting) return; setShowEdit(false); setShowSnfConfirm(false); skipSnfConfirmRef.current = false; }}
        header={`Edit: ${selected?.campaignName}`} size="large"
        footer={
          showSnfConfirm ? (
            /* W-dbl: warning in footer; button labelled "Delete stored data and save" so a
               double-click on the original Save position does not silently confirm. */
            <Box>
              <Alert type="warning" data-testid="snf-confirm-alert">
                Saving deletes the data each car has stored for this campaign and not yet uploaded.
              </Alert>
              <Box float="right" padding={{ top: 'xs' }}>
                <SpaceBetween direction="horizontal" size="xs">
                  <Button variant="primary" loading={editSubmitting} data-testid="snf-confirm-btn"
                    onClick={async () => {
                      setShowSnfConfirm(false);
                      skipSnfConfirmRef.current = true;
                      await handleEdit();
                    }}>
                    Delete stored data and save
                  </Button>
                  <Button onClick={() => { setShowSnfConfirm(false); skipSnfConfirmRef.current = false; }} data-testid="snf-cancel-btn">Cancel</Button>
                </SpaceBetween>
              </Box>
            </Box>
          ) : (
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => setShowEdit(false)} disabled={editSubmitting} data-testid="campaign-edit-cancel">Cancel</Button>
                <Button variant="primary" loading={editSubmitting}
                  data-testid="campaign-edit-save" onClick={handleEdit}>Save</Button>
              </SpaceBetween>
            </Box>
          )
        }>
        {showEdit && (
          /* Review g8 cycle 3 W (in-flight): a native fieldset disables every input, select trigger,
             tab and button inside while a PUT is in flight, so an edit can't be typed and then lost when
             executePut moves the baseline to the body it sent. The footer (Save, confirm) is outside it.
             Cloudscape switch-based controls (Toggle today; Checkbox, RadioGroup or Tiles if added later)
             need disabled={editSubmitting} passed explicitly — the fieldset does not stop their label's
             click handler (T10A.1). */
          <fieldset disabled={editSubmitting} data-testid="campaign-edit-fieldset"
            style={{ border: 0, margin: 0, padding: 0, minWidth: 0 }}>
          <SpaceBetween size="s">
            {editError && <Alert type="error">{editError}</Alert>}
            {editResult && (
              <Alert type="success">
                {(() => {
                  if (editResult.descriptionOnly) return 'Description updated.';
                  const all: string[] = editResult.updatedRows ?? [];
                  const assignments = all.filter(
                    (r: string) => r !== selected?.campaignId,
                  );
                  return `Template and ${assignments.length} assignment row(s) updated.`;
                })()}
                {(editResult.previouslyDrifted?.length ?? 0) > 0 &&
                  ` ${editResult.previouslyDrifted.length} were previously drifted.`}
                {(editResult.vanished?.length ?? 0) > 0 &&
                  ` ${editResult.vanished.length} vanished during update.`}
                {(editResult.undecodableSignals?.length ?? 0) > 0 &&
                  ` ${editResult.undecodableSignals.length} signal(s) undecodable by car.`}
                {(editResult.duplicateSignals?.length ?? 0) > 0 &&
                  ` ${editResult.duplicateSignals.length} duplicate signal(s) removed.`}
                {(editResult.skipped?.length ?? 0) > 0 && (
                  <Box>
                    {`${editResult.skipped.length} car(s) skipped: `}
                    {(editResult.skipped as Array<{ vehicleId: string; reason: string }>).map(
                      (s, i) => <div key={i}>{s.vehicleId}: {s.reason}</div>,
                    )}
                  </Box>
                )}
              </Alert>
            )}
            <FormField label="Description">
              <Textarea value={editDesc} onChange={({ detail }) => setEditDesc(detail.value)} rows={2} />
            </FormField>
            <FormField label="Vehicle models" constraintText="All models by default">
              <Select
                selectedOption={editManifest ?? { value: null, label: 'All models' }}
                onChange={({ detail }) => setEditManifest(detail.selectedOption)}
                options={[
                  { value: null as unknown as string, label: 'All models' },
                  ...editDecoderManifests.map(m => ({
                    value: m.decoderManifestName,
                    label: `Only cars using ${m.decoderManifestName}`,
                  })),
                ]}
                placeholder="All models"
                filteringType="auto"
              />
            </FormField>
            <FormField label="Scheme type">
              <Select
                selectedOption={editSchemeType === 'CONDITION_BASED'
                  ? { value: 'CONDITION_BASED', label: 'Condition-based' }
                  : { value: 'TIME_BASED', label: 'Time-based' }}
                onChange={({ detail }) => {
                  setEditSchemeType(detail.selectedOption.value || 'TIME_BASED');
                  setEditConditionDirty(true); editConditionDirtyRef.current = true;
                }}
                options={[
                  { value: 'TIME_BASED', label: 'Time-based' },
                  { value: 'CONDITION_BASED', label: 'Condition-based' },
                ]}
                data-testid="edit-scheme-type"
              />
            </FormField>
            {editSchemeType === 'TIME_BASED' && (
              <FormField label="Collection period (ms)">
                <Input type="number" value={editPeriodMs}
                  data-testid="edit-period-ms"
                  onChange={({ detail }) => {
                    setEditPeriodMs(detail.value);
                    setEditConditionDirty(true); editConditionDirtyRef.current = true;
                  }} />
              </FormField>
            )}
            {editSchemeType === 'CONDITION_BASED' && (
              <>
                <FormField label="Condition">
                  <Tabs
                    activeTabId={editConditionState.mode}
                    onChange={({ detail }) => {
                      const newMode = detail.activeTabId as ConditionState['mode'];
                      setEditConditionState(prev => {
                        if (newMode === 'expression') {
                          return { ...prev, mode: 'expression', expression: effectiveExpression(prev) };
                        }
                        return { ...prev, mode: newMode };
                      });
                      setEditConditionDirty(true); editConditionDirtyRef.current = true;
                      if (newMode === 'alarms') {
                        setEditTriggerMode({ value: 'ALWAYS', label: 'Always' });
                        setEditMinIntervalMs('0');
                      }
                    }}
                    tabs={[
                      {
                        id: 'builder',
                        label: 'Builder',
                        content: (
                          <ConditionBuilder
                            shape={editConditionState.builder}
                            onChange={shape => {
                              setEditConditionState(prev => ({ ...prev, builder: shape }));
                              setEditConditionDirty(true); editConditionDirtyRef.current = true;
                            }}
                            signals={builderSignalOptions}
                          />
                        ),
                      },
                      {
                        id: 'alarms',
                        label: 'Any of these alarms rises',
                        disabled: !editAlarmsTabEnabled,
                        content: (
                          <SpaceBetween size="s">
                            <Box variant="p">
                              Any alarm's rising edge fires the campaign; the car records which alarms
                              fired in MultiRisingEdgeTrigger.
                            </Box>
                            <AlarmTriggerBuilder
                              rows={
                                editConditionState.alarms.length > 0
                                  ? editConditionState.alarms
                                  : [{ kind: 'alarm', name: '', condition: { cmp: '>', left: { signal: 0 }, right: { const: 0 } } }]
                              }
                              onChange={rows => {
                                setEditConditionState(prev => ({ ...prev, alarms: rows }));
                                setEditConditionDirty(true); editConditionDirtyRef.current = true;
                              }}
                              signals={builderSignalOptions}
                            />
                          </SpaceBetween>
                        ),
                      },
                      {
                        id: 'expression',
                        label: 'Expression',
                        content: (
                          <ConditionExpressionEditor
                            value={editConditionState.expression}
                            onChange={value => {
                              setEditConditionState(prev => ({ ...prev, expression: value }));
                              setEditConditionDirty(true); editConditionDirtyRef.current = true;
                            }}
                            campaignName={selected?.campaignName ?? ''}
                            restrictToDecoderManifest={editManifest?.value || undefined}
                            signalsToCollect={editSignals.map(s => Number(s.value))}
                            signals={builderSignalOptions}
                            schemeType={editSchemeType}
                            eventRef={selected?.eventRef}
                          />
                        ),
                      },
                    ]}
                  />
                  {!editAlarmsTabEnabled && (
                    <Box variant="small" color="text-status-inactive">
                      Alarms mode: {editAlarmsTabDisabledReason}
                    </Box>
                  )}
                </FormField>
                <ColumnLayout columns={2}>
                  <FormField label="Trigger mode">
                    <Select
                      selectedOption={editTriggerMode}
                      onChange={({ detail }) => {
                        setEditTriggerMode(detail.selectedOption);
                        setEditConditionDirty(true); editConditionDirtyRef.current = true;
                      }}
                      options={[
                        { value: 'RISING_EDGE', label: 'Rising Edge' },
                        { value: 'ALWAYS', label: 'Always' },
                      ]}
                    />
                  </FormField>
                  <FormField label="Min trigger interval (ms)">
                    <Input type="number" value={editMinIntervalMs}
                      onChange={({ detail }) => {
                        setEditMinIntervalMs(detail.value);
                        setEditConditionDirty(true); editConditionDirtyRef.current = true;
                      }} />
                  </FormField>
                </ColumnLayout>
              </>
            )}
            <EventCaptureOptions
              value={editCapture}
              onChange={v => { setEditCapture(v); setEditCaptureDirty(true); }}
              schemeType={editSchemeType}
              features={editFeatures}
              featuresLoadFailed={editFeaturesLoadFailed}
              disabled={editSubmitting}
            />
            <StoreAndForwardPartitions
              value={editSnfValue}
              onChange={v => { setEditSnfValue(v); setEditSnfDirty(true); editSnfDirtyRef.current = true; }}
              signals={editSignals.map((s: any) => ({ value: s.value, label: s.label }))}
              allSignals={builderSignalOptions}
              features={editFeatures}
              featuresLoadFailed={editFeaturesLoadFailed}
              campaignName={selected?.campaignName ?? ''}
              restrictToDecoderManifest={editManifest?.value || undefined}
              signalsToCollect={editSignals.map((s: any) => Number(s.value))}
              eventRef={selected?.eventRef}
              disabled={editSubmitting}
            />
            {/* T6.1b: Read DTCs section in edit form — gated by uds_dtc_fetch feature */}
            {editFeatures?.features?.uds_dtc_fetch === true && (
              <FormField
                label="Read DTCs"
                description="Fetch DTC data from vehicle ECUs using UDS 0x19"
              >
                <SpaceBetween size="s">
                  <ColumnLayout columns={3}>
                    <FormField label="ECU">
                      <Select
                        selectedOption={{ value: String(editFetchPendingEcu), label: `ECU${editFetchPendingEcu}` }}
                        onChange={({ detail }) => setEditFetchPendingEcu(Number(detail.selectedOption.value))}
                        options={Array.from({ length: 9 }, (_, i) => ({ value: String(i + 1), label: `ECU${i + 1}` }))}
                      />
                    </FormField>
                    <FormField label="Sub-function">
                      <Select
                        selectedOption={[{ value: '2', label: '0x02' }, { value: '4', label: '0x04' }, { value: '6', label: '0x06' }].find(o => o.value === String(editFetchPendingSubFunc)) ?? { value: '2', label: '0x02' }}
                        onChange={({ detail }) => setEditFetchPendingSubFunc(Number(detail.selectedOption.value))}
                        options={[{ value: '2', label: '0x02' }, { value: '4', label: '0x04' }, { value: '6', label: '0x06' }]}
                      />
                    </FormField>
                    <FormField label="Timing">
                      <Select
                        selectedOption={editFetchPendingType === 'time' ? { value: 'time', label: 'Every N s' } : { value: 'condition', label: 'When this condition holds' }}
                        onChange={({ detail }) => {
                          setEditFetchPendingType(detail.selectedOption.value as 'time' | 'condition');
                          setEditFetchPendingTrigMode('RISING_EDGE');
                        }}
                        options={[
                          { value: 'time', label: 'Every N s' },
                          ...(editFeatures?.features?.condition_based_fetch === true
                            ? [{ value: 'condition', label: 'When this condition holds' }]
                            : []),
                        ]}
                      />
                    </FormField>
                  </ColumnLayout>

                  {editFetchPendingType === 'time' && (
                    <FormField label="Every (seconds)" constraintText="Minimum 1 second">
                      <Input
                        type="number"
                        value={editFetchPendingSecs}
                        onChange={({ detail }) => setEditFetchPendingSecs(detail.value)}
                      />
                    </FormField>
                  )}

                  {editFetchPendingType === 'condition' && editFeatures?.features?.condition_based_fetch === true && (
                    <SpaceBetween size="s">
                      <ConditionExpressionEditor
                        value={editFetchPendingExpr}
                        onChange={setEditFetchPendingExpr}
                        campaignName={selected?.campaignName ?? ''}
                        restrictToDecoderManifest={editManifest?.value || undefined}
                        signalsToCollect={editSignals.map(s => Number(s.value))}
                        schemeType="CONDITION_BASED"
                      />
                      <FormField label="Trigger mode">
                        <Select
                          selectedOption={{
                            value: editFetchPendingTrigMode,
                            label: editFetchPendingTrigMode === 'RISING_EDGE' ? 'Rising edge' : 'Always',
                          }}
                          onChange={({ detail }) => setEditFetchPendingTrigMode(detail.selectedOption.value as 'RISING_EDGE' | 'ALWAYS')}
                          options={[
                            { value: 'RISING_EDGE', label: 'Rising edge' },
                            { value: 'ALWAYS', label: 'Always' },
                          ]}
                        />
                      </FormField>
                      {editFetchPendingTrigMode === 'ALWAYS' && (
                        <Alert type="info" data-testid="edit-fetch-always-warning">
                          Queries the ECU about every {(editFeatures?.fetch?.min_trigger_interval_ms ?? FWE_MIN_FETCH_INTERVAL_MS) / 1000} s while the condition holds.
                        </Alert>
                      )}
                    </SpaceBetween>
                  )}

                  <Button
                    onClick={() => {
                      const signalId = 900 + editFetchPendingEcu;
                      const entry: FetchEntry =
                        editFetchPendingType === 'condition' && editFeatures?.features?.condition_based_fetch === true
                          ? {
                              signalId,
                              functionName: 'DTC_QUERY',
                              params: [editFetchPendingEcu, editFetchPendingSubFunc, -1],
                              conditionBased: {
                                conditionExpression: editFetchPendingExpr,
                                triggerMode: editFetchPendingTrigMode,
                              },
                            }
                          : {
                              signalId,
                              functionName: 'DTC_QUERY',
                              params: [editFetchPendingEcu, editFetchPendingSubFunc, -1],
                              executionFrequencyMs: Math.max(Number(editFetchPendingSecs) * 1000, 1000),
                            };
                      setEditFetchEntries(prev => [...prev, entry]);
                      setEditFetchDirty(true);
                    }}
                  >
                    Add fetch query
                  </Button>

                  {editFetchEntries.map((entry, i) => (
                    <Box key={i}>
                      <SpaceBetween direction="horizontal" size="xs">
                        <Box>{formatFetchEntry(entry)}</Box>
                        <Button
                          iconName="remove"
                          variant="icon"
                          ariaLabel="Remove fetch entry"
                          onClick={() => {
                            setEditFetchEntries(prev => prev.filter((_, j) => j !== i));
                            setEditFetchDirty(true);
                          }}
                        />
                      </SpaceBetween>
                    </Box>
                  ))}
                </SpaceBetween>
              </FormField>
            )}
            {/* T6.1a: Include active DTCs toggle (gated by include_active_dtcs + lake) */}
            <FormField label="Active DTCs">
              {(() => {
                // W1: disabled when feature is off OR lake is off; but always allow switching OFF
                // so an operator can clear SEND_ACTIVE_DTCS even after the deployment changes.
                const dtcFeatureOff = editFeatures?.features?.include_active_dtcs !== true;
                const lakeOff = editFeatures !== null && editFeatures?.bufferAboveOne === false;
                const dtcGated = dtcFeatureOff || lakeOff;
                const dtcToggleDisabled = !editDiagnosticsMode && dtcGated;
                const dtcReason = dtcFeatureOff
                  ? editFeatures?.reasons?.include_active_dtcs
                  : editFeatures?.reasons?.include_active_dtcs_lake;
                return (
                  <>
                    <Toggle
                      data-testid="edit-dtc-toggle"
                      checked={editDiagnosticsMode}
                      onChange={({ detail }) => {
                        setEditDiagnosticsMode(detail.checked);
                        setEditDiagnosticsDirty(true);
                      }}
                      disabled={dtcToggleDisabled}
                    >
                      Include active DTCs
                    </Toggle>
                    {dtcGated && dtcReason && (
                      <Box
                        data-testid="edit-dtc-disabled-reason"
                        variant="small"
                        color="text-status-inactive"
                      >
                        {dtcReason}
                      </Box>
                    )}
                  </>
                );
              })()}
            </FormField>
            <FormField label="Signals to collect" description={`${editSignals.length} selected`}>
              {/* W2: show 5 s note when OBD signals are offered */}
              {editFeatures?.features?.obd_pids === true && (
                <Box data-testid="edit-obd-note" variant="small" color="text-status-info">
                  OBD-II (IDs 1000–1255 and 2000–6095): Read from the car&apos;s OBD port at most every 5 s, whatever the campaign period.
                </Box>
              )}
              <Multiselect
                selectedOptions={editSignals}
                onChange={({ detail }) => setEditSignals([...detail.selectedOptions])}
                options={visibleEditSignals.map((s: any) => ({
                  value: String(s.signal_id),
                  label: `${s.signal_name} (${s.signal_group || ''})`,
                  description: `ID: ${s.signal_id}`,
                  tags: s.signal_group ? [s.signal_group] : [],
                }))}
                filteringType="auto"
                placeholder="Search and select signals"
                tokenLimit={10}
              />
            </FormField>
            {/* Estimate panel — built from current edit state; VINs from already-loaded assignment rows */}
            {(() => {
              if (!selected) return null;
              const { newScheme: estScheme, collectedIds: estSignals } = buildEditScheme();
              const editEstimateBody: Record<string, unknown> = {
                campaignName: selected.campaignName,
                collectionScheme: estScheme,
                signalsToCollect: estSignals,
                restrictToDecoderManifest: editManifest?.value ?? null,
                ...(selected.eventRef ? { eventRef: selected.eventRef } : {}),
              };
              const assignedVins = perCarSyncRows(selected.campaignName, allCampaigns, Date.now())
                .map((r) => r.vin)
                .slice(0, 50);
              return (
                <EstimatePanel
                  body={editEstimateBody}
                  vins={assignedVins.length > 0 ? assignedVins : undefined}
                />
              );
            })()}
          </SpaceBetween>
          </fieldset>
        )}
      </Modal>
    </>
  );
};

export default CampaignViewer;
