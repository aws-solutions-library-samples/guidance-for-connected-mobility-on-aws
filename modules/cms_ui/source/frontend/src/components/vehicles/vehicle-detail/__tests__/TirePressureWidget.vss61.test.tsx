// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// VSS 6.1 (3D.4 U6, spec D11): tire pressure arrives in kPa after the switch; the
// widget takes kPa and must show the same text and status it showed for the same
// tire in PSI before the switch.
//
// "Before" is the text today's widget rendered for a PSI input ("32.0 PSI", status by
// < 28 / < 30 PSI), written here as literals. "After" is the same tire sent in kPa.
//
// Mutants:
//   widget shows kPa without kpaToPsi            → "220.6 PSI" → caught (text test)
//   thresholds compared as PSI against kPa input → every tire "success" → caught (status test)
//   thresholds widened to 30/32 PSI              → 29.9 PSI "error" → caught (status test)

import React from 'react';
import { render, screen } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, it, expect } from 'vitest';

import TirePressureWidget from '../TirePressureWidget';
import { KM_PER_MILE, KPA_PER_PSI, kpaToPsi, psiToKpa } from '../../../../utils/units';

function statusOf(text: string): string {
  const el = screen.getByText(text);
  const host = el.closest('[class*="status-"]');
  const m = host?.className.match(/status-(error|warning|success)/);
  return m ? m[1] : 'none';
}

describe('VSS 6.1: conversion factors are conversions-6.1.json', () => {
  it('KPA_PER_PSI is "196" and KM_PER_MILE is "66"', () => {
    const conv = JSON.parse(
      readFileSync(resolve(__dirname, '../../../../../../../../../deployment/config/vss/conversions-6.1.json'), 'utf8'),
    );
    for (const id of ['196', '199', '202', '205']) {
      expect([conv[id].from_unit, conv[id].to_unit, conv[id].offset]).toEqual(['PSI', 'kPa', 0]);
      expect(conv[id].factor).toBe(KPA_PER_PSI);
    }
    expect([conv['66'].from_unit, conv['66'].to_unit, conv['66'].factor]).toEqual(['mph', 'km/h', KM_PER_MILE]);
  });
});

describe('TirePressureWidget: same text before and after the switch', () => {
  it('a tire at 32.0/31.8/30.4/29.6 PSI sent in kPa shows today\'s PSI text', () => {
    // Producer values rounded to 0.1 kPa, as a decoder would emit them.
    const kpa = (psi: number) => Math.round(psiToKpa(psi) * 10) / 10;
    render(
      <TirePressureWidget
        tirePressure={{ tire_fl: kpa(32.0), tire_fr: kpa(31.8), tire_rl: kpa(30.4), tire_rr: kpa(29.6) }}
      />,
    );
    // Before (PSI input, today's widget): "32.0 PSI", "31.8 PSI", "30.4 PSI", "29.6 PSI".
    for (const t of ['32.0 PSI', '31.8 PSI', '30.4 PSI', '29.6 PSI']) {
      expect(screen.getByText(t)).toBeInTheDocument();
    }
    expect(screen.queryByText(/220\.\d PSI/)).toBeNull();
    expect(screen.getByText(/Normal: 30-35 PSI • Warning: 28-30 PSI • Critical: <28 PSI/)).toBeInTheDocument();
  });

  it('status bands stay 28 and 30 PSI', () => {
    render(
      <TirePressureWidget
        tirePressure={{
          tire_fl: psiToKpa(27.9),
          tire_fr: psiToKpa(28.0),
          tire_rl: psiToKpa(29.9),
          tire_rr: psiToKpa(30.0),
        }}
      />,
    );
    // Before: 27.9 error, 28.0 warning, 29.9 warning, 30.0 success.
    expect(statusOf('27.9 PSI')).toBe('error');
    expect(statusOf('28.0 PSI')).toBe('warning');
    expect(statusOf('29.9 PSI')).toBe('warning');
    expect(statusOf('30.0 PSI')).toBe('success');
  });

  it('absent and zero readings show N/A, as before', () => {
    render(<TirePressureWidget tirePressure={{ tire_fl: 0, tire_fr: psiToKpa(32) }} />);
    expect(screen.getAllByText('N/A')).toHaveLength(3);
    expect(kpaToPsi(psiToKpa(32))).toBeCloseTo(32, 10);
  });
});
