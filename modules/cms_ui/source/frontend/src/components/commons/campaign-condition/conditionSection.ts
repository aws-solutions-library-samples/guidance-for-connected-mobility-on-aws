// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * conditionSection.ts — pure helpers and types for the CreateCampaignWizard condition tab
 * (spec 2026-12-02 §D5, T7.1c).
 *
 * No React, no Cloudscape, no network calls.
 */

import {
  treeToBuilderRows,
  builderRowsToExpression,
  type BuilderShape,
  type AlarmRow,
} from './conditionTree';
import { validateThreshold } from '../../data-processing/campaignCondition';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export type ConditionMode = 'builder' | 'alarms' | 'expression';

export interface ConditionState {
  mode: ConditionMode;
  builder: BuilderShape;
  alarms: AlarmRow[];
  expression: string;
}

// ---------------------------------------------------------------------------
// Constant
// ---------------------------------------------------------------------------

export const MRET_SIGNAL_PATH = 'Vehicle.MultiRisingEdgeTrigger';

// ---------------------------------------------------------------------------
// initialConditionState
// ---------------------------------------------------------------------------

/** Empty match_all shape with one blank comparison row. */
function emptyBuilderShape(): BuilderShape {
  return {
    mode: 'match_all',
    rows: [
      {
        kind: 'comparison',
        signalId: 0,
        op: '>',
        threshold: 0,
      },
    ],
  };
}

/**
 * Derive an initial ConditionState from an optional parse tree and expression text.
 *
 * Rules:
 * - `tree` with mode 'match_all' or 'match_any' → mode 'builder', tree rows in builder
 * - `tree` with mode 'alarms'                   → mode 'alarms', rows in alarms
 * - `tree` with mode 'unknown' + expression     → mode 'expression', text kept
 * - no tree and no text                         → mode 'builder', one empty comparison row
 */
export function initialConditionState(
  tree?: unknown,
  expression?: string,
): ConditionState {
  const shape = treeToBuilderRows(tree as any);

  if (shape.mode === 'match_all' || shape.mode === 'match_any') {
    return {
      mode: 'builder',
      builder: shape,
      alarms: [],
      expression: expression ?? '',
    };
  }

  if (shape.mode === 'alarms') {
    return {
      mode: 'alarms',
      builder: emptyBuilderShape(),
      alarms: shape.rows as AlarmRow[],
      expression: expression ?? '',
    };
  }

  // unknown mode — fall back to expression if there's text, otherwise empty builder
  if (expression && expression.trim().length > 0) {
    return {
      mode: 'expression',
      builder: emptyBuilderShape(),
      alarms: [],
      expression,
    };
  }

  return {
    mode: 'builder',
    builder: emptyBuilderShape(),
    alarms: [],
    expression: '',
  };
}

// ---------------------------------------------------------------------------
// effectiveExpression
// ---------------------------------------------------------------------------

/**
 * Compute the condition expression string from a ConditionState.
 *
 * - 'builder' / 'alarms': use builderRowsToExpression
 * - 'expression': return the raw text
 */
export function effectiveExpression(s: ConditionState): string {
  if (s.mode === 'expression') return s.expression;

  if (s.mode === 'alarms') {
    if (s.alarms.length === 0) return '';
    try {
      return builderRowsToExpression({ mode: 'alarms', rows: s.alarms });
    } catch {
      return '';
    }
  }

  // builder
  const shape = s.builder;
  if (!shape || shape.rows.length === 0) return '';
  try {
    return builderRowsToExpression(shape);
  } catch {
    return '';
  }
}

// ---------------------------------------------------------------------------
// triggerNamesSignalError
// ---------------------------------------------------------------------------

/**
 * Returns an error string if the condition is in alarms mode and the signal catalog
 * has no `Vehicle.MultiRisingEdgeTrigger` row (which alarms mode needs to record
 * which alarms fired).
 *
 * Returns null otherwise.
 */
export function triggerNamesSignalError(
  s: ConditionState,
  catalog: { signal_id: number | string; vss_path: string }[],
): string | null {
  if (s.mode !== 'alarms') return null;
  const hasMret = catalog.some((r) => r.vss_path === MRET_SIGNAL_PATH);
  if (!hasMret) {
    return (
      'Condition: the signal catalog has no Vehicle.MultiRisingEdgeTrigger row, ' +
      'which alarms mode needs to record which alarms fired'
    );
  }
  return null;
}

