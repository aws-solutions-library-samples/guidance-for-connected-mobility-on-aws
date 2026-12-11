// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * schemeToForm.test.ts — unit tests for schemeToForm.ts (spec 2026-12-02 §D5 T8.1).
 *
 * Mutations caught:
 *   test_eventCapture_ms_to_seconds  — Mutant: carry ms instead of seconds → fails
 *   test_eventCapture_spooling_flag  — Mutant: always set storeWhileOffline=true → fails
 *   test_eventCapture_compress_flag  — Mutant: always set compress=true → fails
 *   test_snf_partition_fields        — Mutant: use wrong field for id/size/ttl → fails
 *   test_snf_signal_partition_map    — Mutant: map to partition index instead of key → fails
 *   test_snf_upload_tree_builder     — Mutant: ignore upload tree, always expression mode → fails
 *   test_snf_empty_returns_disabled  — Mutant: return enabled:true with empty partitions → fails
 */

import { describe, it, expect } from 'vitest';
import { eventCaptureFromScheme, snfFromScheme } from '../schemeToForm';
import type { EventCaptureValue } from '../eventCaptureFields';

// ---------------------------------------------------------------------------
// test_eventCapture_ms_to_seconds
// Mutant: carry postTriggerCollectionDuration as ms (e.g. 5000) instead of seconds (5) → fails
// ---------------------------------------------------------------------------

describe('test_eventCapture_ms_to_seconds', () => {
  it('converts postTriggerCollectionDuration from ms to seconds text', () => {
    const result = eventCaptureFromScheme({
      type: 'CONDITION_BASED',
      conditionExpression: 'signal(1) > 0',
      postTriggerCollectionDuration: 5000, // 5 s in ms
    });
    expect(result.postTriggerSeconds).toBe('5');
  });

  it('zero postTriggerCollectionDuration → empty string', () => {
    const result = eventCaptureFromScheme({
      postTriggerCollectionDuration: 0,
    });
    expect(result.postTriggerSeconds).toBe('');
  });

  it('missing postTriggerCollectionDuration → empty string', () => {
    const result = eventCaptureFromScheme({ type: 'TIME_BASED' });
    expect(result.postTriggerSeconds).toBe('');
  });
});

// ---------------------------------------------------------------------------
// test_eventCapture_spooling_flag
// Mutant: always set storeWhileOffline=true → fails (default scheme has no spoolingMode)
// ---------------------------------------------------------------------------

