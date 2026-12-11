// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * eventCaptureFields.test.ts — unit tests for eventCaptureFields.ts
 * (spec 2026-12-02 §D4, T7.2a-1).
 *
 * Mutations caught:
 *   off-by-one sample period:   Math.ceil(...)+1 or Math.floor(...)  → test_pre_trigger_spec_example FAILS
 *   always write spoolingMode:  spoolingMode:'OFF' unconditionally    → test_untouched_section_adds_no_keys FAILS
 */

import { describe, it, expect } from 'vitest';
import {
  defaultEventCapture,
  preTriggerOptions,
  eventCaptureSchemeFields,
  eventCaptureError,
  mergeSignalOptions,
  type EventCaptureValue,
} from '../eventCaptureFields';

// ---------------------------------------------------------------------------
// test_pre_trigger_spec_example
// Mutant: Math.ceil(...) + 1  or  Math.floor(...)  → fails on maxSampleCount
// ---------------------------------------------------------------------------

describe('test_pre_trigger_spec_example', () => {
  it('(10, 5, 100) → postTriggerCollectionDuration:5000, maxSampleCount:150, minimumSamplingIntervalMs:100', () => {
    const result = preTriggerOptions(10, 5, 100);
    expect(result.postTriggerCollectionDuration).toBe(5000);
    expect(result.perSignal.maxSampleCount).toBe(150);
    expect(result.perSignal.minimumSamplingIntervalMs).toBe(100);
  });

  it('(1, 0, 300) → maxSampleCount:4 (ceil(1000/300)=ceil(3.33...)=4)', () => {
    // Mutant Math.floor(1000/300) = 3 → test fails; Math.ceil = 4 ✓
    const result = preTriggerOptions(1, 0, 300);
    expect(result.postTriggerCollectionDuration).toBe(0);
    expect(result.perSignal.maxSampleCount).toBe(4);
    expect(result.perSignal.minimumSamplingIntervalMs).toBe(300);
  });
});

// ---------------------------------------------------------------------------
// test_untouched_section_adds_no_keys
// Mutant: always write spoolingMode:'OFF' → result is not {} → test fails
// ---------------------------------------------------------------------------

describe('test_untouched_section_adds_no_keys', () => {
  it('defaultEventCapture() on CONDITION_BASED returns {}', () => {
    const result = eventCaptureSchemeFields(defaultEventCapture(), 'CONDITION_BASED', [7]);
    expect(result).toEqual({});
  });

  it('defaultEventCapture() on TIME_BASED also returns {}', () => {
    const result = eventCaptureSchemeFields(defaultEventCapture(), 'TIME_BASED', [7]);
    expect(result).toEqual({});
  });
});

// ---------------------------------------------------------------------------
// test_post_trigger_not_on_time_based
// ---------------------------------------------------------------------------

describe('test_post_trigger_not_on_time_based', () => {
  it('postTriggerSeconds is not emitted for TIME_BASED', () => {
    const v: EventCaptureValue = { ...defaultEventCapture(), postTriggerSeconds: '30' };
    const result = eventCaptureSchemeFields(v, 'TIME_BASED', []);
    expect(result).not.toHaveProperty('postTriggerCollectionDuration');
  });

  it('postTriggerSeconds is emitted (ms) for CONDITION_BASED', () => {
    const v: EventCaptureValue = { ...defaultEventCapture(), postTriggerSeconds: '30' };
    const result = eventCaptureSchemeFields(v, 'CONDITION_BASED', []);
    expect(result.postTriggerCollectionDuration).toBe(30000);
  });

  it('postTriggerSeconds of 0 is not emitted (default-equivalent)', () => {
    const v: EventCaptureValue = { ...defaultEventCapture(), postTriggerSeconds: '0' };
    const result = eventCaptureSchemeFields(v, 'CONDITION_BASED', []);
    expect(result).not.toHaveProperty('postTriggerCollectionDuration');
  });
});

