// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * conditionSection.test.ts — unit tests for conditionSection.ts (spec 2026-12-02 §D5, T7.1c).
 *
 * Mutations caught:
 *   OR-as-AND:                   seed match_any tree as match_all  → test_or_tree_opens_as_match_any FAILS
 *   alarm builder omits trigger: withTriggerNamesSignal returns collected unchanged → test_trigger_names_signal_added_in_alarms_mode FAILS
 */

import { describe, it, expect } from 'vitest';
import {
  initialConditionState,
  effectiveExpression,
  withTriggerNamesSignal,
  triggerNamesSignalError,
  conditionSubmitError,
  MRET_SIGNAL_PATH,
} from '../conditionSection';
import type { ConditionState } from '../conditionSection';
import type { AlarmRow } from '../conditionTree';

// ---------------------------------------------------------------------------
// Helpers for building parse trees
// ---------------------------------------------------------------------------
const sig = (id: number) => ({ signal: id });
const cst = (v: number) => ({ const: v });
const cmp = (op: string, left: object, right: object) => ({ cmp: op, left, right });

const catalog = [
  { signal_id: 324, vss_path: MRET_SIGNAL_PATH },
  { signal_id: 1, vss_path: 'Vehicle.Speed' },
];

// ---------------------------------------------------------------------------
// test_initial_state_modes — each tree kind → mode
// ---------------------------------------------------------------------------

describe('test_initial_state_modes', () => {
  it('AND tree → builder mode', () => {
    const tree = { and: [cmp('>', sig(1), cst(10))] };
    const s = initialConditionState(tree);
    expect(s.mode).toBe('builder');
    expect(s.builder.mode).toBe('match_all');
  });

  it('OR tree → builder mode (match_any)', () => {
    const tree = { or: [cmp('<', sig(2), cst(5))] };
    const s = initialConditionState(tree);
    expect(s.mode).toBe('builder');
    expect(s.builder.mode).toBe('match_any');
  });

  it('single cmp → builder mode', () => {
    const tree = cmp('==', sig(3), cst(0));
    const s = initialConditionState(tree);
    expect(s.mode).toBe('builder');
  });

  it('mret tree → alarms mode', () => {
    const tree = { mret: [['alarm1', cmp('>', sig(1), cst(10))]] };
    const s = initialConditionState(tree);
    expect(s.mode).toBe('alarms');
    expect(s.alarms).toHaveLength(1);
    expect(s.alarms[0].name).toBe('alarm1');
  });

  it('unknown tree with expression → expression mode', () => {
    const tree = { not: cmp('>', sig(1), cst(5)) };
    const s = initialConditionState(tree, 'NOT signal(1) > 5');
    expect(s.mode).toBe('expression');
    expect(s.expression).toBe('NOT signal(1) > 5');
  });

  it('no tree and no expression → builder mode with one empty row', () => {
    const s = initialConditionState(undefined, '');
    expect(s.mode).toBe('builder');
    expect(s.builder.rows).toHaveLength(1);
  });

  it('null tree and no expression → builder mode', () => {
    const s = initialConditionState(null, '');
    expect(s.mode).toBe('builder');
  });
});

// ---------------------------------------------------------------------------
// test_or_tree_opens_as_match_any
// Mutant OR-as-AND: seed match_any as match_all → this test FAILS
// ---------------------------------------------------------------------------

describe('test_or_tree_opens_as_match_any', () => {
  it('OR tree → builder.mode is match_any (not match_all)', () => {
    const tree = { or: [cmp('>', sig(1), cst(10)), cmp('<', sig(2), cst(20))] };
    const s = initialConditionState(tree);
    expect(s.mode).toBe('builder');
    // The OR tree must produce match_any, not match_all.
    expect(s.builder.mode).toBe('match_any');
    // Round-trip: effective expression must use OR
    expect(effectiveExpression(s)).toContain(' OR ');
    expect(effectiveExpression(s)).not.toContain(' AND ');
  });
});

// ---------------------------------------------------------------------------
// test_effective_expression_each_mode
// ---------------------------------------------------------------------------