describe('test_eventCapture_spooling_flag', () => {
  it('spoolingMode === TO_DISK → storeWhileOffline true', () => {
    const result = eventCaptureFromScheme({ spoolingMode: 'TO_DISK' });
    expect(result.storeWhileOffline).toBe(true);
  });

  it('no spoolingMode → storeWhileOffline false', () => {
    const result = eventCaptureFromScheme({});
    expect(result.storeWhileOffline).toBe(false);
  });

  it('spoolingMode === OFF → storeWhileOffline false', () => {
    const result = eventCaptureFromScheme({ spoolingMode: 'OFF' });
    expect(result.storeWhileOffline).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// test_eventCapture_compress_flag
// Mutant: always set compress=true → fails (default scheme has no compression)
// ---------------------------------------------------------------------------

describe('test_eventCapture_compress_flag', () => {
  it('compression === SNAPPY → compress true', () => {
    const result = eventCaptureFromScheme({ compression: 'SNAPPY' });
    expect(result.compress).toBe(true);
  });

  it('no compression → compress false', () => {
    const result = eventCaptureFromScheme({});
    expect(result.compress).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// test_eventCapture_pretrigger_always_disabled
// ---------------------------------------------------------------------------

describe('test_eventCapture_pretrigger_always_disabled', () => {
  it('pre-trigger is always disabled (values cannot be reverse-derived)', () => {
    const result = eventCaptureFromScheme({
      postTriggerCollectionDuration: 3000,
      signalOptions: { '7': { maxSampleCount: 50, minimumSamplingIntervalMs: 100 } },
    });
    expect(result.preTrigger.enabled).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// test_snf_empty_returns_disabled
// Mutant: return { enabled: true, partitions: [] } → fails
// ---------------------------------------------------------------------------

describe('test_snf_empty_returns_disabled', () => {
  it('no dataPartitions → enabled false', () => {
    const result = snfFromScheme({ type: 'TIME_BASED' });
    expect(result.enabled).toBe(false);
    expect(result.partitions).toHaveLength(0);
  });

  it('empty dataPartitions array → enabled false', () => {
    const result = snfFromScheme({ dataPartitions: [] });
    expect(result.enabled).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// test_snf_partition_fields
// Mutant: use wrong field names (e.g. p.name instead of p.id) → fails
// ---------------------------------------------------------------------------

const STORED_SCHEME_WITH_SNF = {
  type: 'CONDITION_BASED',
  conditionExpression: 'signal(1) > 0',
  dataPartitions: [
    {
      id: 'rawData',
      storageOptions: {
        storageLocation: 'rawDataLocation',
        maximumSize: { unit: 'MB', value: 50 },
        minimumTimeToLive: { unit: 'DAYS', value: 14 },
      },
      uploadOptions: { expression: 'signal(1) > 10' },
    },
    {
      id: 'filteredData',
      storageOptions: {
        storageLocation: 'filteredDataLocation',
        maximumSize: { unit: 'GB', value: 2 },
        minimumTimeToLive: { unit: 'WEEKS', value: 4 },
      },
      uploadOptions: { expression: 'signal(2) < 5' },
    },
  ],
  signalOptions: {
    '7': { dataPartitionId: 'filteredData', maxSampleCount: 1 },
    '8': { dataPartitionId: 'rawData' },
    '9': { maxSampleCount: 5 }, // no dataPartitionId → first partition (default)
  },
};

describe('test_snf_partition_fields', () => {
  it('maps stored partition fields to PartitionDraft correctly', () => {
    const result = snfFromScheme(STORED_SCHEME_WITH_SNF);

    expect(result.enabled).toBe(true);
    expect(result.partitions).toHaveLength(2);

    const p0 = result.partitions[0];
    expect(p0.id).toBe('rawData');
    expect(p0.storageLocation).toBe('rawDataLocation');
    expect(p0.sizeValue).toBe('50');
    expect(p0.sizeUnit).toBe('MB');
    expect(p0.ttlValue).toBe('14');
    expect(p0.ttlUnit).toBe('DAYS');

    const p1 = result.partitions[1];
    expect(p1.id).toBe('filteredData');
    expect(p1.storageLocation).toBe('filteredDataLocation');
    expect(p1.sizeValue).toBe('2');
    expect(p1.sizeUnit).toBe('GB');
    expect(p1.ttlValue).toBe('4');
    expect(p1.ttlUnit).toBe('WEEKS');
  });

  it('each PartitionDraft gets a fresh unique key', () => {
    const result = snfFromScheme(STORED_SCHEME_WITH_SNF);
    expect(result.partitions[0].key).not.toBe(result.partitions[1].key);
    expect(result.partitions[0].key.length).toBeGreaterThan(0);
  });

  it('upload expression carried in expression mode (no uploadTree supplied)', () => {
    const result = snfFromScheme(STORED_SCHEME_WITH_SNF);
    expect(result.partitions[0].uploadMode).toBe('expression');
    expect(result.partitions[0].uploadExpression).toBe('signal(1) > 10');
    expect(result.partitions[1].uploadMode).toBe('expression');
    expect(result.partitions[1].uploadExpression).toBe('signal(2) < 5');
  });
});

// ---------------------------------------------------------------------------
// test_snf_signal_partition_map
// Mutant: map to partition index (e.g. '1') instead of partition key → fails
// ---------------------------------------------------------------------------

describe('test_snf_signal_partition_map', () => {
  it('signalPartition maps signal IDs to partition keys (not partition IDs)', () => {
    const result = snfFromScheme(STORED_SCHEME_WITH_SNF);
    const p0key = result.partitions[0].key; // 'rawData' partition
    const p1key = result.partitions[1].key; // 'filteredData' partition

    // signal '7' has dataPartitionId 'filteredData' → mapped to p1.key
    expect(result.signalPartition['7']).toBe(p1key);

    // signal '8' has dataPartitionId 'rawData' → mapped to p0.key
    expect(result.signalPartition['8']).toBe(p0key);

    // signal '9' has no dataPartitionId → not in signalPartition (default = first)
    expect(result.signalPartition['9']).toBeUndefined();
  });

  it('a dataPartitionId that does not match any partition is silently dropped', () => {
    const result = snfFromScheme({
      dataPartitions: [
        {
          id: 'p1',
          storageOptions: {
            storageLocation: 'p1loc',
            maximumSize: { unit: 'MB', value: 10 },
            minimumTimeToLive: { unit: 'DAYS', value: 7 },
          },
          uploadOptions: { expression: 'signal(1) > 0' },
        },
      ],
      signalOptions: { '5': { dataPartitionId: 'nonexistent' } },
    });
    expect(result.signalPartition['5']).toBeUndefined();
  });
});

// ---------------------------------------------------------------------------
// test_snf_upload_tree_builder
// Mutant: ignore uploadTree, always use expression mode → fails
// ---------------------------------------------------------------------------

describe('test_snf_upload_tree_builder', () => {
  it('when uploadTree fits a builder shape, partition opens in builder mode', () => {
    const uploadTree = {
      cmp: '>',
      left: { signal: 1 },
      right: { const: 10 },
    };
    const cs = {
      dataPartitions: [
        {
          id: 'p1',
          storageOptions: {
            storageLocation: 'p1',
            maximumSize: { unit: 'MB', value: 10 },
            minimumTimeToLive: { unit: 'DAYS', value: 7 },
          },
          uploadOptions: { expression: 'signal(1) > 10' },
        },
      ],
    };
    const result = snfFromScheme(cs, [uploadTree]);

    expect(result.partitions[0].uploadMode).toBe('builder');
    expect(result.partitions[0].uploadBuilder.rows).toHaveLength(1);
  });

  it('when uploadTree is unknown shape, partition stays in expression mode', () => {
    const uploadTree = { unknown_node: 'something' };
    const cs = {
      dataPartitions: [
        {
          id: 'p1',
          storageOptions: {
            storageLocation: 'p1',
            maximumSize: { unit: 'MB', value: 10 },
            minimumTimeToLive: { unit: 'DAYS', value: 7 },
          },
          uploadOptions: { expression: 'custom_fn(signal(1))' },
        },
      ],
    };
    const result = snfFromScheme(cs, [uploadTree]);

    expect(result.partitions[0].uploadMode).toBe('expression');
    expect(result.partitions[0].uploadExpression).toBe('custom_fn(signal(1))');
  });

  it('when no uploadTrees supplied, partition stays in expression mode', () => {
    const cs = {
      dataPartitions: [
        {
          id: 'p1',
          storageOptions: {
            storageLocation: 'p1',
            maximumSize: { unit: 'MB', value: 10 },
            minimumTimeToLive: { unit: 'DAYS', value: 7 },
          },
          uploadOptions: { expression: 'signal(3) > 0' },
        },
      ],
    };
    const result = snfFromScheme(cs); // no uploadTrees

    expect(result.partitions[0].uploadMode).toBe('expression');
    expect(result.partitions[0].uploadExpression).toBe('signal(3) > 0');
  });
});