// ---------------------------------------------------------------------------
// test_helper_writes_every_signal
// ---------------------------------------------------------------------------

describe('test_helper_writes_every_signal', () => {
  it('when helper is enabled, every signalId gets an entry in signalOptions', () => {
    const v: EventCaptureValue = {
      ...defaultEventCapture(),
      preTrigger: { enabled: true, beforeSeconds: '10', afterSeconds: '5', sampleEveryMs: '100' },
    };
    const result = eventCaptureSchemeFields(v, 'CONDITION_BASED', [1, 7]);
    expect(result).toHaveProperty('signalOptions');
    const opts = result.signalOptions as Record<string, unknown>;
    expect(opts).toHaveProperty('1');
    expect(opts).toHaveProperty('7');
    expect((opts['1'] as any).maxSampleCount).toBe(150);
    expect((opts['1'] as any).minimumSamplingIntervalMs).toBe(100);
    expect((opts['7'] as any).maxSampleCount).toBe(150);
    expect((opts['7'] as any).minimumSamplingIntervalMs).toBe(100);
  });

  it('helper enabled: postTriggerCollectionDuration uses afterSeconds (the helper value wins)', () => {
    const v: EventCaptureValue = {
      ...defaultEventCapture(),
      postTriggerSeconds: '99', // should be overridden by helper's afterSeconds
      preTrigger: { enabled: true, beforeSeconds: '10', afterSeconds: '5', sampleEveryMs: '100' },
    };
    const result = eventCaptureSchemeFields(v, 'CONDITION_BASED', [1]);
    expect(result.postTriggerCollectionDuration).toBe(5000); // afterS * 1000, not 99*1000
  });

  it('helper disabled: no signalOptions emitted', () => {
    const v: EventCaptureValue = { ...defaultEventCapture() };
    const result = eventCaptureSchemeFields(v, 'CONDITION_BASED', [1, 7]);
    expect(result).not.toHaveProperty('signalOptions');
  });

  it('storeWhileOffline=true emits spoolingMode TO_DISK', () => {
    const v: EventCaptureValue = { ...defaultEventCapture(), storeWhileOffline: true };
    const result = eventCaptureSchemeFields(v, 'CONDITION_BASED', []);
    expect(result.spoolingMode).toBe('TO_DISK');
  });

  it('compress=true emits compression SNAPPY', () => {
    const v: EventCaptureValue = { ...defaultEventCapture(), compress: true };
    const result = eventCaptureSchemeFields(v, 'CONDITION_BASED', []);
    expect(result.compression).toBe('SNAPPY');
  });
});

// ---------------------------------------------------------------------------
// test_errors
// ---------------------------------------------------------------------------

