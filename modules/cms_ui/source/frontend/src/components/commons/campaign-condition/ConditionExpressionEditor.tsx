// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * ConditionExpressionEditor — text editor for FWE condition expressions (spec 2026-12-02 §D7, T7.1b).
 *
 * Renders a Cloudscape Textarea bound to a condition expression string.
 * Sends the expression to POST /campaigns/validate (via useValidateDebounced) and
 * surfaces the API's errors, warnings, and the human-readable `display` string.
 *
 * Does NOT render the parse tree, depth, or partitions — those belong to T7.1c / T7.2a.
 * Does NOT parse expressions in TypeScript — all parsing is server-side.
 */

import React from 'react';
import Alert from '@cloudscape-design/components/alert';
import Badge from '@cloudscape-design/components/badge';
import Box from '@cloudscape-design/components/box';
import FormField from '@cloudscape-design/components/form-field';
import Select from '@cloudscape-design/components/select';
import Spinner from '@cloudscape-design/components/spinner';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Textarea from '@cloudscape-design/components/textarea';

import { useValidateDebounced } from './useValidateDebounced';

// ---------------------------------------------------------------------------
// Function templates — grammar functions the user can insert
// ---------------------------------------------------------------------------

interface FunctionTemplate {
  value: string;
  label: string;
  template: string;
}

const FUNCTION_TEMPLATES: FunctionTemplate[] = [
  { value: 'last_window_min', label: 'last_window_min', template: 'last_window_min(signal(N), periodMs)' },
  { value: 'last_window_max', label: 'last_window_max', template: 'last_window_max(signal(N), periodMs)' },
  { value: 'last_window_avg', label: 'last_window_avg', template: 'last_window_avg(signal(N), periodMs)' },
  { value: 'prev_last_window_min', label: 'prev_last_window_min', template: 'prev_last_window_min(signal(N), periodMs)' },
  { value: 'prev_last_window_max', label: 'prev_last_window_max', template: 'prev_last_window_max(signal(N), periodMs)' },
  { value: 'prev_last_window_avg', label: 'prev_last_window_avg', template: 'prev_last_window_avg(signal(N), periodMs)' },
  { value: 'abs', label: 'abs', template: 'abs(signal(N))' },
  { value: 'ceil', label: 'ceil', template: 'ceil(signal(N))' },
  { value: 'floor', label: 'floor', template: 'floor(signal(N))' },
  { value: 'pow', label: 'pow', template: 'pow(signal(N), 2.0)' },
  { value: 'log', label: 'log', template: 'log(10.0, signal(N))' },
  { value: 'min', label: 'min', template: 'min(signal(N), signal(M))' },
  { value: 'max', label: 'max', template: 'max(signal(N), signal(M))' },
  { value: 'multi_rising_edge_trigger', label: 'multi_rising_edge_trigger', template: "multi_rising_edge_trigger('name', condition, ...)" },
];

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/** Append text at the end of `base`, inserting a space separator if needed. */
function appendToExpression(base: string, insertion: string): string {
  if (base.length === 0 || base.endsWith(' ')) return base + insertion;
  return base + ' ' + insertion;
}

// ---------------------------------------------------------------------------
// Props
// ---------------------------------------------------------------------------

