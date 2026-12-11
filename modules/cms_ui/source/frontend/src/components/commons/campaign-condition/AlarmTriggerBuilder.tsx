// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * AlarmTriggerBuilder — visual builder for alarms mode (multi_rising_edge_trigger)
 * (spec 2026-12-02 §D5, T7.1c).
 *
 * Props:
 *   rows     — AlarmRow[]
 *   onChange — called with the new rows array after every edit
 *   signals  — available signals { value: string; label: string }[]
 */

import React, { useState } from 'react';
import Button from '@cloudscape-design/components/button';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import SpaceBetween from '@cloudscape-design/components/space-between';

import { type AlarmRow, type ComparisonRow, type Op } from './conditionTree';
import { type SignalOption, SingleConditionRow, numText } from './ConditionBuilder';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface AlarmTriggerBuilderProps {
  rows: AlarmRow[];
  onChange: (rows: AlarmRow[]) => void;
  signals: SignalOption[];
}

// ---------------------------------------------------------------------------
// Grammar: trigger-name must match [A-Za-z0-9_.-] (grammar's trigger-name rule)
// ---------------------------------------------------------------------------

const TRIGGER_NAME_RE = /[^A-Za-z0-9_.-]/g;
const MAX_NAME_LEN = 64;

function sanitiseTriggerName(raw: string): string {
  return raw.replace(TRIGGER_NAME_RE, '').slice(0, MAX_NAME_LEN);
}

// ---------------------------------------------------------------------------
// Default alarm condition: a blank comparison
// ---------------------------------------------------------------------------

function emptyAlarmCondition(): ComparisonRow {
  return { kind: 'comparison', signalId: 0, op: '>', threshold: 0 };
}

function alarmConditionAsRow(cond: AlarmRow['condition']): ComparisonRow {
  // Expect cond to be a {cmp, left, right} node — convert to ComparisonRow form
  if (cond && typeof cond === 'object' && 'cmp' in cond) {
    const left = (cond as any).left;
    const right = (cond as any).right;
    const signalId =
      left && 'signal' in left
        ? Number(left.signal)
        : left && 'window' in left
          ? Number(left.signal)
          : 0;
    const threshold = right && 'const' in right ? Number(right.const) : 0;
    const window =
      left && 'window' in left
        ? { fn: String(left.window).toLowerCase() as any, periodMs: Number(left.periodMs) }
        : undefined;
    return {
      kind: 'comparison',
      signalId,
      op: (cond as any).cmp as Op,
      threshold,
      ...(window ? { window } : {}),
    };
  }
  return emptyAlarmCondition();
}

function rowToCondition(row: ComparisonRow): AlarmRow['condition'] {
  const left = row.window
    ? { window: row.window.fn.toUpperCase(), signal: row.signalId, periodMs: row.window.periodMs }
    : { signal: row.signalId };
  return { cmp: row.op, left, right: { const: row.threshold } };
}

// ---------------------------------------------------------------------------
// AlarmTriggerBuilder
// ---------------------------------------------------------------------------

const AlarmTriggerBuilder: React.FC<AlarmTriggerBuilderProps> = ({ rows, onChange, signals }) => {
  // Per-row text states
  const [thresholdTexts, setThresholdTexts] = useState<string[]>(() =>
    rows.map((r) => {
      const condRow = alarmConditionAsRow(r.condition);
      return numText(condRow.threshold);
    }),
  );
  const [periodTexts, setPeriodTexts] = useState<string[]>(() =>
    rows.map((r) => {
      const condRow = alarmConditionAsRow(r.condition);
      return condRow.window ? String(condRow.window.periodMs) : '1000';
    }),
  );

  const handleNameChange = (index: number, raw: string) => {
    const name = sanitiseTriggerName(raw);
    const newRows = rows.map((r, i) => (i === index ? { ...r, name } : r));
    onChange(newRows);
  };

  const handleConditionChange = (index: number, condRow: ComparisonRow) => {
    const condition = rowToCondition(condRow);
    const newRows = rows.map((r, i) => (i === index ? { ...r, condition } : r));
    onChange(newRows);
  };

  const handleAddRow = () => {
    const newRow: AlarmRow = {
      kind: 'alarm',
      name: '',
      condition: rowToCondition(emptyAlarmCondition()),
    };
    onChange([...rows, newRow]);
    setThresholdTexts((prev) => [...prev, '0']);
    setPeriodTexts((prev) => [...prev, '1000']);
  };

  const handleRemoveRow = (index: number) => {
    if (rows.length <= 1) return;
    onChange(rows.filter((_, i) => i !== index));
    setThresholdTexts((prev) => prev.filter((_, i) => i !== index));
    setPeriodTexts((prev) => prev.filter((_, i) => i !== index));
  };

  // Compute duplicate name errors
  const nameCount: Record<string, number> = {};
  for (const r of rows) {
    if (r.name) nameCount[r.name] = (nameCount[r.name] ?? 0) + 1;
  }

  return (
    <SpaceBetween size="m">
      {rows.map((row, i) => {
        const condRow = alarmConditionAsRow(row.condition);
        const duplicateError =
          row.name && nameCount[row.name] > 1 ? `Duplicate alarm name "${row.name}"` : undefined;

        return (
          <SpaceBetween key={i} size="xs">
            <SpaceBetween direction="horizontal" size="xs">
              {/* Alarm name */}
              <FormField label="Alarm name" errorText={duplicateError}>
                <Input
                  value={row.name}
                  onChange={({ detail }) => handleNameChange(i, detail.value)}
                  placeholder="myAlarm"
                />
              </FormField>

              {/* Condition row (reuses SingleConditionRow from ConditionBuilder) */}
              <SingleConditionRow
                row={condRow}
                signals={signals}
                onChange={(r) => handleConditionChange(i, r)}
                thresholdText={thresholdTexts[i] ?? String(condRow.threshold)}
                onThresholdTextChange={(t) =>
                  setThresholdTexts((prev) => prev.map((x, idx) => (idx === i ? t : x)))
                }
                periodText={periodTexts[i] ?? '1000'}
                onPeriodTextChange={(t) =>
                  setPeriodTexts((prev) => prev.map((x, idx) => (idx === i ? t : x)))
                }
              />

              {/* Remove button */}
              <Button
                variant="icon"
                iconName="remove"
                onClick={() => handleRemoveRow(i)}
                disabled={rows.length <= 1}
                ariaLabel={`Remove alarm row ${i + 1}`}
              />
            </SpaceBetween>
          </SpaceBetween>
        );
      })}

      <Button variant="normal" iconName="add-plus" onClick={handleAddRow}>
        Add alarm
      </Button>
    </SpaceBetween>
  );
};

export default AlarmTriggerBuilder;
