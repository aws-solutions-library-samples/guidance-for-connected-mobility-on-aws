// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * conditionTree.ts — pure logic for FWE condition-builder support (spec 2026-12-02 §D5).
 *
 * Converts parse trees returned by POST /api/v1/campaigns/validate (the `tree` and
 * `partitions[].uploadTree` fields) into the rows the match_all / match_any / alarms
 * builder shows, and builds an expression string back from builder rows when the user
 * edits the builder.
 *
 * No React, no network calls, no Cloudscape imports.
 * Expression parsing lives in Python; this module only reads trees and emits expressions.
 */

export type Op = '>' | '>=' | '<' | '<=' | '==' | '!=';

export type BuilderMode = 'match_all' | 'match_any' | 'alarms' | 'unknown';

/** Window functions the grammar accepts (condition_grammar._WINDOW_NAMES); the parser takes lower case only. */
export const WINDOW_FUNCTIONS = [
  'last_window_min', 'last_window_max', 'last_window_avg',
  'prev_last_window_min', 'prev_last_window_max', 'prev_last_window_avg',
] as const;
export type WindowFn = (typeof WINDOW_FUNCTIONS)[number];

/**
 * A single row in match_all / match_any mode: `signal OP threshold`, or, when `window` is set,
 * `<window.fn>(signal(signalId), window.periodMs) OP threshold` (spec D5: "signal | window on a signal + period").
 */
export interface ComparisonRow {
  kind: 'comparison';
  signalId: number;
  op: Op;
  threshold: number;
  window?: { fn: WindowFn; periodMs: number };
}

/**
 * A single row in alarms mode: trigger name + its condition sub-tree.
 * The sub-tree is carried so T7.1c can render it; `treeToExpression` converts
 * it back to text when composing the final multi_rising_edge_trigger() call.
 */
export interface AlarmRow {
  kind: 'alarm';
  name: string;
  condition: TreeNode;
}

export type BuilderRow = ComparisonRow | AlarmRow;

export interface BuilderShape {
  mode: BuilderMode;
  rows: BuilderRow[]; // empty when mode === 'unknown'
}

/**
 * TreeNode is a structural type matching the node kinds produced by
 * services/data_processing/lambda/condition_grammar.py.
 * Kept as `any` for v1 to avoid an exhaustive tagged union at the expense of
 * readability; strict callers can narrow via the helper predicates below.
 */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type TreeNode = any;

// ---------------------------------------------------------------------------
// Internal helpers — node-kind predicates
// ---------------------------------------------------------------------------

function isAnd(n: TreeNode): n is { and: TreeNode[] } {
  return n !== null && typeof n === 'object' && Array.isArray(n.and);
}

function isOr(n: TreeNode): n is { or: TreeNode[] } {
  return n !== null && typeof n === 'object' && Array.isArray(n.or);
}

function isNot(n: TreeNode): n is { not: TreeNode } {
  return n !== null && typeof n === 'object' && 'not' in n;
}

function isCmp(
  n: TreeNode,
): n is { cmp: Op; left: TreeNode; right: TreeNode } {
  return n !== null && typeof n === 'object' && 'cmp' in n;
}

function isWindow(n: TreeNode): n is { window: string; signal: number; periodMs: number } {
  return n !== null && typeof n === 'object' && 'window' in n;
}

/** A bare `{"signal": N}` node. Window nodes also carry `signal`, so they are excluded explicitly. */
function isSignal(n: TreeNode): n is { signal: number } {
  return n !== null && typeof n === 'object' && 'signal' in n && !('window' in n);
}

/** The grammar's window name for a tree node: the tree stores it upper case, the parser accepts lower case. */
function windowFnOf(n: { window: string }): WindowFn | null {
  const fn = String(n.window).toLowerCase();
  return (WINDOW_FUNCTIONS as readonly string[]).includes(fn) ? (fn as WindowFn) : null;
}

