// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// RED tests for spec 2026-11-02-fi-ground-book-return D8, Group 9:
// returnedByLabel extension for operator_override (spec D8 "Shown where").
//
// Fails on the base because:
//   returnedByLabel('operator_override') returns "Fleet operator" instead of
//   "Fleet operator (override)" — the operator_override branch doesn't exist yet.
//
// Task 9.2.

import { describe, expect, it } from 'vitest';
import { returnedByLabel } from './labels';

describe('returnedByLabel — operator_override (spec D8)', () => {
  it('operator_override → "Fleet operator (override)" (mutation: "Fleet operator" fails this)', () => {
    expect(returnedByLabel('operator_override')).toBe('Fleet operator (override)');
  });

  it('operator → "Fleet operator" (control: existing behaviour unchanged)', () => {
    expect(returnedByLabel('operator')).toBe('Fleet operator');
  });

  it('simulated_fleet_operator → "Simulated fleet operator" (control: existing behaviour unchanged)', () => {
    expect(returnedByLabel('simulated_fleet_operator')).toBe('Simulated fleet operator');
  });

  it('null → "Fleet operator" (control)', () => {
    expect(returnedByLabel(null)).toBe('Fleet operator');
  });

  it('undefined → "Fleet operator" (control)', () => {
    expect(returnedByLabel(undefined)).toBe('Fleet operator');
  });

  it('operator_override is distinct from operator and simulated_fleet_operator', () => {
    const override = returnedByLabel('operator_override');
    const operator = returnedByLabel('operator');
    const sim = returnedByLabel('simulated_fleet_operator');
    expect(override).not.toBe(operator);
    expect(override).not.toBe(sim);
    expect(override).toContain('(override)');
  });

  it('unknown kind → "Fleet operator" (unknown falls through to base label)', () => {
    expect(returnedByLabel('some_future_kind')).toBe('Fleet operator');
  });
});
