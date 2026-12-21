// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * uploadOnRequestPreset.test.ts — unit tests for uploadOnRequestPreset.ts
 * (spec 2026-12-02 §D6, T7.3).
 *
 * MUSTs each with a vitest:
 *   MUST1 — preset writes exactly `signal(1350) == 1`
 *   MUST2 — AND-combine with an existing expression
 *   MUST3 — no duplicate when applied twice
 *
 * Mutants (each fails a named test on its own assertion; restore after check):
 *   Mutant-SignalId: change CMS_UPLOAD_REQUEST_SIGNAL_ID to 1351
 *     → applyUploadOnRequestPreset('') === 'signal(1351) == 1' ≠ 'signal(1350) == 1'
 *     → MUST1 "applyUploadOnRequestPreset on empty string returns the exact preset term" FAILS ✓
 *   Mutant-OR: use || instead of && in applyUploadOnRequestPreset
 *     → applyUploadOnRequestPreset('x > 0') === 'signal(1350) == 1 || x > 0'
 *     → MUST2 "prepends with && when expr is non-empty" FAILS ✓
 */

import { describe, it, expect } from 'vitest';
import {
  CMS_UPLOAD_REQUEST_SIGNAL_ID,
  applyUploadOnRequestPreset,
  removeUploadOnRequestPreset,
  hasUploadOnRequestPreset,
} from '../uploadOnRequestPreset';

// ---------------------------------------------------------------------------
// MUST1 — preset writes exactly signal(1350) == 1
// Mutant-SignalId: change constant to 1351 → 'signal(1351) == 1' ≠ expected → FAILS ✓
// ---------------------------------------------------------------------------

describe('MUST1 — preset writes exactly signal(1350) == 1', () => {
  it('applyUploadOnRequestPreset on empty string returns the exact preset term', () => {
    const result = applyUploadOnRequestPreset('');
    expect(result).toBe('signal(1350) == 1');
    // Mutation guard: the constant must be exactly 1350
    expect(CMS_UPLOAD_REQUEST_SIGNAL_ID).toBe(1350);
  });

  it('applyUploadOnRequestPreset on whitespace-only also returns the exact preset term', () => {
    expect(applyUploadOnRequestPreset('   ')).toBe('signal(1350) == 1');
  });
});

// ---------------------------------------------------------------------------
// MUST2 — AND-combine with an existing expression
// Mutant-OR: || instead of && → 'signal(1350) == 1 || x > 0' ≠ expected → FAILS ✓
// ---------------------------------------------------------------------------

describe('MUST2 — AND-combine with existing expression', () => {
  it('applyUploadOnRequestPreset prepends with && when expr is non-empty', () => {
    const result = applyUploadOnRequestPreset('x > 0');
    expect(result).toBe('signal(1350) == 1 && (x > 0)');
    // Mutation guard: must use &&, not ||
    expect(result).toContain('&&');
    expect(result).not.toContain('||');
  });

  it('removal leaves the existing condition intact after AND-combine', () => {
    const combined = applyUploadOnRequestPreset('signal(99) > 0');
    expect(combined).toBe('signal(1350) == 1 && (signal(99) > 0)');
    const restored = removeUploadOnRequestPreset(combined);
    expect(restored).toBe('signal(99) > 0');
  });

  it('removal of standalone preset returns empty string', () => {
    expect(removeUploadOnRequestPreset('signal(1350) == 1')).toBe('');
  });

  it('removal of expr not containing preset returns expr unchanged', () => {
    expect(removeUploadOnRequestPreset('signal(99) > 0')).toBe('signal(99) > 0');
  });
});

// ---------------------------------------------------------------------------
// MUST3 — no duplicate when applied twice
// ---------------------------------------------------------------------------

