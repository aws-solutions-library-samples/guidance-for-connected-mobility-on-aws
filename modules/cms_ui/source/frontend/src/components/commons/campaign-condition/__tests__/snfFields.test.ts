// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * snfFields.test.ts — unit tests for snfFields.ts
 * (spec 2026-12-02 §D11, T7.2a-2).
 *
 * Mutations caught:
 *   test_disabled_section_adds_no_keys  — Mutant: write `dataPartitions: []` when disabled → fails
 *   test_store_only_partition_refused   — Mutant: drop the upload check → fails
 *   test_first_partition_is_default     — Mutant: write every signal's partition index instead of its id → fails
 *   test_size_cap_bytes                 — Mutant: MB = 10^6 → fails (101 × 10^6 ≠ 101 × 2^20)
 *   test_partition_order_kept           — partition order preserved in FleetWise output
 *   test_ids_unique                     — duplicate id refused
 */

import { describe, it, expect } from 'vitest';
import {
  defaultSnf,
  newPartition,
  uploadExpressionOf,
  snfSchemeFields,
  snfError,
  type PartitionDraft,
  type SnfValue,
} from '../snfFields';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function partitionWith(overrides: Partial<PartitionDraft>): PartitionDraft {
  return {
    ...newPartition(0),
    // give a valid non-empty upload builder expression by default
    uploadMode: 'expression',
    uploadExpression: 'signal(1) > 0',
    ...overrides,
  };
}

function snfWith(partitions: PartitionDraft[], extra?: Partial<SnfValue>): SnfValue {
  return { enabled: true, partitions, signalPartition: {}, ...extra };
}

// ---------------------------------------------------------------------------
// test_disabled_section_adds_no_keys
// Mutant: write `dataPartitions: []` when disabled → test fails (key present)
// ---------------------------------------------------------------------------

