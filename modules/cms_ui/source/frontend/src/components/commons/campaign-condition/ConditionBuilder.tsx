// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * ConditionBuilder — visual builder for match_all / match_any conditions (spec 2026-12-02 §D5, T7.1c).
 *
 * Props:
 *   shape    — BuilderShape with mode 'match_all' | 'match_any'
 *   onChange — called with the new BuilderShape after every edit
 *   signals  — available signals { value: string; label: string }[]
 */

import React, { useState } from 'react';
import Button from '@cloudscape-design/components/button';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import SegmentedControl from '@cloudscape-design/components/segmented-control';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';

import {
  WINDOW_FUNCTIONS,
  type BuilderMode,
  type BuilderShape,
  type ComparisonRow,
  type WindowFn,
  type Op,
} from './conditionTree';
import { validateThreshold } from '../../data-processing/campaignCondition';

// ---------------------------------------------------------------------------
// Exported threshold validation helper (W9)
// ---------------------------------------------------------------------------

/**
 * Normalise threshold text before comparing to `String(Number(text))` so that
 * valid but non-canonical forms (`1.0`, `12.50`, `-0`, `007`) are accepted.
 *
 * Rules (spec cycle-3 W9):
 *   - strip leading zeros before the integer part   : `007` → `7`, `-007` → `-7`
 *   - strip trailing fractional zeros               : `12.50` → `12.5`, `1.0` → `1`, `1.` → `1`
 *   - map `-0` / `-0.0` → `0`                       : avoids `String(Number('-0'))` = `'0'` mismatch
 */
function normalizeThresholdText(t: string): string {
  return t
    .replace(/^(-?)0+(?=\d)/, '$1')    // strip leading zeros: 007 → 7, -007 → -7
    .replace(/(\.\d*?)0+$/, '$1')       // strip trailing frac zeros: 12.50 → 12.5, 1.0 → 1.
    .replace(/\.$/, '')                 // strip trailing dot: 1. → 1
    .replace(/^-0$/, '0');              // map -0 → 0
}

/**
 * Returns an error string if the threshold text cannot be sent exactly, or null if valid.
 *
 * Validates format via `validateThreshold` first, then checks whether the number would lose
 * precision (exponent notation or rounding) after normalization.
 *
 * Exported so `AlarmTriggerBuilder` and other callers share the same check.
 */
export function thresholdIssue(text: string): string | null {
  const baseError = validateThreshold(text);
  if (baseError !== null) return baseError;
  const trimmed = text.trim();
  const normalized = normalizeThresholdText(trimmed);
  const serialized = String(Number(normalized));
  if (serialized.includes('e') || serialized !== normalized) {
    return "This number can't be sent exactly; use at most 15 significant digits";
  }
  return null;
}

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface SignalOption {
  value: string;
  label: string;
}

export interface ConditionBuilderProps {
  shape: BuilderShape;
  onChange: (shape: BuilderShape) => void;
  signals: SignalOption[];
}

// ---------------------------------------------------------------------------
// Constants — operand options
// ---------------------------------------------------------------------------

const OPERAND_VALUE_OPTION = { value: 'value', label: 'Value' };

const WINDOW_OPERAND_OPTIONS = WINDOW_FUNCTIONS.map((fn) => ({
  value: fn,
  label: fn
    .replace(/_/g, ' ')
    .replace(/\b\w/g, (c) => c.toUpperCase()),
}));

const ALL_OPERAND_OPTIONS = [OPERAND_VALUE_OPTION, ...WINDOW_OPERAND_OPTIONS];

const OPERATOR_OPTIONS: { value: Op; label: string }[] = [
  { value: '>', label: '>' },
  { value: '>=', label: '>=' },
  { value: '<', label: '<' },
  { value: '<=', label: '<=' },
  { value: '==', label: '==' },
  { value: '!=', label: '!=' },
];

const DEFAULT_PERIOD_MS = 1000;

// ---------------------------------------------------------------------------
// Helper: build a default empty ComparisonRow
// ---------------------------------------------------------------------------

/** Text for a number held in a row; NaN (invalid text before a remount) shows as empty. */
export function numText(n: number): string {
  return Number.isNaN(n) ? '' : String(n);
}

