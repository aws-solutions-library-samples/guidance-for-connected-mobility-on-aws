// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * resolveClearComponent — which ECU a DTC clear is addressed to.
 *
 * issues/2026-09-29-dtc-clear-fails-for-ecu-less-dtc-and-ui-reports-success/.
 * The old `dtc.ecu ?? 'UNKNOWN'` sent a component name no vehicle has, so every
 * clear failed. Measured on staging: 179 of 179 ACTIVE rows carry no `ecu`, so the
 * derivation is the normal path, not a rare fallback.
 *
 * The load-bearing property is NOT "returns a string" but "never returns something
 * the vehicle cannot resolve" — so every case below asserts membership in the nine
 * real addresses, and 'UNKNOWN' is asserted against explicitly.
 */
import { describe, it, expect } from 'vitest';
import { resolveClearComponent, ECU_NAMES_FOR_TEST } from '@/utils/dtcEcu';

const VALID = new Set<string>(ECU_NAMES_FOR_TEST);

describe('resolveClearComponent', () => {
  it('prefers an explicit ecu on the row over any derivation', () => {
    // A producer that records the real address must always win.
    expect(resolveClearComponent({ code: 'B0001_FIRE', ecu: 'ECU_ENGINE' })).toBe('ECU_ENGINE');
  });

  it('derives the owning ECU from the code prefix', () => {
    expect(resolveClearComponent({ code: 'B0001_FIRE' })).toBe('ECU_BODY');
    // P-prefix default is ECU_ENGINE (simulation_lambda._ECU_PREFIX_DEFAULT['P'] = 2 = ECU_ENGINE).
    // ECU_POWERTRAIN only appears for specific override codes (P0700, etc.).
    expect(resolveClearComponent({ code: 'P0420' })).toBe('ECU_ENGINE');
    expect(resolveClearComponent({ code: 'C0035' })).toBe('ECU_BRAKE');
    expect(resolveClearComponent({ code: 'U0100' })).toBe('ECU_COMM');
  });

  it('applies code-level overrides before the prefix default', () => {
    // These mirror simulation_lambda._ECU_CODE_OVERRIDE.
    expect(resolveClearComponent({ code: 'P0700' })).toBe('ECU_POWERTRAIN');   // transmission
    expect(resolveClearComponent({ code: 'P0606' })).toBe('ECU_PCM');          // PCM processor
    expect(resolveClearComponent({ code: 'P0607' })).toBe('ECU_PCM');
    expect(resolveClearComponent({ code: 'P0A80' })).toBe('ECU_BATTERY_HV');
    expect(resolveClearComponent({ code: 'P0562' })).toBe('ECU_BATTERY_12V');
    expect(resolveClearComponent({ code: 'P0620' })).toBe('ECU_BATTERY_12V');
    expect(resolveClearComponent({ code: 'P0442' })).toBe('ECU_EVAP');
    expect(resolveClearComponent({ code: 'P205B' })).toBe('ECU_EVAP');
  });

  it('is case-insensitive on the prefix', () => {
    expect(resolveClearComponent({ code: 'b0001' })).toBe('ECU_BODY');
  });

  it('ignores a persisted UNKNOWN rather than echoing it back', () => {
    // Rows written by the old fallback may carry 'UNKNOWN' on disk. Sending it
    // back would reproduce the exact reported failure.
    expect(resolveClearComponent({ code: 'B0001_FIRE', ecu: 'UNKNOWN' })).toBe('ECU_BODY');
  });

  it('ignores a whitespace-only ecu', () => {
    // P0420 has no override, so it resolves via the P-prefix default → ECU_ENGINE.
    expect(resolveClearComponent({ code: 'P0420', ecu: '   ' })).toBe('ECU_ENGINE');
  });

  it('never returns UNKNOWN, empty, or an unresolvable name — for any input', () => {
    const inputs: Array<{ code?: string; ecu?: string }> = [
      {},
      { code: '' },
      { code: 'X9999' },
      { code: '0420' },
      { code: 'B0001_FIRE' },
      { code: 'P0420', ecu: 'UNKNOWN' },
      { code: undefined, ecu: undefined },
      { code: '???' },
    ];

    for (const input of inputs) {
      const got = resolveClearComponent(input);
      expect(got).not.toBe('UNKNOWN');
      expect(got.length).toBeGreaterThan(0);
      // The property that actually matters: the vehicle can resolve it.
      expect(VALID.has(got), `${JSON.stringify(input)} -> ${got} is not a real ECU`).toBe(true);
    }
  });

  it('keeps the ECU name list in step with the Python writers', () => {
    // deployment/scripts/dtc_ecu.py validates against
    // ecu_vocabulary_map.ALL_SIDECAR_ECU_NAMES. Two copies in two languages is a
    // known drift risk (tracked in the issue); this pins the count and contents on
    // this side so a rename on the other side surfaces here rather than at runtime.
    expect(ECU_NAMES_FOR_TEST).toHaveLength(9);
    expect([...ECU_NAMES_FOR_TEST].sort()).toEqual([
      'ECU_BATTERY_12V',
      'ECU_BATTERY_HV',
      'ECU_BODY',
      'ECU_BRAKE',
      'ECU_COMM',
      'ECU_ENGINE',
      'ECU_EVAP',
      'ECU_PCM',
      'ECU_POWERTRAIN',
    ]);
  });
});