describe('test_disabled_section_adds_no_keys', () => {
  it('defaultSnf() with no signals returns {}', () => {
    const result = snfSchemeFields(defaultSnf(), [7]);
    expect(result).toEqual({});
    // Mutation guard: the key must be absent, not set to []
    expect('dataPartitions' in result).toBe(false);
  });

  it('disabled SnfValue always returns {}', () => {
    const v: SnfValue = {
      enabled: false,
      partitions: [partitionWith({})],
      signalPartition: {},
    };
    const result = snfSchemeFields(v, [1, 2, 3]);
    expect(result).toEqual({});
    expect('dataPartitions' in result).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// test_store_only_partition_refused
// Mutant: drop the upload expression check → snfError returns null instead of an error
// ---------------------------------------------------------------------------

describe('test_store_only_partition_refused', () => {
  it('empty upload expression → error', () => {
    const p = partitionWith({ uploadMode: 'expression', uploadExpression: '' });
    const v = snfWith([p]);
    const err = snfError(v, 100 * 2 ** 20);
    expect(err).not.toBeNull();
    expect(err!).toMatch(/Store and forward/);
    // Mutation guard: the error must specifically mention upload
    expect(err!.toLowerCase()).toMatch(/upload/);
  });

  it('whitespace-only upload expression → error', () => {
    const p = partitionWith({ uploadMode: 'expression', uploadExpression: '   ' });
    const v = snfWith([p]);
    const err = snfError(v, 100 * 2 ** 20);
    expect(err).not.toBeNull();
  });

  it('non-empty upload expression → no upload error', () => {
    const p = partitionWith({ uploadMode: 'expression', uploadExpression: 'signal(5) > 0' });
    const v = snfWith([p]);
    const err = snfError(v, 100 * 2 ** 20);
    expect(err).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// test_first_partition_is_default
// Mutant: write every signal's partition index (0, 1) instead of its id → fails
// (the signal on partition[1] would write {dataPartitionId: 1} instead of {dataPartitionId: 'p2'})
// ---------------------------------------------------------------------------

describe('test_first_partition_is_default', () => {
  // Create partitions with known IDs; each call to newPartition generates a fresh key.
  const p1 = partitionWith({ id: 'p1', storageLocation: 'loc1' });
  const p2 = partitionWith({ id: 'p2', storageLocation: 'loc2' });

  it('signal on first partition writes no dataPartitionId', () => {
    // signalPartition maps signal ID → partition KEY (W8)
    const v = snfWith([p1, p2], { signalPartition: { '5': p1.key } });
    const result = snfSchemeFields(v, [5]);
    // signal 5 is on p1 (first) → no signalOptions key
    expect('signalOptions' in result).toBe(false);
  });

  it('signal on second partition writes {dataPartitionId: p2}', () => {
    const v = snfWith([p1, p2], { signalPartition: { '7': p2.key } });
    const result = snfSchemeFields(v, [7]);
    expect(result.signalOptions).toEqual({ '7': { dataPartitionId: 'p2' } });
    // Mutation guard: the value is the string id, not a numeric index
    const opts = result.signalOptions as Record<string, { dataPartitionId: unknown }>;
    expect(opts['7'].dataPartitionId).toBe('p2');
    expect(typeof opts['7'].dataPartitionId).toBe('string');
  });

  it('mixed signals: first → omitted, second → written', () => {
    const v = snfWith([p1, p2], { signalPartition: { '3': p1.key, '7': p2.key } });
    const result = snfSchemeFields(v, [3, 7]);
    const opts = result.signalOptions as Record<string, { dataPartitionId: string }>;
    expect('3' in opts).toBe(false);   // first partition → omit
    expect(opts['7'].dataPartitionId).toBe('p2');
  });

  it('signal absent from signalPartition defaults to first partition → omitted', () => {
    const v = snfWith([p1, p2], { signalPartition: {} });
    const result = snfSchemeFields(v, [42]);
    expect('signalOptions' in result).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// test_size_cap_bytes
// Mutant: MB = 10^6 → 101 × 10^6 = 101_000_000 < 104_857_600, so the 101 MB
//   case would PASS the cap instead of failing → test fails (expected error, got null)
// ---------------------------------------------------------------------------

describe('test_size_cap_bytes', () => {
  const CAP = 100 * 2 ** 20; // 104_857_600 bytes (100 MiB)

  it('100 MB passes at cap 104857600', () => {
    const p = partitionWith({ sizeValue: '100', sizeUnit: 'MB' });
    const v = snfWith([p]);
    expect(snfError(v, CAP)).toBeNull();
  });

  it('101 MB fails at cap 104857600', () => {
    const p = partitionWith({ sizeValue: '101', sizeUnit: 'MB' });
    const v = snfWith([p]);
    const err = snfError(v, CAP);
    expect(err).not.toBeNull();
    // Mutation guard: 101 × 10^6 = 101_000_000 < 104_857_600 would not trigger the error
    // but 101 × 2^20 = 105_906_176 > 104_857_600 does. So MB must = 2^20.
    expect(err!).toMatch(/Store and forward/);
  });

  it('1 GB fails at cap 104857600 (1 GiB = 1073741824 > cap)', () => {
    const p = partitionWith({ sizeValue: '1', sizeUnit: 'GB' });
    const v = snfWith([p]);
    const err = snfError(v, CAP);
    expect(err).not.toBeNull();
  });
});

// ---------------------------------------------------------------------------
// test_partition_order_kept
// ---------------------------------------------------------------------------

describe('test_partition_order_kept', () => {
  it('dataPartitions are emitted in list order', () => {
    const pa = partitionWith({ id: 'alpha', storageLocation: 'alpha' });
    const pb = partitionWith({ id: 'beta', storageLocation: 'beta' });
    const v = snfWith([pa, pb]);
    const result = snfSchemeFields(v, []);
    const dp = result.dataPartitions as Array<{ id: string }>;
    expect(dp).toHaveLength(2);
    expect(dp[0].id).toBe('alpha');
    expect(dp[1].id).toBe('beta');
  });
});

// ---------------------------------------------------------------------------
// test_ids_unique
// ---------------------------------------------------------------------------

describe('test_ids_unique', () => {
  it('duplicate partition id → error', () => {
    const p1 = partitionWith({ id: 'dup', storageLocation: 'loc1' });
    const p2 = partitionWith({ id: 'dup', storageLocation: 'loc2' });
    const v = snfWith([p1, p2]);
    const err = snfError(v, 100 * 2 ** 20);
    expect(err).not.toBeNull();
    expect(err!).toMatch(/not unique/);
  });

  it('unique ids → no error', () => {
    const p1 = partitionWith({ id: 'a1', storageLocation: 'loc1' });
    const p2 = partitionWith({ id: 'a2', storageLocation: 'loc2' });
    const v = snfWith([p1, p2]);
    expect(snfError(v, 100 * 2 ** 20)).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Extra coverage: FleetWise field shapes
// ---------------------------------------------------------------------------

describe('snfSchemeFields — FleetWise shape', () => {
  it('emits maximumSize and minimumTimeToLive in FleetWise shape', () => {
    const p = partitionWith({
      id: 'critical',
      storageLocation: 'critical_data',
      sizeValue: '10',
      sizeUnit: 'MB',
      ttlValue: '7',
      ttlUnit: 'DAYS',
      uploadMode: 'expression',
      uploadExpression: 'signal(66) < 1',
    });
    const v = snfWith([p]);
    const result = snfSchemeFields(v, [40]);
    const dp = (result.dataPartitions as any[])[0];
    expect(dp.id).toBe('critical');
    expect(dp.storageOptions.storageLocation).toBe('critical_data');
    expect(dp.storageOptions.maximumSize).toEqual({ unit: 'MB', value: 10 });
    expect(dp.storageOptions.minimumTimeToLive).toEqual({ unit: 'DAYS', value: 7 });
    expect(dp.uploadOptions.expression).toBe('signal(66) < 1');
  });
});

// ---------------------------------------------------------------------------
// Extra: snfError edge cases
// ---------------------------------------------------------------------------

describe('snfError — misc', () => {
  it('disabled → null always', () => {
    expect(snfError(defaultSnf(), 0)).toBeNull();
  });

  it('zero partitions → error', () => {
    const v: SnfValue = { enabled: true, partitions: [], signalPartition: {} };
    expect(snfError(v, 100 * 2 ** 20)).not.toBeNull();
  });

  it('invalid id pattern → error', () => {
    const p = partitionWith({ id: 'has spaces!' });
    expect(snfError(snfWith([p]), 100 * 2 ** 20)).not.toBeNull();
  });

  it('fractional size → error', () => {
    const p = partitionWith({ sizeValue: '1.5', sizeUnit: 'MB' });
    expect(snfError(snfWith([p]), 100 * 2 ** 20)).not.toBeNull();
  });

  it('fractional TTL → error', () => {
    const p = partitionWith({ ttlValue: '1.5' });
    expect(snfError(snfWith([p]), 100 * 2 ** 20)).not.toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Extra: uploadExpressionOf
// ---------------------------------------------------------------------------

describe('uploadExpressionOf', () => {
  it('expression mode returns the text', () => {
    const p = partitionWith({ uploadMode: 'expression', uploadExpression: 'signal(7) > 1' });
    expect(uploadExpressionOf(p)).toBe('signal(7) > 1');
  });

  it('builder mode builds the expression', () => {
    const p = newPartition(0); // mode: builder, one empty row signal(0) > 0
    const expr = uploadExpressionOf(p);
    expect(expr).toContain('signal(0)');
  });
});

// Architect fix on T7.2a-2: a builder upload condition needs a chosen signal on every row. Mutant "skip the builder
// row check in snfError" fails this test (the default row would emit signal(0) > 0, non-empty, and pass).
import { describe as describeArch, it as itArch, expect as expectArch } from 'vitest';
import { defaultSnf as defaultSnfArch, newPartition as newPartitionArch, snfError as snfErrorArch } from '../snfFields';
describeArch('snfError builder upload rows', () => {
  itArch('test_builder_upload_row_needs_signal', () => {
    const v = { ...defaultSnfArch(), enabled: true, partitions: [newPartitionArch(0)] };
    expectArch(snfErrorArch(v, 104857600)).toMatch(/^Store and forward: partition 1: upload row 1 needs a signal/);
    const withSignal = {
      ...v,
      partitions: [{ ...v.partitions[0], uploadBuilder: { mode: 'match_all' as const,
        rows: [{ kind: 'comparison' as const, signalId: 7, op: '>' as const, threshold: 1 }] } }],
    };
    expectArch(snfErrorArch(withSignal, 104857600)).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// W6 (adapted to keys): snfSchemeFields resolves partition key → current id
// W8: stable key means renaming through a colliding id does NOT merge signals
// Mutant "no drop": snfSchemeFields does NOT validate partition keys →
//   it writes { dataPartitionId: 'old-id' } for a stale key →
//   test expects undefined signalOptions → FAILS. ✓
// ---------------------------------------------------------------------------

describe('test_rename_rekeys_signal_options (W6, adapted to keys)', () => {
  it('after rename, snfSchemeFields resolves key to new id', () => {
    // Simulate: p2 was renamed from 'partition_2' to 'critical'.
    // signalPartition still maps to p2.key (unchanged by rename — W8 fix).
    const p1 = newPartition(0); // partition_1
    const p2 = { ...newPartition(1), id: 'critical', storageLocation: 'critical' };
    p1.uploadMode = 'expression'; p1.uploadExpression = 'signal(1) > 0';
    p2.uploadMode = 'expression'; p2.uploadExpression = 'signal(2) > 0';
    const snf: SnfValue = {
      enabled: true,
      partitions: [p1, p2],
      signalPartition: { '5': p2.key }, // key-based assignment, unchanged by rename
    };
    const result = snfSchemeFields(snf, [5]);
    const signalOptions = result.signalOptions as Record<string, { dataPartitionId: string }> | undefined;
    expect(signalOptions).toBeDefined();
    expect(signalOptions!['5'].dataPartitionId).toBe('critical');
  });

  it('stale key (removed partition) is dropped → signal goes to first partition', () => {
    const p1 = newPartition(0);
    const p2 = { ...newPartition(1), id: 'critical', storageLocation: 'critical' };
    p1.uploadMode = 'expression'; p1.uploadExpression = 'signal(1) > 0';
    p2.uploadMode = 'expression'; p2.uploadExpression = 'signal(2) > 0';
    const staleSnf: SnfValue = {
      enabled: true,
      partitions: [p1, p2],
      // Points at a key that belongs to no current partition (removed partition)
      signalPartition: { '5': 'pk-stale-removed' },
    };
    const result = snfSchemeFields(staleSnf, [5]);
    const signalOptions = result.signalOptions as Record<string, { dataPartitionId: string }> | undefined;
    // The stale key must be dropped — no signalOptions, signal 5 goes to first partition
    expect(signalOptions).toBeUndefined();
  });
});