/** The left-hand operand a builder row can hold: a signal, or a window on a signal. */
function operandOf(n: TreeNode): { signalId: number; window?: ComparisonRow['window'] } | null {
  if (isSignal(n)) return { signalId: n.signal };
  if (isWindow(n)) {
    const fn = windowFnOf(n);
    if (fn === null) return null;
    return { signalId: n.signal, window: { fn, periodMs: n.periodMs } };
  }
  return null;
}

function isConst(n: TreeNode): n is { const: number } {
  return n !== null && typeof n === 'object' && 'const' in n;
}

function isMret(
  n: TreeNode,
): n is { mret: [string, TreeNode][] } {
  return n !== null && typeof n === 'object' && Array.isArray(n.mret);
}

// ---------------------------------------------------------------------------
// Operator flip — used when signal appears on the right of a comparison
// ---------------------------------------------------------------------------

const FLIPPED_OP: Record<Op, Op> = {
  '>': '<',
  '>=': '<=',
  '<': '>',
  '<=': '>=',
  '==': '==',
  '!=': '!=',
};

function flipOp(op: Op): Op {
  return FLIPPED_OP[op];
}

// ---------------------------------------------------------------------------
// treeToBuilderRows
// ---------------------------------------------------------------------------

/**
 * Convert a ComparisonRow back to a normalised tree node (signal/window on left, const on right).
 * Used when storing alarm conditions so they are always normalised.
 */
function cmpRowToConditionNode(row: ComparisonRow): TreeNode {
  const left = row.window
    ? { window: row.window.fn.toUpperCase(), signal: row.signalId, periodMs: row.window.periodMs }
    : { signal: row.signalId };
  return { cmp: row.op, left, right: { const: row.threshold } };
}

/**
 * Try to extract a ComparisonRow from a cmp node.
 * Returns null when the node is not a plain signal-OP-const comparison.
 */
function extractCmpRow(node: TreeNode): ComparisonRow | null {
  if (!isCmp(node)) return null;

  const op = node.cmp as Op;
  const left = node.left as TreeNode;
  const right = node.right as TreeNode;

  const lhs = operandOf(left);
  if (lhs !== null && isConst(right)) {
    return { kind: 'comparison', ...lhs, op, threshold: right.const };
  }

  const rhs = operandOf(right);
  if (isConst(left) && rhs !== null) {
    // Normalise: const OP operand  →  operand (flipped OP) const
    return { kind: 'comparison', ...rhs, op: flipOp(op), threshold: left.const };
  }

  // signal OP signal, or any other combination
  return null;
}

/** Unknown result — returned when no builder mode matches. */
const UNKNOWN_SHAPE: BuilderShape = { mode: 'unknown', rows: [] };

/**
 * Convert a parse tree (collection-condition or upload-condition) into builder rows.
 *
 * Returns mode='unknown' and rows=[] when the tree doesn't map to any supported
 * builder mode; callers then fall back to expression mode (treeToExpression).
 */
