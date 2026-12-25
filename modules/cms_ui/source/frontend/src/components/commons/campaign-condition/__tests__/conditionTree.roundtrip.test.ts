// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Cross-language round-trip pin for conditionTree.ts (spec 2026-12-02 §D5).
 *
 * For every vector in campaign_validation_vectors.json that carries a parse tree, this test computes what the UI
 * would send back to the API (treeToExpression, and builderRowsToExpression when the tree maps to a builder mode)
 * and compares it with the committed golden file condition_tree_emissions.json. The Python side
 * (services/data_processing/tests/test_condition_tree_emissions.py) parses every golden expression with the real
 * grammar and asserts it rebuilds the vector's tree. Together: a TS change that emits text the grammar reads
 * differently fails here (golden mismatch) or there (re-parse mismatch).
 *
 * Regenerate after an intended change: UPDATE_GOLDEN=1 npx vitest run <this file>, then run the Python test.
 *
 * Mutants caught: window node read as a bare signal (rows lose the window); window name emitted upper case
 * (the grammar refuses it); window period dropped from the builder emission.
 */

import { describe, expect, it } from 'vitest';
import * as fs from 'fs';
import * as path from 'path';
import { builderRowsToExpression, treeToBuilderRows, treeToExpression } from '../conditionTree';

// jsdom gives import.meta.url a non-file scheme; vitest provides __dirname.
const RESOURCES = path.resolve(__dirname, '../../../../../../../../flink/src/test/resources');
const VECTORS = path.join(RESOURCES, 'campaign_validation_vectors.json');
const GOLDEN = path.join(RESOURCES, 'condition_tree_emissions.json');

interface Emission {
  src: string;
  mode: string;
  expr: string;
  builderExpr: string | null;
}

function computeEmissions(): Emission[] {
  const vectors = JSON.parse(fs.readFileSync(VECTORS, 'utf8'));
  const out: Emission[] = [];
  for (const c of vectors.conditions) {
    if (!c.tree) continue;
    const shape = treeToBuilderRows(c.tree);
    out.push({
      src: c.expr,
      mode: shape.mode,
      expr: treeToExpression(c.tree),
      builderExpr: shape.mode === 'unknown' ? null : builderRowsToExpression(shape),
    });
  }
  return out;
}

describe('conditionTree round-trip golden', () => {
  it('test_emissions_match_golden', () => {
    const actual = computeEmissions();
    if (process.env.UPDATE_GOLDEN === '1') {
      fs.writeFileSync(GOLDEN, `${JSON.stringify(actual, null, 2)}\n`);
    }
    const golden = JSON.parse(fs.readFileSync(GOLDEN, 'utf8'));
    expect(actual).toEqual(golden);
  });

  it('test_window_rows_keep_their_window', () => {
    const tree = { cmp: '>', left: { window: 'LAST_WINDOW_AVG', signal: 1, periodMs: 5000 }, right: { const: 10 } };
    const shape = treeToBuilderRows(tree);
    expect(shape.mode).toBe('match_all');
    expect(shape.rows[0]).toEqual({
      kind: 'comparison', signalId: 1, op: '>', threshold: 10,
      window: { fn: 'last_window_avg', periodMs: 5000 },
    });
    expect(builderRowsToExpression(shape)).toBe('last_window_avg(signal(1), 5000) > 10');
    expect(treeToExpression(tree)).toBe('last_window_avg(signal(1), 5000) > 10');
  });

  it('test_every_mappable_vector_has_a_builder_mode', () => {
    // Sanity: the golden covers builder shapes of all three kinds, so a regression to 'unknown' shows up.
    const modes = new Set(computeEmissions().map((e) => e.mode));
    expect(modes).toContain('match_all');
    expect(modes).toContain('match_any');
    expect(modes).toContain('alarms');
  });
});
