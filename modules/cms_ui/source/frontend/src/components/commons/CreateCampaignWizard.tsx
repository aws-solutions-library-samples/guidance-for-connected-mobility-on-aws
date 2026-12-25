// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useState, useEffect } from 'react';
import {
  Wizard, FormField, Input, Select, Textarea, SpaceBetween, Header,
  Toggle, Table, Box, Alert, Multiselect, ColumnLayout, Badge, Tabs, Button, DatePicker, TimeInput,
} from '@cloudscape-design/components';
import { toIsoUtc, scheduleError, missingDateError } from './campaign-schedule';
import { getDataProcessingApiEndpoint, getRuntimeConfig } from '../../config/api';
import { authFetch } from '../../utils/authFetch';
import { severityLabel } from '../../utils/severity';
import { validateMinInterval } from '../data-processing/campaignCondition';
import ConditionBuilder from './campaign-condition/ConditionBuilder';
import AlarmTriggerBuilder from './campaign-condition/AlarmTriggerBuilder';
import { ConditionExpressionEditor } from './campaign-condition/ConditionExpressionEditor';
import {
  initialConditionState,
  effectiveExpression,
  withTriggerNamesSignal,
  triggerNamesSignalError,
  conditionSubmitError,
  type ConditionState,
} from './campaign-condition/conditionSection';
import EventCaptureOptions from './campaign-condition/EventCaptureOptions';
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
} from './campaign-condition/eventCaptureFields';
import StoreAndForwardPartitions from './campaign-condition/StoreAndForwardPartitions';
import {
  defaultSnf,
  snfSchemeFields,
  snfError,
  type SnfValue,
} from './campaign-condition/snfFields';
import { replaceSignalTokens } from './campaign-condition/campaignOptionsText';
import EstimatePanel from './campaign-condition/EstimatePanel';

interface Signal {
  signal_id: number;
  signal_name: string;
  signal_group: string;
  unit: string;
  vss_path: string;
}

// T6.1b: ECU and sub-function options for the Read DTCs section.
const ECU_OPTIONS = Array.from({ length: 9 }, (_, i) => ({
  value: String(i + 1),
  label: `ECU${i + 1}`,
}));

const SUBFUNC_OPTIONS = [
  { value: '2', label: '0x02' },
  { value: '4', label: '0x04' },
  { value: '6', label: '0x06' },
];

interface Props {
  visible: boolean;
  onDismiss: () => void;
  onCreated: () => void;
  lockedVehicle?: string;
}

const dpApi = () => getDataProcessingApiEndpoint();
const mainApi = () => getRuntimeConfig().apiEndpoint;

