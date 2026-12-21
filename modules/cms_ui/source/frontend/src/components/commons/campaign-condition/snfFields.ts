// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * snfFields.ts — pure helpers for the Store and Forward section
 * (spec 2026-12-02 §D11, T7.2a-2).
 *
 * No React, no Cloudscape, no network calls.
 */

import { builderRowsToExpression, type BuilderShape } from './conditionTree';
import { conditionSubmitError } from './conditionSection';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface PartitionDraft {
  /**
   * Stable internal key — set once in `newPartition`, never edited, never POSTed.
   * `signalPartition` maps signal IDs to these keys; `snfSchemeFields` resolves
   * key → current `id` when building the POST body (W8).
   */
  key: string;
  id: string;
  storageLocation: string;
  sizeValue: string;
  sizeUnit: 'MB' | 'GB';
  ttlValue: string;
  ttlUnit: 'HOURS' | 'DAYS' | 'WEEKS';
  uploadMode: 'builder' | 'expression';
  uploadBuilder: BuilderShape;
  uploadExpression: string;
}

export interface SnfValue {
  enabled: boolean;
  partitions: PartitionDraft[];
  /** signal ID (string) → partition key (PartitionDraft.key); absent means first partition (default) */
  signalPartition: Record<string, string>;
}

// ---------------------------------------------------------------------------
// defaultSnf / newPartition
// ---------------------------------------------------------------------------

export function defaultSnf(): SnfValue {
  return { enabled: false, partitions: [], signalPartition: {} };
}

/** Module-level sequence counter for stable partition keys. */
let _partitionKeySeq = 0;

/**
 * Build a new PartitionDraft with safe defaults. `index` is 0-based.
 * id and storageLocation are `partition_<n>` where n = index + 1.
 * `key` is a stable internal identifier (never sent to the server).
 */
export function newPartition(index: number): PartitionDraft {
  const n = index + 1;
  return {
    key: `pk-${++_partitionKeySeq}`,
    id: `partition_${n}`,
    storageLocation: `partition_${n}`,
    sizeValue: '10',
    sizeUnit: 'MB',
    ttlValue: '7',
    ttlUnit: 'DAYS',
    uploadMode: 'builder',
    uploadBuilder: { mode: 'match_all', rows: [{ kind: 'comparison', signalId: 0, op: '>', threshold: 0 }] },
    uploadExpression: '',
  };
}

// ---------------------------------------------------------------------------
// uploadExpressionOf
// ---------------------------------------------------------------------------

/**
 * Returns the effective upload expression string for a partition:
 * - builder mode: runs builderRowsToExpression on the builder shape
 * - expression mode: the raw text
 */
export function uploadExpressionOf(p: PartitionDraft): string {
  if (p.uploadMode === 'expression') {
    return p.uploadExpression;
  }
  try {
    return builderRowsToExpression(p.uploadBuilder);
  } catch {
    return '';
  }
}

// ---------------------------------------------------------------------------
// snfSchemeFields
// ---------------------------------------------------------------------------

/** FleetWise dataPartitions entry shape */
interface FwPartition {
  id: string;
  storageOptions: {
    storageLocation: string;
    maximumSize: { unit: 'MB' | 'GB'; value: number };
    minimumTimeToLive: { unit: 'HOURS' | 'DAYS' | 'WEEKS'; value: number };
  };
  uploadOptions: { expression: string };
}

/**
 * Compute the keys to merge into `collectionScheme` for the store-and-forward section.
 *
 * Returns `{}` when S&F is disabled.
 * Otherwise returns `{ dataPartitions, signalOptions? }`:
 *   - dataPartitions: list of FleetWise-shaped partition objects in list order
 *   - signalOptions: a map of signalId → { dataPartitionId } for every signal in `signalIds`
 *     that is assigned to a partition other than the first; omitted entirely when empty.
 */