function emptyRow(): ComparisonRow {
  return { kind: 'comparison', signalId: 0, op: '>', threshold: 0 };
}

// ---------------------------------------------------------------------------
// SingleConditionRow (exported so AlarmTriggerBuilder can reuse it)
// ---------------------------------------------------------------------------

export interface SingleConditionRowProps {
  row: ComparisonRow;
  signals: SignalOption[];
  onChange: (row: ComparisonRow) => void;
  /** Threshold raw text, stored separately to allow invalid interim states. */
  thresholdText: string;
  onThresholdTextChange: (text: string) => void;
  /** Period ms raw text for window rows. */
  periodText: string;
  onPeriodTextChange: (text: string) => void;
}

export const SingleConditionRow: React.FC<SingleConditionRowProps> = ({
  row,
  signals,
  onChange,
  thresholdText,
  onThresholdTextChange,
  periodText,
  onPeriodTextChange,
}) => {
  const operandValue = row.window ? row.window.fn : 'value';
  const operandOption =
    ALL_OPERAND_OPTIONS.find((o) => o.value === operandValue) ?? OPERAND_VALUE_OPTION;

  const signalOption = signals.find((s) => s.value === String(row.signalId)) ?? null;

  const thresholdError = thresholdIssue(thresholdText);
  const periodError = (() => {
    if (!row.window) return null;
    if (!periodText || !/^\d+$/.test(periodText.trim())) return 'Period must be a whole positive number';
    const n = Number(periodText);
    if (n < 100 || n > 3_600_000) return 'Period must be 100 to 3,600,000 ms';
    return null;
  })();

  const handleOperandChange = (val: string) => {
    if (val === 'value') {
      const { window: _w, ...rest } = row as ComparisonRow & { window?: unknown };
      onChange({ ...rest } as ComparisonRow);
    } else {
      onChange({
        ...row,
        window: {
          fn: val as WindowFn,
          periodMs: row.window?.periodMs ?? DEFAULT_PERIOD_MS,
        },
      });
      if (!row.window) onPeriodTextChange(String(DEFAULT_PERIOD_MS));
    }
  };

  const handleSignalChange = (val: string) => {
    onChange({ ...row, signalId: Number(val) });
  };

  const handleOpChange = (val: string) => {
    onChange({ ...row, op: val as Op });
  };

  const handleThresholdChange = (text: string) => {
    onThresholdTextChange(text);
    // thresholdIssue normalises the text before comparing, so valid non-canonical forms
    // (1.0, 12.50, -0, 007) are accepted; only genuinely imprecise values set NaN (W9).
    const issue = thresholdIssue(text);
    onChange({ ...row, threshold: issue !== null ? Number.NaN : Number(normalizeThresholdText(text.trim())) });
  };

  const handlePeriodChange = (text: string) => {
    onPeriodTextChange(text);
    if (!row.window) return;
    const isInteger = /^\d+$/.test(text.trim());
    const n = isInteger ? Number(text) : Number.NaN;
    // Grammar range: 100..3,600,000 ms; out-of-range → NaN so conditionSubmitError refuses
    const inRange = !Number.isNaN(n) && n >= 100 && n <= 3_600_000;
    onChange({ ...row, window: { ...row.window, periodMs: inRange ? n : Number.NaN } });
  };

  return (
    <SpaceBetween direction="horizontal" size="xs">
      {/* Operand selector */}
      <FormField label="Operand">
        <Select
          selectedOption={operandOption}
          onChange={({ detail }) => handleOperandChange(detail.selectedOption.value!)}
          options={ALL_OPERAND_OPTIONS}
        />
      </FormField>

      {/* Signal selector */}
      <FormField label="Signal">
        <Select
          selectedOption={signalOption}
          onChange={({ detail }) => handleSignalChange(detail.selectedOption.value!)}
          options={signals}
          filteringType="auto"
          placeholder="Select signal"
        />
      </FormField>

      {/* Period (only for window operands) */}
      {row.window && (
        <FormField label="Period (ms)" errorText={periodError ?? undefined}>
          <Input
            value={periodText}
            onChange={({ detail }) => handlePeriodChange(detail.value)}
            type="number"
          />
        </FormField>
      )}

      {/* Operator selector */}
      <FormField label="Operator">
        <Select
          selectedOption={OPERATOR_OPTIONS.find((o) => o.value === row.op) ?? OPERATOR_OPTIONS[0]}
          onChange={({ detail }) => handleOpChange(detail.selectedOption.value!)}
          options={OPERATOR_OPTIONS}
        />
      </FormField>

      {/* Threshold input */}
      <FormField label="Threshold" errorText={thresholdError ?? undefined}>
        <Input
          value={thresholdText}
          onChange={({ detail }) => handleThresholdChange(detail.value)}
          placeholder="0"
        />
      </FormField>
    </SpaceBetween>
  );
};