// ---------------------------------------------------------------------------
// withTriggerNamesSignal
// ---------------------------------------------------------------------------

/**
 * In alarms mode: return `collected` plus the catalog signal ID whose vss_path
 * is MRET_SIGNAL_PATH, added once (no duplicate).
 *
 * In any other mode: return `collected` unchanged.
 *
 * If the catalog has no row matching MRET_SIGNAL_PATH, returns `collected` as-is.
 */
export function withTriggerNamesSignal(
  collected: (number | string)[],
  s: ConditionState,
  catalog: { signal_id: number | string; vss_path: string }[],
): (number | string)[] {
  if (s.mode !== 'alarms') return collected;

  const mretRow = catalog.find((r) => r.vss_path === MRET_SIGNAL_PATH);
  if (!mretRow) return collected;

  const idStr = String(mretRow.signal_id);
  const alreadyPresent = collected.some((id) => String(id) === idStr);
  if (alreadyPresent) return collected;

  return [...collected, mretRow.signal_id];
}

// ---------------------------------------------------------------------------
// conditionSubmitError
// ---------------------------------------------------------------------------

/**
 * Returns a user-visible error string if the condition state is not ready to submit,
 * or null if it is valid.
 *
 * All messages start with "Condition:".
 */
export function conditionSubmitError(s: ConditionState): string | null {
  if (s.mode === 'expression') {
    if (!s.expression.trim()) return 'Condition: enter an expression';
    return null;
  }

  if (s.mode === 'alarms') {
    if (s.alarms.length === 0) return 'Condition: add at least one alarm';

    const names = s.alarms.map((r) => r.name);

    for (let i = 0; i < s.alarms.length; i++) {
      const row = s.alarms[i];
      if (!row.name.trim()) return `Condition: alarm row ${i + 1} needs a name`;

      // duplicate name check
      const firstName = names.indexOf(row.name);
      if (firstName !== i) return `Condition: alarm names must be unique (duplicate: "${row.name}")`;

      // the condition sub-tree must be a simple cmp row — check via conditionTree helpers
      const cond = row.condition;
      if (!cond || typeof cond !== 'object') return `Condition: alarm "${row.name}" has no condition`;

      // The condition is a tree node — it must have cmp, left (signal or window), right (const)
      if (!('cmp' in cond)) return `Condition: alarm "${row.name}" has an incomplete condition`;
      const left = (cond as any).left;
      const right = (cond as any).right;
      if (!left || !right) return `Condition: alarm "${row.name}" has an incomplete condition`;

      // right must be a const
      if (!('const' in right)) return `Condition: alarm "${row.name}" has an incomplete condition`;

      // left must be signal or window; extract signalId
      const signalId = 'signal' in left ? left.signal : 'window' in left ? left.signal : null;
      if (signalId === null || signalId === 0) {
        return `Condition: alarm "${row.name}" needs a signal`;
      }

      // validate threshold
      const thresholdErr = validateThreshold(String(right.const));
      if (thresholdErr) return `Condition: alarm "${row.name}" threshold: ${thresholdErr}`;
    }

    return null;
  }

  // builder mode (match_all / match_any)
  const shape = s.builder;
  if (!shape || shape.rows.length === 0) return 'Condition: add at least one condition';

  for (let i = 0; i < shape.rows.length; i++) {
    const row = shape.rows[i];
    if (row.kind !== 'comparison') continue;

    const cRow = row as import('./conditionTree').ComparisonRow;

    if (!cRow.signalId || cRow.signalId === 0) {
      return `Condition: row ${i + 1} needs a signal`;
    }

    const thresholdErr = validateThreshold(String(cRow.threshold));
    if (thresholdErr) return `Condition: row ${i + 1} threshold: ${thresholdErr}`;

    if (cRow.window) {
      if (Number.isNaN(cRow.window.periodMs) || !Number.isInteger(cRow.window.periodMs) ||
          cRow.window.periodMs < 100 || cRow.window.periodMs > 3_600_000) {
        return `Condition: row ${i + 1} window period must be 100 to 3,600,000 ms`;
      }
    }
  }

  return null;
}
