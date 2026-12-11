// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Unit tests for campaignOptionsText.ts (spec 2026-12-02 T7.2b).
//
// Mutations caught (each mutant listed with its killing test):
//   drop-g-flag: drop `/g` from replaceSignalTokens regex → test_replaces_every_signal_token FAILS
//   absent-say-nothing: return a line even when option is absent → test_options_absent_say_nothing FAILS
//   partitions-no-warnings: omit the two fixed warning lines → test_partitions_lines_and_warnings FAILS

import { describe, it, expect } from 'vitest';
import {
  replaceSignalTokens,
  schemeSummary,
  optionsText,
  partitionsText,
} from '../campaignOptionsText';

const NAMES: Record<number, string> = {
  1: 'VehicleSpeed',
  2: 'EngineTemp',
  66: 'BatteryVoltage',
};

// ---------------------------------------------------------------------------
// replaceSignalTokens
// ---------------------------------------------------------------------------

describe('test_replaces_every_signal_token', () => {
  it('replaces every occurrence (not just the first)', () => {
    const expr = 'signal(1) > 5 AND signal (2) < 3 OR signal( 1 ) == 0';
    const result = replaceSignalTokens(expr, NAMES);
    // All three signal() tokens should be replaced — including the second signal(1)
    expect(result).toBe('VehicleSpeed (1) > 5 AND EngineTemp (2) < 3 OR VehicleSpeed (1) == 0');
    // Confirm three substitutions happened (no raw signal() left)
    expect(result).not.toMatch(/signal\s*\(/);
  });

  it('handles whitespace variants inside parentheses', () => {
    // signal (2) with space before ( and signal( 1 ) with spaces inside
    const expr = 'signal (2) > 0 AND signal( 1 ) < 10';
    const result = replaceSignalTokens(expr, NAMES);
    expect(result).toBe('EngineTemp (2) > 0 AND VehicleSpeed (1) < 10');
  });
});

describe('test_unknown_id_left_as_written', () => {
  it('leaves unknown signal IDs unchanged', () => {
    const expr = 'signal(999) > 0';
    const result = replaceSignalTokens(expr, NAMES);
    expect(result).toBe('signal(999) > 0');
  });

  it('replaces known and leaves unknown in the same expression', () => {
    const expr = 'signal(1) > 0 AND signal(999) < 5';
    const result = replaceSignalTokens(expr, NAMES);
    expect(result).toBe('VehicleSpeed (1) > 0 AND signal(999) < 5');
  });
});

// ---------------------------------------------------------------------------
// schemeSummary
// ---------------------------------------------------------------------------

describe('schemeSummary', () => {
  it('TIME_BASED returns "Every Ns"', () => {
    expect(schemeSummary({ type: 'TIME_BASED', periodMs: 10000 }, {})).toBe('Every 10s');
  });

  it('CONDITION_BASED substitutes all signal tokens', () => {
    const expr = 'signal(1) > 5 AND signal(2) < 100';
    const result = schemeSummary({ type: 'CONDITION_BASED', conditionExpression: expr }, NAMES);
    expect(result).toBe('VehicleSpeed (1) > 5 AND EngineTemp (2) < 100');
  });

  it('CONDITION_BASED with empty expression returns "Condition"', () => {
    expect(schemeSummary({ type: 'CONDITION_BASED', conditionExpression: '' }, {})).toBe('Condition');
  });

  it('unknown type returns the type string', () => {
    expect(schemeSummary({ type: 'SOME_OTHER' }, {})).toBe('SOME_OTHER');
  });
});

// ---------------------------------------------------------------------------
// optionsText — absent options produce no entry
// ---------------------------------------------------------------------------

describe('test_options_absent_say_nothing', () => {
  it('empty collectionScheme produces no lines', () => {
    expect(optionsText({}, NAMES)).toEqual([]);
  });

  it('only postTriggerCollectionDuration present produces one line', () => {
    const lines = optionsText({ postTriggerCollectionDuration: 5000 }, NAMES);
    expect(lines).toHaveLength(1);
    expect(lines[0]).toContain('5 s after the trigger');
  });

  // Suggestion: postTriggerCollectionDuration:0 is the default value and must say nothing
  // (D4: "0 as the default, skip it, matching absent says nothing").
  // Mutant "!= null without > 0": the condition `postTriggerCollectionDuration != null`
  // alone passes for 0, producing a line — this assertion catches it.
  it('postTriggerCollectionDuration:0 produces no line', () => {
    expect(optionsText({ postTriggerCollectionDuration: 0 }, NAMES)).toEqual([]);
  });

  it('only spoolingMode:OFF produces no lines (default)', () => {
    expect(optionsText({ spoolingMode: 'OFF' }, NAMES)).toEqual([]);
  });

  it('only compression:OFF produces no lines (default)', () => {
    expect(optionsText({ compression: 'OFF' }, NAMES)).toEqual([]);
  });
});

describe('test_options_each_field', () => {
  it('spoolingMode TO_DISK appears', () => {
    const lines = optionsText({ spoolingMode: 'TO_DISK' }, NAMES);
    expect(lines).toHaveLength(1);
    expect(lines[0]).toBe('Stores data on the car while offline');
  });

  it('compression SNAPPY appears', () => {
    const lines = optionsText({ compression: 'SNAPPY' }, NAMES);
    expect(lines).toHaveLength(1);
    expect(lines[0]).toBe('Compresses uploads (Snappy)');
  });

  it('signalOptions entry with all three fields', () => {
    const lines = optionsText({
      signalOptions: {
        '1': { maxSampleCount: 50, minimumSamplingIntervalMs: 200, dataPartitionId: 'critical' },
      },
    }, NAMES);
    expect(lines).toHaveLength(1);
    expect(lines[0]).toBe('VehicleSpeed (1): up to 50 samples per upload, at most one every 200 ms, partition critical');
  });

  it('signalOptions entry with only maxSampleCount', () => {
    const lines = optionsText({
      signalOptions: { '2': { maxSampleCount: 10 } },
    }, NAMES);
    expect(lines).toHaveLength(1);
    expect(lines[0]).toBe('EngineTemp (2): up to 10 samples per upload');
  });

  it('signalOptions entry with unknown signal ID falls back to signal(N)', () => {
    const lines = optionsText({
      signalOptions: { '999': { maxSampleCount: 1 } },
    }, NAMES);
    expect(lines).toHaveLength(1);
    expect(lines[0]).toContain('signal(999)');
  });

  it('all fields together produce lines in order', () => {
    const lines = optionsText({
      postTriggerCollectionDuration: 3000,
      spoolingMode: 'TO_DISK',
      compression: 'SNAPPY',
      signalOptions: {
        '1': { maxSampleCount: 5, minimumSamplingIntervalMs: 100, dataPartitionId: 'p1' },
      },
    }, NAMES);
    expect(lines).toHaveLength(4);
    expect(lines[0]).toContain('3 s after the trigger');
    expect(lines[1]).toBe('Stores data on the car while offline');
    expect(lines[2]).toBe('Compresses uploads (Snappy)');
    expect(lines[3]).toContain('VehicleSpeed (1)');
  });
});

// ---------------------------------------------------------------------------
// partitionsText — per-partition lines AND both fixed warning lines
// ---------------------------------------------------------------------------

describe('test_partitions_lines_and_warnings', () => {
  const partition = {
    id: 'critical',
    storageOptions: {
      storageLocation: 'critical_data',
      maximumSize: { value: 10, unit: 'MB' },
      minimumTimeToLive: { value: 7, unit: 'DAYS' },
    },
    uploadOptions: { expression: 'signal(66) < 1' },
  };

  it('returns empty array when no dataPartitions', () => {
    expect(partitionsText({}, NAMES)).toEqual([]);
    expect(partitionsText({ dataPartitions: [] }, NAMES)).toEqual([]);
  });

  it('produces the correct per-partition line with signal substitution', () => {
    const lines = partitionsText({ dataPartitions: [partition] }, NAMES);
    expect(lines[0]).toBe(
      'Partition critical: up to 10 MB in folder critical_data, kept at least 7 days; uploads when BatteryVoltage (66) < 1',
    );
  });

  it('always includes both fixed warning lines when partitions exist', () => {
    const lines = partitionsText({ dataPartitions: [partition] }, NAMES);
    // Should have 1 partition line + 2 fixed warning lines = 3 total
    expect(lines).toHaveLength(3);
    expect(lines[1]).toBe(
      'Uploads nothing live: data is stored on the car and sent only when a partition\'s upload condition is true.',
    );
    expect(lines[2]).toBe(
      'Editing, suspending or removing this campaign deletes data stored on the car that has not been uploaded.',
    );
  });

  it('produces one line per partition before the two fixed warnings', () => {
    const p2 = {
      id: 'normal',
      storageOptions: {
        storageLocation: 'normal_data',
        maximumSize: { value: 90, unit: 'MB' },
        minimumTimeToLive: { value: 1, unit: 'HOURS' },
      },
      uploadOptions: { expression: 'signal(1) > 0' },
    };
    const lines = partitionsText({ dataPartitions: [partition, p2] }, NAMES);
    // 2 partitions + 2 warnings = 4 lines
    expect(lines).toHaveLength(4);
    expect(lines[0]).toContain('Partition critical');
    expect(lines[1]).toContain('Partition normal');
    expect(lines[2]).toContain('Uploads nothing live');
    expect(lines[3]).toContain('Editing, suspending');
  });
});