export function treeToBuilderRows(tree: TreeNode | null | undefined): BuilderShape {
  // null/undefined — TIME_BASED campaigns or missing tree
  if (tree === null || tree === undefined) {
    return { mode: 'unknown', rows: [] };
  }

  // --- alarms mode: multi_rising_edge_trigger at root ---
  // Return 'alarms' only when every alarm condition maps to a supported builder row
  // (a plain signal-OP-const comparison, flipping const-left as the cmp path does).
  // Conditions that don't map (e.g. AND, OR, NOT, arith) make the whole tree unknown
  // so the user edits it in expression mode rather than seeing a blank row.
  if (isMret(tree)) {
    const rows: AlarmRow[] = [];
    for (const [name, condition] of tree.mret as [string, TreeNode][]) {
      const cmpRow = extractCmpRow(condition);
      if (cmpRow === null) return UNKNOWN_SHAPE;
      // Store the normalised condition (signal/window on left, const on right)
      rows.push({ kind: 'alarm' as const, name, condition: cmpRowToConditionNode(cmpRow) });
    }
    return { mode: 'alarms', rows };
  }

  // --- match_all: AND of plain cmp nodes at root ---
  if (isAnd(tree)) {
    const rows: ComparisonRow[] = [];
    for (const child of tree.and) {
      const row = extractCmpRow(child);
      if (row === null) return UNKNOWN_SHAPE; // non-cmp child → unknown
      rows.push(row);
    }
    return { mode: 'match_all', rows };
  }

  // --- match_any: OR of plain cmp nodes at root ---
  if (isOr(tree)) {
    const rows: ComparisonRow[] = [];
    for (const child of tree.or) {
      const row = extractCmpRow(child);
      if (row === null) return UNKNOWN_SHAPE; // non-cmp child → unknown
      rows.push(row);
    }
    return { mode: 'match_any', rows };
  }

  // --- single comparison at root → match_all with one row ---
  if (isCmp(tree)) {
    const row = extractCmpRow(tree);
    if (row === null) return UNKNOWN_SHAPE;
    return { mode: 'match_all', rows: [row] };
  }

  // NOT at root, arith at root, or anything else → unknown
  return UNKNOWN_SHAPE;
}

// ---------------------------------------------------------------------------
// treeToExpression
// ---------------------------------------------------------------------------

/** Precedence levels for operator-precedence-based parenthesisation. */
const PREC = {
  or: 1,
  and: 2,
  not: 3,
  cmp: 4,
  add_sub: 5,
  mul_div: 6,
  atom: 7,
} as const;

type PrecLevel = (typeof PREC)[keyof typeof PREC];

/** Emit a numeric value: integers without decimal point, floats as-is. */
function emitNumber(v: number): string {
  if (Number.isInteger(v)) return String(v);
  return String(v); // JavaScript's default string representation is correct
}

/** Wrap `inner` in parentheses if its precedence is lower than `parentPrec`. */
function maybeParens(inner: string, childPrec: PrecLevel, parentPrec: PrecLevel): string {
  return childPrec < parentPrec ? `(${inner})` : inner;
}

/**
 * Render a tree back to its canonical expression text.
 *
 * Used by builderRowsToExpression to put alarm sub-trees into the mret call.
 * Idempotent: treeToExpression(parse(text)) produces text that re-parses to the
 * same tree.
 */
export function treeToExpression(node: TreeNode): string {
  return emitNode(node, PREC.or); // start with the lowest precedence as the "parent" floor
}