export interface ConditionExpressionEditorProps {
  /** Current expression text. */
  value: string;
  /** Called on every edit. */
  onChange: (value: string) => void;
  /** Context needed to build the /validate body. */
  campaignName: string;
  /** When set, sent as restrictToDecoderManifest in the validate body (omitted for "All models"). */
  restrictToDecoderManifest?: string;
  signalsToCollect: number[];
  /**
   * Collection scheme type. Validation is only performed for 'CONDITION_BASED'
   * campaigns with a non-empty expression.
   */
  schemeType: string;
  /**
   * Optional signal catalog. When provided, an "Insert signal" picker and a
   * "Functions" picker are shown below the textarea (spec 2026-12-02 §D5 W7).
   */
  signals?: { value: string; label: string }[];
  /**
   * Optional event reference for event-based campaigns. When provided, included
   * in the /validate body so the server can validate the expression in context
   * (the handler returns CAMPAIGN_NAME_INVALID for safety-campaign names without it).
   */
  eventRef?: string;
  /** For tests only — injected fetcher, omitted in production. */
  fetcher?: (url: string, init: RequestInit) => Promise<Response>;
  /** Debounce override for tests (default 350 ms). */
  debounceMs?: number;
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

export const ConditionExpressionEditor: React.FC<ConditionExpressionEditorProps> = ({
  value,
  onChange,
  campaignName,
  restrictToDecoderManifest,
  signalsToCollect,
  schemeType,
  signals,
  eventRef,
  fetcher,
  debounceMs,
}) => {
  // Only POST when the scheme is CONDITION_BASED and there is text to validate.
  const shouldValidate = schemeType === 'CONDITION_BASED' && value.trim().length > 0;

  // Build the /validate body. The hook serialises this to JSON internally, so a
  // new object reference on each render is safe — it won't re-trigger the debounce.
  const validateBody: Record<string, unknown> | null = shouldValidate
    ? {
        campaignName,
        ...(restrictToDecoderManifest ? { restrictToDecoderManifest } : {}),
        ...(eventRef ? { eventRef } : {}),
        collectionScheme: {
          type: 'CONDITION_BASED',
          conditionExpression: value,
        },
        signalsToCollect: signalsToCollect,
      }
    : null;

  const { result, loading, error } = useValidateDebounced({
    body: validateBody,
    debounceMs,
    fetcher,
  });

  // The constraint text shows the API's display (humanised expression), or
  // nothing before the first successful response.
  const constraintText = result?.display || undefined;

  const handleInsertSignal = (signalValue: string) => {
    onChange(appendToExpression(value, `signal(${signalValue})`));
  };

  const handleInsertFunction = (fnValue: string) => {
    const tpl = FUNCTION_TEMPLATES.find((f) => f.value === fnValue);
    if (tpl) onChange(appendToExpression(value, tpl.template));
  };

  return (
    <FormField label="Expression" constraintText={constraintText}>
      <SpaceBetween size="xs">
        <Textarea
          value={value}
          onChange={({ detail }) => onChange(detail.value)}
          rows={3}
        />

        {signals && signals.length > 0 && (
          <SpaceBetween direction="horizontal" size="xs">
            <FormField label="Insert signal">
              <Select
                selectedOption={null}
                onChange={({ detail }) => handleInsertSignal(detail.selectedOption.value!)}
                options={signals}
                filteringType="auto"
                placeholder="Choose signal…"
              />
            </FormField>

            <FormField label="Functions">
              <Select
                selectedOption={null}
                onChange={({ detail }) => handleInsertFunction(detail.selectedOption.value!)}
                options={FUNCTION_TEMPLATES}
                filteringType="auto"
                placeholder="Choose function…"
              />
            </FormField>
          </SpaceBetween>
        )}
      </SpaceBetween>

      {loading && (
        <Box margin={{ top: 'xs' }}>
          <Spinner size="normal" /> Validating…
        </Box>
      )}

      {error && (
        <Alert type="error" statusIconAriaLabel="Error">
          {error}
        </Alert>
      )}

      {result && !result.ok && (result.errors?.length ?? 0) > 0 && (
        <Box margin={{ top: 'xs' }}>
          {(result.errors ?? []).map((e, i) => (
            <Box key={i} variant="p">
              <Badge color="red">{e.code}</Badge>{' '}
              {e.message}
            </Box>
          ))}
        </Box>
      )}

      {result && (result.warnings?.length ?? 0) > 0 && (
        <Box margin={{ top: 'xs' }}>
          {(result.warnings ?? []).map((w, i) => (
            <Box key={i} variant="p">
              <Badge color="blue">{w.code}</Badge>{' '}
              {w.message}
            </Box>
          ))}
        </Box>
      )}
    </FormField>
  );
};

export default ConditionExpressionEditor;
