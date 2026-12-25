// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Unit tests for campaignCondition.ts — the shared threshold and condition-
// grammar logic used by both CreateCampaignWizard and the edit form.
//
// These tests also cover the wizard's threshold-validation cases
// (1e3, .5, +5 refused; -12.5, 0, 3.14 accepted).

import { describe, it, expect } from 'vitest';
import {
  validateThreshold,
  validateMinInterval,
  conditionNotCollectedError,
  wizardSubmitError,
  SIMPLE_COND_RE,
  THRESHOLD_RE,
} from './campaignCondition';

describe('validateThreshold', () => {
  it('accepts zero', () => expect(validateThreshold('0')).toBeNull());
  it('accepts positive integer', () => expect(validateThreshold('100')).toBeNull());
  it('accepts negative integer', () => expect(validateThreshold('-5')).toBeNull());
  it('accepts decimal', () => expect(validateThreshold('3.14')).toBeNull());
  it('accepts negative decimal', () => expect(validateThreshold('-12.5')).toBeNull());
  it('accepts 0.0', () => expect(validateThreshold('0.0')).toBeNull());

  it('rejects empty string', () => expect(validateThreshold('')).not.toBeNull());
  it('rejects whitespace-only', () => expect(validateThreshold('  ')).not.toBeNull());

  // Wizard cases: the wizard must reject these same values
  it('rejects scientific notation: 1e3', () => expect(validateThreshold('1e3')).not.toBeNull());
  it('rejects scientific notation: 1E3', () => expect(validateThreshold('1E3')).not.toBeNull());
  it('rejects leading dot: .5', () => expect(validateThreshold('.5')).not.toBeNull());
  it('rejects negative leading dot: -.5', () => expect(validateThreshold('-.5')).not.toBeNull());
  it('rejects leading plus: +5', () => expect(validateThreshold('+5')).not.toBeNull());
  it('rejects alphabetic', () => expect(validateThreshold('abc')).not.toBeNull());
  it('rejects multiple dots: 1.2.3', () => expect(validateThreshold('1.2.3')).not.toBeNull());
});

describe('THRESHOLD_RE', () => {
  it('matches integer', () => expect(THRESHOLD_RE.test('42')).toBe(true));
  it('matches negative integer', () => expect(THRESHOLD_RE.test('-7')).toBe(true));
  it('matches decimal', () => expect(THRESHOLD_RE.test('3.14')).toBe(true));
  it('rejects .5', () => expect(THRESHOLD_RE.test('.5')).toBe(false));
  it('rejects +5', () => expect(THRESHOLD_RE.test('+5')).toBe(false));
  it('rejects 1e3', () => expect(THRESHOLD_RE.test('1e3')).toBe(false));
});

describe('validateMinInterval', () => {
  it('accepts 1000', () => expect(validateMinInterval('1000')).toBeNull());
  it('accepts 1', () => expect(validateMinInterval('1')).toBeNull());
  it('rejects empty', () => expect(validateMinInterval('')).not.toBeNull());
  it('accepts zero (D5 range starts at 0)', () => expect(validateMinInterval('0')).toBeNull());
  it('accepts 4294967295', () => expect(validateMinInterval('4294967295')).toBeNull());
  it('rejects 4294967296', () => expect(validateMinInterval('4294967296')).not.toBeNull());
  it('rejects negative', () => expect(validateMinInterval('-100')).not.toBeNull());
  it('rejects float', () => expect(validateMinInterval('1.5')).not.toBeNull());
  it('rejects alphabetic', () => expect(validateMinInterval('abc')).not.toBeNull());
});