// ---------------------------------------------------------------------------
// ConditionBuilder
// ---------------------------------------------------------------------------

const ConditionBuilder: React.FC<ConditionBuilderProps> = ({ shape, onChange, signals }) => {
  // Per-row text state for threshold and period (allows invalid interim text)
  const [thresholdTexts, setThresholdTexts] = useState<string[]>(() =>
    shape.rows.map((r) => (r.kind === 'comparison' ? numText((r as ComparisonRow).threshold) : '0')),
  );
  const [periodTexts, setPeriodTexts] = useState<string[]>(() =>
    shape.rows.map((r) =>
      r.kind === 'comparison' && (r as ComparisonRow).window
        ? numText((r as ComparisonRow).window!.periodMs)
        : String(DEFAULT_PERIOD_MS),
    ),
  );

  const mode = (shape.mode === 'match_all' || shape.mode === 'match_any'
    ? shape.mode
    : 'match_all') as 'match_all' | 'match_any';

  const rows = shape.rows as ComparisonRow[];

  const handleModeChange = (newMode: string) => {
    onChange({ ...shape, mode: newMode as BuilderMode });
  };

  const handleRowChange = (index: number, row: ComparisonRow) => {
    const newRows = rows.map((r, i) => (i === index ? row : r));
    onChange({ ...shape, rows: newRows });
  };

  const handleAddRow = () => {
    const newRow = emptyRow();
    onChange({ ...shape, rows: [...rows, newRow] });
    setThresholdTexts((prev) => [...prev, '0']);
    setPeriodTexts((prev) => [...prev, String(DEFAULT_PERIOD_MS)]);
  };

  const handleRemoveRow = (index: number) => {
    if (rows.length <= 1) return; // keep at least one row
    onChange({ ...shape, rows: rows.filter((_, i) => i !== index) });
    setThresholdTexts((prev) => prev.filter((_, i) => i !== index));
    setPeriodTexts((prev) => prev.filter((_, i) => i !== index));
  };

  return (
    <SpaceBetween size="s">
      {/* Mode selector */}
      <SegmentedControl
        selectedId={mode}
        onChange={({ detail }) => handleModeChange(detail.selectedId)}
        options={[
          { id: 'match_all', text: 'Match all (AND)' },
          { id: 'match_any', text: 'Match any (OR)' },
        ]}
      />

      {/* Condition rows */}
      {rows.map((row, i) => (
        <SpaceBetween key={i} direction="horizontal" size="xs">
          <SingleConditionRow
            row={row}
            signals={signals}
            onChange={(r) => handleRowChange(i, r)}
            thresholdText={thresholdTexts[i] ?? String(row.threshold)}
            onThresholdTextChange={(t) =>
              setThresholdTexts((prev) => prev.map((x, idx) => (idx === i ? t : x)))
            }
            periodText={periodTexts[i] ?? String(DEFAULT_PERIOD_MS)}
            onPeriodTextChange={(t) =>
              setPeriodTexts((prev) => prev.map((x, idx) => (idx === i ? t : x)))
            }
          />
          <Button
            variant="icon"
            iconName="remove"
            onClick={() => handleRemoveRow(i)}
            disabled={rows.length <= 1}
            ariaLabel={`Remove condition row ${i + 1}`}
          />
        </SpaceBetween>
      ))}

      {/* Add condition button */}
      <Button variant="normal" iconName="add-plus" onClick={handleAddRow}>
        Add condition
      </Button>
    </SpaceBetween>
  );
};

export default ConditionBuilder;
