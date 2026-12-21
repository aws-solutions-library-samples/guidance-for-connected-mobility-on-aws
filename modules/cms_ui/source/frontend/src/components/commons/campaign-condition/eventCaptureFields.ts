// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * eventCaptureFields.ts — pure helpers for the EventCaptureOptions section
 * (spec 2026-12-02 §D4, T7.2a-1).
 *
 * No React, no Cloudscape, no network calls.
 */

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface EventCaptureValue {
  postTriggerSeconds: string;
  preTrigger: {
    enabled: boolean;
    beforeSeconds: string;
    afterSeconds: string;
    sampleEveryMs: string;
  };
  storeWhileOffline: boolean;
  compress: boolean;
}

export interface AgentFeatures {
  features: {
    custom_function_examples?: boolean;
    named_signal_interface?: boolean;
    store_and_forward?: boolean;
    upload_on_request?: boolean;
    obd_pids?: boolean;
    include_active_dtcs?: boolean;
    uds_dtc_fetch?: boolean;
    condition_based_fetch?: boolean;
  };
  bufferAboveOne: boolean;
  storeAndForward: {
    maxPartitionBytes?: number;
    maxCarBytes?: number;
  };
  /** Deployment settings for FWE fetch behaviour. */
  fetch?: {
    min_trigger_interval_ms?: number;
  };
  reasons: Record<string, string>;
}

/** Minimum fetch trigger interval when the features endpoint does not expose one. */
export const FWE_MIN_FETCH_INTERVAL_MS = 5000;

/** A single signalsToFetch entry produced by the Read DTCs section (spec §D5, T6.1b). */
export interface FetchEntry {
  signalId: number;
  functionName: 'DTC_QUERY';
  /** [target (ECU number), UDS 0x19 sub-function, -1 (status mask)] */
  params: [number, number, number];
  /** Time-based: collection interval in ms (mutually exclusive with conditionBased). */
  executionFrequencyMs?: number;
  /** Maximum number of executions (0 = unlimited). */
  maxExecutionCount?: number;
  /** Condition-based (gated by features.condition_based_fetch). */
  conditionBased?: {
    conditionExpression: string;
    triggerMode: 'RISING_EDGE' | 'ALWAYS';
  };
}

/**
 * Format a FetchEntry as a human-readable string for the campaign viewer.
 *
 * Examples:
 *   "Read DTCs from ECU3 (0x02) every 30 s"
 *   "Read DTCs from ECU3 (0x02) when signal(40) > 5 (rising edge)"
 */
export function formatFetchEntry(entry: FetchEntry): string {
  // W3: guard missing or non-numeric params — entries from stored templates may omit params.
  const params = entry.params;
  if (!Array.isArray(params) || typeof params[0] !== 'number' || typeof params[1] !== 'number') {
    return 'DTC query (unknown format)';
  }
  const ecuNum = params[0];
  // W3: target -1 means "all ECUs" (status mask scan without a specific ECU target).
  const ecuLabel = ecuNum === -1 ? 'all ECUs' : `ECU${ecuNum}`;
  const subFuncHex = `0x${params[1].toString(16).padStart(2, '0').toUpperCase()}`;
  const prefix = `Read DTCs from ${ecuLabel} (${subFuncHex})`;
  if (entry.conditionBased) {
    const mode = entry.conditionBased.triggerMode === 'ALWAYS' ? 'always' : 'rising edge';
    return `${prefix} when ${entry.conditionBased.conditionExpression} (${mode})`;
  }
  const freqSecs = (entry.executionFrequencyMs ?? 0) / 1000;
  // W3: show run limit when maxExecutionCount > 0.
  if (typeof entry.maxExecutionCount === 'number' && entry.maxExecutionCount > 0) {
    return `${prefix} every ${freqSecs} s (up to ${entry.maxExecutionCount} run${entry.maxExecutionCount === 1 ? '' : 's'})`;
  }
  return `${prefix} every ${freqSecs} s`;
}

// ---------------------------------------------------------------------------
// defaultEventCapture
// ---------------------------------------------------------------------------

export function defaultEventCapture(): EventCaptureValue {
  return {
    postTriggerSeconds: '',
    preTrigger: {
      enabled: false,
      beforeSeconds: '',
      afterSeconds: '',
      sampleEveryMs: '',
    },
    storeWhileOffline: false,
    compress: false,
  };
}

// ---------------------------------------------------------------------------
// preTriggerOptions
// ---------------------------------------------------------------------------

/**
 * Compute the collectionScheme fields implied by a pre-trigger history request.
 *
 * Example: (10, 5, 100) → { postTriggerCollectionDuration: 5000,
 *   perSignal: { maxSampleCount: 150, minimumSamplingIntervalMs: 100 } }
 *
 * Example: (1, 0, 300) → { postTriggerCollectionDuration: 0,
 *   perSignal: { maxSampleCount: 4, minimumSamplingIntervalMs: 300 } }
 */
