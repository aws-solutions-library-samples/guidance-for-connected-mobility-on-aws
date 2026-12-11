// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * uploadOnRequestPreset.ts — helpers for the "When requested from CMS" upload
 * condition preset (spec 2026-12-02 §D6, T7.3).
 *
 * Vehicle.Cms.StoredDataUploadRequest — the signal the car asserts when CMS
 * requests a stored-data upload. The preset writes `signal(1350) == 1` and
 * can be AND-combined with an existing upload condition expression.
 */

/** Signal ID for Vehicle.Cms.StoredDataUploadRequest. */
export const CMS_UPLOAD_REQUEST_SIGNAL_ID = 1350;

/** The exact preset expression term. */
const PRESET_TERM = `signal(${CMS_UPLOAD_REQUEST_SIGNAL_ID}) == 1`;

const PRESET_PREFIX = `${PRESET_TERM} && `;

/** Index of the `)` matching the `(` at `open` (quotes skipped), or -1. */
function matchingParen(s: string, open: number): number {
  let depth = 0;
  let quote: string | null = null;
  for (let i = open; i < s.length; i++) {
    const c = s[i];
    if (quote) {
      if (c === quote) quote = null;
    } else if (c === '"' || c === "'") {
      quote = c;
    } else if (c === '(') {
      depth++;
    } else if (c === ')') {
      depth--;
      if (depth === 0) return i;
    }
  }
  return -1;
}

/** True when `s` is one parenthesized group: `(` at 0 matched by the final `)`. */
function isWrapped(s: string): boolean {
  return s.startsWith('(') && matchingParen(s, 0) === s.length - 1;
}

/** True when `s` has a `||` or the grammar's `OR` keyword outside every parenthesis and quote. */
function hasTopLevelOr(s: string): boolean {
  let depth = 0;
  let quote: string | null = null;
  for (let i = 0; i < s.length; i++) {
    const c = s[i];
    if (quote) {
      if (c === quote) quote = null;
    } else if (c === '"' || c === "'") {
      quote = c;
    } else if (c === '(') {
      depth++;
    } else if (c === ')') {
      depth--;
    } else if (depth === 0 && c === '|' && s[i + 1] === '|') {
      return true;
    } else if (depth === 0 && c === 'O' && s[i + 1] === 'R') {
      // Grammar's OR keyword (condition_grammar.py:188-193, case-sensitive).
      // Token-boundary check as the grammar's tokenizer sees it: the character after must not continue a name, and
      // the run of [A-Za-z0-9_] before the O must be empty or a number literal's digits (NUMBER is -?\d+(\.\d+)?,
      // condition_grammar.py:89, so `0OR` and `1.5OR` are a number then the keyword; `x9OR` and `_OR` are names).
      let j = i;
      while (j > 0 && /[a-zA-Z0-9_]/.test(s[j - 1])) j--;
      const runBefore = s.slice(j, i);
      const after = i + 2 < s.length ? s[i + 2] : '';
      if (/^[0-9]*$/.test(runBefore) && !/[a-zA-Z0-9_]/.test(after)) {
        return true;
      }
    }
  }
  return false;
}

/**
 * The condition the preset term guards, when `t` is `signal(1350) == 1 && <rest>` and the term really guards all of
 * `<rest>`: `<rest>` is one parenthesized group, or has no top-level `||` (`&&` binds tighter than `||`, so
 * `signal(1350) == 1 && a || b` uploads whenever `b` holds and is NOT the preset). Returns null otherwise.
 */
function guardedRest(t: string): string | null {
  if (!t.startsWith(PRESET_PREFIX)) return null;
  const rest = t.slice(PRESET_PREFIX.length).trim();
  if (isWrapped(rest)) return rest.slice(1, -1).trim();
  if (!hasTopLevelOr(rest)) return rest;
  return null;
}

/**
 * Returns true when `expr` is the CMS upload-request preset: the term alone, or the term AND-guarding the whole of
 * the rest of the condition (see `guardedRest`).
 */
export function hasUploadOnRequestPreset(expr: string): boolean {
  const t = expr.trim();
  return t === PRESET_TERM || guardedRest(t) !== null;
}

/**
 * Returns `expr` with the CMS upload-request preset AND-combined at the front.
 * Idempotent — if the preset term appears anywhere in `expr`, returns `expr` unchanged.
 *
 * The existing condition is wrapped in parentheses so that the request term
 * guards the whole expression even when it contains a top-level `||`:
 *
 * - `''`           → `signal(1350) == 1`
 * - `'x > 0'`      → `signal(1350) == 1 && (x > 0)`
 * - `'a || b'`     → `signal(1350) == 1 && (a || b)`
 * - already preset → unchanged (no duplicate)
 */
export function applyUploadOnRequestPreset(expr: string): string {
  if (hasUploadOnRequestPreset(expr)) return expr;
  const t = expr.trim();
  // Idempotent: if the preset term appears anywhere (e.g. trailing), don't add again.
  if (t.includes(PRESET_TERM)) return expr;
  return t ? `${PRESET_TERM} && (${t})` : PRESET_TERM;
}

/**
 * Returns `expr` with the CMS upload-request preset term removed, leaving any
 * existing condition intact.  Strips the parentheses added by
 * `applyUploadOnRequestPreset` so that round-trips are the identity:
 *
 * - `signal(1350) == 1`              → `''`
 * - `signal(1350) == 1 && (x > 0)`  → `x > 0`     (parenthesized form)
 * - `signal(1350) == 1 && x > 0`    → `x > 0`     (legacy unparenthesized form)
 * - expr without preset              → unchanged (also `signal(1350) == 1 && a || b`, which is not the preset)
 */
export function removeUploadOnRequestPreset(expr: string): string {
  const t = expr.trim();
  if (t === PRESET_TERM) return '';
  // Only strip the outer parentheses when they wrap the whole rest: for
  // `signal(1350) == 1 && (a) || (b)` a naive slice would leave `a) || (b`.
  const rest = guardedRest(t);
  return rest === null ? t : rest;
}