describe('SIMPLE_COND_RE', () => {
  it('matches signal(7) > 0', () => {
    const m = SIMPLE_COND_RE.exec('signal(7) > 0');
    expect(m).not.toBeNull();
    expect(m![1]).toBe('7');
    expect(m![2]).toBe('>');
    expect(m![3]).toBe('0');
  });

  it('matches signal(7) >= -12.5', () => {
    const m = SIMPLE_COND_RE.exec('signal(7) >= -12.5');
    expect(m).not.toBeNull();
    expect(m![3]).toBe('-12.5');
  });

  it('matches signal( 7 ) == 100 (spaces inside parens)', () => {
    expect(SIMPLE_COND_RE.test('signal( 7 ) == 100')).toBe(true);
  });

  it('matches all six operators', () => {
    for (const op of ['>', '>=', '<', '<=', '==', '!=']) {
      expect(SIMPLE_COND_RE.test(`signal(1) ${op} 0`), `op=${op}`).toBe(true);
    }
  });

  it('rejects compound condition', () => {
    expect(SIMPLE_COND_RE.test('signal(7) > 0 && signal(8) < 100')).toBe(false);
  });

  it('rejects unsupported operators', () => {
    expect(SIMPLE_COND_RE.test('signal(7) => 0')).toBe(false);
    expect(SIMPLE_COND_RE.test('signal(7) =! 0')).toBe(false);
  });

  it('rejects scientific-notation value: 1e3', () => {
    expect(SIMPLE_COND_RE.test('signal(7) > 1e3')).toBe(false);
  });

  it('rejects leading-dot value: .5', () => {
    expect(SIMPLE_COND_RE.test('signal(7) > .5')).toBe(false);
  });

  it('rejects leading-plus value: +5', () => {
    expect(SIMPLE_COND_RE.test('signal(7) > +5')).toBe(false);
  });

  it('rejects trailing junk', () => {
    expect(SIMPLE_COND_RE.test('signal(7) > 0 junk')).toBe(false);
  });
});

describe('conditionNotCollectedError', () => {
  it('null when the condition signal is collected', () => expect(conditionNotCollectedError('7', ['7', '8'])).toBeNull());
  it('error when it is not', () => expect(conditionNotCollectedError('7', ['8'])).toMatch(/signals to collect/));
  it('null when there is no condition signal', () => expect(conditionNotCollectedError(undefined, ['8'])).toBeNull());
});

describe('wizardSubmitError', () => {
  const base = {
    schemeType: 'CONDITION_BASED', isSafetyCampaign: false, threshold: '10', minInterval: '1000',
    conditionSignalId: '7', signals: ['7'], decoderManifest: 'meridian-azimuth-v1',
  };
  it('null for a complete condition campaign', () => expect(wizardSubmitError(base)).toBeNull());
  it('refuses an empty threshold on the manual path', () =>
    expect(wizardSubmitError({ ...base, threshold: '' })).toMatch(/threshold/i));
  it('skips the threshold on the safety path (input disabled)', () =>
    expect(wizardSubmitError({ ...base, isSafetyCampaign: true, eventRef: 'harsh-braking', threshold: '' })).toBeNull());
  it('refuses an empty interval on the safety path too', () =>
    expect(wizardSubmitError({ ...base, isSafetyCampaign: true, eventRef: 'harsh-braking', minInterval: '' }))
      .toMatch(/interval/i));
  it('refuses the safety path with no event chosen', () =>
    expect(wizardSubmitError({ ...base, isSafetyCampaign: true })).toBe('Choose the safety event'));
  it('refuses an uncollected condition signal', () =>
    expect(wizardSubmitError({ ...base, signals: ['8'] })).toMatch(/signals to collect/));
  it('refuses a condition with no signal chosen', () =>
    expect(wizardSubmitError({ ...base, conditionSignalId: undefined })).toMatch(/condition's signal/));
  it('refuses a missing manifest', () =>
    expect(wizardSubmitError({ ...base, decoderManifest: undefined })).toMatch(/decoder manifest/));
  it('time-based ignores condition fields', () =>
    expect(wizardSubmitError({ ...base, schemeType: 'TIME_BASED', threshold: '', minInterval: '' })).toBeNull());
});
