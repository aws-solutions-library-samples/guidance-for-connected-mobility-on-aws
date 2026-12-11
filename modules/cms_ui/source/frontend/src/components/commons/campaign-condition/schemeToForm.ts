// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * schemeToForm.ts — pure helpers to seed the edit form from a stored collectionScheme
 * (spec 2026-12-02 §D5 T8.1).
 *
 * No React, no Cloudscape, no network calls.
 */

import { treeToBuilderRows } from './conditionTree';
import {
  defaultEventCapture,
  type EventCaptureValue,
} from './eventCaptureFields';
import {
  defaultSnf,
  newPartition,
  type PartitionDraft,
  type SnfValue,
} from './snfFields';

// ---------------------------------------------------------------------------
// eventCaptureFromScheme
// ---------------------------------------------------------------------------

/**
 * Seed an EventCaptureValue from a stored collectionScheme.
 *
 * Rules:
 * - postTriggerCollectionDuration (ms) → postTriggerSeconds (seconds as text; value rounded to whole ms)
 * - spoolingMode === 'TO_DISK' → storeWhileOffline
 * - compression === 'SNAPPY' → compress
 * - preTrigger: always disabled (the values can't be derived back exactly;
 *   per-signal maxSampleCount/minimumSamplingIntervalMs are carried through the
 *   stored scheme's signalOptions when the section is not dirty).
 */
export function eventCaptureFromScheme(cs: Record<string, unknown>): EventCaptureValue {
  const ptcd = cs.postTriggerCollectionDuration;
  // Seed the exact stored value (ms ÷ 1000) so that an edit to an unrelated
  // capture field (e.g. compression) carries the original ms back to the server
  // unchanged. eventCaptureError accepts any value whose × 1000 is a non-negative
  // integer, so sub-second values like 1500 ms → "1.5" are valid.
  const postTriggerSeconds =
    typeof ptcd === 'number' && ptcd > 0 ? String(ptcd / 1000) : '';
  return {
    postTriggerSeconds,
    preTrigger: {
      enabled: false,
      beforeSeconds: '',
      afterSeconds: '',
      sampleEveryMs: '',
    },
    storeWhileOffline: cs.spoolingMode === 'TO_DISK',
    compress: cs.compression === 'SNAPPY',
  };
}

// ---------------------------------------------------------------------------
// snfFromScheme
// ---------------------------------------------------------------------------

/**
 * Seed a SnfValue from a stored collectionScheme and optional upload-condition parse trees.
 *
 * @param cs          The stored collectionScheme (may or may not have dataPartitions).
 * @param uploadTrees Per-partition parse trees from POST /campaigns/validate (indexed by
 *                    partition order). When a tree fits a builder shape, the partition opens
 *                    in builder mode; otherwise it opens in expression mode with the stored
 *                    upload expression text.
 *
 * signalPartition is built from cs.signalOptions[signalId].dataPartitionId, resolved to
 * the PartitionDraft.key created for each partition (fresh keys from newPartition()).
 */
export function snfFromScheme(
  cs: Record<string, unknown>,
  uploadTrees?: (unknown | undefined)[],
): SnfValue {
  const rawPartitions = cs.dataPartitions;
  if (!Array.isArray(rawPartitions) || rawPartitions.length === 0) {
    return defaultSnf();
  }

  const partitions: PartitionDraft[] = rawPartitions.map(
    (p: Record<string, unknown>, i: number) => {
      const draft = newPartition(i); // fresh stable key

      // id and storageLocation
      draft.id =
        typeof p.id === 'string' && p.id.length > 0 ? p.id : draft.id;

      const storage = p.storageOptions as Record<string, unknown> | undefined;
      draft.storageLocation =
        typeof storage?.storageLocation === 'string' && storage.storageLocation.length > 0
          ? storage.storageLocation
          : draft.id;

      // maximumSize
      const maxSize = storage?.maximumSize as Record<string, unknown> | undefined;
      if (typeof maxSize?.value === 'number') {
        draft.sizeValue = String(maxSize.value);
      }
      if (maxSize?.unit === 'MB' || maxSize?.unit === 'GB') {
        draft.sizeUnit = maxSize.unit;
      }

      // minimumTimeToLive
      const ttl = storage?.minimumTimeToLive as Record<string, unknown> | undefined;
      if (typeof ttl?.value === 'number') {
        draft.ttlValue = String(ttl.value);
      }
      if (ttl?.unit === 'HOURS' || ttl?.unit === 'DAYS' || ttl?.unit === 'WEEKS') {
        draft.ttlUnit = ttl.unit;
      }

      // upload condition — start with expression mode (stored text)
      const uploadOpts = p.uploadOptions as Record<string, unknown> | undefined;
      const storedExpr =
        typeof uploadOpts?.expression === 'string' ? uploadOpts.expression : '';
      draft.uploadExpression = storedExpr;

      // If the validate API supplied a tree for this partition, try builder mode
      const tree = uploadTrees?.[i];
      if (tree != null) {
        const shape = treeToBuilderRows(tree);
        if (shape.mode === 'match_all' || shape.mode === 'match_any') {
          draft.uploadMode = 'builder';
          draft.uploadBuilder = shape;
          return draft;
        }
      }

      draft.uploadMode = 'expression';
      return draft;
    },
  );

  // signalPartition: cs.signalOptions[signalId].dataPartitionId → partition's key
  const idToKey = new Map<string, string>(partitions.map((p) => [p.id, p.key]));
  const signalPartition: Record<string, string> = {};

  const rawSigOpts = cs.signalOptions;
  if (rawSigOpts && typeof rawSigOpts === 'object') {
    for (const [signalId, opts] of Object.entries(
      rawSigOpts as Record<string, unknown>,
    )) {
      if (opts && typeof opts === 'object') {
        const dpId = (opts as Record<string, unknown>).dataPartitionId;
        if (typeof dpId === 'string') {
          const key = idToKey.get(dpId);
          if (key !== undefined) {
            signalPartition[signalId] = key;
          }
        }
      }
    }
  }

  return { enabled: true, partitions, signalPartition };
}