export function preTriggerOptions(
  beforeS: number,
  afterS: number,
  sampleMs: number,
): {
  postTriggerCollectionDuration: number;
  perSignal: { maxSampleCount: number; minimumSamplingIntervalMs: number };
} {
  return {
    postTriggerCollectionDuration: Math.round(afterS * 1000),
    perSignal: {
      maxSampleCount: Math.ceil(((beforeS + afterS) * 1000) / sampleMs),
      minimumSamplingIntervalMs: sampleMs,
    },
  };
}

// ---------------------------------------------------------------------------
// eventCaptureSchemeFields
// ---------------------------------------------------------------------------

/**
 * Build the keys to merge into `collectionScheme`, emitting only non-default values.
 * An untouched section (defaultEventCapture()) returns {}.
 *
 * Rules:
 * - postTriggerCollectionDuration: CONDITION_BASED only; helper's afterSeconds wins when enabled
 * - spoolingMode: 'TO_DISK' only when storeWhileOffline
 * - compression: 'SNAPPY' only when compress
 * - signalOptions: written for every collected signal when pre-trigger helper is enabled
 */
export function eventCaptureSchemeFields(
  v: EventCaptureValue,
  schemeType: string,
  signalIds: number[],
): Record<string, unknown> {
  const result: Record<string, unknown> = {};

  if (schemeType === 'CONDITION_BASED') {
    if (v.preTrigger.enabled) {
      const beforeS = Number(v.preTrigger.beforeSeconds) || 0;
      const afterS = Number(v.preTrigger.afterSeconds) || 0;
      const sampleMs = Number(v.preTrigger.sampleEveryMs) || 1;
      const opts = preTriggerOptions(beforeS, afterS, sampleMs);
      if (opts.postTriggerCollectionDuration > 0) {
        result.postTriggerCollectionDuration = opts.postTriggerCollectionDuration;
      }
      if (signalIds.length > 0) {
        const signalOptions: Record<string, { maxSampleCount: number; minimumSamplingIntervalMs: number }> = {};
        for (const id of signalIds) {
          signalOptions[String(id)] = {
            maxSampleCount: opts.perSignal.maxSampleCount,
            minimumSamplingIntervalMs: opts.perSignal.minimumSamplingIntervalMs,
          };
        }
        result.signalOptions = signalOptions;
      }
    } else {
      const pts = v.postTriggerSeconds.trim();
      if (pts !== '' && Number(pts) > 0) {
        result.postTriggerCollectionDuration = Math.round(Number(pts) * 1000);
      }
    }
  }

  if (v.storeWhileOffline) {
    result.spoolingMode = 'TO_DISK';
  }

  if (v.compress) {
    result.compression = 'SNAPPY';
  }

  return result;
}

// ---------------------------------------------------------------------------
// eventCaptureError
// ---------------------------------------------------------------------------

/**
 * Returns a user-visible error message if the event capture settings are invalid,
 * or null if valid.
 *
 * Rules:
 * - postTriggerSeconds: 0–600 s, in steps of 0.001 s (whole milliseconds; when CONDITION_BASED and non-empty)
 * - pre-trigger beforeSeconds, afterSeconds: positive numbers (when helper enabled)
 * - pre-trigger sampleEveryMs: whole number ≥ 1 (when helper enabled)
 */
export function eventCaptureError(
  v: EventCaptureValue,
  schemeType: string,
): string | null {
  if (schemeType === 'CONDITION_BASED') {
    const pts = v.postTriggerSeconds.trim();
    if (pts !== '') {
      const n = Number(pts);
      // Accept any non-negative value whose × 1000 rounds to a whole integer (whole ms).
      // e.g. 1.001 s = 1001 ms is accepted; 1.0005 s = 1000.5 ms is refused.
      if (isNaN(n) || n < 0 || n > 600 || Math.abs(n * 1000 - Math.round(n * 1000)) >= 1e-6) {
        return 'Post-trigger: must be a whole number of milliseconds, 0–600 seconds';
      }
    }
  }

  if (v.preTrigger.enabled) {
    const beforeS = Number(v.preTrigger.beforeSeconds);
    if (!v.preTrigger.beforeSeconds.trim() || beforeS <= 0) {
      return 'Pre-trigger: before seconds must be a positive number';
    }
    const afterS = Number(v.preTrigger.afterSeconds);
    if (!v.preTrigger.afterSeconds.trim() || afterS <= 0) {
      return 'Pre-trigger: after seconds must be a positive number';
    }
    const sampleMs = Number(v.preTrigger.sampleEveryMs);
    if (
      !v.preTrigger.sampleEveryMs.trim() ||
      !Number.isInteger(sampleMs) ||
      sampleMs < 1
    ) {
      return 'Pre-trigger: sample interval must be a whole number ≥ 1 ms';
    }
  }

  return null;
}

// ---------------------------------------------------------------------------
// mergeSignalOptions
// ---------------------------------------------------------------------------

/**
 * Per-signal-key shallow merge.
 * T7.2a-2 will merge `dataPartitionId` into the result using this helper.
 */
export function mergeSignalOptions(
  a: Record<string, Record<string, unknown>>,
  b: Record<string, Record<string, unknown>>,
): Record<string, Record<string, unknown>> {
  const result: Record<string, Record<string, unknown>> = { ...a };
  for (const [key, bVal] of Object.entries(b)) {
    result[key] = { ...result[key], ...bVal };
  }
  return result;
}
