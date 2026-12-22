// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Shared condition-field logic for campaign create/edit forms.
//
// Grammar mirrors campaign_validation._CONDITION_PATTERN (Python):
//   signal( N ) OP value
//   OP ∈ { >= <= != > < == }
//   value = -?\d+(\.\d+)?
//
// Used by CreateCampaignWizard and CampaignViewer's edit form so that both
// enforce the same rules as the server.

/**
 * Matches a simple single-comparison condition expression.
 * Whitespace around the signal ID and operator is optional, mirroring the
 * Python API's _CONDITION_PATTERN exactly.
 */
export const SIMPLE_COND_RE =
  /^\s*signal\(\s*(\d+)\s*\)\s*(>=|<=|!=|>|<|==)\s*(-?\d+(?:\.\d+)?)\s*$/;

/**
 * Matches a valid threshold value.
 * Accepts: integer or decimal, optionally negative (e.g. 0, -5, 3.14, -12.5).
 * Rejects: scientific notation (1e3), leading dot (.5), leading plus (+5).
 */
export const THRESHOLD_RE = /^-?\d+(?:\.\d+)?$/;

/**
 * Returns an error message if the threshold string is invalid, or null if valid.
 * Invalid cases: empty, scientific notation (1e3), leading dot (.5), leading plus (+5).
 */
export function validateThreshold(value: string): string | null {
  const v = value.trim();
  if (v === '') return 'Threshold is required';
  if (!THRESHOLD_RE.test(v))
    return 'Enter a numeric threshold (negative and decimal numbers are fine)';
  return null;
}

/** Largest minimumIntervalMs the API accepts (D5: 0 to 2^32-1). */
export const MAX_MIN_INTERVAL_MS = 4294967295;

/**
 * Returns an error message if the minimum trigger interval string is invalid, or null.
 * D5: an integer from 0 to 4,294,967,295 ms.
 */
export function validateMinInterval(value: string): string | null {
  const v = value.trim();
  if (v === '') return 'Min trigger interval is required';
  if (!/^\d+$/.test(v) || Number(v) > MAX_MIN_INTERVAL_MS)
    return `Min trigger interval must be a whole number of ms from 0 to ${MAX_MIN_INTERVAL_MS}`;
  return null;
}

/**
 * The car evaluates a condition only over the scheme's collected signals (API rule CONDITION_SIGNAL_NOT_COLLECTED).
 * Returns an error message when `conditionSignalId` is not among `collected`, else null.
 */
export function conditionNotCollectedError(conditionSignalId: string | number | undefined,
                                           collected: Array<string | number>): string | null {
  if (conditionSignalId === undefined || conditionSignalId === null || String(conditionSignalId) === '') return null;
  const ids = new Set(collected.map((x) => String(x)));
  if (ids.has(String(conditionSignalId))) return null;
  return `Add the condition's signal (${conditionSignalId}) to the signals to collect: the car evaluates conditions only over collected signals`;
}

/** Inputs the create wizard checks before it calls the API. */
export interface WizardSubmitInput {
  schemeType: string;
  isSafetyCampaign: boolean;   // safety path: the threshold comes from the event and its input is disabled
  eventRef?: string;           // the chosen safety event (safety path only)
  threshold: string;
  minInterval: string;
  conditionSignalId?: string;
  signals: string[];
  decoderManifest?: string;
}

/** First problem that should stop the wizard's submit, or null. Order: condition, interval, collection, manifest. */
export function wizardSubmitError(i: WizardSubmitInput): string | null {
  if (i.schemeType === 'CONDITION_BASED') {
    if (!i.isSafetyCampaign) {
      const t = validateThreshold(i.threshold);
      if (t) return `Condition threshold: ${t}`;
    }
    if (i.isSafetyCampaign && !i.eventRef) return 'Choose the safety event';
    if (!i.conditionSignalId) return "Choose the condition's signal";
    const m = validateMinInterval(i.minInterval);
    if (m) return `Trigger interval: ${m}`;
    const c = conditionNotCollectedError(i.conditionSignalId, i.signals);
    if (c) return c;
  }
  if (!i.decoderManifest) return 'Please select a decoder manifest before submitting.';
  return null;
}