function emitNode(node: TreeNode, parentPrec: PrecLevel): string {
  if (node === null || node === undefined) {
    throw new Error('conditionTree: cannot emit null/undefined node');
  }

  // --- const ---
  if (isConst(node)) {
    const s = emitNumber(node.const);
    // Negative numbers at atom level are fine; parenthesise if used in an op context
    return node.const < 0 && parentPrec > PREC.atom ? `(${s})` : s;
  }

  // --- signal ---
  if (isSignal(node)) {
    return `signal(${node.signal})`;
  }

  // --- name_literal (only inside mret) ---
  if (node !== null && typeof node === 'object' && 'name_literal' in node) {
    return `'${(node.name_literal as string).replace(/'/g, '_')}'`;
  }

  // --- window --- (the tree stores the name upper case; the parser accepts lower case only)
  if (isWindow(node)) {
    return `${String(node.window).toLowerCase()}(signal(${node.signal}), ${node.periodMs})`;
  }

  // --- fn (math function) ---
  if (node !== null && typeof node === 'object' && 'fn' in node) {
    const args = (node.args as TreeNode[]).map((a: TreeNode) => emitNode(a, PREC.or));
    return `${node.fn}(${args.join(', ')})`;
  }

  // --- custom_function ---
  if (node !== null && typeof node === 'object' && 'custom_function' in node) {
    const args = (node.args as TreeNode[]).map((a: TreeNode) => emitNode(a, PREC.or));
    return `${node.custom_function}(${args.join(', ')})`;
  }

  // --- mret ---
  // --- python custom function (spec 2026-12-23-fwe-python-custom-functions D3) ---
  if (node !== null && typeof node === 'object' && 'python' in node) {
    const py = node.python as { s3Prefix: string; module: string; args: TreeNode[] };
    const quote = (s: string) => `'${s.replace(/'/g, '_')}'`;
    const parts = [quote('python'), quote(py.s3Prefix), quote(py.module)];
    for (const a of py.args) parts.push(emitNode(a, PREC.or));
    return `custom_function(${parts.join(', ')})`;
  }

  if (isMret(node)) {
    const parts: string[] = [];
    for (const [name, cond] of node.mret as [string, TreeNode][]) {
      const safeName = (name as string).replace(/'/g, '_');
      parts.push(`'${safeName}'`);
      parts.push(emitNode(cond, PREC.or));
    }
    return `multi_rising_edge_trigger(${parts.join(', ')})`;
  }

  // --- not ---
  if (isNot(node)) {
    const inner = emitNode(node.not, PREC.not);
    return maybeParens(`NOT ${inner}`, PREC.not, parentPrec);
  }

  // --- and ---
  if (isAnd(node)) {
    const parts = node.and.map((c: TreeNode) => emitNode(c, PREC.and));
    const expr = parts.join(' AND ');
    return maybeParens(expr, PREC.and, parentPrec);
  }

  // --- or ---
  if (isOr(node)) {
    const parts = node.or.map((c: TreeNode) => emitNode(c, PREC.or));
    const expr = parts.join(' OR ');
    return maybeParens(expr, PREC.or, parentPrec);
  }

  // --- cmp ---
  if (isCmp(node)) {
    const left = emitNode(node.left, PREC.cmp);
    const right = emitNode(node.right, PREC.cmp);
    const expr = `${left} ${node.cmp} ${right}`;
    return maybeParens(expr, PREC.cmp, parentPrec);
  }

  // --- arith ---
  if (node !== null && typeof node === 'object' && 'arith' in node) {
    const op = node.arith as string;
    const isMulDiv = op === '*' || op === '/';
    const myPrec: PrecLevel = isMulDiv ? PREC.mul_div : PREC.add_sub;
    const left = emitNode(node.left, myPrec);
    const right = emitNode(node.right, myPrec);
    const expr = `${left} ${op} ${right}`;
    return maybeParens(expr, myPrec, parentPrec);
  }

  throw new Error(`conditionTree: unrecognised node: ${JSON.stringify(node)}`);
}

// ---------------------------------------------------------------------------
// builderRowsToExpression
// ---------------------------------------------------------------------------

/** Sanitise a trigger name for single-quoted emission (replace ' with _). */
function sanitiseName(name: string): string {
  return name.replace(/'/g, '_');
}

/**
 * Compose an expression string from builder rows.
 *
 * The result re-parses back to the same tree shape (round-trip property).
 *
 * Throws when mode === 'unknown' — callers must not call this with unknown.
 */
export function builderRowsToExpression(shape: BuilderShape): string {
  const { mode, rows } = shape;

  if (mode === 'unknown') {
    throw new Error('conditionTree: builderRowsToExpression called with mode=unknown');
  }

  if (mode === 'alarms') {
    const parts: string[] = [];
    for (const row of rows as AlarmRow[]) {
      parts.push(`'${sanitiseName(row.name)}'`);
      parts.push(treeToExpression(row.condition));
    }
    return `multi_rising_edge_trigger(${parts.join(', ')})`;
  }

  // match_all / match_any
  const separator = mode === 'match_all' ? ' AND ' : ' OR ';
  const tokens = (rows as ComparisonRow[]).map((row) => {
    const operand = row.window
      ? `${row.window.fn}(signal(${row.signalId}), ${row.window.periodMs})`
      : `signal(${row.signalId})`;
    return `${operand} ${row.op} ${emitNumber(row.threshold)}`;
  });

  return tokens.join(separator);
}
