// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from 'vitest';
import { faultEcuLabel } from '../faultStateEcu';

// Issue 2026-11-12-console-api-identity-fields: faultState.ecus keys are labels ("2" and
// "ECU2" both exist live); the console printed "ECUECU2".
describe('faultEcuLabel', () => {
  it.each([
    ['2', 'ECU2'],
    [2, 'ECU2'],
    ['ECU2', 'ECU2'],
    ['ecu2', 'ECU2'],
    ['ECU_2', 'ECU2'],
    [' 3 ', 'ECU3'],
    ['ECU10', 'ECU10'],
  ])('%p → %s', (key, label) => {
    expect(faultEcuLabel(key)).toBe(label);
  });

  it('never doubles the prefix', () => {
    for (const key of ['ECU2', 'ecu2', 'Ecu 2', 'ECU-2']) {
      expect(faultEcuLabel(key)).not.toMatch(/ECUECU/i);
    }
  });
});