describe('MUST3 — no duplicate when applied twice', () => {
  it('applying preset twice on empty expr produces one term only', () => {
    const once = applyUploadOnRequestPreset('');
    const twice = applyUploadOnRequestPreset(once);
    expect(twice).toBe('signal(1350) == 1');
    // Mutation guard: would be 'signal(1350) == 1 && signal(1350) == 1' without idempotency guard
    expect(twice.split('signal(1350)').length - 1).toBe(1);
  });

  it('applying preset twice on non-empty expr produces one term only', () => {
    const once = applyUploadOnRequestPreset('x > 0');
    const twice = applyUploadOnRequestPreset(once);
    expect(twice).toBe('signal(1350) == 1 && (x > 0)');
    // Mutation guard: without idempotency would be 'signal(1350) == 1 && signal(1350) == 1 && (x > 0)'
    expect(twice.split('signal(1350)').length - 1).toBe(1);
  });

  it('hasUploadOnRequestPreset returns true when preset is the full expression', () => {
    expect(hasUploadOnRequestPreset('signal(1350) == 1')).toBe(true);
  });

  it('hasUploadOnRequestPreset returns true when preset is the leading AND clause', () => {
    expect(hasUploadOnRequestPreset('signal(1350) == 1 && other > 0')).toBe(true);
  });

  it('hasUploadOnRequestPreset returns false for empty string', () => {
    expect(hasUploadOnRequestPreset('')).toBe(false);
  });

  it('hasUploadOnRequestPreset returns false for unrelated expression', () => {
    expect(hasUploadOnRequestPreset('signal(99) > 0')).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// W5 — parenthesizes existing expression so request term guards the whole of it
// Mutant "no-parens": `${PRESET_TERM} && ${t}` without wrapping →
//   'signal(1350) == 1 && a || b' ≠ 'signal(1350) == 1 && (a || b)' → FAILS ✓
// ---------------------------------------------------------------------------

describe('W5 — applyUploadOnRequestPreset parenthesizes for || precedence', () => {
  it('wraps a top-level || expression in parentheses', () => {
    const result = applyUploadOnRequestPreset('a || b');
    expect(result).toBe('signal(1350) == 1 && (a || b)');
  });

  it('also wraps a && expression (consistent form)', () => {
    const result = applyUploadOnRequestPreset('a && b');
    expect(result).toBe('signal(1350) == 1 && (a && b)');
  });

  it('hasUploadOnRequestPreset returns true for the parenthesized form', () => {
    expect(hasUploadOnRequestPreset('signal(1350) == 1 && (a || b)')).toBe(true);
  });

  it('removeUploadOnRequestPreset strips parens and returns the original || expression', () => {
    // Mutant "remove-no-paren": only strips unparenthesized form →
    //   removes 'signal(1350) == 1 && ' but leaves '(a || b)' → FAILS ✓
    const result = removeUploadOnRequestPreset('signal(1350) == 1 && (a || b)');
    expect(result).toBe('a || b');
  });

  it('removeUploadOnRequestPreset strips parens for && expression', () => {
    expect(removeUploadOnRequestPreset('signal(1350) == 1 && (a && b)')).toBe('a && b');
  });

  it('apply then remove is the identity for a || expression', () => {
    const original = 'a || b';
    const applied = applyUploadOnRequestPreset(original);
    const restored = removeUploadOnRequestPreset(applied);
    expect(restored).toBe(original);
  });

  it('no double parentheses on repeated apply/remove round trips', () => {
    const original = 'a || b';
    const once = applyUploadOnRequestPreset(original);
    expect(once).toBe('signal(1350) == 1 && (a || b)');
    const removed = removeUploadOnRequestPreset(once);
    expect(removed).toBe(original);
    const twice = applyUploadOnRequestPreset(removed);
    // Must be the same as once — no extra wrapping on the second apply
    expect(twice).toBe(once);
  });

  it('apply then remove is the identity for an already-parenthesized input', () => {
    const original = '(a || b)';
    const applied = applyUploadOnRequestPreset(original);
    const restored = removeUploadOnRequestPreset(applied);
    expect(restored).toBe(original);
  });
});

// ---------------------------------------------------------------------------
// Suggestion — preset term anywhere prevents duplicate on apply
// ---------------------------------------------------------------------------

describe('Suggestion — applying preset when term exists anywhere adds no second one', () => {
  it('does not add a second preset term when expression ends with the preset', () => {
    const expr = 'x > 0 && signal(1350) == 1';
    const result = applyUploadOnRequestPreset(expr);
    // No second copy added
    expect(result).toBe(expr);
    expect(result.split('signal(1350)').length - 1).toBe(1);
  });

  it('does not add a second preset term when expression contains the preset mid-string', () => {
    const expr = 'a && signal(1350) == 1 && b';
    const result = applyUploadOnRequestPreset(expr);
    expect(result).toBe(expr);
    expect(result.split('signal(1350)').length - 1).toBe(1);
  });
});

// ---------------------------------------------------------------------------
// Architect (Group 7 fix group): the term must guard the WHOLE rest of the condition.
// Mutants: remove's old `startsWith('… && (') && endsWith(')')` slice (fails the `(a) || (b)` case);
// has() back to a bare startsWith (fails the unguarded `|| b` case).
// ---------------------------------------------------------------------------

describe('Architect — has/remove only accept a term that guards the whole condition', () => {
  it('remove leaves an expression whose outer parens do not wrap the whole rest unchanged', () => {
    const expr = 'signal(1350) == 1 && (signal(99) == 0) || (signal(100) > 0)';
    expect(removeUploadOnRequestPreset(expr)).toBe(expr);
  });

  it('has() is false when a top-level || follows the leading term (it does not guard b)', () => {
    expect(hasUploadOnRequestPreset('signal(1350) == 1 && a || b')).toBe(false);
    expect(hasUploadOnRequestPreset('signal(1350) == 1 && (a) || (b)')).toBe(false);
  });

  it('has() is true for the guarded forms', () => {
    expect(hasUploadOnRequestPreset('signal(1350) == 1')).toBe(true);
    expect(hasUploadOnRequestPreset('signal(1350) == 1 && (a || b)')).toBe(true);
    expect(hasUploadOnRequestPreset('signal(1350) == 1 && (a) && (b)')).toBe(true);
    expect(hasUploadOnRequestPreset('signal(1350) == 1 && a && b')).toBe(true);
  });

  it('remove of the applied form of a parenthesized-group input gives the input back exactly', () => {
    const input = '(signal(99) == 0) || (signal(100) > 0)';
    const applied = applyUploadOnRequestPreset(input);
    expect(applied).toBe('signal(1350) == 1 && ((signal(99) == 0) || (signal(100) > 0))');
    expect(removeUploadOnRequestPreset(applied)).toBe(input);
  });

  it('a || inside a quoted string or nested parens is not top-level', () => {
    expect(hasUploadOnRequestPreset('signal(1350) == 1 && (a || b) && c')).toBe(true);
    expect(hasUploadOnRequestPreset("signal(1350) == 1 && signal(5) == 'x||y'")).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// W3 — grammar's OR keyword treated like || (condition_grammar.py:188-193, case-sensitive)
// Mutant "or-only": hasTopLevelOr back to || only → MUST1a/b fail (has() stays true) ✓
// Mutant "no-word-boundary": OR matched without word-boundary check → xORy test fails ✓
// ---------------------------------------------------------------------------

describe('W3 — hasTopLevelOr treats grammar OR keyword like ||', () => {
  // MUST1: top-level OR keyword means the preset does NOT guard the whole condition
  it('has() is false when OR keyword creates a top-level disjunction outside parens', () => {
    expect(hasUploadOnRequestPreset('signal(1350) == 1 && signal(99) == 0 OR signal(100) > 0')).toBe(false);
  });

  it('has() is false when OR keyword follows a parenthesized group at top level', () => {
    expect(hasUploadOnRequestPreset('signal(1350) == 1 && (signal(99) == 0 OR signal(100) > 0) OR signal(5) > 0')).toBe(false);
  });

  it('remove leaves an OR-unguarded expression unchanged (MUST1)', () => {
    const expr1 = 'signal(1350) == 1 && signal(99) == 0 OR signal(100) > 0';
    expect(removeUploadOnRequestPreset(expr1)).toBe(expr1);
    const expr2 = 'signal(1350) == 1 && (signal(99) == 0 OR signal(100) > 0) OR signal(5) > 0';
    expect(removeUploadOnRequestPreset(expr2)).toBe(expr2);
  });

  // MUST2: builder match_any output round-trips correctly
  it('apply/has/remove round-trips the builder match_any output (MUST2)', () => {
    const matchAnyExpr = 'signal(99) == 0 OR signal(100) > 0';
    const applied = applyUploadOnRequestPreset(matchAnyExpr);
    expect(applied).toBe('signal(1350) == 1 && (signal(99) == 0 OR signal(100) > 0)');
    expect(hasUploadOnRequestPreset(applied)).toBe(true);
    expect(removeUploadOnRequestPreset(applied)).toBe(matchAnyExpr);
  });

  it('OR inside quotes is not a top-level OR (MUST2)', () => {
    // 'xORy' in a quoted string — quote tracking skips the OR check
    expect(hasUploadOnRequestPreset("signal(1350) == 1 && signal(5) == 'xORy'")).toBe(true);
  });

  it('OR embedded in an identifier (xORy) is not a top-level OR — word-boundary check (MUST2)', () => {
    // The char before O is 'x' (word char) → not a keyword match
    expect(hasUploadOnRequestPreset('signal(1350) == 1 && xORy == 0')).toBe(true);
  });

  // MUST3: grammar is case-sensitive (condition_grammar.py:188 "name == 'OR'")
  it('lowercase or is NOT the grammar keyword — OR check is case-sensitive (MUST3)', () => {
    // 'or' does not match the grammar's keyword; condition is still guarded by the preset
    expect(hasUploadOnRequestPreset('signal(1350) == 1 && a or b')).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// Review g7 cycle 3 W2 (architect): OR right after a number literal is the keyword (the grammar's NUMBER token ends
// at the last digit). Mutant: the cycle 2 one-character word-boundary check (fails 0OR and 1.5OR).
// ---------------------------------------------------------------------------

describe('Review g7 cycle 3 W2 — OR directly after a number is a top-level OR', () => {
  it.each([
    'signal(1350) == 1 && signal(99) == 0OR signal(100) > 0',
    'signal(1350) == 1 && signal(99) == 1.5OR signal(100) > 0',
  ])('has() is false and remove leaves it unchanged: %s', (expr) => {
    expect(hasUploadOnRequestPreset(expr)).toBe(false);
    expect(removeUploadOnRequestPreset(expr)).toBe(expr);
  });

  it.each(['x9OR', '_OR', '9_OR', '1e5OR'])('a name ending in OR is not the keyword: %s', (name) => {
    expect(hasUploadOnRequestPreset(`signal(1350) == 1 && ${name} > 0`)).toBe(true);
  });
});