describe('test_effective_expression_each_mode', () => {
  it('builder mode → emits signal(...) OP threshold', () => {
    const tree = cmp('>', sig(5), cst(42));
    const s = initialConditionState(tree);
    expect(s.mode).toBe('builder');
    const expr = effectiveExpression(s);
    expect(expr).toBe('signal(5) > 42');
  });

  it('builder match_any → emits OR-separated tokens', () => {
    const tree = { or: [cmp('>', sig(1), cst(10)), cmp('<', sig(2), cst(5))] };
    const s = initialConditionState(tree);
    const expr = effectiveExpression(s);
    expect(expr).toContain(' OR ');
  });

  it('alarms mode → emits multi_rising_edge_trigger(...)', () => {
    const tree = { mret: [['lowBat', cmp('<', sig(5), cst(20))], ['highTemp', cmp('>', sig(6), cst(90))]] };
    const s = initialConditionState(tree);
    const expr = effectiveExpression(s);
    expect(expr).toMatch(/^multi_rising_edge_trigger\(/);
    expect(expr).toContain("'lowBat'");
    expect(expr).toContain("'highTemp'");
  });

  it('expression mode → returns the raw text', () => {
    const s: ConditionState = {
      mode: 'expression',
      builder: { mode: 'match_all', rows: [] },
      alarms: [],
      expression: 'signal(99) != 0',
    };
    expect(effectiveExpression(s)).toBe('signal(99) != 0');
  });
});

// ---------------------------------------------------------------------------
// test_trigger_names_signal_added_in_alarms_mode
// Mutant "alarm builder omits trigger-names signal": withTriggerNamesSignal returns collected → this test FAILS
// ---------------------------------------------------------------------------

describe('test_trigger_names_signal_added_in_alarms_mode', () => {
  const alarmsState: ConditionState = {
    mode: 'alarms',
    builder: { mode: 'match_all', rows: [] },
    alarms: [{ kind: 'alarm', name: 'a1', condition: cmp('>', sig(1), cst(10)) }],
    expression: '',
  };

  it('adds the MRET signal ID when in alarms mode and not already present', () => {
    const result = withTriggerNamesSignal([1], alarmsState, catalog);
    expect(result).toContain(324);
  });

  it('does NOT add a duplicate when MRET signal is already present', () => {
    const result = withTriggerNamesSignal([1, 324], alarmsState, catalog);
    const count = result.filter((id) => String(id) === '324').length;
    expect(count).toBe(1);
  });

  it('does NOT add the MRET signal when in builder mode', () => {
    const builderState: ConditionState = {
      mode: 'builder',
      builder: { mode: 'match_all', rows: [] },
      alarms: [],
      expression: '',
    };
    const result = withTriggerNamesSignal([1], builderState, catalog);
    expect(result).not.toContain(324);
    expect(result).toEqual([1]);
  });

  it('does NOT add when catalog has no MRET row', () => {
    const result = withTriggerNamesSignal([1], alarmsState, [{ signal_id: 99, vss_path: 'Vehicle.Other' }]);
    expect(result).toEqual([1]);
  });
});

// ---------------------------------------------------------------------------
// test_submit_errors
// ---------------------------------------------------------------------------

describe('test_submit_errors', () => {
  it('expression mode — empty expression returns error', () => {
    const s: ConditionState = {
      mode: 'expression',
      builder: { mode: 'match_all', rows: [] },
      alarms: [],
      expression: '',
    };
    expect(conditionSubmitError(s)).toMatch(/^Condition:/);
  });

  it('expression mode — non-empty expression returns null', () => {
    const s: ConditionState = {
      mode: 'expression',
      builder: { mode: 'match_all', rows: [] },
      alarms: [],
      expression: 'signal(1) > 0',
    };
    expect(conditionSubmitError(s)).toBeNull();
  });

  it('builder mode — missing signal returns error', () => {
    const s: ConditionState = {
      mode: 'builder',
      builder: {
        mode: 'match_all',
        rows: [{ kind: 'comparison', signalId: 0, op: '>', threshold: 10 }],
      },
      alarms: [],
      expression: '',
    };
    expect(conditionSubmitError(s)).toMatch(/^Condition:/);
  });

  it('builder mode — valid row returns null', () => {
    const s: ConditionState = {
      mode: 'builder',
      builder: {
        mode: 'match_all',
        rows: [{ kind: 'comparison', signalId: 7, op: '>', threshold: 10 }],
      },
      alarms: [],
      expression: '',
    };
    expect(conditionSubmitError(s)).toBeNull();
  });

  it('alarms mode — empty name returns error', () => {
    const s: ConditionState = {
      mode: 'alarms',
      builder: { mode: 'match_all', rows: [] },
      alarms: [{ kind: 'alarm', name: '', condition: cmp('>', sig(1), cst(10)) }],
      expression: '',
    };
    expect(conditionSubmitError(s)).toMatch(/^Condition:/);
  });

  it('alarms mode — duplicate names return error', () => {
    const s: ConditionState = {
      mode: 'alarms',
      builder: { mode: 'match_all', rows: [] },
      alarms: [
        { kind: 'alarm', name: 'a', condition: cmp('>', sig(1), cst(10)) },
        { kind: 'alarm', name: 'a', condition: cmp('<', sig(2), cst(5)) },
      ],
      expression: '',
    };
    expect(conditionSubmitError(s)).toMatch(/duplicate/i);
  });

  it('alarms mode — valid rows return null', () => {
    const s: ConditionState = {
      mode: 'alarms',
      builder: { mode: 'match_all', rows: [] },
      alarms: [
        { kind: 'alarm', name: 'alarmA', condition: cmp('>', sig(1), cst(10)) },
        { kind: 'alarm', name: 'alarmB', condition: cmp('<', sig(2), cst(5)) },
      ],
      expression: '',
    };
    expect(conditionSubmitError(s)).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// test_trigger_names_signal_error — W2
// Mutant "check returns null": triggerNamesSignalError always returns null →
//   the two error-case tests below FAIL.
// ---------------------------------------------------------------------------

describe('test_trigger_names_signal_error', () => {
  const alarmsState: ConditionState = {
    mode: 'alarms',
    builder: { mode: 'match_all', rows: [] },
    alarms: [{ kind: 'alarm', name: 'a1', condition: cmp('>', sig(1), cst(10)) }],
    expression: '',
  };

  it('returns null in builder mode (not alarms)', () => {
    const builderState: ConditionState = {
      mode: 'builder',
      builder: { mode: 'match_all', rows: [] },
      alarms: [],
      expression: '',
    };
    expect(triggerNamesSignalError(builderState, [])).toBeNull();
  });

  it('returns null in alarms mode when catalog has the MRET row', () => {
    expect(triggerNamesSignalError(alarmsState, catalog)).toBeNull();
  });

  it('returns an error when in alarms mode and catalog has no MRET row', () => {
    const emptyCatalog = [{ signal_id: 99, vss_path: 'Vehicle.Other' }];
    const err = triggerNamesSignalError(alarmsState, emptyCatalog);
    expect(err).not.toBeNull();
    expect(err).toMatch(/Vehicle\.MultiRisingEdgeTrigger/);
    expect(err).toMatch(/^Condition:/);
  });

  it('returns an error when in alarms mode and catalog is empty', () => {
    const err = triggerNamesSignalError(alarmsState, []);
    expect(err).not.toBeNull();
    expect(err).toMatch(/^Condition:/);
  });
});

// ---------------------------------------------------------------------------
// Suggestion 2: window period range check in submit banner uses row's wording
// Mutant "upper bound exclusive" (< 3,600,000): period 3,600,000 → error → FAILS ✓
// Mutant "no range check" (only whole positive check): period 50 passes → FAILS ✓
// ---------------------------------------------------------------------------

describe('conditionSubmitError — window period range (100..3,600,000 ms)', () => {
  function windowState(periodMs: number): ConditionState {
    return {
      mode: 'builder',
      builder: {
        mode: 'match_all',
        rows: [
          {
            kind: 'comparison',
            signalId: 7,
            op: '>',
            threshold: 10,
            window: { fn: 'last_window_min' as any, periodMs },
          },
        ],
      },
      alarms: [],
      expression: '',
    };
  }

  it('period 50 returns a banner mentioning "100 to 3,600,000 ms"', () => {
    const err = conditionSubmitError(windowState(50));
    expect(err).not.toBeNull();
    expect(err).toMatch(/100 to 3,600,000 ms/);
  });

  it('period NaN (from out-of-range UI input) returns a banner mentioning "100 to 3,600,000 ms"', () => {
    const err = conditionSubmitError(windowState(Number.NaN));
    expect(err).not.toBeNull();
    expect(err).toMatch(/100 to 3,600,000 ms/);
  });

  it('period 3,600,001 returns a banner mentioning "100 to 3,600,000 ms"', () => {
    const err = conditionSubmitError(windowState(3_600_001));
    expect(err).not.toBeNull();
    expect(err).toMatch(/100 to 3,600,000 ms/);
  });

  it('period 3,600,000 (maximum allowed) returns null', () => {
    expect(conditionSubmitError(windowState(3_600_000))).toBeNull();
  });

  it('period 100 (minimum allowed) returns null', () => {
    expect(conditionSubmitError(windowState(100))).toBeNull();
  });
});