describe('test_errors', () => {
  it('valid defaults → null', () => {
    expect(eventCaptureError(defaultEventCapture(), 'CONDITION_BASED')).toBeNull();
  });

  it('post-trigger 601 → error', () => {
    const v = { ...defaultEventCapture(), postTriggerSeconds: '601' };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toMatch(/0–600/);
  });

  it('post-trigger 600 → valid', () => {
    const v = { ...defaultEventCapture(), postTriggerSeconds: '600' };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toBeNull();
  });

  it('post-trigger 0 → valid', () => {
    const v = { ...defaultEventCapture(), postTriggerSeconds: '0' };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toBeNull();
  });

  it('post-trigger 1.5 → valid (1500 ms is a legal stored value; fix for W-round)', () => {
    // Previously rejected as "non-integer". With the W-round fix, eventCaptureFromScheme
    // seeds 1500 ms as "1.5" so eventCaptureError must accept it.
    const v = { ...defaultEventCapture(), postTriggerSeconds: '1.5' };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toBeNull();
  });

  it('post-trigger 0.4 → valid (400 ms is a legal stored value; fix for W-round)', () => {
    const v = { ...defaultEventCapture(), postTriggerSeconds: '0.4' };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toBeNull();
  });

  it('post-trigger 1.123 → valid (1123 ms is a legal stored value)', () => {
    const v = { ...defaultEventCapture(), postTriggerSeconds: '1.123' };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toBeNull();
  });

  it('post-trigger 0.001 → valid (1 ms is a whole number of ms)', () => {
    // 0.001 s = 1 ms: Math.abs(0.001 * 1000 - Math.round(0.001 * 1000)) = 0 < 1e-6.
    const v = { ...defaultEventCapture(), postTriggerSeconds: '0.001' };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toBeNull();
  });

  it('post-trigger 1.0005 → error (1000.5 ms is not a whole number of ms)', () => {
    const v = { ...defaultEventCapture(), postTriggerSeconds: '1.0005' };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toMatch(/whole number/);
  });

  it('post-trigger -5 → error (negative)', () => {
    const v = { ...defaultEventCapture(), postTriggerSeconds: '-5' };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toMatch(/whole number/);
  });

  it('post-trigger error not triggered for TIME_BASED', () => {
    const v = { ...defaultEventCapture(), postTriggerSeconds: '999' };
    expect(eventCaptureError(v, 'TIME_BASED')).toBeNull();
  });

  it('helper enabled with missing beforeSeconds → error', () => {
    const v: EventCaptureValue = {
      ...defaultEventCapture(),
      preTrigger: { enabled: true, beforeSeconds: '', afterSeconds: '5', sampleEveryMs: '100' },
    };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toMatch(/before/i);
  });

  it('helper enabled with zero afterSeconds → error', () => {
    const v: EventCaptureValue = {
      ...defaultEventCapture(),
      preTrigger: { enabled: true, beforeSeconds: '10', afterSeconds: '0', sampleEveryMs: '100' },
    };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toMatch(/after/i);
  });

  it('helper enabled with sampleEveryMs < 1 → error', () => {
    const v: EventCaptureValue = {
      ...defaultEventCapture(),
      preTrigger: { enabled: true, beforeSeconds: '10', afterSeconds: '5', sampleEveryMs: '0' },
    };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toMatch(/sample/i);
  });

  it('helper enabled with non-integer sampleEveryMs → error', () => {
    const v: EventCaptureValue = {
      ...defaultEventCapture(),
      preTrigger: { enabled: true, beforeSeconds: '10', afterSeconds: '5', sampleEveryMs: '0.5' },
    };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toMatch(/whole number/);
  });

  it('helper enabled with valid values → null', () => {
    const v: EventCaptureValue = {
      ...defaultEventCapture(),
      preTrigger: { enabled: true, beforeSeconds: '10', afterSeconds: '5', sampleEveryMs: '100' },
    };
    expect(eventCaptureError(v, 'CONDITION_BASED')).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// mergeSignalOptions
// ---------------------------------------------------------------------------

describe('mergeSignalOptions', () => {
  it('merges keys from both maps', () => {
    const a = { '1': { maxSampleCount: 10, minimumSamplingIntervalMs: 100 } };
    const b = { '2': { maxSampleCount: 20, minimumSamplingIntervalMs: 200 } };
    const result = mergeSignalOptions(
      a as Record<string, Record<string, unknown>>,
      b as Record<string, Record<string, unknown>>,
    );
    expect(result['1']).toEqual({ maxSampleCount: 10, minimumSamplingIntervalMs: 100 });
    expect(result['2']).toEqual({ maxSampleCount: 20, minimumSamplingIntervalMs: 200 });
  });

  it('b values overwrite a values for the same key (shallow merge)', () => {
    const a = { '1': { maxSampleCount: 10, minimumSamplingIntervalMs: 100 } };
    const b = { '1': { dataPartitionId: 'partA' } };
    const result = mergeSignalOptions(
      a as Record<string, Record<string, unknown>>,
      b as Record<string, Record<string, unknown>>,
    );
    expect(result['1']).toEqual({ maxSampleCount: 10, minimumSamplingIntervalMs: 100, dataPartitionId: 'partA' });
  });
});