export function snfSchemeFields(
  v: SnfValue,
  signalIds: number[],
): Record<string, unknown> {
  if (!v.enabled) return {};

  const dataPartitions: FwPartition[] = v.partitions.map((p) => ({
    id: p.id,
    storageOptions: {
      storageLocation: p.storageLocation,
      maximumSize: { unit: p.sizeUnit, value: Number(p.sizeValue) },
      minimumTimeToLive: { unit: p.ttlUnit, value: Number(p.ttlValue) },
    },
    uploadOptions: { expression: uploadExpressionOf(p) },
  }));

  // Build signalOptions — only for signals assigned to a valid partition other than the first.
  // signalPartition maps signal IDs to partition keys (W8); resolve key → current id here.
  const firstPartitionKey = v.partitions[0]?.key ?? '';
  const keyToId = new Map<string, string>(v.partitions.map((p) => [p.key, p.id]));
  const signalOptions: Record<string, { dataPartitionId: string }> = {};
  for (const id of signalIds) {
    const assignedKey = v.signalPartition[String(id)];
    // If explicitly assigned to a valid non-first partition, write the entry.
    if (assignedKey !== undefined && assignedKey !== firstPartitionKey && keyToId.has(assignedKey)) {
      signalOptions[String(id)] = { dataPartitionId: keyToId.get(assignedKey)! };
    }
    // If not in signalPartition, is first, or key is stale (removed partition) → omit (default = first).
  }

  const result: Record<string, unknown> = { dataPartitions };
  if (Object.keys(signalOptions).length > 0) {
    result.signalOptions = signalOptions;
  }
  return result;
}

// ---------------------------------------------------------------------------
// snfError
// ---------------------------------------------------------------------------

/** Bytes per unit */
const UNIT_BYTES: Record<string, number> = {
  MB: 2 ** 20,
  GB: 2 ** 30,
};

const FIELD_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;

/**
 * Returns a user-visible error message if the SnfValue is invalid, or null if valid.
 * All messages are prefixed with "Store and forward:".
 *
 * @param maxPartitionBytes - maximum allowed bytes per partition (from agent features)
 */
export function snfError(v: SnfValue, maxPartitionBytes: number): string | null {
  if (!v.enabled) return null;

  const { partitions } = v;

  if (partitions.length < 1 || partitions.length > 20) {
    return 'Store and forward: must have 1 to 20 partitions';
  }

  const seenIds = new Set<string>();
  const seenLocations = new Set<string>();

  for (let i = 0; i < partitions.length; i++) {
    const p = partitions[i];
    const label = `Store and forward: partition ${i + 1}`;

    // id
    if (!FIELD_PATTERN.test(p.id)) {
      return `${label}: id must match [A-Za-z0-9_-]{1,64}`;
    }
    if (seenIds.has(p.id)) {
      return `${label}: id "${p.id}" is not unique`;
    }
    seenIds.add(p.id);

    // storageLocation
    if (!FIELD_PATTERN.test(p.storageLocation)) {
      return `${label}: storage location must match [A-Za-z0-9_-]{1,64}`;
    }
    if (seenLocations.has(p.storageLocation)) {
      return `${label}: storage location "${p.storageLocation}" is not unique`;
    }
    seenLocations.add(p.storageLocation);

    // size — whole number ≥ 1
    const sizeNum = Number(p.sizeValue);
    if (!Number.isInteger(sizeNum) || sizeNum < 1) {
      return `${label}: size must be a whole number ≥ 1`;
    }
    // size cap
    const sizeBytes = sizeNum * UNIT_BYTES[p.sizeUnit];
    if (sizeBytes > maxPartitionBytes) {
      return `${label}: size exceeds the ${maxPartitionBytes} byte limit per partition`;
    }

    // TTL — whole number ≥ 1
    const ttlNum = Number(p.ttlValue);
    if (!Number.isInteger(ttlNum) || ttlNum < 1) {
      return `${label}: keep-at-least must be a whole number ≥ 1`;
    }

    // upload expression required (store-only partitions are refused, D11)
    // A builder upload condition needs a chosen signal and a valid threshold on every row (architect fix on
    // T7.2a-2: the default row emitted signal(0) > 0, which is non-empty and was let through).
    if (p.uploadMode === 'builder') {
      const rowErr = conditionSubmitError({ mode: 'builder', builder: p.uploadBuilder, alarms: [], expression: '' });
      if (rowErr) return `${label}: upload ${rowErr.replace(/^Condition: /, '')}`;
    }
    const expr = uploadExpressionOf(p);
    if (!expr.trim()) {
      return `${label}: upload condition must not be empty`;
    }
  }

  return null;
}
