// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * conditionTree.test.ts — unit tests for conditionTree.ts (spec 2026-12-02 §D5, T7.1a).
 *
 * Mutations tried and caught (required by spec):
 *   OR-as-AND:  in treeToBuilderRows, change `mode = 'match_any'` to `mode = 'match_all'`
 *               when tree.or is set → test_or_is_not_and FAILS (mode assertion + round-trip).
 *   alarm builder without trigger-names signal:  drop the name slot from
 *               builderRowsToExpression for alarms (emit cond1_text, cond2_text only)
 *               → test_alarm_emission_includes_trigger_names FAILS (toContain checks).
 */

import { describe, expect, it } from 'vitest';
import {
  treeToBuilderRows,
  builderRowsToExpression,
  treeToExpression,
  type BuilderShape,
  type ComparisonRow,
  type AlarmRow,
} from '../conditionTree';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/** Build a signal node. */
const sig = (id: number) => ({ signal: id });
/** Build a const node. */
const cst = (v: number) => ({ const: v });
/** Build a cmp node. */
const cmp = (op: string, left: object, right: object) => ({ cmp: op, left, right });

// ---------------------------------------------------------------------------
// treeToBuilderRows — comparison / match_all / match_any
// ---------------------------------------------------------------------------

describe('treeToBuilderRows', () => {
  it('test_single_cmp_signal_const', () => {
    const tree = cmp('>', sig(1), cst(50));
    const result = treeToBuilderRows(tree);
    expect(result.mode).toBe('match_all');
    expect(result.rows).toHaveLength(1);
    const row = result.rows[0] as ComparisonRow;
    expect(row.kind).toBe('comparison');
    expect(row.signalId).toBe(1);
    expect(row.op).toBe('>');
    expect(row.threshold).toBe(50);
    // round-trip
    expect(builderRowsToExpression(result)).toBe('signal(1) > 50');
  });

  it('test_single_cmp_const_signal_flips_op', () => {
    // const > signal  →  signal < const
    const tree = cmp('>', cst(50), sig(2));
    const result = treeToBuilderRows(tree);
    expect(result.mode).toBe('match_all');
    expect(result.rows).toHaveLength(1);
    const row = result.rows[0] as ComparisonRow;
    expect(row.kind).toBe('comparison');
    expect(row.signalId).toBe(2);
    expect(row.op).toBe('<');
    expect(row.threshold).toBe(50);
    // round-trip: emits signal on left
    expect(builderRowsToExpression(result)).toBe('signal(2) < 50');
  });

  it('test_match_all_two_cmps', () => {
    // AND of two plain cmp nodes → match_all
    const tree = { and: [cmp('>=', sig(1), cst(1)), cmp('<', sig(2), cst(2))] };
    const result = treeToBuilderRows(tree);
    // Mutant: AND treated as OR → mode would be 'match_any'; this assertion catches it
    expect(result.mode).toBe('match_all');
    expect(result.rows).toHaveLength(2);
    expect((result.rows[0] as ComparisonRow).signalId).toBe(1);
    expect((result.rows[1] as ComparisonRow).signalId).toBe(2);
  });

  // Mutant OR-as-AND: changing `mode = 'match_any'` to `mode = 'match_all'` when tree.or
  // is set must make both assertions below fail.
  it('test_or_is_not_and', () => {
    const tree = { or: [cmp('>', sig(3), cst(10)), cmp('<', sig(4), cst(20))] };
    const result = treeToBuilderRows(tree);
    expect(result.mode).toBe('match_any');
    expect(result.rows).toHaveLength(2);
    // round-trip must use ' OR ', not ' AND '
    const expr = builderRowsToExpression(result);
    expect(expr).toContain(' OR ');
    expect(expr).not.toContain(' AND ');
  });

  // ---------------------------------------------------------------------------
  // alarms mode
  // ---------------------------------------------------------------------------

  // W5: return 'alarms' only when every alarm condition maps to a cmp row.
  // Mutant "alarms for any mret root" (skip the extractCmpRow check) is caught
  // by test_mret_with_non_cmp_condition_is_unknown: without the check the tree
  // below returns mode='alarms' instead of 'unknown'.
  it('test_mret_with_non_cmp_condition_is_unknown', () => {
    // AND condition for one alarm — not a plain cmp, so the whole tree maps to unknown.
    const tree = {
      mret: [['a', { and: [cmp('>', sig(1), cst(0)), cmp('<', sig(2), cst(5))] }]],
    };
    const result = treeToBuilderRows(tree);
    expect(result.mode).toBe('unknown');
    expect(result.rows).toHaveLength(0);
  });

  // W5: const-left comparison is flipped so the row stores signal on left.
  it('test_mret_const_left_cmp_is_normalised', () => {
    // 5 < signal(1)  →  alarm row with signal(1) > 5
    const tree = { mret: [['b', cmp('<', cst(5), sig(1))]] };
    const result = treeToBuilderRows(tree);
    expect(result.mode).toBe('alarms');
    const alarm = result.rows[0] as AlarmRow;
    expect(alarm.name).toBe('b');
    // Condition normalised: signal left, const right, op flipped
    expect(alarm.condition).toEqual({ cmp: '>', left: { signal: 1 }, right: { const: 5 } });
    // Round-trip expression uses the normalised form
    expect(builderRowsToExpression(result)).toBe("multi_rising_edge_trigger('b', signal(1) > 5)");
  });

  it('test_mret_two_alarms', () => {
    const lowBattery = cmp('<', sig(5), cst(20));
    const highTemp = cmp('>', sig(6), cst(90));
    const tree = { mret: [['lowBattery', lowBattery], ['highTemp', highTemp]] };
    const result = treeToBuilderRows(tree);
    expect(result.mode).toBe('alarms');
    expect(result.rows).toHaveLength(2);

    const r0 = result.rows[0] as AlarmRow;
    expect(r0.kind).toBe('alarm');
    expect(r0.name).toBe('lowBattery');
    expect(r0.condition).toEqual(lowBattery);

    const r1 = result.rows[1] as AlarmRow;
    expect(r1.kind).toBe('alarm');
    expect(r1.name).toBe('highTemp');
    expect(r1.condition).toEqual(highTemp);

    // round-trip: must include both alarm names and conditions
    const expr = builderRowsToExpression(result);
    expect(expr).toContain("'lowBattery'");
    expect(expr).toContain("'highTemp'");
    expect(expr).toMatch(/^multi_rising_edge_trigger\(/);
  });

  // Mutant alarm builder without trigger-names signal: drop name slot from
  // builderRowsToExpression → both toContain assertions below fail.
  it('test_alarm_emission_includes_trigger_names', () => {
    const c1 = cmp('>', sig(1), cst(10));
    const c2 = cmp('<', sig(2), cst(5));
    const shape: BuilderShape = {
      mode: 'alarms',
      rows: [
        { kind: 'alarm', name: 'lowBattery', condition: c1 },
        { kind: 'alarm', name: 'highTemp', condition: c2 },
      ],
    };
    const expr = builderRowsToExpression(shape);
    expect(expr).toContain("'lowBattery'");
    expect(expr).toContain("'highTemp'");
  });

  // ---------------------------------------------------------------------------
  // unknown cases
  // ---------------------------------------------------------------------------

  it('test_not_at_root_is_unknown', () => {
    const tree = { not: cmp('>', sig(1), cst(5)) };
    const result = treeToBuilderRows(tree);
    expect(result.mode).toBe('unknown');
    expect(result.rows).toHaveLength(0);
  });

  it('test_arith_at_root_is_unknown', () => {
    const tree = { arith: '+', left: sig(1), right: cst(2) };
    const result = treeToBuilderRows(tree);
    expect(result.mode).toBe('unknown');
    expect(result.rows).toHaveLength(0);
  });

  it('test_and_with_non_cmp_child_is_unknown', () => {
    // AND with a NOT child → not a plain list of cmp nodes
    const tree = { and: [cmp('>', sig(1), cst(10)), { not: cmp('>', sig(2), cst(5)) }] };
    const result = treeToBuilderRows(tree);
    expect(result.mode).toBe('unknown');
    expect(result.rows).toHaveLength(0);
  });

  it('test_cmp_with_signal_signal_is_unknown', () => {
    // signal > signal is not supported by the builder (only signal OP const)
    const tree = cmp('>', sig(1), sig(2));
    const result = treeToBuilderRows(tree);
    expect(result.mode).toBe('unknown');
    expect(result.rows).toHaveLength(0);
  });

  it('test_null_tree_is_unknown', () => {
    const result = treeToBuilderRows(null);
    expect(result.mode).toBe('unknown');
    expect(result.rows).toHaveLength(0);
  });

  // ---------------------------------------------------------------------------
  // name sanitisation
  // ---------------------------------------------------------------------------

  it('test_mret_name_sanitisation', () => {
    // Alarm name containing a single quote → replaced with _ in the emitted expression.
    // "it's_bad" (8 chars: i,t,',s,_,b,a,d) → replace ' with _ → "it_s_bad".
    const condition = cmp('>', sig(1), cst(5));
    const shape: BuilderShape = {
      mode: 'alarms',
      rows: [{ kind: 'alarm', name: "it's_bad", condition }],
    };
    const expr = builderRowsToExpression(shape);
    // The original single-quoted name must not appear verbatim
    expect(expr).not.toContain("it's_bad");
    // The sanitised name (quote → _) must appear
    expect(expr).toContain("'it_s_bad'");
  });
});

// ---------------------------------------------------------------------------
// treeToExpression
// ---------------------------------------------------------------------------

describe('treeToExpression', () => {
  it('test_tree_to_expression_precedence', () => {
    // OR child of AND: (A OR B) AND (C OR D)
    // OR has lower precedence than AND, so each OR sub-expression must be wrapped in parens.
    const orAB = { or: [cmp('>', sig(1), cst(1)), cmp('>', sig(2), cst(2))] };
    const orCD = { or: [cmp('>', sig(3), cst(3)), cmp('>', sig(4), cst(4))] };
    const andTree = { and: [orAB, orCD] };

    const expr = treeToExpression(andTree);
    // Result contains AND at the top level
    expect(expr).toContain(' AND ');
    // Each OR group is wrapped so there's a ') AND (' boundary between them
    // (the OR sub-trees are parenthesised before the AND joins them).
    expect(expr).toContain(') AND (');
    expect(expr).toContain(' OR ');

    // Inverse: AND child of OR — AND has higher precedence, so it does NOT need
    // extra parens when it is a child of OR.
    const andEF = { and: [cmp('>', sig(5), cst(5)), cmp('>', sig(6), cst(6))] };
    const orTree = { or: [andEF, cmp('>', sig(7), cst(7))] };
    const exprOr = treeToExpression(orTree);
    expect(exprOr).toContain(' OR ');
    expect(exprOr).toContain(' AND ');
    // The AND clause is NOT wrapped in its own extra outer parens at the OR level.
    // It may naturally start the string or appear as a plain token between OR.
    // We confirm the expression does not start with an unnecessary outer ( )
    // by checking the top-level connector is OR (not wrapped in one more layer):
    expect(exprOr).toMatch(/^signal\(|^[0-9]|^-|^[a-zA-Z]/);
  });

  it('test_tree_to_expression_float_threshold', () => {
    // -4.5 must be emitted as '-4.5', not '-4.50' or scientific notation
    const tree = cmp('>=', sig(1), cst(-4.5));
    const expr = treeToExpression(tree);
    expect(expr).toContain('-4.5');
    expect(expr).not.toMatch(/-4\.50/);
    expect(expr).not.toMatch(/e[+-]?\d/i);

    // Integer 50 must not have a decimal point
    const tree2 = cmp('>', sig(2), cst(50));
    const expr2 = treeToExpression(tree2);
    expect(expr2).toContain('50');
    expect(expr2).not.toContain('50.');
  });
});