const CreateCampaignWizard: React.FC<Props> = ({ visible, onDismiss, onCreated, lockedVehicle }) => {
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  // Spec 2026-12-23-campaign-schedule D5: optional start/expiry (UTC). Empty date = default.
  const [startDate, setStartDate] = useState('');
  const [startClock, setStartClock] = useState('');
  const [expiryDate, setExpiryDate] = useState('');
  const [expiryClock, setExpiryClock] = useState('');
  const [schemeType, setSchemeType] = useState<any>({ value: 'CONDITION_BASED', label: 'Condition-based' });

  // Condition state — drives the three-tab builder
  const [conditionState, setConditionState] = useState<ConditionState>(() =>
    initialConditionState(undefined, ''),
  );

  // Safety-event path state (kept for backwards compatibility)
  const [isSafetyCampaign, setIsSafetyCampaign] = useState(false);
  const [eventRef, setEventRef] = useState<any>(null);

  const [triggerMode, setTriggerMode] = useState<any>({ value: 'RISING_EDGE', label: 'On first trigger (Rising Edge)' });
  const [minIntervalMs, setMinIntervalMs] = useState('1000');
  const [periodMs, setPeriodMs] = useState('10000');
  const [decoderManifests, setDecoderManifests] = useState<any[]>([]);
  const [allSignals, setAllSignals] = useState<Signal[]>([]);
  const [selectedSignalOptions, setSelectedSignalOptions] = useState<any[]>([]);
  const [vehicles, setVehicles] = useState<any[]>([]);
  const [selectedVehicles, setSelectedVehicles] = useState<any[]>([]);
  // vehicleModelRestriction: null = "All models"; {value, label} = "Only cars using <name>"
  const [vehicleModelRestriction, setVehicleModelRestriction] = useState<any>(null);
  const [events, setEvents] = useState<any[]>([]);
  const [eventCapture, setEventCapture] = useState<EventCaptureValue>(defaultEventCapture);
  const [snf, setSnf] = useState<SnfValue>(defaultSnf);
  const [features, setFeatures] = useState<AgentFeatures | null>(null);
  const [featuresLoadFailed, setFeaturesLoadFailed] = useState(false);
  // diagnosticsMode: 'SEND_ACTIVE_DTCS' when true, absent when false (gated by include_active_dtcs)
  const [diagnosticsMode, setDiagnosticsMode] = useState(false);
  // T6.1b: signalsToFetch state for the Read DTCs section
  const [fetchEntries, setFetchEntries] = useState<FetchEntry[]>([]);
  const [fetchPendingEcu, setFetchPendingEcu] = useState(1);
  const [fetchPendingSubFunc, setFetchPendingSubFunc] = useState(2);
  const [fetchPendingType, setFetchPendingType] = useState<'time' | 'condition'>('time');
  const [fetchPendingSecs, setFetchPendingSecs] = useState('30');
  const [fetchPendingExpr, setFetchPendingExpr] = useState('');
  const [fetchPendingTrigMode, setFetchPendingTrigMode] = useState<'RISING_EDGE' | 'ALWAYS'>('RISING_EDGE');
  const [activeStep, setActiveStep] = useState(0);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  // estimateArmed: set to true when the user clicks "Get estimate" on the review/assign step.
  // Keeps the estimate call from firing before the user explicitly requests it.
  const [estimateArmed, setEstimateArmed] = useState(false);
  const [coverageByModel, setCoverageByModel] = useState<any[] | null>(null);
  // error message from /campaigns/validate (non-ok response)
  const [coverageError, setCoverageError] = useState<string | null>(null);
  // monotonically increasing request counter; lets stale responses be ignored
  const coverageReqRef = React.useRef(0);

  useEffect(() => {
    if (!visible) return;
    authFetch(`${dpApi()}campaigns/agent-features`).then(r => {
      if (!r.ok) {
        setFeaturesLoadFailed(true);
        return Promise.resolve(null);
      }
      return r.json().then((d: unknown) => {
        // Only store if the response body has a 'features' key
        if (d && typeof d === 'object' && 'features' in d) {
          setFeatures(d as AgentFeatures);
        } else {
          setFeaturesLoadFailed(true);
        }
      });
    }).catch(() => { setFeaturesLoadFailed(true); }); // on failure keep null → gated parts disabled
    authFetch(`${mainApi()}api/v1/signal-catalog`).then(r => r.json())
      .then(d => setAllSignals(d.signals || [])).catch(() => {});
    authFetch(`${dpApi()}decoder-manifests`).then(r => r.json())
      .then(d => {
        const m = d.decoderManifests || d.manifests || [];
        setDecoderManifests(m);
      }).catch(() => {});
    authFetch(`${mainApi()}api/v1/event-catalog`).then(r => r.json())
      .then(d => setEvents(d.events || [])).catch(() => {});
    if (!lockedVehicle) {
      authFetch(`${mainApi()}api/v1/vehicles?limit=200`).then(r => r.json())
        .then(d => setVehicles(d.vehicles || [])).catch(() => {});
    }
  }, [visible]);

  const reset = () => {
    setName(''); setDescription(''); setError('');
    setStartDate(''); setStartClock(''); setExpiryDate(''); setExpiryClock('');
    setSelectedSignalOptions([]); setSelectedVehicles([]); setActiveStep(0);
    setIsSafetyCampaign(false); setEventRef(null); setSubmitting(false);
    setConditionState(initialConditionState(undefined, ''));
    setEventCapture(defaultEventCapture());
    setSnf(defaultSnf());
    setTriggerMode({ value: 'RISING_EDGE', label: 'On first trigger (Rising Edge)' });
    setMinIntervalMs('1000');
    setFeaturesLoadFailed(false);
    setVehicleModelRestriction(null);
    setCoverageByModel(null);
    setCoverageError(null);
    coverageReqRef.current = 0;
    setDiagnosticsMode(false);
    setFetchEntries([]);
    setFetchPendingEcu(1);
    setFetchPendingSubFunc(2);
    setFetchPendingType('time');
    setFetchPendingSecs('30');
    setFetchPendingExpr('');
    setFetchPendingTrigMode('RISING_EDGE');
    setEstimateArmed(false);
  };

  const handleDismiss = () => { reset(); onDismiss(); };

  const startIso = toIsoUtc(startDate, startClock);
  const expiryIso = toIsoUtc(expiryDate, expiryClock);
  const scheduleErr = missingDateError('Start', startDate, startClock)
    ?? missingDateError('Expiry', expiryDate, expiryClock)
    ?? scheduleError(startIso, expiryIso, Date.now());
  /** Top-level startTime / expiryTime for the create, validate and estimate bodies — only the keys that are set. */
  const scheduleFields = (): { startTime?: string; expiryTime?: string } => ({
    ...(startIso ? { startTime: startIso } : {}),
    ...(expiryIso ? { expiryTime: expiryIso } : {}),
  });

  /** Call /campaigns/validate to retrieve coverageByModel for the review step. */
  const fetchCoverage = async (signalIds: number[]) => {
    // Stale-response guard: increment and capture the token for this request.
    const myToken = ++coverageReqRef.current;
    setCoverageError(null);
    try {
      const validateBody: any = {
        campaignName: name || 'preview',
        collectionScheme: schemeType.value === 'CONDITION_BASED'
          ? { type: 'CONDITION_BASED', conditionExpression: effectiveExpression(conditionState) || 'signal(0) > 0' }
          : { type: 'TIME_BASED', periodMs: Number(periodMs) },
        signalsToCollect: signalIds,
        ...scheduleFields(),
      };
      if (vehicleModelRestriction?.value) validateBody.restrictToDecoderManifest = vehicleModelRestriction.value;
      if (isSafetyCampaign && eventRef) validateBody.eventRef = eventRef.value;
      const res = await authFetch(`${dpApi()}campaigns/validate`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(validateBody),
      });
      // Ignore stale responses: a newer request has already been issued.
      if (myToken !== coverageReqRef.current) return;
      const data = await res.json().catch(() => ({}));
      if (myToken !== coverageReqRef.current) return;
      if (!res.ok) {
        setCoverageError(data.error || 'Validation failed');
        setCoverageByModel(null);
      } else {
        setCoverageByModel(data.coverageByModel ?? null);
        setCoverageError(null);
      }
    } catch {
      // non-blocking — coverage is informational
    }
  };

  // W2: builderSignalOptions is defined after visibleSignals so it respects the OBD filter.

  // Builds the create body's collectionScheme and signalsToCollect from the wizard state (no checks, no I/O).
  // Shared by handleSubmit and the estimate panel, so the estimate prices exactly what would be created.
  const buildCreateScheme = (): { collectionScheme: any; signalsToCollect: (string | number)[] } => {
    const collectionScheme: any = { type: schemeType.value };
    if (schemeType.value === 'CONDITION_BASED') {
      if (isSafetyCampaign) {
        // Safety path uses the expression from conditionState (which was seeded from the event)
        collectionScheme.conditionExpression = effectiveExpression(conditionState);
      } else {
        collectionScheme.conditionExpression = effectiveExpression(conditionState);
      }
      collectionScheme.triggerMode = triggerMode.value;
      collectionScheme.minimumIntervalMs = Number(minIntervalMs);
    } else {
      collectionScheme.periodMs = Number(periodMs);
    }

    // In alarms mode, add the MRET trigger-names signal to signalsToCollect
    const baseCollected = selectedSignalOptions.map((s: any) => Number(s.value));
    const enrichedCollected = withTriggerNamesSignal(baseCollected, conditionState, allSignals);

    // Spread event-capture fields into collectionScheme
    const captureFields = eventCaptureSchemeFields(
      eventCapture,
      schemeType.value,
      enrichedCollected.map((id) => Number(id)),
    );
    Object.assign(collectionScheme, captureFields);

    // Merge store-and-forward fields into collectionScheme
    const collectedIds = enrichedCollected.map((id) => Number(id));
    const snfFields = snfSchemeFields(snf, collectedIds);
    if (snfFields.dataPartitions) {
      collectionScheme.dataPartitions = snfFields.dataPartitions;
    }
    // Always merge signalOptions — the merge is the authoritative value.
    // Object.assign above may have put captureFields.signalOptions in; we override it.
    const mergedSignalOptions = mergeSignalOptions(
      (captureFields.signalOptions ?? {}) as Record<string, Record<string, unknown>>,
      (snfFields.signalOptions ?? {}) as Record<string, Record<string, unknown>>,
    );
    if (Object.keys(mergedSignalOptions).length > 0) {
      collectionScheme.signalOptions = mergedSignalOptions;
    } else {
      delete collectionScheme.signalOptions;
    }
    return { collectionScheme, signalsToCollect: enrichedCollected };
  };

  const handleSubmit = async () => {
    // Skipped state: campaign was created but some cars were skipped.
    // Close and refresh the caller's list instead of re-POSTing create.
    // Do NOT reset the coverage-request token (stale-response guard).
    if (error.startsWith('Created, but ')) {
      onCreated();
      onDismiss();
      return;
    }
    if (scheduleErr) {
      setError(scheduleErr);
      return;
    }
    setSubmitting(true); setError('');
    try {
      if (schemeType.value === 'CONDITION_BASED') {
        if (isSafetyCampaign) {
          // Safety path: check event and interval
          if (!eventRef?.value) {
            setError('Choose the safety event');
            setSubmitting(false);
            return;
          }
          const minIntErr = validateMinInterval(minIntervalMs);
          if (minIntErr) {
            setError(`Trigger interval: ${minIntErr}`);
            setSubmitting(false);
            return;
          }
        } else {
          // Manual builder/alarms/expression path
          const condErr = conditionSubmitError(conditionState);
          if (condErr) {
            setError(condErr);
            setSubmitting(false);
            return;
          }
          // W2: in alarms mode, refuse if the catalog has no MRET row
          const mretErr = triggerNamesSignalError(conditionState, allSignals);
          if (mretErr) {
            setError(mretErr);
            setSubmitting(false);
            return;
          }
          const minIntErr = validateMinInterval(minIntervalMs);
          if (minIntErr) {
            setError(`Trigger interval: ${minIntErr}`);
            setSubmitting(false);
            return;
          }
        }
      }

      // Validate event-capture options
      const capErr = eventCaptureError(eventCapture, schemeType.value);
      if (capErr) {
        setError(capErr);
        setSubmitting(false);
        return;
      }

      // Validate store-and-forward options
      const snfErr = snfError(snf, features?.storeAndForward?.maxPartitionBytes ?? 0);
      if (snfErr) {
        setError(snfErr);
        setSubmitting(false);
        return;
      }

      const { collectionScheme, signalsToCollect: enrichedCollected } = buildCreateScheme();

      // Diagnostics mode (gated by include_active_dtcs feature)
      if (diagnosticsMode) {
        collectionScheme.diagnosticsMode = 'SEND_ACTIVE_DTCS';
      }

      // F6: add fetched DTC_INFO signals to signalsToCollect if absent (spec §D5 F6)
      // MUTANT: removing the filter line makes signalsToFetch signals absent from signalsToCollect
      const fetchSignalIds = fetchEntries.map(e => e.signalId);
      const finalSignalsToCollect = [
        ...enrichedCollected,
        ...fetchSignalIds.filter(id => !enrichedCollected.includes(id)),
      ];

      const body: any = {
        campaignName: name, description, collectionScheme,
        signalsToCollect: finalSignalsToCollect,
        ...(fetchEntries.length > 0 ? { signalsToFetch: fetchEntries } : {}),
        ...scheduleFields(),
      };
      if (isSafetyCampaign && eventRef) body.eventRef = eventRef.value;
      if (vehicleModelRestriction?.value) body.restrictToDecoderManifest = vehicleModelRestriction.value;

      const res = await authFetch(`${dpApi()}campaigns`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      });
      if (!res.ok) {
        const errData = await res.json().catch(() => ({}));
        throw new Error(errData.error || 'Failed to create campaign');
      }

      const withoutVin = lockedVehicle
        ? []
        : selectedVehicles.filter((v: any) => !v.vin);
      if (withoutVin.length > 0) {
        throw new Error(
          `Template created, but ${withoutVin.length} selected vehicle(s) have no VIN ` +
          `on record and cannot be assigned: ` +
          `${withoutVin.map((v: any) => v.vehicleId).join(', ')}`
        );
      }
      const vins = lockedVehicle
        ? [lockedVehicle]
        : selectedVehicles.map((v: any) => v.vin);
      if (vins.length > 0) {
        const assignRes = await authFetch(`${dpApi()}campaigns/assign`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ campaignName: name, vehicles: vins })
        });
        if (assignRes.ok) {
          const assignData = await assignRes.json().catch(() => ({}));
          const refused = assignData?.rejected ?? [];
          const skippedCars: Array<{ vehicleId: string; reason?: string; code?: string }> = assignData?.skipped ?? [];
          if (refused.length > 0) {
            throw new Error(
              `Template created, but ${refused.length} vehicle(s) were not assigned: ` +
              `${refused[0].reason ?? 'no reason given'}`
            );
          }
          if (skippedCars.length > 0) {
            // Keep the dialog open — show each skipped entry with its reason/code.
            const list = skippedCars.map(s => `${s.vehicleId}: ${s.reason ?? s.code ?? 'skipped'}`).join('; ');
            setError(`Created, but ${skippedCars.length} car(s) were skipped: ${list}`);
            setSubmitting(false);
            return;
          }
        } else {
          throw new Error((await assignRes.json()).error || 'Template created but assignment failed');
        }
      }
      reset(); onCreated();
    } catch (e: any) { setError(e.message); }
    setSubmitting(false);
  };

  if (!visible) return null;

  const submitLabel = lockedVehicle
    ? 'Create & assign to vehicle'
    : selectedVehicles.length > 0
      ? `Create & assign to ${selectedVehicles.length} vehicle(s)`
      : 'Create campaign';

  // The effective expression for the review step
  const reviewExpression = schemeType.value === 'CONDITION_BASED'
    ? effectiveExpression(conditionState)
    : `Every ${Number(periodMs) / 1000}s`;

  // W1: alarms tab is gated on custom_function_examples
  const alarmsTabEnabled = features?.features?.custom_function_examples === true;
  const alarmsTabDisabledReason: string =
    features === null
      ? featuresLoadFailed
        ? "Couldn't read this deployment's agent features"
        : 'Loading agent features…'
      : features?.reasons?.custom_function_examples ?? "Couldn't read this deployment's agent features";

  // Names map for replaceSignalTokens (suggestion: review step "Scheme" shows signal names)
  const signalNames: Record<number, string> = Object.fromEntries(
    allSignals.map((s) => [s.signal_id, s.signal_name]),
  );

  // OBD signal helper: IDs 1000-1255 and 2000-6095 (inclusive) are OBD signals (spec
  // 2026-12-07-vss-6-1-signal-alignment D9, deployment/config/obd/obd_default_block.json).
  // When feature obd_pids is off, exclude them from signal options entirely.
  const obdPidsEnabled = features?.features?.obd_pids === true;
  const isObdSignal = (s: Signal) =>
    (s.signal_id >= 1000 && s.signal_id <= 1255) || (s.signal_id >= 2000 && s.signal_id <= 6095);
  const visibleSignals = obdPidsEnabled ? allSignals : allSignals.filter(s => !isObdSignal(s));

  // W2: builderSignalOptions uses visibleSignals so OBD filter applies to condition/alarm builders too.
  const builderSignalOptions = visibleSignals.map(s => ({
    value: String(s.signal_id),
    label: `${s.signal_name} (${s.signal_id})`,
  }));

  // T6.1b: Read DTCs section — gate checks
  const udsDtcFetchEnabled = features?.features?.uds_dtc_fetch === true;
  const condBasedFetchEnabled = features?.features?.condition_based_fetch === true;
  const minFetchMs = features?.fetch?.min_trigger_interval_ms ?? FWE_MIN_FETCH_INTERVAL_MS;

  // W1: DTC toggle disabled when include_active_dtcs is off, OR when it is on but bufferAboveOne is off.
  const dtcFeatureOff = features?.features?.include_active_dtcs !== true;
  const dtcLakeOff = features?.features?.include_active_dtcs === true && features?.bufferAboveOne !== true;
  const dtcDisabled = dtcFeatureOff || dtcLakeOff;

  const fetchPendingEcuOpt = { value: String(fetchPendingEcu), label: `ECU${fetchPendingEcu}` };
  const fetchPendingSubFuncOpt = SUBFUNC_OPTIONS.find(o => o.value === String(fetchPendingSubFunc)) ?? SUBFUNC_OPTIONS[0];
  const fetchPendingTimingOpt = fetchPendingType === 'time'
    ? { value: 'time', label: 'Every N s' }
    : { value: 'condition', label: 'When this condition holds' };
  const fetchTimingOptions = [
    { value: 'time', label: 'Every N s' },
    // MUTANT: removing the condBasedFetchEnabled gate shows condition when feature is off
    ...(condBasedFetchEnabled ? [{ value: 'condition', label: 'When this condition holds' }] : []),
  ];

  const signalOptions = visibleSignals.map(s => ({
    value: String(s.signal_id),
    label: `${s.signal_name} (${s.signal_group})`,
    description: `ID: ${s.signal_id} | ${s.vss_path} | ${s.unit}`,
    tags: [s.signal_group],
  }));

  // Enriched signal list for the review step (includes MRET in alarms mode)
  const enrichedForReview = withTriggerNamesSignal(
    selectedSignalOptions.map((s: any) => Number(s.value)),
    conditionState,
    allSignals,
  );

  const summaryItems = (
    <ColumnLayout columns={3} variant="text-grid">
      <div><Box variant="awsui-key-label">Name</Box><div>{name || '—'}</div></div>
      <div><Box variant="awsui-key-label">Type</Box><div>{schemeType.label}</div></div>
      <div>
        <Box variant="awsui-key-label">Scheme</Box>
        <div>{replaceSignalTokens(reviewExpression, signalNames)}</div>
      </div>
      <div>
        <Box variant="awsui-key-label">Signals</Box>
        <div>{enrichedForReview.length}</div>
      </div>
      <div>
        <Box variant="awsui-key-label">Vehicle models</Box>
        <div>{vehicleModelRestriction?.label || 'All models'}</div>
      </div>
      <div><Box variant="awsui-key-label">Event Ref</Box><div>{eventRef?.label || '—'}</div></div>
      <div><Box variant="awsui-key-label">Starts</Box><div data-testid="review-starts">{startIso ?? 'When assigned'}</div></div>
      <div><Box variant="awsui-key-label">Expires</Box><div data-testid="review-expires">{expiryIso ?? 'No expiry'}</div></div>
      {lockedVehicle && <div><Box variant="awsui-key-label">Target Vehicle</Box><div>{lockedVehicle}</div></div>}
    </ColumnLayout>
  );

  const totalSignals = enrichedForReview.length;
  const coverageTable = coverageByModel && coverageByModel.length > 0 ? (
    <SpaceBetween size="xs">
      <Box variant="awsui-key-label">Coverage by model</Box>
      <Table
        data-testid="coverage-by-model"
        items={coverageByModel}
        columnDefinitions={[
          { id: 'model', header: 'Model', cell: (r: any) => r.modelManifestName },
          { id: 'manifest', header: 'Decoder manifest', cell: (r: any) => r.decoderManifest || '—' },
          {
            id: 'decodable',
            header: 'Signals decodable',
            cell: (r: any) => {
              if (r.code) return `Not sent: ${r.code}`;
              const undecodable = (r.undecodableSignals ?? []).length;
              return `${totalSignals - undecodable} of ${totalSignals}`;
            },
          },
          {
            id: 'condition',
            header: 'Condition decodable',
            cell: (r: any) => r.code ? '—' : (r.conditionDecodable ? 'Yes' : 'No'),
          },
          { id: 'unresolved', header: 'Unresolved reason', cell: (r: any) => r.unresolvedReason || '—' },
        ]}
      />
    </SpaceBetween>
  ) : null;

  const coverageErrorAlert = coverageError ? (
    <Alert type="error" data-testid="coverage-error">{coverageError}</Alert>
  ) : null;

  // Estimate body — reuses the same shape as /validate; passed to EstimatePanel.
  // Built whenever estimateInputsOk (name set, no event-capture or S&F errors).
  const estimateInputsOk = name.trim() !== '' && !scheduleErr
    && !eventCaptureError(eventCapture, schemeType.value)
    && !snfError(snf, features?.storeAndForward?.maxPartitionBytes ?? 0);
  const estimateBody: Record<string, unknown> | null = estimateInputsOk ? (() => {
    const { collectionScheme, signalsToCollect } = buildCreateScheme();
    return {
      campaignName: name,
      collectionScheme,
      signalsToCollect,
      ...scheduleFields(),
      ...(vehicleModelRestriction?.value ? { restrictToDecoderManifest: vehicleModelRestriction.value } : {}),
      ...(isSafetyCampaign && eventRef ? { eventRef: eventRef.value } : {}),
    };
  })() : null;

  // Hint shown when the estimate panel is armed but the body is null (inputs not yet valid).
  // Shows the exact blocking reason so the user knows what to fix — avoids vague "above" references.
  const estimateHint: string = (() => {
    if (name.trim() === '') return 'No estimate: set a campaign name.';
    if (scheduleErr) return `No estimate: ${scheduleErr}`;
    const capErr = eventCaptureError(eventCapture, schemeType.value);
    if (capErr) return `No estimate: ${capErr}`;
    const snfErr = snfError(snf, features?.storeAndForward?.maxPartitionBytes ?? 0);
    if (snfErr) return `No estimate: ${snfErr}`;
    return 'No estimate: loading settings…';
  })();

  // Build the condition section for the configure step
  const conditionSection = schemeType.value === 'CONDITION_BASED' ? (
    <>
      <FormField label="Condition source">
        <Select
          selectedOption={isSafetyCampaign ? { value: 'event', label: 'From safety event' } : { value: 'manual', label: 'Manual expression' }}
          onChange={({ detail }) => {
            const isEvent = detail.selectedOption.value === 'event';
            setIsSafetyCampaign(isEvent);
            if (!isEvent) { setEventRef(null); }
          }}
          options={[
            { value: 'manual', label: 'Manual expression', description: 'Pick signal, operator, and threshold' },
            { value: 'event', label: 'From safety event', description: 'Auto-populate from event catalog' },
          ]}
        />
      </FormField>

      {isSafetyCampaign ? (
        // Safety-event path: simple signal/op/threshold (locked from event)
        <>
          <FormField label="Safety event">
            <Select
              selectedOption={eventRef}
              onChange={({ detail }) => {
                setEventRef(detail.selectedOption);
                const evt = events.find((e: any) => e.event_id === detail.selectedOption.value);
                if (evt) {
                  // Seed conditionState with the event's condition as a match_all builder row
                  const signalId = evt.signal_id != null ? Number(evt.signal_id) : 0;
                  const op = evt.threshold_operator || '>';
                  const threshold = evt.threshold_value != null ? Number(evt.threshold_value) : 0;
                  const seededShape = {
                    mode: 'match_all' as const,
                    rows: [{ kind: 'comparison' as const, signalId, op: op as any, threshold }],
                  };
                  setConditionState({
                    mode: 'builder',
                    builder: seededShape,
                    alarms: [],
                    expression: '',
                  });
                }
              }}
              options={events.filter(e => e.category === 'safety').map(e => ({
                value: e.event_id, label: e.event_id,
                description: `${e.description || ''} · severity ${severityLabel(e.severity ?? e.severity_hint)}`,
              }))}
              placeholder="Select safety event" filteringType="auto"
            />
          </FormField>
        </>
      ) : (
        // Manual path: three-tab condition builder
        <FormField label="Condition">
          <Tabs
            activeTabId={conditionState.mode}
            onChange={({ detail }) => {
              const newMode = detail.activeTabId as ConditionState['mode'];
              setConditionState((prev) => {
                // Switching to expression: copy effective expression into text
                if (newMode === 'expression') {
                  return {
                    ...prev,
                    mode: 'expression',
                    expression: effectiveExpression(prev),
                  };
                }
                // Switching back to builder/alarms: re-seed from last builder/alarms state (no text parsing)
                return { ...prev, mode: newMode };
              });
              // When alarms tab is chosen, default trigger mode to ALWAYS and min interval to 0
              if (newMode === 'alarms') {
                setTriggerMode({ value: 'ALWAYS', label: 'Always' });
                setMinIntervalMs('0');
              }
            }}
            tabs={[
              {
                id: 'builder',
                label: 'Builder',
                content: (
                  <ConditionBuilder
                    shape={conditionState.builder}
                    onChange={(shape) =>
                      setConditionState((prev) => ({ ...prev, builder: shape }))
                    }
                    signals={builderSignalOptions}
                  />
                ),
              },
              {
                id: 'alarms',
                label: 'Any of these alarms rises',
                disabled: !alarmsTabEnabled,
                content: (
                  <SpaceBetween size="s">
                    <Box variant="p">
                      Any alarm&apos;s rising edge fires the campaign; the car records which alarms
                      fired in MultiRisingEdgeTrigger.
                    </Box>
                    <AlarmTriggerBuilder
                      rows={conditionState.alarms.length > 0
                        ? conditionState.alarms
                        : [{ kind: 'alarm', name: '', condition: { cmp: '>', left: { signal: 0 }, right: { const: 0 } } }]
                      }
                      onChange={(rows) =>
                        setConditionState((prev) => ({ ...prev, alarms: rows }))
                      }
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
                    value={conditionState.expression}
                    onChange={(value) =>
                      setConditionState((prev) => ({ ...prev, expression: value }))
                    }
                    campaignName={name}
                    restrictToDecoderManifest={vehicleModelRestriction?.value || undefined}
                    signalsToCollect={selectedSignalOptions.map((s: any) => Number(s.value))}
                    signals={builderSignalOptions}
                    schemeType={schemeType.value}
                  />
                ),
              },
            ]}
          />
          {!alarmsTabEnabled && (
            <Box variant="small" color="text-status-inactive" data-testid="alarms-tab-disabled-reason">
              Alarms mode: {alarmsTabDisabledReason}
            </Box>
          )}
          {/* W7 operator notes — spec D5 items F4, F7, F8, F18 */}
          <Box variant="small" color="text-status-inactive" data-testid="condition-operator-notes">
            <ul style={{ margin: 0, paddingLeft: '1.2em' }}>
              <li>A condition is false until every signal in it has a value</li>
              <li>Nothing fires in the first minimum interval after the car&apos;s campaigns change</li>
              <li>Rising edge needs the condition to be false first</li>
              <li>Functions are evaluated continuously</li>
            </ul>
          </Box>
        </FormField>
      )}

      <ColumnLayout columns={2}>
        <FormField label="Trigger mode">
          <Select
            selectedOption={triggerMode}
            onChange={({ detail }) => setTriggerMode(detail.selectedOption)}
            options={[
              { value: 'RISING_EDGE', label: 'Rising Edge' },
              { value: 'ALWAYS', label: 'Always' },
            ]}
          />
        </FormField>
        <FormField label="Min trigger interval (ms)">
          <Input type="number" value={minIntervalMs} onChange={({ detail }) => setMinIntervalMs(detail.value)} />
        </FormField>
      </ColumnLayout>
    </>
  ) : (
    <FormField label="Collection period (ms)" constraintText="10,000 – 60,000 ms">
      <Input type="number" value={periodMs} onChange={({ detail }) => setPeriodMs(detail.value)} />
    </FormField>
  );

  const steps = [
    {
      title: 'Configure campaign',
      content: (
        <SpaceBetween size="s">
          {error && <Alert type="error">{error}</Alert>}
          <FormField label="Campaign name" constraintText="Lowercase letters, numbers, hyphens only">
            <Input value={name} onChange={({ detail }) => setName(detail.value.replace(/[^a-z0-9-]/g, ''))} placeholder="cms-safety-my-campaign" />
          </FormField>
          <FormField label="Description">
            <Textarea value={description} onChange={({ detail }) => setDescription(detail.value)} rows={2} />
          </FormField>
          <ColumnLayout columns={2}>
            <FormField label="Start time (UTC)" description="Leave empty to start when assigned"
              errorText={scheduleErr && scheduleErr.startsWith('Start') ? scheduleErr : undefined}>
              <SpaceBetween direction="horizontal" size="xs">
                <DatePicker data-testid="schedule-start-date" value={startDate} placeholder="YYYY/MM/DD"
                  onChange={({ detail }) => setStartDate(detail.value)} />
                <TimeInput data-testid="schedule-start-time" format="hh:mm" placeholder="hh:mm" value={startClock}
                  onChange={({ detail }) => setStartClock(detail.value)} />
              </SpaceBetween>
            </FormField>
            <FormField label="Expiry time (UTC)" description="Leave empty for no expiry"
              errorText={scheduleErr && !scheduleErr.startsWith('Start') ? scheduleErr : undefined}>
              <SpaceBetween direction="horizontal" size="xs">
                <DatePicker data-testid="schedule-expiry-date" value={expiryDate} placeholder="YYYY/MM/DD"
                  onChange={({ detail }) => setExpiryDate(detail.value)} />
                <TimeInput data-testid="schedule-expiry-time" format="hh:mm" placeholder="hh:mm" value={expiryClock}
                  onChange={({ detail }) => setExpiryClock(detail.value)} />
              </SpaceBetween>
            </FormField>
          </ColumnLayout>
          <FormField label="Vehicle models" description="Restrict collection to vehicles using a specific decoder manifest">
            <Select
              selectedOption={vehicleModelRestriction ?? { value: '', label: 'All models' }}
              onChange={({ detail }) => {
                setVehicleModelRestriction(detail.selectedOption.value ? detail.selectedOption : null);
              }}
              options={[
                { value: '', label: 'All models' },
                ...decoderManifests.map(m => ({
                  value: m.decoderManifestName,
                  label: `Only cars using ${m.decoderManifestName}`,
                })),
              ]}
              placeholder="All models"
            />
          </FormField>
          <FormField label="Scheme type">
            <Select
              selectedOption={schemeType}
              onChange={({ detail }) => setSchemeType(detail.selectedOption)}
              options={[
                { value: 'CONDITION_BASED', label: 'Condition-based', description: 'Collect when a condition is met' },
                { value: 'TIME_BASED', label: 'Time-based', description: 'Collect at regular intervals' },
              ]}
            />
          </FormField>
          {conditionSection}
          <EventCaptureOptions
            value={eventCapture}
            onChange={setEventCapture}
            schemeType={schemeType.value}
            features={features}
            featuresLoadFailed={featuresLoadFailed}
          />
          <StoreAndForwardPartitions
            value={snf}
            onChange={setSnf}
            signals={selectedSignalOptions.map((s: any) => ({ value: s.value, label: s.label }))}
            allSignals={builderSignalOptions}
            features={features}
            featuresLoadFailed={featuresLoadFailed}
            campaignName={name}
            restrictToDecoderManifest={vehicleModelRestriction?.value || undefined}
            signalsToCollect={selectedSignalOptions.map((s: any) => Number(s.value))}
            eventRef={eventRef?.value}
          />
          {/* T6.1b: Read DTCs section — gated by uds_dtc_fetch feature */}
          {udsDtcFetchEnabled && (
            <FormField
              label="Read DTCs"
              description="Fetch DTC data from vehicle ECUs using UDS 0x19 (requires a compatible FWE build)"
            >
              <SpaceBetween size="s">
                <ColumnLayout columns={3}>
                  <FormField label="ECU">
                    <Select
                      selectedOption={fetchPendingEcuOpt}
                      onChange={({ detail }) => setFetchPendingEcu(Number(detail.selectedOption.value))}
                      options={ECU_OPTIONS}
                    />
                  </FormField>
                  <FormField label="Sub-function">
                    <Select
                      selectedOption={fetchPendingSubFuncOpt}
                      onChange={({ detail }) => setFetchPendingSubFunc(Number(detail.selectedOption.value))}
                      options={SUBFUNC_OPTIONS}
                    />
                  </FormField>
                  <FormField label="Timing">
                    <Select
                      selectedOption={fetchPendingTimingOpt}
                      onChange={({ detail }) => {
                        const v = detail.selectedOption.value as 'time' | 'condition';
                        setFetchPendingType(v);
                        setFetchPendingTrigMode('RISING_EDGE');
                      }}
                      options={fetchTimingOptions}
                    />
                  </FormField>
                </ColumnLayout>

                {fetchPendingType === 'time' && (
                  <FormField label="Every (seconds)" constraintText="Minimum 1 second">
                    <Input
                      type="number"
                      value={fetchPendingSecs}
                      onChange={({ detail }) => setFetchPendingSecs(detail.value)}
                    />
                  </FormField>
                )}

                {fetchPendingType === 'condition' && condBasedFetchEnabled && (
                  <SpaceBetween size="s">
                    <ConditionExpressionEditor
                      value={fetchPendingExpr}
                      onChange={setFetchPendingExpr}
                      campaignName={name}
                      restrictToDecoderManifest={vehicleModelRestriction?.value || undefined}
                      signalsToCollect={selectedSignalOptions.map((s: any) => Number(s.value))}
                      schemeType="CONDITION_BASED"
                    />
                    <FormField label="Trigger mode">
                      <Select
                        selectedOption={{
                          value: fetchPendingTrigMode,
                          label: fetchPendingTrigMode === 'RISING_EDGE' ? 'Rising edge' : 'Always',
                        }}
                        onChange={({ detail }) =>
                          setFetchPendingTrigMode(detail.selectedOption.value as 'RISING_EDGE' | 'ALWAYS')
                        }
                        options={[
                          { value: 'RISING_EDGE', label: 'Rising edge' },
                          { value: 'ALWAYS', label: 'Always' },
                        ]}
                      />
                    </FormField>
                    {/* MUTANT: removing this Alert makes the Always-warning test fail */}
                    {fetchPendingTrigMode === 'ALWAYS' && (
                      <Alert type="info" data-testid="fetch-always-warning">
                        Queries the ECU about every {minFetchMs / 1000} s while the condition holds.
                      </Alert>
                    )}
                  </SpaceBetween>
                )}

                <Button
                  data-testid="fetch-add-btn"
                  onClick={() => {
                    const signalId = 900 + fetchPendingEcu;
                    const entry: FetchEntry =
                      fetchPendingType === 'condition' && condBasedFetchEnabled
                        ? {
                            signalId,
                            functionName: 'DTC_QUERY',
                            params: [fetchPendingEcu, fetchPendingSubFunc, -1],
                            conditionBased: {
                              conditionExpression: fetchPendingExpr,
                              triggerMode: fetchPendingTrigMode,
                            },
                          }
                        : {
                            signalId,
                            functionName: 'DTC_QUERY',
                            params: [fetchPendingEcu, fetchPendingSubFunc, -1],
                            executionFrequencyMs: Math.max(Number(fetchPendingSecs) * 1000, 1000),
                          };
                    setFetchEntries(prev => [...prev, entry]);
                  }}
                >
                  Add fetch query
                </Button>

                {fetchEntries.map((entry, i) => (
                  <Box key={i}>
                    <SpaceBetween direction="horizontal" size="xs">
                      <Box data-testid={`fetch-entry-${i}`}>{formatFetchEntry(entry)}</Box>
                      <Button
                        iconName="remove"
                        variant="icon"
                        ariaLabel="Remove fetch entry"
                        onClick={() => setFetchEntries(prev => prev.filter((_, j) => j !== i))}
                      />
                    </SpaceBetween>
                  </Box>
                ))}
              </SpaceBetween>
            </FormField>
          )}
          {/* T6.1a: Include active DTCs toggle (gated by include_active_dtcs feature; also requires bufferAboveOne) */}
          <FormField label="Active DTCs">
            <Toggle
              data-testid="dtc-toggle"
              checked={diagnosticsMode}
              onChange={({ detail }) => setDiagnosticsMode(detail.checked)}
              disabled={dtcDisabled}
            >
              Include active DTCs
            </Toggle>
            {dtcFeatureOff && (
              <Box
                data-testid="dtc-disabled-reason"
                variant="small"
                color="text-status-inactive"
              >
                {features?.reasons?.include_active_dtcs ?? "Active DTCs are not enabled in this deployment\u2019s FWE agent (feature include_active_dtcs)"}
              </Box>
            )}
            {dtcLakeOff && (
              <Box
                data-testid="dtc-disabled-reason"
                variant="small"
                color="text-status-inactive"
              >
                {features?.reasons?.include_active_dtcs_lake ?? "Active DTC reporting requires a lake-capable agent (requires bufferAboveOne)"}
              </Box>
            )}
          </FormField>
        </SpaceBetween>
      ),
    },
    {
      title: 'Select signals',
      content: (
        <SpaceBetween size="s">
          <FormField label="Signals to collect" description={`${selectedSignalOptions.length} of ${signalOptions.length} selected`}>
            <SpaceBetween size="xs">
              <SpaceBetween direction="horizontal" size="xs">
                <Badge color={selectedSignalOptions.length === signalOptions.length ? 'green' : 'grey'}>
                  {selectedSignalOptions.length} / {signalOptions.length}
                </Badge>
                <button
                  type="button"
                  onClick={() => setSelectedSignalOptions([...signalOptions])}
                  style={{ background: 'none', border: 'none', color: '#0972d3', cursor: 'pointer', textDecoration: 'underline', padding: 0, fontSize: 'inherit' }}
                >Select all</button>
                {selectedSignalOptions.length > 0 && (
                  <button
                    type="button"
                    onClick={() => setSelectedSignalOptions([])}
                    style={{ background: 'none', border: 'none', color: '#0972d3', cursor: 'pointer', textDecoration: 'underline', padding: 0, fontSize: 'inherit' }}
                  >Clear all</button>
                )}
                {allSignals.length > 0 && (
                  <Select
                    selectedOption={null}
                    onChange={({ detail }) => {
                      const group = detail.selectedOption.value;
                      if (!group) return;
                      const groupSignalIds = new Set(visibleSignals.filter(s => s.signal_group === group).map(s => String(s.signal_id)));
                      const currentIds = new Set(selectedSignalOptions.map(o => o.value));
                      const alreadyAllSelected = [...groupSignalIds].every(id => currentIds.has(id));
                      if (alreadyAllSelected) {
                        setSelectedSignalOptions(selectedSignalOptions.filter(o => !groupSignalIds.has(o.value)));
                      } else {
                        const newOptions = signalOptions.filter(o => groupSignalIds.has(o.value) && !currentIds.has(o.value));
                        setSelectedSignalOptions([...selectedSignalOptions, ...newOptions]);
                      }
                    }}
                    options={[...new Set(visibleSignals.map(s => s.signal_group))].sort().map(g => ({ value: g, label: `Toggle: ${g}` }))}
                    placeholder="Toggle group..."
                    filteringType="auto"
                  />
                )}
              </SpaceBetween>
              <Multiselect
                selectedOptions={selectedSignalOptions}
                onChange={({ detail }) => setSelectedSignalOptions([...detail.selectedOptions])}
                options={signalOptions} filteringType="auto"
                placeholder="Search and select signals" tokenLimit={10}
              />
              {/* T6.1a: OBD-II group note shown when obd_pids feature is on */}
              {obdPidsEnabled && (
                <Box
                  data-testid="obd-group-note"
                  variant="small"
                  color="text-status-inactive"
                >
                  OBD-II (IDs 1000–1255 and 2000–6095): Read from the car&apos;s OBD port at most every 5 s, whatever the campaign period.
                </Box>
              )}
            </SpaceBetween>
          </FormField>
          {selectedSignalOptions.length > 0 && (
            <Box>
              <Box variant="awsui-key-label" margin={{ bottom: 'xs' }}>Selected by group</Box>
              <SpaceBetween direction="horizontal" size="xs">
                {Object.entries(
                  selectedSignalOptions.reduce((acc: Record<string, number>, opt) => {
                    const sig = visibleSignals.find(s => String(s.signal_id) === opt.value);
                    const group = sig?.signal_group || 'other';
                    acc[group] = (acc[group] || 0) + 1;
                    return acc;
                  }, {})
                ).sort(([a], [b]) => a.localeCompare(b)).map(([group, count]) => (
                  <Badge key={group} color="blue">{group}: {count}</Badge>
                ))}
              </SpaceBetween>
            </Box>
          )}
        </SpaceBetween>
      ),
    },
  ];

  if (lockedVehicle) {
    steps.push({
      title: 'Review & create',
      content: (
        <SpaceBetween size="s">
          {error && <Alert type="error">{error}</Alert>}
          {summaryItems}
          {coverageErrorAlert}
          {coverageTable}
          <SpaceBetween size="xs">
            {!estimateArmed && (
              <Button onClick={() => setEstimateArmed(true)} data-testid="get-estimate-btn">Get estimate</Button>
            )}
            {estimateArmed && estimateBody === null && (
              <Box color="text-status-warning">
                {estimateHint}
              </Box>
            )}
            <EstimatePanel body={estimateArmed ? estimateBody : null} vins={[lockedVehicle]} />
          </SpaceBetween>
        </SpaceBetween>
      ),
    });
  } else {
    steps.push({
      title: 'Assign targets',
      isOptional: true,
      content: (
        <SpaceBetween size="s">
          {error && <Alert type="error">{error}</Alert>}
          {summaryItems}
          {coverageErrorAlert}
          {coverageTable}
          <SpaceBetween size="xs">
            {!estimateArmed && (
              <Button onClick={() => setEstimateArmed(true)} data-testid="get-estimate-btn">Get estimate</Button>
            )}
            {estimateArmed && estimateBody === null && (
              <Box color="text-status-warning">
                {estimateHint}
              </Box>
            )}
            <EstimatePanel body={estimateArmed ? estimateBody : null} />
          </SpaceBetween>
          <Table
            header={<Header counter={`(${selectedVehicles.length} selected)`}
              description="Leave empty to create without vehicle assignment">Vehicles</Header>}
            selectionType="multi"
            selectedItems={selectedVehicles}
            onSelectionChange={({ detail }) => setSelectedVehicles(detail.selectedItems)}
            items={vehicles}
            columnDefinitions={[
              { id: 'vin', header: 'VIN', cell: (v: any) => v.vin || v.vehicleId },
              { id: 'make', header: 'Make/Model', cell: (v: any) => `${v.make || ''} ${v.model || ''}`.trim() || '—' },
              { id: 'fleet', header: 'Fleet', cell: (v: any) => v.fleet_name || v.fleetName || '—' },
            ]}
            empty={<Box textAlign="center">No vehicles found</Box>}
          />
        </SpaceBetween>
      ),
    });
  }

  return (
    <Wizard
      i18nStrings={{
        stepNumberLabel: n => `Step ${n}`,
        collapsedStepsLabel: (step, total) => `Step ${step} of ${total}`,
        submitButton: submitLabel,
        cancelButton: 'Cancel', previousButton: 'Previous', nextButton: 'Next',
      }}
      onCancel={handleDismiss}
      onSubmit={handleSubmit}
      activeStepIndex={activeStep}
      onNavigate={({ detail }) => {
        // A schedule error blocks leaving the configure step forward (Wizard has no per-step disabled Next).
        if (scheduleErr && detail.requestedStepIndex > activeStep) return;
        setActiveStep(detail.requestedStepIndex);
        // Fetch coverage when entering the review/assign step (last step = index 2),
        // only when the user has set a campaign name (non-empty).
        if (detail.requestedStepIndex === 2 && name.trim()) {
          fetchCoverage(enrichedForReview.map((x: any) => Number(x)));
        }
      }}
      isLoadingNextStep={submitting}
      steps={steps}
    />
  );
};

export default CreateCampaignWizard;
